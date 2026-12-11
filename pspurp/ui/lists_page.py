"""Game lists page: the built-in Liked list + the player's own lists (make, rename, delete, reorder, notes),
the games in each (reorder, remove, open / get), a cover mosaic per list. Games come in by right-click
"Add to list…" or by dragging them here from the Library or Discover. Also: Community / Support placeholders."""
from __future__ import annotations
from ..core.dates import mon

from datetime import datetime
from typing import Optional

from PySide6.QtCore import QModelIndex, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QHBoxLayout, QInputDialog, QLabel, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QSplitter, QStackedWidget, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget)

from pspurp.core import human_size
from pspurp.core.liked_lists import PREFIX as SHARED
from pspurp.core.lists import LIKED_ID, GameList, GameRef, ListError, norm_url

from . import icons, theme
from .context import AppContext
from .lists_ui import MIME, ask_new_list, mosaic, ref_picture, refs_from_mime
from .widgets import (ResponsiveRow, button, confirm, muted_label, primary_button, section_label, show_error, subtitle_label,
                      title_label)
from .widgets import run_modal

ROLE_LIST = Qt.ItemDataRole.UserRole + 1
ROLE_KEY = Qt.ItemDataRole.UserRole + 2
MOSAIC_SMALL = QSize(64, 40)
MOSAIC_BIG = QSize(192, 108)
DROP_HINT = ("Drag games here from your Library or Discover, or right-click a game and pick “Add to list…”. "
             "Games you haven't downloaded yet can be in a list too.")
LIKED_HINT = "Click the ♥ on any game in your Library or in Discover and it shows up here."
SHARED_HINT = "This list's games show up once PSPURP has read it from the community server."
HEADER_ID = "__liked_lists__"


def _when(iso: str) -> str:
    try:
        d = datetime.fromisoformat(iso).astimezone()
    except (TypeError, ValueError):
        return ""
    return f"{d.day} {mon(d)} {d.year}"


def _games_text(n: int) -> str:
    return f"{n} game" + ("" if n == 1 else "s")


# ---------------------------------------------------------------- left column: the lists
class ListDelegate(QStyledItemDelegate):
    ROW_H = 62

    def __init__(self, page: "GameListsPage") -> None:
        super().__init__(page)
        self.page = page

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        return QSize(option.rect.width() or 240, 34 if index.data(ROLE_LIST) == HEADER_ID else self.ROW_H)

    def paint(self, p: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        lid = index.data(ROLE_LIST)
        t = theme.tokens()
        if lid == HEADER_ID:      # "Liked lists": the shared lists the player liked in Community
            p.save()
            font = QFont(option.font)
            font.setBold(True)
            font.setPointSizeF(option.font.pointSizeF() - 1)
            p.setFont(font)
            p.setPen(QColor(t.text_muted))
            r = option.rect.adjusted(10, 12, -8, 0)
            p.drawPixmap(r.x(), r.y() + 1, icons.pixmap("users", 14, t.text_muted))
            p.drawText(r.adjusted(20, 0, 0, 0), Qt.AlignmentFlag.AlignLeft, "LIKED LISTS")
            p.restore()
            return
        gl = self.page.list_for(lid)
        if gl is None:
            return
        p.save()
        r = option.rect.adjusted(2, 3, -6, -3)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hover or index.data(Qt.ItemDataRole.UserRole + 9):
            theme.paint_frame(p, r, t.sel if selected else t.surface_alt, t.edge if selected else t.border,
                              theme.SP["frame"] if selected else theme.SP["border"], shadow=selected)
        mr = QRect(r.x() + 8, r.y() + (r.height() - MOSAIC_SMALL.height()) // 2, MOSAIC_SMALL.width(), MOSAIC_SMALL.height())
        dpr = option.widget.devicePixelRatioF() if option.widget is not None else 1.0
        p.drawPixmap(mr, self.page.mosaic_for(gl, MOSAIC_SMALL, dpr))
        p.setPen(QColor(t.border))
        p.drawRect(mr.adjusted(0, 0, -1, -1))
        tx = mr.right() + 12
        tw = r.right() - tx - 8
        font = QFont(option.font)
        font.setBold(True)
        p.setFont(font)
        fm = QFontMetrics(font)
        name = gl.name
        if gl.is_liked:
            p.drawPixmap(tx, r.y() + 12 + (fm.height() - 14) // 2, icons.pixmap("heart-fill", 14, t.accent))
            tx += 20
            tw -= 20
        p.setPen(QColor(t.text))
        p.drawText(QRect(tx, r.y() + 11, tw, fm.height()), Qt.AlignmentFlag.AlignLeft,
                   fm.elidedText(name, Qt.TextElideMode.ElideRight, tw))
        sub = QFont(option.font)
        sub.setPointSizeF(option.font.pointSizeF() - 1)
        p.setFont(sub)
        p.setPen(QColor(t.text_muted))
        tx = mr.right() + 12
        shared = self.page.ctx.liked_lists.get(lid) if lid.startswith(SHARED) else None
        sub_text = _games_text(len(gl.games) or (shared.game_count if shared else 0))
        if shared is not None and shared.author:
            sub_text = f"by {shared.author} · " + sub_text
        p.drawText(QRect(tx, r.y() + 13 + fm.height(), r.right() - tx - 8, 18), Qt.AlignmentFlag.AlignLeft,
                   fm.elidedText(sub_text, Qt.TextElideMode.ElideRight, r.right() - tx - 8))
        p.restore()


class ListsView(QListWidget):
    """The lists, in the player's order: drag to reorder (Liked stays on top), drop games on a list to add them."""

    reordered = Signal(list)            # list ids in the new order
    games_dropped = Signal(str, list)   # list id, [GameRef]

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("ListsView")
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setAcceptDrops(True)
        self._hot: Optional[QListWidgetItem] = None

    def _set_hot(self, item: Optional[QListWidgetItem]) -> None:
        if item is self._hot:
            return
        for it in (self._hot, item):
            if it is not None:
                it.setData(Qt.ItemDataRole.UserRole + 9, it is item)
        self._hot = item

    def dragEnterEvent(self, e) -> None:  # noqa: N802
        if e.source() is not self and e.mimeData().hasFormat(MIME):
            e.acceptProposedAction()
            return
        super().dragEnterEvent(e)

    def dragMoveEvent(self, e) -> None:  # noqa: N802
        if e.source() is not self and e.mimeData().hasFormat(MIME):
            item = self.itemAt(e.position().toPoint())
            self._set_hot(item)
            if item is not None:
                e.setDropAction(Qt.DropAction.CopyAction)
                e.accept()
            else:
                e.ignore()
            return
        super().dragMoveEvent(e)

    def dragLeaveEvent(self, e) -> None:  # noqa: N802
        self._set_hot(None)
        super().dragLeaveEvent(e)

    def dropEvent(self, e) -> None:  # noqa: N802
        self._set_hot(None)
        if e.source() is not self and e.mimeData().hasFormat(MIME):
            item = self.itemAt(e.position().toPoint())
            refs = refs_from_mime(e.mimeData())
            if item is not None and refs:
                e.setDropAction(Qt.DropAction.CopyAction)
                e.accept()
                self.games_dropped.emit(item.data(ROLE_LIST), refs)
            else:
                e.ignore()
            return
        super().dropEvent(e)
        QTimer.singleShot(0, lambda: self.reordered.emit([self.item(i).data(ROLE_LIST) for i in range(self.count())]))


# ---------------------------------------------------------------- right: games in the chosen list
class GameRow(QWidget):
    """One game in a list: picture, title, where it is, and Open (in the library) or Get (itch.io)."""

    def __init__(self, page: "GameListsPage", ref: GameRef, pos: int, readonly: bool = False) -> None:
        super().__init__()
        self.ref = ref
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(12)
        t = theme.tokens()
        num = QLabel(f"{pos}")
        num.setObjectName("Badge")
        num.setFixedWidth(22)
        num.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        num.setStyleSheet(f"color: {t.text_muted};")
        lay.addWidget(num)
        pic = QLabel()
        pic.setFixedSize(72, 40)
        pic.setStyleSheet(f"background: #000; border: 1px solid {t.border};")
        path = ref_picture(page.ctx, ref)
        if path is not None:
            pm = QPixmap(str(path))
            if not pm.isNull():
                pic.setPixmap(pm.scaled(QSize(70, 38), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                        Qt.TransformationMode.SmoothTransformation).copy(0, 0, 70, 38))
        elif ref.cover_url:
            page.request_cover(ref.cover_url)
        lay.addWidget(pic)
        col = QVBoxLayout()
        col.setSpacing(1)
        rec = page.ctx.library.get(ref.library_id) if ref.library_id and ref.library_id in page.ctx.library else None
        title = QLabel(rec.title if rec is not None else (ref.title or ref.itch_url or "Unknown game"))
        title.setStyleSheet("font-weight: 600;")
        col.addWidget(title)
        author = ""
        if ref.itch_url:
            host = ref.itch_url.split("//", 1)[-1].split("/", 1)[0]
            author = host.split(".")[0] if host.endswith("itch.io") and host.count(".") >= 2 else ""
        if rec is not None:
            where = f"In your library · {rec.sys.label} · {human_size(rec.size_bytes)}"
        elif ref.itch_url:
            where = "On itch.io" + (f" · by {author}" if author else "") + " · not in your library yet"
        else:
            where = "No longer in your library"
        sub = QLabel(where)
        sub.setObjectName("Muted")
        col.addWidget(sub)
        lay.addLayout(col, 1)
        self.action = None
        if rec is not None:
            self.action = button("Open")
            self.action.setToolTip("Open this game's details")
            self.action.clicked.connect(lambda: page.open_game.emit(rec.id))
        elif ref.itch_url:
            self.action = primary_button("Get", "download")
            self.action.setToolTip("Show this game in Discover, where you can download it")
            self.action.clicked.connect(lambda: page.get_requested.emit(ref))
        if self.action is not None:
            lay.addWidget(self.action)
        if readonly:
            return
        rm = button("", "cross", kind="Flat")
        rm.setToolTip("Remove from this list")
        rm.setFixedWidth(34)
        rm.clicked.connect(lambda: page.remove_games([ref.key]))
        lay.addWidget(rm)


class GamesView(QListWidget):
    """Games of one list: drag to reorder, drop games from the Library / Discover to add them where dropped."""

    reordered = Signal(list)            # keys in the new order
    games_dropped = Signal(list, int)   # [GameRef], row

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("ListGames")
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)

    def _external(self, e) -> bool:
        return e.source() is not self and e.mimeData().hasFormat(MIME)

    def dragEnterEvent(self, e) -> None:  # noqa: N802
        if self._external(e):
            e.setDropAction(Qt.DropAction.CopyAction)
            e.accept()
            return
        super().dragEnterEvent(e)

    def dragMoveEvent(self, e) -> None:  # noqa: N802
        if self._external(e):
            e.setDropAction(Qt.DropAction.CopyAction)
            e.accept()
            return
        super().dragMoveEvent(e)

    def drop_row(self, pos) -> int:
        it = self.itemAt(pos)
        if it is None:
            return self.count()
        row = self.row(it)
        rect = self.visualItemRect(it)
        return row + (1 if pos.y() > rect.center().y() else 0)

    def dropEvent(self, e) -> None:  # noqa: N802
        if self._external(e):
            refs = refs_from_mime(e.mimeData())
            e.setDropAction(Qt.DropAction.CopyAction)
            e.accept()
            if refs:
                self.games_dropped.emit(refs, self.drop_row(e.position().toPoint()))
            return
        super().dropEvent(e)
        QTimer.singleShot(0, lambda: self.reordered.emit([self.item(i).data(ROLE_KEY) for i in range(self.count())]))


def ask_remove_from_community(parent: QWidget, name: str) -> bool:
    """A shared list is being deleted here: remove the community copy too? (default yes)"""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("Also remove it from Community?")
    box.setText("Also remove it from Community?")
    box.setInformativeText(f"“{name}” is shared. Remove it from the PSPURP community as well? If you keep it, "
                           "it stays up as it is now and no longer changes.")
    yes = box.addButton("Remove from Community", QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Keep it shared", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(yes)
    run_modal(box)
    return box.clickedButton() is yes


# ---------------------------------------------------------------- the page
class GameListsPage(QWidget):
    open_game = Signal(str)          # library game id
    get_requested = Signal(object)   # GameRef of a game not in the library: show it in Discover
    community_requested = Signal(str)   # server id of a liked shared list: open it in Community

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.current_id = LIKED_ID
        self._mosaics: dict[tuple, QPixmap] = {}
        self._covers = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(*theme.PAGE_MARGINS)
        lay.setSpacing(theme.PAGE_GAP)
        head = QHBoxLayout()
        head.setSpacing(theme.BAR_GAP)
        col = QVBoxLayout()
        col.setSpacing(theme.TITLE_GAP)
        col.addWidget(title_label("Game lists"))
        self.count_label = subtitle_label("")
        col.addWidget(self.count_label)
        head.addLayout(col, 1)
        self.new_btn = primary_button("New list", "plus")
        self.new_btn.clicked.connect(self.new_list)
        head.addWidget(self.new_btn, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)
        if ctx.lists.notice:
            lay.addWidget(muted_label(ctx.lists.notice))

        split = QSplitter()
        split.setChildrenCollapsible(False)
        self.lists_view = ListsView()
        self.lists_view.setItemDelegate(ListDelegate(self))
        self.lists_view.setMinimumWidth(theme.sp(45))
        self.lists_view.setMaximumWidth(330)
        self.lists_view.currentItemChanged.connect(self._list_picked)
        self.lists_view.reordered.connect(self._lists_reordered)
        self.lists_view.games_dropped.connect(self._dropped_on_list)
        self.lists_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.lists_view.customContextMenuRequested.connect(self._list_menu)
        split.addWidget(self.lists_view)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(16, 0, 0, 0)
        rl.setSpacing(10)
        top = QHBoxLayout()
        top.setSpacing(16)
        self.cover = QLabel()
        self.cover.setFixedSize(MOSAIC_BIG + QSize(2, 2))
        top.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignTop)
        info = QVBoxLayout()
        info.setSpacing(4)
        self.name = section_label("")
        self.name.setWordWrap(True)
        info.addWidget(self.name)
        self.meta = muted_label("")
        info.addWidget(self.meta)
        btns = ResponsiveRow()   # labels give way to icons (tooltips) before the row can force the window wider
        self.rename_btn = button("Rename", "file")
        self.rename_btn.clicked.connect(lambda: self.rename_list(self.current_id))
        btns.add(self.rename_btn, compact=True)
        self.delete_btn = button("Delete list", "trash", kind="Danger")
        self.delete_btn.clicked.connect(lambda: self.delete_list(self.current_id))
        btns.add(self.delete_btn, compact=True)
        self.share_btn = button("Share", "users")
        self.share_btn.setToolTip("Publish this list on the PSPURP community (or update / unpublish it)")
        self.share_btn.clicked.connect(self.share_list)
        btns.add(self.share_btn, compact=True)
        self.copy_btn = primary_button("Copy to my lists", "plus")
        self.copy_btn.setToolTip("Make your own copy of this list, which you can change")
        self.copy_btn.clicked.connect(lambda: self.copy_shared(self.current_id))
        btns.add(self.copy_btn, compact=True)
        self.community_btn = button("Open in Community", "users")
        self.community_btn.clicked.connect(lambda: self.open_in_community(self.current_id))
        btns.add(self.community_btn, compact=True)
        self.unlike_btn = button("Unlike", "heart")
        self.unlike_btn.setToolTip("Take back your like; the list leaves this page")
        self.unlike_btn.clicked.connect(lambda: self.unlike_shared(self.current_id))
        btns.add(self.unlike_btn, compact=True)
        btns.add_stretch(1)
        # a shared list: is the community copy up to date? (the state on its own line, so it never squeezes)
        share_col = QVBoxLayout()
        share_col.setContentsMargins(0, 0, 0, 0)
        share_col.setSpacing(theme.sp(1))
        share_row = QHBoxLayout()
        share_row.setContentsMargins(0, 0, 0, 0)
        share_row.setSpacing(theme.BAR_GAP)
        self.share_state = muted_label("")
        share_col.addWidget(self.share_state)
        self.share_retry = button("Retry", "sync")
        self.share_retry.clicked.connect(lambda: self.list_sync.retry(self.current_id))
        share_row.addWidget(self.share_retry)
        self.share_auto = QCheckBox("Update automatically")
        self.share_auto.setToolTip("Send your changes to the community copy of this list about 30 seconds after "
                                   "you stop editing")
        self.share_auto.toggled.connect(lambda on: self.list_sync.set_auto(self.current_id, on))
        share_row.addWidget(self.share_auto)
        share_row.addStretch(1)
        share_col.addLayout(share_row)
        self.share_box = QWidget()
        self.share_box.setLayout(share_col)
        info.addWidget(self.share_box)
        info.addStretch(1)
        info.addWidget(btns)
        top.addLayout(info, 1)
        rl.addLayout(top)
        self.notes = QPlainTextEdit()
        self.notes.setPlaceholderText("Notes about this list: what ties these games together, who it's for…")
        self.notes.setFixedHeight(64)
        self.notes.setTabChangesFocus(True)
        self._notes_timer = QTimer(self)
        self._notes_timer.setSingleShot(True)
        self._notes_timer.setInterval(700)
        self._notes_timer.timeout.connect(self._save_notes)
        self.notes.textChanged.connect(self._notes_timer.start)
        rl.addWidget(self.notes)
        self.games_stack = QStackedWidget()
        self.games_view = GamesView()
        self.games_view.reordered.connect(self._games_reordered)
        self.games_view.games_dropped.connect(self._dropped_in_list)
        self.games_view.itemDoubleClicked.connect(self._row_activated)
        self.games_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.games_view.customContextMenuRequested.connect(self._game_menu)
        QShortcut(QKeySequence.StandardKey.Delete, self.games_view, activated=self._remove_selected,
                  context=Qt.ShortcutContext.WidgetShortcut)
        self.games_stack.addWidget(self.games_view)
        self.empty = GamesView()   # an empty list still takes drops
        self.empty.games_dropped.connect(self._dropped_in_list)
        el = QVBoxLayout(self.empty.viewport())
        el.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_icon = QLabel()
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        el.addWidget(self.empty_icon)
        self.empty_text = muted_label(DROP_HINT)
        self.empty_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_text.setFixedWidth(380)
        el.addWidget(self.empty_text, 0, Qt.AlignmentFlag.AlignHCenter)
        self.games_stack.addWidget(self.empty)
        rl.addWidget(self.games_stack, 1)
        self.footer = muted_label("Drag games to change their order. Drop games from the Library or Discover to add them.")
        rl.addWidget(self.footer)
        split.addWidget(right)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([260, 700])
        lay.addWidget(split, 1)

        from .list_sync import attach
        self.list_sync = attach(ctx)
        self.list_sync.changed.connect(self._share_changed)
        ctx.lists_changed.connect(self.refresh)
        ctx.library_changed.connect(self.refresh)
        self.refresh()

    # --- pictures -------------------------------------------------------------
    def mosaic_for(self, gl: GameList, size: QSize, dpr: float = 1.0) -> QPixmap:
        key = (gl.id, gl.updated, len(gl.games), tuple(g.key for g in gl.games[:4]), size.width(), size.height(), dpr,
               theme.tokens().dark, self._covers_seen)
        pm = self._mosaics.get(key)
        if pm is None:
            pm = mosaic(self.ctx, gl, size, dpr)
            if len(self._mosaics) > 100:
                self._mosaics.clear()
            self._mosaics[key] = pm
        return pm

    _covers_seen = 0

    def request_cover(self, url: str) -> None:
        """A list game's itch.io cover isn't cached yet: fetch it in the background, then repaint."""
        if self._covers is None:
            from .discover_page import CoverLoader
            self._covers = CoverLoader(self.ctx.itch_http, self)
            self._covers.loaded.connect(self._cover_loaded)
        self._covers.request(url)

    def _cover_loaded(self, _url: str, path: str) -> None:
        if path:
            self._covers_seen += 1
            QTimer.singleShot(150, self.refresh)

    # --- filling ----------------------------------------------------------------
    def refresh(self) -> None:
        lists = self.ctx.lists
        self._lib_index = None
        if self.list_for(self.current_id) is None:
            self.current_id = LIKED_ID
        self.lists_view.blockSignals(True)
        self.lists_view.clear()
        for gl in lists.lists:
            it = QListWidgetItem(gl.name)
            it.setData(ROLE_LIST, gl.id)
            it.setToolTip(gl.description or gl.name)
            flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDropEnabled
            if not gl.is_liked:
                flags |= Qt.ItemFlag.ItemIsDragEnabled
            it.setFlags(flags)
            self.lists_view.addItem(it)
            if gl.id == self.current_id:
                self.lists_view.setCurrentItem(it)
        liked_lists = self.ctx.liked_lists.items
        if liked_lists:
            head = QListWidgetItem("Liked lists")
            head.setData(ROLE_LIST, HEADER_ID)
            head.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.lists_view.addItem(head)
        for ll in liked_lists:
            it = QListWidgetItem(ll.name)
            it.setData(ROLE_LIST, SHARED + ll.id)
            it.setToolTip(f"{ll.name} by {ll.author}: a shared list you liked (read-only)")
            it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            self.lists_view.addItem(it)
            if SHARED + ll.id == self.current_id:
                self.lists_view.setCurrentItem(it)
        self.lists_view.blockSignals(False)
        own = len(lists.lists) - 1
        liked = len(lists.liked.games)
        self.count_label.setText(("No lists of your own yet" if not own else f"{own} list" + ("" if own == 1 else "s"))
                                 + f" · {liked} liked game" + ("" if liked == 1 else "s"))
        self._show_list()

    def current(self) -> GameList:
        gl = self.list_for(self.current_id)
        return gl if gl is not None else self.ctx.lists.get(LIKED_ID)

    _lib_index = None

    def list_for(self, list_id: str) -> Optional[GameList]:
        """One of the player's lists, or a liked shared list (read-only, its games linked to the library)."""
        if not list_id or list_id == HEADER_ID:
            return None
        if not list_id.startswith(SHARED):
            try:
                return self.ctx.lists.get(list_id)
            except ListError:
                return None
        ll = self.ctx.liked_lists.get(list_id)
        if ll is None:
            return None
        if self._lib_index is None:
            idx = {}
            for r in self.ctx.library.games():
                if r.itch_url:
                    idx[norm_url(r.itch_url)] = r.id
                if r.itch_game_id:
                    idx[f"id:{r.itch_game_id}"] = r.id
            self._lib_index = idx
        gl = ll.as_game_list()
        for g in gl.games:
            g.library_id = self._lib_index.get(g.itch_url) or self._lib_index.get(f"id:{g.itch_game_id}") or ""
        return gl

    @property
    def readonly(self) -> bool:
        return self.current_id.startswith(SHARED)

    def _show_list(self) -> None:
        gl = self.current()
        dpr = self.devicePixelRatioF()
        t = theme.tokens()
        big = QPixmap(round((MOSAIC_BIG.width() + 2) * dpr), round((MOSAIC_BIG.height() + 2) * dpr))
        big.setDevicePixelRatio(dpr)
        big.fill(QColor(t.border))
        p = QPainter(big)
        p.drawPixmap(1, 1, self.mosaic_for(gl, MOSAIC_BIG, dpr))
        p.end()
        self.cover.setPixmap(big)
        self.name.setText(gl.name)
        ro = self.readonly
        shared = self.ctx.liked_lists.get(self.current_id) if ro else None
        bits = [_games_text(len(gl.games) or (shared.game_count if shared else 0))]
        if shared is not None:
            bits = ([f"by {shared.author}"] if shared.author else []) + bits + ["a shared list you liked (read-only)"]
        elif gl.is_liked:
            bits.append("Built in: every game you ♥ goes here")
        elif _when(gl.updated):
            bits.append("changed " + _when(gl.updated))
        self.meta.setText(" · ".join(bits))
        self.rename_btn.setVisible(not gl.is_liked and not ro)
        self.delete_btn.setVisible(not gl.is_liked and not ro)
        self.share_btn.setVisible(not ro)
        self._show_share_state()
        for b in (self.copy_btn, self.community_btn, self.unlike_btn):
            b.setVisible(ro)
        self.notes.setReadOnly(ro)
        self.games_view.setDragEnabled(not ro)
        self.games_view.setAcceptDrops(not ro)
        if not self.notes.hasFocus() and self.notes.toPlainText() != gl.description:
            self.notes.blockSignals(True)
            self.notes.setPlainText(gl.description)
            self.notes.blockSignals(False)
        self.notes.setVisible(not gl.is_liked and not (ro and not gl.description))
        sel = {self.games_view.item(i).data(ROLE_KEY) for i in range(self.games_view.count())
               if self.games_view.item(i).isSelected()}
        self.games_view.clear()
        for i, ref in enumerate(gl.games):
            it = QListWidgetItem()
            it.setData(ROLE_KEY, ref.key)
            it.setSizeHint(QSize(100, 58))
            self.games_view.addItem(it)
            self.games_view.setItemWidget(it, GameRow(self, ref, i + 1, readonly=ro))
            it.setSelected(ref.key in sel)
        self.empty_icon.setPixmap(icons.pixmap("heart" if gl.is_liked else "lists", 48, t.text_muted))
        self.empty_text.setText(SHARED_HINT if ro else LIKED_HINT if gl.is_liked else DROP_HINT)
        self.empty_text.setMinimumHeight(max(self.empty_text.heightForWidth(380), 0))
        self.games_stack.setCurrentWidget(self.games_view if gl.games else self.empty)
        self.footer.setText("Get a game to see it in Discover, or copy the list to change it." if ro else
                            "Drag games to change their order. Drop games from the Library or Discover to add them.")
        self.footer.setVisible(bool(gl.games))

    def _share_changed(self, list_id: str) -> None:
        if list_id == self.current_id:
            self._show_share_state()

    def _show_share_state(self) -> None:
        from pspurp.core import list_sharing as ls
        sh = self.list_sync.sharing
        s = None if self.readonly else sh.get(self.current_id)
        self.share_box.setVisible(s is not None)
        if s is None:
            return
        st = sh.status(self.current_id)
        text = ls.STATUS_TEXT[st]
        if st == ls.FAILED and s.error:
            text += f": {s.error}"
        self.share_state.setText(text)
        self.share_state.setToolTip(s.error if s.error else "")
        self.share_retry.setText("Update now" if st == ls.MANUAL else "Retry")
        self.share_retry.setVisible(st in (ls.FAILED, ls.MANUAL, ls.OFFLINE))
        self.share_auto.blockSignals(True)
        self.share_auto.setChecked(s.auto)
        self.share_auto.blockSignals(False)

    # --- list actions --------------------------------------------------------------
    def _list_picked(self, item: Optional[QListWidgetItem], _prev=None) -> None:
        if item is None or item.data(ROLE_LIST) == HEADER_ID:
            return
        self._save_notes()
        self.current_id = item.data(ROLE_LIST)
        self._show_list()

    def select_list(self, list_id: str) -> None:
        self._save_notes()
        self.current_id = list_id
        self.refresh()

    def new_list(self) -> None:
        gl = ask_new_list(self, self.ctx)
        if gl is not None:
            self.select_list(gl.id)
            self.notes.setFocus()

    def rename_list(self, list_id: str) -> None:
        try:
            gl = self.ctx.lists.get(list_id)
        except ListError:
            return
        if gl.is_liked:
            return
        name, ok = QInputDialog.getText(self, "Rename list", "New name:", text=gl.name)
        if not ok:
            return
        try:
            self.ctx.lists.rename(list_id, name)
        except ListError as e:
            show_error(self, str(e))
            return
        self.ctx.lists_changed.emit()

    def share_list(self) -> None:
        """Publish / update / unpublish the shown list on the community server (ui/community_page.py)."""
        from .community_page import ShareDialog
        run_modal(ShareDialog(self.ctx, self.current(), self))

    def delete_list(self, list_id: str, ask: bool = True) -> None:
        try:
            gl = self.ctx.lists.get(list_id)
        except ListError:
            return
        if gl.is_liked:
            return
        if ask and not confirm(self, "Delete this list?",
                               f"“{gl.name}” and its notes are deleted. The games themselves stay where they are.",
                               yes="Delete list", destructive=True):
            return
        if self.list_sync.sharing.is_shared(list_id):
            remove = not ask or ask_remove_from_community(self, gl.name)
            self.list_sync.deleted(list_id, remove)
        self.ctx.lists.delete(list_id)
        self.ctx.lists_changed.emit()

    def move_list(self, list_id: str, delta: int) -> None:
        ids = [gl.id for gl in self.ctx.lists.lists]
        self.ctx.lists.move_list(list_id, ids.index(list_id) + delta)
        self.ctx.lists_changed.emit()

    def _lists_reordered(self, ids: list) -> None:
        self.ctx.lists.reorder_lists([i for i in ids if i in self.ctx.lists])
        self.ctx.lists_changed.emit()

    def _list_menu(self, pos) -> None:
        item = self.lists_view.itemAt(pos)
        if item is None:
            return
        lid = item.data(ROLE_LIST)
        menu = QMenu(self)
        if lid.startswith(SHARED):
            menu.addAction("Copy to my lists…").triggered.connect(lambda: self.copy_shared(lid))
            menu.addAction(icons.icon("users", 16), "Open in Community").triggered.connect(
                lambda: self.open_in_community(lid))
            menu.addSeparator()
            menu.addAction(icons.icon("heart", 16, theme.tokens().accent), "Unlike").triggered.connect(
                lambda: self.unlike_shared(lid))
            menu.exec(self.lists_view.viewport().mapToGlobal(pos))
            return
        if lid == HEADER_ID:
            return
        gl = self.ctx.lists.get(lid)
        if gl.is_liked:
            menu.addAction("The Liked list is built in").setEnabled(False)
        else:
            idx = self.ctx.lists.lists.index(gl)
            menu.addAction("Rename…").triggered.connect(lambda: self.rename_list(lid))
            up = menu.addAction("Move up")
            up.setEnabled(idx > 1)
            up.triggered.connect(lambda: self.move_list(lid, -1))
            down = menu.addAction("Move down")
            down.setEnabled(idx < len(self.ctx.lists.lists) - 1)
            down.triggered.connect(lambda: self.move_list(lid, 1))
            menu.addSeparator()
            menu.addAction(icons.icon("trash", 16, theme.tokens().danger), "Delete list…").triggered.connect(
                lambda: self.delete_list(lid))
        menu.exec(self.lists_view.viewport().mapToGlobal(pos))

    def _save_notes(self) -> None:
        self._notes_timer.stop()
        try:
            gl = self.current()
        except ListError:
            return
        if gl.is_liked or self.readonly or self.notes.toPlainText().rstrip() == gl.description:
            return
        self.ctx.lists.set_description(gl.id, self.notes.toPlainText())
        self.lists_view.viewport().update()

    # --- games -------------------------------------------------------------------
    def _dropped_on_list(self, list_id: str, refs: list) -> None:
        if list_id == HEADER_ID or list_id.startswith(SHARED):
            return
        if list_id == LIKED_ID:
            for r in refs:
                self.ctx.lists.set_liked(r, True)
            self.ctx.lists_changed.emit()
        else:
            self.ctx.add_to_list(list_id, refs)

    def _dropped_in_list(self, refs: list, row: int) -> None:
        if self.readonly:
            return
        gl = self.current()
        if gl.is_liked:
            for r in refs:
                self.ctx.lists.set_liked(r, True)
            self.ctx.lists_changed.emit()
            return
        self.ctx.add_to_list(gl.id, refs, row)

    def _games_reordered(self, keys: list) -> None:
        if self.readonly:
            self._show_list()
            return
        self.ctx.lists.reorder_games(self.current_id, keys)
        self.ctx.lists_changed.emit()

    def remove_games(self, keys: list) -> None:
        if self.readonly:
            return
        for k in keys:
            self.ctx.lists.remove_game(self.current_id, k)
        self.ctx.lists_changed.emit()

    def _remove_selected(self) -> None:
        keys = [it.data(ROLE_KEY) for it in self.games_view.selectedItems()]
        if keys:
            self.remove_games(keys)

    # --- liked shared lists ---------------------------------------------------------
    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self.ctx.refresh_liked_lists()

    def copy_shared(self, list_id: str) -> Optional[GameList]:
        ll = self.ctx.liked_lists.get(list_id)
        if ll is None:
            return None
        name, ok = QInputDialog.getText(self, "Copy to my lists", "Name of your copy:", text=ll.name)
        if not ok or not name.strip():
            return None
        return self._copy(ll, name)

    def _copy(self, ll, name: str) -> Optional[GameList]:
        try:
            gl = self.ctx.lists.create(name)
            note = f"(copied from {ll.author or 'a player'}'s shared list on PSPURP community)"
            self.ctx.lists.set_description(gl.id, f"{ll.description}\n\n{note}" if ll.description else note)
        except ListError as e:
            show_error(self, str(e))
            return None
        self.ctx.add_to_list(gl.id, [GameRef(itch_game_id=g.itch_game_id, itch_url=g.itch_url, title=g.title,
                                             cover_url=g.cover_url) for g in ll.games])
        self.select_list(gl.id)
        return gl

    def open_in_community(self, list_id: str) -> None:
        ll = self.ctx.liked_lists.get(list_id)
        if ll is not None:
            self.community_requested.emit(ll.id)

    def unlike_shared(self, list_id: str) -> None:
        ll = self.ctx.liked_lists.get(list_id)
        if ll is None:
            return
        from .community_page import _api, _bg
        self.unlike_btn.setEnabled(False)

        def done(_count) -> None:
            self.unlike_btn.setEnabled(True)
            self.ctx.liked_lists.remove(ll.id)
            self.ctx.lists_changed.emit()

        def fail(msg: str) -> None:
            self.unlike_btn.setEnabled(True)
            show_error(self, msg)
        _bg(self, lambda: _api(self.ctx).like_list(ll.id, False), done, fail)

    def move_game(self, key: str, index: int) -> None:
        self.ctx.lists.move_game(self.current_id, key, index)
        self.ctx.lists_changed.emit()

    def _ref(self, key: str) -> Optional[GameRef]:
        gl = self.current()
        i = gl.index_of_key(key)
        return gl.games[i] if i >= 0 else None

    def _row_activated(self, item: QListWidgetItem) -> None:
        w = self.games_view.itemWidget(item)
        if w is not None and w.action is not None:
            w.action.click()

    def _game_menu(self, pos) -> None:
        item = self.games_view.itemAt(pos)
        if item is None:
            return
        key = item.data(ROLE_KEY)
        ref = self._ref(key)
        if ref is None:
            return
        gl = self.current()
        idx = gl.index_of_key(key)
        menu = QMenu(self)
        w = self.games_view.itemWidget(item)
        if w is not None and w.action is not None:
            menu.addAction("Open" if w.action.text() == "Open" else "Get on itch.io…").triggered.connect(w.action.click)
        if ref.itch_url:
            from .discover_page import open_url
            menu.addAction(icons.icon("external", 16), "Open on itch.io").triggered.connect(lambda: open_url(ref.itch_url))
        if self.readonly:
            liked = self.ctx.lists.is_liked(ref)
            menu.addAction(icons.icon("heart" if liked else "heart-fill", 16, theme.tokens().accent),
                           "Unlike" if liked else "Like").triggered.connect(lambda: self.ctx.toggle_like(ref))
            menu.exec(self.games_view.viewport().mapToGlobal(pos))
            return
        menu.addSeparator()
        for text, to, ok in (("Move to top", 0, idx > 0), ("Move up", idx - 1, idx > 0),
                             ("Move down", idx + 1, idx < len(gl.games) - 1),
                             ("Move to bottom", len(gl.games) - 1, idx < len(gl.games) - 1)):
            a = menu.addAction(text)
            a.setEnabled(ok)
            a.triggered.connect(lambda _c=False, to=to: self.move_game(key, to))
        menu.addSeparator()
        if not gl.is_liked:
            liked = self.ctx.lists.is_liked(ref)
            menu.addAction(icons.icon("heart" if liked else "heart-fill", 16, theme.tokens().accent),
                           "Unlike" if liked else "Like").triggered.connect(lambda: self.ctx.toggle_like(ref))
        menu.addAction(icons.icon("cross", 16), "Unlike (remove from Liked)" if gl.is_liked else "Remove from this list"
                       ).triggered.connect(lambda: self.remove_games([key]))
        menu.exec(self.games_view.viewport().mapToGlobal(pos))


# ---------------------------------------------------------------- placeholders
class ComingSoonPage(QWidget):
    """A sidebar section that isn't built yet: its name, one line about it, "Coming soon"."""

    def __init__(self, title: str, icon_name: str, line: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(*theme.PAGE_MARGINS)
        lay.setSpacing(theme.PAGE_GAP)
        lay.addWidget(title_label(title))
        lay.addStretch(1)
        mid = QVBoxLayout()
        mid.setSpacing(12)
        mid.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon = QLabel()
        self.icon_name = icon_name
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.retheme()
        mid.addWidget(self.icon)
        soon = QLabel("COMING SOON")
        soon.setObjectName("Badge")
        soon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.soon = soon
        mid.addWidget(soon, 0, Qt.AlignmentFlag.AlignHCenter)
        text = subtitle_label(line)
        text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        text.setFixedWidth(400)
        text.setMinimumHeight(max(text.heightForWidth(400), 0))
        mid.addWidget(text, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addLayout(mid)
        lay.addStretch(2)
        self.retheme()

    def retheme(self) -> None:
        t = theme.tokens()
        self.icon.setPixmap(icons.pixmap(self.icon_name, 56, t.text_muted))
        if hasattr(self, "soon"):
            self.soon.setStyleSheet(f"color: {t.accent}; border: 1px solid {t.edge}; background: {t.sel}; padding: 5px 10px;")
