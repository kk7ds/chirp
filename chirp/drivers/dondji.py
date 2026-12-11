# Copyright 2026 赵昕 BG8ADW
#
# CHIRP driver for the Quansheng UV-K5/K6 V3 running Dondji (叮咚鸡) firmware.
#
# Dondji is based on F4HWN 5.3.1 and keeps the UV-K5 clone framing, a session
# timestamp and the same 0xB190-byte SPI layout used by the F4HWN port.  The
# transport, tone codec and clone loops are shared with chirp.drivers.uvk5;
# this driver only describes what is different: 1024 channels, UTF-8 names,
# the Dondji attribute layout and an upload range that stops before the
# settings (0xA000) and calibration (0xB000) areas.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from chirp import chirp_common, directory, bitwise
from chirp.drivers import uvk5
from chirp.drivers.uvk5_cn import gb2312_charset

MEM_SIZE = 0x00B190
PROG_SIZE = 0x0090E0
MEM_BLOCK = 0x80

STEPS = [2.5, 5, 6.25, 10, 12.5, 25, 8.33, 0.01, 0.05, 0.1, 0.25, 0.5,
         1, 1.25, 9, 15, 20, 30, 50, 100, 125, 200, 250, 500]

POWER_LEVELS = [
    chirp_common.PowerLevel("USER = < 20mW to 5W", watts=0.000),
    chirp_common.PowerLevel("LOW 1 = < 20mW", watts=0.020),
    chirp_common.PowerLevel("LOW 2 = 125mW", watts=0.125),
    chirp_common.PowerLevel("LOW 3 = 250mW", watts=0.250),
    chirp_common.PowerLevel("LOW 4 = 500mW", watts=0.500),
    chirp_common.PowerLevel("LOW 5 = 1W", watts=1.00),
    chirp_common.PowerLevel("MID = 2W", watts=2.00),
    chirp_common.PowerLevel("HIGH = 5W", watts=5.00),
]

DONDJI_MEM_FORMAT = """
struct {
  ul32 freq;
  ul32 offset;
  u8 rxcode;
  u8 txcode;
  u8 txcodeflag:4, rxcodeflag:4;
  u8 modulation:4, offsetDir:4;
  u8 __U1:1, txLock:1, busyLock:1, txpower:3, bandwidth:1, fRev:1;
  u8 __U2:4, dtmf_pttid:3, dtmf_decode:1;
  u8 step;
  u8 __U3;
} channel[1024];

struct {
  char name[16];
} channelname[1024];

struct {
  u8 __UNUSED04:3, compander:2, band:3;
  u8 scanlist;
} ch_attr[1031];
"""


@directory.register
@directory.detected_by(uvk5.UVK5Radio)
class DondjiRadio(uvk5.UVK5RadioBase):
    """Quansheng UV-K5/K6 (Dondji)"""

    VENDOR = "Quansheng"
    MODEL = "UV-K5"
    VARIANT = "Dondji"
    _expanded_limits = True
    BAUD_RATE = 38400

    mem_size = MEM_SIZE
    prog_size = PROG_SIZE
    read_block = MEM_BLOCK
    write_block = MEM_BLOCK
    NAME_ENCODING = 'utf-8'

    @classmethod
    def k5_approve_firmware(cls, firmware):
        return firmware.startswith(("BD1AHN", "Dondji"))

    def _read_mem_block(self, serport, offset, length):
        serport.timeout = 2.0
        return uvk5._readmem(serport, offset, length)

    def _write_mem_block(self, serport, data, offset):
        serport.timeout = 6.0
        return uvk5._writemem(serport, data, offset)

    def process_mmap(self):
        self._memobj = bitwise.parse(DONDJI_MEM_FORMAT, self._mmap)

    def get_raw_memory(self, number):
        return repr(self._memobj.channel[number - 1])

    @staticmethod
    def _band(freq):
        if freq < 108_000_000:
            return 0
        if freq < 137_000_000:
            return 1
        if freq < 174_000_000:
            return 2
        if freq < 350_000_000:
            return 3
        if freq < 400_000_000:
            return 4
        if freq < 470_000_000:
            return 5
        return 6

    @staticmethod
    def _power_index(power):
        if power is None:
            return 2
        label = str(power).strip().lower()
        aliases = {"high": 7, "mid": 6, "medium": 6, "low": 2, "user": 0}
        try:
            target = float(power)
        except (TypeError, ValueError):
            target = None
        if target is not None:
            # A PowerLevel built without watts has 0 dBm but a useful label
            # (e.g. CSV "High"/"Low"); prefer the label in that case.
            if abs(target) < 1e-9 and label in aliases:
                return aliases[label]
            for i, level in enumerate(POWER_LEVELS):
                if abs(float(level) - target) < 0.01:
                    return i
            if target:
                return min(range(len(POWER_LEVELS)),
                           key=lambda i: abs(float(POWER_LEVELS[i]) - target))
        if label in aliases:
            return aliases[label]
        return 2

    @staticmethod
    def _step_index(step):
        for i, value in enumerate(STEPS):
            if abs(value - float(step)) < 1e-9:
                return i
        return 0

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_settings = False
        rf.has_bank = False
        rf.has_ctone = True
        rf.has_rx_dtcs = True
        rf.has_dtcs_polarity = True
        rf.valid_dtcs_codes = uvk5.DTCS_CODES
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_cross_modes = ["Tone->Tone", "Tone->DTCS", "DTCS->Tone",
                                "->Tone", "->DTCS", "DTCS->", "DTCS->DTCS"]
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_tuning_steps = STEPS
        rf.valid_modes = ["FM", "NFM", "AM", "NAM", "USB"]
        rf.valid_bands = [(18_000_000, 1_300_000_000)]
        rf.valid_duplexes = ["", "-", "+"]
        rf.valid_skips = []
        rf.valid_name_length = 15
        rf.valid_characters = chirp_common.CHARSET_ASCII + gb2312_charset()
        rf.memory_bounds = (1, 1024)
        rf.valid_special_chans = []
        return rf

    def _get_tone(self, mem, _mem):
        if (int(_mem.rxcodeflag) >= len(uvk5.TMODES) or
                int(_mem.txcodeflag) >= len(uvk5.TMODES)):
            mem.tmode = ""
            return
        super()._get_tone(mem, _mem)
        # split_tone_decode() only fills the RX side for TSQL/DTCS.
        # Mirror it so the UI and a later encode see the same tone.
        if mem.tmode == "TSQL":
            mem.rtone = mem.ctone
        elif mem.tmode == "DTCS":
            mem.rx_dtcs = mem.dtcs

    def get_memory(self, number):
        mem = chirp_common.Memory()
        if isinstance(number, str):
            raise KeyError(number)
        ch = number - 1
        if ch < 0 or ch >= 1024:
            raise KeyError(number)
        mem.number = number

        _mem = self._memobj.channel[ch]
        if int(_mem.freq) in (0, 0xFFFFFFFF):
            mem.empty = True
            mem.freq = 0
            mem.offset = 0
            mem.duplex = ""
            mem.tuning_step = 2.5
            mem.mode = "FM"
            mem.power = POWER_LEVELS[2]
            return mem

        mem.freq = int(_mem.freq) * 10
        mem.offset = int(_mem.offset) * 10
        offset_dir = int(_mem.offsetDir)
        if offset_dir == 1:
            mem.duplex = "+"
        elif offset_dir == 2:
            mem.duplex = "-"
        else:
            mem.duplex = ""
            mem.offset = 0

        step = int(_mem.step)
        mem.tuning_step = STEPS[step] if step < len(STEPS) else 2.5

        mod = int(_mem.modulation)
        narrow = int(_mem.bandwidth)
        if mod == 0:
            mem.mode = "NFM" if narrow else "FM"
        elif mod == 1:
            mem.mode = "NAM" if narrow else "AM"
        elif mod == 2:
            mem.mode = "USB"
        else:
            mem.mode = "FM"

        pwr = int(_mem.txpower)
        mem.power = POWER_LEVELS[pwr] if pwr < len(POWER_LEVELS) \
            else POWER_LEVELS[2]

        raw = bytes(self._memobj.channelname[ch].get_raw())
        mem.name = self._decode_name(raw)

        self._get_tone(mem, _mem)
        return mem

    def set_memory(self, mem):
        ch = mem.number - 1
        if ch < 0 or ch >= 1024:
            raise KeyError(mem.number)
        _mem = self._memobj.channel[ch]
        _name = self._memobj.channelname[ch]
        _attr = self._memobj.ch_attr[ch]

        if mem.empty:
            _mem.set_raw(b"\xFF" * 16)
            _name.set_raw(b"\xFF" * 16)
            _attr.set_raw(b"\xFF\xFF")
            return

        _mem.freq = int(round(mem.freq / 10))
        if mem.duplex == "+":
            _mem.offsetDir = 1
            _mem.offset = int(round(mem.offset / 10))
        elif mem.duplex == "-":
            _mem.offsetDir = 2
            _mem.offset = int(round(mem.offset / 10))
        else:
            _mem.offsetDir = 0
            _mem.offset = 0

        mode = mem.mode
        if mode in ("FM", "NFM"):
            _mem.modulation = 0
            _mem.bandwidth = 1 if mode == "NFM" else 0
        elif mode in ("AM", "NAM"):
            _mem.modulation = 1
            _mem.bandwidth = 1 if mode == "NAM" else 0
        elif mode == "USB":
            _mem.modulation = 2
            _mem.bandwidth = 0
        else:
            _mem.modulation = 0
            _mem.bandwidth = 0

        _mem.txpower = self._power_index(mem.power)
        step = mem.tuning_step if mem.tuning_step else 2.5
        _mem.step = self._step_index(step)
        self._set_tone(mem, _mem)

        name = mem.name or ""
        while len(name.encode("utf-8")) > 15:
            name = name[:-1]
        raw = name.encode("utf-8")
        _name.set_raw(raw + b"\x00" * (16 - len(raw)))

        raw_attr = bytes(_attr.get_raw())
        if raw_attr == b"\xFF\xFF":
            compander, scanlist = 0, 1
        else:
            compander = int(_attr.compander)
            scanlist = int(_attr.scanlist)
            if compander > 3:
                compander = 0
            if scanlist == 0xFF:
                scanlist = 1
        attr_byte = self._band(mem.freq) | ((compander & 0x3) << 3)
        _attr.set_raw(bytes([attr_byte, scanlist & 0xFF]))

    def validate_memory(self, mem):
        msgs = super().validate_memory(mem)
        if mem.name and len(mem.name.encode("utf-8")) > 15:
            msgs.append(chirp_common.ValidationWarning(
                "Name is longer than 15 UTF-8 bytes and will be truncated"))
        return msgs
