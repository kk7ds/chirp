import importlib.util
import sys
from unittest import mock

import pytest

from chirp import settings


@pytest.fixture
def float_editor():
    # Other unit tests import common with a mocked wx.Panel. Load an
    # isolated copy with real base classes so we can test the overrides.
    class FloatProperty:
        ValueToString = mock.sentinel.native_formatter

        def __init__(self, label, name):
            self.SetValue = mock.Mock()
            self.SetAttribute = mock.Mock()

    wx = mock.MagicMock(Panel=object)
    wx.propgrid.FloatProperty = FloatProperty
    wx.lib.newevent.NewCommandEvent.return_value = None, None
    with mock.patch.dict(sys.modules, wx=wx):
        spec = importlib.util.find_spec('chirp.wxui.common')
        common = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(common)

    setting = settings.RadioSetting(
        'offset', 'Offset', settings.RadioSettingValueFreq(
            0, 599.999999, 0.6, precision=6))
    prop = common.ChirpSettingGrid._get_editor_float(
        None, setting, setting.value)
    return prop, setting.value, wx.propgrid


def test_float_editor_uses_native_formatting(float_editor):
    prop, _, pg = float_editor
    # Inheriting ValueToString avoids the wxPython 4.3 crash on selection.
    assert prop.ValueToString is pg.FloatProperty.ValueToString
    prop.SetValue.assert_called_once_with(0.6)
    prop.SetAttribute.assert_any_call(pg.PG_FLOAT_PRECISION, 6)
    prop.SetAttribute.assert_any_call(pg.PG_ATTR_MIN, 0.0)
    prop.SetAttribute.assert_any_call(pg.PG_ATTR_MAX, 599.999999)


def test_float_validation(float_editor, monkeypatch):
    prop, value, _ = float_editor
    monkeypatch.setattr('builtins._', lambda s: 'translated ' + s,
                        raising=False)
    info = mock.Mock()
    for valid in (None, 0, 599.999999):
        assert prop.ValidateValue(valid, info)
    info.SetFailureMessage.assert_not_called()

    for invalid in (-0.1, 599.9999991, 600.0):
        assert not prop.ValidateValue(invalid, info)
        info.SetFailureMessage.assert_called_with(
            'translated Value %s not in range 0.000000-599.999999' % invalid)
    assert float(value) == 0.6
    assert not value.changed()
