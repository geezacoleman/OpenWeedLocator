"""utils/security_log.py (3.30): the security event log.

What the standard asks of it, and so what is tested: the latest 1,000 entries
are always there, a power cut costs at most the entry being written, nothing
secret goes in, and a unit never stops working because of its log."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from utils import security_log

REPO = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.unit


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setenv('OWL_HOME', str(tmp_path))
    security_log._recent.clear()
    return tmp_path / 'logs' / 'security'


def test_an_entry_says_when_what_and_how_it_went(log):
    entry = security_log.record('ssh_switch', 'ok', 'dashboard', state='off')
    assert entry['seq'] == 1
    assert entry['event'] == 'ssh_switch' and entry['outcome'] == 'ok'
    assert entry['interface'] == 'dashboard' and entry['state'] == 'off'
    for field in ('time', 'clock_synced', 'boot_id', 'uptime_s'):
        assert field in entry
    assert isinstance(entry['clock_synced'], bool)
    on_disk = json.loads((log / 'security.jsonl').read_text().splitlines()[0])
    assert on_disk == entry


def test_entry_1001_does_not_push_out_entry_2(log):
    """The acceptance line. The file is started again at 1,000 entries and the
    one before it is kept, so the latest 1,000 are always on the unit."""
    assert security_log.ENTRIES_PER_FILE == 1000
    first = security_log.record('update_start', 'ok', 'dashboard', n=1)
    # 997 more, written straight to the file: only the edge is under test
    with open(log / 'security.jsonl', 'a') as f:
        for seq in range(2, 999):
            f.write(json.dumps(dict(first, seq=seq, n=seq)) + chr(10))
    for n in (999, 1000, 1001):
        assert security_log.record('update_start', 'ok', 'dashboard', n=n)['seq'] == n
    entries = security_log.latest(5000)
    assert [e['seq'] for e in entries] == list(range(1, 1002))
    assert len((log / 'security.1.jsonl').read_text().splitlines()) == 1000
    assert len((log / 'security.jsonl').read_text().splitlines()) == 1


def test_the_latest_full_file_survives_any_number_of_entries(log, monkeypatch):
    """Two files, never more and never fewer entries than one full file."""
    monkeypatch.setattr(security_log, 'ENTRIES_PER_FILE', 20)
    for n in range(1, 96):
        security_log.record('update_start', 'ok', 'dashboard', n=n)
        kept = [e['seq'] for e in security_log.latest(5000)]
        assert kept[-1] == n
        assert len(kept) >= min(n, 20)
        assert kept == list(range(kept[0], n + 1)), 'no gap in what is kept'
    assert sorted(p.name for p in log.glob('*.jsonl')) == ['security.1.jsonl', 'security.jsonl']


def test_a_line_cut_off_by_a_power_loss_is_skipped_and_numbering_goes_on(log):
    security_log.record('token_recovery', 'ok', 'dashboard')
    security_log.record('ssh_switch', 'ok', 'dashboard', state='off')
    with open(log / 'security.jsonl', 'a') as f:
        f.write('{"seq": 3, "time": "2026-12-02T08:1')          # no newline: cut off mid-write
    assert [e['seq'] for e in security_log.latest()] == [1, 2]
    # The next entry must not be joined onto the torn line and lost with it
    entry = security_log.record('erase', 'ok', 'system')
    assert entry['seq'] == 3
    assert [e['event'] for e in security_log.latest()] == ['token_recovery', 'ssh_switch', 'erase']


@pytest.mark.parametrize('name', ['password', 'new_password', 'psk', 'device_token', 'api_key',
                                  'secret', 'credential', 'Token'])
def test_nothing_named_like_a_secret_is_written(log, name):
    security_log.record('password_change', 'ok', 'dashboard', **{name: 'hunter2-hunter2'})
    assert 'hunter2' not in (log / 'security.jsonl').read_text()


def test_values_are_short_plain_text(log):
    entry = security_log.record('network_join', 'failed', 'dashboard',
                                reason='line one\nline two\t' + 'x' * 500, tries=3, ok=False)
    assert '\n' not in entry['reason'] and len(entry['reason']) == 200
    assert entry['tries'] == 3 and entry['ok'] is False


def test_a_detail_cannot_overwrite_the_entry_itself(log):
    entry = security_log.record('erase', 'ok', 'system', seq=999, time='never')
    assert entry['seq'] == 1 and entry['time'] != 'never'


def test_the_same_refusal_again_and_again_is_written_once_a_minute(log, monkeypatch):
    """An app polling with an old token must not push out what matters."""
    now = [1000.0]
    monkeypatch.setattr(security_log.time, 'monotonic', lambda: now[0])
    refuse = lambda: security_log.record('device_token', 'refused', 'dashboard',
                                         reason='wrong', route='/api/settings/ssh')
    assert refuse() is not None
    assert refuse() is None
    assert security_log.record('device_token', 'refused', 'dashboard',
                               reason='wrong', route='/api/settings/erase') is not None, \
        'a different route is a different event'
    now[0] += 61
    assert refuse() is not None
    assert len(security_log.latest()) == 3


def test_successes_are_never_dropped_as_repeats(log):
    for _ in range(3):
        assert security_log.record('ssh_switch', 'ok', 'dashboard', state='on') is not None
    assert len(security_log.latest()) == 3


def test_a_log_that_cannot_be_written_stops_nothing(tmp_path, monkeypatch):
    blocker = tmp_path / 'home'
    blocker.write_text('a file where the OWL home should be')
    monkeypatch.setenv('OWL_HOME', str(blocker))
    security_log._recent.clear()
    assert security_log.record('erase', 'ok', 'system') is None
    assert security_log.latest() == []
    assert security_log.log_files() == []


def test_latest_returns_the_newest_and_copes_with_any_limit(log):
    for n in range(30):
        security_log.record('update_start', 'ok', 'dashboard', n=n)
    assert [e['n'] for e in security_log.latest(3)] == [27, 28, 29]
    assert len(security_log.latest('not a number')) == 30
    assert len(security_log.latest(-5)) == 1
    assert len(security_log.latest(None)) == 30


# ---- the dashboard's routes, one table ---------------------------------------

@pytest.mark.parametrize('method, path, status, event, outcome', [
    ('POST', '/api/settings/token', 200, 'token_recovery', 'ok'),
    ('POST', '/api/settings/token', 403, 'token_recovery', 'refused'),
    ('POST', '/api/settings/token', 429, 'token_recovery', 'locked'),
    ('POST', '/api/settings/password/user', 200, 'password_change', 'ok'),
    ('POST', '/api/settings/password/hotspot', 202, 'password_change', 'ok'),
    ('POST', '/api/settings/network/join', 202, 'network_join', 'ok'),
    ('POST', '/api/settings/network/revert', 200, 'network_revert', 'ok'),
    ('POST', '/api/settings/cloud/provision', 500, 'cloud_link', 'failed'),
    ('POST', '/api/settings/update/start', 409, 'update_start', 'refused'),
    ('POST', '/api/settings/erase', 202, 'erase', 'ok'),
    ('POST', '/api/network/reset-setup', 200, 'setup_rearm', 'ok'),
    ('POST', '/api/support/bundle', 200, 'log_export', 'ok'),
    ('GET', '/api/downloads/session/20261202/field_7', 200, 'recordings_download', 'ok'),
    ('DELETE', '/api/downloads/session/20261202/field_7', 200, 'recordings_delete', 'ok'),
])
def test_a_security_route_is_an_event(log, method, path, status, event, outcome):
    entry = security_log.http_event(method, path, status, address='10.42.0.23')
    assert entry['event'] == event and entry['outcome'] == outcome
    assert entry['interface'] == 'dashboard'


def test_an_address_is_kept_only_where_it_explains_a_failure(log):
    fine = security_log.http_event('POST', '/api/settings/token', 200, address='10.42.0.23')
    assert 'address' not in fine and 'status' not in fine
    refused = security_log.http_event('POST', '/api/settings/token', 403, address='10.42.0.23')
    assert refused['address'] == '10.42.0.23' and refused['status'] == 403


@pytest.mark.skipif(not hasattr(os, 'O_NOFOLLOW') or os.name == 'nt', reason='needs links that are not followed')
def test_the_log_is_never_written_through_a_link(log, tmp_path):
    """The setup service writes here as root, in a folder the OWL user owns.
    A link planted as the log or its lock must not lead it to another file."""
    target = tmp_path / 'elsewhere.txt'
    target.write_text('untouched\n')
    directory = security_log.log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / security_log.LOG_NAME).symlink_to(target)

    assert security_log.record('erase', 'ok') is None
    assert target.read_text() == 'untouched\n'


def test_a_recording_event_names_the_session(log):
    entry = security_log.http_event('DELETE', '/api/downloads/session/20261202/field_7', 200)
    assert entry['item'] == '20261202/field_7'


@pytest.mark.parametrize('method, path', [
    ('GET', '/api/system_stats'),
    ('GET', '/api/settings/token'),             # the event is the POST
    ('POST', '/api/detection/start'),
    ('GET', '/api/downloads/sessions'),         # listing is not a download
    # what one session holds: read every time the app's Data tab opens
    ('GET', '/api/downloads/session/20261202/field_7/files'),
    ('GET', '/api/downloads/session/20261202/field_7/locations'),
    ('GET', '/api/downloads/session/20261202/field_7/metadata'),
])
def test_everything_else_is_not_logged(log, method, path):
    assert security_log.http_event(method, path, 200) is None
    assert security_log.latest() == []


def test_the_updater_can_write_an_entry_from_a_shell(log, tmp_path):
    """owl_update.sh and the root helpers have no Python of their own: they
    run the file. System python, isolated mode, as the helpers do."""
    import os
    env = dict(os.environ, OWL_HOME=str(tmp_path))
    result = subprocess.run([sys.executable, '-I', str(REPO / 'utils' / 'security_log.py'),
                             'update_result', 'failed', 'reason=not_signed', 'ref=v3.31.0'],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    entry = security_log.latest()[-1]
    assert entry['event'] == 'update_result' and entry['outcome'] == 'failed'
    assert entry['interface'] == 'updater' and entry['reason'] == 'not_signed'


def test_the_shell_form_needs_an_event_and_an_outcome():
    result = subprocess.run([sys.executable, '-I', str(REPO / 'utils' / 'security_log.py'), 'erase'],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 2
