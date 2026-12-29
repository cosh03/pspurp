"""The steps of a restore (backup.restore), written down before each one is taken, so a restore that is killed half-way
is undone when the library is opened next. Everything lives in one hidden folder next to the library:
``.<library>.restore-<tag>/`` with ``journal`` (one JSON line per step), a held lock (workdirs) and the staged files.
Files of one game that come back (storage._adopt_import) use it too, with the folder in the library's ``tmp``."""
from __future__ import annotations

import base64
import errno
import json
import os
import shutil
import threading
from pathlib import Path
from typing import Optional

from .workdirs import LOCK, in_use, lock_file

JOURNAL = "journal"
RESERVE = "reserve"          # room for the notes of an undo when the disk is full by then
INSIDE = "swap-"             # <library>/tmp/swap-<tag>


def _prefix(lib: Path) -> str:
    return f".{lib.name}.restore-"


class SwapJournal:
    """``base``: the working folder. Paths are absolute."""

    def __init__(self, lib: Path, tag: str, inside: bool = False) -> None:
        lib = Path(lib)
        self.base = lib / "tmp" / f"{INSIDE}{tag}" if inside else lib.parent / f"{_prefix(lib)}{tag}"
        self.base.mkdir(parents=inside)
        self.steps: list[dict] = []
        self._lock = None
        try:
            self._lock = lock_file(self.base / LOCK)
            (self.base / RESERVE).write_bytes(os.urandom(64 << 10))      # (not zeros: those may take no room)
            (self.base / JOURNAL).touch()
        except OSError:
            if self._lock is not None:
                self._lock.close()
            shutil.rmtree(self.base, ignore_errors=True)
            raise

    def _note(self, step: dict) -> None:
        self.steps.append(step)          # also when the write fails: the line may be in the file all the same
        _append(self.base, step)

    def move(self, src: Path, dst: Path) -> None:
        from .library import replace_retry
        dst.parent.mkdir(parents=True, exist_ok=True)
        self._note({"op": "move", "src": str(src), "dst": str(dst)})
        replace_retry(src, dst)

    def write(self, dst: Path, data: bytes) -> None:
        """Replace a small file outside the library."""
        prev = base64.b64encode(dst.read_bytes()).decode() if dst.is_file() else None
        self._note({"op": "file", "dst": str(dst), "prev": prev,
                    "mtime_ns": dst.stat().st_mtime_ns if prev is not None else None})
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".restore-tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)

    def commit(self) -> None:
        self._note({"op": "done"})

    def undo(self) -> bool:
        return _undo(self.base, self.steps, self._note)

    def close(self, remove: bool = True) -> None:
        from .library import rmtree_force
        self._lock.close()
        if remove:
            rmtree_force(self.base)


def _no_files(d: Path) -> bool:
    return d.is_dir() and not any(files for _d, _s, files in os.walk(d))


def _append(base: Path, step: dict) -> None:
    """One more line in the journal, on the disk when this returns. OSError: it isn't there, or cut off."""
    data = f"\n{json.dumps(step)}\n".encode()              # (the line before may be cut off)
    with open(base / JOURNAL, "ab", buffering=0) as f:
        if f.write(data) != len(data):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        os.fsync(f.fileno())


def _undo(base: Path, steps: list[dict], note) -> bool:
    """Take the steps back, last first. A step that was noted but not taken is skipped. False: something is left, for
    the next time; ``note`` writes down each step that is done with, or that time would take files already back in
    their place for the ones to move away. What stands in the way of an earlier step (same files) holds it back too.
    A note that can't be written (full disk) stops nothing: it is tried again with the next one."""
    done = {s.get("n") for s in steps if s.get("op") == "undone"}
    left: list[Path] = []
    # (a commit that failed may have left its "done" in the file: it counts no more)
    unwritten: list[dict] = [{"op": "undo"}]

    def write_notes() -> None:
        try:
            while unwritten:
                note(unwritten[0])
                del unwritten[0]
        except OSError:
            pass
    write_notes()
    for n, s in reversed(list(enumerate(steps))):
        if n in done or s.get("op") not in ("move", "file"):
            continue
        paths = [Path(s[k]) for k in ("src", "dst") if k in s]
        if any(p == q or p in q.parents or q in p.parents for p in paths for q in left) or not _undo_step(s):
            left += paths
            continue
        unwritten.append({"op": "undone", "n": n})
        write_notes()
        if unwritten and (base / RESERVE).exists():
            try:
                (base / RESERVE).unlink()
            except OSError:
                pass
            write_notes()
    if left:
        write_notes()
    return not left


def _undo_step(s: dict) -> bool:
    from .library import replace_retry
    try:
        dst = Path(s["dst"])
        if s["op"] == "move":
            src = Path(s["src"])
            if not os.path.lexists(dst):
                return True                      # not taken, or taken back just before a kill
            if _no_files(src) and not _no_files(dst):
                shutil.rmtree(src)               # an empty library another version made meanwhile
            if os.path.lexists(src):
                return False
            src.parent.mkdir(parents=True, exist_ok=True)
            replace_retry(dst, src, tries=4)     # (short: this runs again at every sync and start)
        else:
            dst.with_name(dst.name + ".restore-tmp").unlink(missing_ok=True)
            if s["prev"] is None:
                dst.unlink(missing_ok=True)
            else:
                dst.write_bytes(base64.b64decode(s["prev"]))
                os.utime(dst, ns=(s["mtime_ns"], s["mtime_ns"]))
    except OSError:
        return False
    return True


def _read(base: Path) -> Optional[list[dict]]:
    try:
        lines = (base / JOURNAL).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return None
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue                             # cut off while it was written: that step wasn't taken
    return out


def unfinished(lib: Path) -> set[str]:
    """Ids of the games whose files a swap is moving or couldn't put back: their folder is a mix of two versions, not
    to be copied to the PSP nor converted over."""
    out: set[str] = set()
    lib = Path(lib)
    try:
        bases = [b for b in (lib / "tmp").iterdir() if b.name.startswith(INSIDE)]
    except OSError:
        return out
    for base in bases:
        steps = _read(base) or []
        ends = [s["op"] for s in steps if s.get("op") in ("done", "undo", "undone")]
        if ends and ends[-1] == "done":
            continue                             # all in place, only its folder is still there
        for s in steps:
            for k in ("src", "dst"):
                try:
                    out.add(Path(s[k]).relative_to(lib / "games").parts[0])
                except (KeyError, ValueError, IndexError):
                    pass
    return out


def settle(lib: Path) -> set[str]:
    """:func:`unfinished` after another try to put things back (what was in use may be free again)."""
    left = unfinished(lib)
    if left:
        recover(lib)
        left = unfinished(lib)
    return left


def recover_first() -> bool:
    """Before anything reads the settings: a killed restore may have left the backup's in place. False: the library is
    on a disk that doesn't answer."""
    from .library import chosen_dir
    from .settings import Settings
    s = Settings.load()
    if (p := chosen_dir(s)) is not None and not _answers(p.parent):
        return False
    recover(s.library_path)                      # (a restore never changes where the library is)
    return True


def _answers(p: Path, timeout: float = 5.0) -> bool:
    """A dead network disk may never answer: asked from a thread that is left behind then."""
    t = threading.Thread(target=os.path.exists, args=(p,), daemon=True)
    t.start()
    t.join(timeout)
    return not t.is_alive()


def recover(lib: Path) -> bool:
    """Undo restores and swaps of ``lib`` that were killed (or tidy up after a finished one). True when one was undone."""
    from .library import rmtree_force
    lib = Path(lib)
    undone = False
    found: list[Path] = []
    for d, prefix in ((lib.parent, _prefix(lib)), (lib / "tmp", INSIDE)):
        try:
            found += [b for b in d.iterdir() if b.name.startswith(prefix) and (b / JOURNAL).is_file()]
        except OSError:
            pass
    for base in found:
        if in_use(base, 0, grace_s=0):
            continue
        steps = _read(base)
        if steps is None:
            continue
        ends = [s["op"] for s in steps if s.get("op") in ("done", "undo", "undone")]
        if not ends or ends[-1] != "done":
            if not _undo(base, steps, lambda step: _append(base, step)):
                continue                         # keep the files where they can be found
            undone = undone or bool(steps)
        rmtree_force(base)
    return undone
