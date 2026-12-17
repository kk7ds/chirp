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

import struct

from chirp import checksum, errors
from chirp.drivers import iradio_common
from tests.unit import base


class FakeIradioPipe:
    def __init__(self, responses=None, fail_write=False):
        self.written = []
        self.responses = list(responses or [])
        self.fail_write = fail_write
        self.timeout = 0.5
        self.timeouts_seen = []

    def write(self, data):
        self.timeouts_seen.append(self.timeout)
        if self.fail_write:
            raise OSError("serial disconnected")
        self.written.append(data)

    def read(self, length):
        if not self.responses:
            return b""
        return self.responses.pop(0)[:length]


class TestIradioCommon(base.BaseTest):
    def test_enter_programming_mode_ok_and_restores_timeout(self):
        pipe = FakeIradioPipe([b"\x06"])
        iradio_common.enter_programming_mode(
            pipe, b"P0\x05\x10\x95", timeout=0.75)
        self.assertEqual([b"P0\x05\x10\x95"], pipe.written)
        self.assertEqual([0.75], pipe.timeouts_seen)
        self.assertEqual(0.5, pipe.timeout)

    def test_enter_programming_mode_retries_until_ack(self):
        pipe = FakeIradioPipe([b"\xFF", b"", b"\x06"])
        iradio_common.enter_programming_mode(
            pipe, b"93\x05\x10\x81", timeout=0.4)
        self.assertEqual(3, len(pipe.written))
        self.assertEqual(0.5, pipe.timeout)

    def test_enter_programming_mode_no_response(self):
        pipe = FakeIradioPipe([b"", b"", b"", b"", b""])
        self.assertRaises(
            errors.RadioNoResponse,
            iradio_common.enter_programming_mode, pipe, b"P0\x05\x10\x95")
        self.assertEqual(5, len(pipe.written))
        self.assertEqual(0.5, pipe.timeout)

    def test_enter_programming_mode_rejected(self):
        pipe = FakeIradioPipe([b"\xFF"] * 5)
        self.assertRaises(
            errors.RadioError,
            iradio_common.enter_programming_mode, pipe, b"P0\x05\x10\x95")
        self.assertEqual(5, len(pipe.written))
        self.assertEqual(0.5, pipe.timeout)

    def test_exit_programming_mode_ok(self):
        pipe = FakeIradioPipe()
        iradio_common.exit_programming_mode(pipe, b"P0\x05\xEE\x73")
        self.assertEqual([b"P0\x05\xEE\x73"], pipe.written)

    def test_exit_programming_mode_write_error(self):
        pipe = FakeIradioPipe(fail_write=True)
        self.assertRaises(
            errors.RadioError,
            iradio_common.exit_programming_mode, pipe, b"P0\x05\xEE\x73")

    def test_read_block_ok(self):
        payload = bytes(range(16))
        hdr = struct.pack(">BH", ord(b"R"), 0x0120)
        resp = hdr + payload + bytes([checksum.checksum_8bit(hdr + payload)])
        pipe = FakeIradioPipe([resp])

        got = iradio_common.read_block(pipe, 0x0120, 16)
        self.assertEqual(payload, got)
        expected_cmd = hdr + bytes([checksum.checksum_8bit(hdr)])
        self.assertEqual([expected_cmd], pipe.written)

    def test_read_block_no_response(self):
        pipe = FakeIradioPipe([b""])
        self.assertRaises(
            errors.RadioNoResponse, iradio_common.read_block, pipe, 0x0000, 16)

    def test_read_block_short_read(self):
        pipe = FakeIradioPipe([b"R\x00\x00\x01\x02"])
        self.assertRaises(
            errors.RadioError, iradio_common.read_block, pipe, 0x0000, 16)

    def test_read_block_bad_header(self):
        payload = b"\x00" * 16
        hdr = struct.pack(">BH", ord(b"R"), 0x0010)
        resp = hdr + payload + bytes([checksum.checksum_8bit(hdr + payload)])
        pipe = FakeIradioPipe([resp])
        self.assertRaises(
            errors.RadioError, iradio_common.read_block, pipe, 0x0000, 16)

    def test_read_block_bad_checksum(self):
        payload = b"\xAA" * 16
        hdr = struct.pack(">BH", ord(b"R"), 0x0020)
        cs = checksum.checksum_8bit(hdr + payload) ^ 0xFF
        pipe = FakeIradioPipe([hdr + payload + bytes([cs])])
        self.assertRaises(
            errors.RadioError, iradio_common.read_block, pipe, 0x0020, 16)

    def test_read_block_write_error(self):
        pipe = FakeIradioPipe(fail_write=True)
        self.assertRaises(
            errors.RadioError, iradio_common.read_block, pipe, 0x0000, 16)

    def test_write_block_ok_default_cmd(self):
        payload = bytes(range(16))
        pipe = FakeIradioPipe([b"\x06"])
        iradio_common.write_block(pipe, 0x00A0, payload)

        hdr = struct.pack(">BH", ord(b"W"), 0x00A0)
        expected = hdr + payload + bytes([checksum.checksum_8bit(
            hdr + payload)])
        self.assertEqual([expected], pipe.written)

    def test_write_block_custom_cmd_byte(self):
        payload = b"\x55" * 16
        pipe = FakeIradioPipe([b"\x06"])
        iradio_common.write_block(pipe, 0x0001, payload, cmd_byte=ord(b"I"))

        hdr = struct.pack(">BH", ord(b"I"), 0x0001)
        expected = hdr + payload + bytes([checksum.checksum_8bit(
            hdr + payload)])
        self.assertEqual([expected], pipe.written)

    def test_write_block_no_response(self):
        pipe = FakeIradioPipe([b""])
        self.assertRaises(
            errors.RadioNoResponse,
            iradio_common.write_block, pipe, 0x00A0, b"\x00" * 16)

    def test_write_block_bad_ack(self):
        pipe = FakeIradioPipe([b"\xFF"])
        self.assertRaises(
            errors.RadioError,
            iradio_common.write_block, pipe, 0x00A0, b"\x00" * 16)

    def test_write_block_write_error(self):
        pipe = FakeIradioPipe(fail_write=True)
        self.assertRaises(
            errors.RadioError,
            iradio_common.write_block, pipe, 0x00A0, b"\x00" * 16)
