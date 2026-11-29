"""Public game data for the Discover details panel (data.json + the developer's games feed). No network."""
from rpg_pocket.core import game_info, itch
from rpg_pocket.core.itch import ItchGame

from test_itch import FakeHttp

DATA = {"id": 3694202, "title": "Ako", "cover_image": "https://img.itch.zone/x/315x250%23c/a.png",
        "screenshots": ["https://img.itch.zone/s1/347x500/a.png", "http://insecure/no.png", 7,
                        "https://img.itch.zone/s2/347x500/b.png"],
        "authors": [{"name": "AkoGameDev", "url": "https://akogamedev.itch.io"}, {"name": ""}, "junk"],
        "tags": ["horror", "pixel-art", "rpgmaker"],
        "links": {"self": "https://akogamedev.itch.io/ako", "comments": "https://akogamedev.itch.io/ako/comments"}}


def _item(slug: str, dev: str = "akogamedev") -> str:
    return (f"<item><title>{slug}</title><plainTitle>{slug}</plainTitle><link>https://{dev}.itch.io/{slug}</link>"
            f"<imageurl>https://img.itch.zone/{slug}.png</imageurl><price>$0.00</price></item>")


def test_parse_game_data_keeps_what_is_usable():
    info = game_info.parse_game_data(DATA)
    assert info.id == 3694202 and info.title == "Ako"
    assert info.screenshots == ["https://img.itch.zone/s1/347x500/a.png", "https://img.itch.zone/s2/347x500/b.png"]
    assert info.tags == ["horror", "pixel-art", "rpgmaker"]
    assert [(a.name, a.url) for a in info.authors] == [("AkoGameDev", "https://akogamedev.itch.io")]
    assert info.links["comments"].endswith("/comments")
    assert game_info.parse_game_data("nope").screenshots == [] and game_info.parse_game_data({"tags": "x"}).tags == []


def test_more_by_developer_reads_the_official_feed_and_keeps_runnable_games(app_home):
    game = ItchGame(url="https://akogamedev.itch.io/ako", title="Ako")
    info = game_info.parse_game_data(DATA)
    feed = "<rss><channel>" + "".join(_item(s) for s in ("ako", "maker-game", "unity-game", "pico-thing",
                                                          "later1", "later2")) + "</channel></rss>"
    http = FakeHttp({
        ("GET", "https://itch.io/games/by-akogamedev.xml"): (200, feed.encode()),
        ("GET", "https://akogamedev.itch.io/maker-game/data.json"): (200, {"id": 2, "tags": ["rpg-maker-2003"]}),
        ("GET", "https://akogamedev.itch.io/unity-game/data.json"): (200, {"id": 3, "tags": ["unity", "fps"]}),
        ("GET", "https://akogamedev.itch.io/pico-thing/data.json"): (200, {"id": 4, "tags": ["pico-8"]}),
        ("GET", "https://akogamedev.itch.io/later1/data.json"): (200, {"id": 5, "tags": ["gba"]}),
    })
    sleeps = []
    out = game_info.more_by_developer(game, info, http, limit=4, max_lookups=4, sleep=sleeps.append)
    assert [g.slug for g in out] == ["maker-game", "pico-thing", "later1"]     # itself and the Unity game left out
    assert len(sleeps) == 3                                                    # polite pauses between lookups
    assert out[1].tags == ["pico-8"]
    # the tags are cached on disk: asking again needs only the feed
    n = len(http.calls)
    again = game_info.more_by_developer(game, info, http, limit=2, max_lookups=0, sleep=sleeps.append)
    assert [g.slug for g in again] == ["maker-game", "pico-thing"] and len(http.calls) == n + 1
    assert game_info.developer_of(ItchGame(url="https://other.itch.io/x", title="x"), info) == "akogamedev"
    assert game_info.engines_for_tags(["pico-8", "gba"], itch.SOURCES) == ["gba", "pico8"]


def test_cover_size_selection():
    feed = "https://img.itch.zone/aW1n/315x250%23c/GK.png"
    big = "https://img.itch.zone/aW1n/630x500/GK2.png"
    assert itch.image_size(feed) == (315, 250, True) and itch.image_size("https://img.itch.zone/a/orig.png") is None
    assert itch.cover_pixels(182, 144, 1.0) == (182, 144) and itch.cover_pixels(182, 144, 1.5) == (273, 216)
    assert itch.cover_pixels(182, 144, 2.0) == (364, 288)
    # 1x card: the small one is enough; 2x: the larger one; nothing big enough: the largest there is
    assert itch.pick_cover_url([feed, big], 182, 144) == feed
    assert itch.pick_cover_url([feed, big], 364, 288) == big
    assert itch.pick_cover_url([feed, "", feed], 800, 600) == feed
    assert itch.pick_cover_url([feed, "https://img.itch.zone/a/orig.png"], 800, 600) == "https://img.itch.zone/a/orig.png"
    # same size: the uncropped one
    assert itch.pick_cover_url(["https://i/315x250%23c/a.png", "https://i/315x250/b.png"], 300, 200).endswith("b.png")
    assert itch.pick_cover_url([], 10, 10) == ""
