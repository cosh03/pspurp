"""Export for PSP: pick games → folder or .zip → progress → done screen with copy instructions."""
from __future__ import annotations

import html
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QButtonGroup, QDialog, QFileDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QRadioButton, QStackedWidget, QVBoxLayout, QWidget)

from pspurp.core import Layout, export_for_psp, human_size, plural, storage

from .context import AppContext
from .jobs import Job, guarded
from .widgets import (Card, ProgressPanel, ResultBanner, button, muted_label, pixmap_from_file, primary_button,
                      subtitle_label, title_label)


class ExportDialog(QDialog):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None, preselect: list[str] | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.job: Job | None = None
        self.dest: Path | None = None
        self.as_zip = False
        self.setWindowTitle("Export for PSP")
        self.setMinimumSize(620, 520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(12)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)

        # page 0: choose
        pick = QWidget()
        pl = QVBoxLayout(pick)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(10)
        pl.addWidget(title_label("Export for PSP"))
        pl.addWidget(subtitle_label("Use this when you'd rather copy the games yourself: PSPURP writes a ready-made "
                                    "PSP folder (or a zip of it) that you copy to the memory stick."))
        self.list = QListWidget()
        self.list.setIconSize(pixmap_from_file(Path("/nonexistent")).size().scaled(72, 40, Qt.AspectRatioMode.KeepAspectRatio))
        for rec in ctx.library.games():
            it = QListWidgetItem(f"{rec.title}   ({human_size(rec.size_bytes)})")
            it.setToolTip(rec.title)
            it.setIcon(pixmap_from_file(ctx.library.icon0_path(rec.id)))
            it.setData(Qt.ItemDataRole.UserRole, rec.id)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            away = storage.state_of(rec) == storage.NONE      # its files were freed: the export would refuse it
            it.setCheckState(Qt.CheckState.Checked if (not away and (not preselect or rec.id in preselect))
                             else Qt.CheckState.Unchecked)
            if away:
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                it.setToolTip(storage.needs_files_tip(rec))
            self.list.addItem(it)
        self.list.itemChanged.connect(self._update_summary)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.TextElideMode.ElideRight)
        pl.addWidget(self.list, 1)
        sel = QHBoxLayout()
        all_b = button("Select all", kind="Flat")
        all_b.clicked.connect(lambda: self._set_all(True))
        none_b = button("Select none", kind="Flat")
        none_b.clicked.connect(lambda: self._set_all(False))
        sel.addWidget(all_b)
        sel.addWidget(none_b)
        sel.addStretch(1)
        self.summary = muted_label("")
        sel.addWidget(self.summary)
        pl.addLayout(sel)
        kind = QHBoxLayout()
        self.folder_rb = QRadioButton("Write a folder")
        self.zip_rb = QRadioButton("Write a .zip file")
        self.folder_rb.setChecked(True)
        g = QButtonGroup(self)
        g.addButton(self.folder_rb)
        g.addButton(self.zip_rb)
        kind.addWidget(self.folder_rb)
        kind.addWidget(self.zip_rb)
        kind.addStretch(1)
        pl.addLayout(kind)
        layout_note = ("Each game gets its own icon on the PSP." if ctx.layout == Layout.PER_GAME
                       else "Games go inside one “PSPURP” entry on the PSP (you pick the game by its cover).")
        pl.addWidget(muted_label(layout_note + " You can change this in Settings."))
        row = QHBoxLayout()
        cancel = button("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        row.addStretch(1)
        self.go = primary_button("Choose where to save…", "export")
        self.go.clicked.connect(self._choose_dest)
        row.addWidget(self.go)
        pl.addLayout(row)
        self.stack.addWidget(pick)

        # page 1: progress
        prog = QWidget()
        gl = QVBoxLayout(prog)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.addWidget(title_label("Exporting…"))
        gl.addStretch(1)
        card = Card()
        self.progress = ProgressPanel()
        self.progress.cancel_requested.connect(lambda: self.job and self.job.cancel())
        card.body.addWidget(self.progress)
        gl.addWidget(card)
        gl.addStretch(2)
        self.stack.addWidget(prog)

        # page 2: done
        done = QWidget()
        dl = QVBoxLayout(done)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(12)
        self.done_title = title_label("Export finished")
        dl.addWidget(self.done_title)
        card = Card()
        self.banner = ResultBanner()
        card.body.addWidget(self.banner)
        dl.addWidget(card)
        self.steps = QLabel()
        self.steps.setWordWrap(True)
        self.steps.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        dl.addWidget(self.steps)
        dl.addStretch(1)
        row = QHBoxLayout()
        self.back_btn = button("Back")       # after a failure: fix the choice and try again
        self.back_btn.clicked.connect(lambda: self.stack.setCurrentIndex(0))
        self.back_btn.setVisible(False)
        row.addWidget(self.back_btn)
        row.addStretch(1)
        ok = primary_button("Done")
        ok.clicked.connect(self.accept)
        row.addWidget(ok)
        dl.addLayout(row)
        self.stack.addWidget(done)
        self._update_summary()

    def _set_all(self, on: bool) -> None:
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.flags() & Qt.ItemFlag.ItemIsEnabled:      # a game whose files are away stays unticked
                it.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)

    def selected_ids(self) -> list[str]:
        return [self.list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.list.count())
                if self.list.item(i).checkState() == Qt.CheckState.Checked]

    def _update_summary(self, *_: object) -> None:
        ids = self.selected_ids()
        size = sum(self.ctx.library.get(g).size_bytes for g in ids)
        self.summary.setText(f"{plural(len(ids), 'game')}, about {human_size(size)}" if ids else "No games selected")
        self.go.setEnabled(bool(ids))

    def _choose_dest(self) -> None:
        ids = self.selected_ids()
        if not ids:
            return
        self.as_zip = self.zip_rb.isChecked()
        if self.as_zip:
            f, _ = QFileDialog.getSaveFileName(self, "Save the zip file as", "PSPURP games.zip", "Zip files (*.zip)")
            if not f:
                return
            self.dest = Path(f)
        else:
            d = QFileDialog.getExistingDirectory(self, "Choose an empty folder for the export")
            if not d:
                return
            self.dest = Path(d)
        self.stack.setCurrentIndex(1)
        self.progress.reset()
        self.job = Job(export_for_psp, self.ctx.library, ids, self.dest, self.ctx.layout, as_zip=self.as_zip)
        self.job.progress.connect(self.progress.update_progress)
        self.job.finished_ok.connect(self._done)
        self.job.failed.connect(self._failed)
        self.job.cancelled.connect(guarded(self, lambda: self.stack.setCurrentIndex(0)))
        self.job.start()

    def _done(self, dest: Path) -> None:
        self.job = None
        dest = Path(dest)
        self.done_title.setText("Export finished")
        self.back_btn.setVisible(False)
        if self.as_zip:
            self.banner.show_result("ok", "Your zip file is ready", str(dest))
            self.steps.setText(
                "<b>How to put the games on your PSP</b><br>"
                "1. Unzip the file. Inside you'll find a folder called <b>PSP</b> and a READ-ME.<br>"
                "2. Connect the PSP with its USB cable (Settings › USB Connection) or put the memory stick in a card reader.<br>"
                "3. Copy the <b>PSP</b> folder to the very top of the memory stick. If asked, choose to merge folders.<br>"
                "4. Use “Safely Remove” / “Eject” before unplugging. The games appear under Game › Memory Stick.")
        else:
            self.banner.show_result("ok", "The folder is ready", str(dest))
            self.steps.setText(
                "<b>How to put the games on your PSP</b><br>"
                f"1. Open <b>{html.escape(str(dest))}</b>. Inside is a folder called <b>PSP</b> and a READ-ME.<br>"
                "2. Connect the PSP with its USB cable (Settings › USB Connection) or put the memory stick in a card reader.<br>"
                "3. Copy the <b>PSP</b> folder to the very top of the memory stick. If asked, choose to merge folders.<br>"
                "4. Use “Safely Remove” / “Eject” before unplugging. The games appear under Game › Memory Stick.")
        self.stack.setCurrentIndex(2)

    def _failed(self, msg: str, details: str) -> None:
        self.job = None
        self.done_title.setText("Export didn't finish")
        self.back_btn.setVisible(True)
        self.banner.show_result("danger", "The export didn't finish", msg + ("\n\n" + details if details else ""))
        self.steps.setText("")
        self.stack.setCurrentIndex(2)

    def reject(self) -> None:
        if self.job is not None:
            self.job.cancel()
            return
        super().reject()
