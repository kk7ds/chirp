# Copyright 2026 Dan Smith <chirp@f.danplanet.com>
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
import struct

from chirp import chirp_common
from chirp import directory
from chirp import errors
from chirp import memmap
from chirp import settings
from chirp.drivers import thd74

LOG = logging.getLogger(__name__)

ACK = b'\x06'
CR = b'\r'
# One byte past the highest address read in the capture (0x05BDFF).
IMAGE_SIZE = 0x05BE00
D750_FILE_DATA_SIZE = 0x1D7100
D750_TUNE_STEPS = [1.0, 2.5, 5.0, 6.25, 8.33, 10.0, 12.5, 15.0,
                   20.0, 25.0, 30.0, 50.0, 100.0]
D750_FILE_HEADER = (
    b'MCP-D750V1.00' + (b'\xFF' * 3) +
    b'TM-D750' + (b'\xFF' * 9) +
    b'\x00' + (b'\xFF' * 15) +
    (b'\xFF' * (5 * 16)) +
    b'K21' + (b'\xFF' * 13) +
    (b'\xFF' * (7 * 16)))

# The D750 does not keep the TH-D75 menu settings at 0x1000; its menu block
# is at 0x50500 and lacks the MW/SW antenna item, so the items after it sit
# one byte earlier and the shared menu_settings struct cannot be reused.
# The squelch/TX items live in the configuration block at 0x51400.
D750_MEM_FORMAT = """
#seekto 0x4F001;
struct {
  // Repeater page
  u8 repeater_mode;
  u8 unknown_4F002;
  u8 repeater_tx_hold;
  u8 repeater_id_tx;
} menu_4F000;

#seekto 0x4F05A;
struct {
  char repeater_id[12];
} menu_4F05A;

#seekto 0x50500;
struct {
  // RX page
  u8 beat_shift;
  u8 tx_inhibit;
  u8 unknown_50502;
  u8 tot;
  u8 unknown_50504;
  u8 mic_sensitivity;
  u8 unknown_50506:7,
     wx_alert:1;
  // RX Filter page
  u8 am_high_cut;
  // Scan page
  u8 resume_analog;
  u8 resume_digital;
  u8 time_restart;
  u8 carrier_restart;
  u8 unknown_5050C;
  u8 scan_auto_backlight;
  u8 auto_weather_scan;
} menu_50500;

#seekto 0x50513;
struct {
  // Repeater page
  u8 auto_offset;
  u8 tx_hold_1750;
  // VOX page
  u8 vox;
  u8 vox_gain;
  u8 vox_delay;
  u8 tx_on_busy;
} menu_50513;

#seekto 0x5051C;
struct {
  // Others page
  u8 qso_log;
  // Memory Channel page
  u8 recall_method;
  u8 unknown_5051E;
  u8 unknown_5051F;
  u8 unknown_50520;
  // Display page
  u8 lcd_brightness;
  u8 single_band_display;
  u8 meter_type;
  u8 background_color;
  // Audio page
  u8 unknown_50525:5,
     tx_equalizer_dv:1,
     tx_equalizer_fm:1,
     rx_equalizer:1;
  u8 tx_equalizer_level[4];
  u8 rx_equalizer_level[5];
  // Accessibility page
  u8 beep;
  u8 beep_volume;
  u8 voice_guidance;
  u8 voice_guidance_volume;
  // Audio page
  u8 usb_audio_output_level;
  // System page
  u8 auto_power_off;
  // Bluetooth page
  u8 bluetooth;
  u8 auto_connect;
  // Auxiliary page
  u8 pf1_key;
  u8 pf2_key;
  u8 mic_pf1_key;
  u8 mic_pf2_key;
  u8 mic_pf3_key;
  u8 mic_pf4_key;
  u8 cursor_shift;
  // Date & Time page
  u8 time_zone;
  // Lock page
  u8 unknown_5053F:6,
     frequency_lock:1,
     key_lock:1;
  u8 dtmf_keys_lock;
  u8 mic_keys_lock;
  // Units page
  u8 speed_distance;
  u8 altitude_rain;
  u8 temperature;
  u8 lat_long;
  u8 grid_square;
  // Interface page
  u8 usb_function;
  u8 pc_output_gps;
  u8 pc_output_aprs;
  u8 pc_input_kiss;
  u8 pc_input_dvdr;
  u8 unknown_5054C;
  u8 pc_input_dvgateway;
  // Accessibility page
  u8 callsign_readout;
  // Display page
  u8 information_backlight;
  // Accessibility page
  u8 voice_guidance_speed;
  // Memory Channel page
  u8 group_link[14];
} config;

#seekto 0x50502;
struct {
  // Interface page
  u8 usb_audio_input_output;
} usb_settings;

#seekto 0x50570;
struct {
  // Display page
  char power_on_message[16];
  // Bluetooth page
  char device_name[19];
} display_settings;

#seekto 0x1080;
struct {
  // Auxiliary page
  char secret_access_code[3];
  u8 unknown_1083[15];
  // System page
  u8 language;
} system_settings;

#seekto 0x51403;
struct {
  u8 unknown_51403:7,
     smeter_a:1;
  u8 unknown_51404:7,
     smeter_b:1;
  u8 hangup_time;
  u8 unknown_51406;
  u8 mute_hangup_time;
  u8 unknown_51408[3];
  u8 external_speaker;
  u8 unknown_5140C[10];
  u8 tx_notification;
  u8 monitor_type;
} txrx_settings;

#seekto 0x5141A;
struct {
  // Scan page
  u8 visual_scan;
} menu_5141A;

#seekto 0x51429;
struct {
  // Auxiliary page
  u8 power_key;
  u8 unknown_5142A[5];
  // Interface page
  u8 data_band;
  u8 data_speed;
  u8 output_level;
  u8 input_sense;
  u8 unknown_51433[2];
  u8 source;
  u8 logic;
} interface_extra;

#seekto 0x51804;
struct {
  // Auxiliary page
  u8 remote_answer_back;
  // Display page
  u8 auto_brightness;
  u8 unknown_51806;
  // Date & Time page
  u8 ntp_auto_correction;
  // The final byte is the APRS Automatic Channel Setting flag.
  char ntp_server_address[50];
} bluetooth_display;
"""

# APRS memory offsets below are relative to the radio image, not the .d750
# file. The OEM file has a 0x100-byte header before the image data.
D750_APRS_MEM_FORMAT = """
#seekto 0x50700;
struct {
  char callsign[7];
  u8 unknown_50707[2];
  u8 unknown_lock:5,
     lock_aprs_key:1,
     lock_ptt:1,
     lock_frequency:1;
  u8 data_band;
  u8 data_speed;
  u8 dcd_sense;
  u8 tx_delay;
  u8 unknown_5070E[3];
  u8 pc_output;
  u8 unknown_50712;
  u8 voice_alert;
  u8 voice_alert_frequency;
  u8 unknown_50715[2];
  u8 position_comment;
  u8 unknown_50718[7];
  u8 status_row;
  char status_text_1[6];
} d750_aprs_basic;

#seekto 0x50861;
struct {
  u8 qsy_information_in_status;
  u8 qsy_tone_narrow;
  u8 qsy_shift_offset;
  u8 qsy_limit_distance;
} d750_aprs_qsy;

#seekto 0x50868;
struct {
  u8 icon_name;
} d750_aprs_icon;

#seekto 0x50875;
struct {
  u8 path_type;
} d750_aprs_path;

#seekto 0x5086E;
struct {
  u8 low_speed;
  u8 high_speed;
  u8 slow_rate;
  u8 fast_rate;
  u8 turn_angle;
  u8 turn_slope;
  u8 turn_time;
} d750_aprs_smartbeaconing;

#seekto 0x50D00;
struct {
  char message_group_code[59];
} d750_aprs_message;

// The editable bulletin group code is a 35-character field followed by a NUL
// terminator. The rest of this block is internal data and must be preserved.
#seekto 0x50D3B;
struct {
  char bulletin_group_code[35];
} d750_aprs_bulletin;

#seekto 0x5183A;
struct {
  u8 automatic_channel_setting;
} d750_aprs_channel;
"""

HANGUP_TIMES = ['Off', '125', '250', '500']
MUTE_HANGUP_TIMES = ['Off', '125', '250', '500', '750', '1000']
MONITOR_TYPES = ['SQL Off', 'CTCSS/DCS Off']
AUTO_WEATHER_SCANS = ['Off', '15', '30', '60']
VISUAL_SCANS = ['Mode1: 23 ch', 'Mode2: 37 ch', 'Mode3: 57 ch',
                'Mode4: 115 ch']
REPEATER_MODES = ['Cross Band', 'Locked TX:A Band', 'Locked TX:B Band']
REPEATER_ID_TX = ['Off', 'On(Morse)', 'On(Voice)']
VOX_MODES = ['Off', 'On(AF)', 'On(Data)']

# Menu (Configuration) settings
LCD_BRIGHTNESS_LEVELS = ['Level %i' % i for i in range(1, 9)]
SINGLE_BAND_DISPLAYS = ['Off', 'GPS', 'Date', 'Demodulation Mode']
BACKGROUND_COLORS = ['Black', 'White']
INFO_BACKLIGHTS = ['Off', 'On']
USB_AUDIO_OUTPUT_LEVELS = ['Level %i' % i for i in range(1, 8)]
EXTERNAL_SPEAKERS = ['Mode1', 'Mode2']
BEEP_VOLUMES = ['Level %i' % i for i in range(1, 8)]
VOICE_GUIDANCES = ['Off', 'Manual', 'Auto1', 'Auto2']
VOICE_GUIDANCE_SPEEDS = ['Speed %i' % i for i in range(1, 5)]
CALLSIGN_READOUTS = ['Standard', 'Phonetics (Full)', 'Phonetics (Suffix)']
D750_AUTO_POWER_OFFS = ['Off', '30', '60', '90', '120', '180']
POWER_KEYS = ['Power Key', 'Power Key + Voice']
USB_FUNCTIONS = ['COM + AF In/Out', 'Mass Storage']
USB_AUDIO_IN_OUTS = ['Off', 'AF', 'Ext.Data']
PC_OUTPUTS = ['USB (Main Unit)', 'USB (Panel)', 'Bluetooth']
DATA_BANDS = ['A Band', 'B Band']
DATA_SPEEDS = ['1200bps', '9600bps']
SOURCES = ['Off', 'Busy', 'SQL', 'TX', 'Busy or TX', 'SQL or TX']
LOGICS = ['High', 'Low']

PF_KEY_FUNCTIONS = [
    'Recording',
    'Voice Message 1',
    'Voice Message 2',
    'Voice Message 3',
    'Voice Message 4',
    'Voice Guidance',
    'VOICE',
    'Group Name',
    'GPS',
    'Track LOG',
    'SHIFT',
    'STEP',
    'LOW',
    'Key Lock',
    'Lockout',
    'M>V',
    'T.SEL',
    'NEW',
    'Voice Alert',
    'LCD Brightness',
    'LCD Off',
    'DTMF CH0',
    'ECHOLINK CH0',
    '1,750 [Hz] Tone',
    'M.IN',
    'WX Channel',
    'BAND',
    'CTRL',
    'MONITOR',
    'GRP.UP',
    'MENU',
    'MUTE',
    'DUAL',
]

MIC_PF_KEY_FUNCTIONS = [
    'Recording',
    'Voice Message 1',
    'Voice Message 2',
    'Voice Message 3',
    'Voice Message 4',
    'Voice Guidance',
    'VOICE',
    'Group Name',
    'GPS',
    'Track LOG',
    'SHIFT',
    'STEP',
    'LOW',
    'Key Lock',
    'Lockout',
    'M>V',
    'T.SEL',
    'NEW',
    'Voice Alert',
    'LCD Brightness',
    'LCD Off',
    'DTMF CH0',
    'ECHOLINK CH0',
    '1,750 [Hz] Tone',
    'WX Channel',
    'BAND',
    'CTRL',
    'MONITOR',
    'GRP.UP',
    'MENU',
    'MUTE',
    'DUAL',
    'Screen Capture',
    'MODE',
    'A/B',
    'VFO',
    'MR',
    'CALL',
    'MSG',
    'LIST',
    'BCON',
    'REV',
    'TONE',
    'MHz',
    'MARK',
    'APRS',
    'OBJ',
    'ATT',
    'POS',
    'LOCK',
    'ENTER',
    'REPLY',
    'P.MONI',
    'WXi',
]


def _pack_address(address):
    """Pack the protocol's 24-bit address using a 32-bit integer format."""
    return struct.pack('>I', address)[1:]


def _unpack_address(address):
    """Unpack a 24-bit address by padding it to a 32-bit integer."""
    return struct.unpack('>I', b'\x00' + address)[0]


def _iter_read_requests():
    """Yield the observed address/length pairs in download order."""
    # Initial short, non-contiguous areas from the trace.
    yield 0x000008, 0x28
    yield 0x000038, 0xC8
    yield 0x000100, 0xA0
    yield 0x0001E0, 0x20

    # Large contiguous regions. A length of 256 is encoded as zero.
    for address in range(0x000200, 0x015000, 0x100):
        yield address, 256
    for address in range(0x024D00, 0x04C000, 0x100):
        yield address, 256
    for address in range(0x04CD00, 0x04CF00, 0x100):
        yield address, 256
    for address in range(0x04E400, 0x04FF00, 0x100):
        yield address, 256

    # The final six groups repeat at 0x2000-byte intervals.
    for base in range(0x050000, 0x05C000, 0x2000):
        yield base + 1, 0xFF
        for address in range(base + 0x100, base + 0x1100, 0x100):
            yield address, 256
        yield base + 0x1400, 0x80
        for address in range(base + 0x1800, base + 0x1E00, 0x100):
            yield address, 256


READ_REQUESTS = tuple(_iter_read_requests())


@directory.register
class TMD750Radio(thd74.THD75Radio):
    """Kenwood TM-D750 using the TH-D75 memory layout."""
    VENDOR = 'Kenwood'
    MODEL = 'TM-D750'
    BAUD_RATE = 115200
    FORMATS = [directory.register_format('Kenwood MCP-D750', '*.d750')]
    TUNE_STEPS = D750_TUNE_STEPS
    # Unlike the TH-D74/75, the D750 has no LSB/USB/CW. The radio's mode
    # field is a compact table: 0=FM, 1=DV, 2=AM, 3=NFM, 4=DR.
    MODES = ['FM', 'DV', 'AM', 'NFM',
             'DV',  # Actually DR in the radio
             ]
    MODE_DR = 4
    MCP_FILE_EXTENSION = '.d750'
    MCP_FILE_HEADER = D750_FILE_HEADER
    MCP_FILE_HEADER_SIZE = len(D750_FILE_HEADER)
    MCP_FILE_DATA_SIZE = None
    MCP_FILE_SIGNATURES = ((0, b'MCP-D750'),     # MCP
                           (0, b'TM-D750\xFF'))  # Direct export
    MEM_FORMAT = (thd74.MEM_FORMAT + D750_MEM_FORMAT +
                  D750_APRS_MEM_FORMAT)

    MEMORY_CHANNEL_STRUCT = 'config'
    GROUP_LINKS_STRUCT = 'config'

    CONFIGURATION_GETTERS = (
        '_get_display_settings',
        '_get_audio_settings',
        '_get_accessibility_settings',
        '_get_bluetooth_settings',
        '_get_auxiliary_settings',
        '_get_date_time_settings',
        '_get_lock_settings',
        '_get_units_settings',
        '_get_interface_settings',
        '_get_system_settings',
    )

    _memsize = IMAGE_SIZE

    @classmethod
    def get_prompts(cls):
        prompts = chirp_common.RadioPrompts()
        prompts.experimental = (
            'This driver is under development and is still experimental. '
            'Use at your own risk, but Kenwood radios are very robust and '
            'the author considers it safe.')
        return prompts

    def _command(self, command, response_length):
        self.pipe.write(command.encode('ascii') + CR)
        response = self.pipe.read(response_length)
        if len(response) != response_length:
            if not response:
                raise errors.RadioNoResponse()
            raise errors.RadioError(
                'Short response to %s: got %i bytes, expected %i' %
                (command, len(response), response_length))
        if not response.endswith(CR):
            raise errors.RadioError(
                'Invalid response terminator for %s: %s' %
                (command, response.hex(' ')))

        response = response.decode('ascii', errors='replace')
        LOG.debug('TM-D750 command %s -> %s', command, response.strip())
        return response.rstrip('\r\n')

    def _identify(self):
        response = self._command('ID', len(b'ID TM-D750\r'))
        if response != 'ID TM-D750':
            raise errors.RadioError('Unexpected radio ID: %s' % response)

        radio_type = self._command('TY', len(b'TY K,2,1\r'))
        firmware = self._command('FV', len(b'FV 1.03\r'))
        LOG.info('TM-D750 type %s, firmware %s', radio_type, firmware)

    def _enter_program_mode(self):
        response = self._command('0M PROGRAM', len(b'0M\r'))
        if response != '0M':
            raise errors.RadioError(
                'Unexpected response to program command: %s' % response)

    def _read_region(self, address, count):
        if not 0 <= address < IMAGE_SIZE or not 1 <= count <= 256:
            raise errors.RadioError('Invalid read range 0x%06X+%i' %
                                    (address, count))
        if address + count > IMAGE_SIZE:
            raise errors.RadioError('Read range exceeds image size')

        length = count & 0xFF
        request = struct.pack('>c3sB', b'R', _pack_address(address), length)
        self.pipe.log('Reading 0x%06X (%i bytes)' % (address, count))
        self.pipe.write(request)

        response = self.pipe.read(5)
        if len(response) != 5:
            if not response:
                raise errors.RadioNoResponse()
            raise errors.RadioError(
                'Short response header for 0x%06X: %s' %
                (address, response.hex(' ')))

        command, address_bytes, response_length = \
            struct.unpack('>c3sB', response)
        response_address = _unpack_address(address_bytes)
        if (command != b'W' or response_address != address or
                response_length != length):
            raise errors.RadioError(
                'Unexpected response for 0x%06X: %s' %
                (address, response.hex(' ')))

        data = self.pipe.read(count)
        if len(data) != count:
            raise errors.RadioError(
                'Short data at 0x%06X: got %i bytes, expected %i' %
                (address, len(data), count))

        self.pipe.write(ACK)
        if self.pipe.read(1) != ACK:
            raise errors.RadioError(
                'Radio did not acknowledge read at 0x%06X' % address)

        return data

    def _write_region(self, address, data):
        count = len(data)
        if not 0 <= address < IMAGE_SIZE or not 1 <= count <= 256:
            raise errors.RadioError('Invalid write range 0x%06X+%i' %
                                    (address, count))
        if address + count > IMAGE_SIZE:
            raise errors.RadioError('Write range exceeds image size')

        length = count & 0xFF
        request = (struct.pack('>c3sB', b'W', _pack_address(address),
                               length) + data)
        self.pipe.log('Writing 0x%06X (%i bytes)' % (address, count))
        self.pipe.write(request)

        if self.pipe.read(1) != ACK:
            raise errors.RadioError(
                'Radio did not acknowledge write at 0x%06X' % address)

    def _exit_program_mode(self, command=b'E', required=False):
        try:
            self.pipe.write(command)
            if self.pipe.read(1) != ACK:
                raise errors.RadioError(
                    'Radio did not acknowledge clone-mode exit')
        except Exception:
            if required:
                raise
            # Preserve the original transfer error, if any. This is also
            # best-effort when the radio has already dropped the connection.
            LOG.warning('Failed to confirm clone-mode exit', exc_info=True)

    def get_features(self):
        rf = super().get_features()
        rf.valid_bands = [(108000000, 524000000)]
        rf.valid_modes = ['FM', 'DV', 'AM', 'NFM']
        return rf

    def _get_rx_settings(self):
        _menu = self._memobj.menu_50500
        _txrx = self._memobj.txrx_settings
        group = settings.RadioSettingGroup('rx', 'RX')
        group.append(self._list_setting(
            'menu_50500.beat_shift', 'Beat Shift',
            thd74.BEAT_SHIFTS, _menu.beat_shift))

        group.append(self._list_setting(
            'txrx_settings.mute_hangup_time', 'Mute Hangup Time [ms]',
            MUTE_HANGUP_TIMES, _txrx.mute_hangup_time))
        group.append(self._list_setting(
            'txrx_settings.monitor_type', 'MONITOR Type',
            MONITOR_TYPES, _txrx.monitor_type))
        group.append(self._bool_setting(
            'menu_50500.wx_alert', 'WX Alert', _menu.wx_alert))

        squelch = settings.RadioSettingSubGroup('smeter_squelch',
                                                'S-Meter Squelch')
        squelch.append(self._bool_setting(
            'txrx_settings.smeter_a', 'A Band', _txrx.smeter_a))
        squelch.append(self._bool_setting(
            'txrx_settings.smeter_b', 'B Band', _txrx.smeter_b))
        squelch.append(self._list_setting(
            'txrx_settings.hangup_time', 'Hangup Time [ms]',
            HANGUP_TIMES, _txrx.hangup_time))

        group.append(squelch)

        return group

    def _get_tx_settings(self):
        _menu = self._memobj.menu_50500
        group = settings.RadioSettingGroup('tx', 'TX')
        group.append(self._bool_setting(
            'menu_50500.tx_inhibit', 'Transmit Inhibit',
            _menu.tx_inhibit))
        group.append(self._list_setting(
            'menu_50500.tot', 'Time-out Timer [min]',
            thd74.TOT_TIMES, _menu.tot))
        group.append(self._list_setting(
            'menu_50500.mic_sensitivity', 'Microphone Sensitivity',
            thd74.MIC_SENSITIVITIES, _menu.mic_sensitivity))
        group.append(self._bool_setting(
            'txrx_settings.tx_notification', 'TX Notification',
            self._memobj.txrx_settings.tx_notification))
        return group

    def _get_rx_filter_settings(self):
        _filt = self._memobj.menu_50500
        group = settings.RadioSettingGroup('rx_filter', 'RX Filter')
        group.append(self._list_setting(
            'menu_50500.am_high_cut', 'AM High Cut [kHz]',
            thd74.AM_HIGH_CUTS, _filt.am_high_cut))
        return group

    def _get_scan_settings(self):
        _scan = self._memobj.menu_50500
        group = settings.RadioSettingGroup('scan', 'Scan')
        group.append(self._list_setting(
            'menu_50500.resume_analog', 'Resume (Analog)',
            thd74.RESUME_MODES, _scan.resume_analog))
        group.append(self._list_setting(
            'menu_50500.resume_digital', 'Resume (Digital)',
            thd74.RESUME_MODES, _scan.resume_digital))
        group.append(self._offset_setting(
            'menu_50500.time_restart', 'Time Restart [s]',
            thd74.RESTART_TIMES, _scan.time_restart))
        group.append(self._offset_setting(
            'menu_50500.carrier_restart', 'Carrier Restart [s]',
            thd74.RESTART_TIMES, _scan.carrier_restart))
        group.append(self._bool_setting(
            'menu_50500.scan_auto_backlight', 'Scan Auto Backlight',
            _scan.scan_auto_backlight))
        group.append(self._list_setting(
            'menu_5141A.visual_scan', 'Visual Scan',
            VISUAL_SCANS, self._memobj.menu_5141A.visual_scan))
        group.append(self._list_setting(
            'menu_50500.auto_weather_scan', 'Auto Weather Scan [min]',
            AUTO_WEATHER_SCANS, _scan.auto_weather_scan))
        return group

    def _get_repeater_settings(self):
        _rep = self._memobj.menu_4F000
        _extra = self._memobj.menu_50513
        group = settings.RadioSettingGroup('repeater', 'Repeater')
        group.append(self._bool_setting(
            'menu_50513.auto_offset', 'Auto Offset', _extra.auto_offset))
        group.append(self._bool_setting(
            'menu_50513.tx_hold_1750', '1,750 [Hz] TX Hold',
            _extra.tx_hold_1750))
        group.append(self._list_setting(
            'menu_4F000.repeater_mode', 'Repeater Mode',
            REPEATER_MODES, _rep.repeater_mode))
        group.append(self._bool_setting(
            'menu_4F000.repeater_tx_hold', 'Repeater TX Hold',
            _rep.repeater_tx_hold))
        group.append(settings.MemSetting(
            'menu_4F05A.repeater_id', 'Repeater ID',
            settings.RadioSettingValueString(
                0, 12,
                str(self._memobj.menu_4F05A.repeater_id).split('\x00')[0],
                autopad=True, mem_pad_char='\x00')))
        group.append(self._list_setting(
            'menu_4F000.repeater_id_tx', 'Repeater ID TX',
            REPEATER_ID_TX, _rep.repeater_id_tx))
        return group

    def _get_vox_settings(self):
        _extra = self._memobj.menu_50513
        group = settings.RadioSettingGroup('vox', 'VOX')
        group.append(self._list_setting(
            'menu_50513.vox', 'VOX', VOX_MODES, _extra.vox))
        group.append(self._list_setting(
            'menu_50513.vox_gain', 'Gain',
            thd74.VOX_GAINS, _extra.vox_gain))
        group.append(self._list_setting(
            'menu_50513.vox_delay', 'Delay [ms]',
            thd74.VOX_DELAYS, _extra.vox_delay))
        group.append(self._bool_setting(
            'menu_50513.tx_on_busy', 'TX on Busy', _extra.tx_on_busy))
        return group

    def _get_cw_settings(self):
        # The TM-D750 has no CW mode
        return None

    def _get_others_settings(self):
        group = settings.RadioSettingGroup('others', 'Others')
        group.append(self._bool_setting(
            'config.qso_log', 'QSO Log', self._memobj.config.qso_log))
        return group

    def _get_display_settings(self):
        _cfg = self._memobj.config
        _disp = self._memobj.display_settings
        group = settings.RadioSettingGroup('display', 'Display')
        group.append(self._list_setting(
            'config.lcd_brightness', 'LCD Brightness',
            LCD_BRIGHTNESS_LEVELS, _cfg.lcd_brightness))
        group.append(self._bool_setting(
            'bluetooth_display.auto_brightness', 'Auto Brightness',
            self._memobj.bluetooth_display.auto_brightness))
        group.append(settings.MemSetting(
            'display_settings.power_on_message', 'Message',
            settings.RadioSettingValueString(
                0, 16, str(_disp.power_on_message).split('\x00')[0],
                autopad=True, mem_pad_char='\x00')))
        group.append(self._list_setting(
            'config.single_band_display', 'Single Band Display',
            SINGLE_BAND_DISPLAYS, _cfg.single_band_display))
        group.append(self._list_setting(
            'config.meter_type', 'Meter Type',
            thd74.METER_TYPES, _cfg.meter_type))
        group.append(self._list_setting(
            'config.background_color', 'Background Color',
            BACKGROUND_COLORS, _cfg.background_color))
        group.append(self._list_setting(
            'config.information_backlight', 'Information Backlight',
            INFO_BACKLIGHTS, _cfg.information_backlight))
        return group

    def _get_audio_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('audio', 'Audio')

        equalizer = settings.RadioSettingSubGroup(
            'tx_rx_equalizer', 'TX/RX Equalizer')
        equalizer.append(self._bool_setting(
            'config.tx_equalizer_fm', 'TX Equalizer (FM, NFM)',
            _cfg.tx_equalizer_fm))
        equalizer.append(self._bool_setting(
            'config.tx_equalizer_dv', 'TX Equalizer (DV)',
            _cfg.tx_equalizer_dv))
        equalizer.append(self._bool_setting(
            'config.rx_equalizer', 'Receive Equalizer',
            _cfg.rx_equalizer))
        group.append(equalizer)

        tx_levels = settings.RadioSettingSubGroup(
            'tx_equalizer_level', 'TX Equalizer Level')
        for i, band in enumerate(('0.4', '0.8', '1.6', '3.2')):
            tx_levels.append(self._list_setting(
                'config.tx_equalizer_level[%i]' % i,
                '%s [kHz]' % band, thd74.EQ_TX_LEVELS,
                _cfg.tx_equalizer_level[i]))
        group.append(tx_levels)

        rx_levels = settings.RadioSettingSubGroup(
            'rx_equalizer_level', 'RX Equalizer Level')
        for i, band in enumerate(('0.4', '0.8', '1.6', '3.2', '6.4')):
            rx_levels.append(self._list_setting(
                'config.rx_equalizer_level[%i]' % i,
                '%s [kHz]' % band, thd74.EQ_RX_LEVELS,
                _cfg.rx_equalizer_level[i]))
        group.append(rx_levels)

        group.append(self._list_setting(
            'config.usb_audio_output_level', 'USB Audio Output Level',
            USB_AUDIO_OUTPUT_LEVELS, _cfg.usb_audio_output_level))
        group.append(self._list_setting(
            'txrx_settings.external_speaker', 'External Speaker',
            EXTERNAL_SPEAKERS,
            self._memobj.txrx_settings.external_speaker))
        return group

    def _get_accessibility_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('accessibility', 'Accessibility')
        group.append(self._bool_setting(
            'config.beep', 'Beep', _cfg.beep))
        group.append(self._list_setting(
            'config.beep_volume', 'Beep Volume',
            BEEP_VOLUMES, _cfg.beep_volume))
        group.append(self._list_setting(
            'config.voice_guidance', 'Voice Guidance',
            VOICE_GUIDANCES, _cfg.voice_guidance))
        group.append(self._list_setting(
            'config.voice_guidance_volume', 'Voice Guidance Volume',
            BEEP_VOLUMES, _cfg.voice_guidance_volume))
        group.append(self._list_setting(
            'config.voice_guidance_speed', 'Voice Guidance Speed',
            VOICE_GUIDANCE_SPEEDS, _cfg.voice_guidance_speed))
        group.append(self._list_setting(
            'config.callsign_readout', 'Callsign Readout',
            CALLSIGN_READOUTS, _cfg.callsign_readout))
        return group

    def _get_bluetooth_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('bluetooth', 'Bluetooth')
        group.append(self._bool_setting(
            'config.bluetooth', 'Bluetooth', _cfg.bluetooth))
        group.append(settings.MemSetting(
            'display_settings.device_name', 'Device Name',
            settings.RadioSettingValueString(
                0, 19,
                str(self._memobj.display_settings.device_name).split(
                    '\x00')[0], autopad=True, mem_pad_char='\x00')))
        group.append(self._bool_setting(
            'config.auto_connect', 'Auto Connect', _cfg.auto_connect))
        return group

    def _get_auxiliary_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('auxiliary', 'Auxiliary')
        group.append(settings.MemSetting(
            'config.pf1_key', 'PF1 Key',
            settings.RadioSettingValueMap(
                [(name, i) for i, name in enumerate(PF_KEY_FUNCTIONS)],
                mem_val=int(_cfg.pf1_key))))
        group.append(settings.MemSetting(
            'config.pf2_key', 'PF2 Key',
            settings.RadioSettingValueMap(
                [(name, i) for i, name in enumerate(PF_KEY_FUNCTIONS)],
                mem_val=int(_cfg.pf2_key))))
        group.append(self._list_setting(
            'interface_extra.power_key', 'Power Key',
            POWER_KEYS, self._memobj.interface_extra.power_key))

        mic = settings.RadioSettingSubGroup('mic_pf_key', 'Mic PF Key')
        for i, label in enumerate(('PF1 (Mic)', 'PF2 (Mic)', 'PF3 (Mic)',
                                   'PF4 (Mic)')):
            field = ('mic_pf1_key', 'mic_pf2_key', 'mic_pf3_key',
                     'mic_pf4_key')[i]
            mic.append(settings.MemSetting(
                'config.%s' % field, label,
                settings.RadioSettingValueMap(
                    [(name, i)
                     for i, name in enumerate(MIC_PF_KEY_FUNCTIONS)],
                    mem_val=int(getattr(_cfg, field)))))
        group.append(mic)

        group.append(self._list_setting(
            'config.cursor_shift', 'Cursor Shift [s]',
            thd74.CURSOR_SHIFTS, _cfg.cursor_shift))
        group.append(settings.MemSetting(
            'system_settings.secret_access_code', 'Secret Access Code',
            settings.RadioSettingValueString(
                3, 3,
                str(self._memobj.system_settings.secret_access_code),
                autopad=False)))
        group.append(self._bool_setting(
            'bluetooth_display.remote_answer_back',
            'Remote Answer Back',
            self._memobj.bluetooth_display.remote_answer_back))
        return group

    def _get_date_time_settings(self):
        _cfg = self._memobj.config
        _bt = self._memobj.bluetooth_display
        group = settings.RadioSettingGroup('date_time', 'Date & Time')
        timezone = settings.RadioSettingSubGroup('time_zone', 'Time Zone')
        timezone.append(settings.MemSetting(
            'config.time_zone', 'Time Zone',
            settings.RadioSettingValueMap(
                thd74.TIME_ZONES, mem_val=int(_cfg.time_zone))))
        group.append(timezone)

        ntp = settings.RadioSettingSubGroup(
            'ntp', 'Network Time Protocol')
        ntp.append(self._bool_setting(
            'bluetooth_display.ntp_auto_correction',
            'NTP Auto Correction', _bt.ntp_auto_correction))
        ntp.append(settings.MemSetting(
            'bluetooth_display.ntp_server_address',
            'NTP Server Address',
            settings.RadioSettingValueString(
                0, 50,
                str(_bt.ntp_server_address).split('\x00')[0],
                autopad=True, mem_pad_char='\x00')))
        group.append(ntp)
        return group

    def _get_lock_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('lock', 'Lock')
        keys = settings.RadioSettingSubGroup('keys_lock_type',
                                             'Keys Lock Type')
        keys.append(self._bool_setting(
            'config.key_lock', 'Key Lock', _cfg.key_lock))
        keys.append(self._bool_setting(
            'config.frequency_lock', 'Frequency Lock',
            _cfg.frequency_lock))
        group.append(keys)
        group.append(self._bool_setting(
            'config.dtmf_keys_lock', 'DTMF Keys Lock',
            _cfg.dtmf_keys_lock))
        group.append(self._bool_setting(
            'config.mic_keys_lock', 'Mic Keys Lock', _cfg.mic_keys_lock))
        return group

    def _get_interface_settings(self):
        _cfg = self._memobj.config
        _extra = self._memobj.interface_extra
        group = settings.RadioSettingGroup('interface', 'Interface')
        group.append(self._list_setting(
            'config.usb_function', 'USB Function',
            USB_FUNCTIONS, _cfg.usb_function))
        group.append(self._list_setting(
            'usb_settings.usb_audio_input_output',
            'USB Audio Input Output', USB_AUDIO_IN_OUTS,
            self._memobj.usb_settings.usb_audio_input_output))
        for field, label in (
                ('pc_output_gps', 'PC Output (GPS)'),
                ('pc_output_aprs', 'PC Output (APRS)'),
                ('pc_input_kiss', 'PC Input/Output (KISS)'),
                ('pc_input_dvdr', 'PC Input/Output (DV/DR)'),
                ('pc_input_dvgateway', 'PC Input/Output (DV Gateway)')):
            group.append(self._list_setting(
                'config.%s' % field, label, PC_OUTPUTS,
                getattr(_cfg, field)))

        external = settings.RadioSettingSubGroup(
            'external_data', 'External Data')
        external.append(self._list_setting(
            'interface_extra.data_band', 'Data Band',
            DATA_BANDS, _extra.data_band))
        external.append(self._list_setting(
            'interface_extra.data_speed', 'Data Speed',
            DATA_SPEEDS, _extra.data_speed))
        group.append(external)

        af_out = settings.RadioSettingSubGroup('af_out', 'AF OUT')
        af_out.append(settings.MemSetting(
            'interface_extra.output_level', 'Output Level',
            settings.RadioSettingValueMap(
                [(str(i), i) for i in range(1, 10)],
                mem_val=int(_extra.output_level))))
        group.append(af_out)

        data_in = settings.RadioSettingSubGroup('data_in', 'DATA IN')
        data_in.append(settings.MemSetting(
            'interface_extra.input_sense', 'Input Sense',
            settings.RadioSettingValueMap(
                [(str(i), i) for i in range(1, 10)],
                mem_val=int(_extra.input_sense))))
        group.append(data_in)

        squelch = settings.RadioSettingSubGroup(
            'squelch_control_output', 'Squelch Control Output')
        squelch.append(self._list_setting(
            'interface_extra.source', 'Source',
            SOURCES, _extra.source))
        squelch.append(self._list_setting(
            'interface_extra.logic', 'Logic',
            LOGICS, _extra.logic))
        group.append(squelch)
        return group

    def _get_system_settings(self):
        group = settings.RadioSettingGroup('system', 'System')
        group.append(self._list_setting(
            'system_settings.language', 'Language',
            thd74.LANGUAGES, self._memobj.system_settings.language))
        group.append(self._list_setting(
            'config.auto_power_off', 'Auto Power Off [min]',
            D750_AUTO_POWER_OFFS, self._memobj.config.auto_power_off))
        return group

    def _get_aprs_settings(self):
        """Return only APRS settings with isolated OEM byte evidence."""
        aprs = self._memobj
        group = settings.RadioSettingGroup('aprs', 'APRS')
        basic = settings.RadioSettingGroup('aprs_basic', 'Basic Settings')

        basic.append(settings.MemSetting(
            'd750_aprs_basic.callsign', 'My Callsign',
            settings.RadioSettingValueString(
                0, 7,
                str(aprs.d750_aprs_basic.callsign).split('\x00')[0].rstrip(),
                autopad=True, mem_pad_char='\x00')))
        basic.append(settings.MemSetting(
            'd750_aprs_icon.icon_name', 'Icon Name',
            settings.RadioSettingValueMap(
                thd74.APRS_ICON_MAP,
                mem_val=int(aprs.d750_aprs_icon.icon_name))))
        basic.append(self._list_setting(
            'd750_aprs_basic.position_comment', 'Position Comment',
            chirp_common.APRS_POSITION_COMMENT,
            aprs.d750_aprs_basic.position_comment))
        basic.append(settings.MemSetting(
            'd750_aprs_path.path_type', 'Packet Path Type',
            settings.RadioSettingValueMap(
                thd74.APRS_PATH_TYPES,
                mem_val=int(aprs.d750_aprs_path.path_type))))
        basic.append(settings.MemSetting(
            'd750_aprs_basic.status_text_1', 'Status Text 1',
            settings.RadioSettingValueString(
                0, 6,
                str(aprs.d750_aprs_basic.status_text_1).split(
                    '\x00')[0].rstrip(),
                autopad=True, mem_pad_char='\x00')))
        basic.append(self._list_setting(
            'd750_aprs_basic.data_band', 'Data Band',
            thd74.APRS_DATA_BANDS,
            aprs.d750_aprs_basic.data_band))
        basic.append(self._list_setting(
            'd750_aprs_basic.data_speed', 'Data Speed',
            thd74.APRS_DATA_SPEEDS,
            aprs.d750_aprs_basic.data_speed))
        basic.append(self._list_setting(
            'd750_aprs_basic.dcd_sense', 'DCD Sense',
            thd74.APRS_DCD_SENSES, aprs.d750_aprs_basic.dcd_sense))
        basic.append(settings.MemSetting(
            'd750_aprs_basic.tx_delay', 'Transmit Delay [ms]',
            settings.RadioSettingValueMap(
                thd74.APRS_TX_DELAYS,
                mem_val=int(aprs.d750_aprs_basic.tx_delay))))
        locks = settings.RadioSettingSubGroup('aprs_lock', 'APRS Lock')
        locks.append(self._bool_setting(
            'd750_aprs_basic.lock_frequency', 'Frequency',
            aprs.d750_aprs_basic.lock_frequency))
        locks.append(self._bool_setting(
            'd750_aprs_basic.lock_ptt', 'PTT',
            aprs.d750_aprs_basic.lock_ptt))
        locks.append(self._bool_setting(
            'd750_aprs_basic.lock_aprs_key', 'APRS Key',
            aprs.d750_aprs_basic.lock_aprs_key))
        basic.append(locks)
        basic.append(self._bool_setting(
            'd750_aprs_channel.automatic_channel_setting',
            'Automatic Channel Setting',
            aprs.d750_aprs_channel.automatic_channel_setting))
        group.append(basic)

        qsy = settings.RadioSettingGroup('aprs_qsy', 'QSY Information')
        for field, label in (
                ('qsy_information_in_status', 'QSY Information in Status'),
                ('qsy_tone_narrow', 'Tone/Narrow'),
                ('qsy_shift_offset', 'Shift/Offset')):
            qsy.append(self._bool_setting(
                'd750_aprs_qsy.%s' % field, label,
                getattr(aprs.d750_aprs_qsy, field)))
        qsy.append(settings.MemSetting(
            'd750_aprs_qsy.qsy_limit_distance', 'QSY Limit Distance [mile]',
            settings.RadioSettingValueMap(
                thd74.APRS_QSY_DISTANCES,
                mem_val=int(aprs.d750_aprs_qsy.qsy_limit_distance))))
        group.append(qsy)

        group.append(self._smartbeaconing_settings(
            aprs.d750_aprs_smartbeaconing,
            'd750_aprs_smartbeaconing',
            'Turn Slope [10 degree/speed]', 'Turn Time [seconds]'))

        others = settings.RadioSettingGroup('aprs_others', 'Others')
        others.append(settings.MemSetting(
            'd750_aprs_basic.pc_output', 'PC Output',
            settings.RadioSettingValueMap(
                thd74.APRS_PC_OUTPUTS,
                mem_val=int(aprs.d750_aprs_basic.pc_output))))
        others.append(settings.MemSetting(
            'd750_aprs_basic.voice_alert', 'Voice Alert',
            settings.RadioSettingValueMap(
                thd74.APRS_VOICE_ALERT_MODES,
                mem_val=int(aprs.d750_aprs_basic.voice_alert))))
        others.append(settings.MemSetting(
            'd750_aprs_basic.voice_alert_frequency',
            'Voice Alert Frequency',
            settings.RadioSettingValueMap(
                thd74.APRS_VOICE_ALERT_FREQUENCIES,
                mem_val=int(aprs.d750_aprs_basic.voice_alert_frequency))))
        others.append(settings.MemSetting(
            'd750_aprs_message.message_group_code', 'Message Group Code',
            settings.RadioSettingValueString(
                0, 59,
                str(aprs.d750_aprs_message.message_group_code).split(
                    '\x00')[0].rstrip(),
                autopad=True, mem_pad_char='\x00')))
        others.append(settings.MemSetting(
            'd750_aprs_bulletin.bulletin_group_code',
            'Bulletin Group Code',
            settings.RadioSettingValueString(
                0, 35,
                str(aprs.d750_aprs_bulletin.bulletin_group_code).split(
                    '\x00')[0].rstrip(),
                autopad=True, mem_pad_char='\x00')))
        group.append(others)
        return group

    def _get_used_flag(self, mem):
        if mem.empty:
            return 0xFF
        if mem.duplex == 'split':
            freq = mem.offset
        else:
            freq = mem.freq

        if freq < chirp_common.to_MHz(150):
            return 0x01
        elif freq < chirp_common.to_MHz(400):
            return 0x02
        else:
            return 0x03

    def sync_in(self):
        try:
            self._sync_in()
        except errors.RadioError:
            raise
        except Exception as e:
            raise errors.RadioError(
                'Failed to communicate with radio: %s' % e)

    def _sync_in(self):
        self.pipe.timeout = 1.0
        self.pipe.baudrate = self.BAUD_RATE
        self._identify()

        try:
            self._enter_program_mode()

            image = bytearray(b'\xFF' * self._memsize)
            status = chirp_common.Status()
            status.msg = 'Reading TM-D750 memory'
            status.max = len(READ_REQUESTS)

            for index, (address, count) in enumerate(READ_REQUESTS, 1):
                data = self._read_region(address, count)
                image[address:address + count] = data

                if self.status_fn:
                    status.cur = index
                    self.status_fn(status)
        finally:
            self._exit_program_mode()

        self._mmap = memmap.MemoryMapBytes(bytes(image))
        self.process_mmap()

    def sync_out(self):
        try:
            self._sync_out()
        except errors.RadioError:
            raise
        except Exception as e:
            raise errors.RadioError(
                'Failed to communicate with radio: %s' % e)

    def _sync_out(self):
        if self._mmap is None or len(self._mmap) != self._memsize:
            raise errors.RadioError(
                'TM-D750 image must be exactly 0x%X bytes' % self._memsize)

        self.pipe.timeout = 1.0
        self.pipe.baudrate = self.BAUD_RATE
        self._identify()

        program_attempted = False
        original_header = None
        restore_header = False
        restore_failed = False
        upload_complete = False

        try:
            # The OEM software reads byte zero, writes 0xFF there while
            # transferring the image, then restores the byte it read.
            program_attempted = True
            self._enter_program_mode()

            original_header = self._read_region(0, 1)
            # Restore even if the following write times out: it may have
            # reached the radio despite a missing acknowledgement.
            restore_header = True
            self._write_region(0, b'\xFF')

            status = chirp_common.Status()
            status.cur = 0
            status.max = len(READ_REQUESTS)
            status.msg = 'Writing TM-D750 memory'

            for index, (address, count) in enumerate(READ_REQUESTS, 1):
                self._write_region(address,
                                   self._mmap[address:address + count])
                if self.status_fn:
                    status.cur = index
                    self.status_fn(status)

            upload_complete = True
        finally:
            try:
                if restore_header:
                    try:
                        self._write_region(0, original_header)
                    except Exception:
                        restore_failed = True
                        LOG.exception('Failed to restore TM-D750 header')
                        if upload_complete:
                            raise
            finally:
                if program_attempted:
                    self._exit_program_mode(
                        b'F', required=upload_complete and not restore_failed)
