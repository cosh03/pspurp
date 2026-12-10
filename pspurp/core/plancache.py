"""Memo for one planning pass (card status, sync plan): the card is read many times while planning, and every
read of a memory stick over the PSP's USB is slow. Inside ``with planning_pass():`` the same question about the
card (a folder listing, a file's stat, a manifest) or a game (its build hash) is answered once; outside a pass
every helper reads afresh. Planning never writes to the card, so answers stay true for the whole pass.

The memo lives in a context variable: each worker thread has its own pass."""
from __future__ import annotations

import contextvars
import os
import stat as statmod
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

_PASS: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("pspurp_planning_pass", default=None)
_MISSING = object()


@contextmanager
def planning_pass():
    """Start a pass (nested passes share the outer one)."""
    if _PASS.get() is not None:
        yield
        return
    token = _PASS.set({})
    try:
        yield
    finally:
        _PASS.reset(token)


def active() -> bool:
    return _PASS.get() is not None


def memo(key: tuple, fn: Callable[[], Any]) -> Any:
    """``fn()``, once per pass for this key (always called outside a pass). Exceptions are not remembered."""
    d = _PASS.get()
    if d is None:
        return fn()
    v = d.get(key, _MISSING)
    if v is _MISSING:
        v = d[key] = fn()
    return v


def stat(p) -> Optional[os.stat_result]:
    """``os.stat`` of a path, None when it is missing / unreadable."""
    def _do():
        try:
            return os.stat(p)
        except (OSError, ValueError):
            return None
    return memo(("stat", os.fspath(p)), _do)


def forget(key: tuple) -> None:
    """Drop one remembered answer of the current pass (something it depends on was just written)."""
    d = _PASS.get()
    if d is not None:
        d.pop(key, None)


def is_dir(p) -> bool:
    """A folder is there (one memoized stat)."""
    st = stat(p)
    return st is not None and statmod.S_ISDIR(st.st_mode)


def file_size(p) -> Optional[int]:
    """Size of a regular file, None when there is no such file (one stat instead of ``is_file`` + ``stat``)."""
    st = stat(p)
    return st.st_size if st is not None and statmod.S_ISREG(st.st_mode) else None


def listdir(folder) -> list[str]:
    """Names in a folder (readdir order); [] when it can't be listed."""
    def _do():
        try:
            return os.listdir(folder)
        except (OSError, ValueError):
            return []
    return list(memo(("ls", os.fspath(folder)), _do))


def child_ci(folder: Path, name: str) -> Optional[Path]:
    """The first entry of ``folder`` named ``name`` in any case (no stat)."""
    low = name.lower()
    for n in listdir(folder):
        if n.lower() == low:
            return Path(folder) / n
    return None


def in_pass(fn):
    """Decorator: run the function inside a planning pass."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with planning_pass():
            return fn(*a, **kw)
    return wrapper
