"""Shared runtimes a memory stick needs for some systems. Today: RetroArch 1.21.0 for GBA / GB / GBC / NES.

What goes on the card (``PSP/GAME/RetroArch/``): the official 1.21.0 EBOOT.PBP + kernel_functions.prx + ICON0 /
PIC1 + info/ (pinned buildbot download, verified by SHA-256; the copy bundled with the app is the fallback) and OUR
rebuilt cores ``cores/{gpsp,gambatte,quicknes}_libretro.PBP`` (return to the game picker on quit). 1.22.2 is
unusable: its package lacks kernel_functions.prx, so cores can't be chain-loaded on a real PSP.

Settings RetroArch needs, merged into ``PSP/RETROARCH/retroarch.cfg`` (other lines untouched, a backup is written
first): ``video_smooth = "false"``, ``menu_swap_ok_cancel_buttons = "true"``, ``audio_out_rate = "48000"`` (44100
stutters on hardware). A core remap per shipped core (``CONFIG/<core>/<core>.rmp`` for gpSP, Gambatte, QuickNES)
puts the console's A on Cross and B on Circle (RetroArch's own PSP layout has them the other way round) and the
analog stick on the D-pad (``input_player1_analog_dpad_mode = "1"``, also in the cfg with a 0.3 dead zone); L/R,
Start/Select and the rest stay as they are, other lines in those files are kept. A ``gpSP.opt``
core-options file is renamed away: on hardware it silenced the sound. All of this was tested on the owner's PSP-1000.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import known_sha, paths
from .errors import Cancelled, PSPURPError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .systems.base import bundled_runtime, file_sha256
from .version import APP_VERSION

RETROARCH = "retroarch"
RA_CARD_DIR = ("PSP", "GAME", "RetroArch")
RA_CONFIG_DIR = ("PSP", "RETROARCH")
RUNTIME_MANIFEST = "pspurp.json"
BACKUP_SUFFIX = ".pspurp-backup"
CFG_KEYS = {"video_smooth": "false", "menu_swap_ok_cancel_buttons": "true", "audio_out_rate": "48000",
            "input_player1_analog_dpad_mode": "1", "input_analog_deadzone": "0.300000"}
# A on Cross, B on Circle; left stick = D-pad (the remap's own dpad mode wins over the cfg once a remap is loaded)
RMP_KEYS = {"input_player1_btn_b": "8", "input_player1_btn_a": "0", "input_player1_analog_dpad_mode": "1"}
REMAP_CORES = ("gpSP", "Gambatte", "QuickNES")   # library names = remap folder + file names (GBA, GB/GBC, NES)
OFFICIAL_FILES = ("EBOOT.PBP", "kernel_functions.prx", "ICON0.PNG", "PIC1.PNG",
                  "info/gpsp_libretro.info", "info/gambatte_libretro.info", "info/quicknes_libretro.info")
CORE_FILES = ("cores/gpsp_libretro.PBP", "cores/gambatte_libretro.PBP", "cores/quicknes_libretro.PBP")


def _meta() -> dict:
    try:
        return json.loads(bundled_runtime("runtimes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def retroarch_version() -> str:
    m = _meta().get(RETROARCH, {})
    return f"{m.get('version', '1.21.0')}+{m.get('cores_build', 'pspurp')}"


# ---- the official package: download on first need, bundled copy as the fallback ------------------------
def official_cache_dir() -> Path:
    return paths.app_data_dir() / "runtimes" / f"retroarch-{_meta().get(RETROARCH, {}).get('version', '1.21.0')}"


def _complete(d: Path) -> bool:
    return all((d / f).is_file() for f in OFFICIAL_FILES)


def official_dir(allow_download: bool = False, progress: Optional[ProgressFn] = None,
                 cancel: Optional[CancelToken] = None, fetch: Optional[Callable] = None) -> Path:
    """Folder with the official RetroArch 1.21.0 files: the verified download when we have (or may get) it,
    else the copy bundled with the app. Never raises: a failed download falls back to the bundled copy."""
    cache = official_cache_dir()
    if _complete(cache):
        return cache
    if allow_download:
        try:
            download_official(progress, cancel, fetch)
            if _complete(cache):
                return cache
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001 - offline, buildbot down, changed file: the bundled copy is fine
            pass
    return bundled_runtime(RETROARCH, "official")


def download_official(progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
                      fetch: Optional[Callable] = None) -> Path:
    """Fetch RetroArch.7z from the buildbot (pinned URL + SHA-256), unpack the files we need into the cache."""
    from . import archives
    from .rtp_install import _default_fetch
    meta = _meta().get(RETROARCH, {})
    url, sha = meta.get("official_url", ""), meta.get("official_sha256", "")
    if not url or not sha:
        raise PSPURPError("The RetroArch download isn't configured.")
    rep = Reporter(progress)
    dl = paths.app_cache_dir() / "runtime-downloads"
    dl.mkdir(parents=True, exist_ok=True)
    archive = dl / "RetroArch-1.21.0-psp.7z"
    if not (archive.is_file() and file_sha256(archive) == sha):
        (fetch or _default_fetch)(url, archive, rep.sub(0.0, 0.8), cancel)
        if file_sha256(archive) != sha:
            archive.unlink(missing_ok=True)
            raise PSPURPError("The RetroArch download didn't match the expected file, so it wasn't used.")
    check(cancel)
    work = dl / "RetroArch-1.21.0-x"
    shutil.rmtree(work, ignore_errors=True)
    archives.extract(archive, work, rep.sub(0.8, 0.95), cancel)
    inner = work / meta.get("official_archive_dir", "retroarch")
    if not inner.is_dir():
        inner = next((d for d in work.iterdir() if d.is_dir()), work)
    cache = official_cache_dir()
    tmp = cache.with_name(cache.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    for rel in OFFICIAL_FILES:
        src = inner / rel
        if not src.is_file():
            shutil.rmtree(tmp, ignore_errors=True)
            raise PSPURPError(f"The RetroArch download is missing {rel}.")
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, tmp / rel)
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(cache, ignore_errors=True)
    os.replace(tmp, cache)
    rep(1.0, "RetroArch downloaded.")
    return cache


# ---- what the card should have ------------------------------------------------------------------------
@dataclass
class RuntimeFile:
    rel: str
    src: Path
    size: int
    sha: str


_SHA: dict[tuple, str] = {}


def _sha(p: Path) -> str:
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime_ns)
    if key not in _SHA:
        _SHA[key] = known_sha.lookup(p) or file_sha256(p)
    return _SHA[key]


def runtime_files(official: Optional[Path] = None) -> dict[str, RuntimeFile]:
    """rel path under PSP/GAME/RetroArch → source file."""
    official = official or official_dir()
    out: dict[str, RuntimeFile] = {}
    for rel in OFFICIAL_FILES:
        p = official / rel
        if not p.is_file():
            p = bundled_runtime(RETROARCH, "official", rel)
        out[rel] = RuntimeFile(rel, p, p.stat().st_size, _sha(p))
    for rel in CORE_FILES:
        p = bundled_runtime(RETROARCH, rel)
        out[rel] = RuntimeFile(rel, p, p.stat().st_size, _sha(p))
    return out


def _ci(parent: Path, name: str, create: bool = False) -> Path:
    if parent.is_dir():
        for c in parent.iterdir():
            if c.name.lower() == name.lower():
                return c
    p = parent / name
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def card_dir(card_root: Path, create: bool = False) -> Path:
    p = Path(card_root)
    for part in RA_CARD_DIR:
        p = _ci(p, part, create)
    return p


def config_dir(card_root: Path, create: bool = False) -> Path:
    p = Path(card_root)
    for part in RA_CONFIG_DIR:
        p = _ci(p, part, create)
    return p


def read_runtime_manifest(card_root: Path) -> Optional[dict]:
    try:
        d = json.loads((card_dir(card_root) / RUNTIME_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("kind") == "runtime" else None


# ---- config merging ----------------------------------------------------------------------------------
_LINE = re.compile(r'^\s*([A-Za-z0-9_]+)\s*=\s*"?([^"\r\n]*)"?\s*$')


def merge_cfg_text(text: str, keys: dict[str, str]) -> tuple[str, list[str]]:
    """Set ``key = "value"`` lines in a RetroArch-style config; other lines are kept exactly. Returns the new
    text and the keys that changed."""
    lines = text.splitlines()
    seen: set[str] = set()
    changed: list[str] = []
    out: list[str] = []
    for ln in lines:
        m = _LINE.match(ln)
        if m and m.group(1) in keys and m.group(1) not in seen:
            seen.add(m.group(1))
            if m.group(2) != keys[m.group(1)]:
                changed.append(m.group(1))
                out.append(f'{m.group(1)} = "{keys[m.group(1)]}"')
                continue
        out.append(ln)
    for k, v in keys.items():
        if k not in seen:
            out.append(f'{k} = "{v}"')
            changed.append(k)
    nl = "\r\n" if "\r\n" in text else "\n"
    new = nl.join(out) + nl if out else ""
    return new, changed


def cfg_needs(path: Path, keys: dict[str, str]) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return list(keys)
    return merge_cfg_text(text, keys)[1]


def apply_cfg(path: Path, keys: dict[str, str]) -> list[str]:
    """Merge our keys into the file (created if missing); a backup of the old file is kept next to it."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    new, changed = merge_cfg_text(text, keys)
    if not changed:
        return []
    path.parent.mkdir(parents=True, exist_ok=True)
    if text:
        try:
            shutil.copyfile(path, path.with_name(path.name + BACKUP_SUFFIX))
        except OSError:
            pass
    tmp = path.with_name(path.name + ".pspurp-part")
    tmp.write_text(new, encoding="utf-8", newline="")
    os.replace(tmp, path)
    return changed


def _remap_files(card_root: Path) -> list[Path]:
    """Every core's remap file: in each remap base folder, <core>/<core>.rmp."""
    return [_ci(base, core) / f"{core}.rmp" for base in _remap_bases(card_root) for core in REMAP_CORES]


def _remap_bases(card_root: Path) -> list[Path]:
    """Where core remaps go: CONFIG/ (proven on hardware), plus the folder the cfg names if different."""
    cfg = config_dir(card_root)
    dirs = [_ci(cfg, "CONFIG")]
    try:
        text = (cfg / "retroarch.cfg").read_text(encoding="utf-8", errors="replace")
        m = re.search(r'^\s*input_remapping_directory\s*=\s*"([^"]+)"', text, re.M)
        if m and ":" in m.group(1):
            rest = m.group(1).split(":", 1)[1].strip("/").replace("\\", "/")
            d = Path(card_root)
            for part in rest.split("/"):
                if part:
                    d = _ci(d, part)
            if d.resolve() != dirs[0].resolve():
                dirs.append(d)
    except OSError:
        pass
    return dirs


def _opt_files(card_root: Path) -> list[Path]:
    cfg = config_dir(card_root)
    out = []
    for d in (_ci(cfg, "CONFIG") / "gpSP",):
        p = d / "gpSP.opt"
        if p.is_file():
            out.append(p)
    return out


# ---- plan + install --------------------------------------------------------------------------------
@dataclass
class RuntimePlan:
    card_root: Path
    files: dict[str, RuntimeFile] = field(default_factory=dict)      # files to write
    all_files: dict[str, RuntimeFile] = field(default_factory=dict)
    config_changes: list[str] = field(default_factory=list)         # plain words
    bytes_to_write: int = 0
    bytes_freed: int = 0
    first_install: bool = True

    @property
    def needed(self) -> bool:
        return bool(self.files or self.config_changes)

    @property
    def net_bytes(self) -> int:
        return self.bytes_to_write - self.bytes_freed

    @property
    def headroom_bytes(self) -> int:
        return max((f.size for f in self.files.values()), default=0) if not self.first_install else 0

    def manifest(self) -> dict:
        return {"app": "PSPURP", "kind": "runtime", "runtime": RETROARCH, "version": retroarch_version(),
                "app_version": APP_VERSION,
                "files": {r: [f.size, f.sha] for r, f in sorted(self.all_files.items())}}


def plan_install(card_root: Path, official: Optional[Path] = None) -> RuntimePlan:
    """What a card still needs for RetroArch games (nothing when everything is in place)."""
    card_root = Path(card_root)
    plan = RuntimePlan(card_root)
    want = runtime_files(official)
    plan.all_files = want
    dest = card_dir(card_root)
    manifest = read_runtime_manifest(card_root)
    plan.first_install = manifest is None and not (dest / "EBOOT.PBP").is_file()
    known = (manifest or {}).get("files", {})
    for rel, rf in want.items():
        on = dest / rel
        if on.is_file():
            try:
                size = on.stat().st_size
                k = known.get(rel)
                same = size == rf.size and ((k and k[1] == rf.sha) or (not k and _sha(on) == rf.sha))
            except OSError:
                same = False
            if same:
                continue
            plan.bytes_freed += on.stat().st_size
        plan.files[rel] = rf
        plan.bytes_to_write += rf.size
    cfg = config_dir(card_root) / "retroarch.cfg"
    missing = cfg_needs(cfg, CFG_KEYS)
    if missing:
        plan.config_changes.append("RetroArch settings: " + ", ".join(
            {"video_smooth": "sharp pixels", "menu_swap_ok_cancel_buttons": "Cross confirms in the menu",
             "audio_out_rate": "48 kHz sound", "input_player1_analog_dpad_mode": "analog stick as D-pad",
             "input_analog_deadzone": "stick dead zone 0.3"}.get(k, k) for k in missing))
    if any(cfg_needs(f, RMP_KEYS) for f in _remap_files(card_root)):
        plan.config_changes.append("Game Boy / GBA / NES buttons: A on Cross, B on Circle, stick as D-pad")
    if _opt_files(card_root):
        plan.config_changes.append("a gpSP options file that mutes the sound is set aside")
    return plan


def install(plan: RuntimePlan, cancel: Optional[CancelToken] = None, on_bytes: Optional[Callable[[int], None]] = None,
            copy: Optional[Callable] = None) -> None:
    """Write the planned files (verified copies) and settings onto the card."""
    from .sync import _copy_verified, StagedFile, write_manifest
    dest = card_dir(plan.card_root, create=True)
    on_bytes = on_bytes or (lambda n: None)
    for rel, rf in plan.files.items():
        check(cancel)
        target = dest / rel
        if rel == "EBOOT.PBP" and target.is_file():
            try:   # someone else's RetroArch: keep a copy of its EBOOT once
                bak = target.with_name(target.name + BACKUP_SUFFIX)
                if not bak.exists():
                    shutil.copyfile(target, bak)
            except OSError:
                pass
        (copy or _copy_verified)(StagedFile(rf.src, rf.size, rf.sha), target, cancel, on_bytes)
    write_manifest(dest, plan.manifest())
    if plan.config_changes:
        cfgdir = config_dir(plan.card_root, create=True)
        apply_cfg(cfgdir / "retroarch.cfg", CFG_KEYS)
        for f in _remap_files(plan.card_root):
            apply_cfg(f, RMP_KEYS)
        for p in _opt_files(plan.card_root):
            try:
                os.replace(p, p.with_name(p.name + ".disabled"))
            except OSError:
                pass
        for sub in ("SAVEFILES", "SAVESTATES"):
            try:
                _ci(cfgdir, sub, create=True)
            except OSError:
                pass


def export_entries() -> tuple[list[tuple[str, RuntimeFile]], dict[str, str]]:
    """For “Export for PSP”: (archive path, file) for the runtime + text files (cfg, remap, manifest)."""
    files = runtime_files()
    base = "/".join(RA_CARD_DIR) + "/"
    entries = [(base + rel, rf) for rel, rf in files.items()]
    plan = RuntimePlan(Path("."), {}, files)
    cfgbase = "/".join(RA_CONFIG_DIR) + "/"
    texts = {
        base + RUNTIME_MANIFEST: json.dumps(plan.manifest(), indent=1),
        cfgbase + "retroarch.cfg": merge_cfg_text("", CFG_KEYS)[0],
        **{f"{cfgbase}CONFIG/{c}/{c}.rmp": merge_cfg_text("", RMP_KEYS)[0] for c in REMAP_CORES},
    }
    return entries, texts
