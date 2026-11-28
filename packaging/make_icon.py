"""Draw the RPG Pocket app icon (original artwork): a blue tile, a white handheld with a pixel-art
sword on its screen. Writes rpg_pocket/assets/icon-256.png, icon-512.png and icon.ico.

    python packaging/make_icon.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ACCENT = (59, 111, 224)       # theme accent #3b6fe0
ACCENT_DARK = (36, 72, 168)
SCREEN = (22, 30, 56)
WHITE = (250, 251, 255)
GREY = (196, 205, 224)

SWORD = [  # 12x12 pixel sword, '#' blade, 'g' guard, 'h' hilt, 'p' pommel
    "..........##",
    ".........###",
    "........###.",
    ".......###..",
    "......###...",
    ".g...###....",
    "..g.###.....",
    "...g##......",
    "...hg.g.....",
    "..h...g.....",
    ".p..........",
    "p...........",
]
COLORS = {"#": (230, 236, 250), "g": (247, 196, 72), "h": (170, 110, 60), "p": (247, 196, 72)}


def draw(size: int = 1024) -> Image.Image:
    s = size / 1024
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    # background tile with a vertical gradient
    grad = Image.new("RGBA", (size, size))
    gd = ImageDraw.Draw(grad)
    for y in range(size):
        t = y / (size - 1)
        c = tuple(int(ACCENT[i] * (1 - t) + ACCENT_DARK[i] * t) for i in range(3))
        gd.line([(0, y), (size, y)], fill=c + (255,))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([int(40 * s), int(40 * s), int(984 * s), int(984 * s)],
                                           radius=int(210 * s), fill=255)
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)

    # handheld body (wide, PSP-like) with a soft shadow
    body = [int(96 * s), int(300 * s), int(928 * s), int(724 * s)]
    sh = [body[0], body[1] + int(22 * s), body[2], body[3] + int(22 * s)]
    d.rounded_rectangle(sh, radius=int(200 * s), fill=(20, 40, 100, 110))
    d.rounded_rectangle(body, radius=int(200 * s), fill=WHITE)

    # screen
    scr = [int(300 * s), int(360 * s), int(724 * s), int(664 * s)]
    d.rounded_rectangle(scr, radius=int(28 * s), fill=SCREEN)

    # d-pad (left)
    cx, cy, arm, w = 196 * s, 512 * s, 62 * s, 40 * s
    d.rounded_rectangle([cx - w / 2, cy - arm, cx + w / 2, cy + arm], radius=int(10 * s), fill=GREY)
    d.rounded_rectangle([cx - arm, cy - w / 2, cx + arm, cy + w / 2], radius=int(10 * s), fill=GREY)

    # face buttons (right)
    bx, by, off, r = 828 * s, 512 * s, 52 * s, 22 * s
    for dx, dy in ((0, -off), (off, 0), (0, off), (-off, 0)):
        d.ellipse([bx + dx - r, by + dy - r, bx + dx + r, by + dy + r], fill=GREY)

    # pixel sword on the screen
    px = 20 * s
    ox = (scr[0] + scr[2]) / 2 - 6 * px
    oy = (scr[1] + scr[3]) / 2 - 6 * px
    for y, row in enumerate(SWORD):
        for x, ch in enumerate(row):
            if ch in COLORS:
                d.rectangle([ox + x * px, oy + y * px, ox + (x + 1) * px - 1, oy + (y + 1) * px - 1], fill=COLORS[ch])
    return img


def main() -> None:
    out = Path(__file__).resolve().parent.parent / "rpg_pocket" / "assets"
    out.mkdir(parents=True, exist_ok=True)
    big = draw(1024)
    for n in (256, 512):
        big.resize((n, n), Image.LANCZOS).save(out / f"icon-{n}.png", optimize=True)
    big.resize((256, 256), Image.LANCZOS).save(out / "icon.ico",
                                               sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("wrote", out)


if __name__ == "__main__":
    main()
