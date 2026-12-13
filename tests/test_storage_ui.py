"""Offscreen smoke tests: Free up space / Get files back dialogs, Settings → Storage and Backups, Restore."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from pspurp.core import Library, Settings, backup, storage  # noqa: E402
from pspurp.core.importer import import_game  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.library_page import LibraryPage  # noqa: E402
from pspurp.ui.storage_ui import (BackupsCard, FilesBackDialog, FreeSpaceDialog, RestoreDialog,  # noqa: E402
                                  StorageCard)

from conftest import make_game  # noqa: E402


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=True)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    backup.set_config(s, folder=str(tmp_path / "backups"))
    s.save()
    from test_itch import FakeHttp
    c = AppContext(s, Library(tmp_path / "lib"))
    c.itch_http = FakeHttp()
    return c


def test_free_space_and_files_back_dialogs(ctx, qtbot, tmp_path):
    src = make_game(tmp_path / "src" / "Tiny", title="Tiny Quest", full_package=True)
    rec = import_game(src, ctx.library)
    dlg = FreeSpaceDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    assert not dlg.psp_only.isEnabled() and dlg.none.isChecked()     # an RPG Maker game: no separate PSP copy
    assert dlg.psp_only.text() == "Keep only the PSP version"         # greyed: no "(recommended) · frees 0 bytes"
    assert "· frees " in dlg.none.text() and dlg.go.text() == "Free up space"   # "saves" means save files here
    dlg.remove.setChecked(True)                                       # the button says what it does
    assert dlg.go.text() == "Remove from library…"
    dlg.none.setChecked(True)
    assert dlg.go.text() == "Free up space"
    dlg._go()
    qtbot.waitUntil(lambda: dlg.job is None, timeout=10000)
    assert ctx.library.get(rec.id).files_state == "none"
    assert not dlg.result.isHidden()
    page = LibraryPage(ctx)
    qtbot.addWidget(page)
    page.resize(900, 600)
    page.show()
    page.grab()                                                       # paints the "Not on PC" chip, dimmed cover
    back = FilesBackDialog(ctx, rec.id)
    qtbot.addWidget(back)
    assert not back.itch_btn.isEnabled() and not back.card_btn.isEnabled() and back.locate_btn.isEnabled()
    back._run(storage.restore_from_path, ctx.library, rec.id, src, on_done=back._ok)
    qtbot.waitUntil(lambda: back.job is None, timeout=20000)
    assert ctx.library.get(rec.id).files_state == "full"


def test_settings_storage_backups_and_restore(ctx, qtbot, tmp_path):
    rec = import_game(make_game(tmp_path / "src" / "Tiny", title="Tiny Quest", full_package=True), ctx.library)
    card = StorageCard(ctx)
    qtbot.addWidget(card)
    card.show()
    qtbot.waitUntil(lambda: card.tree.topLevelItemCount() == 1, timeout=10000)
    card.level.setCurrentIndex(card.level.findData(storage.NONE))
    card.tree.topLevelItem(0).setCheckState(0, card.tree.topLevelItem(0).checkState(0).Checked)
    assert card.go.isEnabled() and "Free up" in card.go.text()
    bc = BackupsCard(ctx)
    qtbot.addWidget(bc)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "backups", backup.Places.current(ctx.library.root))
    bc._refresh_last()
    assert "Settings" in bc.last.text()
    storage.free_up(ctx.library, rec.id, storage.NONE)
    dlg = RestoreDialog(ctx, info.path)
    qtbot.addWidget(dlg)
    assert dlg.go.isEnabled()
    from PySide6.QtWidgets import QLabel
    assert any(lb.text().startswith("1 game (") for lb in dlg.findChildren(QLabel))      # not "1 games"
    dlg._go()
    qtbot.waitUntil(lambda: dlg.job is None, timeout=20000)
    assert not dlg.result.isHidden() and dlg.go.isHidden()
    assert dlg.result.text.text().startswith("1 game in the library.")
    assert ctx.library.get(rec.id).files_state == "none"            # its files weren't in the backup


def _free(w) -> None:
    """Delete ``w`` now, as closing its window would (a job's answer can still arrive afterwards)."""
    from PySide6.QtCore import QCoreApplication, QEvent
    w.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_job_dialog_closed_mid_job_still_clears_the_busy_flag(ctx, qtbot, tmp_path):
    """A free-up dialog that went (with its window) while its job ran: the game isn't left busy, the library page
    hears of it and the app's part runs; the dialog's own answer is dropped (it used to raise into its widgets)."""
    import threading
    import shiboken6
    rec = import_game(make_game(tmp_path / "src" / "Tiny", title="Tiny Quest", full_package=True), ctx.library)
    gate, seen = threading.Event(), []
    for outcome in ("ok", "fail", "cancel"):
        dlg = FreeSpaceDialog(ctx, rec.id)
        ctx.set_busy(rec.id, True)

        def work(progress=None, cancel=None, outcome=outcome):
            gate.wait(10)
            if outcome == "fail":
                raise storage.PSPURPError("nope")
            if outcome == "cancel":
                from pspurp.core import Cancelled
                raise Cancelled()
            return 42
        changed = []
        ctx.library_changed.connect(lambda: changed.append(1))
        dlg._run(work, on_done=lambda r: seen.append(("ui", r)), app_done=lambda r: seen.append(("app", r)))
        job = dlg.job
        _free(dlg)
        assert not shiboken6.isValid(dlg)
        gate.set()
        qtbot.waitUntil(lambda: rec.id not in ctx.busy and changed and not job.isRunning(), timeout=10000)
        gate.clear()
    assert seen == [("app", 42)]


def test_auto_backup_date_is_saved_when_the_card_went(ctx, qtbot, monkeypatch):
    """Settings › Backups' quiet auto backup: its settings are saved even if the card was deleted meanwhile."""
    import threading
    bc = BackupsCard(ctx)
    gate, saved = threading.Event(), []
    monkeypatch.setattr(ctx, "save_settings", lambda: saved.append(1))
    bc._start(lambda progress=None, cancel=None: gate.wait(10) and "info", quiet=True,
              app_done=lambda _i: ctx.save_settings(), on_done=lambda _i: saved.append("ui"))
    job = bc.job
    _free(bc)
    gate.set()
    qtbot.waitUntil(lambda: bool(saved) and not job.isRunning(), timeout=10000)
    assert saved == [1]


def test_free_space_dialog_long_title_wraps(ctx, qtbot, tmp_path):
    """A long game title wraps: a one-line title set the dialog's minimum width past 1000 px and cut its text."""
    long = "The Very Long Adventure of a Hero Who Walked Across Every Kingdom of the Land"
    rec = import_game(make_game(tmp_path / "src" / "Long", title=long, full_package=True), ctx.library)
    dlg = FreeSpaceDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    assert dlg.minimumSizeHint().width() < 700
    from PySide6.QtWidgets import QLabel
    title = next(lb for lb in dlg.findChildren(QLabel) if lb.objectName() == "Title")
    assert title.text().endswith(long) and title.wordWrap()
    assert any("keep it in your library" in lb.text() for lb in dlg.findChildren(QLabel))
