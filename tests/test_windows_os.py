"""Syncing a memory stick on Windows. 0.6.0 and 0.6.1 called os.major there, which only Linux has: every sync over USB
stopped with an AttributeError and copied nothing. On Linux these tests take away what Windows' Python lacks
(as_windows.py); on Windows they run as they are, with PSPURP_TEST_CARD=<folder on a FAT stick> on a real one."""
from __future__ import annotations

import os
import shutil
import sys
import uuid
from pathlib import Path

import pytest

import as_windows
from conftest import ROOT, make_game
from pspurp.core import card as cardmod
from pspurp.core import card_health, cli, pending, sync
from pspurp.core.importer import import_game
from pspurp.core.pending import PendingChanges
from pspurp.core.settings import Layout, Settings

from test_sync import (  # noqa: F401 - run again here, as on Windows
    test_cancel_sync, test_launcher_layout_and_switching_moves_saves, test_remove_keeps_saves_and_unknown_files,
    test_save_backup_restore_export, test_sync_per_game_roundtrip, test_title_change_marks_outdated,
    test_update_copies_only_changed_files_and_keeps_saves, test_verify_failure_is_reported, two_games)

REAL = sys.platform == "win32"


@pytest.fixture
def card(tmp_path):
    base = os.environ.get("PSPURP_TEST_CARD")
    root = Path(base) / f"pspurp-test-{uuid.uuid4().hex[:8]}" if base else tmp_path / "card"
    (root / "PSP" / "GAME").mkdir(parents=True)
    (root / "PSP" / "SAVEDATA").mkdir()
    yield root
    if base:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(autouse=True)
def windows(monkeypatch, tmp_path):
    """The stand-in kernel32, None on a real Windows."""
    for name in ("_flush_last", "_fat_dev", "_good_at"):
        monkeypatch.setattr(cardmod, name, {})
    monkeypatch.setattr(cardmod, "_rw_seen", set())
    yield None if REAL else as_windows.become_windows(monkeypatch, str(tmp_path))


simulated = pytest.mark.skipif(REAL, reason="uses the stand-in kernel32")


@simulated
def test_the_stand_in_really_lacks_what_windows_lacks():
    assert not hasattr(os, "major") and not hasattr(os, "statvfs") and not hasattr(os, "ST_RDONLY")
    assert sys.platform == "win32"


def test_command_line_sync_again_check_names_remove(lib, card, two_games, capsys):  # noqa: F811
    a, b = two_games
    s = Settings()
    s.library_dir, s.home_menu, s.layout = str(lib.root), False, Layout.PSPURP
    s.save()

    def run(*argv):
        code = cli.main([*argv, "--card", str(card)])
        out = capsys.readouterr()
        assert code == 0, (out.out, out.err)
        return out.out

    run("sync", "--force")
    games = {cg.game_id: cg.path for cg in sync.scan_card(card)}
    assert set(games) == {a.id, b.id}
    assert (games[a.id] / "game" / "RPG_RT.ldb").is_file() or list(games[a.id].rglob("RPG_RT.ldb"))
    assert (card / "PSP" / "GAME" / "PSPURP" / "EBOOT.PBP").is_file()

    before = {p: p.stat().st_mtime_ns for p in games[a.id].rglob("*") if p.is_file()}
    run("sync", "--force")               # nothing to do: no game file is written again
    assert {p: p.stat().st_mtime_ns for p in before} == before

    rep = card_health.check_health(lib, card)
    assert not (rep.missing or rep.zero_files or rep.unreadable or rep.read_only)

    data = next(games[a.id].rglob("RPG_RT.ldb")).parent
    (data / "音.png").write_bytes(b"written by a computer")
    run("names", "--apply", "--force")
    assert not (data / "音.png").exists()

    save = data / "Save01.lsd"
    save.write_bytes(b"a save")
    run("sync", "--force", "--remove", a.id)
    assert not (data / "RPG_RT.ldb").exists() and save.is_file()       # saves stay on the stick, too
    assert next(games[b.id].rglob("RPG_RT.ldb")).is_file()
    assert any(p.read_bytes() == b"a save" for p in lib.saves_dir(a.id).rglob("Save01.lsd"))


def test_window_sync_and_removal(lib, card, two_games):  # noqa: F811
    a, _b = two_games
    s = Settings()
    s.layout, s.home_menu = Layout.PSPURP, None
    m = PendingChanges(lib, s)
    try:
        m.usb_connected(card, "STICK")
        assert m.wait_idle(60)
        assert m.sync() and m.wait_idle(60)
        assert not m.last_outcome.failed, m.last_outcome.failed
        assert len(sync.scan_card(card)) == 2
        m.check_card_health()
        assert m.wait_idle(60) and m.health_report is not None and not m.health_report.unreadable
    finally:
        m.close()


@simulated
def test_the_whole_drive_is_flushed_while_writing(windows, lib, card, two_games):  # noqa: F811
    a, _b = two_games
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id]))
    assert not res.failed
    assert windows.top in windows.opened and "FlushFileBuffers" in windows.calls
    windows.fs, windows.calls = "NTFS", []
    cardmod._fat_dev.clear()
    assert not cardmod.flush_paced(card, every=0.0) and "FlushFileBuffers" not in windows.calls   # the PC's own disk


@simulated
@pytest.mark.parametrize("error, lost", [(1167, True), (21, True), (5, False), (1, False), (87, False)])
def test_only_a_drive_that_is_gone_stops_the_sync(windows, card, error, lost):
    windows.flush_error = error          # 1167 not connected, 21 not ready; no access / not supported: just no flush
    if lost:
        with pytest.raises(cardmod.CardLost):
            cardmod.flush_now(card)
    else:
        cardmod.flush_now(card)
        cardmod._sync_card(card)


@simulated
def test_a_stick_that_turned_read_only_is_lost_one_that_was_is_not(windows, card):
    windows.flags = 0x80000
    assert cardmod.card_broken(card) == ""
    windows.flags = 0
    assert cardmod.card_broken(card) == ""
    windows.flags = 0x80000
    assert cardmod.card_broken(card) == "read-only"
    assert cardmod.card_broken(card / "gone") == "gone"


def test_flush_on_this_computer(card):
    """Real Windows with PSPURP_TEST_CARD on a FAT stick: the flush runs there. Elsewhere it does no harm."""
    assert cardmod._syncfs(card) == 0
    flushed = cardmod.flush_paced(card, every=0.0)
    if os.environ.get("PSPURP_TEST_CARD") or not REAL:
        assert flushed and cardmod.last_good_flush(card) is not None


@simulated
def test_macos_needs_nothing_from_linux(monkeypatch, card):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert not cardmod.flush_paced(card, every=0.0)
    assert not cardmod._dev_offline(1)


# Every use of a name Windows' Python doesn't have, by file: why it is safe there. A new one fails the test below.
GUARDED = {
    "core/card.py": {"os.major", "os.minor", "os.statvfs", "os.ST_RDONLY"},          # sys.platform branches
    "core/card_health.py": {"os.statvfs", "os.ST_RDONLY",                            # win32 branch; except AttributeError
                            "time.clock_gettime", "time.CLOCK_MONOTONIC"},           # repair_linux only
    "core/fat_space.py": {"os.statvfs"},                                             # win32 branch
    "core/originals_worker.py": {"os.posix_fadvise", "os.POSIX_FADV_DONTNEED"},      # hasattr
    "core/pending.py": {"os.setpriority", "os.PRIO_PROCESS"},                        # except AttributeError
    "core/renpy_convert.py": {"os.killpg"},                                          # os.name branch
    "core/workdirs.py": {"fcntl"},                                                   # os.name branch
    "third_party/renpy_converter/proto/audio_ids.py": {"os.pread"},                  # hasattr
    "third_party/renpy_converter/proto/cds.py": {"signal.SIGALRM", "signal.setitimer", "signal.ITIMER_REAL"},  # hasattr
}


def test_no_new_unix_only_name_without_a_guard():
    assert as_windows.unix_only("import os as o\nfrom signal import SIGKILL\nimport fcntl\no.major(1)\no.stat('x')") == {
        "os.major", "signal.SIGKILL", "fcntl"}
    found = {}
    for p in sorted((ROOT / "pspurp").rglob("*.py")):
        names = as_windows.unix_only(p.read_text(encoding="utf-8"))
        if names:
            found[p.relative_to(ROOT / "pspurp").as_posix()] = names
    assert found == GUARDED, "Windows has no such name: guard it (sys.platform / hasattr), then list it in GUARDED"
