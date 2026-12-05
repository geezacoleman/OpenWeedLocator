"""tools/ce_audit.sh (3.30): prints what a unit exposes, for the bench record.

It is run on a shipped unit by whoever holds it, sometimes with sudo, so the
two things that matter are that it changes nothing and prints no secret. It
must also get to the end on a machine that has none of the tools."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / 'tools' / 'ce_audit.sh'

pytestmark = pytest.mark.unit


def code():
    """The script without its comments."""
    lines = SCRIPT.read_text(encoding='utf-8').splitlines()
    return '\n'.join(line for line in lines if not line.lstrip().startswith('#'))


@pytest.mark.parametrize('pattern', [
    r'(?m)(^|[;&|(])\s*sudo\b', r'\brm\b', r'\bmv\b', r'\bcp\b', r'\btee\b', r'\bchmod\b', r'\bchown\b', r'\bmkdir\b',
    r'\bsystemctl\s+(start|stop|restart|reload|enable|disable|mask|unmask)\b',
    r'\bufw\s+(allow|deny|delete|enable|disable|reset)\b',
    r'\bnmcli\b[^\n|]*\b(modify|add|delete|up|down)\b', r'\brfkill\s+(block|unblock)\b',
    r'\bapt(-get)?\b', r'\bpip\b', r'>\s*[^&/\s]', r'>\s*/(?!dev/null)',
])
def test_it_changes_nothing(pattern):
    assert not re.search(pattern, code()), f'{pattern} in a script that only reads'


@pytest.mark.parametrize('secret', ['CONTROLLER.ini', 'setup_psk', 'device.key', 'owl.key', 'shadow',
                                    'authorized_keys', 'psk', '--show-secrets', 'broker_password',
                                    'device_token'])
def test_it_reads_no_file_that_holds_a_secret(secret):
    assert secret not in code()


def test_the_rig_login_file_is_reported_by_name_only():
    lines = [line for line in code().splitlines() if 'owl_passwd' in line]
    assert lines and all(line.lstrip().startswith('present ') for line in lines)


def test_it_reaches_the_end_on_a_machine_without_the_tools():
    """A desk PC, or a unit where half of it is not installed."""
    bash = shutil.which('bash')
    if bash is None:
        pytest.skip('needs bash')
    done = subprocess.run([bash, str(SCRIPT)], capture_output=True, text=True, timeout=300,
                          encoding='utf-8', errors='replace')
    assert done.returncode == 0, done.stderr
    assert done.stdout.rstrip().endswith('Done. Nothing was changed.')
    for heading in ('Unit', 'Listening sockets', 'Firewall', 'Radios', 'Remote access', 'Services',
                    'Message broker', 'Operating system updates', 'Logs'):
        assert f'== {heading} ==' in done.stdout
    assert 'version.py: ' in done.stdout
