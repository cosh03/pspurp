"""Library page: searchable grid / list of games with status chips, and the empty state."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QRect, QSize, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QLineEdit, QListView, QMenu, QStackedWidget, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget)

from pspurp.core import (GameRecord, GameStatus, PSPURPError, SyncState, game_index, game_updates, human_size, runlog,
                         storage, systems, translate)
from pspurp.core.lists import GameRef

from . import icons, theme
from .context import AppContext
from .lists_ui import HEART, add_list_actions, paint_heart, refs_mime
from .widgets import (EmptyState, FitGrid, ResponsiveRow, ToolIconButton, button, fit_control, fit_text_width,
                      page_layout, paint_chip, pixmap_from_file, primary_button, status_chip_kind, subtitle_label,
                      sync_chip, title_block)
from .widgets import run_modal

ROLE_ID = Qt.ItemDataRole.UserRole + 1
ROLE_RECORD = Qt.ItemDataRole.UserRole + 2
PC_ONLY_CHIP = "PC only"
UPDATE_CHIP = "Update available"     # a newer version is on itch.io (core/game_updates.py)
KEEP_PC_ONLY_TEXT = "Keep on PC only (don't put it on the PSP)"
# shorter forms for two chips sharing an edge of a narrow card's picture (the tooltip has the full words)
SHORT_CHIP = {"PSP version only": "PSP only", UPDATE_CHIP: "New version", "Out of memory": "No memory"}
LIST_TITLE_MIN = 120   # list rows: the title keeps at least this much room; chips that don't fit are left out


class LibraryModel(QAbstractListModel):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.records: list[GameRecord] = []
        self.icons: dict[str, QPixmap] = {}
        self.sync_states: dict[str, SyncState] = {}
        self.languages: dict[str, str] = {}   # game id → chip text ("ES", "2 languages") or ""
        self.last_runs: dict[str, str] = {}   # game id → failed last run on the PSP ("Crashed", "Error", …) or ""
        self._ages: Optional[runlog.PlayerAges] = None   # newest player builds, built once per cache reset
        ctx.library_changed.connect(self.reload)
        ctx.busy_changed.connect(self._busy_changed)   # bound slots on ctx: no lambda keeps the page alive
        ctx.lists_changed.connect(self._refresh_all)
        self.reload()

    def _busy_changed(self, *_) -> None:
        self._refresh_all()

    def reload(self) -> None:
        self.beginResetModel()
        try:
            self.records = self.ctx.library.games()
        except RuntimeError:  # a worker is adding a record right now; try again on the next change
            pass
        self.icons.clear()
        self.languages.clear()
        self.last_runs.clear()
        self._ages = None
        self.endResetModel()

    def set_sync_states(self, states: dict[str, SyncState]) -> None:
        self.sync_states = dict(states)
        self.last_runs.clear()   # a card read just copied the newest run logs
        self._ages = None
        self._refresh_all()

    def _refresh_all(self) -> None:
        if self.records:
            self.dataChanged.emit(self.index(0), self.index(len(self.records) - 1))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.records)

    def liked(self, rec: GameRecord) -> bool:
        return self.ctx.lists.is_liked(GameRef.from_record(rec))

    # drag a game onto a list (Game lists page, or the sidebar's Game lists entry)
    def flags(self, index: QModelIndex):
        f = super().flags(index)
        return f | Qt.ItemFlag.ItemIsDragEnabled if index.isValid() else f

    def mimeTypes(self) -> list[str]:  # noqa: N802
        from .lists_ui import MIME
        return [MIME]

    def mimeData(self, indexes):  # noqa: N802
        return refs_mime([GameRef.from_record(self.records[i.row()]) for i in indexes if i.isValid()])

    def supportedDragActions(self):  # noqa: N802
        return Qt.DropAction.CopyAction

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
            except (OSError, PSPURPError):
                langs = []
            text = "" if not langs else (langs[0].code.upper() if len(langs) == 1 else f"{len(langs)} languages")
            self.languages[rec.id] = text
        return text

    def last_run_for(self, rec: GameRecord) -> str:
        text = self.last_runs.get(rec.id)
        if text is None:
            try:
                run = runlog.latest_run(self.ctx.library, rec.id)
            except OSError:
                run = None
            if run is not None and run.summary.failed and self._ages is None:
                self._ages = runlog.PlayerAges(self.ctx.library)
            # a failure made with a player that has been updated since doesn't say anything about the game now
            text = self._ages.chip(run) if self._ages is not None else (run.summary.chip if run is not None else "")
            self.last_runs[rec.id] = text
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
            freed = (rec.origin or {}).get("freed_bytes")
            files = storage.STATE_CHIP.get(storage.state_of(rec))
            upd = game_updates.available(rec)
            return f"{rec.title}\n{rec.kind} · {human_size(rec.size_bytes)}" + \
                (f"\n{files}" + (f" · {human_size(freed)} freed" if freed else "") if files else "") + \
                (f"\n{game_updates.describe(upd)}" if upd else "") + \
                (f"\nLast run on the PSP: {self.last_run_for(rec)}" if self.last_run_for(rec) else "")
        return None


class LibraryFilter(QSortFilterProxyModel):
    """Search text (title) and the chosen system ("" = all systems) together. Like Discover's search: every word
    must be in the title, case and accents aside ("pokemon" finds "Pokémon", "walk winter" finds "Winter Walk")."""

    def __init__(self) -> None:
        super().__init__()
        self.text = ""
        self.words: list[str] = []
        self.system = ""

    def set_text(self, text: str) -> None:
        self.text = (text or "").strip().lower()
        self.words = game_index.fold(self.text).split()
        self.invalidate()

    def set_system(self, system_id: str) -> None:
        self.system = system_id or ""
        self.invalidate()

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:  # noqa: N802
        rec = self.sourceModel().index(row, 0, parent).data(ROLE_RECORD)
        if rec is None:
            return False
        if self.system and rec.system != self.system:
            return False
        if not self.words:
            return True
        title = game_index.fold(rec.title)
        return all(w in title for w in self.words)


def system_chip(rec: GameRecord) -> tuple[str, str]:
    """Chip text + kind for the system a game runs on."""
    return rec.sys.label, ("warn" if rec.experimental else "neutral")


def status_text(rec: GameRecord, busy: bool) -> tuple[str, str]:
    if busy:
        return "Working…", "info"
    st = rec.status
    return {GameStatus.READY: "Ready", GameStatus.NEEDS_RTP: "Needs RTP files",
            GameStatus.WARNINGS: "Ready, with notes"}[st], status_chip_kind(st)


class GameDelegate(QStyledItemDelegate):
    GRID = QSize(196, 178)   # the smallest cell (card + theme.GRID_GAP); FitGrid stretches it to fill the row
    ROW_H = 68
    ICON = QSize(156, 80)    # the icon box at the smallest card: keeps this shape as cards widen
    PAD = 14                 # card inner padding, left/right

    def __init__(self, model: LibraryModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model = model
        self.grid = True
        self.cell = QSize(self.GRID)

    @classmethod
    def card_min(cls) -> int:
        return cls.GRID.width() - theme.GRID_GAP

    @classmethod
    def icon_h(cls, card_w: int) -> int:
        return round((card_w - 2 * cls.PAD) * cls.ICON.height() / cls.ICON.width())

    @classmethod
    def card_height(cls, card_w: int) -> int:
        return cls.GRID.height() - theme.GRID_GAP - cls.ICON.height() + cls.icon_h(card_w)

    @staticmethod
    def corner_pair(left: str, right: str, room: int) -> tuple[str, str]:
        """Two chips on one edge of the picture (4 px in from each corner, ``room`` = picture width): the full words
        when both fit, else their short forms, else the right one elided, so they never overlap."""
        def fits(a: str, b: str) -> bool:
            return theme.badge_width(a) + theme.badge_width(b) + 12 <= room
        if not left or not right or fits(left, right):
            return left, right
        left, right = SHORT_CHIP.get(left, left), SHORT_CHIP.get(right, right)
        if not fits(left, right):
            fm = QFontMetrics(theme.pixel_font())
            right = fm.elidedText(right, Qt.TextElideMode.ElideRight, max(room - theme.badge_width(left) - 24, 16))
        return left, right

    @staticmethod
    def list_chips(chips: list[tuple[str, str]], right: int, left_limit: int) -> tuple[list[tuple[str, str, int]], int]:
        """List row: chips laid right to left from ``right`` in priority order, (text, kind, x) each, and the x the
        title must end before. The first two (status, system) always show; a later chip that would come closer
        than ``left_limit`` is left out (with the ones after it)."""
        out, cx = [], right
        for i, (text, kind) in enumerate(chips):
            w = theme.badge_width(text)
            if i >= 2 and cx - w < left_limit:
                break
            out.append((text, kind, cx - w))
            cx -= w + 8
        return out, cx

    def card_rect(self, cell: QRect) -> QRect:
        """The card inside its grid cell: flush with the cell's top-left (so the grid lines up with the page's
        left edge) and the gap on the right / bottom, which gives equal gaps across and down."""
        g = theme.GRID_GAP
        if not self.grid:
            return cell.adjusted(g // 2, g // 2, -g // 2, -g // 2)
        return cell.adjusted(0, 0, -g, -g)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        if self.grid:
            return self.cell
        return QSize(option.rect.width() or 400, self.ROW_H)

    def paint(self, p: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        rec: GameRecord = index.data(ROLE_RECORD)
        t = theme.tokens()
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = self.card_rect(option.rect)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        theme.paint_frame(p, r, t.sel if selected else (t.surface_alt if hover else t.surface),
                          t.edge if selected else t.border, theme.SP["frame"] if selected else theme.SP["border"])
        label, kind = status_text(rec, rec.id in self.model.ctx.busy)
        sync = self.model.sync_states.get(rec.id)
        langs = self.model.languages_for(rec)
        crash = self.model.last_run_for(rec)   # the last run on the PSP failed
        icon = self.model.icon_for(rec)
        font = QFont(option.font)
        if self.grid:
            ir = QRect(r.x() + self.PAD, r.y() + 12, r.width() - 2 * self.PAD, self.icon_h(r.width()))
            files = storage.state_of(rec)
            self._draw_icon(p, icon, ir, files)
            # corner chips over the picture: "Keep on PC only" top-left, a failed last run top-right, files freed
            # bottom-left, a newer itch.io version bottom-right (each pair shortened so it never overlaps)
            pc_only, crash_text = self.corner_pair("" if rec.psp_sync else PC_ONLY_CHIP, crash, ir.width())
            ftext, utext = self.corner_pair(storage.STATE_CHIP.get(files, ""),
                                            UPDATE_CHIP if game_updates.available(rec) else "", ir.width())
            bottom_y = ir.bottom() - QFontMetrics(theme.pixel_font()).height() - 10
            if ftext:
                paint_chip(p, ir.x() + 4, bottom_y, ftext, "neutral", option.font)
            if crash_text:
                paint_chip(p, ir.right() - theme.badge_width(crash_text) - 4, ir.y() + 4, crash_text,
                           "danger", option.font)
            if pc_only:
                paint_chip(p, ir.x() + 4, ir.y() + 4, pc_only, "neutral", option.font)
            if utext:
                paint_chip(p, ir.right() - theme.badge_width(utext) - 4, bottom_y, utext, "accent", option.font)
            font.setPointSizeF(option.font.pointSizeF() + 0.5)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor(t.text))
            fm = QFontMetrics(font)
            tw = r.width() - 28 - HEART - 4
            title = fm.elidedText(rec.title, Qt.TextElideMode.ElideRight, tw)
            p.drawText(QRect(r.x() + 14, ir.bottom() + 8, tw, fm.height()), Qt.AlignmentFlag.AlignLeft, title)
            paint_heart(p, self.heart_rect(option.rect), self.model.liked(rec), hover)
            sub = QFont(option.font)
            sub.setPointSizeF(option.font.pointSizeF() - 1)
            p.setFont(sub)
            p.setPen(QColor(t.text_muted))
            p.drawText(QRect(r.x() + 14, ir.bottom() + 8 + fm.height() + 2, r.width() - 28, 16),
                       Qt.AlignmentFlag.AlignLeft, human_size(rec.size_bytes))
            cy = r.bottom() - 28
            stext_sys, skind_sys = system_chip(rec)
            fchip = theme.pixel_font()
            cfm = QFontMetrics(fchip)
            room = r.right() - 8 - (r.x() + 14)
            # status + system must share the card's width: shorten one, then the other, before giving up
            if cfm.horizontalAdvance(label) + cfm.horizontalAdvance(stext_sys) + 30 > room:
                stext_sys = stext_sys.split(" (")[0]   # "LÖVE (experimental)" → "LÖVE" (the warn colour says the rest)
            if cfm.horizontalAdvance(label) + cfm.horizontalAdvance(stext_sys) + 30 > room:
                label = {"Needs RTP files": "Needs RTP", "Ready, with notes": "With notes"}.get(label, label)
            x = r.x() + 14 + paint_chip(p, r.x() + 14, cy, label, kind, option.font) + 6
            if x + theme.badge_width(stext_sys) <= r.right() - 8:
                x += paint_chip(p, x, cy, stext_sys, skind_sys, option.font) + 6
            if sync is not None:
                stext, skind = sync_chip(sync)
                stext = {"ok": "On PSP", "warn": "Update", "neutral": "Not on PSP"}.get(skind, stext)
                if x + theme.badge_width(stext) <= r.right() - 8:
                    x += paint_chip(p, x, cy, stext, skind, option.font) + 6
            if langs and x + theme.badge_width(langs) <= r.right() - 8:
                paint_chip(p, x, cy, langs, "accent", option.font)
        else:
            ir = QRect(r.x() + 10, r.y() + 8, 72, 40)
            files = storage.state_of(rec)
            self._draw_icon(p, icon, ir, files)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor(t.text))
            fm = QFontMetrics(font)
            paint_heart(p, self.heart_rect(option.rect), self.model.liked(rec), hover)
            tx = ir.right() + 14 + HEART + 10
            # the chips first (right to left, by priority), then the title and its line get the room they leave
            chips = [(label, kind), system_chip(rec)]
            if sync is not None:
                chips.append(sync_chip(sync))
            if crash:
                chips.append((crash, "danger"))
            if game_updates.available(rec):
                chips.append((UPDATE_CHIP, "accent"))
            if files in storage.STATE_CHIP:
                chips.append((storage.STATE_CHIP[files], "neutral"))
            if not rec.psp_sync:
                chips.append((PC_ONLY_CHIP, "neutral"))
            if langs:
                chips.append((langs, "accent"))
            placed, cx = self.list_chips(chips, r.right() - 14, tx + LIST_TITLE_MIN)
            tw = max(cx - tx, 40)
            p.drawText(QRect(tx, r.y() + 10, tw, fm.height()), Qt.AlignmentFlag.AlignLeft,
                       fm.elidedText(rec.title, Qt.TextElideMode.ElideRight, tw))
            sub = QFont(option.font)
            sub.setPointSizeF(option.font.pointSizeF() - 1)
            p.setFont(sub)
            p.setPen(QColor(t.text_muted))
            p.drawText(QRect(tx, r.y() + 12 + fm.height(), tw, 16), Qt.AlignmentFlag.AlignLeft,
                       QFontMetrics(sub).elidedText(f"{rec.kind} · {human_size(rec.size_bytes)}",
                                                    Qt.TextElideMode.ElideRight, tw))
            cy = r.y() + (r.height() - (QFontMetrics(theme.pixel_font()).height() + 6)) // 2
            for text, ckind, x in placed:
                paint_chip(p, x, cy, text, ckind, option.font)
        p.restore()

    on_heart = False   # the last press was on a ♥ (the click likes, it doesn't open the game)

    def heart_rect(self, item: QRect) -> QRect:
        """Where the ♥ sits in a card: right of the title (grid) / between the icon and the title (list)."""
        r = self.card_rect(item)
        if self.grid:
            return QRect(r.right() - self.PAD - HEART + 4, r.y() + 12 + self.icon_h(r.width()) + 7, HEART, HEART)
        return QRect(r.x() + 10 + 72 + 12, r.y() + (r.height() - HEART) // 2, HEART, HEART)

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: N802
        """A click on the ♥ likes / unlikes the game (and doesn't open it: ``on_heart`` tells the page)."""
        if event.type() == QEvent.Type.MouseButtonPress:
            self.on_heart = False
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                            QEvent.Type.MouseButtonDblClick) and event.button() == Qt.MouseButton.LeftButton \
                and self.heart_rect(option.rect).adjusted(-3, -3, 3, 3).contains(event.position().toPoint()):
            self.on_heart = True
            if event.type() == QEvent.Type.MouseButtonRelease:
                rec = index.data(ROLE_RECORD)
                if rec is not None:
                    self.model.ctx.toggle_like(GameRef.from_record(rec))
            return True
        return super().editorEvent(event, model, option, index)

    @staticmethod
    def _draw_icon(p: QPainter, icon: QPixmap, rect: QRect, files: str = "full") -> None:
        path = QPainterPath()
        path.addRect(rect)
        p.save()
        p.setClipPath(path)
        p.fillRect(rect, QColor("#000000"))
        # files freed from this PC: a slightly dimmed cover
        p.setOpacity({storage.PSP_ONLY: 0.75, storage.NONE: 0.5}.get(files, 1.0))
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
        self.proxy = LibraryFilter()
        self.proxy.setSourceModel(self.model)

        lay = page_layout(self)
        # row 1: the title; row 2: the toolbar (it compacts to icon buttons before anything is clipped)
        self.count_label = subtitle_label("")
        lay.addLayout(title_block("Library", self.count_label))
        bar = self.toolbar = ResponsiveRow()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search games")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icons.icon("search", 16, theme.tokens().text_muted), QLineEdit.ActionPosition.LeadingPosition)
        fit_text_width(self.search, "Search games", extra=2 * 16 + theme.sp(8))
        self.search.setMaximumWidth(theme.sp(90))
        self.search.textChanged.connect(self.proxy.set_text)
        bar.add(self.search, 1)
        self.system_combo = QComboBox()
        self.system_combo.setToolTip("Show only games for one system")
        self.system_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.system_combo.currentIndexChanged.connect(
            lambda i: self.proxy.set_system(self.system_combo.itemData(i) or ""))
        bar.add(self.system_combo)
        self.grid_btn = ToolIconButton("grid", "Show as grid", checkable=True)
        self.list_btn = ToolIconButton("list", "Show as list", checkable=True)
        self.grid_btn.setChecked(True)
        self.grid_btn.clicked.connect(lambda: self.set_grid(True))
        self.list_btn.clicked.connect(lambda: self.set_grid(False))
        bar.add(self.grid_btn)
        bar.add(self.list_btn)
        bar.add_stretch(1)
        self.update_btn = primary_button("Update", "download")   # "Update 2 games": newer versions on itch.io
        self.update_btn.setToolTip("Download the newer versions from itch.io. Saves, controls, notes and covers stay.")
        self.update_btn.clicked.connect(self._update_all)
        self.update_btn.setVisible(False)
        bar.add(self.update_btn)
        self.more_btn = button("More", "")
        self.more_btn.setToolTip("More library actions")
        self.more_menu = QMenu(self.more_btn)
        self.check_action = self.more_menu.addAction("Check for game updates")
        self.check_action.setToolTip("Ask itch.io whether the games you downloaded there have newer versions")
        self.check_action.triggered.connect(self._check_updates)
        self.update_all_action = self.more_menu.addAction("Update all games")
        self.update_all_action.triggered.connect(self._update_all)
        self.more_btn.setMenu(self.more_menu)
        bar.add(self.more_btn)
        self.export_btn = button("Export for PSP…", "export")
        self.export_btn.clicked.connect(self.export_requested)
        bar.add(self.export_btn, compact=True)
        self.add_btn = primary_button("Add game", "plus")
        self.add_btn.clicked.connect(self.add_requested)
        bar.add(self.add_btn, compact=True)
        fit_control(self.search, self.system_combo, self.grid_btn, self.list_btn, self.more_btn, self.export_btn,
                    self.add_btn)
        lay.addWidget(bar)
        # "Showing 1 of 12 games for “…”" while a search is on, with a way out (same pattern as Discover)
        self.search_status = QWidget()
        sl = QHBoxLayout(self.search_status)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(8)
        self.search_status_label = subtitle_label("")
        sl.addWidget(self.search_status_label, 1)
        self.clear_search_btn = button("Clear search", "cross", kind="Flat")
        self.clear_search_btn.clicked.connect(self._clear_filters)
        sl.addWidget(self.clear_search_btn, 0, Qt.AlignmentFlag.AlignTop)
        self.search_status.setVisible(False)
        lay.addWidget(self.search_status)

        self.stack = QStackedWidget()
        self.view = QListView()
        self.view.setObjectName("LibraryView")
        self.view.setModel(self.proxy)
        self.delegate = GameDelegate(self.model, self.view)
        self.view.setItemDelegate(self.delegate)
        self.fit = FitGrid(self.view, self.delegate, GameDelegate.card_min(), GameDelegate.card_height)
        self.view.setMouseTracking(True)
        self.view.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.view.setUniformItemSizes(True)
        self.view.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.view.setDragEnabled(True)
        self.view.setDragDropMode(QListView.DragDropMode.DragOnly)
        self.view.activated.connect(self._open)
        self.view.clicked.connect(self._open)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
        self.empty = EmptyState("library", "No games yet",
                                f"Add a game and PSPURP will prepare it for your PSP: {systems.SUPPORTED_GAMES}. "
                                "You can also drop a game file, folder or archive anywhere in this window.",
                                "Add game")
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
        self.model.modelReset.connect(self._fill_systems)
        self._fill_systems()
        self.model.modelReset.connect(self._update_state)
        self.proxy.rowsInserted.connect(self._update_state)
        self.proxy.rowsRemoved.connect(self._update_state)
        self.proxy.modelReset.connect(self._update_state)
        self.proxy.layoutChanged.connect(self._update_state)
        self._update_state()
        ctx.library_changed.connect(self._update_updates)
        if ctx.game_updates is not None:
            ctx.game_updates.changed.connect(self._update_updates)
            ctx.game_updates.busy_changed.connect(self._updates_busy)
        self._update_updates()

    def _updates_busy(self, *_) -> None:
        self._update_updates()

    # --- itch.io updates ----------------------------------------------------
    def _update_updates(self) -> None:
        gu = self.ctx.game_updates
        try:
            pend = [r for r in game_updates.pending_updates(self.ctx.library) if r.id not in self.ctx.busy]
        except RuntimeError:
            return
        busy = gu is not None and gu.busy
        n = len(pend)
        self.update_btn.setText(f"Update {n} game{'s' if n != 1 else ''}")
        self.update_btn.setVisible(bool(n) and not busy)
        self.update_all_action.setText(f"Update all games ({n})" if n else "Update all games")
        self.update_all_action.setEnabled(bool(n) and not busy)
        checking = gu is not None and gu.checking       # the quiet daily check gives way to a click
        self.check_action.setText("Checking for game updates…" if checking else "Check for game updates")
        self.check_action.setEnabled(gu is not None and gu.can_check)
        self.more_btn.setVisible(self.model.rowCount() > 0)
        self.view.viewport().update()

    def _check_updates(self) -> None:
        if self.ctx.game_updates is not None:
            self.ctx.game_updates.check_now(self)

    def _update_all(self) -> None:
        gu = self.ctx.game_updates
        if gu is None:
            return
        pend = gu.pending()
        if pend:
            gu.update([r.id for r in pend], self)

    def update_game(self, game_id: str) -> None:
        if self.ctx.game_updates is not None:
            self.ctx.game_updates.update([game_id], self)

    def set_grid(self, grid: bool) -> None:
        self.delegate.grid = grid
        self.grid_btn.setChecked(grid)
        self.list_btn.setChecked(not grid)
        if grid:
            self.view.setViewMode(QListView.ViewMode.IconMode)
            self.view.setResizeMode(QListView.ResizeMode.Adjust)
            self.view.setFlow(QListView.Flow.LeftToRight)
            self.view.setWrapping(True)
            self.view.setGridSize(self.delegate.cell)
            self.view.setSpacing(0)
        else:
            self.view.setViewMode(QListView.ViewMode.ListMode)
            self.view.setFlow(QListView.Flow.TopToBottom)
            self.view.setWrapping(False)
            self.view.setGridSize(QSize())
            self.view.setSpacing(0)
        self.view.setMovement(QListView.Movement.Static)
        self.view.setDragEnabled(True)   # setMovement(Static) turns dragging off: games drag onto game lists
        self.view.setDragDropMode(QListView.DragDropMode.DragOnly)
        self.view.reset()
        self.fit.refit()

    def _fill_systems(self, *_: object) -> None:
        """“All systems” + one entry per system present, in the order systems are listed."""
        present = {rec.system for rec in self.model.records}
        keep = self.system_combo.currentData() or ""
        self.system_combo.blockSignals(True)
        self.system_combo.clear()
        self.system_combo.addItem("All systems", "")
        for sid, label in systems.labels():
            if sid in present:
                self.system_combo.addItem(label, sid)
        idx = self.system_combo.findData(keep) if keep else 0
        self.system_combo.setCurrentIndex(max(idx, 0))
        self.system_combo.blockSignals(False)
        self.proxy.set_system(self.system_combo.currentData() or "")
        self.system_combo.setVisible(self.system_combo.count() > 2)
        self.system_combo.setMinimumWidth(self.system_combo.sizeHint().width())

    def _clear_filters(self) -> None:
        self.search.clear()
        self.system_combo.setCurrentIndex(0)

    def _update_state(self, *_: object) -> None:
        total = self.model.rowCount()
        shown = self.proxy.rowCount()
        q = self.search.text().strip()
        sys_label = self.system_combo.currentText() if self.system_combo.currentData() else ""
        games = f"{total} game" + ("s" if total != 1 else "")
        self.count_label.setText("" if not total else games)
        filtering = bool(q) or bool(sys_label)
        self.search_status.setVisible(filtering and total > 0)
        if filtering and total:
            where = (f" for “{q}”" if q else "") + (f" ({sys_label} only)" if sys_label else "")
            if shown:
                self.search_status_label.setText(f"Showing {shown} of {games}{where}")
            elif q:
                self.search_status_label.setText(f"No games in your library match “{q}”"
                                                 + (f" among the {sys_label} games" if sys_label else ""))
            else:
                self.search_status_label.setText(f"No {sys_label} games in your library")
            self.no_match.button.setText(f"Search “{q}” on itch.io" if q else "Search on itch.io")
            self.clear_search_btn.setText("Clear search" if q else "Show all systems")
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
        if self.delegate.on_heart:   # that click was a like
            self.delegate.on_heart = False
            return
        gid = index.data(ROLE_ID)
        if gid:
            self.open_game.emit(gid)

    def _context_menu(self, pos) -> None:
        index = self.view.indexAt(pos)
        gid = index.data(ROLE_ID) if index.isValid() else None
        if not gid:
            return
        rec = self.ctx.library.get(gid)
        menu = QMenu(self.view)
        menu.addAction("Open").triggered.connect(lambda: self.open_game.emit(gid))
        keep = menu.addAction(KEEP_PC_ONLY_TEXT)
        keep.setCheckable(True)
        keep.setChecked(not rec.psp_sync)
        keep.toggled.connect(lambda on: self.set_pc_only(gid, on))
        menu.addAction("Change cover…").triggered.connect(lambda: self.change_cover(gid))
        if game_updates.available(rec):
            act = menu.addAction("Update to the new version from itch.io")
            act.triggered.connect(lambda: self.update_game(gid))
            act.setEnabled(gid not in self.ctx.busy)
        if not rec.itch_url:
            menu.addAction("Link to itch.io page…").triggered.connect(lambda: self.link_itch(gid))
        st = storage.state_of(rec)
        if st != storage.FULL:
            menu.addAction("Get the game files back…").triggered.connect(lambda: self.files_back(gid))
        if st != storage.NONE:
            free = menu.addAction("Free up space on PC…")
            free.triggered.connect(lambda: self.free_space(gid))
            free.setEnabled(gid not in self.ctx.busy)
        menu.addSeparator()
        add_list_actions(menu, self.ctx, [GameRef.from_record(rec)], self)
        menu.exec(self.view.viewport().mapToGlobal(pos))

    def free_space(self, game_id: str) -> None:
        """Keep only the PSP version / remove all files / remove the game (core/storage.py)."""
        from .storage_ui import FreeSpaceDialog
        run_modal(FreeSpaceDialog(self.ctx, game_id, self))
        self.view.viewport().update()

    def files_back(self, game_id: str) -> None:
        from .storage_ui import FilesBackDialog
        run_modal(FilesBackDialog(self.ctx, game_id, self))
        self.view.viewport().update()

    def change_cover(self, game_id: str) -> None:
        """The itch cover, an itch screenshot or a picture file as the game's cover (icon, background, launcher)."""
        from .cover_dialog import CoverDialog
        run_modal(CoverDialog(self.ctx, game_id, self))
        self.view.viewport().update()

    def link_itch(self, game_id: str) -> None:
        """Paste the game's itch.io page when the automatic match didn't find it."""
        from .itch_automatch_ui import LinkItchDialog
        run_modal(LinkItchDialog(self.ctx, game_id, self))
        self.view.viewport().update()

    def set_pc_only(self, game_id: str, on: bool) -> None:
        """Mark a game “Keep on PC only” (or undo it): saved with the library, every sync leaves it unticked."""
        self.ctx.library.set_psp_sync(game_id, not on)
        self.ctx.library_changed.emit()
        self.view.viewport().update()

    def set_sync_states(self, states: Optional[dict[str, SyncState]]) -> None:
        self.model.set_sync_states(states or {})
