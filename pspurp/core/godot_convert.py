"""The app's side of the Godot converter boundary (godot-psp ``gdconvert``, pinned in ``third_party/godot_converter``).

A Godot 2D game (a project folder, a ``.pck``, an ``.exe`` with an embedded pck, a web export) is converted on the PC
into ``psp_assets.pak`` (+ MP3s over 512 KB) for the shared player ``players/godot`` (EBOOT.PBP + rt.pak). Nothing
of Godot runs on the PC: gdconvert is pure Python, run in a ``-I`` worker process (``PSPURP --godot-worker`` when
frozen, :mod:`pspurp.core.godot_worker`), speaking JSON lines on stdout.

Library layout of a Godot game (``games/<id>/``)::

    game/      the card folder: psp_assets.pak, *.mp3, godot.json, gdrt.ini (user options), controls.cfg, save/
    source/    the game as it was added (project folder or export files): kept so a converter update or a
               texture budget change converts it again without a download (owner pick §5.2 a)
    godot/     PC-only output: report.json, gdconvert.log, source.json, options.json (the texture budget asked for)

The card folder also keeps ``icon.png`` (the project icon: the cover source, tiny).

Exports need GDRE Tools (the project recovery tool): a pinned, sha256-checked release is downloaded the first time
an export is added (owner pick §5.1 b) into ``<app data>/tools/gdre-<version>/``.

Godot 3 Mono (C#) games convert when the C# toolchain gdconvert's cs2lua runs (.NET + the patched CSharp.lua
launcher, ``$CSLUA_HOME`` layout) is set up in ``<app data>/tools/cslua/`` (or ``$PSPURP_CSLUA``; copy one with
``packaging/setup_cslua.py``); without it they are refused with a message saying so. Godot 4 .NET games are refused.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Optional

from . import paths, pbp
from .errors import Cancelled, PSPURPError, UnsupportedGameError
from .jobs import CancelToken, ProgressFn
from .workdirs import keep_log, log_note, work_dir

ENGINE = "Godot"
INFO_FILE = "godot.json"            # gdconvert's result, in the card folder (the PSP side never reads it)
PAK = "psp_assets.pak"
PLAYER_DIR = "player"               # a game's own player build in its card folder (own_player)
OPTIONS_INI = "gdrt.ini"            # user options the player reads at load (scale_mode, screen_fit, filter)
SOURCE_DIR = "source"               # games/<id>/source: the game as added
PC_DIR = "godot"                    # games/<id>/godot: icon, reports, log, options.json
OPTIONS_FILE = "options.json"       # in PC_DIR: {"budget_mb": N, "units": "psp"} (convert-time options)
PC_ONLY = ("report.json", "gdconvert.log")   # gdconvert writes these into out/: kept on the PC, never sent to the card
ICON = "icon.png"                   # the project icon gdconvert writes (cover source, kept in the card folder)
CONVERT_TIMEOUT = 60 * 60

# Texture budget choices: MB of real PSP texture RAM for the whole game (as pcore stores textures: power-of-two tiles,
# RGBA8888 where it picks it), the unit gdconvert counts in since godot-psp 1ae2e8d. Textures stay loaded for the run
# and the Godot player's heap is ~39 MB on HW, of which Lua, audio, fonts and the decode arena take ~22 MB on a real Slim
# (PPSSPP shows ~17), so 24 is the most a light game fits. The converter's own default is 18, but MonsterBG ran out of
# heap at 18 on the Slim (frame 2697, 14.9 MB of textures, texq 12-20): PSPURP converts at 15 (always passed as
# --budget) until the player unloads unused textures (#552). A build at another budget without a pick of the user's
# (games/<id>/godot/options.json) counts as outdated and is converted again at this one.
BUDGETS = (12, 15, 18, 24)
DEFAULT_BUDGET = 15
MUSIC_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128)   # MP3 rates of streamed music the converter takes (importer audio.py)
DEFAULT_MUSIC_KBPS = 96
MUSIC_ENV = "GDPSP_MUSIC_KBPS"
# Before 1ae2e8d the converter counted 2 bytes per texel (choices 6/8/12/16, default 12; ~2.5x under the real RAM).
# A pick or build in those units maps to the choice with the same place in the list (least memory .. sharpest).
BUDGET_UNITS = "psp"
OLD_UNIT_BUDGETS = {6: 12, 8: 15, 12: 18, 16: 24}
TEX_UNITS_COMMIT = "1ae2e8d17c91"
SCALE_MODES = ("", "pixel", "smooth")                   # "" = as the game asks (no key written)
SCREEN_FITS = ("", "auto", "fit", "integer", "crop")
FILTERS = ("", "nearest", "linear")
USER_KEYS = ("scale_mode", "screen_fit", "filter")

# refusal reason (gdconvert "unsupported:<kind>" / "needs:<tool>") → the one sentence shown. gdconvert sends its own
# message too (source.py MESSAGES); these are the app's words, used when it sends none or an older one.
MESSAGES = {
    "unsupported:csharp": "This Godot game uses C# with Godot 4 (.NET), which the PSP player can't run.",
    "needs:cslua": ("This Godot game uses C#. Converting it needs PSPURP's C# tools (.NET and CSharp.lua), "
                    "which aren't set up on this PC."),
    "unsupported:gdextension": "This Godot game needs native code (GDExtension/GDNative), which the PSP player can't run.",
    "unsupported:3d": "3D games aren't supported yet.",
    "unsupported:godot2": "This game was made with Godot 2 or older, which isn't supported.",
    "unsupported:encrypted": "This export is encrypted.",
    "unsupported:not_godot": "No Godot project or exported Godot game was found here.",
    "unsupported:empty": "This Godot export contains no game data.",
    "needs:gdre": "Exported Godot games need the GDRE recovery tool, which couldn't be set up.",
    "needs:gdlua": "PSPURP's script compiler for Godot games (gdlua) is missing, so the game can't be converted.",
}
WARN_TITLE = "Might not work"


class ConvertFailed(PSPURPError):
    """gdconvert crashed: ``log`` = the kept copy of its log on this PC ("" = none)."""

    def __init__(self, msg: str, log: str = "") -> None:
        super().__init__(msg)
        self.log = log


def refusal(reason: str, message: str = "") -> UnsupportedGameError:
    """``unsupported:csharp`` without the C# toolchain reads as "needs the C# tools" (gdconvert refuses Godot 3 C#
    games then too); with it, only Godot 4 .NET games are refused."""
    key = "needs:cslua" if reason == "unsupported:csharp" and cslua_home() is None else reason
    err = UnsupportedGameError(MESSAGES.get(key) or message or MESSAGES["unsupported:not_godot"], ENGINE)
    err.reason = reason
    return err


# ------------------------------------------------------------------------------------------------ the pin
def vendor_dir() -> Path:
    return paths.package_dir() / "third_party" / "godot_converter"


def available() -> bool:
    return (vendor_dir() / "gdconvert" / "__main__.py").is_file()


def pin() -> dict:
    try:
        d = json.loads((vendor_dir() / "PIN.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def converter_version() -> str:
    return str(pin().get("commit") or "")[:12]


def converter_abi() -> int:
    """The ABI of the pinned converter (``common/abi.py``'s ``ABI = <n>`` line; PIN.json ``abi`` as a fallback)."""
    try:
        m = re.search(r"(?m)^ABI\s*=\s*(\d+)", (vendor_dir() / "common" / "abi.py").read_text(encoding="utf-8"))
        if m:
            return int(m.group(1))
    except OSError:
        pass
    try:
        return int(pin().get("abi") or 0)
    except (TypeError, ValueError):
        return 0


def player_abi() -> int:
    """The ABI of the bundled shared player (runtimes.json ``godot.abi``; 0 = unknown)."""
    from .runtimes import _meta
    try:
        return int((_meta().get("godot") or {}).get("abi") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def build_rank(commit: str) -> int:
    """Where a converter commit stands among the builds this app knows (PIN.json ``history``, oldest first; the
    pinned one is the newest). -1: unknown (never called older or newer)."""
    c = (commit or "")[:12].lower()
    if not c:
        return -1
    hist = [str(h)[:12].lower() for h in (pin().get("history") or [])]
    cur = converter_version().lower()
    if cur and cur not in hist:
        hist.append(cur)
    return hist.index(c) if c in hist else -1


def outdated_build(info: dict) -> bool:
    """The build predates the pinned converter (PIN.json ``output_since``: the oldest commit whose builds need no new
    conversion, when what changed since matters for new games only; without it the pinned commit itself)."""
    r = build_rank(str(info.get("converter") or ""))
    since = build_rank(str(pin().get("output_since") or ""))
    return 0 <= r < (since if since >= 0 else build_rank(converter_version()))


# ------------------------------------------------------------------------------------------- game folders
def read_info(gdir: Path) -> dict:
    try:
        d = json.loads((Path(gdir) / INFO_FILE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def source_dir(gdir: Path) -> Path:
    """games/<id>/source of the library game whose card folder is ``gdir`` (games/<id>/game)."""
    return Path(gdir).parent / SOURCE_DIR


def pc_dir(gdir: Path) -> Path:
    return Path(gdir).parent / PC_DIR


def kept_source(gdir: Path) -> Optional[Path]:
    """The kept source's input path (what gdconvert is given), or None when it isn't on this PC."""
    return _source_input(gdir, source_dir(gdir))


def source_away(gdir: Path) -> str:
    """The folder that holds the game's original instead of this PC (originals_store), "" = none does. Read from the
    game's record: that folder isn't looked at."""
    from . import originals_store
    rec = originals_store.away(Path(gdir).parent)
    return originals_store.place_of(rec).dir if rec else ""


def source_files_away(gdir: Path) -> Optional[dict]:
    """{path: [size, SHA-256, …]} of an original kept in another folder, from the game's record; None = it isn't."""
    from . import originals_store
    return originals_store.away(Path(gdir).parent).get("files") or None


def _source_input(gdir: Path, src: Path) -> Optional[Path]:
    """The input path within ``src``, the game as added."""
    try:
        meta = json.loads((pc_dir(gdir) / "source.json").read_text(encoding="utf-8"))
        rel = str(meta.get("input") or ".")
    except (OSError, ValueError, AttributeError):
        rel = "."
    p = (src / rel) if rel != "." else src
    return p if p.exists() and src.is_dir() else None


def _music_rate(d) -> int:
    """A valid "music_kbps" of options.json / godot.json's options, else 0."""
    try:
        v = int((d or {}).get("music_kbps") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0
    return v if v in MUSIC_KBPS else 0


def read_options(gdir: Path) -> dict:
    """{"budget_mb", "music_kbps", "scale_mode", "screen_fit", "filter"}: the per-game options (0 / "" = the default, the
    game's own). ``music_kbps`` is the picked rate, else the one the build in the library says it was made with: every
    later conversion takes it again."""
    out = {"budget_mb": 0, "music_kbps": _music_rate(read_info(gdir).get("options")), "scale_mode": "", "screen_fit": "",
           "filter": ""}
    try:
        d = json.loads((pc_dir(gdir) / OPTIONS_FILE).read_text(encoding="utf-8"))
        out["music_kbps"] = _music_rate(d) or out["music_kbps"]
        mb = int(d.get("budget_mb") or 0)
        if d.get("units") != BUDGET_UNITS:              # saved by an app whose converter counted 2 B/texel
            mb = OLD_UNIT_BUDGETS.get(mb, 0)
        if mb in BUDGETS:
            out["budget_mb"] = mb
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    out.update(read_ini(Path(gdir) / OPTIONS_INI))
    return out


def read_ini(p: Path) -> dict:
    out: dict = {}
    try:
        lines = Path(p).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    allowed = {"scale_mode": SCALE_MODES, "screen_fit": SCREEN_FITS, "filter": FILTERS}
    for ln in lines:
        ln = ln.strip()
        if not ln or ln[0] in "#;" or "=" not in ln:
            continue
        k, v = (s.strip() for s in ln.split("=", 1))
        if k in allowed and v in allowed[k]:
            out[k] = v
    return out


def ini_text(opts: dict) -> str:
    """gdrt.ini body for the user keys ("" values are left out: the game's own choice)."""
    lines = ["# PSPURP per-game options (Godot player); edited in PSPURP, rewritten on every change"]
    for k in USER_KEYS:
        v = str(opts.get(k) or "")
        if v:
            lines.append(f"{k}={v}")
    return "\n".join(lines) + "\n"


def write_options(gdir: Path, opts: dict) -> tuple[bool, bool]:
    """Save the per-game options. Returns (card files changed (gdrt.ini), a reconvert is needed (budget))."""
    gdir = Path(gdir)
    cur = read_options(gdir)
    ini = gdir / OPTIONS_INI
    want = {k: str(opts.get(k, cur.get(k)) or "") for k in USER_KEYS}
    changed = False
    if any(want[k] != cur.get(k, "") for k in USER_KEYS) or (not ini.is_file() and any(want.values())):
        if any(want.values()):
            ini.write_text(ini_text(want), encoding="utf-8", newline="\n")
        else:
            ini.unlink(missing_ok=True)
        changed = True
    budget = int(opts.get("budget_mb", cur["budget_mb"]) or 0)
    if budget and budget not in BUDGETS:
        raise ValueError(f"texture budget {budget} MB")
    kbps = int(opts.get("music_kbps", cur["music_kbps"]) or 0)
    if kbps and kbps not in MUSIC_KBPS:
        raise ValueError(f"music at {kbps} kbit/s")
    if budget != cur["budget_mb"] or kbps != cur["music_kbps"]:
        pd = pc_dir(gdir)
        pd.mkdir(parents=True, exist_ok=True)
        d = {"budget_mb": budget, "units": BUDGET_UNITS}
        if kbps and (kbps != DEFAULT_MUSIC_KBPS or _music_rate(read_info(gdir).get("options")) not in (0, kbps)):
            d["music_kbps"] = kbps              # (the default needs no pick, except over a build at another rate)
        (pd / OPTIONS_FILE).write_text(json.dumps(d), encoding="utf-8")
    return changed, budget_pending(gdir) or music_pending(gdir)


def built_budget(info: dict) -> int:
    """The texture budget a build was made with, in today's units (a build from before TEX_UNITS_COMMIT is mapped)."""
    try:
        mb = int(info.get("budget_mb") or (info.get("options") or {}).get("budget_mb") or 0)
    except (TypeError, ValueError):
        return 0
    if mb and 0 <= build_rank(str(info.get("converter") or "")) < build_rank(TEX_UNITS_COMMIT):
        mb = OLD_UNIT_BUDGETS.get(mb, mb)
    return mb


def default_budget(gdir: Path) -> int:
    """The budget without a pick of the user's: the one the game's fix asks for (game_fixes), else DEFAULT_BUDGET."""
    return fix_settings(gdir).get("budget_mb") or DEFAULT_BUDGET


def fix_settings(gdir: Path) -> dict:
    """What the fix in the present build (godot.json "fix", so it goes in and out with the build) asked for."""
    from .fix_pack import SETTINGS
    fix = read_info(gdir).get("fix")
    s = fix.get("settings") if isinstance(fix, dict) else None
    return {k: v for k, v in s.items() if k in SETTINGS and v in SETTINGS[k]} if isinstance(s, dict) else {}


def wanted_budget(gdir: Path) -> int:
    """The budget the next conversion uses: the user's pick, else default_budget."""
    return read_options(gdir)["budget_mb"] or default_budget(gdir)


def budget_pending(gdir: Path) -> bool:
    """The game was converted with another texture budget than the user's pick, or (no pick) than default_budget:
    a build at an older default moves to the current one; a pick made by hand stays as it is."""
    pick = read_options(gdir)["budget_mb"]
    have = built_budget(read_info(gdir))
    if pick:
        return pick != (have or DEFAULT_BUDGET)
    return bool(have) and have != default_budget(gdir)


def music_pending(gdir: Path) -> bool:
    """The build's music has another rate than the picked one (new files that were put into a game with a pick)."""
    want, info = read_options(gdir)["music_kbps"], read_info(gdir)
    return bool(want and info) and want != (_music_rate(info.get("options")) or DEFAULT_MUSIC_KBPS)


def convert_key(gdir: Path) -> str:
    """What a conversion of this game would be made with now (a failed one isn't tried again for the same)."""
    kbps = read_options(gdir)["music_kbps"]
    return f"{converter_version()}:{wanted_budget(gdir)}" + (f":{kbps}" if kbps else "")


TOO_OLD, OUTDATED = "too-old", "outdated"     # same values as systems.base


PLAYER_FILES = ("EBOOT.PBP", "rt.pak")


def player_files(gdir: Optional[Path]) -> dict[str, Path]:
    """{"EBOOT.PBP", "rt.pak": path} in ``player/`` of a game folder, whatever is in them; {} = not both there."""
    from .systems.base import player_files_in
    return player_files_in(gdir, PLAYER_FILES)


def own_player(gdir: Optional[Path]) -> dict[str, Path]:
    """player_files of the player a game brings itself (it needs a newer one than the shared player); {} = none, only
    half of it is there, or it is damaged (player_damaged)."""
    files = player_files(gdir)
    return files if files and _player_ok(files) else {}


def player_damaged(gdir: Optional[Path]) -> bool:
    """The game brings its own player, but one of the two files is cut or something else."""
    files = player_files(gdir)
    return bool(files) and not _player_ok(files)


_PLAYER_OK: dict[tuple, bool] = {}


def _player_ok(files: dict[str, Path]) -> bool:
    try:
        key = tuple((str(p), st.st_size, st.st_mtime_ns) for p in files.values() for st in (p.stat(),))
    except OSError:
        return False
    if key not in _PLAYER_OK:
        if len(_PLAYER_OK) > 500:
            _PLAYER_OK.clear()
        _PLAYER_OK[key] = pbp.intact(files["EBOOT.PBP"]) and rt_pak_abi(files["rt.pak"]) > 0
    return _PLAYER_OK[key]


def card_player(folder: Path) -> dict[str, str]:
    """{"player/EBOOT.PBP": "EBOOT.PBP", …}: where the game's own player lies in a card folder with its own XMB icon
    (there it is the folder's EBOOT.PBP + rt.pak, and pspurp.json says so); {} = the folder has the shared player's."""
    from .systems.base import own_player_moves
    return own_player_moves(folder, PLAYER_FILES)


def rt_pak_abi(pak: Path) -> int:
    """The "ABI" entry of a player's rt.pak (LPAK v1, common/lpak.py); 0 = unknown, or the file is cut."""
    abi = 0
    try:
        with open(pak, "rb") as f:
            magic, ver, count, size = struct.unpack("<4sIII", f.read(16))
            if magic != b"LPAK" or ver != 1 or size > 1 << 22:
                return 0
            index, p, total = f.read(size), 0, os.fstat(f.fileno()).st_size
            for _ in range(count):
                off, length, n = struct.unpack_from("<IIH", index, p)
                p += 10 + n
                if off + length > total:
                    return 0
                if index[p - n:p] == b"ABI":
                    f.seek(off)
                    abi = int(f.read(min(length, 16)))
    except (OSError, ValueError, struct.error):
        return 0
    return abi


def build_state(gdir: Path) -> str:
    """TOO_OLD: made for another player ABI (the PSP player refuses it) / OUTDATED: an older converter made it, or the
    texture budget changed / "" = current (or unknown: a game folder without godot.json). A game with its own player is
    compared with that one and never due for this app's converter."""
    info = read_info(gdir)
    if not info:
        return ""
    if player_damaged(gdir):
        return TOO_OLD
    own = own_player(gdir)
    top = 0 if own or not card_player(gdir) else rt_pak_abi(Path(gdir) / "rt.pak")
    want = rt_pak_abi(own["rt.pak"]) if own else top or player_abi() or converter_abi()
    try:
        have = int(info.get("abi") or 0)
    except (TypeError, ValueError):
        have = 0
    if want and have and have != want:
        return TOO_OLD
    if own or top:
        return ""
    if outdated_build(info):
        return OUTDATED
    if budget_pending(gdir) or music_pending(gdir):
        return OUTDATED
    return ""


def card_files(info: dict) -> list[str]:
    files = [str(f) for f in (info.get("card_files") or []) if isinstance(f, str)]
    return files or [PAK]


# ------------------------------------------------------------------------------------------------- GDRE
GDRE_VERSION = "2.7.4"
_GDRE_BASE = f"https://github.com/GDRETools/gdsdecomp/releases/download/v{GDRE_VERSION}/GDRE_tools-v{GDRE_VERSION}-"
# platform → (asset, sha256, size): the release's own digests (GitHub API, checked 2026-12-17)
GDRE_ASSETS = {
    "linux": ("linux.zip", "3dc4f1244dda62e41e0c952ac00a69e60e07f3b0d5a211164806bf9d41a54758", 35295754),
    "windows": ("windows.zip", "af24c563eee501effb194d83595de64696c32547b2246034dbfb891a24bfa0ad", 42626001),
    "macos": ("macos.zip", "a148b9509c2826fcc238e81c21005bf3128bdcee1a87c3f79ad943a205aa2170", 71380501),
}
GDRE_ENV = "PSPURP_GDRE"            # a gdre_tools binary to use instead (tests, own builds)


def _platform() -> str:
    return "windows" if sys.platform == "win32" else "macos" if sys.platform == "darwin" else "linux"


def gdre_dir() -> Path:
    return paths.app_data_dir() / "tools" / f"gdre-{GDRE_VERSION}"


def _gdre_binary(d: Path) -> Optional[Path]:
    if not d.is_dir():
        return None
    pats = {"windows": ("gdre_tools*.exe",), "macos": ("*.app/Contents/MacOS/*",),
            "linux": ("gdre_tools*.x86_64", "gdre_tools*.arm64", "gdre_tools")}[_platform()]
    for pat in pats:
        for p in sorted(d.rglob(pat)):
            if p.is_file():
                return p
    return None


def gdre_path() -> Optional[Path]:
    """GDRE Tools ready to use (the env override, else the downloaded copy), or None."""
    env = os.environ.get(GDRE_ENV, "").strip()
    if env:
        return Path(env) if Path(env).is_file() else None
    return _gdre_binary(gdre_dir())


def ensure_gdre(progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None, fetch=None) -> Path:
    """GDRE Tools, downloaded (pinned release, sha256-checked) and unpacked the first time it is needed."""
    have = gdre_path()
    if have is not None:
        return have
    if os.environ.get(GDRE_ENV, "").strip():
        raise refusal("needs:gdre")
    from . import modding
    asset, sha, size = GDRE_ASSETS[_platform()]
    dl = modding.Download("gdre", "GDRE Tools", GDRE_VERSION, _GDRE_BASE + asset, sha, size,
                          "https://github.com/GDRETools/gdsdecomp",
                          f"https://github.com/GDRETools/gdsdecomp/releases/tag/v{GDRE_VERSION}")
    if progress:
        progress(0.0, f"Downloading the Godot recovery tool (GDRE Tools {GDRE_VERSION}, once)…")
    sub = (lambda f, m: progress(max(0.0, f) * 0.9 if f >= 0 else -1, m)) if progress else None
    try:
        z = modding.download(dl, sub, cancel, fetch=fetch, folder=paths.app_cache_dir() / "downloads")
    except Cancelled:
        raise
    except PSPURPError as e:
        raise PSPURPError("Exported Godot games need GDRE Tools, a free recovery tool PSPURP downloads once. "
                          f"{e}") from e
    dest = gdre_dir()
    tmp = dest.with_name(dest.name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        with zipfile.ZipFile(z) as zf:
            for m in zf.infolist():
                n = m.filename.replace("\\", "/")
                if n.startswith("/") or ".." in n.split("/") or (len(n) > 1 and n[1] == ":"):
                    continue
                zf.extract(m, tmp)
                if not m.is_dir() and (m.external_attr >> 16) & 0o111:
                    os.chmod(tmp / n, 0o755)
        b = _gdre_binary(tmp)
        if b is None:
            raise PSPURPError("The GDRE Tools download holds no program PSPURP can use.")
        if os.name != "nt":
            os.chmod(b, 0o755)
        shutil.rmtree(dest, ignore_errors=True)
        os.replace(tmp, dest)
    except (OSError, zipfile.BadZipFile) as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise PSPURPError(f"GDRE Tools couldn't be unpacked: {e}") from e
    if progress:
        progress(1.0, "GDRE Tools is ready.")
    out = gdre_path()
    if out is None:
        raise refusal("needs:gdre")
    return out


# ------------------------------------------------------------------------------------------------- C# (cs2lua)
CSLUA_ENV = "PSPURP_CSLUA"          # a cs2lua toolchain folder ($CSLUA_HOME layout) to use instead (tests, own setups)
CSLUA_LAUNCHER = ("CSharp.lua", "CSharp.lua.Launcher", "bin", "Release", "net11.0", "CSharp.lua.Launcher.dll")


def cslua_dir() -> Path:
    return paths.app_data_dir() / "tools" / "cslua"


def cslua_home() -> Optional[Path]:
    """The C# toolchain for Godot 3 Mono games (the env override, else ``<app data>/tools/cslua``) when it holds
    what cs2lua's ``driver.launcher()`` looks for (``dotnet/dotnet`` + the CSharp.lua launcher), else None."""
    env = os.environ.get(CSLUA_ENV, "").strip()
    d = Path(env).expanduser() if env else cslua_dir()
    if (d / "dotnet" / "dotnet").is_file() and d.joinpath(*CSLUA_LAUNCHER).is_file():
        return d
    return None


# ------------------------------------------------------------------------------------------------ the worker
def _worker_cmd() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--godot-worker"]
    return [sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("godot_worker.py"))]


def _env() -> dict:
    env = dict(os.environ)
    from .audio import find_ffmpeg
    ff = find_ffmpeg()
    if ff:
        env["PATH"] = str(Path(ff).parent) + os.pathsep + env.get("PATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["QT_QPA_PLATFORM"] = env.get("QT_QPA_PLATFORM") or "offscreen"     # --svg qt: QtSvg without a window
    env["GDCONVERT_COMMIT"] = converter_version() or env.get("GDCONVERT_COMMIT", "")
    # always set: cs2lua's own default is a developer path; an empty / missing folder = C# games refused
    env["CSLUA_HOME"] = str(cslua_home() or cslua_dir())
    return env


def convert_args(src: Path, out: Path, work: Path, budget: int = 0, scale_mode: str = "", screen_fit: str = "",
                 gdre: Optional[Path] = None) -> list[str]:
    # SVG textures: rsvg-convert when this PC has it (the converter's tested path), else QtSvg in the worker
    args = [str(src), str(out), "--json", "--work", str(work), "--svg", "rsvg" if shutil.which("rsvg-convert") else "qt"]
    args += ["--budget", str(int(budget or DEFAULT_BUDGET))]     # never the converter's own default (see DEFAULT_BUDGET)
    if scale_mode in ("pixel", "smooth"):
        args += ["--scale-mode", scale_mode]
    if screen_fit in ("auto", "fit", "integer", "crop"):
        args += ["--screen-fit", screen_fit]
    if gdre is not None:
        args += ["--gdre", str(gdre)]
    gdlua = paths.find_tool("gdlua")
    if gdlua:
        args += ["--gdlua", gdlua]
    return args


_STAGE_SPAN = {"detect": (0.0, 0.03), "recover": (0.03, 0.25), "import": (0.25, 0.65), "transpile": (0.65, 0.85),
               "bytecode": (0.85, 0.93), "pack": (0.93, 1.0)}
_STAGE_TEXT = {"detect": "Looking at the game…", "recover": "Recovering the project from the export…",
               "import": "Converting pictures, sounds and scenes…", "transpile": "Converting the game's scripts…",
               "bytecode": "Compiling the scripts…", "pack": "Packing the game…"}


def _fraction(ev: dict) -> float:
    a, b = _STAGE_SPAN.get(str(ev.get("stage") or ""), (0.0, 1.0))
    try:
        pct = max(0.0, min(100.0, float(ev.get("pct") or 0)))
    except (TypeError, ValueError):
        pct = 0.0
    return a + (b - a) * pct / 100.0


def _kill(proc: subprocess.Popen) -> None:
    from .renpy_convert import _kill_tree
    _kill_tree(proc)


def run_worker(args: list[str], cwd: Path, progress: Optional[ProgressFn] = None,
               cancel: Optional[CancelToken] = None, timeout: float = CONVERT_TIMEOUT,
               cmd: Optional[list[str]] = None, music_kbps: int = 0,
               env_more: Optional[dict] = None) -> tuple[int, Optional[dict], str]:
    """Run gdconvert in the worker; (exit code, the final done/error event or None, the worker's other output)."""
    kw: dict = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000      # CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True        # own process group: cancel stops GDRE / ffmpeg too
    full = (cmd or (_worker_cmd() + [str(vendor_dir())])) + list(args)
    env = {**_env(), **(env_more or {})}
    env.pop(MUSIC_ENV, None)
    if music_kbps:
        env[MUSIC_ENV] = str(music_kbps)
    proc = subprocess.Popen(full, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, env=env, **kw)
    lines: "queue.Queue[Optional[bytes]]" = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            lines.put(raw)
        lines.put(None)
    threading.Thread(target=pump, daemon=True).start()
    final: Optional[dict] = None
    other: list[str] = []
    t0 = time.monotonic()
    eof = False
    try:
        while not eof:
            try:
                raw = lines.get(timeout=0.5)
            except queue.Empty:
                raw = b""
            if raw is None:
                eof = True
            elif raw:
                text = raw.decode("utf-8", "replace").strip()
                ev = None
                if text.startswith("{"):
                    try:
                        ev = json.loads(text)
                    except ValueError:
                        ev = None
                if isinstance(ev, dict) and ev.get("event") == "progress":
                    if progress:
                        st = str(ev.get("stage") or "")
                        progress(_fraction(ev), _STAGE_TEXT.get(st) or str(ev.get("msg") or "Converting…"))
                elif isinstance(ev, dict) and ev.get("event") in ("done", "error"):
                    final = ev
                elif text:
                    other.append(text)
                    del other[:-200]
            if cancel is not None and cancel.cancelled:
                raise Cancelled()
            if time.monotonic() - t0 > timeout:
                raise ConvertFailed("The Godot converter took too long and was stopped.")
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            _kill(proc)
    return proc.returncode, final, "\n".join(other)


def convert(src: Path, out: Path, work: Path, budget: int = 0, scale_mode: str = "", screen_fit: str = "",
            gdre: Optional[Path] = None, progress: Optional[ProgressFn] = None,
            cancel: Optional[CancelToken] = None, cmd: Optional[list[str]] = None, music_kbps: int = 0,
            extra: Optional[list[str]] = None, env: Optional[dict] = None) -> dict:
    """Convert ``src`` into ``out`` (gdconvert). Returns godot.json, with the music's rate in its options. Raises
    UnsupportedGameError (``.reason``) for a refusal, ConvertFailed (``.log``) for a crash. ``extra`` / ``env``: more
    arguments / environment for the worker."""
    if cmd is None and not available():
        raise PSPURPError("This copy of PSPURP has no Godot converter.")
    Path(out).mkdir(parents=True, exist_ok=True)
    Path(work).mkdir(parents=True, exist_ok=True)
    out_log = Path(out) / "gdconvert.log"
    try:
        rc, final, other = run_worker(convert_args(src, out, work, budget, scale_mode, screen_fit, gdre) + (extra or []),
                                      Path(work), progress, cancel, cmd=cmd, music_kbps=music_kbps, env_more=env)
    except ConvertFailed as e:
        log = keep_log("godot", out_log)
        raise ConvertFailed(f"{e}{log_note(log)}", log) from e
    info = read_info(out)
    if final is not None and final.get("event") == "done" and rc == 0:
        if not info:
            log = keep_log("godot", out_log)
            raise ConvertFailed(f"The Godot converter finished but left no result.{log_note(log)}", log)
        info["options"] = dict(info.get("options") or {}, music_kbps=music_kbps or DEFAULT_MUSIC_KBPS)
        return info
    raise failure(final, other, info, out_log, Path(work))


def failure(final: Optional[dict], other: str, info: dict, out_log: Path, work: Path) -> PSPURPError:
    """The error for a worker run that ended without a result: a refusal, or ConvertFailed with the kept log."""
    reason = str((final or {}).get("reason") or info.get("reason") or "")
    message = str((final or {}).get("message") or info.get("message") or "")
    if reason.startswith(("unsupported:", "needs:")):
        err = refusal(reason, message)
        err.detail = str((final or {}).get("detail") or info.get("detail") or "")
        return err
    log = keep_log("godot", str((final or {}).get("log") or info.get("log") or "")) or keep_log("godot", out_log)
    if not log and other:
        lp = Path(work) / "worker.log"
        try:
            lp.write_text(other, encoding="utf-8")
            log = keep_log("godot", lp)
        except OSError:
            log = ""
    why = _why(str((final or {}).get("detail") or info.get("detail") or ""))
    return ConvertFailed(f"Couldn't convert this Godot game: {why}.{log_note(log)}", log)


# what gdconvert's error detail says -> the reason in the app's words
_WHY = (("GDRE recovered no", "its files couldn't be unpacked"),
        ("No space left", "the disk is full"), ("not enough space on the disk", "the disk is full"),
        ("MemoryError", "this PC ran out of memory"),
        ("TimeoutExpired", "one step took too long"),
        ("cs2lua", "its C# code couldn't be translated"),
        ("gdlua", "its scripts couldn't be compiled"))


def _why(detail: str) -> str:
    return next((text for key, text in _WHY if key in detail), "the converter stopped with an error")


def tidy_info(info: dict) -> dict:
    """godot.json as kept next to the card files: no paths of this PC."""
    out = dict(info)
    src = dict(out.get("source") or {})
    src.pop("path", None)
    out["source"] = src
    out.pop("log", None)
    return out


class InstallError(PSPURPError):
    """A finished conversion couldn't be put in place (a file in use, a full disk): worth another try later."""


def _whole_or_error(gdir: Path) -> Path:
    """The library of ``gdir`` (<library>/games/<id>/game). InstallError while an earlier swap of this game's files
    isn't put back: a second one on top would mix the two for good."""
    from . import swap_journal
    root = Path(gdir).parent.parent.parent
    if Path(gdir).parent.name in swap_journal.settle(root):
        raise InstallError("The game's files from before aren't all back in place yet, another program has one of "
                           "them open. Close it (or restart the PC) and try again.")
    return root


def install_output(out: Path, gdir: Path, info: dict) -> None:
    """Move a finished conversion (``out``) into the card folder ``gdir``: the previous card files go, the user's
    files stay (save/, gdrt.ini, controls.cfg, log/); PC-only files go to games/<id>/godot/. All or nothing: the old
    files are set aside first and deleted when every new one is in; an error puts them back (InstallError), a kill does
    at the next start (swap_journal)."""
    out, gdir = Path(out), Path(gdir)

    def inside(rel: str) -> bool:
        return ".." not in Path(rel).parts and not Path(rel).is_absolute()
    if not (out / PAK).is_file():
        raise PSPURPError("The conversion made no game file, so nothing was changed.")
    root = _whole_or_error(gdir)
    from . import swap_journal
    pd = pc_dir(gdir)
    old = read_info(gdir)
    try:
        (out / INFO_FILE).write_text(json.dumps(tidy_info(info), indent=1), encoding="utf-8")
        new = {gdir / rel: out / rel for rel in card_files(info) if inside(rel)}
        new.update({pd / n: out / n for n in PC_ONLY})
        if info.get("icon"):
            new[gdir / ICON] = out / ICON
        new[gdir / INFO_FILE] = out / INFO_FILE
        new = {d: s for d, s in new.items() if s.is_file()}
        was = [gdir / rel for rel in card_files(old) if inside(rel)] if old else []
        aside = [p for p in dict.fromkeys([*was, gdir / ICON, *new]) if p.is_file()]
        gdir.mkdir(parents=True, exist_ok=True)
        pd.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        if not old:                              # a new game: nothing was there before
            raise
        raise InstallError(f"The newly converted game couldn't be put in place ({e}). The version from before is "
                           "still there.") from e
    if not aside:                                # a new game: nothing to lose
        for d, s in new.items():
            d.parent.mkdir(parents=True, exist_ok=True)
            os.replace(s, d)
        return
    try:
        journal = swap_journal.SwapJournal(root, uuid.uuid4().hex[:8], inside=True)
    except OSError as e:
        raise InstallError(f"The newly converted game couldn't be put in place ({e}). The version from before is "
                           "still there.") from e
    try:
        for i, p in enumerate(aside):
            journal.move(p, journal.base / "old" / str(i))
        for d, s in new.items():
            journal.move(s, d)
        journal.commit()
    except BaseException as e:
        back = journal.undo()
        journal.close(remove=back)
        if isinstance(e, OSError):
            raise InstallError(f"The newly converted game couldn't be put in place ({e}). " + (
                "The version from before is still there." if back else
                "Its files from before are put back at the next sync or start of PSPURP.")) from e
        raise
    journal.close()


def reconvert(gdir: Path, progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
              cmd: Optional[list[str]] = None) -> dict:
    """Convert a library game again from its kept source (converter update, texture budget change). One kept in
    another folder is fetched first (originals_store.OriginalsError when its disk is missing)."""
    gdir = Path(gdir)
    if player_files(gdir):      # made together with it; the bundled converter's output may not fit that player
        raise PSPURPError("This game comes with its own version of the Godot player, so it can't be converted again "
                          "here: add the game again to convert it for the shared player.")
    _whole_or_error(gdir)
    from . import originals_store
    from .jobs import Reporter
    opts = read_options(gdir)
    info = read_info(gdir)
    from . import godot_fix
    kind = str((info.get("source") or {}).get("kind") or "project")
    fixed = fix_settings(gdir)
    # as the build before was made, without what only its fix asked for (that may be gone now, or say otherwise)
    kept = {k: "" if k in fixed else str((info.get("options") or {}).get(k) or "") for k in ("scale_mode", "screen_fit")}
    with work_dir(gdir.parent / f"convert-{uuid.uuid4().hex[:8]}") as tmp:       # (keeps source/ here meanwhile)
        root, src = source_dir(gdir), kept_source(gdir)
        if src is None:
            rep = Reporter(progress)
            if originals_store.fetch(gdir, tmp / SOURCE_DIR, rep.sub(0.0, 0.3), cancel):
                root, src = tmp / SOURCE_DIR, _source_input(gdir, tmp / SOURCE_DIR)
                progress = rep.sub(0.3, 1.0) if progress else None
            else:
                src = kept_source(gdir)
        if src is None:
            raise PSPURPError("The game's original files aren't on this PC any more, so it can't be converted again: "
                              "add the game again.")
        gdre = None
        if kind != "project":
            gdre = ensure_gdre(Reporter(progress).sub(0.0, 0.1) if progress else None, cancel)
        new, out, choice = godot_fix.convert(src, kind, gdir, tmp, root=root, gdre=gdre, progress=progress, cancel=cancel,
                                             cmd=cmd, again=True, budget=opts["budget_mb"],
                                             music_kbps=opts["music_kbps"], **kept)
        install_output(out, gdir, new)
        godot_fix.note(gdir, choice)
        return new


def warn_text(info: dict) -> str:
    miss = [str(m) for m in (info.get("missing") or [])]
    if not miss:
        return "Some Godot features this game uses aren't in the PSP player yet."
    shown = ", ".join(m.replace("node:", "") for m in miss[:6])
    more = f" and {len(miss) - 6} more" if len(miss) > 6 else ""
    return f"Not in the PSP player yet: {shown}{more}."


def needs_reconvert_note(state: str, away: str = "") -> str:
    """``away``: :func:`source_away` (a sync doesn't get the original from there)."""
    return ("Needs a reconvert: converted for another version of the Godot player." if state == TOO_OLD else
            "" if state != OUTDATED else
            "A newer converter (or another texture budget) makes a better build: " + (
                f"press Rebuild while the disk with its original files is connected ({away})." if away else
                "it's converted again on the next sync."))


Progress = Callable[[float, str], None]
