"""What the PSP tells the PC over pspurp-link: the instant "hello" status and the change journal (no Qt).

Both formats belong to the link side (agent B: link as default connection + PSP change journal). The parsers below
accept the proposed shapes and are lenient, so a field added later never breaks the sync core:

hello (one JSON object, sent at connect and whenever something in it changes)::

    {"v": 1, "card_id": "1f2e...", "battery": 87, "charging": false,
     "free": 123456789, "total": 7999586304, "launcher": "0.4.1",
     "running": {"kind": "game", "eboot": "ms0:/PSP/GAME/PSPURP/players/easyrpg/EBOOT.PBP",
                 "dir": "ms0:/PSP/GAME/PSPURP/games/yume-nikki", "title": "Yume Nikki"},
     "journal_seq": 4182}

``running.kind``: "launcher" (the PSPURP home screen), "game", "xmb" or "" (nothing / unknown).

journal (JSON lines, oldest first; ``seq`` grows by one per entry, a gap means entries were lost)::

    {"seq": 4181, "t": 1764770000.5, "op": "write", "path": "ms0:/PSP/SAVEDATA/X/DATA.BIN", "size": 1234}
    {"seq": 4182, "t": 1764770001.0, "op": "rename", "path": "ms0:/a", "to": "ms0:/b"}

ops: write (created or changed; size = new size), delete, mkdir, rmdir, rename (path → to), start / quit (a game
started or quit; path = its folder). Changes the PC itself made over the link carry ``"src": "link"`` (or are left
out of the journal); the sync core skips them.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .cardfs import card_rel


@dataclass(frozen=True)
class Running:
    kind: str = ""          # "launcher" | "game" | "xmb" | ""
    eboot: str = ""         # card-relative
    dir: str = ""           # card-relative game folder ("" for the launcher)
    title: str = ""

    @property
    def protected(self) -> tuple[str, ...]:
        """Card folders the sync must not write into while this runs (the game's folder + its player's)."""
        out = []
        if self.dir:
            out.append(self.dir)
        if self.eboot and "/" in self.eboot and self.kind == "game":
            out.append(self.eboot.rsplit("/", 1)[0])
        return tuple(dict.fromkeys(out))


@dataclass(frozen=True)
class Hello:
    card_id: str = ""
    battery: Optional[int] = None       # percent
    charging: bool = False
    free_bytes: Optional[int] = None
    total_bytes: Optional[int] = None
    launcher_version: str = ""
    running: Running = field(default_factory=Running)
    journal_seq: int = 0
    raw: dict = field(default_factory=dict, compare=False)

    @property
    def launcher_running(self) -> bool:
        return self.running.kind == "launcher"


def _int(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_hello(d) -> Hello:
    if isinstance(d, (bytes, str)):
        d = json.loads(d)
    if not isinstance(d, dict):
        return Hello()
    r = d.get("running") or {}
    if isinstance(r, str):       # "ms0:/PSP/GAME/X/EBOOT.PBP"
        r = {"kind": "game", "eboot": r}
    running = Running(str(r.get("kind", "") or ""), card_rel(r.get("eboot", "") or ""),
                      card_rel(r.get("dir", "") or ""), str(r.get("title", "") or ""))
    return Hello(card_id=str(d.get("card_id", "") or ""), battery=_int(d.get("battery")),
                 charging=bool(d.get("charging")), free_bytes=_int(d.get("free")), total_bytes=_int(d.get("total")),
                 launcher_version=str(d.get("launcher", "") or ""), running=running,
                 journal_seq=_int(d.get("journal_seq")) or 0, raw=dict(d))


@dataclass(frozen=True)
class JournalEntry:
    seq: int
    op: str
    path: str               # card-relative
    to: str = ""
    size: int = 0
    t: float = 0.0
    src: str = ""           # "link": written by the PC over the link (the sync core knows these already)


OPS = {"write", "delete", "mkdir", "rmdir", "rename", "start", "quit"}


def parse_journal(src) -> list[JournalEntry]:
    """JSON-lines text / bytes, or a list of dicts → entries in seq order (unknown ops are dropped)."""
    if isinstance(src, (bytes, bytearray)):
        src = src.decode("utf-8", "replace")
    rows: Iterable = src.splitlines() if isinstance(src, str) else (src or [])
    out = []
    for row in rows:
        if isinstance(row, str):
            row = row.strip()
            if not row:
                continue
            try:
                row = json.loads(row)
            except ValueError:
                continue
        if not isinstance(row, dict) or row.get("op") not in OPS:
            continue
        out.append(JournalEntry(_int(row.get("seq")) or 0, row["op"], card_rel(row.get("path", "")),
                                card_rel(row.get("to", "") or ""), _int(row.get("size")) or 0,
                                float(row.get("t") or 0), str(row.get("src", "") or "")))
    out.sort(key=lambda e: e.seq)
    return out
