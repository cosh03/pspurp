"""The converter for GameMaker games: data.win read and rewritten, its pictures on pages the PSP draws from."""
import bz2
import struct
import zlib

import numpy as np
import pytest

import gm_files as F
from pspurp.core import gamemaker_convert as C
from pspurp.core import gm_pages as P
from pspurp.core.errors import UnsupportedGameError
from pspurp.core.gm_wad import NATIVE, OUTSIDE_PAGES, Wad


def noise(w, h, colours, seed=1, alpha=True):
    rng = np.random.default_rng(seed)
    palette = rng.integers(0, 256, (colours, 4), dtype=np.uint8)
    palette[:, 3] = np.where(rng.random(colours) < 0.3, palette[:, 3], 255) if alpha else 255
    return palette[rng.integers(0, colours, (h, w))]


def photo(w, h):
    """Smooth colours: thousands of them."""
    y, x = np.mgrid[0:h, 0:w]
    return np.stack([x * 255 // w, y * 255 // h, (x + y) * 255 // (w + h), np.full_like(x, 255)], axis=-1).astype(np.uint8)


def convert(tmp_path, data, **kw):
    (tmp_path / "in.win").write_bytes(data)
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    record = C.convert(tmp_path / "in.win", out, **kw)
    return record, (out / "data.win").read_bytes(), (out / "pages.t8").read_bytes()


def loudness(a, b):
    d = (P._float_colours(a.reshape(-1).copy()) - P._float_colours(b.reshape(-1).copy())) ** 2
    return 10 * np.log10(65025 / max(d.mean(), 1e-9))


@pytest.mark.parametrize("entry", [12, 16, 28])
def test_small_pictures_stay_exact_and_sounds_are_found(tmp_path, entry):
    page = noise(2048, 1024, 40)
    items = [(0, 0, 17, 33, 0), (100, 5, 512, 512, 0), (17, 0, 1, 1, 0), (700, 700, 300, 200, 1), (0, 0, 17, 33, 0), (9, 9, 0, 0, -1)]
    old = F.data_win([F.png(page), F.fioq(noise(1024, 1024, 200, 2))], items, sounds=(b"RIFFone", b"OggS" * 9), entry=entry)
    _rec, new, t8 = convert(tmp_path, old)
    shown = list(F.compare(old, new, t8))
    assert len(shown) == 5 and all((a == b).all() for _n, a, b in shown)
    a, b = Wad(old), Wad(new)
    assert [new[p + 4:p + 4 + b.u32(p)] for p in b.pointers(b"AUDO")] == [b"RIFFone", b"OggS" * 9]
    assert all((p - q) % 128 == 0 for p, q in zip(a.pointers(b"AUDO"), b.pointers(b"AUDO")))
    first, second = b.pointers(b"TXTR")[:2]
    assert second - first == entry and len(new) < len(old)          # the player tells the version by that length
    items_a, items_b = a.items(), b.items()
    assert [(i.to_x, i.to_y, i.to_w, i.to_h, i.full_w) for i in items_a] == [(i.to_x, i.to_y, i.to_w, i.to_h, i.full_w) for i in items_b]
    assert (items_b[0].page, items_b[0].x, items_b[0].y) == (items_b[4].page, items_b[4].x, items_b[4].y)   # the same picture lies there once
    assert items_b[5].page == -1


def test_edges_are_repeated_around_a_picture(tmp_path):
    page = noise(64, 64, 9)
    old = F.data_win([F.png(page)], [(10, 10, 20, 20, 0), (30, 10, 20, 20, 0)])
    _rec, new, t8 = convert(tmp_path, old)
    pages = F.Pages(t8)
    for i in Wad(new).items():
        p = pages.pages[i.page]
        assert (p[i.y - 1, i.x:i.x + 20] == p[i.y, i.x:i.x + 20]).all() and (p[i.y:i.y + 20, i.x + 20] == p[i.y:i.y + 20, i.x + 19]).all()


def test_a_wide_picture_lies_in_pieces(tmp_path):
    art = photo(1300, 700)
    art[600:, 520:] = 0                                 # nothing to see: not kept
    old = F.data_win([F.png(art)], [(0, 0, 1300, 700, 0), (0, 0, 30, 30, 0)])
    rec, new, t8 = convert(tmp_path, old)
    pages = F.Pages(t8)
    assert rec["shrink"] == 1 and len(pages.pictures) == 1 and pages.pictures[0][1] == 6
    (_, a, b), (_, c, d) = F.compare(old, new, t8)
    assert loudness(a, b) > 34 and loudness(c, d) > 34 and (b[600:, 520:] == 0).all()
    big = Wad(new).items()[0]
    assert (big.w, big.h, big.to_w, big.to_h) == (1300, 700, 1300, 700)     # the game goes on counting in its own pixels


@pytest.mark.parametrize("rooms, by", [([(1920, 1088, None)], 4), ([(1920, 1080, None), (3000, 3000, (1280, 720))], 2),
                                       ([(1920, 1080, None), (3000, 3000, (320, 180))], 1), ([(640, 480, None)], 1)])
def test_large_pictures_are_kept_smaller_only_for_large_screens(tmp_path, rooms, by):
    old = F.data_win([F.png(photo(901, 301))], [(0, 0, 901, 301, 0), (0, 0, 200, 200, 0)], rooms=rooms)
    rec, new, t8 = convert(tmp_path, old)
    assert rec["shrink"] == by
    pages = F.Pages(t8)
    assert bool(pages.pictures)                          # wider than a page: pieces either way
    assert sum(p[3] * p[4] for p in pages.pieces) == -(-301 // by) * (901 if by == 1 else -(-901 // by))
    (_, a, b), (_, c, d) = F.compare(old, new, t8)
    assert loudness(a, b) > 30 and loudness(c, d) > 34


def test_a_large_font_lies_in_pieces_at_full_size(tmp_path):
    page = noise(1024, 1024, 12)
    glyphs = [(65 + i, 3 + 40 * (i % 25), 5 + 60 * (i // 25), 30, 50) for i in range(60)]
    old = F.data_win([F.png(page)], [(0, 0, 1010, 1000, 0), (0, 0, 8, 8, 0)], glyphs=glyphs, font_item=0, rooms=((1920, 1088, None),))
    rec, new, t8 = convert(tmp_path, old)
    assert rec["shrink"] == 4 and Wad(new).fonts() == {Wad(new).items()[0].at}
    assert all((a == b).all() for _n, a, b in F.compare(old, new, t8))       # the letters keep their places in it


def test_qoi_as_gamemaker_writes_it():
    data = struct.pack("<4sHH", b"fioq", 7, 6)
    body = bytes([0xFF, 10, 20, 30, 200,        # a whole colour
                  0x41,                         # twice more
                  0xBF,                         # -1 -1 -1
                  0xC1 | 0x10, 0x2F,            # +-: 5, 4, 4 bits
                  0xE0, 0x84, 0x21,             # 5 bits each, alpha too
                  0x00 | (9 ^ 19 ^ 29 ^ 200) & 63,      # a colour seen before
                  0x60, 0x02])                  # 35 times
    got = P.decode_qoi(data + struct.pack("<I", len(body)) + body)
    flat = got.reshape(-1, 4).tolist()
    assert flat[:4] == [[10, 20, 30, 200]] * 3 + [[9, 19, 29, 200]]
    m = 0xD1 << 8 | 0x2F
    r, g, b = 9 + ((m >> 8 & 31) ^ 16) - 16, 19 + ((m >> 4 & 15) ^ 8) - 8, 29 + ((m & 15) ^ 8) - 8
    assert flat[4] == [r & 255, g & 255, b & 255, 200]
    m = 0xE0 << 16 | 0x8421
    assert flat[5] == [(v + ((m >> s & 31) ^ 16) - 16) & 255 for v, s in zip(flat[4], (15, 10, 5, 0))]
    assert flat[6] == [9, 19, 29, 200] and flat[7:] == [[9, 19, 29, 200]] * 35 and len(flat) == 42


def test_packed_qoi_and_damaged_pages(tmp_path):
    art = noise(40, 40, 30)
    packed = bz2.compress(F.fioq(art))
    for head in (struct.pack("<4sHH", b"2zoq", 40, 40), struct.pack("<4sHHI", b"2zoq", 40, 40, 99)):
        assert (P.decode_blob(head + packed + b"\0" * 20) == art).all()
    for bad in (b"2zoq" + bytes(20), b"fioq" + bytes(4), F.png(art)[:60], struct.pack("<4sHHI", b"fioq", 9, 9, 1) + b"\xe0", b"fioq"):
        with pytest.raises(UnsupportedGameError):
            P.decode_blob(bad)


def _picture(w, h, seed):
    """Every pixel its own colour"""
    art = np.random.default_rng(seed).integers(0, 256, (h, w, 4), dtype=np.uint8)
    art[..., 3] |= 1
    return art


def _zeros(head: bytes, size: int) -> bytes:
    """bzip2 of `head` and that many zeros, made without holding them"""
    c, part = bz2.BZ2Compressor(9), bytes(1 << 24)
    return b"".join([c.compress(head), *(c.compress(part) for _ in range(size >> 24)), c.flush()])


def test_a_small_page_that_unpacks_to_gigabytes(tmp_path):
    import io
    import tracemalloc

    from PIL import Image
    small = struct.pack("<4sHHI", b"fioq", 64, 64, 1 << 31)
    huge = struct.pack("<4sHHI", b"fioq", 65535, 65535, 1 << 31)
    for head, text in ((b"", "damaged"), (small, "damaged"), (huge, "8192 x 8192")):
        blob = b"2zoq" + bytes(8) + _zeros(head, 1 << 27)
        assert len(blob) < 1000
        tracemalloc.start()
        try:
            with pytest.raises(P.WadError, match=text):
                convert(tmp_path, F.data_win([blob], [(0, 0, 8, 8, 0)]))
            assert tracemalloc.get_traced_memory()[1] < 64 << 20
        finally:
            tracemalloc.stop()
    big = io.BytesIO()
    Image.new("1", (8200, 8200)).save(big, "PNG")
    for blob in (struct.pack("<4sHHI", b"fioq", 65535, 65535, 4) + bytes(4), big.getvalue()):
        with pytest.raises(P.WadError, match="8192 x 8192"):
            P.decode_blob(blob)


@pytest.mark.parametrize("w, h, more_mb", [(512, 8, 6), (600, 600, 48), (40, 512, 6)])
def test_a_page_that_was_read_does_not_stay_in_memory(w, h, more_mb):
    """However many source pages there are, only one is there at a time: strips without room for a border and the pieces of
    large pictures are kept past it, in a page that is still open."""
    import tracemalloc

    side, blobs = 2048, []
    for k in range(24):
        blobs.append(F.png(np.full((side, side, 4), (k * 9 + 1, 80, 200 - k, 255), np.uint8)))

    def peak(pages: int) -> int:
        wad = Wad(F.data_win(blobs[:pages], [(k, 3, w, h, k) for k in range(pages)]))
        tracemalloc.start()
        try:
            P.pack(wad, 1)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    one = peak(1)
    assert one > side * side * 4            # numpy's memory is counted
    assert peak(24) - one < more_mb << 20       # 24 pages: 384 MB


def test_pages_are_read_the_same_in_pieces(monkeypatch):
    import io

    from PIL import Image
    art = _picture(700, 1300, 9)
    monkeypatch.setattr(P, "LONG_LIST", 7)
    assert (P.decode_blob(F.fioq(art)) == art).all()
    for mode in ("RGBA", "RGB", "P", "L", "LA", "1"):
        im = Image.fromarray(art, "RGBA").convert(mode)
        out = io.BytesIO()
        im.save(out, "PNG", **({"transparency": 3} if mode == "P" else {}))
        with Image.open(io.BytesIO(out.getvalue())) as again:
            assert (P.decode_blob(out.getvalue()) == np.asarray(again.convert("RGBA"))).all(), mode


def test_many_pictures_on_one_page_can_be_stopped_and_have_an_end(tmp_path, monkeypatch):
    """Pictures that overlap: a small file asks for any number of new pages."""
    page = F.png(_picture(1024, 1024, 5))
    data = F.data_win([page], [(k % 512, k * 7 % 512, 512, 512, 0) for k in range(60)])
    calls = []

    class Stop(Exception):
        pass

    def check():
        calls.append(1)
        if len(calls) == 40:
            raise Stop
    seen = []
    with pytest.raises(Stop):
        P.pack(Wad(data), 1, seen.append, check)
    assert len(seen) > 5 and seen == sorted(seen) and 0 < seen[-1] < 1      # the bar moves within a page
    monkeypatch.setattr(P, "MAX_PACKED", 20 * (512 * 512 + 1024))
    encoded = []
    monkeypatch.setattr(P.Page, "encode", lambda self: encoded.append(self.number) or (512, 512, bytes(512 * 512 + 1024)))
    with pytest.raises(P.WadError, match="more pictures"):
        P.pack(Wad(data), 1)
    assert encoded == list(range(21))
    monkeypatch.setattr(P, "MAX_ALL_PIXELS", 1024 * 1024 - 1)
    with pytest.raises(P.WadError, match="more pictures"):
        P.pack(Wad(data), 1)


def test_counts_have_a_limit(monkeypatch):
    data = F.data_win([F.png(_picture(8, 8, 1))], [(0, 0, 8, 8, 0)] * 40, rooms=((320, 240, (10, 10)),) * 40)
    Wad(data)
    monkeypatch.setattr("pspurp.core.gm_wad.MAX_THINGS", 39)
    for ask in (lambda w: w.items(), lambda w: list(w.views())):
        with pytest.raises(P.WadError):
            ask(Wad(data))
    monkeypatch.setattr("pspurp.core.gm_wad.MAX_CHUNKS", 3)
    with pytest.raises(P.WadError):
        Wad(data)


def test_no_more_pieces_than_the_player_reads(tmp_path, monkeypatch):
    data = F.data_win([F.png(noise(1100, 600, 9))], [(0, 0, 1100, 600, 0)])       # 3 x 2 pieces
    _rec, new, _t8 = convert(tmp_path, data)
    t8 = tmp_path / "out" / "pages.t8"
    monkeypatch.setattr(P, "MAX_PIECES", 6)
    assert len(P.pack(Wad(data), 1).pieces) == 6 and P.t8_fits(t8, len(new))
    monkeypatch.setattr(P, "MAX_PIECES", 5)
    assert not P.t8_fits(t8, len(new))
    with pytest.raises(P.WadError, match="more pictures"):
        P.pack(Wad(data), 1)


def test_refusals_say_why(tmp_path):
    ok = dict(pages=[F.png(noise(16, 16, 3))], items=[(0, 0, 16, 16, 0)])
    with pytest.raises(UnsupportedGameError, match="does not know .data format 18."):
        convert(tmp_path, F.data_win(**ok, wad=18))
    native = bytearray(F.data_win(**ok))
    at = Wad(bytes(native)).start(b"CODE")
    native[at - 8:at - 4] = b"XXXX"
    with pytest.raises(UnsupportedGameError) as e:
        convert(tmp_path, bytes(native))
    assert str(e.value) == NATIVE and e.value.engine == "GameMaker (native code)"
    outside = F.data_win([b"nothing here" * 4], [(0, 0, 4, 4, 0)])
    with pytest.raises(UnsupportedGameError) as e:
        convert(tmp_path, outside)
    assert str(e.value) == OUTSIDE_PAGES
    whole = F.data_win(**ok)
    for cut in (0, 7, 20, len(whole) // 2):
        with pytest.raises(UnsupportedGameError):
            convert(tmp_path, whole[:cut])
    for item in [(0, 0, 17, 16, 0), (0, 0, 16, 16, 5)]:           # beyond the page, no such page
        with pytest.raises(UnsupportedGameError):
            convert(tmp_path, F.data_win(ok["pages"], [item]))


def test_an_unknown_chunk_behind_the_pages_keeps_its_place(tmp_path):
    old = F.data_win([F.png(noise(64, 64, 200))], [(0, 0, 64, 64, 0)], behind=b"NEWC", sounds=(b"RIFF",))
    _rec, new, t8 = convert(tmp_path, old)
    assert len(new) == len(old) and Wad(new).chunks == Wad(old).chunks and Wad(new).pointers(b"AUDO") == Wad(old).pointers(b"AUDO")
    assert all((a == b).all() for _n, a, b in F.compare(old, new, t8))


def test_packed_pages_and_those_written_before(tmp_path):
    old = F.data_win([F.png(noise(700, 512, 90))], [(0, 0, 300, 200, 0), (300, 0, 40, 500, 0), (350, 0, 200, 100, 0)])
    _rec, new, t8 = convert(tmp_path, old)
    path = tmp_path / "out" / "pages.t8"
    pages = F.Pages(t8)
    whole = sum(1024 + one.size for one in pages.pages)
    assert len(t8) < whole and P.t8_bytes(path) == whole and P.t8_fits(path, len(new)) and not P.t8_fits(path, len(new) + 1)
    # MT82, as PSPURP wrote it before: the same pages, not packed
    count = len(pages.pages)
    front = 20 + 20 * count
    lists = t8[front:min(P.PAGE.unpack_from(t8, 20 + 20 * i)[4] for i in range(count))]
    at, table, body = front + len(lists), b"", b""
    for i in range(count):
        w, h, _a, packed, offset = P.PAGE.unpack_from(t8, 20 + 20 * i)
        table += P.PAGE.pack(w, h, 0, 0, at + len(body))
        body += zlib.decompress(t8[offset:offset + packed])
    path.write_bytes(b"MT82" + t8[4:20] + table + lists + body)
    assert P.t8_bytes(path) == whole and P.t8_fits(path, len(new))
    path.write_bytes(path.read_bytes()[:-1])
    assert not P.t8_fits(path, len(new))
    path.write_bytes(t8[:-1])
    assert not P.t8_fits(path, len(new))
    assert P.t8_bytes(tmp_path / "none") == 0


def test_the_record_and_stopping(tmp_path):
    old = F.data_win([F.png(noise(64, 64, 200))], [(0, 0, 64, 64, 0)])
    seen = []
    rec, new, t8 = convert(tmp_path, old, progress=lambda f, t: seen.append(f))
    assert rec == {**rec, "version": C.VERSION, "wad": 17, "gm": "2.0.0.0", "screen": (320, 240), "pages": 1,
                   "data_bytes": len(new)} and seen == sorted(seen) and seen[-1] == 1.0

    class Stop(Exception):
        pass

    def stop():
        raise Stop
    with pytest.raises(Stop):
        convert(tmp_path, old, check=stop)
