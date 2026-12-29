"""The background itch.io download queue: one at a time, in order; cancel, retry, kept across restarts. No network."""
import os
import threading

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pspurp.core import Cancelled, ItchError, Library, Settings, itch  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.download_queue import CONVERTING, DONE, FAILED, QUEUED, DownloadQueue, failure_reason  # noqa: E402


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
    c.itch_token = "TOK"
    return c


class Runner:
    """Stands in for itch.download_and_import: each game waits for ``release(slug)``; may fail once."""

    def __init__(self, fail_first=()):
        self.started, self.gates, self.fail = [], {}, set(fail_first)

    def gate(self, slug):
        return self.gates.setdefault(slug, threading.Event())

    def release(self, slug):
        self.gate(slug).set()

    def __call__(self, client, game, upload, library, rtp_dir=None, auto_rtp=False, progress=None, cancel=None, ask=None,
                 ram_mb=None):
        self.started.append(game.slug)
        progress(0.2, "Downloading… 1.0 of 5.0 MB")
        while not self.gate(game.slug).wait(0.02):
            cancel.check()
        cancel.check()
        if game.slug in self.fail:
            self.fail.discard(game.slug)
            self.gates.pop(game.slug)
            raise ItchError("itch.io stopped the download halfway.")
        progress(0.7, "Converting…")
        return type("Rec", (), {"id": game.slug})()


def _game(slug):
    return itch.ItchGame(url=f"https://dev.itch.io/{slug}", title=slug.title(), price_text="$0.00")


def _queue(ctx, runner):
    ctx.downloads.runner = runner
    return ctx.downloads


def test_one_at_a_time_in_order(ctx, qtbot):
    r = Runner()
    q = _queue(ctx, r)
    a, b, c = (q.enqueue(_game(s), itch.Upload(i, f"{s}.zip")) for i, s in enumerate(("a", "b", "c")))
    assert q.enqueue(_game("b"), itch.Upload(9, "other.zip")) is b          # already waiting: not twice
    qtbot.waitUntil(lambda: r.started == ["a"], timeout=3000)
    assert q.running is a and [b.state, c.state] == [QUEUED, QUEUED] and len(q.pending()) == 3
    qtbot.waitUntil(lambda: a.fraction == 0.2 and "1.0 of 5.0 MB" in a.message, timeout=3000)
    r.release("c")                      # c can't jump the line
    r.release("a")
    qtbot.waitUntil(lambda: a.state == DONE, timeout=3000)
    assert a.record.id == "a" and a.badge() == "Added ✓"
    qtbot.waitUntil(lambda: r.started == ["a", "b"], timeout=3000)
    r.release("b")
    qtbot.waitUntil(lambda: c.state == DONE, timeout=3000)
    assert r.started == ["a", "b", "c"] and not q.pending()


def test_cancel_waiting_and_running(ctx, qtbot):
    r = Runner()
    q = _queue(ctx, r)
    a = q.enqueue(_game("a"), itch.Upload(1, "a.zip"))
    b = q.enqueue(_game("b"), itch.Upload(2, "b.zip"))
    c = q.enqueue(_game("c"), itch.Upload(3, "c.zip"))
    qtbot.waitUntil(lambda: q.running is a, timeout=3000)
    q.cancel(b)                                         # waiting: just leaves the queue
    assert b not in q.items and q.item_for(b.game.url) is None
    q.cancel(a)                                         # running: stops, then the next one starts
    qtbot.waitUntil(lambda: r.started == ["a", "c"], timeout=3000)
    assert a not in q.items and q.running is c
    r.release("c")
    qtbot.waitUntil(lambda: c.state == DONE, timeout=3000)


def test_failure_shows_and_retry_requeues(ctx, qtbot):
    r = Runner(fail_first={"a"})
    q = _queue(ctx, r)
    a = q.enqueue(_game("a"), itch.Upload(1, "a.zip"))
    b = q.enqueue(_game("b"), itch.Upload(2, "b.zip"))
    r.release("a")
    qtbot.waitUntil(lambda: a.state == FAILED, timeout=3000)
    assert a.error == "itch.io stopped the download halfway." and a.badge() == "Failed: itch.io stopped the download halfway"
    qtbot.waitUntil(lambda: q.running is b, timeout=3000)   # the queue goes on
    q.retry(a)
    assert a.state == QUEUED and q.items[-1] is a
    r.release("b")
    qtbot.waitUntil(lambda: r.started == ["a", "b", "a"], timeout=3000)
    r.release("a")
    qtbot.waitUntil(lambda: a.state == DONE, timeout=3000)


def test_failure_chip_says_why():
    from pspurp.core.errors import UnsupportedGameError
    from pspurp.core.systems import love
    err = UnsupportedGameError(love.LUAJIT_MSG, love.LUAJIT_ENGINE)
    assert failure_reason(err, str(err)) == "LÖVE (compiled LuaJIT code) – won't run on PSP"
    assert failure_reason(ItchError("x"), "The download stopped before the file was complete. Please try again.") \
        == "The download stopped before the file was complete"
    assert failure_reason(RuntimeError("boom"), "Something unexpected went wrong.") == ""   # no "KeyError – retry"
    assert len(failure_reason(None, "a" * 200)) == 58


def test_waiting_games_survive_a_restart(ctx, qtbot):
    ctx.itch_token = None                                   # signed out: nothing starts, the games wait
    q = ctx.downloads
    q.enqueue(_game("a"), itch.Upload(1, "a.zip", size=123, platforms=["windows"]), "pico8")
    q.enqueue(_game("b"), itch.Upload(2, "b.zip"))
    assert q.running is None and q.path.is_file()
    again = DownloadQueue(ctx, runner=Runner())
    assert [(it.game.title, it.upload.id, it.upload.size, it.system) for it in again.items] == \
        [("A", 1, 123, "pico8"), ("B", 2, 0, "")]
    again.cancel(again.items[0])
    again.cancel(again.items[0])
    assert not again.path.exists()                          # nothing waiting: no file left behind
    # signing in starts what waits
    r = Runner()
    q.runner = r
    ctx.itch_token = "TOK"
    ctx.itch_changed.emit()
    qtbot.waitUntil(lambda: r.started == ["a"], timeout=3000)
    r.release("a")
    r.release("b")
    qtbot.waitUntil(lambda: not q.pending(), timeout=3000)


def test_discover_card_panel_and_sidebar_follow_the_queue(ctx, qtbot, monkeypatch):
    from pspurp.ui import main_window
    from pspurp.ui.main_window import MainWindow
    monkeypatch.setattr(main_window, "confirm", lambda *a, **k: True)
    r = Runner()
    ctx.downloads.runner = r
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    d = win.discover
    games = [_game("a"), _game("b")]
    d.model.set_games(games)
    d.stack.setCurrentWidget(d.view)
    a = ctx.downloads.enqueue(games[0], itch.Upload(1, "a.zip"))
    b = ctx.downloads.enqueue(games[1], itch.Upload(2, "b.zip"))
    assert win.nav[1].badge == "2" and "Downloading A" in win.nav[1].toolTip()
    d.details.show_game(games[1])
    assert d.details.progress.isVisibleTo(d.details) and "Queued" in d.details.progress.message.text()
    assert b.badge() == "Queued" and not d.details.primary.isVisibleTo(d.details)
    d.details.show_game(games[0])
    qtbot.waitUntil(lambda: "1.0 of 5.0 MB" in d.details.progress.message.text(), timeout=3000)
    d.details.progress.cancel_btn.click()                   # Cancel in the panel stops it
    qtbot.waitUntil(lambda: a not in ctx.downloads.items, timeout=3000)
    assert win.nav[1].badge == "1"
    r.release("b")
    qtbot.waitUntil(lambda: b.state == DONE, timeout=3000)
    assert win.nav[1].badge == "" and not d.details.progress.isVisibleTo(d.details)
    assert b.state != CONVERTING
