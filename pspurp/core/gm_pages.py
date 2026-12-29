"""Texture pages for our GameMaker player: a data.win's pictures, cut out of its pages (2048 x 2048 and more, PNG or
GameMaker's own QOI) and laid on pages of at most 512 x 512 with 256 colours, which is what the PSP draws from.

pages.t8 "MT83" (little endian; read by metro_ge_open_t8 and gm_large.h of the player):
  4s magic, u32 pages, u32 length of the data.win it belongs to, u32 large pictures, u32 pieces
  pages x (u32 width, height, 0, packed length, offset) · pictures x (u32 first piece, count)
  pieces x (u16 page, u, v, w, h, x, y, shown w, shown h, 0) · pages: 256 colours RGBA, then swizzled bytes, one zlib
  stream each. "MT82", which PSPURP wrote before, is the same with pages that are not packed (packed length 0).
A large picture is wider or higher than a page, or kept in half or a quarter of its size. Its number as a "page" follows
those of the real pages; the game's draws go on counting in original pixels."""
from __future__ import annotations

import bz2
import io
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import numpy as np
from PIL import Image

from ..third_party.gamemaker_tools.gm_exe.stream import Budget, FormatError, inflate
from .gm_wad import OUTSIDE_PAGES, Item, Wad, WadError

SIDE = 512
COLOURS = 256
OPEN_PAGES = 24             # pages that still take pictures; older ones are closed, so what belongs together stays together
RICH = 4096                 # colours a page of many-coloured pictures collects before they are reduced to 256
SMALL = 96                  # up to this many colours a picture counts as drawn by hand: never changed
SHRINK_FROM = 256           # only pictures with a longer side are kept smaller
MAX_PAGE_PIXELS = 8192 * 8192       # GameMaker's own largest page
MAX_ALL_PIXELS = 1 << 32            # of all pages read (64 of the largest)
MAX_PACKED = 1 << 29                # bytes of all pages written; they are kept until the end
MAX_PAGES = 0x3FFF          # the player's number for pictures made at run time begins behind it
MAX_PIECES = 1 << 16        # of large pictures; the player reads no file with more (gm_large.c)
LONG_LIST = 1 << 18
PAGE_TOO_LARGE = "This game's texture pages are larger than 8192 x 8192 pixels, more than PSPURP can prepare for the PSP."
TOO_MANY = "This game has more pictures than PSPURP can prepare for the PSP."
HEADER, LARGE_HEADER, PAGE = struct.Struct("<4sII"), struct.Struct("<II"), struct.Struct("<5I")
PICTURE, PIECE = struct.Struct("<II"), struct.Struct("<10H")


Check = Callable[[], None]


def _go_on() -> None:
    pass


# ---- reading a page -----------------------------------------------------------------------------------------------
def decode_blob(blob: bytes, check: Check = _go_on) -> np.ndarray:
    """A page's picture as H x W x 4 bytes (RGBA)."""
    magic = bytes(blob[:4])
    if magic == b"2zoq":
        for skip in (12, 8):                            # GameMaker 2022.5 put the unpacked length before the data
            if bytes(blob[skip:skip + 3]) == b"BZh":
                return decode_qoi(_unpacked(blob[skip:], check), check)
        raise WadError()
    if magic == b"fioq":
        return decode_qoi(bytes(blob), check)
    try:
        with Image.open(io.BytesIO(blob), formats=["PNG"]) as im:
            _page_size(im.width, im.height)
            im.load()
            check()
            out = np.empty((im.height, im.width, 4), np.uint8)
            for y in range(0, im.height, SIDE):         # in strips: the whole of it is there twice, not four times
                out[y:y + SIDE] = np.asarray(im.crop((0, y, im.width, min(y + SIDE, im.height))).convert("RGBA"))
            return out
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        raise WadError() from e


def _page_size(width: int, height: int) -> int:
    if not width or not height:
        raise WadError()
    if width * height > MAX_PAGE_PIXELS:
        raise WadError(PAGE_TOO_LARGE)
    return width * height


def _unpacked(packed: bytes, check: Check) -> bytes:
    """A bzip2 stream with a QOI picture in it: its first bytes say how long it can be at most."""
    try:
        head = bz2.BZ2Decompressor().decompress(bytes(packed[:1 << 20]), 12)
        if len(head) < 12 or head[:4] != b"fioq":
            raise WadError()
        most = 12 + 5 * _page_size(*struct.unpack_from("<HH", head, 4)) + 65536    # five bytes a pixel are the longest code
        budget = Budget(0, check)
        budget.bytes = most
        return inflate(packed, most, "page", budget, bz2)
    except (OSError, ValueError, FormatError) as e:
        raise WadError() from e


def decode_qoi(data: bytes, check: Check = _go_on) -> np.ndarray:
    """GameMaker's variant of QOI: other bit fields than the public format, "fioq" in front."""
    if len(data) < 12 or data[:4] != b"fioq":
        raise WadError()
    width, height, length = struct.unpack_from("<HHI", data, 4)
    total = _page_size(width, height)
    end = min(len(data), 12 + length)
    out, filled = np.zeros(total, "<u4"), 0

    def fill() -> int:
        """What was read so far goes into the picture; the lists never grow long."""
        check()
        pixels = np.repeat(np.array(colours, dtype="<u4"), np.array(runs, dtype=np.int64))[:total - filled]
        out[filled:filled + len(pixels)] = pixels
        colours.clear()
        runs.clear()
        return filled + len(pixels)
    colours, runs = [], []
    seen = [0] * 64
    r = g = b = 0
    a = 255
    now = 0xFF000000
    at, done = 12, 0
    put, times = colours.append, runs.append
    try:
        while done < total and at < end:
            c = data[at]
            at += 1
            run = 1
            if c < 0x40:
                now = seen[c]
                r, g, b, a = now & 255, now >> 8 & 255, now >> 16 & 255, now >> 24
            elif c < 0x60:
                run = (c & 31) + 1
            elif c < 0x80:
                run = ((c & 31) << 8 | data[at]) + 33
                at += 1
            else:
                if c < 0xC0:
                    r = r + ((c >> 4 & 3) ^ 2) - 2 & 255
                    g = g + ((c >> 2 & 3) ^ 2) - 2 & 255
                    b = b + ((c & 3) ^ 2) - 2 & 255
                elif c < 0xE0:
                    m = c << 8 | data[at]
                    at += 1
                    r = r + ((m >> 8 & 31) ^ 16) - 16 & 255
                    g = g + ((m >> 4 & 15) ^ 8) - 8 & 255
                    b = b + ((m & 15) ^ 8) - 8 & 255
                elif c < 0xF0:
                    m = c << 16 | data[at] << 8 | data[at + 1]
                    at += 2
                    r = r + ((m >> 15 & 31) ^ 16) - 16 & 255
                    g = g + ((m >> 10 & 31) ^ 16) - 16 & 255
                    b = b + ((m >> 5 & 31) ^ 16) - 16 & 255
                    a = a + ((m & 31) ^ 16) - 16 & 255
                else:
                    if c & 8:
                        r = data[at]
                        at += 1
                    if c & 4:
                        g = data[at]
                        at += 1
                    if c & 2:
                        b = data[at]
                        at += 1
                    if c & 1:
                        a = data[at]
                        at += 1
                now = r | g << 8 | b << 16 | a << 24
                seen[(r ^ g ^ b ^ a) & 63] = now
            put(now)
            times(run)
            done += run
            if len(runs) == LONG_LIST:
                filled = fill()
    except IndexError as e:
        raise WadError() from e
    fill()
    return out.view(np.uint8).reshape(height, width, 4)


# ---- colours ------------------------------------------------------------------------------------------------------
def as_words(rgba: np.ndarray) -> np.ndarray:
    """One u32 a pixel; pixels nobody sees all get the same colour."""
    words = np.ascontiguousarray(rgba).view("<u4")[..., 0].copy()
    for y in range(0, len(words), SIDE):
        part = words[y:y + SIDE]
        part[part >> 24 == 0] = 0
    return words


def _float_colours(words: np.ndarray) -> np.ndarray:
    c = words.view(np.uint8).reshape(-1, 4).astype(np.float32)
    c[:, :3] *= c[:, 3:] / 255.0          # what is seen: colour times alpha
    return c


def _boxes(c: np.ndarray, weight: np.ndarray, count: int) -> np.ndarray:
    """Median cut: `count` colours to start from."""
    boxes = [np.arange(len(c))]
    spread = [float((np.ptp(c, axis=0)).max()) * float(weight.sum()) ** 0.5]
    while len(boxes) < count:
        i = int(np.argmax(spread))
        if spread[i] <= 0:
            break
        box = boxes[i]
        axis = int(np.argmax(np.ptp(c[box], axis=0)))
        box = box[np.argsort(c[box, axis], kind="stable")]
        sums = np.cumsum(weight[box])
        cut = min(max(int(np.searchsorted(sums, sums[-1] / 2)) + 1, 1), len(box) - 1)
        values = c[box, axis]
        if values[cut - 1] == values[cut]:                   # equal values belong into one box
            left = int(np.searchsorted(values, values[cut], "left"))
            cut = left if left else int(np.searchsorted(values, values[cut], "right"))
        halves = box[:cut], box[cut:]
        boxes[i] = halves[0]
        boxes.append(halves[1])
        costs = [float(np.ptp(c[h], axis=0).max()) * float(weight[h].sum()) ** 0.5 if len(h) > 1 else 0.0 for h in halves]
        spread[i] = costs[0]
        spread.append(costs[1])
    return np.stack([np.average(c[b], axis=0, weights=weight[b]) for b in boxes])


def _nearest(c: np.ndarray, centres: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    best = np.empty(len(c), dtype=np.int64)
    error = np.empty(len(c), dtype=np.float32)
    square = (centres * centres).sum(axis=1)
    for at in range(0, len(c), 16384):
        part = c[at:at + 16384]
        d = square - 2 * part @ centres.T
        best[at:at + 16384] = i = d.argmin(axis=1)
        error[at:at + 16384] = d[np.arange(len(part)), i] + (part * part).sum(axis=1)
    return best, error


def reduce_colours(words: np.ndarray, counts: np.ndarray, most: int = COLOURS) -> tuple[np.ndarray, np.ndarray]:
    """Palette (u32) of at most `most` colours for the unique colours `words`, and for each of them its place in it."""
    if len(words) <= most:
        return words, np.arange(len(words))
    clear = words == 0
    c = _float_colours(words)
    weight = np.sqrt(counts.astype(np.float32))       # a small bright thing counts, not only the large background
    seen = np.flatnonzero(~clear)
    centres = _boxes(c[seen], weight[seen], most - bool(clear.any()))
    for _ in range(4):
        near, _error = _nearest(c[seen], centres)
        total = np.bincount(near, weights=weight[seen], minlength=len(centres))
        for k in range(4):
            mean = np.bincount(near, weights=weight[seen] * c[seen, k], minlength=len(centres))
            centres[:, k] = np.where(total > 0, mean / np.maximum(total, 1e-9), centres[:, k])
    near, _error = _nearest(c[seen], centres)
    alpha = np.clip(centres[:, 3:], 1.0, 255.0)
    rgba = np.concatenate([np.clip(centres[:, :3] * 255.0 / alpha, 0, 255), alpha], axis=1)
    palette = np.rint(rgba).astype(np.uint8).copy().view("<u4")[:, 0]
    place = np.empty(len(words), dtype=np.int64)
    if clear.any():
        palette = np.concatenate([[np.uint32(0)], palette]).astype("<u4")
        place[clear] = 0
        near = near + 1
    place[seen] = near
    return palette, place


# ---- laying pictures on pages ----------------------------------------------------------------------------------------
class Page:
    """Pictures on SIDE x SIDE, the lowest place first (a skyline: the used height of every column)."""

    def __init__(self, number: int, rich: bool):
        self.number, self.rich = number, rich
        self.sky = [(0, 0, SIDE)]           # x, y, width
        self.colours = np.empty(0, dtype="<u4")
        self.parts: list[tuple[int, int, np.ndarray]] = []
        self.used_w = self.used_h = 0

    def place(self, w: int, h: int) -> Optional[tuple[int, int]]:
        best = None
        for i, (x, _y, _w) in enumerate(self.sky):
            if x + w > SIDE:
                break
            y, left, j = 0, w, i
            while left > 0:
                y = max(y, self.sky[j][1])
                left -= self.sky[j][2]
                j += 1
            if y + h <= SIDE and (best is None or y + h < best[2]):
                best = (x, y, y + h)
        return best[:2] if best else None

    def add(self, at: tuple[int, int], words: np.ndarray, colours: np.ndarray) -> None:
        (x, y), (h, w) = at, words.shape
        self.parts.append((x, y, words))
        self.colours = np.union1d(self.colours, colours)
        self.used_w, self.used_h = max(self.used_w, x + w), max(self.used_h, y + h)
        sky = []
        for sx, sy, sw in self.sky:
            if sx < x:
                sky.append((sx, sy, min(sw, x - sx)))
            if sx + sw > x + w:
                start = max(sx, x + w)
                sky.append((start, sy, sx + sw - start))
        sky.append((x, y + h, w))
        sky.sort()
        self.sky = [sky[0]]
        for s in sky[1:]:
            last = self.sky[-1]
            if s[1] == last[1]:
                self.sky[-1] = (last[0], last[1], last[2] + s[2])
            else:
                self.sky.append(s)

    def encode(self) -> tuple[int, int, bytes]:
        w, h = _power(self.used_w, 16), _power(self.used_h, 8)
        words = np.zeros((h, w), dtype="<u4")
        for x, y, part in self.parts:
            words[y:y + part.shape[0], x:x + part.shape[1]] = part
        unique, inverse, counts = np.unique(words, return_inverse=True, return_counts=True)
        palette, place = reduce_colours(unique, counts)
        pixels = place[inverse].reshape(h, w).astype(np.uint8)
        blocks = pixels.reshape(h // 8, 8, w // 16, 16).transpose(0, 2, 1, 3)       # the GE's 16 x 8 blocks
        return w, h, palette.astype("<u4").tobytes().ljust(COLOURS * 4, b"\0") + np.ascontiguousarray(blocks).tobytes()


def _power(value: int, least: int) -> int:
    while least < value:
        least *= 2
    return least


@dataclass
class Packed:
    pages: list = field(default_factory=list)       # (w, h, bytes)
    pictures: list = field(default_factory=list)    # (first piece, count)
    pieces: list = field(default_factory=list)      # PIECE's numbers
    edits: dict = field(default_factory=dict)       # place in data.win -> bytes
    sizes: list = field(default_factory=list)       # (w, h) of all pages, then of the large pictures
    changed_colours: int = 0                        # pages whose colours were reduced

    @property
    def bytes(self) -> int:
        return sum(len(p[2]) for p in self.pages)


class _Packer:
    """Pages that take no more pictures are encoded at once: what waits is a few open ones, not every picture of the game."""

    def __init__(self, check: Check = _go_on):
        self.open: list[Page] = []
        self.count, self.check = 0, check
        self.made: dict[int, tuple[int, int, bytes]] = {}
        self.bytes = self.changed_colours = 0

    def close(self, page: Page) -> None:
        self.check()
        self.changed_colours += len(page.colours) > COLOURS
        self.made[page.number] = done = page.encode()
        page.parts.clear()
        self.bytes += len(done[2])
        if self.bytes > MAX_PACKED:
            raise WadError(TOO_MANY)

    def finish(self) -> list[tuple[int, int, bytes]]:
        while self.open:
            self.close(self.open.pop(0))
        return [self.made[n] for n in range(self.count)]

    def lay(self, words: np.ndarray, border: bool = True) -> tuple[int, int, int]:
        """Page number and place of a picture of at most SIDE x SIDE."""
        self.check()
        h, w = words.shape
        colours = np.unique(words)
        rich = len(colours) > SMALL
        pad = int(border and w + 2 <= SIDE and h + 2 <= SIDE)
        most = RICH if rich else COLOURS
        best = None
        for page in self.open:
            if page.rich != rich or len(colours) > most:        # more colours than a page collects: one of its own
                continue
            at = page.place(w + 2 * pad, h + 2 * pad)
            if at is None:
                continue
            together = len(np.union1d(page.colours, colours))
            growth = together - len(page.colours)
            if together > most and len(page.colours):
                continue
            if best is None or growth < best[0]:
                best = (growth, page, at)
                if growth == 0:
                    break
        if best is None:
            page = Page(self.count, rich)
            self.count += 1
            if self.count > MAX_PAGES:
                raise WadError("This game has more pictures than the PSP player can number.")
            self.open.append(page)
            if len(self.open) > OPEN_PAGES:
                self.close(self.open.pop(0))
            best = (0, page, (0, 0))
        _growth, page, (x, y) = best
        # The edge once more around it: a turned picture may show the texel beside its own.
        # A copy in any case: a part of a source page would keep the whole of that page in memory while this one is open.
        page.add((x, y), np.pad(words, pad, mode="edge") if pad else words.copy(), colours)
        return page.number, x + pad, y + pad


def shrink_for(wad: Wad) -> int:
    """How many times smaller large pictures may be kept: only when every room shows at least that many PSP screens."""
    views = [(w, h) for w, h in wad.views() if 0 < w < 1 << 16 and 0 < h < 1 << 16]
    if not views:
        return 1
    room = min(max(w / 480, h / 272) for w, h in views)
    return 4 if room >= 4 else 2 if room >= 2 else 1


def smaller(words: np.ndarray, by: int) -> np.ndarray:
    """A picture in 1/by of its size (sides rounded up), mixed by what is seen."""
    h, w = words.shape
    out_h, out_w = -(-h // by), -(-w // by)
    full = np.pad(words, ((0, out_h * by - h), (0, out_w * by - w)), mode="edge")
    c = _float_colours(full.reshape(-1).copy()).reshape(out_h, by, out_w, by, 4).mean(axis=(1, 3))
    alpha = np.maximum(c[..., 3:], 1e-3)
    rgba = np.concatenate([np.clip(c[..., :3] * 255.0 / alpha, 0, 255), c[..., 3:]], axis=-1)
    return as_words(np.rint(rgba).astype(np.uint8))


def pack(wad: Wad, shrink: int = 1, progress: Callable[[float], None] = lambda f: None,
         check: Callable[[], None] = lambda: None) -> Packed:
    items = [i for i in wad.items() if i.page >= 0 and i.w and i.h]
    blobs = wad.page_blobs()
    fonts = wad.fonts()
    packer, out = _Packer(check), Packed()
    pixels = 0
    laid: dict[tuple, tuple] = {}
    large: dict[tuple, int] = {}
    placed: list[tuple[Item, tuple, Optional[int]]] = []
    by_page: dict[int, list[Item]] = {}
    for item in items:
        if item.page >= len(blobs):
            raise WadError()
        by_page.setdefault(item.page, []).append(item)
    for n, (number, on_it) in enumerate(sorted(by_page.items())):
        check()
        told = n / len(by_page)
        progress(told)
        if blobs[number] is None:
            raise WadError(OUTSIDE_PAGES)
        at, length = blobs[number]
        page = as_words(decode_blob(memoryview(wad.data)[at:at + length], check))
        pixels += page.size
        if pixels > MAX_ALL_PIXELS:
            raise WadError(TOO_MANY)
        for i, item in enumerate(on_it):
            check()
            now = (n + i / len(on_it)) / len(by_page)
            if now >= told + 0.01:          # one page can hold everything
                told = now
                progress(told)
            key = item.page, item.x, item.y, item.w, item.h
            words = page[item.y:item.y + item.h, item.x:item.x + item.w]
            if words.shape != (item.h, item.w):
                raise WadError()
            if key not in laid and key not in large:
                h, w = words.shape
                by = shrink if max(w, h) > SHRINK_FROM and item.at not in fonts else 1
                if by > 1 or w > SIDE or h > SIDE:
                    large[key] = len(out.pictures)
                    first = len(out.pieces)
                    step = SIDE * by
                    for y in range(0, h, step):
                        for x in range(0, w, step):
                            check()
                            part = words[y:y + step, x:x + step]
                            if not part.any():
                                continue
                            shown_h, shown_w = part.shape
                            part = smaller(part, by) if by > 1 else part
                            where = packer.lay(part)
                            out.pieces.append((*where, part.shape[1], part.shape[0], x, y, shown_w, shown_h, 0))
                    out.pictures.append((first, len(out.pieces) - first))
                    out.sizes.append((w, h))
                    if len(out.pieces) > MAX_PIECES:
                        raise WadError(TOO_MANY)
                else:
                    laid[key] = packer.lay(words)
            placed.append((item, laid.get(key, (0, 0, 0)), large.get(key)))
        page = words = part = None      # this page goes before the next one is read
    if not packer.count:            # a game without pictures: the player still wants one page
        packer.lay(np.zeros((8, 16), dtype="<u4"))
    if packer.count + len(out.pictures) > MAX_PAGES:
        raise WadError("This game has more pictures than the PSP player can number.")
    for item, (number, x, y), picture in placed:
        if picture is not None:
            number, x, y = packer.count + picture, 0, 0
        out.edits[item.at] = struct.pack("<2H", x, y)
        out.edits[item.at + 20] = struct.pack("<h", number)
    out.pages = packer.finish()
    out.changed_colours = packer.changed_colours
    out.sizes[:0] = [(w, h) for w, h, _data in out.pages]
    progress(1.0)
    return out


def packed_bytes(wad: Wad, shrink: int) -> int:
    """About how many bytes pages.t8 will hold: a byte for each pixel of every different picture. Reads no page."""
    fonts, sizes = wad.fonts(), {}
    for i in wad.items():
        if i.page >= 0:
            by = shrink if max(i.w, i.h) > SHRINK_FROM and i.at not in fonts else 1
            sizes[i.page, i.x, i.y, i.w, i.h] = -(-i.w // by) * -(-i.h // by)
    return sum(sizes.values())


def t8_fits(path: Path, wad_bytes: int) -> bool:
    """Is this a pages.t8 the player can read, made for a data.win of that length?"""
    try:
        with open(path, "rb") as f:
            magic, pages, wad = HEADER.unpack(f.read(HEADER.size))
            pictures, pieces = LARGE_HEADER.unpack(f.read(LARGE_HEADER.size))
            size = f.seek(0, 2)
            at = HEADER.size + LARGE_HEADER.size + PAGE.size * pages
            if magic not in (b"MT82", b"MT83") or wad != wad_bytes or not 0 < pages <= MAX_PAGES - pictures or pieces > MAX_PIECES or \
                    at + PICTURE.size * pictures + PIECE.size * pieces > size:
                return False
            f.seek(HEADER.size + LARGE_HEADER.size)
            for w, h, _a, packed, offset in PAGE.iter_unpack(f.read(PAGE.size * pages)):
                length = packed if magic == b"MT83" else COLOURS * 4 + w * h
                if not 0 < w <= SIDE or not 0 < h <= SIDE or offset < at or not length or offset + length > size:
                    return False
    except (OSError, struct.error):
        return False
    return True


def t8_bytes(path: Path) -> int:
    """How many bytes the pages of a pages.t8 take in the PSP's memory when all are there; 0: not such a file."""
    try:
        with open(path, "rb") as f:
            magic, pages, _wad = HEADER.unpack(f.read(HEADER.size))
            if magic not in (b"MT82", b"MT83") or pages > MAX_PAGES:
                return 0
            f.seek(LARGE_HEADER.size, 1)
            return sum(COLOURS * 4 + w * h for w, h, *_ in PAGE.iter_unpack(f.read(PAGE.size * pages)))
    except (OSError, struct.error):
        return 0


def t8_parts(packed: Packed, wad_bytes: int) -> list[bytes]:
    """pages.t8, as parts to write one after the other."""
    offset = (HEADER.size + LARGE_HEADER.size + PAGE.size * len(packed.pages) + PICTURE.size * len(packed.pictures)
              + PIECE.size * len(packed.pieces))
    head = [HEADER.pack(b"MT83", len(packed.pages), wad_bytes), LARGE_HEADER.pack(len(packed.pictures), len(packed.pieces))]
    pages = [zlib.compress(data, 9) for _w, _h, data in packed.pages]
    for (w, h, _data), page in zip(packed.pages, pages):
        head.append(PAGE.pack(w, h, 0, len(page), offset))
        offset += len(page)
    head += [PICTURE.pack(*p) for p in packed.pictures] + [PIECE.pack(*p) for p in packed.pieces]
    return [b"".join(head), *pages]
