"""LinkWatcher: busy guard (never drop / reopen a link a sync or transfer holds), one session, retry backoff."""
from __future__ import annotations

import os
import threading
import time

from pspurp.core import link_watch as lw
from pspurp.core.errors import PSPURPError

HELLO_TEXT = "v=1\n"


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


class Pending:
    def __init__(self):
        self.busy = False
        self.events = []
        self.on_after_sync = self.on_disconnect_request = None

    def link_connected(self, fs, hello, journal):
        self.events.append("connected")

    def link_hello(self, hello):
        self.events.append("hello")

    def link_disconnected(self):
        self.events.append("disconnected")

    def link_journal(self, j):
        pass

    def journal_applied(self):
        return None, 0


class FS:
    def __init__(self):
        self._io = threading.RLock()
        self.closed = 0

    def close(self):
        self.closed += 1


def setup(tmp_path, fail=0):
    host0 = tmp_path / "host0"
    host0.mkdir()
    clock, pend = Clock(), Pending()
    made, tries = [], []

    def factory(hello):
        tries.append(clock.t)
        if len(tries) <= fail:
            raise PSPURPError("not ready")
        made.append(FS())
        return made[-1]
    w = lw.LinkWatcher(pend, find_host0=lambda: host0, usb_mode=lambda: "link", fs_factory=factory, clock=clock)
    return w, host0, clock, pend, made, tries


def hello(host0, t):
    (host0 / lw.HELLO).write_text(HELLO_TEXT)
    os.utime(host0 / lw.HELLO, (t, t))


def test_stale_hello_never_drops_a_busy_link(tmp_path):
    w, host0, clock, pend, made, _ = setup(tmp_path)
    hello(host0, clock.t)
    w.tick()
    assert w.connected and len(made) == 1
    pend.busy = True                                   # a long push: the launcher stops writing the hello
    clock.t += lw.STALE_S + 30
    w.tick()
    assert w.connected and made[0].closed == 0
    pend.busy = False                                  # just finished: still inside the grace
    clock.t += 5
    w.tick()
    assert w.connected and made[0].closed == 0
    clock.t += lw.STALE_S + lw.BUSY_GRACE_S            # really gone
    w.tick()
    assert not w.connected and made[0].closed == 1 and pend.events[-1] == "disconnected"


def test_held_io_lock_counts_as_busy(tmp_path):
    w, host0, clock, pend, made, _ = setup(tmp_path)
    hello(host0, clock.t)
    w.tick()
    held, release = threading.Event(), threading.Event()

    def worker():
        with made[0]._io:
            held.set()
            release.wait(5)
    th = threading.Thread(target=worker)
    th.start()
    held.wait(5)
    clock.t += lw.STALE_S + 1
    w.tick()
    assert w.connected and made[0].closed == 0
    release.set()
    th.join()


def test_transfer_hooks_in_flight_and_stall_allowance(tmp_path):
    w, host0, clock, pend, made, _ = setup(tmp_path)
    hello(host0, clock.t)
    w.tick()

    class T:
        in_flight = 3
        stall_allowance = 200.0
    made[0].t = T()
    clock.t += lw.STALE_S + 150
    w.tick()
    assert w.connected
    assert w._grace() == 200.0


def test_unplug_drops_even_when_busy(tmp_path):
    w, host0, clock, pend, made, _ = setup(tmp_path)
    hello(host0, clock.t)
    w.tick()
    pend.busy = True
    w.usb_mode = lambda: "none"
    w.tick()
    assert not w.connected and made[0].closed == 1


def test_retry_backoff_1_2_5_and_no_second_session(tmp_path):
    w, host0, clock, pend, made, tries = setup(tmp_path, fail=4)
    t0 = clock.t
    for _ in range(20):                                # 10 s of ticks at 0.5 s
        hello(host0, clock.t)
        w.tick()
        clock.t += 0.5
    gaps = [round(b - a, 1) for a, b in zip(tries, tries[1:])]
    assert gaps[:4] == [1.0, 2.0, 5.0, 5.0][:len(gaps[:4])]
    assert len(tries) <= 4                             # was one attempt per tick (20)
    assert tries[0] == t0
    for _ in range(12):
        hello(host0, clock.t)
        w.tick()
        clock.t += 0.5
    assert w.connected and len(made) == 1
    w.tick()
    assert len(made) == 1                              # connected: never a second session


def test_close_waits_for_the_io_lock(tmp_path):
    w, host0, clock, pend, made, _ = setup(tmp_path)
    hello(host0, clock.t)
    w.tick()
    fs = made[0]
    order = []

    def worker():
        with fs._io:
            time.sleep(0.2)
            order.append("io done")
    th = threading.Thread(target=worker)
    th.start()
    time.sleep(0.05)
    orig = fs.close
    fs.close = lambda: (order.append("close"), orig())
    w.disconnect()
    th.join()
    assert order == ["io done", "close"]


def test_default_fs_factory_reads_back_over_wifi(monkeypatch):
    """The GUI's link session asks the PSP to read every file back when the hello says link_via=wifi."""
    from pspurp.core import cardfs, psplink_transfer as pt
    from pspurp.core.link_state import Hello
    seen = []

    class _T:
        def close(self, sync=True):
            pass
    monkeypatch.setattr(pt.PspTransfer, "connect", classmethod(lambda cls, *a, **k: _T()))
    monkeypatch.setattr(cardfs, "link_cardfs", lambda t, free=None, readback=False, **k: seen.append(readback) or _T())
    lw.default_fs_factory(Hello(raw={"link_via": "wifi"}))
    lw.default_fs_factory(Hello(raw={"link_via": "usb"}))
    lw.default_fs_factory(Hello())
    assert seen == [True, False, False]
    assert lw.hello_via_wifi(Hello(raw={"link_via": " WiFi "})) and not lw.hello_via_wifi(None)


# ---------------------------------------------------------------- the command after a sync without the window
def psp(host0, card="slim", running="launcher"):
    host0.mkdir(exist_ok=True)
    (host0 / lw.HELLO).write_text(f"pspurp-hello=1\ncard_id={card}\nrunning={running}\n"
                                  + ("game=abc\n" if running == "game" else ""))
    return host0


def test_reload_is_the_watchers_command_and_only_for_the_launcher_of_that_card(tmp_path):
    root = psp(tmp_path / "host0")
    assert lw.reload_launcher(root, "slim") is True
    seq, text = (root / lw.INPUT).read_text().strip().split(" ", 1)
    assert seq.isdigit() and text == "pending apply" and not (root / ".pspurp-input.app").exists()
    (root / lw.INPUT).unlink()
    assert lw.reload_launcher(root, "street") is False           # the cable is in another PSP by now
    assert lw.reload_launcher(psp(root, running="game"), "slim") is None
    assert not (root / lw.INPUT).exists()
    assert lw.reload_launcher(tmp_path / "gone", "slim") is False


def test_reload_waits_until_the_last_command_was_read(tmp_path):
    root, clock, slept = psp(tmp_path / "host0"), Clock(), []
    f = root / lw.INPUT
    line = f"{int(clock.t * 10) % 1_000_000_000 + 4} journal ack 7\n"

    def write(t):
        f.write_text(line)
        os.utime(f, (t, t))

    def sleep(s):
        assert f.read_text() == line
        slept.append(s)
        clock.t += s
    write(clock.t - 0.1)
    assert lw.reload_launcher(root, "slim", clock, sleep) is True and len(slept) == 1 and 0.3 < slept[0] < 0.5
    assert f.read_text().split()[1:] == ["pending", "apply"] and f.read_text().split()[0] != line.split()[0]
    busy = Clock()                                               # someone writes command after command: given up, not lost
    write(busy.t)

    def again(s):
        busy.t += s
        write(busy.t)
    assert lw.reload_launcher(root, "slim", busy, again) is False and f.read_text() == line


def test_the_watcher_sends_it_after_a_sync(tmp_path):
    w, host0, clock, pend, made, _ = setup(tmp_path)
    w.root = host0
    from pspurp.core.link_state import Running
    pend.on_after_sync(None, 0, Running("launcher"))
    pend.on_after_sync(None, 3, Running("game"))
    assert not (host0 / lw.INPUT).exists()
    pend.on_after_sync(None, 3, Running("launcher"))
    assert (host0 / lw.INPUT).read_text().endswith(" pending apply\n")
