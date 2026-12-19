# Copyright 2026 CHIRP Contributors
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

"""Unit tests for chirp.drivers.radioddity_r2.

The clone tests run against a simulated radio (FakeR2Serial). Its
replies are the ones observed on real radios of the newer (V2) revision
of the Retevis RT24; none of the original (TYOGRAM) revisions
was at hand, so for those it is the protocol the driver has always
used.
"""

import os
import tempfile
from unittest import mock

from chirp import chirp_common, directory, errors, kenwood_tone, memmap, \
    settings
from chirp.drivers import radioddity_r2
from tests.unit import base

IMAGES = os.path.join(os.path.dirname(__file__), '..', 'images')
# Image of a Retevis RT24 that answered T999RAM (issue #12668), in the
# standard place and named after its class
V2_IMAGE = os.path.join(IMAGES, 'Retevis_RT24_V2.img')
# Stock test images of the original (TYOGRAM) revisions
V1_IMAGES = ('Radioddity_R2.img', 'Retevis_H777S.img',
             'Retevis_RT24.img', 'Retevis_RT24V.img')

MEMSIZE = 0x3F0
# One page of the V2 layout, of which the radio has four
PAGE = 0x100
# Settings record of the V2 layout: one more 13-byte record
SETTINGS_ADDR = 13 * 16
SETTINGS_LEN = 13

PMR_FREQS = [446006250, 446018750, 446031250, 446043750,
             446056250, 446068750, 446081250, 446093750,
             446106250, 446118750, 446131250, 446143750,
             446156250, 446168750, 446181250, 446193750]

# The tone bytes of the configuration that passed audio between a real
# V2 RT24 and a reference radio, read back from the RT24 after it was
# written: CTCSS 67.0 to 254.1, DCS 023, 114, 365 and 754 normal, DCS
# 026 and 731 reverse, and a CTCSS tone and no tone each with a DCS
# code on receive. For each channel: the four bytes as stored (receive
# first) and what the memory shows.
AIRED_TONES = (
    (1, '70067006', {'tmode': 'TSQL', 'ctone': 67.0}),
    (2, '00100010', {'tmode': 'TSQL', 'ctone': 100.0}),
    (3, '14151415', {'tmode': 'TSQL', 'ctone': 151.4}),
    (4, '41254125', {'tmode': 'TSQL', 'ctone': 254.1}),
    (5, '13801380', {'tmode': 'DTCS', 'dtcs': 23, 'dtcs_polarity': 'NN'}),
    (6, '4c804c80',
     {'tmode': 'DTCS', 'dtcs': 114, 'dtcs_polarity': 'NN'}),
    (7, 'f580f580',
     {'tmode': 'DTCS', 'dtcs': 365, 'dtcs_polarity': 'NN'}),
    (8, 'ec81ec81',
     {'tmode': 'DTCS', 'dtcs': 754, 'dtcs_polarity': 'NN'}),
    (9, 'd9c1d9c1',
     {'tmode': 'DTCS', 'dtcs': 731, 'dtcs_polarity': 'RR'}),
    (10, '16c016c0',
     {'tmode': 'DTCS', 'dtcs': 26, 'dtcs_polarity': 'RR'}),
    (11, '13808508',
     {'tmode': 'Cross', 'cross_mode': 'Tone->DTCS', 'rtone': 88.5,
      'rx_dtcs': 23, 'dtcs_polarity': 'NN'}),
    (12, '4c80ffff',
     {'tmode': 'Cross', 'cross_mode': '->DTCS', 'rx_dtcs': 114,
      'dtcs_polarity': 'NN'}),
    (13, 'ffffffff', {'tmode': ''}),
)


def image_data(path):
    """The memory of a test image, without its metadata"""
    with open(path, 'rb') as f:
        return radioddity_r2.RadioddityR2._strip_metadata(f.read())[0]


class FakeR2Serial:
    """A state machine modelling an R2-family radio on the other end.

    The radio only acknowledges the programming string it was built
    with; anything else it does not recognise is silently ignored, like
    the real radio appears to do.

    The replies are the ones observed on real radios: a read block is
    answered with @reply bytes of data whatever the request asks for,
    and the radio acknowledges the ACK sent after it only when
    @read_ack is set. The V2 revision answers 13 and does not
    acknowledge; the original revisions answer 8 and do.
    """

    ACK = b"\x06"
    STX = b"\x02"
    ENQ = b"\x05"
    MAGICS = (b"TYOGRAM", b"T999RAM")

    def __init__(self, magic=b"TYOGRAM", image=None, reply=8,
                 read_ack=True, final_ack=True, alt_ident=False,
                 password=b"\xFF" * 6, write_ack=True, mirror=False):
        self.magic = magic
        # The radio's memory: the image, on a page of its own
        self.memory = bytearray(b"\xFF" * (4 * PAGE))
        if image is not None:
            self.memory[:len(image)] = image
        # Bytes of data in the reply to a read block
        self.reply = reply
        # Whether the radio acknowledges the ACK sent after a read block
        self.read_ack = read_ack
        # Whether the radio acknowledges the last ACK of the handshake
        self.final_ack = final_ack
        self.password = password
        # Whether the radio acknowledges a written block
        self.write_ack = write_ack
        # Whether the firmware copies a write into the other three pages
        self.mirror = mirror

        self.ident = (b"\x53" if alt_ident else self.ACK) + b"\x00" * 7
        self.magic_attempts = []
        self.blocks_read = []
        self.blocks_written = []
        self.read_sizes = []
        self.written = bytearray()
        self.flushes = 0
        self.exited = 0
        self._inbox = b""
        self._outbox = b""
        self._state = 'magic'

    @property
    def image(self):
        """What a download of this radio returns"""
        return bytes(self.memory[:MEMSIZE])

    @property
    def entered(self):
        return self._state != 'magic'

    @property
    def timeout(self):
        return 0.5

    @timeout.setter
    def timeout(self, value):
        # Changing the timeout has different effects on different
        # platforms; the driver must not do it
        raise AssertionError('The driver changed the serial timeout')

    def write(self, data):
        self._inbox += bytes(data)
        self.written += bytes(data)
        self._process()

    @property
    def last_byte(self):
        """What the driver sent last, e.g. the exit command"""
        return bytes(self.written[-1:])

    def read(self, size=1):
        self.read_sizes.append(size)
        result, self._outbox = self._outbox[:size], self._outbox[size:]
        return result

    def reset_input_buffer(self):
        # Whatever had not been read yet is dropped, like a real port
        self.flushes += 1
        self._outbox = b""

    def log(self, message):
        pass

    def close(self):
        pass

    def _reply(self, data):
        self._outbox += data

    def _process(self):
        while self._inbox:
            state = self._state
            if state == 'magic':
                if self._inbox.startswith(self.STX):
                    self._inbox = self._inbox[1:]
                    continue
                matched = [m for m in self.MAGICS
                           if self._inbox.startswith(m)]
                if not matched:
                    # Partial (or garbage): wait for more bytes
                    if not any(m.startswith(self._inbox) for m in self.MAGICS):
                        self._inbox = b""
                    return
                magic = matched[0]
                self._inbox = self._inbox[len(magic):]
                self.magic_attempts.append(magic)
                if magic == self.magic:
                    self._reply(self.ACK)
                    self._state = 'ident'
                continue
            if state == 'ident':
                # The driver sends STX and expects 8 bytes back
                if self._inbox[0:1] != self.STX:
                    return
                self._inbox = self._inbox[1:]
                self._reply(self.ident)
                self._state = 'ack1'
                continue
            if state == 'ack1':
                byte, self._inbox = self._inbox[:1], self._inbox[1:]
                if byte != self.ACK:
                    return
                self._reply(self.ACK)
                self._state = 'enq'
                continue
            if state == 'enq':
                byte, self._inbox = self._inbox[:1], self._inbox[1:]
                if byte != self.ENQ:
                    return
                self._reply(self.password)
                self._state = 'final'
                continue
            if state == 'final':
                byte, self._inbox = self._inbox[:1], self._inbox[1:]
                if byte == self.ACK:
                    if self.final_ack:
                        self._reply(self.ACK)
                    self._state = 'prog'
                else:
                    return
                continue
            if state == 'prog':
                if self._inbox.startswith(self.ACK):
                    self._inbox = self._inbox[1:]
                    self.exited += 1
                    # Like the real radio, it can be put back into
                    # programming mode straight afterwards
                    self._state = 'magic'
                    continue
                if len(self._inbox) < 4:
                    return
                cmd_byte, addr, size = (self._inbox[0:1],
                                        (self._inbox[1] << 8) |
                                        self._inbox[2],
                                        self._inbox[3])
                header = self._inbox[:4]
                self._inbox = self._inbox[4:]
                if cmd_byte == b'R':
                    self._reply(b"W" + header[1:] +
                                self.memory[addr:addr + self.reply])
                    self.blocks_read.append(addr)
                    self._state = 'block_ack'
                elif cmd_byte == b'W':
                    if len(self._inbox) < size:
                        self._inbox = header + self._inbox
                        return
                    self._store(addr, self._inbox[:size])
                    self._inbox = self._inbox[size:]
                    if self.write_ack:
                        self._reply(self.ACK)
                    self.blocks_written.append(addr)
                else:
                    return
                continue
            if state == 'block_ack':
                byte, self._inbox = self._inbox[:1], self._inbox[1:]
                if byte != self.ACK:
                    return
                if self.read_ack:
                    self._reply(self.ACK)
                self._state = 'prog'
                continue
            return

    def _store(self, addr, data):
        size = len(data)
        self.memory[addr:addr + size] = data
        if self.mirror:
            # The firmware copies a write into all four pages
            for page in (0x000, 0x100, 0x200, 0x300):
                other = page + (addr % PAGE)
                if other != addr:
                    self.memory[other:other + size] = data


def tyogram_radio(image=None, **kw):
    """A radio of an original revision, which answers TYOGRAM"""
    return FakeR2Serial(magic=b"TYOGRAM", image=image, **kw)


def t999ram_radio(image=None, **kw):
    """A radio of the V2 revision, as observed on a real one:
    reads answered with 13 bytes and not acknowledged, neither is the
    last ACK of the handshake, and writes copied to all four pages"""
    kw.setdefault('reply', 13)
    kw.setdefault('read_ack', False)
    kw.setdefault('final_ack', False)
    kw.setdefault('mirror', True)
    return FakeR2Serial(magic=b"T999RAM", image=image, **kw)


def _radio(serial, cls=radioddity_r2.RadioddityR2):
    radio = cls(serial)
    radio.status_fn = lambda status: None
    return radio


class NoSleep(base.BaseTest):
    """Runs with the pauses of the protocol taken out"""

    def setUp(self):
        super(NoSleep, self).setUp()
        self.use(mock.patch('time.sleep'))


class TestProgrammingMode(NoSleep):
    """The handshake, with the programming string of each class"""

    def _handshake(self, serial, cls=radioddity_r2.RadioddityR2):
        """Run the handshake, leave programming mode, and return the
        serial and whether the radio had entered programming mode"""
        radio = _radio(serial, cls)
        try:
            radioddity_r2._r2_enter_programming_mode(radio)
            entered = serial.entered
        finally:
            radioddity_r2._r2_exit_programming_mode(radio)
        return serial, entered

    def test_each_class_has_its_own_programming_string(self):
        for rclass, magic in ((radioddity_r2.RadioddityR2, b"TYOGRAM"),
                              (radioddity_r2.RetevisRT24, b"TYOGRAM"),
                              (radioddity_r2.RetevisRT24V2, b"T999RAM"),
                              (radioddity_r2.RetevisRT24V, b"TYOGRAM"),
                              (radioddity_r2.RetevisH777S, b"TYOGRAM")):
            serial, entered = self._handshake(
                FakeR2Serial(magic=magic), rclass)
            self.assertEqual([magic], serial.magic_attempts, rclass)
            self.assertTrue(entered, rclass)

    def test_tyogram_radio(self):
        serial, entered = self._handshake(tyogram_radio())
        self.assertEqual([b"TYOGRAM"], serial.magic_attempts)
        self.assertTrue(entered)

    def test_t999ram_radio(self):
        # Issue #12668: the newer RT24 only answers T999RAM
        serial, entered = self._handshake(
            t999ram_radio(), radioddity_r2.RetevisRT24V2)
        self.assertEqual([b"T999RAM"], serial.magic_attempts)
        self.assertTrue(entered)

    def test_no_other_string_is_tried(self):
        # The string is the revision's own: the RT24 sends nothing but
        # TYOGRAM, the V2 class nothing but T999RAM, and neither
        # tries the other's when the radio stays silent
        for rclass, magic in ((radioddity_r2.RetevisRT24, b"TYOGRAM"),
                              (radioddity_r2.RetevisRT24V2,
                               b"T999RAM")):
            serial = FakeR2Serial(magic=b"NOPERAM")
            radio = _radio(serial, rclass)
            self.assertRaises(errors.RadioNoResponse,
                              radioddity_r2._r2_enter_programming_mode,
                              radio)
            self.assertEqual([magic] * 5, serial.magic_attempts)

    def test_silent_radio_raises_no_response(self):
        class Silent(FakeR2Serial):
            def _reply(self, data):
                pass

        self.assertRaises(errors.RadioNoResponse,
                          self._handshake, Silent())

    def test_wrong_revision_raises_no_response(self):
        # The image is for a V2 radio, the radio is a TYOGRAM one
        self.assertRaises(errors.RadioNoResponse, self._handshake,
                          tyogram_radio(), radioddity_r2.RetevisRT24V2)

    def test_unexpected_reply_is_an_error_without_hex(self):
        class Nak(FakeR2Serial):
            def _reply(self, data):
                FakeR2Serial._reply(
                    self, b"\x15" if data == self.ACK and
                    self._state == 'magic' else data)

        radio = _radio(Nak(magic=b"T999RAM"),
                       radioddity_r2.RetevisRT24V2)
        # The user gets the layman's terms, the log gets the bytes. The
        # radio said something, so it is not reported as no response.
        with self.assertLogs('chirp.drivers.radioddity_r2',
                             level='ERROR') as logs:
            try:
                radioddity_r2._r2_enter_programming_mode(radio)
                self.fail("expected an error")
            except errors.RadioError as e:
                self.assertNotIsInstance(e, errors.RadioNoResponse)
                self.assertEqual(
                    "The radio did not accept program mode after five "
                    "tries.\nCheck your interface cable and power cycle "
                    "your radio.", str(e))
        self.assertEqual(1, len(logs.output))
        self.assertIn('Radio replied 000: 15', logs.output[0])

    def test_unknown_identification_is_logged_not_shown(self):
        serial = FakeR2Serial(magic=b"T999RAM")
        serial.ident = b"\xFF" * 8
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        with self.assertLogs('chirp.drivers.radioddity_r2',
                             level='DEBUG') as logs:
            try:
                radioddity_r2._r2_enter_programming_mode(radio)
                self.fail("expected an error")
            except errors.RadioError as e:
                self.assertEqual("Radio returned unknown identification "
                                 "string", str(e))
        self.assertTrue(any('ff ff ff ff' in line for line in logs.output),
                        logs.output)

    def test_alt_ident(self):
        # Some devices answer the identification with 0x53 instead of ACK
        self._handshake(FakeR2Serial(magic=b"T999RAM", alt_ident=True),
                        radioddity_r2.RetevisRT24V2)

    def test_no_final_ack(self):
        # The latest models don't acknowledge the final ACK
        self._handshake(FakeR2Serial(magic=b"TYOGRAM", final_ack=False))

    def test_password_protected(self):
        radio = _radio(FakeR2Serial(password=b"\x01" * 6))
        self.assertRaisesRegex(errors.RadioError, "password protected",
                               radioddity_r2._r2_enter_programming_mode,
                               radio)

    def test_stale_bytes_are_dropped_first(self):
        # Bytes left in the adapter's buffer while the port was closed
        # (e.g. the reply to the exit command of an earlier clone) must
        # not be taken for the radio's reply
        serial = t999ram_radio()
        serial._outbox = b"\xfe" * 11
        serial, entered = self._handshake(
            serial, radioddity_r2.RetevisRT24V2)
        self.assertEqual(1, serial.flushes)
        self.assertEqual([b"T999RAM"], serial.magic_attempts)
        self.assertTrue(entered)

    def test_stale_bytes_break_the_handshake_without_the_flush(self):
        # This is the failure the flush is there for
        serial = t999ram_radio()
        serial._outbox = b"\xfe" * 11
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        with mock.patch.object(serial, 'reset_input_buffer'):
            self.assertRaisesRegex(errors.RadioError, "five tries",
                                   radioddity_r2._r2_enter_programming_mode,
                                   radio)

    def test_the_timeout_is_never_changed(self):
        serial = FakeR2Serial()
        self._handshake(serial)
        # The fake refuses any assignment to timeout
        self.assertEqual(0.5, serial.timeout)


class TestDownload(NoSleep):
    def test_original_revision(self):
        image = bytes((i * 7) % 256 for i in range(MEMSIZE))
        serial = tyogram_radio(image)
        radio = _radio(serial)
        data = radioddity_r2.do_download(radio)
        self.assertEqual(image, bytes(data.get_packed()))
        self.assertEqual(list(range(0, MEMSIZE, 8)), serial.blocks_read)
        # Exactly the bytes asked for: the handshake, then per block a
        # header and 8 bytes, and the acknowledgement
        self.assertEqual([1, 8, 1, 6, 1] + [12, 1] * 126, serial.read_sizes)
        self.assertEqual(1, serial.exited)

    def test_v2_revision(self):
        image = bytes((i * 5 + 1) % 256 for i in range(MEMSIZE))
        serial = t999ram_radio(image)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        data = radioddity_r2.do_download(radio)
        self.assertEqual(image, bytes(data.get_packed()))
        self.assertEqual(list(range(0, MEMSIZE, 8)), serial.blocks_read)
        # The whole 13-byte reply is read every time, so nothing is left
        # over; nothing is waited for after the ACK that follows
        self.assertEqual([1, 8, 1, 6, 1] + [17] * 126, serial.read_sizes)
        self.assertEqual(b"", serial._outbox)
        self.assertEqual(1, serial.exited)

    def test_the_last_block_too(self):
        # The radio answers 13 bytes even where the image ends
        image = bytes((i * 5 + 1) % 256 for i in range(MEMSIZE))
        serial = t999ram_radio(image + b"\x5a" * (PAGE - MEMSIZE % PAGE))
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        self.assertEqual(image,
                         bytes(radioddity_r2.do_download(radio).get_packed()))

    def test_short_reply_fails(self):
        image = bytes((i * 5 + 1) % 256 for i in range(MEMSIZE))
        serial = FakeR2Serial(magic=b"T999RAM", image=image, reply=8,
                              read_ack=False)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        self.assertRaisesRegex(errors.RadioError,
                               "Failed to read block at 0000",
                               radioddity_r2.do_download, radio)

    def test_wrong_header_fails(self):
        class BadHeader(FakeR2Serial):
            def _reply(self, data):
                FakeR2Serial._reply(
                    self, b"X" + data[1:] if data.startswith(b"W")
                    else data)

        radio = _radio(BadHeader(magic=b"TYOGRAM"))
        self.assertRaisesRegex(errors.RadioError,
                               "Failed to read block at 0000",
                               radioddity_r2.do_download, radio)

    def test_original_revision_requires_the_block_ack(self):
        radio = _radio(FakeR2Serial(magic=b"TYOGRAM", read_ack=False))
        self.assertRaisesRegex(errors.RadioError,
                               "Failed to read block at 0000",
                               radioddity_r2.do_download, radio)

    def test_a_reply_to_the_block_ack_fails_loudly(self):
        # Should a V2 radio ever answer the ACK after a read block,
        # the next block would not start where expected; that must be an
        # error, not a silently shifted image
        image = bytes((i * 5 + 1) % 256 for i in range(MEMSIZE))
        serial = FakeR2Serial(magic=b"T999RAM", image=image, reply=13,
                              read_ack=True)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        self.assertRaisesRegex(errors.RadioError,
                               "Failed to read block at 0008",
                               radioddity_r2.do_download, radio)

    def test_programming_mode_is_left_even_when_the_read_fails(self):
        serial = FakeR2Serial(magic=b"TYOGRAM", reply=0)
        radio = _radio(serial)
        self.assertRaises(errors.RadioError, radioddity_r2.do_download,
                          radio)
        # The radio was left in programming mode before the failure was
        # passed on
        self.assertEqual(radioddity_r2.CMD_ACK, serial.last_byte)

    def test_programming_mode_is_left_even_when_the_handshake_fails(self):
        serial = FakeR2Serial(magic=b"NOPERAM")
        radio = _radio(serial)
        self.assertRaises(errors.RadioNoResponse,
                          radioddity_r2.do_download, radio)
        # The radio never answered, so it never was in programming mode;
        # the exit command is sent all the same
        self.assertEqual(radioddity_r2.CMD_ACK, serial.last_byte)

    def test_no_handshake_when_asked(self):
        # After detect_from_serial() the radio is in programming mode
        # already, and the download goes straight on from there
        image = bytes((i * 7) % 256 for i in range(MEMSIZE))
        serial = tyogram_radio(image)
        radioddity_r2._r2_enter_programming_mode(_radio(serial))
        # ... with a new instance of the class, as the GUI makes one
        radio = _radio(serial)
        data = radioddity_r2.do_download(radio, ident=False)
        self.assertEqual(image, bytes(data.get_packed()))
        self.assertEqual([b"TYOGRAM"], serial.magic_attempts)
        self.assertEqual(1, serial.exited)


class TestUpload(NoSleep):
    V1_BLOCKS = list(range(0, MEMSIZE, 8))
    # Channel 1 to 16 and the settings, a record each
    V2_RECORDS = [13 * n for n in range(17)]

    def test_original_revision(self):
        serial = tyogram_radio()
        radio = _radio(serial)
        radio._mmap = memmap.MemoryMapBytes(b"\x11" * MEMSIZE)
        radioddity_r2.do_upload(radio)
        self.assertEqual(b"\x11" * MEMSIZE, serial.image)
        self.assertEqual(self.V1_BLOCKS, serial.blocks_written)
        self.assertEqual(1, serial.exited)

    def test_v2_revision_writes_every_record(self):
        # The whole of the channel and settings area is written every
        # time, one 13-byte record each; the firmware copies it to the
        # other three pages
        image = image_data(V2_IMAGE)
        serial = t999ram_radio(b"\x00" * MEMSIZE)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        radio._mmap = memmap.MemoryMapBytes(image)
        radioddity_r2.do_upload(radio)
        self.assertEqual(self.V2_RECORDS, serial.blocks_written)
        for page in (0, PAGE, 2 * PAGE, 3 * PAGE):
            self.assertEqual(image[:0xDD], bytes(serial.memory[
                page:page + 0xDD]), 'page at %03x' % page)
        # Nothing beyond the settings record is written
        self.assertEqual(b"\x00" * (PAGE - 0xDD),
                         serial.memory[0xDD:PAGE])
        self.assertEqual(1, serial.exited)

    def test_nothing_is_read_before_writing(self):
        serial = t999ram_radio(image_data(V2_IMAGE))
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        radio._mmap = memmap.MemoryMapBytes(image_data(V2_IMAGE))
        radioddity_r2.do_upload(radio)
        self.assertEqual([], serial.blocks_read)
        # ... and an unchanged image is written in full all the same
        self.assertEqual(self.V2_RECORDS, serial.blocks_written)

    def test_only_t999ram_is_sent(self):
        image = image_data(V2_IMAGE)
        serial = t999ram_radio(image)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        radio._mmap = memmap.MemoryMapBytes(image)
        radioddity_r2.do_upload(radio)
        self.assertEqual([b"T999RAM"], serial.magic_attempts)

    def test_original_revision_radio_gets_nothing(self):
        # A V2 image does not fit an original-revision radio
        serial = tyogram_radio()
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        radio._mmap = memmap.MemoryMapBytes(image_data(V2_IMAGE))
        self.assertRaises(errors.RadioNoResponse, radioddity_r2.do_upload,
                          radio)
        self.assertEqual([b"T999RAM"] * 5, serial.magic_attempts)
        self.assertEqual([], serial.blocks_written)
        self.assertEqual(b"\xFF" * MEMSIZE, serial.image)
        self.assertEqual(radioddity_r2.CMD_ACK, serial.last_byte)

    def test_the_password_block_is_never_written(self):
        image = bytearray(image_data(V2_IMAGE))
        image[0xDD:0xE3] = b"\x01\x02\x03\x04\x05\x06"
        serial = t999ram_radio(b"\x00" * MEMSIZE)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        radio._mmap = memmap.MemoryMapBytes(bytes(image))
        radioddity_r2.do_upload(radio)
        self.assertEqual(b"\x00" * (PAGE - 0xDD),
                         serial.memory[0xDD:PAGE])

    def test_every_write_must_be_acknowledged(self):
        serial = t999ram_radio(b"\x00" * MEMSIZE, write_ack=False)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        radio._mmap = memmap.MemoryMapBytes(image_data(V2_IMAGE))
        self.assertRaisesRegex(errors.RadioError, "Failed to send block",
                               radioddity_r2.do_upload, radio)
        # It stopped at the first block, and left programming mode
        self.assertEqual([0x0000], serial.blocks_written)
        self.assertEqual(1, serial.exited)

    def test_a_write_that_is_not_acknowledged_stops_the_upload(self):
        # The radio acknowledges every block but the eighth
        class Nak8(FakeR2Serial):
            def _store(self, addr, data):
                FakeR2Serial._store(self, addr, data)
                self.write_ack = addr != 13 * 7

        image = image_data(V2_IMAGE)
        serial = Nak8(magic=b"T999RAM", image=b"\x00" * MEMSIZE, reply=13,
                      read_ack=False)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        radio._mmap = memmap.MemoryMapBytes(image)
        self.assertRaisesRegex(errors.RadioError, "Failed to send block",
                               radioddity_r2.do_upload, radio)
        self.assertEqual(self.V2_RECORDS[:8], serial.blocks_written)
        self.assertEqual(1, serial.exited)


class TestDetectFromSerial(NoSleep):
    """RetevisRT24.detect_from_serial() tells the revisions apart"""

    def _detect(self, serial):
        return radioddity_r2.RetevisRT24.detect_from_serial(serial)

    def _download(self, serial, rclass):
        # What the GUI does next: a new instance on the same port
        radio = _radio(serial, rclass)
        radio.sync_in()
        return radio

    def test_t999ram_radio_is_detected(self):
        serial = t999ram_radio(image_data(V2_IMAGE))
        rclass = self._detect(serial)
        self.assertIs(radioddity_r2.RetevisRT24V2, rclass)
        # The original revision's string was tried first, five times
        self.assertEqual([b"TYOGRAM"] * 5 + [b"T999RAM"],
                         serial.magic_attempts)
        self.assertTrue(serial.entered)

    def test_original_revision_radio_is_detected(self):
        serial = tyogram_radio(image_data(os.path.join(IMAGES,
                                                       'Retevis_RT24.img')))
        rclass = self._detect(serial)
        self.assertIs(radioddity_r2.RetevisRT24, rclass)
        self.assertEqual([b"TYOGRAM"], serial.magic_attempts)

    def test_the_radio_stays_in_programming_mode_for_the_download(self):
        # One handshake serves both: the download that follows sends no
        # programming string and reads straight away
        serial = t999ram_radio(image_data(V2_IMAGE))
        rclass = self._detect(serial)
        self.assertEqual(0, serial.exited)
        radio = self._download(serial, rclass)
        self.assertEqual([b"TYOGRAM"] * 5 + [b"T999RAM"],
                         serial.magic_attempts)
        self.assertEqual(image_data(V2_IMAGE),
                         bytes(radio.get_mmap().get_packed()))
        self.assertEqual(PMR_FREQS[15], radio.get_memory(16).freq)
        # ... and leaves programming mode at the end like any clone
        self.assertEqual(1, serial.exited)

    def test_the_download_of_an_original_radio_does_the_same(self):
        image = image_data(os.path.join(IMAGES, 'Retevis_RT24.img'))
        serial = tyogram_radio(image)
        rclass = self._detect(serial)
        radio = self._download(serial, rclass)
        self.assertIs(radioddity_r2.RetevisRT24, radio.__class__)
        self.assertEqual([b"TYOGRAM"], serial.magic_attempts)
        self.assertEqual(image, bytes(radio.get_mmap().get_packed()))
        self.assertEqual(1, serial.exited)

    def test_silent_radio_is_no_response(self):
        class Silent(FakeR2Serial):
            def _reply(self, data):
                pass

        serial = Silent(magic=b"NOPERAM")
        self.assertRaises(errors.RadioNoResponse, self._detect, serial)
        # Both strings were tried
        self.assertEqual([b"TYOGRAM"] * 5 + [b"T999RAM"] * 5,
                         serial.magic_attempts)

    def test_a_radio_that_answers_but_fails_is_left_alone(self):
        # A password-protected radio is in programming mode when the
        # handshake fails on it
        serial = t999ram_radio(password=b"\x01" * 6)
        self.assertRaisesRegex(errors.RadioError, "password protected",
                               self._detect, serial)
        self.assertTrue(serial.entered)
        self.assertEqual(radioddity_r2.CMD_ACK, serial.last_byte)

    def test_the_rt24_itself_is_the_original_revision(self):
        stock = os.path.join(IMAGES, 'Retevis_RT24.img')
        radio = radioddity_r2.RetevisRT24(stock)
        self.assertEqual(446006250, radio.get_memory(1).freq)
        # The original layout keeps channel 1 at 0x0010, as BCD
        self.assertEqual(0x0010, image_data(stock).find(
            bytes.fromhex('25066044')))
        self.assertNotIn(radioddity_r2.RetevisRT24V2,
                         radioddity_r2.RetevisRT24.__bases__)


class TestRetevisRT24V2(base.BaseTest):
    """The V2 revision is a class of its own, detected by the RT24"""

    def test_is_a_variant_of_the_rt24(self):
        cls = radioddity_r2.RetevisRT24V2
        self.assertTrue(issubclass(cls, radioddity_r2.RetevisRT24))
        self.assertEqual("Retevis", cls.VENDOR)
        self.assertEqual("RT24", cls.MODEL)
        self.assertEqual("V2", cls.VARIANT)
        self.assertIs(cls, directory.get_radio('Retevis_RT24_V2'))

    def test_is_detected_by_the_rt24(self):
        cls = radioddity_r2.RetevisRT24V2
        self.assertEqual(
            [radioddity_r2.RetevisRT24, cls],
            radioddity_r2.RetevisRT24.detected_models())
        self.assertTrue(cls.is_detected())
        self.assertEqual(radioddity_r2.RetevisRT24, cls._DETECTED_BY)
        # The other models of the family detect nothing
        for rclass in (radioddity_r2.RadioddityR2, radioddity_r2.RetevisRT24V,
                       radioddity_r2.RetevisH777S):
            self.assertEqual([], rclass.detected_models(include_self=False),
                             rclass)

    def test_is_a_variant_in_its_own_right(self):
        # Not a minor variant: the radio list of the GUI indicates it as
        # supported by the RT24, and the dialog names it once detected
        self.assertFalse(radioddity_r2.RetevisRT24V2.is_minor_variant())

    def test_its_image_opens_with_it(self):
        opened = directory.get_radio_by_image(V2_IMAGE)
        self.assertIsInstance(opened, radioddity_r2.RetevisRT24V2)
        self.assertEqual('V2', opened.VARIANT)

    def test_the_stock_images_open_with_their_own_classes(self):
        for name in V1_IMAGES:
            path = os.path.join(IMAGES, name)
            expected = directory.get_radio(os.path.splitext(name)[0])
            opened = directory.get_radio_by_image(path)
            self.assertIsInstance(opened, expected, name)

    def test_images_are_recognised_by_metadata_only(self):
        # No sniffing of the contents: that is what the variant in the
        # metadata is for
        cls = radioddity_r2.RetevisRT24V2
        self.assertIs(chirp_common.CloneModeRadio.match_model.__func__,
                      cls.match_model.__func__)
        self.assertFalse(cls.match_model(image_data(V2_IMAGE),
                                         'Retevis_RT24_V2.img'))
        self.assertRaises(errors.ImageDetectFailed,
                          directory.get_radio_by_image,
                          self._raw(V2_IMAGE))
        # ... and an image without the variant is the original revision
        self.assertRaises(errors.ImageDetectFailed,
                          directory.get_radio_by_image,
                          self._raw(os.path.join(IMAGES,
                                                 'Retevis_RT24.img')))

    def _raw(self, path):
        fd, raw = tempfile.mkstemp(suffix='.img')
        os.close(fd)
        self.addCleanup(os.remove, raw)
        with open(raw, 'wb') as f:
            f.write(image_data(path))
        return raw

    def test_always_uses_its_own_memory_format(self):
        cls = radioddity_r2.RetevisRT24V2
        self.assertIs(radioddity_r2.MEM_FORMAT_V2, cls._mem_format)
        self.assertIs(radioddity_r2.MEM_FORMAT,
                      radioddity_r2.RadioddityR2._mem_format)
        self.assertIs(radioddity_r2.MEM_FORMAT,
                      radioddity_r2.RetevisRT24._mem_format)
        radio = cls(None)
        radio._mmap = memmap.MemoryMapBytes(image_data(V2_IMAGE))
        radio.process_mmap()
        self.assertEqual(16, len(radio._memobj.memory))
        self.assertEqual(13 * 16, radio._memobj.settings._offset)


class TestV2Image(base.RadioTest):
    """The memory of a real V2 RT24 in its factory configuration"""

    VENDOR_MODEL = 'Retevis_RT24_V2'

    def _record(self, number):
        return self.radio._memobj.memory[number - 1].get_raw()

    def test_channels(self):
        for number, freq in enumerate(PMR_FREQS, 1):
            mem = self.radio.get_memory(number)
            self.assertEqual(freq, mem.freq)
            self.assertEqual("", mem.duplex)
            self.assertEqual("NFM", mem.mode)

    def test_frequencies_are_little_endian_binary(self):
        # 446.006250 MHz is 44600625 units of 10 Hz
        self.assertEqual(bytes([0x31, 0x8d, 0xa8, 0x02]),
                         self._record(1)[:4])
        self.assertEqual(self._record(1)[:4], self._record(1)[4:8])

    def test_tones(self):
        # The factory defaults: CTCSS 114.8 on 1-8 and DCS 026 normal on
        # 9-16, the same as on the original revisions (whose stock image
        # stores 26 80 for DCS 026; this one stores 16 80)
        for number in range(1, 9):
            mem = self.radio.get_memory(number)
            self.assertEqual("TSQL", mem.tmode)
            self.assertEqual(114.8, mem.ctone)
        for number in range(9, 17):
            mem = self.radio.get_memory(number)
            self.assertEqual("DTCS", mem.tmode)
            self.assertEqual(26, mem.dtcs)
            self.assertEqual("NN", mem.dtcs_polarity)
        self.assertEqual(b"\x16\x80\x16\x80", self._record(16)[8:12])

    def test_dcs_codes_roundtrip(self):
        # A DCS code is stored as its octal digits in binary
        mem = self.radio.get_memory(15)
        mem.tmode = "DTCS"
        for code, pol, raw in ((731, "NN", b"\xd9\x81"),
                               (26, "NN", b"\x16\x80"),
                               (26, "RR", b"\x16\xc0"),
                               (23, "NN", b"\x13\x80"),
                               (754, "NN", b"\xec\x81")):
            mem.dtcs = code
            mem.dtcs_polarity = pol
            self.radio.set_memory(mem)
            self.assertEqual(raw, self._record(15)[8:10])
            self.assertEqual(raw, self._record(15)[10:12])
            got = self.radio.get_memory(15)
            self.assertEqual("DTCS", got.tmode)
            self.assertEqual(code, got.dtcs)
            self.assertEqual(pol, got.dtcs_polarity)

    def test_ctcss_roundtrip(self):
        mem = self.radio.get_memory(15)
        mem.tmode = "TSQL"
        for tone, raw in ((114.8, b"\x48\x11"), (88.5, b"\x85\x08"),
                          (67.0, b"\x70\x06")):
            mem.ctone = tone
            self.radio.set_memory(mem)
            self.assertEqual(raw, self._record(15)[8:10])
            self.assertEqual(raw, self._record(15)[10:12])
            self.assertEqual(tone, self.radio.get_memory(15).ctone)

    def test_tones_use_the_standard_model(self):
        # The encoding is the one KenwoodToneModel describes, with the
        # code in octal and CTCSS in BCD, and nothing of this driver's
        # own decodes it
        self.assertIsInstance(radioddity_r2.RetevisRT24V2._tone_model,
                              kenwood_tone.KenwoodToneModel)
        self.assertIs(radioddity_r2.RadioddityR2.decode_tone,
                      radioddity_r2.RetevisRT24V2.decode_tone)
        self.assertIs(radioddity_r2.RadioddityR2.encode_tone,
                      radioddity_r2.RetevisRT24V2.encode_tone)

    def test_the_tones_that_passed_audio_on_the_radio(self):
        # What the radio stored for the tested configuration, the model
        # reads as the tones that were tested; and it writes the same
        # bytes back
        for number, stored, expected in AIRED_TONES:
            raw = bytes.fromhex(stored)
            # From the factory image every time
            self.radio._mmap = memmap.MemoryMapBytes(image_data(V2_IMAGE))
            self.radio.process_mmap()
            _mem = self.radio._memobj.memory[number - 1]
            _mem.rxtone = int.from_bytes(raw[:2], 'little')
            _mem.txtone = int.from_bytes(raw[2:], 'little')
            got = self.radio.get_memory(number)
            for name, value in expected.items():
                self.assertEqual(value, getattr(got, name),
                                 'channel %i: %s' % (number, name))
            self.radio.set_memory(got)
            self.assertEqual(raw, self._record(number)[8:12],
                             'channel %i' % number)

    def test_separate_tx_and_rx_tones(self):
        mem = self.radio.get_memory(3)
        mem.tmode = "Cross"
        mem.cross_mode = "Tone->DTCS"
        mem.rtone = 88.5
        mem.rx_dtcs = 731
        self.radio.set_memory(mem)
        # The record keeps the receive tone first
        self.assertEqual(b"\xd9\x81\x85\x08", self._record(3)[8:12])
        got = self.radio.get_memory(3)
        self.assertEqual("Cross", got.tmode)
        self.assertEqual("Tone->DTCS", got.cross_mode)
        self.assertEqual(88.5, got.rtone)
        self.assertEqual(731, got.rx_dtcs)

    def test_duplex(self):
        mem = self.radio.get_memory(2)
        for duplex, tx in (("", 446018750), ("+", 446518750),
                           ("-", 445518750), ("off", None)):
            mem.duplex = duplex
            mem.offset = 500000
            self.radio.set_memory(mem)
            raw = self._record(2)[4:8]
            if tx is None:
                # An erased TX frequency means the channel cannot
                # transmit
                self.assertEqual(b"\xff\xff\xff\xff", raw)
            else:
                self.assertEqual((tx // 10).to_bytes(4, 'little'), raw)
            got = self.radio.get_memory(2)
            self.assertEqual(duplex, got.duplex)
            self.assertEqual(446018750, got.freq)

    def test_no_tone_is_not_a_dcs_code(self):
        # FF FF (no tone) has the DCS flag bit set; it must not be taken
        # for a code
        _mem = self.radio._memobj.memory[14]
        _mem.rxtone = _mem.txtone = 0xFFFF
        with self.assertNoLogs('chirp.drivers.radioddity_r2', level='WARNING'):
            self.assertEqual("", self.radio.get_memory(15).tmode)

    def test_set_memory_roundtrip(self):
        mem = chirp_common.Memory()
        mem.number = 3
        mem.freq = 446031250
        mem.duplex = "+"
        mem.offset = 5000000
        mem.mode = "FM"
        mem.power = chirp_common.PowerLevel("High", watts=3.0)
        mem.tmode = "TSQL"
        mem.ctone = 88.5
        mem.skip = "S"
        self.radio.set_memory(mem)
        got = self.radio.get_memory(3)
        self.assertEqual(446031250, got.freq)
        self.assertEqual("+", got.duplex)
        self.assertEqual(5000000, got.offset)
        self.assertEqual("FM", got.mode)
        self.assertEqual("High", str(got.power))
        self.assertEqual("TSQL", got.tmode)
        self.assertEqual(88.5, got.ctone)
        self.assertEqual("S", got.skip)
        # The flags byte: bit 0x10 is scan (clear for "S"), 0x08 high
        # power and 0x04 narrow; the three features are on when their bit
        # is clear. A new memory sets only what it has: the features keep
        # the bits they had (all off, as the factory left them)
        self.assertEqual(0xEB, self._record(3)[12])
        for extra in got.extra:
            extra.value = extra.get_name() != "scramb"
        self.radio.set_memory(got)
        # Busy lockout and compander on (bits clear), scramble off
        self.assertEqual(0xAA, self._record(3)[12])

    def test_empty_memory(self):
        mem = self.radio.get_memory(5)
        mem.empty = True
        self.radio.set_memory(mem)
        self.assertTrue(self.radio.get_memory(5).empty)
        self.assertEqual(b"\xff" * 13, self._record(5))

    def test_reading_changes_nothing(self):
        before = bytes(self.radio.get_mmap().get_packed())
        for number in range(1, 17):
            self.radio.get_memory(number)
        for setting in self.radio.get_settings().walk():
            str(setting.value)
        self.assertEqual(before, bytes(self.radio.get_mmap().get_packed()))

    def test_features(self):
        rf = self.radio.get_features()
        self.assertTrue(rf.has_settings)
        self.assertEqual((1, 16), rf.memory_bounds)
        self.assertEqual([radioddity_r2.POWER_LEVELS[0],
                          radioddity_r2.POWER_LEVELS[1]],
                         rf.valid_power_levels)


# The settings record (13 bytes at 0x00D0) as the Retevis software
# writes it, and as a real radio returned it. They differ only in the
# bytes and bits that hold no setting.
VENDOR_TEMPLATE_SETTINGS = bytes.fromhex('1F05060500F87F05060406FFFF')
LIVE_SETTINGS = bytes.fromhex('1F05060500007F05060406C80E')

FACTORY_SETTINGS = {
    "Squelch Level": "5",
    "Timeout Timer": "180 seconds",
    "Scan Mode": "Carrier",
    "Voice Prompts": "English",
    "Battery Save": "True",
    "Beep Tone": "True",
    "Low Battery Alarm": "True",
    "Roger Beep": "False",
    "Codec Switch": "False",
    "VOX": "False",
    "VOX Level": "5",
    "VOX Delay Time": "0.5",
    "Side Key 1, Short Press": "Battery Announcement",
    "Side Key 1, Long Press": "Vox",
    "Side Key 2, Short Press": "Emergency alarm",
    "Side Key 2, Long Press": "Emergency alarm",
}

# The bits of the record that hold no setting: bit 0x10 of the first
# byte, the whole of byte 5, the low seven bits of byte 6, and bytes 11
# and 12
UNKNOWN_MASK = bytes([0x10, 0x00, 0x00, 0x00, 0x00, 0xFF, 0x7F,
                      0x00, 0x00, 0x00, 0x00, 0xFF, 0xFF])


def unknown_bits(record):
    """The part of a settings record that holds no setting"""
    return bytes(b & m for b, m in zip(record, UNKNOWN_MASK))


def known_bits(record):
    """The part of a settings record that holds a setting"""
    return bytes(b & ~m & 0xFF for b, m in zip(record, UNKNOWN_MASK))


def with_record(image, record):
    """@image with @record as its settings record"""
    data = bytearray(image)
    data[SETTINGS_ADDR:SETTINGS_ADDR + SETTINGS_LEN] = record
    return bytes(data)


def settings_of(radio):
    return {s.get_shortname(): str(s.value)
            for s in radio.get_settings().walk()}


def by_name(tree, name):
    for setting in tree.walk():
        if setting.get_shortname() == name:
            return setting
    raise KeyError(name)


def other_options(setting):
    """Valid values of @setting other than the current one"""
    value = setting.value
    if hasattr(value, 'get_options'):
        return [o for o in value.get_options() if o != str(value)]
    if isinstance(value, settings.RadioSettingValueInteger):
        return [v for v in range(value._min, value._max + 1)
                if v != int(value)]
    return [not bool(value)]


def change(radio, **changes):
    """Set each named setting on @radio and return its settings tree"""
    tree = radio.get_settings()
    for name, value in changes.items():
        by_name(tree, name).value = value
    radio.set_settings(tree)
    return tree


class TestV2Settings(base.RadioTest):
    """The settings of the V2 revision"""

    VENDOR_MODEL = 'Retevis_RT24_V2'

    def record(self):
        return bytes(self.radio.get_mmap().get_packed()[
            SETTINGS_ADDR:SETTINGS_ADDR + SETTINGS_LEN])

    def with_record(self, record):
        self.radio._mmap = memmap.MemoryMapBytes(with_record(
            self.radio.get_mmap().get_packed(), record))
        self.radio.process_mmap()

    def test_both_test_vectors_decode_to_the_factory_settings(self):
        for record in (VENDOR_TEMPLATE_SETTINGS, LIVE_SETTINGS):
            self.with_record(record)
            self.assertEqual(FACTORY_SETTINGS, settings_of(self.radio))

    def test_image_decodes_to_the_factory_settings(self):
        self.assertEqual(FACTORY_SETTINGS, settings_of(self.radio))
        # The image was read from a real radio at another time: its
        # record is the same in every setting, and differs in the bytes
        # that hold none, as between the two vectors
        self.assertEqual(known_bits(LIVE_SETTINGS), known_bits(self.record()))
        self.assertNotEqual(unknown_bits(LIVE_SETTINGS),
                            unknown_bits(self.record()))

    def test_writing_the_settings_back_reproduces_the_vectors(self):
        for record in (VENDOR_TEMPLATE_SETTINGS, LIVE_SETTINGS):
            self.with_record(record)
            self.radio.set_settings(self.radio.get_settings())
            self.assertEqual(record, self.record())

    def test_vox_switch_is_the_top_bit_of_its_byte(self):
        self.with_record(LIVE_SETTINGS)
        change(self.radio, **{"VOX": True})
        self.assertEqual(0x80 | (LIVE_SETTINGS[6] & 0x7F),
                         self.record()[6])
        self.assertEqual("True", settings_of(self.radio)["VOX"])

    def test_every_setting_can_be_set_and_read_back(self):
        for name in FACTORY_SETTINGS:
            for option in other_options(by_name(self.radio.get_settings(),
                                                name)):
                self.with_record(LIVE_SETTINGS)
                change(self.radio, **{name: option})
                self.assertEqual(
                    str(option), settings_of(self.radio)[name],
                    '%s = %r' % (name, option))
                # ... and it is the only setting that moved
                others = dict(settings_of(self.radio))
                del others[name]
                self.assertEqual(
                    {k: v for k, v in FACTORY_SETTINGS.items() if k != name},
                    others, '%s = %r moved another setting' % (name, option))

    def test_no_setting_ever_touches_the_unknown_bits(self):
        # The vendor template and the radio differ only there
        self.assertNotEqual(unknown_bits(VENDOR_TEMPLATE_SETTINGS),
                            unknown_bits(LIVE_SETTINGS))
        self.with_record(LIVE_SETTINGS)
        changes = {name: other_options(by_name(self.radio.get_settings(),
                                               name))[0]
                   for name in FACTORY_SETTINGS}
        change(self.radio, **changes)
        self.assertEqual(unknown_bits(LIVE_SETTINGS),
                         unknown_bits(self.record()))

    def test_every_setting_is_described(self):
        for setting in self.radio.get_settings().walk():
            self.assertTrue(setting.__doc__, setting.get_shortname())

    def test_settings_are_applied_to_the_memory_directly(self):
        for setting in self.radio.get_settings().walk():
            self.assertIsInstance(setting, settings.MemSetting)
        tree = self.radio.get_settings()
        by_name(tree, "Beep Tone").value = False
        self.assertEqual([], tree.apply_to(self.radio._memobj))
        self.assertEqual(0x1E, self.record()[0])

    def test_lists(self):
        tree = self.radio.get_settings()

        def options(name):
            return by_name(tree, name).value.get_options()

        self.assertEqual(radioddity_r2.VOX_LIST_V2,
                         options("VOX Level"))
        self.assertEqual(radioddity_r2.SIDEKEY_LIST,
                         options("Side Key 1, Short Press"))
        self.assertEqual(radioddity_r2.VOICE_LIST_V2,
                         options("Voice Prompts"))
        self.assertEqual(radioddity_r2.TIMEOUT_LIST,
                         options("Timeout Timer"))
        self.assertEqual(radioddity_r2.VOXDELAY_LIST,
                         options("VOX Delay Time"))
        self.assertEqual(radioddity_r2.SCANMODE_LIST, options("Scan Mode"))


class TestV2SettingsUpload(NoSleep):
    """The settings record on upload: one more record of the image"""

    def upload(self, image, radio_image=None):
        serial = t999ram_radio(radio_image if radio_image is not None
                               else b"\x00" * MEMSIZE)
        radio = _radio(serial, radioddity_r2.RetevisRT24V2)
        radio._mmap = memmap.MemoryMapBytes(bytes(image))
        radio.sync_out()
        return serial

    def test_a_changed_setting_is_written_on_every_page(self):
        image = with_record(image_data(V2_IMAGE), LIVE_SETTINGS)
        changed = bytearray(image)
        changed[SETTINGS_ADDR] &= ~0x01          # beep off
        serial = self.upload(changed, image)
        # The whole image is written, settings included
        self.assertEqual([13 * n for n in range(17)], serial.blocks_written)
        written = bytes(changed[SETTINGS_ADDR:SETTINGS_ADDR + SETTINGS_LEN])
        for page in (0, PAGE, 2 * PAGE, 3 * PAGE):
            addr = page + SETTINGS_ADDR
            self.assertEqual(written,
                             bytes(serial.memory[addr:addr + SETTINGS_LEN]),
                             'page at %03x' % page)

    def test_the_record_is_written_as_the_image_has_it(self):
        # An image from another radio, with other unknown bytes: they
        # are written like any other byte of the image
        serial = self.upload(
            with_record(image_data(V2_IMAGE), VENDOR_TEMPLATE_SETTINGS),
            image_data(V2_IMAGE))
        self.assertEqual(VENDOR_TEMPLATE_SETTINGS,
                         bytes(serial.memory[SETTINGS_ADDR:
                                             SETTINGS_ADDR +
                                             SETTINGS_LEN]))
