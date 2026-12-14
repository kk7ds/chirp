# -*- coding: utf-8 -*-
# Copyright 2013 Andrew Morgan <ziltro@ziltro.com>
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

import time
import struct
import unittest
import logging

from chirp import chirp_common, directory, memmap
from chirp import bitwise, errors, util
from chirp.settings import RadioSetting, RadioSettingGroup, \
    RadioSettingValueInteger, RadioSettingValueList, \
    RadioSettingValueBoolean, RadioSettingValueMap, \
    RadioSettingValueString, RadioSettings

LOG = logging.getLogger(__name__)

MEM_FORMAT_SETTINGS = """
#seekto 0x02B0;
struct {
    u8 voiceprompt;
    u8 voicelanguage;
    u8 scan;
    u8 vox;
    u8 voxlevel;
    u8 voxinhibitonrx;
    u8 lowvolinhibittx;
    u8 highvolinhibittx;
    u8 alarm;
    u8 fmradio;
} settings;
"""

MEM_FORMAT = """
#seekto 0x0010;
struct {
    lbcd rxfreq[4];
    lbcd txfreq[4];
    lbcd rxtone[2];
    lbcd txtone[2];
    u8 unknown3:1,
       unknown2:1,
       unknown1:1,
       skip:1,
       highpower:1,
       narrow:1,
       beatshift:1,
       bcl:1;
    u8 unknown4[3];
} memory[16];
""" + MEM_FORMAT_SETTINGS

H777_SETTINGS2 = """
#seekto 0x03C0;
struct {
    u8 unused:6,
       batterysaver:1,
       beep:1;
    u8 squelchlevel;
    u8 sidekeyfunction;
    u8 timeouttimer;
    u8 unused2[3];
    u8 unused3:7,
       scanmode:1;
} settings2;
"""

BF1900_SETTINGS2 = """
#seekto 0x03C0;
struct {
    u8 unused:6,
       batterysaver:1,
       beep:1;
    u8 squelchlevel;
    u8 scanmode;
    u8 timeouttimer;
    u8 unused2[4];
} settings2;
"""

CMD_ACK = b"\x06"
BLOCK_SIZE = 0x08
UPLOAD_BLOCKS = [list(range(0x0000, 0x0110, 8)),
                 list(range(0x02b0, 0x02c0, 8)),
                 list(range(0x0380, 0x03e0, 8))]

VOICE_LIST = ["English", "Chinese"]
TIMEOUTTIMER_LIST = ["Off", "30 seconds", "60 seconds", "90 seconds",
                     "120 seconds", "150 seconds", "180 seconds",
                     "210 seconds", "240 seconds", "270 seconds",
                     "300 seconds"]
DTCS_FLAG = 0x80
DTCS_REV_FLAG = 0x40


def _h777_enter_programming_mode(serial, radio_cls):
    # increase default timeout from .25 to .5 for all serial communications
    serial.timeout = 0.5

    try:
        serial.write(b"\x02")
        time.sleep(0.1)
        serial.write(radio_cls.PROGRAM_CMD)
        ack = serial.read(1)
    except Exception as e:
        LOG.warning('Failed to send program command: %s', e)
        raise errors.RadioError("Error communicating with radio")

    if not ack:
        raise errors.RadioNoResponse()
    elif ack != CMD_ACK:
        LOG.warning('Ack from program command was %r, expected %r',
                    ack, CMD_ACK)
        raise errors.RadioError("Radio refused to enter programming mode")

    try:
        serial.write(b"\x02")
        # At least one version of the Baofeng BF-888S has a consistent
        # ~0.33s delay between sending the first five bytes of the
        # version data and the last three bytes. We need to raise the
        # timeout so that the read doesn't finish early.
        ident = serial.read(8)
    except Exception as e:
        LOG.warning('Failed to read ident: %s', e)
        raise errors.RadioError("Error communicating with radio")

    if ident:
        LOG.info('Radio identified with:\n%s', util.hexprint(ident))
        try:
            serial.write(CMD_ACK)
            ack = serial.read(1)
            if ack != CMD_ACK:
                raise errors.RadioError("Bad ACK after reading ident")
        except:
            raise errors.RadioError('No ACK after reading ident')
        return ident

    raise errors.RadioNoResponse()


def _h777_exit_programming_mode(serial):
    try:
        serial.write(b"E")
    except Exception as e:
        LOG.warning('Failed to send exit command: %s', e)
        raise errors.RadioError("Radio refused to exit programming mode")


def _h777_read_block(radio, block_addr, block_size):
    serial = radio.pipe

    cmd = struct.pack(">cHb", b'R', block_addr, BLOCK_SIZE)
    expectedresponse = b"W" + cmd[1:]
    LOG.debug("Reading block %04x..." % (block_addr))

    try:
        serial.write(cmd)
        response = serial.read(4 + BLOCK_SIZE)
        if response[:4] != expectedresponse:
            LOG.warning('Got %r expected %r' % (response[:4],
                                                expectedresponse))
            raise Exception("Error reading block %04x." % (block_addr))

        block_data = response[4:]

        serial.write(CMD_ACK)
        ack = serial.read(1)
    except:
        raise errors.RadioError("Failed to read block at %04x" % block_addr)

    if ack != CMD_ACK:
        raise Exception("No ACK reading block %04x." % (block_addr))

    return block_data


def _h777_write_block(radio, block_addr, block_size):
    serial = radio.pipe

    cmd = struct.pack(">cHb", b'W', block_addr, BLOCK_SIZE)
    data = radio.get_mmap()[block_addr:block_addr + 8]

    radio.pipe.log('Writing %i block at %04x' % (BLOCK_SIZE, block_addr))

    try:
        serial.write(cmd + data)
        # Time required to write data blocks varies between individual
        # radios of the Baofeng BF-888S model. The longest seen is
        # ~0.31s.
        if serial.read(1) != CMD_ACK:
            raise Exception("No ACK")
    except:
        raise errors.RadioError("Failed to send block "
                                "to radio at %04x" % block_addr)


def _h777_enter_single_programming_mode(radio):
    ident = _h777_enter_programming_mode(radio.pipe, radio.__class__)
    if not ident:
        raise errors.RadioNoResponse()
    if not any(rc_ident in ident for rc_ident in radio.IDENT):
        LOG.warning('Expected %s for %s but got:\n%s',
                    radio.IDENT, radio.__class__.__name__,
                    util.hexprint(ident))
        raise errors.RadioError('Incorrect model')


def do_download(radio):
    LOG.debug("download")

    if len(radio.detected_models()) <= 1:
        LOG.debug('Entering programming mode for %s', radio.__class__.__name__)
        _h777_enter_single_programming_mode(radio)
    else:
        LOG.debug('Already in programming mode for %s',
                  radio.__class__.__name__)

    radio._pre_download()

    data = b""

    status = chirp_common.Status()
    status.msg = "Cloning from radio"

    status.cur = 0
    status.max = radio._memsize

    for addr in range(0, radio._memsize, BLOCK_SIZE):
        status.cur = addr + BLOCK_SIZE
        radio.status_fn(status)

        radio.pipe.log('Reading %i block at %04x' % (BLOCK_SIZE, addr))
        block = _h777_read_block(radio, addr, BLOCK_SIZE)
        data += block

    _h777_exit_programming_mode(radio.pipe)

    return memmap.MemoryMapBytes(data)


def do_upload(radio):
    status = chirp_common.Status()
    status.msg = "Uploading to radio"

    _h777_enter_single_programming_mode(radio)

    status.cur = 0
    status.max = radio._memsize

    for start_addr, end_addr in radio._ranges:
        for addr in range(start_addr, end_addr, BLOCK_SIZE):
            status.cur = addr + BLOCK_SIZE
            radio.status_fn(status)
            _h777_write_block(radio, addr, BLOCK_SIZE)

    _h777_exit_programming_mode(radio.pipe)


@directory.register
class H777Radio(chirp_common.CloneModeRadio):
    """HST H-777"""
    # VENDOR = "Heng Shun Tong (恒顺通)"
    # MODEL = "H-777"
    VENDOR = "Baofeng"
    MODEL = "BF-888"
    PROGRAM_CMD = b'PROGRAM'
    IDENT = [b"P3107", ]
    BAUD_RATE = 9600

    # TODO: Is it 1 watt?
    POWER_LEVELS = [chirp_common.PowerLevel("Low", watts=1.00),
                    chirp_common.PowerLevel("High", watts=5.00)]
    VALID_BANDS = (400000000, 490000000)
    MAX_VOXLEVEL = 5
    SIDEKEYFUNCTION_LIST = ["Off", "Monitor", "Transmit Power", "Alarm"]
    SCANMODE_LIST = ["Carrier", "Time"]

    # This code currently requires that ranges start at 0x0000
    # and are continuous. In the original program 0x0388 and 0x03C8
    # are only written (all bytes 0xFF), not read.
    # _ranges = [
    #       (0x0000, 0x0110),
    #       (0x02B0, 0x02C0),
    #       (0x0380, 0x03E0)
    #       ]
    # Memory starts looping at 0x1000... But not every 0x1000.

    _ranges = [
        (0x0000, 0x0110),
        (0x0380, 0x03E0),
        (0x02B0, 0x02C0),
    ]
    _memsize = 0x03E0
    _has_fm = True
    _has_sidekey = True
    _has_scanmodes = True
    _has_scramble = True

    @classmethod
    def match_model(cls, filedata, filename):
        return cls._memsize and len(filedata) == cls._memsize

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_settings = True
        rf.valid_modes = ["NFM", "FM"]  # 12.5 kHz, 25 kHz.
        rf.valid_skips = ["", "S"]
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_duplexes = ["", "-", "+", "split", "off"]
        rf.can_odd_split = True
        rf.has_rx_dtcs = True
        rf.has_ctone = True
        rf.has_cross = True
        rf.valid_cross_modes = [
            "Tone->Tone",
            "DTCS->",
            "->DTCS",
            "Tone->DTCS",
            "DTCS->Tone",
            "->Tone",
            "DTCS->DTCS"]
        rf.has_tuning_step = False
        rf.has_bank = False
        rf.has_name = False
        rf.memory_bounds = (1, 16)
        rf.valid_bands = [self.VALID_BANDS]
        rf.valid_power_levels = self.POWER_LEVELS
        rf.valid_tuning_steps = [2.5, 5.0, 6.25, 10.0, 12.5, 15.0, 20.0, 25.0,
                                 50.0, 100.0]

        return rf

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT + H777_SETTINGS2, self._mmap)

    def sync_in(self):
        self._mmap = do_download(self)
        self.process_mmap()

    def sync_out(self):
        do_upload(self)

    def get_raw_memory(self, number):
        return repr(self._memobj.memory[number - 1])

    def _decode_tone(self, memval):
        memval[1].ignore_bits(DTCS_FLAG | DTCS_REV_FLAG)
        is_dtcs = memval[1].get_bits(DTCS_FLAG)
        is_rev = memval[1].get_bits(DTCS_REV_FLAG)
        if memval.get_raw() == b"\xFF\xFF":
            return '', None, None
        elif is_dtcs:
            return 'DTCS', int(memval), 'R' if is_rev else 'N'
        else:
            tone = int(memval) / 10.0
            valid_tones = self.get_features().valid_tones
            if tone not in valid_tones:
                closest = min(valid_tones, key=lambda value: abs(value - tone))
                LOG.error(
                    "Radio reports unsupported tone %.1f Hz; using %.1f Hz",
                    tone, closest)
                tone = closest
            return 'Tone', tone, None

    def _encode_tone(self, memval, mode, value, pol):
        memval[1].ignore_bits(DTCS_FLAG | DTCS_REV_FLAG)
        if mode == '':
            memval.fill_raw(b'\xFF')
        elif mode == 'Tone':
            memval[1].clr_bits(DTCS_FLAG | DTCS_REV_FLAG)
            memval.set_value(int(value * 10))
        elif mode == 'DTCS':
            memval[1].set_bits(DTCS_FLAG)
            if pol == 'R':
                memval[1].set_bits(DTCS_REV_FLAG)
            else:
                memval[1].clr_bits(DTCS_REV_FLAG)
            memval.set_value(value)
        else:
            raise Exception("Internal error: invalid mode `%s'" % mode)

    def get_memory(self, number):
        _mem = self._memobj.memory[number - 1]

        mem = chirp_common.Memory()

        mem.number = number
        mem.freq = int(_mem.rxfreq) * 10

        # We'll consider any blank (i.e. 0 MHz frequency) to be empty
        if mem.freq == 0:
            mem.empty = True
            return mem

        if _mem.rxfreq.get_raw() == b"\xFF\xFF\xFF\xFF":
            mem.freq = 0
            mem.empty = True
            return mem

        if _mem.txfreq.get_raw() == b"\xFF\xFF\xFF\xFF":
            mem.duplex = "off"
            mem.offset = 0
        elif int(_mem.rxfreq) == int(_mem.txfreq):
            mem.duplex = ""
            mem.offset = 0
        else:
            mem.duplex = int(_mem.rxfreq) > int(_mem.txfreq) and "-" or "+"
            mem.offset = abs(int(_mem.rxfreq) - int(_mem.txfreq)) * 10

        mem.mode = not _mem.narrow and "FM" or "NFM"
        mem.power = self.POWER_LEVELS[_mem.highpower]

        mem.skip = _mem.skip and "S" or ""

        txtone = self._decode_tone(_mem.txtone)
        rxtone = self._decode_tone(_mem.rxtone)
        chirp_common.split_tone_decode(mem, txtone, rxtone)

        mem.extra = RadioSettingGroup("Extra", "extra")
        rs = RadioSetting("bcl", "Busy Channel Lockout",
                          RadioSettingValueBoolean(not _mem.bcl))
        rs.set_doc('Prevents transmitting on a channel that is already in '
                   'use. Pressing PTT on a busy channel sounds an alert '
                   'tone instead of keying the transmitter.')
        mem.extra.append(rs)
        if self._has_scramble:
            rs = RadioSetting("beatshift", "Beat Shift(scramble)",
                              RadioSettingValueBoolean(not _mem.beatshift))
            mem.extra.append(rs)

        return mem

    def set_memory(self, mem):
        # Get a low-level memory object mapped to the image
        _mem = self._memobj.memory[mem.number - 1]

        if mem.empty:
            _mem.set_raw("\xFF" * (_mem.size() // 8))
            return

        _mem.rxfreq = mem.freq / 10

        if mem.duplex == "off":
            for i in range(0, 4):
                _mem.txfreq[i].set_raw("\xFF")
        elif mem.duplex == "split":
            _mem.txfreq = mem.offset / 10
        elif mem.duplex == "+":
            _mem.txfreq = (mem.freq + mem.offset) / 10
        elif mem.duplex == "-":
            _mem.txfreq = (mem.freq - mem.offset) / 10
        else:
            _mem.txfreq = mem.freq / 10

        txtone, rxtone = chirp_common.split_tone_encode(mem)
        self._encode_tone(_mem.txtone, *txtone)
        self._encode_tone(_mem.rxtone, *rxtone)

        _mem.narrow = 'N' in mem.mode
        _mem.highpower = mem.power == self.POWER_LEVELS[1]
        _mem.skip = mem.skip == "S"

        for setting in mem.extra:
            # All channel extras are stored inverted
            setattr(_mem, setting.get_name(), not int(setting.value))

        self._clear_unknown_bits(_mem)

    def _clear_unknown_bits(self, _mem):
        # When set to one, official programming software (BF-480) shows always
        # "WFM", even if we choose "NFM". Therefore, for compatibility
        # purposes, we will set these to zero.
        _mem.unknown1 = 0
        _mem.unknown2 = 0
        _mem.unknown3 = 0

    def _pre_download(self):
        """Called in programming mode, before the memory is read"""
        pass

    def get_settings(self):
        _settings = self._memobj.settings
        basic = RadioSettingGroup("basic", "Basic Settings")
        top = RadioSettings(basic)

        # TODO: Check that all these settings actually do what they
        # say they do.

        rs = RadioSetting("voiceprompt", "Voice prompt",
                          RadioSettingValueBoolean(_settings.voiceprompt))
        rs.set_doc('Announces the channel number and other operations out '
                   'loud as you use the radio. It can be intrusive in quiet '
                   'surroundings.')
        basic.append(rs)

        rs = RadioSetting("voicelanguage", "Voice language",
                          RadioSettingValueList(
                              VOICE_LIST,
                              current_index=_settings.voicelanguage))
        rs.set_doc('Selects the language the spoken voice prompts use. It '
                   'has no effect unless Voice prompts are enabled.')
        basic.append(rs)

        rs = RadioSetting("scan", "Scan",
                          RadioSettingValueBoolean(_settings.scan))
        rs.set_doc('Set the channel selector to channel 16 to scan '
                   'channels 1-15. Scanning stops when a signal is '
                   'detected and resumes once it clears. At least two '
                   'channels are required, and scanning is unavailable '
                   'while the FM radio function is active')
        basic.append(rs)

        if self._has_scanmodes:
            rs = RadioSetting("settings2.scanmode", "Scan mode",
                              RadioSettingValueList(
                                  self.SCANMODE_LIST,
                                  current_index=(
                                      self._memobj.settings2.scanmode)))
            basic.append(rs)

        rs = RadioSetting("vox", "VOX",
                          RadioSettingValueBoolean(_settings.vox))
        rs.set_doc('Voice operated transmit. The radio starts transmitting '
                   'when you speak towards the microphone, so hands-free '
                   'conversation is possible without pressing PTT.')
        basic.append(rs)

        rs = RadioSetting("voxlevel", "VOX level",
                          RadioSettingValueInteger(
                              1, self.MAX_VOXLEVEL, _settings.voxlevel + 1))
        rs.set_doc('Sets the VOX sensitivity. Too sensitive a setting keys '
                   'the transmitter on the noise around the radio, too '
                   'insensitive a setting fails to pick up your voice.')
        basic.append(rs)

        rs = RadioSetting("voxinhibitonrx", "Inhibit VOX on receive",
                          RadioSettingValueBoolean(_settings.voxinhibitonrx))
        basic.append(rs)

        rs = RadioSetting("lowvolinhibittx", "Low voltage inhibit transmit",
                          RadioSettingValueBoolean(_settings.lowvolinhibittx))
        basic.append(rs)

        rs = RadioSetting("highvolinhibittx", "High voltage inhibit transmit",
                          RadioSettingValueBoolean(_settings.highvolinhibittx))
        basic.append(rs)

        if self.PROGRAM_CMD == b'PWPG970':  # Baofeng 1900 series
            rs = RadioSetting("alarm", "Alarm",
                              RadioSettingValueList(
                                    self.ALARM_LIST,
                                    current_index=_settings.alarm))
        else:
            rs = RadioSetting("alarm", "Alarm",
                              RadioSettingValueBoolean(_settings.alarm))
        rs.set_doc('Emergency alarm triggered by the side key. Depending '
                   'on the model this either sounds a local siren or also '
                   'alerts other radios on the channel')
        basic.append(rs)

        # TODO: This should probably be called “FM Broadcast Band Radio”
        # or something. I'm not sure if the model actually has one though.
        if self._has_fm:
            rs = RadioSetting("fmradio", "FM function",
                              RadioSettingValueBoolean(_settings.fmradio))
            rs.set_doc('Broadcast FM radio receiver. The radio cannot scan '
                       'while this is active')
            basic.append(rs)

        rs = RadioSetting("settings2.beep", "Beep",
                          RadioSettingValueBoolean(
                              self._memobj.settings2.beep))
        rs.set_doc('Sounds a short confirmation tone as you operate the '
                   'radio. Turn it off when the radio has to be used '
                   'discreetly.')
        basic.append(rs)

        rs = RadioSetting("settings2.batterysaver", "Battery saver",
                          RadioSettingValueBoolean(
                              self._memobj.settings2.batterysaver))
        rs.set_doc('Cuts standby power consumption by switching the receiver '
                   'off and on in a repeating cycle once no signal has been '
                   'received for a few seconds. It considerably extends '
                   'battery life, at the cost of occasionally clipping the '
                   'first moment of an incoming transmission.')
        basic.append(rs)

        rs = RadioSetting("settings2.squelchlevel", "Squelch level",
                          RadioSettingValueInteger(
                              0, 9, self._memobj.settings2.squelchlevel))
        rs.set_doc('Sets how strong a received signal must be before the '
                   'speaker unmutes. 0 leaves the squelch open so you hear '
                   'noise all the time, higher values reject more weak '
                   'signals and noise. Raise this value if the speaker keeps '
                   'unmuting on interference, lower it if distant stations '
                   'are being cut off.')
        basic.append(rs)

        if self._has_sidekey:
            rs = RadioSetting("settings2.sidekeyfunction", "Side key function",
                              RadioSettingValueList(
                                  self.SIDEKEYFUNCTION_LIST,
                                  current_index=(
                                      self._memobj.settings2.sidekeyfunction)))
            basic.append(rs)

        rs = RadioSetting(
            "settings2.timeouttimer", "Timeout timer",
            RadioSettingValueList(
                TIMEOUTTIMER_LIST,
                current_index=self._memobj.settings2.timeouttimer))
        rs.set_doc('Limits how long a single transmission may last. When '
                   'the time runs out the radio stops transmitting until '
                   'PTT is released, which prevents overheating and stops a '
                   'stuck PTT from blocking the channel for everyone else.')
        basic.append(rs)

        return top

    def set_settings(self, settings):
        for element in settings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue
            else:
                try:
                    if "." in element.get_name():
                        bits = element.get_name().split(".")
                        obj = self._memobj
                        for bit in bits[:-1]:
                            obj = getattr(obj, bit)
                        setting = bits[-1]
                    else:
                        obj = self._memobj.settings
                        setting = element.get_name()

                    if element.has_apply_callback():
                        LOG.debug("Using apply callback")
                        element.run_apply_callback()
                    elif setting == "voxlevel":
                        setattr(obj, setting, int(element.value) - 1)
                    else:
                        LOG.debug("Setting %s = %s" % (setting, element.value))
                        setattr(obj, setting, element.value)
                except Exception:
                    LOG.debug(element.get_name())
                    raise


@directory.register
class ArcshellAR5(H777Radio):
    VENDOR = 'Arcshell'
    MODEL = 'AR-5'

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class ArcshellAR6(H777Radio):
    VENDOR = 'Arcshell'
    MODEL = 'AR-6'

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class GV8SAlias(H777Radio):
    VENDOR = 'Greaval'
    MODEL = 'GV-8S'

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class GV9SAlias(H777Radio):
    VENDOR = 'Greaval'
    MODEL = 'GV-9S'

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class A8SAlias(H777Radio):
    VENDOR = 'Ansoko'
    MODEL = 'A-8S'

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class TenwayTW325Alias(H777Radio):
    VENDOR = 'Tenway'
    MODEL = 'TW-325'

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class RetevisH777(H777Radio):
    VENDOR = 'Retevis'
    MODEL = 'H777'

    @classmethod
    def detect_from_serial(cls, pipe):
        cls_to_ident = {rc: rc.IDENT for rc in cls.detected_models()}
        for ident_rclass in reversed(cls.detected_models()):
            ident = _h777_enter_programming_mode(pipe, ident_rclass)
            for rclass, idents in cls_to_ident.items():
                if any(rc_ident in ident for rc_ident in idents):
                    LOG.debug('Detected %s', rclass.__name__)
                    return rclass
                LOG.debug('Ident was %r, idents were %r', ident, idents)

            LOG.info('Did not identify radio as %s', rclass.__name__)
            time.sleep(0.5)
            _h777_exit_programming_mode(pipe)
            time.sleep(1)

        raise errors.RadioError('Failed to identify with radio.')

    @classmethod
    def match_model(cls, filedata, filename):
        # This radio has always been post-metadata, so never do
        # old-school detection
        return False


MP31_MEM_FORMAT = """
#seekto 0x0000;
struct {
    lbcd rxfreq[4];
    lbcd txfreq[4];
    lbcd rxtone[2];
    lbcd txtone[2];
    u8 unknown3:1,
       unknown2:1,
       unknown1:1,
       skip:1,
       highpower:1,
       narrow:1,
       beatshift:1,
       bcl:1;
    u8 unknown4[3];
} memory[38];
"""

MP31_SETTINGS2 = """
#seekto 0x026B;
struct {
    u8 squelchlevel;
    u8 batterysaver;
    u8 voxdelay;
    u8 timeouttimer;
    u8 scanmode;
    u8 beep;
    u8 sidekey;
    u8 rxemergency;
} settings2;
"""


@directory.register
class MP31Radio(H777Radio):
    """Baofeng MP31"""
    VENDOR = "Baofeng"
    MODEL = "MP31"
    IDENT = [b"P3107\xf7\x00\x00"]
    _ranges = [(0x0000, 0x0400)]
    _memsize = 0x0400
    _has_sidekey = False

    def process_mmap(self):
        self._memobj = bitwise.parse(
            MP31_MEM_FORMAT + MP31_SETTINGS2 + MEM_FORMAT_SETTINGS, self._mmap)

    def get_features(self):
        rf = super().get_features()
        rf.memory_bounds = (1, 38)
        return rf

    @classmethod
    def match_model(cls, filedata, filename):
        return False


class H777TestCase(unittest.TestCase):

    def setUp(self):
        self.driver = H777Radio(None)
        self.testdata = bitwise.parse("lbcd foo[2];",
                                      memmap.MemoryMapBytes(b"\x00\x00"))

    def test_decode_tone_dtcs_normal(self):
        mode, value, pol = self.driver._decode_tone(8023)
        self.assertEqual('DTCS', mode)
        self.assertEqual(23, value)
        self.assertEqual('N', pol)

    def test_decode_tone_dtcs_rev(self):
        mode, value, pol = self.driver._decode_tone(12023)
        self.assertEqual('DTCS', mode)
        self.assertEqual(23, value)
        self.assertEqual('R', pol)

    def test_decode_tone_tone(self):
        mode, value, pol = self.driver._decode_tone(885)
        self.assertEqual('Tone', mode)
        self.assertEqual(88.5, value)
        self.assertEqual(None, pol)

    def test_decode_tone_none(self):
        mode, value, pol = self.driver._decode_tone(16665)
        self.assertEqual('', mode)
        self.assertEqual(None, value)
        self.assertEqual(None, pol)

    def test_encode_tone_dtcs_normal(self):
        self.driver._encode_tone(self.testdata.foo, 'DTCS', 23, 'N')
        self.assertEqual(8023, int(self.testdata.foo))

    def test_encode_tone_dtcs_rev(self):
        self.driver._encode_tone(self.testdata.foo, 'DTCS', 23, 'R')
        self.assertEqual(12023, int(self.testdata.foo))

    def test_encode_tone(self):
        self.driver._encode_tone(self.testdata.foo, 'Tone', 88.5, 'N')
        self.assertEqual(885, int(self.testdata.foo))

    def test_encode_tone_none(self):
        self.driver._encode_tone(self.testdata.foo, '', 67.0, 'N')
        self.assertEqual(16665, int(self.testdata.foo))

    def test_mp31_38_channels(self):
        radio = MP31Radio(None)
        rf = radio.get_features()
        self.assertEqual(rf.memory_bounds, (1, 38))

    def test_mp31_memsize(self):
        radio = MP31Radio(None)
        self.assertEqual(radio._memsize, 0x0400)

    def test_mp31_ranges(self):
        radio = MP31Radio(None)
        self.assertEqual(radio._ranges, [(0x0000, 0x0400)])

    def test_mp31_ident(self):
        radio = MP31Radio(None)
        self.assertIn(b"P3107\xf7\x00\x00", radio.IDENT)


@directory.register
class ROGA2SRadio(H777Radio):
    VENDOR = "Radioddity"
    MODEL = "GA-2S"
    _has_fm = False
    SIDEKEYFUNCTION_LIST = ["Off", "Monitor", "Unused", "Alarm"]

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class H777PlusRadio(H777Radio):
    VENDOR = "Retevis"
    MODEL = "H777 Plus"
    _has_fm = False
    _has_scanmodes = False

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class BFM4Radio(H777Radio):
    VENDOR = "Baofeng"
    MODEL = "BF-M4"
    _has_fm = False

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class MT8SRadio(H777Radio):
    VENDOR = "MaxTalker"
    MODEL = "MT-8S"
    _has_fm = False

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class BF1901Radio(H777Radio):
    VENDOR = "Baofeng"
    MODEL = "BF-1901"
    PROGRAM_CMD = b'PWPG970'

    VALID_BANDS = (400000000, 520000000)
    MAX_VOXLEVEL = 9
    SCANMODE_LIST = ["Time", "Carrier", "Search"]
    ALARM_LIST = ["Local", "Remote"]

    _has_fm = True
    _has_sidekey = False
    _has_scanmodes = True
    _has_scramble = False

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT + BF1900_SETTINGS2, self._mmap)

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class BF1904Radio(BF1901Radio):
    VENDOR = "Baofeng"
    MODEL = "BF-1904"

    # TODO: Is it 1 watt?
    POWER_LEVELS = [chirp_common.PowerLevel("Low", watts=1.00),
                    chirp_common.PowerLevel("High", watts=10.00)]

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class BF1909Radio(BF1901Radio):
    VENDOR = "Baofeng"
    MODEL = "BF-1909"
    IDENT = [b"P320h",
             b"P3107" + b"\xF4" + b"AM",
             ]
    _ranges = [
        (0x0000, 0x0110),
        (0x0250, 0x0260),
        (0x02B0, 0x02C0),
        (0x03C0, 0x03E0),
    ]
    _memsize = 0x03F0

    # TODO: Is it 1 watt?
    POWER_LEVELS = [chirp_common.PowerLevel("Low", watts=1.00),
                    chirp_common.PowerLevel("High", watts=10.00)]

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class MAVERICKRA100Radio(BFM4Radio):
    VENDOR = "Maverick"
    MODEL = "RA-100"

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


@directory.register
class MAVERICKRA425Radio(BF1904Radio):
    VENDOR = "Maverick"
    MODEL = "RA-425"
    _has_fm = False

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False


ZA758_MEM_FORMAT = """
#seekto 0x0010;
struct {
    lbcd rxfreq[4];
    lbcd txfreq[4];
    lbcd rxtone[2];
    lbcd txtone[2];
    u8 pttid:1,
       compander:1,
       scramble:1,
       skip:1,
       highpower:1,
       narrow:1,
       unknown1:1,
       bcl:1;
    u8 unknown2[3];
} memory[16];

#seekto 0x03A0;
u8 bot_code[15];

#seekto 0x03C0;
struct {
    u8 unknown0:1,
       scanmode:1,
       pttid:2,
       voice:2,
       batterysaver:1,
       beep:1;
    u8 squelch;
    u8 sk1short;
    u8 tot;
    u8 vox;
    u8 sk2short;
    u8 priority;
    u8 voxdelay;
    u8 sk1long;
    u8 sk2long;
} settings;

#seekto 0x03E0;
u8 eot_code[15];
"""

ZA758_SIDEKEY_LIST = ["Off", "Monitor Momentary", "High/Low Power", "Scan",
                      "VOX", "Talkaround", "Reverse", "Show Power",
                      "Show Battery", "Call Ring", "Emergency Alarm",
                      "Channel Announce", "PTT ID", "Squelch Level",
                      "Compander", "Scrambler"]
# The factory software does not offer these functions on a short press
ZA758_SHORTPRESS_EXCLUDE = (2, 5, 6, 7)
ZA758_VOICE_LIST = ["Off", "Chinese", "English"]
ZA758_PTTID_LIST = ["Off", "Begin of TX", "End of TX", "Both"]
ZA758_VOX_LIST = ["Off"] + ["%i" % x for x in range(1, 10)]
ZA758_VOXDELAY_LIST = ["%.1f seconds" % (x / 10) for x in range(5, 31, 5)]
ZA758_DTMF_CHARS = "0123456789ABCD"
# Flags byte for a new channel: busy lock, scramble, compander and PTT ID
# off; narrow, low power. Scan add is then set from the memory, so a new
# scanned channel matches the factory channels (0xE7).
ZA758_NEW_FLAGS = 0xF7


@directory.register
class ZartekZA758Radio(H777Radio):
    """Zartek ZA-758"""
    VENDOR = "Zartek"
    MODEL = "ZA-758"
    PROGRAM_CMD = b"LROGRAM"
    IDENT = [b"SMP558\x00\x00"]

    # Low is the 500 mW licence-free limit the radio ships with.
    # TODO: High has not been measured; 2 W is the rating of the ZA-748.
    POWER_LEVELS = [chirp_common.PowerLevel("Low", watts=0.50),
                    chirp_common.PowerLevel("High", watts=2.00)]
    VALID_BANDS = (400000000, 470000000)

    # Do not upload the unmapped 0x0110-0x039F and 0x03F0-0x03FF or the
    # model fingerprint at 0x03D0
    _ranges = [
        (0x0000, 0x0110),
        (0x03A0, 0x03D0),
        (0x03E0, 0x03F0),
    ]
    _memsize = 0x0400
    _has_scramble = False

    @classmethod
    def match_model(cls, filedata, filename):
        # This model is only ever matched via metadata
        return False

    def process_mmap(self):
        self._memobj = bitwise.parse(ZA758_MEM_FORMAT, self._mmap)

    def _pre_download(self):
        # Before reading, the factory software requests the 6-byte read
        # password and acknowledges it. The password is only checked by
        # the software, so it is not compared here.
        try:
            self.pipe.write(b"\x05")
            password = self.pipe.read(6)
            if len(password) != 6:
                raise errors.RadioError(
                    "Radio did not send its password block")
            self.pipe.write(CMD_ACK)
            ack = self.pipe.read(1)
        except errors.RadioError:
            raise
        except Exception as e:
            LOG.warning('Failed to read password block: %s', e)
            raise errors.RadioError("Error communicating with radio")
        if ack != CMD_ACK:
            raise errors.RadioError("No ACK after reading password block")

    def _clear_unknown_bits(self, _mem):
        # Bits the BF-888 clears hold scramble, compander and PTT ID here
        pass

    def get_memory(self, number):
        mem = super().get_memory(number)
        if mem.empty:
            return mem

        _mem = self._memobj.memory[number - 1]
        rs = RadioSetting("scramble", "Scramble",
                          RadioSettingValueBoolean(not _mem.scramble))
        rs.set_doc('Inverts the audio so only radios with scramble enabled '
                   'on the same channel can understand it.')
        mem.extra.append(rs)
        rs = RadioSetting("compander", "Compander",
                          RadioSettingValueBoolean(not _mem.compander))
        rs.set_doc('Compresses audio on transmit and expands it on receive '
                   'to reduce noise. Radios on the channel should match.')
        mem.extra.append(rs)
        rs = RadioSetting("pttid", "PTT ID",
                          RadioSettingValueBoolean(not _mem.pttid))
        rs.set_doc('Sends the PTT ID DTMF codes on this channel, at the '
                   'times chosen by the PTT ID setting.')
        mem.extra.append(rs)
        return mem

    def set_memory(self, mem):
        _mem = self._memobj.memory[mem.number - 1]
        if (not mem.empty and
                _mem.rxfreq.get_raw() in (b"\xFF" * 4, b"\x00" * 4)):
            # A blank channel's flags are not usable defaults; erased ones
            # are all set, which means high power
            _mem.set_raw(b"\xFF" * 12 + bytes([ZA758_NEW_FLAGS]) +
                         b"\xFF" * 3)
        super().set_memory(mem)

    def _get_dtmf_code(self, code):
        # Digits are stored one per byte; the first non-digit ends the code
        digits = ""
        for value in code:
            if int(value) >= len(ZA758_DTMF_CHARS):
                break
            digits += ZA758_DTMF_CHARS[int(value)]
        return digits

    def get_settings(self):
        _settings = self._memobj.settings
        basic = RadioSettingGroup("basic", "Basic Settings")
        keys = RadioSettingGroup("keys", "Side Keys")
        dtmf = RadioSettingGroup("dtmf", "PTT ID")
        top = RadioSettings(basic, keys, dtmf)

        rs = RadioSetting("squelch", "Squelch level",
                          RadioSettingValueInteger(
                              0, 9, int(_settings.squelch)))
        rs.set_doc('Signal strength needed to open the speaker. Higher '
                   'levels block weak signals and noise; 0 leaves the '
                   'squelch open.')
        basic.append(rs)

        rs = RadioSetting("tot", "Time-out timer",
                          RadioSettingValueList(
                              TIMEOUTTIMER_LIST,
                              current_index=int(_settings.tot)))
        rs.set_doc('Limits how long one transmission can last. When the '
                   'time runs out the radio stops transmitting until PTT '
                   'is released.')
        basic.append(rs)

        rs = RadioSetting("vox", "VOX level",
                          RadioSettingValueList(
                              ZA758_VOX_LIST,
                              current_index=int(_settings.vox)))
        rs.set_doc('Voice-operated transmit. 9 is the most sensitive and '
                   '1 needs the loudest voice to start transmitting.')
        basic.append(rs)

        rs = RadioSetting("voxdelay", "VOX delay",
                          RadioSettingValueList(
                              ZA758_VOXDELAY_LIST,
                              current_index=int(_settings.voxdelay)))
        rs.set_doc('How long the radio keeps transmitting after you stop '
                   'speaking in VOX mode.')
        basic.append(rs)

        rs = RadioSetting("voice", "Voice announcement",
                          RadioSettingValueList(
                              ZA758_VOICE_LIST,
                              current_index=int(_settings.voice)))
        rs.set_doc('Announces the channel number and battery level out '
                   'loud in the chosen language.')
        basic.append(rs)

        rs = RadioSetting("beep", "Beep tone",
                          RadioSettingValueBoolean(_settings.beep))
        rs.set_doc('Sounds a beep when keys are pressed.')
        basic.append(rs)

        rs = RadioSetting("batterysaver", "Battery saver",
                          RadioSettingValueBoolean(_settings.batterysaver))
        rs.set_doc('Periodically turns the receiver off while the channel '
                   'is quiet to extend battery life.')
        basic.append(rs)

        rs = RadioSetting("scanmode", "Scan mode",
                          RadioSettingValueList(
                              self.SCANMODE_LIST,
                              current_index=_settings.scanmode))
        rs.set_doc('Carrier resumes scanning when the signal stops; Time '
                   'resumes after a few seconds even if it continues.')
        basic.append(rs)

        rs = RadioSetting("priority", "Priority channel",
                          RadioSettingValueMap(
                              [("Off", 0xFF)] +
                              [("%i" % (x + 1), x) for x in range(16)],
                              int(_settings.priority)))
        rs.set_doc('Channel that is checked more often while scanning.')
        basic.append(rs)

        short_keys = [(name, i) for i, name in enumerate(ZA758_SIDEKEY_LIST)
                      if i not in ZA758_SHORTPRESS_EXCLUDE]
        long_keys = [(name, i) for i, name in enumerate(ZA758_SIDEKEY_LIST)]
        for name, label, options in (
                ("sk1short", "Side key 1 (short press)", short_keys),
                ("sk1long", "Side key 1 (long press)", long_keys),
                ("sk2short", "Side key 2 (short press)", short_keys),
                ("sk2long", "Side key 2 (long press)", long_keys)):
            rs = RadioSetting(name, label,
                              RadioSettingValueMap(
                                  options, int(getattr(_settings, name))))
            rs.set_doc('Function of the side key.')
            keys.append(rs)

        rs = RadioSetting("pttid", "PTT ID",
                          RadioSettingValueList(
                              ZA758_PTTID_LIST,
                              current_index=_settings.pttid))
        rs.set_doc('When to send the DTMF ID codes on channels that have '
                   'PTT ID enabled.')
        dtmf.append(rs)

        def apply_code(setting, obj, name):
            # The code is shown only up to its first non-digit byte, so
            # leave it alone unless it was edited
            if not setting.changed():
                return
            value = str(setting.value).strip()
            code = [ZA758_DTMF_CHARS.index(c) for c in value]
            setattr(obj, name, code + [0xFF] * (15 - len(code)))

        for name, label in (("bot_code", "Begin of TX code"),
                            ("eot_code", "End of TX code")):
            rs = RadioSetting(name, label,
                              RadioSettingValueString(
                                  0, 15,
                                  self._get_dtmf_code(
                                      getattr(self._memobj, name)),
                                  False, ZA758_DTMF_CHARS))
            rs.set_doc('DTMF digits (0-9, A-D) sent as this radio\'s ID.')
            rs.set_apply_callback(apply_code, self._memobj, name)
            dtmf.append(rs)

        return top
