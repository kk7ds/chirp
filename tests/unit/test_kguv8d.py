import struct

from chirp.drivers import kguv8e
from chirp.drivers import kguv8d
from chirp.drivers import kguv8dplus
from chirp.drivers import kguv980p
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


class TestKG935Settings(base.RadioTest):
    VENDOR_MODEL = 'Wouxun_KG-935G'

    def test_preserve_frequencies_on_beep_change(self):
        # 146.5125 * 100000 is just below the integer 14651250.
        mem = self.radio._memobj
        mem.vfoa.rxfreq = 14651250
        mem.vfob.rxfreq = 14651250
        mem.vhf_limits.rx_start = 14651250
        settings = self.radio.get_settings()
        beep = settings['cfg_grp']['beep']
        beep.value = not bool(beep.value)
        self.radio.set_settings(settings)

        self.assertEqual(14651250, int(mem.vfoa.rxfreq))
        self.assertEqual(14651250, int(mem.vfob.rxfreq))
        self.assertEqual(14651250, int(mem.vhf_limits.rx_start))

    def test_frequency_settings_resolution(self):
        settings = self.radio.get_settings()
        settings['vfoa_grp']['vfoa.rxfreq'].value = 146.5125
        settings['vfob_grp']['vfob.rxfreq'].value = 999.999999
        self.radio.set_settings(settings)

        updated = self.radio.get_settings()
        self.assertEqual(146.5125,
                         float(updated['vfoa_grp']['vfoa.rxfreq'].value))
        self.assertEqual(999.99999,
                         float(updated['vfob_grp']['vfob.rxfreq'].value))


class TestKG935GPlusSettings(TestKG935Settings):
    VENDOR_MODEL = 'Wouxun_KG-935G_Plus'


class TestKG935HSettings(TestKG935Settings):
    VENDOR_MODEL = 'Wouxun_KG-935H'


class TestKGUV8HSettings(TestKG935Settings):
    VENDOR_MODEL = 'Wouxun_KG-UV8H'

    def test_offset_settings_use_10hz_units(self):
        settings = self.radio.get_settings()
        settings['vfoa_grp']['vfoa.offset'].value = 0.6
        settings['vfob_grp']['vfob.offset'].value = 5.0
        self.radio.set_settings(settings)

        self.assertEqual(60000, int(self.radio._memobj.vfoa.offset))
        self.assertEqual(500000, int(self.radio._memobj.vfob.offset))


class TestKGUV980PSettings(base.RadioTest):
    VENDOR_MODEL = 'Wouxun_KG-UV980P'

    def test_preserve_frequencies_on_beep_change(self):
        # 128.2 MHz scales to just below 128200000 Hz as a float.
        mem = self.radio._memobj.settings
        mem.vfofreq1 = kguv980p._freq_encode(128200000)
        mem.vfoofst1 = kguv980p._freq_encode(1005000)
        settings = self.radio.get_settings()
        beep = settings['cfg_grp']['cfg1_grp']['beep']
        beep.value = not bool(beep.value)
        self.radio.set_settings(settings)

        self.assertEqual(128200000, kguv980p._freq_decode(mem.vfofreq1))
        self.assertEqual(1005000, kguv980p._freq_decode(mem.vfoofst1))

    def test_frequency_settings_resolution(self):
        settings = self.radio.get_settings()
        vfo = settings['vfo_grp']['vfoa_grp']['vfo150_grp']
        vfo['vfofreq1'].value = 999.999999
        self.radio.set_settings(settings)

        self.assertEqual(0x99999999, int(self.radio._memobj.settings.vfofreq1))


class TestKG1000GSettings(TestKGUV980PSettings):
    VENDOR_MODEL = 'Wouxun_KG-1000G'


class TestKG1000GPlusSettings(TestKGUV980PSettings):
    VENDOR_MODEL = 'Wouxun_KG-1000G_Plus'
