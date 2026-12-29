"""ui/device_live.LiveDeviceModel against a fake pending core: info from device.json + hello, transport, WiFi
allowed, the space breakdown from the shadow entries + ISO/, #81 removal, remote actions gated by the hello."""
import json
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal  # noqa: E402

from pspurp.core.cardfs import BatchResult, FileInfo  # noqa: E402
from pspurp.core.link_log import LinkLog  # noqa: E402
from pspurp.core.link_state import Hello  # noqa: E402
from pspurp.core.pending import Connection, ConnState  # noqa: E402
from pspurp.ui.device_live import LiveDeviceModel, hello_transport  # noqa: E402
from pspurp.ui.device_model import T_NONE, T_USB_DRIVE, T_USB_LINK, T_WIFI_LINK, U_GAMES, U_OTHER  # noqa: E402
from pspurp.ui.psp_model import LINK, NOT_CONNECTED, USB, FakePspModel, PspStatus  # noqa: E402

MB = 1024 * 1024
CID = "6b0be8a237854ffc"


class FakeFS:
    def __init__(self):
        self.deleted, self.rmdirs_ = [], []

    def manifest(self, prefix="PSP"):
        return {"ISO/Persona.iso": FileInfo(1200 * MB, 1.6e9)} if prefix == "ISO" else {}

    def delete_batch(self, rels):
        rels = list(rels)
        self.deleted += rels
        return BatchResult(done=rels)

    def rmdirs(self, rels):
        self.rmdirs_ += list(rels)


class FakeCore:
    def __init__(self, root):
        self.fs, self.root = FakeFS(), root
        self.entries = {"PSP/GAME/PSPURP/games/yume/data.pak": [40 * MB, 1.7e9, "", True],
                        "PSP/GAME/PSPURP/games/yume/saves/a.lsd": [MB, 1.7e9, "", True],
                        "PSP/GAME/CWCHEAT/EBOOT.PBP": [3 * MB, 1.7e9, "", True],
                        "SEPLUGINS/PLUGINS.TXT": [50, 1.7e9, "", True]}
        self.connected = True

    def live_card(self):
        return (self.fs if self.connected else None), CID, self.root

    def card_entries(self):
        return dict(self.entries)


class FakePending(QObject):
    connectionChanged = Signal()
    syncFinished = Signal(object)

    def __init__(self, root, hello):
        super().__init__()
        self.core = FakeCore(root)
        self.conn = Connection(ConnState.LINK, "PSPURP", 1.0, hello)
        self.verified = 0

    def connection(self):
        return self.conn

    def verify_now(self):
        self.verified += 1


class Psp(FakePspModel):
    def __init__(self, conn=LINK):
        super().__init__(PspStatus(connection=conn, ever_connected=True, free_bytes=800 * MB,
                                   total_bytes=3800 * MB), [], auto_timer=False)
        self.actions = {"connect_usb": lambda: None, "disconnect": lambda: None, "disconnect_link": lambda: None}


@pytest.fixture
def live(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    root = tmp_path / "card"
    d = root / "PSP" / "GAME" / "PSPURP"
    d.mkdir(parents=True)
    (d / "device.json").write_text(json.dumps({"version": 1, "model": {"code": 4, "name": "PSP-2000"},
                                               "firmware": {"version": "6.61"},
                                               "cfw": {"name": "ARK-4", "permanent": True, "how": "cIPL"}}))

    def make(hello=None, conn=LINK):
        hello = hello if hello is not None else Hello(card_id=CID, launcher_version="b9f55aa", link_version="fbc5")
        pend = FakePending(root, hello)
        psp = Psp(conn)
        return LiveDeviceModel(psp, pend, link_log=LinkLog(tmp_path / "log")), pend, psp
    return make


def test_info_transport_and_usage(live, qtbot):
    dev, pend, psp = live()
    assert dev.info.model.startswith("PSP-2000") and dev.info.firmware == "6.61" and dev.info.cfw == "ARK-4"
    assert dev.info.cfw_permanent is True and dev.info.card_id == CID and dev.info.launcher_version == "b9f55aa"
    assert dev.link.transport == T_USB_LINK and dev.link.since > 0
    dev.refresh_usage()
    by = {u.kind: u.bytes for u in dev.usage}
    assert by[U_GAMES] == 40 * MB and by[U_OTHER] == 3 * MB + 50
    qtbot.waitUntil(lambda: any(o.path == "ISO/Persona.iso" for o in dev.other), timeout=3000)   # ISO/ via the link
    assert {o.path for o in dev.other if o.protected} == {"SEPLUGINS"}


def test_wifi_transport_from_hello_and_remote_actions_gated(live):
    h = Hello(card_id=CID, raw={"transport": "wifi", "remote": "screenshot,launch", "ip": "192.168.12.40"})
    assert hello_transport(h) == T_WIFI_LINK and hello_transport(Hello()) == T_USB_LINK
    # what the launcher really writes (pspurp-hello over the WiFi link)
    assert hello_transport(Hello(raw={"link_via": "wifi"})) == T_WIFI_LINK
    assert hello_transport(Hello(raw={"link_via": "usb"})) == T_USB_LINK
    dev, pend, psp = live(h)
    assert dev.link.transport == T_WIFI_LINK and dev.link.address == "192.168.12.40"
    # the core can't send remote commands yet: none offered, whatever the hello lists
    assert not any(dev.can(a) for a in ("launch", "quit", "screenshot", "restart"))
    sent = []
    pend.core.remote = lambda action, arg="": sent.append((action, arg))
    assert dev.can("screenshot") and dev.can("launch") and not dev.can("restart") and not dev.can("quit")
    dev.act("launch", "Yume Nikki")
    assert sent == [("launch", "Yume Nikki")]
    assert dev.can("disconnect") and not dev.can("usb_drive")      # USB drive needs the cable
    dev2, _p, _s = live()
    assert not any(dev2.can(a) for a in ("launch", "quit", "screenshot", "restart"))   # launcher doesn't offer them
    assert dev2.can("usb_drive") and not dev2.can("mod")


def test_usb_drive_and_disconnected(live):
    dev, pend, psp = live(conn=USB)
    assert dev.link.transport == T_USB_DRIVE and dev.can("eject") and not dev.can("disconnect")
    psp.set_status(connection=NOT_CONNECTED)
    assert dev.link.transport == T_NONE and dev.log[-1].text == "Disconnected"


def test_remove_other_deletes_files_then_folders_and_reverifies(live, qtbot):
    dev, pend, psp = live()
    dev.refresh_usage()
    assert dev.can("remove_other")
    dev.remove_other(["PSP/GAME/CWCHEAT", "SEPLUGINS"])
    qtbot.waitUntil(lambda: pend.verified == 1, timeout=3000)
    assert pend.core.fs.deleted == ["PSP/GAME/CWCHEAT/EBOOT.PBP"]          # protected plugins untouched
    assert pend.core.fs.rmdirs_ == ["PSP/GAME/CWCHEAT"]
    assert "Removed 2 item" in dev.log[-1].text or "Removed" in dev.log[-1].text


def test_wifi_switch_without_connection_waits_for_next_sync(live):
    dev, pend, psp = live()
    pend.core.connected = False
    dev.set_wifi(True)
    assert "next sync" in dev.log[-1].text and dev.link.wifi_pending


def test_copy_other_pulls_the_item_files(live, qtbot, tmp_path):
    dev, pend, psp = live()
    got = []
    pend.core.fs.pull = lambda rels, dest: (got.append((list(rels), dest)), BatchResult(done=list(rels)))[1]
    dev.refresh_usage()
    dev.copy_other(["PSP/GAME/CWCHEAT"], str(tmp_path / "keep"))
    qtbot.waitUntil(lambda: bool(got) and "Copied 1 of 1" in dev.log[-1].text, timeout=3000)
    assert got[0][0] == ["PSP/GAME/CWCHEAT/EBOOT.PBP"] and got[0][1] == tmp_path / "keep"


def test_log_persists_per_card_and_records_sync_outcomes(live):
    from pspurp.ui.psp_model import make_summary
    dev, pend, psp = live()
    assert dev.log[-1].text == "Connected over the USB link"
    psp.summary = make_summary(["Yume Nikki"], [("Ib", "card full")], [("PSP/GAME/PSPURP/games/ib/a.lmu", "EIO")])
    psp.summary_changed.emit()
    psp.summary_changed.emit()                       # the same summary again: logged once
    texts = [e.text for e in dev.log]
    assert "Ib: card full" in texts and "Couldn't copy a.lmu: EIO" in texts
    assert sum(1 for t in texts if t == "Ib: card full") == 1
    dev2, _p, _s = live()                            # a restart: the card's history comes back
    assert [e.text for e in dev2.log][:len(texts)] == texts


def test_outside_shadow_lists_every_top_folder_and_loose_file(tmp_path):
    """#81: the Slim's 1 GB of VIDEO/ and MUSIC/ (top of the card, outside PSP/) were never shown: the root is
    listed once, then each top folder other than PSP/ and SEPLUGINS/, plus loose files there."""
    from pspurp.core.cardfs import MountedCardFS
    from pspurp.core.card_usage import classify
    from pspurp.core.card_usage import outside_shadow
    root = tmp_path / "stick"
    for rel, n in {"VIDEO/clip.mp4": 3000, "MUSIC/a/song.mp3": 2000, "ISO/LCS.iso": 5000,
                   "FOUND.000/FILE0000.CHK": 700, "atpro.log": 90, "PSP/GAME/X/EBOOT.PBP": 10,
                   "SEPLUGINS/GAME.TXT": 5}.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * n)
    fs = MountedCardFS(root)
    top = fs.manifest("", recursive=False)
    assert top["VIDEO"].is_dir and "VIDEO/clip.mp4" not in top          # recursive=False: one level only
    got = outside_shadow(fs)
    assert set(got) == {"VIDEO/clip.mp4", "MUSIC/a/song.mp3", "ISO/LCS.iso", "FOUND.000/FILE0000.CHK", "atpro.log"}
    by = {i.path: i for i in classify(got).items}
    assert by["VIDEO"].size_bytes == 3000 and by["MUSIC"].size_bytes == 2000 and by["ISO/LCS.iso"].kind == "iso"
    assert "card check" in by["FOUND.000"].label and by["atpro.log"].size_bytes == 90
    assert not any(i.protected for i in by.values())


def test_outside_shadow_without_a_root_listing_reads_the_psp_folders():
    from pspurp.core.card_usage import OUTSIDE_TOPS, outside_shadow
    asked = []

    class OldFS:                       # a CardFS whose manifest has no recursive flag
        def manifest(self, prefix="PSP"):
            asked.append(prefix)
            return {f"{prefix}/f": FileInfo(1, 0)} if prefix == "VIDEO" else {}
    assert outside_shadow(OldFS()) == {"VIDEO/f": FileInfo(1, 0)}
    assert asked == list(OUTSIDE_TOPS)


def test_usage_counts_video_and_music_outside_psp(live, qtbot):
    dev, pend, psp = live()

    def manifest(prefix="PSP", recursive=True):
        if prefix == "":
            return {"VIDEO": FileInfo(0, 0, True), "PSP": FileInfo(0, 0, True), "MUSIC": FileInfo(0, 0, True)}
        return {"VIDEO": {"VIDEO/a.mp4": FileInfo(661 * MB, 1.6e9)},
                "MUSIC": {"MUSIC/b.mp3": FileInfo(346 * MB, 1.6e9)}}.get(prefix, {})
    pend.core.fs.manifest = manifest
    dev.refresh_usage()
    qtbot.waitUntil(lambda: any(o.path == "VIDEO" for o in dev.other), timeout=3000)
    by = {o.path: o for o in dev.other}
    assert by["VIDEO"].size_bytes == 661 * MB and by["MUSIC"].size_bytes == 346 * MB
    assert by["VIDEO"].kind == "media" and not by["VIDEO"].protected


def test_link_lists_the_card_root_as_ms0_dot():
    """The link refuses "ms0:/" (too short for its path check); "ms0:/." lists the root [PSP 2026-12-12]."""
    from pspurp.core.cardfs import LinkCardFS
    from pspurp.core.card_usage import outside_shadow
    asked = []

    class T:
        def manifest(self, path, recursive=True):
            asked.append((path, recursive))
            if path == "ms0:/.":
                return {"ms0:/./VIDEO": {"size": 0, "dir": True}, "ms0:/./PSP": {"size": 0, "dir": True},
                        "ms0:/./atpro.log": {"size": 9}}
            return {"ms0:/VIDEO/a.mp4": {"size": 7}} if path == "ms0:/VIDEO" else {}
    got = outside_shadow(LinkCardFS(T()))
    assert asked == [("ms0:/.", False), ("ms0:/VIDEO", True)]
    assert {k: v.size for k, v in got.items()} == {"atpro.log": 9, "VIDEO/a.mp4": 7}


def test_remove_other_waits_for_a_running_copy(live, qtbot, tmp_path):
    """"Copy to PC first…" then Remove: nothing is deleted while the copy still reads the files."""
    import threading
    dev, pend, psp = live()
    release = threading.Event()
    pend.core.fs.pull = lambda rels, dest: (release.wait(5), BatchResult(done=list(rels)))[1]
    dev.refresh_usage()
    dev.copy_other(["PSP/GAME/CWCHEAT"], str(tmp_path / "keep"))
    assert not dev.can("remove_other")
    dev.remove_other(["PSP/GAME/CWCHEAT"])
    assert pend.core.fs.deleted == []
    release.set()
    qtbot.waitUntil(lambda: dev.can("remove_other"), timeout=3000)
    assert dev.log[-1].text.startswith("Copied 1 of 1 file to")


def test_card_reader_is_not_the_usb_drive(live):
    """A stick in a card reader (or a folder picked by hand) shows as "Card reader": Eject, no "Back to link"."""
    from pspurp.ui.device_model import T_READER
    dev, pend, psp = live(conn=USB)
    assert dev.link.transport == T_USB_DRIVE and dev.log[-1].text == "Opened as USB drive"
    assert dev.can("back_to_link")
    dev.reader_check = lambda: True
    psp.set_status(connection=NOT_CONNECTED)
    psp.set_status(connection=USB)
    assert dev.link.transport == T_READER and dev.log[-1].text == "Card reader opened"
    assert dev.can("eject") and not dev.can("back_to_link")
    dev.reader_check = lambda: 1 / 0                 # a broken probe reads as the PSP's own USB drive
    assert dev.transport() == T_USB_DRIVE


def test_set_model_leaves_a_file_it_cant_read(live, monkeypatch):
    from pspurp.core import psp_device
    from pspurp.core.cardfs import CardFSError
    dev, _pend, _psp = live()
    pushed = []

    class Fs:
        def read_bytes(self, rel):
            raise CardFSError("memory stick I/O error")

        def push_batch(self, items):
            pushed.extend(items)
    monkeypatch.setattr(dev, "_card", lambda: (Fs(), CID, None))
    dev.set_model(psp_device.model_by_key("3000"))
    assert not pushed and dev.log[-1].level == "error"


def test_set_model_writes_the_stick_and_the_shadow(live, tmp_path):
    """"Set model…" (the PSP didn't report its model): PSP/PSPURP.JSON on the stick through the connection, other
    keys kept, the shadow's copy too; the page's info reads it back; the PSP's own report still wins."""
    import json as _json
    from pspurp.core import psp_device
    dev, pend, psp = live()
    fs, root = pend.core.fs, pend.core.root
    pushed = {}
    fs.read_bytes = lambda rel: _json.dumps({"keep": 1}).encode() if rel == "PSP/PSPURP.JSON" else b""
    fs.push_batch = lambda items: (pushed.update({i.rel: i.src for i in items}), BatchResult(done=list(pushed)))[1]
    assert dev.can("set_model")
    (root / "PSP" / "GAME" / "PSPURP" / "device.json").unlink()      # no report: the model is unknown
    dev.refresh()
    assert dev.info.model == ""
    dev.set_model(psp_device.model_by_key("3000"), " 6.61 ")
    data = _json.loads(pushed["PSP/PSPURP.JSON"])
    assert data == {"keep": 1, "psp": {"model": "3000", "firmware": "6.61"}}
    assert _json.loads((root / "PSP" / "PSPURP.JSON").read_text())["psp"]["model"] == "3000"
    assert dev.info.model == psp_device.model_by_key("3000").name and dev.info.firmware == "6.61"
    assert dev.info.ram_mb == psp_device.model_by_key("3000").ram_mb
    assert "Model set" in dev.log[-1].text
    fs.push_batch = lambda items: BatchResult(failed={items[0].rel: "no room"})
    dev.set_model(psp_device.model_by_key("1000"))
    assert dev.log[-1].level == "error" and dev.info.model == psp_device.model_by_key("3000").name
    pend.core.connected = False
    assert not dev.can("set_model")


def test_reported_model_wins_over_the_picked_one(live):
    from pspurp.core import psp_device
    dev, pend, psp = live()
    psp_device.write_card_model(pend.core.root, psp_device.model_by_key("go"), "6.20")
    dev.refresh()
    assert dev.info.model.startswith("PSP-2000") and dev.info.firmware == "6.61"


def test_drive_hooks_reach_the_card_watcher(live):
    dev, pend, psp = live()
    assert dev.unmounted() == [] and not dev.drive_busy()
    opened = []
    dev.drive_hooks = (lambda: ["d"], lambda: True, opened.append)
    dev.open_drive("/dev/sdc1")
    assert dev.unmounted() == ["d"] and dev.drive_busy() and opened == ["/dev/sdc1"]
