"""PSP card copy of an AGS game: the sprite file repacked for the PSP player.

The PSP player runs 32-bit games in 16-bit (RGB565, magenta = transparent) and reads the memory stick at about
1 MB/s, so the original sprite file (often uncompressed 32-bit) is both too big and slow to stream. The card copy
gets a new ``acsprset.spr`` (format v12) where

* 32-bit sprites (in 16 / 32-bit games) are stored as 16-bit RGB565, exactly as the player converts them at load:
  alpha below 128 becomes the transparent colour, the magenta key colour stays transparent; alpha-channel sprites
  that are largely semi-transparent (shadows, lighting and vignette overlays; ``soft_alpha``) stay 32-bit ARGB,
  which the player keeps and draws blended. Sprites with many colours (gradients, photos)
  get a 4x4 ordered dither instead of plain rounding, which also hides the 16-bit banding;
* every sprite is deflate-compressed (the player inflates with miniz; kept raw when that is not smaller);
* palette / RLE / LZW records are passed through unchanged (the player decodes them as before).

A matching ``sprindex.dat`` is written and the library (``CLIB`` v30, one part) is rebuilt with the new files.
The library copy of the game stays untouched: the card copy lives in ``<library>/games/<id>/card/`` and
:func:`card_files` swaps it in for the card.
"""
from __future__ import annotations

import io
import json
import os
import struct
import threading
import zlib
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageChops

TEXTURE_LAYOUT_FRAMES = True          # needs the player with kSprFmt_PspAbgr4444Swz (pspurp-ags e5d495350, runtimes/ags)
                                      # records out of number order (v6+) need pspurp-ags >= 1575dafe5: older players
                                      # loaded the wrong record when sprites were read in number order
REPACK_VERSION = 8                     # 2: soft alpha 32-bit; 3/4: huge ones as 2x2/4x4 screen door; 5: ARGB4444
                                        # 6: every 32-bit game, records in read order, big-animation frames 4444
                                        # 7: big-animation frames in the player's texture layout (fmt 0x41)
                                        # 8: 4444 channels take the nearest level (round), not the top nibble
MIN_SPRITE_FILE = 16 * 1024 * 1024      # smaller sprite files of 8/16-bit games are not worth a second copy
SPRITE_FILE = "acsprset.spr"
INDEX_FILE = "sprindex.dat"
MAIN_DATA = ("game28.dta", "ac2game.dta")
SPF_ALPHACHANNEL = 0x10
DITHER_MIN_COLOURS = 256
DEFLATE_LEVEL = 6
CARD_META = "card.json"

_BAYER4 = (0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5)


class RepackError(Exception):
    pass


# --------------------------------------------------------------------------------------------- library (CLIB)
def _cstr(d: bytes, i: int) -> tuple[bytes, int]:
    j = d.index(b"\0", i)
    return d[i:j], j + 1


def read_library(path: Path) -> tuple[list[str], list[tuple[str, int, int]]]:
    """(part names, [(asset name, offset, size)]) of a standalone single-part library; RepackError otherwise."""
    from .ags import lib_info, read_toc
    info = lib_info(path)
    if info is None or not info.is_base or info.offset != 0:
        raise RepackError("not a standalone base library")
    toc = read_toc(path, info)
    if not toc:
        raise RepackError("table of contents unreadable")
    if any(e[1] != 0 for e in toc):
        raise RepackError("multi-part library")
    parts = [path.name]
    if info.version >= 30:
        with open(path, "rb") as f:
            d = f.read(1 << 16)
        i, n = 11, struct.unpack_from("<I", d, 7)[0]
        parts = []
        for _ in range(n):
            s, i = _cstr(d, i)
            parts.append(s.decode("latin-1"))
    return parts, [(e[0], e[2], e[3]) for e in toc]


def _toc_bytes(parts: list[str], assets: list[tuple[str, int, int]]) -> bytes:
    out = io.BytesIO()
    out.write(b"CLIB\x1a" + bytes([30, 0]))
    out.write(struct.pack("<iI", 0, len(parts)))
    for p in parts:
        out.write(p.encode("latin-1") + b"\0")
    out.write(struct.pack("<I", len(assets)))
    for name, off, size in assets:
        out.write(name.encode("latin-1") + b"\0" + bytes([0]) + struct.pack("<qq", off, size))
    return out.getvalue()


# --------------------------------------------------------------------------------------------- game data
def _game_header(data: bytes) -> dict:
    """The fields of the main game data (game28.dta) header the card copy needs, and where the sprite flags end."""
    sig = b"Adventure Creator Game File v2"
    if not data.startswith(sig):
        raise RepackError("main game data not recognised")
    i = len(sig)
    ver = struct.unpack_from("<i", data, i)[0]; i += 4
    if ver < 32:
        raise RepackError("game data older than AGS 2.72")
    n = struct.unpack_from("<i", data, i)[0]; i += 4 + n
    if ver >= 48:
        cnt = struct.unpack_from("<i", data, i)[0]; i += 4
        for _ in range(cnt):
            i += 4 + struct.unpack_from("<i", data, i)[0]
    base = i
    numviews, numchars = struct.unpack_from("<ii", data, base + 1732)
    numinv = struct.unpack_from("<h", data, base + 1748)[0]
    numfonts, depth = struct.unpack_from("<ii", data, base + 1760)
    numcursors = struct.unpack_from("<i", data, base + 1788)[0]
    rtype = struct.unpack_from("<i", data, base + 1792)[0]
    if rtype == 8 and ver >= 43:
        width, height = struct.unpack_from("<ii", data, base + 1796)
    else:                                   # legacy resolution types (320x200 ... 1280x720)
        width, height = {1: (320, 200), 2: (320, 240), 3: (640, 400), 4: (640, 480), 5: (800, 600),
                         6: (1024, 768), 7: (1280, 720)}.get(rtype, (0, 0))
    i = base + 1796 + (8 if rtype == 8 and ver >= 43 else 0) + 2092
    has_dict = struct.unpack_from("<i", data, i - 16)[0] != 0
    has_script = struct.unpack_from("<i", data, i - 4)[0] != 0
    hdr = dict(ver=ver, depth=depth, width=width, height=height, numviews=numviews, numchars=numchars, numinv=numinv, numcursors=numcursors,
               has_dict=has_dict, has_script=has_script, flags=None, flags_end=None)
    if ver > 32:
        i += 110
    try:
        if not 0 < numfonts < 1000:
            raise ValueError
        if ver < 50:
            i += numfonts * 2 + (numfonts * 4 if ver >= 48 else 0) + (numfonts * 4 if ver >= 49 else 0)
        else:
            i += numfonts * 20
        count = struct.unpack_from("<i", data, i)[0]
        if not 0 < count <= 90001 or i + 4 + count > len(data):
            raise ValueError
        hdr.update(flags=data[i + 4:i + 4 + count], flags_end=i + 4 + count)
    except (ValueError, struct.error):
        pass
    return hdr


def read_sprite_flags(data: bytes) -> tuple[int, Optional[bytes]]:
    """(colour depth in bytes, sprite flags or None) from the main game data (game28.dta)."""
    hdr = _game_header(data)
    return hdr["depth"], hdr["flags"]


def _skip_script(data: bytes, i: int) -> int:
    """Offset after a compiled script (ccScript ``SCOM`` block) starting at ``i``."""
    if data[i:i + 4] != b"SCOM":
        raise ValueError("script block expected")
    fver, gsize, csize, ssize = struct.unpack_from("<iIII", data, i + 4)
    i += 20 + gsize + csize * 4 + ssize
    nfix = struct.unpack_from("<I", data, i)[0]; i += 4 + nfix * 5
    n = struct.unpack_from("<I", data, i)[0]; i += 4
    for _ in range(n):
        i = data.index(b"\0", i) + 1
    nexp = struct.unpack_from("<I", data, i)[0]; i += 4
    for _ in range(nexp):
        i = data.index(b"\0", i) + 5
    if fver >= 83:
        nsec = struct.unpack_from("<I", data, i)[0]; i += 4
        for _ in range(nsec):
            i = data.index(b"\0", i) + 5
    if struct.unpack_from("<I", data, i)[0] != 0xBEEFCAFE:
        raise ValueError("script end signature missing")
    return i + 4


def read_views(data: bytes) -> Optional[list[list[list[int]]]]:
    """Views of an AGS 3.x game (main game data): for each view its loops, for each loop the frames' sprite
    numbers. None when the data is older (2.x views) or can't be followed."""
    try:
        hdr = _game_header(data)
        i = hdr["flags_end"]
        if hdr["ver"] <= 32 or i is None:
            return None
        i += hdr["numinv"] * 68 + hdr["numcursors"] * 24
        for _ in range(hdr["numchars"] + max(hdr["numinv"] - 1, 0)):      # interaction event names (C strings)
            n = struct.unpack_from("<i", data, i)[0]; i += 4
            for _ in range(n):
                i = data.index(b"\0", i) + 1
        if hdr["has_dict"]:
            n = struct.unpack_from("<i", data, i)[0]; i += 4
            for _ in range(n):
                i += 4 + struct.unpack_from("<i", data, i)[0] + 2
        if not hdr["has_script"]:
            return None
        i = _skip_script(data, i)                                           # global script
        if hdr["ver"] > 37:
            i = _skip_script(data, i)                                       # dialog script
        n = struct.unpack_from("<i", data, i)[0]; i += 4
        for _ in range(n):
            i = _skip_script(data, i)                                       # script modules
        views = []
        for _ in range(hdr["numviews"]):
            nloops = struct.unpack_from("<H", data, i)[0]; i += 2
            loops = []
            for _ in range(nloops):
                nfr = struct.unpack_from("<H", data, i)[0]; i += 6
                loops.append([struct.unpack_from("<i", data, i + k * 28)[0] for k in range(nfr)])
                i += nfr * 28
            views.append(loops)
        return views
    except (ValueError, struct.error, IndexError, RepackError):
        return None


# --------------------------------------------------------------------------------------------- pixels
_bayer_cache: list = [None]


def _bayer_offsets(w: int, h: int, dither: bool) -> Image.Image:
    """Per-pixel offsets added before truncating to 5/6/5 bits: ordered 4x4 dither or plain rounding."""
    if not dither:
        return Image.new("RGB", (w, h), (4, 2, 4))
    big = _bayer_cache[0]
    if big is None or big.width < w or big.height < h:
        tile = Image.new("RGB", (4, 4))
        tile.putdata([(v >> 1, v >> 2, v >> 1) for v in _BAYER4])
        block = Image.new("RGB", (64, 64))
        for y in range(0, 64, 4):
            for x in range(0, 64, 4):
                block.paste(tile, (x, y))
        size = max(1024, w + 63 & ~63, h + 63 & ~63)
        big = Image.new("RGB", (size, size))
        for y in range(0, size, 64):
            for x in range(0, size, 64):
                big.paste(block, (x, y))
        _bayer_cache[0] = big
    return big.crop((0, 0, w, h))


_LUT_R = [v & 0xF8 for v in range(256)]
_LUT_GH = [v >> 5 for v in range(256)]
_LUT_GL = [(v << 3) & 0xE0 for v in range(256)]
_LUT_B = [v >> 3 for v in range(256)]
_LUT_ALPHA_MASK = [255 if v < 128 else 0 for v in range(256)]
_LUT_IS255 = [255 if v == 255 else 0 for v in range(256)]
_LUT_IS0 = [255 if v == 0 else 0 for v in range(256)]


SOFT_ALPHA_SHARE = 0.25   # share of semi-transparent pixels (among the visible ones) that makes alpha "soft"


def soft_alpha(raw: bytes, w: int, h: int) -> bool:
    """Shadows, glows, lighting / vignette overlays: much of the sprite is semi-transparent. Such sprites keep
    their 32-bit alpha (the PSP player blends them); sprites with only antialiased edges become 16-bit with
    the transparent colour, as before (half the memory)."""
    a = Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1).getchannel("A")
    hist = a.histogram()
    visible = sum(hist[1:])
    semi = sum(hist[1:255])
    return visible > 0 and semi >= SOFT_ALPHA_SHARE * visible


# soft-alpha sprites bigger than this stay 16-bit, their alpha as a 4x4 ordered "screen door" pattern: 32-bit would
# need one 8+ MB block in the player (a 2994x720 lighting overlay); the player keeps such sprites in quarter-size
# textures that average each 4x4 block back into 17 alpha levels, drawn with linear filtering
SOFT_ALPHA_MAX_PIXELS = 1_200_000


# soft-alpha sprites below this many pixels are stored as 16-bit ARGB4444 (sprite format 0x40, expanded to 32-bit
# by the PSP player when loaded): the player draws them as 4444 textures anyway, and half the data loads twice as
# fast (animated smoke layers on a title screen were reloaded from the card all the time); bigger ones keep 32-bit
# (the player draws those as 8888 textures)
ARGB4444_MAX_PIXELS = 200 * 1024
SPR_FMT_ABGR4444_SWZ = 0x41               # v7: big-animation frames in the PSP GE texture layout (see to_abgr4444_swz)
SPR_FMT_ARGB4444 = 0x40                   # read as a signed byte by AGS: must stay below 0x80


# 8-bit channel -> the nearest of the 16 levels the player expands back (n * 0x11). Taking the top nibble (what the
# player's own 4444 texture conversion does) is up to 15/255 off: smooth dark fog of greys 13..17 became 0 / 17,
# black contours (Winter's Night view 242). No dither (it showed as a stipple over faint full-screen layers).
_LUT_Q4 = [(v * 15 + 127) // 255 for v in range(256)]


def to_argb4444(raw: bytes, w: int, h: int) -> bytes:
    """32-bit AGS pixels (little-endian ARGB) -> little-endian ARGB4444, each channel the nearest 4-bit level
    (_LUT_Q4); pixels whose alpha level is 0 become 0."""
    im = Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1)
    r, g, b, a = (c.point(_LUT_Q4) for c in im.split())
    keep = a.point(lambda v: 255 if v else 0)
    r, g, b = (ImageChops.multiply(c, keep) for c in (r, g, b))
    hi = ImageChops.add(a.point(lambda v: v << 4), r)
    lo = ImageChops.add(g.point(lambda v: v << 4), b)
    return Image.merge("LA", (lo, hi)).tobytes()


def _alpha_screen_door(a: Image.Image) -> Image.Image:
    """255 where a pixel is cut (alpha below its 4x4 ordered threshold: 17 levels once the player averages
    each 4x4 block of its quarter-size texture)."""
    w, h = a.size
    t = Image.new("L", (4, 4))
    t.putdata([v * 16 + 8 for v in _BAYER4])
    th = Image.new("L", (w + 3, h + 3))
    for y in range(0, h + 3, 4):
        for x in range(0, w + 3, 4):
            th.paste(t, (x, y))
    return ImageChops.subtract(th.crop((0, 0, w, h)), a).point(lambda v: 255 if v > 0 else 0)


_LUT_GE248 = [255 if v >= 248 else 0 for v in range(256)]
_LUT_LT4 = [255 if v < 4 else 0 for v in range(256)]


def to_abgr4444_swz(raw: bytes, w: int, h: int) -> bytes:
    """32-bit AGS pixels -> the PSP player's texture of a big-animation frame (ali3dpsp.cpp convert_row layout,
    GU_PSM_4444: R in the low nibble, 0 where the alpha level is 0; channels the nearest level, _LUT_Q4), rows
    padded to a multiple of 8 texels and 8 rows, swizzled in 16-byte x 8-row blocks (swz_put): the player copies
    it into the texture as it is."""
    im = Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1)
    r, g, b, a = (c.point(_LUT_Q4) for c in im.split())
    keep = a.point(lambda v: 255 if v else 0)
    r, g, b = (ImageChops.multiply(c, keep) for c in (r, g, b))
    lo = ImageChops.add(g.point(lambda v: v << 4), r)
    hi = ImageChops.add(a.point(lambda v: v << 4), b)
    sw, sh = (w + 7) & ~7, (h + 7) & ~7
    lin = Image.new("LA", (sw, sh))
    lin.paste(Image.merge("LA", (lo, hi)), (0, 0))
    rb = sw * 2
    src = lin.tobytes()
    out = bytearray(len(src))
    o = 0
    for by in range(0, sh, 8):
        band = src[by * rb:(by + 8) * rb]
        for c in range(0, rb, 16):
            for r_ in range(8):
                out[o:o + 16] = band[r_ * rb + c:r_ * rb + c + 16]
                o += 16
    return bytes(out)


def to_rgb565_exact(raw: bytes, w: int, h: int) -> bytes:
    """The player's ConvertBitmap32To16 with keep_mask: the whole pixel 0x00FF00FF -> mask colour, the rest
    truncated to 5/6/5; a colour that lands on the mask colour becomes makecol16(255, 4, 255) (0xF83F)."""
    im = Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1)
    r, g, b, a = im.split()
    near = ImageChops.multiply(ImageChops.multiply(r.point(_LUT_GE248), g.point(_LUT_LT4)), b.point(_LUT_GE248))
    key = ImageChops.multiply(ImageChops.multiply(r.point(_LUT_IS255), g.point(_LUT_IS0)),
                              ImageChops.multiply(b.point(_LUT_IS255), a.point(_LUT_IS0)))
    fix = ImageChops.subtract(near, key)
    if fix.getbbox() is not None:
        g = Image.composite(Image.new("L", (w, h), 4), g, fix)
    hi = ImageChops.add(r.point(_LUT_R), g.point(_LUT_GH))
    lo = ImageChops.add(g.point(_LUT_GL), b.point(_LUT_B))
    return Image.merge("LA", (lo, hi)).tobytes()


def to_rgb565(raw: bytes, w: int, h: int, alpha: bool, screen_door: bool = False) -> bytes:
    """32-bit AGS pixels (little-endian ARGB) -> 16-bit RGB565 the way the PSP player shows them."""
    im = Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1)
    r, g, b, a = im.split()
    rgb = Image.merge("RGB", (r, g, b))
    mask = ImageChops.multiply(ImageChops.multiply(r.point(_LUT_IS255), g.point(_LUT_IS0)), b.point(_LUT_IS255))
    if alpha:
        mask = ImageChops.lighter(mask, _alpha_screen_door(a) if screen_door else a.point(_LUT_ALPHA_MASK))
    dither = rgb.getcolors(DITHER_MIN_COLOURS) is None
    rgb = ImageChops.add(rgb, _bayer_offsets(w, h, dither))
    if mask.getbbox() is not None:
        rgb = Image.composite(Image.new("RGB", (w, h), (255, 0, 255)), rgb, mask)
    r, g, b = rgb.split()
    hi = ImageChops.add(r.point(_LUT_R), g.point(_LUT_GH))
    lo = ImageChops.add(g.point(_LUT_GL), b.point(_LUT_B))
    return Image.merge("LA", (lo, hi)).tobytes()


# --------------------------------------------------------------------------------------------- sprite file
def _record(bpp: int, fmt: int, palc: int, comp: int, w: int, h: int, pal: bytes, data: bytes) -> bytes:
    return struct.pack("<BBBBhh", bpp, fmt, max(palc - 1, 0), comp, w, h) + pal + struct.pack("<I", len(data)) + data


def _packed(bpp: int, w: int, h: int, pixels: bytes, fmt: int = 0) -> bytes:
    z = zlib.compress(pixels, DEFLATE_LEVEL)
    if len(z) < len(pixels) or fmt == SPR_FMT_ABGR4444_SWZ:      # the player reads that one deflated only
        return _record(bpp, fmt, 0, 3, w, h, b"", z)
    return _record(bpp, fmt, 0, 0, w, h, b"", pixels)


# big animation loops, as the PSP player detects them (psp_targets.cpp loop_is_big): more than 2 frames, one of
# them >= BIG_FRAME_TEXELS and all adding up to more than BIG_LOOP_KB as 32-bit images. The player draws their
# frames as ARGB4444 textures (no 8888 even above 200K texels), so soft-alpha frames are stored as 4444 too:
# what the player shows is the same, the card read is half
BIG_LOOP_KB = 3072
BIG_FRAME_TEXELS = 32 * 1024


def big_anim_sprites(views, widths: list, heights: list) -> set:
    """Sprite numbers of the frames of the big animation loops (see BIG_LOOP_KB)."""
    out: set = set()
    n = len(widths)
    for loops in views or ():
        for frames in loops:
            if len(frames) <= 2:
                continue
            pics = [f for f in frames if 0 < f < n]
            kb = sum(widths[f] * heights[f] * 4 // 1024 for f in pics)
            if kb > BIG_LOOP_KB and max((widths[f] * heights[f] for f in pics), default=0) >= BIG_FRAME_TEXELS:
                out.update(pics)
    return out


def read_order(views, count: int) -> list[int]:
    """Sprites in the order the card copy stores them: the frames of each view loop together (the player reads a
    loop's next frames ahead, so those reads become sequential), then all others by number."""
    seen = bytearray(count)
    order = []
    for loops in views or ():
        for frames in loops:
            for f in frames:
                if 0 <= f < count and not seen[f]:
                    seen[f] = 1
                    order.append(f)
    order.extend(k for k in range(count) if not seen[k])
    return order


def _sprite_file_header(src) -> tuple[int, int, int, int]:
    """(version, file id, compression of old files, topmost sprite); leaves ``src`` at the first record."""
    head = src.read(15)
    ver = struct.unpack_from("<h", head, 0)[0]
    if head[2:15] != b" Sprite File " or not 4 <= ver <= 12:
        raise RepackError(f"sprite file version {ver} not supported")
    fid, gcomp = 0, 0
    if ver < 5:
        src.read(768)
    elif ver == 5:
        gcomp = 1
    else:
        gcomp = src.read(1)[0]
        fid = struct.unpack("<i", src.read(4))[0]
    top = struct.unpack("<H", src.read(2))[0] if ver < 11 else struct.unpack("<i", src.read(4))[0]
    if ver < 4:
        top = 200
    if ver >= 12:
        src.read(4)
    return ver, fid, gcomp, top


def _record_head(src, ver: int, gcomp: int):
    """Header of the sprite record at ``src``: None at the end of the file, (0, ...) for an empty slot, else
    (bpp, fmt, palette count, compression, w, h, palette, data size); ``src`` is left at the pixel data."""
    hd = src.read(2)
    if len(hd) < 2:
        return None
    bpp, fmt = hd[0], hd[1]
    if bpp == 0:
        return 0, 0, 0, 0, 0, 0, b"", 0
    if ver >= 12:
        palc, comp = src.read(1)[0] + 1, src.read(1)[0]
        w, h = struct.unpack("<hh", src.read(4))
        palb = {32: 3, 33: 4, 34: 2}.get(fmt, 0)
        pal = src.read(palc * palb) if palb else b""
        n = struct.unpack("<I", src.read(4))[0]
    else:
        fmt, palc, pal, comp = 0, 0, b"", gcomp
        w, h = struct.unpack("<hh", src.read(4))
        n = struct.unpack("<I", src.read(4))[0] if comp else w * h * bpp
    return bpp, fmt, palc, comp, w, h, pal, n


def repack_sprites(src, dst, game_depth: int, flags: Optional[bytes],
                   progress: Optional[Callable[[float], None]] = None, cancel=None, views=None,
                   anim_4444: bool = True, exact: bool = False) -> tuple[int, list, list, list]:
    """Read a sprite file (v4-v12) from ``src`` (seekable binary file object at its start), write v12 to ``dst``.
    ``views`` (:func:`read_views`) gives the record order and the big animation frames. ``exact``: the sprites
    as the player converts them at load (:func:`to_rgb565_exact`, alpha-channel sprites 32-bit), no dither.
    Returns (file id, widths, heights, offsets) for the index."""
    ver, fid, gcomp, top = _sprite_file_header(src)
    count = top + 1
    # pass 1: where each record is (headers only)
    where = [-1] * count
    widths, heights, offsets = [0] * count, [0] * count, [0] * count
    for k in range(count):
        p = src.tell()
        rh = _record_head(src, ver, gcomp)
        if rh is None:
            break
        where[k] = p
        if rh[0]:
            widths[k], heights[k] = rh[4], rh[5]
            src.seek(rh[7], 1)
    anim = big_anim_sprites(views, widths, heights) if anim_4444 else set()
    header = struct.pack("<h", 12) + b" Sprite File " + bytes([0]) + struct.pack("<ii", fid, top) + bytes(4)
    dst.write(header)
    pos = len(header)                     # index offsets are relative to the start of the sprite file
    for j, k in enumerate(read_order(views, count)):
        if where[k] < 0:
            continue
        if cancel is not None:
            from ..jobs import check
            check(cancel)
        src.seek(where[k])
        bpp, fmt, palc, comp, w, h, pal, n = _record_head(src, ver, gcomp)
        if bpp == 0:
            dst.write(b"\0\0")
            pos += 2
            continue
        data = src.read(n)
        if w <= 0 or h <= 0:
            raise RepackError(f"sprite {k}: bad size {w}x{h}")
        rec = _convert_record(k, bpp, fmt, palc, comp, w, h, pal, data, game_depth, flags, anim, exact)
        offsets[k] = pos
        dst.write(rec)
        pos += len(rec)
        if progress is not None and j % 64 == 0:
            progress(j / count)
    return fid, widths, heights, offsets


def _anim_record(pixels: bytes, w: int, h: int) -> bytes:
    if TEXTURE_LAYOUT_FRAMES and h >= 8:
        return _packed(4, w, h, to_abgr4444_swz(pixels, w, h), fmt=SPR_FMT_ABGR4444_SWZ)
    return _packed(4, w, h, to_argb4444(pixels, w, h), fmt=SPR_FMT_ARGB4444)


def _convert_record(k, bpp, fmt, palc, comp, w, h, pal, data, game_depth, flags, anim, exact=False) -> bytes:
    if fmt == 0 and comp in (0, 3):
        pixels = data if comp == 0 else zlib.decompress(data)
        if len(pixels) != w * h * bpp:
            raise RepackError(f"sprite {k}: pixel data size mismatch")
        if bpp == 4 and game_depth >= 2 and exact:
            # the player's load path (draw.cpp PrepareSpriteForUseImpl): alpha-channel sprites stay 32-bit,
            # the rest -> 565 by gfx_util ConvertBitmap32To16 (keep_mask); big animation frames 4444 (the
            # player's texture format for them, nearest levels)
            if flags is None or k >= len(flags):
                rec = _packed(4, w, h, pixels)
            elif flags[k] & SPF_ALPHACHANNEL:
                if k in anim and w * h <= SOFT_ALPHA_MAX_PIXELS and soft_alpha(pixels, w, h):
                    rec = _anim_record(pixels, w, h)
                else:
                    rec = _packed(4, w, h, pixels)
            else:
                rec = _packed(2, w, h, to_rgb565_exact(pixels, w, h))
        elif bpp == 4 and game_depth >= 2:
            alpha = bool(flags[k] & SPF_ALPHACHANNEL) if flags is not None and k < len(flags) else True
            if alpha and flags is not None and soft_alpha(pixels, w, h):
                if k in anim and w * h <= SOFT_ALPHA_MAX_PIXELS:
                    rec = _anim_record(pixels, w, h)
                elif w * h < ARGB4444_MAX_PIXELS:
                    rec = _packed(4, w, h, to_argb4444(pixels, w, h), fmt=SPR_FMT_ARGB4444)
                elif w * h <= SOFT_ALPHA_MAX_PIXELS:
                    rec = _packed(4, w, h, pixels)   # the player draws it blended (GE 8888)
                else:
                    rec = _packed(2, w, h, to_rgb565(pixels, w, h, True, screen_door=True))
            else:
                rec = _packed(2, w, h, to_rgb565(pixels, w, h, alpha))
        else:
            rec = _packed(bpp, w, h, pixels)
    else:
        rec = _record(bpp, fmt, palc, comp, w, h, pal, data)
    return rec


def index_bytes(fid: int, widths: list, heights: list, offsets: list) -> bytes:
    n = len(widths)
    return (b"SPRINDEX" + struct.pack("<iiii", 11, fid, n - 1, n) + struct.pack(f"<{n}h", *widths)
            + struct.pack(f"<{n}h", *heights) + struct.pack(f"<{n}q", *offsets))


# --------------------------------------------------------------------------------------------- whole library
def repack_library(src_path: Path, dst_path: Path, progress: Optional[Callable[[float], None]] = None,
                   cancel=None) -> dict:
    """Write the PSP card copy of a standalone .ags library. Returns size information."""
    parts, assets = read_library(src_path)
    names = {a[0].lower(): a for a in assets}
    spr = names.get(SPRITE_FILE)
    if spr is None:
        raise RepackError("no sprite file in the library")
    main = next((names[n] for n in MAIN_DATA if n in names), None)
    if main is None:
        raise RepackError("no main game data in the library")
    with open(src_path, "rb") as f:
        f.seek(main[1])
        gdata = f.read(main[2])
    hdr = _game_header(gdata)
    depth, flags = hdr["depth"], hdr["flags"]
    views = read_views(gdata)
    del gdata
    # games shown at half size or less (>= 960x544) get half-size textures averaged from the 32-bit pixels:
    # their animation frames keep 32-bit
    anim_4444 = not (hdr["width"] >= 960 and hdr["height"] >= 544)
    # small sprite files (a card copy only because the game is 32-bit): exactly what the player makes at load
    exact = spr[2] < MIN_SPRITE_FILE
    out_assets = list(assets)
    if INDEX_FILE not in names:
        out_assets.append((INDEX_FILE, 0, 0))
    out_parts = [dst_path.name] + parts[1:] if parts else [dst_path.name]
    head_len = len(_toc_bytes(out_parts, out_assets))
    tmp = dst_path.with_name(dst_path.name + ".part")
    sizes: dict[str, int] = {}
    with open(src_path, "rb") as fi, open(tmp, "wb") as fo:
        fo.write(bytes(head_len))
        new_assets = []
        spr_index = None
        for name, off, size in out_assets:
            if name.lower() == INDEX_FILE:
                continue                       # written after the sprite file
            start = fo.tell()
            if name.lower() == SPRITE_FILE:
                fi.seek(off)
                src = io.BufferedReader(_Section(fi, off, size), 256 << 10)
                fid, ws, hs, offs = repack_sprites(src, fo, depth, flags, progress, cancel, views, anim_4444,
                                                   exact)
                spr_index = index_bytes(fid, ws, hs, offs)
            else:
                fi.seek(off)
                left = size
                while left > 0:
                    b = fi.read(min(left, 4 << 20))
                    if not b:
                        raise RepackError(f"{name}: library is truncated")
                    fo.write(b)
                    left -= len(b)
            new_assets.append((name, start, fo.tell() - start))
            sizes[name] = fo.tell() - start
        start = fo.tell()
        fo.write(spr_index)
        idx_name = names[INDEX_FILE][0] if INDEX_FILE in names else INDEX_FILE
        new_assets.append((idx_name, start, len(spr_index)))
        order = {a[0]: i for i, a in enumerate(out_assets)}
        order.setdefault(idx_name, len(order))
        new_assets.sort(key=lambda a: order.get(a[0], 1 << 30))
        fo.seek(0)
        toc = _toc_bytes(out_parts, new_assets)
        assert len(toc) == head_len
        fo.write(toc)
    os.replace(tmp, dst_path)
    return {"source_size": src_path.stat().st_size, "card_size": dst_path.stat().st_size,
            "sprites_before": spr[2], "sprites_after": sizes.get(spr[0], 0), "game_depth": depth * 8,
            "sprite_flags": flags is not None, "exact": exact}


class _Section(io.RawIOBase):
    """Read-only window [off, off + size) of an open file, for BufferedReader."""

    def __init__(self, f, off: int, size: int):
        self.f, self.pos, self.start, self.end = f, off, off, off + size

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, pos: int, whence: int = 0) -> int:
        base = (self.start, self.pos, self.end)[whence]
        self.pos = min(max(base + pos, self.start), self.end)
        return self.pos - self.start

    def tell(self) -> int:
        return self.pos - self.start

    def readinto(self, b) -> int:
        n = min(len(b), self.end - self.pos)
        if n <= 0:
            return 0
        self.f.seek(self.pos)
        data = self.f.read(n)
        b[:len(data)] = data
        self.pos += len(data)
        return len(data)


# --------------------------------------------------------------------------------------------- card copy
def card_dir(gdir: Path) -> Path:
    """``<library>/games/<id>/card``: next to the game folder, so the library copy is never changed."""
    return gdir.parent / "card"


def _stamp(p: Path) -> list:
    st = p.stat()
    return [st.st_size, st.st_mtime_ns]


def _wants_card_copy(src: Path) -> bool:
    """A library worth a card copy: a 32-bit game (the player would convert its sprites at every load), or one
    whose sprite file is big (reads only the table of contents and the main game data header)."""
    try:
        _parts, assets = read_library(src)
    except (RepackError, OSError, ValueError, struct.error, IndexError):
        return False
    spr = next((a for a in assets if a[0].lower() == SPRITE_FILE), None)
    if spr is None:
        return False
    if spr[2] >= MIN_SPRITE_FILE:
        return True
    main = next((a for n in MAIN_DATA for a in assets if a[0].lower() == n), None)
    if main is None:
        return False
    try:
        with open(src, "rb") as f:
            f.seek(main[1])
            return _game_header(f.read(min(main[2], 64 << 10)))["depth"] == 4
    except (RepackError, OSError, ValueError, struct.error, IndexError):
        return False


def _write_meta(cd: Path, rel: str, info: dict) -> None:
    meta = _read_meta(cd)
    meta[rel] = info
    (cd / CARD_META).write_text(json.dumps(meta, indent=1), encoding="utf-8")


_card_lock = threading.Lock()    # the start-up refresh and a sync plan may both ask for the same card copy


def make_card_copy(gdir: Path, rel: str, progress: Optional[Callable[[float], None]] = None,
                   cancel=None) -> Optional[dict]:
    """Repack ``gdir/rel`` into the card folder (when it pays off). Returns the size information or None.
    The outcome is recorded either way (``skipped``: small sprite file, no gain; ``failed``: an error), so
    :func:`stale_card_copies` does not ask again until the library file or REPACK_VERSION changes."""
    from .base import file_sha256
    src = gdir / rel
    with _card_lock:
        cd = card_dir(gdir)
        if rel in card_files(gdir):
            return _read_meta(cd).get(rel)       # made meanwhile by the other caller
        try:
            stamp = _stamp(src)
        except OSError:
            return None
        if not _wants_card_copy(src):
            cd.mkdir(exist_ok=True)
            _write_meta(cd, rel, {"rel": rel, "version": REPACK_VERSION, "source": stamp, "skipped": "small"})
            return None
        cd.mkdir(exist_ok=True)
        dst = cd / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            info = repack_library(src, dst, progress, cancel)
        except BaseException as e:
            dst.unlink(missing_ok=True)
            dst.with_name(dst.name + ".part").unlink(missing_ok=True)
            if isinstance(e, (RepackError, OSError, ValueError, IndexError, struct.error, zlib.error)):
                _write_meta(cd, rel, {"rel": rel, "version": REPACK_VERSION, "source": stamp,
                                      "failed": str(e) or type(e).__name__})
                return None
            raise                                   # cancelled
        if info["card_size"] >= info["source_size"]:
            dst.unlink()
            _write_meta(cd, rel, {"rel": rel, "version": REPACK_VERSION, "source": stamp, "skipped": "no gain"})
            return None
        info.update(rel=rel, version=REPACK_VERSION, source=stamp, sha=file_sha256(dst))
        _write_meta(cd, rel, info)
        return info


def _data_files(gdir: Path) -> list[str]:
    """The game's AGS libraries in the library folder (the main .ags and split parts that hold sprites)."""
    try:
        return sorted(p.name for p in Path(gdir).iterdir() if p.is_file() and p.suffix.lower() == ".ags")
    except OSError:
        return []


def stale_card_copies(gdir: Path) -> list[str]:
    """Libraries of the game that should have a current card copy but have none (never made, made by an older
    REPACK_VERSION, or the library file changed). Cheap: card meta, file stamps and a table-of-contents read."""
    gdir = Path(gdir)
    meta = _read_meta(card_dir(gdir))
    current = card_files(gdir)
    out = []
    for rel in sorted(set(_data_files(gdir)) | set(meta)):
        if rel in current or not (gdir / rel).is_file():
            continue
        info = meta.get(rel) or {}
        try:
            same_source = info.get("source") == _stamp(gdir / rel)
        except OSError:
            continue
        if info.get("version") == REPACK_VERSION and same_source and ("skipped" in info or "failed" in info):
            continue                                # decided for this version and file: no card copy
        if not info and not _wants_card_copy(gdir / rel):
            continue                                # small sprite file: the original goes to the card
        out.append(rel)
    return out


def failed_card_copies(gdir: Path) -> dict[str, str]:
    """{rel: error} for libraries whose card copy could not be made (this REPACK_VERSION, this library file)."""
    gdir = Path(gdir)
    out = {}
    for rel, info in _read_meta(card_dir(gdir)).items():
        try:
            if "failed" in info and info.get("version") == REPACK_VERSION and info.get("source") == _stamp(gdir / rel):
                out[rel] = info["failed"]
        except (OSError, AttributeError):
            continue
    return out


def ensure_card_copies(gdir: Path, progress: Optional[Callable[[float, str], None]] = None,
                       cancel=None) -> list[str]:
    """Make the missing / outdated card copies of one game. Returns the libraries that are now packed."""
    done = []
    for rel in stale_card_copies(gdir):
        if progress is not None:
            progress(0.0, f"Packing {rel} for the PSP…")
        cb = (lambda x, r=rel: progress(x, f"Packing {r} for the PSP…")) if progress is not None else None
        if make_card_copy(Path(gdir), rel, cb, cancel):
            done.append(rel)
    return done


def _read_meta(cd: Path) -> dict:
    try:
        return json.loads((cd / CARD_META).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def card_files(gdir: Path) -> dict[str, tuple[Path, int, str]]:
    """{rel: (card copy path, size, sha256)} for the repacked files that are still current."""
    cd = card_dir(gdir)
    out = {}
    for rel, info in _read_meta(cd).items():
        try:
            p = cd / rel
            if "card_size" in info and info.get("version") == REPACK_VERSION and _stamp(gdir / rel) == info["source"] \
                    and p.stat().st_size == info["card_size"]:
                out[rel] = (p, info["card_size"], info["sha"])
        except (OSError, KeyError, TypeError):
            continue
    return out


def main(argv=None) -> int:
    """``python -m pspurp.core.systems.ags_repack <library>/games/<id>/game [file.ags]``: make the card copy of an
    AGS game that was imported before the repack existed."""
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(main.__doc__)
        return 2
    gdir = Path(args[0])
    rels = args[1:] or [p.name for p in gdir.iterdir() if p.suffix.lower() in (".ags", ".dat")]
    for rel in rels:
        info = make_card_copy(gdir, rel, lambda x: print(f"\r{rel}: {x * 100:5.1f}%", end="", flush=True))
        print(f"\r{rel}: " + (json.dumps(info) if info else "not repacked"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
