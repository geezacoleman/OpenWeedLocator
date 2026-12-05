"""Unit tests for controller/standalone/settings_routes.py.

Token semantics matrix, network routes, password routes (with the
never-log-the-password guarantee), and the MQTT-first power paths.
Blueprint is mounted on a bare Flask app with injected fakes.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from controller.standalone.network_settings import NetworkSettingsManager
from controller.standalone.settings_routes import (
    PASSWORD_HELPER, make_token_reader, require_device_token,
    create_settings_blueprint,
)
from utils.network_manager import NetworkManagerError


class CapturingTimer:
    pending = []

    def __init__(self, interval, function, args=None, kwargs=None):
        self.interval = interval
        self.function = function
        self.daemon = False

    def start(self):
        CapturingTimer.pending.append(self)

    def cancel(self):
        if self in CapturingTimer.pending:
            CapturingTimer.pending.remove(self)

    def fire(self):
        CapturingTimer.pending.remove(self)
        self.function()

    @classmethod
    def fire_all(cls):
        while cls.pending:
            cls.pending[0].fire()


@pytest.fixture(autouse=True)
def clear_timers():
    CapturingTimer.pending = []
    yield
    CapturingTimer.pending = []


@pytest.fixture
def nm():
    manager = MagicMock()
    manager.is_supported.return_value = True
    manager.get_ip4.return_value = '10.42.0.1'
    manager.get_gateway4.return_value = '10.134.76.213'
    manager.status.return_value = {'mode': 'hotspot', 'ssid': 'OWL-4b7d',
                                   'ip': '10.42.0.1', 'hotspot_profile': 'OWL-4b7d'}
    manager.scan.return_value = [
        {'ssid': 'HomeNet', 'signal': 70, 'security': 'WPA2'}]
    manager.activate_connection.return_value = True
    manager.last_error = None
    return manager


@pytest.fixture
def mgr(nm, tmp_path):
    return NetworkSettingsManager(nm, timer_factory=CapturingTimer,
                                  beacon_sender=MagicMock(),
                                  switch_marker=str(tmp_path / 'net-switching'))


GIT_INFO = {'branch': 'main', 'commit': 'abc1234'}


def build_client(mgr, tmp_path, token=None, network_mode='standalone',
                 mqtt=None, owl_active=False, runner=None, internet=None,
                 popen=None, update_state=None, process_started_at=None):
    """token=None: the unit has a token and the client sends it on every
    request, as the paired app does. token='...': the unit has that token and
    the client sends nothing the test does not add (the guard under test).
    token=False: a settings file with no token in it."""
    paired = token is None
    if paired:
        token = PAIRED_TOKEN
    ini = tmp_path / 'CONTROLLER.ini'
    lines = ['[Network]', f'mode = {network_mode}']
    if token:
        lines += ['[Security]', f'device_token = {token}']
    ini.write_text('\n'.join(lines) + '\n')

    app = Flask(__name__)
    app.config['TESTING'] = True
    bp = create_settings_blueprint(
        manager=mgr,
        token_reader=make_token_reader(str(ini)),
        mqtt_getter=lambda: mqtt,
        logger=logging.getLogger('test-settings'),
        controller_ini_path=str(ini),
        owl_active_getter=lambda: owl_active,
        runner=runner or MagicMock(return_value=MagicMock(returncode=0,
                                                          stdout='', stderr='')),
        timer_factory=CapturingTimer,
        internet_probe=lambda: (internet if internet is not None
                                else {'reachable': True, 'has_route': True,
                                      'can_ping': True, 'default_dev': 'wlan0',
                                      'checked_at': 0, 'error': None}),
        update_state_getter=lambda: update_state or {},
        status_path=str(tmp_path / '.update_status.json'),
        popen=popen or MagicMock(),
        process_started_at=process_started_at,
        git_info_getter=lambda: dict(GIT_INFO),
    )
    app.register_blueprint(bp)
    client = app.test_client()
    if paired:
        client.environ_base['HTTP_X_DEVICE_TOKEN'] = PAIRED_TOKEN
    return client


PAIRED_TOKEN = 'paired-app-token'
TOKEN = 'test-device-token-12345'
HEADERS = {'X-Device-Token': TOKEN}

MUTATING_ROUTES = [
    ('/api/settings/network/scan', {}),
    ('/api/settings/network/join', {'ssid': 'HomeNet'}),
    ('/api/settings/network/cancel', {}),
    ('/api/settings/network/revert', {}),
    ('/api/settings/password/user', {'password': 'longenough1'}),
    ('/api/settings/password/hotspot', {'password': 'longenough1'}),
    ('/api/system/shutdown', {}),
    ('/api/system/reboot', {}),
    ('/api/settings/update/start', {}),
    ('/api/settings/ssh', {'enabled': False}),
    ('/api/settings/erase', {'confirm': 'erase'}),
]


@pytest.mark.unit
class TestTokenMatrix:
    @pytest.mark.parametrize('route,payload', MUTATING_ROUTES)
    def test_missing_token_rejected(self, mgr, tmp_path, route, payload):
        client = build_client(mgr, tmp_path, token=TOKEN)
        response = client.post(route, json=payload)
        assert response.status_code == 403

    @pytest.mark.parametrize('route,payload', MUTATING_ROUTES)
    def test_wrong_token_rejected(self, mgr, tmp_path, route, payload):
        client = build_client(mgr, tmp_path, token=TOKEN)
        response = client.post(route, json=payload,
                               headers={'X-Device-Token': 'wrong-token'})
        assert response.status_code == 403

    def test_correct_token_allowed(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path, token=TOKEN)
        response = client.post('/api/settings/network/cancel', json={},
                               headers=HEADERS)
        assert response.status_code == 200

    @pytest.mark.parametrize('route,payload', MUTATING_ROUTES)
    @pytest.mark.parametrize('headers', [{}, HEADERS, {'X-Device-Token': ''}])
    def test_a_unit_with_no_token_refuses(self, mgr, tmp_path, route, payload, headers):
        """3.30: no token used to mean no guard. Now nothing gets through,
        whatever the caller sends, and the answer says why."""
        client = build_client(mgr, tmp_path, token=False)
        response = client.post(route, json=payload, headers=headers)
        assert response.status_code == 403
        assert response.get_json()['error'] == 'device_token_missing'
        assert 'Restart' in response.get_json()['detail']

    @pytest.mark.parametrize('route,payload', MUTATING_ROUTES)
    def test_an_unreadable_settings_file_refuses(self, mgr, tmp_path, route, payload):
        client = build_client(mgr, tmp_path, token=TOKEN)
        (tmp_path / 'CONTROLLER.ini').unlink()
        response = client.post(route, json=payload, headers=HEADERS)
        assert response.status_code == 403
        assert response.get_json()['error'] == 'device_token_missing'

    def test_a_token_that_only_matches_in_part_is_refused(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path, token=TOKEN)
        for wrong in (TOKEN[:-1], TOKEN + 'x', TOKEN.upper(), 'tøken'):
            response = client.post('/api/settings/network/cancel', json={},
                                   headers={'X-Device-Token': wrong})
            assert response.status_code == 403, wrong
            assert response.get_json().get('error') != 'device_token_missing'

    def test_get_routes_never_403(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path, token=TOKEN)
        for route in ('/api/settings/network/status',
                      '/api/settings/network/scan',
                      '/api/settings/network/result',
                      '/api/settings/internet',
                      '/api/settings/update/status'):
            response = client.get(route)
            assert response.status_code == 200, route


@pytest.mark.unit
class TestTokenReader:
    def test_missing_file_returns_none(self, tmp_path):
        reader = make_token_reader(str(tmp_path / 'nope.ini'))
        assert reader() is None

    def test_reads_token(self, tmp_path):
        ini = tmp_path / 'CONTROLLER.ini'
        ini.write_text('[Security]\ndevice_token = abc123\n')
        reader = make_token_reader(str(ini))
        assert reader() == 'abc123'

    def test_rewrite_refreshes_cache(self, tmp_path):
        import os
        ini = tmp_path / 'CONTROLLER.ini'
        ini.write_text('[Security]\ndevice_token = first\n')
        reader = make_token_reader(str(ini))
        assert reader() == 'first'
        ini.write_text('[Security]\ndevice_token = second\n')
        # Force a distinct mtime (same-second writes on coarse filesystems)
        stat = os.stat(ini)
        os.utime(ini, (stat.st_atime, stat.st_mtime + 2))
        assert reader() == 'second'

    def test_no_security_section_returns_none(self, tmp_path):
        ini = tmp_path / 'CONTROLLER.ini'
        ini.write_text('[Network]\nmode = standalone\n')
        reader = make_token_reader(str(ini))
        assert reader() is None


@pytest.mark.unit
class TestNetworkRoutes:
    def test_status_shape(self, mgr, tmp_path, nm):
        client = build_client(mgr, tmp_path)
        data = client.get('/api/settings/network/status').get_json()
        assert data['success'] is True
        assert data['network']['mode'] == 'hotspot'
        assert data['switch']['state'] == 'idle'

    def test_scan_hotspot_mode_202_and_cycles(self, mgr, tmp_path, nm):
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/network/scan', json={})
        assert response.status_code == 202
        data = response.get_json()
        assert data['state'] == 'scanning'
        assert data['warning'] == 'hotspot_cycles'
        CapturingTimer.fire_all()
        nm.hotspot_down.assert_called_once()
        nm.hotspot_up.assert_called_once()
        cached = client.get('/api/settings/network/scan').get_json()
        assert cached['networks'][0]['ssid'] == 'HomeNet'
        assert cached['scanning'] is False

    def test_scan_client_mode_synchronous(self, mgr, tmp_path, nm):
        nm.status.return_value = {'mode': 'client', 'ssid': 'HomeNet',
                                  'ip': '192.168.0.9', 'hotspot_profile': 'OWL-4b7d'}
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/network/scan', json={})
        assert response.status_code == 200
        data = response.get_json()
        assert data['networks'][0]['ssid'] == 'HomeNet'
        assert 'scanned_at' in data

    def test_join_requires_ssid(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/network/join', json={})
        assert response.status_code == 400

    def test_join_short_password_rejected(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/network/join',
                               json={'ssid': 'HomeNet', 'password': 'short'})
        assert response.status_code == 400

    def test_join_networked_mode_guarded(self, mgr, tmp_path):
        """Fleet OWLs hold controller-assigned static IPs — an in-place join
        would break rig membership, so the route refuses outright."""
        client = build_client(mgr, tmp_path, network_mode='networked')
        response = client.post('/api/settings/network/join',
                               json={'ssid': 'HomeNet', 'password': 'secret123'})
        assert response.status_code == 409

    def test_join_returns_202_with_verify_hints(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/network/join',
                               json={'ssid': 'HomeNet', 'password': 'secret123'})
        assert response.status_code == 202
        data = response.get_json()
        assert data['state'] == 'pending'
        assert data['switch_delay_s'] == 5
        assert data['verify']['port'] == 443
        assert data['verify']['hostname'].endswith('.local')

    def test_join_conflict_409(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path)
        client.post('/api/settings/network/join',
                    json={'ssid': 'HomeNet', 'password': 'secret123'})
        response = client.post('/api/settings/network/join',
                               json={'ssid': 'OtherNet', 'password': 'secret123'})
        assert response.status_code == 409

    def test_result_reflects_join_outcome(self, mgr, tmp_path, nm):
        client = build_client(mgr, tmp_path)
        client.post('/api/settings/network/join',
                    json={'ssid': 'HomeNet', 'password': 'secret123'})
        CapturingTimer.fire_all()
        data = client.get('/api/settings/network/result').get_json()
        assert data['state'] == 'connected'
        assert data['previous'] == {'ssid': 'OWL-4b7d', 'mode': 'hotspot'}

    def test_cancel_during_switch_409(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path)
        mgr.state = 'switching'
        response = client.post('/api/settings/network/cancel', json={})
        assert response.status_code == 409


@pytest.mark.unit
class TestUserPassword:
    def test_short_password_400(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/password/user',
                               json={'password': 'short'})
        assert response.status_code == 400

    def test_helper_missing_503(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path)
        with patch('controller.standalone.settings_routes.os.path.exists',
                   return_value=False):
            response = client.post('/api/settings/password/user',
                                   json={'password': 'longenough1'})
        assert response.status_code == 503
        assert 'setup.sh' in response.get_json()['error']

    def test_success_pipes_password_on_stdin(self, mgr, tmp_path):
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout='',
                                                  stderr=''))
        client = build_client(mgr, tmp_path, runner=runner)
        with patch('controller.standalone.settings_routes.os.path.exists',
                   return_value=True):
            response = client.post('/api/settings/password/user',
                                   json={'password': 'longenough1'})
        assert response.status_code == 200
        argv = runner.call_args.args[0]
        assert argv == ['/usr/bin/sudo', '-n', PASSWORD_HELPER]
        assert runner.call_args.kwargs['input'] == 'longenough1\n'

    def test_password_never_logged(self, mgr, tmp_path, caplog):
        runner = MagicMock(return_value=MagicMock(returncode=1, stdout='',
                                                  stderr='chpasswd failed'))
        client = build_client(mgr, tmp_path, runner=runner)
        with caplog.at_level(logging.DEBUG):
            with patch('controller.standalone.settings_routes.os.path.exists',
                       return_value=True):
                client.post('/api/settings/password/user',
                            json={'password': 'sup3rsecretpw'})
        assert 'sup3rsecretpw' not in caplog.text

    def test_helper_failure_500(self, mgr, tmp_path):
        runner = MagicMock(return_value=MagicMock(returncode=1, stdout='',
                                                  stderr='chpasswd failed'))
        client = build_client(mgr, tmp_path, runner=runner)
        with patch('controller.standalone.settings_routes.os.path.exists',
                   return_value=True):
            response = client.post('/api/settings/password/user',
                                   json={'password': 'longenough1'})
        assert response.status_code == 500


@pytest.mark.unit
class TestHotspotPassword:
    def test_hotspot_mode_defers_rekey(self, mgr, tmp_path, nm):
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/password/hotspot',
                               json={'password': 'newhotspot1'})
        assert response.status_code == 202
        assert response.get_json()['applied_in_s'] == 5
        nm.set_hotspot_password.assert_not_called()
        CapturingTimer.fire_all()
        nm.set_hotspot_password.assert_called_once_with('newhotspot1')

    def test_client_mode_modifies_profile_only(self, mgr, tmp_path, nm):
        nm.status.return_value = {'mode': 'client', 'ssid': 'HomeNet',
                                  'ip': '192.168.0.9', 'hotspot_profile': 'OWL-4b7d'}
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/password/hotspot',
                               json={'password': 'newhotspot1'})
        assert response.status_code == 200
        # reapply=False: con up here would steal the radio from the client net
        nm.set_hotspot_password.assert_called_once_with('newhotspot1',
                                                        reapply=False)

    def test_short_password_400(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/password/hotspot',
                               json={'password': 'short'})
        assert response.status_code == 400


@pytest.mark.unit
class TestPower:
    def test_shutdown_via_mqtt_when_owl_active(self, mgr, tmp_path):
        mqtt = MagicMock()
        mqtt._send_command.return_value = {'success': True}
        client = build_client(mgr, tmp_path, mqtt=mqtt, owl_active=True)
        response = client.post('/api/system/shutdown', json={})
        assert response.status_code == 200
        assert response.get_json()['via'] == 'mqtt'
        mqtt._send_command.assert_called_once_with('shutdown')

    def test_mqtt_success_still_arms_direct_backstop(self, mgr, tmp_path):
        """Even a delivered MQTT command gets the delayed sudo backstop —
        owl.py's own sudo may fail silently; a second shutdown/reboot on a
        box already going down is a no-op."""
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout='',
                                                  stderr=''))
        mqtt = MagicMock()
        mqtt._send_command.return_value = {'success': True}
        client = build_client(mgr, tmp_path, mqtt=mqtt, owl_active=True,
                              runner=runner)
        response = client.post('/api/system/reboot', json={})
        assert response.get_json()['via'] == 'mqtt'
        assert CapturingTimer.pending          # backstop armed
        runner.assert_not_called()
        CapturingTimer.fire_all()
        argv = runner.call_args.args[0]
        assert argv[:2] == ['/usr/bin/sudo', '-n']
        assert 'reboot' in argv[2]

    def test_mqtt_returned_failure_falls_back_to_direct(self, mgr, tmp_path):
        """_send_command reports failure by RETURNING a success:false dict
        (it never raises) — the old code took that as delivered and the
        device never rebooted."""
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout='',
                                                  stderr=''))
        mqtt = MagicMock()
        mqtt._send_command.return_value = {
            'success': False, 'error': 'Not connected to MQTT broker'}
        client = build_client(mgr, tmp_path, mqtt=mqtt, owl_active=True,
                              runner=runner)
        response = client.post('/api/system/reboot', json={})
        assert response.get_json()['via'] == 'direct'
        CapturingTimer.fire_all()
        assert 'reboot' in runner.call_args.args[0][2]

    def test_shutdown_direct_when_owl_inactive(self, mgr, tmp_path):
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout='',
                                                  stderr=''))
        mqtt = MagicMock()
        client = build_client(mgr, tmp_path, mqtt=mqtt, owl_active=False,
                              runner=runner)
        response = client.post('/api/system/shutdown', json={})
        assert response.status_code == 200
        assert response.get_json()['via'] == 'direct'
        mqtt._send_command.assert_not_called()
        runner.assert_not_called()  # deferred so the response flushes first
        CapturingTimer.fire_all()
        argv = runner.call_args.args[0]
        assert argv[:2] == ['/usr/bin/sudo', '-n']
        assert argv[-1] == 'now'
        assert 'shutdown' in argv[2]

    def test_shutdown_direct_when_mqtt_down(self, mgr, tmp_path):
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout='',
                                                  stderr=''))
        client = build_client(mgr, tmp_path, mqtt=None, owl_active=True,
                              runner=runner)
        response = client.post('/api/system/shutdown', json={})
        assert response.get_json()['via'] == 'direct'

    def test_reboot_direct_has_no_now_argument(self, mgr, tmp_path):
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout='',
                                                  stderr=''))
        client = build_client(mgr, tmp_path, runner=runner)
        response = client.post('/api/system/reboot', json={})
        assert response.get_json()['via'] == 'direct'
        CapturingTimer.fire_all()
        argv = runner.call_args.args[0]
        assert 'reboot' in argv[2]
        assert argv[-1] != 'now'

    def test_mqtt_failure_falls_back_to_direct(self, mgr, tmp_path):
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout='',
                                                  stderr=''))
        mqtt = MagicMock()
        mqtt._send_command.side_effect = RuntimeError('broker gone')
        client = build_client(mgr, tmp_path, mqtt=mqtt, owl_active=True,
                              runner=runner)
        response = client.post('/api/system/reboot', json={})
        assert response.get_json()['via'] == 'direct'


@pytest.mark.unit
class TestTokenRecovery:
    """POST /api/settings/token: re-earn the device token by proving the
    hotspot password (the app's 403 self-heal after a delete/re-add or a
    token rotation). Deliberately not token-guarded."""

    PSK = 'paddock-psk-99'

    def _client(self, mgr, tmp_path, token=TOKEN, psk=PSK):
        mgr.nm.get_hotspot_password.return_value = psk
        return build_client(mgr, tmp_path, token=token)

    def test_correct_password_returns_token(self, mgr, tmp_path):
        client = self._client(mgr, tmp_path)
        response = client.post('/api/settings/token',
                               json={'hotspot_password': self.PSK})
        assert response.status_code == 200
        assert response.get_json()['device_token'] == TOKEN

    def test_wrong_password_403(self, mgr, tmp_path):
        client = self._client(mgr, tmp_path)
        response = client.post('/api/settings/token',
                               json={'hotspot_password': 'nope-nope-1'})
        assert response.status_code == 403

    def test_missing_password_400(self, mgr, tmp_path):
        client = self._client(mgr, tmp_path)
        response = client.post('/api/settings/token', json={})
        assert response.status_code == 400

    def test_shared_setup_psk_proves_nothing(self, mgr, tmp_path):
        # Units finished in Wi-Fi or controller mode before 3.30 keep the
        # password every unit shared, and the Wi-Fi fallback raises their
        # hotspot wherever they lose their network
        client = self._client(mgr, tmp_path, psk='owl-setup')
        response = client.post('/api/settings/token',
                               json={'hotspot_password': 'owl-setup'})
        assert response.status_code == 409
        assert response.get_json()['error'] == 'setup_password'
        assert 'device_token' not in response.get_json()

    def test_psk_unreadable_503(self, mgr, tmp_path):
        client = self._client(mgr, tmp_path, psk=None)
        response = client.post('/api/settings/token',
                               json={'hotspot_password': self.PSK})
        assert response.status_code == 503

    def test_a_unit_with_no_token_says_so(self, mgr, tmp_path):
        # 3.30: a correct password used to get {'device_token': None} here,
        # which the app read as a wrong password
        client = self._client(mgr, tmp_path, token=False)
        response = client.post('/api/settings/token',
                               json={'hotspot_password': self.PSK})
        assert response.status_code == 503
        assert response.get_json()['error'] == 'device_token_missing'
        assert 'device_token' not in response.get_json()

    def test_a_unit_with_no_token_still_checks_the_password_first(self, mgr, tmp_path):
        client = self._client(mgr, tmp_path, token=False)
        response = client.post('/api/settings/token',
                               json={'hotspot_password': 'nope-nope-1'})
        assert response.status_code == 403
        assert response.get_json().get('error') != 'device_token_missing'

    def test_lockout_after_repeated_failures(self, mgr, tmp_path):
        client = self._client(mgr, tmp_path)
        for _ in range(5):
            response = client.post('/api/settings/token',
                                   json={'hotspot_password': 'wrong-000'})
            assert response.status_code == 403
        response = client.post('/api/settings/token',
                               json={'hotspot_password': self.PSK})
        assert response.status_code == 429

    def test_success_resets_failure_count(self, mgr, tmp_path):
        client = self._client(mgr, tmp_path)
        for _ in range(4):
            client.post('/api/settings/token',
                        json={'hotspot_password': 'wrong-000'})
        assert client.post('/api/settings/token',
                           json={'hotspot_password': self.PSK}).status_code == 200
        # counter reset — four more wrong guesses don't lock
        for _ in range(4):
            response = client.post('/api/settings/token',
                                   json={'hotspot_password': 'wrong-000'})
            assert response.status_code == 403

    def test_old_mistakes_are_forgotten(self, mgr, tmp_path, monkeypatch):
        """Four wrong tries, then one typo long afterwards, is not five in a
        row: pairing stays open."""
        import controller.standalone.settings_routes as routes
        clock = [1000.0]
        monkeypatch.setattr(routes.time, 'time', lambda: clock[0])
        client = self._client(mgr, tmp_path)
        for _ in range(4):
            client.post('/api/settings/token', json={'hotspot_password': 'wrong-000'})
        clock[0] += routes.TOKEN_RECOVERY_FORGET_S + 1
        assert client.post('/api/settings/token',
                           json={'hotspot_password': 'wrong-000'}).status_code == 403
        assert client.post('/api/settings/token',
                           json={'hotspot_password': self.PSK}).status_code == 200

    def test_wrong_tries_close_together_still_lock(self, mgr, tmp_path, monkeypatch):
        import controller.standalone.settings_routes as routes
        clock = [1000.0]
        monkeypatch.setattr(routes.time, 'time', lambda: clock[0])
        client = self._client(mgr, tmp_path)
        for _ in range(5):
            clock[0] += 60
            client.post('/api/settings/token', json={'hotspot_password': 'wrong-000'})
        assert client.post('/api/settings/token',
                           json={'hotspot_password': self.PSK}).status_code == 429


@pytest.mark.unit
class TestStandaloneTokenGuards:
    """The two guards living in standalone.py itself (not the blueprint):
    /api/owl/restart and the token on downloads DELETE."""

    def test_restart_route_403_without_token(self, standalone_test_client):
        client, dashboard, tmp_dir = standalone_test_client
        dashboard.token_reader = lambda: TOKEN
        response = client.post('/api/owl/restart')
        assert response.status_code == 403

    def test_restart_route_runs_systemctl_with_token(self, standalone_test_client):
        """Fire-and-forget Popen: `systemctl restart` blocks until the unit
        is back up, so waiting on it produced false 500s mid-restart."""
        client, dashboard, tmp_dir = standalone_test_client
        dashboard.token_reader = lambda: TOKEN
        with patch('subprocess.Popen') as mock_popen, \
             patch('shutil.which', return_value='/usr/bin/systemctl'):
            response = client.post('/api/owl/restart', headers=HEADERS)
        assert response.status_code == 200
        argv = mock_popen.call_args[0][0]
        assert argv == ['sudo', '/usr/bin/systemctl', 'restart', 'owl.service']

    def test_restart_route_refused_on_a_unit_with_no_token(self, standalone_test_client):
        client, dashboard, tmp_dir = standalone_test_client
        dashboard.token_reader = lambda: None
        with patch('subprocess.Popen') as mock_popen:
            response = client.post('/api/owl/restart', headers=HEADERS)
        assert response.status_code == 403
        assert response.get_json()['error'] == 'device_token_missing'
        mock_popen.assert_not_called()

    def test_downloads_delete_403_without_token(self, standalone_test_client):
        client, dashboard, tmp_dir = standalone_test_client
        dashboard.token_reader = lambda: TOKEN
        response = client.delete('/api/downloads/session/20260101')
        assert response.status_code == 403


# ---------------------------------------------------------------------------
# 3.30: security event log, SSH switch, erase everything
# ---------------------------------------------------------------------------

from controller.standalone import settings_routes
from utils import security_log

HELPERS_INSTALLED = patch('controller.standalone.settings_routes.os.path.exists', return_value=True)
HELPERS_MISSING = patch('controller.standalone.settings_routes.os.path.exists', return_value=False)


@pytest.fixture
def events(tmp_path, monkeypatch):
    """The security log in a directory of its own; returns a reader."""
    monkeypatch.setenv('OWL_HOME', str(tmp_path / 'owl_home'))
    security_log._recent.clear()
    return lambda: [(e['event'], e['outcome']) for e in security_log.latest()]


def helper(returncode=0, stderr=''):
    return MagicMock(return_value=MagicMock(returncode=returncode, stdout='', stderr=stderr))


class TestSecurityLog:
    def test_a_wrong_token_is_written_down_once(self, mgr, tmp_path, events):
        client = build_client(mgr, tmp_path, token=TOKEN)
        response = client.post('/api/settings/ssh', json={'enabled': False},
                               headers={'X-Device-Token': 'not-the-token'})
        assert response.status_code == 403
        assert events() == [('device_token', 'refused')], \
            'the guard writes it; the route table must not write it again'
        entry = security_log.latest()[0]
        assert entry['reason'] == 'wrong' and entry['route'] == '/api/settings/ssh'
        assert 'not-the-token' not in str(entry) and TOKEN not in str(entry)

    def test_a_missing_token_says_missing(self, mgr, tmp_path, events):
        client = build_client(mgr, tmp_path, token=TOKEN)
        client.post('/api/settings/erase', json={'confirm': 'erase'})
        assert security_log.latest()[0]['reason'] == 'missing'

    def test_a_unit_with_no_token_says_so(self, mgr, tmp_path, events):
        client = build_client(mgr, tmp_path, token=False)
        client.post('/api/system/reboot', headers=HEADERS)
        assert security_log.latest()[0]['reason'] == 'no_token_on_unit'

    def test_a_password_change_is_an_event_without_the_password(self, mgr, tmp_path, events):
        client = build_client(mgr, tmp_path)
        assert client.post('/api/settings/password/hotspot',
                           json={'password': 'newhotspot1'}).status_code == 202
        assert events() == [('password_change', 'ok')]
        assert security_log.latest()[0]['which'] == 'hotspot'
        raw = ''.join(path.read_text() for path in security_log.log_files())
        assert 'newhotspot1' not in raw

    def test_a_refused_change_is_an_event_too(self, mgr, tmp_path, events):
        client = build_client(mgr, tmp_path)
        assert client.post('/api/settings/password/hotspot', json={'password': 'short'}).status_code == 400
        assert events() == [('password_change', 'failed')]

    def test_ordinary_requests_write_nothing(self, mgr, tmp_path, events):
        client = build_client(mgr, tmp_path)
        client.get('/api/settings/network/status')
        client.get('/api/settings/update/status')
        assert events() == []

    def test_the_app_reads_the_log_with_its_token(self, mgr, tmp_path, events):
        client = build_client(mgr, tmp_path, token=TOKEN)
        security_log.record('ssh_switch', 'ok', 'dashboard', state='off')
        security_log.record('erase', 'ok', 'system')
        assert client.get('/api/settings/security-log').status_code == 403
        response = client.get('/api/settings/security-log', headers=HEADERS)
        assert response.status_code == 200
        body = response.get_json()
        assert body['success'] is True
        # The refusal just above is in the log as well
        assert [e['event'] for e in body['entries']] == ['ssh_switch', 'erase', 'device_token']
        only = client.get('/api/settings/security-log?limit=1', headers=HEADERS).get_json()['entries']
        assert [e['event'] for e in only] == ['device_token']

    def test_a_log_that_cannot_be_written_does_not_break_the_route(self, mgr, tmp_path, monkeypatch):
        blocker = tmp_path / 'not_a_directory'
        blocker.write_text('x')
        monkeypatch.setenv('OWL_HOME', str(blocker))
        client = build_client(mgr, tmp_path)
        assert client.post('/api/settings/password/hotspot',
                           json={'password': 'newhotspot1'}).status_code == 202


class TestSshSwitch:
    @pytest.mark.parametrize('enabled, word', [(False, 'off'), (True, 'on')])
    def test_it_runs_the_root_helper_with_one_fixed_word(self, mgr, tmp_path, events, enabled, word):
        runner = helper()
        client = build_client(mgr, tmp_path, runner=runner)
        with HELPERS_INSTALLED:
            response = client.post('/api/settings/ssh', json={'enabled': enabled})
        assert response.status_code == 200
        assert response.get_json() == {'success': True, 'ssh_enabled': enabled}
        assert runner.call_args[0][0] == ['/usr/bin/sudo', '-n', '/usr/local/sbin/owl-ssh-switch', word]
        assert events() == [('ssh_switch', 'ok')]
        assert security_log.latest()[0]['state'] == word

    @pytest.mark.parametrize('body', [{}, {'enabled': 'off'}, {'enabled': 0}, {'enabled': None},
                                      {'enabled': 'off; reboot'}])
    def test_anything_but_true_or_false_is_refused(self, mgr, tmp_path, body):
        runner = helper()
        client = build_client(mgr, tmp_path, runner=runner)
        with HELPERS_INSTALLED:
            assert client.post('/api/settings/ssh', json=body).status_code == 400
        runner.assert_not_called()

    def test_a_unit_without_the_helper_says_how_to_install_it(self, mgr, tmp_path):
        """A unit that reached 3.30 by an update has no root-side helpers
        until the owner runs the script once."""
        runner = helper()
        client = build_client(mgr, tmp_path, runner=runner)
        with HELPERS_MISSING:
            response = client.post('/api/settings/ssh', json={'enabled': False})
        assert response.status_code == 503
        assert 'ce_hardening_setup.sh' in response.get_json()['error']
        runner.assert_not_called()

    def test_a_helper_that_fails_is_reported_not_claimed(self, mgr, tmp_path, events):
        client = build_client(mgr, tmp_path,
                              runner=helper(returncode=1, stderr='Unit ssh.service not found'))
        with HELPERS_INSTALLED:
            response = client.post('/api/settings/ssh', json={'enabled': False})
        assert response.status_code == 500
        assert events() == [('ssh_switch', 'failed')]

    def test_the_state_is_read_from_what_starts_at_boot(self, tmp_path, monkeypatch):
        unit_links = (str(tmp_path / 'multi-user.target.wants' / 'ssh.service'),
                      str(tmp_path / 'sockets.target.wants' / 'ssh.socket'))
        monkeypatch.setattr(settings_routes, 'SSH_ENABLED_LINKS', unit_links)
        monkeypatch.setattr(settings_routes.os.path, 'isdir', lambda path: True)
        monkeypatch.setattr(settings_routes.os.path, 'islink', lambda path: False)
        assert settings_routes.ssh_enabled() is False
        monkeypatch.setattr(settings_routes.os.path, 'islink', lambda path: path == unit_links[1])
        assert settings_routes.ssh_enabled() is True

    def test_the_state_is_unknown_off_a_unit(self, monkeypatch):
        monkeypatch.setattr(settings_routes.os.path, 'isdir', lambda path: False)
        assert settings_routes.ssh_enabled() is None


class TestEraseEverything:
    def test_it_asks_the_root_helper_and_says_the_unit_restarts(self, mgr, tmp_path, events):
        runner = helper()
        client = build_client(mgr, tmp_path, runner=runner)
        with HELPERS_INSTALLED:
            response = client.post('/api/settings/erase', json={'confirm': 'erase'})
        assert response.status_code == 202
        # armed: the unit has the first-setup service, so it comes back in setup
        assert response.get_json() == {'success': True, 'restarting_in_s': 3, 'armed': True}
        assert runner.call_args[0][0] == ['/usr/bin/sudo', '-n', '/usr/local/sbin/owl-erase', 'request']
        assert events() == [('erase', 'ok')]

    @pytest.mark.parametrize('body', [{}, {'confirm': ''}, {'confirm': 'yes'}, {'confirm': True},
                                      {'confirm': 'erase everything'}, {'confirmed': 'erase'}])
    def test_nothing_happens_without_the_typed_word(self, mgr, tmp_path, body):
        runner = helper()
        client = build_client(mgr, tmp_path, runner=runner)
        with HELPERS_INSTALLED:
            response = client.post('/api/settings/erase', json=body)
        assert response.status_code == 400
        assert response.get_json()['code'] == 'confirm_needed'
        runner.assert_not_called()

    @pytest.mark.parametrize('typed', ['erase', 'Erase', ' ERASE '])
    def test_the_word_is_not_fussy_about_case_or_spaces(self, mgr, tmp_path, typed):
        """A phone keyboard capitalises the first letter."""
        client = build_client(mgr, tmp_path, runner=helper())
        with HELPERS_INSTALLED:
            assert client.post('/api/settings/erase', json={'confirm': typed}).status_code == 202

    def test_a_unit_that_could_not_be_reached_afterwards_is_not_erased(self, mgr, tmp_path, events):
        """The helper refuses (exit 3) when there is no setup hotspot and no
        cable: the answer says what to do, and that nothing changed."""
        client = build_client(mgr, tmp_path, runner=helper(returncode=3, stderr='no_way_back'))
        with HELPERS_INSTALLED:
            response = client.post('/api/settings/erase', json={'confirm': 'erase'})
        assert response.status_code == 409
        body = response.get_json()
        assert body['code'] == 'no_way_back'
        assert body['error'] == 'No hotspot and no cable. Connect a cable, try again'
        assert events() == [('erase', 'refused')]

    def test_a_helper_that_fails_changes_nothing_and_says_so(self, mgr, tmp_path):
        client = build_client(mgr, tmp_path,
                              runner=helper(returncode=1, stderr='could not leave the erase marker'))
        with HELPERS_INSTALLED:
            response = client.post('/api/settings/erase', json={'confirm': 'erase'})
        assert response.status_code == 500
        assert response.get_json()['code'] == 'erase_failed'

    def test_a_unit_without_the_helper_says_how_to_install_it(self, mgr, tmp_path):
        runner = helper()
        client = build_client(mgr, tmp_path, runner=runner)
        with HELPERS_MISSING:
            response = client.post('/api/settings/erase', json={'confirm': 'erase'})
        assert response.status_code == 503
        assert 'ce_hardening_setup.sh' in response.get_json()['error']
        runner.assert_not_called()

    def test_it_needs_the_device_token(self, mgr, tmp_path):
        runner = helper()
        client = build_client(mgr, tmp_path, token=TOKEN, runner=runner)
        with HELPERS_INSTALLED:
            assert client.post('/api/settings/erase', json={'confirm': 'erase'}).status_code == 403
        runner.assert_not_called()


class TestOsUpdateRoutes:
    """3.30: the app shows what installs at the next start and offers
    "Not next time" once."""

    @pytest.fixture
    def waiting(self, tmp_path, monkeypatch):
        state = tmp_path / 'os-updates.json'
        monkeypatch.setattr(settings_routes.software_update, 'OS_UPDATES_STATE', str(state))
        return state

    def test_a_self_built_owl_says_there_is_nothing(self, mgr, tmp_path, waiting):
        client = build_client(mgr, tmp_path, token=TOKEN)
        body = client.get('/api/settings/os-updates').get_json()
        assert body == {'success': True, 'available': False, 'pending': 0,
                        'can_postpone': False, 'skip_next': False}

    def test_the_count_is_readable_without_a_token(self, mgr, tmp_path, waiting):
        """Like the software version: it is shown before the app has paired."""
        waiting.write_text('{"pending": 4, "can_postpone": true}')
        client = build_client(mgr, tmp_path, token=TOKEN)
        body = client.get('/api/settings/os-updates').get_json()
        assert body['pending'] == 4 and body['can_postpone'] is True

    def test_postponing_needs_the_token_and_writes_the_skip_file(self, mgr, tmp_path, waiting, events):
        waiting.write_text('{"pending": 4, "can_postpone": true}')
        client = build_client(mgr, tmp_path, token=TOKEN)
        assert client.post('/api/settings/os-updates/postpone').status_code == 403
        assert not (tmp_path / '.os_update_skip').exists()
        response = client.post('/api/settings/os-updates/postpone', headers=HEADERS)
        assert response.status_code == 200
        assert response.get_json()['skip_next'] is True
        assert (tmp_path / '.os_update_skip').is_file(), 'beside the update status file'
        assert ('os_update_postpone', 'ok') in events()

    def test_a_second_postponement_is_refused_with_the_reason(self, mgr, tmp_path, waiting):
        waiting.write_text('{"pending": 4, "can_postpone": false}')
        client = build_client(mgr, tmp_path)
        response = client.post('/api/settings/os-updates/postpone')
        assert response.status_code == 409
        body = response.get_json()
        assert body['code'] == 'cannot_postpone'
        assert body['error'] == 'Nothing to postpone'


class TestUpdateNotes:
    """3.30: what an update would install, shown by the app before the
    owner confirms. Read-only, but behind the pairing like the rest of the
    maintenance routes."""

    TARGET = {'ref': 'v3.31.0', 'version': '3.31.0', 'notes': 'Faster start.', 'security': '- A fix'}

    def test_the_latest_release_by_default(self, tmp_path):
        client = build_client(MagicMock(), tmp_path, token='tok')
        with patch('utils.software_update.update_target', return_value=dict(self.TARGET)) as target:
            resp = client.get('/api/settings/update/notes', headers={'X-Device-Token': 'tok'})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['success'] is True
        assert (data['ref'], data['version']) == ('v3.31.0', '3.31.0')
        assert (data['notes'], data['security']) == ('Faster start.', '- A fix')
        assert 'installed' in data
        assert target.call_args[0][0] == 'latest'

    def test_a_named_ref(self, tmp_path):
        client = build_client(MagicMock(), tmp_path, token='tok')
        with patch('utils.software_update.update_target', return_value=dict(self.TARGET)) as target:
            client.get('/api/settings/update/notes?ref=field-test', headers={'X-Device-Token': 'tok'})
        assert target.call_args[0][0] == 'field-test'

    @pytest.mark.parametrize('ref', ['../../etc/passwd', 'a b', '-rf', 'x;reboot'])
    def test_a_bad_ref_never_reaches_git(self, tmp_path, ref):
        client = build_client(MagicMock(), tmp_path, token='tok')
        with patch('utils.software_update.update_target') as target:
            resp = client.get('/api/settings/update/notes', query_string={'ref': ref},
                              headers={'X-Device-Token': 'tok'})
        assert resp.status_code == 400
        assert resp.get_json()['code'] == 'invalid_ref'
        target.assert_not_called()

    def test_a_release_that_cannot_be_found_says_so(self, tmp_path):
        """Offline with nothing fetched, or a ref that does not exist: the
        app can still offer the update, just without notes."""
        client = build_client(MagicMock(), tmp_path, token='tok')
        with patch('utils.software_update.update_target', return_value=None):
            resp = client.get('/api/settings/update/notes', headers={'X-Device-Token': 'tok'})
        assert resp.status_code == 404
        data = resp.get_json()
        assert data['code'] == 'not_found'
        assert data['error'] == 'Release not found. Check the OWL is online'

    def test_it_needs_the_pairing(self, tmp_path):
        client = build_client(MagicMock(), tmp_path, token='tok')
        with patch('utils.software_update.update_target') as target:
            assert client.get('/api/settings/update/notes').status_code == 403
            assert client.get('/api/settings/update/notes',
                              headers={'X-Device-Token': 'wrong'}).status_code == 403
        target.assert_not_called()

    def test_reading_the_notes_changes_nothing(self, tmp_path):
        """It is a GET: it must not start an update or write a status file."""
        popen = MagicMock()
        client = build_client(MagicMock(), tmp_path, token='tok', popen=popen)
        with patch('utils.software_update.update_target', return_value=dict(self.TARGET)):
            client.get('/api/settings/update/notes', headers={'X-Device-Token': 'tok'})
        popen.assert_not_called()
        assert not (tmp_path / '.update_status.json').exists()


class TestEraseDuringAnUpdate:

    def test_erase_is_refused_while_an_update_is_part_way(self, mgr, tmp_path, events):
        """The helper refuses (exit 4): a roll-back would undo the erase."""
        client = build_client(mgr, tmp_path, runner=helper(returncode=4, stderr='update_in_progress'))
        with HELPERS_INSTALLED:
            response = client.post('/api/settings/erase', json={'confirm': 'erase'})
        assert response.status_code == 409
        body = response.get_json()
        assert body['code'] == 'update_in_progress'
        assert body['error'] == 'Update in progress, try again later'
        assert events() == [('erase', 'refused')]
