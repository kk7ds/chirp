# Copyright 2026 赵昕 BG8ADW
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import struct

from chirp import chirp_common, errors
from chirp.drivers import br3, tdxone_tdq8a
from tests.unit import base


class TestBR3(base.RadioTest):
    VENDOR_MODEL = "Boristone_BR-3"

    def test_image_size(self):
        self.assertEqual(0x2000, len(self.radio.get_mmap().get_packed()))
        self.assertEqual((1, 128), self.radio.get_features().memory_bounds)

    def test_bands(self):
        # 66-88 MHz is broadcast FM receive only, so it is not a channel band
        self.assertEqual([(136000000, 174000000), (400000000, 480000000)],
                         self.radio.get_features().valid_bands)

    def test_used_channels(self):
        used = [n for n in range(1, 129)
                if not self.radio.get_memory(n).empty]
        self.assertEqual(112, len(used))
        self.assertEqual(1, used[0])
        # 78..93 are empty in this codeplug
        self.assertNotIn(78, used)
        self.assertNotIn(93, used)
        self.assertIn(94, used)

    def test_simplex_channel(self):
        mem = self.radio.get_memory(1)
        self.assertEqual(435587500, mem.freq)
        self.assertEqual("", mem.duplex)
        self.assertEqual(0, mem.offset)
        self.assertEqual("", mem.name)
        self.assertEqual("FM", mem.mode)
        self.assertEqual(self.radio.get_features().valid_power_levels[0],
                         mem.power)
        self.assertEqual("", mem.skip)
        self.assertEqual("", mem.tmode)

    def test_repeater_channel(self):
        mem = self.radio.get_memory(3)
        self.assertEqual(439587500, mem.freq)
        self.assertEqual("-", mem.duplex)
        self.assertEqual(8000000, mem.offset)
        self.assertEqual("TSQL", mem.tmode)
        self.assertEqual(88.5, mem.ctone)
        self.assertEqual(88.5, mem.rtone)

    def test_dcs_channel(self):
        # channel 94 carries DI032, channel 98 DN125 in the stock codeplug
        mem = self.radio.get_memory(94)
        self.assertEqual("DTCS", mem.tmode)
        self.assertEqual(32, mem.dtcs)
        self.assertEqual("RR", mem.dtcs_polarity)

        mem = self.radio.get_memory(98)
        self.assertEqual("DTCS", mem.tmode)
        self.assertEqual(125, mem.dtcs)
        self.assertEqual("NN", mem.dtcs_polarity)

    def test_bcl_flag(self):
        # channels 1 and 8 are the only ones with busy channel lockout off
        self.assertFalse(
            self.radio.get_memory(1).extra["bcl"].value.get_value())
        self.assertFalse(
            self.radio.get_memory(8).extra["bcl"].value.get_value())
        self.assertTrue(
            self.radio.get_memory(2).extra["bcl"].value.get_value())
        # the DTMF bit is shared with the TD-Q8A's QT/QT+DTMF list
        self.assertEqual(
            "QT+DTMF",
            self.radio.get_memory(2).extra["dtmf"].value.get_value())

    def test_validate_all(self):
        for number in range(1, 129):
            mem = self.radio.get_memory(number)
            if mem.empty:
                continue
            self.assertEqual([], self.radio.validate_memory(mem),
                             "channel %i" % number)

    def test_set_memory_round_trip(self):
        mem = chirp_common.Memory()
        mem.number = 120
        mem.freq = 439000000
        mem.duplex = "-"
        mem.offset = 5000000
        mem.tmode = "Tone"
        mem.rtone = 88.5
        mem.name = "BG8ADW"
        mem.mode = "NFM"
        mem.power = self.radio.get_features().valid_power_levels[1]
        mem.skip = "S"
        self.radio.set_memory(mem)

        ret = self.radio.get_memory(120)
        self.assertEqual(439000000, ret.freq)
        self.assertEqual("-", ret.duplex)
        self.assertEqual(5000000, ret.offset)
        self.assertEqual("Tone", ret.tmode)
        self.assertEqual(88.5, ret.rtone)
        self.assertEqual("BG8ADW", ret.name)
        self.assertEqual("NFM", ret.mode)
        self.assertEqual(self.radio.get_features().valid_power_levels[1],
                         ret.power)
        self.assertEqual("S", ret.skip)

    def test_set_dcs_memory(self):
        mem = self.radio.get_memory(2)
        mem.tmode = "DTCS"
        mem.dtcs = 754
        mem.dtcs_polarity = "NR"
        self.radio.set_memory(mem)

        raw = self.radio._memobj.memory[1]
        self.assertEqual(0x2800 | int("754", 8), int(raw.txtone))
        self.assertEqual(0xA800 | int("754", 8), int(raw.rxtone))

        back = self.radio.get_memory(2)
        self.assertEqual("DTCS", back.tmode)
        self.assertEqual(754, back.dtcs)
        self.assertEqual("NR", back.dtcs_polarity)

    def test_clear_channel(self):
        mem = chirp_common.Memory()
        mem.number = 121
        mem.empty = True
        self.radio.set_memory(mem)
        self.assertTrue(self.radio.get_memory(121).empty)
        raw = bytes(self.radio._memobj.memory[120].get_raw(asbytes=True))
        self.assertEqual(b"\xff" * 16, raw)

    def test_write_preserves_unknown_bits(self):
        mem = self.radio.get_memory(3)
        self.radio.set_memory(mem)
        raw = bytes(self.radio._memobj.memory[2].get_raw(asbytes=True))
        self.assertEqual(0xFF, raw[12])
        self.assertEqual(0xFF, raw[13])

    def test_ctcss_tone_word(self):
        # A CTCSS tone is stored as the plain frequency times ten and nothing
        # else: the stock codeplug keeps 88.5 Hz as 0x0375 and not one of its
        # 108 CTCSS words has bit 15 set. A stray 0x8000 there makes the radio
        # ignore the tone entirely, so pin the exact word.
        mem = chirp_common.Memory()
        mem.number = 120
        mem.freq = 43558750
        mem.duplex = ""
        mem.tmode = "TSQL"
        mem.ctone = 118.8
        mem.mode = "FM"
        self.radio.set_memory(mem)

        raw = bytes(self.radio._memobj.memory[119].get_raw(asbytes=True))
        self.assertEqual(0x04A4, int.from_bytes(raw[8:10], "little"))
        self.assertEqual(0x04A4, int.from_bytes(raw[10:12], "little"))

    def test_factory_image_round_trips_unchanged(self):
        # Reading a whole codeplug and writing it back unedited has to be a
        # no-op. This pins every tone word to the vendor encoding, which the
        # tone model's flag bits get wrong if left at a default.
        before = bytes(self.radio.get_mmap().get_packed())
        for number in range(1, 129):
            self.radio.set_memory(self.radio.get_memory(number))
        self.assertEqual(before, bytes(self.radio.get_mmap().get_packed()))

    def test_upload_ranges(self):
        for start, end in self.radio._ranges:
            self.assertEqual(0, start % 0x10)
            self.assertLessEqual(end, 0x2000)

    def test_clone_frames(self):
        # these are the exact frames the vendor CPS builds (see BR3_TD6格式.md)
        self.assertEqual(b"\x02PYNCRAM", tdxone_tdq8a.MSTRING_TDQ8A)
        self.assertEqual(b"R\x00\x10\x40",
                         tdxone_tdq8a._make_frame(b"R", 0x0010, 0x40))
        self.assertEqual(b"W\x0F\x80\x10",
                         tdxone_tdq8a._make_frame(b"W", 0x0F80, 0x10))
        self.assertEqual(0x40, br3.BoristoneBR3._recv_block_size)
        self.assertEqual(0x10, br3.BoristoneBR3._send_block_size)
        self.assertEqual(0x2000, br3.BoristoneBR3._mem_size)

    def test_silent_radio_is_an_error(self):
        radio = br3.BoristoneBR3(_SilentRadio())
        with self.assertRaises(errors.RadioError):
            radio._read_block(0x0000)

    def test_short_block_is_an_error(self):
        # A radio that stops in the middle of a block must not leave an image
        # behind that looks like a successful read.
        for data_len in (0, br3.BoristoneBR3._recv_block_size - 1):
            radio = br3.BoristoneBR3(_ShortBlockRadio(data_len))
            with self.assertRaises(errors.RadioError):
                radio._read_block(0x0000)


class _SilentRadio:
    """Answers nothing at all, like a radio that has gone to sleep."""

    timeout = 1.0

    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(bytes(data))

    def read(self, count):
        return b""

    def flush(self):
        pass


class _ShortBlockRadio(_SilentRadio):
    """Answers a block request with the header and a short data block."""

    def __init__(self, data_len):
        super().__init__()
        self.buf = bytearray()
        self.data_len = data_len

    def write(self, data):
        super().write(data)
        _cmd, addr, length = struct.unpack(">BHB", data)
        self.buf += struct.pack(">BHB", ord("W"), addr, length)
        self.buf += bytes(self.data_len)

    def read(self, count):
        out = bytes(self.buf[:count])
        del self.buf[:count]
        return out
