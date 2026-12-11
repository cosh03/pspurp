"""Controls stage 3 (HOME-menu editor): the files the app writes for the menu, and what the menu writes coming back
at two-way sync (a "Save as new preset" made on the PSP, a controls.cfg edited in-game)."""
import os
import time

from test_controls import _sync, gba, rm  # noqa: F401  (fixtures)
from test_controls_stage2 import _love_game
from pspurp.core import controls as C, import_game, sync


def test_actions_files_are_ascii_and_cover_the_vocabulary(lib, card, rm):
    _sync(lib, card, [rm.id])
    d = C.card_presets_path(card).parent
    for eng in C.ENGINES:
        text = (d / f"actions-{eng}.txt").read_text(encoding="ascii")
        rows = [ln.split("\t") for ln in text.splitlines() if ln and not ln.startswith("#")]
        assert [r[0] for r in rows] == C.actions_for(eng) and all(len(r) == 2 and r[1] for r in rows)
    love = (d / "actions-love.txt").read_text()
    assert "pad:dpup\tGamepad D Up\n" in love and "key:space\tSpace key\n" in love
    assert "pad2:a\tGamepad 2 A\n" in love


def test_auto_and_rmp_list_files(lib, card, rm, gba, tmp_path):
    rec = import_game(_love_game(tmp_path / "kg"), lib)
    _sync(lib, card, [rec.id, gba.id, rm.id])
    love = sync.locate_game(lib, rec.id, card).path
    auto = C.parse_controls((love / C.AUTO_FILE).read_text())
    assert "key:space" in auto.inputs["CROSS"] and auto.preset
    assert not (sync.locate_game(lib, rm.id, card).path / C.AUTO_FILE).exists()      # nothing detected
    g = sync.locate_game(lib, gba.id, card).path
    assert (g / C.RMP_LIST_FILE).read_text() == "PSP/RETROARCH/CONFIG/gpSP/goodboy-demo-en.rmp\n"


def test_psp_saved_preset_and_edit_come_back(lib, card, rm):
    _sync(lib, card, [rm.id])
    pp = C.card_presets_path(card)
    m = C.find_preset("easyrpg-default", lib)
    sec = "\n[user-psp-1]\nengine = easyrpg\nname = My preset 1\n" + "".join(
        f"{k} = {v}\n" for k, v in m.inputs.items()).replace("CROSS = rpg:decision", "CROSS = rpg:cancel")
    pp.write_text(pp.read_text() + sec)
    cfg = sync.locate_game(lib, rm.id, card).path / "controls.cfg"
    cfg.write_text("version = 1\nengine = easyrpg\npreset = user-psp-1\nname = My preset 1\nCROSS = rpg:cancel\n")
    later = time.time() + 60
    os.utime(pp, (later, later))
    os.utime(cfg, (later, later))
    C.import_from_card(lib, card)
    p = C.find_preset("user-psp-1", lib)
    assert p is not None and p.name == "My preset 1" and p.inputs["CROSS"] == "rpg:cancel"
    assert any(x.id == "user-psp-1" for x in C.user_presets(lib))        # listed on the app's presets page
    assert C.resolve(lib, lib.get(rm.id)).inputs["CROSS"] == "rpg:cancel"
