"""Shared community lists the player liked: a local copy (liked-lists.json, app data) so the Game lists page
shows them offline. The server (GET /lists/liked) is the truth; :meth:`LikedLists.refresh` replaces the copy."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import paths
from .lists import GameList, GameRef

FILE_NAME = "liked-lists.json"
PREFIX = "shared:"     # GameList ids of liked lists on the Game lists page


@dataclass
class LikedList:
    id: str
    name: str
    author: str = ""              # display name
    owner: str = ""               # username
    description: str = ""
    game_count: int = 0
    covers: list = field(default_factory=list)
    games: list = field(default_factory=list)   # [GameRef] snapshot
    updated: int = 0              # server time the list last changed
    liked_at: int = 0

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "author": self.author, "owner": self.owner,
                "description": self.description, "game_count": self.game_count, "covers": list(self.covers),
                "games": [g.to_dict() for g in self.games], "updated": self.updated, "liked_at": self.liked_at}

    @classmethod
    def from_dict(cls, d: dict) -> "LikedList":
        games = []
        for g in d.get("games") or []:
            try:
                games.append(GameRef.from_dict(g))
            except (ValueError, TypeError):
                pass
        return cls(str(d["id"]), str(d.get("name") or "Shared list"), str(d.get("author") or ""),
                   str(d.get("owner") or ""), str(d.get("description") or ""), int(d.get("game_count") or len(games)),
                   [c for c in d.get("covers") or [] if isinstance(c, str)], games, int(d.get("updated") or 0),
                   int(d.get("liked_at") or 0))

    @classmethod
    def from_shared(cls, sl, liked_at: int = 0) -> "LikedList":
        """From a community :class:`SharedList` (``games`` empty when it came from a browse page)."""
        return cls(sl.id, sl.name, sl.owner_name, sl.owner, sl.description, sl.game_count or len(sl.games),
                   list(sl.covers), [GameRef(itch_game_id=g.itch_game_id, itch_url=g.itch_url, title=g.title,
                                             cover_url=g.cover_url) for g in sl.games], sl.updated, liked_at)

    def as_game_list(self) -> GameList:
        """Read-only view for the Game lists page (id ``shared:<id>``)."""
        games = [GameRef(itch_game_id=g.itch_game_id, itch_url=g.itch_url, title=g.title, cover_url=g.cover_url,
                         library_id=g.library_id) for g in self.games]
        return GameList(PREFIX + self.id, self.name, self.description, created="", updated=str(self.updated),
                        games=games)


def liked_lists_file() -> Path:
    return paths.app_data_dir() / FILE_NAME


class LikedLists:
    def __init__(self, file: Optional[Path] = None) -> None:
        self.file = Path(file) if file else liked_lists_file()
        self.items: list[LikedList] = []
        self.fetched = False          # the server's list was read at least once (likes from before this feature)
        self.load()

    def load(self) -> None:
        self.items, self.fetched = [], False
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        self.fetched = bool(data.get("fetched"))
        for d in data.get("lists") or []:
            try:
                self.items.append(LikedList.from_dict(d))
            except (KeyError, ValueError, TypeError, AttributeError):
                continue

    def save(self) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_name(self.file.name + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "fetched": self.fetched,
                                   "lists": [x.to_dict() for x in self.items]}, indent=1, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, self.file)

    def get(self, list_id: str) -> Optional[LikedList]:
        list_id = list_id[len(PREFIX):] if list_id.startswith(PREFIX) else list_id
        return next((x for x in self.items if x.id == list_id), None)

    def put(self, item: LikedList) -> None:
        """A list was just liked: newest first; a known snapshot keeps its games when ``item`` has none."""
        old = self.get(item.id)
        if old is not None:
            if not item.games:
                item.games = old.games
            self.items.remove(old)
        self.items.insert(0, item)
        self.save()

    def remove(self, list_id: str) -> bool:
        x = self.get(list_id)
        if x is None:
            return False
        self.items.remove(x)
        self.save()
        return True

    def replace(self, items: list[LikedList]) -> bool:
        """The server's answer; True when something the page shows changed."""
        before = [x.to_dict() for x in self.items]
        self.items = list(items)
        changed = before != [x.to_dict() for x in self.items] or not self.fetched
        self.fetched = True
        if changed:
            self.save()
        return changed



def fetch(client) -> list[LikedList]:
    """Worker thread: the server's liked lists (CommunityError when offline / signed out). The UI thread then
    hands them to :meth:`LikedLists.replace`."""
    return [LikedList.from_shared(sl, getattr(sl, "liked_at", 0)) for sl in client.liked_lists()]
