"""Map only: detection runs and is logged, and no relay is ever switched on.

A real Owl with a green card (or a weed for the stand-in AI model) in view
throughout. Every assertion about spraying is on a relay pin being driven.
"""

import sys
import time
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / 'unit'))   # fake_yolo lives with the unit tests

from fake_yolo import CROP, WEED                              # noqa: E402
from test_map_only_classes_at_the_relay import ROCK, build    # noqa: E402
from test_tracked_detections_at_the_relay import in_lane      # noqa: E402

LOOK_S = 0.5


@pytest.fixture
def r(rig):
    def start(*overrides, **kwargs):
        r = rig(dash='standalone', overrides=list(overrides), **kwargs)
        r.cam.card = True
        return r
    return start


def ons(r, mark):
    return [relay for _, relay, on in r.drives_since(mark) if on]


def assert_mapping(r, mark):
    """Detection is running on the card and nothing has been switched on."""
    frames = r.cam.frames
    time.sleep(LOOK_S)
    assert r.cam.frames > frames and r.owl._detection_enable
    assert ons(r, mark) == [] and not r.relays_on()
    spray = r.owl.dash.state['spray']
    assert (spray['request'], spray['effective']) == ('map', 'map')
    assert (r.owl.dash.state['detection_enable'], r.owl.dash.state['detection_mode']) == (False, 1)


def seen(r, monkeypatch):
    """The frames handed to the detection log from now on."""
    frames = []
    monkeypatch.setattr(r.owl.detection_log, 'frame', frames.append)
    return frames


@pytest.mark.parametrize('on_error', ['off', 'on'])
def test_a_weed_in_view_is_logged_and_not_sprayed(r, monkeypatch, on_error):
    r = r(('System', 'on_error', on_error))
    frames, mark = seen(r, monkeypatch), r.mark()
    r.command('set_map_only', value=True)
    assert_mapping(r, mark)
    assert [name for frame in frames[-3:] for name, _, _ in frame.loose] == ['weed'] * 3

    r.command('set_map_only', value=False)
    assert r.owl._spray_request == 'off' and not r.owl._detection_enable
    r.command('set_detection_enable', value=True)        # the card does spray otherwise
    r.wait_for(lambda: ons(r, mark), 'the card to be sprayed')


@pytest.mark.parametrize('before', ['set_detection_enable', 'set_detection_mode'])
def test_starting_it_while_spraying_stops_the_spraying(r, before):
    r = r()
    r.command(before, value=2 if before == 'set_detection_mode' else True)
    r.wait_for(r.relays_on, 'spraying')
    r.command('set_map_only', value=True)
    r.wait_all_off()
    time.sleep(0.1)
    assert_mapping(r, r.mark())


def test_switching_it_off_does_not_stop_spraying(r):
    r = r()
    r.command('set_detection_enable', value=True)
    r.command('set_map_only', value=False)
    assert r.owl._spray_request == 'spot'


@pytest.mark.allow_errors
@pytest.mark.parametrize('code, possible', [('camera_lost', False), ('ai_lost', False),
                                            ('relay_stuck', True)])
def test_no_fault_makes_it_spray_under_on_error_on(r, code, possible):
    r = r(('System', 'on_error', 'on'))
    r.command('set_map_only', value=True)
    mark = r.mark()
    r.owl._fault(code, 'test', detection_possible=possible)
    r.owl._update_state_once()
    assert_mapping(r, mark)


@pytest.mark.allow_errors
def test_a_fault_under_on_error_off_ends_it_and_it_stays_off(r):
    r = r()
    r.command('set_map_only', value=True)
    mark = r.mark()
    r.owl._fault('relay_stuck', 'test', detection_possible=True)
    r.owl._update_state_once()
    assert r.owl._spray_request == 'off' and not r.owl._detection_enable
    r.owl._clear_fault('relay_stuck')
    time.sleep(LOOK_S)
    assert not r.owl._detection_enable and ons(r, mark) == []


def test_output_tests_and_hold_are_refused_and_a_running_one_is_ended(r):
    r = r()
    r.owl.hold_spray(1500)
    r.wait_all_on()
    r.command('set_map_only', value=True)
    r.wait_all_off()
    mark = r.mark()
    assert r.owl.hold_spray(1500) == {'ok': False, 'reason': 'map_only'}
    assert r.owl.test_nozzles([0], 1)['reason'] == 'map_only'
    assert_mapping(r, mark)


# ---------------------------------------------------------------------------
# The spray switch
# ---------------------------------------------------------------------------

UTE = [('Controller', 'switch_purpose', 'detection')]


@pytest.mark.parametrize('controller, blanket, becomes', [
    ('ute', False, 'spot'), ('advanced', False, 'spot'), ('advanced', True, 'blanket')])
def test_the_spray_switch_ends_it_and_sprays(r, monkeypatch, controller, blanket, becomes):
    r = r(*(UTE if controller == 'ute' else []), controller=controller)
    r.switch(detection=False)
    mark = r.mark()
    r.command('set_map_only', value=True)
    assert_mapping(r, mark)                    # the switch is off, and it runs

    r.switch(detection=True, blanket=blanket)
    r.wait_for(lambda: ons(r, mark), 'spraying')
    spray = r.owl.dash.state['spray']
    assert (spray['request'], spray['map_ended_by_switch']) == (becomes, True)

    refused = r.owl.request_spray('map')       # not while it is on
    assert (refused['refused'], refused['request']) == ('switch_on', becomes)
    assert r.owl.dash.state['spray']['refusal']['reason_text'] == 'Turn the cab switch off first'

    r.switch(detection=False)
    r.wait_all_off()
    assert r.owl.dash.state['spray']['refusal'] is None
    r.command('set_map_only', value=True)
    time.sleep(0.1)
    assert_mapping(r, r.mark())
    assert r.owl.dash.state['spray']['map_ended_by_switch'] is False


@pytest.mark.allow_errors
def test_the_fault_that_ended_it_stays_the_reason_with_the_switch_off(r):
    """Every tick after the stop finds the switch off, which is not why it stopped."""
    r = r(*UTE, controller='ute')
    r.switch(detection=False)
    r.command('set_map_only', value=True)
    mark = r.mark()
    assert_mapping(r, mark)
    r.owl._fault('relay_stuck', 'test', detection_possible=True)
    for _ in range(3):
        r.owl._update_state_once()
    assert r.owl.dash.state['spray']['reason'] == 'fault:off:relay_stuck'
    r.owl._clear_fault('relay_stuck')
    time.sleep(LOOK_S)
    assert not r.owl._detection_enable and ons(r, mark) == []


@pytest.mark.allow_errors
def test_after_a_fault_a_switch_turned_off_is_the_reason(r):
    r = r(*UTE, controller='ute')
    r.owl._fault('relay_stuck', 'test', detection_possible=True)
    r.wait_all_off()
    r.switch(detection=False)
    r.owl._update_state_once()
    assert r.owl.dash.state['spray']['reason'] == 'switch_off'


def test_the_screens_stop_saying_the_switch_ended_it_after_a_minute(r, monkeypatch):
    r = r(*UTE, controller='ute')
    r.switch(detection=False)
    r.command('set_map_only', value=True)
    r.switch(detection=True)
    assert r.owl.dash.state['spray']['map_ended_by_switch'] is True
    r.owl._map_ended_by_switch_at -= 61
    r.owl._update_state_once()
    assert r.owl.dash.state['spray']['map_ended_by_switch'] is False


# ---------------------------------------------------------------------------
# What is logged from the AI modes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('tracking, ids', [(False, None), (True, [1, 2, 3])])
def test_every_class_to_act_on_or_map_is_logged_in_map_only(rig, monkeypatch, tmp_path, tracking, ids):
    """detect_classes = weed, map_classes = rock. Spraying logs the map list;
    Map only logs what would have been sprayed as well. Crop is neither."""
    r, scene = build(rig, monkeypatch, tmp_path, tracking=tracking)
    scene.show(rows=[in_lane(0), in_lane(2, ROCK), in_lane(3, CROP)], ids=ids)

    def logged():
        frames = seen(r, monkeypatch)
        r.wait_for(lambda: len(frames) > 5, 'frames')
        frame = frames[-1]
        return sorted([t[1] for t in frame.tracked if t[2]] + [name for name, _, _ in frame.loose])

    r.spray_on()
    assert logged() == ['rock']
    r.command('set_map_only', value=True)
    r.wait_all_off()
    mark = r.mark()
    assert logged() == ['rock', 'weed']
    assert ons(r, mark) == []


def test_hybrid_logs_green_weeds_and_mapped_rocks_but_no_crop(rig, monkeypatch, tmp_path):
    import cv2
    r, scene = build(rig, monkeypatch, tmp_path, ('GreenOnGreen', 'crop_buffer_px', '0'),
                     algorithm='gog-hybrid', detect='crop')
    green = r.cam._bare.copy()
    for lane in (0, 1):                # a plant in the crop, another in the open
        cv2.rectangle(green, (lane * 104 + 42, 150), (lane * 104 + 62, 170), (60, 180, 60), -1)
    scene.show(rows=[in_lane(0, CROP), in_lane(2, ROCK)])
    r.cam._bare = green
    mark = r.mark()
    r.command('set_map_only', value=True)
    time.sleep(0.3)
    frames = seen(r, monkeypatch)
    r.wait_for(lambda: len(frames) > 5, 'frames')
    names = [(name, box[0] // 104) for name, _, box in frames[-1].loose]
    assert sorted(names) == [('rock', 2), ('weed', 1)] and ons(r, mark) == []
