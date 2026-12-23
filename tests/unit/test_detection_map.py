"""utils/detection_map.py: runs put together into maps."""

import json

import numpy as np
import pytest
from map_runs import LAT0, LON0, at, write_run

from utils import detection_map
from utils.detection_log import FILES
from utils.detection_map import CELL_M, MapError, MapStore, Merged, owl_offsets
from utils.field_boundaries import latlon_to_local

RIG = {'width': 12.0, 'view': 1.0, 'order': ['owl-1', 'owl-2', 'owl-3', 'owl-4']}


@pytest.fixture
def store(tmp_path):
    store = MapStore(tmp_path / 'maps', layout=lambda: {'view': 1.0})
    store.runs = store.runs_folder
    return store


def the_map(store):
    found, = store.maps()
    return found


def merged(store):
    return store.merged(the_map(store)['id'])


def square(name, west, south, east, north):
    ring = [[at(x, y)['lon'], at(x, y)['lat']] for x, y in
            ((west, south), (east, south), (east, north), (west, north), (west, south))]
    return json.dumps({'type': 'Feature', 'properties': {'name': name},
                       'geometry': {'type': 'Polygon', 'coordinates': [ring]}}).encode()


# What one run amounts to

def test_area_time_and_counts(store):
    write_run(store.runs, metres=200, speed=2.0, weeds=[(50, 0), (51, 0), (150, 0)], rocks=[(20, 0)], no_position=5)
    found = the_map(store)
    assert found['area_ha'] == pytest.approx(0.02, abs=0.001)         # 200 m by 1 m
    assert found['distance_km'] == 0.2
    assert found['time_s'] == 100
    assert found['classes'] == [{'name': 'ryegrass', 'count': 3, 'no_position': 5},
                                {'name': 'rock', 'count': 1, 'no_position': 0}]
    assert found['date'] == '2026-12-22' and not found['live']


def test_no_area_until_the_width_is_set(tmp_path):
    store = MapStore(tmp_path / 'maps')
    write_run(store.runs_folder)
    assert the_map(store)['area_ha'] is None


def test_driving_the_same_ground_twice_keeps_the_density(store):
    weeds = [(n, 0) for n in range(100)]
    write_run(store.runs, weeds=weeds)
    once = merged(store)
    write_run(store.runs, weeds=weeds, number=500)
    twice = merged(store)
    for one in (once, twice):
        _, _, looked, found = one.cells()
        inside = looked > 0.9
        assert np.median(found[inside] / looked[inside]) == pytest.approx(1.0, rel=0.05)


@pytest.mark.parametrize('east,view', [(0.0, 1.0), (0.3, 1.0), (0.7, 0.6), (1.1, 1.5)])
def test_ground_driven_twice_counts_twice_but_is_mapped_once(store, east, view):
    store.layout = lambda: {'view': view, 'width': 12, 'behind': 0, 'right': 0, 'order': [], 'offsets': {}}
    weeds = [(n + 0.5, 0) for n in range(100)]
    path = write_run(store.runs, east=east, weeds=weeds)
    once = merged(store).summary()
    write_run(store.runs, east=east, weeds=weeds, number=500)
    twice = merged(store).summary()
    assert once['area_ha'] == once['area_driven_ha'] == pytest.approx(100 * view / 1e4, abs=0.0005)
    assert twice['classes'][0]['count'] == 2 * once['classes'][0]['count'] == 200
    assert twice['area_driven_ha'] == pytest.approx(2 * once['area_driven_ha'], abs=0.0011)
    assert twice['area_ha'] == once['area_ha']


def test_passes_side_by_side_are_all_mapped_ground(store):
    for n in range(8):
        write_run(store.runs, east=0.13 + n * 0.8, number=500 * n)
    store.layout = lambda: {'view': 0.8, 'width': 12, 'behind': 0, 'right': 0, 'order': [], 'offsets': {}}
    found = merged(store).summary()
    assert found['area_driven_ha'] == pytest.approx(0.064, abs=0.001)
    assert found['area_ha'] == pytest.approx(found['area_driven_ha'], abs=0.001)


def test_outputs_on_are_a_share_of_every_pass(store):
    """On for half of each of two passes is half, not all."""
    for number in (0, 500):
        write_run(store.runs, number=number, outputs=[(out, 0, 50) for out in range(4)])
    found = the_map(store)
    assert found['outputs_on_ha'] / found['area_driven_ha'] == pytest.approx(0.5, abs=0.01)


def test_outputs_on_all_the_way_is_all_of_it_where_cameras_overlap(tmp_path):
    store = MapStore(tmp_path / 'maps', layout=lambda: dict(RIG, width=3.2, view=1.0))
    for number, owl in enumerate(RIG['order']):
        write_run(store.runs_folder, owl=owl, number=number, outputs=[(0, 0, 100), (1, 0, 100)])
    found = the_map(store)
    assert found['outputs_on_ha'] / found['area_driven_ha'] == pytest.approx(0.5, abs=0.02)


def test_half_over_ground_already_driven(store):
    write_run(store.runs)
    write_run(store.runs, east=0.5, number=500)
    found = merged(store).summary()
    assert (found['area_ha'], found['area_driven_ha']) == (pytest.approx(0.015, abs=0.001), pytest.approx(0.02, abs=0.001))


def test_a_gap_in_the_positions_is_not_ground_seen(store):
    path = write_run(store.runs, metres=100, speed=2.0)
    rows = (path / 'track.jsonl').read_text().splitlines(True)
    (path / 'track.jsonl').write_text(''.join(rows[:11] + rows[40:]))
    one = merged(store)
    assert one.summary()['area_ha'] == pytest.approx((20 + 20) / 1e4, abs=0.0005)
    assert len(one.tracks()) == 2


def test_outputs_on(store):
    write_run(store.runs, metres=100, outputs=[(out, 0, 100) for out in (1, 2, 3, 4)])
    write_run(store.runs, metres=100, east=10, number=500, outputs=[(2, 20, 60)])
    found = the_map(store)
    assert found['outputs_on_ha'] == pytest.approx((100 + 40 / 4) / 1e4, abs=1e-4)


def test_ground_driven_with_outputs_on_and_no_detection_is_covered_but_not_searched(store):
    write_run(store.runs, metres=100, detecting=False, outputs=[(1, 0, 100)])
    one = merged(store)
    assert one.summary()['area_ha'] == one.summary()['area_driven_ha'] == pytest.approx(0.01, abs=0.0005)
    assert len(one.cells()[0]) == 0


# Where things are

def test_a_weed_is_across_the_picture_from_the_antenna(store):
    write_run(store.runs, weeds=[(50, 0.4)])
    points, names = merged(store).points()
    assert names == ['ryegrass']
    assert points[0][:2] == pytest.approx([0.4, 50], abs=0.02)


def test_each_owl_is_at_its_place_on_the_boom(tmp_path):
    store = MapStore(tmp_path / 'maps', layout=lambda: dict(RIG, behind=3.0, right=0.5))
    for n, owl in enumerate(RIG['order']):
        write_run(store.runs_folder, owl=owl, weeds=[(50, 0)], number=n)
    points, _ = merged(store).points()
    assert sorted(points[:, 0]) == pytest.approx([-4.0, -1.0, 2.0, 5.0], abs=0.02)
    assert points[:, 1] == pytest.approx([47.0] * 4, abs=0.02)
    assert the_map(store)['area_ha'] == pytest.approx(0.04, abs=0.001)


def test_an_owl_with_its_own_receiver_is_where_its_antenna_is(tmp_path):
    store = MapStore(tmp_path / 'maps', layout=lambda: dict(RIG, behind=3.0))
    write_run(store.runs_folder, owl='owl-4', weeds=[(50, 0)], gps='serial')
    points, _ = merged(store).points()
    assert points[0][:2] == pytest.approx([0, 50], abs=0.02)


def test_offsets_set_one_by_one():
    assert owl_offsets(dict(RIG, offsets={'owl-2': -2.0})) == {
        'owl-1': -4.5, 'owl-2': -2.0, 'owl-3': 1.5, 'owl-4': 4.5}


def test_two_owls_that_see_the_same_strip_share_it(tmp_path):
    store = MapStore(tmp_path / 'maps',
                     layout=lambda: {'width': 1.0, 'view': 1.0, 'order': ['owl-1', 'owl-2']})   # 0.5 m apart
    write_run(store.runs_folder, owl='owl-1', weeds=[(50, 0.4)])         # at +0.15: both see it
    write_run(store.runs_folder, owl='owl-2', weeds=[(50, -0.1)], number=1)
    one = merged(store)
    assert len(one.points()[0]) == 1
    assert one.summary()['area_ha'] == pytest.approx(100 * 1.5 / 1e4, abs=0.0006)


def test_an_owl_without_a_place_is_said_so(tmp_path):
    store = MapStore(tmp_path / 'maps', layout=lambda: dict(RIG, order=['owl-1', 'owl-2']))
    write_run(store.runs_folder, owl='owl-1')
    write_run(store.runs_folder, owl='owl-9', number=1)
    assert {o['id']: o['placed'] for o in the_map(store)['owls']} == {'owl-1': True, 'owl-9': False}


def test_one_owl_alone_needs_no_place(store):
    write_run(store.runs)
    assert the_map(store)['owls'] == [{'id': 'owl-1', 'complete': True, 'live': False, 'placed': True}]


def test_a_corrected_layout_corrects_the_maps_made(store):
    write_run(store.runs, weeds=[(50, 0.5)] * 10, sampled=True)
    assert the_map(store)['classes'][0]['count'] == 10
    store.use_layout({'view': 0.5})
    found = the_map(store)
    # Half as wide: the pictures were half as long too, so half were not counted
    assert found['classes'][0]['count'] == 20
    assert found['area_ha'] == pytest.approx(0.005, abs=0.0005)
    assert merged(store).points()[0][0][0] == pytest.approx(0.25, abs=0.02)


# Which map a run belongs to

def test_the_same_day_and_place_is_one_map(store):
    write_run(store.runs)
    write_run(store.runs, owl='owl-2', number=900)
    write_run(store.runs, owl='owl-1', north=5000, number=1800)
    write_run(store.runs, day='2026-12-23')
    assert sorted((m['id'], m['runs']) for m in store.maps()) == [
        ('20261222-1', 2), ('20261222-2', 1), ('20261223-1', 1)]


def test_fields_next_to_each_other_are_two_maps(store):
    store.fields.save_upload('a.geojson', square('House', -20, -20, 20, 200))
    store.fields.save_upload('b.geojson', square('Creek', 20, -20, 60, 200))
    write_run(store.runs)
    write_run(store.runs, east=40, number=900)
    write_run(store.runs, east=5, number=1800)
    assert sorted((m['name'], m['runs']) for m in store.maps()) == [('Creek', 1), ('House', 2)]


def test_a_boundary_added_later_names_the_map(store):
    write_run(store.runs)
    assert the_map(store)['name'] == 'Map 1'
    store.fields.save_upload('a.geojson', square('House', -20, -20, 20, 200))
    assert the_map(store)['name'] == 'House'


def test_the_field_typed_for_a_place_comes_back_the_next_day(store):
    write_run(store.runs)
    store.change(the_map(store)['id'], {'field': 'North paddock'})
    write_run(store.runs, day='2026-12-23')
    assert [m['name'] for m in store.maps()] == ['North paddock', 'North paddock']


def test_join_and_split(store):
    write_run(store.runs)
    far = write_run(store.runs, north=3000, number=900, weeds=[(10, 0)])
    first, second = sorted(m['id'] for m in store.maps())
    joined = store.join([first, second])
    assert joined['runs'] == 2 and joined['distance_km'] == 0.2
    apart = store.split(first, [far.name])
    assert apart['runs'] == 1 and apart['classes'][0]['count'] == 1
    assert len(store.maps()) == 2
    with pytest.raises(MapError):
        store.split(first, [far.name])


def test_the_id_of_a_map_is_never_used_again(store):
    """Something that keeps a copy of a map finds it by this id."""
    write_run(store.runs)
    write_run(store.runs, north=3000, number=900)
    used = {m['id'] for m in store.maps()}
    store.delete(max(used))
    again = MapStore(store.folder)
    write_run(again.runs_folder, north=6000, number=950)
    assert len(used) == 2 and len({m['id'] for m in again.maps()} - used) == 1


def test_maps_of_two_days_are_not_joined(store):
    write_run(store.runs)
    write_run(store.runs, day='2026-12-23')
    with pytest.raises(MapError, match='same day'):
        store.join([m['id'] for m in store.maps()])


def test_what_was_typed_and_grouped_survives_a_restart(store):
    write_run(store.runs)
    store.change(the_map(store)['id'], {'name': '  Spring   check ', 'product': 'Water', 'rate': '80 L/ha'})
    again, = MapStore(store.folder).maps()
    assert (again['name'], again['product'], again['rate']) == ('Spring check', 'Water', '80 L/ha')
    store.change(again['id'], {'name': ''})
    assert the_map(store)['name'] == 'Map 1'


def test_a_broken_index_costs_the_names_not_the_maps(store):
    write_run(store.runs)
    store.change(the_map(store)['id'], {'name': 'Spring'})
    (store.folder / 'maps.json').write_text('{"maps": [')
    again, = MapStore(store.folder).maps()
    assert again['name'] == 'Map 1' and again['runs'] == 1


# While it is being made

def test_a_live_map_grows_without_reading_it_all_again(store):
    path = write_run(store.runs, metres=50, ended=False, weeds=[(10, 0)])
    before = merged(store)
    assert before.summary()['live']
    more = write_run(store.runs.parent / 'other', north=52, metres=48, weeds=[(10, 0)])
    for name in ('track', 'points', 'counts'):
        with open(path / f'{name}.jsonl', 'ab') as f:
            f.write((more / f'{name}.jsonl').read_bytes().replace(b'T01:00:', b'T01:01:'))
    after = merged(store)
    assert after.runs[0] is before.runs[0]
    assert after.summary()['classes'][0]['count'] == 2


def test_growing_line_by_line_gives_the_same_map(store, tmp_path):
    whole = write_run(tmp_path / 'whole', metres=60, weeds=[(n, 0.3) for n in range(0, 60, 7)],
                      outputs=[(1, 5, 25)])
    part = store.runs / whole.name
    part.mkdir(parents=True)
    (part / 'run.json').write_text((whole / 'run.json').read_text())
    for name in ('track', 'points', 'counts', 'outputs'):
        (part / f'{name}.jsonl').touch()
    track = (whole / 'track.jsonl').read_bytes()
    for end in range(0, len(track) + 200, 131):          # cuts lines in half too
        (part / 'track.jsonl').write_bytes(track[:end])
        for each in store.maps():
            store.merged(each['id'])
    for name in ('points', 'counts', 'outputs'):
        (part / f'{name}.jsonl').write_bytes((whole / f'{name}.jsonl').read_bytes())
    grown = merged(store)
    other = MapStore(tmp_path / 'fresh', layout=lambda: {'view': 1.0})
    write_run(other.runs_folder, metres=60, weeds=[(n, 0.3) for n in range(0, 60, 7)], outputs=[(1, 5, 25)])
    fresh = merged(other)
    assert grown.summary() == fresh.summary()
    for a, b in zip(grown.cells(), fresh.cells()):
        assert a == pytest.approx(b)
    assert len(grown.tracks()) == len(fresh.tracks()) == 1


def test_a_damaged_line_costs_that_line(store):
    path = write_run(store.runs, weeds=[(10, 0), (20, 0)])
    with open(path / 'counts.jsonl', 'ab') as f:
        f.write(b'{"t": "2026\x00\n[1]\n' + b'{"n": {"ryegrass": 4}}\n')
    assert the_map(store)['classes'] == [{'name': 'ryegrass', 'count': 2, 'no_position': 4}]


# Layers

def test_filtering_by_class(store):
    write_run(store.runs, weeds=[(10, 0), (30, 0)], rocks=[(50, 0)])
    one = merged(store)
    assert one.cells(['rock'])[3].sum() == pytest.approx(1)
    assert one.cells()[3].sum() == pytest.approx(3)
    assert len(one.points(['rock'])[0]) == 1
    assert len(one.points([])[0]) == 0


def test_larger_squares_hold_the_same_weeds(store):
    write_run(store.runs, weeds=[(n, 0) for n in range(100)])
    one = merged(store)
    fine, coarse = one.cells(), one.cells(size=16.0)
    assert fine[3].sum() == pytest.approx(100) and coarse[3].sum() == pytest.approx(100)
    assert fine[2].sum() == pytest.approx(coarse[2].sum())
    assert len(coarse[0]) < len(fine[0]) / 4


def test_thinning_keeps_the_rare_class(store):
    write_run(store.runs, weeds=[(n / 10, 0) for n in range(1000)], rocks=[(50, 0)])
    points, names = merged(store).points(limit=50)
    assert len(points) <= 50
    assert (points[:, 2] == names.index('rock')).sum() == 1


def test_points_in_a_box(store):
    write_run(store.runs, weeds=[(10, 0), (90, 0)])
    south, north = at(0, 80), at(0, 95)
    points, _ = merged(store).points(box=[south['lat'], LON0 - 0.001, north['lat'], LON0 + 0.001])
    assert len(points) == 1


def test_patches(store):
    write_run(store.runs, weeds=[(10, 0), (13, 0), (14.5, 0), (60, 0)])
    near, far = merged(store).patches()
    assert (near['count'], far['count']) == pytest.approx((3, 1))
    assert far['area_m2'] == 2 * CELL_M ** 2 and len(far['rings'][0]) == 5     # half in each of two squares


def test_outlines_have_holes_and_no_needless_corners():
    ring = {(x, y) for x in range(3) for y in range(3)} - {(1, 1)}
    outer, hole = sorted(detection_map._outlines(ring), key=lambda r: -max(p[0] for p in r))

    def area(points):
        return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(points, points[1:])) / 2
    assert area(outer) == 9 and area(hole) == -1
    # Two squares that only touch at a corner are two rings
    assert sorted(area(r) for r in detection_map._outlines({(0, 0), (1, 1)})) == [1, 1]


# Copies from the OWLs, deleting, storage

def test_a_map_being_made_cannot_be_deleted(store):
    write_run(store.runs, ended=False)
    with pytest.raises(MapError) as refused:
        store.delete(the_map(store)['id'])
    assert refused.value.status == 409


def test_deleting_removes_the_runs_and_a_late_copy_stays_away(store):
    path = write_run(store.runs)
    store.delete(the_map(store)['id'])
    assert store.maps() == [] and not path.exists()
    assert store.receive({'run': path.name, 'file': 'run', 'at': 0, 'data': '{}'})['gone']
    assert MapStore(store.folder).receive({'run': path.name, 'file': 'run', 'at': 0, 'data': '{}'})['gone']


@pytest.mark.parametrize('change', [
    {'run': '../../etc'}, {'run': '20261222_..'  + '/x'}, {'run': 5}, {'file': 'maps'}, {'data': None},
    {'data': 'x' * (MapStore.MAX_PIECE + 1)}, {'at': '0'}, {'at': True}, {'data': '[1]'}, {'data': '{'}])
def test_messages_that_are_not_a_piece_of_a_run_are_ignored(store, change):
    piece = {'run': '20261222_s1_owl-1', 'file': 'run', 'at': 0, 'data': '{}', **change}
    assert store.receive(piece) is None
    assert not store.runs_folder.exists()


def test_a_full_controller_says_so_and_keeps_nothing(store, monkeypatch):
    monkeypatch.setattr(MapStore, 'MIN_FREE_MB', 1e12)
    answer = store.receive({'run': '20261222_s1_owl-1', 'file': 'run', 'at': 0, 'data': '{}'})
    assert answer['full'] and not store.runs_folder.exists()


def test_origin_and_axes():
    x, y = latlon_to_local(at(10, 20)['lat'], at(10, 20)['lon'], LAT0, LON0)
    assert (x, y) == pytest.approx((10, 20), abs=0.01)
    assert Merged.density(np.array([4.0, 0.1]), np.array([4.0, 1.0])) == pytest.approx([1.0, 1.0])


# What another unit sends, or a power cut leaves behind

@pytest.mark.parametrize('line', [
    '{"t": "2026-12-22T01:00:02.000Z", "lat": "x", "lon": 151.0}',
    '{"t": "2026-12-22T01:00:02.000Z", "lat": NaN, "lon": 1e999}',
    '{"t": "2026-12-22T01:00:02.000Z", "lat": 900, "lon": 151.0, "hd": [1], "n": {"ryegrass": "many"}}',
    '{"t": 5, "lat": -33.0, "lon": 151.0, "n": [1, 2], "s": 4, "cls": {"a": 1}, "x": "left", "conf": {}, "w": 1e300}',
    '[1, 2]', 'null', '{"lat": {"a": 1}}', pytest.param('{"lat": ' + '[' * 100_000, id='deep')])
def test_a_line_that_cannot_be_true_does_not_take_the_map_with_it(store, line):
    path = write_run(store.runs_folder, weeds=[(10, 0)])
    for name in FILES:
        with open(path / f'{name}.jsonl', 'a') as f:
            f.write(line + '\n')
    found, = store.maps()
    assert {c['name']: c['count'] for c in found['classes']}['ryegrass'] == 1
    merged = store.merged(found['id'])
    merged.cells(), merged.points(), merged.patches(), merged.tracks()
    json.dumps(found, allow_nan=False)


@pytest.mark.parametrize('changes', [
    {'view_m': 1e9}, {'view_m': 'wide'}, {'view_m': -1}, {'view_m': [1]}, {'outputs': 'four'}, {'outputs': -3},
    {'owl': ['a']}, {'day': '../../../x'}, {'day': 5}, {'started': 5}, {'gps': {}}])
def test_a_run_that_cannot_be_true_is_read_as_far_as_it_can(store, changes):
    path = write_run(store.runs_folder, weeds=[(10, 0)], outputs=[(1, 5, 9)])
    info = json.loads((path / 'run.json').read_text())
    (path / 'run.json').write_text(json.dumps(dict(info, **changes)))
    found, = store.maps()
    assert found['id'] == '20261222-1' and found['classes'][0]['count'] == 1
    json.dumps(store.details(found['id']))


def test_one_run_that_cannot_be_read_leaves_the_others(store, monkeypatch):
    write_run(store.runs_folder, weeds=[(10, 0)])
    bad = write_run(store.runs_folder, owl='owl-2', weeds=[(20, 0)], number=1)
    real = detection_map.RunMap.refresh

    def refresh(self):
        if self.path == bad:
            raise RuntimeError('no')
        real(self)
    monkeypatch.setattr(detection_map.RunMap, 'refresh', refresh)
    found, = store.maps()
    assert [o['id'] for o in found['owls']] == ['owl-1']


def test_a_run_that_cannot_be_placed_leaves_the_others(store, monkeypatch):
    write_run(store.runs_folder, weeds=[(10, 0)])
    bad = write_run(store.runs_folder, owl='owl-2', number=1)
    (bad / 'run.json').write_text('{"day": ' + '[' * 100_000)
    assert [o['id'] for o in store.maps()[0]['owls']] == ['owl-1']


def test_the_permanent_id_of_a_map(store):
    write_run(store.runs)
    far = write_run(store.runs, north=3000, number=900)
    maps = {m['id']: m['uid'] for m in store.maps()}
    first, second = sorted(maps)
    assert len(set(maps.values())) == 2 and all(len(uid) == 32 for uid in maps.values())
    assert store.change(first, {'name': 'Hill'})['uid'] == maps[first]
    assert store.join([first, second])['uid'] == maps[first]
    assert store.split(first, [far.name])['uid'] not in maps.values()
    assert {m['uid'] for m in MapStore(store.folder).maps()} == {m['uid'] for m in store.maps()}


def test_a_map_from_before_gets_a_permanent_id_that_stays(store):
    write_run(store.runs)
    store.maps()
    index = json.loads((store.folder / 'maps.json').read_text('utf-8'))
    del index['maps'][0]['uid']
    (store.folder / 'maps.json').write_text(json.dumps(index), 'utf-8')
    uid = the_map(MapStore(store.folder))['uid']
    assert len(uid) == 32 and the_map(MapStore(store.folder))['uid'] == uid
