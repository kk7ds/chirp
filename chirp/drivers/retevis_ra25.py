# Copyright 2025 Mike Iacovacci <ascendr@linuxmail.org>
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

"""CHIRP driver for the AnyTone AT-779UV / Radioddity DB20-G / Retevis RA25.

These three models share identical hardware and protocol; the AnyTone class is
the base implementation and the other two are thin subclasses that only differ
in VENDOR/MODEL. The radio is a 20W GMRS/commercial mobile with 500 memory
channels, dual VFOs, DTMF,
2-Tone and 5-Tone signaling, and Communication Notes.

Communication with the radio uses a simple framed serial protocol at
115200 baud:
  handshake:  host sends 'PROGRAM', radio replies 0x06 (ACK)
  identify:   host sends 0x02, radio replies a 16-byte model/version block
  read:       host sends 0x52 + 4-byte address, radio replies
              0x57 + addr + data + checksum
  write:      host sends 0x57 + 4-byte address + data + checksum, radio replies
              0x06
  end:        host sends 'END', radio replies 0x06

Last updated: 2026-12-23 UTC
Modifications to this driver were completed with assistance from Claude
(Anthropic).
"""

import logging
import math
import struct
import sys

from chirp import chirp_common, bitwise, memmap, errors, directory
from chirp.settings import (RadioSetting, RadioSettingGroup,
                            RadioSettingValueBoolean, RadioSettingValueInteger,
                            RadioSettingValueList, RadioSettingValueString,
                            RadioSettingValueMap, RadioSettings)
from chirp.settings import InvalidValueError


# 2Tone frequency limits accepted by the CPS (Hz)
_2T_MIN_HZ = 288.0
_2T_MAX_HZ = 3116.0


class _ToneFreqValue(RadioSettingValueString):
    """2Tone frequency text box that behaves like the CPS.

    A reset radio holds 0 in these fields and the CPS shows (and keeps) 0 until
    the first edit.  Here the loaded value is accepted as is, including 0.  Any
    value typed afterwards is a number clamped to 288.0-3116.0 Hz: lower values
    become 288.0 and higher values become 3116.0, and 0 cannot be entered
    again.  Only text that is not a number is refused, with a message that
    states the allowed range.
    """

    def __init__(self, current):
        self._initial = current
        super().__init__(1, 7, current, autopad=False,
                         charset="0123456789.")

    def set_value(self, value):
        text = str(value).strip()
        if text == self._initial:
            # value as loaded from the radio (may be the reset value 0.0)
            super().set_value(text)
            return
        try:
            hz = float(text)
        except ValueError:
            raise InvalidValueError(
                "%r is not a valid frequency. Enter a number between %.1f "
                "and %.1f Hz." % (text, _2T_MIN_HZ, _2T_MAX_HZ))
        hz = max(_2T_MIN_HZ, min(_2T_MAX_HZ, hz))
        super().set_value("%.1f" % hz)


LOG = logging.getLogger(__name__)

SERIAL_TIMEOUT = 2.0
ACK = b"\x06"

MEM_FORMAT = """
// #seekto 0x0000;
struct{
    char    model[8];
    lbcd      mode[1];
    char    ver[4];
    u8      ri_unk[2];
    u8      ack;
} radio_info;

struct{
    bbcd    freq[4];
    bbcd     tx_offset[4];
    u8      step;
    u8          unk_mem:1,
                nc:1,
                unk_mem2:2,
                compander:1,
                channel_width:1,
                reverse:1,
                tx_off:1;
    u8          unk_mem3:3,
                talkaround:1,
                txpower:2,
                duplex:2;
    u8      specdcs;
    ul16    scramhz;
    u16     decode;
    u16     encode;
    u8      scrambler;
    char    name[8];
    u8      busychannellockout;
    u8      tone_id;
    u8      sql_mode;
    u8      twotone_slot;   // 2Tone optional signaling slot index (0-31)
    u8      fivetone_slot;  // 5Tone optional signaling slot index (0-99)
} vfo[2];

struct{
    lbit      bitfield[256];
} chans_present[2];

struct{
    lbit      bitfield[256];
} chans_scanned[2];

struct {
    bbcd    freq[4];
    bbcd     tx_offset[4];
    u8      step;
    u8          unk_mem:1,
                nc:1,
                unk_mem2:2,
                compander:1,
                channel_width:1,
                reverse:1,
                tx_off:1;
    u8          unk_mem3:3,
                talkaround:1,
                txpower:2,
                duplex:2;
    u8      specdcs;
    ul16    scramhz;
    u16     decode;
    u16     encode;
    u8      scrambler;
    char    name[8];
    u8      busychannellockout;
    u8      tone_id;
    u8      sql_mode;
    u8      twotone_slot;   // 2Tone optional signaling slot index (0-31)
    u8      fivetone_slot;  // 5Tone optional signaling slot index (0-99)
} memory[504];

struct{
    u8      dispmode;
    u8      up_mode;
    u8      dn_mode;
    u8      unk_fsa;
    ul16    up_ch;
    ul16    dn_ch;
    u8      squelch;
    u8      scan_pause;
    u8      unk_fsd;
    u8      backlight;
    u8      unk_fse;
    u8      vicedisp;
    u8      unk_fsf[2];
    u8          beep:1,
                alarm_off:1,
                main:1,
                unk_fsg:4,
                moni_key:1;
    u8      unk_fs5;
    u8      tot;
    u8      unk_fs6[3];
    u8      dtmf_trans;
    u8      language;
    u8      tbst_freq;
    u8      vox_level;
    u8      vox_delay;
    u8      tail_elim_type;
    u8          unk_fs7:4,
                init_inhib:1,
                unk_fs8:2,
                setup_inhib:1;
    u8      unk_fs9;
    u8      dcs_tail_elim;
    u8      sql_tail_elim;
} func_settings;

struct{
    u8      m[16];
} dtmf_list[16];

struct{
    u8      interval_char;
    u8      group_code;
    u8      decoding;
    u8      pretime;
    u8      first_dig_tm;
    u8      autoreset_tm;
    u8      unk_dtmf;
    u8      self_id[3];
    u8      unk_dtmf1[3];
    u8      side_tone;
    u8      timelapse_enc;
    u8      pttid_pause;
} dtmf_menu;

// 0x2021000 — returns all-zeros even with 2Tone configured.
// The real twotone_menu is at 0x5011000 (see below).
struct{ u8 data[16]; } unk_2021;

struct{
    u8      id[16];
} dtmf_start;

struct{
    u8      id[16];
} dtmf_end;

// Candidate 2Tone blocks — gaps in the 0x20x1000 address family.
// 0x2051000 and 0x2061000 sit between dtmf_end and remote_stun.
// After programming 2Tone via CPS, look here for the known
// ATone (0x85 0x70 LE)
// or timing (0x05 0x06 0x07 0x03) signature.
struct{ u8 data[16]; } cand_2051;
struct{ u8 data[16]; } cand_2061;

struct{
    u8      bcd_id[7];
    u8      bcd_len;
    u8      rs_unk[8];
} remote_stun;

struct{
    u8      bcd_id[7];
    u8      bcd_len;
    u8      rk_unk[8];
} remote_kill;

// emergency_info at 0x3001000.
// ALL fields confirmed by trace analysis against CPS-reported
// values (2026-06):
//   Trace: 01 01 00 64 31 18 00 00 f3 01 ff 01 05 05 00 00
//   byte[0]    = emergency_alarm    (1=enabled)
//   byte[1]    = eni_type           (0=None 1=DTMF 2=5Tone)
//   byte[2]    = eni_id             (0-based: DTMF 0=M1..15=M16; 5Tone 0-99)
//   byte[3]    = alarm_time         (raw value)
//   byte[4]    = duration_tx        (raw value)
//   byte[5]    = duration_rx        (raw value)
//   byte[6]    = eni_send_select    (0=Assigned Channel 1=Selected Channel)
//   byte[7]    = unk_em
//   bytes[8-9] = emergency_ch       LE u16, 0-based
//   (499=ch.500; CPS shows 500 ✓)
//   byte[10]   = emergency_cycle    0=Continuous, 1-255 (CPS shows 255 ✓)
//   bytes[11-15]= unk_em3           purpose unknown
struct{
    u8      emergency_alarm;    // [0]
    u8      eni_type;           // [1]  0=None 1=DTMF 2=5Tone
    u8      eni_id;             // [2]  0-based (DTMF 0-15, 5Tone 0-99)
    u8      alarm_time;         // [3]
    u8      duration_tx;        // [4]
    u8      duration_rx;        // [5]
    u8      eni_send_select;    // [6]  0=Assigned 1=Selected
    u8      unk_em;             // [7]
    ul16    emergency_ch;  // [8-9] LE u16, 0-based (raw 499 = channel 500)
    u8      emergency_cycle;    // [10]  0=Continuous, 1-255
    u8      unk_em3[5];         // [11-15]
} emergency_info;

struct{
    u8      scanmode;
    u8      prio_chan;
    u8      revert_chan;
    u8      lookback_a;
    u8      lookback_b;
    u8      dropout_delay;
    u8      dwell;
    u8      unk_sm;
    u8      unused_sm[2];
    ul16    prio_ch1_num;
    ul16    prio_ch2_num;
    u8      unused_sm2[2];
} scan_menu;

struct{
    char    message[16];
} startup_display;

// Candidate/extension blocks after the confirmed emergency/scan/startup trio.
// Latest full probe matched the user's known Emergency values at 0x3001000:
//   01 01 07 64 32 19 00 00 00 01 64 01 05 05 00 00
struct{ u8 data[16]; } ext_3041;
struct{ u8 data[16]; } ext_3051;
struct{ u8 data[16]; } ext_3061;
struct{ u8 data[16]; } ext_3071;
struct{ u8 data[16]; } ext_3081;
struct{ u8 data[16]; } ext_3091;
struct{ u8 data[16]; } ext_30a1;

// 2Tone slot list — CONFIRMED at 0x5001000 (step=1, 32 slots × 16 bytes).
// FORMAT FULLY CONFIRMED by three-slot analysis against
// CPS-reported values (2026-06):
//
//   bytes[0-1] = tone1_period  LE u16 = round(2,250,000 / T1_Hz)
//                Hardware timer period count (clock ≈ 2.25 MHz DSP).
//                e.g. T1=2388.5 Hz → round(2250000/2388.5) = 942
//   bytes[2-3] = tone2_period  LE u16 = round(2,250,000 / T2_Hz)
//   bytes[4-5] = tone1_freq    LE u16 × 0.1 Hz  (the direct
//   frequency display value)
//                e.g. T1=2388.5 Hz → round(2388.5×10) = 23885
//   bytes[6-7] = tone2_freq    LE u16 × 0.1 Hz
//   bytes[8-14]= name  7-char space-padded ASCII
//   byte[15]   = 0x00 (null terminator / reserved)
//
//   On WRITE: must update BOTH period AND freq for each tone:
//     period = round(2250000 / freq_hz)   stored as LE u16 at
//     bytes[0-1] / [2-3]
//     freq   = round(freq_hz × 10)        stored as LE u16 at
//     bytes[4-5] / [6-7]
//
//   Empty slots use freq=2880 (288.0 Hz, the minimum) for both fields.
struct{
    ul16    tone1_period;    // bytes[0-1]: LE u16 = round(2250000 / T1_Hz)
    ul16    tone2_period;    // bytes[2-3]: LE u16 = round(2250000 / T2_Hz)
    ul16    tone1_freq;  // bytes[4-5]: LE u16 × 0.1 Hz ← USE THIS FOR DISPLAY
    ul16    tone2_freq;  // bytes[6-7]: LE u16 × 0.1 Hz ← USE THIS FOR DISPLAY
    char    name[7];         // bytes[8-14]: slot name, space-padded
    u8      null_end;        // byte[15]: null
} twotone_list[32];

// 2Tone global settings — CONFIRMED at 0x5011000 (16 bytes).
// Layout confirmed by diffing three serial traces:
//
//   CONFIRMED — byte POSITIONS (role-based, not A/B/C/D label-based):
//     byte[0]     = always 0x00 in all traces (call_format NOT stored here)
//     bytes[1-2]  = always 0x00 (reserved/padding)
//     bytes[3-4]  = inactive_freq_1   lower-alpha inactive
//     tone, LE u16 × 0.1 Hz
//                   A-B format → CTone;  C-D format → ATone
//     bytes[5-7]  = always 0x00 (reserved/padding)
//     bytes[8-9]  = inactive_freq_2   higher-alpha inactive
//     tone, LE u16 × 0.1 Hz
//                   A-B format → DTone;  C-D format → BTone
//     bytes[10-12]= DSP coefficients of first_decode_freq (confirmed by the
//                   2Tone_A capture; see _2tone_coeff).  C and
//                   D tones have none.
//     bytes[13-14]= first_decode_freq  first tone of decode
//     pair, LE u16 × 0.1 Hz
//                   A-B format → ATone;  C-D format → CTone
//     byte[15]    = first byte of btone_freq's coefficients (bytes[15:18])
//
//   STILL UNKNOWN — dedicated trace needed:
//     call_format   — not at byte[0]; storage location not found
//     second_decode_freq (BTone in A-B, DTone in C-D) — absent from this block
//     timing fields (1st/2nd/long_tone_dur, gap, auto_reset, side_tone,
//                    decode_response) — cannot isolate:
//                    bytes[0-7] always zero,
//                    bytes[10-12,15] frequency-dependent (likely DSP coeffs)
//
//   CPS .dat confirmed encodings (apply once radio positions are found):
//     decode freqs: LE u16 × 0.1 Hz
//     first_tone_dur/second_tone_dur/long_tone_dur: × 0.1 s
//     gap_time: × 100 ms;  auto_reset: raw × 0.1 s
//     side_tone: 0=off 1=on;  decode_response: 0=None 1=Beep Tone 2=+TX
struct{
    u8      unk_2tm_0;           // byte[0]:   always 0x00
    u8      unk_2tm_12[2];       // bytes[1-2]: always 0x00
    ul16    inactive_freq_1;     // bytes[3-4]: LE u16 × 0.1 Hz
    u8      unk_2tm_57[3];       // bytes[5-7]: always 0x00
    ul16    inactive_freq_2;     // bytes[8-9]: LE u16 × 0.1 Hz
    u8      unk_coeff_a[3];      // bytes[10-12]: freq-dependent
    ul16    first_decode_freq;   // bytes[13-14]: LE u16 × 0.1 Hz
    u8      unk_coeff_b;         // byte[15]: freq-dependent
} twotone_menu;

// 0x5011001-0x501100F — extra 2Tone menu blocks. In current traces these
// mirror 0x5011000, but keep them mapped so later non-mirrored firmware can
// be inspected without another MEM_FORMAT change.
struct{ u8 data[16]; } twotone_menu_ext[15];

// 0x5012000 full 32-byte read/write payload — CONFIRMED by CPS
// diff trace (2026-07).
//
// The radio returns a 38-byte frame to a READ of 0x5012000:
//   bytes[0-4]  = 57 05 01 20 00  (standard response header)
//   bytes[5-36] = 32 data bytes   (stored verbatim as twotone_timing below)
//   byte[37]    = frame checksum
//
// do_download now stores the full 32 payload bytes [5:37]:
//   [0:16]  = menu block — mirrors 0x5011000 block[0]
//   (decode-frequency config)
//   [16]    = separator byte (varies; 0x7D factory, 0x7F or other post-CPS)
//   [17]    = timing_prefix (0x7F factory; incremented by CPS on each change)
//   [18-19] = BTone LE u16 × 0.1 Hz
//   [20]    = decode_response  0=None 1=Beep Tone 2=Beep Tone+TX  CONFIRMED
//   [21]    = 1st_tone_dur  × 0.1s                                 CONFIRMED
//   [22]    = 2nd_tone_dur  × 0.1s                                 CONFIRMED
//   [23]    = long_tone_dur × 0.1s                                 CONFIRMED
//   [24]    = gap_time      × 100ms                                CONFIRMED
//   [25]    = auto_reset    × 0.1s                                 CONFIRMED
//   [26]    = side_tone     0=off 1=on                             CONFIRMED
//   [27]    = call_format   0=A-B … 11=D-C … 14=Long C            CONFIRMED
//   [28-30] = reserved 0x00
//   [31]    = frame checksum byte (preserved, not part of write payload)
//
// Upload: do_upload writes bytes[0:31] directly back to 0x5012000 — the same
// 32-byte block with only the user-changed timing fields updated in-place.
// The menu block [0:16], separator [16], prefix [17], and checksum [31] are
// all preserved write-through from the downloaded image.
//
// NOTE: bytes [15:18] (unk_coeff_b, separator, timing_prefix) are the three
// DSP coefficient bytes of btone_freq (confirmed by the 2Tone_B
// capture).  They
// are preserved as downloaded and only recomputed (approximately, see
// _2tone_coeff) when btone_freq is changed.
struct{
    // [0:16]  0x5011000 block[0] mirror (read-only in CHIRP)
    u8      menu_bytes[16];
    u8      separator;  // [16] state marker; preserved write-through
    u8      timing_prefix;  // [17] state counter; preserved write-through
    ul16    btone_freq;           // [18-19] LE u16 × 0.1 Hz
    u8      decode_response;      // [20]    0=None 1=Beep Tone 2=Beep Tone+TX
    u8      first_tone_dur;       // [21]    × 0.1s
    u8      second_tone_dur;      // [22]    × 0.1s
    u8      long_tone_dur;        // [23]    × 0.1s
    u8      gap_time;             // [24]    × 100ms
    u8      auto_reset;           // [25]    × 0.1s
    u8      side_tone;            // [26]    0=off 1=on
    u8      call_format;          // [27]    0=A-B … 11=D-C … 14=Long C
    u8      timing_reserved[3];   // [28-30] 0x00
    u8      timing_checksum;  // [31] frame checksum; preserved write-through
} twotone_timing;

// 0x5021000 companion — returns fefffe7f... with 2Tone programmed.
// Purpose unknown; may contain BTone or timing parameters.
struct{ u8 data[16]; } unk_5021;


// 5Tone PTT ID Starting/Ending records — CONFIRMED by serial traces (2026-06).
// BOT address: 0x02051000 (MEM_FORMAT field cand_2051 retained
//              for image compatibility)
// EOT address: 0x02061000 (MEM_FORMAT field cand_2061 retained
//              for image compatibility)
// Layout for both records (16 bytes):
//   byte[0]      = observed 0x00
//   byte[1]      = observed 0x00
//   byte[2]      = active payload length, in CPS-displayed nibbles/hex chars
//   byte[3]      = Time of Encode, raw = ms / 10
//   byte[4..15]  = active payload
// Confirmed BOT/EOT forms:
//   Normal A:       00 00 01 07 AE 00 00 00 00 00 00 00 00 00 00 00
//   PTTID:          00 00 07 07 E6 12 34 5E 00 00 00 00 00 00 00 00
//   ANI 9999_D BOT: 00 00 0B 07 9E 9E 9F 12 34 5E 00 00 00 00 00 00
//   Send Msg 98989/ABCDEF EOT:
//                   00 00 14 07 E1 98 98 9E 41 42 43 44 45 46 00 00

// 5Tone slot records — CONFIRMED at 0x06002000..0x06002063 (100 x 32 bytes).
// Radio sends 38-byte frames (btr=32); the earlier btr=26
// assumption was wrong.
// Slot address: 0x06002000 + slot_number (0..99)
// Layout:
//   byte[0]      = observed 0x00
//   byte[1]      = Encode Standard, zero-based (0=ZVEI1 ... 13=CCITT)
//   byte[2]      = active payload length, in CPS-displayed nibbles/hex chars
//   byte[3]      = Time of Encode, raw = ms / 10
//   byte[4..23]  = active payload; inactive/stale bytes may
//   remain beyond byte[2]
//   byte[24..31] = observed 00 00 00 00 00 00 00 00
// Confirmed normal/canonical examples:
//   11111 -> CPS 1E1E1 -> raw 1E 1E 1E, len=0x05
//   22222 -> CPS 2E2E2 -> raw 2E 2E 2E, len=0x05
//   12121 -> raw 12 12 1E, len=0x05
//   1E2E3 -> raw 1E 2E 3E, len=0x05
// Confirmed Slot ANI examples:
//   99999_D -> raw 9E 9E 9D 12 34 5E, len=0x0B
//   99999_A -> raw 9E 9E 9A 12 34 5E, len=0x0B
struct{
    u8      unk0;
    u8      encode_standard;
    u8      active_len;
    u8      time_10ms;
    u8      active_payload[20];
    // bytes[24:31] = 7-byte ASCII name (upper/lower/digits/special chars).
    // Confirmed by CPS trace 5ToneSlotName1.txt:
    //   slot 00 name "5Tone00" → 35 54 6f 6e 65 30 30
    //   blank slots  all-0x00 or space-padded; byte[31] always 0x00.
    // Write frame: 57 06 00 20 <slot> <32 bytes> <checksum>
    // NOT in comm-note table (57 04 01 08) or 2Tone table (57 05 00 10).
    char    name[7];     // bytes[24:30]: ASCII name, NUL/space-padded
    u8      null_end;    // byte[31]:     always 0x00
} fivetone_slots[100];

// 5Tone common/global block observed at 0x06012000 (26 logical
// bytes; radio frame carries 32 data bytes).
// byte[17] has tracked ANI interval-like values in traces (0x0D, 0x0F),
// but is kept read-only until the global behavior is fully isolated.
struct{ u8 data[26]; } fivetone_common;

// 5Tone flag/bitmap companion observed at 0x06021000 (16 bytes).
// Purpose not fully isolated; exposed read-only for diagnostics.
struct{ u8 data[16]; } fivetone_flags;
// 5Tone Information Code Function entries — confirmed by CPS reads at
// 0x06032000..0x06032007 (8 x 26 logical bytes; radio frame
// carries 32 data bytes).
// Layout:
//   byte[0]      = Function Option
//   byte[1]      = Decoding Response
//   byte[2]      = Information ID length, normally 0x0C
//   byte[3..14]  = Information ID, one nibble value per displayed hex char
//   byte[15..25] = reserved/pad.  UNRESOLVED: the CPS "Function Name" field
//                  (up to 7 characters; not available for Squelch Off or
//                  Group Call) is not mapped.  It is probably in this tail,
//                  but no CPS upload with a name has succeeded: the CPS
//                  fails with SetCommDataBy5ToneError for every name tried,
//                  even on a factory-reset radio, so the location, charset
//                  and validation rules are unknown.  The tail is preserved
//                  as downloaded and is not editable in CHIRP.
struct{
    u8      function_option;
    u8      decode_response;
    u8      information_id_len;
    u8      information_id[12];
    u8      tail[11];
} fivetone_info_codes[8];


struct{
    u8      unk_imm[16];
    char    serial_number[16];
} immut_1;

struct{
    char    prod_date[10];
    u8      unk_imm2[22];
} immut_2;
"""


# RADIO MODES
BAND_LABELS = [
    "UHF ( 400 - 490 MHz ) + VHF( 136 - 174 MHz )",
    "UHF ( 400 - 490 MHz ) + VHF( 144 - 146 MHz )",
    "UHF ( 430 - 440 MHz ) + VHF( 136 - 174 MHz )",
    "UHF ( 430 - 440 MHz ) + VHF( 144 - 146 MHz )",
    "UHF ( 430 - 440 MHz ) + VHF( 144 - 148 MHz )",
    "UHF ( 400 - 438 MHz ) + VHF( 136 - 174 MHz )",
    "UHF ( 420 - 450 MHz ) + VHF( 144 - 148 MHz )",
    "UHF ( 400 - 470 MHz ) + VHF( 136 - 174 MHz )",
    "European Version PMR",
    "US GMRS",
    "Australian UHF CB"
]
BAND_LIMITS = [
    [(136000000, 174000001), (400000000, 490000001)],
    [(144000000, 146000001), (400000000, 490000001)],
    [(136000000, 174000001), (430000000, 440000001)],
    [(144000000, 146000001), (430000000, 440000001)],
    [(144000000, 148000001), (430000000, 440000001)],
    [(136000000, 174000001), (400000000, 438000001)],
    [(144000000, 148000001), (420000000, 450000001)],
    [(136000000, 174000001), (400000000, 470000001)],
    [(149025000, 149112501), (446000000, 446200001)],   # Freenet + PMR446
    [(462550000, 467725001)],
    [(476425000, 477412501)]
]

VALID_MODES = [0, 1, 2, 3, 4, 5, 6, 7, 15, 10, 11]

# READ_MAP tuples: (start_addr, end_addr_inclusive, addr_step, bytes_per_read)
##
# bytes_per_read (btr) is stored explicitly as the 4th element, confirmed by:
# 1. Serial trace: response frame size = 6 header bytes + btr data bytes.
# 2. IMG mmap layout: cumulative offset arithmetic verified against a real
# radio image backup.
##
# READ_MAP covers every confirmed radio address: channel memory, VFO, DTMF,
# scan/emergency/startup, and the fixed 16/32-byte setting blocks. 2Tone slots,
# 5Tone slots/common/info-codes, and Communication Notes are read separately
# after the main loop (see do_download) because the radio addresses them by
# individual index rather than a contiguous range; all are still part of every
# download per CHIRP's guidance to capture the full radio image.


READ_MAP = [
    # Addresses 0x2000-0x1002000: btr=32 (38-byte responses),
    # confirmed by serial trace.
    # VFO A                     (1 x 32 = 32)
    (0x2000,    0x2000,    0x01,     0x20),
    # VFO B                     (1 x 32 = 32)
    (0x12000,   0x12000,   0x01,     0x20),
    # chans_present             (2 x 32 = 64)
    (0x22000,   0x22001,   0x01,     0x20),
    # chans_scanned             (2 x 32 = 64)
    (0x32000,   0x32001,   0x01,     0x20),
    # memory channels 1-200   (200 x 32 = 6400)
    (0x42000,   0x420c7,   0x01,     0x20),
    # memory channels 201-400 (200 x 32 = 6400)
    (0x52000,   0x520c7,   0x01,     0x20),
    # memory 401-504 + VFO    (104 x 32 = 3328)
    (0x62000,   0x62067,   0x01,     0x20),
    # func_settings             (1 x 32 = 32)
    (0x1002000, 0x1002000, 0x01,     0x20),

    # Addresses 0x2001000-0x2021000: btr=16 (22-byte responses),
    # confirmed by serial trace.
    # dtmf_list                (16 x 16 = 256)
    (0x2001000, 0x200100f, 0x01,     0x10),
    # dtmf_menu + unk_2021      (2 x 16 = 32)
    (0x2011000, 0x2021000, 0x10000,  0x10),
    # NOTE: 0x2021000 returns all-zeros even after
    # CPS 2Tone programming — 2Tone is NOT here.

    # Fixed step-0x10000 addresses: btr=16 per address (22-byte responses).
    # Confirmed by serial trace — radio returns exactly 16 data bytes per read.
    # dtmf_start / dtmf_end    (2 x 16 = 32)
    (0x2031000, 0x2041000, 0x10000,  0x10),

    # Gaps in the 0x20x1000 family — unconfirmed candidates.
    # cand_2051 / cand_2061     (2 x 16 = 32)
    (0x2051000, 0x2061000, 0x10000,  0x10),

    # remote_stun / remote_kill (2 x 16 = 32)
    (0x2071000, 0x2081000, 0x10000,  0x10),
    # emergency_info, scan_menu, startup_display (3 x 16 = 48)
    (0x3001000, 0x3021000, 0x10000,  0x10),
    # ext_3041..ext_30a1          (7 x 16 = 112)
    (0x3041000, 0x30a1000, 0x10000,  0x10),

    # 2Tone slot list — CONFIRMED at 0x5001000, step=1, 32 slots × 16 bytes.
    # Trace (2T_new_1.dat written via CPS): slot 0 returns "2T0"
    # name at bytes[8-14].
    # Non-named slots: bytes[0-1]=T1 LE u16 × 0.1 Hz, bytes[2-3]=T2 Same.
    # twotone_list          (32 x 16 = 512)
    (0x5001000, 0x500101f, 0x01,     0x10),

    # 2Tone global settings — CONFIRMED at 0x5011000, btr=16.
    # Role-based layout (3-trace diff, 2026-06):
    #   bytes[3-4]=inactive_freq_1 LE (A-B→CTone, C-D→ATone)
    #   bytes[8-9]=inactive_freq_2 LE (A-B→DTone, C-D→BTone)
    #   bytes[13-14]=first_decode_freq LE (A-B→ATone, C-D→CTone)
    #   bytes[0-2,5-7]=always 0. bytes[10-12,15]=DSP coefficients.
    # Sub-addresses 0x5011001-0x501100f mirror 0x5011000 in all traces.
    # twotone_menu + ext       (16 x 16 = 256)
    (0x5011000, 0x501100f, 0x01,     0x10),

    # 2Tone timing block — CONFIRMED at 0x5012000 (CPS trace).
    # Reading 0x5012000 returns a single 38-byte standard frame:
    #   bytes[0-4]   = 57 05 01 20 00  (read-response header)
    #   bytes[5-36]  = 32 data bytes   (menu block + separator + timing)
    #   byte[37]     = frame checksum  (sum of bytes[0:36] % 256, verified)
    # do_download handles 0x5012000 specially: reads all 38 bytes and stores
    # the full 32-byte payload (bytes[5:37]) as twotone_timing, so the upload
    # can write it back verbatim with only user-changed fields modified.
    # See _TWOTONE_TIMING_ADDR and the special handler in do_download().
    # twotone_timing            (1 x 16 = 16)
    (0x5012000, 0x5012000, 0x01,     0x10),

    # 0x5021000 companion block: returns fefffe7f... — unknown,
    #                            retained for tracing.
    # unk_5021                  (1 x 16 = 16)
    (0x5021000, 0x5021000, 0x10000,  0x10),

    # 5Tone slot table and companion blocks — read-only for now.
    # Slot records are 32-byte responses at 0x06002000..0x06002063.
    # Confirmed: radio sends 38-byte frames (btr=32); earlier btr=26 left
    # 6 stale bytes per slot in the serial buffer, corrupting
    # all subsequent reads.
    # fivetone_slots      (100 x 32 = 3200)
    (0x06002000, 0x06002063, 0x01,     0x20),
    # fivetone_common frame (consume 32, store first 26)
    (0x06012000, 0x06012000, 0x01,     0x20),
    # fivetone_flags      (1 x 16 = 16)
    (0x06021000, 0x06021000, 0x01,     0x10),

    # Immutable identity blocks — btr=32 per address, confirmed
    # by serial trace.
    # immut / prod date        (2 x 32 = 64)
    (0x8002000, 0x8002001, 0x01,     0x20),
]

# Maps each READ_MAP entry's start address to a human-readable progress-bar
# label. Looked up once per entry (not per individual address) so the status
# bar shows a specific section name as each part of the download begins,
# rather than one generic "Downloading..." message for the whole transfer.
_READ_SECTION_LABELS = {
    0x2000:     "Downloading VFO A...",
    0x12000:    "Downloading VFO B...",
    0x22000:    "Downloading channel presence flags...",
    0x32000:    "Downloading channel skip flags...",
    0x42000:    "Downloading channel memory (1-200)...",
    0x52000:    "Downloading channel memory (201-400)...",
    0x62000:    "Downloading channel memory (401-504) and PL/PH...",
    0x1002000:  "Downloading Function Setup...",
    0x2001000:  "Downloading DTMF Encode List...",
    0x2011000:  "Downloading DTMF Menu...",
    0x2031000:  "Downloading DTMF PTT ID...",
    0x2051000:  "Downloading 5Tone PTT ID (BOT/EOT)...",
    0x2071000:  "Downloading Remote Stun/Kill...",
    0x3001000:  "Downloading Emergency, Scan, and Startup settings...",
    0x3041000:  "Downloading extended settings...",
    0x5001000:  "Downloading 2Tone Encode Tones...",
    0x5011000:  "Downloading 2Tone menu...",
    0x5012000:  "Downloading 2Tone timing...",
    0x5021000:  "Downloading 2Tone diagnostics...",
    0x06002000: "Downloading 5Tone Encode List...",
    0x06012000: "Downloading 5Tone common settings...",
    0x06021000: "Downloading 5Tone flags...",
    0x8002000:  "Downloading radio identity...",
}

# WRITE_MAP tuples:
# (start_addr, end_addr_inclusive, addr_step, mmap_base_offset)
###
# Only addresses that the radio accepts writes to (ACK 0x06) are included.
# Addresses 0x2031000 and 0x2041000 (dtmf_start/dtmf_end, the DTMF PTT ID
# Starting/Ending) ARE writable: the radio ACKs the CPS writes there in every
# CPS upload trace, and a CPS upload of IDs "ABC1"/"ABC2" read back correctly.
# (An earlier note claiming a 0x0A NACK was wrong.)
###
# Special write paths (handled outside the main WRITE_MAP loop):
# None. remote_stun/kill (16-byte blocks) and startup_display (written at
# its own address, 0x3021000, as CPS does) go through the same loop as
# every other block; only the fatal/non-fatal policy differs
# (_FATAL_WRITE_LIMIT).


WRITE_MAP = [
    (0x2000,    0x2000,    0x01,     0x0010),
    (0x12000,   0x12000,   0x01,     0x0030),
    (0x22000,   0x22001,   0x01,     0x0050),
    (0x32000,   0x32001,   0x01,     0x0090),
    (0x42000,   0x420c7,   0x01,     0x00d0),
    (0x52000,   0x520c7,   0x01,     0x19d0),
    (0x62000,   0x62067,   0x01,     0x32d0),
    (0x1002000, 0x1002000, 0x01,     0x3fd0),
    (0x2001000, 0x200100f, 0x01,     0x3ff0),
    # Only write dtmf_menu (0x2011000); 0x2021000 returns all-zeros and its
    # purpose is unknown — writing zeros there could corrupt radio state.
    (0x2011000, 0x2011000, 0x01,     0x40f0),
    # dtmf_start / dtmf_end (PTT ID Starting/Ending): ASCII, NUL-padded,
    # mmap offset 0x4110 = dtmf_menu (0x40f0) + 16 (dtmf_menu) + 16 (unk_2021).
    (0x2031000, 0x2041000, 0x10000,  0x4110),
    # remote_stun/kill: mmap offset 0x4150 = dtmf_menu (0x40f0) + 96 bytes
    # (unk_2021 + dtmf_start + dtmf_end + cand_2051 + cand_2061,
    # 16 bytes each).
    (0x2071000, 0x2081000, 0x10000,  0x4150),
    # emergency_info/scan_menu/startup_display: mmap offset 0x4170 =
    # remote_stun + remote_kill (32 bytes) past 0x4150.
    (0x3001000, 0x3021000, 0x10000,  0x4170),

    # 2Tone slot list/global menu are handled by special
    # CPS-style writers below:
    #   * slot list: 16-byte direct writes to 0x5001000..0x500101F (confirmed).
    #   * global/timing: write address unknown — CPS reads 0x5012000 but writes
    #     timing elsewhere; see _write_2tone_timing() for investigation status.

    # NOTE: 0x5001000, 0x5011000, 0x5012000, 0x2051000, 0x2061000, and
    # 0x06002000..0x06002063 are intentionally ABSENT from WRITE_MAP.
    # 2Tone slots/timing and 5Tone slots/BOT/EOT are handled by dedicated
    # writers after the main WRITE_MAP loop in do_upload.
]

# Maps each WRITE_MAP entry's start address to a human-readable progress-bar
# label, mirroring _READ_SECTION_LABELS above. Looked up once per entry so
# the status bar names each section as its upload begins.
_WRITE_SECTION_LABELS = {
    0x2000:     "Uploading VFO A...",
    0x12000:    "Uploading VFO B...",
    0x22000:    "Uploading channel presence flags...",
    0x32000:    "Uploading channel skip flags...",
    0x42000:    "Uploading channel memory (1-200)...",
    0x52000:    "Uploading channel memory (201-400)...",
    0x62000:    "Uploading channel memory (401-504) and PL/PH...",
    0x1002000:  "Uploading Function Setup...",
    0x2001000:  "Uploading DTMF Encode List...",
    0x2011000:  "Uploading DTMF Menu...",
    0x2071000:  "Uploading Remote Stun/Kill...",
    0x3001000:  "Uploading Emergency, Scan, and Startup settings...",
}


_WRITE_MAP_MAX_OFFSET = max(mb for *_, mb in WRITE_MAP)

# WRITE_MAP addresses below this limit are core data (VFOs, presence/skip
# flags, channel memory, Function Setup: 0x2000-0x1002000). A failed write
# there aborts the upload. Everything at or above it (DTMF, remote stun/kill,
# emergency/scan/startup) is non-fatal: a NACK is logged and the upload
# continues.
_FATAL_WRITE_LIMIT = 0x2000000

# dtmf_start/dtmf_end (0x2031000/0x2041000) are written in WRITE_MAP like the
# other DTMF blocks (non-fatal, above _FATAL_WRITE_LIMIT).
_DTMF_ID_FIELDS = frozenset({"dtmf_start.id", "dtmf_end.id"})
_READONLY_FIELDS = frozenset({
    "radio_info.model", "radio_info.ver",
    "immut_1.serial_number", "immut_2.prod_date",
    "twotone_enc.invalid_warning",   # informational banner, not a field
})


def _btr_for_addr(addr):
    """Return bytes-per-read for addr by looking it up in READ_MAP."""
    for (x, y, z, btr) in READ_MAP:
        if x <= addr <= y and (addr - x) % z == 0:
            return btr
    raise errors.RadioError(f'Address 0x{addr:X} not found in READ_MAP')


def _read_exact(serial, length):
    """Read exactly *length* bytes or raise RadioError.

    Production driver behavior is intentionally strict: every mapped address
    has     one expected frame size derived from READ_MAP. Unexpected short or
    alternate frames indicate a protocol/address-map issue that should be fixed
    instead of hidden by fallback handling.
    """
    data = serial.read(length)
    if len(data) != length:
        raise errors.RadioError(
            f"Expected {length} bytes from radio, got {len(data)}")
    return data


def send_read_cmd(serial, cmd, expected_len):
    """Send a read command and return the exact expected response frame."""
    try:
        serial.write(cmd)
        serial.flush()
        return _read_exact(serial, expected_len)
    except errors.RadioError:
        raise
    except Exception as e:
        raise errors.RadioError(f"Error sending read command: {e}")


def read_ack(serial, expect=ACK):
    """Read one-byte ACK from the radio.

    All write callers drain pending input before sending a command, so anything
    other than a single ACK byte is treated as a protocol error.
    """
    got = serial.read(1)
    if got == expect:
        return True
    if got:
        raise errors.RadioError(
            "Expected ACK 0x06 from radio; received 0x%02x" % got[0])
    raise errors.RadioError("Expected ACK 0x06 from radio; received no data")


def send_write_cmd(serial, cmd):
    """Send a write command and require a single ACK."""
    try:
        _drain_input(serial)
        serial.write(cmd)
        serial.flush()
        read_ack(serial)
    except errors.RadioError:
        raise
    except Exception as e:
        raise errors.RadioError(f"Write failed: {e}")


def send_cmd(serial, cmd, length):
    """Send cmd and read exactly length bytes back.

    Used for handshake commands.
    """
    try:
        serial.write(cmd)
        serial.flush()
        resp = serial.read(length)
        if len(resp) != length:
            err = f'Data send expected {length} got {len(resp)}'
            LOG.error(err)
            raise errors.RadioError(err)
        return resp
    except Exception as e:
        raise errors.RadioError(f'Error sending to serial {e}')


def _drain_input(serial, max_bytes=4096):
    """Best-effort drain of pending bytes.

    Avoids stale data being read as ACK.
    """
    try:
        drained = 0
        while drained < max_bytes:
            waiting = int(getattr(serial, "in_waiting", 0) or 0)
            if waiting <= 0:
                break
            data = serial.read(min(waiting, max_bytes - drained))
            if not data:
                break
            drained += len(data)
    except Exception:
        pass


def start_programming(serial):
    try:
        _drain_input(serial)
        serial.write(b'PROGRAM')
        serial.flush()
        ack = serial.read(1)
        if not ack:
            raise errors.RadioNoResponse(
                'No response to PROGRAM handshake — '
                'check cable, power, and that the correct model is selected')
        if ack != ACK:
            raise errors.RadioError(
                f'Bad handshake response: expected 0x06 got 0x{ack[0]:02X}')
    except (errors.RadioError, errors.RadioNoResponse):
        raise
    except Exception as e:
        raise errors.RadioError(f'Error Entering Program Mode: {e}')


def end_programming(serial):
    try:
        _drain_input(serial)
        serial.write(b'END')
        serial.flush()
        read_ack(serial, ACK)
    except Exception as e:
        raise errors.RadioError(f'Error Ending Program Mode {e}')


def _end_programming_quietly(radio):
    """Leave program mode from a ``finally`` block without masking the
    exception that is already propagating (a failed END must not replace the
    real error). Logs instead of raising."""
    # Inside a ``finally`` that is unwinding an error, exc_info is set.
    already_failing = sys.exc_info()[0] is not None
    try:
        end_programming(radio.pipe)
    except Exception as e:
        if already_failing:
            # Fallout from the error already propagating: debug only.
            LOG.debug("Could not cleanly end programming mode: %s", e)
        else:
            # The transfer itself succeeded, so this is worth a warning.
            LOG.warning("Could not cleanly end programming mode: %s", e)


def parse_response(r):
    if len(r) < 6:
        raise errors.RadioError("Response too short")
    ck = sum(r[:-1]) % 256
    if ck != r[-1]:
        # Non-fatal: this radio family occasionally returns
        #            frames whose trailing
        # byte does not match a simple sum checksum. Log for
        # diagnostics but still
        # return the payload rather than aborting the whole download.
        LOG.warning("Frame checksum mismatch: calculated 0x%02X, got 0x%02X",
                    ck, r[-1])
    return r[5:-1]


def get_ident(radio):
    bs = send_cmd(radio.pipe, b'\x02', 16)
    model, mode, ver = struct.unpack('>x7ss4s3x', bs)
    if ver not in radio.ALLOWED_RADIO_TYPES.get(model, []):
        raise errors.RadioError(
            f'Model {model} Ver: {ver} is not supported')
    LOG.info(f'Model {model} Ver: {ver} is supported')
    return bs


_ALL_CH_MAP = [(str(n + 1), n) for n in range(500)]

# PL1/PH1/PL2/PH2 (VFO A/B scan-range low/high limits) — CPS "CHIRP Memories"
# grid rows shown between channel 500 and VFO1, with the SAME editable fields
# as any other channel (freq, tone, duplex, power, etc.) — not a settings-page
# field. Confirmed by CPS trace (PL-PH_fields.txt): these are memory[] array
# indices 500-503, using the identical 32-byte channel record format as
# regular channels 1-500, at radio addresses already covered by the existing
# READ_MAP/WRITE_MAP range 0x62000-0x62067 ("memory 401-504") — no protocol
# map changes needed.
#
# Exposed as CHIRP memory numbers 501-504 (channel array index = number - 1,
# the same uniform mapping used for regular channels 1-500). VFOs move to
# 505/506 to make room. chans_present bits for all 4 indices were confirmed
# set in the trace; treated as always-present, non-skippable rows (like the
# VFO rows) with a fixed display name — everything else (freq, tone, duplex,
# offset, power, mem.extra settings) uses the normal channel code path.
#   PL1 = memory number 501 = memory[500]  0x00062064  VFO A scan low limit
#   PH1 = memory number 502 = memory[501]  0x00062065  VFO A scan high limit
#   PL2 = memory number 503 = memory[502]  0x00062066  VFO B scan low limit
#   PH2 = memory number 504 = memory[503]  0x00062067  VFO B scan high limit
_PLPH_NAMES = {501: "PL1", 502: "PH1", 503: "PL2", 504: "PH2"}


_BAND_MAP = dict(zip(VALID_MODES, BAND_LIMITS))

# ── European PMR memory plan (Radio Mode "European Version PMR", mode 15) ───
# The CPS loads 22 fixed channels by default: channels 1-6 are the German
# Freenet frequencies (149 MHz) and channels 7-22 are PMR446
# (446 MHz).  Only memories 1-22 are used;
# every other memory (23-500, PL1/PH1/PL2/PH2, VFO1/VFO2) is not editable.
# Frequencies are fixed.  Names stay editable.  Power is locked to Low;
# Optional Signaling, Talk Around and Reverse are locked off; duplex/offset
# are not allowed.
_PMR_MODE = 15
_PMR_LAST = 22
_PMR_PLAN = ([149025000, 149037500, 149050000, 149087500, 149100000,
              149112500] + [446006250 + 12500 * i for i in range(16)])


# ── Australian UHF CB memory plan (Radio Mode "Australian UHF CB", mode 11) ──
# Only memories 1-80 are used.  81-500, PL1/PH1/PL2/PH2 and VFO1/VFO2 are not
# editable in the CPS (shown read-only here).  Memories 61-63 are unused:
# blank and locked.  Every other memory is a fixed ACMA UHF CB channel:
#   ch 1-40   476.425 MHz + 25 kHz * (n - 1)
#   ch 41-80  476.4375 MHz + 25 kHz * (n - 41)     (interleaved 12.5 kHz)
# TX power is limited to 5 W (Low), all channels are NFM with a 12.5 kHz
# tuning step and Optional Signaling is disabled.  Only the designated
# repeater output channels (1-8 and 41-48) may use duplex (simplex is also
# allowed there), and then only "+" with the 750 kHz offset.
# Names, TX Disable, Scan Skip, Reverse,
# Talk Around, Noise Cancellation, Compander, Scrambler etc. stay editable.
_AU_MODE = 11
_AU_LAST = 80
_AU_UNUSED_FIRST, _AU_UNUSED_LAST = 61, 63
_AU_REPEATER_OUT = frozenset(list(range(1, 9)) + list(range(41, 49)))
_AU_OFFSET = 750000
_AU_STEP = 12.5
_AU_ALL_FIELDS = ["empty", "freq", "name", "tmode", "rtone", "ctone", "dtcs",
                  "rx_dtcs", "dtcs_polarity", "cross_mode", "duplex",
                  "offset", "mode", "tuning_step", "skip", "power", "comment"]


def _au_freq(n):
    """Standard Australian UHF CB channel frequency in Hz (n = 1-80)."""
    if n <= 40:
        return 476425000 + 25000 * (n - 1)
    return 476437500 + 25000 * (n - 41)


# ── US GMRS memory plan (Radio Mode "US GMRS", mode byte 10) ────────────────
# When the radio is in US GMRS mode the memories are constrained:
#   1-30    fixed: GMRS channels 1-22 (standard order), then the eight GMRS
#           repeater channels 15R-22R (462.550-462.725 MHz output, +5 MHz
#           input).  Frequency / duplex / offset cannot be changed; tones,
#           power, name and the extra settings still can.
#   31-39   user memories restricted to the GMRS repeater pairs (frequency
#           must be one of the eight repeater outputs; duplex "+" and offset
#           5 MHz are applied automatically).
#   40-500  receive-only: TX Disable is forced on (locked); none of the
#           other GMRS rules below apply to these memories.
_GMRS_MODE = 10
_GMRS_FIXED_LAST = 30
_GMRS_RPT_FIRST, _GMRS_RPT_LAST = 31, 39
_GMRS_NOTX_FIRST, _GMRS_NOTX_LAST = 40, 500
_GMRS_OFFSET = 5000000
# Frequency based rules (apply to memories 1-39 only; 40-500 can't transmit):
#   - any GMRS frequency (channels 1-22 plus the 467.550-467.725 repeater
#     inputs, as RX or TX frequency): Optional Signaling, Scramble, Reverse
#     and Talk Around are forced off
#   - channel 1-14 frequencies: power forced to Low
#   - channel 8-14 frequencies (467 MHz): NFM, TX Disable forced on
_GMRS_FEATURES_OFF = ("opt_sig_mode", "scrambler_mode",
                      "reverse", "talkaround")
_GMRS_CH_1_7 = [462562500 + 25000 * i for i in range(7)]
_GMRS_CH_8_14 = [467562500 + 25000 * i for i in range(7)]
_GMRS_CH_15_22 = [462550000 + 25000 * i for i in range(8)]
_GMRS_RPT_OUT = list(_GMRS_CH_15_22)
_GMRS_ALL_FREQS = frozenset(_GMRS_CH_1_7 + _GMRS_CH_8_14 + _GMRS_CH_15_22 +
                            [f + _GMRS_OFFSET for f in _GMRS_CH_15_22])
_GMRS_LOW_FREQS = frozenset(_GMRS_CH_1_7 + _GMRS_CH_8_14)
_GMRS_NFM_FREQS = frozenset(_GMRS_CH_8_14)
_GMRS_SIMPLEX_LAST = 22      # memories 1-22 (GMRS channels 1-22): simplex only
_GMRS_PLAN = (
    [(f"GMRS {n}", f, "", 0) for n, f in
     enumerate(_GMRS_CH_1_7 + _GMRS_CH_8_14 + _GMRS_CH_15_22, start=1)] +
    [(f"GMRS {n}R", f, "+", _GMRS_OFFSET) for n, f in
     zip(range(15, 23), _GMRS_RPT_OUT)])
_MODE_MAP = list(zip(BAND_LABELS, VALID_MODES))

# Scrambler mode list: Off, presets 1-11, Edit (custom Hz via scramhz field).
# Radio encodes as: scrambler_byte = mode_index << 4
#   mode 0  -> 0x00  Off
#   mode 1  -> 0x10  Preset 1
#   ...
#   mode 11 -> 0xB0  Preset 11
#   mode 12 -> 0xC0  Edit (scramhz ul16 LE holds the Hz value)
SCRAMBLE_MODES = ['Off'] + [str(i) for i in range(1, 12)] + ['Edit']
_SCRAMBLE_EDIT_IDX = SCRAMBLE_MODES.index('Edit')  # = 12

# Optional Signaling — four columns: the mode ("Optional Signaling") and one
# slot column per mode ("OS-DTMF", "OS-2TONE", "OS-5TONE").
#
# Storage locations:
#   mode        low nibble of scrambler byte   0=Off 1=DTMF 2=2Tone 3=5Tone
#   DTMF slot   high nibble of specdcs byte    0=M1 ... 15=M16
#   2Tone slot  twotone_slot byte              0-31
#   5Tone slot  fivetone_slot byte             0-99
#
# Each slot is its own field and is written exactly as shown, whatever the
# mode is.  The radio keeps a slot value while the mode is Off or a different
# mode (CPS traces: memory 55 reads Optional Signaling Off with a 5Tone slot
# byte of 1), so changing the mode never zeroes the other slots.
OPT_SIG_MODES = ['Off', 'DTMF', '2Tone', '5Tone']
OS_DTMF_OPTIONS = ["M%d" % i for i in range(1, 17)]
OS_2TONE_OPTIONS = [str(i) for i in range(32)]
OS_5TONE_OPTIONS = [str(i) for i in range(100)]
_OS_SLOT_NAMES = ("os_dtmf", "os_2tone", "os_5tone")

# PTT ID options shared by DTMF PTT ID (tone_id low nibble)
# and 5Tone PTT ID (tone_id high nibble).
_TID_OPTIONS = ['Off', 'Begin', 'End', 'Both']
# sql_mode byte, all five values confirmed by CPS traces:
#   0 Carrier, 1 CTCSS/DCS, 2 Optional Signaling (memory 55: no tones, 5Tone),
#   3 CTCSS/DCS and Optional Signaling (the radio and manual call this
#   "Carrier and Tone"), 4 CTCSS/DCS or Optional Signaling (memory 32).
# Values 2-4 only make sense with an Optional Signaling selection.
_SQL_MODE_OPTIONS = ['Carrier', 'CTCSS/DCS', 'Optional Signaling',
                     'CTCSS/DCS and Optional Signaling',
                     'CTCSS/DCS or Optional Signaling']
_SQL_OPTSIG_FIRST = 2  # first sql_mode value that needs Optional Signaling


def get_bands(mode):
    bt = _BAND_MAP.get(int(mode))
    if bt is None:
        raise errors.RadioError(f"Unknown Freq. Mode {mode}")
    return bt


# 0x5012000 returns a single 38-byte standard frame (6-byte header + 32 data
# bytes + 1 checksum), confirmed by frame-checksum arithmetic (CPS trace).
# do_download reads all 38 bytes and stores the full 32-byte payload as
# twotone_timing.
_TWOTONE_TIMING_ADDR = 0x5012000

# 2Tone timing/global writes use only confirmed addresses.


def do_download(radio):
    """Download all memory from the radio.

    Protocol:
      1. Send PROGRAM -> expect 0x06 ACK
      2. Send 0x02   -> expect 16-byte ident block (ends with 0x06)
      3. For each address in READ_MAP: send 0x52+addr, read btr+6 bytes
      4. Send END    -> expect 0x06 ACK

    The 16-byte ident block is prepended to the image so that MEM_FORMAT's
    radio_info struct (offset 0x0000, 16 bytes) parses it correctly.

    The returned mmap is zero-padded to exactly _image_size bytes so that
    bitwise.parse() sees the full MEM_FORMAT including notimpl/immut regions.
    """
    try:
        serial = radio.pipe
        serial.timeout = SERIAL_TIMEOUT
        status = chirp_common.Status()
        status.msg = "Connecting to Radio..."
        radio.status_fn(status)

        start_programming(serial)
        ident_bytes = get_ident(radio)
        # prepend 16-byte ident so radio_info struct is populated
        data = ident_bytes

        total_reads = sum(
            len(range(x, y + 1, z)) for x, y, z, _ in READ_MAP
        )
        _info_codes_in_readmap = any(
            _x <= _addr <= _y and (_addr - _x) % _z == 0
            for _x, _y, _z, _btr in READ_MAP
            for _addr in range(_FIVETONE_INFO_READ_BASE,
                               _FIVETONE_INFO_READ_BASE + _FIVETONE_INFO_COUNT)
        )
        status.max = (total_reads
                      + (0 if _info_codes_in_readmap else _FIVETONE_INFO_COUNT)
                      # +256 comm note entries
                      + _COM_NOTE_ID_COUNT + _COM_NOTE_NAME_COUNT)
        status.cur = 0
        status.msg = "Downloading..."
        serial.log("BEGIN download — %d READ_MAP blocks" % total_reads)

        for (x, y, z, btr) in READ_MAP:
            status.msg = _READ_SECTION_LABELS.get(x, status.msg)
            radio.status_fn(status)
            for addr in range(x, y + 1, z):

                if addr == _TWOTONE_TIMING_ADDR:
                    # 0x5012000 returns one 38-byte frame:
                    #   bytes[0-4]  = 57 05 01 20 00  (response header)
                    #   bytes[5-36] = 32 data bytes   (stored verbatim below)
                    #   byte[37]    = frame checksum
                    #
                    # The 32 data bytes are written back
                    # verbatim to 0x5012000 on
                    # upload (with user-changed fields updated in-place).
                    # Confirmed by CPS diff trace (2026-07): write payload ==
                    # read payload with only changed timing fields modified.
                    timing_cmd = struct.pack('>BL', 0x52, addr)
                    serial.write(timing_cmd)
                    serial.flush()
                    _buf = b''
                    _last_len = -1
                    for _ in range(8):
                        _buf += serial.read(38 - len(_buf))
                        if len(_buf) >= 38:
                            break
                        if len(_buf) == _last_len:
                            break
                        _last_len = len(_buf)
                    # Store full 32-byte payload (bytes[5:37])
                    # so the upload can
                    # write it back verbatim.  On short/corrupt
                    # reads, zero-fill.
                    timing_32 = (
                        _buf[5:37]
                        if len(_buf) >= 37
                        else (_buf[5:] if len(_buf) > 5 else b'')
                        + b'\x00' * max(0, 32 - max(0, len(_buf) - 5))
                    )
                    if len(timing_32) != 32:
                        LOG.warning(
                            "0x5012000 packet short/corrupt: got %d bytes."
                            " Storing zeros; re-download before using 2Tone"
                            " settings.",
                            len(_buf),
                        )
                        data += b'\x00' * 32
                        radio._2tone_timing_read_failed = True
                    else:
                        radio._2tone_timing_read_failed = False
                        data += timing_32
                    status.cur += 1
                    radio.status_fn(status)
                    continue

                if addr == _FIVETONE_COMMON_READ_ADDR:
                    cmd = struct.pack('>BL', 0x52, addr)
                    r = send_read_cmd(serial, cmd, btr + 6)
                    if r[0] != 0x57:
                        hex_r = ' '.join(f'{b:02x}' for b in r)
                        err = (
                            f'Bad ACK expected 0x57 got {hex(r[0])} at addr'
                            f' 0x{addr:08x} full response ({len(r)}b): {hex_r}'
                        )
                        LOG.error(err)
                        raise errors.RadioError(err)
                    data += parse_response(r)[:_FIVETONE_COMMON_LOGICAL_SIZE]
                    status.cur += 1
                    radio.status_fn(status)
                    continue

                if (
                    _FIVETONE_INFO_READ_BASE
                    <= addr
                    < (_FIVETONE_INFO_READ_BASE + _FIVETONE_INFO_COUNT)
                ):
                    cmd = struct.pack('>BL', 0x52, addr)
                    r = send_read_cmd(serial, cmd, btr + 6)
                    if r[0] != 0x57:
                        hex_r = ' '.join(f'{b:02x}' for b in r)
                        err = (
                            f'Bad ACK expected 0x57 got {hex(r[0])} at addr'
                            f' 0x{addr:08x} full response ({len(r)}b): {hex_r}'
                        )
                        LOG.error(err)
                        raise errors.RadioError(err)
                    data += parse_response(r)[:_FIVETONE_INFO_SIZE]
                    status.cur += 1
                    radio.status_fn(status)
                    continue

                cmd = struct.pack('>BL', 0x52, addr)
                r = send_read_cmd(serial, cmd, btr + 6)
                if r[0] != 0x57:
                    # 5Tone flags companion at 0x06021000 is not
                    # readable on this
                    # radio/firmware. The radio may return
                    # leading zeros/stale bytes
                    # instead of a valid 0x57 response. This
                    # block is diagnostic-only,
                    # so match the known-good behavior from
                    # prior drivers: warn,
                    # zero-fill the 16-byte flags struct, and
                    # continue downloading.
                    if addr == 0x06021000:
                        hex_r = ' '.join(f'{b:02x}' for b in r)
                        LOG.warning(
                            "Skipping unsupported 5Tone flags read at"
                            " 0x06021000; zero-filling 16 bytes. Full response"
                            " (%db): %s",
                            len(r),
                            hex_r,
                        )
                        data += b'\x00' * btr
                        # The unsupported flags response may
                        # arrive misaligned; drain
                        # any late/stale tail bytes so the
                        # immutable reads that follow
                        # do not start on garbage.
                        _drain_input(serial)
                        status.cur += 1
                        radio.status_fn(status)
                        continue
                    hex_r = ' '.join(f'{b:02x}' for b in r)
                    err = (f'Bad ACK expected 0x57 got {hex(r[0])} '
                           f'at addr 0x{addr:08x} '
                           f'full response ({len(r)}b): {hex_r}')
                    LOG.error(err)
                    raise errors.RadioError(err)
                data += parse_response(r)
                status.cur += 1
                radio.status_fn(status)

        # ── 5Tone Information Code Function records ─────────────────────
        # READ_MAP intentionally leaves these out of the main linear image
        # before immut_1.  Read them here and append them at
        # _FIVETONE_INFO_STORAGE_MMAP_OFF so only the Information Code Function
        # settings consume them; no other settings menu offsets are shifted.
        if not _info_codes_in_readmap:
            status.msg = "Downloading 5Tone Information Code Function..."
            radio.status_fn(status)
            serial.log("Downloading 5Tone info codes (8 × 32B)")
            for _idx in range(_FIVETONE_INFO_COUNT):
                _addr = _FIVETONE_INFO_READ_BASE + _idx
                _cmd = struct.pack('>BL', 0x52, _addr)
                _r = send_read_cmd(serial, _cmd, 0x20 + 6)
                if _r[0] != 0x57:
                    _hex_r = ' '.join(f'{b:02x}' for b in _r)
                    raise errors.RadioError(
                        f'Bad ACK expected 0x57 got {hex(_r[0])} at addr'
                        f' 0x{_addr:08x} full response ({len(_r)}b): {_hex_r}'
                    )
                data += parse_response(_r)[:_FIVETONE_INFO_SIZE]
                status.cur += 1
                radio.status_fn(status)

        # ── Communication Notes ─────────────────────────────────────────
        # Zero-pad to old structural image size first (preserves existing
        # MEM_FORMAT layout and the 113-byte reserved pad after info_codes).
        _OLD_STRUCT_SIZE = 21355
        if len(data) < _OLD_STRUCT_SIZE:
            data += b'\x00' * (_OLD_STRUCT_SIZE - len(data))

        # Read 128 call_id entries (0x04000500..0x0400057F, 5 bytes each).
        # Non-fatal: on timeout or bad response, store zeros for that entry.
        status.msg = "Downloading Communication Notes (Call IDs)..."
        serial.log(
            "Downloading Communication Notes — %d call_ids + %d names"
            % (_COM_NOTE_ID_COUNT, _COM_NOTE_NAME_COUNT)
        )
        radio.status_fn(status)
        _cn_ids = bytearray()
        for _idx in range(_COM_NOTE_ID_COUNT):
            _addr = _COM_NOTE_ID_WRITE_BASE | _idx
            _cmd = struct.pack('>BL', 0x52, _addr)
            try:
                _r = send_read_cmd(serial, _cmd, _COM_NOTE_ID_SIZE + 6)
                if len(_r) >= _COM_NOTE_ID_SIZE + 6 and _r[0] == 0x57:
                    _cn_ids += bytes(_r[5:5 + _COM_NOTE_ID_SIZE])
                else:
                    LOG.warning("Comm Note call_id[%d] bad response: %s",
                                _idx, _r[:8].hex())
                    _cn_ids += b'\x00' * _COM_NOTE_ID_SIZE
            except Exception as _e:
                LOG.warning("Comm Note call_id[%d] read failed: %s", _idx, _e)
                _cn_ids += b'\x00' * _COM_NOTE_ID_SIZE
            status.cur += 1
            radio.status_fn(status)
        data += bytes(_cn_ids)

        # Read 128 name entries (0x04010800..0x0401087F, 8 bytes each).
        status.msg = "Downloading Communication Notes (Names)..."
        radio.status_fn(status)
        _cn_names = bytearray()
        for _idx in range(_COM_NOTE_NAME_COUNT):
            _addr = _COM_NOTE_NAME_WRITE_BASE | _idx
            _cmd = struct.pack('>BL', 0x52, _addr)
            try:
                _r = send_read_cmd(serial, _cmd, _COM_NOTE_NAME_SIZE + 6)
                if len(_r) >= _COM_NOTE_NAME_SIZE + 6 and _r[0] == 0x57:
                    _cn_names += bytes(_r[5:5 + _COM_NOTE_NAME_SIZE])
                else:
                    LOG.warning("Comm Note name[%d] bad response: %s",
                                _idx, _r[:8].hex())
                    _cn_names += b'\x00' * _COM_NOTE_NAME_SIZE
            except Exception as _e:
                LOG.warning("Comm Note name[%d] read failed: %s", _idx, _e)
                _cn_names += b'\x00' * _COM_NOTE_NAME_SIZE
            status.cur += 1
            radio.status_fn(status)
        data += bytes(_cn_names)

    except (errors.RadioError, errors.RadioNoResponse):
        # Preserve specific error types (esp. RadioNoResponse) so CHIRP can
        # route the user to the correct help page.
        raise
    except Exception as e:
        raise errors.RadioError(f'Exception During Download: {e}')
    finally:
        _end_programming_quietly(radio)

    # Final pad to _image_size to guarantee the mmap is exactly
    # the right length.
    # The structural zero-pad (old 113-byte gap) is applied
    # inside the try block
    # before the Communication Notes are appended.
    if len(data) < radio._image_size:
        data += b'\x00' * (radio._image_size - len(data))
    elif len(data) > radio._image_size:
        LOG.warning('Image size mismatch: got %d, expected %d; truncating.',
                    len(data), radio._image_size)
        data = data[:radio._image_size]

    return memmap.MemoryMapBytes(data)


def write_data(serial, addr, data):
    """Write a block to the radio and require ACK (0x06), robustly.

    Command format: 0x57 + 4-byte addr + data + checksum.
    """
    pfx = struct.pack('>BL', 0x57, addr)
    body = pfx + data
    chk_int = sum(body) % 256
    chk_byte = struct.pack('>B', chk_int)
    cmd = body + chk_byte
    send_write_cmd(serial, cmd)


def _cps_flag_bytes(raw, nbits):
    """Return a 16-byte in-use bitmap as the CPS writes it: bits for slots
    0..nbits-1 are kept and every bit beyond the end of the list is 0 (a CPS
    upload capture shows 0x5021000 as fe ff ff ff 00.. and 0x6021000 as
    fe ff.. 0f 00 00 00; the stock radio reads those spare bits as 1)."""
    out = bytearray(bytes(raw)[:16].ljust(16, b"\xff"))
    for bit in range(nbits, 128):
        out[bit // 8] &= ~(1 << (bit % 8)) & 0xFF
    return bytes(out)


# Mmap byte offset of twotone_timing (confirmed 2026-06):
#   twotone_list @0x4210 (512B) + twotone_menu @0x4410 (16B)
#   + twotone_menu_ext[15] @0x4420 (240B) → twotone_timing @0x4510
_TWOTONE_TIMING_MMAP_OFF = 0x4510


# 2Tone slot list image offsets and write addresses.
# Read/write uses confirmed 16-byte addresses 0x5001000..0x500101f.
# The seven-byte name field is normalized before upload to match CPS records:
#   - non-empty names: printable ASCII in bytes[8:15],
#                      right-padded with spaces,
#     byte[15] forced to 0x00
#   - blank names: bytes[8:15] all 0x00, byte[15] forced to 0x00
# Case and printable symbols are preserved; the user's text is not uppercased.
_TWOTONE_SLOT_MMAP_OFF = 0x4210
_TWOTONE_SLOT_WRITE_SINGLE_BASE = 0x5001000

# 2Tone Encode Slot name — field layout within the 16-byte slot record.
#
# Each slot is written as ONE 16-byte record to:
#   57 05 00 10 <idx> <16 bytes> <checksum>        (idx 0x00–0x1F, 32 slots)
#
# Record layout (confirmed by CPS trace 2Tone_Slot_Name.txt):
#   bytes[0:2]   tone1_period  LE u16  hardware timer  (2250000 / Hz)
#   bytes[2:4]   tone2_period  LE u16  hardware timer
#   bytes[4:6]   tone1_freq    LE u16  × 0.1 Hz
#   bytes[6:8]   tone2_freq    LE u16  × 0.1 Hz
#   bytes[8:15]  name          7-byte ASCII, space-padded; NUL-padded if empty
#   byte[15]     null_end      always 0x00
#
# The name is stored IN this record — not in any separate table.
# Specifically, names are:
#   NOT in the Communication Note name table  (57 04 01 08 = 0x04010800)
#   NOT in the 5Tone slot table               (57 06 00 20 = 0x06002000)
#
# set_settings writes names directly to mmap at _TWOTONE_SLOT_MMAP_OFF +
# slot * _TWOTONE_SLOT_RECORD_SIZE + _TWOTONE_SLOT_NAME_BYTE_OFF, bypassing
# bitwise_parse so the write and the upload read use the same mmap bytes.
_TWOTONE_SLOT_RECORD_SIZE = 16   # total bytes per slot record
_TWOTONE_SLOT_NAME_BYTE_OFF = 8    # byte index of name field within record
_TWOTONE_SLOT_NAME_LEN = 7    # name field length (bytes[8:14] inclusive)
_TWOTONE_SLOT_NULL_BYTE_OFF = 15   # byte index of null_end within record

# 5Tone slot, BOT, EOT write addresses and mmap offsets.
# Offsets computed by forward-accumulation through READ_MAP (verified 2026-06).
_FIVETONE_BOT_MMAP_OFF = 0x4130   # cand_2051 — 5Tone BOT PTT ID (0x2051000)
_FIVETONE_EOT_MMAP_OFF = 0x4140   # cand_2061 — 5Tone EOT PTT ID (0x2061000)
_FIVETONE_SLOTS_MMAP_OFF = 0x4540   # mmap offset of fivetone_slots[0]
_FIVETONE_SLOT_SIZE = 32       # bytes per slot record (radio btr = 0x20)
_FIVETONE_SLOT_WRITE_BASE = 0x06002000
# 5Tone Encode Slot name — bytes[24:31] of the 32-byte slot record.
# Confirmed by CPS trace (5ToneSlotName1.txt).
# Write frame:  57 06 00 20 <slot> <32 bytes> <checksum>
# slot range:   0x00–0x63 (100 slots, same address as the encode data)
# Name is embedded IN the 32-byte slot record — NOT a separate table:
#   NOT in comm-note table  (57 04 01 08 = 0x04010800)
#   NOT in 2Tone slot table (57 05 00 10 = 0x05001000)
_FIVETONE_SLOT_NAME_BYTE_OFF = 24   # byte offset of name within 32B record
_FIVETONE_SLOT_NAME_LEN = 7    # bytes[24:30] inclusive
_FIVETONE_SLOT_NULL_BYTE_OFF = 31   # byte[31] always 0x00
# Charset for 5Tone slot names: full printable ASCII (0x20–0x7E).
# CPS allows alphanumeric, upper/lower case, digits, and special characters.
# Spaces are allowed inside the name but not at the leading/trailing positions;
# the set_settings handler enforces this via rstrip().
_FIVETONE_SLOT_NAME_CHARSET = "".join(chr(c) for c in range(0x20, 0x7F))
# fivetone_common follows the 100 slot records: 0x4540 + 100 × 32 = 0x51C0.
_FIVETONE_COMMON_MMAP_OFF = 0x51C0
_FIVETONE_COMMON_WRITE_ADDR = 0x06012000
_FIVETONE_COMMON_READ_ADDR = 0x06012000
_FIVETONE_COMMON_LOGICAL_SIZE = 26
_FIVETONE_FLAGS_WRITE_ADDR = 0x06021000
_FIVETONE_BOT_WRITE_ADDR = 0x02051000
_FIVETONE_EOT_WRITE_ADDR = 0x02061000

# 5Tone Information Code Function records: after slots + 26-byte
# common + 16-byte flags.
_FIVETONE_FLAGS_MMAP_OFF = (
    _FIVETONE_COMMON_MMAP_OFF + _FIVETONE_COMMON_LOGICAL_SIZE
)
_FIVETONE_INFO_MMAP_OFF = _FIVETONE_FLAGS_MMAP_OFF + 16
_FIVETONE_INFO_READ_BASE = 0x06032000
_FIVETONE_INFO_WRITE_BASE = 0x06032000
_FIVETONE_INFO_SIZE = 26
_FIVETONE_INFO_COUNT = 8
# Information Code Function records are appended here by do_download, after the
# main structural image, so the Information Code Function
# settings get their real
# radio data without shifting any earlier parsed offsets.
_FIVETONE_INFO_STORAGE_MMAP_OFF = 0x522A

# ── Communication Notes ────────────────────────────────────────────────────
# 128 paired records indexed 0x00–0x7F.  Confirmed by CPS upload traces
# (2Tone_Slot_Name.txt, COM_Note_1); write protocol identical to other 57-type
# blocks.  Read protocol mirrors write (same 4-byte address,
# radio echoes block).
#
# Call ID table:
#   Radio address per entry: 0x04000500 | idx  (idx 0x00–0x7F)
#   Payload: 5 bytes of ASCII digits 0–9, NUL-padded to exactly 5 bytes
#   Write frame: 57 04 00 05 <idx> <5 bytes> <checksum>   (11 bytes total)
#
# Name table:
#   Radio address per entry: 0x04010800 | idx  (idx 0x00–0x7F)
#   Payload: 8 bytes, up to 6 visible ASCII uppercase A–Z / 0–9,
#            NUL-padded to 8
#   Write frame: 57 04 01 08 <idx> <8 bytes> <checksum>   (14 bytes total)
#
# Confirmed examples (COM_Note_1 CPS trace):
#   Note 0 call_id "0"      → 30 00 00 00 00
#   Note 0 name   "AACOM0"  → 41 41 43 4F 4D 30 00 00
#   Note 1 call_id "12345"  → 31 32 33 34 35
#   Note 1 name   "COM1"    → 43 4F 4D 31 00 00 00 00
# radio addr base for call_id[idx]: BASE | idx
_COM_NOTE_ID_WRITE_BASE = 0x04000500
# radio addr base for name[idx]:    BASE | idx
_COM_NOTE_NAME_WRITE_BASE = 0x04010800
_COM_NOTE_ID_COUNT = 128          # 0x80 entries
_COM_NOTE_NAME_COUNT = 128
# bytes per call_id entry (digits only, NUL-pad)
_COM_NOTE_ID_SIZE = 5
# bytes per name entry (max 6 visible, NUL-pad to 8)
_COM_NOTE_NAME_SIZE = 8
# call_id valid chars (no spaces stored)
_COM_NOTE_CHARSET_ID = "0123456789"
# name valid chars
_COM_NOTE_CHARSET_NAME = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
# Mmap offsets — Communication Notes are appended AFTER the old
# structural image
# (old _image_size = 21355 = 0x536B, including 113-byte zero pad
# after info_codes).
# Appending here means no existing mmap constants need to change.
# = 21355 = old _image_size; call_ids start here
_COM_NOTE_ID_MMAP_OFF = 0x536B
_COM_NOTE_NAME_MMAP_OFF = 0x55EB   # = 21995 = _COM_NOTE_ID_MMAP_OFF + 128×5


def _canonicalize_2tone_slot_record(slot_payload):
    """Return a CPS-normalized 16-byte 2Tone slot record.

    bytes[0:8]                  tone period / frequency — preserved verbatim
    bytes[_TWOTONE_SLOT_NAME_BYTE_OFF : +_TWOTONE_SLOT_NAME_LEN]
                                7-byte name field — space-padded to NAME_LEN
                                when non-empty; NUL-padded when empty.
    byte[_TWOTONE_SLOT_NULL_BYTE_OFF]
                                forced to 0x00

    Name spacing rules (confirmed by CPS and user testing):
        leading spaces   → kept  (CPS allows leading spaces)
        internal spaces  → kept  (CPS allows internal spaces)
        trailing spaces  → stripped before storage (CPS UI does not
                           permit them)
        stored value     → right-padded with spaces to NAME_LEN bytes

    Name encoding examples (CPS traces):
        "ABCDEFG"  → 41 42 43 44 45 46 47          (7 chars, no padding)
        "ABC"      → 41 42 43 20 20 20 20  (3 chars + 4 space-padding bytes)
        "  AB C"   → 20 20 41 42 20 43 20  (leading+internal spaces preserved)
        ""         → 00 00 00 00 00 00 00       (NUL-filled, no name)
    """
    data = bytearray(bytes(slot_payload[:_TWOTONE_SLOT_RECORD_SIZE]))
    if len(data) != _TWOTONE_SLOT_RECORD_SIZE:
        raise errors.RadioError("2Tone slot payload is not %d bytes" %
                                _TWOTONE_SLOT_RECORD_SIZE)

    n_off = _TWOTONE_SLOT_NAME_BYTE_OFF
    n_end = n_off + _TWOTONE_SLOT_NAME_LEN
    raw_name = bytes(data[n_off:n_end])
    cleaned = raw_name.replace(b"\x00", b"").rstrip(b" ")
    if not cleaned:
        data[n_off:n_end] = b"\x00" * _TWOTONE_SLOT_NAME_LEN
    else:
        cleaned = bytes(c for c in cleaned[:_TWOTONE_SLOT_NAME_LEN]
                        if 0x20 <= c <= 0x7e)
        data[n_off:n_end] = cleaned.ljust(_TWOTONE_SLOT_NAME_LEN, b" ")
    data[_TWOTONE_SLOT_NULL_BYTE_OFF] = 0x00
    return bytes(data)


def _write_2tone_slot_pairs(serial, mmap):
    """Write all 32 2Tone Encode Slots to the radio.

    Frame format confirmed by CPS trace (2Tone_Slot_Name.txt):
        57 05 00 10 <idx> <16-byte record> <checksum>
        idx range: 0x00–0x1F  (32 slots)

    The 16-byte record carries BOTH tone frequencies AND the slot name.
    Names are NOT written to a separate table; there is no distinct name
    address family for 2Tone slots.
    """
    for slot in range(32):
        off = _TWOTONE_SLOT_MMAP_OFF + (slot * _TWOTONE_SLOT_RECORD_SIZE)
        payload = _canonicalize_2tone_slot_record(
            bytes(mmap[off:off + _TWOTONE_SLOT_RECORD_SIZE]))
        addr = _TWOTONE_SLOT_WRITE_SINGLE_BASE + slot
        # Guard: verify address stays in the 57 05 00 10 xx family
        if (addr >> 8) != (_TWOTONE_SLOT_WRITE_SINGLE_BASE >> 8):
            raise errors.RadioError(
                "2Tone slot write address 0x%08X is outside the "
                "confirmed 0x05001000 range" % addr)
        write_data(serial, addr, payload)


# 2Tone timing write confirmed (2026-07, CPS diff trace):
#   Address: 0x05012000 — same as read address.
#   Payload: full 32-byte block from do_download verbatim, with changed fields
#   updated in-place by set_settings.  The upload (do_upload) writes _timing_32
#   = radio._mmap[_TWOTONE_TIMING_MMAP_OFF:+32] directly.  No helper needed.
#   Also writes 0x05021000 (unk_5021, 16B) verbatim — CPS always writes this.


def do_upload(radio):
    """Upload writable memory to the radio.

    Iterates WRITE_MAP and writes each block using write_data().
      Core blocks (addr < _FATAL_WRITE_LIMIT: VFOs, flags, channels, Function
      Setup) abort the upload on a failed write; later blocks (DTMF, remote
      stun/kill, emergency/scan/startup) log a warning and continue.

    After the WRITE_MAP loop, 2Tone slots are written as confirmed 16-byte
    direct slot records and 2Tone global/decode/timing is written as one
    CPS-style 32-byte block.
    """

    if _WRITE_MAP_MAX_OFFSET >= radio._image_size:
        raise errors.RadioError(
            f"WRITE_MAP offset 0x{_WRITE_MAP_MAX_OFFSET:X} exceeds "
            f"image size 0x{radio._image_size:X}")

    try:
        serial = radio.pipe
        serial.timeout = SERIAL_TIMEOUT
        status = chirp_common.Status()
        start_programming(serial)
        ident_bytes = get_ident(radio)
        mode = ((ident_bytes[8] >> 4) * 10) + (ident_bytes[8] & 0x0f)
        if mode != int(radio._memobj.radio_info.mode):
            raise errors.RadioError('The Radio Mode does not match'
                                    ' [Settings]->[Radio Info]->Radio Mode')

        total_writes = sum(
            len(range(x, y + 1, z)) for x, y, z, _ in WRITE_MAP
        )
        # +32 2Tone slot writes, +100 5Tone slot writes, +2
        # 5Tone BOT/EOT, +1 5Tone common,
        # +8 info-code records, +128 comm-note call_ids, +128 comm-note names
        status.max = (
            total_writes + 143 + _COM_NOTE_ID_COUNT + _COM_NOTE_NAME_COUNT
        )
        status.cur = 0
        status.msg = "Uploading..."
        serial.log(
            "BEGIN upload — %d WRITE_MAP blocks + direct writes" % total_writes
        )

        for (x, y, z, mmap_offset) in WRITE_MAP:
            status.msg = _WRITE_SECTION_LABELS.get(x, status.msg)
            radio.status_fn(status)
            for addr in range(x, y + 1, z):
                # bytes this block occupies in mmap
                full_len = _btr_for_addr(addr)
                chunk = bytes(radio._mmap[mmap_offset:mmap_offset + full_len])
                # remote_stun/kill (0x2071000/0x2081000) are plain 16-byte
                # writes; startup_display (0x3021000) is written at its own
                # address (the same one CPS writes).
                try:
                    write_data(serial, addr, chunk)
                except Exception as e:
                    if addr < _FATAL_WRITE_LIMIT:
                        # Core data (VFOs, presence/skip flags, channels,
                        # Function Setup): a failed write must fail the
                        # upload, not report success.
                        if isinstance(e, errors.RadioError):
                            raise
                        raise errors.RadioError(
                            f'Write failed addr=0x{addr:08X} '
                            f'mmap=0x{mmap_offset:04X}: {e}')
                    LOG.warning(
                        f'Write NACK addr=0x{addr:08X} '
                        f'mmap=0x{mmap_offset:04X}: {e}')

                mmap_offset += full_len
                status.cur += 1
                radio.status_fn(status)

        # ── 2Tone slots: direct confirmed 16-byte writes ──────────────
        # Uploaded traces showed the 0x6002000 32-byte slot writes ACKed but
        # did not persist for CPS readback. Use the confirmed 0x5001000 slot
        # list address family that CHIRP reads as twotone_list[0..31].
        status.msg = "Uploading 2Tone slots..."
        serial.log("Uploading 2Tone slots (32 × 16B) + timing")
        radio.status_fn(status)
        _write_2tone_slot_pairs(serial, radio._mmap)
        status.cur += 32
        radio.status_fn(status)

        # ── 2Tone timing/decode/global block — write to 0x05012000 ──────────
        # CONFIRMED by CPS diff trace (2026-07,
        # 2ToneTiming_Baseline vs DCtoAB):
        #   CPS writes the full 32-byte payload verbatim to
        #   0x05012000, with only
        #   the user-changed fields updated in-place.
        #   Payload structure:
        #                      [menu_16][separator][timing_prefix][btone_freq_le][...][chk]
        #   The separator, timing_prefix, menu_bytes, and timing_checksum are
        #   all preserved write-through from the downloaded image.
        #   CPS also writes 0x05021000 identically to its download value.
        status.msg = "Uploading 2Tone timing..."
        radio.status_fn(status)
        _timing_32 = bytes(
            radio._mmap[
                _TWOTONE_TIMING_MMAP_OFF:_TWOTONE_TIMING_MMAP_OFF + 32
            ]
        )
        try:
            write_data(serial, _TWOTONE_TIMING_ADDR, _timing_32)
        except Exception as _te:
            LOG.warning("2Tone timing write failed (non-fatal): %s", _te)
        # Also write 0x05021000 (unk_5021) — CPS writes it in every upload.
        _unk5021_mmap_off = _TWOTONE_TIMING_MMAP_OFF + \
            32   # immediately follows timing block
        _unk5021_16 = _cps_flag_bytes(
            radio._mmap[_unk5021_mmap_off:_unk5021_mmap_off + 16], 32)
        try:
            write_data(serial, 0x05021000, _unk5021_16)
        except Exception as _ue:
            LOG.warning("unk_5021 write failed (non-fatal): %s", _ue)

        # ── 5Tone slots: 26-byte direct writes to 0x06002000..0x06002063 ──
        # encode_standard (byte[1]) and time_10ms (byte[3]) are editable in
        # the 5Tone settings page.  All other bytes (active_payload, etc.) are
        # read-only in CHIRP and are written back unchanged from the image.
        # Writes are non-fatal: a NACK logs a warning and upload continues.
        status.msg = "Uploading 5Tone slots..."
        serial.log("Uploading 5Tone slots (100 × 32B)")
        radio.status_fn(status)
        for _si in range(100):
            _soff = _FIVETONE_SLOTS_MMAP_OFF + _si * _FIVETONE_SLOT_SIZE
            _srec = bytes(radio._mmap[_soff:_soff + _FIVETONE_SLOT_SIZE])
            try:
                write_data(serial, _FIVETONE_SLOT_WRITE_BASE + _si, _srec)
            except Exception as _e:
                LOG.warning(
                    "5Tone slot %d write failed (non-fatal): %s", _si, _e)
            status.cur += 1
        radio.status_fn(status)

        # ── 5Tone BOT/EOT PTT ID records ─────────────────────────────────
        # time_10ms (byte[3]) is editable; all other bytes written unchanged.
        status.msg = "Uploading 5Tone PTT ID (BOT/EOT)..."
        radio.status_fn(status)
        for _addr, _moff, _lbl in (
            (_FIVETONE_BOT_WRITE_ADDR, _FIVETONE_BOT_MMAP_OFF, "5Tone BOT"),
            (_FIVETONE_EOT_WRITE_ADDR, _FIVETONE_EOT_MMAP_OFF, "5Tone EOT"),
        ):
            _rec = bytes(radio._mmap[_moff:_moff + 16])
            try:
                write_data(serial, _addr, _rec)
            except Exception as _e:
                LOG.warning("%s write failed (non-fatal): %s", _lbl, _e)
            status.cur += 1
        radio.status_fn(status)

        # ── 5Tone common block: write first 26 editable bytes
        #                        to 0x06012000 ─────────────
        # Self ID, Decoding Standard, timing, and other common
        # fields are editable.
        status.msg = "Uploading 5Tone common settings..."
        radio.status_fn(status)
        _com_rec = bytes(
            radio._mmap[
                _FIVETONE_COMMON_MMAP_OFF:_FIVETONE_COMMON_MMAP_OFF + 26
            ]
        ).ljust(32, b'\x00')
        try:
            write_data(serial, _FIVETONE_COMMON_WRITE_ADDR, _com_rec)
        except Exception as _e:
            LOG.warning("5Tone common write failed (non-fatal): %s", _e)
        status.cur += 1
        radio.status_fn(status)

        # ── 5Tone in-use flags (16 bytes @ 0x06021000) ───────────────────
        # Same role as unk_5021 for the 2Tone list; the CPS shows a slot only
        # when its bit is clear.  Non-fatal, like the other 5Tone blocks.
        try:
            write_data(serial, _FIVETONE_FLAGS_WRITE_ADDR,
                       _cps_flag_bytes(radio._memobj.fivetone_flags.data, 100))
        except Exception as _e:
            LOG.warning("5Tone flags write failed (non-fatal): %s", _e)

        # ── 5Tone Information Code Function records ─────────────────────
        status.msg = "Uploading 5Tone Information Code Function..."
        radio.status_fn(status)
        for _idx in range(_FIVETONE_INFO_COUNT):
            _off = _FIVETONE_INFO_STORAGE_MMAP_OFF + \
                (_idx * _FIVETONE_INFO_SIZE)
            _rec = bytes(radio._mmap[_off:_off + _FIVETONE_INFO_SIZE])
            _rec = (_rec + (b"\x00" * 32))[:32]
            try:
                write_data(serial, _FIVETONE_INFO_WRITE_BASE + _idx, _rec)
            except Exception as _e:
                LOG.warning(
                    "5Tone Information Code Function write failed for No. %d"
                    " (non-fatal): %s",
                    _idx + 1,
                    _e,
                )
            status.cur += 1
        radio.status_fn(status)

        # ── Communication Notes ─────────────────────────────────────────
        # Call ID table: 128 × 5-byte entries to 0x04000500..0x0400057F.
        # Name table:    128 × 8-byte entries to 0x04010800..0x0401087F.
        # All 128 entries are always written (matching CPS behaviour which
        # writes the full table regardless of whether entries are populated).
        # Non-fatal: NACK logs a warning and upload continues.
        status.msg = "Uploading Communication Notes (Call IDs)..."
        serial.log(
            "Uploading Communication Notes — %d call_ids + %d names"
            % (_COM_NOTE_ID_COUNT, _COM_NOTE_NAME_COUNT)
        )
        radio.status_fn(status)
        for _idx in range(_COM_NOTE_ID_COUNT):
            _off = _COM_NOTE_ID_MMAP_OFF + _idx * _COM_NOTE_ID_SIZE
            _id_bytes = bytes(radio._mmap[_off:_off + _COM_NOTE_ID_SIZE])
            try:
                write_data(serial, _COM_NOTE_ID_WRITE_BASE | _idx, _id_bytes)
            except Exception as _e:
                LOG.warning(
                    "Comm Note call_id[%d] write failed (non-fatal): %s",
                    _idx,
                    _e,
                )
            status.cur += 1
        radio.status_fn(status)

        status.msg = "Uploading Communication Notes (Names)..."
        radio.status_fn(status)
        for _idx in range(_COM_NOTE_NAME_COUNT):
            _off = _COM_NOTE_NAME_MMAP_OFF + _idx * _COM_NOTE_NAME_SIZE
            _nm_bytes = bytes(radio._mmap[_off:_off + _COM_NOTE_NAME_SIZE])
            try:
                write_data(serial, _COM_NOTE_NAME_WRITE_BASE | _idx, _nm_bytes)
            except Exception as _e:
                LOG.warning(
                    "Comm Note name[%d] write failed (non-fatal): %s", _idx, _e
                )
            status.cur += 1
        radio.status_fn(status)

    except (errors.RadioError, errors.RadioNoResponse):
        # Preserve specific error types (esp. RadioNoResponse) so CHIRP can
        # route the user to the correct help page.
        raise
    except Exception as e:
        raise errors.RadioError(f"Exception During Upload: {e}")
    finally:
        _end_programming_quietly(radio)


class _LockMemory(chirp_common.Memory):
    """Memory that explains in plain words why a locked field can't change."""

    def __setattr__(self, name, val):
        if name != "immutable" and name in self.__dict__.get(
                "immutable", ()) and hasattr(self, name):
            msg = self.__dict__.get("_lock_msgs", {}).get(name)
            raise chirp_common.ImmutableValueError(
                msg or "%s cannot be edited on this memory." % name)
        super().__setattr__(name, val)


@directory.register
class RA25UVRadio(chirp_common.CloneModeRadio, chirp_common.ExperimentalRadio):
    """Retevis RA25, AnyTone AT-779UV, Radioddity DB20-G"""
    VENDOR = "Retevis"
    MODEL = "RA25"
    BAUD_RATE = 115200
    ALLOWED_RADIO_TYPES = {b'RA_25UV': [b'V200']}
    _file_ident = [b'RA_25UV']
    # _image_size = total bytes from READ_MAP + 113 zero-pad bytes.
    # 21355 (prior) + 128×5 (call_ids) + 128×8 (names) = +1664
    # for Communication Notes
    _image_size = 23019
    # Previous: 18113 (18000 + 113) — broad candidate sweep.
    # Removed: cand_40 (256), cand_50 (256), old wrong
    #          twotone_list@0x6001000 (512)
    # Added:   twotone_list@0x5001000 step=1 (+512),
    #          twotone_menu@0x5011000 (+16),
    #          unk_5021@0x5021000 (+16).  Net: -480 bytes.
    # CONFIRMED by serial trace: 2T_new_1.dat programmed via CPS, slot 0 "2T0"
    # at 0x5001000 sub=0 bytes[8-14]; ATone/CTone/DTone at 0x5011000.

    # Mmap byte offset of immut_1 (radio 0x8002000).
    # serial_number is at immut_1[16:32]; prod_date is at immut_2[0:10].
    # Hardcoded rather than auto-computed from READ_MAP because
    # two entries store
    # a different number of bytes than their READ_MAP btr implies:
    #   0x5012000 btr=0x10 but do_download stores 32B (full
    #   timing payload) → +16
    #   0x6012000 btr=0x20 but do_download stores 26B (logical
    #   common only)  → -6
    # Net +10 bytes; the value below is confirmed against a real download.
    _IMMUT_MMAP_OFF = 0x51EA   # = 20970
    POWER_LEVELS = [chirp_common.PowerLevel("Low", watts=5.00),
                    chirp_common.PowerLevel("Mid", watts=10.00),
                    chirp_common.PowerLevel("High", watts=25.00)]
    VALID_TONES = (62.5,) + chirp_common.TONES
    VALID_DCS = [i for i in range(
        0, 778) if '9' not in str(i) and '8' not in str(i)]
    VALID_TUNING_STEPS = [2.5, 5.0, 6.25, 10, 12.5, 20, 25, 30, 50]
    VALID_CHARSET = "".join(chr(i)
                            for i in range(32, 127) if chr(i) not in '\\`~')
    VALID_DTMF = "0123456789ABCD*#"
    # Space is included in the UI charset so that CHIRP's settingsedit doesn't
    # raise InvalidValueError when it reads an empty field back
    # from the text widget
    # (the widget pads to maxlength with spaces).  Space is NOT
    # a valid DTMF tone
    # and is never stored in memory: _dtmf_decode strips it,
    # _dtmf_encode ignores it.
    DTMF_CHARSET = VALID_DTMF + " "

    RX_BANDS = [(136000000, 174000001), (400000000, 490000001)]

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.experimental = \
            ('This driver is experimental, '
             'please report issues')
        return rp

    def is_tx_allowed(self, freq):
        tx_bands = get_bands(self._memobj.radio_info.mode)
        for bt in tx_bands:
            if bt[0] <= freq <= bt[1]:
                return True
        return False

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.valid_tmodes = ("", "Tone", "TSQL", "DTCS", "Cross")
        rf.valid_cross_modes = [
            "Tone->Tone",
            "Tone->DTCS",
            "DTCS->Tone",
            "DTCS->",
            "->Tone",
            "->DTCS",
            "DTCS->DTCS"
        ]
        rf.valid_modes = ["FM", "NFM"]
        rf.valid_power_levels = self.POWER_LEVELS
        rf.valid_bands = [(136000000, 174000001), (400000000, 490000001)]
        rf.valid_characters = self.VALID_CHARSET
        rf.valid_name_length = 8
        rf.valid_duplexes = ["", "+", "-"]
        rf.valid_tuning_steps = self.VALID_TUNING_STEPS
        rf.valid_tones = self.VALID_TONES
        rf.has_dtcs = True
        rf.has_dtcs_polarity = True
        rf.valid_dtcs_codes = self.VALID_DCS
        rf.has_ctone = True
        rf.has_rx_dtcs = True
        rf.has_cross = True
        rf.has_tuning_step = True
        rf.has_bank = False
        rf.has_settings = True
        rf.memory_bounds = (1, 506)
        rf.can_odd_split = False
        rf.has_offset = True
        return rf

    def _pmr_mode(self):
        try:
            return int(self._memobj.radio_info.mode) == _PMR_MODE
        except Exception:
            return False

    def _pmr_apply(self, mem):
        """Mem adjusted to the PMR plan, or None if it must not be written."""
        n = mem.number
        if n > _PMR_LAST:
            return None             # not editable
        mem = mem.dupe()
        mem.immutable = []
        mem.empty = False
        mem.freq = _PMR_PLAN[n - 1]
        mem.mode = "NFM"            # Freenet and PMR446 are 12.5 kHz NFM only
        mem.power = self.POWER_LEVELS[0]
        mem.duplex, mem.offset = "", 0
        self._pmr_extras(mem, lock_all=False)
        return mem

    @staticmethod
    def _pmr_extras(mem, lock_all):
        """Optional Signaling / Talk Around / Reverse off and locked."""
        try:
            extras = list(mem.extra)
        except TypeError:
            return
        for e in extras:
            nm = e.get_name()
            if lock_all:
                e.value.set_mutable(False)
            elif nm in _OS_SLOT_NAMES:
                e.value.set_mutable(False)
            elif nm in ("opt_sig_mode", "reverse", "talkaround"):
                e.value.set_mutable(True)
                e.value.set_value(
                    "Off" if nm == "opt_sig_mode" else False)
                e.value.set_mutable(False)

    def _pmr_enforce_image(self):
        """Make memories 1-22 follow the PMR plan before an upload."""
        for n in range(1, _PMR_LAST + 1):
            self.set_memory(self.get_memory(n))

    def _pmr_validate(self, mem):
        msgs = []
        n = mem.number
        if n > _PMR_LAST:
            cur = self.get_memory(n)
            if any(getattr(cur, f, None) != getattr(mem, f, None) for f in
                   ("empty", "freq", "mode", "duplex", "offset", "power",
                    "tmode", "rtone", "ctone", "dtcs", "rx_dtcs", "skip",
                    "name")):
                msgs.append(chirp_common.ValidationError(
                    "European PMR mode: only memories 1-22 are used; this "
                    "memory is not editable"))
        elif not mem.empty:
            if mem.freq != _PMR_PLAN[n - 1]:
                msgs.append(chirp_common.ValidationError(
                    "European PMR mode: memory %d is fixed to %.5f MHz"
                    % (n, _PMR_PLAN[n - 1] / 1e6)))
            if mem.duplex:
                msgs.append(chirp_common.ValidationError(
                    "European PMR mode: duplex and offset are not allowed "
                    "(channels are simplex only)"))
            if mem.mode != "NFM":
                msgs.append(chirp_common.ValidationError(
                    "European PMR mode: Freenet and PMR446 channels use "
                    "12.5 kHz narrow FM, so the mode must be NFM"))
        return msgs

    def _au_mode(self):
        try:
            return int(self._memobj.radio_info.mode) == _AU_MODE
        except Exception:
            return False

    def _au_apply(self, mem):
        """Mem adjusted to the AU CB plan, or None if not to be written."""
        n = mem.number
        if n > _AU_LAST:
            return None             # 81-500, PL/PH, VFO: not editable
        if _AU_UNUSED_FIRST <= n <= _AU_UNUSED_LAST:
            self.set_chan_status(self._memobj.chans_present, n - 1, 0)
            self.set_chan_status(self._memobj.chans_scanned, n - 1, 0)
            self._memobj.memory[n - 1].fill_raw(b'\x00')
            return None             # blank and locked
        mem = mem.dupe()
        mem.immutable = []
        mem.empty = False
        mem.freq = _au_freq(n)
        mem.mode = "NFM"
        mem.tuning_step = _AU_STEP
        mem.power = self.POWER_LEVELS[0]
        if n in _AU_REPEATER_OUT and mem.duplex == "+":
            mem.offset = _AU_OFFSET
        else:
            mem.duplex, mem.offset = "", 0
        self._au_extras(mem, lock_all=False)
        return mem

    @staticmethod
    def _au_extras(mem, lock_all):
        """Force Optional Signaling off (lock all extras on read-only rows)."""
        try:
            extras = list(mem.extra)
        except TypeError:
            return
        for e in extras:
            if lock_all:
                e.value.set_mutable(False)
            elif e.get_name() in _OS_SLOT_NAMES:
                e.value.set_mutable(False)
            elif e.get_name() == "opt_sig_mode":
                e.value.set_mutable(True)
                e.value.set_value("Off")
                e.value.set_mutable(False)

    def _au_enforce_image(self):
        """Make the whole image follow the AU CB plan before an upload."""
        for n in range(1, _AU_LAST + 1):
            if _AU_UNUSED_FIRST <= n <= _AU_UNUSED_LAST:
                self._au_apply(self.get_memory(n))
            else:
                self.set_memory(self.get_memory(n))

    def _gmrs_mode(self):
        try:
            return int(self._memobj.radio_info.mode) == _GMRS_MODE
        except Exception:
            return False

    def _gmrs_apply(self, mem):
        """Return mem adjusted to the US GMRS plan (1-39); others unchanged."""
        n = mem.number
        if not 1 <= n <= 506:
            return mem
        mem = mem.dupe()
        mem.immutable = []
        if n > _GMRS_RPT_LAST:
            # 40-500 (TX disabled): no memory plan, but the frequency based
            # mode/duplex rules and "features off" still apply.
            if not mem.empty:
                if n <= _GMRS_NOTX_LAST:
                    fr = self._gmrs_freq_rule(mem.freq)
                    if fr["mode"]:
                        mem.mode = fr["mode"]
                    if fr["dup"] is not None:
                        if mem.duplex not in fr["dup"]:
                            mem.duplex, mem.offset = "", 0
                        elif mem.duplex:
                            mem.offset = _GMRS_OFFSET
                self._gmrs_features_off(mem)
            return mem
        if n <= _GMRS_FIXED_LAST:
            _name, freq, duplex, offset = _GMRS_PLAN[n - 1]
            mem.empty = False
            mem.freq, mem.duplex, mem.offset = freq, duplex, offset
            # Names are not enforced: whatever the user entered is kept.
        elif (_GMRS_RPT_FIRST <= n <= _GMRS_RPT_LAST and not mem.empty and
              mem.freq in _GMRS_RPT_OUT):
            # + 5 MHz only for the GMRS repeater frequencies themselves
            mem.duplex, mem.offset = "+", _GMRS_OFFSET
        if not mem.empty:
            if self._gmrs_simplex(n, mem.freq):
                mem.duplex, mem.offset = "", 0
                self._gmrs_bcl_off(mem)
            r = self._gmrs_rules(mem.freq, mem.duplex, mem.offset)
            if r["low"]:
                mem.power = self.POWER_LEVELS[0]
            mem.mode = "NFM" if r["nfm"] else "FM"     # by frequency
            self._gmrs_features_off(mem)
        return mem

    @staticmethod
    def _gmrs_simplex(n, freq):
        """Memories 1-22 and any channel 1-14 frequency can't be a repeater."""
        return n <= _GMRS_SIMPLEX_LAST or freq in _GMRS_LOW_FREQS

    @staticmethod
    def _gmrs_bcl_off(mem):
        """Busy Channel Lockout "Repeater" is not allowed on simplex rows."""
        try:
            extras = list(mem.extra)
        except TypeError:
            return
        for e in extras:
            if e.get_name() == "busychannellockout" and \
                    str(e.value) == "Repeater":
                was = e.value.get_mutable()
                e.value.set_mutable(True)
                e.value.set_value("Off")
                e.value.set_mutable(was)

    @staticmethod
    def _gmrs_freq_rule(freq):
        """Mode / duplex allowed for a GMRS frequency (memories 40-500).

        mode: "NFM" for channels 8-14 (467 MHz), "FM" for every other GMRS
        frequency, None for non-GMRS frequencies.  dup: duplex values allowed,
        always with a 5 MHz offset: channel 1-14 frequencies are simplex only,
        the 462.550-462.725 MHz repeater outputs allow simplex or +, the
        467.550-467.725 MHz repeater inputs allow simplex or -; None means no
        restriction (not a GMRS frequency).
        """
        mode = dup = None
        if freq in _GMRS_ALL_FREQS:
            mode = "NFM" if freq in _GMRS_NFM_FREQS else "FM"
            if freq in _GMRS_LOW_FREQS:
                dup = ("",)
            elif freq in _GMRS_RPT_OUT:
                dup = ("", "+")
            else:
                dup = ("", "-")
        return {"mode": mode, "dup": dup}

    @staticmethod
    def _gmrs_rules(freq, duplex, offset):
        """Frequency based GMRS rules for a memory (RX or TX frequency)."""
        tx = freq
        if duplex == "+":
            tx = freq + offset
        elif duplex == "-":
            tx = freq - offset
        return {
            "feat": freq in _GMRS_ALL_FREQS or tx in _GMRS_ALL_FREQS,
            "low": freq in _GMRS_LOW_FREQS,
            "nfm": freq in _GMRS_NFM_FREQS,
            "notx": freq in _GMRS_NFM_FREQS,
        }

    @staticmethod
    def _gmrs_features_off(mem):
        """Force Optional Signaling, Scramble, Reverse, Talk Around off."""
        try:
            extras = list(mem.extra)
        except TypeError:
            return
        for e in extras:
            nm = e.get_name()
            if nm in _OS_SLOT_NAMES:
                e.value.set_mutable(False)
                continue
            if nm not in _GMRS_FEATURES_OFF:
                continue
            was = e.value.get_mutable()
            e.value.set_mutable(True)
            e.value.set_value(
                False if nm in ("reverse", "talkaround") else "Off")
            e.value.set_mutable(was)

    def _gmrs_raw_ok(self, _mem, n=999):
        """True if raw record _mem already meets the frequency based rules."""
        _d = int(_mem.duplex)
        if int(_mem.reverse) or int(_mem.talkaround) or int(_mem.scrambler):
            return False        # features are off on every memory
        if n > _GMRS_RPT_LAST:
            fr = self._gmrs_freq_rule(self._bcd_x10(_mem.freq))
            if fr["mode"] and int(_mem.channel_width) != (
                    1 if fr["mode"] == "NFM" else 0):
                return False
            if fr["dup"] is not None:
                dup = {2: "-", 3: "+"}.get(_d, "")
                if dup not in fr["dup"] or (
                        dup and self._bcd_x10(_mem.tx_offset) != _GMRS_OFFSET):
                    return False
            return True
        if self._gmrs_simplex(n, self._bcd_x10(_mem.freq)) and (
                _d != 0 or self._bcd_x10(_mem.tx_offset) or
                int(_mem.busychannellockout) == 1):
            return False
        r = self._gmrs_rules(self._bcd_x10(_mem.freq),
                             {2: "-", 3: "+"}.get(_d, ""),
                             self._bcd_x10(_mem.tx_offset))
        if r["low"] and int(_mem.txpower) != 0:
            return False
        if int(_mem.channel_width) != (1 if r["nfm"] else 0):
            return False
        if r["notx"] and int(_mem.tx_off) != 1:
            return False
        return True

    def _gmrs_enforce_image(self):
        """Make the whole image follow the US GMRS rules before an upload."""
        for n in range(1, _GMRS_NOTX_LAST + 1):
            _mem = self._memobj.memory[n - 1]
            present = self.get_chan_status(self._memobj.chans_present, n - 1)
            if n <= _GMRS_FIXED_LAST:
                _name, freq, duplex, offset = _GMRS_PLAN[n - 1]
                want_dup = 3 if duplex else 0
                if not (present and self._gmrs_raw_ok(_mem, n) and
                        self._bcd_x10(_mem.freq) == freq and
                        int(_mem.duplex) == want_dup and
                        self._bcd_x10(_mem.tx_offset) == offset):
                    self.set_memory(self.get_memory(n))
                continue
            if not present:
                continue
            if _GMRS_RPT_FIRST <= n <= _GMRS_RPT_LAST and \
                    self._bcd_x10(_mem.freq) in _GMRS_RPT_OUT and (
                    int(_mem.duplex) != 3 or
                    self._bcd_x10(_mem.tx_offset) != _GMRS_OFFSET):
                self.set_memory(self.get_memory(n))
            elif not self._gmrs_raw_ok(_mem, n):
                self.set_memory(self.get_memory(n))
            if n >= _GMRS_NOTX_FIRST:
                _mem.tx_off = 1
        # PL1/PH1/PL2/PH2 and VFO1/VFO2 also have the four features off
        for n in range(501, 507):
            _mem = (self._memobj.memory[n - 1] if n <= 504
                    else self._memobj.vfo[n - 505])
            if int(_mem.reverse) or int(_mem.talkaround) or \
                    int(_mem.scrambler):
                self.set_memory(self.get_memory(n))

    def _au_validate(self, mem):
        msgs = []
        n = mem.number
        if n > _AU_LAST:
            cur = self.get_memory(n)
            if any(getattr(cur, f, None) != getattr(mem, f, None) for f in
                   ("empty", "freq", "mode", "duplex", "offset", "power",
                    "tmode", "rtone", "ctone", "dtcs", "rx_dtcs", "skip")):
                msgs.append(chirp_common.ValidationError(
                    "Australian UHF CB mode: only memories 1-80 are used; "
                    "this memory is not editable"))
        elif _AU_UNUSED_FIRST <= n <= _AU_UNUSED_LAST:
            if not mem.empty:
                msgs.append(chirp_common.ValidationError(
                    "Australian UHF CB mode: memories 61-63 are not used"))
        elif not mem.empty:
            if mem.freq != _au_freq(n):
                msgs.append(chirp_common.ValidationError(
                    "Australian UHF CB mode: memory %d is fixed to %.4f MHz"
                    % (n, _au_freq(n) / 1e6)))
            if n in _AU_REPEATER_OUT:
                # Any offset typed with duplex + is replaced by 0.750 MHz on
                # save (the offset cell is not locked, so editing duplex or
                # offset in the grid never raises an error); only "-" is bad.
                if mem.duplex == "-":
                    msgs.append(chirp_common.ValidationError(
                        "Australian UHF CB mode: duplex - is not allowed on "
                        "repeater channel %d; use simplex or duplex + "
                        "(0.750 MHz offset)" % n))
            elif mem.duplex or mem.offset:
                msgs.append(chirp_common.ValidationError(
                    "Australian UHF CB mode: channel %d is not a repeater "
                    "channel (duplex/offset only on 1-8 and 41-48)" % n))
        return msgs

    def validate_memory(self, mem):
        msgs = self._validate_memory_inner(mem)
        msgs += self._sql_warnings(mem)
        msgs += self._ptt_id_warnings(mem)
        msgs += self._rev_ta_warnings(mem)
        msgs += self._exclusive_warnings(mem)
        return msgs

    @staticmethod
    def _sql_auto(cur, rx, opt):
        """Squelch Mode the radio should hold for a channel.

        rx  -- the channel has a receive CTCSS/DCS tone
        opt -- Optional Signaling is DTMF, 2Tone or 5Tone
        cur -- the stored Squelch Mode index, kept when it is already valid

        neither          -> Carrier (0)
        rx tone only     -> CTCSS/DCS (1)
        opt only         -> Optional Signaling (2)
        both             -> CTCSS/DCS and Optional Signaling (3); an existing
                            CTCSS/DCS or Optional Signaling (4) is kept
        """
        if opt and rx:
            return cur if cur in (3, 4) else 3
        if opt:
            return 2
        return 1 if rx else 0

    _EXCL_NAMES = ("Compander", "Noise Cancellation", "Optional Signaling",
                   "Scramble")
    # Pairs of features that can't be on together.  Scramble conflicts with
    # Noise Cancellation and Optional Signaling, but not with Compander.
    _EXCL_PAIRS = ((0, 1), (0, 2), (1, 2), (1, 3), (2, 3))

    @classmethod
    def _exclusive_plan(cls, now, old):
        """For each conflicting pair that is on, the one just changed wins
        and the other is turned off.  If both changed, or neither did (e.g.
        an image that already has both on), nothing is guessed: the pair is
        left as it is.  Returns (set of feature indexes to turn off,
        list of (a, b, winner_or_None))."""
        off, found = set(), []
        for a, b in cls._EXCL_PAIRS:
            if not (now[a] and now[b]):
                continue
            a_chg, b_chg = bool(now[a]) != bool(
                old[a]), bool(now[b]) != bool(old[b])
            if a_chg and not b_chg:
                off.add(b)
                found.append((a, b, a))
            elif b_chg and not a_chg:
                off.add(a)
                found.append((a, b, b))
            else:
                found.append((a, b, None))
        return off, found

    @staticmethod
    def _feature_state(_m):
        """(Compander, Noise Cancellation, Optional Signaling, Scramble)
        as on/off from a memory record."""
        return (bool(int(_m.compander)), bool(int(_m.nc)),
                bool(int(_m.scrambler) & 0x0F),
                bool((int(_m.scrambler) >> 4) & 0x0F))

    def _exclusive_warnings(self, mem):
        """Warn about Compander / Noise Cancellation / Optional Signaling /
        Scramble combinations that can't be on together."""
        if mem.empty:
            return []
        try:
            now = (bool(mem.extra["compander"].value),
                   bool(mem.extra["nc"].value),
                   str(mem.extra["opt_sig_mode"].value) != "Off",
                   str(mem.extra["scrambler_mode"].value) != "Off")
        except (KeyError, IndexError, TypeError, AttributeError):
            return []
        old = (False,) * 4
        if 1 <= mem.number <= 500 and self.get_chan_status(
                self._memobj.chans_present, mem.number - 1):
            old = self._feature_state(self._memobj.memory[mem.number - 1])
        msgs = []
        for a, b, win in self._exclusive_plan(now, old)[1]:
            na, nb = self._EXCL_NAMES[a], self._EXCL_NAMES[b]
            if win is None:
                msgs.append(chirp_common.ValidationWarning(
                    "%s and %s can't be on at the same time. They are "
                    "saved as they are and the radio decides what to do."
                    % (na, nb)))
            else:
                lose = nb if win == a else na
                msgs.append(chirp_common.ValidationWarning(
                    "%s and %s can't be on at the same time. When this row "
                    "is saved %s stays on and %s is turned off."
                    % (na, nb, self._EXCL_NAMES[win], lose)))
        return msgs

    def _rev_ta_warnings(self, mem):
        """Warn when Reverse and Talk Around are both on (only one can be)."""
        if mem.empty:
            return []
        try:
            rev = bool(mem.extra["reverse"].value)
            ta = bool(mem.extra["talkaround"].value)
        except (KeyError, IndexError, TypeError, AttributeError):
            return []
        if not (rev and ta):
            return []
        old_rev = old_ta = False
        if 1 <= mem.number <= 500 and self.get_chan_status(
                self._memobj.chans_present, mem.number - 1):
            _old = self._memobj.memory[mem.number - 1]
            old_rev, old_ta = bool(int(_old.reverse)), bool(
                int(_old.talkaround))
        if (rev != old_rev) == (ta != old_ta):
            return [chirp_common.ValidationWarning(
                "Reverse and Talk Around are both on, but only one of them "
                "can be selected. Turn one of them off; this row is saved "
                "as it is.")]
        keep, drop = (("Reverse", "Talk Around") if rev != old_rev
                      else ("Talk Around", "Reverse"))
        return [chirp_common.ValidationWarning(
            "Reverse and Talk Around are both on, but only one of them can "
            "be selected. When this row is saved %s stays on and %s is "
            "turned off." % (keep, drop))]

    def _ptt_id_warnings(self, mem):
        """Warn when DTMF PTT ID and 5Tone PTT ID are both not Off (the
        CPS allows only one)."""
        if mem.empty:
            return []
        try:
            dtmf = str(mem.extra["tone_id"].value)
            five = str(mem.extra["fivetone_ptt_id"].value)
        except (KeyError, IndexError, TypeError, AttributeError):
            return []
        if dtmf == "Off" or five == "Off":
            return []
        old_d = old_f = 0
        if 1 <= mem.number <= 500 and self.get_chan_status(
                self._memobj.chans_present, mem.number - 1):
            old = int(self._memobj.memory[mem.number - 1].tone_id)
            old_d, old_f = old & 0x0F, (old >> 4) & 0x0F
        try:
            f_changed = _TID_OPTIONS.index(five) != old_f
            d_changed = _TID_OPTIONS.index(dtmf) != old_d
        except ValueError:
            f_changed = d_changed = False
        if f_changed == d_changed:
            return [chirp_common.ValidationWarning(
                "DTMF PTT ID is \"%s\" and 5Tone PTT ID is \"%s\", but only "
                "one of them can be set to something other than Off. Set "
                "one of them to Off; this row is saved as it is."
                % (dtmf, five))]
        keep, drop = (("5Tone PTT ID", "DTMF PTT ID") if f_changed
                      else ("DTMF PTT ID", "5Tone PTT ID"))
        return [chirp_common.ValidationWarning(
            "DTMF PTT ID is \"%s\" and 5Tone PTT ID is \"%s\", but only one "
            "of them can be set to something other than Off. When this row "
            "is saved %s stays and %s is set to Off."
            % (dtmf, five, keep, drop))]

    def _sql_warnings(self, mem):
        """Warn when the Squelch Mode column does not fit the receive tone
        and Optional Signaling settings.  A value that is just what is
        stored is not flagged: set_memory() corrects it on the next edit."""
        if mem.empty:
            return []
        try:
            rx = bool(chirp_common.split_tone_encode(mem)[1][0])
            sql = str(mem.extra["sql_mode"].value)
            sql_idx = _SQL_MODE_OPTIONS.index(sql)
            opt = str(mem.extra["opt_sig_mode"].value)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError):
            return []       # extras not present (e.g. pasted from elsewhere)
        has_opt = opt != "Off"
        old_sql = 0
        if 1 <= mem.number <= 500 and self.get_chan_status(
                self._memobj.chans_present, mem.number - 1):
            old_sql = self._clamp(
                int(self._memobj.memory[mem.number - 1].sql_mode), 0,
                len(_SQL_MODE_OPTIONS) - 1)
        if sql_idx == old_sql:
            return []       # not a manual change; set_memory() corrects it
        fix = ("The Squelch Mode column is only shown, and can only be "
               "changed, when View > Show extra fields is enabled.")
        if not has_opt:
            if sql_idx >= _SQL_OPTSIG_FIRST:
                return [chirp_common.ValidationWarning(
                    "Squelch Mode is \"%s\" but Optional Signaling is Off, "
                    "so the radio has no signaling to listen for. Pick an "
                    "entry in the Optional Signaling column, or set Squelch "
                    "Mode to Carrier or CTCSS/DCS." % sql)]
            if rx and sql_idx == 0:
                return [chirp_common.ValidationWarning(
                    "Receive tone is set but Squelch Mode is Carrier; the "
                    "radio will not use CTCSS/DCS squelch on receive, and "
                    "the next edit of this row will switch it back to "
                    "CTCSS/DCS. " + fix)]
            return []
        if rx and sql_idx not in (3, 4):
            return [chirp_common.ValidationWarning(
                "Optional Signaling is %s and a receive tone is set, so "
                "Squelch Mode should be \"CTCSS/DCS and Optional Signaling\" "
                "or \"CTCSS/DCS or Optional Signaling\", not \"%s\". The "
                "next edit of this row will set it to \"CTCSS/DCS and "
                "Optional Signaling\". %s" % (opt, sql, fix))]
        if not rx and sql_idx != 2:
            return [chirp_common.ValidationWarning(
                "Optional Signaling is %s and there is no receive tone, so "
                "Squelch Mode should be \"Optional Signaling\", not \"%s\". "
                "The next edit of this row will set it. %s"
                % (opt, sql, fix))]
        return []

    def _validate_memory_inner(self, mem):
        """Return warnings for any constraint mismatches.

        The base class already validates frequency against the bands declared
        in get_features().  Radio-specific checks are added here.

        Squelch Mode check (warning only, never blocks anything): a channel
        with a receive tone that is set to Carrier squelch will open on any
        signal, so the tone is effectively ignored on receive.  set_memory()
        stores every channel with a receive tone as CTCSS/DCS, so this only
        applies when the Squelch Mode column was changed to Carrier by hand
        on a channel the radio holds as CTCSS/DCS.  A Carrier value that is
        simply what is stored (a new row, or a mismatch from a download) is
        corrected when the row is saved and is not reported.
        """
        if mem.number > 500 and not mem.freq:
            # Erased PL/PH scan-limit or VFO record: nothing to validate.
            return []
        msgs = super().validate_memory(mem)
        if self._au_mode():
            msgs += self._au_validate(mem)
            return msgs
        if self._pmr_mode():
            msgs += self._pmr_validate(mem)
            return msgs
        if mem.empty:
            return msgs
        if self._gmrs_mode():
            if 1 <= mem.number <= _GMRS_FIXED_LAST:
                _gname, _gfreq = _GMRS_PLAN[mem.number - 1][:2]
                if mem.freq != _gfreq:
                    msgs.append(chirp_common.ValidationError(
                        "US GMRS mode: memory %d is fixed to %s (%.4f MHz)"
                        % (mem.number, _gname, _gfreq / 1e6)))
            if mem.number <= _GMRS_RPT_LAST and self._gmrs_simplex(
                    mem.number, mem.freq):
                _bcl = ""
                try:
                    _bcl = str(mem.extra["busychannellockout"].value)
                except (KeyError, IndexError, TypeError, AttributeError):
                    pass
                if mem.duplex or mem.offset or _bcl == "Repeater":
                    msgs.append(chirp_common.ValidationError(
                        "US GMRS mode: GMRS channel %s cannot be a repeater "
                        "(no duplex/offset, no Repeater busy lockout)" % (
                            "memories 1-22" if mem.number <= 22 else
                            "frequencies 1-14")))
            if _GMRS_RPT_LAST < mem.number <= _GMRS_NOTX_LAST:
                _fr = self._gmrs_freq_rule(mem.freq)
                if _fr["mode"] and mem.mode != _fr["mode"]:
                    msgs.append(chirp_common.ValidationError(
                        "US GMRS mode: %.4f MHz must use %s (NFM is only for "
                        "the 467 MHz channels 8-14, 467.5625-467.7125 MHz; "
                        "every other GMRS frequency uses FM)"
                        % (mem.freq / 1e6, _fr["mode"])))
                if _fr["dup"] is not None and (
                        mem.duplex not in _fr["dup"] or
                        (mem.duplex and mem.offset not in (0, _GMRS_OFFSET))):
                    _ok = {("",): "simplex only",
                           ("", "+"): "simplex or duplex + with a 5 MHz "
                                      "offset",
                           ("", "-"): "simplex or duplex - with a 5 MHz "
                                      "offset"}[_fr["dup"]]
                    msgs.append(chirp_common.ValidationError(
                        "US GMRS mode: %.4f MHz allows %s (found duplex "
                        "%s, offset %.3f MHz)" % (
                            mem.freq / 1e6, _ok, mem.duplex or "none",
                            mem.offset / 1e6)))
            if mem.number <= _GMRS_RPT_LAST:
                _want = "NFM" if mem.freq in _GMRS_NFM_FREQS else "FM"
                if mem.mode != _want:
                    msgs.append(chirp_common.ValidationError(
                        "US GMRS mode: %.4f MHz must use %s (NFM is only for "
                        "the 467 MHz channels 8-14, 467.5625-467.7125 MHz; "
                        "every other GMRS frequency uses FM)"
                        % (mem.freq / 1e6, _want)))
            if _GMRS_RPT_FIRST <= mem.number <= _GMRS_RPT_LAST:
                if mem.freq not in _GMRS_RPT_OUT:
                    msgs.append(chirp_common.ValidationError(
                        "US GMRS mode: memories %d-%d must use a GMRS "
                        "repeater output frequency, 462.550 to 462.725 MHz "
                        "in 25 kHz steps (repeaters 15R-22R)"
                        % (_GMRS_RPT_FIRST, _GMRS_RPT_LAST)))
        return msgs

    def sync_in(self):
        self._mmap = do_download(self)
        self.process_mmap()

    def sync_out(self):
        if self._gmrs_mode():
            self._gmrs_enforce_image()
        if self._au_mode():
            self._au_enforce_image()
        if self._pmr_mode():
            self._pmr_enforce_image()
        do_upload(self)

    def process_mmap(self):
        # Images saved by older layouts of this driver (and by the stock CHIRP
        # driver) are shorter than _image_size. Zero-pad so every struct in
        # MEM_FORMAT is fully backed by data; otherwise reading a field that
        # lies past the end of the file raises (e.g. fivetone_common).
        if len(self._mmap) < self._image_size:
            LOG.warning(
                "Image is %d bytes, expected %d: it was saved by an older "
                "layout. Missing regions are zero-filled; download from the "
                "radio before uploading.",
                len(self._mmap), self._image_size)
            self._mmap = memmap.MemoryMapBytes(
                bytes(self._mmap.get_packed()) +
                b'\x00' * (self._image_size - len(self._mmap)))
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def get_raw_memory(self, number):
        if number <= 504:
            return repr(self._memobj.memory[number - 1])
        return repr(self._memobj.vfo[number - 505])

    # ── Friendly messages for locked (immutable) memory fields ──────────────
    _FIELD_LABELS = {
        "empty": "Delete/Empty", "freq": "Frequency", "name": "Name",
        "tmode": "Tone mode", "rtone": "Tone", "ctone": "Tone squelch",
        "dtcs": "DTCS code", "rx_dtcs": "RX DTCS code",
        "dtcs_polarity": "DTCS polarity", "cross_mode": "Cross mode",
        "duplex": "Duplex", "offset": "Offset", "mode": "Mode",
        "tuning_step": "Tune step", "skip": "Skip", "power": "Power",
        "comment": "Comment"}

    def _lock_msg(self, field, n):
        """Explain why `field` of memory n cannot be edited."""
        label = self._FIELD_LABELS.get(field, field)
        why = ""
        if self._pmr_mode():
            if n > _PMR_LAST:
                why = ("European PMR mode only uses memories 1-22; this "
                       "memory is read-only")
            elif field in ("freq", "empty"):
                why = ("it is fixed to PMR channel %d (%.5f MHz)" % (
                    n, _PMR_PLAN[n - 1] / 1e6))
            elif field == "mode":
                why = ("Freenet and PMR446 channels are 12.5 kHz narrow FM "
                       "(NFM) only")
            elif field == "power":
                why = "PMR channels are limited to Low power"
            elif field in ("duplex", "offset"):
                why = "PMR channels are simplex only"
        elif self._au_mode():
            if n > _AU_LAST:
                why = ("Australian UHF CB mode only uses memories 1-80; this "
                       "memory is read-only")
            elif _AU_UNUSED_FIRST <= n <= _AU_UNUSED_LAST:
                why = ("memories 61-63 are not used in Australian UHF CB "
                       "mode")
            elif field in ("freq", "empty"):
                why = ("it is fixed to the standard UHF CB channel %d "
                       "(%.4f MHz)" % (n, _au_freq(n) / 1e6))
            elif field == "power":
                why = "UHF CB is limited to 5 W, so power is fixed to Low"
            elif field == "mode":
                why = "all UHF CB channels use NFM"
            elif field == "tuning_step":
                why = "all UHF CB channels use a 12.5 kHz tune step"
            elif field in ("duplex", "offset"):
                why = ("only the repeater channels 1-8 and 41-48 can use "
                       "duplex")
        elif self._gmrs_mode():
            if n <= _GMRS_FIXED_LAST and field in ("freq", "empty"):
                why = ("it is fixed to GMRS memory %d (%.4f MHz)" % (
                    n, _GMRS_PLAN[n - 1][1] / 1e6))
            elif field in ("duplex", "offset"):
                if n > _GMRS_RPT_LAST:
                    why = ("GMRS channel 1-14 frequencies (462.5625-462.7125 "
                           "and 467.5625-467.7125 MHz) are simplex only")
                elif n <= _GMRS_SIMPLEX_LAST:
                    why = "GMRS channels 1-22 are simplex only"
                else:
                    why = ("GMRS repeaters always use duplex + with a 5 MHz "
                           "offset")
            elif field == "power":
                why = "GMRS channels 1-14 are limited to Low power"
            elif field == "mode":
                why = ("GMRS channels 8-14 (467.5625-467.7125 MHz) must use "
                       "NFM and every other GMRS frequency must use FM")
            elif field in ("reverse", "talkaround", "scrambler_mode",
                           "opt_sig_mode"):
                why = "this feature is disabled in US GMRS mode"
        if why:
            return "%s cannot be edited on memory %d: %s." % (label, n, why)
        return "%s cannot be edited on memory %d." % (label, n)

    def check_set_memory_immutable(self, existing, new):
        for field in existing.immutable:
            if getattr(existing, field) != getattr(new, field):
                raise chirp_common.ImmutableValueError(
                    self._lock_msg(field, existing.number))

    def get_memory(self, number):
        mem = self._get_memory(number)
        if mem.immutable:
            mem.__dict__["_lock_msgs"] = {
                f: self._lock_msg(f, number) for f in mem.immutable}
        return mem

    def _get_memory(self, number):
        mem = _LockMemory()
        mem.number = number

        if 0 < number <= 500:
            _mem = self._memobj.memory[number - 1]
            _mem_chans_scanned = self._memobj.chans_scanned
            _mem_chans_present = self._memobj.chans_present
            mem.empty = not self.get_chan_status(
                _mem_chans_present, mem.number - 1)
            if self._gmrs_mode() and number <= _GMRS_FIXED_LAST:
                mem.empty = False       # fixed GMRS channel, always present
            mem.skip = '' if self.get_chan_status(
                _mem_chans_scanned, mem.number - 1) else 'S'
            _name = "".join(c for c in str(_mem.name)
                            if c in self.VALID_CHARSET)
            mem.name = _name.rstrip()

        elif number <= 504:
            # PL1/PH1/PL2/PH2 — VFO A/B scan-range limits, shown in the CPS
            # Memories grid between channel 500 and VFO1. Same memory[] array
            # and 32-byte record format as regular channels (index = number-1);
            # trace-confirmed always "present" and not scannable, so those two
            # flags plus the display name are fixed, matching how the VFO rows
            # below are also always-present with a fixed label. Every other
            # field (freq, tone, duplex, offset, power, mem.extra settings)
            # goes through the exact same code path as a normal channel.
            _mem = self._memobj.memory[number - 1]
            mem.empty = False
            mem.skip = ""
            mem.name = _PLPH_NAMES[number]
            mem.immutable = ["empty", "skip", "name"]

        else:
            _mem = self._memobj.vfo[number - 505]
            mem.name = f"VFO-{number - 504}"
            mem.skip = ""
            mem.immutable = ["empty", "skip", "name"]

        _pmr_absent = False
        if self._pmr_mode():
            if number > _PMR_LAST:
                if mem.empty:
                    mem.immutable = list(_AU_ALL_FIELDS)  # not editable
            else:
                _pmr_absent = mem.empty
                mem.empty = False                         # fixed channel

        if self._au_mode():
            if number > _AU_LAST:
                if mem.empty:
                    mem.immutable = list(_AU_ALL_FIELDS)  # not editable
            elif _AU_UNUSED_FIRST <= number <= _AU_UNUSED_LAST:
                mem.empty = True                          # blank and locked
                mem.immutable = list(_AU_ALL_FIELDS)
            else:
                mem.empty = False                         # fixed channel

        if mem.empty:
            return mem

        mem.freq = self._bcd_x10(_mem.freq)
        mem.power = self.POWER_LEVELS[
            self._clamp(int(_mem.txpower), 0, len(self.POWER_LEVELS) - 1)]
        mem.mode = "FM" if _mem.channel_width == 0 else "NFM"
        self.get_tones(_mem, mem)
        self.get_duplex(_mem, mem)
        mem.offset = self._bcd_x10(_mem.tx_offset)
        if not mem.freq:
            # Erased record (no valid frequency): show it as blank simplex.
            mem.duplex = ''
            mem.offset = 0
        mem.tuning_step = self.VALID_TUNING_STEPS[
            self._clamp(int(_mem.step), 0, len(self.VALID_TUNING_STEPS) - 1)]

        if self._pmr_mode():
            if number > _PMR_LAST:
                mem.immutable = list(_AU_ALL_FIELDS)      # not editable
            else:
                mem.freq = _PMR_PLAN[number - 1]
                mem.mode = "NFM"
                mem.power = self.POWER_LEVELS[0]
                mem.duplex, mem.offset = "", 0
                if _pmr_absent:
                    # CPS default for a channel the radio doesn't hold yet
                    mem.tuning_step = 12.5
                mem.immutable = ["empty", "freq", "mode", "power", "duplex",
                                 "offset"]
        if self._au_mode() and number > _AU_LAST:
            mem.immutable = list(_AU_ALL_FIELDS)          # not editable
        if self._au_mode() and number <= _AU_LAST:
            mem.freq = _au_freq(number)
            mem.mode = "NFM"
            mem.tuning_step = _AU_STEP
            mem.power = self.POWER_LEVELS[0]
            _imm = ["empty", "freq", "power", "mode", "tuning_step"]
            # Offset stays editable on repeater rows (the grid changes it when
            # duplex is edited); any value is replaced by 0.750 MHz on save.
            if number in _AU_REPEATER_OUT and mem.duplex == "+":
                mem.offset = _AU_OFFSET
            else:
                mem.duplex, mem.offset = "", 0
                if number not in _AU_REPEATER_OUT:
                    _imm += ["duplex", "offset"]
            mem.immutable = _imm

        if self._gmrs_mode():
            if number <= _GMRS_FIXED_LAST:
                _gname, mem.freq, mem.duplex, mem.offset = _GMRS_PLAN[
                    number - 1
                ]
                mem.immutable = ["empty", "freq", "duplex", "offset"]
            elif (_GMRS_RPT_FIRST <= number <= _GMRS_RPT_LAST and
                  mem.freq in _GMRS_RPT_OUT):
                # GMRS repeater frequency: always + duplex, 5 MHz offset
                mem.duplex, mem.offset = "+", _GMRS_OFFSET
                mem.immutable = ["duplex", "offset"]

        _gr = None
        if self._gmrs_mode() and number <= _GMRS_RPT_LAST:
            _gr = self._gmrs_rules(mem.freq, mem.duplex, mem.offset)
            _imm = list(mem.immutable)
            mem.immutable = []
            if _gr["low"]:
                mem.power = self.POWER_LEVELS[0]
                _imm.append("power")
            mem.mode = "NFM" if _gr["nfm"] else "FM"   # by frequency
            _imm.append("mode")
            if self._gmrs_simplex(number, mem.freq):
                mem.duplex, mem.offset = "", 0
                _imm += [f for f in ("duplex", "offset") if f not in _imm]
            mem.immutable = _imm
        if self._gmrs_mode() and _GMRS_RPT_LAST < number <= _GMRS_NOTX_LAST:
            _fr = self._gmrs_freq_rule(mem.freq)
            _imm = list(mem.immutable)
            mem.immutable = []
            if _fr["mode"]:
                mem.mode = _fr["mode"]
                _imm.append("mode")
            if _fr["dup"] is not None:
                if mem.duplex not in _fr["dup"]:
                    mem.duplex, mem.offset = "", 0
                elif mem.duplex:
                    mem.offset = _GMRS_OFFSET
                if _fr["dup"] == ("",):
                    _imm += ["duplex", "offset"]
            mem.immutable = _imm
        _gmrs_notx = self._gmrs_mode() and (
            _GMRS_NOTX_FIRST <= number <= _GMRS_NOTX_LAST or
            (_gr is not None and _gr["notx"]))
        if _gmrs_notx or not self.is_tx_allowed(mem.freq):
            # Do NOT write _mem.tx_off here (dev note: do not modify input in
            # read paths). Coerce the displayed value using a local variable;
            # set_memory() enforces the constraint on write.
            _effective_tx_off = True
        else:
            _effective_tx_off = bool(_mem.tx_off)

        mem.extra = RadioSettingGroup("Extra", "extra")

        rstype = RadioSettingValueBoolean(_effective_tx_off)
        rs = RadioSetting("tx_off", "TX Disable", rstype)
        mem.extra.append(rs)

        bcl_options = ['Off', 'Repeater', 'Busy']
        _current = self._clamp(int(_mem.busychannellockout), 0,
                               len(bcl_options) - 1)
        rstype = RadioSettingValueList(bcl_options, current_index=_current)
        rs = RadioSetting("busychannellockout",
                          "Busy Channel Lockout", rstype)
        mem.extra.append(rs)

        rstype = RadioSettingValueBoolean(_mem.talkaround)
        rs = RadioSetting("talkaround", "Talk Around", rstype)
        mem.extra.append(rs)

        rstype = RadioSettingValueBoolean(_mem.reverse)
        rs = RadioSetting("reverse", "Reverse", rstype)
        mem.extra.append(rs)

        rstype = RadioSettingValueBoolean(_mem.compander)
        rs = RadioSetting("compander", "Compander", rstype)
        mem.extra.append(rs)

        rstype = RadioSettingValueBoolean(_mem.nc)
        rs = RadioSetting("nc", "Noise Cancellation", rstype)
        mem.extra.append(rs)

        # ── Scramble ─────────────────────────────────────────────────
        # scrambler byte = mode_index << 4; mode 12 = Edit (uses scramhz Hz)
        _scr_mode = self._clamp(int(_mem.scrambler) >>
                                4, 0, _SCRAMBLE_EDIT_IDX)
        rstype = RadioSettingValueList(
            SCRAMBLE_MODES, current_index=_scr_mode)
        rs = RadioSetting("scrambler_mode", "Scramble", rstype)
        rs.set_doc(
            "Off = disabled; 1-11 = preset; Edit = custom frequency (set"
            " Scramble Hz)"
        )
        mem.extra.append(rs)

        _scr_raw = int(_mem.scramhz)
        _scr_hz = _scr_raw if 1300 <= _scr_raw <= 4100 else 3300
        rstype = RadioSettingValueInteger(
            minval=1300, maxval=4100, current=_scr_hz)
        if _scr_mode != _SCRAMBLE_EDIT_IDX:
            rstype.set_mutable(False)
        rs = RadioSetting("scrambler_hz", "Scramble Hz", rstype)
        rs.set_doc(
            "Custom scramble frequency in Hz (only used when Scramble = Edit)."
            " Range: 1300-4100, default: 3300"
        )
        mem.extra.append(rs)

        # ── Optional Signaling ────────────────────────────────────────
        # Mode plus one slot column per mode; see OPT_SIG_MODES above for
        # the storage locations.  Every slot column shows the stored value
        # whatever the mode is.
        _opt_sig = self._clamp(int(_mem.scrambler) & 0x0F, 0, 3)
        rs = RadioSetting("opt_sig_mode", "Optional Signaling (OS)",
                          RadioSettingValueList(OPT_SIG_MODES,
                                                current_index=_opt_sig))
        mem.extra.append(rs)
        rs = RadioSetting("os_dtmf", "OS-DTMF", RadioSettingValueList(
            OS_DTMF_OPTIONS, current_index=self._clamp(
                (int(_mem.specdcs) >> 4) & 0x0F, 0, 15)))
        rs.set_doc("DTMF memory used when Optional Signaling is DTMF")
        mem.extra.append(rs)
        rs = RadioSetting("os_2tone", "OS-2TONE", RadioSettingValueList(
            OS_2TONE_OPTIONS, current_index=self._clamp(
                int(_mem.twotone_slot), 0, 31)))
        rs.set_doc("2Tone slot used when Optional Signaling is 2Tone")
        mem.extra.append(rs)
        rs = RadioSetting("os_5tone", "OS-5TONE", RadioSettingValueList(
            OS_5TONE_OPTIONS, current_index=self._clamp(
                int(_mem.fivetone_slot), 0, 99)))
        rs.set_doc("5Tone slot used when Optional Signaling is 5Tone")
        mem.extra.append(rs)

        tid_options = ['Off', 'Begin', 'End', "Both"]
        _current = int(_mem.tone_id) & 0x0F  # DTMF PTT ID in low nibble only
        rstype = RadioSettingValueList(tid_options, current_index=_current)
        rs = RadioSetting("tone_id", "DTMF PTT ID", rstype)
        mem.extra.append(rs)

        # 5Tone PTT ID stored in high nibble of tone_id byte.
        # Independent of Optional Signaling — always editable, since the two
        # settings occupy separate bytes (tone_id vs scrambler) and are
        # unrelated features on the radio.
        _5t_tid = self._clamp((int(_mem.tone_id) >> 4) & 0x0F, 0, 3)
        rstype = RadioSettingValueList(_TID_OPTIONS, current_index=_5t_tid)
        rs = RadioSetting("fivetone_ptt_id", "5Tone PTT ID", rstype)
        mem.extra.append(rs)

        # ── Special DCS ───────────────────────────────────────────────
        # Low nibble of specdcs (high nibble = DTMF opt-sig slot).
        # 0=Standard DCS  1=Self-Define 0  2=Self-Define 1  3=Self-Define 2
        _SPECDCS_OPTS = ['Standard DCS', 'Self-Define 0',
                         'Self-Define 1', 'Self-Define 2']
        _specdcs_val = self._clamp(int(_mem.specdcs) & 0x0F, 0, 3)
        rstype = RadioSettingValueList(
            _SPECDCS_OPTS, current_index=_specdcs_val)
        rs = RadioSetting("specdcs_mode", "Special DCS", rstype)
        mem.extra.append(rs)

        # ── Squelch Mode ──────────────────────────────────────────────
        # sql_mode byte: 0 = Carrier, 1 = CTCSS/DCS, 2-4 = the Optional
        # Signaling choices (all confirmed, see _SQL_MODE_OPTIONS).
        # set_memory() sets 0/1 automatically when a receive tone is
        # added/removed; selecting a different value here overrides it.
        # Shows the stored value.
        rstype = RadioSettingValueList(
            _SQL_MODE_OPTIONS,
            current_index=self._clamp(int(_mem.sql_mode), 0,
                                      len(_SQL_MODE_OPTIONS) - 1))
        rs = RadioSetting("sql_mode", "Squelch Mode", rstype)
        mem.extra.append(rs)

        if _gr is not None and self._gmrs_simplex(number, mem.freq):
            self._gmrs_bcl_off(mem)
        if self._pmr_mode():
            self._pmr_extras(mem, lock_all=number > _PMR_LAST)
        if self._au_mode():
            self._au_extras(mem, lock_all=number > _AU_LAST)
        if _gmrs_notx:
            for e in mem.extra:
                if e.get_name() == "tx_off":
                    # forced on, can't be cleared
                    e.value.set_mutable(False)
        if self._gmrs_mode():
            self._gmrs_features_off(mem)
            for e in mem.extra:
                if e.get_name() in _GMRS_FEATURES_OFF:
                    e.value.set_mutable(False)

        return mem

    def set_memory(self, mem):
        if self._pmr_mode():
            mem = self._pmr_apply(mem)
            if mem is None:
                return
        if self._au_mode():
            mem = self._au_apply(mem)
            if mem is None:
                return
        if self._gmrs_mode():
            mem = self._gmrs_apply(mem)
        if 0 < mem.number <= 500:
            _mem = self._memobj.memory[mem.number - 1]
            _mem_chans_scanned = self._memobj.chans_scanned
            _mem_chans_present = self._memobj.chans_present

            if mem.empty:
                self.set_chan_status(_mem_chans_present, mem.number - 1, 0)
                self.set_chan_status(_mem_chans_scanned, mem.number - 1, 0)
                _mem.fill_raw(b'\x00')
                return

            if not self.get_chan_status(_mem_chans_present, mem.number - 1):
                _mem.fill_raw(b'\x00')
                self.set_chan_status(_mem_chans_present, mem.number - 1, 1)
                _scan = 0 if mem.skip == 'S' else 1
                self.set_chan_status(_mem_chans_scanned, mem.number - 1, _scan)
                _mem.txpower = 2
                _mem.freq = mem.freq // 10
                _mem.tx_off = 0 if self.is_tx_allowed(mem.freq) else 1

            # Only characters in the UI charset are stored (the same set
            # get_memory() shows); anything else, e.g. unicode above U+00FF,
            # is dropped instead of raising.
            _mem.name = "".join(
                c for c in mem.name if c in self.VALID_CHARSET).ljust(8)[:8]
            _value = 0 if mem.skip == 'S' else 1
            self.set_chan_status(_mem_chans_scanned, mem.number - 1, _value)
            self.set_chan_status(_mem_chans_present, mem.number - 1, 1)

        elif mem.number <= 504:
            # PL1/PH1/PL2/PH2 — same 32-byte channel record as regular
            # channels. mem.empty/skip are immutable (always False/"") from
            # get_memory(), so just force the present/scanned bits to match
            # the trace-confirmed always-present, non-skipped state on every
            # write. mem.name is immutable here too, so the display name
            # ("PL1" etc.) is not written into the channel's raw name bytes —
            # matching the blank name field confirmed in the CPS trace.
            _mem = self._memobj.memory[mem.number - 1]
            self.set_chan_status(self._memobj.chans_present, mem.number - 1, 1)
            self.set_chan_status(self._memobj.chans_scanned, mem.number - 1, 1)

        else:
            _mem = self._memobj.vfo[mem.number - 505]

        _mem.freq = mem.freq // 10

        if mem.power:
            try:
                _mem.txpower = self.POWER_LEVELS.index(mem.power)
            except ValueError:
                # Not one of this radio's levels: keep the stored level.
                LOG.warning("Unsupported power level %r; keeping stored value",
                            mem.power)
        else:
            _mem.txpower = 0
        _mem.channel_width = 0 if mem.mode == "FM" else 1
        # Squelch Mode (sql_mode) follows the receive tone and Optional
        # Signaling; see _sql_auto().  It is worked out after the extras
        # loop below, because Optional Signaling is set there.  The only
        # exception is choosing a value in the Squelch Mode column that
        # differs from what is stored: that explicit choice is kept until
        # the next edit of the row (validate_memory() warns if it does not
        # fit the tone and signaling settings).
        _old_sql = int(_mem.sql_mode)
        _old_tid = int(_mem.tone_id)
        _old_rev = int(_mem.reverse)
        _old_ta = int(_mem.talkaround)
        _old_feat = self._feature_state(_mem)
        _sql_explicit = False
        self._set_tones(_mem, mem)
        self._set_duplex(_mem, mem)

        # Offsets are unsigned; clamp to what the 8-digit BCD field holds.
        _mem.tx_offset = max(0, min(int(mem.offset), 999_999_990)) // 10
        _mem.step = self.VALID_TUNING_STEPS.index(mem.tuning_step)

        for setting in mem.extra:
            name = setting.get_name()
            if name == "scrambler_mode":
                idx = self._clamp(
                    SCRAMBLE_MODES.index(str(setting.value)),
                    0,
                    _SCRAMBLE_EDIT_IDX,
                )
                # Preserve Optional Signaling in low nibble
                _mem.scrambler = (idx << 4) | (int(_mem.scrambler) & 0x0F)
            elif name == "scrambler_hz":
                _mem.scramhz = self._clamp(int(setting.value), 1300, 4100)
            elif name == "tone_id":
                # DTMF PTT ID: low nibble only; preserve 5Tone
                #              PTT ID in high nibble
                try:
                    tid = self._clamp(_TID_OPTIONS.index(
                        str(setting.value)), 0, 3)
                except ValueError:
                    tid = 0
                _mem.tone_id = (int(_mem.tone_id) & 0xF0) | tid
            elif name == "opt_sig_mode":
                # Low nibble of scrambler = mode; high nibble (Scramble)
                # preserved.  The slots have their own columns below.
                try:
                    sig_mode = OPT_SIG_MODES.index(str(setting.value))
                except ValueError:
                    sig_mode = 0
                _mem.scrambler = (int(_mem.scrambler) & 0xF0) | sig_mode
            elif name == "os_dtmf":
                try:
                    _slot = self._clamp(
                        OS_DTMF_OPTIONS.index(str(setting.value)), 0, 15)
                except ValueError:
                    _slot = 0
                # specdcs high nibble = DTMF slot; low nibble (Special DCS)
                # preserved
                _mem.specdcs = (int(_mem.specdcs) & 0x0F) | (_slot << 4)
            elif name == "os_2tone":
                try:
                    _mem.twotone_slot = self._clamp(
                        int(str(setting.value)), 0, 31)
                except ValueError:
                    _mem.twotone_slot = 0
            elif name == "os_5tone":
                try:
                    _mem.fivetone_slot = self._clamp(
                        int(str(setting.value)), 0, 99)
                except ValueError:
                    _mem.fivetone_slot = 0
            elif name == "fivetone_ptt_id":
                # Independent of Optional Signaling — always write the value
                # the user selected. Stored in tone_id high nibble regardless
                # of what opt_sig_mode (scrambler low nibble) is set to.
                try:
                    tid = self._clamp(_TID_OPTIONS.index(
                        str(setting.value)), 0, 3)
                except ValueError:
                    tid = 0
                _mem.tone_id = (int(_mem.tone_id) & 0x0F) | (tid << 4)
            elif name == "sql_mode":
                # Only a value that differs from what was stored is a user
                # edit; an unchanged value keeps the automatic result above.
                try:
                    _sel = _SQL_MODE_OPTIONS.index(str(setting.value))
                except ValueError:
                    _sel = _old_sql
                if _sel != _old_sql:
                    _mem.sql_mode = _sel
                    _sql_explicit = True
            elif name == "specdcs_mode":
                _SPECDCS_OPTS = ['Standard DCS', 'Self-Define 0',
                                 'Self-Define 1', 'Self-Define 2']
                try:
                    idx = self._clamp(
                        _SPECDCS_OPTS.index(str(setting.value)), 0, 3)
                except ValueError:
                    idx = 0
                # Preserve DTMF opt-sig slot in high nibble
                _mem.specdcs = (int(_mem.specdcs) & 0xF0) | idx
            else:
                setattr(_mem, name, setting.value)

        # The CPS lets only one of DTMF PTT ID (low nibble) and 5Tone PTT ID
        # (high nibble) be something other than Off.  The one the user just
        # changed wins.  If both changed, or neither did (e.g. an image that
        # already has both on), nothing is guessed: the row is left as it is.
        _tid_d = int(_mem.tone_id) & 0x0F
        _tid_f = (int(_mem.tone_id) >> 4) & 0x0F
        if _tid_d and _tid_f:
            _d_chg = _tid_d != _old_tid & 0x0F
            _f_chg = _tid_f != (_old_tid >> 4) & 0x0F
            if _f_chg and not _d_chg:
                _tid_d = 0
            elif _d_chg and not _f_chg:
                _tid_f = 0
            _mem.tone_id = (_tid_f << 4) | _tid_d

        # Compander, Noise Cancellation and Optional Signaling can't be on
        # together, and Scramble can't be on with Noise Cancellation or
        # Optional Signaling.  For
        # each such pair the one the user just changed wins; if both changed
        # or neither did, nothing is guessed and the row is left as it is.
        # Turning Optional Signaling off keeps its slot values.
        _off, _ = self._exclusive_plan(self._feature_state(_mem), _old_feat)
        if 0 in _off:
            _mem.compander = 0
        if 1 in _off:
            _mem.nc = 0
        if 2 in _off:
            _mem.scrambler = int(_mem.scrambler) & 0xF0
        if 3 in _off:
            _mem.scrambler = int(_mem.scrambler) & 0x0F

        # Reverse and Talk Around can't both be on.  The one the user just
        # changed wins; if both changed or neither did, the row is left
        # as it is.
        if int(_mem.reverse) and int(_mem.talkaround):
            _rev_chg = int(_mem.reverse) != _old_rev
            _ta_chg = int(_mem.talkaround) != _old_ta
            if _rev_chg and not _ta_chg:
                _mem.talkaround = 0
            elif _ta_chg and not _rev_chg:
                _mem.reverse = 0

        if not _sql_explicit:
            _mem.sql_mode = self._sql_auto(
                _old_sql, self._rx_tone_set(_mem),
                (int(_mem.scrambler) & 0x0F) != 0)

        _gnotx = False
        if self._gmrs_mode() and 0 < mem.number <= _GMRS_NOTX_LAST:
            _gnotx = (mem.number >= _GMRS_NOTX_FIRST or self._gmrs_rules(
                mem.freq, mem.duplex, mem.offset)["notx"])
        if not self.is_tx_allowed(mem.freq) or _gnotx:
            _mem.tx_off = 1

    def get_chan_status(self, _mem_field, chan_n):
        if chan_n < 256:
            value = _mem_field[0]['bitfield'][chan_n].get_value()
        else:
            value = _mem_field[1]['bitfield'][chan_n - 256].get_value()
        return value

    def set_chan_status(self, _mem_field, chan_n, value):
        if chan_n < 256:
            _mem_field[0]['bitfield'][chan_n].set_value(value)
        else:
            _mem_field[1]['bitfield'][chan_n - 256].set_value(value)

    def get_duplex(self, _mem, mem):
        if _mem.duplex == 0x0:
            mem.duplex = ''
        elif _mem.duplex == 0x2:
            mem.duplex = '-'
        elif _mem.duplex == 0x3:
            mem.duplex = '+'

    def _set_duplex(self, _mem, mem):
        if mem.duplex == '':
            _mem.duplex = 0x0
            _mem.tx_offset = 0
        elif mem.duplex == '-':
            _mem.duplex = 0x2
        elif mem.duplex == '+':
            _mem.duplex = 0x3

    def _decode_tone(self, raw):
        """Map a raw 16-bit tone word to (mode, value, polarity).

        0x1000+i = CTCSS index i, 0x2000+i = DCS normal, 0x3000+i = DCS
        reversed. 0xFFFF, unknown ranges and indexes past the end of the
        tables (corrupt/erased data) all read as "no tone".
        """
        raw = int(raw)
        for base, table, mode, pol in (
                (0x1000, self.VALID_TONES, "Tone", None),
                (0x2000, self.VALID_DCS, "DTCS", "N"),
                (0x3000, self.VALID_DCS, "DTCS", "R")):
            if base <= raw < base + 0x1000:
                idx = raw - base
                if idx < len(table):
                    return (mode, table[idx], pol)
                break
        return ("", 0, None)

    def get_tones(self, _mem, mem):
        rxtone = self._decode_tone(_mem.decode)
        txtone = self._decode_tone(_mem.encode)
        chirp_common.split_tone_decode(mem, txtone, rxtone)

    def _set_tones(self, _mem, mem):
        ((txmode, txval, txpol),
         (rxmode, rxval, rxpol)) = chirp_common.split_tone_encode(mem)
        if txmode == "":
            _mem.encode = 0xffff
        elif txmode == "Tone":
            _mem.encode = self.VALID_TONES.index(txval) + 0x1000
        elif txmode == "DTCS" and txpol == "N":
            _mem.encode = self.VALID_DCS.index(txval) + 0x2000
        elif txmode == "DTCS" and txpol == "R":
            _mem.encode = self.VALID_DCS.index(txval) + 0x3000
        if rxmode == "":
            _mem.decode = 0xffff
        elif rxmode == "Tone":
            _mem.decode = self.VALID_TONES.index(rxval) + 0x1000
        elif rxmode == "DTCS" and rxpol == "N":
            _mem.decode = self.VALID_DCS.index(rxval) + 0x2000
        elif rxmode == "DTCS" and rxpol == "R":
            _mem.decode = self.VALID_DCS.index(rxval) + 0x3000

    @staticmethod
    def _bcd_x10(field):
        """Return the BCD field value * 10 (CHIRP Hz units), or 0 if it holds
        invalid BCD such as the 0xFF fill of an erased record."""
        if any((b >> 4) > 9 or (b & 0x0F) > 9 for b in field.get_raw()):
            return 0
        return int(field) * 10

    @staticmethod
    def _rx_tone_set(_mem):
        """True if the channel has a receive CTCSS/DCS tone (same ranges
        get_tones() decodes)."""
        return 0x1000 <= int(_mem.decode) <= 0x31ff

    # ── Helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _str_from_mem(field):
        """Return a Python str from a bitwise char[] field, stripping NULs."""
        return ''.join(c for c in str(field) if 32 <= ord(c) < 127)

    @staticmethod
    def _dtmf_decode(field):
        """Decode a raw u8[] DTMF id field to a display string.
        The radio stores 'E' for '*' and 'F' for '#'.
        Space (0x20) is raw-memory padding, not a DTMF tone; it is
        silently skipped.
        All other unrecognised bytes (including 0x00 padding) are discarded.
        """
        out = []
        for byte in field:
            c = chr(int(byte))
            if c == 'E':
                out.append('*')
            elif c == 'F':
                out.append('#')
            elif c in '0123456789ABCD*#':
                out.append(c)
        return ''.join(out)

    @staticmethod
    def _dtmf_encode(text):
        """Encode a display string to a 16-byte list for a DTMF id field.
        '*' is stored as 'E', '#' as 'F'. All other valid chars stored as-is.
        Unrecognised characters (including space) are silently ignored.
        Zero-padded to 16 bytes.
        """
        val = []
        for c in text.upper():
            if c == '*':
                val.append(ord('E'))
            elif c == '#':
                val.append(ord('F'))
            elif c in '0123456789ABCD':
                val.append(ord(c))
        val = val[:16]
        val += [0] * (16 - len(val))
        return val

    @staticmethod
    def _clamp(val, lo, hi):
        return max(lo, min(hi, int(val)))

    @staticmethod
    def _2tone_freq_to_str(raw):
        """Display 2Tone frequency stored as LE u16 x 0.1 Hz."""
        return f"{int(raw) / 10:.1f}"

    @staticmethod
    def _2tone_freq_to_raw(text):
        """Parse 2Tone Hz text and clamp to the CPS-observed range."""
        try:
            raw = round(float(str(text).strip()) * 10)
        except (ValueError, TypeError):
            raw = 2880
        if raw == 0:
            return 0            # reset value: left as is until the user edits
        return max(2880, min(31160, raw))

    @staticmethod
    def _2tone_slot_get_freq(slot, field):
        """Return T1 or T2 frequency from the correct direct-frequency field.

        bytes[4-5] = tone1_freq  LE u16 × 0.1 Hz  (use for T1 display)
        bytes[6-7] = tone2_freq  LE u16 × 0.1 Hz  (use for T2 display)
        bytes[0-3] = period counts (round(2250000/Hz)) — NOT used for display.
        """
        # field is 'tone1_freq' or 'tone2_freq'
        return int(getattr(slot, field))

    @staticmethod
    def _2tone_slot_set_freq(slot, field, raw_freq_x10):
        """Write T1 or T2 frequency, updating BOTH the direct freq field AND
        the corresponding hardware period field (bytes[0-1] or [2-3]).

        The radio requires:
          bytes[0-1] tone1_period = round(2,250,000 / T1_Hz)
          bytes[2-3] tone2_period = round(2,250,000 / T2_Hz)
          bytes[4-5] tone1_freq   = round(T1_Hz × 10)   ← display value
          bytes[6-7] tone2_freq   = round(T2_Hz × 10)   ← display value
        """
        CLOCK = 2_250_000
        if int(raw_freq_x10) <= 0:
            # Unused slot: CPS stores zero in both the frequency and period
            # words. Keep it that way instead of clamping to the 288.0 Hz
            # minimum, which would silently turn a blank slot into a tone.
            raw_freq_x10 = 0
            period = 0
        else:
            raw_freq_x10 = max(2880, min(31160, int(raw_freq_x10)))
            period = round(CLOCK / (raw_freq_x10 / 10.0))

        if field == 'tone1_freq':
            slot.tone1_freq = raw_freq_x10
            slot.tone1_period = period
        elif field == 'tone2_freq':
            slot.tone2_freq = raw_freq_x10
            slot.tone2_period = period

    @staticmethod
    def _set_char_field(obj, field_name, text, length, pad_char=" "):
        """Set a bitwise char[] field from printable ASCII text."""
        raw = str(text).encode("ascii", errors="ignore")
        raw = raw[:length].ljust(length, pad_char.encode("ascii"))
        setattr(obj, field_name, list(raw))

    def _2tone_get_btone_location(self):
        """Second decode tone (BTone/DTone) location — NOT FOUND in
        0x5011000 block.

        Three-trace diff confirmed bytes[1-2] and bytes[5-7] are always 0x00,
        so BTone is NOT stored there. bytes[10-12,15] change with frequency
        (likely DSP coefficients), not user-settable tone values.
        BTone/DTone storage location remains unknown.
        Returns (None, 0, 0) to signal TBD.
        """
        return (None, 0, 0)

    @staticmethod
    def _rs_rk_decode(struct_obj):
        """Decode packed BCD remote_stun/kill id to display string.
        Format: bcd_id[7] (2 BCD nibbles per byte) + bcd_len (digit count).
        Nibble map: 0-9 → '0'-'9', A=0xA, B=0xB, C=0xC, D=0xD, *=0xE, #=0xF.
        Maximum 14 digits (7 bytes × 2 nibbles).
        """
        nib_map = {0xA: 'A', 0xB: 'B', 0xC: 'C', 0xD: 'D', 0xE: '*', 0xF: '#'}
        length = int(struct_obj.bcd_len)
        if length > 14:      # erased/corrupt (e.g. 0xFF) -> blank
            return ''
        digits = []
        for i in range(7):
            if len(digits) >= length:
                break
            b = int(struct_obj.bcd_id[i])
            for nib in [(b >> 4) & 0xF, b & 0xF]:
                if len(digits) >= length:
                    break
                digits.append(str(nib) if nib <= 9 else nib_map.get(nib, '?'))
        return ''.join(digits)

    @staticmethod
    def _rs_rk_encode(text, struct_obj):
        """Encode a DTMF string into packed BCD remote_stun/kill format.
        Each pair of digits is packed into one byte (high nibble first).
        Nibble map: '0'-'9' → 0-9, 'A'→0xA, 'B'→0xB, 'C'→0xC, 'D'→0xD,
                    '*'→0xE, '#'→0xF. Maximum 14 digits (7 bytes).
        """
        nib_map = {'A': 0xA, 'B': 0xB, 'C': 0xC, 'D': 0xD, '*': 0xE, '#': 0xF}
        nibbles = []
        for c in text.upper():
            if c.isdigit():
                nibbles.append(int(c))
            elif c in nib_map:
                nibbles.append(nib_map[c])
        nibbles = nibbles[:14]
        length = len(nibbles)
        nibbles += [0] * (14 - len(nibbles))   # zero-pad to 14 nibbles
        for i in range(7):
            struct_obj.bcd_id[i] = (nibbles[i * 2] << 4) | nibbles[i * 2 + 1]
        struct_obj.bcd_len = length

    # ── get_settings ─────────────────────────────────────────────────────

    _TWOTONE_PAIR_FORMATS = (
        ("A", "B"), ("A", "C"), ("A", "D"),
        ("B", "A"), ("B", "C"), ("B", "D"),
        ("C", "A"), ("C", "B"), ("C", "D"),
        ("D", "A"), ("D", "B"), ("D", "C"),
    )

    def _2tone_call_letters(self):
        """Return selected logical tone letters for the current call format."""
        fmt = self._clamp(int(self._memobj.twotone_timing.call_format), 0, 14)
        if fmt < len(self._TWOTONE_PAIR_FORMATS):
            return self._TWOTONE_PAIR_FORMATS[fmt]
        # Long A/B/C use only one selected tone.  Keep the remaining storage
        # roles deterministic so all four logical tone fields still round-trip.
        return (("A", "B", "C")[fmt - 12], None)

    def _2tone_role_fields(self):
        """Map logical A/B/C/D tones to the current raw storage roles.

        The radio stores 2Tone decode tones by role, not by logical letter:
          selected_1 -> twotone_menu.first_decode_freq
          selected_2 -> twotone_timing.btone_freq
          remaining_1 -> twotone_menu.inactive_freq_1
          remaining_2 -> twotone_menu.inactive_freq_2

        For pair formats (A-B, C-D, etc.), selected_1 and selected_2 are the
        two letters in the call-format name. The two unused letters are stored
        alphabetically in remaining_1 and remaining_2. This keeps the CHIRP UI
        displaying A, B, C, D consistently regardless of call format.
        """
        first, second = self._2tone_call_letters()
        fields = {}
        letters = ["A", "B", "C", "D"]
        fields[first] = ("twotone_menu", "first_decode_freq")
        used = {first}
        if second is not None:
            fields[second] = ("twotone_timing", "btone_freq")
            used.add(second)
            spare_roles = [
                ("twotone_menu", "inactive_freq_1"),
                ("twotone_menu", "inactive_freq_2"),
            ]
        else:
            # Long A/B/C has no selected_2 in the CPS call-format name. Store
            # the non-selected logical tones in the remaining three available
            # roles in alphabetical order for stable round-trip behavior.
            spare_roles = [
                ("twotone_timing", "btone_freq"),
                ("twotone_menu", "inactive_freq_1"),
                ("twotone_menu", "inactive_freq_2"),
            ]
        for letter, role in zip(
            [x for x in letters if x not in used], spare_roles
        ):
            fields[letter] = role
        return fields

    def _2tone_get_logical_tone_raw(self, letter):
        obj_name, attr = self._2tone_role_fields()[letter]
        return int(getattr(getattr(self._memobj, obj_name), attr))

    @staticmethod
    def _2tone_coeff(raw):
        """Approximate the three DSP coefficient bytes the CPS stores for a
        decode tone (raw = frequency in 0.1 Hz).

        Fitted to CPS uploads (2Tone_A..D traces and earlier captures):
        bytes are round(128*cos(t)), round(128*cos(t/2)), round(128*cos(t/3))
        as signed values, with t = 2*pi*f/8475.  Reproduces the CPS bytes to
        within +/-1 LSB.  Only used when a decode tone is changed; unchanged
        tones keep the exact bytes downloaded from the radio.
        """
        t = 2 * math.pi * (raw / 10.0) / 8475.0
        return [int(round(128 * math.cos(t / k))) & 0xFF for k in (1, 2, 3)]

    def _2tone_set_logical_tone_raw(self, letter, raw):
        obj_name, attr = self._2tone_role_fields()[letter]
        _obj = getattr(self._memobj, obj_name)
        _old = int(getattr(_obj, attr))
        setattr(_obj, attr, raw)
        if int(getattr(_obj, attr)) != _old:
            # Only the two decode tones carry coefficients: first_decode_freq
            # -> bytes[10:13]; btone_freq -> bytes[15:18] (the last two of
            # these are the former "separator" / "timing_prefix" bytes).
            _c = self._2tone_coeff(int(getattr(_obj, attr)))
            if attr == "first_decode_freq":
                self._memobj.twotone_menu.unk_coeff_a = _c
            elif attr == "btone_freq":
                self._memobj.twotone_menu.unk_coeff_b = _c[0]
                self._memobj.twotone_timing.separator = _c[1]
                self._memobj.twotone_timing.timing_prefix = _c[2]
        self._2tone_mirror_menu()

    def _2tone_mirror_menu(self):
        """Copy the 0x5011000 menu block into the 0x5012000 block's first 16 B.

        The CPS only reads and writes the 0x5012000 block, whose bytes [0:16]
        are the A/C/D (and decode) tone frequencies.  CHIRP edits the
        0x5011000 struct, so without this copy an A/C/D change never reaches
        the uploaded block and the CPS keeps showing the old values.
        """
        self._memobj.twotone_timing.menu_bytes = list(
            bytes(self._memobj.twotone_menu.get_raw())[:16])

    def get_settings(self):
        _fs = self._memobj.func_settings
        _dm = self._memobj.dtmf_menu
        _2tt = self._memobj.twotone_timing   # 32-byte block from 0x5012000
        _dl = self._memobj.dtmf_list
        _ds = self._memobj.dtmf_start
        _de = self._memobj.dtmf_end
        _rk = self._memobj.remote_kill
        _rs = self._memobj.remote_stun
        _em = self._memobj.emergency_info
        _sm = self._memobj.scan_menu
        _sd = self._memobj.startup_display
        _ri = self._memobj.radio_info

        def _s(name, label, value_obj, group):
            rset = RadioSetting(name, label, value_obj)
            group.append(rset)

        # ── top-level group ───────────────────────────────────────────
        group = RadioSettings()
        info = RadioSettingGroup("info",     "Radio Info")
        function = RadioSettingGroup("function", "Function Setup")
        scan = RadioSettingGroup("scan",     "Scan Menu")
        emergency = RadioSettingGroup("emergency", "Emergency Information")
        dtmf = RadioSettingGroup("dtmf",     "DTMF")
        dtmf_mem = RadioSettingGroup("dtmf_mem", "DTMF Encode List")
        twotone = RadioSettingGroup("twotone",  "2 Tone")
        fivetone = RadioSettingGroup("fivetone", "5 Tone")
        comm_notes = RadioSettingGroup("comm_notes", "Communication Notes")
        group.append(info)
        group.append(function)
        group.append(scan)
        group.append(emergency)
        group.append(dtmf)
        dtmf.append(dtmf_mem)
        group.append(twotone)
        group.append(fivetone)
        group.append(comm_notes)

        # ── Radio Info (read-only) ────────────────────────────────────
        _warning = (
            "To upload to the radio this setting must match the Radio Mode. "
            "The Radio Mode can be changed by holding [V/M] during power-on. "
            "Note: changing the Radio Mode resets radio memory to defaults.")
        rs = RadioSettingValueMap(_MODE_MAP, int(_ri.mode))
        rset = RadioSetting("radio_info.mode", "Radio Mode", rs)
        rset.set_warning(_warning)
        info.append(rset)

        _model_str = self._str_from_mem(_ri.model)[1:]  # skip leading 'I' byte
        _model_rs = RadioSettingValueString(
            minlength=1, maxlength=7, current=_model_str,
            charset=self.VALID_CHARSET)
        _model_rset = RadioSetting("radio_info.model", "Model", _model_rs)
        _model_rs.set_mutable(False)
        info.append(_model_rset)

        # Radio firmware version from the PROGRAM handshake ident block.
        # Note: the CPS application version (e.g. "V1.00") is separate
        # and not stored in the radio's memory.
        _ver_rs = RadioSettingValueString(
            minlength=1, maxlength=8,
            current=self._str_from_mem(_ri.ver),
            charset=self.VALID_CHARSET)
        _ver_rset = RadioSetting("radio_info.ver", "Firmware Version", _ver_rs)
        _ver_rs.set_mutable(False)
        info.append(_ver_rset)

        # Read serial_number and prod_date using _IMMUT_MMAP_OFF
        # (verified 0x51EA).
        # Serial trace confirms:
        #   0x08002000 payload[16:32] = serial number  →
        #   mmap[_IMMUT_MMAP_OFF+16 : +32]
        #   0x08002001 payload[0:10]  = production date →
        #   mmap[_IMMUT_MMAP_OFF+32 : +42]
        _serial_raw = bytes(
            self._mmap[self._IMMUT_MMAP_OFF + 16:self._IMMUT_MMAP_OFF + 32])
        _serial = "".join(chr(b) for b in _serial_raw if 32 <= b < 127).strip()
        _serial_rs = RadioSettingValueString(
            minlength=0, maxlength=16, current=_serial,
            charset=self.VALID_CHARSET)
        _serial_rset = RadioSetting(
            "immut_1.serial_number", "Serial Number", _serial_rs)
        _serial_rs.set_mutable(False)
        info.append(_serial_rset)

        _prod_raw = bytes(
            self._mmap[self._IMMUT_MMAP_OFF + 32:self._IMMUT_MMAP_OFF + 42])
        _prod = "".join(chr(b) for b in _prod_raw if 32 <= b < 127).strip()
        _prod_rs = RadioSettingValueString(
            minlength=0, maxlength=10, current=_prod,
            charset=self.VALID_CHARSET)
        _prod_rset = RadioSetting(
            "immut_2.prod_date", "Production Date", _prod_rs)
        _prod_rs.set_mutable(False)
        info.append(_prod_rset)

        # ── Function Setup ────────────────────────────────────────────
        # Startup display: 16-char field (two 8-char lines on screen).
        # Non-printable bytes are replaced with spaces; trailing
        # spaces stripped.
        _sd_chars = "".join(
            c if 32 <= ord(c) < 127 else " "
            for c in self._str_from_mem(_sd.message).ljust(16))
        # Shown as two 8-character lines (stock: "WELCOME!" / "ANYTONE!"):
        # bytes 0-7 are Line 1 and bytes 8-15 are Line 2.
        _s("startup_display.line1", "Startup Display Line 1",
           RadioSettingValueString(
               minlength=0, maxlength=8,
               current=_sd_chars[:8].rstrip(),
               charset=self.VALID_CHARSET,
               mem_pad_char=" "),
           function)
        _s("startup_display.line2", "Startup Display Line 2",
           RadioSettingValueString(
               minlength=0, maxlength=8,
               current=_sd_chars[8:16].rstrip(),
               charset=self.VALID_CHARSET,
               mem_pad_char=" "),
           function)

        _main_opts = ["Up", "Down"]
        _s("func_settings.main", "Main Direction",
           RadioSettingValueList(
               _main_opts,
               current_index=self._clamp(_fs.main, 0, len(_main_opts) - 1)),
           function)

        _vfo_mr_opts = ["VFO", "MR"]
        _s("func_settings.up_mode", "Up VFO/MR",
           RadioSettingValueList(
               _vfo_mr_opts,
               current_index=self._clamp(_fs.up_mode, 0, 1)),
           function)

        # up_ch/dn_ch: ul16 LE fields, raw = channel - 1 (0-indexed).
        # RadioSettingValueMap returns the raw value directly.
        _s("func_settings.up_ch", "Up MR Channel",
           RadioSettingValueMap(_ALL_CH_MAP, int(_fs.up_ch)),
           function)

        _s("func_settings.dn_mode", "Down VFO/MR",
           RadioSettingValueList(
               _vfo_mr_opts,
               current_index=self._clamp(_fs.dn_mode, 0, 1)),
           function)
        if self._gmrs_mode():
            # In US GMRS mode some units ignore MR here and revert to VFO.
            _dn = function["func_settings.dn_mode"]
            _gmrs_vfo_note = ("In US GMRS mode some units ignore this "
                              "setting and revert to VFO.")
            _dn.set_warning(_gmrs_vfo_note + " Set Down VFO/MR to MR anyway?",
                            safe_value="VFO")
            _dn.set_doc(_gmrs_vfo_note)

        _s("func_settings.dn_ch", "Down MR Channel",
           RadioSettingValueMap(_ALL_CH_MAP, int(_fs.dn_ch)),
           function)

        _vicedisp_opts = ["Frequency/Channel", "Battery Voltage", "Off"]
        _s(
            "func_settings.vicedisp",
            "Vice-Machine Display",
            RadioSettingValueList(
                _vicedisp_opts,
                current_index=self._clamp(
                    _fs.vicedisp, 0, len(_vicedisp_opts) - 1
                ),
            ),
            function,
        )

        _sql_opts = [str(i) for i in range(0, 10)]
        _s(
            "func_settings.squelch",
            "Squelch Level",
            RadioSettingValueList(
                _sql_opts,
                current_index=self._clamp(
                    int(_fs.squelch), 0, len(_sql_opts) - 1
                ),
            ),
            function,
        )

        _scan_pause_opts = ["5", "10", "15", "SCP2"]
        _s(
            "func_settings.scan_pause",
            "Scan Pause Time (s)",
            RadioSettingValueList(
                _scan_pause_opts,
                current_index=self._clamp(
                    _fs.scan_pause, 0, len(_scan_pause_opts) - 1
                ),
            ),
            function,
        )

        # Backlight: list labels "1"-"5", stored as raw 0-4 (label = raw + 1).
        _bl_opts = [str(i) for i in range(1, 6)]
        _s(
            "func_settings.backlight",
            "Backlight Level",
            RadioSettingValueList(
                _bl_opts,
                current_index=self._clamp(
                    int(_fs.backlight), 0, len(_bl_opts) - 1
                ),
            ),
            function,
        )

        _sqltail_opts = ["Off", "55.2", "259.2"]
        _s("func_settings.sql_tail_elim", "Squelch Tail Elimination (Hz)",
           RadioSettingValueList(
               _sqltail_opts,
               current_index=self._clamp(
                   _fs.sql_tail_elim, 0, len(_sqltail_opts) - 1)),
           function)

        _dcstail_opts = ["134.4", "55.0"]
        _s("func_settings.dcs_tail_elim", "DCS Squelch Tail Elimination",
           RadioSettingValueList(
               _dcstail_opts,
               current_index=self._clamp(
                   _fs.dcs_tail_elim, 0, len(_dcstail_opts) - 1)),
           function)

        _tbst_opts = ["Off", "1750", "2100", "1000", "1450"]
        _s(
            "func_settings.tbst_freq",
            "TBST Frequency (Hz)",
            RadioSettingValueList(
                _tbst_opts,
                current_index=self._clamp(
                    _fs.tbst_freq, 0, len(_tbst_opts) - 1
                ),
            ),
            function,
        )

        _tailelim_opts = ["Off", "120 deg", "180 deg", "240 deg", "55hz"]
        _s("func_settings.tail_elim_type", "Tail Eliminator Type",
           RadioSettingValueList(
               _tailelim_opts,
               current_index=self._clamp(
                   _fs.tail_elim_type, 0, len(_tailelim_opts) - 1)),
           function)

        _monikey_opts = ["Squelch Off Momentary", "Squelch Off"]
        _s(
            "func_settings.moni_key",
            "MONI Key Function",
            RadioSettingValueList(
                _monikey_opts,
                current_index=self._clamp(
                    _fs.moni_key, 0, len(_monikey_opts) - 1
                ),
            ),
            function,
        )

        _tot_opts = ["Off"] + [str(i) for i in range(1, 31)]
        _s("func_settings.tot", "Time Out Timer (min)",
           RadioSettingValueList(
               _tot_opts,
               current_index=self._clamp(int(_fs.tot), 0, len(_tot_opts) - 1)),
           function)

        _lang_opts = ["Simplified Chinese", "English", "Traditional Chinese"]
        _s(
            "func_settings.language",
            "Menu Language",
            RadioSettingValueList(
                _lang_opts,
                current_index=self._clamp(
                    _fs.language, 0, len(_lang_opts) - 1
                ),
            ),
            function,
        )

        _disp_opts = ["Frequency", "Channel", "Name"]
        _s(
            "func_settings.dispmode",
            "Display Mode",
            RadioSettingValueList(
                _disp_opts,
                current_index=self._clamp(
                    _fs.dispmode, 0, len(_disp_opts) - 1
                ),
            ),
            function,
        )

        _vox_lvl_opts = ["Off"] + [str(i) for i in range(1, 10)]
        _s(
            "func_settings.vox_level",
            "VOX Level",
            RadioSettingValueList(
                _vox_lvl_opts,
                current_index=self._clamp(
                    int(_fs.vox_level), 0, len(_vox_lvl_opts) - 1
                ),
            ),
            function,
        )

        _vox_delay_opts = [str(round(i / 10, 1)) for i in range(5, 51)]
        _s(
            "func_settings.vox_delay",
            "VOX Delay (s)",
            RadioSettingValueList(
                _vox_delay_opts,
                current_index=self._clamp(
                    _fs.vox_delay, 0, len(_vox_delay_opts) - 1
                ),
            ),
            function,
        )

        _s("func_settings.beep", "Beep",
           RadioSettingValueBoolean(bool(_fs.beep)),
           function)

        _s("func_settings.alarm_off", "Alarm Off",
           RadioSettingValueBoolean(bool(_fs.alarm_off)),
           function)

        _s("func_settings.setup_inhib", "Setup Inhibit",
           RadioSettingValueBoolean(bool(_fs.setup_inhib)),
           function)

        _s("func_settings.init_inhib", "Initialization Inhibit",
           RadioSettingValueBoolean(bool(_fs.init_inhib)),
           function)

        # ── Scan Menu ─────────────────────────────────────────────────
        _scanmode_opts = ["Off", "On"]
        _s("scan_menu.scanmode", "Scan Mode",
           RadioSettingValueList(
               _scanmode_opts,
               current_index=self._clamp(_sm.scanmode, 0, 1)),
           scan)

        _prio_opts = [
            "Off",
            "Priority Channel 1",
            "Priority Channel 2",
            "Priority Channel 1 + Priority Channel 2"]
        _s(
            "scan_menu.prio_chan",
            "Priority Channel",
            RadioSettingValueList(
                _prio_opts,
                current_index=self._clamp(
                    _sm.prio_chan, 0, len(_prio_opts) - 1
                ),
            ),
            scan,
        )

        # prio_ch1_num/prio_ch2_num: ul16 LE, raw = channel - 1.
        # Confirmed by trace: raw=47 → channel 48. Map returns raw directly.
        _s("scan_menu.prio_ch1_num", "Priority Channel 1",
           RadioSettingValueMap(_ALL_CH_MAP, int(_sm.prio_ch1_num)),
           scan)

        _s("scan_menu.prio_ch2_num", "Priority Channel 2",
           RadioSettingValueMap(_ALL_CH_MAP, int(_sm.prio_ch2_num)),
           scan)

        _revert_opts = [
            "Selected",
            "Selected + TalkBack",
            "Priority Channel 1",
            "Priority Channel 2",
            "Last Called",
            "Last Used",
            "Priority Channel 1 + TalkBack",
            "Priority Channel 2 + TalkBack"]
        _s("scan_menu.revert_chan", "Revert Channel",
           RadioSettingValueList(
               _revert_opts,
               current_index=self._clamp(
                   _sm.revert_chan, 0, len(_revert_opts) - 1)),
           scan)

        _lb_opts = [str(round(i / 10, 1)) for i in range(5, 51)]
        _s(
            "scan_menu.lookback_a",
            "Look Back Time A (s)",
            RadioSettingValueList(
                _lb_opts,
                current_index=self._clamp(
                    _sm.lookback_a, 0, len(_lb_opts) - 1
                ),
            ),
            scan,
        )

        _s(
            "scan_menu.lookback_b",
            "Look Back Time B (s)",
            RadioSettingValueList(
                _lb_opts,
                current_index=self._clamp(
                    _sm.lookback_b, 0, len(_lb_opts) - 1
                ),
            ),
            scan,
        )

        _do_opts = [str(round(i / 10, 1)) for i in range(1, 51)]
        _s("scan_menu.dropout_delay", "Dropout Delay (s)",
           RadioSettingValueList(
               _do_opts,
               current_index=self._clamp(
                   _sm.dropout_delay, 0, len(_do_opts) - 1)),
           scan)

        _s("scan_menu.dwell", "Dwell Time (s)",
           RadioSettingValueList(
               _do_opts,
               current_index=self._clamp(_sm.dwell, 0, len(_do_opts) - 1)),
           scan)

        # PL1/PH1/PL2/PH2 are no longer settings-page fields — they're
        # exposed as full memory channels (numbers 501-504) in get_memory()/
        # set_memory(), matching how the CPS shows them in the Memories grid
        # with the same editable fields as any other channel. See _PLPH_NAMES.

        # ── Emergency Information ───────────────────────────────────────
        # Menu mapping matches the emergency memory block at 0x3001000.

        _alarm_opts = ["Alarm", "Transpond + Background",
                       "Transpond + Alarm", "Both"]
        _s(
            "emergency_info.emergency_alarm",
            "Emergency Alarm",
            RadioSettingValueList(
                _alarm_opts,
                current_index=self._clamp(int(_em.emergency_alarm), 0, 3),
            ),
            emergency,
        )

        _eni_type_opts = ["None", "DTMF", "5Tone"]
        _eni_type_idx = self._clamp(int(_em.eni_type), 0, 2)
        _s("emergency_info.eni_type",
           "ENI Type Select",
           RadioSettingValueList(_eni_type_opts, current_index=_eni_type_idx),
           emergency)

        # Emergency ID — single combined list always showing both DTMF (M1-M16)
        # and 5Tone (1-99) ranges.  The settings page is not
        # live, so basing the
        # visible options on ENI Type Select would leave users unable to change
        # the ID when they switch type in the same session.
        #
        # List layout (RadioSettingValueList index → raw eni_id byte):
        #   index  0-15  → M1-M16    DTMF slots,  raw = index   (M1→0, M16→15)
        #   index 16-114 → 1-99      5Tone IDs,   raw = index-15
        #   (1→raw1, 99→raw99)
        _eni_id_opts = [f"M{i}" for i in range(
            1, 17)] + [str(i) for i in range(1, 100)]
        _eni_id_raw = self._clamp(int(_em.eni_id), 0, 99)
        if _eni_type_idx == 1:          # DTMF: M1-M16
            _eni_cur_idx = self._clamp(_eni_id_raw, 0, 15)
        elif _eni_type_idx == 2:        # 5Tone: 1-99
            _eni_cur_idx = 15 + self._clamp(_eni_id_raw, 1, 99)
        else:                           # None — default to M1
            _eni_cur_idx = 0
        _s("emergency_info.eni_id", "Emergency ID",
           RadioSettingValueList(_eni_id_opts, current_index=_eni_cur_idx),
           emergency)

        _s("emergency_info.alarm_time",
           "Alarm Times [s]",
           RadioSettingValueInteger(1, 255, max(1, int(_em.alarm_time))),
           emergency)
        _s("emergency_info.duration_tx",
           "Duration of TX [s]",
           RadioSettingValueInteger(1, 255, max(1, int(_em.duration_tx))),
           emergency)
        _s("emergency_info.duration_rx",
           "Duration of RX [s]",
           RadioSettingValueInteger(1, 255, max(1, int(_em.duration_rx))),
           emergency)

        _send_opts = ["Assigned Channel", "Selected Channel"]
        _s(
            "emergency_info.eni_send_select",
            "Emergency ENI Send Select",
            RadioSettingValueList(
                _send_opts,
                current_index=self._clamp(int(_em.eni_send_select), 0, 1),
            ),
            emergency,
        )

        # Emergency Channel — bytes[8-9] LE u16, 0-based (raw
        # 499 = channel 500)
        _ch_map = [(str(i), i - 1) for i in range(1, 501)]
        _ch_raw = self._clamp(int(_em.emergency_ch), 0, 499)
        _s("emergency_info.emergency_ch", "Emergency Channel",
           RadioSettingValueMap(_ch_map, _ch_raw),
           emergency)

        # Emergency Cycle — byte[10], 0=Continuous, 1-255
        _cycle_map = [("Continuous", 0)] + [(str(i), i) for i in range(1, 256)]
        _cycle_raw = self._clamp(int(_em.emergency_cycle), 0, 255)
        _s("emergency_info.emergency_cycle", "Emergency Cycle",
           RadioSettingValueMap(_cycle_map, _cycle_raw),
           emergency)

        # ── DTMF ──────────────────────────────────────────────────────
        _dtmftt_opts = ["50", "100", "200", "300", "500"]
        _s(
            "func_settings.dtmf_trans",
            "DTMF Transmit Time (ms)",
            RadioSettingValueList(
                _dtmftt_opts,
                current_index=self._clamp(
                    _fs.dtmf_trans, 0, len(_dtmftt_opts) - 1
                ),
            ),
            dtmf,
        )

        # Out-of-range bytes (e.g. 0xFF on erased data) show as "0" so the
        # 3-digit value is stable across get -> set -> get.
        _self_id = "".join(str(int(b)) if int(b) in range(10) else "0"
                           for b in _dm.self_id)
        _self_id_rs = RadioSettingValueString(minlength=0, maxlength=3,
                                              current=_self_id,
                                              charset="0123456789 ")
        _self_id_rset = RadioSetting(
            "dtmf_menu.self_id", "DTMF Self ID", _self_id_rs)
        _self_id_rset.set_doc("Valid characters: 0-9 only (up to 3 digits)")
        dtmf.append(_self_id_rset)

        _ic_map = [("A", 10), ("B", 11), ("C", 12),
                   ("D", 13), ("*", 14), ("#", 15)]
        _ic_rset = RadioSetting(
            "dtmf_menu.interval_char",
            "DTMF Interval Character",
            RadioSettingValueMap(_ic_map, int(_dm.interval_char)),
        )
        _ic_rset.set_doc(
            "Character sent between DTMF code repetitions. Valid: A, B, C, D,"
            " *, #"
        )
        dtmf.append(_ic_rset)

        _gc_map = [("Off", 0), ("A", 10), ("B", 11),
                   ("C", 12), ("D", 13), ("*", 14), ("#", 15)]
        _s("dtmf_menu.group_code", "Group Code",
           RadioSettingValueMap(_gc_map, int(_dm.group_code)),
           dtmf)

        _dec_opts = ["None", "Beep Tone", "Beep Tone & Response"]
        _s("dtmf_menu.decoding", "Decoding",
           RadioSettingValueList(
               _dec_opts,
               current_index=self._clamp(_dm.decoding, 0, len(_dec_opts) - 1)),
           dtmf)

        _pt_map = [(str(i), i // 10) for i in range(10, 2510, 10)]
        _s("dtmf_menu.pretime", "Pretime (ms)",
           RadioSettingValueMap(_pt_map, int(_dm.pretime)),
           dtmf)

        _s("dtmf_menu.timelapse_enc", "Time Lapse After Encode (ms)",
           RadioSettingValueMap(_pt_map, int(_dm.timelapse_enc)),
           dtmf)

        _fd_opts = [str(i) for i in range(0, 2510, 10)]
        _s("dtmf_menu.first_dig_tm", "First Digit Time (ms)",
           RadioSettingValueList(
               _fd_opts,
               current_index=self._clamp(
                   _dm.first_dig_tm, 0, len(_fd_opts) - 1)),
           dtmf)

        _ar_opts = [str(round(i / 10, 1)) for i in range(0, 251)]
        _s("dtmf_menu.autoreset_tm", "Auto Reset Time (s)",
           RadioSettingValueList(
               _ar_opts,
               current_index=self._clamp(
                   _dm.autoreset_tm, 0, len(_ar_opts) - 1)),
           dtmf)

        _s("dtmf_menu.side_tone", "Side Tone",
           RadioSettingValueBoolean(bool(_dm.side_tone)),
           dtmf)

        _pp_map = [("Off", 0)] + [(str(i), i) for i in range(5, 76)]
        _s("dtmf_menu.pttid_pause", "PTT ID Pause Time (s)",
           RadioSettingValueMap(_pp_map, int(_dm.pttid_pause)),
           dtmf)

        _ptt_s_rs = RadioSettingValueString(
            minlength=0, maxlength=16,
            current=self._dtmf_decode(_ds.id),
            charset=self.DTMF_CHARSET)
        _ptt_s_rset = RadioSetting(
            "dtmf_start.id", "PTT ID Starting (BOT)", _ptt_s_rs)
        _ptt_s_rset.set_doc(
            "Sent at beginning of transmission (BOT). Valid: 0-9, A, B, C, D,"
            " *, #"
        )
        dtmf.append(_ptt_s_rset)

        _ptt_e_rs = RadioSettingValueString(
            minlength=0, maxlength=16,
            current=self._dtmf_decode(_de.id),
            charset=self.DTMF_CHARSET)
        _ptt_e_rset = RadioSetting(
            "dtmf_end.id", "PTT ID Ending (EOT)", _ptt_e_rs)
        _ptt_e_rset.set_doc(
            "Sent at end of transmission (EOT). Valid: 0-9, A, B, C, D, *, #")
        dtmf.append(_ptt_e_rset)

        _rk_rs = RadioSettingValueString(
            minlength=0, maxlength=14,
            current=self._rs_rk_decode(_rk),
            charset=self.DTMF_CHARSET)
        _rk_rset = RadioSetting("remote_kill.id", "Remote Kill", _rk_rs)
        _rk_rset.set_doc(
            "DTMF code to remotely kill this radio (up to 14 chars). Valid:"
            " 0-9, A, B, C, D, *, #"
        )
        dtmf.append(_rk_rset)

        _rs_rs = RadioSettingValueString(
            minlength=0, maxlength=14,
            current=self._rs_rk_decode(_rs),
            charset=self.DTMF_CHARSET)
        _rs_rset = RadioSetting("remote_stun.id", "Remote Stun", _rs_rs)
        _rs_rset.set_doc(
            "DTMF code to remotely stun this radio (up to 14 chars). Valid:"
            " 0-9, A, B, C, D, *, #"
        )
        dtmf.append(_rs_rset)

        # ── DTMF Encode List ─────────────────────────────────────────
        for i in range(16):
            _enc_rs = RadioSettingValueString(
                minlength=0, maxlength=16,
                current=self._dtmf_decode(_dl[i].m),
                charset=self.DTMF_CHARSET)
            _enc_rset = RadioSetting(f"dtmf_list[{i}].m", f"M{i + 1}", _enc_rs)
            _enc_rset.set_doc(
                "DTMF memory entry. Valid characters: 0-9, A, B, C, D, *, #")
            dtmf_mem.append(_enc_rset)

        # ── 2 Tone ────────────────────────────────────────────────────
        # ALL fields now confirmed from two sources:
        #   twotone_menu (0x5011000): ATone/CTone/DTone
        #                             frequencies (role-based)
        #   twotone_timing (0x5012000 stored slice): BTone,
        #   decode_response, call_format, all timing
        # Guard: stored timing slice must be non-zero; if not,
        #        the packet is invalid (radio
        # was in a corrupted state during download).  Show read-only warning
        # rather than letting wrong values be uploaded back to the radio.
        #
        # Encode and Decode settings are now on the main 2 Tone
        # page (no sub-groups).

        def _2t_freq_str(raw):
            # Show exactly what a write would store, so get -> set -> get is
            # stable.  0 and 0xFFFF (reset/erased) read as "0.0" and stay 0
            # until the user edits the field, like the CPS; anything else is
            # clamped to the CPS range 288.0-3116.0 Hz.
            raw = int(raw)
            if raw in (0, 0xFFFF):
                return "0.0"
            return f"{max(2880, min(31160, raw)) / 10:.1f}"

        # Timing bytes now live at offset [17:32] within the
        # 32-byte stored block.
        # Validate against zeros — if all zero the download was corrupt.
        # Only a short/failed read of the timing packet (flagged
        # by do_download)
        # hides the menu.  A radio that really holds zeros (e.g. after a reset
        # or an import) must still load: values are clamped for display so the
        # user can correct them and upload.
        _timing_valid = not getattr(self, "_2tone_timing_read_failed", False)

        if not _timing_valid:
            _warn_v = RadioSettingValueString(
                minlength=0, maxlength=120,
                current="INVALID: timing packet could not be read. "
                        "Check the cable, then re-download.")
            _warn_v.set_mutable(False)
            twotone.append(
                RadioSetting(
                    "twotone_enc.invalid_warning",
                    "*** 2Tone Timing Data Invalid ***",
                    _warn_v,
                )
            )
        else:
            # ── Encode fields ──────────────────────────────────────────

            # 1st Tone Duration [s]  — twotone_timing byte[4], ×
            # 0.1s, range 0.5-10.0
            _dur_map = [(f"{v/10:.1f}", v) for v in range(5, 101)]
            _s("twotone_timing.first_tone_dur", "1st Tone Duration [s]",
               RadioSettingValueMap(
                   _dur_map, self._clamp(int(_2tt.first_tone_dur), 5, 100)),
               twotone)

            # 2nd Tone Duration [s]  — twotone_timing byte[5]
            _s("twotone_timing.second_tone_dur", "2nd Tone Duration [s]",
               RadioSettingValueMap(
                   _dur_map, self._clamp(int(_2tt.second_tone_dur), 5, 100)),
               twotone)

            # Long Tone Duration [s]  — twotone_timing byte[6]
            _s("twotone_timing.long_tone_dur", "Long Tone Duration [s]",
               RadioSettingValueMap(
                   _dur_map, self._clamp(int(_2tt.long_tone_dur), 5, 100)),
               twotone)

            # Gap Time [ms]  — twotone_timing byte[7], × 100ms, range 0-2000ms
            _gap_map = [(str(v * 100), v) for v in range(0, 21)]
            _s("twotone_timing.gap_time", "Gap Time [ms]",
               RadioSettingValueMap(
                   _gap_map, self._clamp(int(_2tt.gap_time), 0, 20)),
               twotone)

            # Auto Reset Time [s]  — twotone_timing byte[8], ×
            # 0.1s, range 0.0-25.0
            _auto_map = [(f"{v/10:.1f}", v) for v in range(0, 251)]
            _s("twotone_timing.auto_reset", "Auto Reset Time [s]",
               RadioSettingValueMap(
                   _auto_map, self._clamp(int(_2tt.auto_reset), 0, 250)),
               twotone)

            # Side Tone  — twotone_timing byte[9], 0=off 1=on
            _s("twotone_timing.side_tone", "Side Tone",
               RadioSettingValueBoolean(bool(int(_2tt.side_tone))),
               twotone)

            # ── Decode fields ──────────────────────────────────────────

            # 2Tone Call Format  — twotone_timing byte[10], 0=A-B … 14=Long C
            _cf_opts = [
                "A-B", "A-C", "A-D", "B-A", "B-C", "B-D",
                "C-A", "C-B", "C-D", "D-A", "D-B", "D-C",
                "Long A", "Long B", "Long C",
            ]
            _s("twotone_timing.call_format", "2Tone Call Format",
               RadioSettingValueList(
                   _cf_opts,
                   current_index=self._clamp(int(_2tt.call_format), 0, 14)),
               twotone)

            # Decoding Response  — twotone_timing byte[3],
            # 0=None 1=Beep Tone 2=+TX
            _dr_opts = ["None", "Beep Tone", "Beep Tone & Respond"]
            _s("twotone_timing.decode_response", "Decoding Response",
               RadioSettingValueList(
                   _dr_opts,
                   current_index=self._clamp(int(_2tt.decode_response), 0, 2)),
               twotone)

            # Logical A/B/C/D Tone Frequencies. The radio stores these by
            # selected/inactive role, so map them back to A/B/C/D based on the
            # current 2Tone Call Format before displaying them in CHIRP.
            _role_fields = self._2tone_role_fields()
            _cf_name = _cf_opts[self._clamp(int(_2tt.call_format), 0, 14)]
            for _letter in ("A", "B", "C", "D"):
                _raw = self._2tone_get_logical_tone_raw(_letter)
                _tone_v = _ToneFreqValue(_2t_freq_str(_raw))
                _tone_s = RadioSetting(
                    f"twotone_decode.{_letter.lower()}tone_freq",
                    f"{_letter}-Tone Frequency [Hz]", _tone_v)
                _role_obj, _role_attr = _role_fields[_letter]
                _tone_s.set_doc(
                    f"Logical {_letter}-Tone. For 2Tone Call Format"
                    f" {_cf_name}, this is stored as {_role_obj}.{_role_attr}."
                    " Range 288.0-3116.0 Hz."
                )
                twotone.append(_tone_s)

        # ── 2 Tone Slot List ──────────────────────────────────────────
        # bytes[4-5]=T1 LE u16 × 0.1 Hz, bytes[6-7]=T2. bytes[0-3] are
        # hardware period counts (2250000/Hz) written alongside
        # the freq fields.
        # Flattened: all 32 × 3 = 96 settings sit directly on the Encode Tones
        # page.  Field names are prefixed "No. 00 …" through "No. 31 …".
        # The group key stays "twotone_list" so set_settings
        # routing is unchanged.
        _2tl = self._memobj.twotone_list
        _2t_slot_grp = RadioSettingGroup("twotone_list", "Encode Tones")
        twotone.append(_2t_slot_grp)
        for i in range(32):
            _slot = _2tl[i]

            _name_sv = RadioSettingValueString(
                minlength=0, maxlength=7,
                # Drop characters outside the UI charset (corrupt/foreign
                # bytes) so the setting loads instead of failing validation.
                current="".join(
                    c for c in self._str_from_mem(_slot.name)
                    if c in self.VALID_CHARSET).rstrip(),
                charset=self.VALID_CHARSET, mem_pad_char=" ")
            _2t_slot_grp.append(RadioSetting(
                f"twotone_list[{i}].name", f"No. {i:02d} Name", _name_sv))

            for _field, _suffix in (
                    ("tone1_freq", "1st Tone (Hz)"),
                    ("tone2_freq", "2nd Tone (Hz)")):
                _raw = self._2tone_slot_get_freq(_slot, _field)
                _freq_sv = _ToneFreqValue(_2t_freq_str(_raw))
                _2t_slot_grp.append(RadioSetting(
                    f"twotone_list[{i}].{_field}",
                    f"No. {i:02d} {_suffix}", _freq_sv))

        # ── 5 Tone ────────────────────────────────────────────────────
        # Common controls, PTT ID BOT/EOT, Information Code
        # Function, and Encode
        # Slots are all shown here.  Editable fields (common settings, encode
        # standard, time, info codes) are written on upload.
        # Diagnostic/raw-dump
        # fields are read-only.  See set_settings for the full write handler.
        _5T_STDS = [
            "ZVEI1", "ZVEI2", "ZVEI3", "PZVEI", "DZVEI", "PDZVEI",
            "CCIR1", "CCIR2", "PCCIR", "EEA", "EURO SIGNAL",
            "NATEL", "MODAT", "CCITT",
        ]
        _5T_MODES = ["Normal", "PTTID", "ANI", "Send Message", "Unknown"]

        def _5_bytes(seq):
            return [int(x) & 0xFF for x in seq]

        def _5_hex(data, nibbles=None):
            s = "".join(f"{b:02X}" for b in data)
            if nibbles is not None:
                s = s[:max(0, int(nibbles))]
            return s

        def _5_ascii(data):
            return "".join(
                chr(b) if 32 <= b < 127 else "" for b in data
            ).rstrip("\x00")

        def _5_detect_mode(payload, active_len):
            active = _5_hex(payload, active_len)
            if active_len <= 0:
                return "Normal"
            if active.startswith("E612345"):
                return "PTTID"
            if active.startswith("E1") and active_len >= 8:
                return "Send Message"
            if active_len == 0x0B and payload and payload[0] == 0x9E:
                return "ANI"
            return "Normal"

        def _5_add_readonly_text(
            group_obj, name, label, value, max_len=64, doc=None
        ):
            rs = RadioSettingValueString(
                minlength=0, maxlength=max_len, current=str(value))
            rs.set_mutable(False)
            setting = RadioSetting(name, label, rs)
            if doc:
                setting.set_doc(doc)
            group_obj.append(setting)

        def _5_add_list(
            group_obj, name, label, choices, current, mutable=True
        ):
            idx = choices.index(
                current) if current in choices else len(choices) - 1
            rsv = RadioSettingValueList(choices, current_index=idx)
            if not mutable:
                rsv.set_mutable(False)
            group_obj.append(RadioSetting(name, label, rsv))

        def _5_add_time(group_obj, name, raw, label="Time of Encode (ms)",
                        allow_unset=True):
            # raw = time_10ms field; 0 = unset/blank slot, valid
            # range 30–100 ms.
            # Map value is the ms integer so set_settings can
            # compute raw = val // 10.
            # allow_unset=False (PTT ID Start/End): the CPS has
            # no "unset" choice
            # (30-100 ms only) and shows 70 ms for a factory-reset record whose
            # byte is 0, so 0 / out-of-range reads as 70 ms.
            ms = int(raw) * 10
            vals = ([("0 (unset)", 0)] if allow_unset else []) + \
                [(f"{v} ms", v) for v in range(30, 101, 10)]
            valid = {v for _, v in vals}
            cur = ms if ms in valid else (
                0 if (ms == 0 and allow_unset) else 70)
            group_obj.append(RadioSetting(name, label,
                                          RadioSettingValueMap(vals, cur)))

        def _5_add_map(group_obj, name, label, vals, cur):
            # Editable RadioSettingValueMap; cur snapped to
            # nearest valid value.
            valid = {v for _, v in vals}
            cur = cur if cur in valid else vals[0][1]
            group_obj.append(RadioSetting(
                name, label, RadioSettingValueMap(vals, cur)))

        # 5Tone common controls (editable) and diagnostics —
        # shown directly on 5 Tone page
        ft_common = fivetone
        _fc = _5_bytes(self._memobj.fivetone_common.data)
        # Safe byte accessor for fivetone_common.data with fallback default.

        def _5_b(idx, default=0):
            return _fc[idx] if len(_fc) > idx else default

        # Confirmed byte layout from 0x06012000 trace (2026-06):
        #   frame: 57 06 01 20 00 00 00 00 05 07 01 02 03 04 05
        #          00 01 01 00 00 01 00 0B 00 00 01
        #   data[2]    Decoding Standard, zero-based list index
        #   (0=ZVEI1, 1=ZVEI2 ...)
        #              CONFIRMED by CPS uploads 5ToneZVEI1 /
        #              5ToneZVEI2 (byte 2 0 -> 1)
        #   data[3]    constant 0x05 in every CPS trace; purpose
        #   unknown, preserved
        #   data[4]    Decode Tone Time raw (× 10 ms)
        #   data[5:10] Self ID digits (low nibble of each byte →
        #   01 02 03 04 05 = "12345")
        #   data[10]   Decoding Response (0=None 1=Beep Tone
        #   2=Beep Tone & Respond)
        #   data[11]   Pretime raw (× 10 ms)
        #   data[12]   Time-Lapse After Encode raw (× 10 ms)
        #   data[13]   PTT ID Pause (0=Off, 5–75 = seconds)  CONFIRMED by CPS
        #              uploads PTT_Pause_5 / PTT_Pause_Off (only
        #              this byte differs)
        #   data[14]   Auto Reset raw (× 0.1 s; stored directly, not ×10)
        #   data[15]   First Delay raw (× 10 ms)
        #   data[16]   Side Tone (0=Off 1=On)
        #   data[17]   0x0B observed constant — purpose unconfirmed; NOT mapped
        #   data[18]   Stop Code (0=Off 0x0B=B 0x0C=C 0x0D=D 0x0F=F)
        #   data[19]   Stop Time raw (× 10 ms)
        #   data[20]   Decode Time raw (× 10 ms)
        # (0x06012000 raw diagnostic field removed — not displayed)

        # Self ID — 5 digits, each stored as the low nibble of one byte
        _self_raw = _fc[5:10] if len(_fc) >= 10 else []
        _self_id = "".join(str(int(b) & 0x0F) for b in _self_raw)
        if len(_self_id) != 5 or not _self_id.isdigit():
            _self_id = "12345"
        ft_common.append(RadioSetting(
            "fivetone.common.self_id", "Self ID",
            RadioSettingValueString(minlength=5, maxlength=5,
                                    current=_self_id,
                                    charset="0123456789 ")))

        # Decoding Standard — zero-based list index in data[2]
        _std_idx = self._clamp(_5_b(2, 0), 0, len(_5T_STDS) - 1)
        ft_common.append(RadioSetting(
            "fivetone.common.decode_standard", "Decoding Standard",
            RadioSettingValueList(_5T_STDS, current_index=_std_idx)))

        _resp_opts = ["None", "Beep Tone", "Beep Tone & Respond"]
        ft_common.append(
            RadioSetting(
                "fivetone.common.decode_response",
                "Decoding Response",
                RadioSettingValueList(
                    _resp_opts, current_index=self._clamp(_5_b(10, 0), 0, 2)
                ),
            )
        )

        _5_add_map(ft_common, "fivetone.common.decode_tone_time",
                   "Decode Tone Time (ms)",
                   [(f"{v}", v) for v in range(30, 101, 10)],
                   self._clamp(_5_b(4, 7) * 10, 30, 100))
        _5_add_map(ft_common, "fivetone.common.pretime", "Pretime (ms)",
                   [(f"{v}", v) for v in range(10, 2551, 10)],
                   self._clamp(_5_b(11, 1) * 10, 10, 2550))
        _5_add_map(ft_common, "fivetone.common.timelapse_after_encode",
                   "Time-Lapse After Encode (ms)",
                   [(f"{v}", v) for v in range(10, 2551, 10)],
                   self._clamp(_5_b(12, 1) * 10, 10, 2550))
        _5_add_map(
            ft_common,
            "fivetone.common.auto_reset",
            "Auto Reset Time (s)",
            [(f"{v/10:.1f}", v) for v in range(0, 251)],
            self._clamp(_5_b(14, 0), 0, 250),
        )
        _pttid_raw = _5_b(13, 0)
        _pttid_cur = _pttid_raw if 5 <= _pttid_raw <= 75 else 0
        _5_add_map(ft_common, "fivetone.common.pttid_pause",
                   "PTT ID Pause Time (s)",
                   [("Off", 0)] + [(f"{v}", v) for v in range(5, 76)],
                   _pttid_cur)
        _5_add_map(
            ft_common,
            "fivetone.common.first_delay",
            "First Delay (ms)",
            [(f"{v}", v) for v in range(10, 2551, 10)],
            self._clamp(_5_b(15, 1) * 10, 10, 2550),
        )
        ft_common.append(RadioSetting(
            "fivetone.common.side_tone", "Side Tone",
            RadioSettingValueBoolean(bool(_5_b(16, 0)))))
        _stop_vals = [("Off", 0), ("B", 0x0B), ("C", 0x0C),
                      ("D", 0x0D), ("F", 0x0F)]
        _5_add_map(ft_common, "fivetone.common.stop_code", "Stop Code",
                   _stop_vals, _5_b(18, 0))
        _5_add_map(ft_common, "fivetone.common.stop_time", "Stop Time (ms)",
                   [(f"{v}", v) for v in range(0, 2551, 10)],
                   self._clamp(_5_b(19, 0) * 10, 0, 2550))
        _5_add_map(
            ft_common,
            "fivetone.common.decode_time",
            "Decode Time (ms)",
            [(f"{v}", v) for v in range(0, 2001, 10)],
            self._clamp(_5_b(20, 1) * 10, 0, 2000),
        )
        # (0x06021000 raw diagnostic field removed — not displayed)

        # PTT ID Starting/Ending records — shown directly on 5 Tone page
        ft_pttid = fivetone

        def _5_add_pttid_record(parent, key, label, rec):
            data = _5_bytes(rec.data)
            active_len = data[2] if len(data) > 2 else 0
            payload = data[4:16]
            mode = _5_detect_mode(payload, active_len)
            subgroup = RadioSettingGroup(f"fivetone_{key}", label)
            parent.append(subgroup)
            _std_idx = self._clamp(data[1] if len(
                data) > 1 else 0, 0, len(_5T_STDS) - 1)
            subgroup.append(RadioSetting(
                f"fivetone.{key}.decode_standard", "Decode Standard",
                RadioSettingValueList(_5T_STDS, current_index=_std_idx)))
            _5_add_list(
                subgroup,
                f"fivetone.{key}.mode",
                "Detected Special Call",
                _5T_MODES,
                mode,
                mutable=False,
            )
            _5_add_time(subgroup, f"fivetone.{key}.time", data[3],
                        label="Decode Time (ms)", allow_unset=False)
            _5_add_readonly_text(
                subgroup,
                f"fivetone.{key}.active",
                "CPS active payload / Encode ID",
                _5_hex(payload, active_len),
                32,
            )
            _5_add_readonly_text(
                subgroup, f"fivetone.{key}.raw", "Raw record", _5_hex(data), 40
            )
            if mode == "Send Message":
                _5_add_readonly_text(
                    subgroup,
                    f"fivetone.{key}.other_side_raw",
                    "Send Message Other Side ID raw",
                    _5_hex(payload[:4]),
                    16,
                )
                _5_add_readonly_text(
                    subgroup,
                    f"fivetone.{key}.message",
                    "Send Message text",
                    _5_ascii(payload[4:10]),
                    12,
                )
            elif mode == "ANI":
                _5_add_readonly_text(
                    subgroup,
                    f"fivetone.{key}.ani_raw",
                    "ANI raw payload",
                    _5_hex(payload[:6]),
                    16,
                )
            elif mode == "PTTID":
                _5_add_readonly_text(
                    subgroup,
                    f"fivetone.{key}.pttid_raw",
                    "PTTID raw payload",
                    _5_hex(payload[:4]),
                    16,
                )

        _5_add_pttid_record(
            ft_pttid, "bot", "PTT ID Starting (BOT)", self._memobj.cand_2051)
        _5_add_pttid_record(
            ft_pttid, "eot", "PTT ID Ending (EOT)", self._memobj.cand_2061)

        # Information Code Function records — flattened: all 24 settings
        # (8 × Function Option + Decoding Response + Information ID) sit
        # directly on the Information Code Function page.  Labels are prefixed
        # "No. N …" matching the driver-wide convention.
        # Internal setting names "fivetone.info_codeN.*" are unchanged so
        # set_settings routing is intact.
        _info_func_opts = [
            "Squelch Off", "Call All", "Emergency Alarm", "Remotely Kill",
            "Remotely Stun", "Remotely Wake Up", "Group Call",
        ]
        _info_resp_opts = ["None", "Beep Tone", "Beep Tone & Respond"]
        _info_hex_chars = "0123456789ABCDEF "
        ft_info = RadioSettingGroup(
            "fivetone_info_code_function", "Information Code Function")
        fivetone.append(ft_info)
        for _idx in range(_FIVETONE_INFO_COUNT):
            _n = _idx + 1          # display number 1-8
            _off = _FIVETONE_INFO_STORAGE_MMAP_OFF + \
                (_idx * _FIVETONE_INFO_SIZE)
            _raw = bytes(self._mmap[_off:_off + _FIVETONE_INFO_SIZE])
            _raw = (_raw + (b"\x00" * _FIVETONE_INFO_SIZE)
                    )[:_FIVETONE_INFO_SIZE]
            # A factory-reset radio holds 0xFF in every Information Code
            # record.  The CPS shows such out-of-range values as the defaults
            # (Squelch Off / None / empty ID), so do the same instead of
            # clamping to the last list entry (Group Call / Beep Tone &
            # Respond / "FFFFFFFFFFFF").
            _func_idx = _raw[0] if _raw[0] < len(_info_func_opts) else 0
            _resp_idx = _raw[1] if _raw[1] < len(_info_resp_opts) else 0
            _id_len = _raw[2] if _raw[2] <= 12 else 0
            _id_bytes = list(_raw[3:15])
            if _id_len == 0:
                # Length is authoritative: an all-zero ID such as "0" or
                # "000000" is valid and must not read back as blank.
                _id_text = ""
            else:
                _id_text = "".join(_info_hex_chars[int(_b) & 0x0F]
                                   for _b in _id_bytes[:_id_len])[:12]
            ft_info.append(RadioSetting(
                f"fivetone.info_code{_n}.function_option",
                f"No. {_n} Function Option",
                RadioSettingValueList(_info_func_opts,
                                      current_index=_func_idx)))
            ft_info.append(RadioSetting(
                f"fivetone.info_code{_n}.decode_response",
                f"No. {_n} Decoding Response",
                RadioSettingValueList(_info_resp_opts,
                                      current_index=_resp_idx)))
            ft_info.append(RadioSetting(
                f"fivetone.info_code{_n}.information_id",
                f"No. {_n} Information ID",
                RadioSettingValueString(minlength=0, maxlength=12,
                                        current=_id_text,
                                        charset=_info_hex_chars)))

        # Slot table — flattened: all 300 settings (100 × 3) sit directly on
        # the Encode List page.  Labels are prefixed "No. N …" matching the
        # 2-Tone and Communication Notes convention.
        # The internal key "fivetone_slots" and setting names
        # "fivetone.slotNN.*" are unchanged so set_settings routing is intact.
        ft_slots = RadioSettingGroup("fivetone_slots", "Encode List")
        fivetone.append(ft_slots)

        for slot_idx in range(100):
            rec = self._memobj.fivetone_slots[slot_idx]
            payload = _5_bytes(rec.active_payload)

            # Name — bytes[24:31] of the 32-byte slot record (CPS confirmed).
            # Read directly from mmap to avoid any bitwise_parse
            # offset ambiguity;
            # set_settings writes back the same way.
            # Validation: must be exactly 7 non-space printable
            #             chars, or empty.
            _sname_off = (_FIVETONE_SLOTS_MMAP_OFF
                          + slot_idx * _FIVETONE_SLOT_SIZE
                          + _FIVETONE_SLOT_NAME_BYTE_OFF)
            _sname_raw = bytes(
                self._mmap[_sname_off:_sname_off + _FIVETONE_SLOT_NAME_LEN])
            # Decode: strip NUL bytes and trailing spaces (CPS
            #         uses both for blank slots)
            _sname_str = "".join(
                chr(c) for c in _sname_raw
                if 0x20 <= c <= 0x7e).rstrip(" ")
            ft_slots.append(RadioSetting(
                f"fivetone.slot{slot_idx:02d}.name",
                f"No. {slot_idx} Name",
                RadioSettingValueString(
                    minlength=0, maxlength=_FIVETONE_SLOT_NAME_LEN,
                    current=_sname_str,
                    charset=_FIVETONE_SLOT_NAME_CHARSET)))

            std_idx = self._clamp(
                int(rec.encode_standard), 0, len(_5T_STDS) - 1)
            ft_slots.append(RadioSetting(
                f"fivetone.slot{slot_idx:02d}.standard",
                f"No. {slot_idx} Encode Standard",
                RadioSettingValueList(_5T_STDS, current_index=std_idx)))
            _5_add_time(ft_slots, f"fivetone.slot{slot_idx:02d}.time",
                        int(rec.time_10ms),
                        label=f"No. {slot_idx} Time of Encode (ms)",
                        allow_unset=False)
            _5_add_readonly_text(
                ft_slots,
                f"fivetone.slot{slot_idx:02d}.raw_payload",
                f"No. {slot_idx} Encode ID",
                _5_hex(payload),
                48,
            )

        # ── Communication Notes ───────────────────────────────────────────
        # 128 paired entries (Note 000–127) shown as a flat list on one page.
        # Labels: "Note 000 Call ID", "Note 000 Name", "Note 001 Call ID", ...
        # No sub-groups — all 256 settings sit directly on the comm_notes page.
        for _cn_idx in range(_COM_NOTE_ID_COUNT):
            # Call ID — digits 0-9 only, max 5 chars, NUL-padded to 5 bytes
            _id_off = _COM_NOTE_ID_MMAP_OFF + _cn_idx * _COM_NOTE_ID_SIZE
            _id_raw = bytes(self._mmap[_id_off:_id_off + _COM_NOTE_ID_SIZE])
            _id_str = "".join(
                chr(b) for b in _id_raw if 0x30 <= b <= 0x39)  # '0'-'9' only
            comm_notes.append(RadioSetting(
                f"comm_note[{_cn_idx}].call_id",
                f"Note {_cn_idx:03d} Call ID",
                RadioSettingValueString(
                    minlength=0, maxlength=5, current=_id_str,
                    charset=_COM_NOTE_CHARSET_ID + " ")))

            # Name — uppercase A-Z and 0-9, max 6 visible chars,
            # NUL-padded to 8
            _nm_off = _COM_NOTE_NAME_MMAP_OFF + _cn_idx * _COM_NOTE_NAME_SIZE
            _nm_raw = bytes(self._mmap[_nm_off:_nm_off + _COM_NOTE_NAME_SIZE])
            _nm_str = "".join(
                chr(b) for b in _nm_raw
                if (0x41 <= b <= 0x5A) or (0x30 <= b <= 0x39))  # A-Z / 0-9
            _nm_str = _nm_str[:6]  # max 6 visible chars
            comm_notes.append(RadioSetting(
                f"comm_note[{_cn_idx}].name",
                f"Note {_cn_idx:03d} Name",
                RadioSettingValueString(
                    minlength=0, maxlength=6, current=_nm_str,
                    charset=_COM_NOTE_CHARSET_NAME + " ")))

        return group

    # ── DTMF helper ──────────────────────────────────────────────────────

    def _dtmf_set_mem(self, obj, setting, element):
        """Write a DTMF string into a u8[] field using E/* and F/# encoding."""
        encoded = self._dtmf_encode(str(element.value))
        setattr(obj, setting, encoded)

    # ── set_settings ─────────────────────────────────────────────────────

    # ── In-use flags for the 2Tone and 5Tone encode lists ───────────────
    # The radio keeps a 128-bit "in use" bitmap for each list, separate from
    # the slot records: unk_5021 (0x5021000, 2Tone, slots 0-31) and
    # fivetone_flags (0x6021000, 5Tone, slots 0-99).  Bit n of the bitmap
    # (LSB first within each byte) belongs to slot n and is CLEAR when the CPS
    # considers the slot in use.  Confirmed on the 2Tone list by the CPS trace:
    # 0x5021000 read back fe ff fe 7f, with exactly the three slots the CPS had
    # named ("2T0", "2T16", "2T31") cleared.  The 5Tone bitmap has the same
    # shape in every image seen; its polarity is assumed to match.  Without
    # these bits the CPS shows slots written by CHIRP as blank.
    #
    # Only slots whose record changed in a set_settings() call are touched, so
    # the flags of factory-default slots (which hold data but are not flagged)
    # are never changed by an unrelated edit.

    def _tone_slot_records(self):
        o = self._memobj
        two = [bytes(o.twotone_list[i].get_raw()) for i in range(32)]
        five = [bytes(o.fivetone_slots[i].get_raw()) for i in range(100)]
        return two, five

    @staticmethod
    def _slot_name_text(rec, off, length):
        return rec[off:off + length].strip(b"\x00 ")

    def _2tone_slot_in_use(self, old, new):
        """New in-use state of an edited 2Tone slot, or None to leave the
        flag alone.  Factory slots hold default tones without being flagged,
        so data alone does not mean "in use": a name or an edited tone does.
        """
        n_old = self._slot_name_text(old, _TWOTONE_SLOT_NAME_BYTE_OFF,
                                     _TWOTONE_SLOT_NAME_LEN)
        n_new = self._slot_name_text(new, _TWOTONE_SLOT_NAME_BYTE_OFF,
                                     _TWOTONE_SLOT_NAME_LEN)
        if n_new:
            return True
        if n_old:
            return False                 # the name was cleared
        if old[4:8] != new[4:8]:
            return any(new[4:8])         # tone frequencies edited
        return None

    def _5tone_slot_in_use(self, old, new):
        """As above for a 5Tone slot; only the name decides (the factory
        slots all hold the ID 12345, but only slot 0 is flagged)."""
        n_old = self._slot_name_text(old, _FIVETONE_SLOT_NAME_BYTE_OFF,
                                     _FIVETONE_SLOT_NAME_LEN)
        n_new = self._slot_name_text(new, _FIVETONE_SLOT_NAME_BYTE_OFF,
                                     _FIVETONE_SLOT_NAME_LEN)
        if n_new:
            return True
        if n_old:
            return False
        return None

    @staticmethod
    def _set_in_use_bit(flags, idx, in_use):
        """Clear the bit for slot idx when in use, set it when unused."""
        byte, bit = divmod(idx, 8)
        if in_use:
            flags[byte] = int(flags[byte]) & ~(1 << bit) & 0xFF
        else:
            flags[byte] = int(flags[byte]) | (1 << bit)

    def _sync_tone_flags(self, before):
        old_two, old_five = before
        new_two, new_five = self._tone_slot_records()
        o = self._memobj
        for i in range(32):
            if new_two[i] != old_two[i]:
                st = self._2tone_slot_in_use(old_two[i], new_two[i])
                if st is not None:
                    self._set_in_use_bit(o.unk_5021.data, i, st)
        for i in range(100):
            if new_five[i] != old_five[i]:
                st = self._5tone_slot_in_use(old_five[i], new_five[i])
                if st is not None:
                    self._set_in_use_bit(o.fivetone_flags.data, i, st)

    def set_settings(self, settings):
        before = self._tone_slot_records()
        self._apply_settings(settings)
        self._sync_tone_flags(before)

    def _apply_settings(self, settings):
        # Pre-validate remote_stun/kill before touching the mmap.
        # The in-loop check reads the OTHER field from the mmap, so it can only
        # catch the conflict from one direction depending on iteration order.
        # This pass collects both pending UI values first and rejects early if
        # they match, leaving the mmap completely unmodified.
        _pending_rs_rk = {}

        def _collect_rs_rk(s):
            for el in s:
                if not isinstance(el, RadioSetting):
                    _collect_rs_rk(el)
                elif el.get_name() in ("remote_kill.id", "remote_stun.id"):
                    _pending_rs_rk[el.get_name()] = str(el.value).strip()
        _collect_rs_rk(settings)
        _pre_rk = _pending_rs_rk.get("remote_kill.id", "")
        _pre_rs = _pending_rs_rk.get("remote_stun.id", "")
        _cur_rk = self._rs_rk_decode(self._memobj.remote_kill).strip()
        _cur_rs = self._rs_rk_decode(self._memobj.remote_stun).strip()
        if (_pre_rk and _pre_rs and _pre_rk == _pre_rs
                and (_pre_rk != _cur_rk or _pre_rs != _cur_rs)):
            raise errors.RadioError(
                f"Remote Kill and Remote Stun cannot be the same value "
                f"({_pre_rk!r}). Change one before saving.")

        for element in settings:
            if not isinstance(element, RadioSetting):
                self._apply_settings(element)
                continue
            try:
                name = element.get_name()

                # ── 5Tone: write editable fields; skip
                #           computed/text/diagnostic ──
                # Editable: fivetone.common.*, encode_standard, time_10ms.
                # Read-only (skip): mode detection, raw hex dumps, diagnostics.
                # Note: all 5Tone setting names use "fivetone."
                #       prefix (dot, not underscore).
                if name.startswith("fivetone."):
                    if name.startswith("fivetone.info_code"):
                        try:
                            _left, _field = name.rsplit(".", 1)
                            _idx = int(_left.replace(
                                "fivetone.info_code", "")) - 1
                            if 0 <= _idx < _FIVETONE_INFO_COUNT:
                                _off = (_FIVETONE_INFO_STORAGE_MMAP_OFF +
                                        (_idx * _FIVETONE_INFO_SIZE))
                                if _field == "function_option":
                                    _opts = [
                                        "Squelch Off",
                                        "Call All",
                                        "Emergency Alarm",
                                        "Remotely Kill",
                                        "Remotely Stun",
                                        "Remotely Wake Up",
                                        "Group Call",
                                    ]
                                    _val = str(element.value)
                                    self._mmap[_off] = (
                                        _opts.index(_val)
                                        if _val in _opts
                                        else self._clamp(
                                            int(element.value),
                                            0,
                                            len(_opts) - 1,
                                        )
                                    )
                                elif _field == "decode_response":
                                    _opts = ["None", "Beep Tone",
                                             "Beep Tone & Respond"]
                                    _val = str(element.value)
                                    self._mmap[_off + 1] = (
                                        _opts.index(_val)
                                        if _val in _opts
                                        else self._clamp(
                                            int(element.value),
                                            0,
                                            len(_opts) - 1,
                                        )
                                    )
                                elif _field == "information_id":
                                    _chars = "".join(
                                        ch for ch in str(element.value).upper()
                                        if ch in "0123456789ABCDEF")[:12]
                                    self._mmap[_off + 2] = len(_chars)
                                    for _pos in range(12):
                                        self._mmap[_off + 3 + _pos] = (
                                            int(_chars[_pos], 16)
                                            if _pos < len(_chars) else 0)
                        except Exception as _e:
                            LOG.warning(
                                "5Tone information code setting failed %r: %s",
                                name,
                                _e,
                            )
                        continue
                    if name in (
                        "fivetone.bot.decode_standard",
                        "fivetone.eot.decode_standard",
                    ):
                        # data[1] holds the standard as a direct
                        # list index (0–13),
                        # matching the GET path in _5_add_pttid_record.
                        # The common Decoding Standard (data[2])
                        # is also a direct
                        # zero-based index, so there is no raw offset anywhere.
                        try:
                            _rec = (
                                self._memobj.cand_2051
                                if ".bot." in name
                                else self._memobj.cand_2061
                            )
                            _rec.data[1] = self._clamp(
                                int(element.value), 0, 13)
                        except Exception as _e:
                            LOG.warning(
                                "5Tone PTT ID decode standard setting failed"
                                " %r: %s",
                                name,
                                _e,
                            )
                        continue
                    if name.startswith("fivetone.common."):
                        # Common block — byte offsets confirmed
                        # from 0x06012000 trace.
                        try:
                            _field = name.split(".", 2)[2]
                            _data = self._memobj.fivetone_common.data
                            if _field == "self_id":
                                _digits = "".join(
                                    ch
                                    for ch in str(element.value)
                                    if ch.isdigit()
                                )[:5]
                                _digits = _digits.ljust(5, "0")
                                for _i, _ch in enumerate(_digits):
                                    _data[5 + _i] = int(_ch)
                            elif _field == "decode_standard":
                                # zero-based list index: ZVEI1(0), ZVEI2(1), …
                                _data[2] = self._clamp(
                                    int(element.value), 0, 13)
                            elif _field == "decode_response":
                                _data[10] = self._clamp(
                                    int(element.value), 0, 2)
                            elif _field == "decode_tone_time":
                                # raw = ms // 10; valid 3–10 (30–100
                                # ms). Allow 0 (unset/default).
                                _data[4] = self._clamp(
                                    int(element.value) // 10, 0, 10)
                            elif _field == "pretime":
                                _data[11] = self._clamp(
                                    int(element.value) // 10, 1, 255)
                            elif _field == "timelapse_after_encode":
                                _data[12] = self._clamp(
                                    int(element.value) // 10, 1, 255)
                            elif _field == "auto_reset":
                                _data[14] = self._clamp(
                                    int(element.value), 0, 250)
                            elif _field == "pttid_pause":
                                _raw = int(element.value)
                                _data[13] = 0 if _raw == 0 else self._clamp(
                                    _raw, 5, 75)
                            elif _field == "first_delay":
                                _data[15] = self._clamp(
                                    int(element.value) // 10, 1, 255)
                            elif _field == "side_tone":
                                _data[16] = 1 if bool(element.value) else 0
                            elif _field == "stop_code":
                                _data[18] = self._clamp(
                                    int(element.value), 0, 15)
                            elif _field == "stop_time":
                                _data[19] = self._clamp(
                                    int(element.value) // 10, 0, 255)
                            elif _field == "decode_time":
                                _data[20] = self._clamp(
                                    int(element.value) // 10, 0, 200)
                        except Exception as _e:
                            LOG.warning(
                                "5Tone common setting failed %r: %s", name, _e)
                        continue
                    if name.endswith(".name") and name.startswith(
                        "fivetone.slot"
                    ):
                        # Write the slot name directly to mmap at the confirmed
                        # byte offset, bypassing bitwise_parse ambiguity.
                        # Destination: bytes[24:31] of the 32-byte slot record
                        # (the same bytes that do_upload sends as part of the
                        #  full 32-byte write to 57 06 00 20 <slot>).
                        #
                        # Validation (enforced before any mmap write):
                        #   Empty   → allowed; NUL-fills the 7-byte name field.
                        #   Non-empty → must be EXACTLY 7 non-space printable
                        #               ASCII chars (0x21–0x7E).  Spaces are
                        #               not valid; partial-length entries are
                        #               rejected to prevent corrupted names.
                        try:
                            # "slot{NN}"[4:]
                            _slot_idx = int(name.split(".")[1][4:])
                            _sname_base = (_FIVETONE_SLOTS_MMAP_OFF
                                           + _slot_idx * _FIVETONE_SLOT_SIZE
                                           + _FIVETONE_SLOT_NAME_BYTE_OFF)
                            # Strip trailing whitespace —
                            # CHIRP-next settingsedit
                            # may pad the widget value to
                            # maxlength with spaces.
                            _sname_text = str(element.value).strip()
                            if not _sname_text:
                                # Empty → NUL-fill; slot has no name
                                _senc = b"\x00" * _FIVETONE_SLOT_NAME_LEN
                                _svalid = True
                            else:
                                # Filter to printable ASCII (0x20–0x7E).
                                # Spaces in the MIDDLE are valid; strip() above
                                # already removed any
                                # leading/trailing spaces so
                                # none can survive into the stored name.
                                _sfiltered = bytes(
                                    c for c in
                                    _sname_text.encode(
                                        "ascii", errors="ignore")
                                    if 0x20 <= c <= 0x7e)
                                if len(_sfiltered) != _FIVETONE_SLOT_NAME_LEN:
                                    LOG.info(
                                        "5Tone slot name validation failed for"
                                        " %r: must be exactly %d printable"
                                        " chars with no leading or trailing"
                                        " spaces (got %d chars after"
                                        " filtering). Name not written.",
                                        name,
                                        _FIVETONE_SLOT_NAME_LEN,
                                        len(_sfiltered),
                                    )
                                    _svalid = False
                                else:
                                    # Exactly 7 valid chars — no padding needed
                                    _senc = _sfiltered
                                    _svalid = True
                            if _svalid:
                                for _i, _b in enumerate(_senc):
                                    self._mmap[_sname_base + _i] = _b
                                self._mmap[_sname_base +
                                           _FIVETONE_SLOT_NAME_LEN] = 0x00
                        except Exception as _e:
                            LOG.warning(
                                "5Tone slot name failed %r: %s", name, _e)
                    elif name.endswith(".standard"):
                        # fivetone.slot{NN}.standard →
                        # fivetone_slots[NN].encode_standard
                        try:
                            # "slot{NN}"[4:]
                            _slot_idx = int(name.split(".")[1][4:])
                            self._memobj.fivetone_slots[
                                _slot_idx
                            ].encode_standard = self._clamp(
                                int(element.value), 0, 13
                            )
                        except Exception as _e:
                            LOG.warning(
                                "5Tone encode_standard failed %r: %s", name, _e
                            )
                    elif name.endswith(".time"):
                        # map value is ms; radio field time_10ms = ms // 10
                        try:
                            _raw_t = self._clamp(
                                int(element.value) // 10, 0, 10)
                            if name.startswith("fivetone.slot"):
                                _slot_idx = int(name.split(".")[1][4:])
                                _srec = self._memobj.fivetone_slots[_slot_idx]
                                # 0 byte displays as 70 ms; keep
                                # it unless changed
                                if not (
                                    int(_srec.time_10ms) == 0 and _raw_t == 7
                                ):
                                    _srec.time_10ms = _raw_t
                            elif name in (
                                "fivetone.bot.time",
                                "fivetone.eot.time",
                            ):
                                _rec = (
                                    self._memobj.cand_2051
                                    if ".bot." in name
                                    else self._memobj.cand_2061
                                )
                                # A 0 byte is displayed as 70 ms (the CPS
                                # default); leave it at 0 unless the user
                                # picks something other than 70 ms.
                                if not (
                                    int(_rec.data[3]) == 0 and _raw_t == 7
                                ):
                                    _rec.data[3] = _raw_t
                        except Exception as _e:
                            LOG.warning("5Tone time failed %r: %s", name, _e)
                    # All other fivetone.* names (mode, raw,
                    # active, diagnostics) → skip
                    continue

                # ── startup display: encode to exactly 16 ASCII bytes ──
                if name in ("startup_display.line1", "startup_display.line2"):
                    _half = str(element.value).encode("ascii", errors="ignore")
                    _half = _half[:8].ljust(8, b" ")
                    _cur = self._str_from_mem(
                        self._memobj.startup_display.message).ljust(16)
                    _cur = _cur.encode("ascii", errors="replace")[:16]
                    _new = (_half + _cur[8:]) if name.endswith("line1") \
                        else (_cur[:8] + _half)
                    setattr(self._memobj.startup_display,
                            "message", list(_new))
                    continue

                # ── backlight: list index 0-4 = raw 0-4; label
                #               "1"-"5" = raw+1 ──
                if name == "func_settings.backlight":
                    setattr(self._memobj.func_settings, "backlight",
                            self._clamp(int(element.value), 0, 4))
                    continue

                # ── MR channels: RadioSettingValueMap returns
                #                 raw (0-indexed) directly ──
                if name in ("func_settings.up_ch", "func_settings.dn_ch"):
                    field = name.split(".")[1]
                    setattr(self._memobj.func_settings, field,
                            self._clamp(int(element.value), 0, 499))
                    continue

                # ── Priority channels: RadioSettingValueMap returns
                #                       raw (0-indexed) directly ──
                if name in (
                    "scan_menu.prio_ch1_num",
                    "scan_menu.prio_ch2_num",
                ):
                    field = name.split(".")[1]
                    setattr(self._memobj.scan_menu, field,
                            self._clamp(int(element.value), 0, 499))
                    continue
                if name.startswith("emergency_info."):
                    _field = name.split(".", 1)[1]
                    # Skip read-only diagnostic fields
                    if _field in ("location", "raw_3001000"):
                        continue
                    _em_obj = self._memobj.emergency_info
                    if _field == "emergency_alarm":
                        _em_obj.emergency_alarm = self._clamp(
                            int(element.value), 0, 3)
                    elif _field == "eni_type":
                        _em_obj.eni_type = self._clamp(
                            int(element.value), 0, 2)
                    elif _field == "eni_id":
                        # Combined list index → raw eni_id byte:
                        #   index  0-15  → M1-M16 (DTMF): raw = index
                        #   index 16-114 → 1-99  (5Tone): raw = index - 15
                        idx = int(element.value)
                        if idx < 16:
                            _em_obj.eni_id = idx          # M1→raw0, M16→raw15
                        else:
                            _em_obj.eni_id = self._clamp(idx - 15, 1, 99)
                    elif _field in (
                        "alarm_time",
                        "duration_tx",
                        "duration_rx",
                    ):
                        setattr(_em_obj, _field, self._clamp(
                            int(element.value), 1, 255))
                    elif _field == "eni_send_select":
                        _em_obj.eni_send_select = self._clamp(
                            int(element.value), 0, 1)
                    elif _field == "emergency_ch":
                        # 0-based LE u16: channel 1-500 stored as raw 0-499
                        _em_obj.emergency_ch = self._clamp(
                            int(element.value), 0, 499)
                    elif _field == "emergency_cycle":
                        # 0=Continuous, 1-255
                        _em_obj.emergency_cycle = self._clamp(
                            int(element.value), 0, 255)
                    continue

                # ── DTMF id fields: E/* and F/# encoding ──────────────
                if name in _DTMF_ID_FIELDS:
                    toks = name.split(".")
                    obj = getattr(self._memobj, toks[0])
                    self._dtmf_set_mem(obj, toks[1], element)
                    continue

                # ── remote_stun/kill: packed BCD; Kill and Stun must differ ──
                if name in ("remote_kill.id", "remote_stun.id"):
                    new_val = str(element.value).strip()
                    # Determine the other field's current decoded value
                    other_name = (
                        "remote_stun"
                        if name == "remote_kill.id"
                        else "remote_kill"
                    )
                    other_val = self._rs_rk_decode(
                        getattr(self._memobj, other_name)).strip()
                    _stored_val = self._rs_rk_decode(
                        getattr(self._memobj, name.split(".")[0])).strip()
                    if (new_val and other_val and new_val == other_val
                            and new_val != _stored_val):
                        raise errors.RadioError(
                            "Remote Kill and Remote Stun cannot be the same"
                            f" value ({new_val!r}). Change one before saving."
                        )
                    struct_name = name.split(".")[0]
                    obj = getattr(self._memobj, struct_name)
                    self._rs_rk_encode(new_val, obj)
                    continue

                # ── DTMF encode list ───────────────────────────────────
                if name.startswith("dtmf_list["):
                    # name is "dtmf_list[N].m" — extract N without regex
                    try:
                        idx = int(name.split("[")[1].split("]")[0])
                        self._dtmf_set_mem(
                            self._memobj.dtmf_list[idx], "m", element)
                    except (IndexError, ValueError) as _e:
                        LOG.warning(
                            "dtmf_list index parse failed %r: %s", name, _e)
                    continue

                # ── read-only fields: skip silently ───────────────────
                if name in _READONLY_FIELDS:
                    continue

                # ── dtmf_menu.self_id: string of up to 3 digits
                #                       → u8[3] ──────────
                if name == "dtmf_menu.self_id":
                    digits = [
                        int(c) for c in str(element.value) if c.isdigit()
                    ][:3]
                    digits += [0] * (3 - len(digits))  # zero-pad to 3 bytes
                    for i, d in enumerate(digits):
                        self._memobj.dtmf_menu.self_id[i] = d
                    continue

                # ── Logical 2Tone A/B/C/D tone frequencies ───────────────
                if name.startswith("twotone_decode.") and name.endswith(
                    "tone_freq"
                ):
                    _letter = name[len("twotone_decode."):len(
                        "twotone_decode.") + 1].upper()
                    if _letter in ("A", "B", "C", "D"):
                        self._2tone_set_logical_tone_raw(
                            _letter, self._2tone_freq_to_raw(element.value))
                    continue

                # ── 2Tone timing fields (twotone_timing struct
                # from 0x5012000) ─
                if name.startswith("twotone_timing."):
                    _tf = name.split(".", 1)[1]
                    _tt = self._memobj.twotone_timing
                    if _tf == "first_tone_dur":
                        _tt.first_tone_dur = self._clamp(
                            int(element.value), 5, 100)
                    elif _tf == "second_tone_dur":
                        _tt.second_tone_dur = self._clamp(
                            int(element.value), 5, 100)
                    elif _tf == "long_tone_dur":
                        _tt.long_tone_dur = self._clamp(
                            int(element.value), 5, 100)
                    elif _tf == "gap_time":
                        _tt.gap_time = self._clamp(int(element.value), 0, 20)
                    elif _tf == "auto_reset":
                        _tt.auto_reset = self._clamp(
                            int(element.value), 0, 250)
                    elif _tf == "side_tone":
                        _tt.side_tone = 1 if bool(element.value) else 0
                    elif _tf == "decode_response":
                        _tt.decode_response = self._clamp(
                            int(element.value), 0, 2)
                    elif _tf == "call_format":
                        _tt.call_format = self._clamp(
                            int(element.value), 0, 14)
                    elif _tf == "btone_freq":
                        try:
                            raw_hz = max(2880, min(31160, round(
                                float(str(element.value)) * 10)))
                            if raw_hz != int(_tt.btone_freq):
                                _c = self._2tone_coeff(raw_hz)
                                self._memobj.twotone_menu.unk_coeff_b = _c[0]
                                _tt.separator = _c[1]
                                _tt.timing_prefix = _c[2]
                                _tt.btone_freq = raw_hz
                                self._2tone_mirror_menu()
                        except (ValueError, TypeError) as _e:
                            LOG.warning("BTone parse failed: %s", _e)
                    # timing_hdr/reserved/checksum are read-only from radio
                    continue

                # ── 2Tone read-only DSP coeff — skip write
                # ─────────────────────
                if name in ("twotone_menu.unk_coeff",
                            # Legacy TBD names from old driver versions:
                            "twotone_menu.second_decode_tbd",
                            "twotone_menu.call_format_tbd",
                            "twotone_menu.timing_tbd",
                            "twotone_dec.call_format",
                            "twotone_dec.decode_response",
                            "twotone_dec.btone_tbd",
                            "twotone_enc.first_tone_dur",
                            "twotone_enc.second_tone_dur",
                            "twotone_enc.long_tone_dur",
                            "twotone_enc.gap_time",
                            "twotone_enc.auto_reset",
                            "twotone_enc.side_tone",
                            "twotone_menu.btone_freq",
                            "twotone_menu.btone_freq_tbd",
                            "twotone_menu.unk_bytes",
                            "twotone_menu.decode_response",
                            "twotone_menu.first_tone_dur",
                            "twotone_menu.second_tone_dur",
                            "twotone_menu.long_tone_dur",
                            "twotone_menu.gap_time",
                            "twotone_menu.auto_reset",
                            "twotone_menu.side_tone",
                            "twotone_menu.call_format") \
                        or name.startswith("twotone_cand_"):
                    continue

                # ── 2Tone frequency string fields → LE u16 × 0.1 Hz ──────────
                if name in ("twotone_menu.first_decode_freq",
                            "twotone_menu.inactive_freq_1",
                            "twotone_menu.inactive_freq_2"):
                    try:
                        raw_hz = round(float(str(element.value)) * 10)
                        raw_hz = max(2880, min(31160, raw_hz))
                        setattr(self._memobj.twotone_menu,
                                name.split(".")[1], raw_hz)
                    except (ValueError, TypeError) as _e:
                        LOG.warning("2Tone freq parse failed %r: %s", name, _e)
                    continue

                # ── 2Tone slot list
                # ────────────────────────────────────────────
                if name.startswith("twotone_list["):
                    try:
                        _inside = name[len("twotone_list["):]
                        _idx_s, _field = _inside.split("].", 1)
                        _slot_idx = int(_idx_s)
                        if _field == "name":
                            # Write the name DIRECTLY into the
                            # mmap at the exact
                            # byte offset that
                            # _write_2tone_slot_pairs reads from.
                            # This eliminates the bitwise_parse
                            # offset ambiguity:
                            # both paths now use
                            # _TWOTONE_SLOT_MMAP_OFF as their
                            # authoritative base, so the name the user edits is
                            # guaranteed to be the name that reaches the radio.
                            #
                            # Target: mmap[base + slot*16 + 8 :
                            #         +7]  (name field)
                            #         mmap[base + slot*16 + 15]
                            #         (null_end)
                            # These are bytes[8:14] and byte[15] of the 16-byte
                            # record that _write_2tone_slot_pairs sends as:
                            #   57 05 00 10 <idx> <16 bytes> <checksum>
                            #
                            # NOT in comm-note table (57 04 01
                            # 08 = 0x04010800).
                            # NOT in 5Tone table     (57 06 00
                            # 20 = 0x06002000).
                            _name_base = (
                                _TWOTONE_SLOT_MMAP_OFF
                                + _slot_idx * _TWOTONE_SLOT_RECORD_SIZE
                                + _TWOTONE_SLOT_NAME_BYTE_OFF
                            )
                            # CPS name rules (confirmed by user testing):
                            #   leading spaces  → preserved in storage
                            #   internal spaces → preserved in storage
                            #   trailing spaces → stripped before storage
                            # Use rstrip() not strip() so
                            # leading spaces survive.
                            _name_text = str(element.value).rstrip()
                            if not _name_text:
                                _enc = b"\x00" * _TWOTONE_SLOT_NAME_LEN
                            else:
                                _raw = (_name_text
                                        .encode("ascii", errors="ignore")
                                        [:_TWOTONE_SLOT_NAME_LEN])
                                _raw = bytes(
                                    c for c in _raw if 0x20 <= c <= 0x7e)
                                _enc = _raw.ljust(_TWOTONE_SLOT_NAME_LEN, b" ")
                            for _i, _b in enumerate(_enc):
                                self._mmap[_name_base + _i] = _b
                            # Force null_end byte via integer
                            # index (MemoryMapBytes
                            # does not support slice assignment)
                            self._mmap[_name_base +
                                       _TWOTONE_SLOT_NAME_LEN] = 0x00
                        elif _field in ("tone1_freq", "tone2_freq"):
                            _slot = self._memobj.twotone_list[_slot_idx]
                            try:
                                _blank = float(str(element.value).strip()) == 0
                            except ValueError:
                                _blank = False
                            self._2tone_slot_set_freq(
                                _slot, _field,
                                0 if _blank
                                else self._2tone_freq_to_raw(element.value))
                    except Exception as _e:
                        LOG.warning(
                            "2Tone slot setting failed %r: %s", name, _e)
                    continue

                # ── Communication Notes
                # ───────────────────────────────────────
                # name format: "comm_note[<idx>].call_id" or
                #              "comm_note[<idx>].name"
                if name.startswith("comm_note["):
                    try:
                        _cn_m = name.index("].")
                        _cn_idx = int(name[len("comm_note["):_cn_m])
                        _cn_field = name[_cn_m + 2:]
                        if not (0 <= _cn_idx < _COM_NOTE_ID_COUNT):
                            raise ValueError(f"index out of range: {_cn_idx}")

                        if _cn_field == "call_id":
                            # Keep only digits; truncate to 5;
                            # NUL-pad to 5 bytes
                            _raw = "".join(
                                c
                                for c in str(element.value).strip()
                                if c in _COM_NOTE_CHARSET_ID
                            )[:_COM_NOTE_ID_SIZE]
                            _enc = _raw.encode("ascii").ljust(
                                _COM_NOTE_ID_SIZE, b"\x00")
                            _off = (
                                _COM_NOTE_ID_MMAP_OFF
                                + _cn_idx * _COM_NOTE_ID_SIZE
                            )
                            # MemoryMapBytes.__setitem__ only
                            # accepts integer keys;
                            # slice assignment raises TypeError
                            # (int() of 'slice').
                            # Write byte-by-byte using integer indices.
                            for _i, _b in enumerate(_enc):
                                self._mmap[_off + _i] = _b

                        elif _cn_field == "name":
                            # Force uppercase; keep only A-Z/0-9; max 6 chars;
                            # NUL-pad to 8 bytes (max 6 visible per spec)
                            _raw = "".join(
                                c for c in str(element.value).strip().upper()
                                if c in _COM_NOTE_CHARSET_NAME)[:6]
                            _enc = _raw.encode("ascii").ljust(
                                _COM_NOTE_NAME_SIZE, b"\x00")
                            _off = (
                                _COM_NOTE_NAME_MMAP_OFF
                                + _cn_idx * _COM_NOTE_NAME_SIZE
                            )
                            for _i, _b in enumerate(_enc):
                                self._mmap[_off + _i] = _b

                    except Exception as _e:
                        LOG.warning(
                            "Comm Note setting failed %r: %s", name, _e)
                    continue

                # ── generic memobj.struct.field handler
                # ───────────────────────
                # Handles any remaining func_settings.*,
                # scan_menu.*, dtmf_menu.*
                # fields not caught by a specific handler above.
                # int(element.value) works universally across
                # all RadioSettingValue types:
                #   List -> index (= raw), Boolean -> 0/1,
                #   Integer -> int, Map -> raw int
                if '.' in name and '[' not in name:
                    _sn, _fn = name.split('.', 1)
                    try:
                        _obj = getattr(self._memobj, _sn, None)
                        if _obj is not None:
                            setattr(_obj, _fn,
                                    self._clamp(int(element.value), 0, 255))
                            continue
                    except Exception:
                        pass

                # ── fallback: shouldn't normally reach here ────────────
                LOG.warning("set_settings: unhandled setting %r", name)

            except errors.RadioError:
                raise  # validation errors must propagate to abort the upload
            except Exception as e:
                LOG.warning("Failed to apply setting %r: %s",
                            element.get_name(), e)


@directory.register
class AnyTone779UV(RA25UVRadio):
    VENDOR = "AnyTone"
    MODEL = "779UV"
    ALLOWED_RADIO_TYPES = {b'AT779UV': [b'V200']}


@directory.register
class RadioddityDB20G(AnyTone779UV):
    VENDOR = "Radioddity"
    MODEL = "DB20-G"
