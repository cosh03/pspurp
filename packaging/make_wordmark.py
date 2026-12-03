"""Build the PSPURP pixel wordmark PNGs used in the app header.

Same art as assets/brand/lockup.py wordmark(): chunky 8x11 "PSPURP", "PSP" cream/lavender, "URP" purple, dark
drop shadow, 1 px dark outline. Writes pspurp/assets/wordmark-1x.png (61x14) and wordmark-2x.png (nearest-
neighbour 2x). Pixel-art rule: integer scaling only.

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
    'U': ['11....11', '11....11', '11....11', '11....11', '11....11', '11....11', '11....11', '11....11', '11....11', '11111111', '.111111.'],
    'R': ['1111111.', '11111111', '11....11', '11....11', '11....11', '11111111', '1111111.', '11..11..', '11...11.', '11....11', '11....11'],
}
CREAM = (216, 198, 255)
LAV = (143, 92, 255)
SHADOW = (74, 42, 138)
OUTLINE = (20, 8, 30)


def wordmark() -> Image.Image:
    """The 1x wordmark (61x14 RGBA): letters at (1,1), shadow at (2,2), then a 1 px outline around both."""
    word = "PSPURP"
    w, h = 10 * len(word) - 2 + 3, 11 + 3
    px: dict[tuple[int, int], tuple[int, int, int]] = {}
    letters = []
    for k, c in enumerate(word):
        for j, row in enumerate(F811[c]):
            for i, b in enumerate(row):
                if b == '1':
                    letters.append((10 * k + i, j, CREAM if k < 3 else LAV))
    for x, y, _ in letters:
        px[(x + 2, y + 2)] = SHADOW
    for x, y, col in letters:
        px[(x + 1, y + 1)] = col
    # outline: 8-neighbour ring (wrapping like np.roll in lockup.py; nothing reaches the edges anyway)
    ring = set()
    for (x, y) in px:
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                q = ((x + dx) % w, (y + dy) % h)
                if q not in px:
                    ring.add(q)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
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
