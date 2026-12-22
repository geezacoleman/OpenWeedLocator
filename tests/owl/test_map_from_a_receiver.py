"""A drive on a simulated receiver, from its NMEA to the map.

A real Owl reads the receiver through its serial GPS code while the vehicle
drives rows with turns, stops, and loses its fix. A stand-in model reports the
plants the camera would see. The map is then held against the known field.
"""

import math
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / 'unit'))   # fake_yolo lives with the unit tests

import fake_yolo                                              # noqa: E402
from fake_yolo import Results, box                            # noqa: E402
from controller.networked import map_demo                     # noqa: E402
from controller.networked.map_demo import Receiver, Vehicle   # noqa: E402
from utils.detection_map import MapStore                      # noqa: E402
from utils.field_boundaries import latlon_to_local, local_to_latlon   # noqa: E402

NAMES = {0: 'ryegrass', 1: 'thistle', 2: 'rock'}
VIEW_M, WIDTH, HEIGHT = 1.0, 416, 320
BEHIND, RIGHT = 1.2, 0.4         # the camera from the antenna
LONG, ROW = 30.0, 6.0


class Drive:
    """The vehicle, the plants under it, and what the camera sees of them."""

    def __init__(self, rows, wander_m, no_fix=(), latency_s=0.0):
        """no_fix: (from, until) along the drive in metres. latency_s: how old
        a position is when the receiver sends it."""
        corners = []
        for n in range(rows):
            ends = [(n * ROW, 0.0), (n * ROW, LONG)]
            corners += ends if n % 2 == 0 else ends[::-1]
        self.vehicle = Vehicle(corners)
        self.vehicle.KMH, self.vehicle.TURN_KMH, self.vehicle.GAINS_KMH, self.vehicle.SLOWS_AT_M = 14.0, 6.0, 8.0, 4.0
        self.receiver = Receiver(self.vehicle, wander_m)
        self.no_fix, self.latency_s = no_fix, latency_s
        self.rows, self.stop_at, self.driven = rows, LONG / 2, 0.0
        random = np.random.default_rng(3)
        self.plants = []                  # x, y, class
        for n in range(rows):
            side = 1 if n % 2 == 0 else -1        # right of the vehicle, on the ground
            for i, y in enumerate(np.arange(8.0, LONG - 7.0, 3.0)):
                self.plants.append((n * ROW + side * (RIGHT + random.uniform(-0.35, 0.35)), y, i % 3))
        self.seen = {}                    # plant -> the receiver had a fix
        self.path = []
        self.fix = True
        self.going = False
        self.done = threading.Event()
        self.lines = []
        self.is_open = True

    def start(self):
        self.going = True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        last = time.monotonic()
        sent, delayed, stopped_until, stopped = 0.0, [], 0.0, False
        while self.going:
            time.sleep(0.01)
            now = time.monotonic()
            dt, last = now - last, now
            if not stopped and self.driven >= self.stop_at:
                stopped, stopped_until = True, now + 3.0
                self.vehicle.kmh = 0.0
            if now >= stopped_until:
                x, y = self.vehicle.x, self.vehicle.y
                self.vehicle.step(dt)
                self.driven += math.hypot(self.vehicle.x - x, self.vehicle.y - y)
                self.path.append((self.vehicle.x, self.vehicle.y))
            self.fix = not any(a <= self.driven < b for a, b in self.no_fix)
            if now - sent >= 0.2:
                delayed.append((now + self.latency_s, self.receiver.read(now - (sent or now - 0.2), self.fix)))
                sent = now
            while delayed and delayed[0][0] <= now:
                self.lines += [line.encode() + b'\r\n' for line in delayed.pop(0)[1].split('\r\n') if line]
            if self.driven >= self.rows * LONG + (self.rows - 1) * ROW - 0.5:
                self.going = False
                self.done.set()

    # ---- the parts of serial.Serial the reader uses
    def readline(self):
        for _ in range(20):
            if self.lines:
                return self.lines.pop(0)
            time.sleep(0.01)
        return b''

    def write(self, data):
        return len(data)

    def close(self):
        self.is_open = self.going = False

    # ---- the model
    def __call__(self, image):
        angle, scale = math.radians(self.vehicle.heading), WIDTH / VIEW_M
        rows, ids = [], []
        for i, (x, y, cls) in enumerate(self.plants):
            dx, dy = x - self.vehicle.x, y - self.vehicle.y
            across = dx * math.cos(angle) - dy * math.sin(angle) - RIGHT
            ahead = dx * math.sin(angle) + dy * math.cos(angle) + BEHIND
            if abs(across) < VIEW_M / 2 - 0.05 and abs(ahead) < HEIGHT / scale / 2 - 0.05:
                cx, cy = (across + VIEW_M / 2) * scale, HEIGHT / 2 - ahead * scale
                rows.append(box(cx - 15, cy - 15, cx + 15, cy + 15, cls))
                ids.append(i + 1)
                self.seen.setdefault(i, self.fix)
        return Results(rows, ids) if rows else Results()


def run(rig, monkeypatch, tmp_path, drive):
    """Drive with Map only on. The finished map, and every relay drive."""
    import owl as owl_module
    from types import SimpleNamespace
    fake_yolo.install(monkeypatch, fake_yolo.Model(drive, names=NAMES, tracker=fake_yolo.Tracker()))
    monkeypatch.setattr(owl_module, 'serial', SimpleNamespace(Serial=lambda **_: drive, SerialException=OSError))
    r = rig(dash='standalone', spray=False, overrides=[
        ('System', 'algorithm', 'gog'),
        ('GPS', 'source', 'serial'), ('GPS', 'port', '/dev/fake-gps'),
        ('GreenOnGreen', 'model_path', fake_yolo.model_file(tmp_path)),
        ('GreenOnGreen', 'detect_classes', 'ryegrass'),
        ('GreenOnGreen', 'map_classes', 'thistle, rock, ryegrass'),
        ('Tracking', 'tracking_enabled', 'True')])
    r.command('set_view_width', value=VIEW_M)
    r.command('set_map_only', value=True)
    r.wait_for(lambda: r.owl._spray_effective == 'map', 'Map only')
    mark = r.mark()
    drive.start()
    assert drive.done.wait(timeout=240)
    time.sleep(1.5)
    r.command('set_map_only', value=False)
    time.sleep(1.5)
    return r, [d for d in r.drives_since(mark) if d[2]]


def read_map(folder):
    layout = {'width': 1.0, 'view': VIEW_M, 'behind': BEHIND, 'right': RIGHT, 'order': [], 'offsets': {}}
    store = MapStore(folder, layout=lambda: layout)
    maps = store.maps()
    assert len(maps) == 1, f'{len(maps)} maps from one drive'
    merged = store.merged(maps[0]['id'])

    def field(x, y):
        return latlon_to_local(*local_to_latlon(x, y, *merged.origin), *map_demo.ORIGIN)
    points, names = merged.points()
    return (maps[0], [(*field(x, y), names[int(c)]) for x, y, c in points[:, :3]],
            [[field(x, y) for x, y in line] for _, line in merged.tracks()])


def compare(drive, points, tracks):
    """Metres each mapped plant is from the real one, and the track from the
    path driven."""
    placed = [i for i, fix in drive.seen.items() if fix]
    errors = []
    for i in placed:
        x, y, cls = drive.plants[i]
        same = [math.hypot(px - x, py - y) for px, py, name in points if name == NAMES[cls]]
        errors.append(min(same) if same else math.inf)
    path = np.array(drive.path)
    off = [float(np.min(np.hypot(path[:, 0] - x, path[:, 1] - y))) for line in tracks for x, y in line]
    return errors, off


def test_the_map_matches_the_field(rig, owl_home, monkeypatch, tmp_path):
    # A long loss of the fix on the second row, a short one on the first
    drive = Drive(rows=2, wander_m=0.0, no_fix=((20, 23), (42, 56)))
    r, outputs = run(rig, monkeypatch, tmp_path, drive)
    assert not outputs, 'an output switched on during Map only'
    record, points, tracks = read_map(owl_home / 'maps')
    errors, off = compare(drive, points, tracks)
    # A plant is placed at the middle of a picture 0.77 m long
    assert max(errors) < 0.8 and max(off) < 0.3, (errors, off)

    counted = {c['name']: c['count'] + c['no_position'] for c in record['classes']}
    real = {name: sum(drive.plants[i][2] == cls for i in drive.seen) for cls, name in NAMES.items()}
    assert counted == real
    assert sum(c['no_position'] for c in record['classes']) >= 2, 'weeds without a fix were placed'
    assert len(points) == sum(c['count'] for c in record['classes'])
