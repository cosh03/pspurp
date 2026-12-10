"""Per-game planning results kept between plans (core/gamecache.py): reused while nothing they come from changed,
worked out again after any change; placeholder hashes answered lazily (core/known_sha.py)."""
import gc
import os
import random

import pytest
from PIL import Image

from conftest import make_game
from pspurp.core import gamecache, known_sha, plancache, pspurp, sync
from pspurp.core.importer import import_game
from pspurp.core.library import file_sha256
from pspurp.core.settings import Layout
from pspurp.core.shadow import ShadowCard
from pspurp.core.sync import SyncState
from pspurp.core.systems import love as lovemod

PG, LA = Layout.PER_GAME, Layout.PSPURP


@pytest.fixture
def settled(monkeypatch):
    """Every file counts as settled: the tests' files are all brand new (younger than RACY_NS)."""
    monkeypatch.setattr(gamecache, "RACY_NS", -(1 << 62))


@pytest.fixture
def counted(monkeypatch):
    n = {"staged": 0, "cover": 0}
    real_staged, real_cover = sync._staged_files, pspurp._cover_path

    def staged(*a, **k):
        n["staged"] += 1
        return real_staged(*a, **k)

    def cover(*a, **k):
        n["cover"] += 1
        return real_cover(*a, **k)
    monkeypatch.setattr(sync, "_staged_files", staged)
    monkeypatch.setattr(pspurp, "_cover_path", cover)
    return n


@pytest.fixture
def game(lib, tmp_path):
    return import_game(make_game(tmp_path / "src" / "Alpha", title="Alpha Game", full_package=True), lib)


def _warm(lib, gid, layout=PG):
    """Work the game out until its result is kept (the first time writes its EBOOT / cover: kept next time)."""
    for _ in range(3):
        files = sync.staged_files(lib, gid, layout)
    return files


def test_staged_files_reused_until_an_input_changes(lib, game, app_home, settled, counted):
    first = _warm(lib, game.id)
    n = counted["staged"]
    assert sync.staged_files(lib, game.id, PG) == first and counted["staged"] == n      # reused
    got = sync.staged_files(lib, game.id, PG)
    got["x"] = None
    assert "x" not in sync.staged_files(lib, game.id, PG)        # callers get their own dict

    def recomputed(what) -> dict:
        before = counted["staged"]
        files = sync.staged_files(lib, game.id, PG)
        assert counted["staged"] == before + 1, what
        _warm(lib, game.id)
        return files

    # the library's copy edited by the app (it rewrites files.json): the new file list
    gd = lib.game_dir(game.id)
    (gd / "Map0001.lmu").write_bytes((gd / "Map0001.lmu").read_bytes() + b"\x00")
    lib.refresh(game.id)
    files = recomputed("files.json")
    assert files["Map0001.lmu"].sha == file_sha256(gd / "Map0001.lmu") != first["Map0001.lmu"].sha
    # a file added in a game folder, a card copy, an entry file
    (gd / "Title" / "extra.png").write_bytes(b"x")
    recomputed("file added in game/")
    (gd / "Title" / "extra.png").unlink()
    recomputed("file removed in game/")
    (lib.entry_dir(game.id) / "card").mkdir()
    recomputed("card folder made")
    (lib.entry_dir(game.id) / "card" / "a.bin").write_bytes(b"1")
    recomputed("card copy added")
    (lib.entry_dir(game.id) / "card" / "a.bin").write_bytes(b"22")
    recomputed("card copy rewritten in place")
    # the record (title: the EBOOT is branded with it) and the player EBOOT
    lib.set_title(game.id, "Alpha Two")
    files = recomputed("title")
    assert files["EBOOT.PBP"].sha != first["EBOOT.PBP"].sha
    eng = app_home / "engine" / "EBOOT.PBP"
    eng.write_bytes(eng.read_bytes() + b"\x00")
    files2 = recomputed("engine")
    assert files2["EBOOT.PBP"].sha != files["EBOOT.PBP"].sha
    # the layout is part of the key
    n = counted["staged"]
    sync.staged_files(lib, game.id, LA)
    assert counted["staged"] == n + 1
    # save backups and run logs are no input (once their folders are there: the entry's own times count)
    for d in ("saves", "runlogs"):
        (lib.entry_dir(game.id) / d).mkdir()
    _warm(lib, game.id)
    n = counted["staged"]
    for d in ("saves", "runlogs"):
        (lib.entry_dir(game.id) / d / "b1").mkdir()
        (lib.entry_dir(game.id) / d / "b1" / "Save01.lsd").write_bytes(b"s")
    sync.staged_files(lib, game.id, PG)
    assert counted["staged"] == n


def test_nothing_kept_while_files_are_fresh(lib, game, counted):
    """Changed within the last RACY_NS (a file system's time tick): could change again unseen, so not kept."""
    for i in range(3):
        sync.staged_files(lib, game.id, PG)
    assert counted["staged"] == 3


def test_a_result_whose_work_wrote_files_is_kept_the_next_time(lib, game, settled, counted):
    sync.staged_files(lib, game.id, PG)               # brands the EBOOT into the entry
    sync.staged_files(lib, game.id, PG)               # nothing written: kept
    sync.staged_files(lib, game.id, PG)
    assert counted["staged"] == 2


def test_in_a_planning_pass_the_entry_is_read_once_and_again_after_touched(lib, game, settled, counted):
    _warm(lib, game.id)
    n = counted["staged"]
    with plancache.planning_pass():
        sync.staged_files(lib, game.id, PG)
        sync.staged_files(lib, game.id, PG)
        assert counted["staged"] == n
        (lib.entry_dir(game.id) / "card").mkdir()
        (lib.entry_dir(game.id) / "card" / "copy.bin").write_bytes(b"1")
        gamecache.touched(lib, game.id)               # what prepare_card_copies says after its work
        sync.staged_files(lib, game.id, PG)
        assert counted["staged"] == n + 1


def _noise(path, w=288, h=160, seed=1):
    rnd = random.Random(seed)
    Image.frombytes("RGB", (w, h), bytes(rnd.randrange(256) for _ in range(w * h * 3))).save(path)


def test_cover_and_build_hash_follow_a_new_cover_picture(lib, game, settled, counted):
    rec = lib.get(game.id)
    for _ in range(3):
        h1 = sync.staged_build_hash(lib, rec, LA)
    c = counted["cover"]
    assert sync.staged_build_hash(lib, rec, LA) == h1 and counted["cover"] == c
    _noise(lib.entry_dir(game.id) / "cover.png")          # the owner picked a cover (wide, not flat)
    h2 = sync.staged_build_hash(lib, rec, LA)
    assert h2 != h1 and counted["cover"] == c + 1
    assert h2 == sync.game_build_hash(lib, rec, sync.staged_files(lib, game.id, LA), Layout.PSPURP)
    # a cover picture outside the library counts too
    out = lib.root.parent / "pics" / "wide.png"
    out.parent.mkdir()
    _noise(out, seed=2)
    (lib.entry_dir(game.id) / "cover.png").unlink()       # else the entry's own cover wins
    rec.icon_source = str(out)
    for _ in range(3):
        h3 = sync.staged_build_hash(lib, rec, LA)
    _noise(out, seed=3)
    assert sync.staged_build_hash(lib, rec, LA) != h3


def test_card_status_with_kept_results_still_sees_changes(lib, card, game, settled):
    sync.run_sync(sync.plan_sync(lib, card, PG, [game.id]))
    for _ in range(3):
        assert sync.card_status(lib, card, PG).games[game.id].state == SyncState.SYNCED
    gd = lib.game_dir(game.id)
    (gd / "Music" / "Theme.mid").unlink()
    lib.refresh(game.id)
    assert sync.card_status(lib, card, PG).games[game.id].state == SyncState.OUTDATED
    sync.run_sync(sync.plan_sync(lib, card, PG, [game.id]))
    assert sync.card_status(lib, card, PG).games[game.id].state == SyncState.SYNCED


def test_card_manifests_kept_between_plans_follow_rewrites_and_damage(lib, card, game, settled):
    sync.run_sync(sync.plan_sync(lib, card, PG, [game.id]))
    cg = sync.card_status(lib, card, PG).games[game.id].card_game
    m1 = sync.read_manifest(cg.path)
    assert sync.read_manifest(cg.path) is m1                       # kept: parsed once
    assert sync.damaged_files(cg) == [] and sync.damaged_files(cg) == []
    victim = next(r for r, v in m1["files"].items() if not sync.is_save(r) and v[0] > 0)
    (cg.path / victim).write_bytes(b"")                            # emptied by a file-system repair
    cg2 = sync.card_status(lib, card, PG).games[game.id].card_game
    assert cg2.manifest is m1 and sync.damaged_files(cg2) == [victim]
    sync.write_manifest(cg.path, dict(m1, title="Renamed", files={victim: [0, ""]}))
    m2 = sync.read_manifest(cg.path)
    assert m2 is not m1 and m2["title"] == "Renamed"
    cg3 = sync.card_status(lib, card, PG).games[game.id].card_game
    assert cg3.manifest is m2 and sync.damaged_files(cg3) == []
    (cg.path / sync.MANIFEST).unlink()
    assert sync.read_manifest(cg.path) is None


def test_fresh_card_manifest_is_read_again(lib, card, game):
    sync.run_sync(sync.plan_sync(lib, card, PG, [game.id]))
    d = sync.card_status(lib, card, PG).games[game.id].card_game.path
    assert sync.read_manifest(d) is not sync.read_manifest(d) and sync.read_manifest(d) == sync.read_manifest(d)


def test_love_pak_follows_a_file_added_to_the_game(lib, tmp_path, settled):
    src = tmp_path / "src" / "lovegame"
    src.mkdir(parents=True)
    (src / "main.lua").write_text("function love.draw() end\n")
    (src / "conf.lua").write_text('function love.conf(t) t.window.title = "L" end\n')
    rec = import_game(src, lib)
    assert rec.system == "love"
    first = _warm(lib, rec.id)
    pak = lovemod.PAK
    assert pak in first
    game_files = lib.game_dir(rec.id) / "game"
    assert (game_files / "main.lua").is_file()
    (game_files / "extra.lua").write_text("return 1\n")       # not in files.json: only the pak carries it
    files = sync.staged_files(lib, rec.id, PG)
    assert files[pak].sha != first[pak].sha


def test_known_sha_answers_for_its_sources_only(tmp_path):
    class Src:
        def known_sha(self, p):
            return "ab" * 32 if p.endswith("placeholder.bin") else None
    src = Src()
    known_sha.add(src)
    ph, real = tmp_path / "placeholder.bin", tmp_path / "real.bin"
    ph.write_bytes(b"marker only")
    real.write_bytes(b"content")
    assert sync._cached_sha(ph) == "ab" * 32
    assert sync._cached_sha(real) == file_sha256(real)
    del src
    gc.collect()
    assert known_sha.lookup(ph) is None


def test_shadow_known_sha_is_the_card_files_for_placeholders(tmp_path):
    sh = ShadowCard(tmp_path / "shadow")
    sh.entries["PSP/GAME/X/big.dat"] = [4096, 0.0, "cd" * 32, False]
    sh.entries["PSP/GAME/X/Save01.lsd"] = [10, 0.0, "ef" * 32, True]     # real: its bytes are the card's
    sh.entries["PSP/GAME/X/nosha.dat"] = [10, 0.0, "", False]
    base = os.path.join(sh.card_root, "")
    assert sh.known_sha(base + "PSP/GAME/X/big.dat") == "cd" * 32
    assert sh.known_sha(base + "PSP/GAME/X/Save01.lsd") is None
    assert sh.known_sha(base + "PSP/GAME/X/nosha.dat") is None
    assert sh.known_sha(base + "PSP/GAME/X/missing.dat") is None
    assert sh.known_sha(str(tmp_path / "elsewhere" / "PSP/GAME/X/big.dat")) is None
