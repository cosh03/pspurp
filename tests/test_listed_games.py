"""Discover's "In my lists": which games of the lists show, from the index, the feeds or the list alone."""
import pytest

from pspurp.core import game_index
from pspurp.core.game_index import Row
from pspurp.core.itch import FeedFilters, ItchGame
from pspurp.core.listed_games import listed_games, page_key
from pspurp.core.lists import GameRef


@pytest.fixture
def index(tmp_path):
    idx = game_index.GameIndex(tmp_path / "idx")
    rows = [Row(7, "love2d", "Dev/Alpha", title="Alpha", price="$0.00", plat="w", tags=("horror",), pop=2, created=50),
            Row(8, "bitsy", "dev/beta", title="Beta", price="$3.00", plat="w", pop=1, created=10),
            Row(9, "love2d", "dev/gone", title="Gone", gone=True)]
    idx._swap({r.key: r for r in rows})
    return idx


def r(slug, **kw):
    return GameRef(itch_url=f"https://dev.itch.io/{slug}" if slug else "", title=slug or "x", **kw)


ALL = ("love2d", "bitsy", "pico8")


def slugs(found):
    return [page_key(g.url).split("/")[-1] for g in found[0]], found[1]


def test_found_in_the_index_or_known_from_the_list_alone(index):
    refs = [r("unknown", cover_url="c.png"), r("alpha"), r("beta"), r("alpha"), r("gone"), r("", library_id="g1"),
            r("", itch_game_id=8)]
    games, left_out = listed_games(index, refs, ALL)
    assert slugs((games, left_out)) == (["beta", "alpha", "gone", "unknown"], 0)   # popular first, each game once
    by = {g.title: g for g in games}
    assert by["Alpha"].platforms == ["windows"] and not by["Alpha"].sparse
    assert by["unknown"].sparse and by["unknown"].price_label == "" and by["unknown"].cover_url == "c.png"
    assert by["Beta"].price_label == "$3.00"


@pytest.mark.parametrize("engines, filters, want", [
    (ALL, FeedFilters(price="free"), (["alpha"], 2)),            # an unknown price is no match
    (ALL, FeedFilters(price="store"), (["beta"], 2)),
    (ALL, FeedFilters(tags=("horror",)), (["alpha"], 2)),
    (ALL, FeedFilters(price="on-sale"), ([], 3)),
    (ALL, FeedFilters(sort="title"), (["alpha", "beta", "unknown"], 0)),
    (ALL, FeedFilters(sort="newest"), (["alpha", "beta", "unknown"], 0)),
    (("bitsy",), FeedFilters(), (["beta", "unknown"], 1)),       # an unknown engine can't be unticked
])
def test_engines_and_filters(index, engines, filters, want):
    assert slugs(listed_games(index, [r("unknown"), r("alpha"), r("beta")], engines, filters)) == want


def test_games_from_the_feeds(index):
    sale = ItchGame(url="https://dev.itch.io/sale", title="Sale", price_text="$1.00", discount_percent=50, engines=["pico8"])
    loaded = {page_key(sale.url): sale}
    refs = [r("sale"), r("alpha")]
    assert listed_games(index, refs, ALL, FeedFilters(price="on-sale"), loaded)[0] == [sale]
    assert listed_games(index, refs, ("love2d",), None, loaded)[1] == 1
    # itch.io itself put it in this list: no second guess
    assert sale in listed_games(index, refs, ALL, FeedFilters(genre="rpg"), loaded, {page_key(sale.url)})[0]
