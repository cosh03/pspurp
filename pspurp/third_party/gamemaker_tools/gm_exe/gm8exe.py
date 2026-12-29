"""The container of a GameMaker 8.0 / 8.1 exe, and its two layers of scrambling.

After the runner's own program:
  8.0: 1234321, 800, two numbers
  8.1: two numbers that hold the mark 0xF7140067 between them, a key, a start value, twenty bytes; from a place the key gives on,
       everything is XORed with two multiply-with-carry generators
then for both: settings (one zlib block), D3DX8.dll (name, zlib) and the resources:
    n1, n2, n1 numbers of filler, a table of 256 bytes, n2 numbers of filler, length, resources
whose bytes are exchanged inside a window of 256 and passed through the table.
Written from the layout as the open source tools for these files describe it; no code of theirs is in here.
"""
import re
import struct
import zlib
from operator import itemgetter

from .stream import Budget, FormatError, Reader, places

GM80 = struct.pack("<II", 1234321, 800)
GM81 = re.compile(rb"(?=.\x00.\xf7\x67.\x14.)", re.S)
FACTORS = 0x9069, 0x4650
MAX_CANDIDATES = 64
PIECE = 1 << 20


def add_bytes(a, b, sign=1):
    """Byte by byte sum (difference) modulo 256 of two strings of one length, as one long number."""
    n = len(a)
    high = int.from_bytes(b"\x80" * n, "little")
    a, b = int.from_bytes(a, "little"), int.from_bytes(b, "little")
    if sign > 0:
        out = ((a & ~high) + (b & ~high)) ^ ((a ^ b) & high)
    else:
        out = ((a | high) - (b & ~high)) ^ ((a ^ ~b) & high)
    return out.to_bytes(n, "little")


def unscramble_81(data, at, most=None, tick=lambda: None):
    """The file from its settings on (only the first `most` bytes); `at`: right behind the mark."""
    r = Reader(data, at)
    r.where = "key"
    text = f"_MJD{r.u32()}#RWK".encode("utf-16-le")
    one, two = r.u32(), ~zlib.crc32(text) & 0xFFFFFFFF
    start = r.pos + (two & 0xFF) + 10
    end = min(start + most, len(data)) if most else len(data)
    end -= max(end - start, 0) & 3
    out = [data[r.pos + 20:start]]
    (a, b), pack = FACTORS, struct.Struct("<I").pack
    for here in range(start, end, PIECE):
        tick()
        body, mask = data[here:min(here + PIECE, end)], bytearray()
        for _ in range(len(body) // 4):
            one = (one & 0xFFFF) * a + (one >> 16)
            two = (two & 0xFFFF) * b + (two >> 16)
            mask += pack((one << 16 & 0xFFFF0000) + (two & 0xFFFF))
        out.append((int.from_bytes(body, "little") ^ int.from_bytes(mask, "little")).to_bytes(len(body), "little"))
    return b"".join(out) + (b"" if most else data[max(end, start):])


def window_order(table):
    """Where each byte of a 512 byte window comes from after the upper 256 of them were exchanged, the last one first."""
    order = list(range(512))
    for i in range(511, 255, -1):
        k = i - table[i & 255]
        order[i], order[k] = order[k], order[i]
    return order


def unscramble_resources(data, table, tick=lambda: None):
    """Table and running sum backwards, then the exchanges backwards."""
    if sorted(table) != list(range(256)):
        raise FormatError("resource block: its table is damaged")
    if not data:
        return b""
    back = bytearray(256)
    for i, v in enumerate(table):
        back[v] = i
    n = len(data)
    before = add_bytes(b"\0" + data[:-1], (bytes(range(256)) * (n // 256 + 1))[:n])
    out = bytearray(add_bytes(data.translate(bytes(back)), before, -1))
    out[0] = data[0]
    whole = n & ~255
    for i in range(n - 1, max(whole, 256) - 1, -1):  # the rest behind the last whole block
        k = i - table[i & 255]
        out[i], out[k] = out[k], out[i]
    pick = itemgetter(*window_order(table))
    for at in range(whole - 256, 0, -256):
        if not at & 0xFFFFF:
            tick()
        out[at - 256:at + 256] = bytes(pick(out[at - 256:at + 256]))
    for i in range(min(n, 256) - 1, -1, -1):
        k = max(i - table[i], 0)
        out[i], out[k] = out[k], out[i]
    return bytes(out)


def find_game(data, tick=lambda: None):
    """(version, the bytes from the settings block on), or None"""
    found = find_start(data, tick)
    if not found:
        return None
    version, at = found
    return version, data[at:] if version == 800 else unscramble_81(data, at, tick=tick)


def find_start(data, tick=lambda: None):
    """(version, where to go on), or None"""
    for i, at in enumerate(places(re.compile(re.escape(GM80)), data, tick)):
        if i == MAX_CANDIDATES:
            break
        if looks_right(data[at + 16:at + 16 + 1024], len(data) - at - 16):
            return 800, at + 16
    for i, at in enumerate(places(GM81, data, tick)):
        at += 8
        if i == MAX_CANDIDATES or len(data) - at < 1024:
            break
        if looks_right(unscramble_81(data, at, 1024), len(data) - at):
            return 810, at
    return None


def looks_right(body, rest):
    """The settings block: a sensible length, then zlib."""
    size = int.from_bytes(body[:4], "little")
    if not 8 <= size <= rest - 4:
        return False
    try:
        return len(zlib.decompressobj().decompress(body[4:4 + size], 64)) == 64
    except zlib.error:
        return False


def loading_picture(r, what):
    return r.blob(what) if r.flag() else None


def read_settings(r, version):
    s = {"version": version}
    for key in ("fullscreen", "interpolate", "noborder", "showcursor"):
        s[key] = r.flag()
    s["scaling"] = r.i32()
    for key in ("sizeable", "stayontop"):
        s[key] = r.flag()
    s["windowcolor"] = r.i32()
    s["changeresolution"] = r.flag()
    for key in ("colordepth", "resolution", "frequency"):
        s[key] = r.i32()
    s["nobuttons"], s["sync_vertex"] = r.flag(), bool(r.i32() & 1 if version > 800 else r.i32())
    for key in ("noscreensaver", "screenkey", "helpkey", "quitkey", "savekey", "screenshotkey", "closeesc"):
        s[key] = r.flag()
    s["priority"], s["freeze"] = r.i32(), r.flag()
    s["loading_bar"] = r.i32()
    if s["loading_bar"]:
        s["bar_back"], s["bar_front"] = loading_picture(r, "loading bar"), loading_picture(r, "loading bar")
    s["loading_image"] = loading_picture(r, "loading picture")
    s["loading_transparent"], s["loading_alpha"], s["loading_scale"] = r.flag(), r.i32(), r.flag()
    for key in ("displayerrors", "writeerrors", "aborterrors"):
        s[key] = r.flag()
    s["variableerrors_as_zero"] = bool(r.i32() & 1)
    return s


def open_exe(data, step=None):
    """-> (GameMaker version, settings, Reader over the resources), or None: no GameMaker 8 program"""
    budget = Budget(len(data), step)
    found = find_game(data, budget.tick)
    if not found:
        return None
    version, body = found
    encoding = "utf-8" if version > 800 else "cp1252"
    r = Reader(body, 0, encoding, budget)
    r.where = "settings"
    settings = read_settings(r.inside(r.blob("settings")), version)
    settings["debug"], settings["constants"] = False, []  # the constants stand between the resources
    r.where = "DirectX library"
    if len(r.text()) > 64:
        r.fail("no library name where one is expected")
    r.take(r.i32())
    r.where = "resource block"
    n1, n2 = r.i32(), r.i32()
    if not (0 <= n1 <= 1 << 20 and 0 <= n2 <= 1 << 20):
        r.fail("filler lengths are out of range")
    r.take(4 * n1)
    table = r.take(256)
    r.take(4 * n2)
    plain = r.inside(unscramble_resources(r.take(r.i32()), table, budget.tick))
    plain.where = "filler"
    plain.take(4 * plain.count("numbers of filler", weight=1))
    return version, settings, plain
