"""GameMaker games: controls engine "gamemaker" (keys, mouse, gamepad), the player's own keys and the game's controls.txt as
what a button without a pick does."""
import pytest

from pspurp.core import controls as C
from pspurp.core import controls_detect as D
from pspurp.core import gamemaker_controls as GM
from pspurp.core.library import GameRecord, Library

TXT = """# made for this game
layout two
stick walk
for one
cross a
for two
cross pad_rt lock
for all
circle enter
square none
l move_up 112
r warp
start 7000
when objMenu
cross enter
stick arrows
always
select 186
triangle A
"""


@pytest.fixture
def lib(tmp_path):
    return Library(tmp_path / "library")


def game(lib, gid="gm", text=None):
    rec = GameRecord(id=gid, title="Some game", system="gamemaker", folder=gid.upper(), launcher_folder=gid, kind="GameMaker")
    d = lib.game_dir(gid)
    d.mkdir(parents=True)
    if text is not None:
        (d / "controls.txt").write_text(text)
    lib.add_record(rec)
    return lib.get(gid)


def test_every_preset_action_is_one_the_editor_offers():
    offered = C.actions_for("gamemaker")
    assert len(offered) == len(set(offered)) and all(a.isascii() and "," not in a and " " not in a for a in offered)
    ids = []
    for p in C.builtin_presets():
        if p.engine == "gamemaker":
            ids.append(p.id)
            assert {a for v in p.inputs.values() for a in C.value_actions(v)} <= set(offered), p.id
    assert ids == ["gamemaker-default", "gamemaker-keyboard", "gamemaker-mouse", "gamemaker-gamepad"]
    assert C.find_preset("gamemaker-keyboard", engine="gamemaker").inputs.items() >= GM.PLAYER_KEYS.items()
    assert C.has_mouse_layer("gamemaker") and ("Select+R", "Virtual mouse on/off") in C.reserved_shortcuts("gamemaker")


def test_controls_txt_in_the_words_of_controls_cfg():
    keys, stick = GM.read_controls_txt(TXT)
    assert keys == {"CROSS": "axis:triggerright gm:lock", "CIRCLE": "key:return", "SQUARE": "none", "L": "axis:lefty- key:f1",
                    "SELECT": "key:semicolon", "TRIANGLE": "key:a"}          # not "r warp", not the "when" block
    assert stick == "dpad"
    assert GM.action_of("255") == "key:255" and GM.action_of("9") == "key:9" and GM.action_of("256") == GM.action_of("é") == ""


def test_a_button_left_empty_shows_the_games_own(lib):
    plain, made = game(lib), game(lib, "made", TXT)
    assert C.own_map(lib, plain) == (GM.PLAYER_KEYS, "dpad")
    C.set_assignment(lib, "made", "gamemaker-default", {"CIRCLE": "key:p"})
    rec = lib.get("made")
    assert C.parse_controls(C.controls_text(lib, rec)).inputs == {"CIRCLE": "key:p"}       # only the pick goes to the card
    shown = C.shown_mapping(lib, rec, C.resolve(lib, rec))
    assert shown.inputs["CIRCLE"] == "key:p" and shown.inputs["CROSS"] == "axis:triggerright gm:lock"
    assert shown.inputs["START"] == "key:return" and shown.stick == "dpad"
    assert shown.inputs["mouse.CROSS"] == "mouse:1"
    clicks = C.shown_mapping(lib, rec, C.Mapping(engine="gamemaker", inputs={"R": "mouse:1"}))
    assert not any(k.startswith("mouse.") for k in clicks.inputs)
    base = C.base_file_text(lib, rec)
    m = C.parse_controls(base)
    assert m.engine == "gamemaker" and base.isascii() and m.inputs == {**GM.PLAYER_KEYS, **GM.read_controls_txt(TXT)[0]}
    assert C.action_label("gm:lock_next") == "Lock on: next"


def test_words_of_the_game_page_find_their_button(lib):
    labels = D.labels_from_text("Shift = run\nZ = jump\nLeft click - shoot", "gamemaker")
    assert labels["key:shift"] == "run" and labels["key:z"] == "jump" and "key:lshift" not in labels
    rec = game(lib)
    rec.controls_auto = {"version": D.DETECT_VERSION, "used": [], "page_labels": {"key:shift": "run"}, "labels": {}}
    lib.save()
    assert not C.game_controls_unmapped(lib, lib.get("gm"))
