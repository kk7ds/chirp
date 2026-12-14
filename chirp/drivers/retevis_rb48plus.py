# Copyright 2026 Matthew Veno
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

"""Retevis RB48 Plus (RB48P) 30-channel GMRS radio.

The clone protocol is the RB28/RB48 family's (PHOGR magic, R/W blocks at
9600 baud), but the memory layout is different: tones are stored as 16-bit
values rather than indexes, busy-channel lockout is a per-channel flag, and
the settings are at different offsets.

The radio erases its whole configuration when a write session starts, so
every upload must cover the complete image (0x000-0x35F).
"""

import functools
import logging

from chirp import (
    bitwise,
    chirp_common,
    directory,
    errors,
    kenwood_tone,
)
from chirp.drivers import retevis_rb28
from chirp.settings import (
    MemSetting,
    RadioSetting,
    RadioSettingGroup,
    RadioSettings,
    RadioSettingValueBoolean,
    RadioSettingValueInteger,
    RadioSettingValueInvertedBoolean,
    RadioSettingValueMap,
)

LOG = logging.getLogger(__name__)

MEM_FORMAT = """
struct {
  lbcd rxfreq[4];
  lbcd txfreq[4];
  ul16 rxtone;
  ul16 txtone;
  u8 audio:2,         // CPS "Audio" option, meaning unknown
     highpower:1,
     wide:1,
     bcl:1,
     unknown_c:3;
  u8 unknown_d[3];    // bytes D-F hold settings in some records
} memory[30];

#seekto 0x002D;
struct {
  u8 unknown_2d:2,
     micgain:1,
     batmode:1,
     save:1,
     beep:1,
     voice:2;
  u8 squelch;
  u8 tot;
} basic;

#seekto 0x003E;
u8 voxl;
u8 voxd;

#seekto 0x005D;
u8 keylock;

#seekto 0x006D;
u8 warnmode;
u8 chnumber;

#seekto 0x007E;
u8 novibrate;

#seekto 0x009D;
u8 wxalert;

#seekto 0x00AD;
u8 unknown_ad:2,
   ste:1,
   txpermit:1,
   chcopy:1,
   chhide:1,
   tailswitch:1,
   talkaround:1;
u8 priority;
u8 groupch;

#seekto 0x00BD;
u8 scan;
u8 roger;
u8 autokeylock;

#seekto 0x00CD;
u8 pfkey_up;
u8 pfkey_down;

#seekto 0x00DD;
u8 wxchnumber;
u8 calltone;

#seekto 0x01F0;
lbit scanlist[32];   // one per channel, 1 = in scan list; 30 used

#seekto 0x0320;
u8 pttid[30];
"""

# The radio's tone menu: 38 standard CTCSS tones, then DCS codes
TONES = (67.0, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5, 94.8,
         97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3,
         131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 162.2, 167.9, 173.8,
         179.9, 186.2, 192.8, 203.5, 210.7, 218.1, 225.7, 233.6, 241.8,
         250.3)

TOT_MAP = [("%i seconds" % (x * 15), x) for x in range(1, 13)]
VOICE_MAP = [("Off", 0), ("English", 2)]
VOXL_MAP = [("Off", 0)] + [(str(x), x) for x in range(1, 10)]
VOXD_MAP = [("0.5 seconds", 0), ("1.0 seconds", 1), ("1.5 seconds", 2),
            ("2.0 seconds", 3)]
WARNMODE_MAP = [("Native", 1), ("Remote", 2)]
PFKEY_MAP = [("Off", 0), ("Weather", 1), ("Warn", 2), ("Call", 3),
             ("Monitor", 4), ("Group Call", 5)]
KEYLOCK_MODE_MAP = [("Manual", 0), ("Auto", 1)]
PTTID_MAP = [("Off", 0), ("BOT", 1), ("EOT", 2)]


def do_upload(radio):
    """Upload using the RB28 family's block helpers.

    The radio erases its configuration when a write session starts, so the
    whole image is always written. The factory software reads the first
    block (unacked) before writing, and so does this.
    """
    retevis_rb28._enter_programming_mode(radio)

    status = chirp_common.Status()
    status.msg = "Uploading to radio"
    status.cur = 0
    status.max = radio._memsize

    try:
        retevis_rb28._read_block(radio, 0, radio.BLOCK_SIZE)
        for addr in range(0, radio._memsize, radio.BLOCK_SIZE_UP):
            retevis_rb28._write_block(radio, addr, radio.BLOCK_SIZE_UP)
            status.cur = addr + radio.BLOCK_SIZE_UP
            radio.status_fn(status)
    finally:
        retevis_rb28._exit_programming_mode(radio)


@directory.register
class RB48PlusRadio(retevis_rb28.RB28Radio):
    """Retevis RB48 Plus"""
    VENDOR = "Retevis"
    MODEL = "RB48"
    VARIANT = "Plus"

    TONES = TONES
    DTCS_CODES = chirp_common.DTCS_CODES
    POWER_LEVELS = [chirp_common.PowerLevel("High", watts=5.00),
                    chirp_common.PowerLevel("Low", watts=0.50)]
    VALID_BANDS = [(462000000, 468000000)]

    _magic = b"PHOGRQX"
    _fingerprint = [b"P32073\x00\xFF"]
    _upper = 30
    _frs = False
    _duplexes = ["", "+"]
    _ranges = [(0x0000, 0x0360)]
    _memsize = 0x0360

    _tone_model = kenwood_tone.KenwoodToneModel(
        dcs_base=0x2800, pol_mask=0x8000, tone_init=0xFFFF, tone_flag=0x0000)

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.info = ("The RB48 Plus has a fixed GMRS channel plan, so channel "
                   "frequencies can't be changed. Channels 8-14 are "
                   "narrowband, low power only.")
        return rp

    def get_features(self):
        rf = super().get_features()
        rf.has_dtcs_polarity = True
        rf.can_odd_split = False
        rf.valid_skips = ["", "S"]
        return rf

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def sync_out(self):
        try:
            do_upload(self)
        except errors.RadioError:
            raise
        except Exception:
            LOG.exception("Unexpected error during upload")
            raise errors.RadioError("Unexpected error communicating "
                                    "with the radio")

    def get_memory(self, number):
        _mem = self._memobj.memory[number - 1]

        mem = chirp_common.Memory()
        mem.number = number

        if _mem.rxfreq.get_raw() in (b"\xFF" * 4, b"\x00" * 4):
            mem.empty = True
            mem.immutable = ["empty"]
            return mem

        mem.freq = int(_mem.rxfreq) * 10
        txfreq = int(_mem.txfreq) * 10
        if txfreq == mem.freq:
            mem.duplex = ""
            mem.offset = 0
        else:
            mem.duplex = "+"
            mem.offset = txfreq - mem.freq

        mem.mode = "FM" if _mem.wide else "NFM"
        mem.power = self.POWER_LEVELS[0 if _mem.highpower else 1]

        self._tone_model.get_tone(_mem, mem)

        mem.skip = "" if self._memobj.scanlist[number - 1] else "S"

        mem.extra = RadioSettingGroup("Extra", "extra")
        rs = MemSetting("bcl", "Busy Channel Lockout",
                        RadioSettingValueBoolean(_mem.bcl))
        mem.extra.append(rs)
        # Stored outside the channel record, so not a MemSetting
        rs = RadioSetting("pttid", "PTT ID",
                          RadioSettingValueMap(
                              PTTID_MAP, int(self._memobj.pttid[number - 1])))
        mem.extra.append(rs)

        # Fixed GMRS channel plan
        mem.immutable = ["empty", "freq", "duplex", "offset"]
        if 8 <= number <= 14:
            mem.immutable += ["mode", "power"]

        return mem

    def set_memory(self, mem):
        _mem = self._memobj.memory[mem.number - 1]
        if mem.empty:
            # Channels can't be deleted; nothing to do
            return

        # Frequencies are fixed: only the per-channel options are written,
        # and the rest of the record is left as it is.
        _mem.wide = mem.mode == "FM"
        _mem.highpower = mem.power == self.POWER_LEVELS[0]

        self._tone_model.set_tone(mem, _mem)

        self._memobj.scanlist[mem.number - 1] = mem.skip != "S"

        for setting in RadioSettings(*mem.extra).apply_to(_mem):
            if setting.get_name() == "pttid" and setting.value.initialized:
                self._memobj.pttid[mem.number - 1] = int(setting.value)

    def _get_value(self, path):
        return int(functools.reduce(getattr, path.split("."), self._memobj))

    def _map_setting(self, group, path, label, options):
        group.append(MemSetting(path, label, RadioSettingValueMap(
            options, self._get_value(path))))

    def _bool_setting(self, group, path, label):
        group.append(MemSetting(path, label, RadioSettingValueBoolean(
            self._get_value(path))))

    def _int_setting(self, group, path, label, lo, hi, offset=0):
        group.append(MemSetting(path, label, RadioSettingValueInteger(
            lo, hi, self._get_value(path) - offset, offset=offset)))

    def get_settings(self):
        basic = RadioSettingGroup("basic", "Basic Settings")
        keys = RadioSettingGroup("keys", "Key Settings")
        top = RadioSettings(basic, keys)

        self._int_setting(basic, "chnumber", "Current Channel",
                          1, self._upper, offset=-1)
        self._int_setting(basic, "basic.squelch", "Squelch Level", 0, 9)
        self._map_setting(basic, "basic.tot", "Time-out Timer", TOT_MAP)
        self._map_setting(basic, "basic.voice", "Voice Prompts",
                          VOICE_MAP)
        self._bool_setting(basic, "basic.beep", "Beep")
        self._bool_setting(basic, "basic.save", "Battery Save")
        self._map_setting(basic, "voxl", "VOX Level", VOXL_MAP)
        self._map_setting(basic, "voxd", "VOX Delay", VOXD_MAP)
        self._bool_setting(basic, "scan", "Scan")
        self._bool_setting(basic, "roger", "Roger Beep")
        self._int_setting(basic, "calltone", "Call Tone", 0, 10)
        basic.append(MemSetting(
            "novibrate", "Call Vibration",
            RadioSettingValueInvertedBoolean(
                not self._get_value("novibrate"))))
        self._map_setting(basic, "warnmode", "Warn Mode",
                          WARNMODE_MAP)
        self._int_setting(basic, "wxchnumber", "NOAA Channel",
                          1, 11, offset=-1)
        self._bool_setting(basic, "wxalert", "NOAA Weather Alert")
        self._bool_setting(basic, "talkaround", "Talk Around")
        self._bool_setting(basic, "tailswitch", "QT/DQT Tail Switch")
        self._bool_setting(basic, "txpermit", "TX Permit Tone")
        self._bool_setting(basic, "ste",
                           "Squelch Tail Elimination")
        self._bool_setting(basic, "chhide", "Channel Hide")
        self._bool_setting(basic, "chcopy", "Channel Copy")
        self._map_setting(basic, "priority", "Priority Channel",
                          [("Off", 0)] + [(str(x), x)
                                          for x in range(1, 31)])
        self._map_setting(basic, "groupch", "Group Call Channel",
                          [("Off", 0)] + [(str(x), x)
                                          for x in range(1, 31)])

        self._bool_setting(keys, "keylock", "Key Lock")
        self._map_setting(keys, "autokeylock", "Key Lock Mode",
                          KEYLOCK_MODE_MAP)
        self._map_setting(keys, "pfkey_up", "Up Key Long Press",
                          PFKEY_MAP)
        self._map_setting(keys, "pfkey_down", "Down Key Long Press",
                          PFKEY_MAP)

        return top

    def set_settings(self, settings):
        settings.apply_to(self._memobj)
