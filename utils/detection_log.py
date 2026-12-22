"""What a detection run leaves behind for the map.

A run is one stretch of driving with detection on. Each has a folder under
the OWL home, on internal storage: mapping must work without a USB drive, and
clearing out recordings must not take the maps with it.

    maps/runs/<YYYYMMDD>_<sHHMMSS_owl_serial>/
        run.json        format version, run id, OWL, start time
        track.jsonl     one line per GPS position

The track is separate from the recording session's track_*.geojson
(utils/gps_manager.py TrackRecorder), which only runs while images are saved.
Lines are appended and synced every few seconds, so a power cut costs the
last few seconds and not the run.
"""

import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timedelta, timezone

from utils.device_identity import get_device_serial
from utils.directory_manager import session_folder_name
from utils.gps_manager import haversine
from utils.paths import home_dir

logger = logging.getLogger(__name__)

FORMAT = 1


def _utc(age_s=0.0):
    when = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    return when.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


class RunTrack:
    """Writes the track of each detection run. update() is called from the
    state-sync loop and only queues; one thread per run does the writing."""

    # A run begins once the rig has moved this far with detection on
    STARTS_AFTER_M = 2.0
    # A fix wanders further than that while parked, so a run that never got
    # this far from where it began is thrown away when it ends
    KEEP_AFTER_M = 5.0
    MIN_DISTANCE_M = 0.5
    MIN_INTERVAL_S = 0.9       # just under 1, so a 1 Hz receiver loses no fix
    SYNC_S = 5.0

    # track.jsonl key -> gps_data key
    FIELDS = {'speed': 'speed_kmh', 'heading': 'heading', 'alt': 'altitude',
              'acc': 'accuracy', 'hdop': 'hdop', 'fix': 'fix_quality'}

    KEEP, DISCARD = 'keep', 'discard'      # queued last: what to do with the run

    def __init__(self, owl_name):
        """owl_name: a function returning this OWL's id (known only once the
        dashboard connection is up)."""
        self._owl_name = owl_name
        self._queue = None         # None = no run
        self._writer = None
        self._origin = None        # first fix since detection came on
        self._last = None          # (monotonic, lat, lon) of the last point kept
        self._furthest = 0.0       # metres from the origin, this run
        self.path = None           # the current or last run's folder

    @property
    def recording(self):
        return self._queue is not None

    def update(self, detecting, gps):
        """Take the current position. gps: Owl.gps_data, or None without a fix."""
        if not detecting:
            self._origin = None
            self._end()
            return
        if not gps or gps.get('latitude') is None or gps.get('longitude') is None:
            return
        lat, lon = gps['latitude'], gps['longitude']
        if self._origin is None:
            self._origin = self._line(gps)
            return
        moved = self._metres(self._origin['lat'], self._origin['lon'], lat, lon)
        if self._queue is None:
            if moved < self.STARTS_AFTER_M:
                return
            self._begin()
            self._furthest = 0.0
            self._put(self._origin)
        elif self._last and (time.monotonic() - self._last[0] < self.MIN_INTERVAL_S
                or self._metres(self._last[1], self._last[2], lat, lon) < self.MIN_DISTANCE_M):
            return
        self._last = (time.monotonic(), lat, lon)
        self._furthest = max(self._furthest, moved)
        self._put(self._line(gps))

    def stop(self):
        """End the run and wait for its last lines (the OWL is stopping)."""
        self._end()
        if self._writer is not None:
            self._writer.join(timeout=3)

    @staticmethod
    def _metres(lat1, lon1, lat2, lon2):
        return haversine(lat1, lon1, lat2, lon2) * 1000

    def _line(self, gps):
        """'t' is when the receiver had the fix, not when it got here."""
        line = {'t': _utc(gps.get('age_s') or 0.0),
                'lat': round(gps['latitude'], 7), 'lon': round(gps['longitude'], 7)}
        line.update({key: gps[source] for key, source in self.FIELDS.items()
                     if gps.get(source) is not None})
        return line

    def _begin(self):
        now = datetime.now()
        owl = self._owl_name()
        run_id = f"{now.strftime('%Y%m%d')}_{session_folder_name(now, owl, get_device_serial())}"
        self.path = home_dir('maps', 'runs', run_id)
        info = {'format': FORMAT, 'id': run_id, 'owl': owl, 'started': _utc()}
        self._queue = queue.Queue(maxsize=1000)
        self._writer = threading.Thread(target=self._write, args=(self.path, info, self._queue),
                                        name='run-track', daemon=True)
        self._writer.start()

    def _end(self):
        if self._queue is not None:
            self._put(self.KEEP if self._furthest >= self.KEEP_AFTER_M else self.DISCARD)
            self._queue = None

    def _put(self, line):
        lines = self._queue        # stop() can end the run from another thread
        if lines is None:
            return
        try:
            lines.put_nowait(line)
        except queue.Full:
            pass       # storage has hung: drop positions, never the OWL's loop

    def _write(self, path, info, lines):
        try:
            path.mkdir(parents=True, exist_ok=True)
            with open(path / 'run.json', 'w', encoding='utf-8') as f:
                json.dump(info, f)
                f.flush()
                os.fsync(f.fileno())
            logger.info(f'Detection run started: {path}')
            with open(path / 'track.jsonl', 'a', encoding='utf-8') as f:
                synced = time.monotonic()
                while True:
                    line = lines.get()
                    ended = line in (self.KEEP, self.DISCARD)
                    if not ended:
                        f.write(json.dumps(line) + '\n')
                        f.flush()
                    if ended or time.monotonic() - synced >= self.SYNC_S:
                        os.fsync(f.fileno())
                        synced = time.monotonic()
                    if ended:
                        break
            if line == self.DISCARD:
                for name in ('track.jsonl', 'run.json'):
                    (path / name).unlink()
                path.rmdir()
                logger.info(f'Detection run dropped, the rig did not leave the spot: {path}')
            else:
                logger.info(f'Detection run ended: {path}')
        except OSError as e:
            logger.warning(f'Detection run is not being saved to {path}: {e}')
