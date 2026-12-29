"""The games of the player's lists as Discover shows them ("In my lists"): found by their itch.io page in PSPURP's
game index or in what was loaded so far, else built from what the list itself knows. No Qt, no network."""
from __future__ import annotations

from dataclasses import replace
from typing import Iterable, Mapping, Optional

from . import compat_cache, game_index
from .itch import FeedFilters, ItchGame
from .lists import GameRef


def page_key(url: str) -> str:
    """One key per itch.io page, however its address is written ("user/slug")."""
    return compat_cache.itch_path(url) or (url or "").strip().rstrip("/").lower()


def from_ref(ref: GameRef) -> ItchGame:
    """A game known only from a list: its price, platforms and engine are not known (``sparse``)."""
    return ItchGame(url=ref.itch_url, title=ref.title or ref.itch_url, cover_url=ref.cover_url,
                    game_id=ref.itch_game_id or None, sparse=True)


def _fits(index: game_index.GameIndex, row: Optional[game_index.Row], g: ItchGame, engines: frozenset,
          f: FeedFilters) -> bool:
    if f.price == "on-sale":     # only itch's own feeds say so
        if not g.discount_percent:
            return False
        f = replace(f, price="")
    if row is not None:
        return index.keeps(row, engines | {""}, f)   # "" = an engine Discover has no list for: nothing to untick
    if g.engines and not engines.intersection(g.engines):
        return False
    if f.genre or (g.sparse and (f.price or f.tags or f.windows_only)):
        return False             # not known, so it can't be said to match
    if f.windows_only and not g.has_windows:
        return False
    if f.price and g.is_free != (f.price == "free"):
        return False
    return all(t in g.index_tags for t in f.tags)


def listed_games(index: game_index.GameIndex, refs: Iterable[GameRef], engines: Iterable[str],
                 filters: Optional[FeedFilters] = None, loaded: Optional[Mapping[str, ItchGame]] = None,
                 passed: Iterable[str] = ()) -> tuple[list[ItchGame], int]:
    """(games, how many more the engines and filters leave out) for the games of one or more lists, each once, in
    the filters' order. ``loaded``: :func:`page_key` → game from the feeds read so far; ``passed``: keys of the ones
    itch.io itself listed for these engines and filters. Games without an itch.io page are skipped."""
    f, sel = filters or FeedFilters(), frozenset(engines)
    loaded, passed = loaded or {}, frozenset(passed)
    found, seen, left_out = [], set(), 0
    for ref in refs:
        row = index.row(ref.itch_url, ref.itch_game_id)
        url = ref.itch_url or (row.url if row is not None else "")
        key = page_key(url)
        if not key or key in seen:
            continue
        seen.add(key)
        g = loaded.get(key) or (row.game() if row is not None else from_ref(ref))
        if key in passed or _fits(index, row, g, sel, f):
            found.append((row or game_index.row_of(g), g))
        else:
            left_out += 1
    order = game_index.GameIndex.order_key(f.sort)
    found.sort(key=lambda x: order(x[0]))
    return [g for _, g in found], left_out
