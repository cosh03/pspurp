"""``PSP/PSPURP/last_sync.json``: a small summary of the last sync, written on the memory stick as the sync's
last step. The PSP launcher reads it after the USB eject and shows what changed."""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

REPORT_NAME = "last_sync.json"
MAX_LIST = 50
MAX_PROBLEMS = 20


def report_path(card_root: Path) -> Path:
    return Path(card_root) / "PSP" / "PSPURP" / REPORT_NAME


@dataclass
class Tally:
    """What a sync did, collected while it runs."""
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    imported: list[str] = field(default_factory=list)
    saves_backed_up: set[str] = field(default_factory=set)   # game keys
    saves_pushed: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)


def action_note(label: str) -> str:
    """A shared-files action label as a past-tense note: "Update the PSPURP launcher" -> "PSPURP launcher updated".
    "" for the game list refresh that comes with every sync (noise on the PSP)."""
    if label == "Update the PSPURP game list":
        return ""
    for verb, done in (("Install ", "installed"), ("Update ", "updated")):
        if label.startswith(verb):
            rest = label[len(verb):]
            rest = rest[4:] if rest.startswith("the ") else rest
            return f"{rest[:1].upper()}{rest[1:]} {done}"
    return label


def free_mb(card_root: Path) -> Optional[int]:
    try:
        from .card import disk_usage
        return int(disk_usage(card_root)[0] // (1024 * 1024))
    except OSError:
        return None


def new_stamp() -> str:
    return f"{int(time.time() * 1000)}{secrets.token_hex(2)}"


def _strs(items, cap: int = MAX_LIST) -> list[str]:
    """Unique non-empty lines, in the form the launcher's font can draw (CJK titles romanised, not "?????")."""
    from .romanize import launcher_safe
    out: list[str] = []
    for x in items:
        s = launcher_safe(str(x))
        if s and s not in out:
            out.append(s)
    return out[:cap]


def build_report(tally: Tally, failed: dict, free_before_mb: Optional[int], free_after_mb: Optional[int],
                 stamp: Optional[str] = None, now: Optional[float] = None) -> dict:
    """The report as a JSON-ready dict (schema version 1)."""
    return {
        "version": 1,
        "stamp": stamp or new_stamp(),
        "time": int(time.time() if now is None else now),
        "added": _strs(tally.added),
        "updated": _strs(tally.updated),
        "removed": _strs(tally.removed),
        "imported": _strs(tally.imported),
        "saves_backed_up": len(tally.saves_backed_up),
        "saves_pushed": len(tally.saves_pushed),
        "problems": _strs((f"{t}: {m}" for t, m in failed.items()), MAX_PROBLEMS),
        "free_before_mb": free_before_mb,
        "free_after_mb": free_after_mb,
        "notes": _strs(tally.notes),
    }


def write_report(card_root: Path, report: dict) -> Path:
    """Atomic write: a temp file in the same folder, os.replace, then fsync the folder where possible."""
    dest = report_path(card_root)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    data = json.dumps(report, ensure_ascii=False, indent=1).encode("utf-8")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    try:
        fd = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except (OSError, AttributeError):
        pass    # not possible on Windows / some file systems
    return dest


def write_safely(card_root: Path, tally: Tally, failed: dict, free_before_mb: Optional[int]) -> Optional[Path]:
    """Build + write the report; never raises (a failed report must not fail a finished sync)."""
    try:
        rep = build_report(tally, failed, free_before_mb, free_mb(card_root))
        return write_report(card_root, rep)
    except Exception as e:  # noqa: BLE001
        log.warning("last_sync.json not written: %s", e)
        return None
