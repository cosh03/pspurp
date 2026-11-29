"""Regression tests for the final-review fixes (interrupted syncs, stranded saves, odd names, library moves)."""
import json
import shutil
from pathlib import Path

import pytest

from conftest import make_game, needs_ffmpeg, write_wav
from pspurp.core import audio, card as cardmod, images, names, saves, sync
from pspurp.core.errors import Cancelled, PSPURPError
from pspurp.core.importer import import_game
from pspurp.core.jobs import CancelToken
from pspurp.core.library import Library
from pspurp.core.settings import Layout
from pspurp.core.sync import SyncState

PG, LA = Layout.PER_GAME, Layout.PSPURP


@pytest.fixture
def game(lib, tmp_path):
    return import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha Game", full_package=True), lib)


def _state(lib, card, gid, layout=PG):
    return sync.card_status(lib, card, layout).games[gid].state


def test_interrupted_update_never_keeps_a_stale_same_size_file(lib, card, game):
    sync.run_sync(sync.plan_sync(lib, card, PG, [game.id]))
    gd = lib.game_dir(game.id)
    # two changed files with the SAME size; cancel after the first one is copied
    for rel in ("Map0001.lmu", "RPG_RT.lmt"):
        data = bytearray((gd / rel).read_bytes())
        data[-1] ^= 0xFF
        (gd / rel).write_bytes(bytes(data))
    lib.refresh(game.id)
    plan = sync.plan_sync(lib, card, PG, [game.id])
    assert len(plan.actions[0].copy) == 2
    t = CancelToken()
    real = sync._copy_verified
    calls = []

    def copy_then_cancel(sf, dst, cancel, on_bytes):
        calls.append(dst.name)
        real(sf, dst, cancel, on_bytes)
        t.cancel()
    sync._copy_verified = copy_then_cancel
    try:
        assert sync.run_sync(plan, cancel=t).cancelled
    finally:
        sync._copy_verified = real
    assert _state(lib, card, game.id) == SyncState.OUTDATED
    plan2 = sync.plan_sync(lib, card, PG, [game.id])
    assert len(plan2.actions[0].copy) >= 1   # the file that wasn't copied is copied now
    sync.run_sync(plan2)
    assert _state(lib, card, game.id) == SyncState.SYNCED
    d = card / "PSP/GAME/AlphaGame"
    for rel in ("Map0001.lmu", "RPG_RT.lmt"):
        assert (d / rel).read_bytes() == (gd / rel).read_bytes()


@pytest.mark.parametrize("first,second", [(PG, LA), (LA, PG)])
def test_interrupted_layout_switch_does_not_strand_saves(lib, card, game, first, second):
    from pspurp.core import pspurp
    where = {PG: card / "PSP/GAME/AlphaGame", LA: card / "PSP/GAME/PSPURP/games" / pspurp.card_id(game.id)}
    old, new = where[first], where[second]
    sync.run_sync(sync.plan_sync(lib, card, first, [game.id]))
    (old / "Save01.lsd").write_bytes(b"progress")
    # stop the switch part-way through copying into the new folder
    plan = sync.plan_sync(lib, card, second, [game.id])
    t = CancelToken()
    sync.run_sync(plan, progress=lambda f, m: t.cancel() if f > 0.6 and m.startswith("Copying") else None, cancel=t)
    assert new.is_dir() and (old / "Save01.lsd").exists()
    # the same game now has two folders; it must show as needing a sync, and the sync must bring the save
    assert _state(lib, card, game.id, second) == SyncState.OUTDATED
    res = sync.run_sync(sync.plan_sync(lib, card, second, [game.id]))
    assert not res.failed
    assert (new / "Save01.lsd").read_bytes() == b"progress"
    assert not old.exists()
    assert _state(lib, card, game.id, second) == SyncState.SYNCED
    # back on one icon per game, the unused cover launcher is cleaned up too
    assert (card / "PSP/GAME/PSPURP").exists() == (second == LA)


def test_saves_use_the_live_folder_not_a_removed_leftover(lib, card, game):
    sync.run_sync(sync.plan_sync(lib, card, LA, [game.id]))
    from pspurp.core import pspurp
    live = card / "PSP/GAME/PSPURP/games" / pspurp.card_id(game.id)
    (live / "Save01.lsd").write_bytes(b"new")
    left = card / "PSP/GAME/AAAOld"   # sorts first
    left.mkdir()
    (left / "Save01.lsd").write_bytes(b"old")
    sync.write_manifest(left, {"app": "PSPURP", "kind": "game", "game_id": game.id, "title": "x",
                               "removed": True, "files": {}})
    b = saves.backup_saves(lib, game.id, card)
    assert (b.path / "Save01.lsd").read_bytes() == b"new"


def test_safe_file_part():
    sjis = "タイトル.png".encode("cp932").decode("utf-8", "surrogateescape")
    assert names.safe_file_part(sjis) == "タイトル.png"
    assert names.safe_file_part('what?.png') == "what_.png"
    assert names.safe_file_part("dots. ") == "dots"


def test_import_fixes_names_the_card_cant_store(lib, tmp_path):
    src = make_game(tmp_path / "s" / "G", title="Names", full_package=True)
    bad = "絵".encode("cp932").decode("utf-8", "surrogateescape")
    try:
        (src / "Picture").mkdir()
        (src / "Picture" / f"{bad}.png").write_bytes((src / "CharSet" / "Own.png").read_bytes())
        (src / "Picture" / "a?b.png").write_bytes(b"x")
    except (OSError, UnicodeEncodeError):
        pytest.skip("file system can't hold these names")
    rec = import_game(src, lib)
    got = sorted(p.name for p in (lib.game_dir(rec.id) / "Picture").iterdir())
    assert got == ["a_b.png", "絵.png"]
    json.dumps(lib.file_index(rec.id), ensure_ascii=False).encode("utf-8")


@needs_ffmpeg
def test_uppercase_wav_converted_in_place(tmp_path):
    gd = tmp_path / "g"
    (gd / "Music").mkdir(parents=True)
    write_wav(gd / "Music" / "Theme.WAV", 44100, seconds=0.3)
    res = audio.convert_game_audio(gd)
    assert res.converted == ["Music/Theme.WAV"]
    assert [p.name for p in (gd / "Music").iterdir()] == ["Theme.WAV"]
    assert audio.wav_info(gd / "Music" / "Theme.WAV").rate == audio.TARGET_RATE


def test_damaged_xyz_is_a_plain_error(tmp_path):
    p = tmp_path / "t.xyz"
    p.write_bytes(b"XYZ1\x10\x00\x10\x00garbage")
    with pytest.raises(ValueError):
        images.load_image(p)


def test_damaged_title_screen_does_not_break_import(lib, tmp_path):
    src = make_game(tmp_path / "s" / "G", title="Broken Title", full_package=True, title_ext=".xyz")
    (src / "Title" / "TitleScr.xyz").write_bytes(b"XYZ1\x10\x00\x10\x00garbage")
    rec = import_game(src, lib)
    assert lib.icon0_path(rec.id).exists()


def test_library_move_keeps_other_files(lib, game, tmp_path):
    mine = lib.root / "my notes.txt"
    mine.write_text("keep me")
    new = lib.move_to(tmp_path / "Moved")
    assert game.id in new
    # the user's own file was moved along (it was inside the library) and nothing else is left behind
    assert (tmp_path / "Moved" / "my notes.txt").read_text() == "keep me"
    assert not any(p.is_file() for p in lib.root.rglob("*")) if lib.root.exists() else True


def test_library_on_missing_drive_is_a_plain_error(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(PSPURPError):
        Library(blocker / "Library")


def test_looks_like_memory_stick(tmp_path, card):
    ok, why = cardmod.looks_like_memory_stick(tmp_path)
    assert not ok and "PSP folder" in why
    ok, why = cardmod.looks_like_memory_stick(card)      # has PSP/, but just a folder on the disk
    assert not ok and "top folder" in why


def test_stale_import_leftovers_are_cleared(tmp_path):
    import os
    import time
    from pspurp.core.library import Library
    root = tmp_path / "lib"
    old = root / "tmp" / "import-old" / "x"
    old.mkdir(parents=True)
    (old / "f.bin").write_bytes(b"1")
    fresh = root / "tmp" / "import-new"
    fresh.mkdir(parents=True)
    past = time.time() - 24 * 3600
    os.utime(root / "tmp" / "import-old", (past, past))
    Library(root)
    assert not (root / "tmp" / "import-old").exists()
    assert fresh.exists()
