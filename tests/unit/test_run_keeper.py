"""utils/detection_log.py RunKeeper: runs a power cut left open, and runs
copied from an OWL to the controller."""

import json
import shutil
from types import SimpleNamespace

import pytest
from map_runs import write_run

import utils.detection_log as detection_log
from utils.detection_log import FILES, RunKeeper, close_cut_run, read_run
from utils.detection_map import MapStore


class Link:
    """The OWL's end, a controller's store and the way between them."""

    def __init__(self, tmp_path):
        self.log = SimpleNamespace(folder=tmp_path / 'owl' / 'runs', path=None, keeping=False)
        self.store = MapStore(tmp_path / 'controller' / 'maps')
        self.up = True
        self.answers = True
        self.lose = ()              # numbers of the messages lost on the way
        self.sent = []
        self.new_keeper()

    def new_keeper(self):
        self.keeper = RunKeeper(self.log, self.send)

    def send(self, payload):
        if not self.up:
            return False
        payload = json.loads(json.dumps(payload))
        self.sent.append(payload)
        if len(self.sent) not in self.lose:
            answer = self.store.receive(payload)
            if self.answers and answer:
                self.keeper.answer(answer)
        return True

    def go(self, steps=200):
        for _ in range(steps):
            if self.keeper.step() == self.keeper.IDLE_S:
                return
        raise AssertionError('never finished')

    def same(self, path):
        there = self.store.runs_folder / path.name
        return all((there / f'{n}.jsonl').read_bytes() == (path / f'{n}.jsonl').read_bytes() for n in FILES)


@pytest.fixture
def link(tmp_path, monkeypatch):
    monkeypatch.setattr(RunKeeper, 'ANSWER_S', 0.05)
    monkeypatch.setattr(RunKeeper, 'CHUNK', 700)
    return Link(tmp_path)


def test_runs_arrive_whole_and_once(link):
    paths = [write_run(link.log.folder, weeds=[(n, 0) for n in range(50)], number=n) for n in range(3)]
    link.go()
    for path in paths:
        assert link.same(path) and (path / 'sent').exists()
        assert read_run(link.store.runs_folder / path.name) == read_run(path)
    before = len(link.sent)
    link.go()
    link.new_keeper()
    link.go()
    assert len(link.sent) == before


def test_lost_messages_and_answers_are_made_up_for(link):
    path = write_run(link.log.folder, weeds=[(n, 0) for n in range(50)])
    link.lose = {1, 4, 5, 9}
    for _ in range(4):
        link.keeper.step()
    link.answers = False                    # it arrives, the answer does not
    link.keeper.step()
    link.answers = True
    link.go()
    assert link.same(path)


def test_a_restart_at_either_end_carries_on(link):
    path = write_run(link.log.folder, weeds=[(n, 0) for n in range(50)])
    for _ in range(5):
        link.keeper.step()
    link.new_keeper()
    link.store = MapStore(link.store.folder)
    link.go()
    assert link.same(path)
    sent = sum(len(m['data']) for m in link.sent if m['file'] != 'run')
    assert sent == sum((path / f'{n}.jsonl').stat().st_size for n in FILES)


def test_it_is_not_finished_on_the_controller_until_all_of_it_is_there(link):
    write_run(link.log.folder, weeds=[(n, 0) for n in range(50)])
    link.keeper.step()
    there, = link.store.runs_folder.iterdir()
    assert 'ended' not in read_run(there)
    link.go()
    assert read_run(there)['ended']


def test_the_run_going_on_now_comes_first(link):
    write_run(link.log.folder, number=1)
    now = link.log.path = write_run(link.log.folder, number=2, ended=False)
    link.log.keeping = True
    link.keeper.step()
    assert [m['run'] for m in link.sent][0] == now.name
    link.go()
    assert link.same(now) and not (now / 'sent').exists()
    with open(now / 'track.jsonl', 'ab') as f:
        f.write(b'{"t": "2026-12-22T01:02:00.000Z", "lat": -33.0, "lon": 151.0}\n{"half')
    link.go()
    there = (link.store.runs_folder / now.name / 'track.jsonl').read_bytes()
    assert there.endswith(b'151.0}\n')


def test_a_run_that_may_still_be_dropped_waits(link):
    link.log.path = write_run(link.log.folder, ended=False)
    link.log.keeping = False
    link.keeper.step()
    assert not link.sent


def test_a_controller_that_never_answers_is_asked_less_and_less(link):
    write_run(link.log.folder)
    link.answers = False
    waits = [link.keeper.step() for _ in range(8)]
    assert waits == sorted(waits) and waits[-1] == RunKeeper.LONGEST_WAIT_S
    assert all(len(json.dumps(m)) < 700 for m in link.sent)


def test_without_a_link_nothing_is_lost(link):
    path = write_run(link.log.folder)
    link.up = False
    assert link.keeper.step() > RunKeeper.IDLE_S
    link.up = True
    link.go()
    assert link.same(path)


def test_a_map_deleted_on_the_controller_is_not_sent_again(link):
    path = write_run(link.log.folder)
    link.go()
    (path / 'sent').unlink()
    found, = link.store.maps()
    link.store.delete(found['id'])
    link.new_keeper()
    link.go()
    assert (path / 'sent').exists() and link.store.maps() == []


def test_a_full_controller_is_tried_again_later(link, monkeypatch):
    path = write_run(link.log.folder)
    monkeypatch.setattr(MapStore, 'MIN_FREE_MB', 1e12)
    assert link.keeper.step() > RunKeeper.IDLE_S
    assert not (path / 'sent').exists()
    monkeypatch.setattr(MapStore, 'MIN_FREE_MB', 0)
    link.go()
    assert link.same(path)


def test_short_storage_removes_only_what_the_controller_has(link, monkeypatch):
    sent, waiting = write_run(link.log.folder, number=1), write_run(link.log.folder, number=2)
    (sent / 'sent').touch()
    monkeypatch.setattr(detection_log.shutil, 'disk_usage', lambda path: SimpleNamespace(free=900 * 1024 ** 2))
    link.keeper._make_room()
    assert not sent.exists() and waiting.exists()


def test_a_run_dropped_while_it_is_looked_at(link):
    path = write_run(link.log.folder)
    shutil.rmtree(path)
    assert link.keeper._next(path) is None and not path.exists()


# After a power cut

def test_a_run_cut_off_is_ended_from_what_was_saved(tmp_path):
    path = write_run(tmp_path, weeds=[(10, 0), (20, 0)], no_position=3, ended=False)
    with open(path / 'track.jsonl', 'ab') as f:
        f.write(b'{"t": "2026-12-22T01:0')
    close_cut_run(path, read_run(path))
    info = read_run(path)
    assert info['ended'] == '2026-12-22T01:00:50.000Z' and info['cut']
    assert info['counts'] == {'ryegrass': 2} and info['no_position'] == {'ryegrass': 3}
    assert (path / 'track.jsonl').read_bytes().endswith(b'}\n')


@pytest.mark.parametrize('metres', [0, 3])
def test_one_that_never_left_the_spot_is_removed(tmp_path, metres):
    path = write_run(tmp_path, metres=metres, speed=1.0, ended=False)
    close_cut_run(path, read_run(path))
    assert not path.exists()


def test_the_keeper_closes_them_at_start_but_not_the_one_going_on(tmp_path):
    cut, now = write_run(tmp_path, ended=False), write_run(tmp_path, number=5, ended=False)
    keeper = RunKeeper(SimpleNamespace(folder=tmp_path, path=now, keeping=True))
    keeper.start()
    keeper.join(timeout=5)
    assert read_run(cut)['ended'] and 'ended' not in read_run(now)
    assert not keeper.is_alive()
