"""Rig broker login, OWL side (3.30).

An OWL that joined a rig with the app holds a password for the rig's broker
in CONTROLLER.ini ([MQTT] broker_password). It sends its device id and that
password on every connect; nobody types anything. On a rig that does not ask
for a login the broker ignores them, so having one is never a problem.

A standalone OWL talks to its own broker on the loopback and never logs in.
A refused login does not stop the OWL: it goes on retrying and spraying as
the link-loss rule says, and says once why it is not on the screen."""

import logging

import paho.mqtt.client as paho
import pytest

from utils import security_log
from utils.mqtt_manager import DashMQTTSubscriber, OWLMQTTPublisher

pytestmark = pytest.mark.unit

PASSWORD = 'ab' * 16


@pytest.fixture
def logins(monkeypatch):
    """Every username_pw_set call made while building a client."""
    made = []
    monkeypatch.setattr(paho.Client, 'username_pw_set',
                        lambda self, username, password=None: made.append((username, password)))
    return made


def publisher(**kwargs):
    settings = dict(broker_host='192.168.1.2', client_id='client_owl-3', device_id='owl-3',
                    network_mode='networked', static_ip='192.168.1.13')
    settings.update(kwargs)
    return OWLMQTTPublisher(**settings)


# ---- the detection process -----------------------------------------------------

def test_an_owl_on_a_rig_logs_in_with_its_device_id(logins):
    owl = publisher(broker_password=PASSWORD)
    assert logins == [('owl-3', PASSWORD)]
    assert owl.state['broker_login'] is True


@pytest.mark.parametrize('password', [None, ''])
def test_an_owl_without_a_login_connects_as_before(logins, password):
    """Every rig before 3.30, and an OWL joined with an older app."""
    owl = publisher(broker_password=password)
    assert logins == []
    assert owl.state['broker_login'] is False


def test_a_standalone_owl_never_logs_in_to_its_own_broker(logins):
    """A password left in the file from a rig it has since left."""
    owl = publisher(broker_host='localhost', network_mode='standalone', static_ip=None,
                    broker_password=PASSWORD)
    assert logins == []
    assert owl.state['broker_login'] is False


def test_the_password_is_not_in_the_state_the_owl_publishes(logins):
    owl = publisher(broker_password=PASSWORD)
    assert PASSWORD not in repr(owl.state)


@pytest.mark.parametrize('rc', [4, 5])
def test_a_refused_login_is_said_once_and_the_owl_keeps_trying(logins, caplog, monkeypatch, rc):
    events = []
    monkeypatch.setattr(security_log, 'record', lambda *args, **detail: events.append((args, detail)))
    owl = publisher(broker_password=PASSWORD)
    with caplog.at_level(logging.ERROR):
        for _ in range(3):                         # paho retries for as long as it takes
            owl._on_connect(owl.client, None, None, rc)
    said = [r.message for r in caplog.records if 'Rig login refused' in r.message]
    assert said == ['Rig login refused. Join the rig again with the OWL app.']
    assert events == [(('broker_login', 'refused', 'mqtt'), {'broker': '192.168.1.2'})]
    assert owl.connected is False


def test_another_connect_failure_is_not_called_a_login_problem(logins, caplog, monkeypatch):
    events = []
    monkeypatch.setattr(security_log, 'record', lambda *args, **detail: events.append(args))
    owl = publisher(broker_password=PASSWORD)
    with caplog.at_level(logging.ERROR):
        owl._on_connect(owl.client, None, None, 3)   # broker unavailable
    assert not [r for r in caplog.records if 'Rig login refused' in r.message]
    assert events == []


# ---- the OWL's own dashboard on a rig -------------------------------------------

def test_the_dashboard_reads_the_rig_broker_with_the_same_login(logins):
    DashMQTTSubscriber(broker_host='192.168.1.2', client_id='owl_dashboard_1', device_id='owl-3',
                       broker_password=PASSWORD)
    assert logins == [('owl-3', PASSWORD)]


@pytest.mark.parametrize('kwargs', [
    dict(broker_host='localhost', device_id=None, broker_password=None),            # standalone
    dict(broker_host='localhost', device_id=None, broker_password=PASSWORD),        # stale password
    dict(broker_host='192.168.1.2', device_id='owl-3', broker_password=''),         # rig, no login
])
def test_the_dashboard_sends_no_login_otherwise(logins, kwargs):
    DashMQTTSubscriber(client_id='owl_dashboard_1', **kwargs)
    assert logins == []


# ---- the two processes read it from CONTROLLER.ini ------------------------------

def test_both_processes_pass_the_password_from_the_settings_file():
    """owl.py and the dashboard each build their own client: both must read
    [MQTT] broker_password, or half the OWL is refused by the rig."""
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    owl_py = (repo / 'owl.py').read_text(encoding='utf-8')
    assert "broker_password = self.config.get('MQTT', 'broker_password', fallback='').strip()" in owl_py
    assert 'broker_password=broker_password)' in owl_py
    dash = (repo / 'controller' / 'standalone' / 'standalone.py').read_text(encoding='utf-8')
    assert "broker_password=self.config.get('MQTT', 'broker_password', fallback='').strip() if networked else None" in dash
