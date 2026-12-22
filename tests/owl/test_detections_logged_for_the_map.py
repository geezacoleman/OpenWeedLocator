"""What detection finds is logged for the map while it sprays, recording or
not, and logging never holds up a relay.

A real Owl with its position pushed the way the controller does. The rules
for what makes a run, and for counting each weed once, are in
tests/unit/test_detection_log.py.
"""

import json
import os
import threading
import time

import pytest
from harness import PROMPT_S

M = 1 / 111_195


class Drive(threading.Thread):
    """A rig driving north at 18 km/h, a position every 0.2 s."""

    def __init__(self, r):
        super().__init__(daemon=True)
        self.r, self.going, self.metres = r, True, 0.0

    def run(self):
        while self.going:
            self.r.owl.dash._handle_gps_update({'latitude': -33.0 + self.metres * M, 'longitude': 151.0,
                                                'speed_kmh': 18.0, 'age_s': 0.2})
            time.sleep(0.2)
            self.metres += 1.0

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.going = False
        self.join()


def lines(folder, name):
    return [json.loads(line) for line in (folder / f'{name}.jsonl').read_text().splitlines()]


def along(row, key='lat'):
    return (row[key] + 33.0) / M


def test_a_drive_with_detection_on_leaves_its_weeds_track_and_outputs(rig, owl_home):
    runs = owl_home / 'maps' / 'runs'
    r = rig(dash='standalone', spray=False)
    with Drive(r) as drive:
        r.cam.card = True
        time.sleep(1.5)
        assert not runs.exists(), 'something was logged with detection off'
        r.cam.card = False

        r.spray_on()
        assert not r.owl._image_sample_enable
        on_from = drive.metres
        time.sleep(2.0)
        card_from, r.cam.card = drive.metres, True
        time.sleep(1.5)
        card_to, r.cam.card = drive.metres, False
        r.wait_for(lambda: (r.owl.dash.state['mapping'].get('placed') or 0) > 3, 'the count on the dashboard')
        r.wait_all_off()
        time.sleep(0.5)
        r.command('set_detection_enable', value=False)
        r.wait_for(lambda: not r.owl.detection_log.recording, 'the run to end')
    r.owl.detection_log.stop()

    folder, = runs.iterdir()
    track = [along(row) for row in lines(folder, 'track')]
    assert track == sorted(track) and track[0] <= on_from + 2
    assert json.loads((folder / 'run.json').read_text())['owl'] == r.owl.dash.device_id
    # Weeds only where the card was in view, and one output on over it
    points = lines(folder, 'points')
    assert {p['cls'] for p in points} == {'weed'} and len(points) >= 5
    assert card_from - 2 <= min(map(along, points)) and max(map(along, points)) <= card_to + 2
    assert sum(sum(row['n'].values()) for row in lines(folder, 'counts')) == len(points)
    outputs = lines(folder, 'outputs')
    assert outputs and all(0 < row['s'] < 4 for row in outputs)
    assert all(card_from - 2 <= along(row) <= along(row, 'lat2') <= card_to + 3 for row in outputs)


def test_storage_that_hangs_does_not_delay_a_relay(rig, owl_home, monkeypatch):
    r = rig(dash='standalone')
    hung = threading.Event()
    waiting = threading.Event()
    real = os.fsync

    def hang(fd):
        if threading.current_thread().name == 'detection-log':
            waiting.set()
            hung.wait(20)
        return real(fd)
    monkeypatch.setattr(os, 'fsync', hang)
    try:
        with Drive(r):
            assert waiting.wait(8), 'the log never wrote'
            for _ in range(3):
                on, off = r.show_card()
                assert on is not None and on < PROMPT_S and off < 1.0
    finally:
        hung.set()


@pytest.mark.allow_errors
def test_a_failure_in_the_log_is_reported_once_and_spraying_goes_on(rig, monkeypatch):
    r = rig(dash='standalone')
    errors = []
    monkeypatch.setattr(r.owl.logger, 'error', lambda message, **kw: errors.append(message))

    def broken(*args):
        raise RuntimeError('no')
    monkeypatch.setattr(r.owl.detection_log, 'frame', broken)
    monkeypatch.setattr(r.owl.detection_log, 'output', broken)
    r.owl.relay_controller.on_switch = broken
    on, off = r.show_card()
    assert on is not None and off is not None
    assert len([e for e in errors if 'not being logged for the map' in e]) == 1


def test_all_outputs_on_is_logged_as_work_done(rig, owl_home):
    r = rig(dash='standalone', spray=False)
    with Drive(r):
        r.command('set_detection_mode', value=2)
        r.wait_for(lambda: r.owl.detection_log.recording, 'the run to begin')
        time.sleep(1.5)
        r.command('set_detection_mode', value=1)
        r.wait_for(lambda: not r.owl.detection_log.recording, 'the run to end')
    r.owl.detection_log.stop()
    folder, = (owl_home / 'maps' / 'runs').iterdir()
    assert {row['det'] for row in lines(folder, 'track')} == {0}
    outputs = lines(folder, 'outputs')
    assert {row['out'] for row in outputs} == set(range(1, len(r.owl.relay_dict) + 1))
    assert all(along(row, 'lat2') > along(row) for row in outputs)


@pytest.mark.allow_errors
def test_the_view_width_can_be_changed_while_it_runs(rig, owl_home):
    r = rig(dash='standalone')
    r.command('set_view_width', value=0.8)
    for wrong in (None, 'x', 0, 500):
        r.command('set_view_width', value=wrong)
    with Drive(r):
        r.wait_for(lambda: r.owl.detection_log.recording, 'the run to begin')
        time.sleep(1.5)
    r.owl.detection_log.stop()
    folder, = (owl_home / 'maps' / 'runs').iterdir()
    assert json.loads((folder / 'run.json').read_text())['view_m'] == 0.8


def test_a_rig_owl_sends_its_run_and_heeds_the_answer(rig, owl_home):
    r = rig(dash='networked')
    sent = []
    r.owl.run_keeper._send = lambda payload: sent.append(payload) or True
    with Drive(r):
        r.wait_for(lambda: sent, 'the run to be sent')
        r.command('map_ack', run=sent[0]['run'], sizes={'track': 0, 'points': 0, 'counts': 0, 'outputs': 0})
        r.wait_for(lambda: any(p['file'] == 'track' and p['at'] == 0 for p in sent), 'the track to follow')
