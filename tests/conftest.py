"""
Shared fixtures for OWL config editor tests.

Windows integration testing (full stack):
    1. Start MQTT broker: docker run -d -p 1883:1883 eclipse-mosquitto
       (or install Mosquitto locally)
    2. Start owl.py: python owl.py --input test_images
       (auto-detects Windows, uses mock GPIO)
    3. Start networked.py: python controller/networked/networked.py
    4. Open http://localhost:8000 -- page 6 is the config editor
    5. Run tests: pytest tests/ -v
"""

import configparser
import importlib
import os
import shutil
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure project root is on sys.path
PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# controller/networked/networked.py calls init_app() at import time, because
# gunicorn loads it as `networked:app` and never calls main(). Importing it from
# a test therefore opened a real broker connection, started the GPS reader and
# three background loops, and left them running for the whole session — which is
# where the endless "MQTT reconnect failed" noise came from, logged after pytest
# had closed the streams it was writing to. Set before any test imports it.
os.environ.setdefault('OWL_SKIP_INIT', '1')

# No test ever touches a GPIO pin, on any board: utils/output_manager.py and
# utils/input_manager.py use their stand-ins when this is set. Forced, not
# setdefault: a unit's own environment must not switch real relays on.
os.environ['OWL_FAKE_GPIO'] = '1'

# Tests never write to anything real.
# 1. OWL_HOME: the folders the OWL writes at run time (config/, logs/,
#    models/, downloads/, uploads/, agent/widgets|sessions) move to a temp
#    directory, one per test process, seeded with the shipped config/ and
#    models/ files (tests/sandbox_home.py). Set before anything imports production code,
#    because some of those paths are fixed at import.
# 2. tests/_write_guard.py fails any test that still changes a file outside
#    the temp directory, whatever code path does it.
sys.path.insert(0, str(Path(__file__).parent))
import sandbox_home  # noqa: E402

_OWL_HOME = sandbox_home.use()

import _write_guard  # noqa: E402

_write_guard.install()


_POWER_COMMANDS = {'reboot', 'shutdown', 'poweroff', 'halt'}


@pytest.fixture
def owl_home(tmp_path, monkeypatch):
    """A private OWL home for one test (config/ and models/ exist, empty):
    for tests that check what lands in those folders."""
    home = tmp_path / 'owl_home'
    for folder in ('config', 'models'):
        (home / folder).mkdir(parents=True)
    monkeypatch.setenv('OWL_HOME', str(home))
    return home


@pytest.fixture(autouse=True)
def _no_real_writes():
    """Fail a test that tried to change a real file, even when the code
    under test caught the refusal (tests/_write_guard.py)."""
    _write_guard.violations.clear()
    yield
    if _write_guard.violations:
        refused = sorted(set(_write_guard.violations))
        _write_guard.violations.clear()
        pytest.fail('test tried to change real files (refused):\n  ' + '\n  '.join(refused))


@pytest.fixture(autouse=True)
def _no_late_saves(monkeypatch):
    """A changed setting is saved about a second later, by then in the next
    test's OWL home. Whatever a test leaves unsaved is dropped with it."""
    from utils.mqtt_manager import OWLMQTTPublisher
    used, remember = [], OWLMQTTPublisher.remember

    def _remember(self, section, values):
        used.append(self)
        remember(self, section, values)

    monkeypatch.setattr(OWLMQTTPublisher, 'remember', _remember)
    yield
    for publisher in {id(p): p for p in used}.values():
        with publisher._remember_lock:
            if publisher._remember_timer is not None:
                publisher._remember_timer.cancel()
                publisher._remember_timer = None
            publisher._to_remember = {}
        publisher.io_flush(timeout=2.0)


UNIT_SETUP_PASSWORD = 'abcd-efgh-2345'


@pytest.fixture(autouse=True)
def _system_files_in_tmp(tmp_path_factory, monkeypatch):
    """System files production code edits by absolute path (/etc/hosts, the
    avahi service file) point into a temp directory. As root, the first-boot tests
    used to add their test hostname to the machine's real /etc/hosts."""
    etc = tmp_path_factory.mktemp('etc')
    # The unit's own setup hotspot password (3.30): a made-up one, so a test
    # never reads the real file on a machine that happens to be an OWL
    (etc / 'setup_psk').write_text(UNIT_SETUP_PASSWORD + '\n')
    for module_name, attr, name in (
            ('utils.network_manager', 'ETC_HOSTS', 'hosts'),
            ('controller.setup.firstboot_state', 'AVAHI_SERVICE_FILE', 'owl-setup.service'),
            ('controller.setup.firstboot_state', 'SETUP_PASSWORD_FILE', 'setup_psk')):
        module = sys.modules.get(module_name) or importlib.import_module(module_name)
        monkeypatch.setattr(module, attr, str(etc / name))


@pytest.fixture(autouse=True)
def _block_real_power_commands(monkeypatch):
    """Fail any test that would really reboot/shut down the machine.

    CI runners have passwordless sudo, so an unmocked `sudo -n reboot` rebooted
    the GitHub runner mid-suite (exit 143 at 46%, 2026-09-15). Tests that patch
    subprocess themselves override this guard for their own scope.
    """
    import subprocess

    def _guard(real):
        def wrapper(args, *a, **kw):
            argv = args.split() if isinstance(args, str) else list(args)
            if any(os.path.basename(str(x)) in _POWER_COMMANDS for x in argv):
                raise RuntimeError(f"test tried to run a real power command: {argv}")
            return real(args, *a, **kw)
        return wrapper

    monkeypatch.setattr(subprocess, 'run', _guard(subprocess.run))
    monkeypatch.setattr(subprocess, 'Popen', _guard(subprocess.Popen))


@pytest.fixture(autouse=True)
def _no_real_mqtt_broker(monkeypatch):
    """Refuse every real MQTT connection, as on the CI runner.

    A dev machine running mosquitto on localhost:1883 let 40 standalone
    tests pass by talking to it; CI has no broker and they all failed
    (2026-10-11). Tests that need a connected client mock it themselves.

    connect_async and reconnect too: since 3.27 the dashboard starts with
    connect_async + loop_start, which never calls connect(). On a machine
    running mosquitto every test dashboard really connected, and paho's
    loop thread (reconnect()) kept two of them kicking each other off the
    broker forever, flooding closed log streams until memory ran out.
    """
    import paho.mqtt.client as paho

    def _refuse(self, *a, **kw):
        raise ConnectionRefusedError(111, 'tests never use a real MQTT broker')

    for name in ('connect', 'connect_async', 'reconnect'):
        monkeypatch.setattr(paho.Client, name, _refuse)

# All 8 detection sections present in the OWL INI configs
# (MQTT, WebDashboard, Network, GPS moved to CONTROLLER.ini)
EXPECTED_SECTIONS = [
    'System', 'Controller', 'Visualisation', 'Camera', 'GreenOnGreen',
    'GreenOnBrown', 'DataCollection', 'Relays'
]


@pytest.fixture
def tmp_config_dir(tmp_path):
    """Create a temp directory with a valid 12-section INI config file."""
    ini_content = """\
[System]
algorithm = exhsv
input_file_or_directory =
relay_num = 4
actuation_duration = 0.15
delay = 0
actuation_zone = 100

[Controller]
controller_type = none
detection_mode_pin_up = 36
detection_mode_pin_down = 35
recording_pin = 38
sensitivity_pin = 40
switch_purpose = recording
switch_pin = 37

[Visualisation]
image_loop_time = 5

[Camera]
resolution_width = 416
resolution_height = 320
exp_compensation = -2
crop_factor_horizontal = 0.02
crop_factor_vertical = 0.02
camera_type = auto

[GreenOnGreen]
model_path = models
confidence = 0.5
detect_classes =
actuation_mode = centre
min_detection_pixels = 50
inference_resolution = 320
crop_buffer_px = 20

[GreenOnBrown]
exg_min = 25
exg_max = 200
hue_min = 39
hue_max = 83
saturation_min = 50
saturation_max = 220
brightness_min = 60
brightness_max = 190
min_detection_area = 10
invert_hue = False

[DataCollection]
image_sample_enable = False
detection_enable = True
sample_method = whole
sample_frequency = 30
save_directory = /media/owl/SanDisk
log_fps = False
camera_name = cam1

[Relays]
0 = 13
1 = 15
2 = 16
3 = 18

[Sensitivity]
active = medium

[Sensitivity_Low]
exg_min = 25
exg_max = 200
hue_min = 41
hue_max = 80
saturation_min = 52
saturation_max = 218
brightness_min = 62
brightness_max = 188
min_detection_area = 20

[Sensitivity_Medium]
exg_min = 25
exg_max = 200
hue_min = 39
hue_max = 83
saturation_min = 50
saturation_max = 220
brightness_min = 60
brightness_max = 190
min_detection_area = 10

[Sensitivity_High]
exg_min = 22
exg_max = 210
hue_min = 35
hue_max = 85
saturation_min = 40
saturation_max = 225
brightness_min = 50
brightness_max = 200
min_detection_area = 5
"""
    config_file = tmp_path / 'test_config.ini'
    config_file.write_text(ini_content)

    # Also create an active_config.txt pointing to it
    active_file = tmp_path / 'active_config.txt'
    active_file.write_text(str(config_file) + '\n')

    return tmp_path


@pytest.fixture
def mock_owl(tmp_config_dir):
    """Mock Owl instance with config_path, config, and detection params."""
    from utils.sensitivity_manager import SensitivityManager

    config_path = tmp_config_dir / 'test_config.ini'

    config = configparser.ConfigParser()
    config.read(config_path)

    owl = MagicMock()
    owl._config_path = config_path
    # Expose config_path as a property (like the real Owl class)
    type(owl).config_path = property(lambda self: self._config_path)
    owl.config = config

    # SensitivityManager (real instance)
    owl.sensitivity_manager = SensitivityManager(config, str(config_path))

    # GreenOnBrown params as real attributes
    owl.exg_min = 25
    owl.exg_max = 200
    owl.hue_min = 39
    owl.hue_max = 83
    owl.saturation_min = 50
    owl.saturation_max = 220
    owl.brightness_min = 60
    owl.brightness_max = 190

    # Algorithm and hybrid params
    owl._pending_algorithm = None
    owl.crop_buffer_px = 20
    owl.inference_resolution = 320

    # Display and trackbar queue
    owl.show_display = False
    owl._pending_trackbar_updates = {}

    # Additional detection params
    owl.min_detection_area = 10
    owl.invert_hue = False
    owl._gog_confidence = 0.5

    # Camera resolution
    owl.resolution = (1456, 1088)

    # Actuation params
    owl.actuation_duration = 0.15
    owl.delay = 0.0
    owl._avg_loop_time_ms = 0.0

    # AI tab params
    owl._pending_model = None
    owl._pending_detect_classes = None
    owl._gog_detector = None
    owl._model_path = 'models'
    owl._detect_classes_list = []
    owl._pending_map_classes = None
    owl._map_classes_list = []

    # Tracking state — must be real values so state dict is JSON-serialisable
    owl.tracking_enabled = False

    # Storage — must be a real string so state dict is JSON-serialisable
    owl.save_directory = ''

    return owl


@pytest.fixture
def mqtt_publisher(mock_owl):
    """Real OWLMQTTPublisher wired to a mock MQTT client and mock Owl."""
    from utils.mqtt_manager import OWLMQTTPublisher

    publisher = OWLMQTTPublisher(
        broker_host='localhost',
        broker_port=1883,
        client_id='test_owl',
        device_id='test-owl'
    )

    # Replace the real MQTT client with a mock
    publisher.client = MagicMock()
    publisher.connected = True
    publisher.running = True

    # Wire up the owl instance
    publisher.set_owl_instance(mock_owl)

    return publisher


@pytest.fixture
def networked_test_client(tmp_config_dir):
    """Flask test_client with a mocked CentralController.

    Patches the module-level `controller` in networked.py so the Flask
    routes use our mock instead of trying to connect to a real MQTT broker.
    """
    # Create a preset INI in the tmp dir so list_local_presets can find it
    preset_ini = tmp_config_dir / 'GENERAL_CONFIG.ini'
    config = configparser.ConfigParser()
    config.read(tmp_config_dir / 'test_config.ini')
    with open(preset_ini, 'w') as f:
        config.write(f)

    # Also create a non-default preset
    custom_ini = tmp_config_dir / 'CUSTOM.ini'
    with open(custom_ini, 'w') as f:
        config.write(f)

    # Patch CentralController so importing networked.py doesn't connect to MQTT
    with patch('controller.networked.networked.CentralController') as MockCC:
        mock_ctrl = MagicMock()
        MockCC.return_value = mock_ctrl

        # Configure mock methods
        mock_ctrl.mqtt_connected = True
        mock_ctrl.mqtt_client = MagicMock()
        mock_ctrl.owls_state = {}
        # Rig broker login (3.30): off, and no helper on this machine
        mock_ctrl.require_login = False
        mock_ctrl.login_error = None
        mock_ctrl.issue_broker_login.return_value = None

        # Make request_device_config return sample data by default
        mock_ctrl.request_device_config.return_value = {
            'config': {'GreenOnBrown': {'exg_min': '25', 'exg_max': '200'}},
            'config_name': 'test_config.ini',
            'config_path': str(tmp_config_dir / 'test_config.ini')
        }

        # send_command returns success
        mock_ctrl.send_command.return_value = {'success': True}

        # list_local_presets returns preset list from tmp dir
        mock_ctrl.list_local_presets.return_value = [
            {'name': 'GENERAL_CONFIG', 'filename': 'GENERAL_CONFIG.ini',
             'path': str(preset_ini), 'is_default': True},
            {'name': 'CUSTOM', 'filename': 'CUSTOM.ini',
             'path': str(custom_ini), 'is_default': False}
        ]

        # read_preset uses real configparser on tmp files
        def _read_preset(filename):
            filepath = tmp_config_dir / filename
            if not filepath.exists():
                return None
            cp = configparser.ConfigParser()
            cp.read(filepath)
            return {
                'config': {s: dict(cp[s]) for s in cp.sections()},
                'config_name': filename,
                'config_path': str(filepath)
            }
        mock_ctrl.read_preset.side_effect = _read_preset

        # Force re-import to pick up the mock
        import importlib
        import controller.networked.networked as net_mod
        importlib.reload(net_mod)
        # Point the module's controller to our mock
        net_mod.controller = mock_ctrl

        app = net_mod.app
        app.config['TESTING'] = True

        with app.test_client() as client:
            yield client, mock_ctrl


FIXTURE_DEVICE_TOKEN = 'fixture-device-token'


@pytest.fixture
def standalone_test_client(tmp_config_dir):
    """Flask test_client for the standalone OWLDashboard config editor.

    Creates a real OWLDashboard instance but:
    - Mocks DashMQTTSubscriber to avoid MQTT connection
    - Redirects all config file operations to tmp_config_dir
    - Populates tmp dir with preset INI files for testing
    """
    # Create preset files in the temp config dir
    src_ini = tmp_config_dir / 'test_config.ini'
    shutil.copy(str(src_ini), str(tmp_config_dir / 'GENERAL_CONFIG.ini'))

    # Write active_config.txt pointing to GENERAL_CONFIG
    (tmp_config_dir / 'active_config.txt').write_text(
        'config/GENERAL_CONFIG.ini'
    )

    config_dir_str = str(tmp_config_dir)

    # A real DashMQTTSubscriber (its command translation is under test) that
    # never opens a socket: start() is a no-op and the paho client is a mock.
    # This used to patch before importlib.reload, which put the real start()
    # back, so every test talked to whatever broker was on localhost:1883:
    # green on a dev machine running mosquitto, 40 failures in CI.
    import controller.standalone.standalone as sa_mod
    importlib.reload(sa_mod)

    # Every unit has a device token since 3.30 (no token = maintenance routes
    # refused), and the client below sends it on every request, as the paired
    # app does. A test of the guard itself sets dashboard.token_reader or
    # passes its own X-Device-Token header.
    with patch.object(sa_mod.DashMQTTSubscriber, 'start'), \
            patch.object(sa_mod, 'get_rpi_version', return_value='unknown'), \
            patch.object(sa_mod, 'make_token_reader', return_value=lambda: FIXTURE_DEVICE_TOKEN):
        dashboard = sa_mod.OWLDashboard()
    dashboard.mqtt_client.client = MagicMock()

    # Redirect file operations to temp dir
    dashboard._get_config_dir = lambda: config_dir_str

    def _resolve(relative_path):
        """Resolve config paths relative to temp dir."""
        basename = os.path.basename(relative_path)
        full = os.path.join(config_dir_str, basename)
        if os.path.exists(full):
            return full
        return full

    dashboard._resolve_config_path = _resolve

    def _get_active():
        pointer = os.path.join(config_dir_str, 'active_config.txt')
        if os.path.exists(pointer):
            with open(pointer, 'r') as f:
                active = f.read().strip()
                if active:
                    return active
        return 'config/GENERAL_CONFIG.ini'

    dashboard._get_active_config_path = _get_active

    dashboard.app.config['TESTING'] = True

    with dashboard.app.test_client() as client:
        client.environ_base['HTTP_X_DEVICE_TOKEN'] = FIXTURE_DEVICE_TOKEN
        yield client, dashboard, tmp_config_dir
