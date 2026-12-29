"""What the PSP page shows, as one live view model: the connection, the pending changes, sync progress, history.

The page (psp_page.py) only reads this shape and calls its actions; it never touches the card itself.
``FakePspModel`` is an in-memory stand-in (tests, offscreen renders); the real one adapts core's PendingChanges
model + connection state + transport to this shape (psp_live.py).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal

NOT_CONNECTED, LINK, USB = "none", "link", "usb"

# the Changes list's groups, in display order (ids = core.pending.Group values)
GROUPS = (
    ("new", "New games"),
    ("updates", "Updates"),
    ("saves-from-psp", "Saves from the PSP"),
    ("saves-to-psp", "Saves from the PC"),
    ("removed", "Removed"),
    ("games-from-psp", "Games only on the PSP"),
    ("players", "Players & launcher"),
)
GROUP_LABEL = dict(GROUPS)

# row states while a sync runs
IDLE, WAITING, RUNNING, DONE, FAILED = "", "waiting", "running", "done", "failed"
# a rebuild in the queue or running (ui/rebuild_queue.ACTIVE)
REBUILD_ACTIVE = ("queued", "downloading", "unpacking", "converting")


@dataclass
class PspStatus:
    connection: str = NOT_CONNECTED   # LINK (PSPURP's USB link) / USB (USB drive or card reader) / NOT_CONNECTED
    ever_connected: bool = False      # False: show how to connect
    last_seen: Optional[float] = None  # epoch seconds the PSP was last connected
    battery: Optional[int] = None     # percent; None = unknown (card reader)
    charging: bool = False
    ac: bool = False                  # on the charger (charging or full)
    wifi: bool = False                # the link runs over WiFi (its hello's link_via): big syncs drain the battery
    free_bytes: int = 0
    total_bytes: int = 0
    running: str = ""                 # title running on the PSP ("" = home screen or unknown)
    running_key: str = ""             # the change key whose folder the running game holds
    card_label: str = ""
    card_folder: str = ""             # mounted memory stick (Open card folder); "" = not mounted
    busy: str = ""                    # a connection step in progress: "Opening the memory stick…", "Ejecting…"
    storage_closed: bool = False      # the PSP is plugged in (developer link) but its memory stick isn't open
    no_link: bool = False             # on USB drive mode and the PSPURP link hasn't answered (not installed / old)


@dataclass
class Change:
    key: str
    group: str                        # one of GROUPS
    title: str
    size_bytes: int = 0
    reason: str = ""                  # short: "New version on itch.io", "Saved 2 h ago on the PSP"
    selected: bool = True
    cover: bytes | str = b""          # PNG bytes or an image path
    blocked: str = ""                 # why it can't sync right now ("" = it can)
    can_toggle: bool = True
    asked: bool = False               # saves for a PSP that has its own: only a tick of its own takes them
    net_bytes: Optional[int] = None   # what the PSP holds more afterwards (None = size_bytes; < 0 frees room)
    headroom: int = 0                 # room needed while it's written
    deferred: bool = False            # ticked but blocked: syncs by itself once the running game quits
    state: str = IDLE                 # IDLE / WAITING / RUNNING / DONE / FAILED
    progress: float = 0.0             # 0..1 while RUNNING
    message: str = ""                 # the running step, or why it failed
    game_id: str = ""                 # library id ("" = none)
    rebuild: str = ""                 # Ren'Py build an older PSPURP converted: "too-old" / "outdated" (offers Rebuild)
    rb_state: str = ""                # its rebuild (ui/rebuild_queue): "" / queued / downloading / unpacking /
                                      # converting / done / failed
    rb_progress: float = 0.0          # 0..1 while it runs
    rb_text: str = ""                 # "Rebuilding: Converting… 34%" / "Queued for rebuild" / the error
    files: int = 0                    # files written (each costs memory stick work: what makes the link slow)


@dataclass
class ClockView:
    line: str = ""                    # "PSP clock right." / "The PSP's clock is 3 years behind." ("" = unknown)
    off: bool = False                 # wrong (or unreadable): the page offers Fix… when it can
    can_fix: bool = False             # changes allowed now (the launcher home screen shows)
    notice: str = ""                  # quiet note after an automatic correction
    suggestion: str = ""              # one-time question: use the PC's time zone on the PSP?


@dataclass
class HealthView:
    kind: str = ""                    # "" (nothing to show) | ok | warn | danger
    text: str = ""
    needs_usb: bool = False           # the deep file-system check / repair needs USB drive mode
    can_repair: bool = False
    checking: bool = False
    bad_names: int = 0                # USB drive mode: names PSP games can't open that "Fix names…" renames


@dataclass
class OnPspRow:
    """A game on the PSP's memory stick (the page's "On your PSP" list)."""
    key: str                          # its card folder
    title: str
    system: str = ""
    size_bytes: int = 0
    state: str = "synced"             # synced | update | only-psp | hand-copied
    in_library: bool = False
    saves: int = 0
    cover: object = None
    removal: bool = False             # its removal waits for Sync
    removal_note: str = ""            # what happens to its saves
    note: str = ""                    # e.g. "Newer build on the PSP"
    rebuild: str = ""                 # its Ren'Py build is old: "too-old" (won't start) / "outdated"
    game_id: str = ""                 # library id ("" = not in the library)
    rb_state: str = ""                # its rebuild, as Change.rb_state
    rb_progress: float = 0.0
    rb_text: str = ""

    @property
    def rebuilding(self) -> bool:
        return self.rb_state in REBUILD_ACTIVE

    @property
    def can_rebuild(self) -> bool:
        """The library's copy can be rebuilt from here."""
        return bool(self.rebuild and self.game_id) and not self.rebuilding and self.rb_state != "done"

    @property
    def can_move(self) -> bool:
        return self.state in ("only-psp", "hand-copied")


@dataclass
class HistoryEntry:
    when: float                       # epoch seconds
    count: int                        # items synced
    failed: int = 0
    stopped: bool = False


@dataclass
class SyncSummary:
    """What the last sync did, for the box the page shows until it's closed or the next sync starts."""
    kind: str = "ok"                  # ok / warn (stopped, or some didn't sync) / danger (nothing could be done)
    headline: str = ""                # "Synced 3 items" / "Stopped after 2 of 5" / "2 items didn't sync"
    detail: str = ""                  # "5.3 MB, 81 files in 4 s"
    done: list = field(default_factory=list)          # titles that synced
    failed: list = field(default_factory=list)        # (title, why) for items that didn't
    failed_files: list = field(default_factory=list)  # (card path, why) for each file the PSP didn't take
    waiting: list = field(default_factory=list)       # titles left for later (the running game, a stop)
    when: float = 0.0


def make_summary(done: list, failed: list, failed_files: list = (), waiting: list = (), stopped: bool = False,
                 stats=None, seconds: float = 0.0, error: str = "", when: float = 0.0,
                 stop_reason: str = "") -> SyncSummary:
    """The done box's words from what a sync did (live and fake models share them). ``stop_reason``: the sync
    stopped by itself (the PSP's battery ran low), said instead of the plain "stopped"."""
    from pspurp.core.report import human_size

    def n_items(n: int) -> str:
        return f"{n} item{'s' if n != 1 else ''}"
    bits = []
    if stats is not None and stats.files_total:
        if failed_files:      # sent is not kept: a folder the PSP refused a file of isn't installed
            kept = max(0, min(stats.files_done, stats.files_total - len(failed_files)))
            bits.append(f"{kept} of {stats.files_total} files written")
        elif stats.files_done < stats.files_total:
            bits.append(f"{stats.files_done} of {stats.files_total} files copied")
        else:
            bits.append(f"{stats.files_total} file{'s' if stats.files_total != 1 else ''}")
        if stats.bytes_done:
            bits.append(human_size(stats.bytes_done) + (" sent" if failed_files else ""))
    took = ""
    if seconds >= 0.05:
        took = (f"{seconds:.1f} s" if seconds < 10 else f"{seconds:.0f} s" if seconds < 90
                else f"{seconds / 60:.0f} min")
    detail = " · ".join(bits + ([took] if took else []))
    if stopped:
        kind = "warn"
        head = (f"Sync stopped after {n_items(len(done))}" if done else
                f"Sync stopped after {took}" if took and not bits else "Sync stopped")
        nums = detail if bits else ""
        if stop_reason:
            head = (f"Battery low: sync stopped after {n_items(len(done))}" if done else
                    "Battery low: sync stopped")
            detail = (f"{nums}. " if nums else "") + stop_reason + " Nothing half-copied is left behind as a " \
                "working game."
        else:
            detail = (f"{nums}. " if nums else "") + ("The rest goes with the next sync. Nothing half-copied is "
                                                      "left behind as a working game.")
    elif failed or error:
        if done:
            kind, head = "warn", f"Synced {n_items(len(done))}, {len(failed) or 1} didn't"
        else:
            kind, head = "danger", ("The sync didn't finish" if error and not failed else
                                    f"{n_items(len(failed))} didn't sync")
        if error:
            failed = list(failed) + [("", error)]
    elif done:
        kind, head = "ok", f"Synced {n_items(len(done))}"
    else:
        kind, head = "ok", "Sync finished: nothing needed copying"
    return SyncSummary(kind, head, detail, list(done), list(failed), list(failed_files), list(waiting),
                       when or time.time())


@dataclass
class InstallView:
    """Where PSPURP is on the stick: PSP/GAME/<where> ("PSPURP" or "CAT_x/PSPURP"); "" = not known yet."""
    where: str = ""
    categories: list = field(default_factory=list)    # CAT_* folders in PSP/GAME
    note: str = ""                                    # the last move's result / what happens next
    waiting_usb: bool = False                         # a move waits for USB drive mode
    go: bool = False                                  # a PSP Go: internal storage and Memory Stick
    storage: str = ""                                 # "ef0" / "ms0": the PSP Go storage PSPURP runs from

    @property
    def category(self) -> str:
        return self.where.rpartition("/")[0]


class PspModel(QObject):
    """The interface the page binds to. Subclasses keep the attributes current and emit the signals."""
    status_changed = Signal()
    changes_changed = Signal()        # rows added / removed / regrouped / reselected
    item_changed = Signal(str)        # one row's state / progress
    sync_changed = Signal()           # a sync started or ended
    history_changed = Signal()
    error_changed = Signal()
    clock_changed = Signal()
    on_psp_changed = Signal()
    health_changed = Signal()
    install_changed = Signal()
    progress_changed = Signal()       # the running sync's numbers (progress_stats / progress_message), ≤ 10 / s
    summary_changed = Signal()        # summary set or cleared

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.health = HealthView()
        self.on_psp: list[OnPspRow] = []
        self.on_psp_as_of: float = 0.0
        self.on_psp_error = ""
        self.status = PspStatus()
        self.changes: list[Change] = []
        self.history: list[HistoryEntry] = []
        self.syncing = False
        self.auto_sync = False
        self.error = ""               # a problem the page shows with a Retry button
        # what to sync isn't known yet (connected, first plan still running): "" = known. The page then says
        # this instead of "Everything is in sync" / "No games on the PSP yet"
        self.planning = ""
        self.left_out: list[str] = []     # games the sync leaves alone, each with its title and the reason
        self.clock = ClockView()
        self.install = InstallView()
        # while syncing: the copy's numbers (core.sync_stats.SyncStats; None before the copy starts) and the step
        self.progress_stats = None
        self.progress_message = ""
        self.summary: Optional[SyncSummary] = None

    # --- reads ---
    def change(self, key: str) -> Optional[Change]:
        return next((c for c in self.changes if c.key == key), None)

    def selected(self) -> list[Change]:
        return [c for c in self.changes if c.selected and not c.blocked]

    def selected_bytes(self) -> int:
        return sum(c.size_bytes for c in self.selected())

    def estimate_seconds(self, nbytes: int, files: int = 0) -> float:
        """Rough copy time over the current connection: bytes, plus per file the memory stick's FAT work (the
        PSP's own file system over the link ~0.1 s; a big sync moves to USB drive mode, ~30 s to switch there
        and back)."""
        if self.status.connection == LINK and not (self.usb_sync_files and files >= self.usb_sync_files):
            return 2.0 + nbytes / 1.5e6 + files * 0.1
        return (30.0 if self.status.connection == LINK else 2.0) + nbytes / 6e6 + files * 0.3   # vfat "flush" mount

    usb_sync_files = 0                # the app moves syncs with at least this many files to USB drive mode (0: never)

    def can(self, action: str, connection: str = "") -> bool:
        """Whether an action is available (the page hides the button otherwise)."""
        return True

    def dismiss_summary(self) -> None:
        if self.summary is not None:
            self.summary = None
            self.summary_changed.emit()

    # --- actions (subclasses) ---
    def set_selected(self, key: str, on: bool) -> None: ...
    def sync(self) -> None: ...
    def cancel(self) -> None: ...
    def set_auto_sync(self, on: bool) -> None: ...
    def connect_usb(self) -> None: ...
    def disconnect(self) -> None: ...
    def open_card_folder(self) -> None: ...
    def check_card(self) -> None: ...
    def choose_folder(self, path: str) -> None: ...
    def retry(self, key: str = "") -> None: ...
    def fix_clock(self) -> None: ...
    def answer_clock_zone(self, yes: bool) -> None: ...
    def deep_check(self) -> None: ...
    def repair_card(self) -> None: ...
    def name_fixes(self) -> list: return []          # noqa: E704 - card_names.NameFix list (dry run)
    def fix_names(self, fixes: list) -> list: return []      # noqa: E704 - renames; fixes with results
    def card_key(self) -> str:
        """The memory stick the lists are about: kept while he is asked something, it says whether his answer counts."""
        return ""

    def remove_from_psp(self, keys, delete_saves: bool = False, card: Optional[str] = None) -> None: ...
    def cancel_removal(self, key: str) -> None: ...
    def add_to_library(self, key: str, then_remove: bool = False, card: Optional[str] = None) -> None: ...
    def rebuild_needs_file(self, game_id: str) -> str:
        """The game's title when a rebuild needs its original download from the user, else ""."""
        return ""

    def rebuild(self, game_id: str, path: str = "") -> None: ...
    def cancel_rebuild(self, game_id: str) -> None: ...
    def move_install(self, category: str) -> None: ...
    def move_storage(self, dev: str) -> None: ...


def tick_rows(changes) -> list:
    """The rows "Tick all" / "Untick all" is about: not those the running game blocks, nor those that are listed
    but can't be ticked (a build the PSP's player refuses), nor another PSP's saves over this one's (each its own tick)."""
    return [c for c in changes if not c.blocked and (c.can_toggle and not c.asked or c.selected)]


def sync_games(m: PspModel, game_ids) -> bool:
    """Sync just these library games now (Library selection → "Sync to PSP"): their rows ticked, other games'
    rows unticked for this sync (they wait for the next one; saves, players and removals keep their ticks).
    False when it can't start: not connected, a sync running, the plan not ready, or none of them has anything
    to copy (already up to date)."""
    if m.status.connection == NOT_CONNECTED or m.syncing or m.planning:
        return False
    want = set(game_ids)
    rows = [c for c in m.changes if c.game_id and c.can_toggle and not c.blocked and not c.asked]
    if not any(c.game_id in want for c in rows):
        return False
    for c in rows:
        m.set_selected(c.key, c.game_id in want)
    m.sync()
    return True


class FakePspModel(PspModel):
    """In-memory model: actions change its state, a sync advances on a timer (``step()`` drives it by hand)."""

    def __init__(self, status: Optional[PspStatus] = None, changes: Optional[list[Change]] = None,
                 history: Optional[list[HistoryEntry]] = None, auto_timer: bool = True,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.status = status or PspStatus()
        self.changes = list(changes or [])
        self.history = list(history or [])
        self.calls: list[tuple] = []
        self.fail_keys: set[str] = set()
        self.timer = QTimer(self)
        self.timer.setInterval(60)
        self.timer.timeout.connect(self.step)
        self.auto_timer = auto_timer

    # --- test helpers ---
    def set_status(self, **kw) -> None:
        self.status = replace(self.status, **kw)
        for c in self.changes:
            c.blocked = ("Running on the PSP right now; quit it there to sync"
                         if self.status.running_key == c.key and self.status.running else "")
        self.status_changed.emit()
        self.changes_changed.emit()

    def set_changes(self, changes: list[Change]) -> None:
        self.changes = list(changes)
        self.changes_changed.emit()

    def set_clock(self, **kw) -> None:
        self.clock = replace(self.clock, **kw)
        self.clock_changed.emit()

    def fix_clock(self) -> None:
        self.calls.append(("fix_clock",))
        self.set_clock(off=False, line="PSP clock right.")

    def answer_clock_zone(self, yes: bool) -> None:
        self.calls.append(("zone", yes))
        self.set_clock(suggestion="")

    def set_health(self, **kw) -> None:
        self.health = replace(self.health, **kw)
        self.health_changed.emit()

    def deep_check(self) -> None:
        self.calls.append(("deep_check",))

    def repair_card(self) -> None:
        self.calls.append(("repair_card",))

    fake_name_fixes: list = []

    def name_fixes(self) -> list:
        self.calls.append(("name_fixes",))
        return list(self.fake_name_fixes)

    def fix_names(self, fixes: list) -> list:
        self.calls.append(("fix_names", len(fixes)))
        for f in fixes:
            f.result = "renamed" if f.new else "skipped: the PSP can't hold this name"
        self.set_health(bad_names=0)
        return fixes

    def set_install(self, **kw) -> None:
        self.install = replace(self.install, **kw)
        self.install_changed.emit()

    def move_storage(self, dev: str) -> None:
        self.calls.append(("move_storage", dev))
        self.set_install(storage=dev)

    def move_install(self, category: str) -> None:
        self.calls.append(("move_install", category))
        self.set_install(where=f"{category}/PSPURP" if category else "PSPURP")

    def set_on_psp(self, rows: list, as_of: float = 0.0) -> None:
        self.on_psp, self.on_psp_as_of = list(rows), as_of
        self.on_psp_changed.emit()

    def remove_from_psp(self, keys, delete_saves: bool = False, card: Optional[str] = None) -> None:
        self.calls.append(("remove", tuple(keys), delete_saves))
        self.on_psp = [replace(r, removal=True) if r.key in keys else r for r in self.on_psp]
        self.on_psp_changed.emit()

    def cancel_removal(self, key: str) -> None:
        self.calls.append(("cancel_removal", key))
        self.on_psp = [replace(r, removal=False) if r.key == key else r for r in self.on_psp]
        self.on_psp_changed.emit()

    def add_to_library(self, key: str, then_remove: bool = False, card: Optional[str] = None) -> None:
        self.calls.append(("add", key, then_remove))

    def rebuild(self, game_id: str, path: str = "") -> None:
        self.calls.append(("rebuild", game_id))

    def cancel_rebuild(self, game_id: str) -> None:
        self.calls.append(("cancel_rebuild", game_id))

    def set_error(self, text: str) -> None:
        self.error = text
        self.error_changed.emit()

    # --- actions ---
    def set_selected(self, key: str, on: bool) -> None:
        self.calls.append(("select", key, on))
        c = self.change(key)
        if c is not None and c.selected != on:
            c.selected = on
            self.changes_changed.emit()

    def sync(self) -> None:
        self.calls.append(("sync",))
        if self.syncing or self.status.connection == NOT_CONNECTED:
            return
        todo = self.selected()
        if not todo:
            return
        for c in todo:
            c.state, c.progress, c.message = WAITING, 0.0, ""
        self.syncing = True
        self._started = time.time()
        self._fake_bytes = 0
        self.progress_stats, self.progress_message = None, "Starting…"
        if self.summary is not None:
            self.summary = None
            self.summary_changed.emit()
        self.sync_changed.emit()
        self.progress_changed.emit()
        for c in todo:
            self.item_changed.emit(c.key)
        if self.auto_timer:
            self.timer.start()

    def step(self) -> None:
        """Advance the running sync by a quarter of the current item."""
        cur = next((c for c in self.changes if c.state in (WAITING, RUNNING)), None)
        if cur is None:
            self._finish()
            return
        if cur.state == WAITING:
            cur.state, cur.message = RUNNING, "Copying…"
        cur.progress = min(1.0, cur.progress + 0.25)
        if cur.progress >= 1.0:
            if cur.key in self.fail_keys:
                cur.state, cur.message = FAILED, "The PSP stopped answering while copying."
            else:
                cur.state, cur.message = DONE, ""
        self.item_changed.emit(cur.key)
        self._fake_stats(cur)

    def _fake_stats(self, cur: Optional[Change]) -> None:
        """Numbers as the live model reports them, from the rows' progress."""
        from pspurp.core.sync_stats import SyncStats
        run = [c for c in self.changes if c.state in (WAITING, RUNNING, DONE, FAILED)]
        files = [max(1, c.files) for c in run]
        fdone = sum(int(f * (1.0 if c.state in (DONE, FAILED) else c.progress)) for c, f in zip(run, files))
        bdone = sum(int(c.size_bytes * (1.0 if c.state in (DONE, FAILED) else c.progress)) for c in run)
        el = max(0.1, time.time() - getattr(self, "_started", time.time()))
        left = sum(c.size_bytes for c in run) - bdone
        rate = bdone / el
        name = f"{cur.title.split(' ')[0]}/file{fdone + 1:03d}.dat" if cur is not None and cur.state == RUNNING else ""
        self.progress_stats = SyncStats(fdone, sum(files), bdone, sum(c.size_bytes for c in run), name,
                                        cur.key if cur is not None else "", el, rate,
                                        left / rate if rate > 0 else None)
        self.progress_message = "Copying to the PSP…"
        self.progress_changed.emit()

    def _finish(self, stopped: bool = False) -> None:
        self.timer.stop()
        done = [c for c in self.changes if c.state == DONE]
        failed = [c for c in self.changes if c.state == FAILED]
        self.summary = make_summary([c.title for c in done], [(c.title, c.message) for c in failed],
                                    getattr(self, "fail_files", []),
                                    [c.title for c in self.changes if c.state in (WAITING, RUNNING)] if stopped
                                    else [], stopped, self.progress_stats,
                                    time.time() - getattr(self, "_started", time.time()))
        self.progress_stats, self.progress_message = None, ""
        self.history.insert(0, HistoryEntry(time.time(), len(done), len(failed), stopped))
        self.changes = [c for c in self.changes if c.state != DONE]
        for c in self.changes:
            if c.state in (WAITING, RUNNING):
                c.state, c.progress = IDLE, 0.0
        self.syncing = False
        self.sync_changed.emit()
        self.changes_changed.emit()
        self.history_changed.emit()
        self.summary_changed.emit()

    def cancel(self) -> None:
        self.calls.append(("cancel",))
        if self.syncing:
            self._finish(stopped=True)

    def set_auto_sync(self, on: bool) -> None:
        self.calls.append(("auto", on))
        self.auto_sync = on

    def connect_usb(self) -> None:
        self.calls.append(("usb",))
        self.set_status(connection=USB, card_folder=self.status.card_folder or "/run/media/psp")

    def disconnect(self) -> None:
        self.calls.append(("disconnect",))
        self.set_status(connection=NOT_CONNECTED, card_folder="", last_seen=time.time(), battery=None,
                        running="", running_key="")

    def open_card_folder(self) -> None:
        self.calls.append(("open",))

    def check_card(self) -> None:
        self.calls.append(("check",))

    def choose_folder(self, path: str) -> None:
        self.calls.append(("choose", path))

    def retry(self, key: str = "") -> None:
        self.calls.append(("retry", key))
        if not key:
            self.set_error("")
            return
        c = self.change(key)
        if c is not None and c.state == FAILED:
            self.fail_keys.discard(key)
            c.state, c.message, c.selected = IDLE, "", True
            self.item_changed.emit(key)
            self.changes_changed.emit()


def demo_changes() -> list[Change]:
    """A plausible pending list (renders, tests)."""
    mb = 1024 * 1024
    return [
        Change("g:yume", "new", "Yume Nikki", 38 * mb, "Added to your library today"),
        Change("g:syrup", "new", "Syrup and the Ultimate Sweet", 112 * mb, "Downloaded from itch.io"),
        Change("g:mountain", "updates", "The Mountain", 3 * mb, "New version on itch.io (1.2 → 1.3)"),
        Change("s:pines", "saves-from-psp", "In the Pines", 24 * 1024, "Saved on the PSP 2 h ago"),
        Change("r:oldgame", "removed", "Ib (demo)", 61 * mb, "No longer in your library", selected=False),
        Change("p:launcher", "players", "PSPURP launcher", 2 * mb, "Newer launcher (76d8e58)"),
    ]
