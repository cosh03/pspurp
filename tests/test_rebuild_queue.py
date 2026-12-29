"""Rebuild for the PSP: the background queue (Queued → downloading / unpacking / converting with a % → done or the
error in place, cancel), the rows that show it, and the temporary copy a rebuild imports staying out of the library
list and the PSP page's plan. No network."""
import json
import os
import threading
from dataclasses import dataclass

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from conftest import make_game  # noqa: E402
from pspurp.core import Library, PSPURPError, Settings, storage  # noqa: E402
from pspurp.core.importer import import_game  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui import rebuild_queue as RQ  # noqa: E402


# ---- the library: a rebuild's temporary copy is staged -----------------------------------------------------------
def test_staged_import_is_not_listed_nor_saved(tmp_path):
    lib = Library(tmp_path / "lib")
    a = import_game(make_game(tmp_path / "s" / "A", title="Alpha"), lib)
    with lib.staging():
        b = import_game(make_game(tmp_path / "s" / "B", title="Alpha again"), lib)
    assert lib.is_staged(b.id) and b.id in lib and lib.get(b.id) is b
    assert [g.id for g in lib.games()] == [a.id]                        # the library page / sync plan: one game
    saved = json.loads((lib.root / "library.json").read_text())
    assert [g["id"] for g in saved["games"]] == [a.id]                  # never written: a crash leaves no duplicate
    lib.drop_staged(b.id)
    assert b.id not in lib and not lib.is_staged(b.id)
    c = import_game(make_game(tmp_path / "s" / "C", title="Gamma"), lib)    # outside the block: a normal import
    assert not lib.is_staged(c.id) and {g.id for g in lib.games()} == {a.id, c.id}


def test_staging_is_per_thread(tmp_path):
    """A Discover download running at the same time in another thread is a normal import."""
    lib = Library(tmp_path / "lib")
    other = {}

    def worker():
        other["rec"] = import_game(make_game(tmp_path / "s" / "D", title="Delta"), lib)
    with lib.staging():
        t = threading.Thread(target=worker)
        t.start()
        t.join()
    assert not lib.is_staged(other["rec"].id) and [g.id for g in lib.games()] == [other["rec"].id]


def test_rebuild_copy_never_shows_while_it_converts(tmp_path, monkeypatch):
    """restore_from_path (Rebuild from the download on this PC): while the new copy is being made, the library lists
    one game; afterwards the game keeps its id and the copy is gone, so a plan made meanwhile never trips over it."""
    lib = Library(tmp_path / "lib")
    src = make_game(tmp_path / "s" / "A", title="Alpha")
    a = import_game(src, lib)
    from pspurp.core import importer
    real, seen = importer.import_game, {}

    def spy(path, library, **kw):
        rec = real(path, library, **kw)
        seen["listed"] = [g.id for g in library.games()]
        seen["staged"] = library.is_staged(rec.id)
        seen["copy"] = rec.id
        return rec
    monkeypatch.setattr(importer, "import_game", spy)
    storage.restore_from_path(lib, a.id, src, accept_different=True)
    assert seen["listed"] == [a.id] and seen["staged"]
    assert seen["copy"] not in lib and not lib.is_staged(seen["copy"]) and [g.id for g in lib.games()] == [a.id]


def test_rebuild_phases():
    P = storage.rebuild_phase
    assert [P("itch", f) for f in (0.0, 0.3, 0.5, 0.7, 1.0)] == ["downloading", "downloading", "unpacking",
                                                                  "converting", "converting"]
    assert [P("file", f) for f in (0.0, 0.2, 0.4, 1.0)] == ["unpacking", "unpacking", "converting", "converting"]


def test_failed_plan_is_retried_when_the_library_changed_meanwhile(tmp_path, monkeypatch):
    from pspurp.core import pending as P
    pc = P.PendingChanges.__new__(P.PendingChanges)
    pc._lock = threading.RLock()
    pc._dirty = False
    fps = iter([("before",), ("after",)])
    monkeypatch.setattr(pc, "_fingerprint", lambda: next(fps), raising=False)
    progress = []
    monkeypatch.setattr(pc, "_set_progress", progress.append, raising=False)

    class Sh:
        verified_ts, generation, meta, entries = 1.0, 1, {}, {}
    pc._shadow, pc._plan, pc._plan_key = Sh(), None, None
    pc._stale_games = set()
    pc._conn = type("C", (), {"hello": None, "state": None})()
    pc._fs = None
    pc.settings = Settings()
    pc.lib = None
    pc.on_psp, pc.on_change = [], (lambda what: None)
    monkeypatch.setattr(pc, "_layout", lambda: "per-game", raising=False)

    def boom(*a, **k):
        raise PSPURPError("That game is no longer in the library.")
    monkeypatch.setattr(P.sync_core, "plan", boom)
    pc._replan()
    assert pc._dirty                       # planned again at once, with the library as it is now


# ---- the queue -----------------------------------------------------------------------------------------------------
@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.save()
    c = AppContext(s, Library(tmp_path / "lib"))
    c.itch_token = "TOK"
    return c


def _games(ctx, tmp_path, *titles, source="file"):
    ids = []
    for t in titles:
        rec = import_game(make_game(tmp_path / "src" / t, title=t), ctx.library)
        if source == "file":
            rec.source = str(tmp_path / "src" / t)
        else:
            rec.source = ""
            rec.itch_url = "https://dev.itch.io/" + t.lower() if source == "itch" else ""
        ids.append(rec.id)
    return ids


class Runner:
    """Stands in for storage.rebuild: each game waits for ``release(id)``; may fail."""

    def __init__(self, fail=()):
        self.started, self.gates, self.fail = [], {}, set(fail)

    def gate(self, gid):
        return self.gates.setdefault(gid, threading.Event())

    def release(self, gid):
        self.gate(gid).set()

    def __call__(self, client, lib, gid, rtp_dir=None, progress=None, cancel=None):
        self.started.append(gid)
        progress(0.1, "Opening…")
        while not self.gate(gid).wait(0.02):
            cancel.check()
        progress(0.5, "Converting the visual novel for the PSP…")
        if gid in self.fail:
            raise PSPURPError("itch.io stopped the download halfway.")
        return ""


def test_queue_runs_one_at_a_time_with_phases_and_ends_in_place(ctx, tmp_path, qtbot):
    a, b = _games(ctx, tmp_path, "Alpha", "Beta")
    r = Runner(fail={b})
    q = ctx.rebuilds
    q.runner = r
    drained = []
    q.drained.connect(drained.append)
    items = q.enqueue([a, b])
    ia, ib = items
    assert q.enqueue([a]) == [ia]                                       # already queued: not twice
    assert a in ctx.busy and b in ctx.busy
    qtbot.waitUntil(lambda: r.started == [a] and ia.fraction == 0.1, timeout=3000)
    assert ia.state == RQ.UNPACKING and ia.label() == "Rebuilding: Unpacking… 10%"
    assert ib.state == RQ.QUEUED and ib.label() == "Queued for rebuild"
    r.release(a)
    qtbot.waitUntil(lambda: ia.state == RQ.DONE, timeout=3000)
    assert a not in ctx.busy and ia.label().startswith("Rebuilt")
    qtbot.waitUntil(lambda: r.started == [a, b], timeout=3000)
    r.release(b)
    qtbot.waitUntil(lambda: ib.state == RQ.FAILED, timeout=3000)
    assert ib.label() == "Rebuild failed: itch.io stopped the download halfway." and b not in ctx.busy
    qtbot.waitUntil(lambda: len(drained) == 1, timeout=3000)
    assert [it.game_id for it in drained[0]] == [a, b]                  # one summary for the run
    assert q.item_for(b) is ib                                          # the error stays on its rows
    r.fail.clear()
    again = q.enqueue([b])[0]                                           # Try again: a fresh item
    assert again is not ib and again.active


def test_phases_follow_the_progress(ctx, tmp_path, qtbot):
    (a,) = _games(ctx, tmp_path, "Alpha", source="itch")
    q = ctx.rebuilds
    seen = []

    def runner(client, lib, gid, rtp_dir=None, progress=None, cancel=None):
        for f in (0.2, 0.5, 0.8, 1.0):
            progress(f, "")
        return "“Alpha” changed on itch.io since you added it."
    q.runner = runner
    q.progress.connect(lambda it: seen.append(it.state))
    it = q.enqueue([a])[0]
    assert it.state == RQ.DOWNLOADING
    qtbot.waitUntil(lambda: it.state == RQ.DONE, timeout=3000)
    assert seen[:3] == ["downloading", "unpacking", "converting"] and "changed on itch.io" in it.message


def test_cancel_waiting_and_running(ctx, tmp_path, qtbot):
    a, b = _games(ctx, tmp_path, "Alpha", "Beta")
    r = Runner()
    q = ctx.rebuilds
    q.runner = r
    drained = []
    q.drained.connect(drained.append)
    ia, ib = q.enqueue([a, b])
    qtbot.waitUntil(lambda: r.started == [a], timeout=3000)
    q.cancel(b)                                                         # waiting: leaves the queue
    assert q.item_for(b) is None and b not in ctx.busy
    q.cancel(a)                                                         # running: stops
    assert ia.label() == "Stopping…"
    qtbot.waitUntil(lambda: q.item_for(a) is None and q.job is None, timeout=3000)
    assert a not in ctx.busy and not drained                            # nothing ended: no summary
    assert {g.id for g in ctx.library.games()} == {a, b}


def test_games_that_cannot_be_rebuilt_fail_at_once_with_the_reason(ctx, tmp_path, qtbot):
    (n,) = _games(ctx, tmp_path, "Nowhere", source="none")
    (i,) = _games(ctx, tmp_path, "Itchy", source="itch")
    ctx.itch_token = None
    drained = []
    ctx.rebuilds.drained.connect(drained.append)
    a, b = ctx.rebuilds.enqueue([n, i])
    assert a.state == RQ.FAILED and "can't rebuild it by itself" in a.error
    assert b.state == RQ.FAILED and "Sign in to itch.io" in b.error
    assert len(drained) == 1 and len(drained[0]) == 2 and not ctx.busy


# ---- the rows ------------------------------------------------------------------------------------------------------
def test_live_model_rows_show_the_rebuild(ctx, tmp_path, qtbot):
    from test_psp_live import FakeCore, Item
    from pspurp.ui.psp_live import LivePspModel

    @dataclass
    class GItem(Item):
        game_id: str = ""
        rebuild: str = ""
    (a,) = _games(ctx, tmp_path, "Alpha")
    core = FakeCore()
    core._items = [GItem("game:a", "new", "Alpha", game_id=a, rebuild="too-old"), GItem("game:b", "new", "Beta")]
    r = Runner()
    ctx.rebuilds.runner = r
    m = LivePspModel(core, Settings(), rebuilds=ctx.rebuilds)
    m.rebuild(a)
    c = m.change("game:a")
    assert c.rb_state in ("queued", "unpacking") and m.change("game:b").rb_state == ""
    qtbot.waitUntil(lambda: m.change("game:a").rb_progress == 0.1, timeout=3000)
    assert m.change("game:a").rb_text == "Rebuilding: Unpacking… 10%"
    m.cancel_rebuild(a)
    qtbot.waitUntil(lambda: m.change("game:a").rb_state == "", timeout=3000)


def test_hub_rows_turn_into_progress(qapp, qtbot):
    from test_psp_hub import linked, visible
    from pspurp.ui.psp_hub import PspHubPage
    from pspurp.ui.psp_model import Change, FakePspModel, OnPspRow
    theme.apply(qapp, dark=False)
    base = dict(game_id="n", rebuild="too-old", selected=False)
    m = FakePspModel(linked(), [Change("game:n", "new", "Tiny Novel", 5 << 20, "Needs a rebuild", **base)])
    p = PspHubPage(m)
    qtbot.addWidget(p)
    p.resize(900, 700)
    p.show()
    row = p.rows["game:n"]

    def show(**kw):
        m.changes = [Change("game:n", "new", "Tiny Novel", 5 << 20, "Needs a rebuild", **base, **kw)]
        m.changes_changed.emit()
    show(rb_state="queued", rb_text="Queued for rebuild")
    assert row.chip.text() == "Queued" and visible(row.rb_cancel) and not visible(row.rebuild_btn)
    show(rb_state="converting", rb_progress=0.34, rb_text="Rebuilding: Converting… 34%")
    assert visible(row.bar) and row.bar.value() == 340 and row.reason.text() == "Rebuilding: Converting… 34%"
    row.rb_cancel.click()
    assert m.calls[-1] == ("cancel_rebuild", "n")
    show(rb_state="failed", rb_text="Rebuild failed: itch.io stopped the download halfway.")
    assert "stopped the download" in row.reason.text() and row.chip.text() == "Rebuild failed"
    assert visible(row.rebuild_btn) and row.rebuild_btn.text() == "Try again" and not visible(row.bar)
    show(rb_state="done", rb_text="Rebuilt ✓ The next sync copies the new build.")
    assert row.chip.text() == "Rebuilt" and not visible(row.rebuild_btn) and not visible(row.rb_cancel)

    key = "PSP/GAME/PSPURP/games/n"
    m.set_on_psp([OnPspRow(key, "Tiny Novel", "Ren'Py", 5 << 20, "synced", True, 0, note="Needs a rebuild",
                           rebuild="too-old", game_id="n", rb_state="converting", rb_progress=0.5,
                           rb_text="Rebuilding: Converting… 50%")])
    w = p.psp_rows[key]
    assert "Converting… 50%" in w.meta.text() and not w.bar.isHidden() and w.bar.value() == 500
    assert not w.rb_cancel.isHidden()
    assert [a.text() for a in w.menu.actions() if "ebuild" in a.text()] == ["Cancel rebuild"]
    w.rb_cancel.click()
    assert m.calls[-1] == ("cancel_rebuild", "n")


def test_game_page_rebuild_button_becomes_progress(ctx, tmp_path, qtbot):
    from pspurp.ui.game_detail import GameDetailDialog
    (a,) = _games(ctx, tmp_path, "Alpha")
    r = Runner()
    ctx.rebuilds.runner = r
    d = GameDetailDialog(ctx, a, None)
    qtbot.addWidget(d)
    assert d.rb_panel is None
    ctx.rebuilds.enqueue([a])
    qtbot.waitUntil(lambda: d.rb_panel is not None and d.rb_panel.bar.value() == 100, timeout=3000)
    assert d.rb_panel.message.text().startswith("Rebuilding: Unpacking… 10%")
    d.rb_panel.cancel_btn.click()                       # the panel's Cancel stops it
    qtbot.waitUntil(lambda: ctx.rebuilds.item_for(a) is None and d.rb_panel is None, timeout=3000)
    r.fail.add(a)
    ctx.rebuilds.enqueue([a])
    r.release(a)
    qtbot.waitUntil(lambda: ctx.rebuilds.item_for(a).state == RQ.FAILED and d.rb_panel is None, timeout=3000)
    from PySide6.QtWidgets import QLabel
    assert any("Rebuild failed: itch.io stopped" in lb.text() for lb in d.compat_card.findChildren(QLabel))
    d.close()


def test_game_page_rebuild_button_says_why_it_is_off(ctx, tmp_path, qtbot, monkeypatch):
    from pspurp.core.systems import base
    from pspurp.ui.game_detail import GameDetailDialog
    (a,) = _games(ctx, tmp_path, "Alpha")
    monkeypatch.setattr(base, "rebuild_hint", lambda rec, gdir: "Built by an older PSPURP: rebuild it.")
    d = GameDetailDialog(ctx, a, None)
    qtbot.addWidget(d)
    assert d.rebuild_btn.isEnabled() and d.rebuild_btn.toolTip().startswith("Convert it again")
    ctx.set_busy(a, True)
    d._fill_compat()
    assert not d.rebuild_btn.isEnabled() and d.rebuild_btn.toolTip().startswith("Being worked on")
    ctx.set_busy(a, False)
    rec = ctx.library.get(a)
    rec.source, rec.itch_url = str(tmp_path / "gone.zip"), ""      # nothing to rebuild from
    d._fill_compat()
    # ... but from the download the user picks: the button asks for it
    assert d.rebuild_btn.isEnabled() and "Asks for the game's original download" in d.rebuild_btn.toolTip()
    from pspurp.ui import storage_ui
    asked, picked = [], [""]
    monkeypatch.setattr(storage_ui, "pick_original", lambda parent, title: asked.append(title) or picked[0])
    d.rebuild_btn.click()
    assert asked == ["Alpha"] and not ctx.rebuilds.items            # not now: nothing happens
    got = []
    ctx.rebuilds.runner = lambda client, lib, gid, progress=None, cancel=None, rtp_dir=None, path=None: \
        got.append((gid, path)) or ""
    picked[0] = str(tmp_path / "src" / "Alpha")
    d.rebuild_btn.click()
    qtbot.waitUntil(lambda: got == [(a, picked[0])] and ctx.rebuilds.job is None, timeout=3000)
    d.close()


def test_psp_page_rebuild_asks_for_the_download_nobody_knows(ctx, tmp_path, qtbot, monkeypatch):
    """A game added from a file (its record holds only the file's name): Rebuild on the PSP page asks for it."""
    from test_psp_live import FakeCore
    from pspurp.ui import storage_ui
    from pspurp.ui.psp_hub import PspHubPage
    from pspurp.ui.psp_live import LivePspModel
    here, gone = _games(ctx, tmp_path, "Here", "Gone")
    ctx.library.get(gone).source = "Gone.zip"
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Gone.zip").write_bytes(b"some other file of that name")
    model = LivePspModel(FakeCore(), ctx.settings, rebuilds=ctx.rebuilds)
    page = PspHubPage(model)
    qtbot.addWidget(page)
    asked, got = [], []
    monkeypatch.setattr(storage_ui, "pick_original", lambda parent, title: asked.append(title) or "/dl/Gone-2.zip")
    ctx.rebuilds.runner = lambda client, lib, gid, progress=None, cancel=None, rtp_dir=None, path=None: \
        got.append((gid, path)) or ""
    page._rebuild(here)
    page._rebuild(gone)
    qtbot.waitUntil(lambda: len(got) == 2, timeout=3000)
    assert asked == ["Gone"] and got == [(here, None), (gone, "/dl/Gone-2.zip")]


def test_game_page_is_not_kept_alive_by_its_own_rows(ctx, tmp_path, qtbot):
    """No row of the game page holds the page (a lambda with ``self`` in a child's connection does): when such a row
    went by deleteLater after the last other reference had gone, its destructor freed the page, which deleted the
    half-destroyed row again (heap corruption at the end of test_game_page_rebuild_button_becomes_progress under
    load)."""
    import gc
    import weakref
    from pspurp.ui.game_detail import GameDetailDialog
    (a,) = _games(ctx, tmp_path, "Alpha")
    r = Runner()
    ctx.rebuilds.runner = r
    d = GameDetailDialog(ctx, a, None)
    ctx.rebuilds.enqueue([a])
    qtbot.waitUntil(lambda: d.rb_panel is not None and d.rb_panel.bar.value() == 100, timeout=3000)
    page = weakref.ref(d)
    del d
    gc.collect()
    alive = page() is not None
    ctx.rebuilds.cancel(a)                 # first, so a failure doesn't leave the worker thread running at exit
    qtbot.waitUntil(lambda: ctx.rebuilds.job is None, timeout=3000)
    assert not alive


def _item(i, state=RQ.DONE, message="", error="", details=""):
    from types import SimpleNamespace
    return SimpleNamespace(state=state, title=f"Game {i}", message=message, error=error, details=details)


def test_rebuild_summary_lists_a_few_names_then_how_many_more():
    """A rebuild of the whole library: "Rebuilt: A, B, … and 14 more", never one name per game."""
    s = RQ.rebuild_summary([_item(i) for i in range(20)])
    assert s.kind == "ok" and not s.failed and not s.has_notes and s.title == "Rebuild finished"
    assert s.line.startswith("Rebuilt: Game 0, Game 1") and "and 14 more." in s.line and "new builds" in s.line
    assert "the new build to the PSP" in RQ.rebuild_summary([_item(0)]).line
    assert RQ.rebuild_summary([]) is None
    some = RQ.rebuild_summary([_item(0), _item(1, RQ.FAILED, error="disk full", details="tb")])
    assert some.kind == "warn" and some.failed and some.line == "Rebuilt Game 0; Game 1 didn't work."
    assert "Game 1: disk full" in some.full and some.details == "tb" and some.title == "Some rebuilds didn't work"
    none = RQ.rebuild_summary([_item(1, RQ.FAILED, error="disk full")])
    assert none.kind == "danger" and none.line == "Rebuild didn't work: Game 1." and none.title == "Rebuild didn't work"
