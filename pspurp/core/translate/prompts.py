"""Prompt text and answer schemas. The fixed prefix (rules, whole script, bible) is identical for every call
of a run so it caches; everything per call goes into the user message."""
from __future__ import annotations

import json
from typing import Iterable, Optional

from .checks import NEW_PAGE, TargetLanguage, protect
from .extract import Script, Unit

KIND_LABEL = {
    "message": "message box", "choice": "choice list", "db": "database/menu text", "mapname": "map name",
    "actor_name": "character name", "actor_title": "character title", "strpic": "picture text",
}


def rules(lang: TargetLanguage, source_hint: str = "") -> str:
    return f"""You are a professional game localizer translating an RPG Maker 2000/2003 game into {lang.english}.
The translation is installed as an EasyRPG language pack and played on a Sony PSP, with no human review, so
every line you write goes straight to players. Translate faithfully and naturally, as a skilled human
localizer would: keep meaning, tone, humour, character voices and the game's style (including deliberate
misspellings, shouting in capitals, odd grammar). Adapt wordplay and jokes so they work in {lang.english}.
Never add notes, never censor, never summarize.

Format rules (a program checks them):
- Text is given with control codes replaced by tokens {{{{1}}}}, {{{{2}}}}... Keep every token exactly once,
  in a sensible place (tokens around colored words should stay around the translated words).
- Message boxes: at most 4 lines, each line at most the given column width (letters and punctuation = 1
  column, Japanese full-width characters = 2). Break lines yourself with \\n. If a message really can't fit,
  continue it in a new box: put a line containing exactly {NEW_PAGE} between the boxes (each box max 4 lines).
- Choice lists: exactly one line per choice, same order, short.
- Menu/database text, names and terms: keep them about as short as the original; they sit in narrow windows.
- Use only characters a {lang.english} keyboard produces; no emoji.
- Names of characters, places, items and skills: follow the glossary exactly once it exists.
{source_hint}
Input entries look like: [id] (kind, max lines x columns, speaker face) text"""


def script_text(script: Script, scene_ids: Optional[set] = None) -> str:
    """The whole source script in story order, one entry per line (newlines shown as \\n)."""
    out = []
    for sc in script.scenes:
        if scene_ids is not None and sc.sid not in scene_ids:
            continue
        out.append(f"## {sc.sid}: {sc.title}")
        for uid in sc.uids:
            u = script.units[uid]
            tag = f" {u.context}" if u.context else ""
            tag += f" face={u.face}" if u.face else ""
            out.append(f"[{uid}{tag}] {protect(u.source).text}".replace("\n", "\\n"))
    return "\n".join(out)


def unit_line(u: Unit, text: Optional[str] = None) -> str:
    bits = [KIND_LABEL.get(u.kind, u.kind)]
    if u.kind == "choice":
        bits.append(f"{u.choices} choices x {u.width} cols")
    elif u.width:
        bits.append(f"{u.max_lines} lines x {u.width} cols")
    if u.context:
        bits.append(u.context)
    if u.face:
        bits.append(f"face {u.face}")
    src = protect(u.source).text if text is None else text
    return f"[{u.uid}] ({', '.join(bits)}) " + json.dumps(src, ensure_ascii=False)


TRANSLATION_SCHEMA = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["translations"],
    "additionalProperties": False,
}

BIBLE_SCHEMA = {
    "type": "object",
    "properties": {
        "setting": {"type": "string"},
        "glossary": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"source": {"type": "string"}, "target": {"type": "string"},
                               "kind": {"type": "string"}, "note": {"type": "string"}},
                "required": ["source", "target", "kind", "note"],
                "additionalProperties": False,
            },
        },
        "voices": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"face": {"type": "string"}, "character": {"type": "string"},
                               "voice": {"type": "string"}},
                "required": ["face", "character", "voice"],
                "additionalProperties": False,
            },
        },
        "summaries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"scene": {"type": "string"}, "summary": {"type": "string"}},
                "required": ["scene", "summary"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["setting", "glossary", "voices", "summaries"],
    "additionalProperties": False,
}


def bible_request(lang: TargetLanguage, partial: bool) -> str:
    extra = ("This is only one part of a long game; also give a one-sentence plot summary for every scene "
             "(## heading) in this part." if partial else "Leave \"summaries\" empty.")
    return f"""Read the whole game script above and prepare the localization bible for {lang.english}:
- "setting": 4-8 sentences on the world, story, tone, humour and register to use (formal/informal address,
  how characters talk to each other).
- "glossary": every recurring proper noun and fixed term (characters, places, items, skills, enemies,
  invented words, menu terms that repeat) with the ONE translation to use everywhere ("kind": character,
  place, item, skill, enemy, term, other). Keep names that shouldn't be translated as they are.
- "voices": for each face graphic used in messages (as written after face=), who speaks and how
  (personality, speech quirks, how to render them in {lang.english}).
{extra}"""


def bible_text(bible: dict) -> str:
    lines = ["# Localization bible (follow it)", "## Setting and tone", bible.get("setting", "").strip(),
             "## Glossary (source => translation)"]
    for g in bible.get("glossary", []):
        note = f"  ({g.get('kind', '')}{'; ' + g['note'] if g.get('note') else ''})"
        lines.append(f"{g.get('source', '')} => {g.get('target', '')}{note}")
    lines.append("## Character voices by face graphic")
    for v in bible.get("voices", []):
        lines.append(f"{v.get('face', '')}: {v.get('character', '')} - {v.get('voice', '')}")
    if bible.get("summaries"):
        lines.append("## Plot summary by scene")
        for s in bible["summaries"]:
            lines.append(f"{s.get('scene', '')}: {s.get('summary', '')}")
    return "\n".join(lines)


def translate_request(lang: TargetLanguage, units: Iterable[Unit], scene_titles: list[str],
                      previous: list[tuple[Unit, str]], memory: list[tuple[str, str]]) -> str:
    parts = []
    if previous:
        parts.append("Already translated just before (for continuity, do not repeat them):")
        parts += [f"[{u.uid}] {json.dumps(u.source, ensure_ascii=False)} => {json.dumps(t, ensure_ascii=False)}"
                  for u, t in previous]
    if memory:
        parts.append("\nTranslation memory (reuse these renderings):")
        parts += [f"{json.dumps(s, ensure_ascii=False)} => {json.dumps(t, ensure_ascii=False)}" for s, t in memory]
    parts.append(f"\nTranslate these entries into {lang.english} (scenes: {'; '.join(scene_titles)}):")
    parts += [unit_line(u) for u in units]
    parts.append('\nAnswer as {"translations": [{"id": "...", "text": "..."}]} with one item per id.')
    return "\n".join(parts)


def retry_request(lang: TargetLanguage, items: list[tuple[Unit, str, list[str]]]) -> str:
    parts = [f"Some {lang.english} translations broke the format rules. Fix each one (keep the meaning):"]
    for u, text, problems in items:
        parts.append(unit_line(u))
        parts.append(f"  your translation: {json.dumps(text, ensure_ascii=False)}")
        parts.append("  problems: " + "; ".join(problems))
    parts.append('\nAnswer as {"translations": [{"id": "...", "text": "..."}]} for these ids only.')
    return "\n".join(parts)


def review_request(lang: TargetLanguage, items: list[tuple[Unit, str]], scene_titles: list[str]) -> str:
    parts = [f"Review this {lang.english} translation as a strict localization editor (scenes: "
             f"{'; '.join(scene_titles)}). Check each line against the source and the whole script: wrong "
             "meaning, wrong speaker or addressee, voice or register that doesn't fit the character, glossary "
             "not followed, wordplay that didn't survive, unnatural phrasing, inconsistency with nearby lines. "
             "Return ONLY the entries that need a correction, with the full corrected text (same format rules). "
             'If everything is fine return {"translations": []}.']
    for u, t in items:
        parts.append(unit_line(u))
        parts.append(f"  translation: {json.dumps(t, ensure_ascii=False)}")
    parts.append('\nAnswer as {"translations": [{"id": "...", "text": "..."}]}.')
    return "\n".join(parts)
