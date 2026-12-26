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
import struct
import time

from chirp import bitwise, chirp_common, directory, errors, memmap, util
from chirp.settings import InvalidValueError, RadioSetting, \
    RadioSettingGroup, RadioSettings, RadioSettingValueBoolean, \
    RadioSettingValueInteger, RadioSettingValueList, RadioSettingValueString

LOG = logging.getLogger(__name__)

ACK = b"\x06"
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
UPLOAD_BLOCKS = [addr for start, end in UPLOAD_RANGES
                 for addr in range(start, end, BLOCK_SIZE)]
CONNECT_TRIES = 20

# The radio identifies itself with its model and band limits (400-480 MHz)
IDENT = b"X888A\x40\x48"
LIMITS_ADDR = 0x0FF0
LIMITS = b"\x40\x48\x00"

MEM_FORMAT = """
struct {
  lbcd rx_freq[4];
  lbcd tx_freq[4];
  ul16 rx_tone;
  ul16 tx_tone;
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
  char group[1];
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
# Order and values as in the factory software
TOT_OPTIONS = ["Off"] + ["%i s" % (i * 30) for i in range(1, 10)]
VOX_OPTIONS = ["Off"] + ["%i" % i for i in range(1, 10)]
SETTINGS = [
    # struct, field, label, options (None for on/off)
    ("settings", "squelch", "Squelch level", ["%i" % i for i in range(10)]),
    ("settings", "tot", "Time-out timer", TOT_OPTIONS),
    ("settings", "vox", "VOX level", VOX_OPTIONS),
    ("settings", "step", "Tuning step",
     ["5 kHz", "6.25 kHz", "10 kHz", "12.5 kHz", "25 kHz"]),
    ("settings", "scan_mode", "Scan mode", ["Time", "Carrier", "Search"]),
    ("settings", "scrambler", "Scrambler", None),
    ("settings", "beep", "Beep", None),
    ("settings", "backlight", "Backlight", ["Off", "Auto", "On"]),
    ("settings", "light_color", "Backlight color",
     ["Purple", "Orange", "Blue"]),
    ("settings", "display", "Display mode", ["1", "2", "3", "4", "5"]),
    ("settings", "key_lock", "Key lock mode", ["Auto", "Manual"]),
    ("settings2", "freq_mode", "Frequency mode", None),
    ("settings2", "saver", "Battery saver", None),
    ("settings2", "side_key", "Side key",
     ["Squelch off momentary", "Send 1750 Hz", "Emergency call",
      "Optional signalling call"]),
    ("settings", "ani", "Display PTT ID (ANI)", None),
    ("settings2", "pttid_type", "PTT ID type", ["MSK", "DTMF"]),
    ("settings2", "msk_type", "MSK type", ["MSK-I", "MSK-II"]),
]
PTTID_CODES = ["PTT ID, beginning of transmit", "PTT ID, end of transmit"]
CODE_CHARSET = "0123456789ABCD*#"
DTMF_GROUPS = ["Off", "A", "B", "C", "D", "*", "#"]
DTMF_SPEEDS = ["6 digits/s", "8 digits/s", "10 digits/s", "15 digits/s"]
# Times in units of 50 ms
DTMF_TIMES = [0, 2, 10, 20]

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
VOICE_OPTIONS = ["Off", "English", "Chinese"]

# What the factory software writes for a new channel
NEW_MEMORY = b"\xff" * 12 + b"\xc8\x39\xff\xff" + b"\xff" * 8

TONE_OFF = 0xFFFF
TONE_DCS = 0x8000
TONE_INVERTED = 0x4000

SHIFTS = {"": 0, "-": 1, "+": 2}
POWER_LEVELS = [chirp_common.PowerLevel("Low", watts=1.0),
                chirp_common.PowerLevel("High", watts=4.0)]
PTTID_OPTIONS = ["Off", "BOT", "EOT", "Both"]
# Signalling type, and the MSK call or 2-tone pair it uses
OPT_SIGNALS = ["None", "MSK", "DTMF", "2-Tone"]
OPT_SIGNAL_VALUES = [0, 1, 2, 4]
OPT_ENCODE_OPTIONS = ["None"] + ["%i" % i for i in range(1, 33)]
OPT_DECODE_OPTIONS = ["None"] + ["%i" % i for i in range(1, 9)]
BCL_OPTIONS = ["Off", "Carrier", "QT/DQT"]


def _connect(pipe):
    """Enter programming mode; the radio may ignore the first attempts"""
    pipe.timeout = 0.25
    ident = b""
    for _i in range(CONNECT_TRIES):
        pipe.write(b"\x02PROGRA")
        if pipe.read(1) != ACK:
            time.sleep(0.1)
            continue
        pipe.write(b"M\x02")
        ident = pipe.read(8)
        if len(ident) == 8:
            break
    else:
        raise errors.RadioNoResponse()

    LOG.debug("Ident:\n%s", util.hexprint(ident))
    if not ident.startswith(IDENT):
        raise errors.RadioError("Unsupported radio, it identifies as %r"
                                % ident)
    pipe.write(ACK)
    if pipe.read(1) != ACK:
        raise errors.RadioError("Radio did not enter programming mode")
    pipe.timeout = 0.5


def _download(radio):
    pipe = radio.pipe
    _connect(pipe)

    status = chirp_common.Status()
    status.msg = "Cloning from radio"
    status.max = MEM_SIZE

    data = b""
    for addr in range(0, MEM_SIZE, BLOCK_SIZE):
        pipe.write(struct.pack(">cHB", b"R", addr, BLOCK_SIZE))
        reply = pipe.read(4 + BLOCK_SIZE)
        if len(reply) != 4 + BLOCK_SIZE or \
                reply[:4] != struct.pack(">cHB", b"W", addr, BLOCK_SIZE):
            LOG.debug("Bad reply:\n%s", util.hexprint(reply))
            raise errors.RadioError("Bad reply from radio at 0x%04x" % addr)
        pipe.write(ACK)
        if pipe.read(1) != ACK:
            raise errors.RadioError("No ACK from radio at 0x%04x" % addr)
        data += reply[4:]
        status.cur = addr
        radio.status_fn(status)
    return memmap.MemoryMapBytes(data)


def _upload(radio):
    # The radio ends the session once its last block has been read, so this
    # must not download in the same session before writing
    pipe = radio.pipe
    _connect(pipe)

    status = chirp_common.Status()
    status.msg = "Cloning to radio"
    status.max = len(UPLOAD_BLOCKS)

    data = radio.get_mmap().get_packed()
    for count, addr in enumerate(UPLOAD_BLOCKS):
        pipe.write(struct.pack(">cHB", b"W", addr, BLOCK_SIZE) +
                   data[addr:addr + BLOCK_SIZE])
        reply = pipe.read(1)
        if reply != ACK:
            LOG.debug("Write at 0x%04x answered with %r", addr, reply)
            raise errors.RadioError(
                "Radio refused the write at 0x%04x. Restart the radio and "
                "upload again." % addr)
        status.cur = count
        radio.status_fn(status)


def _decode_tone(raw):
    raw = int(raw)
    if raw == TONE_OFF:
        return None, None, None
    value = int("%x" % (raw & 0x3FFF))
    if raw & TONE_DCS:
        return "DTCS", value, "R" if raw & TONE_INVERTED else "N"
    return "Tone", value / 10.0, None


def _encode_tone(mode, value, polarity):
    if mode == "Tone":
        return int("%i" % round(value * 10), 16)
    if mode == "DTCS":
        return int("%i" % value, 16) | TONE_DCS | \
            (TONE_INVERTED if polarity == "R" else 0)
    return TONE_OFF


def _apply_code(setting, field, length):
    field.set_raw(str(setting.value).encode("ascii").ljust(length, b"\xff"))


def _code_setting(name, label, field, length):
    """A setting for a code stored as text padded with 0xFF"""
    raw = field.get_raw().split(b"\xff")[0]
    code = "".join(chr(c) for c in raw if chr(c) in CODE_CHARSET)
    rs = RadioSetting(name, label, RadioSettingValueString(
        0, length, code, autopad=False, charset=CODE_CHARSET))
    rs.set_apply_callback(_apply_code, field, length)
    return rs


def _apply_optional_tone(setting, tone, conv, index):
    text = str(setting.value).strip()
    if text:
        _set_tone(tone, conv, index, float(text), ENC_TIMER)
    else:
        tone.freq[index] = 0xFFFF
        conv.freq[index] = 0


def _set_tone(tone, conv, index, freq, timer):
    tone.freq[index] = round(freq * 10)
    conv.freq[index] = int(timer / freq + 0.5)


def _number_setting(name, label, minval, maxval, value, precision=1,
                    optional=False):
    """A setting for a decimal number, value is None if it is empty

    This is a string because RadioSettingValueFloat crashes the settings
    editor on macOS (seen with wxWidgets 3.3.4).
    """
    def validate(text):
        text = text.strip()
        if not text and optional:
            return ""
        try:
            number = float(text)
        except ValueError:
            raise InvalidValueError("Enter a number")
        if not minval <= number <= maxval and number != value:
            raise InvalidValueError("Value must be %s - %s" % (
                minval, maxval))
        return "%.*f" % (precision, number)

    current = "" if value is None else "%.*f" % (precision, value)
    rsv = RadioSettingValueString(0, 7, current, autopad=False,
                                  charset="0123456789. ")
    rsv.set_validate_callback(validate)
    return RadioSetting(name, label, rsv)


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
        rf.valid_duplexes = ["", "-", "+"]
        rf.valid_skips = ["", "S"]
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_characters = chirp_common.CHARSET_ALPHANUMERIC + "-"
        rf.valid_name_length = 7
        rf.valid_tuning_steps = [5.0, 6.25, 10.0, 12.5, 25.0]
        rf.can_odd_split = False
        rf.has_rx_dtcs = True
        rf.has_ctone = True
        rf.has_cross = True
        rf.has_bank = False
        rf.has_tuning_step = False
        rf.has_settings = True
        return rf

    def sync_in(self):
        try:
            self._mmap = _download(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Download failed")
            raise errors.RadioError("Failed to communicate with radio: %s" % e)
        self.process_mmap()

    def sync_out(self):
        try:
            _upload(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Upload failed")
            raise errors.RadioError("Failed to communicate with radio: %s" % e)

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    @classmethod
    def match_model(cls, filedata, filename):
        return len(filedata) == MEM_SIZE and \
            filedata[LIMITS_ADDR:LIMITS_ADDR + len(LIMITS)] == LIMITS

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
        offset = int(_mem.tx_freq) * 10 - mem.freq
        mem.offset = abs(offset)
        mem.duplex = "+" if offset > 0 else "-" if offset < 0 else ""

        chirp_common.split_tone_decode(mem, _decode_tone(_mem.tx_tone),
                                       _decode_tone(_mem.rx_tone))

        mem.mode = "FM" if _mem.wide else "NFM"
        mem.power = POWER_LEVELS[int(_mem.highpower)]
        mem.skip = "" if _mem.scan else "S"
        mem.name = "".join(
            chr(c) for c in _mem.name.get_raw() if 0x20 <= c < 0x7F).rstrip()

        bcl = min(int(_mem.bcl), len(BCL_OPTIONS) - 1)
        mem.extra = RadioSettingGroup("extra", "Extra")
        mem.extra.append(RadioSetting(
            "pttid", "PTT ID",
            RadioSettingValueList(PTTID_OPTIONS,
                                  current_index=int(_mem.pttid))))
        mem.extra.append(RadioSetting(
            "bcl", "Busy lock",
            RadioSettingValueList(BCL_OPTIONS, current_index=bcl)))
        signal, encode, decode = self._get_opt_signal(_mem)
        mem.extra.append(RadioSetting(
            "opt_signal", "Optional signal",
            RadioSettingValueList(OPT_SIGNALS, current_index=signal)))
        mem.extra.append(RadioSetting(
            "opt_encode", "Encode number (MSK 1-9, 2-Tone 1-32)",
            RadioSettingValueList(OPT_ENCODE_OPTIONS, current_index=encode)))
        mem.extra.append(RadioSetting(
            "opt_decode", "Decode number (2-Tone)",
            RadioSettingValueList(OPT_DECODE_OPTIONS, current_index=decode)))
        return mem

    @staticmethod
    def _get_opt_signal(_mem):
        """Return the indexes of the optional signal, encode and decode"""
        signal = min(int(_mem.opt_signal), 3)
        encode = int(_mem.opt_encode)
        decode = int(_mem.opt_decode)
        if signal not in (1, 3) or encode >= len(OPT_ENCODE_OPTIONS):
            encode = 0
        if signal != 3 or decode >= len(OPT_DECODE_OPTIONS):
            decode = 0
        return signal, encode, decode

    def _set_opt_signal(self, _mem, signal, encode, decode):
        if (signal, encode, decode) == self._get_opt_signal(_mem):
            return
        _mem.opt_signal = OPT_SIGNAL_VALUES[signal]
        if signal == 1 and encode > 9:
            encode = 0
        _mem.opt_encode = encode if signal in (1, 3) else 0xFF
        _mem.opt_decode = decode if signal == 3 else 0xFF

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
        _mem.rx_freq = mem.freq // 10
        _mem.tx_freq = tx_freq // 10
        _mem.shift = SHIFTS[mem.duplex if tx_freq != mem.freq else ""]

        txtone, rxtone = chirp_common.split_tone_encode(mem)
        _mem.tx_tone = _encode_tone(*txtone)
        _mem.rx_tone = _encode_tone(*rxtone)

        _mem.wide = mem.mode == "FM"
        _mem.highpower = mem.power is None or mem.power == POWER_LEVELS[1]
        _mem.scan = mem.skip != "S"
        _mem.name.set_raw(mem.name.rstrip().encode("ascii")[:7]
                          .ljust(7, b"\xff"))

        extra = {setting.get_name(): int(setting.value)
                 for setting in mem.extra or []}
        for name in ("pttid", "bcl"):
            if name in extra:
                setattr(_mem, name, extra[name])
        if "opt_signal" in extra:
            self._set_opt_signal(_mem, extra["opt_signal"],
                                 extra.get("opt_encode", 0),
                                 extra.get("opt_decode", 0))

    def get_settings(self):
        basic = RadioSettingGroup("basic", "Basic")
        for struct_name, field, label, options in SETTINGS:
            value = int(getattr(getattr(self._memobj, struct_name), field))
            if options is None:
                rsv = RadioSettingValueBoolean(bool(value))
            elif value < len(options):
                rsv = RadioSettingValueList(options, current_index=value)
            else:
                LOG.warning("%s has unknown value %i", field, value)
                continue
            basic.append(RadioSetting("%s.%s" % (struct_name, field),
                                      label, rsv))

        priority = int(self._memobj.settings2.priority)
        if 1 <= priority <= 128:
            basic.append(RadioSetting(
                "settings2.priority", "Priority channel",
                RadioSettingValueInteger(1, 128, priority)))

        voice = 0
        if self._memobj.settings.voice:
            voice = 2 if self._memobj.settings2.chinese else 1
        basic.append(RadioSetting(
            "voice", "Voice annunciation",
            RadioSettingValueList(VOICE_OPTIONS, current_index=voice)))
        basic.append(RadioSetting(
            "keypad_lock", "Keypad locked",
            RadioSettingValueBoolean(
                not self._memobj.settings2.keypad_unlocked)))

        for i, label in enumerate(PTTID_CODES):
            basic.append(_code_setting("pttid_code.%i" % i, label,
                                       self._memobj.pttid[i].code, 16))
        return RadioSettings(basic, self._get_dtmf(), self._get_msk(),
                             self._get_2tone_encode(),
                             self._get_2tone_decode())

    def _get_dtmf(self):
        _dtmf = self._memobj.dtmf
        _decode = self._memobj.dtmf_decode
        _settings2 = self._memobj.settings2
        group = RadioSettingGroup("dtmf", "DTMF")

        group.append(RadioSetting(
            "dtmf.speed", "Speed",
            RadioSettingValueList(DTMF_SPEEDS,
                                  current_index=int(_dtmf.speed))))
        delay = int(_dtmf.first_delay)
        if delay <= 20:
            options = ["%i ms" % (i * 50) for i in range(21)]
            group.append(RadioSetting(
                "dtmf.first_delay", "First digit delay",
                RadioSettingValueList(options, current_index=delay)))

        def apply_time(setting, field):
            setattr(_dtmf, field, DTMF_TIMES[int(setting.value)])

        for field, label in (("first_time", "First digit time"),
                             ("star_time", "* and # digit time")):
            value = int(getattr(_dtmf, field))
            if value not in DTMF_TIMES:
                LOG.warning("%s has unknown value %i", field, value)
                continue
            rs = RadioSetting(
                "dtmf.%s" % field, label,
                RadioSettingValueList(["%i ms" % (i * 50)
                                       for i in DTMF_TIMES],
                                      current_index=DTMF_TIMES.index(value)))
            rs.set_apply_callback(apply_time, field)
            group.append(rs)
        group.append(RadioSetting(
            "settings2.dtmf_sidetone", "Side tone",
            RadioSettingValueBoolean(bool(_settings2.dtmf_sidetone))))

        group.append(_code_setting("dtmf_id", "ID code", _decode.id, 10))
        raw = _decode.group.get_raw()
        current = "Off" if raw == b"\xff" else raw.decode("latin-1")
        if current in DTMF_GROUPS:
            def apply_group(setting):
                value = str(setting.value)
                _decode.group.set_raw(
                    b"\xff" if value == "Off" else value.encode("ascii"))

            rs = RadioSetting("dtmf_group", "Group code",
                              RadioSettingValueList(
                                  DTMF_GROUPS,
                                  current_index=DTMF_GROUPS.index(current)))
            rs.set_apply_callback(apply_group)
            group.append(rs)
        group.append(RadioSetting(
            "settings2.stun", "Allow remote stun",
            RadioSettingValueBoolean(bool(_settings2.stun))))
        group.append(_code_setting("dtmf_stun_code", "Stun code",
                                   _decode.stun_code, 10))
        group.append(RadioSetting(
            "settings2.stun_tx_only", "Stun type",
            RadioSettingValueList(["Transceiver inhibit", "TX inhibit"],
                                  current_index=int(
                                      _settings2.stun_tx_only))))
        for i in range(9):
            group.append(_code_setting(
                "dtmf_call.%i" % i, "Call list %i" % (i + 1),
                self._memobj.dtmf_calls[i].code, 16))
        return group

    def _get_msk(self):
        _msk = self._memobj.msk
        group = RadioSettingGroup("msk", "MSK")
        group.append(_code_setting("msk_id", "ID code", _msk.id, 4))
        for i in range(9):
            group.append(_code_setting(
                "msk_call.%i" % i, "Call list %i" % (i + 1),
                _msk.calls[i].code, 4))
        return group

    def _get_2tone_encode(self):
        _times = self._memobj.enc_times
        _conv = self._memobj.enc_times_conv
        group = RadioSettingGroup("enc2tone", "2-Tone Encode")

        def apply_time(setting, index):
            _times.time[index] = round(float(setting.value) * 10)
            _conv.time[index] = round(float(setting.value) * 20)

        def apply_slow_time(setting, index):
            _times.slow_time[index] = round(float(setting.value) * 20)
            _conv.slow_time[index] = round(float(setting.value) * 20)

        for i, (label, minval, maxval) in enumerate(ENC_TIMES):
            rs = _number_setting("enc_time.%i" % i, label + " (s)", minval,
                                 maxval, int(_times.time[i]) / 10.0)
            rs.set_apply_callback(apply_time, i)
            group.append(rs)
        for i, (label, minval, maxval) in enumerate(ENC_SLOW_TIMES):
            rs = _number_setting("enc_slow_time.%i" % i, label + " (s)",
                                 minval, maxval,
                                 int(_times.slow_time[i]) / 20.0, 2)
            rs.set_apply_callback(apply_slow_time, i)
            group.append(rs)
        group.append(RadioSetting(
            "enc_times.short_beep", "Short beep tone",
            RadioSettingValueBoolean(bool(_times.short_beep))))

        for i in range(32):
            for j in range(2):
                tone = self._memobj.enc_tones[i]
                value = int(tone.freq[j])
                rs = _number_setting(
                    "enc_tone.%i.%i" % (i, j),
                    "%i: tone %i (Hz)" % (i + 1, j + 1), TONE_MIN, TONE_MAX,
                    None if value == 0xFFFF else value / 10.0, optional=True)
                rs.set_apply_callback(_apply_optional_tone, tone,
                                      self._memobj.enc_tones_conv[i], j)
                group.append(rs)
        return group

    def _get_2tone_decode(self):
        group = RadioSettingGroup("dec2tone", "2-Tone Decode")

        def apply_tone(setting, tone, conv, index):
            _set_tone(tone, conv, index, float(setting.value), DEC_TIMER)

        def apply_time(setting, tone, conv, index):
            tone.time[index] = round(float(setting.value) * 10)
            conv.time[index] = round(float(setting.value) * 20)

        for i in range(8):
            tone = self._memobj.dec_tones[i]
            conv = self._memobj.dec_tones_conv[i]
            for j in range(2):
                rs = _number_setting(
                    "dec_tone.%i.%i" % (i, j),
                    "%i: tone %s (Hz)" % (i + 1, "AB"[j]),
                    TONE_MIN, TONE_MAX, int(tone.freq[j]) / 10.0)
                rs.set_apply_callback(apply_tone, tone, conv, j)
                group.append(rs)
            for j, (label, minval, maxval) in enumerate(DEC_TIMES):
                rs = _number_setting(
                    "dec_time.%i.%i" % (i, j),
                    "%i: %s (s)" % (i + 1, label),
                    minval, maxval, int(tone.time[j]) / 10.0)
                rs.set_apply_callback(apply_time, tone, conv, j)
                group.append(rs)
        return group

    def set_settings(self, settings):
        for element in settings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue
            if not element.changed():
                continue
            name = element.get_name()
            if element.has_apply_callback():
                LOG.debug("Setting %s = %s", name, element.value)
                element.run_apply_callback()
                continue
            value = int(element.value)
            LOG.debug("Setting %s = %i", name, value)
            if name == "voice":
                self._memobj.settings.voice = value > 0
                if value:
                    self._memobj.settings2.chinese = value == 2
            elif name == "keypad_lock":
                self._memobj.settings2.keypad_unlocked = not value
            else:
                struct_name, field = name.split(".")
                setattr(getattr(self._memobj, struct_name), field, value)
