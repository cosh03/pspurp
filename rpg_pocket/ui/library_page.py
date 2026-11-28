"""Library page: searchable grid / list of games with status chips, and the empty state."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QLineEdit, QListView, QStackedWidget, QStyle, QStyledItemDelegate,
                               QStyleOptionViewItem, QVBoxLayout, QWidget)

from rpg_pocket.core import GameRecord, GameStatus, RPGPocketError, SyncState, human_size, translate

from . import icons, theme
from .context import AppContext
from .widgets import (EmptyState, ToolIconButton, button, paint_chip, pixmap_from_file, primary_button,
                      status_chip_kind, subtitle_label, sync_chip, title_label)

ROLE_ID = Qt.ItemDataRole.UserRole + 1
ROLE_RECORD = Qt.ItemDataRole.UserRole + 2


class LibraryModel(QAbstractListModel):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.records: list[GameRecord] = []
        self.icons: dict[str, QPixmap] = {}
        self.sync_states: dict[str, SyncState] = {}
        self.languages: dict[str, str] = {}   # game id → chip text ("ES", "2 languages") or ""
        ctx.library_changed.connect(self.reload)
        ctx.busy_changed.connect(lambda *_: self._refresh_all())
        self.reload()

    def reload(self) -> None:
        self.beginResetModel()
        try:
            self.records = self.ctx.library.games()
        except RuntimeError:  # a worker is adding a record right now; try again on the next change
            pass
        self.icons.clear()
        self.languages.clear()
        self.endResetModel()

    def set_sync_states(self, states: dict[str, SyncState]) -> None:
        self.sync_states = dict(states)
        self._refresh_all()

    def _refresh_all(self) -> None:
        if self.records:
            self.dataChanged.emit(self.index(0), self.index(len(self.records) - 1))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.records)

    def icon_for(self, rec: GameRecord) -> QPixmap:
        pm = self.icons.get(rec.id)
        if pm is None:
            pm = pixmap_from_file(self.ctx.library.icon0_path(rec.id))
            self.icons[rec.id] = pm
        return pm

    def languages_for(self, rec: GameRecord) -> str:
        text = self.languages.get(rec.id)
        if text is None:
            try:
                langs = translate.list_translations(rec, lib=self.ctx.library)
            except (OSError, RPGPocketError):
                langs = []
            text = "" if not langs else (langs[0].code.upper() if len(langs) == 1 else f"{len(langs)} languages")
            self.languages[rec.id] = text
        return text

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        rec = self.records[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return rec.title
        if role == ROLE_ID:
            return rec.id
        if role == ROLE_RECORD:
            return rec
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"{rec.title}\n{rec.kind} · {human_size(rec.size_bytes)}"
        return None


def status_text(rec: GameRecord, busy: bool) -> tuple[str, str]:
    if busy:
        return "Working…", "info"
    st = rec.status
    return {GameStatus.READY: "Ready", GameStatus.NEEDS_RTP: "Needs RTP files",
            GameStatus.WARNINGS: "Ready, with notes"}[st], status_chip_kind(st)


class GameDelegate(QStyledItemDelegate):
    GRID = QSize(196, 178)
    ROW_H = 68

    def __init__(self, model: LibraryModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model = model
        self.grid = True

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        if self.grid:
            return self.GRID
        return QSize(option.rect.width() or 400, self.ROW_H)

    def paint(self, p: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        rec: GameRecord = index.data(ROLE_RECORD)
        t = theme.tokens()
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = option.rect.adjusted(6, 6, -6, -6)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        bg = QColor(t.accent_soft if selected else (t.surface_alt if hover else t.surface))
        p.setPen(QPen(QColor(t.accent if selected else t.border), 1))
        p.setBrush(bg)
        p.drawRoundedRect(r, 10, 10)
        label, kind = status_text(rec, rec.id in self.model.ctx.busy)
        sync = self.model.sync_states.get(rec.id)
        langs = self.model.languages_for(rec)
        icon = self.model.icon_for(rec)
        font = QFont(option.font)
        if self.grid:
            ir = QRect(r.x() + 14, r.y() + 12, r.width() - 28, 80)
            self._draw_icon(p, icon, ir)
            font.setPointSizeF(option.font.pointSizeF() + 0.5)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor(t.text))
            fm = QFontMetrics(font)
            title = fm.elidedText(rec.title, Qt.TextElideMode.ElideRight, r.width() - 28)
            p.drawText(QRect(r.x() + 14, ir.bottom() + 8, r.width() - 28, fm.height()), Qt.AlignmentFlag.AlignLeft, title)
            sub = QFont(option.font)
            sub.setPointSizeF(option.font.pointSizeF() - 1)
            p.setFont(sub)
            p.setPen(QColor(t.text_muted))
            p.drawText(QRect(r.x() + 14, ir.bottom() + 8 + fm.height() + 2, r.width() - 28, 16),
                       Qt.AlignmentFlag.AlignLeft, human_size(rec.size_bytes))
            cy = r.bottom() - 28
            x = r.x() + 14 + paint_chip(p, r.x() + 14, cy, label, kind, option.font) + 6
            if sync is not None:
                stext, skind = sync_chip(sync)
                if x + 90 < r.right():
                    x += paint_chip(p, x, cy, {"ok": "On PSP", "warn": "Update", "neutral": "Not on PSP"}.get(skind, stext), skind, option.font) + 6
            if langs and x + 40 < r.right():
                paint_chip(p, x, cy, langs, "accent", option.font)
        else:
            ir = QRect(r.x() + 10, r.y() + 8, 72, 40)
            self._draw_icon(p, icon, ir)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor(t.text))
            fm = QFontMetrics(font)
            tx = ir.right() + 14
            tw = r.width() - (tx - r.x()) - 300
            p.drawText(QRect(tx, r.y() + 10, max(tw, 80), fm.height()), Qt.AlignmentFlag.AlignLeft,
                       fm.elidedText(rec.title, Qt.TextElideMode.ElideRight, max(tw, 80)))
            sub = QFont(option.font)
            sub.setPointSizeF(option.font.pointSizeF() - 1)
            p.setFont(sub)
            p.setPen(QColor(t.text_muted))
            p.drawText(QRect(tx, r.y() + 12 + fm.height(), 400, 16), Qt.AlignmentFlag.AlignLeft,
                       f"{rec.kind} · {human_size(rec.size_bytes)}")
            cx = r.right() - 14
            fchip = QFont(option.font)
            fchip.setPointSizeF(max(7.5, option.font.pointSizeF() - 1.5))
            fchip.setBold(True)
            cw = QFontMetrics(fchip).horizontalAdvance(label) + 16
            cy = r.y() + (r.height() - (QFontMetrics(fchip).height() + 4)) // 2
            paint_chip(p, cx - cw, cy, label, kind, option.font)
            cx -= cw + 8
            if sync is not None:
                stext, skind = sync_chip(sync)
                sw = QFontMetrics(fchip).horizontalAdvance(stext) + 16
                paint_chip(p, cx - sw, cy, stext, skind, option.font)
                cx -= sw + 8
            if langs:
                lw = QFontMetrics(fchip).horizontalAdvance(langs) + 16
                paint_chip(p, cx - lw, cy, langs, "accent", option.font)
        p.restore()

    @staticmethod
    def _draw_icon(p: QPainter, icon: QPixmap, rect: QRect) -> None:
        path = QPainterPath()
        path.addRoundedRect(rect, 6, 6)
        p.save()
        p.setClipPath(path)
        p.fillRect(rect, QColor("#000000"))
        scaled = icon.scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        p.drawPixmap(rect.x() + (rect.width() - scaled.width()) // 2, rect.y() + (rect.height() - scaled.height()) // 2, scaled)
        p.restore()


class LibraryPage(QWidget):
    add_requested = Signal()
    export_requested = Signal()
    open_game = Signal(str)
    search_itch_requested = Signal(str)   # "Search “…” on itch.io" from the no-match state

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.model = LibraryModel(ctx)
        self.proxy = QSortFilterProxyModel()
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.proxy.setFilterRole(Qt.ItemDataRole.DisplayRole)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 24, 28, 20)
        lay.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(10)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(title_label("Library"))
        self.count_label = subtitle_label("")
        col.addWidget(self.count_label)
        head.addLayout(col)
        head.addStretch(1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search games")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icons.icon("search", 16, theme.tokens().text_muted), QLineEdit.ActionPosition.LeadingPosition)
        self.search.setFixedWidth(240)
        self.search.textChanged.connect(self.proxy.setFilterFixedString)
        head.addWidget(self.search)
        self.grid_btn = ToolIconButton("grid", "Show as grid", checkable=True)
        self.list_btn = ToolIconButton("list", "Show as list", checkable=True)
        self.grid_btn.setChecked(True)
        self.grid_btn.clicked.connect(lambda: self.set_grid(True))
        self.list_btn.clicked.connect(lambda: self.set_grid(False))
        head.addWidget(self.grid_btn)
        head.addWidget(self.list_btn)
        self.export_btn = button("Export for PSP…", "export")
        self.export_btn.clicked.connect(self.export_requested)
        head.addWidget(self.export_btn)
        self.add_btn = primary_button("Add game", "plus")
        self.add_btn.clicked.connect(self.add_requested)
        head.addWidget(self.add_btn)
        lay.addLayout(head)
        # "Showing 1 of 12 games for “…”" while a search is on, with a way out (same pattern as Discover)
        self.search_status = QWidget()
        sl = QHBoxLayout(self.search_status)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(8)
        self.search_status_label = subtitle_label("")
        sl.addWidget(self.search_status_label, 1)
        self.clear_search_btn = button("Clear search", "cross", kind="Flat")
        self.clear_search_btn.clicked.connect(self.search.clear)
        sl.addWidget(self.clear_search_btn, 0, Qt.AlignmentFlag.AlignTop)
        self.search_status.setVisible(False)
        lay.addWidget(self.search_status)

        self.stack = QStackedWidget()
        self.view = QListView()
        self.view.setObjectName("LibraryView")
        self.view.setModel(self.proxy)
        self.delegate = GameDelegate(self.model, self.view)
        self.view.setItemDelegate(self.delegate)
        self.view.setMouseTracking(True)
        self.view.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.view.setUniformItemSizes(True)
        self.view.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.view.activated.connect(self._open)
        self.view.clicked.connect(self._open)
        self.empty = EmptyState("library", "No games yet",
                                "Add an RPG Maker 2000 or 2003 game and RPG Pocket will prepare it for your PSP. "
                                "You can also drop a game folder or archive anywhere in this window.", "Add game")
        self.empty.button.clicked.connect(self.add_requested)
        self.no_match = EmptyState("search", "Nothing matches", "Try another word, or clear the search. "
                                   "The game may be on itch.io: the Discover page can look for it there.",
                                   "Search on itch.io")
        self.no_match.button.setIcon(icons.icon("compass", 18, theme.tokens().accent_text))
        self.no_match.button.clicked.connect(lambda: self.search_itch_requested.emit(self.search.text().strip()))
        self.stack.addWidget(self.view)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.no_match)
        lay.addWidget(self.stack, 1)
        self.set_grid(True)
        self.model.modelReset.connect(self._update_state)
        self.proxy.rowsInserted.connect(self._update_state)
        self.proxy.rowsRemoved.connect(self._update_state)
        self.proxy.modelReset.connect(self._update_state)
        self._update_state()

    def set_grid(self, grid: bool) -> None:
        self.delegate.grid = grid
        self.grid_btn.setChecked(grid)
        self.list_btn.setChecked(not grid)
        if grid:
            self.view.setViewMode(QListView.ViewMode.IconMode)
            self.view.setResizeMode(QListView.ResizeMode.Adjust)
            self.view.setFlow(QListView.Flow.LeftToRight)
            self.view.setWrapping(True)
            self.view.setGridSize(GameDelegate.GRID)
            self.view.setSpacing(4)
        else:
            self.view.setViewMode(QListView.ViewMode.ListMode)
            self.view.setFlow(QListView.Flow.TopToBottom)
            self.view.setWrapping(False)
            self.view.setGridSize(QSize())
            self.view.setSpacing(0)
        self.view.setMovement(QListView.Movement.Static)
        self.view.reset()

    def _update_state(self, *_: object) -> None:
        total = self.model.rowCount()
        shown = self.proxy.rowCount()
        q = self.search.text().strip()
        games = f"{total} game" + ("s" if total != 1 else "")
        self.count_label.setText("" if not total else games)
        self.search_status.setVisible(bool(q) and total > 0)
        if q and total:
            self.search_status_label.setText(f"Showing {shown} of {games} for “{q}”" if shown
                                             else f"No games in your library match “{q}”")
            self.no_match.button.setText(f"Search “{q}” on itch.io")
        self.search.setVisible(total > 0)
        self.grid_btn.setVisible(total > 0)
        self.list_btn.setVisible(total > 0)
        self.export_btn.setVisible(total > 0)
        if total == 0:
            self.stack.setCurrentWidget(self.empty)
        elif shown == 0:
            self.stack.setCurrentWidget(self.no_match)
        else:
            self.stack.setCurrentWidget(self.view)

    def _open(self, index: QModelIndex) -> None:
        gid = index.data(ROLE_ID)
        if gid:
            self.open_game.emit(gid)

    def set_sync_states(self, states: Optional[dict[str, SyncState]]) -> None:
        self.model.set_sync_states(states or {})
