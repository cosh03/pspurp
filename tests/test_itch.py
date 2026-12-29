"""itch.io integration: feed parsing, PKCE, callback server, API client, upload selection, download + import.

No network: every HTTP call goes through FakeHttp. The callback server test talks to 127.0.0.1 only.
"""
import base64
import hashlib
import io
import json
import os
import sys
import threading
import urllib.request
import zipfile
from pathlib import Path

import pytest

from pspurp.core import Library, itch
from pspurp.core.errors import UnsupportedGameError
from pspurp.core.errors import Cancelled
from pspurp.core.jobs import CancelToken

from conftest import make_game  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
EASYRPG_WIN = (FIX / "itch_easyrpg_windows.xml").read_bytes()
RM2003_ALL = (FIX / "itch_rm2003_all.xml").read_bytes()


# ------------------------------------------------------------------ fakes
class FakeStream:
    def __init__(self, data: bytes, length=None, url="https://cdn.example/file.zip"):
        self.buf = io.BytesIO(data)
        self.length = len(data) if length is None else length
        self.url = url
        self.headers = {}

    def read(self, n):
        return self.buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class FakeHttp:
    """routes: {(method, url-without-query): (status, body, headers) | callable(url, params, data)}"""

    def __init__(self, routes=None, offline=False):
        self.routes = routes or {}
        self.calls = []
        self.offline = offline
        self.streams = {}

    def _route(self, method, url, params=None, data=None):
        if self.offline:
            raise itch.ItchError(itch.OFFLINE_MSG)
        base = url.split("?")[0]
        self.calls.append((method, url, params, data))
        r = self.routes.get((method, base))
        if r is None:
            return itch.Response(404, b'{"errors":["not found"]}', {}, url)
        if callable(r):
            r = r(url, params, data)
        status, body, *rest = r
        headers = rest[0] if rest else {}
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            headers = {"content-type": "application/json", **headers}
        return itch.Response(status, body, headers, url)

    def get(self, url, headers=None, params=None, follow_redirects=True):
        return self._route("GET", url, params)

    def post_form(self, url, data, headers=None):
        return self._route("POST", url, None, data)

    def stream(self, url, headers=None, timeout=30.0):
        self.calls.append(("STREAM", url, None, headers))
        s = self.streams.get(url)
        if s is None:
            raise itch.ItchError("itch.io refused the download.", url)
        return s() if callable(s) else s


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


# ------------------------------------------------------------------ feeds
def test_parse_easyrpg_windows_feed():
    games = itch.parse_feed(EASYRPG_WIN)
    assert len(games) == 36
    g = games[0]
    assert g.url == "https://akogamedev.itch.io/ako-a-yandere-love-story"
    assert g.title == "Ako: A Yandere Love Story"
    assert g.cover_url.startswith("https://img.itch.zone/")
    assert g.is_free and g.price_label == "Free"
    assert g.author == "akogamedev" and g.slug == "ako-a-yandere-love-story"
    # [Windows] tag in the title counts even when <platforms> only lists html
    assert g.has_windows and not g.browser_only and g.availability == ""
    assert "Yandere" in g.description and "<img" not in g.description
    assert "Free" in g.tags and "Windows" in g.tags
    assert all(x.has_windows for x in games)


def test_parse_all_platforms_feed_flags_browser_only_and_sales():
    games = itch.parse_feed(RM2003_ALL)
    assert len(games) == 36
    browser = [g for g in games if g.browser_only]
    assert browser and all(g.availability == "" and g.downloadable for g in browser)   # EasyRPG web builds download too
    none = [g for g in games if not g.has_windows and not g.browser_only]
    # no platform flag at all = a plain file download (ROMs, PICO-8 carts carry none): offered, checked after download
    assert none and all(g.availability == "" and g.downloadable for g in none if not g.platforms)
    other = [g for g in none if g.platforms]
    assert all(g.availability == "No Windows download" for g in other)
    sale = next(g for g in games if g.discount_percent)
    assert sale.full_price_text == "$2.00" and sale.is_free
    paid = next(g for g in games if not g.is_free)
    assert paid.price_cents == 100 and paid.price_label == "$1.00"
    multi = next(g for g in games if "osx" in g.platforms)
    assert "windows" in multi.platforms and "android" in multi.platforms


def test_parse_feed_bad_xml():
    with pytest.raises(itch.ItchError):
        itch.parse_feed(b"<rss><channel><item>")


def test_feed_urls_and_fetch():
    src = itch.SOURCES[1]
    # itch's canonical segment order (it 301s there): sort / price / genre / the rest alphabetically
    assert src.url() == "https://itch.io/games/platform-windows/tag-rpg-maker-2003.xml"
    assert src.url(2) == "https://itch.io/games/platform-windows/tag-rpg-maker-2003.xml?page=2"
    assert src.url(1, all_platforms=True) == "https://itch.io/games/tag-rpg-maker-2003.xml"
    http = FakeHttp({("GET", src.url(1, True)): (200, RM2003_ALL)})
    assert len(itch.fetch_feed(src, 1, True, http)) == 36
    with pytest.raises(itch.ItchError):
        itch.fetch_feed(itch.SOURCES[0], 1, True, http)   # 404 → friendly error
    with pytest.raises(itch.ItchError) as ei:
        itch.fetch_feed(src, 1, True, FakeHttp(offline=True))
    assert "internet" in str(ei.value)


# ------------------------------------------------------------------ covers + game id
def test_cover_cache(home):
    url = "https://img.itch.zone/abc/315x250%23c/x.png"
    http = FakeHttp({("GET", url): (200, b"\x89PNGdata")})
    p = itch.cached_cover(url, http)
    assert p and p.read_bytes() == b"\x89PNGdata" and p.suffix == ".png"
    assert str(p).startswith(str(home / "cache"))
    assert itch.cached_cover(url, FakeHttp(offline=True)) == p   # served from cache, no network needed
    assert itch.cached_cover("https://img.itch.zone/missing.png", http) is None
    assert itch.cached_cover("", http) is None


def test_resolve_game_id():
    http = FakeHttp({("GET", "https://a.itch.io/g/data.json"): (200, {"id": 3694202, "title": "G"})})
    assert itch.resolve_game_id("https://a.itch.io/g/", http) == 3694202
    with pytest.raises(itch.ItchError):
        itch.resolve_game_id("https://a.itch.io/nope", http)


# ------------------------------------------------------------------ sign in
def test_pkce_pair():
    v, c = itch.pkce_pair()
    assert 43 <= len(v) <= 128 and set(v) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert c == base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def test_auth_request_url_and_client_id(monkeypatch):
    monkeypatch.delenv("PSPURP_ITCH_CLIENT_ID", raising=False)
    monkeypatch.setattr(itch, "ITCH_CLIENT_ID", "")
    assert not itch.login_available()
    with pytest.raises(itch.ItchError) as ei:
        itch.new_auth_request(1234)
    assert "isn't set up" in str(ei.value)
    monkeypatch.setenv("PSPURP_ITCH_CLIENT_ID", "abc123")
    assert itch.login_available()
    req = itch.new_auth_request(34567)
    assert req.redirect_uri == "http://127.0.0.1:34567/callback"
    assert req.url.startswith("https://itch.io/user/oauth?client_id=abc123&")
    assert "scope=profile%3Ame%20profile%3Aowned%20game%3Aview%3Auploads" in req.url
    assert "code_challenge_method=S256" in req.url and f"state={req.state}" in req.url
    assert "response_type=code" in req.url and "redirect_uri=http%3A%2F%2F127.0.0.1%3A34567%2Fcallback" in req.url


def test_handle_callback():
    assert itch.handle_callback({"code": "C", "state": "S"}, "S") == ("C", "")
    code, err = itch.handle_callback({"code": "C", "state": "other"}, "S")
    assert code is None and "match" in err
    code, err = itch.handle_callback({"error": "access_denied", "state": "S"}, "S")
    assert code is None and "didn't allow" in err
    code, err = itch.handle_callback({"error": "server_error", "error_description": "boom"}, "S")
    assert "boom" in err
    code, err = itch.handle_callback({"state": "S"}, "S")
    assert code is None and err


def test_callback_server_roundtrip():
    srv = itch.CallbackServer()
    req = itch.AuthRequest("v", "c", "STATE1", f"http://127.0.0.1:{srv.port}/callback", "cid")
    pages = {}

    def browser():
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/favicon.ico") as _:  # noqa: S310
            pass

    # unrelated path → 404, server keeps waiting
    with pytest.raises(urllib.error.HTTPError):
        browser()

    def browser_ok():
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/callback?code=THE-CODE&state=STATE1") as r:  # noqa: S310
            pages["body"] = r.read().decode()

    t = threading.Thread(target=browser_ok)
    t.start()
    assert srv.wait(req, timeout=10) == "THE-CODE"
    t.join(5)
    assert "PSPURP" in pages["body"] and "close this tab" in pages["body"]


def test_callback_server_state_mismatch_and_cancel():
    srv = itch.CallbackServer()
    req = itch.AuthRequest("v", "c", "GOOD", f"http://127.0.0.1:{srv.port}/callback", "cid")
    threading.Thread(target=lambda: urllib.request.urlopen(  # noqa: S310
        f"http://127.0.0.1:{srv.port}/callback?code=X&state=BAD").read()).start()
    with pytest.raises(itch.ItchError):
        srv.wait(req, timeout=10)
    srv2 = itch.CallbackServer()
    tok = CancelToken()
    tok.cancel()
    with pytest.raises(Cancelled):
        srv2.wait(req, cancel=tok, timeout=10)


def test_exchange_code_and_finish_login(home, monkeypatch):
    monkeypatch.setenv("PSPURP_ITCH_CLIENT_ID", "cid1")

    def token_ep(url, params, data):
        assert data == {"grant_type": "authorization_code", "code": "CODE", "code_verifier": "VER",
                        "redirect_uri": "http://127.0.0.1:5/callback", "client_id": "cid1"}
        return 200, {"access_token": "TOK", "token_type": "bearer"}

    http = FakeHttp({("POST", itch.TOKEN_URL): token_ep,
                     ("GET", itch.API_BASE + "/profile"): (200, {"user": {"id": 7, "username": "lead", "display_name": "The Lead"}})})
    req = itch.AuthRequest("VER", "c", "S", "http://127.0.0.1:5/callback", "cid1")
    assert itch.exchange_code("CODE", req, http) == "TOK"
    bad = FakeHttp({("POST", itch.TOKEN_URL): (400, {"errors": ["invalid_grant"]})})
    with pytest.raises(itch.ItchError):
        itch.exchange_code("CODE", req, bad)

    class Srv:  # stands in for CallbackServer
        def wait(self, request, cancel=None):
            return "CODE"

    user = itch.finish_login(Srv(), req, http)
    assert user.name == "The Lead" and user.username == "lead"
    assert itch.load_token() == "TOK"
    if sys.platform != "win32":
        assert oct(itch.token_file().stat().st_mode & 0o777) == "0o600"
    itch.delete_token()
    assert itch.load_token() is None


def test_revoke_token():
    http = FakeHttp({("POST", itch.REVOKE_URL): (200, b"")})
    assert itch.revoke_token("TOK", "cid", http) is True
    assert http.calls[0][3] == {"token": "TOK", "client_id": "cid"}
    assert itch.revoke_token("TOK", "cid", FakeHttp(offline=True)) is False


# ------------------------------------------------------------------ API client
OWNED_P1 = {"owned_keys": [
    {"id": 11, "game_id": 100, "game": {"id": 100, "title": "Paid One", "url": "https://dev.itch.io/paid-one",
                                        "cover_url": "https://img.itch.zone/p.png", "min_price": 499, "p_windows": True,
                                        "short_text": "A <b>paid</b> game"}},
    {"id": 12, "game_id": 101, "game": {"id": 101, "title": "Web One", "url": "https://dev.itch.io/web-one",
                                        "min_price": 0, "traits": ["p_linux"], "type": "html"}},
]}


def test_owned_games_paging_and_shapes():
    def owned(url, params, data):
        return (200, OWNED_P1) if params["page"] == 1 else (200, {"owned_keys": []})

    http = FakeHttp({("GET", itch.API_BASE + "/profile/owned-keys"): owned})
    games = itch.ItchClient("T", http).owned_games(per_page=2)
    assert [g.title for g in games] == ["Paid One", "Web One"]
    g = games[0]
    assert g.owned and g.download_key_id == 11 and g.game_id == 100 and g.price_label == "$4.99" and not g.is_free
    assert g.has_windows and g.description == "A paid game"
    assert games[1].platforms == ["linux", "html"] and games[1].is_free
    assert len([c for c in http.calls if "owned-keys" in c[1]]) == 2


def test_client_errors():
    http = FakeHttp({("GET", itch.API_BASE + "/profile"): (401, {"errors": ["authentication required"]}),
                     ("GET", itch.API_BASE + "/games/5/uploads"): (500, b"oops")})
    c = itch.ItchClient("T", http)
    with pytest.raises(itch.ItchAuthError):
        c.me()
    with pytest.raises(itch.ItchError) as ei:
        c.uploads(5)
    assert "couldn't" in str(ei.value)


UPLOADS = {"uploads": [
    {"id": 1, "filename": "Game-Soundtrack.zip", "size": 50, "type": "soundtrack", "p_windows": True},
    {"id": 2, "filename": "Game-win.zip", "size": 1000, "type": "default", "p_windows": True},
    {"id": 3, "filename": "Game-mac.zip", "size": 1000, "type": "default", "traits": ["p_osx"]},
    {"id": 4, "filename": "Game-setup.exe", "size": 2000, "type": "default", "p_windows": True},
    {"id": 5, "filename": "Game.7z", "size": 900, "type": "default"},
    {"id": 6, "filename": "readme.pdf", "size": 10, "type": "default", "p_windows": True},
    {"id": 7, "filename": "Game-demo.zip", "size": 300, "type": "default", "p_windows": True, "demo": True},
    {"id": 8, "filename": "external.zip", "size": 1, "type": "default", "storage": "external"},
]}


def test_uploads_parse_and_pick():
    http = FakeHttp({("GET", itch.API_BASE + "/games/100/uploads"): (200, UPLOADS)})
    ups = itch.ItchClient("T", http).uploads(100, download_key_id=11)
    assert http.calls[0][2] == {"download_key_id": 11}
    assert len(ups) == 8 and ups[2].platforms == ["osx"]
    picked = itch.pick_uploads(ups)
    assert [u.id for u in picked] == [2, 7, 5, 4]   # zip (full before demo), 7z, exe; mac/pdf/soundtrack/external skipped
    assert picked[0].label == "Game-win.zip"


def test_download_url_variants():
    base = itch.API_BASE
    http = FakeHttp({
        ("POST", base + "/games/100/download-sessions"): (200, {"uuid": "sess-1"}),
        ("GET", base + "/uploads/2/download"): lambda u, p, d: (200, {"url": "https://cdn.example/a.zip?sig=1"}),
        ("GET", base + "/uploads/3/download"): (302, b"", {"location": "https://cdn.example/b.zip"}),
        ("GET", base + "/uploads/4/download"): (403, {"errors": ["invalid download key"]}),
    })
    c = itch.ItchClient("T", http)
    up = itch.Upload(2, "a.zip")
    assert c.download_url(up, 100, 11) == "https://cdn.example/a.zip?sig=1"
    get = [x for x in http.calls if x[0] == "GET"][-1]
    assert get[2] == {"download_key_id": 11, "uuid": "sess-1"}
    assert c.download_url(itch.Upload(3, "b.zip")) == "https://cdn.example/b.zip"
    with pytest.raises(itch.ItchAuthError):
        c.download_url(itch.Upload(4, "c.zip"))


def _game_zip(tmp_path, title="Pocket Quest") -> bytes:
    src = make_game(tmp_path / "src", title)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in src.rglob("*"):
            if p.is_file():
                z.write(p, f"{title}/{p.relative_to(src).as_posix()}")
    return buf.getvalue()


def _download_http(tmp_path, data, length=None):
    base = itch.API_BASE
    http = FakeHttp({
        ("GET", "https://dev.itch.io/pocket-quest/data.json"): (200, {"id": 100}),
        ("GET", base + "/games/100/uploads"): (200, {"uploads": [
            {"id": 2, "filename": "PocketQuest.zip", "size": len(data), "type": "default", "p_windows": True}]}),
        ("GET", base + "/uploads/2/download"): (200, {"url": "https://cdn.example/PocketQuest.zip"}),
    })
    http.streams["https://cdn.example/PocketQuest.zip"] = lambda: FakeStream(data, length)
    return http


def test_prepare_download_resolves_id_and_refuses_unowned_paid(tmp_path):
    http = _download_http(tmp_path, b"x")
    c = itch.ItchClient("T", http)
    g = itch.ItchGame("https://dev.itch.io/pocket-quest", "Pocket Quest", price_text="$0.00")
    plan = itch.prepare_download(c, g)
    assert g.game_id == 100 and len(plan.uploads) == 1 and plan.uploads[0].filename == "PocketQuest.zip"
    paid = itch.ItchGame("https://dev.itch.io/pocket-quest", "Pocket Quest", price_text="$3.00")
    with pytest.raises(itch.ItchError) as ei:
        itch.prepare_download(c, paid)
    assert "Buy it on itch.io" in str(ei.value)


def test_download_upload_progress_cancel_and_short_read(tmp_path):
    data = bytes(range(256)) * 4000   # ~1 MB
    http = _download_http(tmp_path, data)
    c = itch.ItchClient("T", http)
    g = itch.ItchGame("https://dev.itch.io/pocket-quest", "Pocket Quest", game_id=100)
    up = itch.Upload(2, "PocketQuest.zip", size=len(data))
    seen = []
    out = itch.download_upload(c, g, up, tmp_path / "dl", progress=lambda f, m: seen.append((f, m)), chunk=100_000)
    assert out.read_bytes() == data and out.name == "PocketQuest.zip"
    assert seen[-1][0] == 1.0 and "MB" in seen[-1][1]
    # auth header only goes to api.itch.io, never to the CDN
    stream_call = [x for x in http.calls if x[0] == "STREAM"][-1]
    assert stream_call[3] is None
    # cancel mid-way
    tok = CancelToken()
    http.streams["https://cdn.example/PocketQuest.zip"] = lambda: FakeStream(data)
    with pytest.raises(Cancelled):
        itch.download_upload(c, g, up, tmp_path / "dl2", progress=lambda f, m: tok.cancel(), cancel=tok, chunk=1000)
    assert not (tmp_path / "dl2" / "PocketQuest.zip").exists()
    # truncated transfer
    http.streams["https://cdn.example/PocketQuest.zip"] = lambda: FakeStream(data[:1000], length=len(data))
    with pytest.raises(itch.ItchError) as ei:
        itch.download_upload(c, g, up, tmp_path / "dl3")
    assert "stopped" in str(ei.value)


def test_download_and_import_end_to_end(tmp_path, home):
    data = _game_zip(tmp_path)
    http = _download_http(tmp_path, data)
    c = itch.ItchClient("T", http)
    lib = Library(tmp_path / "lib")
    g = itch.ItchGame("https://dev.itch.io/pocket-quest", "Pocket Quest", price_text="$0.00")
    plan = itch.prepare_download(c, g)
    steps = []
    rec = itch.download_and_import(c, g, plan.uploads[0], lib, progress=lambda f, m: steps.append((f, m)))
    assert rec.title == "Pocket Quest" and rec.itch_url == "https://dev.itch.io/pocket-quest"
    assert "From itch.io: https://dev.itch.io/pocket-quest" in rec.notes
    assert rec.source.startswith("itch.io:")
    fr = [f for f, _ in steps if f >= 0]
    assert fr == sorted(fr) and fr[-1] == 1.0 and any("Downloading" in m for _, m in steps)
    assert not list(lib.tmp_dir.iterdir())   # download scratch cleaned up
    lib2 = Library(tmp_path / "lib")
    assert lib2.get(rec.id).itch_url == g.url
    assert itch.library_game_for(lib2, g).id == rec.id
    assert itch.library_game_for(lib2, itch.ItchGame("https://dev.itch.io/other", "Other")) is None


def test_feed_filters_build_canonical_urls():
    F = itch.FeedFilters
    easy = itch.SOURCES[0]
    assert itch.feed_url(easy.path, 1, F(windows_only=True, price="free", tags=("horror",))) == \
        "https://itch.io/games/free/made-with-easyrpg/platform-windows/tag-horror.xml"
    full = F(windows_only=True, price="free", genre="adventure", tags=("horror",), sort="top-rated")
    assert itch.feed_url("tag-rpg-maker-2003", 3, full) == \
        "https://itch.io/games/top-rated/free/genre-adventure/platform-windows/tag-horror/tag-rpg-maker-2003.xml?page=3"
    # several tags sort alphabetically with the base tag; duplicates and empties vanish
    assert itch.feed_url("tag-rpg-maker-2000", 1, F(windows_only=False, tags=("story-rich", "cute", ""))) == \
        "https://itch.io/games/tag-cute/tag-rpg-maker-2000/tag-story-rich.xml"
    assert easy.url(1, filters=F(windows_only=False, sort="newest")) == "https://itch.io/games/newest/made-with-easyrpg.xml"
    assert not F().active and F(sort="newest").active and F(windows_only=True).active is False
    assert F(price="free", tags=("a",), windows_only=False).cleared() == F(windows_only=False)
    # fetch_feed passes the filters through
    http = FakeHttp({("GET", itch.feed_url(easy.path, 1, F(price="free"))): (200, EASYRPG_WIN)})
    assert len(itch.fetch_feed(easy, 1, http=http, filters=F(price="free"))) == 36


def test_feed_filters_slugify_and_roundtrip():
    assert itch.slugify_tag("Pixel Art!") == "pixel-art"
    assert itch.slugify_tag("  tag-Yume Nikki ") == "yume-nikki"
    assert itch.slugify_tag("***") == ""
    f = itch.FeedFilters(windows_only=False, price="store", genre="rpg", tags=("horror", "cute"), sort="newest")
    assert itch.FeedFilters.from_dict(f.to_dict()) == f
    # unknown values (e.g. from an older build) fall back to the default, tags get slugified + deduped
    g = itch.FeedFilters.from_dict({"price": "cheap", "genre": "horror", "sort": "newest", "tags": ["Horror", "horror", "x y"]})
    assert g == itch.FeedFilters(price="", genre="", sort="newest", tags=("horror", "x-y"))
    assert itch.FeedFilters.from_dict(None) == itch.FeedFilters()
    assert all(k == itch.slugify_tag(k) for k, _ in itch.GENRES if k)


# ------------------------------------------------------------------ engine pre-check (zip peek) + verdicts
def _zip_of(names: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in names.items():
            z.writestr(n, data)
    return buf.getvalue()


UNREAL = {"Room202/Engine/Binaries/Win64/UnrealGame-Win64-Shipping.exe": b"MZ" * 300,
          "Room202/Room202/Content/Paks/Room202-Windows.pak": b"\0" * 5000,
          "Room202/Room202/Content/Paks/Room202-Windows.ucas": b"\0" * 5000, "Room202/Room202.exe": b"MZ"}
WEB_PLAYER = {"player_js/index.html": b"<html>", "player_js/index.wasm": b"\0asm", "player_js/index.js": b"//",
              "player_js/index.json": b"{}", "player_js/games/default/index.json": b"{}"}


class RangeHttp(FakeHttp):
    """FakeHttp that also serves HTTP Range requests for the bytes in ``blobs[url]`` (like the itch CDN)."""

    def __init__(self, routes=None, blobs=None):
        super().__init__(routes)
        self.blobs = blobs or {}

    def get(self, url, headers=None, params=None, follow_redirects=True):
        rng = (headers or {}).get("Range")
        if rng and url in self.blobs:
            self.calls.append(("RANGE", url, rng, None))
            data = self.blobs[url]
            spec = rng.split("=")[1]
            if spec.startswith("-"):
                start, end = max(len(data) - int(spec[1:]), 0), len(data) - 1
            else:
                a, b = spec.split("-")
                start, end = int(a), int(b)
            body = data[start:end + 1]
            return itch.Response(206, body, {"content-range": f"bytes {start}-{end}/{len(data)}"}, url)
        return super().get(url, headers, params, follow_redirects)


def test_zip_directory_parsing_from_tail():
    data = _zip_of(UNREAL)
    names, need = itch.parse_zip_directory(data[-1024:], len(data))
    assert need is None and names == list(UNREAL)
    # the tail doesn't reach the directory → the caller is told which range to fetch
    tiny_tail = data[-40:]
    names, need = itch.parse_zip_directory(tiny_tail, len(data))
    assert names is None and need is not None
    off, size = need
    assert itch._zip_names(data[off:off + size], 99) == list(UNREAL)
    assert itch.parse_zip_directory(b"not a zip at all", 16) == (None, None)
    # unicode names (flag 0x800) survive
    uni = _zip_of({"ゲーム/RPG_RT.ldb": b"x"})
    assert itch.parse_zip_directory(uni[-512:], len(uni))[0] == ["ゲーム/RPG_RT.ldb"]


def test_zip_listing_over_range_requests():
    data = _zip_of(UNREAL)
    http = RangeHttp(blobs={"https://cdn.example/room.zip": data})
    assert itch.zip_listing("https://cdn.example/room.zip", http) == list(UNREAL)
    assert len([c for c in http.calls if c[0] == "RANGE"]) == 1
    # a directory bigger than the first peek → a second, exact range request
    big = _zip_of({f"Big/Content/Paks/chunk{i:04d}.pak": b"" for i in range(3000)})
    http = RangeHttp(blobs={"https://cdn.example/big.zip": big})
    old = itch.ZIP_TAIL
    itch.ZIP_TAIL = 300
    try:
        names = itch.zip_listing("https://cdn.example/big.zip", http)
    finally:
        itch.ZIP_TAIL = old
    assert names is not None and len(names) == 3000 and len([c for c in http.calls if c[0] == "RANGE"]) == 2
    # no Range support → None (caller downloads normally)
    assert itch.zip_listing("https://cdn.example/nope.zip", FakeHttp()) is None
    assert itch.zip_listing("https://cdn.example/nope.zip", FakeHttp(offline=True)) is None


def test_engine_markers_from_listings():
    from pspurp.core import detect
    assert detect.engine_from_names(UNREAL) == "Unreal Engine"
    assert detect.engine_from_names(["G/UnityPlayer.dll", "G/G_Data/globalgamemanagers"]) == "Unity"
    assert detect.engine_from_names(["Game/MyGame_Data/level0"]) == "Unity"
    assert detect.engine_from_names(["g/game.pck", "g/game.exe"]) == "Godot"
    assert detect.engine_from_names(["g\\data.win", "g\\game.exe"]) == "GameMaker"
    assert detect.engine_from_names(["g/renpy/common/00start.rpy", "g/game.exe"]) == "Ren'Py"
    assert detect.engine_from_names(["g/www/js/rpg_core.js"]) == "RPG Maker MV"
    assert detect.engine_from_names(["g/js/rmmz_core.js"]) == "RPG Maker MZ"
    # NW.js / Electron ship Chromium's .pak files: not Unreal
    nw = ["g/Game.exe", "g/nw.dll", "g/package.json", "g/resources.pak", "g/nw_100_percent.pak", "g/locales/en-US.pak"]
    assert detect.engine_from_names(nw + ["g/js/rmmz_core.js"]) == "RPG Maker MZ"
    assert detect.engine_from_names(nw + ["g/www/js/rpg_core.js"]) == "RPG Maker MV"
    assert detect.engine_from_names(nw) == "RPG Maker MV/MZ"
    assert detect.engine_from_names(["g/app.exe", "g/resources.pak", "g/locales/de.pak"]) is None
    assert detect.engine_from_names(["g/MyGame/Content/Paks/MyGame-WindowsNoEditor.pak"]) == "Unreal Engine"
    assert detect.engine_from_names(["g/package.json", "g/nw.dll"]) == "RPG Maker MV/MZ"
    assert detect.engine_from_names(["g/Game.rgss3a"]) == "RPG Maker VX Ace"
    assert detect.engine_from_names(["g/Game.rgss2a"]) == "RPG Maker VX"
    assert detect.engine_from_names(["g/Game.rgssad"]) == "RPG Maker XP"
    assert detect.engine_from_names(["g/Data.wolf", "g/Game.exe"]) == "Wolf RPG Editor"
    # an RPG Maker 2000/2003 game anywhere wins, even next to a stray .pak; unknown layouts stay unknown
    assert detect.engine_from_names(["g/RPG_RT.ldb", "g/RPG_RT.lmt", "g/Music/x.pak"]) is None
    assert not detect.has_2k_markers(["g/RPG_RT.ldb", "other/RPG_RT.lmt"])   # not side by side
    assert detect.engine_from_names(["readme.txt", "Game.exe"]) is None
    assert detect.engine_from_names(list(WEB_PLAYER) + ["player_js/games/default/RPG_RT.ldb", "player_js/games/default/RPG_RT.lmt"]) is None
    assert detect.engine_message("Unreal Engine", "Room 202") == \
        "Room 202 is an Unreal Engine game. It's made for modern PCs, so it can't run on the PSP."
    assert detect.engine_message("Godot", "Tiny") == "Tiny is a Godot game. It's made for modern PCs, so it can't run on the PSP."
    assert "RPG Maker 2000 or RPG Maker 2003" in detect.engine_message("RPG Maker MV", "X")
    assert "web browser" in detect.engine_message(detect.BROWSER_ONLY, "Tag")


def test_old_unreal_verdicts_are_dropped(home):
    f = itch.verdicts_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"_v": 2, "id:1": "Unreal Engine", "id:2": "Unity", "id:3": "Browser game"}))
    assert itch.load_verdicts() == {"id:2": "Unity", "id:3": "Browser game"}
    itch.remember_verdict(itch.ItchGame("https://a.itch.io/b", "B", game_id=4), "Unreal Engine")
    assert itch.load_verdicts()["id:4"] == "Unreal Engine" and "id:1" not in itch.load_verdicts()


def test_precheck_refuses_unreal_before_downloading(tmp_path, home):
    data = _zip_of(UNREAL)
    base = itch.API_BASE
    http = RangeHttp({
        ("GET", base + "/games/7/uploads"): (200, {"uploads": [
            {"id": 70, "filename": "Room202.zip", "size": len(data), "type": "default", "p_windows": True}]}),
        ("GET", base + "/uploads/70/download"): (200, {"url": "https://cdn.example/Room202.zip"}),
    }, blobs={"https://cdn.example/Room202.zip": data})
    http.streams["https://cdn.example/Room202.zip"] = lambda: FakeStream(data)
    c = itch.ItchClient("T", http)
    lib = Library(tmp_path / "lib")
    g = itch.ItchGame("https://max-horror.itch.io/room-202", "Room 202", game_id=7, download_key_id=1, owned=True,
                      price_text="$5.00")
    plan = itch.prepare_download(c, g)
    with pytest.raises(UnsupportedGameError) as ei:
        itch.download_and_import(c, g, plan.uploads[0], lib)
    assert str(ei.value) == "Room 202 is an Unreal Engine game. It's made for modern PCs, so it can't run on the PSP."
    assert not [x for x in http.calls if x[0] == "STREAM"]   # refused in seconds, nothing big downloaded
    assert itch.verdict_for(g) == "Unreal Engine"
    assert itch.verdict_for(itch.ItchGame("https://max-horror.itch.io/room-202/", "")) == "Unreal Engine"   # by url too
    assert itch.verdict_chip("Unreal Engine") == "Unreal Engine – won't run on PSP"
    assert itch.verdict_for(itch.ItchGame("https://x.itch.io/y", "Y", game_id=8)) == ""
    # without Range support the peek is skipped: the usual download runs and the importer names the engine
    plain = FakeHttp(dict(http.routes))
    plain.streams["https://cdn.example/Room202.zip"] = lambda: FakeStream(data)
    with pytest.raises(UnsupportedGameError) as ei:
        itch.download_and_import(itch.ItchClient("T", plain), g, plan.uploads[0], lib)
    assert "Unreal Engine" in str(ei.value) and [x for x in plain.calls if x[0] == "STREAM"]


def test_html_build_fallback_imports_easyrpg_web_game(tmp_path, home):
    src = make_game(tmp_path / "src", "Guerilla Tag")
    files = dict(WEB_PLAYER)
    for p in src.rglob("*"):
        if p.is_file():
            files[f"player_js/games/default/{p.relative_to(src).as_posix()}"] = p.read_bytes()
    data = _zip_of(files)
    base = itch.API_BASE
    uploads = {"uploads": [{"id": 1, "filename": "Guerilla Tag.zip", "size": len(data), "type": "html"},
                           {"id": 2, "filename": "soundtrack.zip", "size": 5, "type": "soundtrack"}]}
    http = RangeHttp({
        ("GET", base + "/games/4634306/uploads"): (200, uploads),
        ("GET", base + "/uploads/1/download"): (302, b"", {"location": "https://cdn.example/tag.zip"}),
    }, blobs={"https://cdn.example/tag.zip": data})
    http.streams["https://cdn.example/tag.zip"] = lambda: FakeStream(data)
    c = itch.ItchClient("T", http)
    g = itch.ItchGame("https://dev.itch.io/guerilla-tag", "Guerilla Tag", platforms=["html"], game_id=4634306)
    assert g.browser_only and g.downloadable and g.availability == ""
    plan = itch.prepare_download(c, g)
    assert [u.id for u in plan.uploads] == [1] and plan.uploads[0].is_html
    # a Windows build, when present, wins over the browser one
    both = [itch.parse_upload(d) for d in uploads["uploads"]] + [itch.parse_upload(
        {"id": 3, "filename": "win.zip", "size": 9, "type": "default", "p_windows": True})]
    assert [u.id for u in itch.pick_uploads(both)] == [3]
    rec = itch.download_and_import(c, g, plan.uploads[0], Library(tmp_path / "lib"))
    gdir = Library(tmp_path / "lib").game_dir(rec.id)
    assert (gdir / "RPG_RT.ldb").is_file() and (gdir / "RPG_RT.ini").is_file()
    assert not (gdir / "index.json").exists() and not list(gdir.rglob("*.wasm")) and not list(gdir.rglob("*.html"))
    assert rec.title == "Guerilla Tag" and itch.verdict_for(g) == ""
    # an HTML5 game that is neither an EasyRPG web build nor a Bitsy page: a page alone can't be told apart by
    # name (Bitsy games are single pages too), so it is downloaded (small) and refused right after
    other = _zip_of({"index.html": b"<html>", "game.js": b"//", "assets/a.png": b""})
    http.blobs["https://cdn.example/tag.zip"] = other
    http.streams["https://cdn.example/tag.zip"] = lambda: FakeStream(other)
    http.calls.clear()
    with pytest.raises(UnsupportedGameError) as ei:
        itch.download_and_import(c, g, plan.uploads[0], Library(tmp_path / "lib2"))
    assert "only plays in a web browser" in str(ei.value) and [x for x in http.calls if x[0] == "STREAM"]
    assert itch.verdict_chip(itch.verdict_for(g)) == "Browser game – won't run on PSP"
    itch.remember_verdict(g, "")
    # … but a zip that plainly holds another engine is still refused before downloading
    http.blobs["https://cdn.example/tag.zip"] = _zip_of({"index.html": b"<html>", "UnityPlayer.dll": b"", "x_Data/a": b""})
    http.calls.clear()
    with pytest.raises(UnsupportedGameError):
        itch.download_and_import(c, g, plan.uploads[0], Library(tmp_path / "lib3"))
    assert not [x for x in http.calls if x[0] == "STREAM"]
    assert itch.verdict_chip(itch.verdict_for(g)) == "Unity – won't run on PSP"


# ------------------------------------------------------------------ upload choice per system (PICO-8, LÖVE)
INTO_RUINS = [  # trimmed from itch's /games/1746373/uploads (2026-11-29)
    {"id": 74, "filename": "intoruins_html.zip", "size": 561497, "type": "html", "created_at": "2024-05-07T16:36:07Z"},
    {"id": 78, "filename": "intoruins_windows.zip", "size": 1043609, "type": "default", "traits": ["p_windows"],
     "launch_targets": [{"path": "intoruins_windows/intoruins.exe", "flavor": "windows"}]},
    {"id": 76, "filename": "intoruins_osx.zip", "size": 7763060, "type": "default", "traits": ["p_osx"]},
    {"id": 75, "filename": "intoruins_linux.zip", "size": 798458, "type": "default", "traits": ["p_linux"]},
    {"id": 77, "filename": "intoruins_raspi.zip", "size": 2313214, "type": "default", "traits": ["p_linux"]},
    {"id": 81, "filename": "intoruins_offline_carts.zip", "size": 89687, "type": "other", "traits": {},
     "launch_targets": [{"path": "intoruins.p8.png", "flavor": "pico8-cart", "engine": {"engine": "pico8"}}]},
]
SOULSTICE = [
    {"id": 62, "filename": "soulstice.zip", "size": 11640275, "type": "default", "traits": ["p_windows"],
     "created_at": "2016-10-10T04:32:20Z",
     "launch_targets": [{"path": "soulstice.exe", "flavor": "windows", "engine": {"engine": "love"}}]},
    {"id": 61, "filename": "soulstice.love", "size": 9026894, "type": "default", "created_at": "2016-10-10T04:32:17Z",
     "traits": ["p_windows", "p_linux", "p_osx"], "launch_targets": [{"path": "soulstice.love", "flavor": "love"}]},
    {"id": 63, "filename": "soulstice_ost.zip", "size": 9773040, "type": "soundtrack"},
]


def test_pico8_upload_choice_prefers_carts_and_never_the_pc_versions():
    ups = [itch.parse_upload(d) for d in INTO_RUINS]
    assert itch.pick_uploads(ups)[0].filename == "intoruins_windows.zip"      # what Discover did before
    assert itch.guess_system(ups) == "pico8"                                   # itch saw carts inside one upload
    assert [u.id for u in itch.pick_uploads(ups, "pico8")] == [81, 74]
    # without itch's launch targets: the "pico-8" tag decides, a zip named for carts still comes first
    bare = [itch.parse_upload({k: v for k, v in d.items() if k != "launch_targets"}) for d in INTO_RUINS]
    assert itch.guess_system(bare) == "" and itch.guess_system(bare, ["8-bit", "pico-8"]) == "pico8"
    assert [u.id for u in itch.pick_uploads(bare, "pico8")] == [81, 74]
    assert all(itch.is_pico8_native(u) for u in bare if u.id in (75, 76, 77, 78))
    # loose carts beat zips; with only PC versions on offer they are kept (the carts come out of data.pod)
    cart = itch.parse_upload({"id": 9, "filename": "game.p8.png", "size": 30000, "type": "default"})
    assert itch.pick_uploads(bare + [cart], "pico8")[0].id == 9
    assert [u.id for u in itch.pick_uploads([bare[1]], "pico8")] == [78]
    u81 = ups[-1]
    assert itch.upload_kind(u81, "pico8") == "PICO-8 carts" and itch.upload_platform_labels(u81) == ["Cart"]
    assert itch.upload_kind(ups[1], "pico8") == "PICO-8 PC version" and "carts" in itch.recommend_reason(u81, "pico8")
    assert itch.upload_date(ups[0]) == "May 7, 2024" and itch.upload_date(ups[1]) == ""


def test_love_upload_choice_prefers_the_love_file():
    ups = [itch.parse_upload(d) for d in SOULSTICE]
    assert itch.guess_system(ups) == "love"
    assert [u.id for u in itch.pick_uploads(ups, "love")] == [61, 62]      # .love, then the fused .exe zip
    assert [u.id for u in itch.pick_uploads(ups)] == [62, 61]              # RPG Maker order is unchanged
    assert itch.upload_platform_labels(ups[1])[:3] == ["Windows", "Linux", "Mac"]
    assert itch.upload_date(ups[0]) == "Oct 10, 2016" and itch.upload_kind(ups[1], "love") == "LÖVE game file"
    assert ".love" in itch.pick_hint("love") and "Windows" in itch.pick_hint("")
    assert itch.guess_system([], ["romance", "love"]) == ""                  # "love" alone is a romance tag on itch


def test_prepare_download_reads_tags_for_the_system(tmp_path):
    bare = [{k: v for k, v in d.items() if k != "launch_targets"} for d in INTO_RUINS]
    http = FakeHttp({
        ("GET", "https://sparsegamedev.itch.io/into-ruins/data.json"): (200, {"id": 5, "tags": ["pico-8", "rpg"]}),
        ("GET", itch.API_BASE + "/games/5/uploads"): (200, {"uploads": bare}),
    })
    g = itch.ItchGame("https://sparsegamedev.itch.io/into-ruins", "Into Ruins", price_text="$0.00")
    plan = itch.prepare_download(itch.ItchClient("T", http), g)
    assert plan.system == "pico8" and [u.id for u in plan.uploads] == [81, 74] and "pico-8" in g.tags
    g2 = itch.ItchGame("https://sparsegamedev.itch.io/into-ruins", "Into Ruins", price_text="$0.00", game_id=5)
    assert itch.prepare_download(itch.ItchClient("T", http), g2, system="pico8").system == "pico8"


def test_pico8_pc_version_download_switches_to_the_carts(tmp_path, home):
    from PIL import Image  # noqa: F401  (rom_to_png needs Pillow)
    from pspurp.core.systems import webexport
    rom = bytearray(webexport.ROM_SIZE)
    code = b"--iNTO rUINS\n--BY ERIC\nload('intoruins_main')\n"
    rom[0x4300:0x4300 + len(code)] = code
    main = bytearray(webexport.ROM_SIZE)
    carts = _zip_of({"intoruins.p8.png": webexport.rom_to_png(bytes(rom)),
                     "intoruins_main.p8.png": webexport.rom_to_png(bytes(main))})
    win = _zip_of({"intoruins_windows/intoruins.exe": b"MZ", "intoruins_windows/data.pod": b"CPODD",
                   "intoruins_windows/SDL2.dll": b"MZ"})
    base = itch.API_BASE
    http = RangeHttp({
        ("GET", base + "/games/5/uploads"): (200, {"uploads": INTO_RUINS}),
        ("GET", base + "/uploads/78/download"): (200, {"url": "https://cdn.example/win.zip"}),
        ("GET", base + "/uploads/81/download"): (200, {"url": "https://cdn.example/carts.zip"}),
    }, blobs={"https://cdn.example/win.zip": win, "https://cdn.example/carts.zip": carts})
    http.streams["https://cdn.example/carts.zip"] = lambda: FakeStream(carts)
    c = itch.ItchClient("T", http)
    g = itch.ItchGame("https://sparsegamedev.itch.io/into-ruins", "Into Ruins", price_text="$0.00", game_id=5)
    windows = itch.parse_upload(INTO_RUINS[1])
    lib = Library(tmp_path / "lib")
    rec = itch.download_and_import(c, g, windows, lib)
    assert rec.system == "pico8" and rec.source == "itch.io: intoruins_offline_carts.zip" and rec.rom == "intoruins.p8.png"
    assert (lib.game_dir(rec.id) / "intoruins_main.p8.png").is_file()
    assert not [x for x in http.calls if x[0] == "STREAM" and "win.zip" in x[1]]


# ------------------------------------------------------------------ itch's own search (signed in)
def _search_http():
    api = itch.API_BASE
    return FakeHttp({
        ("GET", api + "/search/games"): (200, {"per_page": 50, "page": 1, "games": [
            {"id": 1, "url": "https://a.itch.io/dank-tomb", "title": "Dank Tomb", "min_price": 0, "type": "default"},
            {"id": 2, "url": "https://b.itch.io/cart-only", "title": "Cart Only", "min_price": 0},
            {"id": 3, "url": "https://c.itch.io/shooter", "title": "Shooter", "min_price": 500},
            {"id": 4, "url": "https://d.itch.io/late", "title": "Late", "min_price": 0},
        ]}),
        ("GET", "https://a.itch.io/dank-tomb/data.json"): (200, {"id": 1, "tags": ["pico-8", "roguelike"]}),
        ("GET", "https://b.itch.io/cart-only/data.json"): (200, {"id": 2, "tags": ["retro"]}),
        ("GET", api + "/games/2/uploads"): (200, {"uploads": [{"id": 9, "filename": "cart.p8.png"}]}),
        ("GET", "https://c.itch.io/shooter/data.json"): (200, {"id": 3, "tags": ["3d", "fps"]}),
        ("GET", api + "/games/3/uploads"): (200, {"uploads": [{"id": 8, "filename": "shooter.zip", "p_windows": True,
                                                               "launch_targets": [{"engine": {"engine": "unity"}}]}]}),
    })


def test_search_runnable_splits_results_and_caches_tags(home):
    http = _search_http()
    client = itch.ItchClient("TOK", http)
    slept = []
    res = itch.search_runnable(client, "dank", max_lookups=6, sleep=slept.append)
    search_call = next(c for c in http.calls if c[1].startswith(itch.API_BASE + "/search/games"))
    assert search_call[2] == {"query": "dank", "page": 1}
    assert [g.title for g in res.runnable] == ["Dank Tomb", "Cart Only"]   # tags, then the files itch scanned
    assert res.runnable[0].tags == ["pico-8", "roguelike"] and res.runnable[0].game_id == 1
    assert [g.title for g in res.hidden] == ["Shooter"]
    assert [g.title for g in res.unchecked] == ["Late"]   # data.json 404: not judged
    assert slept and all(s == itch.SEARCH_LOOKUP_DELAY for s in slept)   # one lookup at a time, spaced out
    lookups = [c for c in http.calls if "data.json" in c[1] or "/uploads" in c[1]]
    assert len(lookups) == 6
    # a second search uses the cached verdicts: no lookups for the games already judged
    http.calls.clear()
    res2 = itch.search_runnable(client, "dank", max_lookups=6, sleep=lambda s: None)
    assert [g.title for g in res2.runnable] == ["Dank Tomb", "Cart Only"] and res2.runnable[0].tags[0] == "pico-8"
    assert [c[1] for c in http.calls if "data.json" in c[1]] == ["https://d.itch.io/late/data.json"]


def test_search_runnable_lookup_budget_and_cancel(home):
    from pspurp.core import CancelToken, Cancelled
    http = _search_http()
    client = itch.ItchClient("TOK", http)
    res = itch.search_runnable(client, "x", max_lookups=1, sleep=lambda s: None)
    assert [g.title for g in res.runnable] == ["Dank Tomb"]
    assert [g.title for g in res.unchecked] == ["Cart Only", "Shooter", "Late"]
    assert len([c for c in http.calls if "data.json" in c[1] or "/uploads" in c[1]]) == 1
    tok = CancelToken()
    tok.cancel()
    with pytest.raises(Cancelled):
        itch.search_runnable(client, "y", cancel=tok, sleep=lambda s: None)
    # a sign-in itch no longer accepts is reported as such
    http.routes[("GET", itch.API_BASE + "/search/games")] = (401, b"{}")
    with pytest.raises(itch.ItchAuthError):
        itch.search_runnable(client, "z")


def test_runnable_system_tags_and_uploads():
    assert itch.runnable_system(["RPG Maker 2003"]) == "RPG Maker 2003"
    assert itch.runnable_system(["gb-studio"]) == "Game Boy"
    assert itch.runnable_system(["nesmaker"]) == "NES"
    assert itch.runnable_system(["horror"]) == ""
    assert itch.runnable_system((), [itch.Upload(id=1, filename="game.gba")]) == "Game Boy Advance"
    assert itch.runnable_system((), [itch.Upload(id=1, filename="game.zip", engines=["love"])]) == "LÖVE"
    assert itch.runnable_system((), [itch.Upload(id=1, filename="game.zip")]) == ""


# ------------------------------------------------------------------ PICO-8 icons: itch cover, real label, title card
def _png(colour=(10, 120, 200), size=(64, 64)) -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, "PNG")
    return out.getvalue()


def _labelled_cart(rom: bytes) -> bytes:
    from PIL import Image, ImageDraw
    from pspurp.core.systems import webexport
    label = Image.new("RGB", (128, 128), (29, 43, 83))
    ImageDraw.Draw(label).rectangle((30, 30, 90, 60), fill=(255, 0, 77))
    return webexport.rom_to_png(rom, label)


def test_pico8_from_itch_takes_the_cover_over_the_label(tmp_path, home):
    from pspurp.core.systems import webexport
    rom = bytearray(webexport.ROM_SIZE)
    code = b"--wILLO\n--BY HAUNTPUN\n"
    rom[0x4300:0x4300 + len(code)] = code
    carts = _zip_of({"willo.p8.png": _labelled_cart(bytes(rom))})
    base = itch.API_BASE
    http = RangeHttp({
        ("GET", base + "/games/7/uploads"): (200, {"uploads": [{"id": 70, "filename": "willo.zip", "size": len(carts)}]}),
        ("GET", base + "/uploads/70/download"): (200, {"url": "https://cdn.example/willo.zip"}),
        ("GET", "https://img.itch.zone/willo.png"): (200, _png()),
    }, blobs={"https://cdn.example/willo.zip": carts})
    http.streams["https://cdn.example/willo.zip"] = lambda: FakeStream(carts)
    g = itch.ItchGame("https://hauntpun.itch.io/willo", "Willo", price_text="$0.00", game_id=7,
                      cover_url="https://img.itch.zone/willo.png")
    lib = Library(tmp_path / "lib")
    rec = itch.download_and_import(itch.ItchClient("T", http), g, itch.parse_upload({"id": 70, "filename": "willo.zip"}), lib)
    assert rec.system == "pico8"
    assert rec.icon_source.endswith("cover.png") and rec.background_source.endswith("cover.png")
    from PIL import Image
    assert Image.open(lib.icon0_path(rec.id)).convert("RGB").getpixel((72, 40)) == (10, 120, 200)


def test_sprite_sheet_icons_are_replaced_and_the_cover_fetched_at_the_next_sync(tmp_path, home):
    """A PICO-8 game imported before the fix: its icon was cut from a rebuilt cart whose label is the sprite sheet."""
    from PIL import Image
    from pspurp.core.systems import webexport
    from pspurp.core.systems.pico8 import LABEL_BOX
    rom = bytearray(webexport.ROM_SIZE)
    for i in range(0x2000):
        rom[i] = (i * 7) % 256                    # a busy sprite sheet
    code = b"--wILLO\n"
    rom[0x4300:0x4300 + len(code)] = code
    src = tmp_path / "willo.p8.png"
    src.write_bytes(webexport.rom_to_png(bytes(rom)))
    lib = Library(tmp_path / "lib")
    from pspurp.core import import_game
    rec = import_game(src, lib)
    gdir = lib.game_dir(rec.id)
    # what the old rebuild wrote: the sprite sheet drawn as the label, and the icon cut from it
    old = Image.open(gdir / "willo.p8.png").convert("RGBA")
    sheet = webexport.sprite_sheet_image(bytes(rom)).convert("RGBA")
    px, spx = old.load(), sheet.load()
    for y in range(128):
        for x in range(128):
            r, g_, b, a = px[16 + x, 24 + y]
            sr, sg, sb, _ = spx[x, y]
            px[16 + x, 24 + y] = ((sr & 0xFC) | (r & 3), (sg & 0xFC) | (g_ & 3), (sb & 0xFC) | (b & 3), a)
    old.save(gdir / "willo.p8.png")
    assert rec.sys.placeholder_image(gdir, "willo.p8.png")
    assert rec.sys.title_screen(gdir) is None
    from pspurp.core import images
    images.make_icon0(sheet).save(lib.icon0_path(rec.id))
    images.make_pic1(sheet).save(lib.pic1_path(rec.id))
    rec.icon_source = rec.background_source = "willo.p8.png"
    rec.itch_url = "https://hauntpun.itch.io/willo"
    lib.save()
    stamp_before = lib.branding_hash(rec.id)
    lib2 = Library(tmp_path / "lib")                       # next start: title card now, the cover at the next sync
    r2 = lib2.get(rec.id)
    assert r2.icon_source == "" and r2.background_source == "" and r2.cover_pending
    assert lib2.branding_hash(rec.id) != stamp_before      # the PSP copy shows as needing an update
    http = FakeHttp({
        ("GET", "https://hauntpun.itch.io/willo/data.json"): (200, {"id": 7, "cover_image": "https://img.itch.zone/c.png"}),
        ("GET", "https://img.itch.zone/c.png"): (200, _png((200, 30, 30))),
    })
    assert itch.fetch_pending_covers(lib2, http) == [rec.id]
    r2 = lib2.get(rec.id)
    assert r2.icon_source.endswith("cover.png") and not r2.cover_pending
    assert Image.open(lib2.icon0_path(rec.id)).convert("RGB").getpixel((72, 40)) == (200, 30, 30)
    assert itch.fetch_pending_covers(lib2, FakeHttp(offline=True)) == []    # nothing left to fetch
    lib3 = Library(tmp_path / "lib")                       # and it stays: the cover is no placeholder
    assert lib3.get(rec.id).icon_source.endswith("cover.png")
    assert LABEL_BOX == (16, 24, 144, 152)


def test_pending_cover_is_tried_once(tmp_path, home):
    lib = Library(tmp_path / "lib")
    from pspurp.core import import_game
    from pspurp.core.systems import webexport
    src = tmp_path / "x.p8.png"
    src.write_bytes(webexport.rom_to_png(bytes(webexport.ROM_SIZE)))
    rec = import_game(src, lib)
    assert rec.icon_source == ""                               # an empty label: a title card, not the cart
    rec.cover_pending, rec.itch_url = True, "https://a.itch.io/x"
    assert itch.fetch_pending_covers(lib, FakeHttp(offline=True)) == []
    assert not lib.get(rec.id).cover_pending and lib.get(rec.id).icon_source == ""


def test_browser_only_tic80_game_offers_its_embedded_cart():
    idx = "https://html-classic.itch.zone/html/17999755/index.html"
    http = FakeHttp({
        ("GET", "https://dev.itch.io/tic"): (200, f'<iframe src="{idx}?v=1"></iframe>'.encode()),
        ("GET", idx): (200, b'<script src="tic80.js"></script><script>Module.arguments=["cart.tic"]</script>'),
    })
    u = itch.embedded_cart_upload("https://dev.itch.io/tic", http)
    assert u is not None and u.ext == ".tic" and u.direct_url == "https://html-classic.itch.zone/html/17999755/cart.tic"
    assert itch.pick_uploads([u], "tic80") == [u]
    assert itch.ItchClient("t", http).download_url(u) == u.direct_url      # no itch API call for it
    # a page without an embedded TIC-80 player offers nothing
    http.routes[("GET", idx)] = (200, b"<canvas></canvas><script src='godot.js'></script>")
    assert itch.embedded_cart_upload("https://dev.itch.io/tic", http) is None


@pytest.mark.parametrize("raw,want", [("..", "upload-2.zip"), ("", "upload-2.zip"), ("a\\..\\evil.zip", "evil.zip"),
                                      ("dir/x.zip", "x.zip"), ('we:ird?.zip', "we_ird_.zip")])
def test_download_upload_server_filename_is_sanitised(tmp_path, raw, want):
    data = b"x" * 1000
    http = _download_http(tmp_path, data)
    c = itch.ItchClient("T", http)
    g = itch.ItchGame("https://dev.itch.io/pocket-quest", "Pocket Quest", game_id=100)
    out = itch.download_upload(c, g, itch.Upload(2, raw, size=len(data)), tmp_path / "dl",
                               url="https://cdn.example/PocketQuest.zip")
    assert out.parent == tmp_path / "dl" and out.name == want and out.read_bytes() == data


def test_search_runnable_engine_known_elsewhere(home, monkeypatch):
    """A game whose itch page names no engine (Slay the Princess – The Pristine Cut: no "Made with", no engine tag,
    itch's file scan doesn't know Ren'Py) is runnable when the library or a shared verdict knows its engine."""
    from pspurp.core.compat_cache import Verdict
    monkeypatch.setattr(itch, "experimental_on", lambda: True)
    http = _search_http()
    client = itch.ItchClient("TOK", http)
    asked = []

    def verdicts(paths, ids):
        asked.append((list(paths), list(ids)))
        return {"c/shooter": [Verdict("c/shooter", 3, "renpy", 1, 0, "a", "MOSTLY", [], 1, 0)]}
    res = itch.search_runnable(client, "dank", max_lookups=6, sleep=lambda s: None, verdicts=verdicts)
    assert [g.title for g in res.runnable] == ["Dank Tomb", "Cart Only", "Shooter"] and not res.hidden
    assert asked == [(["c/shooter"], [3])]
    # the library knows it (by page or id): no verdict request at all
    asked.clear()
    for known in ({"https://c.itch.io/shooter": "Ren'Py"}, {"id:3": "EasyRPG"}):
        res = itch.search_runnable(client, "dank", sleep=lambda s: None, known=known, verdicts=verdicts)
        assert "Shooter" in [g.title for g in res.runnable] and not asked
    # Ren'Py only counts with the experimental sources on; an engine PSPURP can't run stays hidden; server down = hidden
    monkeypatch.setattr(itch, "experimental_on", lambda: False)
    assert [g.title for g in itch.search_runnable(client, "dank", sleep=lambda s: None, verdicts=verdicts).hidden] == ["Shooter"]
    monkeypatch.setattr(itch, "experimental_on", lambda: True)
    res = itch.search_runnable(client, "dank", sleep=lambda s: None, known={"id:3": "Unity"})
    assert [g.title for g in res.hidden] == ["Shooter"]

    def down(paths, ids):
        raise OSError("down")
    assert [g.title for g in itch.search_runnable(client, "dank", sleep=lambda s: None, verdicts=down).hidden] == ["Shooter"]
