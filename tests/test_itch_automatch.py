"""Automatic itch.io matching of games added by hand, and the liked shared lists cache (fake itch / community)."""
from __future__ import annotations

import io
import json

import pytest
from PIL import Image

from pspurp.core import community, itch, itch_automatch as am, liked_lists
from pspurp.core.library import GameRecord, Library


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def _png(color):
    b = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(b, "PNG")
    return b.getvalue()


class Http:
    def __init__(self, routes, offline=False):
        self.routes, self.calls, self.offline = routes, [], offline

    def get(self, url, headers=None, params=None, follow_redirects=True):
        if self.offline:
            raise itch.ItchError(itch.OFFLINE_MSG)
        self.calls.append(url)
        r = self.routes.get(url.split("?")[0])
        if r is None:
            return itch.Response(404, b"{}", {}, url)
        status, body = r
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        return itch.Response(status, body, {}, url)


class Client:
    """Fake ItchClient: search goes through the (throttled) http so offline shows up."""
    def __init__(self, http, results):
        self.http, self.results = http, results

    def search_games(self, q):
        self.http.get("https://api.itch.io/search/games")
        return list(self.results.get(q, []))

    def uploads(self, gid):
        return []


def _lib(tmp_path):
    lib = Library(tmp_path / "lib")
    for gid, title, src in (("aaaaaaaaaaaa", "Moon Trip", ""), ("bbbbbbbbbbbb", "Hand Cover", "/abs/pic.png"),
                            ("cccccccccccc", "Nobody Knows", "")):
        rec = GameRecord(id=gid, title=title, folder=gid[:8].upper(), launcher_folder="", system="love",
                         icon_source=src)
        lib._games[gid] = rec
        lib.game_dir(gid).mkdir(parents=True)
        Image.new("RGB", (144, 80), (1, 2, 3)).save(lib.icon0_path(gid))
        Image.new("RGB", (480, 272), (1, 2, 3)).save(lib.pic1_path(gid))
    lib.save()
    return lib


ROUTES = {
    "https://c.itch.io/moon-trip/data.json": (200, {"id": 4, "tags": ["love2d"], "cover_image": "https://img/c.png"}),
    "https://d.itch.io/hand-cover/data.json": (200, {"id": 5, "tags": ["love2d"], "cover_image": "https://img/d.png"}),
    "https://img/c.png": (200, _png((200, 30, 30))),
    "https://img/d.png": (200, _png((30, 200, 30))),
}
RESULTS = {"Moon Trip": [itch.ItchGame(url="https://c.itch.io/moon-trip", title="Moon Trip", game_id=4)],
           "Hand Cover": [itch.ItchGame(url="https://d.itch.io/hand-cover", title="Hand Cover", game_id=5)],
           "Nobody Knows": [itch.ItchGame(url="https://e.itch.io/nobody-knows-2", title="Nobody Knows 2")]}


def _run(lib, http, sleeps=None):
    th = am.ThrottledHttp(http, 3.0, sleep=(sleeps.append if sleeps is not None else lambda s: None))
    return am.find_matches(lib, am.candidates(lib), Client(th, RESULTS), th)


def test_auto_match_links_sure_games_keeps_hand_covers_and_undoes(tmp_path, home):
    lib = _lib(tmp_path)
    sleeps = []
    found = _run(lib, Http(ROUTES), sleeps)
    assert sum(sleeps) > 0                                    # throttled between itch requests
    linked = am.apply_matches(lib, found)
    assert sorted(linked) == ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]
    moon, hand, nobody = (lib.get(g) for g in ("aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"))
    assert moon.itch_url == "https://c.itch.io/moon-trip" and moon.itch_game_id == 4
    assert moon.icon_source.endswith("cover.png")             # automatic cover -> itch cover
    assert Image.open(lib.icon0_path(moon.id)).convert("RGB").getpixel((72, 40)) == (200, 30, 30)
    assert hand.itch_url and hand.icon_source == "/abs/pic.png"   # cover chosen by hand stays
    assert not nobody.itch_url and nobody.itch_auto == {"tried": "Nobody Knows", "v": am.MATCH_VERSION}   # unsure: left alone
    assert am.candidates(lib) == []                           # tried: not again ...
    nobody.title = "Nobody Knows Two"
    assert [c.id for c in am.candidates(lib)] == [nobody.id]  # ... unless renamed
    assert [r.id for r in am.auto_linked(lib)][0] in linked
    am.undo(lib, moon.id)
    assert moon.itch_url == "" and moon.itch_game_id == 0 and moon.icon_source == ""
    assert "Linked to itch.io" not in moon.notes
    assert Image.open(lib.icon0_path(moon.id)).convert("RGB").getpixel((72, 40)) == (1, 2, 3)
    assert moon.itch_auto.get("off") and moon.id not in [c.id for c in am.candidates(lib)]
    am.keep(lib, hand.id)
    assert am.auto_linked(lib) == [] and hand.itch_url
    # saved: survives a reload
    assert Library(tmp_path / "lib").get(moon.id).itch_auto.get("off")


def test_auto_match_offline_marks_nothing(tmp_path, home):
    lib = _lib(tmp_path)
    found = _run(lib, Http(ROUTES, offline=True))
    assert found == []
    am.apply_matches(lib, found)
    assert len(am.candidates(lib)) == 3


class FakeCommunity:
    def __init__(self, items):
        self.items = items

    def liked_lists(self):
        return [community.SharedList.from_json(x) for x in self.items]


def test_liked_lists_cache(tmp_path, home):
    item = {"id": "a" * 16, "name": "Cozy", "description": "d", "game_count": 1, "updated": 5,
            "owner": {"username": "alice", "display_name": "Alice"}, "covers": ["https://img/x.png"],
            "games": [{"itch_url": "https://x.itch.io/g", "title": "G", "itch_game_id": 3}]}
    ll = liked_lists.LikedLists()
    assert not ll.fetched and ll.items == []
    assert ll.replace(liked_lists.fetch(FakeCommunity([item])))
    again = liked_lists.LikedLists()                           # offline: read back from disk
    assert again.fetched and again.items[0].author == "Alice" and again.items[0].games[0].title == "G"
    gl = again.get("shared:" + "a" * 16).as_game_list()
    assert gl.id == "shared:" + "a" * 16 and gl.games[0].itch_url == "https://x.itch.io/g"
    assert not again.replace(liked_lists.fetch(FakeCommunity([item])))
    assert again.remove("a" * 16) and liked_lists.LikedLists().items == []


def test_community_liked_lists_endpoint():
    seen = []

    def transport(method, url, headers, data):
        seen.append((method, url))
        return 200, json.dumps({"items": [{"id": "b" * 16, "name": "N", "liked_at": 9, "owner": {}}]}).encode()
    c = community.CommunityClient("tok", transport, base_url="https://x")
    out = c.liked_lists()
    assert seen == [("GET", "https://x/lists/liked")] and out[0].liked_at == 9


def test_engine_from_made_with_row_when_tags_and_files_are_silent():
    from pspurp.core import covers
    rec = GameRecord(id="x", title="If on a winter's night, four travelers", folder="X", launcher_folder="",
                     system="ags", source="folder: x")
    g = itch.ItchGame(url="https://l.itch.io/winter", title="If On A Winter's Night, Four Travelers", game_id=9)
    page = b'<tr><td>Made with</td><td><a href="https://itch.io/games/made-with-adventure-game-studio">AGS</a></td></tr>'
    http = Http({"https://l.itch.io/winter/data.json": (200, {"id": 9, "tags": ["adventure"]}),
                 "https://l.itch.io/winter": (200, page)})
    m = covers.find_itch_match(rec, Client(http, {rec.title: [g]}), http)
    assert m is not None and m[0].url == "https://l.itch.io/winter"
    http.routes["https://l.itch.io/winter"] = (200, page.replace(b"adventure-game-studio", b"unity"))
    assert covers.find_itch_match(rec, Client(http, {rec.title: [g]}), http) is None


def test_index_finds_what_the_api_search_misses_and_love_by_made_with(home):
    """Spectral Slash: itch's API search returns nothing; PSPURP's game index has it. Its uploads are HTML5 +
    Windows (no .love), so the "Made with LÖVE" row decides the engine."""
    from pspurp.core import covers, game_index
    rec = GameRecord(id="x", title="Spectral Slash", folder="X", launcher_folder="", system="love",
                     source="PSP memory stick")
    idx = game_index.default_index()
    rows = [game_index.Row(0, "love2d", "abhimonk/spectral-slash", title="spectral slash"),
            game_index.Row(0, "love2d", "x/spectral", title="Spectral")]
    idx._swap({r.key: r for r in rows})
    page = b'<td>Made with</td><td><a href="https://itch.io/games/made-with-love2d">L\xc3\x96VE</a></td>'
    http = Http({"https://abhimonk.itch.io/spectral-slash/data.json": (200, {"id": 2153659, "tags": ["roguelike"]}),
                 "https://abhimonk.itch.io/spectral-slash": (200, page)})
    assert not any("itch.io/search" in u for u in http.calls)
    m = covers.find_itch_match(rec, Client(http, {}), http)
    assert m is not None and m[0].url == "https://abhimonk.itch.io/spectral-slash" and m[0].game_id == 2153659
    assert not any(u.startswith("https://itch.io/search") for u in http.calls)
    http.routes["https://abhimonk.itch.io/spectral-slash"] = (200, b"made with unity")
    assert covers.find_itch_match(rec, Client(http, {}), http) is None


def test_games_tried_by_an_older_matcher_are_tried_again(tmp_path, home):
    lib = _lib(tmp_path)
    for r in lib.games():
        r.itch_auto = {"tried": r.title}                       # the first matcher (no "v")
    assert len(am.candidates(lib)) == 3
    am.apply_matches(lib, _run(lib, Http(ROUTES)))
    assert am.candidates(lib) == []


def test_link_by_hand_checks_the_page_and_only_replaces_an_automatic_cover(tmp_path, home):
    lib = _lib(tmp_path)
    assert am.page_url(" abhimonk.itch.io/spectral-slash/ ") == "https://abhimonk.itch.io/spectral-slash"
    assert am.page_url("https://itch.io/games/made-with-love2d") == ""
    assert am.page_url("https://example.com/x") == ""
    http = Http(ROUTES)
    with pytest.raises(itch.ItchError):
        am.fetch_manual("https://zz.itch.io/not-a-game", http, True)    # no data.json
    with pytest.raises(itch.ItchError):
        am.fetch_manual("hello", http, True)
    link = am.fetch_manual("https://c.itch.io/moon-trip?x=1", http, True)
    assert link.game.game_id == 4 and link.cover
    assert am.apply_manual(lib, "aaaaaaaaaaaa", link)              # automatic cover: replaced
    moon = lib.get("aaaaaaaaaaaa")
    assert moon.itch_url == "https://c.itch.io/moon-trip" and moon.icon_source.endswith("cover.png")
    assert moon.id not in [c.id for c in am.candidates(lib)]
    assert not am.apply_manual(lib, "bbbbbbbbbbbb", am.fetch_manual("https://d.itch.io/hand-cover", http, True))
    hand = Library(tmp_path / "lib").get("bbbbbbbbbbbb")
    assert hand.itch_url == "https://d.itch.io/hand-cover" and hand.itch_game_id == 5
    assert hand.icon_source == "/abs/pic.png"                       # chosen by hand: stays


def test_edition_subtitle_matches_once_and_paid_demo_files_say_the_engine(home):
    """Slay the Princess: the library title is config.name, the itch page is "Slay the Princess - The Pristine
    Cut", a paid game whose only visible upload is the Ren'Py demo; Ren'Py tags count with experimental off."""
    from pspurp.core import covers
    rec = GameRecord(id="x", title="Slay the Princess", folder="X", launcher_folder="", system="renpy", source="folder: x")
    stp = itch.ItchGame(url="https://b.itch.io/slay-the-princess", title="Slay the Princess - The Pristine Cut", game_id=7)

    class C(Client):
        def uploads(self, gid):
            return [itch.Upload(id=1, filename="Demo.zip", size=1, engines=["renpy"])] if gid == 7 else []

    http = Http({"https://b.itch.io/slay-the-princess/data.json": (200, {"id": 7, "tags": ["visual-novel"],
                                                                          "cover_image": "https://img/s.png"}),
                 "https://b.itch.io/slay-the-princess": (200, b"<html></html>")})
    m = covers.find_itch_match(rec, C(http, {rec.title: [stp]}), http)
    assert m is not None and m[0].url == stp.url and m[0].cover_url == "https://img/s.png"
    # two editions fit loosely: unsure -> nothing
    other = itch.ItchGame(url="https://f.itch.io/stp-fan", title="Slay the Princess: Fan Route", game_id=8)
    http.routes["https://f.itch.io/stp-fan/data.json"] = (200, {"id": 8, "tags": ["renpy"]})
    assert covers.find_itch_match(rec, C(http, {rec.title: [stp, other]}), http) is None
    # an exact title wins over a loose one
    exact = itch.ItchGame(url="https://g.itch.io/slay", title="Slay the Princess", game_id=9)
    http.routes["https://g.itch.io/slay/data.json"] = (200, {"id": 9, "tags": ["Ren'Py"]})
    assert covers.find_itch_match(rec, C(http, {rec.title: [stp, other, exact]}), http)[0].url == exact.url
    # the engine still has to agree, and a short shared part is not enough
    http.routes["https://b.itch.io/slay-the-princess/data.json"] = (200, {"id": 70, "tags": ["unity"]})
    unity = itch.ItchGame(url=stp.url, title=stp.title, game_id=70)
    assert covers.find_itch_match(rec, C(http, {rec.title: [unity]}), http) is None
    assert covers.title_fit(["Doom"], "Doom - The Dark Ages") == 0
    assert covers.title_fit(["Slay the Princess"], "Slay the Princess 2") == 0
    assert covers.title_fit(["Moon Trip: Director's Cut"], "Moon Trip") == 1


def test_renpy_config_name_is_searched_and_a_blank_title_screen_is_no_cover(tmp_path, home):
    from pspurp.core import covers, pspurp
    lib = Library(tmp_path / "lib")
    rec = GameRecord(id="dddddddddddd", title="Princess (PC)", folder="D", launcher_folder="", system="renpy")
    lib._games[rec.id] = rec
    g = lib.game_dir(rec.id)
    g.mkdir(parents=True)
    (g / "pspurp-renpy.json").write_text(json.dumps({"title": "Slay the Princess"}))
    Image.new("RGB", (480, 270), (127, 95, 95)).save(g / "title.png")       # main menu was a movie
    assert covers.match_names(rec, g) == ["Princess (PC)", "Slay the Princess"]
    lib.make_default_images(rec.id)
    assert rec.icon_source == ""                                           # title card, not a blank box
    assert len(set(Image.open(lib.icon0_path(rec.id)).convert("RGB").getdata())) > 1
    rec.icon_source = rec.background_source = "title.png"                 # made by an older version
    assert am.auto_cover(lib, rec)
    with Image.open(pspurp.cover_path(lib, rec)) as im:                     # launcher cover skips the blank picture
        assert len(set(im.convert("RGB").getdata())) > 1
