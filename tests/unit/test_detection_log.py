"""utils/detection_log.py: what is kept while detection is on."""

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

import utils.detection_log as detection_log
from utils.detection_log import DetectionLog, Frame

M = 1 / 111_195          # degrees of latitude per metre (the haversine's sphere)
VIEW = (0, 400, 200, 400)        # a picture 1 m wide and 0.5 m long
KMH = 3.6                        # 1 m/s


def fix(metres, **extra):
    """A position `metres` north of the gate."""
    return dict({'latitude': -33.0 + metres * M, 'longitude': 151.0}, **extra)


def weed(x=180, y=80, size=40, name='ryegrass', conf=0.8):
    return name, conf, [x, y, size, size]


def tracked(track_id, x=180, y=80, size=40, name='ryegrass', conf=0.8, wanted=True):
    return track_id, name, wanted, conf, [x, y, size, size]


@pytest.fixture
def log(owl_home, monkeypatch):
    """A DetectionLog on a clock the test moves."""
    clock = [1000.0]
    monkeypatch.setattr(detection_log.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(detection_log.Stretch, 'POLL_S', 0.005)
    log = DetectionLog(lambda: 'OWL 1')
    log.clock = clock

    def drive(*positions, detecting=True, seconds=1.0):
        for gps in positions:
            clock[0] += seconds
            log.update(detecting, gps)

    def travel(start, metres, speed=1.0, loose=(), tracks=None, fps=10, gps=True, fixes_every=1.0,
               **extra):
        """Drive at speed m/s with a fix every second and fps pictures."""
        steps = round(metres / speed * fps)
        next_fix = 0.0
        for i in range(steps + 1):
            along = start + i * speed / fps
            if i / fps >= next_fix - 1e-6:
                next_fix += fixes_every
                log.update(True, fix(along, speed_kmh=speed * KMH, **extra) if gps else None)
            log.frame(Frame(clock[0], VIEW, tracks(i) if tracks else (), loose))
            clock[0] += 1 / fps

    log.drive, log.travel = drive, travel
    yield log
    log.stop()


def runs(home):
    return sorted((home / 'maps' / 'runs').glob('*')) if (home / 'maps').exists() else []


def lines(folder, name='track'):
    return [json.loads(row) for row in (folder / f'{name}.jsonl').read_text().splitlines()]


def metres(rows):
    return [round((row['lat'] + 33.0) / M) for row in rows]


def info(folder):
    return json.loads((folder / 'run.json').read_text())


def the_run(log, home):
    log.stop()
    folder, = runs(home)
    return folder


# ---------------------------------------------------------------------------
# The run and its track
# ---------------------------------------------------------------------------

def test_a_run_is_every_position_from_where_detection_came_on(log, owl_home):
    log.drive(*[fix(m) for m in range(0, 41, 4)])
    log.drive(None, detecting=False)
    folder = the_run(log, owl_home)
    assert metres(lines(folder)) == list(range(0, 41, 4))
    kept = info(folder)
    assert kept['format'] == 1 and kept['id'] == folder.name and kept['owl'] == 'OWL 1'
    assert '_owl-1_' in folder.name and kept['ended'] > kept['started']


def test_detection_off_and_on_again_is_a_second_run(log, owl_home, monkeypatch):
    names = iter(['run_a', 'run_b'])
    monkeypatch.setattr(detection_log, 'session_folder_name', lambda *a: next(names))
    log.drive(fix(0), fix(20), fix(24))
    log.drive(fix(28), detecting=False)
    log.drive(fix(100), fix(120))
    log.stop()
    first, second = runs(owl_home)
    assert (metres(lines(first)), metres(lines(second))) == ([0, 20, 24], [100, 120])


@pytest.mark.parametrize('positions, detecting', [
    ([fix(0), fix(3), fix(4.5), fix(-4), fix(1)] * 5, True),     # parked, the fix wandering
    ([fix(m) for m in range(0, 100, 5)], False),      # driving, detection off
    ([None] * 10, True),                              # no GPS
    ([{'latitude': None, 'longitude': None}] * 3, True),
])
def test_no_run_unless_the_rig_moves_with_detection_on(log, owl_home, positions, detecting):
    log.drive(*positions, detecting=detecting)
    log.stop()
    assert not log.recording and runs(owl_home) == []


@pytest.mark.parametrize('furthest, kept', [(1.9, False), (4.9, False), (5.1, True)])
def test_recording_starts_after_2_m_and_is_kept_from_5_m(log, owl_home, furthest, kept):
    log.drive(fix(0), fix(1.9))
    assert not log.recording
    log.drive(fix(min(furthest, 2.1)))
    assert log.recording is (furthest > 2)
    log.drive(fix(furthest), fix(2.5) if furthest > 2 else fix(0))      # and back again
    log.stop()
    assert len(runs(owl_home)) == kept


def test_a_gps_dropout_leaves_a_gap_not_a_new_run(log, owl_home):
    log.drive(fix(0), fix(20), None, None, fix(60))
    assert metres(lines(the_run(log, owl_home))) == [0, 20, 60]


def test_repeats_and_faster_positions_are_thinned_to_one_a_second(log, owl_home):
    log.drive(fix(0), fix(20))
    log.drive(*[fix(20 + i) for i in range(1, 11)], seconds=0.1)
    log.drive(fix(30.2), fix(30.2), fix(30.2))
    kept = metres(lines(the_run(log, owl_home)))
    assert kept[:2] == [0, 20] and kept[-1] == 30 and len(kept) <= 4


def test_a_position_keeps_what_the_receiver_said_and_when_it_had_the_fix(log, owl_home):
    before = datetime.now().timestamp()
    log.drive(fix(0), fix(20, age_s=6.0, speed_kmh=7.2, heading=90.0, altitude=51.2,
                          accuracy=2.4, hdop=0.8, fix_quality=1, satellites=None))
    first, second = lines(the_run(log, owl_home))
    assert set(first) == {'t', 'lat', 'lon'}, 'nothing invented for a bare position'
    assert {k: second[k] for k in ('speed', 'heading', 'alt', 'acc', 'hdop', 'fix')} == {
        'speed': 7.2, 'heading': 90.0, 'alt': 51.2, 'acc': 2.4, 'hdop': 0.8, 'fix': 1}
    had_it = datetime.fromisoformat(second['t'].replace('Z', '+00:00')).timestamp()
    assert had_it == pytest.approx(before - 6.0, abs=2.0)


def test_the_day_and_times_come_from_the_gps_when_it_has_the_date(log, owl_home):
    gps = {'utc_date': '140327', 'utc_time': '031500.00'}
    log.drive(fix(0, **gps), fix(20, age_s=0.5, **gps), fix(40))
    folder = the_run(log, owl_home)
    first, second, third = [datetime.fromisoformat(row['t'].replace('Z', '+00:00'))
                            for row in lines(folder)]
    satellite = datetime(2027, 3, 14, 3, 15, tzinfo=timezone.utc)
    assert abs(second - satellite) < timedelta(seconds=0.1)
    assert (third - first).total_seconds() == pytest.approx(2.0, abs=0.1)
    local = satellite.astimezone()
    assert info(folder)['day'] == local.strftime('%Y-%m-%d') and info(folder)['clock'] == 'gps'
    assert folder.name.startswith(local.strftime('%Y%m%d_'))


@pytest.mark.parametrize('gps', [{}, {'utc_time': '031500'},
                                 {'utc_date': '060180', 'utc_time': '000012'},
                                 {'utc_date': 'junk', 'utc_time': '1'}])
def test_the_owl_clock_is_used_when_the_gps_has_no_date(log, owl_home, gps):
    log.drive(fix(0, **gps), fix(20, **gps))
    kept = info(the_run(log, owl_home))
    assert kept['clock'] == 'owl'
    assert kept['day'] in {(datetime.now() - timedelta(minutes=m)).strftime('%Y-%m-%d') for m in (0, 5)}


# ---------------------------------------------------------------------------
# Each weed once, in the right place
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('speed, fps', [(1.0, 10), (4.0, 30), (2.0, 8)])
def test_a_weed_a_picture_is_two_a_metre_whatever_the_speed_and_frame_rate(log, owl_home, speed, fps):
    log.travel(0, 40, speed=speed, fps=fps, loose=[weed()])
    points = lines(the_run(log, owl_home), 'points')
    assert len(points) == pytest.approx(80, abs=3)
    along = [(p['lat'] + 33.0) / M for p in points]
    steps = [b - a for a, b in zip(along, along[1:])]
    assert along == sorted(along) and max(steps) == pytest.approx(0.5, abs=speed / fps + 0.01)


def test_a_parked_rig_adds_nothing(log, owl_home):
    log.travel(0, 10, loose=[weed()])
    before = log.status()['placed']
    for i in range(600):
        log.clock[0] += 0.1
        log.update(True, fix(10 + (i % 7) * 0.3, speed_kmh=0.0))
        log.frame(Frame(log.clock[0], VIEW, (), [weed()]))
    points = lines(the_run(log, owl_home), 'points')
    assert len(points) == pytest.approx(20, abs=2) and before <= len(points)


def test_a_tracked_weed_is_one_point_at_its_best_confidence(log, owl_home):
    def tracks(i):
        if 100 <= i < 105:          # in view for 0.5 m, surest at 10.2 m
            return [tracked(7, y=20 + (i - 100) * 30, conf=0.95 if i == 102 else 0.5,
                            name='ryegrass' if i > 100 else 'grass')]
        return ()
    log.travel(0, 20, tracks=tracks)
    point, = lines(the_run(log, owl_home), 'points')
    assert (point['lat'] + 33.0) / M == pytest.approx(10.2, abs=0.02)
    assert point['cls'] == 'ryegrass' and point['conf'] == 0.95


def test_a_weed_found_again_or_given_a_new_track_id_is_not_counted_twice(log, owl_home):
    log.travel(0, 10)

    def parked(seconds, track_id=None):
        for _ in range(int(seconds * 10)):
            log.clock[0] += 0.1
            log.update(True, fix(10, speed_kmh=0.0))
            log.frame(Frame(log.clock[0], VIEW, [tracked(track_id)] if track_id else ()))

    parked(3, 1)
    parked(3)            # not detected
    parked(3, 1)         # the same track again
    parked(0.5)
    parked(90, 2)        # the same weed, a new track
    parked(5)
    parked(3, 1)
    log.travel(10, 5)
    log.travel(15, 5, tracks=lambda i: [tracked(3)] if i == 20 else ())
    points = lines(the_run(log, owl_home), 'points')
    assert metres(points) == [10, 17]


def test_track_ids_from_another_detector_are_other_weeds(log, owl_home):
    log.travel(0, 10)
    for detector in (1, 2):
        for _ in range(3):
            log.clock[0] += 0.1
            log.frame(Frame(log.clock[0], VIEW, [tracked(1)], detector=detector))
    log.travel(11, 5)
    assert len(lines(the_run(log, owl_home), 'points')) == 2


def test_a_track_not_wanted_on_the_map_is_left_out(log, owl_home):
    log.travel(0, 10, tracks=lambda i: [tracked(1, wanted=False), tracked(2, x=300)] if 40 < i < 45 else ())
    point, = lines(the_run(log, owl_home), 'points')
    assert point['x'] == pytest.approx(0.3)


def test_a_point_says_where_in_the_whole_picture_it_was(log, owl_home):
    log.drive(fix(0, speed_kmh=KMH), fix(3, speed_kmh=KMH))
    # The left 100 of 600 pixels are cropped off
    for i in range(3):
        log.clock[0] += 0.5
        log.update(True, fix(3 + (i + 1) * 0.5, speed_kmh=KMH))
        log.frame(Frame(log.clock[0], (100, 400, 200, 600), (), [weed(x=360, size=60)]))
    log.travel(5, 3)
    point = lines(the_run(log, owl_home), 'points')[0]
    assert point['x'] == pytest.approx((100 + 390) / 600 - 0.5, abs=0.001)
    assert (point['w'], point['h']) == (0.1, 0.1)
    assert point['hd'] == pytest.approx(0.0, abs=0.2), 'driving north'


def test_a_late_fix_still_places_what_was_seen_before_it_arrived(log, owl_home):
    """Fixes reach the OWL 1.5 s old: the weed at 10 m is placed there."""
    for i in range(200):
        log.clock[0] += 0.1
        if i % 10 == 0 and i >= 15:
            log.update(True, fix((i - 15) * 0.1, speed_kmh=KMH, age_s=1.5))
        elif i == 0:
            log.update(True, None)
        log.frame(Frame(log.clock[0], VIEW, [tracked(1)] if i == 100 else ()))
    point, = lines(the_run(log, owl_home), 'points')
    assert (point['lat'] + 33.0) / M == pytest.approx(10.0, abs=0.05)


def test_weeds_in_a_gps_gap_are_counted_and_not_placed(log, owl_home):
    log.travel(0, 20, loose=[weed()])
    log.travel(20, 20, loose=[weed()], gps=False)
    log.travel(40, 20, loose=[weed()])
    folder = the_run(log, owl_home)
    points = metres(lines(folder, 'points'))
    assert not [m for m in points if 21 < m < 39], 'placed in the gap'
    kept = info(folder)
    assert kept['no_position']['ryegrass'] == pytest.approx(40, abs=4)
    assert kept['counts']['ryegrass'] == len(points) == pytest.approx(80, abs=4)
    counts = lines(folder, 'counts')
    assert sum(row['n']['ryegrass'] for row in counts if 'lat' not in row) == kept['no_position']['ryegrass']


@pytest.mark.parametrize('gap, placed', [(2.9, True), (4.0, False)])
def test_three_seconds_without_a_fix_is_the_limit(log, owl_home, gap, placed):
    log.travel(0, 10)
    log.clock[0] += gap / 2
    log.frame(Frame(log.clock[0], VIEW, [tracked(1)]))
    log.clock[0] += gap / 2 - 0.1
    log.travel(10 + gap, 10)
    assert bool(lines(the_run(log, owl_home), 'points')) is placed


def test_without_any_gps_tracked_weeds_are_still_counted(log, owl_home):
    log.travel(0, 10, gps=False, tracks=lambda i: [tracked(i // 20)] if i % 20 < 5 else ())
    log.clock[0] += 10
    log.travel(0, 1, gps=False)
    for _ in range(400):
        if log.status()['no_position'] == 5:
            break
        threading.Event().wait(0.01)
    status = log.status()
    assert (status['placed'], status['no_position'], status['position']) == (0, 5, False)
    log.stop()
    assert runs(owl_home) == []


def test_weeds_before_the_first_2_m_are_kept(log, owl_home):
    log.travel(0, 10, tracks=lambda i: [tracked(1)] if i < 3 else ())
    point, = lines(the_run(log, owl_home), 'points')
    assert metres([point]) == [0]


def test_counts_per_metre_add_up_to_the_points(log, owl_home):
    log.travel(0, 30, speed=2.0, fps=20, loose=[weed(), weed(x=20, name='rock')])
    folder = the_run(log, owl_home)
    points, counts = lines(folder, 'points'), lines(folder, 'counts')
    for name in ('ryegrass', 'rock'):
        assert sum(row['n'].get(name, 0) for row in counts) == sum(p['cls'] == name for p in points) > 50
    assert len(counts) == pytest.approx(30, abs=3)


def test_past_the_limit_common_classes_are_only_counted(log, owl_home, monkeypatch):
    monkeypatch.setattr(detection_log.Stretch, 'MAX_POINTS', 30)
    monkeypatch.setattr(detection_log.Stretch, 'ALWAYS_POINTS', 10)
    log.travel(0, 40, loose=[weed()], tracks=lambda i: [tracked(i // 100, name='rock')] if i % 100 < 5 else ())
    folder = the_run(log, owl_home)
    names = [p['cls'] for p in lines(folder, 'points')]
    assert names.count('rock') == 5 and names.count('ryegrass') < 31
    kept = info(folder)
    assert kept['points_capped'] is True and kept['counts']['ryegrass'] > 70
    assert sum(row['n'].get('ryegrass', 0) for row in lines(folder, 'counts')) == kept['counts']['ryegrass']


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

def test_an_output_is_logged_from_where_it_came_on_to_where_it_went_off(log, owl_home):
    def tracks(i):
        if i in (50, 60):
            log.output(2, i == 50)
        if i == 70:
            log.output(1, False)        # was not on
        if i == 95:
            log.output(0, True)         # still on when detection is switched off
        return ()
    log.travel(0, 10, tracks=tracks)
    first, last = lines(the_run(log, owl_home), 'outputs')
    assert (first['out'], first['s']) == (3, 1.0) and last['out'] == 1
    assert (first['lat'] + 33) / M == pytest.approx(5.0, abs=0.02)
    assert (first['lat2'] + 33) / M == pytest.approx(6.0, abs=0.02)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def wait_for_error(log):
    for _ in range(400):
        if (log.status().get('error') or ''):
            return log.status()['error']
        threading.Event().wait(0.01)
    raise AssertionError('no error shown')


def test_storage_that_cannot_be_written_is_reported_and_never_raised(log, owl_home, caplog):
    (owl_home / 'maps').write_text('a file where the folder should be')
    log.drive(*[fix(m) for m in range(0, 600, 2)])
    assert 'not being saved' in wait_for_error(log)
    log.stop()
    assert 'not being saved' in caplog.text


def test_a_nearly_full_disk_is_not_filled(log, owl_home, monkeypatch):
    free = [10 ** 12]
    monkeypatch.setattr(detection_log.shutil, 'disk_usage',
                        lambda path: type('Usage', (), {'free': free[0]}))
    log.travel(0, 10, loose=[weed()])
    for _ in range(400):
        if runs(owl_home) and (runs(owl_home)[0] / 'points.jsonl').exists() and lines(runs(owl_home)[0], 'points'):
            break
        threading.Event().wait(0.01)
    free[0] = 100 * 1024 ** 2
    log.travel(10, 20, loose=[weed()])
    wait_for_error(log)
    assert 'ended' not in info(the_run(log, owl_home)), 'what was written stays, not finished off'


def test_a_hung_disk_never_holds_up_detection(log, owl_home, monkeypatch):
    hung = threading.Event()
    monkeypatch.setattr(detection_log.os, 'fsync', lambda fd: hung.wait(20))
    try:
        log.drive(fix(0), fix(5), fix(10))
        begun = datetime.now()
        for _ in range(20_000):
            log.frame(Frame(log.clock[0], VIEW, (), [weed()] * 20))
            log.output(1, True)
        log.update(True, fix(20))
        assert (datetime.now() - begun).total_seconds() < 2.0
        assert log._stretch._queue.qsize() <= log._stretch._queue.maxsize
    finally:
        hung.set()


# ---------------------------------------------------------------------------
# All outputs on
# ---------------------------------------------------------------------------

def test_all_outputs_on_without_detection_is_a_run(log, owl_home):
    for out in range(2):
        log.output(out, True)                 # switched before the run begins
    for metre in range(0, 31):
        log.clock[0] += 1
        log.update(False, fix(metre, speed_kmh=KMH, source='dashboard'), all_on=True)
    folder = the_run(log, owl_home)
    assert {row['det'] for row in lines(folder)} == {0}
    outputs = lines(folder, 'outputs')
    assert {row['out'] for row in outputs} == {1, 2}
    first = [row for row in outputs if row['out'] == 1]
    assert sum(row['s'] for row in first) == pytest.approx(30, abs=1.5)
    assert info(folder)['gps'] == 'dashboard'


def test_an_output_that_stays_on_is_written_as_it_goes(log, owl_home, monkeypatch):
    log.output(0, True)
    for metre in range(0, 61):
        log.clock[0] += 1
        log.update(True, fix(metre, speed_kmh=KMH), all_on=True)
        threading.Event().wait(0.01)
    folder, = runs(owl_home)
    written = lines(folder, 'outputs')
    assert len(written) >= 3
    for before, after in zip(written, written[1:]):
        assert before['lat2'] == after['lat']         # no gap between them


def test_an_output_switched_off_before_the_run_is_not_on(log, owl_home):
    log.output(0, True)
    log.output(0, False)
    log.travel(0, 20)
    assert lines(the_run(log, owl_home), 'outputs') == []


def test_a_change_between_the_two_is_the_same_run(log, owl_home):
    for metre in range(0, 20):
        log.clock[0] += 1
        log.update(metre < 10, fix(metre, speed_kmh=KMH), all_on=metre >= 10)
    folder = the_run(log, owl_home)
    rows = lines(folder)
    assert [row.get('det', 1) for row in rows] == [int(m < 10) for m in metres(rows)]
    assert metres(rows)[-1] == 19


def test_counts_say_what_was_sampled_and_for_which_width(owl_home, log):
    log.travel(0, 20, loose=[weed()], tracks=lambda i: [tracked(1)] if i < 5 else (), view_m=2.0)
    folder = the_run(log, owl_home)
    counts = lines(folder, 'counts')
    total = sum(row['n']['ryegrass'] for row in counts)
    sampled = sum(row.get('s', {}).get('ryegrass', 0) for row in counts)
    assert total - sampled == 1
    assert sampled == pytest.approx(20, abs=1)        # pictures 1 m long, a 2 m wide view
    assert info(folder)['view_m'] == 2.0
