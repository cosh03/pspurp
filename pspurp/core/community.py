"""PSPURP community backend client (https://pspurp.quire-studio.com, repo ~/pspurp-community). No Qt.

Sign-in: the player's itch.io token is sent once to ``POST /auth/itch``; the server asks itch.io who it belongs to,
forgets it and hands back its own session token, stored like the itch token (``community-token.json``, 0600).
The itch username only becomes public after an explicit ``join()``.

Every call raises :class:`CommunityError` with a plain message (offline, server trouble, rate limits, …); the UI
runs them on worker threads and never blocks on them.
"""
from __future__ import annotations

import html
import json
import os
import platform
import re
import stat
import sys
import urllib.error
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import paths
from .errors import PSPURPError
from .lists import GameList, GameRef

BASE_URL = os.environ.get("PSPURP_COMMUNITY_URL", "https://pspurp.quire-studio.com").rstrip("/")
OFFLINE_MSG = "Can't reach the PSPURP community right now. Check your internet connection and try again."
MAX_REPORT_BYTES = 200 * 1024
SORTS = ("liked", "new", "trending")
STATUS_NAMES = {"planned": "Planned", "in_progress": "In progress", "done": "Done"}
CHAT_MAX = 500
FORUM_TITLE_MAX = 120
FORUM_BODY_MAX = 5000
FORUM_SORTS = (("activity", "Latest activity"), ("liked", "Most liked"), ("new", "New"))
EDIT_WINDOW = 15 * 60

# transport(method, url, headers, data) -> (status, body bytes); raises OSError when offline
Transport = Callable[[str, str, dict, Optional[bytes]], tuple[int, bytes]]


class CommunityError(PSPURPError):
    def __init__(self, message: str, code: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def signed_out(self) -> bool:
        return self.status == 401


def urllib_transport(method: str, url: str, headers: dict, data: Optional[bytes]) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# ------------------------------------------------------------------ session token storage
def token_file() -> Path:
    return paths.app_data_dir() / "community-token.json"


def save_token(token: str) -> None:
    f = token_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"session": token}, fh)
    if sys.platform != "win32":
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, f)


def load_token() -> Optional[str]:
    try:
        data = json.loads(token_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tok = data.get("session") if isinstance(data, dict) else None
    return str(tok) if tok else None


def delete_token() -> None:
    try:
        token_file().unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ data
@dataclass
class Me:
    id: int
    username: str
    display_name: str
    joined: bool
    admin: bool
    can_publish_after: int = 0

    @classmethod
    def from_json(cls, d: dict) -> "Me":
        u = d.get("user") or {}
        return cls(int(u.get("id") or 0), str(u.get("username") or ""), str(u.get("display_name") or ""),
                   bool(d.get("joined")), bool(d.get("admin")), int(d.get("can_publish_after") or 0))


@dataclass
class SharedList:
    id: str
    name: str
    description: str
    owner: str
    owner_name: str
    game_count: int
    like_count: int
    liked_by_me: bool
    covers: list[str] = field(default_factory=list)
    games: list[GameRef] = field(default_factory=list)
    updated: int = 0
    liked_at: int = 0
    preview: list[GameRef] = field(default_factory=list)   # first games (browse view: tile pictures)

    @property
    def first_games(self) -> list[GameRef]:
        """The games a list tile shows: the full list when loaded, else the browse preview."""
        return self.games or self.preview

    @classmethod
    def from_json(cls, d: dict) -> "SharedList":
        o = d.get("owner") or {}
        def refs(items) -> list[GameRef]:
            return [GameRef(itch_game_id=g.get("itch_game_id") or 0, itch_url=g.get("itch_url") or "",
                            title=g.get("title") or "", cover_url=g.get("cover_url") or "")
                    for g in items or [] if isinstance(g, dict)]
        sl = cls(str(d.get("id") or ""), str(d.get("name") or ""), str(d.get("description") or ""),
                 str(o.get("username") or ""), str(o.get("display_name") or o.get("username") or ""),
                 int(d.get("game_count") or 0), int(d.get("like_count") or 0), bool(d.get("liked_by_me")),
                 [c for c in d.get("covers") or [] if isinstance(c, str)], refs(d.get("games")),
                 int(d.get("updated") or 0))
        sl.preview = refs(d.get("preview"))
        return sl


@dataclass
class PublicPreset:
    """A controls preset shared for one itch.io game (controls stage 5)."""
    id: str
    name: str
    description: str
    engine: str
    controls: dict
    use_count: int
    author: str
    author_name: str
    itch_game_id: int = 0
    itch_url: str = ""
    mine: bool = False
    used_by_me: bool = False
    hidden: bool = False
    updated: int = 0

    @property
    def used_text(self) -> str:
        n = self.use_count
        return "Not used yet" if n == 0 else f"Used by {n} player" + ("" if n == 1 else "s")

    @classmethod
    def from_json(cls, d: dict) -> "PublicPreset":
        a = d.get("author") or {}
        return cls(str(d.get("id") or ""), str(d.get("name") or ""), str(d.get("description") or ""),
                   str(d.get("engine") or ""), d.get("controls") if isinstance(d.get("controls"), dict) else {},
                   int(d.get("use_count") or 0), str(a.get("username") or ""),
                   str(a.get("display_name") or a.get("username") or ""), int(d.get("itch_game_id") or 0),
                   str(d.get("itch_url") or ""), bool(d.get("mine")), bool(d.get("used_by_me")),
                   bool(d.get("hidden")), int(d.get("updated") or 0))


PRESETS_CACHE_S = 300   # a game's public presets are fetched again after five minutes (or after a change)


@dataclass
class RoadmapItem:
    id: int
    title: str
    description: str
    status: str
    like_count: int
    liked_by_me: bool

    @property
    def status_name(self) -> str:
        return STATUS_NAMES.get(self.status, self.status)

    @classmethod
    def from_json(cls, d: dict) -> "RoadmapItem":
        return cls(int(d.get("id") or 0), str(d.get("title") or ""), str(d.get("description") or ""),
                   str(d.get("status") or "planned"), int(d.get("like_count") or 0), bool(d.get("liked_by_me")))


@dataclass
class Author:
    username: str
    display_name: str

    @classmethod
    def from_json(cls, d: object) -> "Author":
        d = d if isinstance(d, dict) else {}
        return cls(str(d.get("username") or ""), str(d.get("display_name") or d.get("username") or "Someone"))


@dataclass
class ChatMessage:
    id: int
    author: Author
    text: str
    created: int

    @classmethod
    def from_json(cls, d: dict) -> "ChatMessage":
        return cls(int(d.get("id") or 0), Author.from_json(d.get("user")), str(d.get("text") or ""),
                   int(d.get("created") or 0))


@dataclass
class ForumCategory:
    id: int
    name: str
    description: str
    thread_count: int = 0
    last_activity: int = 0

    @classmethod
    def from_json(cls, d: dict) -> "ForumCategory":
        return cls(int(d.get("id") or 0), str(d.get("name") or ""), str(d.get("description") or ""),
                   int(d.get("thread_count") or 0), int(d.get("last_activity") or 0))


@dataclass
class ForumThread:
    id: int
    category_id: int
    category_name: str
    title: str
    author: Author
    created: int
    last_activity: int
    reply_count: int
    like_count: int
    liked_by_me: bool
    pinned: bool
    locked: bool
    mine: bool = False
    excerpt: str = ""
    body: str = ""
    edited: int = 0
    can_edit: bool = False
    edit_until: int = 0

    @classmethod
    def from_json(cls, d: dict) -> "ForumThread":
        return cls(int(d.get("id") or 0), int(d.get("category_id") or 0), str(d.get("category_name") or ""),
                   str(d.get("title") or ""), Author.from_json(d.get("author")), int(d.get("created") or 0),
                   int(d.get("last_activity") or 0), int(d.get("reply_count") or 0), int(d.get("like_count") or 0),
                   bool(d.get("liked_by_me")), bool(d.get("pinned")), bool(d.get("locked")), bool(d.get("mine")),
                   str(d.get("excerpt") or ""), str(d.get("body") or ""), int(d.get("edited") or 0),
                   bool(d.get("can_edit")), int(d.get("edit_until") or 0))


@dataclass
class ForumReply:
    id: int
    thread_id: int
    body: str
    author: Author
    created: int
    edited: int
    like_count: int
    liked_by_me: bool
    mine: bool = False
    can_edit: bool = False
    edit_until: int = 0

    @classmethod
    def from_json(cls, d: dict) -> "ForumReply":
        return cls(int(d.get("id") or 0), int(d.get("thread_id") or 0), str(d.get("body") or ""),
                   Author.from_json(d.get("author")), int(d.get("created") or 0), int(d.get("edited") or 0),
                   int(d.get("like_count") or 0), bool(d.get("liked_by_me")), bool(d.get("mine")),
                   bool(d.get("can_edit")), int(d.get("edit_until") or 0))


# ------------------------------------------------------------------ plain text → safe rich text
ITCH_URL = re.compile(r"https://(?:[a-z0-9-]+\.)*itch\.io(?![a-z0-9-]|\.[a-z0-9])(?:/[^\s<>\"'`]*)?", re.IGNORECASE)


def is_itch_url(url: str) -> bool:
    m = re.fullmatch(r"https://((?:[a-z0-9-]+\.)*itch\.io)(?:/[^\s<>\"'`]*)?", url, re.IGNORECASE)
    return bool(m)


def linkify(text: str) -> str:
    """Community text is plain text: everything is HTML-escaped, newlines become <br>, and only https itch.io
    addresses become links (re-checked on click). Nothing the author wrote is ever interpreted as markup."""
    out, pos = [], 0
    for m in ITCH_URL.finditer(text):
        url = m.group(0).rstrip(".,;:!?)]}")
        out.append(html.escape(text[pos:m.start()]))
        out.append(f'<a href="{html.escape(url, quote=True)}">{html.escape(url)}</a>')
        pos = m.start() + len(url)
    out.append(html.escape(text[pos:]))
    return "".join(out).replace("\n", "<br>")


def chat_url(base_url: str) -> str:
    return re.sub(r"^http", "ws", base_url) + "/chat/ws"


def publishable_games(gl: GameList) -> list[dict]:
    """The list's games other PCs can find (an itch.io page or id), in the server's shape."""
    return [{"itch_game_id": g.itch_game_id, "itch_url": g.itch_url, "title": g.title[:200], "cover_url": g.cover_url}
            for g in gl.games if g.publishable][:200]


COVER_LOOKUPS_PER_PUBLISH = 60


def fill_covers(games: list[dict], lookup: Optional[Callable[[str], str]] = None,
                limit: int = COVER_LOOKUPS_PER_PUBLISH) -> list[dict]:
    """Games without a cover URL get their itch page's cover (data.json, remembered on this PC) so other players
    see pictures; only the URL goes to our server, the picture stays on itch.io's CDN. Network: worker side."""
    if lookup is None:
        from . import itch
        lookup = itch.page_cover_url
    for g in games:
        if limit <= 0:
            break
        if not g.get("cover_url") and g.get("itch_url"):
            limit -= 1
            try:
                g["cover_url"] = lookup(g["itch_url"]) or ""
            except Exception:   # noqa: BLE001 - a missing picture never stops a publish
                pass
    return games


# ------------------------------------------------------------------ client
class CommunityClient:
    def __init__(self, token: Optional[str] = None, transport: Optional[Transport] = None,
                 base_url: str = BASE_URL) -> None:
        self.token = token
        self.transport = transport or urllib_transport
        # games published without a cover get their itch page's cover URL (real server only; tests pass a transport)
        self.cover_lookup: Optional[Callable[[str], str]] = None
        if transport is None:
            from . import itch
            self.cover_lookup = itch.page_cover_url
        self.base_url = base_url
        self.chat_url = chat_url(base_url)     # the chat WebSocket (pspurp/ui/chat_view.py connects to it)
        self._preset_cache: dict[tuple, tuple[float, list[PublicPreset]]] = {}
        self.clock: Callable[[], float] = time.monotonic

    def _call(self, method: str, path: str, body: Optional[dict] = None, auth: bool = True) -> dict:
        headers = {"Accept": "application/json", "User-Agent": "PSPURP"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            status, raw = self.transport(method, self.base_url + path, headers, data)
        except (OSError, ValueError) as e:
            raise CommunityError(OFFLINE_MSG, "offline") from e
        try:
            d = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            d = {}
        if not isinstance(d, dict):
            d = {}
        if status >= 400:
            msg = d.get("message") if isinstance(d.get("message"), str) else ""
            if status >= 500 or not msg:
                msg = msg or "The PSPURP community server had a problem. Please try again later."
            raise CommunityError(msg, str(d.get("error") or ""), status)
        return d

    # --- session ------------------------------------------------------------
    def sign_in(self, itch_token: str, store: bool = True) -> Me:
        d = self._call("POST", "/auth/itch", {"key": itch_token}, auth=False)
        self.token = str(d.get("token") or "")
        if not self.token:
            raise CommunityError("The community server didn't sign you in. Please try again.")
        if store:
            save_token(self.token)
        return Me.from_json(d)

    def me(self, itch_token: Optional[str] = None) -> Me:
        """Who we are; signs in again with the itch token when the stored session is missing or expired."""
        if self.token:
            try:
                return Me.from_json(self._call("GET", "/me"))
            except CommunityError as e:
                if not e.signed_out or not itch_token:
                    raise
        if not itch_token:
            raise CommunityError("Sign in to itch.io first (Discover page) to join the community.", "signed_out", 401)
        return self.sign_in(itch_token)

    def sign_out(self) -> None:
        if self.token:
            try:
                self._call("POST", "/auth/logout")
            except CommunityError:
                pass
        self.token = None
        delete_token()

    def join(self) -> Me:
        return Me.from_json(self._call("POST", "/profile/join"))

    def leave(self) -> Me:
        return Me.from_json(self._call("POST", "/profile/leave"))

    # --- lists ---------------------------------------------------------------
    def browse(self, sort: str = "liked", offset: int = 0, limit: int = 24) -> tuple[list[SharedList], bool]:
        d = self._call("GET", f"/lists?sort={sort}&offset={int(offset)}&limit={int(limit)}")
        return [SharedList.from_json(x) for x in d.get("items") or []], bool(d.get("more"))

    def get_list(self, list_id: str) -> SharedList:
        return SharedList.from_json(self._call("GET", f"/lists/{list_id}"))

    def my_lists(self) -> dict[str, dict]:
        """{local list id: {"id", "like_count", ...}} for the lists this player has shared."""
        d = self._call("GET", "/my/lists")
        return {str(x.get("client_id")): x for x in d.get("items") or [] if isinstance(x, dict)}

    def publish(self, gl: GameList) -> str:
        games = publishable_games(gl)
        if games and self.cover_lookup is not None:
            fill_covers(games, self.cover_lookup)
        if not games:
            raise CommunityError("None of the games in this list are on itch.io, so other players couldn't find "
                                 "them. Add itch.io games before sharing it.", "empty")
        d = self._call("PUT", "/lists", {"client_id": gl.id, "name": gl.name, "description": gl.description,
                                         "games": games})
        return str(d.get("id") or "")

    def unpublish(self, server_id: str) -> None:
        self._call("DELETE", f"/lists/{server_id}")

    def like_list(self, list_id: str, on: bool) -> int:
        return int(self._call("POST" if on else "DELETE", f"/lists/{list_id}/like").get("like_count") or 0)

    def liked_lists(self) -> list[SharedList]:
        """The shared lists this account liked (full, with games), newest like first."""
        out = []
        for x in self._call("GET", "/lists/liked").get("items") or []:
            if isinstance(x, dict):
                sl = SharedList.from_json(x)
                sl.liked_at = int(x.get("liked_at") or 0)
                out.append(sl)
        return out

    def admin_delete_list(self, list_id: str) -> None:
        self._call("DELETE", f"/admin/lists/{list_id}")

    # --- roadmap / support --------------------------------------------------
    def roadmap(self) -> list[RoadmapItem]:
        return [RoadmapItem.from_json(x) for x in self._call("GET", "/roadmap").get("items") or []]

    def like_roadmap(self, item_id: int, on: bool) -> int:
        return int(self._call("POST" if on else "DELETE", f"/roadmap/{int(item_id)}/like").get("like_count") or 0)

    def admin_roadmap_add(self, title: str, description: str = "", status: str = "planned") -> int:
        return int(self._call("POST", "/admin/roadmap", {"title": title, "description": description,
                                                          "status": status}).get("id") or 0)

    def admin_roadmap_edit(self, item_id: int, **fields: object) -> None:
        self._call("PATCH", f"/admin/roadmap/{int(item_id)}", dict(fields))

    def admin_roadmap_delete(self, item_id: int) -> None:
        self._call("DELETE", f"/admin/roadmap/{int(item_id)}")

    # --- chat (live messages come over the WebSocket; this is for older pages and admin tools) -------------
    def chat_history(self, before: int = 0, limit: int = 50) -> tuple[list[ChatMessage], bool]:
        d = self._call("GET", f"/chat/history?before={int(before)}&limit={int(limit)}")
        return [ChatMessage.from_json(x) for x in d.get("messages") or [] if isinstance(x, dict)], bool(d.get("more"))

    def admin_chat_delete(self, message_id: int) -> None:
        self._call("DELETE", f"/admin/chat/{int(message_id)}")

    def admin_chat_slow(self, seconds: int) -> int:
        return int(self._call("PUT", "/admin/chat/slow", {"seconds": int(seconds)}).get("slow") or 0)

    # --- forum ----------------------------------------------------------------
    def forum_categories(self) -> list[ForumCategory]:
        return [ForumCategory.from_json(x) for x in self._call("GET", "/forum/categories").get("items") or []]

    def forum_threads(self, category_id: int = 0, sort: str = "activity", offset: int = 0,
                      limit: int = 20) -> tuple[list[ForumThread], bool]:
        d = self._call("GET", f"/forum/threads?category={int(category_id)}&sort={sort}&offset={int(offset)}"
                              f"&limit={int(limit)}")
        return [ForumThread.from_json(x) for x in d.get("items") or []], bool(d.get("more"))

    def forum_thread(self, thread_id: int, offset: int = 0, limit: int = 30) -> tuple[ForumThread, list[ForumReply], bool]:
        d = self._call("GET", f"/forum/threads/{int(thread_id)}?offset={int(offset)}&limit={int(limit)}")
        return (ForumThread.from_json(d.get("thread") or {}),
                [ForumReply.from_json(x) for x in d.get("replies") or []], bool(d.get("more")))

    def forum_new_thread(self, category_id: int, title: str, body: str) -> int:
        return int(self._call("POST", "/forum/threads", {"category_id": int(category_id), "title": title,
                                                          "body": body}).get("id") or 0)

    def forum_edit_thread(self, thread_id: int, title: str, body: str) -> None:
        self._call("PATCH", f"/forum/threads/{int(thread_id)}", {"title": title, "body": body})

    def forum_delete_thread(self, thread_id: int) -> None:
        self._call("DELETE", f"/forum/threads/{int(thread_id)}")

    def forum_reply(self, thread_id: int, body: str) -> int:
        return int(self._call("POST", f"/forum/threads/{int(thread_id)}/replies", {"body": body}).get("id") or 0)

    def forum_edit_reply(self, reply_id: int, body: str) -> None:
        self._call("PATCH", f"/forum/replies/{int(reply_id)}", {"body": body})

    def forum_delete_reply(self, reply_id: int) -> None:
        self._call("DELETE", f"/forum/replies/{int(reply_id)}")

    def forum_like(self, kind: str, item_id: int, on: bool) -> int:
        path = f"/forum/{'threads' if kind == 'thread' else 'replies'}/{int(item_id)}/like"
        return int(self._call("POST" if on else "DELETE", path).get("like_count") or 0)

    def admin_forum_thread(self, thread_id: int, **fields: object) -> None:
        self._call("PATCH", f"/admin/forum/threads/{int(thread_id)}", dict(fields))

    # --- public controls presets (controls stage 5) ----------------------------------------------------------
    def game_presets(self, itch_game_id: int, itch_url: str, engine: str = "",
                     fresh: bool = False) -> list[PublicPreset]:
        """A game's shared presets, most used first (cached for a few minutes)."""
        from urllib.parse import urlencode
        key = (int(itch_game_id or 0), itch_url or "", engine, bool(self.token))
        hit = self._preset_cache.get(key)
        if hit and not fresh and self.clock() - hit[0] < PRESETS_CACHE_S:
            return list(hit[1])
        q = {k: v for k, v in (("game_id", key[0] or ""), ("url", key[1]), ("engine", engine)) if v}
        if not q.get("game_id") and not q.get("url"):
            return []
        items = [PublicPreset.from_json(x) for x in self._call("GET", "/presets?" + urlencode(q)).get("items") or []
                 if isinstance(x, dict)]
        self._preset_cache[key] = (self.clock(), items)
        return list(items)

    def my_presets(self) -> list[PublicPreset]:
        return [PublicPreset.from_json(x) for x in self._call("GET", "/my/presets").get("items") or []
                if isinstance(x, dict)]

    def publish_preset(self, itch_game_id: int, itch_url: str, engine: str, name: str, description: str,
                       controls: dict) -> str:
        if not itch_game_id and not itch_url:
            raise CommunityError("Only itch.io games can have public presets.", "bad_game")
        self._preset_cache.clear()
        return str(self._call("POST", "/presets", {"itch_game_id": int(itch_game_id or 0), "itch_url": itch_url,
                                                   "engine": engine, "name": name, "description": description,
                                                   "controls": controls}).get("id") or "")

    def update_preset(self, preset_id: str, **fields: object) -> None:
        self._preset_cache.clear()
        self._call("PATCH", f"/presets/{preset_id}", dict(fields))

    def unshare_preset(self, preset_id: str) -> None:
        self._preset_cache.clear()
        self._call("DELETE", f"/presets/{preset_id}")

    def preset_used(self, preset_id: str) -> int:
        """Tell the server this account used a preset (counted once per account)."""
        self._preset_cache.clear()
        return int(self._call("POST", f"/presets/{preset_id}/used").get("use_count") or 0)

    def admin_hide_preset(self, preset_id: str, hidden: bool = True) -> None:
        self._preset_cache.clear()
        self._call("PATCH", f"/admin/presets/{preset_id}", {"hidden": bool(hidden)})

    def support(self) -> dict:
        return self._call("GET", "/support", auth=False)

    def send_report(self, message: str, device_report: str = "", logs: str = "", contact: str = "") -> str:
        from .version import APP_VERSION
        body = {"message": message, "device_report": device_report, "logs": logs, "contact": contact,
                "app_version": APP_VERSION, "platform": f"{platform.system()} {platform.release()}"[:80]}
        return str(self._call("POST", "/report", body).get("id") or "")


# ------------------------------------------------------------------ the "Send a report" bundle
@dataclass
class ReportBundle:
    device_report: str = ""
    logs: str = ""
    notes: list[str] = field(default_factory=list)   # what was included, for the preview

    @property
    def size(self) -> int:
        return len((self.device_report + self.logs).encode("utf-8"))


def _tail(text: str, limit: int) -> str:
    b = text.encode("utf-8")
    if len(b) <= limit:
        return text
    return "[… cut …]\n" + b[-limit:].decode("utf-8", errors="ignore")


def gather_report(card_root: Optional[Path], library=None, max_games: int = 5,
                  budget: int = MAX_REPORT_BYTES - 8 * 1024) -> ReportBundle:
    """Device report (PSP/GAME/PSPURP/device.json) + the launcher/menu logs from the card, if connected, then the
    newest stored game logs from the library, cut to fit the server's 200 KB limit."""
    out = ReportBundle()
    if card_root is not None:
        try:
            from . import psp_device
            p = psp_device.device_json_path(Path(card_root))
            if p is not None:
                out.device_report = _tail(p.read_text(encoding="utf-8", errors="replace"), 16 * 1024)
                out.notes.append("Device report from the memory stick")
            from .card import game_root
            base = game_root(Path(card_root)) / "PSPURP"
            for name in ("launcher.log", "menu.log"):
                f = base / name
                if f.is_file():
                    out.logs += f"==== {name} (memory stick) ====\n" + _tail(f.read_text("utf-8", "replace"), 24 * 1024) + "\n"
                    out.notes.append(f"{name} from the memory stick")
        except OSError:
            pass
    if library is not None:
        try:
            from . import runlog
            runs = sorted(runlog.latest_runs(library).items(), key=lambda kv: kv[1].collected, reverse=True)
        except (OSError, RuntimeError):
            runs = []
        for gid, run in runs[:max_games]:
            try:
                title = library.get(gid).title
            except Exception:  # noqa: BLE001 - a missing record only loses the title
                title = gid
            room = budget - out.size
            if room < 2048:
                break
            out.logs += f"==== {title} — last run ({run.collected}) ====\n" + _tail(run.full_text(), min(room - 256, 40 * 1024)) + "\n"
            out.notes.append(f"Last run log of {title}")
    if out.size > budget:
        out.logs = _tail(out.logs, max(budget - len(out.device_report.encode("utf-8")), 0))
    return out
