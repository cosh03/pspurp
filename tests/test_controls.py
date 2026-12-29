"""Per-game controls: presets.cfg / controls.cfg format, assignments, card sync, two-way import, RetroArch remaps."""
import os
import time
from pathlib import Path

import pytest

from conftest import PSP_EASYRPG, make_game
from pspurp.core import controls, import_game, sync, twoway
from pspurp.core.controls import INPUTS, Mapping
from pspurp.core.settings import Layout

PG = Layout.PER_GAME
CANONICAL = PSP_EASYRPG / "pspurp-launcher" / "src" / "controls" / "presets.cfg"


def _rom(title: bytes, at: int) -> bytes:
    rom = bytearray(b"\0" * 0x200)
    rom[at:at + len(title)] = title
    return bytes(rom)


@pytest.fixture
def rm(tmp_path, lib):
    return import_game(make_game(tmp_path / "src" / "Tiny", title="Tiny Quest", full_package=True), lib)


@pytest.fixture
def gba(tmp_path, lib):
    d = tmp_path / "roms"
    d.mkdir()
    (d / "goodboy-demo-en.gba").write_bytes(_rom(b"GOODBOY DEMO", 0xA0))
    rec = import_game(d / "goodboy-demo-en.gba", lib)
    assert rec.system == "gba"
    return rec


def _sync(lib, card, ids):
    res = sync.run_sync(sync.plan_sync(lib, card, PG, list(ids)))
    assert not res.failed, res.failed
    return res


def _cfg(lib, card, rec) -> Path:
    return sync.locate_game(lib, rec.id, card).path / "controls.cfg"


# ---- format ------------------------------------------------------------------
def test_library_copy_matches_canonical_presets():
    if not CANONICAL.is_file():
        pytest.skip("launcher workspace not here")
    assert controls.builtin_presets_file().read_bytes() == CANONICAL.read_bytes()


def test_builtins_map_all_inputs_and_engines():
    ps = controls.builtin_presets()
    assert {p.engine for p in ps} == set(controls.ENGINES)
    for p in ps:
        if p.id in ("godot-default", "gamemaker-default"):     # empty on purpose: the game's own map (own_map)
            assert p.inputs == {} and p.name
            continue
        assert all(p.inputs.get(i) for i in INPUTS), p.id
        assert p.name and p.stick in controls.STICK_MODES
    for eng, pid in controls.DEFAULT_PRESET.items():
        assert controls.find_preset(pid, engine=eng) is not None


def test_presets_round_trip():
    ps = controls.builtin_presets()
    again = controls.parse_presets(controls.serialize_presets(ps))
    assert again == ps


def test_controls_parse_rules_and_round_trip():
    text = ("# c\nVERSION = 1\nengine = love          # comment\npreset = love-keyboard\nname = LOVE keyboard\n"
            "stick = analog\nmouse = auto\nup = pad:dpup key:up key:w\nCROSS = pad:a key:space ~key:return\n"
            "SELECT = none\nMouse.cross = mouse:1\nchord.menu = SELECT+L ; later\nfuture = x\n")
    m = controls.parse_controls(text)
    assert m.engine == "love" and m.preset == "love-keyboard" and m.stick == "analog" and m.mouse == "auto"
    assert m.inputs == {"UP": "pad:dpup key:up key:w", "CROSS": "pad:a key:space ~key:return", "SELECT": "none",
                        "mouse.CROSS": "mouse:1"}
    assert m.extra == {"chord.menu": "SELECT+L", "future": "x"}
    assert controls.parse_controls(controls.serialize_controls(m)) == m


def test_engine_ids():
    assert [controls.engine_for_system(s) for s in ("love", "pico8", "tic80", "ags", "rpgmaker", "bitsy", "gba",
                                                     "gb", "gbc", "nes")] == \
        ["love", "pico8", "tic80", "ags", "easyrpg", "bitsy", "retro", "retro", "retro", "retro"]


# ---- assignments -----------------------------------------------------------
def test_assignment_to_file_content(lib, rm):
    assert controls.controls_text(lib, lib.get(rm.id)) is None
    controls.set_assignment(lib, rm.id, "easyrpg-default", {"cross": "rpg:cancel", "stick": "off"})
    m = controls.parse_controls(controls.controls_text(lib, lib.get(rm.id)))
    assert m.engine == "easyrpg" and m.preset == "easyrpg-default" and m.stick == "off"
    assert m.inputs["CROSS"] == "rpg:cancel" and m.inputs["CIRCLE"] == "rpg:cancel"
    assert all(i in m.inputs for i in INPUTS)
    with pytest.raises(Exception):
        controls.set_assignment(lib, rm.id, "love-gamepad")       # another engine's preset


def test_user_presets_are_engine_scoped(lib, rm):
    base = controls.find_preset("easyrpg-default", lib)
    base.name, base.id = "My RPG", ""
    up = controls.add_user_preset(lib, base)
    assert up.id == "user-my-rpg" and controls.find_preset(up.id, lib, "easyrpg") is not None
    assert controls.find_preset(up.id, lib, "love") is None
    controls.set_assignment(lib, rm.id, up.id)
    assert "[user-my-rpg]" in controls.card_presets_text(lib)


# ---- card sync ---------------------------------------------------------------
def test_sync_writes_and_removes_controls(lib, card, rm):
    _sync(lib, card, [rm.id])
    assert not _cfg(lib, card, rm).exists()                       # no assignment: no file
    presets = controls.card_presets_path(card)
    assert presets.is_file() and presets.relative_to(card).as_posix() == "PSP/PSPURP/controls/presets.cfg"
    controls.set_assignment(lib, rm.id, "easyrpg-default", {"L": "rpg:n5"})
    res = controls.write_to_card(lib, card)
    f = _cfg(lib, card, rm)
    assert f.is_file() and "L = rpg:n5" in f.read_text()
    assert f.relative_to(card).as_posix() in res.written
    assert controls.write_to_card(lib, card).written == []         # unchanged: nothing rewritten
    controls.set_assignment(lib, rm.id, "")
    _sync(lib, card, [rm.id])
    assert not f.exists()


def test_removal_keeps_a_file_changed_on_the_psp(lib, card, rm):
    _sync(lib, card, [rm.id])
    controls.set_assignment(lib, rm.id, "easyrpg-default")
    controls.write_to_card(lib, card)
    controls.set_assignment(lib, rm.id, "")
    f = _cfg(lib, card, rm)
    f.write_text(f.read_text().replace("CROSS = rpg:decision", "CROSS = rpg:shift"))
    later = time.time() + 60
    os.utime(f, (later, later))
    res = controls.write_to_card(lib, card)
    assert f.is_file() and res.kept and not res.removed
    # two-way brings it into the library
    ci = controls.import_from_card(lib, card)
    rec = lib.get(rm.id)
    assert ci.imported == [rec.title]
    assert rec.controls["preset"] == "easyrpg-default" and rec.controls["overrides"] == {"CROSS": "rpg:shift"}


def test_two_way_imports_newer_card_file_and_user_presets(lib, card, rm):
    _sync(lib, card, [rm.id])
    controls.set_assignment(lib, rm.id, "easyrpg-default")
    controls.write_to_card(lib, card)
    f = _cfg(lib, card, rm)
    f.write_text("version = 1\nengine = easyrpg\npreset = user-psp\nSQUARE = rpg:n9\n")
    later = time.time() + 60
    os.utime(f, (later, later))
    pp = controls.card_presets_path(card)
    pp.write_text(pp.read_text() + "\n[user-psp]\nengine = easyrpg\nname = Made on PSP\nstick = dpad\n"
                  + "".join(f"{i} = rpg:decision\n" for i in INPUTS))
    plan = twoway.plan_two_way(lib, card, PG)
    res = twoway.run_two_way(plan, twoway.Selection.proposed(plan), lib=lib)
    assert not res.failed, res.failed
    assert controls.find_preset("user-psp", lib, "easyrpg").name == "Made on PSP"
    rec = lib.get(rm.id)
    assert rec.controls["preset"] == "user-psp" and rec.controls["overrides"] == {"SQUARE": "rpg:n9"}
    # the app then writes the full mapping back; nothing newer is left to import
    assert "SQUARE = rpg:n9" in f.read_text() and "UP = rpg:decision" in f.read_text()
    assert controls.import_from_card(lib, card).imported == []


def test_older_card_file_is_overwritten(lib, card, rm):
    _sync(lib, card, [rm.id])
    f = sync.locate_game(lib, rm.id, card).path / "controls.cfg"
    f.write_text("version = 1\nengine = easyrpg\nCROSS = rpg:n1\n")
    os.utime(f, (time.time() - 3600, time.time() - 3600))
    controls.set_assignment(lib, rm.id, "easyrpg-default")
    controls.write_to_card(lib, card)
    assert "CROSS = rpg:decision" in f.read_text()


# ---- RetroArch -------------------------------------------------------------
def test_rmp_from_retro_actions():
    m = controls.find_preset("retro-default")
    keys = controls.rmp_keys(m)
    from pspurp.core import runtimes
    for k, v in runtimes.RMP_KEYS.items():          # the default preset = the shipped core remap
        assert keys[k] == v
    assert keys["input_player1_btn_y"] == "1" and keys["input_player1_btn_x"] == "9"
    m.set("SELECT", "none")
    m.set("L", "retro:l2 retro:l")
    k2 = controls.rmp_keys(m)
    assert k2["input_player1_btn_select"] == "-1" and k2["input_player1_btn_l"] == "12"


def test_per_game_rmp_in_cfg_remap_dir(lib, card, gba, rm):
    """Hardware (RetroArch 1.21.0 on the PSP, 2026-12-02): "[Remaps]: Game-specific remap found at
    ms0:/PSP/RETROARCH/CONFIG/REMAPS/<core>/<rom>.rmp" — the folder retroarch.cfg names. "-1" there is unbound
    (configuration.c: -1 -> RARCH_UNMAPPED)."""
    _sync(lib, card, [gba.id, rm.id])
    from pspurp.core import runtimes
    cfg = runtimes.config_dir(card, create=True)
    (cfg / "retroarch.cfg").write_text('input_remapping_directory = "ms0:/PSP/RETROARCH/CONFIG/REMAPS"\n')
    controls.set_assignment(lib, gba.id, "retro-default", {"START": "none"})
    controls.write_to_card(lib, card)
    rmp = cfg / "CONFIG" / "REMAPS" / "gpSP" / "goodboy-demo-en.rmp"
    assert 'input_player1_btn_start = "-1"' in rmp.read_text()


def test_sync_writes_per_game_rmp(lib, card, gba, rm):
    _sync(lib, card, [gba.id, rm.id])
    rmp = card / "PSP" / "RETROARCH" / "CONFIG" / "gpSP" / "goodboy-demo-en.rmp"
    assert not rmp.exists()
    controls.set_assignment(lib, gba.id, "retro-default", {"CROSS": "retro:b", "CIRCLE": "retro:a"})
    controls.write_to_card(lib, card)
    text = rmp.read_text()
    assert 'input_player1_btn_b = "0"' in text and 'input_player1_btn_a = "8"' in text
    assert 'input_player1_analog_dpad_mode = "1"' in text
    controls.set_assignment(lib, gba.id, "")
    controls.write_to_card(lib, card)
    assert not rmp.exists()
