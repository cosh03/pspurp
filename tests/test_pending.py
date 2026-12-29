"""Live pending-changes model over a fake pspurp-link (and USB storage): instant plan, journal, running game."""
import os
import shutil
import time
from pathlib import Path

import pytest

from pspurp.core import cardfs, pending, saves, sync
from pspurp.core.importer import import_game
from pspurp.core.link_state import Hello, Running, parse_hello, parse_journal
from pspurp.core.pending import ConnState, Group, PendingChanges
from pspurp.core.settings import Layout, Settings

from test_twoway import game_src, world  # noqa: F401 - fixture

PG = Layout.PER_GAME


class FakeLink:
    """psplink_transfer stand-in: a folder as the PSP's ms0:, with call counters."""

    def __init__(self, root: Path) -> None:
        self.fs = cardfs.MountedCardFS(root)
        self.calls: dict[str, int] = {}

    def _n(self, k):
        self.calls[k] = self.calls.get(k, 0) + 1

    def manifest(self, path, recursive=True):
        self._n("manifest" if recursive else "names")
        return {cardfs.ms0(r): {"size": fi.size, "mtime": fi.mtime, "dir": fi.is_dir}
                for r, fi in self.fs.manifest(cardfs.card_rel(path), recursive).items()}

    def stat(self, path):
        self._n("stat")
        fi = self.fs.stat(cardfs.card_rel(path))
        return None if fi is None else {"size": fi.size, "mtime": fi.mtime, "dir": fi.is_dir}

    def pull(self, paths, dest_dir):
        self._n("pull")
        r = self.fs.pull([cardfs.card_rel(p) for p in paths], dest_dir)
        return {"done": r.done, "failed": r.failed, "missing": sorted(r.missing)}

    def push_batch(self, items, on_bytes=None, cancelled=None):
        self._n("push_batch")
        r = self.fs.push_batch([cardfs.PushItem(cardfs.card_rel(d), s, n, h, m) for s, d, n, h, m in items],
                               on_bytes, cancelled)
        return {"done": r.done, "failed": r.failed, "cancelled": r.cancelled}

    def delete_batch(self, paths):
        self._n("delete_batch")
        r = self.fs.delete_batch([cardfs.card_rel(p) for p in paths])
        return {"done": r.done, "failed": r.failed}

    def mkdirs(self, paths):
        self.fs.mkdirs([cardfs.card_rel(p) for p in paths])

    def rmdirs(self, paths):
        self.fs.rmdirs([cardfs.card_rel(p) for p in paths])

    def rename(self, a, b):
        self.fs.rename(cardfs.card_rel(a), cardfs.card_rel(b))

    def free_bytes(self):
        return 4 << 30


def hello_text(**kw) -> str:
    """host0:/pspurp-hello as the launcher writes it (DESIGN.md §8)."""
    d = {"pspurp-hello": 1, "card_id": "card1", "launcher": "0.5", "link": "1.0", "link_mode": "user",
         "running": "launcher", "game": "-", "card_free_mb": 4096, "card_total_mb": 8192, "battery": 80,
         "charging": 0, "ac": 0, "journal_id": "1700000000", "journal_head": 0, "journal_base": 0,
         "psp_time": 1300000000, "dev": 0}
    r = kw.pop("running", None)
    if isinstance(r, str):
        d["running"] = r
    if isinstance(r, dict):
        d["running"] = r["kind"]
        if r.get("dir"):
            d["game_dir"] = r["dir"]
            d["game"] = r["dir"].rsplit("/", 1)[-1]
        if r.get("eboot"):
            d["eboot"] = r["eboot"]
    if "journal_seq" in kw:
        d["journal_head"] = kw.pop("journal_seq")
    d.update(kw)
    return "\n".join(f"{k}={v}" for k, v in d.items()) + "\n"


def hello(**kw):
    return parse_hello(hello_text(**kw))


def jline(seq: int, typ: str, **kv) -> str:
    from pspurp.core.link_state import fnv1a32
    body = f"{seq} 1300000000 {typ}" + "".join(f" {k}={v}" for k, v in kv.items())
    return f"{body} *{fnv1a32(body.encode()):08x}"


def journal_text(*lines: str, id: str = "1700000000", base: int = 0, lost: int = 0) -> str:
    head = f"#PSPURP-JOURNAL 1 id={id} base={base}" + (f" lost={lost}" if lost else "")
    return "\n".join([head, *lines]) + "\n"


@pytest.fixture
def model(lib):
    s = Settings()
    s.layout = PG
    s.home_menu = None
    m = PendingChanges(lib, s)
    yield m
    m.close()


def connect(model, card, **kw):
    link = FakeLink(card)
    fs = cardfs.LinkCardFS(link)
    model.link_connected(fs, hello(**kw), journal=kw.pop("journal", None))
    assert model.wait_idle()
    return link, fs


def keys(model, group):
    return {i.key for i in model.items() if i.group == group}


def test_parse_hello_and_journal():
    h = parse_hello(hello_text(card_id="-", battery=-1, card_free_mb=10, running="game", game="a",
                               game_dir="ms0:/PSP/GAME/PSPURP/games/a",
                               eboot="ms0:/PSP/GAME/PSPURP/players/easyrpg/EBOOT.PBP", journal_head=7),
                    now=1300000100)
    assert h.card_id == "" and h.battery is None and h.free_bytes == 10 << 20 and h.journal_seq == 7
    assert h.running.kind == "game" and h.running.game == "a" and h.clock_skew == 100
    assert h.running.protected[:2] == ("PSP/GAME/PSPURP/games/a", "PSP/GAME/PSPURP/players/easyrpg")
    assert "PSP/RETROARCH/SAVEFILES" in h.running.protected
    assert hello().running.protected == ()
    torn = jline(4, "save", game="a", path="ms0:/PSP/q", change="new")[:-3] + "zzz"
    text = journal_text(jline(1, "save", game="a", path="ms0:/PSP/GAME/X/Save%2001.lsd", change="new", size=3,
                              mtime="20110101120000"),
                        jline(2, "save", game="a", path="ms0:/PSP/x", change="deleted"),
                        jline(3, "state", sort="title"), torn,
                        jline(5, "controls", game="a", file="ms0:/PSP/GAME/PSPURP/games/a/controls.cfg", by="menu"),
                        jline(6, "play", game="a", start=1, end=2, secs=1, how="back"),
                        base=0, lost=0)
    j = parse_journal(text)
    assert j.id == "1700000000" and j.seqs == [1, 2, 3, 5, 6] and j.head == 6
    assert [(e.seq, e.op, e.path) for e in j.entries] == [
        (1, "write", "PSP/GAME/X/Save 01.lsd"), (2, "delete", "PSP/x"),
        (5, "write", "PSP/GAME/PSPURP/games/a/controls.cfg"), (6, "play", "PSP/GAME/PSPURP/games/a")]
    assert j.entries[0].size == 3
    assert parse_journal(journal_text(lost=9)).lost == 9


def test_link_connect_plans_groups_and_syncs(lib, card, world, model):
    a, b, g = world["a"], world["b"], world["g"]
    assert not model.known and model.items() == []
    link, fs = connect(model, card)
    assert model.connection.state == ConnState.LINK and model.connection.hello.battery == 80
    assert model.known
    assert keys(model, Group.NEW) == {f"game:{b.id}"}
    assert keys(model, Group.UPDATES) == {f"game:{g.id}"}           # the hand copy taken over
    assert f"save:{a.id}" in keys(model, Group.SAVES_FROM_PSP)
    assert f"save:{b.id}" in keys(model, Group.SAVES_TO_PSP)
    assert any(k.startswith("import:") for k in keys(model, Group.FROM_PSP))
    t = model.totals()
    assert t.count >= 4 and t.fits and t.free_bytes == 4 << 30
    # untick one, sync the rest
    model.set_selected(f"save:{b.id}", False)
    assert not model.item(f"save:{b.id}").selected
    assert model.sync()
    assert model.wait_idle(60)
    out = model.last_outcome
    assert not out.failed and not out.cancelled, out.failed
    assert (card / "PSP/GAME/BetaGame/RPG_RT.ldb").is_file()
    assert not (card / "PSP/GAME/BetaGame/Save01.lsd").exists()      # that one was unticked
    assert link.calls["push_batch"] >= 1
    # the plan that follows: only Beta's save (still unticked → proposed again) and the new game's hand copy
    left = {i.key for i in model.items() if i.selected}
    assert f"save:{b.id}" in left and f"game:{b.id}" not in left


def test_journal_save_on_psp_replans_fast_without_full_check(lib, card, world, model):
    a = world["a"]
    link, fs = connect(model, card)
    model.set_selected(f"save:{world['b'].id}", False)
    assert model.sync() and model.wait_idle(60)
    model.link_disconnected()
    # the PSP saves Alpha while away; it comes back with one journal entry
    (card / "PSP/GAME/AlphaGame/Save01.lsd").write_bytes(b"alpha-newest")
    link.calls.clear()
    j = parse_journal(journal_text(jline(1, "save", game="x", path="ms0:/PSP/GAME/AlphaGame/Save01.lsd",
                                         change="changed", size=12, mtime="20110101120000")))
    c0 = time.process_time()    # CPU, not wall clock: a loaded test host stretches the wall time, not the work
    model.link_connected(fs, hello(journal_seq=1), journal=j)
    assert model.wait_idle()
    assert time.process_time() - c0 < 1.0 and model.plan_seconds < 1.0
    assert link.calls.get("manifest", 0) == 0                        # no full card read
    it = model.item(f"save:{a.id}")
    assert it is not None and it.group == Group.SAVES_FROM_PSP and it.selected
    assert model._shadow.path("PSP/GAME/AlphaGame/Save01.lsd").read_bytes() == b"alpha-newest"


def test_journal_gap_reads_the_whole_card(lib, card, world, model):
    link, fs = connect(model, card)
    model._shadow.set_journal_seq(5, "card1")
    model.link_disconnected()
    link.calls.clear()
    model.link_connected(fs, hello(journal_seq=9), journal=parse_journal(journal_text(jline(9, "state", a=1), base=8)))
    assert model.wait_idle()
    assert link.calls.get("manifest", 0) >= 1


def test_running_game_is_left_alone_then_synced_after_quit(lib, card, world, model):
    a = world["a"]
    # Alpha needs an update on the PSP: change it in the library
    (lib.game_dir(a.id) / "Extra.txt").write_text("new file")
    lib.file_index(a.id, refresh=True)
    running = {"kind": "game", "eboot": "ms0:/PSP/GAME/AlphaGame/EBOOT.PBP", "dir": "ms0:/PSP/GAME/AlphaGame"}
    link, fs = connect(model, card, running=running)
    it = model.item(f"game:{a.id}")
    assert it is not None and it.blocked and it.deferred
    assert model.sync() and model.wait_idle(60)
    assert not (card / "PSP/GAME/AlphaGame/Extra.txt").exists()       # never touched while it runs
    assert (card / "PSP/GAME/BetaGame/RPG_RT.ldb").is_file()          # the rest went
    assert f"game:{a.id}" in model.last_outcome.deferred
    model.link_hello(hello(running="launcher"))              # the game quit
    deadline = time.monotonic() + 30
    while not (card / "PSP/GAME/AlphaGame/Extra.txt").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert model.wait_idle(60)
    assert (card / "PSP/GAME/AlphaGame/Extra.txt").read_text() == "new file"


def test_library_change_replans(lib, card, world, model, tmp_path):
    connect(model, card)
    c = import_game(game_src(tmp_path / "s" / "Delta", "Delta Game"), lib)
    model.library_changed(c.id, "import")
    assert model.wait_idle()
    assert f"game:{c.id}" in keys(model, Group.NEW)


def test_usb_storage_uses_the_same_core(lib, card, world, model):
    b = world["b"]
    model.usb_connected(card, "STICK")
    assert model.wait_idle()
    assert model.connection.state == ConnState.USB_STORAGE
    assert (card / pending.CARD_ID_REL).is_file()
    assert f"game:{b.id}" in keys(model, Group.NEW)
    assert model.sync() and model.wait_idle(60)
    assert not model.last_outcome.failed, model.last_outcome.failed
    assert (card / "PSP/GAME/BetaGame/RPG_RT.ldb").is_file()
    assert sync.card_status(lib, card, PG).games[b.id].state == sync.SyncState.SYNCED
    model.usb_ejecting()
    model.usb_disconnected()
    assert model.connection.state == ConnState.DISCONNECTED and model._shadow.verified


def test_removed_game_is_not_reimported(lib, card, world, model):
    a = world["a"]
    lib.remove(a.id)
    connect(model, card)
    it = model.item(f"remove:{a.id}")
    assert it is not None and it.group == Group.REMOVED and not it.selected
    assert not any(i.group == Group.FROM_PSP and i.title == "Alpha Game" and i.selected for i in model.items())
    model.set_selected(f"remove:{a.id}", True)
    assert model.wait_idle()
    assert model.item(f"remove:{a.id}").selected
    assert model.sync() and model.wait_idle(60)
    assert not (card / "PSP/GAME/AlphaGame/RPG_RT.ldb").exists()
    assert (card / "PSP/GAME/AlphaGame/Save01.lsd").exists()           # saves stay


def test_qt_model_relays_signals_on_the_ui_thread(lib, card, world, qapp, qtbot):
    from pspurp.ui.pending_model import PendingChangesModel
    s = Settings()
    s.layout = PG
    s.home_menu = None
    m = PendingChangesModel(library=lib, settings=s)
    try:
        with qtbot.waitSignal(m.connectionChanged, timeout=5000):
            m.link_connected(cardfs.LinkCardFS(FakeLink(card)), hello())
        qtbot.waitUntil(lambda: m.known and bool(m.groups()), timeout=10000)
        assert m.connection().hello.battery == 80
        assert [g.id for g in m.groups()][0] == Group.NEW
        with qtbot.waitSignal(m.syncFinished, timeout=30000) as sig:
            assert m.sync()
        assert not sig.args[0].failed
        assert m.summary() in ("1 to sync", "2 to sync", "Up to date") or m.summary().endswith("to sync")
    finally:
        m.close()


# ---- the link glue: host0: hello / journal → model, acks + pending apply → launcher ----------------------
class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


def make_watcher(model, card, host0, clock, bus=lambda: "link"):
    from pspurp.core.link_watch import LinkWatcher
    links = []

    def factory(h):
        link = FakeLink(card)
        links.append(link)
        return cardfs.LinkCardFS(link)
    return LinkWatcher(model, find_host0=lambda: host0, usb_mode=bus, fs_factory=factory, clock=clock), links


def put(host0: Path, name: str, text: str, clock) -> None:
    import os
    (host0 / name).write_text(text)
    os.utime(host0 / name, (clock.t, clock.t))


def settle(w, model, clock, n=4):
    for _ in range(n):
        assert model.wait_idle(60)
        clock.t += 0.6
        w.tick()


def test_link_watcher_connects_acks_follows_and_drops(lib, card, world, model, tmp_path):
    host0 = tmp_path / "host0"
    host0.mkdir()
    clock = Clock()
    w, links = make_watcher(model, card, host0, clock)
    w.tick()
    assert not w.connected                                       # no hello yet
    put(host0, "pspurp-hello", hello_text(journal_seq=3, journal_base=0), clock)
    put(host0, "pspurp-journal", journal_text(jline(1, "state", a=1), jline(2, "state", a=2),
                                              jline(3, "state", a=3)), clock)
    w.tick()
    assert w.connected and model.connection.state == ConnState.LINK
    settle(w, model, clock)
    assert model.known and model.journal_applied() == ("1700000000", 3)
    assert (host0 / "pspurp-input").read_text().split()[1:] == ["journal", "ack", "3"]
    # the PSP saves a game: a new journal copy + hello
    (card / "PSP/GAME/AlphaGame/Save01.lsd").write_bytes(b"from-the-psp")
    clock.t += 2
    put(host0, "pspurp-journal", journal_text(jline(4, "save", game="x", path="ms0:/PSP/GAME/AlphaGame/Save01.lsd",
                                                    change="changed", size=12), base=3), clock)
    put(host0, "pspurp-hello", hello_text(journal_seq=4, journal_base=3, battery=50), clock)
    settle(w, model, clock)
    assert model.connection.hello.battery == 50
    assert model._shadow.path("PSP/GAME/AlphaGame/Save01.lsd").read_bytes() == b"from-the-psp"
    assert (host0 / "pspurp-input").read_text().split()[1:] == ["journal", "ack", "4"]
    # a sync while the launcher runs → "pending apply"
    assert model.sync() and model.wait_idle(60)
    settle(w, model, clock, 2)
    assert (host0 / "pspurp-input").read_text().split()[1:] == ["pending", "apply"]
    # the hello stops (cable out, PSP asleep): disconnected after 25 s
    clock.t += 30
    w.tick()
    assert not w.connected and model.connection.state == ConnState.DISCONNECTED


def test_link_watcher_disconnect_waits_for_the_next_session(lib, card, world, model, tmp_path):
    host0 = tmp_path / "host0"
    host0.mkdir()
    clock = Clock()
    bus = {"mode": "link"}
    w, _ = make_watcher(model, card, host0, clock, bus=lambda: bus["mode"])
    put(host0, "pspurp-hello", hello_text(), clock)
    w.tick()
    assert w.connected
    model.disconnect_link()
    assert not w.connected and model.connection.state == ConnState.DISCONNECTED
    clock.t += 1
    put(host0, "pspurp-hello", hello_text(battery=70), clock)
    w.tick()
    assert not w.connected                                       # the owner said disconnect
    bus["mode"] = "none"
    w.tick()                                                      # cable out
    bus["mode"] = "link"
    clock.t += 6                                                  # host0: is looked for every 5 s
    put(host0, "pspurp-hello", hello_text(battery=71), clock)
    w.tick()
    assert w.connected                                            # plugged in again


def test_sync_waits_for_the_workers_round(lib, card, world, model, monkeypatch):
    """No replan runs next to a sync: a sync started while the worker plans waits for that round to end."""
    connect(model, card)
    ran = []
    real = pending.sync_core.run
    monkeypatch.setattr(pending.sync_core, "run", lambda *a, **k: (ran.append(1), real(*a, **k))[1])
    with model._lock:
        model._working = True                         # the worker is in a round
    assert model.sync(via_usb=False)
    time.sleep(0.3)
    assert not ran and model.progress.message == "Waiting for the sync plan to be ready…"
    with model._lock:
        model._working = False
        model._cv.notify_all()
    assert model.wait_idle(60) and ran


def test_sync_waiting_for_the_worker_can_be_cancelled(lib, card, world, model, monkeypatch):
    connect(model, card)
    ran = []
    monkeypatch.setattr(pending.sync_core, "run", lambda *a, **k: ran.append(1))
    with model._lock:
        model._working = True
    assert model.sync(via_usb=False)
    time.sleep(0.2)
    model.cancel()
    model._sync_thread.join(10)
    assert not model._sync_thread.is_alive() and not ran
    with model._lock:
        model._working = False


def test_battery_at_stop_level_stops_the_sync_with_its_reason(lib, card, world, model):
    """Already at <= 5 % on battery power when Sync is pressed: stopped before anything is written, the outcome
    says why (the summary shows it); on the charger the same level syncs."""
    connect(model, card, battery=4)
    assert model.sync(via_usb=False) and model.wait_idle(60)
    out = model.last_outcome
    assert out.cancelled and "4%" in out.stop_reason and not out.failed
    assert not (card / "PSP/GAME/BetaGame/RPG_RT.ldb").exists()
    model.link_hello(hello(battery=4, charging=1))
    assert model.sync(via_usb=False) and model.wait_idle(60)
    out = model.last_outcome
    assert not out.cancelled and not out.stop_reason and (card / "PSP/GAME/BetaGame/RPG_RT.ldb").is_file()


def test_battery_dropping_mid_sync_stops_it(lib, card, world, model, monkeypatch):
    """A hello at <= 5 % (not charging) while the sync runs cancels it like Stop, with the reason; 15 % doesn't."""
    connect(model, card, battery=30)
    seen = []

    def fake_run(*a, **k):
        cancel = a[7]
        model.link_hello(hello(battery=15))
        seen.append(cancel.cancelled)
        model.link_hello(hello(battery=5))
        seen.append(cancel.cancelled)
        raise pending.Cancelled()
    monkeypatch.setattr(pending.sync_core, "run", fake_run)
    assert model.sync(via_usb=False) and model.wait_idle(60)
    assert seen == [False, True]
    out = model.last_outcome
    assert out.cancelled and "5%" in out.stop_reason
    # a plain Stop keeps no battery reason
    def stopped(*a, **k):
        a[7].cancel()
        raise pending.Cancelled()
    monkeypatch.setattr(pending.sync_core, "run", stopped)
    model.link_hello(hello(battery=30))
    assert model.sync(via_usb=False) and model.wait_idle(60)
    assert model.last_outcome.cancelled and model.last_outcome.stop_reason == ""


def _hand_edit(lib, gid):
    p = lib.game_dir(gid) / "Music" / "Theme.mid"
    b = bytearray(p.read_bytes())
    b[-1] ^= 0xFF
    p.write_bytes(bytes(b))
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    return bytes(b)


def test_worker_finds_a_hand_edited_game_by_itself(lib, card, world, model):
    connect(model, card)
    a = world["a"]
    assert f"game:{a.id}" not in keys(model, Group.UPDATES)
    _hand_edit(lib, a.id)
    end = time.monotonic() + 30
    while f"game:{a.id}" not in keys(model, Group.UPDATES) and time.monotonic() < end:
        time.sleep(0.1)
    assert f"game:{a.id}" in keys(model, Group.UPDATES)


def test_sync_sends_a_hand_edit_the_worker_has_not_seen_yet(lib, card, world, model, monkeypatch):
    monkeypatch.setattr(pending.originals, "scan_some", lambda lib, budget=0: [])
    connect(model, card)
    a = world["a"]
    data = _hand_edit(lib, a.id)
    assert model.sync(via_usb=False) and model.wait_idle(60)
    assert (world["ad"] / "Music" / "Theme.mid").read_bytes() == data


def test_item_progress_reports_each_row(lib, card, world, model):
    connect(model, card)
    seen = {}
    model.on_change = (lambda what: what.startswith("item:") and seen.__setitem__(
        what[5:], model.item_progress[what[5:]]))
    assert model.sync() and model.wait_idle(60)
    b = world["b"]
    assert seen.get(f"game:{b.id}") == 1.0
    assert seen.get(f"save:{b.id}") == 1.0


def test_link_sync_converges_pico8_shared_saves_2011_clock_and_launcher_pending(lib, card, tmp_path):
    """Owner's first real link syncs: PICO-8 saves in the shared cdata/ kept being proposed (the cart was a
    placeholder in the shadow, so cartdata() keys were unknown) and the launcher update written to pending/ came
    back. Sync twice with nothing new in between: the second plan must be empty."""
    import os
    import shutil as sh_
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    from test_pspurp import P8
    d = tmp_path / "src"
    d.mkdir()
    (d / "starhop.p8").write_text(P8 + "-- " + "x" * 3000 + "\n")        # big enough to be a placeholder before
    rec = import_game(d / "starhop.p8", lib)
    (card / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
    s = Settings()
    s.layout = Layout.PSPURP
    s.home_menu = None
    m = PendingChanges(lib, s)
    fake = FakePsp(card)
    t = pt.PspTransfer.connect(fake.connector)
    fs = cardfs.link_cardfs(t)
    try:
        m.link_connected(fs, hello(running="launcher"), journal=parse_journal(journal_text()))
        assert m.wait_idle(60) and m.sync() and m.wait_idle(60)
        assert not m.last_outcome.failed, m.last_outcome.failed
        assert m.wait_idle(60)
        pl = m.item("players")
        assert pl is None or "launcher" not in pl.detail, pl.detail          # waiting in pending/ counts as written
        # the PSP plays it: a save in the shared cdata/ with a 2011 clock time; the launcher applies pending/
        cdata = card / "PSP/GAME/PSPURP/players/pico8/cdata"
        cdata.mkdir(parents=True, exist_ok=True)
        (cdata / "starhop_1.p8d.txt").write_text("1\n" * 260)
        os.utime(cdata / "starhop_1.p8d.txt", (1293983088, 1293983088))
        pend = card / "PSP/PSPURP/pending"
        if pend.is_dir():
            for f in pend.iterdir():
                os.replace(f, card / "PSP/GAME/PSPURP" / f.name)
            sh_.rmtree(pend)
        j = journal_text(jline(1, "save", game=rec.id, path="ms0:/PSP/GAME/PSPURP/players/pico8/cdata/starhop_1.p8d.txt",
                               change="new", size=520))
        m.link_hello(hello(running="launcher", launcher="0.6", journal_seq=1))
        m.link_journal(parse_journal(j))
        assert m.wait_idle(60)
        assert m.item(f"save:{rec.id}") is not None and m.item(f"save:{rec.id}").group == Group.SAVES_FROM_PSP
        assert m.sync() and m.wait_idle(60)
        assert not m.last_outcome.failed, m.last_outcome.failed
        assert m.wait_idle(60)
        left = [i for i in m.items() if i.selected]
        assert left == [], left
        # and once more, with nothing new: still nothing
        m.library_changed()
        assert m.wait_idle(60)
        assert [i for i in m.items() if i.selected] == []
    finally:
        m.close()
        t.close()


def test_unticked_new_game_leaves_no_game_list_item(lib, card, tmp_path):
    """Launcher layout: a new game left unticked must not keep a 0-byte "Update the PSPURP game list" item, and a
    game copied in a sync gets its save hint in the game list at once (no second sync for the list)."""
    from test_pspurp import P8
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    d = tmp_path / "src"
    d.mkdir()
    (d / "starhop.p8").write_text(P8)
    import_game(d / "starhop.p8", lib)
    (card / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
    s = Settings()
    s.layout = Layout.PSPURP
    s.home_menu = None
    m = PendingChanges(lib, s)
    fake = FakePsp(card)
    t = pt.PspTransfer.connect(fake.connector)
    try:
        m.link_connected(cardfs.link_cardfs(t), hello(running="xmb"), journal=parse_journal(journal_text()))
        assert m.wait_idle(60) and m.sync() and m.wait_idle(60)
        (d / "later.p8").write_text(P8.replace("star hop", "later game").replace("starhop_1", "later_1"))
        other = import_game(d / "later.p8", lib)                      # same player: nothing shared to write
        m.library_changed()
        assert m.wait_idle(60)
        m.set_selected(f"game:{other.id}", False)
        assert m.item("players") is None                               # unticked: nothing shared to do
        for _ in range(2):
            assert m.sync() and m.wait_idle(60)
            assert not m.last_outcome.failed, m.last_outcome.failed
            assert m.wait_idle(60)
        assert [i for i in m.items() if i.selected] == [], [i for i in m.items() if i.selected]
        assert m.item("players") is None
    finally:
        m.close()
        t.close()


def test_link_stop_keeps_the_users_ticks(lib, card, tmp_path):
    """Street HW 2026-12-11 (hwsys stop run): the user ticked a game the space reserve leaves out, stopped the sync
    mid copy, synced again: the game wasn't copied (done=[]): the stopped sync had reset every tick to the default.
    A stopped sync keeps the user's ticks / unticks for the next one; a finished one still goes back to defaults."""
    import os
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    src = game_src(tmp_path / "g", "Stop Ticks")
    for i in range(120):
        (src / "Music" / f"t{i:03d}.wav").write_bytes(os.urandom(32 * 1024))
    rec = import_game(src, lib)
    other = import_game(game_src(tmp_path / "h", "Left Alone"), lib)
    (card / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
    s = Settings()
    s.layout = Layout.PER_GAME
    s.home_menu = None
    m = PendingChanges(lib, s)
    fake = FakePsp(card)
    fake.slow_file = 0.02
    t = pt.PspTransfer.connect(fake.connector)
    try:
        m.link_connected(cardfs.link_cardfs(t), hello(running="launcher"))
        assert m.wait_idle(60)
        key, okey = f"game:{rec.id}", f"game:{other.id}"
        if not m.item(key).selected:
            m.set_selected(key, True)
        m.set_selected(okey, False)                                     # the user's "not this one"
        assert m.wait_idle(60)
        assert m.item(key).selected and not m.item(okey).selected
        assert m.sync()
        t0 = time.time()
        while time.time() - t0 < 30 and getattr(m.progress.stats, "files_done", 0) < 10:
            time.sleep(0.02)
        m.cancel()
        assert m.wait_idle(60)
        assert m.last_outcome.cancelled
        assert m.wait_idle(60)
        assert m.item(okey) is not None and not m.item(okey).selected, "the untick was lost by the Stop"
        fake.slow_file = 0.0
        assert m.sync() and m.wait_idle(120)
        o = m.last_outcome
        assert o.done and not o.failed and key in o.keys and okey not in o.keys, (o.keys, o.done, o.failed)
        assert not (card / "PSP" / "GAME" / "PSPURP" / "games" / other.id).exists()
        m.library_changed()                                             # finished: back to the defaults
        assert m.wait_idle(60)
        assert m.item(okey).selected
    finally:
        m.close()
        t.close()


def test_link_stop_mid_copy_then_sync_again(lib, card, tmp_path):
    """Street HW (REVIEW-S4b): a Stop during a link copy left the session dead, so the re-read after it and every
    later Sync failed "The PSP link dropped while sending ([Errno 9] ...)" until a replug. The next Sync finishes."""
    import os
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    src = game_src(tmp_path / "g", "Stop Dead")
    for i in range(120):
        (src / "Music" / f"t{i:03d}.wav").write_bytes(os.urandom(32 * 1024))
    rec = import_game(src, lib)
    (card / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
    s = Settings()
    s.layout = Layout.PER_GAME
    s.home_menu = None
    m = PendingChanges(lib, s)
    fake = FakePsp(card)
    fake.slow_file = 0.02
    t = pt.PspTransfer.connect(fake.connector)
    try:
        m.link_connected(cardfs.link_cardfs(t), hello(running="launcher"))
        assert m.wait_idle(60)
        key = f"game:{rec.id}"
        if not m.item(key).selected:
            m.set_selected(key, True)
            assert m.wait_idle(60)
        assert m.sync({key})
        t0 = time.time()
        while time.time() - t0 < 30 and getattr(m.progress.stats, "files_done", 0) < 10:
            time.sleep(0.02)
        m.cancel()
        assert m.wait_idle(60)
        assert m.last_outcome.cancelled
        time.sleep(0.5)
        assert m.wait_idle(60)
        fake.slow_file = 0.0
        assert m.sync({key}) and m.wait_idle(120)
        o = m.last_outcome
        assert not o.failed and o.done, (o.done, o.failed)
        assert not t.closed
        m.library_changed()                                             # and a re-plan after it: nothing left
        assert m.wait_idle(60)
        assert m.item(key) is None or not m.item(key).selected, m.item(key)
    finally:
        m.close()
        t.close()


# ---- On your PSP: the games on the stick, removals as pending rows -----------------------------------------
def test_on_psp_lists_games_and_removals_run_with_sync(lib, card, world, model):
    a = world["a"]
    connect(model, card)
    by = {g.title: g for g in model.on_psp}
    alpha, stranger = by["Alpha Game"], by["Stranger"]
    assert alpha.state == "synced" and alpha.in_library and alpha.size_bytes > 0 and alpha.saves == 1
    assert stranger.state == "hand-copied" and stranger.can_move and not stranger.in_library
    assert "stay on the PSP" in alpha.removal_note() and "stay on the PSP" in stranger.removal_note()  # default
    assert "backed up to this PC" in alpha.removal_note(False)
    assert "can't be backed up" in stranger.removal_note(False) and "backed up to" not in stranger.removal_note(False)
    assert model.on_psp_as_of > 0
    model.request_removal([alpha.key, stranger.key], keep_saves=False)      # "Also delete saves" ticked
    rows = {i.key: i for i in model.items() if i.group == Group.REMOVED}
    assert {f"psprm:{alpha.key}", f"psprm:{stranger.key}"} <= set(rows) and all(r.selected for r in rows.values())
    queued = next(g for g in model.on_psp if g.key == alpha.key)
    assert queued.removal and not queued.removal_keep        # the row follows the queued choice (review run51 #3)
    model.cancel_removal(stranger.key)
    assert next(g for g in model.on_psp if g.key == stranger.key).removal_keep     # back to the default
    assert f"psprm:{stranger.key}" not in {i.key for i in model.items()}
    # everything else unticked: only the removal runs
    for i in model.items():
        if i.can_toggle and not i.key.startswith("psprm:"):
            model.set_selected(i.key, False)
    assert model.sync() and model.wait_idle(60)
    out = model.last_outcome
    assert not out.failed, out.failed
    assert not (card / "PSP/GAME/AlphaGame").exists()
    assert "“Alpha Game” removed from the PSP" in out.done                   # the outcome says so (was overwritten)
    assert (saves.list_backups(lib, a.id)[0].path / "Save01.lsd").read_bytes() == b"alpha-new"   # backed up first
    assert lib.get(a.id).psp_sync is False                          # not copied back by the next plan
    assert model.wait_idle(60)
    assert "Alpha Game" not in {g.title for g in model.on_psp}
    assert not any(i.game_id == a.id and i.group in (Group.NEW, Group.UPDATES) for i in model.items())


def test_removal_keeps_saves_on_the_psp_by_default(lib, card, world, model):
    """Owner 12-13: Remove from PSP leaves the saves on the memory stick unless "Also delete saves" was ticked
    (library game and hand-copied game alike); only the game files go."""
    a = world["a"]
    connect(model, card)
    by = {g.title: g for g in model.on_psp}
    alpha, stranger = by["Alpha Game"], by["Stranger"]
    assert alpha.saves and stranger.saves
    model.request_removal([alpha.key, stranger.key])                 # no keep_saves: the default
    rows = {i.key: i for i in model.items() if i.group == Group.REMOVED}
    assert "stay on the PSP" in rows[f"psprm:{alpha.key}"].detail
    for i in model.items():
        if i.can_toggle and not i.key.startswith("psprm:"):
            model.set_selected(i.key, False)
    assert model.sync() and model.wait_idle(60)
    out = model.last_outcome
    assert not out.failed, out.failed
    assert any("saves kept there" in d for d in out.done), out.done
    left = sorted(p.name for p in (card / "PSP/GAME/AlphaGame").iterdir())
    assert left == ["Save01.lsd", sync.MANIFEST] and (card / "PSP/GAME/AlphaGame/Save01.lsd").read_bytes() == b"alpha-new"
    assert sync.read_manifest(card / "PSP/GAME/AlphaGame")["removed"]     # its folder, marked removed
    sd = world["sd"]           # not in the library: nothing to mark, just its save
    assert sorted(p.name for p in sd.iterdir()) == ["Save01.lsd"] and (sd / "Save01.lsd").read_bytes() == b"s-psp"

    assert lib.get(a.id).psp_sync is False                          # not copied back by the next plan
    assert model.wait_idle(60)
    assert not {"Alpha Game", "Stranger"} & {g.title for g in model.on_psp}
    assert not any(i.game_id == a.id and i.group in (Group.NEW, Group.UPDATES) for i in model.items())
    # put back: the same folder, its save untouched (review run51 #1: was AlphaGame2 + an orphaned AlphaGame/)
    sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id]))
    assert not (card / "PSP/GAME/AlphaGame2").exists()
    assert (card / "PSP/GAME/AlphaGame/Save01.lsd").read_bytes() == b"alpha-new"
    assert sync.read_manifest(card / "PSP/GAME/AlphaGame").get("game_id") == a.id
    assert sync.game_left_in(card / "PSP/GAME/AlphaGame", card)


def test_kept_saves_removal_that_leaves_the_game_is_reported_failed(lib, card, world, model, monkeypatch):
    """Review run51 #2: with the saves kept the folder stays, so the check is "no game left in it"."""
    from pspurp.core import manage
    connect(model, card)
    alpha = next(g for g in model.on_psp if g.title == "Alpha Game")
    monkeypatch.setattr(manage, "delete_card_game", lambda *a, **k: None)     # "succeeds" but deletes nothing
    model.request_removal([alpha.key])
    for i in model.items():
        if i.can_toggle and not i.key.startswith("psprm:"):
            model.set_selected(i.key, False)
    assert model.sync() and model.wait_idle(60)
    out = model.last_outcome
    assert out.failed.get("Alpha Game") == "It is still on the PSP.", (out.failed, out.done)
    assert not any("“Alpha Game” removed" in d for d in out.done), out.done
    assert alpha.key in model._removals                       # still queued for the next Sync


def _trash_dirs(card):
    return [p for p in card.rglob(f"*{cardfs.TRASH_TAG}*") if p.is_dir()]


def _wait_no_trash(card, model, secs=20.0):
    end = time.monotonic() + secs
    while (_trash_dirs(card) or model._shadow.meta.get("trash")) and time.monotonic() < end:
        time.sleep(0.05)
    return not _trash_dirs(card) and not model._shadow.meta.get("trash")


def test_removed_game_goes_to_trash_by_parts_and_is_freed_while_idle(lib, card, world, model, monkeypatch):
    from pspurp.core import shadow as shmod
    monkeypatch.setattr(shmod, "TRASH_MIN_FILES", 1)
    link, fs = connect(model, card)
    renames, seen = [], []
    real_rename, real_reclaim = link.rename, shmod.ShadowCard.reclaim
    link.rename = lambda a, b: (renames.append((a, b)), real_rename(a, b))[1]

    def reclaim(self, *a, **kw):
        seen.append(dict(self.meta.get("trash") or {}))
        return real_reclaim(self, *a, **kw)
    monkeypatch.setattr(shmod.ShadowCard, "reclaim", reclaim)
    alpha = next(g for g in model.on_psp if g.title == "Alpha Game")
    model.request_removal([alpha.key], keep_saves=False)
    for i in model.items():
        if i.can_toggle and not i.key.startswith("psprm:"):
            model.set_selected(i.key, False)
    link.calls.clear()
    assert model.sync() and model.wait_idle(60)
    assert not model.last_outcome.failed, model.last_outcome.failed
    trash = [b for _a, b in renames if cardfs.TRASH_TAG in b]    # one rename per part, never the game's own folder:
    assert trash and all(b.startswith("ms0:/PSP/GAME/AlphaGame/") for b in trash)  # a save nobody listed could be in it
    assert seen and any(k.startswith("PSP/GAME/AlphaGame/") and v > 0 for k, v in seen[0].items())
    assert _wait_no_trash(card, model)              # freed by the worker afterwards (launcher running, idle)
    assert model.wait_idle() and not (card / "PSP/GAME/AlphaGame").exists()        # and the emptied folder with it
    assert "Alpha Game" not in {g.title for g in model.on_psp}
    assert not any(cardfs.TRASH_TAG in r for r in model._shadow.entries)


def test_trash_waits_while_a_game_runs_and_is_hidden_from_card_checks(lib, card, world, model):
    link, fs = connect(model, card, running={"kind": "game", "dir": "ms0:/PSP/GAME/Other"})
    t = card / f"PSP/GAME/Old{cardfs.TRASH_TAG}abc123"
    (t / "sub").mkdir(parents=True)
    for i in range(3):
        (t / "sub" / f"f{i}.dat").write_bytes(b"x" * 1000)
    model.verify_now()
    assert model.wait_idle(60)
    assert not any(cardfs.TRASH_TAG in r for r in model._shadow.entries)       # never mirrored
    assert model._shadow.meta.get("trash") == {f"PSP/GAME/Old{cardfs.TRASH_TAG}abc123": 3000}
    assert model._shadow.trash_bytes() == 3000 and model._trash_bytes() == 3000
    assert not model._reclaim_due() and t.exists()                              # a game runs: not now
    model.link_connected(fs, hello(), journal=None)                             # back in the launcher
    assert model.wait_idle(60)
    assert _wait_no_trash(card, model)


def test_reclaim_steps_run_back_to_back_and_close_mid_step_is_quiet(lib, card, world, model, monkeypatch, capsys):
    """Idle reclaim: one step after the other, no plan / card read in between; close() during a step is a stop
    (no error line, no 60 s backoff)."""
    from pspurp.core import shadow as shmod
    link, fs = connect(model, card, running={"kind": "game", "dir": "ms0:/PSP/GAME/Other"})
    t = card / f"PSP/GAME/Old{cardfs.TRASH_TAG}abc123"
    t.mkdir(parents=True)
    for i in range(200):
        (t / f"f{i:03}.dat").write_bytes(b"x" * 10)
    model.verify_now()
    assert model.wait_idle(60) and model._shadow.meta.get("trash")
    events, real_reclaim, real_replan = [], shmod.ShadowCard.reclaim, model._replan
    monkeypatch.setattr(shmod.ShadowCard, "reclaim", lambda self, *a, **kw: (events.append("step"),
                                                                           real_reclaim(self, *a, **kw))[1])
    model._replan = lambda *a, **kw: (events.append("plan"), real_replan(*a, **kw))[1]
    link.calls.clear()
    model.link_connected(fs, hello(), journal=None)                             # back in the launcher
    assert _wait_no_trash(card, model)
    steps = [i for i, e in enumerate(events) if e == "step"]
    assert len(steps) == 4 and "plan" not in events[steps[0]:steps[-1]], events      # 200 files: 64 x 3 + 8
    model._shadow.meta["trash"] = {f"PSP/GAME/Gone{cardfs.TRASH_TAG}x": 5}

    def dropped(self, *a, **kw):
        model.close()
        raise cardfs.CardFSError("The PSP link dropped ([Errno 9] Bad file descriptor).")
    monkeypatch.setattr(shmod.ShadowCard, "reclaim", dropped)
    capsys.readouterr()
    model._reclaim_once(model._shadow, fs)
    assert getattr(model, "_reclaim_after", 0.0) < time.time() and "freeing trashed" not in capsys.readouterr().err


@pytest.mark.parametrize("free,trashed", [(60, False), (1 << 30, True)])
def test_trash_only_when_the_sync_does_not_need_that_space(tmp_path, free, trashed):
    from pspurp.core import shadow as shmod
    card = tmp_path / "card"
    (card / "PSP/GAME/Gone/CharSet").mkdir(parents=True)
    for i in range(10):
        (card / f"PSP/GAME/Gone/CharSet/f{i}.dat").write_bytes(b"y" * 100)
    fs = cardfs.LinkCardFS(FakeLink(card))
    sh = shmod.ShadowCard(tmp_path / "shadow")
    sh.verify(fs)
    before = sh.walk()
    rec = shmod._Recorder(sh)
    for i in range(10):
        sh.path(f"PSP/GAME/Gone/CharSet/f{i}.dat").unlink()
    sh.path("PSP/GAME/Gone/CharSet").rmdir()
    sh.path("PSP/GAME/Gone").rmdir()
    src = tmp_path / "big.dat"
    src.write_bytes(b"z" * 50)

    class SF:
        pass
    sf = SF()
    sf.src, sf.size, sf.sha = src, 50, __import__("hashlib").sha256(b"z" * 50).hexdigest()
    rec.copy(sf, sh.path("PSP/GAME/New/big.dat"), None, None)
    ops = sh.diff(before, sh.walk(), rec)
    fs.free_bytes = lambda: free       # 60: the new file fits only once Gone's 1000 bytes are really free
    res = sh.replay(fs, ops)
    assert not res.failed
    assert not (card / "PSP/GAME/Gone/CharSet").exists() and (card / "PSP/GAME/New/big.dat").read_bytes() == b"z" * 50
    assert bool(_trash_dirs(card)) is trashed and bool(sh.meta.get("trash")) is trashed
    assert sh.trash_bytes() == (1000 if trashed else 0)
    if trashed:
        while not sh.reclaim(fs, max_files=4):
            pass
        assert not _trash_dirs(card) and sh.trash_bytes() == 0


def test_sync_clicked_mid_verify_waits_for_it_then_runs(lib, card, world, model, monkeypatch):
    """A Sync while the worker reads the card: it starts (never refused) and writes once that step is done."""
    import threading
    from pspurp.core import shadow as shmod
    connect(model, card)
    gate, inside, order = threading.Event(), threading.Event(), []
    real_verify, real_replay = shmod.ShadowCard.verify, shmod.ShadowCard.replay

    def verify(self, *a, **kw):
        if not inside.is_set():
            inside.set()
            gate.wait(10)
        try:
            return real_verify(self, *a, **kw)
        finally:
            order.append("verify")

    def replay(self, *a, **kw):
        order.append("replay")
        return real_replay(self, *a, **kw)
    monkeypatch.setattr(shmod.ShadowCard, "verify", verify)
    monkeypatch.setattr(shmod.ShadowCard, "replay", replay)
    alpha = next(g for g in model.on_psp if g.title == "Alpha Game")
    model.request_removal([alpha.key], keep_saves=False)
    for i in model.items():
        if i.can_toggle and not i.key.startswith("psprm:"):
            model.set_selected(i.key, False)
    model.verify_now()
    assert inside.wait(10) and model.working
    assert model.sync() is True                       # mid-verify: queued behind it, not refused
    time.sleep(0.3)
    assert "replay" not in order and model.busy
    gate.set()
    assert model.wait_idle(60)
    assert order.index("verify") < order.index("replay")
    assert not model.last_outcome.failed and not (card / "PSP/GAME/AlphaGame").exists()


def test_trashed_game_loses_its_eboot_right_away(tmp_path):
    """The XMB lists any PSP/GAME folder with an EBOOT.PBP: a removed one loses it in the same replay."""
    from pspurp.core import shadow as shmod
    card = tmp_path / "card"
    (card / "PSP/GAME/Gone/CharSet").mkdir(parents=True)
    (card / "PSP/GAME/Gone/EBOOT.PBP").write_bytes(b"e" * 64)
    (card / "PSP/GAME/Gone/CharSet/EBOOT.PBP").write_bytes(b"d" * 8)    # not the game's: freed later
    for i in range(9):
        (card / f"PSP/GAME/Gone/CharSet/f{i}.dat").write_bytes(b"y" * 10)
    fs = cardfs.LinkCardFS(FakeLink(card))
    sh = shmod.ShadowCard(tmp_path / "shadow")
    sh.verify(fs)
    before = sh.walk()
    shutil.rmtree(sh.path("PSP/GAME/Gone"))
    res = sh.replay(fs, sh.diff(before, sh.walk(), shmod._Recorder(sh)))
    assert not res.failed and not (card / "PSP/GAME/Gone/EBOOT.PBP").exists()
    (trash,) = _trash_dirs(card)
    assert (trash / "f3.dat").is_file() and trash.parent == card / "PSP/GAME/Gone" and len(list(trash.parent.iterdir())) == 1
    assert sh.trash_bytes() == sum(f.stat().st_size for f in trash.iterdir()) >= 90


class StuckLink(FakeLink):
    """The PSP won't delete files named bad.dat (read-only / damaged entry)."""

    def delete_batch(self, paths):
        bad = [p for p in paths if p.endswith("/bad.dat")]
        r = super().delete_batch([p for p in paths if p not in bad])
        r["failed"] = {**r["failed"], **{p: "0x80010013" for p in bad}}
        return r


def test_trash_folder_that_wont_go_backs_off_rotates_and_is_given_up(tmp_path, monkeypatch):
    from pspurp.core import shadow as shmod
    card = tmp_path / "card"
    for name, files in (("Stuck", ["bad.dat"] + [f"g{i}.dat" for i in range(5)]), ("Tidy", ["a.dat", "b.dat"])):
        (card / f"PSP/GAME/{name}{cardfs.TRASH_TAG}x1").mkdir(parents=True)
        for f in files:
            (card / f"PSP/GAME/{name}{cardfs.TRASH_TAG}x1" / f).write_bytes(b"q" * 100)
    stuck, fine = f"PSP/GAME/Stuck{cardfs.TRASH_TAG}x1", f"PSP/GAME/Tidy{cardfs.TRASH_TAG}x1"
    fs = cardfs.LinkCardFS(StuckLink(card))
    sh = shmod.ShadowCard(tmp_path / "shadow")
    sh.verify(fs)
    assert sh.meta["trash"] == {stuck: 600, fine: 200}
    sh.meta["trash"] = {stuck: 600, fine: 200}                     # (listing order is the file system's): oldest first
    assert not sh.reclaim(fs, max_files=4) and not sh.reclaim(fs, max_files=4)   # progress (bad.dat fails): no count
    assert not sh.meta.get("trash_fail") and len(list((card / stuck).iterdir())) == 1
    assert not sh.reclaim(fs, max_files=4)                         # only bad.dat left: freed nothing
    assert sh.meta["trash_fail"][stuck]["n"] == 1 and sh.meta["trash_fail"][stuck]["after"] > time.time() + 30
    assert sh._reclaimable() == [fine]                             # waits; the other trash goes meanwhile
    assert sh.reclaim(fs, max_files=4) is False and not (card / fine).exists()
    assert sh.meta["trash"] == {stuck: 600} and not sh.reclaimable()   # nothing to do now: the worker stays idle
    assert sh.reclaim(fs) is False                                 # (a call anyway does nothing)
    assert sh.meta["trash_fail"][stuck]["n"] == 1
    monkeypatch.setattr(shmod, "TRASH_RETRY_S", 0.0)
    sh.meta["trash_fail"][stuck]["after"] = 0
    for _ in range(shmod.TRASH_TRIES - 1):
        assert sh.reclaimable()
        sh.reclaim(fs)
    assert sh.reclaim(fs) is True and sh.trash_bytes() == 0 and not sh.reclaimable()   # given up: counted used
    assert sh.stuck_trash() == {stuck: 600} and not sh.meta["trash_fail"]
    sh.verify(fs)                                                  # a card check doesn't bring it back as trash
    assert sh.stuck_trash() == {stuck: 100} and not sh.meta.get("trash")
    note = pending._stuck_trash_note(sh)
    assert "1 removed folder (Stuck)" in note and "USB drive mode" in note
    shutil.rmtree(card / stuck)                                    # deleted over USB storage
    sh.verify(fs)
    assert not sh.stuck_trash() and pending._stuck_trash_note(sh) == ""


def test_move_to_pc_adds_then_queues_the_removal(lib, card, world, model):
    connect(model, card)
    stranger = next(g for g in model.on_psp if g.title == "Stranger")
    assert model.add_to_library(stranger.key, then_remove=True)
    assert model.wait_idle(60) and not model.card_op_error, model.card_op_error
    rec = next(r for r in lib.games() if r.title == "Stranger")
    assert lib.game_dir(rec.id).is_dir()
    row = next(i for i in model.items() if i.key == f"psprm:{stranger.key}")
    assert row.selected and "backed up to this PC" in row.detail
    for i in model.items():
        if i.can_toggle and i.key != row.key:
            model.set_selected(i.key, False)
    assert model.sync() and model.wait_idle(60)
    assert not model.last_outcome.failed, model.last_outcome.failed
    assert not (card / "PSP/GAME/Stranger").exists()


@pytest.mark.parametrize("via", ["link", "usb"])
def test_add_to_library_fetches_big_files_first(lib, card, world, model, via):
    """The game is read from the shadow card over both connections: its placeholders are fetched, never imported
    (USB storage once skipped the fetch: the library got the markers and marked the game complete)."""
    import os
    from pspurp.core.shadow import find_placeholders
    data = os.urandom(2 << 20)
    (world["sd"] / "Movie").mkdir()
    (world["sd"] / "Movie" / "Intro.dat").write_bytes(data)
    if via == "link":
        connect(model, card)
    else:
        model.usb_connected(card, "STICK")
        assert model.wait_idle()
    stranger = next(g for g in model.on_psp if g.title == "Stranger")
    assert find_placeholders(model._shadow.path(stranger.key + "/Movie/Intro.dat"))
    assert model.add_to_library(stranger.key)
    assert model.wait_idle(60) and not model.card_op_error, model.card_op_error
    rec = next(r for r in lib.games() if r.title == "Stranger")
    assert (lib.game_dir(rec.id) / "Movie" / "Intro.dat").read_bytes() == data
    assert not find_placeholders(lib.game_dir(rec.id))


def test_live_page_model_gets_on_psp_rows_and_queues_removals(lib, card, world, qapp, qtbot):
    from pspurp.ui.pending_model import PendingChangesModel
    from pspurp.ui.psp_live import LivePspModel
    s = Settings()
    s.layout = PG
    s.home_menu = None
    core = PendingChangesModel(library=lib, settings=s)
    live = LivePspModel(core, s)
    try:
        core.link_connected(cardfs.LinkCardFS(FakeLink(card)), hello())
        qtbot.waitUntil(lambda: bool(live.on_psp), timeout=10000)
        row = next(r for r in live.on_psp if r.title == "Alpha Game")
        assert row.in_library and row.state == "synced" and "stay on the PSP" in row.removal_note
        live.remove_from_psp([row.key])
        assert core.core._removals[row.key] is True                     # saves stay unless "Also delete saves"
        live.cancel_removal(row.key)
        live.remove_from_psp([row.key], delete_saves=True)
        assert core.core._removals[row.key] is False
        qtbot.waitUntil(lambda: any(c.key == f"psprm:{row.key}" for c in live.changes), timeout=5000)
        c = live.change(f"psprm:{row.key}")
        assert c.group == "removed" and c.selected
        assert next(r for r in live.on_psp if r.key == row.key).removal
        # the row's note follows the queued choice (review run51 #3: it always said "stay on the PSP")
        qtbot.waitUntil(lambda: "backed up to this PC" in next(r for r in live.on_psp if r.key == row.key).removal_note,
                        timeout=5000)
    finally:
        core.close()


def test_running_game_named_by_title_not_id(lib, card, world, model):
    a = world["a"]
    connect(model, card, running={"kind": "game", "dir": "ms0:/PSP/GAME/AlphaGame"})
    assert model.running_title() == "Alpha Game"            # the card's manifest (per-game folder name)
    from pspurp.core import pspurp as base
    model.link_hello(hello(running="game", game=base.card_id(a.id)))
    assert model.running_title() == "Alpha Game"            # the library, by card id


def test_game_copied_out_of_band_is_not_offered_again(lib, card, world, model):
    """Another process copied a new game onto the stick (USB mode) after the plan: the next plan sees its folder
    on the card (one stat) instead of copying it again."""
    b = world["b"]
    link, fs = connect(model, card)
    assert f"game:{b.id}" in keys(model, Group.NEW)
    sync.run_sync(sync.plan_sync(lib, card, PG, [b.id]))     # out of band: straight onto the card
    for i in model.items():
        if i.can_toggle and i.key != f"game:{b.id}":
            model.set_selected(i.key, False)
    link.calls.clear()
    assert model.sync() and model.wait_idle(60)               # right before running: checked, nothing copied
    assert not model.last_outcome.failed, model.last_outcome.failed
    assert f"game:{b.id}" not in keys(model, Group.NEW)
    assert not any("Beta Game" in d and "copied" in d for d in model.last_outcome.done)


def test_proposal_leaves_room_on_the_stick(lib, card, world, model):
    b = world["b"]
    connect(model, card)
    it = model.item(f"game:{b.id}")
    assert it.selected
    need = model.plan.get(b.id).space_needed
    model.link_hello(hello(card_free_mb=max(1, (need >> 20) + 10)))   # fits, but leaves less than 64 MB
    model.library_changed()
    assert model.wait_idle(60)
    it = model.item(f"game:{b.id}")
    assert not it.selected and "Left out" in it.detail and "free" in it.detail and model.totals().fits
    model.set_selected(f"game:{b.id}", True)                  # the owner can still insist
    assert model.item(f"game:{b.id}").selected


def test_card_check_over_the_link_finds_missing_files_and_runs_on_the_full_read(lib, card, world, model):
    a = world["a"]
    for f in ("Sound/Beep.wav", "Map0001.lmu"):
        (card / "PSP/GAME/AlphaGame" / f).unlink()           # lost on the card (an interrupted copy, fsck)
    connect(model, card)                                       # first connect = full card read: checked quietly
    h = model.health
    assert h.kind == "warn" and "2 game files are missing or damaged (Alpha Game)" in h.text
    assert h.needs_usb and "USB drive mode" in h.text and not h.can_repair
    # the repair is the normal Changes row
    it = model.item(f"game:{a.id}")
    assert it is not None and it.group == Group.UPDATES and it.selected
    assert model.sync() and model.wait_idle(60)
    model.check_card_health()                                  # asked: shown even when all is fine
    assert model.wait_idle(60)
    assert model.health.kind == "ok" and "no damaged or missing game files" in model.health.text


def test_card_check_quiet_when_fine_and_full_check_in_usb_mode(lib, card, world, model, monkeypatch):
    from pspurp.core import card_health as ch
    connect(model, card)
    assert model.health.kind == "" and model.health.text == ""
    model.link_disconnected()
    model.usb_connected(card, "STICK")
    model.check_card_health()
    assert model.wait_idle(60)
    # the test folder isn't FAT: the space count can't run, so no "the file system is fine"
    assert model.health.kind == "ok" and not model.health.needs_usb and "file system is fine" not in model.health.text
    assert "free space couldn't be checked" in model.health.text
    cl = 32 << 10
    alloc = lambda: ch.allocated_bytes(ch._walk_entries(card), cl)  # noqa: E731
    monkeypatch.setattr(ch, "_space_usage", lambda root: (alloc(), cl))
    model.check_card_health()
    assert model.wait_idle(60)
    assert model.health.kind == "ok" and "file system is fine" in model.health.text
    monkeypatch.setattr(ch, "_space_usage", lambda root: (alloc() + (422 << 20), cl))
    monkeypatch.setattr(ch, "can_repair", lambda root: True)
    model.check_card_health()
    assert model.wait_idle(60)
    h = model.health
    assert h.kind == "danger" and h.can_repair and "file system is fine" not in h.text
    assert "About 422 MB of the memory stick is lost (not used by any file) — Repair… gets it back." in h.text


def test_card_check_over_the_link_reports_lost_space(lib, card, world, model, monkeypatch):
    from pspurp.core import card_health as ch
    monkeypatch.setattr(ch, "measure_lost_link", lambda fs: 300 << 20)
    connect(model, card)
    h = model.health
    assert h.kind == "warn" and h.needs_usb and not h.can_repair
    assert "About 300 MB of the memory stick is lost" in h.text and "USB drive mode" in h.text


def test_moved_library_is_used_after_set_library(lib, card, world, model, tmp_path):
    """Settings → Move…: the sync worker must follow the library to its new folder (review 2026-12-06)."""
    connect(model, card)
    new = lib.move_to(tmp_path / "moved-lib")
    model.set_library(new)
    assert model.wait_idle()
    assert model.lib is new and (model._shadow is None or str(model._shadow.root).startswith(str(new.root)))
    c = import_game(game_src(tmp_path / "s" / "Echo", "Echo Game"), new)
    model.library_changed(c.id, "import")
    assert model.wait_idle()
    assert f"game:{c.id}" in keys(model, Group.NEW)


def test_selection_for_carries_the_page_ticks_to_a_fresh_plan(lib, card, world, model):
    """The Sync dialog plans the card again; it must start from the page's ticks, not its own proposal."""
    from pspurp.core import twoway
    b = world["b"]
    (card / "PSP/PSPURP").mkdir(parents=True, exist_ok=True)
    (card / pending.CARD_ID_REL).write_text("card1\n")  # (what the hello says)
    connect(model, card)
    model.set_selected(f"game:{b.id}", False)          # the owner leaves the new game for later
    fresh = twoway.plan_two_way(lib, card, PG)
    assert twoway.Selection.proposed(fresh).games[b.id]   # the dialog's own proposal would copy it
    sel = model.selection_for(fresh)
    assert not sel.game_on(fresh.get(b.id))
    assert twoway.selected_bytes(fresh, sel) == model.totals().bytes_needed
    for it in fresh.items:                               # saves too: the page's choice, or nothing
        if not it.saves_with_game and it.save_action is not None:
            page_on = any(i.key == f"save:{it.key}" and i.selected for i in model.items())
            assert (sel.save_dir(it) is not None) == page_on, it.key


def test_failed_plan_is_reported_and_the_psp_games_still_listed(lib, card, world, model, monkeypatch):
    """A plan that fails (or is still busy making card copies) must not look like an empty, in-sync PSP."""
    from pspurp.core import sync_core
    from pspurp.core.errors import PSPURPError

    def boom(*a, **k):
        raise PSPURPError("could not read the library")
    monkeypatch.setattr(sync_core, "plan", boom)
    connect(model, card)
    assert model.plan is None and "could not read" in model.plan_error
    assert not model.totals().up_to_date
    assert any(g.title for g in model.on_psp)            # the PSP's games show without a plan


def test_card_copies_are_made_before_planning_with_progress(lib, card, world, model, monkeypatch):
    from pspurp.core import sync
    seen = []

    def prep(lib_, game_ids=None, progress=None, cancel=None):
        if progress is not None:
            progress(0.5, "converting audio")
        seen.append(model.progress.message)
    monkeypatch.setattr(sync, "prepare_card_copies", prep)
    connect(model, card)
    assert model.plan is not None
    assert any("converting audio" in m for m in seen)


def _space_link(card, free_mb):
    link = FakeLink(card)
    link.statfs = lambda: (free_mb << 20, 8192 << 20, 32768)
    return link


@pytest.mark.parametrize("lost, expect", [(1000 << 20, "lost"), (0, "quiet"), (None, "drop")])
def test_free_space_drop_since_the_last_sync_is_checked_at_connect(lib, card, world, model, monkeypatch,
                                                                   lost, expect):
    """2026-12-08: the card's free space vanished (orphaned FAT chain) after a push with nothing written."""
    from pspurp.core import card_health as ch
    from pspurp.core.link_state import parse_journal
    measured = {"lost": 0}
    monkeypatch.setattr(ch, "measure_lost_link", lambda fs: measured["lost"])
    model.link_connected(cardfs.LinkCardFS(_space_link(card, 4096)), hello(), journal=None)
    assert model.wait_idle()
    assert model._shadow.meta["space_mark"]["free"] == 4096 << 20    # the full read noted the free space
    assert model.health.kind != "warn"
    model.link_disconnected()
    measured["lost"] = lost
    model.link_connected(cardfs.LinkCardFS(_space_link(card, 3000)), hello(card_free_mb=3000),
                         journal=parse_journal(journal_text()))
    assert model.wait_idle()
    h = model.health
    if expect == "lost":
        assert h.kind == "warn" and "dropped by 1096 MB" in h.text and "About 1000 MB" in h.text
    elif expect == "quiet":
        assert h.kind != "warn" and "dropped" not in (h.text or "")
    else:
        assert h.kind == "warn" and "dropped by 1096 MB" in h.text and "nothing was written" in h.text


def test_psp_writes_explain_a_drop(lib, card, world, model, monkeypatch):
    from pspurp.core import card_health as ch
    from pspurp.core.link_state import parse_journal
    monkeypatch.setattr(ch, "measure_lost_link", lambda fs: None)
    model.link_connected(cardfs.LinkCardFS(_space_link(card, 4096)), hello(), journal=None)
    assert model.wait_idle()
    model.link_disconnected()
    j = parse_journal(journal_text(jline(1, "save", path="ms0:/PSP/SAVEDATA/A/BIG.BIN", size=100 << 20)))
    model.link_connected(cardfs.LinkCardFS(_space_link(card, 4000)), hello(card_free_mb=4000, journal_head=1),
                         journal=j)
    assert model.wait_idle()
    assert "dropped" not in (model.health.text or "")


def test_usb_check_finds_bad_names_and_fix_names_renames_them(lib, card, world, model):
    # #94: a computer copied "café.wav" into a game folder as itself: the check counts it (USB drive mode),
    # name_fixes lists it, fix_names renames it to the PSP's name and the next check is clean
    from pspurp.core import names
    ad = world["ad"]
    (ad / "café.wav").write_bytes(b"c")
    (ad / "Ó fond.wav").write_bytes(b"j")                     # the PSP can't hold this one: listed, not counted
    model.usb_connected(card, "STICK")
    model.check_card_health()
    assert model.wait_idle(60)
    h = model.health
    assert h.bad_names == 1 and h.kind == "warn" and "Fix names renames them" in h.text
    fixes = model.name_fixes()
    assert sorted(f.old.rsplit("/", 1)[-1] for f in fixes) == ["café.wav", "Ó fond.wav"]
    done = model.fix_names(fixes)
    assert {f.old.rsplit("/", 1)[-1]: f.result.split(":")[0] for f in done} == {"café.wav": "renamed",
                                                                                 "Ó fond.wav": "skipped"}
    assert (ad / names.fat_name("café.wav")).read_bytes() == b"c" and not (ad / "café.wav").exists()
    assert model.wait_idle(60)
    assert model.health.bad_names == 0 and "Fix names" not in model.health.text
    model.usb_disconnected()
    assert model.name_fixes() == []
    with pytest.raises(Exception, match="USB drive"):
        model.fix_names(fixes)


@pytest.mark.parametrize("quit_first", [False, True])
def test_backup_restored_while_the_psp_is_connected(lib, card, world, model, tmp_path, quit_first):
    """Settings › Restore with the link up: the worker takes the restored library, reads the card again by itself, and
    the next sync deletes nothing on the card. ``quit_first``: the same with the PSP gone meanwhile, then back."""
    from pspurp.core import backup
    from pspurp.core.library import Library
    a = world["a"]
    link, _fs = connect(model, card)
    places = backup.Places(tmp_path / "app2", lib.root, tmp_path / "cache2")
    places.app_dir.mkdir()
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    old = model._shadow
    assert old.verified
    t = time.time() + 5
    save = card / "PSP/GAME/AlphaGame/Save01.lsd"
    save.write_bytes(b"played during the restore")          # the mirror doesn't know this one
    os.utime(save, (t, t))
    before = {p.relative_to(card) for p in card.rglob("*") if p.is_file()}
    if quit_first:
        model.link_disconnected()
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    reads = link.calls["manifest"]
    new = Library(lib.root)
    model.set_library(new)
    assert model.wait_idle()
    if quit_first:
        assert not model._shadow.verified                    # nothing to read it from yet
        link, _fs = connect(model, card)
        reads = 0
    assert model.lib is new and model._shadow is not old
    assert link.calls["manifest"] > reads and model._shadow.verified
    assert model._shadow.path("PSP/GAME/AlphaGame/Save01.lsd").read_bytes() == b"played during the restore"
    assert f"save:{a.id}" in keys(model, Group.SAVES_FROM_PSP)
    assert not keys(model, Group.REMOVED)
    assert model.sync() and model.wait_idle(60)
    assert not model.last_outcome.failed
    after = {p.relative_to(card) for p in card.rglob("*") if p.is_file()}
    assert not before - after
    assert save.read_bytes() == b"played during the restore"
    assert any(p.read_bytes() == b"played during the restore" for p in new.saves_dir(a.id).rglob("Save01.lsd"))
