"""EasyRPG engine extensions per game.

Classic RPG_RT only shows 8-bit (paletted) images. EasyRPG refuses anything deeper (24/32-bit PNG or BMP,
PNG with an alpha channel) unless "EasyRPG Extensions" or the Maniac Patch is on, and draws a grey
checkerboard instead. Games made with the Steam edition of RPG Maker 2003 often use such images (e.g. a
soft-edged flashlight overlay), so on PC they work and on the PSP they break. The engine reads the switch
from ``EasyRPG.ini`` in the game folder: ``[Patch] EasyRPG=1``.
"""
from __future__ import annotations

import re
import struct
from pathlib import Path

IMAGE_DIRS = ("Backdrop", "Battle", "Battle2", "BattleCharSet", "BattleWeapon", "CharSet", "ChipSet", "FaceSet",
              "Frame", "GameOver", "Monster", "Panorama", "Picture", "System", "System2", "Title")
INI_NAME = "EasyRPG.ini"


def image_bpp(path: Path) -> int:
    """Bits per pixel the engine sees for a PNG/BMP (0 = unknown/other format)."""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
    except OSError:
        return 0
    if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        depth, ctype = head[24], head[25]
        if ctype == 3:            # palette
            return depth
        channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(ctype, 1)
        return depth * channels
    if head[:2] == b"BM" and len(head) >= 30:
        return struct.unpack("<H", head[28:30])[0]
    return 0


def deep_color_images(game_dir: Path, limit: int = 50) -> list[Path]:
    """Images the classic engine would refuse (more than 8 bits per pixel)."""
    out: list[Path] = []
    game_dir = Path(game_dir)
    try:
        dirs = [d for d in game_dir.iterdir() if d.is_dir() and d.name.lower() in {n.lower() for n in IMAGE_DIRS}]
    except OSError:
        return out
    for d in dirs:
        for p in sorted(d.iterdir()):
            if p.suffix.lower() in (".png", ".bmp") and image_bpp(p) > 8:
                out.append(p)
                if len(out) >= limit:
                    return out
    return out


def _ini_path(game_dir: Path) -> Path:
    for p in Path(game_dir).iterdir():
        if p.is_file() and p.name.lower() == INI_NAME.lower():
            return p
    return Path(game_dir) / INI_NAME


def extensions_enabled(game_dir: Path) -> bool:
    p = _ini_path(game_dir)
    if not p.is_file():
        return False
    text = p.read_text("utf-8", "replace")
    m = re.search(r"(?ims)^\[patch\]\s*$(.*?)(?=^\[|\Z)", text)
    return bool(m and re.search(r"(?im)^\s*easyrpg\s*=\s*(1|true|on|yes)\s*$", m.group(1)))


def enable_extensions(game_dir: Path) -> None:
    """Set ``[Patch] EasyRPG=1`` in the game's EasyRPG.ini, keeping everything else in it."""
    p = _ini_path(game_dir)
    text = p.read_text("utf-8", "replace") if p.is_file() else ""
    m = re.search(r"(?ims)^\[patch\]\s*$(.*?)(?=^\[|\Z)", text)
    if m:
        body = m.group(1)
        if re.search(r"(?im)^\s*easyrpg\s*=.*$", body):
            body = re.sub(r"(?im)^\s*easyrpg\s*=.*$", "EasyRPG=1", body, count=1)
        else:
            body = "\nEasyRPG=1" + body
        text = text[:m.start(1)] + body + text[m.end(1):]
    else:
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + "[Patch]\nEasyRPG=1\n"
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)


def ensure_extensions(game_dir: Path) -> bool:
    """Turn the extensions on when the game needs them. Returns True if they are (now) on because of that."""
    if not deep_color_images(game_dir, limit=1):
        return False
    if not extensions_enabled(game_dir):
        enable_extensions(game_dir)
    return True
