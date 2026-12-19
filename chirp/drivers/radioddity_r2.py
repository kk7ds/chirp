# Copyright August 2018 Klaus Ruebsam <dg5eau@ruebsam.eu>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import time
import struct
import logging

from chirp import chirp_common, directory, kenwood_tone, memmap
from chirp import bitwise, errors, util
from chirp.settings import MemSetting, RadioSetting, RadioSettingGroup, \
    RadioSettingValueInteger, RadioSettingValueList, \
    RadioSettingValueBoolean, RadioSettings

LOG = logging.getLogger(__name__)

# memory map
# 0000 copy of channel 16: 0100 - 010F
# 0010 Channel 1
# 0020 Channel 2
# 0030 Channel 3
# 0040 Channel 4
# 0050 Channel 5
# 0060 Channel 6
# 0070 Channel 7
# 0080 Channel 8
# 0090 Channel 9
# 00A0 Channel 10
# 00B0 Channel 11
# 00C0 Channel 12
# 00D0 Channel 13
# 00E0 Channel 14
# 00F0 Channel 15
# 0100 Channel 16
# 03C0 various settings

# the last three bytes of every channel are identical
# to the first three bytes of the next channel in row.
# However it will automatically be filled by the radio itself

MEM_FORMAT = """
#seekto 0x0010;
struct {
  lbcd rx_freq[4];
  lbcd tx_freq[4];
  lbcd rx_tone[2];
  lbcd tx_tone[2];
  u8 unknown1:1,
    compand:1,
    scramb:1,
    scanadd:1,
    power:1,
    mode:1,
    unknown2:1,
    bclo:1;
  u8 reserved[3];
} memory[%(memnum)i];

#seekto 0x03C0;
struct {
  u8 unknown3c08:1,
      scanmode:1,
      unknown3c06:1,
      unknown3c05:1,
      voice:2,
      save:1,
      beep:1;
  u8 squelch;
  u8 unknown3c2;
  u8 timeout;
  u8 voxgain;
  u8 specialcode;
  u8 unknown3c6;
  u8 voxdelay;
} settings;

"""

# Memory map of the newer revision of the Retevis RT24 (CHIRP issue
# #12668), which only answers the programming string T999RAM. This is
# the "new RT24" Retevis announced in October 2026 and sells under the
# same name as the original, with a one-piece antenna and USB-C
# charging where the original has a detachable antenna and a charging
# dock. The map differs from the one above in every respect that
# matters. One page of 0x100 bytes, repeated four times at 0x0000,
# 0x0100, 0x0200 and 0x0300 (the firmware copies every write to all
# four):
#
#   +000 Channel 1   (13 bytes each, no reserved bytes)
#   +00D Channel 2
#   ...
#   +0C3 Channel 16
#   +0D0 13 bytes of settings
#   +0DD 0xFF padding; the Retevis software keeps a password at +0DD,
#        which CHIRP never writes
#
# The settings are laid out as the Retevis software (RT24.exe,
# DataControlConvert.ControlToDataNew) reads and writes them, fields
# declared most significant bit first. What the software does not write
# (unknown1 of the first byte, unknown2, the low bits of unknown3 and
# unknown4) differs between radios and changes by itself on one radio.
# CHIRP leaves it as the image has it.
#
# Frequencies are little endian binary in units of 10 Hz instead of BCD,
# and the tones are as the tone model of the class encodes them (see
# RetevisRT24V2._tone_model). The flags byte is as in the original
# layout; transmit is disabled by an erased tx_freq. A read of 8 bytes
# is answered with 13 and is not acknowledged; a write is acknowledged.
#
# Worked out from the Retevis software for this radio and checked against
# a real one: the layout, CTCSS, DCS in both polarities, separate TX and
# RX tones, wide/narrow, scan skip, busy lockout, scramble, compand and
# transmit disabled. Not checked: high power.
MEM_FORMAT_V2 = """
struct {
  ul32 rx_freq;
  ul32 tx_freq;
  ul16 rxtone;
  ul16 txtone;
  u8 unknown1:1,
    compand:1,
    scramb:1,
    scanadd:1,
    power:1,
    mode:1,
    unknown2:1,
    bclo:1;
} memory[%(memnum)i];
struct {
  u8 rogerbeep:1,
     scanmode:1,
     codec:1,
     unknown1:1,
     lowbattery:1,
     voice:1,
     save:1,
     beep:1;
  u8 squelch;
  u8 timeout;
  u8 voxgain;
  u8 voxdelay;
  u8 unknown2;
  u8 voxswitch:1,
     unknown3:7;
  u8 sidekey1short;
  u8 sidekey2short;
  u8 sidekey1long;
  u8 sidekey2long;
  u8 unknown4[2];
} settings;

"""

# An erased frequency in the V2 layout
ERASED_FREQ = 0xFFFFFFFF

CMD_ACK = b"\x06"
CMD_ALT_ACK = b"\x53"
CMD_STX = b"\x02"
CMD_ENQ = b"\x05"

POWER_LEVELS = [chirp_common.PowerLevel("Low",  watts=0.50),
                chirp_common.PowerLevel("High", watts=3.00)]
TIMEOUT_LIST = ["Off"] + ["%s seconds" % x for x in range(30, 330, 30)]
SCANMODE_LIST = ["Carrier", "Timer"]
VOICE_LIST = ["Off", "Chinese", "English"]
# Options of the newer RT24 revision, which differ for these
VOICE_LIST_V2 = ["Off", "English"]
VOX_LIST_V2 = ["Off"] + ["%s" % x for x in range(1, 10)]
SIDEKEY_LIST = ["OFF", "Monitor Momentary", "Scan", "Channel Lock", "Vox",
                "Battery Announcement", "Emergency alarm", "RogerBeep"]
VOX_LIST = ["Off"] + ["%s" % x for x in range(1, 9)]
VOXDELAY_LIST = ["0.5", "1.0", "1.5", "2.0", "2.5", "3.0"]
MODE_LIST = ["FM", "NFM"]

TONES = chirp_common.TONES
DTCS_CODES = chirp_common.DTCS_CODES

FRS16_FREQS = [462562500, 462587500, 462612500, 462637500,
               462662500, 462625000, 462725000, 462687500,
               462712500, 462550000, 462575000, 462600000,
               462650000, 462675000, 462700000, 462725000]

PMR_FREQS1 = [446006250, 446018750, 446031250, 446043750, 446056250,
              446068750, 446081250, 446093750]
PMR_FREQS2 = [446106250, 446118750, 446131250, 446143750, 446156250,
              446168750, 446181250, 446193750]

PMR_FREQS = PMR_FREQS1 + PMR_FREQS2

VALID_CHARS = chirp_common.CHARSET_ALPHANUMERIC + \
    "`{|}!\"#$%&'()*+,-./:;<=>?@[]^_"


def _r2_enter_programming_mode(radio):
    """Put the radio in programming mode with its own programming string.

    The caller has to call _r2_exit_programming_mode() afterwards,
    whether the clone succeeds or not.
    """
    serial = radio.pipe
    magic = radio._magic

    LOG.debug("Sending program mode string %s" % magic)
    exito = False
    ack = b""
    # Nothing can be pending that belongs to this conversation yet; drop
    # leftovers (e.g. bytes buffered by the adapter while the port was
    # closed) so they are not taken for a reply.
    serial.reset_input_buffer()
    serial.write(CMD_STX)
    for i in range(0, 5):
        for j in range(0, len(magic)):
            serial.write(magic[j:j + 1])
        reply = serial.read(1)
        if reply == CMD_ACK:
            exito = True
            break
        # Remember what the radio said, if anything
        ack = reply or ack

    # check if we had EXITO
    if exito is False:
        if not ack:
            raise errors.RadioNoResponse()
        LOG.error("Radio replied %s to the program mode string; expected "
                  "an acknowledgement" % util.hexprint(ack))
        msg = "The radio did not accept program mode after five tries.\n"
        msg += "Check your interface cable and power cycle your radio."
        raise errors.RadioError(msg)

    try:
        serial.write(CMD_STX)
        ident = serial.read(8)
    except:
        raise errors.RadioError("Error communicating with radio")

    # No idea yet what the next 7 bytes stand for
    # as long as they start with ACK (or ALT_ACK on some devices) we are fine
    if not ident.startswith(CMD_ACK) and not ident.startswith(CMD_ALT_ACK):
        LOG.debug(util.hexprint(ident))
        raise errors.RadioError("Radio returned unknown identification string")

    try:
        serial.write(CMD_ACK)
        ack = serial.read(1)
    except:
        raise errors.RadioError("Error communicating with radio")

    if ack != CMD_ACK:
        raise errors.RadioError("Radio refused to enter programming mode")

    # the next 6 bytes represent the 6 digit password
    # they are somehow coded where '1' becomes x01 and 'a' becomes x25
    try:
        serial.write(CMD_ENQ)
        ack = serial.read(6)
    except:
        raise errors.RadioError("Error communicating with radio")

    # we will only read if no password is set
    if ack != b"\xFF\xFF\xFF\xFF\xFF\xFF":
        raise errors.RadioError("Radio is password protected")
    try:
        serial.write(CMD_ACK)
        ack = serial.read(1)

    except:
        raise errors.RadioError("Error communicating with radio 2")

    # The latest Retevis RT24 (and likely the RT24V and H777S) models no
    # longer acknowledge the CMD_ACK above so the 'ack' will be empty and
    # fail the check causing cloning to fail.
    #
    # The factory CPS continues with or without an ack so CHIRP will
    # behave the same way.
    if ack and ack != CMD_ACK:
        raise errors.RadioError("Radio refused to enter programming mode 2")


def _r2_exit_programming_mode(radio):
    serial = radio.pipe
    try:
        serial.write(CMD_ACK)
    except:
        raise errors.RadioError("Radio refused to exit programming mode")


def _r2_read_block(radio, block_addr, block_size):
    """Read @block_size bytes at @block_addr.

    The radio answers with a header and radio._reply_size bytes of data,
    of which the ones asked for are returned: the original revisions
    answer a request of 8 bytes with 8 and acknowledge the ACK that is
    sent after the block, the V2 revision answers with 13 and does
    not.
    """
    serial = radio.pipe

    cmd = struct.pack(">cHb", b'R', block_addr, block_size)
    expectedresponse = b"W" + cmd[1:]
    radio.pipe.log('Reading block %04x' % block_addr)

    try:
        for j in range(0, len(cmd)):
            time.sleep(0.005)
            serial.write(cmd[j:j + 1])

        response = serial.read(4 + radio._reply_size)
        if (len(response) < 4 + radio._reply_size or
                response[:4] != expectedresponse):
            raise Exception("Error reading block %04x." % (block_addr))

        block_data = response[4:4 + block_size]

        time.sleep(0.005)
        serial.write(CMD_ACK)
        if radio._read_ack and serial.read(1) != CMD_ACK:
            raise Exception("No ACK reading block %04x." % (block_addr))
    except:
        raise errors.RadioError("Failed to read block at %04x" % block_addr)

    return block_data


def _r2_write_block(radio, block_addr, block_size):
    serial = radio.pipe

    cmd = struct.pack(">cHb", b'W', block_addr, block_size)
    data = radio.get_mmap()[block_addr:block_addr + block_size]

    radio.pipe.log('Writing block %04x' % block_addr)

    try:
        for j in range(0, len(cmd)):
            serial.write(cmd[j:j + 1])
            if radio._write_delay:
                time.sleep(radio._write_delay)
        for j in range(0, len(data)):
            serial.write(data[j:j + 1])
            if radio._write_delay:
                time.sleep(radio._write_delay)
        if serial.read(1) != CMD_ACK:
            raise Exception("No ACK")
    except:
        raise errors.RadioError("Failed to send block "
                                "%04x to radio" % block_addr)


def _r2_read_image(radio):
    """Read the whole memory, block by block (no handshake)"""
    data = b""

    status = chirp_common.Status()
    status.msg = "Cloning from radio"

    status.cur = 0
    status.max = radio._memsize

    for addr in range(0, radio._memsize, radio._block_size):
        status.cur = addr + radio._block_size
        radio.status_fn(status)

        block = _r2_read_block(radio, addr, radio._block_size)
        data += block

    return data


def _r2_write_image(radio):
    """Write the upload ranges of the image, block by block (no handshake)"""
    status = chirp_common.Status()
    status.msg = "Uploading to radio"

    status.cur = 0
    status.max = sum(end - start for start, end, _size in radio._ranges)

    for start_addr, end_addr, block_size in radio._ranges:
        for addr in range(start_addr, end_addr, block_size):
            status.cur += block_size
            radio.status_fn(status)
            _r2_write_block(radio, addr, block_size)


def do_download(radio, ident=True):
    """Download the memory of the radio.

    @ident is False when the radio has been put in programming mode
    already, by detect_from_serial().
    """
    LOG.debug("download")

    try:
        if ident:
            _r2_enter_programming_mode(radio)
        data = _r2_read_image(radio)
    finally:
        _r2_exit_programming_mode(radio)

    return memmap.MemoryMapBytes(data)


def do_upload(radio):
    try:
        _r2_enter_programming_mode(radio)
        _r2_write_image(radio)
    finally:
        _r2_exit_programming_mode(radio)


@directory.register
class RadioddityR2(chirp_common.CloneModeRadio):
    """Radioddity R2"""
    VENDOR = "Radioddity"
    MODEL = "R2"
    BAUD_RATE = 9600

    # The programming string the radio answers
    _magic = b"TYOGRAM"
    _mem_format = MEM_FORMAT

    # definitions on how to read StartAddr EndAddr BlockZize
    _ranges = [
               (0x0000, 0x01F8, 0x08),
               (0x01F8, 0x03F0, 0x08)
              ]
    _memsize = 0x03F0
    # never read more than 8 bytes at once
    _block_size = 0x08
    # The radio answers a read block with exactly the bytes asked for
    # and acknowledges the ACK sent after it
    _reply_size = _block_size
    _read_ack = True
    # No pause between the bytes of a written block
    _write_delay = 0
    # frequency range is 400-470 MHz
    _range = [400000000, 470000000]
    # maximum 16 channels
    _upper = 16
    _mem_params = {
        'memnum': _upper,  # number of channels
    }

    _frs16 = _pmr = False

    # Whether sync_in() has to put the radio in programming mode itself;
    # it does not where a detect_from_serial() run has just done that
    _ident_before_download = True

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_settings = True
        rf.has_bank = False
        rf.has_tuning_step = False
        rf.has_name = False
        rf.has_offset = True
        rf.has_mode = True
        rf.has_dtcs = True
        rf.has_rx_dtcs = True
        rf.has_dtcs_polarity = True
        rf.has_ctone = True
        rf.has_cross = True
        rf.can_odd_split = False
        # FIXME: Is this right? The get_memory() has no checking for
        # deleted memories, but set_memory() used to reference a missing
        # variable likely copied from another driver
        rf.can_delete = False
        rf.valid_modes = MODE_LIST
        rf.valid_duplexes = ["", "-", "+", "off"]
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_cross_modes = [
            "Tone->DTCS",
            "DTCS->Tone",
            "->Tone",
            "Tone->Tone",
            "->DTCS",
            "DTCS->",
            "DTCS->DTCS"]
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_skips = ["", "S"]
        rf.valid_bands = [self._range]
        rf.memory_bounds = (1, self._upper)
        rf.valid_tuning_steps = [2.5, 5.0, 6.25, 10.0, 12.5, 25.0]
        return rf

    def process_mmap(self):
        """Process the mem map into the mem object"""
        self._memobj = bitwise.parse(self._mem_format % self._mem_params,
                                     self._mmap)
        # to set the vars on the class to the correct ones

    def sync_in(self):
        """Download from radio"""
        try:
            data = do_download(self, ident=self._ident_before_download)
        except errors.RadioError:
            # Pass through any real errors we raise
            raise
        except:
            # If anything unexpected happens, make sure we raise
            # a RadioError and log the problem
            LOG.exception('Unexpected error during download')
            raise errors.RadioError('Unexpected error communicating '
                                    'with the radio')
        self._mmap = data
        self.process_mmap()

    def sync_out(self):
        """Upload to radio"""
        try:
            do_upload(self)
        except errors.RadioError:
            raise
        except Exception:
            # If anything unexpected happens, make sure we raise
            # a RadioError and log the problem
            LOG.exception('Unexpected error during upload')
            raise errors.RadioError('Unexpected error communicating '
                                    'with the radio')

    def get_raw_memory(self, number):
        return repr(self._memobj.memory[number - 1])

    def _get_freqs(self, _mem):
        """The RX and TX frequencies of a channel in Hz, or None if
        the channel is empty"""
        freq = int(_mem.rx_freq) * 10

        # We'll consider any blank (i.e. 0 MHz frequency) to be empty
        if freq == 0:
            return None

        if _mem.rx_freq.get_raw() == b"\xFF\xFF\xFF\xFF":
            return None

        return freq, int(_mem.tx_freq) * 10

    def decode_tone(self, val):
        """Parse the tone data to decode from mem, it returns:
        Mode (''|DTCS|Tone), Value (None|###), Polarity (None,N,R)"""
        if val.get_raw() == b"\xFF\xFF":
            return '', None, None

        val = int(val)

        if val >= 12000:
            a = val - 12000
            return 'DTCS', a, 'R'

        elif val >= 8000:
            a = val - 8000
            return 'DTCS', a, 'N'

        else:
            a = val / 10.0
            return 'Tone', a, None

    def encode_tone(self, memval, mode, value, pol):
        """Parse the tone data to encode from UI to mem"""
        if mode == '':
            memval[0].set_raw(0xFF)
            memval[1].set_raw(0xFF)
        elif mode == 'Tone':
            memval.set_value(int(value * 10))
        elif mode == 'DTCS':
            flag = 0x80 if pol == 'N' else 0xC0
            memval.set_value(value)
            memval[1].set_bits(flag)
        else:
            raise Exception("Internal error: invalid mode `%s'" % mode)

    def _get_tones(self, _mem, mem):
        """Decode the tones of a channel into @mem"""
        txtone = self.decode_tone(_mem.tx_tone)
        rxtone = self.decode_tone(_mem.rx_tone)
        chirp_common.split_tone_decode(mem, txtone, rxtone)

    def _set_tones(self, mem, _mem):
        """Store the tones of @mem in the channel"""
        ((txmode, txtone, txpol), (rxmode, rxtone, rxpol)) = \
            chirp_common.split_tone_encode(mem)
        self.encode_tone(_mem.tx_tone, txmode, txtone, txpol)
        self.encode_tone(_mem.rx_tone, rxmode, rxtone, rxpol)

    def get_memory(self, number):
        bitpos = (1 << ((number - 1) % 8))
        bytepos = ((number - 1) / 8)
        LOG.debug("bitpos %s" % bitpos)
        LOG.debug("bytepos %s" % bytepos)

        _mem = self._memobj.memory[number - 1]

        mem = chirp_common.Memory()

        mem.number = number

        freqs = self._get_freqs(_mem)
        if freqs is None:
            mem.empty = True
            return mem
        mem.freq, txfreq = freqs

        if txfreq == mem.freq:
            mem.duplex = ""
        elif txfreq == 0:
            mem.duplex = "off"
            mem.offset = 0
        # 166666665*10 is the equivalent for FF FF FF FF
        # stored in the TX field
        elif txfreq == 1666666650:
            mem.duplex = "off"
            mem.offset = 0
        elif txfreq < mem.freq:
            mem.duplex = "-"
            mem.offset = mem.freq - txfreq
        elif txfreq > mem.freq:
            mem.duplex = "+"
            mem.offset = txfreq - mem.freq

        # get bandwidth FM or NFM
        mem.mode = MODE_LIST[_mem.mode]

        # tone data
        self._get_tones(_mem, mem)

        if not _mem.scanadd:
            mem.skip = "S"

        mem.power = POWER_LEVELS[_mem.power]

        # add extra channel settings to the OTHER tab of the properties
        # extra settings are unfortunately inverted
        mem.extra = RadioSettingGroup("extra", "Extra")

        bclo = RadioSetting("bclo", "Busy Lockout",
                            RadioSettingValueBoolean(not bool(_mem.bclo)))
        bclo.set_doc("Busy Lockout")
        mem.extra.append(bclo)

        scramb = RadioSetting("scramb", "Scramble",
                              RadioSettingValueBoolean(not bool(_mem.scramb)))
        scramb.set_doc("Scramble Audio Signal")
        mem.extra.append(scramb)

        compand = RadioSetting("compand", "Compander",
                               RadioSettingValueBoolean(
                                   not bool(_mem.compand)))
        compand.set_doc("Compress Audio for TX")
        mem.extra.append(compand)

        immutable = []

        if self._frs16:
            if mem.freq in FRS16_FREQS:
                if mem.number >= 1 and mem.number <= 16:
                    FRS_FREQ = FRS16_FREQS[mem.number - 1]
                    mem.freq = FRS_FREQ
                mem.duplex == ''
                mem.offset = 0
                mem.mode = "NFM"
                immutable = ["empty", "freq", "duplex", "offset", "mode"]
        elif self._pmr:
            if mem.freq in PMR_FREQS:
                if mem.number >= 1 and mem.number <= 16:
                    PMR_FREQ = PMR_FREQS[mem.number - 1]
                    mem.freq = PMR_FREQ
                mem.duplex = ''
                mem.offset = 0
                mem.mode = "NFM"
                mem.power = POWER_LEVELS[0]
                immutable = ["empty", "freq", "duplex", "offset", "mode",
                             "power"]

        mem.immutable = immutable

        return mem

    def _set_freqs(self, _mem, mem):
        """Write the frequencies of @mem, or erase the channel if it is
        empty"""
        _rsvd = _mem.reserved.get_raw()

        if mem.empty:
            _mem.set_raw(b"\xFF" * 13 + _rsvd)
            return

        _mem.rx_freq = mem.freq / 10

        if mem.duplex == "off":
            for i in range(0, 4):
                _mem.tx_freq[i].set_raw(0xFF)
        elif mem.duplex == "+":
            _mem.tx_freq = (mem.freq + mem.offset) / 10
        elif mem.duplex == "-":
            _mem.tx_freq = (mem.freq - mem.offset) / 10
        else:
            _mem.tx_freq = mem.freq / 10

    def set_memory(self, mem):
        bitpos = (1 << ((mem.number - 1) % 8))
        bytepos = ((mem.number - 1) / 8)
        LOG.debug("bitpos %s" % bitpos)
        LOG.debug("bytepos %s" % bytepos)

        # Get a low-level memory object mapped to the image
        _mem = self._memobj.memory[mem.number - 1]

        self._set_freqs(_mem, mem)
        if mem.empty:
            return

        # power, default power is low
        if mem.power:
            _mem.power = POWER_LEVELS.index(mem.power)
        else:
            _mem.power = 0     # low

        # tone data
        self._set_tones(mem, _mem)

        _mem.scanadd = mem.skip != "S"
        _mem.mode = MODE_LIST.index(mem.mode)

        # extra settings are unfortunately inverted
        for setting in mem.extra:
            LOG.debug("@set_mem: %s %s", setting.get_name(), setting.value)
            setattr(_mem, setting.get_name(), not setting.value)

    def get_settings(self):
        _settings = self._memobj.settings
        basic = RadioSettingGroup("basic", "Basic Settings")
        top = RadioSettings(basic)

        rs = RadioSetting("settings.squelch", "Squelch Level",
                          RadioSettingValueInteger(0, 9, _settings.squelch))
        basic.append(rs)

        rs = RadioSetting("settings.timeout", "Timeout Timer",
                          RadioSettingValueList(
                              TIMEOUT_LIST, current_index=_settings.timeout))

        basic.append(rs)

        rs = RadioSetting("settings.scanmode", "Scan Mode",
                          RadioSettingValueList(
                              SCANMODE_LIST,
                              current_index=_settings.scanmode))
        basic.append(rs)

        rs = RadioSetting("settings.voice", "Voice Prompts",
                          RadioSettingValueList(
                              VOICE_LIST, current_index=_settings.voice))
        basic.append(rs)

        rs = RadioSetting("settings.voxgain", "VOX Level",
                          RadioSettingValueList(
                              VOX_LIST, current_index=_settings.voxgain))
        basic.append(rs)

        rs = RadioSetting("settings.voxdelay", "VOX Delay Time",
                          RadioSettingValueList(
                              VOXDELAY_LIST,
                              current_index=_settings.voxdelay))
        basic.append(rs)

        rs = RadioSetting("settings.save", "Battery Save",
                          RadioSettingValueBoolean(_settings.save))
        basic.append(rs)

        rs = RadioSetting("settings.beep", "Beep Tone",
                          RadioSettingValueBoolean(_settings.beep))
        basic.append(rs)

        def _filter(name):
            filtered = ""
            for char in str(name):
                if char in VALID_CHARS:
                    filtered += char
                else:
                    filtered += " "
            return filtered

        return top

    def set_settings(self, settings):
        for element in settings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue
            else:
                try:
                    if "." in element.get_name():
                        bits = element.get_name().split(".")
                        obj = self._memobj
                        for bit in bits[:-1]:
                            obj = getattr(obj, bit)
                        setting = bits[-1]
                    else:
                        obj = self._memobj.settings
                        setting = element.get_name()

                    LOG.debug("Setting %s = %s" % (setting, element.value))
                    setattr(obj, setting, element.value)
                except Exception:
                    LOG.debug(element.get_name())
                    raise


@directory.register
class RetevisRT24(RadioddityR2):
    """Retevis RT24"""
    VENDOR = "Retevis"
    MODEL = "RT24"

    _pmr = False  # sold as PMR radio but supports full band TX/RX

    # detect_from_serial() leaves the radio in programming mode for the
    # download that follows
    _ident_before_download = False

    @classmethod
    def detect_from_serial(cls, pipe):
        """Work out which revision of the RT24 is on the port.

        Each revision only answers its own programming string, so try
        them in turn until the radio acknowledges one. The radio is left
        in programming mode for the download that follows.
        """
        for rclass in cls.detected_models():
            radio = rclass(pipe)
            try:
                _r2_enter_programming_mode(radio)
            except errors.RadioNoResponse:
                # Not the programming string of this revision
                continue
            except Exception:
                _r2_exit_programming_mode(radio)
                raise
            LOG.debug("Detected %s", rclass.__name__)
            return rclass
        raise errors.RadioNoResponse()


# The newer revision is sold as "RT24" as well, so it is a variant of the
# RT24 rather than a model of its own: the MODEL stays, and the VARIANT says
# which one. V2 is CHIRP's name for it; T999RAM is only the programming
# string it answers.
@directory.register
@directory.detected_by(RetevisRT24)
class RetevisRT24V2(RetevisRT24):
    """Retevis RT24 (V2)"""
    VENDOR = "Retevis"
    MODEL = "RT24"
    VARIANT = "V2"

    _magic = b"T999RAM"
    _mem_format = MEM_FORMAT_V2

    # The standard tone encoding, as the Retevis software writes it: a
    # CTCSS tone as BCD, a DCS code as its octal digits in binary, with
    # 0x8000 marking DCS and 0x4000 a reversed code (DCS 026 normal is
    # 16 80 where the original layout has 26 80, and 114.8 Hz is 48 11
    # as there)
    _tone_model = kenwood_tone.KenwoodToneModel(
        dcs_base=0x8000, pol_mask=0x4000, tone_init=0xFFFF,
        tone_flag=0x0000, dcs_enc_base=8, tone_enc_base=16)

    # A read of 8 bytes is answered with 13, and the radio does not
    # acknowledge the ACK sent after the block
    _reply_size = 0x0D
    _read_ack = False

    # A record of 13 bytes is one write, with a pause between the bytes
    # as there is between the bytes of a read command: the 16 channels
    # and the settings are one record each. The password at 0x00DD and
    # everything the Retevis software never writes are left alone, and
    # the firmware copies every write to the other three pages.
    _ranges = [(0x0000, 0x00DD, 0x0D)]
    _write_delay = 0.005

    def _get_freqs(self, _mem):
        rxfreq = int(_mem.rx_freq)

        # 0xFFFFFFFF (or 0) is an erased channel
        if rxfreq in (0, ERASED_FREQ):
            return None

        txfreq = int(_mem.tx_freq)
        if txfreq in (0, ERASED_FREQ):
            # An erased TX frequency means transmit is disabled
            txfreq = 0

        return rxfreq * 10, txfreq * 10

    def _set_freqs(self, _mem, mem):
        if mem.empty:
            _mem.set_raw(b"\xFF" * 13)
            return

        _mem.rx_freq = mem.freq // 10

        if mem.duplex == "off":
            _mem.tx_freq = ERASED_FREQ
        elif mem.duplex == "+":
            _mem.tx_freq = (mem.freq + mem.offset) // 10
        elif mem.duplex == "-":
            _mem.tx_freq = (mem.freq - mem.offset) // 10
        else:
            _mem.tx_freq = mem.freq // 10

    def _get_tones(self, _mem, mem):
        self._tone_model.get_tone(_mem, mem)

    def _set_tones(self, mem, _mem):
        self._tone_model.set_tone(mem, _mem)

    def get_settings(self):
        s = self._memobj.settings
        basic = RadioSettingGroup("basic", "Basic Settings")
        vox = RadioSettingGroup("vox", "VOX")
        keys = RadioSettingGroup("keys", "Side Keys")
        top = RadioSettings(basic, vox, keys)

        def add(group, name, label, value, doc):
            rs = MemSetting("settings.%s" % name, label, value)
            rs.set_doc(doc)
            group.append(rs)

        add(basic, "squelch", "Squelch Level",
            RadioSettingValueInteger(0, 9, int(s.squelch)),
            "0 is open, 9 is the tightest")
        add(basic, "timeout", "Timeout Timer",
            RadioSettingValueList(TIMEOUT_LIST,
                                  current_index=int(s.timeout)),
            "Transmitting stops after this long")
        add(basic, "scanmode", "Scan Mode",
            RadioSettingValueList(SCANMODE_LIST,
                                  current_index=int(s.scanmode)),
            "Carrier: stop scanning while the channel is busy. "
            "Timer: stop for a fixed time either way")
        add(basic, "voice", "Voice Prompts",
            RadioSettingValueList(VOICE_LIST_V2,
                                  current_index=int(s.voice)),
            "Spoken announcements")
        add(basic, "save", "Battery Save",
            RadioSettingValueBoolean(bool(s.save)),
            "Use less power while nothing is received")
        add(basic, "beep", "Beep Tone",
            RadioSettingValueBoolean(bool(s.beep)),
            "Beeps from the keypad")
        add(basic, "lowbattery", "Low Battery Alarm",
            RadioSettingValueBoolean(bool(s.lowbattery)),
            "Warn when the battery runs low")
        add(basic, "rogerbeep", "Roger Beep",
            RadioSettingValueBoolean(bool(s.rogerbeep)),
            "A tone sent at the end of each transmission")
        add(basic, "codec", "Codec Switch",
            RadioSettingValueBoolean(bool(s.codec)),
            "This is how the Retevis software names it; what it "
            "switches is not known")

        add(vox, "voxswitch", "VOX",
            RadioSettingValueBoolean(bool(s.voxswitch)),
            "Transmit without pressing PTT when the radio hears you")
        add(vox, "voxgain", "VOX Level",
            RadioSettingValueList(VOX_LIST_V2,
                                  current_index=int(s.voxgain)),
            "How loud it has to hear you; 1 is the most sensitive")
        add(vox, "voxdelay", "VOX Delay Time",
            RadioSettingValueList(VOXDELAY_LIST,
                                  current_index=int(s.voxdelay)),
            "How long it keeps transmitting after you stop talking")

        for name, label in (("sidekey1short", "Side Key 1, Short Press"),
                            ("sidekey1long", "Side Key 1, Long Press"),
                            ("sidekey2short", "Side Key 2, Short Press"),
                            ("sidekey2long", "Side Key 2, Long Press")):
            add(keys, name, label,
                RadioSettingValueList(SIDEKEY_LIST,
                                      current_index=int(getattr(s, name))),
                "The factory settings suggest that side key 1 is the "
                "side button (battery announcement when pressed, VOX "
                "when held) and side key 2 the SOS button")
        return top

    def set_settings(self, settings):
        others = settings.apply_to(self._memobj)
        if others:
            LOG.error('Did not apply %s' % others)


@directory.register
class RetevisRT24V(RadioddityR2):
    """Retevis RT24V"""
    VENDOR = "Retevis"
    MODEL = "RT24V"

    # sold as FreeNet radio but supports full band TX/RX

    # frequency range is 136-174 MHz
    _range = [136000000, 174000000]
    # maximum 6 channels
    _upper = 6
    _mem_params = {
        'memnum': _upper,  # number of channels
    }


@directory.register
class RetevisH777S(RadioddityR2):
    """Retevis H777S"""
    VENDOR = "Retevis"
    MODEL = "H777S"

    _frs16 = False  # sold as FRS radio but supports full band TX/RX
