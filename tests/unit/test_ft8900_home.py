# Copyright 2026 CHIRP contributors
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

from pathlib import Path
import tempfile

from chirp import chirp_common, errors
from chirp.drivers import ft7800
from tests.unit import base


class TestFT8900Home(base.RadioTest):
    VENDOR_MODEL = "Yaesu_FT-8900"

    def setUp(self):
        super().setUp()
        self.data = bytearray(self.radio.get_mmap().get_packed())

    def test_home_locations(self):
        self.assertEqual((1, 799), self.rf.memory_bounds)
        slots = {"HOME 29": 0x208, "HOME 50": 0x218, "HOME 144": 0x228,
                 "HOME 350": 0x248, "HOME 430": 0x258, "HOME 850": 0x268}
        self.assertEqual(list(slots), self.rf.valid_special_chans)
        for name, pos in slots.items():
            mem = self.radio.get_memory(name)
            self.assertFalse(mem.empty)
            by_number = self.radio.get_memory(mem.number)
            self.assertEqual(name, by_number.extd_number)
            self.assertEqual(int(name.split()[1]) * 1000000, mem.freq)
            self.radio.set_memory(mem)
            self.assertEqual(self.data, self.radio.get_mmap().get_packed())
            mem.freq += 5000
            self.radio.set_memory(mem)
            self.data[pos + 1] += 0x80
            self.assertEqual(self.data, self.radio.get_mmap().get_packed())
            self.assertEqual(mem.freq, self.radio.get_memory(name).freq)

    def test_home_split(self):
        # FTB8900 HOME 144, +1 MHz to split TX 146.525 MHz. The inactive
        # offset in the name, power, clock and channel flags stay put.
        self.data[0x228:0x238] = bytes.fromhex(
            "13 81 45 52 37 00 00 00 02 83 11 18 16 4e 42 24")
        self.radio.get_mmap()[0x228] = bytes(self.data[0x228:0x238])
        mem = self.radio.get_memory("HOME 144")
        self.assertEqual(("+", 1000000), (mem.duplex, mem.offset))
        self.assertEqual((71.9, 31, "DTCS"), (mem.rtone, mem.dtcs, mem.tmode))
        mem.duplex, mem.offset = "split", 146525000
        self.radio.set_memory(mem)
        self.data[0x228] = 0x14
        self.data[0x22D:0x230] = bytes.fromhex("81 46 52")
        self.assertEqual(self.data, self.radio.get_mmap().get_packed())
        self.assertEqual(146525000, self.radio.get_memory(mem.number).offset)

    def test_home_split_to_simplex(self):
        mem = self.radio.get_memory("HOME 144")
        self.assertEqual(600000, mem.offset)
        mem.freq = 145525000
        mem.duplex, mem.offset = "split", 146525000
        self.radio.set_memory(mem)

        # The editor changes only duplex when selecting simplex.
        mem = self.radio.get_memory("HOME 144")
        self.assertEqual(146525000, mem.offset)
        mem.duplex = ""
        self.radio.set_memory(mem)
        self.data[0x229:0x22C] = bytes.fromhex("81 45 52")
        self.assertEqual(self.data, self.radio.get_mmap().get_packed())
        saved = self.radio.get_memory("HOME 144")
        self.assertEqual(("", 600000), (saved.duplex, saved.offset))

    def test_home_split_to_repeater(self):
        for duplex in ("+", "-"):
            mem = self.radio.get_memory("HOME 144")
            mem.freq = 145525000
            mem.duplex, mem.offset = "split", 146525000
            self.radio.set_memory(mem)
            mem = self.radio.get_memory("HOME 144")
            mem.duplex, mem.offset = duplex, 600000
            self.radio.set_memory(mem)
            self.assertEqual(bytes(3), self.radio.get_mmap()[0x22D:0x230])
            saved = self.radio.get_memory("HOME 144")
            self.assertEqual((duplex, 600000), (saved.duplex, saved.offset))

    def test_home_simplex_tone_edit(self):
        # Nonzero bytes in the split field of simplex HOME records (#12489).
        for band, pos, raw in (("29", 0x208, "000010"),
                               ("50", 0x218, "000100"),
                               ("144", 0x228, "000060"),
                               ("430", 0x258, "000500"),
                               ("850", 0x268, "002500")):
            self.data[pos + 5:pos + 8] = bytes.fromhex(raw)
            self.radio.get_mmap()[pos + 5] = bytes.fromhex(raw)
            mem = self.radio.get_memory("HOME " + band)
            self.radio.set_memory(mem)
            self.assertEqual(self.data, self.radio.get_mmap().get_packed())
            mem.rtone = 88.5
            self.radio.set_memory(mem)
            self.data[pos + 8] = 8
            self.assertEqual(self.data, self.radio.get_mmap().get_packed())

    def test_home_names(self):
        # FTB8900 name and display are independent operations.
        for name, pos, digit in (("HOME 350", 0x248, 3),
                                 ("HOME 850", 0x268, 8)):
            mem = self.radio.get_memory(name)
            mem.name = "HOME%d5" % digit
            self.radio.set_memory(mem)
            self.data[pos + 9:pos + 16] = bytes(
                [0x80, 0x11, 0x18, 0x16, 0x0E, digit, 5])
            self.assertEqual(self.data, self.radio.get_mmap().get_packed())
        mem = self.radio.get_memory("HOME 350")
        mem.extra["nameused"].value = True
        self.radio.set_memory(mem)
        self.data[0x24C] = 0x20
        self.assertEqual(self.data, self.radio.get_mmap().get_packed())

    def test_home_frequency_round_trip(self):
        # HOME 144 readback RX field only, 145.525 to 145.5375 MHz.
        self.data[0x229:0x22C] = bytes.fromhex("81 45 52")
        self.radio.get_mmap()[0x229] = bytes(self.data[0x229:0x22C])
        mem = self.radio.get_memory("HOME 144")
        self.assertEqual(145525000, mem.freq)
        mem.freq = 145537500
        self.radio.set_memory(mem)
        self.data[0x229:0x22C] = bytes.fromhex("c1 45 53")
        self.assertEqual(self.data, self.radio.get_mmap().get_packed())
        self.radio.update_checksums()
        self.data[-1] = sum(self.data[:-1]) % 256
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "home.img")
            self.radio.save(path)
            reopened = ft7800.FT8900Radio(path)
            self.assertEqual(self.data, reopened.get_mmap().get_packed())
            self.assertEqual(mem.freq, reopened.get_memory("HOME 144").freq)

    def test_packed_offset_and_flags(self):
        # The name shares storage with a 50 kHz offset and two opaque flags.
        self.data[0x258:0x268] = bytes.fromhex(
            "98 04 30 00 1c 81 46 52 cc 00 80 40 00 00 00 00")
        self.radio.get_mmap()[0x258] = bytes(self.data[0x258:0x268])
        mem = self.radio.get_memory("HOME 430")
        mem.name, mem.mode = "ABCDEF", "NFM"
        mem.duplex, mem.offset = "+", 1600000
        mem.tmode, mem.rtone, mem.dtcs = "DTCS", 71.9, 31
        self.radio.set_memory(mem)
        self.data[0x258:0x268] = bytes.fromhex(
            "9b 04 30 00 5f 81 46 52 c2 83 8a 4b 0c 8d 0e 0f")
        self.assertEqual(self.data, self.radio.get_mmap().get_packed())
        saved = self.radio.get_memory("HOME 430")
        self.assertEqual(("ABCDEF", 1600000), (saved.name, saved.offset))

    def test_invalid_home(self):
        for field, value in (("freq", 430000000), ("mode", "AM"),
                             ("offset", 12500), ("name", "TOOLONG")):
            mem = self.radio.get_memory("HOME 144")
            mem.duplex = "+"
            setattr(mem, field, value)
            self.assertTrue(any(isinstance(m, chirp_common.ValidationError)
                                for m in self.radio.validate_memory(mem)))
            with self.assertRaises(errors.RadioError):
                self.radio.set_memory(mem)
        mem = self.radio.get_memory("HOME 144")
        mem.immutable = []
        mem.number = 1
        with self.assertRaises(errors.RadioError):
            self.radio.set_memory(mem)
        for key in ("HOME 220", 0, 1000, 1007):
            with self.assertRaises(errors.InvalidMemoryLocation):
                self.radio.get_memory(key)
        with self.assertRaises(errors.RadioError):
            self.radio.erase_memory("HOME 144")
        self.assertEqual(self.data, self.radio.get_mmap().get_packed())

    def test_bad_record(self):
        mem = self.radio.get_memory("HOME 144")
        for pos, bad in ((0x22B, 0xFA), (0x230, 0x3F), (0x228, 0x07)):
            self.radio.get_mmap()[pos] = bad
            before = self.radio.get_mmap().get_packed()
            with self.assertRaises(errors.RadioError):
                self.radio.set_memory(mem)
            self.assertEqual(before, self.radio.get_mmap().get_packed())
            self.radio.get_mmap()[pos] = self.data[pos]
