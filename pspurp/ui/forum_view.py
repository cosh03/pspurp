"""Community → Forum: categories → threads → thread with replies; new thread / reply editors, ♥ likes,
edit or delete your own posts for 15 minutes, admin pin / lock / delete. Plain text only (see ``linkify``);
every server call runs off the UI thread."""
from __future__ import annotations
from ..core.dates import mon

import time
from datetime import datetime
from typing import Callable, Optional

import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QStackedWidget, QVBoxLayout, QWidget)

from pspurp.core import community
from pspurp.core.community import ForumCategory, ForumReply, ForumThread

from . import icons, theme
from .chat_view import open_itch_link
from .community_page import HeartButton, _bg, _hearts
from .widgets import (Card, Chip, ToolIconButton, VScrollArea, button, confirm, muted_label, primary_button,
                      section_label, subtitle_label, warn_label)
from .widgets import cancel_button, dialog_footer, dialog_header, dialog_layout, run_modal


def ago(ts: int) -> str:
    if not ts:
        return "never"
    s = max(0, int(time.time()) - ts)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    if s < 7 * 86400:
        return f"{s // 86400} d ago"
    d = datetime.fromtimestamp(ts)
    return f"{d.day:02d} {mon(d)} {d.year}"


def text_label(text: str) -> QLabel:
    """Plain text shown safely: escaped, newlines kept, only itch.io links clickable."""
    lab = QLabel(community.linkify(text))
    lab.setTextFormat(Qt.TextFormat.RichText)
    lab.setWordWrap(True)
    lab.setOpenExternalLinks(False)
    lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.LinksAccessibleByMouse)
    lab.linkActivated.connect(open_itch_link)
    return lab


def plain_label(text: str, kind=section_label) -> QLabel:
    lab = kind(text)
    lab.setTextFormat(Qt.TextFormat.PlainText)
    lab.setWordWrap(True)
    return lab


def _clear(layout: QVBoxLayout, keep: int = 0) -> None:
    while layout.count() > keep:
        it = layout.takeAt(0)
        if it.widget():
            it.widget().deleteLater()


class PostEditor(QDialog):
    """New thread (category + title + text), edit thread (title + text) or reply (text). ``error``: why the last
    try with this text failed (the editor reopens with what was typed, so nothing is lost)."""

    def __init__(self, parent: QWidget, heading: str, *, title: Optional[str] = None, body: str = "",
                 categories: Optional[list[ForumCategory]] = None, category_id: int = 0, ok_text: str = "Post",
                 error: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle(heading)
        self.setMinimumWidth(560)
        lay = dialog_layout(self, spacing=8)
        lay.addLayout(dialog_header(heading, "Other players see it in the forum once you post it."
                                    if categories is not None else "Everyone sees the change once you save it."))
        self.error = warn_label(error)
        self.error.setVisible(bool(error))
        lay.addWidget(self.error)
        self.category: Optional[QComboBox] = None
        if categories is not None:
            self.category = QComboBox()
            for k in categories:
                self.category.addItem(k.name, k.id)
            i = self.category.findData(category_id)
            self.category.setCurrentIndex(max(i, 0))
            lay.addWidget(muted_label("Category"))
            lay.addWidget(self.category)
        self.title: Optional[QLineEdit] = None
        if title is not None:
            self.title = QLineEdit(title)
            self.title.setMaxLength(community.FORUM_TITLE_MAX)
            self.title.setPlaceholderText("Title")
            lay.addWidget(muted_label("Title"))
            lay.addWidget(self.title)
            self.title.textChanged.connect(self._check)
        self.body = QPlainTextEdit(body)
        self.body.setPlaceholderText("Write in plain text. itch.io links become clickable.")
        self.body.setMinimumHeight(180)
        self.body.textChanged.connect(self._check)
        lay.addWidget(self.body, 1)
        self.counter = muted_label("")
        lay.addWidget(self.counter)
        self.ok = primary_button(ok_text)
        self.ok.clicked.connect(self.accept)
        self.ok.setDefault(True)
        lay.addLayout(dialog_footer(self.ok, cancel=cancel_button(self)))
        self._check()

    def values(self) -> tuple[int, str, str]:
        return (int(self.category.currentData()) if self.category else 0,
                self.title.text().strip() if self.title else "", self.body.toPlainText().strip())

    def _check(self) -> None:
        _cat, title, body = self.values()
        n = len(self.body.toPlainText())
        self.counter.setText(f"{n} / {community.FORUM_BODY_MAX}")
        ok = bool(body) and n <= community.FORUM_BODY_MAX and (self.title is None or len(title) >= 3)
        self.ok.setEnabled(ok)


class CategoryRow(Card):
    def __init__(self, view: "ForumView", k: ForumCategory) -> None:
        super().__init__(margin=12, spacing=2)
        self.cat = k
        row = QHBoxLayout()
        row.setSpacing(12)
        ic = QLabel()
        ic.setPixmap(icons.pixmap("forum", 24, theme.tokens().accent))
        row.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(plain_label(k.name))
        if k.description:
            col.addWidget(plain_label(k.description, subtitle_label))
        n = k.thread_count
        col.addWidget(muted_label(f"{n} thread" + ("" if n == 1 else "s")
                                  + (f" · active {ago(k.last_activity)}" if k.last_activity else "")))
        row.addLayout(col, 1)
        self.open_btn = button("Open", "forum")
        self.open_btn.clicked.connect(lambda: view.open_category(self.cat))
        row.addWidget(self.open_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.body.addLayout(row)


class ThreadRow(Card):
    def __init__(self, view: "ForumView", t: ForumThread) -> None:
        super().__init__(margin=10, spacing=2)
        self.thread = t
        row = QHBoxLayout()
        row.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(3)
        head = QHBoxLayout()
        head.setSpacing(6)
        if t.pinned:
            head.addWidget(Chip("PINNED", "info"))
        if t.locked:
            head.addWidget(Chip("LOCKED", "warn"))
        head.addWidget(plain_label(t.title), 1)
        col.addLayout(head)
        if t.excerpt:
            col.addWidget(plain_label(t.excerpt.replace("\n", " "), subtitle_label))
        r = t.reply_count
        col.addWidget(muted_label(f"by {t.author.display_name} · {r} repl{'y' if r == 1 else 'ies'} · "
                                  f"active {ago(t.last_activity)}"))
        row.addLayout(col, 1)
        self.heart = HeartButton(t.like_count, t.liked_by_me, key=("thread", t.id))
        self.heart.setEnabled(self.heart.key not in view._liking)
        self.heart.toggled.connect(lambda on: view.like("thread", self.thread, on, self.heart))
        row.addWidget(self.heart, 0, Qt.AlignmentFlag.AlignVCenter)
        self.open_btn = button("Read", "forum")
        self.open_btn.clicked.connect(lambda: view.open_thread(self.thread.id))
        row.addWidget(self.open_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.body.addLayout(row)


class ReplyRow(QWidget):
    def __init__(self, view: "ForumView", r: ForumReply, admin: bool) -> None:
        super().__init__()
        self.reply = r
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 6, 0, 6)
        lay.setSpacing(3)
        head = QHBoxLayout()
        head.setSpacing(8)
        name = plain_label(r.author.display_name, muted_label)
        name.setStyleSheet(f"color: {theme.tokens().accent}; font-weight: bold;")
        name.setWordWrap(False)
        head.addWidget(name)
        head.addWidget(muted_label(ago(r.created) + (" · edited" if r.edited else "")))
        head.addStretch(1)
        if r.can_edit and (admin or r.mine):
            if r.mine:
                ed = ToolIconButton("edit", "Edit your reply (first 15 minutes)")
                ed.clicked.connect(lambda: view.edit_reply(self.reply))
                head.addWidget(ed)
            rm = ToolIconButton("trash", "Delete this reply" + (" (admin)" if admin and not r.mine else ""))
            rm.clicked.connect(lambda: view.delete_reply(self.reply))
            head.addWidget(rm)
        self.heart = HeartButton(r.like_count, r.liked_by_me, key=("reply", r.id))
        self.heart.setEnabled(self.heart.key not in view._liking)
        self.heart.toggled.connect(lambda on: view.like("reply", self.reply, on, self.heart))
        head.addWidget(self.heart)
        lay.addLayout(head)
        self.text = text_label(r.body)
        lay.addWidget(self.text)


class ForumView(QWidget):
    """Categories (0) → threads of a category (1) → one thread (2)."""

    def __init__(self, ctx, page) -> None:
        super().__init__()
        self.ctx, self.page = ctx, page
        self.categories: list[ForumCategory] = []
        self.category: Optional[ForumCategory] = None
        self.sort = "activity"
        self.threads: list[ForumThread] = []
        self.more_threads = False
        self.thread: Optional[ForumThread] = None
        self.replies: list[ForumReply] = []
        self.more_replies = False
        self._liking: set[tuple[str, int]] = set()   # (kind, id) of likes on their way: rebuilt hearts wait too
        self._loaded = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack)

        # 0: categories
        cats = QWidget()
        cl = QVBoxLayout(cats)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)
        ch = QHBoxLayout()
        ch.addWidget(muted_label("Ask for help, recommend games, report bugs and show what you made."), 1)
        self.cat_status = muted_label("")
        ch.addWidget(self.cat_status)
        cl.addLayout(ch)
        self.cat_host = QWidget()
        self.cat_rows = QVBoxLayout(self.cat_host)
        self.cat_rows.setContentsMargins(0, 0, 4, 0)
        self.cat_rows.setSpacing(8)
        self.cat_rows.addStretch(1)
        cl.addWidget(VScrollArea(self.cat_host), 1)
        self.stack.addWidget(cats)

        # 1: threads
        tw = QWidget()
        tl = QVBoxLayout(tw)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(8)
        top = QHBoxLayout()
        back = button("Categories", "back", kind="Flat")
        back.clicked.connect(self.show_categories)
        top.addWidget(back)
        self.cat_title = section_label("")
        top.addWidget(self.cat_title, 1)
        self.new_btn = primary_button("New thread", "plus")
        self.new_btn.clicked.connect(lambda: self.new_thread())
        top.addWidget(self.new_btn)
        tl.addLayout(top)
        tabs = QHBoxLayout()
        tabs.setSpacing(6)
        self.sort_group = QButtonGroup(self)
        self.sort_buttons: dict[str, QPushButton] = {}
        for key, text in community.FORUM_SORTS:
            b = button(text)
            b.setCheckable(True)
            b.setObjectName("Segment")
            self.sort_group.addButton(b)
            self.sort_buttons[key] = b
            b.clicked.connect(lambda _c=False, k=key: self.set_sort(k))
            tabs.addWidget(b)
        self.sort_buttons["activity"].setChecked(True)
        tabs.addStretch(1)
        self.thr_status = muted_label("")
        tabs.addWidget(self.thr_status)
        tl.addLayout(tabs)
        self.thr_host = QWidget()
        self.thr_rows = QVBoxLayout(self.thr_host)
        self.thr_rows.setContentsMargins(0, 0, 4, 0)
        self.thr_rows.setSpacing(8)
        self.thr_rows.addStretch(1)
        tl.addWidget(VScrollArea(self.thr_host), 1)
        self.stack.addWidget(tw)

        # 2: one thread
        vw = QWidget()
        vl = QVBoxLayout(vw)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(8)
        vtop = QHBoxLayout()
        self.back_threads = button("Threads", "back", kind="Flat")
        self.back_threads.clicked.connect(self.back_to_threads)
        vtop.addWidget(self.back_threads)
        vtop.addStretch(1)
        self.v_status = muted_label("")
        vtop.addWidget(self.v_status)
        vl.addLayout(vtop)
        self.v_host = QWidget()
        self.v_lay = QVBoxLayout(self.v_host)
        self.v_lay.setContentsMargins(0, 0, 6, 0)
        self.v_lay.setSpacing(6)
        # thread head (filled by show_thread)
        self.v_card = Card(margin=14, spacing=6)
        self.v_chips = QHBoxLayout()
        self.v_chips.setSpacing(6)
        self.v_pinned = Chip("PINNED", "info")
        self.v_locked = Chip("LOCKED", "warn")
        self.v_chips.addWidget(self.v_pinned)
        self.v_chips.addWidget(self.v_locked)
        self.v_title = plain_label("")
        self.v_chips.addWidget(self.v_title, 1)
        self.v_card.body.addLayout(self.v_chips)
        self.v_meta = muted_label("")
        self.v_card.body.addWidget(self.v_meta)
        self.v_body = text_label("")
        self.v_card.body.addWidget(self.v_body)
        acts = QHBoxLayout()
        acts.setSpacing(6)
        self.v_heart = HeartButton()
        self.v_heart.toggled.connect(lambda on: self.thread and self.like("thread", self.thread, on, self.v_heart))
        acts.addWidget(self.v_heart)
        self.edit_btn = button("Edit", "edit")
        self.edit_btn.clicked.connect(lambda: self.edit_thread())
        acts.addWidget(self.edit_btn)
        self.del_btn = button("Delete", "trash", kind="Danger")
        self.del_btn.clicked.connect(self.delete_thread)
        acts.addWidget(self.del_btn)
        acts.addStretch(1)
        self.pin_btn = button("Pin", "pin")
        self.pin_btn.clicked.connect(lambda: self.admin_set("pinned", not (self.thread and self.thread.pinned)))
        acts.addWidget(self.pin_btn)
        self.lock_btn = button("Lock", "lock")
        self.lock_btn.clicked.connect(lambda: self.admin_set("locked", not (self.thread and self.thread.locked)))
        acts.addWidget(self.lock_btn)
        self.v_card.body.addLayout(acts)
        self.v_lay.addWidget(self.v_card)
        self.replies_label = muted_label("")
        self.v_lay.addWidget(self.replies_label)
        self.reply_host = QWidget()
        self.reply_rows = QVBoxLayout(self.reply_host)
        self.reply_rows.setContentsMargins(4, 0, 0, 0)
        self.reply_rows.setSpacing(0)
        self.v_lay.addWidget(self.reply_host)
        self.more_btn = button("Show more replies")
        self.more_btn.clicked.connect(lambda: self.load_replies(more=True))
        self.v_lay.addWidget(self.more_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        self.v_lay.addStretch(1)
        self.v_scroll = VScrollArea(self.v_host)
        vl.addWidget(self.v_scroll, 1)
        box = QHBoxLayout()
        box.setSpacing(8)
        self.reply_edit = QPlainTextEdit()
        self.reply_edit.setPlaceholderText("Write a reply… (plain text, itch.io links work)")
        self.reply_edit.setFixedHeight(72)
        self.reply_edit.textChanged.connect(self._reply_check)
        box.addWidget(self.reply_edit, 1)
        self.reply_btn = primary_button("Reply", "send")
        self.reply_btn.clicked.connect(self.send_reply)
        box.addWidget(self.reply_btn, 0, Qt.AlignmentFlag.AlignBottom)
        vl.addLayout(box)
        self.reply_hint = muted_label("")
        self.reply_hint.setWordWrap(True)
        vl.addWidget(self.reply_hint)
        from .membership import MembershipPrompt
        self.reply_member = MembershipPrompt(self.ctx, "reply")   # not a member: the step, done right here
        vl.addWidget(self.reply_member)
        self.ctx.community_changed.connect(self._reply_check)
        self.ctx.itch_changed.connect(self._reply_check)
        self.stack.addWidget(vw)

    # --- helpers ---------------------------------------------------------------
    def me(self):
        return getattr(self.ctx, "community_me", None)

    def is_admin(self) -> bool:
        me = self.me()
        return bool(me and me.admin)

    def _member(self, what: str) -> bool:
        me = self.me()
        if me and me.joined:
            return True
        self.page.notice.show_membership(self.ctx, what)
        return False

    def _fail(self, msg: str) -> None:
        for lab in (self.cat_status, self.thr_status, self.v_status):
            lab.setText("")
        self.page.notice.show_msg(msg, "warn", retry=True)

    def activate(self) -> None:
        if not self._loaded:
            self._loaded = True
            self.load_categories()

    def reload(self) -> None:
        i = self.stack.currentIndex()
        if i == 0 or not self._loaded:
            self._loaded = True
            self.load_categories()
        elif i == 1:
            self.load_threads()
        elif self.thread is not None:
            self.open_thread(self.thread.id)

    # --- categories --------------------------------------------------------------
    def load_categories(self) -> None:
        self.cat_status.setText("Loading…")
        _bg(self, lambda: self.page.api().forum_categories(), self._got_categories, self._fail)

    def _got_categories(self, cats: list[ForumCategory]) -> None:
        self.cat_status.setText("")
        self.page.notice.hide()
        self.categories = cats
        _clear(self.cat_rows, keep=1)
        if not cats:
            self.cat_rows.insertWidget(0, subtitle_label("The forum has no categories yet."))
        for i, k in enumerate(cats):
            self.cat_rows.insertWidget(i, CategoryRow(self, k))

    def show_categories(self) -> None:
        self.stack.setCurrentIndex(0)
        self.load_categories()

    # --- threads -------------------------------------------------------------------
    def open_category(self, k: ForumCategory) -> None:
        self.category = k
        self.cat_title.setText(k.name)
        self.back_threads.setText(k.name)
        self.stack.setCurrentIndex(1)
        self.load_threads()

    def set_sort(self, key: str) -> None:
        self.sort = key
        self.sort_buttons[key].setChecked(True)
        self.load_threads()

    def load_threads(self, more: bool = False) -> None:
        if self.category is None:
            return
        cat, sort, offset = self.category.id, self.sort, len(self.threads) if more else 0
        self.thr_status.setText("Loading…")

        def done(res) -> None:
            if sort != self.sort or self.category is None or cat != self.category.id:
                return
            items, more_ = res
            self.thr_status.setText("")
            self.page.notice.hide()
            self.threads = self.threads + items if more else items
            self.more_threads = more_
            self._fill_threads()
        _bg(self, lambda: self.page.api().forum_threads(cat, sort, offset), done, self._fail)

    def _fill_threads(self) -> None:
        _clear(self.thr_rows, keep=1)
        if not self.threads:
            e = subtitle_label("No threads here yet. Start one with New thread.")
            e.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.thr_rows.insertWidget(0, e)
            return
        for i, t in enumerate(self.threads):
            self.thr_rows.insertWidget(i, ThreadRow(self, t))
        if self.more_threads:
            b = button("Show more")
            b.clicked.connect(lambda: self.load_threads(more=True))
            self.thr_rows.insertWidget(len(self.threads), b, 0, Qt.AlignmentFlag.AlignHCenter)

    def back_to_threads(self) -> None:
        if self.category is None:
            self.show_categories()
            return
        self.stack.setCurrentIndex(1)
        self.load_threads()

    def _post_failed(self, msg: str, again: Callable[[], None]) -> None:
        """A post or edit didn't go through: say why, then reopen the editor with the text (``again``)."""
        self.page.notice.show_msg(msg, "warn")
        again()

    def new_thread(self, cat: Optional[int] = None, title: str = "", body: str = "", error: str = "") -> None:
        if not self._member("start threads"):
            return
        me = self.me()
        if me and me.can_publish_after and me.can_publish_after > time.time():
            self.page.notice.show_msg("New accounts can post in the forum after their first day. "
                                      "You can already read, like and chat.", "info")
            return
        if cat is None:
            cat = self.category.id if self.category else 0
        dlg = PostEditor(self, "New thread", title=title, body=body, categories=self.categories or
                         ([self.category] if self.category else []), category_id=cat, error=error)
        if not run_modal(dlg):
            return
        cat, title, body = dlg.values()

        def done(tid: int) -> None:
            self.page.notice.show_msg("Your thread is up.", "ok")
            self.open_thread(tid)
        _bg(self, lambda: self.page.api().forum_new_thread(cat, title, body), done,
            lambda m: self._post_failed(m, lambda: self.new_thread(cat, title, body, m)))

    # --- one thread ------------------------------------------------------------------
    def open_thread(self, thread_id: int) -> None:
        self.v_status.setText("Loading…")
        self.thr_status.setText("Opening…")
        _bg(self, lambda: self.page.api().forum_thread(thread_id), self.show_thread, self._fail)

    def show_thread(self, res) -> None:
        t, replies, more = res
        self.thread, self.replies, self.more_replies = t, list(replies), more
        self.v_status.setText("")
        self.thr_status.setText("")
        self.page.notice.hide()
        if self.category is None or self.category.id != t.category_id:
            self.category = ForumCategory(t.category_id, t.category_name, "")
            self.cat_title.setText(t.category_name)
        self.back_threads.setText(t.category_name or "Threads")
        self.v_title.setText(t.title)
        self.v_pinned.setVisible(t.pinned)
        self.v_locked.setVisible(t.locked)
        self.v_meta.setText(f"by {t.author.display_name} · {ago(t.created)}" + (" · edited" if t.edited else ""))
        self.v_body.setText(community.linkify(t.body))
        self.v_heart.set_state(t.like_count, t.liked_by_me)
        self.v_heart.key = ("thread", t.id)
        self.v_heart.setEnabled(self.v_heart.key not in self._liking)
        admin = self.is_admin()
        self.edit_btn.setVisible(t.mine and t.can_edit)
        self.del_btn.setVisible(t.can_edit and (t.mine or admin))
        self.del_btn.setText("Delete" if t.mine else "Delete (admin)")
        self.pin_btn.setVisible(admin)
        self.lock_btn.setVisible(admin)
        self.pin_btn.setText("Unpin" if t.pinned else "Pin")
        self.lock_btn.setText("Unlock" if t.locked else "Lock")
        self._fill_replies()
        self._reply_check()
        self.stack.setCurrentIndex(2)

    def _fill_replies(self) -> None:
        _clear(self.reply_rows)
        admin = self.is_admin()
        for r in self.replies:
            self.reply_rows.addWidget(ReplyRow(self, r, admin))
        n = self.thread.reply_count if self.thread else 0
        self.replies_label.setText(f"{n} repl{'y' if n == 1 else 'ies'}" if n else "No replies yet.")
        self.more_btn.setVisible(self.more_replies)

    def load_replies(self, more: bool = True) -> None:
        if self.thread is None:
            return
        tid, offset = self.thread.id, len(self.replies)

        def done(res) -> None:
            _t, replies, more_ = res
            if self.thread is None or self.thread.id != tid:
                return
            self.replies += replies
            self.more_replies = more_
            self._fill_replies()
        _bg(self, lambda: self.page.api().forum_thread(tid, offset=offset), done, self._fail)

    def _reply_check(self) -> None:
        t = self.thread
        me = self.me()
        n = len(self.reply_edit.toPlainText())
        if t is not None and t.locked and not self.is_admin():
            hint, can = "This thread is locked, so it can't get new replies.", False
        elif not (me and me.joined):
            hint, can = "", False      # the membership line under it says what's missing, with its button
        elif n > community.FORUM_BODY_MAX:
            hint, can = f"Replies can be at most {community.FORUM_BODY_MAX} characters ({n} now).", False
        else:
            hint, can = "", True
        self.reply_hint.setText(hint)
        self.reply_hint.setVisible(bool(hint))
        locked = t is not None and t.locked and not self.is_admin()
        self.reply_member.refresh()
        self.reply_member.setVisible(not locked and not (me and me.joined) and bool(self.reply_member.step()))
        self.reply_edit.setEnabled(can or (bool(me and me.joined) and n > 0 and not (t and t.locked)))
        self.reply_btn.setEnabled(can and bool(self.reply_edit.toPlainText().strip()))

    def send_reply(self) -> None:
        t = self.thread
        text = self.reply_edit.toPlainText().strip()
        if t is None or not text:
            return
        self.reply_btn.setEnabled(False)

        def done(_rid: int) -> None:
            self.reply_edit.clear()
            self.open_thread(t.id)

        def fail(m: str) -> None:
            self._reply_check()
            self.reply_hint.setText(m)
            self.reply_hint.show()
        _bg(self, lambda: self.page.api().forum_reply(t.id, text), done, fail)

    def edit_thread(self, title: Optional[str] = None, body: Optional[str] = None, error: str = "") -> None:
        t = self.thread
        if t is None:
            return
        dlg = PostEditor(self, "Edit thread", title=t.title if title is None else title,
                         body=t.body if body is None else body, ok_text="Save", error=error)
        if not run_modal(dlg):
            return
        _cat, title, body = dlg.values()
        _bg(self, lambda: self.page.api().forum_edit_thread(t.id, title, body), lambda _r: self.open_thread(t.id),
            lambda m: self._post_failed(m, lambda: self.thread is not None and self.thread.id == t.id
                                              and self.edit_thread(title, body, m)))

    def delete_thread(self) -> None:
        t = self.thread
        if t is None or not confirm(self, "Delete this thread?", f"“{t.title}” and its replies will be removed.",
                                    "Delete", destructive=True):
            return

        def done(_r) -> None:
            self.thread = None
            self.back_to_threads()
        _bg(self, lambda: self.page.api().forum_delete_thread(t.id), done, lambda m: self.page.notice.show_msg(m, "warn"))

    def edit_reply(self, r: ForumReply, body: Optional[str] = None, error: str = "") -> None:
        dlg = PostEditor(self, "Edit reply", body=r.body if body is None else body, ok_text="Save", error=error)
        if not run_modal(dlg):
            return
        _c, _t, body = dlg.values()
        _bg(self, lambda: self.page.api().forum_edit_reply(r.id, body),
            lambda _r: self.thread and self.open_thread(self.thread.id),
            lambda m: self._post_failed(m, lambda: self.edit_reply(r, body, m)))

    def delete_reply(self, r: ForumReply) -> None:
        if not confirm(self, "Delete this reply?", "It will be removed from the thread.", "Delete", destructive=True):
            return
        _bg(self, lambda: self.page.api().forum_delete_reply(r.id),
            lambda _r: self.thread and self.open_thread(self.thread.id), lambda m: self.page.notice.show_msg(m, "warn"))

    def admin_set(self, field: str, value: bool) -> None:
        t = self.thread
        if t is None:
            return
        _bg(self, lambda: self.page.api().admin_forum_thread(t.id, **{field: value}), lambda _r: self.open_thread(t.id),
            lambda m: self.page.notice.show_msg(m, "warn"))

    def like(self, kind: str, item, on: bool, btn: HeartButton) -> None:
        if not self._member("like posts"):
            btn.set_state(btn.count, not on)
            return
        key = (kind, item.id)

        def targets() -> list[HeartButton]:
            # a reply, edit or Try again rebuilds the rows meanwhile (deleting the clicked button): answer the
            # hearts that show this post when the answer arrives
            return _hearts(self, key) or ([btn] if shiboken6.isValid(btn) else [])
        self._liking.add(key)
        for h in targets():
            h.setEnabled(False)

        def done(count: int) -> None:
            self._liking.discard(key)
            item.like_count, item.liked_by_me = count, on
            for x in [*self.threads, *self.replies, self.thread]:     # the rebuilt rows hold fresh copies
                if x is not None and isinstance(x, ForumReply) == (kind == "reply") and x.id == item.id:
                    x.like_count, x.liked_by_me = count, on
            for h in targets():
                h.setEnabled(True)
                h.set_state(count, on)

        def fail(msg: str) -> None:
            self._liking.discard(key)
            for h in targets():
                h.setEnabled(True)
                h.set_state(item.like_count, item.liked_by_me)
            self.page.notice.show_msg(msg, "warn")
        _bg(self, lambda: self.page.api().forum_like(kind, item.id, on), done, fail)
