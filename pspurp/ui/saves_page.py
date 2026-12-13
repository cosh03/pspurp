"""Saves page: back up saves from the PSP, list backups per game, restore, export as zip."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QFileDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QSplitter, QVBoxLayout,
                               QWidget)

from pspurp.core import (PSPURPError, SaveBackup, backup_all, backup_saves, delete_backup, export_backup_zip,
                             list_backups, plural, restore_backup, restore_conflicts, saves_on_card)

from . import theme
from .context import AppContext
from .jobs import Job, guarded
from .widgets import (fit_control, Card, EmptyState, WrapLabel, button, confirm, muted_label, pixmap_from_file, primary_button, section_label,
                      show_error, show_info, subtitle_label, title_label)


class _GameItem(QListWidgetItem):
    """A game in the list; its "N backups" tooltip is read when shown, not for every game on each reload."""

    def __init__(self, page: "SavesPage", rec) -> None:
        super().__init__(rec.title)
        self.page, self.gid, self.title = page, rec.id, rec.title

    def data(self, role: int):
        if role == Qt.ItemDataRole.ToolTipRole:
            try:
                n = len(list_backups(self.page.ctx.library, self.gid))
            except OSError:
                return self.title
            return f"{self.title}\n{plural(n, 'backup') if n else 'No backups yet'}"
        return super().data(role)


class SavesPage(QWidget):
    usb_drive_requested = Signal()     # "Open as USB drive": the PSP is on the USB link (main_window switches it)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.current: Optional[str] = None
        # main_window: how the PSP is connected while no memory stick is open: "usb" (USB link), "wifi" or ""
        self.link_state: Callable[[], str] = lambda: ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(*theme.PAGE_MARGINS)
        lay.setSpacing(theme.PAGE_GAP)
        head = QHBoxLayout()
        col = QVBoxLayout()
        col.setSpacing(theme.TITLE_GAP)
        col.addWidget(title_label("Saves"))
        col.addWidget(subtitle_label("Keep copies of your PSP save files in the library. Sync only moves saves when you "
                                     "tick it, and backs up the PSP copy first; a backup is also handy before swapping "
                                     "memory sticks."))
        head.addLayout(col, 1)
        self.backup_all_btn = primary_button("Back up all from PSP", "save")
        self.backup_all_btn.clicked.connect(self._backup_all)
        fit_control(self.backup_all_btn)
        head.addWidget(self.backup_all_btn, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)
        note_row = QHBoxLayout()
        note_row.setSpacing(theme.sp(3))
        self.card_note = muted_label("")
        self.card_note.setWordWrap(True)
        note_row.addWidget(self.card_note, 1)
        self.usb_btn = button("Open as USB drive", "card")
        self.usb_btn.setToolTip("Switch the PSP from the link to USB drive mode (the PSP shows “USB mode”)")
        self.usb_btn.clicked.connect(self.usb_drive_requested)
        self.usb_btn.setVisible(False)
        note_row.addWidget(self.usb_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(note_row)

        self.split = QSplitter()
        self.split.setChildrenCollapsible(False)
        self.games = QListWidget()
        self.games.setIconSize(pixmap_from_file(Path("/nonexistent")).size().scaled(72, 40, Qt.AspectRatioMode.KeepAspectRatio))
        self.games.currentItemChanged.connect(self._game_changed)
        self.games.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.games.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.games.setMinimumWidth(200)
        self.split.addWidget(self.games)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(12, 0, 0, 0)
        rl.setSpacing(10)
        self.game_title = WrapLabel(name="DetailTitle")
        rl.addWidget(self.game_title)
        self.on_card = muted_label("")
        rl.addWidget(self.on_card)
        actions = QHBoxLayout()
        self.backup_btn = button("Back up this game's saves from PSP", "save")
        self.backup_btn.clicked.connect(self._backup_one)
        actions.addWidget(self.backup_btn)
        actions.addStretch(1)
        rl.addLayout(actions)
        rl.addWidget(section_label("Backups"))
        self.backups = QListWidget()
        self.backups.currentItemChanged.connect(lambda *_: self._update_buttons())
        self.backups.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.backups.setTextElideMode(Qt.TextElideMode.ElideRight)
        rl.addWidget(self.backups, 1)
        self.no_backups = muted_label("")
        self.no_backups.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        rl.addWidget(self.no_backups, 1)
        brow = QHBoxLayout()
        self.restore_btn = primary_button("Restore to PSP…")
        self.restore_btn.clicked.connect(self._restore)
        self.export_btn = button("Export as .zip…", "export")
        self.export_btn.clicked.connect(self._export)
        self.delete_btn = button("Delete backup", "trash", kind="Danger")
        self.delete_btn.clicked.connect(self._delete)
        brow.addWidget(self.restore_btn)
        brow.addWidget(self.export_btn)
        brow.addStretch(1)
        brow.addWidget(self.delete_btn)
        rl.addLayout(brow)
        self.split.addWidget(right)
        self.split.setSizes([300, 600])
        self.empty = EmptyState("save", "No games yet", "Add a game to the library first; its save backups will show up here.")
        lay.addWidget(self.split, 1)
        lay.addWidget(self.empty, 1)
        ctx.library_changed.connect(self.reload)
        ctx.card_changed.connect(self._on_card_changed)   # bound slots on ctx: no lambda keeps the page alive
        ctx.card_contents_changed.connect(self._card_changed)
        self.reload()

    def _on_card_changed(self, *_) -> None:
        self._card_changed()

    def link_changed(self, *_) -> None:
        """The PSP connected / left over the link (main_window): the note and its button follow."""
        self._card_changed()

    def _link(self) -> str:
        try:
            return self.link_state() if self.ctx.card is None else ""
        except Exception:  # noqa: BLE001 - only picks a sentence
            return ""

    # --- lists ------------------------------------------------------------
    def reload(self) -> None:
        cur = self.current
        self.games.blockSignals(True)
        self.games.clear()
        recs = self.ctx.library.games()
        for rec in recs:
            it = _GameItem(self, rec)
            it.setIcon(pixmap_from_file(self.ctx.library.icon0_path(rec.id)))
            it.setData(Qt.ItemDataRole.UserRole, rec.id)
            self.games.addItem(it)
        self.games.blockSignals(False)
        self.split.setVisible(bool(recs))
        self.empty.setVisible(not recs)
        self.backup_all_btn.setVisible(bool(recs))
        if recs:
            idx = next((i for i in range(self.games.count()) if self.games.item(i).data(Qt.ItemDataRole.UserRole) == cur), 0)
            self.games.setCurrentRow(idx)
            self._game_changed(self.games.currentItem(), None)
        else:
            self._game_changed(None, None)     # the last game went: nothing may point at it any more
        self._card_changed()

    def _card_changed(self) -> None:
        card = self.ctx.card
        has = card is not None
        self.backup_all_btn.setEnabled(has)
        self.backup_btn.setEnabled(has and self.current is not None)
        link = self._link()
        if has:
            note = f"Memory stick: {card.label}"
        elif link == "usb":
            note = ("Connected over the link: backing up or restoring one game needs USB drive mode. Sync already "
                    "backs up saves before it moves them.")
        elif link == "wifi":
            note = ("Connected over the WiFi link: backing up or restoring one game needs the cable and USB drive "
                    "mode. Sync already backs up saves before it moves them.")
        else:
            note = "No memory stick connected: you can look at and export backups, but not back up or restore."
        self.card_note.setText(note)
        self.usb_btn.setVisible(link == "usb")
        self._refresh_on_card()
        self._backup_hint()
        self._update_buttons()

    def _game_changed(self, item: Optional[QListWidgetItem], _prev) -> None:
        self.current = item.data(Qt.ItemDataRole.UserRole) if item else None
        if self.current is not None and self.current not in self.ctx.library:
            self.current = None
        self.game_title.setText(self.ctx.library.get(self.current).title if self.current is not None else "")
        self._refresh_on_card()
        self._fill_backups()
        self.backup_btn.setEnabled(self.ctx.card is not None and self.current is not None)

    def _refresh_on_card(self) -> None:
        if self.current is None:
            self.on_card.setText("")
            return
        if self.ctx.card is None:
            self.on_card.setText("")
            return
        try:
            saves = saves_on_card(self.ctx.library, self.current, self.ctx.card.root)
        except PSPURPError:
            saves = []
        self.on_card.setText(f"{plural(len(saves), 'save file')} on the memory stick right now." if saves
                             else "No saves for this game on the memory stick (or the game isn't on it).")

    def _fill_backups(self) -> None:
        self.backups.clear()
        if self.current is not None:
            for b in list_backups(self.ctx.library, self.current):
                it = QListWidgetItem(f"{b.label}   ·   {plural(len(b.files), 'file')}")
                it.setData(Qt.ItemDataRole.UserRole, b.id)
                self.backups.addItem(it)
        if self.backups.count():
            self.backups.setCurrentRow(0)
        # an empty list said nothing: say why it is empty and how a backup is made
        has = self.backups.count() > 0
        self.backups.setVisible(has)
        self.no_backups.setVisible(not has and self.current is not None)
        self._backup_hint()
        self._update_buttons()

    def _backup_hint(self) -> None:
        link = self._link()
        self.no_backups.setText("No backups of this game yet. “Back up this game's saves from PSP” makes one; Sync "
                                "makes one too before it moves saves." if self.ctx.card is not None else
                                "No backups of this game yet. In USB drive mode “Back up this game's saves from PSP” "
                                "makes one; Sync makes one too before it moves saves." if link else
                                "No backups of this game yet. Connect the PSP to back up its saves.")

    def _selected_backup(self) -> Optional[str]:
        it = self.backups.currentItem()
        return it.data(Qt.ItemDataRole.UserRole) if it else None

    def _update_buttons(self) -> None:
        has_b = self._selected_backup() is not None
        self.restore_btn.setEnabled(has_b and self.ctx.card is not None)
        self.export_btn.setEnabled(has_b)
        self.delete_btn.setEnabled(has_b)

    # --- actions ----------------------------------------------------------
    def _backup_one(self) -> None:
        if self.current is None or self.ctx.card is None:
            return
        self.backup_btn.setEnabled(False)
        job = Job(backup_saves, self.ctx.library, self.current, self.ctx.card.root, with_progress=False, work="a save backup")
        job.finished_ok.connect(self._backup_one_done)
        job.failed.connect(guarded(self, lambda m, d: (self.backup_btn.setEnabled(True), show_error(self, m, d))))
        job.start()

    def _backup_one_done(self, b: Optional[SaveBackup]) -> None:
        self.backup_btn.setEnabled(True)
        if b is None:
            show_info(self, "No saves to back up", "There are no save files for this game on the memory stick.")
        self._fill_backups()
        self.reload()

    def _backup_all(self) -> None:
        if self.ctx.card is None:
            return
        self.backup_all_btn.setEnabled(False)
        job = Job(backup_all, self.ctx.library, self.ctx.card.root, with_progress=False, work="a save backup")
        job.finished_ok.connect(self._backup_all_done)
        job.failed.connect(guarded(self, lambda m, d: (self.backup_all_btn.setEnabled(True), show_error(self, m, d))))
        job.start()

    def _backup_all_done(self, result: dict) -> None:
        self.backup_all_btn.setEnabled(True)
        n = sum(1 for v in result.values() if v is not None)
        show_info(self, "Backup finished", f"Saves of {plural(n, 'game')} were copied into the library." if n
                  else "No saves were found on the memory stick for your games.")
        self.reload()

    def _restore(self) -> None:
        bid = self._selected_backup()
        if bid is None or self.current is None or self.ctx.card is None:
            return
        lib, gid, root = self.ctx.library, self.current, self.ctx.card.root
        try:
            conflicts = restore_conflicts(lib, gid, bid, root)
        except PSPURPError as e:
            show_error(self, str(e))
            return
        if conflicts:
            if not confirm(self, "Replace the saves on the PSP?",
                           f"The memory stick already has {plural(len(conflicts), 'save file')} for this game. "
                           f"{'They' if len(conflicts) != 1 else 'It'} will be replaced by this backup. Back "
                           f"{'them' if len(conflicts) != 1 else 'it'} up first if you still want "
                           f"{'them' if len(conflicts) != 1 else 'it'}.", "Replace", destructive=True):
                return
        else:
            if not confirm(self, "Restore this backup?", "The save files will be copied to the game's folder on the memory stick.", "Restore"):
                return
        try:
            files = restore_backup(lib, gid, bid, root, overwrite=True)
        except PSPURPError as e:
            show_error(self, str(e))
            return
        show_info(self, "Saves restored", f"{plural(len(files), 'save file')} {'is' if len(files) == 1 else 'are'} "
                                          "back on the memory stick.")
        self.ctx.refresh_card()

    def _export(self) -> None:
        bid = self._selected_backup()
        if bid is None or self.current is None:
            return
        rec = self.ctx.library.get(self.current)
        f, _ = QFileDialog.getSaveFileName(self, "Save the backup as", f"{rec.title} saves {bid}.zip", "Zip files (*.zip)")
        if not f:
            return
        try:
            export_backup_zip(self.ctx.library, self.current, bid, Path(f))
        except (PSPURPError, OSError) as e:
            show_error(self, str(e))
            return
        show_info(self, "Exported", f"The backup was saved to {f}.")

    def _delete(self) -> None:
        bid = self._selected_backup()
        if bid is None or self.current is None:
            return
        if not confirm(self, "Delete this backup?", "The backup is removed from the library. Saves on the PSP are not affected.",
                       "Delete", destructive=True):
            return
        try:
            delete_backup(self.ctx.library, self.current, bid)
        except PSPURPError as e:
            show_error(self, str(e))
        self._fill_backups()
