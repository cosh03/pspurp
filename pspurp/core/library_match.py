"""Is this itch.io game already in the library? By its page (itch_url), its itch game id, or — for games added by
hand or from a memory stick, which have no page — by the normalised title (and the author when both sides
know it). A title-only match can be turned into a real link (:func:`link_to_itch`), so updates find it later."""
from __future__ import annotations

import re
import unicodedata
import urllib.parse
from typing import Iterable, Optional

URL, GAME_ID, TITLE = "url", "game_id", "title"

_BRACKETS = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]\s*$")


def normalise_title(title: str) -> str:
    """"Space Funeral: Deluxe" == "space funeral - deluxe"; "Dank Tomb (PICO-8)" == "Dank Tomb";
    "The Mountain" == "Mountain"; accents and punctuation don't count."""
    t = (title or "").strip()
    for _ in range(2):                     # "(demo)", "[PICO-8]" suffixes
        t = _BRACKETS.sub("", t)
    t = unicodedata.normalize("NFKD", t)
    t = "".join(c for c in t if not unicodedata.combining(c)).casefold()
    t = t.replace("&", " and ")
    t = re.sub(r"[^\w]+", " ", t).strip()
    t = re.sub(r"^(the|a|an)\s+", "", t)
    return t


def author_of(url: str) -> str:
    """itch.io page author: the subdomain (``https://thecatamites.itch.io/space-funeral`` → ``thecatamites``)."""
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    return host.split(".")[0] if host.endswith("itch.io") and host.count(".") >= 2 else ""


def _url_key(url: str) -> str:
    return (url or "").strip().rstrip("/").lower().replace("http://", "https://")


def match_game(game, records: Iterable) -> tuple[Optional[object], str]:
    """(library record, how) for an :class:`itch.ItchGame`; (None, "") when it isn't in the library."""
    recs = list(records)
    want = _url_key(getattr(game, "url", ""))
    for r in recs:
        if want and _url_key(getattr(r, "itch_url", "")) == want:
            return r, URL
    gid = getattr(game, "game_id", None)
    if gid:
        for r in recs:
            if getattr(r, "itch_game_id", 0) == gid:
                return r, GAME_ID
    title = normalise_title(getattr(game, "title", ""))
    if not title:
        return None, ""
    author = author_of(getattr(game, "url", ""))
    for r in recs:
        if normalise_title(getattr(r, "title", "")) != title:
            continue
        r_url = getattr(r, "itch_url", "") or ""
        if r_url:
            # the record belongs to another page: only the same author's page counts (a re-upload)
            if author and author_of(r_url) == author:
                return r, TITLE
            continue
        r_author = getattr(r, "itch_author", "") or ""
        if r_author and author and r_author.lower() != author:
            continue
        return r, TITLE
    return None, ""


def link_to_itch(library, rec, game) -> None:
    """Remember the itch.io page for a game added by hand, so updates and covers find it."""
    rec.itch_url = getattr(game, "url", "") or rec.itch_url
    gid = getattr(game, "game_id", None)
    if gid and hasattr(rec, "itch_game_id"):
        rec.itch_game_id = int(gid)
    note = f"Linked to itch.io: {rec.itch_url}"
    if note not in (rec.notes or ""):
        rec.notes = (rec.notes + "\n" if rec.notes else "") + note
    library.save()
