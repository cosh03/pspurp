"""PSP button: link probes and the state machine (fakes only, no USB)."""
from __future__ import annotations

from pathlib import Path

from pspurp.core import psp_link as pl


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def snap(usb=pl.USB_NONE, status=None, mounted=False):
    return pl.Snapshot(usb=usb, status=status, card_mounted=mounted)


LAUNCHER = {"game": "launcher", "battery": "60", "charging": "0"}


def test_usb_mode_from_sysfs(tmp_path: Path) -> None:
    def dev(name, vid, pid):
        d = tmp_path / name
        d.mkdir()
        (d / "idVendor").write_text(vid + "\n")
        (d / "idProduct").write_text(pid + "\n")
    dev("1-1", "046d", "c52b")
    (tmp_path / "usb1").mkdir()                   # no ids: skipped
    assert pl.usb_mode(tmp_path) == pl.USB_NONE
    dev("3-2", "054c", "01c8")
    assert pl.usb_mode(tmp_path) == pl.USB_STORAGE
    dev("3-3", "054c", "01c9")
    assert pl.usb_mode(tmp_path) == pl.USB_LINK
    assert pl.usb_mode(tmp_path / "missing") == pl.USB_NONE


def test_host0_from_cmdline() -> None:
    assert pl.host0_from_cmdline(["usbhostfs_pc", "-c", "/a/run"], "/x") == Path("/a/run")
    assert pl.host0_from_cmdline(["./usbhostfs_pc", "-b", "4", "run", "/g"], "/h") == Path("/h/run")
    assert pl.host0_from_cmdline(["usbhostfs_pc"], "/h") == Path("/h")


def test_find_host0_reads_proc(tmp_path: Path) -> None:
    root = tmp_path / "run"
    root.mkdir()
    p = tmp_path / "proc" / "4242"
    p.mkdir(parents=True)
    (p / "cmdline").write_bytes(b"/opt/usbhostfs_pc\0-c\0" + str(root).encode() + b"\0")
    (p / "cwd").symlink_to(tmp_path)
    other = tmp_path / "proc" / "17"
    other.mkdir()
    (other / "cmdline").write_bytes(b"bash\0")
    assert pl.find_host0(tmp_path / "proc") == root


def test_status_and_command_files(tmp_path: Path) -> None:
    (tmp_path / "pspurp-status").write_text("game=launcher remote=0 owner=0 writer=launcher battery=87 charging=1\n")
    st = pl.read_status(tmp_path)
    assert st["game"] == "launcher" and st["battery"] == "87" and st["charging"] == "1"
    assert pl.read_status(None) is None
    line = pl.send_storage_open(tmp_path)
    assert line.endswith(" storage open\n") and line.split()[0].isdigit()
    assert (tmp_path / "pspurp-input").read_text() == line
    # another tool replaced it: left alone
    (tmp_path / "pspurp-input").write_text("5 press 4000 -1 -1 120\n")
    pl.clear_command(tmp_path, line)
    assert (tmp_path / "pspurp-input").exists()
    (tmp_path / "pspurp-input").write_text(line)
    pl.clear_command(tmp_path, line)
    assert not (tmp_path / "pspurp-input").exists()


def test_is_psp_block(tmp_path: Path) -> None:
    usb = tmp_path / "devices" / "usb3" / "3-2"
    blk = usb / "3-2:1.0" / "host0" / "block" / "sda" / "sda1"
    blk.mkdir(parents=True)
    (usb / "idVendor").write_text("054c\n")
    cls = tmp_path / "class"
    cls.mkdir()
    (cls / "sda1").symlink_to(blk)
    assert pl.is_psp_block("/dev/sda1", cls)
    (usb / "idVendor").write_text("0bda\n")
    assert not pl.is_psp_block("/dev/sda1", cls)


def test_states_follow_the_bus() -> None:
    m = pl.LinkMachine(clock=Clock())
    m.update(snap())
    assert m.state == pl.NOT_CONNECTED and m.label() == "Not connected" and m.icon() == "psp"
    m.update(snap(pl.USB_LINK, LAUNCHER))
    assert m.state == pl.CONNECTED and m.label() == "Connected · 60%"
    m.update(snap(pl.USB_LINK, {"game": "launcher", "battery": "-"}))
    assert m.label() == "Connected"
    # non-dev user: the launcher's auto-connect mounted the stick
    m.update(snap(pl.USB_STORAGE, None, mounted=True))
    assert m.state == pl.STORAGE and m.label() == "Storage open" and m.icon() == "psp"
    # card reader
    m.update(snap(pl.USB_NONE, None, mounted=True))
    assert m.state == pl.STORAGE


def test_open_eject_round_trip() -> None:
    c = Clock()
    m = pl.LinkMachine(clock=c)
    m.update(snap(pl.USB_LINK, LAUNCHER))
    assert m.request_open() == ["send_open"]
    assert m.state == pl.OPENING and m.label() == "Opening…"
    assert m.request_open() == []                       # no second command
    c.t += 1
    assert m.update(snap(pl.USB_LINK, LAUNCHER)) == []   # PSP still switching
    c.t += 2
    assert m.update(snap(pl.USB_STORAGE)) == ["mount"]
    assert m.update(snap(pl.USB_STORAGE)) == []          # not again at once
    c.t += 3
    assert m.update(snap(pl.USB_STORAGE)) == ["mount"]   # the drive can show up after the USB device
    assert m.state == pl.OPENING
    assert m.update(snap(pl.USB_STORAGE, mounted=True)) == ["clear_cmd"]
    assert m.state == pl.STORAGE
    m.eject_started()
    assert m.label() == "Ejecting…"
    c.t += 1
    m.update(snap(pl.USB_STORAGE))       # unmounted, PSP leaving
    m.update(snap(pl.USB_NONE))
    assert m.state == pl.EJECTING
    m.update(snap(pl.USB_LINK, LAUNCHER))
    assert m.state == pl.CONNECTED


def test_open_refused_in_a_game_and_timeout() -> None:
    c = Clock()
    m = pl.LinkMachine(clock=c)
    m.update(snap(pl.USB_LINK, {"game": "abc123", "writer": "love"}))
    assert m.request_open() == [] and "in a game" in m.message
    m.message = ""
    m.update(snap(pl.USB_LINK, LAUNCHER))
    m.request_open()
    c.t += pl.OPEN_TIMEOUT + 1
    assert m.update(snap(pl.USB_LINK, LAUNCHER)) == ["clear_cmd"]
    assert m.state == pl.CONNECTED and "didn't switch" in m.message
    # not connected: nothing to open
    m2 = pl.LinkMachine(clock=c)
    assert m2.request_open() == []


def test_eject_failure_and_eject_timeout() -> None:
    c = Clock()
    m = pl.LinkMachine(clock=c)
    m.update(snap(pl.USB_STORAGE, mounted=True))
    m.eject_started()
    m.eject_failed()
    assert m.state == pl.STORAGE
    m.eject_started()
    c.t += pl.EJECT_TIMEOUT + 1
    m.update(snap(pl.USB_STORAGE, mounted=True))   # a slow flush: still ejecting
    assert m.state == pl.EJECTING
    m.eject_finished()
    c.t += pl.EJECT_TIMEOUT + 1
    m.update(snap(pl.USB_NONE))
    assert m.state == pl.NOT_CONNECTED


def test_compile_input_script():
    from pspurp.core.psp_link import compile_input, input_duration_ms
    t = compile_input("cross*20@1s, start; wait 2s, analog 255 128 500ms, hold r, cross:300, release, home, 1.5s, cross+r*3")
    assert t == ["p4000/100/20/1000", "p8/100/1/0", "w2000", "a255/128/500", "h200", "p4000/300/1/0", "r",
                 "p10000/100/1/0", "w1500", "p4200/100/3/200"]
    assert input_duration_ms(["p4000/100/20/1000", "w500"]) == 20500


def test_compile_input_rejects_unknown():
    import pytest
    from pspurp.core.psp_link import compile_input
    with pytest.raises(ValueError):
        compile_input("crass")


def _relay_proc(proc: Path, pid: int, argv: list, cwd: Path) -> None:
    p = proc / str(pid)
    p.mkdir(parents=True)
    (p / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (p / "cwd").symlink_to(cwd)


def test_host0_from_cmdline_skips_wifi_relay_options() -> None:
    argv = ["usbhostfs_pc-wifi", "-c", "-W", "10150", "-A", "10.42.0.1/24", "-K", "/k", "-b", "10100", "/h/run-slim"]
    assert pl.host0_from_cmdline(argv, "/x") == Path("/h/run-slim")


def test_relays_usb_first_wifi_only_by_card(tmp_path: Path) -> None:
    """The window / plain CLI keep the USB relay (as before); a WiFi PSP is picked by its card id (hello)."""
    proc, usb, slim = tmp_path / "proc", tmp_path / "run", tmp_path / "run-slim"
    usb.mkdir(); slim.mkdir()
    _relay_proc(proc, 50, [str(tmp_path / "usbhostfs_pc-wifi"), "-c", "-W", "10150", "-A", "10.42.0.1/24", "-K",
                           str(tmp_path / "k"), "-b", "10100", str(slim)], tmp_path)
    _relay_proc(proc, 90, [str(tmp_path / "usbhostfs_pc"), "-c", str(usb)], tmp_path)
    _relay_proc(proc, 91, ["bash", "usbhostfs_pc"], tmp_path)
    rs = pl.find_relays(proc)
    assert [(r.host0, r.base, r.wifi, r.tunnel_port) for r in rs] == [(usb, 10000, False, 10008), (slim, 10100, True, 10108)]
    assert pl.find_host0(proc) == usb
    (slim / "pspurp-hello").write_text("pspurp-hello=1\ncard_id=6b0be8a237854ffc\nlink_via=wifi\n")
    (usb / "pspurp-hello").write_text("pspurp-hello=1\ncard_id=aaaa\n")
    assert pl.find_relay("6b0be8a237854ffc", proc).host0 == slim
    assert pl.find_relay("aaaa", proc).host0 == usb
    assert pl.find_relay("nope", proc) is None


def test_card_on_two_relays_picks_the_fresh_hello(tmp_path: Path) -> None:
    """A stale hello naming the card (the PSP left that relay) loses to the relay that heard from it last."""
    import os
    proc, usb, slim = tmp_path / "proc", tmp_path / "run", tmp_path / "run-slim"
    usb.mkdir(); slim.mkdir()
    _relay_proc(proc, 50, [str(tmp_path / "usbhostfs_pc"), "-c", str(usb)], tmp_path)
    _relay_proc(proc, 60, [str(tmp_path / "usbhostfs_pc-wifi"), "-W", "10150", "-b", "10100", str(slim)], tmp_path)
    hello = "pspurp-hello=1\ncard_id=6b0be8a237854ffc\n"
    (usb / "pspurp-hello").write_text(hello)
    (slim / "pspurp-hello").write_text(hello)
    os.utime(usb / "pspurp-hello", (1000, 1000))
    os.utime(slim / "pspurp-hello", (2000, 2000))
    assert pl.find_relay("6b0be8a237854ffc", proc).host0 == slim
    (usb / "pspurp-status").write_text("game=- battery=80\n")   # back on the cable: USB status is newest
    os.utime(usb / "pspurp-status", (3000, 3000))
    assert pl.find_relay("6b0be8a237854ffc", proc).host0 == usb
    os.utime(slim / "pspurp-hello", (3000, 3000))                # tie: USB-first order
    assert pl.find_relay("6b0be8a237854ffc", proc).host0 == usb


def test_wifi_relay_alone_is_not_picked_without_a_card(tmp_path: Path) -> None:
    proc, slim = tmp_path / "proc", tmp_path / "run-slim"
    slim.mkdir()
    _relay_proc(proc, 7, ["usbhostfs_pc-wifi", "-W", "10150", "-b", "10100", str(slim)], tmp_path)
    assert pl.find_host0(proc) is None
    assert pl.find_relay(proc=proc) is None


def test_open_acted_on_but_never_mounted_clears_the_command() -> None:
    """The PSP switched (so it read the line) but the stick was never opened here: the line goes anyway, a
    launcher started later must not act on it again."""
    c = Clock()
    m = pl.LinkMachine(clock=c)
    m.update(snap(pl.USB_LINK, LAUNCHER))
    m.request_open()
    c.t += 1
    m.update(snap(pl.USB_STORAGE))
    c.t += pl.OPEN_TIMEOUT + 21
    assert "clear_cmd" in m.update(snap(pl.USB_STORAGE))
    assert m.state == pl.STORAGE


def test_psp_leaving_storage_without_our_eject_is_reported() -> None:
    c = Clock()
    m = pl.LinkMachine(clock=c)
    m.update(snap(pl.USB_STORAGE, mounted=True))
    assert m.state == pl.STORAGE and not m.message
    m.update(snap(pl.USB_LINK, LAUNCHER, mounted=True))   # Circle / a bus reset: back on its link, still "mounted"
    assert m.message == pl.LEFT_MID_SESSION
    # our own eject: no warning
    m2 = pl.LinkMachine(clock=c)
    m2.update(snap(pl.USB_STORAGE, mounted=True))
    m2.eject_started()
    m2.update(snap(pl.USB_STORAGE))
    m2.update(snap(pl.USB_LINK, LAUNCHER))
    assert not m2.message
    # a card reader (not the PSP's storage) unplugged: not ours to report
    m3 = pl.LinkMachine(clock=c)
    m3.update(snap(pl.USB_NONE, mounted=True))
    m3.update(snap(pl.USB_NONE))
    assert not m3.message
    # storage on the bus but never opened here: nothing was written
    m4 = pl.LinkMachine(clock=c)
    m4.update(snap(pl.USB_STORAGE))
    m4.update(snap(pl.USB_LINK, LAUNCHER))
    assert not m4.message
