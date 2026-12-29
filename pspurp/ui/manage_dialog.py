"""Manage games on the memory stick: everything PSPURP can see on the card, with Delete / Add to library /
Update per game, multi-select delete, and a confirmation that says what happens to the saves."""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QCheckBox, QDialog, QHBoxLayout, QLabel, QStackedWidget, QVBoxLayout, QWidget

from pspurp.core import (Cancelled, CardEntry, DeleteResult, PSPURPError, SyncState, delete_card_game, human_size,
                             import_from_card, list_card_games, move_to_pc, plural)
from pspurp.core.jobs import Reporter

from .context import AppContext
from pspurp.core import save_origin, systems
from .jobs import Job, guarded
from .widgets import (Card, Chip, EmptyState, ProgressPanel, ResultBanner, SpaceBar, VScrollArea, WrapLabel, button, dialog_layout,
                      name_list, primary_button, show_error, subtitle_label, title_label)
from .widgets import cancel_button, dialog_footer, dialog_header, run_modal

ICON_W = 54


def _entry_detail(e: CardEntry) -> str:
    """Size, saves and what to know. "In your library" / "Only on the PSP" is the row's chip, not repeated here."""
    parts = [human_size(e.size_bytes)]
    parts.append(plural(e.saves, "save file") if e.saves else "no saves")
    if e.in_library and e.hand_copied:
        parts.append("copied to the PSP by hand")
    elif e.in_library and e.state == SyncState.OUTDATED:
        parts.append("needs an update")
    return " · ".join(parts)


def _wrapped(text: str, muted: bool = False) -> QLabel:
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    if muted:
        lbl.setObjectName("Muted")
    return lbl


class DeleteConfirm(QDialog):
    """Explains what goes and what happens to saves. ``choice`` is "move", "delete" or "" (cancelled)."""

    def __init__(self, entries: list[CardEntry], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.choice = ""
        self.entries = entries
        n = len(entries)
        strangers = [e for e in entries if not e.in_library]
        with_saves = [e for e in entries if e.saves]
        lib_saves = [e for e in with_saves if e.in_library]
        total = sum(e.size_bytes for e in entries)
        self.setWindowTitle("Delete from the memory stick?")
        self.setFixedWidth(540)      # plain wrapped labels at a known width: the dialog grows to fit its text
        lay = dialog_layout(self)
        title = _wrapped(f"Delete {plural(n, 'game')} from the memory stick?"
                         if n != 1 else f"Delete “{entries[0].title}” from the memory stick?")
        title.setObjectName("Title")
        lines = [f"• {e.title} — {human_size(e.size_bytes)}" + (f", {plural(e.saves, 'save file')}" if e.saves else "")
                 for e in entries]
        what = f"The game files are deleted from the memory stick, freeing {human_size(total)}. "
        if strangers:
            names = name_list([f"“{e.title}”" for e in strangers], 6)
            what += (f"{names} is not in your library yet: the safe choice is to move it to this PC first, "
                     "so you can put it back later.") if len(strangers) == 1 else (
                     f"{names} are not in your library yet: the safe choice is to move them to this PC first, "
                     "so you can put them back later.")
        sub = _wrapped(what)
        sub.setObjectName("Subtitle")
        lay.addLayout(dialog_header(title, sub))
        lay.addWidget(_wrapped(name_list(lines, 8, "\n")))     # 40 games must not make it taller than the screen
        # Owner 12-13: saves stay on the memory stick unless "Also delete saves" is ticked (off by default);
        # library games' saves are backed up to this PC first: kept saves always (the box shows it ticked and
        # greyed), deleted ones unless the owner unticks it.
        self.delete_saves = QCheckBox(f"Also delete saves ({plural(sum(e.saves for e in with_saves), 'save file')})")
        self.delete_saves.setToolTip("Off: only the game files go; the folder stays with just the save files in it")
        self.backup = QCheckBox("Back up saves to this PC first")
        self.backup.setChecked(True)
        self._backup_pick = True
        self.delete_saves.toggled.connect(self._sync_backup)
        if with_saves:
            lay.addWidget(self.delete_saves)
            if lib_saves:
                lay.addWidget(self.backup)
            if strangers and any(e.saves for e in strangers):
                lay.addWidget(_wrapped("Saves of a game that isn't in your library can only be backed up by moving "
                                       "the game to this PC first.", muted=True))
        else:
            self.backup.setChecked(False)
            self._backup_pick = False
        self._sync_backup(self.delete_saves.isChecked())
        if strangers:
            anyway = button("Delete anyway", "trash", kind="Danger")
            anyway.setToolTip("Delete without copying the game to this PC; its saves go too only when "
                              "“Also delete saves” is ticked")
            anyway.clicked.connect(lambda: self._pick("delete"))
            move = primary_button("Move to PC, then delete", "library")
            move.clicked.connect(lambda: self._pick("move"))
            row = dialog_footer(move, cancel=cancel_button(self), left=[anyway])
        else:
            delete = primary_button("Delete", "trash")
            delete.setObjectName("Danger")
            delete.clicked.connect(lambda: self._pick("delete"))
            row = dialog_footer(delete, cancel=cancel_button(self))
        lay.addLayout(row)
        self.adjustSize()
        self.setMinimumHeight(max(self.sizeHint().height(), lay.heightForWidth(self.width())))   # never squashed

    @property
    def keep(self) -> bool:
        """Leave the saves on the memory stick (the default: "Also delete saves" unticked)."""
        return not self.delete_saves.isChecked()

    @property
    def backup_first(self) -> bool:
        """Copy the saves to this PC before deleting (always when they stay: the extra copy costs nothing)."""
        return self.backup.isChecked()

    def _sync_backup(self, deleting: bool) -> None:
        """"Back up saves" is a choice only when the saves go: with them kept it is greyed out (still ticked)."""
        if deleting:
            self.backup.setEnabled(True)
            self.backup.setChecked(self._backup_pick)
            self.backup.setToolTip("")
            return
        if self.backup.isEnabled():
            self._backup_pick = self.backup.isChecked()      # the owner's pick comes back when he ticks delete
        self.backup.setChecked(self._backup_pick or any(e.saves and e.in_library for e in self.entries))
        self.backup.setEnabled(False)
        self.backup.setToolTip("The saves stay on the memory stick; a copy goes to this PC too (Saves page)")


    def _pick(self, choice: str) -> None:
        self.choice = choice
        self.accept()


def _run_batch(entries: list[CardEntry], card_root, lib, choice: str, backup: bool, keep: bool,
               progress=None, cancel=None) -> tuple[list[DeleteResult], dict[str, str], bool]:
    """Worker: move / delete each entry in turn. A problem with one game doesn't stop the rest; Stop does: no
    further game is touched. Returns (done, failed, stopped)."""
    rep = Reporter(progress)
    done: list[DeleteResult] = []
    failed: dict[str, str] = {}
    for i, e in enumerate(entries):
        if cancel is not None and cancel.cancelled:
            return done, failed, True
        r = rep.sub(i / len(entries), (i + 1) / len(entries))
        try:
            if e.card_id:
                save_origin.same_card(card_root, e.card_id)
            if choice == "move" and not e.in_library:
                done.append(move_to_pc(e.card_game, card_root, lib, r, cancel))
            else:
                r(0.0, f"Deleting “{e.title}”…")
                done.append(delete_card_game(e.card_game, card_root, lib, backup_saves=backup, keep_saves=keep,
                                             told=e.saves))
        except Cancelled:
            return done, failed, True
        except (OSError, PSPURPError) as ex:
            failed[e.title] = str(ex) if isinstance(ex, PSPURPError) else (
                "Deleting failed. Is the memory stick still connected and not write-protected?")
    rep(1.0, "Done.")
    return done, failed, False


class ManageDialog(QDialog):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None,
                 on_sync: Optional[Callable[[list], None]] = None) -> None:
        """``on_sync(game_ids)``: "Update" syncs on the PSP page (main window) instead of the old sync dialog."""
        super().__init__(parent)
        self.ctx = ctx
        self.on_sync = on_sync
        self.entries: list[CardEntry] = []
        self.checks: dict[str, QCheckBox] = {}
        self.empty: EmptyState | None = None    # "No games on this memory stick" (a read stick with none)
        self.job: Job | None = None
        self.last_done: list[DeleteResult] = []
        self.last_failed: dict[str, str] = {}
        self.setWindowTitle("Games on the memory stick")
        self.setMinimumSize(720, 520)
        lay = dialog_layout(self)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)

        # page 0: list
        page = QWidget()
        pl = QVBoxLayout(page)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(10)
        pl.addLayout(dialog_header("Games on the memory stick", "Every game PSPURP can see on this memory stick. "
                                   "Other homebrew isn't listed and is never touched. Deleting frees space right away."))
        self.space = SpaceBar()
        pl.addWidget(self.space)
        self.inner = QWidget()
        self.il = QVBoxLayout(self.inner)
        self.il.setContentsMargins(0, 0, 6, 0)
        self.il.setSpacing(6)
        pl.addWidget(VScrollArea(self.inner, frame=True), 1)
        self.note = WrapLabel("", name="Muted")
        pl.addWidget(self.note)
        self.all_cb = QCheckBox("Select all")
        self.all_cb.clicked.connect(self._select_all)
        self.delete_btn = button("Delete selected", "trash", kind="Danger")
        self.delete_btn.clicked.connect(self._delete_selected)
        pl.addLayout(dialog_footer(self.all_cb, self.delete_btn, cancel=cancel_button(self, "Close")))
        self.stack.addWidget(page)

        # page 1: progress
        prog = QWidget()
        gl = QVBoxLayout(prog)
        gl.setContentsMargins(0, 0, 0, 0)
        self.prog_title = title_label("Working…")
        gl.addWidget(self.prog_title)
        gl.addWidget(subtitle_label("Please keep the PSP connected."))
        gl.addStretch(1)
        card = Card()
        self.progress = ProgressPanel()
        self.progress.cancel_requested.connect(lambda: self.job and self.job.cancel())
        card.body.addWidget(self.progress)
        gl.addWidget(card)
        gl.addStretch(2)
        self.stack.addWidget(prog)

        # page 2: result
        done = QWidget()
        dl = QVBoxLayout(done)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(12)
        self.done_title = title_label("Done")
        dl.addWidget(self.done_title)
        card = Card()
        self.banner = ResultBanner()
        card.body.addWidget(self.banner)
        dl.addWidget(card)
        self.steps = WrapLabel()
        self.steps.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        dl.addWidget(VScrollArea(self.steps), 1)
        back = primary_button("Back to the list")
        back.clicked.connect(self.reload)
        dl.addLayout(dialog_footer(back))
        self.stack.addWidget(done)
        self.reload()

    # --- list ---------------------------------------------------------------
    def reload(self) -> None:
        self.stack.setCurrentIndex(0)
        card = self.ctx.card
        if card is None:
            self.show_entries([], empty_state=False)   # no old rows, ticks or "Delete selected" for a gone stick
            self.note.setText("No memory stick is connected.")
            return
        self.space.set_space(card.free_bytes, card.total_bytes)
        self.note.setText("Reading the memory stick…")
        self.list_job = Job(list_card_games, self.ctx.library, card.root, self.ctx.layout, with_progress=False)
        self.list_job.finished_ok.connect(self.show_entries)
        self.list_job.failed.connect(guarded(self, lambda m, d: self.note.setText(
            "Couldn't read the memory stick: " + m)))
        self.list_job.start()

    def show_entries(self, entries: list[CardEntry], empty_state: bool = True) -> None:
        self.entries = list(entries)
        while self.il.count():
            w = self.il.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self.checks.clear()
        self.empty = None
        for e in self.entries:
            self.il.addWidget(self._row(e))
        if not self.entries and empty_state:      # a stick read with no games: the Library's empty look, centred
            self.empty = EmptyState("psp", "No games on this memory stick", "Sync puts your library's games here.")
            self.il.addWidget(self.empty, 1)
        else:
            self.il.addStretch(1)
        n_lib = sum(1 for e in self.entries if e.in_library)
        n_only = len(self.entries) - n_lib
        total = sum(e.size_bytes for e in self.entries)
        parts = [f"{plural(len(self.entries), 'game')} · {human_size(total)}"]
        if n_only:
            parts.append(f"{n_only} only on the PSP")
        self.note.setText(" · ".join(parts) if self.entries else "")
        self._selection_changed()

    def _row(self, e: CardEntry) -> QWidget:
        frame = Card(margin=10, spacing=0)
        hl = QHBoxLayout()
        hl.setSpacing(12)
        cb = QCheckBox()
        cb.setToolTip("Select for “Delete selected”")
        cb.toggled.connect(self._selection_changed)
        self.checks[e.key] = cb
        hl.addWidget(cb, 0, Qt.AlignmentFlag.AlignTop)
        ic = QLabel()
        ic.setFixedSize(ICON_W, 30)
        ic.setScaledContents(True)
        pm = QPixmap()
        if e.icon_png:
            pm.loadFromData(e.icon_png)
        if pm.isNull() and e.in_library:
            from .widgets import pixmap_from_file
            pm = pixmap_from_file(self.ctx.library.icon0_path(e.game_id))
        ic.setPixmap(pm)
        ic.setStyleSheet("background: #000; border-radius: 0;")
        hl.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(1)
        t = WrapLabel(e.title)
        t.setStyleSheet("font-weight: bold;")
        col.addWidget(t)
        col.addWidget(WrapLabel(_entry_detail(e), name="Muted"))
        hl.addLayout(col, 1)
        sys_id = getattr(e.card_game, "system", "rpgmaker") or "rpgmaker"
        if e.in_library:
            try:
                sys_id = self.ctx.library.get(e.game_id).system
            except Exception:  # noqa: BLE001 - the record may have gone meanwhile; the card's own kind is fine
                pass
        hl.addWidget(Chip(systems.get(sys_id).label, "warn" if systems.get(sys_id).experimental else "neutral"),
                     0, Qt.AlignmentFlag.AlignTop)
        chip = Chip("In your library", "ok") if e.in_library else Chip("Only on the PSP", "info")
        hl.addWidget(chip, 0, Qt.AlignmentFlag.AlignTop)
        acts = QHBoxLayout()
        acts.setSpacing(6)
        if not e.in_library:
            add = button("Add to library", "library")
            add.setToolTip("Copy this game to your library on this PC (it stays on the memory stick)")
            add.clicked.connect(lambda _c, e=e: self._add(e))
            acts.addWidget(add)
        elif e.state == SyncState.OUTDATED:
            upd = button("Update", "sync")
            upd.setToolTip("Bring the copy on the PSP up to date with your library")
            upd.clicked.connect(lambda _c, e=e: self._update(e))
            acts.addWidget(upd)
        delete = button("Delete", "trash", kind="Danger")
        delete.clicked.connect(lambda _c, e=e: self._delete([e]))
        acts.addWidget(delete)
        hl.addLayout(acts)
        frame.body.addLayout(hl)
        return frame

    def selected(self) -> list[CardEntry]:
        return [e for e in self.entries if self.checks.get(e.key) is not None and self.checks[e.key].isChecked()]

    def _selection_changed(self, *_a) -> None:
        sel = self.selected()
        n = len(sel)
        self.delete_btn.setEnabled(n > 0)
        self.delete_btn.setText(f"Delete selected ({n}) · frees {human_size(sum(e.size_bytes for e in sel))}"
                                if n else "Delete selected")
        self.all_cb.blockSignals(True)
        self.all_cb.setChecked(bool(self.entries) and n == len(self.entries))
        self.all_cb.setEnabled(bool(self.entries))
        self.all_cb.blockSignals(False)

    def _select_all(self) -> None:
        on = self.all_cb.isChecked()
        for cb in self.checks.values():
            cb.setChecked(on)

    # --- actions ------------------------------------------------------------
    def _delete_selected(self) -> None:
        self._delete(self.selected())

    def _delete(self, entries: list[CardEntry]) -> None:
        if not entries or self.ctx.card is None:
            return
        dlg = DeleteConfirm(entries, self)
        run_modal(dlg)
        if not dlg.choice:
            return
        self._start(_run_batch, entries, self.ctx.card.root, self.ctx.library, dlg.choice,
                    dlg.backup_first, dlg.keep,
                    title="Moving to this PC…" if dlg.choice == "move" else "Deleting…")

    def _add(self, e: CardEntry) -> None:
        def run(progress=None, cancel=None):
            rec = import_from_card(e.card_game, self.ctx.library, progress, cancel)
            r = DeleteResult(e.title)
            r.moved_to_pc = rec
            r.notes.append("the game stays on the memory stick")
            return [r], {}, False
        self._start(run, title="Adding to the library…")

    def _update(self, e: CardEntry) -> None:
        card = self.ctx.card
        if card is None:
            return
        if self.on_sync is not None:          # one sync UI: the PSP page, just this game ticked
            self.accept()
            self.on_sync([e.game_id])
            return
        from .sync_dialog import SyncDialog
        try:
            from pspurp.core import sync_core     # the stick through its shadow: PSP names on the stick (#94)
            plan = sync_core.plan_for(self.ctx.library, card.root, self.ctx.layout,
                                      home_menu=self.ctx.settings.home_menu, label=getattr(card, "label", ""))
        except PSPURPError as ex:
            show_error(self, str(ex))
            return
        dlg = SyncDialog(self.ctx, plan, self, only_keys={e.game_id})
        run_modal(dlg)
        self.ctx.refresh_card()
        self.reload()

    def _start(self, fn, *args, title: str) -> None:
        self.prog_title.setText(title)
        self.stack.setCurrentIndex(1)
        self.progress.reset()
        self.job = Job(fn, *args)
        self.job.progress.connect(self.progress.update_progress)
        ctx = self.ctx

        def gone(result=None, moved_any: bool = False) -> None:   # the dialog went with its window: the app still
            if moved_any or (result is not None and any(r.moved_to_pc is not None for r in result[0])):  # learns
                ctx.library_changed.emit()                                                             # what changed
            ctx.refresh_card()
        self.job.finished_ok.connect(guarded(self, self._finished, gone=gone))
        # an error after some games were moved to the PC: the library may have changed all the same
        self.job.failed.connect(guarded(self, self._failed, gone=lambda *_: gone(moved_any=True)))
        self.job.cancelled.connect(guarded(self, lambda: self._finished(([], {}, True)), gone=gone))
        self.job.start()

    def _finished(self, result) -> None:
        self.job = None
        done, failed, stopped = result
        self.last_done, self.last_failed = list(done), dict(failed)
        freed = sum(r.freed_bytes for r in done)
        moved = [r for r in done if r.moved_to_pc is not None]
        lines = []
        for r in done:
            if r.moved_to_pc is not None and r.freed_bytes:
                lines.append(f"✓ “{r.title}” moved to this PC and deleted from the memory stick")
            elif r.moved_to_pc is not None:
                lines.append(f"✓ “{r.title}” added to the library")
            else:
                lines.append(f"✓ “{r.title}” deleted from the memory stick")
            lines += [f"    {n}" for n in r.notes]
        self.steps.setText("\n".join(lines))
        problems = "\n".join(f"• {t}: {m}" for t, m in failed.items())
        if stopped:
            self.done_title.setText("Stopped")
            self.banner.show_result("warn", f"{plural(len(done), 'game')} done before you stopped; the rest are "
                                    "still on the memory stick" if done else "Nothing more was changed.", problems)
        elif failed:
            self.done_title.setText("Finished, with problems")
            self.banner.show_result("warn", f"{len(done)} done, {len(failed)} failed", problems)
        elif freed:
            self.done_title.setText("Done")
            self.banner.show_result("ok", f"{human_size(freed)} freed on the memory stick",
                                    f"{plural(len(done), 'game')} removed from the memory stick.")
        else:
            self.done_title.setText("Done")
            self.banner.show_result("ok", "Added to the library", "")
        self.stack.setCurrentIndex(2)
        if moved:
            self.ctx.library_changed.emit()
        self.ctx.refresh_card()

    def _failed(self, msg: str, details: str) -> None:
        self.job = None
        self.done_title.setText("That didn't work")
        self.banner.show_result("danger", msg, details)
        self.steps.setText("")
        self.stack.setCurrentIndex(2)
        self.ctx.library_changed.emit()     # games moved to the PC before the error are in the library now
        self.ctx.refresh_card()

    def reject(self) -> None:
        if self.job is not None:
            self.job.cancel()
            return
        super().reject()
