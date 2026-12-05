"""Check the lock files against a public vulnerability database (pip-audit).

CI runs this on every push (.github/workflows/tests.yml, job lock-audit) and
any finding fails the job. A finding that does not apply to the OWL, or that
has no fixed version yet, goes in tools/pip_audit_allow.txt with the reason:

    GHSA-xxxx-xxxx-xxxx  why this one is accepted

The lock files hold every package at one exact version, so pip-audit is told
to check exactly those lines: nothing is resolved, downloaded or installed.
A lock with no versions in it yet has nothing to check, and says so.

By hand, before a tag:
    pip install pip-audit
    python tools/lock_audit.py
"""

import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LOCKS = ('requirements.lock', 'requirements-gog.lock')
ALLOW = REPO / 'tools' / 'pip_audit_allow.txt'

PIN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9.!+_-]+$')
VULNERABILITY_ID = re.compile(r'^(CVE|GHSA|PYSEC|OSV)-[A-Za-z0-9-]+$')


def _lines(path):
    """(line number, text) for every line that is not blank or a comment."""
    for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        line = line.strip()
        if line and not line.startswith('#'):
            yield number, line


def read_pins(path):
    """The name==version lines of a lock file. Any other line is an error:
    a package without an exact version would go unchecked."""
    pins = []
    for number, line in _lines(path):
        if not PIN.match(line):
            raise ValueError(f'{path.name} line {number}: not name==version: {line}')
        pins.append(line)
    return pins


def read_allow(path):
    """{vulnerability id: reason}. An id without a reason is an error."""
    allowed = {}
    for number, line in _lines(path):
        vulnerability, _, reason = line.partition(' ')
        if not VULNERABILITY_ID.match(vulnerability):
            raise ValueError(f'{path.name} line {number}: not a vulnerability id: {vulnerability}')
        if not reason.strip():
            raise ValueError(f'{path.name} line {number}: {vulnerability} has no reason')
        allowed[vulnerability] = reason.strip()
    return allowed


def public_version(pin):
    """torch==2.14.1+cpu -> torch==2.14.1. The part after + names a build of
    the same source (here: without CUDA); the databases list the plain
    version, and would skip the package if asked about the other."""
    return pin.split('+', 1)[0]


def audit_command(requirements, allowed):
    """--no-deps --disable-pip: check the listed versions and nothing else.
    --strict: a package that cannot be checked fails the run."""
    command = [sys.executable, '-m', 'pip_audit', '--requirement', str(requirements),
               '--no-deps', '--disable-pip', '--strict', '--progress-spinner', 'off']
    for vulnerability in allowed:
        command += ['--ignore-vuln', vulnerability]
    return command


def audit(name, pins, allowed):
    """Run pip-audit over one lock file's versions. True when it is clean."""
    print(f'{name}: checking {len(pins)} locked versions', flush=True)
    with tempfile.TemporaryDirectory() as folder:
        requirements = Path(folder) / 'requirements.txt'
        requirements.write_text('\n'.join(public_version(pin) for pin in pins) + '\n', encoding='utf-8')
        return subprocess.run(audit_command(requirements, allowed)).returncode == 0


def main():
    try:
        allowed = read_allow(ALLOW)
        locks = {name: read_pins(REPO / name) for name in LOCKS}
    except (OSError, ValueError) as problem:
        print(f'ERROR: {problem}')
        return 1

    for vulnerability, reason in allowed.items():
        print(f'Allowed: {vulnerability} ({reason})', flush=True)

    clean = True
    for name, pins in locks.items():
        if not pins:
            print(f'{name}: no versions in it yet, so nothing was checked. '
                  'It is filled on the reference unit with tools/make_lock.sh', flush=True)
            continue
        if not audit(name, pins, allowed):
            clean = False
    if not clean:
        print(f'ERROR: known vulnerabilities found. Move to a fixed version, or list the id '
              f'with the reason in tools/{ALLOW.name}')
    return 0 if clean else 1


if __name__ == '__main__':
    sys.exit(main())
