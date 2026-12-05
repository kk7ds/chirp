# Radtel RT-950 Pro driver for CHIRP
#
# Copyright 2025 Nathan G. Barguss - 2E0NBS (original driver)
# Copyright 2026 PE1HVH (zones, zone names, 990 channels, settings, APRS)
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

"""CHIRP driver for the Radtel RT-950 Pro.

This single-file driver lets CHIRP read and write the Radtel RT-950 Pro
handheld over its USB programming cable. It targets firmware with
990 channels in 10 zones of 99 channels (vendor CPS v1.2.1 and later,
firmware 0.24 and later).

Memory layout (confirmed on hardware):

    0x0000-0x7BBF  990 channels x 32 bytes = 10 zones x 99 channels
    0x7BC0-0x7FFF  unused; kept verbatim in the image, never written to
                   the radio
    0x8000         VFO A/B/C            (0x100 bytes, 96 used)
    0x9000         function settings    (0x100 bytes, 96 used)
    0xA000         DTMF settings        (0x200 bytes, 384 used)
    0xB000         modulation params    (0x200 bytes, 256 used)
    0xC000-0xC09F  10 zone names x 16 bytes (read as 0xC000-0xC0FF)
    0xD000         modulation names     (0x300 bytes)
    APRS           separate space: read command 0x54, write command 0x58

Zone *z*, channel *k* (both 1-based) is 1-based slot ``(z - 1) * 99 + k``,
i.e. ``RadioImage.channels[(z - 1) * 99 + k - 1]`` at byte address
``((z - 1) * 99 + k - 1) * 32``.

The vendor CPS setting *Channel Divide* (function byte 0x9026, measured on
hardware: 0 = *Zone CH Mode*, 1 = *All CH Mode*) only changes how the
radio presents these slots: in Zone CH Mode as 10 zones of 99 channels,
in All CH Mode as one list of channels 1-990 in which channel *n* is slot
*n* (the zones placed one after the other; empty channels stay empty and
are not moved up). The channel memory is the same in both modes. The
driver follows the setting: CHIRP shows ten zone tabs in Zone CH Mode
and a single memory list 1-990 in All CH Mode.

The module is organised in layers, from raw bytes up to CHIRP:

1. Channel records: :class:`ToneSetting`, :class:`ChannelRecord` and the
   BCD/GB2312 codecs for the 32-byte channel structure.
2. Settings sections: dataclasses plus ``parse_*``/``encode_*`` functions
   for the VFO, function, DTMF, modulation and APRS blocks.
3. Settings API: validated getters and setters (``get_*``/``set_*``).
4. Image: :class:`RadioImage`, the parsed form of a complete clone image.
5. Transport: :class:`CloneSerialTransport`, the serial clone protocol
   (``PROGRAMBT9000U`` handshake and XOR-obfuscated 0x80-byte blocks).
6. CHIRP integration: :class:`RT950ProRadio` and one
   :class:`RT950ProZoneRadio` sub-device per zone.

Unedited channel records, VFO entries and settings blocks are written back
byte-identical. Settings encoders work read-modify-write on the stored
bytes and only rewrite a field whose value was edited; a field byte holding
0xFF is treated as 0 before an edited field is merged into it. Settings
applied in CHIRP only touch the settings that were changed. An edited
channel record is rebuilt from its fields, keeping the unknown high nibbles
of bytes 12-13 (see :meth:`ChannelRecord.to_bytes`).

The module needs CHIRP to work with a radio. Without CHIRP it still
imports (stand-ins for the CHIRP names, for documentation builds), but
:data:`HAVE_CHIRP` is ``False``; ``get_features``, ``get_settings``,
``get_memory`` and ``set_memory`` then raise ``RadioError``, other methods
may fail with ``AttributeError``.

See ``docs/memory-map.md`` and ``docs/protocol.md`` in the repository for
the byte-level reference.

Warning:
    Experimental. Always download from the radio and keep the ``.img``
    as a backup before uploading.
"""

# Design-size checks are disabled module-wide on purpose: the dataclasses
# mirror fixed radio structures field by field, and the settings builders
# mirror the vendor CPS screens. Splitting them would hide the 1:1 mapping
# with the memory map. The dataclasses in this module share their private
# change-tracking state (_raw_bytes, _original_state, _state_tuple) by design.
# pylint: disable=too-many-lines,too-many-instance-attributes
# pylint: disable=too-few-public-methods,too-many-arguments
# pylint: disable=too-many-positional-arguments,too-many-locals
# pylint: disable=too-many-statements,too-many-branches,protected-access

from __future__ import annotations

import logging
import random
import time
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import (
    Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple)

try:
    import serial
except ImportError:  # pragma: no cover - pydoc/doc builds without pyserial
    serial = None  # pylint: disable=invalid-name

__version__ = "0.2.0"
"""Driver version (semantic versioning); equal to the latest entry in
``CHANGELOG.md`` and to the release tag ``v<version>`` on GitHub.

Shown after the module name in the heading of the documentation page
(``docs/build.py``)."""

__all__ = [
    # Channel records
    "ToneMode",
    "ToneSetting",
    "PowerLevel",
    "Bandwidth",
    "Modulation",
    "ChannelRecord",
    # Settings sections
    "VFOSettings",
    "FunctionSettings",
    "DTMFSettings",
    "ModulationChannelEntry",
    "ModulationSettings",
    "APRSSettings",
    "parse_vfo_section",
    "parse_function_section",
    "parse_dtmf_section",
    "parse_modulation_sections",
    "parse_aprs_section",
    "encode_vfo_section",
    "encode_function_section",
    "encode_dtmf_section",
    "encode_modulation_sections",
    "encode_aprs_section",
    # Settings API
    "SettingsError",
    "SettingSpec",
    "CHANNEL_DIVIDE_ZONE",
    "CHANNEL_DIVIDE_ALL",
    "function_keys",
    "get_function_value",
    "set_function_value",
    "aprs_keys",
    "get_aprs_value",
    "set_aprs_value",
    "get_dtmf_current_id",
    "set_dtmf_current_id",
    "get_dtmf_ptt_mode",
    "set_dtmf_ptt_mode",
    "get_dtmf_code_group",
    "set_dtmf_code_group",
    # Image
    "ZONE_COUNT",
    "ZONE_SIZE",
    "CHANNEL_COUNT",
    "CHANNEL_SIZE",
    "CHANNEL_SECTION_BYTES",
    "parse_zone_names",
    "encode_zone_names",
    "RadioImage",
    # Transport
    "CloneSegment",
    "CloneTransportError",
    "CloneSerialConfig",
    "CloneSerialTransport",
    "DEFAULT_SEGMENTS",
    # CHIRP integration
    "MEM_FORMAT",
    "HAVE_CHIRP",
    "VALID_BANDS",
    "RT950ProRadio",
    "RT950ProZoneRadio",
    "RT950ProDriver",
]

# ===========================================================================
# 1. Channel records
# ===========================================================================

LOG = logging.getLogger(__name__ + ".channel")
"""Module logger.

Note: ``LOG`` is rebound to ``logging.getLogger(__name__)`` in section 6.
Functions look ``LOG`` up at call time, so code that uses ``LOG`` directly
logs through that final driver logger. Code that takes a ``logger``
argument uses the logger passed in (``RadioImage`` defaults to
``CHANNEL_LOG``, the transport to ``__name__ + ".transport"``).
"""

_DCS_CODES = [
    "D023N",
    "D025N",
    "D026N",
    "D031N",
    "D032N",
    "D036N",
    "D043N",
    "D047N",
    "D051N",
    "D053N",
    "D054N",
    "D065N",
    "D071N",
    "D072N",
    "D073N",
    "D074N",
    "D114N",
    "D115N",
    "D116N",
    "D122N",
    "D125N",
    "D131N",
    "D132N",
    "D134N",
    "D143N",
    "D145N",
    "D152N",
    "D155N",
    "D156N",
    "D162N",
    "D165N",
    "D172N",
    "D174N",
    "D205N",
    "D212N",
    "D223N",
    "D225N",
    "D226N",
    "D243N",
    "D244N",
    "D245N",
    "D246N",
    "D251N",
    "D252N",
    "D255N",
    "D261N",
    "D263N",
    "D265N",
    "D266N",
    "D271N",
    "D274N",
    "D306N",
    "D311N",
    "D315N",
    "D325N",
    "D331N",
    "D332N",
    "D343N",
    "D346N",
    "D351N",
    "D356N",
    "D364N",
    "D365N",
    "D371N",
    "D411N",
    "D412N",
    "D413N",
    "D423N",
    "D431N",
    "D432N",
    "D445N",
    "D446N",
    "D452N",
    "D454N",
    "D455N",
    "D462N",
    "D464N",
    "D465N",
    "D466N",
    "D503N",
    "D506N",
    "D516N",
    "D523N",
    "D526N",
    "D532N",
    "D546N",
    "D565N",
    "D606N",
    "D612N",
    "D624N",
    "D627N",
    "D631N",
    "D632N",
    "D645N",
    "D654N",
    "D662N",
    "D664N",
    "D703N",
    "D712N",
    "D723N",
    "D731N",
    "D732N",
    "D734N",
    "D743N",
    "D754N",
    "D023I",
    "D025I",
    "D026I",
    "D031I",
    "D032I",
    "D036I",
    "D043I",
    "D047I",
    "D051I",
    "D053I",
    "D054I",
    "D065I",
    "D071I",
    "D072I",
    "D073I",
    "D074I",
    "D114I",
    "D115I",
    "D116I",
    "D122I",
    "D125I",
    "D131I",
    "D132I",
    "D134I",
    "D143I",
    "D145I",
    "D152I",
    "D155I",
    "D156I",
    "D162I",
    "D165I",
    "D172I",
    "D174I",
    "D205I",
    "D212I",
    "D223I",
    "D225I",
    "D226I",
    "D243I",
    "D244I",
    "D245I",
    "D246I",
    "D251I",
    "D252I",
    "D255I",
    "D261I",
    "D263I",
    "D265I",
    "D266I",
    "D271I",
    "D274I",
    "D306I",
    "D311I",
    "D315I",
    "D325I",
    "D331I",
    "D332I",
    "D343I",
    "D346I",
    "D351I",
    "D356I",
    "D364I",
    "D365I",
    "D371I",
    "D411I",
    "D412I",
    "D413I",
    "D423I",
    "D431I",
    "D432I",
    "D445I",
    "D446I",
    "D452I",
    "D454I",
    "D455I",
    "D462I",
    "D464I",
    "D465I",
    "D466I",
    "D503I",
    "D506I",
    "D516I",
    "D523I",
    "D526I",
    "D532I",
    "D546I",
    "D565I",
    "D606I",
    "D612I",
    "D624I",
    "D627I",
    "D631I",
    "D632I",
    "D645I",
    "D654I",
    "D662I",
    "D664I",
    "D703I",
    "D712I",
    "D723I",
    "D731I",
    "D732I",
    "D734I",
    "D743I",
    "D754I",
]
"""DCS codes in radio order.

A tone field with second byte 0x00 stores a DCS code as a 1-based index
into this list: indexes 1-105 are normal polarity (``N``) and 106-210 are
inverted (``I``).
"""


class ToneMode(Enum):
    """Kind of sub-audio tone used by a channel for transmit or receive."""

    OFF = "off"
    """No tone; carrier squelch."""
    CTCSS = "ctcss"
    """Analog sub-audio tone (``ctcss_hz``)."""
    DCS = "dcs"
    """Digital coded squelch (``dcs_code`` and ``dcs_polarity``)."""


@dataclass(slots=True)
class ToneSetting:
    """Transmit or receive tone of one channel or VFO.

    The radio stores a tone in two bytes:

    * ``00 00`` (or ``FF FF``): no tone.
    * ``nn 00``: DCS, ``nn`` is a 1-based index into ``_DCS_CODES``.
    * otherwise: CTCSS in tenths of a hertz, little-endian.

    An instance remembers the bytes it was decoded from. As long as the
    tone is not changed, :meth:`to_bytes` returns those original bytes, so
    unknown encodings survive a read/write cycle unchanged.
    """

    mode: ToneMode
    """Tone kind."""
    ctcss_hz: Optional[float] = None
    """CTCSS frequency in Hz when ``mode`` is CTCSS."""
    dcs_code: Optional[int] = None
    """DCS code as an octal-looking integer (e.g. ``23`` for D023) when
    ``mode`` is DCS.
    """
    dcs_polarity: Optional[str] = None
    """``"N"`` (normal) or ``"I"`` (inverted) for DCS."""
    _raw_bytes: bytes = field(default=b"", repr=False, compare=False)
    """The two bytes this tone was decoded from (empty for a new tone).
    Returned unchanged by :meth:`to_bytes` while the tone is not edited.
    """
    _original_state: Optional[tuple] = field(
        default=None, repr=False, compare=False)
    """``(mode, ctcss_hz, dcs_code, dcs_polarity)`` when the tone was
    created or last encoded; compared with the current state to detect an
    edit.
    """

    def __post_init__(self) -> None:
        """Snapshot the initial state for change tracking."""
        if self._original_state is None:
            object.__setattr__(self, "_original_state", self._state_tuple())

    def _state_tuple(self) -> tuple:
        """Return the user-visible fields as a tuple for change detection.

        Returns:
            tuple: ``(mode, ctcss_hz, dcs_code, dcs_polarity)``.
        """
        return (
            self.mode,
            self.ctcss_hz,
            self.dcs_code,
            self.dcs_polarity,
        )

    @property
    def is_off(self) -> bool:
        """Whether no tone is set (``mode`` is OFF)."""
        return self.mode is ToneMode.OFF

    @classmethod
    def off(cls) -> "ToneSetting":
        """Create a tone setting without a tone.

        Returns:
            ToneSetting: A setting with ``mode`` OFF.
        """
        return cls(ToneMode.OFF)

    @classmethod
    def ctcss(cls, hz: float) -> "ToneSetting":
        """Create a CTCSS tone setting.

        Args:
            hz: CTCSS frequency in hertz, e.g. ``88.5``.

        Returns:
            ToneSetting: A setting with ``mode`` CTCSS.
        """
        return cls(ToneMode.CTCSS, ctcss_hz=hz)

    @classmethod
    def dcs(cls, code: int, polarity: str) -> "ToneSetting":
        """Create a DCS tone setting.

        Args:
            code: DCS code as written, e.g. ``23`` for D023.
            polarity: ``"N"`` or ``"I"`` (case-insensitive).

        Returns:
            ToneSetting: A setting with ``mode`` DCS.
        """
        return cls(ToneMode.DCS, dcs_code=code, dcs_polarity=polarity.upper())

    def to_display(self) -> str:
        """Format the tone the way the CPS shows it.

        Returns:
            str: ``"OFF"``, a CTCSS value such as ``"88.5"`` or a DCS code
            such as ``"D023N"``.
        """
        if self.mode is ToneMode.OFF:
            return "OFF"
        if self.mode is ToneMode.CTCSS and self.ctcss_hz is not None:
            return f"{self.ctcss_hz:.1f}"
        if (self.mode is ToneMode.DCS and self.dcs_code is not None
                and self.dcs_polarity):
            return f"D{self.dcs_code:03}{self.dcs_polarity.upper()}"
        return "OFF"

    def to_bytes(self) -> bytes:
        """Encode the tone into the radio's two-byte format.

        Unchanged tones return the bytes they were decoded from. A DCS or
        CTCSS tone without a code, polarity or frequency encodes as ``00 00``
        (no tone). After encoding, the new bytes become the reference for
        the next change check.

        Returns:
            bytes: Two bytes as stored in a channel or VFO record.

        Raises:
            ValueError: If the DCS code is not in ``_DCS_CODES`` or the
                CTCSS value is not within 0.1-6553.5 Hz.
        """
        current_state = self._state_tuple()
        if (
            self._original_state is not None
            and current_state == self._original_state
            and self._raw_bytes
        ):
            return self._raw_bytes

        if self.mode is ToneMode.OFF:
            result = b"\x00\x00"
        elif (
            self.mode is ToneMode.DCS
            and self.dcs_code is not None
            and self.dcs_polarity
        ):
            token = f"D{self.dcs_code:03}{self.dcs_polarity.upper()}"
            try:
                index = _DCS_CODES.index(token)
            except ValueError as exc:
                raise ValueError(f"Unsupported DCS code {token}") from exc
            result = bytes((index + 1, 0x00))
        elif self.mode is ToneMode.CTCSS and self.ctcss_hz is not None:
            value = int(round(self.ctcss_hz * 10))
            if value <= 0 or value > 0xFFFF:
                raise ValueError(f"CTCSS value out of range: {self.ctcss_hz}")
            result = bytes((value & 0xFF, (value >> 8) & 0xFF))
        else:
            result = b"\x00\x00"

        object.__setattr__(self, "_raw_bytes", result)
        object.__setattr__(self, "_original_state", current_state)
        return result

    @staticmethod
    def from_bytes(raw: bytes) -> "ToneSetting":
        """Decode a two-byte tone field.

        Unknown DCS indexes are logged and decoded as OFF; the original bytes
        are kept, so they are written back unchanged unless the tone is edited.

        Args:
            raw: The two tone bytes from a channel or VFO record.

        Returns:
            ToneSetting: The decoded tone, remembering ``raw``.

        Raises:
            ValueError: If ``raw`` is not exactly two bytes long.
        """
        if len(raw) != 2:
            raise ValueError("Tone bytes must be length 2")
        first, second = raw
        if first == 0 and second == 0:
            setting = ToneSetting.off()
        elif second == 0:
            index = first
            if 1 <= index <= len(_DCS_CODES):
                token = _DCS_CODES[index - 1]
                code = int(token[1:4])
                polarity = token[4]
                setting = ToneSetting.dcs(code, polarity)
            else:
                LOG.warning("Unknown DCS index %s", index)
                setting = ToneSetting.off()
        else:
            value = (second << 8) | first
            if value == 0xFFFF:
                setting = ToneSetting.off()
            else:
                hz = value / 10.0
                setting = ToneSetting.ctcss(hz)

        object.__setattr__(setting, "_raw_bytes", bytes(raw))
        object.__setattr__(setting, "_original_state", setting._state_tuple())
        return setting


class PowerLevel(Enum):
    """Transmit power as stored in the low nibble of channel byte 14."""

    HIGH = 0
    """High power (stored value 0)."""
    MEDIUM = 1
    """Medium power (stored value 1)."""
    LOW = 2
    """Low power (stored value 2)."""


class Bandwidth(Enum):
    """FM channel bandwidth (bit 6 of the channel flags byte).

    Note:
        The enum values do not equal the stored bit; the codecs translate.
    """

    NARROW = 0
    """Narrow FM, 12.5 kHz; stored as bit 6 = 1."""
    WIDE = 1
    """Wide FM, 25 kHz; stored as bit 6 = 0."""


class Modulation(Enum):
    """Receive modulation (bit 0 of the channel flags byte)."""

    FM = 0
    """Frequency modulation; stored as bit 0 = 0."""
    AM = 1
    """Amplitude modulation, e.g. airband; stored as bit 0 = 1."""


@dataclass(slots=True)
class ChannelRecord:
    """One 32-byte memory channel.

    Byte layout:

        0-3    RX frequency, packed BCD, 10 Hz units, little-endian
        4-7    TX frequency, same format
        8-9    RX tone (see ToneSetting)
        10-11  TX tone
        12     signalling group (low nibble); high nibble unknown, kept
        13     PTT ID (low nibble); high nibble unknown, kept
        14     scrambler (high nibble) | power (low nibble)
        15     flags: b7 learn FHSS, b6 narrow, b5-4 encryption,
               b3 busy lockout, b2 scan add, b1 TX enabled, b0 AM
        16-19  FHSS code (byte 3 == 0xA0 when set)
        20-31  name, GB2312, padded with 0xFF

    An unchanged record serialises to exactly the bytes it was read from.
    """

    rx_hz: Optional[int]
    """Receive frequency in Hz, or ``None`` for an empty slot."""
    tx_hz: Optional[int]
    """Transmit frequency in Hz, or ``None``."""
    rx_tone: ToneSetting
    """Receive (decode) tone."""
    tx_tone: ToneSetting
    """Transmit (encode) tone."""
    signalling_group: int
    """DTMF signalling group, 0-15."""
    ptt_id: int
    """PTT ID mode, 0-15."""
    power: PowerLevel
    """Transmit power."""
    scrambler: int
    """Scrambler code, 0-15 (0 = off)."""
    learn_fhss: bool
    """Learn-FHSS flag."""
    bandwidth: Bandwidth
    """FM bandwidth."""
    encryption: int
    """Encryption mode, 0-3 (0 = off)."""
    busy_lockout: bool
    """Busy-channel lockout."""
    scan_add: bool
    """``True`` if the channel is included in scanning."""
    tx_enabled: bool
    """TX-enable flag as stored by the radio."""
    rx_modulation: Modulation
    """Receive modulation."""
    fhss_code: Optional[str]
    """Six hex digits, or ``None``."""
    name: str
    """Channel name, up to 12 bytes in GB2312."""
    _raw_bytes: bytes = field(default=b"", repr=False, compare=False)
    """The 32 bytes this record was decoded from (empty for a new record).
    Returned unchanged by :meth:`to_bytes` while the record is not edited,
    so unknown bits survive a read/write cycle.
    """
    _original_state: Optional[tuple] = field(
        default=None, repr=False, compare=False)
    """Result of ``_state_tuple()`` when the record was decoded or last
    encoded, or ``None`` for a new record; used to detect an edit.
    """

    @classmethod
    def from_bytes(
        cls, data: bytes, *, logger: Optional[logging.Logger] = None
    ) -> "ChannelRecord":
        """Parse a raw 32-byte channel record.

        A power nibble above 2 is decoded as LOW; the raw bytes are kept, so
        they are written back unchanged unless the record is edited.

        Args:
            data: Exactly 32 bytes from the channel area.
            logger: Logger for name-decoding warnings; defaults to ``LOG``.

        Returns:
            ChannelRecord: The decoded record, remembering ``data``.

        Raises:
            ValueError: If ``data`` is not 32 bytes or holds invalid BCD.
        """
        if len(data) != 32:
            raise ValueError("Channel record must be exactly 32 bytes")
        logger = logger or LOG
        rx_hz = _decode_frequency(data[0:4])
        tx_hz = _decode_frequency(data[4:8])
        rx_tone = ToneSetting.from_bytes(data[8:10])
        tx_tone = ToneSetting.from_bytes(data[10:12])
        signalling_group = data[12] & 0x0F
        ptt_id = data[13] & 0x0F
        power = PowerLevel(min(data[14] & 0x0F, 2))
        scrambler = (data[14] >> 4) & 0x0F
        flags = data[15]
        learn_fhss = bool(flags & 0x80)
        # Radio uses bit6: 1 = NARROW, 0 = WIDE
        bandwidth = Bandwidth.NARROW if (
            (flags >> 6) & 0x01) else Bandwidth.WIDE
        encryption = (flags >> 4) & 0x03
        busy_lockout = bool(flags & 0x08)
        scan_add = bool(flags & 0x04)
        tx_enabled = bool(flags & 0x02)
        rx_modulation = Modulation(flags & 0x01)
        fhss_code = _decode_fhss_code(data[16:20])
        name = _decode_name(data[20:32], logger)
        record = cls(
            rx_hz=rx_hz,
            tx_hz=tx_hz,
            rx_tone=rx_tone,
            tx_tone=tx_tone,
            signalling_group=signalling_group,
            ptt_id=ptt_id,
            power=power,
            scrambler=scrambler,
            learn_fhss=learn_fhss,
            bandwidth=bandwidth,
            encryption=encryption,
            busy_lockout=busy_lockout,
            scan_add=scan_add,
            tx_enabled=tx_enabled,
            rx_modulation=rx_modulation,
            fhss_code=fhss_code,
            name=name,
        )
        record._raw_bytes = bytes(data)
        record._original_state = record._state_tuple()
        return record

    def to_bytes(self, *, logger: Optional[logging.Logger] = None) -> bytes:
        """Serialise the record into the radio's 32-byte format.

        An unchanged record returns its original bytes. A changed record is
        rebuilt from scratch; the new bytes then become the reference for the
        next change check. Rebuilding writes the known fields; the high
        nibbles of bytes 12 and 13 (meaning unknown) are taken from the
        original bytes (0 if that byte was 0xFF), the FHSS field becomes
        0xFF x 4 when no code is set, and the name is padded with 0xFF.

        Args:
            logger: Logger for name-encoding warnings; defaults to ``LOG``.

        Returns:
            bytes: 32 bytes ready to be written to the channel area.

        Raises:
            ValueError: If a frequency, tone or FHSS code cannot be encoded.
        """
        logger = logger or LOG

        current_state = self._state_tuple()
        if (
            self._original_state is not None
            and current_state == self._original_state
        ):
            if self._raw_bytes:
                return self._raw_bytes

        buf = bytearray(b"\xFF" * 32)
        buf[0:4] = _encode_frequency(self.rx_hz)
        buf[4:8] = _encode_frequency(self.tx_hz)
        buf[8:10] = self.rx_tone.to_bytes()
        buf[10:12] = self.tx_tone.to_bytes()
        # Keep the high nibbles of bytes 12-13 (meaning unknown) from the
        # bytes this record was decoded from; 0xFF counts as 0.
        old = self._raw_bytes if len(self._raw_bytes) == 32 else b""
        high12 = old[12] & 0xF0 if old and old[12] != 0xFF else 0
        high13 = old[13] & 0xF0 if old and old[13] != 0xFF else 0
        buf[12] = high12 | (self.signalling_group & 0x0F)
        buf[13] = high13 | (self.ptt_id & 0x0F)
        scram = self.scrambler & 0x0F
        power_value = self.power.value & 0x0F
        buf[14] = (scram << 4) | power_value
        flags = 0
        if self.learn_fhss:
            flags |= 0x80
        # Radio uses bit6: 1 = NARROW, 0 = WIDE
        if self.bandwidth is Bandwidth.NARROW:
            flags |= 0x40
        flags |= (self.encryption & 0x03) << 4
        if self.busy_lockout:
            flags |= 0x08
        if self.scan_add:
            flags |= 0x04
        if self.tx_enabled:
            flags |= 0x02
        if self.rx_modulation is Modulation.AM:
            flags |= 0x01
        buf[15] = flags
        buf[16:20] = _encode_fhss_code(self.fhss_code)
        buf[20:32] = _encode_name(self.name, logger)
        result = bytes(buf)
        self._raw_bytes = result
        self._original_state = current_state
        return result

    def _state_tuple(self) -> tuple:
        """Return all user-visible fields as a tuple for change detection.

        Returns:
            tuple: The field values, with tones reduced to their own state
            tuples.
        """
        return (
            self.rx_hz,
            self.tx_hz,
            self.rx_tone._state_tuple(),
            self.tx_tone._state_tuple(),
            self.signalling_group,
            self.ptt_id,
            self.power,
            self.scrambler,
            self.learn_fhss,
            self.bandwidth,
            self.encryption,
            self.busy_lockout,
            self.scan_add,
            self.tx_enabled,
            self.rx_modulation,
            self.fhss_code,
            self.name,
        )


def _decode_frequency(raw: bytes) -> Optional[int]:
    """Decode a channel frequency field.

    The four bytes are packed BCD, least significant byte first, in units
    of 10 Hz (``50 12 52 14`` is 145.21250 MHz).

    Args:
        raw: Four frequency bytes.

    Returns:
        int | None: Frequency in Hz, or ``None`` if all bytes are 0x00/0xFF.

    Raises:
        ValueError: If ``raw`` is not four bytes or contains a non-BCD nibble.
    """
    if len(raw) != 4:
        raise ValueError("Frequency field must be 4 bytes")
    if all(b in (0x00, 0xFF) for b in raw):
        return None
    digits = []
    for byte in raw:
        high = (byte >> 4) & 0x0F
        low = byte & 0x0F
        if high > 9 or low > 9:
            raise ValueError(f"Invalid BCD digit in frequency byte {byte:02X}")
        digits.append(high * 10 + low)
    value = 0
    for chunk in reversed(digits):
        value = value * 100 + chunk
    return value * 10


def _encode_frequency(hz: Optional[int]) -> bytes:
    """Encode a frequency into the four-byte channel format.

    Args:
        hz: Frequency in Hz; ``None`` or 0 gives an empty field (0xFF x 4).

    Returns:
        bytes: Four bytes, packed BCD, 10 Hz units, least significant first.

    Raises:
        ValueError: If ``hz`` is not a multiple of 10 or exceeds 8 digits.
    """
    if hz is None or hz == 0:
        return b"\xFF" * 4
    if hz % 10 != 0:
        raise ValueError("Frequency must align to 10 Hz steps")
    value = hz // 10
    digits = []
    for _ in range(4):
        digits.append(value % 100)
        value //= 100
    if value:
        raise ValueError("Frequency value exceeds 32-bit packed BCD range")
    out = bytearray()
    for chunk in digits:
        high = chunk // 10
        low = chunk % 10
        out.append((high << 4) | low)
    return bytes(out)


def _decode_fhss_code(raw: bytes) -> Optional[str]:
    """Decode the FHSS code field.

    Byte 3 is 0xA0 when a code is set; bytes 2, 1, 0 hold its six hex
    digits from most to least significant.

    Args:
        raw: Four FHSS bytes.

    Returns:
        str | None: Six upper-case hex digits, or ``None`` if not set.

    Raises:
        ValueError: If ``raw`` is not four bytes.
    """
    if len(raw) != 4:
        raise ValueError("FHSS field must be 4 bytes")
    if raw[3] != 0xA0:
        return None
    digits = "0123456789ABCDEF"
    parts = []
    for byte in reversed(raw[:3]):
        parts.append(digits[(byte >> 4) & 0x0F])
        parts.append(digits[byte & 0x0F])
    return "".join(parts)


def _encode_fhss_code(code: Optional[str]) -> bytes:
    """Encode an FHSS code into its four-byte field.

    Args:
        code: Six hex digits, or empty/``None`` for no code.

    Returns:
        bytes: Four bytes; 0xFF x 4 when no code is given.

    Raises:
        ValueError: If ``code`` is not six hex characters.
    """
    buf = bytearray(b"\xFF\xFF\xFF\xFF")
    if not code:
        return bytes(buf)
    token = code.strip().upper()
    if len(token) != 6 or any(c not in "0123456789ABCDEF" for c in token):
        raise ValueError(f"FHSS code must be 6 hex characters: {code}")
    buf[3] = 0xA0
    digits = "0123456789ABCDEF"
    buf[2] = (digits.index(token[0]) << 4) | digits.index(token[1])
    buf[1] = (digits.index(token[2]) << 4) | digits.index(token[3])
    buf[0] = (digits.index(token[4]) << 4) | digits.index(token[5])
    return bytes(buf)


def _decode_name(raw: bytes, logger: logging.Logger) -> str:
    """Decode a channel name.

    Decoding stops at the first 0x00 or 0xFF byte. Invalid GB2312 bytes
    are replaced and logged.

    Args:
        raw: The 12-byte name field.
        logger: Logger for decoding warnings.

    Returns:
        str: The name, or ``""`` if empty.
    """
    data = bytearray()
    for byte in raw:
        if byte in (0xFF, 0x00):
            break
        data.append(byte)
    if not data:
        return ""
    try:
        return data.decode("gb2312")
    except UnicodeDecodeError:
        name = data.decode("gb2312", errors="replace")
        logger.warning(
            "Channel name contained invalid GB2312 bytes: %s", data.hex())
        return name


def _encode_name(name: str, logger: logging.Logger) -> bytes:
    """Encode a channel name into the 12-byte GB2312 field.

    If the name cannot be encoded as GB2312, the whole name is
    NFKD-normalised and reduced to its ASCII characters (all non-ASCII
    characters, including valid GB2312 ones, are dropped); if nothing ASCII
    remains, the GB2312-encodable characters are kept instead. Characters
    that still cannot be encoded are dropped, and the result is truncated to
    12 bytes without splitting a character. Every change is logged.

    Args:
        name: Channel name.
        logger: Logger for warnings about altered names.

    Returns:
        bytes: 12 bytes, padded with 0xFF.
    """
    if not name:
        return b"\xFF" * 12
    working = name
    try:
        working.encode("gb2312")
    except UnicodeEncodeError:
        normalised = unicodedata.normalize("NFKD", working)
        ascii_only = normalised.encode(
            "ascii", errors="ignore").decode("ascii")
        if not ascii_only:
            ascii_only = normalised.encode("gb2312", errors="ignore").decode(
                "gb2312", errors="ignore"
            )
        logger.warning(
            "Channel name '%s' contains non-GB2312 characters; stored as '%s'",
            name,
            ascii_only,
        )
        working = ascii_only
    encoded = bytearray()
    for char in working:
        try:
            char_bytes = char.encode("gb2312")
        except UnicodeEncodeError:
            logger.warning(
                "Dropping character '%s' from channel name '%s' during "
                "encoding",
                char,
                name,
            )
            continue
        if len(encoded) + len(char_bytes) > 12:
            logger.warning("Channel name '%s' truncated to 12 bytes", name)
            break
        encoded.extend(char_bytes)
    while len(encoded) < 12:
        encoded.append(0xFF)
    return bytes(encoded[:12])


# ===========================================================================
# 2. Settings sections: data structures and codecs
# ===========================================================================

_DTMF_DIGITS = "0123456789ABCD*#"
"""DTMF symbols in radio order; a stored byte is an index into this string.

0xFF terminates a sequence.
"""


@dataclass(slots=True)
class VFOSettings:
    """One 32-byte VFO entry (VFO A, B or C) from the block at 0x8000.

    Byte layout:

        0-7    RX frequency, one decimal digit per byte, 10 Hz units
        8-9    RX tone
        10-11  TX tone
        13     b0 busy lockout
        14     b5-4 offset direction | b3-0 signalling group
        16     scrambler (high nibble) | power (low nibble)
        17     b7 learn FHSS, b6 narrow, b5-4 encryption, b0 AM
        18     frequency band (low nibble)
        19     step index (low nibble)
        20-26  offset, one decimal digit per byte, 100 Hz units

    Bits and bytes not listed are preserved when encoding, except that a
    listed byte holding 0xFF is treated as 0 before its fields are written.
    """

    rx_hz: Optional[int]
    """Receive frequency in Hz, or ``None``."""
    offset_hz: Optional[int]
    """Repeater offset in Hz, or ``None``."""
    rx_tone: ToneSetting
    """Receive tone."""
    tx_tone: ToneSetting
    """Transmit tone."""
    busy_lockout: bool
    """Busy-channel lockout."""
    offset_direction: int
    """0 none, 1 plus, 2 minus (CPS *Offset Dir*). 3 (split) is not offered
    by the CPS or in CHIRP; a stored 3 is kept."""
    signalling_group: int
    """DTMF signalling group as stored, 0-14; the CPS shows it plus one
    (1-15)."""
    tx_power: PowerLevel
    """Transmit power: stored 0 High, 1 Middle (``MEDIUM``), 2 Low."""
    scrambler: int
    """Scrambler code, 0 (off) to 8; the nibble can hold up to 15."""
    learn_fhss: bool
    """Learn-FHSS flag; not shown in the CPS *VFO Mode* screen or in CHIRP,
    kept as stored."""
    bandwidth: Bandwidth
    """FM bandwidth."""
    encryption: int
    """Encryption mode, 0-3."""
    rx_modulation: Modulation
    """Receive modulation."""
    freq_band: int
    """Frequency band, 0 VHF or 1 UHF (see ``_VFO_BAND_CHOICES``)."""
    step_freq_index: int
    """Step index: 0-9 for 2.5 kHz to 100 kHz, 10-13 for 10, 50, 100 and
    500 Hz (see ``_VFO_STEP_CHOICES``)."""
    _raw_bytes: bytes = field(default=b"", repr=False, compare=False)
    """The 32-byte VFO entry this object was decoded from (empty when new).
    Written back unchanged by :func:`encode_vfo_section` while the entry
    is not edited.
    """
    _original_state: Optional[tuple] = field(
        default=None, repr=False, compare=False)
    """Result of ``_state_tuple()`` when the entry was decoded or last
    encoded, or ``None`` when new; used to detect an edit.
    """

    def _state_tuple(self) -> tuple:
        """Return all user-visible fields as a tuple for change detection.

        Returns:
            tuple: The field values, with tones reduced to their own state
            tuples.
        """
        return (
            self.rx_hz,
            self.offset_hz,
            self.rx_tone._state_tuple(),
            self.tx_tone._state_tuple(),
            self.busy_lockout,
            self.offset_direction,
            self.signalling_group,
            self.tx_power,
            self.scrambler,
            self.learn_fhss,
            self.bandwidth,
            self.encryption,
            self.rx_modulation,
            self.freq_band,
            self.step_freq_index,
        )


@dataclass(slots=True)
class FunctionSettings:
    """Function settings from the 96-byte block at 0x9000.

    Values are kept in a flat dictionary keyed by the names used in
    ``_FUNCTION_SPECS`` (e.g. ``"sql"``, ``"tot"``, ``"key1_long"``).
    """

    values: Dict[str, Optional[int]] = field(default_factory=dict)
    """Setting name to raw integer value; ``None`` means the byte was 0xFF (not
    set).
    """


@dataclass(slots=True)
class DTMFSettings:
    """DTMF settings from the 384-byte block at 0xA000.

    Layout: a 32-byte info part followed by 22 code groups of 16 bytes.
    """

    current_id: str
    """Own DTMF ID, up to 5 symbols."""
    ptt_id_mode: Optional[int]
    """PTT ID mode 0-3 (off, BOT, EOT, both), or ``None``."""
    last_time_send: Optional[int]
    """Raw "last time send" value, or ``None``."""
    last_time_stop: Optional[int]
    """Raw "last time stop" value, or ``None``."""
    code_groups: List[str]
    """The 22 code groups, up to 6 symbols each."""


@dataclass(slots=True)
class ModulationChannelEntry:
    """One of the 16 broadcast/SSB memory entries of the modulation screen.

    Each entry holds an FM, an AM and an SSB memory side by side.
    """

    fm_frequency: Optional[int]
    """FM broadcast frequency in Hz (stored in 10 kHz units), or ``None``."""
    fm_name: str
    """FM memory name."""
    am_frequency: Optional[int]
    """AM broadcast frequency in Hz (stored in 10 kHz units), or ``None``."""
    am_name: str
    """AM memory name."""
    ssb_frequency: Optional[int]
    """SSB frequency in Hz (stored in 10 kHz units), or ``None``."""
    ssb_bandwidth: Optional[int]
    """Raw SSB bandwidth index, or ``None``."""
    ssb_beat_offset: Optional[int]
    """SSB BFO offset (signed), or ``None``."""
    ssb_name: str
    """SSB memory name."""


@dataclass(slots=True)
class ModulationSettings:
    """Contents of the modulation blocks.

    Parameters at 0xB000, names at 0xD000.
    """

    fm_current_channel: Optional[int]
    """Selected FM memory, 0-14, or ``None``."""
    am_current_channel: Optional[int]
    """Selected AM memory, 0-14, or ``None``."""
    ssb_current_channel: Optional[int]
    """Selected SSB memory, 0-14, or ``None``."""
    work_mode: Optional[int]
    """Work mode, 0-1, or ``None``."""
    modulation_mode: Optional[int]
    """Modulation mode, 0-4, or ``None``."""
    am_step_index: Optional[int]
    """AM step index, 0-3, or ``None``."""
    am_rx_gain: Optional[int]
    """AM RX gain, 0-36, or ``None``."""
    ssb_step_index: Optional[int]
    """SSB step index, 0-5, or ``None``."""
    ssb_rx_gain: Optional[int]
    """SSB RX gain, 0-36, or ``None``."""
    channels: List[ModulationChannelEntry]
    """The 16 :class:`ModulationChannelEntry` items."""


@dataclass(slots=True)
class APRSSettings:
    """APRS settings from the separate 128-byte APRS space.

    Values are kept in a flat dictionary keyed by the names used in
    ``_APRS_SPECS`` (e.g. ``"call_sign"``, ``"ssid"``, ``"altitude"``).
    """

    fields: Dict[str, Any] = field(default_factory=dict)
    """Setting name to value (int or str); ``None`` means not set."""


def parse_vfo_section(section: bytes) -> List[VFOSettings]:
    """Decode the VFO block into VFO entries.

    Args:
        section: The used part of the VFO block (normally 96 bytes, three
            32-byte entries).

    Returns:
        list[VFOSettings]: One entry per 32 bytes, in order A, B, C. Each
        entry remembers its raw bytes.

    Raises:
        ValueError: If the length is not a multiple of 32.

    Note:
        The power nibble (byte 16) holds 0 High, 1 Middle, 2 Low; a higher
        value is decoded as Low, as for channels, and written back as 2 only
        if that VFO entry is re-encoded because another field changed.
    """
    if len(section) % 32 != 0:
        raise ValueError("VFO section must be a multiple of 32 bytes")
    entries: List[VFOSettings] = []
    for offset in range(0, len(section), 32):
        chunk = section[offset: offset + 32]
        rx_hz = _decode_vfo_frequency(chunk[0:8])
        rx_tone = ToneSetting.from_bytes(bytes(chunk[8:10]))
        tx_tone = ToneSetting.from_bytes(bytes(chunk[10:12]))
        busy_lockout = bool(chunk[13] & 0x01)
        offset_dir = (chunk[14] >> 4) & 0x03
        signalling_group = chunk[14] & 0x0F
        tx_power_raw = chunk[16] & 0x0F
        tx_power = PowerLevel(min(tx_power_raw, PowerLevel.LOW.value))
        scrambler = (chunk[16] >> 4) & 0x0F
        learn_fhss = bool((chunk[17] >> 7) & 0x01)
        # Radio uses bit6: 1 = NARROW, 0 = WIDE
        bandwidth = Bandwidth.NARROW if (
            (chunk[17] >> 6) & 0x01) else Bandwidth.WIDE
        encryption = (chunk[17] >> 4) & 0x03
        rx_modulation = Modulation.AM if (chunk[17] & 0x01) else Modulation.FM
        freq_band = chunk[18] & 0x0F
        step_freq = chunk[19] & 0x0F
        offset_hz = _decode_offset_frequency(chunk[20:27])
        entry = VFOSettings(
            rx_hz=rx_hz,
            offset_hz=offset_hz,
            rx_tone=rx_tone,
            tx_tone=tx_tone,
            busy_lockout=busy_lockout,
            offset_direction=offset_dir,
            signalling_group=signalling_group,
            tx_power=tx_power,
            scrambler=scrambler,
            learn_fhss=learn_fhss,
            bandwidth=bandwidth,
            encryption=encryption,
            rx_modulation=rx_modulation,
            freq_band=freq_band,
            step_freq_index=step_freq,
        )
        entry._raw_bytes = bytes(chunk)
        entry._original_state = entry._state_tuple()
        entries.append(entry)
    return entries


def parse_function_section(section: bytes) -> FunctionSettings:
    """Decode the 96-byte function block.

    The block is read as three 32-byte parts; each known byte is mapped to
    a named setting (see the ``_set`` calls for the offsets). Each value is
    the low nibble of its byte (5 bits for ``key*_long``); byte 26 holds
    ``work_mode_a/b/c`` in bits 1-0, 3-2 and 5-4. ``vfo_scan_low`` and
    ``vfo_scan_high`` are 16-bit little-endian words in whole MHz (part 3,
    bytes 9-10 and 11-12, radio addresses 0x9049-0x904C); a word whose two
    bytes are both 0xFF becomes ``None``.

    Args:
        section: Exactly 96 bytes.

    Returns:
        FunctionSettings: All known settings; 0xFF bytes become ``None``.

    Raises:
        ValueError: If ``section`` is not 96 bytes.
    """
    if len(section) != 96:
        raise ValueError("Function config section must be 96 bytes")
    part1 = section[0:32]
    part2 = section[32:64]
    part3 = section[64:96]
    values: Dict[str, Optional[int]] = {}

    def _masked(byte: int, mask: int = 0x0F, shift: int = 0) -> Optional[int]:
        """Extract a bit field from one byte; 0xFF (not set) gives ``None``.

        Args:
            byte: Raw byte value from the function block.
            mask: Bit mask applied after shifting (default ``0x0F``).
            shift: Number of bits to shift right before masking.

        Returns:
            Optional[int]: ``(byte >> shift) & mask``, or ``None`` if ``byte``
            is 0xFF.
        """
        if byte == 0xFF:
            return None
        return (byte >> shift) & mask

    def _set(name: str, byte: int, mask: int = 0x0F, shift: int = 0) -> None:
        """Store the masked value of ``byte`` under ``name``.

        Args:
            name: Setting key in the ``values`` dictionary.
            byte: Raw byte value from the function block.
            mask: Bit mask passed to ``_masked`` (default ``0x0F``).
            shift: Right shift passed to ``_masked``.
        """
        values[name] = _masked(byte, mask, shift)

    def _set_word(name: str, low: int, high: int) -> None:
        """Store a 16-bit little-endian word under ``name``.

        Args:
            name: Setting key in the ``values`` dictionary.
            low: Raw low byte (the lower radio address).
            high: Raw high byte (the next radio address).
        """
        if low == 0xFF and high == 0xFF:
            values[name] = None
        else:
            values[name] = low | (high << 8)

    _set("sql", part1[0])
    _set("save_mode", part1[1])
    _set("vox", part1[2])
    _set("auto_backlight", part1[3])
    _set("tdr", part1[4])
    _set("tot", part1[5])
    _set("beep_prompt", part1[6])
    _set("voice_prompt", part1[7])
    _set("language", part1[8])
    _set("dtmf_mode", part1[9])
    _set("scan_mode", part1[10])
    _set("ptt_id", part1[11])
    _set("send_id_delay", part1[12])
    _set("display_mode_a", part1[13])
    _set("display_mode_b", part1[14])
    _set("display_mode_c", part1[15])
    _set("auto_key_lock", part1[16])
    _set("alarm_mode", part1[17])
    _set("alarm_sound", part1[18])
    _set("tail_noise_clear", part1[20])
    _set("pass_repeater_noise_clear", part1[21])
    _set("pass_repeater_noise_detect", part1[22])
    _set("sound_tx_end", part1[23])
    _set("current_work_mode", part1[24])
    _set("fm_radio", part1[25])
    if part1[26] == 0xFF:
        values["work_mode_a"] = None
        values["work_mode_b"] = None
        values["work_mode_c"] = None
    else:
        values["work_mode_a"] = part1[26] & 0x03
        values["work_mode_b"] = (part1[26] >> 2) & 0x03
        values["work_mode_c"] = (part1[26] >> 4) & 0x03
    _set("lock_keyboard", part1[27])
    _set("power_on_message", part1[28])
    _set("bt_write_switch", part1[29])
    _set("rtone", part1[30])

    _set("vox_delay", part2[0])
    _set("timer_menu_quit", part2[1])
    _set("power_on_delay", part2[4])
    _set("weather_channel", part2[5])
    _set("divide_channel", part2[6])
    _set("subaudio_scan_save", part2[7])
    _set("vox_switch", part2[8])
    _set("key_side1_short", part2[9])
    _set("key_side1_long", part2[10])
    _set("key_side2_short", part2[11])
    _set("key_side2_long", part2[12])
    _set("current_work_area_a", part2[13])
    _set("current_work_area_b", part2[14])
    _set("current_work_area_c", part2[15])
    _set("ab_uv_transfer", part2[25])
    _set("sound_transfer", part2[26])
    _set("key0_long", part2[27], mask=0x1F)
    _set("key1_long", part2[28], mask=0x1F)
    _set("key2_long", part2[29], mask=0x1F)
    _set("key3_long", part2[30], mask=0x1F)
    _set("key4_long", part2[31], mask=0x1F)

    _set("key5_long", part3[0], mask=0x1F)
    _set("key6_long", part3[1], mask=0x1F)
    _set("key7_long", part3[2], mask=0x1F)
    _set("key8_long", part3[3], mask=0x1F)
    _set("key9_long", part3[4], mask=0x1F)
    _set("radio_rx_interruption", part3[5])
    _set("breathing_light", part3[6])
    _set("noaa_alarm", part3[7])
    _set("radio_backlight", part3[8])
    _set_word("vfo_scan_low", part3[9], part3[10])
    _set_word("vfo_scan_high", part3[11], part3[12])

    return FunctionSettings(values=values)


def parse_dtmf_section(section: bytes) -> DTMFSettings:
    """Decode the 384-byte DTMF block.

    Args:
        section: Exactly 384 bytes: 32 info bytes plus 22 code groups of
            16 bytes.

    Returns:
        DTMFSettings: Own ID, PTT ID mode, timing values and code groups.

    Raises:
        ValueError: If ``section`` is not 384 bytes.
    """
    if len(section) != 384:
        raise ValueError("DTMF section must be 384 bytes")
    info = section[0:32]
    groups = section[32:]
    current_id = _decode_dtmf_sequence(info[0:5])
    ptt_id = info[6] & 0x0F if info[6] != 0xFF else None
    last_send = info[7] & 0x0F if info[7] != 0xFF else None
    last_stop = info[8] & 0x0F if info[8] != 0xFF else None
    code_groups: List[str] = []
    for offset in range(0, len(groups), 16):
        code_groups.append(_decode_dtmf_sequence(
            groups[offset: offset + 16], max_len=6))
    return DTMFSettings(
        current_id=current_id,
        ptt_id_mode=ptt_id,
        last_time_send=last_send,
        last_time_stop=last_stop,
        code_groups=code_groups,
    )


def parse_modulation_sections(
    mod_block: bytes, name_block: bytes
) -> ModulationSettings:
    """Decode the modulation parameter and name blocks.

    Parameter block layout (offsets in bytes):

        0-31     16 FM frequencies, LE uint16, 10 kHz units
        32       FM current channel     33  work mode
        34-65    16 AM frequencies, LE uint16, 10 kHz units
        66       AM current channel     67  modulation mode   68  AM RX gain
        69-148   16 SSB entries of 5 bytes: freq (LE uint16, 10 kHz units),
                 bandwidth (u8), beat offset (LE int16)
        149      SSB current channel   150  SSB step   151  AM step
        152      SSB RX gain

    Name block: three tables (FM, AM, SSB) of 16 names x 16 bytes, GB2312.

    Args:
        mod_block: Exactly 256 parameter bytes.
        name_block: Exactly 768 name bytes.

    Returns:
        ModulationSettings: Decoded parameters and the 16 entries.

    Raises:
        ValueError: If a block has the wrong length.
    """
    if len(mod_block) != 256:
        raise ValueError("Modulation parameter block must be 256 bytes")
    if len(name_block) != 768:
        raise ValueError("Modulation name block must be 768 bytes")

    channels: List[ModulationChannelEntry] = []

    def _optional(value: int, modulus: int) -> Optional[int]:
        """Return ``value % modulus``, or ``None`` for 0xFF (not set).

        Args:
            value: Raw byte value from the modulation parameter block.
            modulus: Number of valid values; the result is wrapped into
                ``0..modulus-1``.

        Returns:
            Optional[int]: ``value % modulus``, or ``None`` if ``value`` is
            0xFF.
        """
        if value == 0xFF:
            return None
        return value % modulus

    fm_freqs = [_decode_le_uint16(mod_block, idx * 2) for idx in range(16)]
    fm_current = _optional(mod_block[32], 15)
    work_mode = _optional(mod_block[33], 2)
    am_freqs = [_decode_le_uint16(mod_block, 34 + idx * 2)
                for idx in range(16)]
    am_current = _optional(mod_block[66], 15)
    modulation_mode = _optional(mod_block[67], 5)
    am_rx_gain = _optional(mod_block[68], 37)
    ssb_freqs = []
    ssb_bandwidths = []
    ssb_offsets = []
    for idx in range(16):
        base = 69 + idx * 5
        ssb_freqs.append(_decode_le_uint16(mod_block, base))
        ssb_bandwidths.append(mod_block[base + 2])
        ssb_offsets.append(_decode_le_int16(mod_block, base + 3))
    ssb_current = _optional(mod_block[149], 15)
    ssb_step = _optional(mod_block[150], 6)
    am_step = _optional(mod_block[151], 4)
    ssb_rx_gain = _optional(mod_block[152], 37)

    fm_names = [_decode_gb2312(name_block, idx * 16) for idx in range(16)]
    am_names = [_decode_gb2312(name_block, 256 + idx * 16)
                for idx in range(16)]
    ssb_names = [_decode_gb2312(name_block, 512 + idx * 16)
                 for idx in range(16)]

    def _scale_freq(value: int) -> Optional[int]:
        """Convert a stored 10 kHz-unit value to Hz; 0 and 0xFFFF mean empty.

        Args:
            value: Stored LE uint16 frequency in 10 kHz units.

        Returns:
            Optional[int]: Frequency in Hz, or ``None`` for 0 or 0xFFFF.
        """
        if value in (0, 0xFFFF):
            return None
        return value * 10_000

    for idx in range(16):
        fm_freq = _scale_freq(fm_freqs[idx])
        am_freq = _scale_freq(am_freqs[idx])
        ssb_freq = _scale_freq(ssb_freqs[idx])
        channels.append(
            ModulationChannelEntry(
                fm_frequency=fm_freq,
                fm_name=fm_names[idx],
                am_frequency=am_freq,
                am_name=am_names[idx],
                ssb_frequency=ssb_freq,
                ssb_bandwidth=(
                    None
                    if ssb_bandwidths[idx] in (0, 0xFF)
                    else int(ssb_bandwidths[idx])
                ),
                ssb_beat_offset=(
                    ssb_offsets[idx] if ssb_freq is not None else None
                ),
                ssb_name=ssb_names[idx],
            )
        )

    return ModulationSettings(
        fm_current_channel=fm_current,
        am_current_channel=am_current,
        ssb_current_channel=ssb_current,
        work_mode=work_mode,
        modulation_mode=modulation_mode,
        am_step_index=am_step,
        am_rx_gain=am_rx_gain,
        ssb_step_index=ssb_step,
        ssb_rx_gain=ssb_rx_gain,
        channels=channels,
    )


def parse_aprs_section(section: bytes) -> APRSSettings:
    """Decode the 128-byte APRS block.

    Latitude is stored at bytes 7-10 (N/S letter, minute, degree, second)
    and longitude at bytes 11-14 (W/E letter, minute, degree, second).
    ``north_south``/``east_west`` decode ``N``/``W`` as 0 and any other byte
    as 1. Minutes and seconds are clamped to 59, degrees to 90/180.
    Altitude (bytes 15-16) is a little-endian signed 16-bit value clamped to
    +/-10000. Single-byte settings keep their low nibble (byte 6: 5 bits,
    byte 27: 7 bits). Text fields are ASCII (call sign, routes) or GB2312
    (custom message).

    Args:
        section: Exactly 128 bytes.

    Returns:
        APRSSettings: All known fields; 0xFF bytes become ``None``.

    Raises:
        ValueError: If ``section`` is not 128 bytes.
    """
    if len(section) != 128:
        raise ValueError("APRS section must be 128 bytes")
    data = section
    fields: Dict[str, Any] = {}

    def _set(name: str, idx: int, mask: int = 0x0F) -> None:
        """Store the masked byte at ``idx`` under ``name``.

        A byte of 0xFF gives ``None``.

        Args:
            name: Field key in the ``fields`` dictionary.
            idx: Byte offset within the 128-byte APRS block.
            mask: Bit mask applied to the byte (default ``0x0F``).
        """
        byte = data[idx]
        if byte == 0xFF:
            fields[name] = None
        else:
            fields[name] = byte & mask

    _set("aprs_switch", 0)
    _set("gps_switch", 1)
    _set("latlon_unit", 2)
    _set("speed_unit", 3)
    _set("distance_unit", 4)
    _set("altitude_unit", 5)
    _set("time_zone", 6, mask=0x1F)
    north_byte = data[7]
    if north_byte == 0xFF:
        fields["north_south"] = None
    else:
        fields["north_south"] = 0 if north_byte == 0x4E else 1
    fields["latitude_minute"] = None if data[8] == 0xFF else min(59, data[8])
    fields["latitude_degree"] = None if data[9] == 0xFF else min(90, data[9])
    fields["latitude_second"] = None if data[10] == 0xFF else min(59, data[10])
    east_byte = data[11]
    if east_byte == 0xFF:
        fields["east_west"] = None
    else:
        fields["east_west"] = 0 if east_byte == 0x57 else 1
    fields["longitude_minute"] = None if data[12] == 0xFF else min(
        59, data[12])
    fields["longitude_degree"] = None if data[13] == 0xFF else min(
        180, data[13])
    fields["longitude_second"] = None if data[14] == 0xFF else min(
        59, data[14])
    alt_bytes = data[15:17]
    if all(b == 0xFF for b in alt_bytes):
        fields["altitude"] = None
    else:
        altitude = int.from_bytes(bytes(alt_bytes), "little", signed=True)
        fields["altitude"] = max(-10000, min(10000, altitude))

    fields["call_sign"] = _decode_ascii(data, 17, 6)
    _set("ssid", 23)
    _set("routing_select", 24)
    _set("my_position", 25)
    _set("radio_symbol", 26)
    if data[27] == 0xFF:
        fields["user_defined_icon"] = None
    else:
        fields["user_defined_icon"] = data[27] & 0x7F
    _set("aprs_priority", 29)
    _set("data_tx_delay", 30)
    _set("aprs_decode_prompt_tone", 32)
    _set("aprs_rx_auto_popup", 33)
    _set("beacon_tx_type", 34)
    _set("timed_beacon_time", 36)
    _set("mice_type", 38)
    _set("tnc_data_type", 39)
    _set("aprs_forward_channel", 40)
    _set("aprs_forward_routing", 41)
    _set("aprs_wait_forward", 42)
    fields["custom_routing_one"] = _decode_ascii(data, 43, 6)
    _set("custom_routing_one_ssid", 49)
    fields["custom_routing_two"] = _decode_ascii(data, 50, 6)
    _set("custom_routing_two_ssid", 56)
    _set("send_custom_messages", 78)
    fields["custom_messages"] = _decode_gb2312(data, 79, max_len=40)

    return APRSSettings(fields=fields)

# ---------------------------------------------------------------------------
# Encoding helpers
# ---------------------------------------------------------------------------


def encode_vfo_section(
    vfos: Optional[List[VFOSettings]], raw: Optional[bytes]
) -> bytes:
    """Encode VFO entries into the 96-byte VFO block.

    Unchanged entries are copied back verbatim. Changed entries are written
    over their previous bytes, so bits the driver does not know survive,
    except that a field byte holding 0xFF is treated as 0 first.
    ``rx_hz`` or ``offset_hz`` of ``None`` keeps the stored digits. Entries
    beyond the third are ignored. Each re-encoded entry's change-tracking
    snapshot is updated to the new bytes.

    Args:
        vfos: Up to three entries; ``None`` or empty leaves ``raw`` as is.
        raw: The original 96 bytes; anything else starts from 0xFF.

    Returns:
        bytes: The 96-byte VFO block.
    """
    if raw and len(raw) == 96:
        buffer = bytearray(raw)
    else:
        buffer = bytearray(b"\xFF" * 96)
    if not vfos:
        return bytes(buffer)
    mv = memoryview(buffer)
    for idx, entry in enumerate(vfos[:3]):
        start = idx * 32
        current_state = entry._state_tuple()
        if (
            entry._original_state is not None
            and current_state == entry._original_state
            and entry._raw_bytes
        ):
            mv[start: start + 32] = entry._raw_bytes
            continue
        source = (
            entry._raw_bytes if len(entry._raw_bytes) == 32 else bytes(
                mv[start: start + 32])
        )
        chunk = bytearray(source)
        if entry.rx_hz is not None:
            chunk[0:8] = _encode_vfo_frequency(entry.rx_hz)
        chunk[8:10] = entry.rx_tone.to_bytes()
        chunk[10:12] = entry.tx_tone.to_bytes()
        base13 = 0 if chunk[13] == 0xFF else chunk[13] & ~0x01
        chunk[13] = base13 | (0x01 if entry.busy_lockout else 0x00)
        preserved14 = 0 if chunk[14] == 0xFF else chunk[14] & 0xC0
        chunk[14] = (
            preserved14
            | ((entry.offset_direction & 0x03) << 4)
            | (entry.signalling_group & 0x0F)
        )
        chunk[16] = ((entry.scrambler & 0x0F) << 4) | (
            entry.tx_power.value & 0x0F)
        flags = 0 if chunk[17] == 0xFF else chunk[17] & ~(
            0x80 | 0x40 | 0x30 | 0x01)
        if entry.learn_fhss:
            flags |= 0x80
        # Radio uses bit6: 1 = NARROW, 0 = WIDE
        if entry.bandwidth is Bandwidth.NARROW:
            flags |= 0x40
        flags |= (entry.encryption & 0x03) << 4
        if entry.rx_modulation is Modulation.AM:
            flags |= 0x01
        chunk[17] = flags
        preserved18 = 0 if chunk[18] == 0xFF else chunk[18] & 0xF0
        chunk[18] = preserved18 | (entry.freq_band & 0x0F)
        preserved19 = 0 if chunk[19] == 0xFF else chunk[19] & 0xF0
        chunk[19] = preserved19 | (entry.step_freq_index & 0x0F)
        if entry.offset_hz is not None:
            chunk[20:27] = _encode_offset_frequency(entry.offset_hz)
        encoded = bytes(chunk)
        mv[start: start + 32] = encoded
        entry._raw_bytes = encoded
        entry._original_state = entry._state_tuple()
    return bytes(buffer)


def encode_function_section(
    settings: Optional[FunctionSettings], raw: Optional[bytes]
) -> bytes:
    """Encode function settings into the 96-byte function block.

    Only the bits of each field are replaced; other bits in the same byte
    are preserved, but a byte holding 0xFF is treated as 0 when merging
    bits. A value of ``None``, or a key missing from ``settings.values``,
    writes 0xFF over the whole byte. Byte 26 packs ``work_mode_a/b/c``
    (bits 1-0, 3-2, 5-4); it becomes 0xFF if any of the three is ``None``.
    ``vfo_scan_low`` and ``vfo_scan_high`` are written as 16-bit
    little-endian words (part 3, bytes 9-10 and 11-12); ``None`` writes
    0xFF 0xFF.

    Args:
        settings: Settings to write; ``None`` leaves ``raw`` as is.
        raw: The original 96 bytes; anything else starts from 0xFF.

    Returns:
        bytes: The 96-byte function block.
    """
    if raw and len(raw) == 96:
        buffer = bytearray(raw)
    else:
        buffer = bytearray(b"\xFF" * 96)
    if settings is None:
        return bytes(buffer)
    part1 = memoryview(buffer)[0:32]
    part2 = memoryview(buffer)[32:64]
    part3 = memoryview(buffer)[64:96]
    values = settings.values

    def _set(
        part: memoryview,
        index: int,
        key: str,
        mask: int = 0x0F,
        shift: int = 0,
    ) -> None:
        """Write ``values[key]`` into ``part[index]`` under ``mask``/``shift``.

        ``None`` writes 0xFF; otherwise bits outside ``mask << shift`` are
        kept, except that a 0xFF byte is treated as 0.

        Args:
            part: 32-byte view of one third of the function block.
            index: Byte offset within ``part`` (0-31).
            key: Setting key in ``settings.values``.
            mask: Bit mask of the field before shifting (default ``0x0F``).
            shift: Bit position of the field within the byte.
        """
        value = values.get(key)
        if value is None:
            part[index] = 0xFF
            return
        encoded = (int(value) & mask) << shift
        current = part[index]
        if current == 0xFF:
            base = 0
        else:
            base = current & ~(mask << shift)
        part[index] = base | encoded

    def _set_word(part: memoryview, index: int, key: str) -> None:
        """Write ``values[key]`` as a 16-bit little-endian word.

        ``None`` writes 0xFF to both bytes; otherwise the low byte goes to
        ``part[index]`` and the high byte to ``part[index + 1]``.

        Args:
            part: 32-byte view of one third of the function block.
            index: Byte offset of the low byte within ``part`` (0-30).
            key: Setting key in ``settings.values``.
        """
        value = values.get(key)
        if value is None:
            part[index] = 0xFF
            part[index + 1] = 0xFF
            return
        part[index] = int(value) & 0xFF
        part[index + 1] = (int(value) >> 8) & 0xFF

    _set(part1, 0, "sql")
    _set(part1, 1, "save_mode")
    _set(part1, 2, "vox")
    _set(part1, 3, "auto_backlight")
    _set(part1, 4, "tdr")
    _set(part1, 5, "tot")
    _set(part1, 6, "beep_prompt")
    _set(part1, 7, "voice_prompt")
    _set(part1, 8, "language")
    _set(part1, 9, "dtmf_mode")
    _set(part1, 10, "scan_mode")
    _set(part1, 11, "ptt_id")
    _set(part1, 12, "send_id_delay")
    _set(part1, 13, "display_mode_a")
    _set(part1, 14, "display_mode_b")
    _set(part1, 15, "display_mode_c")
    _set(part1, 16, "auto_key_lock")
    _set(part1, 17, "alarm_mode")
    _set(part1, 18, "alarm_sound")
    _set(part1, 20, "tail_noise_clear")
    _set(part1, 21, "pass_repeater_noise_clear")
    _set(part1, 22, "pass_repeater_noise_detect")
    _set(part1, 23, "sound_tx_end")
    _set(part1, 24, "current_work_mode")
    _set(part1, 25, "fm_radio")
    a = values.get("work_mode_a")
    b = values.get("work_mode_b")
    c = values.get("work_mode_c")
    if a is None or b is None or c is None:
        part1[26] = 0xFF
    else:
        preserved = 0 if part1[26] == 0xFF else part1[26] & 0xC0
        part1[26] = preserved | ((int(c) & 0x03) << 4) | (
            (int(b) & 0x03) << 2) | (int(a) & 0x03)
    _set(part1, 27, "lock_keyboard")
    _set(part1, 28, "power_on_message")
    _set(part1, 29, "bt_write_switch")
    _set(part1, 30, "rtone")

    _set(part2, 0, "vox_delay")
    _set(part2, 1, "timer_menu_quit")
    _set(part2, 4, "power_on_delay")
    _set(part2, 5, "weather_channel")
    _set(part2, 6, "divide_channel")
    _set(part2, 7, "subaudio_scan_save")
    _set(part2, 8, "vox_switch")
    _set(part2, 9, "key_side1_short")
    _set(part2, 10, "key_side1_long")
    _set(part2, 11, "key_side2_short")
    _set(part2, 12, "key_side2_long")
    _set(part2, 13, "current_work_area_a")
    _set(part2, 14, "current_work_area_b")
    _set(part2, 15, "current_work_area_c")
    _set(part2, 25, "ab_uv_transfer")
    _set(part2, 26, "sound_transfer")
    _set(part2, 27, "key0_long", mask=0x1F)
    _set(part2, 28, "key1_long", mask=0x1F)
    _set(part2, 29, "key2_long", mask=0x1F)
    _set(part2, 30, "key3_long", mask=0x1F)
    _set(part2, 31, "key4_long", mask=0x1F)

    _set(part3, 0, "key5_long", mask=0x1F)
    _set(part3, 1, "key6_long", mask=0x1F)
    _set(part3, 2, "key7_long", mask=0x1F)
    _set(part3, 3, "key8_long", mask=0x1F)
    _set(part3, 4, "key9_long", mask=0x1F)
    _set(part3, 5, "radio_rx_interruption")
    _set(part3, 6, "breathing_light")
    _set(part3, 7, "noaa_alarm")
    _set(part3, 8, "radio_backlight")
    _set_word(part3, 9, "vfo_scan_low")
    _set_word(part3, 11, "vfo_scan_high")

    return bytes(buffer)


def encode_dtmf_section(
    settings: Optional[DTMFSettings], raw: Optional[bytes]
) -> bytes:
    """Encode DTMF settings into the 384-byte DTMF block.

    The own ID and code groups are rewritten only when their text changed,
    so the radio's original padding bytes survive otherwise. A rewritten
    code group has bytes 6-15 set to 0xFF; groups missing from
    ``settings.code_groups`` are encoded as empty. Info bytes 6-8 (PTT ID
    mode, last-time send/stop) are always written to the low nibble.

    Args:
        settings: Settings to write; ``None`` leaves ``raw`` as is.
        raw: The original 384 bytes; anything else starts from 0xFF.

    Returns:
        bytes: The 384-byte DTMF block.
    """
    if raw and len(raw) == 384:
        buffer = bytearray(raw)
    else:
        buffer = bytearray(b"\xFF" * 384)
    if settings is None:
        return bytes(buffer)
    info = memoryview(buffer)[0:32]
    groups = memoryview(buffer)[32:384]

    current_raw_id = _decode_dtmf_sequence(bytes(info[0:5]))
    if settings.current_id != current_raw_id:
        info[0:5] = _encode_dtmf_sequence(settings.current_id, 5)

    def _write_mode(index: int, value: Optional[int]) -> None:
        """Write a nibble value at info byte ``index``; ``None`` writes 0xFF.

        Args:
            index: Byte offset within the 32-byte DTMF info area (6, 7 or 8).
            value: Value for the low nibble; the high nibble is kept unless
                0xFF.
        """
        if value is None:
            info[index] = 0xFF
        else:
            current = info[index]
            base = 0 if current == 0xFF else current & 0xF0
            info[index] = base | (int(value) & 0x0F)

    _write_mode(6, settings.ptt_id_mode)
    _write_mode(7, settings.last_time_send)
    _write_mode(8, settings.last_time_stop)

    for idx in range(22):
        start = idx * 16
        seq = settings.code_groups[idx] if idx < len(
            settings.code_groups) else ""
        encoded = _encode_dtmf_sequence(seq, 6)
        chunk = bytearray(groups[start: start + 16])
        raw_sequence = _decode_dtmf_sequence(bytes(chunk[:16]), max_len=6)
        if seq == raw_sequence:
            continue
        chunk[0:6] = encoded
        chunk[6:16] = b"\xFF" * 10
        groups[start: start + 16] = chunk

    return bytes(buffer)


def encode_modulation_sections(
    settings: Optional[ModulationSettings],
    params_raw: Optional[bytes],
    names_raw: Optional[bytes],
) -> tuple[bytes, bytes]:
    """Encode modulation settings into the parameter and name blocks.

    Every field is only rewritten when its value differs from what
    :func:`parse_modulation_sections` decodes from the original blocks, so
    unedited blocks, including unset (0xFF) fields, are written back
    byte-identical. A rewritten frequency of ``None`` is stored as 0x0000,
    a bandwidth or beat offset of ``None`` as 0. Entries beyond
    ``len(settings.channels)`` (up to 16) are cleared to 0xFF. Parameter
    bytes 32, 33, 66-68 and 149-152 are written when their value differs
    (``None`` never overwrites).

    Args:
        settings: Settings to write; ``None`` leaves both blocks as is.
        params_raw: The original 256 parameter bytes.
        names_raw: The original 768 name bytes.

    Returns:
        tuple[bytes, bytes]: The 256-byte parameter block and the 768-byte
        name block.
    """
    params = (
        bytearray(params_raw) if params_raw and len(
            params_raw) == 256 else bytearray(b"\xff" * 256)
    )
    names = (
        bytearray(names_raw) if names_raw and len(
            names_raw) == 768 else bytearray(b"\xff" * 768)
    )
    if settings is None:
        return bytes(params), bytes(names)

    stored = parse_modulation_sections(bytes(params), bytes(names))
    channels = settings.channels[:16]

    def _encode_freq(value: Optional[int]) -> bytes:
        """Convert Hz to a LE uint16 in 10 kHz units; ``None``/<=0 gives 0.

        Args:
            value: Frequency in Hz, or ``None``.

        Returns:
            bytes: Two bytes, LE uint16 of ``value / 10000`` rounded and
            clamped to 0-0xFFFF.
        """
        if value is None or value <= 0:
            return b'\x00\x00'
        scaled = max(0, min(0xFFFF, int(round(value / 10_000))))
        return _encode_le_uint16(scaled)

    for idx, channel in enumerate(channels):
        old = stored.channels[idx]
        if channel.fm_frequency != old.fm_frequency:
            params[idx * 2: idx * 2 + 2] = _encode_freq(channel.fm_frequency)
        if channel.am_frequency != old.am_frequency:
            params[34 + idx * 2: 36 + idx *
                   2] = _encode_freq(channel.am_frequency)
        base = 69 + idx * 5
        if channel.ssb_frequency != old.ssb_frequency:
            params[base: base + 2] = _encode_freq(channel.ssb_frequency)
        if channel.ssb_bandwidth != old.ssb_bandwidth:
            params[base + 2] = (
                0
                if channel.ssb_bandwidth is None
                else channel.ssb_bandwidth & 0xFF
            )
        if channel.ssb_beat_offset != old.ssb_beat_offset:
            beat_value = (
                0
                if channel.ssb_beat_offset is None
                else max(-32768, min(32767, int(channel.ssb_beat_offset)))
            )
            params[base + 3: base + 5] = _encode_le_int16(beat_value)

        for table, new_name, old_name in (
            (0, channel.fm_name, old.fm_name),
            (256, channel.am_name, old.am_name),
            (512, channel.ssb_name, old.ssb_name),
        ):
            if new_name.rstrip('\x00') != old_name.rstrip('\x00'):
                offset = table + idx * 16
                names[offset: offset + 16] = _encode_gb2312(new_name, 16)

    for idx in range(len(channels), 16):
        params[idx * 2: idx * 2 + 2] = b"\xFF\xFF"
        params[34 + idx * 2: 34 + idx * 2 + 2] = b"\xFF\xFF"
        base = 69 + idx * 5
        params[base: base + 5] = b"\xFF" * 5
        names[idx * 16: idx * 16 + 16] = b"\xFF" * 16
        names[256 + idx * 16: 256 + idx * 16 + 16] = b"\xFF" * 16
        names[512 + idx * 16: 512 + idx * 16 + 16] = b"\xFF" * 16

    for index, attr in ((32, 'fm_current_channel'), (33, 'work_mode'),
                        (66, 'am_current_channel'), (67, 'modulation_mode'),
                        (68, 'am_rx_gain'), (149, 'ssb_current_channel'),
                        (150, 'ssb_step_index'), (151, 'am_step_index'),
                        (152, 'ssb_rx_gain')):
        value = getattr(settings, attr)
        if value is not None and value != getattr(stored, attr):
            params[index] = value & 0xFF

    return bytes(params), bytes(names)


def encode_aprs_section(
    settings: Optional[APRSSettings], raw: Optional[bytes]
) -> bytes:
    """Encode APRS settings into the 128-byte APRS block.

    Every field is only changed when its value differs from what
    :func:`parse_aprs_section` decodes from ``raw``, so an unedited block is
    written back byte-identical, including stored values outside the normal
    ranges (an N/S or W/E byte other than the letters, minutes above 59, bit
    7 of byte 27). A changed field is written normalised. A key missing from
    ``settings.fields`` writes 0xFF.

    Args:
        settings: Settings to write; ``None`` leaves ``raw`` as is.
        raw: The original 128 bytes; anything else starts from 0xFF.

    Returns:
        bytes: The 128-byte APRS block.
    """
    if raw and len(raw) == 128:
        data = bytearray(raw)
    else:
        data = bytearray(b"\xFF" * 128)
    if settings is None:
        return bytes(data)

    fields = settings.fields
    stored = parse_aprs_section(bytes(data)).fields

    def _edited(key: str) -> bool:
        """Return whether ``fields[key]`` differs from its decoded value.

        The decoded value is the one read from ``raw``.

        Args:
            key: Field key in ``settings.fields``.

        Returns:
            bool: ``True`` if the field must be written.
        """
        return fields.get(key) != stored.get(key)

    def _set(idx: int, key: str, mask: int = 0x0F) -> None:
        """Write ``fields[key]`` at ``idx`` under ``mask``.

        ``None`` writes 0xFF.

        Args:
            idx: Byte offset within the 128-byte APRS block.
            key: Field key in ``settings.fields``.
            mask: Bit mask of the field (default ``0x0F``).
        """
        value = fields.get(key)
        current = data[idx]
        if value is None:
            if current != 0xFF:
                data[idx] = 0xFF
            return
        encoded = int(value) & mask
        base = 0 if current == 0xFF else current & ~mask
        new_value = base | encoded
        if new_value != current:
            data[idx] = new_value

    _set(0, "aprs_switch")
    _set(1, "gps_switch")
    _set(2, "latlon_unit")
    _set(3, "speed_unit")
    _set(4, "distance_unit")
    _set(5, "altitude_unit")
    _set(6, "time_zone", mask=0x1F)

    if _edited("north_south"):
        north = fields.get("north_south")
        data[7] = 0xFF if north is None else (
            0x4E if int(north) == 0 else 0x53)
    for idx, key, limit in (
        (8, "latitude_minute", 59),
        (9, "latitude_degree", 90),
        (10, "latitude_second", 59),
        (12, "longitude_minute", 59),
        (13, "longitude_degree", 180),
        (14, "longitude_second", 59),
    ):
        if _edited(key):
            data[idx] = _encode_optional_bounded(fields.get(key), limit)
    if _edited("east_west"):
        east = fields.get("east_west")
        data[11] = 0xFF if east is None else (0x57 if int(east) == 0 else 0x45)

    if _edited("altitude"):
        altitude = fields.get("altitude")
        if altitude is None:
            data[15:17] = b"\xFF\xFF"
        else:
            alt = max(-10000, min(10000, int(altitude)))
            data[15:17] = alt.to_bytes(2, "little", signed=True)

    call_sign_value = fields.get("call_sign")
    raw_call_sign_bytes = data[17:23]
    raw_call_sign = _decode_ascii(data, 17, 6)
    if call_sign_value is None:
        if any(b != 0xFF for b in raw_call_sign_bytes):
            data[17:23] = _encode_ascii(None, 6)
    elif call_sign_value != raw_call_sign:
        data[17:23] = _encode_ascii(call_sign_value, 6)
    _set(23, "ssid")
    _set(24, "routing_select")
    _set(25, "my_position")
    _set(26, "radio_symbol")
    if _edited("user_defined_icon"):
        icon = fields.get("user_defined_icon")
        data[27] = 0xFF if icon is None else int(icon) & 0x7F
    _set(29, "aprs_priority")
    _set(30, "data_tx_delay")
    _set(32, "aprs_decode_prompt_tone")
    _set(33, "aprs_rx_auto_popup")
    _set(34, "beacon_tx_type")
    _set(36, "timed_beacon_time")
    _set(38, "mice_type")
    _set(39, "tnc_data_type")
    _set(40, "aprs_forward_channel")
    _set(41, "aprs_forward_routing")
    _set(42, "aprs_wait_forward")
    custom_one = fields.get("custom_routing_one")
    raw_custom_one_bytes = data[43:49]
    raw_custom_one = _decode_ascii(data, 43, 6)
    if custom_one is None:
        if any(b != 0xFF for b in raw_custom_one_bytes):
            data[43:49] = _encode_ascii(None, 6)
    elif custom_one != raw_custom_one:
        data[43:49] = _encode_ascii(custom_one, 6)
    _set(49, "custom_routing_one_ssid")
    custom_two = fields.get("custom_routing_two")
    raw_custom_two_bytes = data[50:56]
    raw_custom_two = _decode_ascii(data, 50, 6)
    if custom_two is None:
        if any(b != 0xFF for b in raw_custom_two_bytes):
            data[50:56] = _encode_ascii(None, 6)
    elif custom_two != raw_custom_two:
        data[50:56] = _encode_ascii(custom_two, 6)
    _set(56, "custom_routing_two_ssid")
    _set(78, "send_custom_messages")
    custom_messages = fields.get("custom_messages")
    raw_custom_messages_bytes = data[79:119]
    raw_custom_messages = _decode_gb2312(data, 79, max_len=40)
    if custom_messages is None:
        if any(b != 0xFF for b in raw_custom_messages_bytes):
            data[79:119] = b"\xFF" * 40
    elif custom_messages != raw_custom_messages:
        data[79:119] = _encode_gb2312(custom_messages, 40)

    return bytes(data)


# ---------------------------------------------------------------------------
# Decode helpers
# ---------------------------------------------------------------------------


def _decode_vfo_frequency(digits: bytes) -> Optional[int]:
    """Decode an 8-byte VFO frequency (one decimal digit per byte).

    The digits read as MHz with five decimals: ``1 4 5 5 0 0 0 0`` is
    145.50000 MHz.

    Args:
        digits: Eight bytes, each 0-9. Bytes outside 0-9 are not validated
            and produce a wrong value.

    Returns:
        int | None: Frequency in Hz, or ``None`` if all bytes are 0x00/0xFF.
    """
    if all(b in (0x00, 0xFF) for b in digits):
        return None
    value = int("".join(str(b) for b in digits))
    mhz = value / 100000.0
    return int(round(mhz * 1_000_000))


def _decode_offset_frequency(digits: bytes) -> Optional[int]:
    """Decode a 7-byte VFO offset (one decimal digit per byte).

    The digits read as MHz with four decimals: ``0 0 0 6 0 0 0`` is
    0.6000 MHz.

    Args:
        digits: Seven bytes, each 0-9.

    Returns:
        int | None: Offset in Hz, or ``None`` if all bytes are 0x00/0xFF.
    """
    if all(b in (0x00, 0xFF) for b in digits):
        return None
    value = int("".join(str(b) for b in digits))
    mhz = value / 10000.0
    return int(round(mhz * 1_000_000))


def _decode_dtmf_sequence(data: bytes, *, max_len: int = 5) -> str:
    """Decode a DTMF sequence stored as indexes into ``_DTMF_DIGITS``.

    Args:
        data: The stored bytes.
        max_len: Maximum number of symbols to read.

    Returns:
        str: The symbols up to the first 0xFF or ``max_len`` bytes; bytes
        that are not valid symbol indexes are skipped.
    """
    sequence = []
    for byte in data[:max_len]:
        if byte == 0xFF:
            break
        if 0 <= byte < len(_DTMF_DIGITS):
            sequence.append(_DTMF_DIGITS[byte])
    return "".join(sequence)


def _decode_le_uint16(buffer: bytes, offset: int) -> int:
    """Read an unsigned little-endian 16-bit value at ``offset``.

    Args:
        buffer: Source bytes.
        offset: Byte offset of the low byte.

    Returns:
        int: The value, 0-65535.
    """
    return int.from_bytes(buffer[offset: offset + 2], "little")


def _decode_le_int16(buffer: bytes, offset: int) -> int:
    """Read a signed little-endian 16-bit value at ``offset``.

    Args:
        buffer: Source bytes.
        offset: Byte offset of the low byte.

    Returns:
        int: The value, -32768 to 32767.
    """
    return int.from_bytes(buffer[offset: offset + 2], "little", signed=True)


def _decode_gb2312(buffer: bytes, offset: int, max_len: int = 12) -> str:
    """Decode a GB2312 string of at most ``max_len`` bytes.

    Bytes >= 0xA1 start a two-byte character. Decoding stops at 0x00 or
    0xFF; invalid sequences are replaced.

    Args:
        buffer: Source bytes.
        offset: Start of the string.
        max_len: Maximum number of bytes to consume.

    Returns:
        str: The decoded, stripped text.
    """
    data = bytearray()
    consumed = 0
    buf_len = len(buffer)
    while consumed < max_len and (offset + consumed) < buf_len:
        byte = buffer[offset + consumed]
        if byte in (0xFF, 0x00):
            break
        if (
            byte >= 0xA1
            and consumed + 1 < max_len
            and (offset + consumed + 1) < buf_len
        ):
            data.extend(buffer[offset + consumed: offset + consumed + 2])
            consumed += 2
        else:
            data.append(byte)
            consumed += 1
    if not data:
        return ""
    return bytes(data).decode("gb2312", errors="replace").strip()


def _decode_ascii(buffer: bytes, offset: int, max_len: int) -> str:
    """Decode an ASCII string of at most ``max_len`` bytes.

    Args:
        buffer: Source bytes.
        offset: Start of the string.
        max_len: Maximum length; 0x00 or 0xFF ends the string earlier.

    Returns:
        str: The decoded, stripped text; non-ASCII bytes are dropped.
    """
    length = 0
    buf_len = len(buffer)
    for idx in range(max_len):
        if (offset + idx) >= buf_len:
            break
        if buffer[offset + idx] in (0xFF, 0x00):
            break
        length += 1
    if length == 0:
        return ""
    return (
        buffer[offset: offset + length]
        .decode("ascii", errors="ignore")
        .strip()
    )

# ---------------------------------------------------------------------------
# Encode helper utilities
# ---------------------------------------------------------------------------


def _encode_vfo_frequency(hz: Optional[int]) -> bytes:
    """Encode a frequency into 8 VFO digit bytes (MHz with five decimals).

    Args:
        hz: Frequency in Hz, or ``None`` for 0xFF x 8.

    Returns:
        bytes: Eight bytes, one decimal digit each.
    """
    if hz is None:
        return b"\xFF" * 8
    mhz = hz / 1_000_000.0
    digits = f"{mhz:0.5f}".replace(".", "")
    digits = digits[:8].rjust(8, "0")
    return bytes(int(ch) for ch in digits)


def _encode_offset_frequency(hz: Optional[int]) -> bytes:
    """Encode an offset into 7 VFO digit bytes (MHz with four decimals).

    Args:
        hz: Offset in Hz, or ``None`` for 0xFF x 7.

    Returns:
        bytes: Seven bytes, one decimal digit each.
    """
    if hz is None:
        return b"\xFF" * 7
    value = int(round((hz / 1_000_000.0) * 10000))
    digits = f"{value:07d}"
    return bytes(int(ch) for ch in digits)


def _encode_dtmf_sequence(seq: str, max_len: int) -> bytes:
    """Encode DTMF symbols as indexes into ``_DTMF_DIGITS``.

    Unknown symbols are skipped (their position stays 0xFF).

    Args:
        seq: DTMF symbols, e.g. ``"123A#"``.
        max_len: Field length in bytes.

    Returns:
        bytes: ``max_len`` bytes padded with 0xFF.
    """
    out = bytearray(b"\xFF" * max_len)
    if not seq:
        return bytes(out)
    for idx, char in enumerate(seq[:max_len]):
        pos = _DTMF_DIGITS.find(char)
        if pos == -1:
            pos = _DTMF_DIGITS.find(char.upper())
        if pos == -1:
            continue
        out[idx] = pos
    return bytes(out)


def _encode_le_uint16(value: int) -> bytes:
    """Encode a value as unsigned little-endian 16-bit; negatives become 0.

    Args:
        value: Value to encode; must not exceed 0xFFFF.

    Returns:
        bytes: Two bytes, low byte first.
    """
    return int(max(0, value)).to_bytes(2, "little", signed=False)


def _encode_le_int16(value: int) -> bytes:
    """Encode a value as signed little-endian 16-bit.

    Args:
        value: Value to encode, -32768 to 32767.

    Returns:
        bytes: Two bytes, low byte first (two's complement).
    """
    return int(value).to_bytes(2, "little", signed=True)


def _encode_gb2312(text: Optional[str], max_len: int) -> bytes:
    """Encode text as GB2312 into a fixed-length field.

    Text longer than ``max_len`` bytes is cut before the first character
    that does not fit completely, so a two-byte character is never halved.

    Args:
        text: Text to encode; unencodable characters are dropped.
        max_len: Field length in bytes.

    Returns:
        bytes: ``max_len`` bytes padded with 0xFF.
    """
    if not text:
        return b"\xFF" * max_len
    encoded = bytearray()
    for char in text:
        char_bytes = char.encode("gb2312", errors="ignore")
        if len(encoded) + len(char_bytes) > max_len:
            break
        encoded += char_bytes
    return bytes(encoded) + b"\xFF" * (max_len - len(encoded))


def _encode_ascii(text: Optional[str], length: int) -> bytes:
    """Encode text as ASCII into a fixed-length field.

    Args:
        text: Text to encode; non-ASCII characters are dropped.
        length: Field length in bytes.

    Returns:
        bytes: ``length`` bytes padded with 0xFF.
    """
    if not text:
        return b"\xFF" * length
    encoded = text.encode("ascii", errors="ignore")[:length]
    return encoded + b"\xFF" * (length - len(encoded))


def _encode_optional_bounded(value: Any, maximum: int) -> int:
    """Encode an optional value as one byte, capped at ``maximum``.

    Args:
        value: Value to encode, or ``None``.
        maximum: Upper bound.

    Returns:
        int: 0xFF for ``None``, otherwise ``min(maximum, value)``.
    """
    if value is None:
        return 0xFF
    return min(maximum, int(value)) & 0xFF


# ===========================================================================
# 3. Settings API: validated access to the settings sections
# ===========================================================================

class SettingsError(ValueError):
    """Raised when a setting is given a value outside its allowed range."""


@dataclass(frozen=True)
class SettingSpec:
    """Validation rule for one setting."""

    kind: str  # "bool", "int", "enum", "string"
    """``"bool"``, ``"int"``, ``"enum"`` or ``"string"``."""
    min_value: Optional[int] = None
    """Lowest allowed value for ``"int"``."""
    max_value: Optional[int] = None
    """Highest allowed value for ``"int"``."""
    choices: Optional[Iterable[int]] = None
    """Allowed values for ``"enum"``."""
    max_length: Optional[int] = None
    """Maximum length for ``"string"``."""

# ---------------------------------------------------------------------------
# Function block helpers ----------------------------------------------------
# ---------------------------------------------------------------------------


CHANNEL_DIVIDE_ZONE = 0
"""Value of the function setting ``divide_channel`` (byte 0x9026) for the
CPS choice *Zone CH Mode*: the radio shows 10 zones of 99 channels.
Measured on hardware (firmware 0.29, CPS v1.3.3)."""

CHANNEL_DIVIDE_ALL = 1
"""Value of the function setting ``divide_channel`` (byte 0x9026) for the
CPS choice *All CH Mode*: the radio shows one list of channels 1-990, the
zones placed one after the other; empty channels stay empty. Measured on
hardware (firmware 0.29, CPS v1.3.3); switching the mode changed no other
byte of the clone image."""

_FUNCTION_SPECS: Dict[str, SettingSpec] = {
    "sql": SettingSpec("int", 0, 9),
    "save_mode": SettingSpec("int", 0, 3),
    "vox": SettingSpec("int", 0, 9),
    "auto_backlight": SettingSpec("int", 0, 9),
    "tdr": SettingSpec("bool"),
    "tot": SettingSpec("int", 0, 9),
    "beep_prompt": SettingSpec("bool"),
    "voice_prompt": SettingSpec("enum", choices=tuple(range(0, 3))),
    "language": SettingSpec("enum", choices=tuple(range(0, 3))),
    "dtmf_mode": SettingSpec("enum", choices=tuple(range(0, 4))),
    "scan_mode": SettingSpec("enum", choices=tuple(range(0, 3))),
    "ptt_id": SettingSpec("enum", choices=tuple(range(0, 4))),
    "send_id_delay": SettingSpec("int", 0, 9),
    "display_mode_a": SettingSpec("enum", choices=(0, 1, 2)),
    "display_mode_b": SettingSpec("enum", choices=(0, 1, 2)),
    "display_mode_c": SettingSpec("enum", choices=(0, 1, 2)),
    "auto_key_lock": SettingSpec("bool"),
    "alarm_mode": SettingSpec("enum", choices=tuple(range(0, 3))),
    "alarm_sound": SettingSpec("enum", choices=tuple(range(0, 3))),
    "tail_noise_clear": SettingSpec("bool"),
    "pass_repeater_noise_clear": SettingSpec("bool"),
    "pass_repeater_noise_detect": SettingSpec("bool"),
    "sound_tx_end": SettingSpec("bool"),
    "current_work_mode": SettingSpec("enum", choices=(0, 1, 2)),
    "fm_radio": SettingSpec("bool"),
    "work_mode_a": SettingSpec("enum", choices=(0, 1, 2, 3)),
    "work_mode_b": SettingSpec("enum", choices=(0, 1, 2, 3)),
    "work_mode_c": SettingSpec("enum", choices=(0, 1, 2, 3)),
    "lock_keyboard": SettingSpec("bool"),
    "power_on_message": SettingSpec("enum", choices=tuple(range(0, 3))),
    "bt_write_switch": SettingSpec("bool"),
    "rtone": SettingSpec("enum", choices=tuple(range(0, 3))),
    "vox_delay": SettingSpec("int", 0, 9),
    "timer_menu_quit": SettingSpec("int", 0, 9),
    "power_on_delay": SettingSpec("enum", choices=tuple(range(0, 15))),
    "weather_channel": SettingSpec("enum", choices=tuple(range(0, 10))),
    "divide_channel": SettingSpec(
        "enum", choices=(CHANNEL_DIVIDE_ZONE, CHANNEL_DIVIDE_ALL)),
    "subaudio_scan_save": SettingSpec("bool"),
    "vox_switch": SettingSpec("bool"),
    "key_side1_short": SettingSpec("enum", choices=tuple(range(0, 8))),
    "key_side1_long": SettingSpec("enum", choices=tuple(range(0, 8))),
    "key_side2_short": SettingSpec("enum", choices=tuple(range(0, 7))),
    "key_side2_long": SettingSpec("enum", choices=tuple(range(0, 7))),
    "current_work_area_a": SettingSpec("enum", choices=tuple(range(0, 16))),
    "current_work_area_b": SettingSpec("enum", choices=tuple(range(0, 16))),
    "current_work_area_c": SettingSpec("enum", choices=tuple(range(0, 16))),
    "ab_uv_transfer": SettingSpec("bool"),
    "sound_transfer": SettingSpec("bool"),
    "key0_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key1_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key2_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key3_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key4_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key5_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key6_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key7_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key8_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "key9_long": SettingSpec("enum", choices=tuple(range(0, 32))),
    "radio_rx_interruption": SettingSpec("bool"),
    "breathing_light": SettingSpec("bool"),
    "noaa_alarm": SettingSpec("bool"),
    "radio_backlight": SettingSpec("bool"),
    "vfo_scan_low": SettingSpec("int", 18, 999),
    "vfo_scan_high": SettingSpec("int", 18, 999),
}
"""Validation rule per function setting, keyed by the names in
:class:`FunctionSettings`.

``key_side1_short/long`` are PF1 Short/Long in the CPS (8 functions: Radio,
Moni, Scan, Search, SOS, Spectrum, BeaconTx, PTTC = 0-7); ``key_side2_*``
are PF2 (the same without PTTC, 0-6). Confirmed on a radio.

Added in 0.1.9, from the vendor CPS v1.3.3 as analysed by KM6ZJE, not yet
measured on a radio: ``power_on_delay`` (0x9024, index 0-14 for 0.2-3.0 s
in steps of 0.2 s), ``radio_rx_interruption`` (0x9045, the FM radio is
interrupted when a signal is received), ``breathing_light`` (0x9046),
``noaa_alarm`` (0x9047), ``radio_backlight`` (0x9048, backlight while the
FM radio plays), all four 0 = Off, 1 = On; ``vfo_scan_low`` and
``vfo_scan_high`` (0x9049-0x904A and 0x904B-0x904C, 16-bit little-endian,
VFO scan range in whole MHz, 18-999).
"""


def function_keys() -> Iterable[str]:
    """List the names of all function settings.

    Returns:
        Iterable[str]: Keys accepted by :func:`get_function_value` and
        :func:`set_function_value`.
    """
    return _FUNCTION_SPECS.keys()


def _coerce_bool(value) -> int:
    """Convert ``True``/``False``/0/1 to 0 or 1.

    Args:
        value: Proposed value for a boolean setting.

    Returns:
        int: 1 for ``True``/1, 0 for ``False``/0.

    Raises:
        SettingsError: For any other value.
    """
    if isinstance(value, bool):
        return 1 if value else 0
    if value in (0, 1):
        return int(value)
    raise SettingsError("Boolean setting expects True/False or 0/1")


def _validate(spec: SettingSpec, value) -> int:
    """Check ``value`` against ``spec`` and return the value to store.

    Args:
        spec: Validation rule.
        value: Proposed value.

    Returns:
        int: The value to store (0/1 for booleans).

    Raises:
        SettingsError: If the value is of the wrong type or out of range, or
            if ``spec.kind`` is not ``bool``/``int``/``enum`` (strings are
            validated by :func:`set_aprs_value`).
    """
    if spec.kind == "bool":
        return _coerce_bool(value)
    if not isinstance(value, int):
        raise SettingsError("Setting expects integer value")
    if spec.kind == "int":
        if spec.min_value is not None and value < spec.min_value:
            raise SettingsError(
                f"Value {value} below minimum {spec.min_value}")
        if spec.max_value is not None and value > spec.max_value:
            raise SettingsError(
                f"Value {value} above maximum {spec.max_value}")
        return value
    if spec.kind == "enum":
        if spec.choices is not None and value not in spec.choices:
            raise SettingsError(
                f"Value {value} not in allowed choices {tuple(spec.choices)}")
        return value
    raise SettingsError(f"Unsupported setting kind {spec.kind}")


def get_function_value(settings: FunctionSettings, key: str):
    """Read one function setting.

    Args:
        settings: Function settings.
        key: Setting name (see :func:`function_keys`).

    Returns:
        bool | int | None: A ``bool`` for boolean settings, otherwise the
        stored integer; ``None`` if not set.

    Raises:
        KeyError: If ``key`` is unknown.
    """
    if key not in _FUNCTION_SPECS:
        raise KeyError(key)
    value = settings.values.get(key)
    if value is None:
        return None
    spec = _FUNCTION_SPECS[key]
    if spec.kind == "bool":
        return bool(value)
    return value


def set_function_value(settings: FunctionSettings, key: str, value) -> None:
    """Validate and store one function setting.

    Args:
        settings: Function settings to update.
        key: Setting name (see :func:`function_keys`).
        value: New value, or ``None`` to mark it as not set.

    Raises:
        KeyError: If ``key`` is unknown.
        SettingsError: If ``value`` is not allowed.
    """
    if key not in _FUNCTION_SPECS:
        raise KeyError(key)
    if value is None:
        settings.values[key] = None
        return
    spec = _FUNCTION_SPECS[key]
    encoded = _validate(spec, value)
    settings.values[key] = encoded

# ---------------------------------------------------------------------------
# APRS helpers --------------------------------------------------------------
# ---------------------------------------------------------------------------


_APRS_SPECS: Dict[str, SettingSpec] = {
    "aprs_switch": SettingSpec("bool"),
    "gps_switch": SettingSpec("bool"),
    "latlon_unit": SettingSpec("enum", choices=(0, 1)),
    "speed_unit": SettingSpec("enum", choices=(0, 1)),
    "distance_unit": SettingSpec("enum", choices=(0, 1)),
    "altitude_unit": SettingSpec("enum", choices=(0, 1)),
    "time_zone": SettingSpec("int", 0, 23),
    "north_south": SettingSpec("enum", choices=(0, 1)),
    "latitude_minute": SettingSpec("int", 0, 59),
    "latitude_degree": SettingSpec("int", 0, 90),
    "latitude_second": SettingSpec("int", 0, 59),
    "east_west": SettingSpec("enum", choices=(0, 1)),
    "longitude_minute": SettingSpec("int", 0, 59),
    "longitude_degree": SettingSpec("int", 0, 180),
    "longitude_second": SettingSpec("int", 0, 59),
    "altitude": SettingSpec("int", -10000, 10000),
    "call_sign": SettingSpec("string", max_length=6),
    "ssid": SettingSpec("enum", choices=tuple(range(0, 16))),
    "routing_select": SettingSpec("enum", choices=tuple(range(0, 6))),
    "my_position": SettingSpec("enum", choices=tuple(range(0, 6))),
    "radio_symbol": SettingSpec("enum", choices=tuple(range(0, 5))),
    "user_defined_icon": SettingSpec("enum", choices=tuple(range(0, 128))),
    "aprs_priority": SettingSpec("enum", choices=tuple(range(0, 3))),
    "data_tx_delay": SettingSpec("int", 0, 9),
    "aprs_decode_prompt_tone": SettingSpec("bool"),
    "aprs_rx_auto_popup": SettingSpec("bool"),
    "beacon_tx_type": SettingSpec("enum", choices=tuple(range(0, 3))),
    "timed_beacon_time": SettingSpec("enum", choices=tuple(range(0, 10))),
    "mice_type": SettingSpec("enum", choices=tuple(range(0, 4))),
    "tnc_data_type": SettingSpec("enum", choices=tuple(range(0, 4))),
    "aprs_forward_channel": SettingSpec("enum", choices=tuple(range(0, 16))),
    "aprs_forward_routing": SettingSpec("enum", choices=tuple(range(0, 6))),
    "aprs_wait_forward": SettingSpec("int", 0, 9),
    "custom_routing_one": SettingSpec("string", max_length=6),
    "custom_routing_one_ssid": SettingSpec(
        "enum", choices=tuple(range(0, 16))
    ),
    "custom_routing_two": SettingSpec("string", max_length=6),
    "custom_routing_two_ssid": SettingSpec(
        "enum", choices=tuple(range(0, 16))
    ),
    "send_custom_messages": SettingSpec("bool"),
    "custom_messages": SettingSpec("string", max_length=40),
}
"""Validation rule per APRS setting, keyed by the names in
:class:`APRSSettings`.

``timed_beacon_time`` is the index of CPS *Timed Beacon Time* (30 sec, 1, 2,
3, 5, 10, 15, 20, 30, 60 min = 0-9; 30 sec = 0 confirmed on a radio, the
rest follows the CPS list order). ``radio_symbol`` is the index of CPS
*Radio Symbol* (Pedestrians, Bicycles, Cars, RecreationalVehicles,
UserDefined = 0-4; 0 and 4 confirmed on a radio).
"""


def aprs_keys() -> Iterable[str]:
    """List the names of all APRS settings.

    Returns:
        Iterable[str]: Keys accepted by :func:`get_aprs_value` and
        :func:`set_aprs_value`.
    """
    return _APRS_SPECS.keys()


def get_aprs_value(settings: APRSSettings, key: str):
    """Read one APRS setting.

    Args:
        settings: APRS settings.
        key: Setting name (see :func:`aprs_keys`).

    Returns:
        bool | int | str | None: A ``bool`` for boolean settings, otherwise
        the stored value; ``None`` if not set.

    Raises:
        KeyError: If ``key`` is unknown.
    """
    if key not in _APRS_SPECS:
        raise KeyError(key)
    value = settings.fields.get(key)
    spec = _APRS_SPECS[key]
    if value is None:
        return None
    if spec.kind == "bool":
        return bool(value)
    return value


def set_aprs_value(settings: APRSSettings, key: str, value) -> None:
    """Validate and store one APRS setting.

    Args:
        settings: APRS settings to update.
        key: Setting name (see :func:`aprs_keys`).
        value: New value, or ``None`` to mark it as not set.

    Raises:
        KeyError: If ``key`` is unknown.
        SettingsError: If ``value`` is not allowed.
    """
    if key not in _APRS_SPECS:
        raise KeyError(key)
    if value is None:
        settings.fields[key] = None
        return
    spec = _APRS_SPECS[key]
    if spec.kind == "string":
        if not isinstance(value, str):
            raise SettingsError("String setting expects str value")
        if spec.max_length is not None and len(value) > spec.max_length:
            raise SettingsError(
                f"String '{value}' longer than allowed "
                f"{spec.max_length} characters"
            )
        settings.fields[key] = value
        return
    encoded = _validate(spec, value)
    settings.fields[key] = encoded

# ---------------------------------------------------------------------------
# DTMF helpers --------------------------------------------------------------
# ---------------------------------------------------------------------------


_ALLOWED_DTMF = set("0123456789ABCD*#")
"""Characters accepted in DTMF IDs and code groups."""


def _validate_dtmf_string(value: str, max_len: int) -> str:
    """Check a DTMF string and return it stripped.

    Args:
        value: DTMF symbols (``0-9``, ``A-D``, ``*``, ``#``).
        max_len: Maximum number of symbols.

    Returns:
        str: The stripped value.

    Raises:
        SettingsError: If the value is not a string, too long or contains
            other characters.
    """
    if not isinstance(value, str):
        raise SettingsError("DTMF sequence must be a string")
    filtered = value.strip()
    if len(filtered) > max_len:
        raise SettingsError(
            f"DTMF value '{value}' exceeds {max_len} characters")
    if not all(ch in _ALLOWED_DTMF for ch in filtered):
        raise SettingsError("DTMF value contains invalid characters")
    return filtered


def get_dtmf_current_id(settings: DTMFSettings) -> str:
    """Return the radio's own DTMF ID.

    Args:
        settings: DTMF settings to read.

    Returns:
        str: The own ID as DTMF symbols (up to 5).
    """
    return settings.current_id


def set_dtmf_current_id(settings: DTMFSettings, value: str) -> None:
    """Set the radio's own DTMF ID (up to 5 symbols).

    Args:
        settings: DTMF settings to update.
        value: New ID; surrounding whitespace is stripped.

    Raises:
        SettingsError: If the ID is invalid.
    """
    settings.current_id = _validate_dtmf_string(value, 5)


def get_dtmf_ptt_mode(settings: DTMFSettings) -> Optional[int]:
    """Return the PTT ID mode (0 off, 1 BOT, 2 EOT, 3 both), or ``None``.

    Args:
        settings: DTMF settings to read.

    Returns:
        Optional[int]: The mode, or ``None`` if not set.
    """
    return settings.ptt_id_mode


def set_dtmf_ptt_mode(settings: DTMFSettings, value: Optional[int]) -> None:
    """Set the PTT ID mode.

    Args:
        settings: DTMF settings to update.
        value: 0 off, 1 BOT, 2 EOT, 3 both, or ``None`` for not set.

    Raises:
        SettingsError: If ``value`` is not 0-3 or ``None``.
    """
    if value is None:
        settings.ptt_id_mode = None
        return
    if value not in (0, 1, 2, 3):
        raise SettingsError("DTMF PTT mode must be 0-3")
    settings.ptt_id_mode = value


def get_dtmf_code_group(settings: DTMFSettings, index: int) -> str:
    """Return DTMF code group ``index`` (0-based).

    Args:
        settings: DTMF settings to read.
        index: Code group number, 0-based.

    Returns:
        str: The code group as DTMF symbols (up to 6).

    Raises:
        IndexError: If ``index`` is negative or not below the number of
            code groups.
    """
    if not 0 <= index < len(settings.code_groups):
        raise IndexError(index)
    return settings.code_groups[index]


def set_dtmf_code_group(
    settings: DTMFSettings, index: int, value: str
) -> None:
    """Set DTMF code group ``index`` (0-based, up to 6 symbols).

    Args:
        settings: DTMF settings to update.
        index: Code group number, 0-based.
        value: New code; surrounding whitespace is stripped.

    Raises:
        IndexError: If ``index`` is out of range.
        SettingsError: If the code is invalid.
    """
    if not 0 <= index < len(settings.code_groups):
        raise IndexError(index)
    settings.code_groups[index] = _validate_dtmf_string(value, 6)


# ===========================================================================
# 4. Image: the parsed form of a complete clone image
# ===========================================================================

CHANNEL_LOG = logging.getLogger(__name__ + ".image")
"""Default logger for :class:`RadioImage` parsing and serialisation."""

ZONE_COUNT = 10
"""Number of zones in the radio (CPS: arrayZoneName[10])."""

ZONE_SIZE = 99
"""Channels per zone (CPS: channelList[990] = 10 x 99)."""

CHANNEL_COUNT = ZONE_COUNT * ZONE_SIZE
"""Total number of memory channels supported by the radio (990)."""

CHANNEL_SIZE = 32
"""Size in bytes of a single channel record."""

CHANNEL_DATA_BYTES = CHANNEL_COUNT * CHANNEL_SIZE
"""Bytes occupied by the 990 channel records (0x0000-0x7BBF)."""

CHANNEL_SECTION_BYTES = 0x8000
"""Total byte length of the channel segment within the clone image.

The segment runs up to the VFO block at 0x8000. Bytes after the last channel
record (0x7BC0-0x7FFF) are kept verbatim in the image; the driver never
writes past 0x7BFF."""

LEGACY_CHANNEL_SECTION_BYTES = 0x7800
"""Channel segment size used by older versions of this driver (960 slots)."""

VFO_DATA_BYTES = 96
"""Used bytes of the VFO segment (three 32-byte entries)."""
VFO_SEGMENT_BYTES = 0x100
"""Size of the VFO segment read from 0x8000."""
FUNCTION_DATA_BYTES = 96
"""Used bytes of the function segment."""
FUNCTION_SEGMENT_BYTES = 0x100
"""Size of the function segment read from 0x9000."""
DTMF_DATA_BYTES = 384
"""Used bytes of the DTMF segment (32 info + 22 x 16 code groups)."""
DTMF_SEGMENT_BYTES = 0x200
"""Size of the DTMF segment read from 0xA000."""
MODULATION_PARAM_DATA_BYTES = 256
"""Used bytes of the modulation parameter segment."""
MODULATION_PARAM_SEGMENT_BYTES = 0x200
"""Size of the modulation parameter segment read from 0xB000."""
MODULATION_NAME_SEGMENT_BYTES = 0x300
"""Size of the modulation name segment read from 0xD000
(3 tables x 16 names x 16 bytes).
"""
APRS_SEGMENT_BYTES = 0x80
"""Size of the APRS block (separate address space, commands 0x54/0x58)."""
ZONE_NAME_SEGMENT_BYTES = 0x100
"""Zone names at radio address 0xC000: 10 x 16 bytes (confirmed on a real
RT-950 Pro: zone 1 at 0xC000, zone 2 at 0xC010 ... zone 10 at 0xC090).
Read as two 0x80 blocks (0xC000-0xC0FF)."""
ZONE_NAME_ADDRESS = 0xC000
"""Radio address of the first zone name."""
ZONE_NAME_STRIDE = 16
"""Distance in bytes between consecutive zone-name slots."""
ZONE_NAME_READ_LENGTH = 16
"""Decode up to the full 16-byte slot, stopping at 0x00/0xFF padding."""
ZONE_NAME_LENGTH = 12
"""Maximum length of a zone name: the CPS (*Cur Zone Name*) cuts a name to
12 characters, confirmed on a radio. The 16-byte slot is padded after it."""

KNOWN_SEGMENT_BYTES = (
    VFO_SEGMENT_BYTES
    + FUNCTION_SEGMENT_BYTES
    + DTMF_SEGMENT_BYTES
    + MODULATION_PARAM_SEGMENT_BYTES
    + MODULATION_NAME_SEGMENT_BYTES
    + APRS_SEGMENT_BYTES
    + ZONE_NAME_SEGMENT_BYTES
)
"""Total size of all segments after the channel segment."""


def _decode_zone_name(raw: bytes) -> str:
    """Decode one 16-byte zone-name slot as ASCII up to the first 0x00/0xFF.

    Args:
        raw: The slot bytes; only the first ``ZONE_NAME_READ_LENGTH`` are used.

    Returns:
        str: The stripped name; invalid bytes are replaced, ``""`` if empty.
    """
    text = bytearray()
    for byte in raw[:ZONE_NAME_READ_LENGTH]:
        if byte in (0x00, 0xFF):
            break
        text.append(byte)
    return text.decode("ascii", errors="replace").strip()


def parse_zone_names(segment: bytes) -> List[str]:
    """Decode the ten zone names from the zone-name segment.

    Args:
        segment: The segment read from 0xC000 (at least 160 bytes).

    Returns:
        list[str]: Ten names; ``""`` means no name is set.
    """
    return [
        _decode_zone_name(
            segment[i * ZONE_NAME_STRIDE: (i + 1) * ZONE_NAME_STRIDE])
        for i in range(ZONE_COUNT)
    ]


def encode_zone_names(names: Optional[List[str]], raw: bytes) -> bytes:
    """Write changed zone names into the zone-name segment.

    Unchanged names stay byte-identical. A changed name is cut to
    ``ZONE_NAME_LENGTH`` ASCII characters and padded with the padding byte
    (0x00 or 0xFF) the slot already used.

    Args:
        names: Ten names, or ``None`` to leave the segment untouched.
        raw: The original segment; padded with 0xFF to
            ``ZONE_NAME_SEGMENT_BYTES``.

    Returns:
        bytes: The segment, ``ZONE_NAME_SEGMENT_BYTES`` long.
    """
    data = bytearray(raw.ljust(ZONE_NAME_SEGMENT_BYTES, b"\xFF"))
    if names is None:
        return bytes(data)
    for i, name in enumerate(names[:ZONE_COUNT]):
        start = i * ZONE_NAME_STRIDE
        if name == _decode_zone_name(data[start: start + ZONE_NAME_STRIDE]):
            continue
        encoded = name.encode("ascii", errors="ignore")[:ZONE_NAME_LENGTH]
        old = bytes(data[start: start + ZONE_NAME_STRIDE])
        # keep the padding byte the radio already uses for this slot
        used = len(old.rstrip(b"\x00\xFF"))
        pad = 0x00 if used < len(old) and old[used] == 0x00 else 0xFF
        width = max(ZONE_NAME_LENGTH, used)
        data[start: start + width] = encoded.ljust(width, bytes([pad]))
    return bytes(data)


def _chunk(iterable: Sequence[int], size: int) -> Iterable[bytes]:
    """Yield consecutive ``size``-byte chunks; a short final chunk is dropped.

    Args:
        iterable: Byte sequence to split (the channel segment).
        size: Chunk length in bytes (``CHANNEL_SIZE`` at the call site).

    Yields:
        bytes: The next chunk of exactly ``size`` bytes.
    """
    for i in range(0, len(iterable), size):
        chunk = iterable[i: i + size]
        if len(chunk) == size:
            yield bytes(chunk)


@dataclass
class RadioImage:
    """Parsed contents of a complete clone image.

    The image bytes are the concatenation of ``DEFAULT_SEGMENTS``: the
    0x8000-byte channel segment followed by the settings segments, the APRS
    block and the zone names. :meth:`from_bytes` and :meth:`to_bytes`
    convert between bytes and this structure.
    """

    channels: List[ChannelRecord]
    """The 990 channel records, slot 0 first."""
    vfo: Optional[List[VFOSettings]] = None
    """VFO A/B/C, or ``None`` if the image is too short."""
    function: Optional[FunctionSettings] = None
    """Function settings, or ``None``."""
    dtmf: Optional[DTMFSettings] = None
    """DTMF settings, or ``None``."""
    modulation: Optional[ModulationSettings] = None
    """Modulation settings, or ``None``."""
    aprs: Optional[APRSSettings] = None
    """APRS settings, or ``None``."""
    remainder: bytes = b""
    """All bytes after the channel segment, as read. Used as the base when re-
    encoding, so unknown bytes survive.
    """
    channel_extra: bytes = b""
    """Bytes 0x7BC0-0x7FFF after the last channel, kept verbatim."""
    zone_names: Optional[List[str]] = None
    """Ten zone names, or ``None`` if not present."""

    @classmethod
    def from_bytes(
        cls,
        blob: bytes,
        *,
        logger: Optional[logging.Logger] = None,
    ) -> "RadioImage":
        """Parse a raw clone image.

        Sections beyond the end of ``blob`` are left as ``None``.

        Args:
            blob: Image bytes in ``DEFAULT_SEGMENTS`` order; at least the
                0x8000-byte channel segment.
            logger: Logger for decoding warnings; defaults to ``CHANNEL_LOG``.

        Returns:
            RadioImage: The parsed image.

        Raises:
            ValueError: If ``blob`` is shorter than the channel segment or a
                channel cannot be decoded.
        """
        logger = logger or CHANNEL_LOG
        if len(blob) < CHANNEL_SECTION_BYTES:
            raise ValueError(
                f"Clone image is too small ({len(blob)} bytes); "
                f"expected at least {CHANNEL_SECTION_BYTES}"
            )

        channel_bytes = memoryview(blob)[:CHANNEL_DATA_BYTES]
        channels: List[ChannelRecord] = []
        for index, chunk in enumerate(_chunk(channel_bytes, CHANNEL_SIZE)):
            try:
                record = ChannelRecord.from_bytes(chunk, logger=logger)
            except ValueError as exc:
                raise ValueError(
                    f"Failed to decode channel {index}: {exc}") from exc
            channels.append(record)

        offset = CHANNEL_SECTION_BYTES
        vfo: Optional[List[VFOSettings]] = None
        function: Optional[FunctionSettings] = None
        dtmf: Optional[DTMFSettings] = None
        modulation: Optional[ModulationSettings] = None
        aprs: Optional[APRSSettings] = None

        if len(blob) >= offset + VFO_SEGMENT_BYTES:
            vfo_segment = bytes(blob[offset: offset + VFO_SEGMENT_BYTES])
            vfo = parse_vfo_section(vfo_segment[:VFO_DATA_BYTES])
        offset += VFO_SEGMENT_BYTES

        if len(blob) >= offset + FUNCTION_SEGMENT_BYTES:
            function_segment = bytes(
                blob[offset: offset + FUNCTION_SEGMENT_BYTES])
            function = parse_function_section(
                function_segment[:FUNCTION_DATA_BYTES])
        offset += FUNCTION_SEGMENT_BYTES

        if len(blob) >= offset + DTMF_SEGMENT_BYTES:
            dtmf_segment = bytes(blob[offset: offset + DTMF_SEGMENT_BYTES])
            dtmf = parse_dtmf_section(dtmf_segment[:DTMF_DATA_BYTES])
        offset += DTMF_SEGMENT_BYTES

        if (
            len(blob)
            >= offset
            + MODULATION_PARAM_SEGMENT_BYTES
            + MODULATION_NAME_SEGMENT_BYTES
        ):
            params_segment = bytes(
                blob[offset: offset + MODULATION_PARAM_SEGMENT_BYTES])
            names_segment = bytes(
                blob[
                    offset
                    + MODULATION_PARAM_SEGMENT_BYTES: offset
                    + MODULATION_PARAM_SEGMENT_BYTES
                    + MODULATION_NAME_SEGMENT_BYTES
                ]
            )
            modulation = parse_modulation_sections(
                params_segment[:MODULATION_PARAM_DATA_BYTES],
                names_segment[:MODULATION_NAME_SEGMENT_BYTES],
            )
        offset += (
            MODULATION_PARAM_SEGMENT_BYTES + MODULATION_NAME_SEGMENT_BYTES
        )

        if len(blob) >= offset + APRS_SEGMENT_BYTES:
            aprs_data = bytes(blob[offset: offset + APRS_SEGMENT_BYTES])
            aprs = parse_aprs_section(aprs_data[:APRS_SEGMENT_BYTES])
        offset += APRS_SEGMENT_BYTES

        zone_names: Optional[List[str]] = None
        if len(blob) >= offset + ZONE_NAME_SEGMENT_BYTES:
            zone_names = parse_zone_names(
                bytes(blob[offset: offset + ZONE_NAME_SEGMENT_BYTES]))

        remainder = bytes(blob[CHANNEL_SECTION_BYTES:])
        channel_extra = bytes(blob[CHANNEL_DATA_BYTES:CHANNEL_SECTION_BYTES])
        return cls(
            channels=channels,
            vfo=vfo,
            function=function,
            dtmf=dtmf,
            modulation=modulation,
            aprs=aprs,
            remainder=remainder,
            channel_extra=channel_extra,
            zone_names=zone_names,
        )

    @classmethod
    def from_file(
        cls,
        path: Path,
        *,
        logger: Optional[logging.Logger] = None,
    ) -> "RadioImage":
        """Load and parse an image file.

        Args:
            path: File containing a raw clone image.
            logger: Logger for decoding warnings.

        Returns:
            RadioImage: The parsed image (see :meth:`from_bytes`).

        Raises:
            ValueError: If the file cannot be read or parsed.
        """
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ValueError(
                f"Unable to read image file {path}: {exc}") from exc
        return cls.from_bytes(data, logger=logger)

    def to_bytes(self, *, logger: Optional[logging.Logger] = None) -> bytes:
        """Serialise the image back into clone-image bytes.

        Each settings section is re-encoded on top of its original bytes from
        ``remainder``; channels use their own change tracking. Zone names are
        re-encoded the same way. A missing or short ``remainder`` is padded
        with 0xFF. Encoding updates the change-tracking snapshots of edited
        channels and VFO entries.

        Args:
            logger: Logger for encoding warnings; defaults to ``CHANNEL_LOG``.

        Returns:
            bytes: Image bytes in ``DEFAULT_SEGMENTS`` order.

        Raises:
            ValueError: If the image does not hold exactly ``CHANNEL_COUNT``
                channels or a channel cannot be encoded.
        """
        logger = logger or CHANNEL_LOG
        if len(self.channels) != CHANNEL_COUNT:
            raise ValueError(
                f"Image must contain {CHANNEL_COUNT} channels; "
                f"has {len(self.channels)}"
            )

        tail = bytearray(self.remainder)
        if len(tail) < KNOWN_SEGMENT_BYTES:
            tail.extend(b"\xFF" * (KNOWN_SEGMENT_BYTES - len(tail)))

        offset = 0

        vfo_segment = bytearray(tail[offset: offset + VFO_SEGMENT_BYTES])
        vfo_encoded = encode_vfo_section(
            self.vfo, bytes(vfo_segment[:VFO_DATA_BYTES]))
        vfo_segment[:VFO_DATA_BYTES] = vfo_encoded
        tail[offset: offset + VFO_SEGMENT_BYTES] = vfo_segment
        offset += VFO_SEGMENT_BYTES

        function_segment = bytearray(
            tail[offset: offset + FUNCTION_SEGMENT_BYTES])
        function_encoded = encode_function_section(
            self.function, bytes(function_segment[:FUNCTION_DATA_BYTES])
        )
        function_segment[:FUNCTION_DATA_BYTES] = function_encoded
        tail[offset: offset + FUNCTION_SEGMENT_BYTES] = function_segment
        offset += FUNCTION_SEGMENT_BYTES

        dtmf_segment = bytearray(tail[offset: offset + DTMF_SEGMENT_BYTES])
        dtmf_encoded = encode_dtmf_section(
            self.dtmf, bytes(dtmf_segment[:DTMF_DATA_BYTES]))
        dtmf_segment[:DTMF_DATA_BYTES] = dtmf_encoded
        tail[offset: offset + DTMF_SEGMENT_BYTES] = dtmf_segment
        offset += DTMF_SEGMENT_BYTES

        params_offset = offset
        names_offset = params_offset + MODULATION_PARAM_SEGMENT_BYTES

        params_segment = bytearray(
            tail[params_offset: params_offset + MODULATION_PARAM_SEGMENT_BYTES]
        )
        names_segment = bytearray(
            tail[names_offset: names_offset + MODULATION_NAME_SEGMENT_BYTES])
        params_raw = bytes(params_segment[:MODULATION_PARAM_DATA_BYTES])
        names_raw = bytes(names_segment[:MODULATION_NAME_SEGMENT_BYTES])
        mod_params, mod_names = encode_modulation_sections(
            self.modulation, params_raw, names_raw
        )
        params_segment[:MODULATION_PARAM_DATA_BYTES] = mod_params
        names_segment[:MODULATION_NAME_SEGMENT_BYTES] = mod_names
        tail[params_offset: params_offset +
             MODULATION_PARAM_SEGMENT_BYTES] = params_segment
        tail[names_offset: names_offset +
             MODULATION_NAME_SEGMENT_BYTES] = names_segment
        offset = names_offset + MODULATION_NAME_SEGMENT_BYTES

        aprs_segment = bytearray(tail[offset: offset + APRS_SEGMENT_BYTES])
        aprs_encoded = encode_aprs_section(self.aprs, bytes(aprs_segment))
        tail[offset: offset + APRS_SEGMENT_BYTES] = aprs_encoded
        offset += APRS_SEGMENT_BYTES

        zone_segment = bytes(tail[offset: offset + ZONE_NAME_SEGMENT_BYTES])
        tail[offset: offset + ZONE_NAME_SEGMENT_BYTES] = encode_zone_names(
            self.zone_names, zone_segment
        )

        buffer = bytearray(CHANNEL_SECTION_BYTES + len(tail))
        extra = bytes(
            self.channel_extra[: CHANNEL_SECTION_BYTES - CHANNEL_DATA_BYTES])
        extra = extra.ljust(CHANNEL_SECTION_BYTES -
                            CHANNEL_DATA_BYTES, b"\xFF")
        buffer[CHANNEL_DATA_BYTES:CHANNEL_SECTION_BYTES] = extra
        for index, channel in enumerate(self.channels):
            start = index * CHANNEL_SIZE
            buffer[start: start +
                   CHANNEL_SIZE] = channel.to_bytes(logger=logger)

        buffer[CHANNEL_SECTION_BYTES:] = tail
        return bytes(buffer)

    def empty_slot_indexes(self) -> List[int]:
        """Return the 0-based slots that have no receive frequency.

        Returns:
            list[int]: Indexes of empty channels.
        """
        return [
            idx
            for idx, channel in enumerate(self.channels)
            if channel.rx_hz is None
        ]

    def iter_populated_channels(self) -> Iterable[tuple[int, ChannelRecord]]:
        """Iterate over channels that have a receive frequency.

        Yields:
            tuple[int, ChannelRecord]: 0-based slot index and its record.
        """
        for index, channel in enumerate(self.channels):
            if channel.rx_hz is not None:
                yield index, channel

    def save(
        self, path: Path, *, logger: Optional[logging.Logger] = None
    ) -> None:
        """Write the image to a file.

        Args:
            path: Destination file.
            logger: Logger for encoding warnings.

        Raises:
            ValueError: If the image cannot be encoded or written.
        """
        data = self.to_bytes(logger=logger)
        try:
            path.write_bytes(data)
        except OSError as exc:
            raise ValueError(
                f"Unable to write image file {path}: {exc}") from exc


# ===========================================================================
# 5. Transport: serial clone protocol
# ===========================================================================

HANDSHAKE_STRING = b"PROGRAMBT9000U"
"""Magic string that puts the radio into clone mode."""

ACK = b"\x06"
"""Single-byte acknowledgement sent by the radio."""

END_COMMAND = b"E"
"""Command that ends a clone session."""

READ_BLOCK = 0x80
"""Payload size in bytes of every read and write block."""

BLOCK_HEADER = 4
"""Size of the block header: command, address high, address low, length."""

ENCRYPT_STRINGS: Tuple[bytes, ...] = (
    b"BHT ",
    b"CO 7",
    b"A ES",
    b" EIY",
    b"M PQ",
    b"XN Y",
    b"RVB ",
    b" HQP",
    b"W RC",
    b"MS N",
    b" SAT",
    b"K DH",
    b"ZO R",
    b"C SL",
    b"6RB ",
    b" JCG",
    b"PN V",
    b"J PK",
    b"EK L",
    b"I LZ",
)
"""Candidate 4-byte XOR keys; the handshake frame selects one of them."""


@dataclass(slots=True)
class CloneSegment:
    """A contiguous memory region transferred in 0x80-byte blocks."""

    read_command: int
    """Command byte for reading (0x52, or 0x54 for APRS)."""
    write_command: int
    """Command byte for writing (0x57, or 0x58 for APRS)."""
    start: int
    """Start address in the radio."""
    length: int
    """Length in bytes; a multiple of ``READ_BLOCK``."""


DEFAULT_SEGMENTS: Tuple[CloneSegment, ...] = (
    CloneSegment(0x52, 0x57, 0x0000, 0x8000),
    CloneSegment(0x52, 0x57, 0x8000, 0x0100),
    CloneSegment(0x52, 0x57, 0x9000, 0x0100),
    CloneSegment(0x52, 0x57, 0xA000, 0x0200),
    CloneSegment(0x52, 0x57, 0xB000, 0x0200),
    CloneSegment(0x52, 0x57, 0xD000, 0x0300),
    # APRS: read 0x54, write 0x58. 0x55 (old notes) gets no ACK / an error
    # frame; 0x58 per NeonPlug (infamy/NeonPlug PR #197, radio-confirmed).
    CloneSegment(0x54, 0x58, 0x0000, 0x0080),
    CloneSegment(0x52, 0x57, ZONE_NAME_ADDRESS, 0x0100),
)
"""Clone image layout, in image order.

Reading follows this order; the image (``.img``) is the concatenation of
these segments. Writing uses these segments in the order and lengths given
by ``_WRITE_PLAN`` / :func:`_build_write_plan`: the channel segment is cut to
0x7800 or 0x7C00, and zone names and APRS are optional.
"""


class CloneTransportError(RuntimeError):
    """Raised when the serial clone protocol fails.

    Causes include a timeout, a missing ACK, a short write or unexpected
    data.
    """


@dataclass(slots=True)
class CloneSerialConfig:
    """Settings for opening the programming cable's serial port."""

    port: str
    """Device name, e.g. ``"/dev/ttyUSB0"`` or ``"COM3"``."""
    baudrate: int = 115200
    """Serial speed."""
    timeout: float = 1.0
    """Read timeout in seconds (raised to at least 3 s)."""
    write_timeout: float = 1.0
    """Write timeout in seconds (raised to at least 3 s)."""


class CloneSerialTransport:
    """The RT-950 Pro serial clone protocol.

    Session outline:

    1. Send ``PROGRAMBT9000U``; the radio answers ACK (0x06).
    2. ``F``: the radio returns a 16-byte blob (logged only).
    3. ``M``: the radio returns its 12-byte model string.
    4. Send a 25-byte ``SEND`` frame whose random contents select one of
       ``ENCRYPT_STRINGS`` as the 4-byte XOR key; the radio answers ACK.
    5. Transfer 0x80-byte blocks: header ``cmd, addr_hi, addr_lo, 0x80``;
       reads return header plus payload, writes are answered with ACK.
    6. Send ``E`` to end the session.

    Payload bytes are XOR-ed with the key, except 0x00, 0xFF, the key byte
    itself and its complement, and positions where the key byte is a space.
    """

    def __init__(
        self,
        serial_port,
        *,
        logger=None,
        rng: Optional[random.Random] = None,
    ) -> None:
        """Wrap an already open port.

        Read and write timeouts below 3 s are raised to 3 s.

        Args:
            serial_port: Open serial port or CHIRP pipe.
            logger: Logger for protocol tracing; defaults to the module's
                transport logger.
            rng: Random source for the key-selection frame; inject a seeded
                one for reproducible tests.
        """
        self.serial = serial_port
        """The open port or CHIRP pipe; its timeouts are raised to at least
        3 s."""
        self.logger = logger or logging.getLogger(__name__ + ".transport")
        """Logger for protocol tracing (debug level: commands, addresses)."""
        # Enforce sensible minimums to avoid premature timeouts during clone.
        # The port object may be any pipe-like object, so any failure while
        # inspecting it falls back to the minimum.
        try:
            to = getattr(self.serial, "timeout", None)
            if to is None or float(to) < 3.0:
                self.serial.timeout = 3.0
        except Exception:  # pylint: disable=broad-exception-caught
            self.serial.timeout = 3.0
        try:
            wto = getattr(self.serial, "write_timeout", None)
            if wto is None or float(wto) < 3.0:
                self.serial.write_timeout = 3.0
        except Exception:  # pylint: disable=broad-exception-caught
            self.serial.write_timeout = 3.0
        self._rng = rng or random.Random()
        """Random source for the 25-byte ``SEND`` frame that selects the
        key."""
        self._xor_key: Optional[bytearray] = None
        """4-byte XOR key chosen during :meth:`handshake`; ``None`` before."""
        self._model: Optional[str] = None
        """Model string reported by the radio (``M`` command); ``None`` before
        :meth:`handshake`."""
        self.progress_cb: Optional[Callable[[int, int, str], None]] = None
        """Optional ``callback(done, total, phase)`` called after every block;
        ``phase`` is ``"read"`` or ``"write"``."""

    @classmethod
    def open(
        cls,
        config: CloneSerialConfig,
        *,
        logger=None,
        rng: Optional[random.Random] = None,
        serial_class=None,
    ) -> "CloneSerialTransport":
        """Open a real serial port and return a transport on it.

        Args:
            config: Port name and timing.
            logger: Logger for protocol tracing; defaults to the module's
                transport logger.
            rng: Random source for the key-selection frame; inject a seeded
                one for reproducible tests.
            serial_class: Port class to instantiate; defaults to
                ``serial.Serial`` (pyserial).

        Returns:
            CloneSerialTransport: Transport on the opened port.

        Raises:
            CloneTransportError: If no ``serial_class`` is given and
                pyserial is not installed. Errors raised by ``serial_class``
                (e.g. ``serial.SerialException``) propagate unchanged.
        """
        if serial_class is None:
            if serial is None:
                raise CloneTransportError("pyserial is not installed")
            serial_class = serial.Serial
        port = serial_class(
            config.port,
            baudrate=config.baudrate,
            timeout=config.timeout,
            write_timeout=config.write_timeout,
        )
        return cls(port, logger=logger, rng=rng)

    def __enter__(self) -> "CloneSerialTransport":
        """Return the transport itself for use in a ``with`` statement.

        Returns:
            CloneSerialTransport: This transport.
        """
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # type: ignore[override]
        """Close the port when leaving a ``with`` block.

        Exceptions are not suppressed.

        Args:
            exc_type: Exception class raised in the block, or ``None``; unused.
            exc: Exception instance, or ``None``; unused.
            tb: Traceback, or ``None``; unused.
        """
        self.close()

    @property
    def model(self) -> Optional[str]:
        """Model string reported during the handshake.

        ``None`` before the handshake.
        """
        return self._model

    def close(self) -> None:
        """Close the underlying port, ignoring any error."""
        try:
            self.serial.close()
        # Closing must never raise during cleanup.
        # pylint: disable-next=broad-exception-caught
        except Exception:  # pragma: no cover
            pass

    def handshake(self) -> str:
        """Enter clone mode and negotiate the XOR key.

        Returns:
            str: The model string reported by the radio.

        Raises:
            CloneTransportError: If an ACK is missing or wrong, the model
                string is empty, a read times out or a write is short.
        """
        self.logger.debug("Starting clone handshake")
        if hasattr(self.serial, "reset_input_buffer"):
            self.serial.reset_input_buffer()
        if hasattr(self.serial, "reset_output_buffer"):
            self.serial.reset_output_buffer()

        self._write(HANDSHAKE_STRING)
        if self._read_exact(1) != ACK:
            raise CloneTransportError("Handshake ACK not received")

        self._write(b"F")
        blob = self._read_exact(16)
        self.logger.debug("Received handshake blob: %s", blob.hex())

        self._write(b"M")
        model_raw = self._read_exact(12)
        self._model = model_raw.decode("ascii", errors="ignore").strip("\x00 ")
        if not self._model:
            raise CloneTransportError(
                "Radio did not return a model identifier")
        self.logger.debug("Radio model reported as %s", self._model)

        frame, key = self._build_encryption_frame()
        self._write(frame)
        if self._read_exact(1) != ACK:
            raise CloneTransportError("Encryption ACK not received")
        self._xor_key = key
        self.logger.debug("Negotiated XOR key: %s", key.hex())
        return self._model

    def read_clone(
        self, *, segments: Sequence[CloneSegment] | None = None
    ) -> bytes:
        """Read memory from the radio.

        Performs the handshake first if needed and ends the session with
        ``E``.

        Args:
            segments: Regions to read, in order; defaults to
                ``DEFAULT_SEGMENTS``.

        Returns:
            bytes: The decrypted payloads concatenated in segment order.

        Raises:
            CloneTransportError: On a timeout or protocol error.
        """
        if segments is None:
            segments = DEFAULT_SEGMENTS
        if self._xor_key is None:
            self.handshake()

        raw = bytearray()
        total_blocks = sum(seg.length for seg in segments) // READ_BLOCK
        done = 0
        for command, address in self._iter_read_commands(segments):
            header = bytes((command, (address >> 8) & 0xFF,
                           address & 0xFF, READ_BLOCK))
            self.logger.debug(
                "Requesting block: command=0x%02X address=0x%04X",
                command,
                address,
            )
            self._write(header)
            block = self._read_exact(BLOCK_HEADER + READ_BLOCK)
            payload = bytearray(block[BLOCK_HEADER:])
            decrypted = self._apply_xor(payload)
            raw.extend(decrypted)
            done += 1
            if self.progress_cb:
                try:
                    self.progress_cb(done, total_blocks, "read")
                # Progress reporting must never break the clone operation.
                except Exception:  # pylint: disable=broad-exception-caught
                    pass
        self._write(END_COMMAND)
        return bytes(raw)

    def write_clone(
        self, data: bytes, *, segments: Sequence[CloneSegment] | None = None
    ) -> None:
        """Write memory to the radio.

        Each block must be acknowledged. Flash commits are slow, so the ACK
        timeout is 8 s for channel blocks, 10 s for settings blocks (address
        >= 0x8000) and 30 s for the APRS block (command 0x58). Performs the
        handshake first if needed and ends the session with ``E``. Pauses:
        0.05 s after blocks at >= 0x8000, 0.1 s + 0.5 s after the APRS block.

        Args:
            data: Payloads concatenated in segment order; its length must equal
                the total segment length.
            segments: Regions to write, in order; defaults to
                ``DEFAULT_SEGMENTS``.

        Raises:
            CloneTransportError: On a length mismatch, timeout, missing ACK
                or wrong ACK byte.
        """
        if segments is None:
            segments = DEFAULT_SEGMENTS
        if self._xor_key is None:
            self.handshake()

        expected = sum(segment.length for segment in segments)
        if len(data) != expected:
            raise CloneTransportError(
                f"Write buffer length {len(data)} does not match "
                f"expected {expected}"
            )

        offset = 0
        total_blocks = sum(seg.length for seg in segments) // READ_BLOCK
        done = 0
        for command, address in self._iter_write_commands(segments):
            chunk = data[offset: offset + READ_BLOCK]
            if len(chunk) != READ_BLOCK:
                raise CloneTransportError("Write chunk size mismatch")
            payload = self._apply_xor(bytearray(chunk))
            header = bytes((command, (address >> 8) & 0xFF,
                           address & 0xFF, READ_BLOCK))
            self.logger.debug(
                "Writing block: command=0x%02X address=0x%04X",
                command,
                address,
            )
            self._write(header + payload)
            # Flash commits can take seconds: settings blocks up to 10 s,
            # APRS up to 30 s (pacing as in NeonPlug's RT-950 Pro support).
            if command == 0x58:
                ack_timeout, pause = 30.0, 0.1
            elif address >= 0x8000:
                ack_timeout, pause = 10.0, 0.05
            else:
                ack_timeout, pause = 8.0, 0.0
            old_timeout = getattr(self.serial, "timeout", None)
            # Pipe-like objects may not support changing the timeout.
            try:
                self.serial.timeout = ack_timeout
            except Exception:  # pylint: disable=broad-exception-caught
                pass
            try:
                ack = self._read_exact(1)
            except CloneTransportError as exc:
                raise CloneTransportError(
                    f"No ACK for write cmd 0x{command:02X} "
                    f"address 0x{address:04X} ({exc})"
                ) from exc
            if ack != ACK:
                raise CloneTransportError(
                    f"Write ACK mismatch at 0x{address:04X}: "
                    f"expected 0x06, got {ack.hex()}"
                )
            self.logger.debug("Received ACK for 0x%04X", address)
            try:
                self.serial.timeout = old_timeout
            except Exception:  # pylint: disable=broad-exception-caught
                pass
            if pause:
                time.sleep(pause)
            if command == 0x58:
                time.sleep(0.5)  # let the APRS commit settle before 'E'
            offset += READ_BLOCK
            done += 1
            if self.progress_cb:
                try:
                    self.progress_cb(done, total_blocks, "write")
                # Progress reporting must never break the clone operation.
                except Exception:  # pylint: disable=broad-exception-caught
                    pass

        self._write(END_COMMAND)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _write(self, data: bytes) -> None:
        """Send bytes to the radio.

        Args:
            data: Raw bytes to write; empty data sends nothing.

        Raises:
            CloneTransportError: If the port reports a short write.
        """
        if not data:
            return
        written = self.serial.write(data)
        if written is None:
            return
        if written != len(data):
            raise CloneTransportError("Serial write truncated")

    def _read_exact(self, size: int) -> bytes:
        """Read exactly ``size`` bytes.

        Args:
            size: Number of bytes to read.

        Returns:
            bytes: Exactly ``size`` bytes as received (not XOR-decoded).

        Raises:
            CloneTransportError: If the port times out first.
        """
        buf = bytearray()
        while len(buf) < size:
            chunk = self.serial.read(size - len(buf))
            if not chunk:
                raise CloneTransportError("Serial read timed out")
            buf.extend(chunk)
        return bytes(buf)

    def _build_encryption_frame(self) -> Tuple[bytes, bytearray]:
        """Build the 25-byte ``SEND`` frame and the key it selects.

        Bytes 0-3 are ``SEND``. Byte 4 is a random code 0x10-0x14 or
        0x20-0x24. Bytes 5-23 are random indexes 0-19. Byte 24 is 0. Code
        0x1n selects ``frame[5 + 2n]``, code 0x2n selects ``frame[6 + 2n]``;
        that byte is the index into ``ENCRYPT_STRINGS`` of the key.

        Returns:
            tuple[bytes, bytearray]: The frame to send and the 4-byte XOR key.
        """
        frame = bytearray(25)
        frame[0:4] = b"SEND"
        frame[4] = (self._rng.randint(1, 2) << 4) | self._rng.randint(0, 4)
        for index in range(19):
            frame[5 + index] = self._rng.randint(0, 19)
        code = frame[4]
        if code & 0x20:
            idx = (code - 0x20) * 2 + 1
        else:
            idx = (code - 0x10) * 2
        idx += 1
        symbol_index = frame[4 + idx]
        key = bytearray(ENCRYPT_STRINGS[symbol_index])
        return bytes(frame), key

    def _apply_xor(self, payload: bytearray) -> bytearray:
        """XOR a payload in place with the session key and return it.

        The operation is its own inverse, so it both encrypts and decrypts.

        Bytes 0x00 and 0xFF, bytes equal to the key byte or its complement, and
        positions where the key byte is a space (0x20) are left unchanged.

        Args:
            payload: Block payload; modified in place.

        Returns:
            bytearray: The same ``payload`` object after XOR.
        """
        assert self._xor_key is not None, "XOR key not initialised"
        key = self._xor_key
        key_idx = 0
        for i, value in enumerate(payload):
            k = key[key_idx]
            key_idx = (key_idx + 1) % len(key)
            if (
                k != 0x20
                and value not in (0x00, 0xFF)
                and value not in (k, k ^ 0xFF)
            ):
                payload[i] = value ^ k
        return payload

    @staticmethod
    def _iter_read_commands(
        segments: Sequence[CloneSegment],
    ) -> Iterable[Tuple[int, int]]:
        """Yield ``(read_command, address)`` for every block of ``segments``.

        Args:
            segments: Regions to read, in order.

        Yields:
            tuple[int, int]: The segment's read command and the start address
            of each ``READ_BLOCK``-byte block.
        """
        for segment in segments:
            for offset in range(0, segment.length, READ_BLOCK):
                yield segment.read_command, segment.start + offset

    @staticmethod
    def _iter_write_commands(
        segments: Sequence[CloneSegment],
    ) -> Iterable[Tuple[int, int]]:
        """Yield ``(write_command, address)`` for every block of ``segments``.

        Args:
            segments: Regions to write, in order.

        Yields:
            tuple[int, int]: The segment's write command and the start address
            of each ``READ_BLOCK``-byte block.
        """
        for segment in segments:
            for offset in range(0, segment.length, READ_BLOCK):
                yield segment.write_command, segment.start + offset


# ===========================================================================
# 6. CHIRP integration
# ===========================================================================

LOG = logging.getLogger(__name__)
"""Driver logger; rebinds the section-1 ``LOG`` (see there)."""

# ---------------------------------------------------------------------------
# CHIRP compatibility layer
#
# Inside CHIRP the real modules are imported. Without CHIRP (documentation
# builds) minimal stand-ins with the same names are defined so the module
# still imports; the radio cannot be used then (HAVE_CHIRP is False;
# get_features, get_settings, get_memory and set_memory raise RadioError). The
# stand-ins mimic CHIRP's module and class names, hence the naming-style
# exceptions below.
# ---------------------------------------------------------------------------

try:  # pragma: no cover - executed when real CHIRP is available
    from chirp import chirp_common, directory, errors, memmap  # type: ignore
    from chirp import bitwise  # type: ignore
    from chirp.settings import (
        RadioSetting,
        RadioSettingGroup,
        RadioSettingValueBoolean,
        RadioSettingValueInteger,
        RadioSettingValueList,
        RadioSettingValueString,
        RadioSettings,
    )

    _CHIRP_IMPORT_ERROR: Optional[ImportError] = None
    """Why CHIRP could not be imported; ``None`` when it was."""

except (
    ImportError
) as _chirp_import_error:  # pragma: no cover - documentation builds
    _CHIRP_IMPORT_ERROR = _chirp_import_error
    # The stand-ins keep CHIRP's signatures, so some arguments are unused.
    # pylint: disable=unused-argument

    class _Memory:
        """Stand-in for ``chirp_common.Memory``.

        It has plain attributes, not all of those the driver sets.
        """

        def __init__(self) -> None:
            """Create a memory with zero or blank fields.

            These are not CHIRP's defaults; ``empty`` is ``False``.
            """
            self.number = 0
            """Memory number."""
            self.freq = 0
            """Receive frequency in Hz."""
            self.offset = 0
            """Offset in Hz, or the TX frequency for ``split``."""
            self.duplex = ""
            """``""``, ``"+"``, ``"-"`` or ``"split"``."""
            self.tmode = ""
            """CHIRP tone mode, e.g. ``"Tone"``."""
            self.rtone = 0.0
            """Tone-mode CTCSS tone in Hz."""
            self.ctone = 0.0
            """TSQL CTCSS tone in Hz."""
            self.dtcs = 0
            """DCS code."""
            self.dtcs_pol = "N"
            """DCS polarity; CHIRP's attribute is ``dtcs_polarity``
            (e.g. ``"NN"``)."""
            self.mode = "FM"
            """Modulation."""
            self.power = ""
            """Power level."""
            self.skip = ""
            """``""`` scanned or ``"S"`` skipped."""
            self.name = ""
            """Channel name."""
            self.empty = False
            """``True`` for an unused memory."""
            self.extra = {}
            """Extra per-memory settings."""

    class _RadioFeatures:
        """Stand-in for ``chirp_common.RadioFeatures``: plain attributes."""

        def __init__(self) -> None:
            """Set the attributes the driver reads or overwrites."""
            self.has_bank = False
            """Banks supported."""
            self.has_bank_names = False
            """Bank names supported."""
            self.has_name = True
            """Channel names supported."""
            self.has_ctone = True
            """Separate TSQL tone supported."""
            self.has_dtcs = True
            """DCS supported."""
            self.has_dtcs_polarity = True
            """DCS polarity supported."""
            self.has_mode = True
            """Modulation selectable."""
            self.has_offset = True
            """Offset supported."""
            self.has_tuning_step = False
            """Per-channel tuning step supported."""
            self.can_delete = True
            """Memories can be erased."""
            self.can_odd_split = True
            """``split`` (any TX frequency) supported."""
            self.memory_bounds = (0, 0)
            """First and last memory number."""
            self.valid_bands = []
            """``(low, high)`` bands in Hz."""
            self.valid_duplexes = ["", "+", "-", "split"]
            """Allowed duplex values."""
            self.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
            """Allowed tone modes."""
            self.valid_modes = ["FM", "NFM", "AM"]
            """Allowed modulations."""
            self.valid_power_levels = ["Low", "Medium", "High"]
            """Allowed power levels."""
            self.valid_skips = ["", "S"]
            """Allowed skip values."""
            self.valid_name_length = 12
            """Maximum name length in characters."""

    class _CloneModeRadio:
        """Stand-in for ``chirp_common.CloneModeRadio``."""

        VENDOR = ""
        """Vendor name; set by the driver class."""
        MODEL = ""
        """Model name; set by the driver class."""
        BAUD_RATE = 115200
        """Serial speed in baud."""

        def __init__(self, *args, **kwargs) -> None:
            """Store ``pipe`` if given as keyword.

            Unlike CHIRP's base class, a positional port is ignored and
            nothing is loaded.

            Args:
                *args: Positional arguments; ignored.
                **kwargs: Keyword arguments; only ``pipe`` is used and stored
                    as ``self.pipe``.
            """
            self.pipe = kwargs.get("pipe")
            """Serial port object, or ``None``."""

    class _Directory:
        """Stand-in for ``chirp.directory``."""

        @staticmethod
        def register(radio_class):
            """Return ``radio_class`` unchanged; nothing is registered.

            Args:
                radio_class: The driver class being decorated.

            Returns:
                type: ``radio_class`` itself.
            """
            return radio_class

    class _Errors:
        """Stand-in for ``chirp.errors``."""

        class RadioError(Exception):
            """Stand-in for ``chirp.errors.RadioError``."""

    class _MemoryMapBytes(bytearray):
        """Stand-in for ``chirp.memmap.MemoryMapBytes``.

        A mutable byte buffer.
        """

        def get_packed(self):
            """Return the buffer as bytes.

            Returns:
                bytes: A copy of the buffer.
            """
            return bytes(self)

    class memmap:  # type: ignore  # pylint: disable=invalid-name
        """Stand-in for the ``chirp.memmap`` module."""

        MemoryMapBytes = _MemoryMapBytes
        """The stand-in memory map class."""

    class _PowerLevel(str):
        """Stand-in for ``chirp_common.PowerLevel``: a label with ``watts``."""

        def __new__(cls, label, watts=0.0):
            """Create the level as a string with a ``watts`` attribute.

            Args:
                label: Display label, e.g. ``"High"``.
                watts: Nominal power in watts.

            Returns:
                _PowerLevel: The new level.
            """
            obj = str.__new__(cls, label)
            obj.watts = watts
            return obj

    class _RadioSettingValue:
        """Stand-in base for ``chirp.settings.RadioSettingValue*``."""

        def __init__(self, value=None):
            """Store the initial value; the value starts editable.

            Args:
                value: Initial current value.
            """
            self._value = value
            """Current value."""
            self._mutable = True
            """``False`` after ``set_mutable(False)``."""

        def initialize(self):
            """Do nothing.

            In CHIRP it sets the value stashed by ``queue_current``; the
            stand-in stores that value at once.
            """

        def set_mutable(self, mutable):
            """Mark the value as editable or read-only, as CHIRP does.

            Args:
                mutable: ``False`` for a read-only value.
            """
            self._mutable = mutable

        def get_mutable(self):
            """Return whether the value is editable.

            Returns:
                bool: ``False`` after ``set_mutable(False)``.
            """
            return self._mutable

        def set_value(self, value):
            """Store ``value`` without checks.

            Args:
                value: New value.
            """
            self._value = value

        def get_value(self):
            """Return the current value.

            Returns:
                object: The stored value.
            """
            return self._value

        def queue_current(self, value):
            """Store ``value`` at once (CHIRP stashes it until ``initialize``).

            Args:
                value: New value.
            """
            self._value = value

        def __int__(self):
            """Return the value as an integer.

            Returns:
                int: ``int(value)``.
            """
            return int(self._value)

        def __bool__(self):
            """Return the value as a boolean.

            Returns:
                bool: ``bool(value)``.
            """
            return bool(self._value)

        def __str__(self):
            """Return the value as text.

            Returns:
                str: ``str(value)``.
            """
            return str(self._value)

    class RadioSettingValueBoolean(_RadioSettingValue):  # type: ignore
        """Stand-in for ``chirp.settings.RadioSettingValueBoolean``."""

        def __init__(self, current, mem_vals=(0, 1)):
            """Store ``bool(current)``.

            Args:
                current: Initial value; stored as ``bool(current)``.
                mem_vals: Ignored by the stand-in.
            """
            super().__init__(bool(current))

        def set_value(self, value):
            """Store ``bool(value)``.

            Args:
                value: New value.
            """
            super().set_value(bool(value))

    class RadioSettingValueInteger(_RadioSettingValue):  # type: ignore
        """Stand-in for ``chirp.settings.RadioSettingValueInteger``."""

        def __init__(self, minval, maxval, current, step=1):
            """Store the range and ``int(current)``.

            Args:
                minval: Lowest value accepted by ``set_value``.
                maxval: Highest value accepted by ``set_value``.
                current: Initial value; stored as ``int(current)``.
                step: Ignored by the stand-in.
            """
            self._min = minval
            """Lowest accepted value."""
            self._max = maxval
            """Highest accepted value."""
            super().__init__(int(current))

        def set_value(self, value):
            """Store ``int(value)`` if it lies within the range.

            Args:
                value: New value.

            Raises:
                ValueError: If ``int(value)`` fails or lies outside
                    ``minval``-``maxval``.
            """
            value = int(value)
            if value < self._min or value > self._max:
                raise ValueError
            super().set_value(value)

    class RadioSettingValueList(_RadioSettingValue):  # type: ignore
        """Stand-in for ``chirp.settings.RadioSettingValueList``."""

        def __init__(self, choices, current_index=0):
            """Store the choices and select ``choices[current_index]``.

            Args:
                choices: Allowed values, in display order.
                current_index: Index into ``choices`` of the initial value.
            """
            self.choices = list(choices)
            """Allowed values, in display order."""
            index = int(current_index) if self.choices else 0
            super().__init__(self.choices[index] if self.choices else None)

        def set_value(self, value):
            """Select a choice by index or by value.

            Args:
                value: Index into ``choices`` (``int``) or one of the choices.

            Raises:
                ValueError: If the index is out of range or the value is not
                    one of the choices.
            """
            if isinstance(value, int):
                if value < 0 or value >= len(self.choices):
                    raise ValueError
                self._value = self.choices[value]
            else:
                if value not in self.choices:
                    raise ValueError
                self._value = value

        def __int__(self):
            """Return the index of the current value in ``choices``.

            Returns:
                int: The index.

            Raises:
                ValueError: If the current value is not one of the choices.
            """
            if self._value in self.choices:
                return self.choices.index(self._value)
            raise ValueError

    class RadioSettingValueString(_RadioSettingValue):  # type: ignore
        """Stand-in for ``chirp.settings.RadioSettingValueString``."""

        def __init__(self, minlength, maxlength, current, autopad=True,
                     charset=None, mem_pad_char=' '):
            """Store the limits and the initial text.

            Args:
                minlength: Ignored by the stand-in.
                maxlength: Maximum length accepted by ``set_value``.
                current: Initial text; ``None`` or empty becomes ``""``.
                autopad: Stored as ``self.autopad``; not otherwise used.
                charset: Ignored by the stand-in.
                mem_pad_char: Stored as ``self.mem_pad_char``; not otherwise
                    used.
            """
            self.maxlength = maxlength
            """Maximum length accepted by ``set_value``."""
            self.autopad = autopad
            """Stored only."""
            self.mem_pad_char = mem_pad_char
            """Stored only."""
            super().__init__(current or "")

        def set_value(self, value):
            """Store ``str(value)`` if it is not too long.

            Args:
                value: New text.

            Raises:
                ValueError: If the text is longer than ``maxlength``.
            """
            value = str(value)
            if len(value) > self.maxlength:
                raise ValueError
            super().set_value(value)

    class RadioSettingGroup:  # type: ignore
        """Stand-in for ``chirp.settings.RadioSettingGroup``."""

        def __init__(self, name, label, *elements):
            """Store name and label and append ``elements`` in order.

            Args:
                name: Internal group name.
                label: Display label.
                *elements: Initial child settings or groups, appended in order.
            """
            self.name = name
            """Internal group name."""
            self.label = label
            """Display label."""
            self._children = []
            """Child settings and groups, in order."""
            for element in elements:
                self.append(element)

        def append(self, element):
            """Add a child setting or group at the end.

            Args:
                element: A ``RadioSetting`` or ``RadioSettingGroup``.
            """
            self._children.append(element)

        def __iter__(self):
            """Iterate over the direct children.

            Returns:
                Iterator: Over the children, in order.
            """
            return iter(self._children)

        def get(self, name, default=None):
            """Return the value of the direct child setting called ``name``.

            Args:
                name: Setting name.
                default: Returned when no direct child has that name.

            Returns:
                object: The setting's ``get_value()`` (or its value object
                if it has none), or ``default``.
            """
            for child in self._children:
                if isinstance(child, RadioSetting) and child.name == name:
                    value_obj = getattr(child, 'value', None)
                    if hasattr(value_obj, 'get_value'):
                        return value_obj.get_value()
                    return value_obj
            return default

        def __getitem__(self, name):
            """Return the value of the direct child setting called ``name``.

            Args:
                name: Setting name.

            Returns:
                object: As :meth:`get`.

            Raises:
                KeyError: If no direct child has that name or its value is
                    ``None``.
            """
            result = self.get(name, None)
            if result is None:
                raise KeyError(name)
            return result

        def walk(self) -> Iterable["RadioSetting"]:
            """Yield every setting in the tree, depth first.

            Yields:
                RadioSetting: Each setting below this group, in order.
            """
            for child in self._children:
                if isinstance(child, RadioSetting):
                    yield child
                elif isinstance(child, RadioSettingGroup):
                    yield from child.walk()

    class RadioSetting(RadioSettingGroup):  # type: ignore
        """Stand-in for ``chirp.settings.RadioSetting``."""

        def __init__(self, name, label, value):
            """Store the setting with ``value`` as its only child.

            Args:
                name: Internal setting name.
                label: Display label.
                value: The ``RadioSettingValue*`` object holding the value.
            """
            super().__init__(name, label, value)
            self._value = value
            """The ``RadioSettingValue*`` object."""
            self._apply = None
            """Apply callback without arguments, or ``None``."""

        @property
        def value(self):
            """The ``RadioSettingValue*`` object holding the value."""
            return self._value

        def set_apply_callback(self, callback, *args):
            """Register ``callback(setting, *args)`` to run on apply.

            Args:
                callback: Function called with this setting and ``args``.
                *args: Extra arguments passed to ``callback``.
            """
            self._apply = lambda: callback(self, *args)

        def has_apply_callback(self):
            """Return whether an apply callback is registered.

            Returns:
                bool: ``True`` after :meth:`set_apply_callback`.
            """
            return self._apply is not None

        def run_apply_callback(self):
            """Run the apply callback, if any."""
            if self._apply:
                self._apply()

        def get_name(self):
            """Return the internal setting name.

            Returns:
                str: ``self.name``.
            """
            return self.name

    class RadioSettings(RadioSettingGroup):  # type: ignore
        """Stand-in for ``chirp.settings.RadioSettings``."""

        def __init__(self, *groups):
            """Create the root group ``root`` holding ``groups``.

            Args:
                *groups: Top-level setting groups, appended in order.
            """
            super().__init__('root', 'root', *groups)

    class chirp_common:  # type: ignore  # pylint: disable=invalid-name
        """Stand-in for the ``chirp.chirp_common`` module.

        Only enough to import the module and build the documentation. It
        lacks, among others, ``Status``, ``DTCS_CODES``, ``CHARSET_ASCII``,
        ``CROSS_MODES``, ``is_split`` and ``split_tone_decode``/``encode``.
        ``get_features``, ``get_settings``, ``get_memory`` and ``set_memory``
        check :data:`HAVE_CHIRP` and raise a ``RadioError``; other methods may
        fail with ``AttributeError``.
        """

        Memory = _Memory
        """The stand-in memory class."""
        RadioFeatures = _RadioFeatures
        """The stand-in features class."""
        CloneModeRadio = _CloneModeRadio
        """The stand-in radio base class."""
        PowerLevel = _PowerLevel
        """The stand-in power level class."""

        @staticmethod
        def format_freq(hz):
            """Format a frequency in Hz as MHz with six decimals.

            Args:
                hz: Frequency in Hz; ``None`` or ``""`` counts as 0.

            Returns:
                str: E.g. ``"145.500000"`` for 145500000.
            """
            hz = 0 if hz in (None, "") else int(hz)
            return f"{hz / 1_000_000:.6f}"

        @staticmethod
        def parse_freq(text):
            """Parse a frequency text into Hz.

            Without a unit or with ``MHz`` the number is MHz, e.g.
            ``"145.5"``, unless it is at least 1000000, then it is Hz.
            ``kHz`` and ``Hz`` suffixes are accepted too; units are
            case-insensitive.

            Args:
                text: The frequency text; empty gives 0.

            Returns:
                int: The frequency in Hz, rounded.

            Raises:
                ValueError: If the text is not a number or is negative.
                OverflowError: If the number is infinite (e.g. ``"inf"``).
            """
            value = str(text).strip().lower()
            if not value:
                return 0
            multiplier = 1_000_000
            if value.endswith('mhz'):
                value = value[:-3].strip()
                multiplier = 1_000_000
            elif value.endswith('khz'):
                value = value[:-3].strip()
                multiplier = 1_000
            elif value.endswith('hz'):
                value = value[:-2].strip()
                multiplier = 1
            try:
                numeric = float(value)
            except ValueError as exc:
                raise ValueError(f"Invalid frequency '{text}'") from exc
            if numeric < 0:
                raise ValueError('Frequency must be non-negative')
            if multiplier == 1 and numeric >= 1_000_000:
                return int(round(numeric))
            if multiplier == 1_000_000 and numeric >= 1_000_000:
                return int(round(numeric))
            return int(round(numeric * multiplier))

    directory = _Directory()  # type: ignore
    errors = _Errors()  # type: ignore
    # pylint: enable=unused-argument

HAVE_CHIRP: bool = _CHIRP_IMPORT_ERROR is None
"""``True`` when the real CHIRP modules were imported.

``False`` means the stand-ins above are in use: the module imports (for
documentation builds) but :meth:`RT950ProRadio.get_features`,
:meth:`RT950ProRadio.get_settings`, :meth:`RT950ProRadio.get_memory` and
:meth:`RT950ProRadio.set_memory` (and the same methods of a zone) raise
``RadioError``."""


def _require_chirp(what: str) -> None:
    """Raise a clear error when CHIRP is not available.

    Args:
        what: Name of the method that needs CHIRP, used in the message.

    Raises:
        RadioError: If :data:`HAVE_CHIRP` is ``False``; the message names
            ``what`` and the original import error.
    """
    if not HAVE_CHIRP:
        raise errors.RadioError(
            f"{what} needs CHIRP, which could not be imported "
            f"({_CHIRP_IMPORT_ERROR}); without CHIRP the driver only loads "
            "for documentation builds"
        )

# ---------------------------------------------------------------------------
# Constants and lookup tables for the CHIRP layer
# ---------------------------------------------------------------------------


_SEGMENT_LENGTH = sum(segment.length for segment in DEFAULT_SEGMENTS)
"""Size in bytes of a complete clone image (all ``DEFAULT_SEGMENTS``)."""

_CHIRP_POWER_LEVELS = [
    chirp_common.PowerLevel('Low', watts=1.0),
    chirp_common.PowerLevel('Medium', watts=5.0),
    chirp_common.PowerLevel('High', watts=10.0),
]
"""Power levels offered in CHIRP, lowest first.

The wattages are nominal values for display; the radio stores only
the level.
"""

_POWER_ENUM_TO_CHIRP = {
    PowerLevel.LOW: _CHIRP_POWER_LEVELS[0],
    PowerLevel.MEDIUM: _CHIRP_POWER_LEVELS[1],
    PowerLevel.HIGH: _CHIRP_POWER_LEVELS[2],
}
"""Maps :class:`PowerLevel` to the CHIRP power level."""

_POWER_LABEL_TO_ENUM = {
    str(level).upper(): enum for enum, level in _POWER_ENUM_TO_CHIRP.items()}
"""Maps an upper-case CHIRP power label (``"HIGH"``) to :class:`PowerLevel`."""

_CHANNEL_DIVIDE_CHOICES = [
    ('Zone CH Mode', CHANNEL_DIVIDE_ZONE),
    ('All CH Mode', CHANNEL_DIVIDE_ALL),
]
"""Labels (as in the CPS list *Channel Divide*, in its order) and stored
values of the function setting ``divide_channel``."""

_POWER_ON_DELAY_CHOICES = [
    (f"{(index + 1) * 0.2:.1f} s", index) for index in range(15)]
"""Labels and stored values of the function setting ``power_on_delay``
(byte 0x9024): index 0-14 for 0.2-3.0 s in steps of 0.2 s, from the vendor
CPS v1.3.3 as analysed by KM6ZJE; not yet measured on a radio."""

_FUNCTION_UI = {
    'sql': {'label': 'Squelch Level', 'type': 'int', 'min': 0, 'max': 9},
    'save_mode': {'label': 'Battery Save', 'type': 'int', 'min': 0, 'max': 3},
    'vox': {'label': 'VOX Gain', 'type': 'int', 'min': 0, 'max': 9},
    'vox_delay': {'label': 'VOX Delay', 'type': 'int', 'min': 0, 'max': 9},
    'auto_backlight': {
        'label': 'Auto Backlight',
        'type': 'int',
        'min': 0,
        'max': 9,
    },
    'tot': {'label': 'Time-out Timer', 'type': 'int', 'min': 0, 'max': 9},
    'beep_prompt': {'label': 'Key Beep', 'type': 'bool'},
    'voice_prompt': {
        'label': 'Voice Prompt',
        'type': 'enum',
        'choices': [('Off', 0), ('English', 1), ('Chinese', 2)],
    },
    'language': {
        'label': 'Menu Language',
        'type': 'enum',
        'choices': [('English', 0), ('Chinese', 1), ('Other', 2)],
    },
    'dtmf_mode': {
        'label': 'DTMF Mode',
        'type': 'enum',
        'choices': [('Off', 0), ('DT-ST', 1), ('ANI-ID', 2), ('DTMF', 3)],
    },
    'scan_mode': {
        'label': 'Scan Mode',
        'type': 'enum',
        'choices': [('Time', 0), ('Carrier', 1), ('Search', 2)],
    },
    'ptt_id': {
        'label': 'PTT ID',
        'type': 'enum',
        'choices': [('Off', 0), ('BOT', 1), ('EOT', 2), ('Both', 3)],
    },
    'display_mode_a': {
        'label': 'Display Mode A',
        'type': 'enum',
        'choices': [('Channel', 0), ('Frequency', 1), ('Name', 2)],
    },
    'display_mode_b': {
        'label': 'Display Mode B',
        'type': 'enum',
        'choices': [('Channel', 0), ('Frequency', 1), ('Name', 2)],
    },
    'display_mode_c': {
        'label': 'Display Mode C',
        'type': 'enum',
        'choices': [('Channel', 0), ('Frequency', 1), ('Name', 2)],
    },
    'auto_key_lock': {'label': 'Auto Key Lock', 'type': 'bool'},
    'alarm_mode': {
        'label': 'Alarm Mode',
        'type': 'enum',
        'choices': [('Local', 0), ('Remote', 1), ('Tone', 2)],
    },
    'alarm_sound': {
        'label': 'Alarm Sound',
        'type': 'enum',
        'choices': [('Off', 0), ('Type 1', 1), ('Type 2', 2)],
    },
    'tail_noise_clear': {'label': 'Tail Noise Clear', 'type': 'bool'},
    'pass_repeater_noise_clear': {
        'label': 'Repeater Noise Clear',
        'type': 'bool',
    },
    'sound_tx_end': {'label': 'Roger Beep', 'type': 'bool'},
    'fm_radio': {'label': 'FM Radio', 'type': 'bool'},
    'lock_keyboard': {'label': 'Keypad Lock', 'type': 'bool'},
    'power_on_message': {
        'label': 'Power-on Message',
        'type': 'enum',
        'choices': [('Full', 0), ('Message', 1), ('Voltage', 2)],
    },
    'bt_write_switch': {'label': 'Bluetooth Enable', 'type': 'bool'},
    'vox_switch': {'label': 'VOX Enable', 'type': 'bool'},
    'power_on_delay': {
        'label': 'Power On Delay',
        'type': 'enum',
        'choices': _POWER_ON_DELAY_CHOICES,
    },
    'radio_rx_interruption': {
        'label': 'Radio RX Interruption',
        'type': 'bool',
    },
    'breathing_light': {'label': 'Breathing Light', 'type': 'bool'},
    'noaa_alarm': {'label': 'NOAA Alarm', 'type': 'bool'},
    'radio_backlight': {'label': 'Radio Backlight', 'type': 'bool'},
    'vfo_scan_low': {
        'label': 'VFO Scan Low (MHz)',
        'type': 'int',
        'min': 18,
        'max': 999,
    },
    'vfo_scan_high': {
        'label': 'VFO Scan High (MHz)',
        'type': 'int',
        'min': 18,
        'max': 999,
    },
    'divide_channel': {
        'label': 'Channel Divide',
        'type': 'enum',
        'choices': _CHANNEL_DIVIDE_CHOICES,
        'volatile': True,
    },
}
"""Function settings shown in CHIRP: key to label, type and range or
choices. Keys not listed here are kept but not shown.

An entry with ``'volatile': True`` is marked volatile in CHIRP (see
:func:`_create_function_setting`): changing it makes CHIRP rebuild the
editor, so the memory tabs follow the new value at once.
"""

_APRS_UI = {
    'aprs_switch': {'label': 'APRS Enable', 'type': 'bool'},
    'gps_switch': {'label': 'GPS Enable', 'type': 'bool'},
    'call_sign': {'label': 'Callsign', 'type': 'string', 'length': 6},
    'ssid': {
        'label': 'SSID',
        'type': 'enum',
        'choices': [(str(i), i) for i in range(16)],
    },
    'aprs_priority': {
        'label': 'Priority',
        'type': 'enum',
        'choices': [('Low', 0), ('Normal', 1), ('High', 2)],
    },
    'data_tx_delay': {
        'label': 'Data TX Delay',
        'type': 'int',
        'min': 0,
        'max': 9,
    },
    'aprs_decode_prompt_tone': {'label': 'RX Prompt Tone', 'type': 'bool'},
    'aprs_rx_auto_popup': {'label': 'RX Auto Popup', 'type': 'bool'},
    'aprs_forward_channel': {
        'label': 'Forward Channel',
        'type': 'enum',
        'choices': [(str(i), i) for i in range(16)],
    },
    'aprs_wait_forward': {
        'label': 'Forward Wait',
        'type': 'int',
        'min': 0,
        'max': 9,
    },
    'custom_messages': {
        'label': 'Custom Message',
        'type': 'string',
        'length': 40,
    },
}
"""APRS settings shown in CHIRP: key to label, type and range or choices.
Keys not listed here are kept but not shown.
"""

_DTMF_GROUP_LIMIT = 5
"""Number of DTMF code groups shown in CHIRP (the radio has 22)."""

_DTMF_ID_MAXLEN = 5
"""Maximum length of the own DTMF ID."""

_DTMF_CODE_MAXLEN = 6
"""Maximum length of a DTMF code group."""

_DTMF_MODE_CHOICES = [('Off', 0), ('BOT', 1), ('EOT', 2), ('Both', 3)]
"""PTT ID mode labels and stored values."""

_VFO_LABELS = ['A', 'B', 'C']
"""Letters of the three VFOs; the groups are named ``VFO-A`` to ``VFO-C``
as in the CPS."""
_VFO_OFFSET_CHOICES = [('None', 0), ('Plus', 1), ('Minus', 2)]
"""Offset Dir labels of the CPS and the stored values (byte 14, bits 5-4).
Stored value 3 is not offered and is shown as unknown."""
_VFO_BANDWIDTH_CHOICES = [('Wide', Bandwidth.WIDE),
                          ('Narrow', Bandwidth.NARROW)]
"""Bandwidth labels of the CPS and :class:`Bandwidth` values."""
_VFO_MODULATION_CHOICES = [('FM', Modulation.FM), ('AM', Modulation.AM)]
"""RxModulation labels of the CPS and :class:`Modulation` values."""
_VFO_POWER_CHOICES = [
    ('High', PowerLevel.HIGH),
    ('Middle', PowerLevel.MEDIUM),
    ('Low', PowerLevel.LOW),
]
"""Tx Power labels of the CPS and :class:`PowerLevel` values (stored 0, 1,
2)."""
_VFO_ENCRYPTION_CHOICES = [
    ('OFF', 0),
    ('Encryption 1', 1),
    ('Encryption 2', 2),
    ('Encryption 3', 3),
]
"""Encryption labels of the CPS and the stored values (byte 17, bits 5-4)."""
_VFO_BAND_CHOICES = [('VHF', 0), ('UHF', 1)]
"""Freq Band labels of the CPS and the stored values (byte 18, low nibble).

Confirmed on a radio: 439.4 MHz stores 1 (UHF), 145.025 MHz and 27.025 MHz
store 0 (VHF). The CPS shows the field read-only and derives it from Rx
Freq; so does the driver (see ``_VFO_UHF_FROM_HZ``).
"""
_VFO_UHF_FROM_HZ = 300_000_000
"""Lowest Rx Freq the CPS shows as UHF: 299.99999 MHz is VHF, 300.00000 MHz
UHF (measured in the CPS VFO Mode screen)."""
_VFO_STEP_CHOICES = [
    ('2.5KHz', 0),
    ('5.0KHz', 1),
    ('6.25KHz', 2),
    ('8.33KHz', 3),
    ('10.0KHz', 4),
    ('12.5KHz', 5),
    ('20.0KHz', 6),
    ('25.0KHz', 7),
    ('50.0KHz', 8),
    ('100.0KHz', 9),
    ('10Hz', 10),
    ('50Hz', 11),
    ('100Hz', 12),
    ('500Hz', 13),
]
"""Step Freq labels and the stored index (byte 19, low nibble).

Index 0-9 are the CPS choices, with the CPS labels and in the CPS order.
Confirmed on a radio: 100.0KHz stores 9, 25.0KHz 7, 12.5KHz 5.

Index 10-13 are the steps 10, 50, 100 and 500 Hz, which the radio's
*Step* menu offers but the CPS (v1.3.3) does not. Measured on a radio
(firmware 0.29, 2026-12-04): raw dumps after setting VFO-A to each step on
the radio differ from a 2.5KHz dump only in byte 19 (radio address 0x8013),
which holds 10, 11, 12 and 13. With the 10 Hz step the VFO frequency is
stored to 10 Hz (145.50000 MHz plus one step reads 145.50001).
"""
_VFO_SCRAMBLE_CHOICES = [('OFF', 0)] + \
                          [(f'Scramble {n}', n) for n in range(1, 9)]
"""Scramble labels of the CPS and the stored values 0-8 (byte 16, high
nibble)."""
_VFO_SIGNALLING_CHOICES = [(str(n + 1), n) for n in range(15)]
"""Signalling labels of the CPS (1-15) and the stored values 0-14.

The CPS stores the shown number minus one (byte 14, low nibble); confirmed
on a radio: 15 stores 14, 1 stores 0. A stored 15 is not offered and shows
as ``Unknown (15)``, the stored value.
"""
_VFO_BUSY_LOCKOUT_CHOICES = [('OFF', False), ('ON', True)]
"""Busy Lockout labels of the CPS and the flag value (byte 13, bit 0)."""
_CTCSS_TONES = (
    67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5,
    94.8, 97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3,
    131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 159.8, 162.2, 165.5, 167.9,
    171.3, 173.8, 177.3, 179.9, 183.5, 186.2, 189.9, 192.8, 196.6, 199.5,
    203.5, 206.5, 210.7, 218.1, 225.7, 229.1, 233.6, 241.8, 250.3, 254.1,
)
"""The 50 standard CTCSS tones in Hz, offered for the VFO QT/DQT fields.

The CPS list starts with 67.0 and ends its CTCSS part with 254.1, like
this one; the tones in between were not compared one by one.
"""
_VFO_TONE_LABELS = (
    ['OFF'] + [f'{hz:.1f}' for hz in _CTCSS_TONES] + list(_DCS_CODES))
"""Rx/Tx QT/DQT choices as the CPS writes them: ``OFF``, the CTCSS tones
(e.g. ``88.5``), then the DCS codes of ``_DCS_CODES`` (``D023N`` ...
``D754I``)."""


def _build_memory_extra(channel: ChannelRecord) -> RadioSettingGroup:
    """Build the per-channel *RT-950 Pro Extras* settings shown by CHIRP.

    Args:
        channel: The channel record.

    Returns:
        RadioSettingGroup: Scrambler code and encryption mode.
    """
    group = RadioSettingGroup('rt950_extra', 'RT-950 Pro Extras')
    scrambler_value = RadioSettingValueInteger(0, 8, channel.scrambler or 0)
    scrambler = RadioSetting('scrambler', 'Scrambler Code', scrambler_value)
    group.append(scrambler)
    encryption_raw = (
        channel.encryption if channel.encryption is not None else 0
    )
    encryption_value = RadioSettingValueInteger(0, 3, encryption_raw)
    encryption = RadioSetting(
        'encryption', 'Encryption Mode', encryption_value)
    group.append(encryption)
    return group


def _extract_memory_extra(mem) -> Dict[str, int]:
    """Collect the extra settings from a CHIRP memory.

    Accepts both a plain dict and a CHIRP settings group in ``mem.extra``.

    Args:
        mem: A CHIRP ``Memory``.

    Returns:
        dict[str, int]: Setting name to value.
    """
    extras: Dict[str, int] = {}
    container = getattr(mem, 'extra', None)
    if isinstance(container, dict):
        for key in ('scrambler', 'encryption'):
            value = container.get(key)
            if value is not None:
                extras[key] = value
        return extras
    if container is None:
        return extras
    if hasattr(container, 'walk'):
        iterable = list(container.walk())
    else:
        try:
            iterable = list(container)
        except TypeError:
            iterable = []
    for setting in iterable:
        if not isinstance(setting, RadioSetting):
            continue
        value_obj = getattr(setting, 'value', None)
        if value_obj is not None and hasattr(value_obj, 'get_value'):
            raw = value_obj.get_value()
        else:
            raw = value_obj
        extras[setting.get_name()] = raw
    return extras


def _format_frequency(hz: Optional[int]) -> str:
    """Format Hz for a text setting; ``None`` and 0 give ``""``.

    Args:
        hz: Frequency in Hz, or ``None``.

    Returns:
        str: The text from ``chirp_common.format_freq``, or ``""``.
    """
    if not hz:
        return ""
    return chirp_common.format_freq(hz)


def _parse_frequency(text: str) -> Optional[int]:
    """Parse a frequency text as CHIRP does.

    Args:
        text: Frequency text, e.g. ``"145.500"``.

    Returns:
        int | None: Frequency in Hz, or ``None`` for empty text.

    Raises:
        ValueError: If the text is invalid or not positive.
    """
    value = text.strip()
    if not value:
        return None
    hz = chirp_common.parse_freq(value)
    if hz <= 0:
        raise ValueError("Frequency must be positive")
    return hz


_MOD_WORK_MODE_CHOICES = [('VFO Mode', 0), ('CH Mode', 1)]
"""Work Mode labels of the CPS and the stored values (modulation byte 33).
VFO Mode = 0 confirmed on a radio; CH Mode = 1 follows the CPS list order."""
_MOD_MODULATION_CHOICES = [
    ('FM', 0), ('AM', 1), ('LSB', 2), ('USB', 3), ('CW', 4)]
"""Modulation Mode labels of the CPS and the stored values (byte 67).
AM = 1 confirmed on a radio; the others follow the CPS list order."""
_MOD_AM_STEP_CHOICES = [('1K', 0), ('5K', 1), ('10K', 2), ('100K', 3)]
"""AM Step Freq labels of the CPS and the stored values (byte 151).
1K = 0 confirmed on a radio; the others follow the CPS list order."""
_MOD_SSB_STEP_CHOICES = [
    ('1K', 0),
    ('5K', 1),
    ('10K', 2),
    ('100K', 3),
    ('500K', 4),
    ('1000K', 5),
]
"""SSB Step Freq labels of the CPS and the stored values (byte 150).
1K = 0 confirmed on a radio; the others follow the CPS list order."""
_MOD_RX_GAIN_CHOICES = ([('AGC', 0), ('0dB', 1)]
                        + [(f'-{n}dB', n + 1) for n in range(1, 36)])
"""AM/SSB Rx Gain labels of the CPS (AGC, 0dB, -1dB ... -35dB; 37 entries)
and the stored values 0-36 (bytes 68 and 152). AGC = 0 confirmed on a radio;
the others follow the CPS list order."""


def _make_integer_setting(
    name: str,
    label: str,
    current: Optional[int],
    minimum: int,
    maximum: int,
    callback,
    *args,
) -> RadioSetting:
    """Create an integer ``RadioSetting`` with an apply callback.

    Args:
        name: Internal setting name.
        label: Label shown in CHIRP.
        current: Current value; ``None`` shows ``minimum``.
        minimum: Lowest allowed value.
        maximum: Highest allowed value.
        callback: Called as ``callback(setting, *args)`` on apply.
        *args: Extra arguments for ``callback``.

    Returns:
        RadioSetting: The configured setting.
    """
    active = minimum if current is None else int(current)
    setting = RadioSetting(
        name, label, RadioSettingValueInteger(minimum, maximum, active))
    setting.set_apply_callback(callback, *args)
    return setting


def _unknown_label(value) -> str:
    """Return the list label for a stored value the CPS does not offer.

    Args:
        value: The stored value (e.g. ``3`` for an offset direction).

    Returns:
        str: ``"Unknown (<value>)"``, e.g. ``"Unknown (3)"``.
    """
    return f'Unknown ({value})'


def _make_list_setting(
    name: str, label: str, choices, current, target, attr: str
) -> RadioSetting:
    """Create a list setting for one field of a settings object.

    Used for the VFO and modulation screens. The options are the labels of
    ``choices``. A current value that is not in ``choices`` gets an extra
    option, which is selected: ``Not set`` for ``None`` (byte 0xFF), else
    one made by :func:`_unknown_label`. Choosing it (or leaving it) keeps the
    stored value, see :func:`_apply_list_choice`.

    Args:
        name: Internal setting name, e.g. ``"vfo.0.step"``.
        label: Label shown in CHIRP, as in the CPS (e.g. ``"Step Freq"``).
        choices: ``(label, value)`` pairs in CPS order.
        current: The field's current value.
        target: Object the callback updates (a :class:`VFOSettings` or
            :class:`ModulationSettings`).
        attr: Name of the field on ``target``.

    Returns:
        RadioSetting: The setting, wired to :func:`_apply_list_choice`.
    """
    labels = [text for text, _ in choices]
    values = [value for _, value in choices]
    if current in values:
        index = values.index(current)
    else:
        labels.append(
            'Not set' if current is None else _unknown_label(current))
        index = len(labels) - 1
    setting = RadioSetting(
        name, label, RadioSettingValueList(labels, current_index=index))
    setting.set_apply_callback(_apply_list_choice, target, attr, choices)
    return setting


def _make_vfo_tone(
    name: str, label: str, tone: ToneSetting, vfo, attr: str
) -> RadioSetting:
    """Create a Rx or Tx QT/DQT list setting for one VFO.

    The options are ``_VFO_TONE_LABELS``. A tone that is not in that list
    (a non-standard CTCSS value) gets an extra option made by
    :func:`_unknown_label` with the tone as the CPS writes it; it stays
    unchanged unless another tone is chosen (see :func:`_apply_vfo_tone`).
    An unknown DCS index is decoded as OFF and shown as OFF; its bytes are
    kept unless another tone is chosen.

    Args:
        name: Internal setting name, e.g. ``"vfo.0.rx_tone"``.
        label: ``"Rx QT/DQT"`` or ``"Tx QT/DQT"``.
        tone: The current tone.
        vfo: VFO entry the callback updates.
        attr: ``"rx_tone"`` or ``"tx_tone"``.

    Returns:
        RadioSetting: The setting, wired to :func:`_apply_vfo_tone`.
    """
    labels = list(_VFO_TONE_LABELS)
    shown = tone.to_display()
    if shown in labels:
        index = labels.index(shown)
    else:
        labels.append(_unknown_label(shown))
        index = len(labels) - 1
    setting = RadioSetting(
        name, label, RadioSettingValueList(labels, current_index=index))
    setting.set_apply_callback(_apply_vfo_tone, vfo, attr)
    return setting


def _make_vfo_frequency(
    name: str, label: str, hz: Optional[int], callback, vfo
) -> RadioSetting:
    """Create a frequency text setting (MHz) for one VFO.

    Args:
        name: Internal setting name, e.g. ``"vfo.0.freq"``.
        label: ``"Rx Freq"`` or ``"Offset Freq"``.
        hz: Current frequency in Hz, or ``None`` (shown empty).
        callback: :func:`_apply_vfo_frequency` or :func:`_apply_vfo_offset`.
        vfo: VFO entry the callback updates.

    Returns:
        RadioSetting: The setting, wired to ``callback``.
    """
    value = RadioSettingValueString(
        0, 12, _format_frequency(hz) or '', autopad=False)
    setting = RadioSetting(name, label, value)
    setting.set_apply_callback(callback, vfo)
    return setting


def _build_vfo_group(vfos: Optional[List[VFOSettings]]) -> RadioSettingGroup:
    """Build the *VFO Profiles* settings group (one subgroup per VFO).

    Each subgroup (``VFO-A`` to ``VFO-C``) shows the fields of the CPS
    *VFO Mode* screen, with its labels, choices and order: Rx Freq,
    Rx QT/DQT, Tx QT/DQT, Busy Lockout, Offset Dir, Signalling, Tx Power,
    Scramble, Bandwidth, Encryption, RxModulation, Freq Band (read-only, no
    callback), Step Freq and Offset Freq. Learn FHSS and the offset
    direction "split" are not shown, as in the CPS; their stored bits are
    kept. A stored value outside a list is shown as ``Unknown (<value>)``
    and left unchanged on apply. Exceptions: a power nibble above 2 is shown
    as Low and an unknown DCS index as OFF; both are kept unless that field
    is edited, and OFF cannot be chosen to clear such a DCS index.

    Args:
        vfos: VFO entries, or ``None``.

    Returns:
        RadioSettingGroup: One subgroup per VFO; empty if ``vfos`` is empty
        or ``None``.
    """
    group = RadioSettingGroup('vfo', 'VFO Profiles')
    if not vfos:
        return group
    for idx, vfo in enumerate(vfos):
        letter = _VFO_LABELS[idx] if idx < len(_VFO_LABELS) else str(idx)
        sub = RadioSettingGroup(f'vfo.{idx}', f'VFO-{letter}')
        key = f'vfo.{idx}'
        sub.append(_make_vfo_frequency(f'{key}.freq', 'Rx Freq', vfo.rx_hz,
                                       _apply_vfo_frequency, vfo))
        sub.append(_make_vfo_tone(f'{key}.rx_tone',
                   'Rx QT/DQT', vfo.rx_tone, vfo, 'rx_tone'))
        sub.append(_make_vfo_tone(f'{key}.tx_tone',
                   'Tx QT/DQT', vfo.tx_tone, vfo, 'tx_tone'))
        sub.append(
            _make_list_setting(
                f'{key}.busy_lockout',
                'Busy Lockout',
                _VFO_BUSY_LOCKOUT_CHOICES,
                vfo.busy_lockout,
                vfo,
                'busy_lockout',
            )
        )
        sub.append(
            _make_list_setting(
                f'{key}.offset_direction',
                'Offset Dir',
                _VFO_OFFSET_CHOICES,
                vfo.offset_direction,
                vfo,
                'offset_direction',
            )
        )
        sub.append(
            _make_list_setting(
                f'{key}.signalling_group',
                'Signalling',
                _VFO_SIGNALLING_CHOICES,
                vfo.signalling_group,
                vfo,
                'signalling_group',
            )
        )
        sub.append(
            _make_list_setting(
                f'{key}.power',
                'Tx Power',
                _VFO_POWER_CHOICES,
                vfo.tx_power,
                vfo,
                'tx_power',
            )
        )
        sub.append(
            _make_list_setting(
                f'{key}.scrambler',
                'Scramble',
                _VFO_SCRAMBLE_CHOICES,
                vfo.scrambler,
                vfo,
                'scrambler',
            )
        )
        sub.append(
            _make_list_setting(
                f'{key}.bandwidth',
                'Bandwidth',
                _VFO_BANDWIDTH_CHOICES,
                vfo.bandwidth,
                vfo,
                'bandwidth',
            )
        )
        sub.append(
            _make_list_setting(
                f'{key}.encryption',
                'Encryption',
                _VFO_ENCRYPTION_CHOICES,
                vfo.encryption,
                vfo,
                'encryption',
            )
        )
        sub.append(
            _make_list_setting(
                f'{key}.modulation',
                'RxModulation',
                _VFO_MODULATION_CHOICES,
                vfo.rx_modulation,
                vfo,
                'rx_modulation',
            )
        )
        band_labels = [text for text, _ in _VFO_BAND_CHOICES]
        band_values = [value for _, value in _VFO_BAND_CHOICES]
        if vfo.freq_band in band_values:
            band_index = band_values.index(vfo.freq_band)
        else:
            band_labels.append(_unknown_label(vfo.freq_band))
            band_index = len(band_labels) - 1
        band_value = RadioSettingValueList(
            band_labels, current_index=band_index)
        band_value.set_mutable(False)
        sub.append(RadioSetting(f'{key}.freq_band', 'Freq Band', band_value))
        sub.append(
            _make_list_setting(
                f'{key}.step',
                'Step Freq',
                _VFO_STEP_CHOICES,
                vfo.step_freq_index,
                vfo,
                'step_freq_index',
            )
        )
        sub.append(
            _make_vfo_frequency(
                f'{key}.offset',
                'Offset Freq',
                vfo.offset_hz,
                _apply_vfo_offset,
                vfo,
            )
        )
        group.append(sub)
    return group


def _build_modulation_group(
    modulation: ModulationSettings,
) -> RadioSettingGroup:
    """Build the *Broadcast/Modulation* settings group.

    The global settings follow the CPS screen *FM/AM/SSB Modulation*: Work
    Mode, Modulation Mode, AM/SSB Step Freq and AM/SSB Rx Gain are lists with
    the CPS labels (``_MOD_*_CHOICES``); a field that is not set (0xFF) shows
    ``Not set`` and is left unchanged unless a value is chosen. The current
    FM/AM/SSB channel is a number 0-14, the range the decoder returns (the
    CPS does not show it).

    Args:
        modulation: Modulation settings.

    Returns:
        RadioSettingGroup: Global parameters, plus FM, AM and SSB memory
        subgroups when ``modulation.channels`` is not empty.
    """
    group = RadioSettingGroup('modulation', 'Broadcast/Modulation')
    global_group = RadioSettingGroup('modulation.global', 'Global Settings')
    for key, label in (('fm_current_channel', 'FM Current Channel'),
                       ('am_current_channel', 'AM Current Channel'),
                       ('ssb_current_channel', 'SSB Current Channel')):
        global_group.append(
            _make_integer_setting(
                f'modulation.{key}', label, getattr(modulation, key), 0, 14,
                _apply_modulation_int, modulation, key,
            )
        )
    for key, label, choices, attr in (
        ('work_mode', 'Work Mode', _MOD_WORK_MODE_CHOICES, 'work_mode'),
        (
            'modulation_mode',
            'Modulation Mode',
            _MOD_MODULATION_CHOICES,
            'modulation_mode',
        ),
        ('am_step', 'AM Step Freq', _MOD_AM_STEP_CHOICES, 'am_step_index'),
        ('am_rx_gain', 'AM Rx Gain', _MOD_RX_GAIN_CHOICES, 'am_rx_gain'),
        ('ssb_step', 'SSB Step Freq', _MOD_SSB_STEP_CHOICES, 'ssb_step_index'),
        ('ssb_rx_gain', 'SSB Rx Gain', _MOD_RX_GAIN_CHOICES, 'ssb_rx_gain'),
    ):
        global_group.append(
            _make_list_setting(f'modulation.{key}', label, choices,
                               getattr(modulation, attr), modulation, attr))
    group.append(global_group)

    if modulation.channels:
        group.append(
            _build_modulation_channel_group(
                'modulation.fm_channels',
                'FM Broadcast Channels',
                modulation,
                'fm',
            )
        )
        group.append(
            _build_modulation_channel_group(
                'modulation.am_channels',
                'AM Broadcast Channels',
                modulation,
                'am',
            )
        )
        group.append(
            _build_modulation_channel_group(
                'modulation.ssb_channels', 'SSB Channels', modulation, 'ssb'
            )
        )
    return group


def _build_modulation_channel_group(
    name_prefix: str, label: str, modulation: ModulationSettings, mode: str
) -> RadioSettingGroup:
    """Build the settings subgroup for the FM, AM or SSB memories.

    Args:
        name_prefix: Prefix for the internal setting names.
        label: Label shown in CHIRP.
        modulation: Modulation settings.
        mode: ``"fm"``, ``"am"`` or ``"ssb"``.

    Returns:
        RadioSettingGroup: One subgroup per memory entry.
    """
    subgroup = RadioSettingGroup(name_prefix, label)
    for idx, channel in enumerate(modulation.channels):
        channel_group = RadioSettingGroup(
            f'{name_prefix}.{idx}', f'Channel {idx + 1}')
        if mode == 'fm':
            freq_setting = RadioSetting(
                f'{name_prefix}.{idx}.freq',
                'Frequency',
                RadioSettingValueString(
                    0,
                    12,
                    _format_frequency(channel.fm_frequency) or '',
                    autopad=False,
                ),
            )
            freq_setting.set_apply_callback(
                _apply_modulation_channel_frequency,
                modulation,
                idx,
                'fm_frequency',
            )
            channel_group.append(freq_setting)
            name_setting = RadioSetting(
                f'{name_prefix}.{idx}.name',
                'Name',
                RadioSettingValueString(
                    0, 16, channel.fm_name or '', autopad=False),
            )
            name_setting.set_apply_callback(
                _apply_modulation_channel_name, modulation, idx, 'fm_name'
            )
            channel_group.append(name_setting)
        elif mode == 'am':
            freq_setting = RadioSetting(
                f'{name_prefix}.{idx}.freq',
                'Frequency',
                RadioSettingValueString(
                    0,
                    12,
                    _format_frequency(channel.am_frequency) or '',
                    autopad=False,
                ),
            )
            freq_setting.set_apply_callback(
                _apply_modulation_channel_frequency,
                modulation,
                idx,
                'am_frequency',
            )
            channel_group.append(freq_setting)
            name_setting = RadioSetting(
                f'{name_prefix}.{idx}.name',
                'Name',
                RadioSettingValueString(
                    0, 16, channel.am_name or '', autopad=False),
            )
            name_setting.set_apply_callback(
                _apply_modulation_channel_name, modulation, idx, 'am_name'
            )
            channel_group.append(name_setting)
        elif mode == 'ssb':
            freq_setting = RadioSetting(
                f'{name_prefix}.{idx}.freq',
                'Frequency',
                RadioSettingValueString(
                    0,
                    12,
                    _format_frequency(channel.ssb_frequency) or '',
                    autopad=False,
                ),
            )
            freq_setting.set_apply_callback(
                _apply_modulation_channel_frequency,
                modulation,
                idx,
                'ssb_frequency',
            )
            channel_group.append(freq_setting)
            bandwidth_setting = _make_integer_setting(
                f'{name_prefix}.{idx}.bandwidth',
                'Bandwidth',
                channel.ssb_bandwidth,
                0,
                255,
                _apply_modulation_channel_int,
                modulation,
                idx,
                'ssb_bandwidth'
            )
            channel_group.append(bandwidth_setting)
            beat_setting = RadioSetting(
                f'{name_prefix}.{idx}.beat',
                'Beat Offset',
                RadioSettingValueInteger(-32768, 32767,
                                         int(channel.ssb_beat_offset or 0)),
            )
            beat_setting.set_apply_callback(
                _apply_modulation_channel_beat, modulation, idx)
            channel_group.append(beat_setting)
            name_setting = RadioSetting(
                f'{name_prefix}.{idx}.name',
                'Name',
                RadioSettingValueString(
                    0, 16, channel.ssb_name or '', autopad=False),
            )
            name_setting.set_apply_callback(
                _apply_modulation_channel_name, modulation, idx, 'ssb_name'
            )
            channel_group.append(name_setting)
        subgroup.append(channel_group)
    return subgroup


def _apply_modulation_int(rsetting, modulation, attr):
    """Settings callback: store a non-negative integer in ``modulation.attr``.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        modulation: Modulation settings to update.
        attr: Attribute name on ``modulation``, e.g. ``"fm_current_channel"``.
    """
    setattr(modulation, attr, max(0, _value_as_int(rsetting.value)))


def _apply_modulation_channel_frequency(rsetting, modulation, index, attr):
    """Settings callback: store a parsed frequency (or ``None``) in an entry.

    Empty text stores ``None``; otherwise the text is parsed to Hz.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        modulation: Modulation settings to update.
        index: Index into ``modulation.channels`` (0-15).
        attr: ``"fm_frequency"``, ``"am_frequency"`` or ``"ssb_frequency"``.

    Raises:
        ValueError: If the text is not a valid positive frequency.
    """
    try:
        value = _value_as_string(rsetting.value).strip()
    except AttributeError:
        value = str(rsetting.value).strip()
    freq = _parse_frequency(value) if value else None
    setattr(modulation.channels[index], attr, freq)


def _apply_modulation_channel_name(rsetting, modulation, index, attr):
    """Settings callback: store a memory name in an entry.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        modulation: Modulation settings to update.
        index: Index into ``modulation.channels`` (0-15).
        attr: ``"fm_name"``, ``"am_name"`` or ``"ssb_name"``.
    """
    name = _value_as_string(rsetting.value)
    setattr(modulation.channels[index], attr, name)


def _apply_modulation_channel_int(rsetting, modulation, index, attr):
    """Settings callback: store a non-negative integer in an entry.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        modulation: Modulation settings to update.
        index: Index into ``modulation.channels`` (0-15).
        attr: Attribute name on the entry (``"ssb_bandwidth"`` at the call
            site).
    """
    value = max(0, _value_as_int(rsetting.value))
    setattr(modulation.channels[index], attr, value)


def _apply_modulation_channel_beat(rsetting, modulation, index):
    """Settings callback: store the SSB beat offset, clamped to int16.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        modulation: Modulation settings to update.
        index: Index into ``modulation.channels`` (0-15).
    """
    value = _value_as_int(rsetting.value)
    if value < -32768:
        value = -32768
    elif value > 32767:
        value = 32767
    modulation.channels[index].ssb_beat_offset = value


def _apply_vfo_frequency(rsetting, vfo):
    """Settings callback: set the VFO receive frequency.

    An empty field sets ``rx_hz`` to ``None``; :func:`encode_vfo_section`
    then keeps the stored digits. A changed frequency also sets
    ``freq_band`` as the CPS does: 1 (UHF) from ``_VFO_UHF_FROM_HZ`` (300
    MHz) up, else 0 (VHF).

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        vfo: VFO entry to update (``rx_hz``, in Hz).

    Returns:
        None: Nothing; ``vfo`` is updated in place.

    Raises:
        RadioError: If the text is not a valid frequency.
    """
    try:
        value = _value_as_string(rsetting.value).strip()
    except AttributeError:
        value = str(rsetting.value).strip()
    if not value:
        vfo.rx_hz = None
        return
    try:
        rx_hz = _parse_frequency(value)
    except ValueError as exc:
        raise errors.RadioError(str(exc)) from exc
    if rx_hz != vfo.rx_hz:
        vfo.rx_hz = rx_hz
        vfo.freq_band = 1 if rx_hz >= _VFO_UHF_FROM_HZ else 0


def _apply_vfo_offset(rsetting, vfo):
    """Settings callback: set the VFO offset.

    An empty field sets ``offset_hz`` to ``None``; :func:`encode_vfo_section`
    then keeps the stored digits.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        vfo: VFO entry to update (``offset_hz``, in Hz).

    Returns:
        None: Nothing; ``vfo`` is updated in place.

    Raises:
        RadioError: If the text is not a valid frequency.
    """
    try:
        value = _value_as_string(rsetting.value).strip()
    except AttributeError:
        value = str(rsetting.value).strip()
    if not value:
        vfo.offset_hz = None
        return
    try:
        vfo.offset_hz = _parse_frequency(value)
    except ValueError as exc:
        raise errors.RadioError(str(exc)) from exc


def _apply_list_choice(rsetting, target, attr, choices):
    """Settings callback: set one field from a list choice.

    Looks the chosen label up in ``choices`` and stores its value in
    ``target.<attr>``. A label that is not in ``choices`` (the ``Not set`` or
    ``Unknown (<value>)`` option of :func:`_make_list_setting`) leaves the
    field unchanged, so a stored value the CPS does not offer survives a
    settings apply.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        target: Object to update (a :class:`VFOSettings` or
            :class:`ModulationSettings`).
        attr: Name of the field on ``target``.
        choices: ``(label, value)`` pairs the setting was built from.

    Returns:
        None: Nothing; ``target`` is updated in place.
    """
    chosen = str(rsetting.value)
    for text, value in choices:
        if text == chosen:
            setattr(target, attr, value)
            return


def _apply_vfo_tone(rsetting, vfo, attr):
    """Settings callback: set the VFO receive or transmit tone.

    The tone is only replaced when the chosen label differs from the current
    tone as the CPS writes it (:meth:`ToneSetting.to_display`), so an
    unchanged tone keeps its original bytes. ``OFF`` clears the tone, a
    label starting with ``D`` (``D023N``) sets that DCS code and polarity,
    any other label of ``_VFO_TONE_LABELS`` sets that CTCSS tone in Hz. An
    ``Unknown (...)`` label leaves the tone unchanged.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        vfo: VFO entry to update.
        attr: ``"rx_tone"`` or ``"tx_tone"``.

    Returns:
        None: Nothing; ``vfo`` is updated in place.
    """
    chosen = str(rsetting.value)
    current = getattr(vfo, attr)
    if chosen == current.to_display() or chosen not in _VFO_TONE_LABELS:
        return
    if chosen == 'OFF':
        tone = ToneSetting.off()
    elif chosen.startswith('D'):
        tone = ToneSetting.dcs(int(chosen[1:4]), chosen[4])
    else:
        tone = ToneSetting.ctcss(float(chosen))
    setattr(vfo, attr, tone)


def _build_setting_value(meta, current):
    """Create the CHIRP value object described by a UI table entry.

    An ``int`` value outside ``min``-``max`` is shown as the nearest limit;
    the stored value is only replaced if the setting is edited.

    Args:
        meta: Entry from ``_FUNCTION_UI`` or ``_APRS_UI`` with ``type`` and
            its parameters (``min``/``max``, ``choices`` or ``length``).
        current: Current value, or ``None``.

    Returns:
        RadioSettingValue: Boolean, integer, list or string value.

    Raises:
        SettingsError: If ``meta['type']`` is unknown.
    """
    kind = meta['type']
    if kind == 'bool':
        return RadioSettingValueBoolean(bool(current))
    if kind == 'int':
        minimum = meta.get('min', 0)
        maximum = meta.get('max', minimum)
        active = minimum if current is None else int(current)
        # CHIRP refuses an initial value outside the range; show the nearest
        # limit instead. The stored value is kept unless the setting is edited.
        active = min(max(active, minimum), maximum)
        return RadioSettingValueInteger(minimum, maximum, active)
    if kind == 'enum':
        choices = meta['choices']
        labels = [label for label, _ in choices]
        values = [value for _, value in choices]
        active = values[0]
        if current in values:
            active = current
        index = values.index(active)
        return RadioSettingValueList(labels, current_index=index)
    if kind == 'string':
        length = meta['length']
        return RadioSettingValueString(
            0, length, (current or ''), autopad=False
        )
    raise SettingsError(f"Unsupported setting type: {kind}")


def _value_as_bool(value_obj):
    """Read a CHIRP value object (or plain value) as ``bool``.

    Args:
        value_obj: A ``RadioSettingValue*`` object (``get_value`` is used) or a
            plain value.

    Returns:
        bool: Truth value of the underlying value.
    """
    if hasattr(value_obj, 'get_value'):
        return bool(value_obj.get_value())
    return bool(value_obj)


def _value_as_int(value_obj, default=0):
    """Read a CHIRP value object (or plain value) as ``int``.

    Returns ``default`` if the value cannot be converted.

    Args:
        value_obj: A ``RadioSettingValue*`` object (``get_value`` is used) or a
            plain value.
        default: Value returned when the conversion raises.

    Returns:
        int: ``int()`` of the underlying value, or ``default``.
    """
    try:
        if value_obj is not None and hasattr(value_obj, 'get_value'):
            raw = value_obj.get_value()
        else:
            raw = value_obj
        return int(raw)
    # Any unreadable value falls back to the default.
    except Exception:  # pylint: disable=broad-exception-caught
        return default


def _value_as_index(value_obj, choices):
    """Read a list value as an index into ``choices``.

    Tries ``int(value)`` first, then looks the label up in ``choices``.
    Falls back to 0.

    Args:
        value_obj: A list ``RadioSettingValue`` object or a plain value.
        choices: Sequence of ``(label, value)`` pairs.

    Returns:
        int: ``int(value_obj)`` if that works (not range-checked), else the
        position of the label in ``choices``, else 0.
    """
    try:
        return int(value_obj)
    # Not an index: fall back to matching the label text below.
    except Exception:  # pylint: disable=broad-exception-caught
        if value_obj is not None and hasattr(value_obj, 'get_value'):
            raw = value_obj.get_value()
        else:
            raw = value_obj
        labels = [label for label, _ in choices]
        try:
            return labels.index(raw)
        except ValueError:
            return 0


def _value_as_string(value_obj):
    """Read a CHIRP value object (or plain value) as ``str``.

    Args:
        value_obj: A ``RadioSettingValue*`` object (``get_value`` is used) or a
            plain value.

    Returns:
        str: ``str()`` of the underlying value.
    """
    if hasattr(value_obj, 'get_value'):
        raw = value_obj.get_value()
    else:
        raw = value_obj
    return str(raw)


def _create_function_setting(func_settings, key, meta):
    """Create one function ``RadioSetting`` from its UI table entry.

    Args:
        func_settings: Function settings that hold the current value and are
            updated on apply.
        key: Setting name, a key of ``_FUNCTION_UI``.
        meta: The ``_FUNCTION_UI`` entry for ``key`` (label, type, parameters;
            ``'volatile': True`` marks the setting volatile).

    Returns:
        RadioSetting | None: The setting, or ``None`` for an unknown key.
    """
    try:
        current = get_function_value(func_settings, key)
    except KeyError:
        LOG.debug('Skipping unknown function key %s', key)
        return None
    value_obj = _build_setting_value(meta, current)
    rsetting = RadioSetting(f'function.{key}', meta['label'], value_obj)
    rsetting.set_apply_callback(
        _apply_function_setting, func_settings, key, meta)
    # A volatile setting makes CHIRP's settings editor ask for a refresh
    # after it is changed; together with has_dynamic_subdevices CHIRP then
    # rebuilds the whole editor (memory tabs included) from the image.
    # The stand-in RadioSetting and old CHIRP versions lack set_volatile.
    set_volatile = getattr(rsetting, 'set_volatile', None)
    if meta.get('volatile') and set_volatile is not None:
        set_volatile(True)
    return rsetting


def _create_aprs_setting(aprs_settings, key, meta):
    """Create one APRS ``RadioSetting`` from its UI table entry.

    Args:
        aprs_settings: APRS settings that hold the current value and are
            updated on apply.
        key: Setting name, a key of ``_APRS_UI``.
        meta: The ``_APRS_UI`` entry for ``key`` (label, type, parameters).

    Returns:
        RadioSetting | None: The setting, or ``None`` for an unknown key.
    """
    try:
        current = get_aprs_value(aprs_settings, key)
    except KeyError:
        LOG.debug('Skipping unknown APRS key %s', key)
        return None
    value_obj = _build_setting_value(meta, current)
    rsetting = RadioSetting(f'aprs.{key}', meta['label'], value_obj)
    rsetting.set_apply_callback(_apply_aprs_setting, aprs_settings, key, meta)
    return rsetting


def _build_function_group(func_settings):
    """Build the *Function Settings* group from ``_FUNCTION_UI``.

    Args:
        func_settings: Function settings of the image.

    Returns:
        RadioSettingGroup: One setting per known key of ``_FUNCTION_UI``.
    """
    group = RadioSettingGroup('function', 'Function Settings')
    for key, meta in _FUNCTION_UI.items():
        setting = _create_function_setting(func_settings, key, meta)
        if setting is not None:
            group.append(setting)
    return group


def _build_aprs_group(aprs_settings):
    """Build the *APRS Settings* group from ``_APRS_UI``.

    Args:
        aprs_settings: APRS settings of the image.

    Returns:
        RadioSettingGroup: One setting per known key of ``_APRS_UI``.
    """
    group = RadioSettingGroup('aprs', 'APRS Settings')
    for key, meta in _APRS_UI.items():
        setting = _create_aprs_setting(aprs_settings, key, meta)
        if setting is not None:
            group.append(setting)
    return group


def _build_dtmf_group(dtmf_settings):
    """Build the *DTMF Settings* group.

    Shows the own ID, the PTT ID mode and the first ``_DTMF_GROUP_LIMIT``
    code groups.

    Args:
        dtmf_settings: DTMF settings of the image.

    Returns:
        RadioSettingGroup: The ID, mode and code-group settings.
    """
    group = RadioSettingGroup('dtmf', 'DTMF Settings')
    current_id = get_dtmf_current_id(dtmf_settings)
    value_id = RadioSettingValueString(
        0, _DTMF_ID_MAXLEN, current_id or '', autopad=False)
    rset_id = RadioSetting('dtmf.current_id', 'Current ID', value_id)
    rset_id.set_apply_callback(_apply_dtmf_id, dtmf_settings)
    group.append(rset_id)
    mode = get_dtmf_ptt_mode(dtmf_settings)
    labels = [label for label, _ in _DTMF_MODE_CHOICES]
    values = [value for _, value in _DTMF_MODE_CHOICES]
    index = values.index(mode) if mode in values else 0
    mode_value = RadioSettingValueList(labels, current_index=index)
    rset_mode = RadioSetting('dtmf.ptt_mode', 'PTT ID Mode', mode_value)
    rset_mode.set_apply_callback(_apply_dtmf_mode, dtmf_settings)
    group.append(rset_mode)
    for idx in range(_DTMF_GROUP_LIMIT):
        try:
            code = get_dtmf_code_group(dtmf_settings, idx)
        except IndexError:
            code = ''
        code_value = RadioSettingValueString(
            0, _DTMF_CODE_MAXLEN, code or '', autopad=False)
        rset_code = RadioSetting(
            f'dtmf.code_group_{idx + 1}', f'Code Group {idx + 1}', code_value)
        rset_code.set_apply_callback(_apply_dtmf_group, dtmf_settings, idx)
        group.append(rset_code)
    return group


def _apply_function_setting(rsetting, func_settings, key, meta):
    """Settings callback: validate and store a function setting.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        func_settings: Function settings to update.
        key: Setting name, a key of ``_FUNCTION_UI``.
        meta: The ``_FUNCTION_UI`` entry for ``key``; ``type`` selects the
            conversion.

    Raises:
        RadioError: If the value is not allowed.
    """
    try:
        kind = meta['type']
        if kind == 'bool':
            set_function_value(func_settings, key,
                               _value_as_bool(rsetting.value))
        elif kind == 'int':
            set_function_value(func_settings, key,
                               _value_as_int(rsetting.value))
        elif kind == 'enum':
            index = _value_as_index(rsetting.value, meta['choices'])
            set_function_value(func_settings, key, meta['choices'][index][1])
        else:
            raise SettingsError(f"Unsupported function setting type {kind}")
    except (SettingsError, KeyError, IndexError, ValueError) as exc:
        raise errors.RadioError(str(exc)) from exc


def _apply_aprs_setting(rsetting, aprs_settings, key, meta):
    """Settings callback: validate and store an APRS setting.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        aprs_settings: APRS settings to update.
        key: Setting name, a key of ``_APRS_UI``.
        meta: The ``_APRS_UI`` entry for ``key``; ``type`` selects the
            conversion.

    Raises:
        RadioError: If the value is not allowed.
    """
    try:
        kind = meta['type']
        if kind == 'bool':
            set_aprs_value(aprs_settings, key, _value_as_bool(rsetting.value))
        elif kind == 'int':
            set_aprs_value(aprs_settings, key, _value_as_int(rsetting.value))
        elif kind == 'enum':
            index = _value_as_index(rsetting.value, meta['choices'])
            set_aprs_value(aprs_settings, key, meta['choices'][index][1])
        elif kind == 'string':
            set_aprs_value(aprs_settings, key,
                           _value_as_string(rsetting.value).strip())
        else:
            raise SettingsError(f"Unsupported APRS setting type {kind}")
    except (SettingsError, KeyError, IndexError, ValueError) as exc:
        raise errors.RadioError(str(exc)) from exc


def _apply_dtmf_id(rsetting, dtmf_settings):
    """Settings callback: store the own DTMF ID.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        dtmf_settings: DTMF settings to update.

    Raises:
        RadioError: If the ID is invalid.
    """
    try:
        set_dtmf_current_id(
            dtmf_settings, _value_as_string(rsetting.value).strip())
    except SettingsError as exc:
        raise errors.RadioError(str(exc)) from exc


def _apply_dtmf_mode(rsetting, dtmf_settings):
    """Settings callback: store the PTT ID mode.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        dtmf_settings: DTMF settings to update.

    Raises:
        RadioError: If the mode is invalid.
    """
    try:
        index = _value_as_index(rsetting.value, _DTMF_MODE_CHOICES)
        set_dtmf_ptt_mode(dtmf_settings, _DTMF_MODE_CHOICES[index][1])
    except SettingsError as exc:
        raise errors.RadioError(str(exc)) from exc


def _apply_dtmf_group(rsetting, dtmf_settings, index):
    """Settings callback: store one DTMF code group.

    Args:
        rsetting: The ``RadioSetting`` being applied; its ``value`` is read.
        dtmf_settings: DTMF settings to update.
        index: Code group number, 0-based (0 to ``_DTMF_GROUP_LIMIT - 1``).

    Raises:
        RadioError: If the code is invalid.
    """
    try:
        set_dtmf_code_group(dtmf_settings, index,
                            _value_as_string(rsetting.value).strip())
    except (SettingsError, IndexError) as exc:
        raise errors.RadioError(str(exc)) from exc


_WRITE_PLAN: Tuple[Tuple[int, Optional[int]], ...] = (
    (0, 0x7C00),   # channels
    (1, None),     # VFO
    (2, 0x80),     # function: 0x9000-0x907F only (0x9080-0x90FF unknown)
    (3, None),     # DTMF
    (4, None),     # modulation params
    (5, None),     # modulation names
    (7, None),     # zone names 0xC000
    (6, None),     # APRS (read 0x54 / write 0x58) last
)
"""Order and extent used when *writing* to the radio.

Each entry is ``(index into DEFAULT_SEGMENTS, length or None)``; ``None``
means the full segment length. The image layout and the read order stay
``DEFAULT_SEGMENTS``; only the write differs:

* channels: at most 0x0000-0x7BFF (990 channels rounded up to a 0x80
  block) instead of up to 0x7FFF; ``RT950ProRadio._write_options`` may
  limit this further to 0x77FF;
* function settings: only the first block, 0x9000-0x907F (the driver uses
  0x9000-0x905F). The second block, 0x9080-0x90FF, changed on a radio after
  a CPS write while its meaning is unknown, so the driver leaves it to the
  radio instead of writing back what it read;
* zone names (0xC000) are written with the other 0x57 blocks, before the
  APRS segment, which is always last.
"""


_LAYOUT_VERSION = 4
"""Layout version stored in ``.img`` metadata (``rt950_layout``).

Images without it, or with a lower value, predate the zone names at
0xC000; their zone-name bytes are not trusted and not written back.
"""


def _build_write_plan(
    payload: bytes,
    *,
    write_zone_names: bool = True,
    channel_bytes: int = 0x7C00,
    write_aprs: bool = True,
) -> Tuple[List["CloneSegment"], bytes]:
    """Split the layout-ordered payload into the segments/data to write.

    ``write_zone_names=False`` skips 0xC000 (the image's zone names were not
    read from there). ``channel_bytes`` caps the channel write;
    :meth:`RT950ProRadio._write_options` passes 0x7800 (channels 1-960)
    unless channels 961-990 changed.

    Args:
        payload: Complete clone payload in ``DEFAULT_SEGMENTS`` order (as built
            by :func:`_build_clone_payload`).
        write_zone_names: Include the zone-name segment (0xC000).
        channel_bytes: Maximum number of channel-segment bytes to write from
            address 0x0000; the ``_WRITE_PLAN`` limit of 0x7C00 still applies.
        write_aprs: Include the APRS segment (write command 0x58).

    Returns:
        tuple[list[CloneSegment], bytes]: The segments to write, in
        ``_WRITE_PLAN`` order, and their data concatenated in the same order.
    """
    offsets = []
    cursor = 0
    for seg in DEFAULT_SEGMENTS:
        offsets.append(cursor)
        cursor += seg.length
    segments: List[CloneSegment] = []
    data = bytearray()
    for index, length in _WRITE_PLAN:
        if index == 7 and not write_zone_names:
            continue
        if index == 6 and not write_aprs:
            continue
        seg = DEFAULT_SEGMENTS[index]
        length = seg.length if length is None else length
        if index == 0:
            length = min(length, channel_bytes)
        segments.append(CloneSegment(seg.read_command,
                        seg.write_command, seg.start, length))
        data.extend(payload[offsets[index]: offsets[index] + length])
    return segments, bytes(data)


def _build_clone_payload(image: RadioImage) -> bytes:
    """Serialise ``image`` into the byte order of ``DEFAULT_SEGMENTS``.

    Args:
        image: The parsed image to serialise.

    Returns:
        bytes: ``_SEGMENT_LENGTH`` bytes.

    Raises:
        ValueError: If ``image.to_bytes()`` fails (e.g. a tone that cannot be
            encoded) or the result has the wrong length.
    """
    buffer = image.to_bytes()
    payload = bytearray()
    payload.extend(buffer[:CHANNEL_SECTION_BYTES])
    cursor = CHANNEL_SECTION_BYTES
    for segment in DEFAULT_SEGMENTS[1:]:
        end = cursor + segment.length
        payload.extend(buffer[cursor:end])
        cursor = end
    if len(payload) != _SEGMENT_LENGTH:
        raise ValueError(
            f"Composed payload length {len(payload)} does not match "
            f"expected {_SEGMENT_LENGTH}"
        )
    return bytes(payload)

# ---------------------------------------------------------------------------
# Driver implementation -----------------------------------------------------

# ---------------------------------------------------------------------------


VALID_BANDS: Tuple[Tuple[int, int], ...] = (
    (18_000_000, 64_000_000),  # Low HF confirmed RX/TX (FM only)
    (118_000_000, 137_000_000),  # Airband RX (AM only, TX disabled)
    (70_000_000, 118_000_000),  # Lower VHF before airband
    (136_000_000, 174_000_000),
    (174_000_000, 400_000_000),
    (400_000_000, 480_000_000),
    (480_000_000, 580_000_000),
)
"""Frequency bands offered to CHIRP, as ``(low, high)`` in Hz.

``is_split`` treats ``high`` as inclusive, CHIRP's ``validate_memory`` as
exclusive.

Used for ``RadioFeatures.valid_bands`` and to decide when a channel is shown
as ``split``: RX and TX not inside one common band (CHIRP's
``chirp_common.is_split``). The bands are the driver's, not the amateur
bands: 136-174 MHz and 174-400 MHz are each one band, so RX 145 MHz with
TX 222 MHz is split, RX 145.6 with TX 145.0 MHz is not. The bands overlap at
136-137 MHz."""

# Raw view of the clone image for CHIRP's developer-mode Browser tab.
# The driver itself works on RadioImage; this layout is for inspection only.
MEM_FORMAT = """
struct {
  u8 rx_freq[4];
  u8 tx_freq[4];
  u8 rx_tone[2];
  u8 tx_tone[2];
  u8 signalling_group;
  u8 ptt_id;
  u8 scram_power;
  u8 flags;
  u8 fhss_code[4];
  char name[12];
} channels[%d];
u8 channel_extra[%d];  // up to 0x8000
u8 vfo[0x100];
u8 function[0x100];
u8 dtmf[0x200];
u8 modulation_params[0x200];
u8 modulation_names[0x300];
u8 aprs[0x80];
struct {
  char name[12];
  u8 unused[4];
} zone_names[10];
u8 zone_names_pad[0x60];
""" % (CHANNEL_COUNT,  # pylint: disable=consider-using-f-string
       CHANNEL_SECTION_BYTES - CHANNEL_DATA_BYTES)
"""CHIRP bitwise layout of the clone image.

Used only for CHIRP's developer-mode *Browser* tab; the driver itself
works on :class:`RadioImage`. ``%`` formatting is used because the layout
contains literal braces.
"""

_MEMSIZE_V1 = _SEGMENT_LENGTH - ZONE_NAME_SEGMENT_BYTES
"""Image size of driver versions with 990 channels but no zone names."""

_LEGACY_MEMSIZE = _MEMSIZE_V1 - (
    CHANNEL_SECTION_BYTES - LEGACY_CHANNEL_SECTION_BYTES)
"""Image size of the old 960-slot driver (channel segment 0x7800 bytes)."""


def _zone_label(image, zone: int) -> str:
    """Build the memory-tab label for one zone.

    Args:
        image: The parent's :class:`RadioImage`, or ``None``.
        zone: Zone number, 1-10.

    Returns:
        str: ``"1 VHF-LOCAL"`` for a named zone, ``"Zone 1"`` otherwise.
    """
    names = ((image.zone_names if image is not None else None)
             or [""] * ZONE_COUNT)
    name = names[zone - 1]
    return f"{zone} {name}" if name else f"Zone {zone}"


def _apply_zone_name(rsetting, image, index):
    """Settings callback: store an edited zone name in the image.

    A value equal to the stored name is left as it is (also a stored name
    longer than ``ZONE_NAME_LENGTH``). Otherwise surrounding spaces are
    stripped, non-ASCII characters are dropped and the result is cut to
    ``ZONE_NAME_LENGTH`` (12). ``image.zone_names`` is
    created (ten empty names) if it is ``None``.

    Args:
        rsetting: The CHIRP ``RadioSetting`` holding the new name.
        image: The :class:`RadioImage` to update.
        index: Zone index, 0-9.

    Returns:
        None: Nothing; ``image.zone_names`` is updated in place.
    """
    if image.zone_names is None:
        image.zone_names = [""] * ZONE_COUNT
    value = str(rsetting.value).strip()
    if value == image.zone_names[index]:
        return
    image.zone_names[index] = value.encode("ascii", errors="ignore").decode()[
                                           :ZONE_NAME_LENGTH]


def _build_zone_group(image):
    """Build the *Zone Names* settings group (one string per zone).

    Each field accepts ``ZONE_NAME_LENGTH`` (12) characters, or more when the
    stored name is already longer (up to the 16-byte slot).

    Args:
        image: The :class:`RadioImage` providing the current names.

    Returns:
        RadioSettingGroup: Ten string settings wired to
        :func:`_apply_zone_name`.
    """
    group = RadioSettingGroup('zones', 'Zone Names')
    names = image.zone_names or [""] * ZONE_COUNT
    for index in range(ZONE_COUNT):
        # A name longer than ZONE_NAME_LENGTH (written by other software; the
        # slot holds 16 bytes) must still load, so allow its own length.
        maximum = max(ZONE_NAME_LENGTH, len(names[index]))
        value = RadioSettingValueString(0, maximum, names[index],
                                        autopad=False,
                                        charset=chirp_common.CHARSET_ASCII)
        setting = RadioSetting(f'zone_name_{index + 1}',
                               f'Zone {index + 1} name', value)
        setting.set_apply_callback(_apply_zone_name, image, index)
        group.append(setting)
    return group


def _tone_to_chirp(tone: ToneSetting) -> tuple:
    """Convert a radio tone into a CHIRP tone spec for ``split_tone_decode``.

    Args:
        tone: The radio tone.

    Returns:
        tuple: ``(mode, value, polarity)``: ``("", None, None)`` for no tone,
        ``("Tone", hz, None)`` for CTCSS, ``("DTCS", code, "N" or "R")`` for
        DCS (the radio's inverted ``I`` becomes CHIRP's reverse ``R``).
    """
    if tone.mode is ToneMode.CTCSS and tone.ctcss_hz is not None:
        return ("Tone", tone.ctcss_hz, None)
    if tone.mode is ToneMode.DCS and tone.dcs_code is not None:
        polarity = "R" if (tone.dcs_polarity or "N").upper() == "I" else "N"
        return ("DTCS", tone.dcs_code, polarity)
    return ("", None, None)


def _tone_from_chirp(mode: str, value, polarity) -> ToneSetting:
    """Convert one CHIRP tone spec into a radio tone.

    The spec is one half of ``chirp_common.split_tone_encode``.

    Args:
        mode: ``"Tone"``, ``"DTCS"`` or ``""``.
        value: CTCSS frequency in Hz or DCS code; a DCS code of 0 or a
            missing value gives no tone.
        polarity: CHIRP DCS polarity ``"N"`` or ``"R"`` (stored as ``"I"``),
            or ``None``.

    Returns:
        ToneSetting: The radio tone.
    """
    if mode == "Tone" and value:
        return ToneSetting.ctcss(float(value))
    if mode == "DTCS" and value:
        return ToneSetting.dcs(
            int(value), "I" if (polarity or "N").upper() == "R" else "N"
        )
    return ToneSetting.off()


class RT950ProRadio(chirp_common.CloneModeRadio):
    """CHIRP clone-mode driver for the Radtel RT-950 Pro.

    Memories 1-990 on this object (memory ``(z - 1) * 99 + k`` is zone *z*,
    channel *k*) are the driver API. What CHIRP's user interface shows
    follows the radio setting *Channel Divide*: in Zone CH Mode the ten
    :class:`RT950ProZoneRadio` sub-devices (memories 1-99 each), which map
    onto them; in All CH Mode this object itself, as one list of memories
    1-990 (memory *n* is radio channel *n*).

    Internally all data lives in a :class:`RadioImage`; the CHIRP memory
    map is rebuilt from it whenever CHIRP asks for it.
    """

    _memsize = _SEGMENT_LENGTH
    """Size of a complete clone image in bytes (``_SEGMENT_LENGTH``).

    CHIRP returns it from ``get_memsize()`` and shows it in the radio-info
    dialog; the driver itself does not use it.
    """
    VENDOR = "Radtel"
    """Vendor name shown by CHIRP."""
    MODEL = "RT-950 Pro"
    """Model name shown by CHIRP."""
    BAUD_RATE = 115200
    """Serial speed of the programming cable."""

    def __init__(self, *args, **kwargs) -> None:
        """Create the driver; arguments are passed to CHIRP unchanged.

        State used by :meth:`process_mmap` is initialised first, because
        CHIRP's constructor may load an image and call it.

        Args:
            *args: Normally the single ``pipe`` argument of
                ``CloneModeRadio.__init__``: a serial port, an image file name
                or a ``MemoryMapBytes`` (the last two make CHIRP call
                :meth:`process_mmap`).
            **kwargs: Passed on unchanged; the stand-in only uses ``pipe``.
        """
        self._image: Optional[RadioImage] = None
        """Parsed clone image; the single source of all channel and settings
        data. ``None`` until an image is downloaded or loaded."""
        self._memory_cache: dict[int, chirp_common.Memory] = {}
        """CHIRP ``Memory`` objects by memory number (1-990), built on first
        :meth:`get_memory` and cleared when a new image is processed or
        settings are applied. The zone sub-devices share this dict."""
        self._memobj = None
        """Raw ``bitwise`` view of the memory map (``MEM_FORMAT``) for CHIRP's
        developer-mode Browser tab; ``None`` if it could not be built."""
        self._zone_names_valid = False
        """True when the image holds zone names read from 0xC000 (image of
        layout version ``_LAYOUT_VERSION`` or later); only then are zone names
        written to the radio."""
        self._legacy_960 = False
        """True for an image saved by the old 960-slot driver; channels
        961-990 are then never written."""
        self._aprs_original: Optional[bytes] = None
        """APRS block as it was when the image was processed; the APRS block
        is written only when the current bytes differ. ``None`` disables the
        APRS write."""
        self._high_channels_original: Optional[bytes] = None
        """Bytes 0x7800-0x7BFF (channels 961-990) as they were when the image
        was processed; that range is written only when it changed. ``None``
        disables writing it."""
        super().__init__(*args, **kwargs)

    # ------------------------------------------------------------------
    # CHIRP hooks
    # ------------------------------------------------------------------

    def get_features(self):  # type: ignore[override]
        """Describe the radio's capabilities to CHIRP.

        ``has_sub_devices`` follows the setting *Channel Divide*
        (:meth:`_all_channels_mode`): ``True`` in Zone CH Mode (ten zone
        tabs), ``False`` in All CH Mode (one list, memories 1-990).
        ``has_dynamic_subdevices`` is set so that CHIRP rebuilds the tabs
        when that setting is changed.

        Returns:
            chirp_common.RadioFeatures: Bands, modes, tones, power levels
            and name rules for this radio.

        Raises:
            RadioError: If CHIRP is not available.
        """
        _require_chirp("get_features")
        # RadioFeatures accepts its attributes via __setattr__.
        # pylint: disable=attribute-defined-outside-init
        rf = chirp_common.RadioFeatures()
        # 1-based: memory 1 = zone 1 ch 1, memory 100 = zone 2 ch 1, ...
        rf.memory_bounds = (1, CHANNEL_COUNT)
        rf.valid_bands = list(VALID_BANDS)
        rf.has_bank = False
        rf.has_bank_names = False
        # Zone CH Mode: each zone is its own memory tab (channels 1-99).
        # All CH Mode: no sub-devices, so CHIRP shows memories 1-990 of
        # this object as one list.
        rf.has_sub_devices = not self._all_channels_mode()
        # The tabs depend on the setting Channel Divide: CHIRP rebuilds the
        # editor when that (volatile) setting is changed. Older CHIRP
        # versions without this feature reject the name; they then show the
        # new layout only after the image is reopened.
        try:
            rf.has_dynamic_subdevices = True
        except ValueError:
            pass
        rf.has_settings = True
        rf.has_name = True
        rf.has_ctone = True
        rf.has_dtcs = True
        rf.has_dtcs_polarity = True
        rf.has_mode = True
        rf.has_offset = True
        rf.has_tuning_step = False
        rf.can_delete = True
        rf.can_odd_split = True
        rf.has_cross = True
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        # "Tone->" (TX tone, no RX tone) is the same as tone mode "Tone" and
        # is read back as such, so it is not offered as a cross mode.
        rf.valid_cross_modes = [
            mode for mode in chirp_common.CROSS_MODES if mode != "Tone->"]
        rf.valid_duplexes = ["", "+", "-", "split"]
        rf.valid_modes = ["FM", "NFM", "AM"]
        rf.valid_power_levels = _CHIRP_POWER_LEVELS
        rf.valid_skips = ["", "S"]
        rf.valid_dtcs_pols = ["NN", "NR", "RN", "RR"]
        # Use CHIRP's standard DCS code list; do not include 0/"000"
        # to avoid invalid DTCS state during CSV export.
        rf.valid_dtcs_codes = list(chirp_common.DTCS_CODES)
        # The radio stores frequencies in 10 Hz units and has no per-channel
        # tuning step, so CHIRP must not require one: otherwise it refuses
        # e.g. UK CB 27.60125 MHz on paste, edit and import. The 10 Hz rule
        # itself is checked in validate_memory().
        rf.has_nostep_tuning = True
        rf.valid_characters = chirp_common.CHARSET_ASCII
        rf.valid_name_length = 12
        return rf

    def validate_memory(self, mem):  # type: ignore[override]
        """Check ``mem`` against CHIRP's rules and the radio's 10 Hz grid.

        Adds to CHIRP's checks (made from :meth:`get_features`) one error if
        the RX frequency is not a multiple of 10 Hz, and one if ``offset`` is
        not (for ``+``/``-`` the offset, for ``split`` the TX frequency); with
        the RX frequency on the 10 Hz grid this equals checking the TX
        frequency. The radio stores them in 10 Hz units, see
        :func:`_encode_frequency`; e.g. 27.60125 MHz passes, 145.500005 MHz
        does not. Empty memories get no extra check.

        It also adds a warning where :meth:`set_memory` changes the mode
        because of the band rules of ``_apply_memory_to_channel``: ``AM`` at
        18-64 MHz is stored as FM, and ``FM``/``NFM`` at 118-137 MHz
        (airband) is stored as AM. CHIRP shows the warning and keeps the
        memory; CHIRP's test helper ``get_mem`` then stores the memory and
        reads the stored mode back.

        Args:
            mem: The CHIRP ``Memory`` (or ``FrozenMemory``) to check; not
                modified.

        Returns:
            list: CHIRP's ``ValidationWarning`` and ``ValidationError``
            messages; empty when ``mem`` can be stored.

        Raises:
            RadioError: If CHIRP is not available.
        """
        _require_chirp("validate_memory")
        # CHIRP's CloneModeRadio has validate_memory(); pylint may resolve the
        # base class to the stand-in, which lacks it (never reached: see
        # above).
        msgs = super().validate_memory(mem)  # pylint: disable=no-member
        if mem.empty:
            return msgs
        if mem.freq % 10:
            msgs.append(chirp_common.ValidationError(
                f"Frequency {chirp_common.format_freq(mem.freq)} MHz is not a "
                "multiple of 10 Hz"))
        if mem.duplex in ("+", "-", "split") and mem.offset % 10:
            msgs.append(
                chirp_common.ValidationError(
                    "Offset or TX frequency "
                    f"{chirp_common.format_freq(mem.offset)} "
                    "MHz is not a multiple of 10 Hz"
                )
            )
        if 18_000_000 <= mem.freq <= 64_000_000 and mem.mode == "AM":
            msgs.append(chirp_common.ValidationWarning(
                "AM is not available at 18-64 MHz; FM will be used"))
        elif 118_000_000 <= mem.freq <= 137_000_000 and mem.mode != "AM":
            msgs.append(chirp_common.ValidationWarning(
                "Airband (118-137 MHz) is AM only; AM will be used"))
        return msgs

    def process_mmap(self):  # type: ignore[override]
        """Parse CHIRP's memory map into a :class:`RadioImage`.

        Also upgrades images saved by earlier driver versions:

        * full size without ``rt950_layout`` metadata, or with a version
          below ``_LAYOUT_VERSION``: zone-name bytes are replaced by 0xFF and
          not written;
        * without zone-name segment: 0xFF zone names are appended;
        * old 960-slot image: the missing 0x7800-0x7FFF range is inserted as
          empty, so channels 961-990 show as empty.

        Finally it snapshots the APRS block and channels 961-990 so that
        :meth:`_write_options` can tell whether they changed.

        Returns:
            None: Nothing; the result is stored in ``self._image`` (``None``
            when there is no memory map or it is empty).

        Raises:
            RadioError: If the image cannot be parsed.
        """
        mmap_obj = getattr(self, '_mmap', None)
        if mmap_obj is None:
            self._image = None
            return
        if hasattr(mmap_obj, 'get_packed'):
            data = mmap_obj.get_packed()
        else:
            data = bytes(mmap_obj)
        if not data:
            self._image = None
            return
        meta = getattr(self, '_metadata', None) or {}
        self._zone_names_valid = (
            len(data) == _SEGMENT_LENGTH
            and meta.get('rt950_layout', 0) >= _LAYOUT_VERSION
        )
        self._legacy_960 = False
        if len(data) == _SEGMENT_LENGTH and not self._zone_names_valid:
            LOG.warning('RT-950 Pro image from an older driver version: zone '
                        'names not valid and will not be written. Read the '
                        'radio again to get them.')
            data = (bytes(data[:-ZONE_NAME_SEGMENT_BYTES])
                    + b'\xFF' * ZONE_NAME_SEGMENT_BYTES)
            self._mmap = memmap.MemoryMapBytes(data)
        if len(data) == _MEMSIZE_V1:
            LOG.warning('RT-950 Pro image without zone names; names not read')
            data = bytes(data) + b'\xFF' * ZONE_NAME_SEGMENT_BYTES
            self._mmap = memmap.MemoryMapBytes(data)
        elif len(data) == _LEGACY_MEMSIZE:
            self._legacy_960 = True
            # Image saved by the old 960-slot driver: insert the missing
            # 0x7800-0x7FFF range as empty (0xFF) so offsets line up again.
            LOG.warning(
                'Legacy RT-950 Pro image (%d bytes): channels 961-990 were '
                'not read from the radio and are shown empty', len(data))
            data = (bytes(data[:LEGACY_CHANNEL_SECTION_BYTES])
                    + b'\xFF' * (CHANNEL_SECTION_BYTES -
                                 LEGACY_CHANNEL_SECTION_BYTES)
                    + bytes(data[LEGACY_CHANNEL_SECTION_BYTES:])
                    + b'\xFF' * ZONE_NAME_SEGMENT_BYTES)
            self._mmap = memmap.MemoryMapBytes(data)
        try:
            self._image = RadioImage.from_bytes(data)
        except ValueError as exc:
            raise errors.RadioError(
                f'Failed to parse memory map: {exc}') from exc
        self._memory_cache.clear()
        self._parse_memobj()
        self._log_channel_extra()
        try:
            payload = _build_clone_payload(self._image)
            self._aprs_original = self._aprs_bytes(payload)
            self._high_channels_original = bytes(
                payload[LEGACY_CHANNEL_SECTION_BYTES:0x7C00])
        # Without these snapshots the write simply skips APRS and channels
        # 961-990 (the safe default), so any failure here is non-fatal.
        except Exception:  # pylint: disable=broad-exception-caught
            self._aprs_original = None
            self._high_channels_original = None

    def _parse_memobj(self) -> None:
        """Build the raw bitwise view for CHIRP's Browser tab (never fatal)."""
        try:
            self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)
        # Developer view only; never fatal.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.debug('Could not build raw memory view: %s', exc)
            self._memobj = None

    def _log_channel_extra(self) -> None:
        """Log printable text found after the last channel record.

        Diagnostic aid from the search for the zone-name location (now known
        to be 0xC000); it logs runs of three or more printable ASCII bytes in
        0x7BC0-0x7FFF.
        """
        if self._image is None:
            return
        extra = self._image.channel_extra
        run = bytearray()
        start = 0
        for idx, byte in enumerate(extra + b'\x00'):
            if 0x20 <= byte < 0x7F:
                if not run:
                    start = idx
                run.append(byte)
                continue
            if len(run) >= 3:
                LOG.info('Text at 0x%04X: %r', CHANNEL_DATA_BYTES + start,
                         run.decode('ascii'))
            run = bytearray()

    def _refresh_mmap(self) -> None:
        """Copy edits held in the :class:`RadioImage` into CHIRP's memory map.

        CHIRP saves that memory map (:meth:`save_mmap`); :meth:`sync_out`
        uploads straight from the image.
        """
        if self._image is None:
            return
        self._mmap = memmap.MemoryMapBytes(_build_clone_payload(self._image))
        self._parse_memobj()

    def get_mmap(self):  # type: ignore[override]
        """Return the memory map, refreshed from the current image.

        Returns:
            memmap.MemoryMapBytes: ``self._mmap``, rebuilt from the image when
            one is loaded.

        Raises:
            ValueError: If the image cannot be serialised.
        """
        self._refresh_mmap()
        return self._mmap

    def save_mmap(self, filename):  # type: ignore[override]
        """Refresh the memory map from the image, then save it as CHIRP does.

        Args:
            filename: Destination ``.img`` file.

        Returns:
            None: CHIRP's ``CloneModeRadio.save_mmap`` returns nothing; the
            ``return`` only passes that through.

        Raises:
            ValueError: If the image cannot be serialised.
            Exception: ``"File Access Error"`` from CHIRP on an ``IOError``.
        """
        self._refresh_mmap()
        # pylint cannot see save_mmap on the stand-in base class.
        return super().save_mmap(filename)  # pylint: disable=no-member

    def _aprs_bytes(self, payload: bytes) -> bytes:
        """Return the APRS block (segment 6) from a clone payload.

        Args:
            payload: Clone payload in ``DEFAULT_SEGMENTS`` order.

        Returns:
            bytes: The ``APRS_SEGMENT_BYTES`` (128) bytes of the APRS block.
        """
        start = sum(seg.length for seg in DEFAULT_SEGMENTS[:6])
        return bytes(payload[start: start + DEFAULT_SEGMENTS[6].length])

    def _write_options(self) -> dict:
        """Decide which optional parts of the image to write.

        * APRS is written only when its bytes changed since the read. The
          APRS commit is slow and an old write command (0x55) was never
          acknowledged, so it is skipped whenever possible.
        * 0x7800-0x7BFF holds channels 961-990 on firmware with 10x99
          zones, but NeonPlug reports calibration-like data there on other
          units. It is written only when one of channels 961-990 changed,
          and never for an image from the old 960-slot driver.
        * Zone names are written only when they were read from 0xC000.

        Returns:
            dict: Keyword arguments for :func:`_build_write_plan`
            (``write_zone_names``, ``channel_bytes``, ``write_aprs``).
        """
        write_aprs = False
        channel_bytes = LEGACY_CHANNEL_SECTION_BYTES
        if self._image is not None:
            payload = _build_clone_payload(self._image)
            if getattr(self, '_aprs_original', None) is not None:
                write_aprs = self._aprs_bytes(payload) != self._aprs_original
            original_high = getattr(self, '_high_channels_original', None)
            if (
                original_high is not None
                and not getattr(self, '_legacy_960', False)
                and bytes(payload[LEGACY_CHANNEL_SECTION_BYTES:0x7C00])
                != original_high
            ):
                channel_bytes = 0x7C00
        return {
            'write_zone_names': getattr(self, '_zone_names_valid', False),
            'channel_bytes': channel_bytes,
            'write_aprs': write_aprs,
        }

    def _all_channels_mode(self) -> bool:
        """Return whether the image is set to *All CH Mode*.

        Reads the function setting ``divide_channel`` (byte 0x9026) of the
        loaded image. Only the value ``CHANNEL_DIVIDE_ALL`` (1) counts as
        All CH Mode; Zone CH Mode (0), a value that is not set (0xFF), an
        unknown value, a missing function block and no image at all give
        ``False``, i.e. the zone view.

        Returns:
            bool: ``True`` for All CH Mode, otherwise ``False``.
        """
        image = self._image
        function = getattr(image, 'function',
                           None) if image is not None else None
        if function is None:
            return False
        try:
            value = get_function_value(function, 'divide_channel')
        except KeyError:
            return False
        return value == CHANNEL_DIVIDE_ALL

    def get_sub_devices(self):  # type: ignore[override]
        """Return the zone sub-devices for the current *Channel Divide* mode.

        Zone CH Mode: one :class:`RT950ProZoneRadio` per zone (memory tabs
        1-10). All CH Mode: none, because the radio then has no zones to
        show; CHIRP uses this object itself (memories 1-990) as the only
        memory list.

        Returns:
            list[RT950ProZoneRadio]: Ten sub-devices, zone 1 first, or an
            empty list in All CH Mode.
        """
        if self._all_channels_mode():
            return []
        return [
            RT950ProZoneRadio(self, zone) for zone in range(1, ZONE_COUNT + 1)
        ]

    def sync_in(self):  # type: ignore[override]
        """Download the complete image from the radio.

        Reports progress per block through CHIRP's ``status_fn`` when
        available, then replaces ``self._metadata`` with
        ``{'rt950_layout': _LAYOUT_VERSION}`` and parses the image with
        :meth:`process_mmap` (which relies on that version).

        Raises:
            RadioError: If no port is open, the clone read fails, or the
                image cannot be parsed.
        """
        if self.pipe is None:
            raise errors.RadioError("Serial pipe not initialised")
        transport = CloneSerialTransport(self.pipe, logger=LOG)
        # Hook progress into CHIRP status if available
        status = None
        try:
            status = chirp_common.Status()
            status.msg = "Cloning from radio…"
            status.max = 0
        # Status is optional (absent from the stand-in); clone without it.
        except Exception:  # pylint: disable=broad-exception-caught
            status = None
        if status is not None and hasattr(self, "status_fn"):
            blocks_per_segment = [seg.length //
                                  READ_BLOCK for seg in DEFAULT_SEGMENTS]
            seg_labels = [
                "Channels",
                "VFO settings",
                "Function settings",
                "DTMF settings",
                "Modulation params",
                "Modulation names",
                "APRS settings",
                "Zone names",
            ]

            def _progress(done: int, total: int, phase: str) -> None:
                """Map a block count to a 'Reading ...' status message.

                Args:
                    done: Blocks transferred so far (1-based count).
                    total: Total number of blocks in the transfer.
                    phase: ``"read"`` or ``"write"``; selects the message verb.
                """
                try:
                    block_index = max(0, int(done) - 1)
                    seg_idx = 0
                    offset_blocks = block_index
                    for count in blocks_per_segment:
                        if offset_blocks < count:
                            break
                        offset_blocks -= count
                        seg_idx += 1
                    direction = "Reading" if phase == "read" else "Writing"
                    if seg_idx == 0:
                        per_block = max(1, READ_BLOCK // CHANNEL_SIZE)
                        start_ch = offset_blocks * per_block + 1
                        end_ch = min(start_ch + per_block - 1, CHANNEL_COUNT)
                        status.msg = (f"{direction} channels "
                                      f"{start_ch:03d}-{end_ch:03d}…")
                    else:
                        status.msg = f"{direction} {seg_labels[seg_idx]}…"
                    status.cur = done
                    status.max = total
                    self.status_fn(status)
                # Progress reporting must never break the clone.
                except Exception:  # pylint: disable=broad-exception-caught
                    pass
            transport.progress_cb = _progress
        try:
            raw = transport.read_clone()
        except Exception as exc:
            raise errors.RadioError(f'Clone read failed: {exc}') from exc
        self._mmap = memmap.MemoryMapBytes(raw)
        self._metadata = {'rt950_layout': _LAYOUT_VERSION}
        self.process_mmap()

    def sync_out(self):  # type: ignore[override]
        """Upload the image to the radio.

        The parts written are chosen by :meth:`_write_options` and ordered by
        ``_WRITE_PLAN``: channels (up to 0x77FF, or 0x7BFF when channels
        961-990 changed), settings blocks, zone names if valid, and APRS last
        and only if changed.

        Raises:
            RadioError: If no port or image is available or the write fails.
                A missing APRS acknowledgement gets its own message, because
                everything else was already written at that point.
            ValueError: If the image cannot be serialised (e.g. a DCS tone
                with polarity ``R``); raised before anything is sent.
        """
        if self.pipe is None:
            raise errors.RadioError("Serial pipe not initialised")
        if self._image is None:
            raise errors.RadioError("No image loaded")
        payload = _build_clone_payload(self._image)
        transport = CloneSerialTransport(self.pipe, logger=LOG)
        status = None
        try:
            status = chirp_common.Status()
            status.msg = "Cloning to radio…"
            status.max = 0
        # Status is optional (absent from the stand-in); clone without it.
        except Exception:  # pylint: disable=broad-exception-caught
            status = None
        if status is not None and hasattr(self, "status_fn"):
            all_labels = [
                "Channels",
                "VFO settings",
                "Function settings",
                "DTMF settings",
                "Modulation params",
                "Modulation names",
                "APRS settings",
                "Zone names",
            ]
            plan_segments, _ = _build_write_plan(
                payload, **self._write_options())
            blocks_per_segment = [seg.length //
                                  READ_BLOCK for seg in plan_segments]
            opts = self._write_options()
            seg_labels = [all_labels[index] for index, _ in _WRITE_PLAN
                          if (index != 7 or opts['write_zone_names'])
                          and (index != 6 or opts['write_aprs'])]

            def _progress(done: int, total: int, phase: str) -> None:
                """Map a block count to a 'Writing ...' status message.

                Args:
                    done: Blocks transferred so far (1-based count).
                    total: Total number of blocks in the transfer.
                    phase: Transfer phase from the transport; unused.
                """
                del phase  # always "write" here
                try:
                    block_index = max(0, int(done) - 1)
                    seg_idx = 0
                    offset_blocks = block_index
                    for count in blocks_per_segment:
                        if offset_blocks < count:
                            break
                        offset_blocks -= count
                        seg_idx += 1
                    if seg_idx == 0:
                        per_block = max(1, READ_BLOCK // CHANNEL_SIZE)
                        start_ch = offset_blocks * per_block + 1
                        end_ch = min(start_ch + per_block - 1, CHANNEL_COUNT)
                        status.msg = (
                            f"Writing channels {start_ch:03d}-{end_ch:03d}…"
                        )
                    else:
                        status.msg = f"Writing {seg_labels[seg_idx]}…"
                    status.cur = done
                    status.max = total
                    self.status_fn(status)
                # Progress reporting must never break the clone.
                except Exception:  # pylint: disable=broad-exception-caught
                    pass
            transport.progress_cb = _progress
        try:
            write_segments, write_data = _build_write_plan(
                payload, **self._write_options())
            transport.write_clone(write_data, segments=write_segments)
        # Any failure is reported to the user as a RadioError.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if 'cmd 0x58' in str(exc):
                raise errors.RadioError(
                    'All channels, settings and zone names were written, '
                    'but the radio did not acknowledge the APRS block '
                    '(cmd 0x58); APRS changes may NOT be saved. Power-cycle '
                    'the radio and read back.'
                ) from exc
            raise errors.RadioError(f'Clone write failed: {exc}') from exc
        self._mmap = memmap.MemoryMapBytes(payload)
        self._parse_memobj()
    # ------------------------------------------------------------------
    # Settings integration
    # ------------------------------------------------------------------

    def get_settings(self):  # type: ignore[override]
        """Build the settings tree shown in CHIRP's *Settings* tab.

        Returns:
            RadioSettings: VFO, modulation, function, APRS, DTMF and zone-name
            groups (sections absent from the image are skipped).

        Raises:
            RadioError: If CHIRP is not available or no image is loaded.
        """
        _require_chirp("get_settings")
        image = self._require_image()
        groups = []
        if getattr(image, 'vfo', None):
            groups.append(_build_vfo_group(image.vfo))
        if getattr(image, 'modulation', None) is not None:
            groups.append(_build_modulation_group(image.modulation))
        if getattr(image, 'function', None) is not None:
            groups.append(_build_function_group(image.function))
        if getattr(image, 'aprs', None) is not None:
            groups.append(_build_aprs_group(image.aprs))
        if getattr(image, 'dtmf', None) is not None:
            groups.append(_build_dtmf_group(image.dtmf))
        groups.append(_build_zone_group(image))
        if not groups:
            return RadioSettings()
        return RadioSettings(*groups)

    def set_settings(self, settings):  # type: ignore[override]
        """Apply edited settings to the image.

        CHIRP passes the whole tree on every apply. The apply callback runs
        only for settings whose value was changed (CHIRP's
        ``RadioSetting.changed()``; without it, as with the stand-in classes,
        every callback runs). The callbacks write into the
        :class:`RadioImage`. Then clears the memory cache.

        Args:
            settings: The tree returned by :meth:`get_settings`, edited.

        Raises:
            RadioError: If no image is loaded, the container is unexpected or a
                callback rejects a value.
            ValueError: For an invalid modulation-memory frequency.
        """
        self._require_image()
        if not isinstance(settings, RadioSettings):
            raise errors.RadioError('Unexpected settings container')
        walker = getattr(settings, 'walk', None)
        if walker is None:
            raise errors.RadioError('Settings container missing walk()')
        for element in walker():
            if not (
                isinstance(element, RadioSetting)
                and element.has_apply_callback()
            ):
                continue
            # CHIRP marks a value as changed once the user edits it; unchanged
            # settings are skipped, so a value the driver cannot show exactly
            # (e.g. "not set", 0xFF) is never rewritten as a default.
            changed = getattr(element, 'changed', None)
            if changed is not None and not changed():
                continue
            element.run_apply_callback()
        self._memory_cache.clear()
    # ------------------------------------------------------------------
    # Memory translation helpers
    # ------------------------------------------------------------------

    def _require_image(self) -> RadioImage:
        """Return the loaded image.

        Returns:
            RadioImage: The parsed clone image.

        Raises:
            RadioError: If no image is loaded.
        """
        if self._image is None:
            raise errors.RadioError("Memory image not loaded")
        return self._image

    def get_memory(self, number: int):  # type: ignore[override]
        """Return memory ``number`` (1-990) as a CHIRP ``Memory``.

        Results are cached until the memory or the settings change.

        Args:
            number: Memory number, 1-990 (slot ``number - 1``).

        Returns:
            chirp_common.Memory: The memory, from the cache when available.

        Raises:
            RadioError: If CHIRP is not available, no image is loaded or
                ``number`` is out of range.
        """
        _require_chirp("get_memory")
        image = self._require_image()
        if not 1 <= number <= len(image.channels):
            raise errors.RadioError(f"Memory index {number} out of range")
        if number in self._memory_cache:
            return self._memory_cache[number]
        channel = image.channels[number - 1]
        mem = self._channel_to_memory(number, channel)
        self._memory_cache[number] = mem
        return mem

    def set_memory(self, mem):  # type: ignore[override]
        """Store a CHIRP ``Memory`` in the image.

        The sanitised result is cached and returned by later
        :meth:`get_memory` calls. ``mem`` is not modified, so CHIRP's
        ``FrozenMemory`` can be passed directly.

        Args:
            mem: The CHIRP ``Memory`` to store; ``mem.number`` is 1-990.

        Raises:
            RadioError: If CHIRP is not available, no image is loaded or the
                number is out of range.
        """
        _require_chirp("set_memory")
        image = self._require_image()
        if not 1 <= mem.number <= len(image.channels):
            raise errors.RadioError(f"Memory index {mem.number} out of range")
        channel = image.channels[mem.number - 1]
        self._apply_memory_to_channel(mem, channel)
        # The cache holds the sanitised version that get_memory() returns
        # from now on.
        sanitized = self._channel_to_memory(mem.number, channel)
        self._memory_cache[mem.number] = sanitized
    # ------------------------------------------------------------------
    # Conversion routines
    # ------------------------------------------------------------------

    def _channel_to_memory(self, number: int, channel: ChannelRecord):
        """Convert a channel record into a CHIRP ``Memory``.

        Mode is ``AM`` for AM channels, otherwise ``NFM`` or ``FM`` from the
        bandwidth; skip is ``S`` when the channel is not in the scan list.
        Trailing spaces of the name are removed, leading spaces are kept,
        matching CHIRP's test comparison ``filter_name(name).rstrip()``.

        Args:
            number: CHIRP memory number.
            channel: The channel record.

        Returns:
            chirp_common.Memory: The memory (``empty`` if ``rx_hz`` is
            ``None``).
        """
        mem = chirp_common.Memory()
        mem.number = number
        if channel.rx_hz is None:
            mem.empty = True
            return mem
        mem.freq = channel.rx_hz
        mem.empty = False
        mem.name = (channel.name or "").rstrip()
        self._apply_offset(mem, channel)
        self._apply_tones(mem, channel)
        if channel.rx_modulation is Modulation.AM:
            mem.mode = "AM"
        else:
            mem.mode = "NFM" if channel.bandwidth is Bandwidth.NARROW else "FM"
        mem.power = _POWER_ENUM_TO_CHIRP.get(
            channel.power, _CHIRP_POWER_LEVELS[0])
        mem.skip = "" if channel.scan_add else "S"
        mem.extra = _build_memory_extra(channel)
        return mem

    def _apply_offset(self, mem, channel: ChannelRecord) -> None:
        """Derive CHIRP duplex and offset from the RX and TX frequencies.

        Equal or missing TX gives simplex. When RX and TX lie in different
        bands of ``VALID_BANDS`` (CHIRP's ``chirp_common.is_split``) the
        result is ``split`` with the TX frequency as offset, e.g. RX 145.5 /
        TX 435.0 MHz. Otherwise ``+`` or ``-`` with the difference as
        offset, e.g. RX 145.6 / TX 145.0 MHz gives ``-`` 600 kHz.

        Args:
            mem: The CHIRP ``Memory`` to update (``duplex``, ``offset`` in Hz).
            channel: The channel record providing ``rx_hz`` and ``tx_hz``.
        """
        if channel.tx_hz is None or channel.tx_hz == channel.rx_hz:
            mem.duplex = ""
            mem.offset = 0
            return
        if chirp_common.is_split(VALID_BANDS, channel.rx_hz, channel.tx_hz):
            mem.duplex = "split"
            mem.offset = channel.tx_hz
            return
        diff = channel.tx_hz - (channel.rx_hz or 0)
        mem.duplex = "+" if diff > 0 else "-"
        mem.offset = abs(diff)

    def _apply_tones(self, mem, channel: ChannelRecord) -> None:
        """Translate the channel's TX/RX tones into CHIRP tone fields.

        Uses CHIRP's ``chirp_common.split_tone_decode``: no tone gives ``""``,
        TX CTCSS only ``Tone``, equal TX/RX CTCSS ``TSQL``, equal TX/RX DCS
        code ``DTCS``, and every other combination ``Cross`` with the
        matching ``cross_mode`` (e.g. ``"->Tone"`` for an RX-only tone). The
        radio's inverted DCS polarity ``I`` is given to CHIRP as ``R``. DCS
        fields default to a valid code (023) when unused, because CHIRP's CSV
        export validates them.

        Args:
            mem: The CHIRP ``Memory`` to update (``tmode``, ``cross_mode``,
                tones, DCS fields).
            channel: The channel record providing ``tx_tone`` and ``rx_tone``.
        """
        # CHIRP's CSV exporter validates DtcsCode/RxDtcsCode even when
        # tmode is not DTCS. Use a valid default (e.g. 023) instead of 000
        # to avoid exporter errors.
        default_dcs = chirp_common.DTCS_CODES[0]
        mem.dtcs = default_dcs
        mem.rx_dtcs = default_dcs
        mem.dtcs_polarity = "NN"
        mem.tmode = ""
        chirp_common.split_tone_decode(
            mem,
            _tone_to_chirp(channel.tx_tone),
            _tone_to_chirp(channel.rx_tone),
        )

    def _apply_memory_to_channel(self, mem, channel: ChannelRecord) -> None:
        """Copy a CHIRP ``Memory`` into a channel record.

        An empty memory clears ``rx_hz``, ``tx_hz`` and ``name`` only.
        Otherwise frequencies, name, tones, mode, power (unchanged if the
        label is unknown) and skip are copied. Band rules: 118-137 MHz is
        forced to AM, wide, with ``tx_enabled`` cleared; 18-64 MHz is forced
        to FM. ``tx_enabled`` is never set back to True. Learn-FHSS and the
        FHSS code are cleared. Scrambler (0-8) and encryption (0-3) come from
        the memory's extras; missing or out-of-range values become 0.

        Args:
            mem: The CHIRP memory.
            channel: The record to update in place.
        """
        if getattr(mem, "empty", False):
            channel.rx_hz = None
            channel.tx_hz = None
            channel.name = ""
            return
        channel.rx_hz = mem.freq
        if mem.duplex == "+":
            channel.tx_hz = mem.freq + mem.offset
        elif mem.duplex == "-":
            channel.tx_hz = mem.freq - mem.offset
        elif mem.duplex == "split":
            channel.tx_hz = mem.offset
        else:
            channel.tx_hz = mem.freq
        channel.name = (mem.name or "").rstrip()
        self._update_tones_from_memory(mem, channel)

        extras = _extract_memory_extra(mem)
        scrambler_raw = extras.get(
            'scrambler', getattr(mem, '_rt950_scrambler', None))
        encryption_raw = extras.get(
            'encryption', getattr(mem, '_rt950_encryption', None))
        try:
            # None raises TypeError, handled below.
            channel.scrambler = int(scrambler_raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            channel.scrambler = 0
        if channel.scrambler < 0 or channel.scrambler > 8:
            channel.scrambler = 0
        try:
            # None raises TypeError, handled below.
            channel.encryption = int(
                encryption_raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            channel.encryption = 0
        if channel.encryption not in (0, 1, 2, 3):
            channel.encryption = 0
        channel.learn_fhss = False
        channel.fhss_code = None

        mode = (mem.mode or "").upper()
        if mode not in {"AM", "FM", "NFM"}:
            mode = "AM" if channel.rx_modulation is Modulation.AM else "FM"

        # Band-specific constraints
        freq = channel.rx_hz or 0
        in_airband = 118_000_000 <= freq <= 137_000_000
        in_low_hf = 18_000_000 <= freq <= 64_000_000

        if in_airband:
            # Airband: AM only, TX disabled
            channel.rx_modulation = Modulation.AM
            channel.bandwidth = Bandwidth.WIDE
            channel.tx_enabled = False
        elif in_low_hf:
            # Low HF: FM only
            channel.rx_modulation = Modulation.FM
            channel.bandwidth = (
                Bandwidth.NARROW if mode == "NFM" else Bandwidth.WIDE
            )
        else:
            # Default behavior for VHF/UHF
            if mode == "AM":
                channel.rx_modulation = Modulation.AM
                channel.bandwidth = Bandwidth.WIDE
            else:
                channel.rx_modulation = Modulation.FM
                channel.bandwidth = (
                    Bandwidth.NARROW if mode == "NFM" else Bandwidth.WIDE
                )
        if isinstance(mem.power, chirp_common.PowerLevel):
            key = str(mem.power).upper()
        elif isinstance(mem.power, str) and mem.power:
            key = mem.power.upper()
        else:
            key = None
        if key and key in _POWER_LABEL_TO_ENUM:
            channel.power = _POWER_LABEL_TO_ENUM[key]
        channel.scan_add = mem.skip != "S"

    def _update_tones_from_memory(self, mem, channel: ChannelRecord) -> None:
        """Translate CHIRP tone fields into the channel's TX/RX tones.

        Uses CHIRP's ``chirp_common.split_tone_encode``, so every tone mode
        including ``Cross`` is honoured (``TSQL`` uses ``ctone`` for TX and
        RX, as in CHIRP). CHIRP's reverse polarity ``R`` is stored as the
        radio's ``I``. A DCS code of 0 is stored as no tone. ``mem`` is not
        modified.

        Args:
            mem: The CHIRP ``Memory`` to read.
            channel: The channel record whose ``tx_tone``/``rx_tone`` are
                replaced.
        """
        tx_spec, rx_spec = chirp_common.split_tone_encode(mem)
        channel.tx_tone = _tone_from_chirp(*tx_spec)
        channel.rx_tone = _tone_from_chirp(*rx_spec)


@directory.register
class RT950ProDriver(RT950ProRadio):  # pylint: disable=too-many-ancestors
    """The class registered in CHIRP's driver directory.

    :class:`RT950ProRadio` itself is not registered. The zone sub-devices
    (:class:`RT950ProZoneRadio`) derive from this class, so CHIRP can find
    their registered parent (``directory.registered_class``).
    """


class RT950ProZoneRadio(RT950ProDriver):  # pylint: disable=too-many-ancestors
    """One zone of the radio, shown by CHIRP as its own memory tab.

    Memory *n* (1-99) in zone *z* is channel ``(z - 1) * 99 + n`` of the
    parent radio. All data lives in the parent's :class:`RadioImage`; this
    object only maps memory numbers and delegates everything else.
    """

    # Deliberately no super().__init__(): there is no pipe or file here.
    def __init__(  # pylint: disable=super-init-not-called
            self, parent: "RT950ProRadio", zone: int) -> None:
        """Create the sub-device for one zone.

        Args:
            parent: The radio that owns the image.
            zone: Zone number, 1-10.
        """
        self._parent = parent
        """The radio that owns the image and does all reading and writing."""
        self._zone = zone
        """Zone number, 1-10."""
        self._first = (zone - 1) * ZONE_SIZE
        """Offset added to a zone memory number (1-99) to get the parent's
        memory number: ``(zone - 1) * 99``."""
        self.VARIANT = _zone_label(  # pylint: disable=invalid-name
            parent._image, zone)
        """Tab title suffix shown by CHIRP (``"1 VHF-LOCAL"``, or ``"Zone 1"``
        when unnamed); fixed when the sub-device is created."""
        # The attributes below are normally set by CHIRP's constructor,
        # which is deliberately not called (see above).
        self.pipe = None
        """No serial port of its own (CHIRP attribute); the parent talks to
        the radio."""
        self._mmap = None
        """No memory map of its own (CHIRP attribute); see :meth:`get_mmap`."""
        self._memobj = None
        """No raw memory view of its own (CHIRP attribute)."""
        self._metadata = {}
        """Empty metadata (CHIRP attribute); CHIRP replaces it with the
        parent's ``_metadata[VARIANT]`` via ``link_device_metadata``."""
        self._memory_cache = parent._memory_cache
        """The parent's memory cache, shared so both views stay in step."""
        self.errors = []
        """Error list that CHIRP expects on every radio object (CHIRP
        attribute)."""

    @property
    def _image(self):  # type: ignore[override]
        """Return the parent's image; this sub-device has none of its own."""
        return self._parent._image

    @_image.setter
    def _image(self, value):
        """Ignore assignments; the image is owned by the parent radio.

        Args:
            value: Assigned value; discarded.
        """
        del value

    def get_features(self):  # type: ignore[override]
        """Return the parent's features limited to one zone (memories 1-99).

        Returns:
            chirp_common.RadioFeatures: The parent's features with memory
            bounds 1-99 and no sub-devices (static or dynamic) or settings.

        Raises:
            RadioError: If CHIRP is not available.
        """
        rf = super().get_features()
        rf.memory_bounds = (1, ZONE_SIZE)
        rf.has_sub_devices = False
        if hasattr(rf, 'has_dynamic_subdevices'):
            rf.has_dynamic_subdevices = False
        rf.has_settings = False
        return rf

    def get_sub_devices(self):  # type: ignore[override]
        """Return no sub-devices; a zone has no zones of its own.

        Returns:
            list: An empty list.
        """
        return []

    def get_memory(self, number: int):  # type: ignore[override]
        """Return memory ``number`` (1-99) of this zone.

        Args:
            number: Memory number within the zone, 1-99.

        Returns:
            chirp_common.Memory: A copy of the parent's memory, renumbered to
            ``number``.

        Raises:
            RadioError: If CHIRP is not available, ``number`` is out of range
                or no image is loaded.
        """
        _require_chirp("get_memory")
        if not 1 <= number <= ZONE_SIZE:
            raise errors.RadioError(
                f"Memory {number} out of range 1-{ZONE_SIZE}")
        mem = self._parent.get_memory(self._first + number).dupe()
        mem.number = number
        return mem

    def set_memory(self, mem):  # type: ignore[override]
        """Store ``mem`` (numbered 1-99) in this zone via the parent.

        Args:
            mem: The CHIRP ``Memory`` to store; it is copied, not modified.

        Raises:
            RadioError: If CHIRP is not available, the number is out of range
                or no image is loaded.
        """
        _require_chirp("set_memory")
        if not 1 <= mem.number <= ZONE_SIZE:
            raise errors.RadioError(
                f"Memory {mem.number} out of range 1-{ZONE_SIZE}")
        # CHIRP passes a frozen Memory: never modify it, work on a copy.
        glob = mem.dupe()
        glob.number = self._first + mem.number
        self._parent.set_memory(glob)

    def get_mmap(self):  # type: ignore[override]
        """Return the parent's memory map.

        Returns:
            memmap.MemoryMapBytes: The result of the parent's :meth:`get_mmap`.
        """
        return self._parent.get_mmap()

    def save_mmap(self, filename):  # type: ignore[override]
        """Save the parent's image.

        Args:
            filename: Destination ``.img`` file.

        Returns:
            None: The parent's :meth:`save_mmap` returns nothing.
        """
        return self._parent.save_mmap(filename)


DRIVER_CLASS = RT950ProDriver  # pylint: disable=invalid-name
"""Entry point used by loaders that look for a ``DRIVER_CLASS`` name."""
