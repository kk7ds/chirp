import os
import unittest

from chirp import chirp_common
from chirp import directory
from chirp.drivers import ftm150

IMAGE = os.path.join(os.path.dirname(__file__), os.pardir, 'images',
                     'Yaesu_FTM-150.img')


def _errors(msgs):
    return [m for m in msgs if not isinstance(
        m, chirp_common.ValidationWarning)]


def _warnings(msgs):
    return [m for m in msgs if isinstance(
        m, chirp_common.ValidationWarning)]


class TestFTM150(unittest.TestCase):
    def setUp(self):
        directory.import_drivers()
        self.radio = ftm150.FTM150Radio(IMAGE)

    def _mem(self, number, freq, duplex='', offset=0, tmode='',
             rtone=88.5, mode='FM', name=''):
        mem = chirp_common.Memory(number)
        mem.freq = freq
        mem.duplex = duplex
        mem.offset = offset
        mem.tmode = tmode
        mem.rtone = rtone
        mem.mode = mode
        mem.name = name
        return mem

    # Channels taken from an FTM-150R SD backup: GMRS simplex, GMRS
    # repeater (+5 MHz and split), MURS and the business band channels
    # next to it. Receiving there is legitimate; transmitting is outside
    # the amateur limits, so the driver must warn and never block.
    OUT_OF_BAND = [
        (1, 462562500, '', 0, '', 100.0, 'FM', 'GMRS 1'),
        (8, 467562500, '', 0, '', 100.0, 'FM', 'GMRS 8'),
        (23, 462550000, '+', 5000000, 'TSQL', 141.3, 'FM', 'PRKAVE'),
        (26, 462625000, 'split', 467625000, 'TSQL', 141.3, 'FM',
         'URBDALE'),
        (40, 151820000, '', 0, '', 100.0, 'NFM', 'MURS 1'),
        (43, 154570000, '', 0, '', 100.0, 'FM', 'BLUE D'),
    ]

    def test_out_of_band_warns_only(self):
        for args in self.OUT_OF_BAND:
            mem = self._mem(*args)
            msgs = self.radio.validate_memory(mem)
            self.assertEqual([], _errors(msgs), args)
            self.assertTrue(_warnings(msgs), args)
            self.radio.set_memory(mem)
            got = self.radio.get_memory(args[0])
            self.assertEqual((mem.freq, mem.duplex, mem.offset, mem.mode,
                              mem.name),
                             (got.freq, got.duplex, got.offset, got.mode,
                              got.name), args)

    def test_tx_bands(self):
        for freq in (144000000, 147995000, 420000000, 425000000,
                     449975000):
            mem = self._mem(100, freq)
            self.assertEqual([], self.radio.validate_memory(mem), freq)
        mem = self._mem(100, 450000000)
        self.assertTrue(_warnings(self.radio.validate_memory(mem)))

    def test_offset_is_16_bit(self):
        mem = self._mem(100, 443000000, '-', 15000000)
        self.radio.set_memory(mem)
        raw = self.radio._memobj.memory[99].get_raw()
        self.assertEqual(b'\x01\x2c', raw[12:14])
        self.assertEqual(15000000, self.radio.get_memory(100).offset)

    def test_8_33_khz_fraction(self):
        mem = self._mem(100, 118008333, mode='AM')
        mem.tuning_step = 8.33
        self.radio.set_memory(mem)
        raw = self.radio._memobj.memory[99].get_raw()
        self.assertEqual(0xD, raw[2] >> 4)
        self.assertEqual(118008333, self.radio.get_memory(100).freq)

    def _put_name(self, number, text, word):
        name = self.radio._memobj.names[number - 1]
        name.text.set_raw(text + b'\xff' * (16 - len(text)))
        self.radio._memobj.nameflags[number - 1] = word

    def test_name_layout_word(self):
        self.radio.set_memory(self._mem(100, 146520000, name='X'))
        self._put_name(100, b'APRS!!!!', 0x0A00)
        mem = self.radio.get_memory(100)
        self.assertEqual('APRS', mem.name)
        # Unchanged name: still rewritten as plain ASCII with word 0
        self.radio.set_memory(mem)
        self.assertEqual(b'APRS' + b'\xff' * 12,
                         self.radio._memobj.names[99].get_raw())
        self.assertEqual(0x0000, int(self.radio._memobj.nameflags[99]))
        # Changed name: stored like ADMS-17 does
        mem.name = 'APRS2'
        self.radio.set_memory(mem)
        self.assertEqual(b'APRS2' + bytes([0xFF]) * 11,
                         self.radio._memobj.names[99].get_raw())
        self.assertEqual(0x0000, int(self.radio._memobj.nameflags[99]))
        mem.name = ''
        self.radio.set_memory(mem)
        self.assertEqual(b'\xff' * 16,
                         self.radio._memobj.names[99].get_raw())
        self.assertEqual(0xFFFF, int(self.radio._memobj.nameflags[99]))

    def test_name_write_replaces_junk(self):
        self.radio.set_memory(self._mem(100, 146520000, name='X'))
        # The name CHIRP shows is the one that is written, whatever the
        # slot held, and a name CHIRP shows as empty is fully cleared.
        self._put_name(100, b'ABC', 0x1234)
        self.assertEqual('ABC', self.radio.get_memory(100).name)
        self.radio.set_memory(self.radio.get_memory(100))
        self.assertEqual(b'ABC' + b'\xff' * 13,
                         self.radio._memobj.names[99].get_raw())
        self.assertEqual(0x0000, int(self.radio._memobj.nameflags[99]))
        self.radio._memobj.names[99].text.set_raw(
            b'\xff\xff' + bytes([0x55]) * 14)
        self.radio._memobj.nameflags[99] = 0x1234
        mem = self.radio.get_memory(100)
        self.assertEqual('', mem.name)
        self.radio.set_memory(mem)
        self.assertEqual(b'\xff' * 16,
                         self.radio._memobj.names[99].get_raw())
        self.assertEqual(0xFFFF, int(self.radio._memobj.nameflags[99]))

    def test_special_and_wx_names_are_rewritten(self):
        self.radio._memobj.home_a_names[1].text.set_raw(
            b'HOME!!!!' + b'\xff' * 8)
        self.radio._memobj.home_a_nameflags[1] = 0x0A00
        mem = self.radio.get_memory('Home_A_144')
        self.assertEqual('HOME', mem.name)
        self.radio.set_memory(mem)
        self.assertEqual(b'HOME' + b'\xff' * 12,
                         self.radio._memobj.home_a_names[1].get_raw())
        self.assertEqual(0x0000,
                         int(self.radio._memobj.home_a_nameflags[1]))
        self.radio._memobj.wx_names[2].text.set_raw(
            b'WX\x21\x21' + b'\xff' * 12)
        self.radio._memobj.wx_nameflags[2] = 0x2000
        self.radio.set_settings(self.radio.get_settings())
        self.assertEqual(b'WX' + b'\xff' * 14,
                         self.radio._memobj.wx_names[2].get_raw())
        self.assertEqual(0x0000, int(self.radio._memobj.wx_nameflags[2]))

    def test_name_end_bits(self):
        self.radio.set_memory(self._mem(100, 146520000, name='X'))
        self._put_name(100, b'MINGO', 0x07FF)
        self.assertEqual('MINGO', self.radio.get_memory(100).name)
        self._put_name(100, b'GRET NE', 0x01FF)
        self.assertEqual('GRET NE', self.radio.get_memory(100).name)
        self._put_name(100, b'NA ADV!!', 0x0200)
        self.assertEqual('NA ADV', self.radio.get_memory(100).name)

    def test_name_length(self):
        self.assertEqual(8, self.radio.get_features().valid_name_length)

    def test_vfo_home_used_bit_clear(self):
        for name in ('VFO_A_144', 'Home_B_430'):
            mem = self.radio.get_memory(name)
            self.radio.set_memory(mem)
            arr, _n, idx, _k = self.radio._special_target(name)
            raw = getattr(self.radio._memobj, arr)[idx].get_raw()
            self.assertEqual(0, raw[0] & 0x80, name)

    def test_home_name_word(self):
        mem = self.radio.get_memory('Home_A_144')
        mem.name = 'HOME'
        self.radio.set_memory(mem)
        self.assertEqual(0x0000,
                         int(self.radio._memobj.home_a_nameflags[1]))
        self.assertEqual('HOME', self.radio.get_memory('Home_A_144').name)

    def test_mgrp(self):
        mem = self._mem(100, 146520000)
        self.radio.set_memory(mem)
        mem = self.radio.get_memory(100)
        self.assertFalse(mem.extra['mgrp'].value)
        mem.extra['mgrp'].value = True
        self.radio.set_memory(mem)
        raw = self.radio._memobj.memory[99].get_raw()
        self.assertEqual(0x08, raw[0] & 0x08)
        self.assertEqual(1, raw[0] & 0x07)
        self.assertTrue(self.radio.get_memory(100).extra['mgrp'].value)

    def test_special_mgrp_is_immutable_default(self):
        mem = self.radio.get_memory('VFO_A_AIR')
        mgrp = mem.extra['mgrp']

        self.assertFalse(mgrp.value.get_value())
        self.assertFalse(mgrp.value.get_mutable())

    def test_dtmf_charset(self):
        self.assertEqual(bytes([0x0A, 0x0B, 0x0C, 0x0D, 0x64, 0x0E, 0x0F,
                                0x01]) + b'\xff' * 8,
                         ftm150._encode_dtmf('ABCD-*#1'))
        self.assertEqual('ABCD *#1', ftm150._decode_dtmf(
            ftm150._encode_dtmf('ABCD-*#1')))
        # Slot 1 as the radio stored "A1 A1": 0x64 is the blank
        raw = bytes.fromhex('0a01640a01') + bytes([0xFF]) * 11
        self.assertEqual('A1 A1', ftm150._decode_dtmf(raw))
        self.assertEqual(raw, ftm150._encode_dtmf('A1 A1'))
        self.assertEqual(raw, ftm150._encode_dtmf('A1-A1'))

    def test_rx_range_to_550(self):
        bands = self.radio.get_features().valid_bands
        self.assertTrue(any(lo <= 549995000 < hi for lo, hi in bands))
        self.assertFalse(any(lo <= 550005000 < hi for lo, hi in bands))

    def test_old_ftm150e_metadata_opens(self):
        # The shipped image still carries model FTM-150E in its metadata.
        radio = directory.get_radio_by_image(IMAGE)
        orig = getattr(radio, '_orig_rclass', radio.__class__)
        self.assertIs(orig, ftm150.FTM150Radio)

    def test_settings(self):
        self.radio._memobj.lcd_brightness = 6
        settings = self.radio.get_settings()
        names = {s.get_name(): s for s in settings.walk()}
        self.assertNotIn('unit', names)
        self.assertEqual('OFF', str(names['lcd_brightness'].value))
        names['lcd_brightness'].value = 'MAX'
        self.radio.set_settings(settings)
        self.assertEqual(3, int(self.radio._memobj.lcd_brightness))

    def _resave(self):
        for n in range(1, 1000):
            self.radio.set_memory(self.radio.get_memory(n))
        for name in self.radio.get_features().valid_special_chans:
            self.radio.set_memory(self.radio.get_memory(name))
        self.radio.set_settings(self.radio.get_settings())

    def _view(self):
        names = list(range(1, 1000)) + list(
            self.radio.get_features().valid_special_chans)
        return [self.radio.get_memory(n).to_csv() for n in names]

    def test_resave_is_stable(self):
        # Every write sets exactly what CHIRP shows. The first write
        # normalizes what CHIRP does not show (for example the empty slot
        # pattern ADMS-17 writes); after that, writing back what was read
        # changes nothing, including empty channels, PMS, VFO/HOME and
        # settings. What CHIRP shows never changes.
        view = self._view()
        self._resave()
        self.assertEqual(view, self._view())
        once = self.radio.get_mmap().get_packed()
        self._resave()
        self.assertEqual(once, self.radio.get_mmap().get_packed())

    def _delete(self, number):
        mem = chirp_common.Memory(number)
        mem.empty = True
        self.radio.set_memory(mem)

    JUNK = bytes([0xA5, 0xFF, 0x5A, 0xC3]) * 4

    def _write_over_junk(self, junk_record, clean_record, mem, other):
        """Write one Memory over a slot full of junk and over a clean
        slot, and return both raw records."""
        junk_record.set_raw(self.JUNK)
        clean_record.set_raw(bytes(16))
        self.radio.set_memory(mem)
        mem = mem.dupe()
        mem.number = other
        self.radio.set_memory(mem)
        return junk_record.get_raw(), clean_record.get_raw()

    def test_write_ignores_old_record_bytes(self):
        # Nothing of the old record survives a write: the result is the
        # same whatever the slot held before.
        mem = self._mem(100, 146520000, '+', 600000, 'Tone', 107.2,
                        name='NEW')
        junk, clean = self._write_over_junk(
            self.radio._memobj.memory[99], self.radio._memobj.memory[100],
            mem, 101)
        self.assertEqual(clean, junk)
        self.assertEqual(0x81, junk[0] & 0xF1)

    def test_write_ignores_old_special_record_bytes(self):
        # Same for VFO/HOME (used bit stays clear) and PMS records.
        for first, second in (('VFO_A_144', 'VFO_B_144'),
                              ('Home_A_430', 'Home_B_430'),
                              ('PMS_L_01', 'PMS_U_01')):
            mem = chirp_common.Memory(ftm150.SPECIAL_MEMORIES[first])
            mem.extd_number = first
            mem.freq = 446000000 if '430' in first else 146520000
            mem.name = '' if first.startswith('VFO') else 'X'
            arr1, _n, idx1, kind = self.radio._special_target(first)
            arr2, _n, idx2, _k = self.radio._special_target(second)
            junk, clean = self._write_over_junk(
                getattr(self.radio._memobj, arr1)[idx1],
                getattr(self.radio._memobj, arr2)[idx2],
                mem, ftm150.SPECIAL_MEMORIES[second])
            self.assertEqual(clean, junk, first)
            self.assertEqual(0x80 if kind == 'pms' else 0,
                             junk[0] & 0x80, first)

    def test_write_without_extras_uses_template_values(self):
        # A Memory that has no extras (a CSV import, for example) gets
        # the factory values from the template.
        mem = self._mem(100, 146520000)
        self.assertEqual(0, len(mem.extra))
        self.radio._memobj.memory[99].set_raw(self.JUNK)
        self.radio.set_memory(mem)
        got = self.radio.get_memory(100)
        self.assertFalse(got.extra['mgrp'].value)
        self.assertFalse(got.extra['clock_shift'].value)
        self.assertEqual('1500 Hz', str(got.extra['pr_freq'].value))
        self.assertEqual('(None)', str(got.extra['sql_override'].value))

    def test_delete_unused_slot_writes_empty_slot(self):
        # A slot that is already unused still ends up as exactly the
        # empty slot pattern, whatever was in it.
        junk = bytes([0x01]) + bytes([0x5A]) * 15
        self.radio._memobj.memory[99].set_raw(junk)
        self.assertEqual(0, int(self.radio._memobj.memory[99].used))
        self._put_name(100, b'JUNK', 0x1234)
        self._delete(100)
        self.assertEqual(ftm150.EMPTY_SLOT,
                         self.radio._memobj.memory[99].get_raw())
        self.assertEqual(b'\xff' * 16,
                         self.radio._memobj.names[99].get_raw())
        self.assertEqual(0xFFFF, int(self.radio._memobj.nameflags[99]))

    def test_delete_used_slot_writes_empty_slot(self):
        self.radio.set_memory(self._mem(100, 146520000, name='USED'))
        self._delete(100)
        self.assertEqual(ftm150.EMPTY_SLOT,
                         self.radio._memobj.memory[99].get_raw())
        self.assertEqual(b'\xff' * 16,
                         self.radio._memobj.names[99].get_raw())
        self.assertEqual(0xFFFF, int(self.radio._memobj.nameflags[99]))

    def test_delete_unused_pms_writes_empty_slot(self):
        junk = bytes([0x01]) + bytes([0x5A]) * 15
        self.radio._memobj.pms[0].set_raw(junk)
        self.radio._memobj.pms_names[0].text.set_raw(b'JUNK' + b'\xff' * 12)
        self.radio._memobj.nameflags[999] = 0x1234
        mem = self.radio.get_memory('PMS_L_01')
        self.assertTrue(mem.empty)
        self.radio.set_memory(mem)
        self.assertEqual(ftm150.EMPTY_SLOT,
                         self.radio._memobj.pms[0].get_raw())
        self.assertEqual(b'\xff' * 16,
                         self.radio._memobj.pms_names[0].get_raw())
        self.assertEqual(0xFFFF, int(self.radio._memobj.nameflags[999]))

    def test_split_clears_offset_field(self):
        mem = self._mem(100, 444600000, '+', 5000000)
        self.radio.set_memory(mem)
        mem = self.radio.get_memory(100)
        mem.duplex = 'split'
        mem.offset = 449600000
        self.radio.set_memory(mem)
        raw = self.radio._memobj.memory[99].get_raw()
        # The TX frequency carries a split; the offset field is cleared.
        self.assertEqual(b'\x00\x00', raw[12:14])
        self.assertEqual(449600000, self.radio.get_memory(100).offset)

    def test_unknown_shift_code_cleared(self):
        # A shift code the driver does not know (the radio has left 1 in
        # a VFO record) is shown as simplex and written as simplex.
        rec = self.radio._memobj.vfo_b[1]
        raw = bytearray(rec.get_raw())
        raw[1] = (raw[1] & 0xF8) | 1
        rec.set_raw(bytes(raw))
        mem = self.radio.get_memory('VFO_B_144')
        self.assertEqual('', mem.duplex)
        self.radio.set_memory(mem)
        self.assertEqual(0, rec.get_raw()[1] & 0x07)
        mem.duplex = '+'
        mem.offset = 600000
        self.radio.set_memory(mem)
        self.assertEqual(3, rec.get_raw()[1] & 0x07)

    def _raw_memory(self, number, raw):
        self.radio._memobj.memory[number - 1].set_raw(raw)

    def test_8_33_records_from_cable(self):
        # ch033-035 as stored by the radio (cable read 051438Z): AM, 8.33.
        cases = [
            (33, '8010b11801020000000c000f00000000', 118016666, 0xB),
            (34, '8010d11800020000000c000f00000000', 118008333, 0xD),
            (35, '8010b11816020000000c000f00000000', 118166666, 0xB),
        ]
        for number, hexraw, freq, fine in cases:
            raw = bytes.fromhex(hexraw)
            self._raw_memory(number, raw)
            mem = self.radio.get_memory(number)
            self.assertFalse(mem.empty)
            self.assertEqual(freq, mem.freq)
            self.assertEqual(8.33, mem.tuning_step)
            self.assertEqual('AM', mem.mode)
            self.assertEqual(fine, raw[2] >> 4)
            self.radio.set_memory(mem)
            self.assertEqual(raw, self.radio._memobj.memory[number - 1]
                             .get_raw())

    def test_shift_codes_0_2_3(self):
        # ch050 (0x0B10): 0 simplex, 2 minus, 3 plus; offset byte 0.
        base = bytes.fromhex('81000145500000000010000f00000000')
        for code, duplex in ((0, ''), (2, '-'), (3, '+')):
            raw = bytearray(base)
            raw[1] = (raw[1] & 0xF8) | code
            self._raw_memory(50, bytes(raw))
            mem = self.radio.get_memory(50)
            self.assertEqual(duplex, mem.duplex)
            self.assertEqual(0, mem.offset)
            self.radio.set_memory(mem)
            self.assertEqual(bytes(raw),
                             self.radio._memobj.memory[49].get_raw())

    def _set_dtmf(self, name, value):
        from chirp import settings as chirp_settings
        group = self.radio.get_settings()
        hit = 0
        for g in group:
            for e in g:
                if (isinstance(e, chirp_settings.RadioSetting)
                        and e.get_name() == name):
                    e.value = value
                    hit += 1
        self.assertEqual(1, hit)
        self.radio.set_settings(group)

    def test_blank_dtmf_slot_is_fully_cleared(self):
        # Slot 1 after the radio cleared it (cable read 052628Z): FF in
        # the first byte and the old digits behind it. CHIRP shows it as
        # blank, so every write pads all 16 bytes with FF.
        cleared = bytes.fromhex('ff01640a01') + bytes([0xFF]) * 11
        blank = bytes([0xFF]) * 16
        self.radio._memobj.dtmf[0].digits.set_raw(cleared)
        self.assertEqual('', ftm150._decode_dtmf(cleared))
        self.assertEqual(blank, ftm150._encode_dtmf(''))
        self.radio.set_settings(self.radio.get_settings())
        self.assertEqual(blank, self.radio._memobj.dtmf[0].digits.get_raw())
        # Clearing an already blank slot keeps it blank.
        self._set_dtmf('dtmf0', '')
        self.assertEqual(blank, self.radio._memobj.dtmf[0].digits.get_raw())
        # The user clears a filled slot: all 16 bytes are FF.
        filled = bytes.fromhex('0a01640a01') + bytes([0xFF]) * 11
        self.radio._memobj.dtmf[0].digits.set_raw(filled)
        self._set_dtmf('dtmf0', '')
        self.assertEqual(blank, self.radio._memobj.dtmf[0].digits.get_raw())
        # An unchanged filled slot is written back as it is.
        self.radio._memobj.dtmf[0].digits.set_raw(filled)
        self.radio.set_settings(self.radio.get_settings())
        self.assertEqual(filled, self.radio._memobj.dtmf[0].digits.get_raw())
        # Junk behind the digits is replaced by FF padding.
        junk = bytes.fromhex('0a01640a01ff') + bytes([0x55]) * 10
        self.radio._memobj.dtmf[0].digits.set_raw(junk)
        self.radio.set_settings(self.radio.get_settings())
        self.assertEqual(filled, self.radio._memobj.dtmf[0].digits.get_raw())
        # A new value replaces the stale digits and is FF padded.
        self._set_dtmf('dtmf0', '123')
        self.assertEqual(bytes.fromhex('010203') + bytes([0xFF]) * 13,
                         self.radio._memobj.dtmf[0].digits.get_raw())
