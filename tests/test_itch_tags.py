"""Engine sources also read their itch tag lists; pages are merged without duplicates (no network)."""
from pspurp.core import itch
from pspurp.core.discover_merge import MergedFeed


def rss(*games) -> bytes:
    items = "".join(
        f"<item><title>{t}</title><link>https://dev.itch.io/{t.lower()}</link><game_id>{gid}</game_id>"
        f"<plainTitle>{t}</plainTitle><platforms><windows>yes</windows></platforms></item>"
        for gid, t in games)
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{items}</channel></rss>'.encode()


class Http:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, headers=None, params=None, follow_redirects=True):
        self.calls.append(url)
        status, body = self.routes.get(url, (404, b""))
        return itch.Response(status, body, {}, url)


def test_love_source_reads_tag_lists():
    love = itch.SOURCES_BY_KEY["love2d"]
    assert love.paths == ("made-with-love2d", "tag-love2d", "tag-love-2d")
    assert love.url(1, True) == "https://itch.io/games/made-with-love2d.xml"   # primary stays the cache key
    assert love.urls(2, True)[1] == "https://itch.io/games/tag-love2d.xml?page=2"
    for key in ("easyrpg", "gbstudio", "pico8", "tic80", "bitsy", "nes"):
        assert itch.SOURCES_BY_KEY[key].extra


def test_fetch_merges_made_with_and_tag_pages():
    love = itch.SOURCES_BY_KEY["love2d"]
    u_made, u_tag, u_tag2 = love.urls(1, True)
    http = Http({u_made: (200, rss((1, "A"), (2, "B"), (3, "C"))),
                 u_tag: (200, rss((2, "B"), (9, "MushRooms"), (4, "D"))),
                 # tag-love-2d answers 404 → skipped, not an error
                 })
    gaps = []
    games = itch.fetch_feed(love, 1, True, http, sleep=gaps.append)
    assert [g.title for g in games] == ["A", "B", "MushRooms", "C", "D"]   # interleaved, duplicate B once
    assert http.calls == [u_made, u_tag, u_tag2]                            # one request per list, in order
    assert gaps == [itch.FEED_GAP, itch.FEED_GAP]                           # paced between requests


def test_primary_failure_is_still_an_error():
    love = itch.SOURCES_BY_KEY["love2d"]
    http = Http({love.urls(1, True)[1]: (200, rss((9, "MushRooms")))})
    try:
        itch.fetch_feed(love, 1, True, http, sleep=lambda s: None)
    except itch.ItchError:
        pass
    else:
        raise AssertionError("made-with list failing must fail the source")


def test_merged_source_feeds_discover_merge_and_full_page_rule():
    # a full tag page keeps the merged source going even when the made-with list has ended
    tag_page = [(100 + i, f"T{i}") for i in range(itch.PAGE_SIZE)]
    made = [(1, "A"), (100, "T0")]
    merged = itch.merge_feed_pages([itch.parse_feed(rss(*made)), itch.parse_feed(rss(*tag_page))])
    assert len(merged) == itch.PAGE_SIZE + 1
    assert [g.title for g in merged[:3]] == ["A", "T0", "T1"]
    feed = MergedFeed([itch.SOURCES_BY_KEY["love2d"]])
    feed.add_page("love2d", merged)
    assert not feed.engines["love2d"].exhausted
    batch = feed.take_batch()
    assert [g.title for g in batch[:2]] == ["A", "T0"] and len({g.url for g in batch}) == len(batch)


def test_godot_source_reads_made_with_and_tag_lists():
    gd = itch.SOURCES_BY_KEY["godot"]
    assert gd.paths == ("made-with-godot", "tag-godot") and gd.system == "godot"
    assert gd.url(1, True) == "https://itch.io/games/made-with-godot.xml"
    assert gd.key in itch.DEFAULT_SOURCES            # always on (experimental label), not opt-in
    assert itch.guess_system([], ["godot-engine"]) == "godot" and itch.guess_system([], ["Godot 4"]) == "godot"
