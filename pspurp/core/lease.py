"""A lock file between processes, also of several PCs on one network disk, that no crash can leave locked for good.

The holder rewrites a counter in the file every few seconds. Whoever wants the lock watches the file: a holder whose
process is gone from this PC, or whose counter stands still for ``STALE_S`` by the watcher's own clock (no clocks are
compared), has lost it. A holder that was only asleep that long finds out with :meth:`Lease.check`, which goes before
every step that can't be taken back. No system file locks: on sshfs those hold on one PC only. Standard library only.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

BEAT_S = 4.0
STALE_S = 45.0           # above the 20 s sshfs may show an old size or listing
SIZE = 256               # always the same: a size remembered by a network disk stays right


class LeaseLost(OSError):
    """Another process has taken the lock over."""


def _here() -> str:
    """This PC since its start ("" = can't tell: then only the counter counts)."""
    try:
        return f"{socket.gethostname()}|{Path('/proc/sys/kernel/random/boot_id').read_text().strip()}"
    except OSError:
        return ""


_held: set[str] = set()      # by this process


def _gone(text: bytes) -> bool:
    """The holder ran on this PC and doesn't any more (or is this process, which gave it back when the file was
    elsewhere: a failed restore puts the folder back only at the next start)."""
    try:
        d = json.loads(text)
        if not _here() or d["host"] != _here():
            return False
        if int(d["pid"]) == os.getpid():
            return d["nonce"] not in _held
        os.kill(int(d["pid"]), 0)            # (never on Windows: _here() is "" there)
    except ProcessLookupError:
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return False


class Lease:
    def __init__(self, path: Path) -> None:
        self.path, self.nonce = Path(path), uuid.uuid4().hex
        self._stop = threading.Event()
        self._count = 0
        self._thread: Optional[threading.Thread] = None

    def _text(self) -> bytes:
        self._count += 1
        return json.dumps({"nonce": self.nonce, "host": _here()[:120], "pid": os.getpid(),
                           "beat": self._count}).encode().ljust(SIZE)

    def _read(self) -> Optional[bytes]:
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def _mine(self, text: Optional[bytes]) -> bool:
        return text is not None and self.nonce.encode() in text

    def _create(self) -> bool:
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o666)
        except FileExistsError:
            return False
        except PermissionError:              # Windows: one that is being deleted
            if os.name == "nt":
                return False
            raise
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(self._text())
        except OSError:                      # a full disk: no empty lock stays behind
            try:
                self.path.unlink()
            except OSError:
                pass
            raise
        return True

    def _take_over(self, seen: bytes) -> None:
        """Out of the way with a lock whose holder is gone. Only one watcher's rename works."""
        aside = self.path.with_name(f"{self.path.name}.{self.nonce[:8]}.old")
        try:
            os.rename(self.path, aside)
        except OSError:
            return
        try:
            if aside.read_bytes() != seen and not self.path.exists():
                os.rename(aside, self.path)      # it was taken over by another one just before: put back
                return
            aside.unlink()
        except OSError:
            pass

    def acquire(self, wait_s: float = 0, tick: Callable[[], None] = lambda: None) -> bool:
        """False: a live holder still has it after ``wait_s``. Takes up to ``STALE_S`` more to tell that a holder on
        another PC is gone. ``tick`` is called while waiting and may raise."""
        _held.add(self.nonce)
        got = False
        try:
            got = self._acquire(wait_s, tick)
            return got
        finally:
            if not got:
                _held.discard(self.nonce)

    def _acquire(self, wait_s: float, tick: Callable[[], None]) -> bool:
        start = since = time.monotonic()
        last: Optional[bytes] = None
        alive = False
        while not self._create():
            tick()
            now, text = time.monotonic(), self._read()
            if text is None:
                continue
            if text != last:
                alive = last is not None
                last, since = text, now
            if _gone(text) or now - since > STALE_S:
                self._take_over(text)
                continue
            if alive and now - start >= wait_s:
                return False
            time.sleep(0.1)
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()
        return True

    def _beat(self) -> None:
        while not self._stop.wait(BEAT_S):
            try:
                text = self._read()
                if text is None:             # (a restore swaps the folder it is in)
                    continue
                if not self._mine(text):
                    return
                with open(self.path, "r+b") as f:
                    f.write(self._text())
            except OSError:
                pass                         # tried again; check() has the last word

    def check(self) -> None:
        if not self._mine(self._read()):
            raise LeaseLost("Another PSPURP took over in the meantime")

    def copy_to(self, path: Path) -> None:
        """Also hold ``path``, a file that is about to be put in this one's place."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self._text())

    def release(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2)
        try:
            if self._mine(self._read()):
                self.path.unlink()
        except OSError:
            pass
        _held.discard(self.nonce)
