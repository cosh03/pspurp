"""Sync core: the shadow card + CardFS replay give the same card as the classic USB sync."""
import json
import shutil
from pathlib import Path

import pytest

from pspurp.core import card_times, cardfs, saves, shadow as shadowmod, sync, sync_core, twoway
from pspurp.core.library import Library
from pspurp.core.settings import Layout
from pspurp.core.twoway import Selection

from test_twoway import world  # noqa: F401 - fixture

PG, LA = Layout.PER_GAME, Layout.PSPURP
VOLATILE = {"updated", "time", "stamp", "synced_at", "free_mb", "free_before_mb", "free_after_mb", "app_version"}


def _norm(p: Path):
    data = p.read_bytes()
    if p.suffix.lower() == ".json":
        try:
            d = json.loads(data)
        except ValueError:
            return data

        def strip(x):
            if isinstance(x, dict):
                return {k: strip(v) for k, v in x.items() if k not in VOLATILE}
            if isinstance(x, list):
                return [strip(v) for v in x]
            return x
        return strip(d)
    return data


def tree(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if rel.lower().endswith("last_sync.json"):
            continue
        out[rel] = None if p.is_dir() else _norm(p)
    return out


def clone(lib: Library, card: Path, tmp: Path) -> tuple[Library, Path]:
    shutil.copytree(lib.root, tmp / "lib2", symlinks=True)
    shutil.copytree(card, tmp / "card2", symlinks=True)
    return Library(tmp / "lib2"), tmp / "card2"


def shadow_sync(lib2, card2, layout, tmp, select=Selection.proposed, home_menu=None):
    fs = cardfs.MountedCardFS(card2)
    sh = sync_core.shadow_for(lib2, "t")
    sh.verify(fs)
    p = sync_core.plan(lib2, sh, layout, free=fs.free_bytes(), total=fs.free_bytes(), home_menu=home_menu)
    return sh, sync_core.run(lib2, sh, fs, p, select(p), layout=layout, home_menu=home_menu)


def test_shadow_sync_equals_classic_sync(lib, card, world, tmp_path):
    lib2, card2 = clone(lib, card, tmp_path)
    plan = twoway.plan_two_way(lib, card, PG)
    res = twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    assert not res.failed
    sh, out = shadow_sync(lib2, card2, PG, tmp_path)
    assert not out.failed and not out.cancelled, out.failed
    assert tree(card2) == tree(card)
    # the shadow mirrors the card it wrote (sizes); the next plan has nothing left but the new hand copy
    p2 = sync_core.plan(lib2, sh, PG)
    left = [it for it in p2.items if it.game_action or it.save_action]
    assert len(left) == 1 and left[0].hand_copied


def test_shadow_sync_pspurp_layout_and_saves(lib, card, world, tmp_path):
    lib2, card2 = clone(lib, card, tmp_path)
    plan = twoway.plan_two_way(lib, card, LA)
    res = twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    assert not res.failed
    sh, out = shadow_sync(lib2, card2, LA, tmp_path)
    assert not out.failed, out.failed
    t1, t2 = tree(card), tree(card2)
    assert {k for k in t1 if t1[k] != t2.get(k)} | {k for k in t2 if k not in t1} == set()
    # the hand copy moved as one folder rename, not a copy
    assert any(o.kind == "move" for o in out.ops.moves)
    # placeholders never reached the card
    for p in card2.rglob("*"):
        if p.is_file():
            assert shadowmod.placeholder_info(p) is None, p


def test_shadow_placeholders_and_seeded_hashes(lib, card, world, tmp_path):
    fs = cardfs.MountedCardFS(card)
    sh = sync_core.shadow_for(lib, "x")
    sh.verify(fs)
    ad = sh.path("PSP/GAME/AlphaGame")
    assert (ad / "Save01.lsd").read_bytes() == b"alpha-new"           # saves are real
    assert json.loads((ad / "pspurp.json").read_text())["game_id"] == world["a"].id
    rel = next(r for r, e in sh.entries.items() if r.startswith("PSP/GAME/AlphaGame/") and not e[3])
    big = sh.path(rel)
    assert shadowmod.placeholder_info(big) is not None and big.stat().st_size == (card / rel).stat().st_size
    e = sh.entries[rel]
    assert e[2] and not e[3]                                           # sha from the manifest, placeholder
    sh.seed_caches()
    assert sync._cached_sha(big) == e[2] == sync.file_sha256(card / rel)
    # a plan on the shadow equals the plan on the card
    # (hand copies: their files' hashes are unknown in the shadow, so the plan rewrites all of them)
    a = {it.key: (it.game_action, it.save_action, it.hand_copied or it.game_bytes)
         for it in twoway.plan_two_way(lib, card, PG).items}
    b = {it.key: (it.game_action, it.save_action, it.hand_copied or it.game_bytes)
         for it in sync_core.plan(lib, sh, PG).items}
    assert {k: v for k, v in a.items() if k in b} == {k: v for k, v in b.items() if k in a}


def test_shadow_sync_over_psplink_transfer_fake_psp(lib, card, world, tmp_path):
    """The same sync, written through psplink_transfer to its fake PSP engine: same card as the classic sync."""
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    lib2, card2 = clone(lib, card, tmp_path)
    plan = twoway.plan_two_way(lib, card, LA)
    assert not twoway.run_two_way(plan, Selection.proposed(plan), lib=lib).failed
    fake = FakePsp(card2)
    installs = []
    real = cardfs.PspTransferLink.install_folder

    def counting(self, dest, stage, items, **kw):
        installs.append((dest, len(items)))
        return real(self, dest, stage, items, **kw)
    real_many = cardfs.PspTransferLink.install_folders

    def counting_many(self, groups, **kw):
        installs.extend((g[0], len(g[2])) for g in groups)
        streams.append(len(groups))
        return real_many(self, groups, **kw)
    streams: list = []
    cardfs.PspTransferLink.install_folder = counting
    cardfs.PspTransferLink.install_folders = counting_many
    try:
        _fake_sync(lib2, card2, fake, pt)
    finally:
        cardfs.PspTransferLink.install_folder = real
        cardfs.PspTransferLink.install_folders = real_many
    assert streams and max(streams) > 1                            # several folders in one stream
    t1, t2 = tree(card), tree(card2)
    assert {k for k in t1 if t1[k] != t2.get(k)} | {k for k in t2 if k not in t1} == set()
    dests = {d for d, _n in installs}
    assert "ms0:/PSP/GAME/PSPURPLINK" in dests                    # the link comes with the launcher
    assert any(d.startswith("ms0:/PSP/GAME/PSPURP/games/") for d in dests)   # new games: one rename each
    assert not (card2 / "PSP/PSPURP/staging").exists()


def _fake_sync(lib2, card2, fake, pt):
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.link_cardfs(t)
        sh = sync_core.shadow_for(lib2, "fake")
        sh.verify(fs)
        p = sync_core.plan(lib2, sh, LA, free=1 << 30, total=2 << 30)
        out = sync_core.run(lib2, sh, fs, p, Selection.proposed(p))
    assert not out.failed, (out.failed, out.replay.failed)


def test_cancelled_replay_leaves_a_consistent_shadow(lib, card, world, tmp_path):
    from pspurp.core.jobs import CancelToken
    fs = cardfs.MountedCardFS(card)
    sh = sync_core.shadow_for(lib, "c")
    sh.verify(fs)
    p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    tok = CancelToken()
    real_push = fs.push_batch

    def push_then_cancel(items, on_bytes=None, cancelled=None):
        r = real_push(items[:1], on_bytes, None)       # one file lands, then the owner presses Cancel
        tok.cancel()
        r.cancelled = len(items) > 1
        return r
    fs.push_batch = push_then_cancel
    out = sync_core.run(lib, sh, fs, p, Selection.proposed(p), cancel=tok)
    assert out.cancelled and out.reread
    fs.push_batch = real_push
    # the shadow agrees with the card again: a fresh full read changes nothing the plan cares about
    p2 = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    sh2 = sync_core.shadow_for(lib, "c2")
    sh2.verify(fs)
    p3 = sync_core.plan(lib, sh2, LA, free=1 << 30, total=2 << 30)
    summary = lambda pl: sorted((it.title, str(it.game_action), str(it.save_action)) for it in pl.items)
    assert summary(p2) == summary(p3) and any(it.game_action for it in p2.items)
    # and a second sync finishes the job
    out2 = sync_core.run(lib, sh, fs, p2, Selection.proposed(p2))
    assert not out2.failed and not out2.cancelled


def test_stop_before_the_card_is_written_defers_the_read_back(lib, card, world, tmp_path):
    """Stop during the shadow run: nothing reaches the card, no read over the link and no snapshot while stopping;
    the folders the run touched are read back before the next plan, which then matches a fresh read."""
    from pspurp.core import psp_snapshot
    from pspurp.core.jobs import CancelToken
    fs = cardfs.MountedCardFS(card)
    sh = sync_core.shadow_for(lib, "d")
    sh.verify(fs)
    p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    before, snap = tree(card), psp_snapshot.load(lib)
    tok, msgs = CancelToken(), []

    def progress(f, msg):
        msgs.append(msg)
        if msg.startswith("Getting"):
            tok.cancel()             # the owner presses Stop while the first game is got ready
    reads = []
    real_manifest = fs.manifest
    fs.manifest = lambda s: reads.append(s) or real_manifest(s)
    out = sync_core.run(lib, sh, fs, p, Selection.proposed(p), progress=progress, cancel=tok, layout=LA,
                        defer_reread=True)
    assert out.cancelled and not out.replay.written and out.deferred and not reads
    assert sh.meta["reread"] == out.deferred and psp_snapshot.load(lib) == snap
    assert tree(card) == before
    assert not any(m.startswith(("Copying “", "Finishing writing")) for m in msgs), msgs
    fs.manifest = real_manifest
    assert sh.reread_deferred(fs) and not sh.meta.get("reread") and not sh.reread_deferred(fs)
    p2 = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    sh2 = sync_core.shadow_for(lib, "d2")
    sh2.verify(fs)
    p3 = sync_core.plan(lib, sh2, LA, free=1 << 30, total=2 << 30)
    summary = lambda pl: sorted((it.title, str(it.game_action), str(it.save_action)) for it in pl.items)
    assert summary(p2) == summary(p3) and any(it.game_action for it in p2.items)
    out2 = sync_core.run(lib, sh, fs, p2, Selection.proposed(p2))
    assert not out2.failed and not out2.cancelled


def test_a_full_read_covers_deferred_folders(lib, card, world, tmp_path):
    fs = cardfs.MountedCardFS(card)
    sh = sync_core.shadow_for(lib, "e")
    sh.verify(fs)
    sh.defer_reread(["PSP/GAME/A", "PSP/SAVEDATA/B"])
    sh.verify(fs, ["PSP/GAME"], full=False)
    assert sh.meta["reread"] == ["PSP/SAVEDATA/B"]
    sh.verify(fs)
    assert "reread" not in sh.meta


@pytest.mark.parametrize("backend", ["mounted", "link"])
def test_install_folder_swaps_whole_folders(tmp_path, backend):
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    card = tmp_path / "card"
    old = card / "PSP/GAME/PSPURP/games/g"
    old.mkdir(parents=True)
    (old / "a.bin").write_bytes(b"old-a")
    (old / "gone.bin").write_bytes(b"old")
    items = [cardfs.PushItem("PSP/GAME/PSPURP/games/g/a.bin", b"new-a"),
             cardfs.PushItem("PSP/GAME/PSPURP/games/g/sub/b.bin", b"new-b")]
    t = None
    if backend == "mounted":
        fs = cardfs.MountedCardFS(card)
    else:
        t = pt.PspTransfer.connect(FakePsp(card).connector)
        fs = cardfs.link_cardfs(t)
    try:
        r = fs.install_folder("PSP/GAME/PSPURP/games/g", items, replace=True)
        assert r.ok and sorted(r.done) == sorted(i.rel for i in items)
        assert (old / "a.bin").read_bytes() == b"new-a" and (old / "sub/b.bin").read_bytes() == b"new-b"
        assert not (old / "gone.bin").exists()
        assert not any((card / "PSP/PSPURP/staging").glob("*"))
        # a new folder next to it
        r = fs.install_folder("PSP/GAME/PSPURP/games/h", [cardfs.PushItem("PSP/GAME/PSPURP/games/h/x", b"x")])
        assert r.ok and (card / "PSP/GAME/PSPURP/games/h/x").read_bytes() == b"x"
    finally:
        if t is not None:
            t.close()


def test_real_psptransfer_no_space_is_a_clear_stop(lib, card, world, tmp_path):
    """Real PspTransfer + the fake PSP engine: XE_SPACE stops the sync with a plain message, nothing half-written,
    and the shadow agrees with the card afterwards."""
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.link_cardfs(t)
        assert fs.free_bytes() == fake.free_bytes
        sh = sync_core.shadow_for(lib, "space")
        sh.verify(fs)
        p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
        fake.free_bytes = 4096                         # the stick filled up meanwhile
        out = sync_core.run(lib, sh, fs, p, Selection.proposed(p))
        msg = out.failed["PSP"]
        assert "memory stick is full" in msg and "MB are free" in msg and "sync again" in msg, msg
        assert out.replay.no_space and "Beta Game" in out.replay.half_written     # named: not on the PSP yet
        assert not out.cancelled
        assert not list(card.rglob("*.part")) and not any((card / "PSP/PSPURP/staging").glob("*"))
        fake.free_bytes = 8 << 30
        sh2 = sync_core.shadow_for(lib, "space2")
        sh2.verify(fs)
        p2 = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
        p3 = sync_core.plan(lib, sh2, LA, free=1 << 30, total=2 << 30)
        summary = lambda pl: sorted((it.title, str(it.game_action), str(it.save_action)) for it in pl.items)  # noqa: E731
        assert summary(p2) == summary(p3)
        out2 = sync_core.run(lib, sh, fs, p2, Selection.proposed(p2))
        assert not out2.failed, out2.failed


@pytest.mark.parametrize("dst", [0, 1])
def test_card_times_are_psp_local_and_reported_as_utc(tmp_path, dst, monkeypatch):
    """FAT keeps local times: a PSP at UTC+2 (+1 h summer time) writes 14:00 local for 12:00 UTC (11:00 with dst).
    Both CardFS backends report UTC and write local, so saves compare correctly with the PC's times."""
    import os
    from pspurp.core.link_state import parse_hello
    h = parse_hello(f"pspurp-hello=1\ntz_offset_min=120\ndst={dst}\n")
    zone = card_times.psp_zone_s(h.tz_offset_min, h.dst)
    assert zone == (120 + 60 * dst) * 60
    card = tmp_path / "card"
    f = card / "PSP/SAVEDATA/X/DATA.BIN"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"save")
    utc = 1796330000
    os.utime(f, (utc + zone, utc + zone))            # what the PSP's FAT time looks like read raw
    from test_pending import FakeLink
    link = cardfs.LinkCardFS(FakeLink(card))
    link.set_psp_zone(zone)
    assert link.manifest("PSP")["PSP/SAVEDATA/X/DATA.BIN"].mtime == utc
    assert link.stat("PSP/SAVEDATA/X/DATA.BIN").mtime == utc
    r = link.push_batch([cardfs.PushItem("PSP/SAVEDATA/X/NEW.BIN", b"pc", mtime=utc - 100)])
    assert r.ok and int(os.stat(card / "PSP/SAVEDATA/X/NEW.BIN").st_mtime) == utc - 100 + zone
    assert cardfs.MountedCardFS(card, psp_zone=zone).times is card_times.AS_IS     # a folder that is no FAT stick
    monkeypatch.setattr(card_times, "on_fat", lambda root: True)
    mounted = cardfs.MountedCardFS(card, psp_zone=zone)
    off = card_times.fat_mount_offset_s(card)            # not a vfat mount here: 0
    assert off == 0 and mounted.times.zone_s == zone
    assert mounted.manifest("PSP")["PSP/SAVEDATA/X/DATA.BIN"].mtime == utc
    pulled = tmp_path / "pc"
    mounted.pull(["PSP/SAVEDATA/X/DATA.BIN"], pulled)
    assert int((pulled / "PSP/SAVEDATA/X/DATA.BIN").stat().st_mtime) == utc


def test_fat_mount_offset_reads_vfat_options(tmp_path):
    m = tmp_path / "mounts"
    m.write_text("/dev/sdb1 /run/media/u/PSP vfat rw,uid=1000,tz=UTC 0 0\n"
                 "/dev/sdc1 /mnt/x vfat rw,time_offset=120 0 0\n")
    assert card_times.fat_mount_offset_s(Path("/run/media/u/PSP"), str(m)) == 0
    assert card_times.fat_mount_offset_s(Path("/mnt/x/PSP"), str(m)) == 7200


class _PspRenameQuirk:
    """The real PSP's FAT driver: a rename into ANOTHER folder renames in place under the new name and says ok."""

    def __init__(self, t, card: Path, drop: bool = False):
        self.t, self.card, self.drop = t, card, drop
        self.real = t.rename_batch

    def __call__(self, pairs, overwrite=False):
        import os
        out = []
        for a, b in pairs:
            ra, rb = cardfs.card_rel(a), cardfs.card_rel(b)
            if self.drop:                             # "ok" and nothing happened
                out += self.real([], overwrite)
                from pspurp.core.psplink_transfer import FileResult
                out.append(FileResult(a, "ok"))
                continue
            if ra.rpartition("/")[0] != rb.rpartition("/")[0]:
                os.rename(self.card / ra, self.card / ra.rpartition("/")[0] / rb.rpartition("/")[2])
                from pspurp.core.psplink_transfer import FileResult
                out.append(FileResult(a, "ok"))
            else:
                out += self.real([(a, b)], overwrite)
        return out


def test_new_game_folder_lands_in_place_on_a_psp_that_cannot_rename_across_folders(lib, card, world, tmp_path):
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    with pt.PspTransfer.connect(fake.connector) as t:
        t.rename_batch = _PspRenameQuirk(t, card)
        fs = cardfs.link_cardfs(t)
        sh = sync_core.shadow_for(lib, "quirk")
        sh.verify(fs)
        p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
        out = sync_core.run(lib, sh, fs, p, Selection.proposed(p))
        assert not out.failed, (out.failed, out.replay.failed)
    b = world["b"]
    assert (card / f"PSP/GAME/PSPURP/games/{b.id}/RPG_RT.ldb").is_file()
    assert not [d for d in card.rglob("*") if ".pspurp-stage-" in d.name or ".pspurp-old-" in d.name]
    # the hand copy moved into games/<id> across folders: copied there, old folder gone
    g = world["g"]
    assert (card / f"PSP/GAME/PSPURP/games/{g.id}/RPG_RT.ldb").is_file() and not (card / "PSP/GAME/GammaHand").exists()


def test_a_rename_that_silently_does_nothing_is_not_marked_synced(lib, card, world, tmp_path):
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    b = world["b"]
    with pt.PspTransfer.connect(fake.connector) as t:
        t.rename_batch = _PspRenameQuirk(t, card, drop=True)
        fs = cardfs.link_cardfs(t)
        sh = sync_core.shadow_for(lib, "drop")
        sh.verify(fs)
        p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
        sel = Selection.proposed(p)
        out = sync_core.run(lib, sh, fs, p, sel)
        assert out.failed                                         # surfaces as "didn't sync"
        assert not (card / f"PSP/GAME/PSPURP/games/{b.id}").exists()
        p2 = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
        assert p2.get(b.id).game_action == twoway.Direction.TO_PSP     # offered again


def test_link_calls_from_two_threads_never_interleave_on_the_session(tmp_path):
    """The worker's stat_many / get_clock and the sync thread's install_folders share one link session: the
    LinkCardFS lock keeps them apart (an interleaved request garbles the replies)."""
    import threading
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    card = tmp_path / "card"
    (card / "PSP/GAME").mkdir(parents=True)
    t = pt.PspTransfer.connect(FakePsp(card).connector)
    fs = cardfs.link_cardfs(t)
    link = fs.t
    inside, overlaps, errors = threading.Event(), [], []
    real_inst, real_stat, real_clock = link.install_folders, link.stat_many, link.get_clock

    def inst(*a, **kw):
        inside.set()
        try:
            return real_inst(*a, **kw)
        finally:
            inside.clear()

    def watch(fn):
        def call(*a, **kw):
            if inside.is_set():
                overlaps.append(fn.__name__)
            return fn(*a, **kw)
        return call
    link.install_folders, link.stat_many, link.get_clock = inst, watch(real_stat), watch(real_clock)
    G = "PSP/GAME/PSPURP/games/"
    done = threading.Event()

    def other():
        try:
            while not done.is_set():
                fs.stat_many([G + "g0/f0.bin", "PSP/GAME"])
                fs.get_clock()
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    th = threading.Thread(target=other)
    try:
        th.start()
        for _ in range(3):
            rs = fs.install_folders([(G + f"g{k}", [cardfs.PushItem(G + f"g{k}/f{i}.bin", bytes([k, i]) * 40000)
                                                   for i in range(3)], True) for k in range(3)])
            assert all(r.ok for r in rs), [r.failed for r in rs]
    finally:
        done.set()
        th.join(10)
        t.close()
    assert not errors and not overlaps
    assert all((card / G / f"g{k}/f{i}.bin").read_bytes() == bytes([k, i]) * 40000 for k in range(3) for i in range(3))


def test_install_folders_puts_every_game_in_one_stream(tmp_path):
    """Several whole-folder installs over pspurp-link: one streamed batch (one SBEGIN) for all games, an update
    swapped in place, a failed game left as it was, no staging leftovers."""
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    card = tmp_path / "card"
    old = card / "PSP/GAME/PSPURP/games/g"
    old.mkdir(parents=True)
    (old / "a.bin").write_bytes(b"old-a")
    (old / "gone.bin").write_bytes(b"old")
    fake = FakePsp(card)
    t = pt.PspTransfer.connect(fake.connector)
    fs = cardfs.link_cardfs(t)
    G = "PSP/GAME/PSPURP/games/"
    try:
        rs = fs.install_folders([
            (G + "g", [cardfs.PushItem(G + "g/a.bin", b"new-a"), cardfs.PushItem(G + "g/sub/b.bin", b"new-b")], True),
            (G + "h", [cardfs.PushItem(G + "h/x", b"x")], False),
            (G + "i", [cardfs.PushItem(G + "i/y", b"y" * 3000)], False)])
        assert [r.ok for r in rs] == [True, True, True], [r.failed for r in rs]
        assert sum(1 for typ, _p in fake.log if typ in (pt.T_SBEGIN, pt.T_BATCH)) == 1
        assert (old / "a.bin").read_bytes() == b"new-a" and (old / "sub/b.bin").read_bytes() == b"new-b"
        assert not (old / "gone.bin").exists()
        assert (card / G / "h/x").read_bytes() == b"x" and (card / G / "i/y").stat().st_size == 3000
        assert not any((card / "PSP/PSPURP/staging").glob("*"))
    finally:
        t.close()


def test_non_ascii_names_land_under_the_psp_name_over_usb_and_link(lib, card, tmp_path):
    # #94: the PSP's FAT driver reads the UTF-8 its programs pass as Shift-JIS, so "café" lives on the stick as
    # "cafﾃｩ". USB storage must write that name (what the link gets from the PSP itself), and read it back as "café".
    from test_twoway import game_src
    from pspurp.core import names
    from pspurp.core.importer import import_game
    from pspurp.core.psplink_fake import FakePsp
    from pspurp.core import psplink_transfer as pt
    src = game_src(tmp_path / "s" / "Kana", "Kana Game")
    (src / "Sound" / "café.wav").write_bytes((src / "Sound" / "Beep.wav").read_bytes())
    (src / "Sound" / "ひらがな.wav").write_bytes((src / "Sound" / "Beep.wav").read_bytes() + b"k")
    import_game(src, lib)
    lib2, card2 = clone(lib, card, tmp_path)
    sh, out = shadow_sync(lib, card, PG, tmp_path)
    assert not out.failed, out.failed
    on_card = {p.relative_to(card).as_posix() for p in card.rglob("*")}
    assert any(r.endswith("/Sound/" + names.fat_name("café.wav")) for r in on_card)
    assert any(r.endswith("/Sound/" + names.fat_name("ひらがな.wav")) for r in on_card)
    assert not any(r.endswith("café.wav") or r.endswith("ひらがな.wav") for r in on_card)
    # read back: same names, nothing left to do
    sh.verify(cardfs.MountedCardFS(card))
    p2 = sync_core.plan(lib, sh, PG)
    assert not [it for it in p2.items if it.game_action], [it.title for it in p2.items if it.game_action]
    # the same sync over the link (a PSP that stores names like the real one) leaves the same stick
    fake = FakePsp(card2)
    fake.fat_names = True
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.link_cardfs(t)
        sh2 = sync_core.shadow_for(lib2, "fake")
        sh2.verify(fs)
        p = sync_core.plan(lib2, sh2, PG, free=1 << 30, total=2 << 30)
        res = sync_core.run(lib2, sh2, fs, p, Selection.proposed(p), layout=PG)
    assert not res.failed
    game = lambda root: {p.relative_to(root).as_posix() for p in (root / "PSP/GAME").rglob("*")  # noqa: E731
                         if "Kana" in p.relative_to(root).as_posix()}
    assert game(card2) == game(card) and game(card)


def _kana_game(lib, tmp_path):
    from test_twoway import game_src
    from pspurp.core.importer import import_game
    src = game_src(tmp_path / "s" / "Kana", "Kana Game")
    (src / "Sound" / "café.wav").write_bytes((src / "Sound" / "Beep.wav").read_bytes())
    return import_game(src, lib)


def test_plan_for_a_mounted_stick_goes_through_the_shadow(lib, card, tmp_path):
    # #94: the classic Sync / Manage "Update" hand over the stick's folder: planned on its shadow and replayed
    # through MountedCardFS, so the file gets the PSP's name; a shadow's mirror is planned as it is
    from pspurp.core import names, shadow as shadowmod
    g = _kana_game(lib, tmp_path)
    assert not shadowmod.is_mirror(card)
    p = sync_core.plan_for(lib, card, PG)
    assert p.stick is not None and shadowmod.is_mirror(p.card_root) and p.card_root != card
    sel = Selection.proposed(p)
    sel.games = {k: (k == g.id) for k in sel.games}
    res = sync_core.run_plan(p, sel, lib=lib)
    assert not res.failed and not res.cancelled, res.failed
    on_card = {q.name for q in card.rglob("*")}
    assert names.fat_name("café.wav") in on_card and "café.wav" not in on_card
    again = sync_core.plan_for(lib, card, PG)                     # read back: nothing left for that game
    assert not again.get(g.id).game_action
    mirror = sync_core.plan_for(lib, p.card_root, PG)            # the mirror itself: the classic plan
    assert getattr(mirror, "stick", None) is None and mirror.card_root == p.card_root


def test_classic_run_plan_without_a_stick_is_run_two_way(lib, card, tmp_path):
    g = _kana_game(lib, tmp_path)
    p = twoway.plan_two_way(lib, card, PG)
    res = sync_core.run_plan(p, Selection.proposed(p), lib=lib)
    assert not res.failed and any(q.name == "café.wav" for q in card.rglob("*"))   # (the old direct write)
    assert g.id


@pytest.mark.parametrize("backend", ["mounted", "link"])
def test_removing_a_game_whose_folder_holds_unopenable_names_says_so(lib, card, world, tmp_path, backend):
    # REVIEW-N94: a computer copied "naïve.wav" / "Ó fond.txt" into a game folder as themselves; no PSP program (the
    # link included) can delete them, so removing the game leaves the folder: the sync reports it, pointing at
    # USB drive mode / Fix names, instead of saying nothing
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    a, ad = world["a"], world["ad"]
    (ad / "Save01.lsd").unlink()
    (ad / "naïve.wav").write_bytes(b"n")
    (ad / "Music").mkdir(exist_ok=True)
    (ad / "Music" / "Ó fond.txt").write_bytes(b"j")
    t = None
    if backend == "mounted":
        fs = cardfs.MountedCardFS(card)
    else:
        fake = FakePsp(card)
        fake.fat_names = True
        t = pt.PspTransfer.connect(fake.connector)
        fs = cardfs.link_cardfs(t)
    try:
        sh = sync_core.shadow_for(lib, backend)
        sh.verify(fs)
        assert not any("naïve" in r or "Ó fond" in r for r in sh.entries), sorted(sh.entries)
        fs.manifest(ad.relative_to(card).as_posix())
        assert len(fs.foreign_names) == 2, fs.foreign_names
        lib.set_psp_sync(a.id, False)               # "Keep on PC only", then remove it from the PSP
        p = sync_core.plan(lib, sh, PG, free=1 << 30, total=2 << 30)
        sel = Selection.proposed(p)
        sel.games = {k: False for k in sel.games}
        sel.saves = {k: None for k in sel.saves}
        sel.remove = {a.id: True}
        out = sync_core.run(lib, sh, fs, p, sel)
    finally:
        if t is not None:
            t.close()
    rel = ad.relative_to(card).as_posix()
    assert rel in out.failed and "can't open" in out.failed[rel] and "USB drive" in out.failed[rel], out.failed
    assert "2 files" in out.failed[rel]
    assert ad.is_dir() and (ad / "naïve.wav").exists() and not (ad / "RPG_RT.ldb").exists()
