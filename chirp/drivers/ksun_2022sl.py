# Copyright 2026 Marcin Wolak <sq9rim@wp.pl>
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

"""CHIRP driver for KSUN 2022SL (16 ch UHF mini radio, BK4819 + FMD MCU).

Protocol reverse-engineered from the vendor CPS (JLT-B6) at 9600 8N1:
  PC  -> 02 'N19GRAM'          radio -> 06
  PC  -> 02                    radio -> 06 + 7 bytes ident
  PC  -> 06                    radio -> 06
  PC  -> 05                    radio -> 6 bytes version (= image 0xDD..0xE2)
  PC  -> 06                    radio -> 06
  read : PC 'R' aH aL 0D       radio 'W' aH aL 0D + 13 data bytes
  write: PC 'W' aH aL 0D +13B  radio 06
  end  : PC 'b'

Memory (0x00-0xE9):
  16 x 13 B channels: rx u32le, tx u32le (10 Hz units),
                      rxtone u16le, txtone u16le, flags u8
  tone: FFFF none, 0x8000|code DCS (octal code as binary), else BCD 0.1 Hz
  channel flags (bit7..0): spec_off, compander_off, scramble_off, noscan,
                           highpower, narrow, ?, bcl_off   (factory 0xFB)
  0xD0: b6 scan mode (0 carrier, 1 time), b3-2 voice (0 none, 1 CN, 2 EN),
        b1 battery save, b0 beep
  0xD1: squelch 0-9, 0xD2: TOT (0 off, n*30 s), 0xD3: VOX level (0 off, 1-9)
  0xD4: VOX delay (0.5 s steps from 0.5), 0xD7/0xD8: side key 1/2 long
  0xDD: radio ident/version block (never written by this driver)
"""

import logging
import struct

from chirp import bitwise, chirp_common, directory, errors, memmap
from chirp.settings import (RadioSetting, RadioSettingGroup, RadioSettings,
                            RadioSettingValueBoolean, RadioSettingValueInteger,
                            RadioSettingValueList)

LOG = logging.getLogger(__name__)

MEM_FORMAT = """
struct {
    ul32 rxfreq;
    ul32 txfreq;
    ul16 rxtone;
    ul16 txtone;
    u8 spec_off:1,
       compander_off:1,
       scramble_off:1,
       noscan:1,
       highpower:1,
       narrow:1,
       unknown1:1,
       bcl_off:1;
} memory[16];

// 0x00D0
struct {
    u8 unknown7:1,
       scanmode:1,
       unknown5:1,
       unknown4:1,
       voice:2,
       batsave:1,
       beep:1;
    u8 squelch;
    u8 tot;
    u8 voxlevel;
    u8 voxdelay;
    u8 unknown5_6[2];
    u8 sidekey1;
    u8 sidekey2;
    u8 unknown9_c[4];
} settings;

// 0x00DD
u8 ident[13];
"""

MAGIC = b"\x02N19GRAM"
BLOCK = 0x0D
MEMSIZE = 0xEA
WRITE_END = 0xDD      # blocks from 0xDD (ident/version) are never written
DEFAULT_FLAGS = 0xFB
POWER_LEVELS = [chirp_common.PowerLevel("High", watts=2.0),
                chirp_common.PowerLevel("Low", watts=0.5)]
TOT_LIST = ["Off"] + ["%d s" % (30 * i) for i in range(1, 11)]
VOX_LIST = ["Off"] + [str(i) for i in range(1, 10)]
VOXD_LIST = ["%.1f s" % (0.5 * i) for i in range(1, 7)]
VOICE_LIST = ["None", "Chinese", "English"]
SCAN_LIST = ["Carrier", "Time"]
SIDEKEY_LIST = ["Off", "Monitor momentary", "Scan", "VOX", "High/Low power"]


def _read(pipe, n, what):
    data = pipe.read(n)
    if len(data) != n:
        raise errors.RadioError("Radio did not respond (%s): got %r"
                                % (what, data))
    return data


def _expect_ack(pipe, what):
    if _read(pipe, 1, what) != b"\x06":
        raise errors.RadioError("Radio did not acknowledge (%s)" % what)


def _enter_programming(radio):
    pipe = radio.pipe
    pipe.timeout = 1
    try:
        pipe.reset_input_buffer()
    except Exception:
        pass
    pipe.write(MAGIC)
    _expect_ack(pipe, "magic")
    pipe.write(b"\x02")
    ident = _read(pipe, 8, "ident")
    if ident[0:1] != b"\x06":
        raise errors.RadioError("Unexpected ident reply: %r" % ident)
    pipe.write(b"\x06")
    _expect_ack(pipe, "ident ack")
    pipe.write(b"\x05")
    version = _read(pipe, 6, "version")
    pipe.write(b"\x06")
    _expect_ack(pipe, "version ack")
    LOG.debug("ident %r version %r", ident, version)
    return version


def _read_block(pipe, addr):
    pipe.write(struct.pack(">cHB", b"R", addr, BLOCK))
    resp = _read(pipe, 4 + BLOCK, "read 0x%04X" % addr)
    if resp[:4] != struct.pack(">cHB", b"W", addr, BLOCK):
        raise errors.RadioError("Bad block header at 0x%04X: %r"
                                % (addr, resp[:4]))
    return resp[4:]


def do_download(radio):
    _enter_programming(radio)
    status = chirp_common.Status()
    status.msg = "Cloning from radio"
    status.max = MEMSIZE
    data = b""
    for addr in range(0, MEMSIZE, BLOCK):
        data += _read_block(radio.pipe, addr)
        status.cur = addr + BLOCK
        radio.status_fn(status)
    return memmap.MemoryMapBytes(data[:MEMSIZE])


def do_upload(radio):
    version = _enter_programming(radio)
    image_ver = radio.get_mmap()[0xDD:0xDD + 6]
    if version != image_ver:
        raise errors.RadioError(
            "Radio version %s does not match image %s - refusing to write"
            % (version.hex(), bytes(image_ver).hex()))
    status = chirp_common.Status()
    status.msg = "Cloning to radio"
    status.max = WRITE_END
    pipe = radio.pipe
    for addr in range(0, WRITE_END, BLOCK):
        chunk = radio.get_mmap()[addr:addr + BLOCK]
        pipe.write(struct.pack(">cHB", b"W", addr, BLOCK) + bytes(chunk))
        _expect_ack(pipe, "write 0x%04X" % addr)
        status.cur = addr + BLOCK
        radio.status_fn(status)
    pipe.write(b"b")


@directory.register
class KSUN2022SL(chirp_common.CloneModeRadio):
    """KSUN 2022SL"""
    VENDOR = "KSUN"
    MODEL = "2022SL"
    BAUD_RATE = 9600
    _memsize = MEMSIZE

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.experimental = (
            "Community driver based on a captured vendor-CPS session. "
            "Keep a backup of the original image.")
        rp.pre_download = ("Turn the radio on with the programming cable "
                           "fully inserted, then press OK.")
        rp.pre_upload = rp.pre_download
        return rp

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_settings = True
        rf.has_bank = False
        rf.has_name = False
        rf.has_tuning_step = False
        rf.has_ctone = True
        rf.has_cross = True
        rf.has_rx_dtcs = True
        rf.has_dtcs_polarity = False
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_cross_modes = ["Tone->Tone", "Tone->DTCS", "DTCS->Tone",
                                "DTCS->", "->Tone", "->DTCS", "DTCS->DTCS"]
        rf.valid_duplexes = ["", "-", "+", "split"]
        rf.valid_modes = ["FM", "NFM"]
        rf.valid_skips = ["", "S"]
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_bands = [(400000000, 470000000)]
        rf.memory_bounds = (1, 16)
        rf.can_odd_split = True
        rf.valid_tuning_steps = [2.5, 5.0, 6.25, 10.0, 12.5, 20.0, 25.0]
        return rf

    def sync_in(self):
        try:
            self._mmap = do_download(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Download failed")
            raise errors.RadioError("Failed to communicate with radio: %s"
                                    % e)
        self.process_mmap()

    def sync_out(self):
        try:
            do_upload(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Upload failed")
            raise errors.RadioError("Failed to communicate with radio: %s"
                                    % e)

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    # --- tones -------------------------------------------------------
    @staticmethod
    def _decode_tone(raw):
        v = int(raw)
        if v in (0xFFFF, 0x0000):
            return "", None, None
        if v & 0x8000:
            return "DTCS", int("%o" % (v & 0x3FFF)), "N"
        try:
            return "Tone", int("%x" % v) / 10.0, None
        except ValueError:
            LOG.warning("Unknown tone value 0x%04X", v)
            return "", None, None

    @staticmethod
    def _encode_tone(mode, val, pol):
        if mode == "Tone":
            return int("%04d" % round(val * 10), 16)
        if mode == "DTCS":
            return 0x8000 | int("%i" % val, 8)
        return 0xFFFF

    # --- memories ----------------------------------------------------
    def get_raw_memory(self, number):
        return repr(self._memobj.memory[number - 1])

    def get_memory(self, number):
        _mem = self._memobj.memory[number - 1]
        mem = chirp_common.Memory()
        mem.number = number
        rx = int(_mem.rxfreq)
        if rx in (0xFFFFFFFF, 0):
            mem.empty = True
            return mem
        mem.freq = rx * 10
        tx = int(_mem.txfreq) * 10
        if tx == mem.freq:
            mem.duplex, mem.offset = "", 0
        elif abs(tx - mem.freq) > 70000000:
            mem.duplex, mem.offset = "split", tx
        elif tx > mem.freq:
            mem.duplex, mem.offset = "+", tx - mem.freq
        else:
            mem.duplex, mem.offset = "-", mem.freq - tx
        mem.mode = "NFM" if _mem.narrow else "FM"
        mem.power = POWER_LEVELS[0 if _mem.highpower else 1]
        mem.skip = "S" if _mem.noscan else ""
        chirp_common.split_tone_decode(mem,
                                       self._decode_tone(_mem.txtone),
                                       self._decode_tone(_mem.rxtone))
        mem.extra = RadioSettingGroup("extra", "Extra")
        for name, label, inv in (("bcl_off", "Busy channel lockout", True),
                                 ("compander_off", "Compander", True),
                                 ("scramble_off", "Scramble", True),
                                 ("spec_off", "Spec code", True)):
            mem.extra.append(RadioSetting(
                name, label,
                RadioSettingValueBoolean(not bool(getattr(_mem, name)))))
        return mem

    def set_memory(self, mem):
        _mem = self._memobj.memory[mem.number - 1]
        if mem.empty:
            _mem.rxfreq = 0xFFFFFFFF
            _mem.txfreq = 0xFFFFFFFF
            _mem.rxtone = 0xFFFF
            _mem.txtone = 0xFFFF
            return
        raw = _mem.get_raw()
        if raw[-1] in (0xFF, b"\xff", "\xff"):
            _mem.set_raw(raw[:-1] + bytes([DEFAULT_FLAGS]))
        _mem.rxfreq = mem.freq // 10
        if mem.duplex == "split":
            tx = mem.offset
        elif mem.duplex == "+":
            tx = mem.freq + mem.offset
        elif mem.duplex == "-":
            tx = mem.freq - mem.offset
        else:
            tx = mem.freq
        _mem.txfreq = tx // 10
        (txmode, txval, txpol), (rxmode, rxval, rxpol) = \
            chirp_common.split_tone_encode(mem)
        _mem.txtone = self._encode_tone(txmode, txval, txpol)
        _mem.rxtone = self._encode_tone(rxmode, rxval, rxpol)
        _mem.narrow = mem.mode == "NFM"
        _mem.highpower = mem.power != POWER_LEVELS[1]
        _mem.noscan = mem.skip == "S"
        for setting in mem.extra or []:
            # extra settings are shown as "enabled", stored as "*_off" bits
            setattr(_mem, setting.get_name(), not bool(setting.value))

    # --- settings ----------------------------------------------------
    def get_settings(self):
        _s = self._memobj.settings
        basic = RadioSettingGroup("basic", "Basic Settings")

        def lst(name, label, options, idx):
            idx = idx if 0 <= idx < len(options) else 0
            basic.append(RadioSetting(name, label, RadioSettingValueList(
                options, current_index=idx)))

        basic.append(RadioSetting(
            "squelch", "Squelch level (0 = open)",
            RadioSettingValueInteger(0, 9, min(int(_s.squelch), 9))))
        lst("tot", "Time-out timer", TOT_LIST, int(_s.tot))
        lst("voxlevel", "VOX level", VOX_LIST, int(_s.voxlevel))
        lst("voxdelay", "VOX delay", VOXD_LIST, int(_s.voxdelay))
        lst("scanmode", "Scan mode", SCAN_LIST, int(_s.scanmode))
        lst("voice", "Voice prompts", VOICE_LIST, int(_s.voice))
        lst("sidekey1", "Side key 1 (long)", SIDEKEY_LIST, int(_s.sidekey1))
        lst("sidekey2", "Side key 2 (long)", SIDEKEY_LIST, int(_s.sidekey2))
        basic.append(RadioSetting("batsave", "Battery save",
                                  RadioSettingValueBoolean(bool(_s.batsave))))
        basic.append(RadioSetting("beep", "Beep tone",
                                  RadioSettingValueBoolean(bool(_s.beep))))
        return RadioSettings(basic)

    def set_settings(self, settings):
        _s = self._memobj.settings
        for element in settings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue
            name = element.get_name()
            if name in ("tot", "voxlevel", "voxdelay", "scanmode", "voice",
                        "sidekey1", "sidekey2"):
                setattr(_s, name, element.value.get_options().index(
                    str(element.value)))
            elif name in ("batsave", "beep"):
                setattr(_s, name, bool(element.value))
            elif name == "squelch":
                _s.squelch = int(element.value)
