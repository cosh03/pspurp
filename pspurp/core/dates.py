"""Dates in the UI's language (English) whatever the process locale is.

Qt sets the C locale from the environment at start-up, so strftime/strptime with %b / %B / %a gave Romanian month
names ("feb.") on a Romanian system while the whole UI is English, and the players' English build dates failed to
parse. Everything that shows or reads a month name goes through here."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def mon(d) -> str:
    """Short English month name of a datetime / date / struct_time."""
    m = getattr(d, "month", None) or getattr(d, "tm_mon")
    return MONTHS[m - 1]


def local_text(iso: str, with_time: bool = False) -> str:
    """A local ISO stamp ("2025-06-11T14:02:33", as the library and run logs store them) → "11 Jun 2025"
    ("11 Jun 2025, 14:02" ``with_time``); "" when it is empty or unreadable."""
    try:
        d = datetime.fromisoformat(str(iso or "").strip())
    except ValueError:
        return ""
    return f"{d.day} {mon(d)} {d.year}" + (f", {d:%H:%M}" if with_time else "")


def parse_c_date(s: str) -> Optional[datetime]:
    """C ``__DATE__ __TIME__`` ("Dec  1 2026 12:34:17") → datetime, else None (locale independent)."""
    p = " ".join(str(s).split()).split(" ")
    try:
        if len(p) != 4 or p[0] not in MONTHS:
            return None
        h, mi, se = (int(x) for x in p[3].split(":"))
        return datetime(int(p[2]), MONTHS.index(p[0]) + 1, int(p[1]), h, mi, se)
    except (ValueError, TypeError):
        return None
