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
                    self.assertEqual([], self.radio.validate_memory(mem))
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

    def test_paste_squelch(self):
        image = self.radio.get_mmap()
        image[0x1D] = 0x0C  # Signaling OR Tone
        image[0x1F] = 2     # TSQL
        image[0x24] = 0x40  # 2 Tone
        mem = self.radio.get_memory(1)
        self.assertEqual("Signaling OR Tone",
                         str(mem.extra["th9800_sql"].value))
        self.assertEqual("2 Tone", str(mem.extra["hsdtype"].value))
        # Paste unchanged extras to an empty and an occupied slot.
        mem.number = 3
        self.radio.set_memory(mem)
        self.assertEqual(4, image[0x5D][0] & 7)
        self.assertEqual(0x40, image[0x64][0] & 0xC0)
        image[0x5D] = 0x09
        image[0x64] = 0xA0
        self.radio.set_memory(mem)
        self.assertEqual(4, image[0x5D][0] & 7)
        self.assertEqual(0x60, image[0x64][0])

        # An import without extras must not inherit either setting.
        mem.extra = []
        self.radio.set_memory(mem)
        self.assertEqual(1, image[0x5D][0] & 7)
        self.assertEqual(0x20, image[0x64][0])

    def test_squelch_choices(self):
        mem = self.radio.get_memory(1)
        mem.tmode = ""
        mem.extra["th9800_sql"].value = "Signaling AND Tone"
        mem.extra["hsdtype"].value = "Off"
        self.assertEqual(2, len(self.radio.validate_memory(mem)))
        mem.extra["hsdtype"].value = "DTMF"
        self.assertEqual(1, len(self.radio.validate_memory(mem)))
        mem.tmode = "TSQL"
        self.assertEqual([], self.radio.validate_memory(mem))
        self.radio.set_memory(mem)
        image = self.radio.get_mmap()
        self.assertEqual(3, image[0x1D][0] & 7)
        self.assertEqual(0xC0, image[0x24][0] & 0xC0)
        mem.extra["th9800_sql"].value = "Automatic"
        self.radio.set_memory(mem)
        self.assertEqual(1, image[0x1D][0] & 7)
        saved = self.radio.get_memory(1)
        self.assertEqual("Automatic", str(saved.extra["th9800_sql"].value))

    def test_unknown_squelch(self):
        image = self.radio.get_mmap()
        image[0x1D] = 0x0D
        image[0x1F] = 2
        mem = self.radio.get_memory(1)
        sql = mem.extra["th9800_sql"]
        self.assertEqual("Unknown (5)", str(sql.value))
        mem.tmode = ""
        self.assertTrue(self.radio.validate_memory(mem))
        sql.value = "Carrier"
        self.assertEqual([], self.radio.validate_memory(mem))

        # A partial import can lack the source tuple and other extras.
        del sql.value.original
        mem.extra = [sql]
        sql.value = "Signaling"
        self.assertTrue(self.radio.validate_memory(mem))
        sql.value = "Automatic"
        self.assertEqual([], self.radio.validate_memory(mem))
        self.radio.set_memory(mem)
        self.assertEqual(0, image[0x1D][0] & 7)
        self.assertEqual(0, image[0x24][0] & 0xC0)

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
