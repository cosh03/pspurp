"""Live pending-changes model over a fake pspurp-link (and USB storage): instant plan, journal, running game."""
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

    def manifest(self, path):
        self._n("manifest")
        return {cardfs.ms0(r): {"size": fi.size, "mtime": fi.mtime, "dir": fi.is_dir}
                for r, fi in self.fs.manifest(cardfs.card_rel(path)).items()}

    def pull(self, paths, dest_dir):
        self._n("pull")
        r = self.fs.pull([cardfs.card_rel(p) for p in paths], dest_dir)
        return {"done": r.done, "failed": r.failed}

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


def hello(**kw):
    d = {"v": 1, "card_id": "card1", "battery": 80, "free": 4 << 30, "total": 8 << 30, "journal_seq": 0}
    d.update(kw)
    return parse_hello(d)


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
    h = parse_hello('{"card_id": "x", "battery": "55", "free": 10, "running": {"kind": "game", '
                    '"eboot": "ms0:/PSP/GAME/PSPURP/players/easyrpg/EBOOT.PBP", "dir": "ms0:/PSP/GAME/PSPURP/games/a"}}')
    assert h.battery == 55 and h.free_bytes == 10
    assert h.running.protected == ("PSP/GAME/PSPURP/games/a", "PSP/GAME/PSPURP/players/easyrpg")
    j = parse_journal('{"seq": 2, "op": "delete", "path": "ms0:/PSP/x"}\nnot json\n'
                      '{"seq": 1, "op": "write", "path": "ms0:/PSP/y", "size": 3}\n{"seq": 3, "op": "bogus"}')
    assert [(e.seq, e.op, e.path) for e in j] == [(1, "write", "PSP/y"), (2, "delete", "PSP/x")]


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
    j = parse_journal([{"seq": 1, "op": "write", "path": "ms0:/PSP/GAME/AlphaGame/Save01.lsd", "size": 12}])
    t0 = time.monotonic()
    model.link_connected(fs, hello(journal_seq=1), journal=j)
    assert model.wait_idle()
    assert time.monotonic() - t0 < 1.0 and model.plan_seconds < 1.0
    assert link.calls.get("manifest", 0) == 0                        # no full card read
    it = model.item(f"save:{a.id}")
    assert it is not None and it.group == Group.SAVES_FROM_PSP and it.selected
    assert model._shadow.path("PSP/GAME/AlphaGame/Save01.lsd").read_bytes() == b"alpha-newest"


def test_journal_gap_reads_the_whole_card(lib, card, world, model):
    link, fs = connect(model, card)
    model._shadow.set_journal_seq(5, "card1")
    model.link_disconnected()
    link.calls.clear()
    model.link_connected(fs, hello(journal_seq=9), journal=parse_journal([{"seq": 9, "op": "mkdir", "path": "PSP/Z"}]))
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
    model.link_hello(hello(running={"kind": "launcher"}))              # the game quit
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
