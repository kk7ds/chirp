# Copyright 2026 Linkus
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

"""Puxing PX-888 (single band UHF, not the PX-888K) management module"""

import logging

from chirp import bitwise, chirp_common, directory, errors, kenwood_tone
from chirp.drivers.puxing import puxing_prep
from chirp.drivers.wouxun_common import do_download, do_upload
from chirp.settings import InvalidValueError, MemSetting, \
    RadioSettingGroup, RadioSettings, RadioSettingValueBoolean, \
    RadioSettingValueInteger, RadioSettingValueInvertedBoolean, \
    RadioSettingValueList, RadioSettingValueMap, RadioSettingValueString

LOG = logging.getLogger(__name__)

MEM_SIZE = 0x1000
BLOCK_SIZE = 8
# Only what is defined in MEM_FORMAT is uploaded. In particular the last page
# (band limits, TX power calibration) is never written.
UPLOAD_RANGES = [
    (0x0000, 0x0C00),   # memories
    (0x0C40, 0x0C48),   # settings
    (0x0C50, 0x0C78),   # PTT ID codes, settings
    (0x0C80, 0x0CA8),   # MSK
    (0x0CB0, 0x0CB8),   # DTMF
    (0x0CC0, 0x0CE0),
    (0x0D00, 0x0D90),
    (0x0E00, 0x0EC8),   # 2-tone
    (0x0F00, 0x0FC8),   # 2-tone, converted values
]

# The radio identifies itself with its model and band limits (400-480 MHz)
IDENT = b"X888A\x40\x48"

MEM_FORMAT = """
struct {
  lbcd rx_freq[4];
  lbcd tx_freq[4];
  ul16 rxtone;
  ul16 txtone;
  u8 unknown1:2,
     pttid:2,
     unknown2:1,
     opt_signal:3;
  u8 shift:2,
     highpower:1,
     wide:1,
     scan:1,
     bcl:2,
     unknown3:1;
  u8 opt_encode;
  u8 opt_decode;
  char name[7];
  u8 name_end;
} memory[128];

#seekto 0x0C40;
struct {
  u8 unknown1:4,
     tot:4;
  u8 unknown2:4,
     squelch:4;
  u8 unknown3:4,
     vox:4;
  u8 unknown4:5,
     step:3;
  u8 ani:1,
     scan_mode:2,
     scrambler:1,
     beep:1,
     voice:1,
     unknown5:2;
  u8 light_color:2,
     backlight:2,
     unknown6:1,
     key_lock:1,
     unknown7:2;
  u8 unknown8:5,
     display:3;
} settings;

#seekto 0x0C50;
struct {
  char code[16];
} pttid[2];

#seekto 0x0C70;
struct {
  u8 keypad_unlocked:1,
     dtmf_sidetone:1,
     stun_tx_only:1,
     stun:1,
     freq_mode:1,
     pttid_type:1,
     chinese:1,
     saver:1;
  u8 priority;
  u8 unknown2:6,
     side_key:2;
  u8 unknown3:7,
     msk_type:1;
} settings2;

#seekto 0x0C80;
struct {
  char id[4];
  struct {
    char code[4];
  } calls[9];
} msk;

#seekto 0x0CB0;
struct {
  u8 unknown1:6,
     speed:2;
  u8 first_delay;
  u8 first_time;
  u8 star_time;
} dtmf;

#seekto 0x0CC0;
struct {
  char id[10];
  u8 unknown1[5];
  u8 group;
  char stun_code[10];
} dtmf_decode;

#seekto 0x0D00;
struct {
  char code[16];
} dtmf_calls[9];

#seekto 0x0E00;
struct {
  u16 freq[2];
} enc_tones[32];

#seekto 0x0E80;
struct {
  u16 freq[2];
  u8 time[4];
} dec_tones[8];

#seekto 0x0EC0;
struct {
  u8 time[3];
  u16 slow_time[2];
  u8 short_beep;
} enc_times;

// The radio also needs the values above in its own units

#seekto 0x0F00;
struct {
  u16 freq[2];
} enc_tones_conv[32];

#seekto 0x0F80;
struct {
  u16 freq[2];
  u8 time[4];
} dec_tones_conv[8];

#seekto 0x0FC0;
struct {
  u8 time[3];
  u16 slow_time[2];
} enc_times_conv;
"""

EMPTY_MEMORY = b"\xff" * 12 + b"\xff\x05\xff\xff" + b"\xff" * 8
# What the factory software writes for a new channel
NEW_MEMORY = b"\xff" * 12 + b"\xc8\x39\xff\xff" + b"\xff" * 8

# Order and values as in the factory software
TOT_OPTIONS = ["Off"] + ["%i s" % (i * 30) for i in range(1, 10)]
VOX_OPTIONS = ["Off"] + ["%i" % i for i in range(1, 10)]
SCAN_OPTIONS = ["Time", "Carrier", "Search"]
STEP_OPTIONS = ["5 kHz", "6.25 kHz", "10 kHz", "12.5 kHz", "25 kHz"]
BACKLIGHT_OPTIONS = ["Off", "Auto", "On"]
COLOR_OPTIONS = ["Purple", "Orange", "Blue"]
SIDE_KEY_OPTIONS = ["Squelch off momentary", "Send 1750 Hz",
                    "Emergency call", "Optional signalling call"]

CODE_CHARSET = "0123456789ABCD*#"
DTMF_GROUPS = [("Off", 0xFF)] + [(c, ord(c)) for c in "ABCD*#"]
DTMF_SPEEDS = ["6 digits/s", "8 digits/s", "10 digits/s", "15 digits/s"]
DTMF_DELAYS = ["%i ms" % (i * 50) for i in range(21)]
DTMF_TIMES = [("%i ms" % (i * 50), i) for i in (0, 2, 10, 20)]

# 2-tone frequencies are stored in 0.1 Hz, and converted to timer values
TONE_MIN, TONE_MAX = 288.5, 3106.0
ENC_TIMER = 111957.0
DEC_TIMER = 895658.0
# Label, minimum and maximum in seconds
DEC_TIMES = [("first tone duration", 0.5, 10.0),
             ("second tone duration", 0.5, 10.0),
             ("tone interval", 0.0, 2.0),
             ("long tone duration", 0.5, 10.0)]
ENC_TIMES = [("First tone duration", 0.5, 10.0),
             ("Second tone duration", 0.5, 10.0),
             ("Long tone duration", 0.5, 10.0)]
ENC_SLOW_TIMES = [("Tone interval", 0.0, 2.0),
                  ("TX rise delay", 0.1, 1.0)]

TONES = kenwood_tone.KenwoodToneModel(
    dcs_base=0x8000, pol_mask=0x4000, tone_init=0xFFFF, tone_flag=0,
    dcs_enc_base=16, tone_enc_base=16)

SHIFT_SIMPLEX, SHIFT_MINUS, SHIFT_PLUS = range(3)
POWER_LEVELS = [chirp_common.PowerLevel("Low", watts=1.0),
                chirp_common.PowerLevel("High", watts=4.0)]
PTTID_OPTIONS = ["Off", "BOT", "EOT", "Both"]
BCL_OPTIONS = ["Off", "Carrier", "QT/DQT"]
OPT_SIGNALS = [("None", 0), ("MSK", 1), ("DTMF", 2), ("2-Tone", 4)]


class CodeValue(RadioSettingValueString):
    """A signalling code, stored as text padded with 0xFF"""

    def __init__(self, field):
        raw = field.get_raw().split(b"\xff")[0]
        code = "".join(chr(c) for c in raw if chr(c) in CODE_CHARSET)
        super().__init__(0, len(field), code, autopad=False,
                         charset=CODE_CHARSET)

    def get_mem_value(self):
        return str(self).ljust(self.maxlength, "\xff")


class DecimalValue(RadioSettingValueString):
    """A decimal number, stored as an integer after multiplying by scale

    This is a string because RadioSettingValueFloat crashes the settings
    editor on macOS (seen with wxWidgets 3.3.4).
    """
    EMPTY = 0xFFFF

    def __init__(self, field, scale, minval, maxval, optional=False):
        raw = int(field)
        self._scale = scale
        self._precision = 2 if scale > 10 else 1
        self._min = minval
        self._max = maxval
        self._optional = optional
        self._original = raw / scale
        super().__init__(
            0, 7, "" if optional and raw == self.EMPTY
            else self._format(self._original),
            autopad=False, charset="0123456789. ")
        self.set_validate_callback(self._validate)

    def _format(self, number):
        return "%.*f" % (self._precision, number)

    def _validate(self, text):
        text = text.strip()
        if not text and self._optional:
            return ""
        try:
            number = float(text)
        except ValueError:
            raise InvalidValueError("Enter a number")
        # Radios can hold values that the factory software does not accept
        if not self._min <= number <= self._max and number != self._original:
            raise InvalidValueError("Value must be %s - %s" % (
                self._min, self._max))
        return self._format(number)

    def get_mem_value(self):
        text = str(self)
        return round(float(text) * self._scale) if text else self.EMPTY


@directory.register
class PuxingPX888Radio(chirp_common.CloneModeRadio):
    """Puxing PX-888"""
    VENDOR = "Puxing"
    MODEL = "PX-888"
    BAUD_RATE = 9600
    _memsize = MEM_SIZE

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.pre_download = (
            "1. Turn the radio off and connect the cable.\n"
            "2. Turn the radio on and click OK straight away.\n"
            "3. Restart the radio when the download is done.\n")
        rp.pre_upload = (
            "1. Turn the radio off and connect the cable.\n"
            "2. Turn the radio on and click OK straight away.\n"
            "3. Don't touch the radio until the upload is done.\n"
            "4. Restart the radio when the upload is done.\n")
        return rp

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.memory_bounds = (1, 128)
        rf.valid_bands = [(400000000, 480000000)]
        rf.valid_modes = ["FM", "NFM"]
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_cross_modes = ["Tone->Tone", "Tone->DTCS", "DTCS->Tone",
                                "DTCS->DTCS", "->Tone", "->DTCS", "DTCS->"]
        # The PX-888 has one code more than CHIRP's default list
        rf.valid_dtcs_codes = sorted(chirp_common.DTCS_CODES + (645,))
        rf.valid_duplexes = ["", "-", "+", "split"]
        rf.valid_skips = ["", "S"]
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_characters = chirp_common.CHARSET_ALPHANUMERIC + "-"
        rf.valid_name_length = 7
        rf.valid_tuning_steps = [5.0, 6.25, 10.0, 12.5, 25.0]
        rf.can_odd_split = True
        rf.has_rx_dtcs = True
        rf.has_ctone = True
        rf.has_cross = True
        rf.has_bank = False
        rf.has_tuning_step = False
        rf.has_settings = True
        return rf

    def _connect(self):
        # The radio often ignores the first attempts, so ask rapidly
        ident = puxing_prep(self, tries=40, delay=0.1)
        if not ident.startswith(IDENT):
            raise errors.RadioError(
                "Unsupported radio, it identifies as %r" % ident)

    def sync_in(self):
        try:
            self._connect()
            self._mmap = do_download(self, 0, MEM_SIZE, BLOCK_SIZE)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Download failed")
            raise errors.RadioError("Failed to communicate with radio: %s" % e)
        self.process_mmap()

    def sync_out(self):
        # The radio ends the session once its last block has been read, so
        # this must not download in the same session before writing
        try:
            self._connect()
            for start, end in UPLOAD_RANGES:
                do_upload(self, start, end, BLOCK_SIZE)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Upload failed")
            raise errors.RadioError("Failed to communicate with radio: %s" % e)

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def get_raw_memory(self, number):
        return repr(self._memobj.memory[number - 1])

    def get_memory(self, number):
        _mem = self._memobj.memory[number - 1]
        mem = chirp_common.Memory()
        mem.number = number

        if _mem.get_raw()[:4] == b"\xff" * 4:
            mem.empty = True
            return mem

        mem.freq = int(_mem.rx_freq) * 10
        chirp_common.split_to_offset(mem, mem.freq, int(_mem.tx_freq) * 10)

        TONES.get_tone(_mem, mem)

        mem.mode = "FM" if _mem.wide else "NFM"
        mem.power = POWER_LEVELS[int(_mem.highpower)]
        mem.skip = "" if _mem.scan else "S"
        mem.name = "".join(
            chr(c) for c in _mem.name.get_raw() if 0x20 <= c < 0x7F).rstrip()

        def number_map(raw, count):
            # Both 0x00 and 0xFF are used for none, keep what is there
            none = 0xFF if 1 <= raw <= count else raw
            return RadioSettingValueMap(
                [("None", none)] + [("%i" % i, i)
                                    for i in range(1, count + 1)], raw)

        mem.extra = RadioSettingGroup(
            "extra", "Extra",
            MemSetting("pttid", "PTT ID", RadioSettingValueList(
                PTTID_OPTIONS, current_index=_mem.pttid)),
            MemSetting("bcl", "Busy lock", RadioSettingValueList(
                BCL_OPTIONS, current_index=_mem.bcl)),
            MemSetting("opt_signal", "Optional signal", RadioSettingValueMap(
                OPT_SIGNALS, int(_mem.opt_signal))),
            MemSetting("opt_encode", "Encode number (MSK 1-9, 2-Tone 1-32)",
                       number_map(int(_mem.opt_encode), 32)),
            MemSetting("opt_decode", "Decode number (2-Tone)",
                       number_map(int(_mem.opt_decode), 8)))
        return mem

    def set_memory(self, mem):
        _mem = self._memobj.memory[mem.number - 1]

        if mem.empty:
            _mem.set_raw(EMPTY_MEMORY)
            return

        # Leave the bits we don't understand alone in existing channels
        if _mem.get_raw()[:4] == b"\xff" * 4:
            _mem.set_raw(NEW_MEMORY)

        tx_freq = mem.freq
        if mem.duplex == "+":
            tx_freq += mem.offset
        elif mem.duplex == "-":
            tx_freq -= mem.offset
        elif mem.duplex == "split":
            tx_freq = mem.offset
        _mem.rx_freq = mem.freq // 10
        _mem.tx_freq = tx_freq // 10
        _mem.shift = SHIFT_SIMPLEX if tx_freq == mem.freq else \
            SHIFT_MINUS if tx_freq < mem.freq else SHIFT_PLUS

        TONES.set_tone(mem, _mem)

        _mem.wide = mem.mode == "FM"
        _mem.highpower = mem.power is None or mem.power == POWER_LEVELS[1]
        _mem.scan = mem.skip != "S"
        _mem.name.set_raw(mem.name.rstrip().encode("ascii")[:7]
                          .ljust(7, b"\xff"))

        RadioSettings(*mem.extra).apply_to(_mem)

    def get_settings(self):
        return RadioSettings(self._get_basic(), self._get_dtmf(),
                             self._get_msk(), self._get_2tone_encode(),
                             self._get_2tone_decode())

    def _get_basic(self):
        _set = self._memobj.settings
        _set2 = self._memobj.settings2

        def options(path, label, field, values):
            return MemSetting(path, label, RadioSettingValueList(
                values, current_index=field))

        def on_off(path, label, field):
            return MemSetting(path, label, RadioSettingValueBoolean(field))

        group = RadioSettingGroup(
            "basic", "Basic",
            MemSetting("settings.squelch", "Squelch level",
                       RadioSettingValueInteger(0, 9, _set.squelch)),
            options("settings.tot", "Time-out timer", _set.tot, TOT_OPTIONS),
            options("settings.vox", "VOX level", _set.vox, VOX_OPTIONS),
            options("settings.step", "Tuning step", _set.step, STEP_OPTIONS),
            options("settings.scan_mode", "Scan mode", _set.scan_mode,
                    SCAN_OPTIONS),
            on_off("settings.scrambler", "Scrambler", _set.scrambler),
            on_off("settings.beep", "Beep", _set.beep),
            on_off("settings.voice", "Voice annunciation", _set.voice),
            options("settings2.chinese", "Voice language", _set2.chinese,
                    ["English", "Chinese"]),
            options("settings.backlight", "Backlight", _set.backlight,
                    BACKLIGHT_OPTIONS),
            options("settings.light_color", "Backlight color",
                    _set.light_color, COLOR_OPTIONS),
            options("settings.display", "Display mode", _set.display,
                    ["1", "2", "3", "4", "5"]),
            options("settings.key_lock", "Key lock mode", _set.key_lock,
                    ["Auto", "Manual"]),
            MemSetting("settings2.keypad_unlocked", "Keypad locked",
                       RadioSettingValueInvertedBoolean(
                           not _set2.keypad_unlocked)),
            options("settings2.side_key", "Side key", _set2.side_key,
                    SIDE_KEY_OPTIONS),
            MemSetting("settings2.priority", "Priority channel",
                       RadioSettingValueInteger(1, 128, _set2.priority)),
            on_off("settings2.freq_mode", "Frequency mode", _set2.freq_mode),
            on_off("settings2.saver", "Battery saver", _set2.saver),
            on_off("settings.ani", "Display PTT ID (ANI)", _set.ani),
            options("settings2.pttid_type", "PTT ID type", _set2.pttid_type,
                    ["MSK", "DTMF"]),
            options("settings2.msk_type", "MSK type", _set2.msk_type,
                    ["MSK-I", "MSK-II"]))
        for i, label in enumerate(("beginning", "end")):
            group.append(MemSetting(
                "pttid[%i].code" % i, "PTT ID, %s of transmit" % label,
                CodeValue(self._memobj.pttid[i].code)))
        return group

    def _get_dtmf(self):
        _dtmf = self._memobj.dtmf
        _decode = self._memobj.dtmf_decode
        _set2 = self._memobj.settings2
        group = RadioSettingGroup(
            "dtmf", "DTMF",
            MemSetting("dtmf.speed", "Speed", RadioSettingValueList(
                DTMF_SPEEDS, current_index=_dtmf.speed)),
            MemSetting("dtmf.first_delay", "First digit delay",
                       RadioSettingValueList(
                           DTMF_DELAYS, current_index=_dtmf.first_delay)),
            MemSetting("dtmf.first_time", "First digit time",
                       RadioSettingValueMap(
                           DTMF_TIMES, int(_dtmf.first_time))),
            MemSetting("dtmf.star_time", "* and # digit time",
                       RadioSettingValueMap(
                           DTMF_TIMES, int(_dtmf.star_time))),
            MemSetting("settings2.dtmf_sidetone", "Side tone",
                       RadioSettingValueBoolean(_set2.dtmf_sidetone)),
            MemSetting("dtmf_decode.id", "ID code", CodeValue(_decode.id)),
            MemSetting("dtmf_decode.group", "Group code",
                       RadioSettingValueMap(DTMF_GROUPS, int(_decode.group))),
            MemSetting("settings2.stun", "Allow remote stun",
                       RadioSettingValueBoolean(_set2.stun)),
            MemSetting("dtmf_decode.stun_code", "Stun code",
                       CodeValue(_decode.stun_code)),
            MemSetting("settings2.stun_tx_only", "Stun type",
                       RadioSettingValueList(
                           ["Transceiver inhibit", "TX inhibit"],
                           current_index=_set2.stun_tx_only)))
        for i in range(9):
            group.append(MemSetting(
                "dtmf_calls[%i].code" % i, "Call list %i" % (i + 1),
                CodeValue(self._memobj.dtmf_calls[i].code)))
        return group

    def _get_msk(self):
        _msk = self._memobj.msk
        group = RadioSettingGroup(
            "msk", "MSK", MemSetting("msk.id", "ID code", CodeValue(_msk.id)))
        for i in range(9):
            group.append(MemSetting(
                "msk.calls[%i].code" % i, "Call list %i" % (i + 1),
                CodeValue(_msk.calls[i].code)))
        return group

    def _get_2tone_encode(self):
        _times = self._memobj.enc_times
        group = RadioSettingGroup("enc2tone", "2-Tone Encode")
        for i, (label, minval, maxval) in enumerate(ENC_TIMES):
            group.append(MemSetting(
                "enc_times.time[%i]" % i, label + " (s)",
                DecimalValue(_times.time[i], 10, minval, maxval)))
        for i, (label, minval, maxval) in enumerate(ENC_SLOW_TIMES):
            group.append(MemSetting(
                "enc_times.slow_time[%i]" % i, label + " (s)",
                DecimalValue(_times.slow_time[i], 20, minval, maxval)))
        group.append(MemSetting("enc_times.short_beep", "Short beep tone",
                                RadioSettingValueBoolean(_times.short_beep)))
        for i in range(32):
            for j in range(2):
                group.append(MemSetting(
                    "enc_tones[%i].freq[%i]" % (i, j),
                    "%i: tone %i (Hz)" % (i + 1, j + 1),
                    DecimalValue(self._memobj.enc_tones[i].freq[j], 10,
                                 TONE_MIN, TONE_MAX, optional=True)))
        return group

    def _get_2tone_decode(self):
        group = RadioSettingGroup("dec2tone", "2-Tone Decode")
        for i in range(8):
            _tone = self._memobj.dec_tones[i]
            for j in range(2):
                group.append(MemSetting(
                    "dec_tones[%i].freq[%i]" % (i, j),
                    "%i: tone %s (Hz)" % (i + 1, "AB"[j]),
                    DecimalValue(_tone.freq[j], 10, TONE_MIN, TONE_MAX)))
            for j, (label, minval, maxval) in enumerate(DEC_TIMES):
                group.append(MemSetting(
                    "dec_tones[%i].time[%i]" % (i, j),
                    "%i: %s (s)" % (i + 1, label),
                    DecimalValue(_tone.time[j], 10, minval, maxval)))
        return group

    def _convert_2tone(self):
        """Update the 2-tone values that the radio needs in its own units"""
        def convert(source, target, timer):
            for i in range(2):
                raw = int(source.freq[i])
                target.freq[i] = 0 if raw in (0, 0xFFFF) else \
                    int(timer / (raw / 10.0) + 0.5)

        for i in range(32):
            convert(self._memobj.enc_tones[i], self._memobj.enc_tones_conv[i],
                    ENC_TIMER)
        for i in range(8):
            _tone = self._memobj.dec_tones[i]
            _conv = self._memobj.dec_tones_conv[i]
            convert(_tone, _conv, DEC_TIMER)
            for j in range(4):
                _conv.time[j] = int(_tone.time[j]) * 2
        _times = self._memobj.enc_times
        _conv = self._memobj.enc_times_conv
        for i in range(3):
            _conv.time[i] = int(_times.time[i]) * 2
        for i in range(2):
            _conv.slow_time[i] = int(_times.slow_time[i])

    def set_settings(self, settings):
        settings.apply_to(self._memobj)
        self._convert_2tone()
