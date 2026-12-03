"""App-side glue for pspurp-link (no Qt): watches host0: for the PSP's hello and journal and drives the pending
model (core/pending.py); sends journal acks and "pending apply" to the launcher through host0:/pspurp-input.

    w = LinkWatcher(pending)        # pending = core.pending.PendingChanges
    w.start()                       # polls about once a second in its own thread; w.stop()

Rules (pspurp-launcher DESIGN.md §8): the first fresh hello (written within ``STALE_S``) while the PSP is on the bus
as the link (054c:01c9) → ``link_connected(fs, hello, journal)``; a newer hello / journal → ``link_hello`` /
``link_journal``; hello older than ``STALE_S`` or the link gone from the bus → ``link_disconnected``. After the model
took journal entries in: ``<seq> journal ack <n>``. After a link sync that wrote something while the launcher runs:
``<seq> pending apply`` (the launcher moves PSP/PSPURP/pending/* into place).
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import psp_link
from .errors import PSPURPError
from .link_state import Hello, parse_hello, parse_journal

HELLO = "pspurp-hello"
JOURNAL = "pspurp-journal"
INPUT = "pspurp-input"
STALE_S = 25.0
POLL_S = 1.0
FIND_EVERY_S = 5.0
COMMAND_GAP_S = 0.5            # the launcher reads pspurp-input every 250 ms: never overwrite an unread command


def default_fs_factory(hello: Hello):
    """A LinkCardFS over a new psplink_transfer session (LinkUnavailable / OSError when it can't open yet)."""
    from . import psplink_transfer as pt
    from .cardfs import link_cardfs
    t = pt.PspTransfer.connect()
    fs = link_cardfs(t, free=lambda: hello.free_bytes)
    fs.close = lambda: t.close(sync=False)
    return fs


class LinkWatcher:
    def __init__(self, pending, find_host0: Callable[[], Optional[Path]] = psp_link.find_host0,
                 usb_mode: Callable[[], str] = psp_link.usb_mode, fs_factory: Callable = default_fs_factory,
                 clock: Callable[[], float] = time.time) -> None:
        self.pending = pending
        self.find_host0 = find_host0
        self.usb_mode = usb_mode
        self.fs_factory = fs_factory
        self.clock = clock
        self.root: Optional[Path] = None
        self.fs = None
        self.hello: Optional[Hello] = None
        self.connected = False
        self.suppressed = False          # the owner pressed Disconnect: wait until this link session ends
        self._hello_mt = None
        self._journal_mt = None
        self._acked = (None, 0)
        self._last_find = -1e9
        self._last_cmd = -1e9
        self._seq = int(clock() * 10) % 1_000_000_000
        self._queue: list[str] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        pending.on_after_sync = self._after_sync
        pending.on_disconnect_request = self.disconnect

    # ---- thread -----------------------------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="pspurp-link-watch", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._close_fs()

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - the watcher must survive anything
                print(f"link watch: {e!r}", file=sys.stderr)

    # ---- one poll ---------------------------------------------------------------------------------------
    def _mtime(self, name: str) -> Optional[float]:
        try:
            return os.stat(self.root / name).st_mtime
        except (OSError, TypeError):
            return None

    def _read(self, name: str) -> Optional[str]:
        try:
            return (self.root / name).read_text(encoding="utf-8", errors="replace")
        except (OSError, TypeError):
            return None

    def tick(self) -> None:
        with self._lock:
            now = self.clock()
            if self.root is None or not self.root.is_dir():
                if now - self._last_find < FIND_EVERY_S and not self.connected:
                    return
                self._last_find = now
                self.root = self.find_host0()
            on_bus = self.usb_mode() == psp_link.USB_LINK
            hmt = self._mtime(HELLO) if self.root is not None else None
            fresh = on_bus and hmt is not None and now - hmt <= STALE_S
            if not fresh:
                self.suppressed = False
                if self.connected:
                    self._drop()
                if not on_bus:
                    self.root = None
                return
            if self.suppressed:
                return
            if not self.connected:
                self._connect(hmt)
            else:
                self._follow(hmt)
            if self.connected:
                self._ack()
            self._flush_commands(now)

    def _connect(self, hmt: float) -> None:
        text = self._read(HELLO)
        if not text:
            return
        hello = parse_hello(text, now=self.clock())
        try:
            fs = self.fs_factory(hello)
        except (PSPURPError, OSError) as e:
            print(f"link watch: transfer not ready: {e}", file=sys.stderr)
            return
        jtext = self._read(JOURNAL)
        self.fs, self.hello, self.connected = fs, hello, True
        self._hello_mt, self._journal_mt = hmt, self._mtime(JOURNAL)
        self.pending.link_connected(fs, hello, parse_journal(jtext) if jtext is not None else None)

    def _follow(self, hmt: float) -> None:
        if hmt != self._hello_mt:
            text = self._read(HELLO)
            if text:
                self._hello_mt = hmt
                self.hello = parse_hello(text, now=self.clock())
                self.pending.link_hello(self.hello)
        jmt = self._mtime(JOURNAL)
        if jmt is not None and jmt != self._journal_mt:
            text = self._read(JOURNAL)
            if text is not None:
                self._journal_mt = jmt
                self.pending.link_journal(parse_journal(text))

    def _ack(self) -> None:
        jid, seq = self.pending.journal_applied()
        h = self.hello
        if h is None or not seq or (h.journal_id and jid and jid != h.journal_id):
            return
        if seq <= h.journal_base or (self._acked[0] == jid and seq <= self._acked[1]):
            return
        self._acked = (jid, seq)
        self.command(f"journal ack {seq}")

    def _drop(self) -> None:
        self.connected = False
        self._close_fs()
        self.pending.link_disconnected()

    def _close_fs(self) -> None:
        fs, self.fs = self.fs, None
        close = getattr(fs, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001
                pass

    # ---- commands to the launcher ---------------------------------------------------------------------
    def command(self, text: str) -> None:
        with self._lock:
            self._queue.append(text)
            self._flush_commands(self.clock())

    def _flush_commands(self, now: float) -> None:
        if not self._queue or self.root is None or now - self._last_cmd < COMMAND_GAP_S:
            return
        text = self._queue.pop(0)
        self._seq += 1
        line = f"{self._seq} {text}\n"
        try:
            tmp = self.root / ".pspurp-input.app"
            tmp.write_text(line)
            os.replace(tmp, self.root / INPUT)
            self._last_cmd = now
        except OSError as e:
            print(f"link watch: command not sent: {e}", file=sys.stderr)

    # ---- hooks from the model -------------------------------------------------------------------------
    def _after_sync(self, outcome, wrote: int, running) -> None:
        if wrote and getattr(running, "kind", "") == "launcher":
            self.command("pending apply")

    def disconnect(self) -> None:
        """The owner's Disconnect: close the link session; it comes back when the PSP connects again."""
        with self._lock:
            self.suppressed = True
            if self.connected:
                self.connected = False
                self._close_fs()
