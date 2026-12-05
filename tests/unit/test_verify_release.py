"""Signed release tags and no downgrades (3.30).

tools/verify_release.sh is what owl_update.sh asks, after the fetch and before
it changes anything: may this unit install this ref? These tests build a real
repository with real keys and real signed tags, and run the checker on it.

Run where git, ssh-keygen and bash are present (a Pi, CI, Git for Windows);
skipped elsewhere."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from utils import software_update

REPO = Path(__file__).resolve().parents[2]
CHECKER = REPO / 'tools' / 'verify_release.sh'

pytestmark = pytest.mark.unit

SIGNED = 'v3.31.0'             # signed with the release key
OTHER_KEY = 'v3.31.1'          # signed, but with somebody else's key
UNSIGNED = 'v3.31.2'           # an annotated tag with no signature
LIGHTWEIGHT = 'v3.31.3'        # a plain tag: nothing to sign
OLDER = 'v3.29.0'              # signed with the release key, older than installed
SAME = 'v3.30.0'
INSTALLED = '3.30.0'


def run(argv, cwd, env=None):
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


@pytest.fixture(scope='module')
def release(tmp_path_factory):
    """A repository with one commit and the tags above, and the two key pairs."""
    if not all(shutil.which(tool) for tool in ('git', 'ssh-keygen', 'bash')):
        pytest.skip('needs git, ssh-keygen and bash')
    root = tmp_path_factory.mktemp('release')
    repo = root / 'owl'
    repo.mkdir()
    keys = {}
    for name in ('release', 'other'):
        key = root / f'{name}_key'
        # the key type releases are signed with
        made = run(['ssh-keygen', '-q', '-t', 'rsa', '-b', '4096', '-N', '', '-C', name, '-f', str(key)], root)
        assert made.returncode == 0, made.stderr
        keys[name] = key

    def git(*args, key=None):
        base = ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false']
        if key:
            base += ['-c', 'gpg.format=ssh', '-c', f'user.signingkey={key.as_posix()}.pub']
        done = run(base + list(args), repo)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    git('init', '-q', '-b', 'main')
    (repo / 'version.py').write_text("VERSION = '3.31.0'\n")
    git('add', '.')
    git('commit', '-q', '-m', 'release')
    for tag in (SIGNED, OLDER, SAME):
        git('tag', '-s', tag, '-m', f'OWL {tag}', key=keys['release'])
    git('tag', '-s', OTHER_KEY, '-m', 'not ours', key=keys['other'])
    git('tag', '-a', UNSIGNED, '-m', 'nobody signed this')
    git('tag', LIGHTWEIGHT)

    class Release:
        pass
    r = Release()
    r.repo, r.git = repo, git
    r.signers = f'release@noktura.tech namespaces="git" {(root / "release_key.pub").read_text().strip()}\n'
    return r


class Unit:
    """The unit's /etc/owl-release, in a scratch directory."""

    def __init__(self, release, settings):
        self.release, self.settings = release, settings
        settings.mkdir()

    def has(self, *names):
        for name in names:
            text = self.release.signers if name == 'allowed_signers' else ''
            (self.settings / name).write_text(text, newline='\n')
        return self

    def check(self, ref, kind='tag', installed=INSTALLED, *extra):
        env = dict(os.environ, OWL_RELEASE_DIR=self.settings.as_posix())
        return run(['bash', str(CHECKER), '--ref', ref, '--type', kind,
                    '--installed', installed, *extra], self.release.repo, env)


@pytest.fixture
def unit(release, tmp_path):
    return Unit(release, tmp_path / 'owl-release')


@pytest.fixture
def factory(unit):
    return unit.has('allowed_signers', 'factory')


# ---- a factory unit: signed releases only ------------------------------------

def test_a_release_signed_with_the_release_key_installs(factory):
    result = factory.check(SIGNED)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'is signed by a key this unit trusts' in result.stdout


@pytest.mark.parametrize('ref, why', [
    (OTHER_KEY, 'signed with another key'),
    (UNSIGNED, 'a tag nobody signed'),
    (LIGHTWEIGHT, 'a plain tag'),
])
def test_anything_else_is_refused(factory, ref, why):
    """The acceptance lines: an unsigned tag and a tag signed with another
    key are refused."""
    result = factory.check(ref)
    assert result.returncode == 10, f'{why}: {result.stdout}{result.stderr}'
    assert 'Refused' in result.stdout


def test_an_old_signed_release_under_a_newer_name_is_refused(factory):
    """Whoever controls the download could offer a genuine old release under
    a newer tag name. The signature is good; the name inside it gives it away."""
    git = factory.release.git
    git('update-ref', 'refs/tags/v9.9.9', git('rev-parse', f'refs/tags/{OLDER}'))
    try:
        result = factory.check('v9.9.9')
    finally:
        git('update-ref', '-d', 'refs/tags/v9.9.9')
    assert result.returncode == 10, result.stdout + result.stderr
    assert f'the signed tag inside is {OLDER}, not v9.9.9' in result.stdout


def test_a_branch_is_not_a_release(factory):
    result = factory.check('main', 'branch')
    assert result.returncode == 10
    assert 'it is a branch, not a release tag' in result.stdout


def test_the_bench_flag_lifts_it_and_says_so(factory):
    """Bench work: a root-made /etc/owl-release/allow-unsigned."""
    factory.has('allow-unsigned')
    result = factory.check(UNSIGNED)
    assert result.returncode == 0
    assert 'WARNING' in result.stdout and 'Installing anyway' in result.stdout


def test_the_check_changes_nothing(factory, release):
    """Refused means refused with the repository exactly as it was."""
    before = (release.git('rev-parse', 'HEAD'), release.git('tag', '-l'),
              release.git('status', '--porcelain'))
    factory.check(OTHER_KEY)
    factory.check(SIGNED)
    assert (release.git('rev-parse', 'HEAD'), release.git('tag', '-l'),
            release.git('status', '--porcelain')) == before


# ---- a factory unit: no older release -----------------------------------------

def test_an_older_release_is_refused_even_though_it_is_signed(factory):
    result = factory.check(OLDER)
    assert result.returncode == 11
    assert 'older than the installed 3.30.0' in result.stdout


def test_support_can_install_it_over_ssh_with_the_explicit_option(factory):
    result = factory.check(OLDER, 'tag', INSTALLED, '--allow-downgrade')
    assert result.returncode == 0, result.stdout
    assert 'is signed by a key this unit trusts' in result.stdout, 'still has to be signed'


def test_the_same_release_again_is_not_a_downgrade(factory):
    assert factory.check(SAME).returncode == 0


@pytest.mark.parametrize('installed', ['unknown', '', '3.30'])
def test_a_unit_that_cannot_tell_its_version_is_not_locked_out_of_updates(factory, installed):
    assert factory.check(SIGNED, 'tag', installed).returncode == 0


@pytest.mark.parametrize('installed, ref_is_older', [('3.30.0', True), ('3.9.0', False), ('3.29.0', False),
                                                     ('3.29.1', True), ('4.0.0', True)])
def test_versions_are_compared_as_numbers_not_as_text(factory, installed, ref_is_older):
    """3.29.0 is newer than 3.9.0."""
    assert (factory.check(OLDER, 'tag', installed).returncode == 11) is ref_is_older


def test_a_factory_unit_with_no_key_still_refuses_an_older_release(unit):
    unit.has('factory')
    assert unit.check(OLDER).returncode == 11


# ---- a self-built unit: checks and only warns ---------------------------------

@pytest.mark.parametrize('ref, kind', [(UNSIGNED, 'tag'), (OTHER_KEY, 'tag'), ('main', 'branch')])
def test_a_self_built_unit_installs_it_with_a_warning(unit, ref, kind):
    """Nothing a builder has today stops working."""
    unit.has('allowed_signers')
    result = unit.check(ref, kind)
    assert result.returncode == 0
    assert 'WARNING' in result.stdout and 'this unit only warns' in result.stdout


def test_a_self_built_unit_is_told_when_a_release_is_good(unit):
    unit.has('allowed_signers')
    result = unit.check(SIGNED)
    assert result.returncode == 0 and 'WARNING' not in result.stdout


def test_a_builder_can_ask_for_the_same_insistence(unit):
    unit.has('allowed_signers', 'enforce-signed')
    assert unit.check(UNSIGNED).returncode == 10
    assert unit.check(SIGNED).returncode == 0


def test_a_self_built_unit_may_install_an_older_release(unit):
    unit.has('allowed_signers')
    assert unit.check(OLDER).returncode == 0


def test_a_unit_with_no_key_checks_nothing_and_says_so(unit):
    """Every unit that reached 3.30 by an update, until the root script runs."""
    result = unit.check(UNSIGNED)
    assert result.returncode == 0
    assert 'no release key on this unit' in result.stdout


def test_bad_arguments_are_not_a_yes(unit):
    env = dict(os.environ, OWL_RELEASE_DIR=str(unit.settings))
    assert run(['bash', str(CHECKER)], unit.release.repo, env).returncode == 2
    assert run(['bash', str(CHECKER), '--ref', SIGNED, '--type', 'commit'],
               unit.release.repo, env).returncode == 2


# ---- owl_update.sh asks, before it changes anything ----------------------------

def updater():
    return (REPO / 'owl_update.sh').read_text(encoding='utf-8').replace('\r\n', '\n')


def test_the_updater_checks_before_it_makes_a_rollback_point():
    """Acceptance: refused, no rollback tag created, repo and services untouched."""
    main = updater().split('\nmain() {')[1]
    check = main.index('verify_release "$ref_type" "$old_version"')
    assert main.index('git fetch --prune --tags origin') < check
    assert check < main.index('git tag -f "owl-pre-update-$TS"')
    assert check < main.index('git stash push')
    assert check < main.index('CHANGES_MADE=1')
    assert main.index('write_status verifying') < check


def test_a_refusal_ends_the_run_with_the_reason_for_the_app():
    body = updater().split('\nverify_release() {')[1].split('\n}')[0]
    assert '10) fail_terminal "Release not signed by Noktura" release_not_signed ;;' in body
    assert '11) fail_terminal "Release older than installed ($installed)" release_older ;;' in body
    assert '*)  fail_terminal "Release check failed" release_check_failed ;;' in body, \
        'a checker that breaks is a no, not a yes'
    whole = updater()
    assert 'write_status error "$msg" false "$code"' in whole
    assert '"code": code,' in whole, 'the code is in the status the app and Noktura read'


def test_a_downgrade_cannot_be_asked_for_by_the_app_or_a_command():
    """--allow-downgrade is refused in an unattended run, and nothing that
    builds the unattended argv can add it."""
    assert 'if [[ "$ALLOW_DOWNGRADE" == "1" && "$UNATTENDED" == "1" ]]; then' in updater()
    for options in ({}, {'with_ai': True}, {'with_hailo': True}):
        argv = software_update.update_argv('v3.29.0', 'abc123', **options)
        assert '--unattended' in argv and '--allow-downgrade' not in argv


def test_a_rollback_is_not_a_downgrade():
    """The automatic rollback after a failed update must keep working: it
    never goes near the release check."""
    text = updater()
    rollback = text.split('\nrollback() {')[1].split('\n}\n')[0]
    recover = text.split('\nrecover() {')[1].split('\n}\n')[0]
    assert 'verify_release' not in rollback and 'verify_release' not in recover


def test_the_status_has_a_verifying_phase_after_the_fetch():
    phases = software_update.PHASES
    assert phases.index('fetching') < phases.index('verifying') < phases.index('stashing')


def test_an_update_with_no_ref_named_installs_the_latest_release():
    """'latest' everywhere. A branch is one explicit ref away."""
    assert software_update.DEFAULT_REF == 'latest'
    mqtt = (REPO / 'utils' / 'mqtt_manager.py').read_text(encoding='utf-8')
    assert "command.get('ref') or software_update.DEFAULT_REF" in mqtt
    networked = (REPO / 'controller' / 'networked' / 'networked.py').read_text(encoding='utf-8')
    assert networked.count("data.get('ref') or software_update.DEFAULT_REF") == 3
    kiosk = (REPO / 'controller/networked/static/js/modules/_shell.js').read_text(encoding='utf-8')
    assert "|| 'main'" not in kiosk


def test_every_finished_run_is_one_line_in_the_security_log():
    text = updater()
    assert 'complete|rolled_back|error) security_event "$status" "$error" ;;' in text
    event = text.split('\nsecurity_event() {')[1].split('\n}')[0]
    assert '|| true' in event, 'the log can never fail an update'
