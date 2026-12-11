import datetime
import glob
import json
import logging
import lzma
import math
import os

import requests
import wx

from chirp import chirp_common
from chirp import errors
from chirp import platform as chirp_platform
from chirp import settings
from chirp.sources import base
from chirp.sources import fips

_ = wx.GetTranslation
LOG = logging.getLogger(__name__)

NA_COUNTRIES = [
    'United States',
    'Canada',
    'Mexico',
]
MEXICO_STATES = [
    "Aguascalientes", "Baja California Sur", "Baja California",
    "Campeche", "Chiapas", "Chihuahua", "Coahuila", "Colima",
    "Durango", "Guanajuato", "Guerrero", "Hidalgo", "Jalisco",
    "Mexico City", "Mexico", "Michoacán", "Morelos", "Nayarit",
    "Nuevo Leon", "Puebla", "Queretaro", "Quintana Roo", "San Luis Potosi",
    "Sinaloa", "Sonora", "Tabasco", "Tamaulipas", "Tlaxcala", "Veracruz",
    "Yucatan", "Zacatecas",
]
STATES = {
    'United States': [s for s, i in fips.FIPS_STATES.items()
                      if isinstance(i, int)],
    'Canada': [s for s, i in fips.FIPS_STATES.items()
               if isinstance(i, str)],
    'Mexico': MEXICO_STATES,
}
MODES = ['FM', 'DV', 'DMR', 'DN']
KM_PER_MILE = 1.609344


def parse_tone(val):
    if val.startswith('D'):
        mode = 'DTCS'
        val = int(val[1:])
    elif '.' in val:
        mode = 'Tone'
        val = float(val)
    elif val in ('CSQ', 'Restricted'):
        val = mode = None
    elif val:
        LOG.warning('Unsupported PL format: %r' % val)
        val = mode = None
    else:
        val = mode = None
    return mode, val


def distance(lat_a, lon_a, lat_b, lon_b):
    lat_a = math.radians(lat_a)
    lon_a = math.radians(lon_a)

    lat_b = math.radians(lat_b)
    lon_b = math.radians(lon_b)

    earth_radius_km = 6371

    dlon = lon_b - lon_a
    dlat = lat_b - lat_a

    a = math.sin(dlat / 2)**2 + math.cos(lat_a) * \
        math.cos(lat_b) * math.sin(dlon / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return earth_radius_km * c


def convert_distance(value, from_unit, to_unit):
    if from_unit == to_unit:
        return value
    if from_unit == 'km' and to_unit == 'mi':
        return value / KM_PER_MILE
    if from_unit == 'mi' and to_unit == 'km':
        return value * KM_PER_MILE
    raise ValueError('Unsupported distance units: %s to %s' % (
        from_unit, to_unit))


def direction(lat_a, lon_a, lat_b, lon_b):
    """Return the 16-point compass direction from A to B."""
    lat_a = math.radians(lat_a)
    lon_a = math.radians(lon_a)
    lat_b = math.radians(lat_b)
    lon_b = math.radians(lon_b)

    dlon = lon_b - lon_a
    y = math.sin(dlon) * math.cos(lat_b)
    x = (math.cos(lat_a) * math.sin(lat_b) -
         math.sin(lat_a) * math.cos(lat_b) * math.cos(dlon))
    bearing = (math.degrees(math.atan2(y, x)) + 360) % 360
    compass_points = ('N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE',
                      'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW')
    return compass_points[int((bearing + 11.25) / 22.5) % 16]


def item_coordinates(item):
    try:
        return float(item['Lat']), float(item['Long'])
    except (KeyError, TypeError, ValueError):
        return None


class RepeaterBook(base.NetworkResultRadio):
    VENDOR = 'RepeaterBook'

    def get_label(self):
        return 'RepeaterBook'

    @staticmethod
    def get_resource_name(service, country, state):
        if country not in STATES:
            # Hack around the translated "All" string in the UI
            state = 'all'
        return 'rb%s-%s-%s.json' % (service,
                                    country.lower().replace(' ', '_'),
                                    state.lower().replace(' ', '_'))

    def get_data(self, status, country, state, service):
        # Ideally we would be able to pull the whole database, but right
        # now this is limited to 3500 results, so we need to filter and
        # cache by state to stay under that limit.
        fn = self.get_resource_name(service, country, state)
        db_dir = chirp_platform.get_platform().config_file('repeaterbook')
        try:
            os.mkdir(db_dir)
        except FileExistsError:
            pass
        except Exception as e:
            LOG.exception('Failed to create %s: %s' % (db_dir, e))
            status.set_fail(_('Internal error - check log'))
            return
        data_file = os.path.join(db_dir, fn)
        try:
            modified = os.path.getmtime(data_file)
        except FileNotFoundError:
            modified = 0
        modified_dt = datetime.datetime.fromtimestamp(modified)
        interval = datetime.timedelta(days=30)
        if datetime.datetime.now() - modified_dt < interval:
            return data_file
        if modified == 0:
            LOG.debug('RepeaterBook database %s not cached' % fn)
        else:
            LOG.debug('RepeaterBook database %s too old: %s',
                      fn, modified_dt)

        try:
            with open(data_file, 'rb') as f:
                data = json.loads(f.read())
                etag = data.get('ETag')
        except Exception as e:
            LOG.warning('Failed to load cached data from %s: %s',
                        data_file, e)
            etag = None

        headers = dict(base.HEADERS)
        if etag:
            headers['If-None-Match'] = etag
        try:
            r = requests.get('https://data.chirpmyradio.com/rb/%s.xz' % fn,
                             headers=headers,
                             stream=True)
        except requests.exceptions.RequestException as e:
            LOG.warning('Failed to fetch data from RepeaterBook: %s' % e)
            if modified:
                # If we have a cached file, it's better than nothing so use
                # it since the server was not contactable
                status.send_status(_('Using cached data'), 50)
                return data_file
        if r.status_code == 304:
            status.send_status(_('Using cached data'), 50)
            LOG.debug('Server reports no changes so marking our cache '
                      'as current')
            os.utime(data_file, None)
            status.send_status(_('Complete'), 50)
            return data_file
        elif r.status_code != 200:
            if modified:
                # If we have a cached file, it's better than nothing, so use
                # it since the server refused.
                status.send_status(_('Using cached data'), 50)
                return data_file
            status.send_fail(_('Got error code %i (%s) from server') % (
                r.status_code, r.reason))
            LOG.error('Repeaterbook query %r returned %i (%s)',
                      r.url, r.status_code, r.reason)
            return

        chunk_size = 8192
        probable_end = 3 << 20
        counter = 0
        data = b''
        decomp = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
        for chunk in r.iter_content(chunk_size=chunk_size):
            chunk = decomp.decompress(chunk)
            data += chunk
            counter += len(chunk)
            status.send_status(_('Downloading'), counter / probable_end * 50)

        try:
            results = json.loads(data)
        except Exception as e:
            LOG.exception('Invalid JSON in response: %s' % e)
            LOG.error('Repeaterbook query %r returned %i',
                      r.url, r.status_code)
            LOG.error('Start of data:%s%s', os.linesep, data[:256])
            status.send_fail(_('RepeaterBook returned invalid response'))
            return

        try:
            results['ETag'] = r.headers.get('ETag')
            tmp = data_file + '.tmp'
            with open(tmp, 'wb') as f:
                f.write(json.dumps(results).encode('utf-8'))
        except Exception as e:
            LOG.exception('Failed to write data to %s: %s' % (tmp, e))
            status.send_fail(_('Failed to write RepeaterBook data to disk'))
            return

        if results['count']:
            try:
                os.rename(tmp, data_file)
            except FileExistsError:
                # Windows can't do atomic rename
                os.remove(data_file)
                os.rename(tmp, data_file)
        else:
            os.remove(tmp)
            status.send_fail(_('No results!'))
            return

        status.send_status(_('Download complete'), 50)
        return data_file

    def _merge_cached(self, service, country, data, exclude_file):
        db_dir = chirp_platform.get_platform().config_file('repeaterbook')
        fn_pat = 'rb%s-%s-%s.json' % (service,
                                      country.lower().replace(' ', '_'),
                                      '*')
        other_files = glob.glob(os.path.join(db_dir, fn_pat))
        for fn in other_files:
            if fn == exclude_file:
                continue
            with open(fn, 'rb') as f:
                d = json.loads(f.read())
                data['results'].extend(d['results'])
                data['count'] += d['count']
            LOG.debug('Loading %i cached entries from %s for proximity search',
                      d['count'], os.path.basename(fn))

    def item_to_memory(self, item, fmconv):
        should_dstar = (
            item.get('D-Star') == 'Yes' and not (
                item.get('FM Analog') == 'Yes' and fmconv))
        if should_dstar:
            m = chirp_common.DVMemory()
            m.dv_urcall = 'CQCQCQ'.ljust(8)
            m.dv_rpt1call = item.get('Callsign')[:8].ljust(8)
            m.dv_rpt2call = item.get('Callsign')[:8].ljust(8)
        else:
            m = chirp_common.Memory()
        m.freq = chirp_common.parse_freq(item['Frequency'])
        try:
            m.tuning_step = chirp_common.required_step(m.freq)
        except errors.InvalidDataError as e:
            LOG.debug(e)
        txf = chirp_common.parse_freq(item['Input Freq'])
        if txf == 0:
            m.duplex = 'off'
        else:
            chirp_common.split_to_offset(m, m.freq, txf)
        txm, tx = parse_tone(item['PL'])
        rxm, rx = parse_tone(item['TSQ'])
        chirp_common.split_tone_decode(m, (txm, tx, 'N'), (rxm, rx, 'N'))
        if item['DMR'] == 'Yes':
            m.mode = 'DMR'
        elif item['D-Star'] == 'Yes':
            m.mode = 'DV'
        elif item['System Fusion'] == 'Yes':
            m.mode = 'DN'
        elif item['FM Analog'] == 'Yes':
            m.mode = 'FM'
        else:
            LOG.warning('Unable to determine mode for repeater %s' % (
                item['Rptr ID']))
            return None
        if 'State' in item and 'County' in item:
            m.comment = (
                '%(Callsign)s near %(Nearest City)s, %(County)s County, '
                '%(State)s %(Use)s') % item
        else:
            m.comment = (
                '%(Callsign)s near %(Nearest City)s, %(Region)s '
                '%(Use)s') % item
        m.comment += ' ' + item.get('Notes', '')
        m.comment = m.comment.strip()
        m.name = item['Landmark'] or item['Callsign']
        return m

    @staticmethod
    def add_distance_extra(memory, distance_km, direction, distance_unit):
        memory.extra = settings.RadioSettingGroup('Extra', 'extra')
        display_distance = convert_distance(distance_km, 'km', distance_unit)
        unit_label = 'mi' if distance_unit == 'mi' else 'km'
        distance_value = settings.RadioSettingValueFloat(
            0, 20016, display_distance, 0.1, 1)
        distance_value.set_mutable(False)
        memory.extra.append(settings.RadioSetting(
            'distance', 'Distance (%s)' % unit_label, distance_value))

        direction_value = settings.RadioSettingValueString(
            1, 20, direction, autopad=False)
        direction_value.set_mutable(False)
        memory.extra.append(settings.RadioSetting(
            'direction', 'Direction', direction_value))

    def do_fetch(self, status, params):
        lat = params.pop('lat')
        lon = params.pop('lon')
        has_location = (lat not in (None, '') and lon not in (None, ''))
        lat = float(lat or 0)
        lon = float(lon or 0)
        dist = float(params.pop('dist') or 0)
        distance_unit = params.pop('distance_unit', 'km')
        search_filter = params.pop('filter', '')
        bands = params.pop('bands', [])
        modes = params.pop('modes', [])
        fmconv = params.pop('fmconv', False)
        openonly = params.pop('openonly')
        cached = params.pop('cached')

        data_file = self.get_data(status,
                                  params.get('country'),
                                  params.pop('state'),
                                  params.get('service', ''))
        if not data_file:
            return

        data = json.loads(open(data_file, 'rb').read())
        if has_location and dist and cached:
            self._merge_cached(params.get('service', ''),
                               params.get('country'),
                               data, data_file)

        status.send_status(_('Parsing'), 50)

        def sorter(item):
            if not has_location:
                # No sort if not provided
                return 0
            coords = item_coordinates(item)
            if not coords:
                # Invalid or missing coordinates
                return 0
            return distance(lat, lon, *coords)

        def match(item):
            search_fields = ('County', 'State', 'Landmark', 'Nearest City',
                             'Callsign', 'Region', 'Notes')
            content = ' '.join(item.get(k) or '' for k in search_fields
                               if k in item)
            return (not search_filter or
                    search_filter.lower() in content.lower())

        def open_repeater(item):
            return item['Use'] == 'OPEN'

        def included_band(item):
            if not bands:
                return True
            for lo, hi in bands:
                if lo < chirp_common.parse_freq(item['Frequency']) < hi:
                    return True
            return False

        i = 0
        for item in sorted(data['results'], key=sorter):
            if not item:
                continue
            if openonly and not open_repeater(item):
                continue
            if item['Operational Status'] != 'On-air':
                continue
            coords = item_coordinates(item)
            if dist and has_location:
                if not coords or distance(lat, lon, *coords) > dist:
                    continue
            if not match(item):
                continue
            if not included_band(item):
                continue
            try:
                m = self.item_to_memory(item, fmconv)
            except Exception as e:
                LOG.warning('Unable to convert repeater %s: %s',
                            item['Rptr ID'], e)
                continue
            if not m:
                continue
            # Convert any non-FM repeater to FM if user requested it
            if m.mode != 'FM' and fmconv and item.get('FM Analog') == 'Yes':
                LOG.debug('Converting repeater %r from %r to FM: %s',
                          item['Rptr ID'], m.mode, m.comment)
                m.mode = 'FM'
            if modes and m.mode not in modes:
                continue
            if has_location and coords:
                distance_km = distance(lat, lon, *coords)
                self.add_distance_extra(
                    m, distance_km, direction(lat, lon, *coords),
                    distance_unit)
            m.number = i
            i += 1
            self._memories.append(m)

        self.MODEL = '%s %s' % (params.get('country'),
                                params.get('service_display') or 'Result')

        if not self._memories:
            status.send_fail(_('No results!'))
            return

        status.send_end()


ROW_COUNTRIES = [
    "Albania",
    "Andorra",
    "Argentina",
    "Australia",
    "Austria",
    "Azerbaijan",
    "Bahamas",
    "Barbados",
    "Belarus",
    "Belgium",
    "Belize",
    "Bolivia",
    "Bosnia and Herzegovina",
    "Brazil",
    "Bulgaria",
    "Caribbean Netherlands",
    "Cayman Islands",
    "Chile",
    "China",
    "Colombia",
    "Costa Rica",
    "Croatia",
    "Curacao",
    "Cyprus",
    "Czech Republic",
    "Denmark",
    "Dominican Republic",
    "Ecuador",
    "El Salvador",
    "Estonia",
    "Faroe Islands",
    "Finland",
    "France",
    "Georgia",
    "Germany",
    "Greece",
    "Grenada",
    "Guatemala",
    "Guernsey",
    "Haiti",
    "Honduras",
    "Hungary",
    "Iceland",
    "India",
    "Indonesia",
    "Ireland",
    "Isle of Man",
    "Israel",
    "Italy",
    "Jamaica",
    "Japan",
    "Jersey",
    "Kosovo",
    "Kuwait",
    "Latvia",
    "Liechtenstein",
    "Lithuania",
    "Luxembourg",
    "Malaysia",
    "Malta",
    "Moldova",
    "Morocco",
    "Namibia",
    "Nepal",
    "Netherlands",
    "New Zealand",
    "Nicaragua",
    "North Macedonia",
    "Norway",
    "Oman",
    "Panama",
    "Paraguay",
    "Peru",
    "Philippines",
    "Poland",
    "Portugal",
    "Romania",
    "Russia",
    "Saint Kitts and Nevis",
    "Saint Vincent and the Grenadines",
    "San Marino",
    "Serbia",
    "Singapore",
    "Slovakia",
    "Slovenia",
    "South Africa",
    "South Korea",
    "Spain",
    "Sri Lanka",
    "Sweden",
    "Switzerland",
    "Taiwan",
    "Thailand",
    "Trinidad and Tobago",
    "Turkey",
    "Ukraine",
    "United Arab Emirates",
    "United Kingdom",
    "Uruguay",
    "Venezuela",
]

COUNTRIES = list(sorted(NA_COUNTRIES + ROW_COUNTRIES))
