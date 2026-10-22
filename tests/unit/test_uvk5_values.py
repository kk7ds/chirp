from chirp.drivers import uvk5  # noqa: F401
from tests.unit import base


class _UVK5Values:
    def _settings(self):
        return {setting.get_name(): setting
                for setting in self.radio.get_settings().walk()}

    def test_dtmf_auto_reset_time_is_stored_in_seconds(self):
        setting = self._settings()["dtmf_auto_reset_time"]
        setting.value = 30
        self.radio.set_settings([setting])

        stored = self.radio._memobj.dtmf_settings.auto_reset_time
        self.assertEqual(30, stored)
        shown = self._settings()["dtmf_auto_reset_time"].value
        self.assertEqual(30, int(shown))

    def test_setting_labels_match_manual(self):
        settings = self._settings()

        self.assertEqual("Voice prompt",
                         settings["keypad_tone"].get_shortname())
        response = settings["dtmf_decode_response"].value.get_options()
        self.assertEqual("NULL", response[0])
        for name in ("dualwatch", "crossband"):
            options = settings[name].value.get_options()
            self.assertEqual(["Off", "CHAN_A", "CHAN_B"], options, name)


class TestUVK5Values(_UVK5Values, base.RadioTest):
    VENDOR_MODEL = "Quansheng_UV-K5"


class TestRA79Values(_UVK5Values, base.RadioTest):
    VENDOR_MODEL = "Retevis_RA79"
