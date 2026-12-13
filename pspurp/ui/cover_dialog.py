"""Change cover…: the game's itch.io cover, a screenshot from its itch page, or a picture file from the PC.

The choice becomes the XMB icon (ICON0), the background (PIC1) and the launcher cover; the branded EBOOT changes, so
the next sync carries it to the PSP."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QListView, QListWidget, QListWidgetItem,
                               QWidget)

from pspurp.core import itch
from pspurp.core import covers

from .context import AppContext
from .jobs import Job
from .widgets import button, dialog_layout, primary_button, show_error, title_label

IMAGE_FILTER = "Pictures (*.png *.jpg *.jpeg *.bmp *.gif *.webp);;All files (*)"
THUMB = QSize(200, 160)


@dataclass
class CoverChoices:
    cover_url: str = ""
    screenshots: list = field(default_factory=list)
    files: dict = field(default_factory=dict)      # url -> cached file
    matched: object = None                          # ItchGame found by title search (not linked yet)
    note: str = ""


def load_choices(itch_url: str, rec, client, http, game_root: Optional[Path], progress=None, cancel=None) -> CoverChoices:
    """Worker thread: the itch page's cover + screenshots (matching the game first when it has no page)."""
    out = CoverChoices()
    url = itch_url
    if not url and client is not None:
        m = covers.find_itch_match(rec, client, http, game_root)
        if m is not None:
            out.matched, url = m[0], m[0].url
            out.note = f"Found on itch.io: {url}"
        else:
            out.note = "No itch.io page matched this game for sure. Pick a picture file instead."
    elif not url:
        out.note = "Sign in to itch.io (Discover) to look for this game's page, or pick a picture file."
    if not url:
        return out
    out.cover_url, out.screenshots = covers.itch_pictures(url, http)
    for u in [out.cover_url] + out.screenshots:
        if u:
            p = itch.cached_cover(u, http)
            if p is not None:
                out.files[u] = p
    return out


class CoverDialog(QDialog):
    def __init__(self, ctx: AppContext, game_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.gid = ctx, game_id
        self.rec = ctx.library.get(game_id)
        self.choices: Optional[CoverChoices] = None
        self.setWindowTitle(f"Change cover – {self.rec.title}")
        self.resize(720, 480)
        lay = dialog_layout(self)
        lay.addWidget(title_label("Change cover"))
        self.info = QLabel("Looking at the game's itch.io page…" if (self.rec.itch_url or ctx.itch_signed_in)
                           else "Pick a picture file for the cover.")
        self.info.setWordWrap(True)
        lay.addWidget(self.info)
        self.grid = QListWidget()
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setIconSize(THUMB)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setSpacing(8)
        self.grid.itemDoubleClicked.connect(lambda _i: self._use_selected())
        lay.addWidget(self.grid, 1)
        row = QHBoxLayout()
        self.file_btn = button("Choose a picture file…")
        self.file_btn.clicked.connect(self._choose_file)
        row.addWidget(self.file_btn)
        row.addStretch(1)
        cancel = button("Cancel")
        cancel.clicked.connect(self.reject)
        self.use_btn = primary_button("Use this picture")
        self.use_btn.setEnabled(False)
        self.use_btn.clicked.connect(self._use_selected)
        self.grid.currentItemChanged.connect(lambda cur, _p: self.use_btn.setEnabled(cur is not None))
        row.addWidget(cancel)
        row.addWidget(self.use_btn)
        lay.addLayout(row)
        self.job: Optional[Job] = None
        if self.rec.itch_url or ctx.itch_signed_in:
            gdir = ctx.library.game_dir(game_id)
            root = gdir / "game" if self.rec.system == "love" else gdir
            self.job = Job(load_choices, self.rec.itch_url, self.rec, ctx.itch_client(), ctx.itch_http, root)
            self.job.finished_ok.connect(self._loaded)
            self.job.failed.connect(self._failed)      # bound: disconnected with the dialog
            self.job.start()

    def _loaded(self, ch: CoverChoices) -> None:
        self.choices = ch
        for i, u in enumerate([ch.cover_url] + ch.screenshots):
            p = ch.files.get(u)
            if not u or p is None:
                continue
            pm = QPixmap(str(p))
            if pm.isNull():
                continue
            label = "itch.io cover" if (i == 0 and u == ch.cover_url) else f"Screenshot {i}"
            it = QListWidgetItem(QIcon(pm.scaled(THUMB, Qt.AspectRatioMode.KeepAspectRatio,
                                                 Qt.TransformationMode.SmoothTransformation)), label)
            it.setData(Qt.ItemDataRole.UserRole, u)
            self.grid.addItem(it)
        listed = [u for u in [ch.cover_url] + ch.screenshots if u]
        if self.grid.count():
            state = "Pick the itch.io cover or a screenshot, or a picture file."
        elif listed:   # the page has pictures, but none could be downloaded (offline, blocked) or opened
            state = "The itch.io page's pictures couldn't be downloaded. Pick a picture file, or try again later."
        else:
            state = "This itch.io page has no pictures. Pick a picture file."
        # the note says why there is no page ("sign in", "no match"); a found page still needs the state
        self.info.setText(ch.note if ch.note and not listed and ch.matched is None
                          else (f"{ch.note} {state}" if ch.note else state))
        if self.grid.count():
            self.grid.setCurrentRow(0)

    def _failed(self, message: str, _details: str = "") -> None:
        # the reason is a sentence of its own ("Couldn't reach itch.io. Check …"), not a bracketed aside
        reason = message.strip()
        if reason and reason[-1] not in ".!?…":
            reason += "."
        self.info.setText(" ".join(p for p in ("The itch.io page couldn't be read.", reason,
                                               "You can still pick a picture file.") if p))

    def _link_match(self) -> None:
        if self.choices is not None and self.choices.matched is not None and not self.rec.itch_url:
            covers.link_to_itch(self.ctx.library, self.rec, self.choices.matched)

    def _done(self) -> None:
        self.ctx.library_changed.emit()
        self.accept()

    def _use_selected(self) -> None:
        it = self.grid.currentItem()
        if it is None or self.choices is None:
            return
        url = it.data(Qt.ItemDataRole.UserRole)
        src = self.choices.files.get(url)
        try:
            self._link_match()
            body = Path(src).read_bytes()
            name = "cover" if url == self.choices.cover_url else "cover-screenshot"
            dest = covers.save_cover_bytes(self.ctx.library, self.rec, body, name)
            covers.use_picture(self.ctx.library, self.rec, dest)
        except Exception as e:  # noqa: BLE001 - shown to the user
            show_error(self, "That picture couldn't be used.", str(e))
            return
        self._done()

    def _choose_file(self) -> None:
        f, _ = QFileDialog.getOpenFileName(self, "Choose a picture", "", IMAGE_FILTER)
        if not f:
            return
        try:
            covers.apply_local_picture(self.ctx.library, self.rec, Path(f))
        except Exception as e:  # noqa: BLE001
            show_error(self, "That picture couldn't be used.", str(e))
            return
        self._done()

    def done(self, r: int) -> None:  # noqa: D401 - stop the lookup when the dialog goes away
        if self.job is not None and self.job.isRunning():
            self.job.cancel()
        super().done(r)
