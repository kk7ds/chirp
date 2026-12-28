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

    def test_preserve_squelch(self):
        # The CPS can select carrier, tone, signaling, AND or OR
        # independently of the tone mode. Keep unknown codes too.
        image = self.radio.get_mmap()
        for tone in range(4):
            for sql in range(8):
                with self.subTest(tone=tone, sql=sql):
                    image[0x1D] = 0x08 | sql
                    image[0x1F] = tone
                    image[0x24] = 0x40  # 2-Tone signaling
                    mem = self.radio.get_memory(1)
                    mem.mode = 'NFM'
                    self.radio.set_memory(mem)
                    self.assertEqual(bytes([0x88 | sql]), image[0x1D])

    def test_new_memory_squelch(self):
        for number, tone in enumerate(('', 'Tone', 'TSQL', 'DTCS'), 3):
            with self.subTest(tone=tone):
                self.assertTrue(self.radio.get_memory(number).empty)
                mem = self.radio.get_memory(1)
                mem.number = number
                mem.tmode = tone
                self.radio.set_memory(mem)
                raw = self.radio.get_mmap()[0x10 + (number - 1) * 32 + 13]
                self.assertEqual(int(tone in ('TSQL', 'DTCS')), raw[0] & 7)

    def test_changed_tone_mode(self):
        image = self.radio.get_mmap()
        for tone in ('TSQL', '', 'DTCS', 'Tone'):
            with self.subTest(tone=tone):
                mem = self.radio.get_memory(1)
                mem.tmode = tone
                self.radio.set_memory(mem)
                self.assertEqual(tone, self.radio.get_memory(1).tmode)
                self.assertEqual(int(tone in ('TSQL', 'DTCS')),
                                 image[0x1D][0] & 7)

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
