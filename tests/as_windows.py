"""Run core code on Linux with what Windows' Python has: no Unix-only names in ``os`` / ``signal`` / ``time``,
sys.platform "win32" and a stand-in kernel32 whose drives are all FAT32. Paths stay the computer's own.
``WINDOWS_NAMES``: dir() of the modules in python.org's 3.12.10 for Windows (``python tests/as_windows.py`` prints it)."""
from __future__ import annotations

import ast
import ctypes
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from pathlib import Path

MODULES = {"os": os, "signal": signal, "time": time}
WINDOWS_NAMES = {
    "os": (
        "DirEntry EX_OK F_OK GenericAlias Mapping MutableMapping O_APPEND O_BINARY O_CREAT O_EXCL O_NOINHERIT "
        "O_RANDOM O_RDONLY O_RDWR O_SEQUENTIAL O_SHORT_LIVED O_TEMPORARY O_TEXT O_TRUNC O_WRONLY P_DETACH P_NOWAIT "
        "P_NOWAITO P_OVERLAY P_WAIT PathLike R_OK SEEK_CUR SEEK_END SEEK_SET TMP_MAX W_OK X_OK abc abort access "
        "add_dll_directory altsep chdir chmod close closerange cpu_count curdir defpath device_encoding devnull dup "
        "dup2 environ error execl execle execlp execlpe execv execve execvp execvpe extsep fdopen fsdecode fsencode "
        "fspath fstat fsync ftruncate get_blocking get_exec_path get_handle_inheritable get_inheritable "
        "get_terminal_size getcwd getcwdb getenv getlogin getpid getppid isatty kill linesep link listdir listdrives "
        "listmounts listvolumes lseek lstat makedirs mkdir name open pardir path pathsep pipe popen putenv read "
        "readlink remove removedirs rename renames replace rmdir scandir sep set_blocking set_handle_inheritable "
        "set_inheritable spawnl spawnle spawnv spawnve st startfile stat stat_result statvfs_result strerror "
        "supports_bytes_environ supports_dir_fd supports_effective_ids supports_fd supports_follow_symlinks symlink "
        "sys system terminal_size times times_result truncate umask uname_result unlink unsetenv urandom utime "
        "waitpid waitstatus_to_exitcode walk write "),
    "signal": (
        "CTRL_BREAK_EVENT CTRL_C_EVENT Handlers NSIG SIGABRT SIGBREAK SIGFPE SIGILL SIGINT SIGSEGV SIGTERM SIG_DFL "
        "SIG_IGN Signals default_int_handler getsignal raise_signal set_wakeup_fd signal strsignal valid_signals "),
    "time": (
        "altzone asctime ctime daylight get_clock_info gmtime localtime mktime monotonic monotonic_ns perf_counter "
        "perf_counter_ns process_time process_time_ns sleep strftime strptime struct_time thread_time thread_time_ns "
        "time time_ns timezone tzname "),
}
WINDOWS_NAMES = {k: frozenset(v.split()) for k, v in WINDOWS_NAMES.items()}
# modules Windows' Python doesn't have
UNIX_MODULES = frozenset(("crypt", "curses", "fcntl", "grp", "posix", "pty", "pwd", "readline", "resource", "spwd",
                          "syslog", "termios", "tty"))


def missing_on_windows(module: str, name: str) -> bool:
    return name not in WINDOWS_NAMES[module] and not name.startswith("_")


def unix_only(src: str) -> set[str]:
    """The Unix-only names a module uses: "os.major", "fcntl"."""
    tree, alias, out = ast.parse(src), {}, set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for x in n.names:
                if x.name in MODULES:
                    alias[x.asname or x.name] = x.name
                elif x.name in UNIX_MODULES:
                    out.add(x.name)
        elif isinstance(n, ast.ImportFrom) and n.level == 0:
            if n.module in UNIX_MODULES:
                out.add(n.module)
            elif n.module in MODULES:
                out |= {f"{n.module}.{x.name}" for x in n.names if missing_on_windows(n.module, x.name)}
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in alias:
            if missing_on_windows(alias[n.value.id], n.attr):
                out.add(f"{alias[n.value.id]}.{n.attr}")
    return out


def stdlib_needs() -> set[str]:
    """What Linux' own standard library looks up when it is called: that stays (statvfs has a stand-in below). Our
    own code is scanned for such names in test_windows_os.py."""
    out = set()
    for mod in (shutil, subprocess, tempfile):
        out |= unix_only(Path(mod.__file__).read_text(encoding="utf-8"))
    return out - {"os.statvfs"}


class Kernel32:
    """Every path is on one FAT32 drive with the top ``top``. ``calls``: names of the calls made."""

    class _Fn:
        def __init__(self, fn) -> None:
            self.fn = fn

        def __call__(self, *a):
            return self.fn(*a)

    def __init__(self, top: str) -> None:
        self.top, self.fs, self.flags, self.calls = top, "FAT32", 0, []
        self.flush_error = 0             # the drive answers a flush with this Windows error
        self.opened: list = []           # what CreateFileW was asked for
        for name in ("GetVolumePathNameW", "GetVolumeInformationW", "GetDiskFreeSpaceW", "GetDriveTypeW",
                     "CreateFileW", "FlushFileBuffers", "CloseHandle", "GetLogicalDrives", "SetErrorMode"):
            setattr(self, name, self._Fn(self._logged(name)))

    def _logged(self, name):
        def call(*a):
            self.calls.append(name)
            return getattr(self, "_" + name)(*a)
        return call

    def _GetVolumePathNameW(self, path, buf, n):
        buf.value = self.top
        return 1

    def _GetVolumeInformationW(self, top, label, nl, serial, comp, flags, fs, nf):
        if flags is not None:
            flags._obj.value = self.flags
        if fs:
            fs.value = self.fs
        return 1

    def _GetDiskFreeSpaceW(self, top, spc, bps, free, total):
        for ref, v in ((spc, 64), (bps, 512), (free, 100000), (total, 200000)):
            ref._obj.value = v
        return 1

    def _GetDriveTypeW(self, top):
        return 2                         # DRIVE_REMOVABLE

    def _CreateFileW(self, name, *a):
        self.opened.append(name)
        return 77

    def _FlushFileBuffers(self, h):
        return 0 if self.flush_error else 1

    def _CloseHandle(self, h):
        return 1

    def _GetLogicalDrives(self):
        return 0

    def _SetErrorMode(self, m):
        return 0


def become_windows(monkeypatch, top: str) -> Kernel32:
    k32 = Kernel32(top)
    statvfs, Usage = os.statvfs, namedtuple("usage", "total used free")

    def disk_usage(p):
        s = statvfs(p)
        return Usage(s.f_blocks * s.f_frsize, (s.f_blocks - s.f_bfree) * s.f_frsize, s.f_bavail * s.f_frsize)
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    monkeypatch.setattr(ctypes, "windll", type("windll", (), {"kernel32": k32}), raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: k32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: k32.flush_error, raising=False)
    keep = stdlib_needs()
    for module, mod in MODULES.items():
        for name in dir(mod):
            if missing_on_windows(module, name) and f"{module}.{name}" not in keep:
                monkeypatch.delattr(mod, name)
    monkeypatch.setattr(sys, "platform", "win32")
    return k32


if __name__ == "__main__":
    for k, m in MODULES.items():
        print(k, " ".join(n for n in dir(m) if not n.startswith("_")))
