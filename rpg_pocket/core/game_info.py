"""More about one itch.io game for the Discover details panel, from public data only (no page scraping):

- ``<game page>/data.json``: id, title, cover_image, screenshots, tags, authors (name + url), links;
- the developer's own games feed, ``https://itch.io/games/by-<user>.xml`` (same RSS as the browse lists).

The Discover panel keeps answers for the session; images go through the cover cache on disk.
"""
from __future__ import annotations

import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Optional

from .itch import (FeedSource, Http, ItchError, ItchGame, _load_tags_cache, _save_tags_cache, default_http,
                   game_page_data, parse_feed, runnable_system)

MORE_BY_LIMIT = 4          # cards under "More by this developer"
MORE_BY_LOOKUPS = 6        # data.json lookups to tell which of the developer's games RPG Pocket can run
LOOKUP_DELAY = 0.3         # seconds between them (one at a time)


@dataclass
class Author:
    name: str
    url: str = ""


@dataclass
class GameInfo:
    id: Optional[int] = None
    title: str = ""
    cover_image: str = ""
    screenshots: list = field(default_factory=list)   # image URLs, in itch's order
    tags: list = field(default_factory=list)          # tag slugs ("pixel-art")
    authors: list = field(default_factory=list)       # Author
    links: dict = field(default_factory=dict)         # "self", "comments", …


def parse_game_data(d: object) -> GameInfo:
    """data.json → GameInfo. Unknown or malformed fields are skipped, never fatal."""
    if not isinstance(d, dict):
        return GameInfo()

    def strs(v) -> list:
        return [str(x).strip() for x in v if isinstance(x, (str, int)) and str(x).strip()] if isinstance(v, list) else []

    authors = []
    for a in d.get("authors") or []:
        if isinstance(a, dict) and str(a.get("name") or "").strip():
            url = str(a.get("url") or "").strip()
            authors.append(Author(str(a["name"]).strip(), url if url.startswith("https://") else ""))
    links = {str(k): str(v) for k, v in (d.get("links") or {}).items() if isinstance(v, str)} \
        if isinstance(d.get("links"), dict) else {}
    shots = [u for u in strs(d.get("screenshots")) if u.startswith("https://")]
    gid = d.get("id")
    return GameInfo(id=gid if isinstance(gid, int) else None, title=str(d.get("title") or ""),
                    cover_image=str(d.get("cover_image") or ""), screenshots=shots, tags=strs(d.get("tags")),
                    authors=authors, links=links)


def game_info(game_url: str, http: Optional[Http] = None) -> GameInfo:
    """The game's data.json, parsed. Also remembers its tags (on disk) for the runnable check."""
    key = game_url.rstrip("/").lower()
    info = parse_game_data(game_page_data(game_url, http))
    cache = _load_tags_cache()
    if key not in cache:
        cache[key] = {"tags": info.tags, "system": runnable_system(info.tags)}
        _save_tags_cache(cache)
    return info


def developer_of(game: ItchGame, info: Optional[GameInfo] = None) -> str:
    """The itch user name whose games feed to read: the first author's page, else the game's subdomain."""
    for a in (info.authors if info else []):
        host = urllib.parse.urlparse(a.url).hostname or ""
        if host.endswith(".itch.io") and host.count(".") == 2:
            return host.split(".")[0]
    return game.author


def developer_feed_url(user: str) -> str:
    return f"https://itch.io/games/by-{urllib.parse.quote(user)}.xml"


def more_by_developer(game: ItchGame, info: Optional[GameInfo] = None, http: Optional[Http] = None,
                      limit: int = MORE_BY_LIMIT, max_lookups: int = MORE_BY_LOOKUPS,
                      sleep: Callable[[float], None] = time.sleep, cancel=None, progress=None) -> list[ItchGame]:
    """A few other games by the same developer that RPG Pocket can run (tags from data.json, cached on disk).
    Games past the lookup budget are left out rather than guessed."""
    user = developer_of(game, info)
    if not user:
        return []
    http = http or default_http()
    r = http.get(developer_feed_url(user), headers={"Accept": "application/rss+xml, text/xml, */*"})
    if r.status != 200:
        raise ItchError("itch.io couldn't list this developer's games.", f"HTTP {r.status}")
    me = game.url.rstrip("/").lower()
    cache = _load_tags_cache()
    out, lookups, changed = [], 0, False
    for g in parse_feed(r.body):
        if len(out) >= limit:
            break
        key = g.url.rstrip("/").lower()
        if key == me:
            continue
        entry = cache.get(key)
        if entry is None:
            if lookups >= max_lookups:
                continue
            if lookups:
                sleep(LOOKUP_DELAY)
            if cancel is not None and getattr(cancel, "cancelled", False):
                break
            lookups += 1
            try:
                tags = parse_game_data(game_page_data(g.url, http)).tags
            except (ItchError, ValueError, AttributeError):
                continue
            entry = cache[key] = {"tags": tags, "system": runnable_system(tags)}
            changed = True
        if entry.get("system"):
            g.tags = list(entry.get("tags") or [])
            out.append(g)
    if changed:
        _save_tags_cache(cache)
    return out


def engines_for_tags(tags, sources: tuple[FeedSource, ...]) -> list[str]:
    """Source keys whose list this game would be in, judged from its tags (for games not found via a list)."""
    keys = {t.lower() for t in tags or ()}
    out = []
    for s in sources:
        slug = s.path.removeprefix("tag-").removeprefix("made-with-")
        if keys & {slug, s.path, s.key}:
            out.append(s.key)
    return out
