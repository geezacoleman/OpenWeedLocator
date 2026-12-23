"""A pretend rig for showing the maps indoors: `python networked.py --demo`,
or OWL_DEMO=1.

Four OWLs drive up and down a pretend field. Their positions, logs, copies to
the controller and Map only are the real code (utils/detection_log.py, the
controller's own messages); only the broker, the receiver and the camera are
made up. Everything it writes is under demo/ and the settings file is not
touched. OWL 4 is out of reach for a while in every three minutes, and its
part of the map follows when it is back. The receiver sends NMEA to the
controller's own GPS port: it wanders, and now and then it loses its fix.
"""

import json
import logging
import math
import random
import socket
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np

from utils.config_manager import write_ini_section
from utils.detection_log import DetectionLog, Frame, RunKeeper
from utils.field_boundaries import local_to_latlon
from utils.paths import home_dir

logger = logging.getLogger(__name__)

ORIGIN = (-31.0, 152.0)          # the south-west corner
WIDE, LONG, HEADLAND = 160.0, 120.0, 8.0
OWLS = ('owl-1', 'owl-2', 'owl-3', 'owl-4')
AWAY_EVERY_S, AWAY_FOR_S = 180, 45
NO_FIX_EVERY_S, NO_FIX_FOR_S = 150, 7
CLASSES = {0: 'ryegrass', 1: 'thistle', 2: 'rock'}
VIEW_M = 3.0
VIEW_PX = (0, 640, 400, 640)
LAYOUT = {'width': 12.0, 'order': list(OWLS), 'offsets': {}, 'view': VIEW_M, 'behind': 2.0, 'right': 0.0}
# Patches of ryegrass: middle and spread as parts of the field, plants
PATCHES = ((0.28, 0.65, 0.07, 2600), (0.7, 0.3, 0.05, 900), (0.55, 0.85, 0.03, 250))


def plants():
    """(x, y, class) of everything that grows or lies in the field."""
    rng = np.random.default_rng(7)
    rows = [np.column_stack([rng.normal(cx * WIDE, spread * WIDE, n), rng.normal(cy * LONG, spread * WIDE, n),
                             np.zeros(n)]) for cx, cy, spread, n in PATCHES]
    for cls, n in ((0, 250), (1, 60), (2, 14)):
        rows.append(np.column_stack([rng.uniform(0, WIDE, n), rng.uniform(0, LONG, n), np.full(n, cls)]))
    return np.concatenate(rows)


def route(spacing):
    """Corners of one drive over the field, up and down."""
    corners, x, up = [], spacing / 2, True
    while x < WIDE:
        corners += [(x, HEADLAND), (x, LONG - HEADLAND)] if up else [(x, LONG - HEADLAND), (x, HEADLAND)]
        x, up = x + spacing, not up
    return corners


def way_back(corners):
    """From the end of a drive to its start, along the edge of the field."""
    edge = 3.0
    return [(corners[-1][0], LONG - edge if corners[-1][1] > LONG / 2 else edge),
            (edge, LONG - edge if corners[-1][1] > LONG / 2 else edge), (edge, edge)]


class Vehicle:
    """Where the antenna is while the rig follows the route, over and over."""

    KMH, TURN_KMH, GAINS_KMH, SLOWS_AT_M = 11.0, 4.0, 2.0, 10.0

    def __init__(self, corners):
        self._corners = corners
        self._next = 1
        self.x, self.y = self._corners[0]
        self.kmh = self.heading = 0.0

    def step(self, dt):
        tx, ty = self._corners[self._next]
        left = math.hypot(tx - self.x, ty - self.y)
        wanted = self.TURN_KMH if left < self.SLOWS_AT_M else self.KMH
        self.kmh += max(-self.GAINS_KMH * dt * 3, min(self.GAINS_KMH * dt, wanted - self.kmh))
        move = self.kmh / 3.6 * dt
        if left <= move:
            self.x, self.y = tx, ty
            self._next = (self._next + 1) % len(self._corners)
            return
        self.heading = math.degrees(math.atan2(tx - self.x, ty - self.y)) % 360
        self.x += (tx - self.x) / left * move
        self.y += (ty - self.y) / left * move


class Receiver:
    """What a receiver on the vehicle sends. Its error wanders slowly, as a
    real one's does: wander_m is the standard deviation each way."""

    SETTLES_S = 60.0

    def __init__(self, vehicle, wander_m, seed=1):
        self.vehicle, self.wander_m = vehicle, wander_m
        self._random = random.Random(seed)
        self.error = [self._random.gauss(0, wander_m), self._random.gauss(0, wander_m)]

    def read(self, dt, fix=True):
        keep = math.exp(-dt / self.SETTLES_S)
        self.error = [e * keep + self._random.gauss(0, self.wander_m) * math.sqrt(1 - keep * keep) for e in self.error]
        lat, lon = local_to_latlon(self.vehicle.x + self.error[0], self.vehicle.y + self.error[1], *ORIGIN)
        return nmea(lat, lon, self.vehicle.kmh, self.vehicle.heading, datetime.now(timezone.utc), fix)


def nmea(lat, lon, kmh, heading, now, fix=True):
    """RMC and GGA, as a receiver sends them."""

    def angle(value, digits, signs):
        whole = int(abs(value))
        return f'{whole:0{digits}d}{(abs(value) - whole) * 60:09.6f},{signs[value < 0]}'
    place = f'{angle(lat, 2, "NS")},{angle(lon, 3, "EW")}' if fix else ',,,'
    out = ''
    for body in (f'GPRMC,{now:%H%M%S}.{now.microsecond // 10000:02d},{"A" if fix else "V"},{place},{kmh / 1.852:.2f},{heading:.1f},{now:%d%m%y},,,A',
                 f'GPGGA,{now:%H%M%S}.{now.microsecond // 10000:02d},{place},{int(fix)},11,0.9,210.0,M,0.0,M,,'):
        total = 0
        for letter in body:
            total ^= ord(letter)
        out += f'${body}*{total:02X}\r\n'
    return out


class DemoOWL:
    """One pretend OWL: the real log and the real copying of its runs."""

    def __init__(self, name, right, rig):
        self.name, self.right, self.rig = name, right, rig
        self.request = 'off'
        self.position, self.heard = None, 0.0
        self.map_classes = list(CLASSES.values())
        self.log = DetectionLog(lambda: name, outputs=4, view_m=VIEW_M, folder=home_dir('demo', name))
        self.keeper = RunKeeper(self.log, lambda payload: rig.deliver(name, 'map', payload))
        self.keeper.start()

    def command(self, command):
        action, value = command.get('action'), command.get('value')
        if action == 'map_ack':
            self.keeper.answer(command)
        elif action == 'set_map_only':
            self.request = 'map' if value else 'off'
        elif action == 'set_detection_enable':
            self.request = 'spot' if value else 'off'
        elif action == 'set_detection_mode':
            self.request = {0: 'spot', 2: 'blanket'}.get(value, 'off')
        elif action == 'set_map_classes':
            self.map_classes = [name for name in value or [] if name in CLASSES.values()]

    def look(self, growing):
        """One picture."""
        detecting = self.request in ('spot', 'map')
        # As owl.py does: a position gets older until the next one comes
        old = time.monotonic() - self.heard
        gps = dict(self.position, age_s=self.position.get('age_s', 0) + old) if self.position and old < 10 else None
        self.log.update(detecting, gps, all_on=self.request == 'blanket')
        for out in () if detecting else range(4):
            self.log.output(out, self.request == 'blanket')
        if not detecting:
            return
        car, angle = self.rig.vehicle, math.radians(self.rig.vehicle.heading)
        dx, dy = growing[:, 0] - car.x, growing[:, 1] - car.y
        across = dx * math.cos(angle) - dy * math.sin(angle) - self.right
        ahead = dx * math.sin(angle) + dy * math.cos(angle) + LAYOUT['behind']
        left, width, height, _ = VIEW_PX
        scale = width / VIEW_M
        seen = np.flatnonzero((np.abs(across) < VIEW_M / 2) & (np.abs(ahead) < height / scale / 2))
        tracked = [(int(i), CLASSES[int(growing[i, 2])],
                    not self.map_classes or CLASSES[int(growing[i, 2])] in self.map_classes,
                    0.6 + (int(i) % 35) / 100,
                    [left + (across[i] + VIEW_M / 2) * scale - 10, height / 2 - ahead[i] * scale - 10, 20, 20])
                   for i in seen]
        self.log.frame(Frame(time.monotonic(), VIEW_PX, tracked, (), 1))
        for out in range(4):
            edge = -VIEW_M / 2 + out * VIEW_M / 4
            self.log.output(out, self.request == 'spot' and any(
                edge <= across[i] < edge + VIEW_M / 4 and growing[i, 2] != 2 for i in seen))

    def state(self):
        return {
            'device_id': self.name, 'owl_running': True, 'algorithm': 'gog', 'tracking_enabled': True,
            'detection_enable': self.request == 'spot',
            'detection_mode': {'spot': 0, 'blanket': 2}.get(self.request, 1),
            'spray': {'request': self.request, 'effective': self.request, 'source': 'dashboard'},
            'mapping': self.log.status(), 'relay_num': 4, 'faults': [], 'fault': None,
            'current_model': 'demo_weeds', 'available_models': ['demo_weeds'],
            'model_classes': {str(k): v for k, v in CLASSES.items()}, 'detect_classes': ['ryegrass', 'thistle'],
            'map_classes': self.map_classes, 'avg_loop_time_ms': round(random.uniform(38, 44), 1),
            'cpu_percent': 41.0, 'cpu_temp': 54.0, 'memory_percent': 38.0, 'disk_percent': 27.0}


class DemoRig:
    """Stands in for the controller's broker connection."""

    STEP_S = 0.1

    def __init__(self, controller):
        self.controller = controller
        drive = route(LAYOUT['width'])
        self.vehicle = Vehicle(drive + way_back(drive))
        self.growing = plants()
        controller.map_layout = dict(LAYOUT)
        home_dir('demo').mkdir(parents=True, exist_ok=True)
        write_ini_section(home_dir('demo', 'CONTROLLER.ini'), 'Maps', {'not_weeds': 'rock'})
        self._fields()
        step = LAYOUT['width'] / len(OWLS)
        self.owls = {name: DemoOWL(name, (n - (len(OWLS) - 1) / 2) * step, self) for n, name in enumerate(OWLS)}

    def _fields(self):
        ring = [local_to_latlon(x, y, *ORIGIN)[::-1]
                for x, y in ((0, 0), (WIDE, 0), (WIDE, LONG), (0, LONG), (0, 0))]
        self.controller.maps.fields.save_upload('field.geojson', json.dumps(
            {'type': 'Feature', 'properties': {'name': 'Demo field'},
             'geometry': {'type': 'Polygon', 'coordinates': [ring]}}).encode())

    def start(self):
        self.controller.mqtt_client = self
        self.controller.mqtt_connected = True
        for loop in (self._drive, self._report):
            threading.Thread(target=loop, daemon=True).start()
        logger.info('Demo: four pretend OWLs, no broker')

    @staticmethod
    def away(name):
        return name == OWLS[-1] and time.monotonic() % AWAY_EVERY_S > AWAY_EVERY_S - AWAY_FOR_S

    def deliver(self, name, kind, payload):
        """From an OWL to the controller."""
        if self.away(name):
            return False
        self.controller._on_message(self, None, SimpleNamespace(
            topic=f'owl/{name}/{kind}', payload=json.dumps(payload).encode()))
        return True

    def publish(self, topic, payload=None, **_):
        """From the controller to the OWLs."""
        parts = topic.split('/')
        owl = self.owls.get(parts[1]) if len(parts) == 3 else None
        if owl and not self.away(owl.name):
            if parts[2] == 'commands':
                owl.command(json.loads(payload))
            elif parts[2] == 'gps':
                owl.position, owl.heard = json.loads(payload), time.monotonic()
        return SimpleNamespace(rc=0, mid=0, is_published=lambda: True, wait_for_publish=lambda timeout=None: None)

    def subscribe(self, *_):
        return 0, 0

    unsubscribe = subscribe

    def _report(self):
        while True:
            for name, owl in self.owls.items():
                self.deliver(name, 'state', owl.state())
            time.sleep(1)

    def _drive(self):
        port = self.controller.config.getint('GPS', 'nmea_port', fallback=8500)
        receiver, link, sent = Receiver(self.vehicle, wander_m=0.7), None, 0.0
        while True:
            began = time.monotonic()
            self.vehicle.step(self.STEP_S)
            for owl in self.owls.values():
                owl.look(self.growing)
            if began - sent >= 0.5:
                lines = receiver.read(began - sent, fix=began % NO_FIX_EVERY_S > NO_FIX_FOR_S)
                sent = began
                try:
                    link = link or socket.create_connection(('127.0.0.1', port), timeout=1)
                    link.sendall(lines.encode())
                except OSError:
                    link = None
            time.sleep(max(0.0, self.STEP_S - (time.monotonic() - began)))
