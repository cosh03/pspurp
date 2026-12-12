"""PSPURP's own files on the memory stick (no Qt): the PC link, the launcher's boot files and the HOME menu plugin.

Losing one of them mid-sync is worse than losing a game: without ``PSP/GAME/PSPURPLINK/pspurp_link.prx`` the PSP
can't reach the PC any more (the Slim's 02:33 WiFi sync on 2026-12-12 freed the old link first, the battery died
before the new one arrived, and only XMB USB mode got it back). So a sync never frees them first; it writes them
last, after every game file, in boot order (link, launcher, menu plugin, then the plugin lists that point at it),
each through a temporary name that the PSP reads back and CRC-checks before the rename (the old file stays until
then).
"""
from __future__ import annotations

from .cardfs import card_rel

LINK_DIR = "psp/game/pspurplink"
MENU_PRX = "seplugins/pspurp_menu.prx"
MENU_LISTS = ("seplugins/game.txt", "seplugins/vsh.txt", "seplugins/plugins.txt")
LAUNCHER_EXT = (".pbp", ".prx")
PENDING_DIR = "psp/pspurp/pending"   # the running launcher's own files wait here (pspurp.PENDING_REL)

RANK_LINK, RANK_LAUNCHER, RANK_MENU, RANK_MENU_LIST = 1, 2, 3, 4


def rank(path: str) -> int:
    """0 = not one of ours; else the write order among our own files (lower first). ``path``: card-relative or
    ms0:/, any case."""
    low = card_rel(path).lower()
    if low.startswith(LINK_DIR + "/"):
        return RANK_LINK
    if low == MENU_PRX:
        return RANK_MENU
    if low in MENU_LISTS:
        return RANK_MENU_LIST
    from .pspurp import split_install
    rest = split_install(low)
    if rest is not None and len(rest) == 1 and rest[0].endswith(LAUNCHER_EXT):
        return RANK_LAUNCHER       # PSP/GAME[/CAT_x]/PSPURP/EBOOT.PBP, its kernel PRX
    d, _, name = low.rpartition("/")
    if d == PENDING_DIR and name.endswith(LAUNCHER_EXT):
        return RANK_LAUNCHER       # the same, while the launcher runs (it moves them into place itself)
    return 0


def is_self(path: str) -> bool:
    return rank(path) > 0
