from pathlib import Path

from pspurp.core.settings import Layout
from pspurp.core.sync import (LayoutSource, detect_card_layout, read_card_layout_choice, resolve_card_layout,
                                  write_card_layout_choice)


def _game(d: Path) -> None:
    d.mkdir(parents=True)
    (d / "RPG_RT.ldb").write_bytes(b"\x0bLcfDataBase" + d.name.encode())
    (d / "RPG_RT.lmt").write_bytes(b"\x0aLcfMapTree")


def test_empty_stick_uses_default(tmp_path):
    (tmp_path / "PSP" / "GAME").mkdir(parents=True)
    assert resolve_card_layout(tmp_path, Layout.PSPURP) == (Layout.PSPURP, LayoutSource.DEFAULT)
    assert detect_card_layout(tmp_path) is None


def test_hand_copied_per_game_detected(tmp_path):
    _game(tmp_path / "PSP" / "GAME" / "YumeNikki")
    _game(tmp_path / "PSP" / "GAME" / "Ebb")
    assert resolve_card_layout(tmp_path, Layout.PSPURP) == (Layout.PER_GAME, LayoutSource.DETECTED)


def test_choice_is_stored_on_the_stick_and_wins(tmp_path):
    _game(tmp_path / "PSP" / "GAME" / "YumeNikki")
    write_card_layout_choice(tmp_path, Layout.PSPURP)
    assert (tmp_path / "PSP" / "PSPURP.JSON").is_file()
    assert read_card_layout_choice(tmp_path) == Layout.PSPURP
    assert resolve_card_layout(tmp_path, Layout.PER_GAME) == (Layout.PSPURP, LayoutSource.CHOSEN)


def test_hand_copied_godot_folder_is_a_godot_game(tmp_path):
    """A Godot game folder copied by hand (PSP/GAME/<Folder>: EBOOT + rt.pak + psp_assets.pak + godot.json)."""
    import json
    from pspurp.core import systems
    d = tmp_path / "PSP" / "GAME" / "MyGodot"
    d.mkdir(parents=True)
    (d / "psp_assets.pak").write_bytes(b"LPAK")
    (d / "godot.json").write_text(json.dumps({"format": 1, "abi": 1, "title": "My Godot Game"}))
    (d / "rt.pak").write_bytes(b"LPAK")
    info = systems.detect_card_folder(d, tmp_path)
    assert info is not None and (info.system, info.title, info.rom) == ("godot", "My Godot Game", "psp_assets.pak")
    assert info.size_bytes == 4 + len((d / "godot.json").read_bytes())      # rt.pak is the player's, not the game's
