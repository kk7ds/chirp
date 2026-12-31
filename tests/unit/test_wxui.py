"""Run with tox -e wxui. Other unit tests mock wx during collection."""

import os

import pytest

from chirp import settings

pytestmark = pytest.mark.native_wx


@pytest.fixture(scope='module')
def wx_app():
    # CI provides both wx and a display. A missing dependency there
    # should fail the job instead of silently skipping these tests.
    unavailable = pytest.fail if os.environ.get('CI') else pytest.skip
    try:
        import wx.lib.newevent
        import wx.propgrid
    except ImportError as exc:
        unavailable(str(exc))
    if not wx.App.IsDisplayAvailable():
        unavailable('wx requires a display')
    return wx.GetApp() or wx.App(False)


@pytest.fixture
def grid(wx_app, monkeypatch):
    import wx

    monkeypatch.setattr('builtins._', wx.GetTranslation, raising=False)
    from chirp.wxui.common import ChirpSettingGrid

    group = settings.RadioSettingGroup('radio', 'Radio')
    group.append(settings.RadioSetting(
        'fm', 'FM preset', settings.RadioSettingValueFloat(
            76, 108, 99.5, precision=1)))
    group.append(settings.RadioSetting(
        'vfo', 'Area A', settings.RadioSettingValueFreq(
            30, 999.999999, 146.52, precision=6)))
    group.append(settings.RadioSetting(
        'offset', 'Offset', settings.RadioSettingValueFreq(
            0, 599.999999, 0.6, precision=6)))

    frame = wx.Frame(None)
    try:
        yield ChirpSettingGrid(group, frame)
    finally:
        frame.Destroy()
        wx_app.Yield()


def test_select_float_settings(grid):
    import wx.propgrid as pg

    for name, precision, new in [('fm%0', 1, 101.1),
                                 ('vfo%0', 6, 146.123456)]:
        prop = grid.pg.GetPropertyByName(name)
        value = grid.get_setting_by_name(name).value
        assert isinstance(prop, pg.FloatProperty)
        # Selection used to crash before the user could type anything.
        assert grid.pg.SelectProperty(prop, True)
        assert prop.GetAttribute(pg.PG_ATTR_MIN) == value.get_min()
        assert prop.GetAttribute(pg.PG_ATTR_MAX) == value.get_max()
        assert prop.GetAttribute(pg.PG_FLOAT_PRECISION) == precision
        editor = grid.pg.GetEditorTextCtrl()
        assert float(editor.GetValue()) == float(value)
        editor.SetValue(str(new))
        grid.pg.EditorsValueWasModified()
        assert grid.pg.CommitChangesFromEditor()
        grid.pg.ClearSelection()
        assert grid.get_values()[name] == new


@pytest.mark.parametrize('name, text, limit', [
    ('fm%0', '75.99', 76.0),
    ('fm%0', '108.01', 108.0),
    ('vfo%0', '29.999999', 30.0),
    ('vfo%0', '1000.0', 999.999999),
    ('offset%0', '-0.000001', 0.0),
    ('offset%0', '600.0', 599.999999),
])
def test_float_limits(grid, name, text, limit):
    import wx.propgrid as pg

    # Avoid modal error dialogs and let the user correct the rejected edit.
    grid.pg.SetValidationFailureBehavior(
        pg.PGVFBFlags.StayInProperty if hasattr(pg, 'PGVFBFlags')
        else pg.PG_VFB_STAY_IN_PROPERTY)
    prop = grid.pg.GetPropertyByName(name)
    before = grid.get_values()[name]
    info = pg.PGValidationInfo()
    invalid = float(text)
    assert not prop.ValidateValue(invalid, info)
    assert str(invalid) in info.GetFailureMessage()

    assert grid.pg.SelectProperty(prop, True)
    grid.pg.GetEditorTextCtrl().SetValue(text)
    grid.pg.EditorsValueWasModified()
    assert not grid.pg.CommitChangesFromEditor()
    assert grid.get_values()[name] == before

    grid.pg.GetEditorTextCtrl().SetValue(str(limit))
    grid.pg.EditorsValueWasModified()
    assert grid.pg.CommitChangesFromEditor()
    assert grid.get_values()[name] == limit
