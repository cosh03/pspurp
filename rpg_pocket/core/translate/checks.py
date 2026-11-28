"""Mechanical safety net around the model: control-code protection, PSP font/width limits, line checks,
and the list of target languages the PSP build can show."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

from ..errors import RPGPocketError
from . import fontdata

NEW_PAGE = "<easyrpg:new_page>"

# RPG Maker 2000/2003 message codes (EasyRPG window_message.cpp): \C[n] \S[n] \N[n] \V[n] (args may nest \V[n]),
# and the one-character codes \$ \! \. \| \^ \> \< \_ \\ ; Maniac/2k3 extras like \{ \} too.
_CODE = re.compile(r"\\[CcSsNnVvTtFf]\[(?:\d+|\\[Vv]\[\d+\])\]|\\[$!.|^><_\\{}]")
_TOKEN = re.compile(r"\{\{(\d+)\}\}")


@dataclass
class Protected:
    text: str
    codes: list[str]


def protect(text: str) -> Protected:
    codes: list[str] = []

    def sub(m: re.Match) -> str:
        codes.append(m.group(0))
        return "{{%d}}" % len(codes)

    return Protected(_CODE.sub(sub, text), codes)


def restore(text: str, codes: list[str]) -> tuple[str, list[str]]:
    """Put the control codes back. Returns (text, problems): every code exactly once, no unknown tokens."""
    problems = []
    seen: dict[int, int] = {}
    for m in _TOKEN.finditer(text):
        n = int(m.group(1))
        seen[n] = seen.get(n, 0) + 1
    for i in range(1, len(codes) + 1):
        c = seen.get(i, 0)
        if c == 0:
            problems.append(f"control code {{{{{i}}}}} ({codes[i - 1]}) is missing")
        elif c > 1:
            problems.append(f"control code {{{{{i}}}}} is used {c} times, use it once")
    for n in seen:
        if n < 1 or n > len(codes):
            problems.append(f"{{{{{n}}}}} is not a control code of this line, remove it")

    def sub(m: re.Match) -> str:
        n = int(m.group(1))
        return codes[n - 1] if 1 <= n <= len(codes) else ""

    return _TOKEN.sub(sub, text), problems


# ----------------------------------------------------------------------------------------- width
def char_width(ch: str) -> int:
    half, full = fontdata.tables()
    o = ord(ch)
    if o in half:
        return 1
    if o in full:
        return 2
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def unsupported_chars(text: str) -> list[str]:
    half, full = fontdata.tables()
    return sorted({ch for ch in text if ch not in "\n" and ord(ch) not in half and ord(ch) not in full})


def line_width(line: str, name_width: int = 8) -> int:
    """Columns the engine draws for one line (6 px each); control codes take no room, \\N[n] = a name."""
    w = 0
    for m in re.finditer(_CODE.pattern + r"|.", line, re.S):
        tok = m.group(0)
        if len(tok) == 1:
            w += char_width(tok)
        elif tok[:2].lower() == "\\n":
            w += name_width
        elif tok[:2].lower() == "\\v":
            w += 4
        elif tok == "\\\\":
            w += 1
    return w


# Typographic characters some fonts lack -> safe stand-ins (only used when the PSP font has no glyph).
_FALLBACK = {"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u2014": "-",
             "\u2013": "-", "\u00a0": " ", "\u201e": '"', "\u00ab": '"', "\u00bb": '"'}


def normalize(text: str) -> str:
    half, full = fontdata.tables()
    return "".join(_FALLBACK.get(ch, ch) if ord(ch) not in half and ord(ch) not in full else ch for ch in text)


# ----------------------------------------------------------------------------------------- languages
@dataclass(frozen=True)
class TargetLanguage:
    code: str        # ISO 639-1 (meta.ini Code)
    english: str     # for prompts
    native: str      # shown in the engine's language menu (meta.ini Name)
    folder: str      # Language/<folder> (ASCII)


LANGUAGES: dict[str, TargetLanguage] = {l.code: l for l in [
    TargetLanguage("en", "English", "English", "English"),
    TargetLanguage("es", "Spanish", "Español", "Espanol"),
    TargetLanguage("pt", "Portuguese (Brazil)", "Português", "Portugues"),
    TargetLanguage("fr", "French", "Français", "Francais"),
    TargetLanguage("de", "German", "Deutsch", "Deutsch"),
    TargetLanguage("it", "Italian", "Italiano", "Italiano"),
    TargetLanguage("nl", "Dutch", "Nederlands", "Nederlands"),
    TargetLanguage("pl", "Polish", "Polski", "Polski"),
    TargetLanguage("ro", "Romanian", "Română", "Romana"),
    TargetLanguage("cs", "Czech", "Čeština", "Cestina"),
    TargetLanguage("hu", "Hungarian", "Magyar", "Magyar"),
    TargetLanguage("tr", "Turkish", "Türkçe", "Turkce"),
    TargetLanguage("sv", "Swedish", "Svenska", "Svenska"),
    TargetLanguage("da", "Danish", "Dansk", "Dansk"),
    TargetLanguage("no", "Norwegian", "Norsk", "Norsk"),
    TargetLanguage("fi", "Finnish", "Suomi", "Suomi"),
    TargetLanguage("el", "Greek", "Ελληνικά", "Greek"),
    TargetLanguage("ru", "Russian", "Русский", "Russian"),
    TargetLanguage("uk", "Ukrainian", "Українська", "Ukrainian"),
    TargetLanguage("bg", "Bulgarian", "Български", "Bulgarian"),
    TargetLanguage("ja", "Japanese", "日本語", "Japanese"),
]}

# The PSP engine is built without the WenQuanYi (Chinese) and Baekmuk (Korean) fonts.
UNSUPPORTED = {"zh": "Chinese", "ko": "Korean", "ar": "Arabic", "he": "Hebrew", "th": "Thai", "hi": "Hindi",
               "vi": "Vietnamese"}


class UnsupportedLanguageError(RPGPocketError):
    pass


def target_language(code: str) -> TargetLanguage:
    c = code.lower().split("-")[0].split("_")[0]
    if c in UNSUPPORTED:
        raise UnsupportedLanguageError(
            f"{UNSUPPORTED[c]} can't be shown on the PSP: the PSP version of the game engine has no font for it.")
    if c not in LANGUAGES:
        raise UnsupportedLanguageError("That language isn't available for translation yet.")
    return LANGUAGES[c]


# ----------------------------------------------------------------------------------------- per-unit checks
_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
_JAPANESE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")


def needs_translation(source: str) -> bool:
    """False for strings with nothing to translate (numbers, punctuation, control codes only)."""
    return bool(_LETTER.search(_CODE.sub("", source)))


def check_unit(unit, translation: str, lang: TargetLanguage, glossary: Optional[list[tuple[str, str]]] = None,
               name_width: int = 8) -> list[str]:
    """Problems with one restored translation (empty = fine)."""
    problems = []
    if not translation.strip():
        return ["the translation is empty"]
    if unit.kind == "choice":
        n = len(translation.split("\n"))
        if n != unit.choices:
            problems.append(f"needs exactly {unit.choices} lines (one per choice), got {n}")
    boxes = translation.split("\n" + NEW_PAGE + "\n") if unit.kind == "message" else [translation]
    if unit.kind != "message" and NEW_PAGE in translation:
        problems.append(f"{NEW_PAGE} is only allowed in message boxes")
    for bi, box in enumerate(boxes):
        lines = box.split("\n")
        limit = unit.max_lines if (unit.kind != "message" or bi == len(boxes) - 1) else 4
        if unit.kind != "choice" and len(lines) > limit:
            problems.append(f"has {len(lines)} lines; at most {limit} fit"
                            + (" (start a new box with a line containing only " + NEW_PAGE + ")"
                               if unit.kind == "message" else ""))
        if unit.width:
            for line in lines:
                w = line_width(line, name_width)
                if w > unit.width:
                    problems.append(f"line is {w} columns wide, max {unit.width}: {line!r}")
    bad = unsupported_chars(translation)
    if bad:
        problems.append("these characters can't be shown on the PSP: " + " ".join(bad))
    src_letters = _CODE.sub("", unit.source)
    if lang.code != "ja" and _JAPANESE.search(translation):
        problems.append("still contains Japanese text")
    elif (translation.strip() == unit.source.strip() and len(_LETTER.findall(src_letters)) >= 12
          and " " in src_letters.strip()):
        problems.append("was left untranslated")
    if _CODE.sub("", translation).count("\\") > _CODE.sub("", unit.source).count("\\"):
        problems.append("stray backslash (backslashes start control codes in RPG Maker)")
    for src, dst in glossary or ():
        if src in unit.source and dst.lower() not in translation.lower():
            problems.append(f"use the glossary name {dst!r} for {src!r}")
    return problems
