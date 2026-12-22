#!/usr/bin/env python3
"""Erase everything: the part that is the OWL user's own files (3.30).

The owner asks for the erase in the app. The root helper
(/usr/local/sbin/owl-erase, installed by tools/ce_hardening_setup.sh) runs at
the next start, before the OWL and its dashboard, and runs this file as the
OWL user for everything under the home directory. The helper itself does what
needs root: saved Wi-Fi networks, the Noktura link's system files, SSH, the
journal, re-arming setup.

Erased here:
  - recordings on the unit's own storage (not a USB drive: that is the
    owner's to keep or wipe), tracks, coverage exports
  - saved detection profiles, painted profiles, models, uploads
  - logs, install logs, assistant chats and widgets
  - the device token, the Noktura link details, farm and support details
    in config/CONTROLLER.ini
  - the stored Noktura credential (~/.owl/cloud)

Kept: the software, GENERAL_CONFIG.ini and GEOMETRY.ini (how this unit is
built and mounted), and the network and rig settings in CONTROLLER.ini. The
software update's copies of older settings go too, unless an update is
part-way and still needs them to roll back (the erase is refused then, so
this only guards the moment between the request and the restart).

Standard library only, system python3 -I, so a broken virtualenv cannot stop
an erase. Every step can be run again: an erase cut off by a power loss is
run again from the top at the next start.

    python3 -I tools/erase_user_data.py            # prints what was removed
"""

import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Whole directories of the owner's data inside the OWL folder. Files the
# software ships in them (KEPT_NAMES) stay.
DATA_DIRS = ('maps', 'downloads', 'uploads', 'models', 'logs', 'owl_data',
             'agent/widgets', 'agent/sessions',
             'controller/networked/tracks', 'config/lut_profiles')
KEPT_NAMES = {'README.md', 'labels.txt', '.gitignore', '.gitkeep'}

# config/: the same rule as the dashboard's "reset settings", plus the rig list
KEPT_CONFIGS = {'GENERAL_CONFIG.ini', 'CONTROLLER.ini', 'GEOMETRY.ini', 'DESKTOP_TEST.ini'}
ERASED_CONFIG_FILES = ('active_config.txt', 'fleet.json')

# CONTROLLER.ini: a section set to None is removed whole; otherwise the
# named keys are set to the given value and the rest of the section stays
CONTROLLER_INI_ERASE = {
    'Security': None,
    'Farm': None,
    'Support': None,
    'Cloud': {'enable': 'False', 'device_id': '', 'username': '',
              'portal_url': '', 'storage_host': ''},
    'MQTT': {'broker_password': ''},
}

DEFAULT_RECORDINGS = 'owl_images'
HOME_FILES = ('owl_setup.log', 'owl_setup.prev.log', '.bash_history', '.python_history')
HOME_GLOBS = ('owl_diag_*.txt',)


def recording_dirs(repo, home):
    """Where this unit records on its own storage: ~/owl_images, and any
    internal_save_directory a profile names. Only directories inside the
    home directory and outside the OWL folder are returned: a profile must
    not be able to point the erase at the software or at the whole home."""
    wanted = {home / DEFAULT_RECORDINGS}
    for ini in sorted((repo / 'config').glob('*.ini')):
        try:
            lines = ini.read_text(encoding='utf-8', errors='replace').splitlines()
        except OSError:
            continue
        for line in lines:
            key, _, value = line.partition('=')
            if key.strip() == 'internal_save_directory' and value.strip():
                wanted.add(Path(value.strip()))
    home_real, repo_real = home.resolve(), repo.resolve()
    safe = []
    for path in sorted(wanted):
        real = path.resolve()
        if not path.is_absolute() or home_real not in real.parents:
            continue
        # Not the OWL folder, nothing inside it, nothing that holds it
        if real == repo_real or repo_real in real.parents or real in repo_real.parents:
            continue
        safe.append(real)
    return safe


def empty_directory(directory, keep=()):
    """Delete everything in a directory, not the directory. Returns
    (number of files removed, list of paths that would not go)."""
    removed, stuck = 0, []
    if not directory.is_dir():
        return removed, stuck
    for entry in sorted(directory.iterdir()):
        if entry.name in keep:
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                count = sum(len(files) for _, _, files in os.walk(entry))
                shutil.rmtree(entry)
                removed += count
            else:
                entry.unlink()
                removed += 1
        except OSError:
            stuck.append(str(entry))
    return removed, stuck


def erase_ini_sections(text, erase):
    """CONTROLLER.ini with the owner's details gone and every other line,
    comments included, as it was."""
    out, section, skipping = [], None, False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith('[') and stripped.endswith(']'):
            section = stripped[1:-1].strip()
            skipping = section in erase and erase[section] is None
            if skipping:
                continue
        elif skipping:
            continue
        elif erase.get(section) and '=' in stripped and not stripped.startswith('#'):
            key = stripped.split('=', 1)[0].strip()
            if key in erase[section]:
                value = erase[section][key]
                line = f'{key} = {value}' if value else f'{key} ='
        out.append(line)
    return '\n'.join(out) + '\n'


def erase_controller_ini(path):
    """True when the file is clean afterwards (or was never there)."""
    if not path.is_file():
        return True
    raw = path.read_bytes().decode('utf-8', errors='replace')
    newline = '\r\n' if '\r\n' in raw else '\n'
    cleaned = erase_ini_sections(raw.replace('\r\n', '\n'), CONTROLLER_INI_ERASE)
    if cleaned == raw.replace('\r\n', '\n'):
        return True
    tmp = path.with_name(path.name + '.erase')
    with open(tmp, 'w', encoding='utf-8', newline='') as f:
        f.write(cleaned.replace('\n', newline))
        f.flush()
        os.fsync(f.fileno())
    shutil.copymode(path, tmp)
    os.replace(tmp, path)
    return True


def erase(repo=ROOT, home=None):
    """Erase the owner's files. Returns {'removed': {...}, 'stuck': [...]};
    'stuck' lists what could not be removed (the erase is then run again)."""
    repo = Path(repo)
    home = Path(home) if home else Path.home()
    removed, stuck = {}, []

    def note(name, result):
        count, failed = result
        if count:
            removed[name] = removed.get(name, 0) + count
        stuck.extend(failed)

    # Recordings first, and before the profiles that say where they are
    for directory in recording_dirs(repo, home):
        note('recordings', empty_directory(directory))

    for relative in DATA_DIRS:
        note(relative, empty_directory(repo / relative, keep=KEPT_NAMES))

    config = repo / 'config'
    profiles = [p for p in config.glob('*.ini')
                if p.name not in KEPT_CONFIGS and not p.name.endswith('_TEMPLATE.ini')]
    others = [config / name for name in ERASED_CONFIG_FILES] + list(config.glob('*.bak'))
    for path in profiles + others:
        try:
            path.unlink()
            removed['settings'] = removed.get('settings', 0) + 1
        except FileNotFoundError:
            pass
        except OSError:
            stuck.append(str(path))

    try:
        erase_controller_ini(config / 'CONTROLLER.ini')
    except OSError:
        stuck.append(str(config / 'CONTROLLER.ini'))

    cloud = home / '.owl' / 'cloud'
    note('cloud_link', empty_directory(cloud))
    if not (repo / '.update_journal.json').exists():
        note('update_backups', empty_directory(repo / '.update_backup'))
    for path in [home / name for name in HOME_FILES] + [p for g in HOME_GLOBS for p in home.glob(g)]:
        try:
            path.unlink()
            removed['home_logs'] = removed.get('home_logs', 0) + 1
        except FileNotFoundError:
            pass
        except OSError:
            stuck.append(str(path))

    return {'removed': removed, 'stuck': stuck}


if __name__ == '__main__':
    result = erase()
    print(json.dumps(result))
    sys.exit(1 if result['stuck'] else 0)
