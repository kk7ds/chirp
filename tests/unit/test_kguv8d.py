import struct

from chirp.drivers import kguv8e
from chirp.drivers import kguv8d
from chirp.drivers import kguv8dplus
from chirp.drivers import kguv980p  # noqa: F401 (registers the driver)
from chirp.drivers import kg935g
from tests.unit import base


class FakeUV8D:
    def __init__(self, rclass):
        self.writebuf = b''
        self.readbuf = b''
        self.rclass = rclass
        self._model = rclass._model

    def write(self, data):
        assert isinstance(data, bytes)
        cmd = data[1]
        response = b''
        if cmd == kguv8d.CMD_ID:
            response = self._model + b'\x00' * 10
        elif cmd == kguv8d.CMD_RD:
            response = b'\x00' * 64
        elif cmd == kguv8d.CMD_WR:
            response = data[4:6]
            if hasattr(self.rclass, 'decrypt'):
                response = self.rclass(None).decrypt(response)
        elif cmd == kguv8d.CMD_END:
            return
        else:
            raise Exception('Unhandled command')
        packet = struct.pack('xxxB', len(response)) + response
        cs = sum(x for x in packet) % 256
        packet += struct.pack('B', cs)
        if hasattr(self.rclass, 'encrypt'):
            payload = self.rclass(None).encrypt(packet[4:])
            packet = packet[:4] + payload

        self.readbuf += packet

    def read(self, n):
        buf = self.readbuf[:n]
        self.readbuf = self.readbuf[n:]
        return buf


class TestKGUV8D(base.RadioTest):
    RCLASS = kguv8d.KGUV8DRadio
    VENDOR_MODEL = 'Wouxun_KG-UV8D'

    def test_identify(self):
        f = FakeUV8D(self.RCLASS)
        r = self.RCLASS(f)
        r._identify()

    def test_download(self):
        f = FakeUV8D(self.RCLASS)
        r = self.RCLASS(f)
        r.sync_in()

    def test_upload(self):
        f = FakeUV8D(self.RCLASS)
        self.radio.set_pipe(f)
        self.radio.sync_out()


class TestKGUV8DPlus(TestKGUV8D):
    RCLASS = kguv8dplus.KGUV8DPlusRadio
    VENDOR_MODEL = 'Wouxun_KG-UV8D_Plus'


class TestKGUV8ER(TestKGUV8D):
    RCLASS = kguv8e.KGUV8ERadio
    VENDOR_MODEL = 'Wouxun_KG-UV8E'


class TestKG935(TestKGUV8D):
    RCLASS = kg935g.KG935GRadio
    VENDOR_MODEL = 'Wouxun_KG-935G'


class _FrequencySettings:
    def _settings(self):
        settings = self.radio.get_settings()
        return settings, {s.get_name(): s for s in settings.walk()}

    def _check_frequencies(self):
        # Check both the raw storage and the value read back in MHz.
        _, updated = self._settings()
        for name, (mhz, raw) in self.FREQUENCIES.items():
            with self.subTest(setting=name):
                self.assertEqual(raw, int(self._field(name)))
                self.assertEqual(mhz, float(updated[name].value))

    def test_preserve_frequencies_on_beep_change(self):
        for name, (_, raw) in self.FREQUENCIES.items():
            self._field(name).set_value(raw)
        expected_beep = not int(self.radio._memobj.settings.beep)
        settings, by_name = self._settings()
        by_name['beep'].value = expected_beep
        self.radio.set_settings(settings)

        self.assertEqual(expected_beep, int(self.radio._memobj.settings.beep))
        self._check_frequencies()

    def test_edit_frequencies(self):
        settings, by_name = self._settings()
        for name, (mhz, raw) in self.FREQUENCIES.items():
            # A skipped write must not pass on a matching fixture value.
            self.assertNotEqual(raw, int(self._field(name)), name)
            by_name[name].value = mhz
        self.radio.set_settings(settings)
        self._check_frequencies()

    def test_frequency_upper_limit(self):
        # Discard sub-10 Hz digits without rounding up to 1000 MHz.
        name, raw = self.UPPER_LIMIT
        settings, by_name = self._settings()
        by_name[name].value = 999.999999
        self.radio.set_settings(settings)
        self.assertEqual(raw, int(self._field(name)))
        _, updated = self._settings()
        self.assertEqual(999.99999, float(updated[name].value))


class TestKG935Settings(_FrequencySettings, base.RadioTest):
    VENDOR_MODEL = 'Wouxun_KG-935G'
    UPPER_LIMIT = ('vfob.rxfreq', 99999999)
    # 146.5125 * 100000 falls just below 14651250.
    FREQUENCIES = {
        'vfoa.rxfreq': (146.5125, 14651250),
        'vfob.rxfreq': (145.70009, 14570009),
        'vhf_limits.rx_start': (136.0125, 13601250),
        'vhf_limits.rx_stop': (173.95, 17395000),
        'vhf_limits.tx_start': (144.0125, 14401250),
        'vhf_limits.tx_stop': (147.95, 14795000),
        'uhf_limits.rx_start': (319.96, 31996000),
        'uhf_limits.rx_stop': (525.045, 52504500),
        'uhf_limits.tx_start': (328.5225, 32852250),
        'uhf_limits.tx_stop': (519.045, 51904500),
    }

    def _field(self, name):
        return self.radio._memobj.get_path(name)


class TestKG935GPlusSettings(TestKG935Settings):
    VENDOR_MODEL = 'Wouxun_KG-935G_Plus'


class TestKG935HSettings(TestKG935Settings):
    VENDOR_MODEL = 'Wouxun_KG-935H'


class TestKGUV8HSettings(TestKG935Settings):
    VENDOR_MODEL = 'Wouxun_KG-UV8H'
    FREQUENCIES = {
        **TestKG935Settings.FREQUENCIES,
        'vfoa.offset': (0.60003, 60003),
        'vfob.offset': (5.00001, 500001),
    }


class TestKG1000GPlusSettings(_FrequencySettings, base.RadioTest):
    VENDOR_MODEL = 'Wouxun_KG-1000G_Plus'
    UPPER_LIMIT = ('vfofreq1', 0x99999999)
    # 128.2 MHz scales to just below 128200000 Hz as a float.
    FREQUENCIES = {
        'vfofreq1': (128.2, 0x12820000),
        'vfofreq2': (451.0125, 0x45101250),
        'vfofreq4': (50.1375, 0x05013750),
        'vfofreq5': (335.125, 0x33512500),
        'vfofreq6': (845.1125, 0x84511250),
        'vfofreq7': (130.00005, 0x13000005),
    }

    def _field(self, name):
        return getattr(self.radio._memobj.settings, name)


class TestKG1000GSettings(TestKG1000GPlusSettings):
    VENDOR_MODEL = 'Wouxun_KG-1000G'
    FREQUENCIES = {
        **TestKG1000GPlusSettings.FREQUENCIES,
        'vfoofst1': (1.005, 0x00100500),
        'vfoofst2': (5.0125, 0x00501250),
        'vfoofst4': (0.5025, 0x00050250),
        'vfoofst5': (3.125, 0x00312500),
        'vfoofst6': (8.0025, 0x00800250),
        'vfoofst7': (1.03503, 0x00103503),
    }


class TestKGUV980PSettings(TestKG1000GSettings):
    VENDOR_MODEL = 'Wouxun_KG-UV980P'
    FREQUENCIES = {
        **TestKG1000GSettings.FREQUENCIES,
        'vfofreq3': (29.625, 0x02962500),
        'vfoofst3': (0.12502, 0x00012502),
    }
