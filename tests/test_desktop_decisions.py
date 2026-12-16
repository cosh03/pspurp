"""Owner decisions from REVIEW.md: library move vs. background work, bundled-only 7-Zip, atomic JSON writes."""
import json
import threading
from types import SimpleNamespace

import pytest

from pspurp.core import archives, paths
from pspurp.core.atomic import atomic_write_json
from pspurp.core.errors import ArchiveError


# ---- (d) atomic_write_json ---------------------------------------------------------------------------------
def test_atomic_write_json_parallel_writers_never_collide(tmp_path):
    f = tmp_path / "sub" / "lists.json"
    errors = []

    def writer(n):
        try:
            for i in range(40):
                atomic_write_json(f, {"writer": n, "i": i, "pad": "x" * 2000})
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    assert json.loads(f.read_text(encoding="utf-8"))["i"] == 39
    assert [p.name for p in f.parent.iterdir()] == ["lists.json"]       # no temp files left


def test_atomic_write_json_failure_keeps_old_file(tmp_path):
    f = tmp_path / "x.json"
    atomic_write_json(f, {"a": "ü"})
    assert json.loads(f.read_text(encoding="utf-8")) == {"a": "ü"}
    with pytest.raises(TypeError):
        atomic_write_json(f, {"a": object()})
    assert json.loads(f.read_text(encoding="utf-8")) == {"a": "ü"}
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]


def test_writers_use_the_helper_and_leave_no_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    from pspurp.core import lists as listsmod, liked_lists, list_sharing, psp_device
    from pspurp.core.translate import pipeline
    import inspect
    for mod in (listsmod, liked_lists, list_sharing, psp_device, pipeline):
        src = inspect.getsource(mod)
        assert "atomic_write_json(" in src and '+ ".tmp"' not in src and 'with_suffix(".tmp")' not in src, mod
    gl = listsmod.GameLists(tmp_path / "lists.json")
    gl.save()
    assert json.loads((tmp_path / "lists.json").read_text(encoding="utf-8"))["lists"]
    assert [p.name for p in tmp_path.iterdir() if p.name != "home"] == ["lists.json"]


# ---- (b) only the bundled 7-Zip --------------------------------------------------------------------------
def test_system_7z_is_never_used(monkeypatch):
    monkeypatch.setattr(paths, "bundled_tool", lambda n: None)
    monkeypatch.setattr(paths.shutil, "which", lambda n, *a, **k: "/usr/bin/" + n)
    assert paths.find_7z() is None
    monkeypatch.setattr(paths, "bundled_tool", lambda n: "/app/bin/7zz" if n == "7zz" else None)
    assert paths.find_7z() == "/app/bin/7zz"


@pytest.mark.parametrize("name,head", [("g.7z", archives.SIG_7Z), ("g.rar", b"Rar!\x1a\x07\x00")])
def test_missing_7zip_is_a_clear_error(tmp_path, monkeypatch, name, head):
    monkeypatch.setattr(paths, "bundled_tool", lambda n: None)
    monkeypatch.setattr(paths.shutil, "which", lambda n, *a, **k: "/usr/bin/" + n)
    import rarfile

    def broken(*a, **k):
        raise rarfile.RarCannotExec("no unrar")
    monkeypatch.setattr(rarfile, "RarFile", broken)          # as without an unrar tool
    a = tmp_path / name
    a.write_bytes(head + b"\0" * 64)
    with pytest.raises(ArchiveError) as e:
        archives.extract(a, tmp_path / "out")
    assert "7-Zip helper is missing" in str(e.value)


# ---- (a) no library move while other library work runs ------------------------------------------------------
@pytest.fixture
def page(qapp, qtbot, tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    from pspurp.core import Library, Settings
    from pspurp.ui.context import AppContext
    from pspurp.ui.settings_page import SettingsPage
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    ctx = AppContext(s, Library(tmp_path / "lib"))
    p = SettingsPage(ctx)
    qtbot.addWidget(p)
    return p


def test_move_refused_while_a_library_job_runs(page, qtbot, monkeypatch):
    from pspurp.ui import settings_page
    from pspurp.ui.jobs import Job
    ctx = page.ctx
    gate = threading.Event()
    job = Job(lambda lib, progress=None, cancel=None: gate.wait(10), ctx.library)    # gets the Library
    labelled = Job(lambda progress=None, cancel=None: gate.wait(10), work="a save backup")
    unrelated = Job(lambda progress=None, cancel=None: gate.wait(10))
    for j in (job, labelled, unrelated):
        j.start()
    try:
        qtbot.waitUntil(lambda: job.isRunning() and labelled.isRunning())
        busy = ctx.library_busy()
        assert busy == ["a task that uses the library", "a save backup"] or \
            sorted(busy) == ["a save backup", "a task that uses the library"]
        page._update_move_btn()
        assert not page.move_btn.isEnabled() and "a save backup" in page.move_btn.toolTip()
        shown, asked = [], []
        monkeypatch.setattr(settings_page, "show_error", lambda *a, **k: shown.append((a, k)))
        monkeypatch.setattr(settings_page.QFileDialog, "getExistingDirectory", lambda *a, **k: asked.append(1) or "")
        page._move_library()
        assert shown and not asked and "can't be moved" in shown[0][0][1]
        assert ctx.begin_library_move() and not ctx.library_moving
    finally:
        gate.set()
        for j in (job, labelled, unrelated):
            j.wait(5000)
    qtbot.waitUntil(lambda: not ctx.library_busy())
    page._update_move_btn()
    assert page.move_btn.isEnabled()


def test_move_holds_back_queues_and_pending_worker(page, qtbot, tmp_path, monkeypatch):
    from pspurp.ui import settings_page
    ctx = page.ctx
    holds = []
    core = SimpleNamespace(busy=False, working=False, hold=holds.append, set_library=lambda lib: None)
    ctx._pending = SimpleNamespace(core=core)
    core.working = True
    assert ctx.library_busy() == ["preparing the next sync"]
    core.working = False
    kicks = []
    monkeypatch.setattr(ctx.downloads, "_kick", lambda: kicks.append("d"))
    monkeypatch.setattr(ctx.rebuilds, "_kick", lambda: kicks.append("r"))
    dest = tmp_path / "newlib"
    dest.mkdir()
    monkeypatch.setattr(settings_page.QFileDialog, "getExistingDirectory", lambda *a, **k: str(dest))
    monkeypatch.setattr(settings_page, "confirm", lambda *a, **k: True)
    gate = threading.Event()
    real = type(ctx.library).move_to

    def slow_move(self, d, progress=None, cancel=None):
        gate.wait(10)
        return real(self, d, progress=progress, cancel=cancel)
    monkeypatch.setattr(type(ctx.library), "move_to", slow_move)
    infos = []
    monkeypatch.setattr(settings_page, "show_info", lambda *a, **k: infos.append(a))
    page._move_library()
    assert ctx.library_moving and holds == [True]
    assert not page.move_btn.isEnabled() and "moving the library" in page.move_btn.toolTip()
    assert ctx.begin_library_move()                     # a 2nd move is refused
    gate.set()
    qtbot.waitUntil(lambda: bool(infos), timeout=10000)
    assert not ctx.library_moving and holds == [True, False] and kicks == ["d", "r"]
    assert ctx.library.root == dest
    qtbot.waitUntil(page.move_btn.isEnabled, timeout=3000)   # the finished move job may still count as library work for a moment


def test_pending_worker_waits_while_held(lib, monkeypatch):
    import time
    from pspurp.core import Settings
    from pspurp.core.pending import PendingChanges
    s = Settings()
    s.home_menu = None
    m = PendingChanges(lib, s)
    try:
        assert m.wait_idle()
        calls = []
        real = m._work
        monkeypatch.setattr(m, "_work", lambda *a, **k: (calls.append(1), real(*a, **k)))
        m.hold(True)
        m.library_changed()
        time.sleep(0.6)
        assert calls == [] and not m.working
        m.hold(False)                                  # the skipped work runs now
        end = time.monotonic() + 10
        while not calls and time.monotonic() < end:
            time.sleep(0.02)
        assert calls
    finally:
        m.close()


def test_move_ends_when_the_page_went_meanwhile(qapp, qtbot, tmp_path, monkeypatch):
    """Settings deleted (with its window) while the library moves: the app still takes the moved library and the
    move ends (the bound slot was disconnected with the page: the app kept the old root and stayed 'moving')."""
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    from pspurp.core import Library, Settings
    from pspurp.ui import settings_page
    from pspurp.ui.context import AppContext
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    ctx = AppContext(s, Library(tmp_path / "lib"))
    dest = tmp_path / "newlib"
    dest.mkdir()
    monkeypatch.setattr(settings_page.QFileDialog, "getExistingDirectory", lambda *a, **k: str(dest))
    monkeypatch.setattr(settings_page, "confirm", lambda *a, **k: True)
    gate = threading.Event()
    real = type(ctx.library).move_to

    def slow_move(self, d, progress=None, cancel=None):
        gate.wait(10)
        return real(self, d, progress=progress, cancel=cancel)
    monkeypatch.setattr(type(ctx.library), "move_to", slow_move)
    errors = []
    monkeypatch.setattr(settings_page, "show_error", lambda *a, **k: errors.append((a, k)))
    for outcome in ("ok", "fail"):
        page = settings_page.SettingsPage(ctx)
        if outcome == "fail":
            monkeypatch.setattr(type(ctx.library), "move_to", lambda self, d, progress=None, cancel=None:
                                gate.wait(10) and (_ for _ in ()).throw(OSError("disk gone")))
        page._move_library()
        job = page.move_job
        assert ctx.library_moving
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(page)
        gate.set()
        qtbot.waitUntil(lambda: not ctx.library_moving and not job.isRunning(), timeout=10000)
        gate.clear()
        assert ctx.library.root == dest          # moved once; the failed 2nd move leaves it there
        if outcome == "ok":
            assert not errors
    qtbot.waitUntil(lambda: bool(errors), timeout=10000)   # the failed move is told, with no parent
    (parent, _msg, _details), kw = errors[0]
    assert parent is None and kw.get("title") == "Couldn't move the library" and len(errors) == 1
