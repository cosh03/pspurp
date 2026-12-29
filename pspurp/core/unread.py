"""Files that are on the card but couldn't be read (an I/O error, a busy card): never "not there".

A shadow card notes them (:attr:`shadow.ShadowCard.unread`). While a sync is planned or run on it
(``ShadowCard.capture``) the shadow is in :data:`CARDS`, and the sync code asks here before it decides anything about a
game: one with an unread file is left exactly as it is on the PSP, and named."""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional

from . import there

CARDS: dict = {}            # str(card_root) -> ShadowCard, while planning / syncing on it


def _card(card_root):
    return CARDS.get(str(card_root))


def why_held(card_root, folders: Iterable[Optional[Path]] = (), saves: Iterable[Path] = ()) -> str:
    """Why a game with these card ``folders`` and ``saves`` must be left alone ("" = it can sync): a file in one of
    the folders, or one of the saves, couldn't be read (or wasn't read yet)."""
    sh = _card(card_root)
    return "" if sh is None else why(sh, folders, saves)


def why(sh, folders: Iterable[Optional[Path]] = (), saves: Iterable[Path] = ()) -> str:
    """:func:`why_held` for the shadow card ``sh``."""
    bad = sh.unread
    pre = tuple(sh.rel_of(Path(d)).lower() + "/" for d in folders if d is not None) if bad else ()
    hit = next((r for r in sorted(bad) if r.lower().startswith(pre)), None) if pre else None
    if hit is None:
        for p in saves:
            try:
                rel = sh.rel_of(Path(p))
            except ValueError:
                continue
            e = sh.entries.get(rel)
            if rel in bad or (e is not None and not e[3]):
                hit = rel
                break
    if hit is None:
        return ""
    name = hit.rsplit("/", 1)[-1]
    return (f"“{name}” couldn't be read from the memory stick ({bad.get(hit) or 'not read yet'}), so the game is left "
            "as it is on the PSP.")


def unread_manifests(card_root, seen: Iterable[str] = ()) -> set[str]:
    """Folder names (lower case) in PSPURP's games/ whose pspurp.json is on the card but couldn't be read. ``seen``:
    those that were. On a mounted stick a games/ folder that can't be read raises (OSError)."""
    from . import pspurp
    out = set()
    sh = _card(card_root)
    if sh is None:
        gd = pspurp.games_dir(card_root)
        for n in there.listdir(gd):
            if n.lower() not in seen:
                try:
                    there.read_bytes(gd / n / "pspurp.json")
                except OSError:
                    out.add(n.lower())
        return out
    for rel in sh.unread:
        inner = pspurp.split_install(rel)
        if inner and len(inner) == 3 and inner[0].lower() == pspurp.GAMES_DIR.lower() and \
                inner[2].lower() == "pspurp.json" and not sh.entries[rel][3]:
            out.add(inner[1].lower())
    return out
