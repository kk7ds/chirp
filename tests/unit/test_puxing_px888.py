import os
import struct
import unittest
from unittest import mock

from chirp import chirp_common
from chirp import errors
from chirp import settings
from chirp.drivers import puxing_px888

IMAGE = os.path.join(os.path.dirname(__file__), "..", "images",
                     "Puxing_PX-888.img")


class FakeRadio:
    """Serial side of a PX-888, as observed on a real radio"""
    timeout = 1

    def __init__(self, memory, ident=b"X888A@H\x00"):
        self.memory = bytearray(memory)
        self.ident = ident
        self.ignore = 2
        self.refuse = None
        self.ended = False
        self.written = []
        self.out = b""

    def read(self, count):
        data, self.out = self.out[:count], self.out[count:]
        return data

    def write(self, data):
        if data == b"\x02PROGRA":
            if self.ignore:
                self.ignore -= 1
            else:
                self.out += b"\x06"
        elif data == b"M\x02":
            self.out += self.ident
            self.ended = False
        elif data == b"\x06":
            self.out += b"\x06"
        elif self.ended:
            self.out += b"\x00"
        else:
            cmd, addr, length = struct.unpack(">cHB", data[:4])
            if cmd == b"R":
                # Nothing is accepted after the last block has been read
                self.ended = addr == 0x0FF8
                self.out += b"W" + data[1:4] + \
                    bytes(self.memory[addr:addr + length])
            elif addr == self.refuse:
                self.out += b"\x00"
            else:
                self.written.append(addr)
                self.memory[addr:addr + length] = data[4:]
                self.out += b"\x06"


class TestPX888(unittest.TestCase):
    def setUp(self):
        with open(IMAGE, "rb") as f:
            self.image = f.read()[:puxing_px888.MEM_SIZE]
        self.pipe = FakeRadio(self.image)
        self.radio = puxing_px888.PuxingPX888Radio(self.pipe)
        self.radio.status_fn = lambda status: None
        patcher = mock.patch("time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def changes(self):
        return [i for i in range(len(self.image))
                if self.image[i] != self.pipe.memory[i]]

    def change_settings(self, **values):
        radio_settings = self.radio.get_settings()
        for setting in radio_settings.walk():
            if setting.get_name() in values:
                setting.value = values.pop(setting.get_name())
        self.assertEqual({}, values)
        self.radio.set_settings(radio_settings)

    def test_download(self):
        self.radio.sync_in()
        self.assertEqual(self.image, self.radio.get_mmap().get_packed())

    def test_unchanged_upload(self):
        self.radio.sync_in()
        self.radio.sync_out()
        self.assertEqual([], self.changes())
        self.assertLess(max(self.pipe.written), 0x0FC8)

    def test_upload_channel(self):
        self.radio.sync_in()
        mem = self.radio.get_memory(2)
        mem.name = "TEST"
        self.radio.set_memory(mem)
        self.radio.sync_out()
        self.assertTrue(self.changes())
        self.assertTrue(all(40 <= i < 48 for i in self.changes()))

    def test_tones(self):
        """Raw tones as written by the factory software"""
        self.radio.sync_in()
        for txtone, rxtone, raw in (
                (("Tone", 88.5, None), (None, None, None),
                 "ffff8508"),
                ((None, None, None), ("Tone", 100.0, None),
                 "0010ffff"),
                (("Tone", 254.1, None), ("Tone", 67.0, None),
                 "70064125"),
                (("DTCS", 23, "N"), ("DTCS", 754, "R"),
                 "54c72380"),
                (("DTCS", 23, "R"), ("DTCS", 754, "N"),
                 "548723c0")):
            mem = self.radio.get_memory(1)
            chirp_common.split_tone_decode(mem, txtone, rxtone)
            self.radio.set_memory(mem)
            self.assertEqual(bytes.fromhex(raw),
                             self.radio.get_mmap().get_packed()[8:12])
            again = self.radio.get_memory(1)
            for attr in ("tmode", "cross_mode", "dtcs_polarity"):
                self.assertEqual(getattr(mem, attr), getattr(again, attr))

    def test_upload_setting(self):
        self.radio.sync_in()
        self.change_settings(settings_squelch=3, **{"pttid[0]_code": "12A"})
        self.radio.sync_out()
        self.assertEqual(3, self.pipe.memory[0x0C41] & 0x0F)
        self.assertEqual(b"12A" + b"\xff" * 13,
                         bytes(self.pipe.memory[0x0C50:0x0C60]))

    def test_reapply_settings(self):
        """Encoding every stored value must give the radio's own bytes"""
        self.radio.sync_in()
        self.change_settings()
        self.assertEqual(self.image, self.radio.get_mmap().get_packed())

    def test_2tone(self):
        self.radio.sync_in()
        self.change_settings(**{"enc_tones[1]_freq[0]": "1000",
                                "enc_tones[0]_freq[1]": "",
                                "dec_tones[7]_freq[1]": "1500",
                                "dec_tones[0]_time[2]": "1.5"})
        self.radio.sync_out()
        memory = bytes(self.pipe.memory)
        for addr, value in ((0x0E04, 10000), (0x0F04, 112),
                            (0x0E02, 0xFFFF), (0x0F02, 0),
                            (0x0EBA, 15000), (0x0FBA, 597)):
            self.assertEqual(struct.pack(">H", value), memory[addr:addr + 2])
        self.assertEqual((15, 30), (memory[0x0E86], memory[0x0F86]))

    def test_bad_2tone(self):
        self.radio.sync_in()
        for value in ("99", ""):
            with self.assertRaises(settings.InvalidValueError):
                self.change_settings(**{"dec_tones[0]_freq[0]": value})

    def test_optional_signal(self):
        self.radio.sync_in()
        mem = self.radio.get_memory(1)
        for setting, value in (("opt_signal", "2-Tone"),
                               ("opt_encode", "12"), ("opt_decode", "3")):
            mem.extra[setting].value = value
        self.radio.set_memory(mem)
        raw = self.radio.get_mmap().get_packed()
        self.assertEqual(4, raw[12] & 7)
        self.assertEqual(b"\x0c\x03", raw[14:16])
        mem = self.radio.get_memory(1)
        self.assertEqual("12", str(mem.extra["opt_encode"].value))
        self.assertEqual("3", str(mem.extra["opt_decode"].value))

    def test_refused_write(self):
        self.radio.sync_in()
        self.pipe.refuse = 0x0100
        self.assertRaises(errors.RadioError, self.radio.sync_out)

    def test_wrong_radio(self):
        self.pipe.ident = b"PX777\x00\x00\x00"
        self.assertRaises(errors.RadioError, self.radio.sync_in)
