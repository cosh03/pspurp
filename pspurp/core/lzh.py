"""Pure-Python LHA/LZH reader (header levels 0/1/2; methods -lh0-, -lh5-, -lh6-, -lh7-, -lhd-).

Used as a fallback when no 7-Zip binary is available. Never executes anything.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Callable, Iterator, Optional

METHODS = {b"-lh0-": 0, b"-lhd-": 0, b"-lh5-": 13, b"-lh6-": 15, b"-lh7-": 16}

_CRC_TABLE = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0xA001 if _c & 1 else _c >> 1
    _CRC_TABLE.append(_c)


def crc16(data: bytes, crc: int = 0) -> int:
    t = _CRC_TABLE
    for b in data:
        crc = t[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc


class LzhError(Exception):
    pass


@dataclass
class LzhMember:
    name: str            # posix-style relative path
    method: bytes
    packed_size: int
    size: int
    crc: int
    data_offset: int
    is_dir: bool


def _decode_name(raw: bytes) -> str:
    for enc in ("utf-8", "cp932", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")


def _split_path(raw: bytes) -> list[bytes]:
    raw = raw.replace(b"\xff", b"/").replace(b"\\", b"/")
    return [p for p in raw.split(b"/") if p]


def looks_like_lzh_header(buf: bytes, pos: int = 0) -> bool:
    m = buf[pos + 2:pos + 7]
    return len(m) == 5 and m in METHODS and buf[pos + 20:pos + 21] in (b"\x00", b"\x01", b"\x02")


def iter_members(f: BinaryIO, start: int = 0) -> Iterator[LzhMember]:
    f.seek(start)
    while True:
        pos = f.tell()
        head = f.read(22)
        if len(head) < 1 or head[0] == 0:
            return
        if len(head) < 22:
            raise LzhError("truncated LZH header")
        method = head[2:7]
        if method not in METHODS:
            raise LzhError(f"unsupported LZH method {method!r}")
        packed, size = struct.unpack("<II", head[7:15])
        level = head[20]
        dir_parts: list[bytes] = []
        name_parts: list[bytes] = []
        crc = 0
        if level in (0, 1):
            hsize = head[0]
            rest = f.read(hsize + 2 - 22)
            nlen = head[21]
            name_raw = rest[:nlen]
            crc = struct.unpack("<H", rest[nlen:nlen + 2])[0]
            name_parts = _split_path(name_raw)
            data_start = pos + hsize + 2
            if level == 1:
                next_size = struct.unpack("<H", rest[-2:])[0]
                ext_total = 0
                f.seek(data_start)
                while next_size:
                    blob = f.read(next_size)
                    ext_total += next_size
                    _apply_ext(blob, name_parts, dir_parts)
                    next_size = struct.unpack("<H", blob[-2:])[0]
                data_start += ext_total
                packed -= ext_total
        elif level == 2:
            total = struct.unpack("<H", head[0:2])[0]
            more = f.read(26 - 22)
            crc = struct.unpack("<H", head[21:22] + more[0:1])[0]
            next_size = struct.unpack("<H", more[2:4])[0]
            while next_size:
                blob = f.read(next_size)
                _apply_ext(blob, name_parts, dir_parts)
                next_size = struct.unpack("<H", blob[-2:])[0]
            data_start = pos + total
        else:
            raise LzhError(f"unsupported LZH header level {level}")
        parts = dir_parts + name_parts
        name = "/".join(_decode_name(p) for p in parts)
        yield LzhMember(name, method, packed, size, crc, data_start, method == b"-lhd-")
        f.seek(data_start + packed)


def _apply_ext(blob: bytes, name_parts: list[bytes], dir_parts: list[bytes]) -> None:
    if not blob:
        return
    typ, data = blob[0], blob[1:-2]
    if typ == 0x01:
        name_parts[:] = _split_path(data)
    elif typ == 0x02:
        dir_parts[:] = _split_path(data)


class _Bits:
    __slots__ = ("data", "pos", "buf", "cnt")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        self.buf = 0
        self.cnt = 0

    def peek(self, n: int) -> int:
        while self.cnt < n:
            b = self.data[self.pos] if self.pos < len(self.data) else 0
            self.pos += 1
            self.buf = ((self.buf << 8) | b) & 0xFFFFFFFFFFFF
            self.cnt += 8
        return (self.buf >> (self.cnt - n)) & ((1 << n) - 1)

    def skip(self, n: int) -> None:
        if n:
            self.peek(n)
            self.cnt -= n

    def get(self, n: int) -> int:
        if n == 0:
            return 0
        v = self.peek(n)
        self.cnt -= n
        return v


class _Table:
    """Canonical Huffman decode table (lookup by peeking ``maxlen`` bits)."""

    def __init__(self, lengths: list[int], single: Optional[int] = None) -> None:
        if single is not None:
            self.maxlen = 0
            self.single = single
            return
        self.single = None
        maxlen = max(lengths) if lengths else 0
        if maxlen == 0:
            self.maxlen = 0
            self.single = 0
            return
        self.maxlen = maxlen
        table = [(0, 1)] * (1 << maxlen)
        code = 0
        for ln in range(1, maxlen + 1):
            for sym, l in enumerate(lengths):
                if l == ln:
                    span = 1 << (maxlen - ln)
                    start = code << (maxlen - ln)
                    if start + span > len(table):
                        raise LzhError("bad Huffman table")
                    table[start:start + span] = [(sym, ln)] * span
                    code += 1
            code <<= 1
        self.table = table

    def decode(self, bits: _Bits) -> int:
        if self.single is not None:
            return self.single
        sym, ln = self.table[bits.peek(self.maxlen)]
        bits.skip(ln)
        return sym


NC, NT, TBIT, CBIT = 510, 19, 5, 9


def _read_pt(bits: _Bits, nn: int, nbit: int, special: int) -> _Table:
    n = bits.get(nbit)
    if n == 0:
        return _Table([], single=bits.get(nbit))
    lens = [0] * nn
    i = 0
    while i < min(n, nn):
        c = bits.peek(3)
        if c == 7:
            bits.skip(3)
            while bits.get(1):
                c += 1
        else:
            bits.skip(3)
        lens[i] = c
        i += 1
        if i == special:
            z = bits.get(2)
            i += z
    return _Table(lens)


def _read_c(bits: _Bits, pt: _Table) -> _Table:
    n = bits.get(CBIT)
    if n == 0:
        return _Table([], single=bits.get(CBIT))
    lens = [0] * NC
    i = 0
    while i < min(n, NC):
        c = pt.decode(bits)
        if c <= 2:
            if c == 0:
                cnt = 1
            elif c == 1:
                cnt = bits.get(4) + 3
            else:
                cnt = bits.get(CBIT) + 20
            i += cnt
        else:
            lens[i] = c - 2
            i += 1
    return _Table(lens)


def decompress_lh(data: bytes, size: int, dicbit: int) -> bytes:
    np_ = dicbit + 1
    pbit = 4 if dicbit == 13 else 5
    bits = _Bits(data)
    out = bytearray()
    while len(out) < size:
        blocksize = bits.get(16)
        pt = _read_pt(bits, NT, TBIT, 3)
        ct = _read_c(bits, pt)
        pt = _read_pt(bits, np_, pbit, -1)
        for _ in range(blocksize):
            if len(out) >= size:
                break
            c = ct.decode(bits)
            if c < 256:
                out.append(c)
                continue
            length = c - 253
            j = pt.decode(bits)
            if j:
                j = (1 << (j - 1)) + bits.get(j - 1)
            dist = j + 1
            if dist > len(out):
                raise LzhError("corrupt LZH data")
            if dist >= length:
                start = len(out) - dist
                out += out[start:start + length]
            else:
                chunk = bytes(out[-dist:])
                out += (chunk * (length // dist + 1))[:length]
    return bytes(out[:size])


def safe_member_path(dest: Path, name: str) -> Optional[Path]:
    parts = [p for p in PurePosixPath(name).parts if p not in ("", ".", "..", "/")]
    parts = [p.replace(":", "_") for p in parts]
    if not parts:
        return None
    return dest.joinpath(*parts)


def extract(path: Path, dest: Path, start: int = 0,
            on_member: Optional[Callable[[int, int, str], None]] = None) -> int:
    """Extract an LZH archive (optionally starting at byte ``start``, e.g. inside an .exe)."""
    dest = Path(dest)
    count = 0
    with open(path, "rb") as f:
        members = list(iter_members(f, start))
        for idx, m in enumerate(members):
            if on_member:
                on_member(idx, len(members), m.name)
            target = safe_member_path(dest, m.name)
            if target is None:
                continue
            if m.is_dir:
                target.mkdir(parents=True, exist_ok=True)
                continue
            f.seek(m.data_offset)
            packed = f.read(m.packed_size)
            dicbit = METHODS[m.method]
            data = packed if dicbit == 0 else decompress_lh(packed, m.size, dicbit)
            if len(data) != m.size:
                raise LzhError(f"size mismatch for {m.name}")
            if crc16(data) != m.crc:
                raise LzhError(f"CRC mismatch for {m.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            count += 1
    return count


def write_stored(path: Path, files: dict[str, bytes]) -> None:
    """Write a tiny level-0 ``-lh0-`` (stored) archive. For tests and fixtures."""
    with open(path, "wb") as f:
        for name, data in files.items():
            nb = name.replace("/", "\\").encode("cp932")
            body = b"-lh0-" + struct.pack("<IIIBB", len(data), len(data), 0, 0x20, 0) + bytes([len(nb)]) + nb
            body += struct.pack("<H", crc16(data))
            hsize = len(body)
            checksum = sum(body) & 0xFF
            f.write(bytes([hsize, checksum]) + body + data)
        f.write(b"\x00")
