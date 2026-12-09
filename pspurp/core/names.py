"""Folder names on the memory stick."""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable

_FAT_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def meaningful(name: str) -> bool:
    """A folder name that says something: at least two letters/digits (never a lone "X")."""
    return len(re.findall(r"[^\W_]", name or "")) >= 2


def source_word(source: str) -> str:
    """The file/folder a game came from, without the store prefix and extensions: "itch.io: soulstice.love" -> "soulstice"."""
    s = re.sub(r"^[\w.-]+:\s*", "", (source or "").strip())
    s = s.replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r"(\.[A-Za-z0-9]{1,5})+$", "", s) or s


def ascii_folder_name(title: str, max_len: int = 24, alts: Iterable[str] = ()) -> str:
    """Short ASCII name for per-game layout: 'Space Funeral!' -> 'SpaceFuneral'. A title that gives nothing readable
    (non-Latin, punctuation, one letter) falls back to ``alts`` in order (the source file's name, the game id)."""
    first = ""
    for cand in (title, *alts):
        t = unicodedata.normalize("NFKD", cand or "").encode("ascii", "ignore").decode()
        words = re.findall(r"[A-Za-z0-9]+", t)
        name = "".join(w[:1].upper() + w[1:] for w in words)[:max_len]
        if meaningful(name):
            return name
        first = first or name
    return first or "Game"


def readable_folder_name(title: str, max_len: int = 40, alts: Iterable[str] = ()) -> str:
    """Readable, FAT-safe name for launcher layout (shown in the engine's game picker)."""
    first = ""
    for cand in (title, *alts):
        t = _FAT_BAD.sub("", cand or "")
        t = re.sub(r"\s+", " ", t).strip()
        t = t[:max_len].rstrip(" .")
        if t and t.upper() in _RESERVED:
            t = t + " game"
        if meaningful(t):
            return t
        first = first or t
    return first or "Game"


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


def psp_storable(rel: str) -> bool:
    """The PSP's FAT driver reads file names as Shift-JIS bytes while every PSP program (the link, the engines) passes
    UTF-8: a name exists on the PSP only when its UTF-8 bytes also form valid Shift-JIS. Accents and kana pass; most
    kanji and half-width katakana don't (HW 2026-12-10: "f\u6392", "\u65e5\u672c\u8a9e", "\uff90" -> 80010002/80010016)."""
    try:
        rel.encode("utf-8").decode("cp932")
        return True
    except UnicodeDecodeError:
        return False
