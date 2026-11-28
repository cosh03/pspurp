"""Discover page: browse itch.io game lists, see a game's details, sign in, download and add to the library.

All network work runs on ``Job`` threads; cover pictures load through a small thread pool (4 at a time)
and are cached on disk by the core. Tests pass a fake ``http`` through ``AppContext.itch_http``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from PySide6.QtCore import (QAbstractListModel, QModelIndex, QObject, QRect, QRunnable, QSize, QSortFilterProxyModel, Qt,
                            QThreadPool, QUrl, Signal)
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListView, QListWidget,
                               QListWidgetItem, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSplitter,
                               QStackedWidget, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget)

from rpg_pocket.core import GameRecord, ItchAuthError, ItchGame, human_size, itch

from . import icons, theme
from .add_game import describe_result
from .context import AppContext
from .jobs import Job
from .widgets import (Card, Chip, EmptyState, ProgressPanel, ResultBanner, button, chip_colors, muted_label,
                      primary_button, show_error, show_info, subtitle_label, title_label)

ROLE_GAME = Qt.ItemDataRole.UserRole + 1
OWNED_KEY = "owned"
NOT_SET_UP = ("itch.io sign-in isn't set up in this build yet. You can still browse the lists and open any game on "
              "itch.io in your browser.")


def open_url(url: str) -> None:
    if url:
        QDesktopServices.openUrl(QUrl(url))


def set_empty_text(empty: EmptyState, text: str) -> None:
    lb = empty.findChild(QLabel, "Subtitle")
    if lb is not None:
        lb.setText(text)
        lb.setMinimumHeight(max(lb.heightForWidth(400), 0))


# ---------------------------------------------------------------- covers
class _CoverTask(QRunnable):
    def __init__(self, loader: "CoverLoader", url: str) -> None:
        super().__init__()
        self.loader, self.url = loader, url
        self.setAutoDelete(True)

    def run(self) -> None:
        path = itch.cached_cover(self.url, self.loader.http)
        self.loader.loaded.emit(self.url, str(path) if path else "")


class CoverLoader(QObject):
    """Fetches cover pictures a few at a time; ``loaded(url, path)`` arrives on the UI thread."""

    loaded = Signal(str, str)

    def __init__(self, http, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.http = http
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(itch.COVER_WORKERS)
        self.pending: set[str] = set()
        self.loaded.connect(lambda url, _p: self.pending.discard(url))

    def request(self, url: str) -> None:
        if url and url not in self.pending:
            self.pending.add(url)
            self.pool.start(_CoverTask(self, url))


# ---------------------------------------------------------------- model + delegate
class GamesModel(QAbstractListModel):
    def __init__(self, ctx: AppContext, covers: CoverLoader) -> None:
        super().__init__()
        self.ctx = ctx
        self.covers = covers
        self.games: list[ItchGame] = []
        self.pixmaps: dict[str, QPixmap] = {}
        self.failed: set[str] = set()
        self.in_library: dict[str, GameRecord] = {}
        covers.loaded.connect(self._cover_loaded)
        ctx.library_changed.connect(self.refresh_library_marks)

    def set_games(self, games: list[ItchGame]) -> None:
        self.beginResetModel()
        self.games = list(games)
        self.endResetModel()
        self.refresh_library_marks()
        for g in self.games:
            self._ensure_cover(g.cover_url)

    def append_games(self, games: list[ItchGame]) -> None:
        if not games:
            return
        start = len(self.games)
        self.beginInsertRows(QModelIndex(), start, start + len(games) - 1)
        self.games += list(games)
        self.endInsertRows()
        self.refresh_library_marks()
        for g in games:
            self._ensure_cover(g.cover_url)

    def refresh_library_marks(self) -> None:
        try:
            recs = self.ctx.library.games()
        except RuntimeError:
            return
        by_url = {(r.itch_url or "").rstrip("/").lower(): r for r in recs if r.itch_url}
        self.in_library = {g.url: by_url[g.url.rstrip("/").lower()] for g in self.games
                           if g.url.rstrip("/").lower() in by_url}
        if self.games:
            self.dataChanged.emit(self.index(0), self.index(len(self.games) - 1))

    def library_record(self, game: ItchGame) -> Optional[GameRecord]:
        return self.in_library.get(game.url)

    def _ensure_cover(self, url: str) -> None:
        if url and url not in self.pixmaps and url not in self.failed:
            self.covers.request(url)

    def _cover_loaded(self, url: str, path: str) -> None:
        pm = QPixmap(path) if path else QPixmap()
        if pm.isNull():
            self.failed.add(url)
        else:
            self.pixmaps[url] = pm
        for i, g in enumerate(self.games):
            if g.cover_url == url:
                self.dataChanged.emit(self.index(i), self.index(i))

    def cover_for(self, game: ItchGame) -> Optional[QPixmap]:
        return self.pixmaps.get(game.cover_url)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.games)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        g = self.games[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return g.title
        if role == ROLE_GAME:
            return g
        if role == Qt.ItemDataRole.ToolTipRole:
            bits = [g.title, f"by {g.author}" if g.author else "", g.price_label, g.availability]
            return "\n".join(b for b in bits if b)
        return None


class GamesFilter(QSortFilterProxyModel):
    """Matches the search text against title, author and description."""

    def __init__(self) -> None:
        super().__init__()
        self.text = ""

    def set_text(self, text: str) -> None:
        if hasattr(self, "beginFilterChange"):   # Qt 6.9+
            self.beginFilterChange()
            self.text = text.strip().lower()
            self.endFilterChange()
        else:
            self.text = text.strip().lower()
            self.invalidateFilter()

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:  # noqa: N802
        if not self.text:
            return True
        g: ItchGame = self.sourceModel().index(row, 0, parent).data(ROLE_GAME)
        hay = f"{g.title} {g.author} {g.description}".lower()
        return all(w in hay for w in self.text.split())


class GameCardDelegate(QStyledItemDelegate):
    GRID = QSize(206, 240)
    COVER = QSize(182, 144)   # itch covers are 315x250

    def __init__(self, model: GamesModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model = model

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        return self.GRID

    def paint(self, p: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        g: ItchGame = index.data(ROLE_GAME)
        t = theme.tokens()
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = option.rect.adjusted(6, 6, -6, -6)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        p.setPen(QPen(QColor(t.accent if selected else t.border), 1))
        p.setBrush(QColor(t.accent_soft if selected else (t.surface_alt if hover else t.surface)))
        p.drawRoundedRect(r, 10, 10)
        dim = not g.has_windows
        if dim:
            p.setOpacity(0.55)
        cr = QRect(r.x() + 12, r.y() + 12, self.COVER.width(), self.COVER.height())
        self._draw_cover(p, self.model.cover_for(g), cr, t)
        p.setOpacity(1.0 if not dim else 0.7)
        font = QFont(option.font)
        font.setPointSizeF(option.font.pointSizeF() + 0.5)
        font.setBold(True)
        p.setFont(font)
        fm = QFontMetrics(font)
        p.setPen(QColor(t.text))
        p.drawText(QRect(r.x() + 12, cr.bottom() + 9, r.width() - 24, fm.height()), Qt.AlignmentFlag.AlignLeft,
                   fm.elidedText(g.title, Qt.TextElideMode.ElideRight, r.width() - 24))
        sub = QFont(option.font)
        sub.setPointSizeF(option.font.pointSizeF() - 1)
        p.setFont(sub)
        p.setPen(QColor(t.text_muted))
        sfm = QFontMetrics(sub)
        p.drawText(QRect(r.x() + 12, cr.bottom() + 9 + fm.height() + 1, r.width() - 24, sfm.height()),
                   Qt.AlignmentFlag.AlignLeft, sfm.elidedText(f"by {g.author}" if g.author else "", Qt.TextElideMode.ElideRight, r.width() - 24))
        p.setOpacity(1.0)
        cy = r.bottom() - 27
        x = r.x() + 12
        chips = []
        if dim:
            chips.append((g.availability, "neutral"))
        else:
            chips.append((g.price_label, "ok" if g.is_free else "accent"))
            if self.model.library_record(g) is not None:
                chips.append(("In your library", "info"))
            elif g.owned and not g.is_free:
                chips.append(("You own this", "info"))
        for text, kind in chips:
            x += self._chip(p, x, cy, text, kind, option.font, r.right() - x) + 6
        p.restore()

    @staticmethod
    def _chip(p: QPainter, x: int, y: int, text: str, kind: str, font: QFont, max_w: int) -> int:
        fg, bg = chip_colors(kind)
        f = QFont(font)
        f.setPointSizeF(max(7.5, font.pointSizeF() - 1.5))
        f.setBold(True)
        p.setFont(f)
        fm = p.fontMetrics()
        text = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(max_w - 16, 20))
        w = fm.horizontalAdvance(text) + 16
        h = fm.height() + 4
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(bg))
        p.drawRoundedRect(x, y, w, h, h / 2, h / 2)
        p.setPen(QColor(fg))
        p.drawText(x, y, w, h, Qt.AlignmentFlag.AlignCenter, text)
        return w

    @staticmethod
    def _draw_cover(p: QPainter, pm: Optional[QPixmap], rect: QRect, t: theme.Tokens) -> None:
        path = QPainterPath()
        path.addRoundedRect(rect, 7, 7)
        p.save()
        p.setClipPath(path)
        p.fillRect(rect, QColor(t.surface_alt))
        if pm is not None and not pm.isNull():
            scaled = pm.scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                               Qt.TransformationMode.SmoothTransformation)
            p.drawPixmap(rect.x() + (rect.width() - scaled.width()) // 2, rect.y() + (rect.height() - scaled.height()) // 2, scaled)
        else:
            ic = icons.pixmap("image", 28, t.border)
            p.drawPixmap(rect.center().x() - 14, rect.center().y() - 14, ic)
        p.restore()


# ---------------------------------------------------------------- sign-in controls
class ItchAccountBar(QWidget):
    """"Sign in to itch.io" / "Signed in as … · Sign out", shared by Discover and Settings.

    The sign-in itself: bind a loopback callback server, open the system browser on itch's sign-in page,
    wait on a worker Job for the redirect, exchange the code, keep the token (core.itch).
    """

    def __init__(self, ctx: AppContext, compact: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.icon = QLabel()
        self.icon.setPixmap(icons.pixmap("user", 18, theme.tokens().text_muted))
        self.who = QLabel("")
        self.who.setObjectName("Muted")
        self.sign_in = primary_button("Sign in to itch.io") if not compact else button("Sign in to itch.io", "user")
        self.sign_in.clicked.connect(self.start_login)
        self.sign_out = button("Sign out", "logout", kind="Flat")
        self.sign_out.clicked.connect(self.logout)
        self.cancel = button("Cancel")
        self.cancel.clicked.connect(self.cancel_login)
        for w in (self.icon, self.who, self.sign_in, self.sign_out, self.cancel):
            lay.addWidget(w)
        lay.addStretch(1)
        ctx.itch_changed.connect(self.refresh)
        self.refresh()

    # --- state --------------------------------------------------------------
    def refresh(self) -> None:
        job = getattr(self.ctx, "itch_login_job", None)
        busy = job is not None
        signed = self.ctx.itch_signed_in
        self.sign_in.setVisible(not signed and not busy)
        self.sign_out.setVisible(signed and not busy)
        self.cancel.setVisible(busy)
        self.icon.setVisible(signed or busy)
        if busy:
            self.who.setText("Finish signing in in your browser…")
        elif signed:
            u = self.ctx.itch_user
            self.who.setText(f"Signed in as {u.name}" if u else "Signed in to itch.io")
        else:
            self.who.setText("")
        self.who.setVisible(bool(self.who.text()))

    # --- login --------------------------------------------------------------
    def start_login(self) -> None:
        if getattr(self.ctx, "itch_login_job", None) is not None:
            return
        if not itch.login_available():
            show_info(self, "Sign-in not available yet", NOT_SET_UP)
            return
        try:
            server = itch.CallbackServer()
            req = itch.new_auth_request(server.port)
        except (itch.ItchError, OSError) as e:
            show_error(self, str(e) if isinstance(e, itch.ItchError) else "Couldn't start the sign-in on this computer.")
            return
        self._server = server
        open_url(req.url)
        job = Job(itch.finish_login, server, req, http=self.ctx.itch_http)
        self.ctx.itch_login_job = job
        job.finished_ok.connect(self._logged_in)
        job.failed.connect(self._login_failed)
        job.cancelled.connect(self._login_ended)
        job.start()
        self.ctx.itch_changed.emit()

    def cancel_login(self) -> None:
        job = getattr(self.ctx, "itch_login_job", None)
        if job is not None:
            job.cancel()

    def _login_ended(self) -> None:
        self.ctx.itch_login_job = None
        self.ctx.itch_changed.emit()

    def _logged_in(self, user) -> None:
        self.ctx.itch_login_job = None
        self.ctx.itch_signed_in_as(itch.load_token() or "", user)

    def _login_failed(self, message: str, details: str) -> None:
        self._login_ended()
        show_error(self, message, details, title="Sign-in didn't finish")

    # --- logout -------------------------------------------------------------
    def logout(self) -> None:
        token = self.ctx.itch_token
        self.ctx.itch_signed_out()
        if token:
            # best effort, off the UI thread; the token file is already gone
            Job(itch.revoke_token, token, http=self.ctx.itch_http, with_progress=False).start()


# ---------------------------------------------------------------- details panel
class PickUploadDialog(QDialog):
    """When a game offers several Windows downloads, let the user choose one."""

    def __init__(self, uploads: list[itch.Upload], title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Which file?")
        self.setMinimumWidth(460)
        self.choice: Optional[itch.Upload] = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(12)
        lay.addWidget(title_label("Which file should RPG Pocket use?"))
        lay.addWidget(subtitle_label(f"“{title}” comes with more than one download. Pick the full Windows version "
                                     "of the game (the first one is usually right)."))
        self.list = QListWidget()
        for u in uploads:
            it = QListWidgetItem(f"{u.label}" + (f"  ·  {human_size(u.size)}" if u.size else "") + ("  ·  demo" if u.demo else ""))
            it.setData(Qt.ItemDataRole.UserRole, u)
            self.list.addItem(it)
        self.list.setCurrentRow(0)
        self.list.itemDoubleClicked.connect(lambda _i: self.accept())
        lay.addWidget(self.list)
        row = QHBoxLayout()
        row.addStretch(1)
        c = button("Cancel")
        c.clicked.connect(self.reject)
        row.addWidget(c)
        ok = primary_button("Download this one", "download")
        ok.clicked.connect(self.accept)
        row.addWidget(ok)
        lay.addLayout(row)

    def accept(self) -> None:
        it = self.list.currentItem()
        self.choice = it.data(Qt.ItemDataRole.UserRole) if it else None
        super().accept()


class GameDetails(QWidget):
    """Right-hand panel: cover, description, price, links, Download & add with progress."""

    sign_in_requested = Signal()

    def __init__(self, ctx: AppContext, model: GamesModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.model = model
        self.game: Optional[ItchGame] = None
        self.job: Job | None = None
        self.setMinimumWidth(320)
        self.setMaximumWidth(380)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.card = Card(margin=18, spacing=10)
        outer.addWidget(self.card)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 0, 4, 0)
        lay.setSpacing(10)
        scroll.setWidget(inner)
        self.card.body.addWidget(scroll)

        self.cover = QLabel()
        self.cover.setFixedHeight(230)
        self.cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover.setStyleSheet(f"background: {theme.tokens().surface_alt}; border-radius: 8px;")
        lay.addWidget(self.cover)
        self.title = QLabel()
        self.title.setObjectName("SectionTitle")
        self.title.setWordWrap(True)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.title)
        self.author = muted_label("")
        lay.addWidget(self.author)
        chips = QHBoxLayout()
        chips.setSpacing(6)
        self.price_chip = Chip()
        self.state_chip = Chip()
        chips.addWidget(self.price_chip)
        chips.addWidget(self.state_chip)
        chips.addStretch(1)
        lay.addLayout(chips)
        self.sale = muted_label("")
        lay.addWidget(self.sale)
        self.desc = QLabel()
        self.desc.setWordWrap(True)
        self.desc.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.desc)
        self.note = muted_label("")
        lay.addWidget(self.note)

        self.primary = primary_button("Download && add", "download")
        self.primary.clicked.connect(self._primary_clicked)
        lay.addWidget(self.primary)
        self.progress = ProgressPanel(cancellable=True)
        self.progress.cancel_requested.connect(self._cancel)
        self.progress.setVisible(False)
        lay.addWidget(self.progress)
        self.banner = ResultBanner()
        self.banner.setVisible(False)
        lay.addWidget(self.banner)
        self.open_btn = button("Open on itch.io", "external")
        self.open_btn.clicked.connect(lambda: open_url(self.game.url if self.game else ""))
        lay.addWidget(self.open_btn)
        self.support_btn = button("Support the developer", "heart")
        self.support_btn.setToolTip("Opens the game's itch.io page where you can leave a tip.")
        self.support_btn.clicked.connect(lambda: open_url(self.game.url.rstrip("/") + "/purchase" if self.game else ""))
        lay.addWidget(self.support_btn)
        lay.addStretch(1)
        ctx.itch_changed.connect(self._refresh_actions)
        ctx.library_changed.connect(self._refresh_actions)

    # --- showing a game -----------------------------------------------------
    def show_game(self, game: Optional[ItchGame]) -> None:
        if self.job is not None and game is not self.game:
            return   # keep the panel on the game being downloaded
        self.game = game
        self.setVisible(game is not None)
        if game is None:
            return
        self.banner.setVisible(False)
        self.title.setText(game.title)
        self.author.setText(f"by {game.author}" if game.author else "")
        self.author.setVisible(bool(game.author))
        self.price_chip.set(game.price_label, "ok" if game.is_free else "accent")
        if game.discount_percent and game.full_price_text:
            self.sale.setText(f"On sale: {game.discount_percent}% off, normally {game.full_price_text}.")
        else:
            self.sale.setText("")
        self.sale.setVisible(bool(self.sale.text()))
        self.desc.setText(game.description or "No description on itch.io.")
        self.update_cover()
        self._refresh_actions()

    def update_cover(self) -> None:
        if self.game is None:
            return
        pm = self.model.cover_for(self.game)
        if pm is None or pm.isNull():
            self.cover.setPixmap(icons.pixmap("image", 36, theme.tokens().border))
            return
        w = max(self.width() - 44, 260)
        self.cover.setPixmap(pm.scaled(QSize(w, 230), Qt.AspectRatioMode.KeepAspectRatio,
                                       Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self.update_cover()

    def _refresh_actions(self) -> None:
        g = self.game
        if g is None:
            return
        rec = self.model.library_record(g)
        signed = self.ctx.itch_signed_in
        busy = self.job is not None
        self.support_btn.setVisible(g.is_free and g.can_be_bought)
        self.state_chip.setVisible(False)
        self.note.setText("")
        self.primary.setVisible(not busy)
        self.primary.setEnabled(True)
        if rec is not None:
            self.state_chip.set("In your library", "info")
            self.state_chip.setVisible(True)
            self.primary.setText("Already in your library")
            self.primary.setEnabled(False)
        elif not g.has_windows:
            self.state_chip.set(g.availability, "neutral")
            self.state_chip.setVisible(True)
            self.note.setText(("This game only plays in a web browser" if g.browser_only else
                               "This game has no Windows download") + ", so RPG Pocket can't prepare it for the PSP.")
            self.primary.setVisible(False)
        elif not g.is_free and not g.owned:
            self.primary.setText("Buy on itch.io")
            self.primary.setIcon(icons.icon("external", 18, theme.tokens().accent_text))
            self.note.setText("Once you own it, sign in here and the game can be downloaded straight into your library."
                              if not signed else "You don't own this game yet. After buying it, come back here to add it.")
        elif not signed:
            self.primary.setText("Sign in to download")
            self.primary.setIcon(icons.icon("user", 18, theme.tokens().accent_text))
            self.note.setText("Sign in with your itch.io account to download games straight into your library." if
                              itch.login_available() else NOT_SET_UP)
        else:
            if g.owned and not g.is_free:
                self.state_chip.set("You own this", "info")
                self.state_chip.setVisible(True)
            self.primary.setText("Download && add")
            self.primary.setIcon(icons.icon("download", 18, theme.tokens().accent_text))
        self.note.setVisible(bool(self.note.text()))

    # --- actions ------------------------------------------------------------
    def _primary_clicked(self) -> None:
        g = self.game
        if g is None:
            return
        if not g.is_free and not g.owned:
            open_url(g.url)
            return
        if not self.ctx.itch_signed_in:
            self.sign_in_requested.emit()
            return
        self.start_download()

    def start_download(self) -> None:
        g = self.game
        client = self.ctx.itch_client()
        if g is None or client is None or self.job is not None:
            return
        self._set_busy(True)
        self.progress.update_progress(-1, "Asking itch.io about this game…")
        self.job = Job(itch.prepare_download, client, g)
        self.job.finished_ok.connect(self._prepared)
        self.job.failed.connect(self._failed)
        self.job.cancelled.connect(self._cancelled)
        self.job.start()

    def _prepared(self, plan: itch.DownloadPlan) -> None:
        self.job = None
        if not plan.uploads:
            self._set_busy(False)
            show_error(self, "This game has no Windows download RPG Pocket can use. You can still open it on itch.io "
                             "and download it by hand, then add the file with “Add game”.",
                       "\n".join(f"{u.filename} ({u.type})" for u in plan.all_uploads) or "no uploads")
            return
        upload = plan.uploads[0]
        if len(plan.uploads) > 1:
            dlg = PickUploadDialog(plan.uploads, plan.game.title, self)
            if dlg.exec() != QDialog.DialogCode.Accepted or dlg.choice is None:
                self._set_busy(False)
                return
            upload = dlg.choice
        client = self.ctx.itch_client()
        if client is None:
            self._set_busy(False)
            return
        self.job = Job(itch.download_and_import, client, plan.game, upload, self.ctx.library,
                       rtp_dir=self.ctx.settings.rtp_path)
        self.job.progress.connect(self.progress.update_progress)
        self.job.finished_ok.connect(self._done)
        self.job.failed.connect(self._failed)
        self.job.cancelled.connect(self._cancelled)
        self.job.start()

    def _set_busy(self, busy: bool) -> None:
        self.progress.setVisible(busy)
        if busy:
            self.progress.reset()
            self.banner.setVisible(False)
        self.primary.setVisible(not busy)
        self.open_btn.setEnabled(True)

    def _cancel(self) -> None:
        if self.job is not None:
            self.job.cancel()

    def _cancelled(self) -> None:
        self.job = None
        self._set_busy(False)
        self._refresh_actions()

    def _failed(self, message: str, details: str) -> None:
        self.job = None
        self._set_busy(False)
        if "sign in again" in message:
            self.ctx.itch_signed_out()
        show_error(self, message, details, title="The game couldn't be added")
        self._refresh_actions()

    def _done(self, rec: GameRecord) -> None:
        self.job = None
        self.ctx.library_changed.emit()
        self._set_busy(False)
        kind, headline, text = describe_result(rec)
        self.banner.show_result(kind, headline, text)
        self.banner.setVisible(True)
        self._refresh_actions()


# ---------------------------------------------------------------- the page
@dataclass
class SourceState:
    games: list = field(default_factory=list)
    page: int = 0
    exhausted: bool = False
    error: str = ""
    loaded: bool = False


class SegmentButton(QPushButton):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setObjectName("Segment")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)


class DiscoverPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.http = ctx.itch_http
        self.covers = CoverLoader(self.http, self)
        self.model = GamesModel(ctx, self.covers)
        self.proxy = GamesFilter()
        self.proxy.setSourceModel(self.model)
        self.states: dict[tuple, SourceState] = {}
        self.jobs: dict[tuple, Job] = {}   # one list fetch per (source, all platforms) at a time
        self.current_key = itch.SOURCES[0].key
        self.verified_user = False
        self.started = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 24, 28, 20)
        lay.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(10)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(title_label("Discover"))
        col.addWidget(subtitle_label("RPG Maker games on itch.io. Free games can be downloaded straight into your library."))
        head.addLayout(col, 1)
        self.account = ItchAccountBar(ctx, compact=True)
        head.addWidget(self.account, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.segments: dict[str, SegmentButton] = {}
        for src in itch.SOURCES:
            b = SegmentButton(src.label)
            b.clicked.connect(lambda _c=False, k=src.key: self.select_source(k))
            bar.addWidget(b)
            self.segments[src.key] = b
        self.owned_btn = SegmentButton("Your itch games")
        self.owned_btn.clicked.connect(lambda _c=False: self.select_source(OWNED_KEY))
        bar.addWidget(self.owned_btn)
        self.segments[OWNED_KEY] = self.owned_btn
        bar.addStretch(1)
        self.all_platforms = QCheckBox("Show all platforms")
        self.all_platforms.setToolTip("Also list games without a Windows download. Those can't go on a PSP, "
                                      "but you can still open them on itch.io.")
        self.all_platforms.toggled.connect(lambda _on: self.select_source(self.current_key))
        bar.addWidget(self.all_platforms)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search these games")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icons.icon("search", 16, theme.tokens().text_muted), QLineEdit.ActionPosition.LeadingPosition)
        self.search.setFixedWidth(220)
        self.search.textChanged.connect(self._search)
        bar.addWidget(self.search)
        lay.addLayout(bar)

        split = QSplitter()
        split.setChildrenCollapsible(False)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(8)
        self.stack = QStackedWidget()
        self.view = QListView()
        self.view.setObjectName("LibraryView")
        self.view.setModel(self.proxy)
        self.delegate = GameCardDelegate(self.model, self.view)
        self.view.setItemDelegate(self.delegate)
        self.view.setMouseTracking(True)
        self.view.setViewMode(QListView.ViewMode.IconMode)
        self.view.setResizeMode(QListView.ResizeMode.Adjust)
        self.view.setMovement(QListView.Movement.Static)
        self.view.setWrapping(True)
        self.view.setUniformItemSizes(True)
        self.view.setGridSize(GameCardDelegate.GRID)
        self.view.setSpacing(4)
        self.view.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.view.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.view.selectionModel().currentChanged.connect(self._current_changed)
        self.stack.addWidget(self.view)
        self.loading = QWidget()
        lo = QVBoxLayout(self.loading)
        lo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lo.setSpacing(12)
        lo.addWidget(muted_label("Getting the list from itch.io…"), 0, Qt.AlignmentFlag.AlignHCenter)
        pb = QProgressBar()
        pb.setRange(0, 0)
        pb.setFixedSize(220, 10)
        pb.setTextVisible(False)
        lo.addWidget(pb, 0, Qt.AlignmentFlag.AlignHCenter)
        self.stack.addWidget(self.loading)
        self.error = EmptyState("warning", "Couldn't reach itch.io", itch.OFFLINE_MSG, "Try again")
        self.error.button.setIcon(icons.icon("sync", 18, theme.tokens().accent_text))
        self.error.button.clicked.connect(self.retry)
        self.stack.addWidget(self.error)
        self.sign_in_prompt = EmptyState("user", "Your itch.io games",
                                         "Sign in to see the games you bought or claimed on itch.io and add them to "
                                         "your library with one click.", "Sign in to itch.io")
        self.sign_in_prompt.button.setIcon(icons.icon("user", 18, theme.tokens().accent_text))
        self.sign_in_prompt.button.clicked.connect(self.account.start_login)
        self.stack.addWidget(self.sign_in_prompt)
        self.nothing = EmptyState("search", "Nothing here", "itch.io has no games in this list right now.")
        self.stack.addWidget(self.nothing)
        ll.addWidget(self.stack, 1)
        foot = QHBoxLayout()
        self.status = muted_label("")
        foot.addWidget(self.status, 1)
        self.more_btn = button("Load more", "download")
        self.more_btn.clicked.connect(self.load_more)
        foot.addWidget(self.more_btn)
        ll.addLayout(foot)
        split.addWidget(left)
        self.details = GameDetails(ctx, self.model)
        self.details.sign_in_requested.connect(self.account.start_login)
        self.details.setVisible(False)
        split.addWidget(self.details)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 0)
        lay.addWidget(split, 1)

        self.covers.loaded.connect(lambda *_: self.details.update_cover())
        ctx.itch_changed.connect(self._itch_changed)
        self.proxy.rowsInserted.connect(self._update_footer)
        self.proxy.rowsRemoved.connect(self._update_footer)
        self.proxy.modelReset.connect(self._update_footer)
        for k, b in self.segments.items():
            b.setChecked(k == self.current_key)
        self.stack.setCurrentWidget(self.loading)

    # --- sources --------------------------------------------------------------
    def _key(self) -> tuple:
        return (self.current_key, self.all_platforms.isChecked() and self.current_key != OWNED_KEY)

    def _state(self) -> SourceState:
        return self.states.setdefault(self._key(), SourceState())

    def select_source(self, key: str) -> None:
        self.current_key = key
        for k, b in self.segments.items():
            b.setChecked(k == key)
        self.all_platforms.setVisible(key != OWNED_KEY)
        self.view.clearSelection()
        self.details.show_game(None)
        st = self._state()
        if key == OWNED_KEY and not self.ctx.itch_signed_in:
            self.model.set_games([])
            self.stack.setCurrentWidget(self.sign_in_prompt)
            self._update_footer()
            return
        self.model.set_games(st.games)
        if st.error and not st.games:
            set_empty_text(self.error, st.error)
            self.stack.setCurrentWidget(self.error)
        elif not st.loaded:
            self.load_more()
        else:
            self._show_list()
        self._update_footer()

    def _show_list(self) -> None:
        st = self._state()
        if not st.games:
            set_empty_text(self.nothing,
                "You don't own any games on itch.io yet. Free games you “claim” on itch.io show up here too."
                if self.current_key == OWNED_KEY else "itch.io has no games in this list right now.")
            self.stack.setCurrentWidget(self.nothing)
        elif self.proxy.rowCount() == 0:
            set_empty_text(self.nothing, "Nothing matches your search in the games loaded so far.")
            self.stack.setCurrentWidget(self.nothing)
        else:
            self.stack.setCurrentWidget(self.view)

    def retry(self) -> None:
        self._state().error = ""
        self.load_more()

    def load_more(self) -> None:
        key = self._key()
        if key in self.jobs:
            return
        st = self.states.setdefault(key, SourceState())
        if st.exhausted:
            return
        if not st.games:
            self.stack.setCurrentWidget(self.loading)
        self.more_btn.setEnabled(False)
        self.more_btn.setText("Loading…")
        if self.current_key == OWNED_KEY:
            client = self.ctx.itch_client()
            if client is None:
                self.select_source(OWNED_KEY)
                return
            job = Job(client.owned_games, with_progress=False)
        else:
            src = next(s for s in itch.SOURCES if s.key == self.current_key)
            job = Job(itch.fetch_feed, src, st.page + 1, key[1], http=self.http, with_progress=False)
        job.key = key
        self.jobs[key] = job
        # bound-method slots: Qt drops them when this page is destroyed, so a late answer can't hit dead widgets
        job.finished_ok.connect(self._page_loaded)
        job.failed.connect(self._page_failed)
        job.start()

    def _finished_key(self) -> tuple:
        job = self.sender()
        key = getattr(job, "key", None) or next(iter(self.jobs), ())
        self.jobs.pop(key, None)
        return key

    def _page_loaded(self, games: list) -> None:
        key = self._finished_key()
        st = self.states.setdefault(key, SourceState())
        st.loaded = True
        st.page += 1
        st.error = ""
        known = {g.url for g in st.games}
        fresh = [g for g in games if g.url not in known]
        st.games += fresh
        if key[0] == OWNED_KEY or len(games) < itch.PAGE_SIZE or not fresh:
            st.exhausted = True
        if key == self._key():
            if st.page == 1:
                self.model.set_games(st.games)
            else:
                self.model.append_games(fresh)
            self._show_list()
        self._update_footer()

    def _page_failed(self, message: str, details: str) -> None:
        key = self._finished_key()
        st = self.states.setdefault(key, SourceState())
        st.error = message
        if "sign in again" in message:
            self.ctx.itch_signed_out()
        if key == self._key():
            if st.games:
                show_error(self, message, details, title="Couldn't load more")
            else:
                set_empty_text(self.error, message)
                self.stack.setCurrentWidget(self.error)
        self._update_footer()

    def _update_footer(self, *_: object) -> None:
        st = self._state()
        n = len(st.games)
        shown = self.proxy.rowCount()
        loading = self._key() in self.jobs
        if n == 0:
            self.status.setText("")
        elif shown != n:
            self.status.setText(f"{shown} of {n} games match")
        else:
            self.status.setText(f"{n} game" + ("s" if n != 1 else "") + ("" if st.exhausted else " so far"))
        self.more_btn.setVisible(n > 0 and not st.exhausted)
        self.more_btn.setEnabled(not loading)
        self.more_btn.setText("Loading…" if loading else "Load more")
        if self.stack.currentWidget() in (self.view, self.nothing) and n:
            self._show_list()

    # --- search / selection ---------------------------------------------------
    def _search(self, text: str) -> None:
        self.proxy.set_text(text)
        self._update_footer()

    def _current_changed(self, current: QModelIndex, _prev: QModelIndex) -> None:
        self.details.show_game(current.data(ROLE_GAME) if current.isValid() else None)

    # --- sign-in state ----------------------------------------------------------
    def _itch_changed(self) -> None:
        self.states.pop((OWNED_KEY, False), None)
        if self.current_key == OWNED_KEY:
            self.select_source(OWNED_KEY)
        if self.ctx.itch_signed_in and self.ctx.itch_user is None:
            self.verify_sign_in()

    def verify_sign_in(self) -> None:
        """Check a saved sign-in once (fills the user name; signs out if itch no longer accepts it)."""
        client = self.ctx.itch_client()
        if client is None or self.verified_user or self.ctx.itch_user is not None:
            return
        self.verified_user = True
        job = Job(client.me, with_progress=False)
        job.finished_ok.connect(self._verified)
        job.failed.connect(self._verify_failed)
        job.start()
        self._verify_job = job

    def _verified(self, user) -> None:
        self.ctx.itch_user = user
        self.ctx.itch_changed.emit()

    def _verify_failed(self, message: str, _details: str) -> None:
        if "sign in again" in message:
            self.ctx.itch_signed_out()

    def showEvent(self, e) -> None:  # noqa: N802
        """Nothing touches the network until the page is first opened."""
        super().showEvent(e)
        if not self.started:
            self.started = True
            self.select_source(self.current_key)
        self.verify_sign_in()
