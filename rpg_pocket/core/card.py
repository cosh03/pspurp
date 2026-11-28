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


DRIVE_REMOVABLE, DRIVE_FIXED = 2, 3
_error_mode_set = False


def _win_drive_type(root: str) -> int:
    import ctypes
    return int(ctypes.windll.kernel32.GetDriveTypeW(root))  # type: ignore[attr-defined]


def _win_drives() -> list[Path]:
    """Local disk drives only: network shares and CD drives can hang for seconds when polled."""
    global _error_mode_set
    import ctypes
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not _error_mode_set:
        k32.SetErrorMode(0x0001 | 0x8000)  # no "There is no disk in the drive" pop-ups for empty card readers
        _error_mode_set = True
    mask = k32.GetLogicalDrives()
    out = []
    for i, d in enumerate(string.ascii_uppercase):
        if d in "AB" or not (mask >> i) & 1:
            continue
        root = f"{d}:\\"
        if _win_drive_type(root) in (DRIVE_REMOVABLE, DRIVE_FIXED):
            out.append(Path(root))
    return out


def default_search_roots() -> list[Path]:
    if sys.platform == "win32":
        try:
            return _win_drives()
        except Exception:  # noqa: BLE001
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


def _is_drive_top(root: Path) -> bool:
    """True when ``root`` is the top folder of a removable / separately mounted drive."""
    try:
        if sys.platform == "win32":
            r = os.path.abspath(str(root))
            drive = os.path.splitdrive(r)[0]
            if not drive or r.rstrip("\\/") != drive.rstrip("\\/"):
                return False                       # a folder inside a drive, not its top
            return _win_drive_type(drive + "\\") == DRIVE_REMOVABLE
        r = os.path.realpath(root)
        return r != "/" and os.path.ismount(r)
    except Exception:  # noqa: BLE001
        return False


def looks_like_memory_stick(root: Path) -> tuple[bool, str]:
    """For a manually picked folder: (looks fine, plain reason why not)."""
    root = Path(root)
    if find_psp_dir(root) is None:
        return False, "There is no PSP folder in it."
    if not _is_drive_top(root):
        return False, "It isn't the top folder of a memory stick or a removable drive."
    return True, ""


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
