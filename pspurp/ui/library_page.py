"""Library page: searchable grid / list of games with status chips, and the empty state."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QRect, QSize, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLabel, QLineEdit, QListView, QMenu, QStackedWidget, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget)

from pspurp.core import (GameRecord, GameStatus, PSPURPError, SyncState, dates, game_index, game_updates, human_size,
                         plural, runlog, storage, systems, translate)
from pspurp.core.lists import GameRef

from . import icons, theme
from .context import AppContext
from .lists_ui import (HEART, SLIM_H, add_list_actions, lists_badge_width, lists_tip, paint_heart, paint_lists_badge,
                       refs_mime)
from .widgets import (EmptyState, FitGrid, ResponsiveRow, ToolIconButton, button, fit_control, fit_text_width,
                      confirm, name_list, page_layout, paint_chip, pixmap_from_file, primary_button, show_error, status_chip_kind,
                      subtitle_label, sync_chip, title_block)
from .widgets import run_modal

ROLE_ID = Qt.ItemDataRole.UserRole + 1
ROLE_RECORD = Qt.ItemDataRole.UserRole + 2
PC_ONLY_CHIP = "PC only"
UPDATE_CHIP = "Update available"     # a newer version is on itch.io (core/game_updates.py)
KEEP_PC_ONLY_TEXT = "Keep on PC only (don't put it on the PSP)"
# shorter forms for two chips sharing an edge of a narrow card's picture (the tooltip has the full words)
SHORT_CHIP = {"PSP version only": "PSP only", UPDATE_CHIP: "New version", "Out of memory": "No memory"}
# a grid card's short sync chip, by sync_chip kind: "Sync needed" (not "Update") so it can't be read as the itch.io
# "New version" chip; it says what fixes it, like the "Need an update on the PSP" filter
GRID_SYNC_CHIP = {"ok": "On PSP", "warn": "Sync needed", "neutral": "Not on PSP"}
LIST_TITLE_MIN = 120   # list rows: the title keeps at least this much room; chips that don't fit are left out
VIEW_KEY = "library_view"   # Settings.extra: {"sort": one of SORTS, "view": "grid" (default) | "list"}
# the order of the games (remembered); every order ends on the title, so equal games stay A–Z
SORTS = (("name", "Name"), ("added", "Recently added"), ("size", "Largest first"), ("system", "System"),
         ("attention", "Needs attention first"))
# "Show" filter: key, menu text, the phrase in "Showing 3 of 9 games: …", the sentence when it has no games (only
# the ones with games are offered, plus the chosen one; the PSP ones once a card was read)
SHOWS = (("", "All games", "", ""),
         ("psp", "On the PSP", "on the PSP", "None of your games are on the PSP"),
         ("not_psp", "Not on the PSP", "not on the PSP", "Every game is on the PSP"),
         ("outdated", "Need an update on the PSP", "need an update on the PSP", "Every game on the PSP is up to date"),
         ("attention", "Need attention", "need attention", "No game needs attention"),
         ("update", "New version on itch.io", "new version on itch.io", "No new versions on itch.io"),
         ("liked", "Liked", "liked", "No liked games"),
         ("lists", "In my lists", "in your lists", "No games in your lists"),
         ("pc_only", "Kept on PC only", "kept on PC only", "No games are kept on PC only"))
LIST_SHOW = "list:"     # + a list's id: the "Show" filter for one of the player's lists
PSP_SHOWS = ("psp", "not_psp", "outdated")
NO_MATCH_TEXT = ("Try another word, or clear the search. The game may be on itch.io: the Discover page can look for "
                 "it there.")


def _popup(menu: QMenu, under: QWidget) -> None:
    """Open a toolbar button's menu under it (one place, so tests can pick an entry without a real popup)."""
    menu.exec(under.mapToGlobal(under.rect().bottomLeft()))


def added_text(rec: GameRecord) -> str:
    """"added 11 Jun 2025" ("" when the date is unknown or unreadable); English month whatever the locale."""
    day = dates.local_text(rec.added)
    return f"added {day}" if day else ""


def row_line(rec: GameRecord) -> str:
    """A list row's second line: "RPG Maker 2000 · 80.0 MB · added 11 Jun 2025"."""
    added = added_text(rec)
    return f"{rec.kind} · {human_size(rec.size_bytes)}" + (f" · {added}" if added else "")


def _added_ts(rec: GameRecord) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(rec.added).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0.0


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

    def own_lists(self, rec: GameRecord) -> list:
        """The player's own lists the game is in (Liked has its heart)."""
        return self.ctx.lists.own_with(GameRef.from_record(rec))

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

    def attention_rank(self, rec: GameRecord) -> int:
        """0 = most urgent: the last run on the PSP failed, needs RTP files, the PSP copy is out of date, a newer
        version on itch.io, compatibility notes; 5 = nothing to do."""
        if self.last_run_for(rec):
            return 0
        if rec.needs_rtp:
            return 1
        if self.sync_states.get(rec.id) == SyncState.OUTDATED:
            return 2
        if game_updates.available(rec):
            return 3
        return 4 if rec.status == GameStatus.WARNINGS else 5

    def matches(self, show: str, rec: GameRecord) -> bool:
        """Is the game in the "Show" filter ``show`` (SHOWS)?"""
        if not show:
            return True
        sync = self.sync_states.get(rec.id)
        if show == "psp":
            return sync in (SyncState.SYNCED, SyncState.OUTDATED, SyncState.ONLY_ON_PSP)
        if show == "not_psp":
            return sync == SyncState.NOT_ON_PSP
        if show == "outdated":
            return sync == SyncState.OUTDATED
        if show == "attention":
            return self.attention_rank(rec) <= 1
        if show == "update":
            return bool(game_updates.available(rec))
        if show == "liked":
            return self.liked(rec)
        if show == "lists":
            return bool(self.own_lists(rec))
        if show.startswith(LIST_SHOW):
            return any(gl.id == show[len(LIST_SHOW):] for gl in self.own_lists(rec))
        if show == "pc_only":
            return not rec.psp_sync
        return True

    def sort_key(self, order: str, rec: GameRecord) -> tuple:
        title = game_index.fold(rec.title)
        if order == "added":
            return (-_added_ts(rec), title)
        if order == "size":
            return (-(rec.size_bytes or 0), title)
        if order == "system":
            return (rec.sys.label.lower(), title)
        if order == "attention":
            return (self.attention_rank(rec), title)
        return (title,)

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
            sync = self.sync_states.get(rec.id)
            status = status_text(rec, rec.id in self.ctx.busy)[0]
            lists = self.own_lists(rec)
            return f"{rec.title}\n{rec.kind} · {human_size(rec.size_bytes)} · {status}" + \
                (f"\n{sync_chip(sync)[0]}" if sync is not None else "") + \
                (f"\n{files}" + (f" · {human_size(freed)} freed" if freed else "") if files else "") + \
                (f"\n{game_updates.describe(upd)}" if upd else "") + \
                (f"\nLast run on the PSP: {self.last_run_for(rec)}" if self.last_run_for(rec) else "") + \
                (f"\n{lists_tip(lists)}" if lists else "")
        return None


class LibraryFilter(QSortFilterProxyModel):
    """Search text (title), the chosen system ("" = all systems) and the "Show" filter (SHOWS) together, in the
    chosen order (SORTS). Like Discover's search: every word must be in the title, case and accents aside
    ("pokemon" finds "Pokémon", "walk winter" finds "Winter Walk")."""

    def __init__(self) -> None:
        super().__init__()
        self.text = ""
        self.words: list[str] = []
        self.system = ""
        self.show = ""
        self.order = "name"

    def set_text(self, text: str) -> None:
        self.text = (text or "").strip().lower()
        self.words = game_index.fold(self.text).split()
        self.invalidate()

    def set_system(self, system_id: str) -> None:
        self.system = system_id or ""
        self.invalidate()

    def set_show(self, show: str) -> None:
        self.show = show or ""
        self.invalidate()

    def set_order(self, order: str) -> None:
        self.order = order if order in dict(SORTS) else "name"
        self.invalidate()
        self.sort(0)

    def lessThan(self, a: QModelIndex, b: QModelIndex) -> bool:  # noqa: N802
        m = self.sourceModel()
        ra, rb = a.data(ROLE_RECORD), b.data(ROLE_RECORD)
        if ra is None or rb is None:
            return False
        return m.sort_key(self.order, ra) < m.sort_key(self.order, rb)

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:  # noqa: N802
        rec = self.sourceModel().index(row, 0, parent).data(ROLE_RECORD)
        if rec is None:
            return False
        if self.system and rec.system != self.system:
            return False
        if self.show and not self.sourceModel().matches(self.show, rec):
            return False
        if not self.words:
            return True
        title = game_index.fold(rec.title)
        return all(w in title for w in self.words)


def system_chip(rec: GameRecord) -> tuple[str, str]:
    """Chip text + kind for the system a game runs on."""
    return rec.sys.label, ("warn" if rec.experimental else "neutral")


MIGHT_NOT_WORK = "Might not work"   # = godot_convert.WARN_TITLE


def status_text(rec: GameRecord, busy: bool) -> tuple[str, str]:
    if busy:
        return "Working…", "info"
    st = rec.status
    if st == GameStatus.WARNINGS and any(getattr(i, "code", "").endswith("_might_not_work")
                                         for i in rec.compat.warnings):
        return MIGHT_NOT_WORK, "warn"     # Godot verdict "warn": features the PSP player lacks (godot.json missing)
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
        view = self.parent()   # a row is as wide as the list (option.rect can be stale: a sideways scroll bar)
        width = view.viewport().width() if isinstance(view, QListView) else option.rect.width()
        return QSize(width or 400, self.ROW_H)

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
            size = human_size(rec.size_bytes)
            sy = ir.bottom() + 8 + fm.height() + 2
            p.drawText(QRect(r.x() + 14, sy, r.width() - 28, 16), Qt.AlignmentFlag.AlignLeft, size)
            # its lists at the right end of the size line: the chips below keep their whole row
            lists = self.model.own_lists(rec)
            lw = lists_badge_width(lists, r.width() - 28 - QFontMetrics(sub).horizontalAdvance(size) - 10)
            paint_lists_badge(p, r.right() - 13 - lw, self.lists_badge_y(option.rect), lists, lw)
            cy = r.bottom() - 28
            stext_sys, skind_sys = system_chip(rec)
            fchip = theme.pixel_font()
            cfm = QFontMetrics(fchip)
            room = r.right() - 8 - (r.x() + 14)
            # status + system must share the card's width: shorten one, then the other, before giving up
            # a plain "Ready" says nothing on a card (most games are): its room goes to where the game is (On PSP)
            if label == "Ready":
                label = ""
            if cfm.horizontalAdvance(label) + cfm.horizontalAdvance(stext_sys) + 30 > room:
                stext_sys = stext_sys.split(" (")[0]   # "LÖVE (experimental)" → "LÖVE" (the warn colour says the rest)
            if cfm.horizontalAdvance(label) + cfm.horizontalAdvance(stext_sys) + 30 > room:
                label = {"Needs RTP files": "Needs RTP", "Ready, with notes": "With notes"}.get(label, label)
            x = r.x() + 14
            if label:
                x += paint_chip(p, x, cy, label, kind, option.font) + 6
            if x + theme.badge_width(stext_sys) <= r.right() - 8:
                x += paint_chip(p, x, cy, stext_sys, skind_sys, option.font) + 6
            if sync is not None:
                stext, skind = sync_chip(sync)
                stext = GRID_SYNC_CHIP.get(skind, stext)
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
            sfm, line = QFontMetrics(sub), row_line(rec)
            # its lists right after the second line's words, which keep at least half of the room
            lists = self.model.own_lists(rec)
            lw = lists_badge_width(lists, max(tw // 2, tw - sfm.horizontalAdvance(line)) - 8)
            line = sfm.elidedText(line, Qt.TextElideMode.ElideRight, tw - (lw + 8 if lw else 0))
            p.drawText(QRect(tx, r.y() + 12 + fm.height(), tw, 16), Qt.AlignmentFlag.AlignLeft, line)
            paint_lists_badge(p, tx + sfm.horizontalAdvance(line) + 8, r.y() + 12 + fm.height(), lists, lw)
            cy = r.y() + (r.height() - (QFontMetrics(theme.pixel_font()).height() + 6)) // 2
            for text, ckind, x in placed:
                paint_chip(p, x, cy, text, ckind, option.font)
        p.restore()

    def lists_badge_y(self, item: QRect) -> int:
        """Top of a grid card's list badge: on the size line, clear of the ♥ above and the chips below."""
        heart, chips = self.heart_rect(item).bottom() + 1, self.card_rect(item).bottom() - 28
        return heart + (chips - heart - SLIM_H) // 2 - 1   # the ♥ has some air of its own below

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
    sync_games_requested = Signal(list)   # game ids: sync just these now (the main window drives the PSP page)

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
        # "Show" filter and order: icon buttons with a menu (the toolbar stays as narrow as before); the filter
        # button stays pressed while a filter is on, and the line under the toolbar says which
        self.show_btn = ToolIconButton("filter", "Show only some games", checkable=True)
        self.show_btn.clicked.connect(self._show_menu)
        bar.add(self.show_btn)
        self.sort_btn = ToolIconButton("sort", "Order: Name")
        self.sort_btn.clicked.connect(self._sort_menu)
        bar.add(self.sort_btn)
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
        self.more_menu.addSeparator()
        self.select_all_action = self.more_menu.addAction("Select all shown games (Ctrl+A)")
        self.select_all_action.setToolTip("Then sync, keep on PC only, add to a list or remove them together. "
                                          "Ctrl-click or Shift-click picks games one by one.")
        self.select_all_action.triggered.connect(lambda: (self.view.setFocus(), self.view.selectAll()))
        self.more_btn.setMenu(self.more_menu)
        bar.add(self.more_btn)
        self.export_btn = button("Export for PSP…", "export")
        self.export_btn.clicked.connect(self.export_requested)
        bar.add(self.export_btn, compact=True)
        self.add_btn = primary_button("Add game", "plus")
        self.add_btn.clicked.connect(self.add_requested)
        bar.add(self.add_btn, compact=True)
        fit_control(self.search, self.system_combo, self.show_btn, self.sort_btn, self.grid_btn, self.list_btn,
                    self.more_btn, self.export_btn, self.add_btn)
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
        # several games selected (Ctrl/Shift-click, Ctrl+A): what they take and what can be done to all of them
        self.sel_bar = ResponsiveRow()
        self.sel_label = subtitle_label("")
        self.sel_bar.add(self.sel_label, 1)
        self.sel_sync_btn = primary_button("Sync to PSP", "sync")
        self.sel_sync_btn.setToolTip("Copy or update just these games on the PSP now (other games wait for the next "
                                     "sync). Needs the PSP connected.")
        self.sel_sync_btn.clicked.connect(lambda: self.sync_games_requested.emit(self.selected_ids()))
        self.sel_bar.add(self.sel_sync_btn, compact=True)
        self.sel_pc_btn = button("Keep on PC only", "")
        self.sel_pc_btn.clicked.connect(self._toggle_pc_only_selected)
        self.sel_bar.add(self.sel_pc_btn)
        self.sel_list_btn = button("Add to list", "lists")
        self.sel_list_btn.clicked.connect(self._list_menu_selected)
        self.sel_bar.add(self.sel_list_btn, compact=True)
        self.sel_remove_btn = button("Remove…", "trash", kind="Danger")
        self.sel_remove_btn.setToolTip("Remove these games from your library (the PSP isn't changed)")
        self.sel_bar.add(self.sel_remove_btn, compact=True)
        self.sel_remove_btn.clicked.connect(self.remove_selected)
        self.sel_clear_btn = button("Clear selection", "cross", kind="Flat")
        self.sel_clear_btn.clicked.connect(lambda: self.view.clearSelection())
        self.sel_bar.add(self.sel_clear_btn, compact=True)
        self.sel_bar.setVisible(False)
        lay.addWidget(self.sel_bar)

        self.stack = QStackedWidget()
        self.view = QListView()
        self.view.setObjectName("LibraryView")
        self.view.setModel(self.proxy)
        self.delegate = GameDelegate(self.model, self.view)
        self.view.setItemDelegate(self.delegate)
        self.fit = FitGrid(self.view, self.delegate, GameDelegate.card_min(), GameDelegate.card_height)
        self.view.setMouseTracking(True)
        self.view.setSelectionMode(QListView.SelectionMode.ExtendedSelection)
        self.view.selectionModel().selectionChanged.connect(self._update_selection)
        # a reset (library reload, grid/list switch) or a filter drops the selection without selectionChanged
        for sig in (self.proxy.modelReset, self.proxy.layoutChanged, self.proxy.rowsRemoved):
            sig.connect(self._update_selection)
        QShortcut(QKeySequence.StandardKey.Delete, self.view, self.remove_selected,
                  context=Qt.ShortcutContext.WidgetShortcut)
        self.view.setUniformItemSizes(True)
        self.view.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)   # cards fit, rows elide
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
        self.no_match = EmptyState("search", "Nothing matches", NO_MATCH_TEXT, "Search on itch.io")
        self.no_match.button.setIcon(icons.icon("compass", 18, theme.tokens().accent_text))
        self.no_match.button.clicked.connect(lambda: self.search_itch_requested.emit(self.search.text().strip()))
        self.stack.addWidget(self.view)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.no_match)
        lay.addWidget(self.stack, 1)
        saved = self._saved_view()
        self.set_grid(saved.get("view") != "list", save=False)
        self.set_order(saved.get("sort", "name"), save=False)
        self.model.modelReset.connect(self._fill_systems)
        self._fill_systems()
        self.model.dataChanged.connect(self._update_state)   # the subtitle's "3 on the PSP" after a card read
        self.model.modelReset.connect(self._update_state)
        self.proxy.rowsInserted.connect(self._update_state)
        self.proxy.rowsRemoved.connect(self._update_state)
        self.proxy.modelReset.connect(self._update_state)
        self.proxy.layoutChanged.connect(self._update_state)
        ctx.lists_changed.connect(self._lists_changed)   # after the model's own slot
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
        self.update_btn.setText(f"Update {plural(n, 'game')}")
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

    # --- order, view and the "Show" filter ------------------------------------
    def _saved_view(self) -> dict:
        v = (getattr(self.ctx.settings, "extra", None) or {}).get(VIEW_KEY)
        return v if isinstance(v, dict) else {}

    def _save_view(self, **kw: str) -> None:
        try:
            self.ctx.settings.extra[VIEW_KEY] = dict(self._saved_view(), **kw)
            self.ctx.settings.save()
        except (OSError, TypeError, AttributeError):
            pass

    def set_order(self, order: str, save: bool = True) -> None:
        """Order the games (SORTS key; unknown → by name); remembered."""
        order = order if order in dict(SORTS) else "name"
        self.proxy.set_order(order)
        self.sort_btn.setToolTip(f"Order: {dict(SORTS)[order]}")
        if save and self._saved_view().get("sort", "name") != order:
            self._save_view(sort=order)

    def set_show(self, show: str) -> None:
        """Show only the games of one SHOWS filter ("" = all); not remembered (a forgotten filter hides games)."""
        show = show if self._show_words(show) else ""
        self.proxy.set_show(show)
        self._show_changed()

    def _show_words(self, show: str) -> tuple:
        """(menu text, phrase, sentence when empty) of a "Show" filter; () for one that doesn't exist (any more)."""
        if show.startswith(LIST_SHOW):
            name = next((gl.name for gl in self.ctx.lists.own if gl.id == show[len(LIST_SHOW):]), "")
            return (f"In “{name}”", f"in “{name}”", f"No games in “{name}”") if name else ()
        return next((s[1:] for s in SHOWS if s[0] == show), ())

    def _show_changed(self) -> None:
        show = self.proxy.show
        self.show_btn.setChecked(bool(show))
        self.show_btn.setToolTip(f"Showing: {self._show_words(show)[0]}" if show else "Show only some games")
        self._update_state()

    def _lists_changed(self) -> None:
        """The chosen list was renamed (its new name is shown) or deleted (all games show again)."""
        if self.proxy.show and not self._show_words(self.proxy.show):
            self.set_show("")
        else:
            self._show_changed()

    def show_counts(self) -> dict[str, int]:
        """Games in each "Show" filter (SHOWS), whole library; the PSP ones only once a card was read."""
        recs = self.model.records
        counts = {"": len(recs)}
        for key, *_ in SHOWS[1:]:
            if key in PSP_SHOWS and not self.model.sync_states:
                continue
            counts[key] = sum(1 for r in recs if self.model.matches(key, r))
        return counts

    def show_options(self) -> list[tuple[str, str]]:
        """The "Show" menu: (key, text) for “All games” and each filter that has games, with its count; the
        chosen one stays while it is empty (a like removed, a sync done), so the menu shows how to get back."""
        counts = self.show_counts()
        return [(key, text if key == "" else f"{text} ({counts.get(key, 0)})") for key, text, *_ in SHOWS
                if key == "" or counts.get(key) or key == self.proxy.show
                or (key == "lists" and self.proxy.show.startswith(LIST_SHOW))]

    def _show_menu(self) -> None:
        self.show_btn.setChecked(bool(self.proxy.show))   # the click toggled it; the menu decides
        menu = QMenu(self.show_btn)
        for key, text in self.show_options():
            if key == "lists":
                sub = menu.addMenu(text)     # ticked like the others while one of its entries is on
                sub.menuAction().setCheckable(True)
                sub.menuAction().setChecked(self.proxy.show == key or self.proxy.show.startswith(LIST_SHOW))
                self._lists_menu(sub)
                continue
            act = menu.addAction(text)
            act.setCheckable(True)
            act.setChecked(key == self.proxy.show)
            act.triggered.connect(lambda _c=False, k=key: self.set_show(k))
            if key == "":
                menu.addSeparator()
        if not self.model.sync_states:
            note = menu.addAction("On the PSP or not: shown after the PSP has been connected once")
            note.setEnabled(False)
        _popup(menu, self.show_btn)

    def _lists_menu(self, menu: QMenu) -> None:
        """"In my lists" of the "Show" menu: any of them, or one (those with games in the library)."""
        recs = self.model.records
        n: dict[str, int] = {}
        for r in recs:
            for gl in self.model.own_lists(r):
                n[gl.id] = n.get(gl.id, 0) + 1
        entries = [("lists", "Any of my lists")]
        entries += [(LIST_SHOW + gl.id, f"{gl.name} ({n.get(gl.id, 0)})".replace("&", "&&")) for gl in self.ctx.lists.own
                    if gl.id in n or self.proxy.show == LIST_SHOW + gl.id]
        for key, text in entries:
            act = menu.addAction(text)
            act.setCheckable(True)
            act.setChecked(key == self.proxy.show)
            act.triggered.connect(lambda _c=False, k=key: self.set_show(k))
            if key == "lists":
                menu.addSeparator()

    def _sort_menu(self) -> None:
        menu = QMenu(self.sort_btn)
        for key, text in SORTS:
            act = menu.addAction(text)
            act.setCheckable(True)
            act.setChecked(key == self.proxy.order)
            act.triggered.connect(lambda _c=False, k=key: self.set_order(k))
        _popup(menu, self.sort_btn)

    def set_grid(self, grid: bool, save: bool = True) -> None:
        """Grid (covers) or list; remembered."""
        if save and grid != self.delegate.grid:
            self._save_view(view="grid" if grid else "list")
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
            self.view.setResizeMode(QListView.ResizeMode.Adjust)   # rows follow the width (a saved list view starts here)
            self.view.setFlow(QListView.Flow.TopToBottom)
            self.view.setWrapping(False)
            self.view.setGridSize(QSize())
            self.view.setSpacing(0)
        self.view.setMovement(QListView.Movement.Static)
        self.view.setDragEnabled(True)   # setMovement(Static) turns dragging off: games drag onto game lists
        self.view.setDragDropMode(QListView.DragDropMode.DragOnly)
        keep = self.selected_ids() if self.view.selectionModel() is not None else []
        self.view.reset()
        self.fit.refit()
        if keep:   # switching grid ↔ list keeps the picked games
            self.select_ids(keep)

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
        self.set_show("")

    def _summary(self) -> tuple[str, str]:
        """Subtitle ("9 games · 604 MB · 3 on the PSP") + its tooltip (where the space goes)."""
        recs = self.model.records
        if not recs:
            return "", ""
        total = sum(r.size_bytes or 0 for r in recs)
        text = f"{plural(len(recs), 'game')} · {human_size(total)}"
        tip = [f"{plural(len(recs), 'game')} {'takes' if len(recs) == 1 else 'take'} {human_size(total)} on this PC."]
        states = self.model.sync_states
        if states:
            on = [r for r in recs if self.model.matches("psp", r)]
            off = [r for r in recs if self.model.matches("not_psp", r) and r.psp_sync]
            text += f" · {len(on)} on the PSP"
            tip.append(f"On the PSP: {plural(len(on), 'game')}, {human_size(sum(r.size_bytes or 0 for r in on))}.")
            if off:
                tip.append(f"Not on the PSP yet: {plural(len(off), 'game')}, "
                           f"{human_size(sum(r.size_bytes or 0 for r in off))} (the next sync copies them).")
        by_sys: dict[str, list[int]] = {}
        for r in recs:
            n_size = by_sys.setdefault(r.sys.label, [0, 0])
            n_size[0] += 1
            n_size[1] += r.size_bytes or 0
        if len(by_sys) > 1:
            tip.append("")
            tip += [f"{label}: {plural(n, 'game')}, {human_size(size)}"
                    for label, (n, size) in sorted(by_sys.items(), key=lambda kv: -kv[1][1])]
        return text, "\n".join(tip)

    def _update_state(self, *_: object) -> None:
        total = self.model.rowCount()
        shown = self.proxy.rowCount()
        q = self.search.text().strip()
        sys_label = self.system_combo.currentText() if self.system_combo.currentData() else ""
        show = self.proxy.show
        phrase, none = (self._show_words(show)[1:] or ("", "")) if show else ("", "")
        games = plural(total, "game")
        text, tip = self._summary()
        self.count_label.setText(text)
        self.count_label.setToolTip(tip)
        filtering = bool(q) or bool(sys_label) or bool(show)
        self.search_status.setVisible(filtering and total > 0)
        if filtering and total:
            if shown:
                parts = [p for p in (phrase, f"{sys_label} only" if sys_label else "", f"“{q}”" if q else "") if p]
                size = sum((self.proxy.index(i, 0).data(ROLE_RECORD).size_bytes or 0) for i in range(shown))
                self.search_status_label.setText(f"Showing {shown} of {games}: {', '.join(parts)} · {human_size(size)}")
            else:
                narrowed = ", ".join(p for p in (phrase, f"{sys_label} only" if sys_label else "") if p)
                if q:   # "No games in your library match “zzz”", "No games match “zzz” (on the PSP, GBA only)"
                    self.search_status_label.setText(f"No games match “{q}” ({narrowed})" if narrowed
                                                     else f"No games in your library match “{q}”")
                elif phrase:   # "Every game is on the PSP", "No liked games (GBA only)"
                    self.search_status_label.setText(none + (f" ({sys_label} only)" if sys_label else ""))
                else:
                    self.search_status_label.setText(f"No {sys_label} games in your library")
            # filters only (no words): nothing to look up on itch.io; "Show all games" above is the way out
            self.no_match.text_label.setText(NO_MATCH_TEXT if q else "No games match these filters.")
            self.no_match.button.setText(f"Search “{q}” on itch.io")
            self.no_match.button.setVisible(bool(q))
            self.clear_search_btn.setText("Clear search" if q and not (sys_label or show) else "Show all games")
        self.search.setVisible(total > 0)
        self.sort_btn.setVisible(total > 1)
        self.show_btn.setVisible(total > 0)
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
        if QApplication.keyboardModifiers() & (Qt.KeyboardModifier.ControlModifier |
                                               Qt.KeyboardModifier.ShiftModifier):
            return                   # Ctrl/Shift-click picks games, it doesn't open one
        gid = index.data(ROLE_ID)
        if gid:
            self.open_game.emit(gid)

    def _context_menu(self, pos) -> None:
        index = self.view.indexAt(pos)
        gid = index.data(ROLE_ID) if index.isValid() else None
        if not gid:
            return
        if len(self.selected_ids()) > 1 and self.view.selectionModel().isSelected(index):
            menu = self.selection_menu()
            menu.exec(self.view.viewport().mapToGlobal(pos))
            return
        self.game_menu(gid).exec(self.view.viewport().mapToGlobal(pos))

    def game_menu(self, gid: str) -> QMenu:
        """Right-click on one game: its own actions, then the same Sync / lists / Remove shape as several games."""
        rec = self.ctx.library.get(gid)
        busy = gid in self.ctx.busy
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
            act.setEnabled(not busy)
        if not rec.itch_url:
            menu.addAction("Link to itch.io page…").triggered.connect(lambda: self.link_itch(gid))
        st = storage.state_of(rec)
        if st != storage.FULL:
            menu.addAction("Get the game files back…").triggered.connect(lambda: self.files_back(gid))
        if st != storage.NONE:
            free = menu.addAction("Free up space on PC…")
            free.triggered.connect(lambda: self.free_space(gid))
            free.setEnabled(not busy)
        menu.addSeparator()
        sync = menu.addAction("Sync to PSP")
        sync.triggered.connect(lambda: self.sync_games_requested.emit([gid]))
        sync.setEnabled(rec.psp_sync)          # kept on PC only: a sync leaves it off (untick that first)
        add_list_actions(menu, self.ctx, [GameRef.from_record(rec)], self)
        menu.addSeparator()
        remove = menu.addAction("Remove from library…")
        remove.triggered.connect(lambda: self.remove_games([gid]))
        remove.setEnabled(not busy)
        return menu

    # --- several games at once ------------------------------------------------
    def selected_ids(self) -> list[str]:
        """Selected games in the order shown."""
        rows = sorted(i.row() for i in self.view.selectionModel().selectedIndexes())
        return [gid for gid in (self.proxy.index(r, 0).data(ROLE_ID) for r in rows) if gid]

    def _selected_records(self) -> list[GameRecord]:
        return [r for r in (self.ctx.library.get(g) if g in self.ctx.library else None for g in self.selected_ids())
                if r is not None]

    def _update_selection(self, *_: object) -> None:
        recs = self._selected_records()
        many = len(recs) > 1
        self.sel_bar.setVisible(many)
        if not many:
            return
        size = human_size(sum(r.size_bytes or 0 for r in recs))
        self.sel_label.setText(f"{len(recs)} games selected · {size}")
        all_pc = all(not r.psp_sync for r in recs)
        self.sel_bar.set_text(self.sel_pc_btn, "Put back on the PSP" if all_pc else "Keep on PC only")
        self.sel_pc_btn.setToolTip("Syncs put these games on the PSP again" if all_pc else
                                   "Syncs leave these games off the PSP (they stay in your library)")

    def selection_menu(self) -> QMenu:
        """Right-click on a selection of several games: the selection bar's actions."""
        recs = self._selected_records()
        menu = QMenu(self.view)
        menu.addAction(f"Sync these {len(recs)} games to the PSP").triggered.connect(
            lambda: self.sync_games_requested.emit(self.selected_ids()))
        menu.addAction(self.sel_pc_btn.property("full_text") or self.sel_pc_btn.text()).triggered.connect(
            self._toggle_pc_only_selected)
        menu.addSeparator()
        add_list_actions(menu, self.ctx, [GameRef.from_record(r) for r in recs], self)
        menu.addSeparator()
        menu.addAction(f"Remove {len(recs)} games from the library…").triggered.connect(self.remove_selected)
        return menu

    def _list_menu_selected(self) -> None:
        menu = QMenu(self.sel_list_btn)
        add_list_actions(menu, self.ctx, [GameRef.from_record(r) for r in self._selected_records()], self)
        _popup(menu, self.sel_list_btn)

    def _toggle_pc_only_selected(self) -> None:
        """All kept on PC only → put them back; otherwise keep them all on PC only."""
        recs = self._selected_records()
        if not recs:
            return
        back = all(not r.psp_sync for r in recs)
        ids = [r.id for r in recs]
        for gid in ids:
            self.ctx.library.set_psp_sync(gid, back)
        self.ctx.library_changed.emit()   # resets the model: pick the same games again
        self.select_ids(ids)

    def select_ids(self, ids: list[str]) -> None:
        from PySide6.QtCore import QItemSelection, QItemSelectionModel
        sel = QItemSelection()
        for r in range(self.proxy.rowCount()):
            idx = self.proxy.index(r, 0)
            if idx.data(ROLE_ID) in ids:
                sel.select(idx, idx)
        self.view.selectionModel().select(sel, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    def remove_selected(self) -> None:
        """Remove the selected games from the library (asks first; games being worked on are left alone)."""
        self.remove_games(self.selected_ids())

    def remove_games(self, ids: list[str]) -> None:
        """Remove these games (the selection, or the right-clicked one) after asking; busy ones are left alone."""
        recs = [self.ctx.library.get(g) for g in ids if g in self.ctx.library]
        if not recs:
            return
        busy = [r for r in recs if r.id in self.ctx.busy]
        recs = [r for r in recs if r.id not in self.ctx.busy]
        if not recs:
            show_error(self, "These games are being worked on right now. Remove them when that has finished.")
            return
        shown = name_list([f"“{r.title}”" for r in recs], 5)
        what = f"“{recs[0].title}”" if len(recs) == 1 else plural(len(recs), "game")
        note = f" {plural(len(busy), 'game')} being worked on stay." if busy else ""
        if not confirm(self, f"Remove {what}?",
                       (f"{shown} leave your library with their save backups ("
                        f"{human_size(sum(r.size_bytes or 0 for r in recs))}). Nothing on your PSP is changed. "
                        "You can add them again later from the original files." if len(recs) > 1 else
                        "The game and its save backups leave your library. Nothing on your PSP is changed. "
                        "You can add the game again later from the original file.") + note,
                       "Remove", destructive=True):
            return
        failed = []
        for r in recs:
            try:
                self.ctx.library.remove(r.id)
            except (PSPURPError, OSError) as e:
                failed.append(f"{r.title}: {e}")
        self.ctx.library_changed.emit()
        if failed:
            show_error(self, f"{plural(len(failed), 'game')} couldn't be removed.", "\n".join(failed))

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
