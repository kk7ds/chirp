# Copyright 2010 Dan Smith <dsmith@danplanet.com>
# Copyright 2017 Nicolas Pike <nick@zbm2.com>
# Copyright 2026 Federico Zotti <https://github.com/Fede-26>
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

import logging

from chirp.drivers import yaesu_clone
from chirp import chirp_common, directory, bitwise
from chirp import errors
from chirp import memmap
from chirp.settings import RadioSettingGroup, RadioSetting, RadioSettings, \
    RadioSettingValueString, RadioSettingValueList, \
    RadioSettingValueBoolean, RadioSettingValueMap, \
    InvalidValueError
from chirp import util

import string
LOG = logging.getLogger(__name__)

# Notes on the memory layout, checked against the main CPU firmware
# version 1.11 of the radio.
#
# - Offsets are offsets in the clone image. The first 10 bytes are the
#   model header; the address in the radio's EEPROM is offset + 0x136.
# - Settings use the numbers and names of the set mode items as the radio
#   shows them (for example "48 RXSAVE").
# - Some blocks are stored twice, each copy ending with an 8-bit sum of
#   the bytes before it: the system block (0x05CA, spare 0x060A) and the
#   saved state of VFO A (0x064A, spare 0x06CA), B (0x074A, 0x07CA) and C
#   (0x084A, 0x08CA). At power-on the radio loads the spare copy whenever
#   its sum is right, so a value in these blocks must be written to both
#   copies, and both sums updated (update_checksums).
# - A memory exists when bits 0 and 1 of its flag byte are both set. The
#   radio leaves an unused slot as flag 0x00 and a record of 0xFF bytes.
# - Values that the radio menu never writes, and bits whose meaning is
#   not known, are kept as read: the driver writes a field only when its
#   value changes.

MEM_STRUCTS = """
    struct flagslot {                   // One byte per memory, see the notes above
    u8 nosubvfo:1,                      // Skipped in VFO B
    unknown:3,
    pskip:1,                            // SCN.SKP SELECT (preferential scan)
    skip:1,                             // SCN.SKP SKIP
    used:1,                             // Cleared when the radio deletes a memory
    valid:1;                            // Kept on delete: the radio can restore it
    };

    struct memslot {                    // 32 bytes per memory
    u8 display_tag:1,                   // 0 show the frequency, 1 the name
    step_manual:1,                      // Set by the STEP editor
    deviation:1,                        // W/N.DEV: 0 wide, 1 narrow (NFM)
    clock_shift:1,                      // CLK.SFT: A, B
    unknown1:4;
    u8 mode:2,                          // RX MOD: 0 FM, 1 AM
    duplex:2,                           // DUPLEX
    tune_step:4;                        // Index in STEPS (7 is 25 kHz)
    bbcd freq[3];
    u8 power:2,                         // POWER_LEVELS
    digmode:2,                          // 0 analog, 1 AMS, 2 DN, 3 VW
    tone_mode:4;                        // Squelch type, index in TMODES
    u8 charsetbits[2];                  // Character set of the name
    char label[6];                      // Name: the 6 characters shown
    char label_tail[10];                // Name: other 10, 0xFF padded
    bbcd offset[3];
    u8 unknown5:2,
    tone:6;                             // Index in chirp_common.TONES
    u8 unknown6:1,
    dcs:7;                              // Index in chirp_common.DTCS_CODES
    u8 dcs_inv:3,                       // DCS.INV: DCS_INV
    pr_freq:5;                          // PR FRQ: 300 Hz + 100 Hz * n
    u8 ams_mode:2,                      // Current mode with AMS: DN, VW, FM, AM
    unknown8_3:1,                       // A field 0-2, read on receive
    unknown8_4:1,
    rf_squelch:4;                       // RF SQL: OFF, S1-S9
    u8 unknown10:2,                     // Bit 7: record loaded in VFO C
       att:1,                           // ANT.ATT
       auto_step:1,                     // STEP: automatic
       auto_mode:1,                     // RX MOD: automatic
       bell:3;                          // BELL: the menu writes 0 OFF, 1 ON
    };
    """

MEM_SETTINGS_FORMAT = """
    #seekto 0x047e;
    struct {
    u8 unknown1;
    u8 flag;                            // 36 OPN.MSG   OFF / DC / MSG
    u16 charsetbits;                    // One bit per character, as names
    char text[6];                       // Shown at power on with MSG
    char text_tail[10];                 // Rest of the text, 0xFF padded
    } opening_message;

    // 0x0492: 38 PAG.CDR and 39 PAG.CDT, the pager codes for receive and
    // transmit. Two numbers each, stored as 0-49 and shown as 01-50; the
    // two numbers of a code are different.
    u8 pager_rx[2];
    u8 pager_tx[2];

    u8 password_digits[4];              // 41 PSWDWT    One digit per byte, 0xFF = none

    // 0x049a
    struct {
    u8 unknown0:4,
    squelch:4;              // Noise squelch level, set with F + MONI and the dial
    } squelch_settings;

    #seekto 0x04ba;
    struct {
    u8 unknown:3,
    scan_resume:5;          // 52 SCN.RSM   Configure the scan stop mode settings. 2.0 S - 5.0 S - 10.0 S / BUSY / HOLD
    u8 unknown1:3,
    dw_resume_interval:5;   // 22 DW RSM    Configure the scan stop mode settings for Dual Receive. 2.0S-10.0S/BUSY/HOLD
    u8 unknown2;
    u8 unknown3:3,
    apo:5;                  // 02 APO       Set the length of time until the transceiver turns off automatically.
    u8 unknown4:6,
    gm_ring:2;              // 24 GM RNG    Select the beep option while receiving digital GM info. OFF/IN RNG/ALWAYS
    u8 unknown5:3,
    bell_rings:5;           // 08 BELL      Number of bell rings. 1 T - 20 T / CONT
    } first_settings;

    //#seekto 0x04c0;
    struct {
    u8 unknown1:5,
    beep_level:3;           // 05 BEP.LVL   Beep volume setting LEVEL1 - LEVEL4 - LEVEL7
    u8 unknown2:6,
    beep_select:2;          // 04 BEEP      Sets the beep sound function OFF / KEY+SC / KEY
    } beep_settings;

    #seekto 0x04ce;
    struct {
    u8 lcd_dimmer;                      // 14 DIMMER    Display brightness
    u8 dtmf_delay;                      // 18 DT DLY    DTMF delay
    u8 unknown0[3];
    u8 unknown1:4,
    unknown1_2:4;
    u8 lamp;                            // 28 LAMP      Set the duration time of the backlight and keys to be lit
    u8 lock;                            // 30 LOCK      Configure the lock mode setting. KEY/DIAL/K+D/PTT/K+P/D+P/ALL
    u8 unknown2_1;
    u8 mic_gain;                        // 31 MCGAIN    Adjust the microphone gain level
    u8 unknown2_3;
    u8 dw_interval;                     // 21 DW INT Set the priority memory ch mon int during Dual RX 0.1S-5.0S-10.0S
    u8 ptt_delay;                       // 42 PTT.DLY   Set the PTT delay time. OFF / 20 ms / 50 ms / 100 ms / 200 ms
    u8 rx_save;                         // 48 RXSAVE    Set the battery save time. OFF / 0.2 s - 60.0 s
    u8 scan_restart;                    // 53 SCN.STR   Set the scanning restart time.  0.1 s - 2.0 s - 10.0 s
    u8 unknown2_5;
    u8 unknown2_6;
    u8 unknown4[5];
    u8 tot;                             // 56 TOT       Set the transmission timeout timer
    u8 unknown5[3];
    u8 vfo_mode:1,                      // 60 VFO.MOD   Set freq setting range in the VFO mode by DIAL knob. ALL / BAND
    unknown7:1,
    scan_lamp:1,                        // 51 SCN.LMP   Set the scan lamp ON or OFF when scanning stops On/Off
    ts_speed:1,                         // 58 TS SPD    Tone search speed. FAST / SLOW
    ars:1,                              // 45 RPT.ARS   Turn the ARS function on/off.
    dtmf_speed:1,                       // 20 DT SPD    Set DTMF speed
    sql_exp:1,                          // 54 SQL.EXP   Split tone/DCS squelch. SPL.OFF / SPL.ON
    dtmf_mode:1;                        // DT A/M      DTMF memories sent by hand or automatically
    u8 unknown8_0:1,
    ts_mute:1,                          // 57 TS MUT    Mute audio during tone search. OFF / ON
    unknown8_3:1,
    bclo:1,                             // 03 BCLO      Turns the busy channel lockout function on/off.
    beep_edge:1,                        // 06 BEP.EDG   Sets the beep sound ON or OFF when a band edge is encountered.
    unknown8_6:1,
    unknown8_7:1,
    unknown8_8:1;
    u8 unknown9_1:1,
    unknown9_2:1,
    unknown9_3:1,
    unknown9_4:1,
    unknown9_5:1,
    unknown9_0:1,
    home_rev:1,                         // 26 HM/RV     Select the function of the [HM/RV] key.
    moni:1;                             // 32 M/T-CL    Select the function of the [MONI/T-CALL] switch.
    u8 unknown9_6:2,
    gm_interval:2,                      // 25 GM INT Set tx interval of digital GM information. OFF / NORMAL / LONG
    unknown10:1,
    memory_protect:1,                   // Not in the menu: no memory can be stored
    unknown10_2:1,
    mw_mode:1;                          // 34 MW MD     Channel offered when storing a memory. LOWER / NEXT
    u8 timed_vol:1,                     // Not in the menu: VOL stays active for 3 s
    unknown11:2,
    wx_alert:1,                         // 61 WX ALT    Weather alert (USA version). OFF / ON
    unknown11_2:3,
    password:1;                         // 40 PASSWD    Ask the password at power on
    u8 unknown12:1,
    unknown12_2:1,
    unknown12_3:1,
    unknown12_4:1,
    home_vfo:1,                         // 27 HM-VFO    Turn transfer VFO to the Home channel ON or OFF.
    pager_answer_back:1,                // 37 PAG.ABK   Pager answer back. OFF / ON
    unknown12_7:1,
    dw_rt:1;                            // 23 DW RVT Turn "Priority Channel Revert" feature ON or OFF during Dual Rx.
    u8 unknown33;
    u8 unknown34;
    u8 unknown35;
    u8 unknown36;
    u8 unknown37:7,
    busy_led:1;                         // 10 BSY.LED   LED on while receiving
    u8 unknown38;
    u8 unknown39;
    u8 unknown40;
    u8 unknown41;
    u8 unknown42;
    u8 unknown43;
    u8 unknown44;
    u8 unknown45;
    u8 prog_key1;           // Set mode item on the P1 key
    u8 prog_key2;           // Set mode item on the P2 key
    } scan_settings;

    // For each bank, the byte offset in bank_members of the member that
    // the radio shows first, or 0xFFFF if the bank has no members. The
    // radio skips a bank whose offset is 0xFFFF or points to a free slot.
    // The first table belongs to VFO A, the second one to VFO B.
    #seekto 0x54a;
    struct {
    u16 in_use;
    } bank_used[24];

    #seekto 0x592;
    struct {
    u16 in_use;
    } bank_used_b[24];

    // The priority channel of Dual Watch, a record number or 0xFFFF, in
    // the system block (0x05CA-0x0609) and its spare copy (0x060A-0x0649)
    #seekto 0x05CC;
    u16 priority;
    #seekto 0x060C;
    u16 priority_spare;

    // The current bank of the VFO A state (0..23, 0xFFFF if none) and
    // the byte offset of the current member in it, in both copies. In
    // memory mode the BAND key enters the bank mode from this bank, and
    // shows NO BNK when there is none.
    #seekto 0x0654;
    struct {
    u16 bank;
    u16 offset;
    } vfo_a_bank;

    // 50 SCV.WTH and 49 SCM.WTH, in the VFO A state: 3 BAND, 4 ALL. The
    // radio uses other values internally, and shows them as BAND.
    #seekto 0x069A;
    u8 vfo_scan_width;
    u8 memory_scan_width;

    #seekto 0x06B6;
    struct {
    u8 unknown1:3,
    volume:5;               // Volume, in the VFO A state
    } scan_settings_2;

    // The VFO A state (0x064A-0x06C9) has a spare copy at 0x06CA-0x0749.
    // Each copy ends with a sum of its first 127 bytes. At power-on the
    // radio loads the spare copy whenever its sum is right, and rewrites
    // the first copy from it: a change to the first copy alone is lost.
    #seekto 0x06D4;
    struct {
    u16 bank;
    u16 offset;
    } vfo_a_bank_spare;

    #seekto 0x071A;
    u8 vfo_scan_width_spare;
    u8 memory_scan_width_spare;

    #seekto 0x0736;
    struct {
    u8 unknown1:3,
    volume:5;
    } scan_settings_2_spare;

    #seekto 0x094a;                     // DTMF Memories
    struct {
    u8 memory[16];
    } dtmf[10];

    // Bank names: character set, 16 characters, 6 of them shown
    #seekto 0x0EFE;
    struct {
    u8 unknown[2];
    u8 name[6];
    u8 unknown1[10];
    } bank_info[24];

    // One home channel per band, without a flag
    #seekto 0x10CA;
    struct memslot home[12];

    // Members of each bank in any order: memory number - 1 in bits 0-10,
    // a type in bits 11-14, 0xFFFF for a free slot
    #seekto 0x154a;
    struct {
    u16 channel[100];
    } bank_members[24];
"""

MEM_SETTINGS_FORMAT_HI = """
    #seekto 0xCF30;
    struct {
    u8 unknown0;
    u8 unknown1;
    u8 unknown2;
    u8 unknown3;
    u8 unknown4;
    u8 unknown5;
    u8 unknown6;
    u8 digital_popup;                   // 15 DIG.POP   Call sign display pop up time
    } digital_settings_more;

    #seekto 0xCF7C;
    struct {
    u8 unknown0:6,
    ams_tx_mode:2;                      // AMS TX Mode  Short Press AMS button AMS TX Mode
    u8 unknown1;
    u8 unknown2:7,
    standby_beep:1;                     // 07 BEP.STB   Standby Beep in the digital C4FM mode. On/Off
    u8 unknown3;
    u8 unknown4:6,
    gm_ring:2;                          // Not used: 24 GM RNG is first_settings.gm_ring
    u8 unknown5;
    u8 rx_dg_id;                        // RX DG-ID     Long Press Mode Key, Mode Key to select, Dial
    u8 tx_dg_id;                        // TX DG-ID     Long Press Mode Key, Dial
    u8 unknown6:7,
    vw_mode:1;                          // 16 DIG VW    Turn the VW mode selection ON or OFF
    u8 unknown7;
    } digital_settings;

    """

MEM_FORMAT = """
    // The flags and records of the memories are followed by those of the
    // 99 skip search frequencies (one more slot that the radio never
    // uses) and of the 50 PMS pairs (L, U).
    // 0x280A, right after bank_members
    struct flagslot flag[%d];
    struct flagslot flag_skip[100];
    struct flagslot flag_pms[100];

    #seekto 0x2D4A;
    struct memslot memory[%d];
    struct memslot skip_search[100];
    struct memslot pms[100];
    """

MEM_CALLSIGN_FORMAT = """
    #seekto 0x0cece;
    struct {
    u8 unknown:1,
    dg_id:7;                        // 63 W-DGID    WIRES-X DG-ID. AUTO / DGID01 - DGID99
    } wires;

#seekto 0x0ced0;
    struct {
    char callsign[10];              // 64 MYCALL    Set the call sign. (up to 10 characters)
    u16 charset;                    // character set ID
    } my_call;
    """

MEM_CHECKSUM_FORMAT = """
    #seekto 0xFECA;
    u8 checksum;
    """

# Squelch types of the radio; None for JR FRQ, PR FRQ, PAGER and an unused
# value, which CHIRP cannot represent
TMODES = ["", "Tone", "TSQL", "DTCS", "TSQL-R", None, None, None, None,
          "DTCS->", "Tone->DTCS", "DTCS->Tone"]
DUPLEX = ["", "-", "+", "split"]

MODES = ["FM", "NFM", "AM", "DN"]
# Current modes of a memory: the radio stores them in digmode and, with
# AMS, in ams_mode
DIGMODE_ANALOG, DIGMODE_AMS, DIGMODE_DN, DIGMODE_VW = range(4)
AMS_DN, AMS_VW, AMS_FM, AMS_AM = range(4)

# 9 kHz (10) only in the medium wave band
STEPS = [5, 6.25, 8.33, 10, 12.5, 15, 20, 25, 50, 100, 9]
RFSQUELCH = ["OFF", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9"]
DCS_INV = ["RXNTXN", "RXRTXN", "RXBTXN", "RXNTXR", "RXRTXR", "RXBTXR"]
PR_FREQS = ["%d Hz" % (300 + 100 * x) for x in range(28)]
CLOCK_SHIFT = ["A", "B"]

SKIPS = ["", "S", "P"]

# Special channels, numbered after the 900 memories: the 99 skip search
# frequencies (records 900-998), the 50 PMS pairs (records 1000-1099) and
# the home channel of each of the 12 bands
SKIP_NAMES = ["Skip%d" % i for i in range(901, 1000)]
PMS_NAMES = ["%s%d" % (c, i) for i in range(1, 51) for c in "LU"]
HOME_NAMES = ["Home%d" % i for i in range(1, 13)]
SPECIALS = SKIP_NAMES + PMS_NAMES + HOME_NAMES
NO_PRIORITY = 0xFFFF
FT70_DTMF_CHARS = list("0123456789ABCDEF-")

CHARSET = ["%i" % int(x) for x in range(0, 10)] + \
          [chr(x) for x in range(ord("A"), ord("Z") + 1)] + \
          [" ", ] + \
          [chr(x) for x in range(ord("a"), ord("z") + 1)] + \
          list(".,:;*#_-/&()@!?^ ") + list("\x00" * 100)

POWER_LEVELS = [chirp_common.PowerLevel("Hi", watts=5.00),
                chirp_common.PowerLevel("Mid", watts=2.00),
                chirp_common.PowerLevel("Low", watts=.50)]


class FT70Bank(chirp_common.NamedBank):
    """A FT70 bank"""

    def get_name(self):
        _bank = self._model._radio._memobj.bank_info[self.index]
        name = ""
        for i in _bank.name:
            if i == 0xff:
                break
            name += chr(i & 0xFF)
        return name.rstrip()

    def set_name(self, name):
        _bank = self._model._radio._memobj.bank_info[self.index]
        # As memory names: 16 characters stored, 6 shown; leave them and
        # their character set alone unless the name changes, then clear
        # the other 10
        if name[:6].rstrip() == self.get_name():
            return
        _bank.name = [ord(x) for x in name.ljust(6, chr(0xFF))[:6]]
        _bank.unknown = [0x00, 0x00]
        _bank.unknown1 = [0xFF] * 10


class FT70BankModel(chirp_common.BankModel):
    """A FT70 bank model"""

    def __init__(self, radio, name='Banks'):
        super(FT70BankModel, self).__init__(radio, name)

        _banks = self._radio._memobj.bank_info
        self._bank_mappings = []
        for index, _bank in enumerate(_banks):
            bank = FT70Bank(self, "%i" % index, "BANK-%i" % index)
            bank.index = index
            self._bank_mappings.append(bank)

    def get_num_mappings(self):
        return len(self._bank_mappings)

    def get_mappings(self):
        return self._bank_mappings

    @staticmethod
    def _is_memory(slot):
        # Bits 11-14 of a slot hold a type, 0 for the memory channels;
        # the other types belong to the radio's preset banks.
        return slot != 0xFFFF and slot & 0x7800 == 0

    def _channel_numbers_in_bank(self, bank):
        # The radio walks all 100 slots, whatever the bank offset says
        _members = self._radio._memobj.bank_members[bank.index]
        return set([int(ch) + 1 for ch in _members.channel
                    if self._is_memory(int(ch))])

    @staticmethod
    def _fix_bank_offset(offset, slots):
        """Return @offset if it points to a used slot, else the offset of
        the first used slot, or 0xFFFF if there is none"""
        offset = int(offset.in_use)
        if offset != 0xFFFF and offset // 2 < len(slots) and \
                slots[offset // 2] != 0xFFFF:
            return offset
        for index, slot in enumerate(slots):
            if slot != 0xFFFF:
                return index * 2
        return 0xFFFF

    def _update_bank_offsets(self, bank):
        _members = self._radio._memobj.bank_members[bank.index]
        slots = [int(ch) for ch in _members.channel]
        _bank_used = self._radio._memobj.bank_used[bank.index]
        _bank_used.in_use = self._fix_bank_offset(_bank_used, slots)
        # The radio itself adds members only through the VFO A table, so
        # leave a bank out of VFO B, but do not leave it on a free slot
        _bank_used_b = self._radio._memobj.bank_used_b[bank.index]
        if int(_bank_used_b.in_use) != 0xFFFF:
            _bank_used_b.in_use = self._fix_bank_offset(_bank_used_b, slots)

    def add_memory_to_mapping(self, memory, bank):
        if memory.number > 900:
            raise errors.RadioError("Special channels cannot be in a bank")
        if memory.number in self._channel_numbers_in_bank(bank):
            return
        _members = self._radio._memobj.bank_members[bank.index]
        for index, slot in enumerate(_members.channel):
            if slot == 0xFFFF:
                _members.channel[index] = memory.number - 1
                break
        else:
            raise Exception("Too many entries in bank %d" % bank.index)
        self._update_bank_offsets(bank)

    def remove_memory_from_mapping(self, memory, bank):
        if memory.number not in self._channel_numbers_in_bank(bank):
            raise Exception("Memory %i is not in bank %s. Cannot remove" %
                            (memory.number, bank))
        _members = self._radio._memobj.bank_members[bank.index]
        for index, slot in enumerate(_members.channel):
            if self._is_memory(int(slot)) and int(slot) + 1 == memory.number:
                _members.channel[index] = 0xFFFF
        self._update_bank_offsets(bank)

    def get_mapping_memories(self, bank):
        memories = []
        for channel in self._channel_numbers_in_bank(bank):
            memories.append(self._radio.get_memory(channel))

        return memories

    def get_memory_mappings(self, memory):
        banks = []
        for bank in self.get_mappings():
            if memory.number in self._channel_numbers_in_bank(bank):
                banks.append(bank)

        return banks


@directory.register
class FT70Radio(yaesu_clone.YaesuCloneModeRadio):
    """Yaesu FT-70DE"""
    BAUD_RATE = 38400
    VENDOR = "Yaesu"
    MODEL = "FT-70D"
    FORMATS = [directory.register_format('FT-70D ADMS-10', '*.ft70d')]

    _model = b"AH51G"
    _adms_ext = '.ft70d'

    _memsize = 65227  # 65227 read from dump
    _block_lengths = [10, 65217]
    _block_size = 32
    _mem_params = (900,  # size of memories array
                   900,  # size of flags array
                   )

    _has_vibrate = False
    _has_af_dual = True

    _BEEP_SELECT = ("Off", "Key+Scan", "Key")
    _OPENING_MESSAGE = ("Off", "DC", "Message")
    _MIC_GAIN = ("Level 1", "Level 2", "Level 3", "Level 4", "Level 5", "Level 6", "Level 7", "Level 8", "Level 9")
    # The radio has TX AUT, TX MAN, TX FM, TX DIG; its menu skips TX MAN
    _AMS_TX_MODE = [("TX Auto", 0), ("TX FM", 2), ("TX DIGITAL", 3)]
    _VW_MODE = ("On", "Off")
    _DIG_POP_UP = ("Off", "2sec", "4sec", "6sec", "8sec", "10sec", "20sec", "30sec", "60sec", "Continuous")
    _STANDBY_BEEP = ("On", "Off")
    _SCAN_RESUME = ["%.1fs" % (0.5 * x) for x in range(4, 21)] + \
                   ["Busy", "Hold"]
    _SCAN_RESTART = ["%.1fs" % (0.1 * x) for x in range(1, 10)] + \
                    ["%.1fs" % (0.5 * x) for x in range(2, 21)]
    _LAMP_KEY = ["Key %d sec" % x
                 for x in range(2, 11)] + ["Continuous", "OFF"]
    _LCD_DIMMER = ["Level %d" % x for x in range(1, 7)]
    _TOT_TIME = ["Off"] + ["%.1f min" % (0.5 * x) for x in range(1, 21)]
    _OFF_ON = ("Off", "On")
    _ON_OFF = ("On", "Off")
    _DTMF_MODE = ("Manual", "Auto")
    _DTMF_SPEED = ("50ms", "100ms")
    _DTMF_DELAY = ("50ms", "250ms", "450ms", "750ms", "1000ms")
    _TEMP_CF = ("Centigrade", "Fahrenheit")
    _APO_SELECT = ("Off", "0.5H", "1.0H", "1.5H", "2.0H", "2.5H", "3.0H", "3.5H", "4.0H", "4.5H", "5.0H",
                   "5.5H", "6.0H", "6.5H", "7.0H", "7.5H", "8.0H", "8.5H", "9.0H", "9.5H", "10.0H", "10.5H",
                   "11.0H", "11.5H", "12.0H")
    _MONI_TCALL = ("Monitor", "Tone-CALL")
    _HOME_REV = ("Home", "Reverse")
    _SCAN_WIDTH = ("BAND", "ALL")
    _LOCK = ("KEY", "DIAL", "Key+Dial", "PTT", "Key+PTT", "Dial+PTT", "ALL")
    _PTT_DELAY = ("Off", "20 ms", "50 ms", "100 ms", "200 ms")
    _BEEP_LEVEL = ("Level 1", "Level 2", "Level 3", "Level 4", "Level 5", "Level 6", "Level 7")
    _SET_MODE = ("Level 1", "Level 2", "Level 3", "Level 4", "Level 5", "Level 6", "Level 7")
    _RX_SAVE = ("OFF", "0.2s", ".3s", ".4s", ".5s", ".6s", ".7s", ".8s", ".9s", "1.0s", "1.5s",
                "2.0s", "2.5s", "3.0s", "3.5s", "4.0s", "4.5s", "5.0s", "5.5s", "6.0s", "6.5s", "7.0s",
                "7.5s", "8.0s", "8.5s", "9.0s", "9.5s", "10.0s", "15s", "20s", "25s", "30s", "35s", "40s", "45s", "50s", "55s",
                "60s")
    _VFO_MODE = ("ALL", "BAND")
    _VFO_SCAN_MODE = ("BAND", "ALL")
    _MEMORY_SCAN_MODE = ("BAND", "ALL")

    _VOLUME = ["Level %d" % x for x in range(0, 32)]
    _SQUELCH = ["Level %d" % x for x in range(0, 16)]

    _DG_ID = ["%d" % x for x in range(0, 100)]
    _GM_RING = ("OFF", "IN RING", "AlWAYS")
    _GM_INTERVAL = ("LONG", "NORMAL", "OFF")
    _PASSWORD_CHARS = "0123456789ABCDEF"
    _MESSAGE_CHARS = list("".join(CHARSET).upper().rstrip("\x00"))
    _BELL_RINGS = [("%d T" % x, x) for x in range(1, 21)] + [("CONT", 21)]
    _SQL_EXP = ("SPL.OFF", "SPL.ON")
    _TS_SPEED = ("FAST", "SLOW")
    _MW_MODE = ("LOWER", "NEXT")
    _WIRES_DG_ID = ["AUTO"] + ["DGID%02d" % x for x in range(1, 100)]

    _MYCALL_CHR_SET = list(string.ascii_uppercase) + list(string.digits) + ['-', '/']

    @classmethod
    def match_model(cls, filedata, filename):
        if filename.endswith(cls._adms_ext):
            return True
        else:
            return super().match_model(filedata, filename)

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()

        rp.pre_download = _(
            "1. Turn radio on.\n"
            "2. Connect cable to DATA terminal.\n"
            "3. Unclip battery.\n"
            "4. Press and hold in the [AMS] key and power key while clipping"
            " \n in back battery the"
            "(\"ADMS\" will appear on the display).\n"
            "5. <b>After clicking OK</b>, press the [BAND] key.\n")
        rp.pre_upload = _(
            "1. Turn radio on.\n"
            "2. Connect cable to DATA terminal.\n"
            "3. Unclip battery.\n"
            "4. Press and hold in the [AMS] key and power key while clipping"
            " \n in back battery the "
            "(\"ADMS\" will appear on the display).\n"
            "5. Press the [MODE] key (\"-WAIT-\" will appear on the LCD).\n"
            "<b>Then click OK</b>")
        return rp

    def process_mmap(self):

        mem_format = (MEM_STRUCTS + MEM_SETTINGS_FORMAT + MEM_FORMAT +
                      MEM_CALLSIGN_FORMAT +
                      MEM_SETTINGS_FORMAT_HI + MEM_CHECKSUM_FORMAT)

        self._memobj = bitwise.parse(mem_format % self._mem_params, self._mmap)

    def _fix_bank_offsets(self):
        bm = self.get_bank_model()
        for bank in bm.get_mappings():
            bm._update_bank_offsets(bank)
        self._fix_current_bank()

    def _fix_current_bank(self):
        """If the VFO A state has no current bank, or one without members,
        make the first bank with members the current one, as the radio
        does when a memory is added to a bank from the keypad."""
        offsets = [int(b.in_use) for b in self._memobj.bank_used]
        current = int(self._memobj.vfo_a_bank.bank)
        if current < len(offsets) and offsets[current] != 0xFFFF:
            return
        for index, offset in enumerate(offsets):
            if offset != 0xFFFF:
                for state in (self._memobj.vfo_a_bank,
                              self._memobj.vfo_a_bank_spare):
                    state.bank = index
                    state.offset = offset
                return

    def sync_out(self):
        # Older versions of CHIRP left the bank offsets on free slots,
        # and the radio skips those banks; and the radio enters the bank
        # mode only from the current bank: fix them before upload
        if self._memobj is not None:
            self._fix_bank_offsets()
        super().sync_out()

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_dtcs_polarity = False
        rf.valid_modes = list(MODES)
        rf.valid_tmodes = [x for x in TMODES
                           if x is not None and '->' not in x] + ['Cross']
        rf.valid_cross_modes = [x for x in TMODES if x and '->' in x]
        rf.valid_duplexes = list(DUPLEX)
        rf.valid_tuning_steps = [x for x in STEPS if x]
        rf.valid_bands = [(500000, 999900000)]
        rf.valid_skips = SKIPS
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_characters = "".join(CHARSET).upper()
        rf.valid_name_length = 6
        rf.memory_bounds = (1, 900)
        rf.valid_special_chans = list(SPECIALS)
        rf.can_odd_split = True
        rf.has_ctone = False
        rf.has_bank_names = True
        rf.has_settings = True
        return rf

    def _slot(self, number):
        """Return (number, special name, record, flag) of a memory; the
        flag is None for the home channels."""
        if isinstance(number, str):
            try:
                number = 901 + SPECIALS.index(number)
            except ValueError:
                raise IndexError("Unknown special channel %s" % number)
        if number <= 900:
            return (number, None, self._memobj.memory[number - 1],
                    self._memobj.flag[number - 1])
        name = SPECIALS[number - 901]
        if name in SKIP_NAMES:
            i = SKIP_NAMES.index(name)
            return (number, name, self._memobj.skip_search[i],
                    self._memobj.flag_skip[i])
        if name in PMS_NAMES:
            i = PMS_NAMES.index(name)
            return number, name, self._memobj.pms[i], self._memobj.flag_pms[i]
        i = HOME_NAMES.index(name)
        return number, name, self._memobj.home[i], None

    def get_raw_memory(self, number):
        number, name, _mem, flag = self._slot(number)
        return "\n".join([repr(_mem), repr(flag)])

    def _checksums(self):
        return [yaesu_clone.YaesuChecksum(0x0000, 0xFEC9)]  # The whole file -2 bytes

    @staticmethod
    def _vfo_checksums():
        # The system block and the VFO A state, and their spare copies,
        # each with its own sum. These are not checked on download, only
        # kept consistent on upload.
        return [yaesu_clone.YaesuChecksum(0x05CA, 0x0608),
                yaesu_clone.YaesuChecksum(0x060A, 0x0648),
                yaesu_clone.YaesuChecksum(0x064A, 0x06C8),
                yaesu_clone.YaesuChecksum(0x06CA, 0x0748)]

    def update_checksums(self):
        for checksum in self._vfo_checksums():
            checksum.update(self._mmap)
        super().update_checksums()

    @staticmethod
    def _add_ff_pad(val, length):
        return val.ljust(length, "\xFF")[:length]

    @classmethod
    def _strip_ff_pads(cls, messages):
        result = []
        for msg_text in messages:
            result.append(str(msg_text).rstrip("\xFF"))
        return result

    def get_memory(self, number):
        number, name, _mem, flag = self._slot(number)

        mem = chirp_common.Memory()
        mem.number = number
        immutable = []
        if name:
            mem.extd_number = name
            immutable = ["number", "extd_number"]
            if flag is None:
                # A home channel always exists
                immutable += ["empty", "skip"]
            else:
                # The radio shows no name or scan skip for these
                immutable += ["name", "skip"]
        if flag is not None and (not flag.used or not flag.valid):
            mem.empty = True
            mem.immutable = immutable
            return mem
        mem.freq = chirp_common.fix_rounded_step(int(_mem.freq) * 1000)
        mem.offset = int(_mem.offset) * 1000
        mem.rtone = mem.ctone = chirp_common.TONES[_mem.tone]
        self._get_tmode(mem, _mem)
        mem.duplex = DUPLEX[_mem.duplex]
        if mem.duplex == "split":
            mem.offset = chirp_common.fix_rounded_step(mem.offset)
        self._get_mode(mem, _mem)
        self._get_mem_extra(mem, _mem)
        mem.dtcs = chirp_common.DTCS_CODES[_mem.dcs]
        mem.tuning_step = STEPS[_mem.tune_step]
        mem.power = self._decode_power_level(_mem)
        if not name:
            mem.skip = flag.pskip and "P" or flag.skip and "S" or ""
        # Skip and PMS channels keep the name they have, unchanged
        mem.name = self._decode_label(_mem)
        mem.immutable = immutable

        return mem

    def _decode_label(self, mem):
        return str(mem.label).rstrip("\xFF")

    def _encode_label(self, mem):
        return self._add_ff_pad(mem.name.rstrip(), 6)

    def _encode_charsetbits(self, mem):
        # We only speak English here in chirpville
        return [0x00, 0x00]

    def _decode_power_level(self, mem):  # 3 High 2 Mid 1 Low
        return POWER_LEVELS[3 - mem.power]

    def _encode_power_level(self, mem):
        return 3 - POWER_LEVELS.index(mem.power)

    def _get_mode(self, mem, _mem):
        digmode = int(_mem.digmode)
        if digmode == DIGMODE_AMS:
            current = int(_mem.ams_mode)
            if current >= AMS_FM:
                # FM or AM comes from RX MOD, as in the analog modes
                current = AMS_AM if _mem.mode == 1 else AMS_FM
        elif digmode == DIGMODE_DN:
            current = AMS_DN
        elif digmode == DIGMODE_VW:
            current = AMS_VW
        else:
            current = AMS_AM if _mem.mode == 1 else AMS_FM
        if current in (AMS_DN, AMS_VW):
            mem.mode = 'DN'
        elif current == AMS_AM:
            mem.mode = 'AM'
        else:
            mem.mode = 'NFM' if _mem.deviation else 'FM'

        mem.extra = RadioSettingGroup('Extra', 'extra')
        rs = RadioSetting('ysf_ams', 'AMS',
                          RadioSettingValueBoolean(digmode == DIGMODE_AMS))
        rs.set_doc("Automatic Mode Select: receive both digital and FM, "
                   "starting from the mode of this memory.")
        mem.extra.append(rs)
        rs = RadioSetting('ysf_vw', 'Voice Wide (VW)',
                          RadioSettingValueBoolean(current == AMS_VW))
        rs.set_doc("With mode DN, use the full-rate digital voice mode (VW).")
        mem.extra.append(rs)

    _MEM_EXTRA_DOCS = {
        'rf_squelch':
            "Open the squelch only for signals above this S-meter level. Set "
            "mode 44 RF SQL.",
        'dcs_inv':
            "Polarity of the DCS code, for receive and transmit: normal (N), "
            "reversed (R), or both on receive (B). Set mode 13 DCS.INV.",
        'pr_freq':
            "Tone frequency of the PR squelch type.",
        'clock_shift':
            "Shift the CPU clock to move an internal spurious signal off this"
            " frequency. Set mode 11 CLK.SFT.",
        'att':
            "Attenuate strong signals on receive. Set mode 01 ANT.ATT.",
        'auto_mode':
            "Choose FM or AM by itself from the frequency. Set mode 47 RX "
            "MOD.",
        'auto_step':
            "Choose the tuning step by itself from the frequency. Set mode "
            "STEP.",
        'display_tag':
            "Show the name of the memory instead of its frequency. Set mode "
            "35 NM/FRQ.",
        'bell':
            "Ring when a call with the right tone or DCS code is received; "
            "the number of rings is the Bell Rings setting. Set mode 08 BELL.",
    }

    def _get_mem_extra(self, mem, _mem):
        def append(name, label, value):
            rs = RadioSetting(name, label, value)
            rs.set_doc(self._MEM_EXTRA_DOCS[name])
            mem.extra.append(rs)

        def lista(name, label, options, value):
            if value < len(options):
                append(name, label, RadioSettingValueList(
                    options, current_index=value))

        lista('rf_squelch', 'RF Squelch', RFSQUELCH, int(_mem.rf_squelch))
        lista('dcs_inv', 'DCS Inversion', DCS_INV, int(_mem.dcs_inv))
        lista('pr_freq', 'PR Frequency', PR_FREQS, int(_mem.pr_freq))
        lista('clock_shift', 'Clock Shift', CLOCK_SHIFT,
              int(_mem.clock_shift))
        for name, label in (('att', 'Attenuator'),
                            ('auto_mode', 'RX Mode Auto'),
                            ('auto_step', 'Auto Step'),
                            ('display_tag', 'Show Name')):
            append(name, label, RadioSettingValueBoolean(
                bool(getattr(_mem, name))))
        if int(_mem.bell) < 2:
            # Other values are not set by the radio menu: keep them
            append('bell', 'Bell', RadioSettingValueBoolean(bool(_mem.bell)))

    def _set_mem_extra(self, mem, _mem):
        for name in ('rf_squelch', 'dcs_inv', 'pr_freq', 'clock_shift',
                     'att', 'auto_mode', 'bell', 'display_tag'):
            try:
                setattr(_mem, name, int(mem.extra[name].value))
            except (KeyError, TypeError):
                pass

    @staticmethod
    def _get_extra(mem, name):
        try:
            return bool(mem.extra[name].value)
        except (KeyError, TypeError):
            return False

    def _set_mode(self, _mem, mem):
        ams = self._get_extra(mem, 'ysf_ams')
        if mem.mode == 'DN':
            vw = self._get_extra(mem, 'ysf_vw')
            current = AMS_VW if vw else AMS_DN
            digmode = DIGMODE_VW if vw else DIGMODE_DN
            _mem.deviation = 0
        else:
            current = AMS_AM if mem.mode == 'AM' else AMS_FM
            digmode = DIGMODE_ANALOG
            _mem.deviation = mem.mode == 'NFM'
            _mem.mode = 1 if mem.mode == 'AM' else 0
        # Written as the radio does: with AMS, the current mode goes in
        # ams_mode; without, DN and VW also set it, the analog modes not
        if ams:
            _mem.digmode = DIGMODE_AMS
            _mem.ams_mode = current
        else:
            _mem.digmode = digmode
            if digmode != DIGMODE_ANALOG:
                _mem.ams_mode = current

    def _get_tmode(self, mem, _mem):
        try:
            tmode = TMODES[_mem.tone_mode]
        except IndexError:
            tmode = None
        if tmode is None:
            LOG.debug('Memory %i has squelch type %i, shown as none',
                      mem.number, _mem.tone_mode)
            mem.tmode = ''
        elif '->' in tmode:
            mem.tmode = 'Cross'
            mem.cross_mode = tmode
        else:
            mem.tmode = tmode

    def _set_tmode(self, _mem, mem):
        if mem.tmode == 'Cross':
            _mem.tone_mode = TMODES.index(mem.cross_mode)
        elif mem.tmode == '' and _mem.tone_mode < len(TMODES) and \
                TMODES[_mem.tone_mode] is None:
            # Read as none: keep the squelch type that CHIRP cannot show
            pass
        else:
            _mem.tone_mode = TMODES.index(mem.tmode)

    def _debank(self, mem):
        bm = self.get_bank_model()
        for bank in bm.get_memory_mappings(mem):
            bm.remove_memory_from_mapping(mem, bank)

    def _set_priority(self, value):
        self._memobj.priority = value
        self._memobj.priority_spare = value

    def set_memory(self, mem):
        number, name, _mem, flag = self._slot(mem.extd_number or mem.number)
        if name:
            self._set_special(mem, name, _mem, flag)
            return

        if mem.empty:
            self._debank(mem)
            # As the radio: deleting the priority channel clears it
            if self._memobj.priority == number - 1:
                self._set_priority(NO_PRIORITY)

        new = not mem.empty and not flag.valid
        if new:
            self._wipe_memory(_mem)

        if mem.empty and flag.valid and not flag.used:
            flag.valid = False
            return
        flag.used = not mem.empty
        flag.valid = flag.used

        if mem.empty:
            return

        if mem.freq < 30000000 or \
                (mem.freq > 88000000 and mem.freq < 108000000) or \
                mem.freq > 580000000:
            flag.nosubvfo = True  # Masked from VFO B
        else:
            flag.nosubvfo = False  # Available in both VFOs

        _mem.freq = int(mem.freq / 1000)
        _mem.offset = int(mem.offset / 1000)
        _mem.tone = chirp_common.TONES.index(mem.rtone)
        self._set_tmode(_mem, mem)
        _mem.duplex = DUPLEX.index(mem.duplex)
        self._set_mode(_mem, mem)
        self._set_mem_extra(mem, _mem)
        self._set_record(mem, _mem)

        flag.skip = mem.skip == "S"
        flag.pskip = mem.skip == "P"

        if new and 'display_tag' not in [e.get_name() for e in mem.extra]:
            _mem.display_tag = 1        # Show the name

    def _set_record(self, mem, _mem):
        """The fields of a record shared by memories and special channels,
        after frequency, tone, mode and extra"""
        _mem.dcs = chirp_common.DTCS_CODES.index(mem.dtcs)
        tune_step = STEPS.index(mem.tuning_step)
        auto_step = self._get_extra(mem, 'auto_step') if mem.extra \
            else bool(_mem.auto_step)
        if tune_step != _mem.tune_step or auto_step != _mem.auto_step:
            # As the radio's STEP editor: the step is now chosen by hand
            _mem.tune_step = tune_step
            _mem.auto_step = auto_step
            _mem.step_manual = 1

        if mem.power:
            _mem.power = self._encode_power_level(mem)
        else:
            _mem.power = 3  # Set 3 - High power as the default

        # The radio stores 16 characters and shows 6: leave the 16 and
        # their character set alone unless the name changes, then clear
        # the other 10
        if self._decode_label(_mem).rstrip() != mem.name.rstrip():
            _mem.label = self._encode_label(mem)
            _mem.label_tail = '\xFF' * 10
            charsetbits = self._encode_charsetbits(mem)
            _mem.charsetbits[0], _mem.charsetbits[1] = charsetbits

    def _set_special(self, mem, name, _mem, flag):
        if flag is not None and mem.empty:
            if not (flag.used and flag.valid):
                # Already free: leave whatever the slot holds
                return
            # Deleted: an unused slot, as the radio leaves it
            flag.set_raw(b"\x00")
            _mem.set_raw(b"\xFF" * (_mem.size() // 8))
            if name in PMS_NAMES and self._memobj.priority == \
                    1000 + PMS_NAMES.index(name):
                self._set_priority(NO_PRIORITY)
            return
        if flag is not None and not (flag.used and flag.valid):
            self._wipe_memory(_mem)
        if flag is not None:
            # Present, no scan skip: what the radio writes
            flag.set_raw(b"\x03")
        _mem.freq = int(mem.freq / 1000)
        _mem.offset = int(mem.offset / 1000)
        _mem.tone = chirp_common.TONES.index(mem.rtone)
        self._set_tmode(_mem, mem)
        _mem.duplex = DUPLEX.index(mem.duplex)
        self._set_mode(_mem, mem)
        self._set_mem_extra(mem, _mem)
        self._set_record(mem, _mem)

    @classmethod
    def _wipe_memory(cls, mem):
        mem.set_raw(b"\x00" * (mem.size() // 8))
        mem.unknown1 = 0x05
        mem.pr_freq = 13                # 1600 Hz, as in a new memory

    def get_bank_model(self):
        return FT70BankModel(self)

    def _get_dtmf_settings(self):
        menu = RadioSettingGroup("dtmf_settings", "DTMF")
        dtmf = self._memobj.scan_settings

        val = RadioSettingValueList(
            self._DTMF_MODE,
            current_index=dtmf.dtmf_mode)
        rs = RadioSetting("scan_settings.dtmf_mode", "DTMF Mode", val)
        rs.set_doc("Send the DTMF memories by hand or automatically. Not in "
                   "the set mode.")
        menu.append(rs)

        val = RadioSettingValueList(
            self._DTMF_DELAY,
            current_index=dtmf.dtmf_delay)
        rs = RadioSetting(
            "scan_settings.dtmf_delay", "DTMF Delay", val)
        rs.set_doc("Delay before the DTMF digits are sent. Set mode 18 DT "
                   "DLY.")
        menu.append(rs)

        val = RadioSettingValueList(
            self._DTMF_SPEED,
            current_index=dtmf.dtmf_speed)
        rs = RadioSetting(
            "scan_settings.dtmf_speed", "DTMF Speed", val)
        rs.set_doc("Speed of the DTMF digits. Set mode 20 DT SPD.")
        menu.append(rs)

        for i in range(10):

            name = "dtmf_%02d" % (i + 1)
            if i == 9:
                name = "dtmf_%02d" % 0

            dtmfsetting = self._memobj.dtmf[i]
            dtmfstr = ""
            for c in dtmfsetting.memory:
                if c == 0xFF:
                    break
                if c < len(FT70_DTMF_CHARS):
                    dtmfstr += FT70_DTMF_CHARS[c]
            dtmfentry = RadioSettingValueString(0, 16, dtmfstr)
            dtmfentry.set_charset(
                FT70_DTMF_CHARS + list("abcdef "))  # Allow input in lowercase, space ? validation fails otherwise
            rs = RadioSetting(name, name.upper(), dtmfentry)
            rs.set_doc("DTMF autodialer memory (up to 16 digits). Set mode 19"
                       " DT SET.")
            rs.set_apply_callback(self.apply_dtmf, i)
            menu.append(rs)

        return menu

    def _get_display_settings(self):
        menu = RadioSettingGroup("display_settings", "Display")
        scan_settings = self._memobj.scan_settings

        val = RadioSettingValueList(
            self._LAMP_KEY,
            current_index=scan_settings.lamp)
        rs = RadioSetting("scan_settings.lamp", "Lamp", val)
        rs.set_doc("How long the display and key lights stay on after a key "
                   "press. Set mode 28 LAMP.")
        menu.append(rs)

        val = RadioSettingValueList(
            self._LCD_DIMMER,
            current_index=scan_settings.lcd_dimmer)
        rs = RadioSetting("scan_settings.lcd_dimmer", "LCD Dimmer", val)
        rs.set_doc("Brightness of the display and key lights. Set mode 14 "
                   "DIMMER.")
        menu.append(rs)

        opening_message = self._memobj.opening_message
        val = RadioSettingValueList(
            self._OPENING_MESSAGE,
            current_index=opening_message.flag)
        rs = RadioSetting("opening_message.flag", "Opening Msg Mode", val)
        rs.set_doc("What the display shows at power on: nothing, the battery "
                   "voltage, or a message. Set mode 36 OPN.MSG.")
        menu.append(rs)

        text = str(opening_message.text).rstrip("\xFF")
        val = RadioSettingValueString(0, 6, text, False)
        val.set_charset(self._MESSAGE_CHARS)
        rs = RadioSetting("opening_message.text", "Opening Message", val)
        rs.set_doc("Text shown at power on when Opening Msg Mode is "
                   "Message. Set mode 36 OPN.MSG.")
        rs.set_apply_callback(self.apply_opening_message, opening_message)
        menu.append(rs)

        return menu

    def _get_config_settings(self):
        menu = RadioSettingGroup("config_settings", "Config")
        scan_settings = self._memobj.scan_settings

        # 02 APO    Set the length of time until the transceiver turns off automatically.

        first_settings = self._memobj.first_settings
        val = RadioSettingValueList(
            self._APO_SELECT,
            current_index=first_settings.apo)
        rs = RadioSetting("first_settings.apo", "APO", val)
        rs.set_doc("Turn the radio off automatically after this time without "
                   "operation. Set mode 02 APO.")
        menu.append(rs)

        # 03 BCLO   Turns the busy channel lockout function on/off.

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.bclo)
        rs = RadioSetting("scan_settings.bclo", "Busy Channel Lockout", val)
        rs.set_doc("Do not transmit while the channel is busy. Set mode 03 "
                   "BCLO.")
        menu.append(rs)

        # 04 BEEP   Sets the beep sound function.

        beep_settings = self._memobj.beep_settings
        val = RadioSettingValueList(
            self._BEEP_SELECT,
            current_index=beep_settings.beep_select)
        rs = RadioSetting("beep_settings.beep_select", "Beep", val)
        rs.set_doc("Which events sound a beep: keys and scan, keys only, or "
                   "none. Set mode 04 BEEP.")
        menu.append(rs)

        # 05 BEP.LVL    Beep volume setting LEVEL1 - LEVEL4 - LEVEL7

        val = RadioSettingValueList(
            self._BEEP_LEVEL,
            current_index=beep_settings.beep_level)
        rs = RadioSetting("beep_settings.beep_level", "Beep Level", val)
        rs.set_doc("Beep volume. Set mode 05 BEP.LVL.")
        menu.append(rs)

        # 06 BEP.EDG    Sets the beep sound ON or OFF when a band edge is encountered.

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.beep_edge)
        rs = RadioSetting("scan_settings.beep_edge", "Beep Band Edge", val)
        rs.set_doc("Beep when the dial reaches a band edge. Set mode 06 "
                   "BEP.EDG.")
        menu.append(rs)

        # 08 BELL   Number of bell rings. 1 T - 20 T / CONT
        # The menu never stores 0 here: the bell is turned off in the
        # memory or VFO (memory setting "Bell").

        bell_rings = list(self._BELL_RINGS)
        if first_settings.bell_rings == 0:
            bell_rings.insert(0, ("Off", 0))
        val = RadioSettingValueMap(bell_rings, int(first_settings.bell_rings))
        rs = RadioSetting("first_settings.bell_rings", "Bell Rings", val)
        rs.set_doc("Number of rings when the bell sounds. The bell itself is "
                   "turned on in each memory (memory setting Bell). Set mode "
                   "08 BELL.")
        menu.append(rs)

        # 10 BSY.LED    Turn the MODE/STATUS Indicator ON or OFF while receiving signals.

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.busy_led)
        rs = RadioSetting("scan_settings.busy_led", "Busy LED", val)
        rs.set_doc("Light the MODE/STATUS LED while receiving a signal. Set "
                   "mode 10 BSY.LED.")
        menu.append(rs)

        # Not in the radio menu: VOL key timed instead of press and hold

        val = RadioSettingValueBoolean(scan_settings.timed_vol)
        rs = RadioSetting("scan_settings.timed_vol", "Timed VOL key", val)
        rs.set_doc("Press and release VOL, then turn the dial to change the "
                   "volume; VOL stays active until 3 s pass without a dial "
                   "step. Not available in the radio menu.")
        menu.append(rs)

        # Not in the radio menu: the radio refuses to store memories

        val = RadioSettingValueBoolean(scan_settings.memory_protect)
        rs = RadioSetting("scan_settings.memory_protect", "Memory Protect",
                          val)
        rs.set_doc("The radio refuses to store memory channels (double beep)."
                   " Not available in the radio menu: only an upload can turn"
                   " it off.")
        menu.append(rs)

        # 40 PASSWD and 41 PSWDWT

        val = RadioSettingValueList(self._OFF_ON,
                                    current_index=scan_settings.password)
        rs = RadioSetting("scan_settings.password", "Password", val)
        rs.set_doc("Ask the password at power on. The radio asks it only "
                   "when the password has 4 digits. Set mode 40 PASSWD.")
        menu.append(rs)

        digits = ""
        for d in self._memobj.password_digits:
            if d < len(self._PASSWORD_CHARS):
                digits += self._PASSWORD_CHARS[d]
        val = RadioSettingValueString(0, 4, digits, False)
        val.set_charset(list("0123456789") +
                        [c for c in digits if not c.isdigit()])
        rs = RadioSetting("password_digits", "Password Digits", val)
        rs.set_doc("The 4 digits of the password, or nothing. Set mode 41 "
                   "PSWDWT.")
        rs.set_apply_callback(self.apply_password_digits)
        menu.append(rs)

        # 26 HM/RV      Select the function of the [HM/RV] key.

        val = RadioSettingValueList(
            self._HOME_REV,
            current_index=scan_settings.home_rev)
        rs = RadioSetting("scan_settings.home_rev", "HOME/REV", val)
        rs.set_doc("Function of the HOME/REV key: recall the home channel, or"
                   " reverse the repeater shift. Set mode 26 HM/RV.")
        menu.append(rs)

        # 27 HM-VFO     Turn transfer VFO to the Home channel ON or OFF.

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.home_vfo)
        rs = RadioSetting("scan_settings.home_vfo", "Home->VFO", val)
        rs.set_doc("Copy the home channel to the VFO when you turn the dial "
                   "on it. Set mode 27 HM-VFO.")
        menu.append(rs)

        # 30 LOCK       Configure the lock mode setting. KEY / DIAL / K+D / PTT / K+P / D+P / ALL

        val = RadioSettingValueList(
            self._LOCK,
            current_index=scan_settings.lock)
        rs = RadioSetting("scan_settings.lock", "Lock Mode", val)
        rs.set_doc("What the lock function locks: keys, dial, PTT or a "
                   "combination. Set mode 30 LOCK.")
        menu.append(rs)

        # 32 M/T-CL     Select the function of the [MONI/T-CALL] switch.

        val = RadioSettingValueList(
            self._MONI_TCALL,
            current_index=scan_settings.moni)
        rs = RadioSetting("scan_settings.moni", "MONI/T-CALL", val)
        rs.set_doc("Function of the MONI/T-CALL key: open the squelch, or "
                   "send a 1750 Hz tone burst. Set mode 32 M/T-CL.")
        menu.append(rs)

        # 34 MW MD  Channel offered when storing a memory. LOWER / NEXT

        val = RadioSettingValueList(
            self._MW_MODE,
            current_index=scan_settings.mw_mode)
        rs = RadioSetting("scan_settings.mw_mode", "Memory Write Mode", val)
        rs.set_doc("Memory offered when you store a channel: LOWER, the "
                   "lowest free memory; NEXT, the memory after the last one "
                   "written. Set mode 34 MW MOD.")
        menu.append(rs)

        # 37 PAG.ABK    Pager answer back. OFF / ON

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.pager_answer_back)
        rs = RadioSetting("scan_settings.pager_answer_back",
                          "Pager Answer Back", val)
        rs.set_doc("Answer back automatically when a pager call is received. "
                   "Set mode 37 PAG.ABK.")
        menu.append(rs)

        for name, label, doc in (
                ('pager_rx', 'Pager Code RX',
                 "Your pager code: two different numbers from 01 to 50. "
                 "Set mode 38 PAG.CDR."),
                ('pager_tx', 'Pager Code TX',
                 "The pager code to call: two different numbers from 01 to "
                 "50. Set mode 39 PAG.CDT.")):
            codes = [int(x) for x in getattr(self._memobj, name)]
            text = " ".join("%02d" % (c + 1) for c in codes) \
                if max(codes) < 50 else ""
            val = RadioSettingValueString(0, 5, text, False,
                                          string.digits + " ")
            rs = RadioSetting(name, label, val)
            rs.set_doc(doc)
            rs.set_apply_callback(self.apply_pager_code, name)
            menu.append(rs)

        # 42 PTT.DLY    Set the PTT delay time. OFF / 20 ms / 50 ms / 100 ms / 200 ms

        val = RadioSettingValueList(
            self._PTT_DELAY,
            current_index=scan_settings.ptt_delay)
        rs = RadioSetting("scan_settings.ptt_delay", "PTT Delay", val)
        rs.set_doc("Delay between pressing PTT and the start of transmission."
                   " Set mode 42 PTT.DLY.")
        menu.append(rs)

        # 45 RPT.ARS    Turn the ARS function on/off.

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.ars)
        rs = RadioSetting("scan_settings.ars", "ARS", val)
        rs.set_doc("Automatic repeater shift: set the shift by itself in the "
                   "repeater sub-bands. Set mode 45 RPT.ARS.")
        menu.append(rs)

        # 54 SQL.EXP    Split tone/DCS squelch. SPL.OFF / SPL.ON

        val = RadioSettingValueList(
            self._SQL_EXP,
            current_index=scan_settings.sql_exp)
        rs = RadioSetting("scan_settings.sql_exp", "Squelch Expansion", val)
        rs.set_doc("SPL.ON: tone and DCS squelch can be set separately for "
                   "receive and transmit. Set mode 54 SQL.EXP.")
        menu.append(rs)

        # 57 TS MUT     Mute audio during tone search. OFF / ON

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.ts_mute)
        rs = RadioSetting("scan_settings.ts_mute", "Tone Search Mute", val)
        rs.set_doc("Mute the audio while the radio searches for the tone. Set"
                   " mode 57 TS MUT.")
        menu.append(rs)

        # 58 TS SPD     Tone search speed. FAST / SLOW

        val = RadioSettingValueList(
            self._TS_SPEED,
            current_index=scan_settings.ts_speed)
        rs = RadioSetting("scan_settings.ts_speed", "Tone Search Speed", val)
        rs.set_doc("Speed of the tone search. Set mode 58 TS SPD.")
        menu.append(rs)

        # 48 RXSAVE     Set the battery save time. OFF / 0.2 s - 60.0 s

        val = RadioSettingValueList(
            self._RX_SAVE,
            current_index=scan_settings.rx_save)
        rs = RadioSetting("scan_settings.rx_save", "RX SAVE", val)
        rs.set_doc("Battery saver: how long the receiver sleeps between "
                   "checks for a signal. Set mode 48 RXSAVE.")
        menu.append(rs)

        # 60 VFO.MOD    Set the frequency setting range in the VFO mode by DIAL knob. ALL / BAND

        val = RadioSettingValueList(
            self._VFO_MODE,
            current_index=scan_settings.vfo_mode)
        rs = RadioSetting("scan_settings.vfo_mode", "VFO MODE", val)
        rs.set_doc("Range of the dial in VFO mode: all frequencies, or the "
                   "current band only. Set mode 60 VFO.MOD.")
        menu.append(rs)

        for name, label, doc in (
                ('vfo_scan_width', 'VFO Scan Width',
                 "Range of the VFO scan: the current band, or all "
                 "frequencies. Set mode 50 SCV.WTH."),
                ('memory_scan_width', 'Memory Scan Width',
                 "Memories scanned: those in the current band, or all. Set "
                 "mode 49 SCM.WTH.")):
            val = RadioSettingValueList(
                self._SCAN_WIDTH,
                current_index=int(getattr(self._memobj, name)) == 4)
            rs = RadioSetting(name, label, val)
            rs.set_doc(doc)
            rs.set_apply_callback(self.apply_scan_width, name)
            menu.append(rs)

        # 61 WX ALT     Weather alert. OFF / ON (USA version)

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.wx_alert)
        rs = RadioSetting("scan_settings.wx_alert", "Weather Alert", val)
        rs.set_doc("Scan the weather alert channel. In the radio menu of the "
                   "USA version only. Set mode 61 WX ALT.")
        menu.append(rs)

        # 56 TOT        Set the timeout timer.

        val = RadioSettingValueList(
            self._TOT_TIME,
            current_index=scan_settings.tot)
        rs = RadioSetting("scan_settings.tot", "Transmit Timeout (TOT)", val)
        rs.set_doc("Stop transmitting after this time. Set mode 56 TOT.")
        menu.append(rs)

        # 31 MCGAIN     Adjust the microphone gain level

        val = RadioSettingValueList(
            self._MIC_GAIN,
            current_index=scan_settings.mic_gain)
        rs = RadioSetting("scan_settings.mic_gain", "Mic Gain", val)
        rs.set_doc("Microphone gain. Set mode 31 MCGAIN.")
        menu.append(rs)

        # Volume, stored in the VFO A state

        scan_settings_2 = self._memobj.scan_settings_2
        val = RadioSettingValueList(
            self._VOLUME,
            current_index=scan_settings_2.volume)
        rs = RadioSetting("scan_settings_2.volume", "Volume", val)
        rs.set_doc("Audio volume of the VFO. Changed on the radio with the "
                   "VOL key and the dial, not in the set mode.")
        rs.set_apply_callback(self.apply_volume)
        menu.append(rs)

        # Noise squelch level, set with F + MONI and the dial

        squelch_settings = self._memobj.squelch_settings
        val = RadioSettingValueList(
            self._SQUELCH,
            current_index=squelch_settings.squelch)
        rs = RadioSetting("squelch_settings.squelch", "Squelch", val)
        rs.set_doc("Squelch level. Changed on the radio with F and MONI, then"
                   " the dial, not in the set mode.")
        menu.append(rs)

        return menu

    def _get_digital_settings(self):
        menu = RadioSettingGroup("digital_settings", "Digital")

        # 64 MYCALL
        mycall = self._memobj.my_call
        mycallstr = str(mycall.callsign).rstrip("\xFF")

        mycallentry = RadioSettingValueString(0, 10, mycallstr, False, charset=self._MYCALL_CHR_SET)
        rs = RadioSetting('mycall.callsign', 'MYCALL', mycallentry)
        rs.set_doc("Your call sign, sent in digital mode (up to 10 "
                   "characters). Set mode 64 MYCALL.")
        rs.set_apply_callback(self.apply_mycall, mycall)
        menu.append(rs)

        # Short Press AMS button AMS TX Mode

        digital_settings = self._memobj.digital_settings
        ams_tx_modes = list(self._AMS_TX_MODE)
        if digital_settings.ams_tx_mode == 1:
            ams_tx_modes.append(("TX Manual", 1))
        val = RadioSettingValueMap(ams_tx_modes,
                                   int(digital_settings.ams_tx_mode))
        rs = RadioSetting("digital_settings.ams_tx_mode", "AMS TX Mode", val)
        rs.set_doc("Transmit mode when AMS is on: follow the received signal "
                   "(Auto), always FM, or always digital. Changed with a "
                   "short press of the AMS key.")
        menu.append(rs)

        # 16 DIG VW  Turn the VW mode selection ON or OFF.

        val = RadioSettingValueList(
            self._VW_MODE,
            current_index=digital_settings.vw_mode)
        rs = RadioSetting("digital_settings.vw_mode", "VW Mode", val)
        rs.set_doc("Offer the VW (Voice Wide) mode when the MODE key changes "
                   "the digital mode. Set mode 16 DIG VW.")
        menu.append(rs)

        # TX DG-ID Long Press Mode Key, Dial

        val = RadioSettingValueList(
            self._DG_ID,
            current_index=digital_settings.tx_dg_id)
        rs = RadioSetting("digital_settings.tx_dg_id", "TX DG-ID", val)
        rs.set_doc("DG-ID number sent in digital mode (0 to 99). Changed with"
                   " a long press of the MODE key.")
        menu.append(rs)

        # RX DG-ID Long Press Mode Key, Mode Key to select, Dial

        val = RadioSettingValueList(
            self._DG_ID,
            current_index=digital_settings.rx_dg_id)
        rs = RadioSetting("digital_settings.rx_dg_id", "RX DG-ID", val)
        rs.set_doc("Receive only digital signals with this DG-ID; 0 receives "
                   "all. Changed with a long press of the MODE key.")
        menu.append(rs)

        # 63 W-DGID     WIRES-X DG-ID. AUTO / DGID01 - DGID99

        val = RadioSettingValueList(
            self._WIRES_DG_ID,
            current_index=self._memobj.wires.dg_id)
        rs = RadioSetting("wires.dg_id", "WIRES-X DG-ID", val)
        rs.set_doc("DG-ID used to connect to a WIRES-X node: AUTO or a fixed "
                   "number. Set mode 63 W-DGID.")
        menu.append(rs)

        # 15 DIG.POP    Call sign display pop up time
        # Stored as 0 for OFF, then 10 (2 s) to 18 (CONT)

        digital_settings_more = self._memobj.digital_settings_more

        val = RadioSettingValueList(
            self._DIG_POP_UP,
            current_index=0 if digital_settings_more.digital_popup == 0 else digital_settings_more.digital_popup - 9)

        rs = RadioSetting("digital_settings_more.digital_popup", "Digital Popup", val)
        rs.set_doc("How long the call sign of the other station stays on the "
                   "display. Set mode 15 DIG.POP.")
        rs.set_apply_callback(self.apply_digital_popup, digital_settings_more)
        menu.append(rs)

        # 07  BEP.STB    Standby Beep in the digital C4FM mode. On/Off

        val = RadioSettingValueList(
            self._STANDBY_BEEP,
            current_index=digital_settings.standby_beep)
        rs = RadioSetting("digital_settings.standby_beep", "Standby Beep", val)
        rs.set_doc("Beep when the other station stops transmitting, in "
                   "digital mode. Set mode 07 BEP.STB.")
        menu.append(rs)

        return menu

    def _get_gm_settings(self):
        menu = RadioSettingGroup("first_settings", "Group Monitor")

        # 24 GM RNG Select the beep option while receiving digital GM information. OFF / IN RNG /ALWAYS

        first_settings = self._memobj.first_settings
        val = RadioSettingValueList(
            self._GM_RING,
            current_index=first_settings.gm_ring)
        rs = RadioSetting("first_settings.gm_ring", "GM Ring", val)
        rs.set_doc("When to beep on GM information from other stations: "
                   "never, when they are in range, or always. Set mode 24 GM "
                   "RNG.")
        menu.append(rs)

        # 25 GM INT Set the transmission interval of digital GM information. OFF / NORMAL / LONG

        scan_settings = self._memobj.scan_settings
        val = RadioSettingValueList(
            self._GM_INTERVAL,
            current_index=scan_settings.gm_interval)
        rs = RadioSetting("scan_settings.gm_interval", "GM Interval", val)
        rs.set_doc("How often GM information is sent. Set mode 25 GM INT.")
        menu.append(rs)

        return menu

    def _priority_options(self):
        """The memories that can be the priority channel: the radio takes
        any present memory or PMS channel, never a skip search one."""
        options = [("Off", NO_PRIORITY)]
        for i, flag in enumerate(self._memobj.flag):
            if flag.used and flag.valid:
                options.append(("%d" % (i + 1), i))
        for i, flag in enumerate(self._memobj.flag_pms):
            if flag.used and flag.valid:
                options.append((PMS_NAMES[i], 1000 + i))
        current = int(self._memobj.priority)
        if current not in [v for _, v in options]:
            # Keep what the radio stored, even if the memory is gone
            options.append(("Record %d" % current, current))
        return options

    def _get_scan_settings(self):
        menu = RadioSettingGroup("scan_settings", "Scan")
        scan_settings = self._memobj.scan_settings

        # Priority channel of Dual Watch (F + V/M)

        val = RadioSettingValueMap(self._priority_options(),
                                   int(self._memobj.priority))
        rs = RadioSetting("priority", "Priority Channel", val)
        rs.set_doc("Memory checked by Dual Watch. Set on the radio when a "
                   "memory is written; deleting the memory clears it.")
        rs.set_apply_callback(self.apply_priority)
        menu.append(rs)

        # 23 DW RVT     Turn the "Priority Channel Revert" feature ON or OFF during Dual Receive.

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.dw_rt)
        rs = RadioSetting("scan_settings.dw_rt", "Dual Watch Priority Channel Revert", val)
        rs.set_doc("During dual receive, transmit on the priority channel "
                   "when you press PTT. Set mode 23 DW RVT.")
        menu.append(rs)

        # 21 DW INT Set the priority memory channel monitoring interval during Dual Receive. 0.1S - 5.0S - 10.0S

        val = RadioSettingValueList(
            self._SCAN_RESTART,
            current_index=scan_settings.dw_interval)
        rs = RadioSetting("scan_settings.dw_interval", "Dual Watch Interval", val)
        rs.set_doc("How often the priority channel is checked during dual "
                   "receive. Set mode 21 DW INT.")
        menu.append(rs)

        # 22 DW RSM Configure the scan stop mode settings for Dual Receive. 2.0S - 10.0 S / BUSY / HOLD

        first_settings = self._memobj.first_settings
        val = RadioSettingValueList(
            self._SCAN_RESUME,
            current_index=first_settings.dw_resume_interval)
        rs = RadioSetting("first_settings.dw_resume_interval", "Dual Watch Resume Interval", val)
        rs.set_doc("When dual receive resumes after a signal: after a time, "
                   "when the signal stops (BUSY), or never (HOLD). Set mode "
                   "22 DW RSM.")
        menu.append(rs)

        # 51 SCN.LMP   Set the scan lamp ON or OFF when scanning stops. OFF / ON

        val = RadioSettingValueList(
            self._OFF_ON,
            current_index=scan_settings.scan_lamp)
        rs = RadioSetting("scan_settings.scan_lamp", "Scan Lamp", val)
        rs.set_doc("Light the display when the scan stops on a signal. Set "
                   "mode 51 SCN.LMP.")
        menu.append(rs)

        # 53 SCN.STR   Set the scanning restart time.  0.1 S - 2.0 S - 10.0 S

        val = RadioSettingValueList(
            self._SCAN_RESTART,
            current_index=scan_settings.scan_restart)
        rs = RadioSetting("scan_settings.scan_restart", "Scan Restart", val)
        rs.set_doc("Time before the scan restarts after the signal stops. Set"
                   " mode 53 SCN.STR.")
        menu.append(rs)

        # 52 SCN.RSM    Configure the scan stop mode settings. 2.0 S - 5.0 S - 10.0 S / BUSY / HOLD

        first_settings = self._memobj.first_settings
        val = RadioSettingValueList(
            self._SCAN_RESUME,
            current_index=first_settings.scan_resume)
        rs = RadioSetting("first_settings.scan_resume", "Scan Resume", val)
        rs.set_doc("When the scan resumes after stopping: after a time, when "
                   "the signal stops (BUSY), or never (HOLD). Set mode 52 "
                   "SCN.RSM.")
        menu.append(rs)

        return menu

    def _get_settings(self):
        top = RadioSettings(
            self._get_config_settings(),
            self._get_digital_settings(),
            self._get_display_settings(),
            self._get_dtmf_settings(),
            self._get_gm_settings(),
            self._get_scan_settings()
        )
        return top

    def get_settings(self):
        try:
            return self._get_settings()
        except:
            import traceback
            LOG.error("Failed to parse settings: %s", traceback.format_exc())
            return None

    @classmethod
    def apply_ff_padded_string(cls, setting, obj):
        setattr(obj, "padded_string", cls._add_ff_pad(setting.value.get_value().rstrip(), 6))

    def set_settings(self, settings):
        _mem = self._memobj
        for element in settings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue
            if not element.changed():
                continue
            try:
                if element.has_apply_callback():
                    LOG.debug("Using apply callback")
                    try:
                        element.run_apply_callback()
                    except NotImplementedError as e:
                        LOG.error(e)
                    continue

                # Find the object containing setting.
                obj = _mem
                bits = element.get_name().split(".")
                setting = bits[-1]
                for name in bits[:-1]:
                    if name.endswith("]"):
                        name, index = name.split("[")
                        index = int(index[:-1])
                        obj = getattr(obj, name)[index]
                    else:
                        obj = getattr(obj, name)

                try:
                    old_val = getattr(obj, setting)
                    LOG.debug("Setting %s(%r) <= %s" % (
                        element.get_name(), old_val, element.value))
                    setattr(obj, setting, element.value)
                except AttributeError as e:
                    LOG.error("Setting %s is not in the memory map: %s" %
                              (element.get_name(), e))
            except Exception:
                LOG.debug(element.get_name())
                raise

    def apply_priority(self, setting):
        self._set_priority(setting.value.get_mem_val())

    def apply_password_digits(self, setting):
        digits = setting.value.get_value().strip()
        if len(digits) not in (0, 4):
            raise InvalidValueError("The password has 4 digits, or none")
        self._memobj.password_digits = [
            self._PASSWORD_CHARS.index(c) for c in digits.upper()] or \
            [0xFF] * 4

    @classmethod
    def apply_opening_message(cls, setting, obj):
        # As memory names: 16 characters stored, 6 shown; the rest is
        # cleared only when the text changes
        text = setting.value.get_value().rstrip()
        if str(obj.text).rstrip("\xFF").rstrip() != text:
            obj.text = cls._add_ff_pad(text, 6)
            obj.text_tail = "\xFF" * 10
            obj.charsetbits = 0

    def apply_scan_width(self, setting, name):
        # In the VFO A state: both copies (see _vfo_checksums)
        val = 3 + setting.value.get_options().index(str(setting.value))
        setattr(self._memobj, name, val)
        setattr(self._memobj, name + "_spare", val)

    def apply_pager_code(self, setting, name):
        try:
            codes = [int(x) for x in str(setting.value).split()]
        except ValueError:
            codes = []
        if len(codes) != 2 or codes[0] == codes[1] or \
                not all(1 <= c <= 50 for c in codes):
            raise InvalidValueError(
                "A pager code is two different numbers from 01 to 50")
        setattr(self._memobj, name, [c - 1 for c in codes])

    def apply_volume(self, setting):
        # Both copies of the VFO A state must agree (see _vfo_checksums)
        val = int(setting.value)
        self._memobj.scan_settings_2.volume = val
        self._memobj.scan_settings_2_spare.volume = val

    def apply_dtmf(cls, setting, i):
        rawval = setting.value.get_value().upper().rstrip()
        val = [FT70_DTMF_CHARS.index(x) for x in rawval]
        for x in range(len(val), 16):
            val.append(0xFF)
        cls._memobj.dtmf[i].memory = val

    def apply_digital_popup(cls, setting, obj):
        rawval = setting.value.get_value()
        val = 0 if cls._DIG_POP_UP.index(rawval) == 0 else cls._DIG_POP_UP.index(rawval) + 9
        obj.digital_popup = val

    def apply_mycall(cls, setting, obj):
        cs = setting.value.get_value()
        if cs[0] in ('-', '/'):
            raise InvalidValueError("First character of call sign can't be - or /:  {0:s}".format(cs))
        else:
            obj.callsign = cls._add_ff_pad(cs.rstrip(), 10)

    def load_mmap(self, filename):
        if filename.lower().endswith(self._adms_ext):
            with open(filename, 'rb') as f:
                self._adms_header = f.read(0xED)
                if b'=ADMS10, Version=1.0.1.0' not in self._adms_header:
                    raise errors.ImageDetectFailed(
                        _('Unsupported version found in ADMS file'))
                LOG.debug('ADMS Header:\n%s',
                          util.hexprint(self._adms_header))
                self._mmap = memmap.MemoryMapBytes(self._model + f.read())
                LOG.info('Loaded ADMS file')
            self.process_mmap()
        else:
            super().load_mmap(filename)

    def save_mmap(self, filename):
        if filename.lower().endswith(self._adms_ext):
            if not hasattr(self, '_adms_header'):
                raise Exception('Unable to save .img to %s' % self._adms_ext)
            with open(filename, 'wb') as f:
                f.write(self._adms_header)
                f.write(self._mmap.get_packed()[5:])
                LOG.info('Wrote file')
        else:
            super().save_mmap(filename)
