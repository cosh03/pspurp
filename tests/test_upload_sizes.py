"""Download sizes on Discover cards: the disk cache, the shared upload choice, the lookup (no network)."""
import json

import pytest

from pspurp.core import itch, upload_sizes
from pspurp.core.upload_sizes import SizeCache

from test_itch import FakeHttp

DAY = 24 * 3600


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


# ------------------------------------------------------------------ disk cache
def test_cache_round_trip_survives_a_new_instance(tmp_path):
    clock = Clock()
    f = tmp_path / "c" / "sizes.json"
    SizeCache(f, clock=clock).store("a|", 1234567)
    again = SizeCache(f, clock=clock)
    assert again.lookup("a|") == (True, 1234567)
    assert again.lookup("missing|") == (False, None)
    assert json.loads(f.read_text())["a|"]["size"] == 1234567


def test_cache_entries_expire_after_seven_days(tmp_path):
    clock = Clock()
    c = SizeCache(tmp_path / "s.json", clock=clock)
    c.store("a|", 500)
    clock.t += 7 * DAY - 1
    assert c.lookup("a|") == (True, 500)
    clock.t += 2
    assert c.lookup("a|") == (False, None)
    assert upload_sizes.SIZE_TTL == 7 * DAY


def test_negative_entries_are_kept_briefly(tmp_path):
    clock = Clock()
    f = tmp_path / "s.json"
    c = SizeCache(f, clock=clock)
    c.store("none|", None)
    c.store("zero|", 0)                      # itch's "size 0" is no size, never "0 B"
    assert c.lookup("none|") == (True, None) and c.lookup("zero|") == (True, None)
    assert SizeCache(f, clock=clock).lookup("none|") == (True, None)
    clock.t += upload_sizes.NO_SIZE_TTL + 1
    assert c.lookup("none|") == (False, None)
    assert upload_sizes.NO_SIZE_TTL < upload_sizes.SIZE_TTL


def test_cache_prunes_stale_entries_and_tolerates_junk(tmp_path):
    clock = Clock()
    f = tmp_path / "s.json"
    f.write_text("not json")
    c = SizeCache(f, clock=clock)
    assert c.lookup("a|") == (False, None)
    c.store("old|", 9)
    clock.t += 8 * DAY
    c.store("new|", 10)
    assert set(json.loads(f.read_text())) == {"new|"}


def test_rate_limiter_spaces_requests():
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    lim = upload_sizes.RateLimiter(0.25, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        lim.wait()
    assert slept == [0.25, 0.25]


# ------------------------------------------------------------------ the same upload as a download
def U(id, filename, size=1000, **kw):
    return {"id": id, "filename": filename, "size": size, **kw}


CASES = [
    # (uploads, tags, list system) -> the download's first pick
    ([U(1, "game-demo.zip", 50, demo=True, p_windows=True), U(2, "game.zip", 900, p_windows=True),
      U(3, "game-mac.zip", 990, p_osx=True), U(4, "ost.zip", 5000, type="soundtrack")], [], ""),
    ([U(1, "web.zip", 3_000_000, type="html"), U(2, "readme.txt", 10)], [], ""),          # browser-only zip
    ([U(1, "game_windows.zip", 9_000_000, p_windows=True), U(2, "game.p8.png", 20_000),
      U(3, "game_html.zip", 400_000, type="html")], ["pico-8"], ""),
    ([U(1, "game_html.zip", 400_000, type="html"), U(2, "game_win.zip", 8_000_000, p_windows=True)], [], "pico8"),
    ([U(1, "game.love", 2_000_000), U(2, "game-win.zip", 6_000_000, p_windows=True),
      U(3, "web.zip", 3_000_000, type="html")], [], "love"),
    ([U(1, "cart.tic", 0), U(2, "web.zip", 300_000, type="html")], ["tic-80"], ""),
    ([U(1, "Ags-Game-Linux.tar.gz", 70_000, p_linux=True), U(2, "AgsGame.zip", 60_000, p_windows=True),
      U(3, "web.zip", 30_000, type="html")], ["adventure game studio"], ""),
]


@pytest.mark.parametrize("ups, tags, system", CASES)
def test_preferred_upload_is_the_download_pick(ups, tags, system):
    http = FakeHttp({
        ("GET", "https://dev.itch.io/g/data.json"): (200, {"id": 7, "tags": tags}),
        ("GET", itch.API_BASE + "/games/7/uploads"): (200, {"uploads": ups}),
    })
    client = itch.ItchClient("T", http)
    plan = itch.prepare_download(client, itch.ItchGame("https://dev.itch.io/g", "G", price_text="$0.00"),
                                 system=system)
    parsed = [itch.parse_upload(u) for u in ups]
    best = itch.preferred_upload(parsed, tags, system)
    assert plan.uploads and best is not None and best.id == plan.uploads[0].id

    game = itch.ItchGame("https://dev.itch.io/g", "G", price_text="$0.00")
    size = upload_sizes.lookup_size(client, game, system)
    assert size == (best.size or None)
    assert game.game_id is None and game.tags == []        # the lookup leaves the shared game object alone


def test_no_usable_upload_means_no_size():
    http = FakeHttp({("GET", itch.API_BASE + "/games/7/uploads"): (200, {"uploads": [U(1, "ost.zip", type="soundtrack")]})})
    game = itch.ItchGame("https://dev.itch.io/g", "G", price_text="$0.00", game_id=7)
    assert itch.preferred_upload([], ()) is None
    assert upload_sizes.lookup_size(itch.ItchClient("T", http), game) is None
    assert [c[1] for c in http.calls] == [itch.API_BASE + "/games/7/uploads"]      # id known: no data.json


def test_cache_key_follows_url_and_system():
    assert upload_sizes.cache_key("https://Dev.itch.io/G/", "pico8") == "https://dev.itch.io/g|pico8"
    assert upload_sizes.cache_key("https://dev.itch.io/g") != upload_sizes.cache_key("https://dev.itch.io/g", "love")


# ------------------------------------------------------------------ the cards (offscreen, fake itch)
class SizedHttp(FakeHttp):
    """The feed from test_ui, plus data.json / uploads for every game: a 1.5 MB zip each."""

    def _route(self, method, url, params=None, data=None):
        base = url.split("?")[0]
        if base.endswith("/data.json"):
            self.calls.append((method, url, params, data))
            return itch.Response(200, json.dumps({"id": 1000 + len(self.calls), "tags": []}).encode(),
                                 {"content-type": "application/json"}, url)
        if base.startswith(itch.API_BASE + "/games/") and base.endswith("/uploads"):
            self.calls.append((method, url, params, data))
            ups = {"uploads": [U(1, "game.zip", 1_572_864, p_windows=True), U(2, "web.zip", 9, type="html")]}
            return itch.Response(200, json.dumps(ups).encode(), {"content-type": "application/json"}, url)
        return super()._route(method, url, params, data)


def test_cards_show_the_download_size_once_known(qapp, qtbot, tmp_path, monkeypatch):
    from test_ui import _feed_http
    from pspurp.core import Library, Settings
    from pspurp.ui import theme
    from pspurp.ui.context import AppContext
    from pspurp.ui.discover_page import DiscoverPage, GameCardDelegate, ROLE_GAME
    from PySide6.QtGui import QFontMetrics
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PSPURP_ITCH_CLIENT_ID", raising=False)
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.extra["discover_engines"] = ["easyrpg"]
    ctx = AppContext(s, Library(tmp_path / "lib"))
    http = SizedHttp(_feed_http().routes)
    ctx.itch_http = http
    ctx.itch_token = "TOK"
    ctx.itch_user = itch.ItchUser(1, "me")       # no sign-in check thread
    page = DiscoverPage(ctx)
    page.sizes.limiter.gap = 0.0
    qtbot.addWidget(page)
    page.resize(1100, 700)
    page.show()
    qtbot.waitUntil(lambda: page.model.rowCount() == 36, timeout=10000)
    g = page.proxy.index(0, 0).data(ROLE_GAME)
    key = page.sizes.key_for(g)
    qtbot.waitUntil(lambda: page.sizes.known.get(key) == 1_572_864, timeout=10000)
    assert upload_sizes.SizeCache().lookup(key) == (True, 1_572_864)
    fm = QFontMetrics(page.font())
    assert GameCardDelegate.subtitle(g, page.model.size_for(g), fm, 400).endswith(" · 1.5 MB")
    assert GameCardDelegate.subtitle(g, None, fm, 400) == f"by {g.author}"
    # only cards on screen are looked up: far fewer than the 36 games
    qtbot.wait(300)
    looked_up = {c[1] for c in http.calls if c[1].endswith("/uploads")}
    assert 0 < len(looked_up) < 36
    page.sizes.queue.clear()
    page.sizes.pool.waitForDone(5000)
    qtbot.waitUntil(lambda: page._job is None and page._api_job is None, timeout=5000)
