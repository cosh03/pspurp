"""Automatic itch.io matching in the background (core/itch_automatch.py): the runner, the notice strip under
the pages ("Linked 3 games to their itch.io pages") and the Review dialog with Undo per game."""
from __future__ import annotations

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget)

from pspurp.core import itch_automatch as am
from pspurp.core.itch import ItchClient

from .context import AppContext
from .jobs import Job
from .widgets import Card, Chip, button, muted_label, primary_button, show_error


class AutoMatcher(QObject):
    """Runs one throttled pass over the unmatched games a little after start-up, again when games are added or
    the player signs in to itch.io. Signed out: nothing happens (itch search needs the sign-in)."""

    START_DELAY_MS = 8000

    def __init__(self, ctx: AppContext, notice: "AutoMatchNotice", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.notice = ctx, notice
        self.job: Job | None = None
        self.delay = am.DELAY
        self._again = QTimer(self)
        self._again.setSingleShot(True)
        self._again.setInterval(60_000)
        self._again.timeout.connect(self.start)
        ctx.library_changed.connect(self._maybe_later)
        ctx.itch_changed.connect(lambda: self._again.start(5000))

    def schedule(self) -> None:
        QTimer.singleShot(self.START_DELAY_MS, self.start)

    def _maybe_later(self) -> None:
        if self.job is None and not self._again.isActive():
            self._again.start()

    def start(self) -> None:
        if self.job is not None or not self.ctx.itch_token:
            return
        lib = self.ctx.library
        try:
            cands = am.candidates(lib)
        except RuntimeError:
            return
        if not cands:
            return
        job = Job(self._work, lib, cands, self.ctx.itch_token, self.ctx.itch_http, self.delay)
        job.finished_ok.connect(lambda res, lib=lib: self._done(lib, res))
        job.failed.connect(lambda *_: setattr(self, "job", None))
        job.cancelled.connect(lambda: setattr(self, "job", None))
        self.job = job
        job.start()

    @staticmethod
    def _work(lib, cands, token, http, delay, progress=None, cancel=None):
        th = am.ThrottledHttp(http, delay, cancel=cancel)
        return am.find_matches(lib, cands, ItchClient(token, th), th, progress, cancel)

    def _done(self, lib, found) -> None:
        self.job = None
        if lib is not self.ctx.library:
            return
        linked = am.apply_matches(lib, found)
        if linked:
            self.ctx.library_changed.emit()
            self.notice.show_linked(len(linked))

    def stop(self) -> None:
        if self.job is not None:
            self.job.cancel()


class AutoMatchNotice(QWidget):
    """One line under the pages; never blocks anything."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        lay = QHBoxLayout(self)
        lay.setContentsMargins(28, 6, 28, 8)
        lay.setSpacing(10)
        lay.addWidget(Chip("ITCH.IO", "info"), 0, Qt.AlignmentFlag.AlignVCenter)
        self.text = muted_label("")
        lay.addWidget(self.text, 1)
        self.review_btn = button("Review…")
        self.review_btn.clicked.connect(self.review)
        lay.addWidget(self.review_btn)
        close = button("", "cross", kind="Flat")
        close.setToolTip("Hide this note")
        close.setFixedWidth(34)
        close.clicked.connect(self.hide)
        lay.addWidget(close)
        self.hide()

    def show_linked(self, n: int) -> None:
        self.text.setText(f"Linked {n} game{'' if n == 1 else 's'} to {'its' if n == 1 else 'their'} itch.io "
                          f"page{'' if n == 1 else 's'}. Review to undo any that are wrong.")
        self.show()

    def review(self) -> None:
        ReviewDialog(self.ctx, self.window()).exec()
        if not am.auto_linked(self.ctx.library):
            self.hide()


class ReviewDialog(QDialog):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.setWindowTitle("Games linked to itch.io")
        self.resize(640, 420)
        lay = QVBoxLayout(self)
        lay.addWidget(muted_label("PSPURP found these games on itch.io by their exact name and engine. Undo takes "
                                  "the link off, puts the old cover back and doesn't try that game again."))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.body = QWidget()
        self.rows = QVBoxLayout(self.body)
        self.rows.setSpacing(8)
        scroll.setWidget(self.body)
        lay.addWidget(scroll, 1)
        foot = QHBoxLayout()
        foot.addStretch(1)
        ok = primary_button("Done")
        ok.clicked.connect(self.accept)
        foot.addWidget(ok)
        lay.addLayout(foot)
        self.fill()

    def fill(self) -> None:
        while self.rows.count():
            it = self.rows.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        recs = am.auto_linked(self.ctx.library)
        if not recs:
            self.rows.addWidget(muted_label("Nothing left to review."))
        for rec in recs:
            card = Card(margin=10)
            row = QHBoxLayout()
            col = QVBoxLayout()
            t = QLabel(rec.title)
            t.setStyleSheet("font-weight: 600;")
            col.addWidget(t)
            u = rec.itch_auto.get("undo") or {}
            col.addWidget(muted_label(rec.itch_url + ("  ·  itch cover" if u.get("cover") else "")))
            row.addLayout(col, 1)
            keep = button("Keep")
            keep.setToolTip("It's right: stop offering Undo for it")
            keep.clicked.connect(lambda _c=False, gid=rec.id: self._act(am.keep, gid))
            row.addWidget(keep)
            undo = button("Undo", "cross")
            undo.clicked.connect(lambda _c=False, gid=rec.id: self._act(am.undo, gid))
            row.addWidget(undo)
            card.body.addLayout(row)
            self.rows.addWidget(card)
        self.rows.addStretch(1)

    def _act(self, fn, gid: str) -> None:
        try:
            fn(self.ctx.library, gid)
        except Exception as e:  # noqa: BLE001
            show_error(self, "That didn't work.", str(e))
        self.ctx.library_changed.emit()
        self.fill()
