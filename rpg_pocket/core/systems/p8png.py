"""Read the Lua code out of a PICO-8 ``.p8.png`` cart (to get its ``-- title`` line).

The cart's 32 KB ROM is hidden in the two low bits of every channel of the 160x205 picture (byte = b | g<<2 |
r<<4 | a<<6). Code lives at 0x4300..0x7FFF, either plain text, PICO-8's old ``:c:`` compression (0.1.x) or the
``pxa`` compression (0.2.0+, move-to-front + back-references). Formats documented on the PICO-8 wiki
(P8PNGFileFormat); this is a small, defensive decoder: anything odd gives None.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PIL import Image

CODE_START, CODE_END = 0x4300, 0x8000
_OLD_TABLE = "\n 0123456789abcdefghijklmnopqrstuvwxyz!#%(){}[]<>+=/*:;.,~_"
MAX_CODE = 0x10000


def rom_from_png(path: Path) -> bytes:
    with Image.open(path) as im:
        if im.size != (160, 205):
            raise ValueError("not a PICO-8 cart picture")
        px = im.convert("RGBA").tobytes()
    out = bytearray(len(px) // 4)
    for i in range(len(out)):
        r, g, b, a = px[4 * i:4 * i + 4]
        out[i] = (b & 3) | ((g & 3) << 2) | ((r & 3) << 4) | ((a & 3) << 6)
    return bytes(out)


def _decompress_old(data: bytes) -> str:
    length = (data[4] << 8) | data[5]
    out: list[str] = []
    i = 8
    while len(out) < length and i < len(data):
        b = data[i]
        i += 1
        if b == 0:
            if i >= len(data):
                break
            out.append(chr(data[i]))
            i += 1
        elif b <= 0x3B:
            out.append(_OLD_TABLE[b - 1])
        else:
            if i >= len(data):
                break
            nxt = data[i]
            i += 1
            offset = (b - 0x3C) * 16 + (nxt & 0xF)
            n = (nxt >> 4) + 2
            if offset <= 0 or offset > len(out):
                break
            for _ in range(n):
                out.append(out[-offset])
    return "".join(out[:length])


class _Bits:
    def __init__(self, data: bytes, pos: int) -> None:
        self.data, self.pos, self.bit = data, pos, 0

    def get(self) -> int:
        if self.pos >= len(self.data):
            raise ValueError("truncated")
        v = (self.data[self.pos] >> self.bit) & 1
        self.bit += 1
        if self.bit == 8:
            self.bit, self.pos = 0, self.pos + 1
        return v

    def bits(self, n: int) -> int:
        v = 0
        for k in range(n):
            v |= self.get() << k
        return v


def _decompress_pxa(data: bytes) -> str:
    length = (data[4] << 8) | data[5]
    if length > MAX_CODE:
        raise ValueError("bad length")
    br = _Bits(data, 8)
    mtf = list(range(256))
    out = bytearray()
    while len(out) < length:
        if br.get():                      # literal through the move-to-front list
            unary = 0
            while br.get():
                unary += 1
                if unary > 8:
                    raise ValueError("bad literal")
            index = br.bits(4 + unary) + (((1 << unary) - 1) << 4)
            if index >= 256:
                raise ValueError("bad index")
            ch = mtf.pop(index)
            mtf.insert(0, ch)
            out.append(ch)
        else:                             # back-reference, or a raw block
            if br.get():                  # 1 1 → 5 bits, 1 0 → 10 bits, 0 → 15 bits (zepto8 / FAKE-08)
                offset_bits = 5 if br.get() else 10
            else:
                offset_bits = 15
            offset = br.bits(offset_bits) + 1
            if offset_bits == 10 and offset == 1:
                while True:
                    ch = br.bits(8)
                    if ch == 0:
                        break
                    out.append(ch)
                continue
            n = 3
            while True:
                part = br.bits(3)
                n += part
                if part != 7:
                    break
            if offset > len(out):
                raise ValueError("bad offset")
            for _ in range(n):
                out.append(out[-offset])
    return out[:length].decode("latin-1")


def code_from_rom(rom: bytes) -> Optional[str]:
    data = rom[CODE_START:CODE_END]
    try:
        if data[:4] == b":c:\x00":
            return _decompress_old(data)
        if data[:4] == b"\x00pxa":
            return _decompress_pxa(data)
    except (ValueError, IndexError):
        return None
    text = data.split(b"\x00", 1)[0]
    return text.decode("latin-1") if text else None


def code_from_png(path: Path) -> Optional[str]:
    return code_from_rom(rom_from_png(path))


# ---------------------------------------------------------------------------------------- PICO-8 desktop exports
POD_NAME = "data.pod"
_CFIL = b"CFIL"


def carts_from_pod(data: bytes) -> list[tuple[str, bytes]]:
    """The carts of a PICO-8 desktop export (Windows / Mac / Linux / Raspberry Pi), from its ``data.pod``.

    The pod is a list of ``CFIL`` entries: the tag, 4 zero bytes, the size (u32 LE), a 64-byte name, then the
    data. The game's carts are stored as their plain 32 KB ROMs under their own names (``intoruins.p8``,
    ``intoruins_main.p8`` …); the player's own files sit beside them inside nested, compressed pods."""
    out: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    i = data.find(_CFIL)
    while i >= 0:
        if i + 76 <= len(data):
            size = int.from_bytes(data[i + 8:i + 12], "little")
            raw = data[i + 12:i + 76].split(b"\0", 1)[0]
            try:
                name = raw.decode("ascii")
            except UnicodeDecodeError:
                name = ""
            if (size == CODE_END and name.lower().endswith(".p8") and name.isprintable() and "/" not in name
                    and i + 76 + size <= len(data) and name.lower() not in seen):
                out.append((name, bytes(data[i + 76:i + 76 + size])))
                seen.add(name.lower())
                i = data.find(_CFIL, i + 76 + size)
                continue
        i = data.find(_CFIL, i + 4)
    return out


def carts_from_pod_file(path: Path, limit: int = 64 * 1024 * 1024) -> list[tuple[str, bytes]]:
    try:
        if path.stat().st_size > limit:
            return []
        return carts_from_pod(path.read_bytes())
    except OSError:
        return []
