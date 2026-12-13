"""Library page: order, the "Show" filter, space summary and the remembered view (pytest-qt, offscreen)."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from pspurp.core import Library, Settings, human_size, import_game  # noqa: E402
from pspurp.core.sync import SyncState  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402

from conftest import make_game  # noqa: E402

MB = 1 << 20


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.game_updates = False
    s.save()
    return AppContext(s, Library(tmp_path / "lib"))


@pytest.fixture
def games(ctx, tmp_path):
    """title → record: Bravo (big, old), alpha (small, newest, needs RTP), Charlie (mid, kept on PC only)."""
    out = {}
    for i, (title, size, added) in enumerate((("Bravo", 300 * MB, "2023-01-01T10:00:00"),
                                              ("alpha", 2 * MB, "2025-06-01T10:00:00"),
                                              ("Charlie", 40 * MB, "2024-03-01T10:00:00"))):
        r = import_game(make_game(tmp_path / f"src{i}", title), ctx.library)
        ctx.library.set_title(r.id, title)
        r = ctx.library.get(r.id)
        r.size_bytes, r.added = size, added
        out[title] = r
    for t, r in out.items():   # the tiny test games reference RTP files: only alpha keeps needing them
        r.needs_rtp = t == "alpha"
    out["Charlie"].psp_sync = False
    ctx.library.save()
    ctx.library_changed.emit()
    return out


def _page(ctx, qtbot):
    from pspurp.ui.library_page import LibraryPage
    page = LibraryPage(ctx)
    qtbot.addWidget(page)
    return page


def _titles(page):
    return [page.proxy.index(i, 0).data() for i in range(page.proxy.rowCount())]


def test_orders_and_the_order_is_remembered(ctx, qtbot, games):
    page = _page(ctx, qtbot)
    assert _titles(page) == ["alpha", "Bravo", "Charlie"]          # default: by name, case aside
    page.set_order("added")
    assert _titles(page) == ["alpha", "Charlie", "Bravo"]
    page.set_order("size")
    assert _titles(page) == ["Bravo", "Charlie", "alpha"]
    page.set_order("attention")
    assert _titles(page)[0] == "alpha"                             # needs RTP files comes first
    assert page.sort_btn.toolTip() == "Order: Needs attention first"
    page.set_order("size")
    assert Settings.load().extra["library_view"]["sort"] == "size"
    again = _page(ctx, qtbot)
    assert again.proxy.order == "size" and _titles(again) == ["Bravo", "Charlie", "alpha"]
    page.set_order("nonsense")                                     # unknown (an old/edited settings file): by name
    assert page.proxy.order == "name" and _titles(page)[0] == "alpha"


def test_order_follows_a_renamed_game(ctx, qtbot, games):
    page = _page(ctx, qtbot)
    ctx.library.set_title(games["Charlie"].id, "Aardvark")
    ctx.library_changed.emit()
    assert _titles(page) == ["Aardvark", "alpha", "Bravo"]


def test_grid_or_list_is_remembered(ctx, qtbot, games):
    page = _page(ctx, qtbot)
    page.set_grid(False)
    assert Settings.load().extra["library_view"]["view"] == "list"
    again = _page(ctx, qtbot)
    assert not again.delegate.grid and again.list_btn.isChecked()
    # a list row is as wide as the list: no sideways scrolling
    from PySide6.QtWidgets import QStyleOptionViewItem
    again.resize(800, 600)
    again.show()
    w = again.delegate.sizeHint(QStyleOptionViewItem(), again.proxy.index(0, 0)).width()
    assert w == again.view.viewport().width()


def test_show_filter_offers_only_filters_with_games_and_counts_them(ctx, qtbot, games):
    page = _page(ctx, qtbot)
    # no card read yet: no PSP filters; nothing liked, no updates: not offered
    assert page.show_options() == [("", "All games"), ("attention", "Need attention (1)"),
                                   ("pc_only", "Kept on PC only (1)")]
    assert not page.show_btn.isChecked()
    states = {games["Bravo"].id: SyncState.SYNCED, games["alpha"].id: SyncState.OUTDATED,
              games["Charlie"].id: SyncState.NOT_ON_PSP}
    page.set_sync_states(states)
    assert [k for k, _t in page.show_options()] == ["", "psp", "not_psp", "outdated", "attention", "pc_only"]
    assert page.show_options()[1] == ("psp", "On the PSP (2)")
    page.set_show("psp")
    assert page.show_btn.isChecked() and page.show_btn.toolTip() == "Showing: On the PSP"
    assert _titles(page) == ["alpha", "Bravo"]
    assert page.search_status.isVisibleTo(page)
    assert page.search_status_label.text() == "Showing 2 of 3 games: on the PSP · 302.0 MB"
    assert page.clear_search_btn.text() == "Show all games"
    page.search.setText("brav")
    assert _titles(page) == ["Bravo"]
    assert page.search_status_label.text() == "Showing 1 of 3 games: on the PSP, “brav” · 300.0 MB"
    page.search.setText("charlie")
    assert page.stack.currentWidget() is page.no_match
    assert page.search_status_label.text() == "No games match “charlie” (on the PSP)"
    assert page.no_match.button.isVisibleTo(page) and page.no_match.button.text() == "Search “charlie” on itch.io"
    page.clear_search_btn.click()
    assert _titles(page) == ["alpha", "Bravo", "Charlie"] and not page.search_status.isVisibleTo(page)
    assert not page.show_btn.isChecked()
    # the chosen filter stays offered while it has no games (a like removed, a sync done), with its 0
    page.set_show("outdated")
    page.set_sync_states({gid: SyncState.SYNCED for gid in states})
    assert ("outdated", "Need an update on the PSP (0)") in page.show_options()
    assert page.stack.currentWidget() is page.no_match
    assert page.search_status_label.text() == "Every game on the PSP is up to date"
    # filters only: no "clear the search" text, no itch.io search for an empty word
    assert page.no_match.text_label.text() == "No games match these filters."
    assert not page.no_match.button.isVisibleTo(page)


def test_liked_filter_follows_likes(ctx, qtbot, games):
    from pspurp.core.lists import GameRef
    page = _page(ctx, qtbot)
    assert "liked" not in dict(page.show_options())
    ctx.lists.toggle_like(GameRef.from_record(games["Bravo"]))
    ctx.lists_changed.emit()
    assert dict(page.show_options())["liked"] == "Liked (1)"
    page.set_show("liked")
    assert _titles(page) == ["Bravo"]


def test_subtitle_sums_the_space_and_the_tooltip_breaks_it_down(ctx, qtbot, games):
    page = _page(ctx, qtbot)
    assert page.count_label.text() == "3 games · 342.0 MB"
    assert "3 games take 342.0 MB on this PC." in page.count_label.toolTip()
    page.set_sync_states({games["Bravo"].id: SyncState.SYNCED, games["alpha"].id: SyncState.NOT_ON_PSP,
                          games["Charlie"].id: SyncState.NOT_ON_PSP})
    assert page.count_label.text() == "3 games · 342.0 MB · 1 on the PSP"
    tip = page.count_label.toolTip()
    assert "On the PSP: 1 game, 300.0 MB." in tip
    assert "Not on the PSP yet: 1 game, 2.0 MB" in tip      # Charlie is kept on PC only: not counted as to-copy
    # the card tooltip names the status (the grid card leaves a plain "Ready" out) and where the game is
    idx = page.proxy.index(_titles(page).index("Bravo"), 0)
    from PySide6.QtCore import Qt
    assert "· Ready\nOn PSP, up to date" in idx.data(Qt.ItemDataRole.ToolTipRole)


def test_empty_library_hides_order_and_filters(ctx, qtbot):
    page = _page(ctx, qtbot)
    page.show()
    assert page.count_label.text() == ""
    assert not page.sort_btn.isVisible() and not page.show_btn.isVisible()


def test_show_and_order_menus_pick_with_one_click(ctx, qtbot, games, monkeypatch):
    from pspurp.ui import library_page
    page = _page(ctx, qtbot)
    seen = {}

    def fake_popup(menu, _under):
        acts = [a for a in menu.actions() if not a.isSeparator()]
        seen["texts"] = [a.text() for a in acts]
        seen["checked"] = [a.text() for a in acts if a.isChecked()]
        seen["disabled"] = [a.text() for a in acts if not a.isEnabled()]
        pick = next((a for a in acts if a.text().startswith(seen.get("pick", "\0"))), None)
        if pick is not None:
            pick.trigger()
    monkeypatch.setattr(library_page, "_popup", fake_popup)
    seen["pick"] = "Kept on PC only"
    page.show_btn.click()
    assert seen["checked"] == ["All games"]
    assert seen["disabled"] == ["On the PSP or not: shown after the PSP has been connected once"]
    assert _titles(page) == ["Charlie"] and page.show_btn.isChecked()
    seen["pick"] = "Largest first"
    page.sort_btn.click()
    assert seen["texts"] == ["Name", "Recently added", "Largest first", "System", "Needs attention first"]
    assert seen["checked"] == ["Name"] and page.proxy.order == "size"
    seen["pick"] = "All games"
    page.show_btn.click()                               # the click itself doesn't toggle the filter off
    assert seen["checked"] == ["Kept on PC only (1)"]
    assert len(_titles(page)) == 3 and not page.show_btn.isChecked()


def test_game_details_header_says_where_the_game_is(ctx, qtbot, games):
    from pspurp.ui.game_detail import GameDetailDialog
    dlg = GameDetailDialog(ctx, games["Bravo"].id, sync_state=SyncState.OUTDATED)
    qtbot.addWidget(dlg)
    assert not dlg.sync_chip.isHidden() and dlg.sync_chip.text() == "On PSP, needs update"
    plain = GameDetailDialog(ctx, games["Bravo"].id)          # no card read yet: no guess
    qtbot.addWidget(plain)
    assert plain.sync_chip.isHidden()


def test_list_rows_say_when_the_game_was_added(games):
    from pspurp.ui.library_page import added_text, row_line
    assert row_line(games["alpha"]) == "RPG Maker 2000 · 2.0 MB · added 1 Jun 2025"
    rec = games["Bravo"]
    rec.added = "2024-12-09T23:10:00+02:00"           # what now_iso() writes
    assert added_text(rec) == "added 9 Dec 2024"
    for bad in ("", "yesterday", None):                # older / hand-edited libraries: no date, no error
        rec.added = bad
        assert added_text(rec) == "" and row_line(rec) == "RPG Maker 2000 · 300.0 MB"


def test_game_details_space_section(ctx, qtbot, games):
    from pspurp.ui.game_detail import GameDetailDialog
    rec = games["Bravo"]
    dlg = GameDetailDialog(ctx, rec.id, sync_state=SyncState.OUTDATED, psp_bytes=5 * MB)
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: dlg.space is not None, timeout=10000)
    total = sum(dlg.space.values())
    assert dlg.space["game"] > 0 and dlg.space_pc.text() == f"On this PC: {human_size(total)}"
    assert dlg.space_parts.text().startswith("game files ")
    assert dlg.space_psp.text() == "On the PSP: 5.0 MB (the next sync updates it)"
    assert not dlg.free_btn.isHidden()
    for state, pc_only, want in ((None, False, "On the PSP: shown after the PSP has been connected once"),
                                 (SyncState.NOT_ON_PSP, False, "On the PSP: not yet (the next sync copies it)"),
                                 (SyncState.NOT_ON_PSP, True, "On the PSP: no, it is kept on PC only"),
                                 (SyncState.SYNCED, False, "On the PSP: up to date")):
        ctx.library.get(rec.id).psp_sync = not pc_only
        d = GameDetailDialog(ctx, rec.id, sync_state=state)
        qtbot.addWidget(d)
        assert d.space_psp.text() == want, state
    ctx.library.get(rec.id).origin = {"freed_bytes": 7 * MB}
    d._refresh()
    qtbot.waitUntil(lambda: d.space is not None, timeout=10000)
    d._fill_space()
    assert d.space_parts.text().endswith("· 7.0 MB freed earlier")


def _select(page, *titles):
    page.select_ids([r.id for r in page.model.records if r.title in titles])


def test_selecting_several_games_shows_the_selection_bar(ctx, qtbot, games):
    page = _page(ctx, qtbot)
    page.show()
    assert page.view.selectionMode() == page.view.SelectionMode.ExtendedSelection
    _select(page, "Bravo")
    assert not page.sel_bar.isVisible()                    # one game: the card itself is enough
    _select(page, "Bravo", "alpha")
    assert page.sel_bar.isVisible()
    assert page.selected_ids() == [games["alpha"].id, games["Bravo"].id]   # in the order shown
    assert page.sel_label.text() == "2 games selected · 302.0 MB"
    assert page.sel_pc_btn.property("full_text") == "Keep on PC only"
    menu = page.selection_menu()
    texts = [a.text() for a in menu.actions() if not a.isSeparator()]
    assert texts[0] == "Sync these 2 games to the PSP" and texts[-1] == "Remove 2 games from the library…"
    page.sel_clear_btn.click()
    assert not page.sel_bar.isVisible() and page.selected_ids() == []


def test_keep_several_on_pc_only_and_back(ctx, qtbot, games):
    page = _page(ctx, qtbot)
    _select(page, "Bravo", "alpha")
    page.sel_pc_btn.click()
    assert not ctx.library.get(games["Bravo"].id).psp_sync and not ctx.library.get(games["alpha"].id).psp_sync
    assert len(page.selected_ids()) == 2                    # still selected after the library reload
    assert page.sel_pc_btn.property("full_text") == "Put back on the PSP"
    page.sel_pc_btn.click()
    assert ctx.library.get(games["Bravo"].id).psp_sync and ctx.library.get(games["alpha"].id).psp_sync
    _select(page, "Bravo", "Charlie")                       # mixed: keeps them all on PC only
    assert page.sel_pc_btn.property("full_text") == "Keep on PC only"


def test_remove_several_asks_once_and_skips_busy_games(ctx, qtbot, games, monkeypatch):
    from pspurp.ui import library_page
    page = _page(ctx, qtbot)
    asked = []
    monkeypatch.setattr(library_page, "confirm", lambda _p, title, msg, *a, **k: (asked.append((title, msg)), ok[0])[1])
    ok = [False]
    _select(page, "Bravo", "alpha", "Charlie")
    ctx.busy.add(games["Charlie"].id)
    page.remove_selected()
    assert asked[0][0] == "Remove 2 games?" and "“alpha”, “Bravo” leave your library" in asked[0][1]
    assert "1 game being worked on stay" in asked[0][1]
    assert len(ctx.library.games()) == 3                    # cancelled: nothing removed
    ok[0] = True
    page.remove_selected()
    assert [r.title for r in ctx.library.games()] == ["Charlie"]
    assert not page.sel_bar.isVisible()


def test_ctrl_click_selects_without_opening(ctx, qtbot, games, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    page = _page(ctx, qtbot)
    opened = []
    page.open_game.connect(opened.append)
    monkeypatch.setattr(QApplication, "keyboardModifiers", staticmethod(lambda: Qt.KeyboardModifier.ControlModifier))
    page._open(page.proxy.index(0, 0))
    assert opened == []
    monkeypatch.setattr(QApplication, "keyboardModifiers", staticmethod(lambda: Qt.KeyboardModifier.NoModifier))
    page._open(page.proxy.index(0, 0))
    assert opened == [games["alpha"].id]


def test_sync_games_ticks_just_those_games(qapp):
    from pspurp.ui.psp_model import Change, FakePspModel, PspStatus, USB
    m = FakePspModel(PspStatus(connection=USB, ever_connected=True), auto_timer=False, changes=[
        Change("a", "new", "A", 10, game_id="g1"), Change("b", "new", "B", 10, game_id="g2"),
        Change("c", "updates", "C", 10, game_id="g3", selected=False), Change("s", "saves-from-psp", "Saves", 1)])
    from pspurp.ui.psp_model import sync_games
    assert not sync_games(m, ["nothing-to-do"]) and not m.syncing   # already up to date: no sync
    assert sync_games(m, ["g1", "g3"])
    assert {c.key: c.selected for c in m.changes} == {"a": True, "b": False, "c": True, "s": True}
    assert m.syncing
    assert not sync_games(m, ["g2"])                                  # a sync is running
    off = FakePspModel(PspStatus(), changes=[Change("a", "new", "A", 10, game_id="g1")])
    assert not sync_games(off, ["g1"])                                # not connected


def test_selection_survives_grid_list_switch_and_the_bar_follows_resets(ctx, qtbot, games):
    page = _page(ctx, qtbot)
    page.show()
    _select(page, "Bravo", "alpha")
    page.set_grid(False)
    assert len(page.selected_ids()) == 2 and page.sel_bar.isVisible()
    page.search.setText("brav")                              # the filter hides one: one left, no bar
    assert page.selected_ids() == [games["Bravo"].id] and not page.sel_bar.isVisible()
    page.search.clear()
    _select(page, "Bravo", "alpha")
    ctx.library_changed.emit()                               # a reload drops the selection: the bar goes too
    assert page.selected_ids() == [] and not page.sel_bar.isVisible()


def test_grid_card_sync_chip_says_sync_needed(ctx, qtbot, games, monkeypatch):
    """B-L1: a game whose PSP copy is old reads "Sync needed" on its card, never a bare "Update" (that is the
    itch.io "New version" chip's word)."""
    from pspurp.ui import library_page
    page = _page(ctx, qtbot)
    page.resize(1000, 700)
    page.show()
    page.set_sync_states({games["Bravo"].id: SyncState.OUTDATED, games["alpha"].id: SyncState.SYNCED})
    painted = []
    real = library_page.paint_chip
    monkeypatch.setattr(library_page, "paint_chip", lambda p, x, y, text, kind, font: (
        painted.append((text, kind)), real(p, x, y, text, kind, font))[1])
    page.view.viewport().grab()
    assert ("Sync needed", "warn") in painted
    assert not any(text == "Update" for text, _k in painted)


def test_one_game_menu_ends_with_sync_and_remove(ctx, qtbot, games, monkeypatch):
    """B-L3: right-click on one game has the many-games menu's Sync to PSP and Remove from library… (last)."""
    from pspurp.ui import library_page
    page = _page(ctx, qtbot)
    bravo, charlie = games["Bravo"].id, games["Charlie"].id
    menu = page.game_menu(bravo)
    acts = {a.text(): a for a in menu.actions() if not a.isSeparator()}
    texts = [a.text() for a in menu.actions() if not a.isSeparator()]
    assert texts[-1] == "Remove from library…" and "Sync to PSP" in texts
    assert menu.actions()[-2].isSeparator()
    synced = []
    page.sync_games_requested.connect(synced.append)
    acts["Sync to PSP"].trigger()
    assert synced == [[bravo]]
    assert not {a.text(): a for a in page.game_menu(charlie).actions()}["Sync to PSP"].isEnabled()   # PC only
    ctx.busy.add(bravo)
    assert not {a.text(): a for a in page.game_menu(bravo).actions()}["Remove from library…"].isEnabled()
    ctx.busy.discard(bravo)
    asked = []
    monkeypatch.setattr(library_page, "confirm", lambda _p, title, *a, **k: (asked.append(title), True)[1])
    _select(page, "alpha")                                   # the right-clicked game, not the selection, goes
    acts = {a.text(): a for a in page.game_menu(bravo).actions()}
    acts["Remove from library…"].trigger()
    assert asked == ["Remove “Bravo”?"] and bravo not in ctx.library and games["alpha"].id in ctx.library


def test_game_page_takes_a_cover_from_itch(ctx, qtbot, games, monkeypatch, tmp_path):
    """B-L5: the game page's picture row has "From itch.io…" (Change cover's itch pictures) next to Choose a
    file…; a picked picture shows at once. Off, with the reason, for a game with no itch.io page when signed out."""
    from PIL import Image
    from pspurp.core import covers
    from pspurp.ui import game_detail
    from pspurp.ui.game_detail import GameDetailDialog
    rid = games["Bravo"].id
    dlg = GameDetailDialog(ctx, rid)
    qtbot.addWidget(dlg)
    assert not dlg.itch_cover_btn.isEnabled() and "Link the game" in dlg.itch_cover_btn.toolTip()
    ctx.library.get(rid).itch_url = "https://dev.itch.io/bravo"
    dlg._refresh()
    assert dlg.itch_cover_btn.isEnabled()
    pic = tmp_path / "itch-cover.png"
    Image.new("RGB", (315, 250), (200, 30, 30)).save(pic)

    def fake_modal(cover_dlg):
        assert type(cover_dlg).__name__ == "CoverDialog" and cover_dlg.gid == rid
        covers.use_picture(ctx.library, ctx.library.get(rid), pic)
        return 1
    monkeypatch.setattr(game_detail, "run_modal", fake_modal)
    dlg.itch_cover_btn.click()
    assert dlg.current_source == str(pic) and dlg.current_image is not None


def test_psp_preview_draws_the_launcher_cover_in_pspurp_layout(ctx, qtbot, games):
    """B-L4: with the PSPURP layout the preview is the launcher's cover row (the icon as the framed cover, the
    title under it), with one icon per game the XMB."""
    from PySide6.QtGui import QColor, QPixmap
    from pspurp.core import Layout
    from pspurp.ui.game_detail import GameDetailDialog
    from pspurp.ui.theme_tokens import DARK
    ctx.settings.layout = Layout.PSPURP
    dlg = GameDetailDialog(ctx, games["Bravo"].id)
    qtbot.addWidget(dlg)
    pv = dlg.preview
    assert pv.launcher and pv.system == ctx.library.get(games["Bravo"].id).sys.long_label
    assert "PSPURP launcher" in dlg.preview_caption.text()
    red = QPixmap(144, 80)
    red.fill(QColor(255, 0, 0))
    pv.icon = red
    img = pv.grab().toImage()
    sx, sy = pv.width() / 480, pv.height() / 272
    assert img.pixelColor(int(240 * sx), int(112 * sy)).red() > 200          # the cover, centred in the row
    assert img.pixelColor(int(240 * sx), int(4 * sy)).name() == QColor(DARK["surface"]).name().lower()  # top bar
    ctx.settings.layout = Layout.PER_GAME
    dlg._refresh()
    assert not pv.launcher and "game menu" in dlg.preview_caption.text()
    pv.icon = red                                                             # (the refresh reloaded ICON0)
    xmb = pv.grab().toImage()
    assert xmb.pixelColor(int(100 * sx), int(130 * sy)).red() > 200          # the XMB icon spot, left of centre
