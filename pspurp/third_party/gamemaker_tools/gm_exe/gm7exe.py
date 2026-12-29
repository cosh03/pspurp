"""The container: where the game sits in a GameMaker 6/7 exe, its settings, and the decryption of the rest.

Layout after the runner's own program (GM 7: at 1980000):
  1234321, 700, debug flag, settings (version 702) with an optional loading picture, constants,
  D3DX8.dll (name, zlib), then one zlib block:
    n1, n2, n1 dwords of filler, seed, n2 dwords of filler, encrypted resources (first byte plain).
The cipher is the one of .gmk files: a byte swap table made from the seed, then minus the byte's position.
"""
import functools
import re
import struct

from .stream import Budget, FormatError, Reader, inflate, places

MAGIC = 1234321
GM_VERSIONS = {600: "6", 700: "7"}


@functools.lru_cache(maxsize=None)
def swap_table(seed):
    """Decoding table of .gmk 7 files (GmStreamEncoder.makeEncodeTable in LateralGM)."""
    a, b = seed % 250 + 6, seed // 250
    table = list(range(256))
    for i in range(1, 10001):
        j = 1 + (i * a + b) % 254
        table[j], table[j + 1] = table[j + 1], table[j]
    return table


def inverse_swap_table(seed):
    decode = bytearray(256)
    for i, v in enumerate(swap_table(seed)):
        decode[v] = i
    return bytes(decode)


def decrypt(data, start, seed):
    out = bytearray(data[start:].translate(inverse_swap_table(seed)))
    # byte i loses its absolute position; one lane per position modulo 256
    for lane in range(min(256, len(out))):
        k = (start + lane) & 255
        out[lane::256] = out[lane::256].translate(bytes((v - k) & 255 for v in range(256)))
    if out:
        out[0] = data[start]
    return bytes(out)


def find_game(data, tick=lambda: None):
    """(offset, version) of the game data. The offset differs between runner versions, so search it."""
    if data[:2] != b"MZ":
        raise FormatError("not a Windows program (no MZ header)")
    other = None
    for at in places(re.compile(re.escape(struct.pack("<I", MAGIC))), data, tick):
        if at + 12 <= len(data):
            version, = struct.unpack_from("<I", data, at + 4)
            if version in GM_VERSIONS:
                return at, version
            if 400 <= version < 1000:
                other = version
    if other:
        raise FormatError(f"this is a GameMaker {other / 100:g} program; GameMaker 6, 7, 8.0 and 8.1 can be converted")
    raise FormatError("no GameMaker 6 to 8 game found in this program")


def loading_picture(r, what):
    """Size (-1: none) and a zlib .bmp"""
    size = r.i32()
    return None if size == -1 else inflate(r.take(size), what=what, budget=r.budget)


def read_settings(r):
    r.where = "settings"
    v = r.version("settings", 600, 702)
    s = {"version": v}
    for key in ("fullscreen", "interpolate", "noborder", "showcursor"):
        s[key] = r.flag()
    s["scaling"] = r.i32()
    for key in ("sizeable", "stayontop"):
        s[key] = r.flag()
    s["windowcolor"] = r.i32()
    s["changeresolution"] = r.flag()
    for key in ("colordepth", "resolution", "frequency"):
        s[key] = r.i32()
    for key in ("nobuttons", "sync_vertex", "screenkey", "helpkey", "quitkey", "savekey"):
        s[key] = r.flag()
    if v > 600:
        s["screenshotkey"], s["closeesc"] = r.flag(), r.flag()
    s["priority"], s["freeze"] = r.i32(), r.flag()
    s["loading_bar"] = r.i32()
    if s["loading_bar"] == 2:
        s["bar_back"], s["bar_front"] = loading_picture(r, "loading bar"), loading_picture(r, "loading bar")
    s["loading_image"] = loading_picture(r, "loading picture") if r.flag() else None
    s["loading_transparent"], s["loading_alpha"], s["loading_scale"] = r.flag(), r.i32(), r.flag()
    for key in ("displayerrors", "writeerrors", "aborterrors", "variableerrors_as_zero"):
        s[key] = r.flag()
    s["constants"] = [(r.text(), r.text()) for _ in range(r.count("constants", 8))]
    return s


def open_exe(data, step=None):
    """-> (GameMaker version, settings, Reader over the decrypted resources)"""
    budget = Budget(len(data), step)
    at, version = find_game(data, budget.tick)
    r = Reader(data, at + 8, budget=budget)
    debug = r.flag()
    settings = read_settings(r)
    settings["debug"] = debug
    r.where = "DirectX library"
    name = r.text()
    if len(name) > 64:
        r.fail("no library name where one is expected")
    r.take(r.i32())
    r.where = "resource block"
    packed = r.take(r.i32())
    # what is large in it is packed once more: a block that grows a lot is no game's, and does not count twice
    body = r.inside(inflate(packed, min((64 << 20) + 16 * len(packed), 1 << 30), r.where))
    body.where = "encryption header"
    n1, n2 = body.i32(), body.i32()
    if not (0 <= n1 <= 1 << 20 and 0 <= n2 <= 1 << 20):
        body.fail("filler lengths are out of range")
    body.take(4 * n1)
    seed = body.i32()
    if seed < 0:
        body.fail("negative seed")
    body.take(4 * n2)
    budget.tick()
    return version, settings, r.inside(decrypt(body.data, body.pos, seed))
