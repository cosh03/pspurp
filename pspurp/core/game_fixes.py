"""Fix packs for single games: the signed index, which pack fits a game, and what was done to each game
(docs/GAME-FIXES.md). The packs themselves: :mod:`pspurp.core.fix_pack`; the Godot part: :mod:`pspurp.core.godot_fix`.

Nothing here stops a game from being added: without an index, a network or a fitting pack it is as if this file weren't
there. Only the whole index is asked for; no request says which game it is for.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import contextvars
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

from . import fix_pack, paths
from .atomic import atomic_write_json
from .errors import Cancelled, PSPURPError
from .fix_pack import PackError
from .jobs import CancelToken
from .version import USER_AGENT

BASE_URL = "https://raw.githubusercontent.com/cosh03/pspurp-fixes/main/"
URL_ENV = "PSPURP_FIXES_URL"             # another index, for tests and people who write packs (http(s): or file:)
INDEX = "index.signed"
SIGNED = b"PSPURP fixes index 1\n"       # goes in front of the index in what is signed
# {key id: Ed25519 public key, hex}. KEYS: the real ones, their private halves are kept outside every repo. Empty = the
# whole feature rests. A new key goes beside the old one: apps already out know only the old. TEST_KEYS: only with URL_ENV,
# never in a packaged app.
KEYS: dict[str, str] = {"fixes-1": "7357c50f0d5e7918d69ab2ec4f278a39d24feeb3fa4f8e35f3ed5d360fbe7b6c"}
TEST_KEYS: dict[str, str] = {"test-1": "8faafd548e3c5b06cd6a230e68e2db6bcfd6852c1b4b76d1a1d57652262aeb70"}

FRESH_S = 600                            # an index this young isn't asked for again; as long after a failed try
INDEX_TIMEOUT, PACK_TIMEOUT = 5.0, 30.0
DONE_FILE, CHOICE_FILE = "fix.json", "fix-options.json"      # in games/<id>/ (backup_items knows both)

Fetch = Callable[[str, int, float], bytes]
_LOCK, _ASKING = threading.RLock(), threading.Lock()
_tried: dict[str, float] = {}            # {address: time.monotonic() of the last try}


# --------------------------------------------------------------------------------------------- where and who
def _custom() -> str:
    url = "" if getattr(sys, "frozen", False) else os.environ.get(URL_ENV, "").strip()
    return url and url.rstrip("/") + "/"


def base_url() -> str:
    return _custom() or BASE_URL


def keys() -> dict[str, str]:
    return {**KEYS, **TEST_KEYS} if _custom() else dict(KEYS)


def folder() -> Path:
    """The kept index, what was seen, and the packs. A test index has its own: its numbers mustn't count for the real one."""
    return paths.app_data_dir() / ("game-fixes-test" if _custom() else "game-fixes")


# --------------------------------------------------------------------------------------------- the index
def verify(blob: bytes, known: dict[str, str]) -> bytes:
    """The JSON in an ``index.signed`` whose signature is right, else PackError."""
    head, _, body = blob.partition(b"\n")
    m = re.fullmatch(rb"pspurp-fixes 1 ([A-Za-z0-9._-]{1,40}) ([A-Za-z0-9+/=]{88})", head)
    if not m:
        raise PackError("the list of fixes is damaged")
    pub = known.get(m[1].decode())
    if pub is None:
        raise PackError("the list of fixes is signed with a key PSPURP doesn't know")
    from Cryptodome.Signature import eddsa
    try:
        eddsa.new(eddsa.import_public_key(bytes.fromhex(pub)), "rfc8032").verify(SIGNED + body, base64.b64decode(m[2], validate=True))
    except (ValueError, binascii.Error):
        raise PackError("the signature of the list of fixes is wrong") from None
    return body


@dataclass(frozen=True)
class Index:
    serial: int
    packs: tuple = ()
    body: bytes = b""

    def pack(self, pid: str) -> Optional[dict]:
        return next((p for p in self.packs if p["id"] == pid), None)


def parse_index(body: bytes) -> Index:
    d = fix_pack.parse_json(body, "the list of fixes")
    ok = (isinstance(d, dict) and d.get("format") == 1 and type(d.get("serial")) is int and 0 < d["serial"] < 1 << 53
          and isinstance(d.get("packs"), list) and len(d["packs"]) <= 5000)
    if not ok:
        raise PackError("the list of fixes is damaged or needs a newer PSPURP")
    packs, ids = [], set()
    for e in d["packs"]:
        try:                        # one this version can't read doesn't take the others with it
            h = fix_pack.check_head(e)
            fix_pack.safe_rel(e.get("url"))
            size, sha = e.get("size"), e.get("sha256")
            if type(size) is not int or not 0 < size <= fix_pack.MAX_PACK or not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
                raise PackError("no checksum")
        except (PackError, AttributeError, TypeError):
            continue
        if h["id"] not in ids:
            ids.add(h["id"])
            packs.append({**h, "url": e["url"], "size": size, "sha256": sha})
    return Index(d["serial"], tuple(packs), body)


def _seen() -> int:
    try:
        n = json.loads((folder() / "seen.json").read_text(encoding="utf-8")).get("serial")
        return n if type(n) is int and n > 0 else 0
    except (OSError, ValueError, AttributeError):
        return 0


def kept_index() -> Optional[Index]:
    """The index from last time, checked anew (its signature too), or None."""
    with _LOCK:
        try:
            idx = parse_index(verify((folder() / INDEX).read_bytes(), keys()))
        except (OSError, PSPURPError, ImportError):
            return None
        return idx if idx.serial >= _seen() else None


def take_index(blob: bytes) -> Index:
    """Check a fetched index and keep it. PackError for a wrong signature, an older one, damage: the kept one stays."""
    idx = parse_index(verify(blob, keys()))
    with _LOCK:
        have, seen = kept_index(), _seen()
        if idx.serial < max(seen, have.serial if have else 0):
            raise PackError("the list of fixes is older than the one PSPURP has")
        if have and idx.serial == have.serial and idx.body != have.body:
            raise PackError("the list of fixes changed without a new number")
        d = folder()
        d.mkdir(parents=True, exist_ok=True)
        if idx.serial > seen:       # first: a stop in between leaves no index, never one that counts for less
            atomic_write_json(d / "seen.json", {"serial": idx.serial})
        _put(d / INDEX, blob)
    return idx


def _put(p: Path, data: bytes) -> None:
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def _fetch(url: str, most: int, timeout: float) -> bytes:
    ok = ("https://", "http://", "file://") if _custom() else ("https://",)
    if not url.startswith(ok):
        raise OSError("this address isn't allowed")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - the fixed address, or the tester's own
        return r.read(most + 1)


def _bounded(url: str, most: int, timeout: float, cancel: Optional[CancelToken], fetch: Optional[Fetch]) -> bytes:
    """The file at ``url``, or OSError at the latest after ``timeout`` seconds: a name lookup or a server that sends a
    byte now and then would hold a plain request for minutes. The thread left behind ends with its own request."""
    out: list = []

    def run() -> None:
        try:
            out.append((fetch or _fetch)(url, most, timeout))
        except Exception as e:  # noqa: BLE001 - told to the caller below
            out.append(e)
    t = threading.Thread(target=run, name="game-fixes", daemon=True)
    end = time.monotonic() + timeout
    t.start()
    while t.is_alive() and time.monotonic() < end:
        t.join(0.05)
        if cancel is not None and cancel.cancelled:
            raise Cancelled()
    got = out[0] if out else TimeoutError("no answer in time")
    if isinstance(got, Exception):
        raise got if isinstance(got, OSError) else OSError(str(got))
    if len(got) > most:
        raise OSError("the file is too large")
    return got


def index(refresh: bool = True, cancel: Optional[CancelToken] = None, fetch: Optional[Fetch] = None) -> Optional[Index]:
    """The newest index there is: a fetched one, else the kept one, else None. Never raises but Cancelled."""
    if not keys():
        return None
    url = base_url() + INDEX
    if refresh:
        with _ASKING:           # several games at once: one request, the others wait for it (INDEX_TIMEOUT at most)
            if url not in _tried or time.monotonic() - _tried[url] > FRESH_S:
                try:
                    blob = _bounded(url, fix_pack.MAX_JSON + 200, INDEX_TIMEOUT, cancel, fetch)
                    _tried[url] = time.monotonic()
                    return take_index(blob)
                except Cancelled:
                    raise
                except (OSError, PSPURPError, ImportError):
                    _tried[url] = time.monotonic()
    return kept_index()


# --------------------------------------------------------------------------------------------- does one fit?
@dataclass(frozen=True)
class Found:
    pack: Optional[dict] = None       # the index entry whose original files are all there
    near: Optional[dict] = None       # else one that knows a file's name, not its content


def _sha256(p: Path, cancel: Optional[CancelToken]) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while b := f.read(1 << 20):
            if cancel is not None and cancel.cancelled:
                raise Cancelled()
            h.update(b)
    return h.hexdigest()


def find(root: Path | list | dict, engine: str, idx: Optional[Index], cancel: Optional[CancelToken] = None) -> Found:
    """The pack for the original game files under ``root`` (a folder, or a list of folders and files). Only files of a size
    the index names are read. Or their list, {path: [size, SHA-256, …]}, for originals that aren't on this PC
    (GameSystem.fix_source): nothing is read then."""
    mine = [p for p in idx.packs if p["engine"] == engine] if idx else []
    if not mine:
        return Found()
    from .systems.base import _skip, walk_files
    sizes: dict[int, list[Path]] = {}
    names = set()
    shas: dict[Path, str] = {}
    if isinstance(root, dict):
        for rel, f in root.items():
            p = Path(rel)
            if len(p.parts) > 13 or _skip(p.parts[:-1]) or p.name.startswith("._"):         # as walk_files leaves out
                continue
            with contextlib.suppress(TypeError, LookupError):
                shas[p] = str(f[1])
                sizes.setdefault(f[0], []).append(p)
                names.add(p.name.casefold())
    else:
        for r in map(Path, root if isinstance(root, list) else [root]):
            for p in ([r] if r.is_file() else walk_files(r, max_depth=12, limit=100000)):
                with contextlib.suppress(OSError):
                    sizes.setdefault(p.stat().st_size, []).append(p)
                    names.add(p.name.casefold())

    def there(f: dict) -> bool:
        for p in sizes.get(f["size"], ()):
            if p not in shas:
                try:
                    shas[p] = _sha256(p, cancel)
                except OSError:
                    shas[p] = ""
            if shas[p] == f["sha256"]:
                return True
        return False
    hit = next((p for p in mine if all(there(f) for f in p["files"])), None)
    if hit:
        return Found(hit)
    return Found(None, next((p for p in mine if any(n.casefold() in names for n in p["names"])), None))


def look(root: Path | dict, engine: str, refresh: bool = True, progress=None, cancel: Optional[CancelToken] = None) -> Found:
    """For the page of a game in the library: is there a fix for it? Never raises but Cancelled."""
    try:
        return find(root, engine, index(refresh, cancel), cancel)
    except OSError:
        return Found()


def load(entry: dict, cancel: Optional[CancelToken] = None, fetch: Optional[Fetch] = None) -> fix_pack.Pack:
    """The pack of an index entry, from the kept packs or downloaded; its checksum is compared either way."""
    p = folder() / "packs" / f"{entry['sha256']}.zip"

    def right(d: bytes) -> bool:
        return len(d) == entry["size"] and hashlib.sha256(d).hexdigest() == entry["sha256"]
    data = b""
    with contextlib.suppress(OSError):
        if p.stat().st_size == entry["size"]:
            data = p.read_bytes()
    if not right(data):
        try:
            data = _bounded(base_url() + entry["url"], entry["size"], PACK_TIMEOUT, cancel, fetch)
        except OSError as e:
            raise PackError("it couldn't be downloaded") from e
        if not right(data):
            raise PackError("the download isn't the file it should be")
        with contextlib.suppress(OSError):
            p.parent.mkdir(parents=True, exist_ok=True)
            _put(p, data)
    pack = fix_pack.read(data)
    if any(pack.head[k] != entry[k] for k in ("id", "version", "engine", "files", "does", "needed")):
        raise PackError("it isn't the one the list names")
    return pack


# --------------------------------------------------------------------------------------------- one game
_FOR: contextvars.ContextVar = contextvars.ContextVar("fix_for", default=None)


@contextlib.contextmanager
def instead_of(entry_dir: Path) -> Iterator[None]:
    """Games imported inside the block are new copies of the one in ``entry_dir``: its switch counts for them."""
    t = _FOR.set(Path(entry_dir))
    try:
        yield
    finally:
        _FOR.reset(t)


def _json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def is_off(entry_dir: Path) -> bool:
    return _json(Path(entry_dir) / CHOICE_FILE).get("off") is True


def set_off(entry_dir: Path, off: bool) -> None:
    p = Path(entry_dir) / CHOICE_FILE
    if off:
        atomic_write_json(p, {"off": True})
    else:
        p.unlink(missing_ok=True)


def _part(d: dict, key: str) -> dict:
    e = d.get(key)
    ok = isinstance(e, dict) and isinstance(e.get("id"), str) and type(e.get("version")) is int
    return e if ok and all(isinstance(e.get(k, ""), str) for k in ("does", "why", "game_version")) else {}


def applied(entry_dir: Path) -> dict:
    """What is in the game now: {id, version, does, needed, game_version}, {} = no fix."""
    return _part(_json(Path(entry_dir) / DONE_FILE), "applied")


def failed(entry_dir: Path) -> dict:
    """The fix that couldn't be used at the last conversion, with ``why``; {} = none."""
    return _part(_json(Path(entry_dir) / DONE_FILE), "failed")



def record(entry_dir: Path, done: Optional[fix_pack.Pack] = None, broken: Optional[dict] = None, why: str = "") -> None:
    """Note what the conversion that was just put in place used."""
    def short(h: dict) -> dict:
        return {k: h[k] for k in ("id", "version", "does", "needed", "game_version")}
    p = Path(entry_dir) / DONE_FILE
    if done is not None:
        atomic_write_json(p, {"applied": short(done.head)})
    elif broken is not None:
        atomic_write_json(p, {"failed": {**short(broken), "why": why.replace("<", "")[:300]}})
    else:
        p.unlink(missing_ok=True)


def adopt(entry_dir: Path, new_entry: Path) -> None:
    """The game's files were replaced by those of ``new_entry`` (an update, files brought back): so is their note."""
    src, dst = Path(new_entry) / DONE_FILE, Path(entry_dir) / DONE_FILE
    with contextlib.suppress(OSError):          # the files are in place already
        os.replace(src, dst) if src.is_file() else dst.unlink(missing_ok=True)


@dataclass
class Choice:
    """What a conversion does about fixes: ``pack`` = use it; ``broken`` + ``why`` = one fits but can't be used;
    ``near`` = there is one for another version; ``blind`` = there is no list to look in."""
    pack: Optional[fix_pack.Pack] = None
    broken: Optional[dict] = None
    why: str = ""
    near: Optional[dict] = None
    blind: bool = False

    def fail(self, why: str) -> None:
        self.pack, self.broken, self.why = None, self.pack.head if self.pack else self.broken, why


def pick(entry_dir: Path, root: Path | list, engine: str, cancel: Optional[CancelToken] = None,
         fetch: Optional[Fetch] = None) -> Choice:
    """The pack for a game that is about to be converted from the original files under ``root``. Never raises but
    Cancelled."""
    if is_off(_FOR.get() or entry_dir):
        return Choice()
    try:
        idx = index(cancel=cancel, fetch=fetch)
        found = find(root, engine, idx, cancel)
        hit = found.pack
        if hit is None:
            return Choice(near=found.near, blind=idx is None)
        try:
            return Choice(load(hit, cancel, fetch))
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - as below
            return Choice(broken=hit, why=str(e) or type(e).__name__)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001 - nothing about fixes may stop a game from being added
        return Choice(blind=True)


def put_files(entry_dir: Path, root: Path | list, engine: str, gdir: Path, names: tuple,
              cancel: Optional[CancelToken] = None, fetch: Optional[Fetch] = None) -> Choice:
    """For engines whose games are taken as they are: the fitting pack's files go into the game folder ``gdir``
    (``names``: those the engine allows). All or none; noted for the game's page. Never raises but Cancelled."""
    c = pick(entry_dir, root, engine, cancel, fetch)
    if c.pack is not None:
        p = c.pack
        old: dict[Path, Optional[bytes]] = {}
        try:
            allowed = {n.casefold() for n in names}
            if p.project or p.lua or p.settings or any(n.casefold() not in allowed for n in p.game_files):
                raise PackError("it asks for something this kind of game doesn't take")
            for n, data in p.game_files.items():
                dst = fix_pack.inside(gdir, n)
                old[dst] = dst.read_bytes() if dst.is_file() else None
                _put(dst, data)
        except (OSError, PackError) as e:
            for dst, was in old.items():
                with contextlib.suppress(OSError):
                    dst.unlink(missing_ok=True) if was is None else dst.write_bytes(was)
            c.fail(str(e))
    with contextlib.suppress(OSError):
        record(entry_dir, c.pack, c.broken, c.why)
    return c


# --------------------------------------------------------------------------------------------- the game's page
@dataclass(frozen=True)
class State:
    """The lines about fixes on a game's page. ``lines``: (kind, text); ``switch``: show the off switch; ``pending``:
    converting the game now would change something about its fix."""
    lines: tuple = ()
    switch: bool = False
    off: bool = False
    pending: bool = False


NEXT = "the next time the game is converted"


def state(entry_dir: Path, found: Found = Found(), can: bool = True) -> State:
    """``found``: from :func:`find` with the kept index (empty until the page has looked). ``can``: the originals are on
    this PC, or in the folder they are kept in, so the game can be converted again."""
    done, bad, off, hit = applied(entry_dir), failed(entry_dir), is_off(entry_dir), found.pack
    need = " The game doesn't run on the PSP without it." if (done or hit or {}).get("needed") is True else ""
    if done:
        text = f"Fix applied: {done.get('does', '')}"
        if off and not can:
            return State((("info", text), ("warn", "Switched off, but the game's original files aren't on this PC, so it stays "
                                           f"in until you add the game again.{need}")), True, True)
        if off:
            return State((("info", text), ("warn", f"Switched off: it's left out {NEXT}.{need}")), True, True, True)
        if hit and (hit["id"], hit["version"]) != (done["id"], done["version"]):
            return State((("info", text), ("info", f"A newer fix is there: it's used {NEXT}.")), True, False, True)
        return State((("info", text),), True)
    if off:
        lines = (("info", f"Fix available, but switched off: {hit['does']}{need}"),) if hit else ()
        return State(lines or (("info", "Fixes are switched off for this game."),), True, True)
    if bad:
        why = f"The fix for this game couldn't be used: {bad.get('why', '')}. The game was converted without it."
        return State((("warn", why),), True, False, bool(hit))
    if hit:
        return State((("info", f"Fix available: {hit['does']} This copy doesn't have it yet: it's used {NEXT}."),), True, False, True)
    if found.near:
        return State((("info", f"A fix exists for version {found.near['game_version']} of this game."),))
    return State()
