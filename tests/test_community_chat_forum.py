"""Community chat (WebSocket on its own thread, against a local fake QWebSocketServer) and forum (fake HTTP server):
core client, plain-text safety, and the Chat / Forum tabs offscreen."""
import json
import os
import time

import pytest

from pspurp.core import community
from test_community import ITCH_TOKEN, FakeServer, client, ctx, home  # noqa: F401 - fixtures

pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class ForumServer(FakeServer):
    """FakeServer + the forum and chat-history endpoints."""

    def __init__(self):
        super().__init__()
        now = int(time.time())
        self.cats = [{"id": 1, "name": "Help", "description": "Questions", "thread_count": 1, "last_activity": now},
                     {"id": 2, "name": "Showcase", "description": "Show it", "thread_count": 0, "last_activity": 0}]
        self.threads = {10: {"id": 10, "category_id": 1, "category_name": "Help", "title": "Sync stops at 40%",
                             "body": "Help!\nSee https://cosh03.itch.io/pspurp <script>x</script>",
                             "author": {"username": "alice", "display_name": "Alice"}, "created": now - 60,
                             "edited": 0, "last_activity": now - 60, "reply_count": 1, "like_count": 2,
                             "liked_by_me": False, "pinned": True, "locked": False, "mine": False,
                             "can_edit": False, "edit_until": 0}}
        self.replies = {10: [{"id": 100, "thread_id": 10, "body": "Try another cable.",
                              "author": {"username": "bob", "display_name": "Bob"}, "created": now - 30, "edited": 0,
                              "like_count": 0, "liked_by_me": False, "mine": False, "can_edit": False,
                              "edit_until": 0}]}
        self.admin_patches = []
        self.refuse = ""   # set: new threads and edits are refused with this message (rate limit)
        self.history = [{"id": i, "user": {"username": "old", "display_name": "Old"}, "text": f"old {i}",
                         "created": now - 1000 + i} for i in range(1, 4)]

    def __call__(self, method, url, headers, data):
        if self.offline:
            raise OSError("no network")
        path = url.split("pspurp.test", 1)[1]
        body = json.loads(data) if data else None
        authed = headers.get("Authorization") == "Bearer v1.session"

        def ok(d, status=200):
            self.calls.append((method, path, headers.get("Authorization", ""), body))
            return status, json.dumps(d).encode()
        if path == "/forum/categories":
            return ok({"items": self.cats})
        if path.startswith("/forum/threads?"):
            cat = int(path.split("category=")[1].split("&")[0])
            items = [dict(t, excerpt=t["body"][:200]) for t in self.threads.values() if t["category_id"] == cat]
            return ok({"items": items, "more": False})
        if path.startswith("/chat/history"):
            return ok({"messages": self.history, "more": False})
        if path.startswith("/forum/") or path.startswith("/admin/forum/") or path.startswith("/admin/chat"):
            if not authed:
                return 401, json.dumps({"error": "signed_out", "message": "Please sign in with itch.io first."}).encode()
            if self.refuse and (method == "PATCH" or (method == "POST" and path == "/forum/threads")):
                return 429, json.dumps({"error": "rate_limited", "message": self.refuse}).encode()
            parts = path.split("?")[0].split("/")
            if path.startswith("/forum/threads/") and method == "GET":
                t = self.threads[int(parts[3])]
                return ok({"thread": t, "replies": self.replies.get(t["id"], []), "more": False})
            if path == "/forum/threads" and method == "POST":
                tid = max(self.threads) + 1
                now = int(time.time())
                self.threads[tid] = {**self.threads[10], "id": tid, "category_id": body["category_id"],
                                     "title": body["title"], "body": body["body"], "pinned": False, "mine": True,
                                     "can_edit": True, "edit_until": now + 900, "reply_count": 0, "like_count": 0,
                                     "author": {"username": "cosh03", "display_name": "cosh"}}
                return ok({"id": tid}, 201)
            if path.endswith("/replies") and method == "POST":
                tid = int(parts[3])
                self.replies.setdefault(tid, []).append({
                    "id": 200 + len(self.replies[tid]), "thread_id": tid, "body": body["body"],
                    "author": {"username": "cosh03", "display_name": "cosh"}, "created": int(time.time()),
                    "edited": 0, "like_count": 0, "liked_by_me": False, "mine": True, "can_edit": True,
                    "edit_until": int(time.time()) + 900})
                self.threads[tid]["reply_count"] += 1
                return ok({"id": 200}, 201)
            if path.endswith("/like"):
                on = method == "POST"
                t = self.threads[int(parts[3])] if parts[2] == "threads" else next(
                    r for rs in self.replies.values() for r in rs if r["id"] == int(parts[3]))
                if on != t["liked_by_me"]:
                    t["like_count"] += 1 if on else -1
                t["liked_by_me"] = on
                return ok({"liked": on, "like_count": t["like_count"]})
            if path.startswith("/admin/forum/threads/") and method == "PATCH":
                self.admin_patches.append(body)
                self.threads[int(parts[4])].update(body)
                return ok({"ok": True})
            if path.startswith("/admin/chat/"):
                return ok({"ok": True, "slow": (body or {}).get("seconds", 0)})
        return super().__call__(method, url, headers, data)


@pytest.fixture
def server():
    return ForumServer()


# ---------------------------------------------------------------- core
def test_linkify_is_plain_text_with_only_itch_links():
    out = community.linkify('<img src=x onerror=alert(1)> & "q"\nhttps://a.itch.io/game. '
                            'https://evil.example/itch.io https://itch.io.evil.com/x javascript:alert(1)')
    assert "<img" not in out and "&lt;img" in out and "&amp;" in out and "&quot;q&quot;" in out
    assert '<a href="https://a.itch.io/game">https://a.itch.io/game</a>.' in out
    assert out.count("<a ") == 1 and "<br>" in out
    assert community.is_itch_url("https://x.itch.io/y") and not community.is_itch_url("https://itch.io.evil.com/")
    assert not community.is_itch_url("http://x.itch.io/") and not community.is_itch_url("javascript:alert(1)")
    assert community.chat_url("https://pspurp.quire-studio.com") == "wss://pspurp.quire-studio.com/chat/ws"


def test_forum_client_calls(home, server):
    c = client(server, "v1.session")
    cats = c.forum_categories()
    assert [k.name for k in cats] == ["Help", "Showcase"]
    threads, more = c.forum_threads(1, "liked")
    assert threads[0].pinned and threads[0].author.display_name == "Alice" and not more
    t, replies, _ = c.forum_thread(10)
    assert t.body.startswith("Help!") and replies[0].body == "Try another cable."
    tid = c.forum_new_thread(2, "My setup", "Look")
    assert c.forum_thread(tid)[0].title == "My setup"
    assert c.forum_like("thread", 10, True) == 3
    msgs, _ = c.chat_history(before=50)
    assert [m.text for m in msgs] == ["old 1", "old 2", "old 3"]
    server.offline = True
    with pytest.raises(community.CommunityError, match="internet"):
        c.forum_categories()


# ---------------------------------------------------------------- fake chat server (real WebSockets on localhost)
class FakeChat:
    def __init__(self, can_post=True, admin=False):
        from PySide6.QtNetwork import QHostAddress
        from PySide6.QtWebSockets import QWebSocketServer
        self.srv = QWebSocketServer("fake-chat", QWebSocketServer.SslMode.NonSecureMode)
        assert self.srv.listen(QHostAddress.SpecialAddress.LocalHost, 0)
        self.srv.newConnection.connect(self._new)
        self.clients, self.got, self.auth = [], [], []
        self.can_post, self.admin, self.next_id = can_post, admin, 50
        self.messages = [{"id": 1, "user": {"username": "alice", "display_name": "Alice"},
                          "text": "hi <b>all</b> https://alice.itch.io/game", "created": int(time.time())}]

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.srv.serverPort()}"

    def _new(self):
        ws = self.srv.nextPendingConnection()
        self.auth.append(bytes(ws.request().rawHeader("Authorization")).decode())
        self.clients.append(ws)
        ws.textMessageReceived.connect(lambda raw, w=ws: self._text(w, raw))
        ws.sendTextMessage(json.dumps({"type": "hello", "me": {"username": "cosh03", "can_post": self.can_post,
                                                               "admin": self.admin},
                                       "online": len(self.clients), "slow": 0, "messages": self.messages,
                                       "more": True}))

    def _text(self, ws, raw):
        d = json.loads(raw)
        self.got.append(d)
        if d["type"] == "ping":
            ws.sendTextMessage('{"type":"pong"}')
        elif d["type"] == "send":
            if d["text"] == "too fast":
                ws.sendTextMessage(json.dumps({"type": "error", "code": "rate_limited", "nonce": d["nonce"],
                                               "message": "You're sending messages too fast. Wait a few seconds."}))
                return
            self.next_id += 1
            ws.sendTextMessage(json.dumps({"type": "ack", "nonce": d["nonce"], "id": self.next_id}))
            self.broadcast({"type": "message", "message": {"id": self.next_id, "user": {"username": "cosh03",
                            "display_name": "cosh"}, "text": d["text"], "created": int(time.time())}})

    def broadcast(self, d):
        for w in self.clients:
            if w.isValid():
                w.sendTextMessage(json.dumps(d))

    def drop_all(self):
        for w in self.clients:
            w.close()
        self.clients = []

    def stop(self):
        self.drop_all()
        self.srv.close()


@pytest.fixture
def page(ctx, qtbot):
    from pspurp.ui.community_page import CommunityPage
    p = CommunityPage(ctx)
    qtbot.addWidget(p)
    p.resize(1100, 760)
    p.show()
    yield p
    p.chat.disconnect_chat()
    from pspurp.ui import chat_view
    qtbot.waitUntil(lambda: not chat_view._LIVE, timeout=5000)


def test_chat_tab_connects_shows_sends_and_reconnects(page, ctx, server, qtbot):
    from pspurp.ui.chat_view import MessageRow
    fake = FakeChat()
    ctx.community.token = "v1.session"
    ctx.community.chat_url = fake.url
    page.set_section("chat")
    chat = page.chat
    qtbot.waitUntil(lambda: bool(chat.rows), timeout=5000)
    assert fake.auth[-1] == "Bearer v1.session"
    row = page.findChildren(MessageRow)[0]
    assert "&lt;b&gt;all&lt;/b&gt;" in row.text.text() and '<a href="https://alice.itch.io/game">' in row.text.text()
    assert row.text.textFormat().name == "RichText" and not row.text.openExternalLinks()
    assert "1 ONLINE" in chat.online.text() and chat.older.isVisible() and chat.input.isEnabled()
    # send → ack + broadcast
    chat.input.setText("hello from the test")
    chat.send_btn.click()
    qtbot.waitUntil(lambda: "hello from the test" in chat.message_texts(), timeout=5000)
    assert fake.got[-1]["type"] == "send" and chat.input.text() == "" and not chat.pending
    # a refused message comes back into the input with the server's reason
    chat.input.setText("too fast")
    chat.send()
    qtbot.waitUntil(lambda: "too fast" in chat.hint.text(), timeout=5000)
    assert chat.input.text() == "too fast"
    # presence, admin delete broadcast, slow mode
    fake.broadcast({"type": "presence", "online": 7})
    fake.broadcast({"type": "deleted", "id": 1})
    fake.broadcast({"type": "slow", "seconds": 30})
    qtbot.waitUntil(lambda: "7 ONLINE" in chat.online.text() and 1 not in chat.rows and chat.slow_chip.isVisible(),
                    timeout=5000)
    # older page from /chat/history
    chat.older.click()
    qtbot.waitUntil(lambda: "old 1" in chat.message_texts(), timeout=5000)
    assert chat.message_texts()[0] == "old 1"
    # the server goes away: friendly line, input off, then it reconnects by itself
    fake.drop_all()
    qtbot.waitUntil(lambda: "Trying again" in chat.status.text() or "Reconnecting" in chat.status.text(), timeout=5000)
    assert not chat.input.isEnabled()
    qtbot.waitUntil(lambda: len(fake.clients) == 1 and chat.input.isEnabled(), timeout=8000)
    fake.stop()


def test_chat_read_only_and_offline(page, ctx, qtbot):
    fake = FakeChat(can_post=False)
    ctx.community.chat_url = fake.url
    page.set_section("chat")
    chat = page.chat
    qtbot.waitUntil(lambda: bool(chat.rows), timeout=5000)
    assert not chat.input.isEnabled() and "Join the community" in chat.input.placeholderText()
    assert not chat.slow_box.isVisible()
    fake.stop()
    # nothing listening at all: never blocks, says so
    from PySide6.QtNetwork import QHostAddress, QTcpServer
    probe = QTcpServer()
    probe.listen(QHostAddress.SpecialAddress.LocalHost, 0)
    port = probe.serverPort()
    probe.close()
    ctx.community.chat_url = f"ws://127.0.0.1:{port}"
    chat.connect_chat()
    qtbot.waitUntil(lambda: "Can't reach the chat" in chat.status.text(), timeout=8000)
    assert "OFFLINE" in chat.online.text()


def test_chat_empty_line_follows_the_connection_and_comes_back(page, qtbot):
    chat = page.chat
    assert not chat.empty.isHidden() and "isn't connected" in chat.empty.text()
    chat._conn_state("connecting", "Connecting to the chat…")
    assert chat.empty.text() == "Connecting to the chat…"
    chat._conn_state("online", "")
    chat._event({"type": "hello", "me": {}, "online": 1, "messages": []})
    assert not chat.empty.isHidden() and chat.empty.text() == "No messages yet. Say hi!"
    msg = {"id": 5, "user": {"username": "a", "display_name": "A"}, "text": "hi", "created": int(time.time())}
    chat._event({"type": "message", "message": msg})
    assert chat.empty.isHidden()
    chat._event({"type": "deleted", "id": 5})          # the last message went: the empty line is back
    assert not chat.empty.isHidden()
    chat._event({"type": "hello", "me": {}, "online": 1, "messages": [msg]})
    assert chat.empty.isHidden()
    chat._event({"type": "hello", "me": {}, "online": 1, "messages": []})   # a reconnect with nothing to show
    assert not chat.empty.isHidden()
    chat._conn_state("offline", "Can't reach the chat.")
    assert "isn't connected" in chat.empty.text()


def test_chat_admin_tools(page, ctx, server, qtbot, monkeypatch):
    from pspurp.ui import chat_view
    from pspurp.ui.chat_view import MessageRow
    fake = FakeChat(admin=True)
    ctx.community.token = "v1.session"
    ctx.community.chat_url = fake.url
    page.set_section("chat")
    qtbot.waitUntil(lambda: bool(page.chat.rows), timeout=5000)
    assert page.chat.slow_box.isVisible()
    monkeypatch.setattr(chat_view, "confirm", lambda *a, **k: True)
    row = page.findChildren(MessageRow)[0]
    page.chat.admin_delete(row.msg)
    qtbot.waitUntil(lambda: any(c[0] == "DELETE" and c[1] == "/admin/chat/1" for c in server.calls), timeout=5000)
    page.chat.admin_slow(30)
    qtbot.waitUntil(lambda: any(c[1] == "/admin/chat/slow" and c[3] == {"seconds": 30} for c in server.calls),
                    timeout=5000)
    fake.stop()


def test_forum_tab_browse_read_reply_like(page, ctx, server, qtbot, monkeypatch):
    from pspurp.ui import forum_view
    from pspurp.ui.forum_view import CategoryRow, ReplyRow, ThreadRow
    server.joined = True
    qtbot.waitUntil(lambda: getattr(ctx, "community_me", None) is not None, timeout=5000)
    ctx.community_me = community.Me(7, "cosh03", "cosh", True, False)
    page.set_section("forum")
    fv = page.forum
    qtbot.waitUntil(lambda: len(page.findChildren(CategoryRow)) == 2, timeout=5000)
    page.findChildren(CategoryRow)[0].open_btn.click()
    qtbot.waitUntil(lambda: bool(page.findChildren(ThreadRow)), timeout=5000)
    tr = page.findChildren(ThreadRow)[0]
    assert tr.thread.pinned and fv.stack.currentIndex() == 1
    fv.set_sort("liked")
    qtbot.waitUntil(lambda: any("sort=liked" in c[1] for c in server.calls), timeout=5000)
    fv.open_thread(10)
    qtbot.waitUntil(lambda: fv.stack.currentIndex() == 2 and bool(page.findChildren(ReplyRow)), timeout=5000)
    body = fv.v_body.text()
    assert "&lt;script&gt;" in body and "<script>" not in body and '<a href="https://cosh03.itch.io/pspurp">' in body
    assert fv.v_title.text() == "Sync stops at 40%" and fv.v_pinned.isVisible()
    assert not fv.pin_btn.isVisible() and not fv.edit_btn.isVisible()     # not admin, not mine
    # like the thread, reply
    fv.v_heart.click()
    qtbot.waitUntil(lambda: fv.v_heart.text() == "3", timeout=5000)
    fv.reply_edit.setPlainText("Thanks, that worked.")
    assert fv.reply_btn.isEnabled()
    fv.reply_btn.click()
    qtbot.waitUntil(lambda: len(page.findChildren(ReplyRow)) == 2, timeout=5000)
    mine = [r for r in page.findChildren(ReplyRow) if r.reply.mine][0]
    assert mine.text.text() == "Thanks, that worked." and fv.reply_edit.toPlainText() == ""
    # new thread through the editor
    def fake_exec(dlg):
        dlg.category.setCurrentIndex(1)
        dlg.title.setText("My PSP setup")
        dlg.body.setPlainText("Pictures soon.")
        assert dlg.ok.isEnabled()
        return True
    monkeypatch.setattr(forum_view.PostEditor, "exec", fake_exec)
    fv.new_thread()
    qtbot.waitUntil(lambda: fv.thread is not None and fv.thread.title == "My PSP setup", timeout=5000)
    assert fv.edit_btn.isVisible() and fv.del_btn.isVisible()
    assert any(c[1] == "/forum/threads" and c[3]["category_id"] == 2 for c in server.calls)


def test_forum_like_answer_reaches_replies_rebuilt_meanwhile(page, ctx, server, qtbot):
    """The replies are rebuilt (a reply, an edit, Try again) while a ♥ is on its way: the new row gets the count,
    the deleted button is never touched."""
    import shiboken6
    from pspurp.ui.forum_view import ReplyRow
    server.joined = True
    qtbot.waitUntil(lambda: getattr(ctx, "community_me", None) is not None, timeout=5000)
    ctx.community_me = community.Me(7, "cosh03", "cosh", True, False)
    page.set_section("forum")
    fv = page.forum
    fv.open_thread(10)
    qtbot.waitUntil(lambda: bool(page.findChildren(ReplyRow)), timeout=5000)
    old = page.findChildren(ReplyRow)[0]
    old.heart.click()
    assert not old.heart.isEnabled()
    fv._fill_replies()
    new = [r for r in page.findChildren(ReplyRow) if r is not old][0]
    assert not new.heart.isEnabled()                     # still on its way: no second request from the new row
    qtbot.waitUntil(lambda: not shiboken6.isValid(old), timeout=5000)
    qtbot.waitUntil(lambda: new.heart.text() == "1", timeout=5000)
    assert new.heart.isChecked() and new.heart.isEnabled() and fv.replies[0].liked_by_me
    fv._fill_replies()                                   # later rebuilds keep the count
    qtbot.waitUntil(lambda: not shiboken6.isValid(new), timeout=5000)
    assert page.findChildren(ReplyRow)[0].heart.text() == "1"


def test_forum_failed_post_or_edit_reopens_the_editor_with_the_text(page, ctx, server, qtbot, monkeypatch):
    """A refused new thread / edit gives the text back: the editor reopens with it and says why."""
    from pspurp.ui import forum_view
    from pspurp.ui.forum_view import CategoryRow, ReplyRow
    server.joined = True
    qtbot.waitUntil(lambda: getattr(ctx, "community_me", None) is not None, timeout=5000)
    ctx.community_me = community.Me(7, "cosh03", "cosh", True, False)
    page.set_section("forum")
    fv = page.forum
    qtbot.waitUntil(lambda: len(page.findChildren(CategoryRow)) == 2, timeout=5000)
    server.refuse = "Slow down a little: try again in a minute."
    opened = []

    def fake_exec(dlg):
        opened.append((dlg.values(), dlg.error.text(), dlg.error.isVisibleTo(dlg)))
        if len(opened) == 1:
            dlg.category.setCurrentIndex(1)
            dlg.title.setText("My PSP setup")
            dlg.body.setPlainText("Pictures soon.")
            return True
        return False
    monkeypatch.setattr(forum_view.PostEditor, "exec", fake_exec)
    fv.new_thread()
    qtbot.waitUntil(lambda: len(opened) == 2, timeout=5000)
    assert opened[0][1:] == ("", False)
    assert opened[1] == ((2, "My PSP setup", "Pictures soon."), server.refuse, True)
    assert server.refuse in page.notice.text.text()
    # editing a reply
    fv.open_thread(10)
    qtbot.waitUntil(lambda: bool(page.findChildren(ReplyRow)), timeout=5000)
    opened.clear()

    def edit_exec(dlg):
        opened.append((dlg.values(), dlg.error.text()))
        if len(opened) == 1:
            dlg.body.setPlainText("Try another cable, a short one.")
            return True
        return False
    monkeypatch.setattr(forum_view.PostEditor, "exec", edit_exec)
    fv.edit_reply(page.findChildren(ReplyRow)[0].reply)
    qtbot.waitUntil(lambda: len(opened) == 2, timeout=5000)
    assert opened[1] == ((0, "", "Try another cable, a short one."), server.refuse)


def test_forum_admin_and_locked_and_not_joined(page, ctx, server, qtbot):
    from pspurp.ui.forum_view import CategoryRow
    page.set_section("forum")
    fv = page.forum
    qtbot.waitUntil(lambda: bool(page.findChildren(CategoryRow)), timeout=5000)
    # not joined: can read, can't reply or like
    fv.open_thread(10)
    qtbot.waitUntil(lambda: fv.stack.currentIndex() == 2, timeout=5000)
    # one membership line with a button doing the step there, not "(button above)"
    assert not fv.reply_btn.isEnabled() and not fv.reply_member.isHidden()
    assert fv.reply_member.text.text() == "Join the community to reply."
    assert fv.reply_member.action.text() == "Join the community" and fv.reply_member.action.isVisibleTo(fv)
    fv.v_heart.click()
    assert not fv.v_heart.isChecked() and page.notice.text.text() == "Join the community to like posts."
    assert page.notice.step.text() == "Join the community" and not page.notice.step.isHidden()
    # admin: pin / lock
    server.joined = server.admin = True
    ctx.community_me = community.Me(7, "cosh03", "cosh", True, True)
    fv.open_thread(10)
    qtbot.waitUntil(lambda: fv.pin_btn.isVisible(), timeout=5000)
    assert fv.pin_btn.text() == "Unpin"
    fv.lock_btn.click()
    qtbot.waitUntil(lambda: fv.v_locked.isVisible(), timeout=5000)
    assert server.admin_patches[-1] == {"locked": True} and fv.reply_btn.isEnabled() is False
    # locked for a normal member
    ctx.community_me = community.Me(7, "cosh03", "cosh", True, False)
    fv._reply_check()
    assert "locked" in fv.reply_hint.text()


def test_forum_offline_is_friendly(page, ctx, server, qtbot):
    server.offline = True
    page.set_section("forum")
    qtbot.waitUntil(lambda: page.notice.isVisible() and "internet" in page.notice.text.text(), timeout=5000)
    server.offline = False
    page.notice.retry.click()
    from pspurp.ui.forum_view import CategoryRow
    qtbot.waitUntil(lambda: bool(page.findChildren(CategoryRow)), timeout=5000)
