"""Community → Chat: the global live chat (a Durable Object on pspurp.quire-studio.com, see ~/pspurp-community).

The WebSocket lives on its own QThread (``ChatConnection``): it reconnects by itself with a growing pause, pings
every 25 s, and only ever hands parsed JSON events to the UI thread. Messages are plain text; ``linkify`` escapes
everything and turns only https itch.io addresses into links, which are checked again before opening."""
from __future__ import annotations
from ..core.dates import mon

import json
import time
from datetime import datetime
from typing import Optional

import shiboken6
from PySide6.QtCore import QObject, QThread, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QNetworkRequest
from PySide6.QtWebSockets import QWebSocket
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout, QWidget)

from pspurp.core import community
from pspurp.core.community import ChatMessage

from . import theme
from .widgets import Chip, ToolIconButton, VScrollArea, button, confirm, muted_label, primary_button, subtitle_label

PING_MS = 25_000
DEAD_AFTER = 70          # seconds without anything from the server → reconnect
MAX_SHOWN = 600
SLOW_CHOICES = ((0, "Slow mode off"), (10, "Slow: 10 s"), (30, "Slow: 30 s"), (60, "Slow: 1 min"), (300, "Slow: 5 min"))

_LIVE: set["ChatConnection"] = set()      # running connections (kept alive until their thread has finished)


def open_itch_link(url: str) -> None:
    """Links in community text open only when they are https itch.io addresses."""
    if community.is_itch_url(url):
        QDesktopServices.openUrl(QUrl(url))


def shutdown_all(wait_ms: int = 1500) -> None:
    for c in list(_LIVE):
        c.close()
    for c in list(_LIVE):
        c.thread.wait(wait_ms)


class _Worker(QObject):
    event = Signal(object)          # dict from the server
    state = Signal(str, str)        # "connecting" | "online" | "offline", plain message

    def __init__(self, url: str, token: Optional[str]) -> None:
        super().__init__()
        self.url, self.token = url, token
        self.ws: Optional[QWebSocket] = None
        self.backoff = 1
        self.stopping = False
        self.last_seen = 0.0

    @Slot()
    def start(self) -> None:
        self.ws = QWebSocket("", parent=self)
        self.ws.connected.connect(self._connected)
        self.ws.disconnected.connect(self._disconnected)
        self.ws.textMessageReceived.connect(self._text)
        self.retry = QTimer(self)
        self.retry.setSingleShot(True)
        self.retry.timeout.connect(self._open)
        self.ping = QTimer(self)
        self.ping.setInterval(PING_MS)
        self.ping.timeout.connect(self._ping)
        self._open()

    def _open(self) -> None:
        if self.stopping or self.ws is None:
            return
        self.state.emit("connecting", "Connecting to the chat…")
        req = QNetworkRequest(QUrl(self.url))
        req.setRawHeader(b"User-Agent", b"PSPURP")
        if self.token:
            req.setRawHeader(b"Authorization", f"Bearer {self.token}".encode("ascii", "ignore"))
        self.ws.open(req)

    def _connected(self) -> None:
        self.backoff = 1
        self.last_seen = time.monotonic()
        self.ping.start()
        self.state.emit("online", "")

    def _disconnected(self) -> None:
        self.ping.stop()
        if self.stopping:
            return
        wait = self.backoff
        self.backoff = min(self.backoff * 2, 30)
        try:
            cc = self.ws.closeCode() if self.ws is not None else 0
            code = int(getattr(cc, "value", cc))
        except (TypeError, ValueError):
            code = 0
        if code == 4000:
            msg = "The chat was opened in another PSPURP window. Reconnecting…"
        elif code == 4003:
            msg = "You were signed out of the chat. Reconnecting…"
        else:
            msg = f"Can't reach the chat right now. Trying again in {wait} s…"
        self.state.emit("offline", msg)
        self.retry.start(wait * 1000)

    def _text(self, raw: str) -> None:
        self.last_seen = time.monotonic()
        try:
            d = json.loads(raw)
        except ValueError:
            return
        if isinstance(d, dict) and d.get("type") != "pong":
            self.event.emit(d)

    def _ping(self) -> None:
        if self.ws is None:
            return
        if time.monotonic() - self.last_seen > DEAD_AFTER:
            self.ws.abort()          # → disconnected → reconnect
            return
        self.ws.sendTextMessage('{"type":"ping"}')

    @Slot(str)
    def send(self, text: str) -> None:
        if self.ws is not None and self.ws.isValid():
            self.ws.sendTextMessage(text)
        else:
            self.event.emit({"type": "error", "code": "offline", "message": "The chat isn't connected right now.",
                             "nonce": (json.loads(text) or {}).get("nonce")})

    @Slot()
    def stop(self) -> None:
        self.stopping = True
        for t in (getattr(self, "retry", None), getattr(self, "ping", None)):
            if t is not None:
                t.stop()
        if self.ws is not None:
            self.ws.close()
            self.ws.flush()
        QThread.currentThread().quit()


class ChatConnection(QObject):
    """UI-thread handle of one chat WebSocket running on its own thread."""
    event = Signal(object)
    state = Signal(str, str)
    _send = Signal(str)
    _stop = Signal()

    def __init__(self, url: str, token: Optional[str]) -> None:
        super().__init__()
        self.thread = QThread()
        self.thread.setObjectName("pspurp-chat")
        self.worker = _Worker(url, token)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.start)
        self._send.connect(self.worker.send)
        self._stop.connect(self.worker.stop)
        self.worker.event.connect(self.event)
        self.worker.state.connect(self.state)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(lambda: _LIVE.discard(self))
        _LIVE.add(self)
        app = QApplication.instance()
        if app is not None and not getattr(app, "_pspurp_chat_hook", False):
            app.aboutToQuit.connect(shutdown_all)
            app._pspurp_chat_hook = True
        self.thread.start()

    def send(self, data: dict) -> None:
        self._send.emit(json.dumps(data))

    def close(self) -> None:
        self._stop.emit()


def _when(ts: int) -> str:
    d = datetime.fromtimestamp(ts)
    return d.strftime("%H:%M") if d.date() == datetime.now().date() else f"{d.day:02d} {mon(d)} {d:%H:%M}"


class MessageRow(QWidget):
    def __init__(self, view: "ChatView", m: ChatMessage, admin: bool) -> None:
        super().__init__()
        self.msg = m
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 3, 4, 3)
        lay.setSpacing(1)
        head = QHBoxLayout()
        head.setSpacing(8)
        name = QLabel(m.author.display_name)
        name.setTextFormat(Qt.TextFormat.PlainText)
        name.setStyleSheet(f"color: {theme.tokens().accent}; font-weight: bold;")
        name.setToolTip(m.author.username)
        head.addWidget(name)
        head.addWidget(muted_label(_when(m.created)))
        head.addStretch(1)
        if admin:
            rm = ToolIconButton("trash", "Delete this message (admin)")
            rm.clicked.connect(lambda: view.admin_delete(self.msg))
            head.addWidget(rm)
        lay.addLayout(head)
        self.text = QLabel(community.linkify(m.text))
        self.text.setTextFormat(Qt.TextFormat.RichText)
        self.text.setWordWrap(True)
        self.text.setOpenExternalLinks(False)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                          | Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.text.linkActivated.connect(open_itch_link)
        lay.addWidget(self.text)


class ChatView(QWidget):
    """Message list, online count, input box; admin: delete messages, slow mode."""

    def __init__(self, ctx, page) -> None:
        super().__init__()
        self.ctx, self.page = ctx, page
        self.conn: Optional[ChatConnection] = None
        self.token_used: Optional[str] = None
        self.rows: dict[int, MessageRow] = {}
        self.me: dict = {}
        self.more = False
        self.pending: dict[str, str] = {}
        self._nonce = 0
        self._state = "offline"
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.online = Chip("OFFLINE", "neutral")
        top.addWidget(self.online)
        self.slow_chip = Chip("", "warn")
        self.slow_chip.hide()
        top.addWidget(self.slow_chip)
        self.status = muted_label("")
        top.addWidget(self.status, 1)
        self.slow_box = QComboBox()
        for sec, text in SLOW_CHOICES:
            self.slow_box.addItem(text, sec)
        self.slow_box.setToolTip("Slow mode (admin): how often each person may send a message")
        self.slow_box.activated.connect(lambda i: self.admin_slow(int(self.slow_box.itemData(i))))
        self.slow_box.hide()
        top.addWidget(self.slow_box)
        lay.addLayout(top)

        self.host = QWidget()
        self.list = QVBoxLayout(self.host)
        self.list.setContentsMargins(0, 0, 6, 0)
        self.list.setSpacing(2)
        self.older = button("Load older messages", "back")
        self.older.clicked.connect(self.load_older)
        self.older.hide()
        self.list.addWidget(self.older, 0, Qt.AlignmentFlag.AlignHCenter)
        self.empty = subtitle_label("")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.list.addWidget(self.empty)
        self.list.addStretch(1)
        self.scroll = VScrollArea(self.host)
        lay.addWidget(self.scroll, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.input = QLineEdit()
        self.input.setMaxLength(community.CHAT_MAX)
        self.input.setPlaceholderText("Write a message…")
        self.input.returnPressed.connect(self.send)
        self.input.textChanged.connect(self._count)
        bottom.addWidget(self.input, 1)
        self.counter = muted_label("")
        bottom.addWidget(self.counter)
        self.send_btn = primary_button("Send", "send")
        self.send_btn.clicked.connect(self.send)
        bottom.addWidget(self.send_btn)
        lay.addLayout(bottom)
        # not signed in / not a member: the line + a button doing the step here (membership.py)
        from .membership import MembershipPrompt
        self.member = MembershipPrompt(ctx, "chat")
        lay.addWidget(self.member)
        ctx.community_changed.connect(self._update_input)
        ctx.itch_changed.connect(self._update_input)
        self.hint = muted_label("")
        self.hint.setWordWrap(True)
        lay.addWidget(self.hint)
        self._update_input()
        self._update_empty()

    # --- connection --------------------------------------------------------------
    def activate(self) -> None:
        """Connect once the Chat tab is first shown."""
        if self.conn is None:
            self.connect_chat()

    def connect_chat(self) -> None:
        self.disconnect_chat()
        api = self.page.api()
        self.token_used = api.token
        conn = ChatConnection(api.chat_url, api.token)
        conn.event.connect(self._event)
        conn.state.connect(self._conn_state)
        self.conn = conn
        # stop the thread when this view goes away (the connection object outlives it until the thread ends)
        self.destroyed.connect(conn.close)

    def disconnect_chat(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def identity_changed(self, force: bool = True) -> None:
        """Signed in / joined / left: reconnect so the server sees who we are now (``force=False``: only when the
        session token changed)."""
        if self.conn is not None and (force or self.token_used != self.page.api().token):
            self.connect_chat()

    def _conn_state(self, state: str, msg: str) -> None:
        if not shiboken6.isValid(self):
            return
        self._state = state
        self.status.setText(msg)
        if state != "online":
            self.online.set("OFFLINE" if state == "offline" else "…", "neutral")
        self._update_input()
        self._update_empty()

    # --- events ------------------------------------------------------------------
    def _event(self, d: dict) -> None:
        if not shiboken6.isValid(self):
            return
        t = d.get("type")
        if t == "hello":
            self.me = d.get("me") if isinstance(d.get("me"), dict) else {}
            self._set_online(int(d.get("online") or 0))
            self._set_slow(int(d.get("slow") or 0))
            self._clear()
            self.more = bool(d.get("more"))
            for x in d.get("messages") or []:
                if isinstance(x, dict):
                    self._add(ChatMessage.from_json(x))
            self.older.setVisible(self.more)
            self.slow_box.setVisible(bool(self.me.get("admin")))
            self.hint.setText("")
            self._update_input()
            self._update_empty()
            QTimer.singleShot(0, self._to_bottom)
        elif t == "message" and isinstance(d.get("message"), dict):
            at_bottom = self._near_bottom()
            self._add(ChatMessage.from_json(d["message"]))
            if at_bottom:
                QTimer.singleShot(0, self._to_bottom)
        elif t == "deleted":
            row = self.rows.pop(int(d.get("id") or 0), None)
            if row is not None:
                row.deleteLater()
                self._update_empty()
        elif t == "presence":
            self._set_online(int(d.get("online") or 0))
        elif t == "slow":
            self._set_slow(int(d.get("seconds") or 0))
        elif t == "ack":
            self.pending.pop(str(d.get("nonce") or ""), None)
            self.hint.setText("")
        elif t == "error":
            text = self.pending.pop(str(d.get("nonce") or ""), None)
            if text and not self.input.text():
                self.input.setText(text)
            self.hint.setText(str(d.get("message") or "The chat couldn't take that message."))

    def _set_online(self, n: int) -> None:
        self.online.set(f"● {n} ONLINE", "ok" if n else "neutral")

    def _set_slow(self, sec: int) -> None:
        self.slow_chip.setVisible(sec > 0)
        self.slow_chip.set(f"SLOW MODE {sec} S" if sec < 60 else f"SLOW MODE {sec // 60} MIN", "warn")
        i = self.slow_box.findData(sec)
        if i >= 0:
            self.slow_box.setCurrentIndex(i)

    def _update_empty(self) -> None:
        """The line in an empty list: what the chat is doing while it has no messages to show."""
        self.empty.setText({"online": "No messages yet. Say hi!", "connecting": "Connecting to the chat…"}
                           .get(self._state, "The chat isn't connected right now."))
        self.empty.setVisible(not self.rows)

    def _clear(self) -> None:
        for row in self.rows.values():
            row.deleteLater()
        self.rows.clear()

    def _add(self, m: ChatMessage, front: bool = False) -> None:
        if m.id in self.rows or not m.id:
            return
        row = MessageRow(self, m, bool(self.me.get("admin")))
        self.rows[m.id] = row
        if front:
            self.list.insertWidget(1, row)
        else:
            self.list.insertWidget(self.list.count() - 1, row)
        self._update_empty()
        while len(self.rows) > MAX_SHOWN:
            oldest = min(self.rows)
            self.rows.pop(oldest).deleteLater()
            self.more = True
            self.older.show()

    def _near_bottom(self) -> bool:
        bar = self.scroll.verticalScrollBar()
        return bar.value() >= bar.maximum() - 40

    def _to_bottom(self) -> None:
        if shiboken6.isValid(self):
            bar = self.scroll.verticalScrollBar()
            bar.setValue(bar.maximum())

    def message_texts(self) -> list[str]:
        return [self.rows[k].msg.text for k in sorted(self.rows)]

    # --- input -------------------------------------------------------------------
    def _count(self, text: str) -> None:
        n = len(text)
        self.counter.setText(f"{n}/{community.CHAT_MAX}" if n > community.CHAT_MAX - 100 else "")

    def _update_input(self) -> None:
        can = bool(self.me.get("can_post")) and self._state == "online"
        self.input.setEnabled(can)
        self.send_btn.setEnabled(can)
        from .membership import membership_text
        need = membership_text(self.ctx, "chat")
        member_line = self._state == "online" and not can and bool(need)
        self.member.refresh()
        self.member.setVisible(member_line)
        if self._state != "online":
            self.input.setPlaceholderText("The chat isn't connected right now.")
        elif member_line:
            self.input.setPlaceholderText(need)
        elif not can:
            self.input.setPlaceholderText("You can't post in the chat right now.")
        else:
            self.input.setPlaceholderText("Write a message… (plain text, itch.io links work)")

    def send(self) -> None:
        text = self.input.text().strip()
        if not text or self.conn is None or not self.send_btn.isEnabled():
            return
        self._nonce += 1
        nonce = f"n{self._nonce}"
        self.pending[nonce] = text
        self.conn.send({"type": "send", "text": text, "nonce": nonce})
        self.input.clear()

    # --- older pages, admin ----------------------------------------------------
    def load_older(self) -> None:
        before = min(self.rows) if self.rows else 0
        self.older.setEnabled(False)

        def done(res) -> None:
            msgs, more = res
            self.older.setEnabled(True)
            for m in reversed(msgs):
                self._add(m, front=True)
            self.more = more
            self.older.setVisible(more)

        def fail(msg: str) -> None:
            self.older.setEnabled(True)
            self.hint.setText(msg)
        from .community_page import _bg
        _bg(self, lambda: self.page.api().chat_history(before=before, limit=50), done, fail)

    def admin_delete(self, m: ChatMessage) -> None:
        if not confirm(self, "Delete this message?", f"“{m.text[:120]}” by {m.author.display_name} will be removed "
                       "for everyone.", "Delete", destructive=True):
            return
        from .community_page import _bg
        _bg(self, lambda: self.page.api().admin_chat_delete(m.id), lambda _r: None, self.hint.setText)

    def admin_slow(self, seconds: int) -> None:
        from .community_page import _bg
        _bg(self, lambda: self.page.api().admin_chat_slow(seconds), lambda _r: None, self.hint.setText)
