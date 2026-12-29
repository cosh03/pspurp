"""Game lists: the built-in "Liked" list plus lists the player makes (``lists.json`` in the app data dir).

No Qt. The data model is ready for a community backend later (nothing here talks to the network):

- every list has a stable id (uuid4 hex; the built-in Liked list is ``"liked"``), a name, a description and
  ISO-8601 UTC ``created`` / ``updated`` times;
- a game reference (:class:`GameRef`) names the game by its itch.io game id and page URL, which mean the same
  thing on every PC; ``library_id`` (this PC's library record) and ``title`` / ``cover_url`` are local helpers
  so a list can show games that are not (or no longer) in the library.

File format (``version`` 1)::

    {"version": 1, "lists": [{"id", "name", "description", "builtin", "created", "updated",
                              "games": [{"itch_game_id", "itch_url", "title", "cover_url", "library_id", "added"}]}]}

Safety: the file is written atomically (temp file + replace). A damaged file is kept as ``lists.json.damaged-<time>``
and the app starts with an empty set of lists; a file written by a newer PSPURP is backed up once
(``lists.json.v<N>.bak``) before it is first rewritten, and fields this version doesn't know are kept as they are.
"""
from __future__ import annotations

import json
import os
import shutil
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from . import paths
from .atomic import atomic_write_json

VERSION = 1
LIKED_ID = "liked"
LIKED_NAME = "Liked"
FILE_NAME = "lists.json"
MAX_NAME = 80
MAX_DESCRIPTION = 2000

_REF_FIELDS = ("itch_game_id", "itch_url", "title", "cover_url", "library_id", "added")
_LIST_FIELDS = ("id", "name", "description", "builtin", "created", "updated", "games")


class ListError(Exception):
    """A plain-language reason a list change can't be made (e.g. deleting the Liked list)."""


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def copied_description(description: str, owner: str) -> str:
    """The description of the player's own copy of someone's shared list (Game lists' Liked lists and Community
    both say it the same way): their text, then where it came from."""
    note = f"(copied from {owner or 'a player'}'s shared list on the PSPURP community)"
    return f"{description}\n\n{note}" if description else note


def norm_url(url: str) -> str:
    """itch.io page URL in one spelling: https, lower-case host, no query / fragment / trailing slash."""
    url = (url or "").strip()
    if not url:
        return ""
    u = urllib.parse.urlparse(url if "://" in url else "https://" + url)
    host = (u.hostname or "").lower()
    path = u.path.rstrip("/")
    return f"https://{host}{path}" if host else ""


@dataclass
class GameRef:
    """One game in a list. ``key`` identifies it: the itch URL, else the itch id, else the library record."""
    itch_game_id: int = 0
    itch_url: str = ""
    title: str = ""
    cover_url: str = ""
    library_id: str = ""
    added: str = ""
    extra: dict = field(default_factory=dict, repr=False, compare=False)   # fields from a newer version, kept

    def __post_init__(self) -> None:
        self.itch_url = norm_url(self.itch_url)
        try:
            self.itch_game_id = int(self.itch_game_id or 0)
        except (TypeError, ValueError):
            self.itch_game_id = 0

    @property
    def key(self) -> str:
        if self.itch_url:
            return "url:" + self.itch_url
        if self.itch_game_id:
            return f"itch:{self.itch_game_id}"
        return "lib:" + self.library_id if self.library_id else ""

    @property
    def publishable(self) -> bool:
        """Can be named on another PC (has an itch.io id or page)."""
        return bool(self.itch_url or self.itch_game_id)

    @property
    def keys(self) -> list[str]:
        """Everything the game can be found by; two refs of one game share at least one (see ``same_game``)."""
        return [k for k in ("url:" + self.itch_url if self.itch_url else "",
                            f"itch:{self.itch_game_id}" if self.itch_game_id else "",
                            "lib:" + self.library_id if self.library_id else "") if k]

    def same_game(self, other: "GameRef") -> bool:
        if self.itch_url and other.itch_url:
            return self.itch_url == other.itch_url
        if self.itch_game_id and other.itch_game_id:
            return self.itch_game_id == other.itch_game_id
        return bool(self.library_id) and self.library_id == other.library_id

    def merge_from(self, other: "GameRef") -> bool:
        """Fill blanks from ``other`` (the same game seen elsewhere); True when something changed."""
        changed = False
        for f in ("itch_game_id", "itch_url", "title", "cover_url", "library_id"):
            if not getattr(self, f) and getattr(other, f):
                setattr(self, f, getattr(other, f))
                changed = True
        return changed

    def follow_record(self, rec) -> bool:
        """The library record this ref points at is the truth for its itch.io page: a game linked (by hand or
        automatically) after it went into the list takes that page, so the list can be shared with it."""
        r = GameRef.from_record(rec)
        changed = False
        if r.itch_url and r.itch_url != self.itch_url:
            self.itch_url, changed = r.itch_url, True
            if self.itch_game_id != r.itch_game_id:
                self.itch_game_id = r.itch_game_id
        elif r.itch_game_id and r.itch_game_id != self.itch_game_id and not self.itch_url:
            self.itch_game_id, changed = r.itch_game_id, True
        return self.merge_from(r) or changed

    def to_dict(self) -> dict:
        d = dict(self.extra)
        d.update({f: getattr(self, f) for f in _REF_FIELDS})
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "GameRef":
        if not isinstance(d, dict):
            raise ValueError("not a game")
        known = {k: d[k] for k in _REF_FIELDS if k in d}
        for k in ("itch_url", "title", "cover_url", "library_id", "added"):
            if k in known and not isinstance(known[k], str):
                known[k] = str(known[k] or "")
        return cls(**known, extra={k: v for k, v in d.items() if k not in _REF_FIELDS})

    @classmethod
    def from_record(cls, rec) -> "GameRef":
        """From a library :class:`GameRecord`."""
        return cls(itch_game_id=getattr(rec, "itch_game_id", 0) or 0, itch_url=getattr(rec, "itch_url", "") or "",
                   title=rec.title, library_id=rec.id)

    @classmethod
    def from_itch(cls, game, library_id: str = "") -> "GameRef":
        """From a Discover :class:`ItchGame`."""
        return cls(itch_game_id=getattr(game, "game_id", 0) or 0, itch_url=game.url, title=game.title,
                   cover_url=getattr(game, "cover_url", "") or "", library_id=library_id)


@dataclass
class GameList:
    id: str
    name: str
    description: str = ""
    builtin: str = ""          # "liked" for the Liked list (can't be renamed or deleted); "" for the player's own
    created: str = ""
    updated: str = ""
    games: list = field(default_factory=list)   # [GameRef], in the player's order
    extra: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_liked(self) -> bool:
        return self.builtin == LIKED_ID

    def drop_duplicates(self) -> bool:
        """Two entries that became the same game (one was linked to itch.io later): keep the first, filled from
        the other. True when one went."""
        out: list[GameRef] = []
        for g in self.games:
            dup = next((o for o in out if o.key and o.key == g.key), None)
            if dup is None:
                out.append(g)
            else:
                dup.merge_from(g)
        if len(out) == len(self.games):
            return False
        self.games = out
        return True

    def find(self, ref: GameRef) -> int:
        """Index of ``ref``'s game in this list, or -1."""
        for i, g in enumerate(self.games):
            if g.same_game(ref):
                return i
        return -1

    def index_of_key(self, key: str) -> int:
        for i, g in enumerate(self.games):
            if g.key == key:
                return i
        return -1

    def to_dict(self) -> dict:
        d = dict(self.extra)
        d.update({"id": self.id, "name": self.name, "description": self.description, "builtin": self.builtin,
                  "created": self.created, "updated": self.updated, "games": [g.to_dict() for g in self.games]})
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "GameList":
        if not isinstance(d, dict) or not d.get("id"):
            raise ValueError("not a list")
        games = []
        for g in d.get("games") or []:
            try:
                ref = GameRef.from_dict(g)
            except (ValueError, TypeError):
                continue
            if ref.key and not any(x.same_game(ref) for x in games):
                games.append(ref)
        return cls(id=str(d["id"]), name=str(d.get("name") or "Untitled list")[:MAX_NAME],
                   description=str(d.get("description") or ""), builtin=str(d.get("builtin") or ""),
                   created=str(d.get("created") or ""), updated=str(d.get("updated") or ""), games=games,
                   extra={k: v for k, v in d.items() if k not in _LIST_FIELDS})


def lists_file() -> Path:
    return paths.app_data_dir() / FILE_NAME


class GameLists:
    """All lists, in the player's order; the Liked list is always there and always first."""

    def __init__(self, file: Optional[Path] = None) -> None:
        self.file = Path(file) if file else lists_file()
        self.lists: list[GameList] = []
        self.extra: dict = {}             # top-level fields from a newer version
        self.loaded_version = VERSION
        self.notice = ""                  # plain note about what happened while loading ("" = all fine)
        self._newer_backed_up = False
        self._by_game: Optional[dict] = None   # key → [(list, its ref)], see _index
        self.load()

    # --- file ---------------------------------------------------------------
    def load(self) -> None:
        self._by_game = None
        self.lists, self.extra, self.notice = [], {}, ""
        self.loaded_version = VERSION
        if self.file.is_file():
            try:
                data = json.loads(self.file.read_text(encoding="utf-8"))
                self._read(data)
            except (OSError, ValueError, TypeError, AttributeError) as e:
                self._set_aside_damaged(e)
        self._ensure_liked()

    def _read(self, data) -> None:
        if isinstance(data, list):          # version 0 sketch: a bare array of lists
            data = {"version": 0, "lists": data}
        if not isinstance(data, dict):
            raise ValueError("not a lists file")
        ver = data.get("version", 0)
        if not isinstance(ver, int) or ver < 0:
            raise ValueError("bad version")
        self.loaded_version = ver
        self.extra = {k: v for k, v in data.items() if k not in ("version", "lists")}
        seen: set[str] = set()
        for d in data.get("lists") or []:
            try:
                gl = GameList.from_dict(d)
            except (ValueError, TypeError):
                continue
            if gl.id in seen:
                continue
            seen.add(gl.id)
            self.lists.append(gl)
        if ver > VERSION:
            self.notice = ("Your game lists were saved by a newer PSPURP. They are shown as well as this version can; "
                           "a copy of the file is kept before anything is changed.")

    def _set_aside_damaged(self, err: Exception) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = self.file.with_name(f"{self.file.name}.damaged-{stamp}")
        try:
            os.replace(self.file, dest)
        except OSError:
            pass
        self.lists, self.extra = [], {}
        self.notice = f"The game lists file couldn't be read, so it was put aside as {dest.name} and lists start empty."

    def _ensure_liked(self) -> None:
        liked = [gl for gl in self.lists if gl.id == LIKED_ID or gl.is_liked]
        if not liked:
            t = now()
            self.lists.insert(0, GameList(LIKED_ID, LIKED_NAME, builtin=LIKED_ID, created=t, updated=t))
            return
        gl = liked[0]
        gl.builtin, gl.name = LIKED_ID, LIKED_NAME
        for other in liked[1:]:   # two Liked lists (hand-edited file): merge the second into the first
            for g in other.games:
                if gl.find(g) < 0:
                    gl.games.append(g)
            self.lists.remove(other)
        self.lists.remove(gl)
        self.lists.insert(0, gl)

    def save(self) -> None:
        self._by_game = None              # every change ends here (also one the disk refuses)
        self.file.parent.mkdir(parents=True, exist_ok=True)
        if self.loaded_version > VERSION and not self._newer_backed_up and self.file.is_file():
            bak = self.file.with_name(f"{self.file.name}.v{self.loaded_version}.bak")
            if not bak.exists():
                shutil.copy2(self.file, bak)
            self._newer_backed_up = True
        data = dict(self.extra)
        data["version"] = max(VERSION, self.loaded_version)
        data["lists"] = [gl.to_dict() for gl in self.lists]
        atomic_write_json(self.file, data)   # retries a moment when a virus scanner holds the old file

    # --- lists --------------------------------------------------------------
    @property
    def liked(self) -> GameList:
        return self.lists[0]

    def get(self, list_id: str) -> GameList:
        for gl in self.lists:
            if gl.id == list_id:
                return gl
        raise ListError("That list doesn't exist any more.")

    def __contains__(self, list_id: str) -> bool:
        return any(gl.id == list_id for gl in self.lists)

    @staticmethod
    def _clean_name(name: str) -> str:
        name = " ".join((name or "").split())[:MAX_NAME]
        if not name:
            raise ListError("A list needs a name.")
        return name

    def create(self, name: str, description: str = "") -> GameList:
        t = now()
        gl = GameList(uuid.uuid4().hex, self._clean_name(name), (description or "")[:MAX_DESCRIPTION],
                      created=t, updated=t)
        self.lists.append(gl)
        self.save()
        return gl

    def rename(self, list_id: str, name: str) -> None:
        gl = self.get(list_id)
        if gl.is_liked:
            raise ListError("The Liked list keeps its name.")
        gl.name = self._clean_name(name)
        self._touch(gl)

    def set_description(self, list_id: str, text: str) -> None:
        gl = self.get(list_id)
        text = (text or "").rstrip()[:MAX_DESCRIPTION]
        if text != gl.description:
            gl.description = text
            self._touch(gl)

    def delete(self, list_id: str) -> None:
        gl = self.get(list_id)
        if gl.is_liked:
            raise ListError("The Liked list can't be deleted. Unlike its games to empty it.")
        self.lists.remove(gl)
        self.save()

    def move_list(self, list_id: str, index: int) -> None:
        """Put a list at ``index`` among the player's lists (the Liked list stays first)."""
        gl = self.get(list_id)
        if gl.is_liked:
            return
        self.lists.remove(gl)
        index = max(1, min(int(index), len(self.lists)))
        self.lists.insert(index, gl)
        self.save()

    def reorder_lists(self, ids: Iterable[str]) -> None:
        """New order of the lists by id (unknown ids ignored, missing ones keep their place at the end)."""
        order = [i for i in ids if i in self]
        rest = [gl for gl in self.lists if gl.id not in order]
        by_id = {gl.id: gl for gl in self.lists}
        self.lists = [by_id[i] for i in dict.fromkeys(order)] + rest
        self._ensure_liked()
        self.save()

    # --- games in a list ----------------------------------------------------
    def add_game(self, list_id: str, ref: GameRef, index: Optional[int] = None) -> bool:
        """Add ``ref`` (at ``index``, default the end); False when it was already there (its details are refreshed)."""
        if not ref.key:
            raise ListError("That game can't be added to a list.")
        gl = self.get(list_id)
        i = gl.find(ref)
        if i >= 0:
            if gl.games[i].merge_from(ref):
                self.save()
            return False
        ref = GameRef.from_dict(ref.to_dict())   # the list keeps its own copy
        ref.added = ref.added or now()
        gl.games.insert(len(gl.games) if index is None else max(0, min(index, len(gl.games))), ref)
        self._touch(gl)
        return True

    def remove_game(self, list_id: str, ref_or_key) -> bool:
        gl = self.get(list_id)
        i = gl.index_of_key(ref_or_key) if isinstance(ref_or_key, str) else gl.find(ref_or_key)
        if i < 0:
            return False
        del gl.games[i]
        self._touch(gl)
        return True

    def move_game(self, list_id: str, key: str, index: int) -> None:
        gl = self.get(list_id)
        i = gl.index_of_key(key)
        if i < 0:
            return
        g = gl.games.pop(i)
        gl.games.insert(max(0, min(int(index), len(gl.games))), g)
        self._touch(gl)

    def reorder_games(self, list_id: str, keys: Iterable[str]) -> None:
        gl = self.get(list_id)
        by_key = {g.key: g for g in gl.games}
        order = [by_key[k] for k in dict.fromkeys(keys) if k in by_key]
        new = order + [g for g in gl.games if g not in order]
        if [g.key for g in new] != [g.key for g in gl.games]:
            gl.games = new
            self._touch(gl)

    # which lists a game is in, looked up by its keys: the pages ask for every card they paint
    def _index(self) -> dict:
        if self._by_game is None:
            by: dict[str, list] = {}
            for gl in self.lists:
                for g in gl.games:
                    for k in g.keys:
                        by.setdefault(k, []).append((gl, g))
            self._by_game = by
        return self._by_game

    def lists_with(self, ref: GameRef) -> list[GameList]:
        """The lists ``ref``'s game is in (Liked too), in the player's order."""
        by = self._index()
        hit = {gl.id for k in ref.keys for gl, g in by.get(k, ()) if g.same_game(ref)}
        return [gl for gl in self.lists if gl.id in hit] if hit else []

    @property
    def own(self) -> list[GameList]:
        """The lists the player made (without Liked)."""
        return [gl for gl in self.lists if not gl.is_liked]

    def own_with(self, ref: GameRef) -> list[GameList]:
        """The player's own lists the game is in: what the cards' list badge and "In my lists" go by."""
        return [gl for gl in self.lists_with(ref) if not gl.is_liked]

    # --- likes --------------------------------------------------------------
    def is_liked(self, ref: GameRef) -> bool:
        return any(gl.is_liked for gl in self.lists_with(ref))

    def set_liked(self, ref: GameRef, on: bool) -> bool:
        if on:
            self.add_game(LIKED_ID, ref, index=0)   # newest like on top
        else:
            self.remove_game(LIKED_ID, ref)
        return on

    def toggle_like(self, ref: GameRef) -> bool:
        """Like / unlike; returns the new state."""
        return self.set_liked(ref, not self.is_liked(ref))

    # --- library links ------------------------------------------------------
    def link_records(self, records) -> bool:
        """Fill ``library_id`` (and the itch id / URL) of list games that are now in the library; clears the
        ``library_id`` of games removed from it. Saves and returns True when something changed."""
        recs = list(records)
        ids = {r.id for r in recs}
        changed = False
        for gl in self.lists:
            for g in gl.games:
                if g.library_id and g.library_id not in ids:
                    if g.publishable:
                        g.library_id = ""
                        changed = True
                    continue
                if g.library_id:
                    rec = next(r for r in recs if r.id == g.library_id)
                    if g.follow_record(rec):   # linked to itch.io (or relinked) since it was added
                        changed = True
                    continue
                for r in recs:
                    if g.same_game(GameRef.from_record(r)):
                        g.library_id = r.id
                        changed = True
                        break
            changed |= gl.drop_duplicates()
        if changed:
            self.save()
        return changed

    def _touch(self, gl: GameList) -> None:
        gl.updated = now()
        self.save()
