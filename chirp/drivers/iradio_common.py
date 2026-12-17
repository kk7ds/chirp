# Copyright 2023 Jim Unroe <rock.unroe@gmail.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""common function for iRadio (or similar) radios"""

import logging
import struct

from chirp import checksum, errors, util

LOG = logging.getLogger(__name__)

CMD_ACK = b"\x06"


def enter_programming_mode(serial, magic, timeout=0.25):
    previous_timeout = serial.timeout
    serial.timeout = timeout

    try:
        for attempt in range(0, 5):
            serial.write(magic)
            ack = serial.read(1)

            if ack == CMD_ACK:
                return

            if not ack and attempt == 4:
                raise errors.RadioNoResponse()

            LOG.debug(f"Attempt #{attempt + 1} failed, trying again")

        # retries all failed, raise error
        msg = "The radio did not accept program mode after five tries.\n"
        msg += "Check you interface cable and power cycle your radio."
        raise errors.RadioError(msg)

    finally:
        serial.timeout = previous_timeout


def exit_programming_mode(serial, magic):
    try:
        serial.write(magic)
    except Exception:
        raise errors.RadioError("Radio refused to exit programming mode")


def read_block(serial, block_addr, block_size):
    cmd = struct.pack(">BH", ord(b"R"), block_addr)
    pkt = cmd + bytes([checksum.checksum_8bit(cmd)])

    try:
        serial.write(pkt)
        response = serial.read(3 + block_size + 1)
    except Exception as exc:
        LOG.error("Failed to read block at 0x%04x: %s", block_addr, exc)
        raise errors.RadioError("Failed to read block from radio")

    if not response:
        LOG.error("No response reading block at 0x%04x", block_addr)
        raise errors.RadioNoResponse()
    if len(response) != 3 + block_size + 1:
        LOG.error("Short read at 0x%04x: got %i bytes, expected %i",
                  block_addr, len(response), 3 + block_size + 1)
        raise errors.RadioError("Failed to read block from radio")
    if response[:3] != cmd:
        LOG.error("Unexpected header at 0x%04x: %s",
                  block_addr, util.hexprint(response[:3]))
        raise errors.RadioError("Failed to read block from radio")
    if response[-1] != checksum.checksum_8bit(response[:-1]):
        LOG.error("Checksum mismatch reading block at 0x%04x", block_addr)
        raise errors.RadioError("Block failed checksum")

    return response[3:-1]


def write_block(serial, block_addr, data, cmd_byte=ord(b"W")):
    cmd = struct.pack(">BH", cmd_byte, block_addr)
    pkt = cmd + data + bytes([checksum.checksum_8bit(cmd + data)])

    try:
        serial.write(pkt)
        ack = serial.read(1)
    except Exception as exc:
        LOG.error("Failed to write block at 0x%04x: %s", block_addr, exc)
        raise errors.RadioError("Failed to send block to radio")

    if not ack:
        LOG.error("No response writing block at 0x%04x", block_addr)
        raise errors.RadioNoResponse()
    if ack != CMD_ACK:
        LOG.error("Unexpected ACK writing block at 0x%04x: %r",
                  block_addr, ack)
        raise errors.RadioError("Radio refused block write")
