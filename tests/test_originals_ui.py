"""Settings › Original downloads, the mover behind it, and the start with a missing library folder."""
import os
import threading
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pspurp.core import Library, Settings, originals_store as S  # noqa: E402
from pspurp.core.errors import LibraryMissing  # noqa: E402
from pspurp.ui import app as app_mod, originals_ui as O, theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from test_godot import fake  # noqa: E402,F401
from test_originals_store import add  # noqa: E402


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch, fake):  # noqa: F811
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=True)
    s = Settings(library_dir=str(tmp_path / "lib"), check_updates=False)
    s.save()
    return AppContext(s, Library(tmp_path / "lib"))


@pytest.fixture
def row(ctx, qtbot, tmp_path, monkeypatch):
    add(ctx.library, tmp_path)
    r = O.OriginalsRow(ctx)
    qtbot.addWidget(r)
    r.said, r.asked = [], []
    monkeypatch.setattr(O, "show_error", lambda _p, m, *a, title="", **k: r.said.append(f"{title}: {m}"))
    monkeypatch.setattr(O, "show_info", lambda _p, t, m: r.said.append(f"{t}: {m}"))
    monkeypatch.setattr(O, "confirm", lambda _p, t, *a, **k: r.asked.append(t) or True)
    r.show()
    qtbot.waitUntil(lambda: r.status is not None and r._job is None, timeout=10000)
    return r


def pick(monkeypatch, d):
    monkeypatch.setattr(O.QFileDialog, "getExistingDirectory", lambda *a, **k: str(d))


def settled(row):
    return row._job is None and row.mover.job is None


def test_pick_move_lose_and_bring_back(row, ctx, qtbot, tmp_path, monkeypatch):
    assert "1 game" in row.state.text() and row.out_btn.isVisible() and not row.back_btn.isVisible()
    disk = tmp_path / "disk"
    disk.mkdir()
    pick(monkeypatch, disk)
    row.out_btn.click()
    qtbot.waitUntil(lambda: bool(row.said), timeout=20000)
    qtbot.waitUntil(lambda: settled(row), timeout=10000)
    assert row.asked[0].startswith("That is the disk the library is on") and "moved" in row.said[0]
    s = Settings.load()
    assert s.originals_on and s.originals_dir == str(disk / "PSPURP originals")
    assert s.originals_dir in row.state.text().replace("\u200b", "") and row.back_btn.isVisible() and not row.now_btn.isVisible()
    disk.rename(tmp_path / "gone")
    row.refresh()
    qtbot.waitUntil(lambda: settled(row) and row.warn.isVisible(), timeout=20000)
    assert row.find_btn.isVisible() and not row.back_btn.isVisible() and "works as usual" in row.warn.text()
    pick(monkeypatch, tmp_path / "gone")                                    # found under another path
    row.find_btn.click()
    qtbot.waitUntil(lambda: settled(row) and row.back_btn.isVisible(), timeout=20000)
    assert Settings.load().originals_dir == str(tmp_path / "gone" / "PSPURP originals")
    row.said.clear()
    row.back_btn.click()
    qtbot.waitUntil(lambda: bool(row.said), timeout=20000)
    qtbot.waitUntil(lambda: settled(row) and row.left_row.isVisible(), timeout=10000)
    s = Settings.load()
    assert s.originals_dir and not s.originals_on and len(S.pending(ctx.library)) == 1
    text = row.left_label.text().replace("\u200b", "")
    assert "In that folder: 1 zip, " in text and "not needed by the libraries PSPURP knows" in text
    asked = []
    monkeypatch.setattr(O, "confirm", lambda _p, t, m, *a, **k: asked.append((t, m)) or len(asked) > 1)
    row.del_btn.click()                                                     # Cancel, then Delete
    assert row._job is None
    row.del_btn.click()
    qtbot.waitUntil(lambda: settled(row) and not row.left_row.isVisible(), timeout=20000)
    assert "Delete 1 zip" in asked[0][0] and "a copy of the library, or PSPURP on another PC" in asked[0][1]
    assert not list(Path(s.originals_dir).glob("*.zip")) and "1 zip" in row.said[-1]
    row.back_btn.click()                                                    # "Forget this folder"
    qtbot.waitUntil(lambda: settled(row) and row.out_btn.isVisible(), timeout=10000)
    assert not Settings.load().originals_dir


def test_a_folder_in_the_library_and_a_wrong_folder_are_refused(row, ctx, qtbot, tmp_path, monkeypatch):
    pick(monkeypatch, ctx.library.root / "games")
    row.out_btn.click()
    assert "in the library" in row.said[0] and row._job is None
    st = S.setup(str(tmp_path / "one"))
    row.mover._set(originals_dir=st.dir, originals_id=st.id)
    S.move_out(ctx.library, st)
    row.refresh()
    qtbot.waitUntil(lambda: settled(row) and row.back_btn.isVisible(), timeout=10000)
    (tmp_path / "two").mkdir()
    pick(monkeypatch, tmp_path / "two")
    row._choose()
    qtbot.waitUntil(lambda: settled(row) and len(row.said) > 1, timeout=10000)
    assert "Not that folder" in row.said[1] and Settings.load().originals_dir == st.dir
    row.mover._set(originals_dir="", originals_id="")                       # settings that were reset
    row.refresh()
    qtbot.waitUntil(lambda: settled(row) and row.back_btn.isVisible(), timeout=10000)
    assert Settings.load().originals_id == st.id


def test_new_games_follow_by_themselves_unless_stopped(ctx, qtbot, tmp_path):
    add(ctx.library, tmp_path)
    m = ctx.originals
    m.follow()
    assert m.job is None                                                     # off: nothing
    st = S.setup(str(tmp_path / "disk"))
    m._set(originals_dir=st.dir, originals_id=st.id, originals_on=True)
    ctx.sync_active = True
    m.follow()
    assert m.job is None
    ctx.sync_active = False
    with qtbot.waitSignal(m.ended, timeout=20000) as got:
        m.follow()
    assert got.args[0].moved and got.args[2] is False and not S.pending(ctx.library)
    m.follow()
    assert m.job is None                                                     # nothing to do: the disk isn't asked
    add(ctx.library, tmp_path, "Two")
    with qtbot.waitSignal(m.ended, timeout=20000):
        m.move_out()
        m.cancel()
    assert not Settings.load().originals_on
    m.follow()
    assert m.job is None


@pytest.fixture
def line(ctx, qtbot, tmp_path, monkeypatch):
    """Three moved games after a converter update; ``line.release`` lets the running rebuild go on."""
    from pspurp.core import godot_convert as GC, storage
    ids = [add(ctx.library, tmp_path, n).id for n in ("One", "Two", "Zoo")]
    st = S.setup(str(tmp_path / "disk"))
    ctx.originals._set(originals_dir=st.dir, originals_id=st.id)
    S.move_out(ctx.library, st)
    gate = threading.Semaphore(0)

    def rebuild(client, lib, gid, progress=None, cancel=None, rtp_dir=None):
        while not gate.acquire(timeout=0.05):
            cancel.check()
        return storage.rebuild(client, lib, gid, progress, cancel, rtp_dir)
    ctx.rebuilds.runner = rebuild
    ln = O.ReconvertLine(ctx)
    qtbot.addWidget(ln)
    ln.refresh()
    qtbot.waitUntil(lambda: ln._job is None, timeout=10000)
    assert ln.isHidden()                                                     # nothing to convert: no line
    monkeypatch.setattr(GC, "converter_version", lambda: "cccccccccccc")
    ln.ids, ln.release = ids, gate.release
    ln.refresh()
    qtbot.waitUntil(lambda: ln._job is None and len(ln.due) == 3, timeout=20000)
    return ln


def said(ln) -> str:
    return ln.note.label.text().replace("\u200b", "")


def test_convert_them_all_stop_and_go_on(line, ctx, qtbot):
    assert not line.isHidden() and said(line).startswith("3 games need converting again")
    line.go_btn.click()
    assert said(line).startswith("Converting 1 of 3") and line.stop_btn.isEnabled() and line.go_btn.isHidden()
    line.release()
    qtbot.waitUntil(lambda: said(line).startswith("Converting 2 of 3"), timeout=20000)
    line.stop_btn.click()
    qtbot.waitUntil(lambda: not line.batch and line._job is None and len(line.due) == 2, timeout=20000)
    assert not ctx.busy and said(line).startswith("2 games need") and not line.go_btn.isHidden()
    again = O.ReconvertLine(ctx)                                             # a new start: the rest is still known
    qtbot.addWidget(again)
    again.refresh()
    qtbot.waitUntil(lambda: again._job is None and len(again.due) == 2, timeout=20000)
    line.release(), line.release()
    line.go_btn.click()
    qtbot.waitUntil(lambda: not line.batch and line._job is None and not line.due, timeout=30000)
    assert line.isHidden() and S.status(ctx.library).away == 3


def test_disk_away_is_said_and_stops_the_run(line, ctx, qtbot, tmp_path):
    disk, runs = tmp_path / "disk", []
    ctx.rebuilds.drained.connect(runs.append)
    disk.rename(tmp_path / "gone")
    for _ in range(3):
        line.release()
    line.go_btn.click()                                                      # it went after the line was drawn
    qtbot.waitUntil(lambda: not line.batch and line._job is None and bool(line.missing), timeout=30000)
    assert [len(r) for r in runs] == [1] and not ctx.busy and len(line.due) == 3     # one failure told, not three
    assert "isn't connected" in said(line) and str(disk) in said(line) and line.go_btn.text() == "Check again"
    assert not disk.exists()
    (tmp_path / "gone").rename(disk)
    line.go_btn.click()
    qtbot.waitUntil(lambda: line._job is None and not line.missing, timeout=20000)
    assert line.go_btn.text() == "Convert them all" and not line.batch
    line.later_btn.click()
    assert line.isHidden()


def test_start_with_a_missing_library_asks(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    root = tmp_path / "usb" / "Library"
    Settings(library_dir=str(root)).save()
    with pytest.raises(LibraryMissing):
        AppContext()
    asked = []
    monkeypatch.setattr(app_mod, "_ask_missing", lambda msg: asked.append(msg) or "quit")
    assert app_mod._open_context() is None and str(root) in asked[0] and not root.exists()

    def plug_in(_msg):
        Library(root)
        return "retry"
    monkeypatch.setattr(app_mod, "_ask_missing", plug_in)
    assert app_mod._open_context().library.root == root
    moved = tmp_path / "moved"
    root.rename(moved)
    monkeypatch.setattr(app_mod, "_ask_missing", lambda _m: "choose")
    monkeypatch.setattr(app_mod.QFileDialog, "getExistingDirectory", lambda *a, **k: str(moved))
    assert app_mod._open_context().library.root == moved and Settings.load().library_dir == str(moved)
    empty, said = tmp_path / "empty", []
    empty.mkdir()
    monkeypatch.setattr(app_mod.QFileDialog, "getExistingDirectory", lambda *a, **k: str(empty))
    monkeypatch.setattr(app_mod, "confirm", lambda _p, t, *a, **k: said.append(t) or False)
    app_mod._choose_library()
    assert said and Settings.load().library_dir == str(moved) and not list(Path(empty).iterdir())


# ---- shared folder, backups ------------------------------------------------------------------------------------
def moved(ctx, tmp_path, name="One"):
    rec = add(ctx.library, tmp_path, name)
    st = S.setup(str(tmp_path / "disk"))
    ctx.originals._set(originals_dir=st.dir, originals_id=st.id)
    assert rec.id in S.move_out(ctx.library, st).moved
    return rec, st


def test_a_copied_library_is_noted_without_a_move(ctx, qtbot, tmp_path):
    moved(ctx, tmp_path)
    ctx.originals.follow()                                                   # once after each start: is the list whole?
    qtbot.waitUntil(lambda: ctx.originals._note is None, timeout=20000)
    ctx.originals.follow()
    assert ctx.originals._note is None                                       # known now
    (ctx.library.root / S.HOLDER).unlink()                                   # as in a copy that knows nothing
    assert S.unnoted(ctx.library)
    ctx.originals.follow()
    assert ctx.originals._note is not None and ctx.originals.job is None
    qtbot.waitUntil(lambda: ctx.originals._note is None, timeout=20000)
    assert not S.unnoted(ctx.library)


def test_a_damaged_record_is_said_instead_of_a_button(row, ctx, qtbot, tmp_path):
    rec, _st = moved(ctx, tmp_path, "Two")
    (ctx.library.entry_dir(rec.id) / S.RECORD).write_text("")
    row.refresh()
    qtbot.waitUntil(lambda: settled(row) and row.left_row.isVisible(), timeout=20000)
    assert rec.title in row.left_label.text().replace("\u200b", "") and not row.del_btn.isVisible()


def test_zips_a_backup_names_need_a_tick(row, ctx, qtbot, tmp_path, monkeypatch):
    row.left = O.Leftovers({"a": 5}, {"b": 7}, True)
    row.mover._set(originals_dir="/x", originals_id="i")
    row._show_left()
    assert "2 zips" in row.left_label.text() and "A backup names 1" in row.left_label.text().replace("\u200b", "")
    got, texts = [], []
    monkeypatch.setattr(O, "confirm_check", lambda _p, _t, m, *a, **k: texts.append(m) or (True, len(texts) > 1))
    monkeypatch.setattr(O.store_mod, "discard", lambda _l, _s, _left, backups: got.append(backups) or (0, 0))
    monkeypatch.setattr(row, "refresh", lambda: None)
    for _ in range(2):
        row._delete_left()
        qtbot.waitUntil(lambda: row._job is None, timeout=10000)
    assert got == [False, True] and "lost or damaged" in texts[0] and "backup" in texts[0]
    assert "stay until you delete them" in O.result_text(S.MoveResult(moved=["a"]), True)


def test_backups_say_that_originals_elsewhere_are_not_in_them(ctx, qtbot, tmp_path, monkeypatch):
    from pspurp.core import backup
    from pspurp.ui import storage_ui as U
    from PySide6.QtWidgets import QLabel
    rec, _st = moved(ctx, tmp_path)
    said = []
    monkeypatch.setattr(U, "show_info", lambda _p, t, m, *a: said.append(m))
    backup.set_config(ctx.settings, folder=str(tmp_path / "b"))
    ctx.save_settings()
    card = U.BackupsCard(ctx)
    qtbot.addWidget(card)

    def texts(w):
        return " ".join(x.text().replace("\u200b", "") for x in w.findChildren(QLabel))
    assert "Neither holds original downloads" in texts(card)
    card.kind.setCurrentIndex(card.kind.findData(backup.COMPLETE))
    card._backup_now()
    qtbot.waitUntil(lambda: bool(said) and card.job is None, timeout=20000)
    assert "original download of 1 game is not in this backup" in said[0]
    info = backup.list_backups(tmp_path / "b")[0]
    dlg = U.RestoreDialog(ctx, info.path)
    qtbot.addWidget(dlg)
    assert "original download of 1 game is not in this backup" in texts(dlg)
    assert rec.title in U._no_original_text([rec.title]) and not U._no_original_text([])


def test_restore_does_not_wait_for_the_move_on_the_ui_thread(ctx, qtbot):
    calls = []

    class Busy:
        cancel = staticmethod(lambda: calls.append("cancel"))
        wait = staticmethod(lambda *_a: pytest.fail("waited"))
    ctx.originals.job = Busy()
    ctx.originals.pause()
    ctx.originals.job = None
    assert calls == ["cancel"]
