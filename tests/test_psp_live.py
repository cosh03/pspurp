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
