"""Build the PSPURP pixel wordmark PNGs used in the app header.

Same art as the PSPURP launcher's top bar (pspurp-launcher tools/mkicons.py topbar_wordmark()): the brand 8x11
letters of assets/brand/lockup.py at 1.5x as a hand-made 12x17 bitmap (3 px stems/bars), "PSP" cream/lavender,
"URP" purple, 2 px dark drop shadow, 1 px dark outline. Writes pspurp/assets/wordmark-1x.png (91x21) and
wordmark-2x.png (nearest-neighbour 2x). Pixel-art rule: integer scaling only.

    python packaging/make_wordmark.py [out_dir]
"""
from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "pspurp" / "assets"

F811 = {
    'P': ['1111111.', '11111111', '11....11', '11....11', '11....11', '11111111', '1111111.', '11......', '11......', '11......', '11......'],
    'S': ['.1111111', '11111111', '11......', '11......', '11111111', '.1111111', '......11', '......11', '......11', '11111111', '1111111.'],
    'U': ['11....11'] * 9 + ['11111111', '.111111.'],
    'R': ['1111111.', '11111111', '11....11', '11....11', '11....11', '11111111', '1111111.', '11..11..', '11...11.', '11....11', '11....11'],
}
COLW = (2, 1, 1, 2, 2, 1, 1, 2)          # 8 source columns -> 12 px
ROWH = (2, 1, 2, 1, 2, 1, 2, 2, 1, 2, 1)  # 11 source rows -> 17 px
R_LEG = ['111...111...', '111....111..', '111.....111.', '111......111', '111......111', '111......111']
CREAM = (216, 198, 255)
LAV = (143, 92, 255)
SHADOW = (74, 42, 138)
OUTLINE = (20, 8, 30)


def glyph15(c: str) -> list[str]:
    rows: list[str] = []
    for j, r in enumerate(F811[c]):
        rows += [''.join(ch * COLW[i] for i, ch in enumerate(r))] * ROWH[j]
    if c == 'R':
        rows[11:] = R_LEG
    return rows


def wordmark() -> Image.Image:
    """The 1x wordmark (91x21 RGBA): 12x17 letters at (1,1), shadow at (3,3), then a 1 px outline around both."""
    word, gw, gh, gap, sd = "PSPURP", 12, 17, 3, 2
    w = len(word) * gw + (len(word) - 1) * gap
    W, H = w + sd + 2, gh + sd + 2
    letters = []
    for k, c in enumerate(word):
        for j, r in enumerate(glyph15(c)):
            for i, b in enumerate(r):
                if b == '1':
                    letters.append((k * (gw + gap) + i, j, CREAM if k < 3 else LAV))
    px: dict[tuple[int, int], tuple[int, int, int]] = {}
    for x, y, _ in letters:
        px[(x + 1 + sd, y + 1 + sd)] = SHADOW
    for x, y, col in letters:
        px[(x + 1, y + 1)] = col
    ring = set()
    for (x, y) in px:
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                q = ((x + dx) % W, (y + dy) % H)
                if q not in px:
                    ring.add(q)
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    for (x, y), col in px.items():
        img.putpixel((x, y), (*col, 255))
    for q in ring:
        img.putpixel(q, (*OUTLINE, 255))
    return img


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT
    out.mkdir(parents=True, exist_ok=True)
    wm = wordmark()
    for k in (1, 2):
        wm.resize((wm.width * k, wm.height * k), Image.NEAREST).save(out / f"wordmark-{k}x.png", optimize=True)
    print("wordmark", wm.width, "x", wm.height, "->", out)


if __name__ == "__main__":
    main()
