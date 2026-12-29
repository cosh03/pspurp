"""Texture import (ARCH §1.4): scale rule, >1024 halving, 8-bit palette when <=256 colours, budget pass.

plan(entries, S, budget) decides the stored scale per texture; write() resamples and saves the PNG.
Pixel-art fidelity (scale mode, importer.decide_scale_mode): art_stats() feeds the pixel-art detection; in pixel mode
hard-edged textures keep sc = 1 (drawn nearest by the runtime). Textures with known sub-rects (tile cells, frames,
AtlasTexture regions: t.regions) get a stored scale snapped to their common grid and are resampled per region, so no
tile picks up slivers of its neighbours; linearly filtered textures get their transparent texels' colour bled from the
nearest visible ones (no dark halos from black transparent texels).
"""
import collections
import io
import math
import os
import shutil
import subprocess
import tempfile

from PIL import Image, ImageChops, ImageFilter

IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga", ".svg")
Image.MAX_IMAGE_PIXELS = 400_000_000          # game art, not untrusted uploads; huge sources get downscaled anyway
# stored size caps of a 2D texture: pcore splits anything over 512 px into 512 px GE tiles, so the side cap only bounds
# texture coordinates; the decode cost is the area (pcore_img's PNG arena: ~4 B/px row-streamed, 13 B/px before
# pcore_png.h: 1 Mpx = 13 MB), so long strips (parallax layers, sprite sheets) keep their resolution instead of the old
# whole-texture >1024 halving
MAX_SIDE = 4096
MAX_PX = 1024 * 1024
# per-texture cap of the resident budget: a texture drawn no bigger than BIG_DRAWN px on the PSP's screen is stored with at
# most BIG_PX pixels (~724x724), never below its drawn size. With one 1024x1024 CG per scene the resident budget let
# My Dream Boyfriend keep 13 of them at 4 MB each (pixel mode keeps hard art at sc 1; drawn ~272 px): each decode took a
# 14 MB arena, the Slim's heap stayed under gdrt's 6 MB floor and textures reloaded in a loop (tu1 12-20). Art drawn
# bigger (scrolling backgrounds, zoomed maps) or magnified keeps its size.
BIG_PX = 512 * 1024
BIG_DRAWN = 724
TILE = 512                                    # pcore_gfx.h TILE_MAX
# default --budget: MB of PSP texture RAM (Tex.bytes, as pcore stores them) resident at once: the textures of each
# resident set (a scene + its deps + the autoloads, plan()) plus a reserve for ones loaded by path at run time. gdrt
# unloads the least recently drawn textures above it (manifest tex_resident, res.c). The Slim heap is 39 MB, of which
# Lua, audio, fonts and pcore's decode arena take 17-19 MB (PPSSPP MonsterBG/Leaftaker 12-19), so ~18 MB: 24 ran
# MonsterBG out of heap (tex_load realloc NULL) even on PPSSPP's 45 MB when every texture stayed loaded. The old 12 MB
# counted 2 B/px and let 14-40 MB of real texture RAM through (texq audit 12-19)
BUDGET_MB = 18.0


class Tex:
    __slots__ = ("res", "src", "w", "h", "sc", "filter", "rep", "pal", "ncol", "img", "out", "sw", "sh", "err", "kind",
                 "semi", "flat", "keep", "regions", "bleed", "max_side", "tex3d", "pow2", "mag", "f16", "refd", "need",
                 "fmt", "fexp", "scf", "tiles")

    def __init__(self, res, src):
        self.res, self.src = res, src
        self.sc, self.filter, self.rep, self.pal, self.ncol, self.img = 1.0, "linear", False, False, None, None
        self.w = self.h = self.sw = self.sh = 0
        self.err = None
        self.kind = "tex"
        self.semi = self.flat = None     # art_stats(): None = not measured
        self.keep = False                # pixel mode: hard-edged art stored at sc = 1 (no pre-scaling)
        self.regions = set()             # sub-rects (x, y, w, h) in source px that the game draws on their own
        self.bleed = False               # write(): colour transparent texels from their visible neighbours
        self.max_side = MAX_SIDE         # stored size cap per side (3D material textures: 512, one GE tile)
        self.tex3d = False               # named by a 3D material: on-screen size unrelated to the 2D screen scale (sc 1)
        self.pow2 = False                # stored as a full resample to power-of-two sides (GE GU_REPEAT wraps at pow2)
        self.mag = False                 # every 2D use draws it magnified >= 2x: pre-scaling only loses detail (sc 1)
        self.f16 = None                  # content_stats(): pcore's 16-bit pick for the source (0 = RGBA8888, 3/4/5)
        self.refd = True                 # its file name appears in a scene/resource/script (False: budget cuts it first)
        self.need = 0.0                  # stored scale a recorded run asked for (--tex-use: drawn magnified at the import)
        self.fmt = None                  # write(): the format pcore will pick for the stored image (psp_fmt)
        self.fexp = False                # G3: its .import sets flags/filter itself (pixel mode keeps an explicit linear)
        self.tiles = False               # a TileSet draws cells of it (a TileMap's quads come from all over the texture)
        self.scf = None                  # plan(): its scale before the budget pass (refill() restores toward it)

    def hard(self):
        """Pixel-art look: (almost) no semi-transparent texels and mostly flat runs (photos/AA art fail one)."""
        return self.semi is not None and self.semi <= HARD_SEMI and self.flat >= HARD_FLAT

    def stored(self, sc=None):
        sc = self.sc if sc is None else sc
        if self.pow2:                    # next power of two of the scaled side (plan() halves sc to fit max_side)
            def p2(v):
                n = 1
                while n < v:
                    n *= 2
                return n
            return p2(self.w * min(sc, 1.0)), p2(self.h * min(sc, 1.0))
        if sc >= 1:
            return self.w, self.h
        return max(1, math.ceil(self.w * sc)), max(1, math.ceil(self.h * sc))

    def pred_fmt(self, sc=None):
        """pcore format the stored image will get: T4/T8 for an 8-bit source at its own size, else the source's 16-bit
        pick (pictures >= 128x128 without gentle gradients), else RGBA8888. A resampled 8-bit source gets the filter's
        in-between colours and write() re-palettes it only when that stays close: nearest-filtered art (a nearest pick
        keeps the palette when requantize() bands) counts as T8, linear art as full colour (so the budget does not
        shrink 8-bit art into a 4x bigger RGBA copy)."""
        if self.fmt is not None and sc is None:
            return self.fmt
        sw, sh = self.stored(sc)
        if self.pal or (self.ncol is not None and self.ncol <= 256):
            if (sw, sh) == (self.w, self.h):
                return FMT_T4 if self.ncol is not None and self.ncol <= 16 else FMT_T8
            if self.filter == "nearest":
                # linear "hard" art is not counted 8-bit: write() may re-palette it, but when that bands it stays a
                # filtered full-colour resample (a nearest pick of a dithered linear background is grain at 0.42:
                # Leaftaker BGDoorOpen, texq 12-19)
                return FMT_T4 if self.ncol is not None and self.ncol <= 16 else FMT_T8
        if self.f16 and sw * sh >= 128 * 128:
            return self.f16
        return FMT_8888

    def bytes(self, sc=None):
        """Texture RAM on the PSP (pcore_tex_build: 512 px tiles, power-of-two sides, CLUT)."""
        sw, sh = self.stored(sc)
        return psp_bytes(sw, sh, self.pred_fmt(sc))


FMT_8888, FMT_T8, FMT_T4, FMT_565, FMT_5551, FMT_4444 = 0, 1, 2, 3, 4, 5
FMT_BPP = {0: 4, 1: 1, 2: 0.5, 3: 2, 4: 2, 5: 2}
FMT_NAME = {0: "8888", 1: "T8", 2: "T4", 3: "565", 4: "5551", 5: "4444"}


def _p2(v):
    n = 8
    while n < v:
        n *= 2
    return n


def psp_bytes(w, h, fmt):
    """pcore_gfx.c pcore_tex_build: bytes of a w x h texture in format fmt (tiles of TILE px, pow2 sides >= 8, T8 rows
    >= 16 texels, T4 >= 32, a 1 KB CLUT for T4/T8)."""
    total = 1024 if fmt in (FMT_T8, FMT_T4) else 0
    for ty in range(0, h, TILE):
        th = _p2(min(TILE, h - ty))
        for tx in range(0, w, TILE):
            pw = _p2(min(TILE, w - tx))
            if fmt == FMT_T8:
                total += max(pw, 16) * th
            elif fmt == FMT_T4:
                total += max(pw, 32) // 2 * th
            elif fmt == FMT_8888:
                total += pw * 4 * th
            else:
                total += pw * 2 * th
    return total


def _opaque_mask(a, fmt):
    """0/255 mask of texels pcore's gradient test counts: opaque (565/5551) or visible (4444)."""
    return a.point(lambda v: 255 if v == 255 else 0) if fmt != FMT_4444 else a.point(lambda v: 255 if v else 0)


def tex16(im):
    """pcore_gfx.c tex_16bit for an RGBA image: FMT_8888 (keep 32 bits) or the 16-bit format: 565 opaque, 5551 alpha 0/255,
    4444 soft alpha; pictures under 128x128 and ones whose gentle gradients (neighbours closer than the 16-bit step) are
    over 4% of the opaque neighbour pairs (every other row) stay RGBA8888."""
    w, h = im.size
    if w * h < 128 * 128 or w < 2:
        return FMT_8888
    hist = im.getchannel("A").histogram()
    holes = hist[255] != w * h
    soft = sum(hist[1:255]) > 0
    fmt = FMT_565 if not holes else (FMT_5551 if not soft else FMT_4444)
    step = 16 if fmt == FMT_4444 else 8
    raw = im.tobytes()
    rb = w * 4
    ev = Image.frombytes("RGBA", (w, (h + 1) // 2), b"".join(raw[y * rb:(y + 1) * rb] for y in range(0, h, 2)))
    c, d = ev.crop((0, 0, w - 1, ev.size[1])), ev.crop((1, 0, w, ev.size[1]))
    ch = ImageChops.difference(c, d).split()
    m = ImageChops.lighter(ImageChops.lighter(ch[0], ch[1]), ch[2])
    if fmt == FMT_4444:
        m = ImageChops.lighter(m, ch[3])
    ok = ImageChops.darker(_opaque_mask(c.getchannel("A"), fmt), _opaque_mask(d.getchannel("A"), fmt))
    pairs = ok.histogram()[255]
    gentle = ImageChops.darker(ok, m.point(lambda v: 255 if 0 < v < step else 0)).histogram()[255]
    if pairs and gentle * 25 > pairs:
        return FMT_8888
    return fmt


def _unify_clear(im):
    """alpha-0 texels as one colour (0,0,0,0), as pcore counts colours"""
    a = im.getchannel("A")
    if a.getextrema()[0] > 0:
        return im
    out = Image.new("RGBA", im.size, (0, 0, 0, 0))
    out.paste(im, (0, 0), a.point(lambda v: 255 if v else 0))
    return out


def psp_fmt(im):
    """The format pcore_tex_build picks for this RGBA image (T4 <= 16 colours, T8 <= 256, else tex16)."""
    im = im.convert("RGBA")
    cols = _unify_clear(im).getcolors(256)
    if cols is not None:
        return FMT_T4 if len(cols) <= 16 else FMT_T8
    return tex16(im)


HARD_SEMI, HARD_FLAT = 0.01, 0.5       # tests/importer/test_pixscale.py: warmio/PixelPlat/alys 0-0.001, Kenney art 0.03-0.08
STATS_MAX_PX = 4096 * 4096


def art_stats(im):
    """(semi, flat) of an image: semi = share of visible texels with 0 < alpha < 255; flat = share of visible texels equal
    to their right neighbour (pixel art and flat vector art ~0.6-0.95, photos / gradients low)."""
    im = im.convert("RGBA")
    w, h = im.size
    hist = im.getchannel("A").histogram()
    vis = w * h - hist[0]
    if vis == 0 or w < 2:
        return 0.0, 1.0
    semi = sum(hist[1:255]) / vis
    a, b = im.crop((0, 0, w - 1, h)), im.crop((1, 0, w, h))
    d = ImageChops.difference(a, b).split()
    neq = ImageChops.lighter(ImageChops.lighter(d[0], d[1]), ImageChops.lighter(d[2], d[3])).point(lambda v: 255 if v else 0)
    av = a.getchannel("A").point(lambda v: 255 if v else 0)
    eq = ImageChops.subtract(av, neq).histogram()[255]
    return semi, eq / max(1, av.histogram()[255])


def content_stats(im):
    """(semi, flat, ncol, f16) of an image: art_stats, the colour count pcore sees (alpha-0 texels as one; None when
    over 256) and tex16's pick for the source (the budget's format model, Tex.pred_fmt)."""
    im = im.convert("RGBA")
    semi, flat = art_stats(im)
    cols = _unify_clear(im).getcolors(256)
    ncol = len(cols) if cols is not None else None
    return semi, flat, ncol, (tex16(im) if ncol is None else FMT_8888)


def stats_job(path):
    """Process-pool helper: content_stats() or None when the image cannot be read or is too big to bother."""
    try:
        im = load_image(path)
        if getattr(im, "n_frames", 1) > 1:
            im.seek(0)
        if im.size[0] * im.size[1] > STATS_MAX_PX:
            return None
        return content_stats(im)
    except Exception:                                            # noqa: BLE001 - probe() reports decode errors
        return None


def _gcd_grid(regions):
    g = 0
    for r in regions:
        for v in r:
            g = math.gcd(g, int(v))
    return g


def snap_sc(t, sc, down=False):
    """sc moved to n / g (g = common grid of t.regions) so every region edge lands on a whole stored texel."""
    if sc >= 1 or not t.regions:
        return sc
    g = _gcd_grid(t.regions)
    if g < 2:
        return sc
    n = max(1, (math.floor if down else round)(g * sc))
    return min(1.0, n / g)


# SVG renderer: "rsvg" (rsvg-convert, default) or "qt" (PySide6 QtSvg, for the PSPURP desktop app, which bundles Qt but
# not rsvg). gdconvert --svg sets it; the env var reaches the importer's worker processes too.
SVG_ENV = "GDPSP_SVG"


def _svg_qt(path):
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QGuiApplication, QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer
    if QGuiApplication.instance() is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _svg_qt.app = QGuiApplication([])
    r = QSvgRenderer(path)
    if not r.isValid():
        raise ValueError("QtSvg cannot read %s" % path)
    sz = r.defaultSize()
    img = QImage(max(1, sz.width()), max(1, sz.height()), QImage.Format_ARGB32)
    img.fill(0)
    p = QPainter(img)
    r.render(p)
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    im = Image.open(io.BytesIO(bytes(ba)))
    im.load()
    return im


def load_image(path):
    if path.lower().endswith(".svg"):
        if os.environ.get(SVG_ENV) == "qt":
            return _svg_qt(path)
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "o.png")
            subprocess.run(["rsvg-convert", "-o", out, path], check=True, capture_output=True, timeout=60)
            im = Image.open(out)
            im.load()
            return im
    im = Image.open(path)
    im.load()
    return im


def probe(t):
    """Read the image (kept in memory) and count colours."""
    try:
        im = load_image(t.src)
    except Exception as e:                                       # noqa: BLE001 - any decode failure is reported
        t.err = "decode: %s" % (str(e)[:120],)
        return t
    if getattr(im, "n_frames", 1) > 1:
        im.seek(0)
    im = im.convert("RGBA")
    t.img = im
    t.w, t.h = im.size
    cols = im.getcolors(256)
    t.pal = cols is not None
    ucols = cols if cols is not None else _unify_clear(im).getcolors(256)   # as pcore counts (alpha-0 texels as one)
    t.ncol = len(ucols) if ucols is not None else None
    return t


# budget cut order weights (bytes x weight, largest first): a texture no scene/resource/script names is likely unused or
# loaded by a built path (cut first); art drawn magnified on screen (pixel art kept 1:1 at a screen scale >= 1, stretched
# TextureRects, a recorded --tex-use need) loses detail at once. Kept art at a screen scale < 1 is drawn smaller than its
# texels as often as not (My Dream Boyfriend: 1024 px viewport, every draw minified): plain weight.
W_UNREF, W_PLAIN, W_KEEP = 4.0, 1.0, 0.25


def _weight(t, S):
    if not t.refd:
        return W_UNREF
    if (t.keep and S >= 1) or t.mag or t.need > 0:
        return W_KEEP
    return W_PLAIN


def _too_big(t, sc=None):
    sw, sh = t.stored(sc)
    return max(sw, sh) > t.max_side or (not t.pow2 and sw * sh > MAX_PX)


CUT_SAVE = 0.875           # a budget step must free at least 1/8 of the texture's RAM (not just its 1 KB CLUT)


def _big_cap(t, S, log):
    """BIG_PX: a texture over it whose drawn size (a recorded --tex-use need, else the screen scale S) is at most BIG_DRAWN px
    goes down to BIG_PX pixels, not below that drawn scale; nearest tile/region art to a whole fraction (cells on whole texels)."""
    sw, sh = t.stored()
    if sw * sh <= BIG_PX:
        return
    drawn = t.need if t.need > 0 else S
    if drawn * max(t.w, t.h) > BIG_DRAWN:
        return
    cap = math.sqrt(BIG_PX / float(t.w * t.h))
    if t.filter == "nearest" and (t.tiles or t.regions):
        cap = 1.0 / math.ceil(1.0 / cap - 1e-6)    # (no rounding margin: 2048x1024 at 1/2 is BIG_PX exactly)
    else:
        cap *= 0.998                                # (stored() rounds up)
    cap = max(cap, drawn)
    if cap >= min(t.sc, 1.0):
        return
    snapped = snap_sc(t, cap, down=True)
    t.sc = snapped if snapped >= drawn * 0.999 else cap
    log({"tex": t.res, "why": "big>%d px" % BIG_PX, "sc": round(t.sc, 4)})


def next_cut(t):
    """The largest stored scale under the current one that saves texture RAM (pcore pads every 512 px tile to power-of-two
    sides, so most smaller sizes cost the same and only lose detail), snapped down to t.regions' grid; None: nothing left."""
    cur = min(t.sc, 1.0)
    goal = t.bytes() * CUT_SAVE
    lo = cur
    while True:
        lo *= 0.9
        if max(t.stored(lo)) <= 8:
            return None
        if t.bytes(lo) <= goal:
            break
    hi = min(cur, lo / 0.9)
    for _ in range(24):                     # bytes(lo) <= goal < bytes(hi): the largest lo that saves enough
        mid = (lo + hi) / 2
        if t.bytes(mid) <= goal:
            lo = mid
        else:
            hi = mid
    s = snap_sc(t, lo, down=True)
    return s if s < cur and t.bytes(s) <= goal else lo


def plan(texs, S, budget, log, sets=None):
    """Set t.sc for every texture: scale rule (screen scale S; magnified uses keep more: keep/mag/tex3d 1, a recorded
    need from --tex-use), the size caps (MAX_SIDE / MAX_PX), then the budget pass in PSP texture RAM
    (Tex.bytes): the texture with the largest bytes x _weight steps down to its next RAM-saving size until the total fits.
    A recorded need (--tex-use) is a floor: no texture is cut below the scale its recorded draw needs while any other
    cut is left (Project Kat 12-19: 678 textures, 332 MB at full size, cut the drawn title CG to half its screen size).
    sets: the resident sets (lists of Tex loaded together: a scene with its deps + the autoloads, Importer.tex_sets);
    each must fit the budget minus reserve() (room for the textures no set names, loaded by path at run time), the rest
    the runtime unloads by LRU (res.c). None: one set of every texture (the whole game resident).
    Returns the modelled resident peak (largest set + reserve)."""
    ins = None if sets is None else {id(t) for s in sets for t in s}
    for t in texs:
        if t.err:
            continue
        if S >= 1 or t.keep or t.tex3d or (t.mag and max(t.w, t.h) <= 256):
            t.sc = 1.0
        elif t.need > S and t.filter == "nearest":
            # nearest art at a recorded need: a whole fraction (1, 1/2, 1/3 ...) so atlas / tile cells keep whole texels
            # (Warm Like Flesh's lab tile atlas at 0.808: neighbour tiles' edge texels drew a grid on the black wall)
            t.sc = 1.0 / max(1, math.floor(1.0 / min(1.0, t.need) + 1e-6))
        else:
            t.sc = snap_sc(t, min(1.0, max(S, t.need)))
        if t.tiles and t.need > S and t.sc > S and max(t.stored()) > TILE and max(t.stored(S)) <= TILE:
            # a tile atlas that fits one pcore tile (512 px) at the screen scale stays in one: the cells of a multi-tile
            # texture bind per tile, so a TileMap's batch breaks on nearly every cell (Warm Like Flesh's lab atlas at a
            # recorded need of 0.808, 768x1120 stored -> 621x905: canvas 2.4 -> 9.8 ms/frame on PPSSPP, texq 12-19)
            cap = TILE / float(max(t.w, t.h))
            if t.filter == "nearest":
                cap = 1.0 / math.ceil(1.0 / cap - 1e-6)
            t.sc = max(S, snap_sc(t, cap, down=True) if cap > S else S)
            if max(t.stored()) > TILE:
                t.sc = S
        if (ins is not None and id(t) not in ins and t.need <= 0 and not (t.tex3d or t.mag or t.keep or t.tiles or t.regions)):
            # loaded by path at run time (no resident set names it; or unreferenced): its drawn size is unknown, so it is stored with at
            # most the screen's pixel count unless a recorded draw (--tex-use) asks for more (Project Kat: 1920x1080 CGs
            # drawn full screen -> 481x271, 610x1080 busts drawn 152x270 -> 271x481, was 0.75 x their size: 457x810)
            a = DYN_PX / float(max(1, t.w * t.h))
            if a < min(t.sc, 1.0) ** 2:
                t.sc = snap_sc(t, math.sqrt(a) * 0.998, down=True)   # (stored() rounds up)
                log({"tex": t.res, "why": "dyn>screen px", "sc": round(t.sc, 4)})
        if ins is not None and not (t.mag or t.tex3d):
            _big_cap(t, S, log)
        while _too_big(t) and t.sc > 1e-6:
            why = "side>%d" % t.max_side if max(t.stored()) > t.max_side else "px>%d" % MAX_PX
            # snapped half (region edges on whole texels) unless snapping cannot go that low (floor is 1/g): then the plain
            # half, so sc always shrinks (the snap used to undo the fallback halving: endless loop on wide strips).
            # Not pow2: straight to the cap first (a 1500 px strip keeps 4096/1500, not 1/2)
            nsc = (t.sc if t.sc < 1 else 1.0) * 0.5
            if not t.pow2:
                cap = min(t.max_side / float(max(t.w, t.h)), math.sqrt(MAX_PX / float(t.w * t.h))) * 0.998
                if cap < min(t.sc, 1.0) and not _too_big(t, cap):
                    nsc = max(nsc, cap)
            snapped = snap_sc(t, nsc, down=True)
            t.sc = snapped if snapped <= nsc else nsc
            log({"tex": t.res, "why": why, "sc": round(t.sc, 4)})
    live = [t for t in texs if not t.err]
    for t in live:
        t.scf = min(t.sc, 1.0)
    cost = {id(t): t.bytes() for t in live}
    if sets is None:
        sets = [live]
    sets = [[t for t in s if not t.err] for s in sets]
    sets = [s for s in sets if s] or [[]]
    res = reserve(live, sets, budget)
    cap = budget - res
    of = collections.defaultdict(list)            # id(tex) -> indexes of the sets holding it
    for k, s in enumerate(sets):
        for t in s:
            of[id(t)].append(k)
    total = [sum(cost[id(t)] for t in s) for s in sets]
    steps = 0
    done, floor, floor_on, stuck = set(), set(), True, set()
    while steps < 10000:
        over = [k for k in range(len(sets)) if total[k] > cap and k not in stuck]
        if not over:
            break
        k = max(over, key=lambda k: total[k])
        cand = max((t for t in sets[k] if id(t) not in done and id(t) not in floor),
                   key=lambda t: cost[id(t)] * _weight(t, S), default=None)
        if cand is None:
            if not floor_on or not any(id(t) in floor for t in sets[k]):
                stuck.add(k)                 # this set is at its smallest
                continue
            floor, floor_on = set(), False   # everything else is at its smallest: recorded textures go below their need
            continue
        nsc = next_cut(cand)
        if nsc is None:
            done.add(id(cand))
            continue
        if floor_on and cand.need > 0 and (nsc < cand.need * 0.999 or cand.filter == "nearest"):
            # (recorded nearest art keeps its whole-fraction scale: any cut would put its cells on fractional texels)
            floor.add(id(cand))
            continue
        cand.sc = nsc
        b = cand.bytes()
        for j in of[id(cand)]:
            total[j] += b - cost[id(cand)]
        cost[id(cand)] = b
        steps += 1
        log({"tex": cand.res, "why": "budget", "sc": round(cand.sc, 4), "total": total[k]})
    return max(total) + res


RESERVE = 0.25          # share of the budget kept for textures no resident set names (loaded by path at run time)
DYN_PX = 480 * 272      # ... their stored pixel cap (plan(): drawn size unknown, at most full screen)
RESERVE_N = 4           # ... about as many as a scene shows at once (Kat: a CG and its busts)


def reserve(live, sets, budget):
    """Texture RAM left beside every resident set for the referenced textures outside all sets (a script loads them by
    a built path: Project Kat's busts "res://assets/img/bust/" + id + "/" + mood + ".png"): the RESERVE_N largest at
    their scale, at most RESERVE of the budget. 0 when the sets hold every texture (sets=None)."""
    ins = {id(t) for s in sets for t in s}
    out = sorted((t.bytes() for t in live if id(t) not in ins and t.refd), reverse=True)
    return min(int(budget * RESERVE), sum(out[:RESERVE_N]))


REQ_PSNR = 34.0         # requantize(): below this the 8-bit copy is visibly posterised: stay RGBA


def requantize(im, ncol):
    """RGBA image with at most ncol colours (adaptive, no dither: dithered pixel art shimmers when scrolled), or None when
    its PSNR against im is under REQ_PSNR (visible banding; the caller keeps full colour)."""
    im = im.convert("RGBA")
    try:
        q = im.quantize(colors=ncol, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE).convert("RGBA")
    except (ValueError, OSError):
        return None
    if q.getcolors(256) is None:
        return None
    d = ImageChops.difference(im, q)
    h = d.histogram()
    n = im.size[0] * im.size[1] * 4
    se = sum(v * v * c for k in range(4) for v, c in enumerate(h[k * 256:(k + 1) * 256]))
    if se and 10 * math.log10(255 * 255 * n / float(se)) < REQ_PSNR:
        return None
    return q


P256_PSNR = 38.0        # palette256(): under this the picture stays full colour
P256_MIN = 128 * 128    # texels: a smaller picture is not worth the palette
P256_SEMI = 40          # palette entries for soft edges beside opaque pixels


def _pixels(im):
    return im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata()


def _premul(im):
    a = im.getchannel("A")
    return Image.merge("RGBA", [ImageChops.multiply(c, a) for c in im.convert("RGB").split()] + [a])


def palette256(im):
    """RGBA image with at most 256 colours, close enough not to be told from im (PSNR of what is seen: colour x alpha), else
    None. The opaque pixels choose their colours alone (median cut + k-means), soft edges get P256_SEMI entries of their own:
    the octree of requantize() spends most of its colours on alpha levels and on the colours under clear pixels."""
    im = im.convert("RGBA")
    a = im.getchannel("A")
    h, n, none = a.histogram(), im.size[0] * im.size[1], Image.Dither.NONE
    clear, opaque = h[0], h[255]
    soft = n - clear - opaque
    semi = 0 if not soft else min(P256_SEMI, soft) if opaque else 256 - (1 if clear else 0)
    out = Image.new("RGBA", im.size, (0, 0, 0, 0))
    try:
        if opaque:
            rgb, k, m = im.convert("RGB"), 256 - (1 if clear else 0) - semi, a.point([0] * 255 + [255])
            votes = rgb
            if opaque < n:
                px = [p for p, q in zip(_pixels(rgb), _pixels(m)) if q]
                votes = Image.new("RGB", (len(px), 1))
                votes.putdata(px)
            pal = votes.quantize(k, method=Image.Quantize.MEDIANCUT, kmeans=2, dither=none)
            q = pal if votes is rgb else rgb.quantize(palette=pal, dither=none)
            out.paste(q.convert("RGB").convert("RGBA"), (0, 0), m)
        if soft:
            m = a.point([0] + [255] * 254 + [0])
            px = [p for p, q in zip(_pixels(im), _pixels(m)) if q]
            s = Image.new("RGBA", (len(px), 1))
            s.putdata(px)
            it = iter(_pixels(s.quantize(semi, method=Image.Quantize.FASTOCTREE, kmeans=2, dither=none).convert("RGBA")))
            out.putdata([next(it) if q else p for p, q in zip(_pixels(out), _pixels(m))])
    except (ValueError, OSError):
        return None
    if out.getcolors(256) is None:
        return None
    h = ImageChops.difference(_premul(im), _premul(out)).histogram()
    se = sum(v * v * c for k in range(4) for v, c in enumerate(h[k * 256:(k + 1) * 256]))
    if se and 10 * math.log10(255 * 255 * n * 4 / float(se)) < P256_PSNR:
        return None
    return out


def refill(texs, S, slack, log):
    """After write(): the budget model is pessimistic (a resampled smooth 8-bit source counts as RGBA8888 but often
    re-palettes, 16-bit picks are known only after resampling), so real texture RAM can end well under the budget
    (Project Kat 12-19: 14 of 25 MB). Spend that slack giving budget-cut textures back their scale, protected ones first
    (_weight: recorded / magnified, then plain, then unreferenced), each the largest scale up to Tex.scf whose modelled
    growth fits. Returns the textures to write again (sc raised)."""
    out = []
    cut = [t for t in texs if not t.err and t.scf is not None and t.sc < t.scf * 0.999]
    for t in sorted(cut, key=lambda t: (_weight(t, S), t.bytes())):
        now = t.bytes()
        if t.bytes(t.scf) - now <= slack:
            s = t.scf
        else:
            lo, hi = t.sc, t.scf
            for _ in range(20):
                mid = (lo + hi) / 2
                if t.bytes(mid) - now <= slack:
                    lo = mid
                else:
                    hi = mid
            s = snap_sc(t, lo, down=True)
            if t.bytes(s) - now > slack:
                s = lo
        if s <= t.sc * 1.05:
            continue
        grow = t.bytes(s) - now
        slack -= grow
        log({"tex": t.res, "why": "refill", "sc": round(s, 4), "slack": slack})
        t.sc, t.fmt = s, None
        out.append(t)
    return out


def _to_palette(im):
    cols = im.getcolors(256)
    if cols is None:
        return None
    colors = [c for _, c in cols]
    idx = {c: i for i, c in enumerate(colors)}
    data = bytes(idx[p] for p in im.getdata())
    p = Image.frombytes("P", im.size, data)
    flat = []
    for c in colors:
        flat += list(c)
    p.putpalette(flat, rawmode="RGBA")
    return p


MAX_REGIONS = 20000


def resample(t, im, sw, sh, flt=None):
    """Resize to (sw, sh); with t.regions every region is resized on its own into its stored rect (no filter footprint
    reaching into the neighbouring tile). Regions are pasted largest first, so single cells win over spans."""
    if flt is None:
        flt = Image.BOX if t.filter == "nearest" else Image.LANCZOS
    out = im.resize((sw, sh), flt)
    if not t.regions or len(t.regions) > MAX_REGIONS:
        return out
    kx, ky = sw / float(t.w), sh / float(t.h)
    for x, y, w, h in sorted(t.regions, key=lambda r: (-r[2] * r[3], r)):
        if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > t.w or y + h > t.h or (w, h) == (t.w, t.h):
            continue
        x0, y0 = int(round(x * kx)), int(round(y * ky))
        x1, y1 = max(x0 + 1, int(round((x + w) * kx))), max(y0 + 1, int(round((y + h) * ky)))
        x1, y1 = min(x1, sw), min(y1, sh)
        if x1 <= x0 or y1 <= y0:
            continue
        out.paste(im.crop((x, y, x + w, y + h)).resize((x1 - x0, y1 - y0), flt), (x0, y0))
    return out


def bleed(im, radii=(1, 2, 4, 8)):
    """Transparent texels (alpha 0) take the colour of the visible texels around them (premultiplied box blur,
    smallest radius that reaches one); alpha is unchanged. Bilinear sampling at sprite edges then mixes in the
    sprite's own colour instead of the black of (0,0,0,0) texels: no dark halos. RGBA in, RGBA out."""
    alpha = im.getchannel("A")
    if alpha.getextrema()[0] > 0:
        return im
    pm = im.convert("RGBa")
    fill = None
    for r in reversed(radii):                           # widest first, then nearer colours paste over
        bl = pm.filter(ImageFilter.BoxBlur(r)).convert("RGBA")
        m = bl.getchannel("A").point(lambda v: 255 if v else 0)
        if fill is None:
            fill = Image.new("RGBA", im.size, (0, 0, 0, 0))
        fill.paste(bl, (0, 0), m)
    vis = alpha.point(lambda v: 255 if v else 0)
    fill.paste(im, (0, 0), vis)                          # visible texels unchanged
    fill.putalpha(alpha)
    return fill


def write(t, outpath):
    im = t.img
    sw, sh = t.stored()
    if (sw, sh) != (t.w, t.h):
        im = resample(t, im, sw, sh)
    if t.bleed:
        b = bleed(im)
        # an 8-bit palette texture stays 8-bit: bleeding that needs more than 256 colours is dropped
        if b is not im and not ((t.pal and (sw, sh) == (t.w, t.h)) and b.getcolors(256) is None):
            im = b
    t.sw, t.sh = sw, sh
    os.makedirs(os.path.dirname(outpath), exist_ok=True)
    pal = _to_palette(im) if t.pal or (sw, sh) != (t.w, t.h) else None
    if pal is None and (sw, sh) != (t.w, t.h) and (t.pal or (t.ncol is not None and t.ncol <= 256)) \
            and t.filter == "nearest":
        # an 8-bit nearest-filtered source resampled: the filter's in-between colours would make it RGBA8888 on the PSP
        # (4x the RAM of T8, and pred_fmt budgets it 8-bit): back to its colour class (<= 16 / <= 256) when that stays
        # close. Linear art keeps the filtered resample (budgeted full colour): re-paletting Leaftaker's 60-colour
        # BGDoorOpen (art_stats "hard") at 0.42 passed PSNR 34 with 23 octree colours = posterised + grainy (texq 12-19)
        q = requantize(im, 16 if t.ncol is not None and t.ncol <= 16 else 256)
        if q is None and t.filter == "nearest":
            # budgeted as 8-bit (pred_fmt): nearest picks keep the source palette exactly (bleeding is not applied here:
            # nearest-filtered art is never bled, hard art has no soft edges to bleed)
            q = resample(t, t.img.convert("RGBA"), sw, sh, Image.NEAREST)
            if _unify_clear(q).getcolors(256) is None:
                q = None
        if q is not None:
            im = q
            pal = _to_palette(im)
    if pal is None and t.filter == "nearest" and sw * sh >= P256_MIN:
        # pixel art resampled to a fraction: the in-between colours again, now of a source with more than 256. As full colour
        # it takes 2-4x the RAM, twice when a screen effect keeps a recoloured copy of it, in blocks of up to 1 MB that a
        # Slim's heap no longer has after some minutes: stored at a quarter of its size then (Ravenhaul's landscape)
        q = palette256(im)
        if q is not None:
            im = q
            pal = _to_palette(im)
    t.fmt = psp_fmt(im)
    if pal is not None:
        pal.save(outpath, optimize=True)
        t.pal = True
    else:
        t.pal = False
        im.save(outpath, optimize=False, compress_level=6)
    t.img = None
    return os.path.getsize(outpath)


def import_flags(imp_cfg, g3, project_filter):
    """(filter, repeat) from a parsed .import file (dict section->dict) and the project default."""
    params = imp_cfg.get("params", {})
    if g3:
        f = params.get("flags/filter")
        filt = "linear" if f is None or f else "nearest"
        if f is None and project_filter:
            filt = project_filter
        rep = params.get("flags/repeat", 0)                       # 0, 1 enabled, 2 mirrored
        rep = 2 if rep == 2 and rep is not True else bool(rep)
        return filt, rep
    return project_filter or "linear", False
