"""Update dialog: what's new for the app and the PSP player; the player update downloads on request."""
from __future__ import annotations

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout, QWidget

from pspurp.core import APP_VERSION, UpdateCheck, download_engine_update

from .context import AppContext
from .jobs import Job, guarded
from .widgets import (Card, ProgressPanel, ResultBanner, button, muted_label, primary_button, dialog_layout, scrolling_page, section_label,
                      subtitle_label, title_label)
from .widgets import dialog_footer, dialog_header


class UpdatesDialog(QDialog):
    def __init__(self, ctx: AppContext, check: UpdateCheck, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.check = check
        self.job: Job | None = None
        self.setWindowTitle("Updates")
        self.setMinimumSize(560, 360)
        outer = dialog_layout(self)
        content = QWidget()
        lay = QVBoxLayout(content)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        if check.error:
            lay.addLayout(dialog_header("Couldn't check for updates", check.error))
        elif not check.app and not check.engine:
            lay.addLayout(dialog_header("You're up to date",
                                        f"PSPURP {APP_VERSION} is the newest version, and the PSP player is current."))
        else:
            self.title = title_label("Updates available")
            self.subtitle = subtitle_label(f"You have PSPURP {APP_VERSION}. Each update below says what it changes; "
                                           "nothing is installed until you pick it.")
            lay.addLayout(dialog_header(self.title, self.subtitle))
        if check.app:
            card = Card()
            card.body.addWidget(section_label(f"New version of PSPURP: {check.app.name or check.app.tag}"))
            card.body.addWidget(muted_label(f"You have {APP_VERSION}."))
            notes = QPlainTextEdit(check.app.notes.strip() or "No release notes.")
            notes.setReadOnly(True)
            notes.setMaximumHeight(140)
            card.body.addWidget(notes)
            row = QHBoxLayout()
            dl = check.app_download
            b = primary_button("Download the new version", "download")
            url = dl.url if dl else check.app.page_url
            b.clicked.connect(lambda: (self._backup_first(), QDesktopServices.openUrl(QUrl(url))))
            row.addWidget(b)
            row.addWidget(muted_label("Opens in your browser. Install it like the first time; your library stays."), 1)
            card.body.addLayout(row)
            lay.addWidget(card)
        if check.engine:
            card = Card()
            card.body.addWidget(section_label(f"PSP player update: {check.engine.name or check.engine.tag}"))
            card.body.addWidget(muted_label("The player is the part that runs your games on the PSP. After updating, games already on the "
                                            "memory stick show as “needs update”; the next sync refreshes them."))
            notes = QPlainTextEdit(check.engine.notes.strip() or "No release notes.")
            notes.setReadOnly(True)
            notes.setMaximumHeight(120)
            card.body.addWidget(notes)
            self.engine_btn = primary_button("Update the player", "download")
            self.engine_btn.clicked.connect(self._download_engine)
            card.body.addWidget(self.engine_btn, 0, Qt.AlignmentFlag.AlignLeft)
            self.engine_progress = ProgressPanel()
            self.engine_progress.setVisible(False)
            self.engine_progress.cancel_requested.connect(lambda: self.job and self.job.cancel())
            card.body.addWidget(self.engine_progress)
            self.engine_result = ResultBanner()
            self.engine_result.setVisible(False)
            card.body.addWidget(self.engine_result)
            lay.addWidget(card)
        lay.addStretch(1)
        close = button("Close")
        close.clicked.connect(self.accept)
        outer.addWidget(scrolling_page(content, dialog_footer(cancel=close)), 1)
        if check.app or check.engine:
            self.resize(640, 600)

    def _backup_first(self) -> None:
        """Always one settings & progress backup before an update is applied (Settings → Backups)."""
        from pspurp.core import backup
        backup.backup_before_update(self.ctx.settings, backup.Places.current(self.ctx.library.root))

    def _download_engine(self) -> None:
        self._backup_first()
        self.engine_btn.setEnabled(False)
        self.engine_progress.setVisible(True)
        self.engine_progress.reset()
        self.job = Job(download_engine_update, self.check.engine)
        self.job.progress.connect(self.engine_progress.update_progress)
        ctx = self.ctx   # an engine that arrived after the dialog went still marks the PSP's games
        self.job.finished_ok.connect(guarded(self, self._engine_done, gone=lambda _p: ctx.engine_changed.emit()))
        self.job.failed.connect(self._engine_failed)
        self.job.cancelled.connect(guarded(self, lambda: (self.engine_progress.setVisible(False),
                                                          self.engine_btn.setEnabled(True))))
        self.job.start()

    def _engine_done(self, _path) -> None:
        self.job = None
        self.engine_progress.setVisible(False)
        self.engine_btn.setVisible(False)        # done: no dead "Update the player" button under the result
        if not self.check.app:                   # the player was the only update
            self.title.setText("You're up to date")
            self.subtitle.setText(f"PSPURP {APP_VERSION} is the newest version, and the PSP player is current.")
        self.engine_result.setVisible(True)
        self.engine_result.show_result("ok", "Player updated", "Games on your memory stick now show as “needs update”. "
                                       "Run Sync to refresh them.")
        self.ctx.engine_changed.emit()

    def _engine_failed(self, msg: str, details: str) -> None:
        self.job = None
        self.engine_progress.setVisible(False)
        self.engine_btn.setEnabled(True)
        self.engine_result.setVisible(True)
        self.engine_result.show_result("danger", msg, details)
