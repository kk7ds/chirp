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

"""AH008 offline tests. No radio, private image or vendor binary required."""

from pathlib import Path
import tempfile
import unittest

from chirp import directory, memmap
from chirp.drivers import ft7800
from chirp.settings import (
    InvalidValueError,
    RadioSetting,
    RadioSettingValueInteger,
)


IMAGE = Path(__file__).resolve().parents[1] / "images/Yaesu_FT-8900.img"
SAMPLE = IMAGE.read_bytes()[:14793]


def checksum(data):
    return bytes(data[:-1]) + bytes([sum(data[:-1]) & 255])


def radio(data=SAMPLE):
    return ft7800.FT8900Radio(memmap.MemoryMapBytes(bytes(data)))


def apply(device, **changes):
    tree = device.get_settings()
    leaves = {item.get_name(): item for item in tree.walk()}
    for key, value in changes.items():
        leaves[key].value = value
    device.set_settings(tree)
    return device.get_mmap().get_packed()


def inject(name, code):
    value = RadioSettingValueInteger(0, 0xFFFF, int(code == 0))
    setting = RadioSetting(name, name, value)
    setting.value = code
    return setting


class FT8900Test(unittest.TestCase):
    def test_registered_driver_and_geometry(self):
        r = directory.get_radio_by_image(str(IMAGE))
        self.assertIsInstance(r, ft7800.FT8900Radio)
        rf = r.get_features()
        self.assertEqual((1, 799), rf.memory_bounds)
        self.assertTrue(rf.has_settings)
        self.assertFalse(rf.has_bank)
        self.assertEqual(0x708, r._memobj.memory[0].get_offset())
        self.assertEqual(0x38E8, r._memobj.memory[798].get_offset())
        self.assertEqual(0x39C8, r._memobj.checksum.get_offset())
        tree = r.get_settings()
        names = [s.get_name() for s in tree.walk()]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(48, sum(n.endswith("_step") for n in names))
        self.assertFalse(any("_vfo3_" in n for n in names))
        for i, row in enumerate((0, 1, 2, 4, 5, 6)):
            self.assertIn("home_record%d_freq" % row, names)
            self.assertEqual(
                0x208 + row * 16, r._stored_record("home", row).get_offset()
            )
        for i in range(10):
            self.assertEqual(
                0x38F8 + i * 16, r._stored_record("pms", i).get_offset()
            )
        r.set_settings(tree)
        self.assertEqual(SAMPLE, r.get_mmap().get_packed())

    def test_ftb_native_differentials(self):
        # FTB8900 1.5.2, rig 81. Each tuple is a separate matched edit.
        # Native .89r offsets and observed values, independent of the driver.
        # Global menu-Apply normalization excluded by matched control save.
        vectors = (
            (
                "hm1_left_mode",
                "Memory",
                [(0x620, 0x21, 0x23), (0x63A, 0x3B, 0x33)],
            ),
            (
                "hm1_left_mode",
                "VFO",
                [(0x620, 0x23, 0x21), (0x63A, 0x33, 0x3B)],
            ),
            ("hm1_left_mode", "HOME", [(0x620, 0x21, 0x20)]),
            ("hm1_right_mode", "HOME", [(0x622, 0x23, 0x22)]),
            (
                "hm1_right_mode",
                "Memory",
                [(0x622, 0x22, 0x21), (0x63C, 0x3D, 0x35)],
            ),
            (
                "hm1_right_mode",
                "Memory",
                [(0x622, 0x23, 0x21), (0x63C, 0x3D, 0x35)],
            ),
            (
                "hm1_right_mode",
                "VFO",
                [(0x622, 0x21, 0x23), (0x63C, 0x35, 0x3D)],
            ),
            ("hm1_active_side", "Left", [(0x636, 7, 0x87)]),
            ("hm2_active_side", "Left", [(0x7B6, 0x87, 7)]),
            ("hm1_right_band", "2 m", [(0x632, 0x36, 0x31)]),
            ("hm1_left_band", "350 MHz (stored)", [(0x630, 0x33, 0x35)]),
            ("hm1_left_scan_mode", "MSM", [(0x63A, 0x3B, 0x39)]),
            ("hm1_right_scan_mode", "MSM", [(0x63C, 0x3D, 0x3F)]),
            ("hm1_vfo0_step", "12.5 kHz", [(0x516, 0x17, 0x15)]),
            ("hm1_vfo0_clock_shift", "On", [(0x508, 0x49, 0x59)]),
            ("hm1_ars", "Off", [(0x636, 7, 0x27)]),
            ("hm2_ars", "Off", [(0x7B6, 0x87, 0xA7)]),
            ("arts_beep", "ALWAYS", [(0x78, 0x19, 0x99)]),
            ("arts_cwid_tx", "TX ON", [(0x76, 0x76, 0xF6)]),
        )
        for field, selected, changes in vectors:
            with self.subTest(field=field, selection=selected):
                before, after = bytearray(SAMPLE), bytearray(SAMPLE)
                for pos, original, edited in changes:
                    key = (pos + 1) & 255
                    before[8 + pos // 2] = original ^ key
                    after[8 + pos // 2] = edited ^ key
                self.assertEqual(
                    checksum(after),
                    apply(radio(checksum(before)), **{field: selected}),
                )

    def test_all_twelve_mode_and_scan_cells(self):
        for old, new in ((0, 1), (1, 2), (2, 0), (0, 2), (2, 1), (1, 0)):
            data = bytearray(SAMPLE)
            edits = {}
            for n in range(6):
                for i, side in enumerate(("left", "right")):
                    pos = 0x318 + 0xC0 * n + i
                    data[pos] = 0xA4 | old
                    data[pos + 13] = 0x51 | (8 if old == 2 else 0)
                    prefix = "hm%d_%s_" % (n + 1, side)
                    edits[prefix + "mode"] = ("VFO", "HOME", "Memory")[new]
                    edits[prefix + "scan_mode"] = "MSM"
            result = apply(radio(checksum(data)), **edits)
            for n in range(6):
                for side in range(2):
                    pos = 0x318 + 0xC0 * n + side
                    data[pos] = 0xA4 | new
                    data[pos + 13] = 0x53 | (8 if new == 2 else 0)
            self.assertEqual(checksum(data), result)

    def test_dual_vfo_save_reopen(self):
        data = bytearray(SAMPLE)
        data[0x3D8:0x3DA] = b"\x02\x02"
        data[0x3E5:0x3E7] = b"\x08\x0a"
        data[0x353] = 0xA2
        data[0x3C3] = 0x48
        edits = dict(
            hm2_left_mode="VFO",
            hm2_right_mode="VFO",
            hm2_left_band="10 m",
            hm2_right_band="2 m",
            hm2_vfo0_mode="FM",
            hm2_vfo0_freq=29.600,
            hm2_vfo0_step="5 kHz",
            hm2_vfo7_mode="FM",
            hm2_vfo7_freq=145.525,
            hm2_vfo7_step="12.5 kHz",
        )
        r = radio(checksum(data))
        actual = apply(r, **edits)
        data[0x349:0x34C] = bytes.fromhex("00 29 60")
        data[0x34C] &= 0x3F
        data[0x353] = 0xA0
        data[0x3B9:0x3BC] = bytes.fromhex("81 45 52")
        data[0x3C3] = 0x4A
        data[0x3D8:0x3DA] = b"\x00\x00"
        data[0x3E0:0x3E2] = b"\x00\x02"
        data[0x3E5:0x3E7] = b"\x00\x02"
        self.assertEqual(checksum(data), actual)
        r.check_checksums()
        with tempfile.TemporaryDirectory() as folder:
            name = str(Path(folder) / "reopen.img")
            r.save(name)
            reopened = directory.get_radio_by_image(name)
            self.assertEqual(actual, reopened.get_mmap().get_packed())
            fields = {e.get_name(): e for e in reopened.get_settings().walk()}
            for k, v in edits.items():
                self.assertEqual(v, fields[k].value.get_value())
            for side, expected in (
                ("left", "29.6000 MHz  FM  5 kHz"),
                ("right", "145.5250 MHz  FM  12.5 kHz"),
            ):
                summary = fields["hm2_%s_stored_vfo" % side].value
                self.assertEqual(expected, str(summary))
                self.assertFalse(summary.get_mutable())
            clone = str(Path(folder) / "noop.img")
            reopened.save(clone)
            self.assertEqual(Path(name).read_bytes(), Path(clone).read_bytes())

    def test_atomic_rejection_and_opaque_flags(self):
        for mode, flags in ((0, 0x80), (2, 0x88), (3, 0), (0, 8), (2, 0)):
            data = bytearray(SAMPLE)
            data[0x3D8], data[0x3E5] = mode, flags
            r = radio(data)
            field = r.get_settings()["hyper2"]["hm2_left_mode"]
            self.assertFalse(field.value.get_mutable())
            with self.assertRaises(InvalidValueError):
                r.set_settings(
                    [inject("hm2_ars", 0), inject("hm2_left_mode", 1)]
                )
            self.assertEqual(bytes(data), r.get_mmap().get_packed())
        for invalid in (
            ("hm1_right_band", 0),
            ("hm1_left_mode", 3),
            ("hm2_vfo3_step", 1),
            ("hm3_packet_band", 3),
            ("hm6_right_channel", 800),
            ("inet_digit", 1),
        ):
            r = radio()
            with self.assertRaises(InvalidValueError):
                r.set_settings([inject("hm1_left_mode", 1), inject(*invalid)])
            self.assertEqual(SAMPLE, r.get_mmap().get_packed())

    def test_settings_share_bytes(self):
        data = bytearray(SAMPLE)
        data[0x3A:0x47] = bytes.fromhex(
            "00 06 CC D0 21 22 23 00 10 24 54 20 E0"
        )
        # Give P1 a supported code with nonzero reserved upper bits.
        data[0x3D] = 0xDA
        r = radio(data)
        actual = apply(
            r,
            apo="12.0 h",
            tot="30 min",
            lockt="Both",
            inet_mode="INT.MEM",
            inet_digit="CODE E",
            inet_memory="d-16",
            prog_p1="TCALL",
            dimmer="DIM 3",
            arts_cwid_tx="TX ON",
            hyper_write_policy="Auto",
            scan_resume="BUSY",
            lock="On",
            dtmf_speed="100 ms",
            key_mode="KEY 2",
            beep="BEP.ON",
            arts_beep="ALWAYS",
            dtmf_delay="1000 ms",
            mute="TX/RX",
            dcs_polarity="TX R",
            speaker_left="EXT",
            speaker_right="INT",
            mic="MH-48",
            sql_left="S-5",
            sql_right="S-9",
        )
        data[0x3A:0x47] = bytes.fromhex(
            "18 1E EF E5 21 22 23 84 EF FF FE BC F9"
        )
        self.assertEqual(checksum(data), actual)
        # Replacing a low nibble must clear its previous value, not OR it.
        data[0x41] = 0x81
        data[0x42] = 0xE0
        self.assertEqual(
            checksum(data), apply(r, sql_left="S-2", inet_memory="d-1")
        )

    def test_no_overlaps_and_all_global_choices(self):
        masks = {}
        for key, (address, mask, _, choices) in ft7800.MENU_8900.items():
            self.assertEqual(0, masks.get(address, 0) & mask, key)
            masks[address] = masks.get(address, 0) | mask
            self.assertEqual(len(choices), len(set(dict(choices).values())))
            for label, code in choices:
                self.assertFalse(code & ~mask)
                raw = memmap.MemoryMapBytes(bytes(0x47))
                raw[address] = (~mask & 255) | choices[0][1]
                v = ft7800._choice(choices, choices[0][1])
                field = RadioSetting(key, label, v)
                field.value = label
                ft7800._set_menu(raw, key, field.value)
                self.assertEqual((~mask & 255) | code, raw[address][0])

    def test_hyper_menu_and_reserved_rows(self):
        expected = bytearray(SAMPLE)
        changes = {}
        for slot in range(6):
            prefix = "hm%d_" % (slot + 1)
            for key, val in dict(
                active_side="Left",
                packet_speed="9600 bps",
                sub_display="OFF",
                ars="Off",
                auto_am="Off",
                tracking="On",
                packet_band="L-FIX",
                band_edge="BND.OFF",
            ).items():
                changes[prefix + key] = val
            offset = 0x323 + 192 * slot
            expected[offset] = 0xCF
            expected[offset + 1] = (expected[offset + 1] & 0xFC) | 2
            for row in (0, 1, 2, 4, 5, 6, 7, 8):
                changes[prefix + "vfo%d_clock_shift" % row] = "On"
                expected[0x28C + 192 * slot + 16 * row] |= 0x10
        self.assertEqual(checksum(expected), apply(radio(), **changes))
        # HM6 OFF must not touch HM3, even though FTB misdirects the store.
        expected = bytearray(SAMPLE)
        expected[0x6E3] |= 3
        self.assertEqual(
            checksum(expected), apply(radio(), hm6_sub_display="OFF")
        )

    def test_home_pms_dtmf(self):
        expected = bytearray(SAMPLE)
        expected[0x108:0x118] = bytes(range(16))
        r = radio(expected)
        result = apply(
            r,
            home_record2_freq=145.65,
            dtmf_memory1="0EF",
            pms_pair1_lower_freq=145.1,
            pms_pair1_upper_freq=145.7,
        )
        expected[0x229:0x22C] = bytes.fromhex("01 45 65")
        expected[0x108:0x10C] = bytes.fromhex("00 0e 0f ff")
        for idx, freq in enumerate(("014510", "014570")):
            pos = 0x38F8 + 16 * idx
            expected[pos] |= 0x90
            expected[pos + 1:pos + 4] = bytes.fromhex(freq)
        self.assertEqual(checksum(expected), result)
        with self.assertRaises(InvalidValueError):
            apply(r, hm2_left_mode="HOME", pms_pair1_lower_freq=145.8)
        self.assertEqual(result, r.get_mmap().get_packed())

    def test_cwid_correlated_copies_only(self):
        data = bytearray(SAMPLE)
        data[0xE8:0xEE] = b"\xff" * 6
        data[0xF1:0xF7] = b"A" * 6
        r = radio(data)
        for text, codes in (("TEST12", "1D0E1C1D0102"), ("A", "0a"), ("", "")):
            data[0xE8:0xEE] = bytes.fromhex(codes).ljust(6, b"\xff")
            data[0xF1:0xF7] = bytes.fromhex(codes).ljust(6, b"A")
            self.assertEqual(checksum(data), apply(r, arts_cwid_text=text))
        data[0xF1] = 0x24
        r = radio(data)
        s = r.get_settings()["arts_cwid"]["arts_cwid_text"]
        self.assertFalse(s.value.get_mutable())

    def test_unknown_codes_and_context_rejected_atomically(self):
        data = bytearray(SAMPLE)
        data[0x45] |= 7
        data[0x108] = 0x10
        data[0x353] |= 7
        data[0x3E1] = 6
        r = radio(data)
        fields = {e.get_name(): e.value for e in r.get_settings().walk()}
        for name in (
            "dtmf_delay",
            "dtmf_memory1",
            "hm2_vfo0_step",
            "hm2_right_band",
        ):
            self.assertFalse(fields[name].get_mutable())
            with self.assertRaises(InvalidValueError):
                r.set_settings([inject("hm1_left_mode", 1), inject(name, 0)])
            self.assertEqual(bytes(data), r.get_mmap().get_packed())
        with self.assertRaises(InvalidValueError):
            apply(r, hm1_tracking="On", hm1_left_mode="HOME")
        self.assertEqual(bytes(data), r.get_mmap().get_packed())

    def test_ordinary_edit_retains_hyper_and_pointer_boundaries(self):
        r = radio()
        result = apply(r, hm2_left_mode="HOME", hm2_right_mode="Memory")
        item = r.get_memory(1)
        item.name = "TEST1"
        r.set_memory(item)
        self.assertEqual("TEST1", r.get_memory(1).name)
        actual = r.get_mmap().get_packed()
        self.assertEqual(result[:0x708], actual[:0x708])
        self.assertEqual(result[0x718:-1], actual[0x718:-1])
        data = bytearray(actual)
        data[0x38E8:0x38F8] = data[0x708:0x718]
        r = radio(data)
        r.set_settings([inject("hm2_left_channel", 799)])
        data[0x3DC:0x3DE] = b"\x1e\x03"
        self.assertEqual(checksum(data), r.get_mmap().get_packed())
