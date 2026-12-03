"""The combined PSP page against the fake model (offscreen)."""
import os
import time

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pspurp.ui import theme  # noqa: E402
from pspurp.ui.psp_hub import PspHubPage, ago, duration  # noqa: E402
from pspurp.ui.psp_model import (DONE, FAILED, LINK, USB, FakePspModel, HistoryEntry, PspStatus,  # noqa: E402
                                 demo_changes)

GB = 1024 ** 3


def linked(**kw):
    d = dict(connection=LINK, ever_connected=True, battery=72, free_bytes=9 * GB, total_bytes=16 * GB,
             card_label="PSPURP")
    d.update(kw)
    return PspStatus(**d)


@pytest.fixture(params=[False, True], ids=["light", "dark"])
def page_for(request, qapp, qtbot):
    theme.apply(qapp, dark=request.param)

    def make(model):
        p = PspHubPage(model)
        qtbot.addWidget(p)
        p.resize(900, 700)
        p.show()
        return p
    yield make
    theme.apply(qapp, dark=False)   # later test files expect the light theme


def visible(w):
    return w.isVisibleTo(w.window())


def test_never_connected_shows_how_to(page_for):
    p = page_for(FakePspModel(PspStatus()))
    assert visible(p.howto) and not visible(p.status_card)
    assert not visible(p.recent_card)


def test_connected_groups_rows_and_sync_button(page_for):
    m = FakePspModel(linked(), demo_changes())
    p = page_for(m)
    assert visible(p.status_card) and not visible(p.howto)
    assert p.conn.text() == "Connected via link" and "72%" in p.battery.text()
    assert set(p.rows) == {c.key for c in m.changes}
    for gid in ("new", "updates", "saves-from-psp", "removed", "players"):
        assert visible(p.groups[gid])
    # "Removed" starts unticked: 5 of 6 selected
    assert p.sync_btn.text().startswith("Sync 5 items") and "MB" in p.sync_btn.text() and "min" in p.sync_btn.text()
    assert visible(p.usb_btn) and p.eject_btn.text() == "Disconnect"


def test_unticking_updates_model_and_button_live(page_for):
    m = FakePspModel(linked(), demo_changes())
    p = page_for(m)
    p.rows["g:yume"].check.click()
    assert ("select", "g:yume", False) in m.calls
    assert p.sync_btn.text().startswith("Sync 4 items")
    assert p.groups["new"].count.text() == "1 of 2"
    p._toggle_group("new")                       # Tick all
    assert all(c.selected for c in m.changes if c.group == "new")


def test_live_rows_are_reused_and_dropped(page_for):
    m = FakePspModel(linked(), demo_changes())
    p = page_for(m)
    row = p.rows["g:mountain"]
    m.set_changes([c for c in m.changes if c.key != "g:yume"])
    assert "g:yume" not in p.rows and p.rows["g:mountain"] is row
    m.set_changes([])
    assert visible(p.in_sync) and not visible(p.sync_btn)


def test_inline_progress_then_history(page_for, qtbot):
    m = FakePspModel(linked(connection=USB, battery=None, card_folder="/media/psp"), demo_changes(),
                     auto_timer=False)
    m.fail_keys = {"g:mountain"}
    p = page_for(m)
    assert visible(p.folder_btn) and p.eject_btn.text() == "Eject" and not visible(p.usb_btn)
    p.sync_btn.click()
    assert m.syncing and visible(p.stop_btn) and not visible(p.sync_btn)
    assert p.lead.text().startswith("Syncing 1 of 5")
    m.step()
    assert visible(p.rows["g:yume"].bar)
    while m.syncing:
        m.step()
    # done rows leave the list; the failed one stays with Retry
    assert "g:yume" not in p.rows
    failed = p.rows["g:mountain"]
    assert m.change("g:mountain").state == FAILED and visible(failed.retry)
    assert p.recent_card.isVisible()
    failed.retry.click()
    assert ("retry", "g:mountain") in m.calls and not visible(failed.retry)


def test_stop_mid_sync(page_for):
    m = FakePspModel(linked(), demo_changes(), auto_timer=False)
    p = page_for(m)
    m.sync()
    m.step()
    p.stop_btn.click()
    assert not m.syncing and m.history[0].stopped


def test_not_connected_with_pending(page_for):
    m = FakePspModel(PspStatus(ever_connected=True, last_seen=time.time() - 7200), demo_changes()[:2])
    p = page_for(m)
    assert p.conn.text() == "Not connected" and "2 h ago" in p.seen.text()
    assert p.changes_title.text() == "Next time you plug in"
    assert not visible(p.sync_btn) and visible(p.pick_btn) and not visible(p.eject_btn)
    p.auto.click()
    assert m.auto_sync and "by themselves" in p.lead.text()


def test_running_game_blocks_its_folder(page_for):
    m = FakePspModel(linked(), demo_changes())
    p = page_for(m)
    m.set_status(running="In the Pines", running_key="s:pines")
    row = p.rows["s:pines"]
    assert not row.check.isEnabled() and row.chip.text() == "In use on the PSP"
    assert visible(p.blocked_note) and "In the Pines is running" in p.blocked_note.label.text()
    assert "Playing In the Pines" in p.running.text()
    assert p.sync_btn.text().startswith("Sync 4 items")


def test_error_with_retry(page_for):
    m = FakePspModel(linked(), demo_changes())
    p = page_for(m)
    m.set_error("The PSP stopped answering.")
    assert visible(p.error) and p.error_note.label.text() == "The PSP stopped answering."
    p.error_retry.click()
    assert not visible(p.error)


def test_secondary_actions_call_model(page_for):
    m = FakePspModel(linked(card_folder="/media/psp"), demo_changes())
    p = page_for(m)
    p.folder_btn.click()
    p.check_btn.click()
    p.usb_btn.click()
    assert ("open",) in m.calls and ("check",) in m.calls and ("usb",) in m.calls
    assert p.conn.text() == "Connected as USB drive"
    p.eject_btn.click()
    assert p.conn.text() == "Not connected"


def test_history_text(page_for):
    now = time.time()
    m = FakePspModel(linked(), [], [HistoryEntry(now - 120, 3), HistoryEntry(now - 3 * 86400, 5, 1)])
    p = page_for(m)
    texts = [p.recent_lay.itemAt(i).widget().label.text() for i in range(p.recent_lay.count())]
    assert texts == ["Synced 3 items  ·  2 min ago", "Synced 5 items, 1 didn't  ·  3 days ago"]


def test_helpers():
    assert ago(None) == "" and ago(100, 130) == "just now" and ago(0.5, 86400 * 1.5) == "yesterday"
    assert duration(20) == "under a minute" and duration(150) == "about 2 min"


def test_nav_state_follows_model(qapp):
    from pspurp.ui.psp_hub import nav_state
    m = FakePspModel(linked(), demo_changes(), auto_timer=False)
    assert nav_state(m)[:3] == ("Via link", "ok", "5 to sync")
    m.set_selected("g:yume", False)
    assert nav_state(m)[2] == "4 to sync"
    m.sync()
    assert nav_state(m)[1] == "accent" and nav_state(m)[2] == "0/4"
    m.cancel()
    m.disconnect()
    assert nav_state(m)[:2] == ("Not connected", "neutral")
    m.set_changes([])
    assert nav_state(m)[2] == ""


def test_plugged_in_with_closed_stick(page_for):
    m = FakePspModel(PspStatus(storage_closed=True), demo_changes()[:1])
    p = page_for(m)
    assert not visible(p.howto) and p.conn.text() == "PSP plugged in"
    assert visible(p.usb_btn) and p.usb_btn.text() == "Open memory stick" and not visible(p.pick_btn)
    assert "Open the PSP's memory stick" in p.lead.text()


def test_clock_line_fix_notice_and_zone_question(page_for):
    m = FakePspModel(linked(), [])
    p = page_for(m)
    assert not visible(p.clock_row) and not visible(p.zone_note)
    m.set_clock(line="The PSP's clock is 3 years behind.", off=True, can_fix=False)
    assert visible(p.clock_row) and not visible(p.clock_fix)           # in a game: no Fix…
    m.set_clock(can_fix=True)
    assert visible(p.clock_fix)
    p.clock_fix.click()
    assert ("fix_clock",) in m.calls and not visible(p.clock_fix) and p.clock_line.text() == "PSP clock right."
    m.set_clock(notice="The PSP's clock was 3 years behind; it now has the PC's time.")
    assert visible(p.clock_notice) and "now has the PC's time" in p.clock_notice.label.text()
    m.set_clock(suggestion="The PSP is set to UTC, this PC to UTC+2. Use the PC's time zone on the PSP?")
    assert visible(p.zone_note)
    p.zone_no.click()
    assert ("zone", False) in m.calls and not visible(p.zone_note)
    m.disconnect()
    assert not visible(p.clock_row) and not visible(p.clock_notice)


def test_no_link_hint_on_usb(page_for):
    m = FakePspModel(linked(connection=USB, battery=None, card_folder="/media/psp", no_link=True), demo_changes())
    p = page_for(m)
    assert visible(p.no_link_note) and "PSPURP link" in p.no_link_note.label.text()
    assert visible(p.sync_btn) and p.sync_btn.isEnabled()                 # USB sync still works
    m.set_status(connection=LINK, no_link=False)
    assert not visible(p.no_link_note)


def test_always_synced_row_has_no_misleading_box(page_for):
    from pspurp.ui.psp_model import Change
    m = FakePspModel(linked(), [Change("players", "players", "Players & launcher", 1 << 20, can_toggle=False)])
    p = page_for(m)
    row = p.rows["players"]
    assert not visible(row.check) and row.toolTip() == "Always part of the sync"
    assert row.parent() is not None and row.window() is p.window()
    assert p.sync_btn.text().startswith("Sync 1 item")
