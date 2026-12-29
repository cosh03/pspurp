"""Whose progress a save backup is: every PSP (memory stick) keeps its own.

The library holds one save history per game, for every PSP. A backup taken off a card carries that card's id in its
folder name (``20261229-101500-card-<id>``), and only that name makes it this PSP's own:

1. A PSP that has saves of a game, or has played it, keeps its own: any saves that aren't its own by name are offered
   (unticked, "asked"), never sent by themselves.
   Nor are older saves of its own that the PC has with a later date: he restored others by hand, or the PSP's clock fell
   back. The dates don't tell which progress is the right one, so nothing goes over what the PSP holds unasked.
2. Its saves are copied into the library unless that exact set is there already, whoever wrote it.
   What a restore put on it is copied too (``-restored``, saves.note_restored): it is this PSP's newest from then on,
   and backups from before it are not offered over it again.
   A copy to the PSP that broke off half way is finished (save_pushes): the mix it left is nobody's progress. When it is
   backed up all the same (he removes the game), it is ``-partial`` and never a PSP's newest.
3. A game that is new on a PSP gets the library's saves: this PSP's own if it ever had some, else the latest written.

A backup without the tag could be anyone's, however many PSPs the library knows: from before the tag, put together by
hand, or "-imported" (the saves a game came with: older builds named those of a game taken off a memory stick so too)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import unread
from .errors import PSPURPError

OTHER_CARD = "Another memory stick is connected than the one this was chosen for. Nothing was changed: look at its list."
TAG = "-card-"
_TAG = re.compile(re.escape(TAG) + r"([0-9A-Za-z_-]{1,16})(?:\.\d+)?\Z")
IMPORTED = "-imported"             # the saves a game came with (a PC copy; older builds: off a PSP too)


def tag_for(card_root) -> str:
    """What a backup taken off this card gets at the end of its name ("" for a card without an id)."""
    cid = card_of(card_root)
    return TAG + cid if cid else ""


def origin_of(backup_id: str) -> str:
    """The id of the card a backup came from, "" when its name doesn't say."""
    m = _TAG.search(backup_id)
    return m.group(1).lower() if m else ""


def tag_of(backup_id: str) -> str:
    """The tag of a backup's name, for a name derived from it (with the mark of what a restore replaced)."""
    from .saves import PARTIAL, REPLACED, RESTORED
    m = _TAG.search(backup_id)
    return next((t for t in (REPLACED, RESTORED, PARTIAL) if t in backup_id), "") + (TAG + m.group(1) if m else "")


def free_name(name: str, whose: str, taken: Callable[[str], bool]) -> str:
    """``name`` + the tag ``whose``, with a number at the end when it is taken: the later of two backups of one second
    has the higher name (saves.list_backups sorts by it)."""
    new, n = name + whose, 2
    while taken(new):
        new = f"{name}{whose}{'.' if whose else '-'}{n}"
        n += 1
    return new


def card_of(card_root) -> str:
    """The id of the card (or of the card a shadow stands for), "" without one."""
    from .shadow import is_mirror
    from .wifi_link import card_id_at, valid_card_id
    if card_root is None:
        return ""
    cid = card_id_at(Path(card_root))
    if not cid and is_mirror(card_root):
        name = Path(card_root).parent.name
        cid = name if name != "default" and valid_card_id(name) else ""
    return cid



def same_card(card_root, card_id: str) -> None:
    """Raises when another memory stick is mounted there by now than the one something was listed or asked about."""
    if card_of(card_root).lower() != card_id.lower():
        raise PSPURPError(OTHER_CARD)


def played_on(card_root) -> Optional[set[str]]:
    """Card ids (lower case) of the games the launcher on this card has started (its state.txt, "played=<id> <time>").
    None: the file is there but can't be read, so any game may have been."""
    from . import pspurp, there
    from .shadow import placeholder_info
    p = pspurp.card_dir(card_root) / pspurp.LAUNCHER_STATE
    if unread.why_held(card_root, (), [p]):
        return None
    try:
        data = there.read_bytes(p)
        if data is None:
            return set()
        if placeholder_info(p) is not None:
            return None
    except OSError:
        return None
    out = set()
    for line in data.decode("utf-8", "replace").splitlines():
        key, _, val = line.partition("=")
        if key.strip() == "played" and val.split():
            out.add(val.split()[0].lower())
    return out


@dataclass
class Card:
    """What the choice needs to know about the PSP the sync is with."""
    id: str = ""
    played: Optional[set] = None         # played_on()

    @classmethod
    def of(cls, card_root) -> "Card":
        return cls(card_of(card_root).lower(), played_on(card_root))

    def has_played(self, game_id: str) -> bool:
        from . import pspurp
        return self.played is None or pspurp.card_id(game_id).lower() in self.played


@dataclass
class Heads:
    """``own``: the newest backup this very card wrote. ``other``: the newest of each other PSP and the newest whose
    PSP isn't known, newest first."""
    own: Optional[object]
    other: list


def heads(backups: Iterable, card: Card) -> Heads:
    """``backups``: saves.list_backups (newest first)."""
    first: dict[str, object] = {}
    for b in backups:
        if not b.replaced and not b.partial and b.files:
            first.setdefault(origin_of(b.id), b)
    own = first.pop(card.id, None) if card.id else None
    return Heads(own, list(first.values()))
