"""Download sizes shown while browsing Discover.

itch's lists carry no file sizes, so a game's uploads are looked up (signed in, one small API call, plus the public
``data.json`` when the game id isn't known yet) and the size of the upload PSPURP would download is kept on disk
for a week. "No size" answers are kept too, for a few hours, so scrolling doesn't ask again.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import paths

SIZE_TTL = 7 * 24 * 3600          # a known size, in seconds
NO_SIZE_TTL = 6 * 3600            # "itch gave no size" / nothing usable / the lookup failed
REQUEST_GAP = 0.25                # seconds between two requests to itch.io, across all workers
WORKERS = 2                       # lookups at a time


def cache_file() -> Path:
    return paths.app_cache_dir() / "upload-sizes.json"


class SizeCache:
    """``key → (size or None, saved at)`` in one JSON file. Thread safe; written atomically."""

    def __init__(self, path: Optional[Path] = None, ttl: float = SIZE_TTL, no_size_ttl: float = NO_SIZE_TTL,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path) if path is not None else cache_file()
        self.ttl, self.no_size_ttl, self.clock = ttl, no_size_ttl, clock
        self._lock = threading.Lock()
        self._data: Optional[dict] = None

    def _load(self) -> dict:
        if self._data is None:
            try:
                d = json.loads(self.path.read_text(encoding="utf-8"))
                self._data = d if isinstance(d, dict) else {}
            except (OSError, ValueError):
                self._data = {}
        return self._data

    def lookup(self, key: str) -> tuple[bool, Optional[int]]:
        """(fresh entry found, size). ``(True, None)`` = known to have no size; ``(False, None)`` = ask itch."""
        with self._lock:
            e = self._load().get(key)
            if not isinstance(e, dict):
                return False, None
            size, at = e.get("size"), e.get("at")
            if not isinstance(at, (int, float)):
                return False, None
            size = size if isinstance(size, int) and size > 0 else None
            age = self.clock() - at
            if age < 0 or age >= (self.ttl if size else self.no_size_ttl):
                return False, None
            return True, size

    def store(self, key: str, size: Optional[int]) -> None:
        with self._lock:
            d = self._load()
            d[key] = {"size": int(size) if size and size > 0 else None, "at": self.clock()}
            self._prune(d)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(self.path.name + f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(d), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                pass

    def _prune(self, d: dict) -> None:
        now = self.clock()
        for k in [k for k, e in d.items()
                  if not isinstance(e, dict) or not isinstance(e.get("at"), (int, float))
                  or now - e["at"] >= (self.ttl if e.get("size") else self.no_size_ttl)]:
            del d[k]


class RateLimiter:
    """At least ``gap`` seconds between the starts of two requests, whichever thread makes them."""

    def __init__(self, gap: float = REQUEST_GAP, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.gap, self.clock, self.sleep = gap, clock, sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self.clock()
            start = max(now, self._next)
            self._next = start + self.gap
        if start > now:
            self.sleep(start - now)


def cache_key(game_url: str, system: str = "") -> str:
    return (game_url or "").strip().rstrip("/").lower() + "|" + (system or "")


def lookup_size(client, game, system: str = "", limiter: Optional[RateLimiter] = None) -> Optional[int]:
    """Size in bytes of the upload a download of ``game`` would fetch (``itch.preferred_upload``), or None.
    Raises on network errors (the caller decides whether to remember the miss)."""
    from . import itch
    wait = limiter.wait if limiter is not None else (lambda: None)
    tags = list(game.tags or [])
    gid = game.game_id
    if gid is None:
        wait()
        data = itch.game_page_data(game.url, client.http)
        gid = data["id"]
        tags += [t for t in (data.get("tags") or []) if isinstance(t, str) and t not in tags]
    wait()
    ups = client.uploads(gid, game.download_key_id)
    up = itch.preferred_upload(ups, tags, system)
    return up.size if up is not None and up.size > 0 else None
