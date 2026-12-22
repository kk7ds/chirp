# Copyright 2026 Erich Birngruber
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

"""Yaesu FT-3185 (2 m FM mobile).

The radio is programmed over its own USB jack, which shows up as a
plain virtual serial port (115200 baud). The radio drives both
directions of the transfer from its M-EDTR menu; the PC only answers.

Frames (ck = sum of all earlier bytes of the frame, mod 256):

  S  53 03 00 56            radio: start of a transfer
  T  54 L AH AL data ck     radio: L-3 image bytes at address AH AL
  R  52 04 AH AL n ck       radio (upload): send me n bytes at AH AL
  R  52 L AH AL data ck     PC (upload): the requested bytes, L = n+3
  E  45 01 46               radio: end of the transfer
  ACK 06 01 07              PC: after S, after every T, after E

The start frame is one byte shorter than its length byte says. The image
is 6356 bytes. The radio never sends or asks for 0x10-0x2F (calibration),
so those bytes stay zero in a downloaded image.
"""

import logging
import struct

from chirp import bitwise, checksum, chirp_common, directory, errors
from chirp import memmap
from chirp.settings import (InvalidValueError, MemSetting, RadioSetting,
                            RadioSettingGroup, RadioSettings,
                            RadioSettingValueBoolean, RadioSettingValueList,
                            RadioSettingValueMap, RadioSettingValueString)

LOG = logging.getLogger(__name__)

MEM_FORMAT = """
struct mchn {
  u8 reference:2,
     auto_step:1,
     unknown4:1,
     clock_shift:1,
     narrow:1,
     step_change:1,
     unknown0:1;
  u8 unknown1_7:1,
     bell:3,
     unknown1_123:3,
     dcs_invert:1;
  u8 duplex:4,
     step:4;
  u8 power:4,
     tmode:4;
  lbcd freq[4];
  lbcd offset[4];
  u8 rx_tone;
  u8 tx_tone;
  u8 rx_dcs;
  u8 tx_dcs;
};

struct meminfo {
  u8 unknown:4,
     skip:1,
     priority:1,
     show_name:1,
     used:1;
};

struct {
  char model[6];
  u8 region;
  u8 unknown[9];
} header;

// 0x30-0xAF is the radio's working state, such as the operating mode at 0x3B
// (0 VFO, 1 memory, 2 PMG, 3 ARTS). It is kept, but not offered as a setting.

#seekto 0x00B0;
struct {
  u8 apo;
  u8 arts_beep;
  u8 arts_interval;
  u8 beep;
  u8 dimmer;
  u8 dtmf_mode;
  u8 dtmf_selection;
  u8 dtmf_edit;
  u8 dtmf_delay;
  u8 dtmf_speed;
  u8 mic_gain;
  u8 prog_keys[4];
  u8 pager_rx[2];
  u8 pager_tx[2];
  u8 ars;
  u8 scan_resume;
  u8 dw_revert;
  u8 sql_expansion;
  u8 ts_mute;
  u8 ts_speed;
  u8 tot;
  u8 wx_alert;
  u8 wx_volume;
  u8 bclo;
  u8 reserved1[9];
  u8 memory_mode_list;
  u8 last_func_key;
  u8 fkey_slot[44];
  u8 reserved2[28];
} settings;

struct {
  char digits[16];
} dtmf[9];
u8 unknown_dtmf[16];

struct mchn vfo;
struct mchn home;

struct meminfo info[200];
struct meminfo limit_info[20];

#seekto 0x02C5;
struct mchn memory[200];
struct mchn limit[20];

#seekto 0x10B5;
struct mchn pmg[5];
u8 pmg_auto_scan;
u8 pmg_count;
u8 pmg_current;

#seekto 0x111C;
char home_name[8];
struct meminfo home_info;

#seekto 0x112C;
struct {
  char name[8];
} names[200];
struct {
  char name[8];
} limit_names[20];
"""

MEMSIZE = 6356
MODEL_CODE = b"AH087N"

START_FRAME = bytes([0x53, 0x03, 0x00, 0x56])
ACK = bytes([0x06, 0x01, 0x07])
OP_START = 0x53
OP_DATA = 0x54         # radio -> PC, download
OP_REQUEST = 0x52      # radio -> PC request and PC -> radio answer, upload
OP_END = 0x45
MAX_START_REPEATS = 5
# The user presses the radio's knob some time after clicking OK. This many
# reads without any data are about a minute.
START_TRIES = 240


# The parts of the image that the radio transfers, as (start, end). It
# sends or asks for each part in blocks of 32 bytes and a shorter last
# block, always in this order. The calibration data is not transferred.
REGIONS = [(0x0000, 0x0010), (0x0030, 0x0120), (0x0120, 0x01D0),
           (0x01D0, 0x01E0), (0x01E0, 0x02C5), (0x02C5, 0x10B5),
           (0x10B5, 0x111C), (0x111C, 0x112C), (0x112C, 0x1824),
           (0x1824, 0x18D4)]
BLOCKS = [(addr, min(32, end - addr))
          for start, end in REGIONS for addr in range(start, end, 32)]


def _check_image(data):
    """Raise RadioError unless data is a whole FT-3185 image"""
    if len(data) != MEMSIZE:
        raise errors.RadioError("Image has the wrong size (%d, not %d bytes)" %
                                (len(data), MEMSIZE))
    model = data[:len(MODEL_CODE)]
    if model != MODEL_CODE:
        raise errors.RadioError("This is not FT-3185 data (model code %r)" %
                                model.decode("ascii", "replace"))


def _read_frame(pipe, tries=1):
    """Read one frame. Returns (type, data without the checksum), or None
    if the radio sent nothing. tries is more than 1 where the radio waits
    for the user."""
    head = b""
    for _i in range(tries):
        head = pipe.read(2)
        if head:
            break
    if not head:
        return None
    # The length byte counts the bytes after it. Only the start frame is
    # one byte shorter than that.
    size, body = 0, b""
    if len(head) == 2:
        size = 2 if head == START_FRAME[:2] else head[1]
        body = pipe.read(size)
    if not size or len(body) != size:
        raise errors.RadioError("Short frame from the radio: %s" %
                                (head + body).hex())
    if checksum.checksum_8bit(head + body[:-1]) != body[-1]:
        raise errors.RadioError("Checksum error in a frame")
    return head[0], body[:-1]


def _start(pipe):
    """Wait for the radio's start frame and ACK it. The radio sometimes
    repeats the start frame instead of taking our ACK. Returns the first
    frame after it, as _read_frame() does."""
    start = (OP_START, START_FRAME[2:3])
    frame = _read_frame(pipe, START_TRIES)
    if frame is None:
        raise errors.RadioNoResponse()
    if frame != start:
        raise errors.RadioError(
            "Received data, but the radio did not start the transfer. "
            "Check the selected port and the mode of the radio.")
    for _i in range(MAX_START_REPEATS + 1):
        pipe.write(ACK)
        # On upload the radio may wait for the user here as well
        frame = _read_frame(pipe, START_TRIES)
        if frame != start:
            return frame
    raise errors.RadioError("The radio keeps repeating its start frame")


def _expect(frame, op):
    """Return the data of frame, which must be of type op"""
    if frame is None:
        raise errors.RadioError(
            "The radio stopped responding. Restart it in M-EDTR mode and "
            "repeat the whole transfer.")
    if frame[0] != op:
        if frame[0] == OP_END:
            raise errors.RadioError("The radio ended the transfer too early")
        raise errors.RadioError(
            "Unexpected frame from the radio (type 0x%02X)" % frame[0])
    return frame[1]


def _status(radio, msg, done):
    status = chirp_common.Status()
    status.msg = msg
    status.cur = done
    status.max = sum(size for _addr, size in BLOCKS)
    radio.status_fn(status)


def _download(radio):
    """Receive the image from the radio; return a MemoryMapBytes."""
    pipe = radio.pipe
    image = bytearray(MEMSIZE)
    done = 0

    frame = _start(pipe)
    for addr, size in BLOCKS:
        data = _expect(frame, OP_DATA)
        if data[:2] != struct.pack(">H", addr) or len(data) != size + 2:
            raise errors.RadioError(
                "Unexpected block from the radio: %s" % data[:2].hex())
        image[addr:addr + size] = data[2:]
        pipe.write(ACK)
        done += size
        _status(radio, "Cloning from radio", done)
        frame = _read_frame(pipe)
    _expect(frame, OP_END)
    pipe.write(ACK)
    return memmap.MemoryMapBytes(bytes(image))


def _upload(radio):
    """Send the blocks of radio._mmap that the radio asks for."""
    pipe = radio.pipe
    image = bytes(radio.get_mmap().get_packed())
    _check_image(image)
    done = 0

    frame = _start(pipe)
    for addr, size in BLOCKS:
        where = struct.pack(">H", addr)
        request = _expect(frame, OP_REQUEST)
        if request != where + bytes([size]):
            raise errors.RadioError(
                "Unexpected request from the radio: %s" % request.hex())
        answer = bytes([OP_REQUEST, size + 3]) + where
        answer += image[addr:addr + size]
        pipe.write(answer + bytes([checksum.checksum_8bit(answer)]))
        done += size
        _status(radio, "Cloning to radio", done)
        frame = _read_frame(pipe)
    _expect(frame, OP_END)
    pipe.write(ACK)


N_MEMORIES = 200
N_LIMITS = 20
N_PMG = 5

# Special channels: L0/U0 .. L9/U9 are limit[0..19], HOME is the home
# record, P1..P5 are the PMG (primary memory group) slots. CHIRP gives
# them numbers above the normal range.
SPECIAL_LIMITS = ["%s%d" % (c, n) for n in range(10) for c in "LU"]
SPECIAL_HOME = "HOME"
SPECIAL_PMG = ["P%d" % (n + 1) for n in range(N_PMG)]
# An empty PMG slot that can not be filled yet has no editable field
PMG_LOCKED = ["empty", "freq", "name", "tmode", "rtone", "ctone", "dtcs",
              "rx_dtcs", "dtcs_polarity", "cross_mode", "duplex", "offset",
              "mode", "tuning_step", "skip", "power", "comment"]
SPECIALS = {name: N_MEMORIES + i for i, name in enumerate(SPECIAL_LIMITS)}
SPECIALS[SPECIAL_HOME] = N_MEMORIES + N_LIMITS
for _i, _name in enumerate(SPECIAL_PMG):
    SPECIALS[_name] = N_MEMORIES + N_LIMITS + 1 + _i
SPECIALS_BY_NUMBER = {v: k for k, v in SPECIALS.items()}

DUPLEXES = ["", "-", "+", "split"]
# Tone mode nibble 0-4. Nibble 5 is the pager, which has no CHIRP
# equivalent and is an extra setting. 6-8 are the radio's D CODE, T DCS
# and D TONE. TSQL and DTCS with different TX and RX values are the cross
# modes Tone->Tone and DTCS->DTCS.
TMODES = ["", "Tone", "TSQL", "DTCS", "TSQL-R"]
TMODE_PAGER = 5
CROSS_MODES = {"Tone->Tone": 2, "DTCS->DTCS": 3, "DTCS->": 6,
               "Tone->DTCS": 7, "DTCS->Tone": 8}
CROSS_BY_NIBBLE = {6: "DTCS->", 7: "Tone->DTCS", 8: "DTCS->Tone"}
# Step nibble -> kHz
STEPS = [5.0, 6.25, 10.0, 12.5, 15.0, 20.0, 25.0, 50.0, 100.0]
# Step sizes the radio uses for the "frequency is off the step grid"
# flag, in 10 Hz units. 6.25 kHz is treated like 5 kHz.
STEP_CHECK = [500, 500, 1000, 1250, 1500, 2000, 2500, 5000, 10000]
# Power levels and their nibbles, checked against the radio's TX PWR
# menu. The radio itself writes 0 on factory channels, which is full power.
POWER_LEVELS = [chirp_common.PowerLevel("%d W" % w, watts=w)
                for w in (5, 20, 50, 85)]
POWER_NIBBLES = [8, 9, 10, 2]
BELLS = ["Off", "1 time", "3 times", "5 times", "8 times", "Continuous"]
# Characters the radio's name editor accepts.
LEGAL_NAME_CHARS = ('0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ '
                    '!"\\$#%\'()*+,-/|:<=>?@[&]^_')
NAME_LEN = 6
BAND = (136000000, 174000000)

# Record that set_memory() starts from: auto step on, 600 kHz offset,
# 88.5 Hz tones (index 8), full power.
NEW_RECORD = bytes([0x20, 0x00, 0x00, 0x20, 0, 0, 0, 0,
                    0x00, 0x00, 0x06, 0x00, 8, 8, 0, 0])


def _decode_name(raw):
    """Name from the 8 stored bytes, which are padded with 0xff"""
    return raw.rstrip(b"\xff").decode("ascii", errors="ignore").rstrip()


def _encode_name(name):
    name = name.rstrip()[:NAME_LEN].encode("ascii", "replace")
    return name.ljust(8, b"\xff")


def _list_value(options, raw, first=0):
    """List for a stored number; first is the number of the first option.
    CHIRP marks a number that is not in the list as invalid."""
    return RadioSettingValueMap(
        [(option, first + i) for i, option in enumerate(options)],
        mem_val=int(raw))


def _documented(setting, doc):
    setting.set_doc(doc)
    return setting


# Texts are the radio's own Setup Menu texts. The stored byte is the
# index into the list (pager codes are 1-based CTCSS tone numbers).
KEY_FUNCTIONS = ["ARTS", "SCN ON", "HOME", "RPT.SFT", "REV", "TX PWR",
                 "SQL.OFF", "T-CALL", "DW", "WX-CH"]
# The radio shows a pager code as two tone numbers, such as 05.47
PAGER_TONES = ["%02d (%.1f)" % (i + 1, t)
               for i, t in enumerate(chirp_common.TONES)]

# The 44 Setup Menu items in menu order. The function list stores for each
# item the F key (1-9) it is on, 0 = not on the list.
MENU_NAMES = [
    "APO", "AR MOD", "AR INT", "BCLO", "BEEP", "BELL", "CLK.TYP", "DIMMER",
    "DTMF", "DT TX", "DT MEM", "DT DLY", "DT SPD", "HOME", "MCGAIN",
    "PRG P1", "PRG P2", "PRG P3", "PRG P4", "PAG.CDR", "PAG.CDT", "RPT.REV",
    "RPT.SFT", "RPT.ARS", "RPT.FRQ", "SCN.ON", "SCN.RSM", "DW RVT",
    "SQL.TYP", "TON.FRQ", "DCS.COD", "DCS RV", "SQL.EXP", "TS MUT",
    "TS SPD", "STEP", "TEMP", "TOT", "TX PWR", "VER.DSP", "DC VLT", "WIDTH",
    "WX ALT", "WX VOL"]
N_FKEYS = 9
FKEY_NONE = "(none)"

DTMF_COUNT = 9
DTMF_LEN = 16
DTMF_CHARS = "0123456789ABCD*#"

_APO = ["OFF", "0.5H", "1.0H", "3.0H", "5.0H", "8.0H"]
_TOT = ["OFF", "1MIN", "2MIN", "3MIN", "5MIN", "10MIN", "15MIN", "20MIN",
        "30MIN"]

# (group, label, [(path in MEM_FORMAT, label, options or None for an OFF/ON
# setting, description)]) in display order
_GROUPS = [
    ("basic", "Basic", [
        ("settings.apo", "APO", _APO, "Automatic power-off timer"),
        ("settings.beep", "BEEP", ["OFF", "LOW", "HIGH"],
         "Key beeper level"),
        ("settings.dimmer", "DIMMER", ["OFF", "MID", "MAX"],
         "Display illumination level"),
        ("settings.mic_gain", "MCGAIN",
         ["MIN", "LOW", "NORMAL", "HIGH", "MAX"], "Microphone gain"),
        ("settings.tot", "TOT", _TOT, "Time-out timer"),
        ("settings.bclo", "BCLO", None, "Busy channel lock-out"),
    ]),
    ("arts", "ARTS", [
        ("settings.arts_beep", "AR MOD", ["OFF", "IN RNG", "OUTRNG"],
         "Beep behaviour during ARTS"),
        ("settings.arts_interval", "AR INT", ["30 SEC", "1 MIN"],
         "ARTS polling interval"),
    ]),
    ("rptscan", "Repeater and Scan", [
        ("settings.ars", "RPT.ARS", None, "Automatic repeater shift"),
        ("settings.scan_resume", "SCN.RSM",
         ["3SEC", "5SEC", "10SEC", "BUSY", "HOLD"], "Scan resume mode"),
        ("settings.dw_revert", "DW RVT", None,
         "Dual watch: always transmit on the priority channel"),
        ("pmg_auto_scan", "PMG auto scan", ["Manual", "Auto"],
         "Scan the PMG channels (P1-P5) automatically or step them by hand"),
    ]),
    ("squelch", "Squelch and Tone", [
        ("settings.sql_expansion", "SQL.EXP", None,
         "Separate squelch type for TX and RX"),
        ("settings.ts_mute", "TS MUT", None,
         "Receiver audio during tone search"),
        ("settings.ts_speed", "TS SPD", ["FAST", "SLOW"],
         "Tone search speed"),
    ]),
    ("keys", "Microphone Keys", [
        ("settings.prog_keys[%d]" % i, "PRG P%d" % (i + 1), KEY_FUNCTIONS,
         "Function of microphone key P%d" % (i + 1)) for i in range(4)
    ]),
    ("pager", "Pager", [
        ("settings.pager_rx[0]", "PAG.CDR tone 1", PAGER_TONES,
         "Receive pager code, first CTCSS tone"),
        ("settings.pager_rx[1]", "PAG.CDR tone 2", PAGER_TONES,
         "Receive pager code, second CTCSS tone"),
        ("settings.pager_tx[0]", "PAG.CDT tone 1", PAGER_TONES,
         "Transmit pager code, first CTCSS tone"),
        ("settings.pager_tx[1]", "PAG.CDT tone 2", PAGER_TONES,
         "Transmit pager code, second CTCSS tone"),
    ]),
    ("dtmf", "DTMF", [
        ("settings.dtmf_mode", "DTMF", ["MANUAL", "AUTO"],
         "DTMF auto dialer on/off"),
        ("settings.dtmf_delay", "DT DLY",
         ["50MS", "250MS", "450MS", "750MS", "1SEC"],
         "DTMF auto dialer TX delay"),
        ("settings.dtmf_speed", "DT SPD", ["50MS", "100MS"],
         "DTMF auto dialer sending speed"),
    ]),
    ("weather", "Weather", [
        ("settings.wx_alert", "WX ALT", None,
         "Weather alert on/off (USA only)"),
        ("settings.wx_volume", "WX VOL", ["NOR.VOL", "MAX.VOL"],
         "Weather alert volume (USA only)"),
    ]),
]


def _dtmf_text(raw):
    """Image DTMF memory (16 bytes) -> (text, editable). All zero is
    empty, else ASCII padded with "-"."""
    raw = bytes(raw)
    if not any(raw):
        return "", True
    text = raw.rstrip(b"-")
    try:
        text = text.decode("ascii")
    except UnicodeDecodeError:
        return "?" * len(text), False
    if not all(c in DTMF_CHARS for c in text):
        return "".join(c if c.isprintable() else "?" for c in text), False
    return text, True


def _dtmf_raw(text):
    text = text.rstrip(" ")
    if not text:
        return bytes(DTMF_LEN)
    return text.encode("ascii").ljust(DTMF_LEN, b"-")


@directory.register
class FT3185Radio(chirp_common.CloneModeRadio):
    """Yaesu FT-3185"""
    VENDOR = "Yaesu"
    MODEL = "FT-3185"
    BAUD_RATE = 115200
    _memsize = MEMSIZE

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.experimental = _(
            "This is a new driver for the FT-3185. Save a copy of the "
            "radio's current data (download it and save the file) before "
            "you upload anything.")
        rp.pre_download = _(
            "1. Connect the USB cable to the radio's USB jack.\n"
            "2. Turn the radio off. Hold [F MENU] and turn it on. The "
            "display shows M-EDTR.\n"
            "3. Press the right knob once. The display shows EDT TX and "
            "the radio's USB port restarts.\n"
            "4. Click OK. If the port can not be opened, start again and "
            "select the new port.\n"
            "5. Press and hold the right knob on the radio until the "
            "transfer starts.\n")
        rp.pre_upload = _(
            "1. Connect the USB cable to the radio's USB jack.\n"
            "2. Turn the radio off. Hold [F MENU] and turn it on. The "
            "display shows M-EDTR.\n"
            "3. Press the right knob once. The display shows EDT TX and "
            "the radio's USB port restarts. Turn the right knob to EDT "
            "RX.\n"
            "4. Click OK. If the port can not be opened, start again and "
            "select the new port.\n"
            "5. Press and hold the right knob on the radio until the "
            "transfer starts.\n")
        return rp

    def process_mmap(self):
        _check_image(self._mmap.get_packed())
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def sync_in(self):
        try:
            self._mmap = _download(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Failed to download from radio")
            raise errors.RadioError(
                "Failed to download from radio: %s" % e)
        self.process_mmap()

    def sync_out(self):
        try:
            _upload(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Failed to upload to radio")
            raise errors.RadioError("Failed to upload to radio: %s" % e)

    def get_raw_memory(self, number):
        _mem, _info = self._access(number)[:2]
        return repr(_mem) + repr(_info)

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_bank = False
        rf.has_ctone = True
        rf.has_rx_dtcs = True
        rf.has_dtcs_polarity = True
        rf.has_cross = True
        rf.has_tuning_step = True
        rf.has_settings = True
        rf.has_offset = True
        rf.has_name = True
        rf.has_mode = True
        rf.has_comment = False
        rf.can_odd_split = True
        rf.valid_modes = ["FM", "NFM"]
        rf.valid_tmodes = TMODES + ["Cross"]
        rf.valid_cross_modes = list(CROSS_MODES)
        rf.valid_duplexes = list(DUPLEXES)
        rf.valid_tuning_steps = sorted(STEPS)
        rf.valid_power_levels = list(POWER_LEVELS)
        rf.valid_skips = ["", "S"]
        rf.valid_dtcs_pols = ["NN", "RR"]
        rf.valid_name_length = NAME_LEN
        rf.valid_characters = LEGAL_NAME_CHARS
        rf.valid_bands = [BAND]
        rf.memory_bounds = (0, N_MEMORIES - 1)
        rf.valid_special_chans = sorted(
            SPECIALS, key=lambda n: SPECIALS[n])
        return rf

    def _access(self, number):
        """-> (record, meminfo, name, kind, special name).

        kind is 'mem', 'limit', 'home' or 'pmg'. number is a channel
        number, a special channel name or the number CHIRP gave a special
        channel. PMG slots have no meminfo and no name (both None).
        """
        if isinstance(number, str):
            if number not in SPECIALS:
                raise errors.InvalidMemoryLocation(
                    "Unknown special channel %s" % number)
            number = SPECIALS[number]
        if 0 <= number < N_MEMORIES:
            return (self._memobj.memory[number], self._memobj.info[number],
                    self._memobj.names[number], "mem", None)
        special = SPECIALS_BY_NUMBER.get(number)
        if special is None:
            raise errors.InvalidMemoryLocation(
                "Channel %s does not exist" % number)
        if special == SPECIAL_HOME:
            return (self._memobj.home, self._memobj.home_info,
                    self._memobj.home_name, "home", special)
        if special in SPECIAL_PMG:
            return (self._memobj.pmg[SPECIAL_PMG.index(special)], None, None,
                    "pmg", special)
        i = number - N_MEMORIES
        return (self._memobj.limit[i], self._memobj.limit_info[i],
                self._memobj.limit_names[i], "limit", special)

    def _pmg_count(self):
        """Number of used PMG slots; the radio uses the first ones."""
        return min(int(self._memobj.pmg_count), N_PMG)

    def _is_empty(self, _mem, _info, kind, special):
        if kind == "pmg":
            return SPECIAL_PMG.index(special) >= self._pmg_count()
        if kind == "home":
            # The used bit of HOME is not set by the radio itself.
            return int(_mem.freq) == 0
        return not int(_info.used)

    @staticmethod
    def _power_level(nibble):
        if nibble in POWER_NIBBLES:
            return POWER_LEVELS[POWER_NIBBLES.index(nibble)]
        return POWER_LEVELS[-1]

    def get_memory(self, number):
        _mem, _info, _name, kind, special = self._access(number)
        mem = chirp_common.Memory()
        if special:
            mem.number = SPECIALS[special]
            mem.extd_number = special
            # Special channels have a fixed place
            mem.immutable = ["number", "extd_number"]
        else:
            mem.number = number
        # What is fixed for this channel; set after the fields are filled in
        fixed = []
        empty = self._is_empty(_mem, _info, kind, special)
        if kind == "pmg":
            # PMG channels have no name and no skip setting
            fixed = ["name", "skip"]
            # The radio uses the first pmg_count slots: only the first
            # empty one can be filled and only the last used one deleted
            used = self._pmg_count()
            slot = SPECIAL_PMG.index(special)
            if empty and slot > used:
                fixed = PMG_LOCKED
            elif not empty and slot < used - 1:
                fixed = fixed + ["empty"]
        elif kind == "home":
            # The radio always has a home channel.
            fixed = ["empty"]
        if empty:
            mem.empty = True
            if kind == "pmg":
                mem.immutable += fixed
            return mem

        mem.freq = int(_mem.freq) * 10
        if _name is not None:
            mem.name = _decode_name(_name.get_raw())
        mem.mode = "NFM" if int(_mem.narrow) else "FM"
        mem.skip = "S" if _info is not None and int(_info.skip) else ""
        step = int(_mem.step)
        mem.tuning_step = STEPS[step] if step < len(STEPS) else STEPS[0]
        mem.power = self._power_level(int(_mem.power))

        duplex = int(_mem.duplex)
        mem.duplex = DUPLEXES[duplex] if duplex < len(DUPLEXES) else ""
        mem.offset = int(_mem.offset) * 10

        mem.rtone = chirp_common.TONES[min(int(_mem.tx_tone), 49)]
        mem.ctone = chirp_common.TONES[min(int(_mem.rx_tone), 49)]
        mem.dtcs = chirp_common.DTCS_CODES[min(int(_mem.tx_dcs), 103)]
        mem.rx_dtcs = chirp_common.DTCS_CODES[min(int(_mem.rx_dcs), 103)]
        mem.dtcs_polarity = "RR" if int(_mem.dcs_invert) else "NN"
        tmode = int(_mem.tmode)
        if tmode in CROSS_BY_NIBBLE:
            mem.tmode = "Cross"
            mem.cross_mode = CROSS_BY_NIBBLE[tmode]
        elif tmode < len(TMODES):
            mem.tmode = TMODES[tmode]
            if mem.tmode == "TSQL" and mem.rtone != mem.ctone:
                mem.tmode = "Cross"
                mem.cross_mode = "Tone->Tone"
            elif mem.tmode == "DTCS" and mem.dtcs != mem.rx_dtcs:
                mem.tmode = "Cross"
                mem.cross_mode = "DTCS->DTCS"
        mem.extra = self._get_extra(_mem, _info, mem)
        mem.immutable += fixed
        return mem

    @staticmethod
    def _get_extra(_mem, _info, mem):
        extra = RadioSettingGroup("extra", "Extra")
        extra.append(_documented(
            MemSetting("tmode", "Pager", RadioSettingValueBoolean(
                int(_mem.tmode) == TMODE_PAGER, mem_vals=(0, TMODE_PAGER))),
            "Pager (EPCS) squelch, which CHIRP has no tone mode for. Only "
            "used while the tone mode is empty."))
        extra.append(_documented(
            MemSetting("auto_step", "Auto step",
                       RadioSettingValueBoolean(bool(_mem.auto_step))),
            "STEP AUTO: the radio picks the tuning step from the band."))
        # PMG channels have neither of these two, but every memory must
        # have the same settings
        priority = RadioSettingValueBoolean(
            _info is not None and bool(_info.priority))
        show_name = RadioSettingValueBoolean(
            _info is not None and (bool(_info.show_name) or not mem.name))
        if _info is None:
            priority.set_mutable(False)
            show_name.set_mutable(False)
        extra.append(_documented(
            MemSetting("priority", "Priority", priority),
            "Priority channel for dual watch."))
        extra.append(_documented(
            MemSetting("show_name", "Show name", show_name),
            "Show the channel name, if it has one, instead of the "
            "frequency."))
        extra.append(_documented(
            MemSetting("bell", "Bell", _list_value(BELLS, _mem.bell)),
            "BELL: number of bell ringer repetitions for CTCSS, DCS and "
            "EPCS."))
        extra.append(_documented(
            MemSetting("clock_shift", "Clock shift (CLK.TYP B)",
                       RadioSettingValueBoolean(bool(_mem.clock_shift))),
            "CLK.TYP: shift the CPU clock to avoid birdies "
            "(off = TYP A, on = TYP B)."))
        return extra

    def set_memory(self, mem):
        number = mem.extd_number if mem.extd_number else mem.number
        _mem, _info, _name, kind, special = self._access(number)
        was_empty = self._is_empty(_mem, _info, kind, special)

        if kind == "pmg":
            self._check_pmg_order(special, mem.empty, was_empty)
        if mem.empty:
            self._erase(_info, kind, was_empty)
            return

        # Every field is written, nothing of the old channel is kept
        _mem.set_raw(NEW_RECORD)
        _mem.freq = mem.freq // 10
        _mem.narrow = 1 if mem.mode == "NFM" else 0
        _mem.step = STEPS.index(mem.tuning_step)
        # The radio's flag for a frequency that is off the step grid
        check = STEP_CHECK[int(_mem.step)]
        _mem.step_change = 1 if int(_mem.freq) % check else 0
        _mem.duplex = DUPLEXES.index(mem.duplex)
        # A simplex channel keeps a repeater shift for later use, but not
        # the TX frequency of a split
        if mem.duplex or mem.offset < BAND[0]:
            _mem.offset = mem.offset // 10
        if mem.power in POWER_LEVELS:
            _mem.power = POWER_NIBBLES[POWER_LEVELS.index(mem.power)]

        # Extra settings come only with a memory from this driver
        extra = {setting.get_name(): setting for setting in mem.extra or []
                 if isinstance(setting, MemSetting)}
        for name in ("tmode", "auto_step", "bell", "clock_shift"):
            if name in extra:
                extra[name].apply_to_memobj(_mem)
        self._set_tones(_mem, mem)

        if kind == "pmg":
            if was_empty:
                self._memobj.pmg_count = self._pmg_count() + 1
            return

        _name.set_raw(_encode_name(mem.name))
        _info.skip = 1 if mem.skip == "S" else 0
        _info.priority = 0
        # With this bit set, the radio shows the name and not the
        # frequency, also when the name is empty
        _info.show_name = 1 if mem.name.rstrip() else 0
        if "priority" in extra:
            extra["priority"].apply_to_memobj(_info)
        if _info.show_name and "show_name" in extra:
            extra["show_name"].apply_to_memobj(_info)
        if kind != "home":
            _info.used = 1

    @staticmethod
    def _set_tones(_mem, mem):
        """Set tone mode, tones and codes. The tone mode stays as it is
        (off or pager) if mem has none."""
        rtone, rx_dtcs = mem.rtone, mem.rx_dtcs
        if mem.tmode == "Cross":
            _mem.tmode = CROSS_MODES[mem.cross_mode]
        elif mem.tmode:
            _mem.tmode = TMODES.index(mem.tmode)
            # One value for TX and RX: ctone for TSQL, dtcs for DTCS
            if mem.tmode in ("TSQL", "TSQL-R"):
                rtone = mem.ctone
            elif mem.tmode == "DTCS":
                rx_dtcs = mem.dtcs
        _mem.tx_tone = chirp_common.TONES.index(rtone)
        _mem.rx_tone = chirp_common.TONES.index(mem.ctone)
        _mem.tx_dcs = chirp_common.DTCS_CODES.index(mem.dtcs)
        _mem.rx_dcs = chirp_common.DTCS_CODES.index(rx_dtcs)
        _mem.dcs_invert = 1 if mem.dtcs_polarity == "RR" else 0

    def _erase(self, _info, kind, was_empty):
        if kind == "home":
            raise errors.RadioError("The HOME channel can not be deleted")
        if kind == "pmg":
            if not was_empty:
                count = self._pmg_count() - 1
                self._memobj.pmg_count = count
                if int(self._memobj.pmg_current) >= count:
                    self._memobj.pmg_current = 0
        else:
            # Clear the used bit, keep the rest of the record.
            _info.used = 0

    def _check_pmg_order(self, special, erase, was_empty):
        """The radio uses the first pmg_count slots, so a slot can only be
        added after the last used one, and only that one can be deleted."""
        i = SPECIAL_PMG.index(special)
        count = self._pmg_count()
        if erase and not was_empty and i != count - 1:
            raise errors.RadioError(
                "Only the last used PMG channel (%s) can be deleted" %
                SPECIAL_PMG[count - 1])
        if not erase and was_empty and i != count:
            raise errors.RadioError(
                "PMG channels are used in order: fill %s first" %
                SPECIAL_PMG[count])

    def _fkey_names(self):
        """{F number: menu name} when the stored function list is a clean
        assignment (slot 1-9, one item per slot), else None."""
        slots = {}
        for i, v in enumerate(self._memobj.settings.fkey_slot):
            v = int(v)
            if not v:
                continue
            if v > N_FKEYS or v in slots:
                return None
            slots[v] = MENU_NAMES[i]
        return slots

    def _get_setting(self, path, label, options, doc):
        raw = self._memobj
        for part in path.replace("[", ".").replace("]", "").split("."):
            raw = raw[int(part)] if part.isdigit() else getattr(raw, part)
        if options is None:
            value = RadioSettingValueBoolean(bool(raw))
        else:
            # Pager codes are 1-based tone numbers
            value = _list_value(options, raw,
                                first=1 if options is PAGER_TONES else 0)
        return _documented(MemSetting(path, label, value), doc)

    def _get_dtmf_memory(self, i):
        text, editable = _dtmf_text(
            self._memobj.dtmf[i].digits.get_raw(asbytes=True))
        value = RadioSettingValueString(
            0, DTMF_LEN, text, autopad=False,
            charset=DTMF_CHARS if editable else
            chirp_common.CHARSET_ASCII + "?")
        value.set_mutable(editable)
        return _documented(
            RadioSetting("dtmf_mem%d" % (i + 1), "DT MEM %d" % (i + 1),
                         value),
            "DTMF auto dialer memory %d (up to 16 characters of 0-9, A-D, "
            "* and #)" % (i + 1))

    def get_settings(self):
        top = RadioSettings()
        for name, label, items in _GROUPS:
            group = RadioSettingGroup(name, label)
            for item in items:
                group.append(self._get_setting(*item))
            top.append(group)

        for i in range(DTMF_COUNT):
            top["dtmf"].append(self._get_dtmf_memory(i))

        # Function list. Only offered when the bytes are a clean
        # assignment, otherwise writing it back could change them.
        slots = self._fkey_names()
        if slots is not None:
            group = RadioSettingGroup("fkeys", "Function List")
            options = [FKEY_NONE] + MENU_NAMES
            for n in range(1, N_FKEYS + 1):
                group.append(_documented(
                    RadioSetting("fkey%d" % n, "F%d" % n,
                                 RadioSettingValueList(
                                     options, current_index=options.index(
                                         slots.get(n, FKEY_NONE)))),
                    "Menu item on function list key F%d" % n))
            top.append(group)
        return top

    def set_settings(self, settings):
        fkeys = {}
        # What is left are the settings with their own encoding
        for element in settings.apply_to(self._memobj):
            name = element.get_name()
            if name.startswith("fkey"):
                fkeys[int(name[len("fkey"):])] = element
            elif name.startswith("dtmf_mem") and element.changed():
                i = int(name[len("dtmf_mem"):]) - 1
                self._memobj.dtmf[i].digits.set_raw(
                    _dtmf_raw(str(element.value)))
        if any(element.changed() for element in fkeys.values()):
            self._set_fkeys(fkeys)

    def _set_fkeys(self, fkeys):
        assigned = {}
        for n, element in fkeys.items():
            item = str(element.value)
            if item == FKEY_NONE:
                continue
            if item in assigned:
                raise InvalidValueError("%s is on both F%d and F%d" % (
                    item, assigned[item], n))
            assigned[item] = n
        for i, item in enumerate(MENU_NAMES):
            self._memobj.settings.fkey_slot[i] = assigned.get(item, 0)
