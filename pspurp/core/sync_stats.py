"""Live numbers of a running sync for the UI (no Qt): files x of y, bytes, rate, time left, the file being written.

    meter = SyncMeter([(rel, size, key), ...])   # every file the replay writes, in write order
    meter.add(n)                                 # the transport's on_bytes
    st = meter.stats()                           # SyncStats (cheap: a bisect and a short window)

The transports report bytes only; a byte position tells the file (files are written in plan order), as
sync_core._ItemTracker does for the per-row progress.
"""
from __future__ import annotations

import bisect
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

# what one file costs on top of its bytes (open / rename / close / directory work on the PSP's FAT), in bytes of
# copying: the link moves ~1.5 MB/s and spends ~0.06-0.1 s per file, so many small files take far longer than
# their bytes say (SYNC-FIX.md: ~10 files/s)
FILE_COST = 128 * 1024
WINDOW_S = 4.0          # the rate and the time left follow the last few seconds (a slow file doesn't stall them)
ETA_AFTER_S = 0.6       # no time-left guess before this much copying (the first file says little)


@dataclass(frozen=True)
class SyncStats:
    files_done: int = 0
    files_total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    current: str = ""                 # card path (rel) of the file being written ("" between files / at the end)
    item: str = ""                    # the pending item it belongs to ("game:<id>", "save:<id>", "players")
    elapsed: float = 0.0              # seconds since copying started
    rate: float = 0.0                 # bytes per second over the last few seconds
    eta: Optional[float] = None       # seconds left (None: not known yet)

    @property
    def fraction(self) -> float:
        work = self.bytes_total + FILE_COST * self.files_total
        if work <= 0:
            return 0.0
        return min(1.0, (self.bytes_done + FILE_COST * self.files_done) / work)

    @property
    def current_name(self) -> str:
        return self.current.rsplit("/", 1)[-1]


def short_duration(seconds: Optional[float]) -> str:
    """"about 25 s", "about 3 min", "about 1 h 5 min"; "" when unknown."""
    if seconds is None or seconds < 0:
        return ""
    s = int(round(seconds))
    if s < 5:
        return "a few seconds"
    if s < 60:
        return f"about {max(5, round(s / 5) * 5)} s"
    m = round(s / 60)
    if m < 60:
        return f"about {m} min"
    return f"about {m // 60} h {m % 60} min" if m % 60 else f"about {m // 60} h"


def rate_text(rate: float) -> str:
    if rate <= 0:
        return ""
    from .report import human_size
    return f"{human_size(int(rate))}/s"


class SyncMeter:
    def __init__(self, writes: Iterable[tuple[str, int, str]], clock: Callable[[], float] = time.monotonic) -> None:
        self.rels: list[str] = []
        self.keys: list[str] = []
        self.ends: list[int] = []         # running byte position where each file ends
        self.empty: list[bool] = []
        pos = 0
        for rel, size, key in writes:
            pos += max(0, int(size))
            self.rels.append(rel)
            self.keys.append(key)
            self.ends.append(pos)
            self.empty.append(int(size) <= 0)
        self.total = pos
        self.done = 0
        self.clock = clock
        self.t0: Optional[float] = None
        self._win: deque = deque()        # (t, bytes, work) samples of the last WINDOW_S

    @property
    def files_total(self) -> int:
        return len(self.rels)

    def start(self) -> None:
        if self.t0 is None:
            self.t0 = self.clock()
            self._win.append((self.t0, 0, 0))

    def add(self, n: int) -> None:
        self.start()
        self.done = min(self.total, self.done + max(0, int(n)))
        t = self.clock()
        self._win.append((t, self.done, self._work()))
        while len(self._win) > 2 and t - self._win[1][0] >= WINDOW_S:
            self._win.popleft()

    def _files_done(self) -> int:
        # a file is done once every byte of it went out; empty files once a later byte did (or the end: final),
        # not as soon as the position reaches them (50 empty files would read 100% before anything was written)
        k = bisect.bisect_right(self.ends, self.done)
        while k > 0 and self.empty[k - 1] and self.ends[k - 1] == self.done:
            k -= 1
        return k

    def _work(self) -> int:
        return self.done + FILE_COST * self._files_done()

    def stats(self, final: bool = False) -> SyncStats:
        nf = len(self.rels)
        fd = nf if final else min(self._files_done(), nf)
        cur, key = ("", "") if fd >= nf else (self.rels[fd], self.keys[fd])
        now = self.clock()
        elapsed = 0.0 if self.t0 is None else max(0.0, now - self.t0)
        rate, eta = 0.0, None
        if len(self._win) >= 2:
            (t1, b1, w1), (t2, _b2, w2) = self._win[0], self._win[-1]
            span = max(now, t2) - t1
            if span > 0:
                # bytes per second for the display; work per second (bytes + per-file cost) for the time left
                rate = max(0.0, (self.done - b1) / span)
                wrate = (w2 - w1) / span
                left = (self.total - self.done) + FILE_COST * (nf - fd)
                if elapsed >= ETA_AFTER_S and wrate > 0:
                    eta = left / wrate
        if final:
            eta = 0.0
        return SyncStats(fd, nf, self.total if final else self.done, self.total, cur, key, elapsed, rate, eta)
