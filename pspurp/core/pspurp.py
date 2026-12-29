"""The PSPURP launcher layout: one XMB icon ("PSPURP") with a cover home screen that starts every system's game.

Card layout (contract: DESIGN.md in cosh03/pspurp-launcher, sections 1-2)::

    PSP/GAME/PSPURP/EBOOT.PBP                  the launcher (bundled runtime "pspurp-launcher")
    PSP/GAME/PSPURP/kernel_functions.prx       chain-load helper (PSPURP's drop-in for RetroArch's, PSP Go aware)
    PSP/GAME/PSPURP/pspurp.json             our manifest of the shared files (kind "pspurp")
    PSP/GAME/PSPURP/state.txt                  written by the launcher only (never touched here)
    PSP/GAME/PSPURP/device.json                written by the launcher on every start (psp_device.py reads it)
    PSP/GAME/PSPURP/staged.json                CFW installers the modding wizard copied (modding.py writes it)
    PSP/GAME/PSPURP/library/index.json         the library, written here only
    PSP/GAME/PSPURP/library/covers/<id>.png    144x80 RGB
    PSP/GAME/PSPURP/players/<player>/…         shared players: easyrpg, pico8 (+ cdata/ saves), tic80, bitsy, love, ags, renpy
    PSP/GAME/PSPURP/games/<id>/…               one folder per game, with its pspurp.json like every layout
    PSP/GAME/RetroArch/                       RetroArch stays where it is (runtimes.py), cores are started directly

Every player gets argv[1] = the game (folder, or the file for ROMs / PICO-8 / TIC-80 carts) and argv[2] = the launcher
(appended by the launcher itself). Started this way, EasyRPG reads its settings from
``players/easyrpg/config.ini`` (seeded from ``PSP/GAME/EasyRPG/config.ini``; engine_config.py writes both).
"""
from __future__ import annotations

import shutil

import contextlib
import hashlib
import io
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import card as cardmod
from . import gamecache, images, known_sha, plancache, there
from .errors import PSPURPError
from .jobs import CancelToken, check
from .systems.base import bundled_runtime, file_sha256
from .version import APP_VERSION

PSPURP_DIR = "PSPURP"
LAUNCHER_RUNTIME = "pspurp-launcher"
BASE_KIND = "pspurp"
MANIFEST = "pspurp.json"
INDEX_VERSION = 1
INDEX_REL = "library/index.json"
COVERS_REL = "library/covers"
GAMES_DIR = "games"
PLAYERS_DIR = "players"
MS0_BASE = "ms0:/PSP/GAME/PSPURP"           # the default place; ms0_base() is where the card in use has it
MS0_RETROARCH = "ms0:/PSP/GAME/RetroArch"
MS0_RA_SAVES = "ms0:/PSP/RETROARCH/SAVEFILES"
PART_SUFFIX = ".pspurp-part"
LAUNCHER_STATE = "state.txt"
COVER_CACHE = "pspurp-cover.png"
WIDE_ENOUGH = 1.3          # a picture at least this wide (w/h) makes a cover without losing much to the crop

# system id (library) → shared player folder under players/. RetroArch systems have none (their core is the EBOOT).
PLAYERS = {"rpgmaker": "easyrpg", "pico8": "pico8", "tic80": "tic80", "bitsy": "bitsy", "love": "love", "ags": "ags",
           "renpy": "renpy", "godot": "godot", "gamemaker": "gamemaker"}
# players a game may need instead of its system's usual one (GameRecord.player) → that system. LÖVE games that use
# love.physics start with players/love-physics (the engine built with Box2D); the usual players/love has none.
# players/love-precise: the engine with double-precision Lua numbers (games whose code needs them; slower).
VARIANT_PLAYERS = {"love-physics": "love", "love-precise": "love"}
INDEX_SYSTEMS = ("rpgmaker", "gba", "gb", "gbc", "nes", "pico8", "tic80", "bitsy", "love", "ags", "renpy", "godot", "gamemaker")
_ID_BAD = re.compile(r"[^a-z0-9-]+")


class LauncherMissing(PSPURPError):
    pass


# ---- bundled files -------------------------------------------------------------------------------------
def launcher_eboot() -> Path:
    """The launcher EBOOT bundled with the app (pspurp/runtimes/pspurp-launcher/EBOOT.PBP)."""
    return bundled_runtime(LAUNCHER_RUNTIME, "EBOOT.PBP")


def launcher_available() -> bool:
    try:
        return launcher_eboot().is_file()
    except OSError:
        return False


def kernel_prx() -> Path:
    """PSPURP's own kernel_functions.prx (pspurp-launcher tools/kernel_functions): a drop-in for RetroArch's that
    starts an EBOOT on a PSP Go's internal storage (ef0:) with the ef0 apitype; RetroArch's always uses the Memory
    Stick one (XMB error 80010002 on a PSP Go). Bundled with the launcher runtime."""
    return bundled_runtime(LAUNCHER_RUNTIME, "kernel_functions.prx")


# ---- the LÖVE shared layout: kept in one place (the LÖVE player's final layout may still move files) --------
def love_layout(runtime: str = "love") -> tuple[dict[str, Path], Callable[[str], bool]]:
    """(files of ``players/love/`` → source, test for a library file that is shared and so stays out of
    ``games/<id>/``).

    players/love/: EBOOT.PBP, the wrapper (boot.lua, love_psp.lua, psp_ffi.lua, shared.lua, extras.lua,
    LOVE-WrapLua/), utf8.lua, default.ttf and the general shim psp_shims_pspurp.lua.
    games/<id>/: game/ (the game with its fixes, untouched, so its manifest.lua listing stays true),
    psp_config.lua, manifest.lua, save/, psp.ini — i.e. the library folder minus the wrapper files.
    ``runtime="love-physics"``: the same files with the physics engine's EBOOT (players/love-physics/);
    ``runtime="love-precise"``: with the double-precision engine's EBOOT (players/love-precise/)."""
    from .systems import love as lovemod
    files: dict[str, Path] = {"EBOOT.PBP": bundled_runtime(runtime, "EBOOT.PBP")}
    wrapper = bundled_runtime("love", "wrapper")
    for name in lovemod.WRAPPER_FILES:
        files[name] = wrapper / name
    wl = wrapper / "LOVE-WrapLua"
    if wl.is_dir():
        for p in sorted(wl.rglob("*")):
            if p.is_file():
                files["LOVE-WrapLua/" + p.relative_to(wl).as_posix()] = p
    files["utf8.lua"] = bundled_runtime("love", "fixes", "utf8.lua")
    files["default.ttf"] = bundled_runtime("love", "default.ttf")
    files[lovemod.GENERAL_SHIM] = bundled_runtime("love", "fixes", lovemod.GENERAL_SHIM)
    shared_top = {n.lower() for n in lovemod.WRAPPER_FILES} | {"utf8.lua"}

    def is_shared(rel: str) -> bool:
        low = rel.lower()
        return low in shared_top or low.startswith("love-wraplua/")
    return files, is_shared


def player_sources(player: str, engine: Path) -> dict[str, Path]:
    """rel path under ``players/<player>/`` → source file."""
    if player == "easyrpg":
        return {"EBOOT.PBP": Path(engine)}
    if player == "pico8":
        return {"EBOOT.PBP": bundled_runtime("pico8", "EBOOT.PBP")}
    if player in ("tic80", "renpy", "gamemaker"):
        return {"EBOOT.PBP": bundled_runtime(player, "EBOOT.PBP")}
    if player == "godot":
        # rt.pak: every runtime module + the runtime's pictures, opened by the EBOOT for the whole run
        return {"EBOOT.PBP": bundled_runtime("godot", "EBOOT.PBP"), "rt.pak": bundled_runtime("godot", "rt.pak")}
    if player == "ags":
        # exception.prx: kernel helper the player loads to log crash addresses into lastrun.log
        out = {"EBOOT.PBP": bundled_runtime("ags", "EBOOT.PBP")}
        prx = bundled_runtime("ags", "exception.prx")
        if prx.is_file():
            out["exception.prx"] = prx
        return out
    if player == "bitsy":
        out = {"EBOOT.PBP": bundled_runtime("bitsy", "EBOOT.PBP")}
        fonts = bundled_runtime("bitsy", "fonts")
        if fonts.is_dir():
            for p in sorted(fonts.iterdir()):
                if p.is_file():
                    out["fonts/" + p.name] = p
        return out
    if player in ("love", "love-physics", "love-precise"):
        return love_layout(player)[0]
    raise ValueError(player)


def need_key(system: str, player: str = "") -> str:
    """What a game needs in PSP/GAME/PSPURP (for :func:`base_sources`): its own player when it has one
    (``love-physics``), else its system id."""
    return player if VARIANT_PLAYERS.get(player) == system else system


def player_of(need: str) -> str:
    """The folder under players/ a :func:`need_key` uses ("tic80" → "tic80", "rpgmaker" → "easyrpg"); "" = none."""
    return need if need in VARIANT_PLAYERS else PLAYERS.get(need, "")


def player_label(player: str) -> str:
    """"TIC-80 player", "LÖVE player (with physics)" for the Players & launcher item."""
    from . import systems
    if player in VARIANT_PLAYERS:
        return f"{systems.get(VARIANT_PLAYERS[player]).label} player (with physics)" if "physics" in player \
            else f"{systems.get(VARIANT_PLAYERS[player]).label} player ({player})"
    sid = next((s for s, p in PLAYERS.items() if p == player), "")
    return f"{systems.get(sid).label} player" if sid else f"{player} player"


def card_need(cg, lib=None) -> str:
    """:func:`need_key` of a game on the card: the library record's player when the library has the game (it may
    have changed since the sync), else the one its pspurp.json names."""
    rec = lib.get(cg.game_id) if (lib is not None and cg.game_id and cg.game_id in lib) else None
    player = rec.player if rec is not None else str((cg.manifest or {}).get("player", ""))
    return need_key(cg.system, player)


def game_files(system: str, files: dict) -> dict:
    """The library files of a game that go into ``games/<id>/`` (LÖVE: without the shared wrapper)."""
    if system != "love":
        return dict(files)
    is_shared = love_layout()[1]
    return {rel: v for rel, v in files.items() if not is_shared(rel)}


def base_sources(systems_needed: Iterable[str], engine: Path) -> dict[str, Path]:
    """rel path under PSP/GAME/PSPURP → source, for the launcher and the players these systems need."""
    eb = launcher_eboot()
    if not eb.is_file():
        raise LauncherMissing("This build of PSPURP doesn't include the PSPURP launcher yet, so games can't be "
                              "put on the PSP that way. Pick another way to show games on this memory stick.")
    out = {"EBOOT.PBP": eb, "kernel_functions.prx": kernel_prx()}
    needed = set(systems_needed)
    players = {PLAYERS[s] for s in needed if s in PLAYERS} | {s for s in needed if s in VARIANT_PLAYERS}
    for player in sorted(players):
        for rel, src in player_sources(player, engine).items():
            out[f"{PLAYERS_DIR}/{player}/{rel}"] = src
    return out


# ---- places on the card ---------------------------------------------------------------------------------
def _ci(parent: Path, name: str) -> Path:
    return plancache.child_ci(parent, name) or parent / name


# ---- where PSPURP lives under PSP/GAME (docs/INSTALL-LOCATION.md) ---------------------------------------------
# PSP/GAME/PSPURP by default, or PSP/GAME/CAT_<name>/PSPURP: a category folder of Game Categories Lite / ARK, so the
# one XMB icon can sit in a category. The card says where: an existing install wins (also one moved by hand), then
# the owner's choice for this stick (PSP/PSPURP.JSON "install_dir"), then the default. The launcher finds its own
# folder at run time (argv[0]) and records it in PSP/PSPURP/home.txt for the HOME menu, the link and the players.
CATEGORY_PREFIX = "CAT_"
HOME_REL = ("PSP", "PSPURP", "home.txt")
INSTALL_PREF = "install_dir"
_CAT_BAD = re.compile(r"[^A-Za-z0-9 _.\-()!&+']+")
_active = PSPURP_DIR      # the install of the card in use (set by card_dir): what the ms0:/ paths we write name


def is_category(name: str) -> bool:
    return len(name) > len(CATEGORY_PREFIX) and name[:len(CATEGORY_PREFIX)].upper() == CATEGORY_PREFIX


def category_name(label: str) -> str:
    """"Ports" / "CAT_Ports" → "CAT_Ports" (FAT-safe, at most 32 characters); "" when nothing usable is left."""
    s = (label or "").strip()
    if s[:len(CATEGORY_PREFIX)].upper() == CATEGORY_PREFIX:
        s = s[len(CATEGORY_PREFIX):]
    s = _CAT_BAD.sub("", s).strip(" .")[:28].strip(" .")
    return CATEGORY_PREFIX + s if s else ""


def install_rel_for(category: str) -> str:
    """Place under PSP/GAME for a category folder ("" = the top level)."""
    return f"{category}/{PSPURP_DIR}" if category else PSPURP_DIR


def category_of(rel: str) -> str:
    """"CAT_Ports/PSPURP" → "CAT_Ports"; "PSPURP" → ""."""
    return rel.rpartition("/")[0]


def _has_install(d: Path) -> bool:
    return plancache.child_ci(d, "EBOOT.PBP") is not None or plancache.child_ci(d, MANIFEST) is not None


def list_categories(card_root: Path) -> list[str]:
    """The category folders in PSP/GAME (CAT_*), sorted by name."""
    groot = cardmod.game_root(Path(card_root))
    return sorted((n for n in plancache.listdir(groot) if is_category(n) and (groot / n).is_dir()), key=str.lower)


def find_install(card_root: Path) -> Optional[str]:
    """Where PSPURP is on this card ("PSPURP" or "CAT_x/PSPURP", in the card's own spelling), None if nowhere.
    A PSP/GAME/PSPURP folder always counts (as before); in a category folder only one with the launcher or our
    manifest does."""
    groot = cardmod.game_root(Path(card_root))
    top = plancache.child_ci(groot, PSPURP_DIR)
    if top is not None and top.is_dir():
        return top.name
    for cat in list_categories(card_root):
        d = plancache.child_ci(groot / cat, PSPURP_DIR)
        if d is not None and d.is_dir() and _has_install(d):
            return f"{cat}/{d.name}"
    return None


def preferred_install(card_root: Path) -> str:
    """The owner's choice for this stick (PSP/PSPURP.JSON), "" when none."""
    from . import psp_device
    _, data = psp_device._prefs(Path(card_root))
    v = str(data.get(INSTALL_PREF) or "")
    cat = category_of(v)
    return install_rel_for(cat) if (not cat or is_category(cat)) and v.rpartition("/")[2].upper() == PSPURP_DIR else ""


def install_rel(card_root: Path) -> str:
    return find_install(card_root) or preferred_install(card_root) or PSPURP_DIR


def card_dir(card_root: Path) -> Path:
    """PSPURP's folder on this card (see :func:`install_rel`). Also makes it the one :func:`ms0_base` names.
    Looked up once per planning pass (a plan asks for every game in the PSPURP layout)."""
    global _active
    rel, d = plancache.memo(("pspurp.card_dir", os.fspath(card_root)), lambda: _card_dir(card_root))
    _active = rel
    return d


def _card_dir(card_root: Path) -> tuple[str, Path]:
    rel = install_rel(card_root)
    d = cardmod.game_root(Path(card_root))
    for part in rel.split("/"):
        d = _ci(d, part)
    return rel, d


def use_install(rel: str) -> None:
    """Name this install in the ms0:/ paths from now on (card_dir does it for the card it is asked about)."""
    global _active
    _active = rel or PSPURP_DIR


def active_install() -> str:
    return _active


@contextlib.contextmanager
def installed_at(rel: str):
    """``ms0:/`` paths for an install at ``rel`` inside the block (an export: always the default place)."""
    global _active
    old, _active = _active, rel or PSPURP_DIR
    try:
        yield
    finally:
        _active = old


def base_rel() -> str:
    """"PSP/GAME/PSPURP" or "PSP/GAME/CAT_x/PSPURP": the install in use, card-relative."""
    return f"PSP/GAME/{_active}"


def ms0_base() -> str:
    return f"ms0:/{base_rel()}"


def split_install(rel: str) -> Optional[list[str]]:
    """The parts of a card-relative path after the PSPURP folder (top level or in a category folder; any case),
    None when the path isn't in one. "PSP/GAME/CAT_x/PSPURP/games/a" → ["games", "a"]."""
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p]
    if parts and ":" in parts[0]:
        parts[0] = parts[0].split(":", 1)[1]
        if not parts[0]:
            parts = parts[1:]
    low = [p.lower() for p in parts]
    if len(low) >= 3 and low[:2] == ["psp", "game"]:
        if low[2] == "pspurp":
            return parts[3:]
        if len(low) >= 4 and is_category(parts[2]) and low[3] == "pspurp":
            return parts[4:]
    return None


def install_prefix(rel: str) -> str:
    """The PSPURP folder part of a card-relative path inside it ("PSP/GAME/CAT_x/PSPURP"), "" if not inside one."""
    rest = split_install(rel)
    if rest is None:
        return ""
    parts = [p for p in card_rel_str(rel).split("/") if p]
    return "/".join(parts[:len(parts) - len(rest)])


def card_rel_str(rel: str) -> str:
    p = str(rel).replace("\\", "/")
    if ":" in p.split("/", 1)[0]:
        p = p.split(":", 1)[1]
    return "/".join(s for s in p.split("/") if s and s != ".")


def home_line(card_root: Path, rel: str) -> str:
    """home.txt for ``rel`` (keeps the device an existing home.txt names: ef0 on a PSP Go)."""
    dev = "ms0"
    try:
        old = Path(card_root).joinpath(*HOME_REL).read_text(encoding="utf-8", errors="replace").strip()
        if re.match(r"^[a-z]{2}0:/", old):
            dev = old[:3]
    except OSError as e:
        if not there.missing(e):
            raise                      # (ef0 would become ms0)
    return f"{dev}:/PSP/GAME/{rel}\n"


def write_install_choice(card_root: Path, rel: str) -> None:
    """Remember ``rel`` for this stick (PSP/PSPURP.JSON) and tell the PSP side (PSP/PSPURP/home.txt)."""
    from . import psp_device
    from .errors import CardError
    root = Path(card_root)
    p, data = psp_device._prefs(root, to_write=True)
    if p is None:
        p = cardmod.game_root(root, create=True).parent / psp_device.PREFS_FILE
    data[INSTALL_PREF] = rel
    try:
        _write_atomic(p, json.dumps(data, indent=2).encode())
        home = root.joinpath(*HOME_REL)
        home.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(home, home_line(root, rel).encode())
    except OSError as e:
        raise CardError("The memory stick is write-protected or full, so the install location couldn't be "
                        "saved.") from e


def _rebase_index(base: Path, old_ms0: str, new_ms0: str) -> None:
    """Point the launch paths in library/index.json at the moved folder (the next sync writes it anyway)."""
    f = base / INDEX_REL
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    low = old_ms0.lower() + "/"

    def fix(v):
        if isinstance(v, str):
            return new_ms0 + v[len(old_ms0):] if v.lower().startswith(low) else v
        if isinstance(v, list):
            return [fix(x) for x in v]
        if isinstance(v, dict):
            return {k: fix(x) for k, x in v.items()}
        return v
    new = fix(data)
    if new != data:
        _write_atomic(f, index_text(new).encode())


def move_install(card_root: Path, category: str) -> str:
    """Move PSPURP (launcher, players, games, saves, the library) to PSP/GAME/<category>/PSPURP ("" = the top
    level) on a mounted stick: one rename. Remembers the choice either way; returns the new place under PSP/GAME.
    An empty category folder left behind is removed."""
    from .errors import CardError
    root = Path(card_root)
    if category and not is_category(category):
        raise CardError(f"“{category}” isn't a category folder name (they start with {CATEGORY_PREFIX}).")
    groot = cardmod.game_root(root, create=True)
    old = find_install(root)
    cat_dir = (plancache.child_ci(groot, category) or groot / category) if category else groot
    new_rel = install_rel_for(cat_dir.name if category else "")
    if old is not None and old.lower() != new_rel.lower():
        src = groot / old
        dst = cat_dir / PSPURP_DIR
        if plancache.child_ci(cat_dir, PSPURP_DIR) is not None:
            raise CardError(f"There already is a PSPURP folder in {cat_dir.name}. Move or delete it first.")
        try:
            cat_dir.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
        except OSError as e:
            raise CardError(f"PSPURP couldn't be moved on the memory stick ({e.strerror or e}).") from e
        old_cat = category_of(old)
        if old_cat:
            try:
                (groot / old_cat).rmdir()          # only when empty
            except OSError:
                pass
        _rebase_index(dst, f"ms0:/PSP/GAME/{old}", f"ms0:/PSP/GAME/{new_rel}")
    elif old is not None:
        new_rel = old
    write_install_choice(root, new_rel)
    use_install(new_rel)
    return new_rel


# ---- PSP Go: internal storage (ef0:) or the Memory Stick (ms0:) ----------------------------------------------------
# A PSP Go's XMB USB connection shows both as two drives; PSPURP moves from one to the other with the PC copying
# (the link and our USB drive mode only reach the device the launcher runs from). docs/INSTALL-LOCATION.md.
STORAGES = {"ef0": "Internal storage (ef0:)", "ms0": "Memory Stick (ms0:)"}
_MOVE_MARGIN = 4 << 20


def _tree_bytes(p: Path) -> int:
    n = 0
    for dp, _dn, fn in os.walk(p):
        for f in fn:
            with contextlib.suppress(OSError):
                n += os.path.getsize(os.path.join(dp, f))
    return n


def _set_device_hint(base: Path, dev: str) -> None:
    """device.json in the moved install names the new device until the launcher writes it again."""
    f = plancache.child_ci(base, "device.json")
    if f is None:
        return
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for k in ("storage", "boot_device"):
        if k in data:
            data[k] = dev
    data.setdefault("storage", dev)
    _write_atomic(f, json.dumps(data, indent=2).encode())


def move_install_storage(src_root: Path, dst_root: Path, dst_dev: str) -> str:
    """Move PSPURP from one PSP Go drive (``src_root``) to the other (``dst_root``, the device ``dst_dev``):
    the install folder (same place under PSP/GAME), PSP/PSPURP (journal, controls, home.txt) and the link's
    folder are copied, checked by size, then removed from the old drive. The old drive's home.txt names the new
    place (HOME-menu plugin files there keep working). Returns the place under PSP/GAME."""
    from .errors import CardError
    if dst_dev not in STORAGES:
        raise CardError(f"Unknown storage “{dst_dev}”.")
    src, dst = Path(src_root), Path(dst_root)
    old = find_install(src)
    if old is None:
        raise CardError("PSPURP isn't installed on this drive, so there's nothing to move.")
    if find_install(dst) is not None:
        raise CardError(f"There already is a PSPURP on the {STORAGES[dst_dev]}. Delete it there first "
                        "(or pick that drive in PSPURP to use it).")
    sgroot = cardmod.game_root(src)
    s_inst = sgroot / old
    s_state = src / "PSP" / "PSPURP"
    s_link = plancache.child_ci(sgroot, "PSPURPLINK")
    parts = [(s_inst, ("GAME",) + tuple(old.split("/")))]
    if s_state.is_dir():
        parts.append((s_state, ("PSPURP",)))
    if s_link is not None and s_link.is_dir():
        parts.append((s_link, ("GAME", "PSPURPLINK")))
    from . import psp_device
    sp, sdata = psp_device._prefs(src, to_write=True)         # (can't be read: stops here, before the copy)
    dp, ddata = psp_device._prefs(dst, to_write=True)
    need = sum(_tree_bytes(p) for p, _ in parts) + _MOVE_MARGIN
    try:
        free = shutil.disk_usage(dst).free
    except OSError:
        free = None
    if free is not None and free < need:
        raise CardError(f"Not enough free space on the {STORAGES[dst_dev]}: {need >> 20} MB needed, "
                        f"{free >> 20} MB free.")
    dpsp = dst / "PSP"
    if dpsp.is_dir():
        dpsp = plancache.child_ci(dst, "PSP") or dpsp
    done: list[Path] = []
    try:
        for p, rel in parts:
            target = dpsp.joinpath(*rel)
            tmp = target.with_name(target.name + ".moving")
            if tmp.exists():
                shutil.rmtree(tmp)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(p, tmp, dirs_exist_ok=False)
            if _tree_bytes(tmp) != _tree_bytes(p):
                raise OSError("the copy's size doesn't match")
            if target.exists():                        # PSP/PSPURP or PSPURPLINK already there: the copy wins
                shutil.copytree(tmp, target, dirs_exist_ok=True)
                shutil.rmtree(tmp)
            else:
                os.rename(tmp, target)
            done.append(target)
    except OSError as e:
        for t in [dpsp.joinpath(*rel) for _, rel in parts]:
            tmp = t.with_name(t.name + ".moving")
            with contextlib.suppress(OSError):
                if tmp.exists():
                    shutil.rmtree(tmp)
        with contextlib.suppress(OSError):
            if done and done[0] == dpsp.joinpath(*parts[0][1]):
                shutil.rmtree(done[0])             # the install copy only; the old drive is untouched
        raise CardError(f"PSPURP couldn't be copied to the {STORAGES[dst_dev]} ({e.strerror or e}). "
                        "Nothing was removed from the old drive.") from e
    new_base = dpsp.joinpath("GAME", *old.split("/"))
    _set_device_hint(new_base, dst_dev)
    if dp is None:
        dp = cardmod.game_root(dst, create=True).parent / psp_device.PREFS_FILE
    merged = {**sdata, **ddata, INSTALL_PREF: old}
    line = f"{dst_dev}:/PSP/GAME/{old}\n".encode()
    try:
        _write_atomic(dp, json.dumps(merged, indent=2).encode())
        _write_atomic(dst.joinpath(*HOME_REL), line)
    except OSError as e:
        raise CardError(f"The {STORAGES[dst_dev]} is write-protected or full.") from e
    # the old drive: drop the install and the link's icon (the Go's XMB lists both drives), point home.txt over
    for p, _ in parts:
        if p != s_state:
            shutil.rmtree(p, ignore_errors=True)
    cat = category_of(old)
    if cat:
        with contextlib.suppress(OSError):
            (sgroot / cat).rmdir()
    with contextlib.suppress(OSError):
        if s_state.is_dir():
            _write_atomic(s_state / "home.txt", line)
    return old


def games_dir(card_root: Path) -> Path:
    return _ci(card_dir(card_root), GAMES_DIR)


def card_id(game_id: str) -> str:
    """The id on the card (``[a-z0-9-]``, 1–32 chars): the library id, which already is one."""
    s = _ID_BAD.sub("-", (game_id or "").lower()).strip("-")[:32].strip("-")
    return s or "game"


def ms0_game(gid: str, rel: str = "") -> str:
    return f"{ms0_base()}/{GAMES_DIR}/{gid}" + (f"/{rel}" if rel else "")


def read_base_manifest(card_root: Path) -> Optional[dict]:
    try:
        d = json.loads((card_dir(card_root) / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("kind") == BASE_KIND else None


# ---- launch entries -------------------------------------------------------------------------------------
OWN_PLAYER = "player/EBOOT.PBP"         # in a game's folder (GameSystem.own_player_names): starts instead of players/<…>


def has_own_player(system: str, folder: Optional[Path]) -> bool:
    """A game that brings its own build of the player (Godot: one that needs a newer one than the shared player;
    GameMaker: one made ready for the PSP). Only looks whether the files are there: in the shadow of a card (core/shadow.py) their
    content is empty. A game whose library copy has a damaged player never gets this far (its card_copy_problem)."""
    from . import systems
    return system in systems.SYSTEMS and bool(systems.get(system).player_files_in(folder))


def launch_entry(system: str, gid: str, rom: str = "", player: str = "", own: bool = False) -> dict:
    """``launch`` of an index entry (the launcher appends its own EBOOT as the last argument). ``player``: the
    game's own player (GameRecord.player, e.g. love-physics) instead of the system's usual one. ``own``: the player
    lies in the game's folder (has_own_player)."""
    from .systems.retro import CORES
    if system in CORES:
        return {"eboot": f"{MS0_RETROARCH}/cores/{CORES[system]}_libretro.PBP",
                "argv0": f"{MS0_RETROARCH}/EBOOT.PBP", "args": [ms0_game(gid, rom)]}
    player = player if VARIANT_PLAYERS.get(player) == system else PLAYERS.get(system, system)
    eb = ms0_game(gid, OWN_PLAYER) if own else f"{ms0_base()}/{PLAYERS_DIR}/{player}/EBOOT.PBP"
    arg = ms0_game(gid, rom) if system in ("pico8", "tic80") else ms0_game(gid)
    return {"eboot": eb, "argv0": eb, "args": [arg]}


def saves_hint(system: str, gid: str, rom: str = "", folder: Optional[Path] = None) -> Optional[str]:
    """Where the player keeps this game's saves (a file, or a folder that counts when it holds anything)."""
    if system == "rpgmaker":
        return ms0_game(gid, "Save01.lsd")
    if system in ("gba", "gb", "gbc", "nes"):
        return f"{MS0_RA_SAVES}/{Path(rom).stem}.srm" if rom else None
    if system in ("love", "godot", "gamemaker"):
        return ms0_game(gid, "save")
    if system in ("ags", "renpy"):
        return ms0_game(gid, "saves")
    if system == "pico8" and folder is not None:
        from .systems.pico8 import cartdata_keys
        keys = cartdata_keys(folder)
        return f"{ms0_base()}/{PLAYERS_DIR}/pico8/cdata/{keys[0]}.p8d.txt" if keys else None
    if system == "tic80" and rom:
        return ms0_game(gid, Path(rom).stem + ".pmem")
    return None   # Bitsy: no saves


def _size_text(n: int) -> str:
    if n >= 1 << 20:
        return f"{n / (1 << 20):.0f} MB"
    return f"{max(1, round(n / 1024))} KB"


def _unix(iso: str) -> Optional[int]:
    try:
        return int(datetime.fromisoformat(iso).timestamp()) if iso else None
    except (ValueError, OSError):
        return None


def index_entry(gid: str, system: str, title: str, rom: str = "", rec=None, folder: Optional[Path] = None,
                added: Optional[int] = None, player: Optional[str] = None) -> dict:
    from . import romanize, systems
    if player is None:
        player = rec.player if rec is not None else ""
    e: dict = {"id": gid, "title": title}
    if romanize.needs_display_title(title or ""):
        e["display_title"] = romanize.display_title(title, gid)     # the launcher's font has no CJK etc.
    launch = launch_entry(system, gid, rom, player, has_own_player(system, folder))
    e.update({"system": system, "cover": f"covers/{gid}.png", "launch": launch})
    hint = saves_hint(system, gid, rom, folder)
    if hint:
        e["saves_hint"] = hint
    e["added"] = added if added is not None else (_unix(rec.added) if rec is not None else None) or 0
    sysm = systems.get(system)
    kind = (rec.kind if rec is not None and system == "rpgmaker" and rec.kind else sysm.long_label) or system
    size = rec.size_bytes if rec is not None else 0
    # the launcher draws the system's long name before the info line: the info only adds what that lacks
    # (RPG Maker's exact version: "2003 · 58 MB")
    rest = without_system(kind, sysm.long_label or system)
    e["info"] = " · ".join(x for x in (rest, _size_text(size) if size else "") if x)
    return e


def without_system(kind: str, system_label: str) -> str:
    """``kind`` without the leading words it shares with the system's name ("RPG Maker 2003" with "RPG Maker
    2000/2003" -> "2003", "LÖVE 11" with "LÖVE" -> "11", "PICO-8" with "PICO-8" -> ""); unchanged when it does not
    start with the system's first word."""
    kw, lw = (kind or "").split(), (system_label or "").split()
    n = 0
    while n < min(len(kw), len(lw)) and kw[n].casefold() == lw[n].casefold():
        n += 1
    if not n:
        return kind or ""
    return " ".join(kw[n:]).lstrip(" ·-–—:,/")


# ---- covers ----------------------------------------------------------------------------------------------
def _cover_candidates(lib, rec) -> list[Path]:
    entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)
    out: list[Path] = [entry / ("cover" + ext) for ext in (".png", ".jpg") if (entry / ("cover" + ext)).is_file()]
    if rec.icon_source and rec.icon_source != "EBOOT.PBP":
        p = Path(rec.icon_source)
        p = p if p.is_absolute() else gdir / p
        if p.is_file():
            out.append(p)
    try:
        ts = rec.sys.title_screen(gdir, rec.title_name)
    except OSError:
        ts = None
    if ts is not None and ts.is_file():
        out.append(ts)
    seen, uniq = set(), []
    for p in out:
        if str(p) not in seen:
            seen.add(str(p))
            uniq.append(p)
    return uniq


def make_cover(lib, rec):
    """144x80 RGB cover. The owner's own crop (icon box) wins; else the first wide picture (itch cover, the icon's
    picture, the title screen) is scaled and centre-cropped; else the XMB icon (already 144x80); else a title card."""
    from PIL import Image
    icon0 = lib.icon0_path(rec.id)
    if rec.icon_box and icon0.is_file():
        try:
            with Image.open(icon0) as im:
                return im.convert("RGB").resize(images.ICON0_SIZE, Image.LANCZOS)
        except (OSError, ValueError):
            pass
    for p in _cover_candidates(lib, rec):
        try:
            img = rec.sys.load_cover(p)
        except (OSError, ValueError):
            continue
        if img.height and img.width / img.height >= WIDE_ENOUGH and not images.is_flat(img):
            return images.make_icon0(img)
    if icon0.is_file():
        try:
            with Image.open(icon0) as im:
                return im.convert("RGB").resize(images.ICON0_SIZE, Image.LANCZOS)
        except (OSError, ValueError):
            pass
    return images.text_card(rec.title, images.ICON0_SIZE).convert("RGB")


def _cover_key(lib, rec) -> str:
    h = hashlib.sha256()
    h.update(f"{rec.title}\0{rec.icon_source}\0{rec.icon_box}\0{rec.title_name}".encode())
    for p in [lib.icon0_path(rec.id)] + _cover_candidates(lib, rec):
        try:
            st = p.stat()
            h.update(f"{p}\0{st.st_size}\0{st.st_mtime_ns}".encode())
        except OSError:
            pass
    return h.hexdigest()[:24]


def cover_path(lib, rec) -> Path:
    """The cover PNG for this game, cached in the library entry (rebuilt when title / icon / pictures change)."""
    # kept between plans (gamecache): the title screen search behind the key reads the game's pictures
    return gamecache.cached(lib, rec, ("cover",), lambda: _cover_path(lib, rec), extra=cover_inputs(rec))


def cover_inputs(rec) -> tuple:
    """Files outside the game's library entry its cover is made from (a cover picture picked from elsewhere)."""
    src = Path(rec.icon_source) if rec.icon_source and rec.icon_source != "EBOOT.PBP" else None
    return (src,) if src is not None and src.is_absolute() else ()


def _cover_path(lib, rec) -> Path:
    out = lib.entry_dir(rec.id) / COVER_CACHE
    stamp = out.with_suffix(".stamp")
    key = _cover_key(lib, rec)
    try:
        if out.is_file() and stamp.read_text() == key:
            return out
    except OSError:
        pass
    buf = io.BytesIO()
    make_cover(lib, rec).save(buf, "PNG", optimize=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_bytes(buf.getvalue())
    os.replace(tmp, out)
    stamp.write_text(key)
    return out


def meta_hash(lib, rec) -> str:
    """What the launcher shows of a game besides its files (title + cover): part of its build hash, so a new title
    or cover makes the game Outdated and the next sync rewrites index.json."""
    h = hashlib.sha256(rec.title.encode())
    try:
        h.update(file_sha256(cover_path(lib, rec)).encode())
    except OSError:
        pass
    return h.hexdigest()[:16]


# ---- index.json -----------------------------------------------------------------------------------------
def live_games(card_root: Path) -> list:
    """Our live game folders in PSP/GAME/PSPURP/games (sync.CardGame)."""
    from . import sync
    return [cg for cg in sync.scan_card(card_root) if cg.in_pspurp and not cg.removed]


def build_index(lib, card_root: Path) -> tuple[dict, dict[str, Path]]:
    """(index.json content, {id: cover source}) for the games now in the PSPURP layout on the card."""
    order = {rec.id: i for i, rec in enumerate(lib.games())} if lib is not None else {}
    games = sorted(live_games(card_root), key=lambda cg: (order.get(cg.game_id, len(order)), cg.title.lower()))
    entries, covers = [], {}
    seen: set[str] = set()
    for cg in games:
        gid = cg.path.name.lower()
        if gid in seen:
            continue
        seen.add(gid)
        rec = lib.get(cg.game_id) if (lib is not None and cg.game_id in lib) else None
        title = rec.title if rec is not None else (cg.title or gid)
        added = None if rec is not None else _unix(cg.manifest.get("added", "") or cg.manifest.get("updated", ""))
        player = None if rec is not None else str(cg.manifest.get("player", ""))
        entries.append(index_entry(gid, cg.system, title, cg.rom, rec, cg.path, added, player))
        if rec is not None:
            try:
                covers[gid] = cover_path(lib, rec)
            except OSError:
                pass
    # a game whose pspurp.json couldn't be read is still on the card: it keeps the entry the launcher has now
    from .unread import unread_manifests
    held = unread_manifests(card_root, seen) - seen
    if held:
        there.read_bytes(card_dir(card_root) / INDEX_REL)      # (can't be read: raises, the list stays as it is)
        old = {str(g.get("id", "")).lower(): g for g in (_read_json(card_dir(card_root) / INDEX_REL) or {}).get("games")
               or [] if isinstance(g, dict)}
        recs = {card_id(r.id): r for r in lib.games()} if lib is not None else {}
        for gid in sorted(held):
            rec = recs.get(gid)
            if gid in old:
                entries.append(old[gid])
            elif rec is not None:
                entries.append(index_entry(gid, rec.system, rec.title, rec.rom or "", rec, games_dir(card_root) / gid))
            if rec is not None:
                with contextlib.suppress(OSError):
                    covers[gid] = cover_path(lib, rec)
    return {"version": INDEX_VERSION, "games": entries}, covers


def index_text(index: dict) -> str:
    return json.dumps(index, indent=1, ensure_ascii=False) + "\n"


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + PART_SUFFIX)
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def index_up_to_date(lib, card_root: Path) -> bool:
    base = card_dir(card_root)
    want, covers = build_index(lib, card_root)
    try:
        if (base / INDEX_REL).read_text(encoding="utf-8") != index_text(want):
            return False
    except OSError:
        return False
    for gid, src in covers.items():
        p = base / COVERS_REL / f"{gid}.png"
        try:
            if p.stat().st_size != src.stat().st_size or p.read_bytes() != src.read_bytes():
                return False
        except OSError:
            return False
    return True


def write_index(lib, card_root: Path) -> dict:
    """Write library/index.json and the covers for what is on the card now; covers of games that left go."""
    base = card_dir(card_root)
    index, covers = build_index(lib, card_root)
    cdir = base / COVERS_REL
    for gid, src in covers.items():
        dst = cdir / f"{gid}.png"
        data = src.read_bytes()
        try:
            if dst.is_file() and dst.read_bytes() == data:
                continue
        except OSError:
            pass
        _write_atomic(dst, data)
    keep = {f"{e['id']}.png" for e in index["games"]}
    if cdir.is_dir():
        for p in cdir.iterdir():
            if p.is_file() and p.suffix.lower() == ".png" and p.name.lower() not in keep:
                try:
                    p.unlink()
                except OSError:
                    pass
    text = index_text(index).encode("utf-8")
    ip = base / INDEX_REL
    try:
        same = ip.read_bytes() == text
    except OSError:
        same = False
    if not same:
        _write_atomic(ip, text)
    return index


# ---- shared files: plan + install -----------------------------------------------------------------------
_SHA: dict[tuple, str] = {}


def _sha(p: Path) -> str:
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime_ns)
    if key not in _SHA:
        _SHA[key] = known_sha.lookup(p) or file_sha256(p)
    return _SHA[key]


@dataclass
class BasePlan:
    card_root: Path
    files: dict = field(default_factory=dict)        # rel → sync.StagedFile, to write
    all_files: dict = field(default_factory=dict)    # rel → [size, sha]: every shared file of ours once done
    bytes_to_write: int = 0
    bytes_freed: int = 0
    first_install: bool = True
    index_stale: bool = False
    remove: list = field(default_factory=list)       # rel: files we put in a player's folder that it no longer has

    @property
    def needed(self) -> bool:
        return bool(self.files) or bool(self.remove) or self.index_stale

    @property
    def headroom_bytes(self) -> int:
        return max((f.size for f in self.files.values()), default=0) if not self.first_install else 0

    def manifest(self) -> dict:
        return {"app": "PSPURP", "kind": BASE_KIND, "app_version": APP_VERSION,
                "launcher_version": _launcher_version(), "files": dict(sorted(self.all_files.items()))}


def _read_json(p: Path) -> Optional[dict]:
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _launcher_version() -> str:
    from . import pbp
    try:
        return pbp.engine_version(launcher_eboot())
    except (OSError, ValueError, KeyError):
        return ""


def plan_base(card_root: Path, systems_needed: Iterable[str], engine: Path, lib=None) -> BasePlan:
    """What PSP/GAME/PSPURP still needs: the launcher, kernel_functions.prx and the players for these systems.
    Players other systems used stay (they go only when the layout is left: :func:`remove_unused`)."""
    from .sync import StagedFile, SyncError
    card_root = Path(card_root)
    plan = BasePlan(card_root)
    base = card_dir(card_root)
    try:              # what can't be read looks like a stick without PSPURP: a second launcher, a list without its files
        groot = cardmod.game_root(card_root)
        for d in [groot] + [groot / n for n in there.listdir(groot) if is_category(n)] + [base]:
            there.listdir(d)
        for f in (base / MANIFEST, card_root.joinpath(*PENDING_REL) / MANIFEST):
            there.read_bytes(f)
    except OSError as e:
        raise SyncError(f"The memory stick couldn't be read ({e.strerror or e}). Nothing was changed.") from e
    m = read_base_manifest(card_root)
    plan.first_install = m is None and not (base / "EBOOT.PBP").is_file()
    known = dict((m or {}).get("files", {}))
    # in a launcher USB session our manifest went to PSP/PSPURP/pending/ (applied at eject): it is the newer one
    pend_m = _read_json(Path(card_root).joinpath(*PENDING_REL) / MANIFEST)
    if pend_m and pend_m.get("kind") == BASE_KIND:
        known.update(pend_m.get("files") or {})
    plan.all_files = {r: v for r, v in known.items() if (base / r).is_file()}
    sources = base_sources(systems_needed, engine)
    # a player that is (re)installed loses the files of ours it no longer ships (e.g. a renamed shim); a file the
    # owner changed since stays
    players = {rel.split("/", 2)[1] for rel in sources if rel.startswith(PLAYERS_DIR + "/") and rel.count("/") >= 2}
    for rel, v in sorted(plan.all_files.items()):
        parts = rel.split("/")
        if rel in sources or len(parts) < 3 or parts[0] != PLAYERS_DIR or parts[1] not in players:
            continue
        try:
            same = (base / rel).stat().st_size == v[0] and _sha(base / rel) == v[1]
        except (OSError, IndexError, TypeError):
            same = False
        if same:
            plan.remove.append(rel)
            plan.bytes_freed += v[0]
    for rel in plan.remove:
        del plan.all_files[rel]
    # files the launcher's own folder gets while it runs wait in PSP/PSPURP/pending/ until the launcher moves them
    # into place (USB session end / the link's "pending apply"): already there counts as written
    waiting = Path(card_root).joinpath(*PENDING_REL)
    for rel, src in sources.items():
        sf = StagedFile(src, src.stat().st_size, _sha(src))
        plan.all_files[rel] = [sf.size, sf.sha]
        on = base / rel
        w = waiting / rel
        if "/" not in rel and w.is_file():
            try:
                if w.stat().st_size == sf.size and _sha(w) == sf.sha:
                    plan.first_install = False
                    continue
            except OSError:
                pass
        if on.is_file():
            k = known.get(rel)
            try:
                size = on.stat().st_size
                # the manifest may be behind the card (a manifest still waiting in pending/, an interrupted
                # sync): same size but another recorded hash → look at the file itself
                same = size == sf.size and ((k and k[1] == sf.sha) or _sha(on) == sf.sha)
            except OSError:
                same, size = False, 0
            if same:
                continue
            plan.bytes_freed += size
        plan.files[rel] = sf
        plan.bytes_to_write += sf.size
    if lib is not None and not plan.files and not plan.remove and (base / INDEX_REL).is_file():
        plan.index_stale = not index_up_to_date(lib, card_root)
    elif lib is not None and not plan.files and not plan.remove:
        plan.index_stale = bool(live_games(card_root))
    return plan


# The launcher's own "Connect to PC" writes this before it exports the stick. While it exists the running
# launcher's folder (PSP/GAME/PSPURP/: its open EBOOT and that directory) must not be rewritten by the PC: files
# lost their cluster chains after such sessions. Files for that folder go to PSP/PSPURP/pending/<name>; the
# launcher moves them into place after the export (and restarts if its EBOOT changed).
USB_SESSION_REL = ("PSP", "PSPURP", "usb_session.txt")
PENDING_REL = ("PSP", "PSPURP", "pending")


def launcher_session(card_root: Path) -> bool:
    return Path(card_root).joinpath(*USB_SESSION_REL).is_file()


def install_base(plan: BasePlan, cancel: Optional[CancelToken] = None,
                 on_bytes: Optional[Callable[[int], None]] = None) -> None:
    from .sync import _copy_verified, write_manifest
    base = card_dir(plan.card_root)
    base.mkdir(parents=True, exist_ok=True)
    on_bytes = on_bytes or (lambda n: None)
    session = launcher_session(plan.card_root)
    pending = Path(plan.card_root).joinpath(*PENDING_REL)
    if session:
        pending.mkdir(parents=True, exist_ok=True)

    def dest(rel: str) -> Path:
        return pending / rel if session and "/" not in rel else base / rel

    for rel, sf in plan.files.items():
        check(cancel)
        _copy_verified(sf, dest(rel), cancel, on_bytes)
    for rel in plan.remove:
        if session and "/" not in rel:
            continue   # never delete in the running launcher's folder during its USB session
        try:
            (base / rel).unlink(missing_ok=True)
        except OSError:
            pass
    (base / GAMES_DIR).mkdir(exist_ok=True)
    write_manifest(pending if session else base, plan.manifest())
    _seed_engine_config(plan.card_root)


def _seed_engine_config(card_root: Path) -> None:
    """The shared engine reads players/easyrpg/config.ini; start it from the card's EasyRPG/config.ini (the
    owner's button settings) the first time. Never overwrites: the engine's own settings menu writes it."""
    from . import engine_config
    dst = engine_config.pspurp_config_path(Path(card_root))
    src = engine_config.config_path(Path(card_root))
    try:
        if dst is None or there.exists(dst) or not there.is_file(src):    # (can't be looked at: it may be the owner's)
            return
        shutil.copyfile(src, dst)
    except OSError:
        pass


def remove_unused(card_root: Path) -> None:
    """Leaving the PSPURP layout: once no game folder is left in games/, our shared files go. Files that aren't
    ours (or were changed) and the players' saves (players/pico8/cdata) stay."""
    base = card_dir(card_root)
    m = read_base_manifest(card_root)
    if m is None:
        return
    gd = base / GAMES_DIR
    try:
        if any(there.is_dir(gd / n) for n in there.listdir(gd)):
            return
    except OSError:
        return
    for rel, v in m.get("files", {}).items():
        p = base / rel
        try:
            if p.is_file() and p.stat().st_size == v[0] and _sha(p) == v[1]:
                p.unlink()
        except OSError:
            pass
    for rel in (INDEX_REL, LAUNCHER_STATE):
        try:
            (base / rel).unlink(missing_ok=True)
        except OSError:
            pass
    cdir = base / COVERS_REL
    if cdir.is_dir():
        for p in cdir.iterdir():
            if p.is_file() and p.suffix.lower() == ".png":
                p.unlink(missing_ok=True)
    (base / MANIFEST).unlink(missing_ok=True)
    for d in sorted((d for d in base.rglob("*") if d.is_dir()), key=lambda d: len(d.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass
    try:
        base.rmdir()
    except OSError:
        pass


def systems_on_card(card_root: Path) -> set[str]:
    return {cg.system for cg in live_games(card_root)}
