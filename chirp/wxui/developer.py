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

import datetime
import functools
import logging
import os
import serial
import sys
import tempfile

import requests
import wx
import wx.richtext
import wx.lib.scrolledpanel

from chirp import bitwise
from chirp import util
import chirp.wxui
from chirp.wxui import common
from chirp.wxui import report

LOG = logging.getLogger(__name__)
BrowserChanged, EVT_BROWSER_CHANGED = wx.lib.newevent.NewCommandEvent()
FROZEN = getattr(sys, 'frozen', False)
developer_mode = chirp.wxui.developer_mode


def simple_diff(a, b, diffsonly=False):
    lines_a = a.split(os.linesep)
    lines_b = b.split(os.linesep)
    blankprinted = True

    diff = ""
    for i in range(0, len(lines_a)):
        try:
            line_a = lines_a[i]
        except IndexError:
            line_a = ''
        try:
            line_b = lines_b[i]
        except IndexError:
            line_b = ''
        if line_a != line_b:
            diff += "-%s%s" % (lines_a[i], os.linesep)
            diff += "+%s%s" % (lines_b[i], os.linesep)
            blankprinted = False
        elif diffsonly is True:
            if blankprinted:
                continue
            diff += os.linesep
            blankprinted = True
        else:
            diff += " %s%s" % (lines_a[i], os.linesep)
    return diff


def _hash_snapshot(memobj):
    hashes = {}

    def _visit(obj):
        if isinstance(obj, bitwise.DataElement):
            hashes[id(obj)] = obj.hash
            if isinstance(obj, bitwise.structDataElement):
                children = (child for name, child in obj.items())
            elif isinstance(obj, bitwise.arrayDataElement):
                children = iter(obj)
            else:
                children = ()
            for child in children:
                _visit(child)
        elif isinstance(obj, (list, tuple)):
            for child in obj:
                _visit(child)

    _visit(memobj)
    return hashes


class MemoryDialog(wx.Dialog):
    def __init__(self, mem, *a, **k):

        super(MemoryDialog, self).__init__(*a, **k)

        sizer = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(sizer)

        self.text = wx.richtext.RichTextCtrl(
            self, style=wx.VSCROLL | wx.HSCROLL | wx.NO_BORDER)
        self.text.SetEditable(False)
        sizer.Add(self.text, 1, wx.EXPAND)

        sizer.Add(wx.StaticLine(self), 0)

        bs = self.CreateButtonSizer(wx.OK | wx.OK_DEFAULT)
        sizer.Add(bs)

        self.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.CLOSE))

        font = wx.Font(12, wx.FONTFAMILY_MODERN, wx.FONTSTYLE_NORMAL,
                       wx.FONTWEIGHT_NORMAL)

        self.text.BeginFont(font)

        if isinstance(mem, tuple):
            mem_a, mem_b = mem
            self._diff_memories(mem_a, mem_b)
            self.SetTitle(_('Diff Raw Memories'))
        else:
            self._raw_memory(mem)
            self.SetTitle(_('Show Raw Memory'))

        self.SetSize(640, 480)
        self.Centre()

    def _raw_memory(self, mem):
        self.text.WriteText(mem)

    def _diff_memories(self, mem_a, mem_b):
        diff = simple_diff(mem_a, mem_b)

        for line in diff.split(os.linesep):
            color = None
            if line.startswith('+'):
                self.text.BeginTextColour((255, 0, 0))
                color = True
            elif line.startswith('-'):
                self.text.BeginTextColour((0, 0, 255))
                color = True
            self.text.WriteText(line)
            self.text.Newline()
            if color:
                self.text.EndTextColour()


class ChirpEditor(wx.Panel):
    def __init__(self, parent, obj, labelfmt='%s'):
        super(ChirpEditor, self).__init__(parent, )
        self._obj = obj
        self._labelfmt = labelfmt
        self._fixed_font = wx.Font(pointSize=10,
                                   family=wx.FONTFAMILY_TELETYPE,
                                   style=wx.FONTSTYLE_NORMAL,
                                   weight=wx.FONTWEIGHT_NORMAL)
        self._changed_color = wx.Colour(0, 255, 0)
        self._error_color = wx.Colour(255, 0, 0)

    def label(self, label):
        return self._labelfmt % label

    @property
    def memobj(self):
        return self._obj

    def refresh(self):
        """Called to refresh the widget from memory"""
        pass

    def set_up(self):
        wx.StaticText(self, label=repr(self))

    def _mark_changed(self, thing):
        thing.SetBackgroundColour(self._changed_color)
        tt = thing.GetToolTip()
        if not tt:
            tt = wx.ToolTip('')
            thing.SetToolTip(tt)
        tt.SetTip(_('Press enter to set this in memory'))

    def _mark_unchanged(self, thing, mem_changed=True):
        thing.SetBackgroundColour(wx.NullColour)
        thing.UnsetToolTip()
        if mem_changed:
            wx.PostEvent(self, BrowserChanged(self.GetId()))

    def _mark_error(self, thing, reason):
        tt = thing.GetToolTip()
        if not tt:
            tt = wx.ToolTip('')
            thing.SetToolTip(tt)
        tt.SetTip(reason)
        thing.SetBackgroundColour(self._error_color)

    def __repr__(self):
        addr = '0x%02x' % int(self._obj._offset)

        def typestr(c):
            return c.__class__.__name__.lower().replace('dataelement', '')

        if isinstance(self._obj, bitwise.arrayDataElement):
            innertype = list(self._obj.items())[0][1]
            return '%s[%i] (%i %s) @ %s' % (typestr(innertype),
                                            len(self._obj),
                                            innertype.size() / 8,
                                            _('bytes each'),
                                            addr)
        elif self._obj.size() % 8 == 0:
            return '%s (%i %s) @ %s' % (typestr(self._obj),
                                        self._obj.size() / 8,
                                        _('bytes'),
                                        addr)
        else:
            return '%s %s @ %s' % (self._obj.size(),
                                   _('bits'),
                                   addr)


class ChirpStringEditor(ChirpEditor):
    def set_up(self):
        sizer = wx.BoxSizer(wx.HORIZONTAL)
        self._len = len(self._obj)

        self._strentry = wx.TextCtrl(self, value=str(self._obj),
                                     style=wx.TE_PROCESS_ENTER)
        self._strentry.SetMaxLength(self._len)

        # Each char becomes two hex digits, plus one space between each
        self._hexentry = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self._hexentry.SetMaxLength(self._len * 2 + self._len - 1)
        self._hexentry.Bind(wx.EVT_KEY_DOWN, self._hex_key)
        self.hex_from_str()

        self.SetSizer(sizer)
        sizer.Add(self._strentry, 1, border=5, flag=wx.EXPAND | wx.LEFT)
        sizer.Add(self._hexentry, 1, border=5, flag=wx.EXPAND | wx.LEFT)

        self.Bind(wx.EVT_TEXT, self._edited)
        self.Bind(wx.EVT_TEXT_ENTER, self._changed)
        self._strentry.SetEditable(not FROZEN)
        self._hexentry.SetEditable(not FROZEN)

    def _hex_key(self, event):
        key = event.GetKeyCode()
        pos = self._hexentry.GetInsertionPoint()
        cur = self._hexentry.GetRange(pos, pos + 1)
        if key in (wx.WXK_DELETE, wx.WXK_BACK):
            # Don't allow delete or backspace to actually remove anything
            return
        elif chr(key) in 'ABCDEF0123456789' and cur != ' ':
            # Hex characters do the edit in place/overwrite
            self._hexentry.Replace(pos, pos + 1, chr(key))
            self.str_from_hex()
            return
        elif key in (wx.WXK_LEFT, wx.WXK_RIGHT, wx.WXK_RETURN,
                     wx.WXK_NUMPAD_ENTER):
            # Allow cursor movement
            event.Skip()

    def hex_from_str(self):
        value = self._strentry.GetValue().ljust(self._len)[:self._len]
        self._hexentry.ChangeValue(' '.join('%02X' % ord(x) for x in value))

    def str_from_hex(self):
        chars = ''.join(chr(int(x, 16))
                        for x in self._hexentry.GetValue().split(' '))
        self._strentry.ChangeValue(chars)

    def refresh(self):
        self._strentry.SetValue(str(self._obj))
        self.hex_from_str()
        self._mark_unchanged(self._strentry, mem_changed=False)

    def _edited(self, event):
        entry = self._strentry
        if event.GetEventObject() == entry:
            self.hex_from_str()
        value = entry.GetValue()
        if len(value) == len(self._obj):
            self._mark_changed(entry)
        else:
            self._mark_error(entry, _('Length must be %i') % len(self._obj))

    @common.error_proof()
    def _changed(self, event):
        entry = self._strentry
        value = entry.GetValue()
        self._obj.set_value(value)
        self._mark_unchanged(entry)
        LOG.debug('Set value: %r' % value)


class ChirpIntegerEditor(ChirpEditor):
    def set_up(self):
        sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.SetSizer(sizer)

        hexdigits = (self._obj.size() / 4) + (self._obj.size() % 4 and 1 or 0)
        bindigits = self._obj.size()

        self._editors = {_('Hex'): (16, '{:0%iX}' % hexdigits),
                         _('Dec'): (10, '{:d}'),
                         _('Bin'): (2, '{:0%ib}' % bindigits)}
        self._entries = {}
        for name, (base, fmt) in self._editors.items():
            label = wx.StaticText(self, label=name)
            entry = wx.TextCtrl(self, value=fmt.format(int(self._obj)),
                                style=wx.TE_PROCESS_ENTER)
            entry.SetFont(self._fixed_font)
            entry.SetEditable(not FROZEN)
            sizer.Add(label, 0, wx.ALIGN_CENTER)
            sizer.Add(entry, 1, flag=wx.EXPAND)
            self._entries[name] = entry

            entry.Bind(wx.EVT_TEXT, functools.partial(self._edited,
                                                      base=base))
            entry.Bind(wx.EVT_TEXT_ENTER, functools.partial(self._changed,
                                                            base=base))

    def refresh(self):
        for name, (base, fmt) in self._editors.items():
            self._entries[name].SetValue(fmt.format(int(self._obj)))
            self._mark_unchanged(self._entries[name],
                                 mem_changed=False)

    def _edited(self, event, base=10):
        entry = event.GetEventObject()
        others = {n: e for n, e in self._entries.items()
                  if e != entry}

        try:
            val = int(entry.GetValue(), base)
            assert val >= 0, _('Value must be zero or greater')
            assert val < pow(2, self._obj.size()), \
                _('Value does not fit in %i bits') % self._obj.size()
        except (ValueError, AssertionError) as e:
            self._mark_error(entry, str(e))
            return
        else:
            self._mark_changed(entry)

        for name, entry in others.items():
            base, fmt = self._editors[name]
            entry.ChangeValue(fmt.format(val))

    @common.error_proof()
    def _changed(self, event, base=10):
        entry = event.GetEventObject()
        val = int(entry.GetValue(), base)
        self._obj.set_value(val)
        self._mark_unchanged(entry)
        LOG.debug('Set value: %r' % val)


class ChirpBCDEditor(ChirpEditor):
    def set_up(self):
        sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.SetSizer(sizer)
        self._entry = wx.TextCtrl(self, value=str(int(self._obj)),
                                  style=wx.TE_PROCESS_ENTER)
        self._entry.SetFont(self._fixed_font)
        self._entry.SetEditable(not FROZEN)
        sizer.Add(self._entry, 1, wx.EXPAND)
        self._entry.Bind(wx.EVT_TEXT, self._edited)
        self._entry.Bind(wx.EVT_TEXT_ENTER, self._changed)

    def refresh(self):
        self._entry.SetValue(str(int(self._obj)))
        self._mark_unchanged(self._entry,
                             mem_changed=False)

    def _edited(self, event):
        entry = event.GetEventObject()
        try:
            val = int(entry.GetValue())
            digits = self._obj.size() // 4
            assert val >= 0, _('Value must be zero or greater')
            assert len(entry.GetValue()) == digits, \
                _('Value must be exactly %i decimal digits') % digits
        except (ValueError, AssertionError) as e:
            self._mark_error(entry, str(e))
        else:
            self._mark_changed(entry)

    @common.error_proof()
    def _changed(self, event):
        entry = event.GetEventObject()
        val = int(entry.GetValue())
        self._obj.set_value(val)
        self._mark_unchanged(entry)
        LOG.debug('Set Value: %r' % val)


class ChirpBrowserPanel(wx.lib.scrolledpanel.ScrolledPanel):
    def __init__(self, parent, memobj):
        super(ChirpBrowserPanel, self).__init__(parent)
        self._sizer = wx.FlexGridSizer(3)
        self._sizer.AddGrowableCol(2)
        self.SetSizer(self._sizer)
        self.SetupScrolling()
        self._parent = parent
        self._memobj = memobj
        self._tree_path = None
        self._editors = {}
        self._editor_labels = {}
        self._saved_changed_color = wx.Colour(255, 240, 190)
        self._initialized = False

    def add_editor(self, name, editor):
        self._editors[name] = editor
        editor.Bind(EVT_BROWSER_CHANGED, self._panel_changed)

    def _panel_changed(self, event):
        wx.PostEvent(self, BrowserChanged(self.GetId()))

    def _initialize(self, memobj, labelfmt='%s'):
        for name, obj in memobj.items():
            editor = None
            if isinstance(obj, bitwise.arrayDataElement):
                if isinstance(obj[0], bitwise.charDataElement):
                    editor = ChirpStringEditor(self, obj)
                elif isinstance(obj[0], bitwise.bcdDataElement):
                    editor = ChirpBCDEditor(self, obj)
                else:
                    self._parent.add_sub_panel(name, obj, self)
                    editor = ChirpEditor(self, obj)
            elif isinstance(obj, bitwise.intDataElement):
                editor = ChirpIntegerEditor(self, obj, labelfmt=labelfmt)
            elif isinstance(obj, bitwise.structDataElement):
                self._parent.add_sub_panel(name, obj, self)
            elif isinstance(obj, bitwise.bcdDataElement):
                editor = ChirpBCDEditor(self, obj)
            if editor:
                self.add_editor(name, editor)
        self._initialized = True

    def add_sub_panel(self, name, obj, parent):
        # This just forwards until we get to the browser
        self._parent.add_sub_panel(name, obj, parent)

    def selected(self):
        fixed_font = wx.Font(pointSize=12,
                             family=wx.FONTFAMILY_TELETYPE,
                             style=wx.FONTSTYLE_NORMAL,
                             weight=wx.FONTWEIGHT_NORMAL)
        fixed_font = wx.Font(wx.FontInfo().Family(wx.FONTFAMILY_TELETYPE))
        if self._memobj is None:
            LOG.warning('Driver has no memory object to expose')
            self._initialized = True
        elif not self._initialized:
            self._initialize(self._memobj)
            addr = wx.StaticText(
                self,
                label='0x%06x' % self._memobj.get_offset())
            addr.SetFont(fixed_font)
            label = wx.StaticText(self)
            pos = wx.StaticText(
                self, label='%i bits (%i bytes) at 0x%06x-0x%06x' % (
                    self._memobj.size(),
                    self._memobj.size() // 8,
                    self._memobj.get_offset(),
                    self._memobj.get_offset() + self._memobj.size() // 8))
            self._sizer.Add(addr, 0, wx.ALIGN_LEFT)
            self._sizer.Add(label, 1, wx.ALIGN_CENTER)
            self._sizer.Add(pos, 2, flag=wx.EXPAND)

            for name, editor in self._editors.items():
                addr = wx.StaticText(
                    self,
                    label='0x%06x' % editor.memobj.get_offset())
                addr.SetFont(fixed_font)
                editor.set_up()
                label = wx.StaticText(self, label=editor.label(name))
                tt = wx.ToolTip(repr(editor))
                label.SetFont(fixed_font)
                label.SetToolTip(tt)
                self._editor_labels[name] = label

                self._sizer.Add(addr, 0, border=5,
                                flag=wx.ALIGN_LEFT | wx.BOTTOM | wx.TOP)
                self._sizer.Add(label, 0, border=5,
                                flag=wx.ALIGN_CENTER | wx.ALL)
                self._sizer.Add(editor, 1, border=5,
                                flag=wx.EXPAND | wx.BOTTOM | wx.TOP)
                self._mark_saved_change(name, editor)
        else:
            self.refresh()

        self._update_tree_status()
        self._sizer.Layout()
        self.FitInside()

    def refresh(self):
        self._update_tree_status()
        if not self._initialized:
            return

        for name, editor in self._editors.items():
            editor.refresh()
            self._mark_saved_change(name, editor)

        self._sizer.Layout()
        self.FitInside()

    def _update_tree_status(self):
        self._parent.update_page_status(self)

    def _mark_saved_change(self, name, editor):
        baseline = self._parent.hash_baseline.get(id(editor.memobj))
        changed = baseline is not None and editor.memobj.hash != baseline

        label = self._editor_labels.get(name)
        if label:
            font = label.GetFont()
            font.SetWeight(wx.FONTWEIGHT_BOLD if changed else
                           wx.FONTWEIGHT_NORMAL)
            label.SetFont(font)

        color = self._saved_changed_color if changed else wx.NullColour
        for child in editor.GetChildren():
            if isinstance(child, wx.TextCtrl):
                child.SetBackgroundColour(color)
                child.Refresh()


class ChirpRadioBrowser(common.ChirpEditor, common.ChirpSyncEditor):
    def __init__(self, radio, *a, **k):
        super(ChirpRadioBrowser, self).__init__(*a, **k)
        self._loaded = False
        self._radio = radio
        self._features = radio.get_features()

        self._treebook = ChirpBrowserTreeBook(self, radio._memobj)

        view = self._treebook._get_tree_ctrl()
        view.SetMinClientSize((250, 0))

        self._treebook.Bind(wx.EVT_TREEBOOK_PAGE_CHANGED,
                            self.page_selected)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self._treebook, 1, wx.EXPAND)
        self.SetSizer(sizer)

    def selected(self):
        if self._loaded:
            self._treebook.CurrentPage.selected()
            return

        self.start_wait_dialog(_('Building Radio Browser'))
        self._loaded = True
        try:
            self._treebook.add_sub_panel('%s %s' % (self._radio.VENDOR,
                                                    self._radio.MODEL),
                                         self._radio._memobj, self._treebook)
        except Exception as e:
            LOG.exception('Failed to load browser: %s' % e)
            common.error_proof.show_error(_('Failed to load radio browser'))
        finally:
            self.stop_wait_dialog()
        if self._treebook.GetPageCount():
            self._treebook.ExpandNode(0)
            # Recalculate the treebook's controller size after populating it.
            # Otherwise the tree can retain the narrow size from its initial
            # empty layout until the window is resized.
            self._treebook.SendSizeEvent()

    def page_selected(self, event):
        page = self._treebook.GetPage(event.GetSelection())
        page.selected()

    def refresh(self):
        for index in range(self._treebook.GetPageCount()):
            self._treebook.GetPage(index).refresh()

    def saved(self):
        self._treebook.saved()
        self.refresh()


class ChirpBrowserTreeBook(wx.Treebook):
    def __init__(self, parent, memobj):
        super(ChirpBrowserTreeBook, self).__init__(parent)
        self._memobj = memobj
        self.hash_baseline = _hash_snapshot(memobj)
        self._page_items = {}

    def saved(self):
        self.hash_baseline = _hash_snapshot(self._memobj)

    def _get_tree_ctrl(self):
        try:
            return self.GetTreeCtrl()
        except AttributeError:
            # https://github.com/wxWidgets/Phoenix/issues/918
            return self.GetChildren()[0]

    def add_sub_panel(self, name, memobj, parent):
        LOG.debug('Adding sub panel for %s' % name)
        page = ChirpBrowserPanel(self, memobj)
        if parent != self:
            page._tree_path = parent._tree_path + (name,)
        else:
            page._tree_path = (name,)
        page.Bind(EVT_BROWSER_CHANGED, self._page_changed)
        if parent != self:
            pos = self.FindPage(parent)
            self.InsertSubPage(pos, page, name)
            self.ExpandNode(pos)
        else:
            self.AddPage(page, name)
        self._page_items[id(page)] = self._find_tree_item(page._tree_path)
        self.update_page_status(page)

    def _find_tree_item(self, path):
        tree = self._get_tree_ctrl()
        item = tree.GetRootItem()
        for name in path:
            child, cookie = tree.GetFirstChild(item)
            while child.IsOk():
                if tree.GetItemText(child) == name:
                    item = child
                    break
                child, cookie = tree.GetNextChild(item, cookie)
            else:
                return None
        return item

    def update_page_status(self, page):
        item = self._page_items.get(id(page))
        if item is None or not item.IsOk():
            return

        baseline = self.hash_baseline.get(id(page._memobj))
        changed = baseline is not None and page._memobj.hash != baseline
        self._get_tree_ctrl().SetItemBold(item, changed)

    def _page_changed(self, event):
        wx.PostEvent(self, common.EditorChanged(self.GetId()))


class FakeSerial(serial.SerialBase):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._fake_buf = bytearray()

    @property
    def in_waiting(self):
        return len(self._fake_buf)

    def write(self, buf):
        LOG.debug('Fake serial write:\n%s' % util.hexprint(buf))

    def read(self, count=None):
        if count is None:
            count = len(self._fake_buf)
        data = self._fake_buf[:count]
        self._fake_buf = self._fake_buf[count:]
        LOG.debug('Fake serial read %i: %s', count, util.hexprint(data))
        return data

    def flush(self):
        LOG.debug('Fake serial flushed')


class FakeAT778(FakeSerial):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        from chirp.drivers import anytone778uv
        self._emulated = anytone778uv.RetevisRT95vox

    def write(self, buf):
        if buf == b'PROGRAM':
            self._fake_buf.extend(buf + b'QX\x06')
        elif buf == b'\x02':
            model = list(self._emulated.ALLOWED_RADIO_TYPES.keys())[0]
            version = self._emulated.ALLOWED_RADIO_TYPES[model][0]
            self._fake_buf.extend(buf + b'\x49%7.7s\x00%6.6s\x06' % (
                model.encode().ljust(7, b'\x00'),
                version.encode().ljust(6, b'\x00')))
        else:
            raise Exception('Full clone not implemented')
        super().write(buf)


class FakeEchoSerial(FakeSerial):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._buf = []

    def write(self, buf):
        super().write(buf)
        self._buf.extend(b for b in buf)

    def read(self, count):
        super().read(count)
        try:
            return bytes([self._buf.pop(0)])
        except IndexError:
            LOG.warning('Empty echo buffer')
            return b''


class FakeErrorOpenSerial(FakeSerial):
    def __init__(self, *a, **k):
        raise Exception('Failed open')


class IsssueModuleLoadError(Exception):
    pass


class IssueModuleLoader:
    def __init__(self, parent):
        self._parent = parent
        report.ensure_session()
        self.session = report.SESSION

    def get_attachments_from_issue(self, issue_num):
        r = self.session.get(
            'https://chirpmyradio.com/issues/%i.json' % issue_num,
            params={'include': 'attachments'})
        LOG.debug('Fetched attachments for issue %i (status %s)' % (
            issue_num, r.status_code))
        r.raise_for_status()
        issue = r.json()['issue']
        allowed_states = ['New', 'In Progress', 'Resolved', 'Incomplete',
                          'Blocked']
        if issue['status']['is_closed']:
            # If it was closed in the last two weeks, consider the case where
            # a user is waiting for the next build
            recently_closed = (
                datetime.datetime.fromisoformat(issue['closed_on'][:-1]) >
                (datetime.datetime.now() - datetime.timedelta(days=14)))
        else:
            recently_closed = False
        valid = (issue['status']['name'] in allowed_states
                 and not issue['status']['is_closed']) or recently_closed
        LOG.debug('Issue valid=%s recently_closed=%s state=%s' % (
            valid, recently_closed, issue['status']['name']))
        if not valid:
            LOG.warning('Issue %i is in state %s', issue_num, issue['status'])
            raise IsssueModuleLoadError(
                _('Issue %i is not in a valid state to load '
                  'modules. It is highly recommended that you not '
                  'attempt to manually load modules from this '
                  'issue as it is likely to cause problems.') % issue_num)
        return [a for a in issue['attachments'] if
                a['filename'].endswith('.py') and
                a.get('content_type', '').startswith('text/') and
                a['filesize'] < (256 * 1024)]

    def get_user_is_developer(self, uid):
        r = self.session.get('https://chirpmyradio.com/users/%i.json' % uid,
                             params={'include': 'memberships'})
        LOG.debug('Fetched info for user %i (status %s)',
                  uid, r.status_code)
        r.raise_for_status()
        data = r.json()
        try:
            membership = data['user']['memberships'][0]
        except IndexError:
            LOG.debug('User %s(%i) has no roles', data['user']['login'], uid)
            return False
        roles = [r['name'] for r in membership['roles']]
        return 'Developer' in roles or 'Manager' in roles

    def get_attachment_from_user(self, issue, attachments):
        attachment_strings = {
            '%s from %s (%s)' % (a['filename'],
                                 a['author']['name'],
                                 a['created_on']): a
            for a in sorted(attachments, key=lambda a: a['created_on'])
            }
        choices = list(attachment_strings.keys())
        choice = wx.GetSingleChoice(
            _('Choose the module to load from issue %i:') % issue,
            _('Available modules'),
            choices,
            len(choices) - 1,
            parent=self._parent)
        if choice:
            isdev = self.get_user_is_developer(
                attachment_strings[choice]['author']['id'])
            if not isdev:
                r = wx.MessageBox(
                    _('The author of this module is not a recognized '
                      'CHIRP developer. It is recommended that you not '
                      'load this module as it could pose a security risk. '
                      'Proceed anyway?'), _('Security Risk'),
                    wx.YES_NO | wx.NO_DEFAULT)
                if r != wx.YES:
                    return
            return attachment_strings[choice]

    def run(self):
        msg = _('This will load a module from a website issue')
        issue = wx.GetNumberFromUser(msg,
                                     _('Issue number:'),
                                     _('Load module from issue'),
                                     0, 0, 999999, parent=self._parent)
        if issue < 0:
            return

        try:
            attachments = self.get_attachments_from_issue(issue)
        except IsssueModuleLoadError as e:
            LOG.exception('Failed to load module from issue %i: %s' % (
                issue, e))
            raise
        except Exception as e:
            LOG.exception('Failed to load attachments from %i: %s' % (
                issue, e))
            raise Exception('Unable to load modules from that issue')
        LOG.debug('Found %i valid module attachments from issue %i' % (
            len(attachments), issue))
        if not attachments:
            wx.MessageBox(_('No modules found in issue %i') % issue,
                          _('No modules found'),
                          wx.ICON_WARNING)
            return
        attachment = self.get_attachment_from_user(issue, attachments)
        if not attachment:
            return
        LOG.debug('User chose attachment %s' % attachment)

        LOG.debug('Fetching attachment URL %s' % attachment['content_url'])
        r = requests.get(attachment['content_url'])
        modfile = tempfile.mktemp('.py', 'loaded-%i-' % attachment['id'])
        trailer = ('\n\n# Loaded from issue %i attachment %i: %s\n' % (
            issue, attachment['id'], attachment['content_url']))
        with open(modfile, 'wb') as f:
            f.write(r.content)
            f.write(trailer.encode())

        LOG.debug('Wrote attachment to %s' % modfile)
        return modfile
