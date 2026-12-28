import copy

from chirp import directory, settings
from chirp.drivers import th9800
from tests.unit import base


START = 0xD670
EMPTY = b'\xff' * 24


class TestAutodial(base.RadioTest):
    VENDOR_MODEL = directory.radio_class_id(th9800.TYTTH9800Radio)

    def setUp(self):
        super().setUp()
        self.image = self.radio.get_mmap()

    def test_all_slots(self):
        self.image[START] = EMPTY * 16
        expected = bytearray(self.image.get_packed())
        tree = self.radio.get_settings()
        for i in range(16):
            name = 'dial%02i' % (i + 1)
            slot = tree['autodial'][name]
            self.assertTrue(slot[name + '_number'].volatile)
            slot[name + '_number'].value = '0123456789ABCD*#'
            pos = START + 24 * i
            expected[pos:pos+24] = (bytes(range(16)) +
                                    b'DTMF%02d' % (i + 1) + b'\xff\x00')
        submitted = copy.deepcopy(tree)
        tree['autodial']['dial16']['dial16_number'].value = '8'
        self.radio.set_settings(submitted)
        self.assertEqual(bytes(expected), self.image.get_packed())

        tree = self.radio.get_settings()
        for i in range(16):
            name = 'dial%02i' % (i + 1)
            slot = tree['autodial'][name]
            self.assertEqual('0123456789ABCD*#', str(
                slot[name + '_number'].value))
            self.assertEqual('None', str(slot[name + '_type'].value))
            slot[name + '_clear'].value = True
        self.radio.set_settings(tree)
        self.assertEqual(EMPTY * 16, self.image[START:START+384])

    def test_successive_edits(self):
        original = self.image.get_packed()
        tree = self.radio.get_settings()
        tree['autodial']['dial16']['dial16_number'].value = '0001*#'
        self.radio.set_settings(copy.deepcopy(tree))
        tree = self.radio.get_settings()
        slot = tree['autodial']['dial16']
        slot['dial16_type'].value = 'ANI'
        self.radio.set_settings(copy.deepcopy(tree))
        slot['dial16_alias'].value = 'END '
        self.radio.set_settings(copy.deepcopy(tree))
        expected = bytearray(original)
        expected[0xD7D8:0xD7F0] = (b'\x00\x00\x00\x01\x0e\x0f' +
                                   b'\xff' * 10 + b'END \xff\xff\xff\x01')
        self.assertEqual(bytes(expected), self.image.get_packed())
        slot['dial16_number'].value = '0'
        slot['dial16_alias'].value = 'Z'
        self.radio.set_settings(tree)
        expected[0xD7D8:0xD7F0] = (b'\x00' + b'\xff' * 15 +
                                   b'Z' + b'\xff' * 6 + b'\x01')
        self.assertEqual(bytes(expected), self.image.get_packed())
        self.assertTrue(slot['dial16_clear'].volatile)
        slot['dial16_clear'].value = True
        self.radio.set_settings(copy.deepcopy(tree))
        self.assertEqual(original, self.image.get_packed())
        tree['basic']['beep'].value = not bool(tree['basic']['beep'].value)
        self.radio.set_settings(copy.deepcopy(tree))
        expected = bytearray(original)
        expected[0xCB34] ^= 0x80
        self.assertEqual(bytes(expected), self.image.get_packed())

    def test_delimiter(self):
        # A conflicting existing ANI survives unrelated edits. Group code
        # is allowed on direct entry, as in the TYT editor.
        self.image[0xD5C4] = b'\x0a\x0e'
        self.image[START] = b'\x01\x0e\x02' + b'\xff' * 13 + b'TEST  \x91\x01'
        expected = bytearray(self.image.get_packed())
        tree = self.radio.get_settings()
        slot = tree['autodial']['dial01']
        self.assertEqual('TEST  ', str(slot['dial01_alias'].value))
        slot['dial01_alias'].value = 'ABC'
        self.radio.set_settings(tree)
        expected[START+16:START+22] = b'ABC\xff\xff\xff'
        self.assertEqual(bytes(expected), self.image.get_packed())
        slot['dial01_clear'].value = True
        with self.assertRaises(settings.InvalidValueError):
            self.radio.set_settings(tree)
        self.assertEqual(bytes(expected), self.image.get_packed())
        slot['dial01_clear'].value = False
        with self.assertRaises(settings.InvalidValueError):
            slot['dial01_number'].value = '12*'
        self.assertEqual('1*2', str(slot['dial01_number'].value))
        self.radio.set_settings(tree)
        self.assertEqual(bytes(expected), self.image.get_packed())
        slot['dial01_number'].value = '1A2'
        self.radio.set_settings(tree)
        expected[START+1] = 10
        self.assertEqual(bytes(expected), self.image.get_packed())

    def test_reject_batch(self):
        for delimiter in (13, 255):
            self.image[0xD5C5] = b'\x0e'
            self.image[0xD7D8] = (b'\x01\x0d' + b'\xff' * 14 +
                                  b'DTMF16\xff\x00')
            tree = self.radio.get_settings()
            tree['basic']['beep'].value = not bool(tree['basic']['beep'].value)
            tree['autodial']['dial02']['dial02_number'].value = '123'
            tree['autodial']['dial16']['dial16_type'].value = 'ANI'
            # The live delimiter changed since this snapshot was made.
            self.image[0xD5C5] = bytes([delimiter])
            original = self.image.get_packed()
            with self.assertRaisesRegex(settings.InvalidValueError, '16'):
                self.radio.set_settings(tree)
            self.assertEqual(original, self.image.get_packed())

    def test_recover_after_rejected_type(self):
        self.image[0xD5C5] = b'\x0d'
        self.image[START] = b'\x01\x0d' + b'\xff' * 14 + b'DTMF01\xff\x00'
        expected = bytearray(self.image.get_packed())
        tree = copy.deepcopy(self.radio.get_settings())
        slot = tree['autodial']['dial01']
        with self.assertRaisesRegex(settings.InvalidValueError, 'delimiter D'):
            slot['dial01_type'].value = 'ANI'
        self.assertEqual('None', str(slot['dial01_type'].value))
        tree['basic']['beep'].value = not bool(tree['basic']['beep'].value)
        self.radio.set_settings(tree)
        expected[0xCB34] ^= 0x80
        self.assertEqual(bytes(expected), self.image.get_packed())
        slot['dial01_number'].value = '12'
        slot['dial01_type'].value = 'ANI'
        self.radio.set_settings(tree)
        expected[START+1] = 2
        expected[START+23] = 1
        self.assertEqual(bytes(expected), self.image.get_packed())

    def test_independent_snapshots(self):
        create = self.radio.get_settings()
        create['autodial']['dial02']['dial02_number'].value = '123'
        self.radio.set_settings(copy.deepcopy(create))
        first = self.radio.get_settings()
        second = self.radio.get_settings()
        first['autodial']['dial02']['dial02_number'].value = '456'
        first['autodial']['dial02']['dial02_type'].value = 'ANI'
        self.radio.set_settings(first)
        second['autodial']['dial02']['dial02_alias'].value = 'NEW'
        self.radio.set_settings(second)
        self.radio.set_settings(create)
        self.assertEqual(b'\x04\x05\x06' + b'\xff' * 13 + b'NEW' +
                         b'\xff' * 4 + b'\x01', self.image[START+24:START+48])

    def test_unrecognized_records(self):
        for offset, value in ((0, 16), (1, 255), (16, 0), (23, 3), (23, 255)):
            self.image[START] = (b'\x01\x02\x03' + b'\xff' * 13 +
                                 b'TEST  \xff\x00')
            self.image[START + offset] = bytes([value])
            expected = bytearray(self.image.get_packed())
            tree = self.radio.get_settings()
            status = tree['autodial']['dial01']['dial01_status']
            self.assertFalse(status.value.get_mutable())
            tree['basic']['beep'].value = not bool(tree['basic']['beep'].value)
            self.radio.set_settings(tree)
            expected[0xCB34] ^= 0x80
            self.assertEqual(bytes(expected), self.image.get_packed())

    def test_invalid_input(self):
        slot = self.radio.get_settings()['autodial']['dial01']
        for value in ('', 'E', 'F', '1 2', '1' * 17):
            with self.assertRaises(settings.InvalidValueError):
                slot['dial01_number'].value = value
        for value in ('', 'TOOLONG', '\x00', 'lower'):
            with self.assertRaises(settings.InvalidValueError):
                slot['dial01_alias'].value = value


class TestMA1Autodial(base.RadioTest):
    VENDOR_MODEL = directory.radio_class_id(th9800.RetevisMA1Radio)

    def test_no_autodial(self):
        with self.assertRaises(KeyError):
            self.radio.get_settings()['autodial']
