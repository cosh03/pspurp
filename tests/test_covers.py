"""Cover pictures: sprite sheets / atlases refused, itch matching of games added from a file, covers set by hand."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from pspurp.core import covers, itch
from pspurp.core.library import GameRecord


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


class Http:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, headers=None, params=None, follow_redirects=True):
        self.calls.append(url)
        r = self.routes.get(url.split("?")[0])
        if r is None:
            return itch.Response(404, b"{}", {}, url)
        status, body = r
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        return itch.Response(status, body, {}, url)


def _png(color=(200, 30, 30), size=(64, 48)) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, "PNG")
    return b.getvalue()


def _frame(i: int) -> Image.Image:
    f = Image.new("RGBA", (96, 96), (0, 0, 0, 0))
    d = ImageDraw.Draw(f)
    d.ellipse((10 + i, 10, 80 + i, 86), fill=(220, 40, 60, 255))
    d.rectangle((30, 40 + i, 60, 60 + i), fill=(30, 30, 200, 255))
    d.line((0, 95, 95, 0), fill=(250, 250, 250, 255), width=3)
    return f


def _sheet(cols=5, rows=4) -> Image.Image:
    s = Image.new("RGBA", (96 * cols, 96 * rows), (0, 0, 0, 0))
    for r in range(rows):
        for c in range(cols):
            s.paste(_frame((r * cols + c) % 3), (c * 96, r * 96))
    return s


def _title(size=(480, 272)) -> Image.Image:
    import random
    rnd = random.Random(5)
    img = Image.new("RGB", size, (20, 30, 60))
    d = ImageDraw.Draw(img)
    for _ in range(40):
        x, y = rnd.randrange(size[0]), rnd.randrange(size[1])
        r = rnd.randrange(10, 80)
        d.ellipse((x - r, y - r, x + r, y + r), fill=(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    return img


def test_sprite_sheet_grid_is_refused(tmp_path):
    p = tmp_path / "girl.png"
    _sheet().save(p)
    assert "sprite sheet" in covers.sheet_reason(p)
    q = tmp_path / "title.png"
    _title().save(q)
    assert covers.sheet_reason(q) == ""


def test_atlas_strip_and_empty_pictures_are_refused(tmp_path):
    a = tmp_path / "logo.png"
    _title().save(a)
    (tmp_path / "logo.xml").write_text("<TextureAtlas/>")
    assert "atlas" in covers.sheet_reason(a)
    s = tmp_path / "title.png"
    _title((2000, 200)).save(s)
    assert "strip" in covers.sheet_reason(s)
    e = tmp_path / "cover.png"
    img = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle((10, 10, 60, 40), fill=(255, 0, 0, 255))
    img.save(e)
    assert "transparent" in covers.sheet_reason(e)
    n = tmp_path / "title_anim.png"
    _title().save(n)
    assert "anim" in covers.sheet_reason(n)


def test_best_in_game_image_skips_lua_cut_atlas(tmp_path):
    root = tmp_path / "game"
    (root / "images/menu").mkdir(parents=True)
    (root / "sprites/menu").mkdir(parents=True)
    _title((1600, 1600)).save(root / "images/menu/girlfriend-title.png")   # big, title name, but an atlas
    (root / "sprites/menu/girlfriend-title.lua").write_text("return {}")
    _title().save(root / "images/menu/title-bg.png")
    logo = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    ImageDraw.Draw(logo).rectangle((20, 20, 380, 280), fill=(255, 0, 200, 255))
    logo.save(root / "images/menu/logo.png")
    imgs = sorted((root / "images/menu").iterdir())
    assert covers.best_in_game_image(root, imgs) == root / "images/menu/logo.png"


def test_norm_title_and_names():
    assert covers.norm_title("Friday Night Funkin' Rewritten v1.1.0 beta 2") == covers.norm_title(
        "Friday Night Funkin' Rewritten")
    assert covers.norm_title("funkin-rewritten") == "funkinrewritten"
    rec = GameRecord(id="x", title="Cool Game", folder="X", launcher_folder="", system="love",
                     source="cg_build-win64.zip")
    assert "cg_build-win64" in [n.lower() for n in covers.match_names(rec)]


class Client:
    def __init__(self, http, results):
        self.http, self.results = http, results

    def search_games(self, q):
        return list(self.results.get(q, []))

    def uploads(self, gid):
        return []


def test_itch_match_needs_title_and_engine():
    rec = GameRecord(id="x", title="Moon Trip", folder="X", launcher_folder="", system="love", source="moontrip.love")
    other = itch.ItchGame(url="https://a.itch.io/moon-trip-2", title="Moon Trip 2", game_id=2)
    pico = itch.ItchGame(url="https://b.itch.io/moon-trip", title="Moon Trip", game_id=3)
    good = itch.ItchGame(url="https://c.itch.io/moon-trip", title="MOON TRIP!", game_id=4)
    http = Http({
        "https://b.itch.io/moon-trip/data.json": (200, {"id": 3, "tags": ["pico-8"]}),
        "https://c.itch.io/moon-trip/data.json": (200, {"id": 4, "tags": ["love2d"], "cover_image": "https://img/c.png"}),
    })
    m = covers.find_itch_match(rec, Client(http, {"Moon Trip": [other, pico, good]}), http)
    assert m is not None and m[0].url == "https://c.itch.io/moon-trip" and m[0].cover_url == "https://img/c.png"
    assert covers.find_itch_match(rec, Client(http, {"Moon Trip": [other, pico]}), http) is None


def test_love_prefers_the_itch_cover_and_falls_back_to_data_json(tmp_path, home):
    """A Discover import whose search result has no cover_url still gets the cover (data.json), even when the
    game has a picture named like a title (the FNF Rewritten case)."""
    from pspurp.core import systems
    assert systems.get("love").prefers_store_cover
    from pspurp.core.library import Library
    lib = Library(tmp_path / "lib")
    rec = GameRecord(id="abc123abc123", title="G", folder="G", launcher_folder="", system="love")
    lib._games[rec.id] = rec
    lib.entry_dir(rec.id).mkdir(parents=True)
    http = Http({"https://a.itch.io/g/data.json": (200, {"id": 1, "cover_image": "https://img/c.png"}),
                 "https://img/c.png": (200, _png())})
    game = itch.ItchGame(url="https://a.itch.io/g", title="G", game_id=1)
    assert itch._apply_cover(Client(http, {}), game, rec, lib)
    assert rec.icon_source.endswith("cover.png")
    assert Image.open(lib.icon0_path(rec.id)).convert("RGB").getpixel((72, 40)) == (200, 30, 30)
    assert covers.is_itch_cover(lib, rec)
    assert covers.refresh_cover(lib, rec, None, http) == ""          # an itch cover is never replaced


def test_local_picture_becomes_the_cover(tmp_path, home):
    from pspurp.core.library import Library
    lib = Library(tmp_path / "lib")
    rec = GameRecord(id="def456def456", title="G", folder="G", launcher_folder="", system="love")
    lib._games[rec.id] = rec
    lib.entry_dir(rec.id).mkdir(parents=True)
    f = tmp_path / "pic.png"
    f.write_bytes(_png((10, 200, 10), (300, 200)))
    rec.icon_box = [0, 0, 10, 10]
    covers.apply_local_picture(lib, rec, f)
    assert rec.icon_box is None and rec.icon_source.endswith("cover-custom.png")
    assert Image.open(lib.pic1_path(rec.id)).convert("RGB").getpixel((240, 136)) == (10, 200, 10)


def test_discover_love_game_with_in_game_icon_gets_its_itch_cover_on_load(tmp_path, home):
    """The FNF Rewritten bug: a LÖVE game from itch whose icon was an in-game sprite sheet."""
    from pspurp.core.library import Library
    lib = Library(tmp_path / "lib")
    a = GameRecord(id="aaaaaaaaaaaa", title="A", folder="A", launcher_folder="", system="love",
                   icon_source="game/images/girl-title.png", itch_url="https://x.itch.io/a")
    b = GameRecord(id="bbbbbbbbbbbb", title="B", folder="B", launcher_folder="", system="love",
                   icon_source="game/logo.png", itch_url="https://x.itch.io/b")
    c = GameRecord(id="cccccccccccc", title="C", folder="C", launcher_folder="", system="love",
                   icon_source="game/logo.png", icon_box=[0, 0, 10, 10], itch_url="https://x.itch.io/c")
    for r in (a, b, c):
        lib._games[r.id] = r
        (lib.game_dir(r.id) / "game").mkdir(parents=True)
        (lib.game_dir(r.id) / "game" / "main.lua").write_text("")
    (lib.entry_dir(b.id) / "cover.png").write_bytes(_png((1, 2, 250)))
    lib.save()
    lib2 = Library(tmp_path / "lib")
    assert lib2.get(a.id).cover_pending                                   # fetched at the next sync
    assert lib2.get(b.id).icon_source.endswith("cover.png")               # already saved: used at once
    assert not lib2.get(c.id).cover_pending and lib2.get(c.id).icon_source == "game/logo.png"   # hand crop kept
