"""Godot games: controls engine "godot" (act:<action>, godot-default = the importer's psp_map), the per-game Godot
options dialog and the "Might not work" badge."""
import json
import os

import pytest

from pspurp.core import controls as C
from pspurp.core import controls_detect as D
from pspurp.core import godot_convert as GC
from pspurp.core.library import GameRecord

ACTIONS = ["ui_accept", "jump", "move left", "move_right", "shoot,alt", "100%", "x" * 40]
PSP_MAP = {"cross": ["jump", "ui_accept"], "left": ["move left"], "right": ["move_right"], "square": ["shoot,alt"],
           "bogus": ["jump"], "start": []}


def godot_game(lib, gid="gd", verdict="ok", actions=ACTIONS, psp_map=PSP_MAP, budget=GC.DEFAULT_BUDGET):
    rec = GameRecord(id=gid, title="Legend of Lumina", system="godot", folder=gid.upper(), launcher_folder=gid,
                     kind="Godot")
    d = lib.game_dir(gid)
    d.mkdir(parents=True)
    info = {"format": 1, "title": "Legend of Lumina", "godot": 4, "engine": "4.3.0", "verdict": verdict,
            "missing": ["Tween.parallel", "node:SubViewport"] if verdict == "warn" else [], "budget_mb": budget,
            "options": {"budget_mb": budget}, "scale_mode": "pixel", "screen_fit": "integer", "tex_filter": "nearest",
            "viewport": [320, 180], "controls": {"actions": actions, "psp_map": psp_map}}
    (d / GC.INFO_FILE).write_text(json.dumps(info))
    (d / GC.PAK).write_bytes(b"LPAK" + b"\0" * 64)
    lib.add_record(rec)
    lib.refresh(gid)
    return lib.get(gid)


# ---- act:<action> --------------------------------------------------------------------------------------------
def test_act_encoding_round_trips_and_respects_the_psp_limits():
    assert C.act_action("jump") == "act:jump"
    assert C.act_action("move left") == "act:move%20left"
    assert C.act_action("shoot,alt") == "act:shoot%2Calt" and C.act_action("100%") == "act:100%25"
    assert C.act_action("a#b;c") == "act:a%23b%3Bc"          # never read as a comment
    assert C.act_action("sauté") == "act:saut%C3%A9"
    for n in ("move left", "shoot,alt", "100%", "sauté", "a#b;c", "x" * 39):
        a = C.act_action(n)
        assert a and C.act_name(a) == n and C.act_name("~" + a) == n
        assert len(a.partition(":")[2]) <= C.ACT_ARG_MAX
        assert C.value_actions(f"key:z {a} pad:a") == ["key:z", a, "pad:a"]   # one token in a value
    assert C.act_action("x" * 40) == "" and C.act_action("é" * 14) == ""     # too long for the PSP's 40-byte arg
    assert C.act_action("") == "" and C.act_name("key:a") == ""
    assert C.action_label("act:move%20left", short=True) == "move left"
    assert C.action_label("act:jump") == "jump"
    assert C.value_fits("act:" + "a" * 91) and not C.value_fits("act:" + "a" * 92)


def test_parse_keeps_encoded_actions_mixed_with_other_kinds():
    m = C.parse_controls("engine = godot\npreset = godot-default\nCROSS = act:move%20left key:space # c\n"
                         "CIRCLE = none\n")
    assert m.inputs == {"CROSS": "act:move%20left key:space", "CIRCLE": "none"}
    assert C.parse_controls(C.serialize_controls(m)) == m


# ---- the engine and its default preset --------------------------------------------------------------------------
def test_godot_default_preset_is_empty_and_goes_to_the_card(lib):
    assert "godot" in C.ENGINES and C.DEFAULT_PRESET["godot"] == "godot-default"
    p = C.find_preset("godot-default", engine="godot")
    assert p is not None and p.inputs == {} and p.name and C.is_builtin("godot-default")
    assert "[godot-default]" in C.card_presets_text(lib) and "engine = godot" in C.card_presets_text(lib)
    # godot-default comes from the launcher's canonical presets.cfg copy (no app-side definition)
    assert "[godot-default]" in C.builtin_presets_file().read_text(encoding="utf-8")
    acts = C.actions_for("godot")
    assert "key:space" in acts and "pad:a" in acts and "mouse:1" in acts
    assert not any(a.startswith(("act:", "p8:", "rpg:")) for a in acts)
    assert C.engine_for_system("godot") == "godot"


def test_game_actions_and_default_map_come_from_godot_json(lib):
    rec = godot_game(lib)
    assert C.godot_actions(lib, rec) == ["act:ui_accept", "act:jump", "act:move%20left", "act:move_right",
                                         "act:shoot%2Calt", "act:100%25"]          # 40-char name left out
    assert C.godot_default(lib, rec) == {"CROSS": "act:jump act:ui_accept", "LEFT": "act:move%20left",
                                         "RIGHT": "act:move_right", "SQUARE": "act:shoot%2Calt"}
    other = GameRecord(id="lv", title="L", system="love", folder="LV", launcher_folder="lv")
    assert C.godot_actions(lib, other) == [] and C.shown_mapping(lib, other, C.Mapping()) == C.Mapping()


def test_no_assignment_writes_no_file_and_overrides_only_the_changed_buttons(lib):
    rec = godot_game(lib)
    assert C.controls_text(lib, rec) is None
    C.set_assignment(lib, rec.id, "godot-default", {"CIRCLE": "act:jump key:x"})
    rec = lib.get(rec.id)
    text = C.controls_text(lib, rec)
    m = C.parse_controls(text)
    assert m.engine == "godot" and m.preset == "godot-default" and m.inputs == {"CIRCLE": "act:jump key:x"}
    shown = C.shown_mapping(lib, rec, C.resolve(lib, rec))
    assert shown.inputs["CROSS"] == "act:jump act:ui_accept" and shown.inputs["CIRCLE"] == "act:jump key:x"
    assert "CROSS" not in C.resolve(lib, rec).inputs                   # the game's own map stays the game's


def test_bind_game_control_on_the_shown_map_writes_only_what_changes(lib):
    rec = godot_game(lib)
    m = C.Mapping(engine="godot", preset="godot-default")
    shown = C.shown_mapping(lib, rec, m)
    C.bind_game_control(m, C.GameControl(actions=["act:jump"]), "TRIANGLE", base=shown)
    assert m.inputs == {"TRIANGLE": "act:jump"}
    C.bind_game_control(m, C.GameControl(actions=["act:move%20left"]), "", base=C.shown_mapping(lib, rec, m))
    assert m.inputs == {"TRIANGLE": "act:jump", "LEFT": "none"}           # taken off the game's own LEFT


def test_detection_lists_the_game_actions_and_follows_a_reconvert(lib):
    rec = godot_game(lib)
    assert D.ensure_detected(lib, rec)
    rec = lib.get(rec.id)
    assert C.used_actions(rec)[:2] == ["act:ui_accept", "act:jump"]
    assert C.auto_mapping(lib, rec) is None                              # the default already is the game's own
    assert not D.ensure_detected(lib, rec)
    p = lib.game_dir(rec.id) / GC.INFO_FILE
    info = json.loads(p.read_text())
    info["controls"]["actions"] = ["fire"]
    p.write_text(json.dumps(info, indent=1))
    assert D.ensure_detected(lib, rec)                                   # godot.json changed: scanned again
    assert C.used_actions(lib.get(rec.id)) == ["act:fire"]
    rows = C.game_controls(lib, lib.get(rec.id), C.Mapping(engine="godot"))
    assert [r.actions for r in rows] == [["act:fire"]]


def test_mouse_menus_get_stick_mouse_and_cross_click_on_import(lib):
    rec = godot_game(lib)
    p = lib.game_dir(rec.id) / GC.INFO_FILE
    info = json.loads(p.read_text())
    info["controls"]["mouse_ui"] = {"mouse": True, "clicks": 11, "buttons": 11, "focus": False,
                                    "why": ["click signal wired in a scene (11)"]}
    p.write_text(json.dumps(info))
    D.detect_at_import(lib, lib.get(rec.id))
    rec = lib.get(rec.id)
    assert C.assignment(rec).get("auto") and C.assignment(rec)["preset"] == "godot-default"
    m = C.resolve(lib, rec)
    assert m.stick == "mouse" and m.inputs == {"CROSS": "mouse:1 act:jump act:ui_accept"}
    text = C.controls_text(lib, rec)
    assert "stick = mouse" in text and "CROSS = mouse:1 act:jump act:ui_accept" in text
    assert C.used_actions(rec)[0] == "mouse:1"
    assert any("mouse" in n for n in C.auto_info(rec)["notes"])
    # reconverted and the menus no longer need the mouse: the Auto assignment goes, the game's own map is back
    info["controls"]["mouse_ui"] = {"mouse": False, "why": []}
    info["title"] = "Legend of Lumina 2"
    p.write_text(json.dumps(info, indent=1))
    assert D.ensure_detected(lib, rec)
    assert C.assignment(lib.get(rec.id)) == {} and C.controls_text(lib, lib.get(rec.id)) is None


def test_mouse_menus_leave_the_owners_own_controls_alone(lib):
    rec = godot_game(lib)
    C.set_assignment(lib, rec.id, "godot-default", {"CIRCLE": "act:jump"})
    p = lib.game_dir(rec.id) / GC.INFO_FILE
    info = json.loads(p.read_text())
    info["controls"]["mouse_ui"] = {"mouse": True}
    p.write_text(json.dumps(info))
    D.detect_at_import(lib, lib.get(rec.id))
    m = C.resolve(lib, lib.get(rec.id))
    assert m.stick != "mouse" and m.inputs == {"CIRCLE": "act:jump"}
    assert C.auto_mapping(lib, lib.get(rec.id)).stick == "mouse"     # offered as Auto in the editor


def test_mouse_menus_of_an_older_conversion_come_from_the_kept_source(lib):
    rec = godot_game(lib, psp_map={})                                 # no Cross in the game's own map
    src = GC.source_dir(lib.game_dir(rec.id))
    (src / "ui").mkdir(parents=True)
    (src / "project.godot").write_text("config_version=5\n")
    (src / "ui" / "menu.tscn").write_text('[node name="Play" type="TextureButton" parent="."]\n'
                                          '[connection signal="pressed" from="Play" to="." method="_p"]\n')
    assert D.godot_mouse_ui(lib, rec)["mouse"]
    D.detect_at_import(lib, rec)
    m = C.resolve(lib, lib.get(rec.id))
    assert m.stick == "mouse" and m.inputs == {"CROSS": "mouse:1"}
    (src / "ui" / "menu.gd").write_text("func _ready():\n\t$Play.grab_focus()\n")
    assert D.godot_mouse_ui(lib, rec)["mouse"] is False                # keyboard focus: the buttons work


def test_card_gets_the_games_own_map_for_the_psp_editors(lib, tmp_path):
    from types import SimpleNamespace
    rec = godot_game(lib)
    text = C.base_file_text(lib, rec)
    m = C.parse_controls(text)
    assert m.engine == "godot" and m.inputs == C.godot_default(lib, rec) and text.isascii()
    assert "the game's own map" in text.splitlines()[0]
    root = tmp_path / "card"
    folder = root / "PSP" / "GAME" / "PSPURP" / "games" / rec.id
    folder.mkdir(parents=True)
    res = C.CardResult()
    C._write_menu_files(root, lib, rec, SimpleNamespace(path=folder), res)
    assert (folder / C.BASE_FILE).read_text() == text and any(p.endswith(C.BASE_FILE) for p in res.written)
    # a reconversion whose map is empty: the file goes
    p = lib.game_dir(rec.id) / GC.INFO_FILE
    info = json.loads(p.read_text())
    info["controls"]["psp_map"] = {}
    p.write_text(json.dumps(info))
    assert C.base_file_text(lib, rec) == ""
    res = C.CardResult()
    C._write_menu_files(root, lib, rec, SimpleNamespace(path=folder), res)
    assert not (folder / C.BASE_FILE).exists() and res.removed
    other = GameRecord(id="lv", title="L", system="love", folder="LV", launcher_folder="lv")
    assert C.base_file_text(lib, other) == ""


# ---- UI ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch, lib):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from pspurp.core import Settings
    from pspurp.ui.context import AppContext
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    s = Settings()
    s.library_dir = str(lib.root)
    s.check_updates = False
    s.game_updates = False
    return AppContext(s, lib)


def test_editor_shows_the_game_actions_and_its_own_map(ctx, qtbot):
    from pspurp.ui import controls_editor as CE
    rec = godot_game(ctx.library)
    dlg = CE.ControlsEditorDialog(ctx, game_id=rec.id)
    qtbot.addWidget(dlg)
    assert "Godot" in CE.ENGINE_NAMES.values() and dlg.engine == "godot"
    assert dlg.m.inputs == {} and dlg.preset_combo.currentData() == ""
    rows = {dlg.tree.topLevelItem(i).data(0, 256): dlg.tree.topLevelItem(i) for i in range(len(C.INPUTS))}
    assert rows["CROSS"].text(2) == "jump, ui_accept  (the game's own)"
    assert rows["TRIANGLE"].text(2) == "Nothing"
    picker = CE.ActionPicker(dlg.engine, "CIRCLE", "", dlg.labels, [], dlg, used=C.used_actions(dlg.rec))
    qtbot.addWidget(picker)
    data = [picker.list.item(i).data(256) for i in range(picker.list.count())]
    assert data[:6] == C.godot_actions(ctx.library, rec) and "key:space" in data and "pad:a" in data
    dlg.bind("CIRCLE", "act:jump")
    assert dlg.choice == "godot-default" and dlg.m.inputs == {"CIRCLE": "act:jump"}
    dlg._save()
    m = C.parse_controls(C.controls_text(ctx.library, ctx.library.get(rec.id)))
    assert m.inputs == {"CIRCLE": "act:jump"} and m.preset == "godot-default"


def test_picker_refuses_a_value_too_long_for_the_psp(ctx, qtbot):
    from PySide6.QtCore import Qt
    from pspurp.ui.controls_editor import ActionPicker
    long = [C.act_action(c * 30) for c in "abcd"]
    dlg = ActionPicker("godot", "CROSS", " ".join(long[:2]), {}, [], used=long)
    qtbot.addWidget(dlg)
    items = {dlg.list.item(i).data(256): dlg.list.item(i) for i in range(dlg.list.count())}
    items[long[2]].setCheckState(Qt.CheckState.Checked)
    assert dlg.value() == " ".join(long[:2]) and not dlg.full.isHidden()
    assert items[long[2]].checkState() == Qt.CheckState.Unchecked


def test_options_dialog_saves_ini_and_queues_a_budget_reconvert(ctx, qtbot, monkeypatch):
    from pspurp.ui.godot_options import GodotOptionsDialog
    rec = godot_game(ctx.library)
    gdir = ctx.library.game_dir(rec.id)
    queued = []
    monkeypatch.setattr(ctx.rebuilds, "enqueue", lambda ids: queued.append(list(ids)))
    changed = []
    ctx.library_changed.connect(lambda: changed.append(1))
    dlg = GodotOptionsDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    assert dlg.scale.currentData() == "" and dlg.scale.itemText(0) == "Game's own (Pixel art)"
    assert dlg.budget.currentData() == 15 and "this build" in dlg.budget.currentText() and dlg.note.isHidden()
    dlg.save()                                                     # nothing changed: nothing written or queued
    assert dlg.saved == (False, False) and not (gdir / GC.OPTIONS_INI).exists() and not queued
    assert not (GC.pc_dir(gdir) / GC.OPTIONS_FILE).exists()
    dlg = GodotOptionsDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    hash0 = ctx.library.get(rec.id).content_hash
    dlg.fit.setCurrentIndex(dlg.fit.findData("crop"))
    dlg.filter.setCurrentIndex(dlg.filter.findData("linear"))
    dlg.save()
    assert dlg.saved == (True, False) and not queued and changed
    assert GC.read_ini(gdir / GC.OPTIONS_INI) == {"screen_fit": "crop", "filter": "linear"}
    assert ctx.library.get(rec.id).content_hash != hash0           # the next sync sends gdrt.ini
    dlg = GodotOptionsDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    assert dlg.fit.currentData() == "crop"
    dlg.budget.setCurrentIndex(dlg.budget.findData(18))
    assert not dlg.note.isHidden() and "18 MB" in dlg.note.label.text()
    dlg.save()
    assert dlg.saved == (False, True) and queued == [[rec.id]] and GC.read_options(gdir)["budget_mb"] == 18
    dlg = GodotOptionsDialog(ctx, rec.id)                          # back to the build's budget: nothing to redo
    qtbot.addWidget(dlg)
    assert dlg.budget.currentData() == 18
    dlg.budget.setCurrentIndex(dlg.budget.findData(15))
    dlg.fit.setCurrentIndex(0)
    dlg.filter.setCurrentIndex(0)
    dlg.save()
    assert dlg.saved == (True, False) and queued == [[rec.id]] and not (gdir / GC.OPTIONS_INI).exists()


def test_options_dialog_on_a_build_at_an_older_default(ctx, qtbot, monkeypatch):
    """Built at 18 (the converter's default) without a pick: the dialog shows the budget it moves to (15, the next
    sync converts it again); Save keeps it unpinned, a hand pick of 18 pins it and nothing is redone."""
    from pspurp.ui.godot_options import GodotOptionsDialog
    rec = godot_game(ctx.library, budget=18)
    gdir = ctx.library.game_dir(rec.id)
    queued = []
    monkeypatch.setattr(ctx.rebuilds, "enqueue", lambda ids: queued.append(list(ids)))
    assert GC.budget_pending(gdir) and GC.build_state(gdir) == GC.OUTDATED
    dlg = GodotOptionsDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    assert dlg.budget.currentData() == GC.DEFAULT_BUDGET == 15 and "this build" not in dlg.budget.currentText()
    assert "this build" in dlg.budget.itemText(dlg.budget.findData(18)) and not dlg.note.isHidden()
    dlg.save()
    assert not (GC.pc_dir(gdir) / GC.OPTIONS_FILE).exists() and GC.budget_pending(gdir)
    assert dlg.saved == (False, True) and queued == [[rec.id]]       # it moves to 15: the rebuild starts now
    dlg = GodotOptionsDialog(ctx, rec.id)
    qtbot.addWidget(dlg)
    dlg.budget.setCurrentIndex(dlg.budget.findData(18))
    assert dlg.note.isHidden()
    dlg.save()
    assert dlg.saved == (False, False) and GC.read_options(gdir)["budget_mb"] == 18 and not GC.budget_pending(gdir)
    assert GC.build_state(gdir) == "" and queued == [[rec.id]]


def test_badges_on_the_game_page_and_card(ctx, qtbot, monkeypatch):
    from pspurp.ui import game_detail
    from pspurp.ui.library_page import status_text, system_chip
    ok = godot_game(ctx.library, "ok")
    warn = godot_game(ctx.library, "warn", verdict="warn")
    assert status_text(warn, False) == (GC.WARN_TITLE, "warn")
    assert status_text(ok, False) == ("Ready, with notes", "warn")
    assert system_chip(ok) == ("Godot (experimental)", "warn")
    dlg = game_detail.GameDetailDialog(ctx, warn.id)
    qtbot.addWidget(dlg)
    assert dlg.status_chip.text() == GC.WARN_TITLE and dlg.system_chip.text() == "Godot (experimental)"
    opened = []
    monkeypatch.setattr(game_detail, "run_modal", lambda d: opened.append(type(d).__name__) or 0)
    dlg.godot_btn.click()
    assert opened == ["GodotOptionsDialog"]
