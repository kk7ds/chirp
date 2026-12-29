# Alinco DR-635T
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

# Cloning runs at 9600 8N1 on one shared wire, so everything that is sent
# echoes. The side with the data leads, and the other answers each line:
#   DR620M2T                 the ID, which CHIRP sends with \r\n
#   AL~F0300W<64 hex>\r\n    one of 232 blocks of 32 bytes
#   AL~FEND\r\n              the end
# CHIRP answers OK\r\n. The radio answers \r\nOK\r\n, or an ERROR line.
# The image is the ID followed by radio memory 0x0300 to 0x1FFF.

import re
import time

from chirp import bitwise, chirp_common, directory, errors, memmap
from chirp.drivers import alinco
from chirp.settings import MemSetting, RadioSettingGroup, RadioSettings, \
    RadioSettingValueBoolean, RadioSettingValueMap

OK = b"\r\nOK\r\n"
END = b"AL~FEND\r\n"
FIRST, LIMIT, BLOCK = 0x0300, 0x2000, 32
ADDRS = range(FIRST, LIMIT, BLOCK)
LINE_SIZE = 9 + 2 * BLOCK + 2
LINE = re.compile(rb"AL~F([0-9A-F]{4})W([0-9A-F]{64})\r\n")

# Offsets are 0x02F8 below the radio's own addresses. In the "used" tables,
# the special channels follow the numbered ones.
MEM_FORMAT = """
struct mem {
  bbcd freq[4];
  bbcd offset[4];
  u8 duplex;
  u8 step;
  u8 tmode;
  u8 rtone;
  u8 ctone;
  u8 dtcs_tx;
  u8 dtcs_rx;
  u8 unknown1:3,
     narrow:1,
     am:1,
     bclo:1,
     unknown2:2;
  u8 name[7];
  u8 unknown3[3];
  u8 unknown4:5,
     clock_shift:1,
     unknown5:2;
  u8 unknown6:7,
     bell:1;
  u8 unknown7[4];
};

u8 ident[8];
u8 unknown1[3];
struct {
  u8 alert;
  u8 tot;
  u8 totp;
  u8 unknown1;
  u8 apo;
  u8 beep;
  u8 scan;
  u8 menu_position;
  u8 unknown2[10];
  u8 unknown3:2,
     tx_color:2,
     rx_color:2,
     standby_color:2;
  u8 lamp;
  u8 unknown4;
  u8 packet_speed;
  u8 beacon;
} settings;

#seekto 0x0028;
lbit common_used[48];
#seekto 0x0038;
lbit common_skip[40];

#seekto 0x004B;
u8 vhf_squelch;
u8 vhf_power;
#seekto 0x0068;
lbit vhf_used[88];
#seekto 0x0078;
lbit vhf_skip[80];

#seekto 0x008B;
u8 uhf_squelch;
u8 uhf_power;
#seekto 0x0098;
lbit uhf_used[88];
#seekto 0x00A8;
lbit uhf_skip[80];

#seekto 0x0108;
struct mem common[40];
struct mem common_special[2];

#seekto 0x0788;
struct mem vhf_special[4];
struct mem vhf[80];

#seekto 0x1288;
struct mem uhf_special[4];
struct mem uhf[80];
"""

OFF_ON = ["OFF", "ON"]
COLORS = ["1 Red (amber)", "2 Blue", "3 Violet"]
POWERS = ["Low, 5 W", "Mid, 20 W"]
LEVELS = [str(level) for level in range(21)]
# path, label, choices, value stored for the first choice, explanation
SETTINGS = [
    ("operating", "Operating", [
        ("vhf_power", "VHF power", POWERS + ["High, 50 W"], 0,
         "One setting for the whole VHF side, not one per channel"),
        ("uhf_power", "UHF power", POWERS + ["High, 35 W"], 0,
         "One setting for the whole UHF side, not one per channel"),
        ("vhf_squelch", "VHF squelch", LEVELS, 0,
         "Higher needs a stronger signal to open"),
        ("uhf_squelch", "UHF squelch", LEVELS, 0,
         "Higher needs a stronger signal to open"),
        ("settings.scan", "Scan resume",
         ["TIMER, after 5 seconds", "BUSY, when the signal ends"], 0,
         "TIMER or BUSY in the radio's menu"),
        ("settings.tot", "Transmit time-out (TOT)",
         ["OFF"] + ["%d seconds" % s for s in range(30, 451, 30)], 0,
         "Stops a transmission that runs too long"),
        ("settings.totp", "Time-out penalty (TOTP)",
         ["OFF"] + ["%d seconds" % s for s in range(1, 16)], 0,
         "How long the radio blocks transmit after a time-out"),
        ("settings.apo", "Automatic power off (APO)", OFF_ON, 0,
         "ON turns the radio off after 30 minutes without use"),
    ]),
    ("display", "Display and sound", [
        ("settings.beep", "Beep volume (BEEP)", ["OFF", "1", "2", "3"], 0,
         "Key beep volume"),
        ("settings.alert", "Tone burst (ALERT)",
         ["ALERT", "1750 Hz", "2100 Hz", "1000 Hz", "1450 Hz"], 0,
         "Tone sent to open repeaters that need a tone burst"),
        ("settings.lamp", "Display brightness (LAMP)",
         ["1 dimmest", "2", "3", "4 brightest"], 0,
         "Display brightness"),
        ("settings.tx_color", "Transmit color (TX-COL)", COLORS, 1,
         "Display color while transmitting"),
        ("settings.rx_color", "Receive color (RX-COL)", COLORS, 1,
         "Display color while receiving"),
        ("settings.standby_color", "Standby color (SB-COL)", COLORS, 1,
         "Display color while waiting for a signal"),
    ]),
    ("packet", "Packet (EJ-50U)", [
        ("settings.packet_speed", "Packet speed (HB)",
         ["1200 bps", "9600 bps"], 0,
         "Used only with the optional packet unit"),
        ("settings.beacon", "Beacon interval (BCON)",
         ["OFF", "30 seconds", "1 minute", "3 minutes", "5 minutes",
          "10 minutes", "20 minutes", "30 minutes"], 0,
         "Used only with the optional packet unit"),
    ]),
]

# Kept with each memory: name, label, explanation
EXTRAS = [
    ("bclo", "Busy channel lockout (BCLO)",
     "Blocks transmit while a signal is on the channel"),
    ("bell", "Bell (BELL)", "Rings when a call opens the squelch"),
    ("clock_shift", "Clock shift (CKSFT)",
     "Moves the radio's own clock noise off this frequency"),
]

STEPS = [5.0, 8.33, 10.0, 12.5, 15.0, 20.0, 25.0, 30.0, 50.0, 100.0]
# Numbered without 69.3 Hz, unlike the DR-x35 radios
TONES = tuple(t for t in alinco.ALINCO_TONES if t != 69.3)
DTCS = tuple(sorted(chirp_common.DTCS_CODES + (645,)))
# The radio always receives AM here
AIRBAND = (108000000, 135995000)


def _pick(table, index, default):
    return table[index] if index < len(table) else default


@directory.register
class DR635Radio(alinco.AlincoStyleRadio):
    """Alinco DR-635T"""
    VENDOR = "Alinco"
    MODEL = "DR-635T"
    BAUD_RATE = 9600
    _model = b"DR620M2T"

    # Set by the three memory areas below. The special channels follow the
    # numbered ones.
    _area = ""
    _bounds = (0, 0)
    _special = []
    _bands = [(87500000, 174000000), (335000000, 480000000)]

    @classmethod
    def get_prompts(cls):
        # The manual says never to clone in V-V/U-U mode, where the radio can
        # trade the settings of its VHF and UHF sides.
        rp = chirp_common.RadioPrompts()
        rp.pre_download = _(
            "1. Turn radio off.\n"
            "2. Connect cable to external SP jack.\n"
            "3. Turn radio on, ensure UHF/VHF mode.\n"
            "4. Hold [FUNC] and press [CALL] (\"CLONE\" displayed).\n"
            "5. <b>After clicking OK</b>, press the [PTT] switch once.\n")
        rp.pre_upload = _(
            "1. Turn radio off.\n"
            "2. Connect cable to external SP jack.\n"
            "3. Turn radio on, ensure UHF/VHF mode.\n"
            "4. Click OK (\"PASS\" displays when done).\n"
            "5. Turn radio off and on again.\n")
        return rp

    def _status(self, done, msg):
        if self.status_fn:
            status = chirp_common.Status()
            status.cur, status.max, status.msg = done, len(ADDRS), msg
            self.status_fn(status)

    def _start(self, data, length, expected):
        """Send the first line and return the answer, length bytes long

        The radio usually refuses the first thing it is sent, and does so
        while it is still arriving, so the two collide on the shared wire.
        The next try works.
        """
        heard = b""
        for _try in range(3):
            self._send(data)
            answer = self._read(length)
            if len(answer) == length and expected in answer:
                return answer
            heard += answer
            time.sleep(1)
            self.pipe.reset_input_buffer()
        if heard:
            raise errors.RadioError("The radio refused to start")
        raise errors.RadioNoResponse()

    def _exchange(self, data, length):
        """Send a line and return the answer, length bytes long"""
        # Let go of the shared wire between lines
        time.sleep(0.05)
        self._send(data)
        answer = self._read(length)
        if len(answer) != length:
            raise errors.RadioError("The radio stopped responding")
        return answer

    def _wait_for_radio(self):
        """Wait for the user to press the switch that starts the download"""
        self._status(0, "Press the PTT switch once")
        stop = time.monotonic() + 90
        while time.monotonic() < stop:
            ident = self.pipe.read(len(self._model))
            if ident:
                # The timeout can fall just after the ID begins
                ident += self.pipe.read(len(self._model) - len(ident))
                if ident != self._model:
                    raise errors.RadioError("This radio is not a DR-635T")
                return
        raise errors.RadioNoResponse()

    def _download(self, limit):
        self._wait_for_radio()
        data = self._model
        for i, addr in enumerate(ADDRS):
            if i == 0:
                answer = self._start(b"OK\r\n", LINE_SIZE, b"AL~F")
            else:
                answer = self._exchange(b"OK\r\n", LINE_SIZE)
            line = LINE.fullmatch(answer)
            if not line or int(line[1], 16) != addr:
                raise errors.RadioError("Unexpected data from the radio")
            data += bytes.fromhex(line[2].decode())
            self._status(i + 1, "Downloading from radio")
        if self._exchange(b"OK\r\n", len(END)) != END:
            raise errors.RadioError("Unexpected data from the radio")
        return memmap.MemoryMapBytes(data)

    def _identify(self):
        self._start(self._model + b"\r\n", len(OK), b"OK")
        return True

    def _upload_line(self, line):
        if self._exchange(line, len(OK)) != OK:
            raise errors.RadioError("The radio refused the data")

    def _upload(self, limit):
        self._identify()
        data = self._mmap.get_packed()[len(self._model):]
        for i, addr in enumerate(ADDRS):
            block = data[addr - FIRST:addr - FIRST + BLOCK]
            self._upload_line(b"AL~F%04XW%s\r\n" % (
                addr, block.hex().upper().encode()))
            self._status(i + 1, "Uploading to radio")
        self._upload_line(END)

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def get_sub_devices(self):
        return [DR635Common(self._mmap), DR635VHF(self._mmap),
                DR635UHF(self._mmap)]

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_sub_devices = self.VARIANT == ""
        rf.memory_bounds = self._bounds
        rf.valid_bands = self._bands
        rf.valid_modes = ["FM", "NFM", "AM"]
        rf.valid_duplexes = alinco.DUPLEX
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_cross_modes = ["Tone->Tone"]
        rf.has_cross = True
        rf.valid_tones = TONES
        rf.valid_dtcs_codes = DTCS
        rf.valid_tuning_steps = STEPS
        rf.valid_skips = ["", "S"]
        rf.valid_special_chans = list(self._special)
        rf.valid_name_length = 7
        rf.has_ctone = True
        rf.has_bank = False
        rf.has_dtcs_polarity = False
        rf.has_settings = self.VARIANT == ""
        return rf

    def get_settings(self):
        groups = []
        for gname, glabel, items in SETTINGS:
            group = RadioSettingGroup(gname, glabel)
            for path, label, choices, first, doc in items:
                _obj = self._memobj
                for name in path.split("."):
                    _obj = getattr(_obj, name)
                setting = MemSetting(path, label, RadioSettingValueMap(
                    [(c, first + i) for i, c in enumerate(choices)],
                    int(_obj)))
                setting.set_doc(doc)
                group.append(setting)
            groups.append(group)
        return RadioSettings(*groups)

    def set_settings(self, settings):
        settings.apply_to(self._memobj)

    def _find(self, number):
        """Return the index in the bit tables and the record of a memory"""
        first, last = self._bounds
        count = last - first + 1
        if number in self._special:
            index = count + self._special.index(number)
        else:
            index = number - first
        if index < count:
            return index, getattr(self._memobj, self._area)[index]
        special = getattr(self._memobj, self._area + "_special")
        return index, special[index - count]

    def get_raw_memory(self, number):
        return repr(self._find(number)[1])

    def _flags(self, name):
        """Return this area's "used" or "skip" table"""
        return getattr(self._memobj, "%s_%s" % (self._area, name))

    def get_memory(self, number):
        index, _mem = self._find(number)
        mem = chirp_common.Memory()
        mem.number = self._bounds[0] + index
        used = bool(self._flags("used")[index])
        if number in self._special:
            # The radio shows no name for these and never scans them
            mem.extd_number = number
            mem.immutable = ["number", "extd_number", "name", "skip"]
            if mem.extd_number == "CALL":
                # Always there, and the radio cannot delete it
                mem.immutable.append("empty")
                used = True
        if not used:
            mem.empty = True
            return mem
        mem.freq = int(_mem.freq) * 100
        mem.tuning_step = _pick(STEPS, int(_mem.step), 5.0)
        if mem.tuning_step == 8.33 and chirp_common.is_airband(mem.freq):
            # The radio rounds 8.33 kHz channels to 100 Hz
            mem.freq = chirp_common.fix_rounded_step(mem.freq)
        mem.offset = int(_mem.offset) * 100
        mem.duplex = _pick(alinco.DUPLEX, int(_mem.duplex), "")
        mem.tmode = _pick(alinco.TMODES, int(_mem.tmode), "")
        mem.rtone = _pick(TONES, int(_mem.rtone), 88.5)
        mem.ctone = _pick(TONES, int(_mem.ctone), 88.5)
        if mem.tmode == "TSQL" and mem.rtone != mem.ctone:
            mem.tmode = "Cross"
        mem.dtcs = _pick(DTCS, int(_mem.dtcs_tx), 23)
        mem.mode = "AM" if _mem.am else "NFM" if _mem.narrow else "FM"
        mem.extra = RadioSettingGroup("extra", "Extra")
        for name, label, doc in EXTRAS:
            setting = MemSetting(name, label, RadioSettingValueBoolean(
                bool(getattr(_mem, name))))
            setting.set_doc(doc)
            mem.extra.append(setting)
        if mem.extd_number:
            return mem
        mem.name = alinco._get_name(_mem).rstrip()
        mem.skip = "S" if self._flags("skip")[index] else ""
        return mem

    def validate_memory(self, mem):
        msgs = super().validate_memory(mem)
        if (chirp_common.in_range(mem.freq, [AIRBAND])
                and mem.mode != "AM"):
            msgs.append(chirp_common.ValidationWarning(
                _("Frequency in this range requires AM mode")))
        if not mem.empty and mem.duplex and mem.offset >= 100000000:
            msgs.append(chirp_common.ValidationError(
                "The largest shift this radio holds is 99.995 MHz"))
        return msgs

    @staticmethod
    def _step_for(mem):
        """The step asked for, or the first one that reaches the frequency"""
        for step in (mem.tuning_step, 5.0, 12.5):
            if step == 8.33:
                reached = chirp_common.is_airband(mem.freq)
            else:
                reached = mem.freq % round(step * 1000) == 0
            if step in STEPS and reached:
                return STEPS.index(step)
        return 0

    def set_memory(self, mem):
        number = mem.extd_number or mem.number
        existing = self.get_memory(number)
        self.check_set_memory_immutable_policy(existing, mem)
        index, _mem = self._find(number)
        self._flags("used")[index] = not mem.empty
        if not mem.extd_number:
            self._flags("skip")[index] = not mem.empty and mem.skip == "S"
        if mem.empty:
            return
        if existing.empty:
            _mem.set_raw(b"\x00" * 29 + b"\xff" * 3)
        _mem.freq = mem.freq // 100
        _mem.offset = mem.offset // 100
        _mem.duplex = alinco.DUPLEX.index(mem.duplex)
        _mem.step = self._step_for(mem)
        # TSQL uses one tone both ways. Cross is the same mode with two.
        tmode = "TSQL" if mem.tmode == "Cross" else mem.tmode
        _mem.tmode = alinco.TMODES.index(tmode)
        _mem.rtone = TONES.index(
            mem.ctone if mem.tmode == "TSQL" else mem.rtone)
        _mem.ctone = TONES.index(mem.ctone)
        _mem.dtcs_tx = _mem.dtcs_rx = DTCS.index(mem.dtcs)
        _mem.am = mem.mode == "AM"
        _mem.narrow = mem.mode == "NFM"
        for setting in mem.extra:
            setting.apply_to_memobj(_mem)
        if mem.extd_number:
            return
        _mem.name = alinco._set_name(mem, _mem)


class DR635Common(DR635Radio):
    """Memories 100 to 139, which hold VHF or UHF"""
    VARIANT = "100-139"
    _area = "common"
    _bounds = (100, 139)
    _special = ["AL", "AH"]


class DR635VHF(DR635Radio):
    """VHF memories 00 to 79"""
    VARIANT = "VHF"
    _area = "vhf"
    _bounds = (0, 79)
    _special = ["CALL", "CH99", "PL", "PH"]
    _bands = [(87500000, 174000000)]


class DR635UHF(DR635Radio):
    """UHF memories 00 to 79"""
    VARIANT = "UHF"
    _area = "uhf"
    _bounds = (0, 79)
    _special = ["CALL", "CH99", "PL", "PH"]
    _bands = [(335000000, 480000000)]
