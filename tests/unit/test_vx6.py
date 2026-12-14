# Copyright 2026 CHIRP Team
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import os
import tempfile
import unittest

from chirp import chirp_common, directory, memmap
from chirp.drivers import vx6


class TestVX6FrequencyAdjustment(unittest.TestCase):

    def setUp(self):
        self.radio = vx6.VX6Radio(None)
        self.radio._mmap = memmap.MemoryMapBytes(
            b"\x00" * self.radio._memsize)
        self.radio.process_mmap()

    def _set_frequency(self, number, freq):
        mem = chirp_common.Memory()
        mem.number = number
        mem.freq = freq
        self.radio.set_memory(mem)
        return self.radio._memobj.memory[number - 1]

    def test_500_hz_frequency_adjustment(self):
        entry = self._set_frequency(1, 409837500)

        self.assertEqual(5, int(entry.freq_adjust))
        self.assertEqual(409837500, self.radio.get_memory(1).freq)

    def test_frequency_without_adjustment(self):
        entry = self._set_frequency(1, 409837000)

        self.assertEqual(0, int(entry.freq_adjust))
        self.assertEqual(409837000, self.radio.get_memory(1).freq)

    def test_split_tx_frequency_adjustment(self):
        mem = chirp_common.Memory()
        mem.number = 1
        mem.freq = 145000000
        mem.duplex = "split"
        mem.offset = 145012500
        mem.tuning_step = 12.5
        self.radio.set_memory(mem)

        entry = self.radio._memobj.memory[0]
        self.assertEqual(5, int(entry.freq_adjust))

        mem = self.radio.get_memory(1)
        self.assertEqual(145000000, mem.freq)
        self.assertEqual("split", mem.duplex)
        self.assertEqual(145012500, mem.offset)

    def test_split_rx_frequency_adjustment(self):
        mem = chirp_common.Memory()
        mem.number = 1
        mem.freq = 145012500
        mem.duplex = "split"
        mem.offset = 145000000
        mem.tuning_step = 12.5
        self.radio.set_memory(mem)

        entry = self.radio._memobj.memory[0]
        self.assertEqual(5, int(entry.freq_adjust))

        mem = self.radio.get_memory(1)
        self.assertEqual(145012500, mem.freq)
        self.assertEqual("split", mem.duplex)
        self.assertEqual(145000000, mem.offset)

    def test_ignores_adjustment_off_the_12_5_khz_grid(self):
        radio = vx6.VX6Radio('tests/images/Yaesu_VX-6.img')
        mem = radio.get_memory(7)

        self.assertFalse(radio.get_features().has_nostep_tuning)
        self.assertEqual(443000000, mem.freq)

    def test_vx6_commander_file_round_trip(self):
        self.radio._mmap.set(0, b"AH021")
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "radio.vx6")
            self.radio.save_mmap(path)

            with open(path, "rb") as image_file:
                data = image_file.read()

            self.assertEqual(self.radio._memsize, len(data))
            self.assertNotIn(vx6.VX6Radio.MAGIC, data)

            loaded_radio = directory.get_radio_by_image(path)
            self.assertIsInstance(loaded_radio, vx6.VX6Radio)
