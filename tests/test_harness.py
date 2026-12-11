"""The test suite's own harness: one temp folder per run (parallel runs in one checkout), load-proof Qt waits."""
import os
import subprocess
import sys

from conftest import ROOT, TMP_ROOT, prune_tmp_runs


def test_this_run_has_its_own_temp_folder(tmp_path_factory, tmp_path):
    base = tmp_path_factory.getbasetemp()
    assert base.parent == TMP_ROOT and base.name == f"run-{os.getpid()}"
    assert tmp_path.is_relative_to(base)


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_prune_frees_finished_runs_only(tmp_path):
    live = tmp_path / f"run-{os.getpid()}"
    dead = tmp_path / f"run-{_dead_pid()}"
    mine = tmp_path / "run-999999999"           # kept: the caller's own folder
    legacy = tmp_path / "test_old0"             # the old fixed --basetemp layout
    for d in (live, dead, mine, legacy):
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "f").write_text("x")
    (tmp_path / "stray.txt").write_text("x")
    prune_tmp_runs(tmp_path, keep=mine)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([live.name, mine.name])
    prune_tmp_runs(tmp_path / "missing")        # no folder yet: nothing to do


def test_two_runs_in_one_checkout_keep_their_files(tmp_path):
    """A second pytest started in this checkout while this one runs leaves our temp folder alone."""
    mark = tmp_path / "still-here"
    mark.write_text("x")
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "tests/test_harness.py::test_prune_frees_finished_runs_only"],
                       cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    assert mark.exists()


def test_qt_waits_allow_for_a_loaded_machine(qtbot):
    """A wait's timeout is WAIT_SCALE times what the test asked for (the UI thread is slow under load)."""
    import time
    from PySide6.QtCore import QTimer
    from conftest import WAIT_SCALE
    assert WAIT_SCALE >= 2
    done = []
    QTimer.singleShot(250, lambda: done.append(1))
    t0 = time.monotonic()
    qtbot.waitUntil(lambda: bool(done), timeout=150)        # 150 ms asked, ≥ 300 ms given
    assert time.monotonic() - t0 < 5
    import pytest
    from pytestqt.exceptions import TimeoutError as QtTimeout
    with pytest.raises(QtTimeout):                           # still times out, just later
        qtbot.waitUntil(lambda: False, timeout=20)


def test_stuck_jobs_are_named_before_the_hard_exit():
    """conftest's session end names the jobs that ignored cancel (else a leaking test is invisible)."""
    from conftest import describe_job

    def fetch_feed(progress=None, cancel=None):
        return None

    class FakeJob:
        _fn = fetch_feed
        work = "a task that uses the library"
    assert describe_job(FakeJob()) == ("FakeJob: test_harness.test_stuck_jobs_are_named_before_the_hard_exit.<locals>."
                                       "fetch_feed (a task that uses the library)")
    FakeJob.work = ""
    assert describe_job(FakeJob()).endswith(".fetch_feed")
