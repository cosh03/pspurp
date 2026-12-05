"""Timed spans in the desktop log (stderr): ``perf <local time> <name> dur=<s> [k=v ...]``, so link HELLO / plan /
check / push times can be read from ~/.cache/pspurp-desktop.out after a run on the real PSP."""
from __future__ import annotations

import contextlib
import functools
import sys
import time

MIN_S = 0.05            # shorter spans aren't logged (replans with nothing to do)


def _stamp() -> str:
    t = time.time()
    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int(t % 1 * 1000):03d}"


@contextlib.contextmanager
def span(name: str, **info):
    """``with perf.span("push", files=n) as s: ... s["bytes"] = b`` -> one log line when it took >= MIN_S."""
    t0 = time.perf_counter()
    start = _stamp()
    err = ""
    try:
        yield info
    except BaseException as e:
        err = type(e).__name__
        raise
    finally:
        dur = time.perf_counter() - t0
        if dur >= MIN_S or err:
            extra = "".join(f" {k}={v}" for k, v in info.items())
            print(f"perf {start} {name} dur={dur:.3f}s{extra}{' error=' + err if err else ''}", file=sys.stderr,
                  flush=True)


def timed(name: str, info=None):
    """Method decorator: the whole call is one span; ``info(self, *args, **kw)`` -> dict of fields (optional)."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            fields = {}
            if info is not None:
                try:
                    fields = info(*a, **kw)
                except Exception:  # noqa: BLE001
                    fields = {}
            with span(name, **fields):
                return fn(*a, **kw)
        return wrapper
    return deco
