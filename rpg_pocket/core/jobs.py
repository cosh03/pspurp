"""Progress callbacks and cancel tokens for long-running jobs.

A job function takes ``progress: ProgressFn | None`` and ``cancel: CancelToken | None``.
``progress(fraction, message)`` gets a fraction in 0..1 (or -1 when unknown) and a plain-language step.
"""
from __future__ import annotations

import threading
from typing import Callable, Optional

from .errors import Cancelled

ProgressFn = Callable[[float, str], None]


class CancelToken:
    """Thread-safe cancel flag. The UI calls ``cancel()``; jobs call ``check()`` between steps."""

    def __init__(self) -> None:
        self._ev = threading.Event()

    def cancel(self) -> None:
        self._ev.set()

    @property
    def cancelled(self) -> bool:
        return self._ev.is_set()

    def check(self) -> None:
        if self._ev.is_set():
            raise Cancelled()


def check(cancel: Optional[CancelToken]) -> None:
    if cancel is not None:
        cancel.check()


class Reporter:
    """Maps a sub-step's 0..1 progress into a [start, end] slice of the parent's progress."""

    def __init__(self, progress: Optional[ProgressFn], start: float = 0.0, end: float = 1.0) -> None:
        self.progress = progress
        self.start = start
        self.end = end

    def __call__(self, fraction: float, message: str) -> None:
        if self.progress is None:
            return
        if fraction < 0:
            self.progress(-1, message)
        else:
            f = min(max(fraction, 0.0), 1.0)
            self.progress(self.start + (self.end - self.start) * f, message)

    def sub(self, start: float, end: float) -> "Reporter":
        span = self.end - self.start
        return Reporter(self.progress, self.start + span * start, self.start + span * end)
