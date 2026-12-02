"""Last-run logs from the PSP: ``lastrun.log`` (format v1) of every player, copied into the library per game.

Every PSP player (LÖVE, PICO-8, Bitsy, EasyRPG, the PSPURP launcher) writes ``lastrun.log`` into the game's own
folder on the card (PSPURP: ``PSP/GAME/PSPURP/games/<id>/``; one icon per game: the EBOOT's folder). Reading a card
copies it, with the players' own logs if there are any, into::

    <library>/games/<id>/runlogs/<collected stamp>-<sha12>/lastrun.log (+ native_log.txt, pico.log, …)

The newest :data:`KEEP_RUNS` runs are kept; a run already stored (same content) is not stored again, so reading the
same card twice adds nothing. Logs on the card are only read, never changed or deleted (the next run overwrites them).

:func:`parse` + :func:`summarise` turn a log into a :class:`RunSummary` (OK / crashed / error / out of memory, plus
average fps); both accept truncated or garbage files.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

LASTRUN = "lastrun.log"
RUNLOGS_DIR = "runlogs"
KEEP_RUNS = 5
MAX_LASTRUN_BYTES = 64 * 1024          # the players write ~8 KB at most; anything bigger is cut
MAX_PLAYER_LOG_BYTES = 32 * 1024       # per-player logs: the last 32 KB (the end says what went wrong)
# the players' own logs that may sit in the game's folder
GAME_FOLDER_LOGS = ("native_log.txt", "psp_log.txt", "bitsy.log", "EasyRPG-Player.log", "pico.log")
# shared players' logs under PSP/GAME/PSPURP/players/: player → file
SHARED_PLAYER_LOGS = {"pico8": "pico8/pico.log", "easyrpg": "easyrpg/EasyRPG-Player.log"}

STATE_NONE, STATE_OK, STATE_CRASHED, STATE_ERROR, STATE_OOM = "none", "ok", "crashed", "error", "oom"
FAILED_STATES = (STATE_CRASHED, STATE_ERROR, STATE_OOM)
_OOM_WORDS = ("not enough memory", "out of memory")
_DIR_RE = re.compile(r"^(\d{8}T\d{6}(?:\d{6})?)-([0-9a-f]{12})$")


# ---- parsing -------------------------------------------------------------
@dataclass
class RunLog:
    """One parsed ``lastrun.log``. Unknown keys land in ``other``; every field is empty when a file is garbage."""
    header: dict[str, str] = field(default_factory=dict)      # lastrun, player, version, build, game, start, …
    mem: dict[str, str] = field(default_factory=dict)         # the mem= record: free_kb, max_kb, total_kb, heap_kb, model
    milestones: list[tuple[str, Optional[float]]] = field(default_factory=list)
    stats: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)            # full text (continuation lines joined with "\n")
    ooms: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    exit_reason: str = ""
    exit_t: Optional[float] = None
    has_exit: bool = False
    leave: str = ""
    other: list[tuple[str, str]] = field(default_factory=list)

    @property
    def player(self) -> str:
        return self.header.get("player", "")

    @property
    def start(self) -> str:
        return self.header.get("start", "")

    @property
    def title(self) -> str:
        """The game's title for display: a ``title=`` record (learnt after boot) beats the header's ``game=``."""
        return self.header.get("title") or self.header.get("game", "")

    def mem_kb(self, key: str) -> Optional[int]:
        v = _num(self.mem.get(key, ""))
        return int(v) if v is not None else None

    @property
    def fps_values(self) -> list[float]:
        out = []
        for s in self.stats:
            v = _num(s.get("fps", ""))
            if v is not None:
                out.append(v)
        return out


_HEADER_KEYS = ("lastrun", "player", "version", "build", "game", "game_dir", "return", "start")


def _num(s: str) -> Optional[float]:
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def _pairs(s: str) -> dict[str, str]:
    """``t=12.0 fps=58.3 worst_ms=40`` → dict (words without ``=`` are skipped)."""
    out: dict[str, str] = {}
    for word in s.split():
        k, sep, v = word.partition("=")
        if sep and k:
            out[k] = v
    return out


def decode(data: bytes) -> str:
    """Card bytes → text: invalid UTF-8 replaced, NULs (FAT tail after a power-off) and CRs dropped."""
    return data.replace(b"\x00", b"").decode("utf-8", errors="replace").replace("\r", "")


def parse(text: str | bytes) -> RunLog:
    if isinstance(text, (bytes, bytearray)):
        text = decode(bytes(text))
    records: list[list[str]] = []           # [key, value]
    lines = text.split("\n")
    if lines and lines[-1].strip():
        lines.pop()   # every record ends with "\n": a last line without one was cut off (power-off mid-write)
    for line in lines:
        if line.startswith("  "):
            if records:
                records[-1][1] += "\n" + line[2:]
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key or " " in key:
            continue   # garbage / a cut-off line
        records.append([key, value])
    log = RunLog()
    for key, value in records:
        if key == "mem":           # mem=free_kb=.. max_kb=.. [total_kb=..] [heap_kb=..] [model=..]
            log.mem.update(_pairs(value))
        elif key == "mem_free_kb":   # early v1 players: mem_free_kb=.. mem_max_kb=.. [heap_kb=..]
            old = _pairs(f"mem_free_kb={value}")
            for k in ("free_kb", "max_kb", "heap_kb"):
                v = old.get(k) or old.get("mem_" + k)
                if v:
                    log.mem.setdefault(k, v)
        elif key in _HEADER_KEYS:
            log.header.setdefault(key, value.strip())
        elif key == "title":     # may come after boot; the last one wins
            if value.strip():
                log.header["title"] = value.strip()
        elif key == "milestone":
            name, _, rest = value.partition(" ")
            log.milestones.append((name.strip(), _num(_pairs(rest).get("t", ""))))
        elif key == "stats":
            log.stats.append(_pairs(f"t={value}"))
        elif key == "error":
            log.errors.append(value.rstrip())
        elif key == "oom":
            log.ooms.append(value.strip())
        elif key == "note":
            log.notes.append(value.strip())
        elif key == "exit":
            reason, _, rest = value.partition(" ")
            log.has_exit = True
            log.exit_reason = reason.strip()
            log.exit_t = _num(_pairs(rest).get("t", ""))
        elif key == "leave":
            log.leave = value.strip()
        else:
            log.other.append((key, value))
    return log


# ---- summary -------------------------------------------------------------
@dataclass
class RunSummary:
    state: str                       # none | ok | crashed | error | oom
    message: str = ""                # first error line (error / crashed with an error), oom text
    fps_avg: Optional[float] = None
    player: str = ""
    start: str = ""
    title: str = ""                      # title= record, else game=
    mem_total_kb: Optional[int] = None   # user memory the player could use (mem= total_kb)
    mem_free_kb: Optional[int] = None    # free at start
    build: str = ""                      # the player's build time (build= header, e.g. "Dec  1 2026 12:34:17")

    @property
    def details(self) -> str:
        """Second line: player, start time, memory ("love · started 2026-11-29 12:01:44 · 23300 KB memory")."""
        bits = [b for b in (self.player, f"started {self.start}" if self.start else "") if b]
        if self.mem_total_kb is not None:
            bits.append(f"{self.mem_total_kb} KB memory" + (f" ({self.mem_free_kb} KB free at start)"
                                                            if self.mem_free_kb is not None else ""))
        elif self.mem_free_kb is not None:
            bits.append(f"{self.mem_free_kb} KB free at start")
        return " · ".join(bits)

    @property
    def failed(self) -> bool:
        return self.state in FAILED_STATES

    @property
    def label(self) -> str:
        """Short text: "OK", "crashed (no end line)", "error", "out of memory", "no log"."""
        return {STATE_NONE: "no log", STATE_OK: "OK", STATE_CRASHED: "crashed (no end line)", STATE_ERROR: "error",
                STATE_OOM: "out of memory"}[self.state]

    @property
    def chip(self) -> str:
        """Library-card chip text for a failed run ("" otherwise)."""
        return {STATE_CRASHED: "Crashed", STATE_ERROR: "Error", STATE_OOM: "Out of memory"}.get(self.state, "")

    @property
    def text(self) -> str:
        """One line: "error — main.lua:63: attempt to call …", "OK · 58.3 fps"."""
        s = self.label
        if self.message and self.state in (STATE_ERROR, STATE_CRASHED, STATE_OOM):
            s += f" — {self.message}"
        if self.fps_avg is not None:
            s += f" · {self.fps_avg:.1f} fps"
        return s


def summarise(log: Optional[RunLog | str | bytes]) -> RunSummary:
    """Rules: no file → none; no ``exit=`` → crashed; ``oom=`` or an error saying "not enough memory" / "out of
    memory" (or ``exit=oom``) → out of memory; any ``error=`` → error <first line>; else OK."""
    if log is None:
        return RunSummary(STATE_NONE)
    if not isinstance(log, RunLog):
        log = parse(log)
    fps = log.fps_values
    avg = round(sum(fps) / len(fps), 1) if fps else None
    first_err = next((e.split("\n", 1)[0].strip() for e in log.errors if e.strip()), "")
    oom_err = next((e.split("\n", 1)[0].strip() for e in log.errors
                    if any(w in e.lower() for w in _OOM_WORDS)), "")
    base = dict(fps_avg=avg, player=log.player, start=log.start, title=log.title, mem_total_kb=log.mem_kb("total_kb"),
                mem_free_kb=log.mem_kb("free_kb"), build=log.header.get("build", ""))
    if not log.has_exit:
        return RunSummary(STATE_CRASHED, first_err or (log.ooms[0] if log.ooms else ""), **base)
    if log.ooms or oom_err or log.exit_reason == "oom":
        return RunSummary(STATE_OOM, (log.ooms[0] if log.ooms else oom_err), **base)
    if log.errors:
        return RunSummary(STATE_ERROR, first_err, **base)
    return RunSummary(STATE_OK, "", **base)


# ---- stored runs ---------------------------------------------------------
@dataclass
class StoredRun:
    """One run copied into the library."""
    game_id: str
    path: Path                       # the run's folder in the library
    collected: str                   # ISO time it was copied from the card
    files: dict[str, str]            # file name → text (lastrun.log first)
    summary: RunSummary

    @property
    def lastrun(self) -> str:
        return self.files.get(LASTRUN, "")

    def full_text(self) -> str:
        """Every file of the run, for "Copy": lastrun.log, then the players' own logs under a header line."""
        parts = []
        for name, text in self.files.items():
            parts.append(text if name == LASTRUN and len(self.files) == 1 else f"==== {name} ====\n{text}")
        return "\n\n".join(p.rstrip("\n") for p in parts) + "\n"


def runs_dir(lib, game_id: str) -> Path:
    return Path(lib.entry_dir(game_id)) / RUNLOGS_DIR


def _read_head(p: Path, limit: int) -> bytes:
    with open(p, "rb") as fh:
        return fh.read(limit)


def _read_tail(p: Path, limit: int) -> bytes:
    with open(p, "rb") as fh:
        try:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - limit))
        except OSError:
            fh.seek(0)
        return fh.read(limit)


def _ci_file(folder: Path, name: str) -> Optional[Path]:
    """``folder/name`` case-insensitively (FAT keeps the players' spelling, Linux mounts may not fold case)."""
    p = folder / name
    if p.is_file():
        return p
    low = name.lower()
    try:
        for c in folder.iterdir():
            if c.name.lower() == low and c.is_file():
                return c
    except OSError:
        pass
    return None


def read_card_logs(folder: Path, extra: Optional[dict[str, Path]] = None) -> dict[str, bytes]:
    """The logs of one game folder on the card (read only): lastrun.log + the players' logs, size-capped.
    ``extra`` adds shared logs (file name → path). Missing / unreadable files are skipped."""
    out: dict[str, bytes] = {}
    folder = Path(folder)
    p = _ci_file(folder, LASTRUN)
    if p is not None:
        try:
            out[LASTRUN] = _read_head(p, MAX_LASTRUN_BYTES)
        except OSError:
            pass
    for name in GAME_FOLDER_LOGS:
        p = _ci_file(folder, name)
        if p is None:
            continue
        try:
            data = _read_tail(p, MAX_PLAYER_LOG_BYTES)
        except OSError:
            continue
        if data.strip(b"\x00 \r\n\t"):
            out[name] = data
    for name, p in (extra or {}).items():
        if name in out:
            continue
        try:
            data = _read_tail(Path(p), MAX_PLAYER_LOG_BYTES) if Path(p).is_file() else b""
        except OSError:
            continue
        if data.strip(b"\x00 \r\n\t"):
            out[name] = data
    return out


def _fingerprint(logs: dict[str, bytes]) -> str:
    """Same run = same lastrun.log (it carries the start time); without one, the players' logs together."""
    h = hashlib.sha256()
    if LASTRUN in logs:
        h.update(logs[LASTRUN])
    else:
        for name in sorted(logs):
            h.update(name.encode() + b"\0" + logs[name] + b"\0")
    return h.hexdigest()[:12]


def _run_dirs(lib, game_id: str) -> list[Path]:
    """Stored runs, oldest first."""
    d = runs_dir(lib, game_id)
    try:
        dirs = [c for c in d.iterdir() if c.is_dir() and _DIR_RE.match(c.name)]
    except OSError:
        return []
    return sorted(dirs, key=lambda c: c.name)


def store_run(lib, game_id: str, logs: dict[str, bytes], keep: int = KEEP_RUNS,
              now: Optional[datetime] = None) -> Optional[Path]:
    """Copy one run's logs into the library; None when there is nothing to store or that run is already there.
    Keeps the newest ``keep`` runs."""
    logs = {k: v for k, v in logs.items() if v and v.strip(b"\x00 \r\n\t")}
    if not logs or game_id not in lib:
        return None
    fp = _fingerprint(logs)
    existing = _run_dirs(lib, game_id)
    if any(c.name.endswith("-" + fp) for c in existing):
        return None
    when = now or datetime.now()
    if existing:   # a clock set back: the new run still sorts as the newest
        try:
            when = max(when, datetime.strptime(existing[-1].name.split("-")[0][:21], "%Y%m%dT%H%M%S%f")
                       + timedelta(microseconds=1))
        except ValueError:
            pass
    stamp = when.strftime("%Y%m%dT%H%M%S%f")
    dest = runs_dir(lib, game_id) / f"{stamp}-{fp}"
    tmp = dest.with_name(dest.name + ".part")
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        order = [LASTRUN] + sorted(n for n in logs if n != LASTRUN)
        for name in order:
            if name in logs:
                (tmp / name).write_bytes(logs[name])
        tmp.rename(dest)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    for old in _run_dirs(lib, game_id)[:-keep] if keep > 0 else []:
        shutil.rmtree(old, ignore_errors=True)
    return dest


def _load_run(game_id: str, d: Path) -> Optional[StoredRun]:
    m = _DIR_RE.match(d.name)
    if not m:
        return None
    files: dict[str, str] = {}
    try:
        names = sorted((p for p in d.iterdir() if p.is_file()), key=lambda p: (p.name != LASTRUN, p.name.lower()))
        for p in names:
            files[p.name] = decode(p.read_bytes())
    except OSError:
        return None
    s = m.group(1)
    try:
        collected = datetime.strptime(s[:15], "%Y%m%dT%H%M%S").isoformat(timespec="seconds")
    except ValueError:
        collected = ""
    summary = summarise(files[LASTRUN]) if LASTRUN in files else RunSummary(STATE_NONE)
    return StoredRun(game_id, d, collected, files, summary)


def runs_for(lib, game_id: str) -> list[StoredRun]:
    """Stored runs of one game, newest first."""
    out = []
    for d in reversed(_run_dirs(lib, game_id)):
        r = _load_run(game_id, d)
        if r is not None:
            out.append(r)
    return out


def latest_run(lib, game_id: str) -> Optional[StoredRun]:
    for d in reversed(_run_dirs(lib, game_id)):
        r = _load_run(game_id, d)
        if r is not None:
            return r
    return None


def latest_runs(lib) -> dict[str, StoredRun]:
    """The newest stored run (files + summary) of every library game that has one: {game id: StoredRun}.
    For analysis across the whole library (e.g. which games crash, low fps)."""
    out: dict[str, StoredRun] = {}
    for rec in lib.games():
        r = latest_run(lib, rec.id)
        if r is not None:
            out[rec.id] = r
    return out


# ---- which player made a run ---------------------------------------------
PLAYER_UPDATES = "player_updates.json"   # in the library folder: {player: ISO time its files last went to a card}


def build_time(s: str) -> Optional[datetime]:
    """The players' ``build=`` header (C ``__DATE__ __TIME__``: "Dec  1 2026 12:34:17") → datetime, else None."""
    try:
        return datetime.strptime(" ".join(str(s).split()), "%b %d %Y %H:%M:%S")
    except ValueError:
        return None


def player_updates(lib) -> dict[str, str]:
    try:
        d = json.loads((Path(lib.root) / PLAYER_UPDATES).read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError, TypeError):
        return {}
    return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}


def record_player_updates(lib, players, when: Optional[datetime] = None) -> None:
    """Remember that these players' files were just written to a card (runs read before then are older)."""
    players = sorted(set(players))
    if not players or lib is None:
        return
    d = player_updates(lib)
    stamp = (when or datetime.now()).isoformat(timespec="seconds")
    d.update({p: stamp for p in players})
    path = Path(lib.root) / PLAYER_UPDATES
    try:
        tmp = path.with_name(path.name + ".part")
        tmp.write_text(json.dumps(d, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _header_of(p: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(p, "rb") as fh:
            head = decode(fh.read(1024))
    except OSError:
        return out
    for line in head.split("\n")[:12]:
        k, sep, v = line.partition("=")
        if sep and k in ("player", "build"):
            out.setdefault(k, v.strip())
    return out


class PlayerAges:
    """Tells whether a stored run was made with an older player than the newest one: its ``build=`` time is older
    than the newest build seen in any stored run of that player, or it was read from the card before that player
    was last written to a card (:data:`PLAYER_UPDATES`)."""

    def __init__(self, lib) -> None:
        self.newest: dict[str, datetime] = {}
        try:
            games = [g.id for g in lib.games()]
        except Exception:  # noqa: BLE001 - a library being changed: no ages, chips stay as they are
            games = []
        for gid in games:
            for d in _run_dirs(lib, gid):
                h = _header_of(d / LASTRUN)
                b = build_time(h.get("build", ""))
                pl = h.get("player", "")
                if pl and b is not None and (pl not in self.newest or b > self.newest[pl]):
                    self.newest[pl] = b
        self.updated: dict[str, datetime] = {}
        for pl, iso in player_updates(lib).items():
            try:
                self.updated[pl] = datetime.fromisoformat(iso)
            except ValueError:
                pass

    def older(self, run: "StoredRun") -> bool:
        sm = run.summary
        b, newest = build_time(sm.build), self.newest.get(sm.player)
        if b is not None and newest is not None and b < newest:
            return True
        up = self.updated.get(sm.player)
        if up is not None and run.collected:
            try:
                return datetime.fromisoformat(run.collected) < up
            except ValueError:
                return False
        return False

    def chip(self, run: Optional["StoredRun"]) -> str:
        """Library chip of a game's newest run: none for a failure made with an older player."""
        if run is None or (run.summary.failed and self.older(run)):
            return ""
        return run.summary.chip


# ---- reading a card ------------------------------------------------------
def _game_folders(cg) -> list[Path]:
    """The game's folder (+ a hand-installed cart's own folder when it lives elsewhere)."""
    out = [Path(cg.path)]
    rp = getattr(cg, "rom_path", None)
    if rp is not None and Path(rp).parent != Path(cg.path):
        out.append(Path(rp).parent)
    return out


def collect_from_status(lib, status, card_root: Optional[Path] = None) -> int:
    """Copy the last-run logs of every library game on the card (a :class:`sync.CardStatus`) into the library.
    The shared players' logs (``players/pico8/pico.log``, ``players/easyrpg/EasyRPG-Player.log``) go with the game
    that ran last on that player. Returns how many new runs were stored. Never raises for card trouble."""
    from . import pspurp
    found: dict[str, dict[str, bytes]] = {}
    for gid, gs in getattr(status, "games", {}).items():
        cg = gs.card_game
        if cg is None:
            continue
        logs: dict[str, bytes] = {}
        for folder in _game_folders(cg):
            try:
                for k, v in read_card_logs(folder).items():
                    logs.setdefault(k, v)
            except OSError:
                continue
        if logs:
            found[gid] = logs
        if card_root is None and getattr(cg, "card_root", None) is not None:
            card_root = cg.card_root
    if card_root is not None:
        players = pspurp.card_dir(Path(card_root)) / pspurp.PLAYERS_DIR
        for player, rel in SHARED_PLAYER_LOGS.items():
            p = players / rel
            if not p.is_file():
                continue
            # the game whose lastrun.log names this player and started last
            best, best_start = None, ""
            for gid, logs in found.items():
                if LASTRUN not in logs:
                    continue
                lg = parse(logs[LASTRUN])
                if lg.player == player and lg.start >= best_start:
                    best, best_start = gid, lg.start
            if best is None:
                continue
            name = Path(rel).name
            if name not in found[best]:
                try:
                    data = _read_tail(p, MAX_PLAYER_LOG_BYTES)
                except OSError:
                    continue
                if data.strip(b"\x00 \r\n\t"):
                    found[best][name] = data
    n = 0
    for gid, logs in found.items():
        try:
            if store_run(lib, gid, logs) is not None:
                n += 1
        except OSError:
            pass
    return n


def collect_quietly(lib, status, card_root: Optional[Path] = None) -> int:
    """:func:`collect_from_status` that never fails a card read."""
    try:
        return collect_from_status(lib, status, card_root)
    except Exception:  # noqa: BLE001 - logs are a bonus; the card read must go on
        return 0
