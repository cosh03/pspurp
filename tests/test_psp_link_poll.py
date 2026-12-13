"""PspLinkController polling off the UI thread: find_host0 cached, start_host rate-limited, apply on the UI side."""
from __future__ import annotations

import types

from pspurp.core import psp_link as pl
from pspurp.ui import psp_link_ui as ui
from pspurp.ui.psp_link_ui import PspLinkController


def ctl():
    return types.SimpleNamespace(_poll_root=None, _found_at=-1e9, _started_host=-1e9, _asked_usb=False,
                                 _host0=None)


def test_find_host0_cached_and_start_host_rate_limited(monkeypatch, tmp_path):
    t = {"now": 1000.0}
    calls = {"find": 0, "start": 0}
    root = {"p": None}
    monkeypatch.setattr(ui.time, "monotonic", lambda: t["now"])
    monkeypatch.setattr(pl, "find_host0", lambda: (calls.__setitem__("find", calls["find"] + 1), root["p"])[1])
    monkeypatch.setattr(pl, "start_host", lambda: (calls.__setitem__("start", calls["start"] + 1), None)[1])
    c = ctl()
    for _ in range(30):                     # 30 s with no host: one start per START_EVERY_S
        PspLinkController._host0(c)
        t["now"] += 1
    assert calls["start"] == 3
    root["p"] = tmp_path
    t["now"] += ui.FIND_EVERY_S + 1
    assert PspLinkController._host0(c) == tmp_path
    n = calls["find"]
    for _ in range(9):                      # known root: no /proc walk until FIND_EVERY_S passed
        t["now"] += 1
        assert PspLinkController._host0(c) == tmp_path
    assert calls["find"] == n
    t["now"] += 2
    PspLinkController._host0(c)
    assert calls["find"] == n + 1


def test_poll_returns_everything_the_ui_needs(monkeypatch, tmp_path):
    from pspurp.core import link_relay
    monkeypatch.setattr(pl, "usb_mode", lambda: pl.USB_LINK)
    monkeypatch.setattr(pl, "read_status", lambda r: None)
    monkeypatch.setattr(link_relay, "usb_setup_needed", lambda *a, **k: True)
    c = ctl()
    c._host0 = lambda: tmp_path
    assert PspLinkController.poll(c) == (pl.USB_LINK, tmp_path, None, True)
    c._asked_usb = True
    assert PspLinkController.poll(c)[3] is False
    monkeypatch.setattr(pl, "usb_mode", lambda: pl.USB_NONE)
    assert PspLinkController.poll(c) == (pl.USB_NONE, None, None, False)


def test_controller_polls_in_its_thread_and_applies_on_the_ui(qapp, qtbot, monkeypatch, tmp_path):
    import threading
    from PySide6.QtCore import QObject, Signal

    class Page(QObject):
        open_storage_requested = Signal()
        eject_begun = Signal()
        eject_done = Signal(bool)

        def set_link_state(self, *a):
            pass

    class Ctx(QObject):
        card_changed = Signal(object)
        card = None
    threads = []
    monkeypatch.setattr(pl, "usb_mode", lambda: (threads.append(threading.current_thread()), pl.USB_LINK)[1])
    monkeypatch.setattr(pl, "find_host0", lambda: tmp_path)
    monkeypatch.setattr(pl, "read_status", lambda r: None)
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "usb_setup_needed", lambda *a, **k: False)
    page, ctx = Page(), Ctx()
    c = PspLinkController(ctx, page)
    qtbot.waitUntil(lambda: c.root == tmp_path, timeout=3000)
    assert threads and all(t is not threading.main_thread() for t in threads)
    c.stop()


def test_clear_uses_the_host0_the_command_went_to(tmp_path):
    """While the PSP is in storage mode the poll has no host0: (root None): the line still goes, and a quit
    (stop) takes back one the PSP never acted on."""
    line = pl.send_storage_open(tmp_path)
    c = types.SimpleNamespace(cmd_line=line, cmd_root=tmp_path, root=None)
    PspLinkController._clear_cmd(c)
    assert not (tmp_path / "pspurp-input").exists() and c.cmd_line == "" and c.cmd_root is None
    line = pl.send_storage_open(tmp_path)
    c = types.SimpleNamespace(cmd_line=line, cmd_root=tmp_path, root=tmp_path, _stop=types.SimpleNamespace(set=lambda: None),
                              _wake=types.SimpleNamespace(set=lambda: None))
    c._clear_cmd = lambda: PspLinkController._clear_cmd(c)
    PspLinkController.stop(c)
    assert not (tmp_path / "pspurp-input").exists()


def test_open_storage_without_a_link_host_is_a_user_message():
    """"Open as USB drive" with no link helper running: what to do, no developer instructions."""
    c = types.SimpleNamespace(root=None, m=pl.LinkMachine())
    PspLinkController._do(c, "send_open")
    assert c.m.state == pl.CONNECTED
    assert "USB link helper" in c.m.message and "usbhostfs" not in c.m.message and ".sh" not in c.m.message
