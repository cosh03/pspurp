"""PSPURP's own index of itch.io games, per engine, from the PSPURP server.

The server publishes one shard per engine (gzip TSV) on ``INDEX_HOST`` with a ``manifest.json`` listing them
(immutable file names, so a shard is fetched only when its etag changes), plus a daily delta on the Worker
(``<BASE_URL>/index/delta``). Without a manifest and without local data, the Worker's older
``/index/status`` + ``/index/<engine>`` endpoints are tried instead. The app keeps the shards it downloaded
under ``app_cache_dir()/game-index`` and appends each delta to them as one more gzip member, so a shard file is
always "the server's full shard, then newer rows" (a later row for the same game id replaces the earlier one).
Nothing here touches itch.io. No Qt.

``sync(http)`` is safe to call often: it asks the server at most every ``SYNC_EVERY`` seconds (unless forced)
and never throws away local data when the server can't be reached.
"""
from __future__ import annotations

import email.utils
import gzip
import json
import os
import re
import threading
import time
import unicodedata
import zlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from . import paths
from . import itch
from .itch import PAGE_SIZE, PRICES, FeedFilters, ItchGame

INDEX_ENV = "PSPURP_INDEX"          # "off": never sync (tests); a URL: another server
INDEX_HOST = "https://index.pspurp.quire-studio.com"   # where the shards + manifest.json live (R2)
SYNC_EVERY = 4 * 3600              # seconds between two manifest checks (unless forced)
DELTA_EVERY = 24 * 3600            # a delta at most once a day (new games show up within a day)
# orders the index can sort ("" = Popular, by the server's rank); Top rated / Top sellers stay itch feeds
INDEX_ORDERS = ("", "newest", "updated", "price", "title")
CATCH_UP_EVERY = 3600       # itch's newest feed per engine at most hourly, for games newer than the index
CATCH_UP_PAGES = 5          # newest-feed pages per catch-up at most (it stops at the first known game)
CATCH_UP_FILE = "provisional.tsv.gz"

# server engine → app source key. rpg-maker is split by its version tag (see ``source_key``).
ENGINE_SOURCES = {"easyrpg": "easyrpg", "gb-studio": "gbstudio", "pico-8": "pico8", "tic-80": "tic80",
                  "love2d": "love2d", "bitsy": "bitsy", "adventure-game-studio": "ags",
                  "renpy": "renpy", "gba": "gba", "nes": "nes", "nesmaker": "nesmaker"}   # Ren'Py: experimental source, shown only while Settings › Experimental engines is on
HIDDEN_ENGINES: frozenset = frozenset()   # engines the server indexes that the app neither downloads nor shows
RPGM_SOURCES = {"2000": "rm2000", "2003": "rm2003"}
RPGM_INCOMPATIBLE = frozenset({"xp", "vx", "vxace", "mv", "mz"})   # not RPG Maker 2000/2003: never offered
RPGM_UNKNOWN = "rpgmaker"
SERVED_SOURCES = frozenset(ENGINE_SOURCES.values()) | frozenset(RPGM_SOURCES.values()) | {RPGM_UNKNOWN}

PLATFORM_LETTERS = {"w": "windows", "m": "osx", "l": "linux", "a": "android", "h": "html"}
# Discover's genre filter → itch's genre label, folded
GENRE_LABELS = {"action": "action", "adventure": "adventure", "platformer": "platformer", "puzzle": "puzzle",
                "rpg": "role playing", "shooter": "shooter", "simulation": "simulation", "sports": "sports",
                "strategy": "strategy", "visual-novel": "visual novel", "other": "other"}
COLUMNS = ("id", "engine", "path", "title", "author", "genre", "price", "plat", "cover", "text", "created",
           "updated", "rpgm", "gone", "tags", "shots", "odd", "pop")   # v2: tags, shots, odd, pop (older rows lack them)
FORMAT_VERSION = 2   # the TSV format this app writes into its own shard files
# the engine families an "odd" flag names ("tags:unity", "tags:godot+unity") → how a person says them
ODD_FAMILIES = {"unity": "Unity", "godot": "Godot", "gamemaker": "GameMaker", "renpy": "Ren'Py",
                "rpgm-new": "a newer RPG Maker (MV/MZ)", "rpgm": "RPG Maker", "unreal": "Unreal", "construct": "Construct",
                "pico-8": "PICO-8", "love2d": "LÖVE", "bitsy": "Bitsy", "ags": "AGS", "twine": "Twine",
                "gb-studio": "GB Studio", "tic-80": "TIC-80", "easyrpg": "EasyRPG", "pygame": "Pygame"}


def manifest_url() -> str:
    """The shard manifest. ``PSPURP_INDEX=<url>`` points both it (``<url>/manifest.json``) and the Worker there."""
    env = os.environ.get(INDEX_ENV, "").strip()
    return (env.rstrip("/") if env.startswith("http") else INDEX_HOST) + "/manifest.json"


def shard_url(base: str, engine: str) -> str:
    """The Worker's older full-shard endpoint (used only when there's no manifest and no local data)."""
    return f"{base}/index/{engine}"


def odd_notes(odd: str, listed_as: str = "", app_name: str = "PSPURP") -> list[str]:
    """Plain warnings for a row's ``odd`` flags: the engine itch lists may be wrong, or there's only a browser build."""
    out = []
    for flag in (odd or "").split():
        if flag.startswith("tags:"):
            fams = [ODD_FAMILIES.get(x, x.replace("-", " ").title()) for x in flag[5:].split("+") if x]
            if fams:
                said = " and ".join(fams)
                where = f"itch lists this as made with {listed_as}" if listed_as else "itch lists the engine above"
                out.append(f"{where}, but its tags say {said}.")
        elif flag == "web-only":
            out.append(f"Only a browser version — {app_name} may not be able to use it.")
    return out


def base_url() -> str:
    env = os.environ.get(INDEX_ENV, "").strip()
    if env.startswith("http"):
        return env.rstrip("/")
    from .community import BASE_URL
    return BASE_URL


def disabled() -> bool:
    return os.environ.get(INDEX_ENV, "").strip().lower() == "off"


def today() -> int:
    return int(time.time() // 86400)


# ------------------------------------------------------------------ rows
@dataclass(frozen=True)
class Row:
    id: int          # itch's game id; 0 = unknown (the server's crawl reads feeds, which carry none)
    engine: str
    path: str
    title: str = ""
    author: str = ""
    genre: str = ""
    price: str = ""
    plat: str = ""
    cover: str = ""
    text: str = ""
    created: int = 0
    updated: int = 0
    rpgm: str = ""
    gone: bool = False
    tags: tuple = ()         # itch tag slugs (v2; empty until the server enriched the game)
    shots: int = -1          # screenshots on the page; -1 = unknown
    odd: str = ""            # space-separated flags: "tags:unity", "web-only"
    pop: int = 0             # popularity rank (1 = most popular; 100000+ = known from a tag list); 0 = unranked
    provisional: bool = False   # from itch's newest feed, until a shard or delta brings the real row

    @property
    def key(self) -> str:
        """Rows are keyed by their page path ("user/slug"): the server's feeds-only crawl has no itch ids."""
        return self.path.strip("/").lower()

    @property
    def url(self) -> str:
        user, _, slug = self.path.partition("/")
        return f"https://{user.lower()}.itch.io/{slug}" if user and slug else ""

    @property
    def source_key(self) -> str:
        """The Discover list this game belongs to; "" = not offered (other RPG Maker versions, hidden engines)."""
        if self.engine == "rpg-maker":
            v = self.rpgm.lower()
            if v in RPGM_SOURCES:
                return RPGM_SOURCES[v]
            return "" if v in RPGM_INCOMPATIBLE else RPGM_UNKNOWN
        return ENGINE_SOURCES.get(self.engine, "")

    @property
    def price_cents(self) -> int:
        digits = re.sub(r"[^\d.]", "", self.price)
        try:
            return int(round(float(digits) * 100)) if digits else 0
        except ValueError:
            return 0

    def game(self) -> ItchGame:
        return ItchGame(
            url=self.url, title=self.title, cover_url=self.cover, description=self.text, price_text=self.price,
            platforms=[PLATFORM_LETTERS[c] for c in self.plat if c in PLATFORM_LETTERS],
            created=email.utils.formatdate(self.created, usegmt=True) if self.created else "",
            updated=email.utils.formatdate(self.updated, usegmt=True) if self.updated else "",
            engines=[self.source_key] if self.source_key else [], game_id=self.id or None, author_name=self.author,
            tags=list(self.tags), index_tags=list(self.tags), odd=self.odd, from_index=True)


def _int(s: str) -> int:
    try:
        return int(s)
    except ValueError:
        return 0


def parse_tsv(text: str) -> list[Row]:
    """Rows of an index TSV. A line starting with ``#`` names the columns of the lines after it: ``#v1\\tid\\t…``
    (``v1`` is the format tag, not a column). Unknown columns are ignored, missing ones are empty."""
    cols: Sequence[str] = COLUMNS
    out: list[Row] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if line.startswith("#"):
            cols = line[1:].split("\t")
            if cols and re.fullmatch(r"v\d+", cols[0]):
                cols = cols[1:]
            continue
        f = dict(zip(cols, line.split("\t")))
        gid, engine, path = _int(f.get("id", "")), f.get("engine", "").strip(), f.get("path", "").strip().strip("/")
        if not engine or "/" not in path:
            continue
        out.append(Row(id=gid, engine=engine, path=path, title=f.get("title", ""), author=f.get("author", ""),
                       genre=f.get("genre", ""), price=f.get("price", ""), plat=f.get("plat", ""),
                       cover=f.get("cover", ""), text=f.get("text", ""), created=_int(f.get("created", "")),
                       updated=_int(f.get("updated", "")), rpgm=f.get("rpgm", "").strip(),
                       gone=f.get("gone", "").strip() not in ("", "0"),
                       tags=tuple(t for t in f.get("tags", "").strip().lower().split(",") if t),
                       shots=_int(f.get("shots", "").strip()) if f.get("shots", "").strip() else -1,
                       odd=f.get("odd", "").strip(), pop=_int(f.get("pop", "").strip())))
    return out


def unpack(body: bytes) -> str:
    """One or more concatenated gzip members (or plain text) → text."""
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    return body.decode("utf-8", "replace")


def _row_tsv(rows: Iterable[Row]) -> bytes:
    lines = [f"#v{FORMAT_VERSION}\t" + "\t".join(COLUMNS)]
    for r in rows:
        lines.append("\t".join([str(r.id or ""), r.engine, r.path, r.title, r.author, r.genre, r.price, r.plat,
                                r.cover, r.text, str(r.created), str(r.updated), r.rpgm, "1" if r.gone else "0",
                                ",".join(r.tags), "" if r.shots < 0 else str(r.shots), r.odd,
                                str(r.pop or "")]))
    return ("\n".join(lines) + "\n").encode("utf-8")


_PAGE = re.compile(r"https?://([a-z0-9_-]+)\.itch\.io/([^/?#]+)", re.I)


def row_of(g: ItchGame) -> Row:
    """Any game as a row, to put it in order among the index's."""
    return _feed_row(g, "") or Row(id=g.game_id or 0, engine="", path=g.url, title=g.title, price=g.price_text)


def _feed_row(g: ItchGame, engine: str) -> Optional[Row]:
    """An itch feed item as a provisional index row ("" fields where the feed says nothing)."""
    m = _PAGE.match(g.url or "")
    if not m:
        return None
    letters = {v: k for k, v in PLATFORM_LETTERS.items()}

    def ts(text: str) -> int:
        try:
            return int(email.utils.parsedate_to_datetime(text).timestamp()) if text else 0
        except (TypeError, ValueError, IndexError, OverflowError):
            return 0
    created = ts(g.created or g.published)
    return Row(id=g.game_id or 0, engine=engine, path=f"{m.group(1)}/{m.group(2)}", title=g.title,
               price=g.price_text, plat="".join(letters[p] for p in g.platforms if p in letters), cover=g.cover_url,
               text=g.description, created=created, updated=ts(g.updated) or created, provisional=True)


# ------------------------------------------------------------------ search helpers
def fold(text: str) -> str:
    """Lower case without accents: "Löve Ñame" → "love name"."""
    t = unicodedata.normalize("NFKD", (text or "").casefold())
    return "".join(c for c in t if not unicodedata.combining(c))


def tag_words(tags: Iterable[str]) -> str:
    """Tags as search text: "pixel-art" can be found as "pixel-art", "pixel art" or "pixelart"."""
    return " ".join(f"{t} {t.replace('-', ' ')} {t.replace('-', '')}" for t in tags)


def _words(text: str) -> list[str]:
    return fold(text).split()


# ------------------------------------------------------------------ the index
@dataclass
class SyncResult:
    ok: bool                 # the server answered (data is current)
    available: bool          # there is something to show (fresh or from an earlier sync)
    message: str = ""
    downloaded: tuple = ()   # engines whose full shard was fetched
    changed: bool = False    # the local data changed (a shard or delta rows came in)


class GameIndex:
    def __init__(self, root: Optional[Path] = None, url: Optional[str] = None,
                 clock: Callable[[], float] = time.time, manifest: Optional[str] = None) -> None:
        self.root = Path(root) if root else paths.app_cache_dir() / "game-index"
        self.url = (url or base_url()).rstrip("/")   # the Worker: delta (+ the old endpoints)
        self.manifest = manifest or manifest_url()
        self.clock = clock
        self.rows: dict[str, Row] = {}   # Row.key ("user/slug") → row
        self.state: dict = {}
        self.loaded = False
        self.last_error = ""
        self._lock = threading.Lock()
        self._sorted: dict[tuple, list[Row]] = {}
        self._folded: dict[str, tuple[str, str]] = {}   # key → (title, title + author + text), folded for search

    # --- local files -------------------------------------------------------------
    def _state_file(self) -> Path:
        return self.root / "state.json"

    def _shard_file(self, engine: str) -> Path:
        return self.root / (re.sub(r"[^a-z0-9-]", "_", engine.lower()) + ".tsv.gz")

    def _save_state(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self._state_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state), encoding="utf-8")
        os.replace(tmp, self._state_file())

    def load(self) -> bool:
        """Read the local shards (no network). True when there is any data."""
        try:
            self.state = json.loads(self._state_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {}
        if not isinstance(self.state, dict):
            self.state = {}
        rows: dict[str, Row] = {}
        for engine in sorted((self.state.get("engines") or {})):
            try:
                text = unpack(self._shard_file(engine).read_bytes())
            except (OSError, EOFError, zlib.error, gzip.BadGzipFile):
                self.state["engines"].pop(engine, None)
                continue
            for r in parse_tsv(text):
                rows[r.key] = r
        for r in self._read_provisional():   # games newer than the index, until the index has them
            if r.key not in rows:
                rows[r.key] = r
        self._swap(rows)
        self.loaded = True
        return self.ready

    def _swap(self, rows: dict[str, Row]) -> None:
        folded = {i: (fold(r.title), fold(f"{r.title} {r.author} {r.text} {tag_words(r.tags)}"))
                  for i, r in rows.items() if not r.gone}
        with self._lock:
            self.rows = rows
            self._folded = folded
            self._sorted = {}

    @property
    def ready(self) -> bool:
        return bool(self.rows)

    @property
    def count(self) -> int:
        return sum(1 for r in self.rows.values() if not r.gone and r.source_key)

    @property
    def day(self) -> int:
        return int(self.state.get("day") or 0)

    # --- sync ----------------------------------------------------------------------
    def due(self) -> bool:
        return self.clock() - float(self.state.get("checked") or 0) >= SYNC_EVERY

    def sync(self, http, force: bool = False) -> SyncResult:
        """Bring the local shards up to date. Any failure keeps what is there already."""
        if not self.loaded:
            self.load()
        if disabled():
            return SyncResult(False, self.ready, "The game index is turned off.")
        if not force and not self.due():
            return SyncResult(True, self.ready)
        try:
            res = self._sync(http)
        except Exception as e:   # noqa: BLE001 - offline, odd answers: the old data stays
            self.last_error = str(e) or e.__class__.__name__
            return SyncResult(False, self.ready, self.last_error)
        self.last_error = "" if res.ok else res.message
        return res

    def _get(self, http, path: str, headers: Optional[dict] = None):
        return http.get(self.url + path, headers={"Accept": "*/*", **(headers or {})})

    def _sync(self, http) -> SyncResult:
        try:
            r = http.get(self.manifest, headers={"Accept": "application/json"})
            m = json.loads(r.body.decode("utf-8")) if r.status == 200 else None
        except (itch.ItchError, ValueError, UnicodeDecodeError):
            m = None
        if not isinstance(m, dict) or not isinstance(m.get("engines"), dict):
            if self.ready:   # keep the local data; the manifest is asked again at the next sync
                self.state["checked"] = self.clock()
                self._save_state()
                return SyncResult(False, True, "The index manifest couldn't be read.")
            return self._sync_legacy(http)
        engines = {e: v for e, v in m["engines"].items() if e not in HIDDEN_ENGINES and isinstance(v, dict)
                   and v.get("url")}
        delta = str(m.get("delta") or "").split("?")[0] or f"{self.url}/index/delta"
        self.state["built"] = int(m.get("built") or 0)
        return self._apply_listing(http, engines, int(m.get("version") or 1), int(m.get("day") or 0), delta)

    def _sync_legacy(self, http) -> SyncResult:
        """No manifest and nothing local: the Worker's /index/status + /index/<engine> (kept small)."""
        r = self._get(http, "/index/status", {"Accept": "application/json"})
        if r.status != 200:
            return SyncResult(False, self.ready, f"index status: HTTP {r.status}")
        status = json.loads(r.body.decode("utf-8"))
        engines = {e: dict(v, url=shard_url(self.url, e)) for e, v in (status.get("engines") or {}).items()
                   if e not in HIDDEN_ENGINES and isinstance(v, dict)}
        return self._apply_listing(http, engines, int(status.get("version") or 1), int(status.get("day") or 0),
                                   f"{self.url}/index/delta")

    def _apply_listing(self, http, engines: dict, version: int, server_day: int, delta_url: str) -> SyncResult:
        """Fetch the shards whose etag changed (all of them after a format change), then at most once a day the
        delta since the local day (410: every shard again)."""
        local: dict = self.state.setdefault("engines", {})
        have = {e for e in local if self._shard_file(e).exists()}
        reformat = bool(have) and int(self.state.get("version") or 1) != version
        full = {e for e in engines if reformat or e not in have or engines[e].get("etag") != local[e].get("etag")}
        ok, downloaded = self._download(http, sorted(full), engines, local)
        news = False
        caught_up = not have or reformat   # the local rows are as of the server's day (else: as of the last delta)
        if not have and downloaded:   # fresh shards: the first delta is due a day from now
            self.state["delta_at"] = self.clock()
        if self.day and have and self.clock() - float(self.state.get("delta_at") or 0) >= DELTA_EVERY:
            self.state["delta_at"] = self.clock()
            d = http.get(f"{delta_url}?since={max(0, self.day - 1)}", headers={"Accept": "*/*"})
            if d.status == 200:
                news = self._apply_delta(parse_tsv(unpack(d.body)), {e for e in local if self._shard_file(e).exists()})
                caught_up = True
            elif d.status == 410:   # too far behind: whole shards (immutable names: the same file is fine)
                more_ok, more = self._download(http, sorted(set(engines) - set(downloaded)), engines, local)
                ok, downloaded, caught_up = ok and more_ok, downloaded + more, True
            else:
                ok = False
        flipped = False   # "complete": every list of the engine was walked to its end and nothing is pending
        for e, info in engines.items():
            if e in local and local[e].get("complete") != bool(info.get("complete")):
                local[e]["complete"] = bool(info.get("complete"))
                flipped = True
        if ok:
            if caught_up or not self.day:
                self.state["day"] = server_day or today()
            self.state["version"] = version
        self.state["checked"] = self.clock()
        self._save_state()
        if news or downloaded:
            self.load()
        return SyncResult(ok, self.ready, "" if ok else "Some of the index didn't download.", tuple(downloaded),
                          news or bool(downloaded) or flipped)

    def _download(self, http, names: list, engines: dict, local: dict) -> tuple[bool, list]:
        ok, done = True, []
        for e in names:
            g = http.get(engines[e]["url"], headers={"Accept": "application/gzip"})
            if g.status != 200 or not g.body:   # e.g. 404 while a new version is published: next sync
                ok = False
                continue
            try:
                unpack(g.body)   # unreadable shards are never stored
            except (OSError, EOFError, zlib.error):
                ok = False
                continue
            self.root.mkdir(parents=True, exist_ok=True)
            f = self._shard_file(e)
            tmp = f.with_suffix(".tmp")
            tmp.write_bytes(g.body)
            os.replace(tmp, f)
            local[e] = {"etag": engines[e].get("etag") or (g.headers or {}).get("etag") or "", "bytes": len(g.body),
                        "complete": local.get(e, {}).get("complete", False)}
            done.append(e)
        return ok, done

    def _apply_delta(self, rows: list[Row], have: set) -> bool:
        """Append the delta's rows to the shards they belong to as one more gzip member each. A game that moved
        to another engine gets its new row in the old shard too, so whichever shard is read last agrees."""
        if not rows:
            return False
        per: dict[str, list[Row]] = {}
        for r in rows:
            for e in {r.engine, getattr(self.rows.get(r.key), "engine", r.engine)}:
                if e in have:
                    per.setdefault(e, []).append(r)
        for e, rs in per.items():
            with open(self._shard_file(e), "ab") as fh:
                fh.write(gzip.compress(_row_tsv(rs)))
        return bool(per)

    # --- catch-up: itch's newest feed for games newer than the index --------------------
    def _read_provisional(self) -> list[Row]:
        try:
            return [replace(r, provisional=True) for r in parse_tsv(unpack((self.root / CATCH_UP_FILE).read_bytes()))]
        except (OSError, EOFError, zlib.error):
            return []

    @staticmethod
    def feed_path(engine: str) -> str:
        """The itch list whose newest feed has an engine's new games (made-with, or the tag list for retro)."""
        if engine == "rpg-maker":
            return "made-with-rpg-maker"
        src = itch.SOURCES_BY_KEY.get(ENGINE_SOURCES.get(engine, ""))
        return src.path if src is not None else ""

    def behind(self, engine: str) -> bool:
        """The local copy may miss games from the last hour: its newest game or the manifest is over an hour old."""
        now = self.clock()
        newest = max((r.created for r in self.rows.values() if r.engine == engine), default=0)
        return newest < now - CATCH_UP_EVERY or float(self.state.get("built") or 0) < now - CATCH_UP_EVERY

    def catch_up(self, http, engines: Iterable[str], sleep: Callable[[float], None] = time.sleep) -> int:
        """Read itch's newest feed of each engine (page 1, 2…) until a game the index knows shows up; the new
        games join as provisional rows. At most hourly per engine; any error ends that engine's turn.
        Returns how many games were added."""
        if disabled() or not self.ready:
            return 0
        done: dict = self.state.setdefault("catch_up", {})
        found: dict[str, Row] = {}
        asked = False
        for e in sorted(set(engines)):
            path = self.feed_path(e)
            if (not path or e not in (self.state.get("engines") or {}) or not self.behind(e)
                    or self.clock() - float(done.get(e) or 0) < CATCH_UP_EVERY):
                continue
            done[e] = self.clock()
            newest = max((r.created for r in self.rows.values() if r.engine == e and not r.provisional), default=0)
            for page in range(1, CATCH_UP_PAGES + 1):
                if asked:
                    sleep(itch.FEED_GAP)
                asked = True
                url = itch.feed_url(path, page, FeedFilters(sort="newest"))
                try:
                    r = http.get(url, headers={"Accept": "application/rss+xml, text/xml, */*"})
                    games = itch.parse_feed(r.body) if r.status == 200 else None
                except Exception:   # noqa: BLE001 - offline / odd answer: this engine waits an hour
                    games = None
                if not games:
                    break
                known = False
                for g in games:
                    row = _feed_row(g, e)
                    if row is None:
                        continue
                    have = self.rows.get(row.key)
                    if have is not None or (newest and row.created and row.created <= newest):
                        known = True
                        break
                    found.setdefault(row.key, row)
                if known or len(games) < PAGE_SIZE:
                    break
        self._save_state()
        if not found:
            return 0
        keep = {r.key: r for r in self._read_provisional()}
        keep.update(found)
        rows = dict(self.rows)
        for k, r in keep.items():
            if k not in rows or rows[k].provisional:
                rows[k] = r
        prov = [r for k, r in keep.items() if rows.get(k) is r]   # drop those a shard / delta brought meanwhile
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / (CATCH_UP_FILE + ".tmp")
        tmp.write_bytes(gzip.compress(_row_tsv(prov)))
        os.replace(tmp, self.root / CATCH_UP_FILE)
        self._swap(rows)
        return len(found)

    # --- queries -------------------------------------------------------------------
    def serves(self, source_key: str) -> bool:
        return source_key in SERVED_SOURCES

    @staticmethod
    def can_filter(filters: Optional[FeedFilters]) -> bool:
        """Every filter set is one the index has data for (not "On sale"; tags are matched locally)."""
        f = filters or FeedFilters()
        return f.price != "on-sale" and (not f.price or f.price in dict(PRICES))

    @staticmethod
    def engine_of(source_key: str) -> str:
        """The server engine (shard) a Discover source's games come from."""
        if source_key in RPGM_SOURCES.values() or source_key == RPGM_UNKNOWN:
            return "rpg-maker"
        return next((e for e, k in ENGINE_SOURCES.items() if k == source_key), "")

    def complete(self, source_key: str) -> bool:
        """The server finished walking every itch list of this source's engine: its shard is the whole list."""
        info = (self.state.get("engines") or {}).get(self.engine_of(source_key)) or {}
        return bool(info.get("complete"))

    def has_data(self, source_key: str) -> bool:
        """There is a local copy of this source's engine (complete or still filling)."""
        return self.ready and self.serves(source_key) and self.engine_of(source_key) in (self.state.get("engines") or {})

    def row(self, url: str, game_id: int = 0) -> Optional[Row]:
        """The index's row of one itch.io page (or, without its address, of an itch game id)."""
        with self._lock:
            rows = self.rows
        if url:
            m = _PAGE.match(url)
            r = rows.get(f"{m.group(1)}/{m.group(2)}".lower()) if m else None
        else:
            r = next((x for x in rows.values() if x.id == game_id), None) if game_id else None
        return None if r is None or r.gone else r

    def keeps(self, row: Row, source_keys: Iterable[str], filters: FeedFilters) -> bool:
        """Is the game in the list these sources and filters give?"""
        return self._keep(row, frozenset(source_keys), filters)

    @staticmethod
    def tag_filters(f: FeedFilters) -> FeedFilters:
        """What the index can do with a tag filter: itch-only orders fall back to Popular, "On sale" to paid."""
        return replace(f, sort=f.sort if f.sort in INDEX_ORDERS else "", price="store" if f.price == "on-sale" else f.price)

    def untagged(self, source_keys: Iterable[str]) -> int:
        """Games of these sources the server hasn't read the tags of yet."""
        keys = frozenset(source_keys)
        return sum(1 for r in self.rows.values() if not r.gone and not r.tags and r.source_key in keys)

    def can_serve(self, source_key: str, filters: Optional[FeedFilters]) -> bool:
        """The index can give this list in this order (ranked orders stay itch feeds; an engine the server is
        still filling stays an itch feed too, its shard would be a partial list)."""
        f = filters or FeedFilters()
        return (self.ready and self.serves(source_key) and self.complete(source_key) and f.sort in INDEX_ORDERS
                and self.can_filter(f))

    @staticmethod
    def _keep(r: Row, keys: frozenset, f: FeedFilters) -> bool:
        if r.gone or r.source_key not in keys:
            return False
        if f.windows_only and "w" not in r.plat:
            return False
        if f.price == "free" and r.price_cents:
            return False
        if f.price == "store" and not r.price_cents:
            return False
        if f.genre and fold(r.genre) != GENRE_LABELS.get(f.genre, f.genre):
            return False
        if f.tags and not all(t in r.tags for t in f.tags):   # every tag, like itch's tag filter
            return False
        return True

    @staticmethod
    def order_key(order: str) -> Callable[[Row], tuple]:
        if order == "":     # Popular: ranked games by rank, then the unranked ones, recently updated first
            return lambda r: (r.pop == 0, r.pop, -(r.updated or r.created), r.path)
        if order == "newest":
            return lambda r: (r.created == 0, -r.created, r.path)
        if order == "updated":
            return lambda r: (not (r.updated or r.created), -(r.updated or r.created), r.path)
        if order == "price":
            return lambda r: (r.price_cents, fold(r.title), r.path)
        return lambda r: (fold(r.title), r.path)

    def _rows(self, source_keys: Iterable[str], filters: Optional[FeedFilters], order: str) -> list[Row]:
        f = filters or FeedFilters()
        keys = frozenset(source_keys)
        ck = (keys, f.windows_only, f.price, f.genre, tuple(sorted(f.tags)), order)
        with self._lock:
            got = self._sorted.get(ck)
            rows = self.rows
        if got is None:
            got = sorted((r for r in rows.values() if self._keep(r, keys, f)), key=self.order_key(order))
            with self._lock:
                if rows is self.rows:
                    self._sorted[ck] = got
        return got

    def query(self, source_keys: Iterable[str], filters: Optional[FeedFilters] = None, text: str = "",
              order: Optional[str] = None, page: int = 0) -> list[ItchGame]:
        """Games of these Discover sources (newest first unless ``order`` / the filters' sort says otherwise).
        With ``text``: only games whose title, author or description hold every word, title matches first.
        ``page`` ≥ 1 gives that page of ``PAGE_SIZE`` games (short page = the end); 0 gives them all."""
        f = filters or FeedFilters()
        if order is None:
            order = f.sort if f.sort in INDEX_ORDERS else "newest"
        rows = self._rows(source_keys, f, order)
        if text.strip():
            rows = self._match(rows, text, self._folded)
        if page >= 1:
            rows = rows[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
        return [r.game() for r in rows]

    def page(self, source_key: str, filters: Optional[FeedFilters], page: int) -> list[ItchGame]:
        return self.query([source_key], filters, page=page)

    @staticmethod
    def _match(rows: list[Row], text: str, folded: dict) -> list[Row]:
        words = _words(text)
        if not words:
            return list(rows)
        title_hits, other = [], []
        for r in rows:
            title, hay = folded.get(r.key) or (fold(r.title), fold(f"{r.title} {r.author} {r.text}"))
            if all(w in hay for w in words):
                (title_hits if all(w in title for w in words) else other).append(r)
        return title_hits + other

    def tag_counts(self, source_keys: Iterable[str], filters: Optional[FeedFilters] = None) -> list[tuple[str, int]]:
        """(tag, games) over these sources' games (and ``filters``, its tags included), most used first."""
        counts: dict[str, int] = {}
        for r in self._rows(source_keys, filters, "title"):
            for t in r.tags:
                counts[t] = counts.get(t, 0) + 1
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    def search(self, text: str, limit: int = 50) -> list[ItchGame]:
        """Every offered game (all engines) matching ``text``; title matches first."""
        return self.query(SERVED_SOURCES, None, text)[:limit]

    def summary(self, source_keys: Iterable[str] = ()) -> str:
        """'Index: 45,210 games · updated today' (or why it isn't there); "· still filling" when one of
        ``source_keys`` is an engine the server hasn't finished."""
        if not self.ready:
            return "itch.io feeds (index unavailable)"
        age = today() - self.day if self.day else -1
        when = ("updated today" if age == 0 else "updated yesterday" if age == 1 else
                f"updated {age} days ago" if age > 1 else "not updated yet")
        filling = any(self.serves(k) and not self.complete(k) for k in source_keys)
        return f"Index: {self.count:,} games · {when}" + (" · still filling" if filling else "")


_default: Optional[GameIndex] = None


def default_index(load: bool = True) -> GameIndex:
    """The app-wide index (local files only until someone calls ``sync``). Follows PSPURP_HOME (tests)."""
    global _default
    root = paths.app_cache_dir() / "game-index"
    if _default is None or _default.root != root:
        _default = GameIndex(root)
    if load and not _default.loaded:
        _default.load()
    return _default
