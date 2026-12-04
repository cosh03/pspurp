"""Game images: XYZ decode, title-screen lookup, ICON0 (144x80) and PIC1 (480x272) generation."""
from __future__ import annotations

import io
import struct
import zlib
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

ICON0_SIZE = (144, 80)
PIC1_SIZE = (480, 272)
IMAGE_EXTS = (".png", ".bmp", ".xyz")
IMAGE_FOLDERS = ("Title", "Picture", "Panorama", "Backdrop", "GameOver", "Battle", "System", "CharSet",
                 "FaceSet", "ChipSet", "Monster", "Frame", "Battle2", "BattleCharSet", "BattleWeapon", "System2")

Box = tuple[int, int, int, int]  # x, y, width, height


def decode_xyz(data: bytes) -> Image.Image:
    """RPG Maker 2000 XYZ: 'XYZ1', u16 width, u16 height, zlib(768-byte palette + w*h indices)."""
    if data[:4] != b"XYZ1":
        raise ValueError("not an XYZ image")
    try:
        w, h = struct.unpack("<HH", data[4:8])
        raw = zlib.decompress(data[8:])
    except (struct.error, zlib.error) as e:
        raise ValueError("damaged XYZ image") from e
    if len(raw) < 768 + w * h:
        raise ValueError("truncated XYZ image")
    img = Image.frombytes("P", (w, h), raw[768:768 + w * h])
    img.putpalette(raw[:768])
    return img


def encode_xyz(img: Image.Image) -> bytes:
    """Encode a palette image as XYZ (for fixtures)."""
    p = img if img.mode == "P" else img.convert("P")
    pal = (p.getpalette() or [])[:768]
    pal += [0] * (768 - len(pal))
    return b"XYZ1" + struct.pack("<HH", *p.size) + zlib.compress(bytes(pal) + p.tobytes())


def image_size(path: Path) -> Optional[tuple[int, int]]:
    path = Path(path)
    try:
        if path.suffix.lower() == ".xyz":
            with open(path, "rb") as f:
                h = f.read(8)
            if h[:4] == b"XYZ1":
                return struct.unpack("<HH", h[4:8])
            return None
        with Image.open(path) as im:
            return im.size
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def load_image(path: Path) -> Image.Image:
    """Open PNG/BMP/XYZ as an RGB image. Transparent pixels become black."""
    path = Path(path)
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] == b"XYZ1":
        img = decode_xyz(data)
    else:
        try:
            img = Image.open(io.BytesIO(data))
            img.load()
        except (Image.DecompressionBombError, SyntaxError, struct.error) as e:
            raise ValueError("damaged or oversized picture") from e
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (0, 0, 0))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return img.convert("RGB")


def _find_resource(game_dir: Path, folder: str, name: str) -> Optional[Path]:
    d = None
    for c in Path(game_dir).iterdir():
        if c.is_dir() and c.name.lower() == folder.lower():
            d = c
            break
    if d is None:
        return None
    files = [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    if name:
        for p in files:
            if p.stem.lower() == name.lower() or p.name.lower() == name.lower():
                return p
        return None
    return files[0] if files else None


def find_title_screen(game_dir: Path, title_name: str = "") -> Optional[Path]:
    """The title screen picture: Title/<title_name> from the database, else the only/first Title image."""
    p = _find_resource(game_dir, "Title", title_name)
    if p is None and title_name:
        p = _find_resource(game_dir, "Title", "")
    return p


def list_game_images(game_dir: Path) -> list[Path]:
    """Every picture of the game the user could pick an icon from, title screens first."""
    game_dir = Path(game_dir)
    by_folder = {c.name.lower(): c for c in game_dir.iterdir() if c.is_dir()}
    out = []
    for f in IMAGE_FOLDERS:
        d = by_folder.get(f.lower())
        if d:
            out += sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS)
    return out


def _clamp_box(img: Image.Image, box: Box) -> tuple[int, int, int, int]:
    x, y, w, h = box
    x = max(0, min(x, img.width - 1))
    y = max(0, min(y, img.height - 1))
    w = max(1, min(w, img.width - x))
    h = max(1, min(h, img.height - y))
    return x, y, x + w, y + h


def default_icon_box(size: tuple[int, int]) -> Box:
    """Largest centred 144:80 box (for a 320x240 title: 320x178, like brand.sh)."""
    w, h = size
    target = ICON0_SIZE[0] / ICON0_SIZE[1]
    if w / h > target:
        bw, bh = round(h * target), h
    else:
        bw, bh = w, round(w / target)
    return (w - bw) // 2, (h - bh) // 2, bw, bh


def make_icon0(img: Image.Image, box: Optional[Box] = None) -> Image.Image:
    box = box or default_icon_box(img.size)
    return img.convert("RGB").crop(_clamp_box(img, box)).resize(ICON0_SIZE, Image.LANCZOS)


def make_pic1(img: Image.Image) -> Image.Image:
    """Fit the image to 272 px high, centred on black 480x272 (brand.sh: -resize x272 -extent 480x272)."""
    img = img.convert("RGB")
    scale = min(PIC1_SIZE[0] / img.width, PIC1_SIZE[1] / img.height)
    nw, nh = max(1, round(img.width * scale)), max(1, round(img.height * scale))
    resized = img.resize((nw, nh), Image.LANCZOS)
    bg = Image.new("RGB", PIC1_SIZE, (0, 0, 0))
    bg.paste(resized, ((PIC1_SIZE[0] - nw) // 2, (PIC1_SIZE[1] - nh) // 2))
    return bg


def is_flat(img: Image.Image, spread: int = 6) -> bool:
    """One colour all over (a blank main menu whose real picture is a movie or a shader): no use as a cover."""
    small = img.convert("RGB").resize((32, 18))
    return all(hi - lo <= spread for lo, hi in small.getextrema())


def text_card(title: str, size: tuple[int, int]) -> Image.Image:
    """Plain fallback picture with the game title, when the game has no title screen."""
    img = Image.new("RGB", size, (24, 28, 48))
    d = ImageDraw.Draw(img)
    fs = max(10, size[1] // 5)
    try:
        font = ImageFont.load_default(size=fs)
    except TypeError:
        font = ImageFont.load_default()
    words, lines, cur = title.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font) > size[0] - 12 and cur:
            lines.append(cur)
            cur = w
        else:
            cur = t
    if cur:
        lines.append(cur)
    lines = lines[:3] or [""]
    lh = fs + 4
    y = (size[1] - lh * len(lines)) // 2
    for ln in lines:
        tw = d.textlength(ln, font=font)
        d.text(((size[0] - tw) / 2, y), ln, fill=(235, 235, 245), font=font)
        y += lh
    return img


def to_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
