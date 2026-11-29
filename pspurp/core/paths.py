"""Locations: app data dir (platformdirs-style), bundled tools, bundled engine."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Optional

APP_DIR_NAME = "PSPURP"           # Windows / macOS
APP_DIR_NAME_XDG = "pspurp"       # Linux (~/.local/share/pspurp, ~/.cache/pspurp)
HOME_ENV = "PSPURP_HOME"          # one folder for data + cache (tests, portable use)
# before the PSPURP rename (RPG Pocket): still honoured / moved over once by migrate_app_data()
LEGACY_APP_DIR_NAME = "RPGPocket"
LEGACY_APP_DIR_NAME_XDG = "rpg-pocket"
LEGACY_HOME_ENV = "RPG_POCKET_HOME"
MIGRATION_NOTE = "migrated-from-rpg-pocket.txt"


def package_dir() -> Path:
    """Directory of the ``pspurp`` package (works inside a PyInstaller bundle too)."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "pspurp"
    return Path(__file__).resolve().parent.parent


def _home_env() -> Optional[str]:
    return os.environ.get(HOME_ENV) or os.environ.get(LEGACY_HOME_ENV) or None


def _platform_data_dir(win_mac: str, xdg: str) -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / win_mac
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / win_mac
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / xdg


def _platform_cache_dir(win_mac: str, xdg: str) -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / win_mac / "cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / win_mac
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / xdg


def app_data_dir() -> Path:
    """Per-user data dir. Override with PSPURP_HOME (or the older RPG_POCKET_HOME; used by tests)."""
    env = _home_env()
    if env:
        return Path(env)
    return _platform_data_dir(APP_DIR_NAME, APP_DIR_NAME_XDG)


def app_cache_dir() -> Path:
    """Per-user cache (cover pictures etc.). Safe to delete. PSPURP_HOME puts it next to the data."""
    env = _home_env()
    if env:
        return Path(env) / "cache"
    return _platform_cache_dir(APP_DIR_NAME, APP_DIR_NAME_XDG)


def legacy_app_dirs() -> list[tuple[Path, Path]]:
    """(old, new) pairs of the RPG Pocket data / cache folders. Empty when PSPURP_HOME / RPG_POCKET_HOME is set:
    that folder is used as it is."""
    if _home_env():
        return []
    pairs = [(_platform_data_dir(LEGACY_APP_DIR_NAME, LEGACY_APP_DIR_NAME_XDG), app_data_dir())]
    if sys.platform != "win32":     # on Windows the cache is inside the data folder and moves with it
        pairs.append((_platform_cache_dir(LEGACY_APP_DIR_NAME, LEGACY_APP_DIR_NAME_XDG), app_cache_dir()))
    return pairs


def _tree_summary(root: Path) -> dict[str, int]:
    out = {}
    for p in root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            out[p.relative_to(root).as_posix()] = p.stat().st_size
    return out


def _rewrite_settings_paths(settings: Path, old: Path, new: Path) -> None:
    """settings.json may hold folders inside the old data dir (library_dir, rtp_dir…): point them at the new one."""
    import json
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    olds = str(old)

    def fix(v):
        if isinstance(v, str) and (v == olds or v.startswith(olds + os.sep) or v.startswith(olds + "/")):
            return str(new) + v[len(olds):]
        if isinstance(v, dict):
            return {k: fix(x) for k, x in v.items()}
        if isinstance(v, list):
            return [fix(x) for x in v]
        return v
    fixed = fix(data)
    if fixed != data:
        tmp = settings.with_name(settings.name + ".tmp")
        tmp.write_text(json.dumps(fixed, indent=2), encoding="utf-8")
        os.replace(tmp, settings)


def migrate_app_data(pairs: Optional[list[tuple[Path, Path]]] = None) -> list[str]:
    """First start after the PSPURP rename: the RPG Pocket folders (settings, itch-token.json, Library, rtp,
    runlogs, caches…) become the PSPURP ones. Only when the new folder doesn't exist yet. A rename moves everything
    at once; if the rename isn't possible (another drive, a file in use) the folder is copied, the copy is checked
    file by file (names + sizes) and the old folder is KEPT, with a note in it. Never deletes anything. Returns
    what was done (for the log)."""
    done: list[str] = []
    for old, new in (legacy_app_dirs() if pairs is None else pairs):
        try:
            if not old.is_dir() or new.exists():
                continue
            new.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(old, new)
                how = "moved"
            except OSError:
                shutil.copytree(old, new, symlinks=True)
                if _tree_summary(old) != _tree_summary(new):
                    shutil.rmtree(new, ignore_errors=True)     # our own incomplete copy only; the old one stays
                    done.append(f"copy of {old} to {new} didn't verify; the old folder is untouched")
                    continue
                how = "copied"
                (old / "MOVED-TO-PSPURP.txt").write_text(
                    f"PSPURP (formerly RPG Pocket) copied this folder to\n{new}\nand uses that one now. This old "
                    "folder was kept; you may delete it once PSPURP works.\n", encoding="utf-8")
            _rewrite_settings_paths(new / "settings.json", old, new)
            from datetime import datetime
            (new / MIGRATION_NOTE).write_text(
                f"{datetime.now():%Y-%m-%d %H:%M:%S}: {how} from {old} (RPG Pocket) when the app became PSPURP.\n",
                encoding="utf-8")
            done.append(f"{old} {how} to {new}")
        except OSError as e:
            done.append(f"{old} couldn't be moved to {new}: {e}")
    return done


def settings_file() -> Path:
    return app_data_dir() / "settings.json"


def default_library_dir() -> Path:
    return app_data_dir() / "Library"


def bundled_tool(name: str) -> Optional[str]:
    """Path of a helper shipped in ``pspurp/bin/<name>[.exe]``, if present."""
    exe = name + (".exe" if sys.platform == "win32" else "")
    bundled = package_dir() / "bin" / exe
    return str(bundled) if bundled.is_file() else None


def find_tool(name: str) -> Optional[str]:
    """Find a helper binary: bundled ``pspurp/bin/<name>[.exe]`` first, else PATH."""
    return bundled_tool(name) or shutil.which(name)


SEVEN_ZIP_NAMES = ("7z", "7zz", "7za")


def find_7z() -> Optional[str]:
    """Any bundled 7-Zip build wins over a system one (7za can't read RAR)."""
    for n in SEVEN_ZIP_NAMES:
        p = bundled_tool(n)
        if p:
            return p
    for n in SEVEN_ZIP_NAMES:
        p = shutil.which(n)
        if p:
            return p
    return None


def bundled_engine_eboot() -> Path:
    return package_dir() / "engine" / "EBOOT.PBP"


def engine_eboot() -> Path:
    """Engine EBOOT in use: a downloaded update in app data wins over the bundled one."""
    upd = app_data_dir() / "engine" / "EBOOT.PBP"
    if upd.is_file():
        return upd
    return bundled_engine_eboot()
