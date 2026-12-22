# Distributed under the GNU General Public License, version 3 or later.
# See https://www.gnu.org/licenses/.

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

    def test_analog_table_tones_roundtrip(self):
        for zone in (self.radio.get_sub_devices()[0],
                     self.radio.get_sub_devices()[2]):
            features = zone.get_features()
            for mode, field, choices in (
                    ('TSQL', 'ctone', features.valid_tones),
                    ('DTCS', 'dtcs', features.valid_dtcs_codes)):
                self.assertTrue(choices)
                for value in choices:
                    memory = zone.get_memory(1)
                    memory.tmode = mode
                    setattr(memory, field, value)
                    self.assertFalse(zone.validate_memory(memory))
                    zone.set_memory(chirp_common.FrozenMemory(memory))
                    readback = zone.get_memory(1)
                    self.assertEqual(mode, readback.tmode)
                    self.assertEqual(value, getattr(readback, field))

    def test_immutable_field_edits_rejected(self):
        before = self.radio.get_mmap().get_packed()
        for number, field, value in ((1, 'name', 'INVALID'),
                                     (1, 'empty', True),
                                     (1, 'dtcs_polarity', 'RR'),
                                     (17, 'tmode', 'TSQL')):
            memory = self.radio.get_memory(number)
            self.assertIn(field, memory.immutable)
            # Even a caller bypassing Memory's immutable-field checks
            # must not be able to change these fields in the image.
            memory.immutable = []
            setattr(memory, field, value)
            self.assertTrue(self.radio.validate_memory(memory))
            with self.assertRaises(errors.RadioError):
                self.radio.set_memory(memory)
            self.assertEqual(before, self.radio.get_mmap().get_packed())

    def test_no_delete(self):
        before = self.radio.get_mmap().get_packed()
        with self.assertRaises(errors.RadioError):
            self.radio.erase_memory(1)
        self.assertEqual(before, self.radio.get_mmap().get_packed())
