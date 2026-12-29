"""Titles the PSP can draw. The launcher's font covers U+0020-007E, U+00A0-00FF and a few typographic extras;
the HOME menu's 8x8 font is ASCII only. Other characters (kana, kanji, hangul, Cyrillic, emoji…) are romanised
with the vendored AnyAscii (``third_party/anyascii``) so a title never shows as "?????"."""
from __future__ import annotations

import itertools
import unicodedata
from typing import Callable

from ..third_party.anyascii import anyascii

# everything the launcher's font has besides U+0020-007E and U+00A0-00FF
LAUNCHER_EXTRAS = frozenset("–—‘’“”•…‹›")


def launcher_can_draw(ch: str) -> bool:
    c = ord(ch)
    return 0x20 <= c <= 0x7E or 0xA0 <= c <= 0xFF or ch in LAUNCHER_EXTRAS


def ascii_can_draw(ch: str) -> bool:
    return 0x20 <= ord(ch) <= 0x7E


def _romanise(text: str, ok: Callable[[str], bool]) -> str:
    """``text`` (NFC, whitespace collapsed) with each run of characters ``ok`` rejects replaced by its
    romanisation. A space separates a romanised run from a letter or digit right next to it ("Ib東方" ->
    "Ib DongFang"); characters with no drawable romanisation are dropped."""
    out, last_src = "", ""          # last_src: the source character of the last romanised piece, "" after kept text
    text = " ".join(unicodedata.normalize("NFC", text).split())
    for keep, chars in itertools.groupby(text, key=ok):
        run = "".join(chars)
        piece = run if keep else "".join(c for c in anyascii(run) if ok(c))
        if not piece:
            continue
        joint = run[0] if not keep else last_src       # the romanised side of the boundary, if any
        if joint and not _in_word(joint) and out and out[-1].isalnum() and piece[0].isalnum():
            piece = " " + piece
        out, last_src = out + piece, ("" if keep else run[-1])
    return " ".join(out.split())


def _in_word(ch: str) -> bool:
    """Accented Latin letters and combining marks romanise inside a word ("Pokémon" -> "Pokemon"), no space."""
    return unicodedata.name(ch, "").startswith("LATIN") or unicodedata.combining(ch) > 0


def needs_display_title(title: str) -> bool:
    """True when the launcher's font lacks a character of ``title``."""
    return not all(launcher_can_draw(c) for c in title)


def display_title(title: str, fallback: str = "") -> str:
    """``title`` as the launcher can draw it (unchanged when it already can, apart from whitespace); never empty:
    ``fallback`` (the game id) when nothing drawable is left."""
    return _romanise(title or "", launcher_can_draw) or fallback or "?"


def ascii_title(title: str, fallback: str = "") -> str:
    """``title`` in plain printable ASCII for the HOME menu's 8x8 font ("Pokémon" -> "Pokemon"); never empty."""
    return _romanise(title or "", ascii_can_draw) or fallback or "?"


def launcher_safe(title: str, fallback: str = "") -> str:
    """For any title the launcher draws (index, last_sync.json, link copy window): ``title`` itself when the font
    has all its characters, else :func:`display_title`."""
    return display_title(title, fallback) if needs_display_title(title or "") else (title or fallback)
