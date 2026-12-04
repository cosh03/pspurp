"""The PSP button: polls the PSP's USB link (core/psp_link.py) once a second, shows the state on the sidebar
button and drives "open storage" / eject for the PSP page."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal

from pspurp.core import psp_link as pl

from .context import AppContext


class PspLinkController(QObject):
    changed = Signal(str, str, str)   # state, label, icon name
    problem = Signal(str)             # the PSP didn't answer, the link isn't reachable, …

    def __init__(self, ctx: AppContext, page, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.page = ctx, page
        self.m = pl.LinkMachine()
        self.root: Optional[Path] = None
        self.cmd_line = ""
        self._started_host = -1e9
        self._asked_usb = False
        self._usb_denied_ticks = 0   # the prompt needs the "no access" verdict on a few ticks in a row
        self.requested = False   # the open storage now was asked for by us (the PSP returns to PSPLink after the eject)
        self._last = ("", "", "")
        page.open_storage_requested.connect(self.open_storage)
        page.eject_begun.connect(self._eject_begun)
        page.eject_done.connect(self._eject_done)
        ctx.card_changed.connect(lambda _c: self._emit())   # opened / closed: refresh the sidebar label
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        QTimer.singleShot(0, self.tick)

    # --- polling ---
    def _host0(self) -> Optional[Path]:
        """Attach to whichever usbhostfs_pc runs (any tool's); start one (ours, stopped at exit) if none does,
        at most every 10 s."""
        import time
        self.root = pl.find_host0()
        if self.root is None and time.monotonic() - self._started_host > 10:
            self._started_host = time.monotonic()
            self.root = pl.start_host()
        return self.root

    USB_DENIED_TICKS = 3

    def _usb_setup(self, connected: bool = False) -> None:
        """Linux, first time: the PSP's link is on the bus but this user can't open it -> offer the udev rule.
        Never while a relay talks to the PSP (``connected``: its status file answers), and only after the
        verdict held for a few ticks (a re-enumerating PSP briefly has a root-only node until udev runs)."""
        from pspurp.core import link_relay
        if self._asked_usb:
            return
        if connected or self.m.state != pl.NOT_CONNECTED or not link_relay.usb_setup_needed():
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
        if box.exec() != QMessageBox.Yes:
            return
        ok, msg = link_relay.install_usb_rule()
        (QMessageBox.information if ok else QMessageBox.warning)(self.page, "USB access", msg)

    def tick(self) -> None:
        usb = pl.usb_mode()
        status = pl.read_status(self._host0()) if usb == pl.USB_LINK else None
        if usb == pl.USB_LINK:
            self._usb_setup(connected=status is not None)
        snap = pl.Snapshot(usb=usb, status=status, card_mounted=self.ctx.card is not None)
        for act in self.m.update(snap):
            self._do(act)
        self._emit()

    def _do(self, act: str) -> None:
        if act == "clear_cmd":
            pl.clear_command(self.root, self.cmd_line)
            self.cmd_line = ""
        elif act == "mount":
            self.page.mount_psp(pl.is_psp_block)
        elif act == "send_open":
            root = self.root or self._host0()
            if root is None:
                self.m.state, self.m.message = pl.CONNECTED, ("PSPURP can't reach the PSP's link (usbhostfs_pc is not "
                                                              "running). Start psplink-host/devhost.sh and try again.")
                return
            try:
                self.cmd_line = pl.send_storage_open(root)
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
