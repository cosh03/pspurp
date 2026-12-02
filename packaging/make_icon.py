"""Rebuild the app icons from the PSPURP brand set (assets/brand/).

16/32/48/64 are the hand-made phoenix sizes; 128/256/512 are integer nearest-neighbour upscales of the 64
(never smooth scaling). Writes pspurp/assets/icon-<n>.png, icon.ico (16-256) and logo-horizontal.png.

    python packaging/make_icon.py
"""
from __future__ import annotations

import shutil
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
BRAND = ROOT / "assets" / "brand"
OUT = ROOT / "pspurp" / "assets"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    icons = {n: Image.open(BRAND / f"phoenix-{n}.png").convert("RGBA") for n in (16, 32, 48, 64)}
    for k in (2, 4, 8):
        icons[64 * k] = icons[64].resize((64 * k, 64 * k), Image.NEAREST)
    for n, im in icons.items():
        im.save(OUT / f"icon-{n}.png", optimize=True)
    ico = (16, 32, 48, 64, 128, 256)
    icons[256].save(OUT / "icon.ico", format="ICO", sizes=[(n, n) for n in ico],
                    append_images=[icons[n] for n in ico[:-1]])
    shutil.copy(BRAND / "pspurp-logo-horizontal.png", OUT / "logo-horizontal.png")
    print("wrote", OUT)


if __name__ == "__main__":
    main()
