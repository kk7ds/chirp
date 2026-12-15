import os
import unittest
from unittest import mock

from tests.unit import base  # noqa: F401 (installs _)
from chirp import chirp_common, errors, memmap
from chirp.drivers import ft3185
from chirp.settings import InvalidValueError

START = bytes.fromhex("53030056")
END = bytes.fromhex("450146")
ACK = bytes.fromhex("060107")


def ck(data):
    return bytes([sum(data) & 0xFF])


def make_image():
    """Synthetic image: model code and a recognisable byte pattern"""
    image = bytearray((i * 7 + 3) & 0xFF for i in range(ft3185.MEMSIZE))
    image[:6] = b"AH087N"
    image[0x10:0x30] = bytes(32)
    return bytes(image)


def blocks():
    """Address and length of the radio's transfer units"""
    plan = [(0, 16)]
    addr = 0x30
    for size in [32] * 193 + [16] * 6 + [5, 7, 24]:
        plan.append((addr, size))
        addr += size
    assert addr == ft3185.MEMSIZE
    return plan


def data_frame(image, addr, size, op=0x54):
    frame = bytes([op, size + 3, addr >> 8, addr & 0xFF])
    frame += image[addr:addr + size]
    return frame + ck(frame)


class FakeRadio(object):
    """Plays the radio on a pipe; reacts to what the PC writes"""

    def __init__(self, script):
        self.script = list(script)  # bytes the radio sends after each ACK
        self.rx = bytearray(self.script.pop(0))
        self.written = []
        self.timeout = None

    def read(self, count=1):
        out = bytes(self.rx[:count])
        del self.rx[:count]
        return out

    def write(self, data):
        self.written.append(bytes(data))
        self.react(bytes(data))

    def react(self, data):
        if data == ACK and self.script:
            self.rx += self.script.pop(0)

    def acks(self):
        return [w for w in self.written if w == ACK]


class UploadRadio(FakeRadio):
    """Radio side of an upload: asks for blocks, collects the answers"""

    def __init__(self, plan, requests=None):
        self.plan = plan
        self.answers = []
        reqs = requests
        if reqs is None:
            reqs = []
            for addr, size in plan:
                frame = bytes([0x52, 4, addr >> 8, addr & 0xFF, size])
                reqs.append(frame + ck(frame))
        self.reqs = reqs
        super(UploadRadio, self).__init__([START])
        self.rx = bytearray(START)
        self.stage = 'start'

    def react(self, data):
        if data == ACK and self.stage == 'start':
            self.stage = 'requests'
            self.rx += self.reqs.pop(0)
        elif data == ACK:
            self.stage = 'done'
        elif self.stage == 'requests':
            self.answers.append(data)
            self.rx += self.reqs.pop(0) if self.reqs else END


class TestFT3185Transfer(unittest.TestCase):
    def setUp(self):
        self.image = make_image()
        self.statuses = []
        self._timeouts = (ft3185.START_TIMEOUT, ft3185.FRAME_TIMEOUT)
        ft3185.START_TIMEOUT = ft3185.FRAME_TIMEOUT = 0.05

    def tearDown(self):
        ft3185.START_TIMEOUT, ft3185.FRAME_TIMEOUT = self._timeouts

    def radio(self, pipe):
        r = ft3185.FT3185Radio(None)
        r.pipe = pipe
        r.status_fn = self.statuses.append
        return r

    def frames(self, skip=(), bad=None):
        out = []
        for n, (addr, size) in enumerate(blocks()):
            if addr in skip:
                continue
            frame = data_frame(self.image, addr, size)
            if n == bad:
                frame = frame[:-1] + bytes([frame[-1] ^ 1])
            out.append(frame)
        return out

    def test_plan(self):
        plan = blocks()
        self.assertEqual(len(plan), 203)
        self.assertEqual(sum(size for _, size in plan), 6324)

    def test_download(self):
        # every ACK releases the radio's next frame
        pipe = FakeRadio([START] + self.frames() + [END, b''])
        r = self.radio(pipe)
        mmap = ft3185._download(r)
        self.assertIsInstance(mmap, memmap.MemoryMapBytes)
        self.assertEqual(mmap.get_packed(), self.image)
        self.assertEqual(len(pipe.acks()), 205)
        self.assertTrue(all(w == ACK for w in pipe.written))
        self.assertEqual(self.statuses[-1].cur, self.statuses[-1].max)
        self.assertIsInstance(self.statuses[-1], chirp_common.Status)

    def test_download_repeated_start(self):
        pipe = FakeRadio([START, START, START] + self.frames() + [END, b''])
        mmap = ft3185._download(self.radio(pipe))
        self.assertEqual(mmap.get_packed(), self.image)
        self.assertEqual(len(pipe.acks()), 207)

    def test_download_too_many_repeats(self):
        pipe = FakeRadio([START] * 9)
        self.assertRaises(errors.RadioError, ft3185._download,
                          self.radio(pipe))

    def test_download_bad_checksum(self):
        pipe = FakeRadio([START] + self.frames(bad=10) + [END, b''])
        self.assertRaises(errors.RadioError, ft3185._download,
                          self.radio(pipe))
        # start ACK + frames 0..9 ACKed (the first frame is block 0)
        self.assertEqual(len(pipe.acks()), 1 + 10)

    def test_download_missing_coverage(self):
        pipe = FakeRadio([START] + self.frames(skip=(0x0030,)) +
                         [END, b''])
        self.assertRaises(errors.RadioError, ft3185._download,
                          self.radio(pipe))

    def test_download_outside_image(self):
        frame = bytes([0x54, 35, 0x18, 0xD0]) + bytes(32)
        pipe = FakeRadio([START, frame + ck(frame), b''])
        self.assertRaises(errors.RadioError, ft3185._download,
                          self.radio(pipe))
        self.assertEqual(len(pipe.acks()), 1)

    def test_no_response(self):
        for transfer in (ft3185._download, ft3185._upload):
            pipe = FakeRadio([b''])
            r = self.radio(pipe)
            r._mmap = memmap.MemoryMapBytes(self.image)
            self.assertRaises(errors.RadioNoResponse, transfer, r)
            self.assertEqual(pipe.written, [])

    def test_start_found_in_noise(self):
        # Each prefix holds a byte that looks like the begin of a start frame
        for noise in (b'\x53', b'\x53\x03', b'\x00\x53\x53', END + b'\x53'):
            pipe = FakeRadio([noise + START] + self.frames() + [END, b''])
            mmap = ft3185._download(self.radio(pipe))
            self.assertEqual(mmap.get_packed(), self.image)

    def test_endless_noise_times_out(self):
        pipe = mock.Mock()
        pipe.read.return_value = b'\x00'
        with self.assertRaises(errors.RadioError) as ctx:
            ft3185._download(self.radio(pipe))
        self.assertNotIsInstance(ctx.exception, errors.RadioNoResponse)
        pipe.write.assert_not_called()

    def test_radio_stops_halfway(self):
        pipe = FakeRadio([START] + self.frames()[:10] + [b''])
        with self.assertRaises(errors.RadioError) as ctx:
            ft3185._download(self.radio(pipe))
        self.assertIn('stopped responding', str(ctx.exception))

    def test_download_other_model_refused(self):
        self.image = b'AH099X' + self.image[6:]
        pipe = FakeRadio([START] + self.frames() + [END, b''])
        with self.assertRaises(errors.RadioError) as ctx:
            self.radio(pipe).sync_in()
        self.assertIn('AH099X', str(ctx.exception))

    def test_upload_other_model_refused(self):
        for header in (b'AH099X', bytes(6), b'\xff' * 6):
            pipe = UploadRadio(blocks())
            r = self.radio(pipe)
            r._mmap = memmap.MemoryMapBytes(header + self.image[6:])
            self.assertRaises(errors.RadioError, ft3185._upload, r)
            self.assertEqual(pipe.written, [])

    def test_wrong_size_refused(self):
        for data in (b'', self.image[:3000], self.image + b'\x00'):
            self.assertRaises(errors.RadioError, ft3185.FT3185Radio,
                              memmap.MemoryMapBytes(data))

    def test_upload(self):
        pipe = UploadRadio(blocks())
        r = self.radio(pipe)
        r._mmap = memmap.MemoryMapBytes(self.image)
        ft3185._upload(r)
        self.assertEqual(pipe.stage, 'done')
        self.assertEqual(len(pipe.answers), 203)
        for (addr, size), answer in zip(blocks(), pipe.answers):
            self.assertEqual(answer, data_frame(self.image, addr, size,
                                                op=0x52))
        self.assertEqual(len(pipe.acks()), 2)
        self.assertEqual(self.statuses[-1].cur, self.statuses[-1].max)

    def test_upload_out_of_range(self):
        plan = [(0, 16), (0x18D0, 32)]
        pipe = UploadRadio(plan)
        r = self.radio(pipe)
        r._mmap = memmap.MemoryMapBytes(self.image)
        self.assertRaises(errors.RadioError, ft3185._upload, r)
        self.assertEqual(len(pipe.answers), 1)
        self.assertEqual(pipe.written[-1], pipe.answers[0])

    def test_upload_calibration_refused(self):
        plan = [(0, 16), (0x0020, 16)]
        pipe = UploadRadio(plan)
        r = self.radio(pipe)
        r._mmap = memmap.MemoryMapBytes(self.image)
        self.assertRaises(errors.RadioError, ft3185._upload, r)
        self.assertEqual(len(pipe.answers), 1)
        self.assertEqual(pipe.written[-1], pipe.answers[0])

    def test_upload_bad_request(self):
        bad = bytes([0x52, 4, 0, 0x30, 32, 0])  # wrong checksum
        pipe = UploadRadio(blocks(), requests=[bad])
        r = self.radio(pipe)
        r._mmap = memmap.MemoryMapBytes(self.image)
        self.assertRaises(errors.RadioError, ft3185._upload, r)
        self.assertEqual(pipe.answers, [])
        self.assertEqual(pipe.written, [ACK])

    def test_prompts(self):
        rp = ft3185.FT3185Radio.get_prompts()
        self.assertIn("EDT TX", rp.pre_download)
        self.assertIn("EDT RX", rp.pre_upload)
        self.assertTrue(rp.experimental)
        # CHIRP has read the port before it shows these instructions
        for prompt in (rp.pre_download, rp.pre_upload):
            self.assertNotIn("Select the port now", prompt)

    def test_upload_end_at_once(self):
        pipe = UploadRadio(blocks(), requests=[END])
        r = self.radio(pipe)
        r._mmap = memmap.MemoryMapBytes(self.image)
        self.assertRaises(errors.RadioError, ft3185._upload, r)
        self.assertEqual(pipe.answers, [])

    def test_upload_end_early(self):
        pipe = UploadRadio(blocks()[:100])
        r = self.radio(pipe)
        r._mmap = memmap.MemoryMapBytes(self.image)
        self.assertRaises(errors.RadioError, ft3185._upload, r)
        self.assertEqual(len(pipe.answers), 100)

    def test_upload_repeats_do_not_count_twice(self):
        plan = blocks()
        pipe = UploadRadio(plan[:1] + plan[1:2] * 2 + plan[2:-1])
        r = self.radio(pipe)
        r._mmap = memmap.MemoryMapBytes(self.image)
        self.assertRaises(errors.RadioError, ft3185._upload, r)


IMAGE = os.path.join(os.path.dirname(__file__), '..', 'images',
                     'Yaesu_FT-3185.img')


class TestFT3185Memory(unittest.TestCase):
    def setUp(self):
        self.radio = ft3185.FT3185Radio(IMAGE)

    def raw(self, number):
        return self.radio._access(number)[0]

    def all_numbers(self):
        rf = self.radio.get_features()
        return (list(range(rf.memory_bounds[0], rf.memory_bounds[1] + 1)) +
                list(rf.valid_special_chans))

    def test_roundtrip_identical(self):
        before = self.radio.get_mmap().get_packed()
        for number in self.all_numbers():
            self.radio.set_memory(self.radio.get_memory(number))
        after = self.radio.get_mmap().get_packed()
        diff = [hex(i) for i in range(len(before)) if before[i] != after[i]]
        self.assertEqual(diff, [])

    def test_dtcs_edit_sets_rx(self):
        mem = self.radio.get_memory(7)
        self.assertEqual(mem.tmode, 'DTCS')
        self.assertEqual(mem.dtcs, 125)
        mem.dtcs = 754
        self.radio.set_memory(mem)
        _mem = self.raw(7)
        code = chirp_common.DTCS_CODES.index(754)
        self.assertEqual(int(_mem.tx_dcs), code)
        self.assertEqual(int(_mem.rx_dcs), code)
        self.assertEqual(self.radio.get_memory(7).dtcs, 754)

    def test_dtcs_new_memory(self):
        number = next(n for n in range(200)
                      if self.radio.get_memory(n).empty)
        mem = chirp_common.Memory()
        mem.number = number
        mem.freq = 145500000
        mem.tmode = 'DTCS'
        mem.dtcs = 754
        self.radio.set_memory(mem)
        _mem = self.raw(number)
        code = chirp_common.DTCS_CODES.index(754)
        self.assertEqual(int(_mem.tx_dcs), code)
        self.assertEqual(int(_mem.rx_dcs), code)

    def test_dtcs_mode_change_sets_rx(self):
        mem = self.radio.get_memory(0)
        mem.tmode = 'DTCS'
        mem.dtcs = 125
        self.radio.set_memory(mem)
        _mem = self.raw(0)
        self.assertEqual(int(_mem.rx_dcs), int(_mem.tx_dcs))

    def test_tsql_r_unchanged(self):
        mem = self.radio.get_memory(8)
        self.assertEqual(mem.tmode, 'TSQL-R')
        before = self.raw(8).get_raw(asbytes=True)
        self.radio.set_memory(mem)
        self.assertEqual(self.raw(8).get_raw(asbytes=True), before)

    def test_tsql_edit_sets_both(self):
        mem = self.radio.get_memory(8)
        mem.ctone = 100.0
        self.radio.set_memory(mem)
        _mem = self.raw(8)
        tone = chirp_common.TONES.index(100.0)
        self.assertEqual(int(_mem.rx_tone), tone)
        self.assertEqual(int(_mem.tx_tone), tone)

    def copy_to(self, mem, number):
        """What the memory editor does for copy and paste"""
        mem = mem.dupe()
        mem.immutable = []
        mem.number = self.radio.get_memory(number).number
        mem.extd_number = number if isinstance(number, str) else ''
        self.radio.set_memory(mem)
        return self.raw(number)

    def test_copy_and_undo_keep_the_record(self):
        # 7 is DTCS with a different RX code, 8 is TSQL-R with a different
        # TX tone; CHIRP shows only one half of each pair.
        for number in (7, 8):
            before = self.raw(number).get_raw(asbytes=True)
            mem = self.radio.get_memory(number)
            for target in (50, 'L9'):
                copy = self.copy_to(mem, target)
                self.assertEqual(copy.get_raw(asbytes=True), before)
            self.radio.erase_memory(number)
            self.assertTrue(self.radio.get_memory(number).empty)
            self.radio.set_memory(mem)
            self.assertEqual(self.raw(number).get_raw(asbytes=True), before)

    def test_edit_and_undo_restore_the_pair(self):
        for number in (7, 8):
            before = self.raw(number).get_raw(asbytes=True)
            mem = self.radio.get_memory(number)
            for edit in ({'tmode': ''}, {'tmode': 'Tone'},
                         {'tmode': 'TSQL', 'ctone': 100.0},
                         {'tmode': 'DTCS', 'dtcs': 754}):
                new = mem.dupe()
                for field, value in edit.items():
                    setattr(new, field, value)
                self.radio.set_memory(new)
                self.radio.set_memory(mem)
                self.assertEqual(self.raw(number).get_raw(asbytes=True),
                                 before)

    def test_copy_over_other_memory_keeps_the_pair(self):
        self.raw(7).rx_dcs = 0
        self.raw(8).tx_tone = 8
        for number in (7, 8):
            # Both hidden values are the defaults, which the target has too
            copy = self.copy_to(self.radio.get_memory(number), 0)
            self.assertEqual(copy.get_raw(asbytes=True),
                             self.raw(number).get_raw(asbytes=True))

    def test_hidden_tone_change_is_not_sent(self):
        # CHIRP's band plan may set rtone when the user edits the frequency
        mem = chirp_common.Memory(50)
        mem.freq = 145500000
        mem.tmode = 'TSQL'
        mem.ctone = 100.0
        self.radio.set_memory(mem)
        for number in (50, 8):
            mem = self.radio.get_memory(number)
            mem.rtone = 91.5
            self.radio.set_memory(mem)
            _mem = self.raw(number)
            self.assertEqual(int(_mem.tx_tone), int(_mem.rx_tone))

    def test_different_pair_is_shown(self):
        for number, text in ((7, 'TX 125, RX 143'), (8, 'TX 123.0, RX 131.8')):
            setting = self.radio.get_memory(number).extra['tone_pair']
            self.assertEqual(str(setting.value), text)
            self.assertFalse(setting.value.get_mutable())
        self.assertNotIn('tone_pair', self.radio.get_memory(0).extra)

    def test_copy_from_other_radio_sets_both(self):
        mem = chirp_common.Memory(8)
        mem.freq = 145500000
        mem.tmode = 'TSQL'
        mem.ctone = 100.0
        self.radio.set_memory(mem)
        tone = chirp_common.TONES.index(100.0)
        self.assertEqual(int(self.raw(8).rx_tone), tone)
        self.assertEqual(int(self.raw(8).tx_tone), tone)

    def test_offset_zero_kept(self):
        for number in (0, 50):
            mem = chirp_common.Memory(number)
            mem.freq = 173900000
            mem.duplex = '+'
            mem.offset = 0
            self.assertEqual(self.radio.validate_memory(mem), [])
            self.radio.set_memory(mem)
            mem = self.radio.get_memory(number)
            self.assertEqual((mem.duplex, mem.offset), ('+', 0))
            self.assertEqual(self.radio.validate_memory(mem), [])

    def test_split_to_simplex_resets_offset(self):
        mem = self.radio.get_memory(0)
        mem.duplex = 'split'
        mem.offset = 146000000
        self.radio.set_memory(mem)
        self.assertEqual(self.radio.get_memory(0).offset, 146000000)
        mem = self.radio.get_memory(0)
        mem.duplex = ''
        self.radio.set_memory(mem)
        self.assertEqual(self.radio.get_memory(0).offset, 600000)

    def test_split_outside_band_refused(self):
        mem = self.radio.get_memory(0)
        mem.duplex = 'split'
        for offset in (0, 135995000, 174000000, 433000000):
            mem.offset = offset
            self.assertTrue(self.radio.validate_memory(mem))

    def test_extras(self):
        values = {'ext_tone': 'D Code', 'auto_step': False,
                  'bell': '5 times', 'clock_shift': True,
                  'priority': True, 'show_name': False}
        for number in (0, 'L0', 'HOME'):
            mem = self.radio.get_memory(number)
            mem.tmode = ''
            mem.name = 'TEST'
            self.radio.set_memory(mem)
            mem = self.radio.get_memory(number)
            for name, value in values.items():
                mem.extra[name].value = value
            self.radio.set_memory(mem)
            mem = self.radio.get_memory(number)
            self.assertEqual(mem.name, 'TEST')
            for name, value in values.items():
                self.assertEqual(str(mem.extra[name].value), str(value))
        self.assertEqual(int(self.raw(0).tmode), 6)

    def test_copy_keeps_show_name_off(self):
        mem = self.radio.get_memory(0)
        mem.name = 'TEST'
        self.radio.set_memory(mem)
        mem = self.radio.get_memory(0)
        self.assertTrue(mem.extra['show_name'].value)
        mem.extra['show_name'].value = False
        self.copy_to(mem, 50)
        copy = self.radio.get_memory(50)
        self.assertEqual(copy.name, 'TEST')
        self.assertFalse(copy.extra['show_name'].value)
        # The same over a memory without a name, as for an undo
        copy.name = ''
        self.radio.set_memory(copy)
        self.assertEqual(int(self.radio._memobj.info[50].show_name), 0)
        self.copy_to(mem, 50)
        self.assertEqual(int(self.radio._memobj.info[50].show_name), 0)

    def test_new_name_is_shown(self):
        mem = self.radio.get_memory(0)
        mem.name = ''
        self.radio.set_memory(mem)
        self.assertEqual(int(self.radio._memobj.info[0].show_name), 0)
        mem = self.radio.get_memory(0)
        mem.name = 'TEST'
        self.radio.set_memory(mem)
        self.assertEqual(int(self.radio._memobj.info[0].show_name), 1)

    def test_special_numbers_locked(self):
        # The memory editor moves a memory by changing only its number.
        # extd_number would then still name the old channel.
        for name in self.radio.get_features().valid_special_chans:
            mem = self.radio.get_memory(name)
            self.assertEqual(mem.extd_number, name)
            with self.assertRaises(chirp_common.ImmutableValueError):
                mem.number = 199

    def test_unknown_values_kept(self):
        _mem = self.raw(0)
        _mem.step, _mem.duplex, _mem.tmode, _mem.power = 12, 7, 9, 5
        before = _mem.get_raw(asbytes=True)
        mem = self.radio.get_memory(0)
        self.radio.set_memory(mem)
        self.assertEqual(self.raw(0).get_raw(asbytes=True), before)
        mem.tmode = 'Tone'
        mem.duplex = '-'
        self.radio.set_memory(mem)
        self.assertEqual((int(_mem.duplex), int(_mem.tmode)), (1, 1))

    def test_home_cannot_be_deleted(self):
        mem = self.radio.get_memory('HOME')
        self.assertIn('empty', mem.immutable)
        self.assertRaises(errors.RadioError, self.radio.erase_memory, 'HOME')

    def pmg_count(self):
        return int(self.radio._memobj.pmg_count)

    def test_pmg_slots(self):
        # The test image uses 4 of the 5 PMG slots
        self.assertEqual(self.pmg_count(), 4)
        self.assertFalse(self.radio.get_memory('P4').empty)
        self.assertTrue(self.radio.get_memory('P5').empty)
        mem = self.radio.get_memory('P1')
        self.assertEqual(mem.extd_number, 'P1')

    def test_pmg_warns_about_name_and_skip(self):
        # Used and empty slots behave the same
        for name in ('P1', 'P5'):
            mem = self.radio.get_memory(0)
            mem.name = 'TEST'
            mem.skip = 'S'
            mem.number = self.radio.get_memory(name).number
            mem.extd_number = name
            msgs = self.radio.validate_memory(mem)
            self.assertEqual([type(m) for m in msgs],
                             [chirp_common.ValidationWarning])
            self.radio.check_set_memory_immutable_policy(
                self.radio.get_memory(name), mem)
            self.radio.set_memory(mem)
            mem = self.radio.get_memory(name)
            self.assertEqual((mem.name, mem.skip), ('', ''))
            self.assertEqual(self.radio.validate_memory(mem), [])

    def test_pmg_bad_count(self):
        self.radio._memobj.pmg_count = 255
        self.assertFalse(self.radio.get_memory('P5').empty)
        self.radio.erase_memory('P5')
        self.assertEqual(self.pmg_count(), 4)

    def test_pmg_count_unchanged_after_error(self):
        mem = chirp_common.Memory(self.radio.get_memory('P5').number)
        mem.extd_number = 'P5'
        mem.freq = 145500000
        mem.rtone = 60.0  # valid for CHIRP, but not a CTCSS tone
        self.assertRaises(ValueError, self.radio.set_memory, mem)
        self.assertEqual(self.pmg_count(), 4)

    def test_pmg_add_and_delete_last(self):
        mem = self.radio.get_memory('P1')
        mem.immutable = []
        mem.number = self.radio.get_memory('P5').number
        mem.extd_number = 'P5'
        mem.freq = 146000000
        self.radio.set_memory(mem)
        self.assertEqual(self.pmg_count(), 5)
        self.assertEqual(self.radio.get_memory('P5').freq, 146000000)

        mem = self.radio.get_memory('P5')
        mem.immutable = []
        mem.empty = True
        self.radio.set_memory(mem)
        self.assertEqual(self.pmg_count(), 4)
        self.assertTrue(self.radio.get_memory('P5').empty)

    def test_pmg_delete_middle_refused(self):
        mem = self.radio.get_memory('P2')
        mem.immutable = []
        mem.empty = True
        self.assertRaises(errors.RadioError, self.radio.set_memory, mem)
        self.assertEqual(self.pmg_count(), 4)

    def test_pmg_fill_out_of_order_refused(self):
        for name in ('P4', 'P3'):
            mem = self.radio.get_memory(name)
            mem.immutable = []
            mem.empty = True
            self.radio.set_memory(mem)
        self.assertEqual(self.pmg_count(), 2)
        mem = self.radio.get_memory('P1')
        mem.immutable = []
        mem.number = self.radio.get_memory('P4').number
        mem.extd_number = 'P4'
        msgs = self.radio.validate_memory(mem)
        self.assertTrue(any('P3' in str(m) for m in msgs))
        self.assertRaises(errors.RadioError, self.radio.set_memory, mem)
        self.assertEqual(self.pmg_count(), 2)


class TestFT3185Settings(unittest.TestCase):
    def setUp(self):
        self.radio = ft3185.FT3185Radio(IMAGE)

    def image(self):
        return self.radio.get_mmap().get_packed()

    def change(self, label, value):
        """Change one setting; return {address: new byte}"""
        before = self.image()
        settings = self.radio.get_settings()
        element, = [s for s in settings.walk() if s.get_shortname() == label]
        element.value = value
        self.radio.set_settings(settings)
        self.assertEqual(
            [str(s.value) for s in self.radio.get_settings().walk()
             if s.get_shortname() == label], [str(value)])
        return {i: new for i, (old, new) in
                enumerate(zip(before, self.image())) if old != new}

    def test_unchanged(self):
        before = self.image()
        self.radio.set_settings(self.radio.get_settings())
        self.assertEqual(self.image(), before)

    def test_unusual_values_kept(self):
        # Lists show an unknown value, booleans count any non-zero as on
        self.radio._memobj.settings.apo = 9
        self.radio._memobj.settings.bclo = 2
        self.radio._memobj.settings.pager_rx[0] = 0
        self.test_unchanged()
        self.change('APO', '1.0H')
        self.change('APO', 'OFF')

    def test_unknown_value_can_be_restored(self):
        self.radio._memobj.settings.apo = 9
        settings = self.radio.get_settings()
        element, = [s for s in settings.walk() if s.get_shortname() == 'APO']
        for value, raw in (('1.0H', 2), ('Unknown (9)', 9)):
            element.value = value
            self.radio.set_settings(settings)
            self.assertEqual(int(self.radio._memobj.settings.apo), raw)

    def test_addresses(self):
        self.radio._memobj.settings.pager_tx = [1, 1]
        self.assertEqual(self.change('AR MOD', 'OUTRNG'), {0xB1: 2})
        self.assertEqual(self.change('PAG.CDT tone 2', '254.1'), {0xC2: 50})
        self.assertEqual(self.change('PMG auto scan', 'Manual'), {0x1105: 0})

    def test_dtmf(self):
        for text, raw in (('123ABC*#', b'123ABC*#--------'),
                          ('0123456789ABCD*#', b'0123456789ABCD*#'),
                          ('', bytes(16))):
            self.change('DT MEM 10', text)
            self.assertEqual(self.image()[0x1B0:0x1C0], raw)

    def test_function_list(self):
        settings = self.radio.get_settings()
        for setting in settings['fkeys']:
            setting.value = '(none)'
        settings['fkeys']['fkey3'].value = 'TOT'
        self.radio.set_settings(settings)
        slots = [int(i) for i in self.radio._memobj.settings.fkey_slot]
        self.assertEqual(sum(slots), 3)
        self.assertEqual(slots[ft3185.MENU_NAMES.index('TOT')], 3)

        settings = self.radio.get_settings()
        settings['fkeys']['fkey4'].value = 'TOT'
        self.assertRaises(InvalidValueError, self.radio.set_settings,
                          settings)
        self.assertEqual(
            [int(i) for i in self.radio._memobj.settings.fkey_slot], slots)
