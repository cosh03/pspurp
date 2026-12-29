"""The app's side of the Ren'Py converter boundary. No Qt.

The converter itself (``proto/convert.py`` + its modules) and the survey analyzer (``survey/analyze.py``) live in
the renpy-study repo and keep changing there; the app runs a pinned copy in ``pspurp/third_party/renpy_converter``
(``packaging/sync_renpy_converter.py`` refreshes it, ``PIN.json`` names the commits) and never edits it. Both run in
a worker process (``renpy_worker.py``). This module is the stable API the rest of the app uses:

* :func:`find_game_dir` — the Ren'Py ``game/`` folder (``x-game`` in Android builds) of an unpacked download,
* :func:`check` — the compatibility verdict ``FULL`` / ``MOSTLY`` / ``NO`` with plain-language reasons and what will
  be degraded (the analyzer's rules),
* :func:`convert` — ``convert(src, dst, options) -> ConvertReport``: the PSP game folder (``data.pak``).

Results are cached by a fingerprint of the game's files + the converter commit + the options.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import paths, renpy_old_paks
from .errors import Cancelled, PSPURPError, ToolMissingError
from .jobs import CancelToken, ProgressFn, Reporter
from .workdirs import keep_log, log_note

SCRIPT_EXTS = (".rpy", ".rpyc", ".rpa", ".rpyb")
CACHE_KEEP = 3                       # converted games kept in the cache (each is the full data.pak)
CHECK_TIMEOUT = 15 * 60
CONVERT_TIMEOUT = 3 * 60 * 60
PAK = "data.pak"
INFO_FILE = "pspurp-renpy.json"      # check + conversion summary, next to data.pak in the game folder
TITLE_FILE = "title.png"             # the game's main-menu picture (cover source), 480 px wide


def vendor_dir() -> Path:
    return paths.package_dir() / "third_party" / "renpy_converter"


def pin() -> dict:
    try:
        return json.loads((vendor_dir() / "PIN.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def converter_version() -> str:
    return (pin().get("converter_commit") or "")[:12]


def build_rank(commit: str) -> int:
    """Where a converter commit stands among the builds this app knows (PIN.json ``history``, oldest first; the
    pinned one is the newest). -1: unknown (an unknown commit is never called older or newer)."""
    c = (commit or "")[:12].lower()
    if not c:
        return -1
    hist = [h[:12].lower() for h in (pin().get("history") or [])]
    cur = converter_version().lower()
    if cur and cur not in hist:
        hist.append(cur)
    return hist.index(c) if c in hist else -1


def info_converter(info: dict) -> str:
    """The converter commit a game folder was built with (its pspurp-renpy.json)."""
    return str((info.get("convert") or {}).get("converter") or (info.get("check") or {}).get("converter") or "")


def newer_build(card_info: dict, lib_info: dict) -> bool:
    """The card's build of a game is newer than the library's (both known to this app)."""
    a, b = build_rank(info_converter(card_info)), build_rank(info_converter(lib_info))
    return a >= 0 and b >= 0 and a > b


def outdated_build(info: dict) -> bool:
    """The library's build predates the app's pinned converter (PIN.json ``output_since``: the oldest commit whose
    builds already look like the pinned one's, when only speed / internals changed since)."""
    r = build_rank(info_converter(info))
    base = build_rank(str(pin().get("output_since") or "")) if pin().get("output_since") else -1
    return 0 <= r < (base if base >= 0 else build_rank(converter_version()))


PLAYER_FORMATS = (3, 9)              # script.bin formats the bundled player reads (vn.c SCRIPT_FORMAT_MIN..SCRIPT_FORMAT)
TOO_OLD, OUTDATED = "too-old", "outdated"


def player_formats() -> tuple[int, int]:
    """(oldest, newest) script.bin format the bundled Ren'Py player reads (PIN.json ``player_formats``)."""
    v = pin().get("player_formats")
    try:
        return int(v[0]), int(v[1])
    except (TypeError, ValueError, IndexError):
        return PLAYER_FORMATS


def script_format(folder: Path) -> int:
    """The script.bin format of a converted game folder (read from ``data.pak``, or a loose ``script.bin``);
    -1 when it can't be read (no pak, a placeholder copy, an unknown layout)."""
    import struct
    folder = Path(folder)
    try:
        with open(folder / PAK, "rb") as fh:
            head = fh.read(16)
            if head[:4] not in (b"RPK1", b"RPK2") or len(head) < 12:
                return -1
            n, idx_len = struct.unpack_from("<II", head, 4)
            fh.seek(16 if head[:4] == b"RPK2" else 12)
            idx = fh.read(min(idx_len, 1 << 20))
            pos = 0
            for _ in range(min(n, 4)):         # script.bin is listed first
                (ln,) = struct.unpack_from("<H", idx, pos)
                name = idx[pos + 2:pos + 2 + ln]
                off, _size = struct.unpack_from("<II", idx, pos + 2 + ln)
                pos += 2 + ln + 8
                if name == b"script.bin":
                    fh.seek(off)
                    sb = fh.read(8)
                    return struct.unpack_from("<I", sb, 4)[0] if sb[:4] == b"RVN1" else -1
            return -1
    except FileNotFoundError:
        pass
    except (OSError, struct.error):
        return -1
    try:
        with open(folder / "script.bin", "rb") as fh:
            sb = fh.read(8)
        return struct.unpack_from("<I", sb, 4)[0] if sb[:4] == b"RVN1" else -1
    except (OSError, struct.error):
        return -1


def build_state(info: dict, folder: Optional[Path] = None) -> str:
    """How a converted game stands against this app's converter and PSP player:

    * ``TOO_OLD``: the bundled player refuses it ("This game needs re-converting…"): its script.bin format (read
      from the pak in ``folder`` when it can be) is older than the player reads, or, without a readable pak, it was
      made by a converter commit before PIN.json ``player_format_since`` (the first commit writing a format the
      player reads);
    * ``OUTDATED``: it starts, but predates the pinned converter's output (:func:`outdated_build`);
    * ``""``: current, or unknown (nothing is ever called old on a guess)."""
    fmt = script_format(folder) if folder is not None else -1
    lo, _hi = player_formats()
    if fmt >= 0:
        if fmt < lo:
            return TOO_OLD
    else:
        since = str(pin().get("player_format_since") or "")
        r, base = build_rank(info_converter(info)), build_rank(since) if since else -1
        if 0 <= r < base:
            return TOO_OLD
    return OUTDATED if outdated_build(info) else ""


# ---------------------------------------------------------------------------------------------- detection
def find_game_dir(root: Path) -> Optional[Path]:
    """The shallowest ``game`` / ``x-game`` folder holding Ren'Py scripts or archives (analyze.find_gamedir's rule):
    a Windows / Linux / Mac (``.app/Contents/Resources/autorun/game``) or Android (``assets/x-game``) build."""
    best: Optional[Path] = None
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x.lower() not in ("__macosx", ".git")]
        if os.path.basename(d) in ("game", "x-game") and any(
                f.lower().endswith(SCRIPT_EXTS) or f.startswith("x-") for f in files):
            if best is None or len(d) < len(str(best)):
                best = Path(d)
    return best


def looks_like_renpy_names(names) -> bool:
    """A zip listing of a Ren'Py game: ``…/game/*.rpa|rpyc|rpy`` or the ``renpy/`` engine folder."""
    for n in names:
        low = n.lower().replace("\\", "/")
        parts = low.split("/")
        if len(parts) >= 2 and parts[-2] in ("game", "x-game") and low.endswith(SCRIPT_EXTS):
            return True
    return False


def game_name(gamedir: Path) -> str:
    """``config.name`` from options.rpy when the game ships its sources (else "")."""
    for name in ("options.rpy", "x-options.rpy"):
        p = Path(gamedir) / name
        try:
            m = re.search(r'define\s+config\.name\s*=\s*_?\(?\s*["\'](.+?)["\']', p.read_text("utf-8", "replace"))
        except OSError:
            continue
        if m:
            return m.group(1).strip()
    return ""


# ---------------------------------------------------------------------------------------------- the worker
def _worker_cmd() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--renpy-worker"]
    # -I: isolated (implies -P, so the script's own folder is not put on sys.path either); -X utf8: the converter
    # writes report.txt with the default encoding (game text in any language; cp1252 on Windows otherwise)
    return [sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("renpy_worker.py"))]


def _env() -> dict:
    env = dict(os.environ)
    from .audio import find_ffmpeg
    ff = find_ffmpeg()
    if ff:
        env["PATH"] = str(Path(ff).parent) + os.pathsep + env.get("PATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    if asset_cache_limit() > 0:    # converted pictures / sounds / movies, reused (off when the disk is nearly full)
        env.setdefault("RENPY_ASSET_CACHE", str(asset_cache_root()))
        env.setdefault("RENPY_ASSET_CACHE_MIN_FREE_MB", str(KEEP_FREE_MB))
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    """The worker and the ffmpeg processes it started (they would keep writing, and lock files on Windows)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                           creationflags=0x08000000, timeout=30)
        else:
            os.killpg(proc.pid, 9)
    except (OSError, subprocess.SubprocessError):
        pass
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def _run(args: list[str], cwd: Path, timeout: float, cancel: Optional[CancelToken], tick=None) -> str:
    """Run the worker; ``tick()`` is called about twice a second. Returns its output; raises on failure."""
    log = cwd / f"worker-{uuid.uuid4().hex[:8]}.log"
    kw: dict = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000      # CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True        # its own process group: cancel stops ffmpeg too
    with open(log, "wb") as lf:
        proc = subprocess.Popen(_worker_cmd() + [str(vendor_dir())] + args, cwd=str(cwd), stdout=lf,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=_env(), **kw)
        t0 = time.monotonic()
        timed_out = False
        try:
            while True:
                try:
                    proc.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if cancel is not None and cancel.cancelled:
                    raise Cancelled()
                if time.monotonic() - t0 > timeout:
                    timed_out = True
                    break
                if tick is not None:
                    tick()
        finally:
            if proc.poll() is None:
                _kill_tree(proc)
    out = log.read_text("utf-8", "replace")
    kept = log_note(keep_log("renpy", log)) if timed_out or proc.returncode != 0 else ""
    log.unlink(missing_ok=True)
    if timed_out:
        raise PSPURPError(f"The Ren'Py converter took too long and was stopped.{kept}")
    if proc.returncode != 0:
        last = [ln for ln in out.strip().splitlines() if ln.strip()][-1:] or ["no output"]
        raise PSPURPError(f"The Ren'Py converter stopped with an error: {last[0][:300]}{kept and '.' + kept}")
    return out


# ---------------------------------------------------------------------------------------------- cache
def cache_root() -> Path:
    return paths.app_cache_dir() / "renpy"


def fingerprint(gamedir: Path, options: Optional[dict] = None, old: Iterable[str] = ()) -> str:
    """Files (path + size) of the game folder, the content of its small script files, the converter commit, the
    options and the earlier builds (``old``: their checksums; the new one holds their sound numbers). Unpacking the
    same download again gives the same key."""
    h = hashlib.sha256()
    for sha in old:
        h.update(f"old {sha}\0".encode())
    h.update((pin().get("converter_commit", "") + json.dumps(options or {}, sort_keys=True)).encode())
    for p in sorted(Path(gamedir).rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(gamedir).as_posix()
        size = p.stat().st_size
        h.update(f"{rel}\0{size}\0".encode())
        if rel.lower().endswith((".rpy", ".rpyc")) and size < (1 << 20):
            h.update(p.read_bytes())
    return h.hexdigest()[:32]


CACHE_ENTRIES = 40                   # cache folders kept (checks are small; only CACHE_KEEP keep their data.pak)
STALE_WORK = 6 * 3600                # leftovers of a crashed run (out-*, check-work-*, worker-*.log)


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


ASSET_CACHE_MB = 1024                 # the converter's per-asset cache (RENPY_ASSET_CACHE), newest kept
KEEP_FREE_MB = 5 * 1024               # the cache never leaves less than this free on its disk


def asset_cache_root() -> Path:
    """Per-asset cache of the converter: a re-import or a rebuild after a converter update only redoes the pictures,
    sounds and movies whose source or conversion changed. Not inside cache_root() (its entries are pruned apart)."""
    return paths.app_cache_dir() / "renpy-assets"


def _asset_entries() -> list:
    """(last use, bytes, folder) of every finished asset entry"""
    out = []
    try:
        for sub in asset_cache_root().iterdir():
            if sub.is_dir():
                for d in sub.iterdir():
                    if not d.name.startswith(".tmp-"):
                        out.append((_mtime(d), sum(f.stat().st_size for f in d.iterdir() if f.is_file()), d))
    except OSError:
        pass
    return out


def asset_cache_bytes() -> int:
    return sum(e[1] for e in _asset_entries())


def asset_cache_limit() -> int:
    """MB the asset cache may use now: ASSET_CACHE_MB, less when the disk would keep under KEEP_FREE_MB free."""
    root = asset_cache_root()
    probe = next((p for p in (root, *root.parents) if p.exists()), None)
    try:
        free = shutil.disk_usage(probe).free if probe is not None else 0
    except OSError:
        return 0
    have = asset_cache_bytes() if root.exists() else 0
    return max(0, min(ASSET_CACHE_MB, (have + free) // (1 << 20) - KEEP_FREE_MB))


def clear_asset_cache() -> int:
    """Remove the converter's asset cache (a running conversion just converts again). Returns the bytes freed."""
    freed = 0
    for _t, size, d in _asset_entries():
        shutil.rmtree(d, ignore_errors=True)
        freed += size
    return freed


def _prune_assets(limit_mb: Optional[int] = None) -> None:
    """Oldest asset entries (by last use) go until the cache fits ``limit_mb`` (default: asset_cache_limit())."""
    if limit_mb is None:
        limit_mb = asset_cache_limit()
    root = asset_cache_root()
    entries = []
    try:
        for sub in root.iterdir():
            if not sub.is_dir():
                continue
            for d in sub.iterdir():
                if d.name.startswith(".tmp-"):
                    if time.time() - _mtime(d) > STALE_WORK:
                        shutil.rmtree(d, ignore_errors=True)
                    continue
                size = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
                entries.append((_mtime(d), size, d))
    except OSError:
        return
    total = sum(e[1] for e in entries)
    for _t, size, d in sorted(entries, key=lambda e: e[0]):
        if total <= limit_mb << 20:
            break
        shutil.rmtree(d, ignore_errors=True)
        total -= size


def _prune_cache(keep: int = CACHE_KEEP, entries: int = CACHE_ENTRIES) -> None:
    root = cache_root()
    try:
        dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=_mtime, reverse=True)
    except OSError:
        return
    now = time.time()
    for d in dirs[entries:]:
        shutil.rmtree(d, ignore_errors=True)
    for d in dirs[:entries]:
        for junk in list(d.glob("out-*")) + list(d.glob("check-work-*")) + list(d.glob("worker-*.log")):
            if now - _mtime(junk) > STALE_WORK:
                shutil.rmtree(junk, ignore_errors=True) if junk.is_dir() else junk.unlink(missing_ok=True)
    for d in [d for d in dirs[:entries] if (d / PAK).is_file()][keep:]:
        (d / PAK).unlink(missing_ok=True)


# ---------------------------------------------------------------------------------------------- check
# The verdict is strict about certainty: NO only for blockers that make the game impossible to present on the PSP
# player for sure; anything the analyzer only suspects (big custom screens, lots of Python, custom Displayables) is
# MOSTLY with a warning. The analyzer's own FULL / MOSTLY / NO (survey rules, kept raw in ``reasons``) is an input.
RULES_VERSION = "r1"                 # bump when strict_verdict's rules change
RENPY_READABLE = ((6, 18), (9, 0))   # unrpyc reads .rpyc from Ren'Py 6.18 up to 8.x; .rpy sources always work
RISKY = frozenset({"screen_gameplay", "heavy_python", "displayables", "drag", "python_speakers"})   # MOSTLY, but may not be playable


def analyzer_version() -> str:
    """Identifies the rules + the pinned analyzer (``survey/analyze.py`` content): the shared verdict cache only
    trusts a NO made by the same version."""
    try:
        h = hashlib.sha256((vendor_dir() / "survey" / "analyze.py").read_bytes()).hexdigest()[:8]
    except OSError:
        h = "none"
    return f"renpy-{RULES_VERSION}-{h}"


WARN_TEXT = [   # analyzer reasons → (code, what will be left out / may not work)
    (r"^custom-screen driven gameplay \((\d+) call screen, (\d+) interactive", "screen_gameplay",
     "Its gameplay leans on its own interactive screens ({0} calls, {1} screens). PSPURP's player runs simple "
     "button screens; others are skipped, so parts of the game may not be playable."),
    (r"^heavy Python \((\d+) classes, (\d+) py lines\)", "heavy_python",
     "It runs a lot of its own Python code ({0} classes, {1} lines). The PSP player runs only simple assignments, "
     "so minigames or systems built on it won't work."),
    (r"^heavy Python \((\d+) py lines\)", "heavy_python",
     "It runs a lot of its own Python code ({0} lines). The PSP player runs only simple assignments, so minigames "
     "or systems built on it won't work."),
    (r"^custom Displayables \((\d+)\)", "displayables",
     "Parts of the screen are drawn by its own Python code ({0} displayables); they are left out."),
    (r"^drag&drop \((\d+)\)", "drag", "It has drag-and-drop parts ({0}); the PSP has no mouse, so they are skipped."),
    (r"^Live2D", "live2d_files", "It ships Live2D files; Live2D characters can't be drawn on the PSP."),
    (r"^script-driven custom screens \((\d+): ([^)]*)\)", "custom_screens",
     "Custom screens the story opens ({1}) are skipped unless they are simple button screens."),
    (r"^shader/blur/matrixcolor \((\d+)\)", "shaders",
     "Shader, blur and colour effects ({0}) are left out; plain pictures are shown."),
    (r"^fancy ATL \((\d+)\)", "atl", "Complex animations ({0}) are simplified."),
    (r"^movies \((\d+) files", "movies", "Movies ({0} files) are converted to PSP video."),
    (r"^3D stage/camera \((\d+)\)", "camera3d", "3D camera moves ({0}) are approximated in 2D."),
    (r"^libs: (.*)", "libs", "Add-on libraries ({0}) don't run; their effects are left out."),
    (r"^renpy\.input \((\d+)\)", "input", "Typing text ({0} places) is skipped: the default answer is used."),
    (r"^timers \((\d+)\)", "timers", "Timed parts ({0}) may not time out."),
    (r"^layeredimage \((\d+)\)", "layeredimage", "Layered character pictures ({0}) work, without their conditions."),
    (r"^custom text tags (.*)", "text_tags", "Custom text effects ({0}) may show as plain text."),
    (r"^file/os access \((\d+)\)", "file_access", "Python file access ({0} places) is skipped."),
    (r"^moderate Python \((\d+) lines\)", "python",
     "It has some Python code of its own ({0} lines); only simple assignments run."),
    (r"^DynamicDisplayable \((\d+)\)", "dynamic_disp", "Pictures that change by code ({0}) show their first state."),
]
BLOCK_TEXT = {
    "no_game": "No Ren'Py game folder was found.",
    "no_script": "Its scripts couldn't be read (they may be protected or obfuscated), so there is nothing to convert.",
    "renpy_version": "It was made with Ren'Py {0}; scripts compiled by that version can't be read and the game ships "
                     "no source scripts.",
    "live2d": "Its characters are Live2D models ({0} in the script), which the PSP player can't draw.",
    "drag_called": "The story waits on drag-and-drop screens ({0}), which can't be used without a mouse.",
    "model3d": "It shows 3D models ({0}), which the PSP player can't draw.",
    "python_modules": "Its scripts import compiled Python modules ({0}), which can't run on the PSP.",
}
UNTESTED_TEXT = "It was made with Ren'Py {0}, which PSPURP hasn't been tested with."


def _version_tuple(v: str) -> Optional[tuple]:
    m = re.match(r"(\d+)\.(\d+)", v or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def strict_verdict(r: dict) -> tuple[str, list, list]:
    """``(verdict, blockers, warnings)`` from an analysis (``renpy_worker.check``); blockers / warnings are
    ``(code, plain text)``. NO only with a certain blocker; FULL only without any warning."""
    blockers: list = []
    warnings: list = []
    raw = list(r.get("reasons") or [])
    scan, a = r.get("scan") or {}, r.get("assets") or {}
    counts = scan.get("counts") or {}
    cert = r.get("certain") or {}
    if not r.get("gamedir") and r.get("verdict") == "UNKNOWN":
        return "NO", [("no_game", BLOCK_TEXT["no_game"])], []
    ver = str(r.get("renpy_version") or "").split(" ")[0]
    vt = _version_tuple(ver)
    out_of_range = vt is not None and not (RENPY_READABLE[0] <= vt < RENPY_READABLE[1])
    rpyc, ok = (list(r.get("decompiled") or [0, 0]) + [0, 0])[:2]
    if not scan.get("script_lines"):
        if out_of_range and not r.get("has_rpy_source"):
            blockers.append(("renpy_version", BLOCK_TEXT["renpy_version"].format(ver)))
        else:
            blockers.append(("no_script", BLOCK_TEXT["no_script"]))
    elif out_of_range:
        warnings.append(("untested_version", UNTESTED_TEXT.format(ver)))
    if rpyc and ok < rpyc and scan.get("script_lines"):
        warnings.append(("decompile_partial", f"{rpyc - ok} of its {rpyc} compiled scripts couldn't be read; "
                                              "those parts are missing."))
    if counts.get("live2d"):
        blockers.append(("live2d", BLOCK_TEXT["live2d"].format(counts["live2d"])))
    called = set((scan.get("call_screen_targets") or {}).keys())
    # only the worker's exact list of screens with drag statements counts (the analyzer's per-screen flag also
    # matches a viewport's ``draggable`` scrolling)
    real_drag = set(cert.get("drag_screens") or ())
    drag_called = sorted(x["name"] for x in scan.get("custom_screens") or [] if x["name"] in called
                         and x["name"] in real_drag)
    if drag_called:
        blockers.append(("drag_called", BLOCK_TEXT["drag_called"].format(", ".join(drag_called[:4]))))
    if cert.get("models_named"):
        blockers.append(("model3d", BLOCK_TEXT["model3d"].format(", ".join(cert["models_named"][:4]))))
    if cert.get("native_imported"):
        blockers.append(("python_modules", BLOCK_TEXT["python_modules"].format(", ".join(cert["native_imported"][:4]))))
    if len(cert.get("python_speakers") or ()) >= 3:
        warnings.append(("python_speakers", "Its characters are objects of its own Python code (a chat or phone system: "
                                            f"{', '.join(cert['python_speakers'][:4])}); the PSP player shows their lines "
                                            "as plain dialogue and leaves the chat screens out, so the game can't be "
                                            "played as intended."))
    have = {c for c, _ in blockers}
    for reason in raw:
        for rx, code, text in WARN_TEXT:
            m = re.match(rx, reason)
            if not m:
                continue
            if code == "live2d_files" and "live2d" in have:
                break
            if code == "drag" and "drag_called" in have:
                break
            if code == "live2d_files" and not a.get("live2d_files"):
                break       # the analyzer's Live2D reason came from the script calls: a blocker above
            warnings.append((code, text.format(*m.groups())))
            break
        else:
            if not reason.startswith("no script could be read"):
                warnings.append(("other", reason))
    if blockers:
        return "NO", blockers, warnings
    return ("MOSTLY" if warnings else "FULL"), [], warnings


@dataclass
class CheckResult:
    verdict: str = "UNKNOWN"            # FULL / MOSTLY / NO / UNKNOWN (strict: NO = certain, see strict_verdict)
    reasons: list = field(default_factory=list)       # analyzer's reasons (raw)
    blockers: list = field(default_factory=list)      # plain: why it can't run (NO)
    degraded: list = field(default_factory=list)      # plain: what is left out / simplified / may not work
    renpy_version: str = ""
    resolution: str = ""
    game_mb: float = 0.0
    images: int = 0
    audio: int = 0
    movies: int = 0
    script_lines: int = 0
    converter: str = ""
    codes: list = field(default_factory=list)         # reason codes (blockers first), shared with the verdict cache
    analyzer: str = ""                                # analyzer_version() that made this verdict
    survey_verdict: str = ""                          # the analyzer's own (survey) verdict, for reference

    @property
    def ok(self) -> bool:
        return self.verdict in ("FULL", "MOSTLY")

    @property
    def risky(self) -> bool:
        """MOSTLY, but the analyzer suspects parts of the gameplay need what the player lacks."""
        return self.verdict == "MOSTLY" and bool(RISKY & set(self.codes))

    def summary(self) -> str:
        if self.verdict == "FULL":
            return "Everything this game uses is supported by the PSP's Ren'Py player."
        if self.verdict == "MOSTLY" and "python_speakers" in self.codes:
            return ("Starts on the PSP's Ren'Py player, but its characters talk through its own chat / phone system, "
                    "which the player can't show: it can't be played as intended.")
        if self.risky:
            return ("Should start on the PSP's Ren'Py player, but parts of its gameplay rely on things the player "
                    "can't do, so it may not be fully playable.")
        if self.verdict == "MOSTLY":
            return "Runs on the PSP's Ren'Py player with some parts left out or simplified."
        return "Can't run on the PSP's Ren'Py player."

    def refusal(self, title: str) -> str:
        why = " ".join(self.blockers) or "Its scripts couldn't be read."
        return (f"“{title}” can't run on the PSP: {why} PSPURP's Ren'Py player plays classic visual novels "
                "(dialogue, pictures, music, choices), not games built on custom screens or Python.")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "CheckResult":
        return cls(**{k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__})

    @classmethod
    def from_analysis(cls, r: dict) -> "CheckResult":
        verdict, blockers, warnings = strict_verdict(r)
        scan, a = r.get("scan") or {}, r.get("assets") or {}
        res = scan.get("resolution")
        return cls(verdict, list(r.get("reasons") or []), [t for _, t in blockers], [t for _, t in warnings],
                   str(r.get("renpy_version") or ""),
                   f"{res[0]}x{res[1]}" if res else str(scan.get("resolution_guess") or ""),
                   float(a.get("game_mb") or 0), int(a.get("images") or 0), int(a.get("audio") or 0),
                   int(a.get("movie_files") or 0), int(scan.get("script_lines") or 0), converter_version(),
                   list(dict.fromkeys([c for c, _ in blockers] + [c for c, _ in warnings])), analyzer_version(),
                   str(r.get("verdict") or ""))


def check(root: Path, cancel: Optional[CancelToken] = None, progress: Optional[ProgressFn] = None) -> CheckResult:
    """Compatibility check of the Ren'Py game in ``root`` (the unpacked download; cached)."""
    root = Path(root)
    gamedir = find_game_dir(root)
    if gamedir is None:
        return CheckResult.from_analysis({"verdict": "UNKNOWN", "reasons": ["no game folder"]})
    rep = Reporter(progress)
    rep(-1, "Checking the Ren'Py game…")
    key = fingerprint(gamedir)
    cdir = cache_root() / key
    cached = cdir / "check.json"
    if cached.is_file():
        try:
            return CheckResult.from_analysis(json.loads(cached.read_text("utf-8")))
        except (OSError, ValueError):
            pass
    cdir.mkdir(parents=True, exist_ok=True)
    work = cdir / f"check-work-{uuid.uuid4().hex[:8]}"
    tmp = cdir / f"check-{uuid.uuid4().hex[:8]}.json"
    try:
        _run(["check", str(root), str(work), str(tmp), str(gamedir)], cdir, CHECK_TIMEOUT, cancel)
        r = json.loads(tmp.read_text("utf-8"))
        os.replace(tmp, cached)
    except (OSError, ValueError) as e:
        raise PSPURPError(f"The Ren'Py game couldn't be checked: {e}") from e
    finally:
        shutil.rmtree(work, ignore_errors=True)
        tmp.unlink(missing_ok=True)
    return CheckResult.from_analysis(r)


# ---------------------------------------------------------------------------------------------- convert
@dataclass
class ConvertReport:
    name: str = ""                                    # config.name as the converter read it
    statements: int = 0
    compiled: int = 0
    source_bytes: int = 0
    pak_bytes: int = 0
    seconds: float = 0.0
    unsupported: list = field(default_factory=list)   # [count, what, first example]
    converter: str = ""
    cached: bool = False
    text: str = ""

    @property
    def coverage(self) -> float:
        return 100.0 * self.compiled / self.statements if self.statements else 100.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ConvertReport":
        return cls(**{k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__})


def parse_report(text: str) -> ConvertReport:
    r = ConvertReport(text=text, converter=converter_version())
    m = re.match(r"game: (.*?)  \(", text)
    if m and m.group(1).strip() not in ("", "Ren'Py game"):
        r.name = m.group(1).strip()
    m = re.search(r"statements in labels: (\d+), compiled fully: (\d+)", text)
    if m:
        r.statements, r.compiled = int(m.group(1)), int(m.group(2))
    m = re.search(r"convert time ([\d.]+) s", text)
    if m:
        r.seconds = float(m.group(1))
    sect = text.split("unsupported / approximated", 1)[1] if "unsupported / approximated" in text else ""
    for ln in sect.splitlines()[1:]:
        m = re.match(r"\s+(\d+)\s+([^:]+): ?(.*)$", ln)
        if not m:
            if ln.strip() == "" and r.unsupported:
                break
            continue
        r.unsupported.append([int(m.group(1)), m.group(2).strip(), m.group(3).strip()[:120]])
    return r


def _options_args(options: Optional[dict]) -> list[str]:
    """``{"set": {name: value}, "layers": [..], "args": [..]}`` → converter command line."""
    o = options or {}
    args: list[str] = []
    for k, v in (o.get("set") or {}).items():
        args += ["--set", f"{k}={v}"]
    if o.get("layers"):
        args += ["--layers", ",".join(o["layers"])]
    args += [str(a) for a in o.get("args") or []]
    return args


def sound_waves(pak: Path, cancel: Optional[CancelToken] = None) -> bytes:
    """Prints of the numbered sounds of an earlier build, for its note (renpy_old_paks). OSError / PSPURPError: none."""
    try:
        cache_root().mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="waves-", dir=cache_root(), ignore_cleanup_errors=True)
        room = Path(tmp.name) / "room"
        room.write_bytes(bytes(4 << 20))
        room.unlink()
    except OSError:                    # a full disk (its files are about to be removed): the system's temp folder may have room
        tmp = tempfile.TemporaryDirectory(prefix="pspurp-waves-", ignore_cleanup_errors=True)
    with tmp as d:
        out = Path(d) / "out"
        _run(["waves", str(pak), str(out)], Path(d), CONVERT_TIMEOUT, cancel)     # (10 600 sounds: 9 minutes on a busy PC)
        return out.read_bytes()


def convert(src: Path, dst: Path, options: Optional[dict] = None, progress: Optional[ProgressFn] = None,
            cancel: Optional[CancelToken] = None, expected_files: int = 0, old_paks: Iterable[Path] = ()) -> ConvertReport:
    """Convert the Ren'Py game in ``src`` (a ``game/`` folder or the folder holding one) into the PSP game folder
    ``dst``: ``data.pak`` (+ ``title.png``). ``expected_files`` (images + sounds, from the check) drives the
    progress bar. ``old_paks``: earlier builds of the game, newest first (saves keep their music, renpy_old_paks); only
    read. Cached: the same game, converter, options and earlier builds are converted once."""
    from .audio import find_ffmpeg
    src, dst = Path(src), Path(dst)
    gamedir = src if (src.name in ("game", "x-game")) else (find_game_dir(src) or src)
    rep = Reporter(progress)
    old = renpy_old_paks.usable(old_paks)
    key = fingerprint(gamedir, options, [sha for _p, sha in old])
    cdir = cache_root() / key
    cdir.mkdir(parents=True, exist_ok=True)
    dst.mkdir(parents=True, exist_ok=True)
    cached = (cdir / PAK).is_file() and (cdir / "report.txt").is_file()
    if not cached:
        if not find_ffmpeg():
            raise ToolMissingError("The audio converter (ffmpeg) is missing. Please reinstall PSPURP.")
        out = cdir / f"out-{uuid.uuid4().hex[:8]}"     # one per run: two imports of one game never share it
        state = {"n": 0}

        def tick():
            n = 0
            for d in ("img", "aud", "vid"):
                try:
                    n += sum(1 for _ in (out / d).iterdir())
                except OSError:
                    pass
            if n == 0:
                rep(0.05 if (out / "work").is_dir() else 0.02, "Reading the game's scripts…")
            elif n != state["n"]:
                state["n"] = n
                total = max(expected_files, n + 1)
                rep(0.1 + 0.85 * min(n / total, 1.0), f"Converting pictures and sounds… ({n})")

        rep(0.0, "Starting the Ren'Py converter…")
        try:
            _run(["convert", str(gamedir), str(out), "--title-png", str(out / TITLE_FILE)] + _options_args(options)
                 + [a for p, _sha in old for a in ("--old-pak", str(p))],
                 cdir, CONVERT_TIMEOUT, cancel, tick)
            if not (out / PAK).is_file():
                raise PSPURPError("The Ren'Py converter finished without making the game data.")
            for name in ("report.txt", TITLE_FILE):
                if (out / name).is_file():
                    os.replace(out / name, cdir / name)
            os.replace(out / PAK, cdir / PAK)      # last: a pak in the cache means the entry is complete
        finally:
            shutil.rmtree(out, ignore_errors=True)
        _prune_cache()
        _prune_assets()
    else:
        os.utime(cdir)                             # recently used (the pak's own date is shared with the library)
    rep(0.96, "Copying the converted game…")
    for name in (PAK, TITLE_FILE):
        if not (cdir / name).is_file():
            continue
        tmp = dst / (name + ".pspurp-part")
        tmp.unlink(missing_ok=True)
        try:
            os.link(cdir / name, tmp)
        except OSError:
            shutil.copyfile(cdir / name, tmp)
        os.replace(tmp, dst / name)
    report = parse_report((cdir / "report.txt").read_text("utf-8", "replace"))
    report.cached = cached
    report.pak_bytes = (dst / PAK).stat().st_size
    report.source_bytes = sum(p.stat().st_size for p in gamedir.rglob("*") if p.is_file())
    rep(1.0, "Converted.")
    return report
