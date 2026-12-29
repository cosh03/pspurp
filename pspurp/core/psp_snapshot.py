"""What was on the PSP's memory stick the last time PSPURP saw it, and what the next sync will bring. No Qt.

Every time the card is read (it is plugged in, after a sync, before an eject) ``record`` writes a compact
snapshot into the library folder (``psp-card.json``): per game the build hash, engine version and layout its
``pspurp.json`` names, a fingerprint of its saves, the RetroArch / PSPURP launcher files and the HOME-menu
plugin state. With the card away, ``pending`` compares that snapshot with the library as it is now, the same
way ``sync.card_status`` compares it with the card, so the PSP page and the sidebar can say "Up to date with
your PSP" or "Next time you plug in: 2 new games, 1 update…" without the card.
"""
from __future__ import annotations
from .dates import mon

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import card_times, paths, pbp
from .errors import PSPURPError
from .library import Library, now_iso
from .settings import Layout

SNAPSHOT_FILE = "psp-card.json"
VERSION = 1


def snapshot_path(lib: Library) -> Path:
    return lib.root / SNAPSHOT_FILE


def load(lib: Library) -> Optional[dict]:
    try:
        d = json.loads(snapshot_path(lib).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("version") == VERSION else None


_LOCK = threading.RLock()   # the card poll (PSP page) and the sync worker both write the snapshot


def _write(lib: Library, data: dict) -> None:
    f = snapshot_path(lib)
    tmp = f.with_suffix(".tmp")
    with _LOCK:
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, f)


def _digest(fingerprint) -> str:
    h = hashlib.sha256()
    for name, size, sha in sorted(fingerprint):
        h.update(f"{name}\0{size}\0{sha}\n".encode())
    return h.hexdigest()[:24]


def _files_sha(files: dict) -> dict:
    """{rel: sha} of a manifest's {rel: [size, sha]}."""
    out = {}
    for rel, v in (files or {}).items():
        try:
            out[rel] = str(v[1])
        except (TypeError, IndexError):
            continue
    return out


def _menu_state(card_root: Path, home_menu: Optional[bool]) -> dict:
    from . import menu_plugin
    prx = menu_plugin.bundled_prx()
    out = {"setting": home_menu, "prx": ""}
    try:
        out["prx"] = menu_plugin.file_sha256(prx)[:24] if prx else ""
        out["needed"] = bool(menu_plugin.plan(card_root, home_menu).needed) if home_menu is not None else False
    except OSError:
        out["needed"] = False
    return out


# ------------------------------------------------------------------ recording (the card is here)
def record(lib: Library, card_root: Path, layout: Layout, status, label: str = "",
           home_menu: Optional[bool] = None, synced: bool = False) -> dict:
    """Write what the card holds now (``status`` = the ``sync.card_status`` just read). ``synced``: this is the
    end of a sync (the "last synced" date moves)."""
    from . import pspurp as base, runtimes, save_origin, sync, twoway
    card_root = Path(card_root)
    old = load(lib) or {}
    games: dict = {}
    times = card_times.of_card(lib, card_root)
    for gid, gs in status.games.items():
        cg = gs.card_game
        if cg is None or getattr(cg, "removed", False):
            continue
        rec = lib.get(gid) if gid in lib else None
        entry: dict = {"title": rec.title if rec else (cg.title or cg.path.name)}
        if not cg.managed:
            entry["hand"] = True
        else:
            m = cg.manifest or {}
            entry.update(hash=str(m.get("build_hash", "")), engine=str(m.get("engine_version", "")),
                         layout=cg.layout.value, ok=gs.state == sync.SyncState.SYNCED)
        try:
            side = twoway._side(cg.saves(), times=times)
        except OSError:
            side = None
        if side is not None:
            entry["saves"] = _digest(side.fingerprint)
            entry["saves_at"] = side.newest.timestamp() if side.newest else 0
        games[gid] = entry
    ra = runtimes.read_runtime_manifest(card_root)
    bm = base.read_base_manifest(card_root)
    now = now_iso()
    who = save_origin.Card.of(card_root)
    data = {
        "card_id": who.id, "played": None if who.played is None else sorted(who.played),
        "version": VERSION, "seen": now, "synced": now if synced else old.get("synced", ""),
        "card": label or card_root.name, "root": str(card_root), "layout": layout.value,
        "games": games,
        "only_on_psp": [cg.title or cg.path.name for cg in list(status.only_on_psp) + list(status.unmanaged)],
        "runtime_needed": bool(status.runtime_needed), "runtime_note": status.runtime_note or "",
        "retroarch": _files_sha((ra or {}).get("files")),
        "launcher": _files_sha((bm or {}).get("files")),
        "menu": _menu_state(card_root, home_menu),
    }
    _write(lib, data)
    return data


def mark_synced(lib: Library) -> None:
    """End of a sync: the next ``record`` keeps this date as "last synced"."""
    with _LOCK:
        d = load(lib) or {"version": VERSION}     # no snapshot yet: the card read after the sync fills it in
        d["synced"] = now_iso()
        try:
            _write(lib, d)
        except OSError:
            pass


# ------------------------------------------------------------------ comparing (the card is away)
@dataclass
class Pending:
    when: str = ""                      # ISO time of the last sync (else the last time the card was seen)
    card: str = ""
    new: list = field(default_factory=list)          # titles not on the PSP yet
    updates: list = field(default_factory=list)      # titles whose files / cover / player changed
    shared: list = field(default_factory=list)       # "the PSPURP launcher and players", "RetroArch", …
    saves_to_psp: list = field(default_factory=list)  # titles whose PC saves are newer than the PSP's
    removed: list = field(default_factory=list)      # on the PSP, no longer in the library
    known: bool = True                  # False: no snapshot yet (never seen a card)

    @property
    def count(self) -> int:
        return len(self.new) + len(self.updates) + len(self.shared) + len(self.saves_to_psp)

    @property
    def up_to_date(self) -> bool:
        return self.known and self.count == 0

    @property
    def date_text(self) -> str:
        from .game_updates import parse_time
        t = parse_time(self.when)
        if not t:
            return ""
        d = datetime.fromtimestamp(t)
        today = datetime.now().date()
        if d.date() == today:
            return f"today at {d:%H:%M}"
        if (today - d.date()).days == 1:
            return f"yesterday at {d:%H:%M}"
        return f"{d.day} {mon(d)} {d.year}" if d.year != today.year else f"{d.day} {mon(d)}"

    def parts(self) -> list[str]:
        out = []
        if self.new:
            out.append(_n(len(self.new), "new game"))
        if self.updates:
            out.append(_n(len(self.updates), "game update"))
        out += self.shared
        if self.saves_to_psp:
            out.append(_n(len(self.saves_to_psp), "game", "games") + " with newer saves on the PC")
        return out

    def headline(self) -> str:
        if not self.known:
            return "PSPURP hasn't seen your PSP's memory stick yet."
        when = self.date_text
        if self.up_to_date:
            return "Up to date with your PSP" + (f" (last synced {when})" if when else "") + "."
        return "Next time you plug in: " + _join(self.parts()) + "."

    def short(self) -> str:
        """The sidebar's line under "PSP"."""
        if not self.known:
            return "Not connected"
        if self.up_to_date:
            return "Up to date"
        return f"{self.count} to sync" if self.count != 1 else "1 to sync"


def _n(n: int, one: str, many: str = "") -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _join(parts: list[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def pending(lib: Library, home_menu: Optional[bool] = None, engine: Optional[Path] = None,
            snapshot: Optional[dict] = None) -> Pending:
    """What the next sync would do, from the last snapshot and the library as it is now (no card needed)."""
    from . import pspurp as base, runtimes, save_origin, sync, systems, twoway
    snap = snapshot if snapshot is not None else load(lib)
    if snap is None or not snap.get("seen"):
        return Pending(known=False)
    p = Pending(when=snap.get("synced") or snap.get("seen", ""), card=snap.get("card", ""))
    try:
        layout = Layout(snap.get("layout"))
    except ValueError:
        layout = Layout.PER_GAME
    engine = Path(engine or paths.engine_eboot())
    try:
        ever = pbp.engine_version(engine)
    except (OSError, ValueError, KeyError):
        ever = ""
    games = snap.get("games") or {}
    going: list = []          # records that are (or will be) on the card
    for rec in lib.games():
        on = games.get(rec.id)
        if rec.files_state == "none" or not rec.psp_sync:
            if on is not None:
                going.append(rec)
            continue
        going.append(rec)
        if on is None:
            p.new.append(rec.title)
            continue
        if on.get("hand") or not on.get("ok", True):
            p.updates.append(rec.title)
            continue
        try:
            gl = sync.game_layout(rec, layout)
            want = sync.staged_build_hash(lib, rec, layout, engine)
            gever = ever if rec.system == "rpgmaker" else pbp.engine_version(lib.engine_for(rec.id))
        except (OSError, ValueError, KeyError):
            continue
        if want != on.get("hash") or gl.value != on.get("layout") or gever != on.get("engine"):
            p.updates.append(rec.title)
    # saves: only a PSP that has none of a game and never had any gets the library's unasked (core/save_origin.py)
    cid, played = str(snap.get("card_id") or ""), snap.get("played", [])
    who = save_origin.Card(cid, None if played is None else set(played))
    for rec in going:
        on = games.get(rec.id) or {}
        if not on or on.get("saves"):
            continue
        try:
            c = twoway.choose_saves(lib, rec.id, None, who)
            pc = None if c.ask else c.pc
        except OSError:
            pc = None
        if pc is None:
            continue
        if _digest(pc.fingerprint) != on.get("saves") and pc.newest is not None and \
                pc.newest.timestamp() > float(on.get("saves_at") or 0) + twoway.SAVE_TIME_TOLERANCE_S:
            p.saves_to_psp.append(rec.title)
    p.removed = [e.get("title", gid) for gid, e in games.items() if gid not in lib]
    # shared files: RetroArch, the PSPURP launcher + players, the HOME menu
    retro = any(rec.system in systems.RETRO_IDS for rec in going)
    if retro:
        try:
            want_ra = {rel: rf.sha for rel, rf in runtimes.runtime_files().items()}
        except OSError:
            want_ra = {}
        have = snap.get("retroarch") or {}
        if want_ra and any(have.get(r) != s for r, s in want_ra.items()):
            p.shared.append("RetroArch" if have else "RetroArch for Game Boy / GBA / NES games")
    if layout == Layout.PSPURP:
        needs = {base.need_key(rec.system, rec.player) for rec in going
                 if sync.game_layout(rec, layout) == Layout.PSPURP}
        try:
            src = base.base_sources(needs, engine) if needs or snap.get("launcher") else {}
        except (PSPURPError, OSError):   # LauncherMissing: no launcher in this build
            src = {}
        have = snap.get("launcher") or {}
        if any(have.get(rel) != base._sha(s) for rel, s in src.items()):
            p.shared.append("the PSPURP launcher and players" if have else "the PSPURP launcher")
    if snap.get("runtime_needed") and not p.shared:
        p.shared.append(snap.get("runtime_note") or "players for your games")
    menu = snap.get("menu") or {}
    if home_menu is not None:
        from . import menu_plugin
        prx = menu_plugin.bundled_prx()
        try:
            prx_sha = menu_plugin.file_sha256(prx)[:24] if prx else ""
        except OSError:
            prx_sha = menu.get("prx", "")
        if menu.get("needed") or menu.get("setting") != home_menu or (home_menu and prx_sha != menu.get("prx")):
            if menu.get("needed") or menu.get("setting") is not None:
                p.shared.append("the PSPURP menu on HOME")
    return p

