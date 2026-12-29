"""Work folders of long jobs (a Godot conversion) inside the library, cleaned up after a crash or a kill.

The job holds a lock on ``.lock`` in its folder, which the system drops when the process ends, however it ends: another
PSPURP (the app, the CLI) can tell a leftover from a job that still runs, however long the PC slept meanwhile."""
from __future__ import annotations

import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import paths

LOCK = ".lock"
LOCK_GRACE_S = 60.0          # a lock file younger than this may not be locked yet
PREFIX = "convert-"
LOGS_KEPT = 5                # logs of failed conversions, per converter
LOG_MAX = 2 << 20            # the end of a longer log is kept


def _try_lock(f) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def lock_file(path: Path):
    """Make ``path`` and hold its lock until the returned file is closed."""
    f = open(path, "wb")
    _try_lock(f)
    return f


def keep_log(kind: str, log: str | Path) -> str:
    """Copy a failed conversion's log (its work folder is about to go) to ``convert-logs`` beside crash.log, where the
    newest ``LOGS_KEPT`` of each ``kind`` stay. Returns the copy's path, "" when there is no log or no room for it."""
    if not log:
        return ""
    d = paths.app_data_dir() / "convert-logs"
    try:
        with open(log, "rb") as f:
            f.seek(max(0, os.path.getsize(log) - LOG_MAX))
            data = f.read()
        if not data.strip():
            return ""
        d.mkdir(parents=True, exist_ok=True)
        to = d / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}.log"
        to.write_bytes(data)
    except OSError:
        return ""
    try:
        old = sorted((p for p in d.glob(f"{kind}-*.log") if p != to), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in old[LOGS_KEPT - 1:]:
            p.unlink(missing_ok=True)
    except OSError:
        pass                         # in use, or another PSPURP tidied up at the same time
    return str(to)


def log_note(log: str) -> str:
    """The sentence that names a kept log, to put after an error message ("" without one)."""
    return f" Details: {log}" if log else ""


@contextmanager
def work_dir(path: Path) -> Iterator[Path]:
    """``path`` as an empty work folder, marked in use; removed at the end."""
    from .library import rmtree_force
    path = Path(path)
    if path.exists():
        rmtree_force(path)
    path.mkdir(parents=True)
    f = lock_file(path / LOCK)
    try:
        yield path
    finally:
        f.close()                    # Windows can't delete an open file
        try:
            rmtree_force(path)
        except OSError:
            pass                     # the next clean-up gets it


def _newest(path: Path) -> float:
    t = path.stat().st_mtime
    for d, _dirs, files in os.walk(path):
        for n in (".", *files):
            try:
                t = max(t, os.lstat(os.path.join(d, n)).st_mtime)
            except OSError:
                pass
    return t


def in_use(path: Path, max_age_s: float, grace_s: float = LOCK_GRACE_S) -> bool:
    """Does a job still work in ``path``? Without a lock file (older versions; the moment before it is made): yes while
    anything in it is younger than ``max_age_s``. A lock file nobody holds: yes for its first ``grace_s``."""
    try:
        f = open(path / LOCK, "r+b")
    except FileNotFoundError:
        try:
            return time.time() - _newest(path) <= max_age_s
        except OSError:
            return True
    except OSError:
        return True
    with f:
        if not _try_lock(f):         # closing drops it again
            return True
        return time.time() - os.fstat(f.fileno()).st_mtime < grace_s


def clear_stale(games: Path, max_age_s: float) -> None:
    """Remove the ``convert-*`` folders in the game entries under ``games`` that no conversion uses."""
    from .library import rmtree_force
    try:
        entries = [e.path for e in os.scandir(games) if e.is_dir()]
    except OSError:
        return
    for e in entries:
        try:
            found = [Path(d.path) for d in os.scandir(e) if d.name.startswith(PREFIX) and d.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for d in found:
            try:
                if not in_use(d, max_age_s):
                    rmtree_force(d)
            except OSError:
                pass
