"""Sync: plan review → progress → done screen with the safe-eject hint."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QScrollArea, QStackedWidget, QVBoxLayout, QWidget)

from rpg_pocket.core import ActionKind, SyncPlan, SyncResult, human_size, run_sync

from .context import AppContext
from .jobs import Job
from .widgets import Card, Chip, ProgressPanel, ResultBanner, SpaceBar, button, muted_label, primary_button, subtitle_label, title_label


class SyncDialog(QDialog):
    def __init__(self, ctx: AppContext, plan: SyncPlan, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.plan = plan
        self.job: Job | None = None
        self.result: SyncResult | None = None
        self.setWindowTitle("Sync with the memory stick")
        self.setMinimumSize(600, 520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(12)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)

        # page 0: plan
        page = QWidget()
        pl = QVBoxLayout(page)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(10)
        pl.addWidget(title_label("Here's what will happen"))
        pl.addWidget(subtitle_label("Nothing is removed unless you asked for it. Your saves on the memory stick are never touched."))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        il = QVBoxLayout(inner)
        il.setContentsMargins(0, 0, 6, 0)
        il.setSpacing(8)
        groups = [
            (ActionKind.LAUNCHER, "Install the game picker", "info"),
            (ActionKind.COPY, "Copy to the memory stick", "ok"),
            (ActionKind.UPDATE, "Update on the memory stick", "warn"),
            (ActionKind.REMOVE, "Remove from the memory stick", "danger"),
        ]
        for kind, heading, chip_kind in groups:
            acts = [a for a in plan.actions if a.kind == kind]
            if not acts:
                continue
            card = Card(margin=12, spacing=6)
            hrow = QHBoxLayout()
            hrow.addWidget(Chip(str(len(acts)), chip_kind))
            h = QLabel(heading)
            h.setObjectName("SectionTitle")
            hrow.addWidget(h)
            hrow.addStretch(1)
            card.body.addLayout(hrow)
            for a in acts:
                row = QHBoxLayout()
                row.addWidget(QLabel("• " + a.title), 1)
                detail = ""
                if kind in (ActionKind.COPY, ActionKind.UPDATE):
                    detail = f"{len(a.copy)} file(s), {human_size(a.bytes_to_write)}"
                    if a.old_dir is not None:
                        detail += " · moves to the new layout, saves follow"
                elif kind == ActionKind.REMOVE:
                    detail = f"frees {human_size(a.bytes_freed)} · saves stay"
                elif kind == ActionKind.LAUNCHER:
                    detail = human_size(a.bytes_to_write)
                row.addWidget(muted_label(detail))
                card.body.addLayout(row)
            il.addWidget(card)
        il.addStretch(1)
        scroll.setWidget(inner)
        pl.addWidget(scroll, 1)
        self.space = SpaceBar()
        total = ctx.card.total_bytes if ctx.card else plan.free_bytes
        self.space.set_space(plan.free_bytes, total, plan.space_needed)
        pl.addWidget(self.space)
        if not plan.fits:
            warn = QLabel("There isn't enough free space on the memory stick. Choose fewer games, or remove something first.")
            warn.setWordWrap(True)
            warn.setStyleSheet("color: palette(highlight);")
            pl.addWidget(warn)
        row = QHBoxLayout()
        cancel = button("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        row.addStretch(1)
        self.start_btn = primary_button("Start sync", "sync")
        self.start_btn.setEnabled(plan.fits and not plan.is_empty)
        self.start_btn.clicked.connect(self._start)
        row.addWidget(self.start_btn)
        pl.addLayout(row)
        self.stack.addWidget(page)

        # page 1: progress
        prog = QWidget()
        gl = QVBoxLayout(prog)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.addWidget(title_label("Syncing…"))
        gl.addWidget(subtitle_label("Please keep the PSP connected. Every file is checked after it's copied."))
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
        self.done_title = title_label("All done")
        dl.addWidget(self.done_title)
        card = Card()
        self.banner = ResultBanner()
        card.body.addWidget(self.banner)
        dl.addWidget(card)
        self.eject = Card(margin=14)
        er = QHBoxLayout()
        from . import icons, theme  # local import keeps module import light
        ic = QLabel()
        ic.setPixmap(icons.pixmap("card", 28, theme.tokens().accent))
        er.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
        self.eject_text = QLabel()
        self.eject_text.setWordWrap(True)
        er.addWidget(self.eject_text, 1)
        self.eject.body.addLayout(er)
        dl.addWidget(self.eject)
        dl.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        ok = primary_button("Done")
        ok.clicked.connect(self.accept)
        row.addWidget(ok)
        dl.addLayout(row)
        self.stack.addWidget(done)

    def _start(self) -> None:
        self.stack.setCurrentIndex(1)
        self.progress.reset()
        self.job = Job(run_sync, self.plan)
        self.job.progress.connect(self.progress.update_progress)
        self.job.finished_ok.connect(self._done)
        self.job.failed.connect(self._failed)
        self.job.start()

    def _done(self, result: SyncResult) -> None:
        self.job = None
        self.result = result
        n = len(result.done)
        if result.cancelled:
            self.done_title.setText("Sync stopped")
            self.banner.show_result("warn", "The sync was stopped",
                                    f"{n} step(s) finished before stopping. Anything half-copied shows as "
                                    "“needs update” and will be fixed by the next sync.")
        elif result.failed:
            self.done_title.setText("Finished, with problems")
            self.banner.show_result("warn", f"{n} done, {len(result.failed)} failed",
                                    "\n".join(f"• {t}: {m}" for t, m in result.failed.items()))
        else:
            self.done_title.setText("All done")
            self.banner.show_result("ok", "Your PSP is up to date", f"{n} change(s) were made on the memory stick.")
        self.eject_text.setText(result.eject_hint)
        self.stack.setCurrentIndex(2)
        self.ctx.refresh_card()

    def _failed(self, msg: str, details: str) -> None:
        self.job = None
        self.done_title.setText("The sync couldn't run")
        self.banner.show_result("danger", msg, details)
        self.eject_text.setText("Nothing was changed on the memory stick.")
        self.stack.setCurrentIndex(2)
        self.ctx.refresh_card()

    def reject(self) -> None:
        if self.job is not None:
            self.job.cancel()
            return
        super().reject()
