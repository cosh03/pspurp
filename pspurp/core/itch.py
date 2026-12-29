"""itch.io: browse public RSS feeds, sign in (authorization code + PKCE), list owned games, download and add.

Rules (owner decisions): only the official API and the public RSS/JSON endpoints are used - never the
website's HTML. Every network call goes through an ``Http`` object so tests inject fakes. No Qt here.

Live-testing notes for the lead (nothing here was run against a real account yet):
  * Set ``PSPURP_ITCH_CLIENT_ID`` (or fill ``ITCH_CLIENT_ID``) to the OAuth app's client id. The app must be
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
import struct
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

from . import detect, paths
from .names import safe_file_part
from .errors import NoGameFoundError, PSPURPError, UnsupportedGameError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library, rmtree_force
from .version import APP_VERSION, USER_AGENT as APP_USER_AGENT

# ------------------------------------------------------------------ constants
ITCH_CLIENT_ID = "87ef4e78aa78fd3144cc70d15f435b9a"  # public: PKCE apps have no secret
SCOPES = "profile:me profile:owned game:view:uploads"
AUTH_URL = "https://itch.io/user/oauth"
TOKEN_URL = "https://api.itch.io/oauth/token"
REVOKE_URL = "https://api.itch.io/oauth/revoke"
API_BASE = "https://api.itch.io"
CALLBACK_PATH = "/callback"
USER_AGENT = APP_USER_AGENT
PAGE_SIZE = 36          # items per feed page
COVER_WORKERS = 4       # suggested concurrency for cover downloads (the UI honours it)


def client_id() -> str:
    return os.environ.get("PSPURP_ITCH_CLIENT_ID", "").strip() or ITCH_CLIENT_ID


def login_available() -> bool:
    return bool(client_id())


class ItchError(PSPURPError):
    """Plain-language failure talking to itch.io; ``details`` carries the technical bits."""

    def __init__(self, message: str, details: str = "") -> None:
        super().__init__(message)
        self.details = details


class ItchAuthError(ItchError):
    """The saved sign-in no longer works: the UI should offer to sign in again."""


OFFLINE_MSG = "Couldn't reach itch.io. Check your internet connection and try again."
GONE_MSG = "This game is no longer on itch.io."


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
            raise ItchError("itch.io sent an answer PSPURP couldn't read.", f"{self.url}: {e}") from e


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
    created: str = ""               # RSS createDate (falls back to pubDate)
    updated: str = ""               # RSS updateDate, when itch gives one
    engines: list = field(default_factory=list)     # keys of the SOURCES lists this game was found in
    game_id: Optional[int] = None   # known for owned games; feed items resolve it on demand
    download_key_id: Optional[int] = None
    owned: bool = False
    can_be_bought: bool = True
    author_name: str = ""           # the display name, when known (PSPURP's game index)
    from_index: bool = False        # found in PSPURP's game index: check the page still exists before downloading
    index_tags: list = field(default_factory=list)   # itch tag slugs from PSPURP's game index
    sparse: bool = False            # known only from a game list: price, platforms and engine are not known
    odd: str = ""                   # index flags when itch's engine label looks wrong ("tags:unity", "web-only")

    @property
    def author(self) -> str:
        if self.author_name:
            return self.author_name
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
        """Only an HTML5 build on itch. EasyRPG web builds wrap the full game, so these are downloadable too."""
        return not self.has_windows and "html" in self.platforms

    @property
    def downloadable(self) -> bool:
        """Could PSPURP fetch a usable build? A Windows download, a browser build to try (EasyRPG web or
        Bitsy), or a plain file download (ROMs and PICO-8 carts carry no platform flag on itch)."""
        return self.has_windows or self.browser_only or not self.platforms

    @property
    def price_label(self) -> str:
        if self.sparse and not self.price_text:
            return ""
        if self.is_free:
            return "Free"
        return self.price_text.strip()

    @property
    def availability(self) -> str:
        """Short note shown greyed on cards that can't be downloaded at all."""
        if self.downloadable:
            return ""
        return "No Windows download"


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
        raise ItchError("itch.io sent a game list PSPURP couldn't read.", str(e)) from e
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
            created=(item.findtext("createDate") or item.findtext("pubDate") or "").strip(),
            updated=(item.findtext("updateDate") or "").strip(),
        ))
    return out


# Feed URL filter segments. All verified live (2026-11-28) against itch.io/games/<segments>.xml:
# itch 301-redirects to its canonical order  <sort>/<price>/<genre>/<everything else alphabetically>.
# Segments it doesn't know (e.g. genre-horror) are silently dropped, so only known values are offered.
SORTS = (("", "Popular"), ("newest", "Newest"), ("top-rated", "Top rated"), ("top-sellers", "Top sellers"))
# Orders itch's feeds don't have: the feeds are fetched in their default (popular) order and sorted here.
LOCAL_SORTS = (("updated", "Recently updated"), ("price", "Price: low to high"), ("title", "Title A–Z"))
ORDERS = SORTS[:2] + LOCAL_SORTS[:1] + SORTS[2:] + LOCAL_SORTS[1:]   # what the Discover sort control offers
PRICES = (("", "Any price"), ("free", "Free"), ("on-sale", "On sale"), ("store", "Paid"))   # itch: paid → store
GENRES = (("", "Any genre"), ("action", "Action"), ("adventure", "Adventure"), ("platformer", "Platformer"),
          ("puzzle", "Puzzle"), ("rpg", "Role playing"), ("shooter", "Shooter"), ("simulation", "Simulation"),
          ("sports", "Sports"), ("strategy", "Strategy"), ("visual-novel", "Visual novel"), ("other", "Other"))
POPULAR_TAGS = ("horror", "psychological-horror", "pixel-art", "short", "cute", "fantasy", "story-rich",
                "exploration", "surreal", "dark", "comedy", "atmospheric")


def slugify_tag(text: str) -> str:
    """"Pixel Art!" → "pixel-art" (itch tag slugs: lower-case ASCII words joined by dashes)."""
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[4:] if s.startswith("tag-") else s


@dataclass(frozen=True)
class FeedFilters:
    """Optional feed path segments; hashable so the UI can key its per-list state on it."""
    windows_only: bool = False   # default: everything, so EasyRPG browser builds (downloadable too) show up
    price: str = ""          # one of PRICES
    genre: str = ""          # one of GENRES
    tags: tuple = ()         # tag slugs, without "tag-"
    sort: str = ""           # one of ORDERS (an itch sort segment, or a local one that adds none)

    @property
    def active(self) -> bool:
        """True when anything beyond the default (Windows, popular) is set."""
        return bool(self.price or self.genre or self.tags or self.sort)

    def cleared(self) -> "FeedFilters":
        return FeedFilters(windows_only=self.windows_only)

    def to_dict(self) -> dict:
        return {"windows_only": self.windows_only, "price": self.price, "genre": self.genre,
                "tags": list(self.tags), "sort": self.sort}

    @classmethod
    def from_dict(cls, d: object) -> "FeedFilters":
        if not isinstance(d, dict):
            return cls()
        known_p = {k for k, _ in PRICES}
        known_g = {k for k, _ in GENRES}
        known_s = {k for k, _ in ORDERS}
        price, genre, sort = str(d.get("price") or ""), str(d.get("genre") or ""), str(d.get("sort") or "")
        tags = tuple(dict.fromkeys(t for t in (slugify_tag(str(x)) for x in (d.get("tags") or [])) if t))
        return cls(windows_only=bool(d.get("windows_only", False)), price=price if price in known_p else "",
                   genre=genre if genre in known_g else "", tags=tags, sort=sort if sort in known_s else "")


def feed_url(base_path: str, page: int = 1, filters: Optional[FeedFilters] = None) -> str:
    """``https://itch.io/games/<segments>.xml[?page=N]`` in itch's canonical segment order."""
    f = filters or FeedFilters()
    rest = {base_path}
    if f.windows_only:
        rest.add("platform-windows")
    rest.update(f"tag-{t}" for t in f.tags if t)
    sort = f.sort if f.sort in dict(SORTS) else ""   # local orders fetch the popular feed
    segs = [s for s in (sort, f.price, f"genre-{f.genre}" if f.genre else "") if s] + sorted(rest)
    url = "https://itch.io/games/" + "/".join(segs) + ".xml"
    return url if page <= 1 else f"{url}?page={page}"


@dataclass(frozen=True)
class FeedSource:
    key: str
    label: str
    path: str   # itch.io/games/<path>
    system: str = "rpgmaker"   # the game system most of the list's games run on (for notes before downloading)
    group: str = "RPG Maker"
    short: str = ""            # the engine chip on a Discover card
    extra: tuple = ()          # more itch lists of the same engine (tags), merged into ``path``'s pages

    @property
    def chip(self) -> str:
        return self.short or self.label

    @property
    def paths(self) -> tuple:
        return (self.path,) + tuple(self.extra)

    def url(self, page: int = 1, all_platforms: bool = False, filters: Optional[FeedFilters] = None) -> str:
        if filters is None:
            filters = FeedFilters(windows_only=not all_platforms)
        return feed_url(self.path, page, filters)

    def urls(self, page: int = 1, all_platforms: bool = False, filters: Optional[FeedFilters] = None) -> list[str]:
        """Every list of the source (``path`` first, then ``extra``); ``url`` stays the primary one."""
        if filters is None:
            filters = FeedFilters(windows_only=not all_platforms)
        return [feed_url(p, page, filters) for p in self.paths]


# Many games carry only a tag, not itch's "Made with" field (e.g. MushRooms: tag love2d), so engines also read
# their tag lists. Checked 2026-11-29; tag-gba-homebrew (empty), tag-love (a theme, not the engine) and
# tag-gameboy (any Game Boy game) are left out on purpose. tag-pico8 redirects to tag-pico-8.
SOURCES = (
    FeedSource("easyrpg", "Made with EasyRPG", "made-with-easyrpg", short="EasyRPG", extra=("tag-easyrpg",)),
    FeedSource("rm2003", "RPG Maker 2003", "tag-rpg-maker-2003", short="RM2003"),
    FeedSource("rm2000", "RPG Maker 2000", "tag-rpg-maker-2000", short="RM2000"),
    # games PSPURP's index knows as "made with RPG Maker" without a version tag: may be MV/MZ, so opt-in only
    FeedSource("rpgmaker", "RPG Maker (version unknown)", "made-with-rpg-maker", short="RPG Maker"),
    FeedSource("gbstudio", "GB Studio (Game Boy)", "made-with-gb-studio", "gb", "Retro", "GB Studio",
               extra=("tag-gbstudio",)),
    FeedSource("gba", "Game Boy Advance", "tag-gba", "gba", "Retro", "GBA"),
    FeedSource("nes", "NES", "tag-nes", "nes", "Retro", "NES", extra=("tag-nes-homebrew",)),
    FeedSource("nesmaker", "NESmaker", "tag-nesmaker", "nes", "Retro", "NESmaker"),
    FeedSource("pico8", "PICO-8", "made-with-pico-8", "pico8", "Other systems", "PICO-8", extra=("tag-pico-8",)),
    FeedSource("tic80", "TIC-80", "made-with-tic-80", "tic80", "Other systems", "TIC-80",
               extra=("tag-tic-80", "tag-tic80")),
    FeedSource("bitsy", "Bitsy", "made-with-bitsy", "bitsy", "Other systems", "Bitsy", extra=("tag-bitsy",)),
    FeedSource("love2d", "LÖVE (experimental)", "made-with-love2d", "love", "Other systems", "LÖVE",
               extra=("tag-love2d", "tag-love-2d")),
    # checked 2026-11-30: tag-ags lists AGS games (Jammer, Black Sect 2…), tag-adventuregamestudio is small
    FeedSource("ags", "Adventure Game Studio", "made-with-adventure-game-studio", "ags", "Other systems", "AGS",
               extra=("tag-adventure-game-studio", "tag-ags", "tag-adventuregamestudio")),
    # experimental but always on (owner pick, SPEC godot-engine §5.3): the import refuses Godot 4 C# games
    FeedSource("godot", "Godot (experimental)", "made-with-godot", "godot", "Other systems", "Godot",
               extra=("tag-godot",)),
    # 2026-12-05 sample of 467 free Windows downloads: 67 % hold bytecode (data.win), 6 % native code, the rest no data.win
    FeedSource("gamemaker", "GameMaker (experimental)", "made-with-gamemaker", "gamemaker", "Other systems", "GameMaker",
               extra=("tag-gamemaker",)),
)


# experimental engines: listed only while Settings › Experimental engines is on (set_experimental)
EXPERIMENTAL_SOURCES = (
    FeedSource("renpy", "Ren'Py (experimental)", "made-with-renpy", "renpy", "Other systems", "Ren'Py",
               extra=("tag-renpy",)),
)
STABLE_SOURCES = SOURCES
SOURCES_BY_KEY = {s.key: s for s in SOURCES + EXPERIMENTAL_SOURCES}
DEFAULT_OFF = frozenset({"rpgmaker"})   # not ticked for someone who never picked engines
DEFAULT_SOURCES = tuple(s.key for s in SOURCES if s.key not in DEFAULT_OFF)


def set_experimental(on: bool) -> None:
    """Show or hide the experimental engines' lists (``SOURCES``; ``SOURCES_BY_KEY`` always knows them)."""
    global SOURCES
    SOURCES = STABLE_SOURCES + (EXPERIMENTAL_SOURCES if on else ())


def experimental_on() -> bool:
    return len(SOURCES) > len(STABLE_SOURCES)


FEED_GAP = 0.35   # seconds between two lists of one source (same pause the Discover page keeps between requests)


def _feed_key(g: ItchGame) -> str:
    return f"id:{g.game_id}" if g.game_id is not None else "url:" + (g.url or "").strip().rstrip("/").lower()


def merge_feed_pages(pages: list[list[ItchGame]]) -> list[ItchGame]:
    """Page N of each list of one source, interleaved (1st of each, then 2nd of each…), duplicates dropped.
    As long as any list gave a full page the result is at least ``PAGE_SIZE`` long, so "short page = the end"
    still holds for the merged source."""
    out, seen = [], set()
    for i in range(max((len(p) for p in pages), default=0)):
        for p in pages:
            if i < len(p):
                k = _feed_key(p[i])
                if k not in seen:
                    seen.add(k)
                    out.append(p[i])
    return out


def fetch_feed(source: FeedSource, page: int = 1, all_platforms: bool = False,
               http: Optional[Http] = None, filters: Optional[FeedFilters] = None,
               sleep: Callable[[float], None] = time.sleep) -> list[ItchGame]:
    """One page (36 games) of a source. Fewer than ``PAGE_SIZE`` items means there is no more.
    ``filters`` (when given) wins over ``all_platforms``. Tag feeds redirect; ``Http`` follows them.
    A source with ``extra`` lists fetches page N of each (one at a time, ``FEED_GAP`` apart) and merges them;
    only the primary list failing is an error, a failing extra list is skipped."""
    http = http or default_http()
    pages = []
    for i, url in enumerate(source.urls(page, all_platforms, filters)):
        if i:
            sleep(FEED_GAP)
        try:
            r = http.get(url, headers={"Accept": "application/rss+xml, text/xml, */*"})
            if r.status != 200:
                raise ItchError("itch.io couldn't show that list right now. Try again in a moment.",
                                f"HTTP {r.status} for {url}")
            pages.append(parse_feed(r.body))
        except Exception:
            if i == 0:
                raise
    return pages[0] if len(pages) == 1 else merge_feed_pages(pages)


# ------------------------------------------------------------------ covers
def cover_cache_dir() -> Path:
    d = paths.app_cache_dir() / "itch-covers"
    d.mkdir(parents=True, exist_ok=True)
    return d


# itch's image URLs carry their size ("…/315x250%23c/…": 315×250, cropped) and are signed per size, so a
# bigger version can't be asked for by editing the URL. Covers come at 315×250 from the feeds, data.json and the
# API alike; when sources offer several sizes, take the smallest one that is sharp at the size shown.
_IMG_SIZE = re.compile(r"/(\d+)x(\d+)(%23c|#c)?/")


def image_size(url: str) -> Optional[tuple[int, int, bool]]:
    """(width, height, cropped) from an itch image URL; None when the URL names no size (an original)."""
    m = _IMG_SIZE.search(url or "")
    return (int(m.group(1)), int(m.group(2)), bool(m.group(3))) if m else None


def cover_pixels(width: int, height: int, dpr: float = 1.0) -> tuple[int, int]:
    """Device pixels a cover drawn at ``width``×``height`` (logical) needs on a screen with this pixel ratio."""
    return (int(-(-width * dpr // 1)), int(-(-height * dpr // 1)))


def pick_cover_url(candidates, width: int, height: int) -> str:
    """The best of several image URLs for ``width``×``height`` device pixels: the smallest that covers it (an
    uncropped one wins a tie), else the largest. A URL with no size in it counts as the original (largest)."""
    urls = list(dict.fromkeys(u for u in candidates if u))
    if not urls:
        return ""

    def size(u):
        s = image_size(u)
        return (10 ** 6, 10 ** 6, False) if s is None else s

    big = [u for u in urls if size(u)[0] >= width and size(u)[1] >= height]
    if big:
        return min(big, key=lambda u: (size(u)[0] * size(u)[1], size(u)[2]))
    return max(urls, key=lambda u: (size(u)[0] * size(u)[1], not size(u)[2]))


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


# ------------------------------------------------------------------ cover of a game page
# Shared game lists name games by their itch page; the cover URL comes from the page's public data.json
# (``cover_image``) once and is remembered here (``page-covers.json`` in the cache dir), so lists show pictures
# without anything being stored on our server. A page without a cover is remembered as "" for a day.
PAGE_COVER_FILE = "page-covers.json"
PAGE_COVER_RETRY_S = 86400
_page_covers: Optional[dict] = None
_page_covers_lock = threading.Lock()


def _page_cover_store() -> dict:
    global _page_covers
    if _page_covers is None:
        try:
            data = json.loads((paths.app_cache_dir() / PAGE_COVER_FILE).read_text(encoding="utf-8"))
            _page_covers = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _page_covers = {}
    return _page_covers


def known_page_cover(game_url: str) -> Optional[str]:
    """Cover URL of an itch game page if already looked up ("" = the page has none), ``None`` when unknown
    (or a miss old enough to try again). No network."""
    if not game_url:
        return ""
    with _page_covers_lock:
        e = _page_cover_store().get(game_url.rstrip("/"))
    if not isinstance(e, dict):
        return None
    url = str(e.get("cover") or "")
    if not url and time.time() - float(e.get("t") or 0) > PAGE_COVER_RETRY_S:
        return None
    return url


def page_cover_url(game_url: str, http: Optional[Http] = None) -> str:
    """Cover URL of an itch game page (its data.json ``cover_image``), looked up once and remembered. "" when the
    page has no cover or can't be reached (a failed fetch is not remembered)."""
    known = known_page_cover(game_url)
    if known is not None:
        return known
    try:
        cover = str(game_page_data(game_url, http).get("cover_image") or "")
    except (ItchError, ValueError, AttributeError):
        return ""
    with _page_covers_lock:
        store = _page_cover_store()
        store[game_url.rstrip("/")] = {"cover": cover, "t": int(time.time())}
        try:
            f = paths.app_cache_dir() / PAGE_COVER_FILE
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f.name + f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(store), encoding="utf-8")
            os.replace(tmp, f)
        except OSError:
            pass
    return cover


# ------------------------------------------------------------------ public game id
def resolve_game_id(game_url: str, http: Optional[Http] = None) -> int:
    """``<game page>/data.json`` is a public JSON endpoint carrying the numeric game id."""
    return game_page_data(game_url, http)["id"]


_EMBED_RE = re.compile(r"https://html[a-z-]*\.itch\.zone/html/(\d+)/[^\"'&<>\s]*?index\.html")


def embedded_cart_upload(game_url: str, http: Optional[Http] = None) -> Optional["Upload"]:
    """A browser-only TIC-80 game: itch lists no files, but its embedded player loads ``cart.tic`` next to
    its index.html on itch's HTML host. That cart is offered as a download (nothing from the page is run)."""
    http = http or default_http()
    try:
        r = http.get(game_url.rstrip("/"))
        m = _EMBED_RE.search(r.body.decode("utf-8", "replace")) if r.status == 200 else None
        if not m:
            return None
        index = m.group(0)
        page = http.get(index)
        if page.status != 200:
            return None
        text = page.body.decode("utf-8", "replace")
        if "cart.tic" not in text or "tic80" not in text.lower():
            return None
        url = index.rsplit("/", 1)[0] + "/cart.tic"
    except Exception:  # noqa: BLE001 - a nicety on top of the real uploads
        return None
    return Upload(id=-int(m.group(1)), filename="cart.tic", type="html", storage="embedded",
                  display_name="Browser version (TIC-80 cart)", platforms=[], direct_url=url)


def game_page_data(game_url: str, http: Optional[Http] = None) -> dict:
    """``<game page>/data.json``: the numeric ``id`` (always there, else ItchError), ``tags`` ("pico-8" …)."""
    http = http or default_http()
    url = game_url.rstrip("/") + "/data.json"
    r = http.get(url, headers={"Accept": "application/json"})
    if r.status in (404, 410):
        raise ItchError(GONE_MSG, f"HTTP {r.status} for {url}")
    if r.status != 200:
        raise ItchError("itch.io couldn't tell PSPURP which game this is.", f"HTTP {r.status} for {url}")
    data = r.json()
    gid = data.get("id") if isinstance(data, dict) else None
    if not isinstance(gid, int):
        raise ItchError("itch.io couldn't tell PSPURP which game this is.", f"no id in {url}")
    return data


_DESC_START = re.compile(r'<div[^>]*class="[^"]*formatted_description[^"]*"[^>]*>', re.I)
_BLOCK_END = re.compile(r"<br\s*/?>|</(?:p|li|h\d|div|tr)>|<(?:p|li|h\d|tr)\b[^>]*>", re.I)


def page_html_text(page: str) -> str:
    """The description of an itch.io game page as plain text, one line per paragraph / list item / <br>."""
    m = _DESC_START.search(page or "")
    body = page[m.end():] if m else (page or "")
    end = re.search(r'class="[^"]*(?:more_information_toggle|game_info_panel_widget|game_comments_widget)', body)
    body = body[:end.start()] if end else body[:60000]
    body = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", body)
    body = _BLOCK_END.sub("\n", body)
    text = html.unescape(_HTML_TAG_RE.sub("", body))
    return "\n".join(re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in text.splitlines() if ln.strip())


def game_page_text(game_url: str, http: Optional[Http] = None) -> str:
    """The game page's description text (controls labels: "Z = jump"); "" when the page can't be read."""
    if not game_url:
        return ""
    http = http or default_http()
    r = http.get(game_url.rstrip("/"))
    if r.status != 200 or not r.body:
        return ""
    return page_html_text(r.body.decode("utf-8", "replace"))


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
            return None, "You didn't allow PSPURP to use your itch.io account. Nothing was changed."
        desc = query.get("error_description") or err
        return None, f"itch.io couldn't complete the sign-in ({desc})."
    if query.get("state") != expected_state:
        return None, "The sign-in answer didn't match this request. Please try signing in again."
    code = query.get("code")
    if not code:
        return None, "itch.io didn't send a sign-in code. Please try again."
    return code, ""


_PAGE_OK = """<!doctype html><html><head><meta charset="utf-8"><title>PSPURP</title>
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
                    text="You can close this tab and go back to PSPURP." if ok
                    else "Go back to PSPURP to see what happened and try again.")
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
ARCHIVE_PREFERENCE = (".zip", ".7z", ".rar", ".lzh", ".lha", ".exe", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar")
# single-file games: ROMs, PICO-8 carts, LÖVE games, Bitsy pages (ranked after archives)
GAME_FILE_EXTS = (".gba", ".gb", ".gbc", ".nes", ".p8", ".p8.png", ".tic", ".love", ".html", ".htm", ".bitsy")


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
    created_at: str = ""            # ISO time itch gives ("2016-10-10T04:32:20Z"); its own list shows this date
    updated_at: str = ""
    engines: list = field(default_factory=list)     # what itch found inside (launch_targets): "love", "pico8" …
    flavors: list = field(default_factory=list)     # "windows", "love", "pico8-cart", "app-macos" …
    direct_url: str = ""            # a file of the game's embedded browser version (not an itch upload)
    build_id: int = 0               # the butler build behind the upload (0 = a plain file upload)

    @property
    def label(self) -> str:
        return self.display_name or self.filename

    @property
    def ext(self) -> str:
        low = self.filename.lower()
        for suf in (".p8.png", ".tar.gz", ".tar.bz2", ".tar.xz"):
            if low.endswith(suf):
                return suf
        return Path(self.filename).suffix.lower()

    @property
    def is_game_file(self) -> bool:
        return self.ext in GAME_FILE_EXTS

    @property
    def is_html(self) -> bool:
        return self.type == "html"

    @property
    def suitable(self) -> bool:
        """A downloadable archive (or installer) that could hold a Windows RPG Maker game."""
        if self.type and self.type != "default" and self.type in UPLOAD_TYPE_SKIP:
            return False
        if self.storage == "external":
            return False
        if self.ext in GAME_FILE_EXTS and not (self.is_html and self.ext == ".zip"):
            return True    # a ROM / cart / .love / Bitsy page: whatever platform flags it carries
        if self.ext not in ARCHIVE_PREFERENCE:
            return False
        if self.is_html:
            return False   # offered separately, as a fallback (see pick_uploads)
        return (not self.platforms) or "windows" in self.platforms

    @property
    def rank(self) -> tuple:
        order = ARCHIVE_PREFERENCE + GAME_FILE_EXTS
        return (order.index(self.ext) if self.ext in order else 99, self.demo, -self.size)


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
    engines, flavors = [], []
    for t in d.get("launch_targets") or []:
        if not isinstance(t, dict):
            continue
        eng = t.get("engine")
        e = str(eng.get("engine") or "") if isinstance(eng, dict) else ""
        if e and e not in engines:
            engines.append(e)
        f = str(t.get("flavor") or "")
        if f and f not in flavors:
            flavors.append(f)
    return Upload(
        id=int(d.get("id") or 0), filename=str(d.get("filename") or d.get("display_name") or ""),
        size=int(d.get("size") or 0), type=str(d.get("type") or "default"),
        display_name=str(d.get("display_name") or ""), platforms=_platforms_of(d),
        storage=str(d.get("storage") or "hosted"), demo=bool(d.get("demo")),
        created_at=str(d.get("created_at") or ""), updated_at=str(d.get("updated_at") or ""),
        engines=engines, flavors=flavors, build_id=int(d.get("build_id") or 0),
    )


# ------------------------------------------------------------------ which upload, per game system
PICO8_TAGS = {"pico8", "madewithpico8"}
TIC80_TAGS = {"tic80", "madewithtic80"}
LOVE_TAGS = {"love2d", "löve", "madewithlove2d"}     # not "love": on itch that is as often a romance tag
AGS_TAGS = {"adventuregamestudio", "ags", "madewithadventuregamestudio"}
RENPY_TAGS = {"renpy", "ren'py", "madewithrenpy", "madewithren'py"}
GODOT_TAGS = {"godot", "madewithgodot", "godotengine", "godot3", "godot4"}
GAMEMAKER_TAGS = {"gamemaker", "madewithgamemaker", "gamemakerstudio", "gamemakerstudio2", "gms2"}
_NATIVE_NAME = re.compile(r"(?:^|[_\-. ])(?:win|win32|win64|windows|osx|mac|macos|linux|linux64|raspi|rpi|pi)(?:[_\-. ]|$)",
                          re.I)
CART_EXTS = (".p8", ".p8.png")


def _tag_key(t: str) -> str:
    return str(t).lower().replace(" ", "").replace("-", "").replace("_", "")


def guess_system(uploads: list[Upload], tags=(), hint: str = "") -> str:
    """"pico8" / "love" when the game is one (the list it came from, its itch tags, or what itch found inside
    its uploads), else "" (RPG Maker or a ROM: the usual Windows-first choice)."""
    if hint in ("pico8", "love", "tic80", "ags", "renpy", "godot", "gamemaker"):
        return hint
    keys = {_tag_key(t) for t in tags or ()}
    if keys & PICO8_TAGS or any("pico8" in u.engines or "pico8-cart" in u.flavors or u.ext in CART_EXTS
                                for u in uploads):
        return "pico8"
    if keys & TIC80_TAGS or any(u.ext == ".tic" for u in uploads):
        return "tic80"
    if keys & {_tag_key(t) for t in LOVE_TAGS} or any("love" in u.engines or u.ext == ".love" for u in uploads):
        return "love"
    if keys & AGS_TAGS or any(u.ext == ".ags" for u in uploads):
        return "ags"
    if keys & RENPY_TAGS or any("renpy" in u.engines for u in uploads):
        return "renpy"
    if keys & GODOT_TAGS or any("godot" in u.engines or u.ext == ".pck" for u in uploads):
        return "godot"
    if keys & GAMEMAKER_TAGS or any("gamemaker" in u.engines for u in uploads):
        return "gamemaker"
    return ""


def _has_carts(u: Upload) -> bool:
    return u.ext in CART_EXTS or "pico8-cart" in u.flavors


def is_pico8_native(u: Upload) -> bool:
    """A PICO-8 game's desktop build (Windows / Mac / Linux / Raspberry Pi: the PICO-8 player plus data.pod)."""
    if u.is_html or _has_carts(u):
        return False
    if u.ext in (".exe", ".dmg", ".app"):
        return True
    if any(p in u.platforms for p in ("windows", "osx", "linux")):
        return True
    if any(f in u.flavors for f in ("windows", "linux", "app-macos")):
        return True
    stem = u.filename.rsplit(".", 1)[0]
    return bool(_NATIVE_NAME.search(stem))


def _hosted(u: Upload) -> bool:
    return u.storage != "external"


def _pico8_tier(u: Upload) -> Optional[int]:
    """0 carts, 1 a zip naming carts, 2 another platform-less zip (checked before downloading), 3 the browser
    version (the carts are inside), 4 the PC version (its carts are taken out of data.pod); None = not a game."""
    if not _hosted(u) or u.type in ("soundtrack", "book", "video", "documentation", "audio_assets",
                                    "graphical_assets", "mod"):
        return None
    if u.ext in CART_EXTS:
        return 0
    if u.is_html:
        return 3 if u.ext in (".zip", ".html", ".htm") else None
    if u.ext not in (".zip", ".7z", ".rar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar"):
        return 4 if is_pico8_native(u) else None
    if "pico8-cart" in u.flavors or re.search(r"cart|\bp8\b|_p8|p8_", u.filename, re.I):
        return 1
    if is_pico8_native(u):
        return 4
    return 2


def _love_rank(u: Upload) -> tuple:
    kind = 0 if u.ext == ".love" else (2 if u.is_html else 1)
    return (kind, u.demo, u.rank)


def pick_uploads(uploads: list[Upload], system: str = "") -> list[Upload]:
    """Usable uploads, best first, for the game's system (see :func:`guess_system`).

    - RPG Maker / ROMs (``""``): zip, 7z, rar, lzh, exe; full version before demo; bigger first. With no Windows
      download at all, the HTML5 build (a zip) is offered instead: EasyRPG web builds wrap the complete game.
      Whether it really is one is checked before downloading (``precheck_upload``).
    - LÖVE: the ``.love`` file (the game itself, the same everywhere), then a Windows zip (the game is taken out
      of its fused .exe), then the love.js browser version.
    - PICO-8: carts (.p8 / .p8.png, or a zip of carts even when itch files it under "other" / "source code"), then
      the browser version (the carts are inside it). The PC versions (the PICO-8 player + data.pod) only when
      nothing else exists: PSPURP takes the carts out of data.pod, but a cart download is the real thing."""
    if system == "pico8":
        tiers = [(t, u) for u in uploads if (t := _pico8_tier(u)) is not None]
        best = [(t, u) for t, u in tiers if t < 4] or tiers
        return [u for t, u in sorted(best, key=lambda x: (x[0], x[1].demo, -x[1].size if x[0] < 3 else x[1].rank))]
    if system == "tic80":
        # the .tic cart, then the browser version (its cart.tic is taken out); PC builds hide the cart in the .exe
        picked = [u for u in uploads if u.ext == ".tic" and u.storage != "external"]
        picked += [u for u in uploads if u.is_html and u.ext == ".zip" and _hosted(u)]
        return sorted(picked, key=lambda u: (u.ext != ".tic", u.demo, u.rank))
    if system == "ags":
        return pick_ags_uploads(uploads)
    if system == "renpy":
        return pick_renpy_uploads(uploads)
    if system == "godot":
        return pick_godot_uploads(uploads)
    if system == "gamemaker":
        return [u for u in pick_godot_uploads(uploads) if not u.is_html]     # the same kinds of builds; a browser version has no bytecode
    if system == "love":
        picked = [u for u in uploads if u.suitable]
        picked += [u for u in uploads if u.is_html and u.ext == ".zip" and _hosted(u) and u not in picked]
        return sorted(picked, key=_love_rank)
    picked = sorted((u for u in uploads if u.suitable), key=lambda u: u.rank)
    if not picked:
        picked = sorted((u for u in uploads if u.is_html and u.ext == ".zip" and u.storage != "external"),
                        key=lambda u: u.rank)
    return picked


def plan_uploads(uploads: list[Upload], tags=(), system: str = "") -> tuple[str, list[Upload]]:
    """(the game's system, its usable uploads best first): the one choice both the download and the size shown
    while browsing use. ``system`` = what the caller already knows (the list a game came from)."""
    sysid = guess_system(uploads, tags, system)
    return sysid, pick_uploads(uploads, sysid)


def preferred_upload(uploads: list[Upload], tags=(), system: str = "") -> Optional[Upload]:
    """The upload a download fetches when the user doesn't pick another one (the recommended, first one)."""
    picked = plan_uploads(uploads, tags, system)[1]
    return picked[0] if picked else None


def _ags_rank(u: Upload) -> tuple:
    """Windows builds carry the game data in the .exe, Linux builds as a .ags: both are complete. A build with no
    platform flag may be either; the browser version (AGS web export, holds the .ags) comes last."""
    if u.is_html:
        plat = 3
    elif "windows" in u.platforms:
        plat = 0
    elif "linux" in u.platforms:
        plat = 1
    else:
        plat = 2
    return (u.demo, plat, ARCHIVE_PREFERENCE.index(u.ext) if u.ext in ARCHIVE_PREFERENCE else 9, -u.size)


def pick_ags_uploads(uploads: list[Upload]) -> list[Upload]:
    """AGS games: Windows / Linux builds (zip, 7z, rar, or the bare game .exe / .ags), then the browser version.
    Mac-only and Android builds are left out (the data is there too, but packed in ways not handled here)."""
    out = []
    for u in uploads:
        if not _hosted(u) or (u.type and u.type != "default" and u.type in UPLOAD_TYPE_SKIP):
            continue
        if u.is_html:
            if u.ext == ".zip":
                out.append(u)
            continue
        if u.ext not in ARCHIVE_PREFERENCE + (".ags",):
            continue
        if u.platforms and not ({"windows", "linux"} & set(u.platforms)):
            continue
        out.append(u)
    return sorted(out, key=_ags_rank)


def _renpy_rank(u: Upload) -> tuple:
    """PC (Windows / Linux) builds, then Mac, then the Android .apk: each holds the whole game/ folder."""
    if u.ext == ".apk" or "android" in u.platforms and not ({"windows", "linux", "osx"} & set(u.platforms)):
        plat = 2
    elif "osx" in u.platforms and not ({"windows", "linux"} & set(u.platforms)):
        plat = 1
    else:
        plat = 0
    return (u.demo, plat, ARCHIVE_PREFERENCE.index(u.ext) if u.ext in ARCHIVE_PREFERENCE else 8, u.size)


def pick_renpy_uploads(uploads: list[Upload]) -> list[Upload]:
    """Ren'Py games: the PC, Mac or Android build (all carry the same game/ folder; the converter reads it).
    Browser builds are left out (their game data is packed for the web player)."""
    out = []
    for u in uploads:
        if not _hosted(u) or u.is_html or (u.type and u.type != "default" and u.type in UPLOAD_TYPE_SKIP):
            continue
        if u.ext == ".apk" or u.ext in ARCHIVE_PREFERENCE and u.ext != ".exe":
            out.append(u)
    return sorted(out, key=_renpy_rank)


def _godot_rank(u: Upload) -> tuple:
    """A .pck or the Windows build, then Linux, then the browser zip, then Mac (SPEC godot-engine §3)."""
    if u.ext == ".pck":
        plat, sub = 0, 0
    elif u.is_html:
        plat, sub = 2, 0
    elif "windows" in u.platforms:
        plat, sub = 0, 1
    elif "osx" in u.platforms and "linux" not in u.platforms:
        plat, sub = 3, 0
    else:
        plat, sub = 1, 0
    return (u.demo, plat, sub, u.size)


def pick_godot_uploads(uploads: list[Upload]) -> list[Upload]:
    """Godot games: every build carries the game's pack (.pck, or embedded in the .exe / binary); Android builds and
    installers-only listings are left out."""
    out = []
    for u in uploads:
        if not _hosted(u) or (u.type and u.type != "default" and u.type in UPLOAD_TYPE_SKIP) or u.ext == ".apk":
            continue
        if u.ext == ".pck" or u.ext in ARCHIVE_PREFERENCE or (u.is_html and u.ext == ".zip"):
            out.append(u)
    return sorted(out, key=_godot_rank)


PLATFORM_LABELS = (("windows", "Windows"), ("linux", "Linux"), ("osx", "Mac"), ("android", "Android"))


def upload_platform_labels(u: Upload) -> list[str]:
    """Small labels as itch shows them: Windows / Linux / Mac / Android / Browser, and Cart for PICO-8 carts."""
    out = [label for key, label in PLATFORM_LABELS if key in u.platforms]
    if u.is_html or u.ext in (".html", ".htm"):
        out.append("Browser")
    if _has_carts(u):
        out.append("Cart")
    if u.ext == ".love" and "LÖVE" not in out:
        out.append("LÖVE")
    return out


def upload_date(u: Upload) -> str:
    """"Oct 10, 2016" (when the file was uploaded, like itch's own list), "" when unknown."""
    raw = u.created_at or u.updated_at
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw or "")
    if not m:
        return ""
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{months[mo - 1]} {d}, {y}" if 1 <= mo <= 12 else ""


_TYPE_NAMES = {"soundtrack": "Soundtrack", "book": "Book", "video": "Video", "documentation": "Manual",
               "mod": "Mod", "audio_assets": "Audio assets", "graphical_assets": "Graphics", "sourcecode": "Source code",
               "other": "Other files"}


def upload_kind(u: Upload, system: str = "") -> str:
    """What the upload is, in a few words: Game, Demo, Browser version, PICO-8 carts, PICO-8 PC version …"""
    if system == "pico8":
        if u.ext in CART_EXTS:
            kind = "PICO-8 cart"
        elif _has_carts(u) or _pico8_tier(u) == 1:
            kind = "PICO-8 carts"
        elif u.is_html:
            kind = "Browser version (holds the carts)"
        elif is_pico8_native(u) and _pico8_tier(u) is not None:
            kind = "PICO-8 PC version"
        else:
            kind = _TYPE_NAMES.get(u.type, "Game")
    elif u.ext == ".tic":
        kind = "TIC-80 cart"
    elif system == "tic80" and u.is_html:
        kind = "Browser version (holds the cart)"
    elif u.ext == ".love":
        kind = "LÖVE game file"
    elif u.is_html:
        kind = "Browser version"
    elif u.type in _TYPE_NAMES:
        kind = _TYPE_NAMES[u.type]
    elif system == "love" and "love" in u.engines:
        kind = "LÖVE game (Windows build)"
    elif u.ext == ".apk":
        kind = "Android version"
    else:
        kind = "Game"
    if u.demo:
        return "Demo" if kind == "Game" else kind + " · demo"
    return kind


def recommend_reason(u: Upload, system: str = "") -> str:
    """One plain line: why this upload is the one to take for the PSP."""
    if system == "pico8":
        t = _pico8_tier(u)
        if t in (0, 1, 2):
            return "The game's own PICO-8 carts: the PSP's PICO-8 player runs them as they are."
        if t == 3:
            return "The browser version carries the game's carts; PSPURP takes them out for the PSP."
        return "Only the PC version is offered; PSPURP takes the game's carts out of it."
    if system == "tic80":
        if u.ext == ".tic":
            return "The game's own TIC-80 cart: the PSP's TIC-80 player runs it as it is (Lua carts)."
        return "The browser version carries the game's cart; PSPURP takes it out for the PSP."
    if system == "ags":
        if u.is_html:
            return "The browser version carries the game's data; PSPURP takes it out for the PSP's AGS player."
        if "linux" in u.platforms and "windows" not in u.platforms:
            return "The Linux version holds the game data (.ags); PSPURP keeps it and leaves the Linux program out."
        return "The Windows version holds the game data inside its .exe; PSPURP takes it out for the PSP's AGS player."
    if system == "love":
        if u.ext == ".love":
            return "The .love file is the game itself: the same on every system, with no Windows program around it."
        if u.is_html:
            return "The browser version carries the LÖVE game; PSPURP takes it out for the PSP."
        return "The Windows build carries the LÖVE game; PSPURP takes it out of the .exe."
    if system == "renpy":
        return ("The game's Ren'Py scripts, pictures and sounds are inside; PSPURP checks them and converts the "
                "story for its own PSP player.")
    if system == "gamemaker":
        return "The game's data (data.win) is inside; PSPURP prepares its pictures and runs it with its own PSP player."
    if system == "godot":
        if u.ext == ".pck":
            return "The game's Godot pack itself: PSPURP converts it for its own PSP player."
        if u.is_html:
            return "The browser version carries the game's Godot pack; PSPURP converts it for the PSP."
        return "The game's Godot pack is inside this build; PSPURP converts it for its own PSP player."
    if u.is_html:
        return "Only the browser version is offered: it works when it is an EasyRPG web build of the game."
    if u.ext in GAME_FILE_EXTS:
        return "The game file itself: the PSP plays it as it is."
    return "The full Windows version: RPG Maker games run on the PSP from exactly these files."


def pick_hint(system: str = "") -> str:
    """The dialog's line under its title: which download to take for this kind of game."""
    if system == "pico8":
        return ("This is a PICO-8 game. The carts (.p8 / .p8.png) are best; the browser version also works, since "
                "the carts are inside it. The Windows / Mac / Linux versions are only a last resort.")
    if system == "tic80":
        return ("This is a TIC-80 game. The .tic cart is best; the browser version also works, since the cart is "
                "inside it. The PSP player runs carts written in Lua.")
    if system == "ags":
        return ("This is an Adventure Game Studio game. Take the Windows or Linux version: the game data inside is "
                "what the PSP's AGS player runs.")
    if system == "love":
        return ("This is a LÖVE game. The .love file is best: it is the game itself, the same on every system. A "
                "Windows zip also works (PSPURP takes the game out of the .exe).")
    if system == "renpy":
        return ("This is a Ren'Py visual novel (experimental). Any PC, Mac or Android version works: PSPURP checks "
                "it first, then converts the story for its own PSP player.")
    if system == "godot":
        return ("This is a Godot game (experimental). A .pck or the Windows version is best; Linux, browser and Mac "
                "versions also work. 2D games work best, simple 3D ones in part; games written in C# mostly can't run.")
    if system == "gamemaker":
        return ("This is a GameMaker game (experimental). Take the Windows version as a zip; Linux and Mac versions often "
                "work too. Games built as native code (YYC) can't run on the PSP: PSPURP says so when you add one.")
    return "Pick the full Windows version of the game. The recommended one is listed first."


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

    def search_games(self, query: str, page: int = 1) -> list[ItchGame]:
        """itch's own search (signed in only). Coverage is partial: some games it simply doesn't find."""
        d = self.get("/search/games", {"query": query, "page": page}, what="search")
        out = []
        for g in d.get("games") or []:
            if isinstance(g, dict) and g.get("url"):
                out.append(game_from_api(g))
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
        if upload.direct_url:
            return upload.direct_url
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


# ------------------------------------------------------------------ peek into a zip before downloading
ZIP_TAIL = 1024 * 1024          # the central directory of even a big game zip fits in the last MB
ZIP_CD_MAX = 8 * 1024 * 1024    # give up on absurdly large directories


def parse_zip_directory(tail: bytes, total: int) -> tuple[Optional[list[str]], Optional[tuple[int, int]]]:
    """From the last bytes of a zip (``tail``, the file being ``total`` bytes long) list the member names.
    Returns ``(names, None)`` when the central directory is inside ``tail``; ``(None, (offset, size))``
    when it isn't, so the caller can fetch that range; ``(None, None)`` when it isn't a zip we understand."""
    i = tail.rfind(b"PK\x05\x06")
    if i < 0 or len(tail) < i + 22:
        return None, None
    entries, cd_size, cd_off = struct.unpack_from("<HII", tail, i + 10)
    if entries == 0xFFFF or cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:   # ZIP64
        j = tail.rfind(b"PK\x06\x06", 0, i)
        if j < 0 or len(tail) < j + 56:
            return None, None
        entries, cd_size, cd_off = struct.unpack_from("<QQQ", tail, j + 32)[0], *struct.unpack_from("<QQ", tail, j + 40)
    start = len(tail) - (total - cd_off)
    if start < 0 or start + cd_size > len(tail):
        return (None, (cd_off, cd_size)) if cd_size <= ZIP_CD_MAX else (None, None)
    return _zip_names(tail[start:start + cd_size], entries), None


def _zip_names(cd: bytes, entries: int) -> list[str]:
    names: list[str] = []
    pos = 0
    while pos + 46 <= len(cd) and cd[pos:pos + 4] == b"PK\x01\x02" and len(names) < max(entries, 1):
        n, x, c = struct.unpack_from("<HHH", cd, pos + 28)
        flags = struct.unpack_from("<H", cd, pos + 8)[0]
        raw = cd[pos + 46:pos + 46 + n]
        names.append(raw.decode("utf-8" if flags & 0x800 else "cp437", "replace"))
        pos += 46 + n + x + c
    return names


def zip_listing(url: str, http: Optional[Http] = None) -> Optional[list[str]]:
    """Member names of a remote zip, fetched with one or two Range requests (the itch storage serves them
    without the itch auth header). ``None`` when that isn't possible: the caller just downloads normally."""
    http = http or default_http()
    try:
        r = http.get(url, headers={"Range": f"bytes=-{ZIP_TAIL}", "Accept": "*/*"})
        if r.status != 206 or not r.body:
            return None
        m = re.search(r"/(\d+)\s*$", r.headers.get("content-range", ""))
        total = int(m.group(1)) if m else len(r.body)
        names, need = parse_zip_directory(r.body, total)
        if names is not None or need is None:
            return names
        off, size = need
        r2 = http.get(url, headers={"Range": f"bytes={off}-{off + size - 1}", "Accept": "*/*"})
        if r2.status != 206 or len(r2.body) < size:
            return None
        return _zip_names(r2.body, 0xFFFFFFFF)
    except (ItchError, ValueError, struct.error):
        return None


# ------------------------------------------------------------------ remembered verdicts (engine per game)
def verdicts_file() -> Path:
    return paths.app_cache_dir() / "itch-engines.json"


# 2: love.js and PICO-8 web exports are importable (older "Browser game" verdicts dropped)
# 3: Chromium's .pak files no longer count as Unreal (older "Unreal Engine" verdicts may be RPG Maker MV/MZ: dropped)
# 4: GameMaker games with a data.win can be added (older "GameMaker" verdicts dropped)
VERDICTS_VERSION = 4


def load_verdicts() -> dict:
    """``{"id:123": "Unreal Engine", "url:https://…": "Unity"}`` – games known not to run on the PSP."""
    try:
        d = json.loads(verdicts_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    v0 = d.get("_v", 1)
    if v0 < VERDICTS_VERSION:
        stale = ({"Unreal Engine"} if v0 < 3 else set()) | ({detect.BROWSER_ONLY} if v0 < 2 else set()) | {"GameMaker"}
        d = {k: v for k, v in d.items() if v not in stale and not k.startswith("_")}
    return d


def remember_verdict(game: ItchGame, engine: str) -> None:
    d = load_verdicts()
    d["_v"] = VERDICTS_VERSION
    if game.game_id is not None:
        d[f"id:{game.game_id}"] = engine
    if game.url:
        d[f"url:{game.url.rstrip('/').lower()}"] = engine
    f = verdicts_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        os.replace(tmp, f)
    except OSError:
        pass


def verdict_for(game: ItchGame, verdicts: Optional[dict] = None) -> str:
    """The remembered engine name for this game ("" when none)."""
    d = load_verdicts() if verdicts is None else verdicts
    if game.game_id is not None and f"id:{game.game_id}" in d:
        return str(d[f"id:{game.game_id}"])
    return str(d.get(f"url:{game.url.rstrip('/').lower()}", "")) if game.url else ""


def verdict_chip(engine: str) -> str:
    return "Browser game – won't run on PSP" if engine == detect.BROWSER_ONLY else f"{engine} – won't run on PSP"


# ------------------------------------------------------------------ itch.io search results: which can run?
# data.json tag (normalised by _tag_key) → the system PSPURP runs it on
RUNNABLE_TAGS = {
    "easyrpg": "EasyRPG", "madewitheasyrpg": "EasyRPG",
    "rpgmaker2000": "RPG Maker 2000", "rpgmaker2003": "RPG Maker 2003", "rpgm2k": "RPG Maker 2000",
    "rpgm2k3": "RPG Maker 2003", "rm2k": "RPG Maker 2000", "rm2k3": "RPG Maker 2003",
    "pico8": "PICO-8", "madewithpico8": "PICO-8",
    "tic80": "TIC-80", "madewithtic80": "TIC-80",
    "bitsy": "Bitsy", "madewithbitsy": "Bitsy",
    "love2d": "LÖVE", "löve": "LÖVE", "madewithlove2d": "LÖVE",
    "adventuregamestudio": "AGS", "madewithadventuregamestudio": "AGS", "ags": "AGS",
    "renpy": "Ren'Py", "ren'py": "Ren'Py", "madewithrenpy": "Ren'Py",
    "godot": "Godot", "madewithgodot": "Godot", "godotengine": "Godot",
    "gamemaker": "GameMaker", "madewithgamemaker": "GameMaker", "gamemakerstudio": "GameMaker", "gamemakerstudio2": "GameMaker",
    "gbstudio": "Game Boy", "madewithgbstudio": "Game Boy", "gameboy": "Game Boy", "gbc": "Game Boy",
    "gameboycolor": "Game Boy",
    "gba": "Game Boy Advance", "gameboyadvance": "Game Boy Advance",
    "nes": "NES", "nesmaker": "NES", "famicom": "NES",
}
_EXT_SYSTEMS = {".pck": "Godot", ".p8": "PICO-8", ".p8.png": "PICO-8", ".tic": "TIC-80", ".love": "LÖVE", ".bitsy": "Bitsy", ".gba": "Game Boy Advance",
                ".gb": "Game Boy", ".gbc": "Game Boy", ".nes": "NES"}
SEARCH_LOOKUPS = 20          # data.json / uploads lookups per search, at most
SEARCH_LOOKUP_DELAY = 0.3    # seconds between them (one at a time)


def runnable_system(tags=(), uploads: list[Upload] = ()) -> str:
    """The system an itch game runs on in PSPURP, from its tags or what itch found in its files; "" = none."""
    for t in tags or ():
        s = RUNNABLE_TAGS.get(_tag_key(t))
        if s and (s != "Ren'Py" or experimental_on()):
            return s
    for u in uploads or ():
        if "pico8" in u.engines or "pico8-cart" in u.flavors:
            return "PICO-8"
        if "love" in u.engines:
            return "LÖVE"
        if u.ext in _EXT_SYSTEMS:
            return _EXT_SYSTEMS[u.ext]
    return ""


def tags_cache_file() -> Path:
    return paths.app_cache_dir() / "itch-tags.json"


def _load_tags_cache() -> dict:
    try:
        d = json.loads(tags_cache_file().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_tags_cache(d: dict) -> None:
    f = tags_cache_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, f)
    except OSError:
        pass


@dataclass
class SearchResults:
    runnable: list = field(default_factory=list)   # ItchGame, best first, ``tags`` filled in
    hidden: list = field(default_factory=list)     # games PSPURP can't run
    unchecked: list = field(default_factory=list)  # past the lookup budget (or the lookup failed)


def search_runnable(client: ItchClient, query: str, http: Optional[Http] = None,
                    max_lookups: int = SEARCH_LOOKUPS, delay: float = SEARCH_LOOKUP_DELAY,
                    cancel: Optional[CancelToken] = None, sleep: Callable[[float], None] = time.sleep,
                    progress: Optional[ProgressFn] = None, known: Optional[dict] = None,
                    verdicts: Optional[Callable] = None) -> SearchResults:
    """itch's search, split into games PSPURP can run and the rest. Each result's public data.json tags are
    looked up (cached on disk), one at a time with a pause; when the tags say nothing, the files itch scanned are
    peeked at. At most ``max_lookups`` network lookups per search.

    Many games never name their engine on itch (no "Made with", no engine tag, and itch's file scan doesn't know
    Ren'Py builds), so what PSPURP already knows beats a "no" from tags and files (see :func:`known_engines`):
    ``known`` = ``{url key or "id:N": engine}`` (e.g. the library's itch-linked games) and the shared
    compatibility verdicts (``verdicts``, e.g. :func:`compat_cache.lookup`; one batched request, failures ignored;
    None = not asked)."""
    http = http or client.http
    games = client.search_games(query)
    cache = _load_tags_cache()
    out = SearchResults()
    lookups = 0
    changed = False
    for g in games:
        check(cancel)
        key = g.url.rstrip("/").lower()
        entry = cache.get(key)
        if entry is None:
            if lookups >= max_lookups:
                out.unchecked.append(g)
                continue
            if lookups:
                sleep(delay)
                check(cancel)
            lookups += 1
            try:
                data = game_page_data(g.url, http)
                tags = [str(t) for t in (data.get("tags") or [])]
            except (ItchError, ValueError, AttributeError):
                out.unchecked.append(g)
                continue
            if g.game_id is None and isinstance(data.get("id"), int):
                g.game_id = data["id"]
            system = runnable_system(tags)
            if not system and g.game_id is not None:   # nothing in the tags: peek at the files itch scanned
                if lookups >= max_lookups:
                    g.tags = tags
                    out.unchecked.append(g)
                    continue
                sleep(delay)
                check(cancel)
                lookups += 1
                try:
                    system = runnable_system((), client.uploads(g.game_id))
                except ItchError:
                    g.tags = tags
                    out.unchecked.append(g)
                    continue
            entry = cache[key] = {"tags": tags, "system": system}
            changed = True
        g.tags = list(entry.get("tags") or [])
        (out.runnable if entry.get("system") else out.hidden).append(g)
    if changed:
        _save_tags_cache(cache)
    if out.hidden:
        engines = known_engines(out.hidden, known, verdicts)
        moved = [g for g in out.hidden if _engine_system(engines.get(_known_key(g), ""))]
        if moved:
            ids = {id(g) for g in moved + out.runnable}
            out.runnable = [g for g in games if id(g) in ids]
            out.hidden = [g for g in out.hidden if id(g) not in ids]
    return out


def _known_key(g: ItchGame) -> str:
    return g.url.rstrip("/").lower()


def _engine_system(engine: str) -> str:
    """An engine name ("Ren'Py", "renpy", "PICO-8", …) → the system PSPURP runs it on ("" = none / not enabled)."""
    s = RUNNABLE_TAGS.get(_tag_key(engine or ""), "") or (engine if engine in RUNNABLE_TAGS.values() else "")
    return "" if s == "Ren'Py" and not experimental_on() else s


def known_engines(games: list, known: Optional[dict] = None, verdicts: Optional[Callable] = None) -> dict[str, str]:
    """``{url key: engine}`` for the games whose engine PSPURP knows without itch saying it: ``known`` (url key or
    "id:N" → engine, e.g. library records) first, then the shared compatibility verdicts (any verdict means a copy of
    PSPURP checked the game's files, so its engine is known)."""
    known = known or {}
    out: dict[str, str] = {}
    rest = []
    for g in games:
        k = _known_key(g)
        e = known.get(k) or (known.get(f"id:{g.game_id}") if g.game_id else "")
        if e:
            out[k] = str(e)
        else:
            rest.append(g)
    if rest and verdicts is not None:
        from . import compat_cache
        try:
            found = verdicts([compat_cache.itch_path(g.url) for g in rest], [g.game_id for g in rest if g.game_id])
        except Exception:   # noqa: BLE001 - verdicts are a bonus; the server being down must not break search
            found = {}
        by_id = {v.game_id: v.engine for vs in found.values() for v in vs if v.engine and v.game_id}
        for g in rest:
            vs = [v for v in found.get(compat_cache.itch_path(g.url), []) if v.engine]
            e = vs[0].engine if vs else by_id.get(g.game_id or 0, "")
            if e:
                out[_known_key(g)] = e
    return out


# ------------------------------------------------------------------ download + add
@dataclass
class DownloadPlan:
    game: ItchGame
    uploads: list       # suitable uploads, best first (len 0 = nothing to download; >1 = let the user pick)
    all_uploads: list = field(default_factory=list)
    system: str = ""    # "pico8" / "love" / "" (see guess_system): decides the order and the picker's wording


def prepare_download(client: ItchClient, game: ItchGame, progress: Optional[ProgressFn] = None,
                     cancel: Optional[CancelToken] = None, system: str = "") -> DownloadPlan:
    """Find the game id (if needed) and list the files that could be downloaded, best first for the game's
    system (``system`` = what the caller already knows, e.g. the PICO-8 list; else tags and uploads decide)."""
    if progress:
        progress(-1, "Asking itch.io about this game…")
    if game.game_id is None or game.from_index:
        # index games carry their id, but the index can be a day old: the page must still be there
        data = game_page_data(game.url, client.http)
        game.game_id = data["id"]
        game.from_index = False
        for t in data.get("tags") or []:
            if isinstance(t, str) and t not in game.tags:
                game.tags.append(t)
    check(cancel)
    if not game.owned and not game.is_free:
        raise ItchError("This game isn't free and you don't own it yet. Buy it on itch.io first, then come back.")
    ups = client.uploads(game.game_id, game.download_key_id)
    sysid, picked = plan_uploads(ups, game.tags, system)
    if sysid == "renpy" and not experimental_on():
        from .systems.renpy import DISABLED_MSG
        raise UnsupportedGameError(DISABLED_MSG, "Ren'Py")
    if sysid == "tic80" and not picked:
        emb = embedded_cart_upload(game.url, client.http)
        if emb is not None:
            ups = ups + [emb]
            picked = pick_uploads(ups, sysid)
    return DownloadPlan(game=game, uploads=picked, all_uploads=ups, system=sysid)


_UNSET = object()


def precheck_upload(client: ItchClient, game: ItchGame, upload: Upload, url: str, names=_UNSET) -> None:
    """Before pulling hundreds of MB: peek at a zip's table of contents (two small Range requests).
    Raises ``UnsupportedGameError`` naming the engine when it clearly isn't an RPG Maker 2000/2003 game
    (and remembers that verdict). Silently does nothing when the peek isn't possible. ``names`` = a listing
    already fetched (``None``: it couldn't be)."""
    if upload.ext != ".zip":
        return
    if names is _UNSET:
        names = zip_listing(url, client.http)
    if names is None:
        return
    if detect.has_2k_markers(names):
        return
    from . import systems
    if systems.detect_from_names(names) is not None:
        return                        # a ROM, cart, Bitsy data or LÖVE game (also a love.js export) inside: fine
    from .systems import webexport
    if webexport.pico8_names(names):
        return                        # page + one script: maybe a PICO-8 web export (the import takes the cart out)
    engine = detect.engine_from_names(names)
    if engine is None and upload.is_html and not any(n.lower().endswith((".html", ".htm")) for n in names):
        engine = detect.BROWSER_ONLY   # an HTML5 build with no page at all: not something we can play
    if engine is None:
        return
    remember_verdict(game, engine)
    raise UnsupportedGameError(detect.engine_message(engine, game.title), engine)


def download_upload(client: ItchClient, game: ItchGame, upload: Upload, dest_dir: Path,
                    progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
                    chunk: int = 256 * 1024, url: str = "") -> Path:
    """Stream one upload into ``dest_dir`` with progress and cancel. Returns the file path."""
    rep = Reporter(progress)
    rep(-1, "Starting the download…")
    url = url or client.download_url(upload, game.game_id, game.download_key_id)
    check(cancel)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # the name comes from the server: keep only the last part (either slash) and make it a plain file name
    name = upload.filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = safe_file_part(name) if name not in ("", ".", "..") else f"upload-{upload.id}.zip"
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


def _pico8_native_listing(names: list[str]) -> bool:
    from .systems.pico8 import is_cart, is_native_export
    return is_native_export(names) and not any(is_cart(n.rsplit("/", 1)[-1]) for n in names)


def _better_pico8_upload(client: ItchClient, game: ItchGame, current: Upload,
                         cancel: Optional[CancelToken] = None) -> Optional[tuple[Upload, str]]:
    """(upload, its download url) of the game's carts or browser version, checked by peeking inside zips; None
    when the game has neither (the PC version is used then: its carts are taken out of data.pod)."""
    from .systems import webexport
    from .systems.pico8 import is_cart
    try:
        ups = client.uploads(game.game_id, game.download_key_id) if game.game_id is not None else []
    except ItchError:
        return None
    for u in pick_uploads(ups, "pico8"):
        check(cancel)
        if u.id == current.id or _pico8_tier(u) == 4:
            continue
        try:
            url = client.download_url(u, game.game_id, game.download_key_id)
        except ItchError:
            continue
        if u.ext == ".zip":
            names = zip_listing(url, client.http)
            if names is not None and not (any(is_cart(n.rsplit("/", 1)[-1]) for n in names)
                                          or webexport.pico8_names(names)):
                continue
        return u, url
    return None


def _share_check(game: ItchGame, upload: Upload, chk) -> None:
    """The import's compatibility check → the shared verdict cache (background, opt-out; core/compat_cache.py)."""
    if chk is None or not getattr(chk, "analyzer", ""):
        return
    from . import compat_cache
    compat_cache.report_in_background(compat_cache.report_payload(
        game.url, game.game_id, "renpy", upload.id, upload.build_id, chk.analyzer, chk.verdict, chk.codes))


def download_and_import(client: ItchClient, game: ItchGame, upload: Upload, library: Library,
                        rtp_dir: Optional[Path] = None, progress: Optional[ProgressFn] = None, auto_rtp: bool = False,
                        cancel: Optional[CancelToken] = None, _tried: bool = False, _url: str = "",
                        ask: Optional[Callable] = None, ram_mb: Optional[int] = None) -> GameRecord:
    """Download → unpack → convert → ready, as one job; progress runs 0..1 across all steps. ``ask``, ``ram_mb``: import_game's.

    A PICO-8 game's PC version (seen in the zip's listing: data.pod) is swapped for its carts or browser
    version when the game has one (``rec.source`` names the file really used)."""
    from .importer import import_game  # local import: importer is heavier and this keeps module load light

    rep = Reporter(progress)
    work = library.tmp_dir / ("itch-" + uuid.uuid4().hex[:8])
    try:
        rep(-1, "Checking what's in the download…")
        url = _url or client.download_url(upload, game.game_id, game.download_key_id)
        check(cancel)
        names = zip_listing(url, client.http) if upload.ext == ".zip" else None
        check(cancel)
        if names is not None and _pico8_native_listing(names) and not _tried:
            # the PICO-8 PC version (player + data.pod): the game's carts or browser version is the better download
            better = _better_pico8_upload(client, game, upload, cancel)
            if better is not None:
                return download_and_import(client, game, better[0], library, rtp_dir, progress, auto_rtp, cancel,
                                           _tried=True, _url=better[1], ask=ask, ram_mb=ram_mb)
        precheck_upload(client, game, upload, url, names)
        check(cancel)
        file = download_upload(client, game, upload, work, rep.sub(0.0, 0.45), cancel, url=url)
        check(cancel)
        try:
            rec = import_game(file, library, rtp_dir=rtp_dir, progress=rep.sub(0.45, 1.0), cancel=cancel,
                              auto_rtp=auto_rtp, ask=ask, ram_mb=ram_mb)
        except UnsupportedGameError as e:
            _share_check(game, upload, getattr(e, "check", None))
            if e.engine and e.engine != "GameMaker":        # that one is about this download, and its own sentence says what
                remember_verdict(game, e.engine)
                raise UnsupportedGameError(detect.engine_message(e.engine, game.title), e.engine) from e
            raise
        except NoGameFoundError as e:
            if upload.is_html or upload.ext in (".html", ".htm"):
                # a browser game that is neither an EasyRPG web build nor a Bitsy page: remembered, so the card greys
                remember_verdict(game, detect.BROWSER_ONLY)
                raise UnsupportedGameError(detect.engine_message(detect.BROWSER_ONLY, game.title),
                                           detect.BROWSER_ONLY) from e
            raise
        if (not _tried and rec.system == "pico8"
                and any(i.get("code") == "pico8_missing_include" for i in (rec.report or {}).get("issues", []))):
            # the carts #include files this download doesn't have: the game's other carts / browser version
            better = _better_pico8_upload(client, game, upload, cancel)
            if better is not None:
                library.remove(rec.id)
                return download_and_import(client, game, better[0], library, rtp_dir, progress, auto_rtp, cancel,
                                           _tried=True, _url=better[1], ask=ask, ram_mb=ram_mb)
        rec.itch_url = game.url
        if game.game_id:
            rec.itch_game_id = int(game.game_id)
        if rec.system == "renpy":
            from .systems.renpy import read_info
            from .renpy_convert import CheckResult
            _share_check(game, upload, CheckResult.from_dict(read_info(library.game_dir(rec.id)).get("check") or {}))
        rec.source = f"itch.io: {upload.filename}"
        # enough to download the same files again after "Free up space on PC" (core/storage.py)
        rec.origin.update(itch_url=game.url, upload_id=upload.id, filename=upload.filename,
                          version=upload.updated_at or upload.created_at, upload_size=upload.size)
        if upload.build_id:
            rec.origin["build_id"] = upload.build_id
        if game.download_key_id:
            rec.origin["download_key_id"] = int(game.download_key_id)   # a bought game: its updates need the key
        if not rec.icon_source or getattr(rec.sys, "prefers_store_cover", False):
            if not _apply_cover(client, game, rec, library):
                rec.cover_pending = True     # offline / no cover in the feed: tried again at the next sync
        # Owner decision: the itch.io page title is the game's name (the internal title is often a
        # short folder-like name). Still editable in the game's details.
        if game.title and game.title.strip():
            rec.title = game.title.strip()
            rec.title_auto = False
        note = f"From itch.io: {game.url}"
        if note not in (rec.notes or ""):
            rec.notes = (rec.notes + "\n" if rec.notes else "") + note
        library.save()
        # controls: the code scan again, now with the page's "Controls:" text for labels (never fails the import)
        from .controls_detect import detect_at_import
        detect_at_import(library, rec, client.http, fetch_page=True)
        rep(1.0, f"“{rec.title}” is ready.")
        return rec
    finally:
        if work.exists():
            rmtree_force(work)


def _apply_cover(client: ItchClient, game: ItchGame, rec: GameRecord, library: Library) -> bool:
    """A game without a title screen of its own (ROMs, Bitsy…), or whose system prefers the store cover (PICO-8,
    TIC-80, AGS, LÖVE), gets the itch cover as icon and background. The search API often leaves ``cover_url``
    empty: the page's data.json is asked then. Best effort: False leaves the in-game picture / title card."""
    from .covers import apply_itch_cover
    try:
        url = game.cover_url or str(game_page_data(game.url, client.http).get("cover_image") or "")
        if not url:
            return False
        apply_itch_cover(library, rec, client.http, url)
        return True
    except Exception:  # noqa: BLE001 - cosmetic
        return False


def fetch_pending_covers(library: Library, http: Optional[Http] = None) -> list[str]:
    """Games marked ``cover_pending`` (a PICO-8 game whose icon was its sprite sheet, see
    ``Library._upgrade_pico8_images``) get their itch.io cover now: ``<page>/data.json`` → ``cover_image``. One try
    per game (the mark is cleared either way); a game without a cover keeps its title card. Returns the ids changed."""
    changed: list[str] = []
    pending = [r for r in library.games() if getattr(r, "cover_pending", False)]
    if not pending:
        return changed
    http = http or Http(timeout=8.0)
    for rec in pending:
        rec.cover_pending = False
        try:
            if rec.icon_box:
                continue      # cropped by hand since: kept
            url = (game_page_data(rec.itch_url, http).get("cover_image") or "") if rec.itch_url else ""
            if not url:
                continue
            from .covers import apply_itch_cover
            apply_itch_cover(library, rec, http, url)
            changed.append(rec.id)
        except Exception:  # noqa: BLE001 - cosmetic: the title card stays
            continue
    try:
        library.save()
    except OSError:
        pass
    return changed


def library_game_for(library: Library, game: ItchGame) -> Optional[GameRecord]:
    """The library record for this itch game: same page, same itch game id, or (games added by hand / from a
    memory stick) the same normalised title and author. See :mod:`library_match`."""
    from .library_match import match_game
    return match_game(game, library.games())[0]
