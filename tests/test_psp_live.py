"""LivePspModel: core.pending.PendingChanges -> the PSP page's model (a stand-in core, no card)."""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pspurp.core import Settings  # noqa: E402
from pspurp.ui.psp_live import LivePspModel  # noqa: E402
from pspurp.ui.psp_model import DONE, FAILED, LINK, NOT_CONNECTED, RUNNING, WAITING  # noqa: E402


@dataclass
class Running:
    kind: str = ""
    dir: str = ""
    title: str = ""


@dataclass
class Hello:
    battery: Optional[int] = 80
    charging: bool = False
    free_bytes: Optional[int] = 5 << 30
    total_bytes: Optional[int] = 16 << 30
    running: Running = field(default_factory=Running)


@dataclass
class Conn:
    state: str = "disconnected"
    label: str = ""
    last_seen: float = 0.0
    hello: Optional[Hello] = None
    card_root: Optional[Path] = None

    @property
    def running(self):
        return self.hello.running if self.hello else Running()


@dataclass
class Item:
    key: str
    group: str
    title: str
    detail: str = ""
    subtitle: str = ""
    bytes: int = 1 << 20
    selected: bool = True
    asked: bool = False
    can_toggle: bool = True
    blocked: str = ""
    icon_png: bytes = b""
    icon_path: Optional[Path] = None


@dataclass
class Progress:
    phase: str = "idle"
    fraction: float = 0.0
    message: str = ""


@dataclass
class Outcome:
    done: list = field(default_factory=list)
    failed: dict = field(default_factory=dict)
    cancelled: bool = False
    finished_at: float = 1000.0


from PySide6.QtCore import QObject, Signal  # noqa: E402


class FakeCore(QObject):
    """PendingChangesModel's surface (ui/pending_model.py)."""
    itemsChanged = Signal()
    connectionChanged = Signal()
    progressChanged = Signal(str, float, str)
    syncFinished = Signal(object)
    itemProgress = Signal(str, float)
    clockChanged = Signal()

    def __init__(self):
        super().__init__()
        self._conn = Conn()
        self._progress = Progress()
        self.known = False
        self.last_outcome = None
        self._items = [Item("game:a", "new", "Alpha"), Item("game:b", "updates", "Beta"),
                       Item("save:c", "saves-from-psp", "Gamma")]
        self.calls = []

    def connection(self):
        return self._conn

    def progress(self):
        return self._progress

    def on_change(self, what):
        {"items": self.itemsChanged.emit, "connection": self.connectionChanged.emit,
         "progress": lambda: self.progressChanged.emit("", 0.0, ""),
         "result": lambda: self.syncFinished.emit(self.last_outcome)}[what]()

    _clock = None
    plan = None

    def clock(self):
        return self._clock

    def fix_clock(self, zone=False):
        self.calls.append(("fix", zone))
        return self._conn.state == "link"

    def answer_clock_zone(self, yes):
        self.calls.append(("zone", yes))

    def items(self):
        return list(self._items)

    def item(self, key):
        return next((i for i in self._items if i.key == key), None)

    def card_key(self):
        return "card"

    def set_selected(self, key, on):
        self.calls.append(("sel", key, on))
        self._items = [Item(**{**i.__dict__, "selected": on}) if i.key == key else i for i in self._items]
        self.on_change("items")

    def sync(self, keys=None):
        self.calls.append(("sync", keys))
        self._progress = Progress("syncing", 0.0, "Starting…")
        self.on_change("progress")
        return True

    def cancel(self):
        self.calls.append(("cancel",))

    def verify_now(self):
        self.calls.append(("verify",))

    def library_changed(self, *a):
        self.calls.append(("replan",))


@pytest.fixture
def setup(qapp, qtbot, tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path))
    core, s = FakeCore(), Settings()
    saved = []
    m = LivePspModel(core, s, save_settings=lambda: saved.append(1))
    return core, s, m, saved


def flush(qapp):
    qapp.processEvents()


def test_status_and_items_map(setup, qapp):
    core, s, m, _ = setup
    assert m.status.connection == NOT_CONNECTED and not m.status.ever_connected
    assert [c.group for c in m.changes] == ["new", "updates", "saves-from-psp"]
    core._conn = Conn("link", "PSP", 50.0, Hello(running=Running("game", "PSP/GAME/X", "Xeno")))
    core.on_change("connection")
    flush(qapp)
    st = m.status
    assert st.connection == LINK and st.battery == 80 and st.running == "Xeno" and st.total_bytes == 16 << 30
    core._conn = Conn("disconnected", "PSP", 60.0)
    core.on_change("connection")
    flush(qapp)
    assert m.status.ever_connected and m.status.last_seen == 60.0 and m.status.total_bytes == 16 << 30


def test_sync_rows_follow_progress_and_outcome(setup, qapp):
    core, s, m, saved = setup
    m.sync()                                   # not connected: nothing happens
    assert not m.syncing and core.calls == []
    core._conn = Conn("usb-storage", "STICK", 5.0, None, Path("/nonexistent"))
    core.on_change("connection")
    flush(qapp)
    m.sync()
    flush(qapp)
    assert m.syncing and {c.key: c.state for c in m.changes} == {k: WAITING for k in ("game:a", "game:b", "save:c")}
    core.itemProgress.emit("game:a", 0.3)
    flush(qapp)
    assert m.change("game:a").state == RUNNING and m.change("game:a").progress == pytest.approx(0.3)
    core.itemProgress.emit("game:a", 1.0)
    assert m.change("game:a").state == DONE and m.change("game:b").state == WAITING
    core.itemProgress.emit("game:b", 0.5)
    assert m.change("game:b").state == RUNNING and m.change("game:b").progress == pytest.approx(0.5)
    core.last_outcome = Outcome(done=["x"], failed={"Beta": "The PSP stopped answering."})
    core._progress = Progress("idle", 1.0, "Sync finished.")
    core.on_change("result")
    flush(qapp)
    assert not m.syncing
    assert m.change("game:b").state == FAILED and "stopped answering" in m.change("game:b").message
    assert m.history[0].count == 2 and m.history[0].failed == 1
    assert s.extra["psp_history"][0][1:] == [2, 1, False] and saved
    # the next plan drops the copied rows
    core._items = [i for i in core._items if i.key == "game:b"]
    core.on_change("items")
    flush(qapp)
    assert [c.key for c in m.changes] == ["game:b"]
    m.retry("game:b")
    assert core.calls[-1] == ("sync", {"game:b"})


def test_general_failure_is_an_error_and_auto_sync_setting(setup, qapp):
    core, s, m, _ = setup
    m.sync()
    flush(qapp)
    core.last_outcome = Outcome(failed={"Sync": "Writing to the PSP failed. Is it still connected?"})
    core.on_change("result")
    flush(qapp)
    assert "Writing to the PSP failed" in m.error
    m.retry("")
    assert m.error == "" and ("replan",) in core.calls
    # stopped by itself on a low battery: the summary says why, not the plain "stopped", and it's no error
    m.sync()
    flush(qapp)
    core.last_outcome = Outcome(cancelled=True)
    core.last_outcome.stop_reason = "The PSP's battery is down to 5% and it isn't charging, so the sync stopped."
    core.on_change("result")
    flush(qapp)
    assert m.summary.headline == "Battery low: sync stopped" and "down to 5%" in m.summary.detail
    assert m.error == ""
    m.set_auto_sync(True)
    assert s.auto_sync_on_connect is True
    m.check_card()
    assert ("verify",) in core.calls


def test_actions_and_dev_link(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path))
    core, hits = FakeCore(), []
    m = LivePspModel(core, Settings(), actions={"connect_usb": lambda: hits.append("usb"),
                                                 "disconnect": lambda: hits.append("eject"),
                                                 "disconnect_link": lambda: hits.append("unlink")})
    assert m.can("connect_usb") and m.can("disconnect", "usb") and m.can("disconnect", "link")
    core._conn = Conn("link", "PSP", 5.0, Hello())
    core.on_change("connection")
    flush(qapp)
    m.disconnect()
    assert hits == ["unlink"]
    hits.clear()
    core._conn = Conn("disconnected", "PSP", 6.0)
    core.on_change("connection")
    flush(qapp)
    m.set_dev_link(True)
    assert m.status.storage_closed
    m.connect_usb()
    core._conn = Conn("usb-storage", "STICK", 5.0, None, tmp_path)
    core.on_change("connection")
    flush(qapp)
    assert not m.status.storage_closed and m.status.card_folder == str(tmp_path) and m.status.total_bytes > 0
    m.disconnect()
    assert hits == ["usb", "eject"]


def test_real_pending_model_fits(qapp, tmp_path, monkeypatch):
    """The real PendingChangesModel (no worker) drives the adapter without errors."""
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path))
    from pspurp.core import Library
    from pspurp.ui.pending_model import PendingChangesModel
    s = Settings()
    pm = PendingChangesModel(library=Library(tmp_path / "lib"), settings=s, start=False)
    m = LivePspModel(pm, s)
    assert m.status.connection == NOT_CONNECTED and m.changes == [] and not m.status.ever_connected
    pm.usb_connected(tmp_path, "STICK")
    flush(qapp)
    assert m.status.connection == "usb" and m.status.card_label
    pm.close()


def test_clock_status_maps(setup, qapp):
    from pspurp.core.psp_clock import ClockStatus
    core, s, m, _ = setup
    assert m.clock.line == ""
    core._clock = ClockStatus(True, 0, -3 * 365 * 86400.0, 0, False, 120, False, can_fix=True, suggest_zone=True)
    core.clockChanged.emit()
    c = m.clock
    assert c.off and c.can_fix and c.line.startswith("The PSP's clock is") and "time zone" in c.suggestion
    m.answer_clock_zone(True)
    assert core.calls[-1] == ("zone", True)
    m.fix_clock()                                   # not on the link: a plain error
    assert core.calls[-1] == ("fix", False) and "link" in m.error


def test_settings_clock_toggle(qapp, qtbot, tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    from pspurp.core import Library
    from pspurp.ui.context import AppContext
    from pspurp.ui.settings_page import SettingsPage
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    ctx = AppContext(s, Library(tmp_path / "lib"))
    page = SettingsPage(ctx)
    qtbot.addWidget(page)
    assert page.clock_cb.isChecked()
    page.clock_cb.setChecked(False)
    assert ctx.settings.psp_clock_sync is False and Settings.load().psp_clock_sync is False


def test_usb_without_link_shows_hint(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path))
    import pspurp.ui.psp_live as live
    clock = [1000.0]
    monkeypatch.setattr(live.time, "monotonic", lambda: clock[0])
    core = FakeCore()
    m = LivePspModel(core, Settings(), actions={"connect_usb": lambda: None})

    def conn(state):
        core._conn = Conn(state, "PSP", 5.0, Hello() if state == "link" else None,
                          tmp_path if state == "usb-storage" else None)
        core.on_change("connection")
        flush(qapp)

    conn("usb-storage")                                   # USB only, no link this session
    assert m.status.no_link
    conn("link")
    assert not m.status.no_link
    clock[0] += 10
    conn("usb-storage")                                   # link answered 10 s ago: no hint yet
    assert not m.status.no_link
    clock[0] += 31
    m._link_timer.timeout.emit()                          # the timer looks again once it's stale
    assert m.status.no_link
    conn("link")
    m.connect_usb()                                       # a deliberate switch to USB: no hint
    clock[0] += 100
    conn("usb-storage")
    assert not m.status.no_link


def test_new_plan_clears_done_and_failed_rows(setup, qapp):
    core, s, m, _ = setup
    core._conn = Conn("usb-storage", "STICK", 5.0, None, Path("/nonexistent"))
    core.on_change("connection")
    core.plan = object()
    m.sync()
    flush(qapp)
    core.itemProgress.emit("game:a", 1.0)
    core.last_outcome = Outcome(done=["x"], failed={"Beta": "no"})
    core.on_change("result")
    flush(qapp)
    assert m.change("game:a").state == DONE and m.change("game:b").state == FAILED
    core.on_change("items")                      # the same plan again: the row states stay
    flush(qapp)
    assert m.change("game:a").state == DONE
    core.plan = object()                         # a new plan (e.g. players still pending): every row starts clean
    core.on_change("items")
    flush(qapp)
    assert {c.state for c in m.changes} == {""}


def test_usb_hint_not_shown_when_the_stick_has_the_link(qapp, tmp_path, monkeypatch):
    """Developer mode / USB drive mode on a stick that already has pspurp-link: "the next sync installs the link"
    would be wrong."""
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path))
    core = FakeCore()
    m = LivePspModel(core, Settings(), actions={"connect_usb": lambda: None})
    prx = tmp_path / "PSP" / "GAME" / "PSPURPLINK" / "pspurp_link.prx"
    prx.parent.mkdir(parents=True)
    prx.write_bytes(b"prx")
    core._conn = Conn("usb-storage", "PSP", 5.0, None, tmp_path)
    core.on_change("connection")
    flush(qapp)
    assert not m.status.no_link


def test_sync_progress_flood_keeps_the_page_responsive(qapp, qtbot, tmp_path, monkeypatch):
    """A sync over ~200 rows (e.g. many cover-only updates) sends thousands of progress events. Each used to
    re-render every row (and re-read the whole plan), freezing the window: now rows update in place and the page
    renders at most ~10 times a second."""
    import time as _time
    from pspurp.ui import psp_hub
    from pspurp.ui.psp_hub import PspHubPage

    monkeypatch.setenv("PSPURP_HOME", str(tmp_path))
    core = FakeCore()
    core._items = [Item(f"game:{i}", "updates", f"Game {i}") for i in range(200)]
    items_calls = [0]
    real_items = core.items
    core.items = lambda: (items_calls.__setitem__(0, items_calls[0] + 1), real_items())[1]
    m = LivePspModel(core, Settings())
    page = PspHubPage(m)
    qtbot.addWidget(page)
    page.resize(900, 700)
    page.show()
    core._conn = Conn("usb-storage", "STICK", 5.0, None, Path("/nonexistent"))
    core.on_change("connection")
    qapp.processEvents()
    renders, row_sets = [0], [0]
    real_render, real_set = page._render_changes, psp_hub.ChangeRow.set_change
    monkeypatch.setattr(page, "_render_changes", lambda: (renders.__setitem__(0, renders[0] + 1), real_render())[1])

    def counting_set(self, c, syncing, force=False):
        if force or self._shown is None or c != self._shown or syncing != self.syncing:
            row_sets[0] += 1
        return real_set(self, c, syncing, force)
    monkeypatch.setattr(psp_hub.ChangeRow, "set_change", counting_set)
    items_before = items_calls[0]

    m.sync()
    qapp.processEvents()
    assert m.syncing
    renders[0] = row_sets[0] = 0
    t0 = _time.monotonic()
    n_events = 0
    for i in range(200):
        key = f"game:{i}"
        for step in range(1, 11):
            core._progress = Progress("syncing", (i + step / 10) / 200, f"Copying Game {i}")
            core.progressChanged.emit("syncing", core._progress.fraction, core._progress.message)
            core.itemProgress.emit(key, step / 10)
            n_events += 2
        if i % 20 == 0:
            qapp.processEvents()          # the event loop gets a turn now and then, as in the app
    elapsed = _time.monotonic() - t0
    qtbot.waitUntil(lambda: not page._throttle.isActive(), timeout=2000)
    qapp.processEvents()

    assert n_events == 4000
    assert renders[0] == 0                            # no full list render per progress / item event
    assert row_sets[0] <= 200 * 3                     # each row restyled a few times at most, not 4000 x 200
    assert items_calls[0] - items_before <= 2         # the plan isn't re-read per event
    assert elapsed < 5.0, elapsed
    assert all(m.change(f"game:{i}").state == DONE for i in range(200))
    assert page.rows["game:199"].change.state == DONE
    assert page.lead.text().startswith("Syncing 200 of 200")


def test_core_progress_is_throttled_at_the_source():
    """pending.PendingChanges reports progress per file (and per shadow placeholder write): ≤ ~10 events a second
    reach the UI, a phase change at once, and the last value always arrives."""
    import time as _time
    from pspurp.core import pending as core_pending

    sent = []
    pc = core_pending.PendingChanges.__new__(core_pending.PendingChanges)
    pc.on_change = sent.append
    pc._progress = core_pending.Progress(core_pending.Phase.IDLE, 0.0, "")
    pc.item_progress = {}
    pc._set_progress(core_pending.Progress(core_pending.Phase.SYNCING, 0.0, "Starting…"))
    t0 = _time.monotonic()
    for i in range(5000):
        pc._set_progress(core_pending.Progress(core_pending.Phase.SYNCING, i / 5000, "Copying…"))
        pc._item_fn("game:a", min(0.99, i / 5000))
    pc._item_fn("game:a", 1.0)
    elapsed = _time.monotonic() - t0
    _time.sleep(0.3)                                  # the trailing calls
    n_prog, n_item = sent.count("progress"), sent.count("item:game:a")
    limit = 3 + int((elapsed + 0.3) * core_pending.PROGRESS_HZ) + 2
    assert 2 <= n_prog <= limit and 2 <= n_item <= limit + 1, (n_prog, n_item, elapsed)
    assert pc._progress.fraction == 4999 / 5000 and sent[-1] in ("progress", "item:game:a")
    assert pc.item_progress["game:a"] == 1.0 and "item:game:a" in sent[-2:]


def test_no_plan_yet_or_failed_plan_is_reported(setup, qapp):
    core, s, m, _ = setup
    core._conn = Conn("link", "PSP", 5.0, None)
    core.on_change("connection")
    core.plan = None
    core.on_change("items")
    flush(qapp)
    assert m.planning                                    # connected, no plan: not "in sync"
    core.plan_error = "card listing failed"
    core.on_change("items")
    flush(qapp)
    assert "card listing failed" in m.planning
    core.plan, core.plan_error = object(), ""
    core.on_change("items")
    flush(qapp)
    assert m.planning == ""


def test_core_signals_after_the_model_is_gone_do_nothing(qapp):
    """The core outlives a closed window: its signals must not reach the deleted model ("Signal source has been
    deleted" in a later test when the model's slots were lambdas holding it)."""
    import shiboken6
    from PySide6.QtCore import QObject as _Q
    core = FakeCore()
    owner = _Q()
    m = LivePspModel(core, Settings(), parent=owner)
    calls = []
    m._on_core = lambda what: calls.append(what)       # noqa: E731 - instance attribute: what the slots reach
    core.itemsChanged.emit()
    assert calls == ["items"]
    shiboken6.delete(owner)                             # the window (and with it the model) goes
    assert not shiboken6.isValid(m)
    core.itemsChanged.emit()
    core.connectionChanged.emit()
    core.progressChanged.emit("syncing", 0.5, "")
    core.syncFinished.emit(None)
    assert calls == ["items"]
