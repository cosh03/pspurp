"""USB storage writes are flushed as they go (card.flush_paced): an unplug / the PSP leaving USB mode mid-sync loses
at most FLUSH_EVERY_S of FAT / directory writes (Street 2026-12-10: ~7 MB lost when the PSP left mid-write)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from pspurp.core import card as cardmod
from pspurp.core import cardfs, sync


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
    monkeypatch.setattr(cardmod, "_is_fat_dev", lambda dev: False)
    assert not cardmod.flush_paced(tmp_path, now=0.0) and not flushed      # the PC's own disk: never
    monkeypatch.setattr(cardmod, "_is_fat_dev", lambda dev: True)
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
