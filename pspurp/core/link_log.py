"""The device page's link log: what happened between this PC and a PSP (connected / disconnected and how, syncs and
their outcome, files the PSP didn't take, WiFi switch, removals), kept per memory stick so it survives restarts.

One JSON line per entry in ``app_data_dir()/link-log/<card id>.jsonl``; the newest ``MAX`` stay (the file is
rewritten once it grows past ``MAX + SLACK`` lines, so appends stay cheap). No Qt.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from .paths import app_data_dir

MAX = 500
SLACK = 100
LEVELS = ("info", "ok", "warn", "error")
_SAFE = re.compile(r"[^0-9A-Za-z_-]")


@dataclass
class Entry:
    when: float
    level: str
    text: str
    detail: str = ""


def log_dir() -> Path:
    return app_data_dir() / "link-log"


class LinkLog:
    def __init__(self, base: Optional[Path] = None) -> None:
        self.base = Path(base) if base is not None else log_dir()
        self._lines: dict[str, int] = {}     # card id -> lines in its file (as far as this process knows)

    def path(self, cid: str) -> Path:
        name = _SAFE.sub("_", cid or "") or "unknown"
        return self.base / f"{name}.jsonl"

    def load(self, cid: str) -> list[Entry]:
        """The card's entries, oldest first (the newest MAX); unreadable lines are skipped."""
        out: list[Entry] = []
        try:
            text = self.path(cid).read_text(encoding="utf-8", errors="replace")
        except OSError:
            self._lines[cid] = 0
            return out
        lines = text.splitlines()
        self._lines[cid] = len(lines)
        for ln in lines[-MAX:]:
            try:
                d = json.loads(ln)
                out.append(Entry(float(d["when"]), str(d.get("level", "info")), str(d.get("text", "")),
                                 str(d.get("detail", ""))))
            except (ValueError, KeyError, TypeError):
                continue
        return out

    def add(self, cid: str, level: str, text: str, detail: str = "", when: Optional[float] = None) -> Entry:
        e = Entry(time.time() if when is None else float(when), level if level in LEVELS else "info", text, detail)
        if not cid:
            return e                          # no card id yet: shown this session only
        p = self.path(cid)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            if cid not in self._lines:
                self.load(cid)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(e), ensure_ascii=False) + "\n")
            self._lines[cid] = self._lines.get(cid, 0) + 1
            if self._lines[cid] > MAX + SLACK:
                self._trim(cid)
        except OSError:
            pass                              # a log must never break the link
        return e

    def _trim(self, cid: str) -> None:
        keep = self.load(cid)[-MAX:]
        p = self.path(cid)
        tmp = p.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(asdict(e), ensure_ascii=False) + "\n" for e in keep), encoding="utf-8")
        tmp.replace(p)
        self._lines[cid] = len(keep)
