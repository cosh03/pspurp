"""Discover page: browse itch.io game lists, see a game's details, sign in, download and add to the library.

All network work runs on ``Job`` threads; cover pictures load through a small thread pool (4 at a time)
and are cached on disk by the core. Tests pass a fake ``http`` through ``AppContext.itch_http``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from PySide6.QtCore import (QAbstractListModel, QModelIndex, QObject, QRect, QRunnable, QSize, QSortFilterProxyModel, Qt,
                            QThreadPool, QTimer, QUrl, Signal)
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLayout,
                               QLayoutItem, QLineEdit, QListView, QListWidget, QListWidgetItem, QProgressBar,
                               QPushButton, QRadioButton, QScrollArea,
                               QSizePolicy, QSplitter, QStackedWidget, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
                               QVBoxLayout, QWidget)

from rpg_pocket.core import GameRecord, ItchAuthError, ItchGame, human_size, itch
from rpg_pocket.core import detect
from rpg_pocket.core.version import APP_NAME

from . import icons, theme
from .add_game import describe_result
from .context import AppContext
from .jobs import Job
from .widgets import (Card, Chip, CoverView, EmptyState, ProgressPanel, ResultBanner, VScrollArea, WrapLabel, button,
                      chip_colors, muted_label, primary_button, show_error, show_info, subtitle_label, title_label)

ROLE_GAME = Qt.ItemDataRole.UserRole + 1
OWNED_KEY = "owned"
LOVE_DOWNLOAD_NOTE = ("Experimental: LÖVE games may need fixes to run well on the PSP. RPG Pocket checks the game after "
                      "downloading and lists what it found.")
WEB_EXPORT_CHIP = "Browser version – converted for PSP"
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
        self.verdicts: dict = itch.load_verdicts()   # games known not to run on the PSP (engine per game)
        self.dimmed: dict[str, str] = {}   # url -> short reason, shown greyed (itch search results we can't run)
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

    def verdict(self, game: ItchGame) -> str:
        """Engine name when this game was found not to run on the PSP, else ""."""
        return itch.verdict_for(game, self.verdicts)

    def refresh_verdicts(self) -> None:
        self.verdicts = itch.load_verdicts()
        if self.games:
            self.dataChanged.emit(self.index(0), self.index(len(self.games) - 1))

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
            v = self.verdict(g)
            bits = [g.title, f"by {g.author}" if g.author else "", g.price_label,
                    itch.verdict_chip(v) if v else ("Browser version (EasyRPG web build, Bitsy, LÖVE or PICO-8 game)" if g.browser_only else g.availability)]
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
        verdict = self.model.verdict(g)
        dimmed = self.model.dimmed.get(g.url, "")
        dim = bool(verdict) or not g.downloadable or bool(dimmed)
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
        if verdict:
            chips.append((itch.verdict_chip(verdict), "neutral"))
        elif dimmed:
            chips.append((dimmed, "neutral"))
        elif dim:
            chips.append((g.availability, "neutral"))
        else:
            chips.append((g.price_label, "ok" if g.is_free else "accent"))
            if g.browser_only:
                chips.append(("Browser version", "info"))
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
class UploadRow(QFrame):
    """One download in the picker: name, recommended badge, what it is · size · date, platform labels and (for the
    recommended one) why. Laid out by its own layout, so its height always fits the text (no overlapping rows)."""

    clicked = Signal(object)
    double_clicked = Signal(object)

    def __init__(self, upload: itch.Upload, system: str, recommended: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.upload = upload
        self.setObjectName("UploadRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 9, 12, 10)
        lay.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.radio = QRadioButton()
        self.radio.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.radio.toggled.connect(lambda _on: self._restyle())
        top.addWidget(self.radio, 0, Qt.AlignmentFlag.AlignTop)
        name = WrapLabel(upload.label)
        name.setObjectName("UploadName")
        f = name.font()
        f.setBold(True)
        name.setFont(f)
        top.addWidget(name, 1)
        if recommended:
            top.addWidget(Chip("Recommended for PSP", "ok"), 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(top)
        bits = [itch.upload_kind(upload, system)]
        if upload.size:
            bits.append(human_size(upload.size))
        date = itch.upload_date(upload)
        if date:
            bits.append(date)
        self.meta = muted_label("  ·  ".join(bits))
        lay.addWidget(self.meta)
        plats = itch.upload_platform_labels(upload)
        if plats:
            row = QHBoxLayout()
            row.setSpacing(6)
            row.addSpacing(26)
            for pl in plats:
                row.addWidget(Chip(pl, "info" if pl in ("Cart", "LÖVE") else "neutral"))
            row.addStretch(1)
            lay.addLayout(row)
        self.reason = None
        if recommended:
            self.reason = WrapLabel(itch.recommend_reason(upload, system))
            self.reason.setObjectName("Muted")
            lay.addWidget(self.reason)
        for lab in (name, self.meta) + ((self.reason,) if self.reason else ()):
            lab.setIndent(26 if lab is not name else 0)
        self._restyle()

    def _restyle(self) -> None:
        t = theme.tokens()
        on = self.radio.isChecked()
        self.setStyleSheet(f"QFrame#UploadRow {{ background: {t.accent_soft if on else t.surface}; "
                           f"border: 1px solid {t.accent if on else t.border}; border-radius: 8px; }}")

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self.clicked.emit(self.upload)
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        self.double_clicked.emit(self.upload)

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() in (Qt.Key.Key_Space, Qt.Key.Key_Select):
            self.clicked.emit(self.upload)
            return
        super().keyPressEvent(e)


class PickUploadDialog(QDialog):
    """When a game offers several downloads: each with its platforms, kind, size and date, the best one for the
    PSP first, marked and pre-selected, with a line on why (the order and wording follow the game's system)."""

    def __init__(self, uploads: list[itch.Upload], title: str, parent: QWidget | None = None,
                 system: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("Which file?")
        self.setMinimumSize(480, 400)
        self.choice: Optional[itch.Upload] = None
        self.system = system
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(12)
        lay.addWidget(title_label("Which file should RPG Pocket use?"))
        self.hint = subtitle_label(f"“{title}” comes with more than one download. " + itch.pick_hint(system))
        lay.addWidget(self.hint)
        body = QWidget()
        rows = QVBoxLayout(body)
        rows.setContentsMargins(0, 0, 4, 0)
        rows.setSpacing(8)
        self.group = QButtonGroup(self)
        self.rows: list[UploadRow] = []
        for i, u in enumerate(uploads):
            r = UploadRow(u, system, recommended=(i == 0))
            self.group.addButton(r.radio, i)
            r.clicked.connect(self._select)
            r.double_clicked.connect(lambda up: (self._select(up), self.accept()))
            rows.addWidget(r)
            self.rows.append(r)
        rows.addStretch(1)
        self.scroll = VScrollArea(body)
        lay.addWidget(self.scroll, 1)
        if self.rows:
            self.rows[0].radio.setChecked(True)
        row = QHBoxLayout()
        row.addStretch(1)
        c = button("Cancel")
        c.clicked.connect(self.reject)
        row.addWidget(c)
        ok = primary_button("Download this one", "download")
        ok.clicked.connect(self.accept)
        ok.setDefault(True)
        row.addWidget(ok)
        lay.addLayout(row)
        self.resize(560, min(640, 220 + 120 * len(uploads)))

    def _select(self, upload: itch.Upload) -> None:
        for r in self.rows:
            if r.upload is upload:
                r.radio.setChecked(True)
                r.setFocus()

    def selected(self) -> Optional[itch.Upload]:
        i = self.group.checkedId()
        return self.rows[i].upload if 0 <= i < len(self.rows) else None

    def accept(self) -> None:
        self.choice = self.selected()
        super().accept()


class GameDetails(QWidget):
    """Right-hand panel: cover, description, price, links, Download & add with progress."""

    sign_in_requested = Signal()

    def __init__(self, ctx: AppContext, model: GamesModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.source_provider = None   # set by the page: () -> FeedSource | None (which list is shown)
        self.ctx = ctx
        self.model = model
        self.game: Optional[ItchGame] = None
        self.job: Job | None = None
        self.reason_in_banner = False   # the failed download's warning box holds the "can't go on the PSP" reason
        self.setMinimumWidth(300)
        self.setMaximumWidth(400)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.card = Card(margin=18, spacing=10)
        outer.addWidget(self.card)
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.scroll = VScrollArea(inner)   # vertical only: the content is always exactly as wide as the panel
        self.card.body.addWidget(self.scroll)

        self.cover = CoverView()
        lay.addWidget(self.cover)
        self.title = WrapLabel(name="SectionTitle")
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.title)
        self.author = muted_label("")
        lay.addWidget(self.author)
        chips = FlowLayout(h_spacing=6, v_spacing=6)
        self.price_chip = Chip()
        self.state_chip = Chip()
        chips.addWidget(self.price_chip)
        chips.addWidget(self.state_chip)
        lay.addLayout(chips)
        self.sale = muted_label("")
        lay.addWidget(self.sale)
        self.desc = WrapLabel()
        self.desc.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.desc)
        self.note = muted_label("")
        lay.addWidget(self.note)
        # shown for LÖVE games before downloading: support is experimental
        self.exp_note = WrapLabel(LOVE_DOWNLOAD_NOTE)
        fg, bg = chip_colors("warn")
        self.exp_note.setStyleSheet(f"QLabel {{ color: {fg}; background: {bg}; border-radius: 8px; padding: 8px 10px; }}")
        self.exp_note.setVisible(False)
        lay.addWidget(self.exp_note)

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
        self.reason_in_banner = False
        self.scroll.verticalScrollBar().setValue(0)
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
            self.cover.set_pixmap(None, icons.pixmap("image", 36, theme.tokens().border))
            return
        self.cover.set_pixmap(pm)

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
        verdict = self.model.verdict(g)
        if rec is not None:
            self.state_chip.set("In your library", "info")
            self.state_chip.setVisible(True)
            self.primary.setText("Already in your library")
            self.primary.setEnabled(False)
        elif verdict:
            self.state_chip.set(itch.verdict_chip(verdict), "neutral")
            self.state_chip.setVisible(True)
            if not self.reason_in_banner:   # the warning box after a failed download already explains it
                self.note.setText(detect.engine_message(verdict, g.title))
            self.primary.setText("Can't run on the PSP")
            self.primary.setEnabled(False)
        elif not g.downloadable:
            self.state_chip.set(g.availability, "neutral")
            self.state_chip.setVisible(True)
            self.note.setText("This game is listed for other systems only (no Windows download and no browser version), "
                              "so RPG Pocket can't prepare it for the PSP.")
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
        if g.browser_only and not verdict and rec is None:
            web_system = self.web_export_system(g)
            if web_system:
                self.state_chip.set(WEB_EXPORT_CHIP, "info")
                browser = (f"itch.io only has the browser version. It holds the whole {web_system} game, which RPG "
                           "Pocket takes out and converts for the PSP.")
            else:
                self.state_chip.set("Browser version", "info")
                browser = ("itch.io only has the browser version of this game. EasyRPG web builds and Bitsy games "
                           "carry the whole game, so RPG Pocket can download it all the same.")
            self.state_chip.setVisible(True)
            self.note.setText(browser + ("\n\n" + self.note.text() if self.note.text() else ""))
        self.note.setVisible(bool(self.note.text()))
        self.exp_note.setVisible(self.is_love(g) and not verdict and rec is None and self.primary.isVisible())

    def web_export_system(self, g: ItchGame) -> str:
        """"LÖVE" / "PICO-8" when the browser version is a web export RPG Pocket converts (by list or tag), else ""."""
        if self.is_love(g):
            return "LÖVE"
        src = self.source_provider() if self.source_provider else None
        tags = {str(t).lower().replace(" ", "").replace("-", "") for t in (g.tags or [])}
        if (src is not None and getattr(src, "system", "") == "pico8") or tags & {"pico8"}:
            return "PICO-8"
        return ""

    def is_love(self, g: ItchGame) -> bool:
        """A LÖVE game: the current list is the LÖVE one, or the game is tagged so."""
        src = self.source_provider() if self.source_provider else None
        if src is not None and getattr(src, "system", "") == "love":
            return True
        tags = {str(t).lower().replace(" ", "") for t in (g.tags or [])}
        return bool(tags & {"love2d", "love", "löve"})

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
        system = {"PICO-8": "pico8", "LÖVE": "love"}.get(self.web_export_system(g), "")
        self.job = Job(itch.prepare_download, client, g, system=system)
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
            dlg = PickUploadDialog(plan.uploads, plan.game.title, self, system=plan.system)
            if dlg.exec() != QDialog.DialogCode.Accepted or dlg.choice is None:
                self._set_busy(False)
                return
            upload = dlg.choice
        client = self.ctx.itch_client()
        if client is None:
            self._set_busy(False)
            return
        self.job = Job(itch.download_and_import, client, plan.game, upload, self.ctx.library,
                       rtp_dir=self.ctx.settings.rtp_path, auto_rtp=self.ctx.settings.auto_rtp)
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
        self.model.refresh_verdicts()   # an engine verdict may have been remembered (greys the card)
        if self.game is not None and self.model.verdict(self.game):
            self.banner.show_result("warn", "This game can't go on the PSP", message)
            self.banner.setVisible(True)
            self.reason_in_banner = True
        else:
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
    held: list = field(default_factory=list)   # fetched past a search's cap: shown once the search ends or goes on


class SegmentButton(QPushButton):
    def __init__(self, text: str, name: str = "Segment") -> None:
        super().__init__(text)
        self.setObjectName(name)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)


class FlowLayout(QLayout):
    """Left-to-right layout that wraps onto new lines (Qt ships none); used for the tag chips."""

    def __init__(self, parent: QWidget | None = None, h_spacing: int = 6, v_spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self.h_spacing, self.v_spacing = h_spacing, v_spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, i: int):  # noqa: N802
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i: int):  # noqa: N802
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, w: int) -> int:  # noqa: N802
        return self._layout(QRect(0, 0, w, 0), dry=True)

    def setGeometry(self, r: QRect) -> None:  # noqa: N802
        super().setGeometry(r)
        self._layout(r)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        s = QSize()
        for it in self._items:
            s = s.expandedTo(it.minimumSize())
        return s

    def _layout(self, r: QRect, dry: bool = False) -> int:
        x, y, line_h = r.x(), r.y(), 0
        for it in self._items:
            if it.isEmpty():   # hidden widget
                continue
            w = it.sizeHint().width()
            if x + w > r.right() + 1 and line_h > 0:
                x, y, line_h = r.x(), y + line_h + self.v_spacing, 0
            if not dry:
                it.setGeometry(QRect(x, y, w, it.sizeHint().height()))
            x += w + self.h_spacing
            line_h = max(line_h, it.sizeHint().height())
        return y + line_h - r.y()


class DiscoverPage(QWidget):
    PREFETCH_UP_TO = 200       # keep fetching pages in the background while the list is shorter than this
    PREFETCH_DELAY_MS = 350    # pause between background page fetches (be gentle with itch.io)
    SEARCH_UP_TO = 400         # a search checks at most this many games of the list ("Search further" adds as many)
    SEARCH_DELAY_MS = 150      # itch's feeds have no text search, so the search is "load more and look"
    SEARCH_ENOUGH = 24         # with this many matches a search stops looking on its own (scrolling still loads more)
    API_SEARCH_DELAY_MS = 600  # typing pause before itch's own search runs (signed in only)
    SCROLL_MARGIN = GameCardDelegate.GRID.height() * 2   # px from the bottom that count as "near the end"
    FILTERS_SETTING = "discover_filters"

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.http = ctx.itch_http
        self.covers = CoverLoader(self.http, self)
        self.model = GamesModel(ctx, self.covers)
        self.proxy = GamesFilter()
        self.proxy.setSourceModel(self.model)
        self.states: dict[tuple, SourceState] = {}
        self.jobs: dict[tuple, Job] = {}   # one list fetch per (source, filters) at a time
        self.current_key = itch.SOURCES[0].key
        self.verified_user = False
        self.started = False
        self.prefetch_limit = self.PREFETCH_UP_TO
        self._filters_cache: Optional[itch.FeedFilters] = None
        self.search_limit = self.SEARCH_UP_TO   # games of the list a search checks before it stops
        self._more_timer = QTimer(self)         # the one pending background page fetch (owned: dies with the page)
        self._more_timer.setSingleShot(True)
        self._more_timer.timeout.connect(self._prefetch)
        self._more_key: Optional[tuple] = None
        self._api_timer = QTimer(self)          # itch's own search, after a pause in typing
        self._api_timer.setSingleShot(True)
        self._api_timer.timeout.connect(self._start_api_search)
        self._api_job: Optional[Job] = None
        self._api_results: dict[str, itch.SearchResults] = {}   # per query, this session
        self._api_error = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 24, 28, 20)
        lay.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(10)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(title_label("Discover"))
        col.addWidget(subtitle_label("Games on itch.io for every system RPG Pocket supports. Free games can be downloaded "
                                     "straight into your library."))
        head.addLayout(col, 1)
        self.account = ItchAccountBar(ctx, compact=True)
        head.addWidget(self.account, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)

        # row 1: which list. Row 2: ordering + search. Row 3: tags (wraps). Nothing here can overflow sideways.
        seg_row = QWidget()
        bar = FlowLayout(seg_row, h_spacing=6, v_spacing=6)
        self.segments: dict[str, SegmentButton] = {}
        group = None
        for src in itch.SOURCES:
            if src.group != group:   # a small heading before each group of lists
                group = src.group
                gl = QLabel(group)
                gl.setObjectName("Muted")
                gl.setWordWrap(False)
                gl.setStyleSheet("font-weight: 600; padding: 0 2px;")
                gl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
                bar.addWidget(gl)
            b = SegmentButton(src.label)
            b.clicked.connect(lambda _c=False, k=src.key: self.select_source(k))
            bar.addWidget(b)
            self.segments[src.key] = b
        self.owned_btn = SegmentButton("Your itch games")
        self.owned_btn.clicked.connect(lambda _c=False: self.select_source(OWNED_KEY))
        bar.addWidget(self.owned_btn)
        self.segments[OWNED_KEY] = self.owned_btn
        lay.addWidget(seg_row)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.combos_box = QWidget()
        cl = QHBoxLayout(self.combos_box)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)
        self.sort_box = self._combo(itch.SORTS, "Order of the list")
        self.price_box = self._combo(itch.PRICES, "Price")
        self.genre_box = self._combo(itch.GENRES, "Genre, as the developer set it on itch.io")
        for w in (self.sort_box, self.price_box, self.genre_box):
            cl.addWidget(w)
        row.addWidget(self.combos_box)
        row.addStretch(1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search games")
        self.search.setToolTip("Looks through the games in this list. If nothing matches, RPG Pocket keeps loading "
                               "more of the list for you.")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icons.icon("search", 16, theme.tokens().text_muted), QLineEdit.ActionPosition.LeadingPosition)
        self.search.setMinimumWidth(150)
        self.search.setMaximumWidth(260)
        self.search.textChanged.connect(self._search)
        row.addWidget(self.search)
        lay.addLayout(row)

        # --- filters (itch feed segments) -------------------------------------
        self.filters_box = QWidget()
        self.tags_flow = FlowLayout(self.filters_box)
        self.tag_chips: dict[str, SegmentButton] = {}
        for slug in itch.POPULAR_TAGS:
            self._add_tag_chip(slug)
        self.other_tag = QLineEdit()
        self.other_tag.setPlaceholderText("Other tag…")
        self.other_tag.setToolTip("Any itch.io tag, e.g. “yume nikki” or “retro”. Press Enter to add it.")
        self.other_tag.setFixedWidth(130)
        self.other_tag.returnPressed.connect(self._add_other_tag)
        self.tags_flow.addWidget(self.other_tag)
        self.windows_only = QCheckBox("Windows downloads only")
        self.windows_only.setToolTip("Hide games that itch.io only has as a browser version or for other systems. "
                                     "Browser versions made with EasyRPG can be downloaded too, so they show by default.")
        self.windows_only.toggled.connect(self._filters_changed)
        self.tags_flow.addWidget(self.windows_only)
        self.clear_btn = button("Clear filters", "cross", kind="Flat")
        self.clear_btn.clicked.connect(self.clear_filters)
        self.tags_flow.addWidget(self.clear_btn)
        lay.addWidget(self.filters_box)
        self.filters_hint = muted_label("Filters and ordering apply to the itch.io lists; your own games are all shown here.")
        self.filters_hint.setVisible(False)
        lay.addWidget(self.filters_hint)

        # "Showing results for … " while a search is on, with a way out
        self.search_status = QWidget()
        sl = QHBoxLayout(self.search_status)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(8)
        self.search_status_label = WrapLabel()
        sl.addWidget(self.search_status_label, 1)
        self.search_further_btn = button("Search further", "search", kind="Flat")
        self.search_further_btn.setToolTip(f"Check the next {self.SEARCH_UP_TO} games of this list too")
        self.search_further_btn.clicked.connect(self.search_further)
        self.search_further_btn.setVisible(False)
        sl.addWidget(self.search_further_btn, 0, Qt.AlignmentFlag.AlignTop)
        self.clear_search_btn = button("Clear search", "cross", kind="Flat")
        self.clear_search_btn.clicked.connect(self.search.clear)
        sl.addWidget(self.clear_search_btn, 0, Qt.AlignmentFlag.AlignTop)
        self.search_status.setVisible(False)
        lay.addWidget(self.search_status)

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
        sb = self.view.verticalScrollBar()
        sb.valueChanged.connect(self._scrolled)
        sb.rangeChanged.connect(lambda *_: self._scrolled())
        self.stack.addWidget(self.view)
        self.loading = QWidget()
        lo = QVBoxLayout(self.loading)
        lo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lo.setSpacing(12)
        loading_text = muted_label("Getting the list from itch.io…")
        loading_text.setWordWrap(False)   # a wrapped label in a centred layout is sized by sizeHint and gets clipped
        loading_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lo.addWidget(loading_text, 0, Qt.AlignmentFlag.AlignHCenter)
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
        self.searching = EmptyState("search", "Searching more games…",
                                    "Nothing in the games loaded so far. RPG Pocket is loading more of this list.")
        spb = QProgressBar()
        spb.setRange(0, 0)
        spb.setFixedSize(220, 10)
        spb.setTextVisible(False)
        self.searching.layout().addSpacing(6)
        self.searching.layout().addWidget(spb, 0, Qt.AlignmentFlag.AlignHCenter)
        self.stack.addWidget(self.searching)
        self.no_results = EmptyState("search", "No games found", "", "Open itch.io search in your browser")
        self.no_results.button.setIcon(icons.icon("external", 18, theme.tokens().accent_text))
        self.no_results.button.clicked.connect(
            lambda: open_url("https://itch.io/search?q=" + QUrl.toPercentEncoding(self.search.text().strip()).data().decode()))
        self.no_results_further = button("Search further", "search", kind="Flat")
        self.no_results_further.clicked.connect(self.search_further)
        self.no_results.layout().addWidget(self.no_results_further, 0, Qt.AlignmentFlag.AlignHCenter)
        self.stack.addWidget(self.no_results)
        self.no_match = EmptyState("search", "No games match these filters",
                                   "Try fewer tags, another genre or price, or a different list.", "Clear filters")
        self.no_match.button.setIcon(icons.icon("cross", 18, theme.tokens().accent_text))
        self.no_match.button.clicked.connect(self.clear_filters)
        self.stack.addWidget(self.no_match)
        ll.addWidget(self.stack, 1)
        ll.addWidget(self._build_api_box())
        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.status = muted_label("")
        foot.addWidget(self.status, 1)
        self.retry_btn = button("Try again", "sync", kind="Flat")
        self.retry_btn.clicked.connect(self.retry)
        self.retry_btn.setVisible(False)
        foot.addWidget(self.retry_btn)
        self.more_indicator = QWidget()
        mi = QHBoxLayout(self.more_indicator)
        mi.setContentsMargins(0, 0, 0, 0)
        mi.setSpacing(8)
        more_text = muted_label("Loading more…")
        more_text.setWordWrap(False)
        mi.addWidget(more_text)
        self.more_bar = QProgressBar()
        self.more_bar.setRange(0, 0)
        self.more_bar.setFixedSize(90, 6)
        self.more_bar.setTextVisible(False)
        mi.addWidget(self.more_bar)
        self.more_indicator.setVisible(False)
        foot.addWidget(self.more_indicator)
        ll.addLayout(foot)
        split.addWidget(left)
        self.details = GameDetails(ctx, self.model)
        self.details.source_provider = self._source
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
        self._restore_filters()
        self.stack.setCurrentWidget(self.loading)

    def _build_api_box(self) -> QWidget:
        """'From itch.io search': itch's own search (signed in), only games RPG Pocket can run, below the list."""
        box = QWidget()
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 4, 0, 0)
        bl.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(8)
        h = QLabel("From itch.io search")
        h.setStyleSheet("font-weight: 600;")
        h.setWordWrap(False)
        head.addWidget(h)
        self.api_status = muted_label("")
        head.addWidget(self.api_status, 1)
        self.api_show_hidden = button("Show them", "search", kind="Flat")
        self.api_show_hidden.setCheckable(True)
        self.api_show_hidden.toggled.connect(lambda *_: self._refresh_api_group(force=True))
        head.addWidget(self.api_show_hidden)
        bl.addLayout(head)
        self.api_model = GamesModel(self.ctx, self.covers)
        self.api_view = QListView()
        self.api_view.setObjectName("LibraryView")
        self.api_view.setModel(self.api_model)
        self.api_view.setItemDelegate(GameCardDelegate(self.api_model, self.api_view))
        self.api_view.setMouseTracking(True)
        self.api_view.setViewMode(QListView.ViewMode.IconMode)
        self.api_view.setFlow(QListView.Flow.LeftToRight)
        self.api_view.setWrapping(False)
        self.api_view.setMovement(QListView.Movement.Static)
        self.api_view.setUniformItemSizes(True)
        self.api_view.setGridSize(GameCardDelegate.GRID)
        self.api_view.setHorizontalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.api_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.api_view.setFixedHeight(GameCardDelegate.GRID.height() + 22)
        self.api_view.selectionModel().currentChanged.connect(self._api_current_changed)
        bl.addWidget(self.api_view)
        self.api_view.setVisible(False)
        # not signed in: itch's search needs an account
        self.api_sign_in = QWidget()
        sil = QHBoxLayout(self.api_sign_in)
        sil.setContentsMargins(0, 0, 0, 0)
        sil.setSpacing(8)
        sil.addWidget(muted_label(f"Sign in to itch.io for a broader search: {APP_NAME} then also asks itch's own "
                                  "search and shows the games it can run."), 1)
        self.api_sign_in_btn = button("Sign in", "user", kind="Flat")
        self.api_sign_in_btn.clicked.connect(self.account.start_login)
        sil.addWidget(self.api_sign_in_btn, 0, Qt.AlignmentFlag.AlignTop)
        bl.addWidget(self.api_sign_in)
        self.api_box = box
        self.api_header = h
        box.setVisible(False)
        return box

    # --- filters ---------------------------------------------------------------
    @staticmethod
    def _combo(options: tuple, tip: str) -> QComboBox:
        c = QComboBox()
        for value, label in options:
            c.addItem(label, value)
        c.setToolTip(tip)
        c.setCursor(Qt.CursorShape.PointingHandCursor)
        return c

    def _add_tag_chip(self, slug: str, checked: bool = False) -> SegmentButton:
        chip = self.tag_chips.get(slug)
        if chip is None:
            chip = SegmentButton(slug.replace("-", " "), name="TagChip")
            chip.setToolTip(f"itch.io tag “{slug}”")
            chip.toggled.connect(self._filters_changed)
            self.tag_chips[slug] = chip
            # tag chips come before the "Other tag…" field and the controls after it
            self.tags_flow.addWidget(chip)
            other = getattr(self, "other_tag", None)
            pos = next((i for i, it in enumerate(self.tags_flow._items) if it.widget() is other), -1)
            if 0 <= pos < self.tags_flow.count() - 1:
                item = self.tags_flow.takeAt(self.tags_flow.count() - 1)
                self.tags_flow._items.insert(pos, item)
                self.tags_flow.invalidate()
        if checked and not chip.isChecked():
            chip.setChecked(True)   # emits toggled → _filters_changed
        return chip

    def _add_other_tag(self) -> None:
        slug = itch.slugify_tag(self.other_tag.text())
        self.other_tag.clear()
        if slug:
            self._add_tag_chip(slug, checked=True)

    def _filters(self) -> itch.FeedFilters:
        if self._filters_cache is None:
            self._filters_cache = itch.FeedFilters(
                windows_only=self.windows_only.isChecked(),
                price=self.price_box.currentData() or "", genre=self.genre_box.currentData() or "",
                tags=tuple(s for s, c in self.tag_chips.items() if c.isChecked()), sort=self.sort_box.currentData() or "")
        return self._filters_cache

    def _restore_filters(self) -> None:
        for c in (self.sort_box, self.price_box, self.genre_box):
            c.currentIndexChanged.connect(self._filters_changed)
        f = itch.FeedFilters.from_dict((self.ctx.settings.extra or {}).get(self.FILTERS_SETTING))
        for w in (self.sort_box, self.price_box, self.genre_box, self.windows_only):
            w.blockSignals(True)
        self.sort_box.setCurrentIndex(max(0, self.sort_box.findData(f.sort)))
        self.price_box.setCurrentIndex(max(0, self.price_box.findData(f.price)))
        self.genre_box.setCurrentIndex(max(0, self.genre_box.findData(f.genre)))
        self.windows_only.setChecked(f.windows_only)
        for w in (self.sort_box, self.price_box, self.genre_box, self.windows_only):
            w.blockSignals(False)
        for slug in f.tags:
            chip = self._add_tag_chip(slug)
            chip.blockSignals(True)
            chip.setChecked(True)
            chip.blockSignals(False)
        self._filters_cache = None
        self.clear_btn.setVisible(self._filters().active)

    def _filters_changed(self, *_: object) -> None:
        self._filters_cache = None
        f = self._filters()
        self.clear_btn.setVisible(f.active)
        try:
            self.ctx.settings.extra[self.FILTERS_SETTING] = f.to_dict()
            self.ctx.settings.save()
        except (OSError, TypeError, AttributeError):
            pass
        if self.started:
            self.select_source(self.current_key)

    def clear_filters(self) -> None:
        widgets = [self.sort_box, self.price_box, self.genre_box, *self.tag_chips.values()]
        for w in widgets:
            w.blockSignals(True)
        for c in (self.sort_box, self.price_box, self.genre_box):
            c.setCurrentIndex(0)
        for chip in self.tag_chips.values():
            chip.setChecked(False)
        for w in widgets:
            w.blockSignals(False)
        self._filters_changed()

    # --- sources --------------------------------------------------------------
    def _key(self) -> tuple:
        return (self.current_key, None if self.current_key == OWNED_KEY else self._filters())

    def _state(self) -> SourceState:
        return self.states.setdefault(self._key(), SourceState())

    def _source(self) -> Optional[itch.FeedSource]:
        return next((s for s in itch.SOURCES if s.key == self.current_key), None)

    def select_source(self, key: str) -> None:
        self._cancel_paging()
        self.search_limit = self.SEARCH_UP_TO
        self.current_key = key
        for k, b in self.segments.items():
            b.setChecked(k == key)
        owned = key == OWNED_KEY
        self.combos_box.setVisible(not owned)
        self.filters_box.setVisible(not owned)
        self.filters_hint.setVisible(owned)
        self.view.clearSelection()
        self.details.show_game(None)
        st = self._state()
        if owned and not self.ctx.itch_signed_in:
            self.model.set_games([])
            self.stack.setCurrentWidget(self.sign_in_prompt)
            self._update_footer()
            self._schedule_api_search()
            return
        self._release_held(st)
        self.model.set_games(st.games)
        if st.error and not st.games:
            set_empty_text(self.error, st.error)
            self.stack.setCurrentWidget(self.error)
        elif not st.loaded:
            self.load_more()
        else:
            self._show_list()
        self._update_footer()
        self._maybe_load_more()
        self._schedule_api_search()

    def _show_list(self) -> None:
        st = self._state()
        if not st.games:
            if self.current_key != OWNED_KEY and self._filters().active:
                self.stack.setCurrentWidget(self.no_match)
                return
            set_empty_text(self.nothing,
                "You don't own any games on itch.io yet. Free games you “claim” on itch.io show up here too."
                if self.current_key == OWNED_KEY else "itch.io has no games in this list right now.")
            self.stack.setCurrentWidget(self.nothing)
        elif self.proxy.rowCount() == 0:
            q = self.search.text().strip()
            capped = self._search_capped(st)
            self.no_results_further.setVisible(capped)
            if self._can_search_more(st):
                set_empty_text(self.searching, f"No “{q}” in the {len(st.games)} games loaded so far. "
                                               "RPG Pocket is loading more of this list.")
                self.stack.setCurrentWidget(self.searching)
            else:
                where = "your itch.io games" if self.current_key == OWNED_KEY else "these lists"
                first = f"the first {len(st.games)} games of {where}" if capped else f"{where} ({len(st.games)} checked)"
                hint = ("itch.io's own search covers every game on the site." if self.ctx.itch_signed_in or
                        not itch.login_available() else
                        "Sign in to itch.io for a broader search, or use itch.io's own search.")
                set_empty_text(self.no_results, f"No games named “{q}” in {first}. {hint}")
                self.stack.setCurrentWidget(self.no_results)
        else:
            self.stack.setCurrentWidget(self.view)

    def _searching(self) -> bool:
        return bool(self.search.text().strip()) and self.current_key != OWNED_KEY

    def _can_search_more(self, st: SourceState) -> bool:
        """A search keeps loading the list while it has checked fewer than ``search_limit`` games."""
        return (self._searching() and not st.exhausted and not st.error and not st.held
                and len(st.games) < self.search_limit)

    def _search_capped(self, st: SourceState) -> bool:
        """The search stopped at its cap although the list has more ("Stopped after N games")."""
        return (self._searching() and not st.error and (bool(st.held) or not st.exhausted)
                and len(st.games) >= self.search_limit)

    def _release_held(self, st: SourceState) -> list:
        """Move games fetched past a search's cap into the list (all of them once no search is on)."""
        if not st.held:
            return []
        room = max(0, self.search_limit - len(st.games)) if self._searching() else len(st.held)
        moved, st.held = st.held[:room], st.held[room:]
        st.games += moved
        return moved

    def search_further(self) -> None:
        """'Search further': check another SEARCH_UP_TO games of the list."""
        st = self._state()
        self.search_limit = len(st.games) + self.SEARCH_UP_TO
        self.model.append_games(self._release_held(st))
        self._update_footer()
        self._show_list()
        self._maybe_load_more()

    def _cancel_paging(self) -> None:
        """Stop the background fetching for a search (the pending page and itch's own search)."""
        self._more_timer.stop()
        self._more_key = None
        self._cancel_api()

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
        if self.current_key == OWNED_KEY:
            client = self.ctx.itch_client()
            if client is None:
                self.select_source(OWNED_KEY)
                return
            job = Job(client.owned_games, with_progress=False)
        else:
            job = Job(itch.fetch_feed, self._source(), st.page + 1, http=self.http, filters=key[1], with_progress=False)
        job.key = key
        self.jobs[key] = job
        # bound-method slots: Qt drops them when this page is destroyed, so a late answer can't hit dead widgets
        job.finished_ok.connect(self._page_loaded)
        job.failed.connect(self._page_failed)
        job.start()
        self._update_footer()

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
        known = {g.url for g in st.games} | {g.url for g in st.held}
        fresh = [g for g in games if g.url not in known]
        if key[0] == OWNED_KEY or len(games) < itch.PAGE_SIZE or not fresh:
            st.exhausted = True
        if key == self._key() and self._searching():
            # a search stops exactly at its cap; the rest of the page waits for "Search further" / the search's end
            room = max(0, self.search_limit - len(st.games))
            st.held += fresh[room:]
            fresh = fresh[:room]
        st.games += fresh
        if key == self._key():
            if st.page == 1:
                self.model.set_games(st.games)
            else:
                self.model.append_games(fresh)
            self._show_list()
        self._update_footer()
        if key == self._key():
            self._maybe_load_more()

    def _page_failed(self, message: str, details: str) -> None:
        key = self._finished_key()
        st = self.states.setdefault(key, SourceState())
        st.error = message
        if "sign in again" in message:
            self.ctx.itch_signed_out()
        if key == self._key() and not st.games:
            set_empty_text(self.error, message)
            self.stack.setCurrentWidget(self.error)
        elif key == self._key() and self.stack.currentWidget() is self.searching:
            self._show_list()   # the search can't go on; say so instead of spinning
        self._update_footer()   # with games already shown the footer says what happened + "Try again"

    # --- infinite scroll + background prefetch ---------------------------------
    def _scrolled(self, *_: object) -> None:
        sb = self.view.verticalScrollBar()
        if sb.maximum() > 0 and sb.maximum() - sb.value() <= self.SCROLL_MARGIN:
            self._maybe_load_more(from_scroll=True)

    def _maybe_load_more(self, from_scroll: bool = False) -> None:
        """Fetch the next page when the user scrolls near the bottom of the list, or (in the background, one page
        at a time with a small pause) while the list is short or doesn't fill the view. A search fetches only up
        to its cap, whether it found nothing, a few games or many."""
        if self.current_key == OWNED_KEY or not self.started or not self.isVisible():
            return
        key = self._key()
        st = self.states.get(key)
        if st is None or not st.loaded or st.exhausted or st.error or key in self.jobs:
            return
        on_view = self.stack.currentWidget() is self.view   # never page from an empty state's "scroll"
        if self._searching():
            if not self._can_search_more(st):
                return
            if from_scroll:
                if on_view:
                    self.load_more()
                return
            if self.proxy.rowCount() < self.SEARCH_ENOUGH:   # none or few matches: look on, up to the cap
                self._schedule_more(key, self.SEARCH_DELAY_MS)
            return
        if from_scroll:
            if on_view:
                self.load_more()
            return
        fills = self.view.verticalScrollBar().maximum() > 0
        if not fills or len(st.games) < self.prefetch_limit:
            self._schedule_more(key, self.PREFETCH_DELAY_MS)

    def _schedule_more(self, key: tuple, delay_ms: int) -> None:
        self._more_key = key
        self._more_timer.start(delay_ms)

    def _prefetch(self) -> None:
        key, self._more_key = self._more_key, None
        if key is None or key != self._key() or key in self.jobs or not self.isVisible():
            return
        st = self.states.get(key)
        if st is None or st.exhausted or st.error:
            return
        if self._searching() and not self._can_search_more(st):
            return
        self.load_more()

    def _update_footer(self, *_: object) -> None:
        st = self._state()
        n = len(st.games)
        shown = self.proxy.rowCount()
        loading = self._key() in self.jobs
        if n == 0:
            self.status.setText("")
        elif st.error:
            self.status.setText(f"Couldn't load more: {st.error}")
        elif shown != n:
            self.status.setText(f"{shown} of {n} games match")
        elif st.exhausted and not st.held:
            self.status.setText(f"All {n} game" + ("s" if n != 1 else ""))
        else:
            self.status.setText(f"{n} games so far…")
        self.retry_btn.setVisible(n > 0 and bool(st.error) and not loading)
        self.more_indicator.setVisible(n > 0 and loading)
        self._update_search_status(shown, n, loading)
        if self.stack.currentWidget() in (self.view, self.nothing, self.searching, self.no_results) and n:
            self._show_list()
        self._refresh_api_group()

    def _where_text(self) -> str:
        """'Made with EasyRPG · Free · horror' — the list and the filters a search runs in."""
        if self.current_key == OWNED_KEY:
            return "your itch.io games"
        src = self._source()
        bits = [src.label if src else "itch.io"]
        f = self._filters()
        for value, options in ((f.sort, itch.SORTS), (f.price, itch.PRICES), (f.genre, itch.GENRES)):
            if value:
                bits.append(dict(options).get(value, value))
        bits += [t.replace("-", " ") for t in f.tags]
        if f.windows_only:
            bits.append("Windows downloads")
        return " · ".join(bits)

    def _update_search_status(self, shown: int, n: int, loading: bool) -> None:
        q = self.search.text().strip()
        self.search_status.setVisible(bool(q))
        st = self._state()
        capped = bool(q) and self._search_capped(st) and not loading
        self.search_further_btn.setVisible(capped)
        if not q:
            return
        where = self._where_text()
        results = f"{shown} result{'s' if shown != 1 else ''}"
        if capped:
            text = (f"Stopped after {n} games: " + (f"{results} for “{q}”" if shown else f"no “{q}”") +
                    f" in {where} so far")
        elif shown == 0 and (loading or self._can_search_more(st)):
            text = f"Searching for “{q}” in {where}… {n} games checked so far"
        elif shown == 0:
            text = f"No results for “{q}” in {where}"
        else:
            text = f"Showing {results} for “{q}” in {where}"
        self.search_status_label.setText(text)

    # --- search / selection ---------------------------------------------------
    def _search(self, text: str) -> None:
        self._more_timer.stop()   # the next page (if any) is decided afresh below
        if not text.strip():
            self.search_limit = self.SEARCH_UP_TO
            self.model.append_games(self._release_held(self._state()))
        self.proxy.set_text(text)
        self._update_footer()
        if self.stack.currentWidget() in (self.view, self.nothing, self.searching, self.no_results):
            self._show_list()
        self._scrolled()
        self._maybe_load_more()
        self._schedule_api_search()

    def search_itch(self, query: str) -> None:
        """Search this page for ``query`` (used by the Library's “Search on itch.io” button)."""
        self.search.setText(query)
        self.search.setFocus()

    def _current_changed(self, current: QModelIndex, _prev: QModelIndex) -> None:
        if current.isValid():
            self.api_view.clearSelection()
        self._show_details(current.data(ROLE_GAME) if current.isValid() else None, self.model)

    def _api_current_changed(self, current: QModelIndex, _prev: QModelIndex) -> None:
        if current.isValid():
            self.view.clearSelection()
            self._show_details(current.data(ROLE_GAME), self.api_model)

    def _show_details(self, game: Optional[ItchGame], model: GamesModel) -> None:
        if self.details.job is None:
            self.details.model = model
        self.details.show_game(game)

    # --- itch.io's own search (signed in) ---------------------------------------
    def _cancel_api(self) -> None:
        self._api_timer.stop()
        if self._api_job is not None:
            self._api_job.cancel()
            self._api_job = None

    def _schedule_api_search(self) -> None:
        self._cancel_api()
        q = self.search.text().strip()
        if (q and self._searching() and self.ctx.itch_signed_in and q not in self._api_results
                and self.isVisible()):
            self._api_error = ""
            self._api_timer.start(self.API_SEARCH_DELAY_MS)
        self._refresh_api_group(force=True)

    def _start_api_search(self) -> None:
        q = self.search.text().strip()
        client = self.ctx.itch_client()
        if not q or not self._searching() or client is None or not self.isVisible() or q in self._api_results:
            return
        job = Job(itch.search_runnable, client, q, http=self.http)
        job.query = q
        job.finished_ok.connect(self._api_done)
        job.failed.connect(self._api_failed)
        self._api_job = job
        job.start()
        self._refresh_api_group()

    def _api_done(self, res) -> None:
        job = self.sender()
        if job is not self._api_job:
            return   # cancelled or superseded
        self._api_job = None
        self._api_results[job.query] = res
        self._refresh_api_group(force=True)

    def _api_failed(self, message: str, _details: str) -> None:
        if self.sender() is not self._api_job:
            return
        self._api_job = None
        self._api_error = message
        if "sign in again" in message:
            self.ctx.itch_signed_out()
        self._refresh_api_group(force=True)

    def _refresh_api_group(self, force: bool = False) -> None:
        """The 'From itch.io search' group below the list matches (or, signed out, the hint to sign in)."""
        q = self.search.text().strip()
        if not q or not self._searching():
            self.api_box.setVisible(False)
            return
        signed = self.ctx.itch_signed_in
        if not signed:
            self.api_box.setVisible(itch.login_available())
            for w in (self.api_header, self.api_status, self.api_show_hidden, self.api_view):
                w.setVisible(False)
            self.api_sign_in.setVisible(True)
            return
        self.api_box.setVisible(True)
        self.api_sign_in.setVisible(False)
        self.api_header.setVisible(True)
        self.api_status.setVisible(True)
        res = self._api_results.get(q)
        games: list[ItchGame] = []
        dimmed: dict[str, str] = {}
        if res is None:
            self.api_show_hidden.setVisible(False)
            if self._api_job is not None or self._api_timer.isActive():
                self.api_status.setText("Asking itch.io…")
            else:
                self.api_status.setText(self._api_error)
        else:
            matched = {self.proxy.index(i, 0).data(ROLE_GAME).url for i in range(self.proxy.rowCount())}
            runnable = [g for g in res.runnable if g.url not in matched]
            others = [g for g in res.hidden + res.unchecked if g.url not in matched]
            if runnable:
                bits = [f"{len(runnable)} game{'s' if len(runnable) != 1 else ''} {APP_NAME} can run"]
            elif res.runnable:
                bits = ["the games it found are already in the list above"]
            else:
                bits = [f"nothing {APP_NAME} can run" if others else "itch.io found nothing"]
            if others:
                verb = "isn't a game" if len(others) == 1 else "aren't games"
                bits.append(f"{len(others)} other result{'s' if len(others) != 1 else ''} {verb} {APP_NAME} can run"
                            + (" (or weren't checked)" if res.unchecked else ""))
            self.api_status.setText(" · ".join(bits))
            self.api_show_hidden.setVisible(bool(others))
            self.api_show_hidden.setText("Hide them" if self.api_show_hidden.isChecked() else "Show them")
            games = list(runnable)
            if self.api_show_hidden.isChecked():
                unchecked = {g.url for g in res.unchecked}
                games += others
                dimmed = {g.url: "Not checked" if g.url in unchecked else f"Not for {APP_NAME}" for g in others}
        if force or [g.url for g in games] != [g.url for g in self.api_model.games]:
            self.api_model.dimmed = dimmed
            self.api_model.set_games(games)
        self.api_view.setVisible(bool(games))

    # --- sign-in state ----------------------------------------------------------
    def _itch_changed(self) -> None:
        self.states.pop((OWNED_KEY, None), None)
        if self.current_key == OWNED_KEY:
            self.select_source(OWNED_KEY)
        elif self.started:
            self._schedule_api_search()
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
        else:   # back on this tab: carry on where the search / the list left off
            self._maybe_load_more()
            self._schedule_api_search()
        self.verify_sign_in()

    def hideEvent(self, e) -> None:  # noqa: N802
        """Another tab (or the app closing): nothing more is fetched for the list or the search."""
        self._cancel_paging()
        super().hideEvent(e)
