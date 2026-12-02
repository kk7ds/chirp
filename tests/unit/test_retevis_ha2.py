from chirp import chirp_common
from chirp.drivers import retevis_ha1g
from chirp.drivers import retevis_ha2  # noqa: F401
from tests.unit import base


class TestHA2NewChannelDefaults(base.RadioTest):
    VENDOR_MODEL = 'Retevis_HA2'

    def _first_empty(self):
        used = retevis_ha1g.get_ch_index(self.radio)
        return next(n for n in range(1, 1025) if n - 1 not in used)

    def _assert_defaults(self, number):
        extra = {s.get_name(): str(s.value)
                 for s in self.radio.get_memory(number).extra}
        self.assertEqual('OFF', extra['dtmfsignalinglist'])
        self.assertEqual('180s', extra['tottime'])
        self.assertEqual('4', extra['rxsqlmode'])

    def test_new_channel_from_empty(self):
        number = self._first_empty()
        mem = self.radio.get_memory(number)
        mem.empty = False
        mem.freq = 146520000
        self.radio.set_memory(mem)
        self._assert_defaults(number)

    def test_new_channel_without_extra(self):
        # Memories pasted or imported from another model have no extra
        number = self._first_empty()
        mem = chirp_common.Memory(number)
        mem.freq = 146520000
        self.radio.set_memory(mem)
        self._assert_defaults(number)
