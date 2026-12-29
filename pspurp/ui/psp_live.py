"""The real PSP page model: ``ctx.pending`` (ui/pending_model.PendingChangesModel over core/pending.py: plan always
ready, connection, sync) in the page's ``PspModel`` shape.

The pending model's signals already arrive on the UI thread. The core
reports each row's progress (``itemProgress``); a row at 1.0 is Done, and the outcome marks any that failed. The recent-sync history is kept in ``settings.extra``.
"""
from __future__ import annotations

import shutil
from dataclasses import replace
import time

from PySide6.QtCore import QTimer
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, QUrl
from PySide6.QtGui import QDesktopServices

from pspurp.core.link_watch import hello_via_wifi
from pspurp.core.save_origin import OTHER_CARD

from .psp_model import (ClockView, DONE, FAILED, IDLE, LINK, NOT_CONNECTED, RUNNING, USB, WAITING, Change, HealthView,
                        HistoryEntry, InstallView, OnPspRow, PspModel, PspStatus, make_summary)

HISTORY_KEY = "psp_history"
HISTORY_MAX = 10
LINK_FRESH_S = 30     # on USB with no link hello for this long: "the PSP isn't using the PSPURP link"


class LivePspModel(PspModel):
    def __init__(self, core, settings, save_settings: Callable[[], None] = lambda: None,
                 actions: Optional[dict] = None, seen_before: bool = False, parent: QObject | None = None,
                 rebuilds=None) -> None:
        """``core``: a PendingChangesModel (``ctx.pending``). ``actions``: optional callables for what it doesn't do
        itself — "connect_usb", "disconnect", "choose_folder"."""
        super().__init__(parent)
        self.core = core
        self.settings = settings
        self.save_settings = save_settings
        self.actions = dict(actions or {})
        self.rebuilds = rebuilds      # ui/rebuild_queue.RebuildQueue: its state shows on the rows it concerns
        if rebuilds is not None:
            rebuilds.changed.connect(self._on_rebuilds)
            rebuilds.progress.connect(self._on_rebuild_progress)
        # bound methods, not lambdas holding self: the core outlives a closed window, and PySide drops a bound
        # method's connection with its object (a lambda kept calling into the deleted model: "Signal source has
        # been deleted")
        core.connectionChanged.connect(self._core_connection)
        core.itemsChanged.connect(self._core_items)
        core.progressChanged.connect(self._core_progress)
        core.syncFinished.connect(self._core_result)
        if hasattr(core, "usbWanted"):
            core.usbWanted.connect(self._on_usb_wanted)
            if "usb_sync_ok" in self.actions:      # a big sync may go to USB drive mode (the app can switch)
                core.core.usb_sync_possible = lambda: self.can("connect_usb") and bool(self.actions["usb_sync_ok"]())
                from pspurp.core.pending import USB_SYNC_MIN_FILES
                self.usb_sync_files = USB_SYNC_MIN_FILES
        if hasattr(core, "clockChanged"):
            core.clockChanged.connect(self._pull_clock)
        if hasattr(core, "itemProgress"):
            core.itemProgress.connect(self._on_item_progress)
        if hasattr(core, "onPspChanged"):
            core.onPspChanged.connect(self._pull_on_psp)
        if hasattr(core, "healthChanged"):
            core.healthChanged.connect(self._pull_health)
        if hasattr(core, "installChanged"):
            core.installChanged.connect(self._pull_install)
        self.auto_sync = bool(getattr(settings, "auto_sync_on_connect", False))
        self.history = [HistoryEntry(*h) for h in settings.extra.get(HISTORY_KEY, [])][:HISTORY_MAX]
        self._run: dict[str, str] = {}        # key -> state for the sync in flight (or the one just finished)
        self._run_titles: dict[str, str] = {}
        self._progress = (0.0, "")
        self._item_frac: dict[str, float] = {}
        self._index: dict[str, int] = {}     # key -> position in self.changes
        self._running_key = ""               # the row the sync is writing now
        self._result_plan = None          # the core's plan when the last sync finished (row states belong to it)
        self._dev_link = False
        self._du: dict[str, tuple[int, int, float]] = {}    # card folder -> (free, total, monotonic time read)
        self._du_jobs: set[str] = set()
        self._link_at = 0.0           # monotonic time of the last link hello this session (0 = none yet)
        self._usb_asked = False       # the owner pressed Connect as USB drive (a deliberate switch: no hint)
        self._link_timer = QTimer(self)
        self._link_timer.setSingleShot(True)
        self._link_timer.timeout.connect(self._link_timer_fired)   # bound: no lambda keeps the model alive
        self._ever = seen_before     # a card was known before the live model (old snapshot / last card)
        self._pull_status()
        self._pull_changes()
        self._pull_clock()
        self._pull_install()
        if hasattr(core, "on_psp"):
            self._pull_on_psp()

    def _link_timer_fired(self) -> None:
        self._pull_status()
        self.status_changed.emit()

    # --- core -> model --------------------------------------------------------
    def _core_connection(self, *_) -> None:
        self._on_core("connection")

    def _core_items(self, *_) -> None:
        self._on_core("items")

    def _core_progress(self, *_) -> None:
        self._on_core("progress")

    def _core_result(self, *_) -> None:
        self._on_core("result")

    def _on_core(self, what: str) -> None:
        if what == "connection":
            self._pull_status()
            self.status_changed.emit()
            self._pull_install()
        elif what == "items":
            self._pull_changes()
            self.changes_changed.emit()
        elif what == "progress":
            self._on_progress()
        elif what == "result":
            self._on_result()

    def _pull_status(self) -> None:
        core = self.core
        c = core.connection()
        state = getattr(c.state, "value", c.state)
        conn = {"link": LINK, "usb-storage": USB}.get(state, NOT_CONNECTED)
        hello = c.hello
        free = total = 0
        if hello is not None and hello.free_bytes is not None:
            free, total = hello.free_bytes, hello.total_bytes or 0
        elif conn == USB and c.card_root is not None:
            free, total = self._disk_usage(c.card_root)
        if not total and self.status.total_bytes:        # keep the last known numbers while away
            free, total = self.status.free_bytes, self.status.total_bytes
        self._ever = self._ever or conn != NOT_CONNECTED or bool(c.last_seen) or bool(core.known)
        phase = getattr(core.progress().phase, "value", core.progress().phase)
        running = c.running if conn == LINK else None
        self.status = PspStatus(
            connection=conn, ever_connected=self._ever, last_seen=c.last_seen or None,
            battery=hello.battery if hello is not None else None,
            charging=bool(hello.charging) if hello is not None else False,
            ac=bool(getattr(hello, "ac", False)) if hello is not None else False,
            wifi=conn == LINK and hello_via_wifi(hello),
            free_bytes=free, total_bytes=total,
            running=self._running_title(running),
            card_label=c.label or "",
            card_folder=str(c.card_root) if conn == USB and c.card_root is not None else "",
            busy="Checking the memory stick…" if phase == "verifying" else "",
            storage_closed=self._dev_link and conn == NOT_CONNECTED,
            no_link=self._no_link(conn))

    DU_EVERY_S = 5.0

    def _disk_usage(self, root) -> tuple[int, int]:
        """(free, total) of the mounted stick: the last known numbers; a refresh (a slow USB stick can stall
        statvfs) runs in a Job and re-pulls the status when it lands."""
        from .jobs import run_job
        key = str(root)
        got = self._du.get(key)
        if (got is None or time.monotonic() - got[2] > self.DU_EVERY_S) and key not in self._du_jobs:
            def done(res, key=key) -> None:
                self._du_jobs.discard(key)
                if res is not None:
                    self._du[key] = (res[0], res[1], time.monotonic())
                    self._pull_status()
                    self.status_changed.emit()
            self._du_jobs.add(key)
            self._du_job = run_job(_disk_usage, root, on_done=done, on_fail=lambda *_: self._du_jobs.discard(key),
                                   parent=self, with_progress=False)
        return (got[0], got[1]) if got else (0, 0)

    def _running_title(self, running) -> str:
        if running is None or running.kind != "game":
            return ""
        fn = getattr(self.core, "running_title", None)
        if fn is not None:
            t = fn()
            if t:
                return t
        return running.title or Path(running.dir).name

    def _pull_changes(self) -> None:
        out = []
        for it in self.core.items():
            state = self._run.get(it.key, IDLE)
            frac, msg = (self._item_frac.get(it.key, 0.0) if state == RUNNING else 0.0), ""
            if state == FAILED:
                msg = self._run.get(it.key + "#msg", "")
            out.append(Change(
                key=it.key, group=getattr(it.group, "value", it.group), title=it.title, size_bytes=it.bytes,
                files=int(getattr(it, "files", 0) or 0),
                reason=it.detail or it.subtitle, selected=it.selected, cover=it.icon_png or (it.icon_path or b""),
                blocked=it.blocked, can_toggle=it.can_toggle, asked=bool(getattr(it, "asked", False)),
                net_bytes=getattr(it, "net_bytes", None),
                headroom=int(getattr(it, "headroom", 0) or 0), deferred=bool(getattr(it, "deferred", False)), state=state, progress=frac, message=msg,
                game_id=getattr(it, "game_id", "") or "", rebuild=getattr(it, "rebuild", "") or "",
                **self._rb(getattr(it, "game_id", "") or "")))
        # rows the finished sync copied show Done until a new plan arrives; a new plan starts every row clean
        if not self.syncing and self._run and getattr(self.core, "plan", None) is not self._result_plan:
            self._run.clear()
            self._item_frac.clear()
            out = [replace(c, state=IDLE, progress=0.0, message="") for c in out]
        self.changes = out
        self._index = {c.key: i for i, c in enumerate(out)}
        self._pull_planning()

    def _pull_planning(self) -> bool:
        """``planning``: connected but no plan yet (the first one may wait for AGS card copies) or it failed."""
        core = self.core
        text = ""
        state = core.connection().state
        if getattr(state, "value", state) != "disconnected" and getattr(core, "plan", None) is None:
            err = getattr(core, "plan_error", "")
            msg = getattr(core.progress(), "message", "") or ""
            text = f"Couldn't work out what to sync: {err}" if err else (msg or "Getting the sync ready…")
        left = list(getattr(getattr(core, "plan", None), "warnings", None) or [])
        changed = text != self.planning or left != self.left_out
        self.planning, self.left_out = text, left
        return changed

    def change(self, key: str):
        i = self._index.get(key)
        if i is not None and i < len(self.changes) and self.changes[i].key == key:
            return self.changes[i]
        return super().change(key)

    def _apply_run(self, key: str) -> bool:
        """Write ``key``'s sync state into its row in place (no core.items(): that walks the whole plan and stats
        save files). Returns whether the row changed."""
        i = self._index.get(key)
        if i is None or i >= len(self.changes) or self.changes[i].key != key:
            return False
        c = self.changes[i]
        state = self._run.get(key, IDLE)
        frac = self._item_frac.get(key, 0.0) if state == RUNNING else 0.0
        msg = self._run.get(key + "#msg", "") if state == FAILED else ""
        if (c.state, c.progress, c.message) == (state, frac, msg):
            return False
        self.changes[i] = replace(c, state=state, progress=frac, message=msg)
        return True

    def _on_progress(self) -> None:
        p = self.core.progress()
        phase = getattr(p.phase, "value", p.phase)
        if phase == "syncing" and not self.syncing:
            self.syncing = True
            self._run = {c.key: WAITING for c in self.changes if c.selected and not c.blocked}
            self._run_titles = {c.key: c.title for c in self.changes if c.key in self._run}
            self._item_frac = {}
            self._running_key = ""
            self.error = ""
            for k in self._run:
                self._apply_run(k)
            if self.summary is not None:
                self.summary = None
                self.summary_changed.emit()
            self.error_changed.emit()
            self.sync_changed.emit()
        if self.syncing:
            # the overall fraction only: row states move with itemProgress. No per-row work here — this fires for
            # every chunk the sync writes (re-rendering every row per event froze the window with ~200 changes)
            self._progress = (max(0.0, min(1.0, p.fraction)), p.message)
            self.progress_stats = getattr(p, "stats", None)
            self.progress_message = p.message or ""
            self.progress_changed.emit()
        if phase in ("planning", "idle") and self._pull_planning():
            self.changes_changed.emit()
        if phase == "verifying" or (phase == "idle" and self.status.busy):
            self._pull_status()
            self.status_changed.emit()

    def _no_link(self, conn: str) -> bool:
        now = time.monotonic()
        if conn == LINK:
            self._link_at, self._usb_asked = now, False
            return False
        if conn != USB:
            self._usb_asked = False
            return False
        if self._usb_asked or self._link_on_card():
            return False
        age = now - self._link_at if self._link_at else None
        if age is not None and age <= LINK_FRESH_S:
            self._link_timer.start(int((LINK_FRESH_S - age) * 1000) + 200)   # look again when it goes stale
            return False
        return True

    def _link_on_card(self) -> bool:
        """The mounted stick already has pspurp-link (the launcher loads it; developer mode may load it too): the
        "isn't using the link yet / the next sync installs it" hint would be wrong."""
        try:
            root = self.core.connection().card_root
        except Exception:  # noqa: BLE001
            return False
        if root is None:
            return False
        from pspurp.core import link_runtime
        try:
            return (link_runtime.card_dir(Path(root)) / "pspurp_link.prx").is_file()
        except OSError:
            return False

    def _pull_clock(self) -> None:
        """core.psp_clock.ClockStatus -> the page's clock line, notice and time-zone question."""
        c = self.core.clock() if hasattr(self.core, "clock") else None
        if c is None or not getattr(c, "known", False) and not getattr(c, "error", ""):
            self.clock = ClockView()
        else:
            from pspurp.core.psp_clock import MAX_DRIFT_S
            self.clock = ClockView(line=c.line, off=bool(c.error) or abs(c.drift_s) > MAX_DRIFT_S,
                                   can_fix=bool(c.can_fix), notice=c.notice or "", suggestion=c.suggestion or "")
        self.clock_changed.emit()

    def fix_clock(self) -> None:
        if hasattr(self.core, "fix_clock") and not self.core.fix_clock(False):
            self.error = "The PSP's clock can only be set while it's connected over the link."
            self.error_changed.emit()

    def answer_clock_zone(self, yes: bool) -> None:
        if hasattr(self.core, "answer_clock_zone"):
            self.core.answer_clock_zone(yes)

    def _on_item_progress(self, key: str, fraction: float) -> None:
        """Exact per-row progress from the core while the sync writes ``key``."""
        if not self.syncing or key not in self._run:
            return
        touched = [key]
        prev = self._running_key
        if prev and prev != key and self._run.get(prev) == RUNNING:
            self._run[prev] = DONE
            touched.append(prev)
        f = max(0.0, min(1.0, fraction))
        self._run[key] = DONE if f >= 1.0 else RUNNING
        self._item_frac[key] = f
        self._running_key = key if f < 1.0 else ""
        for k in touched:
            if self._apply_run(k):
                self.item_changed.emit(k)

    def _on_result(self) -> None:
        out = self.core.last_outcome
        if out is None:
            return
        by_title = {t: k for k, t in self._run_titles.items()}
        failed_keys = {by_title[t] for t in out.failed if t in by_title}
        for k in list(self._run):
            if "#" in k:
                continue
            if k in failed_keys:
                self._run[k] = FAILED
                self._run[k + "#msg"] = out.failed[self._run_titles[k]]
            elif out.cancelled and self._run[k] != DONE:
                self._run.pop(k)
            else:
                self._run[k] = DONE
        general = [m for t, m in out.failed.items() if t not in by_title]
        self.error = " ".join(general)
        titles = self._run_titles
        done_t = [titles[k] for k, v in self._run.items() if "#" not in k and v == DONE and k in titles]
        failed_t = [(titles[k], self._run.get(k + "#msg", "")) for k, v in self._run.items()
                    if "#" not in k and v == FAILED and k in titles]
        waiting = [titles.get(k, k) for k in getattr(out, "deferred", []) if k in titles]
        if out.cancelled:
            waiting += [t for k, t in titles.items() if k not in self._run and t not in waiting]
        ff = getattr(out, "failed_files", {}) or {}
        # a "PSP: N files couldn't be written" line says the same as the file list below it
        err = " ".join(m for t, m in out.failed.items() if t not in by_title and not (t == "PSP" and ff))
        started = getattr(out, "started_at", 0.0) or 0.0
        self.summary = make_summary(done_t, failed_t, sorted(ff.items()), waiting, out.cancelled,
                                    getattr(out, "stats", None),
                                    (out.finished_at - started) if started and out.finished_at else 0.0, err,
                                    out.finished_at or time.time(), getattr(out, "stop_reason", "") or "")
        self.progress_stats, self.progress_message = None, ""
        n_done = sum(1 for k, v in self._run.items() if v == DONE)
        if n_done or out.failed or out.cancelled:
            self.history.insert(0, HistoryEntry(out.finished_at or time.time(), n_done, len(out.failed),
                                                out.cancelled))
            self.history = self.history[:HISTORY_MAX]
            self.settings.extra[HISTORY_KEY] = [[h.when, h.count, h.failed, h.stopped] for h in self.history]
            self.save_settings()
        self.syncing = False
        self._result_plan = getattr(self.core, "plan", None)
        self._pull_changes()
        self.sync_changed.emit()
        self.changes_changed.emit()
        self.history_changed.emit()
        self.error_changed.emit()
        self.summary_changed.emit()

    # --- actions ----------------------------------------------------------------
    def set_selected(self, key: str, on: bool) -> None:
        self.core.set_selected(key, on)

    def sync(self) -> None:
        self._run = {k: v for k, v in self._run.items() if v not in (DONE, FAILED) and "#" not in k}
        if self.status.connection == NOT_CONNECTED:
            return
        if not self.core.sync():
            self.error = "The sync can't start right now. Is the PSP still connected?"
            self.error_changed.emit()

    def cancel(self) -> None:
        self.core.cancel()

    def set_auto_sync(self, on: bool) -> None:
        self.auto_sync = on
        self.settings.auto_sync_on_connect = on
        self.save_settings()

    def can(self, action: str, connection: str = "") -> bool:
        if action == "disconnect" and connection == LINK:
            return "disconnect_link" in self.actions
        if action == "disconnect":
            return "disconnect" in self.actions
        return action in self.actions

    def set_dev_link(self, plugged: bool) -> None:
        """The PSP is on its developer link (PSPLink) with the memory stick closed: "PSP plugged in · Open"."""
        if plugged != self._dev_link:
            self._dev_link = plugged
            self._pull_status()
            self.status_changed.emit()

    def _action(self, name: str, *a) -> None:
        fn = self.actions.get(name)
        if fn is not None:
            fn(*a)

    def connect_usb(self) -> None:
        self._usb_asked = True
        self._action("connect_usb")

    def _on_usb_wanted(self, what: str) -> None:
        """The core moved a big sync to USB drive mode ("open"), or it is done there ("eject": the PSP goes back
        to the link by itself once the stick is ejected)."""
        if what == "open":
            self.connect_usb()
        elif what == "eject" and self.status.connection == USB and self.can("disconnect"):
            self._action("disconnect")

    def disconnect(self) -> None:
        self._action("disconnect_link" if self.status.connection == LINK else "disconnect")

    def choose_folder(self, path: str) -> None:
        self._action("choose_folder", path)

    def open_card_folder(self) -> None:
        if self.status.card_folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.status.card_folder))

    def check_card(self) -> None:
        if hasattr(self.core, "check_card_health"):
            self.core.check_card_health()
        else:
            self.core.verify_now()

    def _pull_health(self) -> None:
        h = self.core.health()
        self.health = HealthView(h.kind, h.text, h.needs_usb, h.can_repair, h.checking,
                                 int(getattr(h, "bad_names", 0) or 0))
        self.health_changed.emit()

    def deep_check(self) -> None:
        """Switch the PSP to USB drive mode; the full check (file system included) runs once it is mounted."""
        if hasattr(self.core, "deep_check_after_usb"):
            self.core.deep_check_after_usb()
        self.connect_usb()

    def repair_card(self) -> None:
        self._action("repair_card")

    def name_fixes(self) -> list:
        fn = getattr(self.core, "name_fixes", None)
        return fn() if fn is not None else []

    def fix_names(self, fixes: list) -> list:
        return self.core.fix_names(fixes)

    # --- where PSPURP is on the stick ---
    def _pull_install(self) -> None:
        fn = getattr(self.core, "install_location", None)
        if fn is None:
            return
        where, cats = fn()
        note = self.core.install_note() if hasattr(self.core, "install_note") else ""
        waiting = self.install.waiting_usb and not note and self.status.connection != USB
        go, dev = self.core.install_storage() if hasattr(self.core, "install_storage") else (False, "")
        cur = InstallView(where, list(cats), note or (self.install.note if waiting else ""), waiting, go, dev)
        if cur != self.install:
            self.install = cur
            self.install_changed.emit()

    def move_storage(self, dev: str) -> None:
        """PSP Go: move PSPURP to its internal storage ("ef0") or the Memory Stick ("ms0")."""
        fn = getattr(self.core, "request_storage_move", None)
        if fn is None:
            return
        self.install = replace(self.install, note=fn(dev), waiting_usb=False)
        self.install_changed.emit()

    def move_install(self, category: str) -> None:
        """Move PSPURP into ``category`` (a CAT_ folder, "" = PSP/GAME itself). Over the link the PSP switches to
        USB drive mode first: its own file system can't move a folder to another folder."""
        fn = getattr(self.core, "request_install_move", None)
        if fn is None:
            return
        why = fn(category)
        if why == "usb":
            self.install = replace(self.install, waiting_usb=True,
                                   note="The PSP switches to USB drive mode, then PSPURP moves (a few seconds).")
            self.install_changed.emit()
            self.connect_usb()
            return
        self.install = replace(self.install, note=why, waiting_usb=False)
        self.install_changed.emit()

    # --- On your PSP ---
    def _pull_on_psp(self) -> None:
        rows = []
        for g in self.core.on_psp():
            rows.append(OnPspRow(g.key, g.title, g.system, g.size_bytes, g.state, g.in_library, g.saves,
                                 g.icon_png or (g.icon_path or b""), g.removal, g.removal_note(g.removal_keep),
                                 getattr(g, "note", ""), getattr(g, "rebuild", "") or "", g.game_id or "",
                                 **self._rb(g.game_id or "")))
        self.on_psp = rows
        self.on_psp_as_of = self.core.on_psp_as_of()
        self.on_psp_error = self.core.card_op_error()
        self.on_psp_changed.emit()

    def card_key(self) -> str:
        return self.core.card_key()

    def remove_from_psp(self, keys, delete_saves: bool = False, card: Optional[str] = None) -> None:
        """Queue removals for the next Sync; saves stay on the PSP unless ``delete_saves`` (then library games'
        saves are backed up to this PC first). ``card``: the card_key() of the list he picked them from."""
        if not self.core.request_removal(list(keys), keep_saves=not delete_saves, card=card):
            self.on_psp_error = OTHER_CARD
            self.on_psp_changed.emit()

    def cancel_removal(self, key: str) -> None:
        self.core.cancel_removal(key)

    def add_to_library(self, key: str, then_remove: bool = False, card: Optional[str] = None) -> None:
        if not self.core.add_to_library(key, then_remove, card=card):
            self.on_psp_error = OTHER_CARD if card not in (None, self.card_key()) else \
                "Connect the PSP first (and wait for the sync to finish)."
            self.on_psp_changed.emit()

    def rebuild_needs_file(self, game_id: str) -> str:
        if self.rebuilds is None or not self.rebuilds.needs_file(game_id):
            return ""
        return self.rebuilds.ctx.library.get(game_id).title

    def rebuild(self, game_id: str, path: str = "") -> None:
        """Rebuild a Ren'Py game an older PSPURP converted (queued in the app's RebuildQueue)."""
        if self.rebuilds is not None:
            self.rebuilds.enqueue([game_id], path)
        else:
            self._action("rebuild", game_id)

    def cancel_rebuild(self, game_id: str) -> None:
        if self.rebuilds is not None:
            self.rebuilds.cancel(game_id)

    # --- rebuilds -> rows ---
    def _rb(self, game_id: str) -> dict:
        """The rebuild fields of a row for ``game_id`` (empty when it has none)."""
        it = self.rebuilds.item_for(game_id) if (self.rebuilds is not None and game_id) else None
        if it is None:
            return {}
        return dict(rb_state=it.state, rb_progress=it.fraction, rb_text=it.label())

    def _on_rebuilds(self) -> None:
        """A rebuild was queued / started / ended / cancelled: every row it concerns shows it."""
        self._pull_changes()
        self.changes_changed.emit()
        if hasattr(self.core, "on_psp"):
            self._pull_on_psp()

    def _on_rebuild_progress(self, it) -> None:
        fields = self._rb(it.game_id)
        for i, c in enumerate(self.changes):
            if c.game_id == it.game_id:
                self.changes[i] = replace(c, **fields)
                self.item_changed.emit(c.key)
        rows = [i for i, r in enumerate(self.on_psp) if r.game_id == it.game_id]
        for i in rows:
            self.on_psp[i] = replace(self.on_psp[i], **fields)
        if rows:
            self.on_psp_changed.emit()

    def retry(self, key: str = "") -> None:
        if not key:
            self.error = ""
            self.error_changed.emit()
            self.core.library_changed()
            return
        self._run.pop(key, None)
        self._run.pop(key + "#msg", None)
        it = self.core.item(key)
        if it is None or it.selected or not it.asked:      # (the row may ask something else by now)
            self.core.set_selected(key, True)
        self.core.sync(keys={key})


def _disk_usage(root) -> Optional[tuple[int, int]]:
    try:
        du = shutil.disk_usage(root)
    except OSError:
        return None
    return du.free, du.total
