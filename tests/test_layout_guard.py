"""Cheap layout guards (offscreen): at the minimum window size no page scrolls sideways, wrapped text
fits the room it was given, and dialog inputs are never squashed below their natural height."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QAbstractScrollArea, QApplication,  # noqa: E402
                               QComboBox, QLabel, QLineEdit, QScrollArea)

from pspurp.core import ItchGame, Library, Settings, import_game  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.main_window import MainWindow  # noqa: E402
from pspurp.ui.translate_dialog import TranslateDialog  # noqa: E402

from conftest import make_game  # noqa: E402

MIN_SIZE = (900, 620)
LONG = "i got turned into a girl and this yuri death angel will only turn me back if i can find all the hidden props"
CJK = "MtF 妹抖行动 夢日記 ゆめにっき リメイク版"
URL_DESC = ("Averyveryverylongunbrokenwordthatshouldnotforcehorizontalscrolling and a link "
            "https://example.itch.io/some/really/long/path/to/a/game/page?with=query&and=more. " + "Words. " * 40)


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.save()
    from test_itch import FakeHttp
    c = AppContext(s, Library(tmp_path / "lib"))
    c.itch_http = FakeHttp()
    rec = import_game(make_game(tmp_path / "src", "Long Quest"), c.library)
    c.library.set_title(rec.id, LONG)
    c.library_changed.emit()
    return c


def _shown(w) -> bool:
    p = w
    while p is not None:
        if not p.isVisible():
            return False
        if p.isWindow():
            return True
        p = p.parentWidget()
    return True


def layout_problems(root) -> list[str]:
    out = []
    for w in root.findChildren(QAbstractScrollArea):
        if _shown(w) and isinstance(w, QScrollArea) and w.horizontalScrollBar().maximum() > 0:
            out.append(f"sideways scroll in {type(w).__name__}#{w.objectName()} ({w.horizontalScrollBar().maximum()}px)")
        elif _shown(w) and w.horizontalScrollBar().isVisible():
            out.append(f"horizontal scrollbar on {type(w).__name__}#{w.objectName()}")
    for lb in root.findChildren(QLabel):
        if not _shown(lb) or not lb.text() or lb.width() <= 0 or not lb.wordWrap():
            continue
        if lb.heightForWidth(lb.width()) > lb.height() + 1:
            out.append(f"wrapped text clipped: {lb.text()[:40]!r} needs {lb.heightForWidth(lb.width())} has {lb.height()}")
    for view in root.findChildren(QAbstractItemView):   # a placeholder laid out on a list's viewport
        vp = view.viewport()
        if not _shown(vp):
            continue
        for lb in vp.findChildren(QLabel):
            x = lb.mapTo(vp, QPoint(0, 0)).x()
            if _shown(lb) and lb.text() and (x < 0 or x + lb.width() > vp.width()):
                out.append(f"text cut by a list's edge: {lb.text()[:40]!r} spans {x}..{x + lb.width()} of {vp.width()}")
    inputs = root.findChildren(QComboBox) + root.findChildren(QLineEdit) + root.findChildren(QAbstractButton)
    for w in inputs:
        if _shown(w) and not isinstance(w.parentWidget(), QLineEdit) and w.height() < w.sizeHint().height() - 1:
            out.append(f"squashed input {type(w).__name__} {w.height()} < {w.sizeHint().height()}")
    return out


def _settle(qtbot, w, ms=150):
    """Let timers/jobs run, then apply every layout they asked for: a size hint changed in the wait's last
    event pass only posts a LayoutRequest, which would otherwise be measured stale (flaky under load)."""
    qtbot.wait(ms)
    for _ in range(5):   # nested layouts post their parents' requests while being applied
        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
    QApplication.processEvents()
    w.repaint()


def test_main_window_opens_within_a_small_screen(ctx, qtbot, monkeypatch):
    """The main window opened at 1180x760: on a 1366x768 laptop (728 px free under the panel) the title bar plus
    760 px ran under the panel. It now opens within the free area, never below its minimum size."""
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QScreen
    big = MainWindow(ctx)
    qtbot.addWidget(big)
    assert (big.width(), big.height()) == (1180, 760)          # a desktop screen: the usual size
    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 1366, 728))
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    assert win.width() == 1180 and win.height() == 728 - 40
    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 800, 560))
    tiny = MainWindow(ctx)
    qtbot.addWidget(tiny)
    assert (tiny.width(), tiny.height()) == MIN_SIZE              # smaller than that: the minimum, not less


def test_main_pages_at_minimum_size(ctx, qtbot):
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    win.resize(*MIN_SIZE)
    assert (win.minimumWidth(), win.minimumHeight()) == MIN_SIZE
    problems = {}
    for i, name in enumerate(("library", "discover", "psp", "saves", "settings")):
        win.show_page(i)
        _settle(qtbot, win)
        found = layout_problems(win)
        if found:
            problems[name] = found
    # Library search states (status line + no-match with its itch.io button)
    win.show_page(0)
    win.library.search.setText("zzz")
    _settle(qtbot, win)
    assert win.library.stack.currentWidget() is win.library.no_match
    assert "zzz" in win.library.no_match.button.text()
    if layout_problems(win):
        problems["library-nomatch"] = layout_problems(win)
    win.library.search.clear()
    assert not problems, problems


def test_sidebar_psp_entry_has_its_state_line_before_show(ctx, qtbot):
    """The PSP entry's sub-line ("Not connected", …) is there at construction, so the sidebar doesn't grow
    (34 -> 46 px) when the first status event lands after the window is shown."""
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    b = win.nav[2]
    assert b.sub
    win.show()   # polishes the style sheet font, so measure after it, before any event ran
    win.resize(*MIN_SIZE)
    before = b.sizeHint().height()
    _settle(qtbot, win, 400)
    assert b.sizeHint().height() == before
    assert b.height() >= b.sizeHint().height() - 1


def test_game_lists_empty_hint_fits_a_narrow_window(ctx, qtbot):
    """The Liked list's empty hint sits on the list's viewport at a fixed 380 px: at the minimum window size the
    viewport is ~360 px, so its end ("…it shows up here.") was cut off. It now wraps within the viewport."""
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    win.resize(*MIN_SIZE)
    win.show_page(win.PAGE_LISTS)
    _settle(qtbot, win, 300)
    lb = win.lists.empty_text
    assert lb.isVisible() and "shows up here" in lb.text()
    assert lb.width() <= lb.parentWidget().width()
    assert not layout_problems(win), layout_problems(win)
    win.resize(1180, 760)   # room again: back to its full width
    _settle(qtbot, win, 300)
    assert lb.width() == 380


def test_settle_applies_a_late_size_hint_change(ctx, qtbot):
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    win.resize(*MIN_SIZE)
    _settle(qtbot, win)
    b = win.nav[0]
    b.set_sub("Grown late")   # only posts a LayoutRequest
    assert b.height() < b.sizeHint().height() - 1
    _settle(qtbot, win, 0)
    assert b.height() >= b.sizeHint().height() - 1
    assert not layout_problems(win), layout_problems(win)


def test_discover_details_panel_never_scrolls_sideways(ctx, qtbot):
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    win.resize(*MIN_SIZE)
    win.show_page(1)
    games = [ItchGame(url="https://veryveryverylongauthornamewithoutspaces.itch.io/a", title=LONG, description=URL_DESC,
                      price_text="$0.00", platforms=["windows"]),
             ItchGame(url="https://minakokojima.itch.io/b", title=CJK, description="一个关于女仆的故事。" * 20,
                      price_text="$4.99", platforms=["html"])]
    st = win.discover._state()
    st.games, st.loaded, st.exhausted = list(games), True, True
    win.discover.model.set_games(games)
    win.discover.stack.setCurrentWidget(win.discover.view)
    for row in range(2):
        win.discover.view.setCurrentIndex(win.discover.proxy.index(row, 0))
        _settle(qtbot, win)
        d = win.discover.details
        assert d.isVisible()
        d._set_busy(True)
        d.progress.update_progress(0.2, "Downloading… 46.2 of 226.4 MB")
        _settle(qtbot, win)
        assert d.scroll.horizontalScrollBar().maximum() == 0
        assert d.scroll.widget().width() == d.scroll.viewport().width()
        assert d.title.width() <= d.scroll.viewport().width()
        assert not layout_problems(d), layout_problems(d)
        d._set_busy(False)
    # the search status line and the "keep looking" state
    win.discover.search.setText("nothing-like-this")
    _settle(qtbot, win)
    assert win.discover.search_status.isVisible()
    assert "nothing-like-this" in win.discover.search_status_label.text()
    assert win.discover.stack.currentWidget() in (win.discover.searching, win.discover.no_results)


def test_translate_dialog_small_size_scrolls_instead_of_squashing(ctx, qtbot):
    rec = ctx.library.games()[0]
    dlg = TranslateDialog(ctx, rec.id, None)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.resize(600, 500)
    dlg.estimate.setText("Uses your Claude plan · about 50 minutes\nCounts against your plan's usage (about $7.17 worth "
                         "of work).\n1338 lines of text")
    _settle(qtbot, dlg)
    assert dlg.size().width() >= 600 and dlg.size().height() >= 500
    for combo in (dlg.lang, dlg.provider):
        assert combo.height() >= combo.sizeHint().height() - 1
    assert not layout_problems(dlg), layout_problems(dlg)
    # cards below each other, never overlapping
    cards = [dlg.lang.parentWidget(), dlg.provider.parentWidget(), dlg.estimate_card]
    tops = [c.mapTo(dlg, c.rect().topLeft()).y() for c in cards]
    bottoms = [c.mapTo(dlg, c.rect().bottomLeft()).y() for c in cards]
    assert bottoms[0] < tops[1] and bottoms[1] < tops[2]
    assert dlg.estimate.heightForWidth(dlg.estimate.width()) <= dlg.estimate.height() + 1
    # the Start/Cancel row stays pinned inside the dialog
    assert dlg.start_btn.mapTo(dlg, dlg.start_btn.rect().bottomLeft()).y() <= dlg.height()


def test_psp_entry_shows_the_device_page(ctx, qtbot):
    """The PSP entry is the one device page (device_page.py over device_live.py): the WiFi switch is its
    Connection card's, the hub only renders the cards it hosts, the modding guide is one action away."""
    from pspurp.ui.device_page import DevicePage
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    assert isinstance(win.device_page, DevicePage) and win.stack.indexOf(win.device_page) >= 0
    assert win.psp_hub is win.device_page.hub and win.stack.indexOf(win.psp_hub) < 0
    assert win.device_page.isAncestorOf(win.device_page.conn.wifi_box)
    assert win.device.can("mod")
