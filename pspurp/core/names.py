"""Folder names on the memory stick."""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional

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


_NOT_ON_PSP = re.compile("[\u0080-]")


def _as_sjis(raw: bytes) -> Optional[str]:
    """``raw`` read as the PSP's Shift-JIS; None where the PSP refuses it. Python's cp932 also takes 0x80, 0xA0 and
    0xFD-0xFF (U+0080, U+F8F0-F8F3) and the user-defined rows F0-F9 (U+E000-E757), which the PSP's driver
    doesn't (HW 2026-12-11: "ゲーム" ends in 0xA0 and can't be opened)."""
    try:
        s = raw.decode("cp932")
    except UnicodeDecodeError:
        return None
    return None if _NOT_ON_PSP.search(s) else s


def psp_storable(rel: str) -> bool:
    """The PSP's FAT driver reads file names as Shift-JIS bytes while every PSP program (the link, the engines) passes
    UTF-8: a name exists on the PSP only when its UTF-8 bytes also form valid Shift-JIS. Accents and kana pass; most
    kanji and half-width katakana don't (HW 2026-12-10: "f\u6392", "\u65e5\u672c\u8a9e", "\uff90" -> 80010002/80010016)."""
    return _as_sjis(rel.encode("utf-8")) is not None


# ---- names as the PC sees them on the stick ---------------------------------------------------------------------
# The PSP's FAT driver takes the bytes a program passes as Shift-JIS and stores their Unicode in the long name. Every
# PSP program (the engines, the link) passes UTF-8, so "café" is written as "cafﾃｩ": that is the name a computer sees
# in USB storage mode. A file a computer writes as "café" is out of every PSP program's reach (the PSP hands its
# Shift-JIS bytes, not the UTF-8 the program asks for). ``fat_name`` / ``psp_name`` convert one name part each way.

def fat_name(name: str) -> Optional[str]:
    """The name a computer must use on the mounted stick for a file PSP programs open as ``name`` (UTF-8); None when
    the PSP can't hold the name at all (see psp_storable)."""
    if name.isascii():
        return name
    try:
        return _as_sjis(name.encode("utf-8"))
    except UnicodeEncodeError:       # lone surrogates (a name that wasn't text)
        return None


def psp_name(fat: str) -> Optional[str]:
    """The name PSP programs see for a name read off the mounted stick; None when it isn't UTF-8 for them: a name a
    computer wrote as itself ("café", "日本語"), which no PSP program can open by that name."""
    if fat.isascii():
        return fat
    if _NOT_ON_PSP.search(fat):
        return None
    for enc in ("cp932", "shift_jis"):     # the PSP's table may map a few symbols (〜 ∥ －) the JIS way
        try:
            return fat.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return None


def link_unopenable(name: str) -> bool:
    """A name in the PSP's own listing (the link) no program can open by: bytes that aren't UTF-8 (a computer's
    Shift-JIS name, U+FFFD once decoded) or a character FAT never stores (the PSP's stand-in for one it can't
    convert). ``name`` may be a path ("/" separates parts)."""
    return "�" in name or bool(_FAT_BAD.search(name.replace("/", "")))


def fat_rel(rel: str) -> Optional[str]:
    """fat_name for each part of a card-relative path."""
    parts = [fat_name(p) for p in rel.split("/")]
    return None if None in parts else "/".join(parts)


def psp_rel(rel: str) -> Optional[str]:
    """psp_name for each part of a card-relative path."""
    parts = [psp_name(p) for p in rel.split("/")]
    return None if None in parts else "/".join(parts)


def repaired_name(fat: str) -> Optional[str]:
    """For a name a computer wrote as itself (psp_name is None): the name it must get so PSP programs find it under
    the same name; None when the PSP can't hold that name (most kanji, half-width katakana)."""
    if psp_name(fat) is not None:
        return None
    return fat_name(fat)
