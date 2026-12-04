"""Shared compatibility verdicts (community server ``/verdicts``, repo ~/pspurp-community). No Qt.

When the app checks a game at import (Ren'Py: :func:`renpy_convert.check`), it reports what it found — the itch.io
game (``user/slug`` + id), the upload / build checked, the analyzer version, the verdict and its reason codes —
nothing about the person (Settings › Share compatibility results turns it off). Discover asks for the verdicts of the
games on screen and shows a chip before anyone downloads them.

How sure the chips are:

* "Won't run on PSP" only for a NO made by *this* analyzer version (:func:`renpy_convert.analyzer_version`), which
  says NO only for certain blockers, and only while it applies to the game's current files: the same upload (+ build)
  when the uploads are known (the game's page), else — on a card, where only the feed's update date is known — when
  the game hasn't been updated on itch.io since the check. The server serves NO only when NO reports outnumber all
  others for that upload.
* "Works" / "Mostly works" / "May not work" (MOSTLY with risky reasons) come from any analyzer version: a hint,
  not a promise; the import runs the real check again.
* Otherwise "Not checked yet".
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Iterable, Optional

LOOKUP_BATCH = 50
LOOKUP_TTL = 30 * 60          # seconds a looked-up game's verdicts are kept in memory
RISKY = frozenset({"screen_gameplay", "heavy_python", "displayables", "drag", "python_speakers"})

NO, FULL, MOSTLY, RISKY_MOSTLY, UNKNOWN = "no", "full", "mostly", "risky", "unknown"
CHIPS = {NO: ("Won't run on PSP", "danger"), FULL: ("Works", "ok"), MOSTLY: ("Mostly works", "ok"),
         RISKY_MOSTLY: ("May not work", "warn"), UNKNOWN: ("Not checked yet", "neutral")}
TIPS = {NO: "A PSPURP compatibility check of this game's current files found something the PSP player can't do.",
        FULL: "A PSPURP compatibility check found nothing this game uses that the PSP player lacks.",
        MOSTLY: "A PSPURP compatibility check found parts that are left out or simplified on the PSP.",
        RISKY_MOSTLY: "A PSPURP compatibility check found gameplay built on things the PSP player can't do; "
                      "it may not be fully playable.",
        UNKNOWN: "Nobody has checked this game with PSPURP yet. It is checked when you add it."}


def itch_path(url: str) -> str:
    """``https://user.itch.io/slug`` → ``user/slug`` (lowercase), "" for anything else."""
    m = re.match(r"^https?://([a-z0-9_-]+)\.itch\.io/([a-z0-9_-]+)/?(?:[?#].*)?$", (url or "").strip().lower())
    return f"{m.group(1)}/{m.group(2)}" if m else ""


@dataclass
class Verdict:
    path: str
    game_id: int = 0
    engine: str = ""
    upload_id: int = 0
    build_id: int = 0
    analyzer: str = ""
    verdict: str = ""             # FULL / MOSTLY / NO (the server's majority)
    reasons: list = field(default_factory=list)
    reports: int = 0
    checked_at: int = 0

    @classmethod
    def from_json(cls, d: dict) -> "Verdict":
        return cls(str(d.get("path") or ""), int(d.get("game_id") or 0), str(d.get("engine") or ""),
                   int(d.get("upload_id") or 0), int(d.get("build_id") or 0), str(d.get("analyzer") or ""),
                   str(d.get("verdict") or "").upper(), [str(x) for x in d.get("reasons") or []],
                   int(d.get("reports") or 0), int(d.get("checked_at") or 0))


def _unix(text: str) -> int:
    """RSS / ISO dates → unix seconds (0 when unknown)."""
    if not text:
        return 0
    try:
        return int(parsedate_to_datetime(text).timestamp())
    except (TypeError, ValueError, IndexError):
        pass
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _level(v: Verdict) -> str:
    if v.verdict == "NO":
        return NO
    if v.verdict == "FULL":
        return FULL
    if v.verdict == "MOSTLY":
        return RISKY_MOSTLY if RISKY & set(v.reasons) else MOSTLY
    return UNKNOWN


def status(entries: Iterable[Verdict], analyzer: str, game_updated: str = "",
           uploads: Optional[Iterable[tuple[int, int]]] = None) -> tuple[str, Optional[Verdict]]:
    """The chip level for one game from its cached verdicts (:data:`CHIPS` key) and the verdict it rests on.

    ``uploads``: ``(upload_id, build_id)`` of the game's current files when known (exact matching); else
    ``game_updated`` (the feed's update date) decides whether a NO still applies."""
    entries = sorted(entries, key=lambda v: v.checked_at, reverse=True)
    if not entries:
        return UNKNOWN, None
    current = [v for v in entries if v.analyzer == analyzer]
    if uploads is not None:
        ups = {(int(u), int(b)) for u, b in uploads}
        ids = {u for u, _ in ups}

        def same(v: Verdict) -> bool:
            return (v.upload_id, v.build_id) in ups or (v.upload_id in ids and not v.build_id)
        exact = [v for v in current if same(v)]
        if any(v.verdict == "NO" for v in exact) and not any(v.verdict in ("FULL", "MOSTLY") for v in exact):
            return NO, next(v for v in exact if v.verdict == "NO")
        ok = [v for v in exact if v.verdict != "NO"] or [v for v in entries if v.verdict != "NO" and same(v)]
        if ok:
            return _level(ok[0]), ok[0]
        hint = [v for v in entries if v.verdict != "NO"]
        return (_level(hint[0]), hint[0]) if hint else (UNKNOWN, None)
    updated = _unix(game_updated)
    newest = current[0] if current else None
    if newest is not None and newest.verdict == "NO" and (not updated or updated <= newest.checked_at):
        return NO, newest
    hint = [v for v in entries if v.verdict != "NO"]
    return (_level(hint[0]), hint[0]) if hint else (UNKNOWN, None)


REASONS = {   # reason codes (renpy_convert.strict_verdict) → short plain words for Discover
    "no_game": "no Ren'Py game folder was found", "no_script": "its scripts can't be read",
    "renpy_version": "it was made with a Ren'Py version whose scripts can't be read",
    "live2d": "its characters are Live2D models", "drag_called": "the story waits on drag-and-drop screens",
    "model3d": "it shows 3D models", "python_modules": "its scripts need compiled Python modules",
    "screen_gameplay": "gameplay on its own interactive screens", "heavy_python": "a lot of its own Python code",
    "displayables": "screen parts drawn by its own code", "drag": "drag-and-drop parts",
    "python_speakers": "characters run by its own Python (a chat or phone system)",
}


def explain(v: Optional[Verdict]) -> str:
    """One sentence for the game's page: what the shared check found."""
    if v is None:
        return ""
    why = [REASONS[c] for c in v.reasons if c in REASONS]
    n = f" ({v.reports} check{'s' if v.reports != 1 else ''})" if v.reports else ""
    if v.verdict == "NO":
        return ("A PSPURP check of this game's files found it can't run on the PSP" + n + ": "
                + ("; ".join(why) if why else "a blocker the PSP player can't handle") + ".")
    if why:
        return "A PSPURP check" + n + " found " + "; ".join(why) + ": parts may not work on the PSP."
    return ""


def chip(level: str) -> tuple[str, str]:
    return CHIPS.get(level, CHIPS[UNKNOWN])


# ------------------------------------------------------------------ server calls (worker threads only)
def _client(client=None):
    if client is not None:
        return client
    from .community import CommunityClient
    return CommunityClient()


def lookup(paths: Iterable[str], ids: Iterable[int] = (), client=None) -> dict[str, list[Verdict]]:
    """Verdicts for these games, by ``user/slug`` (also reachable by itch game id). Raises CommunityError."""
    paths = [p for p in dict.fromkeys(paths) if p]
    ids = [int(i) for i in dict.fromkeys(ids) if i]
    c = _client(client)
    out: dict[str, list[Verdict]] = {p: [] for p in paths}
    import urllib.parse
    for i in range(0, max(len(paths), len(ids)), LOOKUP_BATCH):
        q = {}
        if paths[i:i + LOOKUP_BATCH]:
            q["paths"] = ",".join(paths[i:i + LOOKUP_BATCH])
        if ids[i:i + LOOKUP_BATCH]:
            q["ids"] = ",".join(str(x) for x in ids[i:i + LOOKUP_BATCH])
        d = c._call("GET", "/verdicts?" + urllib.parse.urlencode(q, safe=",/"), auth=False)
        for row in d.get("verdicts") or []:
            if isinstance(row, dict):
                v = Verdict.from_json(row)
                out.setdefault(v.path, []).append(v)
    return out


def report_payload(game_url: str, game_id: Optional[int], engine: str, upload_id: int, build_id: int,
                   analyzer: str, verdict: str, codes: Iterable[str]) -> Optional[dict]:
    path = itch_path(game_url)
    verdict = (verdict or "").upper()
    if not path or verdict not in ("FULL", "MOSTLY", "NO") or not analyzer:
        return None
    codes = [c for c in dict.fromkeys(codes) if re.fullmatch(r"[a-z0-9_]{1,32}", c)][:16]
    return {"path": path, "game_id": int(game_id or 0), "engine": engine, "upload_id": int(upload_id or 0),
            "build_id": int(build_id or 0), "analyzer": analyzer[:40], "verdict": verdict, "reasons": codes}


def report(payload: dict, client=None) -> None:
    """Send one verdict. Raises CommunityError."""
    _client(client)._call("POST", "/verdicts", payload, auth=False)


def sharing_on() -> bool:
    from .settings import Settings
    return bool(getattr(Settings.load(), "share_compat", True))


def report_in_background(payload: Optional[dict], client=None) -> Optional[threading.Thread]:
    """Fire-and-forget :func:`report` (never raises, never blocks an import); nothing is sent when sharing is off."""
    if payload is None or not sharing_on():
        return None

    def run():
        try:
            report(payload, client)
        except Exception:      # noqa: BLE001 - best effort: offline, rate limited, server trouble
            pass
    t = threading.Thread(target=run, name="compat-report", daemon=True)
    t.start()
    return t


class LookupCache:
    """In-memory verdicts per ``user/slug`` with a TTL (Discover's loader fills it)."""

    def __init__(self, ttl: float = LOOKUP_TTL) -> None:
        self.ttl = ttl
        self._data: dict[str, tuple[float, list[Verdict]]] = {}
        self.clock = time.monotonic

    def get(self, path: str) -> Optional[list[Verdict]]:
        hit = self._data.get(path)
        if hit is None or self.clock() - hit[0] > self.ttl:
            return None
        return hit[1]

    def put(self, found: dict[str, list[Verdict]]) -> None:
        t = self.clock()
        for p, vs in found.items():
            self._data[p] = (t, list(vs))

    def forget(self, path: str) -> None:
        self._data.pop(path, None)
