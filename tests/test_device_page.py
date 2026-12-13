"""The one PSP page (device page prototype, ui/device_page.py) against the fake device model, plus the hub
wiring it builds on (offscreen)."""
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pspurp.ui.device_model import (DEMO_STATES, T_USB_DRIVE, T_USB_LINK, T_WIFI_LINK, U_OTHER,  # noqa: E402
                                    FakeDeviceModel)
from pspurp.ui.device_page import DevicePage, OtherContentDialog  # noqa: E402


def visible(w):
    return w.isVisibleTo(w.window())


@pytest.fixture
def page(qapp, qtbot):
    # one theme only: a live theme switch re-themes every widget alive (seconds per test); renders cover both

    def make(state):
        dev = FakeDeviceModel(state)
        dev.psp.timer.stop()
        dev.psp.auto_timer = False
        p = DevicePage(dev)
        qtbot.addWidget(p)
        p.resize(1180, 900)
        p.show()
        return dev, p
    yield make


@pytest.mark.parametrize("state", DEMO_STATES)
def test_every_state_renders(page, state):
    dev, p = page(state)
    never = state == "never"
    assert visible(p.hero.howto) == never
    assert visible(p.tabs) != never
    assert visible(p.storage) != never
    assert visible(p.hub.progress) == (state == "syncing")


def test_connection_rows_follow_the_transport(page):
    dev, p = page("usb-link")
    c = p.conn
    assert dev.link.transport == T_USB_LINK and c.usb.dot.on and not c.wifi.dot.on
    assert visible(c.drive_btn) and not visible(c.back_btn)
    assert c.wifi_box.isChecked()
    c.wifi_box.setChecked(False)
    assert dev.link.wifi_enabled is False and "off" in dev.log[-1].text
    dev.set_state("wifi-link")
    assert c.wifi.dot.on and c.wifi.line.text().startswith("In use")
    assert "Playing" in p.hero.c_run.text()
    dev.set_state("usb-drive")
    assert dev.link.transport == T_USB_DRIVE and c.drive.dot.on
    assert visible(c.back_btn) and not visible(c.drive_btn)
    assert visible(p.hero.primary) and p.hero.primary.text() == "Eject"


def test_more_menu_offers_only_what_the_connection_can(page):
    dev, p = page("usb-link")
    p.hero._fill_menu()
    acts = {a.text(): a for a in p.hero.menu.actions() if a.text()}
    assert acts["Take a screenshot"].isEnabled()
    assert not acts["Quit the game"].isEnabled()           # nothing running
    assert acts["Start a game"].menu().actions()
    dev.set_state("usb-drive")
    p.hero._fill_menu()
    acts = {a.text(): a for a in p.hero.menu.actions() if a.text()}
    assert not acts["Take a screenshot"].isEnabled() and not acts["Start a game"].isEnabled()


def test_low_space_offers_other_content_and_removal_frees_it(page, qtbot):
    dev, p = page("low-space")
    s = p.storage
    assert visible(s.low) and "isn't from PSPURP" in s.low_note.label.text()
    free0 = dev.psp.status.free_bytes
    dlg = OtherContentDialog(dev, p)
    qtbot.addWidget(dlg)
    assert not dlg.rm_btn.isEnabled()
    from PySide6.QtCore import Qt
    protected = [dlg.tree.topLevelItem(i) for i in range(dlg.tree.topLevelItemCount())
                 if not dlg.tree.topLevelItem(i).flags() & Qt.ItemFlag.ItemIsUserCheckable]
    assert {i.text(0) for i in protected} == {"Plugins", "ARK Loader"}   # CFW files: listed, never removable
    top = dlg.tree.topLevelItem(0)                                         # biggest first: the ISO
    top.setCheckState(0, Qt.CheckState.Checked)
    assert dlg.rm_btn.isEnabled() and "frees" in dlg.total.text()
    other0 = next(u.bytes for u in dev.usage if u.kind == U_OTHER)
    dlg._remove()
    assert dev.psp.status.free_bytes > free0
    assert next(u.bytes for u in dev.usage if u.kind == U_OTHER) < other0
    assert "Persona.iso" not in {o.label for o in dev.other}


def test_other_content_remove_asks_with_the_app_confirm(page, qtbot, monkeypatch):
    """Remove asks through widgets.confirm (named "Remove" button, warning look, app dialog lifetime) instead of a
    bare Yes/No QMessageBox; a long pick is cut to "…and N more"."""
    from PySide6.QtCore import Qt
    from pspurp.ui import widgets
    dev, p = page("low-space")
    dlg = OtherContentDialog(dev, p)
    qtbot.addWidget(dlg)
    top = dlg.tree.topLevelItem(0)
    top.setCheckState(0, Qt.CheckState.Checked)
    asked = []
    monkeypatch.setattr(widgets, "confirm", lambda _p, title, msg, **k: asked.append((title, msg, k)) or False)
    dlg._confirm_remove()
    assert asked and asked[0][2] == {"yes": "Remove", "destructive": True} and top.text(0) in asked[0][1]
    assert top.text(0) in {o.label for o in dev.other}        # said no: nothing removed
    monkeypatch.setattr(widgets, "confirm", lambda *a, **k: True)
    dlg._confirm_remove()
    assert top.text(0) not in {o.label for o in dev.other}


def test_sync_progress_and_stop(page):
    dev, p = page("usb-link")
    p.tabs.setCurrentIndex(2)
    dev.psp.sync()                                     # auto-sync / another page: the Changes tab comes forward
    assert p.tabs.currentIndex() == 0 and visible(p.hub.progress)
    dev.psp.step()
    assert dev.psp.progress_stats is not None
    p.hub.stop_btn.click()
    for _ in range(20):
        if not dev.psp.syncing:
            break
        dev.psp.step()
    assert not dev.psp.syncing and not visible(p.hub.progress)


def test_details_and_activity(page):
    dev, p = page("error")
    assert not visible(p.hero.details)
    p.hero.details_btn.click()
    assert visible(p.hero.details) and p.hero.grid.count() >= 14
    assert "6b0be8a237854ffc" in "\n".join(v for _k, v in p.hero._rows())
    assert "1 problem" in p.tabs.tabText(2)
    p.tabs.setCurrentIndex(2)
    a = p.activity
    n_all = a.rows.count()
    a.problems.setChecked(True)
    assert 0 < a.rows.count() < n_all


def test_header_auto_sync_and_more_button(page):
    from PySide6.QtWidgets import QLabel, QPushButton
    dev, p = page("usb-link")
    titles = [w.text() for w in p.findChildren(QLabel) if w.objectName() == "PageTitle" and visible(w)]
    assert "PSP" not in titles                                   # the device name is the title
    assert p.hub.auto.parent() is not None and p.conn.isAncestorOf(p.hub.auto)
    assert isinstance(p.hero.more, QPushButton) and p.hero.more.menu() is p.hero.menu
    assert p.hero.details_btn.isCheckable() and not p.hero.details_btn.isChecked()
    p.hero.details_btn.click()
    assert p.hero.details_btn.isChecked() and visible(p.hero.details)


def test_wifi_allowed_and_in_use_are_separate(page):
    dev, p = page("usb-link")
    c = p.conn
    assert c.wifi_box.isChecked() and c.wifi_box.text() == "Allowed" and not c.wifi.dot.on
    assert c.wifi.line.text().startswith("Allowed")
    assert visible(c.usb_btn) and c.usb_btn.text() == "Disconnect"
    c.wifi_box.click()
    assert dev.link.wifi_enabled is False and c.wifi_box.text() == "Allow"
    dev.set_state("offline")
    dev.set_wifi(True)                                           # not connected: applies at the next sync
    assert c.wifi.dot.kind == "warn" and "next sync" in c.wifi.line.text()
    assert not visible(c.usb_btn)


def test_never_connected_steps_watch_and_mod(page, monkeypatch):
    dev, p = page("never")
    h = p.hero.howto
    assert visible(h) and len(h.steps) == 2 and h.timer.isActive()
    assert not visible(p.hero.notes_host)              # no "not using the link" / repair notes before a PSP
    k0 = h.live.kind
    h._blink()
    assert h.live.kind != k0
    h.mod.click()
    assert dev.busy_action == "" and visible(h.mod)
    from PySide6.QtWidgets import QFileDialog
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", staticmethod(lambda *a, **k: "/mnt/stick"))
    h.pick.click()
    from pspurp.ui.device_model import T_READER
    assert dev.link.transport == T_READER and not h.timer.isActive() and not visible(h)


def test_tabs_badges_and_list_level_tick_all(page):
    dev, p = page("usb-link")
    n_all = len(dev.psp.changes)
    n_sel = len(dev.psp.selected())
    assert p.tabs.tabText(0) == f"Changes  {n_sel} of {n_all}"
    assert not any(visible(g.toggle_all) for g in p.hub.groups.values())   # one toggle for the list
    assert visible(p.tick_all) and p.tick_all.text() == "Tick all"          # one change starts unticked
    p.tick_all.click()
    assert all(c.selected for c in dev.psp.changes if not c.blocked) and p.tick_all.text() == "Untick all"
    p.tick_all.click()
    assert not dev.psp.selected() and p.tabs.tabText(0) == f"Changes  0 of {n_all}"
    assert all(g.count.text().endswith(f"of {len([c for c in dev.psp.changes if c.group == gid])}")
               for gid, g in p.hub.groups.items() if visible(g))
    p.tabs.tabs[1].clicked.emit()
    assert p.tabs.currentIndex() == 1 and p.stack.currentIndex() == 1 and not visible(p.tick_all)


def test_sync_button_two_lines_and_covers(page):
    from pspurp.ui.device_page import two_line
    assert two_line("Sync 5 items  ·  155 MB  ·  about 2 min") == "Sync 5 items\n155 MB · about 2 min"
    assert two_line(two_line("Sync 5 items  ·  155 MB")) == "Sync 5 items\n155 MB"
    assert two_line("Sync") == "Sync"
    dev, p = page("usb-link")
    assert "\n" in p.hub.sync_btn.text() or "·" not in p.hub.sync_btn.text()
    row = p.hub.rows["g:yume"]
    assert row.cover.pixmap().width() == 144                     # the demo's painted cover, not the group icon


def test_storage_headline_after_sync_and_pending_legend(page, qapp):
    dev, p = page("usb-link")
    s = p.storage

    def legend():
        qapp.processEvents()       # new legend items show on the next event loop pass
        return [w.text() for w in s.findChildren(QLabel_()) if visible(w)]
    assert "after sync" in s.after_head.text()
    assert any(t.startswith("To sync  +") for t in legend())
    assert visible(s.review_btn) and "isn't from PSPURP" in s.review_note.text()
    for c in list(dev.psp.changes):
        dev.psp.set_selected(c.key, False)
    assert "after sync" not in s.after_head.text()
    assert not any(t.startswith("To sync") for t in legend())


def QLabel_():  # noqa: N802
    from PySide6.QtWidgets import QLabel
    return QLabel
