"""utils/map_export.py: a map as a file someone else's software opens."""

import csv
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from map_runs import at, write_run

import utils.map_export as map_export
from utils.detection_map import MapStore
from utils.map_export import FORMATS, LAYERS, available, export, file_name

shapefile = pytest.importorskip('shapefile')
pytest.importorskip('fpdf')

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def store(tmp_path):
    store = MapStore(tmp_path / 'maps', layout=lambda: {'view': 1.0, 'width': 6.0, 'order': ['owl-1', 'owl-2']})
    write_run(store.runs_folder, weeds=[(n, 0.1) for n in range(20, 40)], rocks=[(70, 0)], no_position=4,
              outputs=[(1, 20, 40)])
    write_run(store.runs_folder, owl='owl-2', weeds=[(80, 0)], number=1)
    ring = [[at(x, y)['lon'], at(x, y)['lat']] for x, y in ((-9, -9), (9, -9), (9, 120), (-9, 120), (-9, -9))]
    store.fields.save_upload('f.geojson', json.dumps(
        {'type': 'Feature', 'properties': {'name': 'North paddock'},
         'geometry': {'type': 'Polygon', 'coordinates': [ring]}}).encode())
    return store


def make(store, fmt, tmp_path, layers=LAYERS, classes=None):
    found, = store.maps()
    path = tmp_path / f'out{FORMATS[fmt]}'
    export(store, found['id'], fmt, path, layers, classes)
    return path


def test_geojson(store, tmp_path):
    data = json.loads(make(store, 'geojson', tmp_path).read_text(encoding='utf-8'))
    by_layer = {}
    for feature in data['features']:
        by_layer.setdefault(feature['properties']['layer'], []).append(feature)
    assert set(by_layer) == {'density', 'patches', 'detections', 'track', 'field'}
    assert len(by_layer['detections']) == 22 and len(by_layer['track']) == 2
    assert sum(f['properties']['count'] for f in by_layer['density']) == pytest.approx(22, abs=0.2)
    rock, = [f for f in by_layer['detections'] if f['properties']['class'] == 'rock']
    # owl-1 is 1.5 m left of the middle of a 6 m boom
    assert rock['geometry']['coordinates'] == pytest.approx([at(-1.5, 70)['lon'], at(-1.5, 70)['lat']], abs=1e-6)
    assert data['properties']['no_position'] == 4 and data['properties']['name'] == 'North paddock'
    for feature in by_layer['density'] + by_layer['patches']:
        polygons = feature['geometry']['coordinates']
        for ring in polygons if feature['geometry']['type'] == 'Polygon' else [r for p in polygons for r in p[:1]]:
            assert ring[0] == ring[-1] and map_export._anticlockwise(ring)


def test_shapefile(store, tmp_path):
    path = make(store, 'shp', tmp_path)
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        read = {n: archive.read(n) for n in names}
    for layer in ('density', 'patches', 'detections', 'track', 'field'):
        assert {f'{layer}.{e}' for e in ('shp', 'shx', 'dbf', 'prj', 'cpg')} <= set(names)
    assert b'WGS_1984' in read['density.prj']

    def opened(layer):
        return shapefile.Reader(**{e: io.BytesIO(read[f'{layer}.{e}']) for e in ('shp', 'shx', 'dbf')},
                                encoding='utf-8')
    density = opened('density')
    assert [f[0] for f in density.fields if f[0] != 'DeletionFlag'] == ['DENSITY', 'COUNT', 'SEEN_M2', 'RYEGRASS',
                                                                       'ROCK']
    assert sum(r['ROCK'] for r in density.records()) == pytest.approx(1, abs=0.05)
    assert not map_export._anticlockwise(density.shape(0).points)       # clockwise: an outer ring
    points = opened('detections')
    assert {r['CLASS'] for r in points.records()} == {'ryegrass', 'rock'}
    assert 'North paddock' in read['about.txt'].decode()


def test_the_boundary_of_an_exported_field_can_be_uploaded_again(store, tmp_path):
    with zipfile.ZipFile(make(store, 'shp', tmp_path, layers=())) as archive:
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, 'w') as only:
            for name in archive.namelist():
                if name.startswith('field.'):
                    only.writestr(name, archive.read(name))
    assert store.fields.save_upload('field.zip', inner.getvalue()) == ['North paddock']


def test_shapefile_columns_are_short_and_different():
    columns = map_export._dbf_names(['Lolium rigidum', 'Lolium rigidus', 'Count', 'Растение', 'blé'],
                                    {'DENSITY', 'COUNT'})
    assert all(0 < len(c) <= 10 and c.isascii() for c in columns.values())
    assert len(set(columns.values())) == 5 and 'COUNT' not in columns.values()


def test_only_what_was_asked_for(store, tmp_path):
    data = json.loads(make(store, 'geojson', tmp_path, layers=['points'], classes=['rock']).read_text('utf-8'))
    assert [f['properties'].get('class') for f in data['features']] == ['rock', None]        # and the field


def test_kmz(store, tmp_path):
    import defusedxml.ElementTree as ET
    with zipfile.ZipFile(make(store, 'kmz', tmp_path)) as archive:
        root = ET.fromstring(archive.read('doc.kml'))
    folders = [f.find('{*}name').text for f in root.iterfind('.//{*}Folder')]
    assert folders == ['Density', 'Patches', 'Detections', 'Track', 'Field']


def test_csv(store, tmp_path):
    write_run(store.runs_folder, number=9, weeds=())
    found, = store.maps()
    rows = list(csv.DictReader(make(store, 'csv', tmp_path).open(encoding='utf-8-sig')))
    assert len(rows) == 22 and {r['class'] for r in rows} == {'ryegrass', 'rock'}
    assert rows[0]['time_utc'].startswith('2026-12-22T01:00')


def test_a_class_name_is_never_a_formula(tmp_path):
    store = MapStore(tmp_path / 'maps')
    path = write_run(store.runs_folder, weeds=[(5, 0)])
    for name in ('points', 'counts'):
        file = path / f'{name}.jsonl'
        file.write_text(file.read_text().replace('ryegrass', '=1+1'))
    assert "'=1+1" in make(store, 'csv', tmp_path).read_text('utf-8-sig')


@pytest.mark.parametrize('name,product', [
    ('North paddock', 'Water'), ('Pole górne', None), ('Поле 7', 'Вода'), ('A' * 80, 'B' * 200)])
def test_pdf_is_one_page_whatever_is_typed(store, tmp_path, name, product):
    found, = store.maps()
    store.change(found['id'], {'name': name, 'product': product, 'rate': '80 L/ha'})
    data = make(store, 'pdf', tmp_path).read_bytes()
    assert data.startswith(b'%PDF') and data.count(b'/Type /Page\n') == 1


def test_an_empty_map_can_be_exported(tmp_path):
    store = MapStore(tmp_path / 'maps')
    write_run(store.runs_folder)
    for fmt in FORMATS:
        assert make(store, fmt, tmp_path).stat().st_size > 0


def test_without_the_libraries_the_rest_still_works(store, tmp_path, monkeypatch):
    monkeypatch.setattr(map_export, 'shapefile', None)
    monkeypatch.setattr(map_export, 'FPDF', None)
    assert available() == ['geojson', 'kmz', 'csv']
    with pytest.raises(ValueError, match='Update OWL'):
        make(store, 'shp', tmp_path)


def test_a_large_map_gets_larger_squares(store, monkeypatch):
    monkeypatch.setattr(map_export, 'MAX_CELLS', 40)
    found, = store.maps()
    layers = map_export.Layers(store.merged(found['id']))
    cells = list(layers.cells())
    assert layers.size > 2 and len(cells) <= 40
    assert sum(facts['count'] for _, facts in cells) == pytest.approx(22, abs=0.2)


def test_file_names_are_plain():
    record = {'id': '20261222-3', 'day': '2026-12-22', 'name': 'Pole górne / 7 "x"', 'field': None}
    assert file_name(record, 'shp') == 'Pole-gorne-7-x_2026-12-22.zip'
    assert file_name(dict(record, name='Поле'), 'pdf') == 'map_2026-12-22.pdf'


def test_as_its_own_program(store, tmp_path):
    found, = store.maps()
    path = tmp_path / 'made.geojson'
    job = {'folder': str(store.folder), 'map': found['id'], 'format': 'geojson', 'path': str(path),
           'layers': ['cells'], 'classes': None}
    done = subprocess.run([sys.executable, '-m', 'utils.map_export'], input=json.dumps(job), text=True, cwd=ROOT,
                          capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(path.read_text('utf-8'))['features'] and not list(tmp_path.glob('*.part'))


def test_what_a_program_that_keeps_a_copy_needs(store, tmp_path):
    found, = store.maps()
    path = tmp_path / 'copy.geojson'
    export(store, found['id'], 'geojson', path, ['cells', 'points'], None, ['Rock'], 'v1')
    facts = json.loads(path.read_text('utf-8'))['properties']
    copy = facts['owl_map']
    assert (copy['format'], copy['uid'], copy['id'], copy['version']) == (1, found['uid'], found['id'], 'v1')
    assert copy['classes'] == [
        {'name': 'ryegrass', 'count': 21, 'no_position': 4, 'weed': True, 'points': 'all'},
        {'name': 'rock', 'count': 1, 'no_position': 0, 'weed': False, 'points': 'all'}]
    assert copy['owls'] == [{'id': 'owl-1', 'complete': True}, {'id': 'owl-2', 'complete': True}]
    assert facts['weed_count'] == 25 and facts['other_objects'] == 1
    assert facts['area_driven_ha'] >= facts['area_ha'] > 0
