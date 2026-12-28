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

"""Alinco DR-605E dual band mobile.

Protocol and memory layout were derived from the original Alinco DOS
software "EEPROM Cable CLONE HOST Software For DR-605, Version 1.2".

Serial: 9600 8N1. The interface echoes every byte sent by the PC.

Frame:  02 LEN CMD DATA[LEN-1] CKSUM 03
        CKSUM = ~(LEN + CMD + sum(DATA)) & 0xFF

Read:   PC 0x50, radio 0x40 [00 10], PC ACK,
        16 x (radio 128 byte block, PC ACK), radio 0x60, PC ACK
Write:  PC 0x30, radio 0x40 [00 10], PC ACK,
        16 x (PC 0x80|n + 128 bytes, radio ACK), PC 0x60, radio ACK

EEPROM (2048 bytes):
  0x000  0xA5 marker
  0x003  band plan (2 bytes, belongs to the radio hardware, so only
         upload images which were downloaded from the same radio)
  0x010  band A used channels, bitmap, MSB first
  0x017  band A skip channels
  0x020  band B used channels
  0x027  band B skip channels
  0x100  band A, 50 channels + call channel, 16 bytes each
  0x430  band B, 50 channels + call channel, 16 bytes each

Channel:
  0-2    RX frequency. Byte 0: bits 7-6 band code, bits 5-4 2.5 kHz
         steps, bits 3-0 100 MHz digit. Bytes 1-2: BCD 10 MHz..10 kHz
  3-4    offset, BCD 10 MHz..10 kHz
  5      bits 5-4 offset 2.5 kHz steps, bits 2-0 tuning step
  6      bits 7-6 shift (none, -, +, crossband), bits 5-0 TX tone
  7      bits 7-6 tone mode (off, enc, enc/dec), bits 5-0 RX tone
  8-10   crossband TX frequency (same format as 0-2)
  13     crossband tuning step
  14     crossband TX tone
  15     crossband tone mode (0x00 off, 0x40 enc)

Tones are stored as 49 - index into the 50 CTCSS tones.
"""

import logging
import time

from chirp import chirp_common, directory, errors, memmap

LOG = logging.getLogger(__name__)

MEMSIZE = 0x800
BLOCKSIZE = 0x80
BLOCKS = MEMSIZE // BLOCKSIZE

STX = 0x02
ETX = 0x03
ACK = 0x06
NAK = 0x15
CMD_WRITE = 0x30
CMD_HELLO = 0x40
CMD_READ = 0x50
CMD_END = 0x60
CMD_DATA = 0x80

TONES = chirp_common.TONES[:50]
STEPS = [5.0, 10.0, 12.5, 15.0, 20.0, 25.0, 30.0, 50.0]
CHANNELS = 50
CALL_INDEX = 50

SHIFT_NONE, SHIFT_MINUS, SHIFT_PLUS, SHIFT_XBAND = 0x00, 0x40, 0x80, 0xC0
SHIFTS = {"": SHIFT_NONE, "-": SHIFT_MINUS, "+": SHIFT_PLUS,
          "split": SHIFT_XBAND}
TMODE_OFF, TMODE_ENC, TMODE_ENCDEC = 0x00, 0x40, 0x80
XTMODE_ENC = 0x40

VHF_RANGE = (130000000, 174000000)
UHF_RANGE = (400000000, 512000000)
# Only usable with European / Australian hardware
RANGE_800 = (800000000, 1000000000)


def _make_frame(cmd, data=b""):
    body = bytes([len(data) + 1, cmd]) + bytes(data)
    return bytes([STX]) + body + bytes([~sum(body) & 0xFF, ETX])


def _send(radio, data):
    """Send bytes one at a time, consuming the echo of each one"""
    for byte in data:
        out = bytes([byte])
        radio.pipe.write(out)
        echo = radio.pipe.read(1)
        if not echo:
            raise errors.RadioError("No echo from the cable. Check the "
                                    "interface and the selected port.")
        if echo != out:
            raise errors.RadioError("Wrong echo from the cable")


def _read_exact(radio, length):
    data = radio.pipe.read(length)
    if len(data) != length:
        raise errors.RadioError("Timeout while reading from the radio")
    return data


def _recv_frame(radio):
    """Return (cmd, data) of the next frame"""
    if _read_exact(radio, 1)[0] != STX:
        raise errors.RadioError("Radio did not send a valid frame")
    length = _read_exact(radio, 1)[0]
    if not 1 <= length <= BLOCKSIZE + 1:
        raise errors.RadioError("Radio sent an invalid frame length")
    rest = _read_exact(radio, length + 2)
    body = bytes([length]) + rest[:length]
    if rest[length] != (~sum(body) & 0xFF) or rest[length + 1] != ETX:
        raise errors.RadioError("Checksum error in data from the radio")
    return rest[0], rest[1:length]


def _expect_ack(radio):
    if _read_exact(radio, 1)[0] != ACK:
        raise errors.RadioError("Radio did not acknowledge")


def _start_session(radio, command):
    radio.pipe.timeout = 2
    radio.pipe.reset_input_buffer()
    _send(radio, _make_frame(command))
    cmd, data = _recv_frame(radio)
    if cmd != CMD_HELLO or data != bytes([0x00, BLOCKS]):
        raise errors.RadioError("Unexpected answer from the radio. "
                                "Is this a DR-605?")
    time.sleep(0.03)
    _send(radio, bytes([ACK]))


def _status(radio, msg, block):
    status = chirp_common.Status()
    status.msg = msg
    status.cur = block * BLOCKSIZE
    status.max = MEMSIZE
    radio.status_fn(status)


def _download(radio):
    _start_session(radio, CMD_READ)
    image = b""
    for block in range(BLOCKS):
        try:
            _cmd, data = _recv_frame(radio)
            if len(data) != BLOCKSIZE:
                raise errors.RadioError("Short data block from the radio")
        except errors.RadioError:
            _send(radio, bytes([NAK]))
            raise
        image += data
        time.sleep(0.03)
        _send(radio, bytes([ACK]))
        _status(radio, "Reading from radio", block + 1)

    cmd, _data = _recv_frame(radio)
    if cmd != CMD_END:
        _send(radio, bytes([NAK]))
        raise errors.RadioError("Missing end of data from the radio")
    time.sleep(0.03)
    _send(radio, bytes([ACK]))
    return image


def _prepare_upload(image):
    """Apply the same changes the original software does before writing"""
    data = bytearray(image)
    data[0x005] &= 0xA9
    data[0x00F] = 0x00
    return bytes(data)


def _upload(radio):
    image = radio.get_mmap().get_packed()
    if len(image) != MEMSIZE or image[0] != 0xA5:
        raise errors.RadioError("This is not a DR-605 memory image")

    # Like the original software, send the write command right away. The
    # radio does not answer it if a read session was run just before.
    image = _prepare_upload(image)

    _start_session(radio, CMD_WRITE)
    time.sleep(0.03)
    for block in range(BLOCKS):
        start = block * BLOCKSIZE
        _send(radio, _make_frame(CMD_DATA | block,
                                 image[start:start + BLOCKSIZE]))
        _expect_ack(radio)
        _status(radio, "Writing to radio", block + 1)
    _send(radio, _make_frame(CMD_END))
    _expect_ack(radio)


def _bcd_decode(data):
    value = 0
    for byte in data:
        high, low = byte >> 4, byte & 0x0F
        if high > 9 or low > 9:
            raise ValueError("Invalid BCD value")
        value = value * 100 + high * 10 + low
    return value


def _bcd_encode(value, length):
    digits = "%0*d" % (length * 2, value)
    return bytes.fromhex(digits)


def _decode_freq(data):
    hundreds = data[0] & 0x0F
    fine = (data[0] >> 4) & 0x03
    return (hundreds * 100000000 + _bcd_decode(data[1:3]) * 10000 +
            fine * 2500)


def _encode_freq(freq):
    if freq % 2500:
        raise errors.InvalidValueError(
            "Frequency must be a multiple of 2.5 kHz")
    hundreds = freq // 100000000
    if hundreds < 2:
        code = 0x00
    elif hundreds < 4:
        code = 0x40
    elif hundreds < 5:
        code = 0x80
    else:
        code = 0xC0
    fine = (freq % 10000) // 2500
    first = code | (fine << 4) | hundreds
    return bytes([first]) + _bcd_encode((freq % 100000000) // 10000, 2)


def _step_index(freq, preferred):
    """Return the index of a tuning step that matches the frequency"""
    for step in [preferred, 12.5, 25.0, 5.0, 10.0, 15.0, 20.0, 30.0, 50.0]:
        if step in STEPS and freq % int(step * 1000) == 0:
            return STEPS.index(step)
    return STEPS.index(5.0)


def _decode_tone(byte):
    index = 49 - (byte & 0x3F)
    return TONES[index] if 0 <= index < len(TONES) else 88.5


def _encode_tone(tone):
    try:
        return 49 - TONES.index(tone)
    except ValueError:
        raise errors.UnsupportedToneError("Unsupported tone %.1f" % tone)


class DR605Base(chirp_common.CloneModeRadio):
    """Alinco DR-605E"""
    VENDOR = "Alinco"
    MODEL = "DR-605E"
    BAUD_RATE = 9600
    NEEDS_COMPAT_SERIAL = False

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.experimental = (
            "This driver was reverse engineered from the original DOS "
            "software and has had little or no testing on real hardware. "
            "Download from the radio first and keep an unmodified copy "
            "of that image. Only upload images which were "
            "downloaded from this radio.")
        return rp

    def sync_in(self):
        try:
            data = _download(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Download failed")
            raise errors.RadioError("Failed to read from radio: %s" % e)
        self._mmap = memmap.MemoryMapBytes(data)
        self.process_mmap()

    def sync_out(self):
        try:
            _upload(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception("Upload failed")
            raise errors.RadioError("Failed to write to radio: %s" % e)

    def process_mmap(self):
        pass


@directory.register
class AlincoDR605(DR605Base):
    """Alinco DR-605E, both bands"""

    @classmethod
    def match_model(cls, filedata, filename):
        return (len(filedata) == MEMSIZE and filedata[0] == 0xA5 and
                filename.lower().endswith(".img"))

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_sub_devices = True
        rf.memory_bounds = (1, CHANNELS)
        return rf

    def get_sub_devices(self):
        return [AlincoDR605VHF(self._mmap), AlincoDR605UHF(self._mmap)]


class DR605Band(AlincoDR605):
    """One band of the DR-605E"""
    _base = 0
    _used = 0
    _skip = 0
    _ranges = []
    _tx_range = (0, 0)
    _default_offset = 0

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.memory_bounds = (1, CHANNELS)
        rf.valid_special_chans = ["Call"]
        rf.valid_bands = self._ranges
        rf.valid_modes = ["FM"]
        rf.valid_tmodes = ["", "Tone", "TSQL", "Cross"]
        rf.valid_cross_modes = ["Tone->Tone"]
        rf.valid_tones = TONES
        rf.valid_duplexes = ["", "-", "+", "split"]
        rf.valid_tuning_steps = STEPS
        rf.valid_skips = ["", "S"]
        rf.valid_power_levels = []
        rf.can_odd_split = True
        rf.has_tuning_step = True
        rf.has_ctone = True
        rf.has_cross = True
        rf.has_rx_dtcs = False
        rf.has_dtcs = False
        rf.has_dtcs_polarity = False
        rf.has_name = False
        rf.has_bank = False
        rf.has_settings = False
        return rf

    def validate_memory(self, mem):
        msgs = super().validate_memory(mem)
        low, high = self._tx_range
        if mem.duplex == "split" and not mem.empty \
                and not low <= mem.offset <= high:
            msgs.append(chirp_common.ValidationError(
                "Split TX frequency must be on the other band "
                "(%i-%i MHz)" % (low // 1000000, high // 1000000)))
        return msgs

    def _index(self, number):
        if number == "Call" or number == CHANNELS + 1:
            return CALL_INDEX
        if not 1 <= int(number) <= CHANNELS:
            raise errors.InvalidMemoryLocation("No such memory: %s" % number)
        return int(number) - 1

    def _get_bit(self, base, index):
        byte = self._mmap.get_packed()[base + index // 8]
        return bool(byte & (0x80 >> (index % 8)))

    def _set_bit(self, base, index, value):
        offset = base + index // 8
        byte = self._mmap.get_packed()[offset]
        mask = 0x80 >> (index % 8)
        self._mmap.set(offset, byte | mask if value else byte & ~mask & 0xFF)

    def _raw(self, index):
        start = self._base + index * 16
        return self._mmap.get_packed()[start:start + 16]

    def get_raw_memory(self, number):
        return self._raw(self._index(number)).hex(" ")

    def get_memory(self, number):
        index = self._index(number)
        raw = self._raw(index)

        mem = chirp_common.Memory()
        if index == CALL_INDEX:
            mem.number = CHANNELS + 1
            mem.extd_number = "Call"
            mem.immutable = ["skip"]
        else:
            mem.number = index + 1
            if not self._get_bit(self._used, index):
                mem.empty = True
                return mem

        try:
            mem.freq = _decode_freq(raw[0:3])
            offset = (_bcd_decode(raw[3:5]) * 10000 +
                      ((raw[5] >> 4) & 0x03) * 2500)
            shift = raw[6] & 0xC0
            if shift == SHIFT_XBAND:
                mem.duplex = "split"
                mem.offset = _decode_freq(raw[8:11])
            elif shift == SHIFT_NONE:
                mem.duplex = ""
                mem.offset = 0
            else:
                mem.duplex = "-" if shift == SHIFT_MINUS else "+"
                mem.offset = offset
        except ValueError:
            LOG.warning("Invalid data in memory %s", number)
            mem.empty = True
            return mem

        mem.tuning_step = STEPS[raw[5] & 0x07]
        mem.mode = "FM"
        if index != CALL_INDEX:
            mem.skip = "S" if self._get_bit(self._skip, index) else ""

        decode = (raw[7] & 0xC0) == TMODE_ENCDEC
        if shift == SHIFT_XBAND:
            encode = (raw[15] & 0xC0) == XTMODE_ENC
            tx_tone = _decode_tone(raw[14])
        else:
            encode = (raw[7] & 0xC0) != TMODE_OFF
            tx_tone = _decode_tone(raw[6])
        rx_tone = _decode_tone(raw[7])

        if decode and (not encode or tx_tone == rx_tone):
            # "Decode only" can only occur for crossband memories and is
            # shown as TSQL
            mem.tmode = "TSQL"
            mem.ctone = rx_tone
        elif decode:
            mem.tmode = "Cross"
            mem.cross_mode = "Tone->Tone"
            mem.rtone = tx_tone
            mem.ctone = rx_tone
        elif encode:
            mem.tmode = "Tone"
            mem.rtone = tx_tone
        return mem

    def set_memory(self, mem):
        index = self._index(
            mem.extd_number if mem.extd_number else mem.number)
        start = self._base + index * 16

        if mem.empty:
            if index == CALL_INDEX:
                raise errors.InvalidValueError(
                    "The call channel cannot be erased")
            self._mmap.set(start, bytes(16))
            self._set_bit(self._used, index, False)
            self._set_bit(self._skip, index, False)
            return

        if index != CALL_INDEX and not self._get_bit(self._used, index):
            raw = bytearray(16)
        else:
            raw = bytearray(self._raw(index))

        raw[0:3] = _encode_freq(mem.freq)

        if mem.duplex in ("-", "+"):
            offset = mem.offset
        else:
            # Keep a stored offset, or use the usual one for this band
            try:
                offset = (_bcd_decode(raw[3:5]) * 10000 +
                          ((raw[5] >> 4) & 0x03) * 2500)
            except ValueError:
                offset = 0
            offset = offset or self._default_offset
        if offset % 2500 or offset >= 100000000:
            raise errors.InvalidValueError("Invalid offset")
        raw[3:5] = _bcd_encode(offset // 10000, 2)

        # The step is stored independently of the frequency, keep it as set
        if mem.tuning_step in STEPS:
            step = STEPS.index(mem.tuning_step)
        else:
            step = _step_index(mem.freq, mem.tuning_step)
        raw[5] = (raw[5] & 0xC8) | (((offset % 10000) // 2500) << 4) | step

        tx_tone = rx_tone = mem.rtone
        encode = mem.tmode != ""
        decode = mem.tmode in ("TSQL", "Cross")
        if mem.tmode == "TSQL":
            tx_tone = rx_tone = mem.ctone
        elif mem.tmode == "Cross":
            rx_tone = mem.ctone

        if decode:
            tmode = TMODE_ENCDEC
        elif encode:
            tmode = TMODE_ENC
        else:
            tmode = TMODE_OFF

        if mem.duplex == "split":
            raw[8:11] = _encode_freq(mem.offset)
            raw[13] = _step_index(mem.offset, mem.tuning_step)
            raw[14] = _encode_tone(tx_tone)
            raw[15] = XTMODE_ENC if encode else 0x00
            if not decode:
                tmode = TMODE_OFF
        else:
            raw[8:16] = bytes(8)

        # Only change tone values which are in use, keep the others
        used = bool(raw[6] or raw[7])
        tx_bits, rx_bits = raw[6] & 0x3F, raw[7] & 0x3F
        if encode or not used:
            tx_bits = _encode_tone(tx_tone)
        if decode or not used:
            rx_bits = _encode_tone(rx_tone)
        raw[6] = SHIFTS[mem.duplex] | tx_bits
        raw[7] = tmode | rx_bits

        self._mmap.set(start, bytes(raw))
        if index != CALL_INDEX:
            self._set_bit(self._used, index, True)
            self._set_bit(self._skip, index, mem.skip == "S")


class AlincoDR605VHF(DR605Band):
    """Band A"""
    VARIANT = "VHF"
    _base = 0x100
    _used = 0x010
    _skip = 0x017
    _ranges = [VHF_RANGE]
    _tx_range = UHF_RANGE
    _default_offset = 600000


class AlincoDR605UHF(DR605Band):
    """Band B"""
    VARIANT = "UHF"
    _base = 0x430
    _used = 0x020
    _skip = 0x027
    _ranges = [UHF_RANGE, RANGE_800]
    _tx_range = VHF_RANGE
    _default_offset = 7600000
