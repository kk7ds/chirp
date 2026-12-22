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

"""Kenwood TK-3701D CHIRP community release candidate (1.0.0-rc1).

Upload is limited to the observed 3x16 memory layout, model identifier,
stored version markers and flash occupancy. Both the edited image and
a fresh live download must match the profile. Every immutable byte must
also match between them, so per-radio factory data is never imported.
Only supported fields may change; all other bytes are restored directly
from the live radio when a sector needs erasing.
"""

import hashlib
import hmac
import logging
import struct
import time
import functools
import threading
import os
from pathlib import Path
from datetime import datetime

from chirp import chirp_common, directory, errors, memmap
from chirp.settings import (
    RadioSettings,
    RadioSettingGroup,
    RadioSetting,
    RadioSettingValueString,
    RadioSettingValueInteger,
    RadioSettingValueList,
)

LOG = logging.getLogger(__name__)
DRIVER_VERSION = "1.0.0-rc1"
IMAGE_SIZE = 0x20000
ZONE_TABLE = 0x10000
ZONE_HEADER = 0xA0
RECORD_SIZE = 0x60
NUM_ZONES = 3
CHANNELS_PER_ZONE = 16
MODEL_SIGNATURE = b"PTK3701D"
MODEL_SIGNATURE_OFFSET = 0x0980
TONE_TABLE = 0xE800
TONE_TABLE_COUNT = 38
# Cross-checked against the KPG-202D Common ID field mapping (property
# 0x015D); both its reader and editor access record byte 0x4E.
# Independently tested on the spare radio in beta 1.
COMMON_ID_OFFSET = 0x4E
BOUNDARIES = (
    0x0000,
    0x0060,
    0x02E0,
    0x0600,
    0x0610,
    0x0620,
    0x0640,
    0x0660,
    0x06C0,
    0x0700,
    0x0740,
    0x0780,
    0x0980,
    0x0990,
    0x09A0,
    0x09F0,
    0x0AF0,
    0x0CD0,
    0x10C0,
    0x10D0,
    0x1110,
    0x1150,
    0x1190,
    0x11D0,
    0x1210,
    0x1410,
    0x1430,
    0x1530,
    0x1630,
    0x1A30,
    0x1C40,
    0x2000,
)
PLAIN_MAGIC = b"\xaa\xaa\x00\x00\x00\x00"
CRYPT_MAGIC = b"\xaa\xaa\x00\x04\x00\x00"
READ_COMMANDS = {0x0011, 0x0053, 0x0051}

# DES is used only for interoperability with this legacy radio protocol.
# All of the tables below are standard DES permutations and S-boxes.
_IP = (
    58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4,
    62, 54, 46, 38, 30, 22, 14, 6, 64, 56, 48, 40, 32, 24, 16, 8,
    57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3,
    61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7,
)
_FP = (
    40, 8, 48, 16, 56, 24, 64, 32, 39, 7, 47, 15, 55, 23, 63, 31,
    38, 6, 46, 14, 54, 22, 62, 30, 37, 5, 45, 13, 53, 21, 61, 29,
    36, 4, 44, 12, 52, 20, 60, 28, 35, 3, 43, 11, 51, 19, 59, 27,
    34, 2, 42, 10, 50, 18, 58, 26, 33, 1, 41, 9, 49, 17, 57, 25,
)
_E = (
    32, 1, 2, 3, 4, 5, 4, 5, 6, 7, 8, 9, 8, 9, 10, 11, 12, 13,
    12, 13, 14, 15, 16, 17, 16, 17, 18, 19, 20, 21, 20, 21, 22, 23, 24, 25,
    24, 25, 26, 27, 28, 29, 28, 29, 30, 31, 32, 1,
)
_P = (
    16, 7, 20, 21, 29, 12, 28, 17, 1, 15, 23, 26, 5, 18, 31, 10,
    2, 8, 24, 14, 32, 27, 3, 9, 19, 13, 30, 6, 22, 11, 4, 25,
)
_PC1 = (
    57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18,
    10, 2, 59, 51, 43, 35, 27, 19, 11, 3, 60, 52, 44, 36,
    63, 55, 47, 39, 31, 23, 15, 7, 62, 54, 46, 38, 30, 22,
    14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 28, 20, 12, 4,
)
_PC2 = (
    14, 17, 11, 24, 1, 5, 3, 28, 15, 6, 21, 10, 23, 19, 12, 4,
    26, 8, 16, 7, 27, 20, 13, 2, 41, 52, 31, 37, 47, 55, 30, 40,
    51, 45, 33, 48, 44, 49, 39, 56, 34, 53, 46, 42, 50, 36, 29, 32,
)
_SHIFTS = (1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1)
_S = (
    (14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7,
     0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
     4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0,
     15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13),
    (15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10,
     3, 13, 4, 7, 15, 2, 8, 14, 12, 0, 1, 10, 6, 9, 11, 5,
     0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15,
     13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9),
    (10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8,
     13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
     13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7,
     1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12),
    (7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15,
     13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
     10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4,
     3, 15, 0, 6, 10, 1, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14),
    (2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9,
     14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
     4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14,
     11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3),
    (12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11,
     10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
     9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6,
     4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13),
    (4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1,
     13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
     1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2,
     6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12),
    (13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7,
     1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
     7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8,
     2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11),
)


def _perm(value, bits, positions):
    result = 0
    for pos in positions:
        result = (result << 1) | ((value >> (bits - pos)) & 1)
    return result


# Precompute S-box + P permutation for the eight parallel substitutions.
_SP = tuple(
    tuple(
        _perm(
            box[((value & 32) >> 4 | (value & 1)) * 16 + ((value >> 1) & 15)]
            << (28 - boxno * 4),
            32,
            _P,
        )
        for value in range(64)
    )
    for boxno, box in enumerate(_S)
)


class _DES:
    def __init__(self, key):
        if len(key) != 8:
            raise ValueError("Invalid DES key length")
        selected = _perm(int.from_bytes(key, "big"), 64, _PC1)
        c, d = selected >> 28, selected & 0xFFFFFFF
        self.keys = []
        for amount in _SHIFTS:
            c = ((c << amount) | (c >> (28 - amount))) & 0xFFFFFFF
            d = ((d << amount) | (d >> (28 - amount))) & 0xFFFFFFF
            self.keys.append(_perm((c << 28) | d, 56, _PC2))

    def _block(self, block, subkeys):
        start = _perm(int.from_bytes(block, "big"), 64, _IP)
        l, r = start >> 32, start & 0xFFFFFFFF
        for key in subkeys:
            x = _perm(r, 32, _E) ^ key
            f = 0
            for i, table in enumerate(_SP):
                f |= table[(x >> (42 - i * 6)) & 63]
            l, r = r, l ^ f
        return _perm((r << 32) | l, 64, _FP).to_bytes(8, "big")

    def _crypt(self, data, subkeys):
        if len(data) % 8:
            raise ValueError("DES input must be block-aligned")
        return b"".join(
            self._block(data[i: i + 8], subkeys)
            for i in range(0, len(data), 8)
        )

    def encrypt(self, data):
        return self._crypt(data, self.keys)

    def decrypt(self, data):
        return self._crypt(data, self.keys[::-1])


def _cipher(key):
    # Self-contained fallback makes the bundled macOS CHIRP app usable
    # even when PyCryptodome is not installed inside that application.
    try:
        from Crypto.Cipher import DES
    except ImportError:
        return _DES(key)
    return DES.new(key, DES.MODE_ECB)


def _derive_key(first, second):
    a = hashlib.md5(first).digest()
    b = hashlib.md5(second).digest()
    return hashlib.md5(bytes(x ^ y for x, y in zip(a, b))).digest()


def _make_body(command, payload):
    return struct.pack(">HBB6xH", command, 1, 1, len(payload)) + payload


def _parse_response(body, command):
    if len(body) < 12:
        raise errors.RadioError("Short response body")
    received, status, _, length = struct.unpack_from(">HBB6xH", body)
    if received != command:
        raise errors.RadioError(
            "Unexpected response to command 0x%04X" % command
        )
    if status != 0x10:
        raise errors.RadioError(
            "Radio rejected command 0x%04X (status 0x%02X)" % (command, status)
        )
    if length > len(body) - 12:
        raise errors.RadioError("Invalid response data length")
    return body[12: 12 + length]


class _ReadSession:
    """Only session setup and configuration read commands are permitted."""

    def __init__(self, pipe):
        self.pipe = pipe
        self.cipher = None
        self.ident = None

    def _read_exact(self, size):
        result = bytearray()
        while len(result) < size:
            chunk = self.pipe.read(size - len(result))
            if not chunk:
                raise errors.RadioError(
                    "Timeout reading radio (%d/%d bytes)" % (len(result), size)
                )
            result.extend(chunk)
        return bytes(result)

    def _exchange(self, command, payload=b"", encrypted=False):
        if encrypted:
            if command not in READ_COMMANDS or self.cipher is None:
                raise errors.RadioError("Only validated read commands allowed")
            magic = CRYPT_MAGIC
        else:
            if command not in (0x0002, 0x0010, 0x0058, 0x0003, 0x0004):
                raise errors.RadioError("Unknown session command")
            magic = PLAIN_MAGIC
        body = _make_body(command, payload)
        if encrypted:
            body += bytes((-len(body)) % 8)
            body = self.cipher.encrypt(body)
        wire = magic + struct.pack(">H", len(body)) + body
        self.pipe.write(wire)
        self.pipe.flush()
        header = self._read_exact(8)
        if header[:6] != magic:
            raise errors.RadioError(
                "Unexpected frame header for 0x%04X" % command
            )
        length = int.from_bytes(header[6:8], "big")
        if not 12 <= length <= 1024 or (encrypted and length % 8):
            raise errors.RadioError("Invalid frame length")
        response = self._read_exact(length)
        if encrypted:
            response = self.cipher.decrypt(response)
        return _parse_response(response, command)

    def enter(self):
        p = self.pipe
        p.baudrate = 9600
        p.bytesize = 8
        p.parity = "N"
        p.stopbits = 2
        p.timeout = 1.5
        p.write_timeout = 2
        p.xonxoff = False
        p.rtscts = False
        p.dsrdtr = False
        p.dtr = True
        p.rts = False
        time.sleep(0.5)
        p.reset_input_buffer()
        p.write(b"PROGRAM")
        p.flush()
        if self._read_exact(1) != b"\x16":
            raise errors.RadioError("No SYN. Power-cycle the radio and retry.")
        p.baudrate = 19200
        p.timeout = 0.1
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if p.read(1) == b"\x06":
                break
        else:
            raise errors.RadioError("No ACK after baud rate change")
        p.timeout = 1.5
        self._exchange(0x0002, b"\x02\x00\x00\x00")
        p.baudrate = 38400
        time.sleep(0.05)
        ident = self._exchange(0x0010)
        self.ident = ident
        if not ident.startswith(b"PTK3701D") or len(ident) != 16:
            raise errors.RadioError("Not a recognized Kenwood TK-3701D")
        session_data = self._exchange(0x0058)
        if (
            len(session_data) != 36
            or (sum(session_data[:32]) & 255) != session_data[35]
        ):
            raise errors.RadioError("Invalid session data checksum/length")
        challenge_data = self._exchange(0x0003, bytes(4))
        if len(challenge_data) != 12:
            raise errors.RadioError("Unexpected session challenge length")
        challenge = challenge_data[4:12]
        key = _derive_key(session_data[:32], challenge)
        response = hmac.new(key, challenge, hashlib.md5).digest()
        self._exchange(0x0004, response)
        self.cipher = _cipher(_derive_key(key, response)[-8:])
        if len(self._exchange(0x0011, encrypted=True)) != 16:
            raise errors.RadioError("Unexpected encrypted identification")

    def download(self, progress):
        image = bytearray()
        for start, end in zip(BOUNDARIES, BOUNDARIES[1:]):
            for addr in range(start, end, 128):
                length = min(128, end - addr)
                result = self._exchange(
                    0x0053, struct.pack(">IHH", addr, 0, length), True
                )
                if len(result) != length + 9:
                    raise errors.RadioError(
                        "Short memory block at 0x%04X" % addr
                    )
                chunk = result[8: 8 + length]
                if (sum(chunk) & 255) != result[8 + length]:
                    raise errors.RadioError("Checksum error at 0x%04X" % addr)
                if len(image) != addr:
                    raise errors.RadioError("Unexpected image offset")
                image.extend(chunk)
                progress(len(image))
        if len(image) != 0x2000:
            raise errors.RadioError("Incomplete first memory region")
        for index in range(480):
            addr = 0x2000 + index * 256
            result = self._exchange(0x0051, struct.pack(">H2x", index), True)
            if len(result) < 5 or int.from_bytes(result[:2], "big") != index:
                raise errors.RadioError("Invalid block index %d" % index)
            if len(result) == 264 and result[2] == 1:
                chunk = result[4:260]
                if (sum(chunk) & 255) != result[263]:
                    raise errors.RadioError(
                        "Checksum error in block %d" % index
                    )
            elif len(result) == 8 and result[2] == 0x10:
                chunk = bytes([result[4]]) * 256
            else:
                raise errors.RadioError("Unsupported block format %d" % index)
            if len(image) != addr:
                raise errors.RadioError("Unexpected block offset")
            image.extend(chunk)
            progress(len(image))
        if len(image) != IMAGE_SIZE:
            raise errors.RadioError("Incomplete configuration image")
        return bytes(image)


def _u16(data, offset):
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data, offset):
    return struct.unpack_from("<I", data, offset)[0]


def _name(data):
    return (
        data.split(b"\x00", 1)[0]
        .split(b"\xff", 1)[0]
        .decode("ascii", errors="replace")
        .strip()
    )


def _parse_channels(data):
    """Return records indexed by flattened (zone-1)*16+channel.

    This preview accepts up to three zones, two known mode encodings,
    and coherent records; upload uses a stricter qualification gate.
    Unsupported layouts
    fail closed rather than inventing memory values.
    """
    if len(data) != IMAGE_SIZE:
        raise errors.RadioError("Expected a 131072-byte TK-3701D image")
    records = {}
    ranges = []
    zones = 0
    for zi in range(NUM_ZONES):
        ptr = _u32(data, ZONE_TABLE + zi * 4)
        if ptr == 0xFFFFFFFF:
            continue
        if ptr < 0x103F0 or ptr + ZONE_HEADER > len(data):
            raise errors.RadioError("Unexpected zone pointer %d" % (zi + 1))
        if _u16(data, ptr) != zi + 1:
            raise errors.RadioError("Unexpected zone identifier %d" % (zi + 1))
        count = _u16(data, ptr + 5)
        if not 0 <= count <= CHANNELS_PER_ZONE:
            raise errors.RadioError(
                "Unsupported channel count in zone %d" % (zi + 1)
            )
        end = ptr + ZONE_HEADER + count * RECORD_SIZE
        if end > len(data) or any(
            ptr < old_end and old_start < end for old_start, old_end in ranges
        ):
            raise errors.RadioError("Invalid or overlapping zone records")
        ranges.append((ptr, end))
        zones += 1
        zone_label = _name(data[ptr + 7: ptr + 7 + 16]) or "ZONE %d" % (
            zi + 1
        )
        for ri in range(count):
            offset = ptr + ZONE_HEADER + ri * RECORD_SIZE
            rec = data[offset: offset + RECORD_SIZE]
            channel = _u16(rec, 0)
            if not 1 <= channel <= CHANNELS_PER_ZONE:
                raise errors.RadioError(
                    "Unsupported channel ID in zone %d" % (zi + 1)
                )
            number = zi * CHANNELS_PER_ZONE + channel
            if number in records:
                raise errors.RadioError("Duplicate channel ID")
            rx, tx, rxtone, txtone = struct.unpack_from("<IIHH", rec, 6)
            # Preview is confined to the observed PMR446 data range.
            if not 446000000 <= rx < 446200000:
                raise errors.RadioError("Unsupported receive frequency")
            if tx != 0xFFFFFFFF and not 446000000 <= tx < 446200000:
                raise errors.RadioError("Unsupported transmit frequency")
            modebyte = rec[0x32]
            if modebyte not in (0x44, 0x11):
                raise errors.RadioError(
                    "Unsupported mode tag 0x%02X" % modebyte
                )
            records[number] = (
                zi + 1,
                zone_label,
                channel,
                _name(rec[0x50:0x60]),
                rx,
                tx,
                rxtone,
                txtone,
                modebyte,
                offset,
            )
    if not zones or not records:
        raise errors.RadioError("No recognized zone/channel records")
    return records


def _frequency_table_number(code, frequency, mode):
    """Validate the stored selector against the documented PMR table."""
    if mode == 0x44 and 1 <= code <= 16:
        expected = 446006250 + (code - 1) * 12500
        label = "A%02d" % code
    elif mode == 0x11 and 1 <= code <= 32:
        expected = (
            446103125 + (code - 1) * 6250
            if code <= 16
            else 446003125 + (code - 17) * 6250
        )
        label = "D%02d" % code
    else:
        return None
    return label if expected == frequency else None


def _tone_table_number(data, raw, rx, tx):
    """Return the one-based analogue table number if both values agree."""
    if not 1 <= raw <= TONE_TABLE_COUNT:
        return None
    entry = TONE_TABLE + (raw - 1) * 4
    return (
        raw if (_u16(data, entry), _u16(data, entry + 2)) == (rx, tx) else None
    )


def _readonly_text(group, key, label, value):
    value = chirp_common.sanitize_string(str(value)) or "Not available"
    setting = RadioSetting(
        key,
        label,
        RadioSettingValueString(0, max(24, len(value)), value, autopad=False),
    )
    setting.value.set_mutable(False)
    group.append(setting)


# KPG-202D property getters and value tables:
# 0x202 (squelch), 0x209..0x20E and 0x2DC (VOX),
# 0x225/0x234/0x235/0x2AE (PTT tones).
# A stored flag of zero represents Enable, not Disable.
def _enabled(bit):
    return "Disabled" if bit else "Enabled"


def _enum(raw, values):
    return values.get(raw, "Unrecognized value (%d)" % raw)


def _number(raw, maximum, suffix="", minimum=0):
    if minimum <= raw <= maximum:
        return "%d%s" % (raw, suffix)
    return "Unrecognized value (%d)" % raw


# Address, bit mask, displayed label, allowed encoded values. A field
# changes only its own mask; values outside the mask are never exposed.
GENERAL_FIELDS = {
    # Independently mapped from the OEM property getters and enum labels.
    "battery_saver": (
        0x115D,
        0x03,
        "Battery saver",
        {3: "Off", 0: "Short", 1: "Medium", 2: "Long"},
    ),
    "tx_led": (0x4162, 0x10, "Transmit LED", {0: "Enabled", 0x10: "Disabled"}),
    "busy_led": (0x4162, 0x20, "Busy LED", {0: "Enabled", 0x20: "Disabled"}),
    # OEM property 0x2c2; hardware-tested in the previous beta.
    "monitor_led": (
        0x4169,
        0x04,
        "Monitor LED",
        {0: "Enabled", 0x04: "Disabled"},
    ),
    # OEM properties 0x22d and 0x22e, bits 0/1 of the same byte.
    "zone_channel_guide": (
        0x4169,
        0x01,
        "Zone-channel guide",
        {0: "Enabled", 1: "Disabled"},
    ),
    "function_guide": (
        0x4169,
        0x02,
        "Function guide",
        {0: "Enabled", 2: "Disabled"},
    ),
    "squelch_level": (
        0x1150,
        0xFF,
        "Squelch level",
        {i: str(i) for i in range(10)},
    ),
    "ptt_proceed_tone": (
        0x4120,
        0x10,
        "PTT proceed tone",
        {0: "Enabled", 0x10: "Disabled"},
    ),
    "ptt_release_tone": (
        0x4121,
        0x01,
        "PTT release tone",
        {0: "Enabled", 1: "Disabled"},
    ),
    "tx_tone_level": (
        0x4123,
        0xFF,
        "Transmit tone level",
        {n: "%d dB" % (-2 * (n - 3)) for n in range(3, 14)},
    ),
    "vox_function": (
        0x115E,
        0x01,
        "VOX function",
        {0: "Enabled", 1: "Disabled"},
    ),
    "vox_type": (0x115E, 0x40, "VOX type", {0: "Semi-VOX", 0x40: "VOX"}),
    "vox_gain": (
        0x1151,
        0xFF,
        "VOX gain level",
        {0: "Off", **{i: str(i) for i in range(1, 11)}},
    ),
    "vox_delay": (
        0x4151,
        0xFF,
        "VOX delay time",
        {
            6: "0.1 s",
            0: "0.3 s",
            1: "0.5 s",
            2: "1.0 s",
            3: "1.5 s",
            5: "3.0 s",
        },
    ),
    "vox_cancel_ptt": (
        0x4122,
        0x02,
        "Cancel VOX by PTT",
        {0: "Enabled", 2: "Disabled"},
    ),
    "vox_proceed_tone": (
        0x4122,
        0x04,
        "VOX proceed tone",
        {0: "Enabled", 4: "Disabled"},
    ),
    "vox_tx_inhibit_rx": (
        0x4122,
        0x08,
        "Transmit inhibit while receiving",
        {0: "Enabled", 8: "Disabled"},
    ),
}
GENERAL_AUDIO = (
    "squelch_level",
    "ptt_proceed_tone",
    "ptt_release_tone",
    "tx_tone_level",
)
GENERAL_VOX = (
    "vox_function",
    "vox_type",
    "vox_gain",
    "vox_delay",
    "vox_cancel_ptt",
    "vox_proceed_tone",
    "vox_tx_inhibit_rx",
)

GENERAL_RADIO = ("battery_saver", "tx_led", "busy_led", "monitor_led")
GENERAL_VOICE = ("zone_channel_guide", "function_guide")

# Zone-level common settings. The model-specific OEM editor stores the
# transmit timeout as a count of 15-second steps, and the other timers
# as seconds (zero means off). Properties 0x200/0x201/0x215/0x216.
# Getter dispatches: 0x46a134/0x46a158/0x46a1a8/0x46a211.
# Both original images store 04 00 00 00 in each type-07 zone header.
TIMER_SPECS = (
    (
        "tot",
        0x70,
        "Time-out timer",
        {i: "%d s" % (15 * i) for i in range(1, 13)},
    ),
    (
        "prealert",
        0x71,
        "TOT pre-alert",
        {0: "Off", **{i: "%d s" % i for i in range(1, 11)}},
    ),
    (
        "rekey",
        0x72,
        "TOT rekey time",
        {0: "Off", **{i: "%d s" % i for i in range(1, 61)}},
    ),
    (
        "reset",
        0x73,
        "TOT reset time",
        {0: "Off", **{i: "%d s" % i for i in range(1, 16)}},
    ),
)


def _zone_timer_fields(data):
    """Timer addresses only for the already-qualified pointer/count layout."""
    if len(data) != IMAGE_SIZE:
        return {}
    pointers = tuple(_u32(data, ZONE_TABLE + 4 * i) for i in range(NUM_ZONES))
    if pointers != PROFILE_ZONE_POINTERS or any(
        _u16(data, ptr) != i + 1 or _u16(data, ptr + 5) != 16
        for i, ptr in enumerate(pointers)
    ):
        return {}
    fields = {}
    for i, ptr in enumerate(pointers, 1):
        # The OEM common-zone getter checks the type tag; do not infer
        # fields in any other type, even if its length looks similar.
        if data[ptr + 2] != 7:
            continue
        for key, offset, label, options in TIMER_SPECS:
            fields["zone%d_%s" % (i, key)] = (
                ptr + offset,
                0xFF,
                label,
                options,
            )
    return fields


def _editable_timer_fields(data):
    """Preserve all timer bytes in a zone when any value is unrecognized."""
    fields = _zone_timer_fields(data)
    valid = set()
    for zone in range(1, NUM_ZONES + 1):
        group = {
            key: field
            for key, field in fields.items()
            if key.startswith("zone%d_" % zone)
        }
        if all(
            data[addr] in options for addr, _, _, options in group.values()
        ):
            valid.update(group)
    return valid


# OEM TK-3701D-specific key enumeration, properties 0x34a..0x34c.
# Deliberately omit functions that depend on other, undecoded settings,
# including key locks, scrambling, and conditional call functions.
KEY_FUNCTIONS = {
    0xFF: "None",
    0x0B: "Monitor",
    0x0D: "Scan",
    0x0E: "Scan temporary delete",
    0x11: "Squelch off",
    0x1C: "Zone up",
    0x1D: "Zone down",
}
KEY_FIELDS = {}
KEY_GROUPS = []
for key_index in range(2):
    side = key_index + 1
    short, hold, delay = (
        "side%d_%s" % (side, s) for s in ("short", "hold", "delay")
    )
    KEY_GROUPS.append((short, hold, delay))
    KEY_FIELDS[short] = (
        0x4210 + key_index,
        0xFF,
        "Side %d short press" % side,
        KEY_FUNCTIONS,
    )
    KEY_FIELDS[hold] = (
        0x421A + key_index,
        0xFF,
        "Side %d hold function" % side,
        KEY_FUNCTIONS,
    )
    KEY_FIELDS[delay] = (
        0x4224 + key_index,
        0xFF,
        "Side %d hold delay" % side,
        {i: "%.1f s" % (i / 10) for i in range(1, 51)},
    )
GENERAL_FIELDS.update(KEY_FIELDS)


def _key_group_supported(data, group):
    return all(data[KEY_FIELDS[key][0]] in KEY_FIELDS[key][3] for key in group)


def _editable_key_fields(data):
    return {
        key
        for group in KEY_GROUPS
        if _key_group_supported(data, group)
        for key in group
    }


def _validate_key_changes(before, goal):
    """Do not implicitly reset the hold function/delay like the OEM editor."""
    for side, group in enumerate(KEY_GROUPS, 1):
        a, b, c = (KEY_FIELDS[key][0] for key in group)
        old = (before[a], before[b], before[c])
        new = (goal[a], goal[b], goal[c])
        if old == new:
            continue
        if not (
            _key_group_supported(before, group)
            and _key_group_supported(goal, group)
        ):
            raise errors.RadioError(
                "Side %d has an unsupported key configuration" % side
            )
        if old[0] != new[0] and (
            old[1:] != (0xFF, 10) or new[1:] != (0xFF, 10)
        ):
            raise errors.RadioError(
                "Side %d: set hold function to None and hold delay to 1.0 s, "
                "upload and download first. Change short press separately."
                % side
            )
        if old[1] != new[1] and new[2] != 10:
            raise errors.RadioError(
                "Side %d: change hold function with hold delay set to 1.0 s. "
                "Adjust the delay after uploading and downloading." % side
            )


def _general_settings(data):
    audio = RadioSettingGroup("audio", "Audio / squelch")
    vox = RadioSettingGroup("vox", "VOX")
    radio = RadioSettingGroup("radio_operation", "Radio operation")
    keys_group = RadioSettingGroup("key_assignment", "Key assignment")
    voice = RadioSettingGroup("voice_guidance", "Voice guidance")
    timers = RadioSettingGroup("zone_timers", "Zone timers")
    editable_keys = _editable_key_fields(data)
    for group, keys in (
        (audio, GENERAL_AUDIO),
        (vox, GENERAL_VOX),
        (radio, GENERAL_RADIO),
        (keys_group, tuple(KEY_FIELDS)),
        (voice, GENERAL_VOICE),
    ):
        for key in keys:
            addr, mask, label, options = GENERAL_FIELDS[key]
            raw = data[addr] & mask
            if raw not in options:
                _readonly_text(
                    group, key, label, "Unrecognized value (%d)" % raw
                )
            elif key in KEY_FIELDS and key not in editable_keys:
                _readonly_text(
                    group,
                    key,
                    label,
                    options[raw] + " (unsupported key configuration)",
                )
            elif key == "squelch_level":
                group.append(
                    RadioSetting(
                        key, label, RadioSettingValueInteger(0, 9, raw)
                    )
                )
            else:
                _choice(group, key, label, options.values(), options[raw])
    _readonly_text(
        audio,
        "ptt_proceed_delay",
        "PTT proceed tone delay",
        "%d ms" % _u16(data, 0x4138),
    )
    timer_fields = _zone_timer_fields(data)
    editable_timers = _editable_timer_fields(data)
    if not timer_fields:
        _readonly_text(
            timers,
            "timer_unavailable",
            "Zone timers",
            "Unsupported zone layout; no timer edits",
        )
    for zone in range(1, NUM_ZONES + 1):
        group = RadioSettingGroup("timer_zone%d" % zone, "Zone %d" % zone)
        for key, (addr, mask, label, options) in timer_fields.items():
            if not key.startswith("zone%d_" % zone):
                continue
            raw = data[addr] & mask
            if key not in editable_timers:
                _readonly_text(
                    group,
                    key,
                    label,
                    options.get(raw, "Unrecognized value (%d)" % raw)
                    + " (unsupported timer configuration)",
                )
            else:
                _choice(group, key, label, options.values(), options[raw])
        if len(group):
            timers.append(group)
    return audio, vox, radio, keys_group, voice, timers


def _plan_general_update(data, settings):
    if len(data) != IMAGE_SIZE:
        raise errors.RadioError("Expected complete TK-3701D image")
    _parse_channels(data)
    patch = bytearray(data)
    fields = dict(GENERAL_FIELDS)
    timer_fields = _zone_timer_fields(data)
    fields.update(timer_fields)
    editable_timers = _editable_timer_fields(data)
    seen = set()
    for setting in settings.walk():
        key = setting.get_name()
        if not setting.changed():
            continue
        if key in seen:
            raise errors.RadioError("Duplicate setting %s" % key)
        seen.add(key)
        if (
            key not in fields
            or not setting.value.get_mutable()
            or (key in timer_fields and key not in editable_timers)
        ):
            # Read-only informational settings are never mapped to memory.
            raise errors.RadioError("Setting %s is read-only or unknown" % key)
        addr, mask, label, options = fields[key]
        if data[addr] & mask not in options:
            raise errors.RadioError(
                "Original value of %s is not recognized" % label
            )
        requested = str(setting.value)
        matches = [n for n, s in options.items() if s == requested]
        if len(matches) != 1:
            raise errors.RadioError("Unsupported value for %s" % label)
        patch[addr] = (patch[addr] & ~mask) | matches[0]
    masks = {}
    for addr, mask, _, _ in fields.values():
        masks[addr] = masks.get(addr, 0) | mask
    for i, (before, after) in enumerate(zip(data, patch)):
        if (before ^ after) & ~masks.get(i, 0):
            raise errors.RadioError(
                "Unexpected change outside known settings fields"
            )
    _validate_key_changes(data, patch)
    return bytes(patch)


def _channel_bitmap_address(data, zone, offset, bitmap):
    """Use the zone's one-based bitmap base and record's ordinal slot.

    KPG property 0x10A addresses scan-add at 0x700; 0x15E uses a
    separate bitmap at 0x1190 for VOX. Both use a cleared bit to enable.
    Validate the geometry rather than assuming flat CHIRP numbering.
    """
    ptr = _u32(data, ZONE_TABLE + (zone - 1) * 4)
    start = _u16(data, ptr + 3)
    count = _u16(data, ptr + 5)
    delta = offset - ptr - ZONE_HEADER
    slot, remainder = divmod(delta, RECORD_SIZE)
    bit = start - 1 + slot
    if remainder or not 1 <= start <= 512 or not 0 <= slot < count:
        return None
    if not 0 <= bit < 512:
        return None
    # Guard against malformed zone headers aliasing the same bitmap bit.
    for zi in range(NUM_ZONES):
        if zi == zone - 1:
            continue
        other = _u32(data, ZONE_TABLE + zi * 4)
        if other == 0xFFFFFFFF:
            continue
        if not 0x103F0 <= other <= len(data) - ZONE_HEADER:
            return None
        first = _u16(data, other + 3) - 1
        length = _u16(data, other + 5)
        if not 0 <= first < 512 or first + length > 512:
            return None
        if first <= bit < first + length:
            return None
    return bitmap + bit // 8, 1 << (bit % 8)


def _channel_bitmap(data, zone, offset, bitmap):
    address = _channel_bitmap_address(data, zone, offset, bitmap)
    if address is None:
        return None
    pos, mask = address
    return bool(data[pos] & mask)


def _choice(group, key, label, options, value):
    values = list(options)
    group.append(
        RadioSetting(
            key,
            label,
            RadioSettingValueList(values, current_index=values.index(value)),
        )
    )


BCL_OPTIONS = ("No", "Carrier only", "Incorrect QT/DQT", "Correct QT/DQT")


def _tone_entries(data):
    """Only existing, recognized symmetric table entries are editable."""
    entries = {}
    for number in range(1, TONE_TABLE_COUNT + 1):
        pair = struct.unpack_from("<HH", data, TONE_TABLE + (number - 1) * 4)
        if pair[0] != pair[1]:
            continue
        try:
            kind, value, polarity = _tone(pair[0])
        except errors.RadioError:
            continue
        if kind == "Tone":
            label = "%02d | %.1f Hz" % (number, value)
        elif kind == "DTCS" and polarity == "N":
            label = "%02d | D%03dN" % (number, value)
        else:
            continue
        entries[number] = (pair, kind, value, label)
    return entries


def _tone_table_options(data):
    return {entry[3]: number for number, entry in _tone_entries(data).items()}


def _frequency_selector(frequency, mode):
    limit = 16 if mode == 0x44 else 32
    for code in range(1, limit + 1):
        if _frequency_table_number(code, frequency, mode):
            return code
    raise errors.RadioError(
        "Use an existing %s PMR446 table frequency"
        % ("analog (A01-A16)" if mode == 0x44 else "dPMR (D01-D32)")
    )


def _channel_settings(extra, mem, data, zone, offset, mode, rec):
    scan = _channel_bitmap(data, zone, offset, 0x700)
    if scan is not None:
        mem.skip = "S" if scan else ""
        _readonly_text(extra, "scan_add", "Scan add", "No" if scan else "Yes")
    else:
        _readonly_text(extra, "scan_add", "Scan add", "Unknown bitmap index")
    vox = _channel_bitmap(data, zone, offset, 0x1190)
    if vox is None:
        _readonly_text(
            extra, "channel_vox", "Channel VOX", "Unknown bitmap index"
        )
    else:
        _choice(
            extra,
            "channel_vox",
            "Channel VOX",
            ("Enabled", "Disabled"),
            _enabled(vox),
        )
    # KPG channel property 0x106: BCL uses the low nibble for analog.
    # Do not infer the digital BCL mapping from other digital standards.
    if mode == 0x44:
        raw_bcl = rec[0x15] & 0x0F
        _choice(
            extra,
            "compander",
            "Compander",
            ("Enabled", "Disabled"),
            _enabled(rec[0x31] & 8),
        )
        if raw_bcl < len(BCL_OPTIONS):
            _choice(
                extra,
                "busy_channel_lockout",
                "Busy channel lockout",
                BCL_OPTIONS,
                BCL_OPTIONS[raw_bcl],
            )
        else:
            _readonly_text(
                extra,
                "busy_channel_lockout",
                "Busy channel lockout",
                "Unrecognized value (%d)" % raw_bcl,
            )


def _tone(raw):
    if raw in (0xFFFF, 0):
        return (None, None, None)
    if raw & 0xFE00 == 0x2800:
        code = int(format(raw & 0x1FF, "03o"))
        if code in chirp_common.DTCS_CODES:
            return ("DTCS", code, "N")
    if raw / 10.0 in chirp_common.TONES:
        return ("Tone", raw / 10.0, None)
    raise errors.RadioError("Unknown analog tone encoding 0x%04X" % raw)


UPLOAD_IDENT = bytes.fromhex("50 54 4b 33 37 30 31 44 ff ff 52 ff f9 fe 3f fd")
UPLOAD_FLAG = 0x744
UPLOAD_COMPANDER = 0x11201
UPLOAD_STATE = frozenset((0x758, 0x763, *range(0x780, 0x786)))
UPLOAD_RESET = 0x762
# Observed record geometry. Other layouts are not yet qualified for writing.
CHANNEL_LAYOUT = tuple(
    (z * 16 + c + 1, base + c * RECORD_SIZE, mode)
    for z, (base, mode) in enumerate(
        ((0x10490, 0x44), (0x10B30, 0x11), (0x111D0, 0x44))
    )
    for c in range(16)
)


def _upload_masks(image):
    """Derive editable bit masks from validated record/bitmap positions."""
    masks = {}
    editable_keys = _editable_key_fields(image)
    for key, (addr, mask, _, _) in GENERAL_FIELDS.items():
        if key in KEY_FIELDS and key not in editable_keys:
            continue
        masks[addr] = masks.get(addr, 0) | mask
    timer_fields = _zone_timer_fields(image)
    for key in _editable_timer_fields(image):
        addr, mask, _, _ = timer_fields[key]
        masks[addr] = masks.get(addr, 0) | mask
    for row in _parse_channels(image).values():
        zone, _, _, _, _, _, _, _, mode, offset = row
        for i in (*range(6, 14), 0x33):
            masks[offset + i] = 0xFF
        if mode == 0x44:
            for i in (0x0E, 0x0F, 0x10, 0x11, 0x1D):
                masks[offset + i] = 0xFF
            masks[offset + 0x15] = 0x0F
            masks[offset + 0x31] = 8
        else:
            masks[offset + COMMON_ID_OFFSET] = 0xFF
        for bitmap in (0x700, 0x1190):
            pos = _channel_bitmap_address(image, zone, offset, bitmap)
            if pos is None:
                raise errors.RadioError("Unsupported channel bitmap geometry")
            addr, mask = pos
            masks[addr] = masks.get(addr, 0) | mask
    return masks


LOW_REGIONS = {
    "general-settings": (0x1150, 0x1190),
    "scan-bitmap": (0x700, 0x740),
    "channel-vox-bitmap": (0x1190, 0x11D0),
}
FLASH_REGIONS = {
    4: (0x4000, 0x5000),
    16: (0x10000, 0x11000),
    17: (0x11000, 0x12000),
}
# Restrict beta uploads to the block geometry observed on both radios.
# This is a layout guard, not a radio-specific image hash.
FLASH_OCCUPIED = {
    4: tuple(range(12)),
    16: (0, *range(3, 16)),
    17: tuple(range(8)),
}
# Stored identifiers observed on both radios, not a firmware-version query.
PROFILE_MARKERS = {
    0x36F1: b"1.01\x00",
    0x3700: b"T1.05",
    0x3711: b"KPG202D",
}
PROFILE_ZONE_POINTERS = (0x103F0, 0x10A90, 0x11130)
UPLOAD_FINAL = bytes.fromhex("01 df 10 00 ff 00 00 00")


def _upload_validate_state(image):
    if len(image) != IMAGE_SIZE:
        raise errors.RadioError("Incorrect TK-3701D image length")
    if image[0x758] not in (0x00, 0xFF) or image[0x763] not in (1, 2, 3, 0xFF):
        raise errors.RadioError("Unknown runtime status")
    if image[UPLOAD_RESET] not in (1, 0xFF):
        raise errors.RadioError("Unknown value at 0x0762")
    if any(
        not (1 <= c <= 16 or c == 0xFFFF)
        for c in struct.unpack_from("<HHH", image, 0x780)
    ):
        raise errors.RadioError("Unknown runtime channel status")


def _occupied_blocks(image, sector):
    start, end = FLASH_REGIONS[sector]
    return tuple(
        (addr - start) // 256
        for addr in range(start, end, 256)
        if image[addr: addr + 256] != b"\xff" * 256
    )


def _upload_validate_image(image):
    """Fail closed on unknown model, layout, values or programming state."""
    _upload_validate_state(image)
    if image[UPLOAD_FLAG] != 0xFF:
        raise errors.RadioError("Programming flag is not FF; no write allowed")
    if (
        image[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 16]
        != UPLOAD_IDENT
    ):
        raise errors.RadioError("Unsupported exact model identification")
    for addr, marker in PROFILE_MARKERS.items():
        if image[addr: addr + len(marker)] != marker:
            raise errors.RadioError(
                "Unsupported stored version marker at 0x%04X" % addr
            )
    # Accept coherent, packed candidate layouts for diagnostics only.
    # No new hardware layout is automatically promoted to writable.
    pointers = tuple(_u32(image, ZONE_TABLE + 4 * i) for i in range(NUM_ZONES))
    if image[ZONE_TABLE + 4 * NUM_ZONES: 0x103F0] != b"\xff" * (
        0x103F0 - ZONE_TABLE - 4 * NUM_ZONES
    ):
        raise errors.RadioError(
            "Unexpected data between zone table and records"
        )
    cursor = 0x103F0
    base = 1
    absent = False
    for ptr in pointers:
        if ptr == 0xFFFFFFFF:
            absent = True
            continue
        if absent or ptr != cursor or ptr + ZONE_HEADER > 0x12000:
            raise errors.RadioError("Unsupported packed zone layout")
        count = _u16(image, ptr + 5)
        if not 1 <= count <= CHANNELS_PER_ZONE or _u16(image, ptr + 3) != base:
            raise errors.RadioError("Unsupported zone count or bitmap base")
        cursor = ptr + ZONE_HEADER + count * RECORD_SIZE
        if cursor > 0x12000:
            raise errors.RadioError(
                "Zone records exceed supported flash region"
            )
        for slot in range(count):
            if _u16(image, ptr + ZONE_HEADER + slot * RECORD_SIZE) != slot + 1:
                raise errors.RadioError("Unsupported channel ID ordering")
        base += count
    if image[cursor:0x12000] != b"\xff" * (0x12000 - cursor):
        raise errors.RadioError("Unexpected data after packed zone records")
    if _occupied_blocks(image, 4) != FLASH_OCCUPIED[4]:
        raise errors.RadioError(
            "Unsupported general-settings flash block layout"
        )
    if image[0x1FF00:] != b"\xff" * 256:
        raise errors.RadioError("Reserved last flash block is not empty")
    for key, (addr, mask, label, values) in GENERAL_FIELDS.items():
        # Unsupported key groups are opaque, immutable data. Preserve them.
        if key not in KEY_FIELDS and image[addr] & mask not in values:
            raise errors.RadioError("Unrecognized value for %s" % label)
    rows = _parse_channels(image)
    entries = _tone_entries(image)
    for number, row in rows.items():
        zone, _, channel, _, rx, tx, rxtone, txtone, mode, offset = row
        rec = image[offset: offset + RECORD_SIZE]
        if rx != tx or not _frequency_table_number(rec[0x33], rx, mode):
            raise errors.RadioError(
                "Invalid simplex frequency/table selector in channel %d"
                % number
            )
        if mode == 0x44:
            selected = _tone_table_number(image, rec[0x1D], rxtone, txtone)
            if selected not in entries:
                raise errors.RadioError(
                    "Invalid QT/DQT selector or tone pair in channel %d"
                    % number
                )
            if rec[0x15] & 0x0F not in range(len(BCL_OPTIONS)):
                raise errors.RadioError(
                    "Invalid BCL selection in channel %d" % number
                )
        elif not 1 <= rec[COMMON_ID_OFFSET] <= 255:
            raise errors.RadioError(
                "Invalid dPMR Common ID in channel %d" % number
            )
        for bitmap in (0x700, 0x1190):
            if _channel_bitmap_address(image, zone, offset, bitmap) is None:
                raise errors.RadioError(
                    "Unexpected bitmap geometry in channel %d" % number
                )
    qualified = (
        pointers == PROFILE_ZONE_POINTERS
        and tuple((n, r[9], r[8]) for n, r in sorted(rows.items()))
        == CHANNEL_LAYOUT
        and all(_u16(image, ptr + 5) == 16 for ptr in PROFILE_ZONE_POINTERS)
        and all(
            _occupied_blocks(image, sector) == expected
            for sector, expected in FLASH_OCCUPIED.items()
        )
    )
    return qualified


def _upload_plan_regions(before, goal):
    """Build and validate every intermediate image and packet before writes."""
    diffs = {i for i, (x, y) in enumerate(zip(before, goal)) if x != y}
    regions = [
        ("sector-%d" % sector, start, end, sector)
        for sector, (start, end) in sorted(FLASH_REGIONS.items())
    ]
    regions.extend(
        (name, start, end, None)
        for name, (start, end) in sorted(
            LOW_REGIONS.items(), key=lambda item: item[1][0]
        )
    )
    plans = []
    current = before
    for name, start, end, sector in regions:
        changed = sorted(i for i in diffs if start <= i < end)
        if not changed:
            continue
        diffs.difference_update(changed)
        target = current[:start] + goal[start:end] + current[end:]
        erase = sector is not None and any(
            (current[i] ^ target[i]) & target[i] for i in changed
        )
        erased = (
            current[:start] + b"\xff" * 4096 + current[end:] if erase else None
        )
        blocks = []
        low_payload = None
        if sector is None:
            data = target[start:end]
            low_payload = (
                struct.pack(">IHH", start, 0, len(data))
                + data
                + bytes([sum(data) & 255])
            )
        else:
            addrs = (
                range(start, end, 256)
                if erase
                else sorted({(i // 256) * 256 for i in changed})
            )
            blocks = [
                (
                    addr,
                    target[addr: addr + 256],
                    _upload_payload(addr, target[addr: addr + 256]),
                )
                for addr in addrs
                if target[addr: addr + 256] != b"\xff" * 256
            ]
            expected_count = (
                len(_occupied_blocks(target, sector)) if erase else len(addrs)
            )
            if len(blocks) != expected_count:
                raise errors.RadioError(
                    "Unexpected number of restoration blocks"
                )
        plans.append(
            dict(
                name=name,
                start=start,
                end=end,
                sector=sector,
                before=current,
                target=target,
                erased=erased,
                blocks=blocks,
                low_payload=low_payload,
                erase_data=struct.pack(">H2x", sector) if erase else None,
            )
        )
        current = target
    if diffs or current != goal or not plans:
        raise errors.RadioError("Unsupported memory region or incomplete plan")
    return plans


def _upload_check(
    expected, actual, *, allow_flag=False, allow_model_missing=False
):
    _upload_validate_state(actual)
    a = bytearray(expected)
    for i in UPLOAD_STATE | {UPLOAD_RESET}:
        a[i] = actual[i]
    if allow_flag and actual[UPLOAD_FLAG] in (0, 0xFF):
        a[UPLOAD_FLAG] = actual[UPLOAD_FLAG]
    if (
        allow_model_missing
        and actual[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 16]
        == b"\xff" * 16
    ):
        a[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 16] = b"\xff" * 16
    if bytes(a) != actual:
        diff = [i for i, (x, y) in enumerate(zip(a, actual)) if x != y]
        raise errors.RadioError(
            "Unexpected configuration difference(s): "
            + ", ".join("0x%05X" % i for i in diff[:12])
        )
    LOG.debug("Verified complete image against expected configuration")


def _upload_payload(addr, data):
    if (
        addr % 256
        or not any(
            start <= addr < end for start, end in FLASH_REGIONS.values()
        )
        or len(data) != 256
    ):
        raise errors.RadioError("Invalid sector block address or length")
    idx = (addr - 0x2000) // 256
    return (
        struct.pack(">HBB", idx, 1, 0)
        + data
        + bytes(3)
        + bytes([sum(data) & 255])
    )


def _upload_read_block(session, index):
    result = session._exchange(0x51, struct.pack(">H2x", index), True)
    if len(result) < 5 or int.from_bytes(result[:2], "big") != index:
        raise errors.RadioError("Incorrect block readback index")
    if len(result) == 264 and result[2] == 1:
        block = result[4:260]
        if (sum(block) & 255) != result[263]:
            raise errors.RadioError("Incorrect block readback checksum")
    elif len(result) == 8 and result[2] == 0x10:
        block = bytes([result[4]]) * 256
    else:
        raise errors.RadioError("Unknown block readback format")
    return block


def _upload_write_once(session, command, payload, pending):
    # All writes must have been generated from the exact validated target;
    # remove authorization BEFORE sending so no retry is possible.
    if session.cipher is None or (command, payload) not in pending:
        raise errors.RadioError("Unapproved or repeated hardware write")
    pending.remove((command, payload))
    body = _make_body(command, payload)
    body = session.cipher.encrypt(body + bytes((-len(body)) % 8))
    frame = CRYPT_MAGIC + struct.pack(">H", len(body)) + body
    LOG.debug("TX write 0x%04X, %d bytes", command, len(payload))
    p = session.pipe
    p.timeout = 20 if command == 0x50 else 10
    try:
        written = p.write(frame)
        # CHIRP serialtrace.SerialTrace.write calls the underlying pyserial
        # write but does not return the byte count. None is not an ACK:
        # flush and require the exact validated radio response below.
        # If a transport does return a byte count, a short write still fails.
        if written is not None and (
            type(written) is not int or written != len(frame)
        ):
            raise errors.RadioError(
                "Incomplete write: transport returned %r for %d bytes"
                % (written, len(frame))
            )
        LOG.debug(
            "Write result %r; awaiting exact radio ACK 0x%04X",
            written,
            command,
        )
        p.flush()
        hdr = session._read_exact(8)
        if hdr[:6] != CRYPT_MAGIC:
            raise errors.RadioError("Unexpected write response header")
        n = int.from_bytes(hdr[6:], "big")
        if not 16 <= n <= 1024 or n % 8:
            raise errors.RadioError("Invalid write response length")
        response = session.cipher.decrypt(session._read_exact(n))
        cmd, status, version, length = struct.unpack_from(">HBB6xH", response)
        if cmd != command or status != 0x10 or version != 1 or length:
            raise errors.RadioError("Write not unambiguously acknowledged")
        LOG.info("ACK 0x%04X", command)
    finally:
        p.timeout = 1.5


def _upload_save(path, data):
    with os.fdopen(
        os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
    ) as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    if path.read_bytes() != data:
        raise errors.RadioError("Backup readback failed: %s" % path)


def _upload_radio(session, desired, report, backup_root=None):
    """Bounded upload. Both configurations are validated before any write."""
    if not _upload_validate_image(desired):
        raise errors.RadioError(
            "Candidate channel layout: upload blocked pending hardware "
            "qualification"
        )
    report("Checking supported TK-3701D profile", 0)
    session.enter()
    if session.ident != UPLOAD_IDENT:
        raise errors.RadioError("Unexpected exact live model identification")

    def capture(message, start, end):
        return session.download(
            lambda n: report(
                message, start + int((end - start) * n / IMAGE_SIZE)
            )
        )

    before = capture("Reading full live configuration", 0, 25)
    if not _upload_validate_image(before):
        raise errors.RadioError(
            "Candidate live layout: upload blocked pending hardware "
            "qualification"
        )
    masks = _upload_masks(before)
    if masks != _upload_masks(desired):
        raise errors.RadioError(
            "Editable field geometry differs from live radio"
        )
    goal = bytearray(before)
    for addr, mask in masks.items():
        goal[addr] = (before[addr] & ~mask) | (desired[addr] & mask)
    goal = bytes(goal)
    # Compare immutable bytes even on the no-op path. A file from another
    # device must never be treated as a successful upload. Runtime status
    # is intentionally excluded; live state is never imported from a file.
    try:
        _upload_check(goal, desired)
    except errors.RadioError as exc:
        raise errors.RadioError(
            "Image does not match the connected radio outside editable "
            "fields. "
            "Download a fresh image from this radio and edit that image. "
            "Cross-radio cloning is not supported. %s" % exc
        ) from exc
    _validate_key_changes(before, goal)
    if goal == before:
        report("No supported changes; no configuration write", 100)
        return
    if not _upload_validate_image(goal):
        raise errors.RadioError(
            "Target image no longer matches the qualified profile"
        )
    plans = _upload_plan_regions(before, goal)
    if goal[0x1FF00:] != b"\xff" * 256:
        raise errors.RadioError("Last flash block is not empty")
    model = goal[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 16]
    model_data = (
        struct.pack(">IHH", MODEL_SIGNATURE_OFFSET, 0, 16)
        + model
        + bytes([sum(model) & 255])
    )
    packets = [(0x54, UPLOAD_FINAL), (0xF0, bytes(4))]
    any_erase = any(plan["erased"] is not None for plan in plans)
    if any_erase:
        packets.append((0x56, model_data))
    for plan in plans:
        if plan["erase_data"] is not None:
            packets.append((0x50, plan["erase_data"]))
        if plan["low_payload"] is not None:
            packets.append((0x56, plan["low_payload"]))
        packets.extend((0x54, payload) for _, _, payload in plan["blocks"])
    pending = set(packets)
    if len(pending) != len(packets):
        raise errors.RadioError("Duplicate write authorization")
    root = (
        Path(backup_root)
        if backup_root is not None
        else Path.home() / "tk3701d-chirp-backups"
    )
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    out = root / ("upload_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    out.mkdir(mode=0o700, exist_ok=False)
    diffs = [i for i, (x, y) in enumerate(zip(before, goal)) if x != y]
    LOG.info(
        "TK-3701D backup: %s; regions %s; changed bytes: %d",
        out,
        ", ".join(p["name"] for p in plans),
        len(diffs),
    )
    backs = {
        "before.bin": before,
        "expected.bin": goal,
        "ident.bin": session.ident,
    }
    for i, plan in enumerate(plans, 1):
        prefix = "%02d_%s" % (i, plan["name"])
        plan["prefix"] = prefix
        start, end = plan["start"], plan["end"]
        backs[prefix + "_region_before.bin"] = plan["before"][start:end]
        backs[prefix + "_region_target.bin"] = plan["target"][start:end]
        backs[prefix + "_expected.bin"] = plan["target"]
        if plan["erased"] is not None:
            backs[prefix + "_expected_erased.bin"] = plan["erased"]
    for name, data in backs.items():
        _upload_save(out / name, data)
    if any((out / name).read_bytes() != data for name, data in backs.items()):
        raise errors.RadioError("Backup verification failed")

    def send(command, payload):
        _upload_write_once(session, command, payload, pending)

    try:
        # Flash first, then the low OEM ranges. Never finalize midway.
        # The target for each full read is the cumulative intermediate
        # image, not the ultimate goal until the last region.
        after = before
        allow_flag = False
        for i, plan in enumerate(plans):
            name = plan["name"]
            prefix = plan["prefix"]
            base = 25 + int(53 * i / len(plans))
            limit = 25 + int(53 * (i + 1) / len(plans))
            span = limit - base
            erased = plan["erased"]
            missing = (
                after[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 16]
                == b"\xff" * 16
            )
            _upload_check(
                plan["before"],
                after,
                allow_flag=allow_flag,
                allow_model_missing=missing,
            )
            if erased is not None:
                report(
                    "Erasing only %s (%d/%d)" % (name, i + 1, len(plans)), base
                )
                send(0x50, plan["erase_data"])
                allow_flag = True
                after = capture(
                    "Verifying erase: " + name, base, base + span // 3
                )
                _upload_save(out / (prefix + "_after_erase.bin"), after)
                _upload_check(
                    erased, after, allow_flag=True, allow_model_missing=True
                )
                missing = (
                    after[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 16]
                    == b"\xff" * 16
                )
            if plan["low_payload"] is not None:
                report("Writing " + name, base)
                send(0x56, plan["low_payload"])
                allow_flag = True
            blocks = plan["blocks"]
            for j, (addr, block, payload) in enumerate(blocks):
                index = (addr - 0x2000) // 256
                progress = base + span // 3 + int(span * j / (3 * len(blocks)))
                report(
                    "Writing and verifying block %d (%s)" % (index, name),
                    progress,
                )
                send(0x54, payload)
                received = _upload_read_block(session, index)
                _upload_save(out / ("readback_%03d.bin" % index), received)
                if received != block:
                    raise errors.RadioError("Block %d did not verify" % index)
            after = capture(
                "Verifying full image: " + name, base + 2 * span // 3, limit
            )
            _upload_save(out / (prefix + "_after.bin"), after)
            _upload_check(
                plan["target"],
                after,
                allow_flag=allow_flag,
                allow_model_missing=(erased is not None or missing),
            )
        _upload_save(out / "after_rebuild.bin", after)
        _upload_check(
            goal, after, allow_flag=allow_flag, allow_model_missing=any_erase
        )
        if (
            after[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 16]
            != model
        ):
            if not any_erase:
                raise errors.RadioError("Unexpected missing model record")
            send(0x56, model_data)
            after = capture("Verifying restored model record", 78, 85)
            _upload_save(out / "after_model.bin", after)
        elif any_erase:
            pending.remove((0x56, model_data))  # optional, not needed
        _upload_check(goal, after, allow_flag=allow_flag)
        if after[0x1FF00:] != b"\xff" * 256:
            raise errors.RadioError("Unexpected contents in last block")
        if pending != {(0x54, UPLOAD_FINAL), (0xF0, bytes(4))}:
            raise errors.RadioError(
                "Incomplete write plan; refusing finalization"
            )
        report("Finalizing programming session", 85)
        send(0x54, UPLOAD_FINAL)
        after = capture("Final full configuration check", 86, 98)
        _upload_save(out / "after_last_block.bin", after)
        _upload_check(goal, after)
        send(0xF0, bytes(4))
        report(
            "Verified and closed; power-cycle and download independently", 100
        )
        LOG.info(
            "TK-3701D upload successful; independent verification still "
            "required"
        )
    except BaseException as exc:
        LOG.exception(
            "Experimental upload stopped. DO NOT retry. Backups: %s", out
        )
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise errors.RadioError(
            "Upload may be incomplete. DO NOT retry. "
            "Preserve backup %s. Error: %s" % (out, exc)
        ) from exc


def _image_locked(method):
    @functools.wraps(method)
    def locked(self, *args, **kwargs):
        if self._mmap is None:
            return method(self, *args, **kwargs)
        with self._mmap._tk3701d_lock:
            return method(self, *args, **kwargs)

    return locked


@directory.register
class TK3701DRadio(chirp_common.CloneModeRadio):
    VENDOR = "Kenwood"
    MODEL = "TK-3701D"
    BAUD_RATE = 9600
    _memsize = IMAGE_SIZE
    _zone_number = None

    @classmethod
    def get_prompts(cls):
        prompts = chirp_common.RadioPrompts()
        prompts.info = (
            "TK-3701D v1.0.0-rc1: community release candidate. "
            "Upload requires a supported memory layout and a fresh image "
            "from the same radio. Unknown layouts and cross-radio images "
            "are rejected. Existing channels, audio/squelch/VOX, radio "
            "operation, selected key assignments, voice guidance and zone "
            "timers."
        )
        prompts.pre_download = (
            "1. Turn the TK-3701D off.\n"
            "2. Connect its programming cable.\n"
            "3. Turn the radio on, then click OK.\n"
            "4. Power-cycle the radio after the download or any error."
        )
        prompts.pre_upload = (
            "RELEASE CANDIDATE: use a spare/test radio only.\n"
            "Download this radio first; edit its own image. Cross-radio "
            "cloning "
            "is blocked. Only the observed 3-zone, 48-channel layout with "
            "known version markers is qualified for this release candidate.\n"
            "Supported edits: existing channels, Audio/Squelch/VOX, Radio "
            "operation, selected key assignments, voice guidance and zone "
            "timers. "
            "Multiple known memory regions may be updated in one session. "
            "Hardware coverage "
            "is limited to the tested spare radio. Upload can erase sectors "
            "4, 16 or 17. Hardware damage or "
            "configuration loss remains possible.\n"
            "Turn the radio off and back on before clicking OK. "
            "Do not disconnect or power off during the upload. "
            "A full backup is saved in ~/tk3701d-chirp-backups before "
            "writing. "
            "After success, power-cycle and download independently. "
            "If upload fails, do NOT retry; preserve the backup and log."
        )
        return prompts

    @_image_locked
    def get_features(self):
        rf = chirp_common.RadioFeatures()
        is_parent = self._zone_number is None
        rf.memory_bounds = (
            1,
            NUM_ZONES * CHANNELS_PER_ZONE if is_parent else CHANNELS_PER_ZONE,
        )
        rf.has_bank = False
        rf.has_settings = is_parent
        rf.has_sub_devices = is_parent
        rf.has_tuning_step = False
        rf.has_nostep_tuning = True
        rf.has_comment = True
        rf.has_name = True
        rf.has_cross = True
        rf.has_rx_dtcs = True
        rf.has_dtcs = True
        rf.has_dtcs_polarity = True
        rf.can_delete = False
        rf.can_odd_split = True
        rf.valid_modes = ["NFM", "DIG"]
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_duplexes = ["", "split", "off"]
        rf.valid_bands = [(446000000, 446200000)]
        rf.valid_tuning_steps = [6.25, 12.5]
        rf.valid_skips = ["", "S"]
        rf.valid_characters = chirp_common.CHARSET_ASCII
        rf.valid_name_length = 19 if is_parent else 16
        # The grid's tone/code choices follow the actual, unchanged table.
        if self._mmap is not None:
            entries = _tone_entries(self._mmap.get_packed())
            ctcss = sorted(
                {entry[2] for entry in entries.values() if entry[1] == "Tone"}
            )
            dtcs = sorted(
                {entry[2] for entry in entries.values() if entry[1] == "DTCS"}
            )
            if ctcss:
                rf.valid_tones = ctcss
            if dtcs:
                rf.valid_dtcs_codes = dtcs
        return rf

    def process_mmap(self):
        data = self._mmap.get_packed()
        if (
            data[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 8]
            != MODEL_SIGNATURE
        ):
            raise errors.RadioError("Image is not a recognized TK-3701D")
        self._channels = _parse_channels(data)
        if not hasattr(self._mmap, "_tk3701d_lock"):
            self._mmap._tk3701d_lock = threading.RLock()

    @_image_locked
    def save_mmap(self, filename):
        # A zone view shares the complete image. Save it with the parent
        # model metadata, not an unregistered "Zone n" variant.
        if self._zone_number is not None:
            parent = TK3701DRadio(self._mmap)
            parent.metadata = self.metadata
            return parent.save_mmap(filename)
        return super().save_mmap(filename)

    @_image_locked
    def get_sub_devices(self):
        if self._zone_number is not None or self._mmap is None:
            return []
        devices = []
        data = self._mmap.get_packed()
        for zone in range(1, NUM_ZONES + 1):
            ptr = _u32(data, ZONE_TABLE + (zone - 1) * 4)
            if ptr == 0xFFFFFFFF:
                continue
            # A single cloned image is shared; no additional serial session.
            sub = _ZONE_CLASSES[zone - 1](self._mmap)
            sub.metadata = self.metadata
            devices.append(sub)
        return devices

    def _flat_number(self, number):
        maximum = (
            NUM_ZONES * CHANNELS_PER_ZONE
            if self._zone_number is None
            else CHANNELS_PER_ZONE
        )
        if not isinstance(number, int) or not 1 <= number <= maximum:
            raise errors.InvalidMemoryLocation("Invalid TK-3701D channel")
        if self._zone_number is None:
            return number
        return (self._zone_number - 1) * CHANNELS_PER_ZONE + number

    @_image_locked
    def get_settings(self):
        """General settings and read-only information."""
        if self._mmap is None:
            return RadioSettings()
        data = self._mmap.get_packed()
        self._channels = _parse_channels(data)
        info = RadioSettingGroup("image_info", "Radio / image information")
        _readonly_text(
            info, "driver_version", "Driver version", DRIVER_VERSION
        )
        try:
            qualified = _upload_validate_image(data)
        except errors.RadioError as exc:
            access = "Upload blocked: %s" % exc
        else:
            access = (
                "Supported RC profile; fresh same-radio image required"
                if qualified
                else (
                    "Candidate layout; upload blocked pending hardware "
                    "qualification"
                )
            )
        _readonly_text(info, "access", "Upload compatibility", access)
        _readonly_text(
            info,
            "model",
            "Model identification",
            _name(data[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 8]),
        )
        _readonly_text(
            info, "model_label", "Stored model name", _name(data[0x620:0x62C])
        )
        _readonly_text(info, "image_size", "Image size (bytes)", len(data))
        _readonly_text(
            info,
            "program_marker",
            "Programming software marker",
            _name(data[0x3711:0x3720]),
        )
        _readonly_text(
            info,
            "version_marker_a",
            "Stored version marker A",
            _name(data[0x36F1:0x36F8]),
        )
        _readonly_text(
            info,
            "version_marker_b",
            "Stored version marker B",
            _name(data[0x3700:0x3708]),
        )
        _readonly_text(
            info,
            "identified_channels",
            "Configured channels",
            len(self._channels),
        )
        zones = RadioSettingGroup("zones", "Zones")
        for zone in range(1, NUM_ZONES + 1):
            ptr = _u32(data, ZONE_TABLE + (zone - 1) * 4)
            if ptr == 0xFFFFFFFF:
                continue
            entries = [r for r in self._channels.values() if r[0] == zone]
            label = _name(data[ptr + 7: ptr + 23]) or "ZONE %d" % zone
            nfm = sum(r[8] == 0x44 for r in entries)
            dig = sum(r[8] == 0x11 for r in entries)
            _readonly_text(
                zones,
                "zone%d" % zone,
                "Zone %d" % zone,
                "%s | %d analog / %d digital" % (label, nfm, dig),
            )
        diagnostic = RadioSettingGroup("status", "Decoding status")
        _readonly_text(
            diagnostic,
            "digital",
            "Digital Common ID",
            "Decoded; confirmed on test radio",
        )
        _readonly_text(
            diagnostic,
            "general",
            "General and channel settings",
            "Audio/squelch, VOX, existing channels, radio operation and "
            "selected key assignments tested",
        )
        _readonly_text(
            diagnostic,
            "other",
            "Zone timers / voice guidance",
            "Decoded; hardware verification pending",
        )
        audio, vox, radio, keys, voice, timers = _general_settings(data)
        return RadioSettings(
            info, audio, vox, radio, keys, voice, timers, zones, diagnostic
        )

    @_image_locked
    def set_settings(self, settings):
        if self._zone_number is not None or self._mmap is None:
            raise errors.RadioError(
                "Edit general settings in the main radio image"
            )
        before = bytes(self._mmap.get_packed())
        target = _plan_general_update(before, settings)
        if bytes(self._mmap.get_packed()) != before:
            raise errors.RadioError("Image changed during validation")
        for i, (x, y) in enumerate(zip(before, target)):
            if x != y:
                self._mmap[i] = y
        LOG.info("Offline general settings edit; no serial IO")

    def sync_in(self):
        if self._zone_number is not None:
            raise errors.RadioError(
                "Download through the main TK-3701D radio."
            )
        status = chirp_common.Status()
        status.msg = "Entering TK-3701D programming mode"
        status.max = IMAGE_SIZE
        status.cur = 0
        self.status_fn(status)
        session = _ReadSession(self.pipe)
        try:
            session.enter()

            def progress(count):
                status.msg = "Reading TK-3701D configuration"
                status.cur = count
                self.status_fn(status)

            data = session.download(progress)
            self._mmap = memmap.MemoryMapBytes(data)
            self.process_mmap()
            LOG.info("TK-3701D read completed: %d bytes", len(data))
        except errors.RadioError:
            raise
        except Exception as exc:
            raise errors.RadioError(
                "TK-3701D download failed: %s" % exc
            ) from exc
        finally:
            # CHIRP owns the port. No untested exit command is transmitted.
            session.cipher = None

    @_image_locked
    def sync_out(self):
        if self._zone_number is not None:
            raise errors.RadioError("Upload through the main TK-3701D radio.")
        if self._mmap is None:
            raise errors.RadioError("No image to upload.")
        desired = bytes(self._mmap.get_packed())
        status = chirp_common.Status()
        status.max = 100

        def report(message, count):
            status.msg = message
            status.cur = count
            self.status_fn(status)

        session = _ReadSession(self.pipe)
        try:
            _upload_radio(session, desired, report)
        except errors.RadioError:
            raise
        except Exception as exc:
            raise errors.RadioError(
                "TK-3701D upload failed: %s" % exc
            ) from exc
        finally:
            session.cipher = None

    def _plan_memory_update(self, memory):
        """Construct and validate a patch, without touching the live map.

        No record creation, mode change, split/offset change, arbitrary
        frequency, or global/lock adjustment. Validate all changes before
        applying even one byte. Unknown field values are preserved.
        """
        if self._mmap is None:
            raise errors.RadioError("Read or open a radio image first")
        original = self._mmap.get_packed()
        if (
            original[MODEL_SIGNATURE_OFFSET: MODEL_SIGNATURE_OFFSET + 8]
            != MODEL_SIGNATURE
        ):
            raise errors.RadioError(
                "Image model signature does not match TK-3701D"
            )
        self._channels = _parse_channels(original)
        number = self._flat_number(memory.number)
        row = self._channels.get(number)
        if row is None:
            raise errors.RadioError("Adding channels is not supported")
        old = self.get_memory(memory.number)
        if memory.empty:
            raise errors.RadioError("Deleting channels is not supported")
        for field in old.immutable:
            # These are derived displays of the current programmed data.
            # Ignore incoming values, including older values used by Undo;
            # they cannot be independently encoded by the editor.
            if field in ("rtone", "rx_dtcs", "comment"):
                continue
            if getattr(memory, field) != getattr(old, field):
                raise errors.RadioError("Field %s is read-only" % field)

        zone, _, _, _, rx, tx, rxtone, txtone, mode, offset = row
        rec = bytearray(original[offset: offset + RECORD_SIZE])
        patch = bytearray(original)
        if memory.freq != rx:
            if tx != rx or not _frequency_table_number(rec[0x33], rx, mode):
                raise errors.RadioError(
                    "Cannot edit an unverified frequency record"
                )
            # KPG updates both simplex frequencies and the one-based table
            # selector together (0x06, 0x0A, 0x33).
            if type(memory.freq) is not int:
                raise errors.RadioError(
                    "An integer frequency in Hz is required"
                )
            selector = _frequency_selector(memory.freq, mode)
            struct.pack_into("<II", rec, 6, memory.freq, memory.freq)
            rec[0x33] = selector

        old_extra = {e.get_name(): e for e in old.extra}
        new_extra = {}
        for e in memory.extra:
            key = e.get_name()
            if key in new_extra:
                raise errors.RadioError("Duplicate extra field %s" % key)
            new_extra[key] = e

        def value(key):
            if key not in new_extra:
                return None
            before = old_extra.get(key)
            after = new_extra[key]
            if before is None:
                raise errors.RadioError(
                    "Unsupported channel property %s" % key
                )
            if not before.value.get_mutable():
                if after.value.changed():
                    raise errors.RadioError("Property %s is read-only" % key)
                return None  # calculated display values, never written
            return (
                str(after.value)
                if str(after.value) != str(before.value)
                else None
            )

        # Frequency and scan are regular CHIRP columns. Scan/VOX use
        # shared bitmaps; preserve every bit for the other channels.
        def update_flag(bitmap, asserted):
            address = _channel_bitmap_address(original, zone, offset, bitmap)
            if address is None:
                raise errors.RadioError("Unknown channel bitmap index")
            pos, mask = address
            if asserted:
                patch[pos] |= mask
            else:
                patch[pos] &= ~mask

        if memory.skip != old.skip:
            if memory.skip not in ("", "S"):
                raise errors.RadioError("Unsupported scan selection")
            update_flag(0x700, memory.skip == "S")

        channel_vox = value("channel_vox")
        if channel_vox is not None:
            if channel_vox not in ("Enabled", "Disabled"):
                raise errors.RadioError("Unknown VOX selection")
            update_flag(0x1190, channel_vox == "Disabled")

        if mode == 0x44:
            # Standard TSQL/DTCS fields or the per-channel QT/DQT
            # dropdown both select from the same existing table.
            entries = _tone_entries(original)
            entry_no = _tone_table_number(original, rec[0x1D], rxtone, txtone)
            selected = value("tone_table")
            columns_changed = (
                memory.tmode != old.tmode
                or (memory.tmode == "TSQL" and memory.ctone != old.ctone)
                or (memory.tmode == "DTCS" and memory.dtcs != old.dtcs)
            )
            requested = None
            if (
                not columns_changed
                and selected is None
                and (memory.ctone != old.ctone or memory.dtcs != old.dtcs)
            ):
                raise errors.RadioError(
                    "Select the tone mode or use the QT/DQT dropdown"
                )
            if selected is not None:
                requested = _tone_table_options(original).get(selected)
                if requested is None:
                    raise errors.RadioError("Unknown QT/DQT table selection")
            if columns_changed:
                if memory.tmode == "TSQL":
                    preferred = ("Tone", memory.ctone)
                elif memory.tmode == "DTCS" and memory.dtcs_polarity == "NN":
                    preferred = ("DTCS", memory.dtcs)
                else:
                    raise errors.RadioError(
                        "Use matching TSQL or normal-polarity DTCS from the "
                        "stored table; "
                        "tone-off, split tones and new table entries are not "
                        "yet editable"
                    )
                matches = [
                    n
                    for n, entry in entries.items()
                    if entry[1:3] == preferred
                ]
                if not matches:
                    raise errors.RadioError(
                        "Tone not in this radio's QT/DQT table; "
                        "use the channel properties dropdown"
                    )
                if requested is not None and requested not in matches:
                    raise errors.RadioError(
                        "Tone columns conflict with QT/DQT table selection"
                    )
                requested = requested if requested is not None else matches[0]
            if requested is not None:
                if entry_no not in entries:
                    raise errors.RadioError(
                        "Original QT/DQT selector is unverified"
                    )
                # RX and TX tone words are symmetric and a single selector
                # points at the existing pair; never edit the shared table.
                struct.pack_into("<HH", rec, 0x0E, *entries[requested][0])
                rec[0x1D] = requested
            compander = value("compander")
            if compander is not None:
                if compander not in ("Enabled", "Disabled"):
                    raise errors.RadioError("Unknown compander selection")
                rec[0x31] = (rec[0x31] & ~8) | (
                    8 if compander == "Disabled" else 0
                )
            bcl = value("busy_channel_lockout")
            if bcl is not None:
                if bcl not in BCL_OPTIONS:
                    raise errors.RadioError(
                        "Unknown Busy Channel Lockout selection"
                    )
                if bcl in BCL_OPTIONS[2:] and (
                    rec[0x0E:0x10] in (b"\xff\xff", b"\0\0")
                ):
                    raise errors.RadioError(
                        "Tone-based lockout requires an analog tone"
                    )
                rec[0x15] = (rec[0x15] & 0xF0) | BCL_OPTIONS.index(bcl)
        else:
            common_id = value("common_id")
            if common_id is not None:
                try:
                    cid = int(common_id)
                except (ValueError, TypeError):
                    raise errors.RadioError("Common ID must be an integer")
                if not 1 <= cid <= 255:
                    raise errors.RadioError("Common ID must be 1-255")
                rec[COMMON_ID_OFFSET] = cid

        # Fail closed for unknown extra properties. Read-only calculated
        # fields may have changed display text but cannot modify the image.
        for key in new_extra:
            value(key)

        patch[offset: offset + RECORD_SIZE] = rec
        candidate = bytes(patch)
        # Reparse before committing, and verify layout did not move.
        new_rows = _parse_channels(candidate)
        if set(new_rows) != set(self._channels):
            raise errors.RadioError("Channel layout changed unexpectedly")
        for n in self._channels:
            if n != number and new_rows[n] != self._channels[n]:
                raise errors.RadioError("Another channel changed unexpectedly")

        # Narrow byte allowlist. Check before committing to the shared map.
        allowed = {offset + x for x in range(6, 14)} | {offset + 0x33}
        if mode == 0x44:
            allowed |= {
                offset + x for x in (0x0E, 0x0F, 0x10, 0x11, 0x1D, 0x15, 0x31)
            }
        else:
            allowed.add(offset + COMMON_ID_OFFSET)
        for bitmap in (0x700, 0x1190):
            address = _channel_bitmap_address(original, zone, offset, bitmap)
            if address is not None:
                pos, mask = address
                if (candidate[pos] ^ original[pos]) & ~mask:
                    raise errors.RadioError(
                        "Another channel's bitmap bit changed"
                    )
                allowed.add(pos)
        changes = [
            (i, byte)
            for i, byte in enumerate(candidate)
            if byte != original[i]
        ]
        if any(i not in allowed for i, _ in changes):
            raise errors.RadioError(
                "Unexpected change outside editable channel fields"
            )
        return original, changes, new_rows

    @_image_locked
    def validate_memory(self, memory):
        try:
            self._plan_memory_update(memory)
        except (
            errors.RadioError,
            errors.InvalidMemoryLocation,
            ValueError,
            TypeError,
            KeyError,
        ) as exc:
            return [chirp_common.ValidationError(str(exc))]
        return []

    @_image_locked
    def set_memory(self, memory):
        original, changes, new_rows = self._plan_memory_update(memory)
        if self._mmap.get_packed() != original:
            raise errors.RadioError(
                "Image changed during validation; reload the channel"
            )
        # Update the shared map in place, not a new MemoryMapBytes object.
        # Parent and zone tabs all see the same changed bytes.
        for position, byte in changes:
            self._mmap[position] = byte
        self._channels = new_rows
        LOG.info(
            "Offline edit, channel %s: %d bytes changed (no serial I/O)",
            memory.number,
            len(changes),
        )

    def erase_memory(self, number):
        raise errors.RadioError(
            "Deleting channels is disabled in this offline editor."
        )

    @_image_locked
    def get_memory(self, number):
        flat_number = self._flat_number(number)
        # Zone instances share bytes, not a cached parse. Refresh every
        # read so that edits made in another view are immediately visible.
        self._channels = _parse_channels(self._mmap.get_packed())
        mem = chirp_common.Memory(number=number)
        row = self._channels.get(flat_number)
        if row is None:
            mem.empty = True
            mem.immutable = [
                "empty",
                "name",
                "freq",
                "offset",
                "duplex",
                "mode",
                "tmode",
                "rtone",
                "ctone",
                "dtcs",
                "rx_dtcs",
                "dtcs_polarity",
                "cross_mode",
                "tuning_step",
                "skip",
                "power",
                "comment",
            ]
            return mem
        zone, label, channel, name, rx, tx, rxtone, txtone, mode, offset = row
        name = chirp_common.sanitize_string(name or "CH %d" % channel)
        mem.name = (
            ("Z%d %s" % (zone, name))[:19]
            if self._zone_number is None
            else name[:16]
        )
        mem.freq = rx
        mem.offset = 0
        if tx == 0xFFFFFFFF:
            mem.duplex = "off"
        elif tx != rx:
            mem.duplex = "split"
            mem.offset = tx
        else:
            mem.duplex = ""
        mem.mode = "NFM" if mode == 0x44 else "DIG"
        mem.tuning_step = 12.5 if mode == 0x44 else 6.25
        mem.comment = "%s / channel %d" % (label, channel)
        data = self._mmap.get_packed()
        rec = data[offset: offset + RECORD_SIZE]
        # Give inactive alternate-tone columns a valid default. This also
        # lets CHIRP change TSQL <-> DTCS without an invalid intermediate
        # value such as D023, which is not present in the stock table.
        entries = _tone_entries(data)
        ctcss = [entry[2] for entry in entries.values() if entry[1] == "Tone"]
        dtcs = [entry[2] for entry in entries.values() if entry[1] == "DTCS"]
        if ctcss and mem.ctone not in ctcss:
            mem.ctone = ctcss[0]
            mem.rtone = ctcss[0]
        if dtcs and mem.dtcs not in dtcs:
            mem.dtcs = dtcs[0]
            mem.rx_dtcs = dtcs[0]
        tone_table = None
        freq_table = _frequency_table_number(rec[0x33], rx, mode)
        if freq_table:
            mem.comment += " | Table %s" % freq_table
        extra = RadioSettingGroup("extra", "Channel information")
        if freq_table:
            _readonly_text(
                extra, "frequency_table", "Frequency table", freq_table
            )
        if mode == 0x44:
            try:
                chirp_common.split_tone_decode(
                    mem, _tone(txtone), _tone(rxtone)
                )
                if mem.tmode == "TSQL":
                    mem.rtone = mem.ctone
                elif mem.tmode == "DTCS":
                    mem.rx_dtcs = mem.dtcs
            except errors.RadioError:
                mem.comment += " | Analog tone encoding not understood"
            tone_table = _tone_table_number(data, rec[0x1D], rxtone, txtone)
            if tone_table is not None:
                mem.comment += " | QT/DQT %d" % tone_table
                entries = _tone_entries(data)
                if tone_table in entries:
                    _choice(
                        extra,
                        "tone_table",
                        "QT/DQT table",
                        _tone_table_options(data),
                        entries[tone_table][3],
                    )
                else:
                    _readonly_text(
                        extra, "tone_table", "QT/DQT table", tone_table
                    )
        else:
            common_id = rec[COMMON_ID_OFFSET]
            if 1 <= common_id <= 255:
                mem.comment += " | dPMR Common ID %d" % common_id
                extra.append(
                    RadioSetting(
                        "common_id",
                        "Common ID",
                        RadioSettingValueInteger(1, 255, common_id),
                    )
                )
            else:
                mem.comment += " | dPMR Common ID unknown"
                _readonly_text(
                    extra,
                    "common_id",
                    "Common ID",
                    "Unrecognized value %d" % common_id,
                )
            # Analogue QT/DQT data remains in digital records and is not
            # displayed as active signaling. Common ID is a separate byte.
        _channel_settings(extra, mem, data, zone, offset, mode, rec)
        mem.extra = extra
        mem.immutable = [
            "empty",
            "name",
            "offset",
            "duplex",
            "mode",
            "rtone",
            "rx_dtcs",
            "dtcs_polarity",
            "cross_mode",
            "tuning_step",
            "power",
            "comment",
        ]
        if not freq_table or rx != tx:
            mem.immutable.append("freq")
        if mode != 0x44 or tone_table not in _tone_entries(data):
            mem.immutable.extend(("tmode", "ctone", "dtcs"))
        if _channel_bitmap_address(data, zone, offset, 0x700) is None:
            mem.immutable.append("skip")
        return mem

    @_image_locked
    def get_raw_memory(self, number):
        self._channels = _parse_channels(self._mmap.get_packed())
        row = self._channels.get(self._flat_number(number))
        if row is None:
            return "Empty channel"
        start = row[-1]
        data = self._mmap.get_packed()[start: start + RECORD_SIZE]
        return "Channel record at 0x%05X: %s" % (start, data.hex(" "))


# Distinct class-level variants let CHIRP enumerate and test every zone.
# These are views of a registered parent, not independent radio models.
class _Zone1Radio(TK3701DRadio):
    VARIANT = "Zone 1"
    _zone_number = 1


class _Zone2Radio(TK3701DRadio):
    VARIANT = "Zone 2"
    _zone_number = 2


class _Zone3Radio(TK3701DRadio):
    VARIANT = "Zone 3"
    _zone_number = 3


_ZONE_CLASSES = (_Zone1Radio, _Zone2Radio, _Zone3Radio)
