"""Shadow placeholders (markers of files still on the PSP, core/shadow.py) never come into the library as game files:
the importer refuses them for every engine, the callers fetch them first, and "Fix all games" repairs a library
that took them in before (the game becomes "not on this PC")."""
import os
import zipfile
from pathlib import Path

import pytest

from pspurp.core import cardfs, fix_all_rtp, import_game, importer, storage, sync, sync_core
from pspurp.core.errors import PlaceholderError, PSPURPError
from pspurp.core.settings import Layout
from pspurp.core.shadow import find_placeholders, placeholder_info, write_placeholder
from pspurp.core.twoway import Selection

from conftest import make_game
from test_twoway import world  # noqa: F401 - fixture

BIG = 2 << 20          # bigger than shadow.REAL_MAX: always a placeholder in the shadow
MOVIE = "Movie/Intro.dat"


def _marker(p: Path, rel: str = "PSP/GAME/X/f", size: int = BIG) -> Path:
    write_placeholder(p, rel, size, "")
    return p


def _no_entries(lib) -> bool:
    games_root = lib.root / "games"
    return not lib.games() and (not games_root.exists() or not any(games_root.iterdir()))


def test_find_placeholders_file_folder_and_limit(tmp_path):
    d = tmp_path / "g"
    _marker(d / "a.bin")
    _marker(d / "sub" / "b.bin")
    (d / "real.bin").write_bytes(os.urandom(4096))
    (d / "tiny").write_bytes(b"x")
    assert sorted(p.name for p in find_placeholders(d)) == ["a.bin", "b.bin"]
    assert len(find_placeholders(d, limit=1)) == 1
    assert find_placeholders(d / "a.bin") == [d / "a.bin"] and find_placeholders(d / "real.bin") == []
    assert find_placeholders(tmp_path / "missing") == []


def test_import_refuses_a_game_folder_with_placeholders(lib, tmp_path):
    src = make_game(tmp_path / "src" / "Off")
    _marker(src / "Music" / "Theme2.wav")
    with pytest.raises(PlaceholderError) as e:
        import_game(src, lib)
    assert "copied from the PSP" in str(e.value) and "Music/Theme2.wav" in str(e.value)
    assert _no_entries(lib)


def test_import_refuses_a_placeholder_rom_any_engine(lib, tmp_path):
    rom = _marker(tmp_path / "src" / "Quest.gba")
    with pytest.raises(PlaceholderError):
        import_game(rom, lib)
    assert _no_entries(lib)


def test_import_refuses_placeholders_packed_in_an_archive(lib, tmp_path):
    src = make_game(tmp_path / "src" / "Off")
    _marker(src / MOVIE)
    z = tmp_path / "Off.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for p in src.rglob("*"):
            if p.is_file():
                zf.write(p, Path("Off") / p.relative_to(src))
    with pytest.raises(PlaceholderError):
        import_game(z, lib)
    assert _no_entries(lib)


def _shadow_with_big_stranger(lib, card, world):
    data = os.urandom(BIG)
    (world["sd"] / MOVIE).parent.mkdir(parents=True, exist_ok=True)
    (world["sd"] / MOVIE).write_bytes(data)
    fs = cardfs.MountedCardFS(card)
    sh = sync_core.shadow_for(lib, "t")
    sh.verify(fs)
    cg = next(c for c in sync.scan_all_games(sh.card_root) if c.path.name == "Stranger")
    assert placeholder_info(cg.path / MOVIE) is not None
    return fs, sh, cg, data


def test_import_from_shadow_card_needs_the_files_fetched_first(lib, card, world):
    fs, sh, cg, data = _shadow_with_big_stranger(lib, card, world)
    n = len(lib.games())
    with pytest.raises(PlaceholderError):
        importer.import_from_card(cg, lib)
    assert len(lib.games()) == n
    res = sh.realize_game(fs, cg)
    assert res.ok and f"PSP/GAME/Stranger/{MOVIE}" in res.done
    rec = importer.import_from_card(cg, lib)
    assert (lib.game_dir(rec.id) / MOVIE).read_bytes() == data
    assert not find_placeholders(lib.game_dir(rec.id))


def test_two_way_sync_imports_psp_only_game_with_real_files(lib, card, world):
    data = os.urandom(BIG)
    (world["sd"] / MOVIE).parent.mkdir(parents=True, exist_ok=True)
    (world["sd"] / MOVIE).write_bytes(data)
    fs = cardfs.MountedCardFS(card)
    sh = sync_core.shadow_for(lib, "t")
    sh.verify(fs)
    p = sync_core.plan(lib, sh, Layout.PER_GAME, free=fs.free_bytes(), total=fs.free_bytes(), home_menu=None)
    out = sync_core.run(lib, sh, fs, p, Selection.proposed(p), layout=Layout.PER_GAME, home_menu=None)
    assert not out.failed, out.failed
    rec = next(r for r in lib.games() if r.title == "Stranger")
    assert (lib.game_dir(rec.id) / MOVIE).read_bytes() == data


def test_fix_all_games_marks_placeholder_games_not_on_pc(lib, tmp_path):
    good = import_game(make_game(tmp_path / "s" / "Good", title="Good"), lib)
    bad = import_game(make_game(tmp_path / "s" / "Off", title="Off"), lib)
    # a library from before the guard: files that are markers, an audio failure from ffmpeg on them, a backup save
    _marker(lib.game_dir(bad.id) / MOVIE)
    _marker(lib.game_dir(bad.id) / "Music" / "Theme2.wav")
    bad.audio_failed = {"Music/Theme2.wav": "ffmpeg failed"}
    sd = lib.saves_dir(bad.id) / "20261206-193600"
    sd.mkdir(parents=True)
    (sd / "Save01.lsd").write_bytes(b"keep")
    lib.save()
    assert {Path(p).name for p in storage.placeholder_files(lib, bad.id)} == {"Intro.dat", "Theme2.wav"}
    res = fix_all_rtp(lib)
    assert res.not_on_pc == ["Off"] and "Off" not in res.failed
    rec = lib.get(bad.id)
    assert storage.state_of(rec) == storage.NONE and not lib.game_dir(bad.id).exists()
    assert rec.audio_failed == {} and (sd / "Save01.lsd").read_bytes() == b"keep"
    # the real files are kept aside (nothing but the markers is deleted)
    kept = list((lib.entry_dir(bad.id) / storage.KEPT_INCOMPLETE).glob("*/game"))
    assert len(kept) == 1 and (kept[0] / "RPG_RT.ldb").is_file() and (kept[0] / "Sound" / "Beep.wav").is_file()
    assert not find_placeholders(kept[0])
    assert storage.state_of(lib.get(good.id)) == storage.FULL and lib.game_dir(good.id).is_dir()
    # persisted, and a second run has nothing to repair
    from pspurp.core.library import Library
    assert storage.state_of(Library(lib.root).get(bad.id)) == storage.NONE
    assert fix_all_rtp(lib).not_on_pc == []


def test_repaired_game_copies_back_from_psp_and_drops_the_kept_files(lib, card, world):
    a = world["a"]
    _marker(lib.game_dir(a.id) / MOVIE)
    assert fix_all_rtp(lib).not_on_pc == ["Alpha Game"]
    assert (lib.entry_dir(a.id) / storage.KEPT_INCOMPLETE).is_dir()
    assert storage.restore_from_card(lib, a.id, card) == storage.FULL
    assert (lib.game_dir(a.id) / "RPG_RT.ldb").is_file() and not find_placeholders(lib.game_dir(a.id))
    assert not (lib.entry_dir(a.id) / storage.KEPT_INCOMPLETE).exists()


def test_restore_from_card_refuses_placeholders(lib, card, world):
    a = world["a"]
    storage.free_up(lib, a.id, storage.NONE)
    rel = next(p for p in world["ad"].rglob("*") if p.is_file() and p.suffix.lower() == ".lmu")
    _marker(rel, size=4096)
    with pytest.raises(PSPURPError, match="copied from the PSP"):
        storage.restore_from_card(lib, a.id, card)
    assert storage.state_of(lib.get(a.id)) == storage.NONE and not (lib.entry_dir(a.id) / "game.restore").exists()
