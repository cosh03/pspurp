"""Putting a Godot conversion in place when things go wrong (from the review of install-safe, 2026-12-26)."""
import os

import pytest

from pspurp.core import godot_convert as GC, swap_journal
from pspurp.core.systems import godot as G
from test_godot import _flaky, _in_use, _tree, due, fake, stick  # noqa: F401 - fixtures

USER = {"save/a.sav": b"S1", "save/deep/b.sav": b"S2", "gdrt.ini": b"[gdrt]\nfilter = nearest\n", "log/run.log": b"L", "mynotes.txt": b"N"}


def _user_files(due):  # noqa: F811
    for rel, b in USER.items():
        (due.game / rel).parent.mkdir(parents=True, exist_ok=True)
        (due.game / rel).write_bytes(b)


def _theirs(due):  # noqa: F811
    t = _tree(due.game)
    return {r: t.get(r) for r in USER}


def _child(run) -> int:
    """``run`` in a process of its own, which may die in the middle; its exit code (0: it got through)."""
    pid = os.fork()
    if pid == 0:
        try:
            run()
        except GC.InstallError:
            pass
        finally:
            os._exit(0)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


@pytest.mark.parametrize("name", ["game/psp_assets.pak", "game/music.mp3", "game/gd/old.mp3", "game/icon.png", "game/godot.json",
                                  "godot/report.json"])
def test_any_file_in_use(due, fake, monkeypatch, name):  # noqa: F811
    _user_files(due)
    files, report, path = due.files(), due.report(), str(due.game.parent / name)
    with monkeypatch.context() as m:
        _in_use(m, lambda p: p == path)
        assert due.sync() == 0
        assert due.files() == files and due.report() == report
        assert (due.on / GC.PAK).read_bytes() == b"an older build"
    monkeypatch.setattr(G, "INSTALL_RETRY_S", -1)
    assert due.sync() == 0 and (due.on / GC.PAK).read_bytes()[:4] == b"LPAK"
    assert _theirs(due) == USER


def test_killed_while_it_is_put_back(due, fake, monkeypatch):  # noqa: F811
    files = due.files()
    for k in range(1, 60):
        def run():
            _flaky(monkeypatch, 12)
            n, step, note = [0], swap_journal._undo_step, swap_journal._append

            def count():
                n[0] += 1
                if n[0] == k:
                    os._exit(9)

            def undo_step(s):
                count()
                return step(s)

            def append(base, s):
                if s.get("op") in ("undo", "undone"):
                    count()
                return note(base, s)
            swap_journal._undo_step, swap_journal._append = undo_step, append
            GC.reconvert(due.game)
        done = _child(run) == 0
        due.now()
        assert due.files() == files and not swap_journal.unfinished(due.root), k
        if done:
            break
    assert k > 20


def test_a_disk_full_at_any_note_of_the_journal(due, fake, monkeypatch):  # noqa: F811
    files, listed, real = due.files(), due.listed(), swap_journal._append
    for k in range(1, 40):
        with monkeypatch.context() as m:
            n = [0]

            def append(base, step):
                n[0] += 1
                if n[0] >= k and (base / swap_journal.RESERVE).exists():
                    raise OSError(28, "No space left on device")
                return real(base, step)
            m.setattr(swap_journal, "_append", append)
            try:
                GC.reconvert(due.game)
                break
            except GC.InstallError as e:
                assert "still there" in str(e)
        assert due.files() == files and due.listed() == listed and not due.left(), k
    assert k > 10 and (due.game / GC.PAK).read_bytes()[:4] == b"LPAK"


def test_the_users_files_survive_kills_and_the_conversion(due, fake):  # noqa: F811
    _user_files(due)
    for k in (3, 9, 12):
        def run():
            n, move = [0], swap_journal.SwapJournal.move

            def f(self, a, b):
                n[0] += 1
                if n[0] == k:
                    os._exit(9)
                move(self, a, b)
            swap_journal.SwapJournal.move = f
            GC.reconvert(due.game)
        assert _child(run) == 9
        due.now()
        assert _theirs(due) == USER
    GC.reconvert(due.game)
    assert _theirs(due) == USER and (due.game / GC.PAK).read_bytes()[:4] == b"LPAK"


def test_a_game_being_swapped_by_another_window_is_left_alone(due, fake):  # noqa: F811
    """a journal in use (its owner still works on it) counts as not whole too, and is not touched"""
    j = swap_journal.SwapJournal(due.root, "live", inside=True)
    j.move(due.game / GC.PAK, j.base / "old" / "0")
    assert swap_journal.settle(due.root) == {due.id}
    on = due.there()
    assert due.sync() == 0 and due.there() == on
    assert j.undo()
    j.close()
    assert not swap_journal.settle(due.root) and (due.game / GC.PAK).read_bytes() == b"an older build"
