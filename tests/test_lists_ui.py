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
