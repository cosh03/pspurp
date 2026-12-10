"""Locations: app data dir (platformdirs-style), bundled tools, bundled engine."""
from __future__ import annotations

import functools
import os
import shutil
import sys
from pathlib import Path
from typing import Optional

APP_DIR_NAME = "PSPURP"           # Windows / macOS
APP_DIR_NAME_XDG = "pspurp"       # Linux (~/.local/share/pspurp, ~/.cache/pspurp)
HOME_ENV = "PSPURP_HOME"          # one folder for data + cache (tests, portable use)


def package_dir() -> Path:
    """Directory of the ``pspurp`` package (works inside a PyInstaller bundle too)."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "pspurp"
    return _source_package_dir()


@functools.lru_cache(maxsize=1)
def _source_package_dir() -> Path:
    return Path(__file__).resolve().parent.parent      # resolve() walks the path: once (a plan asks ~250 times)


def _home_env() -> Optional[str]:
    return os.environ.get(HOME_ENV) or None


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
    """Per-user data dir. Override with PSPURP_HOME (used by tests)."""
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
    """The bundled 7-Zip (official 7zz / 7z.exe, pspurp/bin), or None. A system 7z is never used: old p7zip
    builds follow links in a crafted archive out of the target folder; the official 7-Zip >= 22 refuses them."""
    for n in SEVEN_ZIP_NAMES:
        p = bundled_tool(n)
        if p:
            return p
    return None


SEVEN_ZIP_MISSING = ("PSPURP's 7-Zip helper is missing from this installation (it should be in the “bin” folder "
                     "next to the program). Reinstall PSPURP to get it back.")


def bundled_engine_eboot() -> Path:
    return package_dir() / "engine" / "EBOOT.PBP"


def engine_eboot() -> Path:
    """Engine EBOOT in use: a downloaded update in app data wins over the bundled one, unless the app has been
    updated since and bundles a newer engine build (then the stale download would hold it back forever)."""
    upd = app_data_dir() / "engine" / "EBOOT.PBP"
    if upd.is_file() and (not (upd.parent / "engine.json").is_file()   # placed by hand: trust it
                          or engine_build_of(upd.parent) >= engine_build_of(bundled_engine_eboot().parent)):
        return upd
    return bundled_engine_eboot()


def engine_build_of(folder: Path) -> int:
    """The build number in ``folder/engine.json`` (0: missing or unreadable)."""
    import json
    try:
        return int(json.loads((Path(folder) / "engine.json").read_text(encoding="utf-8")).get("build") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0
