"""packaging/gamemaker_entry.py: a game that lies on the PSP's card gets its place in the launcher, over a stand-in link."""
import importlib.util
import re
from pathlib import Path

import pytest

from conftest import make_fake_engine
from pspurp.core import Layout, cli, import_game, manage, pspurp, psplink_transfer as pt, saves, storage, sync
from pspurp.core.psplink_fake import FakePsp
from pspurp.core.settings import Settings
from test_gamemaker import data_win, package, _names

_spec = importlib.util.spec_from_file_location("gamemaker_entry", Path(__file__).parents[1] / "packaging" / "gamemaker_entry.py")
E = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(E)
OWN = {"saves.dat": b"level 7", "stats.sav": b"9", "skip": b"", "sub/deep.sav": b"d"}


@pytest.fixture
def world(tmp_path, lib, card, monkeypatch):
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    base = card / "PSP/GAME/PSPURP"
    other = import_game(package(tmp_path / "other", "Another"), lib)     # a card PSPURP has been on
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [other.id], [])).failed
    st = Settings()
    st.library_dir, st.home_menu, st.layout = str(lib.root), False, Layout.PSPURP
    st.save()
    monkeypatch.setattr(cli, "other_app_running", lambda *a: None)
    pkg = package(tmp_path / "pkg")
    old = package(card / "PSP/GAME/NEON")                 # with an older player
    (pkg / "EBOOT.PBP").write_bytes((pkg / "EBOOT.PBP").read_bytes() + b"data-folder.txt")
    (pkg / "settings.txt").write_bytes(b"limiter on\n")
    (old / "song.ogg").unlink()                           # left out for want of room
    for n, data in {**OWN, "lastrun.log": b"log", "snap01.bmp": b"BM", "snap01.txt": b"s"}.items():
        (old / n).parent.mkdir(exist_ok=True)
        (old / n).write_bytes(data)
    host0 = tmp_path / "host0"
    host0.mkdir()
    (host0 / "pspurp-hello").write_text("pspurp-hello=1\ncard_id=cardX\ncard_free_mb=52\ncard_total_mb=3800\nrunning=launcher\n")

    class W:
        fake, said, syncs, out = FakePsp(card), [], [], 0

        def connect(self):
            return pt.PspTransfer.connect(self.fake.connector)

        def sync(self, gid, dry):
            self.syncs.append(dry)
            return cli.main(["sync", "--only", gid, *(["--dry-run"] if dry else [])],
                            opener=lambda c, l: cli.open_link(host0, connect=self.connect))

        def run(self, go=True):
            self.out += 1
            return E.run(pkg, "PSP/GAME/NEON", "Neon Alley", tmp_path / f"out{self.out}", self.connect, type(lib)(lib.root),
                         self.sync, go=go, say=self.said.append)

        def tree(self, d):
            return {n: ((d / n).read_bytes(), (d / n).stat().st_mtime_ns) for n in _names(d)}
    w = W()
    w.pkg, w.old, w.base, w.before = pkg, old, base, w.tree(old)
    return w


def test_the_report_changes_nothing(world, lib, card):
    before = world.tree(card)
    assert world.run(go=False) == "" and world.tree(card) == before and not world.syncs and len(type(lib)(lib.root).games()) == 1
    said = "\n".join(world.said)
    assert "song.ogg" in said and "saves.dat (7 B)" in said and "--go" in said


def test_it_gets_a_small_folder_and_his_saves(world, lib, card):
    gid = world.run()
    on = world.base / "games" / gid
    assert _names(on) == {"controls.txt", "settings.txt", "data-folder.txt", "player/EBOOT.PBP", "pspurp.json", "controls-base.cfg"} | {f"save/{n}" for n in OWN}
    assert {n: (on / "save" / n).read_bytes() for n in OWN} == OWN and world.tree(world.old) == world.before
    size = (world.old / "data.win").stat().st_size
    assert (on / "data-folder.txt").read_text() == f"PSP/GAME/NEON\nsize={size}\nfile=data.win\nfile=flag\nfile=pages.t8\nfile=song.ogg\n"
    index = (world.base / "library/index.json").read_text()
    assert "Neon Alley" in index and f"games/{gid}/player/EBOOT.PBP" in index and world.syncs == [True, False]
    assert {"saves.dat", "lastrun.log", "snap01.bmp"} <= _names(world.pkg.parent / "out1/own")
    # played from the launcher, then a newer player: his newer save stays, the library has one entry
    (on / "save/saves.dat").write_bytes(b"level 9")
    (on / "lastrun.log").write_bytes(b"log")
    (world.pkg / "EBOOT.PBP").write_bytes((world.pkg / "EBOOT.PBP").read_bytes() + b"+")
    (world.pkg / "settings.txt").unlink()
    assert world.run() == gid and len(type(lib)(lib.root).games()) == 2
    assert (on / "save/saves.dat").read_bytes() == b"level 9" and world.tree(world.old) == world.before
    assert (on / "player/EBOOT.PBP").read_bytes().endswith(b"+") and not (on / "settings.txt").exists()


def test_after_a_sync_that_broke_off_the_newest_saves_count(world, card):
    real, world.sync = world.sync, lambda gid, dry: 1
    with pytest.raises(E.Stop, match="sync did not finish"):
        world.run()
    world.sync = real
    world.run()
    assert world.tree(world.old) == world.before
    (world.old / "saves.dat").write_bytes(b"level 8")       # played with the old icon meanwhile
    (world.old / "stats.sav").unlink()
    on = world.base / "games" / world.run()
    assert (on / "save/saves.dat").read_bytes() == b"level 8" and not (on / "save/stats.sav").exists()


def test_what_it_refuses(world, card):
    before = world.tree(card)
    eb = (world.pkg / "EBOOT.PBP").read_bytes()
    (world.pkg / "EBOOT.PBP").write_bytes(eb[:-15])
    with pytest.raises(E.Stop, match="too old"):
        world.run()
    (world.pkg / "EBOOT.PBP").write_bytes(eb)
    (world.pkg / "data.win").write_bytes(data_win("Neon Alloy"))      # the same size
    with pytest.raises(E.Stop, match="another version"):
        world.run()
    assert world.tree(card) == before and not world.syncs


def on_card(world):
    return next(p for p in (world.base / "games").iterdir() if (p / "data-folder.txt").is_file())


def saves_in(folder):
    return {n: (folder / n).read_bytes() for n in _names(folder)} if folder.is_dir() else {}


def said(world, start):
    return [s for s in world.said if s.startswith(start)]


@pytest.mark.parametrize("log", [False, True])
def test_saves_that_are_not_ours_stay_with_or_without_a_log(world, log):
    on = world.base / "games" / world.run()
    (on / "save/saves.dat").write_bytes(b"level 9")
    if log:
        (on / "lastrun.log").write_bytes(b"log")
    (world.old / "saves.dat").write_bytes(b"level 8")            # the old icon was played on as well
    before, theirs = world.tree(world.old), saves_in(on / "save")
    world.said.clear()
    world.run()
    assert saves_in(on / "save") == theirs and world.tree(world.old) == before
    assert len(said(world, "SAVES NOT CHANGED")) == 1 and not said(world, "done")
    out = world.pkg.parent / "out2"
    assert saves_in(out / "launcher") == theirs and (out / "own/saves.dat").read_bytes() == b"level 8"


@pytest.mark.parametrize("how", ["saves kept", "sync", "saves put back"])
def test_taken_off_the_psp_and_run_again(world, lib, card, how):
    """The normal removal keeps save/ and deletes lastrun.log: a newer save is still no leftover of this script."""
    gid = world.run()
    on = world.base / "games" / gid
    (on / "save/saves.dat").write_bytes(b"level 9")
    (on / "lastrun.log").write_bytes(b"log")
    games = type(lib)(lib.root)
    if how == "sync":
        assert not sync.run_sync(sync.plan_sync(games, card, Layout.PSPURP, [], [gid])).failed
    else:
        there = sync.card_status(games, card, Layout.PSPURP).games[gid].card_game
        manage.delete_card_game(there, card, lib=games, keep_saves=how == "saves kept")
    if how == "saves put back":
        assert not on.exists()
        assert not sync.run_sync(sync.plan_sync(games, card, Layout.PSPURP, [gid], [])).failed
        saves.restore_backup(games, gid, saves.list_backups(games, gid)[0].id, card, overwrite=True)
    world.said.clear()
    world.run()
    assert (on / "save/saves.dat").read_bytes() == b"level 9" and (on / "player/EBOOT.PBP").is_file()
    assert said(world, "SAVES NOT CHANGED") and not said(world, "done") and world.tree(world.old) == world.before


def test_removed_without_playing_the_newer_old_icon_counts(world, lib, card):
    gid = world.run()
    games = type(lib)(lib.root)
    manage.delete_card_game(sync.card_status(games, card, Layout.PSPURP).games[gid].card_game, card, lib=games, keep_saves=True)
    (world.old / "saves.dat").write_bytes(b"level 8")
    on = world.base / "games" / world.run()
    assert saves_in(on / "save") == {**OWN, "saves.dat": b"level 8"} and said(world, "done")
    assert not [p.name for p in on.iterdir() if p.name.startswith("save.")]


def test_without_the_record_every_save_counts_as_played(world):
    on = world.base / "games" / world.run()
    E.Record("", "PSP/GAME/NEON").path.write_text("{broken")
    assert world.run() and len(said(world, "done")) == 2           # the same as the old icon's: nothing to do
    E.Record("", "PSP/GAME/NEON").path.unlink()
    (world.old / "saves.dat").write_bytes(b"level 8")
    world.run()
    assert (on / "save/saves.dat").read_bytes() == b"level 7" and said(world, "SAVES NOT CHANGED")
    other = E.Record("another stick", "PSP/GAME/NEON")
    assert (other.game, other.states) == ("", [])


def test_a_record_that_cant_be_read_isnt_replaced(world, monkeypatch):
    world.run()
    path = E.Record("", "PSP/GAME/NEON").path
    before, real = path.read_bytes(), Path.read_text

    def read_text(self, *a, **k):
        if self == path:
            raise OSError(5, "Input/output error")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", read_text)
    with pytest.raises(E.Stop, match="can't be read"):
        world.run()
    assert path.read_bytes() == before


def test_saves_the_stick_doesnt_list_arent_deleted(world, monkeypatch):
    """A read error ends the PSP's listing early: a file in save/ it didn't name is no leftover of ours."""
    on = world.base / "games" / world.run()
    (on / "save/more.dat").write_bytes(b"his other slot")
    (world.old / "saves.dat").write_bytes(b"level 8")
    real = pt.PspTransfer.manifest
    monkeypatch.setattr(pt.PspTransfer, "manifest", lambda link, d, *a, **k: {
        n: e for n, e in real(link, d, *a, **k).items() if not n.endswith("more.dat")})
    with pytest.raises(E.Stop):
        world.run()
    assert b"his other slot" in [p.read_bytes() for p in on.rglob("*") if p.is_file()]


def test_no_second_entry_when_the_first_cant_be_read(world, lib, monkeypatch):
    from pspurp.core.systems import gamemaker
    gid = world.run()
    path = lib.game_dir(gid) / gamemaker.ELSEWHERE
    real = Path.read_bytes

    def read_bytes(self):
        if self == path:
            raise OSError(5, "Input/output error")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    with pytest.raises((E.Stop, OSError)):
        E.import_small(type(lib)(lib.root), E.small_package(world.pkg, "PSP/GAME/NEON", world.pkg.parent / "small"), "Neon", None)


class Cut:
    """The link drops right after order `at` of the save step was carried out (its answer never arrives)."""

    def __init__(self, monkeypatch, at):
        self.at, self.n, self.on = at, 0, True
        for name in ("push_batch", "rename_batch", "delete_batch", "pull", "manifest", "stat"):
            monkeypatch.setattr(pt.PspTransfer, name, self.wrap(getattr(pt.PspTransfer, name)))

    def wrap(self, real):
        def order(link, what, *a, **k):
            done = real(link, what, *a, **k)
            self.n += self.on and bool(re.search(r"/save(\.~|/|'|$)", str(what)))
            if self.on and self.n == self.at:
                raise pt.LinkLost("cable out")
            return done
        return order


@pytest.mark.parametrize("again", [False, True])
def test_the_link_drops_at_any_order(world, monkeypatch, again):
    """`again`: save/ holds the saves of an earlier run, the old icon was played since."""
    on, want = None, dict(OWN)
    if again:
        on = world.base / "games" / world.run()
    for at in range(1, 30):
        if again:
            want["saves.dat"] = b"level 8, %d" % at
            (world.old / "saves.dat").write_bytes(want["saves.dat"])
        elif on is not None:
            E.shutil.rmtree(on / "save", ignore_errors=True)
        before, cut = world.tree(world.old), Cut(monkeypatch, at)
        world.said.clear()
        try:
            world.run()
        except E.Stop as e:
            assert re.search("LinkLost|sync did not finish", str(e)) and "BEFORE the game is started" in str(e) and "everything" in str(e)
            assert not said(world, "done")
            cut.on = False
            on = on_card(world)
            got = saves_in(on / "save")
            assert got == want or not got or again and set(got) == set(want)      # never half of them
            world.run()
        cut.on = False
        assert saves_in(on / "save") == want and said(world, "done") and world.tree(world.old) == before
        assert not [p.name for p in on.iterdir() if p.name.startswith("save.")]
        if cut.n < at:
            break
    assert at > 6


@pytest.mark.parametrize("files", range(5))
def test_the_cable_is_out_after_so_many_files_then_he_starts_the_game(world, monkeypatch, files):
    real = pt.PspTransfer.push_batch

    def push(link, items, *a, **k):
        if not any("/save" in i.dest for i in items):
            return real(link, items, *a, **k)
        real(link, items[:files], *a, **k)
        raise pt.LinkLost("cable out")
    monkeypatch.setattr(pt.PspTransfer, "push_batch", push)
    with pytest.raises(E.Stop, match="LinkLost.*BEFORE the game is started"):
        world.run()
    monkeypatch.setattr(pt.PspTransfer, "push_batch", real)
    on = on_card(world)
    assert not (on / "save").exists()
    (on / "save").mkdir()                                        # started once, nothing saved
    (on / "lastrun.log").write_bytes(b"log")
    if files % 2:
        (on / "save/saves.dat").write_bytes(b"level 1")          # and played: both stay, nobody says "done"
    world.said.clear()
    world.run()
    if files % 2:
        assert saves_in(on / "save") == {"saves.dat": b"level 1"} and said(world, "SAVES NOT CHANGED") and not said(world, "done")
    else:
        assert saves_in(on / "save") == OWN and said(world, "done")
    assert world.tree(world.old) == world.before


def test_done_needs_the_saves_read_back(world, monkeypatch):
    real = pt.PspTransfer.rename_batch

    def rename(link, pairs, *a, **k):
        res = real(link, pairs, *a, **k)
        if pairs[0][1].endswith("/save"):
            (on_card(world) / "save/stats.sav").write_bytes(b"?")
        return res
    monkeypatch.setattr(pt.PspTransfer, "rename_batch", rename)
    with pytest.raises(E.Stop, match="does not hold his saves"):
        world.run()
    assert not said(world, "done")


def test_files_freed_on_the_pc_make_no_second_entry(world, lib):
    gid = world.run()
    games = type(lib)(lib.root)
    storage.free_up(games, gid, storage.NONE)
    n = len(games.games())
    with pytest.raises(E.Stop, match="get them back"):
        world.run()
    assert len(type(lib)(lib.root).games()) == n


@pytest.mark.parametrize("end,told", [("abc123", 1), ("", 0), (E.Stop("no"), 0)])
def test_the_launcher_reads_its_list_when_the_saves_are_there(tmp_path, lib, monkeypatch, end, told):
    """Not by the sync in the middle (--no-reload): the game would be on show before his saves are in it."""
    import sys
    from pspurp.core import link_watch, psp_link
    host0 = tmp_path / "run-slim"
    host0.mkdir()
    (host0 / "pspurp-hello").write_text("pspurp-hello=1\ncard_id=slim\nrunning=launcher\n")
    st = Settings()
    st.library_dir, st.layout = str(lib.root), Layout.PSPURP
    st.save()
    sent, syncs = [], []
    monkeypatch.setattr(psp_link, "find_relays", lambda *a, **k: [psp_link.Relay(host0, 10100, True)])
    monkeypatch.setattr(cli, "other_app_running", lambda *a: None)
    monkeypatch.setattr(cli, "main", lambda argv: syncs.append(argv) or 0)
    monkeypatch.setattr(link_watch, "reload_launcher", lambda root, card: sent.append((root, card)) or True)

    def run(package, folder, title, out, connect, lib, sync, *a, **k):
        assert sync("g1", False) == 0 and not sent
        if isinstance(end, Exception):
            raise end
        return end
    monkeypatch.setattr(E, "run", run)
    monkeypatch.setattr(sys, "argv", ["x", "pkg", "PSP/GAME/HM", "--title", "T", "--out", str(tmp_path / "o"), "--port", "10108", "--go"])
    assert E.main() == (1 if isinstance(end, Exception) else 0)
    assert sent == [(host0, "slim")] * told and "--no-reload" in syncs[0] and "slim" in syncs[0]
