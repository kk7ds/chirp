import copy
import itertools

from chirp.drivers import th9800
from tests.unit import base


class Fake9800:
    ident = (b'\x54\x48\x39\x38\x30\x30\xff\xff'
             b'\x56\x31\x34\x78\xff\xff\xff\xff')

    def __init__(self):
        self.writebuf = b''
        # Pre-load the identify dance
        self.readbuf = b'A' + self.ident

    def write(self, data):
        assert isinstance(data, bytes)
        self.writebuf += data
        if data.startswith(b'R'):
            self.readbuf += b'W\x00\x00\x00' + (b'\x00' * 0x80)
        elif data.startswith(b'W'):
            self.writebuf += data
            self.readbuf += b'A'
        elif data == b'A':
            assert len(self.readbuf) == 0
            self.readbuf += b'A'
        elif data == b'ENDW':
            self.readbuf += b'123'

    def read(self, n):
        buf = self.readbuf[:n]
        self.readbuf = self.readbuf[n:]
        return buf


class TestTH9800(base.RadioTest):
    VENDOR_MODEL = 'TYT_TH-9800'

    def test_identify(self):
        f = Fake9800()
        r = th9800.TYTTH9800Radio(f)
        ident = th9800._identify(r)
        self.assertEqual(f.ident, ident)
        self.assertEqual(b'\x02PROGRAM\x02A', f.writebuf)

    def test_download(self):
        f = Fake9800()
        r = th9800.TYTTH9800Radio(f)
        r.sync_in()

    def test_upload(self):
        f = Fake9800()
        self.radio.set_pipe(f)
        self.radio.sync_out()

    def test_dtmf_timing(self):
        image = self.radio.get_mmap()
        expected = bytearray(image.get_packed())
        for speed, delay, duration in itertools.product(
                (50, 75, 100), (50, 250, 450, 750, 1000), (0, 100, 500, 1000)):
            with self.subTest(speed=speed, delay=delay, duration=duration):
                settings = self.radio.get_settings()
                dtmf = settings['dtmf']
                dtmf['dtmf_speed'].value = str(speed)
                dtmf['dtmf_delay'].value = str(delay)
                dtmf['dtmf_first'].value = str(duration)
                self.radio.set_settings(settings)
                expected[0xD5C0:0xD5C3] = bytes(
                    [speed, delay // 50, duration // 50])
                self.assertEqual(bytes(expected), image.get_packed())
                saved = self.radio.get_settings()['dtmf']
                self.assertEqual(str(speed), str(saved['dtmf_speed'].value))
                self.assertEqual(str(delay), str(saved['dtmf_delay'].value))
                self.assertEqual(str(duration), str(saved['dtmf_first'].value))

    def test_dtmf_snapshot(self):
        settings = self.radio.get_settings()
        settings['dtmf']['dtmf_speed'].value = '75'
        snapshot = copy.deepcopy(settings)
        settings['dtmf']['dtmf_speed'].value = '100'
        self.radio.set_settings(snapshot)
        self.assertEqual(bytes([75]), self.radio.get_mmap()[0xD5C0])

    def test_unknown_dtmf_timing(self):
        image = self.radio.get_mmap()
        image[0xD5C0] = bytes([0xff, 3, 1])
        expected = bytearray(image.get_packed())
        settings = self.radio.get_settings()
        self.assertEqual('Unknown (0xFF)',
                         str(settings['dtmf']['dtmf_speed'].value))
        settings['basic']['beep'].value = not bool(
            settings['basic']['beep'].value)
        self.radio.set_settings(settings)
        expected[0xCB34] ^= 0x80
        self.assertEqual(bytes(expected), image.get_packed())
        settings['dtmf']['dtmf_delay'].value = '750'
        self.radio.set_settings(settings)
        expected[0xD5C1] = 15
        self.assertEqual(bytes(expected), image.get_packed())


class TestMA1(base.RadioTest):
    VENDOR_MODEL = 'Retevis_MA1'

    def test_no_th9800_dtmf(self):
        settings = self.radio.get_settings()
        with self.assertRaises(KeyError):
            settings['dtmf']
        # Existing MA1 settings also use apply callbacks.
        settings['basic']['exit_delay'].value = '2.0'
        self.radio.set_settings(settings)
        self.assertEqual(bytes([20]), self.radio.get_mmap()[0xCB3C])
