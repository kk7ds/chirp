# Copyright 2026 赵昕 BG8ADW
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

"""Unit tests for the Dondji (叮咚鸡) UV-K5/K6 driver.

No radio or serial port is used.  The image in
tests/images/Quansheng_UV-K5_Dondji.img is synthetic: four test
channels, no real frequencies or names.
"""

import os
import struct
import unittest

from chirp import chirp_common, directory
from chirp.drivers import dondji, uvk5

__builtins__['_'] = lambda s: s

IMAGE = os.path.join(
    os.path.dirname(__file__), '..', 'images',
    'Quansheng_UV-K5_Dondji.img')


def xorarr(data):
    return uvk5.xorarr(data)


def make_reply(payload):
    """Build a complete radio reply frame around unobfuscated @payload."""
    body = xorarr(payload)
    return (b'\xab\xcd' + bytes([len(body)]) + b'\x00' + body +
            b'\x00\x00\xdc\xba')


class FakeSerial:
    def __init__(self, response=b''):
        self.buffer = bytearray(response)
        self.written = []
        self.timeout = None

    def log(self, message):
        pass

    def write(self, data):
        self.written.append(data)

    def read(self, size=None):
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data


class TestDondjiImage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.radio = directory.get_radio_by_image(IMAGE)

    def test_image_loads(self):
        self.assertEqual('UV-K5', self.radio.MODEL)
        self.assertEqual('Dondji', self.radio.VARIANT)
        self.assertEqual('Quansheng', self.radio.VENDOR)

    def test_features(self):
        rf = self.radio.get_features()
        self.assertEqual((1, 1024), rf.memory_bounds)
        self.assertFalse(rf.has_settings)
        self.assertEqual(15, rf.valid_name_length)
        self.assertIn('Tone', rf.valid_tmodes)
        self.assertIn('TSQL', rf.valid_tmodes)
        self.assertIn('DTCS', rf.valid_tmodes)
        self.assertIn('Cross', rf.valid_tmodes)

    def test_invalid_tone_flag_does_not_crash(self):
        mmap = self.radio.get_mmap()
        old = mmap[10]
        mmap[10] = 0x55
        try:
            m = self.radio.get_memory(1)
            self.assertEqual('', m.tmode)
        finally:
            mmap[10] = old

    def test_set_high_power_writes_7(self):
        m = self.radio.get_memory(1)
        old_power = m.power
        m.power = chirp_common.PowerLevel('5.0W', watts=5.0)
        self.radio.set_memory(m)
        raw = bytes(self.radio.get_mmap().get_packed())
        self.assertEqual(7, (raw[12] >> 2) & 0x7)
        m2 = self.radio.get_memory(1)
        self.assertEqual(7, dondji.DondjiRadio._power_index(m2.power))
        m.power = old_power
        self.radio.set_memory(m)

    def test_power_index_matches_csv_labels(self):
        cases = [
            ('High', 5.0, 7),
            ('High', 0, 7),
            ('5.0W', 5.0, 7),
            ('Mid', 2.0, 6),
            ('Low', 1.0, 5),
            ('Low', 0.125, 2),
            ('User', 0, 0),
        ]
        for label, watts, expected in cases:
            power = chirp_common.PowerLevel(label, watts=watts)
            self.assertEqual(
                expected, dondji.DondjiRadio._power_index(power),
                '%s / %sW' % (label, watts))

    def test_name_filter_keeps_chinese(self):
        rf = self.radio.get_features()
        self.assertIn('测', rf.valid_characters)
        self.assertEqual('测试信道', self.radio.filter_name('测试信道'))
        self.assertEqual('Test-1', self.radio.filter_name('Test-1'))

    def test_channels(self):
        m1 = self.radio.get_memory(1)
        self.assertEqual(145_500_000, m1.freq)
        self.assertEqual('Test-1', m1.name)
        self.assertEqual('FM', m1.mode)
        self.assertEqual('Tone', m1.tmode)
        self.assertAlmostEqual(88.5, m1.rtone)
        self.assertEqual(12.5, m1.tuning_step)

        m2 = self.radio.get_memory(2)
        self.assertEqual(435_000_000, m2.freq)
        self.assertEqual('测试信道', m2.name)
        self.assertEqual('NFM', m2.mode)
        self.assertEqual('-', m2.duplex)
        self.assertEqual(5_000_000, m2.offset)
        self.assertEqual('TSQL', m2.tmode)
        self.assertAlmostEqual(88.5, m2.rtone)
        self.assertAlmostEqual(88.5, m2.ctone)

        m3 = self.radio.get_memory(3)
        self.assertEqual('DCS-23', m3.name)
        self.assertEqual('DTCS', m3.tmode)
        self.assertEqual(23, m3.dtcs)

        m4 = self.radio.get_memory(4)
        self.assertEqual('Cross', m4.name)
        self.assertEqual('USB', m4.mode)
        self.assertEqual('Cross', m4.tmode)
        self.assertEqual('Tone->Tone', m4.cross_mode)
        self.assertAlmostEqual(88.5, m4.rtone)
        self.assertAlmostEqual(118.8, m4.ctone)

        m5 = self.radio.get_memory(5)
        self.assertTrue(m5.empty)

    def test_round_trip(self):
        m = self.radio.get_memory(2)
        m.freq = 435_587_500
        m.name = '私有频点'
        m.duplex = ''
        m.offset = 0
        self.radio.set_memory(m)
        m2 = self.radio.get_memory(2)
        self.assertEqual(435_587_500, m2.freq)
        self.assertEqual('私有频点', m2.name)
        self.assertEqual('', m2.duplex)
        self.assertEqual(0, m2.offset)

    def test_empty_slot_becomes_channel(self):
        m = self.radio.get_memory(10)
        self.assertTrue(m.empty)
        m.empty = False
        m.freq = 433_500_000
        m.name = '新信道'
        m.mode = 'FM'
        m.power = self.radio.get_features().valid_power_levels[7]
        m.tuning_step = 12.5
        self.radio.set_memory(m)
        m2 = self.radio.get_memory(10)
        self.assertFalse(m2.empty)
        self.assertEqual(433_500_000, m2.freq)
        self.assertEqual('新信道', m2.name)
        self.assertEqual('', m2.duplex)

    def test_tsql_tones_are_symmetric(self):
        m = self.radio.get_memory(2)
        m.tmode = 'TSQL'
        m.rtone = 88.5
        m.ctone = 118.8
        self.radio.set_memory(m)
        m2 = self.radio.get_memory(2)
        self.assertEqual('TSQL', m2.tmode)
        self.assertAlmostEqual(118.8, m2.rtone)
        self.assertAlmostEqual(118.8, m2.ctone)

    def test_long_name_warning_and_truncation(self):
        m = self.radio.get_memory(1)
        original = m.name
        m.name = '六个汉字测试'
        msgs = self.radio.validate_memory(m)
        self.assertTrue(any('15 UTF-8' in str(msg) for msg in msgs))
        self.radio.set_memory(m)
        name = self.radio.get_memory(1).name
        self.assertLessEqual(len(name.encode('utf-8')), 15)
        self.assertTrue(name)
        m.name = original
        self.radio.set_memory(m)

    def test_upload_range_constants(self):
        self.assertEqual(0xB190, dondji.MEM_SIZE)
        self.assertEqual(0x90E0, dondji.PROG_SIZE)
        self.assertLess(dondji.PROG_SIZE, 0xA000)
        self.assertLess(dondji.PROG_SIZE, 0xB000)


class TestDondjiProtocol(unittest.TestCase):
    def test_hello(self):
        payload = b'\x15\x05\x08\x00' + b'BD1AHN v5.3.1\x00'
        ser = FakeSerial(make_reply(payload))
        self.assertEqual('BD1AHN v5.3.1', uvk5._sayhello(ser))
        self.assertTrue(ser.written[0].startswith(b'\xab\xcd'))

    def test_firmware_approval(self):
        self.assertTrue(
            dondji.DondjiRadio.k5_approve_firmware('BD1AHN v5.3.1'))
        self.assertFalse(
            dondji.DondjiRadio.k5_approve_firmware('7.00.11'))

    def test_readmem(self):
        data = b'\x12\x34\x56\x78'
        payload = (b'\x1c\x05\x0c\x00' +
                   struct.pack('<HBB', 0x1234, len(data), 0) + data)
        ser = FakeSerial(make_reply(payload))
        self.assertEqual(data, uvk5._readmem(ser, 0x1234, len(data)))

    def test_writemem(self):
        payload = b'\x1e\x05\x08\x00' + struct.pack('<H', 0x1234)
        ser = FakeSerial(make_reply(payload))
        uvk5._writemem(ser, b'\x00' * 16, 0x1234)
        self.assertEqual(1, len(ser.written))
        self.assertTrue(ser.written[0].startswith(b'\xab\xcd'))


if __name__ == '__main__':
    unittest.main()
