"""Shared game lists that update themselves (``list-shares.json`` in the app data dir). No Qt, no network.

A list the player shared stays linked to its community copy here: the server id, whether it updates
automatically (default on), a fingerprint of what was last sent and whether a change is still waiting to go up.
The UI driver (``pspurp/ui/list_sync.py``) asks :meth:`ListSharing.due` which lists to send, sends them on a
worker thread and reports back with :meth:`published` / :meth:`failed`.

Timing: a change goes up ``DEBOUNCE_S`` after the last edit, at most once per ``MIN_INTERVAL_S`` per list.
Failed sends that may work later (offline, server trouble, rate limits) are retried with a growing pause;
the pending mark is saved, so a change made offline (or just before quitting) goes up on the next start.
A list removed from Community while offline is remembered too (``unpublish``) and removed when online.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

from . import paths

FILE_NAME = "list-shares.json"
DEBOUNCE_S = 30.0
MIN_INTERVAL_S = 60.0
RETRY_FIRST_S = 30.0
RETRY_MAX_S = 15 * 60.0

# what the list header says
UP_TO_DATE, UPDATING, OFFLINE, FAILED, MANUAL = "up_to_date", "updating", "offline", "failed", "manual"
STATUS_TEXT = {
    UP_TO_DATE: "Shared · up to date",
    UPDATING: "Updating…",
    OFFLINE: "Will update when online",
    FAILED: "Update failed — retry",
    MANUAL: "Shared · your changes aren't sent until you update",
}


def fingerprint(gl) -> str:
    """What other players see of a list: its name, notes and itch.io games in order."""
    from .community import publishable_games
    data = [gl.name, gl.description, publishable_games(gl)]
    return hashlib.sha1(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()


def retryable(err) -> bool:
    """Offline, server trouble or a rate limit: worth trying again later without the player."""
    status = int(getattr(err, "status", 0) or 0)
    return getattr(err, "code", "") == "offline" or status == 0 or status >= 500 or status == 429


@dataclass
class Share:
    server_id: str = ""
    auto: bool = True
    sent: str = ""            # fingerprint of what the server has
    pending: bool = False     # a change waits to go up
    offline: bool = False     # the last try couldn't reach the server
    error: str = ""           # plain message of the last failure ("" = none)
    fails: int = 0
    retry_at: float = 0.0     # wall clock: no automatic try before this
    last_sent: float = 0.0    # wall clock of the last successful send
    unpublish: bool = False   # the local list was deleted; remove the community copy when online

    @classmethod
    def from_dict(cls, d: dict) -> "Share":
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**known)


class ListSharing:
    def __init__(self, file: Optional[Path] = None, clock: Callable[[], float] = time.time) -> None:
        self.file = Path(file) if file else paths.app_data_dir() / FILE_NAME
        self.clock = clock
        self.shares: dict[str, Share] = {}
        self.busy: set[str] = set()              # sends in flight (not saved)
        self._changed_at: dict[str, float] = {}  # last edit seen, for the debounce (not saved: start = due now)
        self._seen: dict[str, str] = {}          # last fingerprint seen per list
        self._forced: set[str] = set()           # Retry / Update now pressed: send at the next check
        self.load()

    # --- file ---------------------------------------------------------------
    def load(self) -> None:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
            items = data.get("lists") if isinstance(data, dict) else None
            self.shares = {str(k): Share.from_dict(v) for k, v in (items or {}).items() if isinstance(v, dict)}
        except (OSError, ValueError, TypeError):
            self.shares = {}

    def save(self) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_name(self.file.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "lists": {k: asdict(v) for k, v in self.shares.items()}}, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.file)

    # --- state ----------------------------------------------------------------
    def get(self, list_id: str) -> Optional[Share]:
        s = self.shares.get(list_id)
        return s if s is not None and not s.unpublish else None

    def is_shared(self, list_id: str) -> bool:
        return self.get(list_id) is not None

    def mark_shared(self, list_id: str, server_id: str, gl=None, auto: Optional[bool] = None) -> Share:
        """The list was published by hand (Share → Publish / Update): what the server has now is ``gl``."""
        s = self.shares.get(list_id) or Share()
        s.server_id, s.unpublish = server_id, False
        if auto is not None:
            s.auto = auto
        if gl is not None:
            s.sent = fingerprint(gl)
            s.pending, s.offline, s.error, s.fails, s.retry_at = False, False, "", 0, 0.0
            s.last_sent = self.clock()
            self._seen[list_id] = s.sent
        self.shares[list_id] = s
        self.save()
        return s

    def adopt(self, list_id: str, server_id: str, gl) -> None:
        """A list shared before automatic updates existed (found in the server's /my/lists): linked as it is."""
        if list_id not in self.shares:
            self.mark_shared(list_id, server_id, gl)

    def mark_unshared(self, list_id: str) -> None:
        if self.shares.pop(list_id, None) is not None:
            self.save()
        self._changed_at.pop(list_id, None)
        self._seen.pop(list_id, None)

    def set_auto(self, list_id: str, on: bool) -> None:
        s = self.get(list_id)
        if s is not None and s.auto != on:
            s.auto = on
            self.save()

    # --- changes ------------------------------------------------------------------
    def note(self, gl) -> bool:
        """Look at a list (after any change, and now and then): True when it now differs from what was sent."""
        s = self.get(gl.id)
        if s is None:
            return False
        fp = fingerprint(gl)
        if fp != self._seen.get(gl.id):
            first = gl.id not in self._seen      # first look since start: a saved pending change is due now
            self._seen[gl.id] = fp
            if fp != s.sent and not first:
                self._changed_at[gl.id] = self.clock()
                if s.error and not s.retry_at:   # a new edit may fix what the server refused: try again
                    s.error, s.fails = "", 0
                    self.save()
        differs = fp != s.sent
        if differs != s.pending:
            s.pending = differs
            if not differs:
                s.offline, s.error, s.fails, s.retry_at = False, "", 0, 0.0
            self.save()
        return differs

    def due(self) -> list[str]:
        """Lists to send now (auto on, a change waiting, quiet for ``DEBOUNCE_S``, not sent in the last minute,
        not waiting for a retry), plus community copies of deleted lists to remove."""
        t = self.clock()
        out = []
        for lid, s in self.shares.items():
            if lid in self.busy or t < s.retry_at:
                continue
            if s.unpublish or lid in self._forced:
                out.append(lid)
                continue
            if not (s.pending and s.auto) or (s.error and not s.offline and not s.retry_at):
                continue   # a failure that needs the player waits for Retry
            if t - self._changed_at.get(lid, 0.0) < DEBOUNCE_S or t - s.last_sent < MIN_INTERVAL_S:
                continue
            out.append(lid)
        return out

    def begin(self, list_id: str) -> None:
        self.busy.add(list_id)
        self._forced.discard(list_id)

    def published(self, list_id: str, server_id: str, fp: str) -> None:
        self.busy.discard(list_id)
        s = self.shares.get(list_id)
        if s is None:
            return
        s.server_id = server_id or s.server_id
        s.sent, s.last_sent = fp, self.clock()
        s.pending = self._seen.get(list_id, fp) != fp      # edited again while it was going up
        s.offline, s.error, s.fails, s.retry_at = False, "", 0, 0.0
        self.save()

    def unpublished(self, list_id: str) -> None:
        self.busy.discard(list_id)
        self.mark_unshared(list_id)

    def failed(self, list_id: str, err) -> None:
        self.busy.discard(list_id)
        s = self.shares.get(list_id)
        if s is None:
            return
        if getattr(err, "status", 0) == 404 and s.unpublish:   # already gone
            self.mark_unshared(list_id)
            return
        s.fails += 1
        s.offline = getattr(err, "code", "") == "offline"
        s.error = str(err) or "The update didn't go through."
        s.retry_at = (self.clock() + min(RETRY_FIRST_S * 2 ** (s.fails - 1), RETRY_MAX_S)) if retryable(err) else 0.0
        self.save()

    def retry(self, list_id: str) -> None:
        """The player pressed Retry / Update now: send at the next check, whatever the timers say."""
        s = self.shares.get(list_id)
        if s is None:
            return
        s.error, s.offline, s.retry_at = "", False, 0.0
        self._forced.add(list_id)
        self.save()

    def status(self, list_id: str) -> str:
        s = self.get(list_id)
        if s is None:
            return ""
        if list_id in self.busy:
            return UPDATING
        if s.offline:
            return OFFLINE
        if s.error:
            return FAILED
        if s.pending:
            return UPDATING if s.auto else MANUAL
        return UP_TO_DATE

    # --- deleting a list ----------------------------------------------------------
    def local_deleted(self, list_id: str, remove_from_community: bool) -> Optional[str]:
        """The player deleted a shared list here. With ``remove_from_community`` the community copy is removed
        (now, or when online; returns its server id); otherwise it stays up as it last was and is no longer
        linked. Returns None when nothing is to be removed."""
        s = self.shares.get(list_id)
        if s is None:
            return None
        if not remove_from_community or not s.server_id:
            self.mark_unshared(list_id)
            return None
        s.unpublish, s.pending, s.error, s.offline, s.fails, s.retry_at = True, False, "", False, 0, 0.0
        self._changed_at.pop(list_id, None)
        self.save()
        return s.server_id
