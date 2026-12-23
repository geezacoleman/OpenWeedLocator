"""/api/maps: the maps of a standalone OWL or of a rig, for the dashboards and
the phone app. The same routes on both; the controller also knows its OWLs'
places on the boom."""

import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

from utils.config_manager import write_ini_section
from utils.detection_map import (ACCURACY, CELL_M, CLASS_COLOURS, DENSITY_COLOURS, DENSITY_STEPS, SEEN_COLOUR,
                                 MapError, clean_layout, layout_sections, mark_weeds, owl_offsets, read_not_weeds)
from utils.field_boundaries import BoundaryError
from utils.map_export import FORMATS, LAYERS, available, file_name

API = 1
MAX_SQUARES = 12_000         # in one answer: a wider view gets larger squares
MAX_POINTS = 5000
MAX_UPLOAD = 20 * 1024 * 1024
ROOT = Path(__file__).resolve().parents[1]


class Exporter:
    """Makes one file at a time, in a process of its own, and keeps the last
    few so that the download itself is instant."""

    KEEP = 10                          # the files of a map that has changed go with the rest
    LONGEST_S = 600

    def __init__(self, store, logger):
        self._store = store
        self._logger = logger
        self._folder = store.folder / 'exports'
        self._lock = threading.Lock()
        self._making = None            # (path, process, when it began)

    def make(self, map_id, fmt, layers, classes, wait, not_weeds=()):
        """The finished file and its name, or (None, name) when it is still
        being made after `wait` seconds."""
        if fmt not in FORMATS:
            raise MapError('Choose a file type')
        if fmt not in available():
            raise MapError('Update OWL to make this file', 501)
        record = mark_weeds(self._store.details(map_id), not_weeds)
        record['day'] = record['date']
        name = file_name(record, fmt)
        choice = json.dumps([sorted(layers), sorted(classes) if classes is not None else None])
        path = self._folder / f"{map_id}_{record['version']}_{zlib.crc32(choice.encode()):x}{FORMATS[fmt]}"
        with self._lock:
            process = self._start(path, {'map': map_id, 'format': fmt, 'layers': layers, 'classes': classes,
                                         'not_weeds': list(not_weeds), 'version': record['version']})
        if process is None:
            return path, name
        try:
            _, error = process.communicate(timeout=wait)
        except subprocess.TimeoutExpired:
            return None, name
        except ValueError:             # another request has read its end
            process.wait(timeout=wait)
            error = ''
        with self._lock:
            if self._making and self._making[1] is process:
                self._making = None
        if not path.exists():
            self._logger.error(f'Map file could not be made: {(error or "").strip()[-500:]}')
            raise MapError('Could not make the file. Try again', 500)
        return path, name

    def _start(self, path, job):
        """The process making this file, or None when it is there already."""
        if self._making:
            making, process, began = self._making
            if process.poll() is None and time.monotonic() - began > self.LONGEST_S:
                process.kill()
            elif process.poll() is None:
                if making == path:
                    return process
                raise MapError('Another file is being made. Try again soon', 409)
            self._making = None
        if path.exists():
            path.touch()
            return None
        if self._store.storage()['full']:
            raise MapError('Storage full. Delete recordings or maps', 507)
        self._folder.mkdir(parents=True, exist_ok=True)
        old = sorted(self._folder.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        for each in old[self.KEEP - 1:]:
            each.unlink(missing_ok=True)
        process = subprocess.Popen([sys.executable, '-m', 'utils.map_export'], cwd=str(ROOT), text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        process.stdin.write(json.dumps(dict(job, folder=str(self._store.folder), path=str(path))))
        process.stdin.close()
        process.stdin = None
        self._making = (path, process, time.monotonic())
        return process


def _listed(name):
    """A comma-separated query value as a list; None when it is not given."""
    value = request.args.get(name)
    return None if value is None else [part for part in value.split(',') if part]


def _classes():
    """Class names can hold a comma, so `class` may be given many times."""
    if 'class' in request.args:
        return [name for name in request.args.getlist('class') if name]
    return _listed('classes')


def _box():
    try:
        values = [float(v) for v in _listed('bbox') or ()]
    except ValueError:
        raise MapError('bbox is south,west,north,east')
    if values and (len(values) != 4 or not all(math.isfinite(v) for v in values)):
        raise MapError('bbox is south,west,north,east')
    return values or None


def create_map_blueprint(store, config_path, guard, owls=None, saved=None, address=None,
                         logger=None):
    """config_path(): the CONTROLLER.ini the settings for maps are kept in. guard():
    an error response, or None, before anything is deleted or replaced; None
    where the dashboard has no token to check. owls(): the ids of a rig's
    OWLs; without it this is a standalone OWL. saved(layout): called with a
    new layout. address(): how a phone reaches this unit, or None."""
    log = logger or logging.getLogger(__name__)
    exporter = Exporter(store, log)
    bp = Blueprint('maps', __name__)
    bp.exporter = exporter

    @bp.errorhandler(MapError)
    def refused(error):
        return jsonify({'success': False, 'error': str(error)}), error.status

    def body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise MapError('Nothing to change')
        return data

    def not_weeds():
        return read_not_weeds(config_path())

    def answer_with(found):
        return jsonify({'success': True, 'map': mark_weeds(found, not_weeds())})

    def write(section, values):
        try:
            write_ini_section(config_path(), section, values)
        except OSError as e:
            log.error(f'[{section}] not saved: {e}')
            raise MapError('Settings not saved', 500)

    @bp.route('/api/maps')
    def maps():
        left_out = not_weeds()
        return jsonify({
            'success': True, 'api': API, 'maps': [mark_weeds(m, left_out) for m in store.maps()],
            'not_weeds': left_out, 'formats': available(),
            'features': ['cells', 'points', 'groups', 'track', 'field', 'export', 'fields', 'boom', 'not_weeds'],
            'accuracy': {'metres': 3, 'rtk': False, 'text': ACCURACY},
            'density': {'steps': DENSITY_STEPS, 'colours': DENSITY_COLOURS, 'none': SEEN_COLOUR},
            'class_colours': CLASS_COLOURS, 'storage': store.storage()})

    @bp.route('/api/maps/<map_id>')
    def one_map(map_id):
        return answer_with(store.details(map_id))

    @bp.route('/api/maps/<map_id>', methods=['PATCH'])
    def change_map(map_id):
        return answer_with(store.change(map_id, body()))

    @bp.route('/api/maps/<map_id>', methods=['DELETE'])
    def delete_map(map_id):
        denied = guard() if guard else None
        if denied is not None:
            return denied
        store.delete(map_id)
        log.info(f'Map deleted: {map_id}')
        return jsonify({'success': True})

    @bp.route('/api/maps/join', methods=['POST'])
    def join_maps():
        ids = body().get('maps')
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise MapError('Choose two maps or more')
        return answer_with(store.join(ids))

    @bp.route('/api/maps/<map_id>/split', methods=['POST'])
    def split_map(map_id):
        runs = body().get('runs')
        if not isinstance(runs, list):
            raise MapError('Leave at least one run in this map')
        return answer_with(store.split(map_id, runs))

    @bp.route('/api/maps/<map_id>/features')
    def features(map_id):
        """One layer of a map, small enough to draw. Places are metres east
        and north of `origin`. since: a version already drawn; the answer is
        then only {unchanged: true} while nothing has been added."""
        layer = request.args.get('layer', 'cells')
        details = mark_weeds(store.details(map_id), not_weeds())
        answer = {'success': True, 'layer': layer, 'version': details['version'], 'live': details['live']}
        if request.args.get('since') == details['version']:
            return jsonify(dict(answer, unchanged=True))
        merged = store.merged(map_id)
        classes = _classes()
        answer.update(origin=merged.origin)
        if layer == 'cells':
            size = CELL_M
            while True:
                ix, iy, looked, found = merged.cells(classes, size)
                if len(ix) <= MAX_SQUARES or size >= 1024:
                    break
                size *= 2
            density = merged.density(looked, found, size)
            answer.update(size=size, cells=[
                [x, y, round(d, 2), round(n, 1)] for x, y, d, n in
                zip(ix.tolist(), iy.tolist(), density.tolist(), found.tolist())])
        elif layer == 'points':
            try:
                limit = min(MAX_POINTS, max(1, int(request.args.get('limit', MAX_POINTS))))
            except ValueError:
                raise MapError('limit is a number')
            box = _box()
            points, names = merged.points(classes, box)
            shown = merged.points(classes, box, limit)[0] if len(points) > limit else points
            answer.update(classes=names, total=len(points), points=[
                [round(x, 1), round(y, 1), int(c), None if math.isnan(conf) else round(conf, 2)]
                for x, y, c, conf in shown[:, :4].tolist()])
        elif layer == 'groups':
            answer.update(groups=[
                {'rings': patch['rings'], 'count': round(patch['count'], 1), 'area_m2': patch['area_m2'],
                 'density': round(patch['density'], 2)} for patch in merged.patches(classes)[:2000]])
        elif layer == 'track':
            lines = [(owl, line[::max(1, len(line) // 5000)]) for owl, line in merged.tracks()]
            answer.update(tracks=[{'owl': owl, 'line': [[round(x, 1), round(y, 1)] for x, y in line.tolist()]}
                                  for owl, line in lines])
        elif layer == 'field':
            answer.update(rings=store.boundary(details['field']))
        else:
            raise MapError('Unknown layer')
        return jsonify(answer)

    @bp.route('/api/maps/<map_id>/export')
    def export_map(map_id):
        """The file, or with prepare=1 {ready, url, filename}: a phone then
        opens the url to save it. ready is false while it is being made: ask
        again."""
        fmt = request.args.get('format', 'shp')
        chosen = _listed('layers')
        layers = ['cells', 'points'] if chosen is None else [name for name in LAYERS if name in chosen]
        prepare = request.args.get('prepare') == '1'
        path, name = exporter.make(map_id, fmt, layers, _classes(), 20 if prepare else 280, not_weeds())
        if path is None:
            return jsonify({'success': True, 'ready': False}), 202
        if prepare:
            query = '&'.join(part for part in request.query_string.decode().split('&') if part != 'prepare=1')
            url = f'/api/maps/{map_id}/export?{query}'
            host = address() if address else None
            return jsonify({'success': True, 'ready': True, 'filename': name, 'bytes': path.stat().st_size,
                            'url': url, 'phone': f'https://{host}{url}' if host else None})
        return send_file(path, as_attachment=True, download_name=name)

    # ---- field boundaries ----
    @bp.route('/api/maps/fields')
    def fields():
        return jsonify({'success': True, 'fields': [
            {'name': f['name'], 'area_ha': round(f.get('area_m2', 0) / 1e4, 2), 'rings': f['rings']}
            for f in store.fields.list_boundaries()]})

    @bp.route('/api/maps/fields', methods=['POST'])
    def add_fields():
        denied = guard() if guard else None      # a field of the same name is replaced
        if denied is not None:
            return denied
        file = request.files.get('file')
        if file is None or not file.filename:
            raise MapError('Choose a file')
        data = file.stream.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise MapError('This file is too large', 413)
        try:
            names = store.fields.save_upload(os.path.basename(file.filename), data)
        except BoundaryError as e:
            raise MapError(str(e))
        return jsonify({'success': True, 'fields': names})

    @bp.route('/api/maps/fields/<path:name>', methods=['DELETE'])
    def delete_field(name):
        denied = guard() if guard else None
        if denied is not None:
            return denied
        if not store.fields.delete(name):
            raise MapError('Field not found', 404)
        return jsonify({'success': True})

    # ---- the boom ----
    def boom_answer():
        layout = store.layout()
        known = sorted(owls()) if owls else []
        return {'success': True, 'layout': layout, 'offsets': owl_offsets(layout), 'rig': owls is not None,
                'owls': known, 'missing': [owl for owl in known if owl not in layout['order']]}

    @bp.route('/api/maps/boom')
    def boom():
        return jsonify(boom_answer())

    @bp.route('/api/maps/boom', methods=['POST'])
    def save_boom():
        """The boom layout for new maps, and with maps='all' for the ones
        already made too."""
        data = body()
        layout = clean_layout(dict(store.layout(), **{k: v for k, v in data.items() if k != 'maps'}))
        for section, values in layout_sections(layout, rig=owls is not None).items():
            write(section, values)
        if data.get('maps') == 'all':
            store.use_layout(layout)
        if saved:
            saved(layout)
        return jsonify(boom_answer())

    # ---- which classes are weeds ----
    @bp.route('/api/maps/not_weeds')
    def left_out():
        return jsonify({'success': True, 'not_weeds': not_weeds()})

    @bp.route('/api/maps/not_weeds', methods=['POST'])
    def leave_out():
        """{classes: [...]}: every class that is not a weed. For counting
        only: nothing is sent to an OWL."""
        names = body().get('classes')
        if (not isinstance(names, list) or len(names) > 500
                or not all(isinstance(n, str) and len(n) <= 200 for n in names)):
            raise MapError('classes is a list of names')
        names = [' '.join(part.split()) for name in names for part in name.split(',')]
        write('Maps', {'not_weeds': ', '.join(dict.fromkeys(name for name in names if name))})
        return left_out()

    return bp
