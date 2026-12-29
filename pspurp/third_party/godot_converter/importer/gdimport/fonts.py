"""Font bake (ARCH §1.6): TTF/OTF/WOFF -> 8-bit alpha atlas pages (<=512x512 PNG, mode L = coverage) + .lua metrics.

Metrics in stored px; glyph offsets are relative to the pen position on the baseline (xoff right, yoff down,
so a glyph top above the baseline has a negative yoff). The runtime divides by sc for logical units.
BMFont text .fnt files are converted without re-rasterising (sc = 1).
"""
import os
import re
import struct

from PIL import Image, ImageDraw, ImageFont

PAGE = 512
BASE_GLYPHS = [c for c in range(32, 127)] + [c for c in range(160, 256)]


def glyph_set(extra):
    """Codepoints to bake. Line/paragraph separators and other control/format characters are left out: they draw
    nothing, and Pillow 13 / FreeType 2.14 corrupts the heap measuring U+2029 with some fonts (Xolonium)."""
    import unicodedata
    s = set(BASE_GLYPHS)
    s.update(c for c in extra if c >= 32 and not 0xD800 <= c < 0xE000
             and unicodedata.category(chr(c)) not in ("Zl", "Zp", "Cc", "Cs"))
    return sorted(s)


def _pack(glyph_imgs):
    """Shelf packer -> list of (page_index, x, y) per glyph, list of page sizes."""
    order = sorted(range(len(glyph_imgs)), key=lambda i: -glyph_imgs[i].size[1] if glyph_imgs[i] else 0)
    pos = [None] * len(glyph_imgs)
    pages = []
    x = y = shelf = 0
    page = -1
    for i in order:
        im = glyph_imgs[i]
        if im is None:
            pos[i] = (0, 0, 0)
            continue
        w, h = im.size
        if page < 0 or x + w + 1 > PAGE:
            x = 0
            y += shelf + 1 if page >= 0 else 0
            shelf = 0
        if page < 0 or y + h + 1 > PAGE:
            page += 1
            pages.append([PAGE, 0])
            x = y = shelf = 0
        pos[i] = (page, x, y)
        x += w + 1
        shelf = max(shelf, h)
        pages[page][1] = max(pages[page][1], y + h + 1)
    return pos, pages


def font_cmap(path):
    """The code points a TTF / OTF maps to a glyph (cmap formats 4 and 12, the ones every font has); None: not readable."""
    try:
        with open(path, "rb") as fh:
            d = fh.read()
        u16, u32 = (lambda o: struct.unpack_from(">H", d, o)[0]), (lambda o: struct.unpack_from(">I", d, o)[0])
        base = u32(12) if d[:4] == b"ttcf" else 0
        cm = next(u32(r + 8) for r in range(base + 12, base + 12 + 16 * u16(base + 4), 16) if d[r:r + 4] == b"cmap")
        out, known = set(), False
        for i in range(u16(cm + 2)):
            plat, enc, t = u16(cm + 4 + 8 * i), u16(cm + 6 + 8 * i), cm + u32(cm + 8 + 8 * i)
            if not (plat == 0 or (plat == 3 and enc in (1, 10))):
                continue
            if u16(t) == 4:
                known, n = True, u16(t + 6) // 2
                for s in range(n):
                    end, start, delta, ro = u16(t + 14 + 2 * s), u16(t + 16 + 2 * (n + s)), u16(t + 16 + 2 * (2 * n + s)), t + 16 + 2 * (3 * n + s)
                    for c in range(start, min(end, 0xFFFE) + 1):
                        g = c if not u16(ro) else u16(ro + u16(ro) + 2 * (c - start)) if ro + u16(ro) + 2 * (c - start) + 2 <= len(d) else 0
                        if g and (g + delta) & 0xFFFF:
                            out.add(c)
            elif u16(t) == 12:
                known = True
                for g in range(u32(t + 12)):
                    a, b, gid = struct.unpack_from(">III", d, t + 16 + 12 * g)
                    out.update(range(a if gid else a + 1, min(b, 0x10FFFF) + 1))
        return out if known else None
    except (OSError, struct.error, StopIteration):
        return None


def bake(font_path, px, outline, cps, out_base, size=None, sc=None, int_adv=False, fallback=None):
    """Rasterise cps at px. Returns the metrics dict (without pages written paths prefix) and the page file names.

    size/sc: layout metrics (ascent, descent, advances) come from the font at its logical size (what Godot measures:
    FreeType size metrics, grid-fitted ascender/descender), scaled by sc into stored px, so layout matches the real
    engine even when the atlas is rasterised small. int_adv: round each advance (G3 DynamicFont, hinted).
    fallback: a font file for the code points this one has no glyph for (Godot 4 takes a system font)."""
    f = ImageFont.truetype(font_path, px)
    asc, desc = f.getmetrics()
    has = font_cmap(font_path) if fallback else None
    fb = fb_has = None
    if has is not None and any(cp not in has for cp in cps):
        fb, fb_has = ImageFont.truetype(fallback, px), font_cmap(fallback) or set()
    own_f, own_lf, fb_lf = f, None, None
    lf = None
    if size and sc and int(round(size)) != px:
        lf = ImageFont.truetype(font_path, int(round(size)))
        la, ld = lf.getmetrics()
        asc, desc = la * sc, ld * sc
    elif size and sc:
        lf = f
    own_lf = lf
    if fb:
        fb_lf = None if lf is None else fb if lf is f else ImageFont.truetype(fallback, int(round(size)))
    imgs, info = [], []
    for cp in cps:
        ch = chr(cp)
        f, lf = (fb, fb_lf) if fb and cp not in has and cp in fb_has else (own_f, own_lf)
        try:
            bbox = f.getbbox(ch, anchor="ls", stroke_width=outline)
            adv = f.getlength(ch)
            if lf is not None:
                la = lf.getlength(ch)
                adv = (round(la) if int_adv else la) * sc
        except Exception:                                         # noqa: BLE001 - glyph the font cannot draw
            imgs.append(None)
            info.append(None)
            continue
        x0, y0, x1, y1 = bbox
        w, h = x1 - x0, y1 - y0
        if w <= 0 or h <= 0:
            imgs.append(None)
            info.append((0, 0, 0, 0, adv))
            continue
        im = Image.new("L", (w, h), 0)
        ImageDraw.Draw(im).text((-x0, -y0), ch, font=f, fill=255, anchor="ls", stroke_width=outline, stroke_fill=255)
        imgs.append(im)
        info.append((x0, y0, w, h, adv))
    pos, pages = _pack(imgs)
    names = []
    for pi, (pw, ph) in enumerate(pages):
        page = Image.new("L", (pw, max(1, ph)), 0)
        for i, im in enumerate(imgs):
            if im is not None and pos[i][0] == pi:
                page.paste(im, (pos[i][1], pos[i][2]))
        name = "%s_p%d.png" % (os.path.basename(out_base), pi) if len(pages) > 1 else os.path.basename(out_base) + ".png"
        page.save(os.path.join(os.path.dirname(out_base), name), optimize=True)
        names.append(name)
    g = {}
    for cp, inf, p in zip(cps, info, pos):
        if inf is None:
            continue
        x0, y0, w, h, adv = inf
        g[cp] = [p[0] + 1, p[1], p[2], w, h, x0, y0, round(adv, 6)] if w else [0, 0, 0, 0, 0, 0, 0, round(adv, 6)]
    return {"ascent": round(asc, 6), "descent": round(desc, 6), "height": round(asc + desc, 6), "g": g}, names


_KV = re.compile(r'(\w+)=("[^"]*"|\S+)')


def bmfont(fnt_path, out_dir, out_name):
    """BMFont text .fnt -> metrics dict + copied pages (converted to PNG). Returns (meta, page names, px)."""
    meta = {"g": {}, "kern": {}}
    pages = {}
    px = 16
    base = 0
    lh = 0
    with open(fnt_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            tag = line.split(" ", 1)[0]
            kv = {k: v.strip('"') for k, v in _KV.findall(line)}
            if tag == "info":
                px = abs(int(kv.get("size", 16)))
            elif tag == "common":
                lh, base = int(kv.get("lineHeight", 0)), int(kv.get("base", 0))
            elif tag == "page":
                pages[int(kv["id"])] = kv["file"]
            elif tag == "char":
                cp = int(kv["id"])
                meta["g"][cp] = [int(kv.get("page", 0)) + 1, int(kv["x"]), int(kv["y"]), int(kv["width"]), int(kv["height"]),
                                 int(kv.get("xoffset", 0)), int(kv.get("yoffset", 0)) - base, int(kv.get("xadvance", 0))]
            elif tag == "kerning":
                meta["kern"]["%s,%s" % (kv["first"], kv["second"])] = int(kv["amount"])
    names = []
    for pid in sorted(pages):
        src = os.path.join(os.path.dirname(fnt_path), pages[pid])
        name = "%s_p%d.png" % (out_name, pid)
        im = Image.open(src).convert("RGBA")
        # coverage = alpha (white-on-transparent fonts) or luminance when the page is opaque
        a = im.getchannel("A")
        if a.getextrema() == (255, 255):
            a = im.convert("L")
        a.save(os.path.join(out_dir, name), optimize=True)
        names.append(name)
    meta.update({"ascent": base, "descent": max(0, lh - base), "height": lh})
    return meta, names, px


G3_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def g3_default(variant, out_dir, out_name):
    """Godot 3's built-in default theme font (a BitmapFont; data/g3_<variant>.{png,json}, variant lodpi|hidpi from
    gui/theme/use_hidpi) -> metrics dict + page, exactly as Godot 3 draws it: glyph at pen + (halign, valign - ascent).
    Returns (meta, page names, px = font height)."""
    import json
    import shutil
    with open(os.path.join(G3_FONT_DIR, "g3_%s.json" % variant)) as f:
        m = json.load(f)
    asc = m["ascent"]
    g = {}
    for cp, x, y, w, h, va, ha, adv in m["glyphs"]:
        g[cp] = [1, x, y, w, h, ha, va - asc, adv] if w > 0 and h > 0 else [0, 0, 0, 0, 0, 0, 0, adv]
    name = out_name + ".png"
    shutil.copyfile(os.path.join(G3_FONT_DIR, "g3_%s.png" % variant), os.path.join(out_dir, name))
    meta = {"ascent": asc, "descent": m["height"] - asc, "height": m["height"], "g": g, "kern": {}}
    return meta, [name], m["height"]


def g3_metrics(meta, variant, sc):
    """Give a TTF stand-in bake (stored px = sc * logical) the G3 default font's line metrics and advances,
    so text layout (line pitch, widths, wrapping, centering) matches Godot 3 while the shapes stay legible."""
    import json
    with open(os.path.join(G3_FONT_DIR, "g3_%s.json" % variant)) as f:
        m = json.load(f)
    meta["ascent"] = round(m["ascent"] * sc, 3)
    meta["descent"] = round((m["height"] - m["ascent"]) * sc, 3)
    meta["height"] = round(m["height"] * sc, 3)
    for cp, x, y, w, h, va, ha, adv in m["glyphs"]:
        if cp in meta["g"]:
            meta["g"][cp][7] = round(adv * sc, 3)
    return meta
def _decode_range(tok):
    """ResourceImporterImageFont::_decode_range: 'U+hex', '0xhex', quoted char, or decimal."""
    t = tok.strip()
    if t[:2] in ("U+", "u+", "0x", "0X"):
        return int(t[2:], 16)
    if len(t) == 3 and t[0] in "'\"" and t[2] in "'\"":
        return ord(t[1])
    return int(t)


def image_ranges(ranges):
    """character_ranges entries ("0-127", "U+00A0-U+00FF", "'a'-'z'", "65") -> code points in glyph-cell order."""
    out = []
    for r in ranges:
        r = str(r).strip()
        m = re.match(r"^('.'|\".\"|[^-\s]+)\s*(?:-\s*('.'|\".\"|[^-\s]+))?$", r)
        if not m:
            continue
        try:
            a = _decode_range(m.group(1))
            b = _decode_range(m.group(2)) if m.group(2) else a
        except ValueError:
            continue
        out.extend(range(a, b + 1))
    return out


def imagefont(png_path, opts, out_dir, out_name):
    """Godot 4 image font (importer "font_data_image", ResourceImporterImageFont) -> native-size metrics + the
    image itself as an RGBA page (glyphs keep their colours; the font colour modulates them). Glyph cell = (image -
    image_margin) / columns|rows, glyph = cell - character_margin; offset (0, -h/2) from the baseline, ascent and
    descent h/2 unless the 4.1+ options set them. Returns (meta, page names, fixed size = glyph height)."""
    im = Image.open(png_path).convert("RGBA")
    cols, rows = max(1, int(opts.get("columns", 1))), max(1, int(opts.get("rows", 1)))
    im_m = list(opts.get("image_margin") or [0, 0, 0, 0])
    ch_m = list(opts.get("character_margin") or [0, 0, 0, 0])
    cw = (im.width - im_m[0] - im_m[2]) // cols
    chh = (im.height - im_m[1] - im_m[3]) // rows
    w, h = cw - ch_m[0] - ch_m[2], chh - ch_m[1] - ch_m[3]
    yoff = int(-0.5 * h)                       # Vector2i(0, -0.5 * chr_height): truncated toward zero
    meta = {"g": {}, "kern": {}}
    for pos, cp in enumerate(image_ranges(opts.get("character_ranges") or [])):
        x, y = pos % cols, pos // cols
        meta["g"][cp] = [1, im_m[0] + cw * x + ch_m[0], im_m[1] + chh * y + ch_m[1], w, h, 0, yoff, w]
    asc = int(opts.get("ascent") or 0) or 0.5 * h
    desc = int(opts.get("descent") or 0) or 0.5 * h
    name = "%s_p0.png" % out_name
    im.save(os.path.join(out_dir, name), optimize=True)
    meta.update({"ascent": asc, "descent": desc, "height": asc + desc})
    return meta, [name], h
