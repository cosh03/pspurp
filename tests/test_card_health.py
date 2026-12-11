"""Card health: detection parsers, damage scan, cleanup after a repair (fakes only, never a real card)."""
from types import SimpleNamespace

from conftest import make_game
from pspurp.core import card_health as ch
from pspurp.core import sync
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout

LOG = """\
[100.000001] r kernel: FAT-fs (sdb1): error, fat_get_cluster: invalid cluster chain (i_pos 1)
[200.000000] r kernel: sd 2:0:0:0: [sdb] Attached SCSI removable disk
[200.100000] r kernel:  sdb: sdb1
[203.551032] r kernel: FAT-fs (sdb1): Volume was not properly unmounted. Some data may be corrupt. Please run fsck.
[205.000000] r kernel: FAT-fs (sdc1): error, fat_get_cluster: invalid cluster chain (i_pos 9)
[207.736829] r kernel: FAT-fs (sdb1): Filesystem has been set read-only
[208.000000] r kernel: FAT-fs (sdb1): utf8 is not a recommended IO charset
[209.000000] r kernel: Buffer I/O error on dev sdb1, logical block 3948766, lost async page write
"""


def test_kernel_errors_only_since_attach_and_for_this_device():
    errs = ch.kernel_fat_errors(LOG, "/dev/sdb1")
    assert len(errs) == 3 and "not properly unmounted" in errs[0] and "read-only" in errs[1]
    assert ch.kernel_fat_errors(LOG, "/dev/sdb1", since=208.5) == [errs[2]]
    assert ch.kernel_fat_errors(LOG, "/dev/sdc1") == [LOG.splitlines()[4].strip()]
    assert ch.kernel_fat_errors("", "/dev/sdb1") == []
    assert ch.disk_of("mmcblk0p1") == "mmcblk0" and ch.disk_of("/dev/sdb1") == "sdb" and ch.disk_of("sdb") == "sdb"


def test_read_only_options_and_dirty_bit():
    assert ch.options_read_only("ro,nosuid,nodev")
    assert ch.options_read_only("rw,relatime ro,uid=1000")
    assert not ch.options_read_only("rw,nosuid,errors=remount-ro")
    bs = bytearray(512)
    bs[510:512] = b"\x55\xaa"
    bs[22] = 9                       # FAT16: sectors per FAT set
    assert ch.boot_sector_dirty(bytes(bs)) is False
    bs[0x25] = 1
    assert ch.boot_sector_dirty(bytes(bs)) is True
    bs[22] = 0                       # FAT32: flag lives at 0x41
    assert ch.boot_sector_dirty(bytes(bs)) is False
    assert ch.boot_sector_dirty(b"\0" * 512) is None


def test_fsck_and_chkdsk_summaries():
    out = ("fsck.fat 4.2 (2021-01-31)\nFree cluster summary wrong (100 vs. really 98)\n  Auto-correcting.\n"
           "Performing changes.\n/dev/sdb1: 812 files, 40000/60000 clusters\n")
    s = ch.parse_fsck(1, out)
    assert s.ok and s.fixed and "repaired" in s.text and "812 files" in s.text
    assert ch.parse_fsck(0, "/dev/sdb1: 1 files, 1/2 clusters").fixed is False
    assert not ch.parse_fsck(126, "").ok and "cancelled" in ch.parse_fsck(126, "").text
    assert not ch.parse_fsck(4, "boom").ok
    assert ch.parse_chkdsk(0, "Windows has made corrections to the file system.").fixed
    assert not ch.parse_chkdsk(0, "Windows has scanned the file system and found no problems.").fixed
    assert not ch.parse_chkdsk(3, "Cannot open volume for direct access.").ok


def test_damage_scan_and_cleanup(lib, card, tmp_path, monkeypatch):
    monkeypatch.setattr(ch, "_mount_read_only", lambda root: False)
    monkeypatch.setattr(ch.sys, "platform", "test")
    a = import_game(make_game(tmp_path / "s" / "Alpha", title="Alpha Game", full_package=True), lib)
    b = import_game(make_game(tmp_path / "t" / "Beta", title="Beta"), lib)
    sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id]))
    assert not ch.check_health(lib, card).has_errors
    da, db = card / "PSP" / "GAME" / "AlphaGame", card / "PSP" / "GAME" / "Beta"
    (da / "Map0001.lmu").write_bytes(b"")
    (da / "Save01.lsd").write_bytes(b"")          # empty saves are left alone
    (db / "pspurp.json").write_bytes(b"")
    (card / "FSCK0000.REC").write_bytes(b"x")
    (card / "FOUND.000").mkdir()
    rep = ch.check_health(lib, card)
    assert rep.has_errors and rep.zero_files == [da / "Map0001.lmu"] and rep.zero_manifests == [db / "pspurp.json"]
    assert any("emptied" in r for r in rep.reasons())
    assert [p.name for p in ch.leftover_recovery_files(card)] == ["FOUND.000", "FSCK0000.REC"]
    res = ch.cleanup_after_repair(lib, card, delete_recovery=False)
    assert res.removed_empty == 2 and res.removed_recovery == 0 and (card / "FSCK0000.REC").exists()
    assert (da / "Save01.lsd").exists() and not (da / "Map0001.lmu").exists()
    assert ch.cleanup_after_repair(lib, card, delete_recovery=True).removed_recovery == 2
    assert not ch.check_health(lib, card).has_errors
    # the next sync restores both games
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id])
    sync.run_sync(plan)
    assert (da / "Map0001.lmu").stat().st_size > 0 and sync.read_manifest(db) is not None
    assert {gs.state for gs in sync.card_status(lib, card, Layout.PER_GAME).games.values()} == {sync.SyncState.SYNCED}


def test_repair_linux_runs_unmount_fsck_mount(monkeypatch, tmp_path):
    calls = []

    def run(cmd, timeout=20):
        calls.append(cmd[:2])
        return SimpleNamespace(returncode=1 if cmd[0] == "pkexec" else 0,
                               stdout="/dev/sdz1: 3 files, 1/9 clusters" if cmd[0] == "pkexec" else "", stderr="")
    monkeypatch.setattr(ch, "_fsck", lambda: "/usr/bin/fsck.vfat")
    monkeypatch.setattr(ch.cardmod, "_sync_card", lambda root, why="": None)
    monkeypatch.setattr(ch.cardmod, "mount_drive", lambda dev: tmp_path)
    summary, root = ch.repair_linux("/dev/sdz1", tmp_path, run=run)
    assert calls == [["udisksctl", "unmount"], ["pkexec", "/usr/bin/fsck.vfat"]]
    assert summary.ok and summary.fixed and root == tmp_path and "/dev/sdz1" in ch._repaired_at


def test_unclean_flag_alone_is_a_note_not_damage(tmp_path):
    from pspurp.core import card_health as ch
    rep = ch.HealthReport(root=tmp_path, kernel_errors=["FAT-fs (sda1): Volume was not properly unmounted. Some data may be corrupt."])
    assert rep.has_errors and not rep.real_errors
    assert any("removed cleanly" in r for r in rep.reasons()) and not any("file system error" in r for r in rep.reasons())
    rep.kernel_errors.append("FAT-fs (sda1): error, fat_get_cluster: invalid cluster chain")
    assert rep.real_errors and any("reported 1 file system error on it" in r for r in rep.reasons())


def test_counts_in_messages_say_one_file_or_two_files(tmp_path):
    """Messages counted with a lazy "(s)": "1 file(s) can't be read". core.report.plural picks the word."""
    from pspurp.core import plural
    assert (plural(1, "file"), plural(0, "file"), plural(2, "sprite atlas", "sprite atlases")) == \
        ("1 file", "0 files", "2 sprite atlases")
    one = ch.HealthReport(root=tmp_path, missing=["a"], unreadable=["x"], zero_files=["z"])
    two = ch.HealthReport(root=tmp_path, missing=["a", "b"], unreadable=["x", "y"], zero_files=["z", "w"])
    assert {"1 game file is missing.", "1 file can't be read.", "1 game file was emptied (0 bytes)."} <= set(one.reasons())
    assert {"2 game files are missing.", "2 files can't be read.", "2 game files were emptied (0 bytes)."} <= set(two.reasons())
    assert not any("(s)" in r for r in one.reasons() + two.reasons())


def test_volume_not_properly_unmounted_is_only_unclean(tmp_path):
    line = ("FAT-fs (sda1): Volume was not properly unmounted. Some data may be corrupt. Please run fsck.")
    errs = ch.kernel_fat_errors(f"[912049.106026] r kernel: {line}\n", "/dev/sda1")
    rep = ch.HealthReport(root=tmp_path, kernel_errors=errs)
    assert errs and rep.unclean_only == errs and not rep.real_errors and rep.has_errors
    assert not any("file system error" in r for r in rep.reasons())
    rep = ch.HealthReport(root=tmp_path, kernel_errors=[line])
    assert rep.unclean_only and not rep.real_errors


# ---- lost space (orphaned clusters / wrong free count) -------------------------------------------------------------
def test_allocation_rounds_files_up_to_clusters():
    cl = 32 << 10
    assert ch.round_up(1, cl) == cl and ch.round_up(cl, cl) == cl and ch.round_up(cl + 1, cl) == 2 * cl
    assert ch.round_up(0, cl) == 0
    # empty file takes nothing, a folder at least one cluster (or its reported allocated size)
    assert ch.allocated_bytes([(0, False), (1, False), (cl + 1, False)], cl) == 3 * cl
    assert ch.allocated_bytes([(0, True), (3 * cl, True)], cl) == 4 * cl
    assert ch.lost_space(10 * cl, 12 * cl) == 0 and ch.lost_space(12 * cl, 10 * cl) == 2 * cl


def _fake_card(root):
    (root / "PSP" / "GAME" / "X").mkdir(parents=True)
    (root / "PSP" / "GAME" / "X" / "EBOOT.PBP").write_bytes(b"e" * 70_000)      # 3 clusters of 32 KiB
    (root / "PSP" / "GAME" / "X" / "empty").write_bytes(b"")
    (root / "a.txt").write_bytes(b"x")                                          # 1 cluster


def test_usb_check_reports_lost_space(lib, card, monkeypatch):
    monkeypatch.setattr(ch, "_mount_read_only", lambda root: False)
    monkeypatch.setattr(ch.sys, "platform", "test")
    for p in list(card.iterdir()):
        __import__("shutil").rmtree(p) if p.is_dir() else p.unlink()
    _fake_card(card)
    cl = 32 << 10
    alloc = ch.allocated_bytes(ch._walk_entries(card), cl)      # folder sizes depend on the test file system
    monkeypatch.setattr(ch, "_space_usage", lambda root: (alloc + cl, cl))          # slack below the limit
    rep = ch.check_health(lib, card)
    assert rep.lost_bytes == cl and not rep.lost and not rep.has_errors
    monkeypatch.setattr(ch, "_space_usage", lambda root: (alloc + (422 << 20), cl))  # the owner's stick
    rep = ch.check_health(lib, card)
    assert rep.lost and rep.lost_mb == 422 and rep.real_errors and rep.fs_problems
    assert any("About 422 MB of the memory stick is lost" in r for r in rep.reasons())
    monkeypatch.setattr(ch, "_space_usage", lambda root: None)                      # not FAT: not measured
    rep = ch.check_health(lib, card)
    assert rep.lost_bytes is None and not rep.lost


def test_link_check_compares_statfs_with_listing(tmp_path):
    from pspurp.core.cardfs import FileInfo
    cl = 32 << 10
    listing = {"PSP": FileInfo(0, 0, True), "PSP/a": FileInfo(cl + 1, 0), "ISO/b.iso": FileInfo(10 * cl, 0)}
    alloc = 2 * cl + 2 * cl + 10 * cl                     # PSP + ISO folders, a, b.iso

    class FS:
        kind = "link"

        def __init__(self, used):
            self.used = used

        def statfs(self):
            return 1000 * cl - self.used, 1000 * cl, cl

        def manifest(self, prefix, recursive=True):
            if prefix == "":
                assert not recursive
                return {k: v for k, v in listing.items() if "/" not in k} | {"ISO": FileInfo(0, 0, True)}
            return {k: v for k, v in listing.items() if k.startswith(prefix + "/")}
    assert ch.measure_lost_link(FS(alloc)) == 0
    assert ch.measure_lost_link(FS(alloc + (100 << 20))) == 100 << 20
    rep = ch.file_check(None, tmp_path, FS(alloc + (100 << 20)))
    assert rep.lost and not rep.fs_checked

    class Old(FS):
        def statfs(self):
            raise ch.CardError("too old")
    assert ch.measure_lost_link(Old(0)) is None


def test_fsck_rec_files_are_deleted_without_asking(tmp_path):
    (tmp_path / "FSCK0000.REC").write_bytes(b"x")
    (tmp_path / "FSCK0001.REC").write_bytes(b"x")
    (tmp_path / "FOUND.000").mkdir()
    assert ch.delete_fsck_rec_files(tmp_path) == 2
    assert [p.name for p in ch.leftover_recovery_files(tmp_path)] == ["FOUND.000"]
