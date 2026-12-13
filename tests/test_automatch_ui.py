"""Offscreen smoke: Liked lists on the Game lists page; the itch auto-match notice and Review / Undo."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from pspurp.core import itch, itch_automatch as am  # noqa: E402
from pspurp.core.liked_lists import LikedList  # noqa: E402
from pspurp.core.lists import GameRef, LIKED_ID  # noqa: E402

from test_lists_ui import ctx  # noqa: E402,F401


def test_liked_lists_section_read_only_copy_unlike(ctx, qtbot, monkeypatch):  # noqa: F811
    from pspurp.ui.lists_page import HEADER_ID, ROLE_LIST, GameListsPage
    page = GameListsPage(ctx)
    qtbot.addWidget(page)
    page.resize(1000, 640)
    page.show()
    assert page.lists_view.count() == 1
    ctx.liked_lists.put(LikedList("c" * 16, "Cozy picks", "Alice", "alice", "Rainy day games", 2, [], [
        GameRef(itch_url="https://dev.itch.io/alpha", title="Alpha Quest"),
        GameRef(itch_url="https://x.itch.io/new", title="New One", itch_game_id=7)]))
    ctx.lists_changed.emit()
    ids = [page.lists_view.item(i).data(ROLE_LIST) for i in range(3)]
    assert ids == [LIKED_ID, HEADER_ID, "shared:" + "c" * 16]
    page.select_list("shared:" + "c" * 16)
    assert page.readonly and page.copy_btn.isVisible() and not page.delete_btn.isVisible()
    rows = [page.games_view.itemWidget(page.games_view.item(i)) for i in range(2)]
    assert [r.action.text() for r in rows] == ["Open", "Get"]          # linked to the library by itch URL
    # right-click names the row button's action as the Community page does
    import pspurp.ui.lists_page as lp
    menus = []

    class RecMenu(lp.QMenu):
        def exec(self, *a):
            menus.append([x.text() for x in self.actions() if x.text()])
    monkeypatch.setattr(lp, "QMenu", RecMenu)
    for i in range(2):
        page._game_menu(page.games_view.visualItemRect(page.games_view.item(i)).center())
    assert [m[0] for m in menus] == ["Open in library", "Get (show in Discover)"]
    page.remove_games([GameRef(itch_url="https://x.itch.io/new").key])
    assert len(ctx.liked_lists.items[0].games) == 2                     # read-only
    opened = []
    page.community_requested.connect(opened.append)
    page.community_btn.click()
    assert opened == ["c" * 16]
    gl = page._copy(ctx.liked_lists.items[0], "My cozy")
    assert gl is not None and len(ctx.lists.get(gl.id).games) == 2 and page.current_id == gl.id
    assert ctx.lists.get(gl.id).description == ("Rainy day games\n\n(copied from Alice's shared list on the "
                                                "PSPURP community)")
    # unlike: server call (faked), then it leaves the section
    import pspurp.ui.community_page as cp
    monkeypatch.setattr(cp, "_bg", lambda owner, fn, done, fail: done(fn()))
    monkeypatch.setattr(ctx.community, "like_list", lambda lid, on: 0)
    page.select_list("shared:" + "c" * 16)
    page.unlike_btn.click()
    assert ctx.liked_lists.items == [] and page.lists_view.count() == 2   # Liked + the copy


def test_automatch_notice_review_undo(ctx, qtbot, monkeypatch):  # noqa: F811
    from pspurp.ui.itch_automatch_ui import AutoMatchNotice, ReviewDialog
    rec = ctx.library.get("g2")
    found = [am.Found("g2", rec.title, itch.ItchGame(url="https://b.itch.io/beta-saga", title="Beta Saga", game_id=3))]
    assert am.apply_matches(ctx.library, found) == ["g2"]
    notice = AutoMatchNotice(ctx)
    qtbot.addWidget(notice)
    notice.show_linked(1)
    assert notice.isVisible() and "Linked 1 game to its itch.io page" in notice.text.text()
    dlg = ReviewDialog(ctx)
    qtbot.addWidget(dlg)
    undo = [b for b in dlg.findChildren(type(notice.review_btn)) if b.text() == "Undo"]
    assert len(undo) == 1
    undo[0].click()
    assert rec.itch_url == "" and rec.itch_auto.get("off") and am.auto_linked(ctx.library) == []


def test_link_itch_dialog_shows_why_it_failed(ctx, qtbot):  # noqa: F811
    from pspurp.ui.itch_automatch_ui import LinkItchDialog
    dlg = LinkItchDialog(ctx, "g2")
    qtbot.addWidget(dlg)
    dlg.url.setText("https://b.itch.io/beta-saga")
    assert dlg.ok.isEnabled() and dlg.info.text() == ""
    dlg._failed("itch.io says this page doesn't exist.", "")
    assert dlg.info.text() == "itch.io says this page doesn't exist." and dlg.ok.isEnabled()
    dlg.url.setText("https://b.itch.io/beta-saga2")  # editing the link clears the old reason
    assert dlg.info.text() == ""
