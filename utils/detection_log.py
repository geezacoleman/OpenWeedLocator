"""What a detection run leaves behind for the map.

A run is one stretch of driving with detection, or all outputs, on. Each has a
folder under the OWL home, on internal storage: mapping must work without a
USB drive, and clearing out recordings must not take the maps with it.

    maps/runs/<YYYYMMDD>_<sHHMMSS_owl_serial>/
        run.json        format version, run id, OWL, day, start; totals once ended
        track.jsonl     one line per GPS position
        points.jsonl    one line per weed (or rock, ...)
        counts.jsonl    how many of each class, per metre travelled
        outputs.jsonl   one line per output, each time it switched on (one
                        that stays on: a line every 10 seconds)
        sent            only on a rig: the controller has all of it

Every position is where the GPS antenna was. A point also has where it was
across the camera picture (x, -0.5 left edge to 0.5 right edge) and its size
as fractions of the picture, so the width of the view and the OWL's place on
the boom can be set, or corrected, afterwards. A counts line without a
position is weeds seen while there was no GPS. Its s says how many of n were
seen without tracking, in one picture each time the rig had moved on by a
picture length for a view run.json's view_m wide. A track line with det 0 was
driven with the outputs on and no detection.

The track is separate from the recording session's track_*.geojson
(utils/gps_manager.py TrackRecorder), which only runs while images are saved.
Lines are appended and synced every few seconds, so a power cut costs the
last few seconds and not the run.
"""

import json
import logging
import math
import os
import queue
import shutil
import threading
import time
from collections import Counter, deque
from datetime import datetime, timedelta, timezone

from utils.device_identity import get_device_serial
from utils.directory_manager import session_folder_name
from utils.gps_manager import haversine
from utils.paths import home_dir

logger = logging.getLogger(__name__)

FORMAT = 1
KEEP, DISCARD = 'keep', 'discard'      # what to do with a run when it ends
FILES = ('track', 'points', 'counts', 'outputs')
SENT = 'sent'

WEED = 'weed'                  # the class name when the detector has no classes

# Without a width for the camera view, a picture is taken to be this wide on
# the ground
VIEW_WIDTH_M = 1.0
VIEW_LIMITS = (0.1, 10)


def view_width(config):
    """[Boom] view_width: how wide the camera sees on the ground, in metres."""
    try:
        width = config.getfloat('Boom', 'view_width', fallback=VIEW_WIDTH_M)
    except ValueError:
        return VIEW_WIDTH_M
    return width if VIEW_LIMITS[0] <= width <= VIEW_LIMITS[1] else VIEW_WIDTH_M


def metres(lat1, lon1, lat2, lon2):
    return haversine(lat1, lon1, lat2, lon2) * 1000


def _iso(when):
    return when.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def gps_utc(gps):
    """The UTC time of a fix from the receiver's own clock, or None. Dates
    before 2025 are a receiver that has not got the date yet, or one whose
    week counter has rolled over."""
    try:
        when = datetime.strptime(f"{gps['utc_date']} {str(gps['utc_time'])[:6]}", '%d%m%y %H%M%S')
    except (KeyError, TypeError, ValueError):
        return None
    return when.replace(tzinfo=timezone.utc) if when.year >= 2025 else None


class Clock:
    """UTC for a time.monotonic() value. Set once per run, from the GPS when
    it has the date, so a run's times never step when the OWL's clock does
    and every OWL on a rig agrees."""

    def __init__(self, gps):
        self._mono = time.monotonic()
        self._utc = datetime.now(timezone.utc)
        self.source = 'owl'
        satellite = gps_utc(gps)
        if satellite is not None:
            satellite += timedelta(seconds=gps.get('age_s') or 0.0)
            self.source = 'gps'
            # The receiver gives whole seconds: only a real difference counts
            if abs((satellite - self._utc).total_seconds()) > 2.0:
                self._utc = satellite

    def at(self, mono):
        return self._utc + timedelta(seconds=mono - self._mono)

    def iso(self, mono):
        return _iso(self.at(mono))


class Positions:
    """The recent GPS fixes, and where the rig was between them."""

    MAX_GAP_S = 3.0        # further apart than this, nothing is placed between
    NEW_FIX_S = 0.15       # the same fix is handed over many times
    PARKED_KMH = 0.5       # below this the position only wanders
    PARKED_M = 0.5         # the same, for a source that gives no speed
    COAST_S = 60.0         # keep counting ground at the last speed this long

    def __init__(self):
        self._fixes = deque(maxlen=2000)     # (t, lat, lon, travelled, speed m/s or None, heading)
        self._anchor = None                  # (lat, lon, travelled)

    def add(self, t, gps):
        lat, lon = gps['latitude'], gps['longitude']
        if self._fixes and t - self._fixes[-1][0] < self.NEW_FIX_S:
            return
        speed = gps.get('speed_kmh')
        if self._anchor is None:
            self._anchor = (lat, lon, 0.0)
        else:
            moved = metres(self._anchor[0], self._anchor[1], lat, lon)
            if (moved >= self.PARKED_M) if speed is None else (speed >= self.PARKED_KMH):
                self._anchor = (lat, lon, self._anchor[2] + moved)
        self._fixes.append((t, lat, lon, self._anchor[2],
                            None if speed is None or speed < self.PARKED_KMH else speed / 3.6,
                            gps.get('heading')))

    def settled(self, t, now):
        """True once nothing still to come can change the answer for time t."""
        return bool(self._fixes and self._fixes[-1][0] >= t) or now - t > self.MAX_GAP_S + 1.0

    def _around(self, t):
        before = after = None
        for fix in reversed(self._fixes):
            if fix[0] >= t:
                after = fix
            else:
                before = fix
                break
        return before, after

    def at(self, t, ending=False):
        """(lat, lon, heading) of the antenna at time t, or None when the
        fixes either side are too far apart. ending: no more fixes will come,
        so the last stretch is carried on from the one before it."""
        before, after = self._around(t)
        if before is None or after is None:
            known = after or before
            if known and abs(known[0] - t) < self.NEW_FIX_S:
                return known[1], known[2], known[5]
            if not ending or before is None or t - before[0] > self.MAX_GAP_S:
                return None
            after = before
            before = next((f for f in reversed(self._fixes) if f[0] < after[0]), None)
            if before is None:
                return after[1], after[2], after[5]
        if after[0] - before[0] > self.MAX_GAP_S:
            return None
        part = (t - before[0]) / (after[0] - before[0])
        return (before[1] + (after[1] - before[1]) * part,
                before[2] + (after[2] - before[2]) * part,
                self._course(before, after))

    @staticmethod
    def _course(before, after):
        north = after[1] - before[1]
        east = (after[2] - before[2]) * math.cos(math.radians(after[1]))
        if math.hypot(north, east) * 111_195 < Positions.PARKED_M:
            return after[5]
        return round(math.degrees(math.atan2(east, north)) % 360, 1)

    def travelled(self, t):
        """Metres travelled by time t, carried on at the last speed while
        there is no fix. None when that is not known."""
        before, after = self._around(t)
        if before is None:
            return after[3] if after else None
        if after is not None:
            return before[3] + (after[3] - before[3]) * (t - before[0]) / (after[0] - before[0])
        gap = t - before[0]
        if gap > self.MAX_GAP_S and (before[4] is None or gap > self.COAST_S):
            return None
        return before[3] + (before[4] or 0.0) * gap


class Frame:
    """One detection frame, as the detection loop hands it over."""

    __slots__ = ('t', 'view', 'tracked', 'loose', 'detector')

    def __init__(self, t, view, tracked=(), loose=(), detector=None):
        self.t = t                  # time.monotonic() of the capture
        self.view = view            # (crop left, crop width, crop height, full width), pixels
        self.tracked = tracked      # (track id, class, wanted, confidence, [x, y, w, h])
        self.loose = loose          # (class, confidence or None, [x, y, w, h])
        self.detector = detector    # changes when track ids start again


def _overlap(a, b):
    """Intersection over union of two [x, y, w, h] boxes."""
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / (a[2] * a[3] + b[2] * b[3] - w * h)


class Weeds:
    """Turns frames into weeds, each one once.

    Tracked: one per track, when the track is over, with its last smoothed
    class and its best confidence. Not tracked: every weed in one frame each
    time the rig has moved on by the length of the picture, so a parked rig
    adds nothing."""

    LOST_S = 1.0           # a track not seen for this long is over
    FORGET_S = 60.0        # ByteTrack can still find it again up to about here
    SAME_PLACE = 0.3       # overlap that makes a new track the weed just lost

    def __init__(self, positions, found):
        self.view_m = VIEW_WIDTH_M
        self._positions = positions
        self._found = found        # found(t, position, travelled, class, conf, box, view, sampled)
        self._open = {}
        self._over = {}
        self._detector = None
        self._next_sample = None

    def frame(self, frame, ending=False):
        position = self._positions.at(frame.t, ending)
        travelled = self._positions.travelled(frame.t)
        if frame.detector != self._detector:
            self.finish()
            self._detector = frame.detector
            self._over.clear()
        ids = {track[0] for track in frame.tracked}
        for track_id, name, wanted, conf, box in frame.tracked:
            self._track(frame, ids, position, travelled, track_id, name, wanted, conf, box)
        self._close(frame.t)
        if travelled is None:
            return
        length = max(0.05, self.view_m * frame.view[2] / frame.view[3])
        if self._next_sample is None:
            self._next_sample = travelled + length / 2
        if travelled < self._next_sample:
            return
        # A stretch no frame covered is not made up for
        self._next_sample = max(self._next_sample + length, travelled + length / 2)
        for name, conf, box in frame.loose:
            self._found(frame.t, position, travelled, name, conf, box, frame.view, True)

    def _track(self, frame, ids, position, travelled, track_id, name, wanted, conf, box):
        track = self._open.get(track_id)
        if track is None:
            if track_id not in self._over:
                self._same_weed(track_id, ids, travelled, box, frame.view)
            over = self._over.get(track_id)
            if over is not None:
                # Counted already: keep following it, so it stays counted
                over.update(seen=frame.t, last_box=box, travelled=travelled)
                return
            track = self._open.setdefault(track_id, {'conf': -1.0})
        track.update(seen=frame.t, last_box=box, travelled=travelled, name=name, wanted=wanted)
        if conf > track['conf']:
            track.update(conf=conf, best=(frame.t, position, travelled), box=box, view=frame.view)

    def _same_weed(self, track_id, ids, travelled, box, view):
        """A new track id for a weed whose track was lost: the rig has hardly
        moved since and it is in the same place in the picture. The new id
        takes the old one's place."""
        if travelled is None:
            return
        near = 0.25 * self.view_m * view[2] / view[3]
        for tracks in (self._open, self._over):
            for old_id, old in tracks.items():
                if (old_id not in ids and old['travelled'] is not None
                        and travelled - old['travelled'] < near
                        and _overlap(old['last_box'], box) > self.SAME_PLACE):
                    tracks[track_id] = tracks.pop(old_id)
                    return

    def _close(self, now):
        for track_id in [i for i, t in self._open.items() if now - t['seen'] > self.LOST_S]:
            track = self._over[track_id] = self._open.pop(track_id)
            self._count(track)
        # A parked rig keeps the ones around it, however long it stands there
        travelled = self._positions.travelled(now)
        for track_id in [i for i, t in self._over.items() if now - t['seen'] > self.FORGET_S
                         and (travelled is None or t['travelled'] is None
                              or travelled - t['travelled'] > 1.0)]:
            del self._over[track_id]

    def _count(self, track):
        if track['wanted']:
            t, position, travelled = track['best']
            self._found(t, position, travelled, track['name'], track['conf'], track['box'],
                        track['view'], False)

    def finish(self):
        for track in self._open.values():
            self._count(track)
        self._open.clear()


class Totals:
    """What has been counted since detection came on. Read by the dashboards
    while the log's thread writes it."""

    def __init__(self):
        self.placed = Counter()
        self.unplaced = Counter()
        self.capped = False
        self.error = None


class Storage:
    """The files of one run."""

    SYNC_S = 5.0
    MIN_FREE_MB = 500          # never fill the disk the OWL runs from

    def __init__(self, path, info):
        self.path = path
        self._info = info
        self._synced = time.monotonic()
        self._files = {}
        self._unsynced = set()
        path.mkdir(parents=True, exist_ok=True)
        try:
            self._check_space()
        except OSError:
            path.rmdir()
            raise
        self._write_info()
        for name in FILES:
            self._files[name] = open(path / f'{name}.jsonl', 'a', encoding='utf-8')
        logger.info(f'Detection run started: {path}')

    def _write_info(self):
        write_json(self.path / 'run.json', self._info)

    def _check_space(self):
        free = shutil.disk_usage(self.path).free / 1024 ** 2
        if free < self.MIN_FREE_MB:
            raise OSError(f'only {free:.0f} MB free')

    def add(self, name, line):
        self._files[name].write(json.dumps(line) + '\n')
        self._unsynced.add(name)

    def flush(self):
        """After each batch: to the kernel now, to the disk every SYNC_S."""
        for name in self._unsynced:
            self._files[name].flush()
        if time.monotonic() - self._synced >= self.SYNC_S:
            for name in self._unsynced:
                os.fsync(self._files[name].fileno())
            self._unsynced.clear()
            self._check_space()
            self._synced = time.monotonic()

    def close(self, verdict, summary=None):
        for f in self._files.values():
            f.flush()
            os.fsync(f.fileno())
            f.close()
        if verdict == DISCARD:
            for name in [f'{name}.jsonl' for name in FILES] + ['run.json']:
                (self.path / name).unlink()
            self.path.rmdir()
            logger.info(f'Detection run dropped, the rig did not leave the spot: {self.path}')
            return
        self._info.update(summary or {})
        self._write_info()
        logger.info(f'Detection run ended: {self.path}')

    def abandon(self):
        for f in self._files.values():
            try:
                f.close()
            except OSError:
                pass


class Stretch(threading.Thread):
    """One stretch of detection, on to off: takes what the OWL hands over
    and does all the work and writing. A run is written once the rig moves."""

    POLL_S = 0.25                  # woken in batches, to leave the CPU to detection
    MAX_POINTS = 200_000           # per run: about 30 MB
    ALWAYS_POINTS = 20_000         # classes with fewer than this keep theirs after that
    BIN_OPEN_S = 5.0
    OUTPUT_LINE_S = 10.0           # an output that stays on is written this often
    MAX_EARLY = 2000               # weeds kept from before the run began

    def __init__(self, positions):
        super().__init__(name='detection-log', daemon=True)
        self.totals = Totals()
        self.verdict = None            # KEEP or DISCARD once detection is off
        self.begin = None              # (folder, run.json, clock) once the rig has moved
        self._queue = queue.Queue(maxsize=3000)
        self._dropped = 0
        self._positions = positions
        self._weeds = Weeds(positions, self._found)
        self._waiting = deque()        # frames whose position may still change (4 s at most)
        self._events = deque()         # outputs switched, likewise
        self._early = deque(maxlen=self.MAX_EARLY)
        self._bins = {}
        self._on_since = {}
        self._points = 0
        self._per_class = Counter()
        self._storage = None
        self._clock = None

    # ---- called by the OWL's threads: never wait, never raise ----
    def put(self, kind, *what):
        try:
            self._queue.put_nowait((kind, what))
        except queue.Full:
            self._dropped += 1         # storage has hung: lose the map, not the weed

    # ---- the log's own thread ----
    def run(self):
        try:
            while True:
                ending = self.verdict is not None       # before the last read of the queue
                try:
                    self._take_all()
                    self._work(ending)
                    if self._storage:
                        self._storage.flush()
                except OSError as e:
                    self._give_up(e)
                if ending:
                    break
                time.sleep(self.POLL_S)
            if self._storage:
                self._storage.close(self.verdict, self._summary())
        except OSError as e:
            self._give_up(e)
        except Exception:
            logger.exception('Detection log stopped')
            self.totals.error = 'The map is not being saved. Check the OWL logs.'
        if self._dropped:
            logger.warning(f'Detection log fell behind: {self._dropped} records dropped')

    def _give_up(self, error):
        logger.warning(f'Detection run is not being saved: {error}')
        self.totals.error = 'The map is not being saved. The OWL storage is full or not working.'
        if self._storage:
            self._storage.abandon()
        self._storage = None
        self._clock = None

    def _take_all(self):
        for _ in range(self._queue.maxsize):
            try:
                kind, what = self._queue.get_nowait()
            except queue.Empty:
                return
            if kind == 'frame':
                self._waiting.append(what[0])
            elif kind == 'fix':
                self._positions.add(*what)
            elif kind == 'output':
                self._events.append(what)
            elif kind == 'track':
                self._open_storage()
                t, line = what
                if self._storage:
                    self._storage.add('track', dict(t=self._clock.iso(t), **line))

    def _open_storage(self):
        if self.begin is None:
            return
        (path, info, self._clock), self.begin = self.begin, None
        self._storage = Storage(path, info)
        # The run has begun: write what was found while it was not sure
        while self._early:
            self._write_weed(*self._early.popleft())

    def _work(self, ending):
        now = time.monotonic()
        while self._waiting and (ending or self._positions.settled(self._waiting[0].t, now)):
            self._weeds.frame(self._waiting.popleft(), ending)
        while self._events and (ending or self._positions.settled(self._events[0][0], now)):
            self._switched(*self._events.popleft(), ending)
        if ending:
            self._weeds.finish()
            for output in list(self._on_since):
                self._switched(now, output, False, True)
        elif self._storage:
            # As far as the positions are certain
            until = now - Positions.MAX_GAP_S - 1.0
            for output, (since, _) in list(self._on_since.items()):
                if until - since >= self.OUTPUT_LINE_S:
                    self._switched(until, output, False, False)
                    self._switched(until, output, True, False)
        self._flush_bins(None if ending else now)

    def set_view(self, view_m):
        self._weeds.view_m = view_m

    def _found(self, t, position, travelled, name, conf, box, view, sampled):
        left, _, _, width = view
        (self.totals.placed if position else self.totals.unplaced)[name] += 1
        point = None
        if position:
            point = {'lat': round(position[0], 7), 'lon': round(position[1], 7),
                     'hd': position[2], 'cls': name,
                     'conf': None if conf is None else round(conf, 2),
                     'x': round((left + box[0] + box[2] / 2) / width - 0.5, 3),
                     'w': round(box[2] / width, 3), 'h': round(box[3] / width, 3)}
            point = {key: value for key, value in point.items() if value is not None}
        if self._storage:
            self._write_weed(t, point, travelled, name, sampled)
        else:
            self._early.append((t, point, travelled, name, sampled))

    def _write_weed(self, t, point, travelled, name, sampled):
        if point is None:
            key = None
        else:
            key = None if travelled is None else math.floor(travelled)
            self._per_class[name] += 1
            if self._points < self.MAX_POINTS or self._per_class[name] <= self.ALWAYS_POINTS:
                self._points += 1
                self._storage.add('points', dict(t=self._clock.iso(t), **point))
            else:
                self.totals.capped = True
        place = {k: point[k] for k in ('lat', 'lon', 'hd') if k in point} if point else {}
        if (key, bool(point)) not in self._bins:
            self._bins[key, bool(point)] = (time.monotonic(),
                                            dict(t=self._clock.iso(t), **place), Counter(), Counter())
        self._bins[key, bool(point)][2][name] += 1
        if sampled:
            self._bins[key, bool(point)][3][name] += 1

    def _flush_bins(self, now):
        """A metre can have more than one line; its counts add up."""
        if not self._storage:
            return
        for key in [k for k, (opened, *_) in self._bins.items()
                    if now is None or now - opened > self.BIN_OPEN_S]:
            _, line, counts, sampled = self._bins.pop(key)
            line['n'] = dict(counts)
            if sampled:
                line['s'] = dict(sampled)
            self._storage.add('counts', line)

    def _switched(self, t, output, on, ending):
        if on:
            self._on_since.setdefault(output, (t, self._positions.at(t, ending)))
            return
        since, start = self._on_since.pop(output, (None, None))
        if since is None or not self._storage:
            return
        line = {'t': self._clock.iso(since), 'out': output + 1, 's': round(t - since, 3)}
        end = self._positions.at(t, ending)
        if start:
            line.update(lat=round(start[0], 7), lon=round(start[1], 7))
        if end:
            line.update(lat2=round(end[0], 7), lon2=round(end[1], 7))
        self._storage.add('outputs', line)

    def _summary(self):
        return {'ended': self._clock.iso(time.monotonic()),
                'counts': dict(self.totals.placed), 'no_position': dict(self.totals.unplaced),
                'points_capped': self.totals.capped, 'dropped': self._dropped}


class DetectionLog:
    """Logs what is detected, where, and which outputs were on, while detection
    or all outputs are on. Every method only queues: storage that is slow, full
    or gone never holds up detection."""

    # A run begins once the rig has moved this far with detection on
    STARTS_AFTER_M = 2.0
    # A fix wanders further than that while parked, so a run that never got
    # this far from where it began is thrown away when it ends
    KEEP_AFTER_M = 5.0
    MIN_DISTANCE_M = 0.5
    MIN_INTERVAL_S = 0.9       # just under 1, so a 1 Hz receiver loses no fix

    # track.jsonl key -> gps_data key
    FIELDS = {'speed': 'speed_kmh', 'heading': 'heading', 'alt': 'altitude',
              'acc': 'accuracy', 'hdop': 'hdop', 'fix': 'fix_quality'}

    def __init__(self, owl_name, outputs=None, view_m=VIEW_WIDTH_M, folder=None):
        """owl_name: a function returning this OWL's id (known only once the
        dashboard connection is up). outputs: how many it has. view_m: how
        wide the camera sees on the ground; a controller's own setting, sent
        with the position, wins."""
        self._owl_name = owl_name
        self._outputs = outputs
        self._view_m = view_m
        self._folder = folder
        self._outputs_on = set()   # kept up to date without a run too
        self._stretch = None       # None while detection is off
        self._last_stretch = None
        self._running = False      # a run has begun in this stretch
        self._origin = None        # (time, position) of the first fix since detection came on
        self._last = None          # (time, lat, lon) of the last track point kept
        self._furthest = 0.0       # metres from the origin, this run
        self._fix_at = None        # time of the last fix
        self._stopped = False
        self.path = None           # the current or last run's folder

    @property
    def recording(self):
        return self._running

    @property
    def keeping(self):
        """True once the current or last run has gone far enough to be kept."""
        return self.path is not None and self._furthest >= self.KEEP_AFTER_M

    @property
    def folder(self):
        """Where the runs are kept."""
        return self._folder or home_dir('maps', 'runs')

    def set_view(self, width):
        """How wide the camera sees, from the next run on."""
        if VIEW_LIMITS[0] <= width <= VIEW_LIMITS[1]:
            self._view_m = float(width)

    def update(self, detecting, gps, all_on=False):
        """Called from the state-sync loop. gps: Owl.gps_data, or None
        without a fix. all_on: every output is on, detecting or not."""
        if not (detecting or all_on):
            self._end()
            return
        stretch = self._stretch        # stop() can end the run from another thread
        if stretch is None:
            if self._stopped:
                return
            self._origin = self._last = None
            stretch = self._stretch = self._last_stretch = Stretch(Positions())
            stretch.set_view(self._view_m)
            stretch.start()
            self._outputs_already_on(stretch)
        if not gps or gps.get('latitude') is None or gps.get('longitude') is None:
            return
        now = time.monotonic()
        lat, lon = gps['latitude'], gps['longitude']
        t = self._fix_at = now - (gps.get('age_s') or 0.0)     # when the receiver had it
        stretch.put('fix', t, gps)
        if self._origin is None:
            self._origin = (t, gps)
            if gps.get('view_m'):
                self.set_view(gps['view_m'])
                stretch.set_view(self._view_m)
            return
        moved = metres(self._origin[1]['latitude'], self._origin[1]['longitude'], lat, lon)
        if not self._running:
            if moved < self.STARTS_AFTER_M:
                return
            self._begin(stretch, gps)
            stretch.put('track', self._origin[0], self._line(self._origin[1], detecting))
        elif (now - self._last[0] < self.MIN_INTERVAL_S
                or metres(self._last[1], self._last[2], lat, lon) < self.MIN_DISTANCE_M):
            return
        self._last = (now, lat, lon)
        self._furthest = max(self._furthest, moved)
        stretch.put('track', t, self._line(gps, detecting))

    def frame(self, frame):
        """Called from the detection loop, after the outputs are scheduled."""
        stretch = self._stretch
        if stretch is not None:
            stretch.put('frame', frame)

    def output(self, output, on):
        """An output has just switched. Called by the thread that did it."""
        (self._outputs_on.add if on else self._outputs_on.discard)(output)
        stretch = self._stretch
        if stretch is not None:
            stretch.put('output', time.monotonic(), output, on)

    def _outputs_already_on(self, stretch):
        """All outputs on switches them before the run begins."""
        now = time.monotonic()
        on = list(self._outputs_on)
        for output in on:
            stretch.put('output', now, output, True)
        for output in on:
            if output not in self._outputs_on:      # switched off meanwhile
                stretch.put('output', now, output, False)

    def status(self):
        """For the dashboards."""
        stretch = self._stretch
        if stretch is None:
            return {'on': False}
        totals = stretch.totals
        return {'on': True, 'recording': self._running,
                'position': (self._fix_at is not None
                             and time.monotonic() - self._fix_at <= Positions.MAX_GAP_S),
                'placed': sum(totals.placed.copy().values()),
                'no_position': sum(totals.unplaced.copy().values()),
                'capped': totals.capped, 'error': totals.error}

    def stop(self):
        """End the run and wait for its last lines (the OWL is stopping)."""
        self._stopped = True
        self._end()
        if self._last_stretch is not None:
            self._last_stretch.join(timeout=3)

    def _line(self, gps, detecting):
        line = {'lat': round(gps['latitude'], 7), 'lon': round(gps['longitude'], 7)}
        if not detecting:
            line['det'] = 0
        line.update({key: gps[source] for key, source in self.FIELDS.items()
                     if gps.get(source) is not None})
        return line

    def _begin(self, stretch, gps):
        clock = Clock(gps)
        started = clock.at(self._origin[0])
        local = started.astimezone()
        owl = self._owl_name()
        run_id = f"{local.strftime('%Y%m%d')}_{session_folder_name(local, owl, get_device_serial())}"
        self.path = self.folder / run_id
        info = {'format': FORMAT, 'id': run_id, 'owl': owl, 'day': local.strftime('%Y-%m-%d'),
                'started': _iso(started), 'clock': clock.source, 'view_m': self._view_m,
                'gps': gps.get('source'), 'outputs': self._outputs}
        self._furthest = 0.0
        self._running = True
        stretch.begin = (self.path, info, clock)

    def _end(self):
        stretch, self._stretch = self._stretch, None
        if stretch is not None:
            stretch.verdict = (KEEP if self._running and self._furthest >= self.KEEP_AFTER_M
                               else DISCARD)
        self._running = False
        self._fix_at = None


def read_run(path):
    """A run's run.json, or None when there is none that can be read."""
    try:
        with open(path / 'run.json', encoding='utf-8') as f:
            info = json.load(f)
        return info if isinstance(info, dict) else None
    except (OSError, ValueError):
        return None


def run_folders(folder):
    """The run folders under folder, oldest first."""
    try:
        return sorted(p for p in folder.iterdir() if p.is_dir())
    except OSError:
        return []


def _whole_lines(path):
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def close_cut_run(path, info):
    """End a run the OWL never got to end (a power cut): half a last line goes,
    and run.json gets its end and totals from what was saved. One that never
    left the spot is removed."""
    for name in FILES:
        with open(path / f'{name}.jsonl', 'ab+') as f:
            f.seek(0)
            data = f.read()
            f.truncate(data.rfind(b'\n') + 1)
    track = [line for line in _whole_lines(path / 'track.jsonl') if 'lat' in line and 'lon' in line]
    if not any(metres(track[0]['lat'], track[0]['lon'], p['lat'], p['lon'])
               >= DetectionLog.KEEP_AFTER_M for p in track):
        shutil.rmtree(path)
        return
    placed, unplaced = Counter(), Counter()
    for line in _whole_lines(path / 'counts.jsonl'):
        (placed if 'lat' in line else unplaced).update(line.get('n') or {})
    info.update(ended=track[-1].get('t'), counts=dict(placed), no_position=dict(unplaced), cut=True)
    write_json(path / 'run.json', info)


def write_json(path, data):
    """Whole or not at all, and on the disk when it returns."""
    temporary = path.with_name(path.name + '.tmp')
    with open(temporary, 'w', encoding='utf-8') as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)


class RunKeeper(threading.Thread):
    """Looks after the runs on this OWL: ends the ones a power cut left open
    and, on a rig, copies them all to the controller.

    One message at a time: {run, file, at, data} goes out, and the controller
    answers with how much of each file it holds, which is where the next one
    carries on. So a lost link, a restart at either end or an OWL that was
    off costs time, not data. A controller too old to answer is asked less and
    less often, with a message of a few hundred bytes."""

    CHUNK = 16 * 1024
    BETWEEN_S = 0.05               # leave the radio to the commands
    IDLE_S = 2.0
    ANSWER_S = 4.0
    LONGEST_WAIT_S = 60.0
    ROOM_MB = 1024                 # below this, runs the controller has are removed

    def __init__(self, log, send=None):
        """send(payload) -> True when it went out. None: not on a rig."""
        super().__init__(name='detection-runs', daemon=True)
        self._log = log
        self._send = send
        self._answers = queue.Queue(maxsize=20)
        self._stopping = threading.Event()
        self._held = {}            # run id -> the controller's last answer
        self._quiet = 0            # messages in a row without an answer
        self._tidied = 0.0

    def answer(self, payload):
        """The controller's answer. Called by the MQTT thread."""
        try:
            self._answers.put_nowait(payload)
        except queue.Full:
            pass

    def stop(self):
        self._stopping.set()

    def run(self):
        try:
            for path in run_folders(self._log.folder):
                info = read_run(path)
                if info and not info.get('ended') and path != self._log.path:
                    close_cut_run(path, info)
        except Exception:
            logger.exception('A detection run could not be closed')
        while self._send and not self._stopping.is_set():
            try:
                wait = self.step()
            except Exception:
                logger.exception('Detection runs are not reaching the controller')
                wait = self.LONGEST_WAIT_S
            self._stopping.wait(wait)

    def step(self):
        """Send what can be sent now. Returns how long to wait."""
        busy = False
        for path in self._to_send():
            message = self._next(path)
            if message is None:
                busy = busy or (path / SENT).exists()      # done: on to the next one
                continue
            if not self._exchange(message):
                self._quiet += 1
                return min(self.LONGEST_WAIT_S, self.IDLE_S * 2 ** min(self._quiet, 6))
            self._quiet = 0
            busy = True
        if time.monotonic() - self._tidied > 60:
            self._tidied = time.monotonic()
            self._make_room()
        return self.BETWEEN_S if busy else self.IDLE_S

    def _to_send(self):
        """The run going on now, then the oldest one not sent yet. A new run
        waits until it is sure to be kept."""
        now = self._log.path
        waiting = [p for p in run_folders(self._log.folder) if p != now and not (p / SENT).exists()]
        if self._log.keeping and (now / 'run.json').exists() and not (now / SENT).exists():
            return [now] + waiting[:1]
        return waiting[:1]

    def _next(self, path):
        """The next message for this run, or None when there is none."""
        info = read_run(path)
        if info is None:
            if path.exists():
                (path / SENT).touch()      # nothing in it that can be used
            return None
        held = self._held.get(path.name)
        if held is not None:
            if held.get('gone') or held.get('done'):
                (path / SENT).touch()
                self._held.pop(path.name)
                return None
            for name in FILES:
                at = (held.get('sizes') or {}).get(name, 0)
                data = self._read(path / f'{name}.jsonl', at)
                if data:
                    return {'run': path.name, 'file': name, 'at': at, 'data': data}
            if not info.get('ended'):
                return None
        return {'run': path.name, 'file': 'run', 'at': 0, 'data': json.dumps(info),
                'last': held is not None}

    def _read(self, path, at):
        try:
            with open(path, 'rb') as f:
                f.seek(at)
                data = f.read(self.CHUNK)
        except FileNotFoundError:
            return ''
        return data[:data.rfind(b'\n') + 1].decode('ascii', 'replace')

    def _exchange(self, message):
        while not self._answers.empty():
            self._answers.get_nowait()
        if not self._send(message):
            return False
        until = time.monotonic() + self.ANSWER_S
        while time.monotonic() < until and not self._stopping.is_set():
            try:
                answer = self._answers.get(timeout=max(0.01, until - time.monotonic()))
            except queue.Empty:
                return False
            if answer.get('run') == message['run']:
                if answer.get('full'):     # no room there: ask again later
                    return False
                self._held[message['run']] = answer
                return True
        return False

    def _make_room(self):
        """Remove the oldest runs the controller has when storage runs short."""
        for path in run_folders(self._log.folder):
            if shutil.disk_usage(path).free / 1024 ** 2 >= self.ROOM_MB:
                return
            if (path / SENT).exists() and path != self._log.path:
                shutil.rmtree(path)
                logger.info(f'Storage is short: removed a run the controller has: {path.name}')
