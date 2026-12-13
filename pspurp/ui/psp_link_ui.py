"""The PSP button: polls the PSP's USB link (core/psp_link.py) once a second, shows the state on the sidebar
button and drives "open storage" / eject for the PSP page. The polling (usb_mode, find_host0, start_host, the
status file, the USB-access check) runs in its own thread; the UI thread only applies the result."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Signal

from pspurp.core import psp_link as pl

from .context import AppContext
from .widgets import run_modal


FIND_EVERY_S = 10.0     # rescan /proc for usbhostfs_pc at most this often while a host0: is known
START_EVERY_S = 10.0    # start a host at most this often


class PspLinkController(QObject):
    changed = Signal(str, str, str)   # state, label, icon name
    problem = Signal(str)             # the PSP didn't answer, the link isn't reachable, …
    _polled = Signal(object)          # poll thread -> UI thread: (usb, root, status, usb_needed)

    def __init__(self, ctx: AppContext, page, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.page = ctx, page
        self.m = pl.LinkMachine()
        self.root: Optional[Path] = None
        self.cmd_line = ""
        self.cmd_root: Optional[Path] = None   # host0: the command went to (self.root is None while in storage)
        self._started_host = -1e9
        self._found_at = -1e9
        self._poll_root: Optional[Path] = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._asked_usb = False
        self._usb_denied_ticks = 0   # the prompt needs the "no access" verdict on a few ticks in a row
        self.requested = False   # the open storage now was asked for by us (the PSP returns to PSPLink after the eject)
        self._last = ("", "", "")
        page.open_storage_requested.connect(self.open_storage)
        page.eject_begun.connect(self._eject_begun)
        page.eject_done.connect(self._eject_done)
        ctx.card_changed.connect(self._card_changed)   # opened / closed: refresh the sidebar label (bound: no lambda)
        self._polled.connect(self._apply)
        self._thread = threading.Thread(target=self._poll_loop, name="pspurp-link-poll", daemon=True)
        self._thread.start()
        self.destroyed.connect(lambda *_: self._stop.set())

    def _card_changed(self, *_) -> None:
        self._emit()

    # --- polling (own thread) ---
    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._polled.emit(self.poll())
            except RuntimeError:          # the controller is gone (app exit)
                return
            except Exception as e:  # noqa: BLE001 - the poller must survive anything
                import sys
                print(f"psp link poll: {e!r}", file=sys.stderr)
            self._wake.wait(1.0)
            self._wake.clear()

    def poll(self) -> tuple:
        """One poll, off the UI thread: (usb mode, host0:, status, USB access setup needed)."""
        usb = pl.usb_mode()
        root = status = None
        needed = False
        if usb == pl.USB_LINK:
            root = self._host0()
            status = pl.read_status(root)
            if status is None and not self._asked_usb:
                from pspurp.core import link_relay
                needed = link_relay.usb_setup_needed()
        return usb, root, status, needed

    def _host0(self) -> Optional[Path]:
        """Attach to whichever usbhostfs_pc runs (any tool's), rescanning /proc only while none is known or every
        FIND_EVERY_S; start one (ours, stopped at exit) if none does, at most every START_EVERY_S."""
        now = time.monotonic()
        root = self._poll_root
        if root is None or now - self._found_at > FIND_EVERY_S or not root.is_dir():
            self._found_at = now
            root = pl.find_host0()
            if root is None and now - self._started_host > START_EVERY_S:
                self._started_host = now
                root = pl.start_host()
            self._poll_root = root
        return root

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._clear_cmd()   # quitting mid-open: no launcher started later may act on it

    def _clear_cmd(self) -> None:
        """Take our "storage open" back from the host0: it was written to (the poll only knows host0: while the
        PSP is on its link, so self.root is None once it switched to storage)."""
        if self.cmd_line:
            pl.clear_command(self.cmd_root or self.root, self.cmd_line)
        self.cmd_line, self.cmd_root = "", None

    USB_DENIED_TICKS = 3

    def _usb_setup(self, connected: bool = False, needed: Optional[bool] = None) -> None:
        """Linux, first time: the PSP's link is on the bus but this user can't open it -> offer the udev rule.
        Never while a relay talks to the PSP (``connected``: its status file answers), and only after the
        verdict held for a few ticks (a re-enumerating PSP briefly has a root-only node until udev runs)."""
        from pspurp.core import link_relay
        if self._asked_usb:
            return
        if needed is None:
            needed = link_relay.usb_setup_needed()
        if connected or self.m.state != pl.NOT_CONNECTED or not needed:
            self._usb_denied_ticks = 0
            return
        self._usb_denied_ticks += 1
        if self._usb_denied_ticks < self.USB_DENIED_TICKS:
            return
        self._asked_usb = True
        from PySide6.QtWidgets import QMessageBox
        box = QMessageBox(QMessageBox.Question, "Set up USB access", link_relay.RULE_EXPLAIN,
                          QMessageBox.Yes | QMessageBox.No, self.page)
        box.button(QMessageBox.Yes).setText("Set up")
        box.button(QMessageBox.No).setText("Not now")
        if run_modal(box) != QMessageBox.Yes:
            return
        from .jobs import run_job

        def done(res) -> None:
            ok, msg = res
            from .widgets import show_error, show_info
            if ok:
                show_info(self.page, "USB access is set up", msg)
            else:
                show_error(self.page, msg, title="USB access wasn't set up")
        # pkexec / udevadm can take a while: never on the UI thread
        self._rule_job = run_job(link_relay.install_usb_rule, on_done=done,
                                 on_fail=lambda m, _tb: done((False, m)), parent=self, with_progress=False)

    def tick(self) -> None:
        """Poll now (the result arrives on the UI thread through ``_apply``)."""
        self._wake.set()

    def _apply(self, polled: tuple) -> None:
        usb, root, status, needed = polled
        self.root = root
        if usb == pl.USB_LINK:
            self._usb_setup(connected=status is not None, needed=needed)
        snap = pl.Snapshot(usb=usb, status=status, card_mounted=self.ctx.card is not None)
        for act in self.m.update(snap):
            self._do(act)
        self._emit()

    def _do(self, act: str) -> None:
        if act == "clear_cmd":
            self._clear_cmd()
        elif act == "mount":
            self.page.mount_psp(pl.is_psp_block)
        elif act == "send_open":
            root = self.root            # found / started by the poll thread (never start a host on the UI thread)
            if root is None:
                # (developer detail for the log: no usbhostfs_pc host runs; psplink-host/devhost.sh starts one)
                self.m.state, self.m.message = pl.CONNECTED, ("PSPURP couldn't start its USB link helper. Unplug the "
                                                              "PSP, plug it in again and retry; if it keeps happening, "
                                                              "restart PSPURP.")
                return
            try:
                self.cmd_line, self.cmd_root = pl.send_storage_open(root), root
            except OSError as e:
                self.m.state, self.m.message = pl.CONNECTED, f"Couldn't send the request to the PSP: {e}"

    def _emit(self) -> None:
        s = self.m.state
        if s in (pl.CONNECTED, pl.NOT_CONNECTED):
            self.requested = False
        self.page.psp_link_ejects = self.requested
        if self.m.message:
            self.problem.emit(self.take_message())
        label = self.m.label()
        if s == pl.STORAGE and self.ctx.card is None:
            label = "Plugged in · not opened"   # USB storage is on, but the memory stick isn't mounted yet
        cur = (s, label, self.m.icon())
        if cur != self._last:
            self._last = cur
            self.page.set_link_state(s, cur[1])
            self.changed.emit(*cur)

    # --- user actions ---
    def open_storage(self) -> None:
        if self.m.state != pl.CONNECTED:
            return
        ok, why = self.m.can_open()
        if not ok:
            if why:
                self.problem.emit(why)
            return
        for act in self.m.request_open():
            self.requested = True
            self._do(act)
        self._emit()

    def _eject_begun(self) -> None:
        if self.m.state == pl.STORAGE and pl.usb_mode() == pl.USB_STORAGE:
            self.m.eject_started()
            self._emit()

    def _eject_done(self, ok: bool) -> None:
        if ok:
            self.m.eject_finished()
        if not ok:
            self.m.eject_failed()
            self._emit()

    def take_message(self) -> str:
        msg, self.m.message = self.m.message, ""
        return msg
