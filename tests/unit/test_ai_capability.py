"""utils/ai_capability.py: the 'ai' block the OWL publishes, and the shared
rule both dashboards use to refuse a detection mode the OWL cannot run."""

import subprocess
from types import SimpleNamespace

import pytest

from utils import ai_capability as aic


def _fake_env(monkeypatch, tmp_path, modules=(), dev_hailo=False, lspci_out=None,
              identify_out=None, factory=False):
    """modules: importable names. lspci_out / identify_out None = tool not installed.
    factory: a unit built by Noktura (the marker file exists)."""
    marker = tmp_path / 'factory-marker'
    if factory:
        marker.write_text('factory')
    monkeypatch.setenv('OWL_FACTORY_MARKER', str(marker))
    monkeypatch.setattr(aic.importlib.util, 'find_spec',
                        lambda name: object() if name in modules else None)
    device = tmp_path / 'hailo0'
    if dev_hailo:
        device.write_text('')
    monkeypatch.setattr(aic, 'HAILO_DEVICE', str(device))
    tools = {'lspci': lspci_out, 'hailortcli': identify_out}
    monkeypatch.setattr(aic.shutil, 'which',
                        lambda name: f'/usr/bin/{name}' if tools.get(name) is not None else None)
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[:2] == ['hailortcli', '--version']:
            return SimpleNamespace(stdout='HailoRT-CLI version 4.23.0\n', returncode=0)
        return SimpleNamespace(stdout=tools.get(argv[0]) or '', returncode=0)

    return runner, calls


@pytest.mark.unit
class TestDetect:
    def test_factory_unit_has_no_ai(self, monkeypatch, tmp_path):
        runner, _ = _fake_env(monkeypatch, tmp_path)
        assert aic.detect(runner) == {
            'cpu': {'installed': False},
            'hailo': {'present': False, 'chip': None, 'runtime': False, 'hailort': None},
            'accelerator': None,
        }

    def test_cpu_only(self, monkeypatch, tmp_path):
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'ultralytics'})
        ai = aic.detect(runner)
        assert ai['cpu'] == {'installed': True}
        assert ai['accelerator'] == 'cpu'

    @pytest.mark.parametrize('arch,chip', [('HAILO8', 'hailo8'), ('HAILO8L', 'hailo8l')])
    def test_hailo8_and_8l_card_and_runtime(self, monkeypatch, tmp_path, arch, chip):
        # Hailo-8 and Hailo-8L (AI Kit) both run AI
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'ultralytics', 'hailo_platform'},
                              dev_hailo=True,
                              identify_out=f'Identifying board\nDevice Architecture: {arch}\n')
        ai = aic.detect(runner)
        assert ai['hailo'] == {'present': True, 'chip': chip, 'runtime': True, 'hailort': '4.23.0'}
        assert ai['accelerator'] == chip

    def test_factory_hailo8_loads_hailo8l_builds(self, monkeypatch, tmp_path):
        # The card is still reported as it is; only what it loads changes
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'ultralytics', 'hailo_platform'},
                              dev_hailo=True, identify_out='Device Architecture: HAILO8\n',
                              factory=True)
        ai = aic.detect(runner)
        assert ai['hailo']['chip'] == 'hailo8'
        assert ai['accelerator'] == 'hailo8l'

    def test_factory_hailo8l_is_unchanged(self, monkeypatch, tmp_path):
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'ultralytics', 'hailo_platform'},
                              dev_hailo=True, identify_out='Device Architecture: HAILO8L\n',
                              factory=True)
        ai = aic.detect(runner)
        assert (ai['hailo']['chip'], ai['accelerator']) == ('hailo8l', 'hailo8l')

    def test_factory_unit_without_a_hailo_still_runs_on_the_cpu(self, monkeypatch, tmp_path):
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'ultralytics'}, factory=True)
        assert aic.detect(runner)['accelerator'] == 'cpu'

    def test_a_card_with_no_restriction_listed_is_unchanged_on_a_factory_unit(self, monkeypatch, tmp_path):
        monkeypatch.setattr(aic.model_catalog, 'FACTORY_BUILDS', {})
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'ultralytics', 'hailo_platform'},
                              dev_hailo=True, identify_out='Device Architecture: HAILO8\n',
                              factory=True)
        assert aic.detect(runner)['accelerator'] == 'hailo8'

    def test_a_hailo_without_ultralytics_is_not_an_accelerator(self, monkeypatch, tmp_path):
        # Hailo models run through Ultralytics' Hailo backend
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'hailo_platform'}, dev_hailo=True,
                              identify_out='Device Architecture: HAILO8\n')
        assert aic.detect(runner)['accelerator'] is None

    def test_hailo10h_is_reported_but_not_used(self, monkeypatch, tmp_path):
        # HailoRT 5.x line: AI runs on the CPU
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'ultralytics', 'hailo_platform'},
                              dev_hailo=True, identify_out='Device Architecture: HAILO10H\n')
        ai = aic.detect(runner)
        assert ai['hailo']['chip'] == 'hailo10h'
        assert ai['accelerator'] == 'cpu'

    def test_runtime_but_identify_fails_is_not_an_accelerator(self, monkeypatch, tmp_path):
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'hailo_platform'}, dev_hailo=True)
        ai = aic.detect(runner)
        assert ai['hailo'] == {'present': True, 'chip': None, 'runtime': True, 'hailort': None}
        assert ai['accelerator'] is None

    def test_hailo_card_without_runtime_falls_to_cpu(self, monkeypatch, tmp_path):
        runner, _ = _fake_env(monkeypatch, tmp_path, modules={'ultralytics'}, lspci_out=(
            '0000:01:00.0 Co-processor: Hailo Technologies Ltd. Hailo-8 AI Processor (rev 01)\n'))
        ai = aic.detect(runner)
        # lspci names the 8 and 8L the same: chip unknown until the runtime is in
        assert ai['hailo'] == {'present': True, 'chip': None, 'runtime': False, 'hailort': None}
        assert ai['accelerator'] == 'cpu'

    def test_lspci_runs_with_a_timeout(self, monkeypatch, tmp_path):
        runner, calls = _fake_env(monkeypatch, tmp_path, lspci_out='00:00.0 PCI bridge: Broadcom\n')
        assert aic.detect(runner)['hailo']['present'] is False
        assert calls and calls[0][1]['timeout'] == aic.LSPCI_TIMEOUT_S

    def test_lspci_missing_or_hanging_is_not_present(self, monkeypatch, tmp_path):
        _fake_env(monkeypatch, tmp_path)  # no lspci
        assert aic.hailo_on_pcie() is False

        monkeypatch.setattr(aic.shutil, 'which', lambda name: '/usr/bin/lspci')

        def hang(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))

        assert aic.hailo_on_pcie(hang) is False

    def test_find_spec_error_is_not_installed(self, monkeypatch, tmp_path):
        def broken(name):
            raise ValueError('bad spec')

        monkeypatch.setattr(aic.importlib.util, 'find_spec', broken)
        assert aic.module_installed('ultralytics') is False


@pytest.mark.unit
class TestAlgorithmRefusal:
    NO_AI = {'cpu': {'installed': False},
             'hailo': {'present': False, 'chip': None, 'runtime': False},
             'accelerator': None}
    CPU = dict(NO_AI, cpu={'installed': True}, accelerator='cpu')

    @pytest.mark.parametrize('algorithm', ['gog', 'gog-hybrid'])
    def test_ai_refused_without_ai(self, algorithm):
        assert aic.algorithm_refusal(algorithm, self.NO_AI) == aic.NO_AI_REASON

    @pytest.mark.parametrize('algorithm', ['gog', 'gog-hybrid'])
    def test_ai_allowed_with_cpu_ai(self, algorithm):
        assert aic.algorithm_refusal(algorithm, self.CPU) is None

    def test_unknown_capability_is_not_refused(self):
        """An OWL that has not reported (older firmware) falls back itself."""
        assert aic.algorithm_refusal('gog', None) is None
        assert aic.algorithm_refusal('gog', {}) is None

    def test_lut_needs_a_profile(self):
        assert aic.algorithm_refusal('lut', self.NO_AI, '') == aic.NO_LUT_REASON
        assert aic.algorithm_refusal('lut', self.NO_AI, 'paddock_a') is None

    @pytest.mark.parametrize('algorithm', ['exg', 'exhsv', 'hsv'])
    def test_colour_modes_always_allowed(self, algorithm):
        assert aic.algorithm_refusal(algorithm, self.NO_AI) is None
