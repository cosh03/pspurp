"""UI of game updates (Library chip + Update button + More menu, game details) and of the PSP's sync status
while no memory stick is open (PSP page + sidebar). Offscreen, no network."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pspurp.core import Library, Settings, game_updates as gu, itch, psp_link, psp_snapshot, sync  # noqa: E402
from pspurp.core.importer import import_game  # noqa: E402
from pspurp.core.settings import Layout  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.game_detail import GameDetailDialog  # noqa: E402
from pspurp.ui.main_window import MainWindow  # noqa: E402

from test_game_updates import URL, _world  # noqa: E402
from test_itch import _game_zip  # noqa: E402
from test_twoway import game_src  # noqa: E402


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(psp_link, "usb_mode", lambda *a, **k: psp_link.USB_NONE)   # whatever is on this PC's USB
    import pspurp.ui.psp_page as pp
    monkeypatch.setattr(pp, "scan_drives", lambda: ([], []))
    import pspurp.ui.game_updates_ui as gui
    monkeypatch.setattr(gui, "show_info", lambda *a, **k: None)    # no modal boxes in tests
    monkeypatch.setattr(gui, "show_error", lambda *a, **k: pytest.fail(f"error box: {a}"))
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.save()
    return AppContext(s, Library(tmp_path / "lib"))


def test_update_from_the_library_and_details(ctx, qtbot, tmp_path):
    v1, v2 = _game_zip(tmp_path / "a"), _game_zip(tmp_path / "b", title="Pocket Quest II")
    ups = [{"id": 2, "filename": "PocketQuest-v1.0-win.zip", "size": len(v1), "p_windows": True,
            "created_at": "2026-01-01T00:00:00Z"}]
    http, keyed = _world(tmp_path, ups, (v1, v2))
    ctx.itch_http, ctx.itch_token = http, "T"
    c = itch.ItchClient("T", http)
    g = itch.ItchGame(URL, "Pocket Quest", price_text="$0.00")
    rec = itch.download_and_import(c, g, itch.prepare_download(c, g).uploads[0], ctx.library)
    ctx.library.set_notes(rec.id, "my notes")
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    page = win.library
    assert not page.update_btn.isVisible() and page.more_btn.isVisible()
    keyed["uploads"] = ups + [{"id": 3, "filename": "PocketQuest-v1.1-win.zip", "size": len(v2), "p_windows": True,
                               "created_at": "2026-02-01T00:00:00Z"}]
    gu.check_games(c, ctx.library, [rec])
    ctx.library_changed.emit()
    assert page.update_btn.isVisible() and page.update_btn.text() == "Update 1 game"
    assert page.update_all_action.isEnabled() and "(1)" in page.update_all_action.text()
    tip = page.model.data(page.model.index(0), 3)      # ToolTipRole
    assert "PocketQuest-v1.1-win.zip" in tip
    dlg = GameDetailDialog(ctx, rec.id, win)
    qtbot.addWidget(dlg)
    assert dlg.update_card.isVisibleTo(dlg) and "PocketQuest-v1.1-win.zip" in _texts(dlg.update_card)
    asked = []
    ctx.game_updates.update = lambda ids, parent, **k: asked.append(("update", ids, parent))
    ctx.game_updates.check_one = lambda gid, parent: asked.append(("check", gid, parent))
    _button(dlg.update_card, "Update").click()           # the card's buttons act on this game
    del ctx.game_updates.update
    assert asked == [("update", [rec.id], dlg)]
    with qtbot.waitSignal(ctx.game_updates.changed, timeout=60000):
        ctx.game_updates.update([rec.id], None, done=lambda *_: None)
    r = ctx.library.get(rec.id)
    assert r.origin["upload_id"] == 3 and r.notes.startswith("my notes") and gu.available(r) is None
    assert not page.update_btn.isVisible() and rec.id not in ctx.busy
    assert "Updated on" in _texts(dlg.update_card)
    _button(dlg.update_card, "Check now").click()
    del ctx.game_updates.check_one
    assert asked[1:] == [("check", rec.id, dlg)]
    dlg.reject()


def _button(card, text):
    """The card's live button (rows it replaced wait for deleteLater, so findChildren still sees them)."""
    from PySide6.QtWidgets import QPushButton
    live = []

    def walk(lay):
        for i in range(lay.count()):
            it = lay.itemAt(i)
            if it.widget() is not None:
                w = it.widget()
                live.extend([w] if isinstance(w, QPushButton) else w.findChildren(QPushButton))
            elif it.layout() is not None:
                walk(it.layout())
    walk(card.body)
    (b,) = [b for b in live if b.text() == text]
    return b


def _texts(w):
    from PySide6.QtWidgets import QLabel
    return " ".join(lb.text() for lb in w.findChildren(QLabel))


def test_psp_status_without_the_card(ctx, qtbot, tmp_path):
    lib = ctx.library
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    card = tmp_path / "card"
    (card / "PSP" / "GAME").mkdir(parents=True)
    sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id]))
    psp_snapshot.record(lib, card, Layout.PER_GAME, sync.card_status(lib, card, Layout.PER_GAME), label="STICK")
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    qtbot.waitUntil(lambda: win.psp.offline_pending is not None, timeout=20000)
    assert win.psp.offline_pending.up_to_date and win.psp.offline.isVisibleTo(win.psp)
    assert win.psp.offline.headline.text().startswith("Up to date with your PSP (last synced")
    qtbot.waitUntil(lambda: win.nav[2].sub == "Up to date", timeout=5000)
    assert win.nav[2].badge == ""
    # a new game: the page and the sidebar follow
    import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), lib)
    ctx.library_changed.emit()
    qtbot.waitUntil(lambda: win.psp.offline_pending.new == ["Beta Game"], timeout=20000)
    assert win.psp.offline.headline.text() == "Next time you plug in: 1 new game."
    qtbot.waitUntil(lambda: win.nav[2].sub == "1 to sync" and win.nav[2].badge == "1", timeout=5000)
    # the count shows once; with a big library it still fits next to the badge (was cut to "87 to s…")
    from PySide6.QtGui import QFontMetrics
    b = win.nav[2]
    b.set_badge("87")
    room = b.width() - b.PAD_X - (b._badge_w() + theme.sp(2)) - b.text_x()
    assert QFontMetrics(b._fonts()[1]).horizontalAdvance("87 to sync") <= room


def test_quiet_daily_check(ctx, qtbot, tmp_path):
    from pspurp.ui.game_updates_ui import GameUpdates
    import pspurp.ui.game_updates_ui as gui
    gui.AUTO_DELAY = 0.0
    v1, v2 = _game_zip(tmp_path / "a"), _game_zip(tmp_path / "b", title="Pocket Quest II")
    ups = [{"id": 2, "filename": "PocketQuest-v1.0-win.zip", "size": len(v1), "p_windows": True,
            "created_at": "2026-01-01T00:00:00Z"}]
    http, keyed = _world(tmp_path, ups, (v1, v2))
    ctx.itch_http, ctx.itch_token = http, "T"
    c = itch.ItchClient("T", http)
    g = itch.ItchGame(URL, "Pocket Quest", price_text="$0.00")
    rec = itch.download_and_import(c, g, itch.prepare_download(c, g).uploads[0], ctx.library)
    keyed["uploads"] = ups + [{"id": 3, "filename": "PocketQuest-v1.1-win.zip", "size": len(v2), "p_windows": True,
                               "created_at": "2026-02-01T00:00:00Z"}]
    upd = GameUpdates(ctx)
    ctx.settings.game_updates = False
    upd.auto_check()
    assert upd.check_job is None                    # setting off: nothing
    ctx.settings.game_updates = True
    with qtbot.waitSignal(upd.changed, timeout=20000):
        upd.auto_check()                            # never checked, not in the index: checked now
    assert gu.available(ctx.library.get(rec.id)) and ctx.settings.game_updates_at > 0
    n = len(http.calls)
    upd.auto_check()                                # once a day
    assert upd.check_job is None and len(http.calls) == n


def test_check_now_while_the_quiet_check_runs(ctx, qtbot, tmp_path, monkeypatch):
    """Asking for a check while the quiet daily one runs used to do nothing (and the menu item / Check now button
    stayed greyed out until it ended): the quiet check now gives way and the player's check runs right after."""
    import threading
    import time as _time
    from pspurp.core.jobs import Cancelled
    from pspurp.ui.game_updates_ui import GameUpdates
    import pspurp.ui.game_updates_ui as gui
    gui.AUTO_DELAY = gui.MANUAL_DELAY = 0.0
    v1, v2 = _game_zip(tmp_path / "a"), _game_zip(tmp_path / "b", title="Pocket Quest II")
    ups = [{"id": 2, "filename": "PocketQuest-v1.0-win.zip", "size": len(v1), "p_windows": True,
            "created_at": "2026-01-01T00:00:00Z"}]
    http, keyed = _world(tmp_path, ups, (v1, v2))
    ctx.itch_http, ctx.itch_token = http, "T"
    c = itch.ItchClient("T", http)
    g = itch.ItchGame(URL, "Pocket Quest", price_text="$0.00")
    rec = itch.download_and_import(c, g, itch.prepare_download(c, g).uploads[0], ctx.library)
    keyed["uploads"] = ups + [{"id": 3, "filename": "PocketQuest-v1.1-win.zip", "size": len(v2), "p_windows": True,
                               "created_at": "2026-02-01T00:00:00Z"}]
    real, calls, started = gu.check_games, [], threading.Event()

    def check_games(client, lib, todo, progress=None, cancel=None):
        calls.append(len(calls))
        if len(calls) == 1:                         # the quiet check: slow, until it is told to stop
            started.set()
            t0 = _time.monotonic()
            while not cancel.cancelled and _time.monotonic() - t0 < 10:
                _time.sleep(0.01)
            raise Cancelled()
        return real(client, lib, todo, progress, cancel)
    monkeypatch.setattr(gu, "check_games", check_games)
    asked = []
    monkeypatch.setattr(gui, "confirm", lambda *a, **k: asked.append(a[1]) and False)
    infos = []
    monkeypatch.setattr(gui, "show_info", lambda *a, **k: infos.append(a[1]))
    upd = GameUpdates(ctx)
    ctx.settings.game_updates = True
    upd.auto_check()
    assert started.wait(10) and upd.check_job is not None
    assert not upd.checking and upd.can_check        # the quiet check doesn't block a click
    upd.check_now(None)
    assert upd.checking and not upd.can_check
    upd.check_now(None)                              # a second click while waiting: nothing more
    qtbot.waitUntil(lambda: bool(asked), timeout=20000)
    assert calls == [0, 1] and asked == ["Updates available"] and gu.available(ctx.library.get(rec.id))
    qtbot.waitUntil(lambda: upd.check_job is None and not upd.checking, timeout=5000)
    upd.update_job = object()                        # games updating: the answer says so instead of nothing
    upd.check_now(None)
    assert infos == ["Updating games"] and upd.check_job is None
    upd.update_job = None
