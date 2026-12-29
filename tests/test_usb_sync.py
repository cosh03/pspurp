"""A big sync over the link goes to USB drive mode: switch, sync on the mounted stick, eject (back to the link)."""
from pspurp.core import cardfs, pending, sync
from pspurp.core.pending import ConnState, Group, PendingChanges
from pspurp.core.settings import Layout, Settings

from test_pending import FakeLink, hello
from test_twoway import world  # noqa: F401 - fixture

PG = Layout.PER_GAME


def _model(lib, card, events):
    (card / "PSP/PSPURP").mkdir(parents=True, exist_ok=True)
    (card / pending.CARD_ID_REL).write_text("card1\n")     # (what the hello says)
    s = Settings()
    s.layout = PG
    s.home_menu = None
    return PendingChanges(lib, s, on_change=events.append)


def test_big_link_sync_runs_in_usb_drive_mode_then_ejects(lib, card, world, monkeypatch):
    b = world["b"]
    events: list = []
    m = _model(lib, card, events)
    try:
        m.link_connected(cardfs.LinkCardFS(FakeLink(card)), hello())
        assert m.wait_idle()
        assert f"game:{b.id}" in {i.key for i in m.items() if i.group == Group.NEW}
        monkeypatch.setattr(pending, "USB_SYNC_MIN_FILES", 1)
        assert not m.usb_sync_wanted()                 # the app didn't say it can switch the PSP
        m.usb_sync_possible = lambda: True
        assert m.usb_sync_wanted()
        assert m.sync()
        assert "want-usb" in events and not m.busy
        assert not (card / "PSP/GAME/BetaGame").exists()   # nothing over the link
        m.link_disconnected()
        m.usb_connected(card, "STICK")
        assert m.wait_idle(60)
        assert m.connection.state == ConnState.USB_STORAGE
        assert not m.last_outcome.failed, m.last_outcome.failed
        assert (card / "PSP/GAME/BetaGame/RPG_RT.ldb").is_file()
        assert sync.card_status(lib, card, PG).games[b.id].state == sync.SyncState.SYNCED
        assert events.count("want-eject") == 1
    finally:
        m.close()


def test_small_sync_and_cancel_while_waiting(lib, card, world, monkeypatch):
    events: list = []
    m = _model(lib, card, events)
    try:
        m.link_connected(cardfs.LinkCardFS(FakeLink(card)), hello())
        assert m.wait_idle()
        m.usb_sync_possible = lambda: True
        monkeypatch.setattr(pending, "USB_SYNC_MIN_FILES", 10 ** 6)
        assert not m.usb_sync_wanted()                 # a few files: the link is fine
        monkeypatch.setattr(pending, "USB_SYNC_MIN_FILES", 1)
        assert m.sync() and "want-usb" in events
        m.cancel()
        assert m._usb_sync is None and m.progress.message == "Sync cancelled."
    finally:
        m.close()


def test_usb_route_is_off_by_default(lib, card, world):
    events: list = []
    m = _model(lib, card, events)
    try:
        m.link_connected(cardfs.LinkCardFS(FakeLink(card)), hello())
        assert m.wait_idle()
        m.usb_sync_possible = lambda: True
        assert pending.USB_SYNC_MIN_FILES == 0 and not m.usb_sync_wanted()
    finally:
        m.close()
