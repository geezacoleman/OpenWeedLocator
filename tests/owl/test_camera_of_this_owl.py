"""How the camera of this OWL is fitted: auto_rotation (what rotation = auto
means for its mount) and the white balance correction for its lens. From
GEOMETRY.ini, or built in on a factory unit."""

import configparser
import io
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import owl as owl_module
from utils.config_manager import GEOMETRY_KEYS, strip_geometry_keys
from utils.mqtt_manager import OWLMQTTPublisher


@pytest.mark.parametrize('rotation, mounted, used', [
    ('auto', '180', '180'),
    ('auto', '0', '0'),
    ('auto', None, 'auto'),        # no entry: the camera model decides, as before
    ('auto', 'sideways', 'auto'),
    ('auto', '', 'auto'),
    ('0', '180', '0'),             # a rotation chosen on the dashboard wins
    ('180', '0', '180'),
])
def test_rotation_used_by_the_camera(owl_factory, config_factory, input_dir, rotation, mounted, used):
    overrides = [('Camera', 'rotation', rotation)]
    if mounted is not None:
        overrides.append(('Camera', 'auto_rotation', mounted))
    owl = owl_factory(config_factory(overrides=overrides), input_file_or_directory=str(input_dir))
    assert owl.camera_rotation == used


@pytest.mark.parametrize('red, blue, used', [
    (None, None, (1.0, 1.0)),      # no entry: the standard auto, as before
    ('0.55', '1.06', (0.55, 1.06)),
    ('0.55', None, (0.55, 1.0)),
])
def test_white_balance_correction_reaches_the_camera(owl_factory, config_factory, input_dir,
                                                     monkeypatch, red, blue, used):
    overrides = [('Camera', key, value) for key, value in
                 (('awb_red_correction', red), ('awb_blue_correction', blue)) if value is not None]
    owl = owl_factory(config_factory(overrides=overrides), input_file_or_directory=str(input_dir))
    assert owl.awb_correction == used

    stream = MagicMock(frame_width=416, frame_height=320)
    monkeypatch.setattr(owl_module, 'VideoStream', stream)
    owl.setup_media_source(None)
    assert stream.call_args.kwargs['awb_correction'] == used


@pytest.mark.allow_errors
@pytest.mark.parametrize('value', ['0', '-1', '50', 'nan', 'red', ''])
def test_a_bad_correction_is_not_used(owl_factory, config_factory, input_dir, value):
    owl = owl_factory(config_factory(overrides=[('Camera', 'awb_red_correction', value)]),
                      input_file_or_directory=str(input_dir))
    assert owl.awb_correction == (1.0, 1.0)


@pytest.fixture
def factory_unit(monkeypatch, tmp_path):
    marker = tmp_path / 'factory'
    marker.write_text('factory\n')
    monkeypatch.setenv('OWL_FACTORY_MARKER', str(marker))


def test_a_factory_unit_has_them_built_in(factory_unit, owl_factory, config_factory, input_dir):
    """A unit built before these keys existed gets them with an update."""
    owl = owl_factory(config_factory(), input_file_or_directory=str(input_dir))
    assert owl.camera_rotation == '180'
    assert owl.awb_correction == (0.55, 1.06)


def test_what_was_set_on_a_factory_unit_wins(factory_unit, owl_factory, config_factory, input_dir):
    config = config_factory(overrides=[
        ('Camera', 'rotation', '0'), ('Camera', 'awb_red_correction', '0.7'),
        ('Camera', 'awb_mode', 'manual'), ('Camera', 'awb_red_gain', '1.17')])
    owl = owl_factory(config, input_file_or_directory=str(input_dir))
    assert owl.camera_rotation == '0'
    assert owl.awb_correction == (0.7, 1.06)
    assert (owl.awb_mode, owl.awb_red_gain) == ('manual', 1.17), 'locked colours are kept'


def test_a_self_built_owl_is_not_changed(owl_factory, config_factory, input_dir):
    owl = owl_factory(config_factory(), input_file_or_directory=str(input_dir))
    assert owl.camera_rotation == 'auto'
    assert owl.awb_correction == (1.0, 1.0)


def test_profiles_never_carry_them():
    """They belong to the OWL. In a profile they would turn and recolour the
    picture of every OWL the profile is loaded on."""
    own = {'auto_rotation': '180', 'awb_red_correction': '0.55', 'awb_blue_correction': '1.06'}
    assert set(own) <= GEOMETRY_KEYS
    assert strip_geometry_keys({'Camera': {'rotation': 'auto', **own}}) == {'Camera': {'rotation': 'auto'}}

    config = configparser.ConfigParser()
    config.read_dict({'Camera': {'rotation': 'auto', **own}})
    out = io.StringIO()
    OWLMQTTPublisher._write_config_without_geometry(SimpleNamespace(), config, out)
    assert out.getvalue().split() == ['[Camera]', 'rotation', '=', 'auto']
