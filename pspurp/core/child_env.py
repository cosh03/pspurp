"""The environment of the programs PSPURP starts, in the packaged Linux app.

PyInstaller's start program puts the app's own library folder in front of LD_LIBRARY_PATH. Programs of the system that
inherit it load our libraries instead of theirs and die (udisksctl and gio on Fedora, /bin/sh on Arch): ejecting the
memory stick and opening links failed there. This process has read the variable at its start and doesn't need it again.

Its start code also points QT_PLUGIN_PATH and QML2_IMPORT_PATH at our Qt: a Qt program of the system (KDE's link opener,
a browser) would load our plugins. Our own Qt finds them without (PyInstaller's built-in qt.conf).

So this is done once, for the whole process, and every way to start a program (subprocess, QProcess, QDesktopServices)
is right by itself; only a program of ours that needs our libraries is started with ``with_our_libraries``.
tests/test_child_env.py keeps it so.
"""
from __future__ import annotations

import os
import sys

QT_VARS = ("QT_PLUGIN_PATH", "QML2_IMPORT_PATH")


def with_our_libraries(tool: str) -> list[str]:
    """The command for a program of ours that needs libraries of the package (gmxtool: libstdc++, libz). The others need
    only the C library; packaging/check_bundle.py knows which is which."""
    ours = getattr(sys, "_MEIPASS", "")
    if not ours or not _packaged():
        return [tool]
    before = os.environ.get("LD_LIBRARY_PATH")
    return ["/usr/bin/env", f"LD_LIBRARY_PATH={ours}" + (f":{before}" if before else ""), tool]


def _packaged() -> bool:
    return bool(getattr(sys, "frozen", False)) and sys.platform.startswith("linux")


def _at_start() -> dict[str, str]:
    """The environment this process was started with, before PyInstaller's Python code changed it."""
    try:
        with open("/proc/self/environ", "rb") as f:
            pairs = (os.fsdecode(v).partition("=") for v in f.read().split(b"\0"))
            return {k: v for k, _, v in pairs if k}
    except OSError:
        return {}


def give_back(env=os.environ) -> None:
    """The user's own LD_LIBRARY_PATH (or none) for every program started from now on. Called first in __main__.
    Our Qt paths go too; the user's own ones come back in ``give_back_qt``."""
    if not _packaged():
        return
    for name in QT_VARS:
        env.pop(name, None)
    own = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if own:
        env["LD_LIBRARY_PATH"] = own
    else:
        env.pop("LD_LIBRARY_PATH", None)
    # our own worker processes (sys.executable --…-worker) still need it: with this the start program sets it anew
    # instead of taking them for a part of this process
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"


def give_back_qt(env=os.environ, at_start=None) -> None:
    """The user's own QT_PLUGIN_PATH and QML2_IMPORT_PATH, for the Qt programs of the system. Called once our
    QApplication is there: it reads them only while it starts, and must not load the system's plugins."""
    if not _packaged():
        return
    start = _at_start() if at_start is None else at_start
    ours = getattr(sys, "_MEIPASS", "")
    for name in QT_VARS:
        own = start.get(name)
        if own and not (ours and ours in own):
            env[name] = own
