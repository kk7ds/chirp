from chirp import chirp_common
from chirp import errors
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


class TestFT70Banks(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def setUp(self):
        super().setUp()
        self.bm = self.radio.get_bank_model()
        self.bank = self.bm.get_mappings()[3]
        self.obj = self.radio._memobj

    def _mem(self, number):
        mem = chirp_common.Memory()
        mem.number = number
        return mem

    def _slots(self):
        return [int(x) for x in self.obj.bank_members[3].channel]

    def _offset(self):
        return int(self.obj.bank_used[3].in_use)

    def test_offset_points_to_a_member(self):
        before = self.radio.get_mmap().get_packed()
        for number in (7, 2, 5):
            self.bm.add_memory_to_mapping(self._mem(number), self.bank)
        self.assertEqual([6, 1, 4, 0xFFFF], self._slots()[:4])
        # The radio skips a bank whose offset is on a free slot
        self.assertNotEqual(0xFFFF, self._slots()[self._offset() // 2])
        # The current bank of the saved VFO states is not touched
        after = self.radio.get_mmap().get_packed()
        for start in (0x0654, 0x06D4):
            self.assertEqual(before[start:start + 4], after[start:start + 4])

    def test_remove_moves_offset(self):
        for number in (7, 2):
            self.bm.add_memory_to_mapping(self._mem(number), self.bank)
        self.assertEqual(0, self._offset())
        self.bm.remove_memory_from_mapping(self._mem(7), self.bank)
        self.assertEqual([0xFFFF, 1], self._slots()[:2])
        self.assertEqual(2, self._offset())
        self.bm.remove_memory_from_mapping(self._mem(2), self.bank)
        self.assertEqual(0xFFFF, self._offset())

    def test_members_read_without_offset(self):
        self.obj.bank_members[3].channel[10] = 41
        self.obj.bank_used[3].in_use = 0xFFFF
        self.assertEqual([self.bank],
                         self.bm.get_memory_mappings(self._mem(42)))

    def test_preset_slots_kept(self):
        # A slot with a nonzero type (bits 11-14) is not a memory channel
        self.obj.bank_members[3].channel[0] = 0x0800
        self.obj.bank_used[3].in_use = 0
        self.bm.add_memory_to_mapping(self._mem(1), self.bank)
        self.assertEqual([0x0800, 0], self._slots()[:2])
        self.assertEqual(0, self._offset())
        self.assertEqual([self.bank],
                         self.bm.get_memory_mappings(self._mem(1)))
        self.assertEqual([], self.bm.get_memory_mappings(self._mem(0x801)))

    def test_edited_memory_stays_in_bank(self):
        mem = chirp_common.Memory()
        mem.number = 10
        mem.freq = 145500000
        self.radio.set_memory(mem)
        self.bm.add_memory_to_mapping(mem, self.bank)
        mem = self.radio.get_memory(10)
        mem.freq = 145600000
        self.radio.set_memory(mem)
        self.assertEqual([self.bank], self.bm.get_memory_mappings(mem))
        mem.empty = True
        self.radio.set_memory(mem)
        self.assertEqual([], self.bm.get_memory_mappings(mem))
        self.assertEqual(0xFFFF, self._offset())

    def test_offsets_fixed_before_upload(self):
        # As written by older versions of CHIRP
        self.obj.bank_members[3].channel[0] = 1
        self.obj.bank_used[3].in_use = 0x0006
        self.obj.bank_used[4].in_use = 0x0006
        self.radio._fix_bank_offsets()
        self.assertEqual(0, self._offset())
        self.assertEqual(0xFFFF, int(self.obj.bank_used[4].in_use))

    def _current(self):
        return [(int(s.bank), int(s.offset))
                for s in (self.obj.vfo_a_bank, self.obj.vfo_a_bank_spare)]

    def test_current_bank_set_before_upload(self):
        # Without a current bank the radio shows NO BNK on the BAND key
        for state in (self.obj.vfo_a_bank, self.obj.vfo_a_bank_spare):
            state.bank = state.offset = 0xFFFF
        for bank in self.bm.get_mappings():
            for mem in self.bm.get_mapping_memories(bank):
                self.bm.remove_memory_from_mapping(mem, bank)
        self.radio._fix_bank_offsets()
        self.assertEqual([(0xFFFF, 0xFFFF)] * 2, self._current())
        for number in (7, 2):
            self.bm.add_memory_to_mapping(self._mem(number), self.bank)
        self.radio._fix_bank_offsets()
        self.assertEqual([(3, self._offset())] * 2, self._current())
        self.radio.update_checksums()
        data = self.radio.get_mmap().get_packed()
        for start in (VFO_A, VFO_A_SPARE):
            self.assertEqual(sum(data[start:start + 0x7F]) % 256,
                             data[start + 0x7F])

    def test_current_bank_kept(self):
        self.bm.add_memory_to_mapping(self._mem(7), self.bank)
        for state in (self.obj.vfo_a_bank, self.obj.vfo_a_bank_spare):
            state.bank = 3
            state.offset = 0x0010
        self.radio._fix_bank_offsets()
        self.assertEqual([(3, 0x0010)] * 2, self._current())


class TestFT70Tones(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'
    NUMBER = 10

    def setUp(self):
        super().setUp()
        mem = chirp_common.Memory()
        mem.number = self.NUMBER
        mem.freq = 145500000
        self.radio.set_memory(mem)
        self._mem = self.radio._memobj.memory[self.NUMBER - 1]

    def _read(self, raw):
        self._mem.tone_mode = raw
        return self.radio.get_memory(self.NUMBER)

    def test_all_squelch_types_read(self):
        expected = {0: ('', None), 1: ('Tone', None), 2: ('TSQL', None),
                    3: ('DTCS', None), 4: ('TSQL-R', None),
                    5: ('', None), 6: ('', None), 7: ('', None),
                    8: ('', None), 9: ('Cross', 'DTCS->'),
                    10: ('Cross', 'Tone->DTCS'),
                    11: ('Cross', 'DTCS->Tone')}
        for raw, (tmode, cross_mode) in expected.items():
            mem = self._read(raw)
            self.assertEqual(tmode, mem.tmode, 'type %i' % raw)
            if cross_mode:
                self.assertEqual(cross_mode, mem.cross_mode)

    def test_squelch_types_written(self):
        for raw in (0, 1, 2, 3, 4, 9, 10, 11):
            mem = self._read(raw)
            self._mem.tone_mode = 0 if raw else 1
            self.radio.set_memory(mem)
            self.assertEqual(raw, int(self._mem.tone_mode))

    def test_unknown_squelch_type_kept(self):
        mem = self._read(7)
        self.radio.set_memory(mem)
        self.assertEqual(7, int(self._mem.tone_mode))
        mem.tmode = 'TSQL'
        self.radio.set_memory(mem)
        self.assertEqual(2, int(self._mem.tone_mode))


class TestFT70Minor(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def _set(self, name, index):
        settings = self.radio.get_settings()
        find_setting(settings, name).value.set_index(index)
        self.radio.set_settings(settings)
        return self.radio.get_mmap().get_packed()

    def test_beep_level(self):
        data = self._set('beep_settings.beep_level', 5)
        self.assertEqual(5, data[0x04C0] & 0x07)

    def test_busy_led(self):
        data = self._set('scan_settings.busy_led', 0)
        self.assertEqual(0, data[0x04F2] & 0x01)
        data = self._set('scan_settings.busy_led', 1)
        self.assertEqual(1, data[0x04F2] & 0x01)

    def test_rename_clears_label_tail(self):
        mem = chirp_common.Memory()
        mem.number = 10
        mem.freq = 145500000
        mem.name = 'ABC'
        self.radio.set_memory(mem)
        _mem = self.radio._memobj.memory[9]
        _mem.label_tail = 'DEFGHIJKLM'
        # A name the radio wrote, longer than CHIRP shows, is kept
        mem = self.radio.get_memory(10)
        self.radio.set_memory(mem)
        self.assertEqual('DEFGHIJKLM', str(_mem.label_tail))
        # A space at the end of the 6 characters is not a change
        _mem.label = 'ABC   '
        _mem.charsetbits[0] = 0x12
        mem = self.radio.get_memory(10)
        self.radio.set_memory(mem)
        self.assertEqual('ABC   DEFGHIJKLM',
                         str(_mem.label) + str(_mem.label_tail))
        self.assertEqual(0x12, int(_mem.charsetbits[0]))
        mem.name = 'XYZ'
        self.radio.set_memory(mem)
        self.assertEqual('XYZ' + '\xFF' * 13,
                         str(_mem.label) + str(_mem.label_tail))

    def test_rename_bank_clears_name_tail(self):
        bank = self.radio.get_bank_model().get_mappings()[0]
        _bank = self.radio._memobj.bank_info[0]
        bank.set_name('ABC')
        _bank.unknown = [0x00, 0x12]
        _bank.unknown1 = [ord(c) for c in 'DEFGHIJKLM']
        # The same name is not a change: the radio's 16 characters stay
        bank.set_name('ABC')
        self.assertEqual([ord(c) for c in 'DEFGHIJKLM'],
                         [int(x) for x in _bank.unknown1])
        self.assertEqual(0x12, int(_bank.unknown[1]))
        bank.set_name('XYZ')
        self.assertEqual('XYZ', bank.get_name())
        self.assertEqual([0xFF] * 10, [int(x) for x in _bank.unknown1])
        self.assertEqual([0, 0], [int(x) for x in _bank.unknown])


class TestFT70Hidden(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def _set(self, name, value):
        before = self.radio.get_mmap().get_packed()
        settings = self.radio.get_settings()
        find_setting(settings, name).value.set_value(value)
        self.radio.set_settings(settings)
        after = self.radio.get_mmap().get_packed()
        return [(i, before[i] ^ after[i])
                for i in range(len(after)) if before[i] != after[i]]

    def test_timed_vol(self):
        self.assertFalse(self.radio.get_mmap().get_packed()[0x04EC] & 0x80)
        self.assertEqual([(0x04EC, 0x80)],
                         self._set('scan_settings.timed_vol', True))

    def test_memory_protect(self):
        self.assertFalse(self.radio.get_mmap().get_packed()[0x04EB] & 0x04)
        self.assertEqual([(0x04EB, 0x04)],
                         self._set('scan_settings.memory_protect', True))


class TestFT70Modes(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'
    NUMBER = 10

    def setUp(self):
        super().setUp()
        mem = chirp_common.Memory()
        mem.number = self.NUMBER
        mem.freq = 145500000
        self.radio.set_memory(mem)
        self._mem = self.radio._memobj.memory[self.NUMBER - 1]

    def _write(self, mode, ams=False, vw=False):
        mem = self.radio.get_memory(self.NUMBER)
        mem.mode = mode
        mem.extra['ysf_ams'].value = ams
        mem.extra['ysf_vw'].value = vw
        self.radio.set_memory(mem)
        _mem = self._mem
        return (int(_mem.digmode), int(_mem.ams_mode), int(_mem.mode),
                int(_mem.deviation))

    def _read(self):
        mem = self.radio.get_memory(self.NUMBER)
        return (mem.mode, bool(mem.extra['ysf_ams'].value),
                bool(mem.extra['ysf_vw'].value))

    def test_written_as_the_radio_does(self):
        # digmode, ams_mode, RX MOD, deviation as the radio stores them
        self._mem.ams_mode = 2
        self.assertEqual((0, 2, 0, 0), self._write('FM'))
        self.assertEqual((0, 2, 0, 1), self._write('NFM'))
        self.assertEqual((0, 2, 1, 0), self._write('AM'))
        self.assertEqual((2, 0, 1, 0), self._write('DN'))
        self.assertEqual((3, 1, 1, 0), self._write('DN', vw=True))
        self.assertEqual((1, 0, 1, 0), self._write('DN', ams=True))
        self.assertEqual((1, 1, 1, 0), self._write('DN', True, True))
        self.assertEqual((1, 2, 0, 0), self._write('FM', ams=True))
        self.assertEqual((1, 3, 1, 0), self._write('AM', ams=True))

    def test_round_trip(self):
        for mode, ams, vw in (('FM', False, False), ('NFM', False, False),
                              ('AM', False, False), ('DN', False, False),
                              ('DN', False, True), ('DN', True, False),
                              ('DN', True, True), ('FM', True, False),
                              ('NFM', True, False), ('AM', True, False)):
            self._write(mode, ams, vw)
            self.assertEqual((mode, ams, vw), self._read())

    def test_read_from_radio_bits(self):
        self._mem.mode = 0
        for digmode, ams_mode, expected in (
                (0, 1, ('FM', False, False)), (2, 3, ('DN', False, False)),
                (3, 0, ('DN', False, True)), (1, 0, ('DN', True, False)),
                (1, 1, ('DN', True, True)), (1, 2, ('FM', True, False))):
            self._mem.digmode = digmode
            self._mem.ams_mode = ams_mode
            self.assertEqual(expected, self._read())

    def test_unchanged_memory_kept(self):
        # The memory of the test image is AMS with FM as current mode
        for number in range(1, 901):
            mem = self.radio.get_memory(number)
            if not mem.empty:
                break
        self.assertEqual(('FM', True), (mem.mode,
                                        bool(mem.extra['ysf_ams'].value)))
        start = 0x2D4A + (number - 1) * 32

        def mode_bytes():
            data = self.radio.get_mmap().get_packed()
            return [data[start + 1], data[start + 5], data[start + 0x1E],
                    data[start] & 0x20]

        before = mode_bytes()
        self.radio.set_memory(mem)
        self.assertEqual(before, mode_bytes())

    def test_memory_without_extra(self):
        mem = chirp_common.Memory()
        mem.number = self.NUMBER
        mem.freq = 145500000
        mem.mode = 'DN'
        self.radio.set_memory(mem)
        self.assertEqual(2, int(self._mem.digmode))


class TestFT70Settings(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def _set(self, name, value):
        before = self.radio.get_mmap().get_packed()
        settings = self.radio.get_settings()
        find_setting(settings, name).value.set_value(value)
        self.radio.set_settings(settings)
        after = self.radio.get_mmap().get_packed()
        return {i: (before[i], after[i])
                for i in range(len(after)) if before[i] != after[i]}

    def test_ams_tx_mode(self):
        # Values of the radio: 0 TX AUT, 1 TX MAN, 2 TX FM, 3 TX DIG
        for label, value in (('TX DIGITAL', 3), ('TX FM', 2),
                             ('TX Auto', 0)):
            self._set('digital_settings.ams_tx_mode', label)
            data = self.radio.get_mmap().get_packed()
            self.assertEqual(value, data[0xCF7C] & 0x03)
        self.radio._memobj.digital_settings.ams_tx_mode = 3
        setting = find_setting(self.radio.get_settings(),
                               'digital_settings.ams_tx_mode')
        self.assertEqual('TX DIGITAL', str(setting.value))

    def test_rx_save_values(self):
        setting = find_setting(self.radio.get_settings(),
                               'scan_settings.rx_save')
        options = setting.value.get_options()
        # 38 values in the radio, 60 s the last one
        self.assertEqual(38, len(options))
        self.assertEqual('10.0s', options[27])
        self.assertEqual('60s', options[37])

    def test_gm_interval_bits(self):
        self.radio._memobj.scan_settings.unknown9_6 = 3
        changed = self._set('scan_settings.gm_interval', 'OFF')
        for before, after in changed.values():
            self.assertEqual(before & 0xCF, after & 0xCF)
        data = self.radio.get_mmap().get_packed()
        self.assertEqual(0xC0, data[0x04EB] & 0xC0)
        self.assertEqual(2, data[0x04EB] >> 4 & 3)


class TestFT70MemoryExtra(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def test_memory_settings_written(self):
        mem = chirp_common.Memory()
        mem.number = 10
        mem.freq = 145500000
        self.radio.set_memory(mem)
        _mem = self.radio._memobj.memory[9]
        self.assertEqual(13, int(_mem.pr_freq))     # 1600 Hz
        mem = self.radio.get_memory(10)
        mem.extra['rf_squelch'].value = 'S9'
        mem.extra['dcs_inv'].value = 'RXRTXR'
        mem.extra['att'].value = True
        mem.extra['bell'].value = True
        self.radio.set_memory(mem)
        data = self.radio.get_mmap().get_packed()
        rec = data[0x2D4A + 9 * 32:0x2D4A + 10 * 32]
        self.assertEqual(9, rec[0x1E] & 0x0F)
        self.assertEqual(4, rec[0x1D] >> 5)
        self.assertEqual(13, rec[0x1D] & 0x1F)
        self.assertEqual(0x21, rec[0x1F] & 0x27)

    def test_step_833(self):
        self.assertIn(8.33, self.radio.get_features().valid_tuning_steps)


class TestFT70AutoStep(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def test_auto_step(self):
        mem = chirp_common.Memory()
        mem.number = 10
        mem.freq = 145500000
        self.radio.set_memory(mem)
        _mem = self.radio._memobj.memory[9]
        _mem.step_manual = 0
        mem = self.radio.get_memory(10)
        self.radio.set_memory(mem)
        self.assertEqual(0, int(_mem.step_manual))   # unchanged: kept
        mem.extra['auto_step'].value = True
        self.radio.set_memory(mem)
        self.assertEqual((1, 1), (int(_mem.auto_step),
                                  int(_mem.step_manual)))
        mem = self.radio.get_memory(10)
        self.assertTrue(mem.extra['auto_step'].value)
        mem.extra['auto_step'].value = False
        mem.tuning_step = 25
        self.radio.set_memory(mem)
        self.assertEqual((0, 7), (int(_mem.auto_step), int(_mem.tune_step)))


class TestFT70MenuSettings(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def _set(self, name, value):
        before = self.radio.get_mmap().get_packed()
        settings = self.radio.get_settings()
        find_setting(settings, name).value.set_value(value)
        self.radio.set_settings(settings)
        after = self.radio.get_mmap().get_packed()
        return {i: before[i] ^ after[i]
                for i in range(len(after)) if before[i] != after[i]}

    def _check(self, name, offset, mask, values):
        # Each value lands in its bits, nothing else changes
        shift = (mask & -mask).bit_length() - 1
        for label, raw in values:
            changed = self._set(name, label)
            self.assertTrue(set(changed) <= {offset})
            self.assertFalse(changed.get(offset, 0) & ~mask)
            data = self.radio.get_mmap().get_packed()
            self.assertEqual(raw, (data[offset] & mask) >> shift)
            setting = find_setting(self.radio.get_settings(), name)
            self.assertEqual(label, str(setting.value))

    def test_bell_rings(self):
        self._check('first_settings.bell_rings', 0x04BF, 0x1F,
                    [('CONT', 21), ('1 T', 1), ('20 T', 20)])

    def test_bell_rings_off_read(self):
        self.radio._memobj.first_settings.bell_rings = 0
        setting = find_setting(self.radio.get_settings(),
                               'first_settings.bell_rings')
        self.assertEqual('Off', str(setting.value))

    def test_switches(self):
        for name, offset, mask, labels in (
                ('scan_settings.sql_exp', 0x04E8, 0x02, ('SPL.OFF', 'SPL.ON')),
                ('scan_settings.ts_speed', 0x04E8, 0x10, ('FAST', 'SLOW')),
                ('scan_settings.ts_mute', 0x04E9, 0x40, ('Off', 'On')),
                ('scan_settings.mw_mode', 0x04EB, 0x01, ('LOWER', 'NEXT')),
                ('scan_settings.wx_alert', 0x04EC, 0x10, ('Off', 'On')),
                ('scan_settings.pager_answer_back', 0x04ED, 0x04,
                 ('Off', 'On'))):
            self._check(name, offset, mask,
                        [(labels[1], 1), (labels[0], 0)])

    def test_wires_dg_id(self):
        self._check('wires.dg_id', 0xCECE, 0x7F,
                    [('DGID99', 99), ('DGID07', 7), ('AUTO', 0)])


class TestFT70Docs(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def _settings(self, group):
        for element in group:
            if isinstance(element, RadioSetting):
                yield element
            else:
                yield from self._settings(element)

    def test_every_setting_has_help(self):
        mem = chirp_common.Memory()
        mem.number = 10
        mem.freq = 145500000
        self.radio.set_memory(mem)
        groups = [self.radio.get_settings(), self.radio.get_memory(10).extra]
        for group in groups:
            for rs in self._settings(group):
                self.assertTrue(rs.__doc__, rs.get_name())


class TestFT70Specials(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'
    FLAGS, RECORDS = 0x280A, 0x2D4A

    def _write(self, name, freq):
        mem = self.radio.get_memory(name)
        mem.empty = False
        mem.freq = freq
        self.radio.set_memory(mem)
        return self.radio.get_mmap().get_packed()

    def test_names_and_records(self):
        rf = self.radio.get_features()
        self.assertEqual(99 + 100 + 12, len(rf.valid_special_chans))
        # Skip901 is record 900, L1 record 1000, U50 record 1099
        for name, record in (('Skip901', 900), ('Skip999', 998),
                             ('L1', 1000), ('U1', 1001), ('U50', 1099)):
            data = self._write(name, 145550000)
            self.assertEqual(0x03, data[self.FLAGS + record], name)
            start = self.RECORDS + 32 * record
            self.assertEqual(b'\x14\x55\x50', data[start + 2:start + 5])
            self.assertEqual(145550000, self.radio.get_memory(name).freq)

    def test_record_999_unused(self):
        before = self.radio.get_mmap().get_packed()
        for name in ['Skip%d' % i for i in range(901, 1000)]:
            self._write(name, 145550000)
        after = self.radio.get_mmap().get_packed()
        start = self.RECORDS + 32 * 999
        self.assertEqual(before[start:start + 32], after[start:start + 32])
        self.assertEqual(before[self.FLAGS + 999], after[self.FLAGS + 999])

    def test_delete_special(self):
        self._write('L2', 430000000)
        mem = self.radio.get_memory('L2')
        mem.empty = True
        self.radio.set_memory(mem)
        data = self.radio.get_mmap().get_packed()
        self.assertEqual(0x00, data[self.FLAGS + 1002])
        start = self.RECORDS + 32 * 1002
        self.assertEqual(b'\xFF' * 32, data[start:start + 32])
        self.assertTrue(self.radio.get_memory('L2').empty)

    def test_home(self):
        before = self.radio.get_mmap().get_packed()
        mem = self.radio.get_memory('Home7')
        self.assertFalse(mem.empty)
        self.assertIn('empty', mem.immutable)
        mem.freq = 145500000
        mem.name = 'HOME'
        self.radio.set_memory(mem)
        data = self.radio.get_mmap().get_packed()
        start = 0x10CA + 32 * 6
        self.assertEqual(b'\x14\x55\x00', data[start + 2:start + 5])
        self.assertEqual(b'HOME\xFF\xFF', data[start + 8:start + 14])
        # No flag byte changes for a home channel
        self.assertEqual(before[0x280A:0x2D4A], data[0x280A:0x2D4A])

    def test_medium_wave_step(self):
        self.radio._memobj.home[0].tune_step = 10
        self.assertEqual(9, self.radio.get_memory('Home1').tuning_step)

    def test_not_in_banks(self):
        bm = self.radio.get_bank_model()
        mem = self.radio.get_memory('L1')
        self.assertRaises(errors.RadioError, bm.add_memory_to_mapping,
                          mem, bm.get_mappings()[0])


class TestFT70System(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def _set(self, name, value):
        settings = self.radio.get_settings()
        find_setting(settings, name).value.set_value(value)
        self.radio.set_settings(settings)
        self.radio.update_checksums()
        return self.radio.get_mmap().get_packed()

    def _sums_good(self, data):
        for start in (0x05CA, 0x060A):
            self.assertEqual(sum(data[start:start + 0x3F]) % 256,
                             data[start + 0x3F])

    def test_priority_both_copies(self):
        data = self._set('priority', '1')
        self.assertEqual(b'\x00\x00', data[0x05CC:0x05CE])
        self.assertEqual(b'\x00\x00', data[0x060C:0x060E])
        self._sums_good(data)
        data = self._set('priority', 'Off')
        self.assertEqual(b'\xFF\xFF', data[0x05CC:0x05CE])
        self.assertEqual(b'\xFF\xFF', data[0x060C:0x060E])
        self._sums_good(data)

    def test_deleting_priority_clears_it(self):
        self._set('priority', '1')
        mem = self.radio.get_memory(1)
        mem.empty = True
        self.radio.set_memory(mem)
        self.assertEqual(0xFFFF, int(self.radio._memobj.priority))
        self.assertEqual(0xFFFF, int(self.radio._memobj.priority_spare))

    def test_password(self):
        data = self._set('password_digits', '1234')
        self.assertEqual(b'\x01\x02\x03\x04', data[0x0496:0x049A])
        data = self._set('password_digits', '')
        self.assertEqual(b'\xFF' * 4, data[0x0496:0x049A])
        before = data[0x04EC]
        data = self._set('scan_settings.password', 'On')
        self.assertEqual(before | 0x01, data[0x04EC])

    def test_password_needs_four_digits(self):
        settings = self.radio.get_settings()
        find_setting(settings, 'password_digits').value.set_value('12')
        self.assertRaises(Exception, self.radio.set_settings, settings)

    def test_password_letters_kept(self):
        self.radio._memobj.password_digits = [1, 0x0A, 2, 3]
        setting = find_setting(self.radio.get_settings(), 'password_digits')
        self.assertEqual('1A23', str(setting.value))

    def test_opening_message(self):
        data = self._set('opening_message.text', 'HELLO')
        self.assertEqual(b'HELLO' + b'\xFF' * 11, data[0x0482:0x0492])
        self.assertEqual(b'\x00\x00', data[0x0480:0x0482])


class TestFT70MoreItems(base.RadioTest):
    VENDOR_MODEL = 'Yaesu_FT-70D'

    def _set(self, name, value):
        before = self.radio.get_mmap().get_packed()
        settings = self.radio.get_settings()
        find_setting(settings, name).value.set_value(value)
        self.radio.set_settings(settings)
        self.radio.update_checksums()
        after = self.radio.get_mmap().get_packed()
        sums = {0x0609, 0x0649, VFO_A + 0x7F, VFO_A_SPARE + 0x7F, 0xFECA}
        return after, {i for i in range(len(after))
                       if before[i] != after[i] and i not in sums}

    def test_scan_width_both_copies(self):
        for name, offset in (('vfo_scan_width', 0x069A),
                             ('memory_scan_width', 0x069B)):
            for label, raw in (('ALL', 4), ('BAND', 3)):
                data, changed = self._set(name, label)
                self.assertEqual(raw, data[offset])
                self.assertEqual(raw, data[offset + 0x80])
                self.assertTrue(changed <= {offset, offset + 0x80})
                for start in (VFO_A, VFO_A_SPARE):
                    self.assertEqual(sum(data[start:start + 0x7F]) % 256,
                                     data[start + 0x7F])

    def test_scan_width_other_values_shown_as_band(self):
        self.radio._memobj.vfo_scan_width = 1
        setting = find_setting(self.radio.get_settings(), 'vfo_scan_width')
        self.assertEqual('BAND', str(setting.value))

    def test_pager_codes(self):
        data, changed = self._set('pager_rx', '12 34')
        self.assertEqual(b'\x0B\x21', data[0x0492:0x0494])
        self.assertEqual({0x0492, 0x0493}, changed)
        data, changed = self._set('pager_tx', '50 01')
        self.assertEqual(b'\x31\x00', data[0x0494:0x0496])
        self.assertEqual({0x0494, 0x0495}, changed)
        setting = find_setting(self.radio.get_settings(), 'pager_rx')
        self.assertEqual('12 34', str(setting.value))

    def test_pager_code_rules(self):
        for bad in ('05 05', '00 10', '51 10', '12'):
            settings = self.radio.get_settings()
            find_setting(settings, 'pager_rx').value.set_value(bad)
            self.assertRaises(Exception, self.radio.set_settings, settings)

    def test_show_name(self):
        mem = chirp_common.Memory()
        mem.number = 10
        mem.freq = 145500000
        self.radio.set_memory(mem)
        _mem = self.radio._memobj.memory[9]
        self.assertEqual(1, int(_mem.display_tag))
        mem = self.radio.get_memory(10)
        self.assertTrue(mem.extra['display_tag'].value)
        mem.extra['display_tag'].value = False
        self.radio.set_memory(mem)
        self.assertEqual(0, int(_mem.display_tag))
        # Saving the memory again keeps the choice
        self.radio.set_memory(self.radio.get_memory(10))
        self.assertEqual(0, int(_mem.display_tag))
