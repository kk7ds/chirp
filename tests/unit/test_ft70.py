from chirp.drivers import yaesu_clone
from chirp.settings import RadioSetting
from tests.unit import base

VFO_A = 0x064A
VFO_A_SPARE = 0x06CA
VOLUME = 0x6C


def find_setting(group, name):
    for element in group:
        if isinstance(element, RadioSetting):
            if element.get_name() == name:
                return element
        else:
            found = find_setting(element, name)
            if found:
                return found


class TestFT70(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def _set_volume(self, level):
        settings = self.radio.get_settings()
        find_setting(settings, 'scan_settings_2.volume').value.set_index(level)
        self.radio.set_settings(settings)
        self.radio.update_checksums()
        return self.radio.get_mmap().get_packed()

    def test_volume_written_to_both_copies(self):
        old = self.radio.get_mmap().get_packed()[VFO_A + VOLUME] & 0x1F
        new = 3 if old != 3 else 8
        data = self._set_volume(new)
        self.assertEqual(new, data[VFO_A + VOLUME] & 0x1F)
        self.assertEqual(new, data[VFO_A_SPARE + VOLUME] & 0x1F)

    def test_vfo_checksums_updated(self):
        data = self._set_volume(5)
        for start in (VFO_A, VFO_A_SPARE):
            self.assertEqual(sum(data[start:start + 0x7F]) % 256,
                             data[start + 0x7F])
        cs = yaesu_clone.YaesuChecksum(0x0000, 0xFEC9)
        self.assertEqual(cs.get_calculated(data), data[0xFECA])
