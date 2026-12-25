from chirp.drivers import retevis_rb17p  # noqa: F401
from chirp.drivers import retevis_rb28  # noqa: F401
from chirp.drivers import retevis_rt21  # noqa: F401
from tests.unit import base


class SimplexChannelTest:
    """FRS and GMRS simplex channels are simplex, whatever the radio stored"""

    def store(self, number, freq, duplex, offset):
        mem = self.radio.get_memory(number)
        mem.immutable = []
        mem.empty = False
        mem.freq = freq
        mem.duplex = duplex
        mem.offset = offset
        self.radio.set_memory(mem)

        mem = self.radio.get_memory(number)
        self.assertEqual(freq, mem.freq)
        self.assertIn('duplex', mem.immutable)
        return mem.duplex, mem.offset

    def test_simplex(self):
        self.assertEqual(('', 0), self.store(1, 462562500, '+', 5000000))
        self.assertEqual(('', 0), self.store(8, 467562500, '+', 5000000))


class RepeaterChannelTest(SimplexChannelTest):
    """GMRS channels 23-30 are repeater channels"""

    def test_repeater(self):
        self.assertEqual(('+', 5000000), self.store(23, 462550000, '', 0))


class TestRetevisRB17P(SimplexChannelTest, base.RadioTest):
    VENDOR_MODEL = 'Retevis_RB17P'


class TestRetevisRB28(SimplexChannelTest, base.RadioTest):
    VENDOR_MODEL = 'Retevis_RB28'


class TestRetevisRB28B(SimplexChannelTest, base.RadioTest):
    VENDOR_MODEL = 'Retevis_RB28B'


class TestRetevisRT76(RepeaterChannelTest, base.RadioTest):
    VENDOR_MODEL = 'Retevis_RT76'


class TestRetevisRB23(RepeaterChannelTest, base.RadioTest):
    VENDOR_MODEL = 'Retevis_RB23'
