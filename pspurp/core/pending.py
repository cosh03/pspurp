"""Live pending-changes model: what the next sync with the PSP will do, always prepared (no Qt; see
``ui/pending_model.py`` for the Qt wrapper the PSP page uses).

The model keeps a two-way plan (``sync_core.plan`` on the shadow card) up to date in a low-priority worker thread:
library events (``library_changed``), settings, bundled players / launcher / menu versions and the PSP's own changes
(change journal over pspurp-link, or the mounted stick) mark it dirty and it is re-planned. Planning *is* the
staging: it makes the card copies (AGS packs, LÖVE pictures), covers, file lists and hashes, so pressing Sync starts
writing at once. ``sync()`` runs the selection in its own thread through the connection's CardFS.

Thread rule: every public method may be called from the UI thread; ``on_change`` is called from worker threads
(the Qt wrapper turns it into a queued signal).
"""
from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from . import card_times, originals, plancache, save_origin, save_pushes, space_watch, sync_core, twoway, unread
from .cardfs import TRASH_TAG, CardFS, MountedCardFS, card_rel
from .save_origin import OTHER_CARD
from .errors import Cancelled, PSPURPError
from .jobs import CancelToken
from .link_state import Hello, JournalEntry, Running
from .settings import Layout
from .sync_stats import SyncStats
from .twoway import Direction, Selection

VERIFY_EVERY_S = 7 * 24 * 3600
ROOM_LEFT = 64 << 20      # a proposal never fills the stick: saves and the launcher's own files need room
POLL_S = 3.0
CARD_ID_REL = "PSP/PSPURP/card-id.txt"



class ConnState(str, Enum):
    DISCONNECTED = "disconnected"
    LINK = "link"                    # pspurp-link (the default connection)
    USB_STORAGE = "usb-storage"      # the stick mounted on this computer


class Group(str, Enum):
    NEW = "new"
    UPDATES = "updates"
    SAVES_FROM_PSP = "saves-from-psp"
    SAVES_TO_PSP = "saves-to-psp"
    FROM_PSP = "games-from-psp"
    REMOVED = "removed"
    PLAYERS = "players"


GROUP_TITLES = {
    Group.NEW: "New games", Group.UPDATES: "Updates", Group.SAVES_FROM_PSP: "Saves from the PSP",
    Group.SAVES_TO_PSP: "Saves from the PC", Group.FROM_PSP: "Games only on the PSP", Group.REMOVED: "Removed",
    Group.PLAYERS: "Players & launcher",
}
GROUP_ORDER = (Group.NEW, Group.UPDATES, Group.SAVES_FROM_PSP, Group.SAVES_TO_PSP, Group.REMOVED, Group.FROM_PSP,
               Group.PLAYERS)


class Phase(str, Enum):
    IDLE = "idle"
    PLANNING = "planning"        # staging in the background (the last plan stays visible meanwhile)
    VERIFYING = "verifying"      # reading the whole card (first connect, weekly, after USB storage, on demand)
    SYNCING = "syncing"


@dataclass(frozen=True)
class Connection:
    state: ConnState = ConnState.DISCONNECTED
    label: str = ""                       # "PSP (link)" / the stick's name
    last_seen: float = 0.0                # unix time the PSP / stick was last connected (0 = never)
    hello: Optional[Hello] = None         # link only
    card_root: Optional[Path] = None      # USB storage only

    @property
    def connected(self) -> bool:
        return self.state != ConnState.DISCONNECTED

    @property
    def running(self) -> Running:
        return self.hello.running if self.hello is not None else Running()


@dataclass(frozen=True)
class PendingItem:
    key: str                     # stable across re-plans ("game:<id>", "save:<id>", "drop:<id>", "remove:<id>", "players")
    group: Group
    title: str
    detail: str = ""             # "Copy to the PSP", "Update 2 files · 8 MB", "PSP saves are newer…"
    subtitle: str = ""           # "RPG Maker 2003 · 112 MB"
    game_id: str = ""
    bytes: int = 0
    files: int = 0
    selected: bool = False
    can_toggle: bool = True
    asked: bool = False          # saves for a PSP that has its own (SyncItem.save_ask): "tick all" skips it
    blocked: str = ""            # why it can't sync now ("" = it can)
    deferred: bool = False       # selected but blocked by the running game: syncs by itself after it quits
    clash: bool = False          # saves differ on both sides (the newer side is proposed)
    icon_path: Optional[Path] = None
    icon_png: bytes = b""
    ready: bool = True           # its payload is staged (always true for items of a finished plan)
    net_bytes: Optional[int] = None    # how much more the PSP holds afterwards (None = ``bytes``)
    headroom: int = 0            # room needed while it's written (a file written beside its old version)
    rebuild: str = ""            # Ren'Py build an older PSPURP converted: "too-old" (won't start) / "outdated"


@dataclass(frozen=True)
class OnPspGame:
    """A game on the PSP's memory stick ("On your PSP" on the PSP page), from the shadow card."""
    key: str                     # its card folder ("PSP/GAME/PSPURP/games/abc")
    title: str
    system: str = ""             # "RPG Maker 2003", "PICO-8", …
    size_bytes: int = 0
    state: str = "synced"        # synced | update | only-psp | hand-copied
    game_id: str = ""            # library id ("" = not in the library)
    saves: int = 0
    icon_png: bytes = b""
    icon_path: Optional[Path] = None
    removal: bool = False        # its removal waits for Sync
    note: str = ""               # e.g. "Newer build on the PSP"
    rebuild: str = ""            # its Ren'Py build an older PSPURP converted, and the library's copy is no newer:
                                 # "too-old" (won't start on the PSP) / "outdated" (offers Rebuild)
    removal_keep: bool = True    # that queued removal keeps its saves on the PSP ("Also delete saves" unticked)

    @property
    def in_library(self) -> bool:
        return bool(self.game_id)

    @property
    def can_move(self) -> bool:
        return self.state in ("only-psp", "hand-copied")

    def removal_note(self, keep_saves: Optional[bool] = None) -> str:
        """What happens to its saves when it is removed (the confirmation and the pending row say this).
        Saves stay on the PSP unless the owner ticked "Also delete saves" (``keep_saves=False``)."""
        keep = True if keep_saves is None else keep_saves
        if not self.saves:
            return "It has no saves on the PSP."
        files = f"Its {self.saves} save file{'s' if self.saves != 1 else ''}"
        if keep:
            return f"{files} stay on the PSP."
        if not self.in_library:
            return f"{files} are deleted with the game (it isn't in your library, so they can't be backed up)."
        return f"{files} are backed up to this PC first (Saves page), then removed from the PSP with the game."


@dataclass(frozen=True)
class Health:
    """The memory stick check's one-line result for the PSP page."""
    kind: str = ""               # "" (nothing to show) | ok | warn | danger
    text: str = ""
    needs_usb: bool = False      # the deep file-system check / repair needs USB drive mode
    can_repair: bool = False     # USB drive mode: a file-system repair (fsck / chkdsk) can run
    checking: bool = False
    at: float = 0.0
    bad_names: int = 0           # USB drive mode: names in the game folders "Fix names" can rename (card_names)


@dataclass(frozen=True)
class GroupView:
    id: Group
    title: str
    items: tuple = ()

    @property
    def selected_bytes(self) -> int:
        return sum(i.bytes for i in self.items if i.selected and not i.blocked)

    @property
    def selected_count(self) -> int:
        return sum(1 for i in self.items if i.selected and not i.blocked)


@dataclass(frozen=True)
class Totals:
    count: int = 0               # selected, not blocked
    bytes_needed: int = 0        # free space the selection needs on the card
    free_bytes: Optional[int] = None
    fits: bool = True
    up_to_date: bool = False


@dataclass(frozen=True)
class Progress:
    phase: Phase = Phase.IDLE
    fraction: float = 0.0
    message: str = ""
    stats: Optional[SyncStats] = None   # while a sync copies: files x of y, bytes, rate, time left, current file


@dataclass
class SyncOutcome:
    done: list = field(default_factory=list)
    failed: dict = field(default_factory=dict)
    cancelled: bool = False
    deferred: list = field(default_factory=list)     # keys waiting for the running game to quit
    written: int = 0                                  # files written / moved / deleted on the card
    finished_at: float = 0.0
    started_at: float = 0.0
    failed_files: dict = field(default_factory=dict)  # card path -> why it wasn't written (the done summary lists them)
    stats: Optional[SyncStats] = None                 # the copy's last numbers: files / bytes written, rate
    keys: list = field(default_factory=list)          # the pending items this sync ran
    stop_reason: str = ""                             # why a sync stopped by itself (battery), "" = Stop / none


def _go_storage(card_root: Path, usb_root: Optional[Path] = None) -> tuple[bool, str]:
    """(a PSP Go?, "ef0"/"ms0" PSPURP runs from). ``usb_root``: the mounted drive (its USB LUN tells ef0 from ms0
    when the launcher's report doesn't); over the link the report alone decides."""
    from . import menu_plugin, psp_device
    root = usb_root or card_root
    try:
        info = psp_device.psp_info(root)
        if info.model is None or info.model.key != "go":
            return False, ""
        conn = None if usb_root is not None else psp_device.Connection(psp_device.UNKNOWN)
        return True, menu_plugin.device_prefix(root, info.report, conn)
    except OSError:
        return False, ""


def _other_go_drive(root: Path) -> Optional[Path]:
    """The PSP Go's other drive (its XMB USB connection shows internal storage and Memory Stick), or None."""
    from . import card as cardmod, psp_device
    mine = Path(root).resolve()
    others = []
    for c in cardmod.find_cards():
        r = Path(c.root)
        if r.resolve() == mine:
            continue
        try:
            if psp_device.detect_connection(r).kind == psp_device.USB:
                others.append(r)
        except OSError:
            continue
    return others[0] if len(others) == 1 else None


def _stuck_trash_note(sh) -> str:
    """The memory stick line's sentences for removed game folders the PSP wouldn't free (shadow.stuck_trash), or kept
    though it lists nothing in them (stayed_games)."""
    stuck, stayed = sh.stuck_trash(), sh.stayed_games()
    kept = ""
    if stayed:
        who = ", ".join(f"“{t}”" for t in stayed[:3]) + (f" and {len(stayed) - 3} more" if len(stayed) > 3 else "")
        kept = (f"{who}: removed, but {'its folder stays' if len(stayed) == 1 else 'their folders stay'} on the PSP with "
                "something in it that the PSP doesn't list, maybe a save. Look in USB drive mode.")
    if not stuck:
        return kept
    mb = max(1, round(sum(stuck.values()) / (1 << 20)))
    names = sorted(r.rsplit("/", 1)[-1].split(TRASH_TAG)[0] for r in stuck)
    who = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    one = len(stuck) == 1
    return (f"{len(stuck)} removed folder{'' if one else 's'} ({who}) couldn't be deleted on the PSP and still "
            f"use{'s' if one else ''} about {mb} MB: delete {'it' if one else 'them'} in USB drive mode (a file there "
            f"may be read-only or damaged)." + (" " + kept if kept else ""))


def check_failed_text(e: Exception) -> str:
    """A check of the memory stick that broke off, in the user's words (the PSP's status code stays, for reports)."""
    from .psplink_transfer import LinkLost, LinkUnavailable, status_text
    if isinstance(e, (LinkLost, LinkUnavailable)):
        why = "the connection to the PSP dropped"
    elif getattr(e, "code", 0):
        why = status_text(e.code)
    else:
        why = str(getattr(e, "strerror", "") or e).strip().rstrip(".") or "no answer"
    return f"Couldn't read the memory stick ({why}). Nothing was changed. Check it again, or connect the PSP again."


def _unread_note(sh) -> str:
    """The memory stick line's sentence for games left alone because a file of theirs couldn't be read."""
    bad = sh.unread_games()
    if not bad:
        return ""
    if len(bad) == 1:
        t, why = next(iter(bad.items()))
        return f"“{t}”: {why}" if t != "Memory stick" else why
    names = sorted(bad)
    who = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    return f"Files of {len(bad)} games couldn't be read from the memory stick ({who}): they were left as they are."


def _lower_priority() -> None:
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)   # Linux: per thread
    except (AttributeError, OSError):
        pass


WAIT_FOR_PSP = "Waiting for the PSP… (PSPURP is reading its memory stick)"   # card_session waiting for a round
PROGRESS_HZ = 10      # progress / per-row progress events sent to the UI at most this often
# A sync over the link with at least this many files runs in USB drive mode instead (the PSP switches, the
# sync runs on the mounted stick, then it is ejected and the PSP is back on the link). 0 = never: measured on
# hardware 2026-12-06 (300 files, 4.9 MB) the link takes 29 s (10.3 files/s), USB drive mode 89 s (3.4 files/s:
# udisks mounts vfat with "flush", every file is written through), and USB mode stores non-ASCII names in
# another encoding than the PSP's file system uses (it reads names as Shift-JIS bytes; the link writes UTF-8).
USB_SYNC_MIN_FILES = 0
USB_SYNC_WAIT_S = 120  # the stick isn't mounted this long after the switch was asked: sync over the link


class _Throttle:
    """Calls ``fire`` at most once per ``interval`` (leading edge, plus one trailing call so the latest value is
    always delivered). Thread-safe; ``force`` fires at once."""

    def __init__(self, fire, interval: float) -> None:
        self.fire, self.interval = fire, interval
        self._lock = threading.Lock()
        self._last = 0.0
        self._timer: Optional[threading.Timer] = None

    def __call__(self, force: bool = False) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self.interval - (now - self._last)
            if not force and (wait > 0 or self._timer is not None):
                if self._timer is None:
                    self._timer = threading.Timer(max(0.0, wait), self._trail)
                    self._timer.daemon = True
                    self._timer.start()
                return
            self._last = now
        self._fire()

    def _trail(self) -> None:
        with self._lock:
            self._timer = None
            self._last = time.monotonic()
        self._fire()

    def _fire(self) -> None:
        try:
            self.fire()
        except RuntimeError:      # the receiver is gone (app closing, a test's model torn down while a job thread
            pass                  # still ends its session): "Signal source has been deleted"; nothing to tell


@dataclass
class _Choices:
    """What he chose for one memory stick: it never counts for another one."""
    ticks: dict[str, bool] = field(default_factory=dict)      # item key -> ticked by hand / unticked
    offers: dict[str, tuple] = field(default_factory=dict)    # "save:<key>" -> the offer it was ticked on (_offer)
    remove_ids: set[str] = field(default_factory=set)
    removals: dict[str, bool] = field(default_factory=dict)   # card folder -> keep its saves (removal waits for Sync)
    told: dict[str, int] = field(default_factory=dict)        # card folder -> the saves it had when he chose that
    deferred: set[str] = field(default_factory=set)           # items that wait until the running game quits


def _offer(it: twoway.SyncItem) -> tuple:
    """What a tick on this item's saves agrees to. To the PC: a copy, whatever is there. To the PSP: these saves over
    those (either side has others by now: a new question)."""
    if it.save_action != Direction.TO_PSP:
        return (it.save_action,)
    return (it.save_action, it.save_ask, it.pc_backup_id, it.psp_saves.fingerprint if it.psp_saves else None)



CARD_UNKNOWN = "PSPURP is still finding out which memory stick this is. Try again in a moment."


class PendingChanges:
    def __init__(self, lib, settings, on_change: Optional[Callable[[str], None]] = None,
                 start: bool = True) -> None:
        """``settings``: the app's Settings (read for layout, home_menu, auto_sync_on_connect). ``on_change(what)`` is
        called with "items" | "connection" | "progress" | "result" from worker threads."""
        self.lib = lib
        self.settings = settings
        self.on_change = on_change or (lambda what: None)
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._conn = Connection()
        self._fs: Optional[CardFS] = None
        self._shadow = None
        self._plan: Optional[twoway.TwoWayPlan] = None
        self._plan_key: tuple = ()
        self._choices: dict[str, _Choices] = {}      # by memory stick (card_key)
        self.on_psp: list[OnPspGame] = []            # games on the stick (connected: now; else as of on_psp_as_of)
        self.on_psp_as_of: float = 0.0
        self.card_op_error = ""
        self.health = Health()
        self.check_error = ""                 # why the last check of the memory stick broke off ("" = it didn't)
        self._unread_text = ""                # the sentence about unread files in ``health``
        self._id_due = False                 # the link's first hello had no card id: the stick's id file says whose it is
        self._retry_attach = ""
        self.health_report = None             # card_health.HealthReport of the last check
        self._health_manual = False           # the owner asked: show the result even when all is well
        self._health_after_usb = False        # switched to USB drive mode for the deep check: run it there
        self._space_unexplained = False       # the last check's free-space drop had no PSP writes behind it
        self._move_request: Optional[tuple[str, float]] = None   # (category, asked at): move PSPURP on USB drive
        self._usb_sync: Optional[tuple] = None   # (keys, asked at, card_key): a big sync waits for USB drive mode
        self._usb_sync_eject = False            # this sync was moved to USB drive mode: eject after it
        self.usb_sync_possible: Callable[[], bool] = lambda: False   # the app: whether it can switch the PSP
        self._moving = False
        self._session = False                 # card_session(): a short card job of the app's own runs
        self._holds = 0                       # hold(): the library is being moved, the worker must not touch it
        self.install_note = ""                # the last install move's result ("" = nothing to say)
        self._storage_request: Optional[tuple[str, Path, float]] = None  # PSP Go: (to "ef0"/"ms0", that drive, asked at)
        self._storage_cache: tuple = (None, (False, ""))
        self.moved_to: Optional[Path] = None  # the drive PSPURP moved to (the app switches to it)
        self._progress = Progress()
        self._dirty = True
        self._want_verify = False
        self._verify_full = True
        self._journal: list = []          # link_state.Journal copies not applied yet
        self.item_progress: dict[str, float] = {}     # key -> 0..1 for the sync in flight
        from .psp_clock import ClockStatus
        self.clock = ClockStatus()                    # the PSP's clock (link only), see core/psp_clock.py
        self.on_after_sync: Optional[Callable] = None          # (outcome, wrote: int, running: Running) — link glue
        self.on_disconnect_request: Optional[Callable] = None  # the link watcher closes the link
        self._stop = False
        self._sync_thread: Optional[threading.Thread] = None
        self._cancel: Optional[CancelToken] = None
        self._stop_reason = ""          # set when the sync stopped itself (the PSP's battery ran low)
        self._last_fp: tuple = ()
        self._stale_games: set[str] = set()   # games with hand-edited files (originals.scan_some): hashed at the replan
        self._working = False
        self._hello_changed = False
        self._usb_clean = False
        self._want_verify_again = False
        self.last_outcome: Optional[SyncOutcome] = None
        self.plan_seconds = 0.0           # how long the last re-plan took (connect → plan should stay under 1 s)
        self.plan_error = ""              # why the last plan failed ("" = it didn't): the page must not say "in sync"
        self._open_last_shadow()
        self._worker = threading.Thread(target=self._run_worker, name="pspurp-pending", daemon=True)
        if start:
            self._worker.start()

    # ================================================================== whose choices
    def card_key(self) -> str:
        """The memory stick the lists are about (its shadow's name), "" for none. Kept with a question to the user, it
        says whether the answer still counts (``card=`` of request_removal, add_to_library, card_session)."""
        root = getattr(self._shadow, "root", None)
        return root.name if root is not None else ""

    def _mine(self, card: Optional[str] = None) -> _Choices:
        """The choices made for this memory stick (default: the one the lists are about)."""
        return self.__dict__.setdefault("_choices", {}).setdefault(self.card_key() if card is None else card, _Choices())

    _overrides = property(lambda self: self._mine().ticks)
    _remove_ids = property(lambda self: self._mine().remove_ids)
    _removals = property(lambda self: self._mine().removals)
    _deferred = property(lambda self: self._mine().deferred)

    def _card_known(self) -> bool:
        """The shadow is the connected stick's. Not yet right after it came up: its id file is still to be read."""
        return not (getattr(self, "_usb_attach", False) or getattr(self, "_connect_pending", False) and self._id_due)

    def _gone(self, fs) -> bool:
        """The worker's round is about a memory stick that isn't the connected one any more: another came up meanwhile
        (Slim and Street on one cable), and what waits to be done is that one's."""
        return fs is not None and self._fs is not None and self._fs is not fs

    # ================================================================== read side (UI thread)
    @property
    def connection(self) -> Connection:
        return self._conn

    @property
    def progress(self) -> Progress:
        return self._progress

    @property
    def busy(self) -> bool:
        op = getattr(self, "_card_op", None)
        return (self._sync_thread is not None and self._sync_thread.is_alive()) or (op is not None and op.is_alive()) \
            or getattr(self, "_moving", False) or getattr(self, "_session", False)

    @property
    def known(self) -> bool:
        """The model knows the card (a verified shadow exists): False before the first connect."""
        return self._shadow is not None and bool(self._shadow.verified_ts)

    @property
    def plan(self) -> Optional[twoway.TwoWayPlan]:
        return self._plan

    def groups(self) -> list[GroupView]:
        items = self.items()
        return [GroupView(g, GROUP_TITLES[g], tuple(i for i in items if i.group == g))
                for g in GROUP_ORDER if any(i.group == g for i in items)]

    def items(self) -> list[PendingItem]:
        with self._lock:
            p = self._plan
            if p is None:
                return []
            return self._items(p, self._selection(p))

    def item(self, key: str) -> Optional[PendingItem]:
        return next((i for i in self.items() if i.key == key), None)

    def totals(self) -> Totals:
        with self._lock:
            p = self._plan
            if p is None:
                return Totals(up_to_date=False)
            sel = self._runnable(p, self._selection(p))
            need = twoway.selected_bytes(p, sel)
            items = [i for i in self._items(p, self._selection(p)) if i.selected and not i.blocked]
            free = p.free_bytes if self._known_free() else None
            return Totals(len(items), need, free, free is None or need == 0 or need + (1 << 20) <= free,
                          up_to_date=not items and self.known)

    def summary(self) -> str:
        """One line for the sidebar / header: "Up to date", "3 to sync", "Not connected yet"."""
        if not self.known:
            return "Not connected yet"
        n = self.totals().count
        return "Up to date" if n == 0 else (f"{n} to sync" if n != 1 else "1 to sync")

    # ================================================================== selection
    def selection_for(self, plan: twoway.TwoWayPlan) -> Optional[Selection]:
        """The page's current ticks (what Sync would run now) carried over to another plan of the same card,
        e.g. the one the Sync dialog builds: items the page doesn't list start unticked. None before a plan."""
        with self._lock:
            p = self._plan
            if p is None or p.card_id != plan.card_id:
                return None
            cur = self._runnable(p, self._selection(p))
            offers = {it.key: _offer(it) for it in p.items}
        out = Selection({}, {}, {})
        for it in plan.items:
            out.games[it.key] = bool(cur.games.get(it.key))
            if not it.saves_with_game:
                d = cur.saves.get(it.key) if it.save_action is not None else None
                if d is not None and offers.get(it.key) != _offer(it):
                    d = it.proposed_save_dir()        # (he saw another offer there)
                out.saves[it.key] = d
            out.remove[it.key] = bool(cur.remove.get(it.key))
        return out

    def set_selected(self, key: str, on: bool) -> None:
        kind, _, what = key.partition(":")
        with self._lock:
            mine = self._mine()
            if on and self._plan is None and kind in ("save", "remove", "drop", "psprm"):
                return                        # (nothing is listed for this memory stick yet: a row of another one)
            if kind == "remove":
                (mine.remove_ids.add if on else mine.remove_ids.discard)(what)
                self._dirty = True            # removals change the plan itself
                self._cv.notify_all()
            elif kind == "save":
                it = next((i for i in self._plan.items if i.key == what), None) if self._plan is not None else None
                mine.offers[key] = _offer(it) if on and it is not None else ()
            mine.ticks[key] = bool(on)
        self.on_change("items")

    def set_group_selected(self, group: Group, on: bool) -> None:
        for it in self.items():
            if it.group == group and it.can_toggle and not (on and it.asked):
                self.set_selected(it.key, on)

    def reset_selection(self) -> None:
        with self._lock:
            mine = self._mine()
            mine.ticks.clear()
            mine.offers.clear()
            if mine.remove_ids:
                mine.remove_ids.clear()
                self._dirty = True
                self._cv.notify_all()
        self.on_change("items")

    # ================================================================== events in
    def library_changed(self, game_id: str = "", kind: str = "") -> None:
        """A game was imported / updated / removed, its controls / translation / cover changed, a setting or a
        bundled player changed. Cheap: marks the plan dirty; the worker re-plans in the background."""
        with self._lock:
            self._dirty = True
            self._cv.notify_all()

    settings_changed = library_changed

    def set_library(self, lib) -> None:
        """The library moved to another folder (Settings → Move…): drop everything tied to the old root (the
        shadow of the card lives in ``<library>/psp-shadow``, moved along) and plan again against the new one."""
        with self._lock:
            self.lib = lib
            if self._shadow is not None:   # same card, its shadow folder now under the new root
                from .shadow import ShadowCard
                self._shadow = ShadowCard(Path(lib.root) / "psp-shadow" / self._shadow.root.name)
                if self._fs is not None and not self._shadow.trusted:   # a backup was restored: read the card again
                    self._want_verify = self._verify_full = True
            self._plan = None
            self._plan_key = ()
            self._dirty = True
            self._cv.notify_all()

    def link_connected(self, fs: CardFS, hello: Hello, journal: Optional[list] = None) -> None:
        """pspurp-link is up: ``fs`` = LinkCardFS, ``hello`` = the PSP's status, ``journal`` = changes since the
        last connect (None when the link has no journal yet: the card is verified instead)."""
        with self._lock:
            self._fs = fs
            self._conn = Connection(ConnState.LINK, fs.label, time.time(), hello)
            self._journal = [_as_journal(journal)] if journal is not None else []
            self._id_due = not hello.card_id      # (a later hello may have it: the worker reads the file all the same)
            if hello.card_id:
                self._attach(hello.card_id)
            self._set_zone(fs, hello, attached=bool(hello.card_id))
            jid = self._shadow.meta.get("journal_id") if self._shadow is not None else ""
            self._want_verify = self._shadow is None or not self._shadow.trusted or journal is None or \
                bool(hello.journal_id and jid and hello.journal_id != jid) or \
                time.time() - self._shadow.verified_ts > VERIFY_EVERY_S
            self._verify_full = True
            self._dirty = True
            self._connect_pending = True
            self._cv.notify_all()
        self.on_change("connection")

    def link_hello(self, hello: Hello) -> None:
        """A new hello (battery, free space, the running game changed)."""
        with self._lock:
            if self._conn.state != ConnState.LINK:
                return
            was = self._conn.running
            self._conn = replace(self._conn, hello=hello, last_seen=time.time())
            if self._fs is not None:
                self._set_zone(self._fs, hello, attached=not self._id_due)
            quit_game = bool(was.dir or was.eboot) and was != hello.running
            old = self._conn.hello
            if old is None or (old.launcher_version, old.journal_seq) != (hello.launcher_version, hello.journal_seq) \
                    or (self._shadow is not None and self._shadow.meta.get("pending_check")):
                self._hello_changed = True      # the launcher may have applied pending/ (and restarted)
                self._cv.notify_all()
            if hello.free_bytes is not None and self._plan is not None:
                self._plan.free_bytes = hello.free_bytes + self._trash_bytes()
            if self._sync_thread is not None and self._sync_thread.is_alive():
                self._battery_stop(hello)
            run_deferred = quit_game and bool(self._deferred) and not self.busy
        self.on_change("connection")
        self.on_change("items")
        if run_deferred:
            self.sync(keys=set(self._deferred))

    def _set_zone(self, fs, hello: Hello, attached: bool = True) -> None:
        """Card file times are the PSP's local time: every CardFS converts them with the PSP's zone. ``attached``: the
        shadow card is this PSP's (a hello without a card id: known after _work's attach, which sets the zone then)."""
        if hello is not None:
            card_times.set_zone(fs, self._shadow if attached else None, hello)

    def link_journal(self, journal) -> None:
        """A newer copy of the journal while connected (a save written, a game played): link_state.Journal."""
        with self._lock:
            self._journal.append(_as_journal(journal))
            self._dirty = True
            self._cv.notify_all()

    def _remember_seen(self) -> None:
        if self._shadow is not None:
            self._shadow.meta["seen"] = time.time()
            try:
                self._shadow.save()
            except OSError:
                pass

    def link_disconnected(self) -> None:
        from .psp_clock import ClockStatus
        self.clock = ClockStatus()
        with self._lock:
            if self._conn.state == ConnState.LINK:
                self._remember_seen()
                self._conn = Connection(ConnState.DISCONNECTED, self._conn.label, time.time())
                self._fs = None
        self.on_change("connection")
        self.on_change("items")

    def usb_connected(self, card_root: Path, label: str = "") -> None:
        """The stick is mounted (USB storage): the shadow is read from it in the background."""
        with self._lock:
            fs = MountedCardFS(Path(card_root), label)
            self._fs = fs
            self._conn = Connection(ConnState.USB_STORAGE, fs.label, time.time(), None, Path(card_root))
            self._usb_attach = True
            self._want_verify = True
            self._verify_full = True
            self._dirty = True
            self._cv.notify_all()
        self.on_change("connection")

    def live_card(self):
        """(CardFS or None, card id, shadow card root or None): the PSP / stick connected now (or last known)."""
        from . import wifi_link
        with self._lock:
            fs, sh, hello = self._fs, self._shadow, self._conn.hello
            connected = self._conn.connected
        root = sh.card_root if sh is not None else None
        cid = hello.card_id if hello is not None and wifi_link.valid_card_id(hello.card_id or "") else ""
        if not cid and sh is not None:
            cid = str(sh.meta.get("card_id") or "")
            cid = cid if wifi_link.valid_card_id(cid) else wifi_link.card_id_at(sh.card_root)
        return (fs if connected else None), cid, root

    def card_entries(self) -> dict:
        """A copy of the shadow card's file list (rel -> [size, mtime, sha, real]) of the PSP / stick connected now
        or last known; {} without one. For the device page's space breakdown (core/card_usage.py)."""
        with self._lock:
            sh = self._shadow
        if sh is None:
            return {}
        with sh.lock:
            return {k: list(v) for k, v in sh.entries.items()}

    def usb_ejecting(self) -> None:
        """Called before the stick is unmounted: one last read keeps the shadow true (no link verify needed)."""
        with self._lock:
            fs, sh = self._fs, self._shadow
        if isinstance(fs, MountedCardFS) and sh is not None:
            try:
                sh.check(fs)
                self._usb_clean = True
                self._mark_space(sh, fs)        # what was copied in USB drive mode is not a "drop" later
            except (OSError, PSPURPError):
                pass

    def usb_disconnected(self) -> None:
        with self._lock:
            if self._conn.state == ConnState.USB_STORAGE:
                self._remember_seen()
                if self._shadow is not None and not getattr(self, "_usb_clean", False):
                    self._shadow.mark_needs_verify()      # the stick may have changed after our last read
                self._usb_clean = False
                self._conn = Connection(ConnState.DISCONNECTED, self._conn.label, time.time())
                self._fs = None
        self.on_change("connection")

    def running_title(self) -> str:
        """The game running on the PSP, by name: the library's title, else the card's own manifest, the id last."""
        r = self._conn.running
        if r.kind != "game":
            return ""
        if r.title:
            return r.title
        gid = r.game or (r.dir.rsplit("/", 1)[-1] if r.dir else "")
        try:
            from . import pspurp as base
            for rec in self.lib.games():
                if base.card_id(rec.id) == gid.lower() or rec.id == gid:
                    return rec.title
        except Exception:  # noqa: BLE001
            pass
        sh = self._shadow
        if sh is not None and r.dir:
            try:
                import json as _json
                m = _json.loads(sh.path(r.dir + "/pspurp.json").read_text(encoding="utf-8"))
                if isinstance(m, dict) and m.get("title"):
                    return str(m["title"])
            except (OSError, ValueError):
                pass
        return gid or (r.eboot.rsplit("/", 2)[-2] if r.eboot.count("/") >= 2 else "a game")

    def journal_applied(self) -> tuple[str, int]:
        """(journal id, seq) the shadow has taken in: the link glue acks up to there."""
        sh = self._shadow
        if sh is None:
            return "", 0
        return str(sh.meta.get("journal_id") or ""), int(sh.meta.get("journal_seq") or 0)

    def disconnect_link(self) -> None:
        """The owner pressed Disconnect on the PSP page: the link glue closes the link (until the PSP reconnects)."""
        fn = self.on_disconnect_request
        if fn is not None:
            fn()
        self.link_disconnected()

    # ---- the PSP's clock (link) ---------------------------------------------------------------------------
    def _clock_job(self, fn) -> None:
        def run() -> None:
            try:
                self.clock = fn()
            except Exception as e:  # noqa: BLE001
                print(f"pending: clock: {e!r}", file=sys.stderr)
            self.on_change("clock")
        threading.Thread(target=run, name="pspurp-clock", daemon=True).start()

    def fix_clock(self, zone: bool = False) -> bool:
        """Set the PSP's clock (and with ``zone`` its time zone) to the PC's. False: not on the link."""
        from . import psp_clock
        fs, hello = self._fs, self._conn.hello
        if fs is None or fs.kind != "link":
            return False
        self._clock_job(lambda: psp_clock.fix(fs, hello, self.settings, zone=zone))
        return True

    def answer_clock_zone(self, yes: bool) -> None:
        """The owner's answer to the time-zone suggestion (remembered for this PC zone)."""
        from dataclasses import replace as _replace
        from . import psp_clock
        psp_clock.remember(self.settings, (self.clock.pc_tz_min, self.clock.pc_dst), yes)
        if yes and self.fix_clock(zone=True):
            return
        self.clock = _replace(self.clock, suggest_zone=False)
        self.on_change("clock")

    def check_card_health(self) -> None:
        """"Check memory stick": a full card read, then the game-file check (over the link) or the full check with
        the file-system part (USB drive mode). Shown even when everything is fine."""
        with self._lock:
            self._health_manual = True
            self.health = replace(self.health, checking=True)
            self._want_verify = True
            self._verify_full = True
            self._cv.notify_all()
        self.on_change("health")

    def deep_check_after_usb(self) -> None:
        """The page switches the PSP to USB drive mode for the deep check: run it once the stick is mounted."""
        self._health_after_usb = True
        self._health_manual = True

    # ---- where PSPURP is installed: PSP/GAME/PSPURP or a category folder (docs/INSTALL-LOCATION.md) -----------
    MOVE_WAIT_S = 300.0      # a move asked over the link waits this long for USB drive mode

    def install_location(self) -> tuple[str, list[str]]:
        """(PSPURP's place under PSP/GAME as last read, the category folders there); ("", []) before the card was read."""
        from . import pspurp as base
        sh = self._shadow
        if sh is None or not sh.verified_ts:
            return "", []
        try:
            return base.install_rel(sh.card_root), base.list_categories(sh.card_root)
        except OSError:
            return "", []

    def request_install_move(self, category: str) -> str:
        """Move PSPURP to PSP/GAME/<category>/PSPURP ("" = the top level). "" : moving now (USB drive mode);
        "usb": the PSP has to switch to USB drive mode first (the PSP can't move folders itself), the move runs
        once the stick is mounted; else the reason it can't."""
        with self._lock:
            if self.busy:
                return "Wait until the sync is done, then try again."
            fs = self._fs
            if fs is None:
                return "Connect the PSP first."
            self._move_request = (category, time.time())
            self.install_note = ""
            if fs.kind != "usb-storage":
                return "usb"
            self._dirty = True
            self._cv.notify_all()
        return ""

    # ---- PSP Go: internal storage (ef0:) or the Memory Stick (ms0:) -------------------------------------------------
    def install_storage(self) -> tuple[bool, str]:
        """(this is a PSP Go, the device PSPURP runs from "ef0"/"ms0"); (False, "") before the card was read."""
        sh, fs = self._shadow, self._fs
        if sh is None or not sh.verified_ts:
            return False, ""
        usb = fs is not None and fs.kind == "usb-storage"
        root = Path(fs.root) if usb else sh.card_root
        key = (str(root), sh.verified_ts)
        if self._storage_cache[0] != key:
            self._storage_cache = (key, _go_storage(sh.card_root, root if usb else None))
        return self._storage_cache[1]

    def request_storage_move(self, dev: str) -> str:
        """Move PSPURP to the PSP Go's other storage. "" : moving now; else the reason it can't. Needs both drives
        on this PC (the Go's XMB USB connection): the link and our USB drive mode only reach one of them."""
        from . import pspurp as base
        go, cur = self.install_storage()
        if not go:
            return "Only a PSP Go has a second storage."
        if dev == cur:
            return ""
        with self._lock:
            if self.busy:
                return "Wait until the sync is done, then try again."
            fs = self._fs
        if fs is None:
            return "Connect the PSP first."
        both = ("On the PSP Go, quit to the XMB, put the Memory Stick in, open Settings › USB Connection, "
                "then pick the storage here again (both drives have to show on this PC).")
        if fs.kind != "usb-storage":
            return "Moving to the " + base.STORAGES.get(dev, dev) + " needs the PSP Go's own USB connection. " + both
        other = _other_go_drive(Path(fs.root))
        if other is None:
            return "Only one of the PSP Go's drives is on this PC. " + both
        with self._lock:
            self._storage_request = (dev, other, time.time())
            self.install_note = ""
            self._dirty = True
            self._cv.notify_all()
        return ""

    def _run_storage_move(self, fs) -> bool:
        from . import pspurp as base
        with self._lock:
            req = self._storage_request
            self._storage_request = None
            if req is None or fs is None or fs.kind != "usb-storage" or time.time() - req[2] > self.MOVE_WAIT_S:
                return False
            self._moving = True
        name = base.STORAGES.get(req[0], req[0])
        self._set_progress(Progress(Phase.SYNCING, 0.0, f"Moving PSPURP to the {name}…"))
        try:
            base.move_install_storage(Path(fs.root), req[1], req[0])
            self.install_note = f"PSPURP is now on the {name}. Its games and saves moved with it."
            self.moved_to = req[1]
        except (OSError, PSPURPError) as e:
            self.install_note = str(e) if isinstance(e, PSPURPError) else f"PSPURP couldn't be moved ({e})."
        finally:
            with self._lock:
                self._moving = False
            self._set_progress(Progress(Phase.IDLE, 0.0, ""))
        self.on_change("install")
        if self.moved_to is not None:
            self.on_change("moved")
        return True

    def _run_install_move(self, fs) -> bool:
        """The worker: a waiting move on a mounted stick. True when it ran (the card is read again after)."""
        from . import pspurp as base
        with self._lock:
            req = self._move_request
            if req is None or fs is None or fs.kind != "usb-storage":
                return False                    # (over the link it waits for USB drive mode)
            self._move_request = None
            if time.time() - req[1] > self.MOVE_WAIT_S:
                return False                    # asked long ago: not a surprise move at a later plug-in
            self._moving = True
        self._set_progress(Progress(Phase.SYNCING, 0.0, "Moving PSPURP…"))
        try:
            rel = base.move_install(fs.root, req[0])
            self.install_note = f"PSPURP is now in PSP/GAME/{rel}. Its games and saves moved with it."
        except (OSError, PSPURPError) as e:
            self.install_note = str(e) if isinstance(e, PSPURPError) else f"PSPURP couldn't be moved ({e})."
        finally:
            with self._lock:
                self._moving = False
            self._set_progress(Progress(Phase.IDLE, 0.0, ""))
        self.on_change("install")
        return True

    def _run_health(self, sh, fs, space_drop: int = 0, unexplained: bool = False) -> None:
        """``space_drop``: free space gone since the last sync's mark (link connect); ``unexplained``: and nothing
        the PSP wrote accounts for it (reported even when the listing can't measure lost space)."""
        from . import card_health
        try:
            if fs is not None and fs.kind == "usb-storage":
                rep = card_health.check_health(self.lib, fs.root)
            else:
                with plancache.planning_pass():
                    rep = card_health.file_check(self.lib, sh.card_root,
                                                 fs if fs is not None and fs.kind == "link" else None)
        except Exception as e:  # noqa: BLE001 - a check never stops the sync side
            print(f"pending: card check: {e!r}", file=sys.stderr)
            self.health = replace(self.health, checking=False)
            self.on_change("health")
            return
        rep.space_drop = int(space_drop or 0)
        self._space_unexplained = bool(unexplained)
        self.health_report = rep
        self.health = self._health_line(rep, sh, fs)
        self._health_manual = False
        self.on_change("health")

    def _health_line(self, rep, sh, fs) -> Health:
        from . import card_health, sync
        usb = fs is not None and fs.kind == "usb-storage"
        root = Path(rep.root)
        games: dict[str, str] = {}
        try:
            folders = {cg.path: cg for cg in sync.scan_card(root)}
        except OSError:
            folders = {}
        for p in rep.file_problems:
            for folder, cg in folders.items():
                try:
                    Path(p).relative_to(folder)
                except ValueError:
                    continue
                rec_title = self.lib.get(cg.game_id).title if cg.game_id in self.lib else cg.title
                games[str(folder)] = rec_title or folder.name
                break
        n = len(rep.file_problems)
        parts = []
        if n:
            names = sorted(set(games.values()))
            who = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
            parts.append(f"{n} game file{'s are' if n != 1 else ' is'} missing or damaged"
                         + (f" ({who})" if who else "") + ". The Repair rows under Updates put "
                         + ("them" if n != 1 else "it") + " back at the next Sync.")
        foreign = [f for f in getattr(rep, "foreign_names", None) or [] if f.fixable] if usb else []
        if foreign:
            parts.append(f"{len(foreign)} file name{'s' if len(foreign) != 1 else ''} in the game folders "
                         f"{'were' if len(foreign) != 1 else 'was'} written by a computer in a form PSP games "
                         "can't open (accents, kana). Fix names renames them.")
        can = usb and rep.fs_problems and card_health.can_repair(root)
        lost = (f"About {rep.lost_mb} MB of the memory stick is lost (not used by any file)"
                + (" — Repair… gets it back." if can else "."))
        if usb and rep.fs_problems:
            fs_why = [lost if r.startswith("About ") and "is lost" in r else r
                      for r in rep.reasons() if "game file" not in r]
            parts.append("File system: " + " ".join(fs_why) + " " + card_health.CAUSES)
        elif not usb and rep.lost:
            if rep.space_drop:
                parts.append(f"The free space dropped by {space_watch.mb(rep.space_drop)} MB since the last sync.")
            parts.append(lost + " Getting it back needs the deep repair in USB drive mode.")
        stuck = _stuck_trash_note(sh) if sh is not None else ""
        if stuck:
            parts.append(stuck)
        drop_only = (not usb and not rep.lost and rep.space_drop and rep.lost_bytes is None
                     and getattr(self, "_space_unexplained", False))
        if drop_only:
            parts.append(f"The free space dropped by {space_watch.mb(rep.space_drop)} MB since the last sync, "
                         "though nothing was written to the memory stick. Lost space (orphaned FAT clusters) can "
                         "cause this: check and repair it in USB drive mode.")
        if not parts:
            if not self._health_manual:
                return Health(at=time.time())          # quiet: nothing found
            if usb and rep.lost_bytes is not None:     # both checks ran: the file system's and the space count
                tail = ", and the file system is fine."
            elif usb:
                tail = ", and no file system errors were reported (the free space couldn't be checked)."
            else:
                tail = "."
            parts.append("Memory stick check: no damaged or missing game files" + tail)
        if not usb and not rep.lost:
            parts.append("The deep file-system check and repair need USB drive mode.")
        kind = "danger" if (usb and rep.real_errors) else \
            ("warn" if n or foreign or rep.lost or drop_only or stuck or (usb and rep.fs_problems) else "ok")
        return Health(kind, " ".join(parts), needs_usb=not usb, can_repair=bool(can), at=time.time(),
                      bad_names=len(foreign))

    # ---- names PSP programs can't open (USB drive mode; card_names) -------------------------------------------
    def name_fixes(self) -> list:
        """The stick's names in the game folders that a computer wrote as themselves (card_names.scan): the list
        "Fix names" shows before renaming. Empty unless the stick is mounted (USB drive mode)."""
        from . import card_names
        with self._lock:
            fs = self._fs
        if not isinstance(fs, MountedCardFS):
            return []
        return card_names.scan(fs.root)

    def fix_names(self, fixes: list) -> list:
        """Rename ``fixes`` (from name_fixes) on the mounted stick, then read it again and redo the check (the
        renamed files are the games' own files again). Returns the fixes with their results."""
        from . import card as cardmod, card_names
        with self._lock:
            fs = self._fs
            if self.busy:
                raise PSPURPError("Wait until the sync has finished, then fix the names.")
            if not isinstance(fs, MountedCardFS):
                raise PSPURPError("Fixing names needs the memory stick as a USB drive.")
        done = card_names.apply(fs.root, list(fixes))
        with contextlib.suppress(OSError, AttributeError):
            cardmod._sync_card(fs.root, "name repair")
        self.check_card_health()       # full read (the shadow sees the files under their names) + the check
        return done

    def _space_drop(self, sh, fs, hello, journal) -> tuple[int, bool]:
        """Link connect: free space gone since the last sync's mark that the PSP's own writes don't explain.
        (bytes, unexplained = nothing at all was written). 0 when fine / unknown."""
        if fs is None or fs.kind != "link" or hello is None or hello.free_bytes is None:
            return 0, False
        try:
            mark = space_watch.get_mark(sh.meta)
            writes, wbytes = space_watch.journal_writes([_as_journal(j) for j in (journal or [])],
                                                        mark.seq if mark else 0)
            d = space_watch.suspicious(mark, hello.free_bytes, hello.total_bytes, writes, wbytes)
        except Exception as e:  # noqa: BLE001 - a check never stops the connect
            print(f"pending: free-space watch: {e!r}", file=sys.stderr)
            return 0, False
        if d:
            print(f"pending: free space dropped {space_watch.mb(d)} MB since the last sync "
                  f"({writes} PSP write(s))", file=sys.stderr)
        return d, d > 0 and writes == 0

    def _mark_space(self, sh, fs) -> None:
        """After a sync / full card read: remember the card's free space for the next connect's comparison."""
        try:
            if fs.kind == "link" and hasattr(fs, "statfs"):
                free, total, _cl = fs.statfs()
            elif fs.kind == "usb-storage":
                import shutil
                u = shutil.disk_usage(fs.root)
                free, total = u.free, u.total
            else:
                return
            space_watch.set_mark(sh.meta, free, total, int(sh.meta.get("journal_seq") or 0))
            sh.save()
        except Exception as e:  # noqa: BLE001 - only a hint for the next connect
            print(f"pending: free-space mark: {e!r}", file=sys.stderr)

    def verify_now(self) -> None:
        """Read the whole card again (Settings / the PSP page's "Check the memory stick"; after a classic
        USB-storage sync wrote to the stick)."""
        with self._lock:
            if self._retry_attach:
                setattr(self, self._retry_attach, True)
                self._retry_attach = ""
            self._usb_clean = False
            if self._working:
                self._want_verify_again = True
            self._want_verify = True
            self._verify_full = True
            self._cv.notify_all()

    # ================================================================== sync
    def usb_sync_wanted(self, keys: Optional[set] = None) -> bool:
        """Whether a sync of the selection (``keys``: only these) over the link goes to USB drive mode instead:
        many small files are several times faster on the mounted stick."""
        with self._lock:
            fs, p = self._fs, self._plan
            if fs is None or fs.kind != "link" or p is None:
                return False
            n = sum(i.files for i in self._items(p, self._selection(p))
                    if i.selected and not i.blocked and (keys is None or i.key in keys))
            hello = self._conn.hello
        if USB_SYNC_MIN_FILES <= 0 or n < USB_SYNC_MIN_FILES or \
                (hello is not None and not getattr(hello, "in_launcher", True)):
            return False          # (a game running: the PSP can't switch to USB drive mode)
        try:
            return bool(self.usb_sync_possible())
        except Exception:  # noqa: BLE001
            return False

    def sync(self, keys: Optional[set] = None, via_usb: Optional[bool] = None) -> bool:
        """Start syncing the selected items (``keys``: only these). False when it can't start now. Over the link,
        a big sync (``usb_sync_wanted``; ``via_usb`` forces the choice) first switches the PSP to USB drive mode:
        on_change("want-usb") asks the UI to do that, the sync starts once the stick is read, and
        on_change("want-eject") afterwards brings the PSP back to the link."""
        if via_usb is None:
            via_usb = self.usb_sync_wanted(keys)
        with self._lock:
            if self.busy or self._fs is None or self._shadow is None:
                return False
            if via_usb and self._fs.kind == "link":
                self._usb_sync = (keys, time.time(), self.card_key())
                self._set_progress(Progress(Phase.SYNCING, 0.0, "Switching the PSP to USB drive mode (faster for "
                                                                "many files)…"))
                self.on_change("want-usb")
                return True
            self._usb_sync = None
            card = self.card_key()
            self._cancel = CancelToken()
            self._stop_reason = ""
            if self._conn.state == ConnState.LINK:
                self._battery_stop(self._conn.hello)   # already at the stop level: stops before writing anything
            self._sync_thread = threading.Thread(target=self._run_sync, args=(keys, self._cancel, card),
                                                 name="pspurp-sync", daemon=True)
            self._set_progress(Progress(Phase.SYNCING, 0.0, "Starting…"))
            self._sync_thread.start()
            return True

    def _battery_stop(self, hello: Optional[Hello]) -> None:
        """The PSP on battery power at battery.STOP_PCT or less: stop the running sync between files (like Stop),
        with the reason for the summary, before the PSP switches itself off mid-write. Caller holds the lock."""
        from . import battery
        tok = self._cancel
        if tok is None or tok.cancelled or self._stop_reason or not battery.hello_too_low(hello):
            return
        self._stop_reason = battery.stop_message(hello.battery)
        self._set_progress(Progress(Phase.SYNCING, self._progress.fraction,
                                    f"Stopping: the PSP's battery is at {hello.battery}%…"))
        tok.cancel()

    def cancel(self) -> None:
        if self._usb_sync is not None:
            self._usb_sync = None              # still waiting for USB drive mode: nothing was written
            self._set_progress(Progress(Phase.IDLE, 1.0, "Sync cancelled."))
        if self._cancel is not None:
            self._cancel.cancel()

    @property
    def working(self) -> bool:
        """The worker is planning / staging right now (it may be writing card copies into the library)."""
        return self._working

    def hold(self, on: bool) -> None:
        """``hold(True)`` … ``hold(False)``: keep the worker away from the library (a library move runs);
        the work it skipped is done after the last release."""
        with self._lock:
            self._holds = max(0, self._holds + (1 if on else -1))
            if not self._holds:
                self._dirty = True
            self._cv.notify_all()

    def close(self) -> None:
        with self._lock:
            self._stop = True
            self._cv.notify_all()
        self.cancel()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Tests: block until the worker has planned everything it was asked to."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._lock:
                idle = not self._dirty and not self._want_verify and not self._working and not self._journal and \
                    not getattr(self, "_connect_pending", False) and self._progress.phase in (Phase.IDLE,) and \
                    not self.busy
            if idle:
                return True
            time.sleep(0.02)
        return False

    # ================================================================== internals
    def _set_progress(self, p: Progress) -> None:
        prev, self._progress = self._progress, p
        # the sync reports progress per file (and per placeholder write): a new phase goes out at once, the rest at
        # most PROGRESS_HZ times a second, the latest value always last
        self._throttle("progress", force=p.phase != prev.phase)

    def _throttle(self, what: str, force: bool = False) -> None:
        t = self.__dict__.setdefault("_throttles", {})
        th = t.get(what)
        if th is None:
            th = t[what] = _Throttle(lambda: self.on_change(what), 1.0 / PROGRESS_HZ)
        th(force)

    def _layout(self) -> Layout:
        from . import sync
        default = getattr(self.settings, "layout", Layout.PSPURP)
        if self._shadow is None:
            return default
        try:
            return sync.resolve_card_layout(self._shadow.card_root, default)[0]
        except (OSError, PSPURPError):
            return default

    def _known_free(self) -> bool:
        if self._conn.state == ConnState.USB_STORAGE:
            return True
        if self._conn.hello is not None and self._conn.hello.free_bytes is not None:
            return True
        return self._shadow is not None and self._shadow.meta.get("free") is not None

    def _open_last_shadow(self) -> None:
        try:
            root = Path(self.lib.root) / "psp-shadow"
            last = (root / "last.txt").read_text(encoding="utf-8").strip()
        except OSError:
            return
        if last:
            self._shadow = sync_core.shadow_for(self.lib, last)
            m = self._shadow.meta
            self._conn = Connection(ConnState.DISCONNECTED, m.get("label", ""), float(m.get("seen") or 0))

    def _attach(self, card_id: str) -> None:
        """Use the shadow of this card (``card_id`` from the hello or the card's id file)."""
        if not card_id:
            return
        if self._shadow is None or self._shadow.root.name != sync_core.shadow_for(self.lib, card_id).root.name:
            self._shadow = sync_core.shadow_for(self.lib, card_id)
            self._plan = None
            self.on_psp = []              # (another PSP's games: nothing to tick or remove here)
        try:
            root = Path(self.lib.root) / "psp-shadow"
            root.mkdir(parents=True, exist_ok=True)
            (root / "last.txt").write_text(self._shadow.root.name, encoding="utf-8")
        except OSError:
            pass

    def _card_id(self, fs: CardFS) -> str:
        return card_id_of(fs)

    def _card_id_or_retry(self, fs: CardFS, flag: str) -> str:
        """Which card this is. Its id file can't be read: no shadow (another card's would be compared with it), and
        the next "Check the memory stick" starts over (``flag``)."""
        try:
            cid = self._card_id(fs)
        except (OSError, PSPURPError):
            with self._lock:
                if not self._gone(fs):
                    self._shadow = self._plan = None
                    self._usb_attach = False
                    self._retry_attach = flag
            raise
        self._retry_attach = ""
        return cid

    def _tell_check_failed(self, e: Exception) -> None:
        """The check of the memory stick broke off: said on the PSP page's memory stick line."""
        self.check_error = check_failed_text(e)
        usb = self._conn.state == ConnState.USB_STORAGE
        with self._lock:
            self._health_manual = False
            self.health = Health("warn", self.check_error, needs_usb=not usb, at=time.time())
        self.on_change("health")

    def _check_if_ahead(self, sh) -> None:
        """(``_lock`` held.) An error ended a sync or a restore half way (no room on this PC): the memory stick is read
        again before the next plan, which would take what was only prepared here for what the PSP has."""
        if sh is not None and sh is self._shadow and self._fs is not None and sh.ran_ahead:
            self._want_verify = self._verify_full = True

    def _check_done(self) -> None:
        """A full check went through: what the last one couldn't read is no longer said."""
        old, self.check_error = self.check_error, ""
        if old and self.health.text.startswith(old):
            self.health = Health(at=time.time())
            self.on_change("health")

    def _note_unread(self) -> None:
        """The memory stick line names the games left alone because a file of theirs can't be read, while that is so."""
        sh, h = self._shadow, self.health
        new, old = _unread_note(sh) if sh is not None else "", self._unread_text
        if new == old and new in h.text:
            return
        rest = " ".join(h.text.replace(old, "").split()) if old else h.text
        text = " ".join(p for p in (rest, new) if p)
        self._unread_text = new
        self.health = replace(h, kind=("danger" if h.kind == "danger" else "warn") if new else h.kind if text else "",
                              text=text, at=time.time())
        self.on_change("health")

    def _fingerprint(self) -> tuple:
        """Cheap stat-only fingerprint of everything a plan depends on (polled every few seconds)."""
        from . import paths
        out = []

        def st(p) -> tuple:
            try:
                s = os.stat(p)
                return (s.st_size, s.st_mtime_ns)
            except OSError:
                return ()
        root = Path(self.lib.root)
        out.append(st(root / "library.json"))
        try:
            for e in os.scandir(root / "games"):
                out.append((e.name, st(e.path)))
        except OSError:
            pass
        for p in (root / "controls", paths.settings_file()):
            out.append(st(p))
        if self._shadow is not None:
            out.append(st(self._shadow.root / save_pushes.FILE))      # (a copy that broke off, or is finished)
        try:
            out.append(st(paths.engine_eboot()))
            rt = Path(__file__).resolve().parent.parent / "runtimes"
            out += [st(e.path) for e in os.scandir(rt)] if rt.is_dir() else []
        except OSError:
            pass
        out.append((getattr(self.settings, "layout", None), getattr(self.settings, "home_menu", None)))
        return tuple(out)

    def _trash_bytes(self) -> int:
        return self._shadow.trash_bytes() if self._shadow is not None else 0

    def _reclaim_due(self) -> bool:
        """Trashed folders to free (shadow.meta["trash"]): only over the link, while the launcher runs (never under a
        game), when nothing else is wanted. Under the lock."""
        sh, fs, h = self._shadow, self._fs, self._conn.hello
        return (sh is not None and sh.reclaimable() and fs is not None and getattr(fs, "kind", "") == "link"
                and h is not None and h.launcher_running and not self.busy and not self._holds
                and time.time() >= getattr(self, "_reclaim_after", 0.0))

    def _reclaim_once(self, sh, fs) -> None:
        """One step (a few seconds on the PSP); the worker looks for wanted work between steps. A folder given up
        on (files the PSP won't delete) shows on the PSP page's memory stick line."""
        stuck = len(sh.stuck_trash()) + len(sh.stayed_games())
        try:
            sh.reclaim(fs, lambda: self._stop or self._dirty or bool(self._journal) or self.busy)
        except (OSError, PSPURPError) as e:
            if self._stop:
                return            # closed mid-step (the link went with it): resumes at the next connect
            print(f"pending: freeing trashed folders: {e}", file=sys.stderr)
            self._reclaim_after = time.time() + 60.0
        if len(sh.stuck_trash()) + len(sh.stayed_games()) > stuck:
            note = _stuck_trash_note(sh)
            print(f"pending: {note}", file=sys.stderr)
            with self._lock:
                h = self.health
                text = h.text if note in h.text else " ".join(p for p in (h.text, note) if p)
                self.health = replace(h, kind="danger" if h.kind == "danger" else "warn", text=text, at=time.time())
            self.on_change("health")

    def _run_worker(self) -> None:
        _lower_priority()
        while True:
            with self._lock:
                reclaim = None
                while not self._stop and not (self._dirty or self._want_verify or self._journal or self._hello_changed or
                                              getattr(self, "_connect_pending", False)):
                    if self._reclaim_due():
                        reclaim = (self._shadow, self._fs)
                        break
                    self._cv.wait(POLL_S)
                    if self._usb_sync is not None and time.time() - self._usb_sync[1] > USB_SYNC_WAIT_S:
                        break                   # USB drive mode didn't come up: settle the waiting sync
                    if not self._stop and not self.busy and not self._holds:
                        fp = self._fingerprint()
                        if fp != self._last_fp:
                            self._last_fp = fp
                            self._dirty = True
                        if not self._dirty and self._shadow is not None:
                            # game files edited by hand: a slice of the library per poll (stats only, a few ms)
                            stale = originals.scan_some(self.lib)
                            if stale:
                                self._stale_games.update(stale)
                                self._dirty = True
                if self._stop:
                    return
                if reclaim is not None:
                    self._working = True
            if reclaim is not None:
                try:
                    self._reclaim_once(*reclaim)
                finally:
                    self._working = False
                continue
            with self._lock:
                if self.busy or self._holds:
                    self._cv.wait(0.2)
                    continue
                fs = self._fs
                connecting = getattr(self, "_connect_pending", False)
                usb_attach = getattr(self, "_usb_attach", False)
                journal, self._journal = self._journal, []
                verify, full = self._want_verify, self._verify_full
                self._working = True
            try:
                self._work(fs, connecting, usb_attach, journal, verify, full)
            except Exception as e:  # noqa: BLE001 - the worker must survive anything; the plan stays as it was
                import traceback
                print(f"pending: {e!r}", file=sys.stderr)
                traceback.print_exc()
                with self._lock:
                    gone = self._gone(fs)
                    if not gone:
                        self._dirty = False
                        self._want_verify = False
                        self._connect_pending = False
                self._set_progress(Progress(Phase.IDLE, 0.0, ""))
                if fs is not None and not gone and (verify or connecting or usb_attach or journal) and \
                        isinstance(e, (OSError, PSPURPError)):
                    self._tell_check_failed(e)
            finally:
                with self._lock:
                    self._working = False
                    self._cv.notify_all()       # a sync waiting for this round (_wait_worker) starts now

    def _work(self, fs, connecting: bool, usb_attach: bool, journal: list, verify: bool, full: bool) -> None:
        space_drop, unexplained = 0, False
        with self._lock:
            if fs is None and self._fs is None:      # gone before this round: nothing to look at until the next connect
                self._connect_pending = self._usb_attach = self._hello_changed = self._want_verify = False
        if usb_attach and fs is not None:
            cid = self._card_id_or_retry(fs, "_usb_attach")
            with self._lock:
                if self._gone(fs):
                    return
                self._attach(cid or "usb")
                self._usb_attach = False
                card_times.set_zone(fs, self._shadow)
        hello = self._conn.hello
        if connecting and fs is not None and self._id_due:
            # no id in the first hello: the card's id file says which shadow is ours
            cid = self._card_id_or_retry(fs, "_connect_pending")
            with self._lock:
                if self._gone(fs):
                    return
                self._attach(cid or "default")
                self._id_due = False
                hello = self._conn.hello
                card_times.set_zone(fs, self._shadow, hello)
        with self._lock:
            if self._gone(fs):
                return
            sh = self._shadow
        if sh is None:
            with self._lock:
                self._dirty = False
                self._hello_changed = False
                self._connect_pending = False
                self._want_verify = False
            return
        if self._move_request is not None and self._run_install_move(fs):
            verify, full = True, True           # every path in PSPURP's folder changed: read the card again
        if self._storage_request is not None and self._run_storage_move(fs):
            verify, full = True, True           # (the app switches to the other drive: "moved")
        if fs is not None and (connecting or usb_attach) and \
                (not sh.trusted or time.time() - sh.verified_ts > VERIFY_EVERY_S):
            verify = full = True       # (trusted: shadows from builds whose check took a read error for "empty")
        if fs is not None and journal and not verify:
            for j in journal:
                try:
                    known = sh.apply_journal(fs, j, hello.card_id if hello else "")
                except (OSError, PSPURPError) as e:
                    print(f"pending: reading what changed on the PSP: {e!r}", file=sys.stderr)
                    known = False
                if not known:
                    verify = full = True   # history lost: read the whole card (the plan below stays usable)
                    break
        if fs is not None and not verify and (sh.meta.get("reread") or connecting and sh.unread):
            # a sync stopped before it wrote anything: the folders its shadow run touched, before planning
            self._set_progress(Progress(Phase.VERIFYING, 0.0, "Checking the memory stick…"))
            try:
                sh.reread_deferred(fs)
            except (OSError, PSPURPError, Cancelled) as e:
                print(f"pending: re-read after a stopped sync: {e!r}", file=sys.stderr)
                sh.mark_needs_verify()
                with self._lock:
                    self._want_verify = True
            with self._lock:
                self._dirty = True
            self._set_progress(Progress(Phase.IDLE, 0.0, ""))
        if fs is not None and (connecting or self._hello_changed) and not verify:
            self._hello_changed = False
            try:
                sh.refresh_real(fs) if connecting else None
                if sh.check_pending(fs):
                    with self._lock:
                        self._dirty = True
            except (OSError, PSPURPError) as e:
                print(f"pending: re-read after the launcher's update: {e}", file=sys.stderr)
                sh.mark_needs_verify()
        if fs is not None and connecting:
            space_drop, unexplained = self._space_drop(sh, fs, hello, journal)
            # instant plan on connect: journal applied above, plan now; the full check follows in the background
            if hello is not None and hello.free_bytes is not None:
                sh.meta["free"], sh.meta["total"] = hello.free_bytes, hello.total_bytes
            with self._lock:
                if self._gone(fs):
                    return
                self._connect_pending = False
            if fs.kind == "link" and hasattr(fs, "get_clock"):
                from . import psp_clock
                try:
                    self.clock = psp_clock.check(fs, hello, self.settings)
                except Exception as e:  # noqa: BLE001 - a clock problem never stops the sync side
                    print(f"pending: clock check: {e!r}", file=sys.stderr)
                self.on_change("clock")
            if sh.trusted:
                self._replan(force=True)
        if fs is not None and (connecting or usb_attach) and not verify and sh.trusted:
            try:
                if sh.find_unlisted(fs):
                    with self._lock:
                        self._dirty = True
            except (OSError, PSPURPError) as e:
                print(f"pending: looking for games the last check missed: {e}", file=sys.stderr)
        if fs is not None and verify:
            self._set_progress(Progress(Phase.VERIFYING, 0.0, "Checking the memory stick…"))
            try:
                try:
                    sh.check(fs) if full else sh.verify(fs, full=False)
                except (OSError, PSPURPError) as e:
                    if not isinstance(e, Cancelled):
                        sh.mark_needs_verify()     # still due: at the next connect, or first thing of the next sync
                    raise
                self._check_done()
                if full:
                    # the game-file check rides on every full card read (quiet if fine)
                    self._run_health(sh, fs, space_drop, unexplained)
                    space_drop = 0
                if hello is not None and (hello.journal_seq or hello.journal_id):
                    sh.set_journal_seq(hello.journal_seq, hello.card_id, hello.journal_id)
                if full:
                    self._mark_space(sh, fs)
                if fs.kind == "usb-storage":
                    free = fs.free_bytes()
                    if free is not None:
                        sh.meta["free"] = free
                    with self._lock:
                        self._usb_clean = not self._want_verify_again
                        self._want_verify_again = False
            except Cancelled:
                pass
            with self._lock:
                self._want_verify = self._want_verify and self._gone(fs)
                self._dirty = True
            self._set_progress(Progress(Phase.IDLE, 0.0, ""))
        if fs is not None and space_drop:
            self._run_health(sh, fs, space_drop, unexplained)   # lost space? (one listing; warns only if so)
        self._note_unread()
        with self._lock:
            dirty = self._dirty
        if dirty:
            self._replan()
        if self._usb_sync is not None and fs is None and time.time() - self._usb_sync[1] > USB_SYNC_WAIT_S:
            self._usb_sync = None                  # the PSP went away: nothing was written, Sync again later
            self._set_progress(Progress(Phase.IDLE, 1.0, "The PSP didn't come up as a USB drive. Sync again."))
        if self._usb_sync is not None and fs is not None:
            keys, asked, card = self._usb_sync
            if self.card_key() != card:
                self._usb_sync = None              # another stick came up than the one Sync was pressed for
                self._set_progress(Progress(Phase.IDLE, 1.0, OTHER_CARD))
            elif fs.kind == "usb-storage" and self._plan is not None and sh.trusted and not self.busy:
                self._usb_sync = None
                if self.sync(keys, via_usb=False):
                    self._usb_sync_eject = True
            elif fs.kind == "link" and time.time() - asked > USB_SYNC_WAIT_S and not self.busy:
                self._usb_sync = None              # USB drive mode didn't come: the link does it after all
                print("pending: USB drive mode didn't come up; syncing over the link", file=sys.stderr)
                self.sync(keys, via_usb=False)
            return
        if connecting and fs is not None and getattr(self.settings, "auto_sync_on_connect", False) \
                and fs.kind == "link" and self._plan is not None:
            self.sync()

    def _replan(self, force: bool = False) -> None:
        sh = self._shadow
        if sh is None or not sh.verified_ts:
            with self._lock:
                self._dirty = False
            return
        with self._lock:
            stale, self._stale_games = self._stale_games, set()
        if stale and originals.check(self.lib, sorted(stale)):
            force = True             # their file lists changed (not in the fingerprint): their builds did
        layout = self._layout()
        home = getattr(self.settings, "home_menu", None)
        remove_ids = sorted(self._remove_ids)
        key = (sh.generation, layout, home, tuple(remove_ids), self._fingerprint())
        with self._lock:
            self._dirty = False
            if not force and key == self._plan_key and self._plan is not None:
                return
        if self._plan is None:
            self._set_progress(Progress(Phase.PLANNING, 0.0, "Getting the sync ready…"))
            if not getattr(self, "on_psp", None):
                try:
                    self._compute_on_psp()    # the PSP's games show at once, not only after the (maybe long) plan
                except Exception as e:  # noqa: BLE001 - only a preview: the plan lists them again
                    print(f"pending: games on the PSP: {e!r}", file=sys.stderr)
        t0 = time.monotonic()
        # card copies first (AGS: packing and audio conversion can take minutes after a format change), outside the
        # shadow lock and with progress; the plan then finds them made
        from . import perf, sync as _sync
        try:
            with perf.span("plan-copies"):
                _sync.prepare_card_copies(self.lib, progress=lambda f, msg: self._set_progress(
                    Progress(Phase.PLANNING, f, f"Getting the sync ready: {msg}" if msg else "Getting the sync ready…")))
        except Exception as e:  # noqa: BLE001 - best effort: the plan makes them again and reports a real problem
            print(f"pending: card copies: {e!r}", file=sys.stderr)
        free = total = None
        h = self._conn.hello
        if h is not None and h.free_bytes is not None:
            free, total = h.free_bytes, h.total_bytes
        elif self._conn.state == ConnState.USB_STORAGE and self._fs is not None:
            free = self._fs.free_bytes()
        elif sh.meta.get("free") is not None:
            free, total = sh.meta.get("free"), sh.meta.get("total")
        if free is not None:
            free += sh.trash_bytes()     # trashed folders: freed in the background (or first, when a write needs it)
        try:
            with plancache.planning_pass(), perf.span("plan-core", files=len(sh.entries)):
                p = sync_core.plan(self.lib, sh, layout, free, total, remove_ids, home_menu=home)
        except (OSError, PSPURPError) as e:
            changed = self._fingerprint() != key[-1]
            print(f"pending: plan failed: {e}" + (" (the library changed meanwhile: planning again)" if changed else ""),
                  file=sys.stderr)
            with self._lock:
                self.plan_error = "" if changed else str(e)
            self.on_change("items")
            self._set_progress(Progress(Phase.IDLE, 0.0, ""))
            if changed:           # a game came or went while planning: the next pass sees the library as it is now
                with self._lock:
                    self._dirty = True
            return
        if not getattr(self, "_rechecking", False) and self._check_new_targets(sh, p, layout):
            self._rechecking = True          # a "new" game is on the card already (copied out of band): re-read it
            try:
                return self._replan(force=True)
            finally:
                self._rechecking = False
        self.plan_seconds = time.monotonic() - t0
        with self._lock:
            if self._shadow is not sh:           # another stick came up while planning: that plan is not for it
                self._dirty = True
                return
            self._plan, self._plan_key = p, key
            self._last_fp = key[-1]
            self.plan_error = ""
        with perf.span("on-psp"):
            self._compute_on_psp()
        self._set_progress(Progress(Phase.IDLE, 0.0, ""))
        self.on_change("items")

    # ---- plan -> items -------------------------------------------------------------------------------------
    def _doubtful(self, it) -> str:
        """A new game the check says may not work / won't run: listed, never pre-ticked."""
        if not it.game_id or it.game_id not in self.lib:
            return ""
        rec = self.lib.get(it.game_id)
        if rec.system != "renpy":
            return ""
        try:
            from .systems import renpy as R
            return R.doubtful(self.lib.game_dir(rec.id))
        except Exception:  # noqa: BLE001
            return ""

    def _old_build(self, it) -> str:
        """A game whose library copy an older PSPURP made (systems' ``build_state``): "too-old" (the PSP won't start
        it) / "outdated" / "" (current). Such a game is listed but never pre-ticked: Rebuild it first."""
        if not it.game_id or it.game_id not in self.lib:
            return ""
        rec = self.lib.get(it.game_id)
        from .systems.base import build_state_of
        return build_state_of(rec, self.lib.game_dir(rec.id))

    @staticmethod
    def _copies_game(it) -> bool:
        """The item writes files of the game (not only its title, cover or controls: the PSP has this build already)."""
        cg = it.card_game
        return bool(it.game_files or it.whole_game or cg is None or cg.removed)

    def _base_selection(self, p: twoway.TwoWayPlan) -> Selection:
        sel = Selection.proposed(p)
        for it in p.items:
            if it.game_action == Direction.TO_PSP and (it.card_game is None or it.card_game.removed) \
                    and self._doubtful(it):
                sel.games[it.key] = False
            if it.game_action == Direction.TO_PSP and self._old_build(it) and self._copies_game(it):
                sel.games[it.key] = False
        for it in p.items:
            if self._is_removed_game(it):
                sel.games[it.key] = False      # a game deleted from the library is never re-imported unasked
        return sel

    @staticmethod
    def _is_removed_game(it: twoway.SyncItem) -> bool:
        cg = it.card_game
        return it.game_id == "" and cg is not None and cg.managed and it.game_action == Direction.TO_PC

    def _check_new_targets(self, sh, p: twoway.TwoWayPlan, layout: Layout, fresh: bool = False) -> bool:
        """Games the plan would copy whole: is their folder on the card after all (another tool or process copied
        them)? One pipelined stat for all; when one is there, that folder is read back into the shadow. True: re-plan.
        Replans reuse the "missing" answers until the shadow changes; ``fresh`` (right before a sync) asks again."""
        with self._lock:              # (another PSP may have come up while the plan was made: not this one's card)
            fs = self._fs if self._shadow is sh and self._card_known() else None
        if fs is None:
            return False
        from . import pspurp as base, sync
        found, dests = [], []
        for it in p.items:
            if it.game_action != Direction.TO_PSP or (it.card_game is not None and not it.card_game.removed):
                continue
            if not it.game_id or it.game_id not in self.lib:
                continue
            rec = self.lib.get(it.game_id)
            try:
                gl = sync.game_layout(rec, layout)
            except Exception:  # noqa: BLE001
                continue
            dest = (f"{card_rel(str(base.card_dir(sh.card_root).relative_to(sh.card_root)))}/games/{base.card_id(rec.id)}"
                    if gl == Layout.PSPURP
                    else f"PSP/GAME/{rec.folder}")
            dests.append(dest)
        if not dests:
            return False
        # "missing" answers hold until the shadow changes (a re-read / sync bumps its generation)
        key = (id(sh), sh.generation)
        if fresh or getattr(self, "_missing_key", None) != key:
            self._missing_key, self._missing = key, set()
        ask = [d for d in dests if d not in self._missing]
        if ask:                       # the shadow knows a folder: the plan is right about it
            depths = {d.count("/") + 1 for d in ask}
            known = {"/".join(parts[:k]) for r in sh.entries for parts in (r.split("/"),) for k in depths
                     if len(parts) > k}
            ask = [d for d in ask if d not in known]
        if ask:
            many = getattr(fs, "stat_many", None)
            try:
                if many is not None:        # one pipelined request for every folder
                    got = many([d + "/pspurp.json" for d in ask])
                    found = [d for d in ask if got.get(d + "/pspurp.json") is not None]
                else:
                    for d in ask:
                        if fs.stat(d + "/pspurp.json") is not None:
                            found.append(d)
            except (OSError, PSPURPError) as e:
                return self._targets_unknown(sh, e, fresh)
            self._missing.update(d for d in ask if d not in found)
        if not found:
            return False
        try:
            sh.verify(fs, found, full=False)
        except (OSError, PSPURPError) as e:
            return self._targets_unknown(sh, e, fresh)
        return True

    def _targets_unknown(self, sh, e: Exception, fresh: bool) -> bool:
        """Whether a "new" game is on the card already couldn't be read: no sync writes over it unseen (saves!)."""
        print(f"pending: looking for the new games on the card: {e}", file=sys.stderr)
        sh.mark_needs_verify()
        if fresh:
            raise PSPURPError(check_failed_text(e)) from e
        return False

    def _room_unticks(self, p: twoway.TwoWayPlan, sel: Selection) -> list:
        """Proposed (not hand-ticked) new games / updates to leave out so the stick keeps ROOM_LEFT free: the
        biggest first (the fewest left out), then the ones that still fit go back in, smallest first (a 44 KB
        game is never left out because a 58 MB one didn't fit). Each comes with why: "nofit" (it doesn't fit
        even alone), "together" (not with the other ticked games), "reserve" (it fits, but would eat into the
        room kept free for saves)."""
        if not self._known_free() or not p.free_bytes:
            return []
        free = p.free_bytes
        saves = twoway.saves_to_psp_bytes(p, sel)        # the same for every trial below (only game ticks change)
        if twoway.selected_bytes(p, sel, saves) + ROOM_LEFT <= free:
            return []
        out = []
        cands = sorted((it for it in p.items if sel.game_on(it) and it.game_action == Direction.TO_PSP
                        and f"game:{it.key}" not in self._overrides), key=lambda it: it.space_needed, reverse=True)
        for it in cands:
            sel.games[it.key] = False
            out.append(it)
            if twoway.selected_bytes(p, sel, saves) + ROOM_LEFT <= free:
                break
        now = twoway.selected_bytes(p, sel, saves)
        for it in sorted(out, key=lambda it: it.space_needed):
            sel.games[it.key] = True
            with_it = twoway.selected_bytes(p, sel, saves)
            if with_it + ROOM_LEFT <= free or (not it.space_needed and with_it <= now):
                out.remove(it)               # fits after all, or takes no room (a new title): leaving it out helps nobody
                now = with_it
            else:
                sel.games[it.key] = False
        from .sync import SPACE_MARGIN
        cand_keys = {c.key for c in cands}

        def need(on: set) -> int:
            """What the stick needs with these candidates ticked (the hand-ticked / other items as they are)."""
            trial = Selection(dict(sel.games), dict(sel.saves), dict(sel.remove))
            for k in cand_keys:
                trial.games[k] = k in on
            return twoway.selected_bytes(p, trial, saves)
        kept = {k for k in cand_keys if sel.games.get(k)}
        now, bare = need(kept), need(set())
        why = {}
        for it in out:
            # (kind, what it adds, what the rest of the sync takes): the note's numbers are the verdict's
            alone, with_it = need({it.key}), need(kept | {it.key})
            if alone + SPACE_MARGIN > free:
                why[it.key] = ("nofit", alone - bare, bare)
            elif with_it + SPACE_MARGIN > free:
                why[it.key] = ("together", with_it - now, now)
            else:
                why[it.key] = ("reserve", with_it - now, now)
        self._space_why = why
        return out

    def _selection(self, p: twoway.TwoWayPlan) -> Selection:
        sel = self._base_selection(p)
        self._space_why = {}
        self._space_unticked = {it.key for it in self._room_unticks(p, self._apply_overrides(p, sel))}
        return sel

    def _space_note(self, p: twoway.TwoWayPlan, key: str) -> str:
        """Why a proposed game was left out for space, in numbers (the row's detail)."""
        from .report import human_size
        from .sync import SPACE_MARGIN
        if key not in getattr(self, "_space_unticked", ()):
            return ""
        kind, need, rest = getattr(self, "_space_why", {}).get(key, ("reserve", 0, 0))
        free = human_size(p.free_bytes)
        left = human_size(max(0, p.free_bytes - SPACE_MARGIN - rest))   # what's there for it, as the check counts
        less = ("the rest of this sync and " if rest > 0 else "") + f"{human_size(SPACE_MARGIN)} kept spare"
        needs = f"it needs {human_size(need)}"
        it = next((x for x in p.items if x.key == key), None)
        part = next((x for x in p.runtime_parts if it is not None and it.runtime_need and x.need == it.runtime_need),
                    None)
        if part is not None and need > it.space_needed + part.bytes // 2:
            needs += f" with the {part.label} it brings"      # a 174-byte game that needs a 2 MB player
        if kind == "nofit":
            return (f" Doesn't fit: {needs}, there's {left} for it ({free} free, less {less}). "
                    "Make room first: remove a game under On the PSP, or other files with Make room on the "
                    "stick… under Memory stick.")
        if kind == "together":
            return (f" Left out: {needs}, there's {left} left with the other ticked games ({free} free, less "
                    f"{human_size(SPACE_MARGIN)} kept spare). Untick one to make room.")
        return f" Left out to keep {human_size(ROOM_LEFT)} free for saves: {needs}. Tick it to copy anyway."

    def _apply_overrides(self, p: twoway.TwoWayPlan, sel: Selection) -> Selection:
        """His ticks on top of the proposal. A tick that puts saves on the PSP which aren't proposed (another PSP's)
        counts only for the very offer it was made on."""
        refused = {i.key for i in p.items if i.refused}      # (an earlier tick counts again once it is rebuilt)
        mine = self._mine()
        for k, on in mine.ticks.items():
            kind, _, key = k.partition(":")
            if kind == "game" or kind == "import":
                sel.games[key] = on and key not in refused
            elif kind == "save":
                it = next((i for i in p.items if i.key == key), None)
                if it is not None and not on:
                    sel.saves[key] = None
                elif it is not None and (it.proposed_save_dir() == it.save_action or mine.offers.get(k) == _offer(it)):
                    sel.saves[key] = it.save_action
            elif kind == "drop":
                sel.remove[key] = on
        return sel

    def _protected(self) -> tuple:
        return self._conn.running.protected if self._conn.state == ConnState.LINK else ()

    def _blocked(self, it: twoway.SyncItem) -> str:
        prot = self._protected()
        if prot and self._shadow is not None and sync_core.touches(self._shadow, it, prot):
            return "Running on the PSP now: it syncs after you quit the game."
        return ""

    def _runnable(self, p: twoway.TwoWayPlan, sel: Selection) -> Selection:
        """The selection minus what the running game blocks (and the games being removed)."""
        out = Selection(dict(sel.games), dict(sel.saves), dict(sel.remove))
        removing = set(self._removals)
        for it in p.items:
            if it.save_action == Direction.TO_PSP and (it.card_game is None or it.card_game.removed) \
                    and not out.games.get(it.key):
                out.saves[it.key] = None      # the game isn't copied this time: its saves have nowhere to go
            if removing and self._shadow is not None and set(sync_core.item_dirs(self._shadow, it)) & removing:
                out.games[it.key] = False
                out.saves[it.key] = None if it.save_action != Direction.TO_PC else out.saves.get(it.key)
                out.remove[it.key] = False
            if self._blocked(it):
                out.games[it.key] = False
                out.saves[it.key] = None
                out.remove[it.key] = False
        return out

    def _items(self, p: twoway.TwoWayPlan, sel: Selection) -> list[PendingItem]:
        out: list[PendingItem] = []
        for it in p.items:
            blocked = self._blocked(it)
            base = dict(title=it.title, subtitle=it.subtitle, game_id=it.game_id, icon_path=it.icon_path,
                        icon_png=it.icon_png, blocked=blocked)
            if it.game_action == Direction.TO_PSP and it.pc_only and (it.card_game is None or it.card_game.removed):
                pass                  # "Keep on PC only" (or removed from the PSP here): not offered as a new game
            elif it.game_action == Direction.TO_PSP:
                cg = it.card_game
                group = Group.NEW if (cg is None or cg.removed) else Group.UPDATES
                on = sel.game_on(it)
                room = self._space_note(p, it.key)
                why = self._doubtful(it) if group == Group.NEW else ""
                old = self._old_build(it)
                if old:
                    from .systems import renpy as R
                    room += f" {R.build_note(old)}."
                    if self._copies_game(it):
                        room += " Not ticked: press Rebuild first (or tick it to copy anyway)."
                elif why:
                    room += f" Not ticked: its check says it {why} (tick it to copy anyway)."
                what = it.game_detail() or it.game_label
                if room and what and not what.endswith((".", "!", "?")):
                    what += "."            # "Copy whole game · 174 bytes. Left out to keep …"
                if it.refused:
                    what, room = "", f"Not copied: {it.refused}"      # (not "Update on the PSP … Not copied")
                out.append(PendingItem(f"game:{it.key}", group, detail=what + room,
                                       bytes=it.game_bytes, files=it.game_files, selected=on,
                                       net_bytes=it.game_net_bytes, headroom=it.game_headroom,
                                       deferred=bool(blocked) and on, rebuild=old, can_toggle=not it.refused, **base))
            elif it.game_action == Direction.TO_PC:
                if self._is_removed_game(it):
                    gid = str(it.card_game.game_id)
                    out.append(PendingItem(f"remove:{gid}", Group.REMOVED, detail="Removed from the library: "
                                           "tick to remove it from the PSP too (saves stay)",
                                           bytes=it.game_bytes, selected=False, **base))
                else:
                    on = sel.game_on(it)
                    out.append(PendingItem(f"import:{it.key}", Group.FROM_PSP, detail=it.game_label,
                                           bytes=it.game_bytes, selected=on, deferred=bool(blocked) and on, **base))
            if it.save_action == Direction.TO_PSP and (it.card_game is None or it.card_game.removed) \
                    and not sel.game_on(it):
                pass              # PC saves for a game that isn't (and isn't going) on the PSP: nothing to offer
            elif it.save_action is not None and not it.saves_with_game:
                d = sel.save_dir(it)
                group = Group.SAVES_FROM_PSP if it.save_action == Direction.TO_PC else Group.SAVES_TO_PSP
                side = it.psp_saves if it.save_action == Direction.TO_PC else it.pc_saves
                size = 0
                try:
                    size = sum(f.stat().st_size for f in side.files) if side is not None else 0
                except OSError:
                    pass
                on = d == it.save_action
                out.append(PendingItem(f"save:{it.key}", group, detail=it.save_note(), bytes=size,
                                       files=side.count if side is not None else 0, selected=on,
                                       deferred=bool(blocked) and on, clash=it.save_clash, asked=it.save_ask, **base))
            if it.can_remove:
                on = sel.remove_on(it)
                out.append(PendingItem(f"drop:{it.key}", Group.REMOVED, detail="Kept on the PC only: tick to remove "
                                       "it from the PSP (saves stay)", bytes=it.remove_bytes, selected=on,
                                       deferred=bool(blocked) and on, **base))
        removing = set(self._removals)
        if removing and self._shadow is not None:
            def folder(it) -> str:
                d = sync_core.item_dirs(self._shadow, it)
                return d[0] if d else ""
            gone = {i.key for i in p.items if folder(i) in removing}
            out = [o for o in out if o.key.split(":", 1)[-1] not in gone and
                   not (o.key.startswith("remove:") and any(g.game_id == o.key[7:] and g.key in removing
                                                            for g in self.on_psp))]
            by_key = {g.key: g for g in self.on_psp}
            for rel, keep in self._removals.items():
                g = by_key.get(rel)
                title = g.title if g else rel.rsplit("/", 1)[-1]
                on = self._overrides.get(f"psprm:{rel}", True)
                out.append(PendingItem(f"psprm:{rel}", Group.REMOVED, title,
                                       detail="Removed from the PSP at this sync. " + (g.removal_note(keep) if g else ""),
                                       subtitle=g.system if g else "", game_id=g.game_id if g else "",
                                       bytes=g.size_bytes if g else 0, selected=on,
                                       icon_png=g.icon_png if g else b"", icon_path=g.icon_path if g else None))
        for cg in p.remove:
            out.append(PendingItem(f"remove:{cg.game_id}", Group.REMOVED, cg.title,
                                   detail="Removed from the PSP at this sync (saves stay)", game_id="",
                                   selected=True))
        label = twoway.runtime_label_for(p, sel)
        if label:
            # only what the ticked games bring: a player for games left out isn't counted (or written)
            parts = twoway.runtime_parts_for(p, sel)
            out.append(PendingItem("players", Group.PLAYERS, "Players & launcher", detail=label,
                                   bytes=twoway.runtime_bytes_for(p, sel),
                                   files=sum(x.files for x in parts), selected=True, can_toggle=False))
        return out

    # ---- running -------------------------------------------------------------------------------------------
    def _wait_worker(self, cancel: CancelToken) -> None:
        """The background worker may be planning, staging card copies or reading the stick right now: the sync
        waits for that round to end, so no replan runs next to it (and the worker starts no new round while the
        sync thread is alive: ``busy``). Also a reclaim step or a verify: both use the one link session and the
        shadow."""
        with self._lock:
            if not self._working:
                return
            self._set_progress(Progress(Phase.SYNCING, 0.0, "Waiting for the sync plan to be ready…"))
            while self._working and not self._stop:
                cancel.check()
                self._cv.wait(0.1)
        cancel.check()
        self._set_progress(Progress(Phase.SYNCING, 0.0, "Starting…"))   # the worker's round ended on Idle

    def _run_sync(self, keys: Optional[set], cancel: CancelToken, card: Optional[str] = None) -> None:
        """``card``: the memory stick it was started for (card_key); another one that is there by now gets nothing."""
        out = SyncOutcome(started_at=time.time())
        fs, running, sh = None, None, None
        mine = self._mine(card)
        try:
            self._wait_worker(cancel)
            with self._lock:
                fs, sh = self._fs, self._shadow
                if fs is not None and not self._card_known():
                    raise PSPURPError(CARD_UNKNOWN)
                if fs is not None and sh is not None and card not in (None, self.card_key()):
                    raise PSPURPError(OTHER_CARD)
                running = self._conn.running if self._conn.state == ConnState.LINK else None
            if fs is None:
                raise PSPURPError("The PSP isn't connected.")
            if sh is None:
                raise PSPURPError("The memory stick hasn't been read yet. Use “Check the memory stick”, then sync.")
            if not sh.trusted:
                self._set_progress(Progress(Phase.SYNCING, 0.0, "Checking the memory stick…"))
                try:
                    sh.check(fs)
                except Cancelled:
                    raise
                except (OSError, PSPURPError) as e:
                    raise PSPURPError(check_failed_text(e)) from e
                self._check_done()
                with self._lock:
                    self._want_verify = False
            if cancel.cancelled:
                raise Cancelled()
            self._set_progress(Progress(Phase.SYNCING, 0.0, "Preparing…"))
            # a stopped sync's folders not read back yet, files that couldn't be read: before the plan
            reread = sh.reread_deferred(fs)
            reread = sh.find_unlisted(fs) or reread      # (games an earlier listing left out)
            # every game's files against its list (a hand edit since the worker last looked is sent now), then
            # the plan: a no-op when nothing changed since the last background plan
            hand = originals.check(self.lib, cancel=cancel)
            stuck = bool(getattr(self._plan, "left_out", None))       # a game left out: maybe it can go now
            self._replan(force=bool(reread or hand or stuck))
            if cancel.cancelled:     # Stop pressed while the plan was brought up to date: nothing was written
                raise Cancelled()
            p0 = self._plan
            if p0 is not None and self._check_new_targets(sh, p0, self._layout(), fresh=True):
                self._replan(force=True)     # a "new" game turned out to be on the card already
            with self._lock:
                p = self._plan
                if self._shadow is not sh:
                    raise PSPURPError(OTHER_CARD)
                if p is None:
                    raise PSPURPError("Nothing to sync yet.")
                sel = self._runnable(p, self._selection(p))
                listed = self._items(p, self._selection(p))
                blocked_keys = {i.key for i in listed if i.deferred}
                out.keys = [i.key for i in listed if i.selected and not i.blocked and (keys is None or i.key in keys)]
                if keys is not None:
                    sel = _only(p, sel, keys)
                # saves he had picked, none of which got there: unticked now, so he has thought better of it
                save_pushes.forget(self.lib, save_origin.card_of(sh.card_root), [
                    i.game_id for i in p.items if i.save_missing and (i.save_clash or i.psp_saves is None)
                    and mine.ticks.get(f"save:{i.key}") is False and (keys is None or f"save:{i.key}" in keys)])
                removals = {rel: keep for rel, keep in mine.removals.items()
                            if mine.ticks.get(f"psprm:{rel}", True)
                            and (keys is None or f"psprm:{rel}" in keys)}
                prot = [x.lower() for x in self._protected()]
                held = [r for r in removals if any(r.lower() == x or r.lower().startswith(x + "/") for x in prot)]
                for r in held:
                    removals.pop(r)          # the running game's folder: removed after it quits
            self.item_progress = {}
            res = sync_core.run(self.lib, sh, fs, p, sel, running, self._progress_fn, cancel,
                                home_menu=getattr(self.settings, "home_menu", None), layout=self._layout(),
                                label=fs.label, on_item=self._item_fn,
                                extra=self._removal_fn(sh, removals, mine) if removals else None,
                                on_stats=self._stats_fn, defer_reread=True, removing=list(removals))
            out.stats = res.stats
            out.done = list(res.two_way.done)
            out.failed = res.failed
            if removals:      # stopped before the card was written: no removal happened, whatever the shadow says
                # after done/failed are set: its "removed" lines and failures were overwritten before
                self._finish_removals(sh, removals, {} if res.deferred else (res.extra or {}), out, mine)
            out.cancelled = res.cancelled
            out.deferred = sorted(blocked_keys)
            out.written = len(res.replay.written)
            for rel, msg in sorted(res.replay.failed.items()):
                print(f"sync: not written: {rel}: {msg}", file=sys.stderr)
            out.failed_files = {rel: failed_file_reason(msg) for rel, msg in sorted(res.replay.failed.items())}
            if res.replay.failed and not res.replay.error:
                titles = {i.key: i.title for i in listed if i.key in out.keys}
                per = _failed_per_item(sh, out.failed_files, titles, res.file_keys)
                for t, msg in per.items():
                    if t is not None:
                        out.failed.setdefault(t, msg)   # the item that didn't make it, with its own reason
                if None in per:                         # files of no ticked item (or all of them unknown)
                    out.failed["PSP"] = out.failed.get("PSP", "") + f" ({per[None]})"
                else:
                    out.failed.pop("PSP", None)         # each failed file is told on its item's row
            with self._lock:
                mine.deferred = set(blocked_keys)
                # a finished sync goes back to the default ticks; a stopped one keeps the user's ticks / unticks
                # (and removals) for the next Sync (Street 2026-12-11: a ticked game left out by the space reserve
                # was not copied by the Sync after a Stop)
                if not res.cancelled:
                    mine.ticks = {k: v for k, v in mine.ticks.items() if k in blocked_keys}
                    mine.offers = {k: v for k, v in mine.offers.items() if k in blocked_keys}
                    mine.remove_ids.clear()
        except Cancelled:
            out.cancelled = True
        except (OSError, PSPURPError) as e:
            out.failed["Sync"] = str(e) if isinstance(e, PSPURPError) else \
                "Writing to the PSP failed. Is it still connected?"
        except Exception as e:  # noqa: BLE001 - a bug must still end the sync (and be visible)
            import traceback
            traceback.print_exc()
            out.failed["Sync"] = f"The sync stopped on an error ({e!r}). Sync again; if it keeps failing, tell us."
        out.finished_at = time.time()
        if out.cancelled:
            out.stop_reason = self._stop_reason      # stopped by itself (battery), not by Stop
        self.last_outcome = out
        if fs is not None and sh is not None:
            self._mark_space(sh, fs)            # the next connect compares its free space with this
        hook = self.on_after_sync
        if hook is not None and fs is not None and fs.kind == "link":
            try:
                hook(out, out.written, running or Running())
            except Exception as e:  # noqa: BLE001 - glue problems never fail the sync
                print(f"pending: after-sync hook: {e!r}", file=sys.stderr)
        with self._lock:
            self._dirty = True
            self._plan_key = ()
            self._check_if_ahead(sh)
            self._cv.notify_all()
        self._set_progress(Progress(Phase.IDLE, 1.0, "Sync stopped: the PSP's battery is low." if out.stop_reason
                                    else "Sync cancelled." if out.cancelled else "Sync finished."))
        self.on_change("result")
        self.on_change("items")
        if self._usb_sync_eject:
            self._usb_sync_eject = False
            if fs is not None and fs.kind == "usb-storage":
                self.on_change("want-eject")     # the PSP goes back to the link

    def _removal_fn(self, sh, removals: dict, mine: _Choices):
        """Runs inside the sync (on the shadow, same replay): delete each folder by the Manage rules."""
        def run(root: Path) -> dict:
            from . import manage, sync
            games = {}
            for cg in sync.scan_all_games(root):
                try:
                    games[sh.rel_of(cg.path)] = cg
                except ValueError:
                    pass
            out = {}
            for rel, keep in removals.items():
                cg = games.get(rel)
                if cg is None:
                    out[rel] = "It isn't on the PSP any more."
                    continue
                why = unread.why(sh, [cg.path], cg.saves())
                if why:                       # (its saves couldn't be backed up first)
                    out[rel] = why
                    continue
                if cg.game_id == "" and rel in {g.key for g in self.on_psp}:
                    cg.game_id = next((g.game_id for g in self.on_psp if g.key == rel), "")
                try:
                    manage.delete_card_game(cg, root, self.lib, backup_saves=True, keep_saves=keep, told=mine.told.get(rel))
                    out[rel] = ""
                except manage.MoreSaves as e:        # his answer was to another question: he is asked again
                    out[rel] = str(e)
                    with self._lock:
                        mine.removals.pop(rel, None)
                        mine.ticks.pop(f"psprm:{rel}", None)
                except (OSError, PSPURPError) as e:
                    out[rel] = str(e) if isinstance(e, PSPURPError) else "It couldn't be removed."
            return out
        return run

    def _finish_removals(self, sh, removals: dict, results: dict, out: "SyncOutcome", mine: _Choices) -> None:
        """Removals count only when the card confirms them (the shadow after the replay + re-read): the folder is
        gone, or with its saves kept, no game is left in it (only saves and a "removed" manifest)."""
        from . import sync
        titles = {g.key: g for g in self.on_psp}
        for rel, keep in removals.items():
            g = titles.get(rel)
            title = g.title if g else rel.rsplit("/", 1)[-1]
            err = results.get(rel, "The sync stopped before it.")
            if not err and sync.game_left_in(sh.path(rel), sh.card_root):
                err = "It is still on the PSP."          # the card (re-read after the replay) says so
            if err:
                out.failed[title] = err
                continue
            kept = (g is not None and g.saves) or any(
                r.startswith(rel + "/") and r != f"{rel}/{sync.MANIFEST}" for r in sh.entries)
            out.done.append(f"“{title}” removed from the PSP" + (
                "" if not keep else " (saves kept there)" if kept else " (no saves were found there)"))
            with self._lock:
                mine.removals.pop(rel, None)
                mine.ticks.pop(f"psprm:{rel}", None)
            if g is not None and g.game_id and g.game_id in self.lib:
                rec = self.lib.get(g.game_id)
                if getattr(rec, "psp_sync", True):
                    rec.psp_sync = False      # "Keep on PC only": the next plan doesn't copy it back
                    try:
                        self.lib.save()
                    except OSError:
                        pass

    # ---- On your PSP ---------------------------------------------------------------------------------------
    def request_removal(self, keys, keep_saves: Optional[bool] = None, card: Optional[str] = None) -> bool:
        """Queue removals (card folders from ``on_psp``): they become ticked "Removed" rows that run with Sync.
        Their saves stay on the PSP unless ``keep_saves=False`` (owner 12-13: "Also delete saves", off by default);
        deleted saves of library games are backed up to this PC first. ``card``: the card_key() he was asked about;
        False when another memory stick is there by now (nothing is queued)."""
        with self._lock:
            if card not in (None, self.card_key()):
                return False
            mine, known = self._mine(), {g.key: g.saves for g in self.on_psp}
            for k in keys:
                mine.removals[k] = True if keep_saves is None else bool(keep_saves)
                mine.ticks[f"psprm:{k}"] = True
                mine.told[k] = known.get(k, 0)
            self._refresh_on_psp_flags()
        self.on_change("items")
        self.on_change("on-psp")
        return True

    def cancel_removal(self, key: str) -> None:
        with self._lock:
            self._removals.pop(key, None)
            self._overrides.pop(f"psprm:{key}", None)
            self._refresh_on_psp_flags()
        self.on_change("items")
        self.on_change("on-psp")

    def _refresh_on_psp_flags(self) -> None:
        self.on_psp = [replace(g, removal=g.key in self._removals, removal_keep=self._removals.get(g.key, True))
                       for g in self.on_psp]

    def add_to_library(self, key: str, then_remove: bool = False, card: Optional[str] = None) -> bool:
        """Copy a game that is only on the PSP into the library (its files are fetched over the link first).
        ``then_remove``: "Move to PC": its removal (saves go with it) is queued for the next Sync. ``card``: as for
        request_removal. False: not connected / busy / another memory stick."""
        with self._lock:
            fs, sh = self._fs, self._shadow
            if fs is None or sh is None or self.busy or not self._card_known() or card not in (None, self.card_key()):
                return False
            self.card_op_error = ""
            self._card_op = threading.Thread(target=self._run_add, args=(fs, sh, key, then_remove),
                                             name="pspurp-card-op", daemon=True)
            self._set_progress(Progress(Phase.SYNCING, 0.0, "Copying from the PSP…"))
            self._card_op.start()
            return True

    @contextlib.contextmanager
    def card_session(self, message: str = "Working on the PSP…", waiting: Optional[Callable[[str], None]] = None,
                     cancel: Optional[CancelToken] = None, card: Optional[str] = None):
        """The PSP connected now (link or USB storage) for a short job of the app's own outside a sync (the Saves
        page backs up / restores one game's saves): yields a saves.LinkCard (CardFS, shadow card, the running
        game's folders). Waits for the worker's round; no sync, plan or verify starts meanwhile (``busy``); the
        plan is brought up to date after. PSPURPError when nothing is connected or a sync runs.
        While it waits (the worker may be reading the whole card: ~40 s on a Slim over WiFi) the progress says
        WAIT_FOR_PSP and ``waiting(WAIT_FOR_PSP)`` is called; then ``message``. ``cancel`` ends the wait (Cancelled)."""
        from .saves import LinkCard
        with self._lock:
            fs, sh = self._fs, self._shadow
            if fs is None or sh is None or not self._conn.connected:
                raise PSPURPError("The PSP isn't connected.")
            if self.busy:
                raise PSPURPError("Wait until the sync has finished, then try again.")
            if not self._card_known():
                raise PSPURPError(CARD_UNKNOWN)
            if card not in (None, self.card_key()):
                raise PSPURPError(OTHER_CARD)
            self._session = True
            prot = tuple(self._protected())
        try:
            with self._lock:
                if self._working and not self._stop:
                    self._set_progress(Progress(Phase.SYNCING, 0.0, WAIT_FOR_PSP))
                    if waiting is not None:
                        waiting(WAIT_FOR_PSP)
                while self._working and not self._stop:
                    if cancel is not None:
                        cancel.check()
                    self._cv.wait(0.1)
            self._set_progress(Progress(Phase.SYNCING, 0.0, message))
            if not sh.trusted:
                sh.check(fs)
                with self._lock:
                    self._want_verify = False
            yield LinkCard(fs, sh, prot)
        finally:
            with self._lock:
                self._session = False
                self._dirty = True
                self._check_if_ahead(sh)
                self._cv.notify_all()
            self._set_progress(Progress(Phase.IDLE, 0.0, ""))

    def _run_add(self, fs, sh, key: str, then_remove: bool) -> None:
        from . import importer, sync
        try:
            with sh.lock:
                # the game is read from the shadow card whatever connects the PSP (link or USB storage): its
                # files are fetched first, else only placeholders would be copied (the importer refuses them)
                sh.realize_folder(fs, key)
                cg = next((c for c in sync.scan_all_games(sh.card_root) if sh.rel_of(c.path) == key), None)
                if cg is None:
                    raise PSPURPError("That game isn't on the PSP any more.")
                sh.realize_game(fs, cg)
                why = unread.why(sh, [cg.path], cg.saves())
                if why:
                    raise PSPURPError(f"It wasn't added: {why}")
                rec = importer.import_from_card(cg, self.lib, self._progress_fn)
            if then_remove:
                self.request_removal([key], keep_saves=False, card=sh.root.name)
            self.on_change("library")
            del rec
        except (OSError, PSPURPError) as e:
            self.card_op_error = str(e) if isinstance(e, PSPURPError) else "Copying from the PSP failed."
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            self.card_op_error = f"Copying from the PSP stopped on an error ({e!r})."
        with self._lock:
            self._dirty = True
            self._cv.notify_all()
        self._set_progress(Progress(Phase.IDLE, 0.0, ""))
        self.on_change("on-psp")

    def _compute_on_psp(self) -> None:
        sh = self._shadow
        if sh is None or not sh.verified_ts:
            return
        from . import manage, systems
        try:
            with plancache.planning_pass():
                entries = manage.list_card_games(self.lib, sh.card_root, self._layout())
                from . import sync as _sync
                newer = _sync.card_status(self.lib, sh.card_root, self._layout()).newer_on_card
        except (OSError, PSPURPError) as e:
            print(f"pending: games on the PSP: {e}", file=sys.stderr)
            return
        out = []
        for e in entries:
            try:
                rel = sh.rel_of(e.card_game.path)
            except ValueError:
                continue
            if e.in_library:
                state = "synced" if e.state == sync_core.twoway.SyncState.SYNCED else "update"
            else:
                state = "hand-copied" if e.hand_copied else "only-psp"
            try:
                label = systems.get(e.card_game.system).label
            except Exception:  # noqa: BLE001
                label = ""
            icon_path = None
            if e.in_library:
                try:
                    icon_path = self.lib.icon0_path(e.game_id)
                except Exception:  # noqa: BLE001
                    icon_path = None
            note, rebuild = "Newer build on the PSP" if e.game_id in newer else "", ""
            if e.card_game.system == "renpy" and not note:     # small info file; other systems would read the card
                note, rebuild = self._card_build_note(e)
            out.append(OnPspGame(rel, e.title, label, e.size_bytes, state, e.game_id, e.saves, e.icon_png or b"",
                                 icon_path, rel in self._removals, note, rebuild,
                                 removal_keep=self._removals.get(rel, True)))
        connected = self._conn.state != ConnState.DISCONNECTED
        with self._lock:
            self.on_psp = out
            self.on_psp_as_of = time.time() if connected else float(sh.meta.get("seen") or sh.verified_ts or 0)
        self.on_change("on-psp")

    def _card_build_note(self, e) -> tuple[str, str]:
        """(note, build state) for a Ren'Py game on the stick an older PSPURP converted (its pspurp-renpy.json and,
        when the shadow holds it, its pak). When the library already has a current build, the next sync fixes it."""
        try:
            from . import systems
            from .systems.base import build_note, build_state_of
            rec = self.lib.get(e.game_id) if e.game_id and e.game_id in self.lib else None
            state = systems.get(e.card_game.system).build_state(e.card_game.path, rec)
            if not state:
                return "", ""
            if rec is not None and not build_state_of(rec, self.lib.game_dir(rec.id)):
                return ("Won't start on the PSP until the next sync copies the rebuilt version" if state == "too-old"
                        else "Sync to copy the rebuilt version"), ""
            return build_note(state), state
        except Exception:  # noqa: BLE001 - a note never breaks the list
            return "", ""

    def _item_fn(self, key: str, fraction: float) -> None:
        self.item_progress[key] = fraction
        self._throttle("item:" + key, force=fraction <= 0.0 or fraction >= 1.0)

    def _progress_fn(self, fraction: float, message: str) -> None:
        if fraction < 0:
            fraction = self._progress.fraction
        self._set_progress(Progress(Phase.SYNCING, max(0.0, min(1.0, fraction)), message or self._progress.message,
                                    self._progress.stats))

    def _stats_fn(self, st: SyncStats) -> None:
        p = self._progress
        self._set_progress(Progress(Phase.SYNCING, p.fraction, p.message, st))


_REASONS = (   # the transports' short error words → what the done summary says about a file
    ("already exists", "a file with the same name is in the way (the PSP ignores upper / lower case)"),
    ("memory stick is full", "the memory stick is full"),
    ("not enough free space", "the memory stick is full"),
    ("name too long", "its name is too long for the PSP"),
    ("i/o error", "the memory stick couldn't write it (I/O error; check the stick)"),
    ("not found", "its folder wasn't on the PSP any more"),
    ("permission denied", "the PSP refused to write it (read-only?)"),
    ("stopped part-way", "the transfer stopped part-way; the next sync finishes it"),
)


def _failed_per_item(shadow, failed_files: dict, titles: dict, file_keys: Optional[dict] = None) -> dict:
    """{item title: "N files weren't written (name: reason)"} for the ticked items the failed card files belong
    to (``file_keys``: rel -> item key as the sync planned it; else read from the shadow); files of no ticked
    item go under None. A file "not written" only because its folder-mate failed (a game folder goes on whole)
    names the folder-mate's reason."""
    from .sync_core import item_key
    by: dict = {}
    for rel, why in failed_files.items():
        k = (file_keys or {}).get(rel)
        if k is None:
            try:
                k = item_key(shadow, rel)
            except Exception:  # noqa: BLE001 - an unreadable shadow entry: report the file under the PSP
                k = ""
        by.setdefault(titles.get(k), []).append((rel, why))
    out = {}
    for t, files in by.items():
        if t is None:       # the caller tells these under "PSP": their names
            out[None] = ", ".join(r.rsplit("/", 1)[-1] for r, _w in sorted(files)[:3])
            continue
        real = [f for f in files if f[1] != "not written"]
        rel, why = (real or files)[0]
        if not real:        # only folder-mates of a file of another item: no reason of their own
            why = "its folder couldn't be put in place"
        n = len(files)
        out[t] = (f"{n} file{'s' if n != 1 else ''} weren't written ({rel.rsplit('/', 1)[-1]}: {why}). "
                  "Sync again to retry." if n != 1 else f"{rel.rsplit('/', 1)[-1]} wasn't written: {why}. "
                  "Sync again to retry.")
    return out


def failed_file_reason(msg: str) -> str:
    """Plain words for why a file wasn't written ("already exists (80010011)" → "a file with the same name …
    (80010011)"); unknown messages pass through."""
    m = (msg or "").strip() or "it couldn't be written"
    low = m.lower()
    for word, text in _REASONS:
        if word in low:
            code = m[m.rfind("("):] if m.endswith(")") and "(" in m else ""
            return f"{text} {code}".strip()
    return m


def _as_journal(j):
    from .link_state import Journal, parse_journal
    if isinstance(j, Journal):
        return j
    if isinstance(j, (str, bytes)):
        return parse_journal(j)
    j = list(j or [])
    if j and isinstance(j[0], dict):
        return parse_journal(j)
    return Journal(entries=j, seqs=[e.seq for e in j], head=max((e.seq for e in j), default=0))


def _only(p: twoway.TwoWayPlan, sel: Selection, keys: set) -> Selection:
    """``sel`` limited to the item keys in ``keys`` ("game:<k>", "save:<k>", …)."""
    out = Selection({}, {}, {})
    for it in p.items:
        if f"game:{it.key}" in keys or f"import:{it.key}" in keys:
            out.games[it.key] = sel.games.get(it.key, False)
        if f"save:{it.key}" in keys:
            out.saves[it.key] = sel.saves.get(it.key)
        if f"drop:{it.key}" in keys:
            out.remove[it.key] = sel.remove.get(it.key, False)
    return out


def card_id_of(fs: CardFS) -> str:
    """The card's id file (PSP/PSPURP/card-id.txt); made on first contact. An id file that is there but can't be read
    raises: a new id would make this a card PSPURP has never seen."""
    from .cardfs import CardFSNotFound, NOT_THERE, PushItem
    try:
        cid = fs.read_bytes(CARD_ID_REL).decode("utf-8", "replace").strip()
        if cid:
            return cid
    except (*NOT_THERE, CardFSNotFound):
        pass
    cid = uuid.uuid4().hex[:16]
    try:
        if fs.push_batch([PushItem(CARD_ID_REL, (cid + "\n").encode())]).ok:
            return cid
    except (OSError, PSPURPError):
        pass
    return ""


# ---- timed spans in the desktop log (core/perf.py) ----
from . import perf as _perf  # noqa: E402
PendingChanges._replan = _perf.timed("plan")(PendingChanges._replan)
PendingChanges._run_sync = _perf.timed("sync")(PendingChanges._run_sync)
PendingChanges._check_new_targets = _perf.timed("probe-new")(PendingChanges._check_new_targets)
PendingChanges._reclaim_once = _perf.timed("reclaim", lambda self, sh, fs: {
    "folders": len(sh.meta.get("trash") or {})})(PendingChanges._reclaim_once)
