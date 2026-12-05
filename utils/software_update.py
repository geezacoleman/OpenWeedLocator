"""
Shared pieces of the software-update path.

owl_update.sh does the work (git fetch, checkout, pip, service restart,
rollback) and reports through a JSON status file. Two callers launch it:
the MQTT `update_software` command (fleet / cloud path, from owl.py) and the
standalone dashboard's /api/settings/update/start (phone app). Both must
build the SAME argv, because the sudoers rule installed by
controller/shared/setup.sh and owl_cloud_provision.sh matches it literally
up to the script's own arguments.

Plain module functions; no state. Injection points (runner/popen) default
to the subprocess module looked up at call time so tests can patch
subprocess.run / subprocess.Popen the way they already do.
"""

import getpass
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

# Ref allowlist shared with owl_update.sh preflight
UPDATE_REF_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$'
# 'interrupted': a run that stopped part-way (power cut, reboot, crash):
# its status is from another boot or too old to be live. Recovery
# (tools/update_guard.py -> owl_update.sh --recover) rolls it back.
TERMINAL_STATUSES = ('idle', 'complete', 'rolled_back', 'error', 'interrupted')
# In the order owl_update.sh writes them
PHASES = ('starting', 'preflight', 'fetching', 'verifying', 'stashing', 'checking_out',
          'restoring_config', 'installing_deps', 'import_check', 'restarting',
          'health_check')

# What an update installs when no ref is named: owl_update.sh resolves it to
# the newest vX.Y.Z tag. A branch stays one explicit `ref` away.
DEFAULT_REF = 'latest'

UNIT_NAME = 'owl-update'
RUNTIME_MAX_S = 1800
SYSTEMD_RUN = '/usr/bin/systemd-run'
# A non-terminal status older than this is a crashed run (the transient
# unit is capped at RUNTIME_MAX_S), not an update in progress
STALE_AFTER_S = 1800

STATUS_FILE_NAME = '.update_status.json'
SCRIPT_NAME = 'owl_update.sh'
# Written by owl_update.sh once it has a rollback point; removed when the run
# ends. Still there at the next start = the run was cut off.
JOURNAL_FILE_NAME = '.update_journal.json'
BOOT_ID_PATH = '/proc/sys/kernel/random/boot_id'
INTERRUPTED_ERROR = ('The update stopped part-way (the OWL restarted or lost power). '
                     'It is rolled back to the previous version.')


def repo_root():
    return Path(__file__).resolve().parents[1]


def status_path(root=None):
    return Path(root or repo_root()) / STATUS_FILE_NAME


def script_path(root=None):
    return Path(root or repo_root()) / SCRIPT_NAME


def journal_path(root=None):
    return Path(root or repo_root()) / JOURNAL_FILE_NAME


def current_boot_id(path=BOOT_ID_PATH):
    """This boot's id ('' off Linux). Every status write carries it, so a
    non-terminal status from an earlier boot is known to be dead."""
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


def valid_ref(ref):
    """Branch or tag name the updater accepts (no traversal, no options)."""
    ref = str(ref or '')
    return bool(re.match(UPDATE_REF_PATTERN, ref)) and '..' not in ref


def update_argv(ref, request_id, script=None, status_file=None, user=None,
                with_ai=False, with_hailo=False):
    """The exact argv the sudoers rule permits (literal up to the script).

    with_ai adds --with-ai (Install AI: requirements-gog.txt as well). It
    goes after the script, where the sudoers rule has its `*`. RuntimeMaxSec
    stays RUNTIME_MAX_S even for AI installs: it sits before the script, so
    the sudoers rule on every unit in the field matches it literally and a
    different value would be refused by sudo. owl_update.sh rolls back if
    systemd stops it at that limit.
    """
    user = user or getpass.getuser()
    argv = [
        'sudo', '-n', SYSTEMD_RUN,
        f'--unit={UNIT_NAME}', '--collect',
        f'--property=RuntimeMaxSec={RUNTIME_MAX_S}',
        f'--uid={user}', f'--gid={user}',
        '/bin/bash', str(script or script_path()),
        '--unattended', '--ref', str(ref),
        '--request-id', str(request_id),
        '--status-file', str(status_file or status_path()),
    ]
    if with_hailo:
        # Set up Hailo: AI plus the Hailo runtime, then a reboot
        argv.append('--with-hailo')
    elif with_ai:
        argv.append('--with-ai')
    return argv


def normalise_status(data):
    """The status-file fields the OWL publishes, with safe types."""
    data = data or {}
    return {
        'request_id': str(data.get('request_id', '')),
        'status': str(data.get('status', 'idle')),
        'ref': str(data.get('ref', '')),
        'from': str(data.get('from', '')),
        'to': str(data.get('to', '')),
        'error': str(data.get('error', '')),
        # For other software to go by (release_not_signed, release_older,
        # release_check_failed); empty when the error is free text
        'code': str(data.get('code', '') or ''),
        'rollback_failed': bool(data.get('rollback_failed', False)),
        'started_at': int(data.get('started_at', 0) or 0),
        'updated_at': int(data.get('updated_at', 0) or 0),
        'boot_id': str(data.get('boot_id', '') or ''),
    }


def idle_status():
    return normalise_status({})


def read_status(path, now=None, boot_id=None):
    """Parsed status file (see effective_status), or None when
    absent/unreadable. The script writes it via temp+rename so a partial
    read is not possible."""
    try:
        with open(path) as f:
            return effective_status(normalise_status(json.load(f)), now=now, boot_id=boot_id)
    except (OSError, ValueError):
        return None


def effective_status(status_dict, now=None, boot_id=None):
    """A non-terminal status that cannot be live any more becomes
    'interrupted' (terminal): written during an earlier boot, or not updated
    for STALE_AFTER_S. Without this a power cut mid-update left 'installing_deps'
    in the file and every later update was refused as already running."""
    if not status_dict or is_terminal(status_dict.get('status')):
        return status_dict
    now = now if now is not None else time.time()
    boot_id = current_boot_id() if boot_id is None else boot_id
    written_boot = status_dict.get('boot_id') or ''
    other_boot = bool(written_boot and boot_id and written_boot != boot_id)
    stale = (now - int(status_dict.get('updated_at', 0) or 0)) >= STALE_AFTER_S
    if not (other_boot or stale):
        return status_dict
    return dict(status_dict, status='interrupted',
                error=status_dict.get('error') or INTERRUPTED_ERROR)


def is_terminal(status):
    return str(status) in TERMINAL_STATUSES


def in_progress(status_dict, now=None):
    """True when the file says an update is running and it is recent enough
    to believe (a crashed run leaves a stale non-terminal status behind)."""
    if not status_dict or is_terminal(status_dict.get('status')):
        return False
    now = now if now is not None else time.time()
    return (now - int(status_dict.get('updated_at', 0) or 0)) < STALE_AFTER_S


def write_seed_status(path, request_id, ref, status='starting', error=''):
    """Write the 'starting' record before launching, atomically, so a poll
    that lands before the script's first write already sees this request.
    status='error' records a launch that failed, so the next attempt is not
    refused as already running."""
    path = Path(path)
    now = int(time.time())
    payload = {
        'request_id': str(request_id), 'status': status, 'ref': str(ref),
        'from': '', 'to': '', 'error': str(error), 'rollback_failed': False,
        'started_at': now, 'updated_at': now, 'pid': 0, 'log_file': '',
        'boot_id': current_boot_id(),
    }
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix='.update_status.',
                               suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(payload, f)
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return normalise_status(payload)


def sudo_permits(argv, runner=None):
    """`sudo -n -l <command>` exits 0 when the rule exists. argv is the full
    launch argv (leading 'sudo -n' is stripped). Never raises."""
    run = runner or subprocess.run
    command = list(argv)
    while command and command[0] in ('sudo', '-n'):
        command = command[1:]
    try:
        result = run(['sudo', '-n', '-l'] + command, capture_output=True,
                     text=True, timeout=5)
    except Exception:
        return False
    return getattr(result, 'returncode', 1) == 0


# Set up Hailo (owl_update.sh --with-hailo) runs this root-owned copy of
# tools/hailo_setup.sh. A software update runs as the OWL user and cannot put
# it there, so a unit that reached 3.29 by update needs the one-time step.
HAILO_HELPER = '/usr/local/lib/owl/hailo_setup.sh'
HAILO_HELPER_MISSING_ERROR = ('Set up Hailo needs a one-time step on this OWL first. '
                              'Over SSH, run: sudo bash ~/owl/tools/model_support_setup.sh')


def hailo_helper_ready(runner=None, helper=HAILO_HELPER):
    """The root helper is installed and sudo lets this user run it."""
    return os.access(helper, os.X_OK) and sudo_permits(['sudo', '-n', helper], runner)


# systemd-run returns as soon as the transient unit has started
LAUNCH_WAIT_S = 3.0


def launch(argv, popen=None):
    """Start the transient unit (it outlives the caller). systemd-run's own
    exit code is checked for LAUNCH_WAIT_S: a refusal (sudo, a unit of the
    same name still there) used to leave 'starting' behind with nothing
    running. Raises RuntimeError on a non-zero exit."""
    start = popen or subprocess.Popen
    proc = start(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        code = proc.wait(timeout=LAUNCH_WAIT_S)
    except subprocess.TimeoutExpired:
        return proc  # still starting the unit: not a refusal
    except Exception:
        return proc  # a stand-in without wait()
    if isinstance(code, int) and code != 0:
        raise RuntimeError(f'systemd-run exited with code {code}')
    return proc


# ---------------------------------------------------------------------------
# Debian security updates on a factory unit (3.30)
#
# /usr/local/sbin/owl-os-updates (root, installed by tools/ce_hardening_setup.sh
# --factory) downloads them while the unit is online and installs them at the
# next start, beside a normal start. It leaves the count in OS_UPDATES_STATE.
# "Not next time" in the app is a file in the OWL folder that the helper reads
# and removes. It works once: the start after a postponed one installs.
# A self-built OWL has none of this and os_updates_status() says so.
# ---------------------------------------------------------------------------
OS_UPDATES_STATE = '/var/lib/owl/os-updates.json'
OS_UPDATES_SKIP_NAME = '.os_update_skip'


class CannotPostpone(Exception):
    """Nothing is waiting, or the one postponement has been used."""


def os_updates_skip_path(root=None):
    return Path(root or repo_root()) / OS_UPDATES_SKIP_NAME


def os_updates_status(state_path=None, skip_path=None):
    """{'available', 'pending', 'can_postpone', 'skip_next'}. Never raises: a
    missing or broken state file is a unit with nothing to say."""
    try:
        with open(state_path or OS_UPDATES_STATE, encoding='utf-8') as f:
            state = json.load(f)
        pending = max(0, int(state.get('pending', 0)))
        can_postpone = bool(state.get('can_postpone', True))
    except (OSError, ValueError, TypeError, AttributeError):
        return {'available': False, 'pending': 0, 'can_postpone': False, 'skip_next': False}
    skip_next = os.path.exists(skip_path or os_updates_skip_path())
    return {'available': True, 'pending': pending,
            'can_postpone': pending > 0 and can_postpone and not skip_next,
            'skip_next': skip_next}


def postpone_os_updates(state_path=None, skip_path=None):
    """Skip the install at the next start, once. Raises CannotPostpone when
    nothing is waiting or it was postponed already."""
    skip_path = skip_path or os_updates_skip_path()
    current = os_updates_status(state_path, skip_path)
    if current['skip_next']:
        return current
    if not current['can_postpone']:
        raise CannotPostpone()
    with open(skip_path, 'w', encoding='utf-8') as f:
        f.write('skip the next start-up install once\n')
    return os_updates_status(state_path, skip_path)


# ---------------------------------------------------------------------------
# What an update would install (3.30): the target's version and its release
# notes, read from the fetched ref before the owner confirms. Nothing is
# checked out. RELEASE_NOTES.md is the public, farmer-facing file: one short
# entry per release, each with a "Security and privacy" part the app shows
# first.
# ---------------------------------------------------------------------------
RELEASE_NOTES_NAME = 'RELEASE_NOTES.md'
SECURITY_HEADING = 'security and privacy'
RELEASE_TAG_RE = re.compile(r'^v\d+\.\d+\.\d+$')
GIT_TIMEOUT_S = 20
FETCH_TIMEOUT_S = 45


def _git(root, args, runner=None, timeout=GIT_TIMEOUT_S):
    """stdout of a git command in the repository, or None when it failed."""
    runner = runner or subprocess.run
    try:
        result = runner(['git', '-C', str(root or repo_root())] + list(args),
                        capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def version_in(text):
    """'3.31.0' from the text of a version.py, or None."""
    parts = [re.search(rf'^\s*{name}: int = (\d+)', text or '', re.MULTILINE)
             for name in ('major', 'minor', 'patch')]
    return '.'.join(part.group(1) for part in parts) if all(parts) else None


def release_notes(text, version):
    """The entry for one version from RELEASE_NOTES.md, split so the app can
    show the security part first: {'notes': ..., 'security': ...}. Empty
    strings when the file has no entry for it."""
    entry, inside = [], False
    for line in (text or '').replace('\r\n', '\n').split('\n'):
        if line.startswith('## '):
            if inside:
                break
            inside = line[3:].strip().lstrip('v') == version
            continue
        if inside:
            entry.append(line)
    notes, security, in_security = [], [], False
    for line in entry:
        if line.startswith('### '):
            in_security = line[4:].strip().lower() == SECURITY_HEADING
            if in_security:
                continue
        (security if in_security else notes).append(line)
    return {'notes': '\n'.join(notes).strip(), 'security': '\n'.join(security).strip()}


def update_target(ref=DEFAULT_REF, root=None, runner=None, fetch=True):
    """What `ref` would install: {'ref', 'version', 'notes', 'security'}, or
    None when the ref cannot be found. 'latest' resolves as in owl_update.sh:
    the newest vX.Y.Z tag. fetch=True asks origin first (needs internet; a
    failed fetch falls back to what the unit already has)."""
    if not valid_ref(ref):
        return None
    if fetch:
        _git(root, ['fetch', '--quiet', '--prune', '--tags', 'origin'], runner, FETCH_TIMEOUT_S)
    if ref == DEFAULT_REF:
        tags = (_git(root, ['tag', '-l', 'v[0-9]*', '--sort=-v:refname'], runner) or '').split()
        ref = next((tag for tag in tags if RELEASE_TAG_RE.match(tag)), None)
        if not ref:
            return None
    for revision in (f'refs/tags/{ref}', f'refs/remotes/origin/{ref}'):
        version_text = _git(root, ['show', f'{revision}:version.py'], runner)
        if version_text is not None:
            break
    else:
        return None
    version = version_in(version_text)
    notes = release_notes(_git(root, ['show', f'{revision}:{RELEASE_NOTES_NAME}'], runner), version)
    return {'ref': ref, 'version': version, 'notes': notes['notes'], 'security': notes['security']}
