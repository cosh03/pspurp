"""Saves page: back up saves from the PSP, list backups per game, restore, export as zip."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QFileDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QSizePolicy, QSplitter,
                               QVBoxLayout, QWidget)

from pspurp.core import (PSPURPError, SaveBackup, SavesConflict, backup_all, backup_saves, delete_backup,
                         export_backup_zip, list_backups, plural, restore_backup, restore_conflicts, saves_on_card)

from pspurp.core import save_origin
from pspurp.core.pending import WAIT_FOR_PSP

from . import theme
from .context import AppContext
from .jobs import Job, guarded
from .widgets import (fit_control, Card, EmptyState, WrapLabel, button, confirm, muted_label, pixmap_from_file, primary_button, section_label,
                      show_error, show_info, subtitle_label, title_label)


def _on_link(core, message: str, fn, lib, *args, progress=None, cancel=None, for_card=None, **kw):
    """``fn(lib, …, card, …)`` with the PSP over the link as its card (a saves.LinkCard from the pending core's
    card_session): ``card`` goes where the memory stick folder goes, after ``game_id`` / ``backup_id``.
    ``progress`` (the Job's): "Waiting for the PSP…" while the session waits for the worker's round, then
    ``message``. ``for_card``: the core's card_key() he was asked about; another PSP by now is an error."""
    say = (lambda text: progress(0.0, text)) if progress is not None else None
    with core.card_session(message, waiting=say, cancel=cancel, **({"card": for_card} if for_card is not None else {})) as card:
        if say is not None:
            say(message)
        return fn(lib, *args[:2], card, *args[2:], **kw) if args else fn(lib, card, **kw)


class _JobNote(QLabel):
    """What a save job does now ("Waiting for the PSP…", "Backing up…"), next to the button that started it: one
    muted line with a small spinner, elided to its room (the whole text in the tooltip). Its space stays reserved
    while hidden, so showing it moves nothing. ``short``: only the part before " (" (a narrow spot). A text that
    doesn't fit gets shorter, never cut mid-phrase: first without its " (…)" part, then just what is going on
    ("Backing up saves from the PSP…" → "Backing up…"); only if even that doesn't fit is it elided."""
    FRAMES = "◐◓◑◒"
    PARTICLES = {"up", "down", "out", "in", "off", "back", "over", "on"}

    @classmethod
    def gist(cls, text: str) -> str:
        """The doing part of a progress text: its first word with its particle, "Backing up saves from the
        PSP…" → "Backing up…", "Waiting for the PSP…" → "Waiting…"."""
        words = text.split(" (")[0].rstrip("…. ").split()
        if not words:
            return text
        end = 2 if len(words) > 1 and words[1].lower() in cls.PARTICLES else 1
        return " ".join(words[:end]).rstrip(",:;") + "…"

    def __init__(self, align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft, short: bool = False) -> None:
        super().__init__(" ")                     # never empty: the height is one text line from the start
        self.setObjectName("Muted")
        self.setAlignment(align | Qt.AlignmentFlag.AlignVCenter)
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)   # takes the room, never asks for it
        policy.setRetainSizeWhenHidden(True)
        self.setSizePolicy(policy)
        self.short = short
        self.owner: object = None     # the job whose progress it shows (SavesPage._start)
        self._message = ""
        self._frame = 0
        self._timer = QTimer(self)
        self._timer.setInterval(160)
        self._timer.timeout.connect(self._tick)
        self.setVisible(False)

    def message(self) -> str:
        return self._message

    def show_message(self, text: str) -> None:
        self._message = text
        self.setToolTip(text)
        if text:
            if not self._timer.isActive():
                self._frame = 0
                self._timer.start()
            self._draw()
            self.setVisible(True)
        else:
            self._timer.stop()
            self.setVisible(False)

    def _tick(self) -> None:
        self._frame += 1
        self._draw()

    def _draw(self) -> None:
        if not self._message:
            return
        frame = self.FRAMES[self._frame % len(self.FRAMES)]
        width = self.width() - self.contentsMargins().left() - self.contentsMargins().right()
        fm = self.fontMetrics()
        forms = [self._message.split(" (")[0], self.gist(self._message)]
        if not self.short:
            forms.insert(0, self._message)
        lines = [f"{frame}  {form}" for form in forms]
        line = next((x for x in lines if width <= 0 or fm.horizontalAdvance(x) <= width), lines[-1])
        super().setText(fm.elidedText(line, Qt.TextElideMode.ElideRight, width) if width > 0 else line)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._draw()

    def room_for(self, texts) -> int:
        """Width the shortest form (spinner + gist) of each of ``texts`` needs: below it the note says nothing."""
        m = self.contentsMargins()
        fm = self.fontMetrics()
        return max(fm.horizontalAdvance(f"{self.FRAMES[0]}  {self.gist(t)}") for t in texts) + m.left() + m.right()


class _Room(QWidget):
    """An empty stretch in a button row that holds a _JobNote while it has room for it; ``resized`` is called with
    each new size (the room's width doesn't depend on whether the note is in it)."""

    def __init__(self, resized: Callable[[], None]) -> None:
        super().__init__()
        self.resized = resized
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.resized()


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
        # main_window: the pending-changes core (ctx.pending.core): over the link it lends the PSP for a backup or
        # restore (card_session) and its shadow card answers "N save files on the PSP right now" (live_card)
        self.link_core: Callable[[], object] = lambda: None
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
        # save jobs: what each does now shows next to the button that started it (space reserved, nothing moves)
        self.all_note = _JobNote(Qt.AlignmentFlag.AlignRight, short=True)
        all_col = QVBoxLayout()
        all_col.setSpacing(theme.sp(1))
        all_col.addWidget(self.backup_all_btn)
        all_col.addWidget(self.all_note)
        all_col.addStretch(1)
        head.addLayout(all_col, 0)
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
        self._jobs = 0        # save jobs running: one at a time (over the link a second would find the card busy)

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
        self.backup_note = _JobNote()
        actions.addWidget(self.backup_note, 1, Qt.AlignmentFlag.AlignVCenter)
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
        # the restore note sits between Export and Delete; where that room is too small even for "◐  Restoring…"
        # (narrow windows) it gets its own line under the row instead, reserved while the width stays narrow, so a
        # restore starting or ending moves nothing
        self.restore_note = _JobNote()
        self.restore_spot = _Room(self._place_restore_note)
        self.restore_spot.layout().addWidget(self.restore_note, 1, Qt.AlignmentFlag.AlignVCenter)
        brow.addWidget(self.restore_spot, 1)
        brow.addWidget(self.delete_btn)
        rl.addLayout(brow)
        self.restore_under = QWidget()
        QHBoxLayout(self.restore_under).setContentsMargins(0, 0, 0, 0)
        self.restore_under.setVisible(False)
        rl.addWidget(self.restore_under)
        self.split.addWidget(right)
        self.split.setSizes([300, 600])
        self.empty = EmptyState("save", "No games yet", "Add a game to the library first; its save backups will show up here.")
        lay.addWidget(self.split, 1)
        lay.addWidget(self.empty, 1)
        ctx.library_changed.connect(self.reload)
        ctx.card_changed.connect(self._on_card_changed)   # bound slots on ctx: no lambda keeps the page alive
        ctx.card_contents_changed.connect(self._card_changed)
        self.reload()

    RESTORE_TEXTS = (WAIT_FOR_PSP, "Reading saves on the PSP…", "Restoring saves to the PSP…")

    def _place_restore_note(self) -> None:
        """The restore note between Export and Delete when that room fits its shortest form, else on its own line
        under the row (the line shows, empty, as long as the room is too small)."""
        note = self.restore_note
        under = self.restore_spot.width() < note.room_for(self.RESTORE_TEXTS)
        target = self.restore_under if under else self.restore_spot
        if note.parentWidget() is not target:
            showing = bool(note.message())
            note.parentWidget().layout().removeWidget(note)
            target.layout().addWidget(note, 1, Qt.AlignmentFlag.AlignVCenter)
            note.setVisible(showing)           # a new parent hides it
        if self.restore_under.isHidden() == under:
            self.restore_under.setVisible(under)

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

    def _link_core(self):
        """The pending core when the PSP is on the link (no memory stick folder) and it can lend the card: its
        connection is up and its shadow card is known. Else None."""
        if not self._link():
            return None
        try:
            core = self.link_core()
            if core is None:
                return None
            fs, _cid, root = core.live_card()
        except Exception:  # noqa: BLE001 - no core / not connected: the page falls back to its note
            return None
        return core if fs is not None and root is not None else None

    def _has_card(self) -> bool:
        """A memory stick folder (USB drive mode, a card reader) or the PSP over the link."""
        return self.ctx.card is not None or self._link_core() is not None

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
        live = self._link_core() is not None
        link = self._link()
        if card is not None:
            note = f"Memory stick: {card.label}"
        elif live:
            note = f"PSP connected over the {'WiFi ' if link == 'wifi' else ''}link."
        elif link == "usb":
            note = ("Connected over the link: backing up or restoring one game needs USB drive mode. Sync already "
                    "backs up saves before it moves them.")
        elif link == "wifi":
            note = ("Connected over the WiFi link: backing up or restoring one game needs the cable and USB drive "
                    "mode. Sync already backs up saves before it moves them.")
        else:
            note = "No memory stick connected: you can look at and export backups, but not back up or restore."
        self.card_note.setText(note)
        self.usb_btn.setVisible(link == "usb" and not live)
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
        self._update_buttons()

    def _refresh_on_card(self) -> None:
        if self.current is None:
            self.on_card.setText("")
            return
        core = self._link_core() if self.ctx.card is None else None
        if self.ctx.card is None and core is None:
            self.on_card.setText("")
            return
        # over the link: the shadow card (the PSP as last read, no request; a backup reads it again first), so the
        # line says "as of the last read" rather than "right now"
        root = self.ctx.card.root if self.ctx.card is not None else core.live_card()[2]
        try:
            saves = saves_on_card(self.ctx.library, self.current, root)
        except (PSPURPError, OSError):
            self.on_card.setText("The saves of this game couldn't be read from the memory stick.")
            return
        if self.ctx.card is not None:
            self.on_card.setText(f"{plural(len(saves), 'save file')} on the memory stick right now." if saves
                                 else "No saves for this game on the memory stick (or the game isn't on it).")
        else:
            self.on_card.setText(f"{plural(len(saves), 'save file')} on the PSP when PSPURP last read it." if saves
                                 else "No saves for this game on the PSP when PSPURP last read it (or the game "
                                      "isn't on it).")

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
                                "makes one too before it moves saves." if self._has_card() else
                                "No backups of this game yet. In USB drive mode “Back up this game's saves from PSP” "
                                "makes one; Sync makes one too before it moves saves." if link else
                                "No backups of this game yet. Connect the PSP to back up its saves.")

    def _selected_backup(self) -> Optional[str]:
        it = self.backups.currentItem()
        return it.data(Qt.ItemDataRole.UserRole) if it else None

    def _update_buttons(self) -> None:
        """Action buttons: back up / restore need a card (a memory stick folder or the PSP over the link) and no
        other save job running (over the link a second one would only hear that the card is busy)."""
        has_b = self._selected_backup() is not None
        ready = self._has_card() and not self._jobs
        self.backup_all_btn.setEnabled(ready)
        self.backup_btn.setEnabled(ready and self.current is not None)
        self.restore_btn.setEnabled(has_b and ready)
        self.export_btn.setEnabled(has_b)
        self.delete_btn.setEnabled(has_b)

    # --- actions ----------------------------------------------------------
    def _link_job(self, core, message: str, fn, *args, note: Optional[_JobNote] = None, **kw) -> Job:
        """A job over the link (_on_link): its progress ("Waiting for the PSP…", then ``message``) shows in
        ``note`` (next to the button that started it) until it ends."""
        job = Job(_on_link, core, message, fn, self.ctx.library, *args, work=kw.pop("work", "a save backup"), **kw)
        if note is not None:
            job.progress.connect(guarded(self, lambda _f, text: note.show_message(text)))
        return job

    def _start(self, job: Job, note: Optional[_JobNote] = None) -> None:
        """Start a save job: the back-up / restore buttons wait until it has ended (done, failed or cancelled at
        app quit: QThread.finished comes in every case), then its note goes."""
        self._jobs += 1
        self._update_buttons()
        if note is not None:
            note.owner = job          # a follow-up job (restore after its question) takes the note over

        def ended() -> None:
            self._jobs = max(0, self._jobs - 1)
            if note is not None and note.owner is job:
                note.show_message("")
            self._update_buttons()

        job.finished.connect(guarded(self, ended))
        job.start()

    def _where(self, link: bool) -> str:
        return "on the PSP" if link else "on the memory stick"

    def _backup_one(self) -> None:
        core = self._link_core() if self.ctx.card is None else None
        if self.current is None or (self.ctx.card is None and core is None):
            return
        link = core is not None
        if link:
            job = self._link_job(core, "Backing up saves from the PSP…", backup_saves, self.current,
                                 note=self.backup_note)
        else:
            job = Job(backup_saves, self.ctx.library, self.current, self.ctx.card.root, with_progress=False, work="a save backup")
        job.finished_ok.connect(guarded(self, lambda b: self._backup_one_done(b, link)))
        job.failed.connect(guarded(self, lambda m, d: show_error(self, m, d)))
        self._start(job, self.backup_note if link else None)

    def _backup_one_done(self, b: Optional[SaveBackup], link: bool = False) -> None:
        if b is None:
            show_info(self, "No saves to back up", f"There are no save files for this game {self._where(link)}.")
        self._fill_backups()
        self.reload()

    def _backup_all(self) -> None:
        core = self._link_core() if self.ctx.card is None else None
        if self.ctx.card is None and core is None:
            return
        link = core is not None
        if link:
            job = self._link_job(core, "Backing up saves from the PSP…", backup_all, note=self.all_note)
        else:
            job = Job(backup_all, self.ctx.library, self.ctx.card.root, with_progress=False, work="a save backup")
        job.finished_ok.connect(guarded(self, lambda r: self._backup_all_done(r, link)))
        job.failed.connect(guarded(self, lambda m, d: show_error(self, m, d)))
        self._start(job, self.all_note if link else None)

    def _backup_all_done(self, result: dict, link: bool = False) -> None:
        n = sum(1 for v in result.values() if v is not None)
        done = (f"Saves of {plural(n, 'game')} were copied into the library." if n
                else f"No saves were found {self._where(link)} for your games.")
        failed = getattr(result, "failed", {})
        if failed:   # game by game: the rest were backed up; name the ones that weren't (why: in the details)
            names = []
            for gid in failed:
                try:
                    names.append(self.ctx.library.get(gid).title)
                except PSPURPError:
                    names.append(gid)
            shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
            # the link can drop mid-run; a mounted stick (USB drive mode, a reader) has no connection to check
            again = ("Check the connection and back up again." if link
                     else "The details say why; usually the memory stick was taken out, is full or is "
                          "read-only. Back up again once that is fixed.")
            title = f"Backed up {n} of {plural(n + len(failed), 'game')}" if n else "That didn't work"
            show_error(self, f"Couldn't back up the saves of {shown}. {done + ' ' if n else ''}{again}",
                       "\n".join(f"{name}: {why}" for name, why in zip(names, failed.values())), title=title)
        else:
            show_info(self, "Backup finished", done)
        self.reload()

    def _ask_restore(self, conflicts: list, link: bool = False) -> bool:
        where = "The PSP" if link else "The memory stick"
        if conflicts:
            return confirm(self, "Replace the saves on the PSP?",
                           f"{where} already has {plural(len(conflicts), 'save file')} for this game. "
                           f"{'They' if len(conflicts) != 1 else 'It'} will be replaced by this backup. A copy of "
                           f"{'them' if len(conflicts) != 1 else 'it'} goes to this page first.", "Replace",
                           destructive=True)
        return confirm(self, "Restore this backup?",
                       f"The save files will be copied to the game's folder {self._where(link)}.", "Restore")

    @staticmethod
    def _why(e: Exception) -> str:
        return str(e) if isinstance(e, PSPURPError) else (
            f"The memory stick couldn't be read or written ({getattr(e, 'strerror', '') or e}). Is it still connected?")

    def _restore(self) -> None:
        bid = self._selected_backup()
        core = self._link_core() if self.ctx.card is None else None
        if bid is None or self.current is None or (self.ctx.card is None and core is None):
            return
        if core is not None:
            self._restore_link(core, bid)
            return
        lib, gid, root = self.ctx.library, self.current, self.ctx.card.root
        try:
            card = save_origin.card_of(root)
            conflicts = restore_conflicts(lib, gid, bid, root)
        except (PSPURPError, OSError) as e:
            show_error(self, self._why(e))
            return
        if not self._ask_restore(conflicts):
            return
        try:
            save_origin.same_card(root, card)
            files = restore_backup(lib, gid, bid, root, overwrite=list(conflicts))      # (only what he agreed to)
        except (PSPURPError, OSError) as e:
            show_error(self, self._why(e))
            self._fill_backups()
            return
        show_info(self, "Saves restored", f"{plural(len(files), 'save file')} {'is' if len(files) == 1 else 'are'} "
                                          "back on the memory stick.")
        self._fill_backups()             # (what was there before is a backup now)
        self.ctx.refresh_card()

    # over the link: the same steps, each a job (the PSP answers over USB or WiFi): what would be replaced, ask, copy
    def _restore_link(self, core, bid: str) -> None:
        gid = self.current
        card = core.card_key()
        job = self._link_job(core, "Reading saves on the PSP…", restore_conflicts, gid, bid, for_card=card, work="a save restore",
                             note=self.restore_note)
        job.finished_ok.connect(guarded(self, lambda c: self._restore_link_ask(core, gid, bid, c, card)))
        job.failed.connect(guarded(self, lambda m, d: show_error(self, m, d)))
        self._start(job, self.restore_note)

    def _restore_link_ask(self, core, gid: str, bid: str, conflicts: list, card: str) -> None:
        if not self._ask_restore(conflicts, link=True):
            return
        # overwrite only what was agreed: a save outside that list, found at copy time (the PSP saved meanwhile),
        # is asked about again (SavesConflict, nothing written)
        job = self._link_job(core, "Restoring saves to the PSP…", restore_backup, gid, bid,
                             overwrite=list(conflicts), for_card=card, work="a save restore", note=self.restore_note)
        job.finished_ok.connect(guarded(self, self._restore_link_done))
        job.failed.connect(guarded(self, lambda m, d: self._restore_link_failed(core, gid, bid, job, m, d, card)))
        self._start(job, self.restore_note)

    def _restore_link_failed(self, core, gid: str, bid: str, job, message: str, details: str, card: str) -> None:
        if isinstance(job.error, SavesConflict):
            self._restore_link_ask(core, gid, bid, job.error.files, card)
            return
        show_error(self, message, details)

    def _restore_link_done(self, files: list) -> None:
        show_info(self, "Saves restored", f"{plural(len(files), 'save file')} {'is' if len(files) == 1 else 'are'} "
                                          "back on the PSP.")
        self._refresh_on_card()
        self._fill_backups()             # (what was there before is a backup now)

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
