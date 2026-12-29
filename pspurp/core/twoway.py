"""Two-way sync between the library (PC) and a memory stick (PSP).

``plan_two_way`` proposes, per game, what to do with its **game data** and its **save data** in each
direction; the UI shows it with checkboxes and hands the user's choice back as a :class:`Selection`
to ``run_two_way``.

Save clash rule (owner decision): when both sides have saves and they differ, the side whose newest
``Save*.lsd`` was written last is proposed. Saves are compared as a set, not per slot: the engine
writes one slot per save, so the most recently touched slot tells which side was played last, and a
per-slot merge would leave the player with a mix of two play-throughs. Before any save on the PSP is
replaced it is backed up into the library first, so nothing is ever lost; saves are never deleted.

Several PSPs share the library: each keeps its own saves (core/save_origin.py). Saves another PSP wrote are only
offered (``SyncItem.save_ask``: unticked) to one that has its own or has played the game. So are the PC's later-dated
saves of this very PSP when it holds older ones the PC knows; ones the PC doesn't know come to the PC first.
"""
from __future__ import annotations
from .dates import mon

import os
import stat as stat_mod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional

from . import card as cardmod
from . import card_names, card_times, fat_space, importer, paths, plancache, save_origin, save_pushes, saves as savesmod
from . import sync, sync_report, systems
from . import pspurp as pspurp_mod
from .errors import Cancelled, PSPURPError
from .report import plural
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import Library
from .settings import Layout
from .sync import ActionKind, CardGame, SyncState

SAVE_TIME_TOLERANCE_S = 2.0   # FAT stores modification times in 2-second steps


class Direction(str, Enum):
    TO_PSP = "PC → PSP"
    TO_PC = "PSP → PC"


@dataclass
class SaveSide:
    """The saves one side has for a game."""
    files: list[Path]
    newest: Optional[datetime]           # when the most recently written save was written
    fingerprint: frozenset = frozenset()  # {(name lower, size, sha256)}

    @property
    def count(self) -> int:
        return len(self.files)


def _side(files: list[Path], stick: bool = False, times: card_times.CardTimes = card_times.AS_IS) -> Optional[SaveSide]:
    stats = [(f, plancache.stat(f)) for f in files]
    stats = [(f, st) for f, st in stats if st is not None and stat_mod.S_ISREG(st.st_mode)]
    if not stats:
        return None
    files = [f for f, _ in stats]
    fp = set()
    newest = None
    for f, st in stats:
        # hashed once per size + time (a save on the card is read again only when it changed)
        fp.add((card_names.save_key(f.name, stick), st.st_size, sync._cached_sha(f)))
        t = datetime.fromtimestamp(times.utc(st.st_mtime))
        newest = t if newest is None or t > newest else newest
    return SaveSide(sorted(files), newest, frozenset(fp))


def card_side(cg: CardGame, times: card_times.CardTimes = card_times.AS_IS) -> Optional[SaveSide]:
    """A game's saves on the card, under the names PSP programs know (also off a mounted stick; ``newest`` is right
    there only with its ``times``: card_times.of_card)."""
    return _side(cg.saves(), card_names.is_stick(cg.path), times)


def _backup_side(b) -> Optional[SaveSide]:
    return _side([b.path / n for n in b.files])


def _latest(backups: list) -> tuple[Optional[SaveSide], str]:
    """The backup whose saves were written last (+ its id); the first of them when the dates don't tell."""
    best: tuple[Optional[SaveSide], str] = (None, "")
    for b in backups:
        s = _backup_side(b)
        if s is not None and (best[0] is None or _newer(s.newest, best[0].newest)):
            best = s, b.id
    return best


def _kept_of(backups: list, psp: SaveSide) -> tuple[Optional[SaveSide], str]:
    """The backup that holds exactly the saves ``psp``, if there is one."""
    names = {(name, size) for name, size, _sha in psp.fingerprint}
    for b in backups:
        try:
            if {(Path(n).name.lower(), (b.path / n).stat().st_size) for n in b.files} != names:
                continue
        except OSError:
            continue
        s = _backup_side(b)
        if s is not None and s.fingerprint == psp.fingerprint:
            return s, b.id
    return None, ""



@dataclass
class SaveChoice:
    """What to do with a game's saves: the library's side, the direction, and whether that waits for his tick."""
    pc: Optional[SaveSide] = None
    backup_id: str = ""
    action: Optional[Direction] = None
    clash: bool = False
    ask: bool = False
    own: bool = False              # (ask) this PSP's own from before
    missing: int = 0               # a copy to the PSP broke off: this many files of it still have to go


def choose_saves(lib: Library, game_id: str, psp: Optional[SaveSide], card: "save_origin.Card") -> SaveChoice:
    """The rule of core/save_origin.py for one game on this card (``psp``: its saves there)."""
    backups = savesmod.list_backups(lib, game_id)
    rec = save_pushes.current(lib, card.id, game_id, backups)
    if rec is not None:
        sent = next(b for b in backups if b.id == rec["backup"])
        now = psp.fingerprint if psp is not None else frozenset()
        st = save_pushes.state(rec, now)
        if st == save_pushes.UNFINISHED and not rec.get("picked") and not save_pushes.arrived(rec, now):
            pass                                   # the sync's own choice, and nothing of it there: choose afresh
        elif st == save_pushes.UNFINISHED:         # (he can still take the PSP's: only while nothing has arrived)
            return SaveChoice(_backup_side(sent), sent.id, Direction.TO_PSP, missing=save_pushes.missing(rec, now),
                              clash=psp is not None and not save_pushes.arrived(rec, now))
        elif st == save_pushes.DONE and rec.get("picked"):
            return SaveChoice(_backup_side(sent), sent.id)
    h = save_origin.heads(backups, card)
    pc, bid = (_backup_side(h.own), h.own.id) if h.own is not None else (None, "")
    if psp is None:
        ask = False
        if pc is None:
            pc, bid = _latest(h.other)
            ask = card.has_played(game_id)
        return SaveChoice(pc, bid, Direction.TO_PSP, ask=ask) if pc is not None else SaveChoice()
    if pc is None or pc.fingerprint != psp.fingerprint:
        # what the PSP holds is this PSP's progress, whatever its dates say (a clock that fell back, a restore)
        kept = _kept_of([b for b in backups if b is not h.own], psp)
        if kept[0] is None:
            return SaveChoice(pc, bid, Direction.TO_PC, clash=pc is not None)
        if pc is not None and _newer(pc.newest, psp.newest):
            return SaveChoice(pc, bid, Direction.TO_PSP, clash=True, ask=True, own=True)
        pc, bid = kept
    elif h.own.restored:                 # he chose these over the backups there were: only later ones are news
        h.other = [b for b in h.other if b.created > h.own.created]
    other, oid = _latest(h.other)
    if other is not None and other.fingerprint != psp.fingerprint and _newer(other.newest, psp.newest):
        return SaveChoice(other, oid, Direction.TO_PSP, clash=True, ask=True)
    return SaveChoice(pc, bid)


def _newer(a: Optional[datetime], b: Optional[datetime]) -> bool:
    """True when a was written clearly later than b."""
    if a is None or b is None:
        return a is not None
    return (a - b).total_seconds() > SAVE_TIME_TOLERANCE_S


@dataclass
class SyncItem:
    key: str                              # library id, or the card folder for PSP-only games
    title: str
    game_id: str = ""                     # "" for a game that isn't in the library yet
    card_game: Optional[CardGame] = None
    state: Optional[SyncState] = None
    icon_path: Optional[Path] = None      # library ICON0
    icon_png: bytes = b""                 # ICON0 from the EBOOT on the card (PSP-only games)
    # game data
    game_action: Optional[Direction] = None   # TO_PSP = copy/update, TO_PC = add to the library, None = up to date
    game_label: str = ""
    game_bytes: int = 0                   # bytes written (TO_PSP) or read (TO_PC)
    game_net_bytes: int = 0               # TO_PSP: how much more the card holds afterwards (may be negative)
    game_headroom: int = 0                # TO_PSP: extra room while one file is copied next to its old version
    game_files: int = 0                   # TO_PSP: files written
    game_files_total: int = 0             # TO_PSP: files the game has on the card when done
    whole_game: bool = False              # TO_PSP: the whole game is written (new copy or layout move)
    game_repair: int = 0                  # TO_PSP: damaged files on the card that are copied again
    hand_copied: bool = False
    # save data
    psp_saves: Optional[SaveSide] = None
    pc_saves: Optional[SaveSide] = None
    pc_backup_id: str = ""
    save_action: Optional[Direction] = None   # proposed direction, None = nothing to do
    save_clash: bool = False                  # both sides have saves and they differ: the user may flip
    save_ask: bool = False                    # saves for a PSP that has its own (save_origin): only when he ticks it
    save_own: bool = False                    # (save_ask) they are this PSP's own from before, not another's
    save_missing: int = 0                     # > 0: the last copy to the PSP broke off, so many files still have to go
    saves_with_game: bool = False             # PSP-only game: its saves come along when it is added
    subtitle: str = ""                        # second line under the title: "RPG Maker 2003 · 112 MB"
    # "Keep on PC only" (GameRecord.psp_sync False): unticked by default, listed last
    pc_only: bool = False
    remove_bytes: int = 0                     # > 0: on the card and removable ("Remove from PSP to free X")
    runtime_need: str = ""                    # TO_PSP: the shared part it needs ("player:<name>" / "retro", RuntimePart)
    refused: str = ""                         # TO_PSP: why the PSP's player won't take this build: listed, never copied

    @property
    def has_saves(self) -> bool:
        return self.psp_saves is not None or self.pc_saves is not None

    def proposed_save_dir(self) -> Optional[Direction]:
        """The save direction ticked by default."""
        return None if self.save_action == Direction.TO_PSP and (self.pc_only or self.save_ask) else self.save_action

    def can_push(self) -> bool:
        return self.pc_saves is not None and self.save_action is not None

    def can_pull(self) -> bool:
        return self.psp_saves is not None and self.save_action is not None and self.game_id != ""

    def can_flip(self) -> bool:
        return self.save_clash

    @property
    def space_needed(self) -> int:
        """Free space this game's PC → PSP step needs on its own."""
        return max(0, self.game_net_bytes) + self.game_headroom

    def game_detail(self) -> str:
        """Plain words for what will actually be written, e.g. “Update 2 files · 8.6 MB”."""
        from .report import human_size
        if self.game_action == Direction.TO_PC:
            return f"Copy to this PC · {human_size(self.game_bytes)}"
        if self.game_action != Direction.TO_PSP:
            return ""
        if self.whole_game:
            return f"Copy whole game · {human_size(self.game_bytes)}"
        n = self.game_files
        r = self.game_repair
        if r and r == n:
            return f"Repair {r} damaged file{'s' if r != 1 else ''} · {human_size(self.game_bytes)}"
        ours = self.card_game is not None and self.card_game.managed
        what = (f"Update {n} file{'s' if n != 1 else ''} · {human_size(self.game_bytes)}" if n else
                "Update its title, cover or controls" if ours else "Mark as PSPURP's")
        if r:
            what += f", {r} of them damaged on the card"
        if self.game_net_bytes < 0:
            what += f" (frees {human_size(-self.game_net_bytes)})"
        return what

    @property
    def can_remove(self) -> bool:
        """A "Keep on PC only" game that is on the card (an PSPURP copy): it can be removed to free space."""
        return self.pc_only and self.remove_bytes > 0

    def save_note(self, direction: Optional[Direction] = None) -> str:
        """Plain words for the save cell, for the given (or proposed) direction."""
        d = direction or self.save_action
        if self.saves_with_game:
            n = self.psp_saves.count if self.psp_saves else 0
            return f"{plural(n, 'save file')} {'comes' if n == 1 else 'come'} along with the game" if n else ""
        if d is None:
            if self.psp_saves is not None and self.pc_saves is not None:
                return "Saves are the same on both sides"
            return ""
        psp, pc = self.psp_saves, self.pc_saves
        if self.save_missing and d == Direction.TO_PSP:
            return (f"The last copy to the PSP broke off: {plural(self.save_missing, 'save file')} of the PC's "
                    f"({_when(pc.newest)}) still {'has' if self.save_missing == 1 else 'have'} to go")
        if self.save_ask and d == Direction.TO_PSP and self.save_own:
            return (f"This PSP had saves with a later date: {_when(pc.newest)} · on it now {_when(psp.newest)}. Tick to "
                    "put those back (the ones on it are backed up first)")
        if self.save_ask and d == Direction.TO_PSP:
            whose = "from another PSP" if save_origin.origin_of(self.pc_backup_id) else "maybe from another PSP"
            if psp is None:
                return (f"This PSP has played it and has no saves. Tick to put {plural(pc.count, 'save file')}, {whose} "
                        f"({_when(pc.newest)}), on it")
            sep = " " if whose.startswith("from") else ", "
            return (f"Newer saves{sep}{whose}: {_when(pc.newest)} · this PSP {_when(psp.newest)}. Tick to use them here "
                    "(this PSP's saves are backed up first)")
        if psp is not None and pc is not None and not _newer(psp.newest, pc.newest) \
                and not _newer(pc.newest, psp.newest):
            what = _set_difference(psp, pc)     # same newest time: say which files differ, not who is newer
            if what:
                return what + (" (PSP saves are backed up first)" if d == Direction.TO_PSP else "")
        if d == Direction.TO_PC:
            if pc is None:
                return f"Back up {plural(psp.count, 'save file')} from the PSP ({_when(psp.newest)})"
            if _newer(pc.newest, psp.newest):      # (its clock fell back)
                return (f"The PSP has other saves, with an earlier date: PSP {_when(psp.newest)} · PC {_when(pc.newest)} "
                        "(the PC keeps both)")
            return f"PSP saves are newer: PSP {_when(psp.newest)} · PC {_when(pc.newest)}"
        if psp is None:
            return f"Put {plural(pc.count, 'save file')} from the PC backup ({_when(pc.newest)}) on the PSP"
        return f"PC saves are newer: PC {_when(pc.newest)} · PSP {_when(psp.newest)} (PSP saves are backed up first)"


def _set_difference(psp: SaveSide, pc: SaveSide) -> str:
    """Plain words for how two save sets differ by file, e.g. “2 old save files removed on the PSP”."""
    def files(n: int) -> str:
        return f"{n} save file{'s' if n != 1 else ''}"
    a = {name: (size, h) for name, size, h in psp.fingerprint}
    b = {name: (size, h) for name, size, h in pc.fingerprint}
    removed = len(b.keys() - a.keys())
    only_psp = len(a.keys() - b.keys())
    changed = sum(1 for k in a.keys() & b.keys() if a[k] != b[k])
    parts = []
    if removed:
        parts.append(f"{removed} old save file{'s' if removed != 1 else ''} removed on the PSP")
    if only_psp:
        parts.append(f"{files(only_psp)} only on the PSP")
    if changed:
        parts.append(f"{files(changed)} differ{'s' if changed == 1 else ''}")
    return ", ".join(parts)


def _subtitle(system_label: str, size: int) -> str:
    from .report import human_size
    return " · ".join(p for p in (system_label, human_size(size) if size else "") if p)


def _rec_system_label(rec) -> str:
    """“RPG Maker 2003” when the record knows the variant, else the system's chip label."""
    if rec.system == "rpgmaker" and str(rec.kind).startswith("RPG Maker"):
        return rec.kind
    try:
        return rec.sys.label
    except Exception:  # noqa: BLE001 - unknown system id: no label rather than no sync
        return ""


def _when(t: Optional[datetime]) -> str:
    if not t:
        return "unknown date"
    return f"{t.day:02d} {mon(t)} {t.year}, {t:%H:%M}"


@dataclass
class RuntimePart:
    """One piece of the "Players & launcher" item: the launcher, a player, RetroArch, pspurp-link, the HOME menu."""
    label: str
    bytes: int = 0              # free space it needs (net growth + room for its biggest replaced file)
    write_bytes: int = 0        # bytes it copies
    files: int = 0              # files it writes
    need: str = ""              # "" = goes with any sync; "player:<name>" / "retro" = only with a ticked game needing it


@dataclass
class TwoWayPlan:
    card_root: Path
    layout: Layout
    items: list[SyncItem] = field(default_factory=list)
    remove: list[CardGame] = field(default_factory=list)   # PSPURP copies the user asked to remove
    free_bytes: int = 0
    total_bytes: int = 0
    runtime_bytes: int = 0         # RetroArch and / or PSPURP launcher install / update, when the games need it
    runtime_label: str = ""        # "" = nothing to do for RetroArch or the PSPURP launcher
    # runtime_bytes / runtime_label cover every game that could go; these say which part each needs, so the item
    # and the space check count only what the ticked games bring (runtime_parts_for / runtime_bytes_for)
    runtime_parts: list = field(default_factory=list)
    engine: Optional[Path] = None
    home_menu: Optional[bool] = None   # Settings › PSPURP menu on HOME (None = leave the plugin lists alone)
    warnings: list = field(default_factory=list)   # games that cannot go to the PSP now, with the reason
    left_out: dict = field(default_factory=dict)   # the same by game id
    card_id: str = ""              # the memory stick it was made for (save_origin.card_of): it runs on no other

    def get(self, key: str) -> SyncItem:
        for it in self.items:
            if it.key == key:
                return it
        raise KeyError(key)

    def section(self, direction: Direction) -> list[SyncItem]:
        """Items that have something to offer in this direction (game data and/or saves)."""
        return [it for it in self.items if it.game_action == direction
                or (it.save_action == direction and not it.saves_with_game)
                or (it.save_clash and not it.saves_with_game)]

    @property
    def is_empty(self) -> bool:
        return (not self.remove and not self.runtime_label
                and not any(it.game_action or it.save_action for it in self.items))


@dataclass
class Selection:
    """What the user ticked: game data per item, and the save direction per item (None = leave saves)."""
    games: dict[str, bool] = field(default_factory=dict)
    saves: dict[str, Optional[Direction]] = field(default_factory=dict)
    remove: dict[str, bool] = field(default_factory=dict)   # "Keep on PC only" games to remove from the PSP

    @classmethod
    def proposed(cls, plan: TwoWayPlan) -> "Selection":
        # "Keep on PC only" games start unticked; their PSP saves may still be backed up, never pushed
        return cls({it.key: it.game_action is not None and not it.pc_only and not it.refused for it in plan.items},
                   {it.key: it.proposed_save_dir() for it in plan.items if not it.saves_with_game})

    def game_on(self, it: SyncItem) -> bool:
        return bool(self.games.get(it.key)) and it.game_action is not None and not it.refused

    def remove_on(self, it: SyncItem) -> bool:
        """Remove this game from the PSP (only a "Keep on PC only" game that isn't being copied there)."""
        return bool(self.remove.get(it.key)) and it.can_remove and not self.game_on(it)

    def save_dir(self, it: SyncItem) -> Optional[Direction]:
        return self.saves.get(it.key)


def runtime_parts_for(plan: TwoWayPlan, sel: Selection) -> list:
    """The launcher / players / RetroArch / link pieces this selection writes: the ones every sync brings plus
    the players (and RetroArch) of the ticked games."""
    want = {it.runtime_need for it in plan.items
            if it.runtime_need and sel.game_on(it) and it.game_action == Direction.TO_PSP}
    return [p for p in plan.runtime_parts if not p.need or p.need in want]


def runtime_bytes_for(plan: TwoWayPlan, sel: Selection) -> int:
    if not plan.runtime_parts:
        return plan.runtime_bytes        # a plan without the breakdown (made by hand): everything
    return sum(p.bytes for p in runtime_parts_for(plan, sel))


def runtime_label_for(plan: TwoWayPlan, sel: Selection) -> str:
    if not plan.runtime_parts:
        return plan.runtime_label
    return " · ".join(p.label for p in runtime_parts_for(plan, sel))


def saves_to_psp_bytes(plan: TwoWayPlan, sel: Selection) -> int:
    """PC saves this selection puts on the memory stick (stats every file: pass it to selected_bytes when
    calling that many times with the same save choices)."""
    cl = fat_space.cluster_size(plan.card_root)
    return sum(fat_space.files_bytes((f.stat().st_size for f in it.pc_saves.files), cl) for it in plan.items
               if it.pc_saves is not None and sel.save_dir(it) == Direction.TO_PSP)


def selected_bytes(plan: TwoWayPlan, sel: Selection, saves: Optional[int] = None) -> int:
    """Free space the memory stick needs for this selection: the net growth of everything going onto it,
    plus room for the largest single copy-then-rename step."""
    to_psp = [it for it in plan.items if sel.game_on(it) and it.game_action == Direction.TO_PSP]
    net = sum(it.game_net_bytes for it in to_psp)
    head = max((it.game_headroom for it in to_psp), default=0)
    rt = runtime_bytes_for(plan, sel)
    net += rt
    net += saves_to_psp_bytes(plan, sel) if saves is None else saves
    return max(0, net) + head if (to_psp or net or rt) else 0


def selected_change(plan: TwoWayPlan, sel: Selection) -> tuple[int, int]:
    """(bytes the selection adds to the memory stick, bytes it frees there) for the space bar. Games that get
    smaller count as freed; everything else going onto the card counts as added."""
    to_psp = [it for it in plan.items if sel.game_on(it) and it.game_action == Direction.TO_PSP]
    added = sum(max(0, it.game_net_bytes) for it in to_psp)
    freed = sum(max(0, -it.game_net_bytes) for it in to_psp)
    added += max(0, runtime_bytes_for(plan, sel))
    added += sum(sum(f.stat().st_size for f in it.pc_saves.files) for it in plan.items
                 if it.pc_saves is not None and sel.save_dir(it) == Direction.TO_PSP)
    freed += sum(it.remove_bytes for it in plan.items if sel.remove_on(it))
    return added, freed


def suggest_unticks(plan: TwoWayPlan, sel: Selection) -> list[SyncItem]:
    """When the selection doesn't fit: the fewest ticked PC → PSP games (biggest first) to untick so it does.
    Empty when unticking games alone can't make it fit."""
    if fits(plan, sel):
        return []
    trial = Selection(dict(sel.games), dict(sel.saves))
    cands = sorted((it for it in plan.items if sel.game_on(it) and it.game_action == Direction.TO_PSP),
                   key=lambda it: it.space_needed, reverse=True)
    out = []
    for it in cands:
        trial.games[it.key] = False
        out.append(it)
        if fits(plan, trial):
            return out
    return []


def fits(plan: TwoWayPlan, sel: Selection) -> bool:
    need = selected_bytes(plan, sel)
    return need == 0 or need + sync.SPACE_MARGIN <= plan.free_bytes


@plancache.in_pass
def plan_two_way(lib: Library, card_root: Path, layout: Layout, remove_ids: list[str] = (),
                 engine: Optional[Path] = None, home_menu: Optional[bool] = None,
                 check_originals: bool = False, prepare: bool = True) -> TwoWayPlan:
    """Everything that differs between the library and the card, in both directions, with a proposal.
    ``check_originals``: first bring the games' file lists up to date with hand edits (core/originals.py; the
    pending worker does that on its own, a plan made right before a sync asks for it)."""
    if check_originals:
        from . import originals
        originals.check(lib)
    engine = Path(engine or paths.engine_eboot())
    card_root = Path(card_root)
    if cardmod.find_psp_dir(card_root) is None:
        raise PSPURPError("This memory stick has no PSP folder. Format it in the PSP first, or pick the right drive.")
    try:
        c = cardmod.card_from_path(card_root)
        free, total = c.free_bytes, c.total_bytes
    except PSPURPError:
        free, total = 0, 0
    plan = TwoWayPlan(card_root, layout, free_bytes=free, total_bytes=total, engine=engine, home_menu=home_menu)
    # PICO-8 games that lost their sprite-sheet icon: their itch cover first, so this sync carries it over
    from .itch import fetch_pending_covers
    fetch_pending_covers(lib)
    # card copies first (AGS libraries packed for the PSP): the status and sizes below then count them
    # (prepare=False: none are made, sync.card_copies_due tells which games would get them: dry runs, --only)
    if prepare:
        sync.prepare_card_copies(lib)
    status = sync.card_status(lib, card_root, layout, engine)
    # a game whose files were removed from this PC can't go to the card: only its saves sync
    from . import swap_journal
    mixed = swap_journal.unfinished(lib.root)    # (left out below with the reason, whatever their list says)
    todo = [gid for gid, gs in status.games.items()
            if (gs.state != SyncState.SYNCED or gid in mixed) and lib.get(gid).files_state != "none"]
    byte_plan = sync.plan_sync(lib, card_root, layout, todo, engine=engine, prepare=prepare,
                               list_refused=True) if todo else None
    per_game = {a.game_id: a for a in byte_plan.actions} if byte_plan else {}
    if byte_plan:
        # not for a "Keep on PC only" game that isn't on the card: nobody wants it there
        plan.left_out = {g: w for g, w in byte_plan.left_out.items()
                         if getattr(lib.get(g), "psp_sync", True) or status.games[g].card_game is not None}
        plan.warnings.extend(f"“{lib.get(g).title}”: {w}" for g, w in plan.left_out.items())
    acts = byte_plan.actions if byte_plan else []
    shared: list = []
    if status.retro_needed or any(a.kind == ActionKind.RUNTIME for a in acts):
        ra = next((a for a in acts if a.kind == ActionKind.RUNTIME), None)
        if ra is None:
            ra = sync._runtime_action(card_root)
        if ra is not None:
            shared.append(ra)
    if layout == Layout.PSPURP:
        ta = next((a for a in acts if a.kind == ActionKind.PSPURP), None)
        if ta is not None and ta.pspurp_plan is not None and not ta.pspurp_plan.needed:
            # planned only because new games could come (they bring their own game-list update when ticked):
            # with nothing to write it isn't a shared item of its own (it kept a 0-byte "Update the game list")
            ta = None
        if ta is None and status.runtime_needed:
            ta = sync._pspurp_action(lib, card_root, set(), engine)
        if ta is not None:
            shared.append(ta)
    if shared:
        plan.runtime_bytes = sum(max(0, a.net_bytes) + a.headroom_bytes for a in shared)
        plan.runtime_label = " · ".join(a.title for a in shared)
        live = set()
        if layout == Layout.PSPURP:
            live = {pspurp_mod.player_of(pspurp_mod.card_need(cg, lib)) for cg in pspurp_mod.live_games(card_root)}
        for a in shared:
            if a.kind == ActionKind.PSPURP and a.pspurp_plan is not None:
                plan.runtime_parts.extend(_launcher_parts(a, live))
            else:      # RetroArch: with any sync only when a RetroArch game on the card needs it
                plan.runtime_parts.append(RuntimePart(
                    a.title, max(0, a.net_bytes) + a.headroom_bytes, a.bytes_to_write, a.files_total,
                    "" if a.kind != ActionKind.RUNTIME or status.retro_needed else "retro"))
    lp = _link_plan(card_root, layout)
    if lp is not None and lp.needed:
        plan.runtime_bytes += lp.bytes_to_write
        plan.runtime_label = " · ".join(x for x in (plan.runtime_label, lp.label) if x)
        plan.runtime_parts.append(RuntimePart(lp.label, lp.bytes_to_write, lp.bytes_to_write,
                                              len(getattr(lp, "files", ()) or ())))
    if home_menu is not None:
        from . import menu_plugin
        try:
            mp = menu_plugin.plan(card_root, home_menu)
        except OSError:
            mp = None
        if mp is not None and mp.needed:
            plan.runtime_bytes += mp.bytes_to_write
            plan.runtime_label = " · ".join(x for x in (plan.runtime_label, mp.label) if x)
            plan.runtime_parts.append(RuntimePart(mp.label, mp.bytes_to_write, mp.bytes_to_write,
                                                  len(getattr(mp, "files", ()) or ()) or 1))
    card = save_origin.Card.of(card_root)
    plan.card_id = card.id
    for rec in lib.games():
        gs = status.games.get(rec.id)
        if gs is None:
            continue
        it = SyncItem(rec.id, rec.title, rec.id, gs.card_game, gs.state, icon_path=lib.icon0_path(rec.id))
        it.hand_copied = gs.card_game is not None and not gs.card_game.managed
        it.subtitle = _subtitle(_rec_system_label(rec), rec.size_bytes)
        it.pc_only = not getattr(rec, "psp_sync", True)
        cg0 = gs.card_game
        if it.pc_only and rec.files_state != "none" and cg0 is not None and cg0.managed and not getattr(cg0, "removed", False):
            it.remove_bytes = _on_card_bytes(cg0.path, [r for r in (cg0.manifest.get("files") or {})
                                                        if not sync.is_save(r)], card_root) or rec.size_bytes or 1
        a = per_game.get(rec.id)
        if gs.state != SyncState.SYNCED and a is not None:
            it.game_action = Direction.TO_PSP
            it.refused = byte_plan.refused.get(rec.id, "")
            it.runtime_need = "retro" if rec.system in systems.RETRO_IDS else \
                f"player:{pspurp_mod.player_of(pspurp_mod.need_key(rec.system, rec.player))}"
            it.game_bytes = a.bytes_to_write
            it.game_net_bytes = a.net_bytes
            it.game_headroom = a.headroom_bytes
            it.game_files = len(a.copy)
            it.game_files_total = a.files_total
            it.whole_game = a.whole_game
            it.game_repair = a.repair
            if a.kind == ActionKind.COPY:
                it.game_label = "Copy to the PSP"
            elif it.hand_copied:
                it.game_label = "Take over the hand copy"
            elif a.old_dir is not None:
                it.game_label = "Move into the new layout"
            elif a.repair and a.repair == len(a.copy):
                it.game_label = f"Repair {a.repair} damaged file{'s' if a.repair != 1 else ''}"
            else:
                it.game_label = "Update on the PSP"
        _propose_saves(lib, it, card)
        plan.items.append(it)
    removing = set(remove_ids)
    for cg in status.only_on_psp:
        if cg.game_id in removing:
            plan.remove.append(cg)
            continue
        title, icon, _pic = sync._eboot_info(cg.path)
        cg.icon0_png, cg.pic1_png = icon, _pic
        cg.title = cg.title or title or cg.path.name
        plan.items.append(_psp_only_item(cg))
    for cg in status.unmanaged:
        plan.items.append(_psp_only_item(cg))
    # the games' last-run logs: the plan doesn't use them, so they are copied while the owner looks at it
    from . import runlog
    runlog.collect_in_background(lib, status, card_root)
    _leave_unread(plan, lib)
    return plan


def _leave_unread(plan: TwoWayPlan, lib: Library, only: Optional[set] = None) -> None:
    """A game with a file on the card that couldn't be read (core/unread.py) is left alone whole: not updated, not
    removed, its saves copied neither way. What can't be read is no older save and no missing one. ``only``: just
    these item keys."""
    from . import unread
    root = plan.card_root

    def why(gid: str, cg: Optional[CardGame]) -> str:
        folders, saves = [], []
        if cg is not None:
            folders.append(cg.path)
            saves = cg.saves()
        if gid and gid in lib:
            rec = lib.get(gid)
            folders += [pspurp_mod.games_dir(root) / pspurp_mod.card_id(gid), cardmod.game_root(root) / rec.folder]
        return unread.why_held(root, folders, saves)
    for it in plan.items:
        w = why(it.game_id, it.card_game) if only is None or it.key in only else ""
        if not w:
            continue
        it.game_action = it.save_action = None
        it.save_clash = it.save_ask = it.whole_game = False
        it.game_bytes = it.game_net_bytes = it.game_headroom = it.game_files = it.game_repair = it.remove_bytes = 0
        it.runtime_need = it.refused = ""
        plan.left_out[it.game_id or it.key] = w
        plan.warnings.append(f"“{it.title}”: {w}")
    plan.remove = [cg for cg in plan.remove if not why(cg.game_id, cg)]


def _psp_only_item(cg: CardGame) -> SyncItem:
    it = SyncItem(f"card:{cg.path}", cg.title, "", cg, SyncState.ONLY_ON_PSP, icon_png=cg.icon0_png)
    it.hand_copied = not cg.managed
    it.game_action = Direction.TO_PC
    it.game_label = "Add to the library"
    if not cg.size_bytes:
        try:
            cg.size_bytes = sum(p.stat().st_size for p in cg.path.rglob("*")
                                if p.is_file() and not cg.sys.is_card_extra(p.relative_to(cg.path).as_posix())
                                and not sync.SAVE_RE.match(p.name))
        except OSError:
            pass
    it.game_bytes = cg.size_bytes
    it.psp_saves = _side(cg.saves())
    it.saves_with_game = it.psp_saves is not None
    try:
        label = cg.sys.label
    except Exception:  # noqa: BLE001
        label = ""
    it.subtitle = _subtitle(label, cg.size_bytes)
    return it


def _propose_saves(lib: Library, it: SyncItem, card: "save_origin.Card") -> None:
    """The save side of a library game's item, from its saves on the card as they are now."""
    cg = it.card_game
    it.psp_saves = _side(cg.saves()) if cg is not None else None
    c = choose_saves(lib, it.game_id, it.psp_saves, card)
    it.pc_saves, it.pc_backup_id = c.pc, c.backup_id
    it.save_action, it.save_clash, it.save_ask, it.save_own = c.action, c.clash, c.ask, c.own
    it.save_missing = c.missing
    if (cg is None or cg.removed) and it.save_action == Direction.TO_PSP and \
            (lib.get(it.game_id).files_state == "none" or it.game_action != Direction.TO_PSP or it.pc_only or it.refused):
        # the game isn't on the card and isn't going there now (a folder of leftover saves at most): its PC
        # saves wait in the library; they go along when the game is copied
        it.save_action, it.save_ask, it.save_missing = None, False, 0


def recheck_saves(plan: TwoWayPlan, sel: Selection, lib: Library, keys: set) -> list[str]:
    """Right before a sync: the card turned out to hold more of these items than the plan knew (their saves were
    asked for by name). Their saves are decided again from what is there, and those that can't be read are left alone.
    Returns plain words for each whose saves no longer go to the PSP."""
    card = save_origin.Card.of(plan.card_root)
    out = []
    for it in plan.items:
        if it.key not in keys or not it.game_id:
            continue
        was = sel.save_dir(it)
        it.card_game = sync.locate_game(lib, it.game_id, plan.card_root) or it.card_game
        _propose_saves(lib, it, card)
        if was is None:
            continue
        sel.saves[it.key] = it.proposed_save_dir()
        if was == Direction.TO_PSP and sel.saves[it.key] != was:
            out.append(f"“{it.title}” has its own saves on this PSP: they were kept")
    _leave_unread(plan, lib, keys)
    return out


def begin_pushes(plan: TwoWayPlan, sel: Selection, lib: Library, placed: set) -> None:
    """The PSP gets the pushed saves next (a shadow card's folder has them by now): a copy that breaks off is finished by
    the next sync (save_pushes). Not for a sync that was stopped before: nothing goes, an earlier record stays as it is.
    ``placed``: TwoWayResult.saves_placed."""
    cid = save_origin.card_of(plan.card_root)
    recs, new = save_pushes.load(lib, cid), {}
    for it in plan.items:
        if sel.save_dir(it) == Direction.TO_PSP and it.can_push():
            cg = sync.locate_game(lib, it.game_id, plan.card_root)
            now = card_side(cg) if cg is not None else None
            if now is None:
                continue
            picked = it.proposed_save_dir() != Direction.TO_PSP
            before = it.psp_saves.fingerprint if it.psp_saves is not None else frozenset()
            old = recs.get(it.game_id) if it.save_missing else None
            if old:                                # (the rest of an earlier one: what it began with still counts)
                picked, before = picked or bool(old.get("picked")), save_pushes.before(old)
            want, target = it.pc_saves.fingerprint, now.fingerprint
            if it.key not in placed:               # they didn't all get into the folder here: what it was to be
                names = {n for n, _s, _h in want}
                target = frozenset(x for x in target if x[0] not in names) | want
            new[it.game_id] = (it.pc_backup_id, before, target, picked)
    save_pushes.begin(lib, cid, new)


@dataclass
class TwoWayResult:
    done: list[str] = field(default_factory=list)          # plain-language steps that finished
    failed: dict[str, str] = field(default_factory=dict)   # title -> plain message
    cancelled: bool = False
    card_lost: str = ""        # the stick stopped taking writes mid-sync (card.CardLost): nothing more was written
    added_ids: list[str] = field(default_factory=list)
    saves_placed: set[str] = field(default_factory=set)    # keys of the items whose PC saves are all in the card folder
    eject_hint: str = sync.SyncResult().eject_hint


def run_two_way(plan: TwoWayPlan, sel: Selection, progress: Optional[ProgressFn] = None,
                cancel: Optional[CancelToken] = None, lib: Optional[Library] = None,
                mark_synced: bool = True) -> TwoWayResult:
    """Run the user's selection. Order: saves PSP→PC, games PSP→PC, games PC→PSP, saves PC→PSP.
    ``mark_synced=False``: the caller records "last synced" itself (sync_core: once the card has the files)."""
    if lib is None:
        raise ValueError("lib is required")
    rep = Reporter(progress)
    res = TwoWayResult()
    pulls = [it for it in plan.items if sel.save_dir(it) == Direction.TO_PC and it.can_pull()]
    adds = [it for it in plan.items if sel.game_on(it) and it.game_action == Direction.TO_PC]
    to_psp = [it for it in plan.items if sel.game_on(it) and it.game_action == Direction.TO_PSP]
    pushes = [it for it in plan.items if sel.save_dir(it) == Direction.TO_PSP and it.can_push()]
    drops = [it for it in plan.items if sel.remove_on(it)]     # "Keep on PC only" games leaving the PSP
    if not fits(plan, sel):
        raise sync.SyncError("There isn't enough free space on the memory stick for this.")
    w_add = sum(max(it.game_bytes, 1) for it in adds)
    w_psp = sum(max(it.game_bytes, 1) for it in to_psp)
    w_pull, w_push = len(pulls) * 65536, len(pushes) * 65536
    total = max(w_add + w_psp + w_pull + w_push + ((len(plan.remove) + len(drops)) * 65536), 1)
    pos = [0.0]
    tally = sync_report.Tally()
    free_before = sync_report.free_mb(plan.card_root)

    def phase(weight: int) -> Reporter:
        r = rep.sub(pos[0] / total, (pos[0] + weight) / total)
        pos[0] += weight
        return r

    try:
        # 0. controls changed on the PSP (per-game controls.cfg newer than the library's, user presets the app
        #    doesn't have) come into the library first, so the sync below doesn't write the old ones back
        try:
            from . import controls
            ci = controls.import_from_card(lib, plan.card_root)
            res.done += [f"Controls of “{t}” taken from the PSP" for t in ci.imported
                         if not t.startswith(controls.USER_PREFIX)]
            res.done += [f"Controls preset “{t}” taken from the PSP" for t in ci.imported
                         if t.startswith(controls.USER_PREFIX)]
        except (OSError, PSPURPError) as e:
            res.failed["Controls"] = _msg(e)
        # 1. saves PSP -> PC (a copy into the library's save backups: always safe)
        for it in pulls:
            check(cancel)
            r = phase(65536)
            r(0.0, f"Backing up the PSP saves of “{it.title}”…")
            try:
                b = savesmod.backup_saves(lib, it.game_id, plan.card_root)
                if b is not None:
                    res.done.append(f"Saves of “{it.title}” backed up from the PSP")
                    tally.saves_backed_up.add(it.key)
            except (OSError, PSPURPError) as e:
                res.failed[it.title] = _msg(e)
        # 2. games PSP -> PC
        for it in adds:
            check(cancel)
            r = phase(max(it.game_bytes, 1))
            try:
                rec = importer.import_from_card(it.card_game, lib, r, cancel)
                res.added_ids.append(rec.id)
                tally.imported.append(rec.title)
                res.done.append(f"“{rec.title}” added to the library")
            except (OSError, PSPURPError) as e:
                res.failed[it.title] = _msg(e)
        # 3. games PC -> PSP (+ removals the user asked for). "Keep on PC only" games removed from the PSP get
        #    their PSP saves backed up into the library first (the removal itself keeps them on the card too).
        drop_ids = []
        for it in drops:
            check(cancel)
            if it.psp_saves is not None and it not in pulls:
                try:
                    savesmod.backup_saves(lib, it.game_id, plan.card_root)
                    res.done.append(f"Saves of “{it.title}” backed up from the PSP")
                    tally.saves_backed_up.add(it.key)
                except (OSError, PSPURPError) as e:
                    res.failed[it.title] = _msg(e)
                    continue        # no backup, no removal
            drop_ids.append(it.game_id)
        # 3a. pspurp-link (PSP/GAME/PSPURPLINK) before the launcher that loads it (same batch: an interrupted sync never
        #     leaves a new launcher without its link)
        check(cancel)
        try:
            lp = _link_plan(plan.card_root, plan.layout)
            if lp is not None and lp.needed:
                from . import link_runtime
                label = lp.label
                link_runtime.install(lp)
                res.done.append(label.replace("Install ", "Installed ").replace("Update ", "Updated "))
                tally.notes.append(res.done[-1])
        except (OSError, PSPURPError) as e:
            res.failed["pspurp-link"] = _msg(e)
        if to_psp or plan.remove or plan.runtime_label or drop_ids:
            check(cancel)
            r = phase(w_psp + (len(plan.remove) + len(drops)) * 65536 + (65536 if plan.runtime_label else 0))
            sp = sync.plan_sync(lib, plan.card_root, plan.layout, [it.game_id for it in to_psp],
                                [cg.game_id for cg in plan.remove] + drop_ids, plan.engine)
            for g, why in sp.left_out.items():       # ticked, but it can't go after all (found out just now)
                res.failed[lib.get(g).title] = why
            if not sp.is_empty:
                sr = sync.run_sync(sp, r, cancel)
                res.failed.update(sr.failed)
                for a in sr.done:
                    res.done.append({ActionKind.COPY: f"“{a.title}” copied to the PSP",
                                     ActionKind.UPDATE: f"“{a.title}” updated on the PSP",
                                     ActionKind.REMOVE: f"“{a.title}” removed from the PSP (saves kept)",
                                     ActionKind.RUNTIME: "RetroArch installed for Game Boy / GBA / NES games",
                                     ActionKind.PSPURP: "PSPURP launcher and game list updated"}[a.kind])
                    if a.kind in (ActionKind.RUNTIME, ActionKind.PSPURP):
                        tally.notes.append(sync_report.action_note(a.title))
                    else:
                        {ActionKind.COPY: tally.added, ActionKind.UPDATE: tally.updated,
                         ActionKind.REMOVE: tally.removed}[a.kind].append(a.title)
                if sr.cancelled:
                    raise Cancelled()
                if sr.card_lost:
                    raise cardmod.CardLost(sr.card_lost)
        # 4. saves PC -> PSP: back up whatever is on the PSP first, then put the PC backup there
        for it in pushes:
            check(cancel)
            r = phase(65536)
            r(0.0, f"Putting the PC saves of “{it.title}” on the PSP…")
            try:
                cg = sync.locate_game(lib, it.game_id, plan.card_root)
                if cg is None:
                    raise PSPURPError(f"“{it.title}” isn't on the memory stick, so its saves weren't copied there.")
                on_psp = _side(cg.saves())
                if on_psp is not None and (it.pc_saves is None or on_psp.fingerprint != it.pc_saves.fingerprint):
                    # (one more copy of a set the library has would become the PSP's newest: if the PC's didn't get
                    # there after all, nothing would offer them again)
                    # (the mix a broken-off copy left is no progress to keep, when every file of it is here)
                    kept = savesmod.list_backups(lib, it.game_id)
                    have = {f for b in kept if (s := _backup_side(b)) is not None for f in s.fingerprint} \
                        if it.save_missing else set()
                    if not on_psp.fingerprint <= have and _kept_of(kept, on_psp)[0] is None:
                        savesmod.backup_saves(lib, it.game_id, plan.card_root)
                    res.done.append(f"Saves of “{it.title}” on the PSP backed up before replacing them")
                    tally.saves_backed_up.add(it.key)
                savesmod.restore_backup(lib, it.game_id, it.pc_backup_id, plan.card_root, overwrite=True, note=False)
                res.done.append(f"PC saves of “{it.title}” put on the PSP")
                tally.saves_pushed.add(it.key)
                res.saves_placed.add(it.key)
            except (OSError, PSPURPError) as e:
                res.failed[it.title] = _msg(e)
        # 5. controls: per-game controls.cfg / RetroArch remaps and presets.cfg follow the library
        check(cancel)
        try:
            from . import controls
            controls.write_to_card(lib, plan.card_root)
        except (OSError, PSPURPError) as e:
            res.failed.setdefault("Controls", _msg(e))
        # 6. the PSPURP menu plugin (SEPLUGINS) follows the setting
        if plan.home_menu is not None:
            check(cancel)
            from . import menu_plugin
            try:
                mp = menu_plugin.apply(plan.card_root, plan.home_menu)
                if mp.needed:
                    res.done.append("PSPURP menu on HOME installed" if plan.home_menu
                                    else "PSPURP menu on HOME removed")
                    tally.notes.append(res.done[-1])
            except OSError:
                res.failed[menu_plugin.LABEL_ON] = ("The PSPURP menu plugin couldn't be written to the memory "
                                                   "stick. Is it still connected and not write-protected?")
    except Cancelled:
        res.cancelled = True
    except cardmod.CardLost as e:
        # the stick went read-only / offline: stop at once, the report says which games go again next time
        res.card_lost = str(e)
        res.failed.setdefault("Memory stick", str(e))
        rep(1.0, "The memory stick stopped taking writes.")
        return res
    # last step before the flush: PSP/PSPURP/last_sync.json for the launcher's "last sync" panel (not when the
    # sync was cancelled before anything happened; never fails the sync)
    if not (res.cancelled and not res.done and not res.failed):
        sync_report.write_safely(plan.card_root, tally, res.failed, free_before)
    # Linux keeps written data in memory and writes it to the (slow) memory stick later; wait for that here so
    # "finished" means it is really on the card and Eject is quick afterwards (it took 20+ s after a big sync).
    rep(-1, "Finishing writing to the memory stick…")
    cardmod._sync_card(plan.card_root, 'end of sync')
    if mark_synced and not (res.cancelled and not res.done and not res.failed):
        try:   # "last synced" for the PSP page while the card is away (the card read after this fills in the rest)
            from . import psp_snapshot
            psp_snapshot.mark_synced(lib)
        except OSError:
            pass
    rep(1.0, "Sync finished." if not res.cancelled else "Sync cancelled.")
    return res


def _on_card_bytes(folder: Path, rels, card_root: Path) -> int:
    """Space these files of ``folder`` take on the stick (whole clusters; files that aren't there count nothing:
    a game a full stick left half-written lists files it lacks)."""
    cl = fat_space.cluster_size(card_root)
    pre = os.path.join(folder, "")
    return sum(fat_space.round_up(z, cl) for z in (plancache.file_size(pre + r) for r in rels) if z is not None)


def _launcher_parts(a, live_players: set) -> list:
    """The launcher action split up: the launcher itself, an update part per player games already on the stick
    use (every sync brings those; #94: ``sync -n`` names which player updates, not just "the launcher") and, per
    player only new games use, a part that comes only when such a game is ticked."""
    tp = a.pspurp_plan
    per: dict[str, list] = {}
    for rel, sf in tp.files.items():
        bits = rel.split("/")
        p = bits[1] if len(bits) >= 3 and bits[0] == pspurp_mod.PLAYERS_DIR else ""
        per.setdefault(p, []).append(sf)
    own = per.pop("", [])
    live = {p: per.pop(p) for p in sorted(per) if p in live_players}
    out = []
    w_own = sum(sf.size for sf in own)
    w_live = {p: sum(sf.size for sf in files) for p, files in live.items()}
    # space counts whole FAT clusters per file (the bytes shown stay the plain sizes)
    cl = fat_space.cluster_size(tp.card_root)
    c_own = fat_space.files_bytes((sf.size for sf in own), cl)
    c_live = {p: fat_space.files_bytes((sf.size for sf in files), cl) for p, files in live.items()}
    # the space these parts need together, as before the split: net growth + room for the biggest replaced file;
    # shared out among the players' updates up to their size, the first part (the launcher, if any) carries the rest.
    # The parts must add up to it: counted whole, an update of every player asked for all their megabytes again
    total = max(0, c_own + sum(c_live.values()) - tp.bytes_freed) + fat_space.round_up(tp.headroom_bytes, cl)
    share, left = {}, total
    for p in live:
        share[p] = min(c_live[p], left)
        left -= share[p]
    if own or tp.remove or tp.index_stale or not (per or live):
        title = a.title if own or not live else (
            "Update the PSPURP game list" if tp.index_stale and not tp.remove else "Update the PSPURP launcher")
        out.append(RuntimePart(title, left, w_own, len(own)))
        left = 0
    for p, files in live.items():
        have = (pspurp_mod.card_dir(Path(tp.card_root)) / pspurp_mod.PLAYERS_DIR / p).is_dir()
        out.append(RuntimePart(f"{'Update' if have else 'Install'} the {pspurp_mod.player_label(p)}", share[p] + left,
                               w_live[p], len(files)))
        left = 0
    for p in sorted(per):
        w = sum(sf.size for sf in per[p])
        out.append(RuntimePart(pspurp_mod.player_label(p), fat_space.files_bytes((sf.size for sf in per[p]), cl), w,
                               len(per[p]), f"player:{p}"))
    return out


def _link_plan(card_root: Path, layout: Layout):
    """pspurp-link's plan when the stick has (or gets) the PSPURP launcher, else None."""
    from . import link_runtime, pspurp as base
    try:
        if layout != Layout.PSPURP and base.read_base_manifest(card_root) is None:
            return None
        return link_runtime.plan(card_root)
    except OSError:
        return None


def _msg(e: Exception) -> str:
    if isinstance(e, PSPURPError):
        return str(e)
    return "Reading or writing files failed. Is the memory stick still connected and not write-protected?"
