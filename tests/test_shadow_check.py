"""Incremental card checks (S3): a check that finds nothing changed fetches nothing, rewrites nothing and doesn't
bump the shadow; every real change is still found; scoped checks cost one stat request + one listing per folder."""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from pathlib import Path

import pytest

from pspurp.core import cardfs, psplink_transfer as pt, shadow as shm
from pspurp.core.link_state import JournalEntry
from pspurp.core.psplink_fake import FakePsp

from test_twoway import world  # noqa: F401 - fixture

T0 = 1_700_000_000
G = "PSP/GAME/PSPURP/games/g1"


def put(root: Path, rel: str, data: bytes, t: float = T0) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, (t, t))
    return p


def make_card(root: Path) -> None:
    files = {f"{G}/data/f{i:03d}.bin": b"d" * 4096 for i in range(80)}              # placeholders
    files.update({f"{G}/cfg/c{i:03d}.ini": b"k=%d\n" % i for i in range(70)})       # real (small, .ini)
    files[f"{G}/Save01.sav"] = b"s" * 3000
    files[f"{G}/pspurp.json"] = json.dumps({"game_id": "g1", "system": "rpgmaker", "build_hash": "b0",
                                            "files": {"data/f000.bin": [4096, "ab" * 32]}}).encode()
    files["PSP/GAME/Other/EBOOT.PBP"] = b"E" * 5000
    files["PSP/PSPURP/pending/x.txt"] = b"pending"
    files["SEPLUGINS/game.txt"] = b"ms0:/seplugins/a.prx 1\n"
    for rel, data in files.items():
        put(root, rel, data)
    (root / "PSP/SAVEDATA").mkdir(parents=True, exist_ok=True)


class Rig:
    """A FakePsp card + a LinkCardFS over the real transfer protocol, counting commands and pulled files."""

    def __init__(self, tmp: Path) -> None:
        self.card = tmp / "card"
        make_card(self.card)
        self.fake = FakePsp(self.card)
        self.cmds: Counter = Counter()
        real_cmd = self.fake._cmd

        def counting(typ, flags, seq, pl):
            self.cmds[typ] += 1
            return real_cmd(typ, flags, seq, pl)
        self.fake._cmd = counting
        self.t = pt.PspTransfer.connect(self.fake.connector)
        self.fs = cardfs.link_cardfs(self.t)
        self.pulled: list = []
        real_pull = self.fs.pull

        def pull(rels, dest):
            rels = list(rels)
            self.pulled += rels
            return real_pull(rels, dest)
        self.fs.pull = pull
        self.sh = shm.ShadowCard(tmp / "shadow")

    def reset(self) -> None:
        self.cmds.clear()
        self.pulled.clear()

    def close(self) -> None:
        self.t.close()


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.close()


def card_state(rig: Rig) -> dict:
    """What the shadow must equal: the card's files (size, time to FAT precision) under the checked folders."""
    out = {}
    for top in shm.PREFIXES:
        for p in (rig.card / top).rglob("*"):
            if p.is_file():
                st = p.stat()
                out[p.relative_to(rig.card).as_posix()] = (st.st_size, int(st.st_mtime))
    return out


def shadow_state(rig: Rig) -> dict:
    return {r: (e[0], int(e[1])) for r, e in rig.sh.entries.items()}


def assert_true_to_card(rig: Rig) -> None:
    assert shadow_state(rig) == card_state(rig)
    for rel, e in rig.sh.entries.items():
        p = rig.sh.path(rel)
        assert p.is_file() and p.stat().st_size == e[0], rel
        if e[3]:
            assert p.read_bytes() == (rig.card / rel).read_bytes(), rel
        else:
            assert shm.placeholder_info(p) is not None, rel


def test_check_with_nothing_changed_fetches_and_rewrites_nothing(rig):
    out = rig.sh.verify(rig.fs)
    assert out["changed"] and rig.pulled
    assert_true_to_card(rig)
    gen, seq = rig.sh.generation, rig.sh.meta["content_seq"]
    mtimes = {r: rig.sh.path(r).stat().st_mtime_ns for r in rig.sh.entries}
    rig.reset()
    out = rig.sh.verify(rig.fs)
    assert not out["changed"] and out == {"pulled": 0, "placeholders": 0, "dropped": 0, "changed": False}
    assert rig.pulled == [] and rig.cmds[pt.T_GET] == 0
    assert rig.sh.generation == gen and rig.sh.meta["content_seq"] == seq      # no replan for a no-op check
    assert {r: rig.sh.path(r).stat().st_mtime_ns for r in rig.sh.entries} == mtimes
    # the PSP + SEPLUGINS listings and one stat request for both tops: nothing else crosses the link
    assert rig.cmds[pt.T_MANIFEST] == 2 and rig.cmds[pt.T_STAT] == 1


def test_check_finds_every_kind_of_change(rig):
    rig.sh.verify(rig.fs)
    c = rig.card
    put(c, f"{G}/cfg/c001.ini", b"k=changed\n", T0 + 60)                # real file rewritten (other size)
    put(c, f"{G}/cfg/c002.ini", b"k=X\n", T0 + 60)                      # same size, new time
    put(c, f"{G}/data/f001.bin", b"D" * 4096, T0 + 120)                 # big file, same size, new time
    put(c, f"{G}/data/f002.bin", b"D" * 5000, T0)                       # big file, other size, same time
    (c / f"{G}/data/f003.bin").unlink()                                 # deleted
    put(c, f"{G}/new/n.txt", b"new", T0 + 4)                            # new file in a new folder
    put(c, "PSP/GAME/Fresh/EBOOT.PBP", b"F" * 9000, T0 + 6)              # a whole new game folder
    os.rename(c / f"{G}/cfg/c003.ini", c / f"{G}/cfg/c3.ini")           # renamed (same size + time)
    for p in sorted((c / "PSP/GAME/Other").iterdir()):
        p.unlink()
    (c / "PSP/GAME/Other").rmdir()                                      # a folder removed
    put(c, "SEPLUGINS/plugins.txt", b"x", T0 + 8)
    rig.reset()
    out = rig.sh.verify(rig.fs)
    assert out["changed"]
    assert sorted(rig.pulled) == sorted([f"{G}/cfg/c001.ini", f"{G}/cfg/c002.ini", f"{G}/cfg/c3.ini",
                                         f"{G}/new/n.txt", "SEPLUGINS/plugins.txt"])
    assert shm.placeholder_info(rig.sh.path("PSP/GAME/Fresh/EBOOT.PBP"))["rel"] == "PSP/GAME/Fresh/EBOOT.PBP"
    assert_true_to_card(rig)
    assert not rig.sh.path("PSP/GAME/Other").exists() and rig.sh.path(f"{G}/new").is_dir()
    rig.reset()
    assert not rig.sh.verify(rig.fs)["changed"] and not rig.pulled          # and settled after one check


def test_local_damage_in_the_shadow_is_repaired(rig):
    """A shadow file lost or a stray one left (an interrupted run): the check puts it right, nothing else."""
    rig.sh.verify(rig.fs)
    rig.sh.path(f"{G}/cfg/c004.ini").unlink()
    rig.sh.path(f"{G}/data/f004.bin").unlink()
    (rig.sh.path(G) / "stray.tmp").write_bytes(b"?")
    rig.sh.path(f"{G}/ghost").mkdir()
    rig.reset()
    out = rig.sh.verify(rig.fs)
    assert out["changed"] and rig.pulled == [f"{G}/cfg/c004.ini"]
    assert not (rig.sh.path(G) / "stray.tmp").exists() and not rig.sh.path(f"{G}/ghost").exists()
    assert_true_to_card(rig)


def test_pulls_without_a_listing_keep_the_card_times(rig):
    """realize() / journal pulls of many files take each file's card time (one stat request), so the next check
    doesn't fetch them all again (a pull stamps "now" locally)."""
    rig.sh.verify(rig.fs)
    rig.reset()
    res = rig.sh.realize(rig.fs, [f"{G}/data/f{i:03d}.bin" for i in range(80)])
    assert len(res.done) == 80 and rig.cmds[pt.T_STAT] == 1
    assert all(rig.sh.entries[f"{G}/data/f{i:03d}.bin"][1] == T0 for i in range(80))
    rig.reset()
    assert not rig.sh.verify(rig.fs)["changed"] and not rig.pulled


def test_scoped_check_is_one_stat_request_and_one_listing_per_folder(rig):
    rig.sh.verify(rig.fs)
    files = [f"{G}/cfg/c{i:03d}.ini" for i in range(12)]
    rig.reset()
    rig.sh.verify(rig.fs, ["PSP/PSPURP/pending"] + files + ["PSP/GAME/Gone/x.txt"], full=False)
    assert rig.cmds[pt.T_STAT] == 1 and rig.cmds[pt.T_MANIFEST] == 1 and not rig.pulled
    put(rig.card, f"{G}/cfg/c005.ini", b"k=new!\n", T0 + 30)
    (rig.card / f"{G}/cfg/c006.ini").unlink()
    rig.reset()
    out = rig.sh.verify(rig.fs, files, full=False)
    assert out["changed"] and rig.pulled == [f"{G}/cfg/c005.ini"] and f"{G}/cfg/c006.ini" not in rig.sh.entries
    assert rig.cmds[pt.T_MANIFEST] == 0


@pytest.mark.parametrize("error", [pt.LinkLost("The PSP link dropped."), pt.TransferError("manifest: I/O error", 0x80010005)])
@pytest.mark.parametrize("scope", [{}, {"scope": [G, "SEPLUGINS"], "full": False}])
def test_a_listing_that_breaks_off_is_no_empty_card(rig, monkeypatch, error, scope):
    rig.sh.verify(rig.fs)
    before, meta, files = dict(rig.sh.entries), dict(rig.sh.meta), shadow_state(rig)
    real = rig.t.manifest

    def broken(folder, *a, **k):
        raise error
    monkeypatch.setattr(rig.t, "manifest", broken)
    with pytest.raises(pt.LinkError):
        rig.sh.verify(rig.fs, **scope)
    assert rig.sh.entries == before and rig.sh.meta == meta and shadow_state(rig) == files
    monkeypatch.setattr(rig.t, "manifest", real)
    rig.sh.verify(rig.fs)
    assert_true_to_card(rig)


def test_check_pending_rereads_the_pending_folder(rig):
    rig.sh.verify(rig.fs)
    rig.sh.meta["pending_check"] = True
    (rig.card / "PSP/PSPURP/pending/x.txt").unlink()
    rig.reset()
    assert rig.sh.check_pending(rig.fs)
    assert "PSP/PSPURP/pending/x.txt" not in rig.sh.entries and not rig.sh.meta["pending_check"]
    assert rig.cmds[pt.T_STAT] == 2       # the check itself, and once more: is what the listing lacks really gone?


def test_journal_play_rereads_that_folder_only_and_finds_its_saves(rig):
    rig.sh.verify(rig.fs)
    gen = rig.sh.generation
    rig.reset()
    assert rig.sh.apply_journal(rig.fs, [JournalEntry(1, "play", G, t=T0)])
    assert rig.sh.meta["journal_seq"] == 1 and rig.sh.generation == gen and not rig.pulled
    assert rig.cmds[pt.T_MANIFEST] == 1                         # the game folder, not the card
    put(rig.card, f"{G}/Save01.sav", b"S" * 3100, T0 + 300)
    put(rig.card, f"{G}/Save02.sav", b"t" * 10, T0 + 302)
    rig.reset()
    assert rig.sh.apply_journal(rig.fs, [JournalEntry(2, "play", G, t=T0)])
    assert sorted(rig.pulled) == [f"{G}/Save01.sav", f"{G}/Save02.sav"] and rig.sh.generation > gen
    assert_true_to_card(rig)


def test_journal_play_of_a_folder_gone_from_the_card_keeps_it(rig):
    rig.sh.verify(rig.fs)
    before = dict(rig.sh.entries)
    assert rig.sh.apply_journal(rig.fs, [JournalEntry(1, "play", "PSP/GAME/NotThere", t=T0)])
    assert rig.sh.entries == before


def test_journal_write_of_a_big_file_takes_the_card_size_and_time(rig):
    rig.sh.verify(rig.fs)
    big = f"{G}/data/big.bin"
    put(rig.card, big, b"B" * (2 << 20), T0 + 500)
    rig.reset()
    assert rig.sh.apply_journal(rig.fs, [JournalEntry(1, "write", big, size=2 << 20, t=T0 + 777)])
    assert rig.sh.entries[big][:2] == [2 << 20, T0 + 500] and not rig.pulled
    rig.reset()
    assert not rig.sh.verify(rig.fs, [G], full=False)["changed"]


def test_rules_pass_runs_once_per_shadow_content_and_rules(rig, monkeypatch):
    rig.sh.verify(rig.fs)
    calls = []
    real = shm.ShadowCard._real_wants

    def counting(self):
        calls.append(1)
        return real(self)
    monkeypatch.setattr(shm.ShadowCard, "_real_wants", counting)
    rig.reset()
    rig.sh.refresh_real(rig.fs)                                 # connect: nothing changed since the last pass
    assert calls == [] and not rig.cmds
    rig.sh.verify(rig.fs)                                       # a no-op check: no pass either
    assert calls == []
    put(rig.card, f"{G}/Save01.sav", b"S" * 3001, T0 + 50)
    rig.sh.verify(rig.fs)                                       # a change: one pass
    assert calls == [1]
    rig.sh.refresh_real(rig.fs)
    assert calls == [1]
    monkeypatch.setattr(shm, "REAL_RULES", shm.REAL_RULES + 1)  # new rules (an app update): one pass on connect
    rig.sh.refresh_real(rig.fs)
    assert calls == [1, 1]
    rig.sh.refresh_real(rig.fs)
    assert calls == [1, 1]


def test_a_failed_rules_pull_is_tried_again(rig, monkeypatch):
    rig.sh.verify(rig.fs)
    rig.sh.meta["realized"] = None
    want = f"{G}/data/f010.bin"
    monkeypatch.setattr(shm.ShadowCard, "_real_wants", lambda self: [want] if not self.entries[want][3] else [])
    real_pull = rig.fs.pull
    rig.fs.pull = lambda rels, dest: cardfs.BatchResult(failed={r: "gone" for r in rels})
    rig.sh.refresh_real(rig.fs)
    assert rig.sh.meta["realized"] is None and not rig.sh.entries[want][3]
    rig.fs.pull = real_pull
    rig.sh.refresh_real(rig.fs)
    assert rig.sh.entries[want][3] and rig.sh.meta["realized"] == rig.sh._rules_key()


def test_check_after_our_own_sync_finds_nothing(lib, card, world, tmp_path):
    """What a sync wrote (installs, pushes, manifests, the game list) is in the shadow with the card's own times:
    the next check (a play session's folder re-read, the weekly full check) fetches nothing. The library's files are
    hours old (as in real use; a freshly made fixture is within FAT's 2 s of the write, which hid that only the
    last game of a one-stream install read its card times back: flaky under load)."""
    from pspurp.core import sync_core, twoway
    from pspurp.core.twoway import Selection
    from test_sync_core import LA, clone
    lib2, card2 = clone(lib, card, tmp_path)
    old = time.time() - 6 * 3600
    for p in lib2.root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            os.utime(p, (old, old))
    fake = FakePsp(card2)
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.link_cardfs(t)
        sh = sync_core.shadow_for(lib2, "fake")
        sh.verify(fs)
        p = sync_core.plan(lib2, sh, LA, free=1 << 30, total=2 << 30)
        out = sync_core.run(lib2, sh, fs, p, Selection.proposed(p))
        assert not out.failed
        pulled: list = []
        real_pull = fs.pull
        fs.pull = lambda rels, dest: (pulled.extend(rels), real_pull(rels, dest))[1]
        gen = sh.generation
        res = sh.verify(fs)
        assert not res["changed"] and pulled == [] and sh.generation == gen, (res, pulled)
        games = [r for r in sh.entries if r.startswith("PSP/GAME/PSPURP/games/")]
        assert len({r.split("/")[4] for r in games}) > 1          # several games: one install stream
        for r in games:
            assert abs(sh.entries[r][1] - fs.stat(r).mtime) <= shm.FAT_TIME_S, r
