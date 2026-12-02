"""PSPURP community backend client (https://pspurp.quire-studio.com, repo ~/pspurp-community). No Qt.

Sign-in: the player's itch.io token is sent once to ``POST /auth/itch``; the server asks itch.io who it belongs to,
forgets it and hands back its own session token, stored like the itch token (``community-token.json``, 0600).
The itch username only becomes public after an explicit ``join()``.

Every call raises :class:`CommunityError` with a plain message (offline, server trouble, rate limits, …); the UI
runs them on worker threads and never blocks on them.
"""
from __future__ import annotations

import json
import os
import platform
import stat
import sys
import urllib.error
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

    @classmethod
    def from_json(cls, d: dict) -> "SharedList":
        o = d.get("owner") or {}
        games = [GameRef(itch_game_id=g.get("itch_game_id") or 0, itch_url=g.get("itch_url") or "",
                         title=g.get("title") or "", cover_url=g.get("cover_url") or "")
                 for g in d.get("games") or [] if isinstance(g, dict)]
        return cls(str(d.get("id") or ""), str(d.get("name") or ""), str(d.get("description") or ""),
                   str(o.get("username") or ""), str(o.get("display_name") or o.get("username") or ""),
                   int(d.get("game_count") or 0), int(d.get("like_count") or 0), bool(d.get("liked_by_me")),
                   [c for c in d.get("covers") or [] if isinstance(c, str)], games, int(d.get("updated") or 0))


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


def publishable_games(gl: GameList) -> list[dict]:
    """The list's games other PCs can find (an itch.io page or id), in the server's shape."""
    return [{"itch_game_id": g.itch_game_id, "itch_url": g.itch_url, "title": g.title[:200], "cover_url": g.cover_url}
            for g in gl.games if g.publishable][:200]


# ------------------------------------------------------------------ client
class CommunityClient:
    def __init__(self, token: Optional[str] = None, transport: Optional[Transport] = None,
                 base_url: str = BASE_URL) -> None:
        self.token = token
        self.transport = transport or urllib_transport
        self.base_url = base_url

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
