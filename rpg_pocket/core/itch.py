"""itch.io: browse public RSS feeds, sign in (authorization code + PKCE), list owned games, download and add.

Rules (owner decisions): only the official API and the public RSS/JSON endpoints are used - never the
website's HTML. Every network call goes through an ``Http`` object so tests inject fakes. No Qt here.

Live-testing notes for the lead (nothing here was run against a real account yet):
  * Set ``RPGP_ITCH_CLIENT_ID`` (or fill ``ITCH_CLIENT_ID``) to the OAuth app's client id. The app must be
    registered with redirect ``http://127.0.0.1:34567/callback`` (itch accepts any loopback port, path must match).
  * ``ItchClient.uploads`` / ``download_url`` are the undocumented endpoints the itch desktop app uses;
    the response parsing is defensive (several field spellings). Watch the ``details`` of errors.
"""
from __future__ import annotations

import base64
import hashlib
import html
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional

from . import paths
from .errors import RPGPocketError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library, rmtree_force
from .version import APP_VERSION

# ------------------------------------------------------------------ constants
ITCH_CLIENT_ID = "87ef4e78aa78fd3144cc70d15f435b9a"  # public: PKCE apps have no secret
SCOPES = "profile:me profile:owned game:view:uploads"
AUTH_URL = "https://itch.io/user/oauth"
TOKEN_URL = "https://api.itch.io/oauth/token"
REVOKE_URL = "https://api.itch.io/oauth/revoke"
API_BASE = "https://api.itch.io"
CALLBACK_PATH = "/callback"
USER_AGENT = f"RPGPocket/{APP_VERSION} (+https://github.com/cosh03/rpg-pocket)"
PAGE_SIZE = 36          # items per feed page
COVER_WORKERS = 4       # suggested concurrency for cover downloads (the UI honours it)


def client_id() -> str:
    return os.environ.get("RPGP_ITCH_CLIENT_ID", "").strip() or ITCH_CLIENT_ID


def login_available() -> bool:
    return bool(client_id())


class ItchError(RPGPocketError):
    """Plain-language failure talking to itch.io; ``details`` carries the technical bits."""

    def __init__(self, message: str, details: str = "") -> None:
        super().__init__(message)
        self.details = details


class ItchAuthError(ItchError):
    """The saved sign-in no longer works: the UI should offer to sign in again."""


OFFLINE_MSG = "Couldn't reach itch.io. Check your internet connection and try again."


# ------------------------------------------------------------------ HTTP (injectable)
@dataclass
class Response:
    status: int
    body: bytes
    headers: dict = field(default_factory=dict)   # lower-case keys
    url: str = ""

    def json(self) -> object:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise ItchError("itch.io sent an answer RPG Pocket couldn't read.", f"{self.url}: {e}") from e


class Stream:
    """A streaming download body (context manager) with ``read(n)``, ``length`` and the final ``url``."""

    def __init__(self, resp, url: str) -> None:
        self._r = resp
        self.url = url
        self.status = getattr(resp, "status", 200)
        self.headers = {k.lower(): v for k, v in resp.headers.items()} if hasattr(resp, "headers") else {}
        try:
            self.length = int(self.headers.get("content-length") or 0)
        except ValueError:
            self.length = 0

    def read(self, n: int) -> bytes:
        return self._r.read(n)

    def close(self) -> None:
        try:
            self._r.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "Stream":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand redirects back to the caller instead of following them. The itch download endpoint
    redirects to its file storage, which must be fetched WITHOUT the itch Authorization header
    (the storage reads it as its own credentials and refuses the request)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class Http:
    """Minimal urllib wrapper. Raises ``ItchError`` (offline) only for transport problems; HTTP error
    statuses come back as a normal ``Response`` so callers can read itch's ``{"errors": [...]}``."""

    def __init__(self, timeout: float = 20.0, user_agent: str = USER_AGENT) -> None:
        self.timeout = timeout
        self.user_agent = user_agent

    def _headers(self, headers: Optional[dict]) -> dict:
        h = {"User-Agent": self.user_agent, "Accept": "*/*"}
        h.update(headers or {})
        return h

    def _do(self, req: urllib.request.Request, follow_redirects: bool = True) -> Response:
        opener = urllib.request.build_opener() if follow_redirects else urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=self.timeout) as r:  # noqa: S310 - https URLs we build
                return Response(r.status, r.read(), {k.lower(): v for k, v in r.headers.items()}, r.geturl())
        except urllib.error.HTTPError as e:
            body = e.read() if hasattr(e, "read") else b""
            return Response(e.code, body, {k.lower(): v for k, v in (e.headers or {}).items()}, req.full_url)
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            raise ItchError(OFFLINE_MSG, f"{req.full_url}: {e}") from e

    def get(self, url: str, headers: Optional[dict] = None, params: Optional[dict] = None,
            follow_redirects: bool = True) -> Response:
        if params:
            sep = "&" if "?" in url else "?"
            url = url + sep + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return self._do(urllib.request.Request(url, headers=self._headers(headers), method="GET"), follow_redirects)

    def post_form(self, url: str, data: dict, headers: Optional[dict] = None) -> Response:
        body = urllib.parse.urlencode(data).encode("utf-8")
        h = self._headers(headers)
        h["Content-Type"] = "application/x-www-form-urlencoded"
        return self._do(urllib.request.Request(url, data=body, headers=h, method="POST"))

    def stream(self, url: str, headers: Optional[dict] = None, timeout: float = 30.0) -> Stream:
        req = urllib.request.Request(url, headers=self._headers(headers), method="GET")
        try:
            r = urllib.request.urlopen(req, timeout=timeout)  # noqa: S310
        except urllib.error.HTTPError as e:
            raise ItchError("itch.io refused the download.", f"{url}: HTTP {e.code}") from e
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            raise ItchError(OFFLINE_MSG, f"{url}: {e}") from e
        return Stream(r, r.geturl())


_default_http: Optional[Http] = None


def default_http() -> Http:
    global _default_http
    if _default_http is None:
        _default_http = Http()
    return _default_http


# ------------------------------------------------------------------ games (feed items + owned games)
@dataclass
class ItchGame:
    url: str
    title: str
    cover_url: str = ""
    description: str = ""
    price_text: str = ""            # as itch gives it, e.g. "$0.00" / "$4.99"
    currency: str = "USD"
    full_price_text: str = ""       # when on sale
    discount_percent: int = 0
    platforms: list = field(default_factory=list)   # "windows", "osx", "linux", "android", "html"
    tags: list = field(default_factory=list)        # the [bracket] tags from the feed title
    published: str = ""
    game_id: Optional[int] = None   # known for owned games; feed items resolve it on demand
    download_key_id: Optional[int] = None
    owned: bool = False
    can_be_bought: bool = True

    @property
    def author(self) -> str:
        host = urllib.parse.urlparse(self.url).hostname or ""
        return host.split(".")[0] if host.endswith("itch.io") and host.count(".") >= 2 else ""

    @property
    def slug(self) -> str:
        return urllib.parse.urlparse(self.url).path.strip("/").split("/")[0] if self.url else ""

    @property
    def price_cents(self) -> int:
        digits = re.sub(r"[^\d.]", "", self.price_text or "")
        try:
            return int(round(float(digits) * 100)) if digits else 0
        except ValueError:
            return 0

    @property
    def is_free(self) -> bool:
        return self.price_cents == 0

    @property
    def has_windows(self) -> bool:
        return "windows" in self.platforms

    @property
    def browser_only(self) -> bool:
        return not self.has_windows and "html" in self.platforms

    @property
    def price_label(self) -> str:
        if self.is_free:
            return "Free"
        return self.price_text.strip()

    @property
    def availability(self) -> str:
        """Short note shown greyed on cards without a Windows download."""
        if self.has_windows:
            return ""
        return "Plays in browser only" if "html" in self.platforms else "No Windows download"


_TAG_RE = re.compile(r"\s*\[([^\]]+)\]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    text = _HTML_TAG_RE.sub("", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_feed(data: bytes) -> list[ItchGame]:
    """Parse an itch.io games RSS feed (``...xml``). Items without a link are skipped."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ItchError("itch.io sent a game list RPG Pocket couldn't read.", str(e)) from e
    out: list[ItchGame] = []
    for item in root.iter("item"):
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        if not link:
            continue
        raw_title = item.findtext("title") or ""
        plain = (item.findtext("plainTitle") or "").strip()
        tags = _TAG_RE.findall(raw_title)
        if not plain:
            plain = _TAG_RE.sub("", raw_title).strip()
        platforms: list[str] = []
        pl = item.find("platforms")
        if pl is not None:
            platforms = [c.tag.lower() for c in pl if (c.text or "").strip().lower() in ("yes", "true", "1")]
        if "Windows" in tags and "windows" not in platforms:
            platforms.append("windows")
        for t, p in (("macOS", "osx"), ("Linux", "linux"), ("Android", "android")):
            if t in tags and p not in platforms:
                platforms.append(p)
        try:
            discount = int(item.findtext("discountpercent") or 0)
        except ValueError:
            discount = 0
        out.append(ItchGame(
            url=link, title=plain, cover_url=(item.findtext("imageurl") or "").strip(),
            description=_strip_html(item.findtext("description") or ""),
            price_text=(item.findtext("price") or "").strip(), currency=(item.findtext("currency") or "USD").strip(),
            full_price_text=(item.findtext("fullPrice") or "").strip(), discount_percent=discount,
            platforms=platforms, tags=tags, published=(item.findtext("pubDate") or "").strip(),
        ))
    return out


@dataclass(frozen=True)
class FeedSource:
    key: str
    label: str
    path: str   # itch.io/games/<path>

    def url(self, page: int = 1, all_platforms: bool = False) -> str:
        base = f"https://itch.io/games/{self.path}" + ("" if all_platforms else "/platform-windows") + ".xml"
        return base if page <= 1 else f"{base}?page={page}"


SOURCES = (
    FeedSource("easyrpg", "Made with EasyRPG", "made-with-easyrpg"),
    FeedSource("rm2003", "RPG Maker 2003", "tag-rpg-maker-2003"),
    FeedSource("rm2000", "RPG Maker 2000", "tag-rpg-maker-2000"),
)


def fetch_feed(source: FeedSource, page: int = 1, all_platforms: bool = False,
               http: Optional[Http] = None) -> list[ItchGame]:
    """One page (36 games) of a source. An empty list means there is no more."""
    http = http or default_http()
    r = http.get(source.url(page, all_platforms), headers={"Accept": "application/rss+xml, text/xml, */*"})
    if r.status != 200:
        raise ItchError("itch.io couldn't show that list right now. Try again in a moment.",
                        f"HTTP {r.status} for {source.url(page, all_platforms)}")
    return parse_feed(r.body)


# ------------------------------------------------------------------ covers
def cover_cache_dir() -> Path:
    d = paths.app_cache_dir() / "itch-covers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cover_path(url: str) -> Path:
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        ext = ".img"
    return cover_cache_dir() / (hashlib.sha1(url.encode("utf-8")).hexdigest() + ext)


def cached_cover(url: str, http: Optional[Http] = None) -> Optional[Path]:
    """Path of the cover picture, downloading it into the cache once. ``None`` when it can't be fetched."""
    if not url:
        return None
    p = cover_path(url)
    if p.is_file() and p.stat().st_size > 0:
        return p
    http = http or default_http()
    try:
        r = http.get(url, headers={"Accept": "image/*"})
    except ItchError:
        return None
    if r.status != 200 or not r.body:
        return None
    tmp = p.with_suffix(p.suffix + ".part")
    tmp.write_bytes(r.body)
    os.replace(tmp, p)
    return p


# ------------------------------------------------------------------ public game id
def resolve_game_id(game_url: str, http: Optional[Http] = None) -> int:
    """``<game page>/data.json`` is a public JSON endpoint carrying the numeric game id."""
    http = http or default_http()
    url = game_url.rstrip("/") + "/data.json"
    r = http.get(url, headers={"Accept": "application/json"})
    if r.status != 200:
        raise ItchError("itch.io couldn't tell RPG Pocket which game this is.", f"HTTP {r.status} for {url}")
    data = r.json()
    gid = data.get("id") if isinstance(data, dict) else None
    if not isinstance(gid, int):
        raise ItchError("itch.io couldn't tell RPG Pocket which game this is.", f"no id in {url}")
    return gid


# ------------------------------------------------------------------ sign in (PKCE)
def pkce_pair() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


@dataclass
class AuthRequest:
    verifier: str
    challenge: str
    state: str
    redirect_uri: str
    client_id: str

    @property
    def url(self) -> str:
        q = urllib.parse.urlencode({
            "client_id": self.client_id, "scope": SCOPES, "redirect_uri": self.redirect_uri,
            "response_type": "code", "code_challenge": self.challenge, "code_challenge_method": "S256",
            "state": self.state,
        }, quote_via=urllib.parse.quote)
        return f"{AUTH_URL}?{q}"


def new_auth_request(port: int, cid: Optional[str] = None) -> AuthRequest:
    cid = cid if cid is not None else client_id()
    if not cid:
        raise ItchError("itch.io sign-in isn't set up in this build yet.")
    verifier, challenge = pkce_pair()
    return AuthRequest(verifier, challenge, secrets.token_urlsafe(24), f"http://127.0.0.1:{port}{CALLBACK_PATH}", cid)


def handle_callback(query: dict, expected_state: str) -> tuple[Optional[str], str]:
    """Interpret the redirect's query (``{name: value}``) → (code, error message). Pure, for tests."""
    err = query.get("error")
    if err:
        if err == "access_denied":
            return None, "You didn't allow RPG Pocket to use your itch.io account. Nothing was changed."
        desc = query.get("error_description") or err
        return None, f"itch.io couldn't complete the sign-in ({desc})."
    if query.get("state") != expected_state:
        return None, "The sign-in answer didn't match this request. Please try signing in again."
    code = query.get("code")
    if not code:
        return None, "itch.io didn't send a sign-in code. Please try again."
    return code, ""


_PAGE_OK = """<!doctype html><html><head><meta charset="utf-8"><title>RPG Pocket</title>
<style>body{{font-family:system-ui,sans-serif;background:#f4f5f7;color:#1c1f26;display:flex;align-items:center;
justify-content:center;height:100vh;margin:0}}main{{background:#fff;border:1px solid #d9dce3;border-radius:14px;
padding:36px 40px;max-width:420px;text-align:center}}h1{{font-size:20px;margin:0 0 10px}}p{{color:#6b7280;margin:0}}
</style></head><body><main><h1>{headline}</h1><p>{text}</p></main></body></html>"""


class CallbackServer:
    """One-shot HTTP server on 127.0.0.1 (free port) that catches itch's redirect to ``/callback``.

    Start it (``__init__`` binds), build the ``AuthRequest`` with ``.port``, open the browser, then call
    ``wait(request, cancel)`` on a worker thread; it returns the authorization code.
    """

    def __init__(self, port: int = 0) -> None:
        self.result: Optional[dict] = None
        self._done = threading.Event()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None:  # silence
                pass

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != CALLBACK_PATH:
                    self.send_response(404)
                    self.end_headers()
                    return
                q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                ok = "code" in q and "error" not in q
                page = _PAGE_OK.format(
                    headline="You're signed in" if ok else "Sign-in didn't finish",
                    text="You can close this tab and go back to RPG Pocket." if ok
                    else "Go back to RPG Pocket to see what happened and try again.")
                body = page.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                outer.result = q
                outer._done.set()

        self._srv = http.server.HTTPServer(("127.0.0.1", port), Handler)
        self._srv.timeout = 0.3
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._serve, name="itch-callback", daemon=True)
        self._stop = threading.Event()
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set() and not self._done.is_set():
            self._srv.handle_request()

    def wait(self, request: AuthRequest, cancel: Optional[CancelToken] = None, timeout: float = 600.0) -> str:
        """Block until the browser comes back (or cancel / timeout) and return the code."""
        deadline = time.monotonic() + timeout
        try:
            while not self._done.wait(0.25):
                check(cancel)
                if time.monotonic() > deadline:
                    raise ItchError("The sign-in took too long. Please try again.")
            code, err = handle_callback(self.result or {}, request.state)
            if err:
                raise ItchError(err)
            return code or ""
        finally:
            self.close()

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.server_close()
        except OSError:
            pass


def exchange_code(code: str, request: AuthRequest, http: Optional[Http] = None) -> str:
    """Trade the authorization code for the (non-expiring) access token."""
    http = http or default_http()
    r = http.post_form(TOKEN_URL, {
        "grant_type": "authorization_code", "code": code, "code_verifier": request.verifier,
        "redirect_uri": request.redirect_uri, "client_id": request.client_id,
    }, headers={"Accept": "application/json"})
    if r.status != 200:
        raise ItchError("itch.io didn't accept the sign-in. Please try again.", f"HTTP {r.status}: {r.body[:300]!r}")
    data = r.json()
    token = data.get("access_token") if isinstance(data, dict) else None
    if not token:
        raise ItchError("itch.io didn't send a sign-in token. Please try again.", f"{r.body[:300]!r}")
    return str(token)


def finish_login(server: CallbackServer, request: AuthRequest, http: Optional[Http] = None,
                 progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None) -> "ItchUser":
    """Worker-side half of the sign-in: wait for the browser, exchange the code, verify, store the token."""
    if progress:
        progress(-1, "Waiting for you to finish signing in in your browser…")
    code = server.wait(request, cancel)
    check(cancel)
    if progress:
        progress(-1, "Almost there…")
    token = exchange_code(code, request, http)
    user = ItchClient(token, http).me()
    save_token(token)
    return user


def revoke_token(token: str, cid: Optional[str] = None, http: Optional[Http] = None) -> bool:
    """Best effort: tell itch.io the token is no longer wanted. Returns False when that didn't work."""
    http = http or default_http()
    try:
        r = http.post_form(REVOKE_URL, {"token": token, "client_id": cid if cid is not None else client_id()},
                           headers={"Accept": "application/json", "Authorization": f"Bearer {token}"})
    except ItchError:
        return False
    return 200 <= r.status < 300


# ------------------------------------------------------------------ token storage
def token_file() -> Path:
    return paths.app_data_dir() / "itch-token.json"


def save_token(token: str) -> None:
    f = token_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"access_token": token}, fh)
    if sys.platform != "win32":
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, f)


def load_token() -> Optional[str]:
    try:
        data = json.loads(token_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tok = data.get("access_token") if isinstance(data, dict) else None
    return str(tok) if tok else None


def delete_token() -> None:
    try:
        token_file().unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ API client
@dataclass
class ItchUser:
    id: int
    username: str
    display_name: str = ""
    url: str = ""
    cover_url: str = ""

    @property
    def name(self) -> str:
        return self.display_name or self.username


UPLOAD_TYPE_SKIP = {"soundtrack", "book", "video", "documentation", "mod", "audio_assets", "graphical_assets",
                    "sourcecode", "other"}
ARCHIVE_PREFERENCE = (".zip", ".7z", ".rar", ".lzh", ".lha", ".exe")


@dataclass
class Upload:
    id: int
    filename: str
    size: int = 0
    type: str = "default"
    display_name: str = ""
    platforms: list = field(default_factory=list)   # windows / osx / linux / android
    storage: str = "hosted"
    demo: bool = False

    @property
    def label(self) -> str:
        return self.display_name or self.filename

    @property
    def ext(self) -> str:
        return Path(self.filename).suffix.lower()

    @property
    def suitable(self) -> bool:
        """A downloadable archive (or installer) that could hold a Windows RPG Maker game."""
        if self.type and self.type != "default" and self.type in UPLOAD_TYPE_SKIP:
            return False
        if self.storage == "external":
            return False
        if self.ext not in ARCHIVE_PREFERENCE:
            return False
        return (not self.platforms) or "windows" in self.platforms

    @property
    def rank(self) -> tuple:
        return (ARCHIVE_PREFERENCE.index(self.ext) if self.ext in ARCHIVE_PREFERENCE else 99, self.demo, -self.size)


def _platforms_of(d: dict) -> list[str]:
    out = []
    traits = d.get("traits") or []
    for p in ("windows", "osx", "linux", "android"):
        if d.get(f"p_{p}") or f"p_{p}" in traits:
            out.append(p)
    plat = d.get("platforms")
    if isinstance(plat, dict):
        out += [k for k, v in plat.items() if v and k not in out]
    elif isinstance(plat, list):
        out += [str(k) for k in plat if str(k) not in out]
    if d.get("type") == "html" and "html" not in out:
        out.append("html")
    return out


def parse_upload(d: dict) -> Upload:
    return Upload(
        id=int(d.get("id") or 0), filename=str(d.get("filename") or d.get("display_name") or ""),
        size=int(d.get("size") or 0), type=str(d.get("type") or "default"),
        display_name=str(d.get("display_name") or ""), platforms=_platforms_of(d),
        storage=str(d.get("storage") or "hosted"), demo=bool(d.get("demo")),
    )


def pick_uploads(uploads: list[Upload]) -> list[Upload]:
    """Suitable uploads, best first (zip, 7z, rar, lzh, exe; full version before demo; bigger first)."""
    return sorted((u for u in uploads if u.suitable), key=lambda u: u.rank)


def game_from_api(d: dict, download_key_id: Optional[int] = None) -> ItchGame:
    price = d.get("min_price")
    if price is None:
        price = d.get("price") or 0
    try:
        cents = int(price)
    except (TypeError, ValueError):
        cents = 0
    return ItchGame(
        url=str(d.get("url") or ""), title=str(d.get("title") or ""), cover_url=str(d.get("cover_url") or ""),
        description=_strip_html(str(d.get("short_text") or "")),
        price_text=f"${cents / 100:.2f}" if cents else "$0.00", platforms=_platforms_of(d),
        published=str(d.get("published_at") or ""), game_id=int(d["id"]) if d.get("id") is not None else None,
        download_key_id=download_key_id, owned=download_key_id is not None,
        can_be_bought=bool(d.get("can_be_bought", True)),
    )


class ItchClient:
    def __init__(self, token: str, http: Optional[Http] = None) -> None:
        self.token = token
        self.http = http or default_http()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    def _check(self, r: Response, what: str) -> dict:
        if r.status in (401, 403):
            raise ItchAuthError("Your itch.io sign-in no longer works. Please sign in again.",
                                f"HTTP {r.status} {what}: {r.body[:300]!r}")
        if r.status != 200:
            msg = ""
            try:
                errs = json.loads(r.body.decode("utf-8")).get("errors")
                if isinstance(errs, list) and errs:
                    msg = "; ".join(str(e) for e in errs)
            except (ValueError, AttributeError, UnicodeDecodeError):
                pass
            raise ItchError(f"itch.io couldn't {what} right now." + (f" ({msg})" if msg else ""),
                            f"HTTP {r.status}: {r.body[:300]!r}")
        data = r.json()
        if isinstance(data, dict) and data.get("errors"):
            raise ItchError(f"itch.io couldn't {what}. ({'; '.join(str(e) for e in data['errors'])})", r.body[:300].decode("utf-8", "replace"))
        return data if isinstance(data, dict) else {}

    def get(self, path: str, params: Optional[dict] = None, what: str = "answer") -> dict:
        r = self.http.get(API_BASE + path, headers=self._headers(), params=params)
        return self._check(r, what)

    def post(self, path: str, data: Optional[dict] = None, what: str = "answer") -> dict:
        r = self.http.post_form(API_BASE + path, data or {}, headers=self._headers())
        return self._check(r, what)

    def me(self) -> ItchUser:
        d = self.get("/profile", what="check who you are").get("user") or {}
        return ItchUser(id=int(d.get("id") or 0), username=str(d.get("username") or ""),
                        display_name=str(d.get("display_name") or ""), url=str(d.get("url") or ""),
                        cover_url=str(d.get("cover_url") or ""))

    def owned_games(self, per_page: int = 500, max_pages: int = 20) -> list[ItchGame]:
        """Games the user owns (bought / claimed), newest first as itch returns them."""
        out: list[ItchGame] = []
        seen: set = set()
        for page in range(1, max_pages + 1):
            d = self.get("/profile/owned-keys", {"page": page, "per_page": per_page}, what="list your games")
            keys = d.get("owned_keys") or []
            for k in keys:
                g = k.get("game") or {}
                if not g or g.get("id") in seen:
                    continue
                seen.add(g.get("id"))
                out.append(game_from_api(g, download_key_id=int(k["id"]) if k.get("id") is not None else None))
            if len(keys) < per_page:
                break
        return out

    def uploads(self, game_id: int, download_key_id: Optional[int] = None) -> list[Upload]:
        params = {"download_key_id": download_key_id} if download_key_id else None
        d = self.get(f"/games/{game_id}/uploads", params, what="list the game's files")
        items = d.get("uploads")
        if items is None and isinstance(d.get("upload"), dict):
            items = [d["upload"]]
        return [parse_upload(u) for u in (items or []) if isinstance(u, dict)]

    def download_session(self, game_id: int) -> Optional[str]:
        """Best effort: some downloads want a session uuid (the itch app always creates one)."""
        try:
            d = self.post(f"/games/{game_id}/download-sessions", what="start the download")
        except ItchError:
            return None
        s = d.get("uuid") or (d.get("download_session") or {}).get("uuid") if isinstance(d, dict) else None
        return str(s) if s else None

    def download_url(self, upload: Upload, game_id: Optional[int] = None,
                     download_key_id: Optional[int] = None) -> str:
        """Final URL of the file. itch answers ``{"url": ...}`` or redirects; both are handled."""
        params: dict = {}
        if download_key_id:
            params["download_key_id"] = download_key_id
        if game_id:
            uuid_ = self.download_session(game_id)
            if uuid_:
                params["uuid"] = uuid_
        r = self.http.get(f"{API_BASE}/uploads/{upload.id}/download", headers=self._headers(), params=params or None,
                          follow_redirects=False)
        if r.status in (301, 302, 303, 307, 308) and r.headers.get("location"):
            return r.headers["location"]
        ctype = r.headers.get("content-type", "")
        if r.status == 200 and "json" not in ctype and r.url and not r.url.startswith(API_BASE):
            return r.url   # urllib already followed the redirect; the body is the file - we re-stream it
        d = self._check(r, "start the download")
        url = d.get("url")
        if not url:
            raise ItchError("itch.io didn't say where the game's file is.", r.body[:300].decode("utf-8", "replace"))
        return str(url)


# ------------------------------------------------------------------ download + add
@dataclass
class DownloadPlan:
    game: ItchGame
    uploads: list       # suitable uploads, best first (len 0 = nothing to download; >1 = let the user pick)
    all_uploads: list = field(default_factory=list)


def prepare_download(client: ItchClient, game: ItchGame, progress: Optional[ProgressFn] = None,
                     cancel: Optional[CancelToken] = None) -> DownloadPlan:
    """Find the game id (if needed) and list the files that could be downloaded."""
    if progress:
        progress(-1, "Asking itch.io about this game…")
    if game.game_id is None:
        game.game_id = resolve_game_id(game.url, client.http)
    check(cancel)
    if not game.owned and not game.is_free:
        raise ItchError("This game isn't free and you don't own it yet. Buy it on itch.io first, then come back.")
    ups = client.uploads(game.game_id, game.download_key_id)
    return DownloadPlan(game=game, uploads=pick_uploads(ups), all_uploads=ups)


def download_upload(client: ItchClient, game: ItchGame, upload: Upload, dest_dir: Path,
                    progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
                    chunk: int = 256 * 1024) -> Path:
    """Stream one upload into ``dest_dir`` with progress and cancel. Returns the file path."""
    rep = Reporter(progress)
    rep(-1, "Starting the download…")
    url = client.download_url(upload, game.game_id, game.download_key_id)
    check(cancel)
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = Path(upload.filename).name or f"upload-{upload.id}.zip"
    target = dest_dir / name
    part = dest_dir / (name + ".part")
    total = 0
    headers = {} if urllib.parse.urlparse(url).hostname == urllib.parse.urlparse(API_BASE).hostname else None
    if headers is not None:
        headers["Authorization"] = f"Bearer {client.token}"
    with client.http.stream(url, headers=headers) as s:
        expected = s.length or upload.size
        with open(part, "wb") as f:
            while True:
                check(cancel)
                b = s.read(chunk)
                if not b:
                    break
                f.write(b)
                total += len(b)
                if expected:
                    rep(min(total / expected, 1.0), f"Downloading… {total / 1048576:.1f} of {expected / 1048576:.1f} MB")
                else:
                    rep(-1, f"Downloading… {total / 1048576:.1f} MB")
    if expected and total < expected:
        part.unlink(missing_ok=True)
        raise ItchError("The download stopped before the file was complete. Please try again.",
                        f"got {total} of {expected} bytes")
    os.replace(part, target)
    return target


def download_and_import(client: ItchClient, game: ItchGame, upload: Upload, library: Library,
                        rtp_dir: Optional[Path] = None, progress: Optional[ProgressFn] = None,
                        cancel: Optional[CancelToken] = None) -> GameRecord:
    """Download → unpack → convert → ready, as one job; progress runs 0..1 across all steps."""
    from .importer import import_game  # local import: importer is heavier and this keeps module load light

    rep = Reporter(progress)
    work = library.tmp_dir / ("itch-" + uuid.uuid4().hex[:8])
    try:
        file = download_upload(client, game, upload, work, rep.sub(0.0, 0.45), cancel)
        check(cancel)
        rec = import_game(file, library, rtp_dir=rtp_dir, progress=rep.sub(0.45, 1.0), cancel=cancel)
        rec.itch_url = game.url
        rec.source = f"itch.io: {upload.filename}"
        # Owner decision: the itch.io page title is the game's name (the internal title is often a
        # short folder-like name). Still editable in the game's details.
        if game.title and game.title.strip():
            rec.title = game.title.strip()
        note = f"From itch.io: {game.url}"
        if note not in (rec.notes or ""):
            rec.notes = (rec.notes + "\n" if rec.notes else "") + note
        library.save()
        rep(1.0, f"“{rec.title}” is ready.")
        return rec
    finally:
        if work.exists():
            rmtree_force(work)


def library_game_for(library: Library, game: ItchGame) -> Optional[GameRecord]:
    """The library record that came from this itch page, if any."""
    want = game.url.rstrip("/").lower()
    for rec in library.games():
        if (getattr(rec, "itch_url", "") or "").rstrip("/").lower() == want:
            return rec
    return None
