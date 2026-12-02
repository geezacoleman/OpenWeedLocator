"""Standalone model routes answer a refusal at once, with the OWL's own
reason, instead of publishing a command the OWL then only logs (owl-app
review 2026-11-21). Set up Hailo is refused before the 20-minute update when
the root helper isn't installed."""

import time

import pytest

from utils.paths import home_dir

pytestmark = pytest.mark.unit


@pytest.fixture
def client_with_models(standalone_test_client):
    client, dashboard, tmp = standalone_test_client
    models_dir = home_dir('models')
    models_dir.mkdir(parents=True, exist_ok=True)
    (models_dir / 'weeds.pt').write_bytes(b'pt')
    (models_dir / 'other.pt').write_bytes(b'pt')
    sub = dashboard.mqtt_client
    with sub.state_lock:
        sub.current_state = {'ai': {'accelerator': 'cpu', 'cpu': {'installed': True},
                                    'models': [{'name': 'weeds', 'runs_on': 'cpu'},
                                               {'name': 'other', 'runs_on': None}]}}
        sub.last_heartbeat = time.time() + 3600
    sent = []
    sub._send_command = lambda action, **kw: sent.append((action, kw)) or {'success': True}
    return client, sent


def test_a_run_on_the_model_cannot_run_is_refused_now(client_with_models):
    client, sent = client_with_models
    resp = client.post('/api/ai/set_run_on', json={'model': 'other', 'run_on': 'hailo'})
    assert resp.status_code == 400
    assert 'no working Hailo' in resp.get_json()['error']
    assert sent == [], 'nothing sent to the OWL'


def test_a_run_on_that_works_is_sent(client_with_models):
    client, sent = client_with_models
    resp = client.post('/api/ai/set_run_on', json={'model': 'other', 'run_on': 'cpu'})
    assert resp.status_code == 200
    assert sent == [('set_run_on', {'model': 'other', 'run_on': 'cpu'})]


def test_request_id_reaches_the_owl_and_comes_back_on_a_refusal(client_with_models):
    # The app matches state['model_action'] on it (owl-app review 2026-11-21)
    client, sent = client_with_models
    client.post('/api/ai/set_run_on', json={'model': 'other', 'run_on': 'cpu', 'request_id': 'a1'})
    assert sent == [('set_run_on', {'model': 'other', 'run_on': 'cpu', 'request_id': 'a1'})]
    resp = client.post('/api/ai/set_run_on', json={'model': 'other', 'run_on': 'hailo', 'request_id': 'a2'})
    assert resp.get_json()['request_id'] == 'a2'


def test_deleting_the_running_model_is_refused_now(client_with_models):
    client, sent = client_with_models
    resp = client.post('/api/ai/delete_model', json={'model': 'weeds'})
    assert resp.status_code == 400 and 'running' in resp.get_json()['error']
    assert sent == []


def test_set_up_hailo_without_the_helper_says_how_to_fix_it(standalone_test_client, monkeypatch):
    from utils import software_update
    client, _dashboard, _tmp = standalone_test_client
    monkeypatch.setattr(software_update, 'hailo_helper_ready', lambda runner=None: False)
    resp = client.post('/api/ai/setup_hailo')
    if resp.status_code == 403:
        pytest.skip('device token required in this fixture')
    assert resp.status_code == 503
    assert 'model_support_setup.sh' in resp.get_json()['error']
