"""Locations: app data dir (platformdirs-style), bundled tools, bundled engine."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Optional

APP_DIR_NAME = "RPGPocket"


def package_dir() -> Path:
    """Directory of the ``rpg_pocket`` package (works inside a PyInstaller bundle too)."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "rpg_pocket"
    return Path(__file__).resolve().parent.parent


def app_data_dir() -> Path:
    """Per-user data dir. Override with RPG_POCKET_HOME (used by tests)."""
    env = os.environ.get("RPG_POCKET_HOME")
    if env:
        return Path(env)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "rpg-pocket"


def app_cache_dir() -> Path:
    """Per-user cache (cover pictures etc.). Safe to delete. RPG_POCKET_HOME puts it next to the data."""
    env = os.environ.get("RPG_POCKET_HOME")
    if env:
        return Path(env) / "cache"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_DIR_NAME / "cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / APP_DIR_NAME
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "rpg-pocket"


def settings_file() -> Path:
    return app_data_dir() / "settings.json"


def default_library_dir() -> Path:
    return app_data_dir() / "Library"


def bundled_tool(name: str) -> Optional[str]:
    """Path of a helper shipped in ``rpg_pocket/bin/<name>[.exe]``, if present."""
    exe = name + (".exe" if sys.platform == "win32" else "")
    bundled = package_dir() / "bin" / exe
    return str(bundled) if bundled.is_file() else None


def find_tool(name: str) -> Optional[str]:
    """Find a helper binary: bundled ``rpg_pocket/bin/<name>[.exe]`` first, else PATH."""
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
