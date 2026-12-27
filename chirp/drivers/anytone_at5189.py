# Copyright 2026 Jarno Jaskari OH6KW <jarno.jaskari@gmail.com>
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
#
# AnyTone AT-5189 (QX-589) 4 m mobile.
#
# Reverse engineered from USB captures of the OEM software, with the help
# of an AI assistant (Claude), and tested on two radios by the author.
#
# The clone protocol is the same as the AnyTone 778UV family, so the
# serial helpers from anytone778uv are reused. The memory layout is
# different (32-byte channel records at 0x2000, 8-character names,
# 100 Hz frequency units), so it has its own MEM_FORMAT.
#
# Memory map (16 KiB image):
#   0x0010  model string "QX-589V"
#   0x0100  256 channel flag bytes, 0xFF = empty
#   0x0220  Function Setup settings
#   0x03E0  two 16-character starting display lines
#   0x2000  256 channel records x 32 bytes

import logging
import struct

from chirp import bitwise, chirp_common, directory, errors, memmap
from chirp.drivers import anytone778uv as at778
from chirp.settings import (MemSetting, RadioSettingGroup, RadioSettings,
                            RadioSettingValueBoolean, RadioSettingValueList,
                            RadioSettingValueMap, RadioSettingValueString)

LOG = logging.getLogger(__name__)

MEM_FORMAT = """
#seekto 0x0010;
char model[7];

#seekto 0x0100;
struct {
  u8 unknown1:3,
     skip:1,
     unknown2:4;
} flags[256];

#seekto 0x0220;
struct {
  u8 display_mode;          // 0 frequency, 1 channel, 2 name
  u8 vfo_mr;                // 0 VFO, 1 MR
  u8 mr_channel;            // channel number - 1
  u8 squelch;               // 0-20
  u8 volume;                // 0-25
  u8 scan_dwell;            // 0 5s, 1 10s, 2 15s, 3 SCP2s
  u8 lock;                  // only used in channel display mode
  u8 unknown1;
  u8 backlight;             // 0 low, 1 high
  u8 unknown2[2];
  u8 tbst;                  // 0 1750, 1 2100, 2 1000, 3 1450 Hz
  u8 tot;                   // minutes, 0 = off
  u8 unknown3;
  u8 apo;                   // 0 off, 1 30 min, 2 1 h, 3 2 h
  u8 beep;
  u8 unknown4:5,
     unknown5:1,
     sq_tail:1,             // eliminate squelch tail
     sql_key:1;             // 1 squelch off, 0 squelch off momentary
  u8 bcl;                   // 0 off, 1 repeater, 2 busy
  u8 unknown6;
  u8 unknown7:4,
     inhibit_init:1,
     unknown8:1,
     inhibit_bg:1,
     inhibit_chan:1;
  u8 tail_elim;             // 0 off, 1 120 deg, 2 180 deg
  u8 txpower_mode;          // 0 60W VHF / 45W UHF, 1 25W
} settings;

#seekto 0x03E0;
char poweron1[16];
char poweron2[16];

#seekto 0x2000;
struct {
  bbcd freq[4];             // 100 Hz units
  bbcd offset[4];           // 100 Hz units
  u8 step;                  // index into STEPS
  u8 unknown1:2,
     tx_dcs_highbit:1,
     tx_dcs_invert:1,
     width:2,               // 0 = 25 kHz, 1 = 20 kHz, 2 = 12.5 kHz
     reverse:1,
     txoff:1;
  u8 talkaround:1,
     compander:1,
     rx_dcs_highbit:1,
     rx_dcs_invert:1,
     txpower:2,             // 0 = high, 1 = mid, 2 = low
     duplex:2;              // 0 = simplex, 2 = minus, 3 = plus
  u8 unknown4:4,
     rx_dcs_en:1,
     rx_ctcss_en:1,
     tx_dcs_en:1,
     tx_ctcss_en:1;
  u8 tx_ctcss;              // same tone table as the 778UV
  u8 rx_ctcss;
  u8 tx_dcs;                // low 8 bits of the DCS code index
  u8 rx_dcs;
  u8 unknown5;
  u8 signaling;             // 0x02 = 2tone, others not decoded
  u8 unknown6;
  char name[8];
  u8 unknown7[3];
  u8 scrambler;             // 0 = off, others not decoded
  u8 add_display;           // see ADD_DISPLAY
} memory[256];
"""

MEMSIZE = 0x4000
BLOCK = at778.MEMORY_RW_BLOCK_SIZE
RESP_SIZE = at778.MEMORY_RW_BLOCK_CMD_SIZE
# The OEM software starts reading at 0x0010 and writes from 0x0100 up.
READ_START = 0x0000
WRITE_START = 0x0100
NUM_CHANNELS = 250

DISPLAY_MODES = ["Frequency", "Channel", "Name"]
SCAN_DWELL = ["5s", "10s", "15s", "SCP2s"]
TBST_FREQS = ["1750 Hz", "2100 Hz", "1000 Hz", "1450 Hz"]
TOT_LIST = ["Off"] + ["%i min" % i for i in range(1, 31)]
APO_LIST = ["Off", "30 min", "1 h", "2 h"]
BCL_LIST = ["Off", "Repeater", "Busy"]
TAIL_ELIM = ["Off", "120 deg", "180 deg"]
TXPOWER_MODES = ["60W (VHF) / 45W (UHF)", "25W / 25W"]

POWER_LEVELS = [chirp_common.PowerLevel("High", watts=25),
                chirp_common.PowerLevel("Middle", watts=10),
                chirp_common.PowerLevel("Low", watts=5)]
DUPLEXES = {0: "", 2: "-", 3: "+"}
# Value 3 is not offered by the OEM software
ADD_DISPLAY = [("Off", 0), ("RSSI", 1), ("Compander", 2), ("CTS/DCS", 4),
               ("Tone", 5), ("Reverse", 6), ("Talk Around", 7),
               ("Skip", 8), ("+/-", 9)]
NAME_CHARS = chirp_common.CHARSET_ASCII
# The OEM software also offers 2.5 kHz, but stores it as 0 like 5 kHz.
STEPS = [5.0, 6.25, 8.33, 10.0, 12.5, 20.0, 25.0, 30.0, 50.0]


def _enter(radio):
    # Same handshake as at778.enter_program_mode(), but waiting only for
    # the expected number of bytes: the radio drops out of program mode
    # if it is left idle for about half a second after the ident.
    resp = at778.send_serial_command(radio.pipe, b"PROGRAM", 3)
    if not resp:
        raise errors.RadioNoResponse()
    if resp != b"QX\x06":
        raise errors.RadioError("No initial response from radio")
    ver = at778.send_serial_command(radio.pipe, b"\x02", 16)
    ok, _band = at778.check_ver(ver, radio.ALLOWED_RADIO_TYPES)
    if not ok:
        raise errors.RadioError("Radio model/version mismatch")


def _read_block(radio, addr):
    cmd = struct.pack(">BHB", 0x52, addr, BLOCK)
    resp = at778.send_serial_command(radio.pipe, cmd, RESP_SIZE)
    _hdr, data, valid = at778.parse_read_response(resp)
    if not valid or len(data) != BLOCK:
        raise errors.RadioError("Bad read response at 0x%04x" % addr)
    return data


def do_download(radio):
    data = b"\x00" * READ_START
    status = chirp_common.Status()
    status.msg = "Cloning from radio"
    status.max = MEMSIZE
    for addr in range(READ_START, MEMSIZE, BLOCK):
        data += _read_block(radio, addr)
        status.cur = addr
        radio.status_fn(status)
    return memmap.MemoryMapBytes(data)


def do_upload(radio):
    status = chirp_common.Status()
    status.msg = "Cloning to radio"
    status.max = MEMSIZE
    for addr in range(WRITE_START, MEMSIZE, BLOCK):
        cmd = at778.make_write_data_cmd(
            addr, radio.get_mmap()[addr:addr + BLOCK], BLOCK)
        resp = at778.send_serial_command(radio.pipe, cmd, 1)
        if resp != b"\x06":
            raise errors.RadioError("Radio refused block 0x%04x" % addr)
        status.cur = addr
        radio.status_fn(status)


@directory.register
class AnyToneAT5189(chirp_common.CloneModeRadio,
                    chirp_common.ExperimentalRadio):
    """AnyTone AT-5189"""
    VENDOR = "AnyTone"
    MODEL = "AT-5189"
    BAUD_RATE = 9600
    ALLOWED_RADIO_TYPES = {"QX-589": ["V101\xf0"]}

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.experimental = (
            "This driver was made from USB captures of the vendor CPS. "
            "Save a backup with the original CPS before writing to the "
            "radio.")
        return rp

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_bank = False
        rf.has_ctone = True
        rf.has_tuning_step = True
        rf.has_dtcs = True
        rf.has_dtcs_polarity = True
        rf.has_rx_dtcs = True
        rf.has_cross = True
        rf.has_offset = True
        rf.has_mode = True
        rf.has_settings = True
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_cross_modes = ["Tone->Tone", "DTCS->", "->DTCS",
                                "Tone->DTCS", "DTCS->Tone", "->Tone",
                                "DTCS->DTCS"]
        rf.valid_tones = list(at778.TONE_MAP_TONE_TO_VAL)
        rf.valid_dtcs_codes = chirp_common.ALL_DTCS_CODES
        rf.valid_duplexes = list(DUPLEXES.values()) + ["off"]
        rf.valid_modes = ["FM", "NFM"]
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_skips = ["", "S"]
        rf.valid_name_length = 8
        rf.valid_characters = NAME_CHARS
        rf.valid_bands = [(66000000, 88000000)]
        rf.valid_tuning_steps = STEPS
        rf.memory_bounds = (1, NUM_CHANNELS)
        return rf

    def sync_in(self):
        try:
            _enter(self)
            self._mmap = do_download(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Download failed")
            raise errors.RadioError("Failed to download: %s" % e)
        finally:
            at778.exit_program_mode(self.pipe)
        self.process_mmap()

    def sync_out(self):
        try:
            _enter(self)
            do_upload(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Upload failed")
            raise errors.RadioError("Failed to upload: %s" % e)
        finally:
            at778.exit_program_mode(self.pipe)

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def get_settings(self):
        _set = self._memobj.settings
        basic = RadioSettingGroup("basic", "Function Setup")
        dealer = RadioSettingGroup("dealer", "Dealer Settings")

        def add_list(group, name, label, options):
            raw = int(getattr(_set, name))
            if not 0 <= raw < len(options):
                LOG.warning("Unknown value %i for %s", raw, name)
                raw = 0
            rs = MemSetting("settings." + name, label,
                            RadioSettingValueList(options, current_index=raw))
            group.append(rs)
            return rs

        def add_bool(group, name, label):
            rs = MemSetting("settings." + name, label,
                            RadioSettingValueBoolean(getattr(_set, name)))
            group.append(rs)
            return rs

        add_list(basic, "display_mode", "Display Mode", DISPLAY_MODES)
        add_list(basic, "lock", "Lock (Channel display mode)",
                 ["No Lock", "Lock"])
        add_list(basic, "vfo_mr", "VFO/MR", ["VFO", "MR"])
        add_list(basic, "mr_channel", "MR Channel",
                 [str(i) for i in range(1, NUM_CHANNELS + 1)])
        add_list(basic, "squelch", "Squelch Level",
                 [str(i) for i in range(0, 21)])
        add_list(basic, "volume", "Volume",
                 [str(i) for i in range(0, 26)])
        add_list(basic, "scan_dwell", "Scan Dwell Time", SCAN_DWELL)
        add_list(basic, "backlight", "Backlight", ["Low", "High"])
        add_list(basic, "tbst", "TBST", TBST_FREQS)
        add_list(basic, "tot", "Time Out Timer", TOT_LIST)
        add_list(basic, "apo", "Auto Power Off", APO_LIST)
        add_list(basic, "beep", "Voice Prompt", ["Beep Off", "Beep On"])
        add_list(basic, "sql_key", "SQL Key Function",
                 ["Squelch Off Momentary", "Squelch Off"])
        add_bool(basic, "sq_tail", "Eliminate Squelch Tail")
        add_list(basic, "bcl", "Busy Channel Lock-out", BCL_LIST)
        add_list(basic, "tail_elim", "Tail Eliminator", TAIL_ELIM)

        for i, name in ((1, "poweron1"), (2, "poweron2")):
            val = str(getattr(self._memobj, name)).rstrip(" \x00")
            basic.append(MemSetting(
                name, "Starting display line %i" % i,
                RadioSettingValueString(0, 16, val, charset=NAME_CHARS)))

        warning = ("These are dealer settings. The inhibit options lock "
                   "functions on the radio, and the TX power mode depends "
                   "on the radio version and its internal setup.")
        for name, label in (
                ("inhibit_chan", "Inhibit To Setup Channel Data"),
                ("inhibit_bg", "Inhibit To Setup Background Operations"),
                ("inhibit_init", "Inhibit To Initialize")):
            add_bool(dealer, name, label).set_warning(warning,
                                                      safe_value=False)
        add_list(dealer, "txpower_mode", "Choose TX Power",
                 TXPOWER_MODES).set_warning(warning)

        return RadioSettings(basic, dealer)

    def set_settings(self, settings):
        settings.apply_to(self._memobj)

    def get_raw_memory(self, number):
        return (repr(self._memobj.flags[number - 1]) +
                repr(self._memobj.memory[number - 1]))

    def _is_empty(self, number):
        return self._memobj.flags[number - 1].get_raw() == b"\xff"

    def get_memory(self, number):
        mem = chirp_common.Memory()
        mem.number = number
        if self._is_empty(number):
            mem.empty = True
            return mem
        _mem = self._memobj.memory[number - 1]
        mem.freq = int(_mem.freq) * 100
        mem.offset = int(_mem.offset) * 100
        mem.duplex = DUPLEXES.get(int(_mem.duplex), "")
        if _mem.txoff:
            mem.duplex = "off"
            mem.offset = 0
        mem.name = str(_mem.name).rstrip(" \x00")
        # 20 kHz is shown as FM and kept as long as the mode stays FM
        mem.mode = "NFM" if _mem.width == 2 else "FM"
        step = int(_mem.step)
        mem.tuning_step = STEPS[step] if step < len(STEPS) else 5.0
        pwr = int(_mem.txpower)
        mem.power = POWER_LEVELS[pwr if pwr < len(POWER_LEVELS) else 2]
        mem.skip = "S" if self._memobj.flags[number - 1].skip else ""
        self._get_tones(mem, _mem)

        mem.extra = RadioSettingGroup("extra", "Extra")
        for name, label in (("reverse", "Reverse"),
                            ("talkaround", "Talk Around"),
                            ("compander", "Compander")):
            mem.extra.append(MemSetting(
                name, label, RadioSettingValueBoolean(getattr(_mem, name))))
        add_display = int(_mem.add_display)
        known = add_display in [v for _k, v in ADD_DISPLAY]
        if not known:
            LOG.warning("Unknown additional display value %i", add_display)
        value = RadioSettingValueMap(ADD_DISPLAY, add_display if known else 0)
        # Not editable if unknown, so that the raw value is kept
        value.set_mutable(known)
        mem.extra.append(MemSetting(
            "add_display", "Additional Display", value))
        return mem

    def _get_tones(self, mem, _mem):
        tx = rx = ("", None, None)
        if _mem.tx_dcs_en:
            tx = ("DTCS",
                  at778.dtcs_code_bits_to_val(int(_mem.tx_dcs_highbit),
                                              int(_mem.tx_dcs)),
                  "R" if _mem.tx_dcs_invert else "N")
        elif _mem.tx_ctcss_en:
            tx = ("Tone", at778.ctcss_tone_bits_to_val(_mem.tx_ctcss), None)
        if _mem.rx_dcs_en:
            rx = ("DTCS",
                  at778.dtcs_code_bits_to_val(int(_mem.rx_dcs_highbit),
                                              int(_mem.rx_dcs)),
                  "R" if _mem.rx_dcs_invert else "N")
        elif _mem.rx_ctcss_en:
            rx = ("Tone", at778.ctcss_tone_bits_to_val(_mem.rx_ctcss), None)
        chirp_common.split_tone_decode(mem, tx, rx)

    def _set_tones(self, mem, _mem):
        tx, rx = chirp_common.split_tone_encode(mem)
        for prefix, (mode, val, pol) in (("tx", tx), ("rx", rx)):
            setattr(_mem, prefix + "_ctcss_en", mode == "Tone")
            setattr(_mem, prefix + "_dcs_en", mode == "DTCS")
            ctcss = dcs = hibit = 0
            if mode == "Tone":
                ctcss = at778.ctcss_code_val_to_bits(val)
            elif mode == "DTCS":
                dcs, hibit = at778.dtcs_code_val_to_bits(val)
            setattr(_mem, prefix + "_ctcss", ctcss)
            setattr(_mem, prefix + "_dcs", dcs)
            setattr(_mem, prefix + "_dcs_highbit", hibit)
            setattr(_mem, prefix + "_dcs_invert",
                    mode == "DTCS" and pol == "R")

    def set_memory(self, mem):
        idx = mem.number - 1
        _mem = self._memobj.memory[idx]
        _flag = self._memobj.flags[idx]
        if mem.empty:
            _flag.set_raw(b"\xff")
            _mem.set_raw(b"\x00" * 32)
            return
        if self._is_empty(mem.number) or not mem.extra:
            # Same defaults the OEM software uses for a new channel. Also
            # used for a channel copied from another radio model, so that
            # it does not inherit the options of the channel it replaces.
            _mem.set_raw(b"\x00" * 32)
            _flag.set_raw(b"\xcf")
            _mem.step = STEPS.index(8.33)
            _mem.add_display = 1          # RSSI
        _mem.freq = mem.freq // 100
        _mem.name = mem.name.ljust(8)[:8]
        _mem.txoff = mem.duplex == "off"
        if mem.duplex != "off":
            # TX off is a separate flag, so a stored shift is left alone
            _mem.duplex = {v: k for k, v in DUPLEXES.items()}[mem.duplex]
            _mem.offset = mem.offset // 100 if _mem.duplex else 0
        _mem.txpower = POWER_LEVELS.index(mem.power) if mem.power else 2
        if mem.mode == "NFM":
            _mem.width = 2
        elif _mem.width == 2:
            _mem.width = 0
        if mem.tuning_step in STEPS:
            _mem.step = STEPS.index(mem.tuning_step)
        _flag.skip = mem.skip == "S"
        self._set_tones(mem, _mem)
        for setting in mem.extra:
            if setting.value.get_mutable():
                setting.apply_to_memobj(_mem)
