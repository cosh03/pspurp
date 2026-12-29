"""Dates on a memory stick (core/card_times.py): the PSP writes local times. Its zone is known once it was connected over
the link; else (always on Windows, card readers) it is taken to be this PC's, with the summer time of each file's day."""
from __future__ import annotations

import calendar
import json
import os
import time
from pathlib import Path

import pytest

from pspurp.core import card_times, cardfs, saves, sync_core
from pspurp.core.link_state import parse_hello

pytestmark = pytest.mark.skipif(not hasattr(time, "tzset"), reason="sets the zone of this process")
H = 3600


@pytest.fixture
def zone(monkeypatch):
    def use(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()
    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def stick(tmp_path, monkeypatch):
    """A folder that passes for a FAT stick, whose driver takes the local times for UTC (Linux) or this PC's (Windows)."""
    root = tmp_path / "stick"
    root.mkdir()
    monkeypatch.setattr(card_times, "on_fat", lambda r, *a: Path(r) == root)
    monkeypatch.setattr(card_times, "fat_mount_offset_s", lambda r, *a: 0)
    return root


def at(y, mo, d, h=12, mi=0):
    """A clock's reading, as seconds."""
    return calendar.timegm((y, mo, d, h, mi, 0))


BUCHAREST = "EET-2EEST,M3.5.0/3,M10.5.0/4"
NEW_YORK = "EST5EDT,M3.2.0,M11.1.0"


@pytest.mark.parametrize("name,when,ahead", [
    (BUCHAREST, at(2026, 1, 15), 2 * H), (BUCHAREST, at(2026, 7, 15), 3 * H),
    (NEW_YORK, at(2026, 1, 15), -5 * H), (NEW_YORK, at(2026, 7, 15), -4 * H),
    ("IST-5:30", at(2026, 7, 15), 5 * H + 1800), ("UTC0", at(2026, 7, 15), 0)])
@pytest.mark.parametrize("taken", ["utc", "now", "other"])
def test_the_pcs_zone_with_summer_time_of_the_day(zone, name, when, ahead, taken):
    """``taken``: the driver took the times for UTC, or (Windows) for the PC's zone of today, summer or winter."""
    zone(name)
    off = {"utc": 0, "now": card_times.pc_offset_at(time.time()), "other": 3 * H}[taken]
    t = card_times.CardTimes(None, off)
    shown = when - off
    assert t.utc(shown) == when - ahead
    assert t.shown(when - ahead) == shown


def test_round_trip_over_a_year(zone):
    """Every date goes to the card and back unchanged, but for the hour that comes twice in autumn (an hour off)."""
    zone(BUCHAREST)
    t, off = card_times.CardTimes(None, 0), []
    for u in range(at(2026, 1, 1), at(2027, 1, 1), 1800):
        if t.utc(t.shown(u)) != u:
            off.append(u)
            assert t.utc(t.shown(u)) == u - H
    assert off == [at(2026, 10, 25, 1), at(2026, 10, 25, 1, 30)]


def test_no_date_stays_none(zone):
    zone(BUCHAREST)
    assert card_times.CardTimes(None, 0).utc(0) == 0


def test_a_known_zone_wins(zone):
    zone(NEW_YORK)
    t = card_times.CardTimes(2 * H, 0)
    assert t.utc(at(2026, 7, 1)) == at(2026, 7, 1) - 2 * H and t.shown(at(2026, 7, 1)) == at(2026, 7, 1) + 2 * H
    assert card_times.CardTimes(0, 0).utc(5e8) == 5e8          # (UTC on the PSP is known too, not "unknown")


def test_only_a_fat_stick_is_converted(tmp_path, zone, monkeypatch):
    zone(BUCHAREST)
    m = tmp_path / "mounts"
    m.write_text("/dev/a / ext4 rw 0 0\n/dev/sdb1 /run/media/u/MY\\040PSP vfat rw,tz=UTC 0 0\n/dev/sdc1 /mnt/n ntfs3 rw 0 0\n")
    assert card_times.on_fat(Path("/run/media/u/MY PSP/PSP"), str(m))
    assert not card_times.on_fat(Path("/home/u/ppsspp"), str(m)) and not card_times.on_fat(Path("/mnt/n"), str(m))
    f = tmp_path / "PSP" / "x"
    f.parent.mkdir()
    f.write_bytes(b"1")
    assert cardfs.MountedCardFS(tmp_path).stat("PSP/x").mtime == f.stat().st_mtime


@pytest.mark.parametrize("fs,conv", [("FAT32", True), ("FAT", True), ("NTFS", False), ("exFAT", False), ("", True)])
def test_windows_drives(monkeypatch, fs, conv):
    monkeypatch.setattr(card_times, "_windows_fs", lambda root: fs)

    class Nt:
        name = "nt"
        def __getattr__(self, n):
            return getattr(os, n)
    monkeypatch.setattr(card_times, "os", Nt())
    assert card_times.on_fat("E:/") is conv


def test_every_way_in_and_out_of_a_stick(stick, tmp_path, zone):
    zone(BUCHAREST)
    f = stick / "PSP/SAVEDATA/X/DATA.BIN"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"save")
    os.utime(f, (at(2026, 7, 15, 14),) * 2)          # 14:00 on the PSP = 11:00 UTC in summer
    utc, fs, rel = at(2026, 7, 15, 11), cardfs.MountedCardFS(stick), "PSP/SAVEDATA/X/DATA.BIN"
    assert fs.stat(rel).mtime == fs.manifest("PSP")[rel].mtime == utc
    assert fs.pull([rel], tmp_path / "pc").ok
    assert (tmp_path / "pc" / rel).stat().st_mtime == utc
    assert fs.push_batch([cardfs.PushItem("PSP/SAVEDATA/X/B.BIN", b"pc", mtime=at(2026, 1, 15, 12))]).ok
    assert (stick / "PSP/SAVEDATA/X/B.BIN").stat().st_mtime == at(2026, 1, 15, 14)


def test_a_file_pushed_without_a_date_is_from_now(stick, zone):
    zone(NEW_YORK)
    fs = cardfs.MountedCardFS(stick)
    assert fs.push_batch([cardfs.PushItem("PSP/x.txt", b"1")]).ok
    assert abs(fs.stat("PSP/x.txt").mtime - time.time()) < 60


@pytest.mark.parametrize("name,late,newer", [
    (NEW_YORK, 4 * H, False), (NEW_YORK, 0, False), (NEW_YORK, 5 * H, True),
    (BUCHAREST, -3 * H, False), (BUCHAREST, 0, False), (BUCHAREST, 600, True), ("UTC0", 600, True)])
def test_a_cut_copy_from_an_older_app_is_no_newer_build(tmp_path, zone, name, late, newer):
    """A stick an older PSPURP filled has UTC dates; west of UTC they now read hours late. A cut data.pak on it is
    damage to repair all the same; one written clearly later is a newer build."""
    from datetime import datetime, timezone
    from types import SimpleNamespace as NS
    from pspurp.core import sync
    zone(name)
    built = at(2026, 5, 5)
    copied = built + 3000                      # (the card's file has the time it was copied, not the library file's)
    for d, n, t in (("pc", 100, built), ("card", 60, copied + late)):
        (tmp_path / d).mkdir()
        (tmp_path / d / "data.pak").write_bytes(b"x" * n)
        os.utime(tmp_path / d / "data.pak", (t, t))
    cg = NS(path=tmp_path / "card", manifest={"files": {"data.pak": [100, ""]},
                                              "updated": datetime.fromtimestamp(copied + 60, timezone.utc).isoformat()})
    assert sync._replaced_after(NS(game_dir=lambda i: tmp_path / "pc"), NS(id="x"), cg, "data.pak") is newer


def test_the_zone_the_psp_told(tmp_path, stick, zone):
    """From the hello into the shadow card; USB storage, the command line and code that reads the stick itself use it."""
    from types import SimpleNamespace
    zone(NEW_YORK)
    lib = SimpleNamespace(root=tmp_path / "lib")
    sh = sync_core.shadow_for(lib, "abc123")
    link = cardfs.LinkCardFS(SimpleNamespace())
    card_times.set_zone(link, sh, parse_hello("pspurp-hello=1\ncard_id=abc123\n"))         # an old launcher: not told
    assert link.times.zone_s is None and "psp_zone_s" not in sh.meta
    card_times.set_zone(link, sh, parse_hello("pspurp-hello=1\ncard_id=abc123\ntz_offset_min=0\ndst=0\n"))
    assert link.times.zone_s == 0 and sh.meta["psp_zone_s"] == 0
    assert json.loads((sh.root / "shadow.json").read_text())["psp_zone_s"] == 0
    usb = cardfs.MountedCardFS(stick)
    assert usb.times.zone_s is None
    card_times.set_zone(usb, sh)
    assert usb.times.zone_s == 0
    (stick / "PSP/PSPURP").mkdir(parents=True)
    (stick / "PSP/PSPURP/card-id.txt").write_text("abc123\n")
    assert card_times.of_card(lib, stick).zone_s == 0
    (stick / "PSP/PSPURP/card-id.txt").write_text("other9\n")
    assert card_times.of_card(lib, stick).zone_s is None
    assert card_times.of_card(lib, sh.card_root) is card_times.AS_IS                       # (its files have UTC dates)


def test_a_backup_and_a_restore_off_the_stick(lib, game_dir, stick, zone):
    """Manage and "Back up saves" read and write the stick themselves: the same dates."""
    from pspurp.core import import_game, sync, twoway
    from pspurp.core.settings import Layout
    zone(BUCHAREST)
    gid = import_game(game_dir, lib).id
    (stick / "PSP").mkdir(exist_ok=True)
    p = sync_core.plan_for(lib, stick, list(Layout)[0])
    sync_core.run_plan(p, twoway.Selection.proposed(p), lib=lib)
    cg = sync.locate_game(lib, gid, stick)
    sf = Path(cg.save_target("Save01.lsd"))
    sf.write_bytes(b"played")
    os.utime(sf, (at(2026, 7, 15, 14),) * 2)
    b = saves.backup_saves(lib, gid, stick)
    assert (b.path / b.files[0]).stat().st_mtime == at(2026, 7, 15, 11)
    sf.write_bytes(b"later")
    saves.restore_backup(lib, gid, b.id, stick, overwrite=True)
    assert sf.read_bytes() == b"played" and sf.stat().st_mtime == at(2026, 7, 15, 14)
