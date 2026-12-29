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


def test_connection_rows_follow_the_transport(page, qtbot):
    dev, p = page("usb-link")
    c = p.conn
    assert dev.link.transport == T_USB_LINK and c.usb.dot.on and not c.wifi.dot.on
    assert visible(c.drive_btn)
    assert c.wifi_box.isChecked()
    c.wifi_box.setChecked(False)
    assert dev.link.wifi_enabled is False and "off" in dev.log[-1].text
    dev.set_state("wifi-link")
    assert c.wifi.dot.on and c.wifi.line.text().startswith("In use")
    assert "Playing" in p.hero.c_run.text()
    dev.set_state("usb-drive")
    assert dev.link.transport == T_USB_DRIVE and c.drive.dot.on
    assert not visible(c.drive_btn)
    # USB drive mode: one button, the hero's ("Back to link" for a PSP), none in the Connection row
    assert not hasattr(c, "back_btn")
    assert visible(p.hero.primary) and p.hero.primary.text() == "Back to link"
    p.hero.primary.click()
    qtbot.waitUntil(lambda: dev.link.transport == T_USB_LINK, timeout=3000)


def test_hero_button_ejects_a_card_reader(page):
    from pspurp.ui.device_model import T_READER
    dev, p = page("usb-link")
    dev.choose_folder("/media/reader")
    assert dev.link.transport == T_READER
    assert visible(p.hero.primary) and p.hero.primary.text() == "Eject"
    assert not visible(p.conn.drive_btn)


def menu_texts(p):
    p.hero._fill_menu()
    return {a.text(): a for a in p.hero.menu.actions() if a.text()}


def test_more_menu_offers_only_what_the_connection_can(page):
    dev, p = page("usb-link")
    acts = menu_texts(p)
    # the launcher's remote commands can't be sent yet: no dead entries
    assert not {"Start a game", "Quit the game", "Take a screenshot", "Restart PSPURP on the PSP"} & set(acts)
    assert {"Open as USB drive", "Check the memory stick", "Set the PSP clock to this PC's time",
            "Choose memory stick folder…"} <= set(acts)
    assert all(a.isEnabled() for a in acts.values())
    dev.remote = {"screenshot", "launch"}                    # once the PSP side has them, they show
    acts = menu_texts(p)
    assert acts["Take a screenshot"].isEnabled() and acts["Start a game"].menu().actions()
    assert "Quit the game" not in acts                       # nothing running
    dev.set_state("usb-drive")
    acts = menu_texts(p)
    assert "Take a screenshot" not in acts and "Start a game" not in acts and "Open as USB drive" not in acts
    assert "Check the memory stick" in acts and "Choose memory stick folder…" in acts


def test_choose_folder_stays_in_more_after_the_first_connection(page, monkeypatch):
    from pspurp.ui import device_page
    dev, p = page("offline")
    assert visible(p.hero.more)                               # not connected, but seen before
    acts = menu_texts(p)
    assert list(acts) == ["Choose memory stick folder…"]
    picked = []
    monkeypatch.setattr(device_page, "choose_stick_folder", lambda parent, d: picked.append(d))
    acts["Choose memory stick folder…"].trigger()
    assert picked == [dev]
    dev2, p2 = page("never")
    assert not visible(p2.hero.more) and visible(p2.hero.howto.pick)   # the steps carry it before


def test_set_model_when_the_psp_didnt_say(page, monkeypatch):
    from pspurp.core import psp_device
    from pspurp.ui import device_page
    dev, p = page("usb-link")
    p.hero.details_btn.click()
    assert not visible(p.hero.set_model)                      # known model: no link
    dev.info.model = ""
    dev.device_changed.emit()
    assert visible(p.hero.set_model)
    assert dict(p.hero._rows())["Model"] == "Unknown"
    asked = []
    monkeypatch.setattr(device_page, "choose_model", lambda parent, d: asked.append(d))
    p.hero.set_model.click()
    assert asked == [dev]
    dev.set_model(psp_device.model_by_key("3000"), "6.61")
    assert not visible(p.hero.set_model) and dict(p.hero._rows())["Model"].startswith(dev.info.model)
    assert "3000" in dev.info.model and "Model set" in dev.log[-1].text
    dev.set_state("offline")
    dev.info.model = ""
    dev.device_changed.emit()
    assert not visible(p.hero.set_model)                      # nothing to write to while not connected


def test_model_dialog_saves_through_the_callback(qapp, qtbot):
    from pspurp.core import psp_device
    from pspurp.ui.modding_dialog import ModelDialog
    got = []
    dlg = ModelDialog(None, psp_device.model_by_key("2000"), "6.60", None, save=lambda m, fw: got.append((m, fw)))
    qtbot.addWidget(dlg)
    dlg._save()
    assert got == [(psp_device.model_by_key("2000"), "6.60")] and dlg.result() == dlg.DialogCode.Accepted


def test_found_drive_not_opened_offers_open(page):
    from pspurp.core.card import UnmountedDrive
    dev, p = page("offline")
    f = p.hero.found
    assert not visible(f)
    dev.drives = [UnmountedDrive("/dev/sdc1", "MS32", 32 * 1024 ** 3, "vfat")]
    dev.drives_changed.emit()
    assert visible(f) and "MS32" in f.note.label.text() and "not opened" in f.note.label.text()
    f.open_btn.click()
    assert not visible(f) and dev.link.transport != T_USB_LINK and dev.psp.status.card_folder.endswith("sdc1")
    dev3, p3 = page("never")                                  # before the first connection too
    dev3.drives = [UnmountedDrive("/dev/sdd1", "", 2 * 1024 ** 3, "vfat"), UnmountedDrive("/dev/sde1", "X", 1, "vfat")]
    dev3.drives_changed.emit()
    assert visible(p3.hero.found) and "and 1 more" in p3.hero.found.note.label.text()
    dev4, p4 = page("usb-link")                               # connected: nothing to say
    dev4.drives = [UnmountedDrive("/dev/sdc1", "MS32", 1, "vfat")]
    dev4.drives_changed.emit()
    assert not visible(p4.hero.found)


def test_copy_buttons_say_copied(page, qtbot):
    from PySide6.QtWidgets import QApplication
    from pspurp.ui import widgets
    dev, p = page("error")
    p.hero.details_btn.click()
    p.hero.copy.click()
    assert p.hero.copy.text() == "Copied ✓" and "Model:" in QApplication.clipboard().text()
    p.tabs.setCurrentIndex(2)
    p.activity.copy.click()
    assert p.activity.copy.text() == "Copied ✓"
    qtbot.waitUntil(lambda: p.hero.copy.text() == "Copy details" and p.activity.copy.text() == "Copy log",
                    timeout=widgets.FLASH_MS + 2000)


def test_flash_text_twice_keeps_the_own_text(qapp, qtbot):
    from PySide6.QtWidgets import QPushButton
    from pspurp.ui.widgets import flash_text
    b = QPushButton("Copy log")
    qtbot.addWidget(b)
    flash_text(b, ms=50)
    flash_text(b, ms=50)                                      # a second click meanwhile
    assert b.text() == "Copied ✓"
    qtbot.waitUntil(lambda: b.text() == "Copy log", timeout=2000)
    flash_text(b, ms=50)
    assert b.text() == "Copied ✓"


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
    from PySide6.QtWidgets import QCheckBox
    assert isinstance(c.wifi_box, QCheckBox) and c.wifi_box.text() == "Allow WiFi link"   # a switch, like Auto-sync
    assert c.wifi_box.isChecked() and not c.wifi.dot.on
    assert c.wifi.line.text().startswith("Allowed")
    assert visible(c.usb_btn) and c.usb_btn.text() == "Disconnect"
    c.wifi_box.click()
    assert dev.link.wifi_enabled is False and not c.wifi_box.isChecked() and c.wifi_box.text() == "Allow WiFi link"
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


def test_untick_all_works_beside_a_refused_game(page):
    """A game the PSP's player refuses is listed but can't be ticked: "Tick all" / "Untick all" (the page's and a
    group's) go by the other rows, and never ask for that one."""
    from dataclasses import replace
    dev, p = page("usb-link")
    m, hub = dev.psp, p.hub
    base = next(c for c in m.changes if c.can_toggle and not c.blocked)
    rows = [replace(base, key=f"game:{k}", title=k, game_id=k, selected=False) for k in "abc"]
    rows[0] = replace(rows[0], can_toggle=False, rebuild="too-old", reason="Not copied: it won't start on the PSP.")
    m.set_changes(rows)
    assert p.tick_all.text() == "Tick all"
    p.tick_all.click()
    assert [c.selected for c in m.changes] == [False, True, True] and p.tick_all.text() == "Untick all"
    p.tick_all.click()
    assert not m.selected() and p.tick_all.text() == "Tick all"
    g = hub.groups[base.group]
    hub._toggle_group(base.group)
    assert [c.selected for c in m.changes] == [False, True, True] and g.toggle_all.text() == "Untick all"
    hub._toggle_group(base.group)
    assert not m.selected() and g.toggle_all.text() == "Tick all"
    assert not any(c[:2] == ("select", "game:a") for c in m.calls)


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


def test_sync_button_keeps_its_height(page, qtbot, qapp):
    """The style sheet's polish took the two-line button's minimum height away: it (and everything below) jumped by
    11 px at the first change of the list."""
    from pspurp.ui import theme
    theme.apply(qapp)
    dev, p = page("usb-link")
    b = p.hub.sync_btn
    qtbot.wait(50)
    first = b.height()
    assert "\n" in b.text() and first == b.minimumHeight() >= 2 * b.fontMetrics().lineSpacing() + 2 * theme.sp(3)
    dev.psp.changes_changed.emit()
    qtbot.wait(50)
    assert b.height() == first
    p.tabs.setCurrentIndex(1)
    p.tabs.setCurrentIndex(0)
    qtbot.wait(50)
    assert b.height() == first


def test_each_tab_is_as_tall_as_its_own_list(page, qtbot, qapp):
    """127 games on the PSP: Changes was stretched to the height of that list, its rows screens apart."""
    from dataclasses import replace

    from pspurp.ui import theme
    theme.apply(qapp)       # as in the app (and in a full run, where an earlier test has applied it)
    dev, p = page("usb-link")
    card = p.hub.changes_card
    qtbot.wait(50)
    short = card.height()
    one = dev.psp.on_psp[0]
    dev.psp.on_psp = [replace(one, key=f"k{i}", title=f"Game {i}") for i in range(127)]
    dev.psp.on_psp_changed.emit()
    qtbot.wait(50)
    assert card.height() == short
    content = p.scroll.widget()
    changes_h = content.height()
    p.tabs.setCurrentIndex(1)
    qtbot.wait(50)
    rows = p.hub.psp_rows
    assert visible(p.hub.psp_card) and not visible(card)
    assert content.height() > changes_h and p.hub.psp_card.height() >= sum(w.sizeHint().height() for w in rows.values())
    dev.psp.changes_changed.emit()                           # the hub shows its Changes card: it stays under its tab
    assert not visible(card)
    p.tabs.setCurrentIndex(2)
    qtbot.wait(50)
    assert visible(p.activity) and not visible(p.hub.psp_card) and p.activity.height() < 127 * 20
    p.tabs.setCurrentIndex(0)
    qtbot.wait(50)
    assert card.height() == short and content.height() == changes_h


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


def test_ticked_removals_make_room_in_the_storage_card(page, qapp):
    """Removals from the PSP run first in a sync: the card counts the room they free, not "N short"."""
    from pspurp.ui.psp_model import Change
    MB = 1024 * 1024
    dev, p = page("usb-link")
    s = p.storage
    dev.psp.set_status(free_bytes=100 * MB)
    assert "short for this sync" in s.after_head.text()                     # ~155 MB ticked, 100 MB free
    pines = next(r for r in dev.psp.on_psp if r.title == "In the Pines")      # 212 MB on the stick
    dev.psp.set_changes(list(dev.psp.changes) + [Change(f"psprm:{pines.key}", "removed", pines.title,
                                                        pines.size_bytes, "Remove from the PSP")])
    assert "after sync" in s.after_head.text() and not s.bar.full
    qapp.processEvents()
    assert any(w.text().startswith("To remove  −") for w in s.findChildren(QLabel_()) if visible(w))


def test_other_content_remove_waits_for_a_copy(page, qtbot, monkeypatch):
    """A copy (or sync) running: Remove is greyed with why; a Remove that slips through says so and keeps the
    dialog open instead of closing as if it had worked."""
    from PySide6.QtCore import Qt
    from pspurp.ui import widgets
    dev, p = page("low-space")
    dlg = OtherContentDialog(dev, p)
    qtbot.addWidget(dlg)
    dlg.tree.topLevelItem(0).setCheckState(0, Qt.CheckState.Checked)
    assert dlg.rm_btn.isEnabled() and dlg.busy.isHidden()
    dev.set_busy("Copying to this PC…")
    assert not dlg.rm_btn.isEnabled() and "Copying" in dlg.busy.text() and not dlg.busy.isHidden()
    errors = []
    monkeypatch.setattr(widgets, "show_error", lambda _p, msg, *a, **k: errors.append(msg))
    dlg._remove()
    assert errors and "Wait for the copy" in errors[0] and dlg.result() == 0
    assert "Persona.iso" in {o.label for o in dev.other}                    # nothing removed
    dev.set_busy("")
    assert dlg.rm_btn.isEnabled()


def test_theme_switch_recolours_the_page(page, monkeypatch):
    """theme.retheme_all calls retheme() on every widget: the page's baked colours (the active connection row, the
    second text colour, the steps' rule and "or", the result edge) follow the new theme. Starts from whatever theme
    is active (an earlier test may have switched it) and switches to the other one."""
    from pspurp.ui import theme, theme_tokens
    dev, p = page("usb-link")
    old_sel = theme.tokens().sel
    assert old_sel in p.conn.usb.styleSheet()
    other, other_raw = (theme.LIGHT, theme_tokens.LIGHT) if theme.tokens().dark else (theme.DARK, theme_tokens.DARK)
    assert other.sel != old_sel
    monkeypatch.setattr(theme, "_current", other)
    for w in (p.conn, p.storage, p.hero, p.hero.howto):
        w.retheme()
    text2 = other_raw["text2"]
    assert other.sel in p.conn.usb.styleSheet() and old_sel not in p.conn.usb.styleSheet()
    assert text2 in p.hero.state2.styleSheet()
    assert text2 in p.hero.howto.watching.styleSheet() and text2 in p.hero.howto.orl.styleSheet()
    assert other.border in p.hero.howto.rules[0].styleSheet()
    from pspurp.ui.widgets import _EdgeBar, edge_note
    note = edge_note("warn", "x")
    edge = note.findChild(_EdgeBar)
    edge.retheme()
    assert other.warn in edge.styleSheet()


def test_without_the_link_the_page_offers_usb_drive(page, monkeypatch):
    """Off Linux the link's PC side doesn't run: no promise of a USB link that never connects."""
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", False)
    dev, p = page("never")
    assert "Settings › USB Connection" in p.hero.howto.steps[1].text()
    dev.set_state("offline")
    c = p.conn
    assert c.usb.line.text() == "Linux only for now" and c.usb.badge.isHidden()
    assert c.drive.badge.text() == "Default" and not c.drive.badge.isHidden()
    assert c.wifi.line.text() == "Linux only for now" and not c.wifi_box.isEnabled()
    assert c.why_text.text().startswith("USB drive (default)")


def test_page_wording_matches_what_it_shows(page):
    """One name per thing: the tab and its card say "On the PSP", the WiFi row says when it can be allowed, the
    Details' Firmware row says "—" when unknown, and moving PSPURP's result shows under Details."""
    from PySide6.QtWidgets import QLabel
    dev, p = page("usb-link")
    assert any(lb.text() == "On the PSP" for lb in p.hub.psp_card.findChildren(QLabel))
    dev.link.wifi_enabled = None
    p.conn.render()
    assert p.conn.wifi.line.text() == "Can be allowed once the PSP connects over the USB link"
    dev.info.firmware = ""
    assert dict(p.hero._rows())["Firmware"].startswith("—")
    assert p.hero.details.isAncestorOf(p.hub.install_note)
    assert "hotspot" in p.conn.wifi_box.toolTip() and "PSPLINK" not in p.conn.wifi_box.toolTip()
