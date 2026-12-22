"""tools/erase_user_data.py (3.30): the owner's files in an
"erase everything".

Two things matter equally: nothing of the owner's is left, and nothing the
unit needs to start and be reached again is taken."""

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.unit

spec = importlib.util.spec_from_file_location('erase_user_data', REPO / 'tools' / 'erase_user_data.py')
erase_user_data = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erase_user_data)

CONTROLLER_INI = """# Settings of this OWL. Edit by hand if you like.
[MQTT]
broker_ip = localhost
device_id = owl-1

[Network]
# standalone or networked
mode = standalone
static_ip = 192.168.1.11

[Cloud]
# The Noktura link
enable = True
broker_host = mqtt.noktura.tech
device_id = nk-12345
username = nk-12345
password_file = /home/owl/.owl/cloud/credentials
portal_url = https://app.noktura.tech/u/abc

[Security]
device_token = 0123456789abcdef

[Farm]
farm_name = Hill Farm
operator = Sam

[Agent]
enable = False
"""


def put(path, text='x'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, newline='\n')
    return path


@pytest.fixture
def unit(tmp_path):
    """A home directory with an OWL folder that has been used for a season."""
    home = tmp_path / 'home' / 'owl'
    repo = home / 'owl'
    # the software
    put(repo / 'owl.py', 'print("owl")')
    put(repo / 'utils' / 'paths.py')
    put(repo / '.git' / 'HEAD', 'ref: refs/heads/main')
    put(repo / 'models' / 'README.md')
    put(repo / 'models' / 'labels.txt')
    put(repo / 'uploads' / '.gitignore')
    put(repo / 'config' / 'GENERAL_CONFIG.ini',
        '[System]\nalgorithm = exhsv\n[DataCollection]\ninternal_save_directory = /home/owl/owl_images\n')
    put(repo / 'config' / 'GEOMETRY.ini', '[Geometry]\nheight = 1.0\n')
    put(repo / 'config' / 'CONTROLLER_TEMPLATE.ini', '[MQTT]\n')
    put(repo / 'config' / 'GEOMETRY_TEMPLATE.ini', '[Geometry]\n')
    put(repo / 'config' / 'bytetrack_owl.yaml')
    put(repo / 'config' / 'README.md')
    put(repo / 'config' / 'CONTROLLER.ini', CONTROLLER_INI)
    # the update's own files
    put(repo / '.update_journal.json', '{}')
    put(repo / '.update_status.json', '{}')
    # the owner's season
    put(home / 'owl_images' / '20261101' / 'field_7' / 'img_0001.jpg')
    put(home / 'owl_images' / '20261101' / 'field_7' / 'locations.jsonl')
    put(home / 'owl_images' / '20261101' / 'field_7' / 'session_metadata.json')
    put(home / 'owl_images' / '20261101' / 'field_7' / 'track_1.geojson')
    put(repo / 'downloads' / 'field_7_coverage.pdf')
    put(repo / 'maps' / 'runs' / '20261101_s101500_owl-1_ab12' / 'track.jsonl')
    put(repo / 'controller' / 'networked' / 'tracks' / 'track_2.geojson')
    put(repo / 'models' / 'ryegrass.pt')
    put(repo / 'models' / 'ryegrass_ncnn_model' / 'model.ncnn.bin')
    put(repo / 'uploads' / 'thistle.pt')
    put(repo / 'uploads' / 'lut_profiles' / 'paddock.npz')
    put(repo / 'config' / 'lut_profiles' / 'paddock.npz')
    put(repo / 'config' / 'wheat_20261101_101500.ini', '[System]\nalgorithm = exg\n')
    put(repo / 'config' / 'config_autosave.ini')
    put(repo / 'config' / 'active_config.txt', 'config/wheat_20261101_101500.ini')
    put(repo / 'config' / 'fleet.json', '{}')
    put(repo / 'config' / 'CONTROLLER.ini.pre-join.bak')
    put(repo / 'logs' / 'owl.jsonl')
    put(repo / 'logs' / 'owl_dashboard_20261101.log')
    put(repo / 'logs' / 'security' / 'security.jsonl', '{"seq": 1}\n')
    put(repo / 'logs' / 'updates' / 'update_1.log')
    put(repo / 'agent' / 'sessions' / 'session_1.json')
    put(repo / 'agent' / 'widgets' / 'gauge.json')
    put(home / '.owl' / 'cloud' / 'credentials', 'broker-password')
    put(home / '.owl' / 'cloud' / 'ca.crt')
    put(home / 'owl_setup.log')
    put(home / 'owl_diag_20261101.txt')
    put(home / '.bash_history')
    # not the OWL's business
    put(home / '.ssh' / 'authorized_keys', 'ssh-ed25519 AAAA')
    put(home / 'notes.txt')

    class Unit:
        pass
    u = Unit()
    u.home, u.repo = home, repo
    u.erase = lambda: erase_user_data.erase(repo=repo, home=home)
    return u


def files(root):
    return sorted(str(p.relative_to(root)).replace('\\', '/') for p in root.rglob('*') if p.is_file())


def test_nothing_of_the_owner_is_left(unit):
    result = unit.erase()
    assert result['stuck'] == []
    left = files(unit.home)
    for gone in ('owl_images/20261101', 'downloads/field_7', 'maps/runs/2026', 'tracks/track_2', 'ryegrass', 'thistle',
                 'paddock', 'wheat_', 'config_autosave', 'active_config', 'fleet.json', '.bak',
                 'logs/', 'agent/sessions/', 'agent/widgets/', '.owl/cloud/', 'owl_setup.log',
                 'owl_diag', '.bash_history'):
        assert not [f for f in left if gone in f], f'{gone} survived the erase'


def test_the_unit_can_still_start_and_update(unit):
    unit.erase()
    left = files(unit.home)
    for kept in ('owl/owl.py', 'owl/utils/paths.py', 'owl/.git/HEAD', 'owl/models/README.md',
                 'owl/models/labels.txt', 'owl/uploads/.gitignore', 'owl/config/GENERAL_CONFIG.ini',
                 'owl/config/GEOMETRY.ini', 'owl/config/CONTROLLER.ini',
                 'owl/config/CONTROLLER_TEMPLATE.ini', 'owl/config/GEOMETRY_TEMPLATE.ini',
                 'owl/config/bytetrack_owl.yaml', 'owl/config/README.md',
                 'owl/.update_journal.json', 'owl/.update_status.json'):
        assert kept in left, f'{kept} was erased'
    # The directories the OWL writes to are still there to write to
    for directory in ('models', 'logs', 'downloads', 'config/lut_profiles'):
        assert (unit.repo / directory).is_dir()


def test_files_that_are_not_the_owls_are_left_alone(unit):
    """SSH keys stay: a builder who logs in by key only would otherwise be
    locked out of their own unit by the erase."""
    unit.erase()
    assert (unit.home / '.ssh' / 'authorized_keys').read_text() == 'ssh-ed25519 AAAA'
    assert (unit.home / 'notes.txt').is_file()


def test_controller_ini_loses_the_owner_and_keeps_the_rig(unit):
    unit.erase()
    text = (unit.repo / 'config' / 'CONTROLLER.ini').read_text()
    for gone in ('device_token', '0123456789abcdef', '[Security]', '[Farm]', 'Hill Farm', 'operator',
                 'nk-12345', 'app.noktura.tech/u/abc'):
        assert gone not in text
    assert '# Settings of this OWL. Edit by hand if you like.' in text, 'comments are kept'
    assert '# standalone or networked' in text
    assert 'static_ip = 192.168.1.11' in text, 'the rig address is how the unit is reached'
    assert 'device_id = owl-1' in text, 'the rig number under [MQTT] is not the Noktura id'
    cloud = text.split('[Cloud]')[1].split('[')[0]
    assert 'enable = False' in cloud
    assert 'broker_host = mqtt.noktura.tech' in cloud
    assert 'device_id =\n' in cloud and 'username =\n' in cloud
    assert '[Agent]\nenable = False' in text


def test_controller_ini_keeps_its_line_endings_and_mode(unit):
    path = unit.repo / 'config' / 'CONTROLLER.ini'
    path.write_bytes(CONTROLLER_INI.replace('\n', '\r\n').encode())
    unit.erase()
    raw = path.read_bytes()
    assert b'\r\n' in raw and b'\n' not in raw.replace(b'\r\n', b'')
    assert not list(path.parent.glob('*.erase')), 'no working file left behind'


def test_a_broker_login_is_blanked(unit):
    """A5: the rig broker login is a credential. Blank, the unit asks to be
    joined again."""
    path = unit.repo / 'config' / 'CONTROLLER.ini'
    path.write_text(CONTROLLER_INI.replace('device_id = owl-1',
                                           'device_id = owl-1\nbroker_password = 0123456789abcdef0123456789abcdef'),
                    newline='\n')
    unit.erase()
    text = path.read_text()
    assert '0123456789abcdef' not in text
    assert 'broker_password =\n' in text.split('[Network]')[0]


def test_it_can_be_run_again(unit):
    """An erase cut off by a power loss is run again from the top."""
    unit.erase()
    before = files(unit.home)
    again = unit.erase()
    assert again == {'removed': {}, 'stuck': []}
    assert files(unit.home) == before


def test_a_recording_directory_named_by_a_profile_is_erased(unit):
    put(unit.home / 'season_2026' / '20261101' / 'img.jpg')
    put(unit.repo / 'config' / 'canola.ini',
        f'[DataCollection]\ninternal_save_directory = {unit.home / "season_2026"}\n')
    unit.erase()
    assert not (unit.home / 'season_2026' / '20261101').exists()


@pytest.mark.parametrize('target', ['HOME', 'REPO', 'REPO/utils', 'HOME/..', '/', 'relative/dir', ''])
def test_a_profile_cannot_point_the_erase_at_the_software_or_the_home(unit, target):
    """internal_save_directory is a value anyone on the dashboard can save.
    It must not turn the erase into something that deletes the unit."""
    value = target.replace('HOME', str(unit.home)).replace('REPO', str(unit.repo))
    put(unit.repo / 'config' / 'trap.ini', f'[DataCollection]\ninternal_save_directory = {value}\n')
    unit.erase()
    assert (unit.repo / 'owl.py').is_file()
    assert (unit.repo / 'utils' / 'paths.py').is_file()
    assert (unit.home / 'notes.txt').is_file()
    assert (unit.home / '.ssh' / 'authorized_keys').is_file()


def test_recordings_on_a_usb_drive_are_not_touched(unit, tmp_path):
    usb = put(tmp_path / 'media' / 'owl' / 'DRIVE' / 'owl_data' / '20261101' / 'img.jpg')
    put(unit.repo / 'config' / 'usb.ini',
        f'[DataCollection]\ninternal_save_directory = {usb.parents[1]}\n')
    unit.erase()
    assert usb.is_file()


def test_it_says_what_it_removed(unit):
    removed = unit.erase()['removed']
    assert removed['recordings'] == 4
    assert removed['models'] == 2
    assert removed['logs'] == 4
    assert removed['settings'] == 5
    assert removed['cloud_link'] == 2


def test_the_updates_old_settings_copies_go_too(tmp_path):
    """An update keeps copies of the settings it replaced, with the pairing
    and farm details in them."""
    repo, home = tmp_path / 'owl', tmp_path / 'home'
    backup = repo / '.update_backup' / '20261201T000000'
    (backup / 'config').mkdir(parents=True)
    (backup / 'config' / 'CONTROLLER.ini').write_text('[Security]\ndevice_token = 0123456789abcdef\n')
    (repo / 'config').mkdir()
    home.mkdir()

    result = erase_user_data.erase(repo, home)

    assert not backup.exists() and result['stuck'] == []
    assert result['removed']['update_backups'] >= 1


def test_a_part_way_update_keeps_what_it_rolls_back_to(tmp_path):
    repo, home = tmp_path / 'owl', tmp_path / 'home'
    backup = repo / '.update_backup' / '20261201T000000'
    backup.mkdir(parents=True)
    (backup / 'CONTROLLER.ini').write_text('[MQTT]\n')
    (repo / '.update_journal.json').write_text('{}')
    (repo / 'config').mkdir()
    home.mkdir()

    erase_user_data.erase(repo, home)

    assert (backup / 'CONTROLLER.ini').exists()
