"""Offscreen smoke tests: Free up space / Get files back dialogs, Settings → Storage and Backups, Restore."""
import json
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


def test_a_backup_made_around_damage_says_so(ctx, qtbot, tmp_path, monkeypatch):
    from pspurp.ui import storage_ui
    m = ctx.library.root / "psp-shadow/0123/card/PSP/GAME/PSPURP/games/x/pspurp.json"
    m.parent.mkdir(parents=True)
    m.write_bytes(b"")
    said = []
    monkeypatch.setattr(storage_ui, "show_info", lambda _p, title, text: said.append((title, text)))
    bc = BackupsCard(ctx)
    qtbot.addWidget(bc)
    bc.timer.stop()
    bc._backup_now()
    qtbot.waitUntil(lambda: bc.job is None and bool(said), timeout=10000)
    assert said[0][0] == "Backup saved" and "games/x/pspurp.json" in said[0][1]
    bc._refresh_last()
    assert "games/x/pspurp.json" in bc.last.text().replace("\u200b", "")    # (may wrap at the slashes)


def test_failed_auto_backup_is_shown(ctx, qtbot, tmp_path, monkeypatch):
    """The quiet auto backup that couldn't be made says why in Settings › Backups, until one works."""
    bc = BackupsCard(ctx)
    qtbot.addWidget(bc)
    bc.timer.stop()
    monkeypatch.setattr(backup, "AUTO_MAX", 1)
    bc.auto_check()
    qtbot.waitUntil(lambda: bc.job is None, timeout=10000)
    assert "wasn't made" in bc.last.text() and "too much" in bc.last.text()
    monkeypatch.setattr(backup, "AUTO_MAX", 1 << 30)
    bc.auto_check()
    qtbot.waitUntil(lambda: bc.job is None, timeout=10000)
    assert "wasn't made" not in bc.last.text() and "Newest" in bc.last.text()


def test_restore_result_is_not_cut(ctx, qtbot, tmp_path):
    """The dialog grows with its result (the names of the games with newer saves took more lines than it had)."""
    info = backup.create_backup(backup.SETTINGS, tmp_path / "backups", backup.Places.current(ctx.library.root))
    dlg = RestoreDialog(ctx, info.path)
    qtbot.addWidget(dlg)
    dlg.show()
    qtbot.wait(50)
    titles = ["Alpha Quest", "The Very Long Adventure of a Hero", "Beta", "Gamma", "Delta"]
    dlg._done(backup.RestoreResult(None, 5, newer_saves=titles))
    text = dlg.result.text
    qtbot.wait(100)
    assert "newer saves of Alpha Quest" in text.text().replace("\u200b", "")
    assert text.width() > 0 and text.height() >= text.heightForWidth(text.width())
    dlg._ended(None, None, "A long reason why it didn't work. " * 12)
    qtbot.wait(100)
    assert text.height() >= text.heightForWidth(text.width())


def test_a_killed_restore_is_undone_before_the_settings_are_read(app_home, qtbot, tmp_path):
    """The app would run with the backup's settings and save them over the ones that come back."""
    from pspurp.core import swap_journal
    root = tmp_path / "Lib"
    Library(root)
    Settings(library_dir=str(root), extra={"theme": "light"}).save()
    f = app_home / "settings.json"
    mine = f.read_bytes()
    j = swap_journal.SwapJournal(root, "0badc0de")
    j.write(f, json.dumps({"library_dir": str(root), "extra": {"theme": "dark"}}).encode())
    j.close(remove=False)                                    # killed here: no commit, the lock is gone
    assert f.read_bytes() != mine
    ctx = AppContext()
    assert ctx.settings.extra["theme"] == "light" and f.read_bytes() == mine
    assert not list(tmp_path.glob(".Lib.restore-*"))
