"""SHA-256 of files whose bytes on disk are not their content: a shadow card's placeholders hold only a marker,
their hash is the card file's (``ShadowCard.entries``). The sync's hash caches ask here before reading a file, so
a plan on the shadow hashes a placeholder like the card file it stands for, and nothing has to be stat'ed up
front (seeding every placeholder took 0.2-0.35 s of each plan with 15k card files)."""
from __future__ import annotations

import os
import threading
import weakref
from typing import Optional

_LOCK = threading.Lock()
_SOURCES: dict[int, weakref.ref] = {}     # id -> object with known_sha(path: str) -> Optional[str]


def add(src) -> None:
    """Ask ``src.known_sha(path)`` from now on (while ``src`` lives)."""
    k = id(src)
    with _LOCK:
        _SOURCES[k] = weakref.ref(src, lambda _r, k=k: _drop(k))


def _drop(k: int) -> None:
    with _LOCK:
        _SOURCES.pop(k, None)


def lookup(p) -> Optional[str]:
    """The known SHA-256 of this file, None when no source knows it (then hash its bytes)."""
    with _LOCK:
        srcs = [r() for r in _SOURCES.values()]
    s = os.fspath(p)
    for src in srcs:
        sha = src.known_sha(s) if src is not None else None
        if sha:
            return sha
    return None
