"""A detection profile never carries the OWL's own CONTROLLER.ini settings.

The running config is the profile with CONTROLLER.ini merged on top, device
token included. GET /api/config needs no sign-in, so nothing that is saved,
served or published may pass that part on.
"""

import configparser
import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from utils.config_manager import (
    AUTOSAVE_CONFIG, _UNSAVED_STATE_CACHE, clean_profiles, config_unsaved_state, seed_autosave, strip_unit_settings,
)

TOKEN = 'not-a-real-token-0123456789'
LOGIN = 'not-a-real-login'
CONTROLLER = (f'[MQTT]\nenable = True\nbroker_ip = localhost\nbroker_password = {LOGIN}\n'
              f'[Actuation]\noffset_cm = 30\n[Security]\ndevice_token = {TOKEN}\n')
PROFILE = '[System]\nalgorithm = exhsv\n[Camera]\nawb_mode = auto\n'
LEAKED = PROFILE + CONTROLLER + '[Meta]\nsource = wheat.ini\n'

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_cached_state():
    _UNSAVED_STATE_CACHE.clear()
    yield
    _UNSAVED_STATE_CACHE.clear()


@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / 'CONTROLLER.ini').write_text(CONTROLLER)
    (tmp_path / 'wheat.ini').write_text(PROFILE)
    return tmp_path


def read(path):
    parser = configparser.ConfigParser()
    parser.read(path)
    return parser


def as_dict(text):
    parser = configparser.ConfigParser()
    parser.read_string(text)
    return {s: dict(parser[s]) for s in parser.sections()}


# --- the filter ------------------------------------------------------------

def test_everything_controller_ini_holds_is_left_out(config_dir):
    kept = strip_unit_settings(as_dict(LEAKED), config_dir)
    assert set(kept) == {'System', 'Camera', 'Meta'}


def test_a_key_only_the_profile_holds_stays(config_dir):
    """Without it in CONTROLLER.ini, the profile is the only place it is set."""
    kept = strip_unit_settings({'Actuation': {'offset_cm': '12', 'speed_avg_window': '3'}}, config_dir)
    assert kept == {'Actuation': {'speed_avg_window': '3'}}


@pytest.mark.parametrize('controller_ini', [None, 'not an ini file\n'])
def test_secrets_are_left_out_without_a_readable_controller_ini(tmp_path, controller_ini):
    if controller_ini:
        (tmp_path / 'CONTROLLER.ini').write_text(controller_ini)
    kept = strip_unit_settings(as_dict(LEAKED), tmp_path)
    assert 'Security' not in kept
    assert kept['MQTT'] == {'enable': 'True', 'broker_ip': 'localhost'}


def test_an_old_token_is_left_out_too(config_dir):
    assert strip_unit_settings({'Security': {'device_token': 'the one before'}}, config_dir) == {}


def test_the_dict_passed_in_is_not_changed(config_dir):
    original = as_dict(LEAKED)
    strip_unit_settings(original, config_dir)
    assert original == as_dict(LEAKED)


# --- files already written -------------------------------------------------

def test_files_written_by_older_software_are_cleaned(config_dir):
    for name in (AUTOSAVE_CONFIG, 'saved-as_20261001_080000.ini'):
        (config_dir / name).write_text(LEAKED)
    untouched = {name: (config_dir / name).read_bytes() for name in ('CONTROLLER.ini', 'wheat.ini')}

    assert sorted(clean_profiles(config_dir)) == [AUTOSAVE_CONFIG, 'saved-as_20261001_080000.ini']

    for path in config_dir.glob('*.ini'):
        if path.name != 'CONTROLLER.ini':
            assert TOKEN not in path.read_text() and LOGIN not in path.read_text()
            assert read(path).get('System', 'algorithm') == 'exhsv'
    assert read(config_dir / AUTOSAVE_CONFIG).get('Meta', 'source') == 'wheat.ini'
    assert untouched == {name: (config_dir / name).read_bytes() for name in untouched}
    assert clean_profiles(config_dir) == []


def test_a_profile_without_secrets_keeps_its_comments(config_dir):
    """A hand-edited profile from before CONTROLLER.ini existed is not rewritten."""
    text = '# my notes\n[MQTT]\nenable = True\n'
    (config_dir / 'old.ini').write_text(text)
    assert clean_profiles(config_dir) == []
    assert (config_dir / 'old.ini').read_text() == text


def test_a_broken_profile_does_not_stop_the_rest(config_dir):
    (config_dir / 'a_broken.ini').write_text('no section\n')
    (config_dir / 'z_leaked.ini').write_text(LEAKED)
    assert clean_profiles(config_dir) == ['z_leaked.ini']


def test_a_config_folder_that_is_not_there(tmp_path):
    assert clean_profiles(tmp_path / 'missing') == []


def test_loading_a_leaked_profile_does_not_copy_it_on(config_dir):
    (config_dir / 'leaked.ini').write_text(LEAKED)
    seed_autosave(config_dir, config_dir / 'leaked.ini')
    assert TOKEN not in (config_dir / AUTOSAVE_CONFIG).read_text()


# --- "(unsaved)" -----------------------------------------------------------

def test_controller_settings_do_not_make_a_profile_unsaved(config_dir):
    (config_dir / AUTOSAVE_CONFIG).write_text(LEAKED)
    assert config_unsaved_state(config_dir / AUTOSAVE_CONFIG) == (False, 'wheat.ini')


def test_a_real_change_still_reads_as_unsaved(config_dir):
    (config_dir / AUTOSAVE_CONFIG).write_text(LEAKED.replace('awb_mode = auto', 'awb_mode = manual'))
    assert config_unsaved_state(config_dir / AUTOSAVE_CONFIG) == (True, 'wheat.ini')


def test_leftover_gains_are_not_a_change_on_auto(config_dir):
    (config_dir / AUTOSAVE_CONFIG).write_text(LEAKED.replace(
        'awb_mode = auto', 'awb_mode = auto\nawb_red_gain = 1.343\nawb_blue_gain = 2.772'))
    assert config_unsaved_state(config_dir / AUTOSAVE_CONFIG) == (False, 'wheat.ini')


# --- the running OWL -------------------------------------------------------

@pytest.fixture
def running_owl(owl_home, mqtt_publisher, mock_owl):
    """An OWL whose live config has CONTROLLER.ini merged in, as owl.py loads it."""
    (owl_home / 'config' / 'CONTROLLER.ini').write_text(CONTROLLER)
    mock_owl.config.read_string(CONTROLLER)
    return SimpleNamespace(publisher=mqtt_publisher, owl=mock_owl, config=owl_home / 'config')


@pytest.mark.parametrize('filename', [None, 'wheat-2.ini'])
def test_saving_writes_no_controller_settings(running_owl, filename):
    running_owl.publisher._handle_save_config(filename)
    saved = [p for p in running_owl.config.glob('*.ini') if p.name != 'CONTROLLER.ini']
    assert saved
    for path in saved:
        assert TOKEN not in path.read_text() and LOGIN not in path.read_text()
        assert read(path).has_section('GreenOnBrown')
    assert running_owl.owl.config.get('Security', 'device_token') == TOKEN, 'the running OWL keeps its own settings'


def live_config(config_dir):
    """The running config of an OWL: profile, then CONTROLLER.ini."""
    live = configparser.ConfigParser()
    live.optionxform = str
    live.read_string(PROFILE + '[Sensitivity]\nactive = medium\n')
    live.read(config_dir / 'CONTROLLER.ini')
    return live


def test_saving_a_sensitivity_writes_no_controller_settings(config_dir):
    from utils.sensitivity_manager import SensitivityManager
    manager = SensitivityManager(live_config(config_dir), config_dir / 'wheat.ini')
    values = {**manager.BUILTIN_PRESETS['medium']}
    assert manager.save_custom_preset('mine', values)
    text = (config_dir / AUTOSAVE_CONFIG).read_text()
    assert TOKEN not in text and LOGIN not in text and 'Sensitivity_Mine' in text
    assert manager.delete_custom_preset('mine')
    assert TOKEN not in (config_dir / AUTOSAVE_CONFIG).read_text()


def test_saving_from_the_owl_window_writes_no_controller_settings(config_dir):
    from owl import Owl
    thresholds = dict.fromkeys(('exg_min', 'exg_max', 'hue_min', 'hue_max', 'saturation_min', 'saturation_max',
                                'brightness_min', 'brightness_max'), 7)
    owl = SimpleNamespace(config=live_config(config_dir), _config_path=config_dir / 'wheat.ini',
                          logger=MagicMock(), **thresholds)
    Owl.save_parameters(owl)
    saved = next(config_dir.glob('*_wheat.ini'))
    assert TOKEN not in saved.read_text() and LOGIN not in saved.read_text()
    assert read(saved).get('GreenOnBrown', 'exg_min') == '7'


def test_the_published_config_holds_no_controller_settings(running_owl):
    with open(running_owl.owl.config_path, 'a') as f:
        f.write('\n' + CONTROLLER)
    running_owl.publisher._handle_get_config()
    sent = running_owl.publisher.client.publish.call_args[0][1]
    assert TOKEN not in sent and LOGIN not in sent
    assert 'GreenOnBrown' in json.loads(sent)['config']


# --- the dashboards --------------------------------------------------------

def test_the_dashboard_serves_no_controller_settings(standalone_test_client):
    client, _, tmp_dir = standalone_test_client
    folder = str(tmp_dir)
    with open(os.path.join(folder, 'CONTROLLER.ini'), 'w') as f:
        f.write(CONTROLLER)
    with open(os.path.join(folder, AUTOSAVE_CONFIG), 'w') as f:
        f.write(LEAKED)
    with open(os.path.join(folder, 'active_config.txt'), 'w') as f:
        f.write(f'config/{AUTOSAVE_CONFIG}')
    response = client.get('/api/config')
    assert response.status_code == 200
    assert TOKEN not in response.text and LOGIN not in response.text
    assert response.get_json()['config']['System']['algorithm'] == 'exhsv'


def test_the_dashboard_saves_no_token_sent_back_by_an_open_page(standalone_test_client):
    client, _, tmp_dir = standalone_test_client
    response = client.post('/api/config', json={'config': as_dict(LEAKED), 'name': 'from an old page'})
    assert response.status_code == 200
    with open(os.path.join(str(tmp_dir), response.get_json()['filename'])) as f:
        text = f.read()
    assert TOKEN not in text and LOGIN not in text and 'exhsv' in text


def test_the_controller_drops_what_an_older_owl_sends():
    from controller.networked.networked import without_unit_secrets
    payload = {'config': as_dict(LEAKED), 'config_name': AUTOSAVE_CONFIG}
    kept = without_unit_secrets(payload)
    assert TOKEN not in json.dumps(kept) and LOGIN not in json.dumps(kept)
    assert kept['config_name'] == AUTOSAVE_CONFIG and kept['config']['System']['algorithm'] == 'exhsv'
    assert without_unit_secrets({}) == {} and without_unit_secrets({'config': None}) == {'config': None}


def test_the_agent_is_not_given_the_token():
    from agent.tool_registry import get_config
    config = configparser.ConfigParser()
    config.read_string(LEAKED)
    for asked in ({}, {'section': 'Security'}, {'section': 'Security', 'key': 'device_token'},
                  {'section': 'MQTT'}, {'section': 'MQTT', 'key': 'broker_password'}):
        answer = json.dumps(get_config(**asked, config=config))
        assert TOKEN not in answer and LOGIN not in answer
    assert get_config(section='System', config=config)['values'] == {'algorithm': 'exhsv'}
