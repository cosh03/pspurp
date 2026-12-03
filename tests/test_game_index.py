"""PSPURP's own itch.io game index: shards, deltas, sync rules, queries (fake server, no network)."""
from __future__ import annotations

import gzip
import json
import os

import pytest

from pspurp.core import game_index as gi, itch
from pspurp.core.itch import FeedFilters

URL = "https://index.test"
HEAD = "#v1\tid\tengine\tpath\ttitle\tauthor\tgenre\tprice\tplat\tcover\ttext\tcreated\tupdated\trpgm\tgone\textra"


def row(gid, engine, title, *, author="Ann", genre="Role Playing", price="$0.00", plat="wh", text="",
        created=0, updated=0, rpgm="", gone=0, path=None):
    path = path or f"dev{gid}/game-{gid}"
    return "\t".join(map(str, [gid, engine, path, title, author, genre, price, plat,
                               f"https://img.itch.zone/{gid}.png", text, created, updated, rpgm, gone, "x"]))


def tsv(*rows, head=HEAD):
    return (head + "\n" + "\n".join(rows) + "\n").encode()


class Server:
    """GET /manifest.json + /r2/<engine>-<etag>.gz (the R2 shards), /index/delta?since=N (the Worker), and the
    Worker's older /index/status + /index/<engine> (ETag, If-None-Match → 304)."""

    def __init__(self):
        self.day = 20000
        self.shards = {}          # engine → gzip bytes
        self.etags = {}
        self.delta = b""
        self.delta_status = 200
        self.calls = []
        self.offline = False
        self.complete = {}        # engine → bool (default: complete)
        self.version = 1
        self.manifest_status = 200
        self.missing = set()      # engines whose R2 object answers 404 (being published)

    def put(self, engine, body, etag):
        self.shards[engine], self.etags[engine] = body, etag

    def get(self, url, headers=None, params=None, follow_redirects=True):
        if self.offline:
            raise itch.ItchError(itch.OFFLINE_MSG)
        path = url[len(URL):]
        self.calls.append((path, dict(headers or {})))
        if path == "/manifest.json":
            body = {"version": self.version, "day": self.day, "built": 1,
                    "delta": f"{URL}/index/delta?since={self.day}",
                    "engines": {e: {"url": f"{URL}/r2/{e}-{self.etags[e].strip(chr(34))}.gz",
                                    "etag": self.etags[e].strip('"'), "count": 1,
                                    "complete": self.complete.get(e, True)} for e in self.shards}}
            return itch.Response(self.manifest_status, json.dumps(body).encode(), {}, url)
        if path.startswith("/r2/"):
            e = path[4:].rsplit("-", 1)[0]
            if e in self.missing or e not in self.shards or not path.endswith(self.etags[e].strip('"') + ".gz"):
                return itch.Response(404, b"", {}, url)
            return itch.Response(200, self.shards[e], {}, url)
        if path == "/index/status":
            body = {"version": self.version, "day": self.day, "backfill": {},
                    "engines": {e: {"count": 1, "etag": self.etags[e], "bytes": len(b),
                                     "complete": self.complete.get(e, True)} for e, b in self.shards.items()}}
            return itch.Response(200, json.dumps(body).encode(), {}, url)
        if path.startswith("/index/delta"):
            return itch.Response(self.delta_status, self.delta, {"x-index-day": str(self.day)}, url)
        e = path.rsplit("/", 1)[1]
        if e not in self.shards:
            return itch.Response(404, b"", {}, url)
        if (headers or {}).get("If-None-Match") == self.etags[e]:
            return itch.Response(304, b"", {"etag": self.etags[e]}, url)
        return itch.Response(200, self.shards[e], {"etag": self.etags[e], "x-index-day": str(self.day)}, url)

    def paths(self):
        return [p for p, _ in self.calls]


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("PSPURP_INDEX", raising=False)
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    srv, clock = Server(), Clock()
    # one shard in two gzip members (the server appends), plus Ren'Py (experimental source)
    srv.put("easyrpg", gzip.compress(tsv(row(1, "easyrpg", "Yume Trip", created=300, updated=900),
                                         row(2, "easyrpg", "Café Nocturne", author="Bob", price="$4.99",
                                             created=200, text="a dark dream"))) +
            gzip.compress(tsv(row(3, "easyrpg", "Moon Walk", plat="h", created=100, genre="Adventure"))), '"e1"')
    srv.put("rpg-maker", gzip.compress(tsv(row(10, "rpg-maker", "Old 2k", rpgm="2000", created=50),
                                           row(11, "rpg-maker", "Old 2k3", rpgm="2003"),
                                           row(12, "rpg-maker", "Shiny MV", rpgm="mv"),
                                           row(13, "rpg-maker", "Mystery Maker"))), '"r1"')
    srv.put("renpy", gzip.compress(tsv(row(20, "renpy", "A Novel"))), '"n1"')
    idx = gi.GameIndex(tmp_path / "idx", URL, clock, URL + "/manifest.json")
    return srv, clock, idx


def titles(games):
    return [g.title for g in games]


def test_parse_header_columns_unknown_and_missing():
    rows = gi.parse_tsv("#v1\tid\ttitle\tengine\tpath\tnew-thing\n5\tHi\tbitsy\ta/b\tzz\n\n#v1\tid\tengine\n0\tbitsy\n")
    assert len(rows) == 1 and rows[0].id == 5 and rows[0].key == "a/b" and rows[0].title == "Hi" and rows[0].engine == "bitsy"
    assert rows[0].price == "" and rows[0].created == 0 and not rows[0].gone
    multi = gzip.compress(b"#v1\tid\tengine\tpath\n1\tpico-8\ta/x\n") + gzip.compress(b"\ttic-80\ta/y\n")
    assert [(r.id, r.path) for r in gi.parse_tsv(gi.unpack(multi))] == [(1, "a/x"), (0, "a/y")]


def test_server_contract_rows_without_id_or_author_key_by_path():
    """The server's crawl reads itch's feeds: id and author are empty; rows are keyed by path."""
    head = "#v1\tid\tengine\tpath\ttitle\tauthor\tgenre\tprice\tplat\tcover\ttext\tcreated\tupdated\trpgm\tgone"
    text = (head + "\n\tpico-8\tzep/celeste\tCeleste\t\tPlatformer\t$0.00\th\t\tclimb\t5\t6\t\t0\n"
            "\tpico-8\tZep/Celeste/\tCeleste Classic\t\tPlatformer\t$0.00\th\t\tclimb\t5\t7\t\t0\n")
    rows = gi.parse_tsv(text)
    assert [r.key for r in rows] == ["zep/celeste", "zep/celeste"]
    idx = gi.GameIndex(None, URL)
    idx._swap({r.key: r for r in rows})
    g, = idx.query(["pico8"])
    assert g.title == "Celeste Classic" and g.game_id is None and g.author == "zep"
    assert g.url == "https://zep.itch.io/Celeste"


def test_engine_mapping_and_game_fields():
    r = gi.parse_tsv(tsv(row(7, "rpg-maker", "X", rpgm="2003", plat="wmlah", price="$1.50", created=86400,
                             updated=0, author="Zoë")).decode())[0]
    assert r.source_key == "rm2003" and r.url == "https://dev7.itch.io/game-7"
    g = r.game()
    assert g.engines == ["rm2003"] and g.game_id == 7 and g.from_index and g.author == "Zoë"
    assert g.platforms == ["windows", "osx", "linux", "android", "html"] and g.price_cents == 150
    assert g.created == "Fri, 02 Jan 1970 00:00:00 GMT" and g.updated == ""
    keys = {(e, v): gi.Row(1, e, "a/b", rpgm=v).source_key for e, v in
            [("rpg-maker", "2000"), ("rpg-maker", "mz"), ("rpg-maker", "vxace"), ("rpg-maker", ""),
             ("gb-studio", ""), ("adventure-game-studio", ""), ("renpy", ""), ("love2d", "")]}
    assert keys == {("rpg-maker", "2000"): "rm2000", ("rpg-maker", "mz"): "", ("rpg-maker", "vxace"): "",
                    ("rpg-maker", ""): "rpgmaker", ("gb-studio", ""): "gbstudio", ("adventure-game-studio", ""): "ags",
                    ("renpy", ""): "renpy", ("love2d", ""): "love2d"}
    assert "rpgmaker" in itch.SOURCES_BY_KEY and "rpgmaker" not in itch.DEFAULT_SOURCES
    assert all(k in itch.SOURCES_BY_KEY for k in gi.SERVED_SOURCES)


def test_manifest_sync_then_throttle_etags_and_persistence(env, tmp_path):
    srv, clock, idx = env
    res = idx.sync(srv)
    assert res.ok and res.available and set(res.downloaded) == {"easyrpg", "rpg-maker", "renpy"}
    assert sorted(srv.paths()) == ["/manifest.json", "/r2/easyrpg-e1.gz", "/r2/renpy-n1.gz", "/r2/rpg-maker-r1.gz"]
    assert idx.count == 7 and idx.day == 20000                     # MV game left out
    n = len(srv.calls)
    assert idx.sync(srv).ok and len(srv.calls) == n                # within 4 hours: no request
    clock.t += gi.SYNC_EVERY
    assert idx.sync(srv).ok and srv.paths()[n:] == ["/manifest.json"]   # same etags, delta not due: nothing else
    again = gi.GameIndex(tmp_path / "idx", URL, clock)             # next start: from disk
    assert again.load() and again.count == 7
    srv.put("easyrpg", gzip.compress(tsv(row(1, "easyrpg", "Yume Trip 2"))), '"e2"')   # a new object
    clock.t += gi.SYNC_EVERY
    n = len(srv.calls)
    assert idx.sync(srv).downloaded == ("easyrpg",)
    assert srv.paths()[n:] == ["/manifest.json", "/r2/easyrpg-e2.gz"]
    assert titles(idx.query(["easyrpg"])) == ["Yume Trip 2"]
    os.remove(tmp_path / "idx" / "rpg-maker.tsv.gz")               # a lost shard file comes again
    assert idx.sync(srv, force=True).downloaded == ("rpg-maker",)


def test_missing_object_is_retried_and_no_manifest_keeps_local_data(env):
    srv, clock, idx = env
    srv.missing = {"renpy"}                                        # still being published
    res = idx.sync(srv)
    assert not res.ok and res.available and set(res.downloaded) == {"easyrpg", "rpg-maker"}
    assert idx.state.get("version") is None                        # a format change would still be pending
    srv.missing = set()
    clock.t += gi.SYNC_EVERY
    assert idx.sync(srv).downloaded == ("renpy",)
    srv.manifest_status = 503
    clock.t += gi.SYNC_EVERY
    n = len(srv.calls)
    res = idx.sync(srv)
    assert not res.ok and res.available and srv.paths()[n:] == ["/manifest.json"] and idx.count == 7


def test_no_manifest_and_nothing_local_uses_the_worker_once(env):
    srv, clock, idx = env
    srv.manifest_status = 404
    res = idx.sync(srv)
    assert res.ok and set(res.downloaded) == {"easyrpg", "rpg-maker", "renpy"} and idx.count == 7
    assert srv.paths()[:2] == ["/manifest.json", "/index/status"] and "/index/easyrpg" in srv.paths()
    clock.t += gi.SYNC_EVERY                                       # local data now: never the old path again
    n = len(srv.calls)
    idx.sync(srv)
    assert srv.paths()[n:] == ["/manifest.json"]


def test_daily_delta_upserts_hides_gone_and_moves_engines(env, tmp_path):
    srv, clock, idx = env
    idx.sync(srv)
    srv.day += 1
    srv.delta = tsv(row(1, "easyrpg", "Yume Trip DX", created=300, updated=5000),
                    row(2, "easyrpg", "Café Nocturne", gone=1),
                    row(13, "easyrpg", "Mystery Maker"),          # was rpg-maker (unknown version)
                    row(99, "bitsy", "No shard here"))
    clock.t += gi.SYNC_EVERY
    n = len(srv.calls)
    idx.sync(srv)
    assert srv.paths()[n:] == ["/manifest.json"]                   # the first delta is due a day after the shards
    clock.t += gi.DELTA_EVERY
    n = len(srv.calls)
    res = idx.sync(srv)
    assert res.ok and res.downloaded == () and res.changed
    assert srv.paths()[n:] == ["/manifest.json", "/index/delta?since=19999"]
    assert titles(idx.query(["easyrpg"], order="updated")) == ["Yume Trip DX", "Moon Walk", "Mystery Maker"]
    assert titles(idx.query(["rpgmaker"])) == []
    again = gi.GameIndex(tmp_path / "idx", URL, clock)
    again.load()
    assert titles(again.query(["easyrpg"], order="title")) == ["Moon Walk", "Mystery Maker", "Yume Trip DX"]
    assert idx.day == 20001
    clock.t += gi.SYNC_EVERY                                       # once a day
    n = len(srv.calls)
    idx.sync(srv)
    assert srv.paths()[n:] == ["/manifest.json"]


def test_410_downloads_every_shard_from_the_manifest(env):
    srv, clock, idx = env
    idx.sync(srv)
    srv.shards["rpg-maker"] = gzip.compress(tsv(row(10, "rpg-maker", "Old 2k remake", rpgm="2000")))  # same etag
    srv.delta_status = 410
    clock.t += gi.DELTA_EVERY
    res = idx.sync(srv)
    assert res.ok and set(res.downloaded) == {"easyrpg", "rpg-maker", "renpy"}
    assert titles(idx.query(["rm2000", "rm2003", "rpgmaker"])) == ["Old 2k remake"]


def test_network_failure_keeps_old_data(env, tmp_path):
    srv, clock, idx = env
    srv.offline = True
    res = idx.sync(srv)
    assert not res.ok and not res.available and idx.summary() == "itch.io feeds (index unavailable)"
    srv.offline = False
    clock.t += gi.SYNC_EVERY
    assert idx.sync(srv).available
    srv.offline = True
    clock.t += gi.SYNC_EVERY
    res = idx.sync(srv)
    assert not res.ok and res.available and idx.count == 7
    srv.offline = False                                            # a broken shard is never stored
    srv.etags["easyrpg"] = '"e3"'
    srv.shards["easyrpg"] = b"\x1f\x8bnot gzip"
    srv.delta_status = 410
    clock.t += gi.SYNC_EVERY
    assert not idx.sync(srv).ok and idx.count == 7


def test_turned_off_never_calls(env, monkeypatch):
    srv, _clock, idx = env
    monkeypatch.setenv("PSPURP_INDEX", "off")
    assert not idx.sync(srv, force=True).available and srv.calls == []


def test_query_orders_filters_pages_and_search(env):
    srv, _clock, idx = env
    idx.sync(srv)
    assert titles(idx.query(["easyrpg"])) == ["Yume Trip", "Café Nocturne", "Moon Walk"]          # newest
    assert titles(idx.query(["easyrpg"], FeedFilters(sort="price"))) == ["Moon Walk", "Yume Trip", "Café Nocturne"]
    assert titles(idx.query(["easyrpg"], FeedFilters(price="store"))) == ["Café Nocturne"]
    assert titles(idx.query(["easyrpg"], FeedFilters(price="free", windows_only=True))) == ["Yume Trip"]
    assert titles(idx.query(["easyrpg"], FeedFilters(genre="adventure"))) == ["Moon Walk"]
    assert titles(idx.query(["easyrpg"], FeedFilters(genre="rpg"))) == ["Yume Trip", "Café Nocturne"]
    assert titles(idx.query(["rm2000", "rm2003", "rpgmaker"], FeedFilters(sort="title"))) == \
        ["Mystery Maker", "Old 2k", "Old 2k3"]
    assert idx.page("easyrpg", FeedFilters(sort="newest"), 2) == []
    assert idx.can_serve("easyrpg", FeedFilters(sort="newest"))
    assert idx.can_serve("easyrpg", FeedFilters())                          # Popular: the server's rank
    assert not idx.can_serve("easyrpg", FeedFilters(sort="top-rated"))      # itch's own orders stay feeds
    assert not idx.can_serve("easyrpg", FeedFilters(sort="newest", price="on-sale"))
    assert not idx.can_serve("gba", FeedFilters(sort="newest"))             # no gba shard here
    # search: accents and case ignored, every word, title matches before author / description ones
    assert titles(idx.search("cafe")) == ["Café Nocturne"]
    assert titles(idx.search("DREAM dark")) == ["Café Nocturne"]
    assert titles(idx.search("bob")) == ["Café Nocturne"]
    assert titles(idx.search("old")) == ["Old 2k", "Old 2k3"]
    assert idx.search("shiny") == [] and titles(idx.search("novel")) == ["A Novel"]   # MV: never offered
    srv.put("easyrpg", gzip.compress(tsv(row(4, "easyrpg", "Moon", created=1),
                                         row(5, "easyrpg", "Other", text="a moon story", created=9))), '"e9"')
    srv.delta_status = 410
    idx.sync(srv, force=True)
    assert titles(idx.query(["easyrpg"], text="moon")) == ["Moon", "Other"]
    many = gi.GameIndex(idx.root, URL)
    many._swap({f"u/g{i}": gi.Row(0, "bitsy", f"u/g{i}", title=f"G{i}", created=i) for i in range(1, 80)})
    assert [len(many.page("bitsy", FeedFilters(sort="newest"), p)) for p in (1, 2, 3)] == [36, 36, 7]


def test_gone_page_stops_an_index_download(tmp_path, monkeypatch):
    from test_itch import FakeHttp
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    http = FakeHttp()
    game = gi.Row(5, "bitsy", "dev/gone", title="Gone").game()
    client = itch.ItchClient("tok", http)
    with pytest.raises(itch.ItchError) as e:
        itch.prepare_download(client, game)
    assert str(e.value) == itch.GONE_MSG
    assert http.calls[0][1] == "https://dev.itch.io/gone/data.json"


def test_covers_search_falls_back_to_the_index(env, monkeypatch, tmp_path):
    from pspurp.core import covers
    srv, clock, _ = env
    idx = gi.default_index()
    idx.url, idx.clock = URL, clock
    idx.sync(srv)

    class Client:
        def search_games(self, q):
            return []

    assert titles(covers._search(Client(), None, "moon walk")) == ["Moon Walk"]


def test_only_complete_engines_serve_list_pages(env):
    srv, clock, idx = env
    srv.complete["rpg-maker"] = False                      # the server is still walking RPG Maker's lists
    idx.sync(srv)
    newest = FeedFilters(sort="newest")
    assert idx.can_serve("easyrpg", newest)
    assert not any(idx.can_serve(k, newest) for k in ("rm2000", "rm2003", "rpgmaker"))
    assert titles(idx.search("old")) == ["Old 2k", "Old 2k3"]     # the search uses what is there
    assert "still filling" in idx.summary(["easyrpg", "rm2003"]) and "filling" not in idx.summary(["easyrpg"])
    srv.complete["rpg-maker"] = True                       # finished: same data, the flag alone counts as news
    clock.t += gi.SYNC_EVERY
    res = idx.sync(srv)
    assert res.changed and res.downloaded == () and idx.can_serve("rm2003", newest)
    again = gi.GameIndex(idx.root, URL, clock)
    again.load()
    assert again.can_serve("rpgmaker", newest)


HEAD2 = ("#v2\tid\tengine\tpath\ttitle\tauthor\tgenre\tprice\tplat\tcover\ttext\tcreated\tupdated\trpgm\tgone"
         "\ttags\tshots\todd")


def row2(gid, engine, title, tags="", *, author="", shots="", odd="", created=0, text="", path=None):
    path = path or f"dev{gid or title}/g-{gid or title}".replace(" ", "")
    return "\t".join(map(str, [gid or "", engine, path, title, author, "Adventure", "$0.00", "wh", "", text,
                               created, 0, "", 0, tags, shots, odd]))


def test_v2_rows_fill_id_author_tags_shots_odd_and_old_rows_still_read():
    rows = gi.parse_tsv(tsv(row2(42, "adventure-game-studio", "Winter", "horror,pixel-art", author="Ann, Bo",
                                 shots=5, odd="tags:godot+unity web-only")).decode().replace(HEAD, HEAD2)
                        + "#v1\tid\tengine\tpath\n\tbitsy\ta/b\n")
    new, old = rows
    assert (new.id, new.author, new.tags, new.shots, new.odd) == (42, "Ann, Bo", ("horror", "pixel-art"), 5,
                                                                    "tags:godot+unity web-only")
    assert (old.tags, old.shots, old.odd) == ((), -1, "")
    g = new.game()
    assert g.game_id == 42 and g.author == "Ann, Bo" and g.index_tags == ["horror", "pixel-art"]
    assert g.odd == "tags:godot+unity web-only" and g.engines == ["ags"]
    assert gi.odd_notes(g.odd, "AGS") == ["itch lists this as made with AGS, but its tags say Godot and Unity.",
                                          "Only a browser version — PSPURP may not be able to use it."]
    assert gi.odd_notes("tags:rpgm-new", "RPG Maker") == [
        "itch lists this as made with RPG Maker, but its tags say a newer RPG Maker (MV/MZ)."]
    assert gi.odd_notes("") == []
    # a delta written back into a shard keeps the v2 columns
    again = gi.parse_tsv(gi._row_tsv([new]).decode())[0]
    assert again == new


def test_new_server_version_downloads_every_shard_once(env):
    srv, clock, idx = env
    idx.sync(srv)
    srv.version = 2                                         # same etags: the rows changed in bulk anyway
    srv.put("easyrpg", gzip.compress(tsv(row2(1, "easyrpg", "Yume Trip", "dream")).replace(HEAD.encode(),
                                                                                          HEAD2.encode())), '"e1"')
    clock.t += gi.SYNC_EVERY
    n = len(srv.calls)
    res = idx.sync(srv)
    assert set(res.downloaded) == {"easyrpg", "rpg-maker", "renpy"} and res.changed
    assert all("If-None-Match" not in h for p, h in srv.calls[n:] if p.startswith("/index/") and "status" not in p)
    assert idx.state["version"] == 2 and titles(idx.search("dream")) == ["Yume Trip"]
    clock.t += gi.SYNC_EVERY
    assert idx.sync(srv).downloaded == ()                    # once


def test_tags_count_filter_all_and_search(tmp_path):
    rows = gi.parse_tsv(tsv(row2(1, "bitsy", "Fog", "horror,short", created=3),
                            row2(2, "bitsy", "Sun", "cute,short", created=2),
                            row2(3, "bitsy", "Deep", "horror,pixel-art,short", created=1),
                            row2(4, "pico-8", "Zap", "horror")).decode().replace(HEAD, HEAD2))
    idx = gi.GameIndex(tmp_path, URL)
    idx._swap({r.key: r for r in rows})
    assert idx.tag_counts(["bitsy"]) == [("short", 3), ("horror", 2), ("cute", 1), ("pixel-art", 1)]
    assert idx.tag_counts(["bitsy"], FeedFilters(tags=("horror",))) == [("horror", 2), ("short", 2), ("pixel-art", 1)]
    assert titles(idx.query(["bitsy"], FeedFilters(sort="newest", tags=("horror", "short")))) == ["Fog", "Deep"]
    assert titles(idx.query(["bitsy"], FeedFilters(sort="newest", tags=("horror", "cute")))) == []
    idx.state = {"engines": {"bitsy": {"complete": True}}}
    assert idx.can_serve("bitsy", FeedFilters(sort="newest", tags=("horror",)))    # tags no longer force feeds
    assert titles(idx.search("pixel art")) == ["Deep"] and titles(idx.search("pixelart")) == ["Deep"]
    assert titles(idx.search("horror", 10)) == ["Fog", "Deep", "Zap"]


HEAD3 = HEAD2 + "\tpop"


def row3(path, engine, title, pop="", created=0, updated=0):
    return "\t".join(map(str, ["", engine, path, title, "", "", "$0.00", "w", "", "", created, updated, "", 0,
                               "", "", "", pop]))


def test_popular_order_from_ranks_and_retro_engines(tmp_path):
    rows = gi.parse_tsv("\n".join([HEAD3, row3("a/top", "gba", "Top", 3), row3("a/tag", "gba", "Tag only", 100004),
                                   row3("a/first", "gba", "First", 1), row3("a/new", "gba", "Unranked new", "", 1, 50),
                                   row3("a/old", "gba", "Unranked old", "", 1, 10), row3("b/n", "nes", "Nes", ""),
                                   row3("c/m", "nesmaker", "Maker", "")]))
    assert [r.pop for r in rows[:3]] == [3, 100004, 1] and rows[3].pop == 0
    assert gi.parse_tsv(gi._row_tsv(rows[:1]).decode())[0] == rows[0]
    assert [r.source_key for r in rows[-3:]] == ["gba", "nes", "nesmaker"]
    idx = gi.GameIndex(tmp_path, URL)
    idx._swap({r.key: r for r in rows})
    idx.state = {"engines": {"gba": {"complete": True}, "nes": {"complete": False}}}
    assert titles(idx.query(["gba"], FeedFilters())) == ["First", "Top", "Tag only", "Unranked new", "Unranked old"]
    assert idx.can_serve("gba", FeedFilters()) and not idx.can_serve("nes", FeedFilters())
    assert idx.feed_path("gba") == "tag-gba" and idx.feed_path("nesmaker") == "tag-nesmaker"
    assert idx.feed_path("rpg-maker") == "made-with-rpg-maker" and idx.feed_path("easyrpg") == "made-with-easyrpg"


def _feed(*items):
    out = ["<rss><channel>"]
    for slug, ts in items:
        date = __import__("email.utils").utils.formatdate(ts, usegmt=True)
        out.append(f"<item><title>{slug}</title><link>https://new.itch.io/{slug}</link><price>$0.00</price>"
                   f"<createDate>{date}</createDate><platforms><windows>yes</windows></platforms></item>")
    return ("".join(out) + "</channel></rss>").encode()


class Feeds:
    def __init__(self, pages):
        self.pages, self.calls, self.offline = pages, [], False

    def get(self, url, headers=None, params=None, follow_redirects=True):
        self.calls.append(url)
        if self.offline:
            raise itch.ItchError(itch.OFFLINE_MSG)
        body = self.pages.get(url)
        return itch.Response(200 if body is not None else 404, body or b"", {}, url)


def test_catch_up_reads_newest_until_a_known_game(env, monkeypatch):
    srv, clock, idx = env
    idx.sync(srv)                                                  # easyrpg newest created: 300
    clock.t = 1_000_000.0 + 10
    base = "https://itch.io/games/newest/made-with-easyrpg.xml"
    full = _feed(*[(f"g{i}", 2000 - i) for i in range(36)])        # a full page of new games, then page 2 …
    monkeypatch.setattr(gi.itch, "FEED_GAP", 0)
    feeds = Feeds({base: full, base + "?page=2": _feed(("brand", 1000), ("old", 250), ("older", 200))})
    assert idx.catch_up(feeds, ["easyrpg"], sleep=lambda s: None) == 37
    assert feeds.calls == [base, base + "?page=2"]                 # … stops at the first game the index has
    got = idx.query(["easyrpg"], FeedFilters(sort="newest"))
    assert got[0].title == "g0" and got[0].url == "https://new.itch.io/g0" and "old" not in titles(got)
    assert idx.rows["new/g0"].provisional
    n = len(feeds.calls)
    assert idx.catch_up(feeds, ["easyrpg"]) == 0 and len(feeds.calls) == n     # at most hourly
    again = gi.GameIndex(idx.root, URL, clock, idx.manifest)       # kept on disk, below the shards
    again.load()
    assert again.rows["new/g0"].provisional and again.count == idx.count
    # a shard that brings the game replaces the provisional row
    srv.put("easyrpg", gzip.compress(tsv(row(1, "easyrpg", "G zero for real", path="new/g0"))), '"e2"')
    clock.t += gi.SYNC_EVERY
    idx.sync(srv)
    assert not idx.rows["new/g0"].provisional and idx.rows["new/g0"].title == "G zero for real"
    # errors end the turn quietly; another engine isn't asked before its hour either
    clock.t += gi.CATCH_UP_EVERY
    feeds.offline = True
    assert idx.catch_up(feeds, ["easyrpg", "rpg-maker"], sleep=lambda s: None) == 0
    assert [u for u in feeds.calls[n:]] == ["https://itch.io/games/newest/made-with-easyrpg.xml",
                                            "https://itch.io/games/newest/made-with-rpg-maker.xml"]
    assert not any("/search" in u or "/embed" in u for u in feeds.calls)


def test_catch_up_skips_when_the_index_is_fresh(env):
    srv, clock, idx = env
    srv.put("easyrpg", gzip.compress(tsv(row(1, "easyrpg", "Fresh", created=int(clock.t) - 60))), '"e5"')
    idx.sync(srv)
    idx.state["built"] = clock.t - 60
    feeds = Feeds({})
    assert idx.catch_up(feeds, ["easyrpg"]) == 0 and feeds.calls == []
