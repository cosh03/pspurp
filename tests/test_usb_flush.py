"""USB storage writes are flushed as they go (card.flush_paced): an unplug / the PSP leaving USB mode mid-sync loses
at most FLUSH_EVERY_S of FAT / directory writes (Street 2026-12-10: ~7 MB lost when the PSP left mid-write)."""
from __future__ import annotations

import errno
import hashlib
import os
import sys
from pathlib import Path

import pytest

from pspurp.core import card as cardmod
from pspurp.core import cardfs, sync


linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux' own calls (Windows: test_windows_os.py)")


@linux_only
def test_is_fat_dev_reads_mountinfo(tmp_path: Path, monkeypatch) -> None:
    mi = tmp_path / "mountinfo"
    mi.write_text("22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw\n"
                  "90 22 8:17 / /run/media/u/PSP rw,nosuid shared:50 - vfat /dev/sdb1 rw,uid=1000\n")
    monkeypatch.setattr(cardmod, "_fat_dev", {})
    assert cardmod._is_fat_dev(os.makedev(8, 17), str(mi))
    assert not cardmod._is_fat_dev(os.makedev(8, 2), str(mi))
    assert not cardmod._is_fat_dev(os.makedev(9, 9), str(mi))      # not mounted: no
    assert not cardmod._is_fat_dev(os.makedev(7, 7), str(tmp_path / "missing"))


def test_flush_paced_only_fat_and_at_most_every_interval(tmp_path: Path, monkeypatch) -> None:
    flushed = []
    monkeypatch.setattr(cardmod, "_syncfs", lambda p: flushed.append(p))
    monkeypatch.setattr(cardmod, "_flush_last", {})
    monkeypatch.setattr(cardmod, "_on_fat", lambda path, dev: False)
    assert not cardmod.flush_paced(tmp_path, now=0.0) and not flushed      # the PC's own disk: never
    monkeypatch.setattr(cardmod, "_on_fat", lambda path, dev: True)
    assert cardmod.flush_paced(tmp_path, now=10.0)                          # first write: at once
    assert not cardmod.flush_paced(tmp_path, now=10.5)
    assert cardmod.flush_paced(tmp_path, every=1.0, now=11.0)
    assert len(flushed) == 2
    assert not cardmod.flush_paced(tmp_path / "gone", now=99.0)             # vanished (unplugged): nothing


def _counting(monkeypatch) -> list:
    calls = []
    monkeypatch.setattr(cardmod, "flush_paced", lambda p, *a, **k: calls.append(Path(p)) or True)
    return calls


def test_mounted_cardfs_flushes_per_file_delete_and_move(tmp_path: Path, monkeypatch) -> None:
    calls = _counting(monkeypatch)
    fs = cardfs.MountedCardFS(tmp_path)
    blobs = [b"a" * 10, b"b" * 20, b"c" * 30]
    items = [cardfs.PushItem(f"PSP/GAME/X/f{i}.bin", b, len(b), hashlib.sha256(b).hexdigest()) for i, b in enumerate(blobs)]
    assert fs.push_batch(items).ok
    assert len(calls) == 3                       # one per file (the rename + mtime after its fsync)
    fs.delete_batch(["PSP/GAME/X/f0.bin"])
    assert len(calls) == 4
    fs.rename("PSP/GAME/X/f1.bin", "PSP/GAME/X/g1.bin")
    assert len(calls) == 5
    r = fs.install_folder("PSP/GAME/Y", [cardfs.PushItem("PSP/GAME/Y/a.bin", b"z", 1, hashlib.sha256(b"z").hexdigest())])
    assert r.ok and (tmp_path / "PSP/GAME/Y/a.bin").read_bytes() == b"z"
    assert len(calls) == 7                       # the staged file + the folder moved into place


def test_classic_usb_sync_copy_flushes(tmp_path: Path, monkeypatch) -> None:
    calls = _counting(monkeypatch)
    src = tmp_path / "src.bin"
    src.write_bytes(b"hello")
    sf = sync.StagedFile(src, 5, hashlib.sha256(b"hello").hexdigest())
    dst = tmp_path / "card" / "PSP" / "GAME" / "X" / "a.bin"
    sync._copy_verified(sf, dst, None, lambda n: None)
    assert dst.read_bytes() == b"hello" and calls == [dst.parent]
    (dst.parent / "b.bin").write_bytes(b"x")
    sync._delete_managed(dst.parent, ["b.bin"])
    assert len(calls) == 2


# ---- the stick stops taking writes mid-sync (USB reset -> "medium may have changed" -> offline / read-only) ----
from conftest import make_game
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout
from pspurp.core.sync import ActionKind, SyncState


@pytest.fixture
def two_games(lib, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha Game", full_package=True), lib)
    b = import_game(make_game(tmp_path / "s2" / "Beta", title="Beta Game", full_package=True), lib)
    return a, b


class FakeStick:
    """flush_paced as on a FAT stick that goes away once a path containing ``dies_at`` is flushed."""
    def __init__(self, dies_at: str) -> None:
        self.dies_at, self.dead, self.good, self.t = dies_at, False, None, 0.0

    def flush(self, path, *a, **k):
        import time
        if self.dead or self.dies_at in str(path):
            self.dead = True
            raise cardmod.CardLost(cardmod.CARD_LOST_MSG)
        self.good = time.monotonic()
        return True


def test_card_lost_mid_sync_stops_reports_and_recopies(lib, card, two_games, monkeypatch):
    a, b = two_games
    stick = FakeStick("BetaGame")
    monkeypatch.setattr(cardmod, "flush_paced", stick.flush)
    monkeypatch.setattr(cardmod, "last_good_flush", lambda p: stick.good)
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id])
    assert [x.kind for x in plan.actions] == [ActionKind.COPY, ActionKind.COPY]
    res = sync.run_sync(plan)
    assert res.card_lost == cardmod.CARD_LOST_MSG and res.failed["Memory stick"] == cardmod.CARD_LOST_MSG
    # Alpha finished after the last flush that worked (its manifest), Beta was running: both go again
    assert res.failed["Alpha Game"] == sync.LOST_GAME_MSG and res.failed["Beta Game"] == sync.LOST_GAME_MSG
    assert not res.done
    assert sync.unflushed_ids() == {a.id, b.id}
    # back (remounted): the suspects are not "synced" even though sizes match, and are copied again in full
    monkeypatch.setattr(cardmod, "flush_paced", lambda *x, **k: True)
    st = sync.card_status(lib, card, Layout.PER_GAME).games
    assert st[a.id].state == SyncState.OUTDATED and st[a.id].damaged > 0
    plan2 = sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id])
    pa = next(x for x in plan2.actions if x.game_id == a.id)
    assert set(pa.copy) == set(plan.actions[0].copy)
    res2 = sync.run_sync(plan2)
    assert not res2.failed and not res2.card_lost and sync.unflushed_ids() == set()
    assert set(st.state for st in sync.card_status(lib, card, Layout.PER_GAME).games.values()) == {SyncState.SYNCED}


def test_a_game_done_in_the_same_clock_tick_as_the_last_flush_goes_again(lib, card, two_games, monkeypatch):
    """Windows' clock stands still for 15.6 ms: nobody knows which came first, so the game isn't taken as safe."""
    a, b = two_games
    stick = FakeStick("BetaGame")
    monkeypatch.setattr(cardmod, "flush_paced", stick.flush)
    monkeypatch.setattr(cardmod, "last_good_flush", lambda p: stick.good)
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id])
    with monkeypatch.context() as m:
        m.setattr("time.monotonic", lambda: 100.0)
        res = sync.run_sync(plan)
    assert res.failed["Alpha Game"] == res.failed["Beta Game"] == sync.LOST_GAME_MSG and not res.done


def test_flushed_games_are_kept_and_the_rest_not_started(lib, card, two_games, monkeypatch):
    a, b = two_games
    stick = FakeStick("BetaGame")
    monkeypatch.setattr(cardmod, "flush_paced", stick.flush)
    monkeypatch.setattr(cardmod, "last_good_flush", lambda p: 1e18)   # everything before the loss was flushed
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id])
    res = sync.run_sync(plan)
    assert [x.game_id for x in res.done] == [a.id] and "Alpha Game" not in res.failed
    assert res.failed["Beta Game"] == sync.LOST_GAME_MSG and sync.unflushed_ids() == {b.id}


def test_write_error_on_a_read_only_stick_is_a_card_loss(lib, card, two_games, monkeypatch):
    a, b = two_games
    real = sync._copy_verified

    def copy(sf, dst, cancel, on_bytes):
        if "AlphaGame" in str(dst):
            raise OSError(errno.EIO, "Input/output error")
        real(sf, dst, cancel, on_bytes)
    monkeypatch.setattr(sync, "_copy_verified", copy)
    monkeypatch.setattr(cardmod, "card_broken", lambda p: "read-only")
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id]))
    assert res.card_lost and res.failed["Alpha Game"] == sync.LOST_GAME_MSG
    assert res.failed["Beta Game"] == sync.NOT_SYNCED_MSG          # never started: nothing written after the loss
    assert not (card / "PSP" / "GAME" / "BetaGame").exists()


def test_plain_write_error_on_a_healthy_stick_still_continues(lib, card, two_games, monkeypatch):
    a, b = two_games
    real = sync._copy_verified

    def copy(sf, dst, cancel, on_bytes):
        if "AlphaGame" in str(dst):
            raise OSError(errno.ENOSPC, "No space")
        real(sf, dst, cancel, on_bytes)
    monkeypatch.setattr(sync, "_copy_verified", copy)
    monkeypatch.setattr(cardmod, "card_broken", lambda p: "")
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id]))
    assert not res.card_lost and "Alpha Game" in res.failed and [x.game_id for x in res.done] == [b.id]


@linux_only
def test_card_broken_read_only_after_writable_offline_gone(tmp_path, monkeypatch):
    import types
    flags = {"f": 0}
    monkeypatch.setattr(cardmod, "_rw_seen", set())
    monkeypatch.setattr(cardmod.os, "statvfs", lambda p: types.SimpleNamespace(f_flag=flags["f"]))
    monkeypatch.setattr(cardmod, "_dev_offline", lambda dev: False)
    flags["f"] = os.ST_RDONLY
    assert cardmod.card_broken(tmp_path) == ""                 # read-only from the start: a locked stick, not a loss
    flags["f"] = 0
    assert cardmod.card_broken(tmp_path) == ""
    flags["f"] = os.ST_RDONLY
    assert cardmod.card_broken(tmp_path) == "read-only"        # vfat remounted it after an I/O error
    monkeypatch.setattr(cardmod, "_dev_offline", lambda dev: True)
    assert cardmod.card_broken(tmp_path) == "offline"
    assert cardmod.card_broken(tmp_path / "gone") == "gone"


def test_flush_paced_raises_on_eio_or_broken(tmp_path, monkeypatch):
    monkeypatch.setattr(cardmod, "_flush_last", {})
    monkeypatch.setattr(cardmod, "_on_fat", lambda path, dev: True)
    monkeypatch.setattr(cardmod, "card_broken", lambda p: "")
    monkeypatch.setattr(cardmod, "_syncfs", lambda p: errno.EIO)    # writeback lost data since the last flush
    with pytest.raises(cardmod.CardLost):
        cardmod.flush_paced(tmp_path, now=1.0)
    monkeypatch.setattr(cardmod, "_syncfs", lambda p: 0)
    assert cardmod.flush_paced(tmp_path, now=5.0) and cardmod.last_good_flush(tmp_path) == 5.0
    monkeypatch.setattr(cardmod, "card_broken", lambda p: "offline")
    with pytest.raises(cardmod.CardLost):
        cardmod.flush_now(tmp_path)
