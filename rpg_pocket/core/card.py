"""PSP memory stick detection. A card is any mounted volume that has a PSP/ folder at its root."""
from __future__ import annotations

import glob
import os
import shutil
import string
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from .errors import CardError


@dataclass
class Card:
    root: Path
    label: str
    free_bytes: int
    total_bytes: int

    @property
    def psp_dir(self) -> Path:
        return find_psp_dir(self.root) or self.root / "PSP"

    @property
    def game_dir(self) -> Path:
        return game_root(self.root)

    def refresh(self) -> "Card":
        return card_from_path(self.root)


def _ci(parent: Path, name: str) -> Optional[Path]:
    p = parent / name
    if p.is_dir():
        return p
    try:
        for c in parent.iterdir():
            if c.name.lower() == name.lower() and c.is_dir():
                return c
    except OSError:
        pass
    return None


def find_psp_dir(root: Path) -> Optional[Path]:
    return _ci(Path(root), "PSP")


def game_root(card_root: Path, create: bool = False) -> Path:
    """PSP/GAME on the card (case-insensitive; FAT doesn't care but Linux mounts might)."""
    psp = find_psp_dir(card_root)
    if psp is None:
        if not create:
            return Path(card_root) / "PSP" / "GAME"
        psp = Path(card_root) / "PSP"
    g = _ci(psp, "GAME")
    if g is None:
        g = psp / "GAME"
        if create:
            g.mkdir(parents=True, exist_ok=True)
    return g


def default_search_roots() -> list[Path]:
    if sys.platform == "win32":
        return [Path(f"{d}:\\") for d in string.ascii_uppercase if d not in "AB"]
    roots: list[str] = []
    user = os.environ.get("USER") or ""
    for pattern in ("/run/media/*/*", "/media/*/*", "/media/*", "/mnt/*", "/mnt", "/Volumes/*"):
        roots += glob.glob(pattern)
    if user:
        roots += glob.glob(f"/run/media/{user}/*")
    seen, out = set(), []
    for r in roots:
        if r not in seen:
            seen.add(r)
            out.append(Path(r))
    return out


def _label(root: Path) -> str:
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(261)
            if ctypes.windll.kernel32.GetVolumeInformationW(str(root), buf, 261, None, None, None, None, 0):  # type: ignore[attr-defined]
                if buf.value:
                    return f"{buf.value} ({str(root)[:2]})"
        except Exception:  # noqa: BLE001
            pass
        return str(root)[:2]
    return root.name or str(root)


def card_from_path(root: Path, require_psp: bool = True) -> Card:
    """Card at a user-picked folder. Raises CardError if it doesn't look like a PSP memory stick."""
    root = Path(root)
    if not root.is_dir():
        raise CardError("That folder can't be opened. Is the memory stick still connected?")
    if find_psp_dir(root) is None:
        if require_psp:
            raise CardError("This doesn't look like a PSP memory stick: there is no PSP folder in it. "
                            "Pick the top folder of the memory stick.")
    try:
        du = shutil.disk_usage(root)
    except OSError as e:
        raise CardError("RPG Pocket can't read this memory stick.") from e
    return Card(root, _label(root), du.free, du.total)


def find_cards(search_roots: Optional[Iterable[Path]] = None) -> list[Card]:
    """All connected volumes with a PSP folder at their root."""
    roots = list(search_roots) if search_roots is not None else default_search_roots()
    out = []
    for r in roots:
        try:
            if r.is_dir() and find_psp_dir(r) is not None:
                out.append(card_from_path(r))
        except (OSError, CardError):
            continue
    return out
