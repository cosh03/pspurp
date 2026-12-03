"""Controls: the action-centric "Game controls" view (itch labels + detected + seen in play, each with the PSP
buttons sending it), binding from it, the details summary line and the card's controls-game.txt."""
import os

import pytest

from pspurp.core import controls as C, controls_detect as D, import_game, sync
from pspurp.core.settings import Layout


class R:
    def __init__(self, system, auto):
        self.system, self.controls_auto, self.controls = system, auto, {}


def test_rows_group_itch_labels_and_directions():
    page = D.labels_from_text("Controls:\nArrow keys - move\nZ / Space = jump\nPress X to shoot\n", "love")
    rec = R("love", {"used": ["key:left", "key:right", "key:up", "key:down", "key:space", "key:escape"],
                     "seen": ["j"], "page_labels": page, "labels": page})
    m = C.Mapping(engine="love", inputs={"UP": "pad:dpup key:up", "DOWN": "key:down", "LEFT": "key:left",
                                         "RIGHT": "key:right", "CROSS": "key:space", "SELECT": "key:escape",
                                         "TRIANGLE": "pad:y"})
    rows = C.game_controls(None, rec, m)
    by = {r.verb or r.name: r for r in rows}
    move = by["move"]
    assert move.name == "Arrow keys" and move.directional and move.actions[0] == "key:up"
    assert move.sources == [C.SRC_ITCH, C.SRC_DETECTED]
    assert C.buttons_text(move.buttons).startswith("D-pad") and move.status == "ok"
    jump = by["jump"]
    assert jump.name == "Z / Space" and jump.status == "ok"          # Space is on a button: one alternative is enough
    assert by["shoot"].status == "none" and by["shoot"].sources == [C.SRC_ITCH]
    assert by["J key"].sources == [C.SRC_SEEN] and by["J key"].status == "none"
    assert "Esc key" in by
    # binding from the view
    C.bind_game_control(m, by["shoot"], "SQUARE")
    assert m.inputs["SQUARE"] == "key:x"
    C.bind_game_control(m, by["J key"], "TRIANGLE", keep=True)
    assert m.inputs["TRIANGLE"].split()[-1] == "key:j" and len(m.inputs["TRIANGLE"].split()) > 1
    rows = C.game_controls(None, rec, m)
    assert not [r for r in rows if r.status != "ok"]
    C.bind_game_control(m, rows[0], "")                               # stop sending the arrows
    assert all("key:up" not in v for v in m.inputs.values())
    assert C.game_controls(None, rec, m)[0].status == "none"
    C.bind_game_control(m, C.game_controls(None, rec, m)[0], "DPAD")
    assert m.inputs["UP"] == "key:up" and m.inputs["RIGHT"] == "key:right"


def test_tic80_label_keys_collapse_to_buttons_and_partial_directions():
    page = D.labels_from_text("Up = play card\nDown = pause menu\n", "tic80")
    rec = R("tic80", {"used": ["tic:up", "tic:down", "tic:left"], "page_labels": page, "labels": page})
    m = C.find_preset("tic80-default", engine="tic80")
    rows = C.game_controls(None, rec, m)
    assert [r.actions for r in rows] == [["tic:up"], ["tic:down"], ["tic:left"]]   # no extra key:up rows
    rec2 = R("tic80", {"used": ["tic:up", "tic:down", "tic:left", "tic:right"]})
    m.inputs["LEFT"] = "none"
    (row,) = C.game_controls(None, rec2, m)
    assert row.name == "D-pad" and row.status == "partial" and (row.need, row.have) == (4, 3)


def test_details_line_and_card_file(lib, card, tmp_path):
    from test_controls_stage2 import _love_game
    rec = import_game(_love_game(tmp_path / "kg"), lib)
    D.detect_game(lib, lib.get(rec.id), "Controls:\nQ = quit menu\n")
    r = lib.get(rec.id)
    r.controls_auto = {**C.auto_info(r), "seen": ["k"]}
    lib.save()
    line = C.game_controls_line(lib, lib.get(rec.id))
    assert line.startswith("1 game control not mapped") or "not mapped" in line
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id]))
    assert not res.failed
    folder = sync.locate_game(lib, rec.id, card).path
    lines = (folder / C.GAME_FILE).read_text().splitlines()
    assert lines[0].startswith("#")
    rows = [ln.split("\t") for ln in lines[1:]]
    assert all(len(x) == 4 and x[0] and x[1] for x in rows) and len(rows) <= C.GAME_ROWS_MAX
    assert ["key:k", "p", "K key", ""] in rows
    assert all(x.isascii() for x in lines)


def test_editor_game_panel_binds(lib, qtbot, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from pspurp.core import Settings
    from pspurp.ui import theme
    from pspurp.ui.context import AppContext
    from pspurp.ui.controls_editor import BindGameControlDialog, ControlsEditorDialog
    from PySide6.QtWidgets import QApplication
    from test_controls_stage2 import _love_game
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    theme.apply(QApplication.instance(), dark=True)
    rec = import_game(_love_game(tmp_path / "kg"), lib)
    r = lib.get(rec.id)
    r.controls_auto = {**C.auto_info(r), "seen": ["k"]}
    lib.save()
    s = Settings()
    s.library_dir = str(lib.root)
    ctx = AppContext(s, lib)
    dlg = ControlsEditorDialog(ctx, game_id=rec.id)
    qtbot.addWidget(dlg)
    gp = dlg.game_panel
    rows = gp.rows
    k = next(r for r in rows if r.actions == ["key:k"])
    i = rows.index(k)
    assert gp.tree.topLevelItem(i).text(1) == "⚠ not mapped" and "seen in play" in gp.tree.topLevelItem(i).text(2)
    assert "no PSP button" in gp.summary.text()
    dlg.bind_game_control(k, "L")
    assert dlg.m.inputs["L"] == "key:k"
    i = next(j for j, r in enumerate(gp.rows) if r.actions == ["key:k"])
    assert gp.tree.topLevelItem(i).text(1) == "L"
    bd = BindGameControlDialog("love", gp.rows[i], dlg.m, {})
    qtbot.addWidget(bd)
    assert bd.list.currentItem().data(0x0100) == "L"
