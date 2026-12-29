"""core/restore_saves.py on folders that can't be read: the old library is deleted after a restore, so what isn't seen
there is lost."""
import errno
import os
from pathlib import Path

import pytest

from pspurp.core import restore_saves as rs


class Journal:
    def move(self, a, b):
        b.parent.mkdir(parents=True, exist_ok=True)
        os.replace(a, b)


def put(p, data=b"x", t=None):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if t:
        os.utime(p, (t, t))
    return p


@pytest.fixture
def broken(monkeypatch):
    """Folders of these names can't be listed (what os.walk uses), nor files of these names looked at."""
    bad, scan, stat = set(), os.scandir, os.stat

    def hit(p):
        if not isinstance(p, int) and os.path.basename(os.fspath(p)) in bad:
            raise OSError(errno.EIO, "I/O error", str(p))
    monkeypatch.setattr(os, "scandir", lambda p=".": (hit(p), scan(p))[1])
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: (hit(p), stat(p, *a, **k))[1])
    return bad


def test_tree_lists_files_and_says_when_it_cannot(tmp_path, broken):
    put(tmp_path / "b/Save01.lsd")
    put(tmp_path / "b/save/deep/x.dat")
    assert set(rs.tree(tmp_path / "b")) == {"Save01.lsd", "save/deep/x.dat"}
    assert rs.tree(tmp_path / "b/Save01.lsd") == {"": tmp_path / "b/Save01.lsd"}       # a file on its own
    for name in ("deep", "b", "x.dat"):
        broken.clear()
        broken.add(name)
        with pytest.raises(OSError):
            rs.tree(tmp_path / "b")


def test_merge_saves_stops_before_it_moves_anything(tmp_path, broken):
    here, restored = tmp_path / "here", tmp_path / "restored"
    mine = put(here / "20260102-120000/save/deep/x.dat", b"mine", 2e9)
    put(restored / "20260101-120000/save/deep/x.dat", b"theirs", 1e9)
    broken.add("deep")
    with pytest.raises(OSError):
        rs.merge_saves(here, restored, Journal())
    broken.clear()
    assert mine.read_bytes() == b"mine" and [d.name for d in restored.iterdir()] == ["20260101-120000"]
    assert rs.merge_saves(here, restored, Journal()) is True
    assert {d.name for d in restored.iterdir()} == {"20260101-120000", "20260102-120000"}


def test_merge_files_does_not_leave_a_folder_behind_without_a_word(tmp_path, broken):
    here, restored = tmp_path / "here", tmp_path / "restored"
    put(here / "cfg/a.txt", b"a")
    put(here / "cfg/sub/b.txt", b"b")
    restored.mkdir()
    broken.add("sub")
    with pytest.raises(OSError):
        rs.merge_files(here, restored, Journal())
    assert not any(restored.rglob("*.txt")) and (here / "cfg/a.txt").is_file()
    broken.clear()
    rs.merge_files(here, restored, Journal())
    assert (restored / "cfg/sub/b.txt").read_bytes() == b"b"


def test_merged_names_keep_whose_saves_they_are(tmp_path):
    here, restored = tmp_path / "here", tmp_path / "restored"
    n = "20260102-120000-card-0123456789abcdef"
    put(here / n / "Save01.lsd", b"mine", 1e9)
    put(restored / n / "Save01.lsd", b"theirs", 2e9)
    put(here / "20260101-120000-card-0123456789abcdef/Save01.lsd", b"older", 5e8)
    rs.merge_saves(here, restored, Journal())
    got = {d.name: (d / "Save01.lsd").read_bytes() for d in restored.iterdir()}
    assert got == {n: b"theirs", "20260102-115959-this-pc-card-0123456789abcdef": b"mine",
                   "20260101-120000-card-0123456789abcdef": b"older"}
