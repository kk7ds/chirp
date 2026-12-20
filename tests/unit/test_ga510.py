from chirp.drivers import ga510  # noqa: F401
from tests.unit import base


class TestRadioddityGS5BNameLength(base.RadioTest):
    VENDOR_MODEL = 'Radioddity_GS-5B'

    def test_valid_name_length(self):
        self.assertEqual(15, self.rf.valid_name_length)
        self.assertEqual(
            '123456789012345',
            self.radio.filter_name('12345678901234567890'))

    def test_long_name_round_trip_and_pad(self):
        mem = self.radio.get_memory(0)
        mem.name = '123456789012345'
        self.radio.set_memory(mem)

        self.assertEqual('123456789012345', self.radio.get_memory(0).name)
        self.assertEqual(
            b'123456789012345\xff',
            bytes(self.radio.get_mmap()[0x0C00:0x0C10]))

    def test_short_name_round_trip_and_pad(self):
        mem = self.radio.get_memory(0)
        mem.name = 'SHORT'
        self.radio.set_memory(mem)

        self.assertEqual('SHORT', self.radio.get_memory(0).name)
        self.assertEqual(
            b'SHORT          \xff',
            bytes(self.radio.get_mmap()[0x0C00:0x0C10]))


class TestRadioddityGA510NameLength(base.RadioTest):
    VENDOR_MODEL = 'Radioddity_GA-510'

    def test_valid_name_length(self):
        self.assertEqual(10, self.rf.valid_name_length)

    def test_long_name_round_trip_and_pad(self):
        mem = self.radio.get_memory(1)
        mem.name = '1234567890'
        self.radio.set_memory(mem)

        self.assertEqual('1234567890', self.radio.get_memory(1).name)
        self.assertEqual(
            b'1234567890' + b'\xff' * 6,
            bytes(self.radio.get_mmap()[0x0C10:0x0C20]))

    def test_short_name_round_trip_and_pad(self):
        mem = self.radio.get_memory(1)
        mem.name = 'SHORT'
        self.radio.set_memory(mem)

        self.assertEqual('SHORT', self.radio.get_memory(1).name)
        self.assertEqual(
            b'SHORT     ' + b'\xff' * 6,
            bytes(self.radio.get_mmap()[0x0C10:0x0C20]))


class TestSenhaix8800NameLength(base.RadioTest):
    VENDOR_MODEL = 'SenhaiX_8800'

    def test_valid_name_length(self):
        self.assertEqual(10, self.rf.valid_name_length)

    def test_long_name_round_trip_and_pad(self):
        mem = self.radio.get_memory(1)
        mem.name = '1234567890'
        self.radio.set_memory(mem)

        self.assertEqual('1234567890', self.radio.get_memory(1).name)
        self.assertEqual(
            b'1234567890' + b'\xff' * 6,
            bytes(self.radio.get_mmap()[0x0C10:0x0C20]))
