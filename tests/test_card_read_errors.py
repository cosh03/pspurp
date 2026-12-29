"""A card file, folder or listing that can't be read is never "not there" (#823): no game leaves the launcher's list,
no older save goes over a newer one, and the user is told what was left alone.

The real PendingChanges over the real link protocol (FakePsp) or a mounted folder, with faults put in between."""
import errno
import json
import os
import shutil
import socket
import time

import pytest

from pspurp.core import cardfs, pending, psplink_transfer as pt, pspurp, saves, wifi_link
from pspurp.core.errors import PSPURPError
from pspurp.core.importer import import_game
from pspurp.core.link_state import parse_journal
from pspurp.core.pending import PendingChanges
from pspurp.core.psplink_fake import FakePsp
from pspurp.core.settings import Layout, Settings
from pspurp.core.shadow import CHECKED_FIX
from test_pending import hello, jline, journal_text
from test_twoway import game_src

EIO = 0x80010005
CID = "0123456789abcdef"
NEW = b"NEW-PROGRESS-40-hours"


class World:
    """Two games in the launcher's list: Alpha (also in the library) and Beta (only on the PSP)."""

    def __init__(self, lib, card, tmp):
        self.lib, self.card, self.tmp = lib, card, tmp
        self.a = import_game(game_src(tmp / "s/Alpha", "Alpha Game"), lib)
        b = import_game(game_src(tmp / "s/Beta", "Beta Game"), lib)
        (card / "PSP/GAME").mkdir(parents=True, exist_ok=True)
        (card / "PSP/PSPURP").mkdir(parents=True, exist_ok=True)
        (card / "PSP/PSPURP/card-id.txt").write_text(CID)
        st = Settings()
        st.layout, st.home_menu = Layout.PSPURP, None
        self.m = PendingChanges(lib, st)
        self.fault = None
        self.link()
        self.sync()
        self.launcher_restarts()
        self.sync()
        self.beta = pspurp.card_id(b.id)
        lib.remove(b.id)
        self.changed()
        self.sync()
        assert self.ids() == {self.beta, pspurp.card_id(self.a.id)}

    def link(self, journal=None, **kw):
        self.fake = FakePsp(self.card)
        real = self.fake._cmd
        self.fake._cmd = lambda typ, flags, seq, pl: bool(self.fault and self.fault(self.fake, typ, seq, pl)) or \
            real(typ, flags, seq, pl)
        self.t = pt.PspTransfer.connect(self.fake.connector)
        self.fs = cardfs.link_cardfs(self.t)
        self.m.link_connected(self.fs, hello(running="launcher", card_id=CID, **kw),
                              journal=parse_journal(journal or journal_text()))
        self.idle()

    def relink(self):
        self.m.link_disconnected()
        self.link()

    def idle(self):
        assert self.m.wait_idle(90)

    def check(self):
        self.m.verify_now()
        self.idle()

    def changed(self):
        self.m.library_changed()
        self.idle()

    def sync(self):
        self.m.sync()
        self.idle()
        return self.m.last_outcome

    def add(self, name="Gamma Game"):
        g = import_game(game_src(self.tmp / "s" / name, name), self.lib)
        self.changed()
        return g

    def launcher_restarts(self):
        """The launcher applies its waiting update at its next start."""
        pend = self.card / "PSP/PSPURP/pending"
        if pend.is_dir():
            for f in list(pend.iterdir()):
                os.replace(f, self.card / "PSP/GAME/PSPURP" / f.name)
            shutil.rmtree(pend)
            self.relink()

    def ids(self):
        f = next(iter(self.card.rglob("index.json")))
        return {g["id"] for g in json.loads(f.read_text())["games"]}

    def folder(self, gid):
        return self.card / "PSP/GAME/PSPURP/games" / gid

    def rel(self, p):
        return p.relative_to(self.card).as_posix()

    def syncs_well(self):
        """The fault is over: a new game goes on, and no game leaves the launcher's list."""
        self.fault = None
        g = self.add()
        before = self.ids()
        for _ in range(4):
            self.sync()
            self.launcher_restarts()
            assert before <= self.ids(), "games lost from the launcher's list"
        assert pspurp.card_id(g.id) in self.ids()

    def forget_shadow(self):
        """A new PC: the first check of this card."""
        self.m.link_disconnected()
        shutil.rmtree(self.m._shadow.root)
        self.m._shadow = None

    def save_setup(self):
        """Alpha: a backup of an older save on this PC, a newer save on the card. The save's card path."""
        sv = self.folder(pspurp.card_id(self.a.id)) / "Save01.lsd"
        sv.write_bytes(b"old-progress")
        os.utime(sv, (time.time() - 7200,) * 2)
        self.check()
        self.sync()
        assert saves.list_backups(self.lib, self.a.id)
        sv.write_bytes(NEW)
        return sv


@pytest.fixture
def w(lib, card, tmp_path):
    x = World(lib, card, tmp_path)
    yield x
    x.fault = None
    x.m.close()
    x.t.close()


def fails(w, typ, status=EIO, path="", hits=None):
    """The PSP answers ``status`` to these requests (``path``: only to those about it)."""
    hits = [] if hits is None else hits

    def fault(f, t, seq, pl):
        if t != typ or path.encode() not in pl:
            return False
        hits.append(1)
        if typ == pt.T_STAT:
            ps = [pt.names.from_psp_bytes(x) for x in pl.split(b"\0") if x]
            for p in ps:
                f._entry(seq, status, False, 0, 0, 0, p)
            f._msg(pt.R_DONE, seq, pt._DONE.pack(0, len(ps)))
        elif typ == pt.T_MANIFEST:
            f._msg(pt.R_DONE, seq, pt._DONE.pack(pt.s32(status), 0))
        else:
            f._msg(pt.R_DATA, seq, pt._DATA.pack(pt.s32(status), 0, 0))
            f._result(seq, status, 0, 0, "ms0:/" + path)
        return True
    w.fault = fault
    return hits


def drops(w, typ, hits):
    """The cable goes at the first of these requests."""
    def fault(f, t, seq, pl):
        if t != typ:
            return False
        hits.append(1)
        if typ == pt.T_MANIFEST:
            f._entry(seq, 0, True, 0, 0, 0, "GAME")
        w.t._w.sock.shutdown(socket.SHUT_RDWR)
        raise ConnectionResetError
    w.fault = fault


# ---- the link: listing, stat, fetch --------------------------------------------------------------------------------
@pytest.mark.parametrize("typ", [pt.T_STAT, pt.T_MANIFEST])
def test_an_io_error_in_the_check_changes_nothing_and_is_told(w, typ):
    before = dict(w.m._shadow.entries)
    hits = fails(w, typ)
    w.check()
    assert hits and w.m._shadow.entries == before and not w.m._shadow.trusted      # still due
    assert w.m.health.kind == "warn"
    assert w.m.health.text.startswith("Couldn't read the memory stick (memory stick I/O error (80010005)). Nothing was")
    w.fault = None
    w.check()
    assert w.m._shadow.trusted and "Couldn't" not in w.m.health.text
    w.syncs_well()


def test_a_sync_whose_check_fails_says_so_in_plain_words(w):
    fails(w, pt.T_MANIFEST)
    w.check()
    out = w.sync()
    assert out.failed["Sync"].startswith("Couldn't read the memory stick (") and not out.written
    assert "manifest" not in out.failed["Sync"]


def test_the_cable_goes_in_the_middle_of_the_listing(w):
    hits = []
    before = dict(w.m._shadow.entries)
    drops(w, pt.T_MANIFEST, hits)
    w.check()
    assert hits and w.m._shadow.entries == before
    assert "the connection to the PSP dropped" in w.m.health.text
    w.fault = None
    w.relink()
    w.syncs_well()


def test_the_cable_goes_while_files_are_fetched(w):
    """Another PC put a game on the card; the check by hand finds it and the cable goes: that check is still due."""
    new = w.folder("aaaaaaaaaaaa")
    shutil.copytree(w.folder(w.beta), new)
    m = json.loads((new / "pspurp.json").read_text())
    (new / "pspurp.json").write_text(json.dumps({**m, "game_id": "aaaaaaaaaaaa", "title": "From another PC"}))
    hits = []
    drops(w, pt.T_GET, hits)
    w.check()
    assert hits and not w.m._shadow.trusted
    w.fault = None
    w.relink()
    assert w.rel(new / "pspurp.json") in w.m._shadow.entries
    w.add()
    w.sync()
    w.sync()
    assert "aaaaaaaaaaaa" in w.ids()


def test_a_drop_while_the_journal_is_applied_asks_for_a_full_check(w):
    sv = w.save_setup()
    hits = []
    drops(w, pt.T_GET, hits)
    w.m.link_hello(hello(running="launcher", card_id=CID, journal_seq=1))
    w.m.link_journal(parse_journal(journal_text(
        jline(1, "save", game=w.a.id, path="ms0:/" + w.rel(sv), change="changed", size=len(NEW)))))
    w.idle()
    assert hits and not w.m._shadow.trusted


def test_a_list_the_psp_cut_short(w):
    """An sceIoDread error ends a folder's listing and the PSP still says ok: what is missing is asked for by name."""
    real, hits = w.fake._entry, []

    def entry(seq, st, isdir, size, mt, crc, name):
        if f"games/{w.beta}" in name and not name.startswith("ms0:"):
            hits.append(name)
            return None
        return real(seq, st, isdir, size, mt, crc, name)
    before = dict(w.m._shadow.entries)
    w.fake._entry = entry
    w.check()
    assert hits and w.m._shadow.entries == before and "incomplete" in w.m.health.text
    w.fake._entry = real
    w.syncs_well()


@pytest.mark.parametrize("again", ["sync", "connect"])
def test_a_game_the_first_check_missed_comes_back(w, monkeypatch, again):
    """A game only on the PSP that a new PC's first check wasn't shown is in no list of ours. The next connect or sync
    looks once more, and it is back in the launcher's list."""
    real, on = FakePsp._entry, [1]

    def entry(self, seq, st, isdir, size, mt, crc, name):
        if not (on and (name == w.beta or f"games/{w.beta}" in name)):
            real(self, seq, st, isdir, size, mt, crc, name)
    monkeypatch.setattr(FakePsp, "_entry", entry)
    w.forget_shadow()
    w.link()
    w.idle()
    w.add("Delta Game")
    w.sync()
    w.launcher_restarts()
    assert w.m._shadow.trusted and w.beta not in w.ids()     # nothing on this PC can know of it yet
    on.clear()
    if again == "connect":
        w.relink()
        w.idle()
        assert f"PSP/GAME/PSPURP/games/{w.beta}/pspurp.json" in w.m._shadow.entries
    w.add("Epsilon Game")
    w.sync()
    w.launcher_restarts()
    assert w.beta in w.ids() and (w.folder(w.beta) / "pspurp.json").exists()


@pytest.mark.parametrize("what", ["/", "/pspurp.json"])
def test_a_game_whose_own_list_was_cut_is_asked_for_by_name(w, monkeypatch, what):
    real = FakePsp._entry
    monkeypatch.setattr(FakePsp, "_entry", lambda self, *a: None if f"games/{w.beta}{what}" in a[-1] and not
                        a[-1].startswith("ms0:") else real(self, *a))
    w.forget_shadow()
    w.link()
    w.idle()
    w.add("Delta Game")
    w.sync()
    w.launcher_restarts()
    assert w.beta in w.ids()


def test_looking_for_missed_games_costs_two_listings_and_reads_nothing(w):
    sh, seen, real = w.m._shadow, [], w.fake._cmd
    w.fake._cmd = lambda typ, *a: seen.append(typ) or real(typ, *a)
    was = sh.generation
    assert not sh.find_unlisted(w.m._fs) and sh.generation == was
    assert seen.count(pt.T_MANIFEST) == 2 and len(seen) <= 3


def test_a_missed_look_does_not_stop_the_sync(w):
    hits = fails(w, pt.T_MANIFEST)
    assert hits == [] and w.m._shadow.find_unlisted(w.m._fs) is False and w.m._shadow.trusted and len(hits) == 2
    w.syncs_well()


def test_a_game_really_removed_from_the_card_is_gone(w):
    shutil.rmtree(w.folder(w.beta))
    w.check()
    assert not w.m.check_error and not any(f"games/{w.beta}/" in r for r in w.m._shadow.entries)
    w.add()
    w.sync()
    assert w.beta not in w.ids()


def test_a_folder_whose_case_changed_is_no_cut_listing(w):
    d = w.folder(w.beta)
    d.rename(d.with_name(w.beta.upper()))
    w.check()
    assert not w.m.check_error and w.m._shadow.trusted


@pytest.mark.parametrize("typ", [pt.T_MANIFEST, pt.T_STAT])
def test_the_check_of_a_new_games_folder_fails(w, typ):
    """The shadow lost track of Alpha's folder and it can't be listed now: the sync doesn't write over it."""
    sv = w.save_setup()
    sh, folder = w.m._shadow, w.rel(sv.parent)
    for r in [r for r in sh.entries if r.startswith(folder + "/")]:
        del sh.entries[r]
    shutil.rmtree(sh.path(folder))
    sh._bump()
    sh.save()
    hits = fails(w, typ, path=folder.rsplit("/", 1)[1])
    w.changed()
    w.sync()
    assert hits and sv.read_bytes() == NEW


def test_removing_a_folder_whose_listing_came_back_empty_keeps_its_files(w):
    d = w.folder(w.beta)
    real = w.fake._entry
    w.fake._entry = lambda *a: None
    w.fs.rmdirs([w.rel(d)])
    w.fake._entry = real
    assert (d / "pspurp.json").is_file()


# ---- a file that can't be read ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["journal", "check", "first check"])
def test_a_save_that_cannot_be_read_is_never_replaced(w, how):
    sv = w.save_setup()
    rel = w.rel(sv)
    if how == "first check":
        w.forget_shadow()
    hits = fails(w, pt.T_GET, path=rel)
    if how == "journal":
        w.m.link_hello(hello(running="launcher", card_id=CID, journal_seq=1))
        w.m.link_journal(parse_journal(journal_text(
            jline(1, "save", game=w.a.id, path="ms0:/" + rel, change="changed", size=len(NEW)))))
        w.idle()
    elif how == "check":
        w.check()
    else:
        w.link()
    assert hits and rel in w.m._shadow.unread
    assert not [i for i in w.m.items() if i.key.endswith(w.a.id)]             # nothing offered for that game
    assert "Alpha Game" in w.m.health.text and "Save01.lsd" in w.m.health.text
    # still unreadable: the other games sync, this one is left alone and named
    g = w.add()
    out = w.sync()
    assert "couldn't be read" in out.failed["Alpha Game"]
    assert pspurp.card_id(g.id) in w.ids() and sv.read_bytes() == NEW
    # readable again: the newer save is backed up, not replaced
    w.fault = None
    out = w.sync()
    assert not out.failed and sv.read_bytes() == NEW and not w.m._shadow.unread
    assert "Alpha Game" not in w.m.health.text
    w.sync()
    assert any((b.path / "Save01.lsd").read_bytes() == NEW for b in saves.list_backups(w.lib, w.a.id))


def test_a_save_deleted_before_it_could_be_fetched_is_gone(w):
    sv = w.save_setup()
    rel = w.rel(sv)
    hits = fails(w, pt.T_GET, status=0x80010002, path=rel)
    w.check()
    assert hits and rel not in w.m._shadow.entries and not w.m._shadow.unread


@pytest.mark.parametrize("gone_index", [False, True])
def test_a_games_manifest_that_cannot_be_read_keeps_its_place_in_the_list(w, gone_index):
    rel = w.rel(w.folder(w.beta) / "pspurp.json")
    w.forget_shadow()
    hits = []

    def fault(f, t, seq, pl):
        if t != pt.T_GET or not (rel.encode() in pl or gone_index and b"library/index.json" in pl):
            return False
        hits.append(1)
        f._msg(pt.R_DATA, seq, pt._DATA.pack(pt.s32(EIO), 0, 0))
        f._result(seq, EIO, 0, 0, "ms0:/" + rel)
        return True
    w.fault = fault
    w.link()
    assert hits
    g = w.add()
    out = w.sync()
    assert w.beta in w.ids()
    if gone_index:              # neither can be read: the list on the card isn't touched
        assert pspurp.card_id(g.id) not in w.ids()
    else:
        assert "couldn't be read" in out.failed["Beta Game"] and pspurp.card_id(g.id) in w.ids()
    w.fault = None
    w.sync()
    w.sync()
    assert {w.beta, pspurp.card_id(g.id)} <= w.ids()


def test_a_game_with_an_unread_save_is_not_removed_or_added(w):
    sv = w.folder(w.beta) / "Save01.lsd"
    sv.write_bytes(NEW)
    fails(w, pt.T_GET, path=w.rel(sv))
    w.check()
    key = w.rel(sv.parent)
    w.m.request_removal([key], keep_saves=False)
    w.idle()
    out = w.sync()
    assert sv.read_bytes() == NEW and "couldn't be read" in out.failed["Beta Game"]
    w.m.cancel_removal(key)
    n = len(w.lib.games())
    w.m.add_to_library(key)
    w.idle()
    assert len(w.lib.games()) == n and w.m.card_op_error


def test_backups_and_restores_over_the_link_stop_at_an_unread_save(w):
    sv = w.save_setup()
    fails(w, pt.T_GET, path=w.rel(sv))
    n = len(saves.list_backups(w.lib, w.a.id))
    with w.m.card_session() as lc:
        with pytest.raises(PSPURPError):
            saves.backup_saves(w.lib, w.a.id, lc)
        with pytest.raises(PSPURPError):
            saves.restore_backup(w.lib, w.a.id, saves.list_backups(w.lib, w.a.id)[0].id, lc, overwrite=True)
        assert w.a.id in saves.backup_all(w.lib, lc).failed
    assert sv.read_bytes() == NEW and len(saves.list_backups(w.lib, w.a.id)) == n


# ---- shadows of older builds --------------------------------------------------------------------------------------------
def test_a_shadow_an_older_build_emptied_is_read_again_once(w):
    sh = w.m._shadow
    w.m.link_disconnected()

    class Empty:
        kind, label = "link", "PSP (link)"

        def stat(self, r): return None
        def stat_many(self, rs): return {r: None for r in rs}
        def manifest(self, r): return {}
    sh.verify(Empty())
    sh.meta.pop(CHECKED_FIX)                      # what that build left: "verified", with its own mark
    sh.meta["checked_rename_fix"] = True
    sh.save()
    assert sh.verified and not sh.entries and not sh.trusted
    w.link()
    assert w.m._shadow.entries and w.m._shadow.trusted
    seen = []
    w.m._shadow.check = lambda *a, **k: seen.append(1)
    w.relink()
    assert not seen                               # once
    del w.m._shadow.check
    w.syncs_well()


# ---- the stick as a USB drive -------------------------------------------------------------------------------------------
def _scandir(monkeypatch, w, bad):
    real, hits = os.scandir, []

    def scandir(p="."):
        if str(p).startswith(str(w.card)) and bad(str(p)):
            hits.append(str(p))
            raise OSError(errno.EIO, "Input/output error")
        return real(p)
    monkeypatch.setattr(cardfs.os, "scandir", scandir)
    return hits, real


@pytest.mark.parametrize("only", ["", "PSPURP/games"])
def test_a_usb_drive_folder_that_cannot_be_read(w, monkeypatch, only):
    before = dict(w.m._shadow.entries)
    w.m.link_disconnected()
    hits, real = _scandir(monkeypatch, w, lambda p: p.endswith(only))
    w.m.usb_connected(w.card)
    w.idle()
    assert hits and w.m._shadow.entries == before and "Input/output error" in w.m.health.text
    monkeypatch.setattr(cardfs.os, "scandir", real)
    w.m.usb_disconnected()
    assert not w.m._shadow.trusted
    w.link()
    w.syncs_well()


def test_a_usb_drive_pulled_out_while_it_is_read(w, monkeypatch):
    before = dict(w.m._shadow.entries)
    w.m.link_disconnected()
    real, off = os.scandir, w.card.with_name("card-unplugged")

    def scandir(p="."):
        if str(p).startswith(str(w.card)) and w.card.exists() and str(p).endswith("PSP"):
            w.card.rename(off)
        return real(p)
    monkeypatch.setattr(cardfs.os, "scandir", scandir)
    w.m.usb_connected(w.card)
    w.idle()
    assert off.exists() and w.m._shadow.entries == before
    monkeypatch.setattr(cardfs.os, "scandir", real)
    w.m.usb_disconnected()
    if w.card.exists():
        shutil.rmtree(w.card)
    off.rename(w.card)
    w.link()
    w.syncs_well()


def test_mounted_stat_and_reads_tell_missing_from_unreadable(tmp_path, monkeypatch):
    root = tmp_path / "stick"
    (root / "PSP").mkdir(parents=True)
    (root / "PSP/a.txt").write_text("x")
    fs = cardfs.MountedCardFS(root)
    assert fs.stat("PSP/b.txt") is None and fs.manifest("PSP/none") == {} and fs.stat("PSP/a.txt/x") is None
    with pytest.raises(cardfs.CardFSNotFound):
        fs.read_bytes("PSP/b.txt")
    r = fs.pull(["PSP/a.txt", "PSP/b.txt"], tmp_path / "out")
    assert r.done == ["PSP/a.txt"] and r.missing == {"PSP/b.txt"} and not r.unread
    real = os.stat

    def stat(p, *a, **k):
        if str(p).endswith("a.txt") and str(p).startswith(str(root)):
            raise OSError(errno.EIO, "Input/output error")
        return real(p, *a, **k)
    monkeypatch.setattr(cardfs.os, "stat", stat)
    with pytest.raises(cardfs.CardFSError):
        fs.stat("PSP/a.txt")
    r = fs.pull(["PSP/a.txt"], tmp_path / "out")
    assert not r.missing and r.unread
    monkeypatch.setattr(cardfs.os, "stat", real)
    shutil.rmtree(root)
    for f in (lambda: fs.stat("PSP/a.txt"), lambda: fs.manifest("PSP"), lambda: fs.pull(["PSP/a.txt"], tmp_path / "o")):
        with pytest.raises(cardfs.CardFSError):
            f()


# ---- small files that are written back ---------------------------------------------------------------------------------
class OneBadFile:
    def __init__(self, exc):
        self.exc, self.pushed = exc, []

    def read_bytes(self, rel):
        raise self.exc

    def push_batch(self, items):
        self.pushed += [i.rel for i in items]
        return cardfs.BatchResult(done=[i.rel for i in items])


def test_card_id_and_link_ini_are_only_made_when_they_are_not_there(tmp_path):
    bad, none = cardfs.CardFSError("I/O error"), cardfs.CardFSNotFound("not there")
    fs = OneBadFile(bad)
    with pytest.raises(cardfs.CardFSError):
        pending.card_id_of(fs)
    assert not wifi_link.apply_live(fs, CID, True) and not fs.pushed
    fs = OneBadFile(none)
    assert pending.card_id_of(fs) and wifi_link.apply_live(fs, CID, True) and len(fs.pushed) >= 2


def test_a_card_whose_id_cannot_be_read_is_not_compared_with_another_cards_shadow(w):
    w.m.link_disconnected()
    before = dict(w.m._shadow.entries)
    n = len(list((w.lib.root / "psp-shadow").iterdir()))
    real = w.card / "PSP/PSPURP/card-id.txt"
    calls = []

    class Fs(cardfs.MountedCardFS):
        def read_bytes(self, rel):
            if not calls and rel.endswith("card-id.txt"):
                calls.append(rel)
                raise cardfs.CardFSError("“card-id.txt” couldn't be read from the memory stick (Input/output error).")
            return super().read_bytes(rel)
    w.m.usb_connected(w.card)
    w.idle()
    w.m.usb_disconnected()
    pending_fs, pending.MountedCardFS = pending.MountedCardFS, Fs
    try:
        w.m.usb_connected(w.card)
        w.idle()
    finally:
        pending.MountedCardFS = pending_fs
    assert calls and w.m._shadow is None and "couldn't be read" in w.m.health.text
    assert real.read_text() == CID and len(list((w.lib.root / "psp-shadow").iterdir())) == n
    w.check()                                       # "Check the memory stick" starts over
    assert w.m._shadow is not None and w.m._shadow.trusted and set(w.m._shadow.entries) == set(before)


# ---- what a restore replaces ---------------------------------------------------------------------------------------------
def test_a_restore_keeps_what_it_replaces_and_a_sync_does_not_undo_it(w):
    sv = w.save_setup()
    old = saves.list_backups(w.lib, w.a.id)[0]
    with w.m.card_session() as lc:
        saves.restore_backup(w.lib, w.a.id, old.id, lc, overwrite=True)
    assert sv.read_bytes() == b"old-progress"
    kept = [b for b in saves.list_backups(w.lib, w.a.id) if b.replaced]
    assert len(kept) == 1 and (kept[0].path / "Save01.lsd").read_bytes() == NEW
    w.idle()
    w.sync()
    assert sv.read_bytes() == b"old-progress"
    with w.m.card_session() as lc:                 # back again: that content is in a backup already
        saves.restore_backup(w.lib, w.a.id, kept[0].id, lc, overwrite=True)
    assert sv.read_bytes() == NEW and len([b for b in saves.list_backups(w.lib, w.a.id) if b.replaced]) == 1


def test_usb_drive_backups_and_restores_stop_at_a_folder_that_cannot_be_read(w, monkeypatch):
    sv = w.save_setup()
    bid = saves.list_backups(w.lib, w.a.id)[0].id
    hits, _ = _scandir(monkeypatch, w, lambda p: p.endswith(sv.parent.name))
    with pytest.raises(PSPURPError):
        saves.backup_saves(w.lib, w.a.id, w.card)
    with pytest.raises(PSPURPError):
        saves.restore_backup(w.lib, w.a.id, bid, w.card, overwrite=True)
    assert w.a.id in saves.backup_all(w.lib, w.card).failed
    assert hits and sv.read_bytes() == NEW
