"""utils/map_routes.py: what the dashboards and the phone app ask for."""

import io
import json
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from flask import Flask, jsonify
from map_runs import at, write_run

import utils.map_routes as map_routes
from utils.detection_map import MapStore, read_layout
from utils.map_routes import create_map_blueprint


class Unit:
    def __init__(self, tmp_path, rig=True, address=None):
        self.ini = tmp_path / 'CONTROLLER.ini'
        self.ini.write_text('# the rig\n[GPS]\nboom_width = 9\n\n[Boom]\n# left to right\nview_width = 1\n')
        self.store = MapStore(tmp_path / 'maps', layout=lambda: read_layout(self.ini))
        self.runs = self.store.runs_folder
        self.refuse = False
        self.saved = []
        app = Flask(__name__)
        self.blueprint = create_map_blueprint(
            self.store, lambda: self.ini, guard=lambda: (jsonify({'error': 'token'}), 403) if self.refuse else None,
            owls=(lambda: ['owl-2', 'owl-1']) if rig else None, saved=self.saved.append, address=address)
        app.register_blueprint(self.blueprint)
        self.client = app.test_client()

    def get(self, url, status=200):
        answer = self.client.get(url)
        assert answer.status_code == status, answer.data
        return answer.get_json()

    @property
    def id(self):
        return self.get('/api/maps')['maps'][0]['id']


@pytest.fixture
def unit(tmp_path):
    return Unit(tmp_path)


def test_the_list(unit):
    assert unit.get('/api/maps')['maps'] == []
    write_run(unit.runs, weeds=[(10, 0)])
    answer = unit.get('/api/maps')
    found, = answer['maps']
    assert found['name'] == 'Map 1' and found['classes'][0]['count'] == 1
    assert len(answer['density']['colours']) == len(answer['density']['steps']) + 1
    assert 'geojson' in answer['formats'] and not answer['storage']['full']


def test_layers(unit):
    write_run(unit.runs, weeds=[(10, 0), (50, 0)], rocks=[(70, 0)])
    base = f'/api/maps/{unit.id}/features?layer='
    cells = unit.get(base + 'cells')
    assert cells['size'] == 2 and sum(c[3] for c in cells['cells']) == pytest.approx(3)
    points = unit.get(base + 'points')
    assert points['classes'] == ['ryegrass', 'rock'] and points['total'] == 3
    assert points['points'][0][:3] == pytest.approx([0, 10, 0], abs=0.1)
    assert len(unit.get(base + 'points&class=rock')['points']) == 1
    assert len(unit.get(base + 'points&classes=rock,thistle')['points']) == 1
    assert unit.get(base + 'points&classes=')['points'] == []
    south, north = at(0, 40)['lat'], at(0, 60)['lat']
    assert unit.get(base + f'points&bbox={south},150,{north},152')['total'] == 1
    assert len(unit.get(base + 'groups')['groups']) == 3
    assert unit.get(base + 'track')['tracks'][0]['owl'] == 'owl-1'
    assert unit.get(base + 'field')['rings'] is None
    assert unit.get(base + 'points&limit=1')['total'] == 3
    for wrong in ('zones', 'points&bbox=1,2', 'points&bbox=a,b,c,d', 'points&bbox=nan,1,1,1', 'points&limit=x'):
        assert unit.get(base + wrong, 400)['error']


def test_nothing_new_is_a_short_answer(unit):
    path = write_run(unit.runs, ended=False)
    first = unit.get(f'/api/maps/{unit.id}/features')
    again = unit.get(f"/api/maps/{unit.id}/features?since={first['version']}")
    assert again['unchanged'] and again['live'] and 'cells' not in again
    with open(path / 'track.jsonl', 'ab') as f:
        f.write((json.dumps(dict(t='2026-12-22T01:00:51.000Z', **at(0, 102))) + '\n').encode())
    assert 'cells' in unit.get(f"/api/maps/{unit.id}/features?since={first['version']}")


def test_a_wide_map_is_sent_in_larger_squares(unit, monkeypatch):
    monkeypatch.setattr(map_routes, 'MAX_SQUARES', 30)
    write_run(unit.runs, metres=400)
    answer = unit.get(f'/api/maps/{unit.id}/features')
    assert answer['size'] > 2 and len(answer['cells']) <= 30


def test_name_join_split_delete(unit):
    near = write_run(unit.runs)
    far = write_run(unit.runs, north=3000, number=900)
    first, second = [m['id'] for m in unit.get('/api/maps')['maps']]
    patch = unit.client.patch(f'/api/maps/{first}', json={'name': 'Spring', 'rate': '80 L/ha', 'id': 'x'})
    assert patch.get_json()['map']['name'] == 'Spring'
    assert unit.client.patch(f'/api/maps/{first}', json={'name': 5}).status_code == 400
    assert unit.client.patch(f'/api/maps/{first}', data='x').status_code == 400
    joined = unit.client.post('/api/maps/join', json={'maps': [first, second]}).get_json()['map']
    assert joined['runs'] == 2
    assert {r['id'] for r in unit.get(f'/api/maps/{first}')['map']['run_list']} == {near.name, far.name}
    assert unit.client.post(f'/api/maps/{first}/split', json={'runs': [far.name]}).get_json()['map']['runs'] == 1
    assert unit.client.post(f'/api/maps/{first}/split', json={'runs': 'x'}).status_code == 400
    assert unit.client.post('/api/maps/join', json={'maps': [first]}).status_code == 400
    unit.refuse = True
    assert unit.client.delete(f'/api/maps/{first}').status_code == 403
    unit.refuse = False
    assert unit.client.delete(f'/api/maps/{first}').status_code == 200
    assert unit.client.delete(f'/api/maps/{first}').status_code == 404
    assert len(unit.get('/api/maps')['maps']) == 1


def test_export(unit):
    write_run(unit.runs, weeds=[(10, 0)], rocks=[(20, 0)])
    url = f'/api/maps/{unit.id}/export?format=geojson&layers=points&class=rock'
    answer = unit.client.get(url)
    assert answer.status_code == 200
    assert 'attachment' in answer.headers['Content-Disposition']
    assert 'Map-1_2026-12-22.geojson' in answer.headers['Content-Disposition']
    assert len(json.loads(answer.data)['features']) == 1
    ready = unit.get(url + '&prepare=1')
    assert ready['ready'] and ready['url'] == url and ready['bytes'] == len(answer.data)
    assert unit.get(f'/api/maps/{unit.id}/export?format=exe', 400)['error']


def test_a_changed_map_is_exported_again(unit):
    write_run(unit.runs, weeds=[(10, 0)])
    url = f'/api/maps/{unit.id}/export?format=geojson&layers=points'
    assert json.loads(unit.client.get(url).data)['properties']['name'] == 'Map 1'
    unit.client.patch(f'/api/maps/{unit.id}', json={'name': 'Spring'})
    assert json.loads(unit.client.get(url).data)['properties']['name'] == 'Spring'


class Slow:
    """An export that is still going on."""
    stdin = stderr = None

    def __init__(self, *args, **kwargs):
        self.stdin = io.StringIO()

    def poll(self):
        return None

    def communicate(self, timeout=None):
        raise map_routes.subprocess.TimeoutExpired('x', timeout)


def test_one_export_at_a_time(unit, monkeypatch):
    write_run(unit.runs)
    monkeypatch.setattr(map_routes.subprocess, 'Popen', Slow)
    url = f'/api/maps/{unit.id}/export?prepare=1&format='
    assert unit.get(url + 'geojson', 202) == {'success': True, 'ready': False}
    assert unit.get(url + 'geojson', 202)['ready'] is False           # the same one: still waiting
    assert 'Another file' in unit.get(url + 'csv', 409)['error']


def test_an_export_that_fails_says_so_and_lets_the_next_one_in(unit, monkeypatch):
    write_run(unit.runs)
    real = map_routes.subprocess.Popen
    monkeypatch.setattr(map_routes.subprocess, 'Popen',
                        lambda args, **kw: real([args[0], '-c', 'import sys; sys.stdin.read(); sys.exit("no")'], **kw))
    assert 'Try again' in unit.get(f'/api/maps/{unit.id}/export?format=csv', 500)['error']
    monkeypatch.setattr(map_routes.subprocess, 'Popen', real)
    assert unit.client.get(f'/api/maps/{unit.id}/export?format=csv').status_code == 200


def test_old_export_files_are_cleared(unit, monkeypatch):
    monkeypatch.setattr(map_routes.Exporter, 'KEEP', 2)
    write_run(unit.runs)
    for name in 'abcd':
        unit.client.patch(f'/api/maps/{unit.id}', json={'name': name})
        assert unit.client.get(f'/api/maps/{unit.id}/export?format=csv').status_code == 200
        time.sleep(0.02)
    assert len(list((unit.store.folder / 'exports').iterdir())) == 2


def test_fields(unit):
    ring = [[at(x, y)['lon'], at(x, y)['lat']] for x, y in ((-9, -9), (9, -9), (9, 120), (-9, 120), (-9, -9))]
    data = json.dumps({'type': 'Polygon', 'coordinates': [ring]}).encode()
    sent = unit.client.post('/api/maps/fields', data={'file': (io.BytesIO(data), 'Creek.geojson')})
    assert sent.get_json()['fields'] == ['Creek']
    assert unit.get('/api/maps/fields')['fields'][0]['area_ha'] == pytest.approx(0.23, abs=0.01)
    write_run(unit.runs)
    assert unit.get('/api/maps')['maps'][0]['name'] == 'Creek'
    assert unit.get(f'/api/maps/{unit.id}/features?layer=field')['rings']
    assert unit.client.delete('/api/maps/fields/Creek').status_code == 200
    assert unit.client.delete('/api/maps/fields/Creek').status_code == 404


@pytest.mark.parametrize('name', ['A/1', 'Поле 7', '50% <b>x</b>?#'])
def test_a_field_of_any_name_can_be_deleted(unit, name):
    shape = {'type': 'Polygon', 'coordinates': [[[21, 52], [21.001, 52], [21.001, 52.001], [21, 52]]]}
    data = json.dumps({'type': 'Feature', 'properties': {'name': name}, 'geometry': shape}).encode()
    unit.client.post('/api/maps/fields', data={'file': (io.BytesIO(data), 'f.geojson')})
    assert [f['name'] for f in unit.get('/api/maps/fields')['fields']] == [name]
    assert unit.client.delete('/api/maps/fields/' + quote(name, safe='')).status_code == 200
    assert unit.get('/api/maps/fields')['fields'] == []


@pytest.mark.parametrize('name,data,says', [
    ('f.geojson', b'{', 'cannot be opened'), ('f.geojson', b'[]', 'No field boundary'),
    ('f.geojson', b'{"type": "Polygon", "coordinates": [[["a", 1]]]}', 'cannot be opened'),
    ('f.zip', b'PK', 'cannot be opened'), ('f.exe', b'x', 'Use a GeoJSON'), ('f.kml', b'<', 'cannot be opened'),
    ('f.geojson', b'\xff\xfe', 'cannot be opened')])
def test_field_files_that_cannot_be_used_say_why(unit, name, data, says):
    answer = unit.client.post('/api/maps/fields', data={'file': (io.BytesIO(data), name)})
    assert answer.status_code == 400 and says in answer.get_json()['error']


# The boom

def test_boom_layout_is_kept_in_the_settings_file(unit):
    boom = unit.get('/api/maps/boom')
    assert boom['owls'] == boom['missing'] == ['owl-1', 'owl-2'] and boom['layout']['width'] == 9
    sent = {'width': 6, 'order': ['owl-2', 'owl-1'], 'offsets': {'owl-1': 1.25}, 'view': 0.8, 'behind': 2, 'right': 0}
    answer = unit.client.post('/api/maps/boom', json=sent).get_json()
    assert answer['offsets'] == {'owl-2': -1.5, 'owl-1': 1.25} and answer['missing'] == []
    text = unit.ini.read_text()
    assert '# left to right' in text and '# the rig' in text
    assert read_layout(unit.ini) == {k: v for k, v in sent.items()}
    assert unit.saved[0]['view'] == 0.8


@pytest.mark.parametrize('change', [
    {'width': 0}, {'width': '6'}, {'width': float('nan')}, {'view': 50}, {'view': True}, {'order': ['a', 'a']},
    {'order': ['a\n[MQTT]']}, {'order': 'owl-1'}, {'order': ['owl-1'], 'offsets': {'owl-1': 'x'}},
    {'offsets': [1]}, {'behind': 100}])
def test_a_layout_that_cannot_be_is_refused(unit, change):
    before = unit.ini.read_text()
    assert unit.client.post('/api/maps/boom', json=change).status_code == 400
    assert unit.ini.read_text() == before


def test_a_new_layout_is_for_new_maps_unless_asked(unit):
    write_run(unit.runs)
    assert unit.get('/api/maps')['maps'][0]['area_ha'] == pytest.approx(0.01, abs=0.001)
    unit.client.post('/api/maps/boom', json={'view': 2})
    assert unit.get('/api/maps')['maps'][0]['area_ha'] == pytest.approx(0.01, abs=0.001)
    unit.client.post('/api/maps/boom', json={'view': 2, 'maps': 'all'})
    assert unit.get('/api/maps')['maps'][0]['area_ha'] == pytest.approx(0.02, abs=0.001)


def test_a_standalone_owl_has_no_order(tmp_path):
    unit = Unit(tmp_path, rig=False)
    unit.client.post('/api/maps/boom', json={'view': 0.9, 'right': -0.5})
    text = unit.ini.read_text()
    assert 'order' not in text and 'boom_width = 9' in text and 'right = -0.5' in text


def test_a_file_made_on_the_controllers_screen_can_go_to_a_phone(tmp_path):
    unit = Unit(tmp_path, address=lambda: '192.168.1.2')
    write_run(unit.runs, weeds=[(10, 0)])
    file = unit.get(f'/api/maps/{unit.id}/export?format=csv&class=ryegrass&prepare=1')
    assert file['phone'] == 'https://192.168.1.2' + file['url']
    assert unit.client.get(file['url']).status_code == 200


def test_an_address_nobody_can_reach_is_not_offered(tmp_path):
    unit = Unit(tmp_path, address=lambda: None)
    write_run(unit.runs, weeds=[(10, 0)])
    assert unit.get(f'/api/maps/{unit.id}/export?format=csv&prepare=1')['phone'] is None


def test_both_dashboards_load_the_map_from_the_shared_folder():
    root = Path(__file__).resolve().parents[2] / 'controller'
    for page in ('networked/templates/index.html', 'standalone/templates/index.html', 'networked/templates/collect.html'):
        text = (root / page).read_text(encoding='utf-8')
        for link in ('/shared/lib/leaflet/leaflet.css', '/shared/lib/leaflet/leaflet.js', '/shared/js/owl_maps.js'):
            if link.endswith('owl_maps.js') and 'collect' in page:
                continue
            assert link in text, (page, link)
            assert (root / link.lstrip('/')).is_file()


def test_classes_that_are_not_weeds(unit):
    write_run(unit.runs, weeds=[(10, 0)], rocks=[(70, 0)], no_position=2)
    before, = unit.get('/api/maps')['maps']
    assert all(c['weed'] for c in before['classes'])
    answer = unit.client.post('/api/maps/not_weeds', json={'classes': ['Rock', 'Rock', 'crop  row']}).get_json()
    assert answer['not_weeds'] == ['Rock', 'crop row'] == unit.get('/api/maps')['not_weeds']
    after = unit.get(f"/api/maps/{before['id']}")['map']
    assert {c['name']: c['weed'] for c in after['classes']} == {'ryegrass': True, 'rock': False}
    assert after['version'] != before['version'] and after['uid'] == before['uid']
    # Counting only: the counts, the other settings and the OWLs are left alone
    assert [c['count'] for c in after['classes']] == [c['count'] for c in before['classes']]
    assert unit.saved == [] and '# left to right\nview_width = 1' in unit.ini.read_text()
    unit.client.post('/api/maps/not_weeds', json={'classes': []})
    assert unit.get('/api/maps')['maps'][0]['version'] == before['version']


@pytest.mark.parametrize('bad', [None, 'rock', [1], ['x' * 201]])
def test_a_list_of_classes_that_is_not_one(unit, bad):
    assert unit.client.post('/api/maps/not_weeds', json={'classes': bad}).status_code == 400


def test_a_marked_class_cannot_add_a_setting(unit):
    unit.client.post('/api/maps/not_weeds', json={'classes': ['rock\n[GPS]\nboom_width = 1', '50%']})
    assert read_layout(unit.ini)['width'] == 9
    assert unit.get('/api/maps')['not_weeds'] == ['rock [GPS] boom_width = 1', '50%']
