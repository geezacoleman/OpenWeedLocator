"""White-balance control translation in utils/video_manager.py.

Windows-runnable: libcamera is monkeypatched with a stub, so
build_awb_controls and the PiCamera2Stream live-update merge are tested
without any camera stack.
"""

from unittest.mock import MagicMock

import numpy as np
import pytest

import utils.video_manager as vm
from utils.video_manager import (
    build_awb_controls, measure_white_card, PiCamera2Stream, VideoStream)


class _FakeEnum:
    Auto = 'enum-auto'
    Daylight = 'enum-daylight'
    Cloudy = 'enum-cloudy'
    Tungsten = 'enum-tungsten'
    Fluorescent = 'enum-fluorescent'
    Indoor = 'enum-indoor'


@pytest.fixture
def fake_libcamera(monkeypatch):
    lib = MagicMock()
    lib.controls.AwbModeEnum = _FakeEnum
    monkeypatch.setattr(vm, 'libcamera', lib)
    return lib


@pytest.mark.unit
class TestBuildAwbControls:
    @pytest.mark.parametrize('mode,enum_value', [
        ('auto', _FakeEnum.Auto),
        ('daylight', _FakeEnum.Daylight),
        ('cloudy', _FakeEnum.Cloudy),
        ('tungsten', _FakeEnum.Tungsten),
        ('fluorescent', _FakeEnum.Fluorescent),
        ('indoor', _FakeEnum.Indoor),
    ])
    def test_presets_enable_awb_with_right_enum(self, fake_libcamera, mode, enum_value):
        controls = build_awb_controls(awb_mode=mode)
        assert controls['AwbEnable'] is True, (
            "AwbEnable must be sent explicitly for every preset so switching "
            "back FROM manual re-enables auto white balance."
        )
        assert controls['AwbMode'] == enum_value
        assert 'ColourGains' not in controls

    def test_preset_mode_is_case_and_whitespace_tolerant(self, fake_libcamera):
        controls = build_awb_controls(awb_mode=' Cloudy ')
        assert controls['AwbMode'] == _FakeEnum.Cloudy

    def test_manual_disables_awb_and_sets_gains(self, fake_libcamera):
        controls = build_awb_controls(awb_mode='manual',
                                      awb_red_gain='1.5', awb_blue_gain=3)
        assert controls['AwbEnable'] is False
        assert controls['ColourGains'] == (1.5, 3.0)
        assert 'AwbMode' not in controls

    def test_exposure_included_when_given(self, fake_libcamera):
        controls = build_awb_controls(awb_mode='daylight', exp_compensation=-2)
        assert controls['ExposureValue'] == -2

    def test_exposure_omitted_when_none(self, fake_libcamera):
        controls = build_awb_controls(awb_mode='daylight')
        assert 'ExposureValue' not in controls

    def test_unknown_mode_falls_back_to_auto(self, fake_libcamera):
        controls = build_awb_controls(awb_mode='banana')
        assert controls['AwbEnable'] is True
        assert controls['AwbMode'] == _FakeEnum.Auto

    def test_default_mode_is_auto(self, fake_libcamera):
        """No awb_mode given -> Auto, matching rpicam-hello. The old
        Daylight default pinned the search to 5500-6500 K (Arducam red)."""
        controls = build_awb_controls()
        assert controls['AwbMode'] == _FakeEnum.Auto

    def test_returns_empty_without_libcamera(self, monkeypatch):
        monkeypatch.setattr(vm, 'libcamera', None)
        assert build_awb_controls(awb_mode='manual') == {}


@pytest.mark.unit
class TestSetCameraControlsMerge:
    """Partial live updates merge into the stream-held state so a red-gain-
    only change keeps the current mode."""

    def _stream(self):
        stream = PiCamera2Stream.__new__(PiCamera2Stream)
        stream.logger = MagicMock()
        stream.camera = MagicMock()
        stream._awb_state = {'awb_mode': 'daylight', 'awb_red_gain': 2.0,
                             'awb_blue_gain': 2.0, 'exp_compensation': -2}
        return stream

    def test_partial_update_merges(self, fake_libcamera):
        stream = self._stream()
        stream._awb_state['awb_mode'] = 'manual'
        assert stream.set_camera_controls({'awb_red_gain': 4.0}) is True
        controls = stream.camera.set_controls.call_args[0][0]
        assert controls['AwbEnable'] is False
        assert controls['ColourGains'] == (4.0, 2.0)
        assert stream._awb_state['awb_red_gain'] == 4.0

    def test_mode_switch_back_to_preset_reenables_awb(self, fake_libcamera):
        stream = self._stream()
        stream._awb_state['awb_mode'] = 'manual'
        stream.set_camera_controls({'awb_mode': 'auto'})
        controls = stream.camera.set_controls.call_args[0][0]
        assert controls['AwbEnable'] is True
        assert controls['AwbMode'] == _FakeEnum.Auto

    def test_exp_compensation_live(self, fake_libcamera):
        stream = self._stream()
        stream.set_camera_controls({'exp_compensation': 3})
        controls = stream.camera.set_controls.call_args[0][0]
        assert controls['ExposureValue'] == 3

    def test_returns_false_without_libcamera(self, monkeypatch):
        monkeypatch.setattr(vm, 'libcamera', None)
        stream = self._stream()
        assert stream.set_camera_controls({'awb_red_gain': 4.0}) is False
        stream.camera.set_controls.assert_not_called()


@pytest.mark.unit
class TestVideoStreamDelegation:
    def test_delegates_to_backend(self, fake_libcamera):
        vs = VideoStream.__new__(VideoStream)
        vs.logger = MagicMock()
        vs.stream = MagicMock()
        vs.stream.set_camera_controls.return_value = True
        assert vs.set_camera_controls({'awb_mode': 'auto'}) is True
        vs.stream.set_camera_controls.assert_called_once_with({'awb_mode': 'auto'})

    def test_returns_false_when_backend_lacks_method(self):
        vs = VideoStream.__new__(VideoStream)
        vs.logger = MagicMock()
        vs.stream = object()  # e.g. WebcamStream — no set_camera_controls
        assert vs.set_camera_controls({'awb_mode': 'auto'}) is False


@pytest.mark.unit
class TestAwbModeValidator:
    def test_accepts_all_seven_case_insensitive(self):
        import configparser
        from utils.config_manager import ConfigValidator
        for mode in ('auto', 'DAYLIGHT', 'Cloudy', 'tungsten', 'fluorescent',
                     'indoor', 'Manual'):
            config = configparser.ConfigParser()
            config.add_section('Camera')
            config.set('Camera', 'awb_mode', mode)
            ok, errors = ConfigValidator.validate_awb_mode(config)
            assert ok, f"'{mode}' should be valid: {errors}"

    def test_rejects_garbage(self):
        import configparser
        from utils.config_manager import ConfigValidator
        config = configparser.ConfigParser()
        config.add_section('Camera')
        config.set('Camera', 'awb_mode', 'sunset')
        ok, errors = ConfigValidator.validate_awb_mode(config)
        assert not ok
        assert 'awb_mode' in errors['Camera']

    def test_absent_key_skipped(self):
        import configparser
        from utils.config_manager import ConfigValidator
        config = configparser.ConfigParser()
        config.add_section('Camera')
        ok, errors = ConfigValidator.validate_awb_mode(config)
        assert ok and errors == {}

    def test_bad_mode_fails_full_config_load(self, tmp_path):
        from pathlib import Path
        from utils.config_manager import ConfigValidator
        source = Path(__file__).resolve().parents[2] / 'config' / 'GENERAL_CONFIG.ini'
        import configparser
        config = configparser.ConfigParser()
        config.read(source)
        config.set('Camera', 'awb_mode', 'sunset')
        bad = tmp_path / 'bad_awb.ini'
        with open(bad, 'w') as handle:
            config.write(handle)
        with pytest.raises(Exception) as excinfo:
            ConfigValidator.load_and_validate_config(bad)
        assert 'awb_mode' in str(excinfo.value)


@pytest.mark.unit
class TestLensCorrection:
    """_open_camera: auto white balance corrected for the lens through the
    sensor's own tuning file."""

    @pytest.fixture
    def picamera2(self, monkeypatch):
        cam2 = MagicMock()
        cam2.side_effect = lambda *a, **k: MagicMock(camera_properties={'Model': 'imx296'})
        self.awb = {'sensitivity_r': 1.0, 'sensitivity_b': 1.0}
        self.tuning = {'algorithms': [{'rpi.awb': self.awb}]}
        cam2.load_tuning_file.return_value = self.tuning
        cam2.find_tuning_algo.return_value = self.awb
        monkeypatch.setattr(vm, 'Picamera2', cam2, raising=False)
        return cam2

    def _open(self, red, blue):
        stub = MagicMock()
        return PiCamera2Stream._open_camera(stub, 0, red, blue), stub.logger

    def test_no_correction_opens_the_camera_as_before(self, picamera2):
        self._open(1.0, 1.0)
        assert picamera2.call_args_list == [((0,), {})]
        picamera2.load_tuning_file.assert_not_called()

    def test_correction_goes_into_the_tuning_of_this_sensor(self, picamera2):
        self._open(0.55, 1.06)
        picamera2.load_tuning_file.assert_called_once_with('imx296.json')
        picamera2.find_tuning_algo.assert_called_once_with(self.tuning, 'rpi.awb')
        assert self.awb == {'sensitivity_r': 0.55, 'sensitivity_b': 1.06}
        assert picamera2.call_args_list == [((0,), {}), ((0,), {'tuning': self.tuning})]

    def test_first_camera_is_closed_and_libcamera_not_asked_for_the_list(self, picamera2):
        """global_camera_info() before opening makes libcamera ignore the
        tuning; a camera left open makes the second open fail."""
        first = MagicMock(camera_properties={'Model': 'imx296'})

        def open_camera(*args, **kwargs):
            if 'tuning' in kwargs:
                first.close.assert_called_once()
                return 'corrected'
            return first
        picamera2.side_effect = open_camera
        assert self._open(0.55, 1.06)[0] == 'corrected'
        picamera2.global_camera_info.assert_not_called()

    def test_no_tuning_file_still_gives_a_camera(self, picamera2):
        picamera2.load_tuning_file.side_effect = RuntimeError('Tuning file not found')
        camera, logger = self._open(0.55, 1.06)
        assert camera.camera_properties['Model'] == 'imx296'
        camera.close.assert_not_called()
        logger.error.assert_called_once()


@pytest.mark.unit
class TestRotationResolution:
    """Camera rotation (v3.11.1): the historical hardcoded 180 flip belongs
    to the classic enclosure (HQ/CM3 mounted upside down); GS (imx296)
    OWL 3.0 mounts are upright. [Camera] rotation = 0|180 always wins."""

    def _resolve(self, rotation, model):
        stub = MagicMock()
        return PiCamera2Stream._resolve_rotation(stub, rotation, model)

    def test_auto_is_upright_for_imx296(self):
        assert self._resolve('auto', 'imx296') == 0

    @pytest.mark.parametrize('model', ['imx477', 'imx708', 'imx219', None])
    def test_auto_keeps_legacy_flip_for_other_sensors(self, model):
        assert self._resolve('auto', model) == 180

    def test_explicit_zero_wins_over_model(self):
        assert self._resolve('0', 'imx477') == 0

    def test_explicit_180_wins_over_model(self):
        assert self._resolve('180', 'imx296') == 180

    def test_int_input_accepted(self):
        assert self._resolve(180, 'imx296') == 180

    def test_invalid_value_falls_back_to_auto(self):
        assert self._resolve('90', 'imx296') == 0
        assert self._resolve('sideways', 'imx477') == 180


def _surface(red=1.0, blue=1.0, level=140.0, noise=0.0, size=(480, 640)):
    """A plain surface as the camera would show it: green at `level`, red and
    blue off by the given factors (1.0 = grey)."""
    frame = np.empty((*size, 3), np.float32)
    frame[:, :, 0] = level / blue
    frame[:, :, 1] = level
    frame[:, :, 2] = level / red
    if noise:
        frame += np.random.default_rng(1).normal(0, noise, frame.shape)
    return np.clip(frame, 0, 255).astype(np.uint8)


def _paddock(size=(480, 640)):
    """Green plants on brown soil, in patches."""
    rng = np.random.default_rng(2)
    frame = np.empty((*size, 3), np.uint8)
    frame[:] = (60, 90, 120)
    for _ in range(60):
        y, x = int(rng.integers(0, size[0] - 40)), int(rng.integers(0, size[1] - 40))
        frame[y:y + 40, x:x + 40] = (50, 150, 60)
    return frame


@pytest.mark.unit
class TestMeasureWhiteCard:
    def test_a_grey_card_reads_as_balanced(self):
        red, blue = measure_white_card(_surface())
        assert red == pytest.approx(1.0, abs=0.01) and blue == pytest.approx(1.0, abs=0.01)

    def test_a_cast_is_reported_as_what_red_and_blue_are_missing(self):
        red, blue = measure_white_card(_surface(red=1.3, blue=0.8))
        assert red == pytest.approx(1.3, abs=0.02) and blue == pytest.approx(0.8, abs=0.02)

    def test_sensor_noise_and_a_shadow_across_the_card_do_not_stop_it(self):
        frame = _surface(red=1.2, blue=0.9, noise=6.0).astype(np.float32)
        frame *= np.linspace(0.8, 1.15, frame.shape[1], dtype=np.float32)[None, :, None]
        red, blue = measure_white_card(np.clip(frame, 0, 255).astype(np.uint8))
        assert red == pytest.approx(1.2, abs=0.04) and blue == pytest.approx(0.9, abs=0.04)

    def test_a_low_resolution_frame_is_measured_too(self):
        assert measure_white_card(_surface(noise=5.0, size=(240, 320))) is not None

    def test_a_paddock_is_not_a_card(self):
        assert measure_white_card(_paddock()) is None

    def test_a_card_that_only_half_fills_the_middle_is_not_measured(self):
        frame = _paddock()
        frame[:, :320] = _surface()[:, :320]
        assert measure_white_card(frame) is None

    @pytest.mark.parametrize('level', [12.0, 252.0])
    def test_too_dark_or_blown_out_is_not_measured(self, level):
        assert measure_white_card(_surface(level=level)) is None

    @pytest.mark.parametrize('frame', [None, MagicMock(), np.zeros((480, 640), np.uint8),
                                       np.zeros((20, 20, 3), np.uint8)])
    def test_anything_that_is_not_a_colour_frame_is_not_measured(self, frame):
        assert measure_white_card(frame) is None


class _Request:
    def make_array(self, _name):
        return np.zeros((2, 2, 3), np.uint8)

    def get_metadata(self):
        return {'ExposureTime': 1000}

    def release(self):
        pass


class _ScriptedCamera:
    """capture_request follows a script of 'frame' and 'timeout'; when the
    script runs out the stream is told to stop. Every call is recorded."""

    def __init__(self, stream, script, start_fails=0):
        self.stream, self.script, self.start_fails = stream, list(script), start_fails
        self.calls = []

    def capture_request(self, wait=None):
        self.calls.append(('capture', wait))
        step = self.script.pop(0)
        if not self.script:
            self.stream.stopped.set()
        if step == 'timeout':
            raise TimeoutError
        return _Request()

    def cancel_all_and_flush(self):
        self.calls.append('cancel')

    def stop(self):
        self.calls.append('stop')

    def start(self):
        self.calls.append('start')
        if self.start_fails:
            self.start_fails -= 1
            raise RuntimeError('sensor not answering')

    def close(self):
        self.calls.append('close')


@pytest.mark.unit
class TestLostStream:
    """A Pi camera that stops sending frames is restarted in place, and a
    stop never waits behind a capture call that will not return."""

    def _stream(self, script, camera=_ScriptedCamera, **kwargs):
        stream = PiCamera2Stream.__new__(PiCamera2Stream)
        stream.logger = MagicMock()
        stream.stopped, stream.condition, stream.lock = vm.Event(), vm.Condition(), vm.Lock()
        stream.frame = stream.frame_metadata = stream.last_frame_at = None
        stream.frame_available = stream._stream_lost = False
        stream.camera = camera(stream, script, **kwargs)
        return stream

    def test_no_frame_restarts_the_stream_and_frames_carry_on(self):
        stream = self._stream(['frame', 'timeout', 'timeout', 'frame'])
        stream.update()
        calls = stream.camera.calls
        assert [c for c in calls if c != ('capture', vm.FRAME_WAIT_S)] == \
            ['cancel', 'stop', 'start', 'cancel', 'stop', 'start', 'stop'], calls
        assert calls[:2] == [('capture', vm.FRAME_WAIT_S)] * 2, 'each frame is waited for with a limit'
        assert stream.frame_available and stream._stream_lost is False
        assert stream.logger.warning.call_count == 1, 'one line for the loss, not one a second'

    def test_a_failed_restart_is_tried_again(self, monkeypatch):
        monkeypatch.setattr(vm, 'FRAME_WAIT_S', 0.01)
        stream = self._stream(['timeout', 'timeout', 'frame'], start_fails=1)
        stream.update()
        assert stream.camera.calls.count('start') == 2 and stream.frame_available

    def test_picamera2_without_a_cancel_call_still_restarts(self):
        class OldCamera(_ScriptedCamera):
            cancel_all_and_flush = None

        stream = self._stream(['timeout', 'frame'], camera=OldCamera)
        stream.update()
        assert [c for c in stream.camera.calls if isinstance(c, str)] == ['stop', 'start', 'stop']

    def test_stop_cancels_the_waiting_capture_before_it_stops(self, monkeypatch):
        monkeypatch.setattr(vm.time, 'sleep', lambda _s: None)
        stream = self._stream(['frame'])
        stream.thread = MagicMock()
        stream.stop()
        assert stream.camera.calls == ['cancel', 'stop', 'close']

    def test_restarts_itself_only_while_the_capture_thread_lives(self):
        stream = self._stream(['frame'])
        stream.thread = MagicMock()
        stream.thread.is_alive.return_value = True
        wrapper = VideoStream.__new__(VideoStream)
        wrapper.stream = stream
        assert wrapper.restarts_itself() is True
        stream.thread.is_alive.return_value = False
        assert wrapper.restarts_itself() is False
        wrapper.stream = object()          # a USB camera has no such thing
        assert wrapper.restarts_itself() is False
