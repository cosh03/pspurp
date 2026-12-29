"""GameMaker's data.win (an IFF "FORM"): what PSPURP reads and writes of it, without any GameMaker tool.

Every offset in the file is absolute. So chunks keep their place; only what lies behind TXTR (always AUDO) may move, its
pointers are written anew. All numbers in the file are untrusted: every read is checked against the file's length."""
from __future__ import annotations

import struct
from bisect import bisect_right
from dataclasses import dataclass
from typing import Iterator, Optional

from .detect import GAMEMAKER_NATIVE, engine_message
from .errors import UnsupportedGameError

NEWEST_WAD = 17        # bytecode version the player knows
OLDEST_WAD = 8
MAX_CHUNKS = 200       # Studio writes about 30
MAX_THINGS = 1 << 18   # of one kind (sprites, rooms, pieces of a texture page...)
ITEM = struct.Struct("<10Hh")       # TPAG: where on the page (x, y, w, h), where in the picture (x, y, w, h), its size, page
ENGINE = "GameMaker"
NATIVE = engine_message(GAMEMAKER_NATIVE)
BROKEN = engine_message(ENGINE)
OUTSIDE_PAGES = "This game keeps its pictures in separate files, which PSPURP cannot read yet."


class WadError(UnsupportedGameError):
    def __init__(self, text: str = BROKEN):
        super().__init__(text, GAMEMAKER_NATIVE if text == NATIVE else ENGINE)


@dataclass
class Item:
    at: int            # its place in the file
    x: int
    y: int
    w: int
    h: int
    to_x: int
    to_y: int
    to_w: int
    to_h: int
    full_w: int
    full_h: int
    page: int


class Wad:
    def __init__(self, data):
        self.data = data
        if len(data) < 16 or bytes(data[:4]) != b"FORM":
            raise WadError()
        self.chunks: dict[bytes, tuple[int, int]] = {}      # name -> first byte behind its header, length
        self.order: list[bytes] = []
        at, end = 8, min(len(data), 8 + self.u32(4))
        while at + 8 <= end:
            name, length = bytes(data[at:at + 4]), self.u32(at + 4)
            if not name.isalnum() or length > end - at - 8 or len(self.order) == MAX_CHUNKS:
                raise WadError()
            self.chunks[name] = (at + 8, length)
            self.order.append(name)
            at += 8 + length
        if b"GEN8" not in self.chunks or self.chunks[b"GEN8"][1] < 68:
            raise WadError()

    def u32(self, at: int) -> int:
        if at < 0 or at + 4 > len(self.data):
            raise WadError()
        return struct.unpack_from("<I", self.data, at)[0]

    def u16(self, at: int) -> int:
        return self.u32(at) & 0xFFFF if at + 4 <= len(self.data) else self.u32(at - 2) >> 16

    def text(self, at: int) -> str:
        """A string pointer's string (the length stands before the characters)."""
        if at < 4 or at >= len(self.data):
            return ""
        length = self.u32(at - 4)
        return bytes(self.data[at:at + length]).decode("utf-8", "replace") if length < 1 << 16 else ""

    def start(self, chunk: bytes) -> int:
        return self.chunks.get(chunk, (0, 0))[0]

    def length(self, chunk: bytes) -> int:
        return self.chunks.get(chunk, (0, 0))[1]

    def pointers(self, chunk: bytes) -> list[int]:
        start, length = self.chunks.get(chunk, (0, 0))
        return self.table(start, start + length) if length >= 4 else []

    def table(self, at: int, end: int) -> list[int]:
        count = self.u32(at)
        if count > (end - at - 4) // 4 or count > MAX_THINGS:
            raise WadError()
        return list(struct.unpack_from(f"<{count}I", self.data, at + 4))

    # ---- what kind of game -----------------------------------------------------------------------
    @property
    def wad(self) -> int:
        return self.data[self.start(b"GEN8") + 1]

    @property
    def version(self) -> tuple[int, ...]:
        return tuple(self.u32(self.start(b"GEN8") + n) for n in (44, 48, 52, 56))

    @property
    def window(self) -> tuple[int, int]:
        return self.u32(self.start(b"GEN8") + 60), self.u32(self.start(b"GEN8") + 64)

    def check(self) -> None:
        """Raises with one plain sentence when the player could not run it."""
        if not OLDEST_WAD <= self.wad <= NEWEST_WAD:
            raise WadError(f"This game was made with a GameMaker version PSPURP's player does not know (data format {self.wad}).")
        if self.length(b"CODE") < 4 or not self.u32(self.start(b"CODE")):
            raise WadError(NATIVE)
        if b"TPAG" not in self.chunks or b"TXTR" not in self.chunks:
            raise WadError()


    def views(self) -> Iterator[tuple[int, int]]:
        """What of each room is on the screen: its views, or the whole room."""
        seen, total = [], 0
        for at in self.pointers(b"ROOM"):
            if not at:
                continue
            total += len(seen)
            if total > MAX_THINGS:
                raise WadError()
            size = self.u32(at + 8), self.u32(at + 12)
            seen = []
            views = self.u32(at + 44)
            if self.u32(at + 36) & 1 and self.start(b"ROOM") < views < len(self.data) - 4 and self.u32(views) <= 16:
                for v in self.table(views, len(self.data)):
                    if v and self.u32(v) == 1:
                        seen.append((self.u32(v + 12), self.u32(v + 16)))
            yield from (seen or [size])

    # ---- pictures --------------------------------------------------------------------------------
    def items(self) -> list[Item]:
        start, length = self.chunks[b"TPAG"]
        out = []
        for at in self.pointers(b"TPAG"):
            if not at:
                continue
            if not start <= at <= start + length - ITEM.size:
                raise WadError()
            out.append(Item(at, *ITEM.unpack_from(self.data, at)))
        return out

    def page_blobs(self) -> list[Optional[tuple[int, int]]]:
        """Place and longest possible length of every texture page's picture, None: not in this file."""
        start, length = self.chunks[b"TXTR"]
        end, pointers = start + length, self.pointers(b"TXTR")
        found = []
        for p in pointers:
            place = None
            for at in range(p, min(p + 32, end - 3), 4) if p else ():
                word = self.u32(at)
                if start < word < end - 4 and bytes(self.data[word:word + 4]) in (b"\x89PNG", b"fioq", b"2zoq"):
                    place = word
                    break
            found.append(place)
        ends = sorted({*(f for f in found if f is not None), end})
        return [None if f is None else (f, ends[bisect_right(ends, f)] - f) for f in found]

    def fonts(self) -> set[int]:
        """The places of the Items that are letters: small print does not stand being kept smaller."""
        return {self.u32(p + 28) for p in self.pointers(b"FONT") if p}


def rebuilt(wad: Wad, edits: dict[int, bytes], pages: list[tuple[int, int]]) -> list:
    """The file with `edits` (place -> bytes, all before TXTR) and a texture table of `pages` (width, height) without any
    pictures, as parts to write one after the other."""
    head = bytearray(wad.data[:wad.start(b"TXTR")])
    for at, new in edits.items():
        if at + len(new) > len(head):
            raise WadError()
        head[at:at + len(new)] = new
    old = [p for p in wad.pointers(b"TXTR") if p]
    entry = old[1] - old[0] if len(old) > 1 else 12     # its length tells the player the GameMaker version
    if entry not in (8, 12, 16, 28):
        entry = 12
    start = wad.start(b"TXTR")
    first = start + 4 + 4 * len(pages)
    table = struct.pack(f"<I{len(pages)}I", len(pages), *(first + entry * i for i in range(len(pages))))
    for w, h in pages:
        table += struct.pack("<7I", 0, 0, 0, w, h, 0, 0) if entry == 28 else bytes(entry)
    behind = wad.order[wad.order.index(b"TXTR") + 1:]
    end = start + wad.length(b"TXTR")
    rest = memoryview(wad.data)
    if len(table) > wad.length(b"TXTR"):
        raise WadError()
    if behind not in ([], [b"AUDO"]):       # something PSPURP does not know lies behind: everything keeps its place
        return [bytes(head), table, bytes(end - start - len(table)), rest[end:]]
    table += bytes(-(start + len(table) - end) % 128)       # what follows moves by whole 128 bytes: its alignment stays
    moved = start + len(table) - end
    parts = [bytes(head), table]
    if behind:
        sounds = wad.pointers(b"AUDO")
        begin, length = wad.chunks[b"AUDO"]
        parts.append(struct.pack(f"<4s{2 + len(sounds)}I", b"AUDO", length, len(sounds), *(p + moved if p else 0 for p in sounds)))
        parts.append(rest[begin + 4 + 4 * len(sounds):begin + length])
    struct.pack_into("<I", head, 4, sum(map(len, parts)) - 8)
    struct.pack_into("<I", head, start - 4, len(table))
    parts[0] = bytes(head)
    return parts
