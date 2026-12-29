"""LÖVE (love2d) games through our LOVE-WrapLua native PSP engine. EXPERIMENTAL.

Per-game folder on the card (what ``lovepsp.lua package`` makes, built here in Python)::

    PSP/GAME/<Folder>/EBOOT.PBP                 the engine, branded (no MEMSIZE: the PSP-1000 has no extra memory)
    PSP/GAME/<Folder>/boot.lua, love_psp.lua, psp_ffi.lua, shared.lua, extras.lua, LOVE-WrapLua/   the wrapper
    PSP/GAME/<Folder>/psp_config.lua            identity (save name), title, default font
    PSP/GAME/<Folder>/manifest.lua              directory listing of game/ (the PSP's 8.3 listing loses the names)
    PSP/GAME/<Folder>/utf8.lua                  stand-in for LÖVE's utf8 module
    PSP/GAME/<Folder>/game/…                    the game, with the fixes applied
    PSP/GAME/<Folder>/save/                     the game's save folder (love.filesystem)

Automatic fixes for every game (``apply_general_fixes``): sounds to MP3 (the engine decodes MP3 only, on the
Media Engine), ``utf8.lua``, a default font, and the general shim ``psp_shims_pspurp.lua`` (window/mouse stubs,
refresh rate, garbage collector kept running, oversized canvases drawn straight to the screen, fitted; view modes
are the engine's Select+L). No per-game fixes: a library copy an older PSPURP patched for one game (``psp_fix.txt``)
is offered a rebuild. The compatibility check (``compat_issues``) names what the PSP can't do.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Optional

from .. import audio
from ..errors import PSPURPError, UnsupportedGameError
from ..jobs import check
from . import webexport
from .base import file_sha256
from ..report import CompatReport, Issue, Severity, plural
from .base import (OUTDATED, CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime,
                   folder_game_size, humanise_name, walk_files)

WRAPPER_FILES = ("boot.lua", "love_psp.lua", "psp_ffi.lua", "shared.lua", "extras.lua")
AUDIO_CONVERT = (".wav", ".ogg", ".oga", ".flac")
GENERAL_SHIM = "psp_shims_pspurp.lua"
EXPERIMENTAL_NOTE = ("LÖVE support is experimental: the PSP player covers 2D drawing, sound and input, but not "
                     "shaders or pixel-by-pixel picture edits. The game may need fixes to play well.")

# ---- compatibility check ------------------------------------------------------------------------------
# (code, regex over the game's Lua, severity, plain message)
COMPAT_RULES = (
    ("shader", re.compile(r"love\.graphics\.(newShader|setShader)\s*\("), Severity.WARNING,
     "The game uses shaders (special screen effects). The PSP has none, so those effects are skipped or look flat."),
    ("imagedata", re.compile(r"(love\.image\.newImageData\s*\(|:mapPixel\s*\(|:getPixel\s*\(|:setPixel\s*\()"),
     Severity.WARNING,
     "The game edits pictures pixel by pixel (ImageData). The PSP player can't do that; such pictures may stay blank."),
    ("physics", re.compile(r"love\.physics\b"), Severity.INFO,
     "The game uses love.physics (Box2D): it starts with PSPURP's physics player (LÖVE 11's physics), which leaves "
     "the game about 0.5 MB less memory; scenes with very many bodies may run slower."),
    ("thread", re.compile(r"love\.thread\.(newThread|getChannel)\s*\("), Severity.WARNING,
     "The game uses threads. On the PSP they run one after the other; a thread that loops forever hangs the game."),
    ("canvas", re.compile(r"love\.graphics\.newCanvas\s*\("), Severity.INFO,
     "The game draws through an off-screen canvas. Small canvases work; a canvas too big for the PSP's video memory "
     "is drawn straight to the screen, fitted (Select switches 1.5x fill / pixel-perfect)."),
    ("video", re.compile(r"love\.graphics\.newVideo\s*\("), Severity.WARNING,
     "The game plays video files, which the PSP player can't."),
    ("mesh", re.compile(r"love\.graphics\.newMesh\s*\("), Severity.INFO,
     "The game draws meshes; simple textured meshes work on the PSP."),
    ("mouse", re.compile(r"love\.mouse(pressed|released|moved)\s*=|function\s+love\.mouse(pressed|released|moved)"),
     Severity.INFO, "The game reads the mouse: on the PSP the analog stick moves a pointer, Cross and Circle click "
                    "(Select + R turns it off)."),
)


# ---- LÖVE version the game was made for ---------------------------------------------------------------
# LÖVE 11 changed every colour to 0-1 (from 0-255) and dropped or renamed a set of functions. The PSP wrapper has a
# 0.10 compatibility mode (extras.lua PSP_COMPAT) for games made for 0.10 / 0.9; it is switched on by conf.lua's
# t.version, or by psp_config.lua's love_version, which the app writes when the code shows an older game.
_CONF_VERSION_RE = re.compile(r"""\bt\.version\s*=\s*["']([0-9][0-9.]*)["']""")
LOVE_CHECK = 4             # bump to re-run the 0.10 check on games already in the library (Library._upgrade_love_games); 4: precise player
_LITERAL_COLOUR_RE = re.compile(r"(?:love\.graphics|\b[A-Za-z_]\w*)\.(?:setColor|setBackgroundColor)\s*\(\s*\{?\s*"   # also LG.setColor (local LG = love.graphics)
                                r"([0-9.]+(?:\s*,\s*[0-9.]+){2,3})\s*[,)}]")
_REMOVED_IN_11_RE = re.compile(r"love\.graphics\.(?:newScreenshot|getCompressedImageFormats|isSupported|point)\s*\("
                               r"|love\.window\.isCreated\s*\(|:send(?:Int|Boolean|Float|Matrix|Texture)\s*\(")
_ONLY_IN_11_RE = re.compile(r"love\.filesystem\.getInfo|love\.graphics\.captureScreenshot|love\.math\.colou?r(?:To|From)Bytes"
                            r"|love\.(?:window|graphics)\.getDPIScale")


def love_version(game_dir: Path) -> tuple[Optional[str], str]:
    """(version, how): the LÖVE version a game targets when it is older than 11, else (None, "").

    conf.lua's ``t.version`` decides when it is there. Without it: a LÖVE 11-only function means 11; colours written
    mostly as 0-255 (``setColor(255, …)``, three times as often as 0-1 ones), or calls to functions LÖVE 11 removed,
    mean a 0.10-era game (11 games often keep a stray 0-255 call, so one is not enough)."""
    conf = Path(game_dir) / "conf.lua"
    if conf.is_file():
        try:
            m = _CONF_VERSION_RE.search(conf.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            m = None
        if m:
            v = m.group(1)
            return (v, "conf.lua") if v.split(".")[0] == "0" else (None, "")
    old = new = 0          # setColor(...) calls written with literal numbers: 0-255 (any value above 1) or 0-1
    removed = False
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or is_luajit_bytecode(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _ONLY_IN_11_RE.search(text):
            return None, ""     # a LÖVE 11 function: an 11 game, whatever leftovers it has
        for m in _LITERAL_COLOUR_RE.finditer(text):
            try:
                vals = [float(x) for x in re.split(r"\s*,\s*", m.group(1))]
            except ValueError:
                continue
            if any(v > 1 for v in vals):
                old += 1
            elif any(v % 1 for v in vals):
                new += 1        # 0.5, 0.25…: 0-1 colours (0 / 1 alone fit either range)
        removed = removed or bool(_REMOVED_IN_11_RE.search(text))
    if old >= 3 and old >= 3 * new:
        return "0.10", "colours written as 0-255"
    if removed:
        return "0.10", "functions LÖVE 11 removed"
    return None, ""


_KEYBOARD_RE = re.compile(r"love\.keyboard\.(?:isDown|isScancodeDown)\s*\(|love\.keypressed\b|function\s+love\.keypressed")
_PAD_RE = re.compile(r"love\.joystick\.|love\.gamepad(?:pressed|released|axis)|function\s+love\.gamepad|:isGamepadDown|"
                     r"love\.joystick(?:pressed|released|added)")


def keyboard_only(game_dir: Path) -> bool:
    """The game reads the keyboard and never a joystick / gamepad: the PSP pad then presses keys (extras.lua)."""
    kb = False
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or is_luajit_bytecode(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _PAD_RE.search(text):
            return False
        kb = kb or bool(_KEYBOARD_RE.search(text))
    return kb


_MOUSE_RE = re.compile(r"love\.mouse\.(?:getPosition|getX|getY|isDown)\s*\(|love\.(?:mouse(?:pressed|released|moved)|wheelmoved)\s*=|"
                       r"function\s+love\.(?:mouse(?:pressed|released|moved)|wheelmoved)")


# love.physics: the usual LÖVE player is built without it (Box2D costs every game ~0.55 MB of heap); games that use
# it start with the physics player (runtimes/love-physics → players/love-physics on the card)
PHYSICS_PLAYER = "love-physics"
_PHYSICS_RE = re.compile(r"love\.physics\b|require\s*\(?\s*[\"']love\.physics[\"']")


def uses_physics(game_dir: Path) -> bool:
    """The game's own code uses love.physics (so it needs the physics player)."""
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or is_luajit_bytecode(p):
            continue
        try:
            if _PHYSICS_RE.search(p.read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            continue
    return False


# Numbers: the usual LÖVE player runs Lua with single-precision numbers (the PSP's FPU is single precision only;
# doubles cost about half the update rate). A game that steps a value by a constant fraction and then waits for an
# exact value (alpha = alpha + 2/255 ... alpha ~= 2) behaves differently in single precision (it can land on the
# value exactly and stop, or never reach it), so it starts with the precise player (runtimes/love-precise: double
# numbers, as LÖVE on a PC). GameRecord.numbers overrides the choice ("precise" / "fast").
PRECISE_PLAYER = "love-precise"
PRECISE_MSG = ("The code steps values by fractions and waits for exact results: the game starts with the precise "
               "LÖVE player (numbers as on a PC, about half the update speed). The game's PSP settings can turn this off.")
_NUM = r"(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_LHS = r"[A-Za-z_][\w]*(?:\s*\.\s*[A-Za-z_]\w*|\s*\[\s*[\"'][^\"'\n]{1,40}[\"']\s*\])*"
# x = x + <constant with a fraction or a division>: digits, dots, / * ( ) and spaces only
_STEP_RE = re.compile(r"(?<![\w.\]])(" + _LHS + r")\s*=\s*(" + _LHS + r")\s*[-+]\s*\(?\s*([\d.\s/*()eE+-]+?)\s*\)?\s*(?=$|[\n;]|\bend\b)",
                      re.M)
_LUA_COMMENT = re.compile(r"--\[(=*)\[.*?\]\1\]|--[^\n]*", re.S)


def _norm_lhs(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _dyadic(expr: str) -> bool:
    """The constant step is exact in binary (0.5, 3/4, 0.125): single and double precision then agree. Unknown
    (an expression this can't evaluate) counts as not exact."""
    from fractions import Fraction
    tokens = re.findall(r"\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?|[-+*/()]", expr)
    if len(expr) > 200 or "".join(tokens) != re.sub(r"\s+", "", expr):
        return False
    # A tiny parser over + - * / ( ) and numbers (no eval: '**' or 1e999999999 would build huge integers and stall
    # the import). A number's exponent is capped at 30 and the nesting depth at 20; past either: not exact.
    pos = 0

    def peek() -> str:
        return tokens[pos] if pos < len(tokens) else ""

    def atom(depth: int) -> Fraction:
        nonlocal pos
        t = peek()
        if depth > 20 or not t:
            raise ValueError
        pos += 1
        if t in "+-":
            v = atom(depth + 1)
            return -v if t == "-" else v
        if t == "(":
            v = add(depth + 1)
            if peek() != ")":
                raise ValueError
            pos += 1
            return v
        if t in "*/)":
            raise ValueError
        m = re.search(r"[eE]([-+]?\d+)$", t)
        if m and abs(int(m.group(1))) > 30:
            raise ValueError
        return Fraction(t)

    def mul(depth: int) -> Fraction:
        nonlocal pos
        v = atom(depth)
        while peek() in ("*", "/"):
            op = tokens[pos]
            pos += 1
            r = atom(depth)
            v = v * r if op == "*" else v / r
        return v

    def add(depth: int) -> Fraction:
        nonlocal pos
        v = mul(depth)
        while peek() in ("+", "-"):
            op = tokens[pos]
            pos += 1
            r = mul(depth)
            v = v + r if op == "+" else v - r
        return v

    try:
        v = add(0)
        if pos != len(tokens):
            return False
    except (ValueError, ZeroDivisionError, RecursionError):   # '**', a dangling operator, 1/0, a huge exponent: not exact
        return False
    d = v.denominator
    return d & (d - 1) == 0 and d <= 1 << 12


def exact_float_waits(game_dir: Path, limit: int = 20) -> list[str]:
    """Places where the game's code steps a value by a constant fraction that binary can't hold exactly and waits for
    it to equal a number: the equality guards the step (``if a ~= 2 then a = a + 2/255 end``, 3 lines before it) or
    follows it within 6 lines. Single-precision numbers break that pattern. "file:line: name"; empty = none found."""
    out: list[str] = []
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or p.name.startswith("psp_") or is_luajit_bytecode(p):
            continue
        try:
            code = _LUA_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if "=" not in code:
            continue
        lines = code.split("\n")
        for m in _STEP_RE.finditer(code):
            lhs, rhs, step = _norm_lhs(m.group(1)), _norm_lhs(m.group(2)), m.group(3)
            if lhs != rhs or not re.fullmatch(r"[\d.\s/*()eE+-]+", step) or not re.search(r"\d", step) or _dyadic(step):
                continue
            v = re.escape(lhs).replace(r"\.", r"\s*\.\s*")
            cmp = re.compile(r"(?<![\w.])" + v + r"\s*(?:==|~=)\s*-?" + _NUM + r"(?![\w.])|(?<![\w.])-?" + _NUM
                             + r"\s*(?:==|~=)\s*" + v + r"(?![\w.\[])")
            ln = code.count("\n", 0, m.start())
            guard = any(cmp.search(l) and re.search(r"\b(?:if|while|until|elseif)\b", l) for l in lines[max(0, ln - 3):ln + 1])
            after = any(cmp.search(l) for l in lines[ln + 1:ln + 7])
            if guard or after:
                out.append(f"{p.relative_to(game_dir).as_posix()}:{ln + 1}: {lhs}")
                if len(out) >= limit:
                    return out
    return out


def uses_mouse(game_dir: Path) -> bool:
    """The game's own code reads the mouse: the player's virtual mouse (stick pointer) starts on (psp_config mouse)."""
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or is_luajit_bytecode(p):
            continue
        try:
            if _MOUSE_RE.search(p.read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            continue
    return False


def short_version(v: str) -> str:
    """0.10.2 -> 0.10, 0.9.1 -> 0.9."""
    parts = v.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else v


def compat_note(game_dir: Path) -> Optional[Issue]:
    v, how = love_version(game_dir)
    if not v:
        return None
    src = "its conf.lua says so" if how == "conf.lua" else f"found from its code: {how}"
    return Issue(Severity.INFO, "love_compat",
                 f"Made for LÖVE {short_version(v)}, compatibility mode on ({src}). The PSP player speaks LÖVE 11; "
                 f"colours in 0-255, the old love.filesystem calls (isFile, exists, …) and renamed functions are "
                 f"translated for it.")


def lua_files(game_dir: Path, limit: int = 2000) -> list[Path]:
    return [p for p in walk_files(game_dir, max_depth=8, limit=limit) if p.suffix.lower() == ".lua"]


NATIVE_LIB_MSG = "This game needs a PC-only library (e.g. FMOD) and won't run on the PSP."
NATIVE_LIB_ENGINE = "LÖVE (needs a native library)"   # the bench's "needs a native library" class
_FFI_LOAD_RE = re.compile(r"\bffi\.load\s*\(")
_CPATH_RE = re.compile(r"package\.cpath")
# LuaSocket / LuaSec / lua-https: the PSP player answers them with offline stand-ins (clock works, every network call
# returns nil, "no network on the PSP"), so the game runs; only its online parts (high-score servers, updates) don't
_NET_REQUIRE_RE = re.compile(r"""require\s*\(?\s*["'](socket|socket\.[\w.]+|ssl|ssl\.[\w.]+|https|luasocket|luasec)["']""")
OFFLINE_MSG = ("This game loads network libraries (LuaSocket / https). The PSP plays it offline: its online parts "
               "(high-score servers, downloads, updates) won't work.")
_NATIVE_EXT = (".dll", ".so", ".dylib")
# C modules a game may require without shipping them as Lua (Catabasi di Norina: require "fmodlua", no .dll left)
_REQUIRE_RE = re.compile(r"""\brequire\s*\(?\s*["']([\w.]+)["']""")
# (lfs is not here: the player's stand-in serves it from the game folder through love.filesystem)
_NATIVE_MODULE_RE = re.compile(r"^(fmod\w*|luasteam|steamworks\w*|discord\w*|lpeg|lsqlite3\w*|luasql\w*)$", re.I)
THREE_D_MSG = "This game draws in 3D (depth buffer and 3D meshes), which the PSP's LÖVE player can't do."
THREE_D_ENGINE = "LÖVE (3D)"


LUAJIT_MSG = ("This game's code is compiled LuaJIT bytecode, not Lua source. The PSP's LÖVE player runs plain Lua "
              "only, so it can't run on the PSP.")
LUAJIT_ENGINE = "LÖVE (compiled LuaJIT code)"
_LUAJIT_MAGIC = b"\x1bLJ"


def is_luajit_bytecode(path: Path) -> bool:
    """A .lua file that is really LuaJIT bytecode (``string.dump`` / ``luajit -b``), as some games ship."""
    try:
        with open(path, "rb") as f:
            return f.read(3) == _LUAJIT_MAGIC
    except OSError:
        return False


def luajit_bytecode_files(game_dir: Path) -> list[str]:
    """The game's Lua files that are LuaJIT bytecode (relative paths; empty for a source-code game)."""
    return [p.relative_to(game_dir).as_posix() for p in lua_files(game_dir, limit=100000) if is_luajit_bytecode(p)]


def native_library_needs(game_dir: Path) -> list[str]:
    """Why the game needs a PC-only library, as "file: reason" lines (empty when it doesn't): ffi.load of a native
    library, package.cpath with .dll/.so/.dylib modules shipped, an FMOD Studio folder, a C module required without
    its Lua file (FMOD, Steam, Discord, LPeg, SQLite). Network libraries are not here: see network_requires."""
    out: list[str] = []
    files = list(walk_files(game_dir, max_depth=8))
    natives = [p for p in files if p.suffix.lower() in _NATIVE_EXT]
    for p in files:
        low = p.as_posix().lower()
        if "/fmodstudio/" in low or p.name.lower().startswith(("fmodstudio", "fmod.", "fmodl.")):
            out.append(f"{p.relative_to(game_dir).as_posix()}: FMOD Studio")
            break
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or is_luajit_bytecode(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = p.relative_to(game_dir).as_posix()
        if _FFI_LOAD_RE.search(text):
            out.append(f"{rel}: ffi.load (a native library)")
        if natives and _CPATH_RE.search(text):
            out.append(f"{rel}: package.cpath with native modules ({natives[0].name})")
        for m in _REQUIRE_RE.finditer(text):
            mod = m.group(1)
            if _NATIVE_MODULE_RE.match(mod):
                lua = game_dir / (mod.replace(".", "/") + ".lua")
                init = game_dir / mod.replace(".", "/") / "init.lua"
                if not lua.is_file() and not init.is_file():
                    out.append(f"{rel}: require {mod} (a C module)")
                    break
    return out


def network_requires(game_dir: Path) -> list[str]:
    """Where the game loads LuaSocket / LuaSec / https, as "file: require <module>" lines (empty when it doesn't).
    Not a refusal: the player's offline stand-ins answer them."""
    out: list[str] = []
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or is_luajit_bytecode(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = _NET_REQUIRE_RE.search(text)
        if m:
            out.append(f"{p.relative_to(game_dir).as_posix()}: require {m.group(1)}")
    return out


def three_d_needs(game_dir: Path) -> list[str]:
    """Why the game is a 3D game (empty when it isn't): a 3D library it is built on (g3d, 3DreamEngine, Menori).
    A 2D game that uses a depth effect somewhere (Hoarder's Horrible House: one cutscene) is not refused."""
    out: list[str] = []
    for lib in ("g3d", "3DreamEngine", "menori"):
        if (game_dir / lib / "init.lua").is_file() or (game_dir / "libs" / lib / "init.lua").is_file() \
                or (game_dir / "lib" / lib / "init.lua").is_file() or (game_dir / f"{lib}.lua").is_file():
            out.append(f"{lib} (a 3D library)")
    return out


def compat_issues(game_dir: Path) -> list[Issue]:
    """Scan the game's Lua for things the PSP engine can't do."""
    hits: dict[str, list[str]] = {}
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or is_luajit_bytecode(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = p.relative_to(game_dir).as_posix()
        for code, rx, _sev, _msg in COMPAT_RULES:
            if rx.search(text):
                hits.setdefault(code, []).append(rel)
    out = [Issue(Severity.WARNING, "love_experimental", EXPERIMENTAL_NOTE)]
    note = compat_note(game_dir)
    if note is not None:
        out.append(note)
    for code, _rx, sev, msg in COMPAT_RULES:
        if code in hits:
            out.append(Issue(sev, f"love_{code}", msg, hits[code][:40]))
    native = native_library_needs(game_dir)
    if native:
        out.append(Issue(Severity.WARNING, "love_native_library", NATIVE_LIB_MSG, native[:40]))
    net = network_requires(game_dir)
    if net:
        out.append(Issue(Severity.INFO, "love_offline", OFFLINE_MSG, net[:40]))
    three = three_d_needs(game_dir)
    if three:
        out.append(Issue(Severity.WARNING, "love_3d", THREE_D_MSG, three[:40]))
    waits = exact_float_waits(game_dir)
    if waits:
        out.append(Issue(Severity.INFO, "love_precise", PRECISE_MSG, waits))
    return out


def unconverted_audio(game_dir: Path) -> list[str]:
    return [p.relative_to(game_dir).as_posix() for p in walk_files(game_dir, max_depth=8)
            if p.suffix.lower() in AUDIO_CONVERT]


# ---- per-game fixes: none ------------------------------------------------------------------------------------
# Games are test cases: what one needs becomes an engine feature (double-precision Lua numbers, a second virtual
# gamepad through controls.cfg pad2: actions, ...). A library copy an older PSPURP patched for one game is marked by
# FIX_MARK and offered a rebuild (LoveSystem.build_state).


def _append_require(main: Path, module: str) -> None:
    if not main.is_file():
        return
    s = main.read_text(encoding="utf-8", errors="replace")
    line = f'require("{module}")'
    if line not in s:
        s = s.rstrip("\n") + "\n\n" + line + "\n"
        main.write_text(s, encoding="utf-8", newline="\n")


# ---- automatic general fixes ---------------------------------------------------------------------------
def convert_audio(game_dir: Path, rep, cancel, converted: Optional[list] = None) -> dict[str, str]:
    """Every .wav/.ogg/.flac → .mp3 (44.1 kHz stereo) next to it, originals removed. Returns failures; the original
    names (game-relative) of the converted files are added to ``converted``."""
    jobs = [p for p in walk_files(game_dir, max_depth=8) if p.suffix.lower() in AUDIO_CONVERT]
    failed: dict[str, str] = {}
    if not jobs:
        return failed
    ff = audio.find_ffmpeg()
    if not ff:
        for p in jobs:
            failed[p.relative_to(game_dir).as_posix()] = "ffmpeg is missing, so this sound couldn't be converted to MP3"
        return failed
    done = [0]

    def conv(p: Path) -> None:
        if cancel is not None and cancel.cancelled:
            return
        mp3 = p.with_suffix(".mp3")
        try:
            subprocess.run([ff, "-v", "error", "-y", "-i", str(p), "-vn", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                            str(mp3)], check=True, capture_output=True, timeout=600, creationflags=audio.NO_WINDOW)
            p.unlink()
            if converted is not None:
                converted.append(p.relative_to(game_dir).as_posix())
        except (OSError, subprocess.SubprocessError) as e:
            failed[p.relative_to(game_dir).as_posix()] = "the sound couldn't be converted to MP3"
            mp3.unlink(missing_ok=True)
        done[0] += 1
        rep(done[0] / len(jobs), f"Converting sounds… {done[0]} of {len(jobs)}")

    with ThreadPoolExecutor(2) as ex:
        list(ex.map(conv, jobs))
    check(cancel)
    return failed


def conf_values(game_dir: Path) -> dict[str, str]:
    """``t.window.title`` / ``t.identity`` / ``t.window.width`` … from conf.lua (simple assignments only)."""
    out: dict[str, str] = {}
    conf = game_dir / "conf.lua"
    if not conf.is_file():
        return out
    try:
        text = conf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for m in re.finditer(r"t\.(window\.)?(title|identity|width|height)\s*=\s*(\"([^\"]*)\"|'([^']*)'|(\d+))", text):
        key = m.group(2)
        val = m.group(4) if m.group(4) is not None else (m.group(5) if m.group(5) is not None else m.group(6))
        out.setdefault(key, val)
    return out


IMGSIZES = "psp_imgsizes.lua"
ATLASES = "psp_atlases.lua"     # card copy: sprite atlases cut into frame pages (see _split_atlas)
ATLAS_PAGE = 512   # next to psp_config.lua: images stored smaller at import -> their original size
_WINDOW_RE = re.compile(r"\.window\.(width|height)\s*=\s*(\d+)")


def window_size(game_dir: Path) -> tuple[int, int]:
    """conf.lua's ``t.window.width/height`` (any name for ``t``; LÖVE's 800x600 when absent, 1920x1080 for a
    fullscreen window without a size)."""
    try:
        text = (game_dir / "conf.lua").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    found = {m.group(1): int(m.group(2)) for m in _WINDOW_RE.finditer(text)}
    if "width" not in found and "height" not in found and re.search(r"\.window\.fullscreen\s*=\s*true", text):
        return 1920, 1080   # fullscreen without a size: the desktop's resolution (the engine assumes 1920x1080 too)
    return found.get("width", 800), found.get("height", 600)


CARD_META = "love_card.json"
CARD_VERSION = 10
TEXTURE_BUDGET = 16 * 1024 * 1024   # bytes of textures the pictures may take on the PSP (see make_card_copy)
PCM_FILE_MAX = 96 * 1024        # MP3s up to this size (sound effects, ~5 s) go to the card decoded as well
PCM_BUDGET = 8 * 1024 * 1024    # card bytes of decoded sound per game


def card_dir(gdir: Path) -> Path:
    """``<library>/games/<id>/card``: the memory-stick copies of files that differ from the library's (the library
    keeps the original game; same place as the AGS card copy)."""
    return Path(gdir).parent / "card"


def _stamp(p: Path) -> list:
    st = p.stat()
    return [st.st_size, st.st_mtime_ns]


_QUAD_TABLE = re.compile(r"x\s*=\s*(-?\d+)\s*,\s*y\s*=\s*(-?\d+)\s*,\s*width\s*=\s*(\d+)\s*,\s*height\s*=\s*(\d+)")


def _atlas_frames(game_dir: Path, pictures: list) -> dict:
    """Frame rectangles (x, y, w, h in atlas pixels, metadata order) for the pictures that come with sprite-atlas
    metadata: Sparrow / Starling XML (<SubTexture x y width height rotated>, imagePath or the same name), TexturePacker
    / Aseprite JSON ("frames": {"frame": {x, y, w, h}, "rotated"}, meta.image or the same name), and Lua files
    holding frame tables (x = .., y = .., width = .., height = ..: FNF Rewritten's sprites/*.lua, made from its XML)
    that name the picture in a string ("week4/girlfriend" -> images/png/week4/girlfriend.png; the longest name that
    ends a picture's path wins). Only these pictures are cut into frames. Rotated frames keep their atlas rectangle."""
    import json as _json
    out: dict = {}
    by_path = {q.resolve(): q for q in pictures}
    lua_sets: list = []   # (names, rects)
    for f in walk_files(game_dir, max_depth=10):
        suf = f.suffix.lower()
        if suf not in (".xml", ".json", ".lua") or f.stat().st_size > 8_000_000:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rects: list = []
        target = None
        if suf == ".xml" and "<SubTexture" in text:
            m = re.search(r'imagePath\s*=\s*"([^"]+)"', text)
            target = (f.parent / m.group(1)) if m else f.with_suffix(".png")
            for st in re.finditer(r"<SubTexture\b([^>]*)>", text):
                at = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', st.group(1)))
                try:
                    x, y, w, h = (int(float(at[k])) for k in ("x", "y", "width", "height"))
                except (KeyError, ValueError):
                    continue
                rects.append((x, y, h, w) if at.get("rotated") == "true" else (x, y, w, h))
        elif suf == ".json" and '"frames"' in text:
            try:
                js = _json.loads(text)
            except ValueError:
                continue
            fr = js.get("frames") if isinstance(js, dict) else None
            items = fr.values() if isinstance(fr, dict) else fr if isinstance(fr, list) else []
            for it in items:
                r = it.get("frame") if isinstance(it, dict) else None
                if isinstance(r, dict) and all(k in r for k in ("x", "y", "w", "h")):
                    x, y, w, h = int(r["x"]), int(r["y"]), int(r["w"]), int(r["h"])
                    rects.append((x, y, h, w) if it.get("rotated") is True else (x, y, w, h))
            img = js.get("meta", {}).get("image") if isinstance(js.get("meta"), dict) else None
            target = (f.parent / img) if img else f.with_suffix(".png")
        elif suf == ".lua":
            found = [tuple(int(v) for v in m) for m in _QUAD_TABLE.findall(text)]
            if len(found) >= 4:
                names = {n.replace("\\", "/").strip("/").lower().removesuffix(".png")
                         for n in re.findall(r'["\']([^"\'\n]{1,200})["\']', text)}
                lua_sets.append(({n for n in names if n}, found))
            continue
        if target is not None and rects and target.resolve() in by_path:
            out[by_path[target.resolve()]] = rects
    for q in pictures:
        if q in out:
            continue
        key = q.with_suffix("").as_posix().lower()
        best = None
        for names, rects in lua_sets:
            for n in names:
                if (key == n or key.endswith("/" + n)) and (best is None or len(n) > best[0]):
                    best = (len(n), rects)
        if best:
            out[q] = best[1]
    return out


# a page of 256 colours whose smooth areas are off by more than this (mean, 0-255) would show banding: 32-bit
PAGE_BANDING = 3.5


def _page_banding(im) -> float:
    """Mean error of the 256-colour page in its smooth, opaque areas (where banding shows; flat cartoon colours
    stay exact, painted gradients do not): FNF's characters 1.5-2.7, smooth gradients 4.2+."""
    from PIL import Image, ImageChops, ImageFilter, ImageStat
    q = im.quantize(colors=256, method=Image.Quantize.FASTOCTREE).convert("RGB")
    luma = im.convert("RGB").convert("L")
    smooth = ImageChops.multiply(luma.filter(ImageFilter.FIND_EDGES).point(lambda v: 255 if v < 6 else 0),
                                 im.getchannel("A").point(lambda v: 255 if v == 255 else 0))
    st = ImageStat.Stat(ImageChops.difference(im.convert("RGB"), q).convert("L"), mask=smooth)
    return st.mean[0] if st.count[0] else 0.0


def _r32z(im) -> bytes:
    """A 32-bit page (.t8z name, "R32Z" header): u16 width, height, 0, zlib(RGBA), transparent pixels black."""
    import struct, zlib
    from PIL import Image
    im = im.convert("RGBA")
    black = Image.new("RGBA", im.size, (0, 0, 0, 0))
    im = Image.composite(im, black, im.getchannel("A").point(lambda v: 255 if v else 0))
    return b"R32Z" + struct.pack("<HHH", im.size[0], im.size[1], 0) + zlib.compress(im.tobytes(), 9)


def _write_small(p: Path, ow: int, oh: int, few: bool, k: float, dst: Path) -> None:
    """The picture at scale k, as the card copy stores pictures."""
    from PIL import Image
    with Image.open(p) as im:
        im.load()
        nw, nh = max(1, round(ow * k)), max(1, round(oh * k))
        out = im.resize((nw, nh), Image.NEAREST if few else Image.LANCZOS)
        fmt = "PNG" if p.suffix.lower() == ".png" else "JPEG"
        if fmt == "JPEG" and out.mode not in ("RGB", "L"):
            out = out.convert("RGB")
    dst.parent.mkdir(parents=True, exist_ok=True)
    out.save(dst, fmt, **({"quality": 92} if fmt == "JPEG" else {"optimize": True}))


def _t8z(im) -> bytes:
    """A page as the engine's .t8z: "T8Z1", u16 width, height, colours, the palette (RGBA bytes), zlib(indices).
    256 colours with alpha: an 8-bit paletted texture on the PSP, a quarter of RGBA's memory, loaded with no decode
    (FNF: three characters' animations stay loaded at once)."""
    import struct, zlib
    from PIL import Image
    q = im.quantize(colors=256, method=Image.Quantize.FASTOCTREE)
    pal = q.getpalette(rawmode="RGBA")[: 4 * 256]
    n = len(pal) // 4
    used = max(q.tobytes()) + 1
    n = max(1, min(n, used))
    out = bytearray()
    for j in range(n):
        r, g, b, a = pal[4 * j: 4 * j + 4]
        out += bytes((r, g, b, a) if a else (0, 0, 0, 0))   # transparent: one colour, black (as the engine's PNG path)
    return b"T8Z1" + struct.pack("<HHH", q.size[0], q.size[1], n) + bytes(out) + zlib.compress(q.tobytes(), 9)


def _split_atlas(p: Path, k: float, cd: Path, rel: str, rects: list) -> Optional[dict]:
    """A big sprite atlas cut into its frames (the metadata's rectangles, each trimmed to its opaque pixels and
    scaled by k), packed in ATLAS_PAGE pages in metadata order (an animation's frames share pages) under
    <rel>.pages/. Returns the manifest entry, or None (no frames, or a frame too big for a page)."""
    from PIL import Image
    with Image.open(p) as im:
        im = im.convert("RGBA")
        W, H = im.size
        alpha = im.getchannel("A")
        isl, seen = [], set()
        for (x, y, w, h) in rects:
            x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
            if x1 <= x0 or y1 <= y0 or (x0, y0, x1, y1) in seen:
                continue
            seen.add((x0, y0, x1, y1))
            box = alpha.crop((x0, y0, x1, y1)).getbbox()
            if box:   # trimmed to its opaque pixels; the frame's rectangle kept for the engine's quad match
                isl.append((x0 + box[0], y0 + box[1], box[2] - box[0], box[3] - box[1], (x0, y0, x1 - x0, y1 - y0)))
        if len(isl) < 4:
            return None
        pad = 1
        place = []   # (island, page, px, py, pw, ph)
        page, cx, cy, rowh = 0, 0, 0, 0
        for (x, y, iw, ih, fr) in isl:
            pw, ph = max(1, round(iw * k)), max(1, round(ih * k))
            if pw + 2 * pad > ATLAS_PAGE or ph + 2 * pad > ATLAS_PAGE:
                return None
            if cx + pw + 2 * pad > ATLAS_PAGE:
                cx, cy, rowh = 0, cy + rowh, 0
            if cy + ph + 2 * pad > ATLAS_PAGE:
                page, cx, cy, rowh = page + 1, 0, 0, 0
            place.append(((x, y, iw, ih, fr), page, cx + pad, cy + pad, pw, ph))
            cx += pw + 2 * pad
            rowh = max(rowh, ph + 2 * pad)
        # each page only as big as its frames: the engine keeps just those rows and columns in memory
        ext = [[1, 1] for _ in range(page + 1)]
        for _, pg, px, py, pw, ph in place:
            ext[pg][0] = max(ext[pg][0], px + pw + pad)
            ext[pg][1] = max(ext[pg][1], py + ph + pad)
        pages = [Image.new("RGBA", (ew, eh), (0, 0, 0, 0)) for ew, eh in ext]
        for (x, y, iw, ih, _fr), pg, px, py, pw, ph in place:
            pages[pg].paste(im.crop((x, y, x + iw, y + ih)).resize((pw, ph), Image.LANCZOS), (px, py))
    names = []
    for i, pim in enumerate(pages):
        name = f"{rel}.pages/{i + 1}.t8z"
        dst = cd / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(_r32z(pim) if _page_banding(pim) > PAGE_BANDING else _t8z(pim))
        names.append(name)
    return {"k": k, "pages": names,
            "isl": [(x, y, iw, ih, pg + 1, px, py, pw, ph) + fr for (x, y, iw, ih, fr), pg, px, py, pw, ph in place]}


def make_card_copy(gdir: Path, cancel=None) -> list[str]:
    """Pictures that can never appear at full size on the PSP, stored smaller in the card copy (the library's files
    are never written). A game drawn for a window larger than 480x272 runs on a virtual screen scaled by
    s = min(480/w, 272/h); a picture is kept at s times its size (at most 1024 px a side) when it is over 512 px, or
    a full-colour one over 128 px on a screen scaled below 0.75 (DUD's 200 341x341 pictures at 0.3 would otherwise
    take 50 MB as textures). Pixel art (<= 256 colours) is resized nearest-neighbour and left alone under 512 px.
    The card copy also gets psp_imgsizes.lua: "game/<path>" -> {original width, height}, which the engine reports
    and draws at, so the game behaves as with the original files. Returns notes."""
    from PIL import Image
    gdir = Path(gdir)
    game_dir = gdir / "game"
    cd = card_dir(gdir)
    w, h = window_size(game_dir)
    s = min(480 / w, 272 / h, 1.0)
    meta: dict = {"version": CARD_VERSION, "files": {}}
    sizes: dict[str, tuple[int, int]] = {}
    # first pass: every picture's size, colours and the scale the rules give it
    plan: list[tuple[Path, int, int, bool, float]] = []
    for p in walk_files(game_dir, max_depth=10):
        if p.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            continue
        if cancel is not None:
            check(cancel)
        try:
            with Image.open(p) as im:
                ow, oh = im.size
                big = max(ow, oh)
                few = im.mode == "P" or (big <= 2048 and im.mode in ("RGB", "RGBA", "L", "LA")
                                         and im.getcolors(256) is not None)
        except (OSError, ValueError):
            continue
        k = 1.0
        if not (big <= 128 or (big <= 512 and s > 0.75) or (few and big <= 512)):
            k = s
        plan.append((p, ow, oh, few, k))
    # One scale for every big full-colour picture, so all of a game's sprites are equally sharp (a per-picture cap
    # of 1024 px kept FNF's 4096 px Daddy Dearest at 0.175 but its 8192 px Boyfriend / Girlfriend at 0.0875: much
    # blockier side by side). The scale fits the pictures that can be on screen together, approximated by the 4
    # largest (FNF: Girlfriend, Boyfriend, the week's opponent and stage), into TEXTURE_BUDGET of textures
    # (4 bytes a pixel in full colour, 1 for <= 256 colours). The engine splits textures over 512 px into tiles.
    # Pictures within a quarter of the budget (backgrounds, small sheets) keep the on-screen scale.
    share = TEXTURE_BUDGET / 4
    def nbytes(ow, oh, few, k): return ow * k * oh * k * (1 if few else 4)
    sized = sorted(((nbytes(ow, oh, few, k), few) for _p, ow, oh, few, k in plan), reverse=True)[:4]
    big = sum(b for b, few in sized if b > share and not few)
    rest = sum(b for b, few in sized if not (b > share and not few))
    if big and big + rest > TEXTURE_BUDGET:
        f = (max(TEXTURE_BUDGET - rest, share) / big) ** 0.5
        plan = [(p, ow, oh, few, k * f if not few and nbytes(ow, oh, few, k) > share else k)
                for p, ow, oh, few, k in plan]
    atlases: dict[str, dict] = {}
    frames = _atlas_frames(game_dir, [q for q, *_ in plan])
    for p, ow, oh, few, k in plan:
        if k > 0.85 or max(ow, oh) * k < 32:
            continue
        rel = p.relative_to(gdir).as_posix()
        # a big sprite atlas: its frames at the on-screen scale s, in pages the engine pages in and out (LRU), not
        # the whole sheet squeezed to fit (FNF Rewritten's 8192 px characters drawn from 1024 px sheets looked
        # blocky); the atlas file itself becomes a 1x1 placeholder
        # Only with frame metadata; the engine still checks every Quad the game makes against the frames and falls
        # back to the whole picture (full, stored as any other picture) for that Image when one does not fit.
        if not few and max(ow, oh) > 1024 and p.suffix.lower() == ".png" \
                and p in frames:
            try:
                entry = _split_atlas(p, min(1.0, s), cd, rel, frames[p])
                if entry:
                    full = f"{rel}.pages/full.png"
                    _write_small(p, ow, oh, few, k, cd / full)
                    entry["pages"].append(full)   # listed with the pages for the sync; the manifest names it apart
                    entry.update(full=full, ow=ow, oh=oh)
            except (OSError, ValueError, MemoryError):
                entry = None
            if entry:
                for name in entry["pages"]:
                    meta["files"][name] = {"src": rel, "source": _stamp(p), "card_size": (cd / name).stat().st_size,
                                           "sha": file_sha256(cd / name)}
                dst = cd / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGBA", (1, 1), (0, 0, 0, 0)).save(dst, "PNG")
                meta["files"][rel] = {"source": _stamp(p), "card_size": dst.stat().st_size, "sha": file_sha256(dst)}
                key = p.relative_to(game_dir.parent).as_posix()
                sizes[key] = (ow, oh)
                atlases[key] = entry
                continue
        try:
            dst = cd / rel
            _write_small(p, ow, oh, few, k, dst)
            meta["files"][rel] = {"source": _stamp(p), "card_size": dst.stat().st_size, "sha": file_sha256(dst)}
            sizes[p.relative_to(game_dir.parent).as_posix()] = (ow, oh)   # "game/<path>", as the engine resolves it
        except (OSError, ValueError):
            continue
    cd.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []
    pcms = _card_sounds(gdir, cd, meta, cancel)
    if pcms:
        notes.append(f"{plural(pcms, 'short sound')} {'goes' if pcms == 1 else 'go'} to the PSP decoded, so playing "
                     f"{'it' if pcms == 1 else 'them'} costs the game no time.")
    lines = ["-- images stored smaller for the PSP (pspurp card copy): path -> original width, height", "return {"]
    lines += [f"  [{lua_quote(k)}] = {{ {v[0]}, {v[1]} }}," for k, v in sorted(sizes.items())]
    lines.append("}")
    side = cd / IMGSIZES
    side.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    meta["imgsizes"] = {"card_size": side.stat().st_size, "sha": file_sha256(side)}
    alines = ["-- sprite atlases cut into frame pages (pspurp card copy): path -> { k, pages, islands", "--   {x, y, w, h (atlas pixels, trimmed), page, px, py, pw, ph (page pixels), fx, fy, fw, fh (the frame)};\n--   full: the whole picture, smaller }", "return {"]
    for key, e in sorted(atlases.items()):
        alines.append(f"  [{lua_quote(key)}] = {{ k = {e['k']:.4f}, ow = {e['ow']}, oh = {e['oh']}, "
                      f"full = {lua_quote(e['full'])}, pages = {{ "
                      + ", ".join(lua_quote(n) for n in e["pages"] if n != e["full"])
                      + " }, isl = {")
        alines += ["    {" + ",".join(str(v) for v in i) + "}," for i in e["isl"]]
        alines.append("  } },")
    alines.append("}")
    aside = cd / ATLASES
    aside.write_text("\n".join(alines) + "\n", encoding="utf-8", newline="\n")
    meta["atlases"] = {"card_size": aside.stat().st_size, "sha": file_sha256(aside)}
    (cd / CARD_META).write_text(json.dumps(meta), encoding="utf-8")
    if atlases:
        notes.insert(0, f"{plural(len(atlases), 'sprite atlas', 'sprite atlases')} {'goes' if len(atlases) == 1 else 'go'} to the PSP "
                        "cut into frames at screen size.")
    if sizes:
        notes.insert(0, f"{plural(len(sizes), 'large picture')} {'goes' if len(sizes) == 1 else 'go'} to the PSP stored smaller "
                        f"(the library keeps the originals); the game still sees the original size.")
    return notes


def _card_sounds(gdir: Path, cd: Path, meta: dict, cancel=None) -> int:
    """Short MP3s (sound effects) decoded into the card copy as <name>.pcm next to their .mp3: "PCM1", rate,
    channels, frames (u32 little-endian), then 16-bit stereo frames at 44.1 kHz. The engine loads one with a single
    file read instead of decoding on the Media Engine (~100-300 ms a sound on a PSP, a visible freeze when a game
    makes its sounds on first use). Smallest first, at most PCM_BUDGET bytes. Returns how many were written."""
    import struct
    ff = audio.find_ffmpeg()
    if not ff:
        return 0
    mp3s = sorted((p.stat().st_size, p) for p in walk_files(Path(gdir) / "game", max_depth=10)
                  if p.suffix.lower() == ".mp3" and 0 < p.stat().st_size <= PCM_FILE_MAX)
    used = n = 0
    for _size, p in mp3s:
        if cancel is not None:
            check(cancel)
        try:
            raw = subprocess.run([ff, "-v", "error", "-i", str(p), "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "2",
                                  "-ar", "44100", "-"], check=True, capture_output=True, timeout=120,
                                 creationflags=audio.NO_WINDOW).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        frames = len(raw) // 4
        if not frames or used + len(raw) > PCM_BUDGET:
            continue
        rel = p.relative_to(gdir).as_posix()
        crel = rel[:-4] + ".pcm"
        dst = cd / crel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(struct.pack("<4sIII", b"PCM1", 44100, 2, frames) + raw[:frames * 4])
        meta["files"][crel] = {"src": rel, "source": _stamp(p), "card_size": dst.stat().st_size, "sha": file_sha256(dst)}
        used += len(raw)
        n += 1
    return n


def card_files(gdir: Path) -> dict[str, tuple[Path, int, str]]:
    """{rel: (card copy path, size, sha256)} of the card copy, for the pictures whose library file is unchanged
    since; psp_imgsizes.lua with them."""
    cd = card_dir(Path(gdir))
    try:
        meta = json.loads((cd / CARD_META).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if meta.get("version") != CARD_VERSION:
        return {}
    out: dict[str, tuple[Path, int, str]] = {}
    for rel, info in meta.get("files", {}).items():
        try:
            p = cd / rel
            if _stamp(Path(gdir) / info.get("src", rel)) == info["source"] and p.stat().st_size == info["card_size"]:
                out[rel] = (p, info["card_size"], info["sha"])
        except (OSError, KeyError, TypeError):
            continue
    side = meta.get("imgsizes")
    if side and (cd / IMGSIZES).is_file():
        out[IMGSIZES] = (cd / IMGSIZES, side["card_size"], side["sha"])
    aside = meta.get("atlases")
    if aside and (cd / ATLASES).is_file():
        out[ATLASES] = (cd / ATLASES, aside["card_size"], aside["sha"])
    return out


# ---- psp_assets.pak: the game's small files in one archive --------------------------------------------------------
# On a PSP card every file open is a FAT path walk (~20 ms; ~43 ms per small file with its read): Whale Lord's 584
# pictures took 25 s loose, 0.23 s from one archive. The engine (pspurp-love native/src/pak.c) mounts
# psp_assets.pak from the game's card folder and reads every file it holds from there (pictures, fonts, short
# sounds in C; love.filesystem, require, loadfile in Lua); files it does not hold are opened as before. Every file
# also stays loose in game/, so the pak is only a fast path. Format (little-endian): b"LPAK", u32 1, u32 count,
# u32 index bytes, then (u32 offset, u32 length, u16 name length, name) per file, then the data; names are the
# paths the engine opens ("game/<path>").
PAK = "psp_assets.pak"
PAK_META = "psp_assets.json"
PAK_VERSION = 1
PAK_FILE_MAX = 256 * 1024             # bigger files (streamed music, large pictures) stay loose only
PAK_TOTAL_MAX = 24 * 1024 * 1024      # card space the archive may take on top of the loose files
_PAK_SKIP_AUDIO = (".ogg", ".wav", ".flac", ".oga")   # the engine plays their .mp3 sibling when there is one


def pak_members(gdir: Path) -> list[tuple[str, Path]]:
    """(card path, file) of what goes into the pak: the card copy of a file when there is one (pictures stored
    smaller, short sounds as .pcm), else the library's; small files only, in path order, up to PAK_TOTAL_MAX."""
    gdir = Path(gdir)
    cd = card_dir(gdir)
    files: dict[str, Path] = {}
    game = gdir / "game"
    if game.is_dir():
        for p in game.rglob("*"):
            if p.is_file():
                files[p.relative_to(gdir).as_posix()] = p
    for rel, (p, _size, _sha) in card_files(gdir).items():
        if rel.startswith("game/"):
            files[rel] = p
    low = {r.lower() for r in files}
    out: list[tuple[str, Path]] = []
    total = 0
    for rel in sorted(files):
        p = files[rel]
        if rel.lower().endswith(_PAK_SKIP_AUDIO) and rel.rsplit(".", 1)[0].lower() + ".mp3" in low:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size > PAK_FILE_MAX or len(rel.encode("utf-8")) >= 500 or total + size > PAK_TOTAL_MAX:
            continue
        out.append((rel, p))
        total += size
    return out


def _pak_stamp(members: list[tuple[str, Path]]) -> str:
    h = hashlib.sha256(f"pak{PAK_VERSION}\n".encode())
    for rel, p in members:
        st = p.stat()
        h.update(f"{rel}\t{p}\t{st.st_size}\t{st.st_mtime_ns}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def write_pak(out: Path, members: list[tuple[str, Path]]) -> int:
    """Write the archive (format above); returns its size."""
    names = [rel.encode("utf-8") for rel, _p in members]
    ib = sum(10 + len(n) for n in names)
    datas = [p.read_bytes() for _rel, p in members]
    index, off = [], 16 + ib
    for n, d in zip(names, datas):
        index.append(struct.pack("<IIH", off, len(d), len(n)) + n)
        off += len(d)
    tmp = out.with_name(out.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(struct.pack("<4sIII", b"LPAK", PAK_VERSION, len(names), ib))
        f.writelines(index)
        f.writelines(datas)
    tmp.replace(out)
    return off


def ensure_pak(gdir: Path) -> Optional[tuple[Path, int, str]]:
    """The game's psp_assets.pak in its card folder, (re)written when a member changed: (path, size, sha256), or
    None when the game has no small files or it cannot be written."""
    gdir = Path(gdir)
    cd = card_dir(gdir)
    try:
        members = pak_members(gdir)
        if not members:
            return None
        stamp = _pak_stamp(members)
        out, mf = cd / PAK, cd / PAK_META
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
            if meta.get("stamp") == stamp and out.stat().st_size == meta["card_size"]:
                return out, meta["card_size"], meta["sha"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        cd.mkdir(parents=True, exist_ok=True)
        size = write_pak(out, members)
        meta = {"version": PAK_VERSION, "stamp": stamp, "files": len(members), "card_size": size, "sha": file_sha256(out)}
        mf.write_text(json.dumps(meta), encoding="utf-8")
        return out, size, meta["sha"]
    except OSError:
        return None


def card_copy_current(gdir: Path) -> bool:
    """The card copy exists and every picture in it still matches its library file."""
    cd = card_dir(Path(gdir))
    try:
        meta = json.loads((cd / CARD_META).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return meta.get("version") == CARD_VERSION and \
        len(card_files(gdir)) == len(meta.get("files", {})) + 1 + (1 if meta.get("atlases") else 0)


def lua_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


AUDIO_NAMES = "audio_names.txt"   # next to game/: the original names of the sounds converted to MP3, one per line


def read_audio_names(gdir: Path) -> list[str]:
    try:
        return [ln.strip() for ln in (Path(gdir) / AUDIO_NAMES).read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return []


def write_audio_names(gdir: Path, names: Iterable[str]) -> None:
    have = read_audio_names(gdir)
    allnames = sorted(set(have) | set(names))
    if allnames and allnames != sorted(have):
        (Path(gdir) / AUDIO_NAMES).write_text("\n".join(allnames) + "\n", encoding="utf-8", newline="\n")


def guess_audio_names(game_dir: Path) -> list[str]:
    """For a game converted before the original names were kept: the .mp3 files under the name the game's code
    uses for its sounds (.ogg or .wav, whichever it mentions more). A game whose code mentions mp3 shipped MP3s."""
    mp3s = [p for p in walk_files(game_dir, max_depth=8) if p.suffix.lower() == ".mp3"]
    if not mp3s:
        return []
    ogg = wav = 0
    texts: list[str] = []
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or is_luajit_bytecode(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if "mp3" in text:
            return []
        ogg += len(re.findall(r"\bogg\b", text))
        wav += len(re.findall(r"\bwav\b", text))
        texts.append(text)
    if not (ogg or wav):
        return []
    code = "\n".join(texts)
    default = ".ogg" if ogg >= wav else ".wav"
    out = []
    for p in mp3s:
        stem = p.stem.lower()
        ext = ".wav" if stem + ".wav" in code else ".ogg" if stem + ".ogg" in code else default   # named in the code
        out.append(p.relative_to(game_dir).with_suffix(ext).as_posix())
    return out


def write_manifest_lua(game_dir: Path, out: Path, audio_names: Iterable[str] = ()) -> None:
    """``return { [""] = {names}, ["Engine"] = {...} }``: the real file names of game/ (8.3 names on the PSP).
    A sound converted to MP3 is listed under its original name (``audio_names``): games that load every file of a
    folder by its extension still find their .ogg / .wav (the wrapper plays the .mp3 for it)."""
    listing: dict[str, list[str]] = {"": []}
    renamed = {Path(n).with_suffix(".mp3").as_posix().lower(): Path(n).name for n in audio_names}
    for p in sorted(game_dir.rglob("*")):
        rel = p.relative_to(game_dir)
        parent = rel.parent.as_posix()
        parent = "" if parent == "." else parent
        name = renamed.get(rel.as_posix().lower(), rel.name) if p.is_file() else rel.name
        listing.setdefault(parent, []).append(name)
        if p.is_dir():
            listing.setdefault(rel.as_posix(), [])
    lines = ["return {"]
    for k in sorted(listing):
        names = ",".join(lua_quote(n) for n in sorted(listing[k]))
        lines.append(f"  [{lua_quote(k)}] = {{{names}}},")
    lines.append("}")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def identity_for(title: str, conf: dict) -> str:
    ident = conf.get("identity") or re.sub(r"[^a-z0-9]+", "", title.lower())
    return ident[:24] or "lovegame"


def apply_general_fixes(gdir: Path, game_dir: Path, title: str, rep, cancel) -> Prepared:
    """Wrapper + fixes around an already copied game/ folder inside the library game dir."""
    notes: list[str] = []
    rep(0.05, "Checking the game…")
    # sounds → MP3 (the engine decodes MP3 only); a name ending in .ogg/.wav plays its .mp3 sibling
    converted: list[str] = []
    failed = convert_audio(game_dir, lambda f, m: rep(0.05 + 0.6 * f, m), cancel, converted)
    write_audio_names(gdir, converted)
    check(cancel)
    rep(0.66, "Fitting large pictures to the PSP…")
    notes += make_card_copy(gdir, cancel)
    notes += apply_library_fixes(game_dir)
    rep(0.7, "Adding the PSP wrapper…")
    wrapper = bundled_runtime("love", "wrapper")
    for name in WRAPPER_FILES:
        shutil.copyfile(wrapper / name, gdir / name)
    shutil.copytree(wrapper / "LOVE-WrapLua", gdir / "LOVE-WrapLua", dirs_exist_ok=True)
    shutil.copyfile(bundled_runtime("love", "fixes", "utf8.lua"), gdir / "utf8.lua")
    if not (game_dir / "default.ttf").is_file():
        shutil.copyfile(bundled_runtime("love", "default.ttf"), game_dir / "default.ttf")
    conf = conf_values(game_dir)
    if (game_dir / "psp_shims.lua").is_file() or (game_dir / GENERAL_SHIM).is_file():
        pass   # already prepared once (e.g. added back from a memory stick): keep its fixes
    else:
        shutil.copyfile(bundled_runtime("love", "fixes", GENERAL_SHIM), game_dir / GENERAL_SHIM)
        _append_require(game_dir / "main.lua", GENERAL_SHIM[:-4])
    version, _how = love_version(game_dir)
    compat = f", love_version = {lua_quote(version)}" if version else ""
    if keyboard_only(game_dir):
        compat += ", keyboard = true"
        notes.append("The game is played with the keyboard: the PSP buttons press its keys (d-pad = arrows and WASD, "
                     "Cross = Space, Circle = X, Start = Enter).")
    if uses_mouse(game_dir):
        compat += ", mouse = true"
    (gdir / "psp_config.lua").write_text(
        f"return {{ identity = {lua_quote(identity_for(title, conf))}, title = {lua_quote(title)}, "
        f"font = \"default.ttf\"{compat} }}\n", encoding="utf-8", newline="\n")
    if version:
        notes.append(f"Made for LÖVE {short_version(version)}: it runs in the PSP player's compatibility mode.")
    write_manifest_lua(game_dir, gdir / "manifest.lua", read_audio_names(gdir))
    (gdir / "save").mkdir(exist_ok=True)
    rep(1.0, "LÖVE game ready.")
    return Prepared(title, "game/main.lua", notes, failed)


# Fixes for libraries many LÖVE games ship (not per game): (file name, regex, replacement, note)
LIBRARY_FIXES = (
    # deflatelua (Advanced Tiled Loader and others): the PSP engine's Lua numbers are single precision, so the
    # 32-bit Adler-32 / CRC-32 checksums never match and every compressed Tiled map fails with "crc error". The
    # check is skipped; the data itself decompresses correctly. Still needed (2026-11-30: Soulstice stops with a deflate
    # error without it).
    ("deflatelua.lua", re.compile(r"if disable_crc == nil then disable_crc = false end"),
     "if disable_crc == nil then disable_crc = true end -- PSP: 32-bit checksums need double precision",
     "The game's deflate library skips its 32-bit checksums (the PSP's Lua numbers can't hold them)."),
)


def apply_library_fixes(game_dir: Path) -> list[str]:
    """Patch the known libraries inside the game (see :data:`LIBRARY_FIXES`); returns notes for what was patched."""
    notes: list[str] = []
    for p in lua_files(game_dir):
        for name, rx, repl, note in LIBRARY_FIXES:
            if p.name.lower() != name:
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="surrogateescape")
            except OSError:
                continue
            new, n = rx.subn(repl, text)
            if n:
                p.write_text(new, encoding="utf-8", errors="surrogateescape", newline="")
                if note not in notes:
                    notes.append(note)
    return notes


def set_config_field(cfg: Path, key: str, lua_value: Optional[str]) -> bool:
    """Add ``key = lua_value`` to a game's psp_config.lua (made by :func:`apply_general_fixes`) when it isn't there.
    True when changed."""
    if not lua_value:
        return False
    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError:
        return False
    if re.search(rf"\b{key}\s*=", text):
        return False
    new = re.sub(r"\s*}\s*$", f", {key} = {lua_value} }}\n", text, count=1)
    if new == text:
        return False
    cfg.write_text(new, encoding="utf-8", newline="\n")
    return True


def set_config_version(cfg: Path, version: Optional[str]) -> bool:
    """Add ``love_version`` to a game's psp_config.lua. True when changed."""
    return set_config_field(cfg, "love_version", lua_quote(version) if version else None)


def refresh_wrapper(gdir: Path) -> bool:
    """Bring a prepared game's copy of the PSP wrapper up to the bundled one (the per-game layout copies it from the
    library folder). True when a file changed."""
    wrapper = bundled_runtime("love", "wrapper")
    changed = False
    pairs = [(wrapper / n, Path(gdir) / n) for n in WRAPPER_FILES]
    wl = wrapper / "LOVE-WrapLua"
    pairs += [(p, Path(gdir) / "LOVE-WrapLua" / p.relative_to(wl)) for p in sorted(wl.rglob("*")) if p.is_file()]
    for src, dst in pairs:
        try:
            if dst.is_file() and dst.stat().st_size == src.stat().st_size and dst.read_bytes() == src.read_bytes():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            changed = True
        except OSError:
            continue
    return refresh_fixes(gdir) or changed


# first lines of per-game shims whose fix was retired (the engine runs the game unchanged now): an old copy is
# replaced by the general shim
RETIRED_SHIMS = (b"-- PSP shims for Spectral Slash on LOVE-WrapLua (native PSP backend; OneLua also works, slower).",)
FIX_MARK = "psp_fix.txt"   # next to psp_config.lua: an older PSPURP patched this copy for one game (rebuild offered)


def refresh_fixes(gdir: Path) -> bool:
    """Bring a prepared game's fixes up to the bundled ones: the general shim is replaced by the current one.
    True when a file changed."""
    game = Path(gdir) / "game"
    changed = False
    shim = game / GENERAL_SHIM
    if shim.is_file():
        src = bundled_runtime("love", "fixes", GENERAL_SHIM)
        try:
            if shim.read_bytes() != src.read_bytes():
                shutil.copyfile(src, shim)
                changed = True
        except OSError:
            pass
    # a per-game shim an older import left (psp_shims.lua) whose fix was retired because the engine now runs the game
    # unchanged becomes the general shim (main.lua keeps its require("psp_shims")). Copies made by an older import
    # would keep that import's version otherwise (Spectral Slash kept a shim from before the engine's virtual screen
    # and was drawn at half size in the top-left corner). Matched by the first line.
    own = game / "psp_shims.lua"
    if own.is_file():
        try:
            data = own.read_bytes()
            head = data.split(b"\n", 1)[0].strip()
            src = bundled_runtime("love", "fixes", GENERAL_SHIM) if head in RETIRED_SHIMS else None
            if src is not None and src.read_bytes() != data:
                shutil.copyfile(src, own)
                changed = True
        except OSError:
            pass
    # the card copy of big pictures (games prepared before it existed, or whose pictures changed): made next to the
    # library folder, never in it
    if game.is_dir() and not card_copy_current(gdir):
        try:
            make_card_copy(gdir)
            changed = True
        except Exception:   # a picture PIL cannot handle must not stop the refresh
            pass
    return changed


def extract_zip(zip_path: Path, dest: Path, cancel) -> None:
    """Unpack a .love (or the zip fused to a LÖVE .exe) into dest; zipfile handles the prepended .exe bytes."""
    from ..archives import _extract_zip  # same safe extraction as other imports
    from ..jobs import Reporter
    _extract_zip(zip_path, dest, Reporter(None), cancel)


def is_fused_exe(path: Path) -> bool:
    """A Windows .exe with a LÖVE game zip appended (how LÖVE 11 games are distributed)."""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                return False
        if not zipfile.is_zipfile(path):
            return False
        with zipfile.ZipFile(path) as z:
            names = {n.lower().rsplit("/", 1)[-1] for n in z.namelist() if not n.endswith("/")}
        return "main.lua" in names or "conf.lua" in names
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False


def _love_zip_has_main(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            return any(n.lower() in ("main.lua", "conf.lua") or n.lower().endswith("/main.lua") for n in z.namelist())
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False


class LoveSystem(GameSystem):
    id = "love"
    label = "LÖVE (experimental)"
    long_label = "LÖVE"
    experimental = True
    experimental_note = EXPERIMENTAL_NOTE
    standalone_only = True
    # its in-game pictures are only guesses by file name: the itch cover, when there is one, wins
    prefers_store_cover = True
    manifest_kind = "love"
    extensions = (".love",)
    sfo_memsize = True     # MEMSIZE=1: the 52 MB of a PSP-2000/3000/Street (a PSP-1000 ignores it)
    controls_hint = ("Buttons arrive as a gamepad: Cross = A, Circle = B, Square = X, Triangle = Y, d-pad or stick to "
                     "move, Start = start, Select = back, Select+L = screen mode (Nearest / Sharp / Pixel-perfect / Full-res text). HOME quits.")
    saves_hint = "The game's saves are in the save folder of the game on the memory stick."

    def card_sources(self, gdir: Path) -> dict[str, tuple[Path, int, str]]:
        """Big pictures stored smaller for the PSP and psp_imgsizes.lua, from the card copy (see make_card_copy),
        and psp_assets.pak (the small files in one archive, see ensure_pak; rewritten here when a file changed)."""
        out = card_files(Path(gdir))
        pak = ensure_pak(Path(gdir))
        if pak is not None:
            out[PAK] = pak
        return out
    settings_hint = ("Select+L on the PSP cycles the screen mode (Nearest fill, Sharp fill, Pixel-perfect, Full-res text); "
                     "the choice is kept per game in psp_view.txt next to the game on the memory stick.")

    # ---- detection ----------------------------------------------------------------------------
    def detect(self, root: Path) -> Optional[Detected]:
        files = walk_files(root)
        mains = sorted((p for p in files if p.name.lower() == "main.lua"), key=lambda p: len(p.parts))
        if mains:
            gdir = mains[0].parent
            conf = conf_values(gdir)
            return Detected(self.id, gdir, conf.get("title") or humanise_name(gdir.name if gdir != root else root.name),
                            "main.lua", extra={"form": "folder"}, title_auto=not conf.get("title"))
        loves = [p for p in files if p.suffix.lower() == ".love" and _love_zip_has_main(p)]
        if loves:
            p = loves[0]
            return Detected(self.id, p.parent, humanise_name(p.stem), p.name, extra={"form": "zip"}, title_auto=True)
        exes = [p for p in files if p.suffix.lower() == ".exe" and p.stat().st_size > 64 * 1024 and is_fused_exe(p)]
        if exes:
            p = exes[0]
            return Detected(self.id, p.parent, humanise_name(p.stem), p.name, extra={"form": "zip"}, title_auto=True)
        web = webexport.find_love_export(root)
        if web is not None:
            folder = web.data.parent if web.data.parent != root else root
            return Detected(self.id, web.data.parent, humanise_name(folder.name), web.data.name,
                            notes=[webexport.WEB_NOTE + ": the LÖVE game was taken out of its love.js web export."],
                            extra={"form": "web", "web": web}, title_auto=True)
        return None

    def detect_names(self, names: Iterable[str]) -> bool:
        low = [n.lower() for n in names]
        if any(n.endswith(".love") for n in low) or webexport.love_names(low):
            return True
        has_main = any(n.rsplit("/", 1)[-1] == "main.lua" for n in low)
        has_love_dll = any(n.rsplit("/", 1)[-1] in ("love.dll", "lua51.dll") for n in low)
        return has_main or has_love_dll   # a fused .exe ships with love.dll next to it

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        f = Path(folder)
        if not ((f / "boot.lua").is_file() and (f / "love_psp.lua").is_file() and (f / "game").is_dir()
                and (f / "EBOOT.PBP").is_file()):
            return None
        title = ""
        try:
            m = re.search(r'title\s*=\s*"([^"]*)"', (f / "psp_config.lua").read_text(encoding="utf-8", errors="replace"))
            title = m.group(1) if m else ""
        except OSError:
            pass
        main = f / "game" / "main.lua"
        sha = file_sha256(main) if main.is_file() else ""
        return CardFolderInfo(self.id, title, "game/main.lua", sha, folder_game_size(f, self.is_user_file), True)

    # ---- import ---------------------------------------------------------------------------------
    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        game_dir = gdir / "game"
        game_dir.mkdir()
        rep(0.0, "Unpacking the game…")
        if det.extra.get("form") in ("zip", "web"):
            if det.extra.get("form") == "web":
                webexport.extract_love_export(det.extra["web"], game_dir, cancel)
            else:
                extract_zip(det.root / det.main_file, game_dir, cancel)
            # a .love may wrap everything in one top folder
            entries = [p for p in game_dir.iterdir() if p.name.lower() != "__macosx"]
            if len(entries) == 1 and entries[0].is_dir() and (entries[0] / "main.lua").is_file():
                inner = entries[0]
                for p in list(inner.iterdir()):
                    shutil.move(str(p), str(game_dir / p.name))
                inner.rmdir()
            title = conf_values(game_dir).get("title") or det.title
            det.title_auto = det.title_auto and not conf_values(game_dir).get("title")
        else:
            for p in walk_files(det.root, max_depth=10, limit=100000):
                check(cancel)
                rel = p.relative_to(det.root)
                t = game_dir / rel
                t.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, t)
            title = det.title
        if not (game_dir / "main.lua").is_file():
            raise PSPURPError("This LÖVE game has no main.lua, so it can't be started.")
        if luajit_bytecode_files(game_dir):   # compiled code: the PSP's Lua can't load it (and can't be scanned)
            raise UnsupportedGameError(LUAJIT_MSG, LUAJIT_ENGINE)
        if native_library_needs(game_dir):   # refused like other engines the PSP can't run (not added, not synced)
            raise UnsupportedGameError(NATIVE_LIB_MSG, NATIVE_LIB_ENGINE)
        if three_d_needs(game_dir):
            raise UnsupportedGameError(THREE_D_MSG, THREE_D_ENGINE)
        prep = apply_general_fixes(gdir, game_dir, title, rep, cancel)
        prep.notes = list(det.notes) + prep.notes
        prep.title_auto = det.title_auto
        return prep

    def own_name(self, gdir: Path) -> str:
        conf = conf_values(Path(gdir) / "game")
        return (conf.get("title") or conf.get("identity") or "").strip()

    def build_state(self, gdir: Path, rec=None) -> str:
        """OUTDATED for a library copy an older PSPURP patched for one game (``psp_fix.txt``): the engine runs games
        unchanged now, a rebuild makes the copy from the original files."""
        return OUTDATED if (Path(gdir) / FIX_MARK).is_file() else ""

    def rebuild_reason(self, state: str) -> str:
        if state == OUTDATED:
            return ("an older PSPURP changed this game's own files to run it on the PSP; the player now runs it "
                    "unchanged, so a rebuild brings back the original game.")
        return super().rebuild_reason(state)

    def player_for(self, gdir: Path, rec=None) -> str:
        """love.physics → the physics player (it wins: that player has single-precision numbers); else double
        numbers (the precise player) when the record says "precise", or, set to automatic, when the code waits for
        exact fractional values (:func:`exact_float_waits`)."""
        game_dir = Path(gdir) / "game"
        if not game_dir.is_dir():
            return ""
        if uses_physics(game_dir):
            return PHYSICS_PLAYER
        numbers = getattr(rec, "numbers", "") if rec is not None else ""
        if numbers == "precise" or (numbers != "fast" and exact_float_waits(game_dir, limit=1)):
            return PRECISE_PLAYER
        return ""

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        game_dir = Path(gdir) / "game"
        if game_dir.is_dir():
            rep.issues += compat_issues(game_dir)
            left = unconverted_audio(game_dir)
            if left:
                rep.issues.append(Issue(Severity.WARNING, "love_audio",
                                        f"{plural(len(left), 'sound file')} couldn't be converted to MP3; {'it' if len(left) == 1 else 'they'}'ll be silent.", left))
        return rep

    def pickable_images(self, gdir: Path) -> list[Path]:
        game_dir = Path(gdir) / "game"
        if not game_dir.is_dir():
            return []
        imgs = [p for p in walk_files(game_dir, max_depth=8) if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp")]

        def rank(p: Path) -> tuple:
            n = p.name.lower()
            first = 0 if any(k in n for k in ("title", "logo", "cover", "banner", "splash", "icon", "menu")) else 1
            try:
                size = -p.stat().st_size
            except OSError:
                size = 0
            return (first, size)
        return sorted(imgs, key=rank)[:60]

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        """The best single picture named like a title / logo / cover / banner (sprite sheets and atlases skipped)."""
        from ..covers import best_in_game_image
        return best_in_game_image(Path(gdir) / "game", self.pickable_images(gdir))

    # ---- PSP side ----------------------------------------------------------------------------
    def engine_eboot(self) -> Path:
        return bundled_runtime("love", "EBOOT.PBP")

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title}

    def after_install(self, folder: Path) -> None:
        (Path(folder) / "save").mkdir(exist_ok=True)

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        d = Path(folder) / "save"
        if not d.is_dir():
            return []
        return [SaveFile("save/" + p.relative_to(d).as_posix(), p) for p in sorted(d.rglob("*")) if p.is_file()]

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower()
        # psp_view.txt: the screen mode chosen on the PSP with Select+L
        return low.startswith("save/") or low in ("psp.ini", "psp_view.txt", "native_log.txt", "psp_log.txt") or low.endswith(".log")


LOVE = LoveSystem()
