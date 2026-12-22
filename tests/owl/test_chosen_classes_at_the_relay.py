"""The classes chosen in the settings against the classes in the model.

None of them in the model: nothing is sprayed and it is a fault that says
what to choose. Some missing: the rest are sprayed, with a warning. None
chosen: every class. A real Owl with a stand-in model (tests/unit/fake_yolo.py);
every spray assertion is on a relay pin being driven.
"""

import sys
import time
from pathlib import Path

import cv2
import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / 'unit'))   # fake_yolo lives with the unit tests

import fake_yolo                                              # noqa: E402
from fake_yolo import CROP                                    # noqa: E402
from test_tracked_detections_at_the_relay import Scene, in_lane, relays_for  # noqa: E402

IN_VIEW = [in_lane(0), in_lane(2, CROP)]


def build(rig, monkeypatch, tmp_path, detect, algorithm='gog', on_error='off', tracking=False,
          spray=True):
    scene = Scene()
    fake_yolo.install(monkeypatch, fake_yolo.Model(scene, tracker=scene.tracker))
    r = rig(dash='standalone', spray=spray, overrides=[
        ('System', 'algorithm', algorithm),
        ('System', 'on_error', on_error),
        ('GreenOnGreen', 'model_path', fake_yolo.model_file(tmp_path)),
        ('GreenOnGreen', 'detect_classes', detect),
        ('GreenOnGreen', 'crop_buffer_px', '0'),
        ('Tracking', 'tracking_enabled', str(tracking))])
    assert r.owl.running_algorithm == algorithm, 'the AI detector did not load'
    return r, scene


def fault(r):
    return (r.owl._fault_state or {}).get('code')


@pytest.mark.allow_errors
def test_none_of_the_classes_in_the_model_is_a_fault_until_one_is_chosen(rig, monkeypatch, tmp_path):
    r, scene = build(rig, monkeypatch, tmp_path, detect='ryegrass', spray=False)
    r.wait_for(lambda: fault(r) == 'ai_classes', 'the class fault')
    r.wait_for(lambda: r.owl.dash.state['fault'], 'the fault on the dashboard')
    shown = r.owl.dash.state['fault']
    assert shown['action'] == 'nozzles_off'
    for said in ('weeds', 'ryegrass', 'Open AI models', 'weed, crop'):
        assert said in shown['message']

    mark = r.mark()
    r.command('set_detection_enable', value=True)
    scene.show(rows=IN_VIEW)
    time.sleep(0.5)
    assert not [d for d in r.drives_since(mark) if d[2]]
    assert r.owl.relay_controller.mode == 'off'

    r.command('set_detect_classes', value=['weed'])
    r.wait_for(lambda: fault(r) is None, 'the fault to clear')
    time.sleep(0.3)
    assert not [d for d in r.drives_since(mark) if d[2]], 'spraying came back by itself'
    scene.clear()
    r.spray_on()
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0]


@pytest.mark.allow_errors
@pytest.mark.parametrize('algorithm', ['gog', 'gog-hybrid'])
@pytest.mark.parametrize('tracking, ids', [(False, None), (True, [1, 2])])
def test_on_error_on_never_makes_unknown_classes_spray(
        rig, monkeypatch, tmp_path, algorithm, tracking, ids):
    """on_error = on keeps spot spraying running through a fault. With no known
    class there is nothing to spray; in hybrid nothing to protect."""
    r, scene = build(rig, monkeypatch, tmp_path, detect='wheat', algorithm=algorithm,
                     on_error='on', tracking=tracking)
    green = r.cam._bare.copy()
    cv2.rectangle(green, (240, 150), (260, 170), (60, 180, 60), -1)
    mark = r.mark()
    r.cam._bare = green
    scene.show(rows=IN_VIEW, ids=ids)
    r.wait_for(lambda: fault(r) == 'ai_classes', 'the class fault')
    time.sleep(0.3)
    assert not [d for d in r.drives_since(mark) if d[2]]
    assert r.owl._fault_state['action'] == 'no_targets'

    # All outputs on is the operator's own choice and still works
    r.command('set_detection_mode', value=2)
    r.wait_all_on()


def test_some_of_the_classes_missing_is_a_warning(rig, monkeypatch, tmp_path):
    r, scene = build(rig, monkeypatch, tmp_path, detect='ryegrass, weed')
    warning = r.owl.dash.state['class_warning']
    assert 'ryegrass' in warning and 'Acting on: weed' in warning
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0]
    assert fault(r) is None
    r.command('set_detect_classes', value=['weed'])
    r.wait_for(lambda: r.owl.dash.state['class_warning'] is None, 'the warning to clear')


def test_no_classes_chosen_is_every_class(rig, monkeypatch, tmp_path):
    r, scene = build(rig, monkeypatch, tmp_path, detect='')
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0, 2]
    assert r.owl.dash.state['class_warning'] is None and fault(r) is None


def test_classes_that_arrive_just_before_their_model_do_not_stop_spraying(
        rig, monkeypatch, tmp_path):
    r, scene = build(rig, monkeypatch, tmp_path, detect='weed')
    r.command('set_detect_classes', value=['ryegrass'])
    time.sleep(0.5)
    assert relays_for(r, scene, rows=IN_VIEW, seconds=0.2)[0] == []
    r.command('set_detect_classes', value=['weed'])
    time.sleep(2.2)
    assert fault(r) is None and r.owl.relay_controller.mode == 'spot'
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0]


@pytest.mark.allow_errors
def test_leaving_ai_clears_the_fault(rig, monkeypatch, tmp_path):
    r, _ = build(rig, monkeypatch, tmp_path, detect='ryegrass', spray=False)
    r.wait_for(lambda: fault(r) == 'ai_classes', 'the class fault')
    r.command('set_algorithm', value='exhsv')
    r.wait_for(lambda: r.owl.running_algorithm == 'exhsv', 'colour detection')
    r.wait_for(lambda: fault(r) is None, 'the fault to clear')
