"""Where two features meet: an original kept in another folder (originals_store) and a fix pack for that game (game_fixes)."""
import json
import shutil
from pathlib import Path

import pytest

pytest.importorskip("Cryptodome.Signature.eddsa")

from pspurp.core import Library, Settings, backup, game_fixes as GF, godot_convert as GC, import_game, originals_store as S, storage  # noqa: E402
from test_game_fixes import FIXTURE, head, hello_pack, repo, scripts, sha, source_lua  # noqa: E402,F401
from test_originals_store import archive, no_disk, snap, store, tidy, usable, zips  # noqa: E402,F401

PLAYER = "gd/player.gd.lua"


def speed(lib, rec) -> str:
    lua = scripts(lib.game_dir(rec.id))[PLAYER]
    return next(n for n in ("120", "77", "55") if n.encode() in lua)


def pack(version: int, to: str = "55") -> tuple:
    m, files = hello_pack(version=version)
    return {**m, "project": [{**m["project"][0], "with": f"{to}.0"}, m["project"][1]]}, files


@pytest.fixture
def game(lib, store, repo, source_lua):  # noqa: F811
    """In the library with fix 1, its original in the other folder."""
    s = Settings.load()
    s.library_dir = str(lib.root)
    s.save()
    repo.put(hello_pack())
    rec = import_game(FIXTURE, lib)
    assert S.move_out(lib, store).moved == [rec.id] and speed(lib, rec) == "77"
    return rec


# ---- converting again ------------------------------------------------------------------------------------------
def test_a_newer_fix_and_the_switch_with_the_original_away(lib, store, repo, game, monkeypatch):  # noqa: F811
    entry, gdir = lib.entry_dir(game.id), lib.game_dir(game.id)
    record, z = (entry / S.RECORD).read_bytes(), archive(lib, store, game)
    repo.put(pack(2))
    with monkeypatch.context() as m:                 # the page reads the game's record, never the other disk
        no_disk(m)
        src = game.sys.fix_source(gdir)
        st = GF.state(entry, GF.look(src, "godot"), src is not None)
    assert "newer fix" in st.lines[1][1] and st.pending
    storage.rebuild(None, lib, game.id)
    assert GF.applied(entry)["version"] == 2 and speed(lib, game) == "55"
    GF.set_off(entry, True)
    storage.rebuild(None, lib, game.id)
    assert not GF.applied(entry) and speed(lib, game) == "120"
    # the original stayed where it was all the time
    assert (entry / S.RECORD).read_bytes() == record and z.is_file() and not (entry / "source").exists()
    assert not list(entry.glob("convert-*")) and S.move_back(lib).moved == [game.id]


def test_a_first_fix_is_found_by_every_file_of_the_download(tmp_path, lib, store, repo, source_lua):  # noqa: F811
    """The pack names a file beside the project: the whole original counts, not only the folder that is converted."""
    rec = import_game(FIXTURE, lib)
    entry = lib.entry_dir(rec.id)
    (entry / "source").rename(tmp_path / "game")                   # the input a folder down, as an export's can be
    (entry / "source").mkdir()
    (tmp_path / "game").rename(entry / "source" / "game")
    (entry / "source" / "README.txt").write_text("version 1.0")
    meta = GC.pc_dir(lib.game_dir(rec.id)) / "source.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "input": "game"}))
    assert S.move_out(lib, store).moved == [rec.id]
    m, files = hello_pack()
    repo.put(({**m, "files": [*m["files"], {"name": "README.txt", "size": 11, "sha256": sha("version 1.0")}]}, files))
    assert "Fix available" in GF.state(entry, GF.look(rec.sys.fix_source(lib.game_dir(rec.id)), "godot")).lines[0][1]
    GC.reconvert(lib.game_dir(rec.id))
    assert GF.applied(entry)["id"] == "hello" and speed(lib, rec) == "77"


def test_the_disk_is_away_the_fixed_game_stays(tmp_path, lib, store, repo, game):  # noqa: F811
    entry = lib.entry_dir(game.id)
    repo.put(pack(2))
    before = snap(entry)
    Path(store.dir).rename(tmp_path / "unplugged")
    with pytest.raises(S.OriginalsError, match="isn't connected"):
        storage.rebuild(None, lib, game.id)
    assert snap(entry) == before and GF.applied(entry)["version"] == 1
    assert GF.state(entry, GF.look(game.sys.fix_source(lib.game_dir(game.id)), "godot")).pending       # still on offer
    (tmp_path / "unplugged").rename(store.dir)
    storage.rebuild(None, lib, game.id)
    assert GF.applied(entry)["version"] == 2 and speed(lib, game) == "55"


@pytest.mark.parametrize("why", ["no list", "taken out"])
def test_a_fix_that_cannot_be_used_leaves_build_and_original(lib, store, repo, game, why):  # noqa: F811
    entry = lib.entry_dir(game.id)
    if why == "no list":
        (repo.d / GF.INDEX).unlink()
        (GF.folder() / GF.INDEX).unlink()
        GF._tried.clear()
    else:
        repo.put()
    before = snap(entry)
    with pytest.raises(GC.PSPURPError, match="switch the fix off"):
        GC.reconvert(lib.game_dir(game.id))
    assert snap(entry) == before and usable_fix(lib, store, game)


def usable_fix(lib, store, rec) -> bool:  # noqa: F811
    """The original is there whole: brought back it is the game as it was added."""
    if S.away(lib.entry_dir(rec.id)):
        assert S.move_back(lib).moved == [rec.id]
    src = lib.entry_dir(rec.id) / "source"
    return {p.relative_to(FIXTURE): p.read_bytes() for p in FIXTURE.rglob("*") if p.is_file()} == {
        p.relative_to(src): p.read_bytes() for p in src.rglob("*") if p.is_file()}


# ---- backup and restore ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("now", ["back", "gone", "away"])
def test_a_complete_backup_brings_both_records(tmp_path, lib, store, repo, game, now):  # noqa: F811
    """Made with fix 1 and the original away. Since then: brought back / removed / still away, and converted without the fix."""
    entry, places = lib.entry_dir(game.id), backup.Places.current(lib.root)
    b = backup.create_backup(backup.COMPLETE, tmp_path / "b", places)
    if now == "back":
        S.move_back(lib)
    if now == "gone":
        lib.remove(game.id)
    else:
        GF.set_off(entry, True)
        GC.reconvert(lib.game_dir(game.id))
        assert not GF.applied(entry)
    res = backup.restore(b.path, places, tmp_path / "b")
    again = Library(lib.root)
    assert not res.no_original and GF.applied(entry)["version"] == 1 and speed(again, game) == "77"
    assert bool(S.away(entry)) == (now != "back")
    GF.set_off(entry, False)
    repo.put(pack(2))
    GC.reconvert(again.game_dir(game.id))            # and both work together afterwards
    assert GF.applied(entry)["version"] == 2 and usable_fix(again, store, game)


def test_a_settings_backup_changes_neither(tmp_path, lib, store, repo, game):  # noqa: F811
    entry, places = lib.entry_dir(game.id), backup.Places.current(lib.root)
    GF.set_off(entry, True)
    b = backup.create_backup(backup.SETTINGS, tmp_path / "b", places)
    GF.set_off(entry, False)
    repo.put(pack(2))
    GC.reconvert(lib.game_dir(game.id))
    record = (entry / S.RECORD).read_bytes()
    backup.restore(b.path, places, tmp_path / "b")
    again = Library(lib.root)
    assert GF.applied(entry)["version"] == 2 and speed(again, game) == "55"          # what is in this PC's files
    assert (entry / S.RECORD).read_bytes() == record and GF.is_off(entry)            # the switch is a setting
    assert usable_fix(again, store, game)


def test_a_backup_from_before_the_move_and_the_fix(tmp_path, lib, store, repo, source_lua):  # noqa: F811
    s = Settings.load()
    s.library_dir = str(lib.root)
    s.save()
    rec = import_game(FIXTURE, lib)
    entry, places = lib.entry_dir(rec.id), backup.Places.current(lib.root)
    b = backup.create_backup(backup.COMPLETE, tmp_path / "b", places)
    repo.put(hello_pack())
    S.move_out(lib, store)
    GC.reconvert(lib.game_dir(rec.id))
    assert GF.applied(entry)
    backup.restore(b.path, places, tmp_path / "b")
    again = Library(lib.root)
    assert not GF.applied(entry) and speed(again, rec) == "120" and not (entry / S.RECORD).exists()
    assert usable_fix(again, store, rec)


# ---- files brought back, and what is offered to delete ---------------------------------------------------------
def test_files_brought_back_replace_the_record_and_the_note(lib, store, repo, game):  # noqa: F811
    entry = lib.entry_dir(game.id)
    old = archive(lib, store, game)
    repo.put(pack(2))
    storage.restore_from_path(lib, game.id, FIXTURE, accept_different=True)
    assert GF.applied(entry)["version"] == 2 and (entry / "source").is_dir() and not (entry / S.RECORD).exists()
    assert list(S.leftovers(lib, store).unneeded) == [old.name]


def test_fix_packs_are_never_offered_as_originals(lib, store, repo, game):  # noqa: F811
    """Also when both end up in one folder: the kept packs (<sha256>.zip) and those of a pack repo (<id>-<version>.zip)."""
    kept = GF.folder() / "packs"
    mine = {p.name: p.read_bytes() for p in kept.iterdir()}
    assert len(mine) == 1
    packs = [*kept.iterdir(), *(repo.d / "dist").iterdir()]
    for p in packs:
        shutil.copy(p, store.dir)
    assert S.leftovers(lib, store) == S.Leftovers()                                   # (the game needs its zip)
    old = archive(lib, store, game)
    S.move_back(lib)
    assert list(S.leftovers(lib, store).unneeded) == [old.name]
    forced = S.Leftovers({n: 1 for n in zips(store)})                                 # even when asked for by name
    assert S.discard(lib, store, forced, True)[0] == 1 and zips(store) == sorted(p.name for p in packs)
    assert {p.name: p.read_bytes() for p in kept.iterdir()} == mine
    GC.reconvert(lib.game_dir(game.id))
    assert GF.applied(lib.entry_dir(game.id)) and speed(lib, game) == "77"


def test_an_original_is_never_taken_for_a_pack(lib, store, repo, game):  # noqa: F811
    """A game's zip in the place of the kept pack: its checksum is wrong, the pack is fetched anew, the zip isn't touched."""
    z = archive(lib, store, game)
    data = z.read_bytes()
    (p,) = (GF.folder() / "packs").iterdir()
    good = p.read_bytes()
    p.write_bytes(data)
    GC.reconvert(lib.game_dir(game.id))
    assert GF.applied(lib.entry_dir(game.id)) and p.read_bytes() == good and z.read_bytes() == data


def test_the_list_of_an_original_reads_like_its_folder(tmp_path, repo):  # noqa: F811
    """The same answer from the record as from the files, junk folders included; a damaged list is no error."""
    data = b"GDPC the original game"
    for where, hit in (("Tiny.pck", True), ("a/b/Tiny.pck", True), ("__MACOSX/Tiny.pck", False), ("._Tiny.pck", False),
                       ("/".join("abcdefghijklm") + "/Tiny.pck", False)):
        d = tmp_path / str(abs(hash(where)))
        (d / where).parent.mkdir(parents=True)
        (d / where).write_bytes(data)
        repo.put((head(), {}))
        listed = GF.look({where: [len(data), sha(data), 0, 420]}, "godot")
        assert bool(listed.pack) == bool(GF.look(d, "godot").pack) == hit, where
    assert GF.look({"Other.pck": [1]}, "godot") == GF.look({"Other.pck": None}, "godot") == GF.Found()
    assert GF.look({"Tiny.pck": [5, "0" * 64]}, "godot").near


def test_the_page_offers_the_fix_with_the_original_away(lib, store, repo, game, qtbot, monkeypatch):  # noqa: F811
    from PySide6.QtWidgets import QLabel
    from pspurp.ui.context import AppContext
    from pspurp.ui.game_detail import GameDetailDialog
    s = Settings.load()
    s.check_updates, s.game_updates = True, False
    repo.put(pack(2))
    no_disk(monkeypatch)
    dlg = GameDetailDialog(AppContext(s, lib), game.id)
    qtbot.addWidget(dlg)

    def texts():
        return [w.text() for w in dlg.compat_card.findChildren(QLabel)]
    qtbot.waitUntil(lambda: any("newer fix" in t for t in texts()), timeout=10000)
    assert dlg.fix_btn is not None and dlg.fix_check.isChecked()
    dlg.fix_check.click()
    qtbot.waitUntil(lambda: any("left out" in t for t in texts()), timeout=5000)
    assert not any("aren't on this PC" in t and "Switched off" in t for t in texts())
