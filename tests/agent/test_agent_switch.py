"""The AI assistant is off unless the owner switches it on (3.30).

    CONTROLLER.ini [Agent] enable = True  -> the assistant and its widgets run
    anything else                         -> not built, routes answer 404
    a factory unit                        -> off whatever the file says

Every other test in tests/agent runs with it switched on (conftest.py); this
file is the off side, on both dashboards, and the switch itself.
"""

import configparser

import pytest

from utils import unit_policy


def config_with(text=''):
    config = configparser.ConfigParser()
    config.read_string(text)
    return config


@pytest.fixture
def factory_unit(monkeypatch, tmp_path):
    marker = tmp_path / 'factory'
    marker.write_text('')
    monkeypatch.setenv('OWL_FACTORY_MARKER', str(marker))


def agent_routes(app):
    """(method, path) for every assistant and widget route the app has."""
    found = []
    for rule in app.url_map.iter_rules():
        if not unit_policy.is_agent_route(rule.rule):
            continue
        path = rule.rule.replace('<widget_id>', 'w1').replace('<session_id>', 's1').replace('<device_id>', 'owl-1')
        found += [(method, path) for method in sorted(rule.methods - {'HEAD', 'OPTIONS'})]
    return found


@pytest.mark.unit
class TestTheSwitch:
    def test_off_with_no_agent_section(self):
        assert unit_policy.agent_enabled(config_with('[MQTT]\nenable = True\n')) is False

    @pytest.mark.parametrize('value,expected', [
        ('True', True), ('true', True), ('yes', True), ('1', True),
        ('False', False), ('no', False), ('0', False),
        ('', False), ('maybe', False),
    ])
    def test_enable_key(self, value, expected):
        assert unit_policy.agent_enabled(config_with(f'[Agent]\nenable = {value}\n')) is expected

    def test_a_dashboard_with_no_config_has_it_off(self):
        assert unit_policy.agent_enabled(None) is False

    def test_never_on_a_factory_unit(self, factory_unit):
        assert unit_policy.agent_enabled(config_with('[Agent]\nenable = True\n')) is False

    def test_the_note_tells_a_builder_how_to_turn_it_on(self):
        note = unit_policy.agent_off_note()
        assert '[Agent]' in note and 'enable = True' in note and 'CONTROLLER.ini' in note

    def test_the_note_on_a_factory_unit_offers_no_switch(self, factory_unit):
        note = unit_policy.agent_off_note()
        assert 'CONTROLLER.ini' not in note
        assert 'not available' in note

    @pytest.mark.parametrize('path,expected', [
        ('/api/agent/chat', True), ('/api/agent/sessions/abc', True),
        ('/api/widgets', True), ('/api/widgets/w1/script', True),
        ('/api/widgetsfoo', False), ('/api/agents', False), ('/api/ai/install', False),
        ('/api/config', False), ('/', False),
    ])
    def test_which_routes_it_covers(self, path, expected):
        assert unit_policy.is_agent_route(path) is expected

    def test_the_template_ships_it_off(self):
        from pathlib import Path
        template = Path(__file__).resolve().parents[2] / 'config' / 'CONTROLLER_TEMPLATE.ini'
        config = configparser.ConfigParser(inline_comment_prefixes=None)
        config.read(template, encoding='utf-8')
        assert config.get('Agent', 'enable') == 'False'


@pytest.mark.unit
class TestStandaloneOff:
    """A dashboard built from a settings file with no [Agent] section: the
    root conftest's, as every OWL is after an update to 3.30."""

    def test_nothing_is_built(self, standalone_test_client):
        _, dashboard, _ = standalone_test_client
        assert dashboard.agent_enabled is False
        assert dashboard.agent_engine is None
        assert dashboard.widget_manager is None

    def test_every_route_answers_404(self, standalone_test_client):
        client, dashboard, _ = standalone_test_client
        routes = agent_routes(dashboard.app)
        assert len(routes) >= 11, routes
        for method, path in routes:
            response = client.open(path, method=method, json={'api_key': 'sk-test', 'message': 'hi'})
            assert response.status_code == 404, (method, path)
            assert response.get_json() == {'success': False, 'error': 'not_found'}, (method, path)

    def test_no_provider_key_is_taken(self, standalone_test_client):
        client, dashboard, _ = standalone_test_client
        response = client.post('/api/agent/connect', json={'api_key': 'sk-live-key', 'provider': 'anthropic'})
        assert response.status_code == 404
        assert dashboard.agent_engine is None

    def test_the_page_says_it_is_off_and_loads_no_assistant_script(self, standalone_test_client):
        client, _, _ = standalone_test_client
        page = client.get('/').get_data(as_text=True)
        assert unit_policy.AGENT_OFF_BUILDER.replace('[', '&#91;') in page or unit_policy.AGENT_OFF_BUILDER in page
        assert 'data-panel="assistant"' in page          # the tab stays, never hidden
        assert '/shared/js/agent.js' not in page
        assert '/shared/js/widgets.js' not in page
        assert 'agentApiKey' not in page

    def test_the_rest_of_the_dashboard_is_untouched(self, standalone_test_client):
        client, _, _ = standalone_test_client
        assert client.get('/api/system_stats').status_code == 200

    def test_switched_on_the_page_has_the_assistant(self, standalone_app):
        page = standalone_app.client.get('/').get_data(as_text=True)
        assert '/shared/js/agent.js' in page and 'agentApiKey' in page
        assert 'agentOffNote' not in page
        assert standalone_app.client.get('/api/agent/status').status_code == 200
        assert standalone_app.client.get('/api/widgets').status_code == 200

    def test_the_constructor_reads_the_switch(self, monkeypatch, standalone_test_client):
        """[Agent] enable = True at start builds the engine."""
        import controller.standalone.standalone as sa_mod
        from unittest.mock import patch

        monkeypatch.setattr(sa_mod.unit_policy, 'agent_enabled', lambda config: True)
        with patch.object(sa_mod.DashMQTTSubscriber, 'start'), \
                patch.object(sa_mod, 'get_rpi_version', return_value='unknown'):
            dashboard = sa_mod.OWLDashboard()
        assert dashboard.agent_enabled is True
        assert dashboard.agent_engine is not None
        assert dashboard.widget_manager is not None


@pytest.mark.unit
class TestNetworkedOff:
    """The in-cab controller carries the same assistant and the same switch."""

    @pytest.fixture
    def net(self, monkeypatch, tmp_path):
        import agent_fakes
        import controller.networked.networked as net_mod

        monkeypatch.setattr(net_mod, 'controller', agent_fakes.central(tmp_path))
        net_mod.app.config['TESTING'] = True
        return net_mod

    def test_off_as_imported(self, net):
        assert net.agent_on is False
        assert net.agent_engine is None
        assert net.widget_manager is None

    def test_every_route_answers_404(self, net):
        client = net.app.test_client()
        routes = agent_routes(net.app)
        assert len(routes) >= 12, routes
        assert ('GET', '/api/agent/grab_frame/owl-1') in routes
        for method, path in routes:
            response = client.open(path, method=method, json={'api_key': 'sk-test', 'message': 'hi'})
            assert response.status_code == 404, (method, path)
            assert response.get_json() == {'success': False, 'error': 'not_found'}, (method, path)

    def test_the_page_says_it_is_off_and_loads_no_assistant_script(self, net):
        page = net.app.test_client().get('/full').get_data(as_text=True)
        assert 'agentOffNote' in page
        assert 'data-panel="assistant"' in page
        assert '/shared/js/agent.js' not in page
        assert 'agentApiKey' not in page

    def test_switched_on_the_page_has_the_assistant(self, networked_app):
        page = networked_app.client.get('/full').get_data(as_text=True)
        assert '/shared/js/agent.js' in page and 'agentApiKey' in page
        assert 'agentOffNote' not in page
        assert networked_app.client.get('/api/agent/status').status_code == 200

    def test_never_on_a_factory_unit(self, net, factory_unit):
        assert unit_policy.agent_enabled(config_with('[Agent]\nenable = True\n')) is False
        assert 'not available' in unit_policy.agent_off_note()


@pytest.mark.unit
class TestSetupKeepsTheSwitch:
    """Re-running a setup script rewrites CONTROLLER.ini; a builder's choice
    to turn the assistant on must survive it."""

    @pytest.mark.parametrize('script', [
        'controller/shared/setup.sh',
        'controller/networked/in-cab_controller_setup.sh',
    ])
    def test_the_agent_section_is_kept(self, script):
        from pathlib import Path
        text = (Path(__file__).resolve().parents[2] / script).read_text(encoding='utf-8')
        keep_line = next(line for line in text.splitlines() if 'keep = (' in line)
        assert '$0 == "[Agent]"' in keep_line
