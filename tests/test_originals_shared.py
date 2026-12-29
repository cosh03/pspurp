"""Originals kept in another folder, when more than one names a zip: two PCs or copies of a library, two windows on one
library, backups. A zip goes only when nobody needs it, and a restore never ends without an original."""
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from pspurp.core import Library, Settings, backup, originals_store as S, originals_worker as W, storage
from pspurp.core.lease import Lease
from test_originals_store import add, archive, fake, lib, push, snap, store, tidy, usable, zips  # noqa: F401

ROOT = Path(__file__).parents[1]


def copy_of(lib, tmp_path) -> Library:  # noqa: F811
    shutil.copytree(lib.root, tmp_path / "pc2")
    return Library(tmp_path / "pc2")


def holders(store) -> dict:  # noqa: F811
    return json.loads((Path(store.dir) / W.HOLDERS).read_text())


# ---- libraries the folder's list doesn't know -------------------------------------------------------------------
@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("act", ["back", "remove", "free", "change"])
def test_a_copy_nobody_heard_of_keeps_its_original(lib, store, tmp_path, act, opened):  # noqa: F811
    """The library folder was copied; the first library goes on without the copy ever saying so."""
    rec = add(lib, tmp_path)
    want = snap(lib.entry_dir(rec.id) / "source")
    S.move_out(lib, store)
    shutil.copytree(lib.root, tmp_path / "pc2")
    if opened:
        Library(tmp_path / "pc2")
    if act in ("back", "change"):
        assert S.move_back(lib).moved == [rec.id]
    elif act == "remove":
        lib.remove(rec.id)
    else:
        storage.free_up(lib, rec.id, storage.NONE)
    if act == "change":
        (lib.entry_dir(rec.id) / "source" / "main.tscn").write_text("changed")
    S.move_out(lib, store)
    if act == "back":
        S.move_back(lib)
    S.note_library(lib, store)
    pc2 = Library(tmp_path / "pc2")
    assert S.move_back(pc2).moved == [rec.id] and snap(pc2.entry_dir(rec.id) / "source") == want


def test_a_copy_put_back_in_the_same_place(lib, store, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    want = snap(lib.entry_dir(rec.id) / "source")
    S.move_out(lib, store)
    shutil.copytree(lib.root, tmp_path / "snapshot")
    S.move_back(lib)
    S.note_library(lib, store)
    shutil.rmtree(lib.root)
    shutil.copytree(tmp_path / "snapshot", lib.root)
    again = Library(lib.root)
    assert S.move_back(again).moved == [rec.id] and snap(lib.entry_dir(rec.id) / "source") == want


def test_a_cloned_pc(lib, store, tmp_path, monkeypatch):  # noqa: F811
    """Name, machine id and path are the same: both are one to the list."""
    monkeypatch.setattr(S, "_place", lambda root: "pc|id|/home/u/lib")
    rec = add(lib, tmp_path)
    want = snap(lib.entry_dir(rec.id) / "source")
    S.move_out(lib, store)
    pc2 = copy_of(lib, tmp_path)
    S.note_library(pc2, store)
    S.move_back(lib)
    S.move_out(lib, store)
    S.move_back(lib)
    assert S.move_back(pc2).moved == [rec.id] and snap(pc2.entry_dir(rec.id) / "source") == want


@pytest.mark.parametrize("how", ["gone", "damaged", "empty", "rolled back"])
def test_trouble_with_the_list_loses_nothing(lib, store, tmp_path, monkeypatch, how):  # noqa: F811
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    f = Path(store.dir) / W.HOLDERS
    old = f.read_bytes()
    pc2 = copy_of(lib, tmp_path)
    S.note_library(pc2, store)
    f.unlink() if how == "gone" else f.write_bytes({"damaged": b"{", "empty": b"{}"}.get(how, old))
    S.move_back(lib)
    left = S.leftovers(lib, store)
    assert left.lost == (how != "rolled back") and len(left.unneeded) == 1          # (the question says so)
    assert S.move_back(pc2).moved == [rec.id]


# ---- libraries it knows, and the button ------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["", "{", '{"store": 1}', None])
def test_a_record_that_cannot_be_read_stops_the_button(lib, store, tmp_path, bad):  # noqa: F811
    a = add(lib, tmp_path)
    S.move_out(lib, store)
    left = S.Leftovers({archive(lib, store, a).name: 1})
    f = lib.entry_dir(a.id) / S.RECORD
    good, before = f.read_bytes(), holders(store)
    f.unlink()
    f.mkdir() if bad is None else f.write_text(bad)                          # (a folder: can't be read at all)
    for fn in (lambda: S.leftovers(lib, store), lambda: S.discard(lib, store, left, True)):
        with pytest.raises(S.OriginalsError) as e:
            fn()
        assert e.value.kind == S.UNREADABLE and a.title in str(e.value)
    S.note_library(lib, store)                       # the note keeps what it said
    assert S.unnoted(lib) is None and holders(store) == before and len(zips(store)) == 1
    b = add(lib, tmp_path, "Two")
    assert S.move_out(lib, store).moved == [b.id]                            # the others still go
    assert set(before["held"][S.holder_id(lib.root)]) < set(holders(store)["held"][S.holder_id(lib.root)])
    f.rmdir() if bad is None else f.unlink()
    f.write_bytes(good)
    assert len(S.move_back(lib).moved) == 2


def test_a_copy_with_a_damaged_record_still_notes_its_games(lib, store, tmp_path):  # noqa: F811
    a, b = add(lib, tmp_path), add(lib, tmp_path, "Two")
    S.move_out(lib, store)
    pc2 = copy_of(lib, tmp_path)
    f = pc2.entry_dir(a.id) / S.RECORD
    f.write_text("{")
    assert S.unnoted(pc2) == store
    S.note_library(pc2, store)
    assert S.unnoted(pc2) is None and holders(store)["held"][S.holder_id(pc2.root)] == zips(store)
    S.move_back(lib)
    assert S.leftovers(lib, store) == S.Leftovers() and usable(pc2, store, b)
    pc2.remove(a.id)                                 # the way out: then the list is exact again
    assert S.unnoted(pc2) == store
    S.note_library(pc2, store)
    assert len(S.leftovers(lib, store).unneeded) == 1


def test_a_library_writes_itself_in_again_after_the_list_was_put_back(lib, store, tmp_path):  # noqa: F811
    add(lib, tmp_path)
    f = Path(store.dir) / W.HOLDERS
    old = f.read_bytes()
    S.move_out(lib, store)
    other = Library(tmp_path / "pc2")
    f.write_bytes(old)
    assert S.unnoted(lib) is None and len(S.leftovers(other, store).unneeded) == 1
    assert S.unnoted(lib, set()) == store and S.unnoted(lib, {store.id}) is None
    S.note_library(lib, store)
    assert S.leftovers(other, store) == S.Leftovers()


def test_only_what_no_known_library_needs_is_offered(lib, store, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    pc2 = copy_of(lib, tmp_path)
    assert S.unnoted(lib) is None and S.unnoted(pc2) == store
    S.note_library(pc2, store)
    assert S.unnoted(pc2) is None
    S.move_back(lib)
    assert S.leftovers(lib, store) == S.Leftovers() and S.leftovers(pc2, store) == S.Leftovers()
    S.move_back(pc2)
    (Path(store.dir) / "holiday.zip").write_bytes(b"the owner's own")
    assert zips(store) == ["holiday.zip", *S.leftovers(lib, store).unneeded] or len(zips(store)) == 2
    assert tidy(lib, store) == 1 and zips(store) == ["holiday.zip"]
    assert rec.id in lib


def test_a_zip_needed_again_since_it_was_offered_stays(lib, store, tmp_path):  # noqa: F811
    add(lib, tmp_path)
    S.move_out(lib, store)
    pc2 = copy_of(lib, tmp_path)
    S.move_back(lib)
    left = S.leftovers(lib, store)
    assert len(left.unneeded) == 1
    S.note_library(pc2, store)                       # while the question was open
    assert S.discard(lib, store, left, True) == (0, 0) and len(zips(store)) == 1


def test_each_library_has_zips_of_its_own(lib, store, tmp_path):  # noqa: F811
    """The same game on two PCs. A's delete hangs on its link, B moves out meanwhile, then the delete gets there."""
    rec = add(lib, tmp_path)
    pc2 = copy_of(lib, tmp_path)
    S.move_out(lib, store)
    mine = archive(lib, store, rec)
    S.move_back(lib)
    late = S.leftovers(lib, store)
    assert S.move_out(pc2, store).moved == [rec.id]
    S.move_out(lib, store)                           # and A itself, once more
    assert len({mine, archive(pc2, store, rec), archive(lib, store, rec)}) == 3
    assert list(late.unneeded) == [mine.name]
    mine.unlink()                                    # the hung delete
    assert usable(pc2, store, rec) and usable(lib, store, rec)


def test_half_copies_are_cleared(lib, store, tmp_path):  # noqa: F811
    add(lib, tmp_path)
    d, who = Path(store.dir), S.holder_id(lib.root)
    names = [f"a-1-{who[:8]}-{'0' * 12}.zip.{who[:12]}-1{W.PART}", f"{W.HOLDERS}.abc{W.PART}",
             f"b-1-{'f' * 8}-{'0' * 12}.zip.{'f' * 12}-1{W.PART}", f"b-1-{'f' * 8}-{'0' * 12}.zip.{'f' * 12}-2{W.PART}"]
    for n in names:
        (d / n).write_bytes(b"half")
    os.utime(d / names[2], (1e9, 1e9))
    S.move_out(lib, store)
    assert not (d / names[0]).exists() and not (d / names[1]).exists()
    assert list(S.leftovers(lib, store).unneeded) == [names[2]]                      # the other may be on its way
    assert tidy(lib, store) == 1 and (d / names[3]).exists()


def test_a_full_disk_there_can_be_read_and_cleared(lib, store, tmp_path, monkeypatch):  # noqa: F811
    """Not one byte can be written into the folder."""
    a, b = add(lib, tmp_path), add(lib, tmp_path, "Two")
    S.move_out(lib, store)
    old = archive(lib, store, a)
    lib.remove(a.id)
    full = tmp_path / "full.py"
    full.write_text(textwrap.dedent(f"""
        import errno, importlib.util, os, sys
        s = importlib.util.spec_from_file_location("w", {W.__file__!r})
        sys.path.insert(0, {str(ROOT)!r})
        from pspurp.core import lease, originals_worker as W
        real = os.fdopen
        def fdopen(fd, mode="r", *a, **k):
            if "w" in mode:
                os.close(fd)
                raise OSError(errno.EIO, "Input/output error")
            return real(fd, mode, *a, **k)
        lease.os.fdopen = fdopen
        W.KEEP_FREE = 1 << 62
        W.main()
    """))
    monkeypatch.setattr(S, "_worker_cmd", lambda: [sys.executable, str(full)])
    t = time.monotonic()
    with pytest.raises(S.OriginalsError, match="isn't enough free space"):
        S.note_library(lib, store)
    res = S.move_back(lib)
    assert res.moved == [b.id] and not res.stopped and time.monotonic() - t < 40
    assert not (Path(store.dir) / W.LOCK).exists()
    assert tidy(lib, store) == 2 and not old.exists() and zips(store) == []


def test_a_mount_that_went_is_called_that(lib, store, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    r = push(lib, store, rec)
    Path(store.dir).rename(tmp_path / "gone")
    with pytest.raises(W.Stop) as e:
        W._check_archive(Path(store.dir) / r["archive"], r["files"], W.Ticker(), store.id)
    assert e.value.kind == W.AWAY


@pytest.mark.parametrize("back", [False, True])
def test_a_game_removed_just_before_its_turn(lib, store, tmp_path, monkeypatch, back):  # noqa: F811
    a, b = add(lib, tmp_path), add(lib, tmp_path, "Two")
    if back:
        S.move_out(lib, store)
    name = "_pull_one" if back else "_push_one"
    real = getattr(S, name)

    def one(library, *args):
        if a.id in library:
            library.remove(a.id)
        return real(library, *args)
    monkeypatch.setattr(S, name, one)
    res = S.move_back(lib) if back else S.move_out(lib, store)
    assert res.moved == [b.id] and "removed" in res.failed[0][1] and not lib.entry_dir(a.id).exists()


def test_a_moved_library_stays_the_same_one(lib, store, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    who = S.holder_id(lib.root)
    new = lib.move_to(tmp_path / "elsewhere")
    assert S.holder_id(new.root) == who and not lib.root.exists() and S.unnoted(new) is None
    assert S.move_back(new).moved == [rec.id] and tidy(new, store) == 1 and zips(store) == []


def test_file_rights_come_back(lib, store, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    s = lib.entry_dir(rec.id) / "source"
    if os.name == "nt":
        pytest.skip("no such rights on Windows")
    (s / "main.tscn").chmod(0o444)
    (s / "project.godot").chmod(0o755)
    (s / "art").chmod(0o555)
    S.move_out(lib, store)
    assert not s.exists() and S.move_back(lib).moved == [rec.id]
    assert [(s / n).stat().st_mode & 0o777 for n in ("main.tscn", "project.godot", "art")] == [0o444, 0o755, 0o555]
    (s / "art").chmod(0o755)


# ---- two PSPURPs on one library --------------------------------------------------------------------------------
def test_another_window_waits_its_turn(lib, store, tmp_path, monkeypatch):  # noqa: F811
    rec = add(lib, tmp_path)
    other = Lease(lib.root / "tmp" / S.LOCK)
    assert other.acquire()
    try:
        for fn in (lambda: S.move_out(lib, store), lambda: S.move_back(lib),
                   lambda: backup.create_backup(backup.COMPLETE, tmp_path / "b", backup.Places.current(lib.root))):
            with pytest.raises(S.OriginalsError) as e:
                fn()
            assert e.value.kind == S.BUSY
        assert zips(store) == [] and not list((tmp_path / "b").glob("*")) and usable(lib, store, rec)
    finally:
        other.release()
    assert S.move_out(lib, store).moved == [rec.id]


def test_a_move_that_lost_the_lock_changes_nothing_more(lib, store, tmp_path, monkeypatch):  # noqa: F811
    rec = add(lib, tmp_path)
    want = snap(lib.entry_dir(rec.id) / "source")
    real = S.request

    def request(op, *a, **k):
        r = real(op, *a, **k)
        if op == "push":                             # asleep for long: another one took over
            (lib.root / "tmp" / S.LOCK).write_bytes(b"{}".ljust(256))
        return r
    monkeypatch.setattr(S, "request", request)
    res = S.move_out(lib, store)
    assert "took over" in res.stopped and not res.moved and snap(lib.entry_dir(rec.id) / "source") == want


def test_two_processes_move_out_and_back_at_once(lib, store, tmp_path):  # noqa: F811
    recs = [add(lib, tmp_path, n) for n in ("One", "Two", "Zoo")]
    want = {r.id: snap(lib.entry_dir(r.id) / "source") for r in recs}
    code = textwrap.dedent("""
        import sys, time
        from pspurp.core import Library, Settings, originals_store as S
        st, end = S.store_for(Settings.load()), time.monotonic() + float(sys.argv[3])
        while time.monotonic() < end:
            try:
                lib = Library(sys.argv[1])
                r = S.move_out(lib, st) if sys.argv[2] == "out" else S.move_back(lib)
                assert not r.failed and not r.stopped, r
            except S.OriginalsError as e:
                assert e.kind == S.BUSY, e
    """)
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    ps = [subprocess.Popen([sys.executable, "-c", code, str(lib.root), op, "12"], env=env, stderr=subprocess.PIPE)
          for op in ("out", "back")]
    time.sleep(8)
    ps[0].kill()                                     # and one of them dies on the way
    for i, p in enumerate(ps):
        err = p.communicate(timeout=90)[1].decode()
        assert i == 0 or p.returncode == 0, err
    again = Library(lib.root)
    assert all(usable(again, store, r) for r in recs)
    res = S.move_back(again)
    assert not res.failed and not res.stopped
    tidy(again, store)
    assert zips(store) == []
    assert {r.id: snap(lib.entry_dir(r.id) / "source") for r in recs} == want


# ---- backups ---------------------------------------------------------------------------------------------------
@pytest.fixture
def places(lib):  # noqa: F811
    s = Settings.load()
    s.library_dir = str(lib.root)
    s.save()
    return backup.Places.current(lib.root)


def complete(places, tmp_path) -> backup.BackupInfo:
    return backup.create_backup(backup.COMPLETE, tmp_path / "b", places)


def test_a_backup_says_whose_original_it_does_not_hold(lib, store, places, tmp_path):  # noqa: F811
    add(lib, tmp_path)
    S.move_out(lib, store)
    add(lib, tmp_path, "Two")
    info = complete(places, tmp_path)
    assert info.originals_elsewhere == backup.read_backup(info.path).originals_elsewhere == 1
    assert backup.create_backup(backup.SETTINGS, tmp_path / "b", places).originals_elsewhere == 0


def test_a_zip_a_backup_names_stays(lib, store, places, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    want = snap(lib.entry_dir(rec.id) / "source")
    S.move_out(lib, store)
    b = complete(places, tmp_path)
    res = S.move_back(lib)
    assert res.moved == [rec.id] and holders(store)["pinned"] == zips(store) and len(zips(store)) == 1
    left = S.leftovers(lib, store)
    assert not left.unneeded and list(left.backups) == zips(store) and tidy(lib, store) == 0
    lib.remove(rec.id)
    S.move_out(lib, store)
    res = backup.restore(b.path, places, tmp_path / "b")                             # nothing of it is here any more
    again = Library(lib.root)
    assert not res.no_original and usable(again, store, rec)
    assert S.move_back(again).moved == [rec.id] and snap(lib.entry_dir(rec.id) / "source") == want
    assert not (lib.root / "tmp" / S.LOCK).exists()


def test_restore_keeps_the_same_files_here(lib, store, places, tmp_path, monkeypatch):  # noqa: F811
    rec = add(lib, tmp_path)
    want = snap(lib.entry_dir(rec.id) / "source")
    S.move_out(lib, store)
    b = complete(places, tmp_path)
    S.move_back(lib)
    shutil.rmtree(store.dir)                         # not needed for it
    backup.restore(b.path, places, tmp_path / "b")
    e = lib.entry_dir(rec.id)
    assert snap(e / "source") == want and not (e / S.RECORD).exists()


@pytest.mark.parametrize("zip_is", ["good", "damaged", "gone", "away"])
@pytest.mark.parametrize("here", ["source", "zip", "nothing"])
def test_restore_never_ends_without_an_original(lib, store, places, tmp_path, zip_is, here):  # noqa: F811
    """The backup names the zip of version 1; this PC has version 2 (here, or in a zip of its own), or nothing."""
    rec = add(lib, tmp_path)
    e = lib.entry_dir(rec.id)
    S.move_out(lib, store)
    b = complete(places, tmp_path)
    v1 = archive(lib, store, rec)
    if here == "nothing":
        lib.remove(rec.id)
    else:
        S.move_back(lib)
        (e / "source" / "main.tscn").write_text("version 2")
        if here == "zip":
            S.move_out(lib, store)
            v2 = archive(lib, store, rec)
            assert v2 != v1
    if zip_is == "damaged":                          # (the same size and list of files)
        data = bytearray(v1.read_bytes())
        i = data.index(b"[gd_scene")
        data[i] ^= 1
        v1.write_bytes(data)
    elif zip_is == "gone":
        v1.unlink()
    elif zip_is == "away":
        Path(store.dir).rename(tmp_path / "unplugged")
    res = backup.restore(b.path, places, tmp_path / "b")
    lib = Library(lib.root)  # noqa: F811
    if zip_is == "away":
        (tmp_path / "unplugged").rename(store.dir)
    r = S.read_record(e)
    v2_here = (e / "source").is_dir() and (e / "source" / "main.tscn").read_text() == "version 2"
    if zip_is == "good":
        assert r["archive"] == v1.name and not (e / "source").exists()
        assert here != "zip" or list(S.leftovers(lib, store).unneeded) == [v2.name]
    elif here == "source":
        assert v2_here and bool(r) == (zip_is == "away")
    elif here == "zip":
        assert r["archive"] == v2.name and usable(lib, store, rec)
    elif zip_is == "gone":
        assert not r and res.no_original == [rec.title]
    else:                                            # nothing to lose here; it can't be told, or not cheaply
        assert r["archive"] == v1.name
    assert here != "nothing" and usable(lib, store, rec) or here == "nothing"
    if here != "nothing":
        S.move_out(lib, store)
        assert S.move_back(lib).moved == [rec.id]


def test_a_backup_from_another_pc_shares_the_zip(lib, store, places, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    b = complete(places, tmp_path)
    pc2 = Library(tmp_path / "pc2")
    backup.restore(b.path, backup.Places.current(pc2.root), tmp_path / "b")
    pc2 = Library(pc2.root)
    assert usable(pc2, store, rec) and S.unnoted(pc2) is None
    assert S.move_back(pc2).moved == [rec.id]
    assert usable(lib, store, rec) and S.move_back(lib).moved == [rec.id]


def test_a_backup_from_before_the_move_brings_the_files(lib, store, places, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    want = snap(lib.entry_dir(rec.id) / "source")
    b = complete(places, tmp_path)
    S.move_out(lib, store)
    backup.restore(b.path, places, tmp_path / "b")
    assert {k: v and v[0] for k, v in snap(lib.entry_dir(rec.id) / "source").items()} == {
        k: v and v[0] for k, v in want.items() if k != "empty"}
    again = Library(lib.root)
    assert not S.read_record(lib.entry_dir(rec.id))
    S.move_out(again, store)
    assert usable(again, store, rec)


def test_the_backups_disk_is_away_and_this_pcs_zip_is_gone(lib, store, places, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    b = complete(places, tmp_path)
    S.move_back(lib)
    two = S.setup(str(tmp_path / "disk2"))
    S.move_out(lib, two)
    archive(lib, two, rec).unlink()
    Path(store.dir).rename(tmp_path / "unplugged")
    res = backup.restore(b.path, places, tmp_path / "b")
    (tmp_path / "unplugged").rename(store.dir)
    assert not res.no_original and usable(Library(lib.root), store, rec)


def test_the_button_can_take_a_backups_zip_too(lib, store, places, tmp_path):  # noqa: F811
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    b = complete(places, tmp_path)
    S.move_back(lib)
    assert tidy(lib, store, backups=True) == 1 and zips(store) == []
    shutil.rmtree(lib.entry_dir(rec.id) / "source")
    assert backup.restore(b.path, places, tmp_path / "b").no_original == [rec.title]


def test_a_restore_that_fails_changes_nothing(lib, store, places, tmp_path, monkeypatch):  # noqa: F811
    rec = add(lib, tmp_path)
    S.move_out(lib, store)
    b = complete(places, tmp_path)
    S.move_back(lib)
    (lib.entry_dir(rec.id) / "source" / "main.tscn").write_text("version 2")
    want = snap(lib.entry_dir(rec.id))
    monkeypatch.setattr(backup.SwapJournal, "commit", lambda _s: (_ for _ in ()).throw(OSError(5, "broken")))
    with pytest.raises(Exception, match="Nothing was changed"):
        backup.restore(b.path, places, tmp_path / "b")
    assert snap(lib.entry_dir(rec.id)) == want and not (lib.root / "tmp" / S.LOCK).exists()
    assert S.move_out(lib, store).moved == [rec.id]
