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

import copy
import logging

import wx
import wx.dataview

from chirp import settings
from chirp.wxui import common

LOG = logging.getLogger(__name__)


class ChirpSettingsEdit(common.ChirpEditor):
    def __init__(self, radio, *a, **k):
        super(ChirpSettingsEdit, self).__init__(*a, **k)

        self._radio = radio
        self._settings = None

        sizer = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(sizer)

        self._group_control = wx.Treebook(self, style=wx.LB_LEFT)
        self._group_control.GetTreeCtrl().SetMinSize((250, -1))
        sizer.Add(self._group_control, 1, wx.EXPAND)
        self._group_control.GetTreeCtrl().Bind(wx.EVT_KEY_DOWN,
                                               self._key)
        self._group_control.Bind(wx.EVT_TREEBOOK_PAGE_CHANGING,
                                 self._page_changing)
        self._group_control.Bind(wx.EVT_TREEBOOK_PAGE_CHANGED,
                                 self._click)

        self._initialized = False
        self._restore_selection = None

    def _page_changing(self, event):
        """Keep a child selected when its parent is clicked

        If one of a parent group's children is already selected, then
        selecting the parent (which has no settings of its own) should
        not move away from that child.
        """
        page = event.GetSelection()
        old = event.GetOldSelection()
        if (0 <= page < self._group_control.GetPageCount() and
                not self._page_has_settings(page) and
                self._is_descendant(old, page)):
            LOG.debug('Keeping child page %s selected instead of parent %s',
                      old, page)
            event.Veto()
            return
        event.Skip()

    def _click(self, event):
        # This has to eat this event in order to avoid unfocusing the
        # treeview while clicking to start keyboard nav.
        self._jump_to_content(event.GetSelection())

    def _page_has_settings(self, page):
        return self._group_control.GetPage(page).has_settings

    def _is_descendant(self, page, ancestor):
        """Return True if page is somewhere below ancestor in the tree"""
        if not 0 <= page < self._group_control.GetPageCount():
            return False
        while page >= 0:
            page = self._group_control.GetPageParent(page)
            if page == ancestor:
                return True
        return False

    def _jump_to_content(self, page):
        """Show content when a parent page has none of its own

        Some groups only exist to hold other groups, so their page has no
        settings to show. When one of those is selected, jump to the
        first child page with settings instead of displaying a blank
        page.
        """
        if not 0 <= page < self._group_control.GetPageCount():
            return
        target = page
        while not self._page_has_settings(target):
            target = self._first_child_page(target)
            if target is None:
                return
        if target == page:
            return
        self._expand_to(target)
        self._group_control.ChangeSelection(target)

    def _first_child_page(self, page):
        """Return the index of the first child page of page, if any"""
        for i in range(page + 1, self._group_control.GetPageCount()):
            if self._group_control.GetPageParent(i) == page:
                return i
        return None

    def _expand_to(self, page):
        """Expand the tree so that page is visible"""
        parent = self._group_control.GetPageParent(page)
        while parent != wx.NOT_FOUND:
            self._group_control.ExpandNode(parent)
            parent = self._group_control.GetPageParent(parent)

    def _expand_first_level(self):
        """Expand top-level groups that have children

        Deeper groups stay collapsed until the user expands them.
        """
        for i in range(self._group_control.GetPageCount()):
            if (self._group_control.GetPageParent(i) == wx.NOT_FOUND and
                    self._first_child_page(i) is not None):
                self._group_control.ExpandNode(i)

    def _key(self, event):
        if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self._group_control.GetCurrentPage().SetFocus()
        event.Skip()

    def _initialize(self, job):
        # Close the wait dialog and let MSW settle *before* building
        # any Treebook pages below: wx.Treebook.AddPage() implicitly
        # focuses the first page it adds (like wx.Notebook does), and
        # if the "Getting settings" dialog is still alive at that
        # moment, that focus call can fail outright -- see the long
        # comment on ChirpEditor.stop_wait_dialog() for why.
        self.stop_wait_dialog()
        wx.SafeYield()

        with common.error_proof(Exception):
            if isinstance(job.result, Exception):
                raise job.result
            self._settings = job.result
            self._load_settings()
            if self._restore_selection is not None:
                self._group_control.SetSelection(self._restore_selection)
                self._restore_selection = None

            # An initial (or restored) selection may land on a group that
            # has no settings of its own, so make sure we show a page
            # with something on it.
            self._jump_to_content(self._group_control.GetSelection())

            # Belt and suspenders: explicitly (re)focus the selector
            # too, once more via a real timer tick rather than a second
            # wx.CallAfter() (same reasoning as stop_wait_dialog()).
            wx.CallLater(50, self._group_control.GetTreeCtrl().SetFocus)

    def selected(self):
        if not self._initialized:
            self._initialized = True
            self.start_wait_dialog(_('Getting settings'))
            self.do_radio(lambda job: wx.CallAfter(self._initialize, job),
                          'get_settings')

    def get_scroll_pos(self):
        return self._group_control.GetSelection()

    def set_scroll_pos(self, pos):
        try:
            self._group_control.SetSelection(pos)
        except AssertionError:
            # If we're in the middle of a load, stash the position so we will
            # restore it once we have everything.
            self._restore_selection = pos

    def refresh(self):
        self._restore_selection = self._group_control.GetSelection()
        self._group_control.DeleteAllPages()
        # Next select will re-load everything
        self._initialized = False

    def _load_settings(self):
        for group in self._settings:
            self._add_group(group)
        self._expand_first_level()
        self.Layout()

    def _add_group(self, group, parent=None):
        propgrid = common.ChirpSettingGrid(group, self._group_control)
        self.Bind(common.EVT_EDITOR_CHANGED, self._changed, propgrid)
        LOG.debug('Adding page for %s (parent=%s)' % (group.get_shortname(),
                                                      parent))
        if parent is not None:
            self._group_control.InsertSubPage(parent, propgrid,
                                              group.get_shortname())
        else:
            self._group_control.AddPage(propgrid, group.get_shortname())

        for element in group.values():
            if not isinstance(element, (settings.RadioSetting,
                                        settings.RadioSettingSubGroup)):
                self._add_group(element,
                                parent=self._group_control.FindPage(propgrid))

    def cb_copy(self, cut=False):
        pass

    def cb_paste(self, data):
        pass

    def cb_find(self, text):
        if self._settings is None:
            # Settings are still being loaded from the radio
            return False
        text = text.lower()
        props = list(self._find_properties())
        if not props:
            return False

        # Start at the row after the current selection so that repeated
        # finds advance and manual navigation is honored, wrapping around
        # at the end.
        start = 0
        current = self._current_find_position()
        if current is not None:
            for i, (page_index, page, prop) in enumerate(props):
                if (page_index, prop.GetName()) == current:
                    start = i + 1
                    break

        for page_index, page, prop in props[start:] + props[:start]:
            if text not in page.property_search_text(prop).lower():
                continue
            self._group_control.SetSelection(page_index)
            # Expand any categories around the property so it is visible
            parent = prop.GetParent()
            while parent:
                if parent.IsCategory():
                    page.propgrid.Expand(parent)
                parent = parent.GetParent()
            page.propgrid.SelectProperty(prop)
            page.propgrid.EnsureVisible(prop)
            page.propgrid.SetFocus()
            return True
        return False

    def _find_properties(self):
        """Yield ``(page_index, page, prop)`` for all setting rows"""
        for page_index in range(self._group_control.GetPageCount()):
            page = self._group_control.GetPage(page_index)
            for prop in page.propgrid.Properties:
                yield page_index, page, prop

    def _current_find_position(self):
        """Return ``(page_index, prop_name)`` of the selected row, if any"""
        page_index = self._group_control.GetSelection()
        if not 0 <= page_index < self._group_control.GetPageCount():
            return None
        page = self._group_control.GetPage(page_index)
        prop = page.propgrid.SelectedProperty
        if prop is None:
            return None
        return page_index, prop.GetName()

    def _apply_settings(self):
        try:
            for i in range(self._group_control.GetPageCount()):
                page = self._group_control.GetPage(i)
                for name, (setting, val) in page.get_setting_values().items():
                    if isinstance(setting.value, list):
                        values = setting.value
                    else:
                        values = [setting.value]
                    for j, value in enumerate(values):
                        if not value.get_mutable():
                            # Do not update immutable settings
                            continue
                        realname, index = name.split(common.INDEX_CHAR)
                        prop = page.propgrid.GetProperty(name)
                        if not prop:
                            LOG.warning('Unable to find property %s in page',
                                        name)
                            continue
                        if int(index) == j:
                            try:
                                setting[j] = val
                            finally:
                                if setting[j].get_value() != val:
                                    # setting value modified or not accepted in
                                    # validate callback, propagate back to GUI
                                    prop.SetValue(setting[j].get_value())
            return True
        except Exception as e:
            LOG.exception('Failed to apply settings')
            wx.MessageBox(str(e), _('Error applying settings'),
                          wx.OK | wx.ICON_ERROR)
            return False

    def _apply_setting_group(self, all_values, group):
        for element in group.values():
            if isinstance(element, settings.RadioSetting):
                if element.value.get_mutable():
                    element.value = \
                        all_values[group.get_name()][element.get_name()]
            else:
                self._apply_setting_group(all_values, element)

    def _set_settings_cb(self, job):
        if isinstance(job.result, Exception):
            common.error_proof.show_error(str(job.result))

    def _reload(self):
        self.refresh()
        self.selected()

    def _remove_dead_settings(self, root):
        """Remove any settings that are immutable or uninitialized"""
        for e in root.values():
            if isinstance(e, settings.RadioSetting):
                # Immutable and uninitialized settings don't get sent to the
                # radio
                for value in e:
                    if not value.get_mutable():
                        LOG.debug('Skipping immutable %s', e.get_name())
                        del root[e]
                    elif not value.initialized:
                        LOG.debug('Skipping uninitialized %s', e.get_name())
                        del root[e]
            elif isinstance(e, settings.RadioSettingGroup):
                self._remove_dead_settings(e)

    @common.error_proof()
    def _changed(self, event):
        if not self._apply_settings():
            return
        settings = copy.deepcopy(self._settings)
        for g in settings:
            self._remove_dead_settings(g)
        self.do_radio(self._set_settings_cb, 'set_settings', settings)
        wx.PostEvent(self, common.EditorChanged(self.GetId()))
        if event.reload:
            LOG.warning('Settings grid needs a reload')
            if self.radio.get_features().has_dynamic_subdevices:
                event = common.EditorRefresh(self.GetId())
                event.SetEventObject(self)
                wx.PostEvent(self, event)
            else:
                wx.CallAfter(self._reload)

    def saved(self):
        for i in range(self._group_control.GetPageCount()):
            page = self._group_control.GetPage(i)
            page.saved()


class ChirpCloneSettingsEdit(ChirpSettingsEdit,
                             common.ChirpSyncEditor):
    pass


class ChirpLiveSettingsEdit(ChirpSettingsEdit,
                            common.ChirpAsyncEditor):
    pass
