"""The controller collects the runs its OWLs log: one merged map, also after
an OWL was off or out of reach."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'unit'))
from map_runs import write_run          # noqa: E402

from utils.detection_log import RunKeeper          # noqa: E402

INI = '[GPS]\nboom_width = 6\n[Boom]\norder = owl-1, owl-2\nview_width = 1.5\n'


@pytest.fixture
def rig(make_controller, hears, sent, tmp_path, monkeypatch):
    """A controller, and owls: each sends through its real messages."""
    from utils.detection_map import MapStore
    ctrl = make_controller(INI, owls=('owl-1', 'owl-2'))
    ctrl.maps = MapStore(tmp_path / 'maps', layout=lambda: ctrl.map_layout)
    monkeypatch.setattr(RunKeeper, 'BETWEEN_S', 0)
    monkeypatch.setattr(RunKeeper, 'ANSWER_S', 0.05)

    def deliver(owl):
        while not ctrl.map_pieces.empty():
            ctrl.collect_map_piece(*ctrl.map_pieces.get())
        for answer in sent(ctrl, owl):
            if answer['action'] == 'map_ack':
                keepers[owl].answer(answer)
        ctrl.mqtt_client.publish.reset_mock()

    def keeper(owl):
        log = SimpleNamespace(folder=tmp_path / owl / 'runs', path=None, keeping=False)

        def send(payload):
            if owl in out_of_reach:
                return False
            hears(ctrl, owl, payload, kind='map')
            deliver(owl)
            return True
        keepers[owl] = RunKeeper(log, send)
        return keepers[owl]

    keepers, out_of_reach = {}, set()
    for name in ('owl-1', 'owl-2'):
        keeper(name)

    def pass_on(owl):
        for _ in range(50):
            keepers[owl].step()
    return SimpleNamespace(ctrl=ctrl, folder=tmp_path, out_of_reach=out_of_reach, pass_on=pass_on)


def test_two_owls_make_one_map_also_when_one_was_out_of_reach(rig):
    write_run(rig.folder / 'owl-1' / 'runs', weeds=[(n, 0) for n in range(10, 90)])
    write_run(rig.folder / 'owl-2' / 'runs', owl='owl-2', rocks=[(50, 0)])
    rig.out_of_reach.add('owl-2')
    rig.pass_on('owl-1')
    rig.pass_on('owl-2')
    found, = rig.ctrl.maps.maps()
    assert len(found['owls']) == 1
    rig.out_of_reach.clear()
    rig.pass_on('owl-2')
    found, = rig.ctrl.maps.maps()
    assert len(found['owls']) == 2
    assert {c['name']: c['count'] for c in found['classes']} == {'ryegrass': 80, 'rock': 1}
    merged = rig.ctrl.maps.merged(found['id'])
    points, names = merged.points()
    rock, = [p for p in points.tolist() if names[int(p[2])] == 'rock']
    assert rock[0] == pytest.approx(1.5, abs=0.1)          # owl-2 is right of the middle


def test_a_run_is_not_a_heartbeat_or_an_owl(rig, hears):
    ctrl = rig.ctrl
    ctrl.owls_state = {}
    hears(ctrl, 'owl-9', b'not json', kind='map')
    assert ctrl.owls_state == {} and ctrl.map_pieces.qsize() == 1
    ctrl.collect_map_piece(*ctrl.map_pieces.get())
    ctrl.collect_map_piece('owl-9', b'[1]')
    ctrl.collect_map_piece('owl-9', json.dumps({'run': '../x', 'file': 'run', 'at': 0, 'data': '{}'}).encode())
    ctrl.mqtt_client.publish.assert_not_called()


def test_a_flood_of_pieces_never_holds_up_the_broker_thread(rig, hears):
    for _ in range(200):
        hears(rig.ctrl, 'owl-1', b'{}', kind='map')
    assert rig.ctrl.map_pieces.full()


def test_a_disk_error_does_not_end_the_collecting(rig, monkeypatch):
    def broken(piece):
        raise OSError('disk')
    monkeypatch.setattr(rig.ctrl.maps, 'receive', broken)
    rig.ctrl.collect_map_piece('owl-1', b'{}')
    rig.ctrl.mqtt_client.publish.assert_not_called()


FIX = {'latitude': -33.7, 'longitude': 151.1, 'fix_valid': True, 'speed_kmh': 7.0}


def test_the_view_width_goes_with_the_position(rig, sent):
    rig.ctrl._broadcast_gps_to_owls(FIX)
    assert sent(rig.ctrl, 'owl-1', 'gps')[0]['view_m'] == 1.5
    rig.ctrl.mqtt_client.publish.reset_mock()
    rig.ctrl.map_layout = dict(rig.ctrl.map_layout, view=None)
    rig.ctrl._broadcast_gps_to_owls(FIX)
    assert 'view_m' not in sent(rig.ctrl, 'owl-1', 'gps')[0]


def test_a_saved_layout_is_used_at_once(rig):
    rig.ctrl.gps_manager = SimpleNamespace(session=SimpleNamespace(boom_width_m=12.0))
    rig.ctrl.use_map_layout(dict(rig.ctrl.map_layout, width=8.0, view=1.0))
    assert rig.ctrl.gps_manager.session.boom_width_m == 8.0
    assert rig.ctrl.maps.layout()['view'] == 1.0


def test_the_routes_are_there_and_kept_from_the_public_demo(client_for, make_controller, monkeypatch):
    import controller.networked.networked as net_mod
    client = client_for(make_controller())
    assert client.get('/api/maps').get_json()['success']
    assert client.get('/api/maps/boom').get_json()['rig'] is True
    monkeypatch.setattr(net_mod, 'DASHBOARD_OPEN', False)
    assert client.get('/api/maps', environ_base={'REMOTE_ADDR': '192.168.1.50'}).status_code == 403


def test_without_numpy_the_controller_still_starts(make_controller, monkeypatch, sent):
    import controller.networked.networked as net_mod
    monkeypatch.setattr(net_mod, 'MapStore', None)
    ctrl = make_controller()
    ctrl._broadcast_gps_to_owls(FIX)
    assert sent(ctrl, 'owl-1', 'gps')
    ctrl.collect_map_piece('owl-1', b'{}')


def test_marking_a_class_tells_the_owls_nothing(client_for, make_controller, tmp_path, monkeypatch):
    ctrl = make_controller(owls=('owl-1',))
    ctrl.mqtt_client.publish.reset_mock()
    client = client_for(ctrl)
    before = json.dumps(ctrl.desired_state, default=str)
    assert client.post('/api/maps/not_weeds', json={'classes': ['rock']}).get_json()['not_weeds'] == ['rock']
    ctrl.mqtt_client.publish.assert_not_called()
    assert json.dumps(ctrl.desired_state, default=str) == before


def test_the_dashboard_has_the_speed_of_the_controllers_receiver(client_for, make_controller):
    """An OWL sends only the speed its timing uses, which can be none."""
    ctrl = make_controller(owls=('owl-1',))
    client = client_for(ctrl)
    ctrl.gps_manager = None
    assert client.get('/api/owls').get_json()['gps'] == {'fix': False, 'speed_kmh': None}
    ctrl.gps_manager = MagicMock()
    ctrl.gps_manager.get_state.return_value = {'fix': {'fix_valid': True, 'speed_kmh': 8.2}}
    assert client.get('/api/owls').get_json()['gps'] == {'fix': True, 'speed_kmh': 8.2}
