"""Free-space watch over pspurp-link: the card's free space is noted after each sync / full card read (the
"mark", kept in the shadow's meta); at the next connect a drop that nothing written explains is reported.

Background: 2026-12-08 a card lost all of its free space (one orphaned FAT chain, ~290 MB) some time after a
link push, with no file written. The PSP's own free counter showed it on the next boot, so comparing the
hello's free space against the mark catches it at connect, before the weekly full read would.

Pure functions; pending.py does the I/O (hello numbers, journal, the listing behind measure_lost_link)."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

KEY = "space_mark"
DROP_MIN = 16 << 20          # smaller drops are saves / settings / directory growth: not worth a look


@dataclass(frozen=True)
class Mark:
    free: int
    total: int
    at: float
    seq: int = 0             # the PSP journal's seq at that point (0 = unknown)


def set_mark(meta: dict, free: Optional[int], total: Optional[int], seq: int = 0,
             now: Optional[float] = None) -> None:
    """Remember the free space right after a sync / full read. Unknown numbers clear the mark (no false alarm)."""
    if free is None or not total:
        meta.pop(KEY, None)
        return
    meta[KEY] = {"free": int(free), "total": int(total), "at": float(now if now is not None else time.time()),
                 "seq": int(seq or 0)}


def get_mark(meta: dict) -> Optional[Mark]:
    m = meta.get(KEY)
    if not isinstance(m, dict):
        return None
    try:
        return Mark(int(m["free"]), int(m["total"]), float(m.get("at") or 0), int(m.get("seq") or 0))
    except (KeyError, TypeError, ValueError):
        return None


def drop(mark: Optional[Mark], free: Optional[int], total: Optional[int]) -> int:
    """Bytes of free space gone since the mark (0 when unknown, grown, or another card / size)."""
    if mark is None or free is None or not total or int(total) != mark.total:
        return 0
    return max(0, mark.free - int(free))


def suspicious(mark: Optional[Mark], free: Optional[int], total: Optional[int], writes: int,
               written_bytes: int = 0) -> int:
    """The unexplained drop worth a check at connect (0 = fine).

    ``writes``: PSP-side file changes since the mark (journal entries not from the link): with any, only a drop
    beyond what they could account for (``written_bytes``, cluster-rounded sizes if known) counts."""
    d = drop(mark, free, total)
    if writes:
        d -= max(0, int(written_bytes))
    return d if d > DROP_MIN else 0


def mb(n: int) -> int:
    return int(round(n / (1 << 20)))


def journal_writes(journals, since_seq: int = 0) -> tuple[int, int]:
    """PSP-side file changes in link_state.Journal copies after ``since_seq``: (count, bytes written).
    The link's own writes (src "link") are left out: they come with a sync, which sets a new mark."""
    n = size = 0
    seen: set = set()
    for j in journals or []:
        for e in getattr(j, "entries", None) or []:
            seq = int(getattr(e, "seq", 0) or 0)
            if seq in seen or (since_seq and seq <= since_seq) or getattr(e, "src", "") == "link":
                continue
            seen.add(seq)
            if getattr(e, "op", "") in ("write", "mkdir", "rename"):
                n += 1
                size += int(getattr(e, "size", 0) or 0)
    return n, size
