# Copyright 2022 Dan Smith <chirp@f.danplanet.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import itertools

import wx
import wx.propgrid

from chirp.drivers import icf
from chirp import util
from chirp.wxui import accessibility
from chirp.wxui import common


def _enable_scrolling(pg):
    # PropertyGrid.EnableScrolling() is inherited from wxScrolled, which
    # wxPropertyGrid did not derive from until wxWidgets 3.1.5 (i.e.
    # wxPython 4.1.0). The Linux AppImage ships 4.0.7, where the grid is
    # a plain wxControl plus a wxScrollHelper and manages its own
    # scrollbars, so there is no such method to call.
    if hasattr(pg, 'EnableScrolling'):
        pg.EnableScrolling(True, True)


class ChirpRadioInfo(common.ChirpEditor, common.ChirpSyncEditor):
    def __init__(self, radio, *a, **k):
        super(ChirpRadioInfo, self).__init__(*a, **k)

        self._radio = radio
        self._features = radio.get_features()
        self._hash_properties = {}
        self._hash_grid = None
        self._hash_font = None
        self._hash_bold_font = None
        self._hash_baseline = {}

        sizer = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(sizer)

        self._group_control = wx.Listbook(self, style=wx.LB_LEFT)
        sizer.Add(self._group_control, 1, wx.EXPAND)

        self._add_features_group()
        self._add_vendor()
        self._add_metadata()
        self._add_driver()
        self._add_memobj_hashes()

    def _add_features_group(self):
        pg = wx.propgrid.PropertyGrid(
            self, style=wx.propgrid.PG_SPLITTER_AUTO_CENTER)
        accessibility.enable_propgrid_a11y(pg, _('Radio Info: Features'))
        self._group_control.AddPage(pg, _('Features'))

        for key in self._features._valid_map.keys():
            value = getattr(self._features, key)
            if isinstance(value, list):
                value = ','.join(str(v) or _('(none)') for v in value)
            p = wx.propgrid.StringProperty(
                key, key,
                value=str(value))
            pg.Append(p)
            pg.SetPropertyReadOnly(p, True)

        pg.Sort()

    def _add_driver(self):
        pg = wx.propgrid.PropertyGrid(
            self, style=wx.propgrid.PG_SPLITTER_AUTO_CENTER)
        _enable_scrolling(pg)
        accessibility.enable_propgrid_a11y(pg, _('Radio Info: Driver'))
        self._group_control.AddPage(pg, _('Driver'))

        try:
            rclass = self._radio._orig_rclass
        except AttributeError:
            rclass = self._radio.__class__

        p = wx.propgrid.StringProperty('class', 'class',
                                       rclass.__name__)
        pg.Append(p)
        pg.SetPropertyReadOnly(p, True)
        p = wx.propgrid.StringProperty('module', 'module',
                                       rclass.__module__)
        pg.Append(p)
        pg.SetPropertyReadOnly(p, True)
        pg.Sort()

    def _add_memobj_hashes(self):
        memobj = getattr(self._radio, '_memobj', None)
        if memobj is None:
            return

        pg = wx.propgrid.PropertyGrid(
            self, style=wx.propgrid.PG_SPLITTER_AUTO_CENTER)
        _enable_scrolling(pg)
        accessibility.enable_propgrid_a11y(
            pg, _('Radio Info: Memory Hashes'))
        self._group_control.AddPage(pg, _('Memory Hashes'))
        self._hash_grid = pg
        self._hash_font = wx.Font(
            pg.GetFont().GetPointSize(), wx.FONTFAMILY_TELETYPE,
            wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL)
        self._hash_bold_font = wx.Font(
            pg.GetFont().GetPointSize(), wx.FONTFAMILY_TELETYPE,
            wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_BOLD)

        self._update_memobj_hashes(reset_baseline=True)

    def _update_memobj_hashes(self, reset_baseline=False):
        if self._hash_grid is None:
            return

        memobj = getattr(self._radio, '_memobj', None)
        if memobj is None:
            return

        all_items = itertools.chain(memobj.items(),
                                    [('entire_image', memobj)])
        hashes = {}
        for key, value in all_items:
            hash_value = getattr(value, 'hash', None)
            if hash_value is not None:
                hashes[key] = str(hash_value)

        if reset_baseline:
            self._hash_baseline = hashes.copy()

        for key, hash_value in hashes.items():
            changed = hash_value != self._hash_baseline.get(key)
            prop = self._hash_properties.get(key)
            if prop is None:
                prop = wx.propgrid.StringProperty(
                    key, key, value=hash_value)
                self._hash_grid.Append(prop)
                self._hash_grid.SetPropertyReadOnly(prop, True)
                self._hash_properties[key] = prop
            else:
                self._hash_grid.SetPropertyValue(prop, hash_value)

            prop.SetModifiedStatus(changed)
            font = self._hash_bold_font if changed else self._hash_font
            prop.GetCell(1).SetFont(font)

        self._hash_grid.Refresh()

    def refresh(self):
        self._update_memobj_hashes()

    def saved(self):
        self._update_memobj_hashes(reset_baseline=True)

    def _add_vendor(self):
        # This should really be an interface on the radio, but there
        # is only one example for the moment, so just cheat.
        if not isinstance(self._radio, icf.IcomCloneModeRadio):
            return

        pg = wx.propgrid.PropertyGrid(
            self, style=wx.propgrid.PG_SPLITTER_AUTO_CENTER)
        _enable_scrolling(pg)
        accessibility.enable_propgrid_a11y(pg, _('Radio Info: Icom'))
        self._group_control.AddPage(pg, 'Icom')

        attrs = dict(self._radio._icf_data)
        attrs.update({
            'modelid': ''.join('%02x' % util.byte_to_int(b)
                               for b in self._radio._model),
            'endframe': self._radio._endframe,
            'raw': self._radio._raw_frames,
            'memsize': '0x%X' % self._radio._memsize,
        })

        for key, value in attrs.items():
            p = wx.propgrid.StringProperty(
                key, key,
                value=str(value))
            pg.Append(p)
            pg.SetPropertyReadOnly(p, True)

        pg.Sort()

    def _add_metadata(self):
        if not self._radio.metadata:
            return

        pg = wx.propgrid.PropertyGrid(
            self, style=wx.propgrid.PG_SPLITTER_AUTO_CENTER)
        _enable_scrolling(pg)
        accessibility.enable_propgrid_a11y(pg, _('Radio Info: Image Metadata'))
        self._group_control.AddPage(pg, _('Image Metadata'))
        # Don't show the icom fields which are displayed elsewhere, and
        # don't dump the whole mem_extra blob in here
        exclude = ('modelid', 'endframe', 'raw', 'memsize',
                   'mem_extra')
        for key, value in self._radio.metadata.items():
            if key in exclude:
                continue
            p = wx.propgrid.StringProperty(key, key, value=str(value))
            pg.Append(p)
            pg.SetPropertyReadOnly(p, True)

        pg.Sort()
