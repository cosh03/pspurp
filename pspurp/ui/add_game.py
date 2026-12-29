"""Add game: drop zone / browse → background import with progress → friendly result."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QFileDialog, QLabel, QStackedWidget, QVBoxLayout,
                               QWidget)

from pspurp.core import GameRecord, GameStatus, import_game, plural
from pspurp.core.errors import Declined
from pspurp.core.systems import EXPERIMENTAL_NOTE, SUPPORTED_GAMES

from .context import AppContext
from .import_ask import ImportAsker, ram_mb
from .jobs import Job, guarded
from .widgets import (Card, DropZone, ProgressPanel, ResultBanner, VScrollArea, button, cancel_button, dialog_footer,
                      dialog_header, muted_label, primary_button, dialog_layout, subtitle_label, title_label)

def _archive_filter() -> str:
    """File-dialog filter: every archive / installer PSPURP unpacks and every game file one of its systems takes."""
    from pspurp.core import archives, systems
    exts = list(archives.ARCHIVE_EXTS) + [".gz", ".bz2", ".xz"]
    for s in systems.SYSTEMS.values():
        exts += list(s.extensions)
    pats = " ".join(dict.fromkeys(f"*{e}" for e in exts))
    return f"Games and archives ({pats});;All files (*)"


ARCHIVE_FILTER = _archive_filter()


def describe_result(rec: GameRecord) -> tuple[str, str, str]:
    """(kind, headline, text) for a freshly imported game."""
    st = rec.status
    if rec.experimental:
        notes = [i.message for i in rec.compat.warnings if not getattr(i, "code", "").endswith("_experimental")]
        body = (getattr(rec.sys, "experimental_note", "") or EXPERIMENTAL_NOTE) + ("\n" + "\n".join(f"• {n}" for n in notes) if notes else "")
        return ("warn", f"“{rec.title}” was added — {rec.sys.long_label or 'LÖVE'} support is experimental", body)
    if st == GameStatus.NEEDS_RTP and rec.system == "rpgmaker":
        return ("warn", f"“{rec.title}” was added, but it needs RTP files",
                "This game relies on the free RPG Maker “RTP” (shared pictures and music that the game doesn't "
                "include). Download the standard files in Settings (or choose your own RTP folder there) and PSPURP "
                "adds just the files this game needs.")
    notes = [i.message for i in rec.compat.warnings]
    if rec.audio_failed:
        notes.append(f"{plural(len(rec.audio_failed), 'music or sound file')} couldn't be converted and will stay silent on the PSP.")
    if notes:
        return ("warn", f"“{rec.title}” is ready, with a few notes", "\n".join(f"• {n}" for n in notes))
    extra = ""
    if rec.rtp_added and rec.system == "rpgmaker":
        extra = f" {plural(len(rec.rtp_added), 'RTP file')} {'was' if len(rec.rtp_added) == 1 else 'were'} added for it."
    return ("ok", f"“{rec.title}” is ready for your PSP",
            "Connect your PSP or memory stick and use Sync, or Export for PSP to copy it by hand." + extra)


class AddGameDialog(QDialog):
    """Pass ``paths`` to start importing right away (window drop)."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None, paths: Optional[list[Path]] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.setWindowTitle("Add game")
        self.setMinimumSize(620, 480)
        self.job: Job | None = None
        self.queue: list[Path] = []
        self.added: list[GameRecord] = []
        self.failures: list[tuple[str, str]] = []

        lay = dialog_layout(self, spacing=14)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)

        # page 0: pick
        pick = QWidget()
        pl = QVBoxLayout(pick)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(12)
        pl.addLayout(dialog_header("Add a game", f"PSPURP takes {SUPPORTED_GAMES}, prepares them for the PSP and adds "
                                   "them to your library. The original is never changed."))
        self.zone = DropZone()
        self.zone.dropped.connect(self.start)
        bf = button("Browse file…", "file")
        bf.clicked.connect(self._browse_file)
        bd = button("Browse folder…", "folder")
        bd.clicked.connect(self._browse_folder)
        self.zone.buttons.addWidget(bf)
        self.zone.buttons.addWidget(bd)
        pl.addWidget(self.zone, 1)
        pl.addLayout(dialog_footer(cancel=cancel_button(self, "Close")))
        self.stack.addWidget(pick)

        # page 1: progress
        prog = QWidget()
        gl = QVBoxLayout(prog)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(12)
        self.prog_title = title_label("Preparing the game…")
        gl.addWidget(self.prog_title)
        self.prog_sub = subtitle_label("")
        gl.addWidget(self.prog_sub)
        gl.addStretch(1)
        card = Card()
        self.progress = ProgressPanel()
        self.progress.cancel_requested.connect(self._cancel)
        card.body.addWidget(self.progress)
        gl.addWidget(card)
        gl.addStretch(2)
        self.stack.addWidget(prog)

        # page 2: result
        res = QWidget()
        rl = QVBoxLayout(res)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(12)
        self.res_title = title_label("Done")
        rl.addWidget(self.res_title)
        self.res_body = QWidget()
        self.res_layout = QVBoxLayout(self.res_body)
        self.res_layout.setContentsMargins(0, 0, 0, 0)
        self.res_layout.setSpacing(10)
        self.res_layout.addStretch(1)
        self.scroll = VScrollArea(self.res_body)
        rl.addWidget(self.scroll, 1)
        self.again = button("Add another", "plus")
        self.again.clicked.connect(self._reset)
        self.done_btn = primary_button("Done")
        self.done_btn.clicked.connect(self.accept)
        rl.addLayout(dialog_footer(self.done_btn, left=[self.again]))
        self.stack.addWidget(res)

        self.asker = ImportAsker(self)
        if paths:
            self.start(paths)

    # --- picking ----------------------------------------------------------
    def _browse_file(self) -> None:
        f, _ = QFileDialog.getOpenFileName(self, "Choose a game file, archive or installer", "", ARCHIVE_FILTER)
        if f:
            self.start([Path(f)])

    def _browse_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose the game's folder")
        if d:
            self.start([Path(d)])

    def _reset(self) -> None:
        self.added, self.failures = [], []
        for i in reversed(range(self.res_layout.count() - 1)):
            w = self.res_layout.itemAt(i).widget()
            if w:
                w.setParent(None)
        self.stack.setCurrentIndex(0)

    # --- importing --------------------------------------------------------
    def start(self, paths: list[Path]) -> None:
        self.queue += [Path(p) for p in paths]
        if self.job is None:
            self._next()

    def _next(self) -> None:
        if not self.queue:
            self._show_results()
            return
        src = self.queue.pop(0)
        self.stack.setCurrentIndex(1)
        self.progress.reset()
        self.prog_title.setText(f"Preparing “{src.name}”…")
        n = len(self.queue)
        self.prog_sub.setText("This can take a few minutes for games with lots of music." +
                              (f" {n} more waiting." if n else ""))
        self.job = Job(import_game, src, self.ctx.library, rtp_dir=self.ctx.settings.rtp_path,
                       auto_rtp=self.ctx.settings.auto_rtp, ask=self.asker.ask, ram_mb=ram_mb(self.ctx))
        self.job.progress.connect(self.progress.update_progress)
        # a closed dialog drops the rest of the queue, but a game that got in still reaches the library page
        ctx = self.ctx
        self.job.finished_ok.connect(guarded(self, self._one_done, gone=lambda _r: ctx.library_changed.emit()))
        self.job.failed.connect(guarded(self, lambda m, d, s=src: self._one_failed(s, m, d)))
        self.job.cancelled.connect(self._cancelled)
        self.job.start()

    def _cancel(self) -> None:
        if self.job:
            self.job.cancel()

    def _one_done(self, rec: GameRecord) -> None:
        self.added.append(rec)
        self.ctx.library_changed.emit()
        self.job = None
        self._next()

    def _one_failed(self, src: Path, message: str, details: str) -> None:
        self.failures.append((src.name, message if not details else message + "\n\n" + details))
        self.job = None
        self._next()

    def _cancelled(self) -> None:
        declined = self.job is not None and isinstance(self.job.error, Declined)
        self.job = None
        if not declined:
            self.queue.clear()
        elif self.queue:        # "Don't add it" is about this game only
            self._next()
            return
        if self.added or self.failures:
            self._show_results()
        else:
            self.stack.setCurrentIndex(0)

    def _show_results(self) -> None:
        n = len(self.added)
        if n and not self.failures:
            self.res_title.setText("Added to your library")
        elif n:
            self.res_title.setText(f"{n} added, {len(self.failures)} couldn't be added")
        else:
            self.res_title.setText("The game couldn't be added" if len(self.failures) == 1 else
                                   f"The {len(self.failures)} games couldn't be added")
        for rec in self.added:
            card = Card()
            banner = ResultBanner()
            banner.show_result(*describe_result(rec))
            card.body.addWidget(banner)
            self.res_layout.insertWidget(self.res_layout.count() - 1, card)
        for name, msg in self.failures:
            card = Card()
            banner = ResultBanner()
            headline, _, rest = msg.partition("\n\n")
            banner.show_result("danger", f"“{name}” was not added", headline)
            card.body.addWidget(banner)
            if rest:
                det = QLabel(rest)
                det.setWordWrap(True)
                det.setObjectName("Muted")
                det.setVisible(False)
                tog = button("Show details", kind="Flat")
                tog.clicked.connect(lambda _=False, d=det, b=tog: (d.setVisible(not d.isVisible()),
                                                                  b.setText("Hide details" if d.isVisible() else "Show details")))
                card.body.addWidget(tog, 0, Qt.AlignmentFlag.AlignLeft)
                card.body.addWidget(det)
            self.res_layout.insertWidget(self.res_layout.count() - 1, card)
        self.stack.setCurrentIndex(2)

    def reject(self) -> None:
        if self.job is not None:
            self.job.cancel()
            return
        super().reject()

    def closeEvent(self, e) -> None:  # noqa: N802
        if self.job is not None:
            self.job.cancel()
            e.ignore()
            return
        super().closeEvent(e)
