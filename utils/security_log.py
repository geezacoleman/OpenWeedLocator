"""The security event log (3.30): who did what to this unit's security.

One append-only file of JSON lines under logs/security/, written by the
dashboard, owl.py, the first-boot setup service and the updater:

    {"seq": 41, "time": "2026-12-02T08:15:02+00:00", "clock_synced": true,
     "boot_id": "5e0c...", "uptime_s": 312.4, "event": "token_recovery",
     "outcome": "refused", "interface": "dashboard", "address": "10.42.0.23"}

    record('ssh_switch', 'ok', interface='dashboard', state='off')
    latest(200)                      # newest last

Rules it keeps:
  - Never fewer than the latest 1,000 entries: the file is started again at
    1,000 entries and the one before it is kept, so entry 1,001 does not push
    out entry 2.
  - A power cut loses at most the entry being written: every entry is one
    appended line, flushed to disk before record() returns. A torn last line
    is skipped by the reader.
  - No secrets: a detail whose name looks like a password, token or key is
    dropped, and values are short plain text.
  - It never raises. A unit must not stop working because its log could not
    be written.

Several processes write it (the setup service as root, the rest as the OWL
user), so each write takes a file lock and the files belong to the owner of
the OWL home. From a shell:

    python3 utils/security_log.py update_result failed interface=updater reason=not_signed
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

if __name__ == '__main__':          # run as a script: make `utils` importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils.paths import home_dir, owl_home

try:
    import fcntl
except ImportError:                 # Windows (tests, desktop development)
    fcntl = None

LOG_NAME = 'security.jsonl'
OLDER_NAME = 'security.1.jsonl'
ENTRIES_PER_FILE = 1000
LATEST_DEFAULT = 200
LATEST_MAX = 2 * ENTRIES_PER_FILE
MAX_VALUE_CHARS = 200
# The same refusal from the same place, again and again (an app polling with
# an old token), is written once a minute so it cannot push out what matters
REPEAT_QUIET_S = 60

CLOCK_SYNCED_FLAG = '/run/systemd/timesync/synchronized'
BOOT_ID_PATH = '/proc/sys/kernel/random/boot_id'
UPTIME_PATH = '/proc/uptime'

_SECRET_NAME = re.compile(r'pass|psk|token|secret|key|credential', re.IGNORECASE)
_NAME = re.compile(r'^[a-z][a-z0-9_]{0,39}$')
_recent = {}        # (event, outcome, detail) -> monotonic time last written


def log_dir():
    return home_dir('logs', 'security')


def _read_first(path, default=''):
    try:
        with open(path) as f:
            return f.read().split()[0]
    except (OSError, IndexError):
        return default


def _uptime_s():
    try:
        return round(float(_read_first(UPTIME_PATH)), 1)
    except ValueError:
        return round(time.monotonic(), 1)


def _clean(detail):
    """Plain, short, secret-free details."""
    out = {}
    for name, value in detail.items():
        if value is None or not _NAME.match(str(name)) or _SECRET_NAME.search(str(name)):
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            out[name] = value
        else:
            out[name] = ' '.join(str(value).split())[:MAX_VALUE_CHARS]
    return out


def _as_root():
    return hasattr(os, 'geteuid') and os.geteuid() == 0


def _hand_to_owner(target):
    """A file or folder made by root (the setup service) must stay writable
    by the OWL user's processes. target is an open file descriptor, or the
    path of a folder. A link is never followed: the folder belongs to the OWL
    user, and root must not be led into handing over a file somewhere else."""
    if not _as_root():
        return
    try:
        owner = os.stat(owl_home())
        if isinstance(target, int):
            os.fchown(target, owner.st_uid, owner.st_gid)
        else:
            os.chown(target, owner.st_uid, owner.st_gid, follow_symlinks=False)
    except OSError:
        pass


def _open_append(path):
    """Open for appending, never through a link in the last part of the path."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
    return os.fdopen(os.open(str(path), flags, 0o644), 'a', encoding='utf-8')


def _last_seq(path):
    """The sequence number of the last whole entry in a file (0 if none)."""
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            lines = f.read().splitlines()
    except OSError:
        return 0
    for line in reversed(lines):
        try:
            return int(json.loads(line)['seq'])
        except (ValueError, KeyError, TypeError):
            continue
    return 0


def _ends_with_newline(path):
    """True for an empty or missing file too: nothing to finish off."""
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                return True
            f.seek(-1, os.SEEK_END)
            return f.read(1) == b'\n'
    except OSError:
        return True


def _count(path):
    try:
        with open(path, 'rb') as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def record(event, outcome='ok', interface='system', **detail):
    """Append one entry. Returns it, or None when it was not written (a
    repeat inside the quiet time, or the log could not be written)."""
    try:
        return _record(str(event), str(outcome), str(interface), _clean(detail))
    except Exception:
        return None


def _record(event, outcome, interface, detail):
    if outcome != 'ok':
        key = (event, outcome, interface, tuple(sorted(detail.items())))
        now = time.monotonic()
        if now - _recent.get(key, -REPEAT_QUIET_S) < REPEAT_QUIET_S:
            return None
        if len(_recent) > 500:
            _recent.clear()
        _recent[key] = now

    directory = log_dir()
    if not directory.is_dir():
        directory.mkdir(parents=True, exist_ok=True)
        _hand_to_owner(directory.parent)
        _hand_to_owner(directory)
    # Root writes nothing through a folder that is really somewhere else
    if _as_root() and os.path.realpath(directory) != os.path.abspath(directory):
        return None
    path = directory / LOG_NAME
    lock_path = directory / '.lock'

    with _open_append(lock_path) as lock:
        _hand_to_owner(lock.fileno())
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)
        # Under the lock: number the entry, start the file again when full
        seq = _last_seq(path) or _last_seq(directory / OLDER_NAME)
        if _count(path) >= ENTRIES_PER_FILE:
            os.replace(path, directory / OLDER_NAME)
        entry = {'seq': seq + 1,
                 'time': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                 'clock_synced': os.path.exists(CLOCK_SYNCED_FLAG),
                 'boot_id': _read_first(BOOT_ID_PATH),
                 'uptime_s': _uptime_s(),
                 'event': event, 'outcome': outcome, 'interface': interface}
        entry.update({k: v for k, v in detail.items() if k not in entry})
        new_file = not path.exists()
        with _open_append(path) as f:
            if new_file:
                _hand_to_owner(f.fileno())
            # A last line cut off by a power loss must not swallow this entry
            f.write(('' if _ends_with_newline(path) else '\n')
                    + json.dumps(entry, separators=(',', ':')) + '\n')
            f.flush()
            os.fsync(f.fileno())
    return entry


def log_files():
    """The log's files, oldest first (for the support bundle)."""
    directory = log_dir()
    return [path for path in (directory / OLDER_NAME, directory / LOG_NAME) if path.is_file()]


def latest(limit=LATEST_DEFAULT):
    """The latest entries, oldest first. A line that is not a whole entry (a
    write cut short by a power loss) is skipped."""
    try:
        limit = max(1, min(int(limit), LATEST_MAX))
    except (TypeError, ValueError):
        limit = LATEST_DEFAULT
    entries = []
    for path in log_files():
        try:
            with open(path, encoding='utf-8', errors='replace') as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and 'seq' in entry:
                        entries.append(entry)
        except OSError:
            continue
    return entries[-limit:]


# ---------------------------------------------------------------------------
# Events of the dashboard's HTTP API, by route. One table instead of a log
# call in every route: the dashboards record the request once it has been
# answered (see http_event), and the outcome is read from the status code.
# ---------------------------------------------------------------------------
HTTP_EVENTS = (
    # method, path (a trailing / matches everything below it), event, detail
    ('POST', '/api/settings/token', 'token_recovery', {}),
    ('POST', '/api/settings/password/user', 'password_change', {'which': 'login'}),
    ('POST', '/api/settings/password/hotspot', 'password_change', {'which': 'hotspot'}),
    ('POST', '/api/settings/network/join', 'network_join', {}),
    ('POST', '/api/settings/network/confirm', 'network_confirm', {}),
    ('POST', '/api/settings/network/revert', 'network_revert', {}),
    ('POST', '/api/settings/cloud/provision', 'cloud_link', {'change': 'added'}),
    ('POST', '/api/settings/update/start', 'update_start', {}),
    ('POST', '/api/settings/ssh', 'ssh_switch', {}),
    ('POST', '/api/settings/erase', 'erase', {}),
    ('POST', '/api/settings/os-updates/postpone', 'os_update_postpone', {}),
    ('POST', '/api/network/reset-setup', 'setup_rearm', {}),
    ('POST', '/api/support/bundle', 'log_export', {}),
    ('GET', '/api/downloads/session/', 'recordings_download', {}),
    ('DELETE', '/api/downloads/session/', 'recordings_delete', {}),
    # The first-boot setup service (controller/setup/setup_app.py, port 8088)
    ('POST', '/setup/api/session', 'setup_session', {}),
    ('POST', '/setup/api/wifi/join', 'network_join', {}),
    ('POST', '/setup/api/controller/join', 'network_join', {'target': 'controller'}),
    ('POST', '/setup/api/hotspot/restore', 'network_revert', {}),
    ('POST', '/setup/api/finish', 'setup_finish', {}),
    ('POST', '/setup/api/cloud/provision', 'cloud_link', {'change': 'added'}),
)


# What a session holds, which the app reads every time its Data tab opens.
# Only the session download itself is an event, or the listings fill the log.
SESSION_LISTINGS = ('/files', '/locations', '/metadata')


def _outcome(status):
    if 200 <= status < 400:
        return 'ok'
    return {401: 'refused', 403: 'refused', 409: 'refused', 429: 'locked'}.get(status, 'failed')


def http_event(method, path, status, address=None, interface='dashboard', **detail):
    """Record the request if it is one of HTTP_EVENTS. An address goes in
    only when the request did not succeed, where it helps explain why."""
    for event_method, event_path, event, fixed in HTTP_EVENTS:
        if method != event_method:
            continue
        if path == event_path or (event_path.endswith('/') and path.startswith(event_path)):
            if event == 'recordings_download' and path.endswith(SESSION_LISTINGS):
                return None
            outcome = _outcome(status)
            extra = dict(fixed, **detail)
            if outcome != 'ok':
                extra.update(status=status, address=address)
            if event_path.endswith('/'):
                extra['item'] = path[len(event_path):]
            return record(event, outcome, interface, **extra)
    return None


if __name__ == '__main__':
    if len(sys.argv) < 3:
        print('usage: security_log.py EVENT OUTCOME [name=value ...]', file=sys.stderr)
        sys.exit(2)
    pairs = dict(arg.split('=', 1) for arg in sys.argv[3:] if '=' in arg)
    pairs = {name: value for name, value in pairs.items() if value}
    shell_interface = pairs.pop('interface', 'updater')
    sys.exit(0 if record(sys.argv[1], sys.argv[2], shell_interface, **pairs) else 1)
