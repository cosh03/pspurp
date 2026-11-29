"""The merged multi-engine Discover list: de-duplication, cross-engine ordering, paging per engine. No network."""
from rpg_pocket.core import itch
from rpg_pocket.core.discover_merge import MergedFeed, date_of, game_key
from rpg_pocket.core.itch import FeedFilters, ItchGame

A, B, C = (itch.SOURCES_BY_KEY[k] for k in ("pico8", "bitsy", "gba"))


def g(slug: str, day: int = 1, updated: int = 0, price: str = "$0.00", title: str = "") -> ItchGame:
    return ItchGame(url=f"https://dev.itch.io/{slug}", title=title or slug, price_text=price,
                    created=f"Mon, {day:02d} Jun 2026 10:00:00 GMT",
                    updated=f"Mon, {updated:02d} Jul 2026 10:00:00 GMT" if updated else "")


def page(prefix: str, n: int, start: int = 0) -> list:
    return [g(f"{prefix}{i}") for i in range(start, start + n)]


def merged(sort: str = "") -> MergedFeed:
    return MergedFeed([A, B, C], FeedFilters(sort=sort))


def test_popular_interleaves_by_normalised_rank_and_dedupes():
    m = merged()
    shared = g("shared")
    m.add_page("pico8", [g("a0"), g("a1"), shared, g("a3")])
    m.add_page("bitsy", [g("b0"), g("SHARED/".lower())])   # same game (URL case / trailing slash)
    m.add_page("gba", [g("c0")])
    out = m.take_batch()
    # each engine's first game first (round-robin by engine order), then by position / items fetched
    assert [x.title for x in out][:3] == ["a0", "b0", "c0"]
    assert [x.title for x in out].count("shared") == 1 and len(out) == 6
    s = next(x for x in out if x.title == "shared")
    assert s.engines == ["pico8", "bitsy"]
    # bitsy had it at 1/2 = 0.5, pico8 at 2/4 = 0.5: equal rank → pico8 (earlier engine) wins the tie
    ranks = [x.title for x in out]
    assert ranks.index("a1") < ranks.index("shared") < ranks.index("a3")
    # a short feed spreads over the long one instead of all of the long one coming first
    m2 = MergedFeed([A, B])
    m2.add_page("pico8", page("a", 36))
    m2.add_page("bitsy", page("b", 4))
    titles = [x.title for x in m2.take_batch()]
    assert titles.index("b3") < titles.index("a30") and titles.index("b1") < titles.index("a12")


def test_the_cached_page_is_not_changed_by_labelling():
    original = page("a", 2)
    m = merged()
    m.add_page("pico8", original)
    m.add_page("bitsy", original)
    out = m.take_batch()
    assert all(x.engines == ["pico8", "bitsy"] for x in out)
    assert all(x.engines == [] for x in original)


def test_date_price_and_title_orders():
    games = {"pico8": [g("old", day=1, updated=20), g("mid", day=10, price="$3.00", title="beta")],
             "bitsy": [g("new", day=20, price="$1.00", title="Alpha"), g("nodate", title="zed")]}
    games["bitsy"][1].created = ""

    def run(sort):
        m = merged(sort)
        for k, v in games.items():
            m.add_page(k, v)
        return [x.slug for x in m.take_batch()]

    assert run("newest") == ["new", "mid", "old", "nodate"]          # undated last
    assert run("updated") == ["old", "new", "mid", "nodate"]          # updateDate, else created
    assert run("price") == ["old", "nodate", "new", "mid"]            # free first, ties by rank
    assert run("title") == ["new", "mid", "old", "nodate"]            # Alpha, beta, old, zed (case-blind)
    assert date_of(g("x", day=3), "updated") == date_of(g("x", day=3), "created") > 0


def test_paging_per_engine_stops_where_a_feed_ends():
    m = merged()
    m.add_page("pico8", page("a", 36))
    m.add_page("bitsy", page("b", 5))          # short page: bitsy's feed ended
    m.add_page("gba", page("c", 36))
    first = m.take_batch()
    assert len(first) == 77 and [s.key for s in m.due()] == ["pico8", "gba"]
    assert m.next_page("pico8") == 2 and not m.exhausted
    # round 2: pico8's page 2 repeats a game gba listed in round 1; it stays where it is, gaining the label
    p2 = page("a", 35, start=36) + [g("c3")]
    m.add_page("pico8", p2)
    m.add_page("gba", page("c", 10, start=36))    # gba ends now
    second = m.take_batch()
    assert len(second) == 45 and not {game_key(x) for x in second} & {game_key(x) for x in first}
    assert next(x for x in first if x.slug == "c3").engines == ["gba", "pico8"]
    assert [s.key for s in m.due()] == ["pico8"]
    # a page with nothing new ends that feed too; then every feed is done
    m.add_page("pico8", page("a", 36))
    assert m.take_batch() == [] and m.due() == [] and m.exhausted


def test_a_failed_engine_waits_for_retry():
    m = merged()
    m.add_page("pico8", page("a", 36))
    m.fail("bitsy", "itch.io is down")
    m.add_page("gba", page("c", 3))
    assert len(m.take_batch()) == 39
    assert [e.source.key for e in m.failed()] == ["bitsy"] and [s.key for s in m.due()] == ["pico8"]
    assert not m.exhausted
    m.clear_errors()
    assert [s.key for s in m.due()] == ["pico8", "bitsy"] and m.next_page("bitsy") == 1


def test_local_orders_fetch_the_popular_feed():
    easy = itch.SOURCES[0]
    for order in ("updated", "price", "title"):
        assert easy.url(1, filters=FeedFilters(sort=order)) == "https://itch.io/games/made-with-easyrpg.xml"
        assert FeedFilters.from_dict({"sort": order}).sort == order
    assert [k for k, _ in itch.ORDERS] == ["", "newest", "updated", "top-rated", "top-sellers", "price", "title"]


def test_feed_items_carry_create_and_update_dates():
    from pathlib import Path
    data = (Path(__file__).parent / "fixtures" / "itch_easyrpg_windows.xml").read_bytes()
    games = itch.parse_feed(data)
    assert games[0].created == "Fri, 04 Jul 2025 03:08:30 GMT" and games[0].updated == "Sat, 01 Aug 2026 16:29:55 GMT"
