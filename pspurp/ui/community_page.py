"""Community page — tabs Lists (shared game lists: join, browse most liked / new / trending, view, like, add to my
lists) | Chat (chat_view.py, global live chat) | Forum (forum_view.py) —
Support page (FAQ, send a report, roadmap with ♥, support the project) and the Share dialog of the Game lists page.

Everything that talks to the server (core/community.py) runs on a worker thread; failures turn into a friendly
line on the page, never a blocked window."""
from __future__ import annotations
from ..core.dates import mon

from datetime import datetime
from typing import Callable, Optional

import shiboken6
from PySide6.QtCore import QEvent, QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QPlainTextEdit, QPushButton, QStackedWidget,
                               QVBoxLayout, QWidget)

from pspurp.core import community, itch, plural
from pspurp.core.community import CommunityError, ReportBundle, RoadmapItem, SharedList
from pspurp.core.lists import GameList, ListError, copied_description
from pspurp.core.version import GITHUB_URL

from . import icons, theme
from .community_lists import GameTile, ListTile, Mosaic, itch_author, library_record
from .context import AppContext
from .jobs import guarded, run_job
from .widgets import (Card, Chip, ToolIconButton, VScrollArea, button, confirm, muted_label, primary_button,
                      name_list, section_label, show_error, subtitle_label, title_label)
from .widgets import ask_text, dialog_layout, run_modal

VIEW_KEY = "community_lists_view"   # Settings.extra: "grid" (default) or "list", for the lists and inside a list

MOSAIC = QSize(128, 72)
MODDING_URL = f"{GITHUB_URL}/blob/main/docs/MODDING.md"


def _api(ctx: AppContext) -> community.CommunityClient:
    if getattr(ctx, "community", None) is None:
        ctx.community = community.CommunityClient(community.load_token())
    return ctx.community


def _bg(owner: QWidget, fn: Callable, on_done: Callable, on_fail: Callable[[str], None]) -> None:
    """Run ``fn()`` off the UI thread; ``on_fail`` gets a plain message. The job is not parented to ``owner``
    (a closed dialog must not destroy a running thread); its results are dropped once ``owner`` is gone."""
    run_job(fn, with_progress=False, on_done=guarded(owner, on_done),
            on_fail=guarded(owner, lambda msg, _details: on_fail(msg)))


def _ensure_me(ctx: AppContext) -> community.Me:
    """Worker side: who we are on the community server (signs in with the itch token if needed)."""
    me = _api(ctx).me(itch_token=ctx.itch_token)
    ctx.community_me = me
    return me


def _counter(n: int) -> str:
    return f"♥ {n}"


class NoticeBar(QWidget):
    """One friendly line (offline, error, done) with an optional Try again button."""

    def __init__(self) -> None:
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.chip = Chip("", "info")
        lay.addWidget(self.chip, 0, Qt.AlignmentFlag.AlignTop)
        self.text = muted_label("")
        lay.addWidget(self.text, 1)
        self.retry = button("Try again", "sync")
        lay.addWidget(self.retry, 0, Qt.AlignmentFlag.AlignTop)
        self.step = button("", "user")      # show_membership: does the missing step (sign in / join) right here
        self.step.clicked.connect(self._do_step)
        self.step.hide()
        lay.addWidget(self.step, 0, Qt.AlignmentFlag.AlignTop)
        self._member: tuple = ()
        self.hide()

    def show_membership(self, ctx, what: str, join: bool = True) -> None:
        """"Sign in to itch.io and join the community to <what>." with a button doing the missing step."""
        from .membership import membership_text, membership_step, step_label
        text = membership_text(ctx, what, join)
        if not text:
            return
        self.show_msg(text, "info")
        label = step_label(membership_step(ctx, join))
        self._member = (ctx, join)
        self.step.setText(label)
        self.step.setVisible(bool(label))

    def _do_step(self) -> None:
        if not self._member:
            return
        from .membership import JOIN, SIGN_IN, do_step, membership_step
        ctx, join = self._member
        step = membership_step(ctx, join)
        self.step.hide()
        if step == JOIN:
            self.text.setText("Joining…")
        elif step == SIGN_IN:
            self.text.setText("Finish the sign-in in your browser, then try again.")
        do_step(ctx, self, join, on_joined=self.hide, on_fail=lambda m: self.show_msg(m, "warn"))

    def show_msg(self, text: str, kind: str = "warn", retry: bool = False) -> None:
        # "warn" is every failure (a server answer like a rate limit as much as no internet): OFFLINE only when it is
        if kind in ("warn", "danger") and text in (community.OFFLINE_MSG, itch.OFFLINE_MSG):
            chip = "OFFLINE"
        else:
            chip = {"warn": "PROBLEM", "danger": "PROBLEM", "ok": "DONE", "info": "NOTE"}.get(kind, "NOTE")
        self.chip.set(chip, kind)
        self.text.setText(text)
        self.retry.setVisible(retry)
        self.step.hide()
        self._member = ()
        self.show()


class HeartButton(QPushButton):
    """♥ count toggle (lists and roadmap items). ``key`` is the id of the list / roadmap item it stands for: a
    like's answer goes to the hearts that show that id when it arrives (a refresh may have rebuilt the rows,
    deleting the clicked button)."""

    def __init__(self, count: int = 0, on: bool = False, key: object = None) -> None:
        super().__init__()
        self.key = key
        self.setObjectName("LikeButton")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setIconSize(QSize(16, 16))
        self.setMinimumWidth(64)
        self.set_state(count, on)

    def set_state(self, count: int, on: bool) -> None:
        self.count = count
        self.blockSignals(True)
        self.setChecked(on)
        self.blockSignals(False)
        self.setText(str(count))
        self.setIcon(icons.icon("heart-fill" if on else "heart", 16, theme.tokens().accent if on else None))
        self.setToolTip("You like this. Click to take your ♥ back." if on else "Like this")


def _hearts(owner: QWidget, key: object) -> list[HeartButton]:
    """The live hearts under ``owner`` showing ``key`` (none without a key)."""
    if key is None or key == "" or not shiboken6.isValid(owner):
        return []
    return [h for h in owner.findChildren(HeartButton) if h.key == key and shiboken6.isValid(h)]


# ---------------------------------------------------------------- Community page
class ListRow(Card):
    """One shared list in the browse view."""

    def __init__(self, page: "CommunityPage", sl: SharedList) -> None:
        super().__init__(margin=10, spacing=0)
        self.sl = sl
        row = QHBoxLayout()
        row.setSpacing(14)
        self.mosaic = Mosaic(page, MOSAIC)
        self.mosaic.set_refs(sl.first_games)
        row.addWidget(self.mosaic)
        col = QVBoxLayout()
        col.setSpacing(3)
        name = section_label(sl.name)
        name.setWordWrap(True)
        col.addWidget(name)
        col.addWidget(muted_label(f"by {sl.owner_name} · {sl.game_count} game" + ("" if sl.game_count == 1 else "s")))
        if sl.description:
            d = sl.description if len(sl.description) < 140 else sl.description[:137] + "…"
            col.addWidget(subtitle_label(d))
        col.addStretch(1)
        row.addLayout(col, 1)
        self.page = page
        self.heart = HeartButton(sl.like_count, sl.liked_by_me, sl.id)
        self.heart.toggled.connect(self._liked)       # bound methods: no lambda keeps the row alive (Qt lifetime)
        row.addWidget(self.heart, 0, Qt.AlignmentFlag.AlignVCenter)
        view = button("View", "list")
        view.clicked.connect(self._view)
        row.addWidget(view, 0, Qt.AlignmentFlag.AlignVCenter)
        self.body.addLayout(row)

    def _liked(self, on: bool) -> None:
        self.page.like(self.sl, on, self.heart)

    def _view(self) -> None:
        self.page.open_list(self.sl.id)


class _GameRow(QWidget):
    """One game of a shared list in the list view: picture, title, where it is, Open / Get, itch.io."""

    def __init__(self, page: "CommunityPage", ref, rec) -> None:
        super().__init__()
        self.page, self.ref = page, ref
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        m = Mosaic(page, QSize(72, 40))
        m.set_refs([ref])
        row.addWidget(m)
        col = QVBoxLayout()
        col.setSpacing(1)
        title = QLabel(ref.title or ref.itch_url)
        title.setStyleSheet("font-weight: 600;")
        col.addWidget(title)
        author = itch_author(ref.itch_url)
        col.addWidget(muted_label("In your library" if rec is not None else
                                  "On itch.io" + (f" · by {author}" if author else "")))
        row.addLayout(col, 1)
        if rec is not None:
            b = button("Open")
            b.setToolTip("Open this game's details")
        else:
            b = primary_button("Get", "download")
            b.setToolTip("Show this game in Discover, where you can download it")
        b.clicked.connect(lambda: page.open_ref(ref))
        row.addWidget(b)
        if ref.itch_url:
            it = button("", "external", kind="Flat")
            it.setToolTip("Open on itch.io")
            it.setFixedWidth(34)
            it.clicked.connect(lambda: page.open_on_itch(ref))
            row.addWidget(it)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.page.open_ref(self.ref)

    def contextMenuEvent(self, e) -> None:  # noqa: N802
        self.page.game_menu(self.ref, e.globalPos())


class _PageCoverTask(QRunnable):
    """Worker side: the cover URL of an itch page (data.json, remembered on this PC)."""

    def __init__(self, src: "_PageCovers", url: str) -> None:
        super().__init__()
        self.src, self.url = src, url
        self.setAutoDelete(True)

    def run(self) -> None:
        cover = itch.page_cover_url(self.url, self.src.http)
        try:
            self.src.found.emit(self.url, cover)
        except RuntimeError:   # the page closed meanwhile (the answer is remembered anyway)
            pass


class _PageCovers(QObject):
    """Looks up covers of games shared without one, a few at a time; ``found(itch_url, cover_url)``."""

    found = Signal(str, str)

    def __init__(self, http, parent: QObject) -> None:
        super().__init__(parent)
        self.http = http
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(3)
        self.pending: set[str] = set()
        self.asked: set[str] = set()   # asked once this session (an unreachable page isn't asked on every repaint)
        self.found.connect(lambda url, _c: self.pending.discard(url))

    def request(self, url: str) -> None:
        if url and url not in self.asked:
            self.asked.add(url)
            self.pending.add(url)
            self.pool.start(_PageCoverTask(self, url))


def _clear(layout) -> None:
    while layout.count():
        it = layout.takeAt(0)
        if it.widget():
            it.widget().deleteLater()


class CommunityPage(QWidget):
    """Lists | Chat | Forum. Reading needs nothing; joining (your itch username becomes visible) is needed to like,
    chat and post."""

    get_requested = Signal(object)          # GameRef: show it in Discover
    open_game = Signal(str)                 # library id
    discover_requested = Signal()           # "Sign in to itch.io" lives on the Discover page
    list_copied = Signal(str)               # "Copy to my lists" made this Game lists list: show it

    TABS = (("liked", "Most liked"), ("new", "New"), ("trending", "Trending"))
    INTRO = "Chat, a forum, and game lists shared by other PSPURP players."
    SECTIONS = (("lists", "Lists", "lists"), ("chat", "Chat", "chat"), ("forum", "Forum", "forum"))

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.sort = "liked"
        self.items: list[SharedList] = []
        self.more = False
        self.current: Optional[SharedList] = None
        self._load_gen = 0     # bumped by every reset browse; older answers are dropped
        self._liking: set[str] = set()   # list ids with a like on its way: rebuilt hearts stay disabled
        self._loaded = False
        self._covers = None
        self._page_covers: Optional[_PageCovers] = None
        self._cover_failed: set[str] = set()   # pictures that didn't download this session (not retried per repaint)
        self._repaint = QTimer(self)
        self._repaint.setSingleShot(True)
        self._repaint.setInterval(120)
        self._repaint.timeout.connect(self._repaint_covers)
        self._busy = 0
        self.grid = (getattr(ctx.settings, "extra", {}) or {}).get(VIEW_KEY, "grid") != "list"
        self.view_buttons: list[tuple[QPushButton, QPushButton]] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(*theme.PAGE_MARGINS)
        lay.setSpacing(theme.PAGE_GAP)
        head = QHBoxLayout()
        col = QVBoxLayout()
        col.setSpacing(theme.TITLE_GAP)
        col.addWidget(title_label("Community"))
        self.who = subtitle_label(self.INTRO)
        col.addWidget(self.who)
        head.addLayout(col, 1)
        self.leave_btn = button("Leave", "logout", kind="Flat")
        self.leave_btn.setToolTip("Leave the community: your shared lists are unpublished and your name is hidden")
        self.leave_btn.clicked.connect(self.leave)
        self.leave_btn.hide()
        head.addWidget(self.leave_btn, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)

        # opt-in card
        self.join_card = Card(margin=14, spacing=8)
        jt = QHBoxLayout()
        ic = QLabel()
        ic.setPixmap(icons.pixmap("users", 28, theme.tokens().accent))
        jt.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
        jcol = QVBoxLayout()
        jcol.addWidget(section_label("Join the community"))
        self.join_text = subtitle_label("")
        jcol.addWidget(self.join_text)
        jt.addLayout(jcol, 1)
        self.join_btn = primary_button("Join the community", "users")
        self.join_btn.clicked.connect(self.join)
        jt.addWidget(self.join_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.join_card.body.addLayout(jt)
        lay.addWidget(self.join_card)

        # sections: Lists | Chat | Forum
        srow = QHBoxLayout()
        srow.setSpacing(6)
        self.section_group = QButtonGroup(self)
        self.section_buttons: dict[str, QPushButton] = {}
        for key, text, icon_name in self.SECTIONS:
            b = button(text, icon_name)
            b.setCheckable(True)
            b.setObjectName("Segment")
            self.section_group.addButton(b)
            self.section_buttons[key] = b
            b.clicked.connect(lambda _c=False, k=key: self.set_section(k))
            srow.addWidget(b)
        self.section_buttons["lists"].setChecked(True)
        srow.addStretch(1)
        lay.addLayout(srow)

        self.notice = NoticeBar()
        self.notice.retry.clicked.connect(self.reload)
        lay.addWidget(self.notice)

        self.sections = QStackedWidget()
        lay.addWidget(self.sections, 1)
        self.section = "lists"
        self.stack = QStackedWidget()
        self.sections.addWidget(self.stack)

        # browse view
        browse = QWidget()
        bl = QVBoxLayout(browse)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(10)
        tabs = QHBoxLayout()
        tabs.setSpacing(6)
        self.tab_group = QButtonGroup(self)
        self.tab_buttons: dict[str, QPushButton] = {}
        for key, text in self.TABS:
            b = button(text)
            b.setCheckable(True)
            b.setObjectName("Segment")
            self.tab_group.addButton(b)
            self.tab_buttons[key] = b
            b.clicked.connect(lambda _c=False, k=key: self.set_sort(k))
            tabs.addWidget(b)
        self.tab_buttons["liked"].setChecked(True)
        tabs.addStretch(1)
        self.status = muted_label("")
        tabs.addWidget(self.status)
        self._add_view_toggle(tabs)
        bl.addLayout(tabs)
        from .discover_page import FlowLayout
        browse_host = QWidget()
        bh = QVBoxLayout(browse_host)
        bh.setContentsMargins(0, 0, 4, 0)
        bh.setSpacing(10)
        self.rows_host = QWidget()
        self.rows = QVBoxLayout(self.rows_host)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(8)
        bh.addWidget(self.rows_host)
        self.tiles_host = QWidget()
        self.tiles = FlowLayout(self.tiles_host, 10, 10)
        bh.addWidget(self.tiles_host)
        self.browse_empty = subtitle_label("No shared lists yet. Be the first: open Game lists and press Share.")
        self.browse_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bh.addWidget(self.browse_empty)
        self.more_btn = button("Show more")
        self.more_btn.clicked.connect(lambda: self._load(reset=False))
        bh.addWidget(self.more_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        bh.addStretch(1)
        self.browse_empty.hide()
        self.more_btn.hide()
        bl.addWidget(VScrollArea(browse_host), 1)
        self.stack.addWidget(browse)

        # list view
        detail = QWidget()
        dl = QVBoxLayout(detail)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(10)
        top = QHBoxLayout()
        back = button("All lists", "back", kind="Flat")
        back.clicked.connect(lambda: self.stack.setCurrentIndex(0))
        top.addWidget(back)
        top.addStretch(1)
        self._add_view_toggle(top)
        dl.addLayout(top)
        info = QHBoxLayout()
        info.setSpacing(16)
        self.d_mosaic = Mosaic(self, QSize(192, 108))
        info.addWidget(self.d_mosaic, 0, Qt.AlignmentFlag.AlignTop)
        icol = QVBoxLayout()
        icol.setSpacing(4)
        self.d_name = section_label("")
        self.d_name.setWordWrap(True)
        icol.addWidget(self.d_name)
        self.d_meta = muted_label("")
        icol.addWidget(self.d_meta)
        self.d_desc = subtitle_label("")
        icol.addWidget(self.d_desc)
        db = QHBoxLayout()
        db.setSpacing(8)
        self.d_heart = HeartButton()
        self.d_heart.toggled.connect(self._detail_liked)
        db.addWidget(self.d_heart)
        self.add_all_btn = primary_button("Copy to my lists", "plus")
        self.add_all_btn.setToolTip("Make your own list with these games, then open it in Game lists")
        self.add_all_btn.clicked.connect(self.add_all)
        db.addWidget(self.add_all_btn)
        self.remove_btn = button("Remove (admin)", "trash", kind="Danger")
        self.remove_btn.clicked.connect(self.admin_remove)
        db.addWidget(self.remove_btn)
        db.addStretch(1)
        icol.addLayout(db)
        icol.addStretch(1)
        info.addLayout(icol, 1)
        dl.addLayout(info)
        games_box = QWidget()
        gb = QVBoxLayout(games_box)
        gb.setContentsMargins(0, 0, 4, 0)
        gb.setSpacing(0)
        self.games_host = QWidget()
        self.games = QVBoxLayout(self.games_host)
        self.games.setContentsMargins(0, 0, 0, 0)
        self.games.setSpacing(6)
        gb.addWidget(self.games_host)
        self.game_tiles_host = QWidget()
        self.game_tiles = FlowLayout(self.game_tiles_host, 10, 10)
        gb.addWidget(self.game_tiles_host)
        gb.addStretch(1)
        dl.addWidget(VScrollArea(games_box), 1)
        self.stack.addWidget(detail)

        from .chat_view import ChatView
        from .forum_view import ForumView
        self.chat = ChatView(ctx, self)
        self.sections.addWidget(self.chat)
        self.forum = ForumView(ctx, self)
        self.sections.addWidget(self.forum)

        ctx.itch_changed.connect(self._itch_changed)
        ctx.community_changed.connect(self._membership_changed)   # joined / left here or from another page
        self._show_me()

    def api(self) -> community.CommunityClient:
        return _api(self.ctx)

    def set_section(self, key: str) -> None:
        self.section = key
        self.section_buttons[key].setChecked(True)
        self.notice.hide()
        self.sections.setCurrentIndex([k for k, _t, _i in self.SECTIONS].index(key))
        if key == "chat":
            self.chat.activate()
        elif key == "forum":
            self.forum.activate()

    # --- covers -------------------------------------------------------------
    def cover_path(self, url: str):
        p = itch.cover_path(url)
        if p.is_file():
            return p
        if url in self._cover_failed:
            return None
        if self._covers is None:
            from .discover_page import CoverLoader
            self._covers = CoverLoader(self.ctx.itch_http, self)
            self._covers.loaded.connect(
                lambda u, path: self._repaint.start() if path else self._cover_failed.add(u))
        self._covers.request(url)
        return None

    def ref_cover(self, ref):
        """A shared-list game's picture if it's here already (itch cover, else the library icon); otherwise the
        itch cover is looked up / downloaded and the tiles repaint when it lands. None = placeholder for now."""
        url = ref.cover_url
        if not url and ref.itch_url:
            url = itch.known_page_cover(ref.itch_url)
            if url is None:
                if self._page_covers is None:
                    self._page_covers = _PageCovers(self.ctx.itch_http, self)
                    self._page_covers.found.connect(lambda _u, c: c and self.cover_path(c) and self._repaint.start())
                self._page_covers.request(ref.itch_url)
                url = ""
        if url:
            p = self.cover_path(url)
            if p:
                return p
        rec = library_record(self.ctx, ref, self._by_url())
        if rec is not None:
            p = self.ctx.library.icon0_path(rec.id)
            if p.is_file():
                return p
        return None

    def _by_url(self) -> dict:
        from pspurp.core.lists import norm_url
        return {norm_url(r.itch_url): r for r in self.ctx.library.games() if getattr(r, "itch_url", "")}

    def _repaint_covers(self) -> None:
        for m in self.findChildren(Mosaic):
            m.redraw()
        for tl in self.findChildren(ListTile) + self.findChildren(GameTile):
            tl.update()

    # --- grid / list --------------------------------------------------------------
    def _add_view_toggle(self, row: QHBoxLayout) -> None:
        g = ToolIconButton("grid", "Show as grid", checkable=True)
        li = ToolIconButton("list", "Show as list", checkable=True)
        g.clicked.connect(lambda: self.set_grid(True))
        li.clicked.connect(lambda: self.set_grid(False))
        row.addWidget(g)
        row.addWidget(li)
        self.view_buttons.append((g, li))
        g.setChecked(self.grid)
        li.setChecked(not self.grid)

    def set_grid(self, grid: bool) -> None:
        """Grid (covers) or list; remembered (Settings) for the lists and for the games inside a list."""
        for g, li in self.view_buttons:
            g.setChecked(grid)
            li.setChecked(not grid)
        if grid == self.grid:
            return
        self.grid = grid
        try:
            self.ctx.settings.extra[VIEW_KEY] = "grid" if grid else "list"
            self.ctx.settings.save()
        except OSError:
            pass
        self._fill()
        if self.current is not None and self.stack.currentIndex() == 1:
            self._fill_games(self.current)

    # --- state ----------------------------------------------------------------
    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        if not self._loaded:
            self._loaded = True
            self.reload()

    def _itch_changed(self) -> None:
        self.ctx.community_me = None
        if not self.ctx.itch_token:
            _api(self.ctx).sign_out()
        self._show_me()
        self.chat.identity_changed()
        if self._loaded:
            self.reload()

    def _show_me(self) -> None:
        me = getattr(self.ctx, "community_me", None)
        joined = bool(me and me.joined)
        self._joined_shown = joined
        self.join_card.setVisible(not joined)
        self.leave_btn.setVisible(joined)
        if joined:
            self.who.setText(f"You're in as {me.username}. Chat, post in the forum, like lists you enjoy, and share "
                             "your own from Game lists.")
        else:
            self.who.setText(self.INTRO)
        from .membership import SIGNING_IN, membership_step
        self.join_btn.setEnabled(not getattr(self.ctx, "community_joining", False))
        if membership_step(self.ctx) == SIGNING_IN:
            self.join_text.setText("Finish the sign-in in your browser…")
            self.join_btn.setText("Sign in to itch.io")
            self.join_btn.setEnabled(False)
        elif not self.ctx.itch_token:
            self.join_text.setText("Sign in to itch.io first: the community uses your itch.io account, so nobody "
                                   "needs a new password.")
            self.join_btn.setText("Sign in to itch.io")
        else:
            name = me.username if me else "your itch.io username"
            self.join_text.setText(f"Joining makes {name} visible to other players next to the lists you share. "
                                   "Your itch.io key never leaves this PC except once, to prove who you are. "
                                   "You can leave at any time.")
            self.join_btn.setText("Join the community")

    def reload(self) -> None:
        self.notice.hide()
        if self.section == "chat":
            self.chat.connect_chat()
            return
        if self.section == "forum":
            self.forum.reload()
            return
        if self.ctx.itch_token:
            _bg(self, lambda: _ensure_me(self.ctx),
                lambda _me: (self._show_me(), self.chat.identity_changed(force=False), self._load(reset=True)),
                lambda msg: self._load(reset=True))
        else:
            self._load(reset=True)

    def set_sort(self, key: str) -> None:
        self.sort = key
        self.tab_buttons[key].setChecked(True)
        self.stack.setCurrentIndex(0)
        self._load(reset=True)

    def _load(self, reset: bool) -> None:
        """Only the latest browse counts: a reset (join, leave, reload, another sort) drops every answer still on
        its way, so an older page can't replace newer rows (or rebuild them under a click)."""
        if reset:
            self._load_gen += 1
        gen = self._load_gen
        offset = 0 if reset else len(self.items)
        sort = self.sort
        self.status.setText("Loading…")

        def done(res) -> None:
            if gen == self._load_gen:
                self._loaded_page(sort, reset, res)

        def fail(msg: str) -> None:
            if gen == self._load_gen:
                self._failed(msg)
        _bg(self, lambda: _api(self.ctx).browse(sort, offset), done, fail)

    def _failed(self, msg: str) -> None:
        self.status.setText("")
        self.notice.show_msg(msg, "warn", retry=True)

    def _loaded_page(self, sort: str, reset: bool, res) -> None:
        if sort != self.sort:
            return
        items, more = res
        self.items = (items if reset else self.items + items)
        self.more = more
        self.status.setText("")
        self._fill()

    def _fill(self) -> None:
        _clear(self.rows)
        _clear(self.tiles)
        self.browse_empty.setVisible(not self.items)
        self.more_btn.setVisible(bool(self.items) and self.more)
        self.rows_host.setVisible(not self.grid)
        self.tiles_host.setVisible(self.grid)
        for sl in self.items:
            if self.grid:
                heart = HeartButton(sl.like_count, sl.liked_by_me, sl.id)
                tile = ListTile(self, sl, heart)
                heart.toggled.connect(tile.liked)
                self.tiles.addWidget(tile)
            else:
                row = ListRow(self, sl)
                heart = row.heart
                self.rows.addWidget(row)
            heart.setEnabled(sl.id not in self._liking)
        self.tiles_host.updateGeometry()

    # --- actions --------------------------------------------------------------
    def join(self) -> None:
        """Join (signing in to itch.io first, right here, when needed); the page follows via ctx.community_changed."""
        from .discover_page import start_itch_login
        from .membership import join_community
        if not self.ctx.itch_token:
            start_itch_login(self.ctx, self)
            return
        join_community(self.ctx, self, lambda: self.notice.show_msg(
            "Welcome! You can chat, post in the forum and like lists now, and share yours from Game lists.", "ok"),
            lambda msg: self.notice.show_msg(msg, "warn"))

    def _membership_changed(self) -> None:
        me = getattr(self.ctx, "community_me", None)
        joined = bool(me and me.joined)
        changed = joined != getattr(self, "_joined_shown", None)
        self._show_me()
        if changed:
            self.chat.identity_changed()
            if self.forum._loaded:
                self.forum.reload()
            self._load(reset=True)

    def leave(self) -> None:
        if not confirm(self, "Leave the community?", "Your shared lists will be unpublished and your itch.io "
                       "username won't be shown any more (your forum posts stay, as “Former member”). Your lists "
                       "stay on this PC.", "Leave", destructive=True):
            return

        def done(me) -> None:
            self.ctx.community_me = me
            self.ctx.community_changed.emit()     # this page (and the prompts elsewhere) follow
        _bg(self, lambda: _api(self.ctx).leave(), done, lambda m: self.notice.show_msg(m, "warn"))

    def _detail_liked(self, on: bool) -> None:
        if self.current is not None:
            self.like(self.current, on, self.d_heart)

    def _lists_with(self, list_id: str) -> list[SharedList]:
        """Every copy of that list the page holds now (browse items, the open list)."""
        out = [x for x in self.items if x.id == list_id]
        if self.current is not None and self.current.id == list_id:
            out.append(self.current)
        return out

    def like(self, sl: SharedList, on: bool, btn: HeartButton) -> None:
        me = getattr(self.ctx, "community_me", None)
        if not (me and me.joined):
            btn.set_state(btn.count, not on)
            self.notice.show_membership(self.ctx, "like lists")
            return
        list_id = sl.id

        def targets() -> list[HeartButton]:
            # the clicked button may be gone (rows rebuilt by a refresh): answer whoever shows this list now
            return _hearts(self, list_id) or ([btn] if shiboken6.isValid(btn) else [])
        self._liking.add(list_id)
        for h in targets():
            h.setEnabled(False)

        def done(count: int) -> None:
            self._liking.discard(list_id)
            sl.like_count, sl.liked_by_me = count, on
            for x in self._lists_with(list_id):
                x.like_count, x.liked_by_me = count, on
            for h in targets():
                h.setEnabled(True)
                h.set_state(count, on)
            self.liked_changed(sl, on)

        def fail(msg: str) -> None:
            self._liking.discard(list_id)
            for h in targets():
                h.setEnabled(True)
                h.set_state(h.count, not on)
            self.notice.show_msg(msg, "warn")
        _bg(self, lambda: _api(self.ctx).like_list(list_id, on), done, fail)

    def liked_changed(self, sl: SharedList, on: bool) -> None:
        """Keep the Game lists page's Liked lists in step (the full list with games comes from the server)."""
        from pspurp.core.liked_lists import LikedList
        import time
        if on:
            self.ctx.liked_lists.put(LikedList.from_shared(sl, int(time.time())))
            self.ctx.refresh_liked_lists(force=True)
        else:
            self.ctx.liked_lists.remove(sl.id)
        self.ctx.lists_changed.emit()

    def open_list(self, list_id: str) -> None:
        self.status.setText("Opening…")
        _bg(self, lambda: _api(self.ctx).get_list(list_id), self.show_list, self._failed)

    def show_list(self, sl: SharedList) -> None:
        self.status.setText("")
        self.current = sl
        self.d_mosaic.set_refs(sl.games)
        self.d_name.setText(sl.name)
        self.d_meta.setText(f"by {sl.owner_name} · {len(sl.games)} game" + ("" if len(sl.games) == 1 else "s"))
        self.d_desc.setText(sl.description)
        self.d_desc.setVisible(bool(sl.description))
        self.d_heart.key = sl.id
        self.d_heart.set_state(sl.like_count, sl.liked_by_me)
        self.d_heart.setEnabled(sl.id not in self._liking)
        me = getattr(self.ctx, "community_me", None)
        self.remove_btn.setVisible(bool(me and me.admin))
        self._fill_games(sl)
        self.stack.setCurrentIndex(1)

    def _fill_games(self, sl: SharedList) -> None:
        _clear(self.games)
        _clear(self.game_tiles)
        self.games_host.setVisible(not self.grid)
        self.game_tiles_host.setVisible(self.grid)
        by_url = self._by_url()
        for ref in sl.games:
            rec = library_record(self.ctx, ref, by_url)
            if self.grid:
                tile = GameTile(self, ref, rec is not None)
                tile.clicked.connect(lambda r=ref: self.open_ref(r))
                tile.open_itch.connect(lambda r=ref: self.open_on_itch(r))
                tile.menu_requested.connect(lambda pos, r=ref: self.game_menu(r, pos))
                self.game_tiles.addWidget(tile)
                continue
            w = _GameRow(self, ref, rec)
            self.games.addWidget(w)
        self.game_tiles_host.updateGeometry()

    def open_ref(self, ref) -> None:
        """A shared-list game: its library details when it's in the library, else Discover (Get / Download)."""
        rec = library_record(self.ctx, ref, self._by_url())
        if rec is not None:
            self.open_game.emit(rec.id)
        elif ref.itch_url:
            self.get_requested.emit(ref)

    def open_on_itch(self, ref) -> None:
        from .discover_page import open_url
        open_url(ref.itch_url)

    def game_menu(self, ref, pos) -> None:
        from .lists_ui import add_list_actions
        rec = library_record(self.ctx, ref, self._by_url())
        menu = QMenu(self)
        if rec is not None:
            menu.addAction(icons.icon("library", 16), "Open in library").triggered.connect(
                lambda: self.open_game.emit(rec.id))
        elif ref.itch_url:
            menu.addAction(icons.icon("download", 16), "Get (show in Discover)").triggered.connect(
                lambda: self.get_requested.emit(ref))
        if ref.itch_url:
            menu.addAction(icons.icon("external", 16), "Open on itch.io").triggered.connect(
                lambda: self.open_on_itch(ref))
        menu.addSeparator()
        mine = community.GameRef(itch_game_id=ref.itch_game_id, itch_url=ref.itch_url, title=ref.title,
                                 cover_url=ref.cover_url, library_id=rec.id if rec is not None else "")
        add_list_actions(menu, self.ctx, [mine], self)
        menu.exec(pos)

    def add_all(self) -> None:
        sl = self.current
        if sl is None:
            return
        name = ask_text(self, "Copy to my lists", "Name of your copy:", text=sl.name, ok="Copy")
        if not name:
            return
        try:
            gl = self.ctx.lists.create(name)
            self.ctx.lists.set_description(gl.id, copied_description(sl.description, sl.owner_name))
        except ListError as e:
            show_error(self, str(e))
            return
        n = self.ctx.add_to_list(gl.id, [community.GameRef(**{k: getattr(r, k) for k in ("itch_game_id", "itch_url",
                                                                                      "title", "cover_url")})
                                         for r in sl.games])
        self.notice.show_msg(f"Copied {plural(n, 'game')} to your new list “{gl.name}”.", "ok")
        self.list_copied.emit(gl.id)       # opened in Game lists, as a copy made there is

    def admin_remove(self) -> None:
        sl = self.current
        if sl is None or not confirm(self, "Remove this list?", f"“{sl.name}” by {sl.owner_name} will be removed "
                                     "from the community.", "Remove", destructive=True):
            return
        _bg(self, lambda: _api(self.ctx).admin_delete_list(sl.id),
            lambda _r: (self.stack.setCurrentIndex(0), self._load(reset=True)), lambda m: self.notice.show_msg(m, "warn"))


# ---------------------------------------------------------------- Share dialog (Game lists page)
class ShareDialog(QDialog):
    """Publish / update / unpublish one of the player's lists."""

    def __init__(self, ctx: AppContext, gl: GameList, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.gl = ctx, gl
        ctx.link_lists()        # games linked to itch.io since they went into the list count as shareable
        self.server_id = ""
        self.setWindowTitle("Share list")
        self.setMinimumWidth(440)
        lay = dialog_layout(self, spacing=10)
        lay.addWidget(section_label(f"Share “{gl.name}”"))
        self.n_ok = n_ok = len(community.publishable_games(gl))
        skipped = len(gl.games) - n_ok
        self.text = subtitle_label("Checking…")
        lay.addWidget(self.text)
        # not signed in / not a member yet: the missing step, done right here (membership.py)
        self.member_btn = primary_button("", "user")
        self.member_btn.clicked.connect(self._member_step)
        self.member_btn.hide()
        lay.addWidget(self.member_btn, 0, Qt.AlignmentFlag.AlignLeft)
        bits = f"{plural(n_ok, 'itch.io game')} will be shared"
        if skipped:
            bits += f"; {skipped} game" + (" isn't" if skipped == 1 else "s aren't") + " on itch.io and stay private"
        if not n_ok:    # the server takes no list without itch.io games: say so rather than fail on Publish
            bits += ". Add itch.io games to this list to share it"
        self.games_line = muted_label(bits + ".")
        lay.addWidget(self.games_line)
        from .list_sync import attach
        self.sync = attach(ctx)
        share = self.sync.sharing.get(gl.id)
        self.auto = QCheckBox("Update automatically")
        self.auto.setToolTip("Your changes to this list go to the community copy about 30 seconds after you stop "
                             "editing")
        self.auto.setChecked(share.auto if share else True)
        self.auto.toggled.connect(lambda on: self.sync.sharing.is_shared(gl.id) and self.sync.set_auto(gl.id, on))
        lay.addWidget(self.auto)
        row = QHBoxLayout()
        self.publish_btn = primary_button("Publish", "users")
        self.publish_btn.clicked.connect(self.publish)
        self.publish_btn.setEnabled(False)
        row.addWidget(self.publish_btn)
        self.unpublish_btn = button("Unpublish", "cross", kind="Danger")
        self.unpublish_btn.clicked.connect(self.unpublish)
        self.unpublish_btn.hide()
        row.addWidget(self.unpublish_btn)
        row.addStretch(1)
        close = button("Close")
        close.clicked.connect(self.accept)
        row.addWidget(close)
        lay.addLayout(row)
        ctx.itch_changed.connect(self.check)          # signed in / joined from this dialog (or anywhere): look again
        ctx.community_changed.connect(self.check)
        self.check()

    def _member_step(self) -> None:
        from .membership import do_step
        self.member_btn.setEnabled(False)
        do_step(self.ctx, self, on_fail=self._fail)

    def _show_step(self, step: str) -> None:
        from .membership import step_label
        self.member_btn.setText(step_label(step))
        self.member_btn.setVisible(bool(step_label(step)))
        self.member_btn.setEnabled(not getattr(self.ctx, "community_joining", False))

    def _fail(self, msg: str) -> None:
        self.text.setText(msg)
        self.publish_btn.setEnabled(bool(self.ctx.itch_token) and self.n_ok > 0)
        self.unpublish_btn.setEnabled(True)

    def check(self) -> None:
        from .membership import JOIN, membership_step, membership_text
        step = membership_step(self.ctx)
        if step != JOIN and step:          # not signed in, or the browser sign-in is under way
            self.text.setText(membership_text(self.ctx, "share lists"))
            self._show_step(step)
            return
        self._show_step("")
        if getattr(self.ctx, "community_joining", False):
            self.text.setText("Joining…")
            return

        def work():
            me = _ensure_me(self.ctx)
            return me, (_api(self.ctx).my_lists() if me.joined else {})
        _bg(self, work, self._checked, self._fail)

    def _checked(self, res) -> None:
        me, mine = res
        from .membership import JOIN
        if not me.joined:
            self.text.setText(f"Join the community to share lists: sharing shows your itch.io username "
                              f"({me.username}) next to the list.")
            self._show_step(JOIN)
            return
        self._show_step("")
        shared = mine.get(self.gl.id)
        self.server_id = str(shared.get("id")) if shared else ""
        if shared:
            self.sync.sharing.adopt(self.gl.id, self.server_id, self.gl)
        elif self.sync.sharing.is_shared(self.gl.id):   # removed on the server (or by an admin)
            self.sync.unshared_by_hand(self.gl.id)
        if shared:
            likes = int(shared.get("like_count") or 0)
            self.text.setText(f"This list is shared as {me.username} (♥ {likes}). With “Update automatically” your "
                              "changes go up by themselves; Update sends them now.")
            self.publish_btn.setText("Update")
            self.unpublish_btn.show()
        else:
            self.text.setText(f"Other players will see this list, its description and its games, with your name "
                              f"({me.username}).")
        wait = me.can_publish_after
        if wait:
            w = datetime.fromtimestamp(wait)
            when = f"{w.day:02d} {mon(w)} {w:%H:%M}"
            self.text.setText(self.text.text() + f" New accounts can share after their first day: from {when}.")
        self.publish_btn.setEnabled(not wait and self.n_ok > 0)

    def publish(self) -> None:
        self.ctx.link_lists()
        self.publish_btn.setEnabled(False)
        self.unpublish_btn.setEnabled(False)
        self.text.setText("Sharing…")
        snap = GameList.from_dict(self.gl.to_dict())

        def done(sid: str) -> None:
            self.server_id = sid
            self.sync.shared_by_hand(self.gl.id, sid, snap, self.auto.isChecked())
            self.text.setText("Shared! Other players can find it on the Community page.")
            self.publish_btn.setText("Update")
            self.publish_btn.setEnabled(True)
            self.unpublish_btn.setEnabled(True)
            self.unpublish_btn.show()
        _bg(self, lambda: _api(self.ctx).publish(snap), done, self._fail)

    def unpublish(self) -> None:
        sid = self.server_id
        if not sid or not confirm(self, "Unpublish this list?", f"Other players won't see “{self.gl.name}” any more. "
                                  "It stays on this PC.", "Unpublish", destructive=True):
            return
        self.publish_btn.setEnabled(False)     # one answer at a time: no second Unpublish, no Update meanwhile
        self.unpublish_btn.setEnabled(False)
        self.text.setText("Unpublishing…")

        def done(_r) -> None:
            self.server_id = ""
            self.sync.unshared_by_hand(self.gl.id)
            self.text.setText("Unpublished. The list is only on this PC now.")
            self.publish_btn.setText("Publish")
            self.publish_btn.setEnabled(self.n_ok > 0)
            self.unpublish_btn.setEnabled(True)
            self.unpublish_btn.hide()
        _bg(self, lambda: _api(self.ctx).unpublish(sid), done, self._fail)


# ---------------------------------------------------------------- Support page
FAQ = [
    ("How do I put games on my PSP?",
     "Add games to your Library, connect the memory stick (USB Connection on the PSP, or a card reader) and press "
     "Sync on the PSP page. Eject the stick before you unplug it."),
    ("My PSP needs custom firmware",
     f'PSPURP games run on a PSP with custom firmware. The <b>Your PSP</b> panel on the PSP page walks you '
     f'through it; the background is in the <a href="{MODDING_URL}">modding guide</a>.'),
    ("A game crashes, freezes or is slow",
     "Play it once, then connect the memory stick: PSPURP copies the game's last-run log into your library "
     "(game details › Logs). Send us a report below and attach those logs."),
    ("The memory stick shows errors or games went missing",
     "Always eject before unplugging. PSPURP checks the stick when it connects and offers Repair when it finds "
     "damage; your saves can be backed up on the Saves page first."),
    ("Where are my saves?",
     "On the memory stick, next to each game. The Saves page backs them up to this PC and restores them."),
]


class FaqItem(QWidget):
    def __init__(self, q: str, a: str) -> None:
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self.q = button("▸ " + q, kind="Flat")
        self.q.setStyleSheet("text-align: left; font-weight: bold;")
        self.q.clicked.connect(self.toggle)
        lay.addWidget(self.q)
        self.a = subtitle_label(a)
        self.a.setTextFormat(Qt.TextFormat.RichText)
        self.a.setOpenExternalLinks(True)
        self.a.setContentsMargins(22, 0, 0, 6)
        self.a.hide()
        lay.addWidget(self.a)
        self._q = q

    def toggle(self) -> None:
        self.a.setVisible(not self.a.isVisible())
        self.q.setText(("▾ " if self.a.isVisible() else "▸ ") + self._q)


class RoadmapRow(QWidget):
    def __init__(self, page: "SupportPage", it: RoadmapItem, admin: bool) -> None:
        super().__init__()
        self.it = it
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 4)
        lay.setSpacing(10)
        kind = {"done": "ok", "in_progress": "accent"}.get(it.status, "neutral")
        chip = Chip(it.status_name.upper(), kind)
        chip.setFixedWidth(104)
        lay.addWidget(chip, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(1)
        t = QLabel(it.title)
        t.setStyleSheet("font-weight: bold;")
        t.setWordWrap(True)
        col.addWidget(t)
        if it.description:
            col.addWidget(muted_label(it.description))
        lay.addLayout(col, 1)
        if admin:
            st = QComboBox()
            for key, name in community.STATUS_NAMES.items():
                st.addItem(name, key)
            st.setCurrentIndex(list(community.STATUS_NAMES).index(it.status) if it.status in community.STATUS_NAMES else 0)
            st.currentIndexChanged.connect(lambda _i: page.admin_status(it, st.currentData()))
            lay.addWidget(st, 0, Qt.AlignmentFlag.AlignTop)
            rm = button("", "trash", kind="Flat")
            rm.setToolTip("Delete this roadmap item")
            rm.clicked.connect(lambda: page.admin_delete(it))
            lay.addWidget(rm, 0, Qt.AlignmentFlag.AlignTop)
        self.page = page
        self.heart = HeartButton(it.like_count, it.liked_by_me, it.id)
        self.heart.toggled.connect(self._hearted)     # bound method: no lambda keeps the row alive (Qt lifetime)
        lay.addWidget(self.heart, 0, Qt.AlignmentFlag.AlignTop)

    def _hearted(self, on: bool) -> None:
        self.page.heart(self.it, on, self.heart)


class ReportPreview(QDialog):
    def __init__(self, bundle: ReportBundle, message: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("What will be sent")
        self.resize(720, 520)
        lay = dialog_layout(self)
        lay.addWidget(muted_label("This is everything the report contains. Nothing else from your PC is sent."))
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        parts = [f"Message:\n{message or '(none)'}"]
        if bundle.device_report:
            parts.append("Device report:\n" + bundle.device_report)
        if bundle.logs:
            parts.append(bundle.logs)
        txt.setPlainText("\n\n".join(parts))
        lay.addWidget(txt, 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)


class SupportPage(QWidget):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hearting: set = set()   # roadmap ids with a ♥ on its way: rebuilt hearts stay disabled
        self.ctx = ctx
        self.bundle = ReportBundle()
        self._loaded = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(*theme.PAGE_MARGINS)
        outer.setSpacing(theme.PAGE_GAP)
        outer.addWidget(title_label("Support"))
        self.notice = NoticeBar()
        self.notice.retry.clicked.connect(self.reload)
        outer.addWidget(self.notice)
        host = QWidget()
        lay = QVBoxLayout(host)
        lay.setContentsMargins(0, 0, theme.sp(2), 0)
        lay.setSpacing(theme.PAGE_GAP)
        outer.addWidget(VScrollArea(host), 1)

        # two columns when there is room, one under the other in a narrow window (nothing gets squeezed)
        cols = self._cols = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        cols.setSpacing(theme.PAGE_GAP)
        left = QVBoxLayout()
        left.setSpacing(theme.PAGE_GAP)
        right = QVBoxLayout()
        right.setSpacing(theme.PAGE_GAP)
        host.installEventFilter(self)
        cols.addLayout(left, 3)
        cols.addLayout(right, 2)
        lay.addLayout(cols)

        faq = Card(spacing=4)
        faq.body.addWidget(section_label("Questions & answers"))
        for q, a in FAQ:
            faq.body.addWidget(FaqItem(q, a))
        left.addWidget(faq)

        # send a report
        rep = Card(spacing=8)
        rep.body.addWidget(section_label("Send a report"))
        rep.body.addWidget(muted_label("Something broke or a game misbehaves? Tell us what happened."))
        self.msg = QPlainTextEdit()
        self.msg.setPlaceholderText("What happened, and what did you expect?")
        self.msg.setFixedHeight(96)
        rep.body.addWidget(self.msg)
        self.contact = QLineEdit()
        self.contact.setPlaceholderText("How can we reach you? (optional: e-mail, itch.io or Discord name)")
        rep.body.addWidget(self.contact)
        att = QHBoxLayout()
        self.attach = QCheckBox("Attach the device report and the latest game logs")
        self.attach.setChecked(True)
        self.attach.toggled.connect(self._update_report_ui)
        att.addWidget(self.attach, 1)
        self.preview_btn = button("Preview…", "file")
        self.preview_btn.clicked.connect(self._preview_report)
        att.addWidget(self.preview_btn)
        rep.body.addLayout(att)
        self.attach_info = muted_label("")
        rep.body.addWidget(self.attach_info)
        self.consent = QCheckBox("I agree to send this to the PSPURP developer")
        self.consent.toggled.connect(self._update_report_ui)
        rep.body.addWidget(self.consent)
        sr = QHBoxLayout()
        sr.addStretch(1)
        self.send_btn = primary_button("Send report", "export")
        self.send_btn.clicked.connect(self.send_report)
        sr.addWidget(self.send_btn)
        rep.body.addLayout(sr)
        self.msg.textChanged.connect(self._update_report_ui)
        left.addWidget(rep)
        left.addStretch(1)

        # roadmap
        road = Card(spacing=4)
        rh = QHBoxLayout()
        rh.addWidget(section_label("Roadmap"), 1)
        self.add_item_btn = button("Add", "plus")
        self.add_item_btn.clicked.connect(self.admin_add)
        self.add_item_btn.hide()
        rh.addWidget(self.add_item_btn)
        road.body.addLayout(rh)
        road.body.addWidget(muted_label("What's coming. Give a ♥ to the things you want most."))
        self.road_rows = QVBoxLayout()
        self.road_rows.setSpacing(2)
        road.body.addLayout(self.road_rows)
        self._road_line("Loading…")
        right.addWidget(road)

        # support the project
        sup = Card(spacing=8)
        sup.body.addWidget(section_label("Support the project"))
        sup.body.addWidget(subtitle_label("PSPURP is free. If it brought your PSP back to life, you can help keep it going."))
        self.donate_rows = QVBoxLayout()
        self.donate_rows.setSpacing(6)
        sup.body.addLayout(self.donate_rows)
        right.addWidget(sup)
        right.addStretch(1)

        self._set_donate([])
        self._update_report_ui()

    TWO_COLUMNS_FROM = theme.sp(200)   # content width for the two-column layout

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if e.type() == QEvent.Type.Resize:
            want = (QBoxLayout.Direction.LeftToRight if obj.width() >= self.TWO_COLUMNS_FROM
                    else QBoxLayout.Direction.TopToBottom)
            if self._cols.direction() != want:
                self._cols.setDirection(want)
        return super().eventFilter(obj, e)

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        if not self._loaded:
            self._loaded = True
            self.reload()
        self.gather()

    def reload(self) -> None:
        self.notice.hide()
        api = _api(self.ctx)
        self._load_gen = gen = getattr(self, "_load_gen", 0) + 1   # a newer reload's answer wins

        def work():
            me = None
            if self.ctx.itch_token:
                try:
                    me = _ensure_me(self.ctx)
                except CommunityError as e:
                    if e.code == "offline":
                        raise
            return me, api.roadmap(), api.support()
        if not self._road_items():          # first load / after an error: say it is coming (shown items stay)
            self._road_line("Loading…")

        def fail(m: str) -> None:
            if gen != self._load_gen:
                return
            self.notice.show_msg(m, "warn", retry=True)
            if not self._road_items():
                self._road_line("The roadmap couldn't be loaded.")
        _bg(self, work, lambda res: gen == self._load_gen and self._loaded_data(res), fail)

    def _road_items(self) -> list:
        return [w for w in (self.road_rows.itemAt(i).widget() for i in range(self.road_rows.count()))
                if isinstance(w, RoadmapRow)]

    def _clear_road(self) -> None:
        while self.road_rows.count():
            it = self.road_rows.takeAt(0)
            if it.widget():
                it.widget().deleteLater()

    def _road_line(self, text: str) -> None:
        """The roadmap card's one line while it has no items to show (loading, nothing yet, couldn't load)."""
        self._clear_road()
        self.road_status = muted_label(text)
        self.road_rows.addWidget(self.road_status)

    def _loaded_data(self, res) -> None:
        me, items, sup = res
        admin = bool(me and me.admin)
        self.add_item_btn.setVisible(admin)
        self._clear_road()
        if not items:
            self._road_line("Nothing on the roadmap yet.")
        for it in items:
            row = RoadmapRow(self, it, admin)
            row.heart.setEnabled(it.id not in self._hearting)
            self.road_rows.addWidget(row)
        self._set_donate(sup.get("donate_links") or [])

    def _set_donate(self, links: list) -> None:
        while self.donate_rows.count():
            it = self.donate_rows.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        from .discover_page import open_url
        if not links:
            # no links from the server: support goes to PSPURP's own itch.io page (name your own price)
            from ..core.version import ITCH_URL
            b = button("Support PSPURP on itch.io", "coin")
            b.setObjectName("DonateItch")
            b.setToolTip(f"Opens {ITCH_URL}: pay what you want for PSPURP there.")
            b.clicked.connect(lambda _c=False: open_url(ITCH_URL))
            self.donate_rows.addWidget(b, 0, Qt.AlignmentFlag.AlignLeft)
            return
        for link in links:
            if not isinstance(link, dict) or not link.get("url"):
                continue
            b = button(str(link.get("label") or "Donate"), "external")
            b.clicked.connect(lambda _c=False, u=str(link["url"]): open_url(u))
            self.donate_rows.addWidget(b, 0, Qt.AlignmentFlag.AlignLeft)

    # --- report -----------------------------------------------------------------
    def gather(self) -> None:
        card = getattr(self.ctx, "card", None)
        root = getattr(card, "root", None)
        lib = self.ctx.library
        _bg(self, lambda: community.gather_report(root, lib), self._gathered, lambda _m: None)

    def _gathered(self, bundle: ReportBundle) -> None:
        self.bundle = bundle
        self._update_report_ui()

    def _preview_report(self) -> None:
        run_modal(ReportPreview(self.bundle if self.attach.isChecked() else ReportBundle(), self.msg.toPlainText(),
                                self))

    def _update_report_ui(self) -> None:
        b = self.bundle
        if b.notes:
            kb = max(1, round(b.size / 1024))
            self.attach_info.setText(f"{name_list(b.notes, limit=3)} ({kb} KB). "
                                     + ("" if getattr(self.ctx, "card", None) else "Connect the memory stick to add its device report."))
        elif getattr(self.ctx, "card", None):    # connected already: the logs come once a game has been played
            self.attach_info.setText("No game logs yet: play a game on the PSP, then connect the memory stick.")
        else:
            self.attach_info.setText("No device report or game logs yet: connect the memory stick after playing.")
        has = bool(self.msg.toPlainText().strip()) or (self.attach.isChecked() and bool(b.notes))
        self.send_btn.setEnabled(self.consent.isChecked() and has)

    def send_report(self) -> None:
        msg = self.msg.toPlainText().strip()
        b = self.bundle if self.attach.isChecked() else ReportBundle()
        contact = self.contact.text().strip()
        self.send_btn.setEnabled(False)
        self.send_btn.setText("Sending…")

        def work():
            api = _api(self.ctx)
            if self.ctx.itch_token and api.token is None:
                try:
                    _ensure_me(self.ctx)
                except CommunityError:
                    pass   # reports work signed out too
            return api.send_report(msg, b.device_report, b.logs, contact)

        def done(_rid: str) -> None:
            self.send_btn.setText("Send report")
            self.msg.clear()
            self.consent.setChecked(False)
            self.notice.show_msg("Thanks! Your report was sent.", "ok")

        def fail(m: str) -> None:
            self.send_btn.setText("Send report")
            self._update_report_ui()
            self.notice.show_msg(m, "warn")
        _bg(self, work, done, fail)

    # --- roadmap --------------------------------------------------------------
    def heart(self, it: RoadmapItem, on: bool, btn: HeartButton) -> None:
        if not self.ctx.itch_token:
            btn.set_state(btn.count, not on)
            self.notice.show_membership(self.ctx, "give the roadmap a ♥", join=False)
            return
        key = it.id

        def targets() -> list[HeartButton]:
            # the roadmap may have been reloaded meanwhile: answer the row that shows this item now
            return _hearts(self, key) or ([btn] if shiboken6.isValid(btn) else [])
        self._hearting.add(key)
        for h in targets():
            h.setEnabled(False)

        def work():
            if getattr(self.ctx, "community_me", None) is None:
                _ensure_me(self.ctx)
            return _api(self.ctx).like_roadmap(key, on)

        def done(n: int) -> None:
            self._hearting.discard(key)
            it.like_count, it.liked_by_me = n, on
            for h in targets():
                h.setEnabled(True)
                h.set_state(n, on)

        def fail(m: str) -> None:
            self._hearting.discard(key)
            for h in targets():
                h.setEnabled(True)
                h.set_state(h.count, not on)
            self.notice.show_msg(m, "warn")
        _bg(self, work, done, fail)

    def admin_add(self) -> None:
        title = ask_text(self, "New roadmap item", "Title:", ok="Next")
        if not title:
            return
        desc = ask_text(self, "New roadmap item", f"Description of “{title}” (optional):", ok="Add",
                        multiline=True, allow_empty=True)
        if desc is None:
            return
        _bg(self, lambda: _api(self.ctx).admin_roadmap_add(title, desc),
            lambda _i: self.reload(), lambda m: show_error(self, m))

    def admin_status(self, it: RoadmapItem, status: str) -> None:
        _bg(self, lambda: _api(self.ctx).admin_roadmap_edit(it.id, status=status),
            lambda _r: self.reload(), lambda m: show_error(self, m))

    def admin_delete(self, it: RoadmapItem) -> None:
        if confirm(self, "Delete roadmap item?", f"“{it.title}” and its ♥ will be gone.", "Delete", destructive=True):
            _bg(self, lambda: _api(self.ctx).admin_roadmap_delete(it.id), lambda _r: self.reload(),
                lambda m: show_error(self, m))
