"""Read-only FAT check (fsck.fat -n), FSCK*.REC reference check, free-space watch (2026-12-08 orphan chain)."""
import shutil
import struct
import subprocess
from types import SimpleNamespace

import pytest

from pspurp.core import card_health as ch
from pspurp.core import space_watch as sw
from pspurp.core.link_state import Journal, JournalEntry

ORPHAN = ("fsck.fat 4.2 (2021-01-31)\nFree cluster summary wrong (1542 vs. really 0)\n  Auto-correcting.\n"
          "Reclaimed 9113 unused clusters (298614784 bytes) in 1 chain.\n\nLeaving filesystem unchanged.\n"
          "/dev/sdb1: 812 files, 116000/116000 clusters\n")


def test_parse_fsck_check_orphan_chain_and_fsinfo_noise():
    c = ch.parse_fsck_check(1, ORPHAN)
    assert c.ok and c.lost_bytes == 298614784 and c.issues == []
    fsinfo_only = "fsck.fat 4.2\nFree cluster summary wrong (5 vs. really 9)\n  Auto-correcting.\nx.img: 1 files, 0/8 clusters\n"
    c = ch.parse_fsck_check(1, fsinfo_only)       # the PSP never updates FSINFO: not damage
    assert c.ok and c.lost_bytes == 0 and c.issues == []
    c = ch.parse_fsck_check(1, "fsck.fat 4.2\n/PSP/GAME/X/DATA.PAK\n  File size is 10 bytes, cluster chain length is 0.\n")
    assert c.issues == ["/PSP/GAME/X/DATA.PAK", "File size is 10 bytes, cluster chain length is 0"]
    assert not ch.parse_fsck_check(6, "open: Permission denied").ok


def test_fsck_readonly_needs_read_access(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    dev.write_bytes(b"x")
    monkeypatch.setattr(ch, "_fsck", lambda: "/usr/bin/fsck.fat")
    monkeypatch.setattr(ch.sys, "platform", "linux")
    seen = []

    def run(cmd, timeout):
        seen.append(cmd)
        return SimpleNamespace(returncode=1, stdout=ORPHAN, stderr="")
    c = ch.fsck_readonly(str(dev), run=run)
    assert c.lost_bytes == 298614784 and seen == [["/usr/bin/fsck.fat", "-n", str(dev)]]
    assert ch.fsck_readonly(str(tmp_path / "missing"), run=run) is None
    assert ch.fsck_readonly(str(dev), run=lambda c, t: SimpleNamespace(returncode=8, stdout="", stderr="")) is None


def _fat16_with_orphan(path, chain=3):
    subprocess.run(["mkfs.fat", "-C", "-F", "16", "-n", "T", str(path), "16384"], check=True, capture_output=True)
    with open(path, "r+b") as f:
        bs = f.read(512)
        bps, _spc, res = struct.unpack_from("<HBH", bs, 11)
        fatsz = struct.unpack_from("<H", bs, 22)[0]
        for i in range(bs[16]):
            for c in range(100, 100 + chain):
                f.seek(res * bps + i * fatsz * bps + c * 2)
                f.write(struct.pack("<H", c + 1 if c < 99 + chain else 0xFFFF))


@pytest.mark.skipif(not shutil.which("fsck.fat") or not shutil.which("mkfs.fat"), reason="dosfstools")
def test_fsck_readonly_finds_a_real_orphan_chain(tmp_path, monkeypatch):
    img = tmp_path / "card.img"
    _fat16_with_orphan(img)
    monkeypatch.setattr(ch.sys, "platform", "linux")
    c = ch.fsck_readonly(str(img))
    assert c is not None and c.lost_bytes == 3 * 2048 and c.issues == []
    clean = tmp_path / "clean.img"
    subprocess.run(["mkfs.fat", "-C", "-F", "16", str(clean), "16384"], check=True, capture_output=True)
    c = ch.fsck_readonly(str(clean))
    assert c is not None and c.lost_bytes == 0 and c.issues == []
    assert ch.fsck_readonly(str(img)).lost_bytes == 6144


def test_rec_files_listed_by_a_manifest_are_kept(tmp_path, monkeypatch):
    (tmp_path / "FSCK0000.REC").write_bytes(b"junk")
    (tmp_path / "FSCK0001.REC").write_bytes(b"game data")
    (tmp_path / "FOUND.000").mkdir()
    game = tmp_path / "PSP" / "GAME" / "X"
    monkeypatch.setattr(ch.sync, "scan_card", lambda root: [SimpleNamespace(
        path=game, manifest={"files": {"../../../FSCK0001.REC": {"size": 9}}})])
    assert [p.name for p in ch.unreferenced_rec_files(tmp_path)] == ["FSCK0000.REC"]
    assert ch.delete_fsck_rec_files(tmp_path) == 1
    assert not (tmp_path / "FSCK0000.REC").exists() and (tmp_path / "FSCK0001.REC").exists()
    assert (tmp_path / "FOUND.000").exists()             # chkdsk's folder: only with the owner's OK


def test_space_mark_and_drop():
    meta = {}
    sw.set_mark(meta, 900 << 20, 4000 << 20, seq=5, now=1.0)
    m = sw.get_mark(meta)
    assert m == sw.Mark(900 << 20, 4000 << 20, 1.0, 5)
    assert sw.drop(m, 600 << 20, 4000 << 20) == 300 << 20
    assert sw.drop(m, 950 << 20, 4000 << 20) == 0           # more free: fine
    assert sw.drop(m, 600 << 20, 8000 << 20) == 0           # another card / size
    assert sw.suspicious(m, 890 << 20, 4000 << 20, 0) == 0  # 10 MB: saves, settings
    assert sw.suspicious(m, 600 << 20, 4000 << 20, 0) == 300 << 20
    assert sw.suspicious(m, 600 << 20, 4000 << 20, 2, 290 << 20) == 0   # the PSP wrote that much
    assert sw.suspicious(m, 0, 4000 << 20, 1, 1 << 20) > 800 << 20      # a save can't explain 899 MB
    sw.set_mark(meta, None, None)
    assert sw.get_mark(meta) is None and sw.suspicious(None, 0, 1, 0) == 0
    assert sw.get_mark({"space_mark": {"free": "x"}}) is None


def test_journal_writes_skip_the_link_and_old_entries():
    e = [JournalEntry(4, "write", "PSP/SAVEDATA/A/DATA.BIN", size=100),
         JournalEntry(6, "write", "PSP/SAVEDATA/A/DATA.BIN", size=200),
         JournalEntry(7, "write", "ISO/X.CSO", size=300 << 20, src="link"),
         JournalEntry(8, "delete", "PSP/SAVEDATA/B"),
         JournalEntry(9, "play", "")]
    j = Journal(entries=e)
    assert sw.journal_writes([j, j], since_seq=5) == (1, 200)
    assert sw.journal_writes([j]) == (2, 300)
    assert sw.journal_writes(None) == (0, 0)


def test_check_health_flushes_the_card_before_the_raw_fsck(tmp_path, monkeypatch):
    """fsck reads the block device: the card's pending writes must be out first, else fresh files look orphaned."""
    calls = []
    monkeypatch.setattr(ch.sys, "platform", "linux")
    monkeypatch.setattr(ch, "_mount_read_only", lambda root: False)
    monkeypatch.setattr(ch.cardmod, "_device_of", lambda root: "/dev/sdz1")
    monkeypatch.setattr(ch, "_kernel_log", lambda: "")
    monkeypatch.setattr(ch, "_game_file_damage", lambda lib, root, rep: None)
    monkeypatch.setattr(ch, "measure_lost", lambda root: 0)
    monkeypatch.setattr(ch.cardmod, "_sync_card", lambda root, why="": calls.append("flush"))
    monkeypatch.setattr(ch, "fsck_readonly", lambda dev: calls.append("fsck") or ch.FsckCheck(True))
    ch.check_health(None, tmp_path)
    assert calls == ["flush", "fsck"]
