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
    assert visible(p.transfer) == (state == "syncing")


def test_connection_rows_follow_the_transport(page):
    dev, p = page("usb-link")
    c = p.conn
    assert dev.link.transport == T_USB_LINK and c.usb.dot.on and not c.wifi.dot.on
    assert visible(c.drive_btn) and not visible(c.back_btn)
    assert c.wifi_box.isChecked()
    c.wifi_box.setChecked(False)
    assert dev.link.wifi_enabled is False and "off" in dev.log[-1].text
    dev.set_state("wifi-link")
    assert c.wifi.dot.on and "Connected" in c.wifi.line.text()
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


def test_sync_progress_and_stop(page):
    dev, p = page("usb-link")
    dev.psp.sync()
    assert visible(p.transfer)
    dev.psp.step()
    assert "of" in p.transfer.count.text() and "left" in p.transfer.line.text()
    assert p.transfer.cur.text().startswith("Now: ")
    p.transfer.stop.click()
    assert not dev.psp.syncing and not visible(p.transfer)


def test_details_and_activity(page):
    dev, p = page("error")
    assert not visible(p.hero.details)
    p.hero.details_btn.click()
    assert visible(p.hero.details) and p.hero.grid.count() >= 14
    assert "6b0be8a237854ffc" in "\n".join(v for _k, v in p.hero._rows())
    assert "!" in p.tabs.tabText(2)
    p.tabs.setCurrentIndex(2)
    a = p.activity
    n_all = a.rows.count()
    a.problems.setChecked(True)
    assert 0 < a.rows.count() < n_all
