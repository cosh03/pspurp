"""Game lists UI (offscreen): hearts in the Library / Discover, the Game lists page, the sidebar sections."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from PIL import Image  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402

from pspurp.core import Library, Settings  # noqa: E402
from pspurp.core.itch import ItchGame  # noqa: E402
from pspurp.core.library import GameRecord  # noqa: E402
from pspurp.core.lists import LIKED_ID, GameRef  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.lists_ui import refs_from_mime  # noqa: E402


def add_record(lib: Library, gid: str, title: str, itch_url: str = "") -> GameRecord:
    rec = GameRecord(id=gid, title=title, folder=gid.upper()[:8], launcher_folder="", itch_url=itch_url)
    lib.entry_dir(gid).mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (144, 80), (120, 60, 200)).save(lib.icon0_path(gid))
    lib.add_record(rec)
    return rec


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.save()
    from test_itch import FakeHttp
    lib = Library(tmp_path / "lib")
    add_record(lib, "g1", "Alpha Quest", "https://dev.itch.io/alpha")
    add_record(lib, "g2", "Beta Saga")
    c = AppContext(s, lib)
    c.itch_http = FakeHttp()
    return c


def test_library_heart_click_likes_without_opening(ctx, qtbot):
    from pspurp.ui.library_page import LibraryPage
    page = LibraryPage(ctx)
    qtbot.addWidget(page)
    page.resize(900, 600)
    page.show()
    opened = []
    page.open_game.connect(opened.append)
    idx = page.proxy.index(0, 0)
    rec = idx.data(Qt.ItemDataRole.UserRole + 2)
    heart = page.delegate.heart_rect(page.view.visualRect(idx)).center()
    qtbot.mouseClick(page.view.viewport(), Qt.MouseButton.LeftButton, pos=heart)
    assert ctx.lists.is_liked(GameRef.from_record(rec))
    assert opened == []
    qtbot.mouseClick(page.view.viewport(), Qt.MouseButton.LeftButton, pos=heart)
    assert not ctx.lists.is_liked(GameRef.from_record(rec))
    # list mode has a heart too; drag data names the game
    page.set_grid(False)
    md = page.proxy.mimeData([page.proxy.index(0, 0)])
    assert [r.library_id for r in refs_from_mime(md)] == [rec.id]


def test_game_lists_page_shows_lists_and_games(ctx, qtbot):
    from pspurp.ui.lists_page import GameListsPage
    page = GameListsPage(ctx)
    qtbot.addWidget(page)
    page.resize(1000, 640)
    page.show()
    assert page.lists_view.count() == 1 and page.current_id == LIKED_ID
    assert not page.delete_btn.isVisible()
    gl = ctx.lists.create("Weekend")
    ctx.add_to_list(gl.id, [GameRef.from_record(ctx.library.get("g2")),
                            GameRef(itch_url="https://someone.itch.io/gamma", title="Gamma", itch_game_id=9)])
    assert page.lists_view.count() == 2
    page.select_list(gl.id)
    assert page.games_view.count() == 2 and page.delete_btn.isVisible()
    rows = [page.games_view.itemWidget(page.games_view.item(i)) for i in range(2)]
    assert [r.action.text() for r in rows] == ["Open", "Get"]
    got = []
    page.get_requested.connect(got.append)
    rows[1].action.click()
    assert got and got[0].itch_url == "https://someone.itch.io/gamma"
    # drop a library game at the top, reorder, notes, remove, delete
    page._dropped_in_list([GameRef.from_record(ctx.library.get("g1"))], 0)
    assert [g.title for g in ctx.lists.get(gl.id).games] == ["Alpha Quest", "Beta Saga", "Gamma"]
    keys = [g.key for g in ctx.lists.get(gl.id).games]
    page._games_reordered(list(reversed(keys)))
    assert [g.title for g in ctx.lists.get(gl.id).games] == ["Gamma", "Beta Saga", "Alpha Quest"]
    page.notes.setPlainText("Short ones")
    page._save_notes()
    assert ctx.lists.get(gl.id).description == "Short ones"
    page.remove_games([keys[0]])
    assert len(ctx.lists.get(gl.id).games) == 2
    page.delete_list(gl.id, ask=False)
    assert gl.id not in ctx.lists and page.current_id == LIKED_ID
    page.delete_list(LIKED_ID, ask=False)
    assert LIKED_ID in ctx.lists


def test_discover_details_like_and_lists(ctx, qtbot):
    from pspurp.ui.discover_page import CoverLoader, GameDetails, GamesModel
    model = GamesModel(ctx, CoverLoader(ctx.itch_http))
    g = ItchGame(url="https://dev.itch.io/alpha", title="Alpha Quest", game_id=5)
    model.set_games([g])
    d = GameDetails(ctx, model)
    qtbot.addWidget(d)
    d.show_game(g)
    assert not d.like_btn.isChecked()
    d.like_btn.click()
    assert d.like_btn.isChecked() and d.like_btn.text() == "Liked"
    liked = ctx.lists.liked.games[0]
    assert liked.library_id == "g1" and liked.itch_game_id == 5   # matched to its library record
    # the same game is liked in the Library too
    assert ctx.lists.is_liked(GameRef.from_record(ctx.library.get("g1")))
    d.like_btn.click()
    assert not ctx.lists.liked.games


def test_sidebar_has_game_lists_community_support(ctx, qtbot):
    from pspurp.ui.main_window import MainWindow
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    names = [b.text().strip() for b in win.nav]
    assert names[5:] == ["Game lists", "Community", "Support"]
    win.show_page(win.PAGE_LISTS)
    assert win.stack.currentWidget() is win.lists and win.nav[5].isChecked()
    win.show_page(6)
    assert win.stack.currentWidget() is win.community
    win.get_from_list(GameRef(itch_url="https://x.itch.io/y", title="Y"))
    assert win.stack.currentIndex() == 1
    assert win.discover.details.game is not None and win.discover.details.game.title == "Y"


def test_discover_card_heart_paints_and_toggles(ctx, qtbot):
    from PySide6.QtWidgets import QListView
    from pspurp.ui.discover_page import CoverLoader, GameCardDelegate, GamesModel
    model = GamesModel(ctx, CoverLoader(ctx.itch_http))
    model.set_games([ItchGame(url="https://zed.itch.io/zz", title="Zed", price_text="$0.00", platforms=["windows"])])
    view = QListView()
    qtbot.addWidget(view)
    view.setModel(model)
    delegate = GameCardDelegate(model, view)
    view.setItemDelegate(delegate)
    view.setViewMode(QListView.ViewMode.IconMode)
    view.setGridSize(GameCardDelegate.GRID)
    view.resize(500, 300)
    view.show()
    view.grab()   # paints the card with its heart
    heart = delegate.heart_rect(view.visualRect(model.index(0))).center()
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=heart)
    assert ctx.lists.is_liked(GameRef(itch_url="https://zed.itch.io/zz"))
    assert [r.itch_url for r in refs_from_mime(model.mimeData([model.index(0)]))] == ["https://zed.itch.io/zz"]


# ---------------------------------------------------------------- which lists a game is in
def _pixels(img, rect):
    return [img.pixel(x, y) for x in range(rect.left(), rect.right()) for y in range(rect.top(), rect.bottom())]


@pytest.mark.parametrize("page_name", ["library", "discover"])
def test_card_badge_and_tooltip(ctx, qtbot, page_name):
    """The badge paints for the player's own lists only, inside its place, on the narrowest card."""
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QFont, QFontMetrics, QImage, QPainter
    from PySide6.QtWidgets import QStyleOptionViewItem
    url = "https://dev.itch.io/alpha"
    from pspurp.ui.lists_ui import SLIM_H
    h = QFontMetrics(theme.pixel_font()).height() + 6
    if page_name == "library":
        from pspurp.ui.library_page import GameDelegate, LibraryModel
        model = LibraryModel(ctx)
        delegate = GameDelegate(model)
        row = next(i for i, x in enumerate(model.records) if x.id == "g1")
        room = delegate.card_rect(QRect(0, 0, 196, 178)).width() - 28
        place = QRect(90, delegate.lists_badge_y(QRect(0, 0, 196, 178)), 14 + room - 90, SLIM_H)
    else:
        from pspurp.ui.discover_page import CoverLoader, GameCardDelegate, GamesModel
        model = GamesModel(ctx, CoverLoader(ctx.itch_http))
        model.set_games([ItchGame(url=url, title="Alpha Quest", price_text="$0.00", platforms=["html"])])
        delegate = GameCardDelegate(model)
        row = 0
        x, y, room = delegate.lists_badge_place(QRect(12, 12, 170, 135))
        place = QRect(x, y, room, h)

    def card():
        img = QImage(delegate.GRID, QImage.Format.Format_RGB32)
        img.fill(0)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, delegate.GRID.width(), delegate.GRID.height())
        opt.font = QFont()
        p = QPainter(img)
        delegate.paint(p, opt, model.index(row))
        p.end()
        return img
    tip = lambda: model.data(model.index(row), Qt.ItemDataRole.ToolTipRole)   # noqa: E731
    ref = GameRef(itch_url=url)
    plain = card()
    ctx.toggle_like(ref)
    liked = card()
    assert _pixels(liked, place) == _pixels(plain, place) and "In your list" not in tip()   # the heart says it
    a = ctx.lists.create("A list with quite a long name that never fits a card")
    ctx.add_to_list(a.id, [ref])
    one = card()
    assert _pixels(one, place) != _pixels(plain, place)
    assert tip().endswith("In your list: " + a.name)
    b = ctx.lists.create("Short")
    ctx.add_to_list(b.id, [ref])
    assert tip().endswith(f"In your lists: {a.name}, Short")
    two = card()
    # nothing outside the badge's place moved: the chips under it, the heart
    for x in range(two.width()):
        for y in range(two.height()):
            if not place.adjusted(-1, -1, 1, 1).contains(x, y):
                assert two.pixel(x, y) == liked.pixel(x, y), (x, y)


def test_badge_width_gives_up_words_before_overlapping(ctx, qapp):
    from pspurp.ui.lists_ui import lists_badge_width
    gl = ctx.lists.create("Midnight horror games")
    full = lists_badge_width([gl], 1000)
    assert lists_badge_width([gl], full - 1) == full - 1
    assert 0 < lists_badge_width([gl], 40) <= 40
    assert lists_badge_width([gl], 10) == 0 and lists_badge_width([], 1000) == 0


def test_discover_details_name_the_lists(ctx, qtbot):
    from pspurp.ui.discover_page import CoverLoader, GameDetails, GamesModel
    model = GamesModel(ctx, CoverLoader(ctx.itch_http))
    g = ItchGame(url="https://zed.itch.io/zz", title="Zed")
    d = GameDetails(ctx, model)
    qtbot.addWidget(d)
    d.show_game(g)
    assert d.list_links.isHidden() and d.add_list_btn.text() == "Add to list"
    a, b = ctx.lists.create("Rock & roll"), ctx.lists.create("Short")
    ctx.add_to_list(a.id, [model.ref_for(g)])
    assert not d.list_links.isHidden() and d.add_list_btn.text() == "In 1 list"
    ctx.add_to_list(b.id, [model.ref_for(g)])
    assert [x.text() for x in d.list_links.buttons] == ["Rock && roll", "Short"]
    assert d.add_list_btn.text() == "In 2 lists" and "Rock & roll, Short" in d.add_list_btn.toolTip()
    opened = []
    d.list_requested.connect(opened.append)
    d.list_links.buttons[1].click()
    assert opened == [b.id]
    ctx.lists.rename(b.id, "Tiny")
    ctx.lists_changed.emit()
    assert [x.text() for x in d.list_links.buttons] == ["Rock && roll", "Tiny"]
    d.show_game(ItchGame(url="https://zed.itch.io/other", title="Other"))
    assert d.list_links.isHidden() and d.add_list_btn.text() == "Add to list"


def test_add_menu_ticks_the_lists_the_game_is_in(ctx, qtbot):
    from PySide6.QtWidgets import QMenu, QWidget
    from pspurp.ui.lists_ui import fill_add_menu
    host = QWidget()
    qtbot.addWidget(host)
    a, _b = ctx.lists.create("Horror"), ctx.lists.create("Short")
    ref = GameRef(itch_url="https://zed.itch.io/zz")
    ctx.add_to_list(a.id, [ref])
    menu = QMenu(host)
    fill_add_menu(menu, ctx, [ref], host)
    acts = [x for x in menu.actions() if x.isCheckable()]
    assert [(x.text(), x.isChecked()) for x in acts] == [("Horror", True), ("Short", False)]
    assert all(x.icon().isNull() for x in acts)        # an icon takes the tick's place


def test_game_page_names_the_lists_and_opens_one(ctx, qtbot, monkeypatch):
    from pspurp.ui import main_window
    win = main_window.MainWindow(ctx)
    qtbot.addWidget(win)
    gl = ctx.lists.create("Horror")
    ctx.add_to_list(gl.id, [GameRef.from_record(ctx.library.get("g1"))])
    seen = []

    def modal(dlg):
        seen.append((dlg.add_list_btn.text(), [b.text() for b in dlg.list_links.buttons]))
        dlg.list_links.buttons[0].click()
        seen.append(dlg.result())
    monkeypatch.setattr(main_window, "run_modal", modal)
    win.open_game("g1")
    assert seen == [("In 1 list", ["Horror"]), 1]      # the dialog closes on its way to the list
    assert win.stack.currentWidget() is win.lists and win.lists.current_id == gl.id


def _discover(ctx, qtbot):
    from pspurp.core.game_index import Row
    from pspurp.ui.discover_page import DiscoverPage
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    rows = [Row(0, "bitsy", "dev/feed", title="In the feed", plat="h", price="$0.00"),
            Row(0, "bitsy", "dev/deep", title="Deep down", plat="h", price="$0.00")]
    page.index._swap({r.key: r for r in rows})
    page.index.loaded = True
    page._sync_index = lambda: None
    page.load_more = lambda: None      # no feed: what shows comes from the lists alone
    page.resize(1100, 700)
    page.show()
    return page


def _shown(page):
    return [page.proxy.index(i, 0).data() for i in range(page.proxy.rowCount())]


def test_discover_in_my_lists_filter(ctx, qtbot):
    page = _discover(ctx, qtbot)
    assert page.list_box.isHidden()                    # nothing to pick yet
    a, b = ctx.lists.create("Horror"), ctx.lists.create("Short")
    deep, lone = GameRef(itch_url="https://dev.itch.io/deep"), GameRef(itch_url="https://x.itch.io/lone", title="Lone")
    ctx.add_to_list(a.id, [deep])
    ctx.add_to_list(b.id, [lone])
    assert not page.list_box.isHidden()
    pick = lambda key: page.list_box.setCurrentIndex(page.list_box.findData(key))   # noqa: E731
    pick("*")
    assert _shown(page) == ["Deep down", "Lone"] and page.status.text() == "2 games in your lists"
    assert page.stack.currentWidget() is page.view and not page.clear_btn.isHidden()
    page.view.setCurrentIndex(page.proxy.index(1, 0))
    assert page.details.game.title == "Lone" and page.details.price_chip.isHidden()
    # a game taken out goes at once; the picked one stays picked and shown
    ctx.lists.remove_game(a.id, deep)
    ctx.lists_changed.emit()
    assert _shown(page) == ["Lone"] and page.view.currentIndex().data() == "Lone"
    assert page.details.game.title == "Lone"
    ctx.add_to_list(a.id, [deep])
    pick(a.id)
    assert _shown(page) == ["Deep down"]
    ctx.lists.rename(a.id, "Scary")
    ctx.lists_changed.emit()
    assert page.list_box.currentText() == "Scary" and page.status.text() == "1 game in “Scary”"
    # words look through the listed games only
    page.search.setText("nothing")
    assert _shown(page) == [] and page.stack.currentWidget() is page.no_results
    assert not page.api_box.isVisible()
    page.search.clear()
    page.price_box.setCurrentIndex(page.price_box.findData("store"))
    assert _shown(page) == [] and page.stack.currentWidget() is page.no_match
    assert "1 more left out" in page.status.text()
    page.price_box.setCurrentIndex(0)
    assert _shown(page) == ["Deep down"]
    ctx.lists.delete(a.id)
    ctx.lists_changed.emit()
    assert page.list_filter == "" and page._key()[0] == "engines"
    pick(b.id)
    ctx.lists.remove_game(b.id, lone)
    ctx.lists_changed.emit()
    assert page.stack.currentWidget() is page.nothing
    page.clear_filters()
    assert page.list_filter == "" and page.clear_btn.isHidden()


def test_discover_list_filter_waits_for_nothing_and_takes_the_index_when_it_comes(ctx, qtbot):
    from pspurp.core.game_index import Row
    page = _discover(ctx, qtbot)
    gl = ctx.lists.create("Horror")
    ctx.add_to_list(gl.id, [GameRef(itch_url="https://dev.itch.io/late", title="late")])
    page.list_box.setCurrentIndex(page.list_box.findData(gl.id))
    assert page.model.games[0].sparse
    page.index._swap({"dev/late": Row(0, "bitsy", "dev/late", title="Late", plat="h", price="$0.00")})
    page._index_lists_changed()
    assert _shown(page) == ["Late"] and page.model.games[0].price_label == "Free"
    # his own itch.io games are not narrowed, and the filter is still there afterwards
    page.show_view("owned")
    assert page._key()[0] == "owned"
    page.show_view("engines")
    assert _shown(page) == ["Late"]


def test_library_in_my_lists_filter(ctx, qtbot, monkeypatch):
    from pspurp.ui import library_page
    page = library_page.LibraryPage(ctx)
    qtbot.addWidget(page)
    menus = []

    def popup(menu, _under):
        sub = next((a.menu() for a in menu.actions() if a.menu()), None)
        menus.append([(a.text(), a.isChecked()) for a in sub.actions() if a.text()] if sub else None)
    monkeypatch.setattr(library_page, "_popup", popup)
    page._show_menu()
    assert menus == [None]                             # no listed game: not offered
    a, b = ctx.lists.create("Horror"), ctx.lists.create("Empty")
    ctx.add_to_list(a.id, [GameRef.from_record(ctx.library.get("g2"))])
    page.set_show("lists")
    assert _shown(page) == ["Beta Saga"]
    assert page.search_status_label.text().startswith("Showing 1 of 2 games: in your lists")
    page.set_show("list:" + a.id)
    page._show_menu()
    assert menus[-1] == [("Any of my lists", False), ("Horror (1)", True)]
    ctx.lists.rename(a.id, "Scary")
    ctx.lists_changed.emit()
    assert "in “Scary”" in page.search_status_label.text() and "Scary" in page.show_btn.toolTip()
    ctx.add_to_list(a.id, [GameRef.from_record(ctx.library.get("g1"))])
    assert _shown(page) == ["Alpha Quest", "Beta Saga"]
    for gid in ("g1", "g2"):
        ctx.lists.remove_game(a.id, GameRef.from_record(ctx.library.get(gid)))
    ctx.lists_changed.emit()
    assert _shown(page) == [] and page.search_status_label.text() == "No games in “Scary”"
    ctx.lists.delete(a.id)
    ctx.lists_changed.emit()
    assert page.proxy.show == "" and len(_shown(page)) == 2 and not page.show_btn.isChecked()


def test_painting_cards_reads_no_list_file(ctx, qtbot, monkeypatch):
    from pspurp.core import lists as core_lists
    from pspurp.ui.library_page import LibraryPage
    page = LibraryPage(ctx)
    qtbot.addWidget(page)
    page.show()
    gl = ctx.lists.create("Horror")
    ctx.add_to_list(gl.id, [GameRef.from_record(ctx.library.get("g1"))])
    calls = []
    monkeypatch.setattr(core_lists.GameLists, "load", lambda self: calls.append("load"))
    page.view.grab()
    built = ctx.lists._by_game
    page.view.grab()
    assert calls == [] and built is not None and ctx.lists._by_game is built    # one index, not one per paint
