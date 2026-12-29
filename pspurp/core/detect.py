"""Find and identify RPG Maker games inside a folder."""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional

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
    "This game was made with {kind}. PSPURP only works with games made with "
    "RPG Maker 2000 or RPG Maker 2003, so it can't be put on the PSP."
)
GAMEMAKER_BROWSER, GAMEMAKER_NATIVE = "GameMaker (browser version)", "GameMaker (native code)"
MODERN_MSG = "{title} is {article} {kind} game. It's made for modern PCs, so it can't run on the PSP."
BROWSER_ONLY = "Browser game"   # an HTML5 build that isn't an EasyRPG web player (engine label)


# --- engine markers in a file listing (archive table of contents or an unpacked folder) ---------------
# (engine label, matcher over a lower-case relative path with "/" separators). Order = priority.
def _base(p: str) -> str:
    return p.rsplit("/", 1)[-1]


def _dirs(p: str) -> list[str]:
    return p.split("/")[:-1]


# A .pak alone says nothing: every NW.js / Electron game (RPG Maker MV/MZ, Construct, …) carries Chromium's own
# (locales/en-US.pak, resources.pak, nw_100_percent.pak). Unreal keeps its archives in <Project>/Content/Paks.
ENGINE_MARKERS: tuple = (
    ("Unreal Engine", lambda p: "engine/binaries" in p or p.endswith(".ucas")
     or (p.endswith(".pak") and "content/paks/" in p)
     or (_base(p).startswith("unrealgame") and p.endswith(".exe"))),
    ("Unity", lambda p: _base(p) == "unityplayer.dll" or any(d.endswith("_data") for d in _dirs(p))),
    ("Godot", lambda p: p.endswith(".pck")),
    ("GameMaker", lambda p: _base(p) == "data.win"),
    ("Ren'Py", lambda p: "renpy" in _dirs(p)),
    (EngineKind.MZ.value, lambda p: _base(p).startswith("rmmz_") and p.endswith(".js") and "js" in _dirs(p)),
    (EngineKind.MV.value, lambda p: _base(p).startswith("rpg_") and p.endswith(".js") and "js" in _dirs(p)),
    (EngineKind.VXACE.value, lambda p: _base(p) in ("game.rgss3a", "game.rvproj2") or p.endswith(".rvdata2")),
    (EngineKind.VX.value, lambda p: _base(p) in ("game.rgss2a", "game.rvproj") or p.endswith(".rvdata")),
    (EngineKind.XP.value, lambda p: _base(p) in ("game.rgssad", "game.rxproj") or p.endswith(".rxdata")),
    ("Wolf RPG Editor", lambda p: _base(p) in ("data.wolf", "gamefile.dat")),
    # browser builds of other engines (love.js and PICO-8 web exports are taken apart instead: systems/webexport.py)
    ("Unity", lambda p: _base(p) in ("unityloader.js",) or ".unityweb" in p or p.endswith((".framework.js",
     ".framework.js.gz", ".framework.js.br")) or (p.endswith(".loader.js") and "build" in _dirs(p))),
    ("Construct", lambda p: _base(p) in ("c3runtime.js", "c2runtime.js", "c3main.js", "offlineclient.js")),
    (GAMEMAKER_BROWSER, lambda p: "html5game" in _dirs(p)),
    ("GDevelop", lambda p: "gdjs" in _base(p) or "pixi-renderers" in _dirs(p)),
    ("Defold", lambda p: _base(p) == "dmloader.js" or p.endswith((".arcd", ".dmanifest"))),
)
# engines that only ever make browser games: the refusal says so instead of "made for modern PCs"
BROWSER_ENGINES = {"Construct", "GDevelop", "Twine", "Phaser", "PuzzleScript"}
_MV_MZ_PAIR = ("package.json", "nw.dll")   # NW.js shell without the js/ folder visible: MV or MZ


def _norm(name: str) -> str:
    return name.replace("\\", "/").strip("/").lower()


def has_2k_markers(names: Iterable[str]) -> bool:
    """True when the listing holds an RPG Maker 2000/2003 game (RPG_RT.ldb and RPG_RT.lmt side by side)."""
    dirs_ldb = {_norm(n).rsplit("/", 1)[0] if "/" in _norm(n) else "" for n in names if _norm(n).endswith("rpg_rt.ldb")}
    return any((_norm(n).rsplit("/", 1)[0] if "/" in _norm(n) else "") in dirs_ldb
               for n in names if _norm(n).endswith("rpg_rt.lmt"))


def engine_from_names(names: Iterable[str]) -> Optional[str]:
    """Name the (unsupported) engine a file listing points at, or None when it looks fine / unknown.
    An RPG Maker 2000/2003 game anywhere in the listing wins: None."""
    paths = [_norm(n) for n in names if n]
    if has_2k_markers(paths):
        return None
    for label, match in ENGINE_MARKERS:
        if any(match(p) for p in paths):
            return label
    bases = {_base(p) for p in paths}
    if all(b in bases for b in _MV_MZ_PAIR):
        return "RPG Maker MV/MZ"
    return None


def engine_message(engine: str, title: str = "") -> str:
    """Plain-language refusal naming the engine; RPG Maker engines keep the existing wording."""
    if engine.startswith("RPG Maker"):
        return UNSUPPORTED_MSG.format(kind=engine)
    if engine == BROWSER_ONLY:
        return (f"{title or 'This game'} only plays in a web browser (it isn't an EasyRPG web build), "
                "so PSPURP can't prepare it for the PSP.")
    if engine == "LÖVE (compiled LuaJIT code)":   # systems.love.LUAJIT_ENGINE
        return (f"{title or 'This game'} is a LÖVE game whose code ships compiled to LuaJIT bytecode instead of Lua "
                "source. The PSP's LÖVE player runs Lua source only, so it can't run on the PSP.")
    if engine.startswith("TIC-80 (") and engine.endswith(")"):
        return (f"{title or 'This game'} is a TIC-80 game written in {engine[8:-1]}. The PSP's TIC-80 player "
                "runs Lua carts only.")
    if engine == GAMEMAKER_BROWSER:
        return (f"{title or 'This'} is the browser version of a GameMaker game. PSPURP needs the Windows or Linux "
                "version, the one with a data.win file.")
    if engine == GAMEMAKER_NATIVE:
        return (f"{title or 'This game'} was built as native Windows code (GameMaker's YYC). There is no game script left in it "
                "that a PSP player could run.")
    if engine == "GameMaker":
        return (f"PSPURP can't read {title or 'this game'}: its GameMaker file (data.win) is damaged or not a GameMaker file. "
                "Download the game again, or take another version of it.")
    article = "an" if engine[:1].lower() in "aeiou" else "a"
    if engine in BROWSER_ENGINES:
        return (f"{title or 'This'} is {article} {engine} game. It only plays in a web browser, so it can't run "
                "on the PSP.")
    return MODERN_MSG.format(title=title or "This", article=article, kind=engine)


def find_game_root(folder: Path, max_depth: int = 6) -> Path:
    """Locate the folder that holds RPG_RT.ldb + RPG_RT.lmt.

    Raises UnsupportedGameError for XP/VX/VX Ace/MV/MZ games and NoGameFoundError otherwise.
    """
    folder = Path(folder)
    best: Optional[Path] = None
    unsupported: Optional[EngineKind] = None
    base_depth = len(folder.parts)
    seen: list[str] = []   # relative file paths, for the engine marker table
    for dirpath, dirnames, filenames in os.walk(folder):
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
        if len(seen) < 20000:
            rel = d.relative_to(folder).as_posix()
            seen += [f"{rel}/{f}" if rel != "." else f for f in filenames]
    if best is not None:
        return best
    if unsupported is not None:
        raise UnsupportedGameError(UNSUPPORTED_MSG.format(kind=unsupported.value), unsupported.value)
    other = engine_from_names(seen)
    if other is not None:
        raise UnsupportedGameError(engine_message(other), other)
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
