# Copyright 2010 Dan Smith <dsmith@danplanet.com>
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

from decimal import Decimal, InvalidOperation
from pathlib import Path
import time
import logging
import re

from chirp.drivers import yaesu_clone
from chirp import chirp_common, memmap, directory, bitwise, errors
from chirp.settings import RadioSetting, RadioSettingGroup, \
    RadioSettingValueList, RadioSettingValueBoolean, \
    RadioSettingValueString, RadioSettings, RadioSettingValueFloat, \
    InvalidValueError, RadioSettingValueMap

from collections import defaultdict

LOG = logging.getLogger(__name__)

ACK = b'\x06'

MEM_FORMAT = """
struct mem_struct {
  u8 used:1,
     unknown1:1,
     mode:2,
     unknown2:1,
     duplex:3;
  bbcd freq[3];
  u8 clockshift:1,
     tune_step:3,
     unknown5:1, // TODO: tmode has extended settings, at least 4 bits
     tmode:3;
  bbcd split[3];
  u8 power:2,
     tone:6;
  u8 unknown6:1,
     dtcs:7;
  u8 unknown7[2];
  u8 offset;
  u8 unknown9[3];
};

#seekto 0x002A;
u8  banks_unk2;
u8  current_channel;
u8  unk3;
u8  unk4;
u8  current_menu;

#seekto 0x003A;
struct {
    u8  apo;
    u8  tot;
    u8  lock:3,
        arts_interval:1,
        unk1a:1,
        prog_panel_acc:3;
    u8  prog_p1;
    u8  prog_p2;
    u8  prog_p3;
    u8  prog_p4;
    u8  rf_sql;
    u8  inet_dtmf_mem:4,
        inet_dtmf_digit:4;
    u8  arts_cwid_enable:1,
        prog_tone_vm:1,
        unk2a:1,
        hyper_write:2,
        memory_only:1,
        dimmer:2;
    u8  beep_scan:1,
        beep_edge:1,
        beep_key:1,
        unk3a:1,
        inet_mode:1,
        unk3b:1,
        dtmf_speed:2;
    u8  dcs_polarity:2,
        smart_search:1,
        priority_revert:1,
        unk4a:1,
        dtmf_delay:3;
    u8  unk5a:3,
        microphone_type:1,
        scan_resume:1,
        unk5b:1,
        arts_mode:2;
    u8  unk6;
} settings;

#seekto 0x0048;
struct mem_struct vfos[5];

#seekto 0x00C8;
struct {
    u8  memory[16];
} dtmf[16];

#seekto 0x01C8;
struct mem_struct homes[5];

#seekto 0x0218;
u8  arts_cwid[6];

#seekto 0x04C8;
struct mem_struct memory[1000];

#seekto 0x4988;
struct {
  char name[6];
  u8 enabled:1,
     unknown1:7;
  u8 used:1,
     unknown2:7;
} names[1000];

#seekto 0x6c48;
struct {
   u32 bitmap[32];
} bank_channels[20];

#seekto 0x7648;
struct {
  u8 skip0:2,
     skip1:2,
     skip2:2,
     skip3:2;
} flags[250];

#seekto 0x7B48;
u8 checksum;
"""

MODES = ["FM", "AM", "NFM"]
DUPLEX = ["", "", "-", "+", "split"]
STEPS = (5.0, 10.0, 12.5, 15.0, 20.0, 25.0, 50.0, 100.0)
STEPS_8800 = (5.0, 10.0, 12.5, 15.0, 20.0, 25.0, 50.0)
SKIPS = ["", "S", "P", ""]

CHARSET = ["%i" % int(x) for x in range(0, 10)] + \
    [chr(x) for x in range(ord("A"), ord("Z")+1)] + \
    list(" " * 10) + \
    list("*+,- /|      [ ] _") + \
    list("\x00" * 100)

DTMFCHARSET = list("0123456789ABCD*#")


def _send(ser, data):
    for i in data:
        ser.write(bytes([i]))
        time.sleep(0.002)
    echo = ser.read(len(data))
    if not echo:
        raise errors.RadioError("No echo from cable")
    if echo != data:
        raise errors.RadioError("Error reading echo (Bad cable?)")


def _download(radio):
    data = bytes(b"")

    chunk = bytes(b"")
    for i in range(0, 30):
        chunk += radio.pipe.read(radio._block_lengths[0])
        if chunk:
            break

    if len(chunk) != radio._block_lengths[0]:
        if not chunk:
            raise errors.RadioNoResponse()
        raise Exception("Failed to read header (%i)" % len(chunk))
    data += chunk

    _send(radio.pipe, ACK)

    for i in range(0, radio._block_lengths[1], radio._block_size):
        chunk = radio.pipe.read(radio._block_size)
        data += chunk
        if len(chunk) != radio._block_size:
            break
        time.sleep(0.01)
        _send(radio.pipe, ACK)
        if radio.status_fn:
            status = chirp_common.Status()
            status.max = radio.get_memsize()
            status.cur = i+len(chunk)
            status.msg = "Cloning from radio"
            radio.status_fn(status)

    data += radio.pipe.read(1)
    _send(radio.pipe, ACK)

    return memmap.MemoryMapBytes(data)


def _upload(radio):
    cur = 0
    mmap = radio.get_mmap()
    first_exchange = True
    for block in radio._block_lengths:
        for _i in range(0, block, radio._block_size):
            length = min(radio._block_size, block)
            # LOG.debug("i=%i length=%i range: %i-%i" %
            #           (i, length, cur, cur+length))
            _send(radio.pipe, mmap[cur:cur+length])
            ack = radio.pipe.read(1)
            if not ack:
                if first_exchange:
                    raise errors.RadioNoResponse()
                raise errors.RadioError("Radio did not ack block at %i" % cur)
            if ack != ACK:
                raise errors.RadioError("Radio did not ack block at %i" % cur)
            first_exchange = False
            cur += length
            time.sleep(0.05)

            if radio.status_fn:
                status = chirp_common.Status()
                status.cur = cur
                status.max = radio.get_memsize()
                status.msg = "Cloning to radio"
                radio.status_fn(status)


def get_freq(rawfreq):
    """Decode a frequency that may include a fractional step flag"""
    # Ugh.  The 0x80 and 0x40 indicate values to add to get the
    # real frequency.  Gross.
    if rawfreq > 8000000000:
        rawfreq = (rawfreq - 8000000000) + 5000

    if rawfreq > 4000000000:
        rawfreq = (rawfreq - 4000000000) + 2500

    return rawfreq


def set_freq(freq, obj, field):
    """Encode a frequency with any necessary fractional step flags"""
    obj[field] = freq / 10000
    if (freq % 1000) == 500:
        obj[field][0].set_bits(0x40)

    if (freq % 10000) >= 5000:
        obj[field][0].set_bits(0x80)

    return freq


def _decode_chars(inarr):
    LOG.debug("@_decode_chars, type: %s" % type(inarr))
    LOG.debug(inarr)
    outstr = ""
    for i in inarr:
        if i == 0xFF:
            break
        outstr += CHARSET[i & 0x7F]
    return outstr.rstrip()


def _encode_chars(instr, length=16):
    LOG.debug("@_encode_chars, type: %s" % type(instr))
    LOG.debug(instr)
    outarr = []
    instr = str(instr)
    for i in range(length):
        if i < len(instr):
            outarr.append(CHARSET.index(instr[i]))
        else:
            outarr.append(0xFF)
    return outarr


class FTx800Radio(yaesu_clone.YaesuCloneModeRadio):
    """Base class for FT-7800,7900,8800,8900 radios"""
    BAUD_RATE = 9600
    VENDOR = "Yaesu"
    MODES = MODES
    STEPS = STEPS

    _block_size = 64

    POWER_LEVELS_VHF = [chirp_common.PowerLevel("Hi", watts=50),
                        chirp_common.PowerLevel("Mid1", watts=20),
                        chirp_common.PowerLevel("Mid2", watts=10),
                        chirp_common.PowerLevel("Low", watts=5)]

    POWER_LEVELS_UHF = [chirp_common.PowerLevel("Hi", watts=35),
                        chirp_common.PowerLevel("Mid1", watts=20),
                        chirp_common.PowerLevel("Mid2", watts=10),
                        chirp_common.PowerLevel("Low", watts=5)]

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.pre_download = _(
            "1. Turn radio off.\n"
            "2. Connect cable to DATA jack.\n"
            "3. Press and hold in the [MHz(PRI)] key while turning the\n"
            " radio on.\n"
            "4. Rotate the DIAL job to select \"F-7 CLONE\".\n"
            "5. Press and hold in the [BAND(SET)] key. The display\n"
            " will disappear for a moment, then the \"CLONE\" notation\n"
            " will appear.\n"
            "6. <b>After clicking OK</b>, press the [V/M(MW)] key to send"
            " image.\n")
        rp.pre_upload = _(
            "1. Turn radio off.\n"
            "2. Connect cable to DATA jack.\n"
            "3. Press and hold in the [MHz(PRI)] key while turning the\n"
            "     radio on.\n"
            "4. Rotate the DIAL job to select \"F-7 CLONE\".\n"
            "5. Press and hold in the [BAND(SET)] key. The display\n"
            "     will disappear for a moment, then the \"CLONE\" notation\n"
            "     will appear.\n"
            "6. Press the [LOW(ACC)] key (\"--RX--\" will appear on the"
            " display).\n")
        return rp

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.memory_bounds = (1, 999)
        rf.has_bank = False
        rf.has_ctone = False
        rf.has_dtcs_polarity = False
        rf.valid_modes = self.MODES
        rf.valid_tmodes = self.TMODES
        rf.valid_duplexes = ["", "-", "+", "split"]
        rf.valid_tuning_steps = self.STEPS
        rf.valid_bands = [(108000000, 520000000), (700000000, 990000000)]
        rf.valid_skips = ["", "S", "P"]
        rf.valid_power_levels = self.POWER_LEVELS_VHF
        rf.valid_characters = "".join(CHARSET)
        rf.valid_name_length = 6
        rf.can_odd_split = True
        return rf

    def _checksums(self):
        return [yaesu_clone.YaesuChecksum(0x0000, 0x7B47)]

    def sync_in(self):
        start = time.time()
        try:
            self._mmap = _download(self)
        except errors.RadioError:
            raise
        except Exception as e:
            raise errors.RadioError("Failed to communicate with radio: %s" % e)
        LOG.info("Download finished in %i seconds" % (time.time() - start))
        self.check_checksums()
        self.process_mmap()

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def sync_out(self):
        self.update_checksums()
        start = time.time()
        try:
            _upload(self)
        except errors.RadioError:
            raise
        except Exception as e:
            raise errors.RadioError("Failed to communicate with radio: %s" % e)
        LOG.info("Upload finished in %i seconds" % (time.time() - start))

    def get_raw_memory(self, number):
        return repr(self._memobj.memory[number-1])

    def _get_mem_offset(self, mem, _mem):
        if mem.duplex == "split":
            return get_freq(int(_mem.split) * 10000)
        else:
            return (_mem.offset * 5) * 10000

    def _set_mem_offset(self, mem, _mem):
        if mem.duplex == "split":
            set_freq(mem.offset, _mem, "split")
        else:
            _mem.offset = (int(mem.offset / 10000) / 5)

    def _get_mem_name(self, mem, _mem):
        _nam = self._memobj.names[mem.number - 1]

        name = ""
        if _nam.used:
            for i in str(_nam.name):
                name += CHARSET[ord(i)]

        return name.rstrip()

    def _set_mem_name(self, mem, _mem):
        _nam = self._memobj.names[mem.number - 1]

        if mem.name.rstrip():
            name = [chr(CHARSET.index(x)) for x in mem.name.ljust(6)[:6]]
            _nam.name = "".join(name)
            _nam.used = 1
            _nam.enabled = 1
        else:
            _nam.used = 0
            _nam.enabled = 0

    def _get_mem_skip(self, mem, _mem):
        _flg = self._memobj.flags[(mem.number - 1) / 4]
        flgidx = (mem.number - 1) % 4
        return SKIPS[_flg["skip%i" % flgidx]]

    def _set_mem_skip(self, mem, _mem):
        _flg = self._memobj.flags[(mem.number - 1) / 4]
        flgidx = (mem.number - 1) % 4
        _flg["skip%i" % flgidx] = SKIPS.index(mem.skip)

    def _get_mem_mode(self, mem, _mem):
        mem.mode = self.MODES[_mem.mode]

    def _set_mem_mode(self, mem, _mem):
        _mem.mode = self.MODES.index(mem.mode)

    def get_memory(self, number):
        _mem = self._memobj.memory[number - 1]

        mem = chirp_common.Memory()
        mem.number = number
        mem.empty = not _mem.used
        if mem.empty:
            return mem

        mem.freq = get_freq(int(_mem.freq) * 10000)
        mem.rtone = chirp_common.TONES[_mem.tone]
        mem.tmode = self.TMODES[_mem.tmode]

        self._get_mem_mode(mem, _mem)

        mem.dtcs = chirp_common.DTCS_CODES[_mem.dtcs]
        if self.get_features().has_tuning_step:
            mem.tuning_step = self.STEPS[_mem.tune_step]
        mem.duplex = DUPLEX[_mem.duplex]
        mem.offset = self._get_mem_offset(mem, _mem)
        mem.name = self._get_mem_name(mem, _mem)

        if int(mem.freq / 100) == 4:
            mem.power = self.POWER_LEVELS_UHF[_mem.power]
        else:
            mem.power = self.POWER_LEVELS_VHF[_mem.power]

        mem.skip = self._get_mem_skip(mem, _mem)

        return mem

    def set_memory(self, mem):
        _mem = self._memobj.memory[mem.number - 1]

        _mem.used = int(not mem.empty)
        if mem.empty:
            return

        set_freq(mem.freq, _mem, "freq")
        _mem.tone = chirp_common.TONES.index(mem.rtone)
        _mem.tmode = self.TMODES.index(mem.tmode)

        self._set_mem_mode(mem, _mem)

        _mem.dtcs = chirp_common.DTCS_CODES.index(mem.dtcs)
        if self.get_features().has_tuning_step:
            _mem.tune_step = self.STEPS.index(mem.tuning_step)
        _mem.duplex = DUPLEX.index(mem.duplex)
        _mem.split = mem.duplex == "split" and int(mem.offset / 10000) or 0
        if mem.power:
            _mem.power = self.POWER_LEVELS_VHF.index(mem.power)
        else:
            _mem.power = 0
        _mem.unknown5 = 0  # Make sure we don't leave garbage here

        # NB: Leave offset after mem name for the 8800!
        self._set_mem_name(mem, _mem)
        self._set_mem_offset(mem, _mem)

        self._set_mem_skip(mem, _mem)


class FT7800BankModel(chirp_common.BankModel):
    """Yaesu FT-7800/7900 bank model"""
    def __init__(self, radio):
        super(FT7800BankModel, self).__init__(radio)
        self.__b2m_cache = defaultdict(list)
        self.__m2b_cache = defaultdict(list)

    def __precache(self):
        if self.__b2m_cache:
            return

        for bank in self.get_mappings():
            self.__b2m_cache[bank.index] = self._get_bank_memories(bank)
            for memnum in self.__b2m_cache[bank.index]:
                self.__m2b_cache[memnum].append(bank.index)

    def get_num_mappings(self):
        return 20

    def get_mappings(self):
        banks = []
        for i in range(0, self.get_num_mappings()):
            bank = chirp_common.Bank(self, "%i" % i, "BANK-%i" % (i + 1))
            bank.index = i
            banks.append(bank)

        return banks

    def add_memory_to_mapping(self, memory, bank):
        self.__precache()

        index = memory.number - 1
        _bitmap = self._radio._memobj.bank_channels[bank.index]
        ishft = 31 - (index % 32)
        _bitmap.bitmap[index // 32] |= (1 << ishft)
        self.__m2b_cache[memory.number].append(bank.index)
        self.__b2m_cache[bank.index].append(memory.number)

    def remove_memory_from_mapping(self, memory, bank):
        self.__precache()

        index = memory.number - 1
        _bitmap = self._radio._memobj.bank_channels[bank.index]
        ishft = 31 - (index % 32)
        if not (_bitmap.bitmap[index // 32] & (1 << ishft)):
            raise Exception("Memory {num} is not in bank {bank}".format(
                            num=memory.number, bank=bank))
        _bitmap.bitmap[index // 32] &= ~(1 << ishft)
        self.__b2m_cache[bank.index].remove(memory.number)
        self.__m2b_cache[memory.number].remove(bank.index)

    def _get_bank_memories(self, bank):
        memories = []
        upper = self._radio.get_features().memory_bounds[1]
        c = self._radio._memobj.bank_channels[bank.index]
        for i in range(0, upper):
            _bitmap = c.bitmap[i // 32]
            ishft = 31 - (i % 32)
            if _bitmap & (1 << ishft):
                memories.append(i + 1)
        return memories

    def get_mapping_memories(self, bank):
        self.__precache()

        return [self._radio.get_memory(n)
                for n in self.__b2m_cache[bank.index]]

    def get_memory_mappings(self, memory):
        self.__precache()

        _banks = self.get_mappings()
        return [_banks[b] for b in self.__m2b_cache[memory.number]]


@directory.register
class FT7800Radio(FTx800Radio):
    """Yaesu FT-7800"""
    MODEL = "FT-7800/7900"

    _model = b"AH016"
    _memsize = 31561
    _block_lengths = [8, 31552, 1]
    TMODES = ["", "Tone", "TSQL", "TSQL-R", "DTCS"]

    def get_bank_model(self):
        if not hasattr(self, '_banks'):
            self._banks = FT7800BankModel(self)
        return self._banks

    def get_features(self):
        rf = FTx800Radio.get_features(self)
        rf.has_bank = True
        rf.has_settings = True
        return rf

    def set_memory(self, memory):
        if memory.empty:
            self._wipe_memory_banks(memory)
        FTx800Radio.set_memory(self, memory)

    def get_settings(self):
        _settings = self._memobj.settings
        basic = RadioSettingGroup("basic", "Basic")
        dtmf = RadioSettingGroup("dtmf", "DTMF")
        arts = RadioSettingGroup("arts", "ARTS")
        prog = RadioSettingGroup("prog", "Programmable Buttons")

        top = RadioSettings(basic, dtmf, arts, prog)

        basic.append(RadioSetting(
                "priority_revert", "Priority Revert",
                RadioSettingValueBoolean(_settings.priority_revert)))

        basic.append(RadioSetting(
                "memory_only", "Memory Only mode",
                RadioSettingValueBoolean(_settings.memory_only)))

        opts = ["off"] + ["%0.1f" % (t / 60.0) for t in range(30, 750, 30)]
        basic.append(RadioSetting(
                "apo", "APO time (hrs)",
                RadioSettingValueList(opts, current_index=_settings.apo)))

        basic.append(RadioSetting(
                "beep_scan", "Beep: Scan",
                RadioSettingValueBoolean(_settings.beep_scan)))

        basic.append(RadioSetting(
                "beep_edge", "Beep: Edge",
                RadioSettingValueBoolean(_settings.beep_edge)))

        basic.append(RadioSetting(
                "beep_key", "Beep: Key",
                RadioSettingValueBoolean(_settings.beep_key)))

        opts = ["T/RX Normal", "RX Reverse", "TX Reverse", "T/RX Reverse"]
        basic.append(
            RadioSetting(
                "dcs_polarity", "DCS polarity",
                RadioSettingValueList(
                    opts, current_index=_settings.dcs_polarity)))

        opts = ["off", "dim 1", "dim 2", "dim 3"]
        basic.append(RadioSetting(
                "dimmer", "Dimmer",
                RadioSettingValueList(opts, current_index=_settings.dimmer)))

        opts = ["manual", "auto", "1-auto"]
        basic.append(
            RadioSetting(
                "hyper_write", "Hyper Write",
                RadioSettingValueList(
                    opts, current_index=_settings.hyper_write)))

        opts = ["", "key", "dial", "key+dial", "ptt",
                "ptt+key", "ptt+dial", "all"]
        basic.append(RadioSetting(
                "lock", "Lock mode",
                RadioSettingValueList(opts, current_index=_settings.lock)))

        opts = ["MH-42", "MH-48"]
        basic.append(
            RadioSetting(
                "microphone_type", "Microphone Type",
                RadioSettingValueList(
                    opts, current_index=_settings.microphone_type)))

        opts = ["off"] + ["S-%d" % n for n in range(2, 10)] + ["S-Full"]
        basic.append(RadioSetting(
                "rf_sql", "RF Squelch",
                RadioSettingValueList(opts, current_index=_settings.rf_sql)))

        opts = ["time", "hold", "busy"]
        basic.append(
            RadioSetting(
                "scan_resume", "Scan Resume",
                RadioSettingValueList(
                    opts, current_index=_settings.scan_resume)))

        opts = ["single", "continuous"]
        basic.append(
            RadioSetting(
                "smart_search", "Smart Search",
                RadioSettingValueList(
                    opts, current_index=_settings.smart_search)))

        opts = ["off"] + ["%d" % t for t in range(1, 31)]
        basic.append(RadioSetting(
                "tot", "Time-out timer (mins)",
                RadioSettingValueList(opts, current_index=_settings.tot)))

        # dtmf tab

        opts = ["50", "100", "250", "450", "750", "1000"]
        dtmf.append(
            RadioSetting(
                "dtmf_delay", "DTMF delay (ms)",
                RadioSettingValueList(
                    opts, current_index=_settings.dtmf_delay)))

        opts = ["50", "75", "100"]
        dtmf.append(
            RadioSetting(
                "dtmf_speed", "DTMF speed (ms)",
                RadioSettingValueList(
                    opts, current_index=_settings.dtmf_speed)))

        for i in range(16):
            name = "dtmf%02d" % i
            dtmfsetting = self._memobj.dtmf[i]
            dtmfstr = ""
            for c in dtmfsetting.memory:
                if c == 0xFF:
                    break
                if c < len(DTMFCHARSET):
                    dtmfstr += DTMFCHARSET[c]
            LOG.debug(dtmfstr)
            dtmfentry = RadioSettingValueString(0, 16, dtmfstr)
            dtmfentry.set_charset(DTMFCHARSET + list(" "))
            rs = RadioSetting(name, name.upper(), dtmfentry)
            dtmf.append(rs)

        # arts tab

        opts = ["off", "in range", "always"]
        arts.append(
            RadioSetting(
                "arts_mode", "ARTS beep",
                RadioSettingValueList(
                    opts, current_index=_settings.arts_mode)))

        opts = ["15", "25"]
        arts.append(
            RadioSetting(
                "arts_interval", "ARTS interval",
                RadioSettingValueList(
                    opts, current_index=_settings.arts_interval)))

        arts.append(RadioSetting(
                "arts_cwid_enable", "CW ID",
                RadioSettingValueBoolean(_settings.arts_cwid_enable)))

        _arts_cwid = self._memobj.arts_cwid
        cwid = RadioSettingValueString(
                0, 16, _decode_chars(_arts_cwid.get_value()))
        cwid.set_charset(CHARSET)
        arts.append(RadioSetting("arts_cwid", "CW ID", cwid))

        # prog buttons

        opts = ["WX", "Reverse", "Repeater", "SQL Off", "Lock", "Dimmer"]
        prog.append(
            RadioSetting(
                "prog_panel_acc", "Prog Panel - Low(ACC)",
                RadioSettingValueList(
                    opts, current_index=_settings.prog_panel_acc)))

        opts = ["Reverse", "Home"]
        prog.append(
            RadioSetting(
                "prog_tone_vm", "TONE | V/M",
                RadioSettingValueList(
                    opts, current_index=_settings.prog_tone_vm)))

        opts = ["" for n in range(26)] + \
            ["Priority", "Low", "Tone", "MHz", "Reverse", "Home", "Band",
             "VFO/MR", "Scan", "Sql Off", "TCall", "SSCH", "ARTS", "Tone Freq",
             "DCSC", "WX", "Repeater"]

        prog.append(RadioSetting(
                "prog_p1", "P1",
                RadioSettingValueList(opts, current_index=_settings.prog_p1)))

        prog.append(RadioSetting(
                "prog_p2", "P2",
                RadioSettingValueList(opts, current_index=_settings.prog_p2)))

        prog.append(RadioSetting(
                "prog_p3", "P3",
                RadioSettingValueList(opts, current_index=_settings.prog_p3)))

        prog.append(RadioSetting(
                "prog_p4", "P4",
                RadioSettingValueList(opts, current_index=_settings.prog_p4)))

        return top

    def set_settings(self, uisettings):
        for element in uisettings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue
            if not element.changed():
                continue
            try:
                _settings = self._memobj.settings
                setting = element.get_name()
                if re.match(r'dtmf\d', setting):
                    # set dtmf fields
                    dtmfstr = str(element.value).strip()
                    newval = []
                    for i in range(0, 16):
                        if i < len(dtmfstr):
                            newval.append(DTMFCHARSET.index(dtmfstr[i]))
                        else:
                            newval.append(0xFF)
                    LOG.debug(newval)
                    idx = int(setting[-2:])
                    _settings = self._memobj.dtmf[idx]
                    _settings.memory = newval
                    continue
                if setting == "arts_cwid":
                    oldval = self._memobj.arts_cwid
                    newval = _encode_chars(newval.get_value(), 6)
                    self._memobj.arts_cwid = newval
                    continue
                # normal settings
                newval = element.value
                oldval = getattr(_settings, setting)
                LOG.debug("Setting %s(%s) <= %s" % (setting, oldval, newval))
                setattr(_settings, setting, newval)
            except Exception:
                LOG.debug(element.get_name())
                raise


MEM_FORMAT_8800_COMMON = """
#seekto 0x0009;
struct {
    bbcd  vfo_left[3];
} current_state;

#seekto 0x0032;
struct {
    u8  ukn32;
    u8  main:1,
        ukn33_a:1,
        ars:1,
        ukn33_b:2,
        vfo_band_edge:1,
        ukn33_c:2;
    u8  ukn34;
    u8  ukn35;
    u8  ukn36;
    u8  ukn37;
    u8  ukn38;
    u8  ukn39;
    u8  apo;
    u8  ukn3b;
    u8  ukn3c_a:3,
        arts_mode:1,
        ukn3c_b:2,
        lockt:2;
    u8  prog_p1;
    u8  prog_p2;
    u8  prog_p3;
    u8  prog_p4;
    u8  ukn41;
    u8  ukn42;
    u8  arts_cwid_enable:1,
        lock:1,
        ukn43:4,
        backlight:2;
    u8  ukn44a:2,
        beep:1,
        ukn44b:1,
        key_mod:1,
        ukn44c:3;
    u8  ukn45a:3,
        mute:2,
        ukn45b:3;
    u8  ukn46a:3,
        mic:1,
        ukn56b:4;
    u8  ukn47;
    u8  arts_cwid[6];

} settings;
"""

MEM_FORMAT_8800 = """
#seekto 0x%X;
struct {
  u8 used:1,
     unknown1:1,
     wid_nar:1,
     am:1,
     unknown2:1,
     duplex:3;
  bbcd freq[3];
  u8 unknown3:1,
     tune_step:3,
     power:2,
     tmode:2;
  bbcd split[3];
  u8 nameused:1,
     unknown5:1,
     tone:6;
  u8 namevalid:1,
     dtcs:7;
  u8 name[6];
} memory[512];

#seekto 0x%X;
struct {
   u32 bitmap[16];
} bank_channels[10];

#seekto 0x51C8;
struct {
  u8 skip0:2,
     skip1:2,
     skip2:2,
     skip3:2;
} flags[256];

#seekto 0x7B48;
u8 checksum;
"""


class FT8800BankModel(FT7800BankModel):
    def get_num_mappings(self):
        return 10


@directory.register
class FT8800Radio(FTx800Radio):
    """Base class for Yaesu FT-8800"""
    MODEL = "FT-8800"

    _model = b"AH018"
    _memsize = 22217

    _block_lengths = [8, 22208, 1]

    _memstart = 0x0000

    TMODES = ["", "Tone", "TSQL", "DTCS"]
    STEPS = STEPS_8800

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.pre_download = _(
            "1. Turn radio off.\n"
            "2. Connect cable to DATA jack.\n"
            "3. Press and hold in the \"left\" [V/M] key while turning the\n"
            "     radio on.\n"
            "4. Rotate the \"right\" DIAL knob to select \"CLONE START\".\n"
            "5. Press the [SET] key. The display will disappear\n"
            "     for a moment, then the \"CLONE\" notation will appear.\n"
            "6. <b>After clicking OK</b>, press the \"left\" [V/M] key to\n"
            "     send image.\n")
        rp.pre_upload = _(
            "1. Turn radio off.\n"
            "2. Connect cable to DATA jack.\n"
            "3. Press and hold in the \"left\" [V/M] key while turning the\n"
            "     radio on.\n"
            "4. Rotate the \"right\" DIAL knob to select \"CLONE START\".\n"
            "5. Press the [SET] key. The display will disappear\n"
            "     for a moment, then the \"CLONE\" notation will appear.\n"
            "6. Press the \"left\" [LOW] key (\"CLONE -RX-\" will appear"
            " on\n"
            "     the display).\n")
        return rp

    def get_features(self):
        rf = FTx800Radio.get_features(self)
        rf.has_sub_devices = self.VARIANT == ""
        rf.has_bank = True
        rf.memory_bounds = (1, 512)
        rf.has_settings = True
        return rf

    def get_sub_devices(self):
        return [FT8800RadioLeft(self._mmap), FT8800RadioRight(self._mmap)]

    def get_bank_model(self):
        if not hasattr(self, '_banks'):
            self._banks = FT8800BankModel(self)
        return self._banks

    def _checksums(self):
        return [yaesu_clone.YaesuChecksum(0x0000, 0x56C7)]

    def process_mmap(self):
        if not self._memstart:
            self._memobj = bitwise.parse(MEM_FORMAT_8800_COMMON, self._mmap)
            return

        # Memory format for the sub devices
        self._memobj = bitwise.parse(MEM_FORMAT_8800 % (self._memstart,
                                                        self._bankstart),
                                     self._mmap)

    def _get_mem_offset(self, mem, _mem):
        if mem.duplex == "split":
            return get_freq(int(_mem.split) * 10000)

        # The offset is packed into the upper two bits of the last four
        # bytes of the name (?!)
        val = 0
        for i in _mem.name[2:6]:
            val <<= 2
            val |= (i & 0xC0) >> 6

        return (val * 5) * 10000

    def _set_mem_offset(self, mem, _mem):
        if mem.duplex == "split":
            set_freq(mem.offset, _mem, "split")
            return

        val = int(mem.offset / 10000) // 5
        for i in reversed(list(range(2, 6))):
            _mem.name[i] = (_mem.name[i] & 0x3F) | ((val & 0x03) << 6)
            val >>= 2

    def _get_mem_name(self, mem, _mem):
        name = ""
        if _mem.namevalid:
            for i in _mem.name:
                index = int(i) & 0x3F
                if index < len(CHARSET):
                    name += CHARSET[index]

        return name.rstrip()

    def _set_mem_name(self, mem, _mem):
        _mem.name = [CHARSET.index(x) for x in mem.name.ljust(6)[:6]]
        _mem.namevalid = 1
        _mem.nameused = bool(mem.name.rstrip())

    def _get_mem_mode(self, mem, _mem):
        if _mem.am:
            mem.mode = "AM"
        else:
            mem.mode = "NFM" if _mem.wid_nar else "FM"

    def _set_mem_mode(self, mem, _mem):
        if mem.mode == "AM":
            _mem.am = True
            _mem.wid_nar = False

        else:
            _mem.am = False
            _mem.wid_nar = mem.mode == "NFM"

    def get_settings(self):
        _settings = self._memobj.settings
        _cs = self._memobj.current_state
        basic = RadioSettingGroup("basic", "Basic")
        dtmf = RadioSettingGroup("dtmf", "DTMF")
        arts = RadioSettingGroup("arts", "ARTS")
        prog = RadioSettingGroup("prog", "Programmable Buttons")

        top = RadioSettings(basic, dtmf, arts, prog)

        basic.append(RadioSetting(
            "apo", "APO time (hrs)",
            RadioSettingValueList(
                ["off"] + ["%0.1f" % (t / 60.0)
                           for t in range(30, 750, 30)],
                current_index=_settings.apo)))

        basic.append(RadioSetting("beep", "Beep: Key",
                                  RadioSettingValueBoolean(_settings.beep)))
        basic.append(RadioSetting("main", "Main: active device",
                                  RadioSettingValueList(
                                      ["Right", "Left"],
                                      current_index=_settings.main)))
        basic.append(RadioSetting("backlight", "Backlight",
                                  RadioSettingValueList(
                                      ["off", "dim 1", "dim 2", "dim 3"],
                                      current_index=_settings.backlight)))
        basic.append(RadioSetting("vfo_band_edge",
                                  "BAND: VFO remain within band",
                                  RadioSettingValueList(
                                      ["BND. ON", "BND. OFF"],
                                      current_index=_settings.vfo_band_edge)))
        # 123.455  -> 0812345
        # 999.9875 -> 1299998
        # 155.2875 -> 1215528
        # 108.0000 -> 0010800
        basic.append(RadioSetting("vfo_left", "VFO: left",
                                  RadioSettingValueFloat(
                                      0, 9**20, int(_cs.vfo_left) / 100)))
        basic.append(RadioSetting("key_mod",
                                  ("key functions for “right” band function "
                                   "switches"),
                                  RadioSettingValueList(
                                      ["KEY1", "KEY2"],
                                      current_index=_settings.key_mod)))
        basic.append(RadioSetting("lock", "Lock: key/button",
                                  RadioSettingValueBoolean(_settings.lock)))
        basic.append(RadioSetting("lockt", "Lock: PTT",
                                  RadioSettingValueList(
                                      ["OFF", "BAND_R", "BAND_L", "BOTH"],
                                      current_index=_settings.lockt)))
        basic.append(RadioSetting("mute", "Audio Mute",
                                  RadioSettingValueList(
                                      ["OFF", "TX", "RX", "TX/RX"],
                                      current_index=_settings.mute)))
        basic.append(RadioSetting("mic", "Mic: type",
                                  RadioSettingValueList(
                                      ["MH-42", "MH-48"],
                                      current_index=_settings.mic)))

        # arts tab
        arts.append(RadioSetting("arts_mode", "ARTS beep",
                                 RadioSettingValueList(
                                    ["off", "in range", "always"],
                                    current_index=_settings.arts_mode)))
        arts.append(RadioSetting("arts_cwid_enable", "CW ID Enable",
                                 RadioSettingValueBoolean(
                                     _settings.arts_cwid_enable)))
        cwid = RadioSettingValueString(0, 16,
                                       _decode_chars(
                                           _settings.arts_cwid.get_value()))
        cwid.set_charset(CHARSET)
        arts.append(RadioSetting("arts_cwid", "CW ID", cwid))

        # Prog buttons
        opts = [
            "Repeater",
            "Priority",
            "Low",
            "Tone",
            "MHz",
            "Reverse",
            "Home",
            "Band",
            "VFO/MR",
            "Scan",
            "Sql Off",
            "TCall (1750Hz)",
        ]

        for n in range(1, 5):
            prog.append(
                RadioSetting(
                    f"prog_p{n}", f"P{n}",
                    RadioSettingValueList(
                        opts,
                        current_index=getattr(_settings, f"prog_p{n}") - 26)))

        return top

    def set_settings(self, uisettings):
        for element in uisettings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue

            if not element.changed():
                continue

            try:
                _settings = self._memobj.settings
                _cs = self._memobj.current_state
                setting = element.get_name()
                newval = element.value

                if setting.startswith("vfo_"):
                    setattr(_cs, setting, newval * 100)
                    continue

                if setting == "arts_cwid":
                    oldval = _settings.arts_cwid
                    newval = _encode_chars(newval.get_value(), 6)
                    _settings.arts_cwid = newval
                    continue

                if setting.startswith("prog_p"):
                    setattr(_settings, setting, newval + 26)
                    continue

                # normal settings
                oldval = getattr(_settings, setting)

                LOG.debug("Setting %s(%s) <= %s" % (setting, oldval, newval))

                setattr(_settings, setting, newval)

            except Exception:
                LOG.debug(element.get_name())
                raise


class FT8800RadioLeft(FT8800Radio):
    """Yaesu FT-8800 Left VFO subdevice"""

    VARIANT = "Left"
    _memstart = 0x0948
    _bankstart = 0x4BC8

    def get_features(self):
        rf = super().get_features()
        rf.has_settings = False
        return rf


class FT8800RadioRight(FT8800Radio):
    """Yaesu FT-8800 Right VFO subdevice"""
    VARIANT = "Right"
    _memstart = 0x2948
    _bankstart = 0x4BC8

    def get_features(self):
        rf = super().get_features()
        rf.has_settings = False
        return rf


# FT-8900 settings use AH008 image offsets including the clone header.
HYPER_BASE = 0x0288
HYPER_SIZE = 0x00C0
HYPER_COUNT = 6
IMAGE_SIZE = 0x39C9
CHECKSUM_OFFSET = 0x39C8
MODES_8900 = ("FM", "NFM", "AM")
OPERATING_MODES = (("VFO", 0), ("HOME", 1), ("Memory", 2))
MAIN_SIDE = (("Right", 0), ("Left", 1))
STEP_OPTIONS = (5.0, 10.0, 12.5, 15.0, 20.0, 25.0, 50.0)


def _options(labels, shift=0, start=0):
    return tuple(
        (label, index << shift) for index, label in enumerate(labels, start)
    )


# Image address, owned bits, menu label and already shifted choice codes.
# FTB8900 uses the high nibble for the access digit, opposite to AH016.
_KEYS = _options(
    (
        "RPTR",
        "PRI",
        "LOW",
        "TONE",
        "MHz",
        "REV",
        "HOME",
        "BAND",
        "VFO/MR",
        "SCAN",
        "SQL.OFF",
        "TCALL",
    ),
    start=26,
)
_SQL = (("OFF", 0), ("S-2", 1), ("S-5", 4), ("S-9", 8), ("S-FULL", 9))
_SPEAKER = ("INT.EXT", "INT", "EXT", "OFF")
MENU_8900 = {
    "apo": (
        0x3A,
        0xFF,
        "01 APO — Automatic power off",
        _options(["OFF"] + ["%.1f h" % (x / 2) for x in range(1, 25)]),
    ),
    "tot": (
        0x3B,
        0xFF,
        "41 TOT — Time-out timer",
        _options(["OFF"] + ["%d min" % i for i in range(1, 31)]),
    ),
    "lockt": (
        0x3C,
        0x03,
        "22 LOCKT — PTT lock",
        _options(("OFF", "Right", "Left", "Both")),
    ),
    "inet_mode": (
        0x3C,
        0x20,
        "17 INET — Internet Link mode",
        _options(("INT.COD", "INT.MEM"), 5),
    ),
    **{
        "prog_p%d" % i: (0x3C + i, 0x3F, "%d PG P%d" % (27 + i, i), _KEYS)
        for i in range(1, 5)
    },
    "sql_left": (0x41, 0x0F, "32 RF SQL — Left", _SQL),
    "sql_right": (
        0x41,
        0xF0,
        "32 RF SQL — Right",
        tuple((label, code << 4) for label, code in _SQL),
    ),
    "inet_digit": (
        0x42,
        0xF0,
        "18 INET C — Access digit",
        _options(["CODE " + c for c in "0123456789ABCDEF"], 4),
    ),
    "inet_memory": (
        0x42,
        0x0F,
        "19 INET M — DTMF memory",
        _options(["d-%d" % n for n in range(1, 17)]),
    ),
    "dimmer": (
        0x43,
        0x03,
        "09 DIMMER — Display brightness",
        _options(("OFF", "DIM 1", "DIM 2", "DIM 3")),
    ),
    "hyper_write_policy": (
        0x43,
        0x08,
        "16 HYPER — Hyper Memory write policy",
        _options(("Manual", "Auto"), 3),
    ),
    "scan_resume": (
        0x43,
        0x10,
        "34 SCAN — Scan resume",
        _options(("TIME", "BUSY"), 4),
    ),
    "lock": (0x43, 0x40, "21 LOCK — Key lock", _options(("Off", "On"), 6)),
    "arts_cwid_tx": (
        0x43,
        0x80,
        "07 CWID — Transmission",
        _options(("TX OFF", "TX ON"), 7),
    ),
    "dtmf_speed": (
        0x44,
        0x03,
        "14 DTMF S — Speed",
        _options(("50 ms", "75 ms", "100 ms")),
    ),
    "key_mode": (
        0x44,
        0x08,
        "20 KEY.MOD — Right function keys",
        _options(("KEY 1", "KEY 2"), 3),
    ),
    "beep": (
        0x44,
        0x20,
        "05 BEEP — Key beeper",
        _options(("BEP.OFF", "BEP.ON"), 5),
    ),
    "arts_beep": (
        0x44,
        0x80,
        "03 ARTS — Beep",
        _options(("IN RNG", "ALWAYS"), 7),
    ),
    "dtmf_delay": (
        0x45,
        0x07,
        "13 DTMF D — Delay",
        _options(("50 ms", "250 ms", "450 ms", "750 ms", "1000 ms")),
    ),
    "mute": (
        0x45,
        0x18,
        "24 MUTE — Audio mute",
        _options(("OFF", "TX", "RX", "TX/RX"), 3),
    ),
    "dcs_polarity": (
        0x45,
        0xC0,
        "11 DCS.N/R — DCS polarity",
        _options(("TRX N", "RX R", "TX R", "TRX R"), 6),
    ),
    "speaker_left": (0x46, 0x0C, "38 SPCONT — Left", _options(_SPEAKER, 2)),
    "speaker_right": (0x46, 0x03, "38 SPCONT — Right", _options(_SPEAKER)),
    "mic": (
        0x46,
        0x10,
        "23 MIC — Microphone",
        _options(("MH-42", "MH-48"), 4),
    ),
}
ARS_OPTIONS = (("Off", 0), ("On", 1))
HYPER_MENU = {
    "active_side": ("main_left", "Main side", MAIN_SIDE),
    "sub_display": (
        "sub_display",
        "12 DSP.SUB — Sub-band display",
        (("FREQ", 0), ("CWID", 1), ("DC-IN", 2), ("OFF", 3)),
    ),
    "tracking": ("tracking", "42 VFO.TR — VFO tracking", ARS_OPTIONS),
    "band_edge": (
        "band_edge_off",
        "04 BAND — VFO band edge",
        (("BND.ON", 0), ("BND.OFF", 1)),
    ),
    "packet_speed": (
        "packet_9600",
        "26 PCKT S — Packet speed",
        (("1200 bps", 0), ("9600 bps", 1)),
    ),
    "packet_band": (
        "packet_band",
        "27 PCKT B — Packet operating side",
        (("MAIN", 0), ("R-FIX", 1), ("L-FIX", 2)),
    ),
    "auto_am": (
        "auto_am",
        "46 AUT. AM — Automatic AM selection",
        (("Off", 0), ("Auto", 1)),
    ),
}
CWID_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
SCAN_OPTIONS = (("MEM", 0x00), ("MSM", 0x02))
DTMF_CHARACTERS = "0123456789ABCDEF"
# Coarse published RX envelopes, NOT decoded factory VFO band-edge tables.
VFO_RX_LIMITS = {
    0: (28000000, 29700000),
    1: (50000000, 54000000),
    2: (108000000, 180000000),
    4: (320000000, 480000000),
    5: (320000000, 480000000),
    6: (700000000, 985000000),
    7: (108000000, 180000000),
    8: (320000000, 480000000),
}

MEM_FORMAT_8900 = """
struct hyper_vfo {
  u8 unknown0:5,
     duplex:3;
  bbcd freq[3];
  u8 mode:2,
     unknown4:1,
     clock_shift:1,
     power:2,
     tmode:2;
  bbcd offset[3];
  u8 unknown8:2,
     tone:6;
  u8 unknown9:1,
     dtcs:7;
  u8 unknown_a;
  u8 unknown_b:5,
     step:3;  // Experimental STEP candidate, not radio validated
  u8 unknown_tail[4];
};

struct hyper_control {
  u8 left_mode_upper:6, left_mode:2;
  u8 right_mode_upper:6, right_mode:2;
  u8 unknown_92[2];
  ul16 left_channel;
  ul16 right_channel;
  u8 left_band;
  u8 right_band;
  u8 unknown_9a;
  // FTB editor-file probes; named writes are scoped separately.
  u8 main_left:1,
     packet_9600:1,
     ars:1,
     auto_am:1,
     tracking:1,
     band_edge_off:1,
     sub_display:2;
  u8 unknown_9c:6,
     packet_band:2;
  u8 left_flags;
  u8 right_flags;
  u8 unknown_9f;
};

// HOME/PMS use the ordinary FT-8900 memory codec, not the Hyper VFO codec.
// Offsets share upper bits of name[2:6]. Split is an absolute TX frequency.
struct memory_record {
  u8 used:1, skip:2, sub_used:1, unknown2:1, duplex:3;
  bbcd freq[3];
  u8 mode:2, nameused:1, unknown4:1, power:2, tmode:2;
  bbcd split[3];
  u8 unknown5:2, tone:6;
  u8 namevalid:1, dtcs:7;
  u8 name[6];
};

#seekto 0x003A;
u8 menu[13];

// Common dispatch geometry; character behavior was measured only for d-1.
#seekto 0x0108;
struct {
  u8 characters[16];
} dtmf_memory[16];

// Shared Home records. Unknown flag bits are preserved on every edit.
// Keep both extra rows opaque. Neither FF nor a 223 MHz pattern is a
// default to initialize: preserve whatever bytes the source image contains.
struct memory_record home_candidate_low[3];
u8 home_reserved_0238[16];
struct memory_record home_candidate_high[3];
u8 home_unmapped_0278[16];

struct {
  struct hyper_vfo vfo[9];
  struct hyper_control control;
  u8 padding[32];
} hyper_mem[6];

// Channel flags live inside the ordinary records on this model.
struct memory_record memory[799];

// L1/U1 through L5/U5; editor-file evidence, radio validation pending.
struct memory_record pms_candidate[10];

// Preserve the extra record at 0x3998 and the unresolved tail.
#seekto 0x39C8;
u8 checksum;
"""

_HEX_CHARACTERS = "0123456789abcdefABCDEF "
_DTMF_MEMORY_NAME = re.compile(r"dtmf_memory(1[0-6]|[1-9])\Z")
_FIELD_NAME = re.compile(
    r"hm([1-6])_"
    r"(?:(left|right)_"
    r"(mode|band|channel|scan_mode)"
    r"|vfo([01245678])_"
    r"(freq|offset|duplex|mode|power|tmode|"
    r"tone|dtcs|step|clock_shift)|(ars))\Z"
)
_SPECIAL_FIELD_NAME = re.compile(
    r"(?:home_record([012456])|pms_pair([1-5])_"
    r"(lower|upper))_"
    r"(freq|offset|tx_freq|duplex|mode|power|tmode|"
    r"tone|dtcs|name|show_name|clock_shift|skip|stored)\Z"
)
HOME_ROWS = (0, 1, 2, 4, 5, 6)
MEMORY_RX_LIMITS = tuple(dict.fromkeys(VFO_RX_LIMITS.values()))
VFO_NAMES = (
    "L29 - Left 10 m",
    "L50 - Left 6 m",
    "L144 - Left 2 m",
    "Reserved 223 MHz record (read-only)",
    "L350 - Left 350 MHz",
    "L430 - Left 70 cm",
    "L850 - Left 850 MHz",
    "R144 - Right 2 m",
    "R430 - Right 70 cm",
)
# FTB8900 displays these eight VFOs. The image still contains physical row 3;
# omit it from the normal controls without compacting or relocating any bytes.
VFO_ROWS = (0, 1, 2, 4, 5, 6, 7, 8)
BANDS = (
    ("10 m", 0),
    ("6 m", 1),
    ("2 m", 2),
    ("220 MHz (stored)", 3),
    ("350 MHz (stored)", 4),
    ("70 cm", 5),
    ("850 MHz (receive)", 6),
)
LEFT_BANDS = tuple(band for band in BANDS if band[1] != 3)
RIGHT_BANDS = (BANDS[2], BANDS[5])
CHANNEL_CHOICES = tuple((None, number) for number in range(1, 800))
# Choices match named bitfields in MEM_FORMAT_8900. BCD fractional flags
# still require the explicit codec below; bitwise's integer BCD conversion
# alone cannot interpret those flags.
VFO_FIELDS = {
    "clock_shift": ARS_OPTIONS,
    "duplex": (
        ("Simplex", 0),
        ("Simplex (1)", 1),
        ("Minus", 2),
        ("Plus", 3),
        ("Split", 4),
    ),
    "mode": tuple((name, i) for i, name in enumerate(MODES_8900)),
    "power": (("High", 0), ("Mid1", 1), ("Mid2", 2), ("Low", 3)),
    "tmode": (("Off", 0), ("Tone", 1), ("TSQL", 2), ("DCS", 3)),
    "tone": tuple(
        ("%.1f Hz" % tone, i) for i, tone in enumerate(chirp_common.TONES)
    ),
    "dtcs": tuple(
        ("%03d" % code, i) for i, code in enumerate(chirp_common.DTCS_CODES)
    ),
    "step": tuple(("%g kHz" % step, i) for i, step in enumerate(STEP_OPTIONS)),
}
STORED_FIELDS = {
    **{
        key: VFO_FIELDS[key]
        for key in ("duplex", "mode", "power", "tmode", "tone", "dtcs")
    },
    "show_name": (("Frequency", 0), ("Name", 1)),
    "clock_shift": ARS_OPTIONS,
    "skip": (("Off", 0), ("Skip", 1), ("Prefer", 2)),
    "stored": (("Not stored", 0), ("Stored", 1)),
}


def decode_stored_record(raw, charset):
    """Decode HOME/PMS masks without normalizing any source bytes."""
    if len(raw) != 16:
        raise InvalidValueError("Invalid memory record")
    offset = 0
    for byte in raw[12:16]:
        offset = (offset << 2) | (byte >> 6)
    name = ""
    if raw[9] & 0x80:
        name = "".join(charset[byte & 0x3F] for byte in raw[10:16]).rstrip()
        if name and not name.isprintable():
            name = None
    return {
        "freq": decode_frequency(raw[1:4]),
        "offset": offset * 50000,
        "duplex": raw[0] & 7,
        "mode": raw[4] >> 6,
        "power": (raw[4] >> 2) & 3,
        "tmode": raw[4] & 3,
        "tone": raw[8] & 0x3F,
        "dtcs": raw[9] & 0x7F,
        "name": name,
        "show_name": (raw[4] >> 5) & 1,
        "clock_shift": (raw[4] >> 4) & 1,
        "skip": (raw[0] >> 5) & 3,
        "stored": (raw[0] >> 7) & 1,
    }


def _readonly(text):
    value = RadioSettingValueString(0, max(1, len(text)), text, autopad=False)
    value.set_mutable(False)
    return value


def _mode_supported(control, side):
    # FTB clears 0x88 on Apply. Bit 7 is unresolved. Never clear it or
    # normalize an unexpected mode/companion tuple from another variant.
    mode = int(getattr(control, side + "_mode"))
    flags = int(getattr(control, side + "_flags"))
    return (
        mode in (0, 1, 2) and
        not flags & 0x80 and
        bool(flags & 0x08) == (mode == 2)
    )


def _menu_supported(name, control):
    # The tracking probe changes the saved flag with both sides in VFO.
    # Preserve the flag when a side is saved in a different operating mode.
    return (
        name != "tracking" or
        int(control.left_mode) == int(control.right_mode) == 0
    )


def _choice(choices, current):
    choices = list(choices)
    if current not in [raw for _label, raw in choices]:
        choices.append(("Unknown (0x%02X)" % current, current))
        value = RadioSettingValueMap(choices, mem_val=current)
        value.set_mutable(False)
        return value
    return RadioSettingValueMap(choices, mem_val=current)


def _enum_code(value, choices, current=None):
    """Accept supported integer codes, or an unchanged stored unknown code."""
    code = (
        int(value)
        if isinstance(value, RadioSettingValueMap)
        else value.get_value()
    )
    if type(code) is not int or (
        code not in [raw for _label, raw in choices] and code != current
    ):
        raise InvalidValueError("Unsupported setting value")
    return code


def _set_menu(image, name, value):
    address, mask, _, choices = MENU_8900[name]
    old = image[address][0]
    if (old & mask) not in dict(choices).values():
        raise InvalidValueError("Unknown stored value for %s" % name)
    image[address] = (old & ~mask) | _enum_code(value, choices)


def _cwid(image):
    primary = image[0xE8:0xEE]
    codes = primary.rstrip(b"\xff")
    if any(code >= len(CWID_CHARS) for code in codes):
        return None, False
    # FTB edits two copies with different terminators. Other layouts exist.
    # Require the second copy to agree before offering an edit.
    text = "".join(CWID_CHARS[code] for code in codes)
    return text, image[0xF1:0xF7] == codes.ljust(6, b"\x41")


def _set_cwid(image, text):
    current, editable = _cwid(image)
    if (
        not editable or
        not isinstance(text, str) or
        len(text) > 6 or
        any(c not in CWID_CHARS for c in text)
    ):
        raise InvalidValueError("Unknown CW-ID format or invalid identifier")
    if text != current:
        codes = bytes(CWID_CHARS.index(c) for c in text)
        image[0xE8] = codes.ljust(6, b"\xff")
        image[0xF1] = codes.ljust(6, b"\x41")


def decode_dtmf_record(record):
    """Decode the bounded hex subset; unsupported active bytes are errors."""
    if not isinstance(record, (bytes, bytearray, memoryview)):
        raise InvalidValueError(
            "DTMF record must contain exactly sixteen bytes"
        )
    record = bytes(record)
    if len(record) != 16:
        raise InvalidValueError(
            "DTMF record must contain exactly sixteen bytes"
        )
    text = []
    for code in record:
        if code == 0xFF:
            break
        if code > 0x0F:
            raise InvalidValueError(
                "Unsupported active DTMF code 0x%02X" % code
            )
        text.append(DTMF_CHARACTERS[code])
    return "".join(text)


def encode_dtmf_record(original, text):
    """Preserve the tail after the first terminator.

    FTB uses hexadecimal digits. The radio meaning of E and F is unclear.
    """
    current = decode_dtmf_record(original)
    if (
        not isinstance(text, str) or
        len(text) > 16 or
        any(char not in DTMF_CHARACTERS for char in text)
    ):
        raise InvalidValueError(
            "DTMF text must be 0-16 uppercase hexadecimal characters"
        )
    if text == current:
        return bytes(original)
    replacement = bytearray(original)
    for index, char in enumerate(text):
        replacement[index] = DTMF_CHARACTERS.index(char)
    if len(text) < 16:
        replacement[len(text)] = 0xFF
    return bytes(replacement)


def decode_frequency(data):
    """Three-byte Yaesu BCD with 5 kHz and 2.5 kHz flags, returned in Hz."""
    if len(data) != 3:
        raise InvalidValueError("Frequency must contain exactly three bytes")
    data = bytearray(data)
    flags = data[0] & 0xC0
    data[0] &= 0x3F
    digits = data.hex()
    if not digits.isdecimal():
        raise InvalidValueError("Invalid packed BCD frequency")
    hz = (
        int(digits) * 10000 +
        (5000 if flags & 0x80 else 0) +
        (2500 if flags & 0x40 else 0)
    )
    if hz > 999997500:
        raise InvalidValueError("Frequency outside the decoded range")
    return hz


def encode_frequency(value):
    try:
        hz = Decimal(str(value)) * 1000000
        if not hz.is_finite() or hz < 0 or hz > 999997500 or hz % 2500:
            raise InvalidValueError(
                "Frequency must be 0-999.9975 MHz in 2.5 kHz steps"
            )
        hz = int(hz)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise InvalidValueError("Expected a frequency in MHz") from exc
    data = bytearray.fromhex("%06d" % (hz // 10000))
    if hz % 10000 >= 5000:
        data[0] |= 0x80
    if hz % 5000:
        data[0] |= 0x40
    return bytes(data)


def hyper_bounds(number):
    """Return the candidate image [start, end) for Hyper 1 through 6."""
    if type(number) is not int or not 1 <= number <= HYPER_COUNT:
        raise ValueError("Hyper number must be an integer from 1 to 6")
    start = HYPER_BASE + (number - 1) * HYPER_SIZE
    return start, start + HYPER_SIZE


def _leaves(group):
    for item in group:
        if isinstance(item, RadioSetting):
            yield item
        else:
            yield from _leaves(item)


class FT8900Settings:
    """Named CHIRP controls for the FT-8900 only."""

    def load_mmap(self, filename):
        # Record the exact source trailer for a byte-identical no-op Save As.
        # Keep CHIRP's loader responsible for interpreting the metadata.
        source = Path(filename).read_bytes()
        super().load_mmap(filename)
        payload = self._image().get_packed()
        self._original_file = (
            source if source[:IMAGE_SIZE] == payload else None
        )
        self._original_file_map = self._mmap
        self._original_metadata = self._make_metadata()

    def save_mmap(self, filename):
        source = getattr(self, "_original_file", None)
        if (
            source is not None and
            str(filename).lower().endswith(".img") and
            self._mmap is self._original_file_map and
            self._image().get_packed() == source[:IMAGE_SIZE] and
            self._make_metadata() == self._original_metadata
        ):
            Path(filename).write_bytes(source)
            return
        super().save_mmap(filename)

    def _image(self):
        mmap = self._mmap
        if mmap is None or len(mmap) != IMAGE_SIZE or mmap[0:5] != b"AH008":
            raise InvalidValueError(
                "Expected a 14793-byte FT-8900 clone image"
            )
        return mmap

    def read_hyper_block(self, number):
        hyper_bounds(number)
        return self._memobj.hyper_mem[number - 1].get_raw()

    @staticmethod
    def _validate_vfo_edit(row, record, fields):
        if not fields.intersection({"freq", "offset", "duplex", "step"}):
            return
        low, high = VFO_RX_LIMITS[row]

        def frequency(data, title):
            hz = decode_frequency(data)
            if not low <= hz <= high:
                raise InvalidValueError(
                    "%s must be within %.3f-%.3f MHz"
                    % (title, low / 1000000, high / 1000000)
                )
            if hz % 5000 and hz % 12500:
                raise InvalidValueError(
                    "%s must lie on a 5 or 12.5 kHz grid" % title
                )
            return hz

        rx = frequency(record.freq.get_raw(), "RX frequency")
        if fields.intersection({"freq", "step"}):
            code = int(record.step)
            if code >= len(STEP_OPTIONS):
                raise InvalidValueError(
                    "Select a supported tuning step for this VFO"
                )
            if rx % int(STEP_OPTIONS[code] * 1000):
                raise InvalidValueError(
                    "RX frequency is not on the selected %g kHz grid"
                    % STEP_OPTIONS[code]
                )
        if fields.intersection({"freq", "offset", "duplex"}):
            duplex = int(record.duplex)
            if duplex not in (0, 1, 2, 3, 4):
                raise InvalidValueError("Select a supported repeater shift")
            if duplex == 4:
                frequency(record.offset.get_raw(), "Split TX frequency")
            elif duplex in (2, 3) or "offset" in fields:
                try:
                    offset = decode_frequency(record.offset.get_raw())
                except InvalidValueError as exc:
                    raise InvalidValueError(
                        "Stored repeater offset %s is undecodable; enter a "
                        "valid offset or select Simplex"
                        % record.offset.get_raw().hex(" ").upper()
                    ) from exc
                if offset > 99950000 or offset % 50000:
                    raise InvalidValueError(
                        "Repeater offset must be 0-99.95 MHz in 50 kHz steps"
                    )
                tx = rx + (
                    -offset if duplex == 2 else offset if duplex == 3 else 0
                )
                if not low <= tx <= high:
                    raise InvalidValueError(
                        "Shifted TX frequency is outside the coarse RX "
                        "envelope; TX band edges are not decoded"
                    )

    def _channel_choices(self, right=False):
        """Use actual channel data; do not infer settings from a callsign."""
        choices = []
        mmap = self._image()
        for channel in range(1, 800):
            offset = 0x708 + (channel - 1) * 16
            record = mmap[offset:offset + 16]
            if not record[0] & 0x80:
                continue
            if right and not record[0] & 0x10:
                continue
            try:
                freq = decode_frequency(record[1:4])
            except InvalidValueError:
                continue
            if not any(low <= freq <= high for low, high in MEMORY_RX_LIMITS):
                continue
            # The right side only has the 144/430 MHz receiver paths.
            if right and not (
                108000000 <= freq <= 180000000 or
                320000000 <= freq <= 480000000
            ):
                continue
            name = ""
            if record[9] & 0x80:
                name = "".join(
                    self._charset[byte & 0x3F] for byte in record[10:16]
                ).strip()
            label = "%03d | %s | %.4f MHz" % (
                channel,
                name or "(unnamed)",
                freq / 1000000,
            )
            choices.append((label, channel))
        return choices

    @staticmethod
    def _vfo_summary(slot, side):
        # A read-only snapshot, never a second editable copy of the VFO.
        band = int(getattr(slot.control, side + "_band"))
        row = {2: 7, 5: 8}.get(band) if side == "right" else band
        if row not in VFO_ROWS or (side == "left" and row > 6):
            return "Unknown band"
        vfo = slot.vfo[row]
        try:
            freq = decode_frequency(vfo.freq.get_raw())
            low, high = VFO_RX_LIMITS[row]
            if low <= freq <= high:
                return "%.4f MHz  %s  %g kHz" % (
                    freq / 1000000,
                    MODES_8900[int(vfo.mode)],
                    STEP_OPTIONS[int(vfo.step)],
                )
        except (IndexError, InvalidValueError):
            pass
        return "Unknown stored VFO"

    def _decoded_settings(self, number, slot, group, channel_choices):
        prefix = "hm%d_" % number
        control = slot.control
        control_raw = control.get_raw()
        for side, index in (("left", 0), ("right", 1)):
            label = side.title()
            mode = int(getattr(control, side + "_mode"))
            editable = _mode_supported(control, side)
            value = _choice(OPERATING_MODES, mode)
            if not editable:
                value = _readonly("%s (unverified flags)" % value)
            group.append(
                RadioSetting(
                    prefix + side + "_mode",
                    label + " operating mode" +
                    ("" if editable else " (read-only)"),
                    value,
                )
            )
            group.append(
                RadioSetting(
                    prefix + side + "_scan_mode",
                    label + " memory scan",
                    _choice(SCAN_OPTIONS, control_raw[13 + index] & 0x02),
                )
            )
            choices = RIGHT_BANDS if index else LEFT_BANDS
            group.append(
                RadioSetting(
                    prefix + side + "_band",
                    label + " stored band selection",
                    _choice(choices, int(getattr(control, side + "_band"))),
                )
            )
            group.append(
                RadioSetting(
                    prefix + side + "_stored_vfo",
                    label + " VFO at last read",
                    _readonly(self._vfo_summary(slot, side)),
                )
            )
            channel = int(getattr(control, side + "_channel"))
            choices = list(channel_choices[index])
            if channel + 1 not in [item[1] for item in choices]:
                if 799 <= channel <= 808:
                    pair = (channel - 799) // 2 + 1
                    side_label = "L" if (channel - 799) % 2 == 0 else "U"
                    saved_label = "PMS %s%d | saved selection" % (
                        side_label,
                        pair,
                    )
                elif 0 <= channel < 799:
                    saved_label = "%03d | Saved memory (empty/unsupported)" % (
                        channel + 1
                    )
                else:
                    saved_label = "Unknown stored pointer 0x%04X" % channel
                choices.append((saved_label, channel + 1))
            value = RadioSettingValueMap(choices, mem_val=channel + 1)
            if channel >= 799:
                value.set_mutable(False)
            group.append(
                RadioSetting(
                    prefix + side + "_channel",
                    label + " memory channel",
                    value,
                )
            )
        for name, (field, title, choices) in HYPER_MENU.items():
            code = int(getattr(control, field))
            if (
                _menu_supported(name, control) and
                code in dict(choices).values()
            ):
                value = _choice(choices, code)
            else:
                label = next(
                    (label for label, raw in choices if raw == code),
                    "Unknown (0x%02X)" % code,
                )
                value = _readonly(label)
                title += " (read-only)"
            group.append(RadioSetting(prefix + name, title, value))
        group.append(
            RadioSetting(
                prefix + "ars",
                "02 ARS — Automatic repeater shift",
                _choice(ARS_OPTIONS, int(control.ars)),
            )
        )
        for row in VFO_ROWS:
            label = VFO_NAMES[row]
            vfo = RadioSettingGroup("hm%d_vfo%d" % (number, row), label)
            record = slot.vfo[row]
            clock_name = prefix + "vfo%d_clock_shift" % row
            clock_title = "06 CLK.SFT — Clock shift"
            clock_code = int(record.clock_shift)
            vfo.append(
                RadioSetting(
                    clock_name, clock_title, _choice(ARS_OPTIONS, clock_code)
                )
            )
            code = int(record.step)
            vfo.append(
                RadioSetting(
                    prefix + "vfo%d_step" % row,
                    "Tuning step",
                    _choice(VFO_FIELDS["step"], code),
                )
            )
            for field, title in (
                ("freq", "RX frequency (MHz)"),
                ("offset", "Offset / split TX (MHz)"),
            ):
                raw = getattr(record, field).get_raw()
                try:
                    freq = decode_frequency(raw) / 1000000
                    low, high = (
                        VFO_RX_LIMITS[row]
                        if field == "freq"
                        else (0, 999997500)
                    )
                    if not low <= round(freq * 1000000) <= high:
                        raise InvalidValueError(
                            "Stored frequency outside receiver envelope"
                        )
                    value = RadioSettingValueFloat(
                        low / 1000000,
                        high / 1000000,
                        freq,
                        resolution=0.0025,
                        precision=4,
                    )
                except InvalidValueError:
                    value = _readonly(
                        "Unmapped / outside receiver envelope: " + raw.hex(" ")
                    )
                vfo.append(
                    RadioSetting(
                        prefix + "vfo%d_%s" % (row, field), title, value
                    )
                )
            for field, title in (
                ("duplex", "Repeater shift"),
                ("mode", "Mode"),
                ("power", "TX power"),
                ("tmode", "Tone mode"),
                ("tone", "CTCSS tone"),
                ("dtcs", "DCS code"),
            ):
                vfo.append(
                    RadioSetting(
                        prefix + "vfo%d_%s" % (row, field),
                        title,
                        _choice(
                            VFO_FIELDS[field], int(getattr(record, field))
                        ),
                    )
                )
            group.append(vfo)

    @staticmethod
    def _inspect_record(group, prefix, record, label=""):
        """Expose candidate records without providing a write path."""
        raw = record.get_raw()
        title = label + " " if label else ""
        try:
            frequency = "%.4f MHz" % (decode_frequency(raw[1:4]) / 1000000)
        except InvalidValueError:
            frequency = "Invalid / unmapped BCD: " + raw[1:4].hex(" ")
        group.append(
            RadioSetting(
                prefix + "_freq",
                title + "stored RX frequency",
                _readonly(frequency),
            )
        )
        group.append(
            RadioSetting(
                prefix + "_address",
                title + "image address",
                _readonly("0x%04X" % record.get_offset()),
            )
        )
        group.append(
            RadioSetting(
                prefix + "_raw",
                title + "16 raw bytes",
                _readonly(raw.hex(" ").upper()),
            )
        )

    def _stored_record(self, kind, row, obj=None):
        obj = self._memobj if obj is None else obj
        if kind == "home" and row in HOME_ROWS:
            return (
                obj.home_candidate_low[row]
                if row < 3
                else obj.home_candidate_high[row - 4]
            )
        if kind == "pms" and 0 <= row < 10:
            return obj.pms_candidate[row]
        raise InvalidValueError("Unknown HOME/PMS record")

    @staticmethod
    def _stored_limits(kind, row, raw):
        hz = decode_frequency(raw[1:4])
        limits = (VFO_RX_LIMITS[row],) if kind == "home" else MEMORY_RX_LIMITS
        for low, high in limits:
            if low <= hz <= high:
                return low, high
        raise InvalidValueError(
            "Empty or unmapped record; initialization is not supported"
        )

    def _stored_record_settings(self, group, prefix, kind, row, label=""):
        record = self._stored_record(kind, row)
        raw = record.get_raw()
        title = label + " " if label else ""
        try:
            low, high = self._stored_limits(kind, row, raw)
            values = decode_stored_record(raw, self._charset)
        except InvalidValueError:
            self._inspect_record(group, prefix, record, label)
            group.append(
                RadioSetting(
                    prefix + "_status",
                    title + "Edit status",
                    _readonly(
                        "Empty / unmapped record: preserved; initialization "
                        "unavailable"
                    ),
                )
            )
            return
        if kind == "pms":
            group.append(
                RadioSetting(
                    prefix + "_stored",
                    title + "Limit stored",
                    _choice(STORED_FIELDS["stored"], values["stored"]),
                )
            )
        freq_low, freq_high = (
            (MEMORY_RX_LIMITS[0][0], MEMORY_RX_LIMITS[-1][1])
            if kind == "pms" and not values["stored"]
            else (low, high)
        )
        group.append(
            RadioSetting(
                prefix + "_freq",
                title + "RX frequency (MHz)",
                RadioSettingValueFloat(
                    freq_low / 1e6,
                    freq_high / 1e6,
                    values["freq"] / 1e6,
                    resolution=0.0025,
                    precision=4,
                ),
            )
        )
        group.append(
            RadioSetting(
                prefix + "_offset",
                title + "Repeater offset (MHz)",
                RadioSettingValueFloat(
                    0,
                    12.75,
                    values["offset"] / 1e6,
                    resolution=0.05,
                    precision=2,
                ),
            )
        )
        tx_title = title + "Split TX (MHz; select Split)"
        try:
            tx = decode_frequency(raw[5:8])
            if tx > freq_high:
                raise InvalidValueError("Unmapped split TX")
            tx_value = RadioSettingValueFloat(
                0, freq_high / 1e6, tx / 1e6, resolution=0.0025, precision=4
            )
        except InvalidValueError:
            tx_title = title + "Split TX (unmapped; enter MHz explicitly)"
            tx_value = RadioSettingValueFloat(
                0, freq_high / 1e6, 0, resolution=0.0025, precision=4
            )
        group.append(RadioSetting(prefix + "_tx_freq", tx_title, tx_value))
        for field, text in (
            ("duplex", "Repeater shift"),
            ("mode", "Mode"),
            ("power", "TX power"),
            ("tmode", "Tone mode"),
            ("tone", "CTCSS tone"),
            ("dtcs", "DCS code"),
            ("clock_shift", "Clock shift"),
            ("show_name", "Display"),
        ):
            group.append(
                RadioSetting(
                    prefix + "_" + field,
                    title + text,
                    _choice(STORED_FIELDS[field], values[field]),
                )
            )
        name = (
            _readonly("Unmapped name: " + raw[10:16].hex(" "))
            if values["name"] is None
            else RadioSettingValueString(
                0, 6, values["name"], autopad=False, charset=self._name_chars
            )
        )
        group.append(
            RadioSetting(prefix + "_name", title + "Name (6 characters)", name)
        )
        if kind == "pms":
            group.append(
                RadioSetting(
                    prefix + "_skip",
                    title + "Scan preference",
                    _choice(STORED_FIELDS["skip"], values["skip"]),
                )
            )
        group.append(
            RadioSetting(
                prefix + "_address",
                title + "Image address",
                _readonly("0x%04X" % record.get_offset()),
            )
        )
        group.append(
            RadioSetting(
                prefix + "_raw",
                title + "16 raw bytes (read-only)",
                _readonly(raw.hex(" ").upper()),
            )
        )

    def _edit_stored_record(self, kind, row, record, edits):
        original = self._stored_record(kind, row).get_raw()
        raw = bytearray(record.get_raw())
        fields = set(edits)
        masks = {
            "duplex": (0, 7, 0),
            "mode": (4, 0xC0, 6),
            "power": (4, 0x0C, 2),
            "tmode": (4, 3, 0),
            "tone": (8, 0x3F, 0),
            "dtcs": (9, 0x7F, 0),
            "clock_shift": (4, 0x10, 4),
            "show_name": (4, 0x20, 5),
            "skip": (0, 0x60, 5),
            "stored": (0, 0x80, 7),
        }
        for field, setting in edits.items():
            if field == "name":
                value = str(setting.value)
                if len(value) > 6 or any(
                    c not in self._name_chars for c in value
                ):
                    raise InvalidValueError(
                        "Name must contain at most six supported characters"
                    )
                # Preserve blank encodings on unchanged or reverted edits.
                if (
                    value ==
                    decode_stored_record(original, self._charset)["name"]
                ):
                    continue
                for i, char in enumerate(value.ljust(6)):
                    raw[10 + i] = (raw[10 + i] & 0xC0) | self._charset.index(
                        char
                    )
                raw[9] = (raw[9] & 0x7F) | (0x80 if value.strip() else 0)
            elif field in ("freq", "tx_freq"):
                address = 1 if field == "freq" else 5
                encoded = encode_frequency(setting.value)
                if encoded == original[address:address + 3]:
                    fields.remove(field)
                    continue
                raw[address:address + 3] = encoded
            elif field == "offset":
                try:
                    hz = Decimal(str(setting.value)) * 1000000
                    if (
                        not hz.is_finite() or
                        not 0 <= hz <= 12750000 or
                        hz % 50000
                    ):
                        raise InvalidValueError(
                            "HOME/PMS offset must be 0-12.75 MHz in 50 kHz "
                            "steps"
                        )
                    value = int(hz) // 50000
                except (InvalidOperation, ValueError, TypeError) as exc:
                    raise InvalidValueError(
                        "Expected an offset in MHz"
                    ) from exc
                for i in range(15, 11, -1):
                    raw[i] = (raw[i] & 0x3F) | ((value & 3) << 6)
                    value >>= 2
            else:
                if field not in masks or (
                    kind == "home" and field in ("skip", "stored")
                ):
                    raise InvalidValueError("Unsupported HOME/PMS field")
                byte, mask, shift = masks[field]
                current = (original[byte] & mask) >> shift
                value = _enum_code(
                    setting.value, STORED_FIELDS[field], current=current
                )
                if value == current:
                    fields.remove(field)
                    continue
                if current not in dict(STORED_FIELDS[field]).values():
                    raise InvalidValueError("Unknown stored value is locked")
                raw[byte] = (raw[byte] & (0xFF ^ mask)) | (value << shift)

        if kind == "pms":
            rx_changed = raw[1:4] != original[1:4]
            # FTB's ten frequency probes and the stock FT-8900 channel codec
            # agree on used/sub-used. Do not initialize any other flag or byte.
            if rx_changed and "stored" not in fields:
                raw[0] |= 0x80
            if raw[0] & 0x80 and (rx_changed or (raw[0] ^ original[0]) & 0x80):
                rx = decode_frequency(raw[1:4])
                right = (
                    108000000 <= rx <= 180000000 or
                    320000000 <= rx <= 480000000
                )
                raw[0] = (raw[0] & 0xEF) | (0x10 if right else 0)
        if raw == original:
            return
        limit_record = (
            raw
            if kind == "pms" and not original[0] & 0x80 and "freq" in fields
            else original
        )
        low, high = self._stored_limits(kind, row, limit_record)

        def frequency(data, title):
            hz = decode_frequency(data)
            if not low <= hz <= high or (hz % 5000 and hz % 12500):
                raise InvalidValueError(
                    title + " must stay in this record's RX band on "
                    "a 5 or 12.5 kHz grid"
                )
            return hz

        if "freq" in fields or (
            kind == "pms" and "stored" in fields and raw[0] & 0x80
        ):
            frequency(raw[1:4], "RX frequency")
        duplex = raw[0] & 7
        if fields.intersection({"freq", "offset", "duplex", "tx_freq"}):
            if duplex not in (0, 1, 2, 3, 4):
                raise InvalidValueError("Select a supported repeater shift")
            if "tx_freq" in fields and duplex != 4:
                raise InvalidValueError(
                    "Select Split when editing the TX frequency"
                )
            if duplex == 4 and fields.intersection(
                {"freq", "duplex", "tx_freq"}
            ):
                frequency(raw[5:8], "Split TX frequency")
            elif duplex in (2, 3):
                values = decode_stored_record(raw, self._charset)
                tx = (
                    values["freq"] +
                    (-1 if duplex == 2 else 1) * values["offset"]
                )
                if not low <= tx <= high:
                    raise InvalidValueError(
                        "Shifted TX frequency is outside the coarse RX "
                        "envelope; TX band edges are not decoded"
                    )
        if fields.intersection({"name", "show_name"}) and raw[4] & 0x20:
            if not decode_stored_record(raw, self._charset)["name"]:
                raise InvalidValueError(
                    "Name display requires a valid nonempty name; select "
                    "Frequency when clearing it"
                )
        record.set_raw(bytes(raw))

    def _inspection_settings(self):
        home = RadioSettingGroup("home_inspect", "HOME")
        home.append(
            RadioSetting(
                "home_map_status",
                "Map status",
                _readonly(
                    "Six shared HOME channels. Select a band to edit its "
                    "channel."
                ),
            )
        )
        for label, row in (
            ("29 MHz", 0),
            ("50 MHz", 1),
            ("144 MHz", 2),
            ("350 MHz", 4),
            ("430 MHz", 5),
            ("850 MHz", 6),
        ):
            prefix = "home_record%d" % row
            group = RadioSettingGroup(prefix, label)
            self._stored_record_settings(group, prefix, "home", row)
            home.append(group)
        extra = RadioSettingGroup(
            "home_extra", "Reserved record (0x0238; role unknown)"
        )
        self._inspect_record(
            extra, "home_extra", self._memobj.home_reserved_0238
        )
        home.append(extra)
        unknown = RadioSettingGroup(
            "home_unmapped", "Unmapped row (0x0278; preserved)"
        )
        unknown.append(
            RadioSetting(
                "home_unmapped_address",
                "Image address",
                _readonly(
                    "0x%04X" % self._memobj.home_unmapped_0278.get_offset()
                ),
            )
        )
        unknown.append(
            RadioSetting(
                "home_unmapped_raw",
                "16 raw bytes (read-only)",
                _readonly(
                    self._memobj.home_unmapped_0278.get_raw().hex(" ").upper()
                ),
            )
        )
        home.append(unknown)

        pms = RadioSettingGroup("pms_inspect", "PMS — 5 pairs")
        pms.append(
            RadioSetting(
                "pms_map_status",
                "Map status",
                _readonly(
                    "Five L/U pairs and stored/availability flags matched "
                    "FTB; radio validation pending"
                ),
            )
        )
        for index in range(5):
            prefix = "pms_pair%d" % (index + 1)
            group = RadioSettingGroup(
                prefix, "L%d / U%d" % (index + 1, index + 1)
            )
            for side, row in (("Lower", index * 2), ("Upper", index * 2 + 1)):
                self._stored_record_settings(
                    group, prefix + "_" + side.lower(), "pms", row, side
                )
            pms.append(group)
        return home, pms

    def _arts_inspection_settings(self):
        image = self._image()
        raw = image[0xE8:0xEE]
        text, editable = _cwid(image)
        group = RadioSettingGroup("arts_cwid", "ARTS / CW-ID")
        group.append(self._global_setting("arts_beep"))
        group.append(self._global_setting("arts_cwid_tx"))
        if editable:
            value = RadioSettingValueString(
                0, 6, text, autopad=False, charset=CWID_CHARS
            )
        else:
            value = _readonly(
                (text or "(empty or unmapped)") + " (unverified second copy)"
            )
        group.append(
            RadioSetting("arts_cwid_text", "08 CWID W — Identifier", value)
        )
        for name, label, value in (
            (
                "arts_map_status",
                "Map status",
                "FTB editor evidence; physical write validation pending",
            ),
            (
                "arts_cwid_raw",
                "CW-ID bytes (0x00E8-0x00ED)",
                raw.hex(" ").upper(),
            ),
            (
                "arts_cwid_secondary_raw",
                "Related text bytes; function unresolved (0x00F1-0x00F6)",
                image[0xF1:0xF7].hex(" ").upper(),
            ),
            (
                "arts_cwid_adjacent_raw",
                "Adjacent bytes; function unresolved (0x00EE-0x00F0, 0x00F7)",
                (image[0xEE:0xF1] + image[0xF7:0xF8]).hex(" ").upper(),
            ),
        ):
            group.append(RadioSetting(name, label, _readonly(value)))
        return group

    def _global_setting(self, name):
        address, mask, label, choices = MENU_8900[name]
        return RadioSetting(
            name, label, _choice(choices, self._image()[address][0] & mask)
        )

    def _menu_group(self, key, title, *names):
        group = RadioSettingGroup(key, title)
        for name in names:
            group.append(self._global_setting(name))
        return group

    def get_settings(self):
        self._image()
        timing = self._menu_group(
            "dtmf_timing", "DTMF", "dtmf_delay", "dtmf_speed"
        )
        for index, record in enumerate(self._memobj.dtmf_memory, 1):
            raw = record.get_raw()
            try:
                text = decode_dtmf_record(raw)
                value = RadioSettingValueString(
                    0, 16, text, autopad=False, charset=DTMF_CHARACTERS
                )
            except InvalidValueError:
                value = _readonly(
                    "Unsupported stored DTMF: " + raw.hex(" ").upper()
                )
            timing.append(
                RadioSetting("dtmf_memory%d" % index, "d-%d" % index, value)
            )
        internet = self._menu_group(
            "internet_link",
            "Internet Link / WIRES",
            "inet_mode",
            "inet_digit",
            "inet_memory",
        )
        internet.append(
            RadioSetting(
                "inet_note",
                "Link status",
                _readonly(
                    "Mode selects the access method. Link enable is not "
                    "mapped."
                ),
            )
        )
        operating = self._menu_group(
            "operating",
            "General",
            "apo",
            "dimmer",
            "hyper_write_policy",
            "tot",
        )
        audio = self._menu_group(
            "audio",
            "Audio and squelch",
            "beep",
            "dcs_polarity",
            "mute",
            "sql_left",
            "sql_right",
            "speaker_left",
            "speaker_right",
        )
        keys = self._menu_group(
            "keys",
            "Microphone and keys",
            "key_mode",
            "lock",
            "lockt",
            "mic",
            "prog_p1",
            "prog_p2",
            "prog_p3",
            "prog_p4",
        )
        scanning = self._menu_group("scanning", "Scanning", "scan_resume")
        groups = []
        channel_choices = (
            self._channel_choices(),
            self._channel_choices(right=True),
        )
        for number in range(1, HYPER_COUNT + 1):
            start, end = hyper_bounds(number)
            group = RadioSettingGroup(
                "hyper%d" % number,
                "Hyper Memory %d" % number,
            )
            block = self.read_hyper_block(number)
            group.append(
                RadioSetting(
                    "hm%d_status" % number,
                    "Stored VFOs",
                    _readonly(
                        "Select a mode and band per side. Edit frequency "
                        "and step under each VFO."
                    ),
                )
            )
            self._decoded_settings(
                number,
                self._memobj.hyper_mem[number - 1],
                group,
                channel_choices,
            )
            raw = RadioSettingGroup(
                "hm%d_raw" % number,
                "Raw bytes (read-only, 0x%04X-0x%04X)" % (start, end - 1),
            )
            for row, offset in enumerate(range(0, HYPER_SIZE, 16)):
                value = RadioSettingValueString(
                    0,
                    47,
                    block[offset:offset + 16].hex(" ").upper(),
                    autopad=False,
                    charset=_HEX_CHARACTERS,
                )
                value.set_mutable(False)
                raw.append(
                    RadioSetting(
                        "hyper%d_row%02d" % (number, row),
                        "0x%04X: 16 hex bytes" % (start + offset),
                        value,
                    )
                )
            group.append(raw)
            groups.append(group)
        groups.extend(self._inspection_settings())
        groups.extend(
            [
                operating,
                audio,
                keys,
                scanning,
                internet,
                timing,
                self._arts_inspection_settings(),
            ]
        )
        return RadioSettings(*groups)

    def set_settings(self, settings):
        image = self._image()
        leaves = list(_leaves(settings))
        names = [setting.get_name() for setting in leaves]
        if len(names) != len(set(names)):
            raise InvalidValueError("Repeated setting")
        changed = [setting for setting in leaves if setting.changed()]
        if not changed:
            return
        if any(not setting.value.get_mutable() for setting in changed):
            raise InvalidValueError("Read-only setting")
        # Typed edits operate on an isolated image. Commit only after every
        # setting and channel choice has been validated.
        staged_image = memmap.MemoryMapBytes(image.get_packed())
        staged = bitwise.parse(MEM_FORMAT_8900, staged_image)
        side_checks = set()
        tracking_changed = set()
        fields = []
        channel_checks = set()
        vfo_checks = {}
        stored_edits = {}
        global_edits = {}
        dtmf_edits = {}
        # Collect and validate the complete edit before modifying the image.
        for setting in changed:
            name = setting.get_name()
            if name == "arts_cwid_text":
                _set_cwid(staged_image, setting.value.get_value())
                continue
            hyper = re.fullmatch(r"hm([1-6])_" r"(.+)", name)
            if hyper and hyper[2] in HYPER_MENU:
                number, suffix = int(hyper[1]), hyper[2]
                field, _, choices = HYPER_MENU[suffix]
                slot = staged.hyper_mem[number - 1]
                if suffix == "tracking":
                    tracking_changed.add(number)
                target = getattr(slot.control, field)
                if int(target) not in dict(choices).values():
                    raise InvalidValueError(
                        "Unknown stored menu value is read-only"
                    )
                target.set_value(_enum_code(setting.value, choices))
                continue
            decoded = _FIELD_NAME.fullmatch(name)
            special = _SPECIAL_FIELD_NAME.fullmatch(name)
            dtmf = _DTMF_MEMORY_NAME.fullmatch(name)
            if not (decoded or special or dtmf or name in MENU_8900):
                raise InvalidValueError("Unsupported setting: %s" % name)
            if dtmf:
                dtmf_edits[int(dtmf.group(1)) - 1] = setting
                continue
            if name in MENU_8900:
                global_edits[name] = setting
                continue
            if special:
                home_row, pair, side, field = special.groups()
                kind = "home" if home_row is not None else "pms"
                row = (
                    int(home_row)
                    if home_row is not None
                    else (int(pair) - 1) * 2 + int(side == "upper")
                )
                stored_edits.setdefault((kind, row), {})[field] = setting
                continue
            fields.append((decoded, setting))
        for match, setting in fields:
            number, side, field, row, vfield, ars = match.groups()
            number = int(number)
            slot = staged.hyper_mem[number - 1]
            if ars:
                slot.control.ars = _enum_code(setting.value, ARS_OPTIONS)
            elif side:
                index = int(side == "right")
                if field == "mode":
                    control = slot.control
                    mode = _enum_code(setting.value, OPERATING_MODES)
                    if not _mode_supported(control, side):
                        raise InvalidValueError(
                            "Unverified operating mode or flags"
                        )
                    if mode == int(getattr(control, side + "_mode")):
                        continue
                    setattr(control, side + "_mode", mode)
                    flag = side + "_flags"
                    flags = int(getattr(control, flag)) & 0xF7
                    setattr(control, flag, flags | (0x08 if mode == 2 else 0))
                    side_checks.add((number, side))
                    if mode == 2:
                        channel_checks.add((number, index))
                    continue
                if field == "scan_mode":
                    value = _enum_code(setting.value, SCAN_OPTIONS)
                    flags = side + "_flags"
                    setattr(
                        slot.control,
                        flags,
                        (int(getattr(slot.control, flags)) & 0xFD) | value,
                    )
                    continue
                target = side + "_" + field
                current = int(getattr(slot.control, target))
                if field == "channel":
                    if current >= 799:
                        try:
                            _enum_code(setting.value, ((None, current + 1),))
                        except InvalidValueError as exc:
                            raise InvalidValueError(
                                "Saved PMS or unknown channel selections "
                                "are read-only"
                            ) from exc
                        continue
                    value = _enum_code(
                        setting.value, CHANNEL_CHOICES, current=current + 1
                    )
                    if value == current + 1:
                        continue
                    channel_checks.add((number, index))
                    value -= 1
                else:
                    bands = RIGHT_BANDS if index else LEFT_BANDS
                    if current not in dict(bands).values():
                        raise InvalidValueError("Unknown stored band")
                    value = _enum_code(setting.value, bands)
                    if value != current:
                        side_checks.add((number, side))
                setattr(slot.control, target, value)
            else:
                record = slot.vfo[int(row)]
                target = getattr(record, vfield)
                if vfield in ("freq", "offset"):
                    old = decode_frequency(target.get_raw())
                    if (
                        vfield == "freq" and
                        not VFO_RX_LIMITS[int(row)][0] <= old <=
                        VFO_RX_LIMITS[int(row)][1]
                    ):
                        raise InvalidValueError("Unmapped VFO frequency")
                    value = encode_frequency(setting.value)
                    if value == target.get_raw():
                        continue
                    target.set_raw(value)
                else:
                    current = int(target)
                    value = _enum_code(
                        setting.value, VFO_FIELDS[vfield], current=current
                    )
                    if value == current:
                        continue
                    if current not in dict(VFO_FIELDS[vfield]).values():
                        raise InvalidValueError("Unknown VFO value is locked")
                    target.set_value(value)
                vfo_checks.setdefault((number, int(row)), set()).add(vfield)
        # Check the final selections independently of control order.
        for number in tracking_changed:
            if not _menu_supported(
                "tracking", staged.hyper_mem[number - 1].control
            ):
                raise InvalidValueError("VFO tracking requires two VFOs")
        for (kind, row), edits in stored_edits.items():
            self._edit_stored_record(
                kind, row, self._stored_record(kind, row, staged), edits
            )
        for number, side in side_checks:
            slot = staged.hyper_mem[number - 1]
            control = slot.control
            if not _mode_supported(control, side):
                raise InvalidValueError("Unverified operating mode or flags")
            mode = int(getattr(control, side + "_mode"))
            if mode == 2:
                continue
            band = int(getattr(control, side + "_band"))
            bands = RIGHT_BANDS if side == "right" else LEFT_BANDS
            if band not in dict(bands).values():
                raise InvalidValueError("Select a supported band")
            if mode == 1:
                raw = self._stored_record("home", band, staged).get_raw()
                self._stored_limits("home", band, raw)
            else:
                row = {2: 7, 5: 8}[band] if side == "right" else band
                record = slot.vfo[row]
                low, high = VFO_RX_LIMITS[row]
                if (
                    int(record.mode) >= len(MODES_8900) or
                    int(record.step) >= len(STEP_OPTIONS) or
                    not low <= decode_frequency(
                        record.freq.get_raw()) <= high
                ):
                    raise InvalidValueError("Unusable stored VFO")
        for (number, row), changed_fields in vfo_checks.items():
            self._validate_vfo_edit(
                row, staged.hyper_mem[number - 1].vfo[row], changed_fields
            )
        for number, index in channel_checks:
            side = "right" if index else "left"
            channel = (
                int(
                    getattr(
                        staged.hyper_mem[number - 1].control, side + "_channel"
                    )
                ) + 1
            )
            if channel not in [
                value for _label, value in self._channel_choices(bool(index))
            ]:
                raise InvalidValueError(
                    "Select an occupied channel supported on the %s side"
                    % ("right" if index else "left")
                )
        for index, setting in dtmf_edits.items():
            record = staged.dtmf_memory[index]
            record.set_raw(
                encode_dtmf_record(record.get_raw(), setting.value.get_value())
            )
        for pair in {
            row // 2
            for (kind, row), edits in stored_edits.items()
            if kind == "pms" and set(edits).intersection({"freq", "stored"})
        }:
            lower = staged.pms_candidate[pair * 2].get_raw()
            upper = staged.pms_candidate[pair * 2 + 1].get_raw()
            before_lower = self._memobj.pms_candidate[pair * 2].get_raw()
            before_upper = self._memobj.pms_candidate[pair * 2 + 1].get_raw()
            if all(
                a[1:4] == b[1:4] and (a[0] & 0x80) == (b[0] & 0x80)
                for a, b in ((lower, before_lower), (upper, before_upper))
            ):
                continue
            if not lower[0] & upper[0] & 0x80:
                continue
            limits = self._stored_limits("pms", pair * 2, lower)
            if limits != self._stored_limits(
                "pms", pair * 2 + 1, upper
            ) or decode_frequency(lower[1:4]) >= decode_frequency(upper[1:4]):
                raise InvalidValueError(
                    "PMS limits must form a lower < upper pair in the same "
                    "RX band"
                )
        for name, setting in global_edits.items():
            _set_menu(staged_image, name, setting.value)

        if staged_image.get_packed() == image.get_packed():
            return
        for checksum in self._checksums():
            checksum.update(staged_image)
        image.set(0, staged_image.get_packed())


@directory.register
class FT8900Radio(FT8900Settings, FTx800Radio):
    """Yaesu FT-8900"""
    MODEL = "FT-8900"

    _model = b"AH008"
    _memsize = 14793
    _block_lengths = [8, 14784, 1]

    MODES = list(MODES_8900)
    _charset = CHARSET[:64]
    _name_chars = "".join(dict.fromkeys(c for c in CHARSET[:64]
                                        if c.isprintable()))
    TMODES = ["", "Tone", "TSQL", "DTCS"]
    STEPS = STEPS

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.pre_download = _(
            "1. Turn radio off.\n"
            "2. Connect cable to DATA jack.\n"
            "3. Press and hold in the \"left\" [V/M] key while turning the\n"
            "     radio on.\n"
            "4. Rotate the \"right\" DIAL knob to select \"CLONE START\".\n"
            "5. Press the [SET] key. The display will disappear\n"
            "     for a moment, then the \"CLONE\" notation will appear.\n"
            "6. <b>After clicking OK</b>, press the \"left\" [V/M] key to\n"
            "     send image.\n")
        rp.pre_upload = _(
            "1. Turn radio off.\n"
            "2. Connect cable to DATA jack.\n"
            "3. Press and hold in the \"left\" [V/M] key while turning the\n"
            "     radio on.\n"
            "4. Rotate the \"right\" DIAL knob to select \"CLONE START\".\n"
            "5. Press the [SET] key. The display will disappear\n"
            "     for a moment, then the \"CLONE\" notation will appear.\n"
            "6. Press the \"left\" [LOW] key (\"CLONE -RX-\" will appear"
            " on\n"
            "     the display).\n")
        return rp

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT_8900, self._image())

    def get_features(self):
        rf = FTx800Radio.get_features(self)
        rf.has_settings = True
        rf.valid_modes = self.MODES
        rf.valid_bands = [(28000000,  29700000),
                          (50000000,  54000000),
                          (108000000, 180000000),
                          (320000000, 480000000),
                          (700000000, 985000000)]
        rf.memory_bounds = (1, 799)
        rf.has_tuning_step = False

        return rf

    def _checksums(self):
        return [yaesu_clone.YaesuChecksum(0x0000, 0x39C7)]

    def _get_mem_offset(self, mem, _mem):
        if mem.duplex == "split":
            return get_freq(int(_mem.split) * 10000)

        # The offset is packed into the upper two bits of the last four
        # bytes of the name (?!)
        val = 0
        for i in _mem.name[2:6]:
            val <<= 2
            val |= ((i & 0xC0) >> 6)

        return (val * 5) * 10000

    def _set_mem_offset(self, mem, _mem):
        if mem.duplex == "split":
            set_freq(mem.offset, _mem, "split")
            return

        val = int(mem.offset / 10000) // 5
        for i in reversed(list(range(2, 6))):
            _mem.name[i] = (_mem.name[i] & 0x3F) | ((val & 0x03) << 6)
            val >>= 2

    def _get_mem_name(self, mem, _mem):
        name = ""
        if _mem.namevalid:
            for i in _mem.name:
                index = int(i) & 0x3F
                if index < len(CHARSET):
                    name += CHARSET[index]

        return name.rstrip()

    def _set_mem_name(self, mem, _mem):
        _mem.name = [CHARSET.index(x) for x in mem.name.ljust(6)[:6]]
        _mem.namevalid = 1
        _mem.nameused = bool(mem.name.rstrip())

    def _get_mem_skip(self, mem, _mem):
        return SKIPS[_mem.skip]

    def _set_mem_skip(self, mem, _mem):
        _mem.skip = SKIPS.index(mem.skip)

    def set_memory(self, mem):
        FT8800Radio.set_memory(self, mem)

        # The 8900 has a bit flag that tells the radio whether or not
        # the memory should show up on the sub (right) band
        _mem = self._memobj.memory[mem.number - 1]
        if mem.freq < 108000000 or mem.freq > 480000000:
            _mem.sub_used = 0
        else:
            _mem.sub_used = 1
