"""A small data.win for the converter's tests, and a reader of pages.t8 that shows a picture as the player would."""
import io
import struct
import zlib

import numpy as np
from PIL import Image

from pspurp.core import gm_pages
from pspurp.core.gm_wad import Wad


def png(rgba) -> bytes:
    out = io.BytesIO()
    Image.fromarray(np.asarray(rgba, dtype=np.uint8), "RGBA").save(out, "PNG")
    return out.getvalue()


def fioq(rgba) -> bytes:
    """GameMaker's QOI with whole colours only."""
    a = np.asarray(rgba, dtype=np.uint8)
    body = b"".join(b"\xff" + bytes(p) for p in a.reshape(-1, 4))
    return struct.pack("<4sHHI", b"fioq", a.shape[1], a.shape[0], len(body)) + body


def data_win(pages, items, *, wad=17, code=b"\1\0\0\0", sounds=(), glyphs=(), font_item=None, rooms=((320, 240, None),),
             entry=16, behind=b"") -> bytes:
    """pages: blobs; items: (x, y, w, h, page) or all 11 numbers; rooms: (w, h, view size or None); glyphs: (char, x, y, w, h)."""
    out = bytearray(b"FORM\0\0\0\0")

    def chunk(name, build):
        out.extend(name + bytes(4))
        start = len(out)
        build(start)
        while len(out) % 16:
            out.append(0)
        struct.pack_into("<I", out, start - 4, len(out) - start)

    def pointer_list(things):
        """things: functions of nothing that write one entry at the end of `out`."""
        table = len(out)
        out.extend(struct.pack("<I", len(things)) + bytes(4 * len(things)))
        for i, write in enumerate(things):
            struct.pack_into("<I", out, table + 4 + 4 * i, len(out))
            write()

    def gen8(_start):
        words = [0] * 32
        words[11:15] = 2, 0, 0, 0
        words[15:17] = 320, 240
        out.extend(struct.pack("<32I", *words))
        out[_start + 1] = wad

    def room(w, h, view):
        def write():
            at = len(out)
            out.extend(struct.pack("<12I", 0, 0, w, h, 60, 0, 0, 0, 0, 1 if view else 0, 0, 0))
            struct.pack_into("<I", out, at + 44, len(out))
            pointer_list([lambda: out.extend(struct.pack("<14i", 1, 0, 0, *view, 0, 0, *view, 0, 0, 0, 0, -1))] if view else [])
        return write

    chunk(b"GEN8", gen8)
    chunk(b"ROOM", lambda s: pointer_list([room(*r) for r in rooms]))
    font_at = []
    if glyphs:
        def font():
            font_at.append(len(out) + 28)
            out.extend(struct.pack("<8I2f", 0, 0, 12, 0, 0, 32, 127, 0, 1.0, 1.0))
            pointer_list([lambda g=g: out.extend(struct.pack("<8H", *g, g[3], 0, 0)) for g in glyphs])
        chunk(b"FONT", lambda s: pointer_list([font]))
    places = []

    def item(i):
        def write():
            places.append(len(out))
            v = i if len(i) == 11 else (*i[:4], 0, 0, i[2], i[3], i[2], i[3], i[4])
            out.extend(struct.pack("<10Hh", *v))
        return write
    chunk(b"TPAG", lambda s: pointer_list([item(i) for i in items]))
    if glyphs:
        struct.pack_into("<I", out, font_at[0], places[font_item])
    chunk(b"STRG", lambda s: out.extend(bytes(4)))
    chunk(b"CODE", lambda s: out.extend(code))

    def textures(_start):
        entries = []
        pointer_list([lambda: (entries.append(len(out)), out.extend(bytes(entry)))[0] for _ in pages])
        for at, blob in zip(entries, pages):
            while len(out) % 128:
                out.append(0)
            struct.pack_into("<I", out, at + entry - 4, len(out))
            out.extend(blob)
    chunk(b"TXTR", textures)
    if behind:
        chunk(behind, lambda s: out.extend(b"unknown"))
    if sounds:
        chunk(b"AUDO", lambda s: pointer_list([lambda b=b: out.extend(struct.pack("<I", len(b)) + b) for b in sounds]))
    struct.pack_into("<I", out, 4, len(out) - 8)
    return bytes(out)


class Pages:
    """pages.t8 read back."""

    def __init__(self, data: bytes):
        magic, count, self.wad_bytes = gm_pages.HEADER.unpack_from(data)
        assert magic == b"MT83"
        pictures, pieces = gm_pages.LARGE_HEADER.unpack_from(data, 12)
        at = 20
        self.pages, end = [], 0
        for i in range(count):
            w, h, _a, packed, offset = gm_pages.PAGE.unpack_from(data, at + 20 * i)
            assert w in (16, 32, 64, 128, 256, 512) and h in (8, 16, 32, 64, 128, 256, 512) and (not end or offset == end)
            page = zlib.decompress(data[offset:offset + packed])
            assert len(page) == 1024 + w * h
            palette = np.frombuffer(page, "<u4", 256)
            blocks = np.frombuffer(page, np.uint8, w * h, 1024).reshape(h // 8, w // 16, 8, 16)
            self.pages.append(palette[blocks.transpose(0, 2, 1, 3).reshape(h, w)])
            end = offset + packed
        assert end == len(data)
        at += 20 * count
        self.pictures = [gm_pages.PICTURE.unpack_from(data, at + 8 * i) for i in range(pictures)]
        at += 8 * pictures
        self.pieces = [gm_pages.PIECE.unpack_from(data, at + 20 * i) for i in range(pieces)]

    def show(self, item) -> np.ndarray:
        """What an item of the new data.win shows, u32 a pixel in the original size."""
        if item.page < len(self.pages):
            return self.pages[item.page][item.y:item.y + item.h, item.x:item.x + item.w]
        assert (item.x, item.y) == (0, 0)
        out = np.zeros((item.h, item.w), "<u4")
        first, count = self.pictures[item.page - len(self.pages)]
        for page, u, v, w, h, x, y, to_w, to_h, _zero in self.pieces[first:first + count]:
            ys, xs = np.arange(to_h) * h // to_h, np.arange(to_w) * w // to_w
            out[y:y + to_h, x:x + to_w] = self.pages[page][v + ys[:, None], u + xs]
        return out


def compare(old: bytes, new: bytes, t8: bytes):
    """(item number, original pixels, shown pixels) of every picture; both u32 with one colour for clear pixels."""
    a, b, pages = Wad(old), Wad(new), Pages(t8)
    assert pages.wad_bytes == len(new)
    assert len(b.pointers(b"TXTR")) == len(pages.pages) + len(pages.pictures)
    blobs, cache = a.page_blobs(), {}
    for n, (i, j) in enumerate(zip(a.items(), b.items())):
        if i.page < 0 or not i.w or not i.h:
            continue
        if i.page not in cache:
            cache.clear()
            at, length = blobs[i.page]
            cache[i.page] = gm_pages.as_words(gm_pages.decode_blob(old[at:at + length]))
        yield n, cache[i.page][i.y:i.y + i.h, i.x:i.x + i.w], pages.show(j)
