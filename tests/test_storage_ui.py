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
    dlg.none.setChecked(True)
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
    dlg._go()
    qtbot.waitUntil(lambda: dlg.job is None, timeout=20000)
    assert not dlg.result.isHidden() and dlg.go.isHidden()
    assert ctx.library.get(rec.id).files_state == "none"            # its files weren't in the backup
