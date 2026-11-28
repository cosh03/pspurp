from pathlib import Path

from rpg_pocket.core.settings import Layout
from rpg_pocket.core.sync import (LayoutSource, detect_card_layout, read_card_layout_choice, resolve_card_layout,
                                  write_card_layout_choice)


def _game(d: Path) -> None:
    d.mkdir(parents=True)
    (d / "RPG_RT.ldb").write_bytes(b"\x0bLcfDataBase" + d.name.encode())
    (d / "RPG_RT.lmt").write_bytes(b"\x0aLcfMapTree")


def test_empty_stick_uses_default(tmp_path):
    (tmp_path / "PSP" / "GAME").mkdir(parents=True)
    assert resolve_card_layout(tmp_path, Layout.LAUNCHER) == (Layout.LAUNCHER, LayoutSource.DEFAULT)
    assert detect_card_layout(tmp_path) is None


def test_hand_copied_per_game_detected(tmp_path):
    _game(tmp_path / "PSP" / "GAME" / "YumeNikki")
    _game(tmp_path / "PSP" / "GAME" / "Ebb")
    assert resolve_card_layout(tmp_path, Layout.LAUNCHER) == (Layout.PER_GAME, LayoutSource.DETECTED)


def test_launcher_detected(tmp_path):
    _game(tmp_path / "PSP" / "GAME" / "RPGPocket" / "Yume Nikki")
    _game(tmp_path / "PSP" / "GAME" / "RPGPocket" / "Ebb")
    _game(tmp_path / "PSP" / "GAME" / "Solo")
    assert detect_card_layout(tmp_path) == Layout.LAUNCHER


def test_choice_is_stored_on_the_stick_and_wins(tmp_path):
    _game(tmp_path / "PSP" / "GAME" / "YumeNikki")
    write_card_layout_choice(tmp_path, Layout.LAUNCHER)
    assert (tmp_path / "PSP" / "RPGPOCKET.JSON").is_file()
    assert read_card_layout_choice(tmp_path) == Layout.LAUNCHER
    assert resolve_card_layout(tmp_path, Layout.PER_GAME) == (Layout.LAUNCHER, LayoutSource.CHOSEN)
