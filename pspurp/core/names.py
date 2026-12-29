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


# ---- the bytes a name has on the PSP (#94) ----------------------------------------------------------------------
# The PSP's FAT driver takes the bytes a program passes as Shift-JIS and stores their Unicode in the long name; bytes
# that aren't Shift-JIS it refuses (80010002). A name part (str) is passed as one of two byte forms:
#   1. its UTF-8 bytes, when they also form Shift-JIS the PSP takes: ASCII, accents, most kana ("café" -> on the
#      stick "cafﾃｩ"). Engines that don't convert names (they all pass UTF-8) open these, so this form comes first.
#   2. else its Shift-JIS (cp932) bytes, when the name has them and they aren't UTF-8: kanji, half-width katakana,
#      kana whose UTF-8 isn't Shift-JIS ("日本語" -> on the stick "日本語", the real name). The EasyRPG player and
#      the link convert these (player src/platform/psp/psp_names.cpp: the same rules).
#   3. else an ASCII stand-in, each run of other characters as "~u" + its UTF-16 code units in hex + "~"
#      ("スポット.xyz" -> "~u30b930dd30c330c8~.xyz"): names with a Shift-JIS trail byte 0x5C / 0x7C (ソ, ポ, 表, 弓, …),
#      extension kanji, characters outside Shift-JIS ("café日本", "€"). GitHub issue #1: ten Yume Nikki files.
# Reading bytes back: a stand-in is its name, else UTF-8 when they are UTF-8, else Shift-JIS, so the forms never
# collide. ``psp_bytes`` / ``from_psp_bytes`` are the PSP side (the link); ``fat_name`` / ``psp_name`` the same names
# as a computer sees them on the mounted stick.

# Systems whose PSP player converts names (forms 2 and 3); the other engines pass UTF-8 only, so for their games a name
# without form 1 is as good as unstorable (sync leaves it out).
SJIS_NAME_SYSTEMS = frozenset({"rpgmaker"})


def _ext_kanji(raw: bytes) -> bool:
    """Shift-JIS bytes holding an NEC-selected / IBM extension kanji (lead 0xED-0xEE, 0xFA-0xFC): cp932 has two codes
    for each and the converters disagree on which one to write (Python ED40, ICU FA5C for "纊"), and the PSP's table
    is unverified for them, so form 2 leaves them out."""
    i = 0
    while i < len(raw):
        c = raw[i]
        if c < 0x80 or 0xA1 <= c <= 0xDF:
            i += 1
            continue
        if 0xED <= c <= 0xEE or 0xFA <= c <= 0xFC:
            return True
        i += 2
    return False


_ALIAS = re.compile("~u((?:[0-9a-f]{4})+)~", re.I)     # (any case: FAT keeps an 8.3 name's case only as flags)
_ALIAS_MAX = 200      # bytes of one stand-in part: longer ones would outgrow the PSP's path length
_NO_ALIAS = re.compile("[\ufffd<>:\"/\\\\|?*\x00-\x1f]")   # bytes that were no name (U+FFFD), characters FAT refuses


def _alias(name: str) -> Optional[bytes]:
    """Form 3 of a name part (the player's PspNames::Canonical writes the same); None when it has none."""
    if _NO_ALIAS.search(name):
        return None
    try:
        raw = re.sub(r"[^\x00-\x7f]+", lambda m: f"~u{m[0].encode('utf-16-be').hex()}~", name).encode()
    except UnicodeEncodeError:       # lone surrogates
        return None
    return raw if len(raw) <= _ALIAS_MAX else None


def _from_alias(part: str) -> Optional[str]:
    """The name an ASCII part stands for; None when it isn't a stand-in this module (or the player) writes."""
    if "~" not in part or not part.isascii():
        return None
    try:
        name = _ALIAS.sub(lambda m: bytes.fromhex(m[1]).decode("utf-16-be"), part)
    except UnicodeDecodeError:
        return None
    if name.isascii():
        return None
    raw = _part_bytes(name)
    return name if raw is not None and raw.lower() == part.lower().encode() else None


def real_name(rel: str) -> str:
    """A path copied off a memory stick by hand: each stand-in part (form 3) as the name it stands for."""
    return "/".join(_from_alias(p) or p for p in rel.split("/"))


def _part_bytes(name: str, sjis: bool = True) -> Optional[bytes]:
    """The bytes one name part (no "/") has on the PSP; None when it can't have any (``sjis`` False: form 1 only)."""
    if name.isascii():       # (a file really called "~u5341~.wav" would read back as "十.wav")
        return name.encode() if _from_alias(name) is None else None
    try:
        raw = name.encode("utf-8")
    except UnicodeEncodeError:       # lone surrogates (a name that wasn't text)
        return None
    if _as_sjis(raw) is not None:
        return raw
    if not sjis:
        return None
    try:
        raw = name.encode("cp932")
    except UnicodeEncodeError:
        return _alias(name)
    if _as_sjis(raw) != name or _ext_kanji(raw) or b"\\" in raw or b"|" in raw:
        # a character the PSP refuses, one cp932 maps to another ("¬" -> "￢"), an extension kanji (two codes each),
        # or a trail byte 0x5C / 0x7C ("十", "表", "ソ"): the link refuses "\\" in paths (HW 2026-12-12: "十.txt"
        # 8F580001) and the PSP's driver is unverified for both
        return _alias(name)
    try:
        raw.decode("utf-8")
        return _alias(name)          # it would read back as UTF-8: another name
    except UnicodeDecodeError:
        return raw


def psp_bytes(rel: str) -> Optional[bytes]:
    """The bytes PSP programs pass for ``rel`` (a name or a "/" path); None when some part can't be stored."""
    parts = [_part_bytes(p) for p in rel.split("/")]
    return None if None in parts else b"/".join(parts)


def link_bytes(path: str) -> bytes:
    """The bytes the link sends for a PSP path ("ms0:/PSP/GAME/日本語/a.txt"); a part the PSP can't store goes as its
    UTF-8 (the PSP then refuses it, as it always did)."""
    if path.isascii():
        return path.encode()
    return b"/".join(_part_bytes(p) or p.encode("utf-8", "surrogateescape") for p in path.split("/"))


def _part_name(raw: bytes) -> Optional[str]:
    """The name of one part from its PSP bytes; None when no name has these bytes (a computer wrote a name that isn't
    in its PSP form: "ひらがな" as itself where programs use its UTF-8, or Shift-JIS the player can't read)."""
    try:
        name = raw.decode("utf-8")
        return _from_alias(name) or name
    except UnicodeDecodeError:
        pass
    name = _as_sjis(raw)
    return name if name is not None and _part_bytes(name) == raw else None


def from_psp_bytes(raw: bytes) -> str:
    """A name / path as the PSP lists it (bytes) -> the name programs open it by. Bytes no name has come back with
    U+FFFD (link_unopenable), as before #94."""
    return "/".join(n if n is not None else p.decode("utf-8", "replace")
                    for p in raw.split(b"/") for n in (_part_name(p),))


def psp_storable(rel: str, sjis: bool = True) -> bool:
    """The PSP can hold ``rel`` under a name PSP programs open (psp_bytes; ``sjis`` False: as UTF-8, for engines that
    don't convert names). HW 2026-12-10, as UTF-8: "f排", "日本語", "ﾐ" -> 80010002/80010016 (form 2 takes them)."""
    return all(_part_bytes(p, sjis) is not None for p in rel.split("/"))


# ---- names as the PC sees them on the stick ---------------------------------------------------------------------
# The FAT driver stores the Unicode of the PSP bytes read as Shift-JIS: "café" (UTF-8 bytes) is "cafﾃｩ" on the stick,
# "日本語" (Shift-JIS bytes) is "日本語". A file a computer writes as "café" is out of every PSP program's reach (the
# PSP hands its Shift-JIS bytes, which aren't the name's PSP bytes). ``fat_name`` / ``psp_name`` convert one part.

def fat_name(name: str) -> Optional[str]:
    """The name a computer must use on the mounted stick for a file PSP programs open as ``name``; None when the PSP
    can't hold the name at all (see psp_storable)."""
    if name.isascii():
        return name
    raw = _part_bytes(name)
    return None if raw is None else _as_sjis(raw)


def psp_name(fat: str) -> Optional[str]:
    """The name PSP programs see for a name read off the mounted stick; None when no program opens it by a name: a
    name a computer wrote as itself where the PSP name differs ("café", "ひらがな": programs pass their UTF-8)."""
    if fat.isascii():
        return _from_alias(fat) or fat
    if _NOT_ON_PSP.search(fat):
        return None
    for enc in ("cp932", "shift_jis"):     # the PSP's table may map a few symbols (〜 ∥ －) the JIS way
        try:
            name = _part_name(fat.encode(enc))
        except UnicodeEncodeError:
            continue
        if name is not None:
            return name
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
    the same name; None when the PSP can't hold that name (psp_storable)."""
    if psp_name(fat) is not None:
        return None
    good = fat_name(fat)
    # a stand-in only the RPG Maker player reads: a sync writes it where it is wanted, the computer's file stays
    return None if good is None or good.isascii() else good
