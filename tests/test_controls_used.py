"""Controls: the game's used actions first in the pickers (desktop + card controls-used.txt), TIC-80 detection
(mouse, constant loops, comments, aliases) and TIC-80 controls-seen.txt lines (whole actions)."""
import os

import pytest

from pspurp.core import controls as C, controls_detect as D, import_game, sync
from pspurp.core.settings import Layout


def test_tic80_scan_constant_loops_consts_comments_aliases():
    assert D.scan_tic("for i=0,3 do if btn(i) then end end")["btns"] == {"up", "down", "left", "right"}
    assert D.scan_tic("BTN_JUMP = 4\nif btnp(BTN_JUMP) then end")["btns"] == {"a"}
    assert D.scan_tic("for i=1,2 do if btn(i-1) then end end")["btns"] == {"up", "down"}
    # a loop variable reassigned before the call, a parameter, a method call: unknown -> all / ignored
    assert D.scan_tic("for i=0,3 do end local i=f() if btn(i) then end")["btns"] == set(D.TIC_BTN)
    assert D.scan_tic("function f(b) return btn(b) end")["btns"] == set(D.TIC_BTN)
    assert D.scan_tic("if p:btn(9) or btn(5) then end")["btns"] == {"b"}
    # commented-out calls don't count; strings with -- stay strings
    assert D.scan_tic("-- if btn(4) then\n--[[ btn(5) ]] s='--' if btn(0) then end")["btns"] == {"up"}
    assert D.scan_tic("sysmouse = mouse\nlocal x, y = sysmouse()")["mouse"]
    assert not D.scan_tic("mouse = { x = 0 }\nif mouse.x then end")["mouse"]


def test_tic80_mouse_driven_game_gets_virtual_mouse(tmp_path):
    f = tmp_path / "game.lua"
    f.write_text("function TIC() local mx, my, l, m, r = mouse() if btnp(4) then end end\n")
    info = D.detect_tic80(f)
    assert info["stick"] == "mouse" and "mouse:1" in info["used"]
    assert info["inputs"]["CROSS"] == "tic:a key:z mouse:1" and info["inputs"]["CIRCLE"] == "mouse:2"
    # a game that reads the d-pad too keeps the stick on the d-pad
    f.write_text("function TIC() local mx = mouse() if btn(0) then end end\n")
    info = D.detect_tic80(f)
    assert "stick" not in info and "mouse:1" in info["used"] and not info["inputs"]
    # WASD beside btn(0..3) is the same movement: no free button for it
    f.write_text("function TIC() if btn(0) or key(23) then end if keyp(17) then end end\n")
    assert D.detect_tic80(f)["inputs"] == {"L": "key:q"}


def test_auto_mapping_with_only_a_stick_mode(lib):
    class R:
        system = "tic80"
        controls_auto = {"inputs": {}, "stick": "mouse", "base": "tic80-default"}
    m = C.auto_mapping(lib, R())
    assert m is not None and m.stick == "mouse"


def test_seen_lines_are_keys_or_whole_actions():
    class R:
        system = "tic80"
        controls_auto = {"used": ["tic:a"], "seen": ["j", "tic:a", "mouse:1", "key:w"]}
    assert C.seen_actions(R()) == ["key:j", "tic:a", "mouse:1", "key:w"]
    m = C.find_preset("tic80-default", engine="tic80")
    assert C.seen_unmapped(m, R()) == ["key:j", "mouse:1", "key:w"]          # tic:a is on Cross
    assert "mouse:1" in C.actions_for("tic80")


def test_used_file_on_the_card(lib, card, tmp_path):
    from test_controls_stage2 import _love_game
    rec = import_game(_love_game(tmp_path / "kg"), lib)
    D.detect_game(lib, lib.get(rec.id))
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id]))
    assert not res.failed
    folder = sync.locate_game(lib, rec.id, card).path
    lines = (folder / C.USED_FILE).read_text().splitlines()
    assert lines[0].startswith("#") and "key:space" in lines and "key:escape" in lines
    assert all(len(x) <= 24 for x in lines[1:]) and len(lines) - 1 <= C.USED_MAX
    # nothing detected: no file (and an old one goes)
    r = lib.get(rec.id)
    r.controls_auto = {**C.auto_info(r), "used": []}
    lib.save()
    C.write_to_card(lib, card)
    assert not (folder / C.USED_FILE).exists()


def test_picker_puts_used_after_current_and_seen(qtbot):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from pspurp.ui.controls_editor import ActionPicker
    dlg = ActionPicker("tic80", "CROSS", "tic:a", {}, ["key:j"], used=["tic:b", "mouse:1", "key:j"])
    qtbot.addWidget(dlg)
    rows = [dlg.list.item(i) for i in range(dlg.list.count())]
    acts = [r.data(Qt.ItemDataRole.UserRole) for r in rows]
    assert acts[:4] == ["tic:a", "key:j", "tic:b", "mouse:1"]
    assert rows[1].text().endswith("(the game asked for it while playing)")
    assert rows[2].text().endswith("(used by the game)") and rows[3].text().endswith("(used by the game)")
    assert len(acts) == len(set(acts))


def test_tic80_scan_edge_cases():
    import time
    assert not D.scan_tic("function mouse() return 1 end\nif btn(2) then end")["mouse"]
    assert D.scan_tic("var i=0;i--;if(btn(4)){}", lua=False)["btns"] == {"a"}
    assert D.lua_strip_comments("a='x--y' --c\nb=[[--]] --[==[ q ]==] z") == "a='x--y'  \nb=[[--]]   z"
    t = time.time()
    D.scan_tic("x=[[" * 20000)
    D.scan_tic(("for i=0,3 do end " * 3000) + ("btn(i) " * 3000))
    assert time.time() - t < 3
