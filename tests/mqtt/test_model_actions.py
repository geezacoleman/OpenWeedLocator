"""set_run_on / delete_model on the OWL: refused before anything changes when
the model can't run that way or AI loads it, and the outcome is always in
state['model_action'] (refusals were only logged, so the app could only
time out)."""

from pathlib import Path

import pytest

from utils import model_catalog

pytestmark = pytest.mark.unit


@pytest.fixture
def models(owl_home, mqtt_publisher, mock_owl):
    models_dir = owl_home / 'models'
    models_dir.mkdir(exist_ok=True)
    (models_dir / 'weeds.pt').write_bytes(b'pt')
    (models_dir / 'other.pt').write_bytes(b'pt')
    mock_owl._ai_running = None
    mock_owl._model_path = 'models/weeds'
    mqtt_publisher._ai_caps = {'cpu': {'installed': True}, 'accelerator': 'cpu',
                               'hailo': {'present': False, 'chip': None, 'runtime': False, 'hailort': None}}
    return models_dir


def action(publisher):
    return publisher.state['model_action']


def test_a_run_on_the_model_cannot_run_is_refused_and_not_saved(mqtt_publisher, models):
    mqtt_publisher._handle_command({'action': 'set_run_on', 'model': 'other', 'run_on': 'hailo',
                                    'request_id': 'r1'})
    result = action(mqtt_publisher)
    assert result['status'] == 'refused' and 'no working Hailo' in result['error']
    assert result['request_id'] == 'r1' and result['model'] == 'other'
    assert model_catalog.read_sidecar(models, 'other') == {}, 'nothing saved'


def test_a_run_on_that_works_is_saved_and_reported(mqtt_publisher, models):
    mqtt_publisher._handle_command({'action': 'set_run_on', 'model': 'other', 'run_on': 'cpu'})
    assert action(mqtt_publisher)['status'] == 'done'
    assert model_catalog.read_sidecar(models, 'other') == {'run_on': 'cpu'}


def test_the_model_ai_loads_cannot_be_deleted_while_ai_is_off(mqtt_publisher, models):
    mqtt_publisher._handle_command({'action': 'delete_model', 'model': 'weeds'})
    result = action(mqtt_publisher)
    assert result['status'] == 'refused' and 'loads when AI starts' in result['error']
    assert (models / 'weeds.pt').exists()


def test_the_running_model_cannot_be_deleted(mqtt_publisher, mock_owl, models):
    mock_owl._model_path = 'models'
    mock_owl._ai_running = (model_catalog.get(model_catalog.scan(models), 'other'), None)
    mqtt_publisher._handle_command({'action': 'delete_model', 'model': 'other'})
    assert 'is running' in action(mqtt_publisher)['error']
    assert (models / 'other.pt').exists()


def test_another_model_is_deleted_and_reported(mqtt_publisher, models):
    mqtt_publisher._handle_command({'action': 'delete_model', 'model': 'other'})
    assert action(mqtt_publisher)['status'] == 'done'
    assert not (models / 'other.pt').exists()
    assert 'other.pt' not in mqtt_publisher.state['available_models']


def test_a_model_that_is_not_there(mqtt_publisher, models):
    mqtt_publisher._handle_command({'action': 'delete_model', 'model': 'ghost'})
    assert action(mqtt_publisher)['error'] == 'ghost is not on this OWL'


@pytest.mark.parametrize('chip', ['hailo8l', 'hailo8'])
def test_refusals_never_show_the_raw_chip_code(chip):
    model = model_catalog.Model('weeds', [model_catalog.Build(Path('weeds.pt'), 'pt', 'cpu')], {})
    assert model_catalog.run_on_refusal(model, 'hailo', chip) == 'weeds has no Hailo version'
    heavy = model_catalog.Model('weeds', [model_catalog.Build(Path('weeds_h8_hailo_model'), 'hailo', 'hailo8')], {})
    reason = model_catalog.run_on_refusal(heavy, 'hailo', 'hailo8l')
    assert reason == 'weeds needs a Hailo-8L version to run on the Hailo' and 'hailo8' not in reason


def test_model_action_stays_local_until_noktura_reads_it():
    # CLOUD_STATE_FIELDS mirrors Noktura's worker; adding it is that project's change
    from utils.mqtt_manager import CLOUD_STATE_FIELDS
    assert 'model_action' not in CLOUD_STATE_FIELDS
