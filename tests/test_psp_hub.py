"""The combined PSP page against the fake model (offscreen)."""
import os
import time

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pspurp.ui import theme  # noqa: E402
from pspurp.ui.psp_hub import PspHubPage, ago, duration, left_out_text  # noqa: E402
from pspurp.ui.psp_model import (DONE, FAILED, LINK, NOT_CONNECTED, USB, FakePspModel, HistoryEntry, PspStatus,  # noqa: E402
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
    # qtbot has closed the pages and asked for their deletion by now: delete them before the theme goes back,
    # or setStyleSheet re-polishes every widget of a dead page (most of this file's time on a loaded server)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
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
    assert p.sync_btn.text().startswith("Sync 3 games + 1 save + players  ·  ") and "MB" in p.sync_btn.text() and "min" in p.sync_btn.text()
    assert visible(p.usb_btn) and p.eject_btn.text() == "Disconnect"


def test_low_battery_note_before_the_sync(page_for):
    """<= 20 % on battery power: a warning by the Sync button (the sync still starts); none on the charger."""
    m = FakePspModel(linked(battery=72), demo_changes())
    p = page_for(m)
    assert not visible(p.battery_note)
    m.status = linked(battery=14)
    m.status_changed.emit()
    assert visible(p.battery_note) and "14%" in p.battery_note.label.text() and visible(p.sync_btn)
    assert p.sync_btn.isEnabled()
    m.status = linked(battery=14, charging=True)
    m.status_changed.emit()
    assert not visible(p.battery_note)
    m.status = linked(battery=14, ac=True)
    m.status_changed.emit()
    assert not visible(p.battery_note)


def test_big_wifi_sync_battery_note(page_for):
    """Over WiFi a sync too big for the battery left warns above 20 %; the same over the USB link doesn't."""
    from pspurp.core import battery
    changes = demo_changes()
    nbytes = sum(c.size_bytes for c in changes if c.selected and not c.blocked)
    need = battery.wifi_need_pct(nbytes)
    level = max(battery.WARN_PCT + 1, need + battery.STOP_PCT)
    if need + battery.STOP_PCT < level:          # demo changes too small to matter: make one big
        changes[0].size_bytes += int((level - battery.STOP_PCT) * 60 * battery.WIFI_BPS / battery.WIFI_DRAIN_PCT_PER_MIN)
    m = FakePspModel(linked(battery=level), changes)
    p = page_for(m)
    assert not visible(p.battery_note)
    m.status = linked(battery=level, wifi=True)
    m.status_changed.emit()
    assert visible(p.battery_note) and "WiFi" in p.battery_note.label.text() and p.sync_btn.isEnabled()


def test_unticking_updates_model_and_button_live(page_for):
    m = FakePspModel(linked(), demo_changes())
    p = page_for(m)
    p.rows["g:yume"].check.click()
    assert ("select", "g:yume", False) in m.calls
    assert p.sync_btn.text().startswith("Sync 2 games + 1 save + players")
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
    assert visible(p.progress) and visible(p.stop_btn) and not visible(p.sync_btn)   # at once, before the model
    qtbot.waitUntil(lambda: m.syncing, timeout=1000)
    assert visible(p.stop_btn) and not visible(p.sync_btn)
    assert p.lead.text().startswith("Syncing 1 of 5")
    m.step()
    qtbot.waitUntil(lambda: visible(p.rows["g:yume"].bar), timeout=1000)   # row renders are throttled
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
    assert p.sync_btn.text().startswith("Sync 3 games + players")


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
    assert nav_state(m)[:3] == ("Via link", "ok", "5")
    assert nav_state(m)[3].endswith("5 changes waiting")
    m.set_selected("g:yume", False)
    assert nav_state(m)[2] == "4"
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
    assert p.lead.text().startswith("Open PSPURP on the PSP")           # no "(button above)": the PSP page has none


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
    assert p.sync_btn.text().startswith("Install launcher & players  ·  1.0 MB")


# ---- On your PSP ------------------------------------------------------------------------------------------
def _psp_rows():
    from pspurp.ui.psp_model import OnPspRow
    MB = 1024 ** 2
    return [OnPspRow("PSP/GAME/PSPURP/games/a", "Alpha", "RPG Maker 2003", 40 * MB, "synced", True, 2,
                     removal_note="Its 2 save files are backed up to this PC first."),
            OnPspRow("PSP/GAME/PSPURP/games/b", "Bravo", "PICO-8", 300 * MB, "update", True, 0),
            OnPspRow("PSP/GAME/Hand", "Charlie", "RPG Maker 2000", 120 * MB, "hand-copied", False, 1,
                     removal_note="Its 1 save file stays on the PSP.")]


def test_on_psp_lists_sorts_and_removes_with_a_confirmation(page_for, monkeypatch):
    m = FakePspModel(linked(), [])
    p = page_for(m)
    m.set_on_psp(_psp_rows())
    assert visible(p.psp_card) and len(p.psp_rows) == 3
    order = lambda: [p.psp_rows_lay.itemAt(i).widget().row.title for i in range(p.psp_rows_lay.count())]  # noqa: E731
    assert order() == ["Alpha", "Bravo", "Charlie"]
    p.psp_sort.setCurrentIndex(1)
    assert order() == ["Bravo", "Charlie", "Alpha"]
    hand = p.psp_rows["PSP/GAME/Hand"]
    assert "Copied by hand" in hand.meta.text()
    assert [a.text() for a in hand.menu.actions()] == ["Remove from PSP…", "Move to PC…", "Add to library"]
    assert [a.text() for a in p.psp_rows["PSP/GAME/PSPURP/games/a"].menu.actions()] == ["Remove from PSP…"]
    # pick two: the space bar shows what they would free; Remove selected asks first (saves spelled out)
    hand.check.setChecked(True)
    p.psp_rows["PSP/GAME/PSPURP/games/a"].check.setChecked(True)
    assert "frees 160" in p.space.label.text() and p.psp_remove_btn.text() == "Remove 2 selected"
    asked = []
    monkeypatch.setattr(p, "_confirm_check", lambda title, text, ok, check: asked.append((text, check)) or (True, False))
    p.psp_remove_btn.click()
    text, check = asked[0]
    assert "• Alpha: 2 save files" in text and "• Charlie: 1 save file" in text
    assert "Saves stay on the PSP unless you tick “Also delete saves”" in text and "backed up to this PC" in text
    assert "“Charlie” isn't in your library" in text and check == "Also delete saves (3 save files)"
    assert m.calls[-1][0] == "remove" and set(m.calls[-1][1]) == {"PSP/GAME/Hand", "PSP/GAME/PSPURP/games/a"}
    assert m.calls[-1][2] is False                       # box left off: saves stay on the memory stick
    assert "Removal waiting for Sync" in hand.meta.text() and not p.psp_picked
    assert [a.text() for a in hand.menu.actions()] == ["Keep it on the PSP", "Add to library"]
    hand.menu.actions()[0].trigger()
    assert m.calls[-1] == ("cancel_removal", "PSP/GAME/Hand")


def test_on_psp_disconnected_shows_last_known_list_greyed(page_for):
    m = FakePspModel(PspStatus(ever_connected=True, free_bytes=GB, total_bytes=16 * GB), [])
    p = page_for(m)
    m.set_on_psp(_psp_rows(), as_of=time.time() - 7200)
    assert visible(p.psp_card) and p.psp_note.text().startswith("As of 2 h") or "As of" in p.psp_note.text()
    assert not visible(p.psp_remove_btn)
    assert not p.psp_rows["PSP/GAME/Hand"].menu_btn.isEnabled()
    assert not visible(p.psp_rows["PSP/GAME/Hand"].check)


def test_space_bar_shows_net_growth_not_bytes_copied(page_for):
    from pspurp.ui.psp_model import Change
    MB = 1024 ** 2
    repair = Change(key="game:stp", group="updates", title="Slay the Princess", size_bytes=800 * MB, reason="",
                    selected=True, net_bytes=0, headroom=0)
    new = Change(key="game:x", group="new", title="X", size_bytes=10 * MB, reason="", selected=True)
    m = FakePspModel(linked(free_bytes=462 * MB), [repair, new])
    p = page_for(m)
    txt = p.space.label.text()
    assert "adds 10" in txt and "800" not in txt.split("adds")[1]


def test_memory_stick_check_line_over_the_link_and_usb(page_for):
    m = FakePspModel(linked(), [])
    p = page_for(m)
    assert visible(p.check_btn) and not visible(p.health_row)
    p.check_btn.click()
    assert ("check",) in m.calls
    m.set_health(kind="warn", text="109 game files are missing or damaged (Swans At The Welkin). The Repair rows "
                 "under Updates put them back at the next Sync. The deep file-system check and repair need USB "
                 "drive mode.", needs_usb=True)
    assert visible(p.health_row) and "Swans" in p.health_note.label.text()
    assert visible(p.health_usb) and not visible(p.health_fix)
    p.health_usb.click()
    assert ("deep_check",) in m.calls
    m.set_status(connection=USB, card_folder="/run/media/psp")
    m.set_health(kind="danger", text="File system: errors.", needs_usb=False, can_repair=True)
    assert visible(p.health_fix) and not visible(p.health_usb)
    p.health_fix.click()
    assert ("repair_card",) in m.calls


def test_a_refused_row_says_why_it_is_not_copied(page_for):
    """A build the PSP's player refuses: no box, its tooltip is the reason (not the players row's "Always part of
    the sync"); once it can be ticked again the tooltip goes."""
    from dataclasses import replace
    from pspurp.ui.psp_model import Change
    why = "Not copied: this game was converted by an older PSPURP and won't start on the PSP. Rebuild it first."
    c = Change("game:n", "new", "Tiny Novel", 5 << 20, why, selected=False, game_id="n", rebuild="too-old",
               can_toggle=False)
    m = FakePspModel(linked(), [c])
    p = page_for(m)
    row = p.rows["game:n"]
    assert not visible(row.check) and visible(row.rebuild_btn)
    assert row.toolTip() == row.reason.text() == why
    m.set_changes([replace(c, can_toggle=True, rebuild="", reason="Copy to the PSP")])
    assert visible(p.rows["game:n"].check) and p.rows["game:n"].toolTip() == ""


def test_old_renpy_build_rows_offer_rebuild(page_for):
    """A Ren'Py game an older PSPURP converted: its Changes row shows the note (unticked) and a Rebuild button; its
    On your PSP row says so and has "Rebuild for the PSP"."""
    from pspurp.ui.psp_model import Change, OnPspRow
    note = "Copy to the PSP Needs a rebuild: converted by an older PSPURP, won't start on the PSP. Not ticked"
    m = FakePspModel(linked(), [Change("game:n", "new", "Tiny Novel", 5 << 20, note, selected=False,
                                       game_id="n", rebuild="too-old"),
                                Change("game:y", "new", "Yume Nikki", 38 << 20, "Copy to the PSP", game_id="y")])
    p = page_for(m)
    row, plain = p.rows["game:n"], p.rows["game:y"]
    assert not row.check.isChecked() and "won't start on the PSP" in row.reason.text()
    assert visible(row.rebuild_btn) and not visible(plain.rebuild_btn)
    row.rebuild_btn.click()
    assert m.calls[-1] == ("rebuild", "n")
    row.check.setChecked(True)                      # the owner can still tick it
    assert m.calls[-1] == ("select", "game:n", True)
    m.set_on_psp([OnPspRow("PSP/GAME/PSPURP/games/n", "Tiny Novel", "Ren'Py", 5 << 20, "synced", True, 0,
                           note="Needs a rebuild: converted by an older PSPURP, won't start on the PSP",
                           rebuild="too-old", game_id="n")])
    w = p.psp_rows["PSP/GAME/PSPURP/games/n"]
    assert "won't start on the PSP" in w.meta.text()
    act = next(a for a in w.menu.actions() if a.text() == "Rebuild for the PSP")
    act.trigger()
    assert m.calls[-1] == ("rebuild", "n")


def test_device_panel_sits_below_connection_and_keeps_the_wizard(page_for, tmp_path):
    """'Your PSP' (model / firmware / CFW + modding wizard) is shown in the hub right below the connection card;
    once CFW is permanent the primary button goes, but the 'Modding guide…' link still opens the wizard."""
    from pspurp.core.psp_device import Connection, psp_info
    from pspurp.ui.modding_dialog import YourPspPanel
    from test_modding import LAUNCHER_JSON
    p = page_for(FakePspModel(linked(), demo_changes()))
    panel = YourPspPanel(None)
    p.set_device_panel(panel)
    assert not visible(panel)                      # nothing reported yet: no empty card with a blank chip
    lay = p._lay
    assert lay.indexOf(panel) == lay.indexOf(p.status_card) + 1
    panel.show_info(None, None, Connection())
    assert not visible(panel)                      # no stick: no card
    d = tmp_path / "PSP" / "GAME" / "PSPURP"
    d.mkdir(parents=True)
    (d / "device.json").write_text(LAUNCHER_JSON)
    panel.show_info(tmp_path, psp_info(tmp_path), Connection())
    assert visible(panel) and visible(panel.mod_btn) and not visible(panel.guide_btn)
    assert panel.mod_btn.text() == "Make CFW permanent…"
    (d / "device.json").write_text(LAUNCHER_JSON.replace('"permanent": false', '"permanent": true'))
    panel.show_info(tmp_path, psp_info(tmp_path), Connection())
    assert not visible(panel.mod_btn) and visible(panel.guide_btn)


def test_no_plan_yet_is_not_in_sync(page_for):
    """Connected while the first plan runs (AGS card copies) or after it failed: never "Everything is in sync"
    nor "No games on the PSP yet" — the page says it's still working it out."""
    m = FakePspModel(linked(), [])
    m.planning = "Getting the sync ready: converting audio"
    p = page_for(m)
    m.set_changes([])
    assert not visible(p.in_sync) and visible(p.planning_note)
    assert "converting audio" in p.planning_note.label.text()
    m.set_on_psp([])
    assert "No games" not in p.psp_note.text()
    m.planning = ""
    m.set_changes([])
    assert visible(p.in_sync) and not visible(p.planning_note)


def test_a_game_left_out_of_the_sync_is_named(page_for):
    m = FakePspModel(linked(), [])
    m.left_out = ["“Tiny”: its game file is missing on this PC, so its copy on the PSP was left as it is."]
    p = page_for(m)
    m.set_changes([])
    assert visible(p.left_note) and "“Tiny”" in p.left_note.label.text() and not visible(p.in_sync)
    m.left_out = []
    m.set_changes([])
    assert visible(p.in_sync) and not visible(p.left_note)


def test_games_left_out_for_one_reason_share_the_sentence():
    why, other = "its game file is missing on this PC.", "some of its files couldn't be put back."
    assert left_out_text([f"“A”: {why}"]) == f"Not synced:\n“A”: {why}"
    assert left_out_text([f"“A”: {why}", f"“B”: {other}", f"“C: x”: {why}", "no title"]) == (
        f"Not synced:\n“A”, “C: x” (the same for each): {why}\n“B”: {other}\nno title")
    assert left_out_text([f"“{i}”: {why}" for i in range(7)]).startswith("Not synced:\n“0”, “1”, “2”, “3”, “4” and 2 more (")
    assert left_out_text([f"“{i}”: {i}" for i in range(7)]).endswith("“4”: 4\n… and 2 more")


def test_hub_confirm_is_the_app_confirm(page_for, monkeypatch):
    """The hub's questions (Remove, Move to PC, Rename, Move PSPURP) go through widgets.confirm."""
    from pspurp.ui import psp_hub
    p = page_for(FakePspModel(linked(), []))
    asked = []
    monkeypatch.setattr(psp_hub, "confirm", lambda parent, title, text, yes: asked.append((parent, title, yes)) or True)
    assert p._confirm("Remove it?", "Gone at the next Sync.", "Remove at next Sync")
    assert asked == [(p, "Remove it?", "Remove at next Sync")]


def test_fix_names_lists_confirms_and_renames(page_for, monkeypatch):
    # #94: names a computer wrote as themselves in the game folders: "Fix names…" (USB drive mode) shows the list,
    # renames after a confirm, then says what happened
    from pspurp.core.card_names import NameFix
    from pspurp.ui import widgets
    m = FakePspModel(linked(), [])
    p = page_for(m)
    m.set_status(connection=USB, card_folder="/run/media/psp")
    m.set_health(kind="warn", text="2 file names in the game folders were written by a computer…", bad_names=2)
    assert visible(p.health_names) and not visible(p.health_fix)
    m.fake_name_fixes = [NameFix("PSP/GAME/G/café.wav", "PSP/GAME/G/cafﾃｩ.wav", False),
                         NameFix("PSP/GAME/G/Thé", "PSP/GAME/G/Thﾃｩ", True),
                         NameFix("PSP/GAME/G/Ó fond.wav", None, False)]
    asked, told = [], []
    monkeypatch.setattr(p, "_confirm", lambda title, text, ok: asked.append((title, text)) or False)
    monkeypatch.setattr(widgets, "show_info", lambda parent, title, msg: told.append((title, msg)))
    p.health_names.click()
    title, text = asked[-1]
    assert title == "Rename 2 file names?" and "café.wav → cafﾃｩ.wav" in text and "Thé → Thﾃｩ/" in text
    assert "1 name the PSP can't store" in text and ("fix_names", 3) not in m.calls     # declined: nothing renamed
    monkeypatch.setattr(p, "_confirm", lambda title, text, ok: True)
    p.health_names.click()
    assert ("fix_names", 3) in m.calls and told[-1] == ("File names fixed", "2 names fixed.")
    assert not visible(p.health_names)                                  # the check found none left
    m.set_status(connection=LINK)
    m.set_health(bad_names=1)
    assert not visible(p.health_names)                                  # renaming needs USB drive mode


def test_nav_state_names_the_transport_like_the_page(qapp):
    from pspurp.ui.psp_hub import nav_state
    m = FakePspModel(linked(), [], auto_timer=False)
    assert nav_state(m)[0].startswith("Via link")
    assert nav_state(m, "WiFi link")[0] == "WiFi link · 72%"
    m.set_status(connection=NOT_CONNECTED, ever_connected=True)
    assert nav_state(m, "USB link")[0] == "Not connected"          # no connection: the transport isn't named


def test_remove_from_psp_also_delete_saves_box(page_for, monkeypatch):
    """Owner 12-13: Remove from PSP asks with an "Also delete saves" box, off by default; only a tick deletes
    them. A game without saves gets the plain confirm (no box)."""
    from pspurp.ui import psp_hub
    m = FakePspModel(linked(), [])
    p = page_for(m)
    m.set_on_psp(_psp_rows())
    seen = []

    def fake_check(parent, title, text, yes, check, checked=False, tip=""):
        seen.append((title, text, check, checked))
        return True, True                                 # the owner ticks it
    monkeypatch.setattr(psp_hub, "confirm_check", fake_check)
    p._ask_remove(["PSP/GAME/PSPURP/games/a"])
    title, text, check, checked = seen[-1]
    assert title == "Remove “Alpha” from the PSP?" and check == "Also delete saves (2 save files)" and not checked
    assert "Its 2 save files stay on the PSP unless you tick" in text and "backed up to this PC first" in text
    assert m.calls[-1] == ("remove", ("PSP/GAME/PSPURP/games/a",), True)
    p._ask_remove(["PSP/GAME/Hand"])
    assert "can't be backed up" in seen[-1][1] and m.calls[-1] == ("remove", ("PSP/GAME/Hand",), True)
    plain = []
    monkeypatch.setattr(p, "_confirm", lambda title, text, ok: plain.append(text) or True)
    p._ask_remove(["PSP/GAME/PSPURP/games/b"])
    assert "It has no saves on the PSP." in plain[-1] and len(seen) == 2
    assert m.calls[-1] == ("remove", ("PSP/GAME/PSPURP/games/b",), False)


def test_confirm_check_box_is_off_by_default(qapp, monkeypatch):
    from pspurp.ui import widgets
    boxes = []

    def fake_run(box):
        boxes.append(box)
        cb = box.checkBox()
        assert cb is not None and not cb.isChecked() and cb.text() == "Also delete saves"
        cb.setChecked(True)
        next(b for b in box.buttons() if b.text() == "Remove").click()
    monkeypatch.setattr(widgets, "run_modal", fake_run)
    assert widgets.confirm_check(None, "Remove?", "Gone.", "Remove", "Also delete saves") == (True, True)
    assert boxes


def test_remove_many_from_psp_confirm_is_capped(page_for, monkeypatch):
    """Removing a big pick from the PSP: the confirm lists NAME_LINES games, then "…and N more"."""
    from pspurp.ui.psp_model import OnPspRow
    m = FakePspModel(linked(), [])
    p = page_for(m)
    rows = [OnPspRow(f"PSP/GAME/PSPURP/games/g{i}", f"Game {i}", size_bytes=1024, removal_note="Saves kept")
            for i in range(p.NAME_LINES + 3)]
    m.set_on_psp(rows)
    asked = []
    monkeypatch.setattr(p, "_confirm", lambda title, text, ok: asked.append((title, text)) or False)
    p._ask_remove([r.key for r in rows])
    title, text = asked[-1]
    assert title == f"Remove {len(rows)} games from the PSP?"
    assert text.count("• ") == p.NAME_LINES and text.endswith("…and 3 more")


def test_fix_names_that_all_stay_say_no_names_changed(page_for, monkeypatch):
    from pspurp.core.card_names import NameFix
    from pspurp.ui import widgets
    m = FakePspModel(linked(), [])
    p = page_for(m)
    m.set_status(connection=USB, card_folder="/run/media/psp")
    m.fake_name_fixes = [NameFix(f"PSP/GAME/G/é{i}.wav", f"PSP/GAME/G/ﾃｩ{i}.wav", False)
                         for i in range(p.NAME_LINES + 2)]

    def keep_all(fixes):
        for f in fixes:
            f.result = "kept: differs"
        return fixes
    monkeypatch.setattr(m, "fix_names", keep_all)
    monkeypatch.setattr(p, "_confirm", lambda title, text, ok: True)
    told = []
    monkeypatch.setattr(widgets, "show_info", lambda parent, title, msg: told.append((title, msg)))
    p._fix_names()
    title, msg = told[-1]
    assert title == "No names changed" and msg.startswith("0 names fixed.")
    assert msg.count("• ") == p.NAME_LINES and msg.endswith("…and 2 more")


def test_repair_running_shows_in_the_health_row(page_for):
    """A memory stick repair (classic page's fsck) shows on the PSP page; Repair… hides meanwhile."""
    m = FakePspModel(linked(), [])
    p = page_for(m)
    m.set_status(connection=USB, card_folder="/run/media/psp")
    m.set_health(kind="warn", text="The memory stick has file system errors.", can_repair=True)
    assert visible(p.health_fix)
    p.set_repairing(True)
    assert not visible(p.health_fix) and "Repairing" in p.health_note.label.text()
    m.set_status(connection=NOT_CONNECTED)                            # fsck closes the stick: still shown
    assert visible(p.health_row)
    m.set_status(connection=USB)
    p.set_repairing(False)
    assert visible(p.health_fix) and "file system errors" in p.health_note.label.text()


def test_plugged_in_lead_names_no_missing_button(page_for):
    """Plugged in, stick closed: the lead says what to do on the PSP (the PSP page shows no "Open" button)."""
    m = FakePspModel(PspStatus(storage_closed=True), demo_changes()[:1], auto_timer=False)
    p = page_for(m)
    assert p.lead.text() == "Open PSPURP on the PSP and these are ready to sync."
