"""Your PSP panel, model picker, modding wizard and Discover's "In library" by title (offscreen). Screenshots go
to ~/.cache/rpg-pocket-shots/modding/."""
import json
import os
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("RPG_POCKET_THEME", "light")

from rpg_pocket.core import modding  # noqa: E402
from rpg_pocket.core.psp_device import READER, USB, Connection, psp_info  # noqa: E402

from test_modding import LAUNCHER_JSON, _zip  # noqa: E402
from test_ui import _feed_http, ctx  # noqa: E402,F401
from conftest import make_game  # noqa: E402

SHOTS = Path.home() / ".cache" / "rpg-pocket-shots" / "modding"


def shot(widget, name):
    from PySide6.QtWidgets import QApplication
    for _ in range(3):
        QApplication.processEvents()   # widgets added to a visible page are shown on the next event loop turn
    SHOTS.mkdir(parents=True, exist_ok=True)
    widget.grab().save(str(SHOTS / f"{name}.png"))


def _card(tmp_path, report=True):
    root = tmp_path / "card"
    t = root / "PSP" / "GAME" / "TUPRP"
    t.mkdir(parents=True)
    if report:
        (t / "device.json").write_text(LAUNCHER_JSON)
    return root


def test_psp_page_your_psp_from_report(ctx, qtbot, tmp_path, monkeypatch):
    from rpg_pocket.core import psp_device
    from rpg_pocket.ui import psp_page
    monkeypatch.setattr(psp_device, "detect_connection", lambda root: Connection(USB, "PSP Type A", "Sony PSP Type A"))
    root = _card(tmp_path)
    ctx.settings.last_card = str(root)
    page = psp_page.PspPage(ctx)
    qtbot.addWidget(page)
    page.resize(900, 640)
    page.show()
    qtbot.waitUntil(lambda: page.psp_panel.info is not None, timeout=10000)
    p = page.psp_panel
    assert p.conn_chip.text() == "PSP connected (USB)"
    assert "PSP Street (E1000)" in p.line1.text() and "6.61" in p.line1.text()
    assert "PRO" in p.line2.text() and "not permanent" in p.line2.text()
    assert p.mod_btn.isVisible() and p.mod_btn.text() == "Make CFW permanent…" and not p.pick_btn.isVisible()
    assert ctx.psp_info.model.key == "street"
    shot(page, "memory-stick-your-psp-usb")


def test_psp_page_unknown_model_and_picker(ctx, qtbot, tmp_path, monkeypatch):
    from rpg_pocket.core import psp_device
    from rpg_pocket.ui import psp_page
    from rpg_pocket.ui.modding_dialog import ModelDialog
    monkeypatch.setattr(psp_device, "detect_connection", lambda root: Connection(READER, "", "Generic reader"))
    root = _card(tmp_path, report=False)
    ctx.settings.last_card = str(root)
    page = psp_page.PspPage(ctx)
    qtbot.addWidget(page)
    page.resize(900, 640)
    page.show()
    qtbot.waitUntil(lambda: page.psp_panel.info is not None, timeout=10000)
    p = page.psp_panel
    assert p.conn_chip.text() == "Memory stick (card reader)"
    assert p.line1.text() == "Unknown — choose your model" and p.pick_btn.isVisible()
    assert p.mod_btn.text() == "Mod this PSP…"
    shot(page, "memory-stick-unknown-reader")
    dlg = ModelDialog(root, None, "")
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.picker.cards["street"].clicked.emit("street")
    assert "no Wi-Fi switch" in dlg.picker.hint.text()
    dlg.fw.setText("6.61")
    shot(dlg, "model-picker")
    dlg._save()
    info = psp_info(root)
    assert info.picked and info.model.key == "street" and info.firmware == "6.61"


def test_wizard_unmodded_pages(ctx, qtbot, tmp_path):
    from rpg_pocket.ui.modding_dialog import ModdingDialog
    root = _card(tmp_path, report=False)
    dlg = ModdingDialog(ctx, root, psp_info(root), Connection(READER))
    qtbot.addWidget(dlg)
    dlg.resize(720, 640)
    dlg.show()
    assert dlg.title.text() == "Before you start" and not dlg.next_btn.isEnabled()
    shot(dlg, "wizard-1-risk")
    dlg.wiz.accept_risk()
    dlg._next()
    assert dlg.title.text() == "Which PSP is it?" and not dlg.next_btn.isEnabled()
    dlg.wiz.set_model(next(m for m in __import__("rpg_pocket.core.psp_device", fromlist=["MODELS"]).MODELS if m.key == "2000"))
    dlg._render()
    shot(dlg, "wizard-2-model")
    dlg._next()
    assert dlg.title.text() == "Check the firmware"
    edit = dlg.page_host.findChildren(__import__("PySide6.QtWidgets", fromlist=["QLineEdit"]).QLineEdit)[0]
    edit.setText("6.20")
    assert "Sony" in dlg.blocker.text() and not dlg.next_btn.isEnabled()
    shot(dlg, "wizard-3-firmware-too-old")
    edit.setText("6.61")
    assert dlg.next_btn.isEnabled()
    dlg._next()
    assert dlg.title.text() == "Copy the installer to the memory stick" and not dlg.next_btn.isEnabled()
    shot(dlg, "wizard-4-prepare")
    dlg.wiz.mark_prepared()
    dlg._next()
    assert dlg.title.text() == "Install it on the PSP"
    shot(dlg, "wizard-5-on-psp")
    dlg._next()
    assert dlg.title.text() == "Make it permanent"
    shot(dlg, "wizard-6-persist")
    dlg._next()
    assert dlg.title.text() == "Check the result" and dlg.next_btn.text() == "Done"
    assert dlg.verify_label.text() == "No report from the PSP yet."
    (root / "PSP/GAME/TUPRP/device.json").write_text(
        LAUNCHER_JSON.replace('"name": "PRO", "family": "pro"', '"name": "ARK-5 5.2.3", "family": "ark"')
        .replace('"permanent": false', '"permanent": true'))
    dlg._verify()
    assert dlg.verify_label.text().startswith("Modded ✓  ·  Permanent ✓")
    shot(dlg, "wizard-7-verify")


def test_wizard_owner_persistence_copies_infinity(ctx, qtbot, tmp_path, monkeypatch):
    from rpg_pocket.ui.modding_dialog import ModdingDialog
    root = _card(tmp_path)
    archive = tmp_path / "infinity.zip"
    archive.write_bytes(_zip({"infinity-2.0.3/standard/EBOOT.PBP": b"STD", "infinity-2.0.3/pspgo/EBOOT.PBP": b"GO"}))
    monkeypatch.setattr(modding, "download", lambda asset, progress=None, cancel=None, **k: archive)
    dlg = ModdingDialog(ctx, root, psp_info(root), Connection(USB, "PSP Type A"))
    qtbot.addWidget(dlg)
    dlg.resize(720, 640)
    dlg.show()
    assert dlg.wiz.persistence_only and "Infinity" in dlg.crumb.text()
    dlg.wiz.accept_risk()
    dlg._next()
    assert dlg.title.text() == "Copy the installer to the memory stick"
    dlg.go_btn.click()
    qtbot.waitUntil(lambda: dlg.wiz.prepared, timeout=10000)
    assert (root / "PSP/GAME/UPDATE/EBOOT.PBP").read_bytes() == b"STD"
    staged = json.loads((root / "PSP/GAME/TUPRP/staged.json").read_text())
    assert staged["items"][0]["tool"] == "Infinity"
    assert "Start › System" in dlg.result.text()
    shot(dlg, "owner-1-prepared")
    dlg._next()
    assert dlg.title.text() == "Make it permanent"
    shot(dlg, "owner-2-persist")


def test_discover_in_library_by_title_and_link(ctx, qtbot, tmp_path, monkeypatch):
    from rpg_pocket.core import import_game
    from rpg_pocket.ui.discover_page import DiscoverPage, ROLE_GAME
    monkeypatch.delenv("RPGP_ITCH_CLIENT_ID", raising=False)
    ctx.itch_http = _feed_http()
    ctx.settings.extra["discover_engines"] = ["easyrpg"]
    page = DiscoverPage(ctx)
    qtbot.addWidget(page)
    page.resize(1100, 700)
    page.show()
    qtbot.waitUntil(lambda: page.model.rowCount() == 36, timeout=10000)
    g = page.proxy.index(0, 0).data(ROLE_GAME)
    rec = import_game(make_game(tmp_path / "src", "Whatever"), ctx.library)   # "added from the memory stick"
    rec.title = g.title + " (PSP)"
    rec.itch_url = ""
    ctx.library.save()
    ctx.library_changed.emit()
    assert page.model.library_record(g) is rec and page.model.matched_by_title(g)
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    d = page.details
    assert d.state_chip.text() == "In library" and d.primary.text() == "Already in your library"
    assert d.link_btn.isVisible() and "same title" in d.note.text()
    shot(page, "discover-in-library-by-title")
    d.link_btn.click()
    assert ctx.library.get(rec.id).itch_url == g.url and not d.link_btn.isVisible()
    assert not page.model.matched_by_title(g)
