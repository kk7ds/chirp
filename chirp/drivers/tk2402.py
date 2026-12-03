# Copyright 2026 felipeesparzat
#
# CHIRP driver for the Kenwood TK-2402 (KPG-158D software, TK-x402 series).
# Protocol obtained by interoperability reverse engineering (serial traffic
# of KPG-158D under Wine) and checked against .dat files and a real radio.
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

import logging
import struct

from chirp import bitwise, chirp_common, directory, errors, kenwood_tone
from chirp import memmap, settings, util

LOG = logging.getLogger(__name__)

MEM_FORMAT = """
#seekto 0x12c0;
struct {
  u8 number;           // Channel number, 1-16
  u8 unknown1;
  lbcd rx_freq[4];     // 10 Hz units
  lbcd tx_freq[4];     // 10 Hz units, all 0xFF means TX is disabled
  u8 unknown2[2];
  ul16 rxtone;
  ul16 txtone;
  u8 optsig:3,         // Optional signaling
     unknown3:5;
  u8 unknown4:2,
     highpower:1,
     skip:1,           // Excluded from scan
     unknown5:3,
     wide:1;
  u8 unknown6[14];
} memory[16];
"""

ACK = b'\x06'
# The byte sent after the identification selects the XOR key for the rest of
# the session (key = seed ^ 0xA2). This seed results in a key of 0x00, so that
# the serial traffic is readable.
SEED = 0xA2

POWER_LEVELS = [chirp_common.PowerLevel('High', watts=5),
                chirp_common.PowerLevel('Low', watts=1)]
MODES = ['FM', 'NFM']
OPTSIG_OPTIONS = ['None', 'DTMF', '2-Tone 1', '2-Tone 2', '2-Tone 3',
                  'FleetSync']

TONE_MODEL = kenwood_tone.KenwoodToneModel(0x2800, 0x8000, tone_init=0xFFFF,
                                           tone_flag=0x0000)

# The blocks that KPG-158D writes, as (address, length). The rest of the
# memory (calibration, etc.) is never written.
WRITE_BLOCKS = (
    [(0x0070, 16)] +
    [(addr, 64) for addr in range(0x0100, 0x0200, 0x40)] +
    [(0x0200, 48), (0x03A0, 64), (0x03E0, 32), (0x0450, 64)] +
    [(addr, 64) for addr in range(0x04A0, 0x1FE0, 0x40)] +
    [(0x1FE0, 32)])

# KPG-158D first reads two 32 byte blocks and then everything in 128 byte ones
READ_BLOCKS = ([(0x03C0, 32), (0x03E0, 32)] +
               [(addr, 128) for addr in range(0x0000, 0x2000, 128)])

# A .dat file is this header, one byte holding the XOR key of the file (stored
# as key ^ 0xFF) and then the memory image XORed with that key
DAT_HEADER_LEN = 0x40
DAT_MAGIC = b'KPG158D\xff\xff\xffV2.00\xffTK2402'
DAT_HEADER = (DAT_MAGIC + b'\xff' * 10 + b'D').ljust(DAT_HEADER_LEN, b'\xff')


def _read(radio, length):
    data = radio.pipe.read(length)
    if len(data) != length:
        LOG.error('Short read:\n%s' % util.hexprint(data))
        raise errors.RadioError('Timeout communicating with radio')
    return data


def _expect(radio, expected, what):
    got = _read(radio, len(expected))
    if got != expected:
        LOG.error('Expected %r for %s, got %r' % (expected, what, got))
        raise errors.RadioError('Unexpected response from radio (%s)' % what)


def do_ident(radio):
    radio.pipe.baudrate = 9600
    radio.pipe.stopbits = 2
    # The radio takes about 0.3s to answer after switching the baud rate
    radio.pipe.timeout = 1
    radio.pipe.reset_input_buffer()

    radio.pipe.write(b'PROGRAM')
    _expect(radio, b'\x16', 'entering program mode')
    radio.pipe.baudrate = 19200
    _expect(radio, ACK, 'entering program mode')

    radio.pipe.write(b'\x02')
    ident = _read(radio, 40)
    LOG.debug('Ident:\n%s' % util.hexprint(ident))
    if not ident.startswith(b'P2402'):
        raise errors.RadioError('Incorrect radio model')

    radio.pipe.write(struct.pack('>B', SEED) + ACK)
    _expect(radio, ACK, 'setting key')
    radio.pipe.write(b'P')
    version = _read(radio, 10)
    LOG.debug('Version: %r' % version)
    radio.pipe.write(ACK)
    _expect(radio, ACK, 'start of session')


def exit_program_mode(radio):
    # Best effort, so that the error which got us here is not hidden
    try:
        radio.pipe.write(b'E')
        _expect(radio, ACK, 'leaving program mode')
    except Exception as e:
        LOG.warning('Failed to leave program mode: %s' % e)


def read_block(radio, addr, length):
    radio.pipe.write(struct.pack('>cHB', b'R', addr, length))
    reply = struct.unpack('>cHB', _read(radio, 4))
    if reply != (b'W', addr, length):
        LOG.error('Unexpected header: %r' % (reply,))
        raise errors.RadioError('Unexpected response at 0x%04x' % addr)
    data = _read(radio, length)
    radio.pipe.write(ACK)
    _expect(radio, ACK, 'read of 0x%04x' % addr)
    return data


def write_block(radio, addr, data):
    header = struct.pack('>cHB', b'Y', addr, len(data))
    checksum = struct.pack('>B', sum(data) & 0xFF)
    radio.pipe.write(header + data + checksum)
    _expect(radio, ACK, 'write of 0x%04x' % addr)


def _status(radio, msg, cur, maximum):
    status = chirp_common.Status()
    status.msg = msg
    status.cur = cur
    status.max = maximum
    radio.status_fn(status)


def do_download(radio):
    image = bytearray(b'\xff' * radio._memsize)
    try:
        do_ident(radio)
        for i, (addr, length) in enumerate(READ_BLOCKS):
            image[addr:addr + length] = read_block(radio, addr, length)
            _status(radio, 'Cloning from radio', i + 1, len(READ_BLOCKS))
    finally:
        exit_program_mode(radio)
    return memmap.MemoryMapBytes(bytes(image))


def do_upload(radio):
    data = radio._mmap.get_packed()
    try:
        do_ident(radio)
        for i, (addr, length) in enumerate(WRITE_BLOCKS):
            write_block(radio, addr, data[addr:addr + length])
            _status(radio, 'Cloning to radio', i + 1, len(WRITE_BLOCKS))
    finally:
        exit_program_mode(radio)


@directory.register
class KenwoodTK2402(chirp_common.CloneModeRadio):
    """Kenwood TK-2402"""
    VENDOR = 'Kenwood'
    MODEL = 'TK-2402'
    BAUD_RATE = 9600
    # The same line states that KPG-158D uses
    WANTS_DTR = True
    WANTS_RTS = False
    FORMATS = [directory.register_format('Kenwood KPG-158D', '*.dat')]
    _memsize = 0x2000

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_bank = False
        rf.has_name = False
        rf.has_tuning_step = False
        rf.has_cross = True
        rf.has_rx_dtcs = True
        rf.has_settings = False
        rf.can_delete = False
        rf.can_odd_split = True
        rf.valid_tuning_steps = [2.5, 5.0, 6.25, 10.0, 12.5, 25.0]
        rf.valid_tmodes = ['', 'Tone', 'TSQL', 'DTCS', 'Cross']
        rf.valid_cross_modes = ['Tone->Tone', 'DTCS->', '->DTCS', 'Tone->DTCS',
                                'DTCS->Tone', '->Tone', 'DTCS->DTCS']
        rf.valid_modes = MODES
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_skips = ['', 'S']
        rf.valid_duplexes = ['', '-', '+', 'split', 'off']
        rf.valid_bands = [(136000000, 174000000)]
        rf.memory_bounds = (1, 16)
        return rf

    def sync_in(self):
        try:
            self._mmap = do_download(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception('Failed download: %s' % e)
            raise errors.RadioError('Failed to communicate with radio')
        self.process_mmap()

    def sync_out(self):
        try:
            do_upload(self)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.exception('Failed upload: %s' % e)
            raise errors.RadioError('Failed to communicate with radio')

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    @classmethod
    def match_model(cls, filedata, filename):
        return (filename.lower().endswith('.dat') and
                filedata.startswith(DAT_MAGIC))

    def load_mmap(self, filename):
        if not filename.lower().endswith('.dat'):
            super().load_mmap(filename)
            return

        with open(filename, 'rb') as f:
            header = f.read(DAT_HEADER_LEN)
            LOG.debug('DAT header:\n%s' % util.hexprint(header))
            key = f.read(1)[0] ^ 0xFF
            data = bytes(b ^ key for b in f.read(self._memsize))
        self._mmap = memmap.MemoryMapBytes(data)
        self.process_mmap()

    def save_mmap(self, filename):
        if not filename.lower().endswith('.dat'):
            super().save_mmap(filename)
            return

        with open(filename, 'wb') as f:
            # A key of 0x00, so the memory is stored as it is
            f.write(DAT_HEADER + b'\xff' + self._mmap.get_packed())

    def get_raw_memory(self, number):
        return repr(self._memobj.memory[number - 1])

    def get_memory(self, number):
        _mem = self._memobj.memory[number - 1]
        mem = chirp_common.Memory(number)

        if (_mem.number != number or
                _mem.rx_freq.get_raw() == b'\xff\xff\xff\xff'):
            mem.empty = True
            return mem

        # The radio has 16 fixed channels
        mem.immutable = ['empty']

        mem.freq = int(_mem.rx_freq) * 10
        if _mem.tx_freq.get_raw() == b'\xff\xff\xff\xff':
            mem.duplex = 'off'
            mem.offset = 0
        else:
            chirp_common.split_to_offset(mem, mem.freq,
                                         int(_mem.tx_freq) * 10)

        TONE_MODEL.get_tone(_mem, mem)

        mem.power = POWER_LEVELS[0 if _mem.highpower else 1]
        mem.mode = 'FM' if _mem.wide else 'NFM'
        mem.skip = 'S' if _mem.skip else ''

        optsig = int(_mem.optsig)
        if optsig >= len(OPTSIG_OPTIONS):
            LOG.warning('Unknown optional signaling %i' % optsig)
            optsig = 0
        mem.extra = settings.RadioSettingGroup('extra', 'Extra')
        mem.extra.append(settings.MemSetting(
            'optsig', 'Optional Signaling',
            settings.RadioSettingValueList(OPTSIG_OPTIONS,
                                           current_index=optsig)))
        return mem

    def _init_memory(self, _mem, number):
        """Set the defaults that KPG-158D uses for a new channel"""
        _mem.set_raw(b'\xff' * 32)
        _mem.number = number
        _mem.unknown2 = [0x02, 0x02]
        _mem.optsig = 0
        _mem.unknown3 = 0x18
        _mem.unknown4 = 0x03
        _mem.unknown5 = 0x06
        _mem.unknown6 = ([0xE6, 0x00] + [0xFF] * 8 +
                         [0x00, 0x0F, 0xFF, 0xFF])

    def set_memory(self, mem):
        if mem.empty:
            # The 16 channels are fixed and cannot be deleted
            return

        _mem = self._memobj.memory[mem.number - 1]
        if self.get_memory(mem.number).empty:
            self._init_memory(_mem, mem.number)

        _mem.rx_freq = mem.freq // 10
        if mem.duplex == 'off':
            _mem.tx_freq.set_raw(b'\xff' * 4)
        elif mem.duplex == 'split':
            _mem.tx_freq = mem.offset // 10
        elif mem.duplex == '-':
            _mem.tx_freq = (mem.freq - mem.offset) // 10
        elif mem.duplex == '+':
            _mem.tx_freq = (mem.freq + mem.offset) // 10
        else:
            _mem.tx_freq = mem.freq // 10

        TONE_MODEL.set_tone(mem, _mem)

        _mem.highpower = mem.power != POWER_LEVELS[1]
        _mem.wide = mem.mode == 'FM'
        _mem.skip = mem.skip == 'S'

        for setting in mem.extra:
            setting.apply_to_memobj(_mem)
