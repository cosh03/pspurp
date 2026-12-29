"""The app dies (killed, power cut), or this PC runs out of room, after a sync or a restore prepared the saves on this PC
and before the PSP has them (ShadowCard.changing): the shadow card must not take them for the PSP's.

"Killed" is a copy of the library folder made at that moment, put back and opened again."""
import json
import os
import shutil

import pytest

from pspurp.core import save_pushes, saves, sync_core, twoway
from pspurp.core.errors import PSPURPError
from pspurp.core.pending import PendingChanges
from pspurp.core.shadow import CHANGING, ShadowCard
from test_save_pushes import FULL, NAMES, broken, full, restore_breaks_off, there, wipe
from test_two_psps import CID, NOW, t  # noqa: F401 (t: fixture)

LATE = {n: f"late-{i}".encode() for i, n in enumerate(NAMES)}           # (as long as FULL's)
OTHER = {n: f"bbbb-{i}".encode() for i, n in enumerate(NAMES)}



def put_all(t, n, files, age):
    for i, (name, data) in enumerate(files.items()):
        t.put(n, data, age - i, name)


def late(t):
    """A played on after ``full``; returns the backup of FULL."""
    first = saves.list_backups(t.lib, t.gid)[0].id
    put_all(t, "A", LATE, 50)
    t.plug("A")
    t.sync()
    return first


def restore(t, backup):
    with t.m.card_session() as lc:
        saves.restore_backup(t.lib, t.gid, backup, lc, overwrite=True)


def shadow_of(t, n="A"):
    return sync_core.shadow_for(t.lib, CID[n])


def index_of(t):
    return json.loads(shadow_of(t).meta_path.read_text(encoding="utf-8"))


def killed(t, tmp_path, monkeypatch, where, act):
    """``act()``, and the app is gone when it comes to ``where``: "prepared" (the changes are known, nothing else is
    done), "replay" (right before the first byte), "arrived" (the PSP has it, the shadow hasn't been told) or
    "committed" (it has, what failed isn't read back yet)."""
    root, snap = t.lib.root, tmp_path / "snap"
    name = {"prepared": "diff", "replay": "replay"}.get(where, "commit")
    real = getattr(ShadowCard, name)
    done = []

    def die(self, *a, **k):
        if done:
            return real(self, *a, **k)
        done.append(1)
        if where in ("prepared", "committed"):
            real(self, *a, **k)
        shutil.copytree(root, snap, symlinks=True)
        raise PSPURPError("killed")
    psp = there(t)
    with monkeypatch.context() as m:
        m.setattr(ShadowCard, name, die)
        try:
            act()
        except PSPURPError:
            pass
        t.idle()                                        # (its worker still writes into the folder that goes)
        t.unplug()
        t.idle()
        t.m.close()
    assert done and (there(t) == psp or name == "commit")
    shutil.rmtree(root)
    shutil.copytree(snap, root, symlinks=True)
    t.m = PendingChanges(t.lib, t.st)


def backups(t):
    return {b.id: {f: (b.path / f).read_bytes() for f in b.files} for b in saves.list_backups(t.lib, t.gid)}


def shadow_is_true(t, n="A"):
    """Every real file of the shadow is the PSP's, and nothing is missing or extra."""
    sh, root = shadow_of(t, n), t.root[n]
    assert sh.trusted and CHANGING not in sh.meta
    link = {"PSP/PSPURP/xfer-journal.bin"}               # (the link's own, comes and goes)
    for rel, e in sh.entries.items():
        if rel in link:
            continue
        assert (root / rel).stat().st_size == sh.path(rel).stat().st_size, rel
        if e[3]:
            assert (root / rel).read_bytes() == sh.path(rel).read_bytes(), rel
    here = {p.relative_to(sh.card_root).as_posix() for p in sh.card_root.rglob("*") if p.is_file()}
    assert here - link == set(sh.entries) - link


@pytest.mark.parametrize("start", ["wiped", "sync", "restore", "restore-nothing"])
@pytest.mark.parametrize("where", ["prepared", "replay"])
@pytest.mark.parametrize("usb", [False, True])
def test_killed_before_the_saves_went(t, tmp_path, monkeypatch, start, where, usb):
    """The sync that puts the library's saves on the PSP (the first one, or one that finishes a broken-off copy): they
    still go, and no backup is a set the PSP never had."""
    full(t)
    if start == "wiped":
        wipe(t)
    elif start == "sync":
        wipe(t)
        broken(t, monkeypatch, ("link", NAMES[1]))
    else:
        first = late(t)
        restore_breaks_off(t, monkeypatch, first, ("cable", 0) if start == "restore-nothing" else ("link", NAMES[1]))
    t.plug("A", usb=usb)
    assert t.row().selected
    known = backups(t)
    killed(t, tmp_path, monkeypatch, where, lambda: t.sync(ok=False))
    assert index_of(t)[CHANGING] and not shadow_of(t).verified
    for _ in range(2):
        t.plug("A", verify=False, usb=usb)
        t.sync()
        assert there(t) == FULL
        shadow_is_true(t)
    assert not save_pushes.load(t.lib, CID["A"])
    assert all(b == FULL for i, b in backups(t).items() if i not in known)


@pytest.mark.parametrize("cable", [None, 3, 12])
@pytest.mark.parametrize("where", ["arrived", "committed"])
@pytest.mark.parametrize("start", ["sync", "restore"])
def test_killed_when_some_or_all_of_it_is_there(t, tmp_path, monkeypatch, cable, where, start):
    """Killed after the copy, a whole one or one the cable broke off, before it is read back."""
    full(t)
    first = late(t) if start == "restore" else wipe(t)
    known = backups(t)

    def act():
        restore(t, first) if start == "restore" else t.sync(ok=False)
        raise PSPURPError("over")
    if cable is None:
        t.plug("A")
        killed(t, tmp_path, monkeypatch, where, act)
        assert there(t) == FULL
    else:
        inner = []

        def cut():
            inner.append(1)
            act()
        killed(t, tmp_path, monkeypatch, where, lambda: broken(t, monkeypatch, ("cable", cable), cut))
        assert inner and there(t) != FULL
    for _ in range(2):
        t.plug("A", verify=False)
        t.sync()
        assert there(t) == FULL
        shadow_is_true(t)
    assert all(b == FULL for i, b in backups(t).items() if i not in known)


@pytest.mark.parametrize("played", [False, True])
@pytest.mark.parametrize("where", ["prepared", "replay"])
@pytest.mark.parametrize("usb", [False, True])
def test_killed_after_a_tick(t, tmp_path, monkeypatch, played, where, usb):
    """The other PSP's saves, ticked, never came: this PSP's own stay its progress, also when he plays on."""
    put_all(t, "A", FULL, 5000)
    t.plug("A")
    t.sync()
    put_all(t, "B", OTHER, 100)
    t.plug("B")
    t.sync()
    t.plug("A", usb=usb)
    if t.row() is None:
        t.sync()
        t.plug("A", usb=usb)
    t.m.set_selected(t.row().key, True)
    known = backups(t)
    killed(t, tmp_path, monkeypatch, where, lambda: t.sync(ok=False))
    want = dict(FULL)
    if played:
        t.put("A", b"slot-2!", 10, NAMES[1])
        want[NAMES[1]] = b"slot-2!"
    for _ in range(2):
        t.plug("A", verify=False, usb=usb)
        t.sync()
        shadow_is_true(t)
        assert there(t) in ((want,) if played or where == "prepared" else (want, OTHER))
    assert all(b in (want, FULL, OTHER) for i, b in backups(t).items() if i not in known)
    if played:
        assert want in backups(t).values()


@pytest.mark.parametrize("where", ["prepared", "replay"])
@pytest.mark.parametrize("usb", [False, True])
def test_killed_in_a_restore(t, tmp_path, monkeypatch, where, usb):
    """Before the record of it is written the restore never was; after that the next sync finishes it."""
    full(t)
    first = late(t)
    t.plug("A", usb=usb)
    known = backups(t)
    killed(t, tmp_path, monkeypatch, where, lambda: restore(t, first))
    assert index_of(t)[CHANGING]
    end = LATE if where == "prepared" else FULL
    for _ in range(2):
        t.plug("A", verify=False, usb=usb)
        t.sync()
        assert there(t) == end
        shadow_is_true(t)
    assert all(b == end for i, b in backups(t).items() if i not in known)


@pytest.mark.parametrize("usb", [False, True])
def test_killed_while_a_game_was_to_go(t, tmp_path, monkeypatch, usb):
    """Files the preparation removed from the shadow are still on the PSP."""
    full(t)
    t.plug("A", usb=usb)
    key = next(g.key for g in t.m.on_psp if "Alpha" in g.title)
    assert t.m.request_removal([key], keep_saves=False, card=t.m.card_key())
    killed(t, tmp_path, monkeypatch, "replay", lambda: t.sync(ok=False))
    assert not shadow_of(t).path(t.dir("A").relative_to(t.root["A"]).as_posix() + "/" + NAMES[0]).exists()
    t.plug("A", verify=False, usb=usb)
    shadow_is_true(t)
    assert any("Alpha" in g.title for g in t.m.on_psp)
    t.sync()
    assert there(t) == FULL


@pytest.mark.parametrize("n", [0, 1, 2])
@pytest.mark.parametrize("again", ["sync", "plug", "restore"])
@pytest.mark.parametrize("usb", [False, True])
def test_no_room_here_for_a_restore(t, monkeypatch, n, again, usb):
    """The restore stops on this PC after ``n`` files, nothing went to the PSP: the half set is nobody's backup."""
    full(t)
    first = late(t)
    t.plug("A", usb=usb)
    known, real = backups(t), saves._write_saves

    def fills_up(b, cg):
        files, b.files = b.files, b.files[:n]
        real(b, cg)
        b.files = files
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as m, pytest.raises((OSError, PSPURPError)):
        m.setattr(saves, "_write_saves", fills_up)
        restore(t, first)
    assert there(t) == LATE
    t.idle()
    shadow_is_true(t)                                   # (read again by itself, while the PSP is there)
    assert t.row() is None or not t.row().selected
    if again == "plug":
        t.plug("A", verify=False, usb=usb)
    elif again == "restore":
        restore(t, first)
    end = FULL if again == "restore" else LATE
    for _ in range(2):
        t.sync()
        assert there(t) == end
    assert all(b == end for i, b in backups(t).items() if i not in known)


@pytest.mark.parametrize("usb", [False, True])
def test_an_error_while_preparing(t, monkeypatch, usb):
    """The same app goes on after it: the next sync starts from what the PSP has."""
    full(t)
    wipe(t)
    t.plug("A", usb=usb)
    known = backups(t)
    with monkeypatch.context() as m:
        def fail(*a, **k):
            raise OSError(28, "No space left on device")
        m.setattr(ShadowCard, "diff", fail)
        assert t.sync(ok=False).failed
    assert there(t) == {}
    shadow_is_true(t)
    t.sync()
    assert there(t) == FULL and backups(t).keys() == known.keys()


def test_no_room_for_the_mark(t, monkeypatch):
    """Without the mark on the disk nothing is prepared."""
    full(t)
    wipe(t)
    t.plug("A")
    real = ShadowCard.save

    def save(self, flush=False):
        if flush:
            raise OSError(28, "No space left on device")
        real(self)
    with monkeypatch.context() as m:
        m.setattr(ShadowCard, "save", save)
        m.setattr(twoway, "run_two_way", None)
        assert "Nothing was changed" in t.sync(ok=False).failed["Sync"]
    assert there(t) == {}
    shadow_is_true(t)
    t.sync()
    assert there(t) == FULL


@pytest.mark.parametrize("usb", [False, True])
def test_a_library_without_the_mark(t, monkeypatch, usb):
    """One written by an older version, or closed after a sync that ended: no check more than before."""
    full(t)
    t.unplug()
    t.m.close()
    assert CHANGING not in index_of(t) and shadow_of(t).trusted
    t.m = PendingChanges(t.lib, t.st)
    with monkeypatch.context() as m:
        m.setattr(ShadowCard, "_drop_ahead", None)
        if not usb:                                     # (USB drive mode reads the whole stick at each start)
            m.setattr(ShadowCard, "check", None)
        t.plug("A", verify=False, usb=usb)
        put_all(t, "A", LATE, 50)
    t.plug("A", usb=usb)
    t.sync()
    assert there(t) == LATE and LATE in backups(t).values()
    shadow_is_true(t)


def test_only_what_ran_ahead_is_fetched(t, tmp_path, monkeypatch):
    """After a crash the whole stick is listed, but only the files the preparation changed are read."""
    full(t)
    wipe(t)
    t.plug("A")
    killed(t, tmp_path, monkeypatch, "replay", lambda: t.sync(ok=False))
    sh, before = shadow_of(t), set(shadow_of(t).entries)
    changed = {r for r in before if sh.path(r).is_file() and sh.entries[r][3]
               and sh.path(r).read_bytes() != (t.root["A"] / r).read_bytes()}
    got, real = [], ShadowCard._pull
    with monkeypatch.context() as m:
        m.setattr(ShadowCard, "_pull", lambda self, fs, rels, *a, **k: (got.extend(rels), real(self, fs, rels, *a, **k))[1])
        t.plug("A", verify=False)
    shadow_is_true(t)
    assert changed and changed <= set(got) and not (set(got) & before) - changed, got


def dies_in_a_backup(t, tmp_path, monkeypatch, n, act):
    """``act()``, and the app is gone when a backup has ``n`` of its files."""
    root, snap, real, copied = t.lib.root, tmp_path / "snap", saves._set_date, []

    def die(p, turned):
        real(p, turned)
        if "convert-saves-" not in str(p):              # (a save on its way to the PSP)
            return
        copied.append(p)
        if len(copied) == n:
            shutil.copytree(root, snap, symlinks=True)
            raise PSPURPError("killed")
    with monkeypatch.context() as m:
        m.setattr(saves, "_set_date", die)
        try:
            act()
        except PSPURPError:
            pass
        t.idle()
        t.unplug()
        t.idle()
        t.m.close()
    assert len(copied) >= n
    shutil.rmtree(root)
    shutil.copytree(snap, root, symlinks=True)
    t.m = PendingChanges(t.lib, t.st)


def left_over(t):
    return [p for p in t.lib.entry_dir(t.gid).iterdir() if p.name.startswith("convert-")]


@pytest.mark.parametrize("n", [1, 2, 3])
@pytest.mark.parametrize("how", ["backup", "sync", "restored"])
@pytest.mark.parametrize("usb", [False, True])
def test_killed_while_a_backup_is_written(t, tmp_path, monkeypatch, n, how, usb):
    """Half a backup is never one: not listed, not offered, not restored. What it was of is backed up again."""
    full(t)
    if how == "restored":
        first = late(t)
        end = FULL
    else:
        put_all(t, "A", LATE, 50)
        end = LATE
    t.plug("A", usb=usb)
    known = backups(t)

    def act():
        if how == "sync":
            t.sync(ok=False)
        elif how == "restored":
            restore(t, first)
        else:
            with t.m.card_session() as lc:
                saves.backup_saves(t.lib, t.gid, lc)
    dies_in_a_backup(t, tmp_path, monkeypatch, n, act)
    assert left_over(t) and backups(t) == known
    for _ in range(2):
        t.plug("A", verify=False, usb=usb)
        t.sync()
        assert there(t) == end
        shadow_is_true(t)
    assert all(b == end for i, b in backups(t).items() if i not in known) and end in backups(t).values()


def test_a_backup_that_was_left_goes_only_when_nobody_writes_it(t, tmp_path, monkeypatch):
    from pspurp.core import workdirs
    from pspurp.core.library import Library
    full(t)
    put_all(t, "A", LATE, 50)
    t.plug("A")
    dies_in_a_backup(t, tmp_path, monkeypatch, 1, lambda: t.sync(ok=False))
    known, (d,) = backups(t), left_over(t)
    lock = d / workdirs.LOCK
    Library(t.lib.root)
    assert d.exists()                                   # (just made: another PSPURP may be about to lock it)
    old = lock.stat().st_mtime - 3600
    f = open(lock, "r+b")
    assert workdirs._try_lock(f)
    os.utime(lock, (old, old))
    Library(t.lib.root)
    assert d.exists()                                   # (a running one's)
    f.close()
    os.utime(lock, (old, old))
    Library(t.lib.root)
    assert not d.exists() and backups(t) == known


@pytest.mark.parametrize("usb", [False, True])
def test_a_backup_that_cannot_be_finished_leaves_nothing(t, monkeypatch, usb):
    full(t)
    put_all(t, "A", LATE, 50)
    t.plug("A", usb=usb)
    known = backups(t)

    def no_room(*a, **k):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as m, pytest.raises((OSError, PSPURPError)):
        m.setattr(saves, "replace_retry", no_room)
        with t.m.card_session() as lc:
            saves.backup_saves(t.lib, t.gid, lc)
    assert backups(t) == known and not left_over(t)
