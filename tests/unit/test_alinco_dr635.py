import re
from unittest import mock

from chirp import chirp_common, directory, errors
from chirp.drivers import alinco_dr635
from tests.unit import base


class FakeDR635:
    """A DR-635 on its one shared wire, so everything written echoes

    The answers are as recorded from a radio. It refuses the first line it
    gets, and that answer collides with the line on the wire.
    """
    REFUSAL_DOWNLOAD = b'O\x01\x02AM ERROR\r\n'
    REFUSAL_UPLOAD = b'D\x10\x03P\x02\x02\x00\x02OM ERROR\r\n'

    def __init__(self, image, sending=False, dead=False, deaf_after=None,
                 refusals=1):
        self.blocks = {
            addr: image[8 + addr - 0x300:40 + addr - 0x300]
            for addr in range(0x300, 0x2000, 32)}
        self.sending = sorted(self.blocks) + [None] if sending else None
        self.dead = dead
        self.deaf_after = deaf_after
        self.refusals = refusals
        self.received = {}
        self.ended = False
        self.buf = b'DR620M2T' if sending else b''

    def reset_input_buffer(self):
        self.buf = b''

    def write(self, data):
        # The driver must have read everything before it sends again
        assert self.buf == b''
        if self.dead:
            self.buf = data
        elif self.refusals:
            self.refusals -= 1
            self.buf = (self.REFUSAL_UPLOAD if self.sending is None
                        else self.REFUSAL_DOWNLOAD)
        else:
            self.buf = data + self.answer(data)

    def answer(self, data):
        if self.sending is not None:
            assert data == b'OK\r\n'
            addr = self.sending.pop(0)
            if addr is None:
                return b'AL~FEND\r\n'
            return b'AL~F%04XW%s\r\n' % (
                addr, self.blocks[addr].hex().upper().encode())
        if len(self.received) == self.deaf_after:
            return b''
        block = re.fullmatch(rb'AL~F([0-9A-F]{4})W([0-9A-F]{64})\r\n', data)
        if block:
            self.received[int(block[1], 16)] = bytes.fromhex(
                block[2].decode())
        elif data == b'AL~FEND\r\n':
            self.ended = True
        else:
            assert data == b'DR620M2T\r\n'
        return b'\r\nOK\r\n'

    def read(self, length):
        data, self.buf = self.buf[:length], self.buf[length:]
        return data


class TestAlincoDR635(base.RadioTest):
    RCLASS = alinco_dr635.DR635Radio
    VENDOR_MODEL = directory.radio_class_id(RCLASS)

    def setUp(self):
        super().setUp()
        self.image = self.radio.get_mmap().get_packed()
        # Let the driver's waits pass without waiting for them
        clock = iter(range(10 ** 9))
        patcher = mock.patch.object(alinco_dr635, 'time')
        fake_time = patcher.start()
        fake_time.monotonic.side_effect = lambda: next(clock)
        self.addCleanup(patcher.stop)

    def test_download(self):
        for refusals in (0, 1, 2):
            radio = self.RCLASS(None)
            radio.pipe = FakeDR635(self.image, sending=True,
                                   refusals=refusals)
            radio.sync_in()
            self.assertEqual(self.image, radio.get_mmap().get_packed())
            self.assertEqual(b'', radio.pipe.buf)

    def test_download_no_radio(self):
        radio = self.RCLASS(None)
        radio.pipe = FakeDR635(self.image, dead=True)
        self.assertRaises(errors.RadioNoResponse, radio.sync_in)

    def test_upload(self):
        for refusals in (0, 1, 2):
            pipe = FakeDR635(self.image, refusals=refusals)
            self.radio.pipe = pipe
            self.radio.sync_out()
            self.assertEqual(pipe.blocks, pipe.received)
            self.assertTrue(pipe.ended)
            self.assertEqual(b'', pipe.buf)

    def test_upload_no_radio(self):
        self.radio.pipe = FakeDR635(self.image, dead=True)
        self.assertRaises(errors.RadioNoResponse, self.radio.sync_out)

    def test_upload_refused(self):
        self.radio.pipe = FakeDR635(self.image, refusals=9)
        with self.assertRaisesRegex(errors.RadioError, 'refused'):
            self.radio.sync_out()
        self.assertEqual({}, self.radio.pipe.received)

    def test_upload_interrupted(self):
        self.radio.pipe = FakeDR635(self.image, deaf_after=5)
        with self.assertRaisesRegex(errors.RadioError, 'stopped'):
            self.radio.sync_out()
        self.assertEqual(5, len(self.radio.pipe.received))
        self.assertFalse(self.radio.pipe.ended)

    def _tones_for(self, **kwargs):
        """Set a memory and return its stored (mode, TX tone, RX tone)"""
        vhf = self.radio.get_sub_devices()[1]
        mem = chirp_common.Memory(10)
        mem.freq = 146000000
        for name, value in kwargs.items():
            setattr(mem, name, value)
        vhf.set_memory(mem)
        self.assertEqual(kwargs['tmode'], vhf.get_memory(10).tmode)
        _mem = vhf._memobj.vhf[10]
        return (int(_mem.tmode), alinco_dr635.TONES[int(_mem.rtone)],
                alinco_dr635.TONES[int(_mem.ctone)])

    def test_tone_modes(self):
        self.assertEqual(
            (1, 100.0),
            self._tones_for(tmode='Tone', rtone=100.0, ctone=123.0)[:2])
        # TSQL has one tone, so rtone must not reach the transmitter
        self.assertEqual(
            (3, 123.0, 123.0),
            self._tones_for(tmode='TSQL', rtone=100.0, ctone=123.0))
        self.assertEqual(
            (3, 100.0, 123.0),
            self._tones_for(tmode='Cross', rtone=100.0, ctone=123.0))

    def test_used_and_skip(self):
        """Only the bit of the edited memory changes"""
        for radio in self.radio.get_sub_devices():
            first, last = radio.get_features().memory_bounds
            for number in (first, first + 7, first + 8, last):
                before = {n: (radio.get_memory(n).empty,
                              radio.get_memory(n).skip)
                          for n in range(first, last + 1)}
                mem = chirp_common.Memory(number)
                mem.freq = radio.get_features().valid_bands[-1][0]
                mem.skip = "S"
                radio.set_memory(mem)
                before[number] = (False, "S")
                self.assertEqual(before, {
                    n: (radio.get_memory(n).empty, radio.get_memory(n).skip)
                    for n in before})
                mem.empty = True
                radio.set_memory(mem)
                self.assertTrue(radio.get_memory(number).empty)

    def test_step_833(self):
        vhf = self.radio.get_sub_devices()[1]
        mem = chirp_common.Memory(10)
        mem.tuning_step = 8.33
        mem.mode = 'AM'
        for freq in (118008333, 118016666, 118025000):
            mem.freq = freq
            vhf.set_memory(mem)
            self.assertEqual(freq, vhf.get_memory(10).freq)
            self.assertEqual(8.33, vhf.get_memory(10).tuning_step)
        # Only the airband has this step
        mem.freq = 146520000
        vhf.set_memory(mem)
        self.assertEqual(5.0, vhf.get_memory(10).tuning_step)
