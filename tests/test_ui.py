"""UI smoke tests (pytest-qt, offscreen). Skipped when PySide6 / pytest-qt are missing."""
import os
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("RPG_POCKET_THEME", "light")

from PySide6.QtCore import Qt  # noqa: E402

from rpg_pocket.core import Layout, Library, Settings, SyncState, card_from_path, plan_sync  # noqa: E402
from rpg_pocket.ui import theme  # noqa: E402
from rpg_pocket.ui.add_game import AddGameDialog  # noqa: E402
from rpg_pocket.ui.context import AppContext  # noqa: E402
from rpg_pocket.ui.export_dialog import ExportDialog  # noqa: E402
from rpg_pocket.ui.game_detail import GameDetailDialog  # noqa: E402
from rpg_pocket.ui.main_window import MainWindow  # noqa: E402
from rpg_pocket.ui.sync_dialog import SyncDialog  # noqa: E402

from conftest import make_game  # noqa: E402


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("RPG_POCKET_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.save()
    return AppContext(s, Library(tmp_path / "lib"))


def test_main_window_empty_state(ctx, qtbot):
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    assert win.library.stack.currentWidget() is win.library.empty
    for i in range(4):
        win.show_page(i)
        assert win.stack.currentIndex() == i


def test_add_game_dialog_imports_on_worker(ctx, qtbot, tmp_path):
    src = make_game(tmp_path / "src", "Smoke Quest")
    dlg = AddGameDialog(ctx, None)
    qtbot.addWidget(dlg)
    with qtbot.waitSignal(ctx.library_changed, timeout=60000):
        dlg.start([src])
    qtbot.waitUntil(lambda: dlg.stack.currentIndex() == 2, timeout=60000)
    assert [g.title for g in ctx.library.games()] == ["Smoke Quest"]
    assert dlg.added and not dlg.failures


def test_add_game_refuses_non_game(ctx, qtbot, tmp_path):
    bad = tmp_path / "not-a-game"
    bad.mkdir()
    (bad / "readme.txt").write_text("hi")
    dlg = AddGameDialog(ctx, None)
    qtbot.addWidget(dlg)
    dlg.start([bad])
    qtbot.waitUntil(lambda: dlg.stack.currentIndex() == 2, timeout=30000)
    assert dlg.failures and not dlg.added
    assert ctx.library.games() == []


def test_detail_and_sync_and_export(ctx, qtbot, tmp_path):
    from rpg_pocket.core import import_game
    rec = import_game(make_game(tmp_path / "src2", "Sync Quest", full_package=True), ctx.library)
    ctx.library_changed.emit()
    # detail dialog: title edit + icon crop apply
    d = GameDetailDialog(ctx, rec.id, None)
    qtbot.addWidget(d)
    d.show()
    d.title_edit.setText("Sync Quest II")
    d._save_title()
    assert ctx.library.get(rec.id).title == "Sync Quest II"
    assert d.crop.image is not None
    d._apply_icon()
    assert ctx.library.get(rec.id).icon_box is not None
    d.close()
    # fake memory stick
    card_root = tmp_path / "card"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.set_card(card_from_path(card_root))
    plan = plan_sync(ctx.library, card_root, Layout.PER_GAME, [rec.id])
    s = SyncDialog(ctx, plan, None)
    qtbot.addWidget(s)
    s.show()
    with qtbot.waitSignal(ctx.card_contents_changed, timeout=60000):
        s._start()
    assert s.result is not None and not s.result.failed
    assert (card_root / "PSP" / "GAME" / rec.folder / "EBOOT.PBP").exists()
    from rpg_pocket.core import card_status
    assert card_status(ctx.library, card_root, Layout.PER_GAME).games[rec.id].state == SyncState.SYNCED
    # export as zip on a worker
    e = ExportDialog(ctx, None)
    qtbot.addWidget(e)
    e.zip_rb.setChecked(True)
    e.as_zip = True
    e.dest = tmp_path / "out.zip"
    from rpg_pocket.core import export_for_psp
    from rpg_pocket.ui.jobs import Job
    e.job = Job(export_for_psp, ctx.library, [rec.id], e.dest, Layout.PER_GAME, as_zip=True)
    e.job.finished_ok.connect(e._done)
    with qtbot.waitSignal(e.job.finished_ok, timeout=60000):
        e.job.start()
    qtbot.waitUntil(lambda: e.stack.currentIndex() == 2, timeout=5000)
    assert (tmp_path / "out.zip").exists()


def test_psp_page_picks_manual_card(ctx, qtbot, tmp_path):
    card_root = tmp_path / "card2"
    (card_root / "PSP" / "GAME").mkdir(parents=True)
    ctx.settings.last_card = str(card_root)
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    qtbot.waitUntil(lambda: ctx.card is not None, timeout=10000)
    assert Path(ctx.card.root) == card_root
    assert win.psp.stack.currentWidget() is win.psp.body


def test_choose_location_warns_when_not_a_memory_stick(ctx, qtbot, tmp_path, monkeypatch):
    from rpg_pocket.ui import psp_page
    plain = tmp_path / "Documents"
    plain.mkdir()
    asked = []
    answers = iter([False])
    monkeypatch.setattr(psp_page.QFileDialog, "getExistingDirectory", staticmethod(lambda *a, **k: str(plain)))
    monkeypatch.setattr(psp_page, "confirm", lambda parent, title, *a, **k: asked.append(title) or next(answers))
    page = psp_page.PspPage(ctx)
    qtbot.addWidget(page)
    page._choose()                                   # warning shown, user cancels: nothing created
    assert asked == ["This doesn't look like a PSP memory stick"]
    assert not (plain / "PSP").exists() and page.manual is None
    answers = iter([True, True])                    # continue anyway, then create PSP/
    asked.clear()
    page._choose()
    assert asked == ["This doesn't look like a PSP memory stick", "Create the PSP folder?"]
    assert (plain / "PSP" / "GAME").is_dir() and Path(page.manual.root) == plain
    assert Path(ctx.card.root) == plain


def test_psp_page_offers_to_open_unmounted_stick(ctx, qtbot, monkeypatch):
    from rpg_pocket.core.card import UnmountedDrive
    import rpg_pocket.ui.psp_page as P
    monkeypatch.setattr(P, "scan_drives", lambda: ([], []))
    win = MainWindow(ctx)
    qtbot.addWidget(win)
    win.show()
    drive = UnmountedDrive("/dev/sdz1", "PSP", 4_000_000_000, "vfat")
    win.psp._scan_done(([], [drive]))
    assert win.psp.stack.currentWidget() is win.psp.found
    assert win.psp.found.button.isEnabled()
    mounted = []
    monkeypatch.setattr(P, "mount_drive", lambda dev: mounted.append(dev) or Path("/nonexistent"))
    monkeypatch.setattr(P, "show_error", lambda *a, **k: None)
    win.psp._mount_first()
    qtbot.waitUntil(lambda: win.psp.mount_job is None, timeout=5000)
    assert mounted == ["/dev/sdz1"]
