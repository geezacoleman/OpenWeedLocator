"""A class recorded on the map only must never switch an output.

[GreenOnGreen] map_classes has the model look for more than it acts on: rocks
beside weeds, say. A real Owl runs each AI mode with a rock and a weed in
view (the model is tests/unit/fake_yolo.py) and every assertion is on a relay
pin being driven.

    lane 0      lane 1       lane 2       lane 3        (416 px frame, 4 relays)
    weed        -            rock         -
"""

import sys
import time
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / 'unit'))   # fake_yolo lives with the unit tests

import cv2                                                    # noqa: E402
import fake_yolo                                              # noqa: E402
from fake_yolo import CROP, WEED, Results                     # noqa: E402
from test_tracked_detections_at_the_relay import Scene, in_lane, lost, relays_for  # noqa: E402

ROCK = 2
NAMES = {0: 'weed', 1: 'crop', 2: 'rock'}
IN_VIEW = [in_lane(0), in_lane(2, ROCK)]


def build(rig, monkeypatch, tmp_path, *overrides, algorithm='gog', detect='weed', maps='rock',
          tracking=False, task='detect'):
    scene = Scene()
    fake_yolo.install(monkeypatch, fake_yolo.Model(scene, task=task, names=NAMES,
                                                   tracker=scene.tracker))
    r = rig(dash='standalone', overrides=[
        ('System', 'algorithm', algorithm),
        ('GreenOnGreen', 'model_path', fake_yolo.model_file(tmp_path)),
        ('GreenOnGreen', 'detect_classes', detect),
        ('GreenOnGreen', 'map_classes', maps),
        ('Tracking', 'tracking_enabled', str(tracking)),
        ('Tracking', 'detection_persist_frames', '10'),
        *overrides])
    assert r.owl.running_algorithm == algorithm, 'the AI detector did not load'
    r.wait_for(lambda: scene.frames >= 2, 'frames to reach the model')
    return r, scene


def fired(r, scene, **shown):
    return relays_for(r, scene, **shown)[0]


def outlines(rows):
    return [[(x1, y1), (x2, y1), (x2, y2), (x1, y2)] for (x1, y1, x2, y2), _, _ in rows]


@pytest.mark.parametrize('tracking, ids', [
    (False, None),
    (True, [1, 2]),
    (True, None),           # tracking on, nothing tracked yet: raw detections
])
def test_the_weed_is_sprayed_and_the_mapped_rock_is_not(rig, monkeypatch, tmp_path, tracking, ids):
    r, scene = build(rig, monkeypatch, tmp_path, tracking=tracking)
    assert fired(r, scene, rows=IN_VIEW, ids=ids) == [0]
    assert fired(r, scene, rows=[in_lane(2, ROCK)], ids=ids and [2]) == []

    # The rock was seen all the same, for the map
    scene.show(rows=IN_VIEW, ids=ids)
    detector = r.owl._gog_detector
    r.wait_for(lambda: ROCK in [d['cls'] for d in detector.detections()], 'the rock to be reported')
    assert detector.maps(ROCK) and not detector.maps(WEED)


def test_a_rock_the_tracker_loses_is_not_sprayed_where_it_is_predicted(rig, monkeypatch, tmp_path):
    r, scene = build(rig, monkeypatch, tmp_path, tracking=True)
    assert fired(r, scene, rows=IN_VIEW, ids=[1, 2]) == [0]
    assert fired(r, scene, lost=[lost(1, lane=1, cls=WEED, age=2),
                                 lost(2, lane=3, cls=ROCK, age=2)]) == [1]


@pytest.mark.parametrize('tracking, ids', [(False, None), (True, [1, 2])])
def test_zone_actuation_ignores_the_outline_of_a_mapped_rock(
        rig, monkeypatch, tmp_path, tracking, ids):
    r, scene = build(rig, monkeypatch, tmp_path, ('GreenOnGreen', 'actuation_mode', 'zone'),
                     tracking=tracking, task='segment')
    time.sleep(0.1)
    mark = r.mark()
    scene._results = Results(IN_VIEW, ids, polygons=outlines(IN_VIEW))
    time.sleep(0.4)
    scene.clear()
    time.sleep(0.15)
    r.wait_all_off()
    assert sorted({relay for _, relay, on in r.drives_since(mark) if on}) == [0]


@pytest.mark.parametrize('tracking, ids', [(False, None), (True, [1, 2])])
def test_hybrid_sprays_the_weed_beside_a_mapped_rock_and_not_the_crop(
        rig, monkeypatch, tmp_path, tracking, ids):
    """Hybrid finds green and leaves out what the model calls crop. Green in
    the box of a mapped rock is a weed; green in the crop is not. The rock
    itself is not green, so by itself it switches nothing."""
    r, scene = build(rig, monkeypatch, tmp_path, ('GreenOnGreen', 'crop_buffer_px', '0'),
                     algorithm='gog-hybrid', detect='crop', tracking=tracking)
    rows = [in_lane(0, CROP), in_lane(2, ROCK)]
    assert fired(r, scene, rows=rows, ids=ids) == []

    bare = r.cam._bare.copy()
    green = bare.copy()
    for lane in (0, 2):                 # a plant in the crop, another by the rock
        cv2.rectangle(green, (lane * 104 + 42, 150), (lane * 104 + 62, 170), (60, 180, 60), -1)
    scene.show(rows=rows, ids=ids)      # the crop is known before green appears
    time.sleep(0.3)
    mark = r.mark()
    r.cam._bare = green
    time.sleep(0.4)
    r.cam._bare = bare
    time.sleep(0.15)
    r.wait_all_off()
    assert sorted({relay for _, relay, on in r.drives_since(mark) if on}) == [2]


def test_moving_a_class_between_map_and_act_takes_effect_live(rig, monkeypatch, tmp_path):
    r, scene = build(rig, monkeypatch, tmp_path, maps='')
    assert fired(r, scene, rows=IN_VIEW) == [0]

    r.command('set_map_classes', value=['weed', 'rock'])
    r.wait_for(lambda: r.owl._gog_detector.maps(ROCK), 'the map list to reach the detector')
    assert fired(r, scene, rows=IN_VIEW) == [0], 'mapping a class switched its output on'

    r.command('set_detect_classes', value=['weed', 'rock'])
    r.wait_for(lambda: r.owl._gog_detector.acts_on(ROCK), 'the act list to reach the detector')
    assert fired(r, scene, rows=IN_VIEW) == [0, 2]

    r.command('set_detect_classes', value='weed')
    r.wait_for(lambda: not r.owl._gog_detector.acts_on(ROCK), 'the act list to reach the detector')
    assert fired(r, scene, rows=IN_VIEW) == [0]
    assert r.owl.dash.state['map_classes'] == ['weed', 'rock']
    assert r.owl.dash.state['detect_classes'] == ['weed']


def test_switching_tracking_on_and_off_never_lets_a_rock_through(rig, monkeypatch, tmp_path):
    """The dashboard thread flips tracking at any point in a frame, and a
    tracked frame holds every class until owl.py filters it."""
    r, scene = build(rig, monkeypatch, tmp_path, tracking=True)
    model = r.owl._gog_detector.model
    show_tracked = Results([in_lane(2, ROCK), in_lane(3, CROP)], [7, 8])
    show_plain = Results([in_lane(2, ROCK)])           # predict() filters by classes=
    track, predict = model.track, model.predict

    def slow_track(**kwargs):
        track(**kwargs)
        time.sleep(0.02)                               # inference takes time on a Pi
        return [show_tracked]

    def slow_predict(**kwargs):
        predict(**kwargs)
        time.sleep(0.02)
        return [show_plain]

    model.track, model.predict = slow_track, slow_predict
    mark = r.mark()
    for i in range(30):
        r.command('set_tracking', value=bool(i % 2))
        time.sleep(0.037)
    model.track, model.predict = track, predict
    assert [relay for _, relay, on in r.drives_since(mark) if on] == []
    r.wait_all_off()
