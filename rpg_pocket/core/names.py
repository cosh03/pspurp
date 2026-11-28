"""Folder names on the memory stick."""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable

_FAT_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def ascii_folder_name(title: str, max_len: int = 24) -> str:
    """Short ASCII name for per-game layout: 'Space Funeral!' -> 'SpaceFuneral'."""
    t = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    words = re.findall(r"[A-Za-z0-9]+", t)
    name = "".join(w[:1].upper() + w[1:] for w in words)[:max_len]
    return name or "Game"


def readable_folder_name(title: str, max_len: int = 40) -> str:
    """Readable, FAT-safe name for launcher layout (shown in the engine's game picker)."""
    t = _FAT_BAD.sub("", title)
    t = re.sub(r"\s+", " ", t).strip()
    t = t[:max_len].rstrip(" .")
    if not t or t.upper() in _RESERVED:
        t = (t + " game").strip() if t else "Game"
    return t


def dedupe(name: str, taken: Iterable[str], max_len: int) -> str:
    low = {t.lower() for t in taken}
    if name.lower() not in low:
        return name
    i = 2
    while True:
        suffix = f" {i}" if " " in name or not name.isalnum() else str(i)
        cand = name[:max_len - len(suffix)].rstrip(" .") + suffix
        if cand.lower() not in low:
            return cand
        i += 1


def safe_file_part(part: str) -> str:
    """A file/folder name that works on the FAT memory stick (and in JSON / on Windows).

    Names that were not valid UTF-8 (Japanese Shift-JIS names unpacked on Linux) are decoded as
    Shift-JIS; characters FAT forbids become "_".
    """
    try:
        part.encode("utf-8")
    except UnicodeEncodeError:
        raw = part.encode("utf-8", "surrogateescape")
        try:
            part = raw.decode("cp932")
        except UnicodeDecodeError:
            part = raw.decode("utf-8", "replace")
    part = _FAT_BAD.sub("_", part).rstrip(" .")
    return part or "_"
