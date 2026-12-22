import os
import unittest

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
    """Address and length of the radio's transfer units, from recordings
    of the radio: (first address, number of blocks, block size)"""
    plan = []
    for addr, count, size in (
            (0x0000, 1, 16), (0x0030, 7, 32), (0x0110, 1, 16),
            (0x0120, 5, 32), (0x01C0, 2, 16), (0x01E0, 7, 32),
            (0x02C0, 1, 5), (0x02C5, 111, 32), (0x10A5, 1, 16),
            (0x10B5, 3, 32), (0x1115, 1, 7), (0x111C, 1, 16),
            (0x112C, 55, 32), (0x180C, 1, 24), (0x1824, 5, 32),
            (0x18C4, 1, 16)):
        plan += [(addr + i * size, size) for i in range(count)]
    assert plan[-1][0] + plan[-1][1] == ft3185.MEMSIZE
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
        self.assertEqual(ft3185.BLOCKS, blocks())
        self.assertEqual(len(ft3185.BLOCKS), 203)
        self.assertEqual(sum(size for _, size in ft3185.BLOCKS), 6324)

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

    def test_download_missing_block(self):
        pipe = FakeRadio([START] + self.frames(skip=(0x0030,)) +
                         [END, b''])
        self.assertRaises(errors.RadioError, ft3185._download,
                          self.radio(pipe))
        # start ACK + block 0
        self.assertEqual(len(pipe.acks()), 2)

    def test_download_other_block(self):
        frame = bytes([0x54, 35, 0x18, 0xD0]) + bytes(32)
        pipe = FakeRadio([START, frame + ck(frame), b''])
        self.assertRaises(errors.RadioError, ft3185._download,
                          self.radio(pipe))
        self.assertEqual(len(pipe.acks()), 1)

    def test_download_short_frame(self):
        pipe = FakeRadio([START, self.frames()[0][:-3], b''])
        with self.assertRaises(errors.RadioError) as ctx:
            ft3185._download(self.radio(pipe))
        self.assertIn('Short frame', str(ctx.exception))
        self.assertEqual(len(pipe.acks()), 1)

    def test_no_response(self):
        for transfer in (ft3185._download, ft3185._upload):
            pipe = FakeRadio([b''])
            r = self.radio(pipe)
            r._mmap = memmap.MemoryMapBytes(self.image)
            self.assertRaises(errors.RadioNoResponse, transfer, r)
            self.assertEqual(pipe.written, [])

    def test_other_data_is_not_a_start(self):
        for data in (b'\x00', b'\x00\x00\x00\x00', END, b'\x53' + START):
            pipe = FakeRadio([data])
            with self.assertRaises(errors.RadioError) as ctx:
                ft3185._download(self.radio(pipe))
            self.assertNotIsInstance(ctx.exception, errors.RadioNoResponse)
            self.assertEqual(pipe.written, [])

    def test_radio_stops_halfway(self):
        pipe = FakeRadio([START] + self.frames()[:10] + [b''])
        with self.assertRaises(errors.RadioError) as ctx:
            ft3185._download(self.radio(pipe))
        self.assertIn('stopped responding', str(ctx.exception))

    def test_download_end_early(self):
        pipe = FakeRadio([START] + self.frames()[:10] + [END, b''])
        with self.assertRaises(errors.RadioError) as ctx:
            ft3185._download(self.radio(pipe))
        self.assertIn('too early', str(ctx.exception))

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

    def test_upload_other_request(self):
        # Outside the image, the calibration data, another size, a repeat
        for other in ((0x18D0, 32), (0x0020, 16), (0x0030, 16), (0, 16)):
            pipe = UploadRadio([(0, 16), other])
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

    def test_roundtrip(self):
        before = self.radio.get_mmap().get_packed()
        for number in self.all_numbers():
            self.radio.set_memory(self.radio.get_memory(number))
        after = self.radio.get_mmap().get_packed()
        diff = [i for i in range(len(before)) if before[i] != after[i]]
        # L0 to U1 have no name, but the bit to show it: the radio would
        # show an empty name, so the bit is cleared. Memory 8 is TSQL-R
        # with another TX tone, which CHIRP has no mode for: its TX tone
        # (byte 13) follows the RX tone.
        self.assertEqual(diff, [0x2A8, 0x2A9, 0x2AA, 0x2AB,
                                0x2C5 + 8 * 16 + 13])

    def test_different_codes_are_cross(self):
        mem = self.radio.get_memory(7)
        self.assertEqual((mem.tmode, mem.cross_mode, mem.dtcs, mem.rx_dtcs),
                         ('Cross', 'DTCS->DTCS', 125, 143))
        mem.tmode = 'DTCS'
        mem.dtcs = 754
        self.radio.set_memory(mem)
        _mem = self.raw(7)
        code = chirp_common.DTCS_CODES.index(754)
        self.assertEqual(int(_mem.tx_dcs), code)
        self.assertEqual(int(_mem.rx_dcs), code)
        mem = self.radio.get_memory(7)
        self.assertEqual((mem.tmode, mem.dtcs), ('DTCS', 754))

    def test_cross_modes(self):
        values = {'rtone': 100.0, 'ctone': 123.0, 'dtcs': 754,
                  'rx_dtcs': 125}
        used = {'Tone->Tone': (2, ('rtone', 'ctone')),
                'DTCS->DTCS': (3, ('dtcs', 'rx_dtcs')),
                'DTCS->': (6, ('dtcs',)),
                'Tone->DTCS': (7, ('rtone', 'rx_dtcs')),
                'DTCS->Tone': (8, ('dtcs', 'ctone'))}
        rf = self.radio.get_features()
        self.assertEqual(sorted(rf.valid_cross_modes), sorted(used))
        # The radio's STEP menu has no 9 kHz
        self.assertNotIn(9.0, rf.valid_tuning_steps)
        for cross_mode, (nibble, fields) in used.items():
            mem = self.radio.get_memory(0)
            mem.tmode = 'Cross'
            mem.cross_mode = cross_mode
            for field, value in values.items():
                setattr(mem, field, value)
            self.assertEqual(self.radio.validate_memory(mem), [])
            self.radio.set_memory(mem)
            self.assertEqual(int(self.raw(0).tmode), nibble)
            mem = self.radio.get_memory(0)
            self.assertEqual((mem.tmode, mem.cross_mode),
                             ('Cross', cross_mode))
            for field in fields:
                self.assertEqual(getattr(mem, field), values[field])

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

    def test_tsql_r_sets_both(self):
        mem = self.radio.get_memory(8)
        self.assertEqual((mem.tmode, mem.ctone), ('TSQL-R', 131.8))
        self.radio.set_memory(mem)
        _mem = self.raw(8)
        tone = chirp_common.TONES.index(131.8)
        self.assertEqual((int(_mem.tx_tone), int(_mem.rx_tone)), (tone, tone))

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

    def test_copy_keeps_the_record(self):
        for number in (0, 2, 4, 7):
            before = self.raw(number).get_raw()
            mem = self.radio.get_memory(number)
            for target in (50, 'L9'):
                self.assertEqual(self.copy_to(mem, target).get_raw(), before)
            self.radio.erase_memory(number)
            self.assertTrue(self.radio.get_memory(number).empty)
            self.radio.set_memory(mem)
            self.assertEqual(self.raw(number).get_raw(), before)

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
        values = {'tmode': True, 'auto_step': False,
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
        self.assertEqual(int(self.raw(0).tmode), 5)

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

    def test_other_radio_memory_gets_defaults(self):
        self.radio._memobj.info[0].priority = 1
        self.radio._memobj.info[0].show_name = 0
        self.raw(0).bell = 3
        mem = chirp_common.Memory(0)
        mem.freq = 145500000
        mem.name = 'TEST'
        self.radio.set_memory(mem)
        info = self.radio._memobj.info[0]
        self.assertEqual((int(info.priority), int(info.show_name)), (0, 1))
        self.assertEqual(self.raw(0).get_raw()[:4], bytes.fromhex('20000020'))
        self.assertEqual(self.radio._memobj.names[0].get_raw(),
                         b'TEST' + b'\xff' * 4)

    def test_no_name_shows_the_frequency(self):
        # The radio shows an empty name if the bit is set without a name
        for mem in (chirp_common.Memory(50), self.radio.get_memory(0)):
            mem.number = 50
            mem.freq = 145500000
            mem.name = ''
            self.radio.set_memory(mem)
            self.assertEqual(int(self.radio._memobj.info[50].show_name), 0)
            mem = self.radio.get_memory(50)
            mem.name = 'TEST'
            self.radio.set_memory(mem)
            self.assertEqual(int(self.radio._memobj.info[50].show_name), 1)

    def test_special_numbers_locked(self):
        # The memory editor moves a memory by changing only its number.
        # extd_number would then still name the old channel.
        for name in self.radio.get_features().valid_special_chans:
            mem = self.radio.get_memory(name)
            self.assertEqual(mem.extd_number, name)
            with self.assertRaises(chirp_common.ImmutableValueError):
                mem.number = 199

    def test_unknown_values_replaced(self):
        _mem = self.raw(0)
        _mem.step, _mem.duplex, _mem.tmode, _mem.power = 12, 7, 9, 5
        _mem.bell = 6
        mem = self.radio.get_memory(0)
        self.assertEqual((mem.tuning_step, mem.duplex, mem.tmode),
                         (5.0, '', ''))
        self.radio.set_memory(mem)
        self.assertEqual(
            [int(i) for i in (_mem.step, _mem.duplex, _mem.tmode,
                              _mem.power, _mem.bell)], [0, 0, 0, 2, 0])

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

    def test_pmg_name_and_skip_fixed(self):
        # Used and empty slots behave the same
        for name in ('P1', 'P5'):
            existing = self.radio.get_memory(name)
            self.assertIn('name', existing.immutable)
            self.assertIn('skip', existing.immutable)
            self.assertEqual((existing.name, existing.skip), ('', ''))
            mem = self.radio.get_memory(0)
            mem.name = 'TEST'
            mem.number = existing.number
            mem.extd_number = name
            self.assertRaises(
                chirp_common.ImmutableValueError,
                self.radio.check_set_memory_immutable_policy, existing, mem)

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
        self.assertRaises(errors.RadioError, self.radio.set_memory, mem)
        self.assertEqual(self.pmg_count(), 2)

    def test_pmg_slots_locked_by_order(self):
        # 4 of 5 used: P4 is the last one, P5 the next free one
        def locked(name):
            return self.radio.get_memory(name).immutable

        self.assertIn('empty', locked('P1'))
        self.assertIn('empty', locked('P3'))
        self.assertNotIn('empty', locked('P4'))
        self.assertNotIn('freq', locked('P5'))
        self.radio.erase_memory('P4')
        self.radio.erase_memory('P3')
        self.assertIn('empty', locked('P1'))
        self.assertNotIn('empty', locked('P2'))
        self.assertNotIn('freq', locked('P3'))
        for name in ('P4', 'P5'):
            existing = self.radio.get_memory(name)
            self.assertTrue(existing.empty)
            self.assertIn('empty', existing.immutable)
            self.assertIn('freq', existing.immutable)
            mem = self.radio.get_memory('P1')
            mem.immutable = []
            mem.number = existing.number
            mem.extd_number = name
            self.assertRaises(
                chirp_common.ImmutableValueError,
                self.radio.check_set_memory_immutable_policy, existing, mem)

    def test_same_extra_settings_everywhere(self):
        names = None
        for number in (0, 'L0', 'HOME', 'P1'):
            extra = self.radio.get_memory(number).extra
            if names is None:
                names = [s.get_name() for s in extra]
            self.assertEqual([s.get_name() for s in extra], names)
            for name in ('priority', 'show_name'):
                self.assertEqual(extra[name].value.get_mutable(),
                                 number != 'P1')
        extra = self.radio.get_memory('P1').extra
        self.assertFalse(extra['priority'].value)
        self.assertFalse(extra['show_name'].value)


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

    def test_unusual_values(self):
        # A number that is not in the list stays until the user picks one;
        # any non-zero is on
        self.radio._memobj.settings.apo = 9
        self.radio._memobj.settings.bclo = 2
        settings = self.radio.get_settings()
        self.assertTrue(settings['basic']['settings_bclo'].value)
        self.radio.set_settings(settings)
        self.assertEqual(int(self.radio._memobj.settings.apo), 9)
        self.assertEqual(self.change('APO', '1.0H'), {0xB0: 2})

    def test_addresses(self):
        self.radio._memobj.settings.pager_tx = [1, 1]
        self.assertEqual(self.change('AR MOD', 'OUTRNG'), {0xB1: 2})
        self.assertEqual(self.change('PAG.CDT tone 2', '50 (254.1)'),
                         {0xC2: 50})
        self.assertEqual(self.change('PMG auto scan', 'Manual'), {0x1105: 0})

    def test_dtmf(self):
        for text, raw in (('123ABC*#', b'123ABC*#--------'),
                          ('0123456789ABCD*#', b'0123456789ABCD*#'),
                          ('', bytes(16))):
            self.change('DT MEM 9', text)
            self.assertEqual(self.image()[0x1A0:0x1B0], raw)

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
