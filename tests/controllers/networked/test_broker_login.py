"""Rig broker login, controller side (3.30).

With [MQTT] require_login = True in the controller's CONTROLLER.ini the rig's
broker refuses a client that does not log in. Each OWL gets its login (its
device id and a random password) when it is reserved; the phone app passes it
to the OWL at join. Off, which is the default, nothing changes for any rig.

Who this could lock out, and the way back, tested here:
  - the controller itself: it logs in with its own password, and login is
    never turned on by a controller that cannot (the screen says so);
  - an OWL with no login on a rig that asks for one: the screen says "needs
    a login", not just "offline";
  - a rig whose controller cannot make logins: reserve says so instead of
    handing out a number that could never connect.

The root helper itself (owl-broker-login) is run in
tests/unit/test_ce_hardening_setup.py."""

import json
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import controller.networked.networked as net
from controller.networked.fleet_roster import FleetRoster

pytestmark = pytest.mark.unit

HELPER = net.BROKER_LOGIN_HELPER


def helper_runs(returncode=0, stderr=''):
    """Patch the helper as installed, answering every call the same way."""
    run = MagicMock(return_value=SimpleNamespace(returncode=returncode, stdout='', stderr=stderr))
    real_exists = net.os.path.exists
    return (patch.object(net.os.path, 'exists', lambda path: path == HELPER or real_exists(path)),
            patch.object(net.subprocess, 'run', run), run)


@pytest.fixture
def rig(make_controller, client_for, tmp_path):
    """rig(ini_text) -> (controller with a real roster, Flask client)."""
    def build(ini_text='[MQTT]\nbroker_ip = localhost\n', owls=()):
        ctrl = make_controller(ini_text, owls=owls)
        ctrl.fleet_roster = FleetRoster('192.168.1.2', path=tmp_path / 'fleet.json',
                                        ip_probe=lambda ip: False)
        return ctrl, client_for(ctrl)
    return build


REQUIRED = '[MQTT]\nbroker_ip = localhost\nrequire_login = True\nbroker_password = ' + 'ab' * 16 + '\n'


# ---- settings ------------------------------------------------------------------

def test_it_is_off_unless_the_settings_file_turns_it_on(make_controller):
    ctrl = make_controller('[MQTT]\nbroker_ip = localhost\n')
    assert ctrl.require_login is False
    assert ctrl.broker_password == ''
    assert ctrl.login_error is None


@pytest.mark.parametrize('value, expected', [('True', True), ('true', True), ('yes', True), ('1', True),
                                             ('False', False), ('', False), ('maybe', False)])
def test_require_login_is_read_without_crashing_on_a_typo(make_controller, value, expected):
    """A hand-edited key: a typo leaves the rig open, it never stops the controller."""
    ctrl = make_controller(f'[MQTT]\nrequire_login = {value}\n')
    assert ctrl.require_login is expected


# ---- the helper ------------------------------------------------------------------

def test_without_the_helper_nothing_is_run(make_controller):
    """A controller updated from the screen but not set up again."""
    ctrl = make_controller()
    with patch.object(net.subprocess, 'run') as run:
        assert ctrl.broker_login('on') is False
        assert ctrl.issue_broker_login('owl-1') is None
    run.assert_not_called()


def test_a_password_never_goes_on_a_command_line(make_controller):
    """Command lines show in the process list and in the sudo log."""
    ctrl = make_controller()
    exists, sub, run = helper_runs()
    with exists, sub:
        password = ctrl.issue_broker_login('owl-3')
    assert re.fullmatch(r'[a-f0-9]{32}', password)
    argv = run.call_args[0][0]
    assert argv == ['sudo', '-n', HELPER, 'add']
    assert run.call_args[1]['input'] == f'owl-3\n{password}\n'
    assert password not in ' '.join(argv)


def test_every_owl_gets_its_own_password(make_controller):
    ctrl = make_controller()
    exists, sub, _ = helper_runs()
    with exists, sub:
        assert ctrl.issue_broker_login('owl-1') != ctrl.issue_broker_login('owl-2')


def test_a_helper_that_fails_gives_no_password(make_controller):
    ctrl = make_controller()
    exists, sub, _ = helper_runs(returncode=1, stderr='boom')
    with exists, sub:
        assert ctrl.issue_broker_login('owl-1') is None


def test_a_helper_that_hangs_is_not_waited_on_for_ever(make_controller):
    ctrl = make_controller()
    real_exists = net.os.path.exists
    with patch.object(net.os.path, 'exists', lambda path: path == HELPER or real_exists(path)), \
            patch.object(net.subprocess, 'run', side_effect=net.subprocess.TimeoutExpired('sudo', 30)):
        assert ctrl.broker_login('on') is False


# ---- start-up ------------------------------------------------------------------

def start(ctrl):
    """setup_mqtt with the broker connection left out."""
    with patch.object(net.mqtt, 'Client') as client_class, \
            patch.object(ctrl, '_try_mqtt_connect', return_value=True):
        ctrl.setup_mqtt()
    return client_class.return_value


OPEN_CONF = 'listener 1883 0.0.0.0\nallow_anonymous true\n'
LOGIN_CONF = 'listener 1883 0.0.0.0\nallow_anonymous false\npassword_file /etc/mosquitto/owl_passwd\n'


@pytest.fixture
def broker_conf(tmp_path, monkeypatch):
    """broker_conf(text) writes the broker's settings file the controller reads."""
    path = tmp_path / 'owl_controller.conf'
    monkeypatch.setattr(net, 'BROKER_CONF', str(path))

    def write(text):
        path.write_text(text)
    return write


def test_start_up_reads_a_broker_that_asks_for_logins(make_controller, broker_conf):
    """The root script is the only switch: the controller never changes the
    broker, it reads what the broker does and logs in itself."""
    broker_conf(LOGIN_CONF)
    ctrl = make_controller(REQUIRED)
    exists, sub, run = helper_runs()
    with exists, sub:
        client = start(ctrl)
    run.assert_not_called()
    client.username_pw_set.assert_called_once_with('controller', 'ab' * 16)
    assert ctrl.require_login is True and ctrl.login_error is None


def test_start_up_on_an_open_rig_sends_no_login(make_controller, broker_conf):
    broker_conf(OPEN_CONF)
    ctrl = make_controller('[MQTT]\nbroker_ip = localhost\n')
    exists, sub, run = helper_runs()
    with exists, sub:
        client = start(ctrl)
    run.assert_not_called()
    client.username_pw_set.assert_not_called()
    assert ctrl.require_login is False and ctrl.login_error is None


def test_settings_that_were_not_applied_are_said_not_assumed(make_controller, broker_conf):
    """The key was changed and the root script was not run. The controller
    goes by what the broker does, and puts the one command on the screen."""
    broker_conf(OPEN_CONF)
    ctrl = make_controller(REQUIRED)
    start(ctrl)
    assert ctrl.require_login is False
    assert ctrl.login_error == net.LOGIN_NOT_APPLIED
    assert ctrl.login_error.endswith('sudo bash ~/owl/tools/ce_hardening_setup.sh --controller')

    broker_conf(LOGIN_CONF)
    ctrl = make_controller('[MQTT]\nbroker_ip = localhost\n')
    start(ctrl)
    assert ctrl.require_login is True, 'OWLs do need a login: the broker asks for one'
    assert ctrl.login_error == net.LOGIN_NOT_APPLIED


def test_a_controller_with_no_broker_settings_file_is_an_open_rig(make_controller, broker_conf):
    ctrl = make_controller('[MQTT]\nbroker_ip = localhost\n')
    start(ctrl)
    assert ctrl.require_login is False and ctrl.login_error is None


# ---- reserve: the OWL's login ----------------------------------------------------

def test_reserve_hands_out_a_login(rig):
    ctrl, client = rig()
    with patch.object(ctrl, 'issue_broker_login', return_value='cd' * 16) as issue:
        resp = client.post('/api/fleet/reserve', json={})
    assert resp.status_code == 201
    data = resp.get_json()
    assert data['broker_password'] == 'cd' * 16
    issue.assert_called_once_with(data['device_id'])


def test_the_password_is_not_kept_by_the_controller(rig, tmp_path):
    ctrl, client = rig()
    with patch.object(ctrl, 'issue_broker_login', return_value='cd' * 16):
        client.post('/api/fleet/reserve', json={})
    assert 'cd' * 16 not in (tmp_path / 'fleet.json').read_text()
    assert 'cd' * 16 not in json.dumps(client.get('/api/fleet').get_json())


def test_reserve_on_an_open_rig_works_without_the_helper(rig):
    """Every rig before 3.30, and any controller not set up again."""
    ctrl, client = rig()
    resp = client.post('/api/fleet/reserve', json={})
    assert resp.status_code == 201
    assert resp.get_json()['broker_password'] is None
    assert resp.get_json()['device_id'] == 'owl-1'


def test_a_rig_that_asks_for_a_login_never_hands_out_a_number_without_one(rig):
    """The OWL would join, be refused by the broker, and nobody would know why."""
    ctrl, client = rig()
    ctrl.require_login = True
    with patch.object(ctrl, 'issue_broker_login', return_value=None):
        resp = client.post('/api/fleet/reserve', json={})
    assert resp.status_code == 503
    assert resp.get_json()['error_code'] == 'login_not_made'
    assert ctrl.fleet_roster.snapshot() == ([], []), 'the number is free again'


def test_removing_an_owl_removes_its_login(rig):
    ctrl, client = rig()
    with patch.object(ctrl, 'issue_broker_login', return_value=None):
        data = client.post('/api/fleet/reserve', json={}).get_json()
    with patch.object(ctrl, 'broker_login', return_value=True) as helper:
        resp = client.delete(f"/api/fleet/{data['device_id']}",
                             headers={'X-Fleet-Token': data['fleet_token']})
    assert resp.status_code == 200
    helper.assert_called_once_with('remove', data['device_id'])


def test_the_app_is_told_whether_the_rig_asks_for_a_login(rig):
    ctrl, client = rig()
    assert client.get('/api/fleet').get_json()['controller']['login_required'] is False
    ctrl.require_login = True
    assert client.get('/api/fleet').get_json()['controller']['login_required'] is True


# ---- the screen: "needs a login", not just "offline" -----------------------------

def registered(ctrl, device_id='owl-1'):
    with patch.object(ctrl, 'issue_broker_login', return_value=None):
        record = ctrl.fleet_roster.reserve()
    ctrl.fleet_roster.confirm(record['device_id'])
    return record['device_id']


def test_an_owl_that_never_logged_in_needs_a_login(rig):
    ctrl, client = rig()
    owl = registered(ctrl)
    ctrl.require_login = True
    assert client.get('/api/owls').get_json()['owls'][owl]['needs_login'] is True
    devices = client.get('/api/fleet').get_json()['devices']
    assert devices[0]['needs_login'] is True


def test_on_an_open_rig_an_offline_owl_is_just_offline(rig):
    ctrl, client = rig()
    owl = registered(ctrl)
    assert client.get('/api/owls').get_json()['owls'][owl]['needs_login'] is False
    assert client.get('/api/fleet').get_json()['devices'][0]['needs_login'] is False


def test_an_owl_seen_with_its_login_is_remembered_across_a_restart(rig, tmp_path):
    """Login is turned on by restarting the controller, so what it knew about
    each OWL has to be on disk."""
    ctrl, client = rig()
    owl = registered(ctrl)
    message = SimpleNamespace(topic=f'owl/{owl}/state',
                              payload=json.dumps({'device_id': owl, 'broker_login': True}).encode())
    ctrl._on_message(None, None, message)
    assert json.loads((tmp_path / 'fleet.json').read_text())['devices'][owl]['login_seen'] is True

    ctrl.owls_state = {}                           # it goes offline
    ctrl.require_login = True
    again = FleetRoster('192.168.1.2', path=tmp_path / 'fleet.json', ip_probe=lambda ip: False)
    ctrl.fleet_roster = again
    assert client.get('/api/owls').get_json()['owls'][owl]['needs_login'] is False


def test_an_owl_without_a_login_is_not_marked_as_having_one(rig):
    ctrl, _ = rig()
    owl = registered(ctrl)
    for payload in ({'device_id': owl}, {'device_id': owl, 'broker_login': False}):
        ctrl._on_message(None, None, SimpleNamespace(topic=f'owl/{owl}/state',
                                                     payload=json.dumps(payload).encode()))
    assert not ctrl.fleet_roster.get(owl).get('login_seen')


def test_a_connected_owl_never_needs_a_login(rig):
    ctrl, client = rig(owls=('owl-1',))
    registered(ctrl)
    ctrl.require_login = True
    assert client.get('/api/fleet').get_json()['devices'][0]['needs_login'] is False
    assert 'needs_login' not in client.get('/api/owls').get_json()['owls']['owl-1']


def test_the_screen_is_told_when_login_could_not_be_turned_on(rig):
    ctrl, client = rig()
    assert client.get('/api/owls').get_json()['login_error'] is None
    ctrl.login_error = net.LOGIN_NOT_APPLIED
    assert 'not applied' in client.get('/api/owls').get_json()['login_error']


def test_saw_login_is_written_once(tmp_path):
    roster = FleetRoster('192.168.1.2', path=tmp_path / 'fleet.json', ip_probe=lambda ip: False)
    owl = roster.reserve()['device_id']
    roster.confirm(owl)
    roster.saw_login(owl)
    written = (tmp_path / 'fleet.json').stat().st_mtime_ns
    with patch.object(roster, '_save') as save:
        roster.saw_login(owl)
        roster.saw_login('owl-99')                 # unknown: ignored
    save.assert_not_called()
    assert (tmp_path / 'fleet.json').stat().st_mtime_ns == written


# ---- the kiosk -------------------------------------------------------------------

def test_the_kiosk_says_needs_login_and_why():
    from pathlib import Path
    modules = Path(net.__file__).parent / 'static' / 'js' / 'modules'
    shell = (modules / '_shell.js').read_text(encoding='utf-8')
    assert "needs a login.</b> Join it to the rig again with the OWL app.'" in shell
    assert shell.count("needsLogin(id) ? 'Needs login' : 'Offline'") == 2
    assert 'brokerLoginError' in shell
    assert 'brokerLoginError = data.login_error || null' in (modules / '_dashboard.js').read_text(encoding='utf-8')
    assert 'let brokerLoginError = null' in (modules / '_core.js').read_text(encoding='utf-8')


class TestTheLoginStaysOnTheUnit:
    """/api/presets/<name> is open to the rig network and returns a settings
    file as it is. The controller's own login to its broker is in
    CONTROLLER.ini, so the route would hand it to anyone on the rig."""

    def test_the_presets_route_leaves_the_broker_login_out(self, make_controller, client_for, owl_home):
        (owl_home / 'config' / 'CONTROLLER.ini').write_text(
            '[MQTT]\nbroker_ip = localhost\nrequire_login = True\nbroker_password = ' + 'ab' * 16
            + '\n\n[GPS]\nenable = False\n')
        client = client_for(make_controller())

        answer = client.get('/api/presets/CONTROLLER')

        assert 'ab' * 16 not in answer.get_data(as_text=True)
        assert answer.get_json()['config'] == {
            'MQTT': {'broker_ip': 'localhost', 'require_login': 'True'}, 'GPS': {'enable': 'False'}}

    def test_a_file_with_no_mqtt_section_reads_as_before(self, make_controller, client_for, owl_home):
        (owl_home / 'config' / 'CUSTOM.ini').write_text('[GreenOnBrown]\nexg_min = 40\n')
        client = client_for(make_controller())
        assert client.get('/api/presets/CUSTOM').get_json()['config'] == {'GreenOnBrown': {'exg_min': '40'}}
