"""Maps made from detection runs (utils/detection_log.py).

The same on a standalone OWL and on a rig's controller: the runs are in
maps/runs/, either logged here or copied from each OWL, and a map is the runs
of one field on one day. maps/maps.json holds what a run does not: which map
it is in, the map's name, and where on the boom each OWL was.

Density is weeds for the ground looked at, so driving over the same ground
twice does not double it. Every place is worked out from the antenna's, the
direction of travel and the boom layout, so a corrected layout corrects the
maps already made.
"""

import configparser
import json
import logging
import math
import re
import shutil
import threading
import time
import uuid
import zlib
from collections import OrderedDict

import numpy as np

from utils.detection_log import FILES, VIEW_LIMITS, VIEW_WIDTH_M, read_run, run_folders, write_json
from utils.field_boundaries import BoundaryStore, latlon_to_local, local_to_latlon, point_in_rings

logger = logging.getLogger(__name__)

CELL_M = 2.0                 # the smallest density square
MAX_GAP_S = 3.0              # nothing was seen between fixes further apart than this
MAX_STEP_M = 60.0            # or this
SAMPLE_M = 0.5
NEAR_M = 100.0               # a run this close to a map of the same day belongs to it
LIVE_S = 20.0                # a run that has not ended is live while lines keep coming
# Weeds per square metre at which the next colour starts, everywhere a density
# is shown or exported
DENSITY_STEPS = (1.0, 4.0, 10.0)
DENSITY_COLOURS = ('#fdcc8a', '#fc8d59', '#d7301f', '#7f0000')
SEEN_COLOUR = '#b9c7d3'      # looked at, nothing found
# Single weeds, by their class's place in the map's list of classes
CLASS_COLOURS = ('#1565c0', '#7b1fa2', '#00796b', '#c2185b', '#5d4037', '#455a64', '#0097a7', '#827717')
ACCURACY = 'GPS error 2 to 3 m'
DAY = re.compile(r'\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])')
OWL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,62}')
RUN_ID = re.compile(r'\d{8}_[A-Za-z0-9][A-Za-z0-9_.-]{0,80}')

_HALF = 1 << 20              # a cell's column and row as one number


def pack(ix, iy):
    return ((np.asarray(ix, dtype=np.int64) + _HALF) << 21) | (np.asarray(iy, dtype=np.int64) + _HALF)


def unpack(key):
    return (key >> 21) - _HALF, (key & ((1 << 21) - 1)) - _HALF


def _cells(x, y):
    return pack(np.floor(x / CELL_M), np.floor(y / CELL_M))


def _seconds(stamps):
    """Epoch seconds for the log's UTC times; NaN when they cannot be read."""
    try:
        times = np.array([str(s).rstrip('Z') for s in stamps], dtype='datetime64[ms]')
    except ValueError:
        return np.full(len(stamps), np.nan)
    seconds = times.astype('int64') / 1000.0
    return np.where((seconds > 0) & (seconds < 2 ** 32), seconds, np.nan)


def _column(rows, key, default=np.nan):
    return np.array([default if row.get(key) is None else row[key] for row in rows], dtype=float)


def _placed_rows(rows, *more):
    keys = ('lat', 'lon') + more
    return [row for row in rows if all(row.get(key) is not None for key in keys)]


def _new_rows(path, at):
    """(lines added since byte `at`, where the next ones start). A line still
    being written, or damaged, is left out."""
    try:
        with open(path, 'rb') as f:
            f.seek(at)
            data = f.read()
    except OSError:
        return [], at
    end = data.rfind(b'\n') + 1
    if not end:
        return [], at
    lines = [line for line in data[:end].decode('utf-8', 'replace').split('\n') if line.strip()]
    try:
        rows = json.loads('[' + ','.join(lines) + ']')      # much faster than one by one
    except (ValueError, RecursionError):
        rows = []
        for line in lines:
            try:
                rows.append(json.loads(line))
            except (ValueError, RecursionError):
                continue
    return [_clean(row) for row in rows if isinstance(row, dict)], at + end


# The numbers a line can hold, and the furthest from 0 each can be
NUMBERS = {'lat': 90, 'lat2': 90, 'lon': 180, 'lon2': 180, 'hd': 360, 'det': 1, 'x': 1, 'w': 100, 'conf': 1}


def _is_number(value, limit=1e6):
    return isinstance(value, (int, float)) and abs(value) <= limit


def _clean(row):
    """A line without what cannot be true: lines come from other units, and
    one damaged by a power cut must not take the map with it."""
    for key, limit in NUMBERS.items():
        if key in row and not _is_number(row[key], limit):
            del row[key]
    for key in ('n', 's'):
        if isinstance(row.get(key), dict):
            row[key] = {name: n for name, n in row[key].items() if _is_number(n) and n >= 0}
        else:
            row.pop(key, None)
    return row


def _run_info(path):
    """A run's run.json with only what can be used, or {}."""
    info = read_run(path) or {}
    if not (_is_number(info.get('view_m')) and VIEW_LIMITS[0] <= info['view_m'] <= VIEW_LIMITS[1]):
        info.pop('view_m', None)
    if not (type(info.get('outputs')) is int and 0 < info['outputs'] <= 100):
        info.pop('outputs', None)
    for key in ('owl', 'started', 'ended', 'gps', 'day'):
        if not isinstance(info.get(key), (str, type(None))):
            info.pop(key)
    if info and not DAY.fullmatch(info.get('day') or ''):
        info['day'] = f'{path.name[:4]}-{path.name[4:6]}-{path.name[6:8]}'
    return info


class Sums:
    """Amounts added up per key."""

    def __init__(self):
        self.keys = np.empty(0, dtype=np.int64)
        self.values = np.empty(0)

    def add(self, keys, values):
        if not len(keys):
            return
        self.keys, at = np.unique(np.concatenate([self.keys, keys]), return_inverse=True)
        self.values = np.bincount(at, weights=np.concatenate([self.values, values]))


class Ground:
    """The ground driven over, in m²: `driven` counts every pass, `mapped`
    counts each place once.

    Fixed marks 0.5 m apart say which ground is new: `passed` is how often one
    was driven over, and `marks` has a bit for each, 16 to a square."""

    MARK_M = CELL_M / 4

    def __init__(self):
        self.driven, self.passed = 0.0, 0
        self.keys = np.empty(0, dtype=np.int64)
        self.marks = np.empty(0, dtype=np.uint16)

    def _join(self, keys, marks):
        keys, at = np.unique(np.concatenate([self.keys, keys]), return_inverse=True)
        joined = np.zeros(len(keys), dtype=np.uint16)
        np.bitwise_or.at(joined, at, np.concatenate([self.marks, marks]))
        self.keys, self.marks = keys, joined

    def add(self, m2, x, y):
        """Ground of m2, and the marks inside it: one for each time it was
        driven over."""
        self.driven += m2
        self.passed += len(x)
        ix, iy = np.floor(x / self.MARK_M).astype(np.int64), np.floor(y / self.MARK_M).astype(np.int64)
        self._join(pack(ix >> 2, iy >> 2), np.left_shift(1, (ix & 3) + 4 * (iy & 3)).astype(np.uint16))

    def join(self, other):
        self.driven += other.driven
        self.passed += other.passed
        self._join(other.keys, other.marks)

    @property
    def mapped(self):
        once = int(np.unpackbits(self.marks.view(np.uint8)).sum())
        return self.driven * once / self.passed if self.passed else self.driven


def owl_offsets(layout):
    """{owl: metres right of the middle of the boom} for a layout: evenly
    spaced in order unless set one by one."""
    order = layout.get('order') or []
    width = layout.get('width') or 0.0
    even = {owl: width * ((i + 0.5) / len(order) - 0.5) for i, owl in enumerate(order)}
    offsets = layout.get('offsets') or {}
    return {owl: float(offsets.get(owl, at)) for owl, at in even.items()}


def read_layout(path):
    """The boom layout in a CONTROLLER.ini: [GPS] boom_width and [Boom]. What
    was never set is None (view) or 0."""
    config = configparser.ConfigParser()
    try:
        config.read(path, encoding='utf-8')
    except (configparser.Error, UnicodeDecodeError):
        logger.error(f'{path} could not be read: maps are made without a boom layout')

    def number(section, key, default):
        try:
            return config.getfloat(section, key, fallback=default)
        except ValueError:
            return default
    offsets = {}
    for part in config.get('Boom', 'offsets', fallback='').split(','):
        owl, _, metres = part.rpartition(':')
        try:
            offsets[owl.strip()] = float(metres)
        except ValueError:
            continue
    return {'width': number('GPS', 'boom_width', 12.0),
            'order': [o.strip() for o in config.get('Boom', 'order', fallback='').split(',') if o.strip()],
            'offsets': offsets, 'view': number('Boom', 'view_width', None),
            'behind': number('Boom', 'behind', 0.0), 'right': number('Boom', 'right', 0.0)}


def read_not_weeds(path):
    """[Maps] not_weeds in a CONTROLLER.ini: the classes left out of the weed
    count. It changes counts only, never what is acted on or mapped."""
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read(path, encoding='utf-8')
    except (configparser.Error, UnicodeDecodeError):
        logger.error(f'{path} could not be read: every class counts as a weed')
    return [name.strip() for name in config.get('Maps', 'not_weeds', fallback='').split(',') if name.strip()]


def mark_weeds(found, not_weeds):
    """A map's summary with `weed` on each class. A marked class also changes
    the version, so that a copy or a file with the old counts is replaced."""
    names = {name.lower() for name in not_weeds}
    classes = [dict(c, weed=c['name'].strip().lower() not in names) for c in found['classes']]
    marked = dict(found, classes=classes)
    others = sorted(c['name'] for c in classes if not c['weed'])
    if others and 'version' in found:
        marked['version'] += f'-{zlib.crc32(json.dumps(others).encode()):x}'
    return marked


def layout_sections(layout, rig):
    """The same as settings to write. Only a rig has an order and a width."""
    boom = {'view_width': _plain(layout['view']), 'behind': _plain(layout['behind']),
            'right': _plain(layout['right'])}
    if not rig:
        return {'Boom': boom}
    boom['order'] = ', '.join(layout['order'])
    boom['offsets'] = ', '.join(f'{owl}: {_plain(at)}' for owl, at in layout['offsets'].items())
    return {'GPS': {'boom_width': _plain(layout['width'])}, 'Boom': boom}


def _plain(number):
    return '' if number is None else f'{number:g}'


def clean_layout(data):
    """A layout someone sent, checked. MapError says what is wrong with it."""

    def number(key, low, high, text):
        value = data.get(key)
        if value is None and key == 'view':
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise MapError(text)
        return round(float(value), 2)
    order, offsets = data.get('order') or [], data.get('offsets') or {}
    if (not isinstance(order, list) or len(set(map(str, order))) != len(order) or len(order) > 64
            or not all(isinstance(o, str) and OWL_ID.fullmatch(o) for o in order)):
        raise MapError('List each OWL once')
    if not isinstance(offsets, dict):
        raise MapError('Enter OWL positions in metres')
    kept = {}
    for owl, metres in offsets.items():
        if owl in order:
            if isinstance(metres, bool) or not isinstance(metres, (int, float)) or not -50 <= metres <= 50:
                raise MapError('Enter OWL positions in metres')
            kept[owl] = round(float(metres), 2)
    return {'width': number('width', 0.5, 60, 'Boom width is 0.5 to 60 m'), 'order': order, 'offsets': kept,
            'view': number('view', *VIEW_LIMITS, 'Camera view width is 0.1 to 10 m'),
            'behind': number('behind', -30, 30, 'Antenna distance: 30 m at most'),
            'right': number('right', -30, 30, 'Antenna distance: 30 m at most')}


class Place:
    """Where one OWL looked, from the antenna: `right` and `forward` metres to
    the middle of its view, of which it keeps `left` to `end`. An OWL with its
    own receiver is where its antenna is."""

    def __init__(self, layout, info):
        layout = layout or {}
        # On a rig, an OWL with its own receiver: the antenna is on that OWL
        own = info.get('gps') == 'serial' and bool(layout.get('order') or layout.get('offsets'))
        logged = info.get('view_m') or VIEW_WIDTH_M
        self.view = layout.get('view') or logged
        offsets = {} if own else owl_offsets(layout)
        owl = info.get('owl')
        at = offsets.get(owl, 0.0)
        self.known = own or owl in offsets
        self.left, self.end = -self.view / 2, self.view / 2
        if owl in offsets:
            # Two OWLs that see the same strip each keep their half of it
            for other in offsets.values():
                if 0 < at - other < self.view:
                    self.left = max(self.left, (other - at) / 2)
                elif 0 < other - at < self.view:
                    self.end = min(self.end, (other - at) / 2)
        self.right = 0.0 if own else at + (layout.get('right') or 0.0)
        self.forward = 0.0 if own else -(layout.get('behind') or 0.0)
        self.width = self.end - self.left
        self.share = self.width / self.view    # a count is of the whole picture
        self.sampled = logged / self.view      # one made without tracking, of a picture this wide

    def move(self, x, y, heading, right=0.0):
        """Antenna positions moved to the view, `right` metres across it."""
        angle = np.radians(heading)
        across = self.right + right
        return (x + np.cos(angle) * across + np.sin(angle) * self.forward,
                y - np.sin(angle) * across + np.cos(angle) * self.forward)


class RunMap:
    """One run on the map: what it adds up to so far. Reads only the lines
    added since last time."""

    def __init__(self, path, origin, layout):
        self.path = path
        self.origin = origin
        self.info = _run_info(path)
        self.place = Place(layout, self.info)
        self._at = dict.fromkeys(FILES, 0)
        self._last = None                  # the last track line
        self.classes = []
        self.track = []                    # one (n, 2) array per unbroken stretch
        self.seen = Sums()                 # cell -> m² looked at
        self.ground = Ground()             # driven over, detecting or not
        self.weeds = {}                    # class -> Sums: cell -> weeds
        self.unplaced = {}
        self.points = []                   # arrays of (x, y, class, confidence, time, width)
        self.outputs_m2 = 0.0
        self.distance = 0.0
        self.seconds = np.empty(0, dtype=np.int64)
        self.first = self.latest = None    # epoch seconds
        self.box = None                    # min x, min y, max x, max y

    def refresh(self):
        self.info = _run_info(self.path) or self.info
        for name, read in (('track', self._read_track), ('counts', self._read_counts),
                           ('points', self._read_points), ('outputs', self._read_outputs)):
            rows, self._at[name] = _new_rows(self.path / f'{name}.jsonl', self._at[name])
            if rows:
                read(rows)

    def _xy(self, rows, lat='lat', lon='lon'):
        return latlon_to_local(_column(rows, lat), _column(rows, lon), *self.origin)

    def _index(self, name):
        name = str(name)
        if name not in self.classes:
            self.classes.append(name)
        return self.classes.index(name)

    def _read_track(self, rows):
        rows = _placed_rows(rows)
        if not rows:
            return
        joined = self._last is not None
        if joined:
            rows = [self._last] + rows
        self._last = rows[-1]
        x, y = self._xy(rows)
        t = _seconds([r.get('t') for r in rows])
        known = t[~np.isnan(t)]
        if len(known):
            self.first = float(known[0]) if self.first is None else self.first
            self.latest = float(known[-1])
        self._widen(x, y)
        dx, dy, dt = np.diff(x), np.diff(y), np.diff(t)
        length = np.hypot(dx, dy)
        whole = (dt > 0) & (dt <= MAX_GAP_S) & (length > 0) & (length <= MAX_STEP_M)
        for n, piece in enumerate(np.split(np.column_stack([x, y]), np.flatnonzero(~whole) + 1)):
            if n == 0 and joined:
                self.track[-1] = np.vstack([self.track[-1], piece[1:]])
            else:
                self.track.append(piece)
        if not whole.any():
            return
        self.distance += float(length[whole].sum())
        began = np.floor(t[:-1][whole]).astype(np.int64)
        lasted = np.ceil(dt[whole])
        self.seconds = np.unique(np.concatenate(
            [self.seconds] + [(began + k)[lasted > k] for k in range(int(MAX_GAP_S))]))
        self._cover(x[:-1][whole], y[:-1][whole], dx[whole], dy[whole], length[whole],
                    _column(rows, 'det', 1.0)[1:][whole] > 0)

    def _cover(self, x, y, dx, dy, length, detecting):
        """The strip looked at, as small rectangles along and across it."""
        steps = np.maximum(1, np.ceil(length / SAMPLE_M)).astype(int)
        step = np.repeat(np.arange(len(steps)), steps)
        part = (np.arange(steps.sum()) - np.repeat(np.cumsum(steps) - steps, steps) + 0.5) / steps[step]
        px, py = x[step] + dx[step] * part, y[step] + dy[step] * part
        heading = np.degrees(np.arctan2(dx, dy))[step]
        strips = self._strips()
        area = length[step] / steps[step] * self.place.width / len(strips)
        looked = detecting[step]
        cells = np.concatenate([_cells(*self.place.move(px, py, heading, right)) for right in strips])
        self.seen.add(cells, np.tile(np.where(looked, area, 0.0), len(strips)))
        self._mark(x, y, dx / length, dy / length, length)

    def _mark(self, x, y, east, north, length):
        """The marks inside the strip. It is cut into boxes smaller than half
        the space between marks, so a box holds at most the mark nearest to
        its middle, and no two boxes hold the same one."""
        size, width = Ground.MARK_M / 2, self.place.width
        steps = np.maximum(1, np.ceil(length / size)).astype(int)
        step = np.repeat(np.arange(len(steps)), steps)
        part = np.arange(steps.sum()) - np.repeat(np.cumsum(steps) - steps, steps)
        long, strips = (length / steps)[step], max(1, math.ceil(width / size))
        wide = width / strips
        x, y = self.place.move(x, y, np.degrees(np.arctan2(east, north)))
        x, y, east, north = x[step], y[step], east[step], north[step]
        held = []
        for k in range(strips):
            along, across = (part + 0.5) * long, self.place.left + (k + 0.5) * wide
            mx, my = ((np.floor(v / Ground.MARK_M) + 0.5) * Ground.MARK_M for v in (
                x + east * along + north * across, y + north * along - east * across))
            forward = (mx - x) * east + (my - y) * north - part * long
            right = (mx - x) * north - (my - y) * east - (across - wide / 2)
            inside = (forward >= 0) & (forward < long) & (right >= 0) & (right < wide)
            held.append((mx[inside], my[inside]))
        self.ground.add(float(length.sum()) * width, *(np.concatenate(v) for v in zip(*held)))

    def _strips(self):
        """Metres across the view of narrow strips that make up its width."""
        across = max(1, math.ceil(self.place.width / SAMPLE_M))
        return [self.place.left + self.place.width * (k + 0.5) / across for k in range(across)]

    def _widen(self, x, y):
        box = [x.min(), y.min(), x.max(), y.max()]
        if self.box is not None:
            box = [min(box[0], self.box[0]), min(box[1], self.box[1]),
                   max(box[2], self.box[2]), max(box[3], self.box[3])]
        self.box = [float(v) for v in box]

    def _in_view(self, rows, right=0.0):
        """Where the view was for lines with an antenna position. Without a
        direction, the antenna's own place."""
        x, y = self._xy(rows)
        heading = _column(rows, 'hd')
        known = ~np.isnan(heading)
        mx, my = self.place.move(x, y, np.where(known, heading, 0.0), right)
        return np.where(known, mx, x), np.where(known, my, y)

    def _read_counts(self, rows):
        placed = _placed_rows(rows)
        if placed:
            # A count does not say where across the view: it is spread over it,
            # as the ground looked at is
            strips = [_cells(*self._in_view(placed, right)) for right in self._strips()]
            found = {}
            for i, row in enumerate(placed):
                for name, n in self._weeds_in(row):
                    lines, values = found.setdefault(name, ([], []))
                    lines.append(i)
                    values.append(n / len(strips))
            for name, (lines, values) in found.items():
                self.weeds.setdefault(name, Sums()).add(
                    np.concatenate([cells[lines] for cells in strips]), np.tile(values, len(strips)))
        for row in rows:
            if row.get('lat') is None:
                for name, n in self._weeds_in(row):
                    self.unplaced[name] = self.unplaced.get(name, 0.0) + n

    def _weeds_in(self, row):
        sampled = row.get('s') or {}
        for name, n in (row.get('n') or {}).items():
            loose = sampled.get(name, 0)
            yield name, ((n - loose) + loose * self.place.sampled) * self.place.share

    def _read_points(self, rows):
        rows = _placed_rows(rows)
        right = _column(rows, 'x', 0.0) * self.place.view
        inside = (right >= self.place.left - 1e-6) & (right <= self.place.end + 1e-6)
        rows = [row for row, keep in zip(rows, inside) if keep]
        if not rows:
            return
        x, y = self._in_view(rows, right[inside])
        self.points.append(np.column_stack([
            x, y, [self._index(r.get('cls')) for r in rows], _column(rows, 'conf'),
            _seconds([r.get('t') for r in rows]), _column(rows, 'w') * self.place.view]))

    def _read_outputs(self, rows):
        rows = _placed_rows(rows, 'lat2', 'lon2')
        outputs = self.info.get('outputs')
        if not rows or not outputs:
            return
        x, y = self._xy(rows)
        x2, y2 = self._xy(rows, 'lat2', 'lon2')
        self.outputs_m2 += float(np.hypot(x2 - x, y2 - y).sum()) * self.place.width / outputs


class Merged:
    """The runs of one map together."""

    def __init__(self, record, runs):
        self.record = record
        self.origin = record['origin']
        self.runs = runs
        # An area means something once someone has said how wide the cameras see
        self.width_set = bool((record.get('layout') or {}).get('view'))
        self.seen, self.ground = Sums(), Ground()
        self.weeds, self.unplaced = {}, {}
        for run in runs:
            self.seen.add(run.seen.keys, run.seen.values)
            self.ground.join(run.ground)
            for name, sums in run.weeds.items():
                self.weeds.setdefault(name, Sums()).add(sums.keys, sums.values)
            for name, n in run.unplaced.items():
                self.unplaced[name] = self.unplaced.get(name, 0.0) + n
        self.classes = sorted(set(self.weeds) | set(self.unplaced), key=lambda n: (-self.count(n), n))

    def count(self, name):
        """Weeds of a class, on the map or not."""
        return (self.weeds[name].values.sum() if name in self.weeds else 0.0) + self.unplaced.get(name, 0.0)

    def _wanted(self, classes):
        return [n for n in self.classes if classes is None or n in classes]

    # ---- what the map amounts to ----
    def summary(self):
        now = time.time()
        owls, distance = {}, {}
        on_the_rig = {run.info.get('owl') for run in self.runs if run.info.get('gps') != 'serial'}
        for run in self.runs:
            name = run.info.get('owl') or ''
            owl = owls.setdefault(name, {'complete': True, 'live': False, 'placed': True})
            live = is_live(run.path, run.info, now)
            owl['live'] |= live
            owl['complete'] &= bool(run.info.get('ended')) or live
            owl['placed'] &= run.place.known or len(on_the_rig) < 2
            distance[name] = distance.get(name, 0.0) + run.distance
        covered = self.ground.mapped
        outputs = min(self.ground.driven, sum(run.outputs_m2 for run in self.runs))    # every pass, as driven is
        firsts = [run.first for run in self.runs if run.first is not None]
        lasts = [run.latest for run in self.runs if run.latest is not None]
        seconds = [run.seconds for run in self.runs]
        return {
            'started_at': _iso(min(firsts)) if firsts else None,
            'ended_at': _iso(max(lasts)) if lasts else None,
            'live': any(owl['live'] for owl in owls.values()),
            'area_ha': round(covered / 1e4, 3) if self.width_set else None,              # each place once
            'area_driven_ha': round(self.ground.driven / 1e4, 3) if self.width_set else None,   # every pass
            'outputs_on_ha': round(outputs / 1e4, 3) if self.width_set else None,
            'distance_km': round(max(distance.values(), default=0.0) / 1000, 2),
            'time_s': len(np.unique(np.concatenate(seconds))) if seconds else 0,
            'classes': [{'name': name,
                         'count': int(round(self.weeds[name].values.sum())) if name in self.weeds else 0,
                         'no_position': int(round(self.unplaced.get(name, 0.0)))} for name in self.classes],
            'owls': [dict(id=name, **owl) for name, owl in sorted(owls.items())],
            'box': self.box(),
        }

    def box(self):
        """[south, west, north, east], or None."""
        boxes = [run.box for run in self.runs if run.box]
        if not boxes:
            return None
        south, west = local_to_latlon(min(b[0] for b in boxes), min(b[1] for b in boxes), *self.origin)
        north, east = local_to_latlon(max(b[2] for b in boxes), max(b[3] for b in boxes), *self.origin)
        return [round(v, 6) for v in (south, west, north, east)]

    # ---- layers ----
    def cells(self, classes=None, size=CELL_M):
        """(column, row, m² looked at, weeds) of every square looked at or
        with a weed in it. size: 2 m times a power of two."""
        shift = int(round(math.log2(size / CELL_M)))
        seen, weeds = Sums(), Sums()
        seen.add(self._coarser(self.seen.keys, shift), self.seen.values)
        for name in self._wanted(classes):
            if name in self.weeds:
                weeds.add(self._coarser(self.weeds[name].keys, shift), self.weeds[name].values)
        keys = np.union1d(seen.keys[seen.values > 0], weeds.keys)
        looked, found = np.zeros(len(keys)), np.zeros(len(keys))
        in_both = np.isin(seen.keys, keys)
        looked[np.searchsorted(keys, seen.keys[in_both])] = seen.values[in_both]
        found[np.searchsorted(keys, weeds.keys)] = weeds.values
        ix, iy = unpack(keys)
        return ix, iy, looked, found

    @staticmethod
    def _coarser(keys, shift):
        ix, iy = unpack(keys)
        return pack(ix >> shift, iy >> shift)

    @staticmethod
    def density(looked, weeds, size=CELL_M):
        """Weeds per m². A square only clipped by the view counts as a quarter
        seen: one weed on a sliver is not a dense square."""
        return weeds / np.maximum(looked, size ** 2 / 4)

    def points(self, classes=None, box=None, limit=None):
        """(x, y, class, confidence, time, width) of single weeds, and the
        class names. box: [south, west, north, east]. Over the limit, classes
        with few weeds keep all of theirs."""
        wanted = self._wanted(classes)
        parts = []
        for run in self.runs:
            index = np.array([wanted.index(n) if n in wanted else -1 for n in run.classes])
            for part in run.points:
                part = part.copy()
                part[:, 2] = index[part[:, 2].astype(int)]
                parts.append(part[part[:, 2] >= 0])
        points = np.vstack(parts) if parts else np.empty((0, 6))
        if box is not None:
            west, south = latlon_to_local(box[0], box[1], *self.origin)
            east, north = latlon_to_local(box[2], box[3], *self.origin)
            points = points[(points[:, 0] >= west) & (points[:, 0] <= east)
                            & (points[:, 1] >= south) & (points[:, 1] <= north)]
        if limit is not None and len(points) > limit:
            points = self._thin(points, limit)
        return points, wanted

    @staticmethod
    def _thin(points, limit):
        kept, left = [], limit
        groups = sorted((points[points[:, 2] == c] for c in np.unique(points[:, 2])), key=len)
        for i, group in enumerate(groups):
            share = max(1, left // (len(groups) - i))
            if len(group) > share:
                group = group[np.linspace(0, len(group) - 1, share).astype(int)]
            kept.append(group)
            left -= len(group)
        return np.vstack(kept)

    def tracks(self):
        """[(owl, (n, 2) array)] of the antenna's lines."""
        return [(run.info.get('owl') or '', line) for run in self.runs for line in run.track if len(line) > 1]

    def patches(self, classes=None, size=CELL_M):
        """Squares with weeds, together where no more than one empty square
        separates them: [{rings, count, area_m2, density}], largest count first."""
        ix, iy, _, found = self.cells(classes, size)
        left = {(int(x), int(y)): float(n) for x, y, n in zip(ix, iy, found) if n > 0}
        near = [(a, b) for a in range(-2, 3) for b in range(-2, 3) if (a, b) != (0, 0)]
        patches = []
        while left:
            start = next(iter(left))
            members, waiting = {start: left.pop(start)}, [start]
            while waiting:
                x, y = waiting.pop()
                for a, b in near:
                    other = (x + a, y + b)
                    if other in left:
                        members[other] = left.pop(other)
                        waiting.append(other)
            weeds, area = sum(members.values()), len(members) * size ** 2
            patches.append({'rings': [[(x * size, y * size) for x, y in ring]
                                      for ring in _outlines(set(members))],
                            'count': weeds, 'area_m2': area, 'density': weeds / area})
        return sorted(patches, key=lambda p: -p['count'])


def _outlines(cells):
    """The outlines of a set of squares, as closed rings of corners: outer
    ones anticlockwise, holes clockwise."""
    edges = {}
    for x, y in cells:
        for beside, a, b in (((x, y - 1), (x, y), (x + 1, y)), ((x + 1, y), (x + 1, y), (x + 1, y + 1)),
                             ((x, y + 1), (x + 1, y + 1), (x, y + 1)), ((x - 1, y), (x, y + 1), (x, y))):
            if beside not in cells:
                edges.setdefault(a, []).append(b)
    rings = []
    while edges:
        start = at = next(iter(edges))
        ring, came = [start], None
        while True:
            ways = edges[at]
            to = ways[0]
            if len(ways) > 1 and came is not None:
                # Squares touching at a corner: turn left, to stay on this one
                left = (at[0] - came[1], at[1] + came[0])
                to = left if left in ways else to
            ways.remove(to)
            if not ways:
                del edges[at]
            step = (to[0] - at[0], to[1] - at[1])
            if step == came:
                ring[-1] = to              # straight on: no corner here
            else:
                ring.append(to)
            at, came = to, step
            if at == start:
                break
        if came == (ring[1][0] - start[0] and math.copysign(1, ring[1][0] - start[0]),
                    ring[1][1] - start[1] and math.copysign(1, ring[1][1] - start[1])):
            ring = ring[1:-1] + [ring[1]]      # began in the middle of a side
        rings.append(ring)
    return rings


def _iso(seconds):
    if math.isnan(seconds):
        return None
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(seconds))


def is_live(path, info, now=None):
    if info.get('ended'):
        return False
    latest = 0.0
    for name in FILES:
        try:
            latest = max(latest, (path / f'{name}.jsonl').stat().st_mtime)
        except OSError:
            pass
    return (now or time.time()) - latest < LIVE_S


class MapError(Exception):
    """What went wrong, in words to show, and the HTTP status for it."""

    def __init__(self, text, status=400):
        super().__init__(text)
        self.status = status


class MapStore:
    """The maps under one maps/ folder.

    _lock guards the index and is never held while a map is worked out, so a
    copy arriving from an OWL does not wait for it; _work guards the runs held
    in memory and is never held while waiting for _lock."""

    KEPT = 3                       # maps held ready in memory
    MIN_FREE_MB, LOW_MB = 500, 1024
    MAX_PIECE = 64 * 1024
    MAX_GONE = 5000
    TEXTS = {'name': 80, 'field': 80, 'product': 200, 'rate': 100}

    def __init__(self, folder, layout=None):
        """layout(): the boom layout new maps are made with."""
        self.folder = folder
        self.runs_folder = folder / 'runs'
        self.fields = BoundaryStore(str(folder / 'fields'))
        self.layout = layout or dict
        self._lock = threading.RLock()
        self._work = threading.Lock()
        self._ready = OrderedDict()        # map id -> {run id: RunMap}
        self._summaries = {}               # map id -> (version, summary)
        self._index = self._read_index()
        without = [r for r in self._index['maps'] if 'uid' not in r]
        for record in without:
            record['uid'] = uuid.uuid4().hex
        if without:
            self._save()

    # ---- the index ----
    def _read_index(self):
        try:
            with open(self.folder / 'maps.json', encoding='utf-8') as f:
                index = json.load(f)
            return {'maps': list(index['maps']), 'gone': list(index.get('gone', [])),
                    'numbers': dict(index.get('numbers', {}))}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            logger.error('maps.json could not be read: the maps are made again, without their names')
        return {'maps': [], 'gone': [], 'numbers': {}}

    def _save(self):
        write_json(self.folder / 'maps.json', self._index)

    def _find(self, map_id):
        for record in self._index['maps']:
            if record['id'] == map_id:
                return record
        raise MapError('Map not found', 404)

    # ---- which run is in which map ----
    def _take_in_new_runs(self):
        known = {run for record in self._index['maps'] for run in record['runs']}
        known.update(self._index['gone'])
        fields = self.fields.list_boundaries()
        changed = False
        for path in run_folders(self.runs_folder):
            if path.name in known:
                continue
            try:
                changed |= self._assign(path, fields)
            except Exception:              # the other runs still get their map
                logger.exception(f'{path.name} could not be read')
        # A run often starts at the gate, and a boundary can be added later
        for record in self._index['maps']:
            if fields and not record.get('field') and record.get('box'):
                box = record['box']
                record['field'] = self._field_at(fields, (box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
                changed |= record['field'] is not None
        if changed:
            self._save()

    @staticmethod
    def _field_at(fields, lat, lon):
        return next((f['name'] for f in fields if point_in_rings(lat, lon, f['rings'])), None)

    def _assign(self, path, fields):
        """Put a run in the map of its field and day. It stays there until
        someone moves it. False while it has no position yet."""
        info = _run_info(path)
        rows = _placed_rows(_new_rows(path / 'track.jsonl', 0)[0]) if info else []
        if not rows:
            return False
        middle = rows[len(rows) // 2]
        field = self._field_at(fields, middle['lat'], middle['lon'])
        day = info['day']
        same_day = [r for r in self._index['maps'] if r['day'] == day]
        home = next((r for r in same_day if field and r.get('field') == field), None)
        if home is None:
            home = next((r for r in same_day if not (field and r.get('field'))
                         and self._distance(r, middle) <= NEAR_M), None)
        if home is None:
            # Ground mapped before keeps the name it was given
            field = field or next((r['field'] for r in reversed(self._index['maps'])
                                   if r.get('field') and self._distance(r, middle) <= 0), None)
            home = {'id': self._new_id(day), 'uid': uuid.uuid4().hex, 'day': day, 'field': None, 'runs': [], 'box': None,
                    'origin': [rows[0]['lat'], rows[0]['lon']], 'layout': dict(self.layout())}
            self._index['maps'].append(home)
        home['field'] = home.get('field') or field
        home['runs'].append(path.name)
        lats, lons = [r['lat'] for r in rows], [r['lon'] for r in rows]
        self._widen(home, [min(lats), min(lons), max(lats), max(lons)])
        return True

    def _new_id(self, day):
        """Never one that was used before, also when that map is deleted."""
        day = re.sub(r'\D', '', day)
        number = self._index['numbers'][day] = self._index['numbers'].get(day, 0) + 1
        return f'{day}-{number}'

    @staticmethod
    def _widen(record, box):
        old = record.get('box')
        record['box'] = box if not old else [min(box[0], old[0]), min(box[1], old[1]),
                                             max(box[2], old[2]), max(box[3], old[3])]

    @staticmethod
    def _distance(record, at):
        """Metres from a position to the box round a map, 0 inside it."""
        box = record.get('box')
        if not box:
            return math.inf
        x1, y1 = latlon_to_local(box[0], box[1], at['lat'], at['lon'])
        x2, y2 = latlon_to_local(box[2], box[3], at['lat'], at['lon'])
        return math.hypot(max(x1, 0.0, -x2), max(y1, 0.0, -y2))

    # ---- reading ----
    def merged(self, map_id):
        """A map's runs together, up to date."""
        with self._lock:
            record = dict(self._find(map_id))
            runs = self._ready.pop(map_id, {})
            self._ready[map_id] = runs
            while len(self._ready) > self.KEPT:
                self._ready.popitem(last=False)
        with self._work:
            for run_id in record['runs']:
                try:
                    if run_id not in runs:
                        runs[run_id] = RunMap(self.runs_folder / run_id, record['origin'], record.get('layout'))
                    runs[run_id].refresh()
                except Exception:          # the other runs are still a map
                    logger.exception(f'{run_id} could not be read')
                    runs.pop(run_id, None)
            return Merged(record, [runs[r] for r in record['runs'] if r in runs and runs[r].info])

    def version(self, record):
        """Changes whenever anything that goes into the map does."""
        size = 0
        for run_id in record['runs']:
            for name in [f'{n}.jsonl' for n in FILES] + ['run.json']:
                try:
                    size += (self.runs_folder / run_id / name).stat().st_size
                except OSError:
                    pass
        rest = json.dumps([record.get(k) for k in ('runs', 'layout', *self.TEXTS)], sort_keys=True)
        return f'{size:x}-{zlib.crc32(rest.encode()):x}'

    def describe(self, record):
        """A map as the screens list it."""
        version = self.version(record)
        made, summary = self._summaries.get(record['id'], (record.get('summary_of'), record.get('summary')))
        if made != version or summary is None or summary['live']:
            summary = self.merged(record['id']).summary()
            with self._lock:
                self._summaries[record['id']] = (version, summary)
                if summary['box']:
                    self._widen(record, summary['box'])
                if not summary['live']:
                    record['summary'], record['summary_of'] = summary, version
                    self._save()
        return {'id': record['id'], 'uid': record['uid'], 'name': title(record), 'field': record.get('field'),
                'date': record['day'], 'product': record.get('product'), 'rate': record.get('rate'),
                'runs': len(record['runs']), 'version': version, **summary}

    def maps(self):
        """Every map, newest first."""
        with self._lock:
            self._take_in_new_runs()
            records = [r for r in self._index['maps'] if r['runs']]
        found = []
        for record in records:
            try:
                found.append(self.describe(record))
            except MapError:
                continue                   # deleted meanwhile
        return sorted(found, key=lambda m: (m['date'], m['started_at'] or ''), reverse=True)

    def details(self, map_id):
        with self._lock:
            self._take_in_new_runs()
            record = self._find(map_id)
        runs = []
        for run_id in record['runs']:
            info = _run_info(self.runs_folder / run_id)
            runs.append({'id': run_id, 'owl': info.get('owl'), 'started_at': info.get('started'),
                         'ended_at': info.get('ended')})
        return dict(self.describe(record), run_list=runs, layout=record.get('layout') or {})

    def boundary(self, field):
        """The [lon, lat] rings of a field, or None."""
        return next((f['rings'] for f in self.fields.list_boundaries() if field and f['name'] == field), None)

    # ---- changing ----
    def change(self, map_id, values):
        texts = {}
        for key, longest in self.TEXTS.items():
            if key in values:
                if not isinstance(values[key], (str, type(None))):
                    raise MapError('Enter text')
                texts[key] = ' '.join((values[key] or '').split())[:longest] or None
        with self._lock:
            record = self._find(map_id)
            record.update(texts)
            self._save()
        return self.describe(record)

    def join(self, map_ids):
        """Put maps of one day together, into the first."""
        with self._lock:
            records = [self._find(i) for i in dict.fromkeys(map_ids)]
            if len(records) < 2:
                raise MapError('Choose two maps or more')
            if len({r['day'] for r in records}) > 1:
                raise MapError('Choose maps of the same day')
            home = records[0]
            for record in records[1:]:
                home['runs'] = home['runs'] + record['runs']
                for key in self.TEXTS:
                    home[key] = home.get(key) or record.get(key)
                if record.get('box'):
                    self._widen(home, record['box'])
                self._index['maps'].remove(record)
                self._forget(record['id'])
            self._save()
        return self.describe(home)

    def split(self, map_id, run_ids):
        """Move runs out into a map of their own."""
        with self._lock:
            record = self._find(map_id)
            moving = [r for r in record['runs'] if r in run_ids]
            if not moving or len(moving) == len(record['runs']):
                raise MapError('Leave at least one run in this map')
            record['runs'] = [r for r in record['runs'] if r not in moving]
            new = {'id': self._new_id(record['day']), 'uid': uuid.uuid4().hex, 'day': record['day'], 'field': record.get('field'),
                   'runs': moving, 'box': record.get('box'), 'origin': record['origin'],
                   'layout': record.get('layout')}
            self._index['maps'].append(new)
            self._forget(record['id'])
            self._save()
        return self.describe(new)

    def delete(self, map_id):
        with self._lock:
            record = self._find(map_id)
            paths = [self.runs_folder / run_id for run_id in record['runs']]
            if any(is_live(path, _run_info(path)) for path in paths):
                raise MapError('Map in use. Stop detection first', 409)
            # Remembered, so the copy an OWL still holds does not bring it back
            self._index['gone'] = (self._index['gone'] + record['runs'])[-self.MAX_GONE:]
            self._index['maps'].remove(record)
            self._forget(map_id)
            self._save()
        for path in paths:
            shutil.rmtree(path, ignore_errors=True)

    def _forget(self, map_id):
        self._ready.pop(map_id, None)
        self._summaries.pop(map_id, None)

    def use_layout(self, layout):
        """A corrected boom layout for the maps already made."""
        with self._lock:
            for record in self._index['maps']:
                record['layout'] = dict(layout)
            self._ready.clear()
            self._summaries.clear()
            self._save()

    # ---- runs copied from an OWL ----
    def receive(self, piece):
        """Keep one piece of a run (utils/detection_log.py RunKeeper) and say
        how much of the run is here. None for a message that is not one."""
        run_id, name = piece.get('run'), piece.get('file')
        data, at = piece.get('data'), piece.get('at')
        if (not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or name not in (*FILES, 'run')
                or not isinstance(data, str) or len(data) > self.MAX_PIECE or type(at) is not int):
            return None
        answer = {'action': 'map_ack', 'run': run_id}
        path = self.runs_folder / run_id
        with self._lock:
            if run_id in self._index['gone']:
                return dict(answer, gone=True)
            if self.storage()['full']:
                return dict(answer, full=True)
            if name == 'run':
                try:
                    info = json.loads(data)
                except (ValueError, RecursionError):
                    return None
                if not isinstance(info, dict):
                    return None
                last = piece.get('last') is True
                if not last:
                    info.pop('ended', None)    # the rest of it is still to come
                path.mkdir(parents=True, exist_ok=True)
                for each in FILES:
                    (path / f'{each}.jsonl').touch()
                if last or not _run_info(path).get('ended'):
                    write_json(path / 'run.json', info)
                answer['done'] = last and bool(info.get('ended'))
            elif (path / 'run.json').exists() and self._size(path, name) == at:
                with open(path / f'{name}.jsonl', 'ab') as f:
                    f.write(data.encode())
            return dict(answer, sizes={each: self._size(path, each) for each in FILES})

    @staticmethod
    def _size(path, name):
        try:
            return (path / f'{name}.jsonl').stat().st_size
        except OSError:
            return 0

    def storage(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.folder).free / 1024 ** 2
        return {'free_mb': round(free), 'low': free < self.LOW_MB, 'full': free < self.MIN_FREE_MB}


def title(record):
    """The name a map is shown by."""
    return record.get('name') or record.get('field') or f"Map {record['id'].split('-')[-1]}"
