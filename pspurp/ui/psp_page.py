"""Memory Stick page: auto-detected cards, manual pick, free space, per-game sync state, Sync."""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QStackedWidget,
                               QVBoxLayout, QWidget)

from pspurp.core import (Card, CardError, CardStatus, PSPURPError, SyncState, card_from_path, card_status,
                             human_size, looks_like_memory_stick)
from pspurp.core.settings import Layout
from pspurp.core.sync import LayoutSource, card_status_with_layout, write_card_layout_choice
from pspurp.core.card import (UnmountedDrive, can_eject, eject_card, find_psp_dir, mount_drive,
                                  scan_drives)

from . import theme
from .context import AppContext
from pspurp.core import card_health, plural, psp_snapshot, systems
from .jobs import Job, guarded
from .manage_dialog import ManageDialog
from .modding_dialog import YourPspPanel
from .sync_dialog import SyncDialog
from .widgets import (edge_note, fit_control, Card as CardFrame, Chip, EmptyState, SpaceBar, VScrollArea, WrapLabel, button, confirm, muted_label, pixmap_from_file,
                      primary_button, section_label, show_error, show_info, subtitle_label, sync_chip, title_label)
from .widgets import run_modal

POLL_MS = 3000
STATUS_MS = 30000   # periodic full re-read of the card's games


class GameRow(QWidget):
    def __init__(self, title: str, icon_path: Path, state_text: str, state_kind: str, size: str,
                 checkable: bool, parent: QWidget | None = None, icon_png: bytes = b"") -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(12)
        self.check = QCheckBox()
        sp = self.check.sizePolicy()
        sp.setRetainSizeWhenHidden(True)
        self.check.setSizePolicy(sp)
        self.check.setVisible(checkable)
        lay.addWidget(self.check)
        ic = QLabel()
        ic.setFixedSize(72, 40)
        ic.setScaledContents(True)
        pm = QPixmap()
        if icon_png:
            pm.loadFromData(icon_png)
        ic.setPixmap(pm if not pm.isNull() else pixmap_from_file(icon_path))
        ic.setStyleSheet("background: #000; border-radius: 0;")
        lay.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(1)
        t = WrapLabel(title)
        t.setStyleSheet("font-weight: bold;")
        col.addWidget(t)
        col.addWidget(muted_label(size))
        lay.addLayout(col, 1)
        lay.addWidget(Chip(state_text, state_kind), 0, Qt.AlignmentFlag.AlignVCenter)


class OfflineStatus(CardFrame):
    """While no memory stick is open: does the library match what was on the card at the last sync, or what the
    next sync will bring (core/psp_snapshot.py)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(margin=14, spacing=8, parent=parent)
        self.body.addWidget(section_label("Your PSP"))
        self.headline = WrapLabel("")
        self.headline.setStyleSheet("font-weight: bold;")
        self.body.addWidget(self.headline)
        self.notes = QWidget()
        self.notes_lay = QVBoxLayout(self.notes)
        self.notes_lay.setContentsMargins(0, 0, 0, 0)
        self.notes_lay.setSpacing(6)
        self.body.addWidget(self.notes)
        self.foot = muted_label("")
        self.body.addWidget(self.foot)

    @staticmethod
    def _names(titles: list, limit: int = 4) -> str:
        shown = ", ".join(titles[:limit])
        return shown + (f" and {len(titles) - limit} more" if len(titles) > limit else "")

    def show_pending(self, p) -> None:
        while self.notes_lay.count():
            it = self.notes_lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.headline.setText(p.headline())
        rows = []
        if p.up_to_date:
            rows.append(("ok", "Every game in your library is on the PSP as it is here, with the same players"
                               + (f" (memory stick “{p.card}”)." if p.card else ".")))
        if p.new:
            rows.append(("accent", f"Goes onto the PSP: {self._names(p.new)}."))
        if p.updates:
            rows.append(("warn", f"Gets updated on the PSP: {self._names(p.updates)}."))
        if p.shared:
            rows.append(("info", "Also updated: " + ", ".join(p.shared) + " (shared by your games)."))
        if p.saves_to_psp:
            rows.append(("info", f"Newer saves on this PC go to the PSP: {self._names(p.saves_to_psp)}."))
        if p.removed:
            rows.append(("neutral", f"Still on the PSP but no longer in your library: {self._names(p.removed)}. "
                                    "The sync lets you remove it there or add it back."))
        for kind, text in rows:
            self.notes_lay.addWidget(edge_note(kind, text))
        self.notes.setVisible(bool(rows))
        when = p.date_text
        self.foot.setText(("Saves you made on the PSP since " + (f"the last sync ({when})" if when else "then")
                           + " are backed up when you plug it in.") if p.known else "")
        self.foot.setVisible(p.known)


class PspPage(QWidget):
    states_changed = Signal(object)   # dict[id, SyncState] | None
    offline_changed = Signal(object)  # psp_snapshot.Pending while no card is open, None while one is
    eject_begun = Signal()
    eject_done = Signal(bool)          # True: ejected
    open_storage_requested = Signal()  # "Open storage" (the PSP over PSPLink, developer mode)
    survey_ready = Signal()            # psp_panel knows how the open stick is connected (PSP over USB / reader)
    repair_started = Signal()          # a memory stick repair (fsck / chkdsk) runs: don't unplug
    drives_changed = Signal()          # self.unmounted / mount_job changed (the PSP page's "Found …, not opened")
    sync_requested = Signal(object)    # list of game ids, or None for everything: sync on the PSP page
    repair_ended = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.cards: list[Card] = []
        self.manual: Optional[Card] = None
        self.status: Optional[CardStatus] = None
        self.poll_job: Job | None = None
        self.status_job: Job | None = None
        self.unmounted: list[UnmountedDrive] = []
        self._mounting = ""
        self._auto_tried: set[str] = set()
        self.mount_job: Job | None = None
        self.eject_job: Job | None = None
        self.rows: dict[str, GameRow] = {}
        self.psp_link_ejects = False   # the PSP itself has the stick (storage on request): no "unplug" dialog
        self.remove_checks: dict[str, QCheckBox] = {}

        lay = QVBoxLayout(self)
        lay.setContentsMargins(*theme.PAGE_MARGINS)
        lay.setSpacing(theme.PAGE_GAP)
        head = QHBoxLayout()
        col = QVBoxLayout()
        col.setSpacing(theme.TITLE_GAP)
        col.addWidget(title_label("PSP"))
        col.addWidget(subtitle_label("Connect the PSP with its USB cable (PSPURP's Connect to PC, or Settings › USB "
                                     "Connection) or put the memory stick in a card reader."))
        head.addLayout(col, 1)
        lay.addLayout(head)

        pick = QHBoxLayout()
        pick.setSpacing(theme.BAR_GAP)
        pick.addWidget(QLabel("Memory stick:"))
        self.combo = QComboBox()
        self.combo.setMinimumWidth(260)
        self.combo.currentIndexChanged.connect(self._combo_changed)
        pick.addWidget(self.combo)
        choose = button("Choose location…", "folder")
        choose.clicked.connect(self._choose)
        pick.addWidget(choose)
        fit_control(self.combo, choose)
        pick.addStretch(1)
        lay.addLayout(pick)

        # A drive is plugged in but not opened yet (Linux desktops without automount)
        self.mount_banner = CardFrame(margin=12)
        mrow = QHBoxLayout()
        self.mount_text = QLabel()
        self.mount_text.setWordWrap(True)
        mrow.addWidget(self.mount_text, 1)
        self.mount_btn = primary_button("Open memory stick", "card")
        self.mount_btn.clicked.connect(lambda _c=False: self._mount_first())
        mrow.addWidget(self.mount_btn)
        self.mount_banner.body.addLayout(mrow)
        self.mount_banner.hide()
        lay.addWidget(self.mount_banner)

        # no card open: what the next sync brings, from the last card snapshot
        self.offline = OfflineStatus()
        self.offline.hide()
        lay.addWidget(self.offline)
        self.offline_job: Job | None = None
        self.offline_pending = None
        self._offline_again = False
        self.offline_timer = QTimer(self)
        self.offline_timer.setSingleShot(True)
        self.offline_timer.setInterval(700)
        self.offline_timer.timeout.connect(self.refresh_offline)

        from .wifi_row import WifiLinkRow
        self.wifi_row = WifiLinkRow(ctx)      # per-PSP WiFi link switch (link.ini wifi=)
        lay.addWidget(self.wifi_row)

        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        self.empty = EmptyState("card", "No memory stick found",
                                "PSPURP looks for a connected PSP every few seconds. If yours doesn't show up, "
                                "use “Choose location…” and pick the top folder of the memory stick.")
        self.stack.addWidget(self.empty)
        self.found = EmptyState("card", "Memory stick plugged in",
                                "It's connected but not opened yet. Open it so PSPURP can see your games.",
                                "Open memory stick")
        if self.found.button is not None:
            self.found.button.setIcon(QIcon())
            self.found.button.clicked.connect(lambda _c=False: self._mount_first())
        self.stack.addWidget(self.found)
        # the PSP is on its developer link (PSPLink): its memory stick opens on request
        self.linked = EmptyState("psp", "PSP connected",
                                 "Open its memory stick here. The PSP shows “Connected to PC” until you eject it.", "Open storage")
        if self.linked.button is not None:
            self.linked.button.setIcon(QIcon())
            self.linked.button.clicked.connect(self.open_storage_requested.emit)
        self.stack.addWidget(self.linked)
        self._link_state = ""

        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(12)
        top = CardFrame(margin=14)
        trow = QHBoxLayout()
        self.card_name = QLabel()
        self.card_name.setObjectName("SectionTitle")
        trow.addWidget(self.card_name, 1)
        self.eject_btn = button("Eject", "eject")
        self.eject_btn.setToolTip("Finish writing and unmount the memory stick so it can be unplugged safely")
        self.eject_btn.clicked.connect(self._eject)
        trow.addWidget(self.eject_btn)
        self.manage_btn = button("Manage games…", "list")
        self.manage_btn.setToolTip("See every game on the card; delete games or move them to this PC to make room")
        self.manage_btn.clicked.connect(self.manage)
        trow.addWidget(self.manage_btn)
        self.sync_btn = primary_button("Sync", "sync")
        self.sync_btn.clicked.connect(self._sync)
        trow.addWidget(self.sync_btn)
        top.body.addLayout(trow)
        self.space = SpaceBar()
        top.body.addWidget(self.space)
        # How games appear on THIS stick: found on it, chosen for it, or the Settings default
        lrow = QHBoxLayout()
        lrow.setSpacing(10)
        lrow.addWidget(QLabel("On the PSP:"))
        self.layout_combo = QComboBox()
        self.layout_combo.addItem("One icon per game", Layout.PER_GAME.value)
        self.layout_combo.addItem("One “PSPURP” icon with game covers", Layout.PSPURP.value)
        self.layout_combo.setEnabled(False)
        self.layout_combo.currentIndexChanged.connect(self._layout_picked)
        lrow.addWidget(self.layout_combo)
        self.layout_note = muted_label("")
        lrow.addWidget(self.layout_note, 1)
        top.body.addLayout(lrow)
        bl.addWidget(top)
        # File-system damage found on the card (read-only mount, kernel FAT errors, emptied files…)
        self.health_banner = CardFrame(margin=12)
        hrow = QHBoxLayout()
        self.health_text = WrapLabel("")
        hrow.addWidget(self.health_text, 1)
        self.repair_btn = primary_button("Repair", "sync")
        self.repair_btn.clicked.connect(self._repair)
        hrow.addWidget(self.repair_btn)
        self.health_banner.body.addLayout(hrow)
        self.health_banner.hide()
        self.health = None
        self.health_job: Job | None = None
        self.repair_job: Job | None = None
        self.psp_panel = YourPspPanel(ctx)
        self.psp_panel.changed.connect(self.refresh_psp)
        self.psp_job: Job | None = None
        bl.addWidget(self.psp_panel)
        self.summary = muted_label("")
        bl.addWidget(self.summary)
        self.runtime_hint = muted_label("")
        self.runtime_hint.setVisible(False)
        bl.addWidget(self.runtime_hint)
        self.list_host = QWidget()
        self.list_layout = QVBoxLayout(self.list_host)
        self.list_layout.setContentsMargins(0, 0, 6, 0)
        self.list_layout.setSpacing(6)
        self.list_layout.addWidget(self.health_banner)   # top of the scrolling list: fits small windows
        scroll = VScrollArea(self.list_host)
        bl.addWidget(scroll, 1)
        self.body = VScrollArea(body)   # a short window scrolls the panel instead of clipping it
        self.stack.addWidget(self.body)

        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(lambda: self.poll(periodic=True))
        self.timer.start()
        ctx.library_changed.connect(self.refresh_status)
        ctx.card_contents_changed.connect(self.refresh_status)
        ctx.settings_changed.connect(self.refresh_status)
        ctx.engine_changed.connect(self.refresh_status)
        for sig in (ctx.library_changed, ctx.settings_changed, ctx.engine_changed, ctx.card_changed):
            sig.connect(self._offline_soon)   # bound slots on ctx: no lambda keeps the page alive
        if ctx.game_updates is not None:
            ctx.game_updates.changed.connect(self._offline_soon)
        self.offline_timer.start()
        if ctx.settings.last_card:
            try:
                self.manual = card_from_path(Path(ctx.settings.last_card))
            except CardError:
                self.manual = None
        self.poll()

    def _offline_soon(self, *_) -> None:
        self.offline_timer.start()

    # --- detection --------------------------------------------------------
    def poll(self, periodic: bool = False) -> None:
        if self.poll_job is not None or self.eject_job is not None:
            return
        self._periodic = periodic
        self.poll_job = Job(scan_drives, with_progress=False)
        self.poll_job.finished_ok.connect(self._scan_done)
        self.poll_job.failed.connect(guarded(self, lambda *_: self._scan_done(([], []))))
        self.poll_job.start()

    def _scan_done(self, result) -> None:
        cards, unmounted = result
        self.unmounted = list(unmounted)
        self._cards_found(cards)
        self._update_mount_ui()
        if self.auto_open_psp and self.mount_job is None and self.unmounted:
            from pspurp.core.psp_link import is_psp_block
            d = next((d for d in self.unmounted if d.device not in self._auto_tried and is_psp_block(d.device)), None)
            if d is not None:
                self._auto_tried.add(d.device)   # once per plug-in: a failed open isn't retried every 3 s
                self._mount_first(d)

    auto_open_psp = True     # a PSP in USB mode is opened without a click (the combined PSP page has no button)

    def _update_mount_ui(self) -> None:
        busy = self.mount_job is not None
        n = len(self.unmounted)
        has_cards = bool(self.cards)
        if n and has_cards:
            d = self.unmounted[0]
            more = f" (and {n - 1} more)" if n > 1 else ""
            self.mount_text.setText(f"Another drive is plugged in but not opened: <b>{d.title}</b>, "
                                    f"{human_size(d.size_bytes)}{more}.")
            self.mount_banner.show()
        else:
            self.mount_banner.hide()
        self.mount_btn.setEnabled(not busy)
        if self.found.button is not None:
            self.found.button.setEnabled(not busy)
            self.found.button.setText("Opening…" if busy else "Open memory stick")
        if not has_cards:
            self.stack.setCurrentWidget(self._no_card_widget())
        if self.ctx.card is not None:
            self.eject_btn.setVisible(can_eject(self.ctx.card))
        self.drives_changed.emit()

    def open_drive(self, device: str) -> None:
        """The PSP page's "Found …, not opened [Open]"."""
        d = next((d for d in self.unmounted if d.device == device), None)
        if d is not None:
            self._mount_first(d)

    def _no_card_widget(self) -> QWidget:
        if self.unmounted:
            return self.found
        return self.linked if self._link_state in ("connected", "opening") else self.empty

    def set_link_state(self, state: str, label: str) -> None:
        """From the PSP link controller: the empty page shows "PSP connected / Open storage" on the dev link."""
        self._link_state = state
        if self.linked.button is not None:
            self.linked.button.setEnabled(state == "connected")
            self.linked.button.setText("Opening…" if state == "opening" else "Open storage")
        if self.ctx.card is None:
            self.stack.setCurrentWidget(self._no_card_widget())

    def mount_psp(self, is_psp) -> None:
        """Storage opened on request: find the PSP's drive and open it (unless the desktop already did)."""
        def found(result) -> None:
            self._scan_done(result)
            if self.ctx.card is None and self.mount_job is None:
                for d in self.unmounted:
                    if is_psp(d.device):
                        self._mount_first(d)
                        return
        if self.poll_job is not None:
            QTimer.singleShot(800, lambda: self.mount_psp(is_psp))
            return
        self.poll_job = Job(scan_drives, with_progress=False)
        self.poll_job.finished_ok.connect(guarded(self, found))
        self.poll_job.failed.connect(guarded(self, lambda *_: self._scan_done(([], []))))
        self.poll_job.start()

    def _mount_first(self, drive: UnmountedDrive | None = None) -> None:
        if (drive is None and not self.unmounted) or self.mount_job is not None:
            return
        drive = drive or self.unmounted[0]
        self._mounting = drive.device
        self.mount_job = Job(mount_drive, drive.device, with_progress=False)
        self.mount_job.finished_ok.connect(self._mounted)
        self.mount_job.failed.connect(self._mount_failed)
        self.mount_job.start()
        self._update_mount_ui()

    def _mounted(self, root) -> None:
        self.mount_job = None
        if find_psp_dir(Path(root)) is None:
            show_error(self, "This drive opened, but it has no PSP folder, so it doesn't look like a PSP memory "
                             f"stick:\n{root}\n\nIf it is a freshly formatted memory stick, use “Choose memory stick folder…” "
                             "and pick its top folder to set it up.",
                       title="Not a PSP memory stick")
        self.unmounted = [d for d in self.unmounted if d.device != self._mounting]
        self._update_mount_ui()
        self.poll()

    def _mount_failed(self, msg: str, details: str) -> None:
        self.mount_job = None
        self._update_mount_ui()
        show_error(self, msg, details, title="Couldn't open the memory stick")

    def _eject(self) -> None:
        card = self.ctx.card
        if card is None or self.eject_job is not None:
            return
        self.eject_btn.setEnabled(False)
        self.eject_btn.setText("Ejecting…")
        self.timer.stop()
        self.eject_begun.emit()
        busy = [j for j in (self.poll_job, self.status_job, self.psp_job) if j is not None]
        snap = (self.ctx.library, self.ctx.card_layout or self.ctx.layout, self.status, self.ctx.settings.home_menu) \
            if self.status is not None else None
        pending = getattr(self.ctx, "_pending", None)   # the live model reads the stick once more before it goes
        self.eject_job = Job(_eject_after, busy, card, snap, pending.usb_ejecting if pending is not None else None,
                             with_progress=False)
        self.eject_job.finished_ok.connect(self._ejected)
        self.eject_job.failed.connect(self._eject_failed)
        self.eject_job.start()

    def _eject_done_ui(self) -> None:
        self.eject_job = None
        self.timer.start()
        self.eject_btn.setEnabled(True)
        self.eject_btn.setText("Eject")

    def _ejected(self, _res) -> None:
        self._eject_done_ui()
        if self.manual is not None and self.ctx.card is not None and Path(self.manual.root) == Path(self.ctx.card.root):
            self.manual = None
        self.eject_done.emit(True)
        self.poll()
        if not self.psp_link_ejects:   # storage on request: the PSP goes back to its home screen by itself
            show_info(self, "Safe to unplug", "The memory stick is ejected. You can unplug it now.")

    def _eject_failed(self, msg: str, details: str) -> None:
        self._eject_done_ui()
        self.eject_done.emit(False)
        show_error(self, msg, details, title="Couldn't eject")

    @staticmethod
    def _combo_text(c: Card) -> str:
        return f"{c.label}  —  {human_size(c.free_bytes)} free"

    def _show_layout(self, layout: Layout, source: LayoutSource) -> None:
        self.layout_combo.blockSignals(True)
        self.layout_combo.setCurrentIndex(self.layout_combo.findData(layout.value))
        self.layout_combo.blockSignals(False)
        self.layout_combo.setEnabled(True)
        self.layout_note.setText({
            LayoutSource.CHOSEN: "Chosen for this memory stick.",
            LayoutSource.DETECTED: "Found on this memory stick.",
            LayoutSource.DEFAULT: "Your default from Settings (the memory stick has no games yet).",
        }[source])

    def _layout_picked(self, index: int) -> None:
        card = self.ctx.card
        if card is None or index < 0:
            return
        new = Layout(self.layout_combo.itemData(index))
        if new == self.ctx.layout:
            return
        if self.status is not None and self.status.games and not confirm(
                self, "Change how games appear on this PSP?",
                ("Games on this memory stick will each get their own icon in the PSP menu."
                 if new == Layout.PER_GAME else
                 "Every game on this memory stick will move into one “PSPURP” icon that shows them as covers.")
                + "\n\nNothing changes until you press Sync. The games are moved then, and their saves move with them.",
                "Change"):
            self._show_layout(self.ctx.layout, self.ctx.card_layout_source or LayoutSource.DEFAULT)
            return
        try:
            write_card_layout_choice(card.root, new)
        except PSPURPError as e:
            show_error(self, str(e))
            self._show_layout(self.ctx.layout, self.ctx.card_layout_source or LayoutSource.DEFAULT)
            return
        self.ctx.card_layout = new
        self.ctx.card_layout_source = LayoutSource.CHOSEN
        self.refresh_status()

    def _update_card_labels(self, card: Card) -> None:
        """Keep the dropdown text and the space bar in step with the card's free space."""
        self.space.set_space(card.free_bytes, card.total_bytes)
        for i in range(self.combo.count()):
            if self.combo.itemData(i) == str(card.root):
                self.combo.setItemText(i, self._combo_text(card))

    def _cards_found(self, cards: list[Card]) -> None:
        self.poll_job = None
        if self.manual is not None:
            if Path(self.manual.root).is_dir():
                if not any(Path(c.root) == Path(self.manual.root) for c in cards):
                    try:
                        cards = [self.manual.refresh()] + cards
                    except CardError:
                        self.manual = None
            else:
                self.manual = None
        roots = [str(c.root) for c in cards]
        old_roots = [str(c.root) for c in self.cards]
        self.cards = cards
        if roots != old_roots:
            cur = self.combo.currentData()
            self.combo.blockSignals(True)
            self.combo.clear()
            for c in cards:
                self.combo.addItem(self._combo_text(c), str(c.root))
            idx = self.combo.findData(cur) if cur else -1
            if idx < 0 and self.ctx.settings.last_card:
                idx = self.combo.findData(self.ctx.settings.last_card)
            self.combo.setCurrentIndex(max(idx, 0) if cards else -1)
            self.combo.blockSignals(False)
            self._combo_changed(self.combo.currentIndex())
        elif self.ctx.card is not None:
            # same card: refresh free space (dropdown text and bar together)
            for c in cards:
                if str(c.root) == str(self.ctx.card.root):
                    self.ctx.card = c
                    self._update_card_labels(c)

    def _combo_changed(self, index: int) -> None:
        card = self.cards[index] if 0 <= index < len(self.cards) else None
        self.ctx.set_card(card)
        self._show_card(card)
        self.refresh_status()

    def _choose(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Pick the top folder of the memory stick")
        if d:
            self.use_folder(Path(d))

    def use_folder(self, folder: Path) -> None:
        """A folder picked by hand as the memory stick (checked, PSP/GAME made on request)."""
        looks_ok, why = looks_like_memory_stick(folder)
        if not looks_ok and not confirm(
                self, "This doesn't look like a PSP memory stick",
                f"{why}\n\n{folder}\n\nA PSP memory stick is the top folder of the card, with a PSP folder in it. "
                "Continue only if you are sure this is the right place (for example a test folder).",
                "Continue anyway"):
            return
        if find_psp_dir(folder) is None:
            if not confirm(self, "Create the PSP folder?",
                           "PSPURP will create PSP/GAME in this folder so games can be copied there "
                           "(fine for a freshly formatted card).", "Create it"):
                return
            try:
                (folder / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
            except OSError:
                show_error(self, "PSPURP can't create a folder there. Is it write-protected?")
                return
        try:
            card = card_from_path(folder)
        except CardError as e:
            show_error(self, str(e))
            return
        self.manual = card
        self.ctx.settings.last_card = str(card.root)
        self.ctx.settings.save()
        self.cards = []  # force a rebuild of the combo, with the picked folder selected
        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.blockSignals(False)
        self._cards_found([c for c in self.cards])
        self.poll()

    # --- status -----------------------------------------------------------
    def _show_card(self, card: Optional[Card]) -> None:
        if card is None:
            self.stack.setCurrentWidget(self._no_card_widget())
            self.states_changed.emit(None)
            return
        self.stack.setCurrentWidget(self.body)
        self.eject_btn.setVisible(can_eject(card))
        self.card_name.setText(f"{card.label}  ·  {card.root}")
        self._update_card_labels(card)

    def refresh_status(self) -> None:
        card = self.ctx.card
        if card is None:
            self.status = None
            self.states_changed.emit(None)
            return
        self._update_card_labels(card)   # after a sync the card object was refreshed: show its new free space
        if self.eject_job is not None:
            return
        # Reading every game on a slow memory stick takes seconds, so the timer only re-reads the card
        # every STATUS_MS (or when a different card appears); explicit refreshes always re-read it.
        now = time.monotonic()
        if (getattr(self, "_periodic", False) and getattr(self, "_status_root", None) == card.root
                and now - getattr(self, "_status_at", 0.0) < STATUS_MS / 1000):
            return
        self.refresh_psp()
        if self.status_job is not None:
            return
        self._status_root, self._status_at = card.root, now
        # a card was found / re-read: copy its new run logs too (read only), unless a sync is writing to it
        syncing = bool(getattr(self.ctx, "sync_active", False))
        self.status_job = Job(_status_and_snapshot, self.ctx.library, card.root, self.ctx.settings.layout,
                              not syncing, card.label, self.ctx.settings.home_menu, not syncing, with_progress=False)
        self.status_job.finished_ok.connect(self._status_ready)
        self.status_job.failed.connect(self._status_failed)
        self.status_job.start()

    # --- no card: the last snapshot vs the library --------------------------
    def refresh_offline(self) -> None:
        if self.ctx.card is not None:
            self.offline.hide()
            if self.offline_pending is not None:
                self.offline_pending = None
                self.offline_changed.emit(None)
            return
        if self.offline_job is not None:
            self._offline_again = True
            return
        self.offline_job = Job(psp_snapshot.pending, self.ctx.library, home_menu=self.ctx.settings.home_menu,
                               with_progress=False)
        self.offline_job.finished_ok.connect(self._offline_ready)
        self.offline_job.failed.connect(self._offline_failed)
        self.offline_job.start()

    def _offline_failed(self, msg: str, details: str) -> None:
        self.offline_job = None
        print(f"psp offline status: {msg} {details}", file=sys.stderr, flush=True)

    def _offline_ready(self, pending) -> None:
        self.offline_job = None
        if self._offline_again:
            self._offline_again = False
            self.offline_timer.start()
        if self.ctx.card is not None:
            return
        self.offline_pending = pending
        self.offline.show_pending(pending)
        self.offline.setVisible(pending.known)
        self.offline_changed.emit(pending)

    # --- your PSP ---------------------------------------------------------
    def refresh_psp(self) -> None:
        card = self.ctx.card
        if card is None or self.psp_job is not None:
            return
        self.psp_job = Job(_psp_survey, card.root, self.ctx.library, with_progress=False)
        self.psp_job.finished_ok.connect(self._psp_ready)
        self.psp_job.failed.connect(lambda *_: setattr(self, "psp_job", None))
        self.psp_job.start()

    def _psp_ready(self, result) -> None:
        self.psp_job = None
        root, info, conn, warnings = result
        card = self.ctx.card
        if card is None or Path(card.root) != Path(root):
            return
        self.ctx.psp_info = info
        self.psp_panel.show_info(root, info, conn)
        self.survey_ready.emit()
        if warnings:
            names = ", ".join(t for t, _ in warnings[:4]) + (" …" if len(warnings) > 4 else "")
            self.psp_panel.line3.setText(self.psp_panel.line3.text() + f"  May run out of memory on this "
                                         f"{info.model.name}: {names}.")

    def _status_failed(self, msg: str, details: str) -> None:
        self.status_job = None
        self.summary.setText("Couldn't read the memory stick: " + msg)

    def _status_ready(self, result) -> None:
        layout, source, status = result
        self.ctx.card_layout = layout
        self.ctx.card_layout_source = source
        self._show_layout(layout, source)
        self.status_job = None
        self.status = status
        self.states_changed.emit({gid: gs.state for gid, gs in status.games.items()})
        while self.list_layout.count():
            it = self.list_layout.takeAt(0)
            if it.widget() and it.widget() is not self.health_banner:
                it.widget().deleteLater()
        self.list_layout.addWidget(self.health_banner)
        self.rows.clear()
        self.remove_checks.clear()
        lib = self.ctx.library
        counts = {s: 0 for s in SyncState}
        hand = status.hand_copied
        for rec in lib.games():
            gs = status.games.get(rec.id)
            if gs is None:
                continue
            counts[gs.state] += 1
            text, kind = sync_chip(gs.state)
            size = human_size(rec.size_bytes)
            if rec.id in hand:
                size += "  ·  copied to the PSP by hand — Sync takes the folder over"
            elif gs.damaged:
                size += f"  ·  {gs.damaged} damaged file{'s' if gs.damaged != 1 else ''} on the card — Sync repairs them"
            row = GameRow(rec.title, lib.icon0_path(rec.id), text, kind, size, checkable=False)
            frame = CardFrame(margin=6, spacing=0)
            frame.body.addWidget(row)
            self.rows[rec.id] = row
            self.list_layout.addWidget(frame)
        if status.only_on_psp or status.unmanaged:
            self.list_layout.addWidget(section_label("Only on the PSP"))
            self.list_layout.addWidget(muted_label("Games on the memory stick that aren't in your library. Sync can add them "
                                                   "to the library. Games PSPURP put there stay unless you tick them for "
                                                   "removal (saves are kept). Other homebrew is left alone."))
            for cg in status.only_on_psp:
                row = GameRow(cg.title, Path("/nonexistent"), "Only on PSP", "info",
                              "put there by PSPURP, no longer in the library", checkable=True,
                              icon_png=self._eboot_icon(cg.path))
                row.check.setChecked(False)
                row.check.setToolTip("Tick to remove this game from the memory stick at the next sync")
                row.check.setText("Remove")
                frame = CardFrame(margin=6, spacing=0)
                frame.body.addWidget(row)
                self.remove_checks[cg.game_id] = row.check
                self.list_layout.addWidget(frame)
            for cg in status.unmanaged:
                where = cg.path.name
                sys_label = systems.get(getattr(cg, "system", "rpgmaker")).label
                row = GameRow(cg.title, Path("/nonexistent"), "Only on PSP", "info",
                              f"{sys_label}  ·  {human_size(cg.size_bytes)}  ·  copied by hand ({where})", checkable=False,
                              icon_png=cg.icon0_png)
                frame = CardFrame(margin=6, spacing=0)
                frame.body.addWidget(row)
                self.list_layout.addWidget(frame)
        self.list_layout.addStretch(1)
        self.runtime_hint.setText(status.runtime_note if status.runtime_needed else "")
        self.runtime_hint.setVisible(bool(status.runtime_needed and status.runtime_note))
        todo = counts[SyncState.NOT_ON_PSP] + counts[SyncState.OUTDATED]
        extra = len(status.unmanaged) + len(status.only_on_psp)
        if not lib.games() and not extra:
            self.summary.setText("Your library is empty. Add a game first.")
        elif todo == 0 and not extra:
            self.summary.setText("Everything in your library is on the PSP and up to date. Sync also checks saves.")
        else:
            parts = []
            if counts[SyncState.NOT_ON_PSP]:
                parts.append(f"{counts[SyncState.NOT_ON_PSP]} not on the PSP yet")
            if counts[SyncState.OUTDATED]:
                parts.append(f"{counts[SyncState.OUTDATED]} need an update")
            if extra:
                parts.append(f"{extra} only on the PSP")
            self.summary.setText(", ".join(parts) + ". Press Sync to choose what to copy in each direction.")
        self.sync_btn.setEnabled(bool(lib.games()) or bool(extra))
        self._check_health()

    # --- card health ------------------------------------------------------
    def _check_health(self) -> None:
        card = self.ctx.card
        if card is None or self.health_job is not None or self.repair_job is not None:
            return
        self.health_job = Job(card_health.check_health, self.ctx.library, card.root, with_progress=False)
        self.health_job.finished_ok.connect(self._health_ready)
        self.health_job.failed.connect(lambda *_: setattr(self, "health_job", None))
        self.health_job.start()

    def _health_ready(self, rep) -> None:
        self.health_job = None
        card = self.ctx.card
        if card is None or Path(card.root) != Path(rep.root):
            return
        self.health = rep
        if not rep.has_errors:
            self.health_banner.hide()
            return
        why = " ".join(rep.reasons())
        if rep.real_errors:
            self.health_text.setText(f"<b>This memory stick has file system errors.</b> {why} {card_health.CAUSES}")
        else:   # only the "not removed cleanly" flag: usually harmless, a check is optional
            self.health_text.setText("<b>The memory stick wasn't removed cleanly last time</b> (for example the PSP "
                                     "was switched off while using it). Nothing looks damaged; a quick check is "
                                     "optional.")
        self.health_banner.setProperty("severity", "error" if rep.real_errors else "note")
        self.repair_btn.setText("Repair" if rep.real_errors else "Check")
        self.repair_btn.setVisible(card_health.can_repair(rep.root))
        self.health_banner.show()

    def _repair(self) -> None:
        rep, card = self.health, self.ctx.card
        if rep is None or card is None or self.repair_job is not None:
            return
        win = sys.platform == "win32"
        how = ("Windows will ask for permission, then check the drive. The drive is locked while this runs, "
               "so close any window that shows it." if win else
               "The memory stick is closed, your computer asks for your password, the file system is checked "
               "and fixed, then it is opened again.")
        if not confirm(self, "Repair the memory stick?",
                       f"{' '.join(rep.reasons())}\n\n{card_health.CAUSES}\n\n{how}\n\n"
                       f"{card_health.DONT_UNPLUG}\n\nEmptied game files are deleted afterwards so the next sync "
                       "copies them again. Saves are not touched.", "Repair"):
            return
        if not win and not rep.device:
            show_error(self, "PSPURP can't find which drive this is. Eject it, plug it in again and retry.")
            return
        self.repair_btn.setEnabled(False)
        self.repair_btn.setText("Repairing… don't unplug")
        self.timer.stop()
        busy = [j for j in (self.poll_job, self.status_job, self.psp_job, self.health_job) if j is not None]
        self.repair_job = Job(_repair_worker, busy, rep.device, rep.root, with_progress=False)
        self.repair_job.finished_ok.connect(self._repaired)
        self.repair_job.failed.connect(self._repair_failed)
        self.repair_job.start()
        self.repair_started.emit()

    def _repair_ui_done(self) -> None:
        self.repair_job = None
        self.timer.start()
        self.repair_btn.setEnabled(True)
        self.repair_btn.setText("Repair")
        self.repair_ended.emit()

    def _repair_failed(self, msg: str, details: str) -> None:
        self._repair_ui_done()
        self.poll()
        show_error(self, msg, details, title="Couldn't repair the memory stick")

    def _repaired(self, result) -> None:
        summary, root = result
        self._repair_ui_done()
        if root is None:
            self.poll()
            again = "\n\nThe memory stick couldn't be opened again by itself. Unplug it, plug it in and come back."
            if summary.ok:
                show_info(self, "Repair finished", summary.text + again)
            else:
                show_error(self, summary.text + again, summary.details, title="Repair")
            return
        if not summary.ok:
            show_error(self, summary.text, summary.details, title="Repair")
            self.poll()
            return
        card_health.delete_fsck_rec_files(root)            # orphaned clusters fsck saved: junk, no question
        recs = card_health.leftover_recovery_files(root)
        drop = bool(recs) and confirm(
            self, "Delete recovered fragments?",
            f"{summary.text}\n\nThe repair left {plural(len(recs), 'recovered fragment')} in the top folder of the memory "
            f"stick ({', '.join(p.name for p in recs[:3])}{' …' if len(recs) > 3 else ''}). They hold pieces of "
            "damaged files that can't be put back together. Delete them?", "Delete them", destructive=True)
        try:
            res = card_health.cleanup_after_repair(self.ctx.library, root, drop)
        except OSError as e:
            res = None
            show_error(self, f"Cleaning up emptied files didn't work: {e}")
        try:
            self.ctx.set_card(card_from_path(root))
        except CardError:
            pass
        self.ctx.refresh_card()
        self.health_banner.hide()
        self._check_health()                               # check again: lost space gone, errors fixed?
        pending = getattr(self.ctx, "pending", None)
        if pending is not None:
            try:
                pending.check_card_health()                # the PSP page's line too
            except Exception:  # noqa: BLE001 - only refreshes a status line
                pass
        msg = summary.text
        if res is not None and res.removed_empty:
            msg += f"\n\n{plural(res.removed_empty, 'emptied game file')} {'was' if res.removed_empty == 1 else 'were'} deleted; "\
                   f"Sync copies {'it' if res.removed_empty == 1 else 'them'} again."
        if confirm(self, "Repair finished", msg + "\n\nSync now to put back anything that was damaged?", "Sync now"):
            self.sync_requested.emit(None)     # the PSP page's sync (one set of ticks), not the old dialog

    @staticmethod
    def _eboot_icon(folder: Path) -> bytes:
        from pspurp.core.sync import _eboot_info
        return _eboot_info(folder)[1]

    # --- sync -------------------------------------------------------------
    def _sync(self) -> None:
        card = self.ctx.card
        if card is None or self.status is None:
            return
        remove = [gid for gid, cb in self.remove_checks.items() if cb.isChecked()]
        if remove and not confirm(self, "Remove games from the memory stick?",
                                  f"{plural(len(remove), 'game')} will be removed from the PSP. "
                                  f"{'Its' if len(remove) == 1 else 'Their'} saves stay on the memory stick.",
                                  "Remove them", destructive=True):
            return
        self.sync_btn.setEnabled(False)
        self.sync_btn.setText("Preparing…")
        from pspurp.core import sync_core
        self.plan_job = Job(sync_core.plan_for, self.ctx.library, card.root, self.ctx.layout, remove, with_progress=False,
                            home_menu=self.ctx.settings.home_menu, check_originals=True)
        self.plan_job.finished_ok.connect(self._plan_ready)
        self.plan_job.failed.connect(self._plan_failed)
        self.plan_job.start()

    def _plan_ready(self, plan) -> None:
        self.sync_btn.setEnabled(True)
        self.sync_btn.setText("Sync")
        if plan.is_empty:
            show_info(self, "Nothing to do", "Your library and the memory stick already match, saves included.")
            return
        dlg = SyncDialog(self.ctx, plan, self, selection=self._page_selection(plan))
        run_modal(dlg)
        self.ctx.refresh_card()
        if dlg.wants_manage:
            self.manage()

    def _page_selection(self, plan):
        """The PSP page's ticks (the hub's Changes list), so the dialog starts from what the page shows."""
        pending = getattr(self.ctx, "_pending", None)
        if pending is None:
            return None
        try:
            return pending.selection_for(plan)
        except Exception:  # noqa: BLE001 — never block the dialog on this; it falls back to its own proposal
            return None

    def manage(self) -> None:
        if self.ctx.card is None:
            return
        dlg = ManageDialog(self.ctx, self, on_sync=self.sync_requested.emit)
        run_modal(dlg)
        self.ctx.refresh_card()

    def _plan_failed(self, msg: str, details: str) -> None:
        self.sync_btn.setEnabled(True)
        self.sync_btn.setText("Sync")
        show_error(self, msg, details)


def _psp_survey(root: Path, library):
    """Worker thread: the PSP's report / picked model, how the stick is connected, memory warnings."""
    from pspurp.core.psp_device import detect_connection, library_memory_warnings, psp_info
    info = psp_info(root)
    conn = detect_connection(root)
    try:
        warnings = library_memory_warnings(library, info.model)
    except Exception:  # noqa: BLE001 - a nicety
        warnings = []
    return root, info, conn, warnings


def _repair_worker(busy, device: str, root: Path):
    """Worker thread: let card scans finish, then repair (Linux: unmount + fsck + mount; Windows: chkdsk)."""
    for job in busy:
        job.wait()
    if sys.platform == "win32":
        return card_health.repair_windows(root), Path(root)
    return card_health.repair_linux(device, Path(root))


def _status_and_snapshot(library, root: Path, default: Layout, collect_logs: bool, label: str,
                         home_menu: bool, record: bool):
    """Worker thread: the card's status (``card_status_with_layout``), then the snapshot of it the PSP page shows
    while the card is away (not while a sync is writing: the read after the sync records it)."""
    layout, source, status = card_status_with_layout(library, root, default, collect_logs)
    if record:
        try:
            psp_snapshot.record(library, root, layout, status, label=label, home_menu=home_menu)
        except (OSError, PSPURPError, ValueError) as e:
            print(f"psp snapshot: {e}", file=sys.stderr, flush=True)
    return layout, source, status


def _eject_after(busy, card, snap=None, before=None) -> None:
    """Worker thread: let any card scan that is still running finish, record the card's last state, then eject
    (step times go to the log)."""
    t0 = time.monotonic()
    for job in busy:
        job.wait()
    if snap is not None:
        lib, layout, status, home_menu = snap
        try:
            psp_snapshot.record(lib, card.root, layout, status, label=card.label, home_menu=home_menu)
        except (OSError, PSPURPError, ValueError) as e:
            print(f"psp snapshot: {e}", file=sys.stderr, flush=True)
    if before is not None:
        try:
            before()
        except Exception as e:  # noqa: BLE001 - never stops the eject
            print(f"eject: pre-eject read failed: {e}", file=sys.stderr, flush=True)
    print(f"eject: waited {time.monotonic() - t0:.1f}s for {len(busy)} card scan(s)", file=sys.stderr, flush=True)
    eject_card(card)
