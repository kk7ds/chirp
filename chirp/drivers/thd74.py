import itertools
import logging
import struct
import sys
import time

from chirp import bitwise
from chirp import chirp_common
from chirp import directory
from chirp import errors
from chirp import memmap
from chirp import settings

LOG = logging.getLogger(__name__)

CALL_CHANS = ['VHF Call (A)',
              'VHF Call (D)',
              '220M Call (A)',
              '220M Call (D)',
              'UHF Call (A)',
              'UHF Call (D)']

# This is the order of special channels in memory directly after
# regular memory #999
EXTD_NUMBERS = list(itertools.chain(
    ['%s%02i' % (i % 2 and 'Upper' or 'Lower', i // 2) for i in range(100)],
    ['Priority'],
    ['WX%i' % (i + 1) for i in range(10)],
    [None for i in range(20)],  # 20-channel buffer?
    [CALL_CHANS[i] for i in range(len(CALL_CHANS))]))

D74_FILE_HEADER = (
    b'MCP-D74\xFFV1.03\xFF\xFF\xFF' +
    b'TH-D74' + (b'\xFF' * 10) +
    b'\x00' + (b'\xFF' * 15) +
    b'\xFF' * (5 * 16) +
    b'K2' + (b'\xFF' * 14) +
    b'\xFF' * (7 * 16))
D75_FILE_HEADER = (
    b'MCP-D75\xFFV1.00\xFF\xFF\xFF' +
    b'TH-D75' + (b'\xFF' * 10) +
    b'\x00' + (b'\xFF' * 15) +
    b'\xFF' * (5 * 16) +
    b'K2' + (b'\xFF' * 14) +
    b'\xFF' * (7 * 16))
GROUP_NAME_OFFSET = 1152

MEM_FORMAT = """
#seekto 0x2000;
struct {
  u8 used;
  u8 unknown1:7,
     lockout:1;
  u8 group;
  u8 unknownFF;
} flags[1200];

#seekto 0x4000;
struct memory {
    ul32 freq;
    ul32 offset;
    u8 tuning_step:4,
       split_tuning_step:4;
    u8 unknown3_0:1,
       mode:3,
       narrow:1,
       fine_mode:1,
       fine_step:2;
    u8 tone_mode:1,
       ctcss_mode:1,
       dtcs_mode:1,
       cross_mode:1,
       unknown4_0:1,
       split:1,
       duplex:2;
    u8 rtone;
    u8 unknownctone:2,
       ctone:6;
    u8 unknowndtcs:1,
       dtcs_code:7;
    u8 unknown5_1:2,
       cross_mode_mode:2,
       unknown5_2:2,
       dig_squelch:2;
    char dv_urcall[8];
    char dv_rpt1call[8];
    char dv_rpt2call[8];
    u8 unknown9:1,
       dv_code:7;
};

struct {
  struct memory memories[6];
  u8 pad[16];
} memgroups[192];

//#seekto 0x10000;
struct {
  char name[16];
} names[1200];

"""

# The menu block of the TH-D74/TH-D75. RX and TX are the first two pages of
# the OEM "Menu (TX/RX)" group; the menus are laid out in page order.
D74_MEM_FORMAT = """
#seekto 0x1000;
struct {
  // RX page
  u8 beat_shift;
  u8 tx_inhibit;
  u8 usb_output;
  u8 tot;
  u8 unknown_1004;
  u8 mw_sw_antenna;
  u8 mic_sensitivity;
  u8 unknown_1007:7,
     wx_alert:1;
  // RX Filter page
  u8 ssb_high_cut;
  u8 cw_width;
  u8 am_high_cut;
} menu_1000;

#seekto 0x100C;
struct {
  // Scan page
  u8 resume_analog;
  u8 resume_digital;
  u8 time_restart;
  u8 carrier_restart;
  u8 unknown_1010;
  u8 unknown_1011;
  u8 scan_auto_backlight;
  u8 auto_weather_scan;
} menu_100C;

#seekto 0x1018;
struct {
  // Repeater page
  u8 auto_offset;
  u8 call_key;
  u8 tx_hold_1750;
  // VOX page
  u8 vox_enabled;
  u8 vox_gain;
  u8 vox_delay;
  u8 tx_on_busy;
} menu_1018;

#seekto 0x1024;
struct {
  // CW page
  u8 cw_pitch;
  u8 unknown_1025;
  u8 cw_reverse;
  // Others page
  u8 qso_log;
  u8 unknown_1028:6,
     led_fm_radio:1,
     led_receive:1;
} menu_1024;

#seekto 0x1030;
struct {
  // Memory Channel page
  u8 recall_method;
} memory_channel;

#seekto 0x1060;
struct {
  // Display page
  u8 backlight_control;
  u8 backlight_timer;
  u8 lcd_brightness;
  u8 single_band_display;
  u8 meter_type;
  u8 unknown_1065;
  // Audio page
  u8 balance;
  u8 unknown_1067:5,
     tx_equalizer_dv:1,
     tx_equalizer_fm:1,
     rx_equalizer:1;
  u8 tx_equalizer_level[4];
  u8 rx_equalizer_level[5];
  u8 beep;
  u8 beep_volume;
  u8 unknown_1073;
  u8 unknown_1074;
  u8 unknown_1075;
  // Battery page
  u8 battery_saver;
  u8 auto_power_off;
  // Bluetooth page
  u8 bluetooth;
  u8 unknown_1079;
  // Auxiliary page
  u8 pf1_key;
  u8 pf2_key;
  u8 mic_pf1_key;
  u8 mic_pf2_key;
  u8 mic_pf3_key;
  u8 cursor_shift;
  char secret_access_code[3];
  // Date & Time page
  u8 time_zone;
  // Lock page
  u8 unknown_1084:6,
     frequency_lock:1,
     key_lock:1;
  u8 dtmf_keys_lock;
  u8 mic_keys_lock;
  u8 volume_lock;
  // Units page
  u8 speed_distance;
  u8 altitude_rain;
  u8 temperature;
  u8 lat_long;
  u8 grid_square;
  // Interface page
  u8 pc_output_gps;
  u8 pc_output_aprs;
  u8 pc_input_kiss;
  u8 pc_input_dvdr;
  u8 pc_input_dvgateway;
  // System page
  u8 language;
  u8 usb_function;
  // Battery page (the charging bit lives down here, after Interface)
  u8 charging;
  u8 unknown_1095;
  u8 unknown_1096;
  u8 unknown_1097;
} config;

#seekto 0x10A0;
struct {
  // Memory Channel page
  u8 group_link[14];
} group_links;

#seekto 0x10C0;
struct {
  // Display page
  char power_on_message[16];
} display_settings;
"""

# The APRS Position Comment is part of the D74/D75 memory image. The D750 has
# a separate APRS block and defines its own layout in tmd750.py.
D74_APRS_MEM_FORMAT = """
#seekto 0x1200;
struct {
  char callsign[7];
} aprs_callsign;

#seekto 0x120A;
struct {
  u8 unknown_lock:5,
     lock_aprs_key:1,
     lock_ptt:1,
     lock_frequency:1;
} aprs_lock;

#seekto 0x120B;
struct {
  u8 data_band;
  u8 data_speed;
  u8 dcd_sense;
  u8 unknown_120E;
  u8 tx_delay;
} aprs_basic;

#seekto 0x1216;
struct {
  u8 pc_output;
} aprs_pc_output;

#seekto 0x121A;
struct {
  u8 voice_alert;
  u8 voice_alert_frequency;
} aprs_voice_alert;

#seekto 0x1222;
struct {
  u8 position_comment;
} aprs;

#seekto 0x1368;
struct {
  u8 icon_name;
} aprs_icon;

#seekto 0x1375;
struct {
  u8 path_type;
} aprs_path;

#seekto 0x136E;
struct {
  u8 low_speed;
  u8 high_speed;
  u8 slow_rate;
  u8 fast_rate;
  u8 turn_angle;
  u8 turn_slope;
  u8 turn_time;
} aprs_smartbeaconing;

#seekto 0x1361;
struct {
  u8 qsy_information_in_status;
  u8 qsy_tone_narrow;
  u8 qsy_shift_offset;
  u8 qsy_limit_distance;
} aprs_qsy;

#seekto 0x1800;
struct {
  char message_group_code[59];
} aprs_message;

// The editable bulletin group code is a 35-character field followed by a NUL
// terminator. The rest of this block is internal data and must be preserved;
// the D75 requires 0x1872 to stay b'000'.
#seekto 0x183B;
struct {
  char bulletin_group_code[35];
} aprs_bulletin;
"""

APRS_ICON_MAP = []
for _index, _name in enumerate(chirp_common.APRS_SYMBOLS):
    _symbol = chr(ord('!') + _index)
    _label = _name
    if chirp_common.APRS_SYMBOLS.count(_name) > 1:
        _label = '%s (%s)' % (_name, _symbol)
    APRS_ICON_MAP.append((_label, ord(_symbol)))

APRS_PATH_TYPES = [('New-N', 0), ('Others1', 3)]
APRS_DATA_BANDS = ['A-Band', 'B-Band']
APRS_DATA_SPEEDS = ['1200bps', '9600bps']
APRS_DCD_SENSES = ['Busy', 'Detect Data']
APRS_TX_DELAYS = [('200 ms', 2), ('300 ms', 3)]
APRS_PC_OUTPUTS = [('Off', 0), ('Raw Packets', 1)]
APRS_VOICE_ALERT_MODES = [('Off', 0), ('On', 1)]
APRS_QSY_DISTANCES = [('Off', 0), ('10 miles', 1), ('20 miles', 2)]
APRS_VOICE_ALERT_FREQUENCIES = [
    ('%.1f Hz' % tone, index)
    for index, tone in enumerate(chirp_common.TONES)]


def decode_call(call):
    return ''.join(str(c) for c in call if ord(str(c)) > 0)


def encode_call(call):
    return call[:8].ljust(8, '\x00')


DUPLEX = ['', '+', '-']
TUNE_STEPS = [5.0, 6.25, 8.33, 9.0, 10.0, 12.5, 15.0, 20.0, 25.0, 30.0, 50.0,
              100.0]
CROSS_MODES = ['DTCS->', 'Tone->DTCS', 'DTCS->Tone', 'Tone->Tone']
MODES = ['FM', 'DV', 'AM', 'LSB', 'USB', 'CW', 'NFM',
         'DV',  # Actually DR in the radio
         ]
DSQL_MODES = ['', 'Code', 'Callsign']
FINE_STEPS = [20, 100, 500, 1000]

# RX and TX menu settings, as presented by the "Menu (TX/RX)" pages of the
# OEM software
BEAT_SHIFTS = ['Type%i' % (i + 1) for i in range(8)]
USB_OUTPUTS = ['AF', 'IF', 'Detect']
MW_SW_ANTENNAS = ['ANT Connector', 'Bar Antenna']
TOT_TIMES = ['0.5', '1.0', '1.5', '2.0', '2.5', '3.0', '3.5', '4.0', '4.5',
             '5.0', '10.0']
MIC_SENSITIVITIES = ['High', 'Medium', 'Low']
SSB_HIGH_CUTS = ['2.2', '2.4', '2.6', '2.8', '3.0']
CW_WIDTHS = ['0.3', '0.5', '1.0', '1.5', '2.0']
AM_HIGH_CUTS = ['3.0', '4.5', '6.0', '7.5']
RESUME_MODES = ['Time Operate', 'Carrier Operate', 'Seek']
RESTART_TIMES = [str(i) for i in range(1, 11)]
# The TH-D74/TH-D75 store Auto Weather Scan in 15 minute units
AUTO_WEATHER_MAP = [('Off', 0), ('15', 1), ('30', 2), ('60', 4)]
CALL_KEYS = ['CALL', '1,750 [Hz]']
VOX_GAINS = [str(i) for i in range(10)]
VOX_DELAYS = ['250', '500', '750', '1000', '1500', '2000', '3000']
CW_PITCHES = ['400', '500', '600', '700', '800', '900', '1000']
CW_REVERSE = ['Normal', 'Reverse']
RECALL_METHODS = ['All Bands', 'Current Band']

# Menu (Configuration) settings
BACKLIGHT_CONTROLS = ['Manual', 'On', 'Auto', 'Auto (DC-IN)']
BACKLIGHT_TIMERS = [str(i) for i in range(10, 34)]
LCD_BRIGHTNESS = ['Low', 'Medium', 'High']
SINGLE_BAND_DISPLAYS = ['Off', 'GPS (Altitude)', 'GPS (GS)', 'Date',
                        'Demodulation Mode']
METER_TYPES = ['Type1', 'Type2', 'Type3']
BALANCES = ['A:100/B:0', 'A:100/B:25', 'A:100/B:50', 'A:100/B:75',
            'A:100/B:100', 'A:75/B:100', 'A:50/B:100', 'A:25/B:100',
            'A:0/B:100', 'Operation Band Only']


def _db_levels(low, high):
    return ['%d' % i if i == 0 else '%+d' % i for i in range(low, high + 1)]


# The equalizer bands are stored as the dB value offset by +9
EQ_TX_LEVELS = _db_levels(-9, 3)
EQ_RX_LEVELS = _db_levels(-9, 9)
BEEP_VOLUMES = ['VOL Link'] + ['Level %i' % i for i in range(1, 8)]
BATTERY_SAVERS = ['Off', '0.2', '0.4', '0.6', '0.8', '1.0', '2.0', '3.0',
                  '4.0', '5.0']
AUTO_POWER_OFFS = ['Off', '15', '30', '60']
CURSOR_SHIFTS = ['Off', '1.0', '1.5', '2.0']
UNITS_SPEED = ['mi/h , mile', 'km/h , km', 'knots , nm']
UNITS_ALTITUDE = ['feet , inch', 'm , mm']
UNITS_TEMPERATURE = ['degree F', 'degree C']
UNITS_LATLONG = ['dd mm.mm', 'dd mm ss.s']
UNITS_GRID = ['Maidenhead Grid', 'SAR Grid (CONV)', 'SAR Grid (CELL)']
PC_OUTPUTS = ['USB', 'Bluetooth']
USB_FUNCTIONS = ['COM + AF/IF Output', 'Mass Storage']
LANGUAGES = ['English', 'Japanese']

# PF key functions in the order the OEM software lists them. The radio
# stores the transceiver keys one higher than the list index and the
# microphone keys five higher, so the maps are explicit.
PF_KEY_FUNCTIONS = [
    'Recording',
    'Voice Message 1',
    'Voice Message 2',
    'Voice Message 3',
    'Voice Message 4',
    'Voice Guidance',
    'Battery Level',
    'VOX',
    'Group Name',
    'Balance',
    'GPS',
    'Track LOG',
    'SQL',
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
    'DTMF CH0',
    'ECHOLINK CH0',
    '1,750 [Hz] Tone',
    'M.IN',
]
MIC_PF_KEY_FUNCTIONS = [
    'Recording',
    'Voice Message 1',
    'Voice Message 2',
    'Voice Message 3',
    'Voice Message 4',
    'Voice Guidance',
    'Battery Level',
    'VOX',
    'Group Name',
    'Balance',
    'GPS',
    'Track LOG',
    'SQL',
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
    'DTMF CH0',
    'ECHOLINK CH0',
    '1,750 [Hz] Tone',
    'Screen Capture',
    'MODE',
    'MENU',
    'A/B',
    'VFO',
    'MR',
    'CALL',
    'MSG',
    'LIST',
    'BCON',
    'REV',
]
# The transceiver PF enum skips values 24-26 between LCD Brightness and
# DTMF CH0, so the tail of the list is offset by three.
PF_KEY_MAP = [(name, i + 1 if i <= 22 else i + 4)
              for i, name in enumerate(PF_KEY_FUNCTIONS)]
MIC_PF_KEY_MAP = [(name, i + 5) for i, name in enumerate(MIC_PF_KEY_FUNCTIONS)]


def _time_zone_entries():
    """Build the time zone map used by the OEM software.

    The radio stores the offset from UTC-14:00 in 15 minute units, so
    UTC-5:00 is 36 and UTC+8:45 is 91. The OEM menu presents the zone as
    separate hour and minute selectors, including a signed zero hour, so
    the minutes move in the same direction as the hour.
    """
    hours = [(-i, '-') for i in range(7, 0, -1)]
    hours += [(0, '-'), (0, '+')]
    hours += [(i, '+') for i in range(1, 15)]
    entries = []
    for hour, sign in hours:
        direction = -1 if sign == '-' else 1
        for minute in (0, 15, 30, 45):
            quarter_hours = 4 * hour + direction * (minute // 15)
            label = 'UTC %s%i:%02i' % (sign, abs(hour), minute)
            entries.append((label, 56 + quarter_hours))
    return entries


TIME_ZONES = _time_zone_entries()


class KenwoodGroup(chirp_common.NamedBank):
    def __init__(self, model, index):
        # Default name until we are initialized, then we will report
        # the value from memory
        super().__init__(model, index, 'GRP-%i' % index)

    def get_name(self):
        name = self._model._radio._memobj.names[
            GROUP_NAME_OFFSET + self._index].name
        return str(name).rstrip()

    def set_name(self, name):
        names = self._model._radio._memobj.names
        names[GROUP_NAME_OFFSET + self._index].name = str(name)[:16].ljust(16)
        super().set_name(name.strip())


class KenwoodTHD74Bankmodel(chirp_common.BankModel):
    channelAlwaysHasBank = True

    def get_num_mappings(self):
        return 30

    def get_mappings(self):
        groups = []
        for i in range(self.get_num_mappings()):
            groups.append(KenwoodGroup(self, i))
        return groups

    def add_memory_to_mapping(self, memory, bank):
        self._radio._memobj.flags[memory.number].group = bank.get_index()

    def remove_memory_from_mapping(self, memory, bank):
        self._radio._memobj.flags[memory.number].group = 0

    def get_mapping_memories(self, bank):
        features = self._radio.get_features()
        memories = []
        for i in range(0, features.memory_bounds[1]):
            if self._radio._memobj.flags[i].group == bank.get_index():
                memories.append(self._radio.get_memory(i))
        return memories

    def get_memory_mappings(self, memory):
        index = self._radio._memobj.flags[memory.number].group
        return [self.get_mappings()[index]]


@directory.register
class THD74Radio(chirp_common.CloneModeRadio,
                 chirp_common.IcomDstarSupport):
    VENDOR = "Kenwood"
    MODEL = "TH-D74 (clone mode)"
    BAUD_RATE = 9600
    HARDWARE_FLOW = sys.platform == "darwin"  # only OS X driver needs hw flow
    FORMATS = [directory.register_format('Kenwood MCP-D74', '*.d74')]
    TUNE_STEPS = TUNE_STEPS
    MODES = MODES
    MODE_DR = 7
    MCP_FILE_EXTENSION = '.d74'
    MCP_FILE_HEADER = D74_FILE_HEADER
    MCP_FILE_HEADER_SIZE = len(D74_FILE_HEADER)
    MCP_FILE_DATA_SIZE = None
    MCP_FILE_SIGNATURES = ((0, b'MCP-D74'),)

    _memsize = 0x7A300

    MEM_FORMAT = MEM_FORMAT + D74_MEM_FORMAT + D74_APRS_MEM_FORMAT

    MEMORY_CHANNEL_STRUCT = 'memory_channel'
    GROUP_LINKS_STRUCT = 'group_links'

    CONFIGURATION_GETTERS = (
        '_get_display_settings',
        '_get_audio_settings',
        '_get_battery_settings',
        '_get_bluetooth_settings',
        '_get_auxiliary_settings',
        '_get_date_time_settings',
        '_get_lock_settings',
        '_get_units_settings',
        '_get_interface_settings',
        '_get_system_settings',
    )

    def read_block(self, block, count=256):
        self.pipe.log('Reading block %i' % block)
        hdr = struct.pack(">cHH", b"R", block, 0)
        self.pipe.write(hdr)
        r = self.pipe.read(5)
        if len(r) != 5:
            raise errors.RadioError("Did not receive block response")

        cmd, _block, zero = struct.unpack(">cHH", r)
        if cmd != b"W" or _block != block:
            raise errors.RadioError("Invalid response: %s %i" % (cmd, _block))

        data = b""
        while len(data) < count:
            data += self.pipe.read(count - len(data))

        self.pipe.write(b'\x06')
        if self.pipe.read(1) != b'\x06':
            raise errors.RadioError("Did not receive post-block ACK!")

        return data

    def write_block(self, block, map, size=256):
        self.pipe.log('Writing block %i' % block)
        hdr = struct.pack(">cHH", b"W", block, size < 256 and size or 0)
        base = block * size
        data = map[base:base + size]
        self.pipe.write(hdr + data)
        self.pipe.flush()

        for i in range(10):
            ack = self.pipe.read(1)
            if ack != b'\x06':
                LOG.error('Ack for block %i was: %r' % (block, ack))
            else:
                break
        return ack == b'\x06'

    def download(self, raw=False, blocks=None):
        if blocks is None:
            blocks = range(self._memsize // 256)
        else:
            blocks = [b for b in blocks if b < self._memsize // 256]

        resp = self.command("0M PROGRAM")
        if not resp:
            raise errors.RadioNoResponse()
        if resp != "0M":
            raise errors.RadioError("Unexpected response to program command")

        allblocks = range(self._memsize // 256)
        self.pipe.baudrate = 57600
        self.pipe.read(1)
        data = b""
        LOG.debug("reading blocks %d..%d" % (blocks[0], blocks[-1]))
        total = len(blocks)
        count = 0
        for i in allblocks:
            if i not in blocks:
                data += 256 * b'\xff'
                continue
            data += self.read_block(i)
            count += 1
            if self.status_fn:
                s = chirp_common.Status()
                s.msg = "Cloning from radio"
                s.max = total
                s.cur = count
                self.status_fn(s)

        self.pipe.write(b"E")

        if raw:
            return data
        return memmap.MemoryMapBytes(data)

    def upload(self, blocks=None):
        if blocks is None:
            blocks = range((self._memsize // 256) - 2)
        else:
            blocks = [b for b in blocks if b < self._memsize // 256]

        resp = self.command("0M PROGRAM")
        if not resp:
            raise errors.RadioNoResponse()
        if resp != "0M":
            raise errors.RadioError("Unexpected response to program command")

        self.pipe.baudrate = 57600
        self.pipe.read(1)

        try:
            LOG.debug("writing blocks %d..%d" % (blocks[0], blocks[-1]))
            total = len(blocks)
            count = 0
            for i in blocks:
                r = self.write_block(i, self._mmap)
                count += 1
                if not r:
                    raise errors.RadioError("self NAK'd block %i" % i)
                if self.status_fn:
                    s = chirp_common.Status()
                    s.msg = "Cloning to radio"
                    s.max = total
                    s.cur = count
                    self.status_fn(s)
        finally:
            self.pipe.write(b"E")

    def command(self, cmd, timeout=1):
        start = time.time()

        data = b""
        LOG.debug("PC->D74: %s" % cmd)
        self.pipe.write((cmd + "\r").encode())
        while not data.endswith(b"\r") and (time.time() - start) < timeout:
            data += self.pipe.read(1)
        LOG.debug("D74->PC: %s" % data.strip())
        return data.decode().strip()

    def get_id(self):
        r = self.command("ID")
        if r.startswith("ID "):
            return r.split(" ")[1]
        if not r:
            raise errors.RadioNoResponse()
        raise errors.RadioError("Unexpected response to ID command")

    def _detect_baud(self):
        id = None
        for baud in [9600, 19200, 38400, 57600]:
            self.pipe.baudrate = baud
            try:
                self.pipe.write(b"\r\r")
            except Exception:
                break
            self.pipe.read(32)
            try:
                id = self.get_id()
                LOG.info("Radio %s at %i baud" % (id, baud))
                break
            except errors.RadioError:
                pass

        if id and not self.MODEL.startswith(id):
            raise errors.RadioError(_('Unsupported model %r') % id)
        elif id:
            return id
        else:
            raise errors.RadioNoResponse()

    def process_mmap(self):
        self._memobj = bitwise.parse(self.MEM_FORMAT, self._mmap)

    def sync_in(self):
        self._detect_baud()
        self._mmap = self.download()
        self.process_mmap()

    def sync_out(self):
        self._detect_baud()
        self.upload()

    def save_mmap(self, filename):
        if not filename.lower().endswith(self.MCP_FILE_EXTENSION):
            self._mcp_file_header = None
            self._mcp_file_tail = b''
            return super().save_mmap(filename)

        if self._mmap is None or len(self._mmap) != self._memsize:
            raise errors.RadioError(
                '%s image must be exactly 0x%X bytes' %
                (self.MODEL, self._memsize))

        header = getattr(self, '_mcp_file_header', None)
        if header is None:
            header = self.MCP_FILE_HEADER
        if header is None or len(header) != self.MCP_FILE_HEADER_SIZE:
            raise errors.RadioError(
                'Cannot save %s without a valid MCP file header' %
                self.MODEL)

        tail = getattr(self, '_mcp_file_tail', b'')
        if self.MCP_FILE_DATA_SIZE is not None:
            # Pad out the MCP data file to match OEM behavior
            minimum_tail = max(0, self.MCP_FILE_DATA_SIZE - self._memsize)
            if len(tail) < minimum_tail:
                tail += b'\xFF' * (minimum_tail - len(tail))

        with open(filename, 'wb') as fileobj:
            fileobj.write(header)
            fileobj.write(self._mmap.get_packed())
            fileobj.write(tail)
        LOG.info('Wrote MCP %s file', self.MCP_FILE_EXTENSION)

    def load_mmap(self, filename):
        if not filename.lower().endswith(self.MCP_FILE_EXTENSION):
            self._mcp_file_header = None
            self._mcp_file_tail = b''
            return super().load_mmap(filename)

        with open(filename, 'rb') as fileobj:
            filedata = fileobj.read()

        if not self.match_model(filedata, filename):
            raise errors.RadioError('Not a valid %s MCP image' % self.MODEL)

        header = filedata[:self.MCP_FILE_HEADER_SIZE]
        data = filedata[self.MCP_FILE_HEADER_SIZE:]
        if len(data) < self._memsize:
            raise errors.RadioError(
                '%s image is too short: got 0x%X bytes, expected at least '
                '0x%X' % (self.MODEL, len(data), self._memsize))

        self._mcp_file_header = header
        self._mcp_file_tail = data[self._memsize:]
        self._mmap = memmap.MemoryMapBytes(data[:self._memsize])
        LOG.info('Loaded MCP %s file with header 0x%X bytes',
                 self.MCP_FILE_EXTENSION, self.MCP_FILE_HEADER_SIZE)
        self.process_mmap()

    @classmethod
    def match_model(cls, filedata, filename):
        if not filename.lower().endswith(cls.MCP_FILE_EXTENSION):
            return False
        if len(filedata) < cls.MCP_FILE_HEADER_SIZE + cls._memsize:
            return False
        return any(filedata[offset:offset + len(signature)] == signature
                   for offset, signature in cls.MCP_FILE_SIGNATURES)

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.valid_tuning_steps = list(self.TUNE_STEPS)
        rf.valid_tmodes = ['', 'Tone', 'TSQL', 'DTCS', 'Cross']
        rf.valid_cross_modes = list(CROSS_MODES)
        rf.valid_duplexes = DUPLEX + ['split']
        rf.valid_skips = ['', 'S']
        rf.valid_modes = list(self.MODES)
        rf.valid_characters = chirp_common.CHARSET_ASCII
        rf.valid_name_length = 16
        rf.valid_bands = [(100000, 470000000)]
        rf.valid_special_chans = [x for x in EXTD_NUMBERS if x]
        rf.has_cross = True
        rf.has_dtcs_polarity = False
        rf.has_bank = True
        rf.has_bank_names = True
        rf.has_settings = True
        rf.can_odd_split = True
        rf.requires_call_lists = False
        rf.memory_bounds = (0, 999)
        return rf

    def _get_raw_memory(self, number):
        # Why Kenwood ... WHY?
        return self._memobj.memgroups[number // 6].memories[number % 6]

    def get_memory(self, number):
        if isinstance(number, str):
            extd_number = number
            number = 1000 + EXTD_NUMBERS.index(number)
        else:
            extd_number = None

        _mem = self._get_raw_memory(number)
        _flg = self._memobj.flags[number]

        is_empty = _flg.used == 0xFF
        mode_index = int(_mem.mode)
        if is_empty:
            mode_index = 0
        elif mode_index >= len(self.MODES):
            LOG.warning('%s: invalid mode %i in memory %s',
                        self.MODEL, mode_index, number)
            mode_index = 0
        if self.MODES[mode_index] == 'DV':
            mem = chirp_common.DVMemory()
        else:
            mem = chirp_common.Memory()

        mem.number = number
        if extd_number:
            mem.extd_number = extd_number
        if is_empty:
            mem.empty = True
            return mem

        mem.freq = int(_mem.freq)
        if 'Call' in mem.extd_number:
            name_index_adj = 5
        else:
            name_index_adj = 0
        _nam = self._memobj.names[number + name_index_adj]
        mem.name = str(_nam.name).rstrip().strip('\x00')
        mem.offset = int(_mem.offset)
        if _mem.split:
            mem.duplex = 'split'
        else:
            mem.duplex = DUPLEX[_mem.duplex]
        mem.tuning_step = self.TUNE_STEPS[_mem.tuning_step]
        mem.mode = self.MODES[mode_index]
        if mem.mode != 'DV':
            mem.rtone = chirp_common.TONES[_mem.rtone]
            mem.ctone = chirp_common.TONES[_mem.ctone]
            mem.dtcs = chirp_common.DTCS_CODES[_mem.dtcs_code]

        if _mem.tone_mode:
            mem.tmode = 'Tone'
        elif _mem.ctcss_mode:
            mem.tmode = 'TSQL'
        elif _mem.dtcs_mode:
            mem.tmode = 'DTCS'
        elif _mem.cross_mode:
            mem.tmode = 'Cross'
            mem.cross_mode = CROSS_MODES[_mem.cross_mode_mode]
        else:
            mem.tmode = ''

        mem.skip = _flg.lockout and 'S' or ''

        if mem.mode == 'DV':
            mem.dv_urcall = decode_call(_mem.dv_urcall)
            mem.dv_rpt1call = decode_call(_mem.dv_rpt1call)
            mem.dv_rpt2call = decode_call(_mem.dv_rpt2call)
            mem.dv_code = int(_mem.dv_code)

        if mem.extd_number:
            mem.immutable.append('empty')

        if 'WX' in mem.extd_number:
            mem.tmode = ''
            mem.immutable.extend(['rtone', 'ctone', 'dtcs', 'rx_dtcs',
                                  'tmode', 'cross_mode', 'dtcs_polarity',
                                  'skip', 'power', 'offset', 'mode',
                                  'tuning_step'])
        if 'Call' in mem.extd_number and mem.mode == 'DV':
            mem.immutable.append('mode')

        mem.extra = settings.RadioSettingGroup('extra', 'Extra')
        rs = settings.RadioSetting(
            'rptmode', 'DV Repeater Mode',
            settings.RadioSettingValueBoolean(_mem.mode == self.MODE_DR))
        if mem.mode != 'DV':
            rs.value.set_mutable(False)
        mem.extra.append(rs)
        return mem

    def _get_used_flag(self, mem):
        if mem.empty:
            return 0xFF
        if mem.duplex == 'split':
            freq = mem.offset
        else:
            freq = mem.freq

        if freq < chirp_common.to_MHz(150):
            return 0x00
        elif freq < chirp_common.to_MHz(400):
            return 0x01
        else:
            return 0x02

    def set_memory(self, mem):

        if mem.number > 999 and 'Call' in EXTD_NUMBERS[mem.number - 1000]:
            name_index_adj = 5
        else:
            name_index_adj = 0

        _mem = self._get_raw_memory(mem.number)
        _flg = self._memobj.flags[mem.number]
        _nam = self._memobj.names[mem.number + name_index_adj]

        was_empty = int(_flg.used) == 0xFF
        _flg.used = self._get_used_flag(mem)

        if mem.empty:
            _flg.lockout = 0
            _flg.group = 0
            _nam.name = ('\x00' * 16)
            _mem.set_raw(b'\xFF' * 40)
            return

        _mem.set_raw(b'\x00' * 40)
        # The OEM always initializes these two bits to 3 when it writes a
        # memory; the meaning is unknown.
        _mem.unknown5_2 = 3

        if was_empty:
            # New memories go to group 0 in case it wasn't cleared on delete
            _flg.group = 0

        _mem.freq = mem.freq
        _nam.name = mem.name.ljust(16)
        _mem.offset = int(mem.offset)
        if mem.duplex == 'split':
            _mem.split = True
            _mem.duplex = 0
            _mem.split_tuning_step = self.TUNE_STEPS.index(
                chirp_common.required_step(mem.offset))
        else:
            _mem.split = False
            _mem.duplex = DUPLEX.index(mem.duplex)
        _mem.tuning_step = self.TUNE_STEPS.index(mem.tuning_step)
        _mem.mode = self.MODES.index(mem.mode)
        _mem.narrow = mem.mode == 'NFM'
        _mem.rtone = chirp_common.TONES.index(mem.rtone)
        _mem.ctone = chirp_common.TONES.index(mem.ctone)
        _mem.dtcs_code = chirp_common.DTCS_CODES.index(mem.dtcs)

        _mem.tone_mode = mem.tmode == 'Tone'
        _mem.ctcss_mode = mem.tmode == 'TSQL'
        _mem.dtcs_mode = mem.tmode == 'DTCS'
        _mem.cross_mode = mem.tmode == 'Cross'

        if mem.tmode == 'Cross':
            _mem.cross_mode_mode = CROSS_MODES.index(mem.cross_mode)

        _flg.lockout = mem.skip == 'S'
        if isinstance(mem, chirp_common.DVMemory):
            _mem.dv_urcall = encode_call(mem.dv_urcall)
            _mem.dv_rpt1call = encode_call(mem.dv_rpt1call)
            _mem.dv_rpt2call = encode_call(mem.dv_rpt2call)
            _mem.dv_code = mem.dv_code
            if mem.extra and 'rptmode' in mem.extra:
                rptmode = bool(mem.extra['rptmode'].value)
            else:
                # Pasting a DV memory from another radio means we will
                # not have the extra.rptmode flag. So, assume repeater mode
                # if the rpt1call has a module in the last character
                rptmode = mem.dv_rpt1call.ljust(8)[7] != ' '
            if mem.mode == 'DV' and rptmode:
                _mem.mode = self.MODE_DR

    def get_raw_memory(self, number):
        return (repr(self._get_raw_memory(number)) +
                repr(self._memobj.flags[number]))

    @staticmethod
    def _list_setting(path, label, options, index):
        """Build a list setting from a memory value"""
        return settings.MemSetting(
            path, label,
            settings.RadioSettingValueList(options,
                                           current_index=int(index)))

    @staticmethod
    def _offset_setting(path, label, options, value):
        """Build a list setting stored as the 1-based index of the value"""
        return settings.MemSetting(
            path, label,
            settings.RadioSettingValueMap(
                [(opt, i + 1) for i, opt in enumerate(options)],
                mem_val=int(value)))

    @staticmethod
    def _bool_setting(path, label, value):
        return settings.MemSetting(
            path, label,
            settings.RadioSettingValueBoolean(int(value) != 0))

    @staticmethod
    def _integer_setting(path, label, value):
        # SmartBeaconing values are stored directly as unsigned bytes. Their
        # full valid UI ranges have not been established, so retain every
        # byte value rather than coercing unknown values.
        return settings.MemSetting(
            path, label,
            settings.RadioSettingValueInteger(0, 255, int(value)))

    def _smartbeaconing_settings(self, mem, prefix, slope_label,
                                 time_label):
        group = settings.RadioSettingGroup(prefix, 'SmartBeaconing')
        for field, label in (
                ('low_speed', 'Low Speed [mi/h]'),
                ('high_speed', 'High Speed [mi/h]'),
                ('slow_rate', 'Slow Rate [minutes]'),
                ('fast_rate', 'Fast Rate [seconds]'),
                ('turn_angle', 'Turn Angle [degree]'),
                ('turn_slope', slope_label),
                ('turn_time', time_label)):
            group.append(self._integer_setting(
                '%s.%s' % (prefix, field), label, getattr(mem, field)))
        return group

    def get_settings(self):
        txrx = settings.RadioSettingGroup('txrx', 'TX/RX')
        for getter in (self._get_rx_settings,
                       self._get_tx_settings,
                       self._get_rx_filter_settings,
                       self._get_scan_settings,
                       self._get_repeater_settings,
                       self._get_vox_settings,
                       self._get_cw_settings,
                       self._get_others_settings):
            group = getter()
            if group is not None:
                txrx.append(group)

        memchannel = self._get_memory_channel_settings()

        configuration = settings.RadioSettingGroup('configuration',
                                                   'Configuration')
        for name in self.CONFIGURATION_GETTERS:
            group = getattr(self, name)()
            if group is not None:
                configuration.append(group)

        if configuration.values():
            result = settings.RadioSettings(txrx, memchannel, configuration)
        else:
            result = settings.RadioSettings(txrx, memchannel)

        result.append(self._get_aprs_settings())
        return result

    def _get_aprs_settings(self):
        """Return APRS settings confirmed for the D74/D75 memory layout."""
        group = settings.RadioSettingGroup('aprs', 'APRS')
        basic = settings.RadioSettingGroup('aprs_basic', 'Basic Settings')
        basic.append(settings.MemSetting(
            'aprs_callsign.callsign', 'My Callsign',
            settings.RadioSettingValueString(
                0, 7,
                str(self._memobj.aprs_callsign.callsign).split(
                    '\x00')[0].rstrip(),
                autopad=True, mem_pad_char='\x00')))
        basic.append(settings.MemSetting(
            'aprs_icon.icon_name', 'Icon Name',
            settings.RadioSettingValueMap(
                APRS_ICON_MAP, mem_val=int(self._memobj.aprs_icon.icon_name))))
        basic.append(self._list_setting(
            'aprs.position_comment', 'Position Comment',
            chirp_common.APRS_POSITION_COMMENT,
            self._memobj.aprs.position_comment))
        basic.append(settings.MemSetting(
            'aprs_path.path_type', 'Packet Path Type',
            settings.RadioSettingValueMap(
                APRS_PATH_TYPES,
                mem_val=int(self._memobj.aprs_path.path_type))))
        basic.append(self._list_setting(
            'aprs_basic.data_band', 'Data Band', APRS_DATA_BANDS,
            self._memobj.aprs_basic.data_band))
        basic.append(self._list_setting(
            'aprs_basic.data_speed', 'Data Speed', APRS_DATA_SPEEDS,
            self._memobj.aprs_basic.data_speed))
        basic.append(self._list_setting(
            'aprs_basic.dcd_sense', 'DCD Sense', APRS_DCD_SENSES,
            self._memobj.aprs_basic.dcd_sense))
        basic.append(settings.MemSetting(
            'aprs_basic.tx_delay', 'Transmit Delay [ms]',
            settings.RadioSettingValueMap(
                APRS_TX_DELAYS,
                mem_val=int(self._memobj.aprs_basic.tx_delay))))
        locks = settings.RadioSettingSubGroup('aprs_lock', 'APRS Lock')
        locks.append(self._bool_setting(
            'aprs_lock.lock_frequency', 'Frequency',
            self._memobj.aprs_lock.lock_frequency))
        locks.append(self._bool_setting(
            'aprs_lock.lock_ptt', 'PTT', self._memobj.aprs_lock.lock_ptt))
        locks.append(self._bool_setting(
            'aprs_lock.lock_aprs_key', 'APRS Key',
            self._memobj.aprs_lock.lock_aprs_key))
        basic.append(locks)
        group.append(basic)

        qsy = settings.RadioSettingGroup('aprs_qsy', 'QSY Information')
        for field, label in (
                ('qsy_information_in_status', 'QSY Information in Status'),
                ('qsy_tone_narrow', 'Tone/Narrow'),
                ('qsy_shift_offset', 'Shift/Offset')):
            qsy.append(self._bool_setting(
                'aprs_qsy.%s' % field, label,
                getattr(self._memobj.aprs_qsy, field)))
        qsy.append(settings.MemSetting(
            'aprs_qsy.qsy_limit_distance', 'QSY Limit Distance [mile]',
            settings.RadioSettingValueMap(
                APRS_QSY_DISTANCES,
                mem_val=int(self._memobj.aprs_qsy.qsy_limit_distance))))
        group.append(qsy)

        group.append(self._smartbeaconing_settings(
            self._memobj.aprs_smartbeaconing, 'aprs_smartbeaconing',
            'Tune Slope [10 degree/speed]', 'Tune Time [seconds]'))

        others = settings.RadioSettingGroup('aprs_others', 'Others')
        others.append(settings.MemSetting(
            'aprs_pc_output.pc_output', 'PC Output',
            settings.RadioSettingValueMap(
                APRS_PC_OUTPUTS,
                mem_val=int(self._memobj.aprs_pc_output.pc_output))))
        others.append(settings.MemSetting(
            'aprs_voice_alert.voice_alert', 'Voice Alert',
            settings.RadioSettingValueMap(
                APRS_VOICE_ALERT_MODES,
                mem_val=int(self._memobj.aprs_voice_alert.voice_alert))))
        voice_alert = self._memobj.aprs_voice_alert
        others.append(settings.MemSetting(
            'aprs_voice_alert.voice_alert_frequency',
            'Voice Alert Frequency',
            settings.RadioSettingValueMap(
                APRS_VOICE_ALERT_FREQUENCIES,
                mem_val=int(voice_alert.voice_alert_frequency))))
        others.append(settings.MemSetting(
            'aprs_message.message_group_code', 'Message Group Code',
            settings.RadioSettingValueString(
                0, 59,
                str(self._memobj.aprs_message.message_group_code).split(
                    '\x00')[0].rstrip(),
                autopad=True, mem_pad_char='\x00')))
        others.append(settings.MemSetting(
            'aprs_bulletin.bulletin_group_code', 'Bulletin Group Code',
            settings.RadioSettingValueString(
                0, 35,
                str(self._memobj.aprs_bulletin.bulletin_group_code).split(
                    '\x00')[0].rstrip(),
                autopad=True, mem_pad_char='\x00')))
        group.append(others)
        return group

    def _get_rx_settings(self):
        _menu = self._memobj.menu_1000
        group = settings.RadioSettingGroup('rx', 'RX')
        group.append(self._list_setting(
            'menu_1000.beat_shift', 'Beat Shift',
            BEAT_SHIFTS, _menu.beat_shift))
        group.append(self._list_setting(
            'menu_1000.usb_output', 'USB Output Select',
            USB_OUTPUTS, _menu.usb_output))
        group.append(self._list_setting(
            'menu_1000.mw_sw_antenna', 'MW/SW Antenna',
            MW_SW_ANTENNAS, _menu.mw_sw_antenna))
        group.append(self._bool_setting(
            'menu_1000.wx_alert', 'WX Alert', _menu.wx_alert))
        return group

    def _get_tx_settings(self):
        _menu = self._memobj.menu_1000
        group = settings.RadioSettingGroup('tx', 'TX')
        group.append(self._bool_setting(
            'menu_1000.tx_inhibit', 'Transmit Inhibit', _menu.tx_inhibit))
        group.append(self._list_setting(
            'menu_1000.tot', 'Time-out Timer [min]', TOT_TIMES, _menu.tot))
        group.append(self._list_setting(
            'menu_1000.mic_sensitivity', 'Microphone Sensitivity',
            MIC_SENSITIVITIES, _menu.mic_sensitivity))
        return group

    def _get_rx_filter_settings(self):
        _filt = self._memobj.menu_1000
        group = settings.RadioSettingGroup('rx_filter', 'RX Filter')
        group.append(self._list_setting(
            'menu_1000.ssb_high_cut', 'SSB High Cut [kHz]',
            SSB_HIGH_CUTS, _filt.ssb_high_cut))
        group.append(self._list_setting(
            'menu_1000.cw_width', 'CW Width [kHz]',
            CW_WIDTHS, _filt.cw_width))
        group.append(self._list_setting(
            'menu_1000.am_high_cut', 'AM High Cut [kHz]',
            AM_HIGH_CUTS, _filt.am_high_cut))
        return group

    def _get_scan_settings(self):
        _scan = self._memobj.menu_100C
        group = settings.RadioSettingGroup('scan', 'Scan')
        group.append(self._list_setting(
            'menu_100C.resume_analog', 'Resume (Analog)',
            RESUME_MODES, _scan.resume_analog))
        group.append(self._list_setting(
            'menu_100C.resume_digital', 'Resume (Digital)',
            RESUME_MODES, _scan.resume_digital))
        group.append(self._offset_setting(
            'menu_100C.time_restart', 'Time Restart [s]',
            RESTART_TIMES, _scan.time_restart))
        group.append(self._offset_setting(
            'menu_100C.carrier_restart', 'Carrier Restart [s]',
            RESTART_TIMES, _scan.carrier_restart))
        group.append(self._bool_setting(
            'menu_100C.scan_auto_backlight', 'Scan Auto Backlight',
            _scan.scan_auto_backlight))
        group.append(settings.MemSetting(
            'menu_100C.auto_weather_scan', 'Auto Weather Scan [min]',
            settings.RadioSettingValueMap(
                AUTO_WEATHER_MAP, mem_val=int(_scan.auto_weather_scan))))
        return group

    def _get_repeater_settings(self):
        _rep = self._memobj.menu_1018
        group = settings.RadioSettingGroup('repeater', 'Repeater')
        group.append(self._bool_setting(
            'menu_1018.auto_offset', 'Auto Offset', _rep.auto_offset))
        group.append(self._list_setting(
            'menu_1018.call_key', 'CALL Key', CALL_KEYS, _rep.call_key))
        group.append(self._bool_setting(
            'menu_1018.tx_hold_1750', '1,750 [Hz] TX Hold',
            _rep.tx_hold_1750))
        return group

    def _get_vox_settings(self):
        _vox = self._memobj.menu_1018
        group = settings.RadioSettingGroup('vox', 'VOX')
        group.append(self._bool_setting(
            'menu_1018.vox_enabled', 'VOX', _vox.vox_enabled))
        group.append(self._list_setting(
            'menu_1018.vox_gain', 'Gain', VOX_GAINS, _vox.vox_gain))
        group.append(self._list_setting(
            'menu_1018.vox_delay', 'Delay [ms]', VOX_DELAYS, _vox.vox_delay))
        group.append(self._bool_setting(
            'menu_1018.tx_on_busy', 'TX on Busy', _vox.tx_on_busy))
        return group

    def _get_cw_settings(self):
        _cw = self._memobj.menu_1024
        group = settings.RadioSettingGroup('cw', 'CW')
        group.append(self._list_setting(
            'menu_1024.cw_pitch', 'Pitch Frequency [Hz]',
            CW_PITCHES, _cw.cw_pitch))
        group.append(self._list_setting(
            'menu_1024.cw_reverse', 'Reverse', CW_REVERSE, _cw.cw_reverse))
        return group

    def _get_others_settings(self):
        _oth = self._memobj.menu_1024
        group = settings.RadioSettingGroup('others', 'Others')
        group.append(self._bool_setting(
            'menu_1024.qso_log', 'QSO Log', _oth.qso_log))
        led = settings.RadioSettingSubGroup('led', 'LED Control')
        led.append(self._bool_setting(
            'menu_1024.led_receive', 'Receive', _oth.led_receive))
        led.append(self._bool_setting(
            'menu_1024.led_fm_radio', 'FM Radio', _oth.led_fm_radio))
        group.append(led)
        return group

    def _get_memory_channel_settings(self):
        _mc = getattr(self._memobj, self.MEMORY_CHANNEL_STRUCT)
        _links = getattr(self._memobj, self.GROUP_LINKS_STRUCT)
        group = settings.RadioSettingGroup('memory_channel',
                                           'Memory Channel')
        group.append(self._list_setting(
            '%s.recall_method' % self.MEMORY_CHANNEL_STRUCT,
            'Recall Method', RECALL_METHODS, _mc.recall_method))

        # Group links name the group they select, so they have to be
        # built from the current group names in memory
        links = [('Not Linked', 0xFF)]
        for i in range(30):
            name = str(self._memobj.names[GROUP_NAME_OFFSET + i].name)
            links.append((name.split('\x00')[0].rstrip() or
                          'Group %i' % (i + 1), i))
        for i in range(len(_links.group_link)):
            group.append(settings.MemSetting(
                '%s.group_link[%i]' % (self.GROUP_LINKS_STRUCT, i),
                'Group Link %i' % i,
                settings.RadioSettingValueMap(
                    links, mem_val=int(_links.group_link[i]))))
        return group

    def _get_display_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('display', 'Display')
        group.append(self._list_setting(
            'config.backlight_control', 'Backlight Control',
            BACKLIGHT_CONTROLS, _cfg.backlight_control))
        group.append(settings.MemSetting(
            'config.backlight_timer', 'Backlight Timer [s]',
            settings.RadioSettingValueMap(
                [(value, int(value)) for value in BACKLIGHT_TIMERS],
                mem_val=int(_cfg.backlight_timer))))
        group.append(self._list_setting(
            'config.lcd_brightness', 'LCD Brightness',
            LCD_BRIGHTNESS, _cfg.lcd_brightness))
        group.append(settings.MemSetting(
            'display_settings.power_on_message', 'Message',
            settings.RadioSettingValueString(
                0, 16,
                str(self._memobj.display_settings.power_on_message).split(
                    '\x00')[0], autopad=True, mem_pad_char='\x00')))
        group.append(self._list_setting(
            'config.single_band_display', 'Single Band Display',
            SINGLE_BAND_DISPLAYS, _cfg.single_band_display))
        group.append(self._list_setting(
            'config.meter_type', 'Meter Type', METER_TYPES, _cfg.meter_type))
        return group

    def _get_audio_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('audio', 'Audio')
        group.append(self._list_setting(
            'config.balance', 'Balance', BALANCES, _cfg.balance))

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
                '%s [kHz]' % band, EQ_TX_LEVELS,
                _cfg.tx_equalizer_level[i]))
        group.append(tx_levels)

        rx_levels = settings.RadioSettingSubGroup(
            'rx_equalizer_level', 'RX Equalizer Level')
        for i, band in enumerate(('0.4', '0.8', '1.6', '3.2', '6.4')):
            rx_levels.append(self._list_setting(
                'config.rx_equalizer_level[%i]' % i,
                '%s [kHz]' % band, EQ_RX_LEVELS,
                _cfg.rx_equalizer_level[i]))
        group.append(rx_levels)

        group.append(self._bool_setting(
            'config.beep', 'Beep', _cfg.beep))
        group.append(self._list_setting(
            'config.beep_volume', 'Beep Volume',
            BEEP_VOLUMES, _cfg.beep_volume))
        return group

    def _get_battery_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('battery', 'Battery')
        group.append(self._list_setting(
            'config.battery_saver', 'Battery Saver [s]',
            BATTERY_SAVERS, _cfg.battery_saver))
        group.append(self._list_setting(
            'config.auto_power_off', 'Auto Power Off [min]',
            AUTO_POWER_OFFS, _cfg.auto_power_off))
        group.append(self._bool_setting(
            'config.charging', 'Charging', _cfg.charging))
        return group

    def _get_bluetooth_settings(self):
        group = settings.RadioSettingGroup('bluetooth', 'Bluetooth')
        group.append(self._bool_setting(
            'config.bluetooth', 'Bluetooth', self._memobj.config.bluetooth))
        return group

    def _get_auxiliary_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('auxiliary', 'Auxiliary')
        group.append(settings.MemSetting(
            'config.pf1_key', 'PF1 Key',
            settings.RadioSettingValueMap(
                PF_KEY_MAP, mem_val=int(_cfg.pf1_key))))
        group.append(settings.MemSetting(
            'config.pf2_key', 'PF2 Key',
            settings.RadioSettingValueMap(
                PF_KEY_MAP, mem_val=int(_cfg.pf2_key))))

        mic = settings.RadioSettingSubGroup('mic_pf_key', 'Mic PF Key')
        for i, label in enumerate(('PF1 (Mic)', 'PF2 (Mic)', 'PF3 (Mic)')):
            field = ('mic_pf1_key', 'mic_pf2_key', 'mic_pf3_key')[i]
            mic.append(settings.MemSetting(
                'config.%s' % field, label,
                settings.RadioSettingValueMap(
                    MIC_PF_KEY_MAP, mem_val=int(getattr(_cfg, field)))))
        group.append(mic)

        group.append(self._list_setting(
            'config.cursor_shift', 'Cursor Shift [s]',
            CURSOR_SHIFTS, _cfg.cursor_shift))
        group.append(settings.MemSetting(
            'config.secret_access_code', 'Secret Access Code',
            settings.RadioSettingValueString(
                3, 3, str(_cfg.secret_access_code), autopad=False)))
        return group

    def _get_date_time_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('date_time', 'Date & Time')
        timezone = settings.RadioSettingSubGroup('time_zone', 'Time Zone')
        timezone.append(settings.MemSetting(
            'config.time_zone', 'Time Zone',
            settings.RadioSettingValueMap(
                TIME_ZONES, mem_val=int(_cfg.time_zone))))
        group.append(timezone)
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
        group.append(self._bool_setting(
            'config.volume_lock', 'Volume Lock', _cfg.volume_lock))
        return group

    def _get_units_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('units', 'Units')
        group.append(self._list_setting(
            'config.speed_distance', 'Speed, Distance',
            UNITS_SPEED, _cfg.speed_distance))
        group.append(self._list_setting(
            'config.altitude_rain', 'Altitude, Rain',
            UNITS_ALTITUDE, _cfg.altitude_rain))
        group.append(self._list_setting(
            'config.temperature', 'Temperature',
            UNITS_TEMPERATURE, _cfg.temperature))
        group.append(self._list_setting(
            'config.lat_long', 'Latitude, Longitude',
            UNITS_LATLONG, _cfg.lat_long))
        group.append(self._list_setting(
            'config.grid_square', 'Grid Square Format',
            UNITS_GRID, _cfg.grid_square))
        return group

    def _get_interface_settings(self):
        _cfg = self._memobj.config
        group = settings.RadioSettingGroup('interface', 'Interface')
        group.append(self._list_setting(
            'config.usb_function', 'USB Function',
            USB_FUNCTIONS, _cfg.usb_function))
        for field, label in (
                ('pc_output_gps', 'PC Output (GPS)'),
                ('pc_output_aprs', 'PC Output (APRS)'),
                ('pc_input_kiss', 'PC Input/Output (KISS)'),
                ('pc_input_dvdr', 'PC Input/Output (DV/DR)'),
                ('pc_input_dvgateway', 'PC Input/Output (DV Gateway)')):
            group.append(self._list_setting(
                'config.%s' % field, label, PC_OUTPUTS,
                getattr(_cfg, field)))
        return group

    def _get_system_settings(self):
        group = settings.RadioSettingGroup('system', 'System')
        group.append(self._list_setting(
            'config.language', 'Language', LANGUAGES,
            self._memobj.config.language))
        return group

    def set_settings(self, new_settings):
        new_settings.apply_to(self._memobj)

    def get_bank_model(self):
        return KenwoodTHD74Bankmodel(self)


@directory.register
class THD75Radio(THD74Radio):
    MODEL = 'TH-D75'
    FORMATS = [directory.register_format('Kenwood MCP-D75', '*.d75')]
    MCP_FILE_EXTENSION = '.d75'
    MCP_FILE_HEADER = D75_FILE_HEADER
    MCP_FILE_HEADER_SIZE = len(D75_FILE_HEADER)
    MCP_FILE_DATA_SIZE = None
    MCP_FILE_SIGNATURES = ((0, b'MCP-D75'),)
