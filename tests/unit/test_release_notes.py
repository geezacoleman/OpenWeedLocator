"""Release notes before an update (3.30).

RELEASE_NOTES.md is public and is shown in the phone app before the owner
installs a release, with the "Security and privacy" part first. So it has
rules, and this file holds it to them: one short entry per release, plain
wording, and nothing from the engineering record.

The reader (utils/software_update.py) takes the notes from the fetched ref
without checking anything out; it is tested against a real repository."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from utils import software_update

REPO = Path(__file__).resolve().parents[2]
NOTES = REPO / 'RELEASE_NOTES.md'

pytestmark = pytest.mark.unit

MAX_ENTRY_LINES = 16            # bullets and sentences, both parts together
MAX_LINE_CHARS = 200
# Words that belong in the private record, not in front of a farmer
PRIVATE_WORDS = ('claude', 'anthropic', 'dossier', 'handover', 'interview', 'project_notes',
                 'changelog', 'red-team', 'todo', 'fixme', 'en 18031', 'self-assessment',
                 'conformity', 'decided by', 'guy ')


def entries():
    """[(version, [lines])] in file order."""
    found, current = [], None
    for line in NOTES.read_text(encoding='utf-8').splitlines():
        if line.startswith('## '):
            current = (line[3:].strip(), [])
            found.append(current)
        elif current is not None:
            current[1].append(line)
    return found


def installed_version():
    return software_update.version_in((REPO / 'version.py').read_text(encoding='utf-8'))


# ---- the file ------------------------------------------------------------------

def test_the_file_is_tracked_and_the_changelog_is_not():
    """RELEASE_NOTES.md is public, CHANGELOG.md stays private."""
    if shutil.which('git') is None or not (REPO / '.git').exists():
        pytest.skip('needs the git checkout')
    ignored = subprocess.run(['git', '-C', str(REPO), 'check-ignore', '-q', 'RELEASE_NOTES.md'])
    assert ignored.returncode == 1, 'RELEASE_NOTES.md must not be git-ignored'
    private = subprocess.run(['git', '-C', str(REPO), 'check-ignore', '-q', 'CHANGELOG.md'])
    assert private.returncode == 0, 'CHANGELOG.md stays out of the public repository'


def test_there_is_an_entry_for_the_version_being_released():
    versions = [version for version, _ in entries()]
    assert installed_version() in versions, \
        f'add a "## {installed_version()}" entry to RELEASE_NOTES.md before tagging'


def test_entries_are_versions_newest_first_and_never_twice():
    versions = [version for version, _ in entries()]
    assert versions, 'no entries'
    for version in versions:
        assert re.fullmatch(r'\d+\.\d+\.\d+', version), f'"## {version}" is not a version'
    as_numbers = [tuple(int(part) for part in version.split('.')) for version in versions]
    assert as_numbers == sorted(as_numbers, reverse=True)
    assert len(set(versions)) == len(versions)


@pytest.mark.parametrize('version, lines', entries())
def test_every_entry_says_what_changed_for_security_and_privacy(version, lines):
    """Write "None" when nothing did: the heading is always there."""
    parts = software_update.release_notes(NOTES.read_text(encoding='utf-8'), version)
    assert parts['notes'], f'{version}: nothing before the security part'
    assert parts['security'], f'{version}: no "### Security and privacy" part (write None if nothing changed)'
    headings = [line for line in lines if line.startswith('#')]
    assert headings == ['### Security and privacy'], f'{version}: one sub-heading, that one'


@pytest.mark.parametrize('version, lines', entries())
def test_every_entry_is_short(version, lines):
    """It is read on a phone, standing next to a sprayer."""
    written = [line for line in lines if line.strip() and not line.startswith('#')]
    assert len(written) <= MAX_ENTRY_LINES, f'{version}: {len(written)} lines, at most {MAX_ENTRY_LINES}'
    for line in written:
        assert len(line) <= MAX_LINE_CHARS, f'{version}: line too long: {line[:60]}...'


def test_nothing_from_the_private_record_is_in_it():
    text = NOTES.read_text(encoding='utf-8')
    lowered = text.lower()
    for word in PRIVATE_WORDS:
        assert word not in lowered, f'"{word.strip()}" does not belong in the public release notes'
    assert not re.search(r'\b[A-Z]{1,3}\d{1,2}\b', text.replace('GHz', '')), \
        'no internal item numbers (A2, A15...)'
    assert not re.search(r'https?://', text), 'no links: the app shows plain text'


def test_it_reads_as_plain_text_in_the_app():
    text = NOTES.read_text(encoding='utf-8')
    assert text.isascii(), 'plain ASCII: no emojis, no middle dots, no fancy quotes'
    shouting = [word for word in re.findall(r'\b[A-Z]{5,}\b', text)]
    assert not shouting, f'no all-caps words: {shouting}'
    assert '**' not in text and '`' not in text, 'no markdown the app would show as symbols'


# ---- the reader ------------------------------------------------------------------

TWO_RELEASES = """# OWL release notes

Intro text that belongs to no release.

## 3.31.0

Faster start.

- One thing

### Security and privacy

- A fix

## 3.30.0

Older.

### Security and privacy

None
"""


def test_one_entry_is_split_into_notes_and_security():
    parts = software_update.release_notes(TWO_RELEASES, '3.31.0')
    assert parts == {'notes': 'Faster start.\n\n- One thing', 'security': '- A fix'}


def test_the_entry_ends_at_the_next_release():
    parts = software_update.release_notes(TWO_RELEASES, '3.30.0')
    assert parts == {'notes': 'Older.', 'security': 'None'}


@pytest.mark.parametrize('text, version', [(TWO_RELEASES, '3.29.0'), ('', '3.31.0'), (None, '3.31.0'),
                                           (TWO_RELEASES, None)])
def test_no_entry_is_empty_not_an_error(text, version):
    """A release from before 3.30 has no such file."""
    assert software_update.release_notes(text, version) == {'notes': '', 'security': ''}


def test_windows_line_endings_and_a_v_in_the_heading_are_read():
    text = TWO_RELEASES.replace('## 3.31.0', '## v3.31.0').replace('\n', '\r\n')
    assert software_update.release_notes(text, '3.31.0')['security'] == '- A fix'


def test_the_version_is_read_from_version_py_text():
    assert software_update.version_in('    major: int = 3\n    minor: int = 31\n    patch: int = 2\n') == '3.31.2'
    assert software_update.version_in('VERSION = "3.31.2"') is None
    assert software_update.version_in(None) is None
    assert re.fullmatch(r'\d+\.\d+\.\d+', installed_version())


# ---- from a fetched ref, nothing checked out ----------------------------------

VERSION_PY = '''from dataclasses import dataclass


@dataclass
class Version:
    major: int = {major}
    minor: int = {minor}
    patch: int = {patch}
'''


@pytest.fixture(scope='module')
def unit_repo(tmp_path_factory):
    """A unit on 3.30.0 whose origin has released 3.31.0 and 3.31.1, plus a
    branch that is ahead of both."""
    if shutil.which('git') is None:
        pytest.skip('needs git')
    root = tmp_path_factory.mktemp('notes')
    origin, unit = root / 'origin', root / 'unit'

    def git(where, *args):
        done = subprocess.run(['git', '-C', str(where), '-c', 'user.name=Test',
                               '-c', 'user.email=test@example.com', '-c', 'commit.gpgsign=false',
                               '-c', 'tag.gpgsign=false', *args], capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def release(patch_level, minor, notes, tag=True):
        (origin / 'version.py').write_text(VERSION_PY.format(major=3, minor=minor, patch=patch_level))
        if notes is None:
            (origin / 'RELEASE_NOTES.md').unlink(missing_ok=True)
        else:
            (origin / 'RELEASE_NOTES.md').write_text(notes, newline='\n')
        git(origin, 'add', '-A')
        git(origin, 'commit', '-q', '-m', f'3.{minor}.{patch_level}')
        if tag:
            git(origin, 'tag', '-a', f'v3.{minor}.{patch_level}', '-m', 'release')

    origin.mkdir()
    git(origin, 'init', '-q', '-b', 'main')
    release(0, 30, None)
    subprocess.run(['git', 'clone', '-q', str(origin), str(unit)], check=True, capture_output=True, timeout=120)
    release(0, 31, TWO_RELEASES)
    release(1, 31, TWO_RELEASES.replace('## 3.31.0', '## 3.31.1\n\nA small fix.\n\n'
                                        '### Security and privacy\n\nNone\n\n## 3.31.0'))
    git(origin, 'tag', 'v3.31.1-rc1')
    git(origin, 'tag', 'vnext')
    git(origin, 'checkout', '-q', '-b', 'field-test')
    release(0, 32, TWO_RELEASES, tag=False)
    git(origin, 'checkout', '-q', 'main')
    unit_head = git(unit, 'rev-parse', 'HEAD')
    return unit, unit_head, git


def test_latest_is_the_newest_release_tag_and_its_own_notes(unit_repo):
    unit, head, git = unit_repo
    target = software_update.update_target('latest', root=unit)
    assert target == {'ref': 'v3.31.1', 'version': '3.31.1', 'notes': 'A small fix.', 'security': 'None'}
    assert git(unit, 'rev-parse', 'HEAD') == head, 'nothing was checked out'
    assert git(unit, 'status', '--porcelain') == ''


def test_a_named_release_gives_that_release(unit_repo):
    unit, _, _ = unit_repo
    target = software_update.update_target('v3.31.0', root=unit)
    assert (target['version'], target['security']) == ('3.31.0', '- A fix')


def test_a_branch_gives_what_is_on_origin(unit_repo):
    unit, _, _ = unit_repo
    target = software_update.update_target('field-test', root=unit)
    assert (target['ref'], target['version']) == ('field-test', '3.32.0')
    assert target['notes'] == '', 'no entry for an unreleased version'


def test_a_release_from_before_the_notes_existed_has_empty_notes(unit_repo):
    unit, _, _ = unit_repo
    target = software_update.update_target('v3.30.0', root=unit, fetch=False)
    assert target == {'ref': 'v3.30.0', 'version': '3.30.0', 'notes': '', 'security': ''}


@pytest.mark.parametrize('ref', ['v9.9.9', 'no-such-branch', '../../etc/passwd', '-rf', 'a b', ''])
def test_a_ref_that_is_not_there_or_not_a_ref_is_none(unit_repo, ref):
    unit, _, _ = unit_repo
    assert software_update.update_target(ref, root=unit, fetch=False) is None


def test_offline_it_answers_from_what_the_unit_already_fetched(unit_repo, tmp_path):
    """A fetch that fails is not an error: the notes of the newest release
    the unit knows about are still right for that release."""
    unit, _, git = unit_repo
    git(unit, 'remote', 'set-url', 'origin', str(tmp_path / 'gone'))
    try:
        assert software_update.update_target('latest', root=unit)['ref'] == 'v3.31.1'
    finally:
        git(unit, 'remote', 'set-url', 'origin', str(unit.parent / 'origin'))


def test_no_git_at_all_is_none(tmp_path):
    assert software_update.update_target('latest', root=tmp_path, fetch=False) is None
