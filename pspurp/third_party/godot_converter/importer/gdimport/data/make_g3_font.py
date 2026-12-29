"""Extract Godot 3's built-in default theme fonts (BitmapFont, scene/resources/default_theme/font_{lodpi,hidpi}.inc,
Godot 3.2-3.6, MIT) into g3_<name>.png (mode L coverage) + g3_<name>.json (height, ascent, glyphs).
usage: python3 -I make_g3_font.py <dir with font_lodpi.inc font_hidpi.inc> [out dir = this dir]
Glyph rows: [cp, x, y, w, h, valign, halign, advance]; Godot draws a glyph at pen + (halign, valign - ascent)."""
import io
import json
import os
import re
import sys

from PIL import Image


def extract(inc_path, name, out_dir):
    src = open(inc_path).read()
    ints = {k: int(v) for k, v in re.findall(r"_(\w+)=(-?\d+);", src)}
    pre = "_%s_font_" % name
    rects = re.search(r"charrects\[\d+\]\[8\]=\{(.*?)\};", src, re.S).group(1)
    rows = [[int(x) for x in r.split(",")] for r in re.findall(r"\{([-\d,\s]+)\}", rects)]
    data = re.search(r"img_data\[\d+\]=\{(.*?)\};", src, re.S).group(1)
    png = bytes(int(x) for x in re.findall(r"\d+", data))
    im = Image.open(io.BytesIO(png))
    im.load()
    rgba = im.convert("RGBA")
    a = rgba.getchannel("A")
    if a.getextrema() == (255, 255):
        a = rgba.convert("L")
    a.save(os.path.join(out_dir, "g3_%s.png" % name), optimize=True)
    glyphs = [[r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]] if r[3] > 0 and r[4] > 0 else
              [r[0], 0, 0, 0, 0, r[5], r[6], r[7]] for r in rows]
    meta = {"height": ints[pre[1:] + "height"], "ascent": ints[pre[1:] + "ascent"], "mode": im.mode,
            "size": list(im.size), "glyphs": sorted(glyphs)}
    with open(os.path.join(out_dir, "g3_%s.json" % name), "w") as f:
        json.dump(meta, f, separators=(",", ":"))
    return meta


if __name__ == "__main__":
    d = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else os.path.dirname(os.path.abspath(__file__))
    for n in ("lodpi", "hidpi"):
        m = extract(os.path.join(d, "font_%s.inc" % n), n, out)
        print(n, m["height"], m["ascent"], m["mode"], m["size"], len(m["glyphs"]))
