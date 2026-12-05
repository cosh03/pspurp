"""What the PSP tells the PC over pspurp-link: the "hello" status and the change journal (no Qt).

Formats belong to the PSP side (pspurp-launcher DESIGN.md §8, src/pspurp_journal.h); this module only reads them.

host0:/pspurp-hello — ``key=value`` lines (rewritten via .tmp + rename on connect, after every journal change and
every 10 s)::

    pspurp-hello=1  card_id=<first word of PSP/PSPURP/card-id.txt | ->  launcher=<ver>  [menu=<ver>]  link=<m.n>
    link_mode=user|dev  running=launcher|game  game=<id>|-  [game_dir=ms0:/PSP/GAME/PSPURP/games/<id>  eboot=…]
    card_free_mb  card_total_mb  battery=<% | -1>  charging=0|1  ac=0|1  journal_id  journal_head  journal_base
    psp_time=<UTC unix, PSP clock>  [model=<name>]  dev=0|1

host0:/pspurp-journal — a copy of ms0:/PSP/PSPURP/journal.txt::

    #PSPURP-JOURNAL 1 id=<unix> base=<seq> [lost=<seq>]
    <seq> <unix> <type> k=v ... *<fnv1a32, 8 hex, over every byte before " *">

Values are %XX-escaped; a line with a bad checksum is torn (power loss): skipped. A new ``id`` or ``lost=`` means
history was lost: the PC reads the whole card. Types → file operations: ``save change=new|changed`` → write,
``save change=deleted`` → delete, ``controls|presets|display file=`` → write, ``play game=`` → a finished session
(its folder is re-read for the run log), ``state`` → launcher settings (no file). The PC's own link writes are
never journaled.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Optional

from .cardfs import card_rel

# folders several games share: the PC never writes there while a game runs (its writes would look like the PSP's)
SHARED_SAVE_DIRS = ("PSP/RETROARCH/SAVEFILES", "PSP/RETROARCH/SAVESTATES", "PSP/GAME/PSPURP/players/pico8/cdata")


def shared_save_dirs() -> tuple:
    """SHARED_SAVE_DIRS with PICO-8's cartdata in the install in use (it may sit in a category folder)."""
    from . import pspurp
    return SHARED_SAVE_DIRS[:2] + (f"{pspurp.base_rel()}/players/pico8/cdata",)


def _games_rel(game: str) -> str:
    from . import pspurp
    return f"{pspurp.base_rel()}/games/{game}"


@dataclass(frozen=True)
class Running:
    kind: str = ""          # "launcher" | "game" | ""
    eboot: str = ""         # card-relative
    dir: str = ""           # card-relative game folder ("" for the launcher)
    title: str = ""
    game: str = ""          # card id of the game (PSP/GAME/PSPURP/games/<game>)

    @property
    def protected(self) -> tuple[str, ...]:
        """Card folders the sync must not write into while this runs: the game's folder, its player's and the
        shared save folders."""
        if self.kind != "game":
            return ()
        out = []
        if self.dir:
            out.append(self.dir)
        if self.eboot and "/" in self.eboot:
            out.append(self.eboot.rsplit("/", 1)[0])
        out += shared_save_dirs()
        return tuple(dict.fromkeys(out))


@dataclass(frozen=True)
class Hello:
    card_id: str = ""
    battery: Optional[int] = None       # percent (None = unknown)
    charging: bool = False
    ac: bool = False
    free_bytes: Optional[int] = None
    total_bytes: Optional[int] = None
    launcher_version: str = ""
    menu_version: str = ""
    link_version: str = ""
    link_mode: str = ""                 # "user" | "dev"
    model: str = ""
    dev: bool = False
    running: Running = field(default_factory=Running)
    journal_id: str = ""
    journal_seq: int = 0                # journal_head
    journal_base: int = 0
    psp_time: int = 0                   # the PSP's clock (UTC unix); may be years off
    clock_skew: float = 0.0             # PC time - PSP time when the hello was read (add to PSP times)
    tz_offset_min: Optional[int] = None  # the XMB's time zone (minutes east of UTC, without summer time)
    dst: Optional[bool] = None          # the XMB's summer time
    clock_sync: bool = True             # launcher setting: the PC may set the PSP's clock (missing = on)
    raw: dict = field(default_factory=dict, compare=False)

    @property
    def launcher_running(self) -> bool:
        return self.running.kind == "launcher"

    def pc_time(self, psp_unix: float) -> float:
        """A time from the PSP's clock on the PC's clock."""
        return psp_unix + self.clock_skew if psp_unix else 0.0


def _int(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_kv(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        for w in line.split():
            k, eq, v = w.partition("=")
            if eq:
                out[k.strip()] = unescape(v.strip())
    return out


def parse_hello(d, now: Optional[float] = None) -> Hello:
    """host0:/pspurp-hello (key=value text) → Hello. A dict / JSON (tests, older drafts) works too."""
    if isinstance(d, bytes):
        d = d.decode("utf-8", "replace")
    if isinstance(d, str):
        s = d.strip()
        d = json.loads(s) if s.startswith("{") else parse_kv(s)
    if not isinstance(d, dict):
        return Hello()
    r = d.get("running") or ""
    if isinstance(r, dict):          # JSON draft shape
        running = Running(str(r.get("kind", "") or ""), card_rel(r.get("eboot", "") or ""),
                          card_rel(r.get("dir", "") or ""), str(r.get("title", "") or ""))
    else:
        game = str(d.get("game", "") or "")
        game = "" if game == "-" else game
        gdir = card_rel(d.get("game_dir", "") or "")
        if not gdir and game and r == "game":
            gdir = _games_rel(game)
        running = Running(str(r), card_rel(d.get("eboot", "") or ""), gdir, "", game)
    mb = lambda k: (_int(d[k]) << 20) if _int(d.get(k)) is not None else None   # noqa: E731
    free = mb("card_free_mb") if "card_free_mb" in d else _int(d.get("free"))
    total = mb("card_total_mb") if "card_total_mb" in d else _int(d.get("total"))
    bat = _int(d.get("battery"))
    cid = str(d.get("card_id", "") or "")
    psp_time = _int(d.get("psp_time")) or 0
    now = time.time() if now is None else now
    return Hello(card_id="" if cid == "-" else cid, battery=None if bat is None or bat < 0 else bat,
                 charging=str(d.get("charging", "0")) in ("1", "true", "True"),
                 ac=str(d.get("ac", "0")) in ("1", "true", "True"), free_bytes=free, total_bytes=total,
                 launcher_version=str(d.get("launcher", "") or ""), menu_version=str(d.get("menu", "") or ""),
                 link_version=str(d.get("link", "") or ""), link_mode=str(d.get("link_mode", "") or ""),
                 model=str(d.get("model", "") or ""), dev=str(d.get("dev", "0")) == "1", running=running,
                 journal_id=str(d.get("journal_id", "") or ""),
                 journal_seq=_int(d.get("journal_head", d.get("journal_seq"))) or 0,
                 journal_base=_int(d.get("journal_base")) or 0, psp_time=psp_time,
                 clock_skew=(now - psp_time) if psp_time else 0.0, tz_offset_min=_int(d.get("tz_offset_min")),
                 dst=None if d.get("dst") in (None, "") else str(d.get("dst")) == "1",
                 clock_sync=str(d.get("clock_sync", "1")) != "0", raw=dict(d))


@dataclass(frozen=True)
class JournalEntry:
    seq: int
    op: str                 # write | delete | mkdir | rmdir | rename | play
    path: str               # card-relative
    to: str = ""
    size: int = 0
    t: float = 0.0          # PSP clock
    src: str = ""           # "link": written by the PC (skipped)
    type: str = ""          # the journal's own type (save, controls, play, …)


@dataclass
class Journal:
    id: str = ""
    base: int = 0
    lost: int = 0
    entries: list = field(default_factory=list)      # JournalEntry, file operations only, in seq order
    head: int = 0                                     # newest seq in the file (any type, checksummed)
    seqs: list = field(default_factory=list)          # every valid seq (gap detection)


OPS = {"write", "delete", "mkdir", "rmdir", "rename", "play"}
_ESC = re.compile(r"%([0-9A-Fa-f]{2})")


def unescape(v: str) -> str:
    if "%" not in v:
        return v
    raw = _ESC.sub(lambda m: chr(int(m.group(1), 16)), v)
    try:
        return raw.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return raw


def fnv1a32(data: bytes) -> int:
    h = 0x811C9DC5
    for b in data:
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return h


def _entry(seq: int, t: float, typ: str, kv: dict) -> Optional[JournalEntry]:
    if typ == "save":
        p = card_rel(kv.get("path", ""))
        if not p:
            return None
        if kv.get("change") == "deleted":
            return JournalEntry(seq, "delete", p, t=t, type=typ)
        return JournalEntry(seq, "write", p, size=_int(kv.get("size")) or 0, t=t, type=typ)
    if typ in ("controls", "presets", "display"):
        p = card_rel(kv.get("file", ""))
        return JournalEntry(seq, "write", p, t=t, type=typ) if p else None
    if typ == "play":
        g = kv.get("game", "")
        if not g or g == "-":
            return None
        return JournalEntry(seq, "play", _games_rel(g), t=t, type=typ)
    return None          # state, game, unknown: no file operation


def parse_journal(src) -> Journal:
    """host0:/pspurp-journal text → Journal. A list of dicts (JSON-lines drafts, tests) is accepted too."""
    j = Journal()
    if isinstance(src, (list, tuple)):
        for row in src:
            if isinstance(row, dict) and row.get("op") in OPS:
                e = JournalEntry(_int(row.get("seq")) or 0, row["op"], card_rel(row.get("path", "")),
                                 card_rel(row.get("to", "") or ""), _int(row.get("size")) or 0,
                                 float(row.get("t") or 0), str(row.get("src", "") or ""))
                j.entries.append(e)
                j.seqs.append(e.seq)
        j.entries.sort(key=lambda e: e.seq)
        j.seqs.sort()
        j.head = j.seqs[-1] if j.seqs else 0
        return j
    if isinstance(src, str):
        src = src.encode("utf-8", "replace")
    for raw in (src or b"").split(b"\n"):
        raw = raw.rstrip(b"\r")
        if not raw:
            continue
        if raw.startswith(b"#PSPURP-JOURNAL"):
            kv = parse_kv(raw.decode("utf-8", "replace"))
            j.id = kv.get("id", "")
            j.base = _int(kv.get("base")) or 0
            j.lost = _int(kv.get("lost")) or 0
            continue
        body, sep, crc = raw.rpartition(b" *")
        if not sep:
            continue
        try:
            if int(crc.strip(), 16) != fnv1a32(body):
                continue                 # torn write
        except ValueError:
            continue
        words = body.decode("utf-8", "replace").split()
        if len(words) < 3:
            continue
        seq, t = _int(words[0]), _int(words[1])
        if seq is None:
            continue
        kv = {}
        for w in words[3:]:
            k, eq, v = w.partition("=")
            if eq:
                kv[k] = unescape(v)
        j.seqs.append(seq)
        e = _entry(seq, float(t or 0), words[2], kv)
        if e is not None:
            j.entries.append(e)
    j.entries.sort(key=lambda e: e.seq)
    j.seqs.sort()
    j.head = max(j.seqs) if j.seqs else j.base
    return j
