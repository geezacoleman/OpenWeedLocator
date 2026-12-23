"""The classes chosen in the settings against the classes in the model.

None of them in the model: detection is refused with a fault, whatever
on_error is, and a change that would cause it while detection runs is refused.
Lost while running it follows on_error. Some missing: the rest are sprayed, with a warning. None
chosen: every class. A real Owl with a stand-in model (tests/unit/fake_yolo.py);
every spray assertion is on a relay pin being driven.
"""

import copy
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
          spray=True, controller='none', extra=()):
    scene = Scene()
    fake_yolo.install(monkeypatch, fake_yolo.Model(scene, tracker=scene.tracker))
    r = rig(controller=controller, dash='standalone', spray=spray, overrides=[
        ('System', 'algorithm', algorithm),
        ('System', 'on_error', on_error),
        ('GreenOnGreen', 'model_path', fake_yolo.model_file(tmp_path)),
        ('GreenOnGreen', 'detect_classes', detect),
        ('GreenOnGreen', 'crop_buffer_px', '0'),
        ('Tracking', 'tracking_enabled', str(tracking)), *extra])
    assert r.owl.running_algorithm == algorithm, 'the AI detector did not load'
    return r, scene


def fault(r):
    return (r.owl._fault_state or {}).get('code')


@pytest.mark.allow_errors
@pytest.mark.parametrize('on_error', ['off', 'on'])
def test_none_of_the_classes_in_the_model_refuses_detection_until_one_is_chosen(
        rig, monkeypatch, tmp_path, on_error):
    r, scene = build(rig, monkeypatch, tmp_path, detect='ryegrass', spray=False, on_error=on_error)
    r.wait_for(lambda: fault(r) == 'ai_classes', 'the class fault')
    r.wait_for(lambda: r.owl.dash.state['fault'], 'the fault on the dashboard')
    shown = r.owl.dash.state['fault']
    assert shown['action'] == 'nozzles_off'
    for said in ('weeds', 'ryegrass', 'Open AI models'):
        assert said in shown['message']

    mark = r.mark()
    r.command('set_detection_enable', value=True)
    scene.show(rows=IN_VIEW)
    time.sleep(0.5)
    assert not [d for d in r.drives_since(mark) if d[2]]
    assert r.owl.relay_controller.mode == 'off'
    spray = r.owl.dash.state['spray']
    assert spray['request'] == 'off'
    assert spray['refusal'] == {'request': 'spot', 'reason': 'fault:off:ai_classes',
                                'reason_text': 'Chosen classes not in model'}
    r.command('set_map_only', value=True)
    r.wait_for(lambda: r.owl.dash.state['spray']['refusal']['request'] == 'map', 'Map only refused too')

    r.command('set_detect_classes', value=['weed'])
    r.wait_for(lambda: fault(r) is None, 'the fault to clear')
    time.sleep(0.3)
    assert not [d for d in r.drives_since(mark) if d[2]], 'spraying came back by itself'
    assert r.owl.dash.state['spray']['refusal'] is None
    scene.clear()
    r.spray_on()
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0]


@pytest.mark.allow_errors
@pytest.mark.parametrize('algorithm', ['gog', 'gog-hybrid'])
@pytest.mark.parametrize('tracking, ids', [(False, None), (True, [1, 2])])
def test_a_start_before_the_model_is_checked_is_refused_too(
        rig, monkeypatch, tmp_path, algorithm, tracking, ids):
    """A switch that is on at boot asks before the fault is known. on_error =
    on must not read that as detection having been lost."""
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
    assert r.owl._fault_state['action'] == 'nozzles_off'
    assert r.owl.dash.state['spray']['request'] == 'off', 'Detection shows on and can do nothing'
    assert r.owl.dash.state['spray']['reason'] == 'fault:off:ai_classes'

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


def test_a_class_marked_as_not_a_weed_is_acted_on_as_before(rig, monkeypatch, tmp_path):
    """[Maps] not_weeds is for counting only."""
    r, scene = build(rig, monkeypatch, tmp_path, detect='weed', extra=[('Maps', 'not_weeds', 'weed')])
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0]


def test_no_classes_chosen_is_every_class(rig, monkeypatch, tmp_path):
    r, scene = build(rig, monkeypatch, tmp_path, detect='')
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0, 2]
    assert r.owl.dash.state['class_warning'] is None and fault(r) is None


def saved(r, key):
    return r.owl.config.get('GreenOnGreen', key)


@pytest.mark.parametrize('on_error', ['off', 'on'])
def test_classes_the_model_does_not_have_are_refused_while_detecting(rig, monkeypatch, tmp_path, on_error):
    r, scene = build(rig, monkeypatch, tmp_path, detect='weed', on_error=on_error)
    r.command('set_detect_classes', value=['ryegrass'])
    time.sleep(0.3)
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0], 'the old classes stopped before the change was refused'
    r.wait_for(lambda: r.owl.dash.state['class_warning'], 'the refusal')
    assert r.owl.dash.state['class_warning'] == 'Not changed: ryegrass not in weeds. Turn Detection off first.'
    assert r.owl._detect_classes_list == ['weed'] and saved(r, 'detect_classes') == 'weed'
    assert fault(r) is None and r.owl.relay_controller.mode == 'spot'
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0]

    r.owl._change_refused_until = time.monotonic()
    r.wait_for(lambda: r.owl.dash.state['class_warning'] is None, 'the message to go')


def other_model(monkeypatch, tmp_path, names):
    """A second model file, with its own class names."""
    path = fake_yolo.model_file(tmp_path, 'grass.pt')
    from utils import greenongreen
    first = greenongreen.YOLO

    def load(path, *args, **kwargs):
        model = first(path, *args, **kwargs)
        if 'grass' in str(path):
            model = copy.copy(model)
            model.names = names
        return model
    monkeypatch.setattr(greenongreen, 'YOLO', load)
    return path


@pytest.mark.parametrize('classes_first', [True, False])
def test_a_model_and_its_classes_change_together_while_detecting(rig, monkeypatch, tmp_path, classes_first):
    r, scene = build(rig, monkeypatch, tmp_path, detect='weed')
    grass = other_model(monkeypatch, tmp_path, {0: 'ryegrass', 1: 'crop'})

    def classes():
        r.command('set_detect_classes', value=['ryegrass'])

    def model():
        r.owl._pending_model = grass
    first, second = (classes, model) if classes_first else (model, classes)
    first()
    time.sleep(0.5)
    assert r.owl.relay_controller.mode == 'spot'
    second()
    r.wait_for(lambda: r.owl._ai_running[0].name == 'grass', 'the new model')
    r.wait_for(lambda: r.owl._detect_classes_list == ['ryegrass'], 'its classes')
    time.sleep(2.2)
    assert fault(r) is None and r.owl.dash.state['class_warning'] is None
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0]


@pytest.mark.allow_errors
def test_a_model_without_the_chosen_classes_is_refused_while_detecting(rig, monkeypatch, tmp_path):
    r, scene = build(rig, monkeypatch, tmp_path, detect='weed', on_error='on')
    r.owl._pending_model = other_model(monkeypatch, tmp_path, {0: 'ryegrass', 1: 'crop'})
    r.wait_for(lambda: r.owl.dash.state['class_warning'], 'the refusal')
    assert 'weed not in grass' in r.owl.dash.state['class_warning']
    assert r.owl._pending_model is None and r.owl._ai_running[0].name == 'weeds'
    assert relays_for(r, scene, rows=IN_VIEW)[0] == [0]

    # With detection off it loads, and the fault says what is wrong
    r.command('set_detection_enable', value=False)
    r.wait_for(lambda: r.owl.relay_controller.mode == 'off', 'detection off')
    r.owl._pending_model = str(tmp_path / 'grass.pt')
    r.wait_for(lambda: fault(r) == 'ai_classes', 'the class fault')


@pytest.mark.allow_errors
@pytest.mark.parametrize('on_error, mode', [('off', 'off'), ('on', 'blanket')])
def test_classes_lost_while_detecting_follow_on_error(rig, monkeypatch, tmp_path, on_error, mode):
    r, _ = build(rig, monkeypatch, tmp_path, detect='weed', on_error=on_error)
    r.wait_for(lambda: r.owl._classes_ok, 'detection to work once')
    r.owl._gog_detector.update_detect_classes(['ryegrass'])
    r.wait_for(lambda: fault(r) == 'ai_classes', 'the class fault')
    r.wait_for(lambda: r.owl.relay_controller.mode == mode, f'outputs {mode}')


@pytest.mark.allow_errors
@pytest.mark.parametrize('on_error', ['off', 'on'])
def test_the_cab_switch_is_refused_and_has_to_be_turned_on_again(rig, monkeypatch, tmp_path, on_error):
    r, scene = build(rig, monkeypatch, tmp_path, detect='ryegrass', on_error=on_error, spray=False,
                     controller='ute')
    r.wait_for(lambda: fault(r) == 'ai_classes', 'the class fault')
    mark = r.mark()
    r.switch(detection=True)
    scene.show(rows=IN_VIEW)
    time.sleep(0.5)
    assert not [d for d in r.drives_since(mark) if d[2]]
    r.command('set_detect_classes', value=['weed'])
    r.wait_for(lambda: fault(r) is None, 'the fault to clear')
    time.sleep(0.3)
    assert not [d for d in r.drives_since(mark) if d[2]], 'it came back by itself'
    assert r.owl._switch_again_needed()
    r.switch(detection=False)
    r.wait_for(lambda: r.owl._switch_seen == 'off', 'the switch off')
    scene.clear()
    r.switch(detection=True)
    r.wait_for(lambda: r.owl.relay_controller.mode == 'spot', 'detection')


@pytest.mark.allow_errors
def test_leaving_ai_clears_the_fault(rig, monkeypatch, tmp_path):
    r, _ = build(rig, monkeypatch, tmp_path, detect='ryegrass', spray=False)
    r.wait_for(lambda: fault(r) == 'ai_classes', 'the class fault')
    r.command('set_algorithm', value='exhsv')
    r.wait_for(lambda: r.owl.running_algorithm == 'exhsv', 'colour detection')
    r.wait_for(lambda: fault(r) is None, 'the fault to clear')
