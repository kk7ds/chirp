# Copyright 2026
#
# CHIRP driver for the Kenwood TK-2402 (KPG-158D software, TK-x402 series).
# Protocol obtained by interoperability reverse engineering (serial traffic
# of KPG-158D under Wine) and checked against .dat files and a real radio.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

import logging
import random

from chirp import chirp_common, directory, memmap, errors, bitwise
from chirp.settings import RadioSettingGroup, RadioSetting
from chirp.settings import RadioSettingValueList

LOG = logging.getLogger(__name__)

HEADER = b"TK-2402 CHIRP\xff\xff\xff"      # 16 bytes, identifica la imagen
MEMSIZE = 0x2000

MEM_FORMAT = """
#seekto 0x12d0;   // 0x12c0 + 16 (cabecera de la imagen)
struct {
  u8 idx;            // ~numero de canal (canal 1 = 0xFE)
  u8 pad;
  // RX/TX: BCD little-endian (10 Hz), invertido bit a bit
  u8 rx[4];
  u8 tx[4];
  u8 unk10[2];       // 0xFD 0xFD
  // tono: uint16 LE invertido. CTCSS = 0.1 Hz, DCS = 0x2800|octal,
  // 0x8000 = DCS invertido, 0 = sin tono
  u8 rxtone[2];
  u8 txtone[2];
  u8 sigcode:3,      // 7 - opcion de senalizacion
     unk16:5;
  u8 unk17a:2,
     lowpower:1,     // 1 = potencia baja
     scan:1,         // 1 = incluido en exploracion
     unk17b:3,
     narrow:1;       // 1 = estrecho
  u8 unk18[2];
  u8 unk20[8];
  u8 unk28[4];
} memory[16];
"""

POWER_LEVELS = [chirp_common.PowerLevel("High", watts=5),
                chirp_common.PowerLevel("Low", watts=1)]
MODES = ["FM", "NFM"]
SIGNALING = ["None", "DTMF", "2-Tone 1", "2-Tone 2", "2-Tone 3", "Fleetsync"]
DTCS_CODES = chirp_common.DTCS_CODES

# Bloques que escribe el KPG-158D (direccion, longitud). El resto de la memoria
# (calibracion, etc.) no se toca nunca.
WRITE_BLOCKS = [(0x70, 16)] + \
    [(0x100 + 0x40 * i, 64) for i in range(4)] + [(0x200, 48)] + \
    [(0x3a0, 64), (0x3e0, 32), (0x450, 64)] + \
    [(a, 64) for a in range(0x4a0, 0x1fe0, 0x40)] + [(0x1fe0, 32)]

# Lecturas del KPG-158D: dos bloques de 32 al inicio y luego de 128 en 128.
READ_BLOCKS = [(0x3c0, 32), (0x3e0, 32)] + \
    [(a, 128) for a in range(0, MEMSIZE, 128)]


class _Link:
    """Capa de protocolo: clave por sesion, cabeceras y checksums."""

    def __init__(self, pipe):
        self.pipe = pipe
        self.key = 0

    # --- bajo nivel -----------------------------------------------------
    def _read(self, n):
        data = self.pipe.read(n)
        if len(data) != n:
            raise errors.RadioError("Timeout: la radio envio %i de %i bytes" %
                                    (len(data), n))
        return data

    def _hdr(self, addr, length):
        return bytes([((~(addr >> 8)) & 0xFF) ^ self.key,
                      ((~addr) & 0xFF) ^ self.key,
                      ((~length) & 0xFF) ^ self.key])

    @property
    def ack(self):
        return self.key ^ 0xF9

    def _expect_ack(self, what):
        got = self._read(1)
        if got[0] != self.ack:
            raise errors.RadioError("Sin ACK (%s): %02x" % (what, got[0]))

    # --- sesion ---------------------------------------------------------
    def start(self, seed=None):
        p = self.pipe
        p.baudrate = 9600
        p.bytesize = 8
        p.parity = "N"
        p.stopbits = 2
        try:
            p.dtr = True
            p.rts = False
        except Exception:
            pass
        p.reset_input_buffer()
        p.write(b"PROGRAM")
        if self._read(1) != b"\x16":
            raise errors.RadioError("La radio no entro en modo programacion")
        p.baudrate = 19200
        if self._read(1) != b"\x06":
            raise errors.RadioError("Sin respuesta tras PROGRAM")
        p.write(b"\x02")
        ident = self._read(40)
        if not ident.startswith(b"P2402"):
            raise errors.RadioError("Modelo incorrecto: %r" % ident[:16])
        self.ident = ident
        seed = random.randint(0, 0x7F) if seed is None else seed
        self.key = seed ^ 0x5D
        p.write(bytes([seed, 0x06]))
        if self._read(1) != b"\x06":
            raise errors.RadioError("Sin ACK de clave")
        p.write(bytes([seed ^ 0xF2]))
        self._read(10)
        p.write(bytes([self.ack]))
        self._expect_ack("inicio")

    def end(self):
        try:
            self.pipe.write(bytes([0xBA ^ self.key]))
            self._read(1)
        except Exception:
            # Best effort: do not hide the error that got us here
            pass

    # --- bloques --------------------------------------------------------
    def read_block(self, addr, length):
        self.pipe.write(bytes([0xAD ^ self.key]) + self._hdr(addr, length))
        resp = self._read(4 + length)
        if (resp[0] != (0xA8 ^ self.key) or
                resp[1:4] != self._hdr(addr, length)):
            raise errors.RadioError("Respuesta inesperada en %04x" % addr)
        self.pipe.write(bytes([self.ack]))
        self._expect_ack("lectura %04x" % addr)
        return bytes(b ^ self.key for b in resp[4:])

    def write_block(self, addr, data):
        length = len(data)
        enc = bytes(b ^ self.key for b in data)
        chk = ((sum(data) + length - 1) & 0xFF) ^ self.key
        self.pipe.write(bytes([0xA6 ^ self.key]) + self._hdr(addr, length) +
                        enc)
        self.pipe.write(bytes([chk]))
        self._expect_ack("escritura %04x" % addr)


def _status(radio, msg, cur, maxv):
    s = chirp_common.Status()
    s.msg, s.cur, s.max = msg, cur, maxv
    radio.status_fn(s)


def do_download(radio):
    link = _Link(radio.pipe)
    link.start()
    mem = bytearray(b"\xff" * MEMSIZE)
    try:
        for i, (addr, length) in enumerate(READ_BLOCKS):
            data = link.read_block(addr, length)
            mem[addr:addr + length] = data
            _status(radio, "Reading from radio", i, len(READ_BLOCKS))
    finally:
        link.end()
    return memmap.MemoryMapBytes(HEADER + bytes(mem))


def do_upload(radio):
    link = _Link(radio.pipe)
    link.start()
    mem = radio._mmap.get_byte_compatible()
    try:
        for i, (addr, length) in enumerate(WRITE_BLOCKS):
            link.write_block(addr, bytes(mem[16 + addr:16 + addr + length]))
            _status(radio, "Writing to radio", i, len(WRITE_BLOCKS))
    finally:
        link.end()


def _bcd_decode(raw):
    val = 0
    for b in reversed([(~int(x)) & 0xFF for x in raw]):
        if (b >> 4) > 9 or (b & 0xF) > 9:
            return None
        val = val * 100 + (b >> 4) * 10 + (b & 0xF)
    return val


def _bcd_encode(val):
    out = []
    for _ in range(4):
        out.append((((val // 10) % 10) << 4 | (val % 10)) ^ 0xFF)
        val //= 100
    return out


def _tone_decode(raw):
    v = (~(int(raw[0]) | int(raw[1]) << 8)) & 0xFFFF
    if v == 0xFFFF:
        return ("", None, None)
    if v & 0x2800 == 0x2800:
        code = int("%o" % (v & 0x1FF))
        return ("DTCS", code, "R" if v & 0x8000 else "N")
    return ("Tone", v / 10.0, None)


def _tone_encode(mode, val, pol):
    if mode == "Tone":
        v = int(round(val * 10))
    elif mode == "DTCS":
        v = 0x2800 | int("%i" % val, 8) | (0x8000 if pol == "R" else 0)
    else:
        v = 0xFFFF
    v = (~v) & 0xFFFF
    return [v & 0xFF, v >> 8]


@directory.register
class KenwoodTK2402(chirp_common.CloneModeRadio):
    """Kenwood TK-2402"""
    VENDOR = "Kenwood"
    MODEL = "TK-2402"
    BAUD_RATE = 9600
    NEEDS_COMPAT_SERIAL = False
    _memsize = MEMSIZE + 16

    def get_features(self):
        rf = chirp_common.RadioFeatures()
        rf.has_bank = False
        rf.has_name = False
        rf.has_tuning_step = False
        rf.valid_tuning_steps = [2.5, 5.0, 6.25, 10.0, 12.5, 25.0]
        rf.has_cross = True
        rf.has_rx_dtcs = True
        rf.has_settings = False
        rf.can_delete = False
        rf.can_odd_split = True
        rf.valid_tmodes = ["", "Tone", "TSQL", "DTCS", "Cross"]
        rf.valid_cross_modes = ["Tone->Tone", "DTCS->", "->DTCS", "Tone->DTCS",
                                "DTCS->Tone", "->Tone", "DTCS->DTCS"]
        rf.valid_modes = MODES
        rf.valid_power_levels = POWER_LEVELS
        rf.valid_skips = ["", "S"]
        rf.valid_duplexes = ["", "-", "+", "split"]
        rf.valid_bands = [(136000000, 174000000)]
        rf.valid_dtcs_codes = DTCS_CODES
        rf.memory_bounds = (1, 16)
        return rf

    def sync_in(self):
        try:
            self._mmap = do_download(self)
        except errors.RadioError:
            raise
        except Exception as e:
            raise errors.RadioError("Error al leer de la radio: %s" % e)
        self.process_mmap()

    def sync_out(self):
        try:
            do_upload(self)
        except errors.RadioError:
            raise
        except Exception as e:
            raise errors.RadioError("Error al escribir en la radio: %s" % e)

    def process_mmap(self):
        self._memobj = bitwise.parse(MEM_FORMAT, self._mmap)

    def load_mmap(self, filename):
        super().load_mmap(filename)
        self.process_mmap()

    def get_raw_memory(self, number):
        return repr(self._memobj.memory[number - 1])

    def get_memory(self, number):
        _mem = self._memobj.memory[number - 1]
        mem = chirp_common.Memory()
        mem.number = number

        rx = _bcd_decode(_mem.rx)
        tx = _bcd_decode(_mem.tx)
        if (~int(_mem.idx)) & 0xFF != number or not rx or tx is None:
            mem.empty = True
            return mem

        mem.immutable = ["empty"]   # los 16 canales son fijos
        chirp_common.split_to_offset(mem, rx * 10, tx * 10)

        rxt = _tone_decode(_mem.rxtone)
        txt = _tone_decode(_mem.txtone)
        chirp_common.split_tone_decode(mem, txt, rxt)

        mem.power = POWER_LEVELS[1 if _mem.lowpower else 0]
        mem.mode = MODES[1 if _mem.narrow else 0]
        mem.skip = "" if _mem.scan else "S"

        sig = 7 - int(_mem.sigcode)
        mem.extra = RadioSettingGroup("extra", "Extra")
        mem.extra.append(RadioSetting(
            "signaling", "Optional signaling",
            RadioSettingValueList(
                SIGNALING, current_index=sig if 0 <= sig < len(SIGNALING)
                else 0)))
        return mem

    def set_memory(self, mem):
        _mem = self._memobj.memory[mem.number - 1]
        if mem.empty:
            return   # los 16 canales son fijos; no se pueden borrar

        _mem.idx = (~mem.number) & 0xFF
        _mem.pad = 0
        _mem.unk10 = [0xFD, 0xFD]
        for i, b in enumerate(_bcd_encode(mem.freq // 10)):
            _mem.rx[i] = b
        if mem.duplex == "+":
            tx = mem.freq + mem.offset
        elif mem.duplex == "-":
            tx = mem.freq - mem.offset
        elif mem.duplex == "split":
            tx = mem.offset
        else:
            tx = mem.freq
        for i, b in enumerate(_bcd_encode(tx // 10)):
            _mem.tx[i] = b

        txt, rxt = chirp_common.split_tone_encode(mem)
        for i, b in enumerate(_tone_encode(*rxt)):
            _mem.rxtone[i] = b
        for i, b in enumerate(_tone_encode(*txt)):
            _mem.txtone[i] = b

        _mem.lowpower = 1 if mem.power == POWER_LEVELS[1] else 0
        _mem.narrow = 1 if mem.mode == "NFM" else 0
        _mem.scan = 0 if mem.skip == "S" else 1

        for setting in mem.extra:
            if setting.get_name() == "signaling":
                _mem.sigcode = 7 - SIGNALING.index(str(setting.value))
