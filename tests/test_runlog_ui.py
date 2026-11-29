"""Last run on the PSP in the UI: detail dialog summary + log + Copy, library-card chip (offscreen)."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("RPG_POCKET_THEME", "light")

from PySide6.QtGui import QGuiApplication, QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QLabel, QPushButton, QStyleOptionViewItem  # noqa: E402

from rpg_pocket.core import Library, Settings, import_game, runlog  # noqa: E402
from rpg_pocket.ui import theme  # noqa: E402
from rpg_pocket.ui.context import AppContext  # noqa: E402
from rpg_pocket.ui.game_detail import GameDetailDialog  # noqa: E402
from rpg_pocket.ui.library_page import GameDelegate, LibraryModel  # noqa: E402

from conftest import make_game  # noqa: E402
from test_runlog import EXAMPLE  # noqa: E402


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch):
    monkeypatch.setenv("RPG_POCKET_HOME", str(tmp_path / "home"))
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.save()
    return AppContext(s, Library(tmp_path / "lib"))


def test_detail_shows_last_run_and_copies(ctx, qtbot, tmp_path):
    rec = import_game(make_game(tmp_path / "src", "Run Quest"), ctx.library)
    d = GameDetailDialog(ctx, rec.id, None)
    qtbot.addWidget(d)
    assert not d.run_card.isVisibleTo(d)                      # no run copied yet: no section
    runlog.store_run(ctx.library, rec.id, {"lastrun.log": EXAMPLE.encode(), "psp_log.txt": b"lua says no"})
    d = GameDetailDialog(ctx, rec.id, None)
    qtbot.addWidget(d)
    d.show()
    assert d.run_card.isVisibleTo(d)
    texts = [w.text() for w in d.run_card.findChildren(QLabel)]
    assert any(t.startswith("Last run on PSP: error — game/main.lua:63: attempt to call field") for t in texts)
    assert any("23300 KB memory" in t for t in texts)
    btns = {b.text(): b for b in d.run_card.findChildren(QPushButton)}
    assert not d.run_log.isVisible()
    btns["Show log"].click()
    assert d.run_log.isVisible() and "==== psp_log.txt ====" in d.run_log.toPlainText()
    btns["Copy"].click()
    assert "exit=error t=12.4" in QGuiApplication.clipboard().text()


def test_library_card_chip_for_failed_run(ctx, qtbot, tmp_path):
    rec = import_game(make_game(tmp_path / "src", "Chip Quest"), ctx.library)
    model = LibraryModel(ctx)
    assert model.last_run_for(rec) == ""
    runlog.store_run(ctx.library, rec.id, {"lastrun.log": EXAMPLE.replace("exit=error t=12.4\n", "").encode()})
    model.set_sync_states({})                                  # a card read: the cache starts over
    assert model.last_run_for(rec) == "Crashed"
    dl = GameDelegate(model)
    img = QImage(400, 200, QImage.Format.Format_ARGB32)
    for grid in (True, False):
        dl.grid = grid
        p = QPainter(img)
        opt = QStyleOptionViewItem()
        opt.rect = img.rect().adjusted(0, 0, 0, -10)
        dl.paint(p, opt, model.index(0))
        p.end()
