"""EasyRPG's global buttons (config.ini [Input]) as the Controls presets' EasyRPG default: the old Settings
"RPG Maker buttons" card is folded into the presets (UI review B-S2)."""
import os

import pytest

from conftest import make_game
from pspurp.core import controls as C, engine_config as E, import_game


@pytest.fixture
def rm(tmp_path, lib):
    return import_game(make_game(tmp_path / "src" / "Tiny", title="Tiny Quest", full_package=True), lib)


def _card_buttons(card):
    return C._norm_bindings(E.EngineConfig.load(card).bindings_for(C._rpg_actions()))


def _set_card_buttons(card, **actions):
    cfg = E.EngineConfig.load(card)
    for a, b in actions.items():
        cfg.set_buttons(a, [b] if b else [])
    cfg.save(card)


def test_builtin_default_is_the_engines_own_buttons():
    m = C.find_preset("easyrpg-default", None, "easyrpg")
    assert C._norm_bindings(C.easyrpg_bindings(m)) == C._norm_bindings(E.DEFAULT_BINDINGS)
    # and back: the factory buttons as a preset press the same actions
    back = C.easyrpg_preset_from_bindings(E.DEFAULT_BINDINGS, "x")
    assert back.inputs["CROSS"] == "rpg:decision" and back.inputs["SELECT"] == "none"
    assert C._norm_bindings(C.easyrpg_bindings(back)) == C._norm_bindings(E.DEFAULT_BINDINGS)


def test_untouched_card_and_library_write_nothing(lib, card, rm):
    _set_card_buttons(card)                                  # the engine's own config.ini, factory buttons
    before = E.config_path(card).read_bytes()
    res = C.write_to_card(lib, card)
    assert C.engine_default(lib, "easyrpg") == "easyrpg-default"
    assert E.config_path(card).read_bytes() == before and not C._defaults_file(lib).exists()
    assert not any("EasyRPG" in w for w in res.written)


def test_buttons_saved_on_the_stick_become_the_default_and_keep_working(lib, card, rm):
    # what the old Settings card (or EasyRPG's own menu) saved: Confirm and Cancel swapped, Show FPS on Select
    _set_card_buttons(card, DECISION="Circle", CANCEL="Cross")
    cfg = E.EngineConfig.load(card)
    cfg.set_keys("TOGGLE_FPS", ["JOY_BACK"])
    cfg.save(card)
    res = C.write_to_card(lib, card)
    pid = C.engine_default(lib, "easyrpg")
    assert pid.startswith(C.USER_PREFIX) and pid in res.imported
    m = C.find_preset(pid, lib, "easyrpg")
    assert m.name == C.TAKEN_IN_NAME
    assert m.inputs["CROSS"] == "rpg:cancel" and m.inputs["CIRCLE"] == "rpg:decision"
    assert m.inputs["SELECT"] == "rpg:toggle_fps"
    after = _card_buttons(card)
    assert after["DECISION"] == ["JOY_B"] and after["CANCEL"] == ["JOY_A"] and after["TOGGLE_FPS"] == ["JOY_BACK"]
    # the next sync changes nothing and takes nothing in again
    again = C.write_to_card(lib, card)
    assert again.imported == [] and not any("EasyRPG" in w for w in again.written)
    assert len([p for p in C.user_presets(lib) if p.engine == "easyrpg"]) == 1


def test_same_buttons_as_a_preset_pick_that_preset(lib, card, rm):
    p = C.duplicate_preset(lib, "easyrpg-default", "Swap")
    p.set("CROSS", "rpg:cancel")
    p.set("CIRCLE", "rpg:decision")
    C.update_user_preset(lib, p)
    _set_card_buttons(card, DECISION="Circle", CANCEL="Cross")
    assert C.take_in_easyrpg_buttons(lib, card) == p.id
    assert C.engine_default(lib, "easyrpg") == p.id and len(C.user_presets(lib)) == 1


def test_picked_default_is_written_to_both_config_files(lib, card, rm):
    pl = card / "PSP" / "GAME" / "PSPURP" / "players" / "easyrpg"
    pl.mkdir(parents=True)
    cfg = E.EngineConfig("[Video]\nFullscreen=1\n\n[Input]\nTOGGLE_FPS=JOY_BACK\n")
    cfg.save(card)                                           # both copies, an extra action on Select
    p = C.duplicate_preset(lib, "easyrpg-default", "Mine")
    p.set("SQUARE", "rpg:n3")
    p.set("TRIANGLE", "rpg:shift rpg:n4")
    C.update_user_preset(lib, p)
    C._save_default_state(lib, "easyrpg", {"written": [C._bindings_sha(cfg.bindings_for(C._rpg_actions()))]})
    C.set_engine_default(lib, "easyrpg", p.id)
    res = C.write_to_card(lib, card)
    assert res.imported == []
    for f in (E.config_path(card), pl / "config.ini"):
        b = C._norm_bindings(E.EngineConfig(f.read_text()).bindings_for(C._rpg_actions()))
        assert b["N3"] == ["JOY_X"] and b["N4"] == ["JOY_Y"] and b["SHIFT"] == ["JOY_Y"]
        assert "FAST_FORWARD_A" not in b and "TOGGLE_FPS" not in b      # no button now: written empty
        assert "Fullscreen=1" in f.read_text()                            # the rest of the file stays
    assert {E.config_path(card).relative_to(card).as_posix(),
            (pl / "config.ini").relative_to(card).as_posix()} <= set(res.written)
    # changed in EasyRPG's settings on the PSP afterwards: comes back as a preset of yours, not overwritten
    _set_card_buttons(card, DECISION="Square")
    res = C.write_to_card(lib, card)
    new = C.engine_default(lib, "easyrpg")
    assert new != p.id and new in res.imported and _card_buttons(card)["DECISION"] == ["JOY_X"]


def test_deleting_the_default_falls_back_to_the_builtin(lib, rm):
    p = C.duplicate_preset(lib, "easyrpg-default", "Mine")
    C.set_engine_default(lib, "easyrpg", p.id)
    assert C.engine_default(lib, "easyrpg") == p.id
    C.delete_user_preset(lib, p.id)
    assert C.engine_default(lib, "easyrpg") == "easyrpg-default"
    with pytest.raises(Exception):
        C.set_engine_default(lib, "love", "love-gamepad")       # only EasyRPG has a global default
    with pytest.raises(Exception):
        C.set_engine_default(lib, "easyrpg", "love-gamepad")    # another player's preset
    assert C.engine_default(lib, "love") == "love-gamepad"


def test_no_easyrpg_on_the_card_writes_nothing(lib, tmp_path, rm):
    card = tmp_path / "bare"
    (card / "PSP" / "GAME").mkdir(parents=True)
    p = C.duplicate_preset(lib, "easyrpg-default", "Mine")
    C.set_engine_default(lib, "easyrpg", p.id)
    assert C.write_easyrpg_default(lib, card) == []
    assert not E.config_path(card).exists()


def test_presets_panel_picks_the_default_and_takes_in_the_stick(lib, card, rm, qtbot, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from types import SimpleNamespace
    from pspurp.core import Settings
    from pspurp.ui.context import AppContext
    from pspurp.ui.controls_editor import PresetsPanel
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    s = Settings()
    s.library_dir = str(lib.root)
    ctx = AppContext(s, lib)
    mine = C.duplicate_preset(lib, "easyrpg-default", "Mine", "easyrpg")
    panel = PresetsPanel(ctx)
    qtbot.addWidget(panel)
    cb = panel.easyrpg_default
    assert cb.currentData() == "easyrpg-default" and not panel.default_box.isHidden()
    ids = [cb.itemData(i) for i in range(cb.count())]
    assert ids == [p.id for p in C.all_presets(lib, "easyrpg")] and mine.id in ids
    cb.setCurrentIndex(cb.findData(mine.id))
    cb.activated.emit(cb.currentIndex())
    assert C.engine_default(lib, "easyrpg") == mine.id
    row = panel.tree.topLevelItem(1).child(0)
    assert row.text(0) == "Mine" and row.text(2) == "RPG Maker default"
    panel.engine.setCurrentIndex(panel.engine.findData("love"))     # another player: the row hides
    assert panel.default_box.isHidden()
    # a stick with its own RPG Maker buttons connects: they become the default, named after the stick
    _set_card_buttons(card, DECISION="Triangle")
    ctx.card = SimpleNamespace(root=card, label="MyStick")
    ctx.card_changed.emit(ctx.card)
    got = C.find_preset(C.engine_default(lib, "easyrpg"), lib, "easyrpg")
    assert got.name == "RPG Maker buttons (MyStick)" and "rpg:decision" in got.inputs["TRIANGLE"].split()
    panel.engine.setCurrentIndex(0)
    assert panel.easyrpg_default.currentData() == got.id
    # the game's editor starts from that default for a game without controls of its own
    from pspurp.ui.controls_editor import ControlsEditorDialog
    dlg = ControlsEditorDialog(ctx, game_id=rm.id)
    qtbot.addWidget(dlg)
    assert "rpg:decision" in dlg.m.inputs["TRIANGLE"].split() and "RPG Maker buttons (MyStick)" in dlg.preset_combo.itemText(0)
