"""The pretend rig (networked.py --demo) drives the real logging, copying and
merging."""

import json
import time
from datetime import datetime, timezone

import pytest

from controller.networked import map_demo
from controller.networked.map_demo import LONG, WIDE, DemoRig, Receiver, Vehicle, nmea, route, way_back
from utils.detection_map import MapStore
from utils.gps_manager import GPSState


def test_the_vehicle_drives_over_the_whole_field():
    vehicle = Vehicle(route(12.0))
    places = []
    for _ in range(12_000):
        vehicle.step(0.1)
        places.append((vehicle.x, vehicle.y))
    assert all(0 <= x <= WIDE and 0 <= y <= LONG for x, y in places)
    assert max(x for x, _ in places) > WIDE - 14 and min(x for x, _ in places) < 7


def test_its_sentences_are_ones_the_receiver_code_reads():
    state = GPSState()
    for line in nmea(-31.0005, 152.0007, 10.0, 90.0, datetime.now(timezone.utc)).splitlines():
        state.update_from_line(line)
    fix = state.get_dict()
    assert fix['latitude'] == pytest.approx(-31.0005, abs=1e-6)
    assert fix['longitude'] == pytest.approx(152.0007, abs=1e-6)
    assert fix['speed_kmh'] == pytest.approx(10, abs=0.1) and fix['fix_valid']


def test_the_receiver_can_lose_its_fix():
    state = GPSState()
    receiver = Receiver(Vehicle(route(12.0)), wander_m=0.7)
    places = []
    for fix in (True, False):
        for line in receiver.read(0.5, fix).splitlines():
            state.update_from_line(line)
        now = state.get_dict()
        assert now['fix_quality'] == int(fix)
        places.append((now['latitude'], now['longitude'], state.last_fix_time))
    assert places[0] == places[1], 'a position came without a fix'


def test_map_only_in_the_demo_makes_one_map_of_four_owls(make_controller, tmp_path, monkeypatch):
    ctrl = make_controller(owls=())
    ctrl.maps = MapStore(tmp_path / 'maps', layout=lambda: ctrl.map_layout)
    monkeypatch.setattr(map_demo, 'home_dir', lambda *parts: tmp_path.joinpath(*parts))
    for n in range(1, 5):       # one thread per OWL writes under these
        (tmp_path / 'demo' / f'owl-{n}').mkdir(parents=True)
    monkeypatch.setattr(DemoRig, 'away', staticmethod(lambda name: False))
    demo = DemoRig(ctrl)
    ctrl.mqtt_client = demo
    for name, owl in demo.owls.items():
        demo.deliver(name, 'state', owl.state())
    assert set(ctrl.owls_state) == set(demo.owls)
    assert ctrl.send_command('all', 'set_map_only', True)['success']
    assert {owl.request for owl in demo.owls.values()} == {'map'}

    vehicle = demo.vehicle
    vehicle.kmh = vehicle.KMH
    until = time.monotonic() + 5
    while time.monotonic() < until:
        vehicle.step(0.1)
        lat, lon = map_demo.local_to_latlon(vehicle.x, vehicle.y, *map_demo.ORIGIN)
        ctrl._broadcast_gps_to_owls({'fix_valid': True, 'latitude': lat, 'longitude': lon,
                                     'speed_kmh': vehicle.kmh, 'heading': vehicle.heading})
        for owl in demo.owls.values():
            owl.look(demo.growing)
        while not ctrl.map_pieces.empty():
            ctrl.collect_map_piece(*ctrl.map_pieces.get())
        time.sleep(0.1)
    found, = ctrl.maps.maps()
    assert found['name'] == 'Demo field' and len(found['owls']) == 4
    assert found['outputs_on_ha'] == 0
    json.dumps(demo.owls['owl-1'].state())
    for owl in demo.owls.values():
        owl.keeper.stop()
        owl.log.stop()


def test_the_demo_drives_back_along_the_edge():
    """No line across the field when it starts again."""
    drive = route(12.0)
    corners = drive + way_back(drive)
    for a, b in zip(corners, corners[1:] + corners[:1]):
        assert min(abs(a[0] - b[0]), abs(a[1] - b[1])) <= 5, (a, b)
