import random
import struct
import unittest

from chirp import chirp_common
from chirp.drivers import baofeng_uv17Pro
from chirp.drivers import radtel_rt950pro

KEYS = [b"BHT ", b"CO 7", b"A ES", b" EIY", b"M PQ", b"XN Y", b"RVB ",
        b" HQP", b"W RC", b"MS N", b" SAT", b"K DH", b"ZO R", b"C SL",
        b"6RB ", b" JCG", b"PN V", b"J PK", b"EK L", b"I LZ"]


def _key_index_from_send(frame):
    """Key selection, transcribed from the OEM CPS handshake."""
    b4 = frame[4]
    if b4 & 0x20:
        idx = (b4 - 32) * 2 + 1
    else:
        idx = (b4 - 16) * 2
    idx += 1
    return frame[4 + idx]


class FakeRT950(object):
    """Simulates the radio side of the RT-950 Pro clone protocol."""

    def __init__(self, image):
        self.mem = bytearray(image)
        self.inbuf = b""
        self.outbuf = b""
        self.key = None
        self.ended = False
        self.timeout = 1

    def log(self, msg):
        pass

    def write(self, data):
        self.inbuf += data
        self._process()

    def read(self, n):
        data, self.outbuf = self.outbuf[:n], self.outbuf[n:]
        return data

    def _crypt(self, data):
        return baofeng_uv17Pro._crypt(self.key, data)

    def _process(self):
        while self.inbuf:
            buf = self.inbuf
            if buf.startswith(b"PROGRAMBT9000U"):
                self.inbuf = buf[14:]
                self.outbuf += b"\x06"
            elif buf[:1] == b"F":
                self.inbuf = buf[1:]
                self.outbuf += b"\x00" * 16
            elif buf[:1] == b"M":
                self.inbuf = buf[1:]
                self.outbuf += b"RT-950".ljust(12, b"\x00")
            elif buf.startswith(b"SEND"):
                if len(buf) < 25:
                    return
                self.key = _key_index_from_send(buf[:25])
                self.inbuf = buf[25:]
                self.outbuf += b"\x06"
            elif buf[:1] == b"R":
                if len(buf) < 4:
                    return
                _, addr, size = struct.unpack(">cHB", buf[:4])
                self.inbuf = buf[4:]
                self.outbuf += buf[:4] + self._crypt(
                    bytes(self.mem[addr:addr + size]))
            elif buf[:1] == b"W":
                if len(buf) < 4:
                    return
                _, addr, size = struct.unpack(">cHB", buf[:4])
                if len(buf) < 4 + size:
                    return
                self.mem[addr:addr + size] = self._crypt(buf[4:4 + size])
                self.inbuf = buf[4 + size:]
                self.outbuf += b"\x06"
            elif buf[:1] == b"E":
                self.inbuf = buf[1:]
                self.ended = True
            else:
                raise Exception("Unexpected data %r" % buf[:8])


class TestRT950ProProtocol(unittest.TestCase):
    def _image(self):
        rnd = random.Random(950)
        img = bytearray(b"\xFF" * radtel_rt950pro.MEM_SIZE)
        for start, end in radtel_rt950pro.MEM_RANGES:
            if start == 0:
                continue
            for i in range(start, end):
                img[i] = rnd.randrange(256)
        return img

    def test_send_frame_selects_key_1(self):
        self.assertEqual(
            1, _key_index_from_send(radtel_rt950pro.RT950Pro._cryptsetup))

    def test_download_upload_roundtrip(self):
        img = self._image()
        fake = FakeRT950(img)
        radio = radtel_rt950pro.RT950Pro(fake)
        radio.status_fn = lambda s: None
        radio.sync_in()
        self.assertTrue(fake.ended)
        self.assertEqual(bytes(img), radio.get_mmap().get_packed())

        mem = chirp_common.Memory(42)
        mem.freq = 146520000
        mem.name = "TEST"
        mem.tmode = "Tone"
        mem.rtone = 88.5
        radio.set_memory(mem)

        fake.ended = False
        radio.sync_out()
        self.assertTrue(fake.ended)
        self.assertEqual(radio.get_mmap().get_packed(), bytes(fake.mem))

        raw = bytes(fake.mem[41 * 32:42 * 32])
        self.assertEqual(b"\x00\x20\x65\x14", raw[0:4])   # 146.52000 BCD
        self.assertEqual(struct.pack("<H", 885), raw[10:12])
        self.assertEqual(b"TEST" + b"\xFF" * 8, raw[20:32])

    def test_wrong_model_rejected(self):
        fake = FakeRT950(self._image())
        orig = fake._process

        def process():
            if fake.inbuf[:1] == b"M":
                fake.inbuf = fake.inbuf[1:]
                fake.outbuf += b"RT-900".ljust(12, b"\x00")
            else:
                orig()
        fake._process = process
        radio = radtel_rt950pro.RT950Pro(fake)
        radio.status_fn = lambda s: None
        self.assertRaises(Exception, radio.sync_in)


class TestRT950ProSettings(unittest.TestCase):
    def setUp(self):
        from chirp import memmap
        self.radio = radtel_rt950pro.RT950Pro(None)
        self.radio._mmap = memmap.MemoryMapBytes(
            b"\xFF" * radtel_rt950pro.MEM_SIZE)
        self.radio.process_mmap()

    def _apply(self, changes):
        settings = self.radio.get_settings()
        for element in self.radio._walk(settings):
            if element.get_name() in changes:
                element.value = changes[element.get_name()]
        self.radio.set_settings(settings)
        return self.radio.get_mmap().get_packed()

    def test_unchanged_settings_preserve_bytes(self):
        before = self.radio.get_mmap().get_packed()
        self.radio.set_settings(self.radio.get_settings())
        self.assertEqual(before, self.radio.get_mmap().get_packed())

    def test_settings_encoding(self):
        img = self._apply({
            "settings1.sql": "Level 3",
            "settings1.workmodeb": "VFO Mode",
            "settings2.key0l": "Spectrum",
            "settings3.key5l": "Roger",
            "settings3.scanlow": 144,
            "settings3.scanhigh": 148,
            "dtmf.curid": "123",
            "dtmfcodes/1.code": "A*#",
            "zones/0.name": "HOME",
        })
        self.assertEqual(0xF3, img[0x9000])           # sql, top nibble kept
        self.assertEqual(0xF3, img[0x901A])           # workmode B bits 3-2
        self.assertEqual(0xE4, img[0x903B])           # key0 long = 4
        self.assertEqual(0xF5, img[0x9040])           # key5 long = 21
        self.assertEqual(b"\x90\x00\x94\x00", img[0x9049:0x904D])
        self.assertEqual(b"\x01\x02\x03\xFF\xFF", img[0xA000:0xA005])
        self.assertEqual(b"\x0A\x0E\x0F\xFF\xFF\xFF", img[0xA030:0xA036])
        self.assertEqual(b"HOME" + b"\x00" * 8, img[0xC000:0xC00C])

    def test_vfo_encoding(self):
        img = self._apply({
            "vfo/1.freq": "145.525",
            "vfo/1.offset": "0.6",
            "vfo/1.sftd": "-",
            "vfo/1.rxtone": "88.5 Hz",
            "vfo/1.txtone": "D023I",
            "vfo/1.step": "25.0 kHz",
        })
        base = 0x8020
        self.assertEqual(bytes([1, 4, 5, 5, 2, 5, 0, 0]),
                         img[base:base + 8])
        self.assertEqual(struct.pack("<HH", 885, 106),
                         img[base + 8:base + 12])
        self.assertEqual(0xE0, img[base + 14] & 0xF0)  # sftd = 2
        self.assertEqual(0xF7, img[base + 19])         # step index 7
        self.assertEqual(bytes([0, 0, 0, 6, 0, 0, 0]),
                         img[base + 20:base + 27])

        settings = self.radio.get_settings()
        values = {e.get_name(): str(e.value)
                  for e in self.radio._walk(settings)}
        self.assertEqual("145.525000", values["vfo/1.freq"])
        self.assertEqual("D023I", values["vfo/1.txtone"])


class TestRT950ProEncoding(unittest.TestCase):
    def test_tones(self):
        self.assertEqual(("Tone", 67.0, None),
                         radtel_rt950pro._decode_tone(670))
        self.assertEqual(("DTCS", 23, "N"),
                         radtel_rt950pro._decode_tone(1))
        self.assertEqual(("DTCS", 754, "R"),
                         radtel_rt950pro._decode_tone(210))
        for code in radtel_rt950pro.DTCS_CODES:
            for pol in "NR":
                val = radtel_rt950pro._encode_tone("DTCS", code, pol)
                self.assertEqual(("DTCS", code, pol),
                                 radtel_rt950pro._decode_tone(val))
