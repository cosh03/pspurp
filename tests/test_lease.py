"""core/lease.py: the lock file between processes: held, given back, and taken over from one that is gone."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pspurp.core import lease as L

HOLD = """
import importlib.util, sys, time
s = importlib.util.spec_from_file_location("lease", sys.argv[1]); m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
m.BEAT_S = 0.1
x = m.Lease(sys.argv[2]); print(x.acquire(), flush=True); time.sleep(60)
"""


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(L, "BEAT_S", 0.1)
    monkeypatch.setattr(L, "STALE_S", 3.0)


def holder(f):
    p = subprocess.Popen([sys.executable, "-I", "-c", HOLD, L.__file__, str(f)], stdout=subprocess.PIPE)
    assert p.stdout.readline().strip() == b"True"
    return p


def test_one_at_a_time_and_given_back(tmp_path):
    a, b = L.Lease(tmp_path / "x"), L.Lease(tmp_path / "x")
    assert a.acquire() and not b.acquire()
    a.check()
    with pytest.raises(L.LeaseLost):
        b.check()
    b.release()                                      # not its own: stays
    a.check()
    a.release()
    assert not list(tmp_path.iterdir()) and b.acquire()
    b.release()


def test_another_process_holds_it_until_it_is_killed(tmp_path):
    p = holder(tmp_path / "x")
    try:
        time.sleep(4)                              # longer than STALE_S: it is alive all the same
        assert not L.Lease(tmp_path / "x").acquire()
    finally:
        p.kill()
        p.wait()
    a, t = L.Lease(tmp_path / "x"), time.monotonic()
    assert a.acquire() and time.monotonic() - t < 2.5          # known at once on the same PC
    a.release()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("text", [b"", b"garbage", None])
def test_a_crash_on_another_pc_or_in_the_middle_of_writing(tmp_path, text):
    if text is None:
        text = json.dumps({"nonce": "n", "host": "other|boot", "pid": os.getpid(), "beat": 3}).encode().ljust(L.SIZE)
    (tmp_path / "x").write_bytes(text)
    a, t = L.Lease(tmp_path / "x"), time.monotonic()
    assert a.acquire() and time.monotonic() - t >= 2.9
    a.check()
    a.release()


def test_a_holder_that_slept_too_long_finds_out(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "BEAT_S", 60)
    a, b = L.Lease(tmp_path / "x"), L.Lease(tmp_path / "x")
    assert a.acquire() and b.acquire()
    with pytest.raises(L.LeaseLost):
        a.check()
    a.release()
    b.check()
    b.release()


def test_given_back_while_its_folder_was_away(tmp_path):
    d = tmp_path / "lib"
    d.mkdir()
    a = L.Lease(d / "x")
    assert a.acquire()
    d.rename(tmp_path / "aside")
    a.release()
    (tmp_path / "aside").rename(d)
    b, t = L.Lease(d / "x"), time.monotonic()
    assert b.acquire() and time.monotonic() - t < 2.5
    b.release()


def test_no_folder_is_made(tmp_path):
    with pytest.raises(OSError):
        L.Lease(tmp_path / "gone" / "x").acquire()
    assert not list(tmp_path.iterdir())


def test_the_folder_it_is_in_is_swapped(tmp_path):
    old, new = tmp_path / "lib", tmp_path / "new"
    old.mkdir()
    a = L.Lease(old / "x")
    assert a.acquire()
    a.copy_to(new / "x")
    old.rename(tmp_path / "aside")
    time.sleep(0.3)
    new.rename(old)
    a.check()
    time.sleep(0.3)
    assert not L.Lease(old / "x").acquire()
    a.release()
    assert not (old / "x").exists()
