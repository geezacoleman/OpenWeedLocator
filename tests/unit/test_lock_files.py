"""Package lock files and their vulnerability check (3.30).

requirements.txt says what the OWL needs; requirements.lock and
requirements-gog.lock say which exact versions the reference unit has. The
installer and the updater give the lock to pip as constraints, and CI checks
every locked version against a public vulnerability database.

The lock is filled on the reference unit (tools/make_lock.sh), so these tests
hold whether it has versions in it yet or not."""

import importlib.util
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.unit

spec = importlib.util.spec_from_file_location('lock_audit', REPO / 'tools' / 'lock_audit.py')
lock_audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lock_audit)


def source(relative):
    return (REPO / relative).read_text(encoding='utf-8').replace('\r\n', '\n')


def put(path, text):
    path.write_text(text, encoding='utf-8', newline='\n')
    return path


# ---- the lock files themselves ----------------------------------------------

@pytest.mark.parametrize('name', lock_audit.LOCKS)
def test_a_lock_file_holds_exact_versions_and_nothing_else(name):
    """A package without an exact version would install whatever is newest
    and go unchecked by the audit."""
    pins = lock_audit.read_pins(REPO / name)
    names = [pin.split('==')[0].lower().replace('_', '-') for pin in pins]
    assert len(names) == len(set(names)), 'one version per package'


def test_the_two_locks_do_not_disagree():
    """Both go to pip together when AI is installed: two versions for one
    package would fail the install."""
    core = dict(pin.lower().split('==') for pin in lock_audit.read_pins(REPO / 'requirements.lock'))
    ai = dict(pin.lower().split('==') for pin in lock_audit.read_pins(REPO / 'requirements-gog.lock'))
    assert not {name for name in core if name in ai and core[name] != ai[name]}


@pytest.mark.parametrize('line', ['flask>=3.0', 'flask', '-r requirements.txt',
                                  'git+https://example.com/x.git', 'flask==3.0 ; python_version<"3.13"'])
def test_a_line_that_is_not_one_exact_version_is_refused(tmp_path, line):
    with pytest.raises(ValueError, match='not name==version'):
        lock_audit.read_pins(put(tmp_path / 'requirements.lock', f'# header\nnumpy==2.1.0\n{line}\n'))


def test_comments_and_blank_lines_are_not_versions(tmp_path):
    lock = put(tmp_path / 'requirements.lock', '# header\n\nFlask==3.1.0\ntorch==2.6.0+cpu\n')
    assert lock_audit.read_pins(lock) == ['Flask==3.1.0', 'torch==2.6.0+cpu']


def test_a_cpu_build_is_looked_up_under_its_plain_version():
    assert lock_audit.public_version('torch==2.6.0+cpu') == 'torch==2.6.0'
    assert lock_audit.public_version('Flask==3.1.0') == 'Flask==3.1.0'


# ---- the allow file ----------------------------------------------------------

def test_the_allow_file_in_the_repo_reads():
    for vulnerability, reason in lock_audit.read_allow(lock_audit.ALLOW).items():
        assert reason


def test_an_accepted_finding_needs_its_reason(tmp_path):
    """Spec A10: a finding is allowed only when it is listed with a reason."""
    with pytest.raises(ValueError, match='has no reason'):
        lock_audit.read_allow(put(tmp_path / 'allow.txt', 'GHSA-abcd-1234-efgh\n'))
    with pytest.raises(ValueError, match='has no reason'):
        lock_audit.read_allow(put(tmp_path / 'allow.txt', 'GHSA-abcd-1234-efgh    \n'))


def test_an_allow_line_must_start_with_a_vulnerability_id(tmp_path):
    with pytest.raises(ValueError, match='not a vulnerability id'):
        lock_audit.read_allow(put(tmp_path / 'allow.txt', 'numpy is fine, trust me\n'))


def test_an_allowed_finding_is_passed_to_the_audit(tmp_path):
    allowed = lock_audit.read_allow(put(tmp_path / 'allow.txt',
                                        '# why\nGHSA-abcd-1234-efgh  not reachable: the OWL never parses XML\n'))
    assert allowed == {'GHSA-abcd-1234-efgh': 'not reachable: the OWL never parses XML'}
    command = lock_audit.audit_command(tmp_path / 'requirements.txt', allowed)
    assert command[command.index('--ignore-vuln') + 1] == 'GHSA-abcd-1234-efgh'
    assert '--strict' in command, 'a package that cannot be checked fails the run'
    assert '--no-deps' in command and '--disable-pip' in command, 'the listed versions and nothing else'


# ---- the run -----------------------------------------------------------------

def run_main(tmp_path, monkeypatch, core='', ai='', allow='', audits=None):
    put(tmp_path / 'requirements.lock', core)
    put(tmp_path / 'requirements-gog.lock', ai)
    put(tmp_path / 'allow.txt', allow)
    monkeypatch.setattr(lock_audit, 'REPO', tmp_path)
    monkeypatch.setattr(lock_audit, 'ALLOW', tmp_path / 'allow.txt')
    seen = []

    def fake_audit(name, pins, allowed):
        seen.append((name, pins))
        return (audits or {}).get(name, True)
    monkeypatch.setattr(lock_audit, 'audit', fake_audit)
    return lock_audit.main(), seen


def test_an_empty_lock_passes_and_says_nothing_was_checked(tmp_path, monkeypatch, capsys):
    """Until the reference unit fills the lock the job has nothing to check.
    It must say so, not look like a clean bill of health."""
    code, seen = run_main(tmp_path, monkeypatch, core='# header only\n', ai='')
    assert code == 0 and seen == []
    out = capsys.readouterr().out
    assert 'requirements.lock: no versions in it yet, so nothing was checked' in out
    assert 'requirements-gog.lock: no versions in it yet' in out


def test_a_finding_in_either_lock_fails_the_run(tmp_path, monkeypatch, capsys):
    code, seen = run_main(tmp_path, monkeypatch, core='Flask==3.1.0\n', ai='torch==2.6.0+cpu\n',
                          audits={'requirements-gog.lock': False})
    assert code == 1
    assert [name for name, _ in seen] == ['requirements.lock', 'requirements-gog.lock'], 'both are checked'
    assert 'known vulnerabilities found' in capsys.readouterr().out


def test_a_clean_audit_passes(tmp_path, monkeypatch):
    code, seen = run_main(tmp_path, monkeypatch, core='Flask==3.1.0\n')
    assert code == 0 and seen == [('requirements.lock', ['Flask==3.1.0'])]


def test_a_broken_lock_or_allow_file_fails_the_run(tmp_path, monkeypatch):
    assert run_main(tmp_path, monkeypatch, core='flask\n')[0] == 1
    assert run_main(tmp_path, monkeypatch, core='Flask==3.1.0\n', allow='GHSA-abcd-1234-efgh\n')[0] == 1


# ---- installer, updater and CI use them --------------------------------------

def test_the_installer_installs_with_the_lock():
    text = source('owl_setup.sh')
    assert 'pip_install_locked() {' in text
    assert 'pip install -c "$lock" "$@"' in text
    assert 'pip_install_locked requirements.lock -r requirements.txt' in text
    assert 'pip_install_locked requirements-gog.lock -r requirements-gog.txt' in text
    bare = [line for line in text.splitlines()
            if re.search(r'^\s*pip install -r ', line)]
    assert not bare, 'every requirements install goes through the lock'


def test_the_updater_installs_with_the_lock_and_restores_with_it():
    text = source('owl_update.sh')
    assert 'pip_install_locked() {' in text
    assert text.count('pip_install_locked "$REPO_DIR/${REQUIREMENTS%.txt}.lock" -r "$REPO_DIR/$REQUIREMENTS"') == 2, \
        'the install and the rollback restore'
    assert 'pip_install_locked "$lock" -c "$constraints" -r "$REPO_DIR/requirements-gog.txt"' in text


@pytest.mark.parametrize('script', ['owl_setup.sh', 'owl_update.sh'])
def test_a_lock_is_never_the_reason_an_install_fails(script):
    """A locked version with no build for a unit's Python, or a lock from a
    ref the unit is rolling back from: the install is repeated without the
    lock and says the versions may differ. An empty lock is skipped."""
    body = source(script).split('pip_install_locked() {')[1].split('\n}')[0]
    assert "grep -Eq '^[A-Za-z0-9][A-Za-z0-9._-]*==' \"$lock\" 2>/dev/null" in body
    assert 'versions may differ from the release' in body
    last = [line.strip() for line in body.splitlines() if line.strip()][-1]
    assert last in ('pip install "$@"', 'pip_install "$@"')


def test_ci_runs_the_audit_as_a_blocking_job():
    workflow = source('.github/workflows/tests.yml')
    job = workflow.split('  lock-audit:')[1]
    assert 'run: python tools/lock_audit.py' in job
    code = '\n'.join(line for line in job.splitlines() if not line.strip().startswith('#'))
    assert 'continue-on-error' not in code
    assert '\n    if:' not in code, 'not skipped on any branch'


def test_the_lock_is_made_from_what_pip_installed_on_the_reference_unit():
    text = source('tools/make_lock.sh')
    assert 'freeze --local' in text, 'apt packages the virtualenv can see are not pip\'s to pin'
    for mode in ('--ai)', '--check)', '--clear)'):
        assert mode in text
