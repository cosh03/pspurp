"""Community client (core/community.py) against a fake server, and the Community / Support pages offscreen."""
import json
import os
import stat
import sys

import pytest

from pspurp.core import community
from pspurp.core.community import CommunityClient, CommunityError
from pspurp.core.lists import GameList, GameRef

ITCH_TOKEN = "itch-secret-token"


class FakeServer:
    """A tiny stand-in for pspurp-community: enough state for the client and the pages."""

    def __init__(self):
        self.calls = []
        self.offline = False
        self.joined = False
        self.admin = False
        self.lists = {
            "a" * 16: {"id": "a" * 16, "name": "Spooky picks", "description": "Short horror games",
                       "owner": {"username": "alice", "display_name": "Alice"}, "game_count": 2, "like_count": 5,
                       "liked_by_me": False, "covers": [],
                       "games": [{"itch_game_id": 1, "itch_url": "https://dev.itch.io/alpha", "title": "Alpha Quest",
                                  "cover_url": ""},
                                 {"itch_game_id": 2, "itch_url": "https://x.itch.io/ghost", "title": "Ghost",
                                  "cover_url": ""}]},
        }
        self.mine = {}
        self.roadmap = [{"id": 1, "title": "Global chat", "description": "Talk with other players", "status": "planned",
                         "like_count": 3, "liked_by_me": False}]
        self.reports = []

    def __call__(self, method, url, headers, data):
        if self.offline:
            raise OSError("no network")
        path = url.split("pspurp.test", 1)[1]
        body = json.loads(data) if data else None
        self.calls.append((method, path, headers.get("Authorization", ""), body))
        auth = headers.get("Authorization") == "Bearer v1.session"
        me = {"user": {"id": 7, "username": "cosh03", "display_name": "cosh"}, "joined": self.joined,
              "admin": self.admin, "can_publish_after": 0}

        def ok(d, status=200):
            return status, json.dumps(d).encode()

        def err(status, code, message):
            return status, json.dumps({"error": code, "message": message}).encode()

        if path == "/auth/itch":
            if body.get("key") != ITCH_TOKEN:
                return err(401, "itch_rejected", "itch.io didn't accept that key.")
            return ok({"token": "v1.session", **me})
        if path.startswith("/lists?") and method == "GET":
            items = [{k: v for k, v in x.items() if k != "games"} for x in self.lists.values()]
            return ok({"items": items, "more": False})
        if path.startswith("/lists/") and method == "GET" and path.count("/") == 2:
            x = self.lists.get(path.split("/")[2])
            return ok(x) if x else err(404, "not_found", "That list isn't shared any more.")
        if path == "/roadmap":
            return ok({"items": self.roadmap})
        if path == "/support":
            return ok({"donate_links": [], "message": ""})
        if path == "/report":
            self.reports.append(body)
            return ok({"id": "r" * 16}, 201)
        if not auth:
            return err(401, "signed_out", "Please sign in with itch.io first.")
        if path == "/me":
            return ok(me)
        if path == "/profile/join":
            self.joined = True
            return ok({**me, "joined": True})
        if path == "/profile/leave":
            self.joined = False
            return ok({**me, "joined": False})
        if path == "/my/lists":
            return ok({"items": list(self.mine.values())})
        if path == "/lists" and method == "PUT":
            if not self.joined:
                return err(403, "not_joined", "Join the community first.")
            sid = self.mine.get(body["client_id"], {}).get("id", "b" * 16)
            self.mine[body["client_id"]] = {"id": sid, "client_id": body["client_id"], "like_count": 0}
            return ok({"id": sid}, 201)
        if path.startswith("/lists/") and path.endswith("/like"):
            x = self.lists[path.split("/")[2]]
            on = method == "POST"
            if on != x["liked_by_me"]:
                x["like_count"] += 1 if on else -1
            x["liked_by_me"] = on
            return ok({"liked": on, "like_count": x["like_count"]})
        if path.startswith("/lists/") and method == "DELETE":
            self.mine = {k: v for k, v in self.mine.items() if v["id"] != path.split("/")[2]}
            return ok({"ok": True})
        if path.startswith("/roadmap/") and path.endswith("/like"):
            it = self.roadmap[0]
            on = method == "POST"
            if on != it["liked_by_me"]:
                it["like_count"] += 1 if on else -1
            it["liked_by_me"] = on
            return ok({"liked": on, "like_count": it["like_count"]})
        if path == "/auth/logout":
            return ok({"ok": True})
        return err(404, "not_found", "Nothing here.")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.fixture
def server():
    return FakeServer()


def client(server, token=None):
    return CommunityClient(token, transport=server, base_url="https://pspurp.test")


# ---------------------------------------------------------------- core
def test_sign_in_stores_only_the_session(home, server):
    c = client(server)
    me = c.sign_in(ITCH_TOKEN)
    assert me.username == "cosh03" and not me.joined
    saved = community.token_file().read_text()
    assert "v1.session" in saved and ITCH_TOKEN not in saved
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(community.token_file()).st_mode) == 0o600
    assert community.load_token() == "v1.session"
    # the itch token went only to /auth/itch, in the body, never as a header
    assert [p for m, p, a, b in server.calls if b and ITCH_TOKEN in json.dumps(b)] == ["/auth/itch"]
    assert all(ITCH_TOKEN not in a for _m, _p, a, _b in server.calls)
    c.sign_out()
    assert community.load_token() is None


def test_me_signs_in_again_when_the_session_expired(home, server):
    c = client(server, token="v1.expired")
    me = c.me(itch_token=ITCH_TOKEN)
    assert me.username == "cosh03" and c.token == "v1.session"
    with pytest.raises(CommunityError) as e:
        client(server).me(itch_token=None)
    assert e.value.signed_out


def test_offline_and_server_errors_are_friendly(home, server):
    server.offline = True
    with pytest.raises(CommunityError) as e:
        client(server).browse()
    assert e.value.code == "offline" and "internet" in str(e.value)
    server.offline = False
    with pytest.raises(CommunityError) as e:
        client(server).get_list("f" * 16)
    assert "isn't shared" in str(e.value) and e.value.status == 404
    c = CommunityClient(transport=lambda *a: (502, b"<html>bad gateway</html>"), base_url="https://pspurp.test")
    with pytest.raises(CommunityError) as e:
        c.browse()
    assert "server had a problem" in str(e.value)


def test_publish_sends_only_itch_games(home, server):
    c = client(server)
    c.sign_in(ITCH_TOKEN)
    c.join()
    gl = GameList(id="l1", name="Mine", description="d", games=[
        GameRef(itch_game_id=3, itch_url="https://a.itch.io/b", title="B", cover_url="https://img.itch.zone/b.png"),
        GameRef(library_id="local-only", title="Homebrew")])
    sid = c.publish(gl)
    sent = [b for m, p, _a, b in server.calls if p == "/lists" and m == "PUT"][0]
    assert sent["client_id"] == "l1" and [g["title"] for g in sent["games"]] == ["B"]
    assert c.my_lists()["l1"]["id"] == sid
    c.unpublish(sid)
    assert c.my_lists() == {}
    with pytest.raises(CommunityError):
        c.publish(GameList(id="l2", name="Empty", games=[GameRef(library_id="x")]))


def test_browse_get_like_and_roadmap(home, server):
    c = client(server)
    c.sign_in(ITCH_TOKEN)
    items, more = c.browse("liked")
    assert items[0].name == "Spooky picks" and items[0].owner_name == "Alice" and not more
    sl = c.get_list(items[0].id)
    assert [g.title for g in sl.games] == ["Alpha Quest", "Ghost"] and sl.games[0].itch_url == "https://dev.itch.io/alpha"
    assert c.like_list(sl.id, True) == 6
    rm = c.roadmap()
    assert rm[0].status_name == "Planned"
    assert c.like_roadmap(rm[0].id, True) == 4


def test_gather_report_fits_the_limit(home, tmp_path):
    card = tmp_path / "card"
    base = card / "PSP" / "GAME" / "PSPURP"
    base.mkdir(parents=True)
    (base / "device.json").write_text('{"model": "PSP-1000"}')
    (base / "launcher.log").write_text("x" * 100_000)
    b = community.gather_report(card, None)
    assert '"PSP-1000"' in b.device_report
    assert "launcher.log" in b.logs and b.size < community.MAX_REPORT_BYTES
    assert any("Device report" in n for n in b.notes)
    assert community.gather_report(None, None).size == 0


# ---------------------------------------------------------------- UI
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")


@pytest.fixture
def ctx(home, qapp, server):
    from pspurp.core import Library, Settings
    from pspurp.ui import theme
    from pspurp.ui.context import AppContext
    from test_itch import FakeHttp
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(home / "lib")
    s.check_updates = False
    s.save()
    c = AppContext(s, Library(home / "lib"))
    c.itch_http = FakeHttp()
    c.itch_token = ITCH_TOKEN
    c.community = client(server)
    return c


def test_community_page_join_browse_like_and_add_all(ctx, server, qtbot, monkeypatch):
    from pspurp.ui.community_page import CommunityPage, ListRow
    ctx.settings.extra["community_lists_view"] = "list"
    page = CommunityPage(ctx)
    qtbot.addWidget(page)
    page.resize(1000, 700)
    page.show()
    qtbot.waitUntil(lambda: bool(page.findChildren(ListRow)), timeout=5000)
    assert page.join_card.isVisible() and "cosh03" in page.join_text.text()
    row = page.findChildren(ListRow)[0]
    # liking before joining asks to join first and changes nothing
    row.heart.click()
    assert not row.heart.isChecked() and server.lists["a" * 16]["like_count"] == 5
    page.join_btn.click()
    qtbot.waitUntil(lambda: not page.join_card.isVisible(), timeout=5000)
    assert server.joined
    qtbot.waitUntil(lambda: bool(page.findChildren(ListRow)) and page.findChildren(ListRow)[0].isVisible(), timeout=5000)
    _live_rows(page)[0].heart.click()
    # a refresh still on its way may rebuild the rows: the answer reaches whichever row shows the list then
    qtbot.waitUntil(lambda: _live_rows(page)[0].heart.text() == "6", timeout=5000)
    assert server.lists["a" * 16]["like_count"] == 6
    # open it and copy it into my lists
    page.open_list("a" * 16)
    qtbot.waitUntil(lambda: page.stack.currentIndex() == 1, timeout=5000)
    assert page.d_name.text() == "Spooky picks"
    from PySide6.QtWidgets import QDialog
    from pspurp.ui import widgets

    def answer(dlg):
        assert dlg.windowTitle() == "Copy to my lists" and dlg.edit.text() == "Spooky picks"
        dlg.edit.setText("Spooky copy")
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(widgets.TextPrompt, "exec", answer)
    assert page.add_all_btn.text() == "Copy to my lists"
    copied = []
    page.list_copied.connect(copied.append)
    page.add_all()
    copy = [gl for gl in ctx.lists.lists if gl.name == "Spooky copy"][0]
    assert [g.title for g in copy.games] == ["Alpha Quest", "Ghost"]
    assert copied == [copy.id] and copy.description.endswith("shared list on the PSPURP community)")
    assert "Copied 2 games" in page.notice.text.text()


def _live_rows(page):
    """The browse rows in the page's layout now (rows of an older fill wait for deleteLater)."""
    items = (page.rows.itemAt(i).widget() for i in range(page.rows.count()))
    return [w for w in items if w is not None]


def test_like_answer_reaches_rows_rebuilt_meanwhile(ctx, server, qtbot):
    """A refresh that rebuilds the rows while a like is on its way: the new row gets the count, the deleted
    button is never touched (it raised 'Internal C++ object (HeartButton) already deleted')."""
    import shiboken6
    from pspurp.core import community
    from pspurp.ui.community_page import CommunityPage, ListRow
    server.joined = True
    ctx.settings.extra["community_lists_view"] = "list"
    ctx.community_me = community.Me(7, "cosh03", "cosh", True, False)
    page = CommunityPage(ctx)
    qtbot.addWidget(page)
    page.resize(1000, 700)
    page.show()
    qtbot.waitUntil(lambda: bool(_live_rows(page)) and page.status.text() == "", timeout=5000)
    old = _live_rows(page)[0]
    old.heart.click()
    assert not old.heart.isEnabled()                    # in flight
    page._fill()                                         # rebuilt before the answer arrives
    new = _live_rows(page)[0]
    assert not new.heart.isEnabled()                    # still in flight: no second request from the new row
    qtbot.waitUntil(lambda: not shiboken6.isValid(old), timeout=5000)
    qtbot.waitUntil(lambda: new.heart.text() == "6", timeout=5000)
    assert new.heart.isChecked() and new.heart.isEnabled()
    assert page.items[0].like_count == 6 and page.items[0].liked_by_me
    page._fill()                                         # later rebuilds keep the new count
    qtbot.waitUntil(lambda: _live_rows(page)[0] is not new, timeout=5000)
    assert _live_rows(page)[0].heart.text() == "6" and isinstance(_live_rows(page)[0], ListRow)


def test_stale_browse_answer_is_dropped(ctx, qtbot, monkeypatch):
    """Two browses on their way (e.g. the page's reload and Join): an older answer arriving last is dropped."""
    from pspurp.core.community import SharedList
    from pspurp.ui import community_page as cp
    calls = []
    monkeypatch.setattr(cp, "_bg", lambda owner, fn, done, fail: calls.append((done, fail)))
    page = cp.CommunityPage(ctx)
    qtbot.addWidget(page)
    calls.clear()

    def lst(i):
        return SharedList.from_json({"id": str(i) * 16, "name": f"L{i}", "description": "", "game_count": 0,
                                     "like_count": i, "owner": {"username": "u", "display_name": "u"}})
    page._load(reset=True)
    page._load(reset=True)
    page._load(reset=False)                             # "more" of the newest browse
    (old_done, old_fail), (new_done, _), (more_done, _) = calls
    new_done(([lst(2)], True))
    more_done(([lst(3)], False))
    old_done(([lst(1)], False))                         # stale: dropped
    old_fail("boom")                                    # stale: no notice
    assert [x.name for x in page.items] == ["L2", "L3"] and not page.more
    assert not page.notice.isVisible() or "boom" not in page.notice.text.text()


def test_community_page_offline_is_friendly(ctx, server, qtbot):
    from pspurp.ui.community_page import CommunityPage
    server.offline = True
    page = CommunityPage(ctx)
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: page.notice.isVisible(), timeout=5000)
    assert "internet" in page.notice.text.text() and page.notice.retry.isVisible()
    assert page.notice.chip.text() == "OFFLINE"
    page.notice.show_msg("Slow down a little: try again in a minute.", "warn")   # a server answer isn't offline
    assert page.notice.chip.text() == "PROBLEM" and page.notice.chip.kind == "warn"
    page.notice.show_msg(community.OFFLINE_MSG, "warn", retry=True)
    assert page.notice.chip.text() == "OFFLINE"
    server.offline = False
    page.notice.retry.click()
    qtbot.waitUntil(lambda: not page.notice.isVisible() and page.status.text() == "", timeout=5000)


def test_share_dialog_publishes_and_unpublishes(ctx, server, qtbot, monkeypatch):
    from pspurp.ui import community_page as cp
    from pspurp.ui.community_page import ShareDialog
    server.joined = True
    gl = ctx.lists.create("To share")
    ctx.lists.add_game(gl.id, GameRef(itch_url="https://a.itch.io/b", title="B"))
    dlg = ShareDialog(ctx, ctx.lists.get(gl.id))
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: dlg.publish_btn.isEnabled(), timeout=5000)
    dlg.publish_btn.click()
    qtbot.waitUntil(lambda: dlg.unpublish_btn.isVisible() or not dlg.unpublish_btn.isHidden(), timeout=5000)
    assert gl.id in server.mine
    asked = []
    monkeypatch.setattr(cp, "confirm", lambda *a, **k: asked.append(a[1]) or False)
    dlg.unpublish_btn.click()                            # it asks first, like Leave and Delete list
    assert asked == ["Unpublish this list?"] and gl.id in server.mine and dlg.unpublish_btn.isEnabled()
    monkeypatch.setattr(cp, "confirm", lambda *a, **k: True)
    dlg.unpublish_btn.click()
    assert not dlg.unpublish_btn.isEnabled() and not dlg.publish_btn.isEnabled()   # no double click meanwhile
    qtbot.waitUntil(lambda: gl.id not in server.mine, timeout=5000)
    assert dlg.publish_btn.text() == "Publish" and dlg.publish_btn.isEnabled()


def test_share_dialog_without_itch_games_does_not_offer_publish(ctx, server, qtbot):
    from pspurp.ui.community_page import ShareDialog
    server.joined = True
    gl = ctx.lists.create("Local only")
    ctx.lists.add_game(gl.id, GameRef(title="Not on itch", library_id="nope"))
    dlg = ShareDialog(ctx, ctx.lists.get(gl.id))
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: "Other players will see" in dlg.text.text(), timeout=5000)
    assert not dlg.publish_btn.isEnabled()
    assert dlg.games_line.text().startswith("0 itch.io games will be shared")
    assert "Add itch.io games to this list to share it." in dlg.games_line.text()


def test_share_dialog_asks_to_join_first(ctx, server, qtbot):
    from pspurp.ui.community_page import ShareDialog
    dlg = ShareDialog(ctx, ctx.lists.liked)
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: "Join the community" in dlg.text.text(), timeout=5000)
    assert not dlg.publish_btn.isEnabled()
    # the step is a button right here, not "(Community page)"
    assert "Community page" not in dlg.text.text()
    assert dlg.member_btn.text() == "Join the community" and not dlg.member_btn.isHidden()
    dlg.member_btn.click()
    qtbot.waitUntil(lambda: server.joined and dlg.member_btn.isHidden(), timeout=5000)
    assert ctx.community_me.joined


def test_share_dialog_signs_in_here(ctx, server, qtbot, monkeypatch):
    from pspurp.ui import discover_page
    from pspurp.ui.community_page import ShareDialog
    ctx.itch_token = ""
    started = []
    monkeypatch.setattr(discover_page, "start_itch_login", lambda c, owner=None: started.append(owner))
    dlg = ShareDialog(ctx, ctx.lists.liked)
    qtbot.addWidget(dlg)
    assert dlg.text.text() == "Sign in to itch.io and join the community to share lists."
    assert dlg.member_btn.text() == "Sign in to itch.io"
    dlg.member_btn.click()
    assert started == [dlg]


def test_community_join_card_and_notices_do_the_step_in_place(ctx, server, qtbot, monkeypatch):
    from pspurp.ui import discover_page
    from pspurp.ui.community_page import CommunityPage, SupportPage
    started = []
    monkeypatch.setattr(discover_page, "start_itch_login", lambda c, owner=None: started.append(owner))
    ctx.itch_token = ""
    page = CommunityPage(ctx)
    qtbot.addWidget(page)
    assert page.join_btn.text() == "Sign in to itch.io" and "Discover" not in page.join_text.text()
    page.join_btn.click()
    assert started == [page]                     # no hop to the Discover page
    # signing in: the browser is open
    ctx.itch_login_job = object()
    ctx.itch_changed.emit()
    assert page.join_text.text() == "Finish the sign-in in your browser…" and not page.join_btn.isEnabled()
    ctx.itch_login_job = None
    # the roadmap ♥ only needs the sign-in: the notice offers it
    sup = SupportPage(ctx)
    qtbot.addWidget(sup)
    sup.notice.show_membership(ctx, "give the roadmap a ♥", join=False)
    assert sup.notice.text.text() == "Sign in to itch.io to give the roadmap a ♥."
    assert sup.notice.step.text() == "Sign in to itch.io" and not sup.notice.step.isHidden()
    sup.notice.step.click()
    assert started[-1] is sup.notice and sup.notice.step.isHidden()
    sup.notice.show_msg("Something else", "warn")          # a plain message has no step button
    assert sup.notice.step.isHidden()


def test_support_card_links_pspurps_itch_page_without_server_links(ctx, server, qtbot, monkeypatch):
    from PySide6.QtWidgets import QPushButton
    from pspurp.core.version import ITCH_URL
    from pspurp.ui import discover_page
    from pspurp.ui.community_page import SupportPage
    opened = []
    monkeypatch.setattr(discover_page, "open_url", opened.append)
    page = SupportPage(ctx)
    qtbot.addWidget(page)
    btn = page.findChild(QPushButton, "DonateItch")
    assert btn is not None and btn.text() == "Support PSPURP on itch.io" and ITCH_URL in btn.toolTip()
    assert ITCH_URL == "https://cosh03.itch.io/pspurp"
    btn.click()
    assert opened == [ITCH_URL]
    page._set_donate([{"label": "Ko-fi", "url": "https://ko-fi.com/x"}])     # links from the server replace it
    assert "Ko-fi" in [b.text() for b in page.findChildren(QPushButton)]
    assert all("COMING SOON" not in b.text() for b in page.findChildren(QPushButton))


def test_support_page_roadmap_says_loading_and_why_it_is_empty(ctx, server, qtbot):
    from pspurp.core.community import ReportBundle
    from pspurp.ui.community_page import RoadmapRow, SupportPage
    server.offline = True
    page = SupportPage(ctx)
    qtbot.addWidget(page)
    assert page.road_status.text() == "Loading…"
    page.show()
    qtbot.waitUntil(lambda: page.notice.isVisible(), timeout=5000)
    assert page.road_status.text() == "The roadmap couldn't be loaded." and page.notice.chip.text() == "OFFLINE"
    server.offline = False
    page.notice.retry.click()
    qtbot.waitUntil(lambda: bool(page._road_items()), timeout=5000)
    assert isinstance(page._road_items()[0], RoadmapRow)
    # the report hint: no logs with the stick already connected doesn't ask to connect it
    page.bundle = ReportBundle()
    ctx.card = object()
    page._update_report_ui()
    assert page.attach_info.text() == "No game logs yet: play a game on the PSP, then connect the memory stick."
    ctx.card = None
    page._update_report_ui()
    assert "connect the memory stick after playing" in page.attach_info.text()


def test_support_page_roadmap_heart_and_report(ctx, server, qtbot, tmp_path):
    from pspurp.ui.community_page import RoadmapRow, SupportPage
    page = SupportPage(ctx)
    qtbot.addWidget(page)
    page.resize(1100, 800)
    page.show()
    qtbot.waitUntil(lambda: bool(page.findChildren(RoadmapRow)), timeout=5000)
    row = page.findChildren(RoadmapRow)[0]
    row.heart.click()
    page.reload()                                        # rows rebuilt while the ♥ is on its way

    def live():
        return [w for w in (page.road_rows.itemAt(i).widget() for i in range(page.road_rows.count()))
                if isinstance(w, RoadmapRow)]
    qtbot.waitUntil(lambda: bool(live()) and live()[0] is not row and live()[0].heart.text() == "4", timeout=5000)
    assert live()[0].heart.isChecked() and live()[0].heart.isEnabled()
    first = live()[0]
    page._hearting.add(first.it.id)                      # a ♥ still on its way: a rebuilt row keeps it disabled
    page.reload()
    qtbot.waitUntil(lambda: bool(live()) and live()[0] is not first, timeout=5000)
    assert not live()[0].heart.isEnabled()
    page._hearting.clear()
    assert not page.add_item_btn.isVisible()           # not the admin
    # report: needs consent
    page.msg.setPlainText("It crashed")
    assert not page.send_btn.isEnabled()
    page.consent.setChecked(True)
    assert page.send_btn.isEnabled()
    page.send_btn.click()
    qtbot.waitUntil(lambda: bool(server.reports), timeout=5000)
    assert server.reports[0]["message"] == "It crashed" and server.reports[0]["app_version"]
    qtbot.waitUntil(lambda: "Thanks" in page.notice.text.text(), timeout=5000)


def test_main_window_has_real_community_pages(ctx, qtbot):
    from pspurp.ui.community_page import CommunityPage, SupportPage
    from pspurp.ui.main_window import MainWindow
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    assert isinstance(win.community, CommunityPage) and isinstance(win.support, SupportPage)
    assert win.lists.share_btn.text() == "Share"
    gl = ctx.lists.create("Copied here")                 # Community's "Copy to my lists" opens the copy
    win.community.list_copied.emit(gl.id)
    assert win.stack.currentWidget() is win.lists and win.lists.current_id == gl.id


# ---------------------------------------------------------------- shared list pictures + grid
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
       b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82")


def test_fill_covers_and_preview(home):
    seen = []

    def look(url):
        seen.append(url)
        return "https://img.itch.zone/c.png" if "alpha" in url else ""
    games = [{"itch_url": "https://dev.itch.io/alpha", "cover_url": ""},
             {"itch_url": "https://x.itch.io/ghost", "cover_url": ""},
             {"itch_url": "https://y.itch.io/has", "cover_url": "https://img.itch.zone/h.png"},
             {"itch_url": "https://z.itch.io/late", "cover_url": ""}]
    community.fill_covers(games, look, limit=2)
    assert games[0]["cover_url"] == "https://img.itch.zone/c.png" and games[1]["cover_url"] == ""
    assert games[2]["cover_url"].endswith("h.png") and seen == ["https://dev.itch.io/alpha", "https://x.itch.io/ghost"]
    sl = community.SharedList.from_json({"id": "x", "name": "n", "preview": [{"itch_url": "https://a.itch.io/b",
                                                                              "title": "B"}]})
    assert [r.title for r in sl.first_games] == ["B"] and sl.games == []
    # a client on a test transport never looks covers up
    assert CommunityClient(transport=lambda *a: (200, b"{}")).cover_lookup is None


def test_page_cover_url_is_remembered(home, monkeypatch):
    from pspurp.core import itch
    from test_itch import FakeHttp
    monkeypatch.setattr(itch, "_page_covers", None)
    http = FakeHttp({("GET", "https://dev.itch.io/alpha/data.json"): (200, {"id": 1, "cover_image": "https://img/a.png"}),
                     ("GET", "https://x.itch.io/none/data.json"): (200, {"id": 2})})
    assert itch.known_page_cover("https://dev.itch.io/alpha") is None
    assert itch.page_cover_url("https://dev.itch.io/alpha", http) == "https://img/a.png"
    assert itch.page_cover_url("https://dev.itch.io/alpha/", http) == "https://img/a.png"
    assert itch.page_cover_url("https://x.itch.io/none", http) == ""
    assert itch.known_page_cover("https://x.itch.io/none") == ""     # a page without a cover: not asked again today
    assert len(http.calls) == 2
    assert itch.page_cover_url("https://gone.itch.io/g", http) == "" and itch.known_page_cover("https://gone.itch.io/g") is None
    monkeypatch.setattr(itch, "_page_covers", None)                  # survives a restart
    assert itch.known_page_cover("https://dev.itch.io/alpha") == "https://img/a.png"


def test_community_lists_grid_pictures_and_open(ctx, server, qtbot, monkeypatch):
    from pspurp.core import itch
    from pspurp.ui import community_page as cp
    from pspurp.ui.community_lists import GameTile, ListTile
    monkeypatch.setattr(itch, "_page_covers", None)
    ctx.itch_http.routes.update({
        ("GET", "https://dev.itch.io/alpha/data.json"): (200, {"id": 1, "cover_image": "https://img.itch.zone/alpha.png"}),
        ("GET", "https://img.itch.zone/alpha.png"): (200, PNG),
    })
    page = cp.CommunityPage(ctx)
    qtbot.addWidget(page)
    page.resize(1100, 760)
    page.show()
    qtbot.waitUntil(lambda: bool(page.findChildren(ListTile)), timeout=5000)
    assert page.grid and page.tiles_host.isVisible() and not page.rows_host.isVisible()
    page.findChildren(ListTile)[0].on_click(None)
    qtbot.waitUntil(lambda: page.stack.currentIndex() == 1, timeout=5000)
    tiles = page.findChildren(GameTile)
    assert [t.ref.title for t in tiles] == ["Alpha Quest", "Ghost"]
    # the cover of a game shared without one comes from its itch page; Ghost has none -> placeholder
    qtbot.waitUntil(lambda: page.ref_cover(tiles[0].ref) is not None, timeout=5000)
    assert page.ref_cover(tiles[1].ref) is None
    page.grab()   # paints covers and placeholder art
    # click: not in the library -> Discover (Get); the corner opens itch.io
    got, opened = [], []
    page.get_requested.connect(got.append)
    page.open_game.connect(opened.append)
    monkeypatch.setattr("pspurp.ui.discover_page.open_url", lambda u: opened.append(u))
    tiles[0].clicked.emit()
    tiles[0].open_itch.emit()
    assert got[0].itch_url == "https://dev.itch.io/alpha" and opened == ["https://dev.itch.io/alpha"]
    # in the library -> its details
    monkeypatch.setattr(cp, "library_record", lambda _c, ref, _b=None: type("R", (), {"id": "lib1"})())
    page.open_ref(tiles[1].ref)
    assert opened[-1] == "lib1"
    # list view is remembered
    page.set_grid(False)
    assert page.games_host.isVisible() and not page.game_tiles_host.isVisible()
    from pspurp.core import Settings
    assert Settings.load().extra["community_lists_view"] == "list"
    page2 = cp.CommunityPage(ctx)
    qtbot.addWidget(page2)
    assert not page2.grid
