"""An OWL comes back from a restart the way it was left.

Each setting a farmer can change goes through the real standalone route (the
phone app uses the same ones), the JSON it publishes goes to a real Owl, and a
second Owl is then started from the files on disk, the way owl.py starts. A
setting is remembered when the second one has it.

Detection itself is the exception: an OWL with a dashboard never starts with
detection on.
"""

import configparser
import shutil
from types import SimpleNamespace

import pytest

from harness import BASE_CONFIG, make_frame
from utils.config_manager import forget_setup_distance, reset_actuation, write_ini_section

pytestmark = pytest.mark.usefixtures('owl_home')

# What setup.sh wrote on every OWL before 3.30.3
CONTROLLER_INI = ('[MQTT]\nenable = True\nbroker_ip = 127.0.0.1\nbroker_port = 1\ndevice_id = test-owl\n'
                  '[Network]\nmode = standalone\n[GPS]\nsource = none\n'
                  '[Actuation]\n# Relay timing\nactuation_duration = 0.15\ndelay = 0.0\n'
                  'actuation_length_cm = 10\noffset_cm = 30\nspeed_avg_window = 2.0\n'
                  '[Security]\ndevice_token = not-a-real-token\n')


class Unit:
    """One OWL's files, its dashboard, and the Owl running from them."""

    def __init__(self, home, client, dashboard, media):
        self.config, self.client, self.media, self.owls = home / 'config', client, media, []
        self.dashboard = dashboard
        self.owl = self.start()

    def start(self):
        from owl import Owl
        pointer = self.config / 'active_config.txt'
        name = pointer.read_text().strip() if pointer.exists() else 'config/GENERAL_CONFIG.ini'
        self.owl = Owl(config_file=name, input_file_or_directory=str(self.media))
        self.owls.append(self.owl)
        return self.owl

    def stop(self):
        try:
            self.owl.stop()
        except SystemExit:
            pass

    def restart(self):
        self.stop()
        return self.start()

    def post(self, path, **body):
        response = self.client.post(path, json=body)
        assert response.status_code == 200, response.text
        assert response.get_json().get('success') is not False, response.text

    def working_file(self):
        parser = configparser.ConfigParser()
        parser.read(self.config / 'config_autosave.ini')
        return parser


@pytest.fixture
def unit(owl_home, standalone_test_client, tmp_path, monkeypatch):
    import cv2
    monkeypatch.setenv('OWL_FIRSTBOOT_FLAG', str(tmp_path / 'no-firstboot.flag'))
    media = tmp_path / 'media'
    media.mkdir()
    cv2.imwrite(str(media / 'frame.png'), make_frame())

    general = configparser.ConfigParser()
    general.read(BASE_CONFIG)
    for key in ('internal_save_directory', 'save_directory'):
        general.set('DataCollection', key, str(tmp_path / 'owl_images'))
    general.set('DataCollection', 'storage_location', 'internal')
    general.set('DataCollection', 'min_free_gb', '1')
    with open(owl_home / 'config' / 'GENERAL_CONFIG.ini', 'w') as f:
        general.write(f)
    (owl_home / 'config' / 'CONTROLLER.ini').write_text(CONTROLLER_INI)

    client, dashboard, _ = standalone_test_client
    cls = type(dashboard)
    for name in ('_get_config_dir', '_resolve_config_path', '_get_active_config_path'):
        setattr(dashboard, name, getattr(cls, name).__get__(dashboard))
    dashboard.controller_ini_path = str(owl_home / 'config' / 'CONTROLLER.ini')
    built = Unit(owl_home, client, dashboard, media)
    dashboard.mqtt_client.connected = True

    def deliver(topic, payload, *args, **kwargs):
        built.owl.dash._on_message(None, None, SimpleNamespace(topic=topic, payload=payload.encode()))

    dashboard.mqtt_client.client.publish = deliver
    yield built
    built.stop()


def threshold(key):
    return lambda owl: getattr(owl, key)


def section(name, key):
    return lambda owl: owl.config.get(name, key)


SETTINGS = [
    # (what, route, body, how the OWL has it, the value)
    ('sensitivity', '/api/sensitivity/set', {'level': 'high'},
     lambda owl: owl.sensitivity_manager.get_active_preset(), 'high'),
    ('a threshold', '/api/config/param', {'param': 'exg_min', 'value': 31}, threshold('exg_min'), 31),
    ('hue', '/api/config/param', {'param': 'hue_max', 'value': 88}, threshold('hue_max'), 88),
    ('smallest weed', '/api/config/param', {'param': 'min_detection_area_percent', 'value': 0.02},
     threshold('min_detection_area_percent'), 0.02),
    ('AI confidence', '/api/config/confidence', {'value': 0.35}, section('GreenOnGreen', 'confidence'), '0.35'),
    ('crop buffer', '/api/config/crop_buffer', {'value': 33}, threshold('crop_buffer_px'), 33),
    ('AI classes', '/api/ai/set_detect_classes', {'classes': ['ryegrass', 'wild oats']},
     section('GreenOnGreen', 'detect_classes'), 'ryegrass, wild oats'),
    ('map classes', '/api/ai/set_map_classes', {'classes': ['ryegrass', 'rock']},
     section('GreenOnGreen', 'map_classes'), 'ryegrass, rock'),
    ('tracking', '/api/tracking/set', {'value': True}, threshold('tracking_enabled'), True),
    ('track memory', '/api/config/section', {'section': 'Tracking', 'params': {'track_buffer': '44'}},
     threshold('track_buffer'), 44),
    ('white balance', '/api/config/section',
     {'section': 'Camera', 'params': {'awb_mode': 'manual', 'awb_red_gain': '1.4', 'awb_blue_gain': '2.7'}},
     lambda owl: (owl.awb_mode, owl.awb_red_gain, owl.awb_blue_gain), ('manual', 1.4, 2.7)),
    ('brightness', '/api/config/section', {'section': 'Camera', 'params': {'exp_compensation': '1'}},
     threshold('exp_compensation'), 1),
    ('rotation', '/api/config/section', {'section': 'Camera', 'params': {'rotation': '180'}},
     section('Camera', 'rotation'), '180'),
    ('resolution', '/api/config/section',
     {'section': 'Camera', 'params': {'resolution_width': '800', 'resolution_height': '640'}},
     lambda owl: (owl.config.get('Camera', 'resolution_width'), owl.config.get('Camera', 'resolution_height')),
     ('800', '640')),
    ('on a fault', '/api/config/section', {'section': 'System', 'params': {'on_error': 'on'}},
     section('System', 'on_error'), 'on'),
    ('actuation time', '/api/config/section', {'section': 'System', 'params': {'actuation_duration': 0.3}},
     threshold('actuation_duration'), 0.3),
    ('actuation delay', '/api/config/section', {'section': 'System', 'params': {'delay': 0.1}},
     threshold('delay'), 0.1),
    ('camera to outputs', '/api/config/section', {'section': 'Actuation', 'params': {'offset_cm': 8}},
     lambda owl: owl._actuation_calc.offset_cm, 8.0),
    ('camera to outputs, level', '/api/config/section', {'section': 'Actuation', 'params': {'offset_cm': 0}},
     lambda owl: (owl._actuation_calc.offset_cm, owl.offset_configured), (0.0, True)),
    ('actuation length', '/api/config/section', {'section': 'Actuation', 'params': {'actuation_length_cm': 20}},
     lambda owl: owl._actuation_calc.actuation_length_cm, 20.0),
    ('lowest speed', '/api/config/section', {'section': 'Actuation', 'params': {'min_speed_kmh': 1.5}},
     lambda owl: owl._actuation_calc.min_speed_kmh, 1.5),
    ('crop', '/api/geometry', {'params': {'crop_left': 0.1}, 'persist': True}, threshold('crop_left'), 0.1),
    ('recording interval', '/api/collect/settings', {'capture': {'sample_interval_s': 4.0}},
     lambda owl: owl.capture_scheduler.interval_s, 4.0),
]


@pytest.mark.parametrize('route, body, read, value', [s[1:] for s in SETTINGS], ids=[s[0] for s in SETTINGS])
def test_a_setting_is_still_there_after_a_restart(unit, route, body, read, value):
    assert read(unit.owl) != value, 'the test changes nothing'
    unit.post(route, **body)
    assert read(unit.restart()) == value
    assert read(unit.restart()) == value, 'the second start lost it'


def test_thresholds_set_by_hand_stay_until_a_sensitivity_is_chosen(unit):
    unit.post('/api/config/param', param='exg_min', value=31)
    assert unit.restart().exg_min == 31
    unit.post('/api/sensitivity/set', level='low')
    low = unit.owl.exg_min, unit.owl.hue_min
    again = unit.restart()
    assert (again.exg_min, again.hue_min) == low, 'the preset chosen last is what the OWL runs'
    unit.post('/api/config/param', param='exg_min', value=32)
    assert unit.restart().exg_min == 32


def test_everything_at_once(unit):
    """Settings from several screens end up together in one file."""
    changed = [s for s in SETTINGS if s[0] in ('a threshold', 'crop buffer', 'white balance', 'actuation length',
                                               'actuation time', 'recording interval', 'tracking')]
    for _, route, body, _, _ in changed:
        unit.post(route, **body)
    owl = unit.restart()
    for what, _, _, read, value in changed:
        assert read(owl) == value, what


def test_a_profile_is_kept_as_it_was_saved(unit):
    """Changes go to the working copy, never into the profile they started from."""
    shutil.copy(unit.config / 'GENERAL_CONFIG.ini', unit.config / 'wheat.ini')
    unit.post('/api/config/set-active', config='config/wheat.ini')
    before = (unit.config / 'wheat.ini').read_bytes()
    unit.post('/api/config/crop_buffer', value=33)
    assert unit.restart().crop_buffer_px == 33
    assert (unit.config / 'wheat.ini').read_bytes() == before
    assert unit.working_file().get('Meta', 'source') == 'wheat.ini'


def test_a_change_after_a_reset_is_kept_and_nothing_from_before_comes_back(unit):
    unit.post('/api/config/crop_buffer', value=33)
    unit.restart()
    unit.post('/api/config/reset-default')
    unit.post('/api/config/confidence', value=0.35)
    owl = unit.restart()
    assert owl.config.get('GreenOnGreen', 'confidence') == '0.35'
    assert owl.crop_buffer_px == 20


@pytest.mark.parametrize('route', ['/api/config/reset-default', '/api/config/factory-reset'])
def test_a_reset_puts_timing_back_and_forgets_the_distance(unit, route):
    unit.post('/api/config/section', section='System', params={'actuation_duration': 0.3, 'delay': 0.1})
    unit.post('/api/config/section', section='Actuation',
              params={'offset_cm': 8, 'actuation_length_cm': 20, 'min_speed_kmh': 4})
    unit.post('/api/config/param', param='exg_min', value=31)

    def settings(owl):
        calc = owl._actuation_calc
        return (owl.actuation_duration, owl.delay, calc.offset_cm, owl.offset_configured, calc.actuation_length_cm,
                calc.min_speed_kmh, owl.exg_min)

    unit.post(route)
    new = (0.15, 0.0, 0.0, False, 10.0, 2.0, 25)
    assert settings(unit.owl) == new, 'not live'
    assert settings(unit.restart()) == new
    unit.post('/api/config/section', section='Actuation', params={'offset_cm': 6})
    assert unit.restart()._actuation_calc.offset_cm == 6.0


def test_a_reset_leaves_a_hand_written_file_otherwise_alone(owl_home):
    ini = owl_home / 'config' / 'CONTROLLER.ini'
    ini.write_text('# mine\n[Actuation]\n# measured in March\noffset_cm = 45\nspeed_avg_window = 3.0\n[GPS]\nsource = serial\n')
    reset_actuation(ini.parent)
    text = ini.read_text()
    assert '# mine' in text and '# measured in March' in text and 'speed_avg_window = 3.0' in text and 'source = serial' in text
    assert 'offset_cm' not in text and 'actuation_duration' not in text


@pytest.mark.parametrize('outputs', ['8', '2'])
def test_a_profile_from_another_owl_never_changes_the_number_of_outputs(unit, outputs):
    """The networked controller sends a whole profile but not its wiring
    ([Relays]): kept, 8 would stop a 4-output OWL from starting, and 2 would
    leave half of its outputs off."""
    unit.owl.dash._handle_set_config_section('System', {'relay_num': outputs, 'on_error': 'on'})
    assert 'relay_num' in unit.owl.dash.state['restart_required']
    owl = unit.restart()
    assert owl.relay_num == 4
    assert owl.config.get('System', 'on_error') == 'on'


def test_the_distance_belongs_to_the_owl_not_to_a_profile(unit):
    unit.post('/api/config/section', section='Actuation', params={'offset_cm': 8})
    shutil.copy(unit.config / 'GENERAL_CONFIG.ini', unit.config / 'wheat.ini')
    unit.post('/api/config/set-active', config='config/wheat.ini')
    assert unit.restart()._actuation_calc.offset_cm == 8.0


def test_saving_leaves_the_rest_of_the_settings_file_alone(unit):
    unit.post('/api/config/section', section='Actuation', params={'offset_cm': 8})
    unit.stop()
    text = (unit.config / 'CONTROLLER.ini').read_text()
    assert 'device_token = not-a-real-token' in text and '# Relay timing' in text
    unit.start()


def test_resending_the_same_settings_writes_nothing(unit):
    """The config editor sends whole sections; the SD card is not for that."""
    unit.post('/api/config/param', param='exg_min', value=31)
    unit.restart()
    files = {p.name: p.stat().st_mtime_ns for p in unit.config.glob('*.ini')}
    for command in ({'action': 'set_config', 'key': 'exg_min', 'value': 31},
                    {'action': 'set_crop_buffer', 'value': 20},
                    {'action': 'set_config_section', 'section': 'Actuation', 'params': {'actuation_length_cm': '10'}}):
        unit.owl.dash._handle_command(command)
    unit.restart()
    assert {p.name: p.stat().st_mtime_ns for p in unit.config.glob('*.ini')} == files


def test_a_value_the_next_start_would_refuse_is_not_kept(unit):
    unit.owl.dash._handle_command({'action': 'set_config_section', 'section': 'GreenOnGreen',
                                   'params': {'crop_buffer_px': '5000'}})
    assert unit.restart().crop_buffer_px == 20


def test_wiring_is_only_saved_on_purpose(unit):
    """A wrong relay pin would keep the OWL from starting at all."""
    before = unit.owl.config.get('Relays', '0')
    unit.owl.dash._handle_command({'action': 'set_config_section', 'section': 'Relays', 'params': {'0': '22'}})
    assert unit.restart().config.get('Relays', '0') == before


def test_detection_never_comes_back_on_by_itself(unit):
    unit.post('/api/detection/start')
    assert unit.owl._spray_request == 'spot'
    assert unit.restart()._spray_request == 'off'


# --- the 30 cm nobody measured ----------------------------------------------

@pytest.fixture
def factory(tmp_path, monkeypatch):
    marker = tmp_path / 'factory'
    marker.write_text('')
    monkeypatch.setenv('OWL_FACTORY_MARKER', str(marker))


def test_a_built_owl_forgets_setups_distance_once_and_asks(factory, unit):
    assert (unit.owl._actuation_calc.offset_cm, unit.owl.offset_configured) == (0.0, False)
    unit.post('/api/config/section', section='Actuation', params={'offset_cm': 30})
    owl = unit.restart()
    assert (owl._actuation_calc.offset_cm, owl.offset_configured) == (30.0, True), 'a measured 30 cm stays'


def test_a_distance_set_before_the_update_counts(owl_home):
    """3.30.2 kept it in the profile, where CONTROLLER.ini's 30 cm hid it."""
    ini = owl_home / 'config' / 'CONTROLLER.ini'
    ini.write_text(CONTROLLER_INI)
    assert forget_setup_distance(ini.parent) is True
    left = configparser.ConfigParser()
    left.read_string('[Actuation]\noffset_cm = 45\n')
    left.read(ini)
    assert left.get('Actuation', 'offset_cm') == '45'


@pytest.mark.parametrize('comments', [True, False], ids=['as setup wrote it', 'rewritten by first setup'])
def test_only_setups_own_distance_is_forgotten(owl_home, comments):
    ini = owl_home / 'config' / 'CONTROLLER.ini'
    ini.write_text(CONTROLLER_INI if comments else CONTROLLER_INI.replace('# Relay timing\n', ''))
    assert forget_setup_distance(ini.parent) is True
    assert forget_setup_distance(ini.parent) is False
    after = configparser.ConfigParser()
    after.read(ini)
    assert not after.has_option('Actuation', 'offset_cm')
    assert after.get('Actuation', 'actuation_length_cm') == '10'
    assert after.get('Security', 'device_token') == 'not-a-real-token'
    write_ini_section(ini, 'Actuation', {'offset_cm': 30})
    assert forget_setup_distance(ini.parent) is False


def test_a_measured_distance_is_not_forgotten(owl_home):
    ini = owl_home / 'config' / 'CONTROLLER.ini'
    ini.write_text(CONTROLLER_INI.replace('offset_cm = 30', 'offset_cm = 12'))
    assert forget_setup_distance(ini.parent) is False
    assert 'offset_cm = 12' in ini.read_text()


def test_a_self_built_owl_keeps_its_30_cm(unit):
    assert (unit.owl._actuation_calc.offset_cm, unit.owl.offset_configured) == (30.0, True)
