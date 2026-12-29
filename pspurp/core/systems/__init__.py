"""Game systems PSPURP puts on the PSP. ``get(id)`` → :class:`GameSystem`; ``detect(folder)`` finds a game.

Ids: ``rpgmaker`` (RPG Maker 2000/2003 through EasyRPG), ``gba`` / ``gb`` / ``gbc`` / ``nes`` (RetroArch),
``pico8`` (FAKE-08), ``bitsy`` (our Bitsy player), ``love`` (LOVE-WrapLua, experimental), ``tic80`` (our TIC-80
player, Lua carts), ``ags`` (our Adventure Game Studio player), ``renpy`` (our Ren'Py subset player, experimental),
``godot`` (2D Godot 3/4 games converted for our Godot player, experimental), ``gamemaker`` (GameMaker games made
ready for the PSP, with their own build of our GameMaker player, experimental).
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional

from ..errors import NoGameFoundError, UnsupportedGameError
from .base import (CARD_EXTRAS, LAUNCH_FILE, CardFolderInfo, Detected, GameSystem, Prepared, SaveFile,
                   bundled_runtime, humanise_name, read_launch_file, walk_files)
from .ags import AGS, AgsSystem
from .bitsy import BitsySystem
from .love import LOVE, EXPERIMENTAL_NOTE, LoveSystem
from .pico8 import Pico8System
from .retro import GB, GBA, GBC, NES, RetroSystem
from .rpgmaker import RpgMakerSystem
from .tic80 import Tic80System
from .renpy import RENPY, RenpySystem
from .godot import GODOT, GodotSystem
from .gamemaker import GAMEMAKER, GameMakerSystem

RPGMAKER = RpgMakerSystem()
PICO8 = Pico8System()
BITSY = BitsySystem()
TIC80 = Tic80System()

SYSTEMS: dict[str, GameSystem] = {s.id: s for s in (RPGMAKER, GBA, GB, GBC, NES, PICO8, TIC80, BITSY, LOVE, AGS,
                                                   RENPY, GODOT, GAMEMAKER)}
RETRO_IDS = ("gba", "gb", "gbc", "nes")
MANIFEST_KINDS = {s.manifest_kind: s.id for s in SYSTEMS.values()}   # "game" → rpgmaker, "gba" → gba …

# what PSPURP takes, in one sentence (Library's empty state, Add game): experimental systems come last, marked so
SUPPORTED_GAMES = ("RPG Maker 2000/2003 games, Game Boy / Game Boy Color / Game Boy Advance and NES ROMs, PICO-8 and "
                   "TIC-80 carts, Bitsy and Adventure Game Studio (AGS) games, and (experimentally) LÖVE games, "
                   "Ren'Py visual novels, Godot games and GameMaker games")
NO_GAME_MSG = ("No game PSPURP knows was found here. It takes RPG Maker 2000/2003 games (RPG_RT.ldb + "
               "RPG_RT.lmt), Game Boy / Game Boy Color / Game Boy Advance / NES ROMs, PICO-8 carts (.p8 / .p8.png), "
               "TIC-80 carts (.tic, Lua), Bitsy games (the exported .html page), LÖVE games (.love, a folder with main.lua, or the game's .exe), "
               "Adventure Game Studio games (the game's .exe or .ags with its files), Godot games (a project folder "
               "with project.godot, a .pck, or the exported game), GameMaker games (the folder with data.win) and, unless Settings › Ren'Py "
               "visual novels is turned off, Ren'Py visual novels (the downloaded game).")


def get(system_id: str) -> GameSystem:
    return SYSTEMS.get(system_id or "rpgmaker", RPGMAKER)


def by_manifest_kind(kind: str) -> Optional[GameSystem]:
    sid = MANIFEST_KINDS.get((kind or "game").lower())
    return SYSTEMS[sid] if sid else None


def labels() -> list[tuple[str, str]]:
    """(id, chip label) for filters; the four retro systems and the rest, in display order."""
    return [(s.id, s.label) for s in SYSTEMS.values()]


def detect(folder: Path) -> Detected:
    """Find a game of any system in an unpacked folder. RPG Maker first (its own, richer detection), then the
    others; an unsupported engine is only reported when nothing else was found."""
    folder = Path(folder)
    unsupported: Optional[UnsupportedGameError] = None
    try:
        d = RPGMAKER.detect(folder)
        if d is not None:
            return d
    except UnsupportedGameError as e:
        unsupported = e
    for s in SYSTEMS.values():
        if s is RPGMAKER:
            continue
        d = s.detect(folder)
        if d is not None:
            return d
    if unsupported is not None:
        raise unsupported
    from . import webexport
    engine = webexport.web_engine_in_folder(folder)
    if engine is not None:
        from ..detect import engine_message
        raise UnsupportedGameError(engine_message(engine), engine)
    raise NoGameFoundError(NO_GAME_MSG)


def detect_from_names(names: Iterable[str]) -> Optional[str]:
    """System id a file listing (zip table of contents) points at, or None."""
    names = list(names)
    for s in SYSTEMS.values():
        if s.detect_names(names):
            return s.id
    return None


def detect_card_folder(folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
    """A hand-installed game folder on a memory stick (any system but RPG Maker, which sync.py handles)."""
    folder = Path(folder)
    if not folder.is_dir():
        return None
    for s in SYSTEMS.values():
        if s is RPGMAKER:
            continue
        info = s.detect_card_folder(folder, card_root)
        if info is not None:
            return info
    return None


def single_file_extensions() -> tuple:
    out: list[str] = []
    for s in SYSTEMS.values():
        out += list(s.extensions)
    return tuple(dict.fromkeys(out))


__all__ = ["SYSTEMS", "RETRO_IDS", "RPGMAKER", "GBA", "GB", "GBC", "NES", "PICO8", "TIC80", "BITSY", "LOVE", "AGS", "RENPY", "GODOT", "GAMEMAKER", "GameSystem",
           "Detected", "Prepared", "SaveFile", "CardFolderInfo", "LAUNCH_FILE", "CARD_EXTRAS", "EXPERIMENTAL_NOTE", "SUPPORTED_GAMES",
           "get", "by_manifest_kind", "labels", "detect", "detect_from_names", "detect_card_folder",
           "single_file_extensions", "bundled_runtime", "humanise_name", "read_launch_file", "walk_files",
           "RetroSystem", "LoveSystem", "AgsSystem", "RenpySystem", "GodotSystem", "Pico8System", "Tic80System", "BitsySystem", "RpgMakerSystem"]
