"""Several itch.io feeds (one per engine) merged into one list for the Discover page.

Pure bookkeeping, no network and no Qt: the page fetches one feed page per engine and hands each page to
``MergedFeed.add_page``; once every engine of the round has answered, ``take_batch`` gives the new games,
de-duplicated and sorted. Batches are appended below what is already shown, never reshuffled into it.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from typing import Optional, Sequence

from .itch import PAGE_SIZE, FeedFilters, FeedSource, ItchGame

DATE_ORDERS = {"newest": "created", "updated": "updated"}
LOCAL_ORDERS = ("updated", "price", "title")


def game_key(g: ItchGame) -> str:
    """One game, whichever list it came from: its itch id when known, else its page URL."""
    if g.game_id is not None:
        return f"id:{g.game_id}"
    return "url:" + (g.url or "").strip().rstrip("/").lower()


def _timestamp(text: str) -> float:
    try:
        return parsedate_to_datetime(text).timestamp() if text else 0.0
    except (TypeError, ValueError, IndexError, OverflowError):
        return 0.0


def date_of(g: ItchGame, which: str) -> float:
    """Seconds since 1970 of the game's created (``createDate``/``pubDate``) or updated date; 0 when unknown.
    A game itch never marked as updated counts as updated when it was created."""
    if which == "updated":
        return _timestamp(g.updated) or _timestamp(g.created or g.published)
    return _timestamp(g.created or g.published)


@dataclass
class EngineState:
    source: FeedSource
    page: int = 0            # feed pages fetched so far
    fetched: int = 0         # items those pages held (duplicates included: they still took a place in the feed)
    seen: set = field(default_factory=set)
    exhausted: bool = False  # the feed ended: a short page, or a page with nothing new
    error: str = ""


@dataclass
class _Entry:
    game: ItchGame
    rank: float      # normalised position in its own feed (0 = top)
    engine: int      # index of the engine in the selection (round-robin tie-break)
    pos: int         # absolute position in that engine's feed


class MergedFeed:
    """The merged list for one engine selection + one set of filters."""

    def __init__(self, sources: Sequence[FeedSource], filters: Optional[FeedFilters] = None) -> None:
        self.sources = list(sources)
        self.filters = filters or FeedFilters()
        self.engines: dict[str, EngineState] = {s.key: EngineState(s) for s in self.sources}
        self.shown: dict[str, ItchGame] = {}       # game_key → game, for every game already handed out
        self._batch: dict[str, _Entry] = {}         # game_key → entry, for the round in progress

    # --- what to fetch ----------------------------------------------------------
    def due(self) -> list[FeedSource]:
        """Engines whose next page should be fetched: the last page was full and nothing failed."""
        return [e.source for e in self.engines.values() if not e.exhausted and not e.error]

    def failed(self) -> list[EngineState]:
        return [e for e in self.engines.values() if e.error]

    @property
    def exhausted(self) -> bool:
        """Every engine's feed ended (a failed engine can still be retried, so it isn't)."""
        return all(e.exhausted for e in self.engines.values())

    def next_page(self, key: str) -> int:
        return self.engines[key].page + 1

    def clear_errors(self) -> None:
        for e in self.engines.values():
            e.error = ""

    # --- answers ----------------------------------------------------------------
    def fail(self, key: str, message: str) -> None:
        self.engines[key].error = message or "itch.io didn't answer."

    def add_page(self, key: str, games: Sequence[ItchGame]) -> None:
        """Record one feed page of engine ``key``. Its games join the round's batch (see ``take_batch``)."""
        e = self.engines[key]
        e.page += 1
        e.error = ""
        start = e.fetched
        e.fetched += len(games)
        fresh = 0
        idx = list(self.engines).index(key)
        for i, g in enumerate(games):
            k = game_key(g)
            if k not in e.seen:
                e.seen.add(k)
                fresh += 1
            pos = start + i
            # Popular / Top rated / Top sellers: the feeds carry no score, only an order. A game's rank is its
            # position in its own feed divided by how many items that feed has given so far, so the top of a
            # 5-game feed spreads across the top of a 36-game one instead of all 36 coming first. Equal ranks
            # fall back to the engines' order (round-robin), then the feed position: no engine floods the top.
            rank = pos / e.fetched if e.fetched else 0.0
            if k in self.shown:   # already in the list: it just gains this engine's label
                _add_engine(self.shown[k], key)
                continue
            have = self._batch.get(k)
            if have is not None:
                _add_engine(have.game, key)
                if (rank, idx, pos) < (have.rank, have.engine, have.pos):
                    have.rank, have.engine, have.pos = rank, idx, pos
                continue
            g = replace(g, engines=[key])   # a copy: cached feed pages are shared by other engine selections
            self._batch[k] = _Entry(g, rank, idx, pos)
        if len(games) < PAGE_SIZE or not fresh:
            e.exhausted = True

    def take_batch(self) -> list[ItchGame]:
        """The games new in this round, sorted by the list's order; they count as shown from now on."""
        entries = sorted(self._batch.values(), key=self._sort_key)
        self._batch = {}
        out = [x.game for x in entries]
        for g in out:
            self.shown[game_key(g)] = g
        return out

    @property
    def pending(self) -> int:
        return len(self._batch)

    def _sort_key(self, x: _Entry) -> tuple:
        tie = (x.rank, x.engine, x.pos)
        order = self.filters.sort
        if order in DATE_ORDERS:     # newest / recently updated first; undated games last
            return (-date_of(x.game, DATE_ORDERS[order]),) + tie
        if order == "price":
            return (x.game.price_cents,) + tie
        if order == "title":
            return ((x.game.title or "").casefold(),) + tie
        return tie                    # popular, top rated, top sellers: interleaved by normalised rank


def _add_engine(g: ItchGame, key: str) -> None:
    if key not in g.engines:
        g.engines.append(key)
