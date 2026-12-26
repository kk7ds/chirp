import os
import struct
import unittest
from unittest import mock

from chirp import errors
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

    def test_download(self):
        self.radio.sync_in()
        self.assertEqual(self.image, self.radio.get_mmap().get_packed())

    def test_unchanged_upload(self):
        self.radio.sync_in()
        self.radio.sync_out()
        self.assertEqual([], self.changes())
        self.assertEqual(puxing_px888.UPLOAD_BLOCKS, self.pipe.written)

    def test_upload_channel(self):
        self.radio.sync_in()
        mem = self.radio.get_memory(2)
        mem.name = "TEST"
        self.radio.set_memory(mem)
        self.radio.sync_out()
        self.assertTrue(self.changes())
        self.assertTrue(all(40 <= i < 48 for i in self.changes()))

    def test_upload_setting(self):
        self.radio.sync_in()
        settings = self.radio.get_settings()
        for element in settings[0]:
            if element.get_name() == "settings.squelch":
                element.value = "3"
            elif element.get_name() == "pttid_code.0":
                element.value = "12A"
        self.radio.set_settings(settings)
        self.radio.sync_out()
        self.assertEqual(3, self.pipe.memory[0x0C41] & 0x0F)
        self.assertEqual(b"12A" + b"\xff" * 13,
                         bytes(self.pipe.memory[0x0C50:0x0C60]))

    def test_reapply_settings(self):
        """Encoding every stored value must give the radio's own bytes"""
        self.radio.sync_in()
        for group in self.radio.get_settings():
            for element in group:
                if element.has_apply_callback():
                    element.run_apply_callback()
        self.assertEqual(self.image, self.radio.get_mmap().get_packed())

    def test_2tone(self):
        self.radio.sync_in()
        settings = self.radio.get_settings()
        for group in settings:
            for element in group:
                if element.get_name() == "enc_tone.1.0":
                    element.value = "1000"
                elif element.get_name() == "dec_tone.7.1":
                    element.value = "1500"
        self.radio.set_settings(settings)
        self.radio.sync_out()
        memory = bytes(self.pipe.memory)
        self.assertEqual(struct.pack(">H", 10000), memory[0x0E04:0x0E06])
        self.assertEqual(struct.pack(">H", 112), memory[0x0F04:0x0F06])
        self.assertEqual(struct.pack(">H", 15000), memory[0x0EBA:0x0EBC])
        self.assertEqual(struct.pack(">H", 597), memory[0x0FBA:0x0FBC])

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
