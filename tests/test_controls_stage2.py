"""Controls stage 2: detection (LÖVE / TIC-80 / PICO-8 / AGS / itch text), the preset model, PSP-side round trip of
user presets, keys seen while playing (controls-seen.txt), and an offscreen editor smoke test."""
import os
import time

import pytest

from conftest import make_game
from pspurp.core import controls as C, controls_detect as D, import_game, itch, sync
from pspurp.core.settings import Layout

PG = Layout.PER_GAME

LOVE_MAIN = '''
local controls = { jump = "space", shoot = "x" }
function love.update(dt)
  if love.keyboard.isDown("left", "a") then x = x - 1 end
  if love.keyboard.isDown("right", "d") then x = x + 1 end
  if love.keyboard.isDown("up") then y = y - 1 end
  if love.keyboard.isDown("down") then y = y + 1 end
  if love.keyboard.isDown(controls.jump) then jump() end
end
function love.keypressed(key)
  if key == "space" then jump() elseif key == "x" then shoot() end
  if key == "escape" then pause() end
  if key == "return" then start() end
  if key == "c" then dash() end
end
'''


def _love_game(root, main=LOVE_MAIN):
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.lua").write_text(main)
    (root / "conf.lua").write_text('function love.conf(t) t.window.title = "Key Test" t.identity = "keytest" end\n')
    return root


# ---- detection -------------------------------------------------------------------------------------------------
def test_love_scan_and_auto_mapping():
    sc = D.scan_love([LOVE_MAIN])
    assert sc["keys"]["space"] >= 2 and sc["keys"]["left"] and sc["keys"]["a"] and sc["keys"]["escape"]
    assert sc["labels"] == {"key:space": "jump", "key:x": "shoot"}
    auto = D.love_auto(sc["keys"], C.find_preset("love-gamepad"))
    assert auto["LEFT"] == "pad:dpleft key:left key:a" and auto["UP"] == "pad:dpup key:up"
    assert auto["CROSS"] == "pad:a key:space"           # the most used action key
    assert auto["START"] == "pad:start key:return" and auto["SELECT"] == "pad:back key:escape"
    assert {auto["CIRCLE"], auto["SQUARE"]} == {"pad:b key:x", "pad:x key:c"}


def test_love_import_gets_auto_preset_and_labels(tmp_path, lib, card):
    rec = import_game(_love_game(tmp_path / "kg"), lib)
    rec = lib.get(rec.id)
    info = C.auto_info(rec)
    assert info["engine"] == "love" and "key:space" in info["used"]
    assert C.assignment(rec).get("auto")                 # imported with its Auto mapping
    m = C.resolve(lib, rec)
    assert "key:space" in m.inputs["CROSS"] and m.inputs["START"] == "pad:start key:return"
    assert any("(jump)" in line for line in C.summary(lib, rec))
    assert "SQUARE" not in C.unused_inputs(m, rec) and "TRIANGLE" in C.unused_inputs(m, rec)


def test_love_gamepad_game_has_no_auto_and_dims_unused():
    main = 'function love.gamepadpressed(j, b) if b == "a" then jump() end end\n' \
           'function love.update() if j:isGamepadDown("dpleft") then l() end end\n'
    sc = D.scan_love([main])
    assert set(sc["pads"]) == {"a", "dpleft"} and not sc["keys"]


def test_tic80_scan():
    code = "function TIC()\n if btn(0) then y=y-1 end\n if btnp(4) then jump() end\n if btn(13) then x() end\n" \
           " if keyp(17) then q() end\n if key(48) then s() end\nend\n"
    sc = D.scan_tic(code)
    assert sc["btns"] == {"up", "a", "b"} and set(sc["keys"]) == {"q", "space"}
    assert D.scan_tic("if btn(i) then end")["btns"] == set(D.TIC_BTN)


def test_tic80_detect_puts_extra_keys_on_free_buttons(tmp_path):
    f = tmp_path / "game.lua"
    f.write_text("-- script: lua\nfunction TIC() if btn(0) or btn(4) then end if keyp(17) then end end\n")
    info = D.detect_tic80(f)
    assert "tic:up" in info["used"] and "key:q" in info["used"]
    assert info["inputs"] == {"L": "key:q"}


def test_pico8_buttons_used():
    assert D.scan_pico8("if btn(0) then end if btnp(5) then end") == {"left", "x"}
    assert D.scan_pico8("if btn(⬆️) or btnp(🅾️) then end") == {"up", "o"}
    assert D.scan_pico8("if btn() > 0 then end") == set(D._P8_IDS)


def test_ags_flags_keyboard_games(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "game.ags").write_bytes(b"\0" * 64 + b"on_key_press\0")
    assert D.detect_ags(plain)["inputs"] == {}
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "game.ags").write_bytes(b"\0IsKeyPressed\0")
    (kb / "GlobalScript.asc").write_bytes(b"if (keycode == eKeyI) show_inventory(); if (IsKeyPressed(eKeyUpArrow))")
    info = D.detect_ags(kb)
    assert info["inputs"]["UP"] == "key:up" and info["inputs"]["L"] == "key:i"


def test_itch_text_parsing_and_labels():
    text = ("Controls:\n- Arrow keys / WASD: move\n- Z = jump\nX - shoot\nPress C to dash\nJump: Space\n"
            "Left click to fire\nThis game = fun times for all")
    pairs = D.parse_controls_text(text)
    assert (["z"], "jump") in pairs and (["c"], "dash") in pairs and (["mouse:1"], "fire") in pairs
    assert not any(v == "fun times for all" for _, v in pairs)
    assert D.labels_from_text(text, "pico8") == {"p8:up": "move", "p8:down": "move", "p8:left": "move",
                                                 "p8:right": "move", "p8:o": "jump", "p8:x": "shoot"}
    love = D.labels_from_text(text, "love")
    assert love["key:z"] == "jump" and love["mouse:1"] == "fire" and love["key:space"] == "jump"


def test_itch_page_html_to_text():
    page = ('<html><div class="formatted_description user_formatted"><p>A game.</p><h2>Controls</h2>'
            '<ul><li>Z = jump</li><li>X &amp; C - shoot</li></ul><p>Arrows: move<br>Esc: pause</p></div>'
            '<div class="more_information_toggle">x</div></html>')
    text = itch.page_html_text(page)
    assert "Z = jump" in text.splitlines() and "X & C - shoot" in text and "Esc: pause" in text.splitlines()
    assert dict((tuple(k), v) for k, v in D.parse_controls_text(text))[("escape",)] == "pause"


def test_detect_keeps_page_labels_and_adds_labelled_keys(tmp_path, lib):
    rec = import_game(_love_game(tmp_path / "kg"), lib)
    D.detect_game(lib, lib.get(rec.id), "Controls:\nJ = punch\nZ = jump")
    info = C.auto_info(lib.get(rec.id))
    assert info["labels"]["key:j"] == "punch"
    assert any("key:j" in v for v in info["inputs"].values())     # a free button sends the page's key
    D.detect_game(lib, lib.get(rec.id))                                 # Detect again offline: labels kept
    assert C.auto_info(lib.get(rec.id))["labels"]["key:j"] == "punch"


# ---- preset model --------------------------------------------------------------------------------------------------
@pytest.fixture
def rm(tmp_path, lib):
    return import_game(make_game(tmp_path / "src" / "Tiny", title="Tiny Quest", full_package=True), lib)


def test_preset_duplicate_rename_edit_delete(lib, rm):
    assert C.auto_info(lib.get(rm.id))["used"]                           # EasyRPG: buttons used recorded
    p = C.duplicate_preset(lib, "easyrpg-default", "Mine")
    assert p.id == "user-mine" and C.find_preset(p.id, lib, "easyrpg").name == "Mine"
    with pytest.raises(Exception):
        C.update_user_preset(lib, C.find_preset("easyrpg-default"))     # built-ins are read-only
    p.set("CROSS", "rpg:shift")
    C.update_user_preset(lib, p)
    C.rename_user_preset(lib, p.id, "Renamed")
    q = C.find_preset(p.id, lib)
    assert q.name == "Renamed" and q.inputs["CROSS"] == "rpg:shift"
    C.set_assignment(lib, rm.id, p.id, {"L": "rpg:n7"})
    assert [r.title for r in C.games_with_controls(lib)] == [lib.get(rm.id).title]
    moved = C.delete_user_preset(lib, p.id)
    assert moved == [lib.get(rm.id).title] and C.find_preset(p.id, lib) is None
    m = C.resolve(lib, lib.get(rm.id))
    assert m.preset == "easyrpg-default" and m.inputs["CROSS"] == "rpg:shift" and m.inputs["L"] == "rpg:n7"


def test_love_auto_moves_the_pad_to_gamepad_2_when_player_1_reads_it(tmp_path):
    from pspurp.core import controls_detect as D
    g = tmp_path / "g"
    g.mkdir()
    (g / "main.lua").write_text("function love.draw() end\n")
    (g / "players.lua").write_text("return { {joystick = love.joystick.getJoysticks()[2]},\n"
                                   "  {joystick = love.joystick.getJoysticks()[1]} }\n")
    r = D.detect_love(g)
    assert r["inputs"]["CROSS"] == "pad2:a" and r["inputs"]["UP"] == "pad2:dpup"
    assert r["inputs"]["L"] == "pad:a" and r["inputs"]["R"] == "pad:b"
    assert any("gamepad 2" in n for n in r["notes"])
    (g / "more.lua").write_text('if j:isGamepadDown("leftshoulder") then end\n')   # shoulders in use: L / R stay pad 2's
    r = D.detect_love(g)
    assert r["inputs"]["L"] == "pad2:leftshoulder"
    (g / "players.lua").write_text("p1 = love.joystick.getJoysticks()[1]\np2 = love.joystick.getJoysticks()[2]\n")
    assert not any(v.startswith("pad2:") for v in D.detect_love(g)["inputs"].values())


def test_vocabulary_and_labels():
    for e in C.ENGINES:
        acts = C.actions_for(e)
        assert acts and len(acts) == len(set(acts))
        for p in C.all_presets(engine=e):
            for v in p.inputs.values():
                for a in C.value_actions(v):
                    assert a.lstrip("~") in acts or a.startswith("sys:"), (e, a)
    assert C.action_label("key:space") == "Space key" and C.action_label("~key:return") == "Enter key (held)"
    assert C.value_label("pad:a key:z", {"key:z": "jump"}) == "jump (Pad A · Z)"
    assert ("Select+R", "Virtual mouse on/off") in C.reserved_shortcuts("love")
    assert C.action_label("pad2:a") == "Gamepad 2 A" and C.action_label("axis2:leftx-", True) == "Axis2 leftx-"
    # EasyRPG actions by their names, not their ids ("Fast forward a")
    assert C.action_label("rpg:fast_forward_a") == "Fast forward" and C.action_label("rpg:settings_menu") == "Settings menu"
    assert C.action_label("rpg:cancel") == "Cancel / open menu" and C.action_label("rpg:cancel", True) == "Cancel"
    assert C.action_label("rpg:n1") == "Num 1" and C.action_label("rpg:page_up") == "Page up"
    assert all(C.action_label(a)[-2:] not in (" a", " b") for a in C.actions_for("easyrpg"))
    assert "pad2:dpup" in C.actions_for("love") and "pad2:a" not in C.actions_for("tic80")


# ---- the card: user presets edited on the PSP, keys seen while playing ---------------------------------------------
def _sync(lib, card, ids):
    res = sync.run_sync(sync.plan_sync(lib, card, PG, list(ids)))
    assert not res.failed, res.failed


def test_user_preset_edited_and_deleted_on_psp_round_trips(lib, card, rm):
    C.duplicate_preset(lib, "easyrpg-default", "Keep")
    C.duplicate_preset(lib, "easyrpg-default", "Gone")
    _sync(lib, card, [rm.id])
    pp = C.card_presets_path(card)
    text = pp.read_text().replace("name = Keep", "name = Keep (PSP)")
    text = text[:text.index("[user-gone]")]
    pp.write_text(text)
    later = time.time() + 60
    os.utime(pp, (later, later))
    got = C.import_from_card(lib, card).imported
    assert set(got) == {"user-keep", "user-gone"}
    assert C.find_preset("user-keep", lib).name == "Keep (PSP)" and C.find_preset("user-gone", lib) is None
    # the app's own later edit is not undone by an older card file
    C.write_to_card(lib, card)
    C.rename_user_preset(lib, "user-keep", "Desk")
    assert C.import_from_card(lib, card).imported == []
    assert C.find_preset("user-keep", lib).name == "Desk"


def test_keys_seen_while_playing(lib, card, rm, tmp_path):
    rec = import_game(_love_game(tmp_path / "kg"), lib)
    _sync(lib, card, [rec.id, rm.id])
    folder = sync.locate_game(lib, rec.id, card).path
    (folder / "controls-seen.txt").write_text("# PSPURP: keys the game polled that no PSP button sends\nj\nk\nspace\n")
    C.import_from_card(lib, card)
    r = lib.get(rec.id)
    assert C.auto_info(r)["seen"] == ["j", "k", "space"]
    assert C.seen_unmapped(C.resolve(lib, r), r) == ["key:j", "key:k"]     # space is already on Cross


# ---- the editor (offscreen) -----------------------------------------------------------------------------------------------
def test_editor_binds_and_saves(lib, rm, qtbot, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from pspurp.core import Settings
    from pspurp.ui import theme
    from pspurp.ui.context import AppContext
    from pspurp.ui.controls_editor import ControlsEditorDialog, PresetsPanel
    from PySide6.QtWidgets import QApplication
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(QApplication.instance(), dark=True)
    s = Settings()
    s.library_dir = str(lib.root)
    ctx = AppContext(s, lib)
    dlg = ControlsEditorDialog(ctx, game_id=rm.id)
    qtbot.addWidget(dlg)
    dlg.show()
    assert dlg.tree.topLevelItemCount() == len(C.INPUTS) + len(C.reserved_shortcuts("easyrpg"))
    assert dlg.drawing.hit(dlg.drawing.rect().center()) == ""
    dlg.bind("CROSS", "rpg:cancel rpg:shift")
    assert dlg.drawing.texts["CROSS"] == "Cancel · Shift"
    dlg.save()
    m = C.resolve(lib, lib.get(rm.id))
    assert m.preset == "easyrpg-default" and m.inputs["CROSS"] == "rpg:cancel rpg:shift"
    panel = PresetsPanel(ctx)
    qtbot.addWidget(panel)
    titles = [panel.tree.topLevelItem(i).text(0) for i in range(panel.tree.topLevelItemCount())]
    assert titles == ["Built-in (read-only)", "Your presets", "Per-game controls"]
    assert panel.tree.topLevelItem(2).childCount() == 1
    # under "Used by", a game row says what it uses, not a count
    assert panel.tree.topLevelItem(2).child(0).text(2).startswith("uses ")
    # a built-in preset opens read-only
    ro = ControlsEditorDialog(ctx, preset_id="love-gamepad")
    qtbot.addWidget(ro)
    assert ro.read_only and not ro.save_btn.isEnabled()


def test_editor_asks_before_dropping_unsaved_changes(lib, rm, qtbot, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from pspurp.core import Settings
    from pspurp.ui import controls_editor as CE
    from pspurp.ui.context import AppContext
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    s = Settings()
    s.library_dir = str(lib.root)
    ctx = AppContext(s, lib)
    asked, answer = [], [False]
    monkeypatch.setattr(CE, "confirm", lambda _p, title, *_a, **_k: (asked.append(title), answer[0])[1])
    before = C.resolve(lib, lib.get(rm.id))
    dlg = CE.ControlsEditorDialog(ctx, game_id=rm.id)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.reject()                                    # nothing changed: closes without asking
    assert not asked and not dlg.isVisible()
    dlg = CE.ControlsEditorDialog(ctx, game_id=rm.id)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.bind("CROSS", "rpg:shift")
    dlg.reject()                                    # Cancel / Esc: asks, "keep editing" keeps it open
    assert asked == ["Discard your changes?"] and dlg.isVisible()
    dlg.close()                                     # the window's close button asks too
    assert asked == ["Discard your changes?"] * 2 and dlg.isVisible()
    answer[0] = True
    dlg.reject()
    assert not dlg.isVisible()
    after = C.resolve(lib, lib.get(rm.id))
    assert (after.inputs if after else None) == (before.inputs if before else None)
    dlg = CE.ControlsEditorDialog(ctx, game_id=rm.id)  # saved: nothing left to ask about
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.bind("CROSS", "rpg:shift")
    dlg.save()
    asked.clear()
    dlg.reject()
    assert not asked and not dlg.isVisible()


def test_presets_panel_keeps_the_selection_when_the_library_changes(lib, rm, qtbot, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from pspurp.core import Settings
    from pspurp.ui.context import AppContext
    from pspurp.ui.controls_editor import PresetsPanel
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    s = Settings()
    s.library_dir = str(lib.root)
    ctx = AppContext(s, lib)
    p = C.duplicate_preset(lib, "easyrpg-default", "Mine", "easyrpg")
    panel = PresetsPanel(ctx)
    qtbot.addWidget(panel)
    mine = panel.tree.topLevelItem(1).child(0)
    panel.tree.setCurrentItem(mine)
    assert panel._current() == ("preset", p.id) and panel.delete_btn.isEnabled()
    from pspurp.ui import controls_editor as CE
    asked = []
    monkeypatch.setattr(CE, "confirm", lambda _p, title, text, *_a, **_k: (asked.append((title, text)), False)[1])
    panel._delete()                                # the question is the title, as in every other confirm
    assert asked == [("Delete “Mine”?", "Games that use it keep their buttons as their own per-game controls.")]
    ctx.library_changed.emit()                     # any game edit (a background job, a rename…)
    assert panel._current() == ("preset", p.id) and panel.delete_btn.isEnabled()
    C.delete_user_preset(lib, p.id)                # gone: nothing selected, nothing to act on
    ctx.library_changed.emit()
    assert panel._current() == ("", "") and not panel.delete_btn.isEnabled()


def test_damaged_card_presets_never_win(lib, card, rm):
    """HW 2026-12-09: the HOME menu wrote 2.8 MB of pixels as presets.cfg; the import must not drop user presets."""
    C.duplicate_preset(lib, "easyrpg-default", "Keep")
    _sync(lib, card, [rm.id])
    pp = C.card_presets_path(card)
    pp.write_bytes(b"\x1a\x1a\x2b\x00" * 4096)
    later = time.time() + 60
    os.utime(pp, (later, later))
    assert C.import_from_card(lib, card).imported == []
    assert C.find_preset("user-keep", lib) is not None
    C.write_to_card(lib, card)
    assert b"\0" not in pp.read_bytes() and "[user-keep]" in pp.read_text()


def test_editor_fits_a_small_screen(lib, rm, qtbot, tmp_path, monkeypatch):
    """The game controls editor opened at 1280x760: on a 1366x768 laptop its OK / Cancel row sat under the panel."""
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QScreen
    from pspurp.core import Settings
    from pspurp.ui import controls_editor as CE
    from pspurp.ui.context import AppContext
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 1366, 728))   # 768 minus a panel
    s = Settings()
    s.library_dir = str(lib.root)
    dlg = CE.ControlsEditorDialog(AppContext(s, lib), game_id=rm.id)
    qtbot.addWidget(dlg)
    assert dlg.width() == 1280 and dlg.height() <= 728 - 40
    dlg.show()
    qtbot.waitExposed(dlg)
    assert dlg.height() <= 728 - 40 and dlg.save_btn.isVisible()
    assert dlg.save_btn.mapTo(dlg, dlg.save_btn.rect().bottomLeft()).y() < dlg.height()
