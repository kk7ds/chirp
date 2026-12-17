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

"""CHIRP driver for the Rocky Talkie 5W GMRS (FCC ID 2ATSN-RT5WV1).

Hardware / Protocol Notes (model tag "RLGE="):
  - Interface: Raw 3.3 V TTL UART (9600 8N1) on the USB-C D+/D- pins
    (no built-in USB bridge; requires an external 3.3 V USB-to-UART adapter
    with D+ -> RX, D- -> TX, GND -> GND, VBUS disconnected).
  - Protocol (iRadio family, 8-bit additive checksum):
      * Enter Programming Mode: 50 30 05 10 95 -> 0x06 ACK
      * Read 16-byte block:     52 <hi> <lo> <cs8> -> 52 <hi> <lo> <16B> <cs8>
      * Write 16-byte block:    57 <hi> <lo> <16B> <cs8> -> 0x06 ACK
      * Exit / Commit to Flash: 50 30 05 EE 73 -> commits SRAM buffer to
        non-volatile Flash and soft-reboots the radio.
  - Memory Safety Boundaries:
      * 0x0000-0x009F: Header ("RLGE=") & factory RF calibration (NEVER WRITE).
      * 0x00A0-0x00AF: Radio settings struct (R/W).
      * 0x00B0-0x020F: GMRS Simplex Channels 1-22 (R/W).
      * 0x07C0-0x083F: GMRS Repeater Channels 15R-22R (R/W).
      * 0x08D0-0x08DF: 10-point lookup table (READ-ONLY).
      * >= 0x08E0:     Live ARM Cortex-M SRAM (NEVER READ OR WRITE).
  - Note: Holding both Vol + and Vol - while powering on enters "UP" mode
    (a 38400 8N1 firmware-update bootloader where 0x52 reads are disabled);
    this mode is NOT used by CHIRP.
"""

import logging

from chirp import bandplan_na, bitwise, chirp_common, directory
from chirp import errors, kenwood_tone, memmap
from chirp.drivers import iradio_common
from chirp.settings import MemSetting, RadioSettingGroup, RadioSettings
from chirp.settings import RadioSettingValueBoolean
from chirp.settings import RadioSettingValueInteger
from chirp.settings import RadioSettingValueList
from chirp.settings import RadioSettingValueMap

LOG = logging.getLogger(__name__)

MODEL_TAG = b"RLGE="

MEM_FORMAT = """
struct channel {
  ul32 rxfreq;
  ul16 rxtone;
  ul32 txfreq;
  ul16 txtone;
  u8 unknown_c7:1,
     low_power:1,
     unknown_c5:1,
     is_repeater:1,
     unknown_c3_c2:2,
     wideband:1,
     unknown_c0:1;
  u8 dualwatch;
  u8 pad[2];
};

struct {
  u8 magic;
  ul16 band_lo_mhz;
  ul16 band_hi_mhz;
  u8 unknown_05[19];
  char model_tag[5];
  u8 unknown_1d[3];
} header;

#seekto 0x00A0;
struct {
  u8 magic;
  u8 unknown_a1_hi:2,
     tx_beep:1,
     unknown_a1_b4:1,
     unknown_a1_b3:1,
     key_lock:1,
     repeater_en:1,
     unknown_a1_b0:1;
  u8 wx_alert:1,
     unknown_a2:7;
  u8 squelch_hi:4,
     volume:4;
  u8 unknown_a4[7];
  u8 active_channel;
  u8 wx_channel;
  u8 unknown_ad[2];
  u8 auto_shutoff;
} settings;

struct channel channels[22];

#seekto 0x07C0;
struct channel repeaters[8];
"""

POWER_LEVELS = [
    chirp_common.PowerLevel("High", watts=5.00),
    chirp_common.PowerLevel("Low", watts=0.50)]

GMRS_FIXED_FREQS = bandplan_na.ALL_GMRS_FREQS + bandplan_na.GMRS_HIRPT

DUALWATCH_LIST = ["Off"] + ["CH %i" % i for i in range(1, 23)]

ACTIVE_CH_MAP = (
    [("CH %i" % i, i - 1) for i in range(1, 23)] +
    [("%iR" % i, 0x71 + i - 15) for i in range(15, 23)])

WX_CHANNELS = [
    "WX 1 (162.550 MHz)",
    "WX 2 (162.400 MHz)",
    "WX 3 (162.475 MHz)",
    "WX 4 (162.425 MHz)",
    "WX 5 (162.450 MHz)",
    "WX 6 (162.500 MHz)",
    "WX 7 (162.525 MHz)",
    "WX 8 (161.650 MHz)",
    "WX 9 (161.775 MHz)",
    "WX 10 (161.750 MHz)",
    "WX 11 (162.000 MHz)"]


class RockyTalkieToneModel(kenwood_tone.KenwoodToneModel):
    def _get_tone_val(self, tone_val):
        # Clearing a tone from the front panel writes 0xF000 (factory
        # default is 0xFFFF).
        if (int(tone_val) & 0xF000) == 0xF000:
            return None, None
        return super()._get_tone_val(tone_val)


def _verify_live_identity(radio):
    """Read header blocks 0x0000 and 0x0010 to confirm a Rocky Talkie."""
    b0 = iradio_common.read_block(radio.pipe, 0x0000, radio.BLOCK_SIZE)
    b1 = iradio_common.read_block(radio.pipe, 0x0010, radio.BLOCK_SIZE)
    if b0[0] != 0x54 or b1[8:13] != MODEL_TAG:
        LOG.error("Radio identity mismatch: expected magic 0x54 and tag %r "
                  "(got magic=0x%02x tag=%r)",
                  MODEL_TAG, b0[0], b1[8:13])
        raise errors.RadioError(
            "Connected radio does not identify as a %s %s" %
            (radio.VENDOR, radio.MODEL))
    return b0, b1


def do_download(radio):
    """Read-only download of 0x0000-0x08E0 (without magic_exit reboot)."""
    LOG.debug("Starting %s %s download", radio.VENDOR, radio.MODEL)
    radio.pipe.timeout = 0.5

    # Read-only 0x52 block reads work without magic_enter/magic_exit; skipping
    # magic_exit avoids committing SRAM to Flash and soft-rebooting the radio.
    b0, b1 = _verify_live_identity(radio)

    status = chirp_common.Status()
    status.msg = "Cloning from radio"
    status.cur = 2 * radio.BLOCK_SIZE
    status.max = radio._memsize
    radio.status_fn(status)

    data = bytearray(b0)
    data.extend(b1)

    for addr in range(2 * radio.BLOCK_SIZE, radio._memsize, radio.BLOCK_SIZE):
        status.cur = addr + radio.BLOCK_SIZE
        radio.status_fn(status)
        data.extend(
            iradio_common.read_block(radio.pipe, addr, radio.BLOCK_SIZE))

    return memmap.MemoryMapBytes(bytes(data))


def do_upload(radio):
    """Upload settings & channel blocks only, skipping factory calibration."""
    LOG.debug("Starting %s %s upload", radio.VENDOR, radio.MODEL)
    radio.pipe.timeout = 0.5

    mmap = radio.get_mmap()
    if (len(mmap) < radio._memsize or
            mmap[0x0000:0x0001] != b"T" or
            mmap[0x0018:0x001D] != MODEL_TAG or
            mmap[0x00A0:0x00A1] != b"T"):
        raise errors.RadioError(
            "Image does not look like a valid %s %s memory image; "
            "refusing to upload." % (radio.VENDOR, radio.MODEL))

    # Hard guard: never write into calibration (<0x00A0) or LUT/SRAM (>0x08D0)
    for start_addr, end_addr in radio._ranges:
        if start_addr < 0x00A0 or end_addr > 0x08D0:
            LOG.error("Refusing to write unsafe range 0x%04x-0x%04x",
                      start_addr, end_addr)
            raise errors.RadioError("Refusing to write unsafe memory range")

    # Confirm the connected radio matches before entering programming mode or
    # writing any bytes.
    _verify_live_identity(radio)

    iradio_common.enter_programming_mode(
        radio.pipe, radio.magic_enter, radio.program_timeout)
    try:
        status = chirp_common.Status()
        status.msg = "Uploading to radio"
        total_blocks = sum(
            (end - start) // radio.BLOCK_SIZE for start, end in radio._ranges)
        status.max = total_blocks
        done = 0

        for start_addr, end_addr in radio._ranges:
            for addr in range(start_addr, end_addr, radio.BLOCK_SIZE):
                done += 1
                status.cur = done
                radio.status_fn(status)
                data = mmap[addr:addr + radio.BLOCK_SIZE]
                iradio_common.write_block(radio.pipe, addr, data)
    finally:
        # Commit SRAM shadow buffer (0x0000-0x08DF) to non-volatile Flash and
        # trigger soft reboot.
        iradio_common.exit_programming_mode(radio.pipe, radio.magic_exit)


@directory.register
class RockyTalkieRT5WV1Radio(chirp_common.CloneModeRadio):
    """Rocky Talkie 5W GMRS (RT5WV1)."""
    VENDOR = "Rocky Talkie"
    MODEL = "RT5WV1"
    BAUD_RATE = 9600

    BLOCK_SIZE = 0x10
    _memsize = 0x08E0
    # Write ONLY settings (0x00A0-0x00AF), GMRS simplex CH 1-22
    # (0x00B0-0x020F), and GMRS repeaters 15R-22R (0x07C0-0x083F).
    # Factory RF calibration (0x0000-0x009F) and LUT (0x08D0-0x08DF) are
    # strictly untouched.
    _ranges = [
        (0x00A0, 0x0210),
        (0x07C0, 0x0840)]

    magic_enter = b"P0\x05\x10\x95"
    magic_exit = b"P0\x05\xEE\x73"
    program_timeout = 0.75

    _tone_model = RockyTalkieToneModel(
        dcs_base=0xD000, pol_mask=0x0000, tone_init=0xFFFF,
        tone_flag=0xC000, dcs_enc_base=8, tone_enc_base=10)

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_settings = True
        rf.has_bank = False
        rf.has_name = False
        rf.has_ctone = True
        rf.has_cross = True
        rf.has_rx_dtcs = True
        rf.has_dtcs_polarity = False
        rf.has_tuning_step = False
        rf.can_odd_split = False
        rf.memory_bounds = (1, 30)
        rf.valid_bands = [(462000000, 468000000)]
        rf.valid_modes = ["NFM", "FM"]
        rf.valid_duplexes = ["", "+"]
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_skips = []
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_cross_modes = [
            "Tone->Tone", "Tone->DTCS", "DTCS->Tone",
            "->Tone", "->DTCS", "DTCS->", "DTCS->DTCS"]
        rf.valid_dtcs_pols = ["NN"]
        rf.valid_tuning_steps = [5.0, 6.25, 12.5, 25.0]
        return rf

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.experimental = (
            "This driver for the Rocky Talkie RT5WV1 is experimental and "
            "has been tested on one radio. Please save an unedited backup "
            "CHIRP image (.img) of your first successful download before "
            "uploading any changes.")
        rp.info = (
            "Do not press PTT / transmit while the programming cable is "
            "connected.<br>"
            "Channels 1-22 are GMRS simplex; channels 23-30 are repeaters "
            "15R-22R (+5 MHz TX offset).")
        rp.pre_download = (
            "<ol>"
            "<li>Power the radio ON in Normal mode "
            "(do NOT enter UP mode).</li>"
            "<li>Connect your 3.3 V UART programming cable.</li>"
            "<li>Click OK to download (strictly read-only).</li>"
            "</ol>")
        rp.pre_upload = (
            "<ol>"
            "<li>Power the radio ON in Normal mode "
            "(do NOT enter UP mode).</li>"
            "<li>Connect your 3.3 V UART programming cable.</li>"
            "<li>Click OK to upload. The radio will commit settings to Flash "
            "and soft-reboot automatically.</li>"
            "<li>Power-cycle the radio manually if you plan to download or "
            "upload again.</li>"
            "</ol>")
        return rp

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def sync_in(self):
        try:
            self._mmap = do_download(self)
        except errors.RadioError:
            raise
        except Exception as exc:
            LOG.exception("Unexpected error during download")
            raise errors.RadioError(
                "Unexpected error communicating with radio: %s" % exc)
        self.process_mmap()

    def sync_out(self):
        try:
            do_upload(self)
        except errors.RadioError:
            raise
        except Exception as exc:
            LOG.exception("Unexpected error during upload")
            raise errors.RadioError(
                "Unexpected error communicating with radio: %s" % exc)

    def _get_channel_obj(self, number):
        if 1 <= number <= 22:
            return self._memobj.channels[number - 1]
        if 23 <= number <= 30:
            return self._memobj.repeaters[number - 23]
        raise errors.InvalidMemoryLocation(
            "Channel %r out of range (1-30)" % (number,))

    def get_raw_memory(self, number):
        return repr(self._get_channel_obj(number))

    def get_memory(self, number):
        _mem = self._get_channel_obj(number)
        mem = chirp_common.Memory()
        mem.number = number

        if (_mem.rxfreq.get_raw() == b"\xFF\xFF\xFF\xFF" or
                int(_mem.rxfreq) == 0):
            mem.empty = True
            return mem

        mem.freq = int(_mem.rxfreq) * 10
        txfreq = int(_mem.txfreq) * 10

        if txfreq > mem.freq:
            mem.duplex = "+"
            mem.offset = txfreq - mem.freq
        else:
            mem.duplex = ""
            mem.offset = 0

        is_frs_low = (8 <= number <= 14) or bool(_mem.low_power)
        mem.power = POWER_LEVELS[1 if is_frs_low else 0]
        mem.mode = "NFM" if is_frs_low else ("FM" if _mem.wideband else "NFM")

        self._tone_model.get_tone(_mem, mem)

        immutable = ["empty", "freq", "duplex", "offset", "power"]
        if is_frs_low:
            immutable.append("mode")
        mem.immutable = immutable

        dw_idx = int(_mem.dualwatch)
        if dw_idx < 0 or dw_idx >= len(DUALWATCH_LIST):
            dw_idx = 0

        mem.extra = RadioSettingGroup("Extra", "extra")
        rs_dw = MemSetting(
            "dualwatch", "Dual-Watch B Channel",
            RadioSettingValueList(DUALWATCH_LIST, current_index=dw_idx))
        rs_dw.set_doc(
            "Secondary channel monitored in A/B Dual-Watch mode when this "
            "channel is selected as Channel A (Off or CH 1-22).")
        mem.extra.append(rs_dw)

        return mem

    def set_memory(self, mem):
        _mem = self._get_channel_obj(mem.number)

        # Fixed GMRS channels cannot be deleted; enforce expected GMRS freq/tx
        expected_rx = GMRS_FIXED_FREQS[mem.number - 1]
        is_repeater = mem.number >= 23
        is_frs_low = 8 <= mem.number <= 14
        expected_tx = expected_rx + (5000000 if is_repeater else 0)

        _mem.rxfreq = expected_rx // 10
        _mem.txfreq = expected_tx // 10

        self._tone_model.set_tone(mem, _mem)

        _mem.low_power = 1 if is_frs_low else 0
        _mem.is_repeater = 1 if is_repeater else 0
        if is_frs_low:
            _mem.wideband = 0
        else:
            _mem.wideband = 1 if mem.mode == "FM" else 0

        _mem.pad[0] = 0xFF
        _mem.pad[1] = 0xFF

        for setting in mem.extra:
            if isinstance(setting, MemSetting):
                setting.apply_to_memobj(_mem)

    def get_settings(self):
        _settings = self._memobj.settings
        basic = RadioSettingGroup("basic", "Basic Settings")
        top = RadioSettings(basic)

        rs = MemSetting(
            "settings.tx_beep", "Transmit / Roger Beep",
            RadioSettingValueBoolean(bool(_settings.tx_beep)))
        rs.set_doc("Play a confirmation tone when releasing PTT.")
        basic.append(rs)

        rs = MemSetting(
            "settings.key_lock", "Channel / Key Lock",
            RadioSettingValueBoolean(bool(_settings.key_lock)))
        rs.set_doc("Lock front-panel channel and menu buttons.")
        basic.append(rs)

        rs = MemSetting(
            "settings.repeater_en", "Enable Repeater Channels (15R-22R)",
            RadioSettingValueBoolean(bool(_settings.repeater_en)))
        rs.set_doc(
            "Include GMRS repeater channels 15R-22R in channel rotation.")
        basic.append(rs)

        rs = MemSetting(
            "settings.wx_alert", "NOAA Weather Alerts",
            RadioSettingValueBoolean(bool(_settings.wx_alert)))
        rs.set_doc("Monitor NOAA weather alert tones.")
        basic.append(rs)

        vol = min(int(_settings.volume), 10)
        rs = MemSetting(
            "settings.volume", "Speaker Volume",
            RadioSettingValueInteger(0, 10, vol))
        rs.set_doc("Speaker audio volume level (0 = muted, 10 = maximum).")
        basic.append(rs)

        raw_ch = int(_settings.active_channel)
        valid_chs = [v for _, v in ACTIVE_CH_MAP]
        if raw_ch not in valid_chs:
            raw_ch = valid_chs[0]
        rs = MemSetting(
            "settings.active_channel", "Active Channel",
            RadioSettingValueMap(ACTIVE_CH_MAP, mem_val=raw_ch))
        rs.set_doc(
            "Currently selected active GMRS simplex or repeater channel.")
        basic.append(rs)

        wx_idx = int(_settings.wx_channel)
        if wx_idx >= len(WX_CHANNELS):
            wx_idx = 0
        rs = MemSetting(
            "settings.wx_channel", "NOAA Weather Channel",
            RadioSettingValueList(WX_CHANNELS, current_index=wx_idx))
        rs.set_doc("Selected NOAA weather radio channel (WX 1-11).")
        basic.append(rs)

        auto_on = int(_settings.auto_shutoff) or 0x01
        rs = MemSetting(
            "settings.auto_shutoff", "36-Hour Auto-Shutoff",
            RadioSettingValueBoolean(
                bool(int(_settings.auto_shutoff)), mem_vals=(0x00, auto_on)))
        rs.set_doc(
            "Automatically power off the radio after 36 hours of "
            "inactivity to preserve battery.")
        basic.append(rs)

        return top

    def set_settings(self, settings):
        settings.apply_to(self._memobj)
