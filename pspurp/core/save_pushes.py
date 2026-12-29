"""Saves on their way to a PSP: remembered until all of them are there, so a copy that broke off is finished.

A sync (or a restore) puts a game's saves on the PSP file by file. When it breaks off between two of them (the cable, a
stick that doesn't take a file), the PSP holds a mix nobody ever played. That is neither this PSP's progress nor a
backup of it: the next sync puts the rest there (twoway.choose_saves). Unless he has played on: any save that is
neither what was there before nor what was sent is his own, and then the PSP's saves win as always. A record never
outranks what came after it (current()): a later backup of this PSP's saves, or his next restore, ends it.

Kept per memory stick next to its mirror (``psp-shadow/<card>/save-pushes.json``), written before the first file goes:
``{game id: {"backup": id, "before": [[name, size, sha]], "target": […], "picked": bool, "known": [backup ids of this
PSP there were by then]}}``."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Iterable, Optional

from . import there

FILE = "save-pushes.json"
DONE, UNFINISHED, CHANGED = "done", "unfinished", "changed"


def _file(lib, card_id: str) -> Optional[Path]:
    from .sync_core import shadow_name
    if not card_id:                     # a stick without an id could be any
        return None
    root, name = Path(lib.root) / "psp-shadow", shadow_name(card_id)
    try:
        name = next((n for n in there.listdir(root) if n.lower() == name.lower()), name)
    except OSError:
        pass
    return root / name / FILE


def load(lib, card_id: str) -> dict:
    p = _file(lib, card_id)
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p is not None else {}
    except (OSError, ValueError):
        return {}
    return {g: r for g, r in d.items() if isinstance(r, dict) and r.get("backup") and r.get("target")} \
        if isinstance(d, dict) else {}


def _store(lib, card_id: str, recs: dict) -> None:
    p = _file(lib, card_id)
    if p is None:
        return
    if not recs:
        p.unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(recs, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _own(backups: Iterable, card_id: str) -> list[str]:
    """The backups of what this PSP had by its own (not a mix, not what a restore put aside)."""
    from . import save_origin
    return [b.id for b in backups if save_origin.origin_of(b.id) == card_id.lower() and not b.replaced and not b.partial]


def begin(lib, card_id: str, pushes: dict) -> None:
    """``pushes``: {game id: (backup id, before, target, picked)}, the two as fingerprints (twoway.SaveSide). One that
    changes nothing needs no record, but it is his last word: an older one of that game goes."""
    from . import saves
    recs = load(lib, card_id)
    new = {g: r for g, r in recs.items() if g not in pushes}
    for g, (bid, before, target, picked) in pushes.items():
        if target and target != before:
            new[g] = {"backup": bid, "before": sorted(map(list, before)), "target": sorted(map(list, target)),
                      "picked": picked, "known": _own(saves.list_backups(lib, g), card_id)}
    if new == recs:
        return
    try:
        _store(lib, card_id, new)
    except OSError as e:                # (then a copy that breaks off isn't finished by itself)
        print(f"save pushes: {e}", file=sys.stderr)


def current(lib, card_id: str, game_id: str, backups: Iterable) -> Optional[dict]:
    """The record of this game while it still counts: its backup is there, and the library got no saves of this PSP
    since (he played on, they were backed up, and the game or its saves went off the PSP). ``backups``: list_backups."""
    rec, backups = load(lib, card_id).get(game_id), list(backups)
    if rec is None or not any(b.id == rec["backup"] for b in backups):
        return None
    return rec if set(_own(backups, card_id)) <= set(rec.get("known") or ()) else None


def forget(lib, card_id: str, game_ids: Iterable[str]) -> None:
    recs, gone = load(lib, card_id), set(game_ids)
    if gone & set(recs):
        try:
            _store(lib, card_id, {g: r for g, r in recs.items() if g not in gone})
        except OSError as e:
            print(f"save pushes: {e}", file=sys.stderr)


def _set(rec: dict, key: str) -> frozenset:
    return frozenset(tuple(x) for x in rec.get(key) or ())


def before(rec: dict) -> frozenset:
    return _set(rec, "before")


def state(rec: dict, now: Iterable) -> str:
    """How far this push got, by what the PSP has (a fingerprint). A file that was to be replaced may be missing (the
    cable went between taking the old one away and the new one's name); one that was to stay may not."""
    now, had, target = frozenset(now), before(rec), _set(rec, "target")
    if now == target:
        return DONE
    return UNFINISHED if now <= had | target and had & target <= now else CHANGED


def arrived(rec: dict, now: Iterable) -> bool:
    """Some of it got there (else the PSP still has what it had)."""
    return frozenset(now) != before(rec)


def missing(rec: dict, now: Iterable) -> int:
    return len(_set(rec, "target") - frozenset(now))


def partial(lib, game_id: str, card_root, cg) -> bool:
    """What the PSP has of this game (``cg``) is a mix a broken-off copy left."""
    from . import save_origin, saves, twoway
    cid = save_origin.card_of(card_root)
    rec = current(lib, cid, game_id, saves.list_backups(lib, game_id)) if game_id in load(lib, cid) else None
    side = twoway.card_side(cg) if rec is not None else None       # (the saves are read only when there is a record)
    return side is not None and state(rec, side.fingerprint) == UNFINISHED and arrived(rec, side.fingerprint)


def settle(lib, card_root, sh=None) -> None:
    """The PSP's saves are known (after a sync, before the next): what is complete, or was played on, is over. Saves he
    picked over the PSP's own stay there (saves.note_restored); what the sync sent by itself needs no such mark: another
    PSP's newer saves are still offered. ``sh``: the shadow card, for files that couldn't be read."""
    from . import save_origin, saves, sync, twoway, unread
    from .shadow import placeholder_info
    cid = save_origin.card_of(card_root)
    recs = load(lib, cid)
    if not recs:
        return
    over, picked = [], []
    for gid, rec in recs.items():
        if gid not in lib or current(lib, cid, gid, saves.list_backups(lib, gid)) is None:
            over.append(gid)
            continue
        cg = sync.locate_game(lib, gid, card_root)
        files = cg.saves() if cg is not None else []
        if any(placeholder_info(p) is not None for p in files) or \
                (sh is not None and cg is not None and unread.why(sh, [cg.path], files)):
            continue
        side = twoway.card_side(cg) if cg is not None else None
        st = state(rec, side.fingerprint if side is not None else ())
        if st != UNFINISHED:
            over.append(gid)
            if st == DONE and rec.get("picked"):
                picked.append((gid, cg))
    forget(lib, cid, over)
    for gid, cg in picked:
        saves.note_restored(lib, gid, cg, card_root)
