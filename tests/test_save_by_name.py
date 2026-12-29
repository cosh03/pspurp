"""A save the PSP has and its file list leaves out (a read error ends the listing early, pspurp-link says "ok"): asked for
by name before anything goes over it. The real PendingChanges over the link protocol, against FakePsp."""
import os
import shutil
import time

import pytest

from pspurp.core import psplink_transfer as pt, pspurp, save_origin, saves, shadow as shadowmod
from pspurp.core.psplink_fake import FakePsp
from pspurp.core.shadow import Op, Ops, may_hold_saves, plan_writes
from test_card_read_errors import EIO, NEW, World, fails, w  # noqa: F401 - fixture

T = time.time()


def backup(w, data=b"old-progress", age=7200, name="20260101-120000"):
    p = w.lib.saves_dir(w.a.id) / name / "Save01.lsd"
    p.parent.mkdir(parents=True)
    p.write_bytes(data)
    os.utime(p, (T - age,) * 2)


def own(w):                                    # the name of a backup this very PSP wrote
    return "20990101-120000-card-" + save_origin.card_of(w.m._shadow.card_root)


def save(w, data=NEW, age=60):
    p = w.folder(pspurp.card_id(w.a.id)) / "Save01.lsd"
    p.write_bytes(data)
    os.utime(p, (T - age,) * 2)
    return p


ENTRY = FakePsp._entry


@pytest.fixture(autouse=True)
def whole_lists():
    yield
    FakePsp._entry = ENTRY


def hide(name="Save01.lsd", times=None):
    """The PSP's listings leave this file out (``times``: only so often); asked by name it is there."""
    hits = []

    def entry(self, seq, st, isdir, size, mt, crc, n):
        if name in n and not n.startswith("ms0:") and (times is None or len(hits) < times):
            hits.append(n)
            return None
        return ENTRY(self, seq, st, isdir, size, mt, crc, n)
    FakePsp._entry = entry
    return lambda: setattr(FakePsp, "_entry", ENTRY)


def in_library(w, data):
    return any((b.path / f).read_bytes() == data for b in saves.list_backups(w.lib, w.a.id) for f in b.files)


def known(w):
    return [r for r in w.m._shadow.entries if r.endswith("Save01.lsd")]


@pytest.mark.parametrize("first", [False, True])
def test_a_newer_save_the_list_left_out_once(w, first):
    """The PC would have put its older save there: the PSP's comes into the library instead, in the same sync."""
    sv = save(w)
    backup(w)
    show = hide()
    if first:                                                  # a card this PC has never read
        w.m.link_disconnected()
        shutil.rmtree(w.lib.root / "psp-shadow")
        w.m._shadow = None
        w.link()
    w.changed()
    assert not known(w)
    real, seen = w.fake._cmd, []

    def cmd(typ, flags, seq, pl):                              # the listing is whole again once it was asked by name
        if typ == pt.T_STAT and b"Save01.lsd" in pl:
            seen.append(1)
            show()
        return real(typ, flags, seq, pl)
    w.fake._cmd = cmd
    out = w.sync()
    assert seen and sv.read_bytes() == NEW and in_library(w, NEW) and in_library(w, b"old-progress")
    assert not out.failed and any("has its own saves" in d for d in out.done)
    w.sync()
    assert sv.read_bytes() == NEW


def test_the_list_never_gets_whole(w):
    sv = save(w)
    backup(w)
    show = hide()
    w.changed()
    out = w.sync()
    assert sv.read_bytes() == NEW and "Alpha Game" in out.failed and "incomplete" in out.failed["Alpha Game"]
    for _ in range(3):                                         # it is known now: the usual rules
        w.sync()
        assert sv.read_bytes() == NEW
    show()
    w.sync()
    assert in_library(w, NEW) and not w.m.last_outcome.failed
    w.syncs_well()


def test_a_first_look_at_the_card_that_misses_a_whole_game(w):
    """Its folder is read by itself then: its save goes to the PC, and it doesn't leave the launcher's list meanwhile."""
    sv = save(w)
    backup(w)
    gid = pspurp.card_id(w.a.id)
    hide(gid + "/")
    w.m.link_disconnected()
    shutil.rmtree(w.lib.root / "psp-shadow")
    w.m._shadow = None
    w.link()
    w.changed()
    before = w.ids()
    w.sync()
    assert sv.read_bytes() == NEW and w.ids() == before and in_library(w, NEW)
    FakePsp._entry = ENTRY
    w.sync()
    assert sv.read_bytes() == NEW and in_library(w, NEW) and w.ids() == before
    w.syncs_well()


@pytest.mark.parametrize("typ", [pt.T_STAT, pt.T_GET])
def test_it_cannot_be_asked_for(w, typ):
    """The question itself ends in a read error: the game is left alone and named."""
    sv = save(w)
    backup(w)
    show = hide()
    w.changed()
    hits = fails(w, typ, EIO, "Save01.lsd")
    if typ == pt.T_STAT:                                       # (then the file can't be fetched either)
        one = w.fault
        fails(w, pt.T_GET, EIO, "Save01.lsd", hits)
        two = w.fault
        w.fault = lambda *a: one(*a) or two(*a)
    out = w.sync()
    assert hits and sv.read_bytes() == NEW and "Alpha Game" in out.failed
    w.fault = None
    show()
    w.sync()
    assert sv.read_bytes() == NEW and in_library(w, NEW)
    w.syncs_well()


def test_an_older_save_there_stays_and_comes_to_the_pc(w):
    """The dates don't tell which one is right (the PSP's clock may have fallen back): core/save_origin.py."""
    sv = save(w, b"older-on-the-psp", 9000)
    backup(w, b"newer-on-the-pc", 60, own(w))
    hide(times=1)
    w.changed()
    w.check()
    w.sync()
    w.sync()
    assert sv.read_bytes() == b"older-on-the-psp" and in_library(w, b"older-on-the-psp") and in_library(w, b"newer-on-the-pc")


def test_a_save_that_changed_since_the_card_was_read(w):
    """The card copy knows an older one (no journal line told of the change)."""
    sv = save(w, b"the-one-the-pc-knows", 90000)
    w.check()
    backup(w, b"newer-than-that", 7200, own(w))
    w.changed()
    save(w)
    w.sync()
    assert sv.read_bytes() == NEW
    w.sync()
    assert sv.read_bytes() == NEW and in_library(w, NEW)


def test_nothing_there_costs_one_question(w):
    backup(w)
    w.changed()
    n = []
    w.fault = lambda f, typ, seq, pl: typ == pt.T_STAT and b"Save01.lsd" in pl and b"state.txt" in pl and n.append(1)
    w.sync()
    assert (w.folder(pspurp.card_id(w.a.id)) / "Save01.lsd").read_bytes() == b"old-progress" and len(n) == 1


def test_a_restore_over_a_save_the_list_left_out(w):
    sv = save(w)
    backup(w)
    hide(times=1)
    w.changed()
    b = saves.list_backups(w.lib, w.a.id)[0]
    with w.m.card_session() as lc:
        with pytest.raises(saves.SavesConflict):
            saves.restore_backup(w.lib, w.a.id, b.id, lc)
        assert sv.read_bytes() == NEW
        saves.restore_backup(w.lib, w.a.id, b.id, lc, overwrite=True)
    assert sv.read_bytes() == b"old-progress" and in_library(w, NEW)


def test_a_removed_games_save_is_asked_for_by_its_usual_name(w, monkeypatch):
    """No backup names it: it is fetched and backed up first (tests/test_two_psps.py: what can't be asked for)."""
    monkeypatch.setattr(shadowmod, "TRASH_MIN_FILES", 1)
    gid = pspurp.card_id(w.a.id)
    state = w.card / "PSP/GAME/PSPURP/state.txt"
    state.write_text(f"stver=2\nlast={gid}\nplayed={gid} 1766900000\n")
    sv = save(w)
    show = hide()
    w.check()
    assert not known(w)
    w.m.request_removal([w.rel(sv.parent)], keep_saves=False)
    w.idle()
    w.sync()
    assert sv.exists() and (sv.parent / "RPG_RT.ldb").exists() and "incomplete" in w.m.last_outcome.failed["Alpha Game"]
    show()                                                     # (it waits for a list that names everything)
    w.sync()
    for _ in range(3):
        w.idle()
    assert in_library(w, NEW) and not sv.exists() and not (sv.parent / "RPG_RT.ldb").exists()


@pytest.mark.parametrize("folder", ["PSP/GAME/PSPURP/games/abc", "PSP/GAME/Alpha"])
def test_a_game_folder_is_never_swapped_whole(folder):
    ops = Ops(pushes=[Op("push", folder + "/a", size=1), Op("push", folder + "/b", size=1)],
              finals=[Op("push", folder + "/pspurp.json", size=1)])
    entries = {folder + "/" + n: [1, 0, "", True] for n in ("a", "b", "pspurp.json")}
    wp = plan_writes(ops, entries, lambda r: False, True)
    assert wp.installs == [] and len(wp.pushes) == 2
    ops.mkdirs = [Op("mkdir", folder)]                          # (a new game goes whole as ever)
    assert [i[0] for i in plan_writes(ops, {}, lambda r: False, True).installs] == [folder]


@pytest.mark.parametrize("f, may", [("games/abc", True), ("games/abc/save", True), ("games/abc/saves/slot1", True),
                                    ("games/abc/cdata", True), ("players/pico8", True), ("players/pico8/cdata", True),
                                    ("games", True), ("games/abc/CharSet", False), ("games/abc/game/images", False),
                                    ("players/godot/rt", False)])
def test_which_folders_may_hold_a_save_nobody_knows(f, may):
    assert may_hold_saves("PSP/GAME/PSPURP/" + f) == may and may_hold_saves("PSP/GAME/CAT_a/PSPURP/" + f) == may
    if f.startswith("games/"):
        assert may_hold_saves("PSP/GAME/" + f[6:]) == may
