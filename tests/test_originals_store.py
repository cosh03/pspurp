"""Original downloads kept in another folder (core/originals_store.py + its worker process): the round trip, every point
where a move can be cut off, a disk that is missing / hangs / is another one, and what must never look at that folder
(sync, library list, removing a game)."""
import json
import os
import shutil
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from conftest import make_game
from pspurp.core import (CancelToken, Cancelled, Library, Settings, backup, backup_items, godot_convert as GC, import_game,
                         originals_store as S, originals_worker as W, storage)
from pspurp.core.errors import LibraryMissing, PSPURPError
from pspurp.core.library import open_library
from pspurp.core.systems import base as R
from pspurp.core.systems.godot import GODOT
from test_godot import fake, make_project  # noqa: F401 - fake: the converter's stand-in


@pytest.fixture
def lib(tmp_path, monkeypatch, fake):  # noqa: F811
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    return Library(tmp_path / "lib")


@pytest.fixture
def store(tmp_path):
    disk = tmp_path / "disk"
    disk.mkdir()
    info = S.look(disk, tmp_path)
    assert info["same_disk"] and not info["id"] and not list(disk.iterdir())        # looking writes nothing
    st = S.setup(info["dir"])
    Settings(originals_dir=st.dir, originals_id=st.id, originals_on=True).save()
    return st


def add(lib, tmp_path, name="One"):
    src = make_project(tmp_path / "src" / name)
    (src / "art").mkdir()
    (src / "art" / "Bäum 木.png").write_bytes(os.urandom(3000))
    (src / "project.godot").write_text((src / "project.godot").read_text().replace("Tiny", name))
    rec = import_game(src, lib)
    s = lib.entry_dir(rec.id) / "source"
    (s / "empty").mkdir()
    os.utime(s / "main.tscn", (100, 100))            # 1970: a zip has no such date
    return rec


def snap(d: Path) -> dict:
    return {p.relative_to(d).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
            for p in Path(d).rglob("*")}


def zips(store) -> list[str]:
    """What is there apart from PSPURP's own two files (no lock or half copy stays behind)."""
    return sorted(p.name for p in Path(store.dir).iterdir() if p.name not in (W.MARKER, W.HOLDERS))


def push(lib, store, rec, holder="h" * 32):
    return W.push(store.dir, store.id, holder, "x-hhhhhhhh-1.zip", str(lib.entry_dir(rec.id) / "source"))


def archive(lib, store, rec) -> Path:
    return Path(store.dir) / S.read_record(lib.entry_dir(rec.id))["archive"]


def tidy(lib, store, backups=False) -> int:
    """The button in Settings."""
    return S.discard(lib, store, S.leftovers(lib, store), backups)[0]


def usable(lib, store, rec) -> bool:
    """The original is somewhere, whole."""
    e = lib.entry_dir(rec.id)
    r = S.read_record(e)
    return (e / "source" / "main.tscn").is_file() or bool(r) and W.verify(
        store.dir, store.id, {r["archive"]: r["files"]}, [r["archive"]]) == {r["archive"]: ""}


def no_disk(monkeypatch):
    """Any use of the other folder fails the test."""
    def never(*a, **k):
        raise AssertionError(f"touched the other disk: {a[0]}")
    monkeypatch.setattr(S, "request", never)


def test_there_and_back(lib, store, tmp_path):
    a, b = add(lib, tmp_path), add(lib, tmp_path, "Two")
    rpg = import_game(make_game(tmp_path / "rpg"), lib)
    was = {r.id: snap(lib.entry_dir(r.id) / "source") for r in (a, b)}
    seen = []
    res = S.move_out(lib, store, progress=lambda f, m: seen.append(f))
    assert sorted(res.moved) == sorted([a.id, b.id]) and not res.failed and not res.stopped and not res.left
    assert seen == sorted(seen) and seen[-1] <= 1
    assert len(zips(store)) == 2 and a.id in "".join(zips(store)) and not S.pending(lib)
    for r in (a, b):
        e = lib.entry_dir(r.id)
        assert not (e / "source").exists() and not list(e.glob("convert-*")) and (e / "game").is_dir()
    with zipfile.ZipFile(next(Path(store.dir).glob(f"*{a.id}-*.zip"))) as z:          # opens without PSPURP
        assert z.testzip() is None and "art/Bäum 木.png" in z.namelist()
    st = S.status(lib)
    assert (st.here, st.away) == (0, 2) and st.away_bytes > 6000 and st.store == store
    assert S.move_out(lib, store).moved == []
    res = S.move_back(lib)
    assert len(res.moved) == 2 and not res.left and len(zips(store)) == 2
    assert tidy(lib, store) == 2 and zips(store) == []
    for r in (a, b):
        assert snap(lib.entry_dir(r.id) / "source") == was[r.id]
        assert not (lib.entry_dir(r.id) / S.RECORD).exists()
    assert rpg.id in lib


def test_hard_linked_files_are_told_apart(lib, store, tmp_path):
    rec = add(lib, tmp_path)
    f = lib.entry_dir(rec.id) / "source" / "art" / "Bäum 木.png"
    if f.stat().st_nlink > 1:                         # (the import links what it can: undo that)
        data = f.read_bytes()
        f.unlink()
        f.write_bytes(data)
    base = S.status(lib).shared_bytes
    os.link(f, tmp_path / "other")
    assert S.status(lib).shared_bytes == base + 3000
    res = S.move_out(lib, store)
    assert res.shared == base + 3000 and (tmp_path / "other").read_bytes()


@pytest.mark.parametrize("cut", ["copy", "swap", "record", "rename", "delete"])
def test_cut_off_anywhere_keeps_one_complete_copy(lib, store, tmp_path, monkeypatch, cut):
    """A kill at each step of a move, then a new start and another go."""
    rec = add(lib, tmp_path)
    entry = lib.entry_dir(rec.id)
    was = snap(entry / "source")

    class Killed(BaseException):
        pass

    def die(*_a, **_k):
        raise Killed()
    real = S.request
    with monkeypatch.context() as m:
        if cut == "copy":                            # half a zip is there
            m.setattr(S, "request", lambda op, *a, **k: real(op, *a, **k) if op != "push" else (
                (Path(store.dir) / f"One-{rec.id}-0.zip.{k['holder'][:12]}-1{W.PART}").write_bytes(b"half"), die()))
        elif cut == "swap":                          # the zip is there, nobody heard of it
            m.setattr(S, "request", lambda op, *a, **k: (real(op, *a, **k), die() if op == "push" else None)[0])
        elif cut == "record":
            real_write = S._write_durable
            m.setattr(S, "_write_durable", lambda f, d: die() if f.name == S.RECORD else real_write(f, d))
        elif cut == "rename":
            m.setattr("pspurp.core.library.replace_retry", lambda a, b, **k: die() if Path(a).name == "source" else
                      os.replace(a, b))
        else:
            m.setattr("pspurp.core.library.rmtree_force", die)
        with pytest.raises(Killed):
            S.move_out(lib, store)
    again = Library(lib.root)
    if cut == "delete":
        assert S.away(entry) and not (entry / "source").exists()
    else:
        assert snap(entry / "source") == was and not S.away(entry)
    res = S.move_out(again, store)
    assert not res.failed and not res.stopped and not (entry / "source").exists() and not list(entry.glob("convert-*"))
    assert S._needs(again, store) <= set(zips(store))
    tidy(again, store)
    assert len(zips(store)) == 1
    S.move_back(again)
    assert snap(entry / "source") == was and tidy(again, store) == 1 and zips(store) == []


@pytest.mark.parametrize("cut", ["unpack", "rename", "record", "note"])
def test_cut_off_on_the_way_back(lib, store, tmp_path, monkeypatch, cut):
    rec = add(lib, tmp_path)
    entry = lib.entry_dir(rec.id)
    was = snap(entry / "source")
    S.move_out(lib, store)

    class Killed(BaseException):
        pass

    def die(*_a, **_k):
        raise Killed()
    unlink = Path.unlink
    with monkeypatch.context() as m:
        if cut == "unpack":
            m.setattr(S, "_unpack", die)
        elif cut == "rename":
            m.setattr("pspurp.core.library.replace_retry", die)
        elif cut == "record":                        # source/ is back, the record still there: source/ counts
            m.setattr(Path, "unlink", lambda p, **k: die() if p.name == S.RECORD else unlink(p, **k))
        else:
            m.setattr(S, "_try_note", die)
        with pytest.raises(Killed):
            S.move_back(lib)
    assert cut in ("unpack", "rename") or snap(entry / "source") == was
    again = Library(lib.root)
    if cut == "record":                              # both are there: either way it ends with one
        S.move_out(again, store)
        assert not (entry / "source").exists()
    S.move_back(again)
    assert snap(entry / "source") == was and (cut == "note" or not (entry / S.RECORD).exists())
    tidy(again, store)
    assert zips(store) == [] and not list(entry.glob("convert-*"))


def test_missing_disk_never_makes_the_folder(lib, store, tmp_path):
    a = add(lib, tmp_path)
    S.move_out(lib, store)
    b = add(lib, tmp_path, "Two")
    disk = Path(store.dir)
    shutil.move(disk, tmp_path / "unplugged")
    for empty_mount in (False, True):                # no folder at all / the bare mount point
        if empty_mount:
            disk.mkdir()
        res = S.move_out(lib, store)
        assert store.dir in res.stopped and "isn't connected" in res.stopped and res.left == 1 and not res.moved
        assert (lib.entry_dir(b.id) / "source").is_dir()
        assert "isn't connected" in S.move_back(lib).stopped and S.away(lib.entry_dir(a.id))
        with pytest.raises(S.OriginalsError, match="isn't connected"):
            S.note_library(lib, store)
        assert disk.exists() == empty_mount and (not empty_mount or not list(disk.iterdir()))
    (disk / W.MARKER).write_text(json.dumps({"id": "somebody-else"}))
    assert "another disk" in S.move_out(lib, store).stopped and len(list(disk.iterdir())) == 1
    shutil.rmtree(disk)
    shutil.move(tmp_path / "unplugged", disk)
    assert S.move_out(lib, store).moved == [b.id]


def test_unmounted_in_the_middle_leaves_nothing_on_the_mount_point(lib, store, tmp_path, monkeypatch):
    rec = add(lib, tmp_path)
    real = W._check_archive

    def check(p, *a, **k):                           # written and read back, before it gets its name
        real(p, *a, **k)
        (Path(store.dir) / W.MARKER).rename(tmp_path / "marker")
    monkeypatch.setattr(W, "_check_archive", check)
    with pytest.raises(W.Stop) as e:
        push(lib, store, rec)
    assert e.value.kind == W.AWAY and zips(store) == []


def test_a_copy_that_reads_back_different_is_refused(lib, store, tmp_path, monkeypatch):
    rec = add(lib, tmp_path)

    def rot(f):
        f.seek(200)
        b = f.read(1)
        f.seek(200)
        f.write(bytes([b[0] ^ 1]))
        f.flush()
    monkeypatch.setattr(W, "_forget_cached", rot)
    with pytest.raises(W.Stop, match="came back different"):
        push(lib, store, rec)
    assert zips(store) == [] and (lib.entry_dir(rec.id) / "source").is_dir()


def test_a_disk_that_hangs_is_given_up_on(lib, store, tmp_path, monkeypatch):
    add(lib, tmp_path)
    monkeypatch.setattr(S, "_worker_cmd", lambda: [sys.executable, "-c", "import time; time.sleep(60)"])
    monkeypatch.setattr(S, "ANSWER_S", 0.5)
    t = time.monotonic()
    assert "doesn't answer" in S.answers(store) and "doesn't answer" in S.move_out(lib, store).stopped
    assert time.monotonic() - t < 10 and len(S.pending(lib)) == 1
    token = CancelToken()
    monkeypatch.setattr(S, "ANSWER_S", 60.0)
    threading.Timer(0.5, token.cancel).start()
    with pytest.raises(Cancelled):
        S.request("probe", store, cancel=token)
    assert time.monotonic() - t < 15


def test_no_pile_of_processes_on_a_dead_disk(store, monkeypatch):
    class Hung:
        end = None

        def poll(self):
            return self.end
    hung = [Hung() for _ in range(S.STUCK_MAX)]
    monkeypatch.setattr(S, "_stuck", [(store.dir, h) for h in hung])
    with monkeypatch.context() as m:
        m.setattr(S.subprocess, "Popen", lambda *a, **k: pytest.fail("one more"))
        assert "doesn't answer" in S.answers(store)
    hung[0].end = -9
    assert S.answers(store) == "" and len(S._stuck) == S.STUCK_MAX - 1


def test_stop_keeps_what_was_moved(lib, store, tmp_path):
    for n in ("One", "Two", "Zoo"):
        add(lib, tmp_path, n)
    token = CancelToken()
    with pytest.raises(Cancelled):
        S.move_out(lib, store, progress=lambda f, m: token.cancel() if "2 of 3" in m else None, cancel=token)
    st = S.status(lib)
    assert (st.here, st.away) == (2, 1)
    assert len(S.move_out(lib, store).moved) == 2 and len(zips(store)) == 3


def test_files_changed_while_copying_and_games_at_work_stay(lib, store, tmp_path, monkeypatch):
    a, b = add(lib, tmp_path), add(lib, tmp_path, "Two")
    real = S.request

    def request(op, st, *x, **k):
        r = real(op, st, *x, **k)
        if op == "push":
            (lib.entry_dir(a.id) / "source" / "main.tscn").write_text("edited")
        return r
    monkeypatch.setattr(S, "request", request)
    res = S.move_out(lib, store, skip=lambda gid: gid == b.id)
    assert not res.moved and len(res.failed) == 2 and res.left == 2
    assert (lib.entry_dir(a.id) / "source" / "main.tscn").read_text() == "edited"
    monkeypatch.setattr(S, "request", real)
    from pspurp.core.workdirs import work_dir
    with work_dir(lib.entry_dir(a.id) / "convert-1234"):                             # a conversion reads source/
        res = S.move_out(lib, store)
    assert res.moved == [b.id] and "worked on" in res.failed[0][1]
    assert S.move_out(lib, store).moved == [a.id]
    assert tidy(lib, store) == 1 and len(zips(store)) == 2                           # the copy of the old files


def test_a_damaged_zip_comes_back_as_an_error_not_as_a_game(lib, store, tmp_path):
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    z = Path(store.dir) / zips(store)[0]
    data = bytearray(z.read_bytes())
    data[len(data) // 3] ^= 1
    z.write_bytes(data)
    res = S.move_back(lib)
    assert not res.moved and "can't be used" in res.failed[0][1] and z.exists()
    assert S.away(lib.entry_dir(rec.id)) and not list(lib.entry_dir(rec.id).glob("convert-*"))
    z.unlink()
    assert "deleted there" in S.move_back(lib).failed[0][1]


def test_full_disks_stop_the_move(lib, store, tmp_path, monkeypatch):
    rec = add(lib, tmp_path)
    monkeypatch.setattr(W.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10, 10, 0))
    with pytest.raises(W.Stop) as e:
        push(lib, store, rec)
    assert e.value.kind == W.FULL
    monkeypatch.undo()
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    S.move_out(lib, store)
    monkeypatch.setattr(S, "KEEP_FREE", 1 << 60)
    res = S.move_back(lib)
    assert "on this PC" in res.stopped and res.left == 1 and len(zips(store)) == 1


# ---- the rest of the app ---------------------------------------------------------------------------------------
def test_sync_and_list_never_look_there_and_rebuild_gets_it(lib, store, tmp_path, monkeypatch):
    rec = add(lib, tmp_path)
    gdir = lib.game_dir(rec.id)
    S.move_out(lib, store)
    monkeypatch.setattr(GC, "converter_version", lambda: "cccccccccccc")            # a newer converter
    real = S.request
    no_disk(monkeypatch)
    assert GC.build_state(gdir) and GC.kept_source(gdir) is None and GC.source_away(gdir) == store.dir
    assert GODOT.card_copies_due(gdir) is None                                       # no conversion at a sync
    GODOT.prepare_card_copies(gdir)
    assert not (GC.pc_dir(gdir) / "reconvert-failed.json").exists()
    assert R.rebuild_source(rec, gdir) == "kept" and store.dir in R.rebuild_hint(rec, gdir)
    assert any(store.dir in i.message for i in GODOT.report(gdir).issues)
    again = Library(lib.root)
    assert [g.id for g in again.games()] == [rec.id]
    info = storage.space_info(again, rec.id)
    assert not info.psp_only and store.dir in info.psp_only_why
    with pytest.raises(PSPURPError, match="another folder"):
        storage.free_up(again, rec.id, storage.PSP_ONLY)
    monkeypatch.setattr(S, "request", real)
    disk = Path(store.dir)
    disk.rename(tmp_path / "unplugged")
    with pytest.raises(S.OriginalsError, match="isn't connected") as e:
        storage.rebuild(None, lib, rec.id)
    assert store.dir in str(e.value) and (gdir / GC.PAK).is_file()
    (tmp_path / "unplugged").rename(disk)
    storage.rebuild(None, lib, rec.id)
    assert not GC.build_state(gdir) and S.away(lib.entry_dir(rec.id)) and not list(lib.entry_dir(rec.id).glob("convert-*"))


def test_games_to_convert_again_and_a_failed_one(lib, store, tmp_path, monkeypatch):
    """Due after a converter update; one that can't be converted keeps its version and is left out until the next."""
    a, b, here = add(lib, tmp_path), add(lib, tmp_path, "Two"), add(lib, tmp_path, "Zoo")
    S.move_out(lib, store, skip=lambda gid: gid == here.id)
    assert S.to_convert(lib) == []
    monkeypatch.setattr(GC, "converter_version", lambda: "cccccccccccc")
    real = S.request
    with monkeypatch.context() as m:
        no_disk(m)
        assert sorted(S.to_convert(lib)) == sorted([a.id, b.id])                     # (a sync converts the third)
    pak = lib.game_dir(a.id) / GC.PAK
    was = pak.read_bytes()

    def fails(*x, **k):
        raise PSPURPError("no such luck")
    with monkeypatch.context() as m:
        m.setattr(GC, "convert", fails)
        with pytest.raises(PSPURPError, match="luck"):
            storage.rebuild(None, lib, a.id)
        with pytest.raises(PSPURPError, match="luck"):
            storage.rebuild(None, lib, here.id)
    assert pak.read_bytes() == was and S.to_convert(lib) == [b.id]
    assert GODOT.card_copies_due(lib.game_dir(here.id))                              # as before: the sync tries again
    with monkeypatch.context() as m:                                                 # a missing disk is no failure
        m.setattr(S, "request", lambda *x, **k: (_ for _ in ()).throw(S.OriginalsError("gone", S.AWAY)))
        with pytest.raises(S.OriginalsError):
            storage.rebuild(None, lib, b.id)
    assert S.request is real and S.to_convert(lib) == [b.id]
    monkeypatch.setattr(GC, "converter_version", lambda: "dddddddddddd")
    assert sorted(S.to_convert(lib)) == sorted([a.id, b.id])


def test_too_old_game_says_what_to_do(lib, store, tmp_path, monkeypatch):
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    no_disk(monkeypatch)
    from pspurp.core.systems import godot as G
    monkeypatch.setattr(G.GC, "build_state", lambda *_a: G.TOO_OLD)
    why = GODOT.card_copy_problem(lib.game_dir(rec.id))
    assert "Press Rebuild" in why and store.dir in why


def test_a_new_player_abi_converts_a_game_kept_elsewhere(lib, store, tmp_path, monkeypatch):
    """A player that refuses the old conversions: the game is one of those "Convert them all" does, before games that
    are only out of date, and that conversion is one the new player takes."""
    later, old = add(lib, tmp_path), add(lib, tmp_path, "Two")
    S.move_out(lib, store)
    monkeypatch.setattr(GC, "converter_version", lambda: "cccccccccccc")
    p = lib.game_dir(later.id) / "godot.json"
    info = json.loads(p.read_text(encoding="utf-8"))
    p.write_text(json.dumps(dict(info, abi=2)), encoding="utf-8")
    monkeypatch.setattr(GC, "player_abi", lambda: 2)
    monkeypatch.setenv("FAKE_GODOT_ABI", "2")
    gdir = lib.game_dir(old.id)
    assert GC.build_state(gdir) == GC.TOO_OLD and GC.build_state(lib.game_dir(later.id)) == GC.OUTDATED
    assert GC.kept_source(gdir) is None and "Press Rebuild" in GODOT.card_copy_problem(gdir)
    assert S.to_convert(lib) == [old.id, later.id]
    storage.rebuild(None, lib, old.id)
    assert GC.read_info(gdir)["abi"] == 2 and not GC.build_state(gdir) and GODOT.card_copy_problem(gdir) is None
    assert S.to_convert(lib) == [later.id] and S.away(lib.entry_dir(old.id))


def test_a_zip_deleted_there_downloads_the_game_again(lib, store, tmp_path, monkeypatch):
    rec = add(lib, tmp_path)
    rec.itch_url = "https://a.itch.io/b"
    S.move_out(lib, store)
    (Path(store.dir) / zips(store)[0]).unlink()
    monkeypatch.setattr(storage, "redownload", lambda *a, **k: "again")
    assert storage.rebuild(object(), lib, rec.id) == "again"
    with pytest.raises(S.OriginalsError, match="deleted there"):
        storage.rebuild(None, lib, rec.id)


@pytest.mark.parametrize("how", ["remove", "free", "update"])
def test_a_zip_no_game_needs_stays_until_the_owner_deletes_it(lib, store, tmp_path, monkeypatch, how):
    a, b = add(lib, tmp_path), add(lib, tmp_path, "Two")
    S.move_out(lib, store)
    old, other = archive(lib, store, a), archive(lib, store, b)
    real = S.request
    no_disk(monkeypatch)
    if how == "remove":
        lib.remove(a.id)
    elif how == "free":
        storage.free_up(lib, a.id, storage.NONE)
    else:
        with lib.staging():
            new = import_game(make_project(tmp_path / "v2"), lib)
        storage._adopt_import(lib, a.id, new)
        assert (lib.entry_dir(a.id) / "source").is_dir() and not (lib.entry_dir(a.id) / S.RECORD).exists()
    monkeypatch.setattr(S, "request", real)
    assert S.unnoted(lib) == store
    S.note_library(lib, store)
    assert S.unnoted(lib) is None
    res = S.move_out(lib, store)
    assert res.moved == ([a.id] if how == "update" else []) and old.exists()
    left = S.leftovers(lib, store)
    assert left == S.Leftovers({old.name: old.stat().st_size}, {}, False)
    assert S.discard(lib, store, left, False) == (1, left.unneeded[old.name])
    assert not old.exists() and other.exists() and len(zips(store)) == (2 if how == "update" else 1)


def test_the_folder_reached_by_another_path(lib, store, tmp_path):
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    new = tmp_path / "mnt"
    Path(store.dir).rename(new)
    info = S.look(new, lib.root)
    assert info["id"] == store.id and info["dir"] == str(new)
    Settings(originals_dir=str(new), originals_id=store.id).save()
    assert S.move_back(lib).moved == [rec.id]


def test_backups_hold_the_record_only_with_the_game(lib, store, tmp_path):
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    name = f"library/games/{rec.id}/{S.RECORD}"
    places = backup.Places.current(lib.root)
    left = []
    assert name in dict(backup_items.collect(backup.COMPLETE, places, left))
    assert name not in dict(backup_items.collect(backup.SETTINGS, places, left)) and not left
    info = backup.create_backup(backup.SETTINGS, tmp_path / "backups", places)
    backup.restore(info.path, places, tmp_path / "backups")
    assert S.away(lib.entry_dir(rec.id)) and Settings.load().originals_id == store.id
    assert S.move_back(Library(lib.root)).moved == [rec.id]


def test_library_move_takes_the_record_along(lib, store, tmp_path):
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    new = lib.move_to(tmp_path / "elsewhere")
    assert S.move_back(new).moved == [rec.id]


@pytest.mark.parametrize("bad", ["../x.zip", "a/b.zip", "C:x.zip", ".zip", "x.exe", 5, None])
def test_records_never_name_files_outside_the_folder(tmp_path, bad):
    (tmp_path / S.RECORD).write_text(json.dumps({"store": "s", "archive": bad, "files": {}}))
    assert S.read_record(tmp_path) == {}


def test_archive_names_suit_every_file_system():
    for title, start in (("Pokémon: The/Game? ", "Pokemon TheGame-ab12-cccccccc-"), ("", "game-ab12-"), ("...", "game-ab12-")):
        n = S.archive_name(title, "ab12", "c" * 32)
        assert n.startswith(start) and W.ZIP_NAME.search(n) and n != S.archive_name(title, "ab12", "c" * 32)


# ---- a library folder that isn't there ---------------------------------------------------------------------------
def test_missing_library_folder_is_an_error_not_a_new_library(tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    root = tmp_path / "usb" / "Library"
    s = Settings(library_dir=str(root))
    for make in (lambda: None, lambda: root.mkdir(parents=True)):                    # gone / the bare mount point
        make()
        with pytest.raises(LibraryMissing, match="can't be found"):
            open_library(s)
        assert not root.exists() or not list(root.iterdir())
    Library(root)
    assert open_library(s).root == root
    default = open_library(Settings())                                               # the usual place is still made
    assert default.root.is_dir()
    shutil.rmtree(default.root)
    assert open_library(Settings(library_dir=str(default.root))).root.is_dir()       # the same place, spelled out
