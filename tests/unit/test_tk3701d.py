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
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Tests for the bounded TK-3701D driver; no serial device is opened."""

from pathlib import Path
import tempfile
import unittest

from chirp import chirp_common, directory, errors
from chirp.drivers import tk3701d


IMAGE = (Path(__file__).resolve().parents[1] / "images"
         / "Kenwood_TK-3701D.img")


class TK3701DTest(unittest.TestCase):
    def setUp(self):
        self.radio = tk3701d.TK3701DRadio(str(IMAGE))

    def test_des_reference_vector(self):
        key = bytes.fromhex("133457799BBCDFF1")
        plain = bytes.fromhex("0123456789ABCDEF")
        encrypted = bytes.fromhex("85E813540F0AB405")
        cipher = tk3701d._DES(key)
        self.assertEqual(cipher.encrypt(plain), encrypted)
        self.assertEqual(cipher.decrypt(encrypted), plain)

    def test_synthetic_image_upload_is_blocked(self):
        self.assertTrue(self.radio.metadata["synthetic_test_image"])
        self.assertEqual(b"SYNTHETIC-TEST!!",
                         self.radio.get_mmap()[0x1ff80:0x1ff90])
        # No pipe whatsoever: the image must be rejected before any I/O.
        self.radio.status_fn = lambda status: None
        with self.assertRaisesRegex(errors.RadioError, "last flash block"):
            self.radio.sync_out()

    def test_noop_memories_and_settings(self):
        before = self.radio.get_mmap().get_packed()
        for number in range(1, 49):
            memory = self.radio.get_memory(number)
            self.assertFalse(memory.empty)
            self.assertFalse(self.radio.validate_memory(memory))
            self.radio.set_memory(chirp_common.FrozenMemory(memory))
        self.radio.set_settings(self.radio.get_settings())
        self.assertEqual(before, self.radio.get_mmap().get_packed())

    def test_zone_views_share_image(self):
        zones = self.radio.get_sub_devices()
        self.assertEqual(3, len(zones))
        self.assertEqual(3, len({directory.radio_class_id(type(z))
                                 for z in zones}))
        for zone in zones:
            self.assertIs(self.radio.get_mmap(), zone.get_mmap())
            self.assertEqual((1, 16), zone.get_features().memory_bounds)
        before = self.radio.get_memory(17)
        mem = zones[1].get_memory(1)
        mem.skip = "S" if mem.skip != "S" else ""
        zones[1].set_memory(mem)
        self.assertNotEqual(before.skip, self.radio.get_memory(17).skip)
        self.assertEqual(mem.skip, self.radio.get_memory(17).skip)

    def test_image_metadata_from_each_view(self):
        before = self.radio.get_mmap().get_packed()
        with tempfile.TemporaryDirectory() as tmp:
            for n, view in enumerate([self.radio] +
                                     self.radio.get_sub_devices()):
                path = str(Path(tmp) / ("%d.img" % n))
                view.save_mmap(path)
                reopened = directory.get_radio_by_image(path)
                self.assertIs(type(reopened), tk3701d.TK3701DRadio)
                self.assertEqual(before, reopened.get_mmap().get_packed())
                self.assertTrue(reopened.metadata["synthetic_test_image"])

    def test_scan_edit_does_not_change_other_channels(self):
        for zone in self.radio.get_sub_devices():
            for n in range(1, 17):
                original = [zone.get_memory(i).skip for i in range(1, 17)]
                mem = zone.get_memory(n)
                mem.skip = "" if mem.skip else "S"
                zone.set_memory(mem)
                expected = list(original)
                expected[n - 1] = mem.skip
                self.assertEqual(expected,
                                 [zone.get_memory(i).skip
                                  for i in range(1, 17)])

    def test_no_delete(self):
        before = self.radio.get_mmap().get_packed()
        with self.assertRaises(errors.RadioError):
            self.radio.erase_memory(1)
        self.assertEqual(before, self.radio.get_mmap().get_packed())
