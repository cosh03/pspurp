"""Game updates from itch.io (core/game_updates.py) for the UI: the quiet daily check, "Check for game updates"
from the Library's More menu, and the Update action (one game or all) used by the library and game details."""
from __future__ import annotations

import time
from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QWidget

from pspurp.core import game_updates as gu

from .context import AppContext
from .jobs import Job, alive, guarded
from .widgets import confirm, name_list, show_error, show_info

START_DELAY_MS = 20_000
TICK_MS = 60 * 60 * 1000        # look once an hour whether a day has passed (the app may stay open for days)
AUTO_DELAY = 2.0                # seconds between itch requests in the quiet check
MANUAL_DELAY = 0.5              # … and when the player asked (still gentle with a big library)


class GameUpdates(QObject):
    """One per window (``ctx.game_updates``). ``changed`` fires when the set of games with an update changes,
    ``busy_changed`` while a check or an update runs."""

    changed = Signal()
    busy_changed = Signal(bool)

    def __init__(self, ctx: AppContext, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.check_job: Optional[Job] = None
        self.update_job: Optional[Job] = None
        self.updating: list[str] = []
        self._manual_check = False      # the running check is one the player asked for (not the quiet daily one)
        self._after_check = None        # what the player asked for while the quiet check ran: runs when it ends
        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(self.auto_check)
        ctx.itch_changed.connect(self._itch_changed)   # bound slots on ctx: no lambda keeps this alive
        ctx.game_updates = self

    def _itch_changed(self, *_) -> None:
        QTimer.singleShot(5000, self.auto_check)

    def start(self) -> None:
        QTimer.singleShot(START_DELAY_MS, self.auto_check)
        self.timer.start()

    def stop(self) -> None:
        self._after_check = None
        for job in (self.check_job, self.update_job):
            if job is not None:
                job.cancel()

    @property
    def busy(self) -> bool:
        return self.check_job is not None or self.update_job is not None

    @property
    def checking(self) -> bool:
        """A check the player asked for runs (or waits for the quiet daily check to stop)."""
        return (self.check_job is not None and self._manual_check) or self._after_check is not None

    @property
    def can_check(self) -> bool:
        """The player may ask for a check now: the quiet daily check gives way, an update or their own check doesn't."""
        return self.update_job is None and not self.checking

    def _free_for(self, again, parent: QWidget | None) -> bool:
        """True when a check the player asked for can start right now. A quiet daily check running is cancelled and
        ``again`` runs once it has ended (asking used to do nothing until it finished, which can take minutes)."""
        if self.update_job is not None:
            show_info(parent, "Updating games", "Games are being updated right now. Check again when they're done.")
            return False
        if self.check_job is None:
            return True
        if not self.checking:
            self._after_check = again
            self.check_job.cancel()
            self.busy_changed.emit(True)
        return False

    def pending(self) -> list:
        try:
            return gu.pending_updates(self.ctx.library)
        except RuntimeError:
            return []

    # --- checking ---------------------------------------------------------
    def auto_check(self) -> None:
        """Quiet: on by default (Settings › Updates), at most once a day, only games the index says changed."""
        s = self.ctx.settings
        if not s.game_updates or not self.ctx.itch_token or self.busy:
            return
        if time.time() - float(s.game_updates_at or 0) < gu.DAILY:
            return
        self._check(manual=False)

    def check_now(self, parent: QWidget | None = None) -> None:
        """Library › More › Check for game updates: every itch download, with a result message."""
        if not self.ctx.itch_token:
            show_error(parent, "Sign in to itch.io first (Settings › itch.io account), then check again.",
                       title="Can't check for updates")
            return
        if not any(gu.is_itch_download(r) for r in self.ctx.library.games()):
            show_info(parent, "No itch.io games", "None of your games was downloaded from itch.io through PSPURP, "
                                                  "so there is nothing to check.")
            return
        if self._free_for(lambda: self.check_now(parent), parent):
            self._check(manual=True, parent=parent)

    def check_one(self, game_id: str, parent: QWidget | None = None) -> None:
        """Game details › Check now: this game only; the details show the answer (no message box)."""
        if game_id not in self.ctx.library:
            return
        if not self.ctx.itch_token:
            show_error(parent, "Sign in to itch.io first (Settings › itch.io account), then check again.",
                       title="Can't check for updates")
            return
        if self._free_for(lambda: self.check_one(game_id, parent), parent):
            self._check(manual=True, parent=parent, recs=[self.ctx.library.get(game_id)], quiet=True)

    def _check(self, manual: bool, parent: QWidget | None = None, recs=None, quiet: bool = False) -> None:
        lib = self.ctx.library
        if recs is None and manual:
            recs = gu.candidates(lib, force=True)
        if not manual:
            self.ctx.settings.game_updates_at = time.time()
            try:
                self.ctx.settings.save()        # no settings_changed: nothing on screen depends on it
            except OSError:
                pass
        if recs is not None and not recs:
            return
        token, http = self.ctx.itch_token, self.ctx.itch_http

        def work(progress=None, cancel=None):
            from pspurp.core.itch import ItchClient
            from pspurp.core.itch_automatch import ThrottledHttp
            todo = recs
            if todo is None:      # the quiet check: only games whose itch page changed (index), off the UI thread
                from pspurp.core import game_index
                try:
                    index = game_index.default_index()
                except Exception:  # noqa: BLE001 - no index: the weekly fallback still works
                    index = None
                todo = gu.candidates(lib, index)
            if not todo:
                return gu.CheckResult()
            h = ThrottledHttp(http, MANUAL_DELAY if manual else AUTO_DELAY, cancel=cancel)
            return gu.check_games(ItchClient(token, h), lib, todo, progress, cancel)

        job = Job(work, work="checking games for updates")
        # app-wide, but it goes with the window; the asking page may be gone (its messages then have no parent)
        job.finished_ok.connect(guarded(self, lambda res: self._checked(res, manual and not quiet, parent)))
        job.failed.connect(guarded(self, lambda m, d: self._check_failed(m, d, manual, parent)))
        job.cancelled.connect(guarded(self, self._check_ended))
        self.check_job = job
        self._manual_check = manual
        self.busy_changed.emit(True)
        job.start()

    def _check_ended(self) -> None:
        self.check_job = None
        self._manual_check = False
        then, self._after_check = self._after_check, None
        self.busy_changed.emit(self.busy)
        if then is not None:
            then()

    def _check_failed(self, msg: str, details: str, manual: bool, parent) -> None:
        self._check_ended()
        if manual:
            show_error(parent, msg, details, title="Couldn't check for updates")

    def _checked(self, res: gu.CheckResult, manual: bool, parent) -> None:
        self._check_ended()
        if res.found or manual:
            self.ctx.library_changed.emit()
        self.changed.emit()
        if not manual:
            return
        if res.signed_out:
            show_error(parent, "Your itch.io sign-in no longer works. Sign in again in Settings › itch.io account.",
                       title="Couldn't check for updates")
            return
        pend = self.pending()
        failed = ("\n" + name_list((f"{t}: {m}" for t, m in res.failed.items()), limit=5, sep="\n")) if res.failed else ""
        if not pend:
            show_info(parent, "All up to date", f"Checked {res.checked} itch.io game{'s' if res.checked != 1 else ''}: "
                      "no newer versions." + (f"\n\nSome couldn't be checked:{failed}" if failed else ""))
            return
        names = name_list((f"“{r.title}”" for r in pend), limit=6)
        n = len(pend)
        if confirm(parent, "Updates available",
                   f"{n} game{'s have' if n != 1 else ' has'} a newer version on itch.io: {names}.\n\nUpdating keeps "
                   "your saves, controls, notes and cover. The next sync puts the new versions on the PSP."
                   + (f"\n\nSome couldn't be checked:{failed}" if failed else ""),
                   yes=f"Update {'all ' if n > 1 else ''}now"):
            self.update([r.id for r in pend], parent)

    # --- updating ---------------------------------------------------------
    def update(self, game_ids: list[str], parent: QWidget | None = None, done=None) -> None:
        """Download and put in place the newer versions, one after the other, in the background."""
        if self.update_job is not None:
            show_info(parent, "Updating", "Other games are being updated right now. Try again when they're done.")
            return
        client = self.ctx.itch_client()
        if client is None:
            show_error(parent, "Sign in to itch.io first (Settings › itch.io account), then try again.",
                       title="Can't update")
            return
        ids = [g for g in game_ids if g in self.ctx.library and g not in self.ctx.busy]
        if not ids:
            return
        lib, rtp, auto = self.ctx.library, self.ctx.settings.rtp_path, self.ctx.settings.auto_rtp
        job = Job(gu.update_many, client, lib, ids, rtp_dir=rtp, auto_rtp=auto)
        self.updating = ids
        for g in ids:
            self.ctx.set_busy(g, True)

        ctx = self.ctx

        def ended() -> bool:
            """The games' busy flags always clear (also when this went with its window); False: it's gone."""
            for g in ids:
                ctx.set_busy(g, False)
            self.update_job = None
            self.updating = []
            ctx.library_changed.emit()
            if not alive(self):
                return False
            self.changed.emit()
            self.busy_changed.emit(self.busy)
            return True

        def ok(result) -> None:
            if not ended():
                return
            notes, failed = result
            if done is not None:
                done(notes, failed)
            if failed:
                show_error(parent, name_list((f"{t}: {m}" for t, m in failed.items()), sep="\n"),
                           title="Some games couldn't be updated" if len(failed) > 1 or notes else "Couldn't update")
            elif notes:
                show_info(parent, "Updated", name_list(notes, sep="\n") + "\n\nThe next sync puts the new version"
                          + ("s" if len(notes) > 1 else "") + " on the PSP. Your saves stay where they are.")

        def bad(msg, details) -> None:
            if ended():
                show_error(parent, msg, details, title="Couldn't update")

        job.finished_ok.connect(ok)
        job.failed.connect(bad)
        job.cancelled.connect(ended)
        self.update_job = job
        self.busy_changed.emit(True)
        job.start()
