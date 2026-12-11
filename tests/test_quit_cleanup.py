"""App quit: running jobs are cancelled and waited for (bounded); SIGTERM stops only the relay we started."""
import os
import signal
import subprocess
import sys
import time

import pytest


def test_shutdown_all_cancels_and_waits(qtbot):
    from pspurp.ui.jobs import Job

    def until_cancelled(progress=None, cancel=None):
        while True:
            cancel.check()          # raises Cancelled once the app quits
            time.sleep(0.01)

    j = Job(until_cancelled)
    j.start()
    qtbot.waitUntil(j.isRunning, timeout=2000)
    t0 = time.monotonic()
    assert Job.shutdown_all(3000) == []
    assert time.monotonic() - t0 < 2 and not j.isRunning()


def test_shutdown_all_is_bounded_and_detaches(qtbot):
    from PySide6.QtCore import QObject
    from pspurp.ui.jobs import Job
    parent = QObject()
    j = Job(lambda: time.sleep(1.0), with_progress=False)   # ignores cancel (a network call)
    j.setParent(parent)
    j.start()
    qtbot.waitUntil(j.isRunning, timeout=2000)
    t0 = time.monotonic()
    left = Job.shutdown_all(150)
    assert left == [j] and time.monotonic() - t0 < 0.8
    assert j.parent() is None            # closing the windows can't destroy it now
    assert j.wait(5000)                  # let it end for the test run


def test_shutdown_all_skips_jobs_whose_widget_is_gone(qtbot):
    """A finished job deleted with its parent stays in Job._live until its cleanup timer runs: quit must not trip
    over it (it raised, so the running jobs were never cancelled and Qt aborted destroying them)."""
    import shiboken6
    from PySide6.QtCore import QObject
    from pspurp.ui.jobs import Job

    parent = QObject()
    done = Job(lambda: None, with_progress=False)
    done.setParent(parent)
    done.start()
    assert done.wait(5000)
    shiboken6.delete(parent)                      # its C++ Job goes too; the wrapper is still in Job._live
    assert done in Job._live and not shiboken6.isValid(done)

    def until_cancelled(progress=None, cancel=None):
        while True:
            cancel.check()
            time.sleep(0.01)

    j = Job(until_cancelled)
    j.start()
    qtbot.waitUntil(j.isRunning, timeout=2000)
    assert Job.shutdown_all(3000) == [] and not j.isRunning()
    assert done not in Job._live
    assert Job.library_work() == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="relay is Linux only")
def test_sigterm_stops_only_our_relay(monkeypatch):
    from pspurp.core import link_relay
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    ours = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    seen = []
    try:
        monkeypatch.setattr(link_relay, "_proc", ours)
        link_relay.install_signal_handlers(lambda sig: seen.append(sig))
        os.kill(os.getpid(), signal.SIGTERM)
        for _ in range(50):
            if seen:
                break
            time.sleep(0.02)
        assert seen == [signal.SIGTERM]
        assert ours.poll() is not None                   # ours: stopped
        assert other.poll() is None                      # anyone else's: untouched
        assert link_relay._proc is None
    finally:
        for s, h in old.items():
            signal.signal(s, h)
        for p in (ours, other):
            if p.poll() is None:
                p.kill()
                p.wait()
