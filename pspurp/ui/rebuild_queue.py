""""Rebuild for the PSP" in the background, one game at a time, in order. Owned by the AppContext so the PSP page
(Changes list, On your PSP) and the game page all show the same state: Queued, then a bar with the step
(downloading from itch.io → unpacking → converting) and its percentage, a Cancel button, and at the end the row
going back to normal, or the error in place. The work itself is the unchanged ``storage.rebuild`` job.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from PySide6.QtCore import QObject, QTimer, Signal

from pspurp.core import originals_store, storage

from .jobs import Job

QUEUED, DONE, FAILED = "queued", "done", "failed"
DOWNLOADING, UNPACKING, CONVERTING = storage.DOWNLOADING, storage.UNPACKING, storage.CONVERTING
RUNNING = (DOWNLOADING, UNPACKING, CONVERTING)
ACTIVE = (QUEUED, *RUNNING)
DONE_LINGER_MS = 8000     # "Rebuilt ✓" stays this long (the PSP page's new plan arrives meanwhile)

PHASE_LABEL = {DOWNLOADING: "Downloading from itch.io", UNPACKING: "Unpacking", CONVERTING: "Converting"}


@dataclass
class RebuildItem:
    game_id: str
    title: str
    source: str = ""          # "kept" / "file" / "itch" (rebuild_source)
    path: str = ""            # the download the user picked for it ("" = from ``source``)
    state: str = QUEUED
    fraction: float = 0.0
    message: str = ""         # the pipeline's own step text ("Converting the visual novel for the PSP…")
    error: str = ""
    details: str = ""         # a traceback for an unexpected error

    @property
    def active(self) -> bool:
        return self.state in ACTIVE

    @property
    def running(self) -> bool:
        return self.state in RUNNING

    def label(self) -> str:
        """One line for a row / the game page: "Converting… 34%", "Queued", "Rebuilt ✓", "Rebuild failed: …"."""
        if self.state == QUEUED:
            return "Queued for rebuild"
        if self.state in RUNNING:
            if self.message == "Stopping…":
                return "Stopping…"
            return f"Rebuilding: {PHASE_LABEL[self.state]}… {int(self.fraction * 100)}%"
        if self.state == DONE:
            return "Rebuilt ✓ The next sync copies the new build."
        if self.state == FAILED:
            return f"Rebuild failed: {self.error}"
        return ""


@dataclass
class RebuildSummary:
    """What a finished run of rebuilds says: ``line`` for the main window's notice bar, ``full`` (+ ``details``,
    ``title``) for its "Details…" box."""
    kind: str            # ok / warn (some failed) / danger (all failed)
    line: str
    full: str
    title: str
    details: str = ""
    failed: bool = False
    has_notes: bool = False


def rebuild_summary(items: list) -> Optional[RebuildSummary]:
    """The summary of a drained run (None for an empty one): a few names, then "and N more"."""
    from .widgets import name_list
    if not items:
        return None
    done = [it for it in items if it.state == DONE]
    failed = [it for it in items if it.state != DONE]
    done_names = name_list((it.title for it in done), 6)
    build = "build" if len(done) == 1 else "builds"
    lines = [f"Rebuilt: {done_names}. The next sync copies the new {build} to the PSP."] if done else []
    notes = [it.message for it in done if it.message] + [f"{it.title}: {it.error}" for it in failed]
    if notes:
        lines.append(name_list(notes, 8, "\n"))      # a big run must not make the box taller than the screen
    full = "\n".join(lines)
    if not failed:
        return RebuildSummary("ok", lines[0], full, "Rebuild finished", has_notes=bool(notes))
    bad = name_list((it.title for it in failed), 4)
    line = (f"Rebuilt {done_names}; {bad} didn't work." if done else
            f"Rebuild didn't work: {bad}.")
    return RebuildSummary("warn" if done else "danger", line, full,
                          "Rebuild didn't work" if not done else "Some rebuilds didn't work",
                          "\n\n".join(it.details for it in failed if it.details), failed=True, has_notes=True)


class RebuildQueue(QObject):
    changed = Signal()          # an item was added / removed / changed state
    progress = Signal(object)   # RebuildItem: its percentage or step moved on
    ended = Signal(object)      # RebuildItem: DONE or FAILED
    drained = Signal(list)      # the queue ran dry: the items of that run (DONE / FAILED), for one summary

    def __init__(self, ctx, runner: Optional[Callable] = None) -> None:
        super().__init__(ctx)
        self.ctx = ctx
        self.runner = runner or storage.rebuild          # tests swap in a fake
        self.items: list[RebuildItem] = []
        self.job: Optional[Job] = None
        self._run: list[RebuildItem] = []                # ended since the queue was last empty
        self._hold = False                               # enqueue() is adding games: no summary yet

    # --- what's there ---------------------------------------------------------------
    def item_for(self, game_id: str) -> Optional[RebuildItem]:
        return next((it for it in self.items if it.game_id == game_id), None)

    def pending(self) -> list[RebuildItem]:
        return [it for it in self.items if it.active]

    @property
    def running(self) -> Optional[RebuildItem]:
        return next((it for it in self.items if it.running), None)

    # --- actions ----------------------------------------------------------------------
    def needs_file(self, game_id: str) -> bool:
        """Only the user knows where this game's original download is: ask for it first (storage_ui.pick_original)."""
        from pspurp.core.systems import base as R
        have = self.item_for(game_id)
        if game_id not in self.ctx.library or (have is not None and have.active):
            return False
        return not R.rebuild_source(self.ctx.library.get(game_id), self.ctx.library.game_dir(game_id))

    def enqueue(self, game_ids, path: str = "") -> list[RebuildItem]:
        """Queue games for a rebuild (a game already waiting or running stays as it is), one game from the download
        at ``path``. A game that can't be rebuilt here (no download on this PC and not from itch.io, or not signed in)
        fails at once, in place."""
        from pspurp.core.systems import base as R
        out = []
        self._hold = True
        try:
            self._add(game_ids, out, R, path)
        finally:
            self._hold = False
        self.changed.emit()
        self._kick()
        self._check_drained()
        return out

    def _add(self, game_ids, out: list, R, path: str = "") -> None:
        for gid in game_ids:
            have = self.item_for(gid)
            if have is not None and have.active:
                out.append(have)
                continue
            if gid not in self.ctx.library:
                continue
            if have is not None:
                self.items.remove(have)
            rec = self.ctx.library.get(gid)
            it = RebuildItem(gid, rec.title, "file" if path else R.rebuild_source(
                rec, self.ctx.library.game_dir(gid) if getattr(rec, "system", "") == "godot" else None), path)
            self.items.append(it)
            out.append(it)
            if not it.source:
                self._fail(it, R.NO_SOURCE)
            elif gid in self.ctx.busy:
                self._fail(it, "Something else is working on this game right now. Try again when it's done.")
            elif it.source == "itch" and self.ctx.itch_client() is None:
                self._fail(it, "Sign in to itch.io first (Settings › itch.io account) so PSPURP can download "
                               "the game again.")
            else:
                self.ctx.set_busy(gid, True)

    def cancel(self, game_id: str) -> None:
        """A waiting game leaves the queue; the running rebuild stops (the game stays as it was)."""
        it = self.item_for(game_id)
        if it is None or not it.active:
            return
        if it.running and self.job is not None:
            self.job.cancel()
            it.message = "Stopping…"
            self.progress.emit(it)
            return
        self.items.remove(it)
        self.ctx.set_busy(game_id, False)
        self.changed.emit()
        self._check_drained()

    def cancel_all(self, game_ids) -> None:
        """Stop these games: the waiting ones first, so none of them starts when the running one ends."""
        items = [it for it in map(self.item_for, game_ids) if it is not None and it.active]
        for it in sorted(items, key=lambda it: it.running):
            self.cancel(it.game_id)

    def _drop_waiting_for_disk(self) -> None:
        """The disk with the originals went: the games that wait for theirs would each fail the same way."""
        from pspurp.core import godot_convert
        for it in [x for x in self.items if x.state == QUEUED and x.source == "kept"]:
            if godot_convert.source_away(self.ctx.library.game_dir(it.game_id)):
                self.items.remove(it)
                self.ctx.set_busy(it.game_id, False)

    def dismiss(self, game_id: str) -> None:
        it = self.item_for(game_id)
        if it is not None and not it.active:
            self.items.remove(it)
            self.changed.emit()

    def stop_for_quit(self) -> None:
        if self.job is not None:
            self.job.cancel()

    # --- the worker -----------------------------------------------------------------------
    def _kick(self) -> None:
        if self.job is not None or getattr(self.ctx, "library_moving", False):   # end_library_move kicks again
            return
        it = next((x for x in self.items if x.state == QUEUED), None)
        if it is None:
            return
        it.state = DOWNLOADING if it.source == "itch" else CONVERTING if it.source == "kept" else UNPACKING
        it.fraction, it.message = 0.0, ""
        job = Job(self.runner, self.ctx.itch_client(), self.ctx.library, it.game_id,
                  rtp_dir=self.ctx.settings.rtp_path, work="a rebuild for the PSP",
                  **({"path": it.path} if it.path else {}))
        job.item = it
        job.progress.connect(self._progress)
        job.finished_ok.connect(self._done)
        job.failed.connect(self._failed)
        job.cancelled.connect(self._cancelled)
        self.job = job
        self.changed.emit()
        job.start()

    def _item(self) -> Optional[RebuildItem]:
        job = self.sender()
        if job is None or job is not self.job:
            return None
        return job.item

    def _progress(self, fraction: float, message: str) -> None:
        it = self._item()
        if it is None or it.message == "Stopping…":
            return
        before = (it.state, int(it.fraction * 100), it.message)
        if fraction >= 0:
            it.fraction = max(it.fraction, min(1.0, fraction))
            it.state = storage.rebuild_phase(it.source, it.fraction)
        it.message = message or it.message
        if (it.state, int(it.fraction * 100), it.message) != before:
            self.progress.emit(it)

    def _end(self, it: RebuildItem) -> None:
        self.job = None
        self.ctx.set_busy(it.game_id, False)
        self.ctx.library_changed.emit()        # the library page, the game page and the PSP page's plan

    def _done(self, note) -> None:
        it = self._item()
        if it is None:
            return
        it.state, it.fraction, it.message = DONE, 1.0, str(note or "")
        self._end(it)
        self._ended(it)
        QTimer.singleShot(DONE_LINGER_MS, lambda: self._linger_over(it))

    def _failed(self, message: str, details: str) -> None:
        it = self._item()
        if it is None:
            return
        it.state, it.error, it.details = FAILED, message or "The rebuild didn't work.", details
        if getattr(self.job.error, "kind", "") in (originals_store.AWAY, originals_store.OTHER):
            self._drop_waiting_for_disk()
        self._end(it)
        self._ended(it)

    def _cancelled(self) -> None:
        it = self._item()
        if it is None:
            return
        if it in self.items:
            self.items.remove(it)
        self._end(it)
        self.changed.emit()
        self._kick()
        self._check_drained()

    def _fail(self, it: RebuildItem, message: str, details: str = "") -> None:
        it.state, it.error, it.details = FAILED, message, details
        self._ended(it)

    def _ended(self, it: RebuildItem) -> None:
        self._run.append(it)
        self.changed.emit()
        self.ended.emit(it)
        if not self._hold:
            self._kick()
        self._check_drained()

    def _check_drained(self) -> None:
        if not self._hold and self.job is None and not self.pending() and self._run:
            run, self._run = self._run, []
            self.drained.emit(run)

    def _linger_over(self, it: RebuildItem) -> None:
        if it.state == DONE and it in self.items:
            self.items.remove(it)
            self.changed.emit()
