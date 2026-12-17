# Copyright 2026 Josh Hoffer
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

from unittest import mock

from chirp import chirp_common, errors
from chirp.drivers import rockytalkie_5w
from tests.unit import base


class FakeRT5WSerial:
    """Simulates the Rocky Talkie RT5WV1 9600 8N1 UART protocol."""

    def __init__(self, data, bad_checksum=False, bad_ack=False, silent=False):
        self.flash = bytearray(data)
        self.ram = bytearray(data)
        self.bad_checksum = bad_checksum
        self.bad_ack = bad_ack
        self.silent = silent
        self.rx = bytearray()
        self.tx = bytearray()
        self.in_prog = False
        self.exited = False
        self.reads = []
        self.writes = []
        self.timeout = 0.5

    def _process(self):
        while self.rx:
            op = self.rx[0]
            if op == 0x52:
                if len(self.rx) < 4:
                    return
                pkt = bytes(self.rx[:4])
                del self.rx[:4]
                if self.silent:
                    continue
                if (sum(pkt[:3]) & 0xFF) != pkt[3]:
                    self.tx.append(0xFF)
                    continue
                addr = (pkt[1] << 8) | pkt[2]
                assert addr + 16 <= 0x08E0, (
                    "Read past config boundary: 0x%04x" % addr)
                self.reads.append(addr)
                body = pkt[:3] + bytes(self.ram[addr:addr + 16])
                cs = sum(body) & 0xFF
                if self.bad_checksum:
                    cs ^= 0xFF
                self.tx.extend(body + bytes([cs]))
            elif op == 0x57:
                if len(self.rx) < 20:
                    return
                pkt = bytes(self.rx[:20])
                del self.rx[:20]
                if self.silent:
                    continue
                if (sum(pkt[:19]) & 0xFF) != pkt[19]:
                    self.tx.append(0xFF)
                    continue
                addr = (pkt[1] << 8) | pkt[2]
                self.writes.append(addr)
                self.ram[addr:addr + 16] = pkt[3:19]
                self.tx.append(0xFF if self.bad_ack else 0x06)
            elif op == 0x50:
                if len(self.rx) < 5:
                    return
                pkt = bytes(self.rx[:5])
                del self.rx[:5]
                if self.silent:
                    continue
                if (sum(pkt[:4]) & 0xFF) != pkt[4]:
                    self.tx.append(0xFF)
                    continue
                if pkt[3] == 0x10:
                    self.in_prog = True
                    self.tx.append(0x06)
                elif pkt[3] == 0xEE:
                    self.flash[:] = self.ram[:]
                    self.in_prog = False
                    self.exited = True
                    self.tx.append(0x00)
            else:
                del self.rx[:1]

    def write(self, data):
        self.rx.extend(data)
        self._process()

    def read(self, length):
        out = bytes(self.tx[:length])
        del self.tx[:length]
        return out


class TestRockyTalkieRT5WV1(base.RadioTest):
    VENDOR_MODEL = "Rocky_Talkie_RT5WV1"

    def setUp(self):
        super().setUp()
        self.use(mock.patch("time.sleep"))
        self.radio.status_fn = lambda s: None

    def test_image_layout(self):
        raw = self.radio.get_mmap().get_packed()
        self.assertEqual(0x08E0, len(raw))
        self.assertEqual(b"T", raw[0:1])
        self.assertEqual(b"RLGE=", raw[0x0018:0x001D])
        self.assertEqual(b"T", raw[0x00A0:0x00A1])

        # Verify fixed GMRS channels 1-22 and repeaters 23-30 (15R-22R)
        for ch in range(1, 31):
            mem = self.radio.get_memory(ch)
            self.assertFalse(mem.empty)
            self.assertIn("empty", mem.immutable)
            self.assertEqual(
                rockytalkie_5w.GMRS_FIXED_FREQS[ch - 1], mem.freq)
            if 8 <= ch <= 14:
                self.assertEqual("NFM", mem.mode)
                self.assertEqual(rockytalkie_5w.POWER_LEVELS[1], mem.power)
                self.assertIn("mode", mem.immutable)
            else:
                self.assertEqual(rockytalkie_5w.POWER_LEVELS[0], mem.power)
                self.assertNotIn("mode", mem.immutable)
            if ch >= 23:
                self.assertEqual("+", mem.duplex)
                self.assertEqual(5000000, mem.offset)
            else:
                self.assertEqual("", mem.duplex)
                self.assertEqual(0, mem.offset)

    def test_decode_configured_channels(self):
        # CH 5: FM wideband, DTCS D754N, Dual-Watch B = CH 3
        m5 = self.radio.get_memory(5)
        self.assertEqual("FM", m5.mode)
        self.assertEqual("DTCS", m5.tmode)
        self.assertEqual(754, m5.dtcs)
        self.assertEqual("CH 3", str(m5.extra["dualwatch"].value))

        # CH 16: front-panel cleared tone (0xF000) decodes as no tone
        m16 = self.radio.get_memory(16)
        self.assertEqual("", m16.tmode)

        # CH 22: TSQL 67.0 Hz (factory 0x029E format), Dual-Watch B = CH 6
        m22 = self.radio.get_memory(22)
        self.assertEqual("TSQL", m22.tmode)
        self.assertEqual(67.0, m22.ctone)
        self.assertEqual("CH 6", str(m22.extra["dualwatch"].value))

        # CH 23 (15R): +5 MHz, FM wideband, split tones TX 71.9 -> RX 67.0
        m23 = self.radio.get_memory(23)
        self.assertEqual("FM", m23.mode)
        self.assertEqual("Cross", m23.tmode)
        self.assertEqual("Tone->Tone", m23.cross_mode)
        self.assertEqual(71.9, m23.rtone)
        self.assertEqual(67.0, m23.ctone)

    def test_download(self):
        orig = bytes(self.radio.get_mmap().get_packed())
        fake = FakeRT5WSerial(orig)
        dl = rockytalkie_5w.RockyTalkieRT5WV1Radio(fake)
        dl.status_fn = lambda s: None
        dl.sync_in()

        self.assertEqual(orig, bytes(dl.get_mmap().get_packed()))
        self.assertFalse(fake.in_prog)
        self.assertFalse(fake.exited)
        self.assertEqual([], fake.writes)
        self.assertEqual(0x0000, min(fake.reads))
        self.assertEqual(0x08D0, max(fake.reads))

    def test_download_no_response(self):
        orig = bytes(self.radio.get_mmap().get_packed())
        fake = FakeRT5WSerial(orig, silent=True)
        dl = rockytalkie_5w.RockyTalkieRT5WV1Radio(fake)
        dl.status_fn = lambda s: None
        self.assertRaises(errors.RadioNoResponse, dl.sync_in)

    def test_download_checksum_error(self):
        orig = bytes(self.radio.get_mmap().get_packed())
        fake = FakeRT5WSerial(orig, bad_checksum=True)
        dl = rockytalkie_5w.RockyTalkieRT5WV1Radio(fake)
        dl.status_fn = lambda s: None
        self.assertRaises(errors.RadioError, dl.sync_in)

    def test_upload_skips_calibration_and_commits(self):
        orig = bytes(self.radio.get_mmap().get_packed())
        fake = FakeRT5WSerial(orig)

        # Modify CH 3 tone, Dual-Watch, and Settings
        m3 = self.radio.get_memory(3)
        m3.tmode = "TSQL"
        m3.ctone = 67.0
        m3.extra["dualwatch"].value = "CH 7"
        self.radio.set_memory(m3)

        st = self.radio.get_settings()
        st["basic"]["settings_volume"].value = 8
        st["basic"]["settings_key_lock"].value = True
        st["basic"]["settings_active_channel"].value = "15R"
        st["basic"]["settings_wx_channel"].value = "WX 1 (162.550 MHz)"
        st["basic"]["settings_auto_shutoff"].value = False
        self.radio.set_settings(st)

        self.radio.pipe = fake
        self.radio.sync_out()

        self.assertTrue(fake.exited)
        self.assertFalse(fake.in_prog)
        # Only settings (0x00A0..0x00AF), CH 1-22 (0x00B0..0x020F),
        # and repeaters 15R-22R (0x07C0..0x083F) may be written
        self.assertEqual(31, len(fake.writes))
        for addr in fake.writes:
            self.assertTrue(
                (0x00A0 <= addr < 0x0210) or (0x07C0 <= addr < 0x0840),
                "Unexpected write address 0x%04x" % addr)
        # Calibration and LUT must remain byte-for-byte unchanged
        self.assertEqual(orig[:0x00A0], bytes(fake.flash[:0x00A0]))
        self.assertEqual(orig[0x08D0:0x08E0], bytes(fake.flash[0x08D0:0x08E0]))

        # Verify committed Flash values
        self.assertEqual(b"\x9e\xc2", bytes(fake.flash[0x00D4:0x00D6]))
        self.assertEqual(b"\x9e\xc2", bytes(fake.flash[0x00DA:0x00DC]))
        self.assertEqual(7, fake.flash[0x00DD])
        self.assertEqual(8, fake.flash[0x00A3] & 0x0F)
        self.assertEqual(0x04, fake.flash[0x00A1] & 0x04)
        self.assertEqual(0x71, fake.flash[0x00AB])
        self.assertEqual(0x00, fake.flash[0x00AC])
        self.assertEqual(0x00, fake.flash[0x00AF])

    def test_upload_exits_programming_mode_on_failure(self):
        orig = bytes(self.radio.get_mmap().get_packed())
        fake = FakeRT5WSerial(orig, bad_ack=True)
        self.radio.pipe = fake

        self.assertRaises(errors.RadioError, self.radio.sync_out)
        self.assertTrue(fake.exited)
        self.assertFalse(fake.in_prog)

    def test_upload_identity_guard_blocks_wrong_radio(self):
        orig = bytearray(self.radio.get_mmap().get_packed())
        orig[0x0018:0x001D] = b"OTHER"
        fake = FakeRT5WSerial(bytes(orig))
        self.radio.pipe = fake

        self.assertRaises(errors.RadioError, self.radio.sync_out)
        self.assertFalse(fake.in_prog)
        self.assertEqual([], fake.writes)
        self.assertFalse(fake.exited)

    def test_auto_shutoff_preserves_factory_and_reenables(self):
        # Factory value 0xFF is preserved when saved unchanged
        self.radio._memobj.settings.auto_shutoff = 0xFF
        st = self.radio.get_settings()
        self.assertTrue(bool(st["basic"]["settings_auto_shutoff"].value))
        self.radio.set_settings(st)
        self.assertEqual(b"\xFF", self.radio.get_mmap()[0x00AF])

        # Disable writes 0x00, re-enable writes 0x01
        st["basic"]["settings_auto_shutoff"].value = False
        self.radio.set_settings(st)
        self.assertEqual(b"\x00", self.radio.get_mmap()[0x00AF])

        st2 = self.radio.get_settings()
        self.assertFalse(bool(st2["basic"]["settings_auto_shutoff"].value))
        st2["basic"]["settings_auto_shutoff"].value = True
        self.radio.set_settings(st2)
        self.assertEqual(b"\x01", self.radio.get_mmap()[0x00AF])

    def test_immutable_policy(self):
        m1 = self.radio.get_memory(1)
        m1_empty = m1.dupe()
        m1_empty.immutable = []
        m1_empty.empty = True
        self.assertRaises(
            chirp_common.ImmutableValueError,
            self.radio.check_set_memory_immutable_policy, m1, m1_empty)

        m8 = self.radio.get_memory(8)
        m8_fm = m8.dupe()
        m8_fm.immutable = []
        m8_fm.mode = "FM"
        self.assertRaises(
            chirp_common.ImmutableValueError,
            self.radio.check_set_memory_immutable_policy, m8, m8_fm)
