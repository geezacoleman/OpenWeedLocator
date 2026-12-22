"""utils/detection_log.py: the track kept while detection is on."""

import json
from datetime import datetime

import pytest

import utils.detection_log as detection_log
from utils.detection_log import RunTrack

M = 1 / 111_195          # degrees of latitude per metre (the haversine's sphere)


def fix(metres, **extra):
    """A position `metres` north of the gate."""
    return dict({'latitude': -33.0 + metres * M, 'longitude': 151.0}, **extra)


@pytest.fixture
def track(owl_home, monkeypatch):
    """A RunTrack whose clock moves 1 s per position."""
    clock = [0.0]
    real = detection_log.time.monotonic
    monkeypatch.setattr(detection_log.time, 'monotonic', lambda: real() + clock[0])
    run = RunTrack(lambda: 'OWL 1')

    def drive(*positions, detecting=True, seconds=1.0):
        for gps in positions:
            clock[0] += seconds
            run.update(detecting, gps)

    run.drive = drive
    yield run
    run.stop()


def runs(home):
    return sorted((home / 'maps' / 'runs').glob('*')) if (home / 'maps').exists() else []


def lines(folder):
    return [json.loads(row) for row in (folder / 'track.jsonl').read_text().splitlines()]


def metres(folder):
    return [round((row['lat'] + 33.0) / M) for row in lines(folder)]


def test_a_run_is_every_position_from_where_detection_came_on(track, owl_home):
    track.drive(*[fix(m) for m in range(0, 41, 4)])
    track.drive(None, detecting=False)
    track.stop()
    folder, = runs(owl_home)
    assert metres(folder) == list(range(0, 41, 4))
    info = json.loads((folder / 'run.json').read_text())
    assert info['format'] == 1 and info['id'] == folder.name and info['owl'] == 'OWL 1'
    assert '_owl-1_' in folder.name


def test_detection_off_and_on_again_is_a_second_run(track, owl_home, monkeypatch):
    names = iter(['run_a', 'run_b'])
    monkeypatch.setattr(detection_log, 'session_folder_name', lambda *a: next(names))
    track.drive(fix(0), fix(20), fix(24))
    track.drive(fix(28), detecting=False)
    track.drive(fix(100), fix(120))
    track.stop()
    first, second = runs(owl_home)
    assert (metres(first), metres(second)) == ([0, 20, 24], [100, 120])


@pytest.mark.parametrize('positions, detecting', [
    ([fix(0), fix(3), fix(4.5), fix(-4), fix(1)] * 5, True),     # parked, the fix wandering
    ([fix(m) for m in range(0, 100, 5)], False),      # driving, detection off
    ([None] * 10, True),                              # no GPS
    ([{'latitude': None, 'longitude': None}] * 3, True),
])
def test_no_run_unless_the_rig_moves_with_detection_on(track, owl_home, positions, detecting):
    track.drive(*positions, detecting=detecting)
    track.stop()
    assert not track.recording and runs(owl_home) == []


@pytest.mark.parametrize('furthest, kept', [(1.9, False), (4.9, False), (5.1, True)])
def test_recording_starts_after_2_m_and_is_kept_from_5_m(track, owl_home, furthest, kept):
    track.drive(fix(0), fix(1.9))
    assert not track.recording
    track.drive(fix(min(furthest, 2.1)))
    assert track.recording is (furthest > 2)
    track.drive(fix(furthest), fix(2.5) if furthest > 2 else fix(0))      # and back again
    track.stop()
    assert len(runs(owl_home)) == kept


def test_a_gps_dropout_leaves_a_gap_not_a_new_run(track, owl_home):
    track.drive(fix(0), fix(20), None, None, fix(60))
    track.stop()
    folder, = runs(owl_home)
    assert metres(folder) == [0, 20, 60]


def test_repeats_and_faster_positions_are_thinned_to_one_a_second(track, owl_home):
    track.drive(fix(0), fix(20))
    track.drive(*[fix(20 + i) for i in range(1, 11)], seconds=0.1)
    track.drive(fix(30.2), fix(30.2), fix(30.2))
    track.stop()
    folder, = runs(owl_home)
    kept = metres(folder)
    assert kept[:2] == [0, 20] and kept[-1] == 30 and len(kept) <= 4


def test_a_position_keeps_what_the_receiver_said_and_when_it_had_the_fix(track, owl_home):
    before = datetime.now().timestamp()
    track.drive(fix(0), fix(20, age_s=6.0, speed_kmh=7.2, heading=90.0, altitude=51.2,
                            accuracy=2.4, hdop=0.8, fix_quality=1, satellites=None))
    track.stop()
    folder, = runs(owl_home)
    first, second = lines(folder)
    assert set(first) == {'t', 'lat', 'lon'}, 'nothing invented for a bare position'
    assert {k: second[k] for k in ('speed', 'heading', 'alt', 'acc', 'hdop', 'fix')} == {
        'speed': 7.2, 'heading': 90.0, 'alt': 51.2, 'acc': 2.4, 'hdop': 0.8, 'fix': 1}
    had_it = datetime.fromisoformat(second['t'].replace('Z', '+00:00')).timestamp()
    assert had_it == pytest.approx(before - 6.0, abs=2.0)


def test_storage_that_cannot_be_written_never_reaches_the_caller(track, owl_home, caplog):
    (owl_home / 'maps').write_text('a file where the folder should be')
    track.drive(*[fix(m) for m in range(0, 3000, 2)])         # more than the queue holds
    track.stop()
    assert 'not being saved' in caplog.text
