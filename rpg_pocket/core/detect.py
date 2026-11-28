"""Find and identify RPG Maker games inside a folder."""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

from . import lcf
from .errors import NoGameFoundError, UnsupportedGameError


class EngineKind(str, Enum):
    RM2000 = "RPG Maker 2000"
    RM2003 = "RPG Maker 2003"
    XP = "RPG Maker XP"
    VX = "RPG Maker VX"
    VXACE = "RPG Maker VX Ace"
    MV = "RPG Maker MV"
    MZ = "RPG Maker MZ"

    @property
    def supported(self) -> bool:
        return self in (EngineKind.RM2000, EngineKind.RM2003)


@dataclass
class DetectedGame:
    root: Path
    kind: EngineKind
    title: str
    full_package: bool  # RPG_RT.ini FullPackageFlag=1 -> game says it needs no RTP
    title_name: str = ""  # title screen graphic (Title/<name>)
    show_title: bool = True


def _ci_child(folder: Path, name: str) -> Optional[Path]:
    """Case-insensitive child lookup."""
    p = folder / name
    if p.exists():
        return p
    low = name.lower()
    try:
        for c in folder.iterdir():
            if c.name.lower() == low:
                return c
    except OSError:
        pass
    return None


def is_2k_game_dir(folder: Path) -> bool:
    return _ci_child(folder, "RPG_RT.ldb") is not None and _ci_child(folder, "RPG_RT.lmt") is not None


def _unsupported_kind(folder: Path) -> Optional[EngineKind]:
    names = set()
    try:
        names = {c.name.lower() for c in folder.iterdir()}
    except OSError:
        return None
    if "game.rgss3a" in names or "game.rvproj2" in names:
        return EngineKind.VXACE
    if "game.rgss2a" in names or "game.rvproj" in names:
        return EngineKind.VX
    if "game.rgssad" in names or "game.rxproj" in names:
        return EngineKind.XP
    data = _ci_child(folder, "Data")
    if data and data.is_dir():
        exts = {c.suffix.lower() for c in data.iterdir()}
        if ".rvdata2" in exts:
            return EngineKind.VXACE
        if ".rvdata" in exts:
            return EngineKind.VX
        if ".rxdata" in exts:
            return EngineKind.XP
    for base in (folder, folder / "www"):
        js = _ci_child(base, "js") if base.is_dir() else None
        if js and js.is_dir():
            jsn = {c.name.lower() for c in js.iterdir()}
            if "rmmz_core.js" in jsn:
                return EngineKind.MZ
            if "rpg_core.js" in jsn:
                return EngineKind.MV
    return None


def read_ini(game_dir: Path) -> dict[str, str]:
    """Read the [RPG_RT] section of RPG_RT.ini (Shift-JIS or Windows-1252)."""
    ini = _ci_child(game_dir, "RPG_RT.ini")
    if ini is None:
        return {}
    raw = ini.read_bytes()
    text = lcf.decode_str(raw)
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    try:
        cp.read_string(text)
    except configparser.Error:
        return {}
    for sec in cp.sections():
        if sec.lower() == "rpg_rt":
            return {k: v.strip() for k, v in cp.items(sec)}
    return {}


UNSUPPORTED_MSG = (
    "This game was made with {kind}. RPG Pocket only works with games made with "
    "RPG Maker 2000 or RPG Maker 2003, so it can't be put on the PSP."
)


def find_game_root(folder: Path, max_depth: int = 6) -> Path:
    """Locate the folder that holds RPG_RT.ldb + RPG_RT.lmt.

    Raises UnsupportedGameError for XP/VX/VX Ace/MV/MZ games and NoGameFoundError otherwise.
    """
    folder = Path(folder)
    best: Optional[Path] = None
    unsupported: Optional[EngineKind] = None
    base_depth = len(folder.parts)
    for dirpath, dirnames, _ in os.walk(folder):
        d = Path(dirpath)
        if len(d.parts) - base_depth > max_depth:
            dirnames[:] = []
            continue
        dirnames.sort()
        if is_2k_game_dir(d):
            if best is None or len(d.parts) < len(best.parts):
                best = d
            dirnames[:] = []
            continue
        if unsupported is None:
            unsupported = _unsupported_kind(d)
    if best is not None:
        return best
    if unsupported is not None:
        raise UnsupportedGameError(UNSUPPORTED_MSG.format(kind=unsupported.value))
    raise NoGameFoundError(
        "No RPG Maker 2000/2003 game was found here. A game folder contains the files "
        "RPG_RT.ldb and RPG_RT.lmt."
    )


def detect_game(folder: Path) -> DetectedGame:
    root = find_game_root(folder)
    ini = read_ini(root)
    title = ini.get("GameTitle", "").strip() or root.name
    info = lcf.DatabaseInfo()
    try:
        info = lcf.read_database(_ci_child(root, "RPG_RT.ldb"))  # type: ignore[arg-type]
    except (OSError, ValueError):
        pass
    if not info.is_2003:
        exe = _ci_child(root, "RPG_RT.exe")
        if exe is not None:
            try:
                if b"RPG2003" in exe.read_bytes():
                    info.is_2003 = True
            except OSError:
                pass
    return DetectedGame(
        root=root,
        kind=EngineKind.RM2003 if info.is_2003 else EngineKind.RM2000,
        title=title,
        full_package=ini.get("FullPackageFlag", "0").strip() == "1",
        title_name=info.title_name,
        show_title=info.show_title,
    )
