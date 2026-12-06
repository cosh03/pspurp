"""Hardening found in the 2026-12 desktop review: untrusted names/paths never escape their folder."""
from pathlib import Path

from pspurp.core import sync


def test_delete_managed_ignores_paths_outside_the_game_folder(tmp_path: Path) -> None:
    game = tmp_path / "GAME" / "x"
    game.mkdir(parents=True)
    (game / "a.bin").write_bytes(b"1")
    outside = tmp_path / "GAME" / "keep.txt"
    outside.write_text("keep")
    sync._delete_managed(game, ["../keep.txt", str(outside), "a.bin"])
    assert outside.exists()
    assert not (game / "a.bin").exists()


def test_rel_inside() -> None:
    assert sync._rel_inside("DATA/a.bin")
    assert not sync._rel_inside("../a")
    assert not sync._rel_inside("a/../../b")
    assert not sync._rel_inside("/etc/x")
    assert not sync._rel_inside("C:/x")
    assert not sync._rel_inside("")
