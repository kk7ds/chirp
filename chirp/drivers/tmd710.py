# Copyright 2011 Dan Smith <dsmith@danplanet.com>
# --        2019 Rick DeWitt <aa0rd@yahoo.com>
# -- Implementing Kenwood TM-D710G as MCP Clone Mode for Python 2.7
# -- Thanks to Herm Halbach, W7HRM, for the 710 model testing.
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

import time
import struct
import logging
from chirp import chirp_common, directory, memmap
from chirp import bitwise, errors, util
from chirp.settings import RadioSettingGroup, RadioSetting, \
    RadioSettingValueBoolean, RadioSettingValueList, \
    RadioSettingValueString, RadioSettingValueInteger, \
    RadioSettingValueFloat, RadioSettings, RadioSettingSubGroup
from chirp.drivers import kenwood_live

LOG = logging.getLogger(__name__)

BAUD = 0
STIMEOUT = 0.2
D710_FILE_HEADER = (
    b'MCP-2A' + (b'\xFF' * 2) +
    b'V3.20' + (b'\xFF' * 3) +
    b'TM-D710' + (b'\xFF' * 9) +
    b'1' + (b'\xFF' * 15) +
    (b'\xFF' * (5 * 16)) +
    b'KK11' + (b'\xFF' * 12) +
    (b'\xFF' * (7 * 16)))
D710_FILE_DATA_SIZE = 0x10000
D710G_FILE_HEADER = (
    b'MCP-6A' + (b'\xFF' * 2) +
    b'V1.03' + (b'\xFF' * 3) +
    b'TM-D710G' + (b'\xFF' * 8) +
    b'1' + (b'\xFF' * 15) +
    (b'\xFF' * (5 * 16)) +
    b'KK11' + (b'\xFF' * 12) +
    (b'\xFF' * (7 * 16)))
D710G_FILE_DATA_SIZE = 0x17D00
TERM = b'\x0d'         # Cmd write terminator (CR)
ACK = b'\x06'           # Data write acknowledge char
W8S = 0.001      # short wait, secs
W8L = 0.1       # long wait
MHZ = 1000000.  # Frequencies are stored in Hz
TMD710_DUPLEX = ["", "+", "-", "", "split"]
TMD710_SKIP = ["", "S"]
TMD710_MODES = ["FM", "NFM", "AM"]
TMD710_BANDS = [(118000000, 135995000),
                (136000000, 199995000),
                (200000000, 299995000),
                (300000000, 399995000),
                (400000000, 523995000),
                (800000000, 1299995000)]
# Transmit capable bands (2m and 70cm only)
# Transmit capable ranges (136-174 and 400-470 MHz)
TMD710_TX_BANDS = [(136000000, 174000000),
                   (400000000, 470000000)]
TMD710_STEPS = [5.0, 6.25, 8.33, 10.0, 12.5, 15.0, 20.0, 25.0,
                30.0, 50.0, 100.0]
TMD710_TONE_MODES = ["", "Tone", "TSQL", "DTCS", "Cross"]
TMD710_CROSS = ["Tone->Tone", "Tone->DTCS", "DTCS->Tone"]
TMD710_DTSC = list(chirp_common.DTCS_CODES)
TMD710_TONES = list(chirp_common.TONES)
TMD710_TONES.remove(159.8)
TMD710_TONES.remove(165.5)
TMD710_TONES.remove(171.3)
TMD710_TONES.remove(177.3)
TMD710_TONES.remove(183.5)
TMD710_TONES.remove(189.9)
TMD710_TONES.remove(196.6)
TMD710_TONES.remove(199.5)
TMD710_CHARS = chirp_common.CHARSET_ASCII
TMD710_CHARS += chr(34)     # "


def _command(ser, cmd, rsplen, w8t=0.01):
    """Send cmd to radio via ser port
    cmd is output string with possible terminator
    rsplen is expected response char count, NOT incl prefix and term
    If rsplen = 0 then do not0 read after write """
    ser.write(cmd)
    time.sleep(w8t)
    result = b""
    if rsplen > 0:  # read response
        result = ser.read(rsplen)
    return result


def _text_command(ser, cmd):
    """Send a text command line and read one line in response"""
    # Prefix with a \r in case there was junk on the line before us,
    # like due to a baud rate change
    ser.write(b'\r' + cmd.encode() + b'\r')
    buf = b''
    saw_error = False
    while not buf.endswith(b'\r') and len(buf) < 256:
        char = ser.read(1)
        if not char:
            # Timeout before we got to the end of a line.
            # If we previously saw and ignored an error,
            # proxy that now instead of indicating no
            # valid response.
            if saw_error:
                return '?'
            raise errors.RadioError('Timeout reading command response')
        buf += char
        if b'?\r' in buf:
            # we will get a ?\r from the radio in response to the
            # initial flushing \r (possibly with junk before it),
            # so when we see that, split it out and keep going.
            # If we never get anything else we will proxy the ?
            # because we set saw_error=True here to distinguish
            # between zero respoonse and the actual timeout after
            # this.
            saw_error = True
            _, buf = buf.split(b'\r')
    return buf.strip().decode('ascii', errors='replace')


def _ident(ser):
    # Try the default baud rate, followed by the most likely
    # alternative (the highest speed), followed by the other
    # potential rates.
    for baud in (9600, 57600, 19200, 38400):
        ser.reset_input_buffer()
        LOG.debug('Trying %i baud', baud)
        ser.log('Switching to baud %i' % baud)
        ser.baudrate = baud
        try:
            return _text_command(ser, 'ID')
        except errors.RadioError:
            pass
    raise errors.RadioNoResponse('No response from radio')


def _connect_radio(radio, pre_ident):
    """Determine baud rate and verify radio on-line"""
    if not pre_ident:
        # On upload, no detection happens so ident the radio here.
        status = chirp_common.Status()
        status.msg = 'Probing baud rate of radio'
        _update_status(radio, status)
        ident = _ident(radio.pipe)
        xid = "ID TM-D710" + radio.SHORT
        if not ident.startswith('ID '):
            LOG.warning('Unexpected response format: %r', ident)
            raise errors.RadioError('Unexpected response from radio')
        if ident != xid:
            raise errors.RadioError(
                'Incorrect model ID (got %s, expected %s)' % (
                    ident, xid))
    radio.pipe.timeout = 1


def _update_status(self, status, step=1):
    """ Increment status bar """
    status.cur += step
    self.status_fn(status)


def _val_list(setting, opts, obj, atrb, fix=0, ndx=-1):
    """Callback:from ValueList. Set the integer index.
    This function is here to be available to get_mem and get_set
    fix is optional additive offset to the list index
    ndx is optional obj[ndx] array index """
    value = opts.index(str(setting.value))
    value += fix
    if ndx >= 0:    # indexed obj
        setattr(obj[ndx], atrb, value)
    else:
        setattr(obj, atrb, value)


def _adjraw(setting, obj, atrb, fix=0):
    """Callback: add fix to an integer setting value"""
    value = int(str(setting.value)) + int(fix)
    if value < 0:
        value = 0
    setattr(obj, atrb, value)


def _char_to_str(chrx):
    """Remove 0xff padding from a char array"""
    return ''.join(chr(int(sx)) for sx in chrx if 31 < int(sx) < 127)


def _mhz_val(setting, obj, atrb, ndx=-1):
    """Callback: set a raw frequency from a MHz setting"""
    value = int(float(str(setting.value)) * MHZ)
    if ndx < 0:
        setattr(obj, atrb, value)
    else:
        setattr(obj[ndx], atrb, value)


def _pad_str(setting, lenstr, padchr, obj, atrb, ndx=-1):
    """Callback: pad a string to lenstr with padchr"""
    str1 = str(setting.value).strip()
    str2 = str1.ljust(lenstr, padchr)
    if ndx < 0:
        setattr(obj, atrb, str2)
    else:
        setattr(obj[ndx], atrb, str2)


def _pswd_vfy(setting, obj, atrb):
    """Callback: verify the password is 1-6 numerals 1-5"""
    str1 = str(setting.value).strip()   # initial
    str2 = ''.join(filter(lambda c: c in '12345', str1))  # valid chars
    if str1 != str2:
        # Two lines due to python 73 char limit
        raise errors.RadioError("Bad characters in Password")
    str2 = str1.ljust(6, chr(255))      # pad to 6 with ff's
    setattr(obj, atrb, str2)


@directory.register
class KenwoodTMx710Radio(chirp_common.CloneModeRadio):
    """ Base class for TMD-710 """
    VENDOR = "Kenwood"
    MODEL = "TM-D710"
    SHORT = "X"       # Short model ID code

    # Optional support for the Kenwood MCP file formats
    MCP_FILE_EXTENSION = None
    MCP_FILE_HEADER = None
    MCP_FILE_HEADER_SIZE = 0x100
    MCP_FILE_DATA_SIZE = 0
    MCP_FILE_SIGNATURES = ()

    _upper = 999         # Number of normal chans

    # Put Special memory channels after normal ones
    SPECIAL_MEMORIES = {"Scan-0Lo": 1000, "Scan-0Hi": 1001,
                        "Scan-1Lo": 1002, "Scan-1Hi": 1003,
                        "Scan-2Lo": 1004, "Scan-2Hi": 1005,
                        "Scan-3Lo": 1006, "Scan-3Hi": 1007,
                        "Scan-4Lo": 1008, "Scan-4Hi": 1009,
                        "Scan-5Lo": 1010, "Scan-5Hi": 1011,
                        "Scan-6Lo": 1012, "Scan-6Hi": 1013,
                        "Scan-7Lo": 1014, "Scan-7Hi": 1015,
                        "Scan-8Lo": 1016, "Scan-8Hi": 1017,
                        "Scan-9Lo": 1018, "Scan-9Hi": 1019,
                        "WX-1": 1020, "WX-2": 1021,
                        "WX-3": 1022, "WX-4": 1023,
                        "WX-5": 1024, "WX-6": 1025,
                        "WX-7": 1026, "WX-8": 1027,
                        "WX-9": 1028, "WX-10": 1029,
                        "Call C0": 1030, "Call C1": 1031
                        }
    # _REV dict is used to retrieve name given number
    SPECIAL_MEMORIES_REV = dict(zip(SPECIAL_MEMORIES.values(),
                                    SPECIAL_MEMORIES.keys()))

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.can_odd_split = True
        rf.has_dtcs = True
        rf.has_dtcs_polarity = False
        if self.SHORT == "G":             # NOT for D710
            rf.has_rx_dtcs = True       # Enable DTCS Rx Code column
            rf.has_cross = True
            rf.valid_cross_modes = TMD710_CROSS
        rf.has_bank = False
        rf.has_settings = True
        rf.has_ctone = True
        rf.has_mode = True
        rf.has_comment = False
        rf.valid_tmodes = TMD710_TONE_MODES
        rf.valid_modes = TMD710_MODES
        rf.valid_duplexes = TMD710_DUPLEX
        rf.valid_tuning_steps = TMD710_STEPS
        rf.valid_tones = TMD710_TONES
        rf.valid_dtcs_codes = TMD710_DTSC
        # Supports upper and lower case text
        rf.valid_characters = TMD710_CHARS
        rf.valid_name_length = 8
        rf.valid_skips = TMD710_SKIP
        rf.valid_bands = TMD710_BANDS
        rf.memory_bounds = (0, 999)        # including special chans 1000-1029
        rf.valid_special_chans = sorted(self.SPECIAL_MEMORIES.keys())
        return rf

    @classmethod
    def get_prompts(cls):
        rp = chirp_common.RadioPrompts()
        rp.pre_download = _(
            "Connect your interface cable to the PC Port on the\n"
            "back of the 'TX/RX' unit. NOT the Com Port on the head.\n")
        rp.pre_upload = _(
            "Connect your interface cable to the PC Port on the\n"
            "back of the 'TX/RX' unit. NOT the Com Port on the head.\n")
        return rp

    @classmethod
    def detect_from_serial(cls, pipe):
        ident = _ident(pipe)
        pipe.timeout = 1
        for rclass in cls.detected_models():
            xid = "ID TM-D710" + rclass.SHORT
            if ident == xid:
                return rclass
        if ident:
            LOG.error('Radio responded as %s', ident)
            raise errors.RadioError('Unsupported model %s' % ident)
        else:
            raise errors.RadioNoResponse('Unable to detect model')

    def sync_in(self):
        """Download from radio"""
        try:
            _connect_radio(self, True)
            data = bytes(self._read_mem())
        except errors.RadioError:
            # Pass through any real errors we raise
            raise
        except Exception:
            # If anything unexpected happens, make sure we raise
            # a RadioError and log the problem
            LOG.exception('Unexpected error during download')
            raise errors.RadioError('Unexpected error communicating '
                                    'with the radio')
        finally:
            try:
                resp = _command(self.pipe, b"E", 0, W8S)
            except Exception:
                pass

        self._mmap = memmap.MemoryMapBytes(data)
        self.process_mmap()

    def sync_out(self):
        """Upload to radio"""
        try:
            _connect_radio(self, False)
            self._write_mem()
        except errors.RadioError:
            raise
        except Exception:
            # If anything unexpected happens, make sure we raise
            # a RadioError and log the problem
            LOG.exception('Unexpected error during upload')
            raise errors.RadioError('Unexpected error communicating '
                                    'with the radio')
        finally:
            try:
                resp = _command(self.pipe, b"E", 0, W8S)
            except Exception:
                pass

    def process_mmap(self):
        """Process the mem map into the mem object"""
        self._memobj = bitwise.parse(self.MEM_FORMAT, self._mmap)

    def _mcp_data_to_image(self, data):
        """Convert OEM MCP file data into an internal memory image"""
        raise NotImplementedError

    def _mcp_image_to_data(self, image):
        """Convert an internal memory image into OEM MCP file data"""
        raise NotImplementedError

    def load_mmap(self, filename):
        """Load a CHIRP image or a Kenwood MCP file"""
        if not (self.MCP_FILE_EXTENSION and
                filename.lower().endswith(self.MCP_FILE_EXTENSION)):
            return super().load_mmap(filename)

        with open(filename, 'rb') as fileobj:
            filedata = fileobj.read()
        if not self.match_model(filedata, filename):
            raise errors.RadioError('Not a valid %s MCP image' % self.MODEL)
        data = filedata[self.MCP_FILE_HEADER_SIZE:]
        if len(data) < self.MCP_FILE_DATA_SIZE:
            raise errors.RadioError(
                '%s image is too short: got 0x%X bytes, expected at least '
                '0x%X' % (self.MODEL, len(data), self.MCP_FILE_DATA_SIZE))
        self._mcp_file_header = filedata[:self.MCP_FILE_HEADER_SIZE]
        self._mcp_file_data = data
        self._mmap = memmap.MemoryMapBytes(self._mcp_data_to_image(data))
        LOG.info('Loaded MCP %s file with header 0x%X bytes',
                 self.MCP_FILE_EXTENSION, self.MCP_FILE_HEADER_SIZE)
        self.process_mmap()

    def save_mmap(self, filename):
        """Save a CHIRP image or a Kenwood MCP file"""
        if not (self.MCP_FILE_EXTENSION and
                filename.lower().endswith(self.MCP_FILE_EXTENSION)):
            return super().save_mmap(filename)

        header = getattr(self, '_mcp_file_header', None)
        if header is None:
            header = self.MCP_FILE_HEADER
        if header is None or len(header) != self.MCP_FILE_HEADER_SIZE:
            raise errors.RadioError(
                'Cannot save %s without a valid MCP file header' %
                self.MODEL)

        data = self._mcp_image_to_data(self._mmap.get_packed())
        with open(filename, 'wb') as fileobj:
            fileobj.write(header)
            fileobj.write(data)
        LOG.info('Wrote MCP %s file', self.MCP_FILE_EXTENSION)

    def get_memory(self, number):
        """Convert raw channel data (_mem) into UI columns (mem)"""
        mem = chirp_common.Memory()
        # If called from 'Properties', spcl chans number is integer
        propflg = False
        if isinstance(number, int):
            if number > 999:
                propflg = True
        if isinstance(number, str) or propflg:
            if propflg:
                mem.number = number
                mem.name = self.SPECIAL_MEMORIES_REV[number]
                mem.extd_number = mem.name
            else:
                mem.name = number   # Spcl chns 1st var
                mem.number = self.SPECIAL_MEMORIES[number]
                mem.extd_number = number    # Uses name as LOC
                mem.immutable = ["name"]
            if mem.number < 1030:       # Scan edges, WX
                _mem = self._memobj.ch_mem[mem.number]
                _map = self._memobj.chmap[mem.number]
            else:                       # Call chans
                _mem = self._memobj.call[mem.number - 1030]
        else:       # Normal mem chans
            _mem = self._memobj.ch_mem[number]
            _nam = self._memobj.ch_nam[number]
            _map = self._memobj.chmap[number]
            mem.number = number
            mnx = ""
            for char in _nam.name:
                if int(char) < 127:
                    mnx += chr(int(char))
            mem.name = mnx.rstrip()
        if _mem.rxfreq == 0x0ffffffff or _mem.rxfreq == 0:
            mem.empty = True
            return mem
        mem.empty = False
        if mem.number < 1030 and _map.skip != 0x0ff:      # empty
            mem.skip = TMD710_SKIP[_map.skip]
        mem.freq = int(_mem.rxfreq)
        mem.duplex = TMD710_DUPLEX[_mem.duplex]
        mem.offset = int(_mem.offset)
        # Duplex = 4 (split); offset contains the TX freq
        mem.mode = TMD710_MODES[_mem.mode]
        # _mem.tmode is 4-bit pattern, not number
        mx = 0      # No tone
        mem.cross_mode = TMD710_CROSS[0]
        mem.rx_dtcs = TMD710_DTSC[_mem.dtcs]
        mem.dtcs = TMD710_DTSC[_mem.dtcs]
        if self.SHORT == "G":
            if _mem.tmode & 8:     # Tone
                mx = 1
            if _mem.tmode & 4:     # Tsql
                mx = 2
            if _mem.tmode & 2:     # Dtcs
                mx = 3
            if _mem.tmode & 1:     # Cross
                mx = 4
                if _mem.cross == 1:     # Tone->DTCS
                    mem.cross_mode = TMD710_CROSS[1]
                if _mem.cross == 2:     # DTCS->Tone
                    mem.cross_mode = TMD710_CROSS[2]
        else:           # D710; may have bit 8 set
            if _mem.tmode & 4:     # Tone
                mx = 1
            if _mem.tmode & 2:     # Tsql
                mx = 2
            if _mem.tmode & 1:     # Dtcs
                mx = 3
                mem.dtcs = TMD710_DTSC[_mem.dtcs]
        mem.tmode = TMD710_TONE_MODES[mx]
        mem.ctone = TMD710_TONES[_mem.ctone]
        mem.rtone = TMD710_TONES[_mem.rtone]
        mem.tuning_step = TMD710_STEPS[_mem.tstep]

        return mem

    def set_memory(self, mem):
        """Convert UI column data (mem) into MEM_FORMAT memory (_mem)"""
        if mem.number > 999:      # Special chans
            if mem.number < 1030:        # Scan, Wx
                _mem = self._memobj.ch_mem[mem.number]
                _map = self._memobj.chmap[mem.number]
            else:                        # Call chans
                _mem = self._memobj.call[mem.number - 1030]
            _nam = None
        else:
            _mem = self._memobj.ch_mem[mem.number]
            _nam = self._memobj.ch_nam[mem.number]
            _map = self._memobj.chmap[mem.number]
            nx = len(mem.name)
            for ix in range(8):
                if ix < nx:
                    _nam.name[ix] = mem.name[ix]
                else:
                    _nam.name[ix] = chr(0x0ff)    # needs 8 chrs
        if mem.empty:
            _mem.rxfreq = 0x0ffffffff
            _mem.offset = 0x0ffffff
            _mem.duplex = 0x0f
            _mem.tstep = 0x0ff
            _mem.tmode = 0x0f
            _mem.mode = 0x0ff
            _mem.rtone = 0x0ff
            _mem.ctone = 0x0ff
            _mem.dtcs = 0x0ff
            _map.skip = 0x0ff
            _map.band = 0x0ff
            if _nam:
                for ix in range(8):
                    _nam.name[ix] = chr(0x0ff)
            return
        if _mem.rxfreq == 0x0ffffffff:    # New Channel needs defaults
            _mem.rxfreq = 144000000
            _map.band = 5
            _map.skip = 0
            _mem.mode = 0
            _mem.duplex = 0
            _mem.offset = 0
            _mem.rtone = 8
            _mem.ctone = 8
            _mem.dtcs = 0
            _mem.tstep = 0
            _mem.splitstep = 0
        # Now use the UI values entered so far
        _mem.rxfreq = mem.freq
        _mem.mode = TMD710_MODES.index(mem.mode)
        try:
            _tone = mem.rtone
            _mem.rtone = TMD710_TONES.index(mem.rtone)
            _tone = mem.ctone
            _mem.ctone = TMD710_TONES.index(mem.ctone)
        except ValueError:
            raise errors.UnsupportedToneError("This radio does not support " +
                                              "tone %.1fHz" % _tone)
        _mem.dtcs = TMD710_DTSC.index(mem.dtcs)
        _mem.tmode = 0      # None
        _mem.cross = 0
        if self.SHORT == "G":
            if mem.tmode == "Tone":
                _mem.tmode = 8
            if mem.tmode == "TSQL":
                _mem.tmode = 4
            if mem.tmode == "DTCS":
                _mem.tmode = 2
            if mem.tmode == "Cross":
                _mem.tmode = 1
                mx = TMD710_CROSS.index(mem.cross_mode)
                _mem.cross = 3          # t -t
                if mx == 1:
                    _mem.cross = 1      # t-d
                    _mem.dtcs = TMD710_DTSC.index(mem.rx_dtcs)
                if mx == 2:
                    _mem.cross = 2      # d-t
                    _mem.dtcs = TMD710_DTSC.index(mem.dtcs)
        else:
            _mem.tmode = 0x80       # None
            if mem.tmode == "Tone":
                _mem.tmode = 0x0c
            if mem.tmode == "TSQL":
                _mem.tmode = 0x0a
            if mem.tmode == "DTCS":
                _mem.tmode = 0x09
        _mem.duplex = TMD710_DUPLEX.index(mem.duplex)
        _mem.offset = mem.offset
        if mem.duplex == "split":
            # The radio derives the split TX step from the TX frequency
            try:
                step = chirp_common.required_step(mem.offset, TMD710_STEPS)
            except errors.InvalidDataError:
                step = TMD710_STEPS[0]
            _mem.splitstep = TMD710_STEPS.index(step)
        _mem.tstep = TMD710_STEPS.index(mem.tuning_step)
        # Set _map.band for this bank. Not Calls!
        if mem.number < 1030:
            _map.band = 5
            val = mem.freq
            for mx in range(6):     # Band codes are 0, 5, 6, 7, 8, 9
                if val >= TMD710_BANDS[mx][0] and \
                        val <= TMD710_BANDS[mx][1]:
                    _map.band = mx
                    if mx > 0:
                        _map.band = mx + 4
            _map.skip = TMD710_SKIP.index(mem.skip)
        for ext in mem.extra:
            setattr(_mem, ext.get_name(), ext.value)

    def validate_memory(self, mem):
        """Warn about split transmit frequencies the radio cannot use"""
        msgs = super().validate_memory(mem)
        if mem.empty or mem.duplex != "split":
            return msgs
        tx = mem.offset
        if not any(low <= tx <= high
                   for low, high in self.get_features().valid_bands):
            msgs.append(chirp_common.ValidationWarning(
                _("Transmit frequency %s is outside the range of this "
                  "radio") % chirp_common.format_freq(tx)))
            return msgs
        if not any(low <= tx <= high for low, high in TMD710_TX_BANDS):
            msgs.append(chirp_common.ValidationWarning(
                _("Transmit frequency %s is outside the transmit range of "
                  "this radio") % chirp_common.format_freq(tx)))
        try:
            chirp_common.required_step(tx, TMD710_STEPS)
        except errors.InvalidDataError:
            msgs.append(chirp_common.ValidationWarning(
                _("Transmit frequency %s cannot be reached with this radio's "
                  "tuning steps") % chirp_common.format_freq(tx)))
        return msgs

    def get_settings(self):
        """Translate the MEM_FORMAT structs into settings in the UI"""
        # Settings stored outside of the pmg array are not part of a PM
        _blk1 = self._memobj.block1
        _blk1a = self._memobj.block1a
        _dtmc = self._memobj.dtmc
        _dtmn = self._memobj.dtmn
        _com = self._memobj.mcpcom
        _skyc = self._memobj.skycmd
        basic = RadioSettingGroup("basic", "Basic")
        pms = RadioSettingGroup("pms", "PMs")
        rptr = RadioSettingGroup("rptr", "Repeater")
        dtmf = RadioSettingGroup("dtmf", "DTMF Memories")
        skyk = RadioSettingGroup("skyk", "Sky Command")
        group = RadioSettings(basic, pms, rptr, dtmf, skyk)

        # ===== BASIC GROUP =====
        rx = RadioSettingValueString(0, 32, _char_to_str(_com.comnt))
        sx = "Comment"
        rset = RadioSetting("mcpcom.comnt", sx, rx)
        basic.append(rset)

        rx = RadioSettingValueInteger(0, 5, _blk1.pmrecall)
        sx = "Current PM Select"
        rset = RadioSetting("block1.pmrecall", sx, rx)
        basic.append(rset)

        rx = RadioSettingValueBoolean(bool(_blk1.pwdon))
        sx = "Password"
        rset = RadioSetting("block1.pwdon", sx, rx)
        basic.append(rset)

        sx = _char_to_str(_blk1.pswd).strip()
        rx = RadioSettingValueString(0, 6, sx)
        # rx.set_charset("12345")   # Keeps finding `'
        sx = "-   Password (numerals 1-5)"
        rset = RadioSetting("block1.pswd", sx, rx)
        rset.set_apply_callback(_pswd_vfy, _blk1, "pswd")
        basic.append(rset)

        opts = ["9600", "19200", "38400", "57600"]
        rx = RadioSettingValueList(opts, current_index=_blk1.pcbaud)
        sx = "PC port baud rate"
        rset = RadioSetting("block1.pcbaud", sx, rx)
        rset.set_apply_callback(_val_list, opts, _blk1, "pcbaud")
        basic.append(rset)

        rx = RadioSettingValueBoolean(bool(_blk1.m10mz))
        sx = "10 MHz mode"
        rset = RadioSetting("block1.m10mz", sx, rx)
        basic.append(rset)

        rx = RadioSettingValueBoolean(bool(_blk1.ansbck))
        sx = "Remote control answerback"
        rset = RadioSetting("block1.ansbck", sx, rx)
        basic.append(rset)

        opts = ["High", "Medium", "Low"]
        rx = RadioSettingValueList(opts, current_index=_blk1.micsens)
        sx = "Microphone sensitivity (gain)"
        rset = RadioSetting("block1.micsens", sx, rx)
        rset.set_apply_callback(_val_list, opts, _blk1, "micsens")
        basic.append(rset)

        rx = RadioSettingValueBoolean(bool(_blk1.dspmemch))
        sx = "Display memory channel number"
        rset = RadioSetting("block1.dspmemch", sx, rx)
        basic.append(rset)

        if self.SHORT == "G":         # TMD-710G
            _bmp = self._memobj.bitmap
            rx = RadioSettingValueBoolean(bool(_bmp.bmpon))
            sx = "Custom display bitmap"
            rset = RadioSetting("bitmap.bmpon", sx, rx)
            basic.append(rset)

            rx = RadioSettingValueString(0, 64, _char_to_str(_bmp.bmpfyl))
            rx.set_mutable(False)
            sx = "-   Custom bitmap filename"
            rset = RadioSetting("bitmap.bmpfyl", sx, rx)
            rset.set_doc("Read-only: To modify, use MCP-6 s/w")
            basic.append(rset)

        # ===== REPEATER GROUP =====
        opts = ["Cross Band", "TX:A-Band / RX:B-Band", "RX:A-Band / TX:B-Band"]
        rx = RadioSettingValueList(opts, current_index=_blk1.rptrmode)
        sx = "Repeater Mode"
        rset = RadioSetting("block1.rptrmode", sx, rx)
        rset.set_apply_callback(_val_list, opts, _blk1, "rptrmode")
        rptr.append(rset)

        opts = ["Off", "Morse", "Voice"]
        rx = RadioSettingValueList(opts, current_index=_blk1.rptridx)
        sx = "Repeater ID transmit"
        rset = RadioSetting("block1.rptridx", sx, rx)
        rset.set_apply_callback(_val_list, opts, _blk1, "rptridx")
        rptr.append(rset)

        rx = RadioSettingValueString(0, 12, _char_to_str(_blk1a.rptrid))
        sx = "Repeater ID"
        rset = RadioSetting("block1a.rptrid", sx, rx)
        rptr.append(rset)

        rx = RadioSettingValueBoolean(bool(_blk1.rptrhold))
        sx = "Repeater transmit hold"
        rset = RadioSetting("block1.rptrhold", sx, rx)
        rptr.append(rset)

        # ===== DTMF MEMORIES GROUP =====
        for mx in range(0, 10):
            contact = RadioSettingSubGroup("dtmf%i" % mx, "DTMF %i" % mx)
            dtmf.append(contact)

            csx = _char_to_str(_dtmn[mx].id).strip()
            rx = RadioSettingValueString(0, 8, csx)
            sx = "Name (8 chars)"
            rset = RadioSetting("dtmn.id/%d" % mx, sx, rx)
            rset.set_apply_callback(_pad_str, 8, chr(255), _dtmn, "id", mx)
            contact.append(rset)

            csx = _char_to_str(_dtmc[mx].code).strip()
            rx = RadioSettingValueString(0, 16, csx)
            sx = "Code (16 chars)"
            rset = RadioSetting("dtmc.code/%d" % mx, sx, rx)
            rset.set_apply_callback(_pad_str, 16, chr(255), _dtmc, "code", mx)
            contact.append(rset)

        # ===== Sky command Group =============
        rx = RadioSettingValueString(0, 10, _char_to_str(_skyc.cmdr))
        sx = "Commander call sign"
        rset = RadioSetting("skycmd.cmdr", sx, rx)
        rset.set_apply_callback(_pad_str, 10, chr(0), _skyc, "cmdr")
        skyk.append(rset)

        rx = RadioSettingValueString(0, 10, _char_to_str(_skyc.tptr))
        sx = "Transporter call sign"
        rset = RadioSetting("skycmd.tptr", sx, rx)
        rset.set_apply_callback(_pad_str, 10, chr(0), _skyc, "tptr")
        skyk.append(rset)

        opts = []
        for val in TMD710_TONES:
            opts.append(str(val))
        rx = RadioSettingValueList(opts, current_index=_skyc.skytone)
        sx = "Tone frequency"
        rset = RadioSetting("skycmd.skytone", sx, rx)
        rset.set_apply_callback(_val_list, opts, _skyc, "skytone")
        skyk.append(rset)

        # ===== PM GROUPS =====
        """ These 6 blocks of 512 bytes are complete copies of each other """
        _pmn = self._memobj.pm_name
        for ix in range(6):
            if ix:
                pmg = RadioSettingGroup("pm%i" % ix, "PM%i" % ix)
            else:
                pmg = RadioSettingGroup("pm%i" % ix, "PM0 (PM Off)")
            pms.append(pmg)

            if ix:          # Only PM1-5 have a stored name
                nx = ix - 1          # Names are [0-4]
                rx = RadioSettingValueString(
                    0, 16, _char_to_str(_pmn[nx].pmname).strip())
                sx = "Name"
                rset = RadioSetting("pm_name/%i.pmname" % nx, sx, rx)
                rset.set_apply_callback(_pad_str, 16, chr(0xff), _pmn,
                                        "pmname", nx)
                pmg.append(rset)

            self._pm_settings(pmg, ix)
        return group       # END get_settings()

    def _pm_settings(self, pmg, ix):
        """Add the settings of PM profile *ix* to its settings group"""
        _pm = self._memobj.pmg[ix]
        pre = "pmg/%i." % ix

        # ===== DISPLAY GROUP =====
        disp = RadioSettingSubGroup("disp%i" % ix, "Display")
        pmg.append(disp)

        rx = RadioSettingValueString(0, 8, _char_to_str(_pm.pwron).strip())
        sx = "Power-On message"
        rset = RadioSetting(pre + "pwron", sx, rx)
        rset.set_apply_callback(_pad_str, 8, chr(0xff), _pm, "pwron")
        disp.append(rset)

        opts = ["VFO", "Mem Recall"]
        rx = RadioSettingValueList(opts, current_index=_pm.a_mr)
        sx = "A: Left Side VFO/MR"
        rset = RadioSetting(pre + "a_mr", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "a_mr")
        disp.append(rset)

        rx = RadioSettingValueInteger(0, 999, _pm.a_chn)
        sx = "A: Left Side MR Channel"
        rset = RadioSetting(pre + "a_chn", sx, rx)
        disp.append(rset)

        rx = RadioSettingValueList(opts, current_index=_pm.b_mr)
        sx = "B: Right Side VFO/MR"
        rset = RadioSetting(pre + "b_mr", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "b_mr")
        disp.append(rset)

        rx = RadioSettingValueInteger(0, 999, _pm.b_chn)
        sx = "B: Right Side MR Channel"
        rset = RadioSetting(pre + "b_chn", sx, rx)
        disp.append(rset)

        rx = RadioSettingValueInteger(0, 8, _pm.bright)
        sx = "Brightness level"
        rset = RadioSetting(pre + "bright", sx, rx)
        disp.append(rset)

        opts = ["Amber", "Green"]
        rx = RadioSettingValueList(opts, current_index=_pm.bkltclr)
        sx = "Backlight color"
        rset = RadioSetting(pre + "bkltclr", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "bkltclr")
        disp.append(rset)

        rx = RadioSettingValueInteger(1, 16, int(_pm.bkltcont) + 1)
        sx = "Contrast level"
        rset = RadioSetting(pre + "bkltcont", sx, rx)
        rset.set_apply_callback(_adjraw, _pm, "bkltcont", -1)
        disp.append(rset)

        opts = ["Positive", "Negative"]
        rx = RadioSettingValueList(opts, current_index=_pm.dsprev)
        sx = "Color mode"
        rset = RadioSetting(pre + "dsprev", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "dsprev")
        disp.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.autobri))
        sx = "Auto brightness"
        rset = RadioSetting(pre + "autobri", sx, rx)
        disp.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.dispbar))
        sx = "Display partition bar"
        rset = RadioSetting(pre + "dispbar", sx, rx)
        disp.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.single))
        sx = "Single band display"
        rset = RadioSetting(pre + "single", sx, rx)
        disp.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.autopm))
        sx = "Auto PM Store"
        rset = RadioSetting(pre + "autopm", sx, rx)
        disp.append(rset)

        # ===== AUDIO GROUP =====
        aud = RadioSettingSubGroup("aud%i" % ix, "Audio")
        pmg.append(aud)

        rx = RadioSettingValueBoolean(bool(_pm.beepon))
        sx = "Beep On"
        rset = RadioSetting(pre + "beepon", sx, rx)
        aud.append(rset)

        rx = RadioSettingValueInteger(1, 7, int(_pm.beepvol) + 1)
        sx = "Beep volume (1 - 7)"
        rset = RadioSetting(pre + "beepvol", sx, rx)
        rset.set_apply_callback(_adjraw, _pm, "beepvol", -1)
        aud.append(rset)

        opts = ["Mode1", "Mode2"]
        rx = RadioSettingValueList(opts, current_index=_pm.extspkr)
        sx = "External Speaker"
        rset = RadioSetting(pre + "extspkr", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "extspkr")
        aud.append(rset)

        vgs = RadioSettingGroup("vgs%i" % ix, "VGS Plugin")
        pmg.append(vgs)

        rx = RadioSettingValueBoolean(bool(_pm.pbkrpt))
        sx = "Playback repeat"
        rset = RadioSetting(pre + "pbkrpt", sx, rx)
        vgs.append(rset)

        rx = RadioSettingValueInteger(0, 60, _pm.pbkint)
        sx = "Playback repeat interval (0 - 60 secs)"
        rset = RadioSetting(pre + "pbkint", sx, rx)
        vgs.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.cntrec))
        sx = "Continuous recording"
        rset = RadioSetting(pre + "cntrec", sx, rx)
        vgs.append(rset)

        opts = ["Off", "Auto", "Manual"]
        rx = RadioSettingValueList(opts, current_index=_pm.ance)
        sx = "Announce mode"
        rset = RadioSetting(pre + "ance", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "ance")
        vgs.append(rset)

        opts = ["English", "Japanese"]
        rx = RadioSettingValueList(opts, current_index=_pm.lang)
        sx = "Announce language"
        rset = RadioSetting(pre + "lang", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "lang")
        vgs.append(rset)

        rx = RadioSettingValueInteger(1, 7, int(_pm.vcvol) + 1)
        sx = "Voice volume (1 - 7)"
        rset = RadioSetting(pre + "vcvol", sx, rx)
        rset.set_apply_callback(_adjraw, _pm, "vcvol", -1)
        vgs.append(rset)

        rx = RadioSettingValueInteger(0, 4, _pm.vcspd)
        sx = "Voice speed (0 - 4)"
        rset = RadioSetting(pre + "vcspd", sx, rx)
        vgs.append(rset)

        # ===== AUX GROUP =====
        aux = RadioSettingSubGroup("aux%i" % ix, "Aux")
        pmg.append(aux)

        opts = ["A-Band", "B-Band", "TX-A / RX-B", "RX-A / TX-B"]
        rx = RadioSettingValueList(opts, current_index=_pm.intband)
        sx = "Internal TNC band"
        rset = RadioSetting(pre + "intband", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "intband")
        aux.append(rset)

        opts = ["A-Band", "B-Band", "TX-A / RX-B", "RX-A / TX-B"]
        rx = RadioSettingValueList(opts, current_index=_pm.extband)
        sx = "External TNC band"
        rset = RadioSetting(pre + "extband", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "extband")
        aux.append(rset)

        opts = ["1200", "9600"]
        rx = RadioSettingValueList(opts, current_index=_pm.extbaud)
        sx = "External TNC baud"
        rset = RadioSetting(pre + "extbaud", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "extbaud")
        aux.append(rset)

        opts = ["Off", "BUSY", "SQL", "TX", "BUSY/TX", "SQL/TX"]
        rx = RadioSettingValueList(opts, current_index=_pm.sqcsrc)
        sx = "SQC output source"
        rset = RadioSetting(pre + "sqcsrc", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "sqcsrc")
        aux.append(rset)

        opts = ["Low", "High"]
        rx = RadioSettingValueList(opts, current_index=_pm.sqclogic)
        sx = "SQC logic"
        rset = RadioSetting(pre + "sqclogic", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "sqclogic")
        aux.append(rset)

        opts = ["Off", "30", "60", "90", "120", "180"]
        rx = RadioSettingValueList(opts, current_index=_pm.apo)
        sx = "APO: Auto Power Off (Mins)"
        rset = RadioSetting(pre + "apo", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "apo")
        aux.append(rset)

        scan = RadioSettingSubGroup("scan%i" % ix, "Scan")
        aux.append(scan)

        opts = ["Time Operate (TO)", "Carrier Operate (CO)", "Seek"]
        rx = RadioSettingValueList(opts, current_index=_pm.scnrsm)
        sx = "Resume mode"
        rset = RadioSetting(pre + "scnrsm", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "scnrsm")
        scan.append(rset)

        rx = RadioSettingValueInteger(1, 10, int(_pm.scntot) + 1)
        sx = "TO delay (Secs)"
        rset = RadioSetting(pre + "scntot", sx, rx)
        rset.set_apply_callback(_adjraw, _pm, "scntot", -1)
        scan.append(rset)

        rx = RadioSettingValueInteger(1, 10, int(_pm.scncot) + 1)
        sx = "CO delay (Secs)"
        rset = RadioSetting(pre + "scncot", sx, rx)
        rset.set_apply_callback(_adjraw, _pm, "scncot", -1)
        scan.append(rset)

        opts = ["Mode 1: 1ch", "Mode 2: 61ch", "Mode 3: 91ch",
                "Mode 4: 181ch"]
        rx = RadioSettingValueList(opts, current_index=_pm.vsmode)
        sx = "Visual scan"
        rset = RadioSetting(pre + "vsmode", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "vsmode")
        aux.append(rset)

        # ===== TX / RX Group =========
        txrx = RadioSettingSubGroup("txrx%i" % ix, "Transmit/Receive")
        pmg.append(txrx)

        opts = ["A: Left", "B: Right"]
        rx = RadioSettingValueList(opts, current_index=_pm.txband)
        sx = "TX Side (PTT)"
        rset = RadioSetting(pre + "txband", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "txband")
        txrx.append(rset)

        opts = ["High (50W)", "Medium (10W)", "Low (5W)"]
        rx = RadioSettingValueList(opts, current_index=_pm.a_pwr)
        sx = "A-Band transmit power"
        rset = RadioSetting(pre + "a_pwr", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "a_pwr")
        txrx.append(rset)

        rx = RadioSettingValueList(opts, current_index=_pm.b_pwr)
        sx = "B-Band transmit power"
        rset = RadioSetting(pre + "b_pwr", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "b_pwr")
        txrx.append(rset)

        opts = ["Off", "125", "250", "500", "750", "1000"]
        rx = RadioSettingValueList(opts, current_index=_pm.mutehu)
        sx = "Rx Mute hangup time (ms)"
        rset = RadioSetting(pre + "mutehu", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "mutehu")
        txrx.append(rset)

        opts = ["Off", "125", "250", "500"]
        rx = RadioSettingValueList(opts, current_index=_pm.ssqlhu)
        sx = "S-meter SQL hangup time (ms)"
        rset = RadioSetting(pre + "ssqlhu", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "ssqlhu")
        txrx.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.beatshft))
        sx = "Beat shift"
        rset = RadioSetting(pre + "beatshft", sx, rx)
        txrx.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.asmsql))
        sx = "A-Band S-meter SQL"
        rset = RadioSetting(pre + "asmsql", sx, rx)
        txrx.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.bsmsql))
        sx = "B-Band S-meter SQL"
        rset = RadioSetting(pre + "bsmsql", sx, rx)
        txrx.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.vhfaip))
        sx = "VHF band AIP"
        rset = RadioSetting(pre + "vhfaip", sx, rx)
        txrx.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.uhfaip))
        sx = "UHF band AIP"
        rset = RadioSetting(pre + "uhfaip", sx, rx)
        txrx.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.mute))
        sx = "Mute"
        rset = RadioSetting(pre + "mute", sx, rx)
        txrx.append(rset)

        opts = ["3", "5", "10"]
        rx = RadioSettingValueList(opts, current_index=_pm.tot)
        sx = "Time-Out timer (Mins)"
        rset = RadioSetting(pre + "tot", sx, rx)
        txrx.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.wxalerta))
        sx = "WX Alert A-band"
        rset = RadioSetting(pre + "wxalerta", sx, rx)
        txrx.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.wxalertb))
        sx = "WX Alert B-band"
        rset = RadioSetting(pre + "wxalertb", sx, rx)
        txrx.append(rset)

        opts = ["Off", "15", "30", "60"]
        rx = RadioSettingValueList(opts, current_index=_pm.wxscntm)
        sx = "WX alert scan memory time (Mins)"
        rset = RadioSetting(pre + "wxscntm", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "wxscntm")
        txrx.append(rset)

        # ===== MEMORY GROUP =====
        memz = RadioSettingSubGroup("memz%i" % ix, "Memory")
        pmg.append(memz)

        opts = ["All Bands", "Current Band"]
        rx = RadioSettingValueList(opts, current_index=_pm.recall)
        sx = "Memory recall method"
        rset = RadioSetting(pre + "recall", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "recall")
        memz.append(rset)

        rx = RadioSettingValueString(0, 10, _char_to_str(_pm.memgrplk))
        sx = "Group link"
        rset = RadioSetting(pre + "memgrplk", sx, rx)
        memz.append(rset)

        opts = ["Fast", "Slow"]
        rx = RadioSettingValueList(opts, current_index=_pm.eclnkspd)
        sx = "Echolink speed"
        rset = RadioSetting(pre + "eclnkspd", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "eclnkspd")
        memz.append(rset)

        # ===== PFK GROUP =====
        pfk = RadioSettingSubGroup("pfk%i" % ix, "PF Keys")
        pmg.append(pfk)

        opts = ["WX CH", "FRQ.BAND", "CTRL", "MONITOR", "VGS", "VOICE",
                "GROUP UP", "MENU", "MUTE", "SHIFT", "DUAL", "M>V",
                "1750 Tone"]
        rx = RadioSettingValueList(opts, current_index=_pm.pf1key)
        sx = "Front panel PF1 key"
        rset = RadioSetting(pre + "pf1key", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "pf1key")
        pfk.append(rset)

        rx = RadioSettingValueList(opts, current_index=_pm.pf2key)
        sx = "Front panel PF2 key"
        rset = RadioSetting(pre + "pf2key", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "pf2key")
        pfk.append(rset)

        opts = ["WX CH", "FRQ.BAND", "CTRL", "MONITOR", "VGS", "VOICE",
                "GROUP UP", "MENU", "MUTE", "SHIFT", "DUAL", "M>V",
                "VFO", "MR", "CALL", "MHz", "TONE", "REV", "LOW",
                "LOCK", "A/B", "ENTER", "1750 Tone", "M.LIST",
                "S.LIST", "MSG.NEW", "REPLY", "POS", "P.MONI",
                "BEACON", "DX", "WX"]
        rx = RadioSettingValueList(opts, current_index=_pm.micpf1)
        sx = "Microphone PF1 key"
        rset = RadioSetting(pre + "micpf1", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "micpf1")
        pfk.append(rset)

        rx = RadioSettingValueList(opts, current_index=_pm.micpf2)
        sx = "Microphone PF2 key"
        rset = RadioSetting(pre + "micpf2", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "micpf2")
        pfk.append(rset)

        rx = RadioSettingValueList(opts, current_index=_pm.micpf3)
        sx = "Microphone PF3 key"
        rset = RadioSetting(pre + "micpf3", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "micpf3")
        pfk.append(rset)

        rx = RadioSettingValueList(opts, current_index=_pm.micpf4)
        sx = "Microphone PF4 key"
        rset = RadioSetting(pre + "micpf4", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "micpf4")
        pfk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.miclck))
        sx = "Microphone key lock"
        rset = RadioSetting(pre + "miclck", sx, rx)
        pfk.append(rset)

        # ===== Prog VFO Group =============
        pvfo = RadioSettingGroup("pvfo%i" % ix, "Programmable VFO")
        pmg.append(pvfo)

        for mx in range(0, 10):
            vfo = RadioSettingSubGroup("vfo%i_%i" % (ix, mx),
                                       "VFO-%i" % mx)
            pvfo.append(vfo)

            # Raw freq is stored in Hz
            vfx = int(_pm.progvfo[mx].blow) / MHZ
            if vfx == 0:
                vfx = 118
            rx = RadioSettingValueFloat(118.0, 1299.9, vfx, 0.005, 3)
            sx = "Low Limit (MHz)"
            rset = RadioSetting(pre + "progvfo/%d.blow" % mx, sx, rx)
            rset.set_apply_callback(_mhz_val, _pm.progvfo, "blow", mx)
            vfo.append(rset)

            vfx = int(_pm.progvfo[mx].bhigh) / MHZ
            if vfx == 0:
                vfx = 118
            rx = RadioSettingValueFloat(118.0, 1300.0, vfx, 0.005, 3)
            sx = "High Limit (MHz)"
            rset = RadioSetting(pre + "progvfo/%d.bhigh" % mx, sx, rx)
            rset.set_apply_callback(_mhz_val, _pm.progvfo, "bhigh", mx)
            vfo.append(rset)

        # ===== BMSK GROUP =====
        bmsk = RadioSettingSubGroup("bmsk%i" % ix, "Band Masks")
        pmg.append(bmsk)

        rx = RadioSettingValueBoolean(bool(_pm.abnd118))
        sx = "A/Left: 118 MHz Band"
        rset = RadioSetting(pre + "abnd118", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.abnd144))
        sx = "A/Left: 144 MHz Band"
        rset = RadioSetting(pre + "abnd144", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.abnd220))
        sx = "A/Left: 220 MHz Band"
        rset = RadioSetting(pre + "abnd220", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.abnd300))
        sx = "A/Left: 300 MHz Band"
        rset = RadioSetting(pre + "abnd300", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.abnd430))
        sx = "A/Left: 430 MHz Band"
        rset = RadioSetting(pre + "abnd430", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.bbnd144))
        sx = "B/Right: 144 MHz Band"
        rset = RadioSetting(pre + "bbnd144", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.bbnd220))
        sx = "B/Right: 220 MHz Band"
        rset = RadioSetting(pre + "bbnd220", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.bbnd300))
        sx = "B/Right: 300 MHz Band"
        rset = RadioSetting(pre + "bbnd300", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.bbnd430))
        sx = "B/Right: 430 MHz Band"
        rset = RadioSetting(pre + "bbnd430", sx, rx)
        bmsk.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.bbnd800))
        sx = "B/Right: 800 MHz Band"
        rset = RadioSetting(pre + "bbnd800", sx, rx)
        bmsk.append(rset)

        # ===== PM DTMF GROUP =====
        dtm = RadioSettingSubGroup("dtm%i" % ix, "DTMF")
        pmg.append(dtm)

        rx = RadioSettingValueBoolean(bool(_pm.dtmfhld))
        sx = "DTMF hold"
        rset = RadioSetting(pre + "dtmfhld", sx, rx)
        dtm.append(rset)

        opts = ["100", "250", "500", "750", "1000", "1500", "2000"]
        rx = RadioSettingValueList(opts, current_index=_pm.dtmfpau)
        sx = "DTMF pause duration (mS)"
        rset = RadioSetting(pre + "dtmfpau", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "dtmfpau")
        dtm.append(rset)

        opts = ["Fast", "Slow"]
        rx = RadioSettingValueList(opts, current_index=_pm.dtmfspd)
        sx = "DTMF speed"
        rset = RadioSetting(pre + "dtmfspd", sx, rx)
        rset.set_apply_callback(_val_list, opts, _pm, "dtmfspd")
        dtm.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.dtmflck))
        sx = "DTMF lock"
        rset = RadioSetting(pre + "dtmflck", sx, rx)
        dtm.append(rset)

        # ===== PM REPEATER GROUP =====
        rpt = RadioSettingSubGroup("rpt%i" % ix, "Repeater")
        pmg.append(rpt)

        rx = RadioSettingValueBoolean(bool(_pm.rptr1750))
        sx = "1750 Hz transmit hold"
        rset = RadioSetting(pre + "rptr1750", sx, rx)
        rpt.append(rset)

        rx = RadioSettingValueBoolean(bool(_pm.rptrofst))
        sx = "Auto repeater offset"
        rset = RadioSetting(pre + "rptrofst", sx, rx)
        rpt.append(rset)

    def set_settings(self, settings):
        """Convert UI modified changes into MEM_FORMAT values"""
        for element in settings:
            if not isinstance(element, RadioSetting):
                self.set_settings(element)
                continue
            if not element.value.changed():
                # Only settings the user actually modified are written
                continue
            if element.has_apply_callback():
                LOG.debug("Using apply callback")
                element.run_apply_callback()
                continue
            if not element.value.get_mutable():
                continue
            try:
                obj = self._memobj
                bits = element.get_name().split(".")
                for bit in bits[:-1]:
                    if "/" in bit:
                        name, index = bit.split("/", 1)
                        obj = getattr(obj, name)[int(index)]
                    else:
                        obj = getattr(obj, bit)
                LOG.debug("Setting %s = %s" % (bits[-1], element.value))
                setattr(obj, bits[-1], element.value)
            except Exception:
                LOG.debug(element.get_name())
                raise

    @classmethod
    def match_model(cls, fdata, fyle):
        """Match an OEM MCP file, otherwise rely on image metadata"""
        if not cls.MCP_FILE_EXTENSION:
            return False
        if not fyle.lower().endswith(cls.MCP_FILE_EXTENSION):
            return False
        if len(fdata) < cls.MCP_FILE_HEADER_SIZE + cls.MCP_FILE_DATA_SIZE:
            return False
        return any(fdata[offset:offset + len(signature)] == signature
                   for offset, signature in cls.MCP_FILE_SIGNATURES)


@directory.detected_by(KenwoodTMx710Radio)
@directory.register
class KenwoodTMD710Radio(KenwoodTMx710Radio):
    """ Kenwood TM-D710 VHF/UHF/APRS Radio model. """
    VENDOR = "Kenwood"
    MODEL = "TM-D710_CloneMode"
    SHORT = ""       # Quick model code

    FORMATS = [directory.register_format('Kenwood MCP-2A', '*.mc2')]
    MCP_FILE_EXTENSION = '.mc2'
    MCP_FILE_HEADER = D710_FILE_HEADER
    MCP_FILE_DATA_SIZE = D710_FILE_DATA_SIZE
    MCP_FILE_SIGNATURES = ((0, b'MCP-2A'),)

    _num_blocks = 3
    _num_packets = [0x9c, 1, 1]

    def _mcp_data_to_image(self, data):
        """Map the OEM 64K radio memory to the image layout.

        CHIRP never reads block 0x7f, so blocks after it are shifted
        down by one block in the image.
        """
        return bytes(data[:0x7f00] +
                     data[0x8000:0x9c00] +
                     data[0xfef0:0xff00] +
                     data[0xff00:0xff90])

    def _mcp_image_to_data(self, image):
        tail = getattr(self, '_mcp_file_data', None)
        if tail and len(tail) >= self.MCP_FILE_DATA_SIZE:
            # Keep the regions the radio never provides intact
            data = bytearray(tail[:self.MCP_FILE_DATA_SIZE])
        else:
            data = bytearray(self.MCP_FILE_DATA_SIZE)
        image = image.ljust(0x9ba0, b'\xff')
        if not tail:
            # The radio does not provide block 0x7f; MCP stores it as 0xFF
            data[0x7f00:0x8000] = b'\xff' * 0x100
        data[0x0000:0x7f00] = image[0x0000:0x7f00]
        data[0x8000:0x9c00] = image[0x7f00:0x9b00]
        data[0xfef0:0xff00] = image[0x9b00:0x9b10]
        data[0xff00:0xff90] = image[0x9b10:0x9ba0]
        return bytes(data)

    MEM_FORMAT = """
    struct chns {            // 16 bytes channel structure
    ul32  rxfreq;
    u8   tstep;
    u8   mode;
    u8   tmode:4,
        duplex:4;         // 4 = split
    u8   rtone;
    u8   ctone;
    u8   dtcs;
    ul32 offset;          // or Split mode TX freq
    u8   splitstep;
    u8   cross;           // not used
    };

    struct pm_grp {         // 512 bytes per group
    u8   unk0200;
    u8   a_mr;
    u8   unk0202;
    u8   unk0203;
    u8   unk0204;
    u8   unk0205;
    u8   unk0206;
    u8   a_pwr;
    u8   wxalerta;
    u8   asmsql;
    u8   a_chn;
    u8   unk020b;
    u8   unk020c;
    u8   b_mr;
    u8   unk020e;
    u8   unk020f;
    u8   unk0210;
    u8   unk0211;
    u8   unk0212;
    u8   b_pwr;
    u8   wxalertb;
    u8   bsmsql;
    u8   b_chn;
    u8   unk0217;
    u8   unk0218;
    u8   unk0219;
    u8   unk021a;
    u8   unk021b;
    u8   unk021c;
    u8   unk021d;
    u8   unk021e;
    u8   unk021f;
    u8   unk0220;
    u8   unk0221;
    u8   unk0222;
    u8   unk0223;
    u8   unk0224;
    u8   unk0225;
    u8   unk0226;
    u8   unk0227;
    u8   unk0228;
    u8   unk0229;
    u8   unk022a;
    u8   unk022b;
    u8   unk022c;
    u8   unk022d;
    u8   unk022e;
    u8   unk022f;
    u8   unk0230;
    u8   unk0231;
    u8   sqclogic;
    u8   txband;
    u8   single;
    u8   unk0235;
    u8   mute;
    u8   unk0237;
    u8   unk0238;
    u8   unk0239;
    u8   unk0237a;
    u8   unk023b;
    u8   unk023c;
    u8   unk023d;
    u8   unk023e;
    u8   unk023f;
    struct chns vfo[10];         // 0x0240 - 0x02df
    char pwron[8];
    u8   unk02e8;
    u8   unk02e9;
    u8   unk02ea;
    u8   unk02eb;
    u8   unk02ec;
    u8   unk02ed;
    u8   unk02ee;
    u8   unk02ef;
    char memgrplk[10];
    u8   unk02fa;
    u8   unk02fb;
    u8   unk02fc;
    u8   unk02fd;
    u8   unk02fe;
    u8   unk02ff;
    struct {
        ul32 blow;
        ul32 bhigh;
    } progvfo[10];
    u8   beepon;
    u8   beepvol;
    u8   extspkr;
    u8   ance;
    u8   lang;
    u8   vcvol;
    u8   vcspd;
    u8   pbkrpt;
    u8   pbkint;
    u8   cntrec;
    u8   vhfaip;
    u8   uhfaip;
    u8   ssqlhu;
    u8   mutehu;
    u8   beatshft;
    u8   tot;
    u8   recall;
    u8   eclnkspd;
    u8   dtmfhld;
    u8   dtmfspd;
    u8   dtmfpau;
    u8   dtmflck;
    u8   rptrofst;
    u8   rptr1750;
    u8   bright;
    u8   autobri;
    u8   bkltclr;
    u8   pf1key;
    u8   pf2key;
    u8   micpf1;
    u8   micpf2;
    u8   micpf3;
    u8   micpf4;
    u8   miclck;
    u8   unk0372;
    u8   scnrsm;
    u8   apo;
    u8   extband;
    u8   extbaud;
    u8   sqcsrc;
    u8   autopm;
    u8   dispbar;
    u8   unk037a;
    u8   bkltcont;
    u8   dsprev;
    u8   vsmode;
    u8   intband;
    u8   wxscntm;
    u8   scntot;
    u8   scncot;
    u8   unk0382;
    u8   unk0383;
    u8   unk0384;
    u8   unk0385;
    u8   unk0386;
    u8   unk0387;
    u8   unk0388;
    u8   unk0389;
    u8   unk038a;
    u8   unk038b;
    u8   unk038c;
    u8   unk038d;
    u8   unk038e;
    u8   unk038f;
    u8   abnd118;
    u8   abnd144;
    u8   abnd220;
    u8   abnd300;
    u8   abnd430;
    u8   bbnd144;
    u8   bbnd220;
    u8   bbnd300;
    u8   bbnd430;
    u8   bbnd800;
    u8   unk039a;
    u8   unk039b;
    u8   unk039c;
    u8   unk039d;
    u8   unk039e;
    u8   unk039f;
    u8   unk03a0[96];       // to 0x03ff
    };                        // end of struct pm

    #seekto 0x0000;         // block1: x000 - x023f
    struct {
    u8   unk000[16];
    u8   unk010;
    u8   unk011;
    char unk012[3];
    u8   ansbck;
    u8   pmrecall;            // 0x0016
    u8   pnlklk;
    u8   dspmemch;
    u8   m10mz;
    u8   micsens;
    u8   opband;
    u8   unk01c;
    u8   rptrmode;
    u8   rptrhold;
    u8   rptridx;
    u8   unk020;
    u8   pcbaud;
    u8   unk022;
    u8   pwdon;               //  0x0023
    u8   unk024;
    u8   unk025;
    u8   unk026;
    u8   unk027;
    u8   unk028;
    u8   unk029;
    char pswd[6];             // 0x023a - 23f
    } block1;

    #seekto 0x0030;
    struct {
    char code[16];            // @ 0x0030
    } dtmc[10];

    struct {
    char id[8];               // 0x00d0 - 0x011f
    } dtmn[10];

    struct {                    // block1a: 0x0120 - 0x023f
    u8   unk0120;
    u8   unk0121;
    u8   unk0122[78];
    char rptrid[12];          // 0x0170 - 017b
    u8   unk017c;
    u8   unk017d;
    u8   unk017e;
    u8   unk017f;
    u8   unk0180[128];        // 0x0180 - 0x01ff
    } block1a;

    struct pm_grp pmg[6];       // 0x0200 - 0x0dff

    #seekto 0x0e00;
    struct {
    u8   band;
    u8   skip;
    } chmap[1030];              // to 0x0160b

    #seekto 0x01700;            // 0x01700 - 0x0575f
    struct chns ch_mem[1030];   // 0-999 MR and 1000 -1029 Specials

    #seekto 0x05760;
    struct chns call[2];

    #seekto 0x05800;
    struct {
    char name[8];
    } ch_nam[1020];         // ends @ 0x07e0

    #seekto 0x077e0;        // 0x077e0 - 0x07830
    struct {
    char name[8];
    } wxnam[10];

    #seekto 0x07da0;
    struct {
    char pmname[16];
    } pm_name[5];

    #seekto 0x07df0;
    struct {
    char comnt[32];
    } mcpcom;

    #seekto 0x08460;        // block 0x7f is skipped, so this is radio 0x8560
    struct {
    char cmdr[10];
    char tptr[10];
    u8  skytone;          // 0x08574
    } skycmd;
                        // data stops at 0x09b98
    """

    def _read_mem(radio):
        """ Load the memory map """
        status = chirp_common.Status()
        status.cur = 0
        val = 0
        for mx in range(0, radio._num_blocks):
            val += radio._num_packets[mx]
        status.max = val
        status.msg = "Reading %i packets" % val
        radio.status_fn(status)

        data = ""

        cmc = b"0M PROGRAM" + TERM
        resp0 = _command(radio.pipe, cmc, 3, W8S)
        if resp0 != b'0M' + TERM:
            raise errors.RadioError('Unexpected response to program mode')
        for bkx in range(0, 0x09c):
            if bkx != 0x07f:            # Skip block 7f !!??
                cmc = struct.pack('>cHB', b'R', bkx << 8, 0)
                resp0 = _command(radio.pipe, cmc, 260, W8S)
                junk = _command(radio.pipe, ACK, 1, W8S)
                if len(resp0) < 260:
                    sx = "Block 0x%x read error: " % bkx
                    sx += "Got %i bytes, expected 260." % len(resp0)
                    LOG.error(sx)
                    sx = "Block read error! Check debug.log"
                    raise errors.RadioError(sx)
                if bkx == 0:   # 1st packet of 1st block
                    mht = resp0[4:7]   # [57 00 00 00] 03 4b 01 ff ff ...
                    data = resp0[5:6]  # 2nd byte (4b) replaces 1st
                    data += resp0[5:]  # then bytes 2 on (4b 4b 01 ff ...)
                else:
                    data += resp0[4:]       # skip cmd echo
                _update_status(radio, status)        # UI Update
        cmc = struct.pack('>cHB', b'R', 0xFEF0, 0x10)
        resp0 = _command(radio.pipe, cmc, 0x014, W8S)
        data += resp0[4:]
        junk = _command(radio.pipe, ACK, 1, W8S)
        _update_status(radio, status)
        cmc = struct.pack('>cHB', b'R', 0xFF00, 0x90)
        resp0 = _command(radio.pipe, cmc, 0x094, W8S)
        data += resp0[4:]
        junk = _command(radio.pipe, ACK, 1, W8S)
        _update_status(radio, status)
        return data

    def _write_mem(radio):
        """ PROG MCP Blocks Send """
        # UI progress
        status = chirp_common.Status()
        status.cur = 0
        val = 0
        for mx in range(0, radio._num_blocks):
            val += radio._num_packets[mx]
        status.max = val
        status.msg = "Writing %i packets" % val
        radio.status_fn(status)

        imgadr = 0
        resp0 = _command(radio.pipe, b"0M PROGRAM" + TERM, 3, W8S)
        if resp0 != b'0M' + TERM:
            raise errors.RadioError('Unexpected response to program mode')
        # Read block 0 magic header thingy, save it
        cmc = b"R" + bytes([0, 0, 4])
        resp0 = _command(radio.pipe, cmc, 8, W8S)
        mht0 = resp0[4:]    # Expecting [57 00 00 04] 03 4b 01 ff
        junk = _command(radio.pipe, ACK, 1, W8S)
        cmc = b"W" + bytes([0, 0, 1, 0xff])
        junk = _command(radio.pipe, cmc, 1, W8S)     # responds ACK
        cmc = b"R" + bytes([0x80, 0, 3])
        resp = _command(radio.pipe, cmc, 7, W8S)   # [57 80 00 03] 00 33 00
        mht1 = resp[4:]
        junk = _command(radio.pipe, ACK, 1, W8S)
        cmc = b"W" + bytes([0x80, 0, 1, 0xff])
        junk = _command(radio.pipe, cmc, 1, W8S)
        imgadr = 4      # After 03 4b 01 ff
        for bkx in range(0, radio._num_packets[0]):
            cmc = b"W" + bytes([bkx, 0, 0])
            imgstep = 256
            if bkx == 0:
                imgstep = 0x0fc
                cmc = b"W" + bytes([0, 4, imgstep])
                cmc += radio.get_mmap()[imgadr:imgadr + imgstep]
            else:       # after first packet
                cmc += radio.get_mmap()[imgadr:imgadr + imgstep]
            if bkx != 0x07f:        # don't send 7f !
                resp0 = _command(radio.pipe, cmc, 1, W8S)
                if resp0 != ACK:
                    LOG.error("Packet 0x%x Write error, no ACK." % bkx)
                    sx = "Radio failed to acknowledge upload packet!"
                    raise errors.RadioError(sx)
                imgadr += imgstep
            _update_status(radio, status)        # UI Update
        # write fe and ff blocks
        cmc = b"W" + bytes([0xfe, 0xf0, 16])
        cmc += radio.get_mmap()[imgadr:imgadr + 16]
        resp0 = _command(radio.pipe, cmc, 1, W8S)
        if resp0 != ACK:
            LOG.error("Packet 0xfe Write error, no ACK.")
            sx = "Radio failed to acknowledge upload packet!"
            raise errors.RadioError(sx)
        imgadr += 16
        cmc = b"W" + bytes([0xff, 0, 0x90])
        cmc += radio.get_mmap()[imgadr:imgadr + 0x090]
        resp0 = _command(radio.pipe, cmc, 1, W8S)
        if resp0 != ACK:
            LOG.error("Packet 0xff Write error, no ACK.")
            sx = "Radio failed to acknowledge upload packet!"
            raise errors.RadioError(sx)
        # Write mht1
        cmc = b"W" + bytes([0x80, 0, 3]) + mht1
        resp0 = _command(radio.pipe, cmc, 1, W8S)
        if resp0 != ACK:
            LOG.error("Mht1 Write error at 0x080 00 03 , no ACK.")
            sx = "Radio failed to acknowledge upload packet!"
            raise errors.RadioError(sx)
        # and mht0
        cmc = b"W" + bytes([0, 0, 4]) + mht0
        resp0 = _command(radio.pipe, cmc, 1, W8S)
        if resp0 != ACK:
            LOG.error("Mht0 Write error at 00 00 04 , no ACK.")
            sx = "Radio failed to acknowledge upload packet!"
            raise errors.RadioError(sx)


@directory.detected_by(KenwoodTMx710Radio)
@directory.register
class KenwoodTMD710GRadio(KenwoodTMx710Radio):
    """ Kenwood TM-D710G VHF/UHF/GPS/APRS Radio model. """
    VENDOR = "Kenwood"
    MODEL = "TM-D710G_CloneMode"
    SHORT = "G"       # Quick model code 1 for G

    FORMATS = [directory.register_format('Kenwood MCP-6A', '*.mc6')]
    MCP_FILE_EXTENSION = '.mc6'
    MCP_FILE_HEADER = D710G_FILE_HEADER
    MCP_FILE_DATA_SIZE = D710G_FILE_DATA_SIZE
    MCP_FILE_SIGNATURES = ((0, b'MCP-6A'),)

    _num_blocks = 2                # Only reading first 2, not GPS logs
    _packet_size = [261, 261, 261]
    _block_addr = [0, 0x100, 0x200]       # starting addr, each block
    _num_packets = [0x7f, 0x0fe, 0x200]   # num packets per block, 0-based

    def _mcp_data_to_image(self, data):
        """The D710G file data is laid out like the CHIRP image"""
        return bytes(data[:self.MCP_FILE_DATA_SIZE])

    def _mcp_image_to_data(self, image):
        tail = getattr(self, '_mcp_file_data', None)
        if tail:
            data = bytearray(tail[:self.MCP_FILE_DATA_SIZE])
        else:
            data = bytearray(self.MCP_FILE_DATA_SIZE)
        image = image[:self.MCP_FILE_DATA_SIZE]
        data[:len(image)] = image
        return bytes(data)

    MEM_FORMAT = """
    struct chns {            // 16 bytes channel structure
    ul32  rxfreq;
    u8   tstep;
    u8   mode;
    u8   tmode:4,
        duplex:4;         // 4 = split
    u8   rtone;
    u8   ctone;
    u8   dtcs;
    u8   cross;
    ul32 offset;          // or Split mode TX freq
    u8   splitstep;
    };

    struct pm_grp {         // 512 bytes per group
    u8   unk0200;
    u8   a_mr;
    u8   unk0202;
    u8   unk0203;
    u8   unk0204;
    u8   unk0205;
    u8   unk0206;
    u8   a_pwr;
    u8   wxalerta;
    u8   asmsql;
    u8   a_chn;
    u8   unk020b;
    u8   unk020c;
    u8   b_mr;
    u8   unk020e;
    u8   unk020f;
    u8   unk0210;
    u8   unk0211;
    u8   unk0212;
    u8   b_pwr;
    u8   wxalertb;
    u8   bsmsql;
    u8   b_chn;
    u8   unk0217;
    u8   unk0218;
    u8   unk0219;
    u8   unk021a;
    u8   unk021b;
    u8   unk021c;
    u8   unk021d;
    u8   unk021e;
    u8   unk021f;
    u8   unk0220;
    u8   unk0221;
    u8   unk0222;
    u8   unk0223;
    u8   unk0224;
    u8   unk0225;
    u8   unk0226;
    u8   unk0227;
    u8   unk0228;
    u8   unk0229;
    u8   unk022a;
    u8   unk022b;
    u8   unk022c;
    u8   unk022d;
    u8   unk022e;
    u8   unk022f;
    u8   unk0230;
    u8   unk0231;
    u8   sqclogic;
    u8   txband;
    u8   single;
    u8   unk0235;
    u8   mute;
    u8   unk0237;
    u8   unk0238;
    u8   unk0239;
    u8   unk0237a;
    u8   unk023b;
    u8   unk023c;
    u8   unk023d;
    u8   unk023e;
    u8   unk023f;
    struct chns vfo[10];         // 0x0240 - 0x02df
    char pwron[8];
    u8   unk02e8;
    u8   unk02e9;
    u8   unk02ea;
    u8   unk02eb;
    u8   unk02ec;
    u8   unk02ed;
    u8   unk02ee;
    u8   unk02ef;
    char memgrplk[10];
    u8   unk02fa;
    u8   unk02fb;
    u8   unk02fc;
    u8   unk02fd;
    u8   unk02fe;
    u8   unk02ff;
    struct {
        ul32 blow;
        ul32 bhigh;
    } progvfo[10];
    u8   beepon;
    u8   beepvol;
    u8   extspkr;
    u8   ance;
    u8   lang;
    u8   vcvol;
    u8   vcspd;
    u8   pbkrpt;
    u8   pbkint;
    u8   cntrec;
    u8   vhfaip;
    u8   uhfaip;
    u8   ssqlhu;
    u8   mutehu;
    u8   beatshft;
    u8   tot;
    u8   recall;
    u8   eclnkspd;
    u8   dtmfhld;
    u8   dtmfspd;
    u8   dtmfpau;
    u8   dtmflck;
    u8   rptrofst;
    u8   rptr1750;
    u8   bright;
    u8   autobri;
    u8   bkltclr;
    u8   pf1key;
    u8   pf2key;
    u8   micpf1;
    u8   micpf2;
    u8   micpf3;
    u8   micpf4;
    u8   miclck;
    u8   unk0372;
    u8   scnrsm;
    u8   apo;
    u8   extband;
    u8   extbaud;
    u8   sqcsrc;
    u8   autopm;
    u8   dispbar;
    u8   unk037a;
    u8   bkltcont;
    u8   dsprev;
    u8   vsmode;
    u8   intband;
    u8   wxscntm;
    u8   scntot;
    u8   scncot;
    u8   unk0382;
    u8   unk0383;
    u8   unk0384;
    u8   unk0385;
    u8   unk0386;
    u8   unk0387;
    u8   unk0388;
    u8   unk0389;
    u8   unk038a;
    u8   unk038b;
    u8   unk038c;
    u8   unk038d;
    u8   unk038e;
    u8   unk038f;
    u8   abnd118;
    u8   abnd144;
    u8   abnd220;
    u8   abnd300;
    u8   abnd430;
    u8   bbnd144;
    u8   bbnd220;
    u8   bbnd300;
    u8   bbnd430;
    u8   bbnd800;
    u8   unk039a;
    u8   unk039b;
    u8   unk039c;
    u8   unk039d;
    u8   unk039e;
    u8   unk039f;
    u8   unk03a0[96];       // to 0x03ff
    };                        // end of struct pm

    #seekto 0x0000;         // block1: x000 - x023f
    struct {
    u8   unk000[16];
    u8   unk010;
    u8   unk011;
    char unk012[3];
    u8   ansbck;
    u8   pmrecall;            // 0x0016
    u8   pnlklk;
    u8   dspmemch;
    u8   m10mz;
    u8   micsens;
    u8   opband;
    u8   unk01c;
    u8   rptrmode;
    u8   rptrhold;
    u8   rptridx;
    u8   unk020;
    u8   pcbaud;
    u8   unk022;
    u8   pwdon;               //  0x0023
    u8   unk024;
    u8   unk025;
    u8   unk026;
    u8   unk027;
    u8   unk028;
    u8   unk029;
    char pswd[6];             // 0x023a - 23f
    } block1;

    #seekto 0x0030;
    struct {
    char code[16];            // @ 0x0030
    } dtmc[10];

    struct {
    char id[8];               // 0x00d0 - 0x011f
    } dtmn[10];

    struct {                    // block1a: 0x0120 - 0x023f
    u8   unk0120;
    u8   unk0121;
    u8   unk0122[78];
    char rptrid[12];          // 0x0170 - 017b
    u8   unk017c;
    u8   unk017d;
    u8   unk017e;
    u8   unk017f;
    u8   unk0180[128];        // 0x0180 - 0x01ff
    } block1a;

    struct pm_grp pmg[6];       // 0x0200 - 0x0dff

    #seekto 0x0e00;
    struct {
    u8   band;
    u8   skip;
    } chmap[1030];              // to 0x0160b

    #seekto 0x01700;            // 0x01700 - 0x0575f
    struct chns ch_mem[1030];   // 0-999 MR and 1000 -1029 Specials

    #seekto 0x058a0;
    struct chns call[2];

    #seekto 0x05900;
    struct {
    char name[8];
    } ch_nam[1020];         // ends @ 0x07840

    #seekto 0x078e0;        // 0x078e0 - 0x0792f
    struct {
    char name[8];
    } wxnam[10];

    #seekto 0x07da0;
    struct {
    char pmname[16];
    } pm_name[5];

    #seekto 0x07df0;
    struct {
    char comnt[32];
    } mcpcom;
                        // Block 1 ends @ 0x07eff
                        // Block 2 starts @ 0x07f00
    #seekto 0x08660;
    struct {
    char cmdr[10];
    char tptr[10];
    u8  skytone;          // 0x08674
    } skycmd;

    #seekto 0x10ef0;
    struct {
    u8   bmp[1896];
    u8   unk11658[8];     // 0x11658
    char bmpfyl[64];      // 0x11660
    u8   unk116a0[95];
    u8   bmpon;           // 0x116ff
    } bitmap;

                    // 2nd block ends @ 0x017cff
    """

    def _make_command(self, cmd, addr, length, data=b''):
        cmc = struct.pack('>IB', addr, length)
        return cmd + cmc[1:] + data

    def _read_mem(radio):
        """ Load the memory map """
        status = chirp_common.Status()
        status.cur = 0
        val = 0
        for mx in range(0, radio._num_blocks):
            val += radio._num_packets[mx]
        status.max = val
        status.msg = "Reading %i packets" % val
        radio.status_fn(status)

        data = b""

        cmc = b"0M PROGRAM" + TERM
        resp0 = _command(radio.pipe, cmc, 3, W8S)
        if resp0 != b'0M' + TERM:
            raise errors.RadioError('Unexpected response to program mode')
        if radio.pipe.baudrate != 57600:
            # The G always uses 57600 for PROGRAM mode
            radio.pipe.baudrate = 57600
            LOG.debug("Switching to 57600 baud download.")
        junk = radio.pipe.read(1)       # trailing byte
        # Short delay for the radio to switch baud and be ready
        time.sleep(0.250)
        for blkn in range(0, radio._num_blocks):
            for bkx in range(0, radio._num_packets[blkn]):
                addr = (radio._block_addr[blkn] << 8) | (bkx << 8)
                resp0 = _command(radio.pipe,
                                 radio._make_command(b'R', addr, 0),
                                 radio._packet_size[blkn], W8S)
                if len(resp0) < radio._packet_size[blkn]:
                    lb = len(resp0)
                    xb = radio._packet_size[blkn]
                    sx = "Block 0x%x, 0x%x read error: " % (blkn, bkx)
                    sx += "Got %i bytes, expected %i." % (lb, xb)
                    LOG.error(sx)
                    sx = "Block read error! Check debug.log"
                    raise errors.RadioError(sx)
                if blkn == 0 and bkx == 0:   # 1st packet of 1st block
                    mht = resp0[5:9]   # Magic Header Thingy after cmd echo
                    data += mht[0:1]
                    data += b'\xff\xff\xff'
                    data += resp0[9:]
                else:
                    data += resp0[5:]       # skip cmd echo
                _update_status(radio, status)        # UI Update
        return data

    def _write_mem(radio):
        """ PROG MCP Blocks Send """
        # UI progress
        status = chirp_common.Status()
        status.cur = 0
        val = 0
        for mx in range(0, radio._num_blocks):
            val += radio._num_packets[mx]
        status.max = val
        status.msg = "Writing %i packets" % val
        radio.status_fn(status)

        imgadr = 0
        resp0 = _command(radio.pipe, b"0M PROGRAM" + TERM, 3, W8S)
        if resp0 != b'0M' + TERM:
            raise errors.RadioError('Unexpected response to program mode')
        if radio.pipe.baudrate != 57600:
            # The G always uses 57600 for PROGRAM mode
            radio.pipe.baudrate = 57600
            LOG.debug("Switching to 57600 baud upload.")
        junk = radio.pipe.read(1)
        # Short delay for the radio to switch baud and be ready
        time.sleep(0.250)
        # Read block 0 magic header thingy, save it
        addr = radio._block_addr[0] << 8
        resp0 = _command(radio.pipe,
                         radio._make_command(b'R', addr, 4),
                         16, W8S)
        mht0 = resp0[5:]
        # Now get block 1 mht
        addr = radio._block_addr[1] << 8
        resp0 = _command(radio.pipe,
                         radio._make_command(b'R', addr, 5),
                         16, W8S)
        mht1 = resp0[5:]
        for blkn in range(0, radio._num_blocks):
            for bkx in range(0, radio._num_packets[blkn]):
                addr = (radio._block_addr[blkn] << 8) | (bkx << 8)

                if bkx == 0:    # First packet of the block includes mht
                    if blkn == 0:
                        data = (b'\xff\x4b\x01\x32' +
                                radio.get_mmap()[4:imgadr + 256])
                    elif blkn == 1:
                        data = mht1 + radio.get_mmap()[imgadr + 5:imgadr +
                                                       256]
                else:       # after first packet
                    data = radio.get_mmap()[imgadr:imgadr + 256]
                cmc = radio._make_command(b'W', addr, 0, data)

                resp0 = _command(radio.pipe, cmc, 1, W8S)
                if bkx > 0 and resp0 != ACK:
                    LOG.error("Packet 0x%x Write error, no ACK!" % bkx)
                    sx = "Radio failed to acknowledge upload. "
                    sx += "See debug.log"
                    raise errors.RadioError(sx)
                imgadr += 256
                _update_status(radio, status)        # UI Update
        # Re-write magic headers
        cmc = radio._make_command(b'W', (radio._block_addr[0] << 8) | 1, 3,
                                  mht0[1:3] + b'\x32')
        resp0 = _command(radio.pipe, cmc, 1, W8S)
        cmc = radio._make_command(b'W', radio._block_addr[1] << 8, 5, mht1)
        resp0 = _command(radio.pipe, cmc, 1, W8S)
        cmc = radio._make_command(b'Z', radio._block_addr[0], 1, mht0[0:1])
        resp0 = _command(radio.pipe, cmc, 16, W8S)
