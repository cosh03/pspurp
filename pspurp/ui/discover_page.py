"""Discover page: browse itch.io game lists, see a game's details, sign in, download and add to the library.

All network work runs on ``Job`` threads; cover pictures load through a small thread pool (4 at a time)
and are cached on disk by the core. Tests pass a fake ``http`` through ``AppContext.itch_http``.
"""
from __future__ import annotations
from ..core.dates import mon

import html
import time
from dataclasses import dataclass, field
from typing import Optional

from PySide6.QtCore import (QAbstractListModel, QEvent, QModelIndex, QObject, QPoint, QRect, QRunnable, QSize, QSortFilterProxyModel, Qt,
                            QThreadPool, QTimer, QUrl, Signal)
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetrics, QMovie, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLayout,
                               QLayoutItem, QLineEdit, QListView, QListWidget, QListWidgetItem, QMenu, QProgressBar,
                               QPushButton, QRadioButton, QScrollArea,
                               QSizePolicy, QSplitter, QStackedWidget, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
                               QVBoxLayout, QWidget, QWidgetAction)

from pspurp.core import GameRecord, ItchAuthError, ItchGame, human_size, itch, plural
from pspurp.core import detect
from pspurp.core import game_index, game_info
from pspurp.core import compat_cache, upload_sizes
from pspurp.core.discover_merge import MergedFeed
from pspurp.core.listed_games import from_ref, listed_games, page_key
from pspurp.core.lists import GameRef
from pspurp.core.settings import RENPY_UPGRADE
from pspurp.core.library_match import TITLE as TITLE_MATCH, link_to_itch, match_game
from pspurp.core.version import APP_NAME

from . import icons, theme
from .add_game import describe_result
from .context import AppContext
from .discover_widgets import MiniCard, ScreenshotViewer, Thumb
from .download_queue import DONE, FAILED, QUEUED
from .jobs import Job, guarded
from .lists_ui import (MIME as LIST_MIME, AddListButton, LikeButton, ListLinks, add_list_actions, fill_add_menu, lists_tip,
                       paint_heart, paint_lists_badge, refs_mime)
from .widgets import (Card, Chip, CoverView, EmptyState, FitGrid, ProgressPanel, ResultBanner, VScrollArea, WrapLabel,
                      button, cancel_button, chip_colors, dialog_footer, dialog_header, fit_control, fit_text_width,
                      muted_label, page_layout, primary_button, show_error, show_info, subtitle_label, title_block)
from .widgets import run_modal

ROLE_GAME = Qt.ItemDataRole.UserRole + 1
OWNED_KEY = "owned"
ENGINES_VIEW = "engines"
LISTED_VIEW = "listed"      # a list state's key while "In my lists" is on
ANY_LIST = "*"              # the list filter: any of the player's own lists (else a list's id; "" = off)
LOVE_DOWNLOAD_NOTE = ("Experimental: LÖVE games may need fixes to run well on the PSP. PSPURP checks the game after "
                      "downloading and lists what it found.")
WEB_EXPORT_CHIP = "Browser version – converted for PSP"
NOT_SET_UP = ("itch.io sign-in isn't set up in this build yet. You can still browse the lists and open any game on "
              "itch.io in your browser.")


def open_url(url: str) -> None:
    if url:
        QDesktopServices.openUrl(QUrl(url))


def _url_key(url: str) -> str:
    return (url or "").rstrip("/").lower()


def _short_date(text: str) -> str:
    from email.utils import parsedate_to_datetime
    try:
        d = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return ""
    return f"{d.day} {mon(d)} {d.year}"


def game_dates(g: ItchGame) -> str:
    """'Released 4 Jul 2025 · Updated 1 Aug 2026' from the feed's dates ("" when itch gave none)."""
    made, upd = _short_date(g.created or g.published), _short_date(g.updated)
    bits = [f"Released {made}" if made else ""]
    if upd and upd != made:
        bits.append(f"Updated {upd}")
    return " · ".join(b for b in bits if b)


def _engine_systems(g: ItchGame) -> set:
    """The game systems of the lists a feed game was found in ("pico8", "love", …)."""
    return {itch.SOURCES_BY_KEY[k].system for k in (g.engines or []) if k in itch.SOURCES_BY_KEY}


def is_love(g: ItchGame) -> bool:
    """A LÖVE game: it came from the LÖVE list, or it is tagged so."""
    if "love" in _engine_systems(g):
        return True
    tags = {str(t).lower().replace(" ", "") for t in (g.tags or [])}
    return bool(tags & {"love2d", "love", "löve"})


def web_export_system(g: ItchGame) -> str:
    """"LÖVE" / "PICO-8" / "TIC-80" when the browser version is a web export PSPURP converts (by list or tag), else ""."""
    if is_love(g):
        return "LÖVE"
    tags = {str(t).lower().replace(" ", "").replace("-", "") for t in (g.tags or [])}
    if "pico8" in _engine_systems(g) or tags & {"pico8"}:
        return "PICO-8"
    if "tic80" in _engine_systems(g) or tags & {"tic80"}:
        return "TIC-80"
    return ""


def download_system_hint(g: ItchGame) -> str:
    """The ``system`` a download of ``g`` starts from (``itch.prepare_download``); sizes use the same one."""
    return {"PICO-8": "pico8", "LÖVE": "love", "TIC-80": "tic80"}.get(web_export_system(g), "")


def scale_cropped(pm: QPixmap, size: QSize, dpr: float) -> QPixmap:
    """``pm`` filling ``size`` (logical px, cropped to shape) at ``dpr`` device pixels per logical pixel."""
    target = QSize(max(1, round(size.width() * dpr)), max(1, round(size.height() * dpr)))
    out = pm.scaled(target, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
    out.setDevicePixelRatio(dpr)
    return out


def set_empty_text(empty: EmptyState, text: str) -> None:
    empty.text_label.setText(text)  # refits its wrapped height itself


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


# ---------------------------------------------------------------- download sizes
class _SizeTask(QRunnable):
    def __init__(self, loader: "SizeLoader", key: str, game: ItchGame, system: str, client) -> None:
        super().__init__()
        self.loader, self.key, self.game, self.system, self.client = loader, key, game, system, client
        self.setAutoDelete(True)

    def run(self) -> None:
        try:
            size = upload_sizes.lookup_size(self.client, self.game, self.system, self.loader.limiter)
        except Exception:  # noqa: BLE001 - a nicety: a failed lookup only means no size on the card
            size = None
        self.loader.cache.store(self.key, size)
        self.loader.loaded.emit(self.key, size or 0)


class SizeLoader(QObject):
    """Download sizes for the cards on screen: asked for when a card paints, looked up a couple at a time with
    a pause between requests (``upload_sizes``), cached on disk. Cards scrolled away before their turn are
    skipped (``still_wanted``). ``loaded(key, size)`` arrives on the UI thread (size 0 = none)."""

    loaded = Signal(str, object)
    QUEUE_MAX = 60

    def __init__(self, ctx: AppContext, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.cache = upload_sizes.SizeCache()
        self.limiter = upload_sizes.RateLimiter()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(upload_sizes.WORKERS)
        self.known: dict[str, Optional[int]] = {}
        self.queue: dict[str, tuple] = {}       # key → (game, system), newest last
        self.running: set[str] = set()
        self.still_wanted = lambda key: True
        self.loaded.connect(self._done)
        self._kick = QTimer(self)               # start queued work once painting settles (not mid-paint)
        self._kick.setSingleShot(True)
        self._kick.setInterval(120)
        self._kick.timeout.connect(self._dispatch)

    @staticmethod
    def key_for(g: ItchGame) -> str:
        return upload_sizes.cache_key(g.url, download_system_hint(g))

    def size_for(self, g: ItchGame) -> Optional[int]:
        """The size when known; otherwise None, and the lookup is queued (signed in only)."""
        key = self.key_for(g)
        if key in self.known:
            return self.known[key]
        found, size = self.cache.lookup(key)
        if found:
            self.known[key] = size
            return size
        if self.ctx.itch_signed_in and key not in self.running:
            self.queue.pop(key, None)
            self.queue[key] = (g, download_system_hint(g))
            while len(self.queue) > self.QUEUE_MAX:
                self.queue.pop(next(iter(self.queue)))
            if not self._kick.isActive():
                self._kick.start()
        return None

    def _dispatch(self) -> None:
        client = self.ctx.itch_client()
        if client is None:
            self.queue.clear()
            return
        while self.queue and len(self.running) < upload_sizes.WORKERS:
            key = next(reversed(self.queue))           # the card painted last first
            g, system = self.queue.pop(key)
            if key in self.known or not self.still_wanted(key):
                continue
            self.running.add(key)
            self.pool.start(_SizeTask(self, key, g, system, client))

    def _done(self, key: str, size) -> None:
        self.running.discard(key)
        self.known[key] = int(size) if size else None
        if self.queue:
            self._dispatch()


class _CompatTask(QRunnable):
    def __init__(self, loader: "CompatLoader", paths: list, ids: list) -> None:
        super().__init__()
        self.loader, self.paths, self.ids = loader, paths, ids
        self.setAutoDelete(True)

    def run(self) -> None:
        try:
            found = compat_cache.lookup(self.paths, self.ids)
        except Exception:  # noqa: BLE001 - offline / server trouble: no chip (not "Not checked yet")
            found = None
        self.loader.loaded.emit(self.paths, found)


class CompatLoader(QObject):
    """Shared compatibility verdicts (core/compat_cache.py) for the Ren'Py cards on screen: asked for when a card
    paints, fetched in batches off the UI thread, kept for half an hour. ``loaded(paths, found)`` arrives on the
    UI thread (found None = the lookup failed)."""

    loaded = Signal(object, object)
    ENGINES = frozenset({"renpy"})

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.cache = compat_cache.LookupCache()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.queue: dict[str, int] = {}          # path → itch game id (0 unknown)
        self.running: set[str] = set()
        self.failed_at: dict[str, float] = {}
        self.loaded.connect(self._done)
        self.changed = None                      # callback(paths) set by the model
        self._kick = QTimer(self)
        self._kick.setSingleShot(True)
        self._kick.setInterval(250)
        self._kick.timeout.connect(self._dispatch)

    def wants(self, g: ItchGame) -> bool:
        return bool(self.ENGINES & set(g.engines or ())) or any(
            t in ("renpy", "made-with-renpy") for t in (g.index_tags or ()))

    def entries_for(self, g: ItchGame) -> Optional[list]:
        """The cached verdicts, or None while unknown (the lookup is queued)."""
        path = compat_cache.itch_path(g.url)
        if not path or not self.wants(g):
            return None
        hit = self.cache.get(path)
        if hit is not None:
            return hit
        if path not in self.running and time.monotonic() - self.failed_at.get(path, -1e9) > 300:
            self.queue[path] = int(g.game_id or 0)
            if not self._kick.isActive():
                self._kick.start()
        return None

    def forget(self, g: ItchGame) -> None:
        self.cache.forget(compat_cache.itch_path(g.url))

    def _dispatch(self) -> None:
        if not self.queue or self.running:
            return
        batch = list(self.queue.items())[-compat_cache.LOOKUP_BATCH:]
        for p, _ in batch:
            self.queue.pop(p, None)
        paths = [p for p, _ in batch]
        self.running.update(paths)
        self.pool.start(_CompatTask(self, paths, [i for _, i in batch if i]))

    def _done(self, paths, found) -> None:
        self.running.difference_update(paths)
        if found is None:
            now = time.monotonic()
            for p in paths:
                self.failed_at[p] = now
        else:
            self.cache.put({p: found.get(p, []) for p in paths})
            if self.changed is not None:
                self.changed(set(paths))
        if self.queue:
            self._kick.start()


# ---------------------------------------------------------------- model + delegate
class GamesModel(QAbstractListModel):
    def __init__(self, ctx: AppContext, covers: CoverLoader, sizes: Optional[SizeLoader] = None) -> None:
        super().__init__()
        self.ctx = ctx
        self.covers = covers
        self.sizes = sizes
        self.games: list[ItchGame] = []
        self.pixmaps: dict[str, QPixmap] = {}
        self.files: dict[str, str] = {}            # cover URL → cached file (GIF covers animate on hover)
        self._scaled: dict[tuple, QPixmap] = {}    # (url, w, h, dpr) → cover scaled for a card, made once
        self.failed: set[str] = set()
        self.in_library: dict[str, GameRecord] = {}
        self.verdicts: dict = itch.load_verdicts()   # games known not to run on the PSP (engine per game)
        self.dimmed: dict[str, str] = {}   # url -> short reason, shown greyed (itch search results we can't run)
        self.compat = CompatLoader(self)    # shared Ren'Py verdicts: chips before download
        self.compat.changed = self._compat_loaded
        covers.loaded.connect(self._cover_loaded)
        if sizes is not None:
            sizes.loaded.connect(self._size_loaded)
        ctx.library_changed.connect(self.refresh_library_marks)
        ctx.downloads.changed.connect(self._repaint_all)
        ctx.downloads.progress.connect(self._download_progress)
        ctx.lists_changed.connect(self._repaint_all)

    def _repaint_all(self) -> None:
        if self.games:
            self.dataChanged.emit(self.index(0), self.index(len(self.games) - 1))

    def _download_progress(self, it) -> None:
        for i, g in enumerate(self.games):
            if (g.url or "").rstrip("/").lower() == it.url:
                self.dataChanged.emit(self.index(i), self.index(i))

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

    def compat_status(self, game: ItchGame, uploads=None) -> tuple:
        """``(level, verdict)`` from the shared verdict cache for a Ren'Py game (core/compat_cache.py), or
        ``("", None)`` while unknown / not a Ren'Py game / switched off."""
        if not self.ctx.settings.renpy_games:
            return "", None
        entries = self.compat.entries_for(game)
        if entries is None:
            return "", None
        from pspurp.core.renpy_convert import analyzer_version
        return compat_cache.status(entries, analyzer_version(), game.updated, uploads)

    def _compat_loaded(self, paths: set) -> None:
        for i, g in enumerate(self.games):
            if compat_cache.itch_path(g.url) in paths:
                self.dataChanged.emit(self.index(i), self.index(i))

    def refresh_verdicts(self) -> None:
        self.verdicts = itch.load_verdicts()
        if self.games:
            self.dataChanged.emit(self.index(0), self.index(len(self.games) - 1))

    def refresh_library_marks(self) -> None:
        try:
            recs = self.ctx.library.games()
        except RuntimeError:
            return
        self.in_library = {}
        self.match_how: dict[str, str] = {}
        for g in self.games:
            rec, how = match_game(g, recs)
            if rec is not None:
                self.in_library[g.url] = rec
                self.match_how[g.url] = how
        if self.games:
            self.dataChanged.emit(self.index(0), self.index(len(self.games) - 1))

    def library_record(self, game: ItchGame) -> Optional[GameRecord]:
        return self.in_library.get(game.url)

    def ref_for(self, game: ItchGame) -> GameRef:
        """The game as a list entry (by its itch.io page; linked to its library record when it has one)."""
        rec = self.library_record(game)
        return GameRef.from_itch(game, library_id=rec.id if rec is not None else "")

    def liked(self, game: ItchGame) -> bool:
        return self.ctx.lists.is_liked(self.ref_for(game))

    def own_lists(self, game: ItchGame) -> list:
        """The player's own lists the game is in (Liked has its heart)."""
        return self.ctx.lists.own_with(self.ref_for(game))

    # drag a game onto a game list
    def flags(self, index: QModelIndex):
        f = super().flags(index)
        return f | Qt.ItemFlag.ItemIsDragEnabled if index.isValid() else f

    def mimeTypes(self) -> list[str]:  # noqa: N802
        return [LIST_MIME]

    def mimeData(self, indexes):  # noqa: N802
        return refs_mime([self.ref_for(self.games[i.row()]) for i in indexes if i.isValid()])

    def supportedDragActions(self):  # noqa: N802
        return Qt.DropAction.CopyAction

    def matched_by_title(self, game: ItchGame) -> bool:
        """In the library only by its title (added by hand / from a memory stick, no itch page yet)."""
        return getattr(self, "match_how", {}).get(game.url) == TITLE_MATCH

    def _ensure_cover(self, url: str) -> None:
        if url and url not in self.pixmaps and url not in self.failed:
            self.covers.request(url)

    def _cover_loaded(self, url: str, path: str) -> None:
        pm = QPixmap(path) if path else QPixmap()   # an animated GIF loads as its first frame: the still
        if pm.isNull():
            self.failed.add(url)
        else:
            self.pixmaps[url] = pm
            self.files[url] = path
        for i, g in enumerate(self.games):
            if g.cover_url == url:
                self.dataChanged.emit(self.index(i), self.index(i))

    def _size_loaded(self, key: str, size) -> None:
        if not size:
            return
        for i, g in enumerate(self.games):
            if SizeLoader.key_for(g) == key:
                self.dataChanged.emit(self.index(i), self.index(i))

    def size_for(self, game: ItchGame) -> Optional[int]:
        """Download size of the file PSPURP would fetch, when known (looked up lazily for downloadable games)."""
        if self.sizes is None or not game.downloadable or (not game.is_free and not game.owned) \
                or self.verdict(game) or game.url in self.dimmed:
            return None
        return self.sizes.size_for(game)

    def cover_for(self, game: ItchGame) -> Optional[QPixmap]:
        return self.pixmaps.get(game.cover_url)

    SCALED_KEEP = 400

    def scaled_cover(self, url: str, size: QSize, dpr: float) -> Optional[QPixmap]:
        """The cover cropped to ``size`` at the screen's pixel ratio (sharp on HiDPI), scaled once and kept."""
        pm = self.pixmaps.get(url)
        if pm is None or pm.isNull():
            return None
        key = (url, size.width(), size.height(), dpr)
        out = self._scaled.get(key)
        if out is None:
            out = scale_cropped(pm, size, dpr)
            if len(self._scaled) >= self.SCALED_KEEP:
                self._scaled.pop(next(iter(self._scaled)))
            self._scaled[key] = out
        return out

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
            eng = ", ".join(itch.SOURCES_BY_KEY[k].label for k in (g.engines or []) if k in itch.SOURCES_BY_KEY)
            bits = [g.title, f"by {g.author}" if g.author else "", f"In: {eng}" if eng else "", g.price_label,
                    itch.verdict_chip(v) if v else ("Browser version (EasyRPG web build, Bitsy, LÖVE, PICO-8 or TIC-80 game)" if g.browser_only else g.availability),
                    lists_tip(self.own_lists(g))]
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
        hay = game_index.fold(f"{g.title} {g.author} {g.description} {game_index.tag_words(g.index_tags)}")
        return all(w in hay for w in game_index.fold(self.text).split())


class CoverAnimator(QObject):
    """Animated GIF covers move only under the pointer: one card at a time, stopped when the pointer leaves
    the card or the list scrolls. Every other card shows the GIF's first frame (a still)."""

    def __init__(self, view: QListView, model: GamesModel) -> None:
        super().__init__(view)
        self.view, self.model = view, model
        self.movie: Optional[QMovie] = None
        self.url = ""
        self.row = -1
        view.setMouseTracking(True)
        view.entered.connect(self._entered)
        view.viewport().installEventFilter(self)
        view.verticalScrollBar().valueChanged.connect(lambda *_: self.stop())
        view.horizontalScrollBar().valueChanged.connect(lambda *_: self.stop())

    def frame_for(self, url: str) -> Optional[QPixmap]:
        if self.movie is None or url != self.url:
            return None
        pm = self.movie.currentPixmap()
        return None if pm.isNull() else pm

    def _entered(self, index: QModelIndex) -> None:
        g = index.data(ROLE_GAME) if index.isValid() else None
        url = g.cover_url if g is not None else ""
        if url == self.url and self.movie is not None:
            return
        self.stop()
        path = self.model.files.get(url, "")
        if not path or not path.lower().endswith(".gif"):
            return
        movie = QMovie(path, parent=self)
        movie.setCacheMode(QMovie.CacheMode.CacheNone)   # decode as it plays: low memory
        if not movie.isValid() or movie.frameCount() == 1:
            movie.deleteLater()
            return
        self.movie, self.url, self.row = movie, url, index.row()
        movie.frameChanged.connect(self._frame)
        movie.start()

    def _frame(self, *_: object) -> None:
        if self.row >= 0:
            self.view.viewport().update(self.view.visualRect(self.view.model().index(self.row, 0)))

    def stop(self) -> None:
        if self.movie is None:
            return
        movie, row = self.movie, self.row
        self.movie, self.url, self.row = None, "", -1
        movie.stop()
        movie.deleteLater()
        if row >= 0 and row < self.view.model().rowCount():
            self.view.viewport().update(self.view.visualRect(self.view.model().index(row, 0)))

    @property
    def playing(self) -> bool:
        return self.movie is not None and self.movie.state() == QMovie.MovieState.Running

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if e.type() == QEvent.Type.Leave:
            self.stop()
        elif e.type() == QEvent.Type.MouseMove and not self.view.indexAt(e.position().toPoint()).isValid():
            self.stop()
        return False


class GameCardDelegate(QStyledItemDelegate):
    GRID = QSize(206, 240)    # the smallest cell (card + theme.GRID_GAP); FitGrid stretches it to fill the row
    COVER = QSize(182, 144)   # the cover at the smallest card (itch covers are 315x250): keeps this shape
    PAD = 12                  # card inner padding

    def __init__(self, model: GamesModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model = model
        self.animator: Optional["CoverAnimator"] = None
        self.cell = QSize(self.GRID)

    @classmethod
    def card_min(cls) -> int:
        return cls.GRID.width() - theme.GRID_GAP

    @classmethod
    def cover_size(cls, card_w: int) -> QSize:
        w = card_w - 2 * cls.PAD
        return QSize(w, round(w * cls.COVER.height() / cls.COVER.width()))

    @classmethod
    def card_height(cls, card_w: int) -> int:
        return cls.GRID.height() - theme.GRID_GAP - cls.COVER.height() + cls.cover_size(card_w).height()

    def card_rect(self, cell: QRect) -> QRect:
        """The card inside its grid cell: flush with the cell's top-left (so the grid lines up with the page's
        left edge) and the gap on the right / bottom, which gives equal gaps across and down."""
        g = theme.GRID_GAP
        return cell.adjusted(0, 0, -g, -g)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        return self.cell

    def paint(self, p: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        g: ItchGame = index.data(ROLE_GAME)
        t = theme.tokens()
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = self.card_rect(option.rect)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        theme.paint_frame(p, r, t.sel if selected else (t.surface_alt if hover else t.surface),
                          t.edge if selected else t.border, theme.SP["frame"] if selected else theme.SP["border"])
        verdict = self.model.verdict(g)
        dimmed = self.model.dimmed.get(g.url, "")
        compat, _cv = self.model.compat_status(g) if not verdict else ("", None)
        dim = bool(verdict) or not g.downloadable or bool(dimmed) or compat == compat_cache.NO
        if dim:
            p.setOpacity(0.55)
        cr = QRect(QPoint(r.x() + self.PAD, r.y() + self.PAD), self.cover_size(r.width()))
        dpr = option.widget.devicePixelRatioF() if option.widget is not None else 1.0
        frame = self.animator.frame_for(g.cover_url) if self.animator is not None else None
        pm = scale_cropped(frame, cr.size(), dpr) if frame is not None else \
            self.model.scaled_cover(g.cover_url, cr.size(), dpr)
        self._draw_cover(p, pm, cr, t)
        self._draw_engines(p, g, cr, option.font)
        p.setOpacity(1.0)
        paint_heart(p, self.heart_rect(option.rect), self.model.liked(g), hover, backdrop=True)
        if dim:
            p.setOpacity(0.55)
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
        size = self.model.size_for(g)
        p.drawText(QRect(r.x() + 12, cr.bottom() + 9 + fm.height() + 1, r.width() - 24, sfm.height()),
                   Qt.AlignmentFlag.AlignLeft, self.subtitle(g, size, sfm, r.width() - 24))
        p.setOpacity(1.0)
        cy = r.bottom() - 27
        x = r.x() + 12
        chips = []
        dl = self.model.ctx.downloads.item_for(g.url)
        loading = dl is not None and dl.running
        if loading:
            self._draw_progress(p, cr, dl.fraction, t)
        bx, by, room = self.lists_badge_place(cr, loading)
        paint_lists_badge(p, bx, by, self.model.own_lists(g), room, over_picture=True)
        if dl is not None and (dl.active or dl.state == FAILED):
            chips.append((dl.badge(), "danger" if dl.state == FAILED else "info"))
        elif verdict:
            chips.append((itch.verdict_chip(verdict), "neutral"))
        elif compat == compat_cache.NO:
            chips.append(compat_cache.chip(compat))
        elif dimmed:
            chips.append((dimmed, "neutral"))
        elif dim:
            chips.append((g.availability, "neutral"))
        else:
            if g.price_label:   # "" = not known (a game only a list knows)
                chips.append((g.price_label, "ok" if g.is_free else "accent"))
            if g.browser_only:
                chips.append(("Browser version", "info"))
            if self.model.library_record(g) is not None:
                chips.append(("In library", "info"))
            elif g.owned and not g.is_free:
                chips.append(("You own this", "info"))
            elif compat:
                chips.append(compat_cache.chip(compat))
        for text, kind in chips:
            x += self._chip(p, x, cy, text, kind, option.font, r.right() - x) + 6
        p.restore()

    @staticmethod
    def lists_badge_place(cover: QRect, loading: bool = False) -> tuple[int, int, int]:
        """(x, y, room) of the list badge: the cover's bottom-left corner, above the download bar; the engine chips
        and the ♥ have the top, the state chips their own row under the cover."""
        h = QFontMetrics(theme.pixel_font()).height() + 6
        return cover.x() + 6, cover.bottom() - 5 - h - (10 if loading else 0), cover.width() - 12

    HEART = 24

    def heart_rect(self, item: QRect) -> QRect:
        """The ♥ in the cover's top-right corner."""
        r = self.card_rect(item)
        cw = self.cover_size(r.width()).width()
        return QRect(r.x() + self.PAD + cw - 6 - self.HEART, r.y() + self.PAD + 6, self.HEART, self.HEART)

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: N802
        """A click on the ♥ likes / unlikes the game (without picking it)."""
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                            QEvent.Type.MouseButtonDblClick) and event.button() == Qt.MouseButton.LeftButton \
                and self.heart_rect(option.rect).adjusted(-2, -2, 2, 2).contains(event.position().toPoint()):
            if event.type() == QEvent.Type.MouseButtonRelease:
                g = index.data(ROLE_GAME)
                if g is not None:
                    self.model.ctx.toggle_like(self.model.ref_for(g))
            return True
        return super().editorEvent(event, model, option, index)

    @staticmethod
    def subtitle(g: ItchGame, size: Optional[int], fm: QFontMetrics, width: int) -> str:
        """"by author · 1.2 MB": the author is shortened first so the size always shows."""
        by = f"by {g.author}" if g.author else ""
        if not size:
            return fm.elidedText(by, Qt.TextElideMode.ElideRight, width)
        tail = human_size(size)
        if not by:
            return tail
        tail = " · " + tail
        return fm.elidedText(by, Qt.TextElideMode.ElideRight, max(width - fm.horizontalAdvance(tail), 0)) + tail

    @staticmethod
    def _chip(p: QPainter, x: int, y: int, text: str, kind: str, font: QFont, max_w: int) -> int:
        fg, bg = chip_colors(kind)
        return theme.paint_badge(p, x, y, text, fg, bg, max_w=max_w)

    MAX_ENGINE_CHIPS = 2

    @staticmethod
    def _draw_progress(p: QPainter, cover: QRect, fraction: float, t) -> None:
        """A thin progress bar along the bottom of the cover while the game downloads."""
        r = QRect(cover.x() + 8, cover.bottom() - 11, cover.width() - 16, 5)
        p.save()
        p.setOpacity(1.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(12, 14, 20, 150))
        p.drawRect(r)
        if fraction > 0:
            done = QRect(r.x(), r.y(), max(5, int(r.width() * min(fraction, 1.0))), r.height())
            p.setBrush(QColor(t.accent))
            p.drawRect(done)
        p.restore()

    @classmethod
    def _draw_engines(cls, p: QPainter, g: ItchGame, cover: QRect, font: QFont) -> None:
        """Which engine list(s) the game came from: small dark chips over the cover's top-left corner."""
        labels = [itch.SOURCES_BY_KEY[k].chip for k in (g.engines or []) if k in itch.SOURCES_BY_KEY]
        if not labels:
            return
        if len(labels) > cls.MAX_ENGINE_CHIPS:
            labels = labels[:cls.MAX_ENGINE_CHIPS - 1] + [f"+{len(labels) - cls.MAX_ENGINE_CHIPS + 1}"]
        f = theme.pixel_font()
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setFont(f)
        fm = p.fontMetrics()
        x, y = cover.x() + 6, cover.y() + 6
        h = fm.height() + 6
        for text in labels:
            text = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(cover.right() - 6 - x - 12, 16))
            w = fm.horizontalAdvance(text) + 12
            if x + w > cover.right() - 34:   # the ♥ has the top-right corner
                break
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(12, 14, 20, 190))
            p.drawRect(x, y, w, h)
            p.setPen(QColor(255, 255, 255))
            p.drawText(x, y, w, h, Qt.AlignmentFlag.AlignCenter, text)
            x += w + 4
        p.restore()

    @staticmethod
    def _draw_cover(p: QPainter, pm: Optional[QPixmap], rect: QRect, t: theme.Tokens) -> None:
        path = QPainterPath()
        path.addRect(rect)
        p.save()
        p.setClipPath(path)
        p.fillRect(rect, QColor(t.surface_alt))
        if pm is not None and not pm.isNull():   # already scaled for the screen (``scaled_cover``)
            w, h = pm.width() / pm.devicePixelRatio(), pm.height() / pm.devicePixelRatio()
            p.drawPixmap(int(rect.x() + (rect.width() - w) / 2), int(rect.y() + (rect.height() - h) / 2), pm)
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
            self.who.setText("Finish the sign-in in your browser…")
        elif signed:
            u = self.ctx.itch_user
            self.who.setText(f"Signed in as {u.name}" if u else "Signed in to itch.io")
        else:
            self.who.setText("")
        self.who.setVisible(bool(self.who.text()))

    # --- login --------------------------------------------------------------
    def start_login(self) -> None:
        start_itch_login(self.ctx, self)

    def cancel_login(self) -> None:
        cancel_itch_login(self.ctx)

    # --- logout -------------------------------------------------------------
    def logout(self) -> None:
        token = self.ctx.itch_token
        self.ctx.itch_signed_out()
        if token:
            # best effort, off the UI thread; the token file is already gone
            Job(itch.revoke_token, token, http=self.ctx.itch_http, with_progress=False).start()


def start_itch_login(ctx: AppContext, parent: QWidget | None = None) -> None:
    """Sign in to itch.io from any page (the account bars, the community's sign-in prompts): a loopback callback
    server, the system browser on itch's sign-in page, a worker Job waiting for the redirect. The job lives on
    ``ctx.itch_login_job`` and ends there whatever happens to ``parent``."""
    if getattr(ctx, "itch_login_job", None) is not None:
        return
    if not itch.login_available():
        show_info(parent, "Sign-in not available yet", NOT_SET_UP)
        return
    try:
        server = itch.CallbackServer()
        req = itch.new_auth_request(server.port)
    except (itch.ItchError, OSError) as e:
        show_error(parent, str(e) if isinstance(e, itch.ItchError) else "Couldn't start the sign-in on this computer.")
        return
    open_url(req.url)
    job = Job(itch.finish_login, server, req, http=ctx.itch_http)
    job.server = server     # held as long as the job
    ctx.itch_login_job = job

    def ended() -> None:
        if getattr(ctx, "itch_login_job", None) is job:
            ctx.itch_login_job = None
        ctx.itch_changed.emit()

    def logged_in(user) -> None:
        if getattr(ctx, "itch_login_job", None) is job:
            ctx.itch_login_job = None
        ctx.itch_signed_in_as(itch.load_token() or "", user)

    def failed(message: str, details: str) -> None:
        ended()
        show_error(parent, message, details, title="Sign-in didn't finish")
    job.finished_ok.connect(logged_in)
    job.failed.connect(failed)
    job.cancelled.connect(ended)
    job.start()
    ctx.itch_changed.emit()


def cancel_itch_login(ctx: AppContext) -> None:
    job = getattr(ctx, "itch_login_job", None)
    if job is not None:
        job.cancel()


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
                           f"border: 1px solid {t.accent if on else t.border}; border-radius: 0; }}")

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
        self.hint = subtitle_label(f"“{title}” comes with more than one download. " + itch.pick_hint(system))
        lay.addLayout(dialog_header("Which file should PSPURP use?", self.hint))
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
        ok = primary_button("Download this one", "download")
        ok.clicked.connect(self.accept)
        ok.setDefault(True)
        lay.addLayout(dialog_footer(ok, cancel=cancel_button(self)))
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
    list_requested = Signal(str)   # open this game list
    other_shown = Signal()       # a 'More by this developer' game replaced the one picked in a list

    def __init__(self, ctx: AppContext, model: GamesModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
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
        self.title = WrapLabel(name="DetailTitle")   # a game title: body font, not the pixel header font
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.title)
        self.author = QLabel("")
        self.author.setObjectName("Muted")
        self.author.setWordWrap(True)
        self.author.setTextFormat(Qt.TextFormat.RichText)
        self.author.setOpenExternalLinks(True)
        lay.addWidget(self.author)
        like_row = QHBoxLayout()
        like_row.setSpacing(8)
        self.like_btn = LikeButton()
        self.like_btn.clicked.connect(self._like_clicked)
        like_row.addWidget(self.like_btn)
        self.add_list_btn = AddListButton("Put this game in one of your game lists (it doesn't need to be downloaded)")
        self.add_list_btn.clicked.connect(self._add_to_list_menu)
        like_row.addWidget(self.add_list_btn)
        like_row.addStretch(1)
        lay.addLayout(like_row)
        self.list_links = ListLinks()
        self.list_links.open_list.connect(self.list_requested)
        lay.addWidget(self.list_links)
        self.chips = FlowLayout(h_spacing=6, v_spacing=6)
        self.price_chip = Chip()
        self.state_chip = Chip()
        self.chips.addWidget(self.price_chip)
        self.chips.addWidget(self.state_chip)
        self.engine_chips: list[Chip] = []
        lay.addLayout(self.chips)
        self.dates = muted_label("")
        lay.addWidget(self.dates)
        self.sale = muted_label("")
        lay.addWidget(self.sale)
        self.odd_note = muted_label("")   # the index thinks itch's engine label may be wrong (game still shown)
        self.odd_note.setVisible(False)
        lay.addWidget(self.odd_note)
        # screenshots (data.json), lazily: thumbnails wrap, never scroll sideways
        self.shots_box = QWidget()
        self.shots_flow = FlowLayout(self.shots_box, h_spacing=6, v_spacing=6)
        self.shots_box.setVisible(False)
        lay.addWidget(self.shots_box)
        self.thumbs: list[Thumb] = []
        self.desc = WrapLabel()
        self.desc.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.desc)
        self.tags_box = QWidget()
        self.tags_flow = FlowLayout(self.tags_box, h_spacing=5, v_spacing=5)
        self.tags_box.setVisible(False)
        lay.addWidget(self.tags_box)
        self.tag_chips: list[Chip] = []
        self.note = muted_label("")
        lay.addWidget(self.note)
        # shown for LÖVE games before downloading: support is experimental
        self.exp_note = WrapLabel(LOVE_DOWNLOAD_NOTE)
        fg, bg = chip_colors("warn")
        self.exp_note.setStyleSheet(f"QLabel {{ color: {fg}; background: {bg}; border-radius: 0; padding: 8px 10px; }}")
        self.exp_note.setVisible(False)
        lay.addWidget(self.exp_note)

        self.primary = primary_button("Download && add", "download")
        self.primary.clicked.connect(self._primary_clicked)
        lay.addWidget(self.primary)
        self.link_btn = button("Link to this itch.io page", "external")
        self.link_btn.setToolTip("Your library has a game with this title that wasn't downloaded from itch.io. Linking it "
                                 "remembers this page, so updates and covers find it later.")
        self.link_btn.clicked.connect(self._link_clicked)
        self.link_btn.setVisible(False)
        lay.addWidget(self.link_btn)
        self.progress = ProgressPanel(cancellable=True)
        self.progress.cancel_requested.connect(self._cancel)
        self.progress.setVisible(False)
        lay.addWidget(self.progress)
        self.banner = ResultBanner()
        self.banner.setVisible(False)
        lay.addWidget(self.banner)
        self.retry_dl_btn = button("Retry", "sync", kind="Flat")
        self.retry_dl_btn.clicked.connect(self._retry_download)
        self.retry_dl_btn.setVisible(False)
        lay.addWidget(self.retry_dl_btn, 0, Qt.AlignmentFlag.AlignLeft)
        from .public_presets import PublicPresetsBox   # shared controls for the game just added (controls stage 5)
        self.public_presets = PublicPresetsBox(ctx, hide_empty=True)
        lay.addWidget(self.public_presets)
        self.open_btn = button("Open on itch.io", "external")
        self.open_btn.clicked.connect(lambda: open_url(self.game.url if self.game else ""))
        lay.addWidget(self.open_btn)
        self.support_btn = button("Support the developer", "coin")   # not a heart: that one is Like
        self.support_btn.setToolTip("Opens the game's itch.io page where you can leave a tip.")
        self.support_btn.clicked.connect(lambda: open_url(self.game.url.rstrip("/") + "/purchase" if self.game else ""))
        lay.addWidget(self.support_btn)
        self.more_box = QWidget()
        mb = QVBoxLayout(self.more_box)
        mb.setContentsMargins(0, 8, 0, 0)
        mb.setSpacing(6)
        mh = QLabel("More by this developer")
        mh.setStyleSheet("font-weight: bold;")
        mb.addWidget(mh)
        self.more_flow = FlowLayout(h_spacing=4, v_spacing=4)
        mb.addLayout(self.more_flow)
        self.more_cards: list[MiniCard] = []
        self.more_box.setVisible(False)
        lay.addWidget(self.more_box)
        lay.addStretch(1)
        self.infos: dict[str, object] = {}        # game URL → GameInfo (this session)
        self.more_by: dict[str, list] = {}        # game URL → other runnable games by its developer
        self.info_job: Optional[Job] = None
        self.more_job: Optional[Job] = None
        self._info_timer = QTimer(self)           # a short pause, so arrowing through the grid fetches nothing
        self._info_timer.setSingleShot(True)
        self._info_timer.timeout.connect(self._load_info)
        model.covers.loaded.connect(self._image_loaded)
        ctx.itch_changed.connect(self._refresh_actions)
        ctx.library_changed.connect(self._refresh_actions)
        ctx.library_changed.connect(self._refresh_like)
        ctx.downloads.changed.connect(self._queue_changed)
        ctx.downloads.progress.connect(self._queue_progress)
        ctx.lists_changed.connect(self._refresh_like)

    # --- like / lists ---------------------------------------------------------
    def _refresh_like(self) -> None:
        if self.game is not None:
            self.like_btn.set_liked(self.model.liked(self.game))
            lists = self.model.own_lists(self.game)
            self.add_list_btn.set_lists(lists)
            self.list_links.set_lists(lists)

    def _like_clicked(self) -> None:
        if self.game is not None:
            self.ctx.toggle_like(self.model.ref_for(self.game))
            self._refresh_like()

    def _add_to_list_menu(self) -> None:
        if self.game is None:
            return
        menu = QMenu(self)
        fill_add_menu(menu, self.ctx, [self.model.ref_for(self.game)], self)
        menu.exec(self.add_list_btn.mapToGlobal(self.add_list_btn.rect().bottomLeft()))

    # --- showing a game -----------------------------------------------------
    def show_game(self, game: Optional[ItchGame]) -> None:
        self.game = game
        self.setVisible(game is not None)
        if game is None:
            return
        self._refresh_like()
        self.scroll.verticalScrollBar().setValue(0)
        self.title.setText(game.title)
        self._set_authors(game, None)
        self.price_chip.set(game.price_label, "ok" if game.is_free else "accent")
        self.price_chip.setVisible(bool(game.price_label))
        for c in self.engine_chips:
            self.chips.removeWidget(c)
            c.deleteLater()
        self.engine_chips = []
        for k in game.engines or []:
            src = itch.SOURCES_BY_KEY.get(k)
            if src is not None:
                c = Chip(src.chip, "neutral")
                c.setToolTip(f"From the itch.io list “{src.label}”")
                self.chips.addWidget(c)
                self.engine_chips.append(c)
        self.dates.setText(game_dates(game))
        self.dates.setVisible(bool(self.dates.text()))
        if game.discount_percent and game.full_price_text:
            self.sale.setText(f"On sale: {game.discount_percent}% off, normally {game.full_price_text}.")
        else:
            self.sale.setText("")
        self.sale.setVisible(bool(self.sale.text()))
        listed = next((itch.SOURCES_BY_KEY[k].chip for k in game.engines or [] if k in itch.SOURCES_BY_KEY), "")
        odd = game_index.odd_notes(game.odd, listed, APP_NAME)
        self.odd_note.setText(" ".join(odd))
        self.odd_note.setVisible(bool(odd))
        self.desc.setText(game.description or "No description on itch.io.")
        self._show_info(self.infos.get(_url_key(game.url)))
        self._show_more(self.more_by.get(_url_key(game.url)))
        self.update_cover()
        self._refresh_actions()
        if _url_key(game.url) not in self.infos:
            self._info_timer.start(self.INFO_DELAY_MS)

    # --- data.json: screenshots, tags, authors; then more by the developer ------------
    INFO_DELAY_MS = 250
    MAX_SHOTS = 6
    MAX_TAGS = 14

    def _set_authors(self, game: ItchGame, info) -> None:
        authors = [(a.name, a.url) for a in info.authors] if info is not None and info.authors else []
        if not authors and game.author:
            host = QUrl(game.url).host() if game.url else ""
            authors = [(game.author, f"https://{host}" if host.endswith(".itch.io") else f"https://{game.author}.itch.io")]
        if not authors:
            self.author.setText("")
            self.author.setVisible(False)
            return
        link = theme.tokens().accent
        bits = [f'<a style="color:{link}; text-decoration:none" href="{html.escape(u)}">{html.escape(n)}</a>' if u
                else html.escape(n) for n, u in authors]
        self.author.setText("by " + ", ".join(bits))
        self.author.setVisible(True)

    def _load_info(self) -> None:
        g = self.game
        if g is None or not g.url or _url_key(g.url) in self.infos or self.info_job is not None:
            return
        job = Job(game_info.game_info, g.url, http=self.ctx.itch_http, with_progress=False)
        job.game = g
        job.finished_ok.connect(self._info_loaded)
        job.failed.connect(self._info_failed)
        self.info_job = job
        job.start()

    def _info_loaded(self, info) -> None:
        job = self.sender()
        self.info_job = None
        g = getattr(job, "game", None)
        if g is None:
            return
        self.infos[_url_key(g.url)] = info
        if g is self.game:
            self._show_info(info)
            self.update_cover()
            self._load_more_by(g, info)
        else:
            self._load_info()   # the panel moved on meanwhile

    def _info_failed(self, *_: object) -> None:
        job = self.sender()
        self.info_job = None
        g = getattr(job, "game", None)
        if g is not None:
            self.infos[_url_key(g.url)] = None   # no data.json: the feed's text is all there is
        if g is not self.game:
            self._load_info()

    def _show_info(self, info) -> None:
        for w in self.thumbs + self.tag_chips:
            w.deleteLater()
        for flow in (self.shots_flow, self.tags_flow):
            while flow.count():
                flow.takeAt(0)
        self.thumbs, self.tag_chips = [], []
        g = self.game
        if info is None or g is None:
            self.shots_box.setVisible(False)
            self._show_tags(g.index_tags if g is not None else [])
            return
        self._set_authors(g, info)
        for i, url in enumerate(info.screenshots[:self.MAX_SHOTS]):
            t = Thumb(url)
            t.clicked.connect(lambda _c=False, i=i: self.open_screenshot(i))
            t.set_pixmap(self.model.pixmaps.get(url))
            self.model.covers.request(url) if url not in self.model.pixmaps else None
            self.shots_flow.addWidget(t)
            self.thumbs.append(t)
        self.shots_box.setVisible(bool(self.thumbs))
        self._show_tags(info.tags or g.index_tags)
        self.shots_flow.invalidate()

    def _show_tags(self, tags) -> None:
        for tag in list(tags)[:self.MAX_TAGS]:
            c = Chip(tag.replace("-", " "), "neutral")
            self.tags_flow.addWidget(c)
            self.tag_chips.append(c)
        self.tags_box.setVisible(bool(self.tag_chips))
        self.tags_flow.invalidate()

    def _load_more_by(self, g: ItchGame, info) -> None:
        key = _url_key(g.url)
        if key in self.more_by or self.more_job is not None:
            return
        job = Job(game_info.more_by_developer, g, info, http=self.ctx.itch_http)
        job.game = g
        job.finished_ok.connect(self._more_loaded)
        job.failed.connect(self._more_failed)
        self.more_job = job
        job.start()

    def _more_loaded(self, games: list) -> None:
        job = self.sender()
        self.more_job = None
        g = job.game
        self.more_by[_url_key(g.url)] = list(games)
        if g is self.game:
            self._show_more(games)

    def _more_failed(self, *_: object) -> None:
        job = self.sender()
        self.more_job = None
        self.more_by[_url_key(job.game.url)] = []

    def _show_more(self, games) -> None:
        for c in self.more_cards:
            self.more_flow.removeWidget(c)
            c.deleteLater()
        self.more_cards = []
        for other in games or []:
            c = MiniCard(other)
            c.set_pixmap(self.model.pixmaps.get(other.cover_url))
            if other.cover_url and other.cover_url not in self.model.pixmaps:
                self.model.covers.request(other.cover_url)
            c.picked.connect(self.show_other)
            self.more_flow.addWidget(c)
            self.more_cards.append(c)
        self.more_box.setVisible(bool(self.more_cards))

    def show_other(self, game: ItchGame) -> None:
        """A 'More by this developer' card: its engines come from its tags, then it shows like any game."""
        if not game.engines:
            game.engines = game_info.engines_for_tags(game.tags, itch.SOURCES)
        self.show_game(game)
        self.other_shown.emit()

    def _image_loaded(self, url: str, _path: str) -> None:
        pm = self.model.pixmaps.get(url)
        for t in self.thumbs:
            if t.url == url:
                t.set_pixmap(pm)
        for c in self.more_cards:
            if c.game.cover_url == url:
                c.set_pixmap(pm)
        if self.viewer is not None and self.viewer.isVisible():
            self.viewer.refresh()

    viewer: Optional[ScreenshotViewer] = None

    def open_screenshot(self, index: int) -> None:
        info = self.infos.get(_url_key(self.game.url)) if self.game else None
        if info is None or not info.screenshots:
            return
        urls = info.screenshots[:self.MAX_SHOTS]
        for u in urls:
            if u not in self.model.pixmaps:
                self.model.covers.request(u)
        self.viewer = ScreenshotViewer(urls, index, self.model.pixmaps.get, self.game.title, self)
        self.viewer.open()

    def update_cover(self) -> None:
        if self.game is None:
            return
        url = self.cover_url()
        pm = self.model.pixmaps.get(url) or self.model.cover_for(self.game)
        if url and url not in self.model.pixmaps and url not in self.model.failed:
            self.model.covers.request(url)
        if pm is None or pm.isNull():
            self.cover.set_pixmap(None, icons.pixmap("image", 36, theme.tokens().border))
            return
        self.cover.set_pixmap(pm)

    def cover_url(self) -> str:
        """The sharpest cover itch offers for the panel's size (feed picture or data.json's cover_image)."""
        g = self.game
        info = self.infos.get(_url_key(g.url)) if g is not None else None
        cands = [g.cover_url] + ([info.cover_image] if info is not None else []) if g is not None else []
        w = max(self.cover.width(), 315)
        return itch.pick_cover_url(cands, *itch.cover_pixels(w, self.cover.heightForWidth(w),
                                                              self.devicePixelRatioF()))

    def _refresh_actions(self) -> None:
        g = self.game
        if g is None:
            return
        rec = self.model.library_record(g)
        signed = self.ctx.itch_signed_in
        busy = self._show_download_state()
        self.support_btn.setVisible(g.is_free and g.can_be_bought)
        self.state_chip.setVisible(False)
        self.state_chip.setToolTip("")
        self.note.setText("")
        self.primary.setVisible(not busy)
        self.primary.setEnabled(True)
        verdict = self.model.verdict(g)
        by_title = rec is not None and self.model.matched_by_title(g)
        self.link_btn.setVisible(by_title)
        if rec is not None:
            self.state_chip.set("In library", "info")
            self.state_chip.setVisible(True)
            self.primary.setText("Already in your library")
            self.primary.setEnabled(False)
            if by_title:
                self.note.setText(f"“{rec.title}” in your library has the same title but wasn't downloaded from this "
                                  "page. Link it to this page if it is the same game, so it can be updated from itch.io.")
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
                              "so PSPURP can't prepare it for the PSP.")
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
        if rec is None and not verdict:
            level, cv = self.model.compat_status(g)
            if level:
                text, kind = compat_cache.chip(level)
                if level == compat_cache.NO or not self.state_chip.isVisible():
                    self.state_chip.set(text, kind)
                    self.state_chip.setVisible(True)
                    self.state_chip.setToolTip(compat_cache.TIPS.get(level, ""))
                why = compat_cache.explain(cv)
                if why:
                    self.note.setText(why + ("\n\n" + self.note.text() if self.note.text() else ""))
        if g.browser_only and not verdict and rec is None:
            web_system = self.web_export_system(g)
            if web_system:
                self.state_chip.set(WEB_EXPORT_CHIP, "info")
                browser = (f"itch.io only has the browser version. It holds the whole {web_system} game, which PSPURP "
                           "takes out and converts for the PSP.")
            else:
                self.state_chip.set("Browser version", "info")
                browser = ("itch.io only has the browser version of this game. EasyRPG web builds and Bitsy games "
                           "carry the whole game, so PSPURP can download it all the same.")
            self.state_chip.setVisible(True)
            self.note.setText(browser + ("\n\n" + self.note.text() if self.note.text() else ""))
        self.note.setVisible(bool(self.note.text()))
        self.exp_note.setVisible(self.is_love(g) and not verdict and rec is None and self.primary.isVisible())

    def _link_clicked(self) -> None:
        g = self.game
        rec = self.model.library_record(g) if g is not None else None
        if g is None or rec is None:
            return
        try:
            link_to_itch(self.ctx.library, rec, g)
        except OSError as e:
            show_error(self, "The library couldn't be saved.", str(e))
            return
        self.ctx.library_changed.emit()
        self._refresh_actions()

    def web_export_system(self, g: ItchGame) -> str:
        """"LÖVE" / "PICO-8" / "TIC-80" when the browser version is a web export PSPURP converts (by list or tag), else ""."""
        return web_export_system(g)

    def is_love(self, g: ItchGame) -> bool:
        """A LÖVE game: it came from the LÖVE list, or it is tagged so."""
        return is_love(g)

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
        """Ask itch.io which file to fetch (the small picker only when there's a real choice), then queue it.
        The download runs in the background, one at a time (``ctx.downloads``)."""
        g = self.game
        client = self.ctx.itch_client()
        if g is None or client is None or self.job is not None:
            return
        have = self.ctx.downloads.item_for(g.url)
        if have is not None and have.active:
            return
        system = download_system_hint(g)
        self.job = Job(itch.prepare_download, client, g, system=system, with_progress=False)
        self.job.game = g
        self.job.finished_ok.connect(self._prepared)
        self.job.failed.connect(self._prepare_failed)
        self.job.start()
        self.prepare_error = ""
        self._refresh_actions()

    def _prepared(self, plan: itch.DownloadPlan) -> None:
        self.job = None
        if not plan.uploads:
            self.prepare_error = ("This game has no download PSPURP can use. You can still open it on "
                                  "itch.io and download it by hand, then add the file with “Add game”.")
            self.prepare_game = plan.game
            self._refresh_actions()
            return
        upload = plan.uploads[0]
        if len(plan.uploads) > 1:
            dlg = PickUploadDialog(plan.uploads, plan.game.title, self, system=plan.system)
            if run_modal(dlg) != QDialog.DialogCode.Accepted or dlg.choice is None:
                self._refresh_actions()
                return
            upload = dlg.choice
        self.ctx.downloads.enqueue(plan.game, upload, plan.system)
        self._refresh_actions()

    def _prepare_failed(self, message: str, _details: str) -> None:
        job = self.sender()
        self.job = None
        if "sign in again" in message:
            self.ctx.itch_signed_out()
        self.prepare_error, self.prepare_game = message, getattr(job, "game", None)
        self._refresh_actions()

    prepare_error = ""
    prepare_game = None

    def _queue_changed(self, *_: object) -> None:
        self.model.refresh_verdicts() if self._item_failed() else None
        self._refresh_actions()

    def _item_failed(self) -> bool:
        it = self.ctx.downloads.item_for(self.game.url) if self.game is not None else None
        return it is not None and it.state == FAILED

    def _queue_progress(self, it) -> None:
        if self.game is not None and it.url == _url_key(self.game.url) and it.running:
            self.progress.update_progress(it.fraction, it.message)

    def _show_download_state(self) -> bool:
        """Progress / result of this game's background download in the panel; True while it is busy."""
        g = self.game
        it = self.ctx.downloads.item_for(g.url) if g is not None else None
        preparing = self.job is not None and getattr(self.job, "game", None) is g
        self.retry_dl_btn.setVisible(False)
        self.banner.setVisible(False)
        self.reason_in_banner = False
        if preparing:
            self.progress.setVisible(True)
            self.progress.cancel_btn.setVisible(False)
            self.progress.update_progress(-1, "Asking itch.io about this game…")
            return True
        self.progress.cancel_btn.setVisible(True)
        self.progress.cancel_btn.setEnabled(True)
        if it is not None and it.active:
            self.progress.setVisible(True)
            if it.state == QUEUED:
                pending = self.ctx.downloads.pending()
                n = pending.index(it) if it in pending else 0
                self.progress.update_progress(0, "Queued: starts when the download before it is done." if n == 1 else
                                              f"Queued: {n} downloads before this one." if n else "Queued…")
            else:
                self.progress.update_progress(it.fraction, it.message or "Downloading…")
            return True
        self.progress.setVisible(False)
        if g is not None and self.prepare_error and self.prepare_game is g:
            self.banner.show_result("warn", "The game couldn't be added", self.prepare_error)
            self.banner.setVisible(True)
        elif it is not None and it.state == FAILED:
            if self.model.verdict(g):
                self.banner.show_result("warn", "This game can't go on the PSP", it.error)
                self.reason_in_banner = True
            else:
                self.banner.show_result("warn", "The game couldn't be added", it.error)
                self.retry_dl_btn.setVisible(True)
            self.banner.setVisible(True)
        elif it is not None and it.state == DONE and it.record is not None:
            kind, headline, text = describe_result(it.record)
            self.banner.show_result(kind, headline, text)
            self.banner.setVisible(True)
            rid = getattr(it.record, "id", "")
            if rid and rid in self.ctx.library:
                self.public_presets.set_game(rid)
            return False
        self.public_presets.set_game("")
        return False

    def _set_busy(self, busy: bool) -> None:
        """Show the progress area instead of the main button (layout checks drive it directly)."""
        self.progress.setVisible(busy)
        self.primary.setVisible(not busy)

    def _cancel(self) -> None:
        it = self.ctx.downloads.item_for(self.game.url) if self.game is not None else None
        if it is not None and it.active:
            self.ctx.downloads.cancel(it)

    def _retry_download(self) -> None:
        it = self.ctx.downloads.item_for(self.game.url) if self.game is not None else None
        if it is not None:
            self.ctx.downloads.retry(it)


# ---------------------------------------------------------------- the page
@dataclass
class ListState:
    """One list as shown: the owned games, or one engine selection + filters (``merge`` does the bookkeeping)."""
    games: list = field(default_factory=list)
    loaded: bool = False
    error: str = ""          # owned: the failure; merged: which engines failed (others may still load)
    exhausted: bool = False  # owned only; a merged list asks ``merge``
    held: list = field(default_factory=list)   # fetched past a search's cap: shown once the search ends or goes on
    merge: Optional[MergedFeed] = None
    queue: list = field(default_factory=list)  # engines still to fetch in the round under way
    round_total: int = 0
    round_done: int = 0
    left_out: int = 0        # "In my lists" only: listed games the engines / filters leave out


class SegmentButton(QPushButton):
    def __init__(self, text: str, name: str = "Segment") -> None:
        super().__init__(text)
        self.setObjectName(name)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)


class FlowLayout(QLayout):
    """Left-to-right layout that wraps onto new lines (Qt ships none); used for the tag chips."""

    def __init__(self, parent: QWidget | None = None, h_spacing: int = 6, v_spacing: int = 6,
                 center: bool = False) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self.h_spacing, self.v_spacing = h_spacing, v_spacing
        self.center = center      # each line centred in the width (a chip list under a centred heading)
        self.setContentsMargins(0, 0, 0, 0)

    # Qt's own layouts invalidate in addItem / takeAt; a Python one must too, or re-filling it at the same size never
    # lays the new widgets out (they all stay stacked at 0,0: a shared list showed only its last game).
    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802
        self._items.append(item)
        self.invalidate()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, i: int):  # noqa: N802
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i: int):  # noqa: N802
        if not 0 <= i < len(self._items):
            return None
        it = self._items.pop(i)
        self.invalidate()
        return it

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
        """Fill lines left to right; items in a line are centred on the line's height (controls of one height
        line up exactly, a taller one doesn't push the rest to its top)."""
        lines: list[list] = [[]]
        x, line_w = r.x(), 0
        for it in self._items:
            if it.isEmpty():   # hidden widget
                continue
            sz = it.sizeHint()
            if x + sz.width() > r.right() + 1 and lines[-1]:
                lines.append([])
                x = r.x()
            lines[-1].append((it, x, sz))
            x += sz.width() + self.h_spacing
        y = r.y()
        for line in lines:
            if not line:
                continue
            line_h = max(sz.height() for _it, _x, sz in line)
            if not dry:
                _last, last_x, last_sz = line[-1]
                shift = max(0, (r.right() + 1 - (last_x + last_sz.width())) // 2) if self.center else 0
                for it, lx, sz in line:
                    it.setGeometry(QRect(lx + shift, y + (line_h - sz.height()) // 2, sz.width(), sz.height()))
            y += line_h + self.v_spacing
        return max(0, y - self.v_spacing - r.y())


class TagPicker(QWidget):
    """Every tag of the indexed games of the selected engines, most used first, with a search box (menu body)."""
    toggled = Signal(str, bool)
    SHOWN = 400   # tags listed at most (the search box finds the rest)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)
        self.find = QLineEdit()
        self.find.setPlaceholderText("Find a tag")
        self.find.setClearButtonEnabled(True)
        self.find.textChanged.connect(self._refill)
        lay.addWidget(self.find)
        self.list = QListWidget()
        self.list.setMinimumSize(theme.sp(60), theme.sp(80))
        self.list.itemChanged.connect(self._item_changed)
        lay.addWidget(self.list)
        self.hint = muted_label("All the tags you tick must be on a game.")
        lay.addWidget(self.hint)
        self.counts: list[tuple[str, int]] = []
        self.selected: set[str] = set()

    def fill(self, counts: list[tuple[str, int]], selected) -> None:
        self.counts, self.selected = list(counts), set(selected)
        self._refill()

    def _refill(self, *_: object) -> None:
        q = game_index.fold(self.find.text()).replace(" ", "-")
        rows = [(t, n) for t, n in self.counts if not q or q in t]
        known = {t for t, _ in rows}
        rows = [(t, 0) for t in sorted(self.selected) if t not in known and (not q or q in t)] + rows
        self.list.blockSignals(True)
        self.list.clear()
        for t, n in rows[:self.SHOWN]:
            it = QListWidgetItem(f"{t.replace('-', ' ')}  ({n:,})" if n else t.replace("-", " "))
            it.setData(Qt.ItemDataRole.UserRole, t)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if t in self.selected else Qt.CheckState.Unchecked)
            self.list.addItem(it)
        self.list.blockSignals(False)

    def _item_changed(self, it: QListWidgetItem) -> None:
        t, on = it.data(Qt.ItemDataRole.UserRole), it.checkState() == Qt.CheckState.Checked
        (self.selected.add if on else self.selected.discard)(t)
        self.toggled.emit(t, on)


class EnginePicker(QWidget):
    """The Engines menu: one checkbox per itch.io list, grouped, with "Select all" / "None"."""

    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(6)
        head = QLabel("Show games made with")
        head.setStyleSheet("font-weight: bold;")
        head.setWordWrap(False)
        top.addWidget(head)
        top.addStretch(1)
        self.all_btn = button("Select all", kind="Flat")
        self.all_btn.clicked.connect(lambda: self._set_all(True))
        top.addWidget(self.all_btn)
        self.none_btn = button("None", kind="Flat")
        self.none_btn.clicked.connect(lambda: self._set_all(False))
        top.addWidget(self.none_btn)
        lay.addLayout(top)
        self.boxes: dict[str, QCheckBox] = {}
        group = None
        # every list, the experimental engines' too: those boxes are hidden while the setting is off
        for src in itch.STABLE_SOURCES + itch.EXPERIMENTAL_SOURCES:
            if src.group != group:
                group = src.group
                gl = QLabel(group)
                gl.setObjectName("Muted")
                gl.setWordWrap(False)
                gl.setStyleSheet("font-weight: bold; padding-top: 6px;")
                lay.addWidget(gl)
            cb = QCheckBox(src.label)
            cb.setChecked(True)
            cb.toggled.connect(lambda *_: self.changed.emit())
            lay.addWidget(cb)
            self.boxes[src.key] = cb
        self.sync_experimental()

    def sync_experimental(self) -> None:
        """Show the experimental engines' boxes only while they are listed (itch.SOURCES)."""
        listed = {s.key for s in itch.SOURCES}
        for k, cb in self.boxes.items():
            cb.setVisible(k in listed)

    def selected(self) -> list[str]:
        listed = {s.key for s in itch.SOURCES}
        return [k for k, cb in self.boxes.items() if cb.isChecked() and k in listed]

    def set_selected(self, keys) -> None:
        keys = set(keys)
        listed = {s.key for s in itch.SOURCES}
        for k, cb in self.boxes.items():
            if k not in listed:
                continue          # a hidden experimental list keeps its box as it is
            cb.blockSignals(True)
            cb.setChecked(k in keys)
            cb.blockSignals(False)

    def _set_all(self, on: bool) -> None:
        self.set_selected(self.boxes if on else ())
        self.changed.emit()


class DiscoverPage(QWidget):
    PREFETCH_UP_TO = 200       # keep fetching rounds in the background while the list is shorter than this
    FETCH_DELAY_MS = 350       # pause between two feed requests (be gentle with itch.io)
    PREFETCH_DELAY_MS = 350    # pause before a background round starts
    SEARCH_UP_TO = 400         # a search checks at most this many games, all engines together ("Search further" adds as many)
    SEARCH_DELAY_MS = 150      # itch's feeds have no text search, so the search is "load more and look"
    INDEX_SEARCH_MAX = 1000    # index matches shown at most (best first: title matches lead)
    SEARCH_ENOUGH = 24         # with this many matches a search stops looking on its own (scrolling still loads more)
    API_SEARCH_DELAY_MS = 600  # typing pause before itch's own search runs (signed in only)
    ENGINES_DELAY_MS = 450     # pause after ticking engines before the list reloads
    SCROLL_MARGIN = GameCardDelegate.GRID.height() * 2   # px from the bottom that count as "near the end"
    FILTERS_SETTING = "discover_filters"
    ENGINES_SETTING = "discover_engines"

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.http = ctx.itch_http
        self.covers = CoverLoader(self.http, self)
        self.sizes = SizeLoader(ctx, self)
        self.sizes.still_wanted = self._size_wanted
        self.model = GamesModel(ctx, self.covers, self.sizes)
        self.proxy = GamesFilter()
        self.proxy.setSourceModel(self.model)
        self.states: dict[tuple, ListState] = {}
        self.jobs: dict[tuple, Job] = {}    # the "Your itch games" fetch (itch's API, not a feed)
        self.feed_cache: dict[str, list] = {}   # feed URL → its games, this session (shared by engine selections)
        self._job: Optional[Job] = None     # the one feed request in flight (rounds fetch one page at a time)
        self._last_request = 0.0
        self.view_key = ENGINES_VIEW
        self.engine_keys: tuple = tuple(s.key for s in itch.SOURCES)
        self.verified_user = False
        self.started = False
        self.prefetch_limit = self.PREFETCH_UP_TO
        self._filters_cache: Optional[itch.FeedFilters] = None
        self.search_limit = self.SEARCH_UP_TO   # games a search checks before it stops
        self._more_timer = QTimer(self)         # the one pending background round (owned: dies with the page)
        self._more_timer.setSingleShot(True)
        self._more_timer.timeout.connect(self._prefetch)
        self._more_key: Optional[tuple] = None
        self._pump_timer = QTimer(self)         # the polite pause before a round's next feed request
        self._pump_timer.setSingleShot(True)
        self._pump_timer.timeout.connect(self._pump)
        self._engines_timer = QTimer(self)
        self._engines_timer.setSingleShot(True)
        self._engines_timer.timeout.connect(self._engines_picked)
        self._api_timer = QTimer(self)          # itch's own search, after a pause in typing
        self._api_timer.setSingleShot(True)
        self._api_timer.timeout.connect(self._start_api_search)
        self._api_job: Optional[Job] = None
        self._api_results: dict[str, itch.SearchResults] = {}   # per query, this session
        self._api_error = ""
        self.index = game_index.default_index(load=False)   # PSPURP's own game index (loaded + synced in a Job)
        self._index_job: Optional[Job] = None
        self._index_search_q = ""   # the search the list currently shows index results for
        self._index_search_total = 0

        lay = page_layout(self)

        head = QHBoxLayout()
        head.setSpacing(theme.BAR_GAP)
        head.addLayout(title_block("Discover", "Games on itch.io for every system PSPURP supports. Free games can be "
                                   "downloaded straight into your library."), 1)
        self.account = ItchAccountBar(ctx, compact=True)
        head.addWidget(self.account, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)

        # row 1: which view + the engines menu + search. Row 2 (wraps): ordering, price, genre, tags.
        row = QHBoxLayout()
        row.setSpacing(theme.BAR_GAP)
        self.segments: dict[str, SegmentButton] = {}
        self.browse_btn = SegmentButton("itch.io games")
        self.browse_btn.setToolTip("Games on itch.io for the engines you pick, in one list")
        self.browse_btn.clicked.connect(lambda _c=False: self.show_view(ENGINES_VIEW))
        self.owned_btn = SegmentButton("Your itch.io games")
        self.owned_btn.setToolTip("Games you bought or claimed on itch.io")
        self.owned_btn.clicked.connect(lambda _c=False: self.show_view(OWNED_KEY))
        for k, b in ((ENGINES_VIEW, self.browse_btn), (OWNED_KEY, self.owned_btn)):
            row.addWidget(b)
            self.segments[k] = b
        self.engines_btn = QPushButton()
        self.engines_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.engines_btn.setToolTip("Which kinds of games to show. Each one is an itch.io list; they're merged into one.")
        self.engine_picker = EnginePicker()
        self.engine_picker.changed.connect(self._engines_toggled)
        menu = QMenu(self.engines_btn)
        wa = QWidgetAction(menu)
        wa.setDefaultWidget(self.engine_picker)
        menu.addAction(wa)
        menu.aboutToHide.connect(self._engines_menu_closed)
        self.engines_btn.setMenu(menu)
        self.engines_menu = menu
        row.addWidget(self.engines_btn)
        row.addStretch(1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search games")
        self.search.setToolTip("Looks through the games in this list. If nothing matches, PSPURP keeps loading "
                               "more of every engine's list for you.")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icons.icon("search", 16, theme.tokens().text_muted), QLineEdit.ActionPosition.LeadingPosition)
        fit_text_width(self.search, "Search games", extra=2 * 16 + theme.sp(8))
        self.search.setMaximumWidth(theme.sp(80))
        self.search.textChanged.connect(self._search)
        row.addWidget(self.search, 1)
        fit_control(self.browse_btn, self.owned_btn, self.engines_btn, self.search)
        lay.addLayout(row)

        # --- filters (itch feed segments) + the order -------------------------------
        # row A (wraps): order, price, genre, Windows only; "Clear filters" keeps the row's right end.
        # row B (wraps): tag chips + "Other tag…". Every control is one height (fit_control), one gap (BAR_GAP).
        self.filters_box = QWidget()
        fb = QVBoxLayout(self.filters_box)
        fb.setContentsMargins(0, 0, 0, 0)
        fb.setSpacing(theme.BAR_GAP)
        row_a = QHBoxLayout()
        row_a.setSpacing(theme.BAR_GAP)
        opts = QWidget()
        self.opts_flow = FlowLayout(opts, theme.BAR_GAP, theme.BAR_GAP)
        self.sort_box = self._combo(itch.ORDERS, "Order of the list. Popular, Top rated and Top sellers take turns "
                                                 "between the engines, so no engine fills the top.")
        self.price_box = self._combo(itch.PRICES, "Price")
        self.genre_box = self._combo(itch.GENRES, "Genre, as the developer set it on itch.io")
        self.list_box = self._combo((("", "All games"),), "Only games in your own game lists: any of them, or one")
        self.list_box.currentIndexChanged.connect(self._list_picked)
        for w in (self.sort_box, self.price_box, self.genre_box, self.list_box):
            self.opts_flow.addWidget(w)
        self.windows_only = QCheckBox("Windows downloads only")
        self.windows_only.setToolTip("Hide games that itch.io only has as a browser version or for other systems. "
                                     "Browser versions made with EasyRPG can be downloaded too, so they show by default.")
        self.windows_only.toggled.connect(self._filters_changed)
        self.opts_flow.addWidget(self.windows_only)
        row_a.addWidget(opts, 1)
        self.clear_btn = button("Clear filters", "cross", kind="Flat")
        self.clear_btn.clicked.connect(self.clear_filters)
        keep = self.clear_btn.sizePolicy()
        keep.setRetainSizeWhenHidden(True)   # showing / hiding it never re-flows the row
        self.clear_btn.setSizePolicy(keep)
        row_a.addWidget(self.clear_btn, 0, Qt.AlignmentFlag.AlignTop)
        fb.addLayout(row_a)
        tags = QWidget()
        self.tags_flow = FlowLayout(tags, theme.BAR_GAP, theme.BAR_GAP)
        self.tag_chips: dict[str, SegmentButton] = {}
        for slug in itch.POPULAR_TAGS:
            self._add_tag_chip(slug)
        self.other_tag = QLineEdit()
        self.other_tag.setPlaceholderText("Other tag…")
        self.other_tag.setToolTip("Any itch.io tag, e.g. “yume nikki” or “retro”. Press Enter to add it.")
        self.other_tag.setFixedWidth(fit_text_width(self.other_tag, "Other tag…", extra=theme.sp(8)))
        self.other_tag.returnPressed.connect(self._add_other_tag)
        self.tags_flow.addWidget(self.other_tag)
        self.more_tags = QPushButton("More tags")
        self.more_tags.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_tags.setToolTip("Every tag of the games in PSPURP's index for these engines, most used first")
        self.tag_picker = TagPicker()
        self.tag_picker.toggled.connect(self._tag_picked)
        tmenu = QMenu(self.more_tags)
        twa = QWidgetAction(tmenu)
        twa.setDefaultWidget(self.tag_picker)
        tmenu.addAction(twa)
        tmenu.aboutToShow.connect(self._fill_tag_picker)
        self.more_tags.setMenu(tmenu)
        self.more_tags.setVisible(False)   # only while the index can filter the list's tags
        self.tags_flow.addWidget(self.more_tags)
        fb.addWidget(tags)
        fit_control(self.sort_box, self.price_box, self.genre_box, self.list_box, self.windows_only, self.clear_btn, self.other_tag,
                    self.more_tags)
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
        self.search_further_btn.setToolTip(f"Check the next {self.SEARCH_UP_TO} games too")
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
        self.fit = FitGrid(self.view, self.delegate, GameCardDelegate.card_min(), GameCardDelegate.card_height)
        self.animator = self.delegate.animator = CoverAnimator(self.view, self.model)
        self.view.setMouseTracking(True)
        self.view.setViewMode(QListView.ViewMode.IconMode)
        self.view.setResizeMode(QListView.ResizeMode.Adjust)
        self.view.setMovement(QListView.Movement.Static)
        self.view.setWrapping(True)
        self.view.setUniformItemSizes(True)
        self.view.setGridSize(self.delegate.cell)
        self.view.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.view.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.view.selectionModel().currentChanged.connect(self._current_changed)
        self._lists_hooks(self.view, self.model)
        sb = self.view.verticalScrollBar()
        sb.valueChanged.connect(self._scrolled)
        sb.rangeChanged.connect(lambda *_: self._scrolled())
        self.stack.addWidget(self.view)
        self.loading = QWidget()
        lo = QVBoxLayout(self.loading)
        lo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lo.setSpacing(12)
        self.loading_text = muted_label("Getting the list from itch.io…")
        self.loading_text.setWordWrap(False)   # a wrapped label in a centred layout is sized by sizeHint and gets clipped
        self.loading_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lo.addWidget(self.loading_text, 0, Qt.AlignmentFlag.AlignHCenter)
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
        self.no_engine = EmptyState("compass", "Pick at least one engine",
                                    "Choose the kinds of games to show with the Engines button above.", "Select all")
        self.no_engine.button.clicked.connect(lambda: self.set_engines([s.key for s in itch.SOURCES]))
        self.stack.addWidget(self.no_engine)
        self.nothing = EmptyState("search", "Nothing here", "itch.io has no games in this list right now.")
        self.stack.addWidget(self.nothing)
        self.searching = EmptyState("search", "Searching more games…",
                                    "Nothing in the games loaded so far. PSPURP is loading more of these lists.")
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
                                   "Try fewer tags, another genre or price, or more engines.", "Clear filters")
        self.no_match.button.setIcon(icons.icon("cross", 18, theme.tokens().accent_text))
        self.no_match.button.clicked.connect(self.clear_filters)
        self.stack.addWidget(self.no_match)
        ll.addWidget(self.stack, 1)
        ll.addWidget(self._build_api_box())
        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.status = muted_label("")
        foot.addWidget(self.status, 1)
        self.index_note = muted_label("")
        self.index_note.setWordWrap(False)
        self.index_note.setToolTip("Popular, Newest, Recently updated, Price and Title, tags and the search use "
                                   f"{APP_NAME}'s own list of itch.io games. Top rated, Top sellers and On sale "
                                   "come straight from itch.io.")
        foot.addWidget(self.index_note)
        self.retry_btn = button("Try again", "sync", kind="Flat")
        self.retry_btn.clicked.connect(self.retry)
        self.retry_btn.setVisible(False)
        foot.addWidget(self.retry_btn)
        self.more_indicator = QWidget()
        mi = QHBoxLayout(self.more_indicator)
        mi.setContentsMargins(0, 0, 0, 0)
        mi.setSpacing(8)
        self.more_text = muted_label("Loading more…")
        self.more_text.setWordWrap(False)
        mi.addWidget(self.more_text)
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
        self.details.sign_in_requested.connect(self.account.start_login)
        self.details.other_shown.connect(lambda: (self._unpick(self.view), self._unpick(self.api_view)))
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
            b.setChecked(k == self.view_key)
        self._fill_list_box()
        ctx.lists_changed.connect(self._lists_changed)   # after the models' own slots
        self._restore_filters()
        self._restore_engines()
        self._exp_shown = itch.experimental_on()
        self.ctx.settings_changed.connect(self._experimental_changed)
        self.stack.setCurrentWidget(self.loading)

    def _build_api_box(self) -> QWidget:
        """'From itch.io search': itch's own search (signed in), only games PSPURP can run, below the list."""
        box = QWidget()
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 4, 0, 0)
        bl.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(8)
        h = QLabel("From itch.io search")
        h.setStyleSheet("font-weight: bold;")
        h.setWordWrap(False)
        head.addWidget(h)
        self.api_status = muted_label("")
        head.addWidget(self.api_status, 1)
        self.api_show_hidden = button("Show them", "search", kind="Flat")
        self.api_show_hidden.setCheckable(True)
        self.api_show_hidden.toggled.connect(lambda *_: self._refresh_api_group(force=True))
        head.addWidget(self.api_show_hidden)
        bl.addLayout(head)
        self.api_model = GamesModel(self.ctx, self.covers, self.sizes)
        self.api_view = QListView()
        self.api_view.setObjectName("LibraryView")
        self.api_view.setModel(self.api_model)
        api_delegate = GameCardDelegate(self.api_model, self.api_view)
        self.api_view.setItemDelegate(api_delegate)
        api_delegate.animator = CoverAnimator(self.api_view, self.api_model)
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
        self._lists_hooks(self.api_view, self.api_model)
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
            fit_control(chip)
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

    def _fill_tag_picker(self) -> None:
        f = self._filters()
        keys = [k for k in self.engine_keys if self.index.serves(k)]
        base = itch.FeedFilters(windows_only=f.windows_only, price=f.price, genre=f.genre, tags=f.tags)
        self.tag_picker.fill(self.index.tag_counts(keys, base) if self.index.ready else [], f.tags)

    def _tag_picked(self, slug: str, on: bool) -> None:
        """A tag ticked in "More tags": it becomes (or un-ticks) one of the tag chips."""
        chip = self.tag_chips.get(slug)
        if on:
            self._add_tag_chip(slug, checked=True)
        elif chip is not None and chip.isChecked():
            chip.setChecked(False)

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

    def _save_extra(self, name: str, value: object) -> None:
        try:
            self.ctx.settings.extra[name] = value
            self.ctx.settings.save()
        except (OSError, TypeError, AttributeError):
            pass

    def _filters_changed(self, *_: object) -> None:
        self._filters_cache = None
        f = self._filters()
        self.clear_btn.setVisible(f.active or bool(self.list_filter))
        self._save_extra(self.FILTERS_SETTING, f.to_dict())
        if self.started:
            self._activate()

    def clear_filters(self) -> None:
        widgets = [self.sort_box, self.price_box, self.genre_box, self.list_box, *self.tag_chips.values()]
        for w in widgets:
            w.blockSignals(True)
        for c in (self.sort_box, self.price_box, self.genre_box, self.list_box):
            c.setCurrentIndex(0)
        for chip in self.tag_chips.values():
            chip.setChecked(False)
        for w in widgets:
            w.blockSignals(False)
        self._filters_changed()

    # --- "In my lists" ------------------------------------------------------------
    LIST_NAME_W = 200     # px of a list's name in the filter before it is cut

    @property
    def list_filter(self) -> str:
        """"" = off, ANY_LIST, or a list's id. Not remembered: a forgotten one would hide nearly everything."""
        return self.list_box.currentData() or ""

    def _listing(self) -> bool:
        """The page shows the games of the player's lists (also ones no feed brought), not itch.io's lists."""
        return bool(self.list_filter) and self.view_key == ENGINES_VIEW

    def _fill_list_box(self) -> None:
        """All games · In my lists · each own list · Liked; hidden while there is no list to pick."""
        keep, box, lists = self.list_filter, self.list_box, self.ctx.lists
        liked = lists.liked if lists.liked.games or keep == lists.liked.id else None
        box.blockSignals(True)
        box.clear()
        box.addItem("All games", "")
        if lists.own:
            box.addItem("In my lists", ANY_LIST)
            box.insertSeparator(box.count())
        fm = box.fontMetrics()
        for gl in lists.own + ([liked] if liked else []):
            box.addItem(fm.elidedText(gl.name, Qt.TextElideMode.ElideRight, self.LIST_NAME_W), gl.id)
            box.setItemData(box.count() - 1, gl.name, Qt.ItemDataRole.ToolTipRole)
        box.setCurrentIndex(max(0, box.findData(keep) if keep else 0))
        box.blockSignals(False)
        box.setVisible(box.count() > 1)

    def _list_picked(self, *_: object) -> None:
        self.clear_btn.setVisible(self._filters().active or bool(self.list_filter))
        if self.started and self.view_key == ENGINES_VIEW:   # his own itch.io games are not narrowed
            self._activate()

    def _lists_changed(self) -> None:
        """A list was made, filled, renamed or deleted: the filter offers the new ones, and the games follow."""
        was = self.list_filter
        self._fill_list_box()
        if was and not self.list_filter:   # the chosen list is gone: back to every game
            self._drop_listed()
            self._list_picked()
        elif was:
            self._refresh_listed()

    def _drop_listed(self) -> None:
        for key in [k for k in self.states if k[0] == LISTED_VIEW]:
            del self.states[key]

    def _refresh_listed(self) -> None:
        """The lists or what is known about their games changed: same place, same picked card, new games."""
        self._drop_listed()
        if not self.started or not self._listing() or not self.engine_keys:
            return
        games = self._state().games
        if games != self.model.games:
            picked = self.view.currentIndex().data(ROLE_GAME)
            sb = self.view.verticalScrollBar()
            pos = sb.value()
            self.model.set_games(games)
            self.view.doItemsLayout()
            row = next((i for i, g in enumerate(games) if picked is not None and g.url == picked.url), -1)
            idx = self.proxy.mapFromSource(self.model.index(row)) if row >= 0 else QModelIndex()
            if idx.isValid():     # the details already show it
                sm = self.view.selectionModel()
                sm.blockSignals(True)
                sm.setCurrentIndex(idx, sm.SelectionFlag.ClearAndSelect)
                sm.blockSignals(False)
            sb.setValue(pos)
        self._show_list()
        self._update_footer()

    def _chosen_lists(self) -> list:
        f = self.list_filter
        return [gl for gl in self.ctx.lists.lists if (not gl.is_liked if f == ANY_LIST else gl.id == f)]

    def _listed_words(self) -> str:
        """"your lists" / "“Horror”"."""
        return "your lists" if self.list_filter == ANY_LIST else "“" + "”, “".join(
            gl.name for gl in self._chosen_lists()) + "”"

    def _listed_state(self) -> ListState:
        """The listed games: details from the index and the feeds loaded so far, else what the list knows."""
        loaded: dict[str, ItchGame] = {}
        for games in [*self.feed_cache.values(), *(st.games + st.held for st in self.states.values())]:
            for g in games:
                loaded[page_key(g.url)] = g
        feed = self.states.get((ENGINES_VIEW, self._filters(), self.engine_keys))
        games, left_out = listed_games(self.index, [r for gl in self._chosen_lists() for r in gl.games],
                                       self.engine_keys, self._filters(), loaded,
                                       {page_key(g.url) for g in feed.games + feed.held} if feed is not None else ())
        return ListState(games=games, loaded=True, exhausted=True, left_out=left_out)

    def _listed_status(self, st: ListState, shown: int) -> str:
        n = len(st.games)
        text = (f"{shown} of {plural(n, 'game')}" if shown != n else plural(n, "game")) + f" in {self._listed_words()}"
        if st.left_out:
            text += f" · {st.left_out} more left out by the engines or filters"
        return text

    # --- engines ----------------------------------------------------------------
    def _experimental_changed(self) -> None:
        """Settings › Ren'Py visual novels switched: the Ren'Py list appears, selected, or goes away."""
        on = bool(self.ctx.settings.renpy_games)
        if on == getattr(self, "_exp_shown", None):
            return
        self._exp_shown = on
        itch.set_experimental(on)
        self.engine_picker.sync_experimental()
        exp = [s.key for s in itch.EXPERIMENTAL_SOURCES]
        keys = [k for k in self.engine_keys if k not in exp] + (exp if on else [])
        self.set_engines(keys)

    def _restore_engines(self) -> None:
        saved = (self.ctx.settings.extra or {}).get(self.ENGINES_SETTING)
        known = [s.key for s in itch.SOURCES]
        if isinstance(saved, list):
            keys = tuple(k for k in known if k in {str(x) for x in saved})
        else:
            keys = itch.DEFAULT_SOURCES   # first run: every engine but the opt-in ones
        exp = tuple(s.key for s in itch.EXPERIMENTAL_SOURCES) if itch.experimental_on() else ()
        extra = self.ctx.settings.extra if isinstance(self.ctx.settings.extra, dict) else {}
        if not isinstance(saved, list):
            keys = tuple(k for k in known if k in set(keys) | set(exp))     # Ren'Py is a default engine now
        elif exp and extra.pop(RENPY_UPGRADE, None):
            # first start after the update that made Ren'Py a normal engine: its list joins the saved selection
            # once (unticking it afterwards sticks)
            keys = tuple(k for k in known if k in set(keys) | set(exp))
            extra[self.ENGINES_SETTING] = list(keys)
        self.engine_keys = keys
        self.engine_picker.set_selected(keys)
        self._update_engines_button()

    def _update_engines_button(self) -> None:
        n, total = len(self.engine_keys), len(itch.SOURCES)
        if n == total:
            text = f"Engines: all {total}"
        elif n == 1:
            text = "Engine: " + itch.SOURCES_BY_KEY[self.engine_keys[0]].chip
        elif n == 0:
            text = "Engines: none"
        else:
            text = f"Engines: {n} of {total}"
        self.engines_btn.setText(text)

    def set_engines(self, keys) -> None:
        """Show these engines' lists merged (remembered in the settings). Reloads at once."""
        wanted = {str(k) for k in keys}
        keys = tuple(s.key for s in itch.SOURCES if s.key in wanted)
        self._engines_timer.stop()
        self.engine_picker.set_selected(keys)
        changed = keys != self.engine_keys
        self.engine_keys = keys
        self._update_engines_button()
        self._save_extra(self.ENGINES_SETTING, list(keys))
        if not changed and self.view_key == ENGINES_VIEW:
            return
        self.view_key = ENGINES_VIEW
        if self.started:
            self._activate()

    def _engines_toggled(self) -> None:
        """A box in the Engines menu changed: the list follows after a short pause (several boxes in a row)."""
        self._engines_timer.start(self.ENGINES_DELAY_MS)

    def _engines_menu_closed(self) -> None:
        if self._engines_timer.isActive():
            self._engines_timer.stop()
            self._engines_picked()

    def _engines_picked(self) -> None:
        self.set_engines(self.engine_picker.selected())

    def selected_sources(self) -> list[itch.FeedSource]:
        return [itch.SOURCES_BY_KEY[k] for k in self.engine_keys]

    # --- views ------------------------------------------------------------------
    def _key(self) -> tuple:
        if self.view_key == OWNED_KEY:
            return (OWNED_KEY, None, ())
        if self._listing():
            return (LISTED_VIEW, self._filters(), self.engine_keys, self.list_filter)
        return (ENGINES_VIEW, self._filters(), self.engine_keys)

    def _state(self) -> ListState:
        key = self._key()
        st = self.states.get(key)
        if st is None and key[0] == LISTED_VIEW:
            st = self.states[key] = self._listed_state()
        elif st is None:
            st = self.states[key] = ListState()
            if key[0] == ENGINES_VIEW:
                st.merge = MergedFeed(self.selected_sources(), key[1])
        return st

    def show_view(self, view: str) -> None:
        """"engines" (the merged itch.io lists) or "owned" (Your itch games)."""
        self.view_key = OWNED_KEY if view == OWNED_KEY else ENGINES_VIEW
        self._activate()

    def select_source(self, key: str) -> None:
        """Your itch games, or one engine's list on its own (tests, links)."""
        if key == OWNED_KEY:
            self.show_view(OWNED_KEY)
        else:
            self.set_engines([key])

    def _activate(self) -> None:
        """Show the current view's list (from memory when it was loaded before, else start loading it)."""
        self._cancel_paging()
        self.search_limit = self.SEARCH_UP_TO
        key = self.view_key
        for k, b in self.segments.items():
            b.setChecked(k == key)
        owned = key == OWNED_KEY
        self.engines_btn.setVisible(not owned)
        self.filters_box.setVisible(not owned)
        self.filters_hint.setVisible(owned)
        self.view.clearSelection()
        self.details.show_game(None)
        if owned and not self.ctx.itch_signed_in:
            self.model.set_games([])
            self.stack.setCurrentWidget(self.sign_in_prompt)
            self._update_footer()
            self._schedule_api_search()
            return
        if not owned and not self.engine_keys:
            self.model.set_games([])
            self.stack.setCurrentWidget(self.no_engine)
            self._update_footer()
            self._schedule_api_search()
            return
        self._drop_listed()   # read afresh: the feeds may know more by now
        st = self._state()
        self._release_held(st)
        self.model.set_games(st.games)
        self._index_search_q = ""
        if self._index_searching():
            self._apply_index_search()
        if self._blocked(st) and not st.games and not self._index_searching():
            set_empty_text(self.error, self._error_text(st))
            self.stack.setCurrentWidget(self.error)
        elif not st.loaded:
            self.load_more()
        else:
            self._show_list()
        self._update_footer()
        self._maybe_load_more()
        self._schedule_api_search()

    def _show_list(self) -> None:
        if self.view_key == ENGINES_VIEW and not self.engine_keys:
            self.stack.setCurrentWidget(self.no_engine)
            return
        st = self._state()
        if self._index_searching():
            if self.proxy.rowCount():
                self.stack.setCurrentWidget(self.view)
            else:
                self.no_results_further.setVisible(False)
                set_empty_text(self.no_results, f"No games named “{self.search.text().strip()}” for "
                                                f"{self._engines_text()} on itch.io. Try other words or more engines.")
                self.stack.setCurrentWidget(self.no_results)
            return
        if self._listing() and not self.proxy.rowCount():
            if st.games:
                self.no_results_further.setVisible(False)
                set_empty_text(self.no_results, f"No games named “{self.search.text().strip()}” in "
                                                f"{self._listed_words()}.")
                self.stack.setCurrentWidget(self.no_results)
            elif st.left_out:
                self.stack.setCurrentWidget(self.no_match)
            else:
                set_empty_text(self.nothing, f"No itch.io games in {self._listed_words()} yet. "
                                             "“Add to list” in a game's details puts it in one.")
                self.stack.setCurrentWidget(self.nothing)
            return
        if not st.games:
            if self.view_key != OWNED_KEY and self._filters().active:
                self.stack.setCurrentWidget(self.no_match)
                return
            set_empty_text(self.nothing,
                "You don't own any games on itch.io yet. Free games you “claim” on itch.io show up here too."
                if self.view_key == OWNED_KEY else "itch.io has no games in these lists right now.")
            self.stack.setCurrentWidget(self.nothing)
        elif self.proxy.rowCount() == 0:
            q = self.search.text().strip()
            capped = self._search_capped(st)
            self.no_results_further.setVisible(capped)
            if self._can_search_more(st):
                set_empty_text(self.searching, f"No “{q}” in the {len(st.games)} games loaded so far. "
                                               "PSPURP is loading more of these lists.")
                self.stack.setCurrentWidget(self.searching)
            else:
                where = "your itch.io games" if self.view_key == OWNED_KEY else "these lists"
                first = f"the first {len(st.games)} games of {where}" if capped else f"{where} ({len(st.games)} checked)"
                hint = ("itch.io's own search covers every game on the site." if self.ctx.itch_signed_in or
                        not itch.login_available() else
                        "Sign in to itch.io for a broader search, or use itch.io's own search.")
                set_empty_text(self.no_results, f"No games named “{q}” in {first}. {hint}")
                self.stack.setCurrentWidget(self.no_results)
        else:
            self.stack.setCurrentWidget(self.view)

    # --- list state helpers -------------------------------------------------------
    def _more_possible(self, st: ListState) -> bool:
        """More games can still be fetched for this list (a round under way counts)."""
        if st.merge is None:
            return not st.exhausted and not st.error
        return bool(st.queue) or bool(st.merge.due())

    def _blocked(self, st: ListState) -> bool:
        """Nothing more loads without "Try again": the owned list failed, or every engine left failed."""
        if st.merge is None:
            return bool(st.error)
        return not self._more_possible(st) and bool(st.merge.failed())

    def _error_text(self, st: ListState) -> str:
        if st.merge is None:
            return st.error
        failed = st.merge.failed()
        if not failed:
            return ""
        if len(failed) == len(st.merge.engines):
            return failed[0].error
        names = ", ".join(e.source.chip for e in failed)
        return f"{names} didn't load. {failed[0].error}"

    def _loading(self, key: Optional[tuple] = None) -> bool:
        key = key or self._key()
        st = self.states.get(key)
        return key in self.jobs or bool(st is not None and st.queue)

    def busy(self) -> bool:
        """Anything still being fetched for any list (tests wait on this)."""
        return bool(self.jobs) or self._job is not None or self._pump_timer.isActive()

    def _searching(self) -> bool:
        return bool(self.search.text().strip()) and self.view_key != OWNED_KEY and not self._listing()

    def _can_search_more(self, st: ListState) -> bool:
        """A search keeps loading while it has checked fewer than ``search_limit`` games (all engines together)."""
        return (self._searching() and not self._index_searching() and self._more_possible(st) and not st.held
                and len(st.games) < self.search_limit)

    def _search_capped(self, st: ListState) -> bool:
        """The search stopped at its cap although the lists have more ("Stopped after N games")."""
        return (self._searching() and not self._index_searching() and not self._blocked(st)
                and (bool(st.held) or self._more_possible(st)) and len(st.games) >= self.search_limit)

    def _release_held(self, st: ListState) -> list:
        """Move games fetched past a search's cap into the list (all of them once no search is on)."""
        if not st.held:
            return []
        room = max(0, self.search_limit - len(st.games)) if self._searching() else len(st.held)
        moved, st.held = st.held[:room], st.held[room:]
        st.games += moved
        return moved

    def search_further(self) -> None:
        """'Search further': check another SEARCH_UP_TO games."""
        st = self._state()
        self.search_limit = len(st.games) + self.SEARCH_UP_TO
        self.model.append_games(self._release_held(st))
        self._update_footer()
        self._show_list()
        self._maybe_load_more()

    def _cancel_paging(self) -> None:
        """Stop the background fetching (the next round and itch's own search). A request already on its way
        still lands in its list; the round goes on when that list is shown again."""
        self._more_timer.stop()
        self._pump_timer.stop()
        self._more_key = None
        self._cancel_api()

    def retry(self) -> None:
        st = self._state()
        st.error = ""
        if st.merge is not None:
            st.merge.clear_errors()
        self.load_more()

    # --- loading: the owned list (one API call) or a round over the engines ---------
    def load_more(self) -> None:
        key = self._key()
        if key in self.jobs or key[0] == LISTED_VIEW:
            return
        if key[0] == ENGINES_VIEW and not key[2]:
            return
        st = self._state()
        if key[0] == OWNED_KEY:
            if st.exhausted:
                return
            client = self.ctx.itch_client()
            if client is None:
                self.show_view(OWNED_KEY)
                return
            if not st.games:
                self.stack.setCurrentWidget(self.loading)
            job = Job(client.owned_games, with_progress=False)
            job.key = key
            self.jobs[key] = job
            # bound-method slots: Qt drops them when this page is destroyed, so a late answer can't hit dead widgets
            job.finished_ok.connect(self._owned_loaded)
            job.failed.connect(self._owned_failed)
            job.start()
            self._update_footer()
            return
        if not st.queue:
            due = st.merge.due()
            if not due:
                return
            # one round: the next page of every engine whose last page was full, one request after the other
            st.queue, st.round_total, st.round_done = list(due), len(due), 0
        if not st.games:
            self._set_loading_text(st)
            self.stack.setCurrentWidget(self.loading)
        self._pump()
        self._update_footer()

    def _round_text(self, st: ListState) -> str:
        if st.round_total <= 1:
            return "Getting the list from itch.io…" if not st.games else "Loading more…"
        n = min(st.round_done + 1, st.round_total)
        return f"Loading {n} of {st.round_total} lists…"

    def _set_loading_text(self, st: ListState) -> None:
        self.loading_text.setText(self._round_text(st))
        self.more_text.setText(self._round_text(st) if st.round_total > 1 else "Loading more…")

    def _pump(self) -> None:
        """Fetch the next feed page of the shown list's round: one request at a time, with a pause in between.
        Pages fetched before (another engine selection, another local order) come from memory."""
        if self._job is not None or not self.started or not self.isVisible():
            return
        key = self._key()
        st = self.states.get(key)
        if key[0] != ENGINES_VIEW or st is None or not st.queue:
            return
        src = st.queue[0]
        page = st.merge.next_page(src.key)
        url = src.url(page, filters=key[1])
        self._set_loading_text(st)
        if key[1].tags:   # tags are always filtered here: never a burst of itch tag lists, one per engine
            if self._index_job is not None and not self.index.loaded:
                return    # _index_synced restarts the list once the index is read
            games = (self.index.page(src.key, self.index.tag_filters(key[1]), page)
                     if self.index.has_data(src.key) else [])   # no index copy yet: nothing to match tags on
            self._engine_answered(key, src, games, "")
            return
        if self.index.can_serve(src.key, key[1]):   # from PSPURP's index: no request to itch.io
            self._engine_answered(key, src, self.index.page(src.key, key[1], page), "")
            return
        if self._index_loading(src, key[1]):     # _index_synced restarts the list once the index is read
            return
        if url in self.feed_cache:
            self._engine_answered(key, src, self.feed_cache[url], "")
            return
        wait = self.FETCH_DELAY_MS - (time.monotonic() - self._last_request) * 1000
        if wait > 0:
            self._pump_timer.start(int(wait) + 1)
            return
        self._last_request = time.monotonic()
        job = Job(itch.fetch_feed, src, page, http=self.http, filters=key[1], with_progress=False)
        job.key, job.src, job.url = key, src, url
        self._job = job
        job.finished_ok.connect(self._feed_loaded)
        job.failed.connect(self._feed_failed)
        job.start()

    def _feed_loaded(self, games: list) -> None:
        job = self.sender()
        if job is not self._job:
            return
        self._job = None
        self._last_request = time.monotonic()
        self.feed_cache[job.url] = list(games)
        self._engine_answered(job.key, job.src, games, "")

    def _feed_failed(self, message: str, _details: str) -> None:
        job = self.sender()
        if job is not self._job:
            return
        self._job = None
        self._last_request = time.monotonic()
        self._engine_answered(job.key, job.src, [], message or itch.OFFLINE_MSG)

    def _engine_answered(self, key: tuple, src: itch.FeedSource, games: list, error: str) -> None:
        st = self.states.get(key)
        if st is not None and st.queue and st.queue[0].key == src.key:
            st.queue.pop(0)
            st.round_done += 1
            if error:
                st.merge.fail(src.key, error)
            else:
                st.merge.add_page(src.key, games)
            if not st.queue:
                self._round_finished(key)
        self._update_footer()
        self._pump()   # the shown list's round goes on (it may be another list's turn now)

    def _round_finished(self, key: tuple) -> None:
        st = self.states[key]
        st.loaded = True
        st.round_total = st.round_done = 0
        batch = st.merge.take_batch()
        st.error = self._error_text(st)
        current = key == self._key()
        if current and self._index_searching():   # the list shows the index's matches: just add the new games
            st.games += batch
            self._apply_index_search()
            self._show_list()
            self._update_footer()
            return
        if current and self._searching():
            # a search stops exactly at its cap; the rest waits for "Search further" / the search's end
            room = max(0, self.search_limit - len(st.games))
            st.held += batch[room:]
            batch = batch[:room]
        first = not st.games
        st.games += batch
        if not current:
            return
        if first:
            self.model.set_games(st.games)
        else:
            self.model.append_games(batch)
            self.model.refresh_library_marks()   # repaints: shown games may have gained an engine chip
        if self._blocked(st) and not st.games:
            set_empty_text(self.error, self._error_text(st))
            self.stack.setCurrentWidget(self.error)
        else:
            self._show_list()
        self._update_footer()
        self._maybe_load_more()

    def _finished_key(self) -> tuple:
        job = self.sender()
        key = getattr(job, "key", None) or next(iter(self.jobs), ())
        self.jobs.pop(key, None)
        return key

    def _owned_loaded(self, games: list) -> None:
        key = self._finished_key()
        st = self.states.setdefault(key, ListState())
        st.loaded, st.exhausted, st.error = True, True, ""
        known = {g.url for g in st.games}
        st.games += [g for g in games if g.url not in known]
        if key == self._key():
            self.model.set_games(st.games)
            self._show_list()
        self._update_footer()

    def _owned_failed(self, message: str, details: str) -> None:
        key = self._finished_key()
        st = self.states.setdefault(key, ListState())
        st.error = message
        if "sign in again" in message:
            self.ctx.itch_signed_out()
        if key == self._key() and not st.games:
            set_empty_text(self.error, message)
            self.stack.setCurrentWidget(self.error)
        self._update_footer()

    # --- download sizes on the cards ----------------------------------------------
    def _size_wanted(self, key: str) -> bool:
        """Is a card with this size key on screen now? (Cards scrolled away skip their lookup.)"""
        if not self.isVisible():
            return False
        for view in (self.view, getattr(self, "api_view", None)):
            if view is None or not view.isVisible():
                continue
            vp = view.viewport().rect()
            model = view.model()
            for row in range(model.rowCount()):
                idx = model.index(row, 0)
                g = idx.data(ROLE_GAME)
                if g is not None and SizeLoader.key_for(g) == key and view.visualRect(idx).intersects(vp):
                    return True
        return False

    # --- infinite scroll + background prefetch ---------------------------------
    def _scrolled(self, *_: object) -> None:
        sb = self.view.verticalScrollBar()
        if sb.maximum() > 0 and sb.maximum() - sb.value() <= self.SCROLL_MARGIN:
            self._maybe_load_more(from_scroll=True)

    def _maybe_load_more(self, from_scroll: bool = False) -> None:
        """Start the next round when the user scrolls near the bottom of the list, or (in the background, with
        a small pause) while the list is short or doesn't fill the view. A search fetches only up to its cap,
        whether it found nothing, a few games or many."""
        if (self.view_key == OWNED_KEY or not self.engine_keys or not self.started or not self.isVisible()
                or self._index_searching()):   # the index already gave every match
            return
        key = self._key()
        st = self.states.get(key)
        if st is None or not st.loaded or st.queue or not self._more_possible(st):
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
        if key is None or key != self._key() or not self.isVisible():
            return
        st = self.states.get(key)
        if st is None or st.queue or not self._more_possible(st):
            return
        if self._searching() and not self._can_search_more(st):
            return
        self.load_more()

    def _update_footer(self, *_: object) -> None:
        if self.view_key == ENGINES_VIEW and not self.engine_keys:
            self.status.setText("")
            self.retry_btn.setVisible(False)
            self.more_indicator.setVisible(False)
            self._update_search_status(0, 0, False)
            self._refresh_api_group()
            return
        st = self._state()
        n = len(st.games)
        shown = self.proxy.rowCount()
        loading = self._loading()
        err = self._error_text(st)
        if self._listing():
            self.status.setText(self._listed_status(st, shown))
        elif self._index_searching():
            self.status.setText(f"{plural(shown, 'game')} match" + ("es" if shown == 1 else ""))
        elif n == 0:
            self.status.setText("")
        elif err and self._blocked(st):
            self.status.setText(f"Couldn't load more: {err}")
        elif shown != n:
            self.status.setText(f"{shown} of {plural(n, 'game')} match" + ("es" if shown == 1 else ""))
        elif not self._more_possible(st) and not st.held:
            self.status.setText(f"All {plural(n, 'game')}")
        else:
            self.status.setText(f"{plural(n, 'game')} so far…")
        if n and err and not self._blocked(st) and shown == n:
            self.status.setText(self.status.text() + f" · {err}")
        self.retry_btn.setVisible(n > 0 and bool(err) and not loading)
        self._update_index_note()
        self.more_indicator.setVisible(n > 0 and loading)
        self._update_search_status(shown, n, loading)
        if self.stack.currentWidget() in (self.view, self.nothing, self.searching, self.no_results) and (
                n or self._index_searching()):
            self._show_list()
        self._refresh_api_group()

    def _engines_text(self) -> str:
        if len(self.engine_keys) == len(itch.SOURCES):
            return "all engines"
        if len(self.engine_keys) <= 2:
            return " + ".join(itch.SOURCES_BY_KEY[k].chip for k in self.engine_keys)
        return f"{len(self.engine_keys)} engines"

    def _where_text(self) -> str:
        """'all engines · Newest · Free · horror': the lists and the filters a search runs in."""
        if self.view_key == OWNED_KEY:
            return "your itch.io games"
        if self._listing():
            return self._listed_words()
        bits = [self._engines_text()]
        f = self._filters()
        for value, options in ((f.sort, itch.ORDERS), (f.price, itch.PRICES), (f.genre, itch.GENRES)):
            if value:
                bits.append(dict(options).get(value, value))
        bits += [t.replace("-", " ") for t in f.tags]
        if f.windows_only:
            bits.append("Windows downloads")
        return " · ".join(bits)

    def _update_search_status(self, shown: int, n: int, loading: bool) -> None:
        q = self.search.text().strip()
        self.search_status.setVisible(bool(q))
        if not q:
            return
        if self.view_key == ENGINES_VIEW and not self.engine_keys:
            self.search_further_btn.setVisible(False)
            self.search_status_label.setText(f"Pick at least one engine to search for “{q}”")
            return
        if self._index_searching():
            self.search_further_btn.setVisible(False)
            where = self._where_text()
            if not shown:
                text = f"No results for “{q}” in {where}"
            elif self._index_search_total > self.INDEX_SEARCH_MAX:
                text = (f"Showing the first {self.INDEX_SEARCH_MAX:,} of {self._index_search_total:,} results for "
                        f"“{q}” in {where}. Add a word to narrow it down")
            else:
                text = f"Showing {shown} result{'s' if shown != 1 else ''} for “{q}” in {where}"
            self.search_status_label.setText(text)
            return
        st = self._state()
        capped = self._search_capped(st) and not loading
        self.search_further_btn.setVisible(capped)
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
        self._more_timer.stop()   # the next round (if any) is decided afresh below
        if self._index_searching():
            self._apply_index_search()
        elif self._index_search_q:   # leaving an index search: back to the list as loaded
            self._index_search_q = ""
            if not (self.view_key == ENGINES_VIEW and not self.engine_keys):
                self.model.set_games(self._state().games)
        if not text.strip() and not (self.view_key == ENGINES_VIEW and not self.engine_keys):
            self.search_limit = self.SEARCH_UP_TO
            self.model.append_games(self._release_held(self._state()))
        self.proxy.set_text(text)
        self._update_footer()
        if self.stack.currentWidget() in (self.view, self.nothing, self.searching, self.no_results):
            self._show_list()
        self._scrolled()
        self._maybe_load_more()
        self._schedule_api_search()

    def _lists_hooks(self, view: QListView, model: "GamesModel") -> None:
        """Right-click: Like + Add to list; drag a card onto a game list."""
        view.setDragEnabled(True)   # after setMovement(Static), which turns dragging off
        view.setDragDropMode(QListView.DragDropMode.DragOnly)
        view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

        def menu_at(pos) -> None:
            index = view.indexAt(pos)
            g = index.data(ROLE_GAME) if index.isValid() else None
            if g is None:
                return
            menu = QMenu(view)
            menu.addAction(icons.icon("external", 16), "Open on itch.io").triggered.connect(lambda: open_url(g.url))
            menu.addSeparator()
            add_list_actions(menu, self.ctx, [model.ref_for(g)], self)
            menu.exec(view.viewport().mapToGlobal(pos))
        view.customContextMenuRequested.connect(menu_at)

    def show_itch_game(self, url: str, title: str = "", cover_url: str = "", game_id: int = 0) -> None:
        """Show one itch.io game in the details panel (a game list's "Get"): the card in the grid when it's
        there, else the game by its page."""
        key = (url or "").rstrip("/").lower()
        for i, g in enumerate(self.model.games):
            if (g.url or "").rstrip("/").lower() == key:
                idx = self.proxy.mapFromSource(self.model.index(i))
                if idx.isValid():
                    self.view.setCurrentIndex(idx)
                    self.view.scrollTo(idx)
                    return
                self._show_details(g, self.model)
                return
        self._unpick(self.view)
        self._unpick(self.api_view)
        self._show_details(from_ref(GameRef(itch_url=url, title=title or url, cover_url=cover_url,
                                            itch_game_id=game_id)), self.model)
        if cover_url:
            self.model._ensure_cover(cover_url)

    def search_itch(self, query: str) -> None:
        """Search this page for ``query`` (used by the Library's “Search on itch.io” button)."""
        self.search.setText(query)
        self.search.setFocus()

    @staticmethod
    def _unpick(view: QListView) -> None:
        """Drop the list's highlighted card (and its current index, so clicking that card again picks it)
        without the change blanking the details panel."""
        sm = view.selectionModel()
        sm.blockSignals(True)
        sm.clear()
        sm.blockSignals(False)
        view.viewport().update()

    def _current_changed(self, current: QModelIndex, _prev: QModelIndex) -> None:
        if current.isValid():
            self._unpick(self.api_view)
        self._show_details(current.data(ROLE_GAME) if current.isValid() else None, self.model)

    def _api_current_changed(self, current: QModelIndex, _prev: QModelIndex) -> None:
        if current.isValid():
            self._unpick(self.view)
            self._show_details(current.data(ROLE_GAME), self.api_model)

    def _show_details(self, game: Optional[ItchGame], model: GamesModel) -> None:
        if self.details.job is None:
            self.details.model = model
        self.details.show_game(game)

    # --- PSPURP's game index ------------------------------------------------------
    def _sync_index(self) -> None:
        """Load the local index (quick), then ask the server for news (at most every half hour), in the background."""
        if self._index_job is not None:
            return
        job = Job(self.index.sync if self.index.loaded else self.index.load, *(
            (self.ctx.index_http,) if self.index.loaded else ()), with_progress=False)
        job.finished_ok.connect(self._index_synced)
        job.failed.connect(guarded(self, lambda *_: self._index_synced(None)))
        self._index_job = job
        job.start()
        self._update_index_note()

    def _index_loading(self, src: itch.FeedSource, filters: itch.FeedFilters) -> bool:
        """The local index is still being read and could serve this list: its round waits (no itch request)."""
        return (self._index_job is not None and not self.index.loaded and self.index.serves(src.key)
                and filters.sort in game_index.INDEX_ORDERS and self.index.can_filter(filters))

    def _index_synced(self, res) -> None:
        """The local read (``res`` = bool) or a server sync (``SyncResult``; None = it failed) ended."""
        self._index_job = None
        synced = isinstance(res, game_index.SyncResult)
        if not synced and res is not None:
            QTimer.singleShot(0, self._sync_index)   # the local files were read: now ask the server
        self._update_index_note()
        if synced and self.index.ready:
            QTimer.singleShot(0, self._catch_up_index)
        if not self.index.ready or (synced and not res.changed) or res is None:
            self._pump()   # a round that waited for the local read goes on (from itch.io)
            return
        self._index_lists_changed()

    def _catch_up_index(self) -> None:
        """Games newer than the index: itch's newest feed of the selected engines (at most hourly each)."""
        if self._index_job is not None or not self.isVisible():
            return
        engines = {self.index.engine_of(k) for k in self.engine_keys if self.index.serves(k)} - {""}
        job = Job(self.index.catch_up, self.ctx.itch_http, sorted(engines), with_progress=False)
        job.finished_ok.connect(self._index_caught_up)
        job.failed.connect(guarded(self, lambda *_: self._index_caught_up(0)))
        self._index_job = job
        job.start()

    def _index_caught_up(self, added) -> None:
        self._index_job = None
        self._update_index_note()
        if added:
            self._index_lists_changed()

    def _index_lists_changed(self) -> None:
        """Lists the index can serve start over from it (a request still on its way lands nowhere)."""
        for key in [k for k in self.states if k[0] == ENGINES_VIEW and
                    (k[1].tags or any(self.index.can_serve(e, k[1]) for e in k[2]))]:
            del self.states[key]
        if self._listing():
            self._refresh_listed()
            return
        if self.started and self.view_key == ENGINES_VIEW and (
                self._index_searching() or self._filters().tags
                or any(self.index.can_serve(e, self._filters()) for e in self.engine_keys)):
            self._activate()

    def _tags_note(self) -> str:
        """Why a tag filter may miss games: tags not read yet, or engines the index doesn't have yet."""
        missing = [itch.SOURCES_BY_KEY[k].chip for k in self.engine_keys
                   if k in itch.SOURCES_BY_KEY and not self.index.has_data(k)]
        bits = []
        n = self.index.untagged([k for k in self.engine_keys if self.index.has_data(k)])
        if n:
            bits.append(f"Tags still loading for {n:,} game{'s' if n != 1 else ''}")
        if missing:
            bits.append("Tags work once the index has " + ", ".join(missing))
        return "".join(" · " + b for b in bits)

    def _update_index_note(self) -> None:
        if self._index_job is not None and not self.index.ready:
            text = "Index: loading…"
        else:
            text = self.index.summary(self.engine_keys)
            if self._filters().tags and self.view_key == ENGINES_VIEW:
                text += self._tags_note()
        self.index_note.setText(text)
        self.index_note.setVisible(self.view_key == ENGINES_VIEW)
        self.more_tags.setVisible(self.index.ready and any(self.index.serves(k) for k in self.engine_keys))

    def _index_searching(self) -> bool:
        """The search runs in the index (every game of the selected engines at once), not "load more and look"."""
        return (self._searching() and self.view_key == ENGINES_VIEW and bool(self.engine_keys)
                and self.index.ready and self.index.can_filter(self._filters())
                and any(self.index.serves(k) for k in self.engine_keys))

    def _apply_index_search(self) -> None:
        """The list = the index's matches (title matches first), then loaded games of lists the index lacks."""
        q = self.search.text().strip()
        st = self._state()
        f = self._filters()
        found = self.index.query([k for k in self.engine_keys if self.index.serves(k)],
                                 itch.FeedFilters(windows_only=f.windows_only, price=f.price, genre=f.genre,
                                                  tags=f.tags), q)
        self._index_search_total = len(found)
        found = found[:self.INDEX_SEARCH_MAX]
        seen = {g.url.rstrip("/").lower() for g in found}
        rest = [g for g in st.games + st.held if (g.url or "").rstrip("/").lower() not in seen]
        self._index_search_q = q
        self.model.set_games(found + rest)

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
        known = {}
        for r in self.ctx.library.games():   # games already played here: their engine is known even if itch's isn't
            if getattr(r, "itch_url", ""):
                known[r.itch_url.rstrip("/").lower()] = r.kind
            if getattr(r, "itch_game_id", 0):
                known[f"id:{r.itch_game_id}"] = r.kind
        from pspurp.core import compat_cache
        job = Job(itch.search_runnable, client, q, http=self.http, known=known, verdicts=compat_cache.lookup)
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
        self.states.pop((OWNED_KEY, None, ()), None)
        if self.view_key == OWNED_KEY:
            self.show_view(OWNED_KEY)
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
        self._sync_index()
        if not self.started:
            self.started = True
            self._activate()
        else:   # back on this tab: carry on where the round / the search / the list left off
            self._pump()
            self._maybe_load_more()
            self._schedule_api_search()
        self.verify_sign_in()

    def hideEvent(self, e) -> None:  # noqa: N802
        """Another tab (or the app closing): nothing more is fetched for the list or the search."""
        self._cancel_paging()
        super().hideEvent(e)
