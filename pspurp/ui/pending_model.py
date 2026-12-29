"""Qt face of the live pending-changes model (core/pending.py) for the PSP page.

    model = PendingChangesModel(ctx)            # one per app (ctx.pending); starts its background worker
    model.itemsChanged.connect(page.refill)     # groups()/totals() changed
    model.connectionChanged.connect(page.header)
    model.progressChanged.connect(bar.set)      # (phase, fraction, message)
    model.syncFinished.connect(page.done)       # SyncOutcome

All signals arrive on the UI thread (queued from the worker threads). Methods are cheap and may be called from
the UI thread at any time; the heavy work runs in the background.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Signal

from pspurp.core import pending as core
from pspurp.core.cardfs import CardFS
from pspurp.core.link_state import Hello
from pspurp.core.pending import (ConnState, Connection, Group, GroupView, PendingItem, Phase, Progress,  # noqa: F401
                                 SyncOutcome, Totals, GROUP_ORDER, GROUP_TITLES)


class PendingChangesModel(QObject):
    itemsChanged = Signal()                  # groups() / totals() / summary() may differ
    connectionChanged = Signal()             # connection(): state, hello (battery, free space, running game)
    progressChanged = Signal(str, float, str)   # phase ("idle" | "planning" | "verifying" | "syncing"), 0..1, message
    syncFinished = Signal(object)            # core.SyncOutcome
    itemProgress = Signal(str, float)        # item key, 0..1 while the sync writes it
    clockChanged = Signal()
    onPspChanged = Signal()
    installChanged = Signal()                # install_location() / install_note(): PSPURP's place on the stick
    healthChanged = Signal()                 # health(): the memory stick check's line                  # on_psp(): the games on the stick, removals waiting, card_op_error                  # clock(): status line, notice, zone suggestion
    usbWanted = Signal(str)                  # "open": USB drive mode for a big sync, "eject": back to the link

    _relay = Signal(str)                     # worker thread -> UI thread

    def __init__(self, ctx=None, library=None, settings=None, start: bool = True, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        lib = library if library is not None else ctx.library
        st = settings if settings is not None else ctx.settings
        self._relay.connect(self._on_relay)
        self.core = core.PendingChanges(lib, st, on_change=self._relay.emit, start=start)
        self.watcher = None
        if ctx is not None and start and not os.environ.get("PSPURP_NO_LINK_WATCH"):
            from pspurp.core.link_watch import LinkWatcher
            self.watcher = LinkWatcher(self.core)       # pspurp-link: hello / journal on host0: → this model
            self.watcher.start()
        if ctx is not None:
            ctx.library_changed.connect(self._library_changed)   # bound slots on ctx: no lambda keeps the model alive
            ctx.settings_changed.connect(self._settings_changed)
            ctx.engine_changed.connect(self._engine_changed)
            ctx.card_contents_changed.connect(self._card_contents_changed)
            ctx.card_changed.connect(self._card_changed)
            if ctx.card is not None:
                self._card_changed(ctx.card)

    def _library_changed(self, *_) -> None:
        self.core.library_changed()

    def _settings_changed(self, *_) -> None:
        self.core.settings_changed()

    def _engine_changed(self, *_) -> None:
        self.core.library_changed(kind="engine")

    # ---- signals from the worker -------------------------------------------------------------------------
    def _on_relay(self, what: str) -> None:
        if what == "items":
            self.itemsChanged.emit()
        elif what == "connection":
            self.connectionChanged.emit()
            self.itemsChanged.emit()
        elif what == "progress":
            p = self.core.progress
            self.progressChanged.emit(p.phase.value, p.fraction, p.message)
        elif what == "health":
            self.healthChanged.emit()
        elif what == "install":
            self.installChanged.emit()
        elif what == "moved":
            self._moved()
        elif what == "on-psp":
            self.onPspChanged.emit()
        elif what == "library":
            if self.ctx is not None:
                self.ctx.library_changed.emit()
        elif what == "clock":
            self.clockChanged.emit()
        elif what.startswith("item:"):
            key = what[5:]
            self.itemProgress.emit(key, self.core.item_progress.get(key, 0.0))
        elif what == "result":
            self.syncFinished.emit(self.core.last_outcome)
        elif what in ("want-usb", "want-eject"):
            self.usbWanted.emit("open" if what == "want-usb" else "eject")

    def _card_changed(self, card) -> None:
        # the stick mounted (USB storage) / gone
        if card is not None:
            self.core.usb_connected(Path(card.root), getattr(card, "label", ""))
        elif self.core.connection.state == ConnState.USB_STORAGE:
            self.core.usb_disconnected()

    def _card_contents_changed(self) -> None:
        # a USB-storage sync / restore through the classic dialog wrote to the stick: read it again
        if self.core.connection.state == ConnState.USB_STORAGE:
            self.core.verify_now()

    # ---- read side ----------------------------------------------------------------------------------------
    def connection(self) -> Connection:
        return self.core.connection

    def groups(self) -> list[GroupView]:
        return self.core.groups()

    def items(self) -> list[PendingItem]:
        return self.core.items()

    def item(self, key: str) -> Optional[PendingItem]:
        return self.core.item(key)

    def totals(self) -> Totals:
        return self.core.totals()

    def summary(self) -> str:
        return self.core.summary()

    def progress(self) -> Progress:
        return self.core.progress

    @property
    def known(self) -> bool:
        return self.core.known

    @property
    def busy(self) -> bool:
        return self.core.busy

    @property
    def plan(self):
        """The underlying twoway.TwoWayPlan (for details the item list doesn't carry); may be None."""
        return self.core.plan

    @property
    def last_outcome(self) -> Optional[SyncOutcome]:
        return self.core.last_outcome

    # ---- selection ----------------------------------------------------------------------------------------
    def set_selected(self, key: str, on: bool) -> None:
        self.core.set_selected(key, on)

    def set_group_selected(self, group: Group, on: bool) -> None:
        self.core.set_group_selected(group, on)

    def reset_selection(self) -> None:
        self.core.reset_selection()

    # ---- events in (connection side: agent B's link manager / the USB card watcher) ------------------------
    def library_changed(self, game_id: str = "", kind: str = "") -> None:
        self.core.library_changed(game_id, kind)

    def link_connected(self, fs: CardFS, hello: Hello, journal=None) -> None:
        self.core.link_connected(fs, hello, journal)

    def link_hello(self, hello: Hello) -> None:
        self.core.link_hello(hello)

    def link_journal(self, entries) -> None:
        self.core.link_journal(entries)

    def link_disconnected(self) -> None:
        self.core.link_disconnected()

    def usb_connected(self, card_root: Path, label: str = "") -> None:
        self.core.usb_connected(card_root, label)

    def live_card(self):
        return self.core.live_card()

    def usb_ejecting(self) -> None:
        self.core.usb_ejecting()

    def usb_disconnected(self) -> None:
        self.core.usb_disconnected()

    def verify_now(self) -> None:
        self.core.verify_now()

    # ---- actions ------------------------------------------------------------------------------------------
    def sync(self, keys: Optional[set] = None) -> bool:
        return self.core.sync(keys)

    def cancel(self) -> None:
        self.core.cancel()

    def item_progress(self, key: str) -> float:
        return self.core.item_progress.get(key, 0.0)

    def clock(self):
        """core.psp_clock.ClockStatus: .known, .line (status line), .notice (after an automatic fix), .suggestion /
        .suggest_zone (ask once), .can_fix (the launcher home screen shows), .error."""
        return self.core.clock

    def fix_clock(self, zone: bool = False) -> bool:
        return self.core.fix_clock(zone)

    def answer_clock_zone(self, yes: bool) -> None:
        self.core.answer_clock_zone(yes)

    # ---- On your PSP -----------------------------------------------------------------------------------------
    def on_psp(self):
        """core.pending.OnPspGame list (connected: now; else as of ``on_psp_as_of()``)."""
        return list(self.core.on_psp)

    def on_psp_as_of(self) -> float:
        return self.core.on_psp_as_of

    def health(self):
        return self.core.health

    def check_card_health(self) -> None:
        self.core.check_card_health()

    def name_fixes(self) -> list:
        return self.core.name_fixes()

    def fix_names(self, fixes: list) -> list:
        return self.core.fix_names(fixes)

    def deep_check_after_usb(self) -> None:
        self.core.deep_check_after_usb()

    def install_location(self) -> tuple[str, list[str]]:
        return self.core.install_location()

    def request_install_move(self, category: str) -> str:
        return self.core.request_install_move(category)

    def install_storage(self) -> tuple[bool, str]:
        return self.core.install_storage()

    def request_storage_move(self, dev: str) -> str:
        return self.core.request_storage_move(dev)

    def _moved(self) -> None:
        """PSPURP moved to the PSP Go's other drive: the app uses that drive from now on."""
        to, self.core.moved_to = self.core.moved_to, None
        if to is None or self.ctx is None:
            return
        from pspurp.core.card import card_from_path
        from pspurp.core.errors import CardError
        try:
            card = card_from_path(Path(to))
        except (CardError, OSError):
            return
        self.ctx.set_card(card)

    def install_note(self) -> str:
        return self.core.install_note

    def running_title(self) -> str:
        """The running game's title (library, else the card's manifest; the id only as a last resort)."""
        return self.core.running_title()

    def card_op_error(self) -> str:
        return self.core.card_op_error

    def card_key(self) -> str:
        """The memory stick the lists are about (core/pending.py)."""
        return self.core.card_key()

    def request_removal(self, keys, keep_saves=None, card=None) -> bool:
        return self.core.request_removal(keys, keep_saves, card)

    def cancel_removal(self, key: str) -> None:
        self.core.cancel_removal(key)

    def add_to_library(self, key: str, then_remove: bool = False, card=None) -> bool:
        return self.core.add_to_library(key, then_remove, card)

    def disconnect_link(self) -> None:
        """Close the pspurp-link connection (the PSP page's Disconnect); it comes back when the PSP reconnects."""
        self.core.disconnect_link()

    def close(self) -> None:
        if self.watcher is not None:
            self.watcher.stop()
        self.core.close()
