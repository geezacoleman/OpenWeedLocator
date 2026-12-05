"""
Unit tests for utils/network_manager.py (nmcli wrapper).

No real nmcli is ever invoked: a FakeRunner records every argv and
returns canned CompletedProcess results, so these tests run anywhere
(including Windows CI).
"""

import subprocess
from unittest.mock import patch

import pytest

from utils.network_manager import (
    NetworkManager,
    NetworkManagerError,
    classify_nmcli_error,
    _split_terse,
    CLIENT_CONNECTION_PRIORITY,
)


class FakeRunner:
    """Records nmcli argv calls; replies from a queue or a matcher map."""

    def __init__(self):
        self.calls = []
        self.responses = []          # FIFO queue of CompletedProcess
        self.matchers = []           # (predicate, CompletedProcess) pairs
        self.default = subprocess.CompletedProcess([], 0, stdout='', stderr='')

    def queue(self, stdout='', returncode=0, stderr=''):
        self.responses.append(
            subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr))

    def when(self, predicate, stdout='', returncode=0, stderr=''):
        self.matchers.append(
            (predicate,
             subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)))

    def __call__(self, argv, timeout=30):
        self.calls.append(argv)
        for predicate, response in self.matchers:
            if predicate(argv):
                return response
        if self.responses:
            return self.responses.pop(0)
        return self.default

    def argv_history(self):
        return [' '.join(call) for call in self.calls]


@pytest.fixture
def runner():
    return FakeRunner()


@pytest.fixture
def manager(runner):
    return NetworkManager(runner=runner)


@pytest.mark.unit
class TestTerseParsing:
    def test_plain_fields(self):
        assert _split_terse('MyNet:78:WPA2') == ['MyNet', '78', 'WPA2']

    def test_escaped_colon_in_ssid(self):
        assert _split_terse('Cafe\\: Free:55:WPA2') == ['Cafe: Free', '55', 'WPA2']

    def test_escaped_backslash(self):
        assert _split_terse('A\\\\B:10:WPA2') == ['A\\B', '10', 'WPA2']

    def test_empty_fields(self):
        assert _split_terse(':42:') == ['', '42', '']


@pytest.mark.unit
class TestErrorClassification:
    def test_auth_failure(self):
        assert classify_nmcli_error(
            'Error: Connection activation failed: Secrets were required, '
            'but not provided.') == 'auth'

    def test_not_found(self):
        assert classify_nmcli_error('Error: No network with SSID Foo') == 'not_found'

    def test_timeout(self):
        assert classify_nmcli_error('Error: Timeout expired') == 'timeout'

    def test_generic(self):
        assert classify_nmcli_error('Error: something else') == 'error'

    def test_none_stderr(self):
        assert classify_nmcli_error(None) == 'error'


@pytest.mark.unit
class TestScan:
    def test_parses_and_sorts_by_signal(self, manager, runner):
        runner.queue(stdout='HomeNet:55:WPA2\nShed:90:WPA1 WPA2\n')
        networks = manager.scan()
        assert networks == [
            {'ssid': 'Shed', 'signal': 90, 'security': 'WPA1 WPA2'},
            {'ssid': 'HomeNet', 'signal': 55, 'security': 'WPA2'},
        ]

    def test_dedupes_keeping_strongest(self, manager, runner):
        runner.queue(stdout='HomeNet:55:WPA2\nHomeNet:80:WPA2\n')
        networks = manager.scan()
        assert len(networks) == 1
        assert networks[0]['signal'] == 80

    def test_drops_hidden_ssids(self, manager, runner):
        runner.queue(stdout=':70:WPA2\nVisible:60:WPA2\n')
        networks = manager.scan()
        assert [n['ssid'] for n in networks] == ['Visible']

    def test_open_network_security_label(self, manager, runner):
        runner.queue(stdout='OpenNet:40:\n')
        assert manager.scan()[0]['security'] == 'open'

    def test_escaped_colon_ssid(self, manager, runner):
        runner.queue(stdout='Cafe\\: Free:55:WPA2\n')
        assert manager.scan()[0]['ssid'] == 'Cafe: Free'

    def test_rescan_flag_mapping(self, manager, runner):
        runner.queue(stdout='')
        manager.scan(rescan=True)
        assert runner.calls[0][-2:] == ['--rescan', 'yes']

        runner.queue(stdout='')
        manager.scan(rescan=False)
        assert runner.calls[1][-2:] == ['--rescan', 'no']

    def test_scan_failure_raises(self, manager, runner):
        runner.queue(returncode=1, stderr='Error: device busy')
        with pytest.raises(NetworkManagerError):
            manager.scan()


@pytest.mark.unit
class TestHotspotDetection:
    def _wire_hotspot(self, runner, name='OWL-4'):
        runner.when(lambda a: a[-2:] == ['con', 'show'] and '-t' in a,
                    stdout=f'{name}:802-11-wireless\npreconfigured:802-11-wireless\n'
                           'Wired connection 1:802-3-ethernet\n')
        runner.when(lambda a: '802-11-wireless.mode' in a and a[-1] == name,
                    stdout='802-11-wireless.mode:ap\n')
        runner.when(lambda a: '802-11-wireless.mode' in a and a[-1] == 'preconfigured',
                    stdout='802-11-wireless.mode:infrastructure\n')

    def test_finds_ap_mode_connection(self, manager, runner):
        self._wire_hotspot(runner)
        assert manager.get_hotspot_connection() == 'OWL-4'

    def test_result_is_cached(self, manager, runner):
        self._wire_hotspot(runner)
        manager.get_hotspot_connection()
        first_call_count = len(runner.calls)
        manager.get_hotspot_connection()
        assert len(runner.calls) == first_call_count

    def test_returns_none_when_no_ap(self, manager, runner):
        runner.when(lambda a: a[-2:] == ['con', 'show'] and '-t' in a,
                    stdout='preconfigured:802-11-wireless\n')
        runner.when(lambda a: '802-11-wireless.mode' in a,
                    stdout='802-11-wireless.mode:infrastructure\n')
        assert manager.get_hotspot_connection() is None

    def test_hotspot_up_without_profile_raises(self, manager, runner):
        runner.when(lambda a: a[-2:] == ['con', 'show'] and '-t' in a, stdout='')
        with pytest.raises(NetworkManagerError):
            manager.hotspot_up()


@pytest.mark.unit
class TestHotspotUpDown:
    @pytest.fixture
    def hotspot_manager(self, runner):
        manager = NetworkManager(runner=runner)
        manager._hotspot_name = 'OWL-4'
        return manager

    def test_up_issues_con_up(self, hotspot_manager, runner):
        hotspot_manager.hotspot_up()
        assert runner.calls[-1] == ['nmcli', 'con', 'up', 'OWL-4']

    def test_down_issues_con_down(self, hotspot_manager, runner):
        hotspot_manager.hotspot_down()
        assert runner.calls[-1] == ['nmcli', 'con', 'down', 'OWL-4']

    def test_down_tolerates_inactive(self, hotspot_manager, runner):
        runner.queue(returncode=10, stderr="Error: 'OWL-4' is not an active connection.")
        hotspot_manager.hotspot_down()  # must not raise

    def test_explicit_name_overrides_lookup(self, hotspot_manager, runner):
        hotspot_manager.hotspot_up(name='OWL-CUSTOM')
        assert runner.calls[-1] == ['nmcli', 'con', 'up', 'OWL-CUSTOM']


@pytest.mark.unit
class TestAddWifiConnection:
    def test_full_command_sequence(self, manager, runner):
        manager.add_wifi_connection('HomeNet', 'secret123')
        history = runner.argv_history()
        assert history[0] == 'nmcli con delete HomeNet'
        assert history[1] == ('nmcli con add type wifi ifname wlan0 '
                              'con-name HomeNet ssid HomeNet')
        assert history[2] == ('nmcli con modify HomeNet wifi-sec.key-mgmt wpa-psk '
                              'wifi-sec.psk secret123')
        assert history[3] == ('nmcli con modify HomeNet connection.autoconnect yes '
                              f'connection.autoconnect-priority {CLIENT_CONNECTION_PRIORITY}')

    def test_open_network_skips_security(self, manager, runner):
        manager.add_wifi_connection('OpenNet', password=None)
        assert not any('wifi-sec' in call for call in runner.argv_history())

    def test_custom_priority(self, manager, runner):
        manager.add_wifi_connection('HomeNet', 'secret123', priority=50)
        assert 'connection.autoconnect-priority 50' in runner.argv_history()[-1]


@pytest.mark.unit
class TestStaticIpConnection:
    def test_static_ip_adds_manual_ipv4_modify(self, manager, runner):
        manager.add_wifi_connection('RigNet', 'secret123',
                                    static_ip='192.168.1.13',
                                    gateway='192.168.1.1')
        history = runner.argv_history()
        assert ('nmcli con modify RigNet ipv4.addresses 192.168.1.13/24 '
                'ipv4.gateway 192.168.1.1 ipv4.dns 192.168.1.1 '
                'ipv4.method manual') in history

    def test_dns_defaults_to_gateway_and_is_overridable(self, manager, runner):
        manager.add_wifi_connection('RigNet', 'secret123',
                                    static_ip='192.168.1.13',
                                    gateway='192.168.1.1', dns='8.8.8.8')
        assert any('ipv4.dns 8.8.8.8' in call for call in runner.argv_history())

    def test_custom_prefix(self, manager, runner):
        manager.add_wifi_connection('RigNet', 'secret123',
                                    static_ip='10.0.0.13', gateway='10.0.0.1',
                                    prefix=16)
        assert any('ipv4.addresses 10.0.0.13/16' in call
                   for call in runner.argv_history())

    def test_static_without_gateway_raises(self, manager):
        with pytest.raises(NetworkManagerError):
            manager.add_wifi_connection('RigNet', 'secret123',
                                        static_ip='192.168.1.13')

    def test_no_static_args_keeps_dhcp_behavior(self, manager, runner):
        manager.add_wifi_connection('HomeNet', 'secret123')
        assert not any('ipv4.method' in call for call in runner.argv_history())


@pytest.mark.unit
class TestSetHostname:
    def _runner(self, returncode=0, stderr=''):
        calls = []

        def run(argv, timeout=15):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, returncode, stdout='',
                                               stderr=stderr)
        run.calls = calls
        return run

    def test_full_sequence(self, tmp_path):
        hosts = tmp_path / 'hosts'
        hosts.write_text('127.0.0.1\tlocalhost\n127.0.1.1\towl-1\n'
                         '192.168.1.2\tcontroller\n')
        runner = self._runner()
        NetworkManager.set_hostname('owl-3', runner, hosts_path=str(hosts))
        assert runner.calls[0] == ['hostnamectl', 'set-hostname', 'owl-3']
        assert runner.calls[1] == ['systemctl', 'restart', 'avahi-daemon']
        content = hosts.read_text()
        assert '127.0.1.1\towl-3' in content
        assert 'owl-1' not in content
        assert '192.168.1.2\tcontroller' in content  # unrelated lines kept

    def test_invalid_hostname_rejected(self):
        runner = self._runner()
        for bad in ('Owl_3!', '-owl', 'owl 3', ''):
            with pytest.raises(NetworkManagerError):
                NetworkManager.set_hostname(bad, runner)
        assert runner.calls == []  # nothing executed

    def test_hostnamectl_failure_raises(self, tmp_path):
        runner = self._runner(returncode=1, stderr='not permitted')
        with pytest.raises(NetworkManagerError):
            NetworkManager.set_hostname('owl-3', runner,
                                        hosts_path=str(tmp_path / 'hosts'))


@pytest.mark.unit
class TestActivateConnection:
    def test_success_returns_true(self, manager, runner):
        runner.queue(returncode=0)
        assert manager.activate_connection('HomeNet') is True
        assert runner.calls[0][:4] == ['nmcli', '--wait', '45', 'con']

    def test_failure_returns_false_and_classifies(self, manager, runner):
        runner.queue(returncode=4,
                     stderr='Error: Connection activation failed: Secrets were '
                            'required, but not provided.')
        assert manager.activate_connection('HomeNet') is False
        assert manager.last_error == 'auth'

    def test_custom_timeout_propagates(self, manager, runner):
        runner.queue(returncode=0)
        manager.activate_connection('HomeNet', timeout=90)
        assert runner.calls[0][1:3] == ['--wait', '90']


@pytest.mark.unit
class TestConnectionState:
    def test_activated(self, manager, runner):
        runner.queue(stdout='GENERAL.STATE:activated\n')
        assert manager.connection_state('HomeNet') == 'activated'

    def test_inactive_profile(self, manager, runner):
        runner.queue(stdout='')  # profile exists, no GENERAL section
        assert manager.connection_state('HomeNet') == 'inactive'

    def test_missing_profile(self, manager, runner):
        runner.queue(returncode=10, stderr='Error: unknown connection')
        assert manager.connection_state('Nope') == 'missing'


@pytest.mark.unit
class TestDeviceState:
    def test_argv_and_activated_hotspot(self, manager, runner):
        runner.queue(stdout='GENERAL.STATE:100 (connected)\nGENERAL.CONNECTION:OWL-4b7d\n')
        assert manager.device_state() == (100, 'OWL-4b7d')
        assert runner.calls[-1] == ['nmcli', '-t', '-f', 'GENERAL.STATE,GENERAL.CONNECTION',
                                    'dev', 'show', 'wlan0']

    def test_no_connection(self, manager, runner):
        runner.queue(stdout='GENERAL.STATE:30 (disconnected)\nGENERAL.CONNECTION:--\n')
        assert manager.device_state() == (30, None)

    def test_nmcli_failure(self, manager, runner):
        runner.queue(returncode=10, stderr='Error: Device not found')
        assert manager.device_state() == (0, None)


@pytest.mark.unit
class TestWifiProfiles:
    def test_wireless_only_with_escaped_names(self, manager, runner):
        runner.queue(stdout='OWL-4b7d:802-11-wireless:yes:10\n'
                            'Wired:802-3-ethernet:yes:0\n'
                            'Rig\\:2:802-11-wireless:yes:200\n'
                            'owl-phone-internet:802-11-wireless:no:200\n'
                            'odd:802-11-wireless:yes:x\n')
        assert manager.wifi_profiles() == [
            {'name': 'OWL-4b7d', 'autoconnect': True, 'priority': 10},
            {'name': 'Rig:2', 'autoconnect': True, 'priority': 200},
            {'name': 'owl-phone-internet', 'autoconnect': False, 'priority': 200},
            {'name': 'odd', 'autoconnect': True, 'priority': 0},
        ]


@pytest.mark.unit
class TestAllowHotspotAutoconnect:
    def test_modify_only(self, manager, runner):
        manager._hotspot_name = 'OWL-4'
        manager.allow_hotspot_autoconnect()
        assert runner.argv_history() == ['nmcli con modify OWL-4 connection.autoconnect yes']

    def test_no_hotspot_profile_no_call(self, manager, runner):
        runner.when(lambda a: a[-2:] == ['con', 'show'], stdout='')
        manager.allow_hotspot_autoconnect()
        assert not any('modify' in call for call in runner.argv_history())


@pytest.mark.unit
class TestHotspotPassword:
    def test_rejects_short_password(self, manager):
        with pytest.raises(NetworkManagerError):
            manager.set_hotspot_password('short')

    def test_modify_and_reapply(self, manager, runner):
        manager._hotspot_name = 'OWL-4'
        manager.set_hotspot_password('newpassword')
        history = runner.argv_history()
        assert 'nmcli con modify OWL-4 wifi-sec.psk newpassword' in history
        assert history[-1] == 'nmcli con up OWL-4'


@pytest.mark.unit
class TestHotspotRadioSettings:
    @staticmethod
    def _profile(runner, band='bg', channel='0', powersave='0 (default)', pmf='0 (default)',
                 priority='0'):
        runner.when(lambda a: 'con' in a and 'show' in a and '802-11-wireless.band' in ' '.join(a),
                    stdout=f'802-11-wireless.band:{band}\n'
                           f'802-11-wireless.channel:{channel}\n'
                           f'802-11-wireless.powersave:{powersave}\n'
                           f'802-11-wireless-security.pmf:{pmf}\n'
                           f'connection.autoconnect-priority:{priority}\n')

    def test_old_profile_gets_all_four(self, manager, runner):
        manager._hotspot_name = 'OWL-9390'
        self._profile(runner)
        assert manager.ensure_hotspot_radio_settings() is True
        assert runner.argv_history()[-1] == (
            'nmcli con modify OWL-9390 802-11-wireless-security.pmf 1 '
            '802-11-wireless.powersave 2 802-11-wireless.channel 6 '
            'connection.autoconnect-priority 10')

    def test_default_spelled_as_word_is_still_default(self, manager, runner):
        manager._hotspot_name = 'OWL-9390'
        self._profile(runner, powersave='default', pmf='default')
        assert manager.ensure_hotspot_radio_settings() is True

    def test_already_fixed_profile_is_not_touched(self, manager, runner):
        manager._hotspot_name = 'OWL-9390'
        self._profile(runner, channel='6', powersave='2', pmf='1', priority='10')
        assert manager.ensure_hotspot_radio_settings() is False
        assert not any('modify' in call for call in runner.argv_history())

    def test_hand_set_channel_and_pmf_survive(self, manager, runner):
        manager._hotspot_name = 'OWL-9390'
        self._profile(runner, channel='11', pmf='3', priority='50')
        manager.ensure_hotspot_radio_settings()
        modify = runner.argv_history()[-1]
        assert modify == 'nmcli con modify OWL-9390 802-11-wireless.powersave 2'

    def test_5ghz_profile_gets_no_channel(self, manager, runner):
        manager._hotspot_name = 'OWL-9390'
        self._profile(runner, band='a')
        manager.ensure_hotspot_radio_settings()
        assert 'channel' not in runner.argv_history()[-1]

    def test_never_reactivates_the_hotspot(self, manager, runner):
        manager._hotspot_name = 'OWL-9390'
        self._profile(runner)
        manager.ensure_hotspot_radio_settings()
        assert not any(' up ' in f' {call} ' for call in runner.argv_history())

    def test_no_hotspot_profile_is_a_no_op(self, manager, runner):
        runner.when(lambda a: a[-2:] == ['con', 'show'], stdout='')
        assert manager.ensure_hotspot_radio_settings() is False
        assert not any('modify' in call for call in runner.argv_history())

    def test_nmcli_failure_raises(self, manager, runner):
        manager._hotspot_name = 'OWL-9390'
        runner.when(lambda a: 'show' in a, returncode=4, stderr='Error: permission denied')
        with pytest.raises(NetworkManagerError):
            manager.ensure_hotspot_radio_settings()


@pytest.mark.unit
class TestStatus:
    def test_hotspot_mode(self, manager, runner):
        manager._hotspot_name = 'OWL-4'
        runner.when(lambda a: '--active' in a,
                    stdout='OWL-4:802-11-wireless:wlan0\n')
        runner.when(lambda a: 'IP4.ADDRESS' in a,
                    stdout='IP4.ADDRESS[1]:10.42.0.1/24\n')
        status = manager.status()
        assert status['mode'] == 'hotspot'
        assert status['ssid'] == 'OWL-4'
        assert status['ip'] == '10.42.0.1'

    def test_client_mode(self, manager, runner):
        manager._hotspot_name = 'OWL-4'
        runner.when(lambda a: '--active' in a,
                    stdout='HomeNet:802-11-wireless:wlan0\n')
        runner.when(lambda a: 'IP4.ADDRESS' in a,
                    stdout='IP4.ADDRESS[1]:192.168.1.57/24\n')
        status = manager.status()
        assert status['mode'] == 'client'
        assert status['ssid'] == 'HomeNet'
        assert status['ip'] == '192.168.1.57'

    def test_no_network(self, manager, runner):
        manager._hotspot_name = 'OWL-4'
        runner.when(lambda a: '--active' in a, stdout='')
        runner.when(lambda a: 'IP4.ADDRESS' in a, returncode=10, stderr='no device')
        status = manager.status()
        assert status['mode'] == 'none'
        assert status['ip'] is None


@pytest.mark.unit
class TestGateway:
    def test_argv_and_value(self, manager, runner):
        runner.queue(stdout='IP4.GATEWAY:10.134.76.213\n')
        assert manager.get_gateway4() == '10.134.76.213'
        assert runner.argv_history() == [
            f'nmcli -t -f IP4.GATEWAY dev show {manager.interface}']

    def test_explicit_device(self, manager, runner):
        runner.queue(stdout='IP4.GATEWAY:10.0.0.1\n')
        assert manager.get_gateway4('wlan1') == '10.0.0.1'
        assert runner.calls[0][-1] == 'wlan1'

    def test_empty_value(self, manager, runner):
        runner.queue(stdout='IP4.GATEWAY:\n')
        assert manager.get_gateway4() is None

    def test_dashes(self, manager, runner):
        runner.queue(stdout='IP4.GATEWAY:--\n')
        assert manager.get_gateway4() is None

    def test_nonzero_return(self, manager, runner):
        runner.queue(returncode=10, stderr='Error: Device not found')
        assert manager.get_gateway4() is None


@pytest.mark.unit
class TestPlatformSupport:
    def test_not_supported_on_windows(self):
        with patch('utils.network_manager.platform.system', return_value='Windows'):
            assert NetworkManager.is_supported() is False

    def test_not_supported_without_nmcli(self):
        with patch('utils.network_manager.platform.system', return_value='Linux'), \
                patch('utils.network_manager.shutil.which', return_value=None):
            assert NetworkManager.is_supported() is False

    def test_unsupported_platform_raises_without_runner(self):
        manager = NetworkManager()  # no injected runner
        with patch.object(NetworkManager, 'is_supported', return_value=False):
            with pytest.raises(NetworkManagerError):
                manager.scan()

    def test_timeout_expired_maps_to_error(self, manager, runner):
        def boom(argv, timeout=30):
            raise subprocess.TimeoutExpired(argv, timeout)
        manager._runner = boom
        with pytest.raises(NetworkManagerError) as excinfo:
            manager.scan()
        assert excinfo.value.kind == 'timeout'


@pytest.mark.unit
def test_setup_sh_hotspot_priority_matches_the_constant():
    from pathlib import Path
    from utils.network_manager import HOTSPOT_AUTOCONNECT_PRIORITY
    setup = (Path(__file__).resolve().parents[2] / 'controller' / 'shared'
             / 'setup.sh').read_text(encoding='utf-8')
    assert f'connection.autoconnect-priority {HOTSPOT_AUTOCONNECT_PRIORITY}' in setup


@pytest.fixture
def factory_manager(runner):
    """The manager on a factory unit: 2.4 GHz only (3.30)."""
    return NetworkManager(runner=runner, only_24ghz=True)


@pytest.mark.unit
class TestOnly24GHz:
    """A factory unit's one transmitter is 2.4 GHz Wi-Fi. A self-built OWL
    keeps both bands: every test above runs with the limit off."""

    def test_the_kind_of_unit_decides(self, runner, monkeypatch, tmp_path):
        marker = tmp_path / 'factory'
        monkeypatch.setenv('OWL_FACTORY_MARKER', str(marker))
        assert NetworkManager(runner=runner).only_24ghz is False
        marker.write_text('')
        assert NetworkManager(runner=runner).only_24ghz is True

    def test_a_self_built_owl_scans_and_joins_as_before(self, manager, runner):
        runner.queue(stdout='Shed:90:WPA2\n')
        manager.scan()
        manager.add_wifi_connection('Shed', 'secret123')
        history = runner.argv_history()
        assert history[0] == 'nmcli -t -f SSID,SIGNAL,SECURITY dev wifi list --rescan no'
        assert not any('802-11-wireless.band' in call for call in history)
        assert manager.pin_client_profiles_to_24ghz() == []

    def test_scan_leaves_out_5ghz_networks(self, factory_manager, runner):
        runner.queue(stdout='Shed:90:WPA2:2437 MHz\nOffice5G:95:WPA2:5180 MHz\n')
        assert [n['ssid'] for n in factory_manager.scan()] == ['Shed']
        assert runner.calls[0][3] == 'SSID,SIGNAL,SECURITY,FREQ'

    def test_a_dual_band_network_shows_its_24ghz_signal(self, factory_manager, runner):
        runner.queue(stdout='Farm:95:WPA2:5180 MHz\nFarm:60:WPA2:2412 MHz\n')
        assert factory_manager.scan() == [{'ssid': 'Farm', 'signal': 60, 'security': 'WPA2'}]

    def test_a_row_with_no_frequency_is_kept(self, factory_manager, runner):
        runner.queue(stdout='Shed:90:WPA2\nBarn:70:WPA2:\n')
        assert [n['ssid'] for n in factory_manager.scan()] == ['Shed', 'Barn']

    def test_a_new_profile_is_pinned_to_24ghz(self, factory_manager, runner):
        factory_manager.add_wifi_connection('Shed', 'secret123')
        assert runner.argv_history()[1] == ('nmcli con add type wifi ifname wlan0 con-name Shed '
                                           'ssid Shed 802-11-wireless.band bg')

    def test_a_failed_join_to_a_5ghz_only_network_says_why(self, factory_manager, runner):
        factory_manager.add_wifi_connection('Office5G', 'secret123', con_name='owl-phone-internet')
        runner.when(lambda argv: 'up' in argv, returncode=4, stderr='Error: Timeout expired')
        runner.when(lambda argv: 'SSID,FREQ' in argv,
                    stdout='Office5G:5180 MHz\nOffice5G:5500 MHz\nShed:2437 MHz\n')
        assert factory_manager.activate_connection('owl-phone-internet') is False
        assert factory_manager.last_error == 'wifi_5ghz_only'

    @pytest.mark.parametrize('visible', [
        'Farm:5180 MHz\nFarm:2412 MHz\n',      # dual band: the failure is something else
        'Shed:2437 MHz\n',                     # not in range at all
        '',
    ])
    def test_any_other_failed_join_keeps_its_own_reason(self, factory_manager, runner, visible):
        factory_manager.add_wifi_connection('Farm', 'wrong-password')
        runner.when(lambda argv: 'up' in argv, returncode=4,
                    stderr='Error: Secrets were required, but not provided.')
        runner.when(lambda argv: 'SSID,FREQ' in argv, stdout=visible)
        assert factory_manager.activate_connection('Farm') is False
        assert factory_manager.last_error == 'auth'

    def test_a_scan_that_fails_after_a_failed_join_changes_nothing(self, factory_manager, runner):
        runner.when(lambda argv: 'up' in argv, returncode=4, stderr='Error: Timeout expired')
        runner.when(lambda argv: 'SSID,FREQ' in argv, returncode=1, stderr='Error: device busy')
        assert factory_manager.activate_connection('Farm') is False
        assert factory_manager.last_error == 'timeout'

    def test_saved_networks_are_pinned_and_the_hotspot_is_left_alone(self, factory_manager, runner):
        runner.when(lambda argv: 'NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY' in argv,
                    stdout='OWL-1A2B:802-11-wireless:yes:10\n'
                           'Shed:802-11-wireless:yes:200\n'
                           'Pinned:802-11-wireless:yes:200\n'
                           'Wired connection 1:802-3-ethernet:yes:0\n')
        modes = {'OWL-1A2B': ('ap', 'bg'), 'Shed': ('infrastructure', ''), 'Pinned': ('infrastructure', 'bg')}
        for name, (mode, band) in modes.items():
            runner.when(lambda argv, name=name: argv[-3:] == ['con', 'show', name],
                        stdout=f'802-11-wireless.mode:{mode}\n802-11-wireless.band:{band}\n')
        assert factory_manager.pin_client_profiles_to_24ghz() == ['Shed']
        modifies = [call for call in runner.argv_history() if ' modify ' in call]
        assert modifies == ['nmcli con modify Shed 802-11-wireless.band bg']

    def test_message_and_kind_for_the_app(self):
        from utils.network_manager import ONLY_24GHZ, ONLY_24GHZ_MESSAGE
        assert ONLY_24GHZ == 'wifi_5ghz_only'
        assert ONLY_24GHZ_MESSAGE == 'This OWL uses 2.4 GHz Wi-Fi only.'
