"""Original downloads kept in another folder (core/originals_store.py): the app's one mover and its place in Settings."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QVBoxLayout, QWidget

from pspurp.core import human_size, originals_store as store_mod, plural
from pspurp.core.originals_store import Leftovers, MoveResult, Status, Store

from .jobs import Job, guarded
from .widgets import (ProgressPanel, button, confirm, confirm_check, edge_note, muted_label, primary_button,
                      section_label, show_error, show_info, warn_label)

SETTLE_MS = 60_000               # after a game was added: once things are quiet
AGAIN_MS = 15 * 60_000           # originals that wait for their disk


class OriginalsMover(QObject):
    """Moves originals out or back, one move at a time (``ctx.originals``). With the setting on, those of new games
    follow by themselves; without the disk they wait."""

    changed = Signal()                       # a move started or ended
    progress = Signal(float, str)
    ended = Signal(object, str, bool)        # MoveResult | None (stopped by the owner), error text, asked for by hand

    def __init__(self, ctx) -> None:
        super().__init__(ctx)
        self.ctx = ctx
        self.job: Optional[Job] = None
        self._note: Optional[Job] = None             # tells the folder's list what this library needs
        self._told: set[str] = set()                 # folders told since the start
        self.back = self.by_hand = False
        self._soon = QTimer(self)
        self._soon.setSingleShot(True)
        self._soon.setInterval(SETTLE_MS)
        self._soon.timeout.connect(self.follow)
        self._again = QTimer(self)
        self._again.setInterval(AGAIN_MS)
        self._again.timeout.connect(self.follow)
        self._again.start()
        ctx.library_changed.connect(self._soon.start)

    @property
    def store(self) -> Optional[Store]:
        return store_mod.store_for(self.ctx.settings)

    def follow(self) -> None:
        """New games' originals go after the others. A library that was copied, restored or changed says in the folder
        what it needs, which only sorts what is offered there to delete."""
        if self.job is not None or self._note is not None or self.ctx.sync_active or self.ctx.library_busy():
            return                                       # the timer comes round again
        lib = self.ctx.library
        if self.ctx.settings.originals_on and self.store is not None and store_mod.pending(lib):
            self._start(back=False, by_hand=False)
        elif store := store_mod.unnoted(lib, self._told):
            self._note = job = Job(store_mod.note_library, lib, store, work="noting where original downloads are")

            def ended(*_a) -> None:                      # (without the disk: again next time)
                self._note = None
            job.finished_ok.connect(lambda *_a: self._told.add(store.id))
            for s in (job.finished_ok, job.failed, job.cancelled):
                s.connect(ended)
            job.start()

    def move_out(self) -> None:
        self._set(originals_on=True)
        self._start(back=False, by_hand=True)

    def move_back(self) -> None:
        self._set(originals_on=False)
        self._start(back=True, by_hand=True)

    def cancel(self) -> None:
        if self.job is not None:
            self._set(originals_on=False)                # stopped is stopped: it doesn't start again by itself
            self.job.cancel()

    def pause(self) -> None:
        """Something is about to replace the library: end a running move (the rest goes later). Doesn't wait: what
        comes next does (originals_store.library_lock)."""
        for job in (self.job, self._note):
            if job is not None:
                job.cancel()

    def _set(self, **kw) -> None:
        for k, v in kw.items():
            setattr(self.ctx.settings, k, v)
        self.ctx.save_settings()

    def _start(self, back: bool, by_hand: bool) -> None:
        if self.job is not None or self.ctx.library_moving:
            return
        if self._note is not None:
            self._note.cancel()
        busy = self.ctx.busy
        kw = {"skip": lambda gid: gid in busy, "work": "moving the original downloads"}
        self.back, self.by_hand = back, by_hand
        self.job = Job(store_mod.move_back, self.ctx.library, **kw) if back else \
            Job(store_mod.move_out, self.ctx.library, self.store, **kw)
        self.job.progress.connect(self.progress)
        self.job.finished_ok.connect(self._done)
        self.job.failed.connect(lambda m, d: self._end(None, f"{m}\n\n{d}".strip()))
        self.job.cancelled.connect(lambda: self._end(None, ""))
        self.job.start()
        self.changed.emit()

    def _done(self, res: MoveResult) -> None:
        self._end(res, "")                               # (the folder stays known: the zips are there until deleted)

    def forget(self) -> None:
        self._set(originals_dir="", originals_id="", originals_on=False)

    def _end(self, res: Optional[MoveResult], error: str) -> None:
        self.job = None
        self.changed.emit()
        self.ended.emit(res, error, self.by_hand)


class ReconvertLine(QWidget):
    """"12 games need converting again" under the pages, with one button for all of them: after a player update, for
    games whose original is kept in another folder (a sync converts the others, it never uses that disk). What is
    left is read from the games, so a stopped run goes on where it was, also after a restart."""

    def __init__(self, ctx, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.due: list[str] = []
        self.missing = ""                            # why the disk can't be used, "" = it can (or nobody knows yet)
        self.batch: list[str] = []                   # the games of the running "Convert them all"
        self._later: set[str] = set()
        self._job: Optional[Job] = None
        self._stale = False
        row = QHBoxLayout(self)
        row.setContentsMargins(4, 6, 4, 6)
        row.setSpacing(10)
        self.note = edge_note("warn", "")
        row.addWidget(self.note, 1)
        self.go_btn = primary_button("Convert them all")
        self.go_btn.clicked.connect(self._go)
        self.later_btn = button("Later", kind="Flat")
        self.later_btn.clicked.connect(self._not_now)
        self.stop_btn = button("Stop")
        self.stop_btn.clicked.connect(self._stop)
        for b in (self.go_btn, self.stop_btn, self.later_btn):
            row.addWidget(b)
        self.hide()
        self._soon = QTimer(self)
        self._soon.setSingleShot(True)
        self._soon.setInterval(1500)
        self._soon.timeout.connect(self.refresh)
        self._soon.start()
        self._recheck = QTimer(self)                 # the disk came back?
        self._recheck.setInterval(60_000)
        self._recheck.timeout.connect(self.refresh)
        ctx.library_changed.connect(self._soon.start)
        ctx.rebuilds.changed.connect(self._queue_changed)
        ctx.rebuilds.progress.connect(self._progressed)

    def refresh(self) -> None:
        """Which games, then whether their disk is there: both off the UI thread, the disk only when it is needed."""
        if self.batch:
            return                                   # read when it ends
        if self._job is not None:
            self._stale = True
            return
        lib = self.ctx.library
        self._read(lambda: store_mod.to_convert(lib), self._found)

    def _read(self, fn, done) -> None:
        self._job = job = Job(fn, with_progress=False)

        def ended(r=None, *_details) -> None:
            self._job = None
            if job.error is None:
                done(r)
            if self._stale and self._job is None:
                self._stale = False
                self.refresh()
        job.finished_ok.connect(guarded(self, ended))
        job.failed.connect(guarded(self, ended))
        job.start()

    def _found(self, due: list[str]) -> None:
        self.due = due
        if not due:
            self.missing = ""
        self._draw()
        rec = store_mod.away(self.ctx.library.entry_dir(due[0])) if due else {}
        if rec:
            store = store_mod.place_of(rec)
            self._read(lambda: store_mod.answers(store), self._answered)

    def _progressed(self, _item) -> None:
        if self.batch:
            self._draw()

    def _answered(self, missing: str) -> None:
        self.missing = missing
        self._draw()

    def _draw(self) -> None:
        rq = self.ctx.rebuilds
        if self.batch:
            left = [it for it in map(rq.item_for, self.batch) if it is not None and it.active]
            now = next((it for it in left if it.running), None)
            stopping = now is not None and now.message == "Stopping…"
            text = f"Converting {len(self.batch) - len(left) + 1} of {len(self.batch)}" + (
                f": “{now.title}” {int(now.fraction * 100)}%" if now is not None else "…")
            self._set("accent", "Stopping…" if stopping else text, stop=not stopping)
            return
        n = len(self.due)
        text = f"{plural(n, 'game')} need{'s' if n == 1 else ''} converting again for the newer PSP player."
        if self.missing:
            text += " " + self.missing.replace("Connect it, then try again.", "Connect it first.")
        self.go_btn.setText("Check again" if self.missing else "Convert it" if n == 1 else "Convert them all")
        self._set("warn", text, stop=False)
        self.setVisible(bool(set(self.due) - self._later))
        self._recheck.start() if self.missing and self.isVisibleTo(self.parentWidget()) else self._recheck.stop()

    def _set(self, kind: str, text: str, stop: bool) -> None:
        self.note.set_kind(kind)
        self.note.label.setText(text)
        self.stop_btn.setVisible(bool(self.batch))
        self.stop_btn.setEnabled(stop)
        self.go_btn.setVisible(not self.batch)
        self.later_btn.setVisible(not self.batch)
        if self.batch:
            self.show()

    def _go(self) -> None:
        if self.missing:
            self.note.label.setText("Looking for the disk with the original files…")
            self.refresh()
            return
        lib = self.ctx.library
        ids = [g for g in self.due if g in lib and g not in self.ctx.busy]
        self.batch = ids
        self.ctx.rebuilds.enqueue(ids)
        self._queue_changed()

    def _stop(self) -> None:
        self.ctx.rebuilds.cancel_all(list(self.batch))
        self._draw()

    def _not_now(self) -> None:
        self._later |= set(self.due)
        self._draw()

    def _queue_changed(self) -> None:
        if not self.batch:
            return
        if any(it is not None and it.active for it in map(self.ctx.rebuilds.item_for, self.batch)):
            self._draw()
            return
        self.batch = []
        self.refresh()


def result_text(res: MoveResult, back: bool) -> str:
    """How a move ended, in a few sentences."""
    n = plural(len(res.moved), "game")
    out = [f"The original files of {n} are {'back on this PC' if back else 'there now'}." if res.moved else
           "Nothing was moved."]
    if not back and res.freed:
        out[0] += f" That freed {human_size(res.freed)} here."
    if res.shared:
        out.append(f"{human_size(res.shared)} more stay taken: other folders on this disk hold the same files "
                   "(hard links), and the room comes free when those are deleted too.")
    if back and res.moved:
        out.append("The copies in the other folder stay until you delete them: the line under “Original downloads” says "
                   "how much room they take.")
    if res.stopped:
        out.append(res.stopped)
    if res.failed:
        out.append("Left as they were:\n" + "\n".join(f"“{t}”: {why}" for t, why in res.failed[:6])
                   + (f"\nand {len(res.failed) - 6} more" if len(res.failed) > 6 else ""))
    return "\n\n".join(out)


class OriginalsRow(QWidget):
    """Settings › Where the library is stored › Original downloads."""

    def __init__(self, ctx, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.mover = ctx, ctx.originals
        self.status: Optional[Status] = None
        self._job: Optional[Job] = None              # reads the state, or looks at a picked folder
        self._stale = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 8, 0, 0)
        lay.setSpacing(10)
        lay.addWidget(section_label("Original downloads"))
        lay.addWidget(muted_label(
            "PSPURP keeps the download of a Godot game to convert it again for newer players. These can live in another "
            "folder, on a second disk or a server. Games, saves and covers stay on this PC, and playing and syncing "
            "never need that disk: only converting a game again does."))
        self.state = muted_label("")
        lay.addWidget(self.state)
        self.warn = warn_label("")
        self.warn.setVisible(False)
        lay.addWidget(self.warn)
        self.left: Optional[Leftovers] = None
        self.left_row = QWidget()
        lrow = QHBoxLayout(self.left_row)
        lrow.setContentsMargins(0, 0, 0, 0)
        self.left_label = muted_label("")
        lrow.addWidget(self.left_label, 1)
        self.del_btn = button("Delete them…")
        self.del_btn.clicked.connect(self._delete_left)
        lrow.addWidget(self.del_btn)
        self.left_row.setVisible(False)
        lay.addWidget(self.left_row)
        row = QHBoxLayout()
        self.out_btn = button("Keep them in another folder…", "folder")
        self.now_btn = button("Move them now")
        self.back_btn = button("Bring them back…")
        self.find_btn = button("Choose where it is now…", "folder")
        for b, fn in ((self.out_btn, self._choose), (self.now_btn, self._move_now), (self.back_btn, self._bring_back),
                      (self.find_btn, self._choose)):
            b.clicked.connect(fn)
            b.setVisible(False)
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self.panel = ProgressPanel()
        self.panel.setVisible(False)
        self.panel.cancel_requested.connect(self.mover.cancel)
        lay.addWidget(self.panel)
        self.mover.progress.connect(self.panel.update_progress)
        self.mover.changed.connect(self._moving_changed)
        self.mover.ended.connect(self._ended)
        ctx.library_changed.connect(self.refresh)
        self._moving_changed()

    # --- what is where ----------------------------------------------------------
    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self.refresh()

    def refresh(self) -> None:
        """Read again (off the UI thread: the other disk may not answer)."""
        if not self.isVisible():
            return                                   # the next showing reads it
        if self._job is not None:
            self._stale = True
            return
        lib, store = self.ctx.library, self.mover.store

        def read() -> tuple[Status, str, Optional[Leftovers], str]:
            missing = store_mod.answers(store) if store else ""
            left, why = None, ""
            if store and not missing:
                try:
                    left = store_mod.leftovers(lib, store)
                except store_mod.OriginalsError as e:
                    why = str(e) if e.kind == store_mod.UNREADABLE else ""
                except OSError:
                    pass
            return store_mod.status(lib), missing, left, why
        self._run(read, self._show)

    def _run(self, fn, done) -> None:
        self._job = job = Job(fn, with_progress=False)

        def ok(r) -> None:
            self._job = None
            done(r)
            if self._stale and self._job is None:
                self._stale = False
                self.refresh()

        def failed(m, d) -> None:
            self._job = None
            self._buttons()
            show_error(self, m, d)
        job.finished_ok.connect(guarded(self, ok))
        job.failed.connect(guarded(self, failed))
        job.start()

    def _show(self, r: tuple[Status, str, Optional[Leftovers], str]) -> None:
        st, missing, self.left, self._left_why = r
        if self.mover.store is None and st.store is not None and self.mover.job is None:
            self.mover._set(originals_dir=st.store.dir, originals_id=st.store.id)     # settings that were reset
            self._stale = True                       # (is it there?)
        self.status, store = st, self.mover.store
        here = f"{plural(st.here, 'game')}, {human_size(st.here_bytes)}"
        if store is None:
            text = f"In the library: {here}." if st.here else "No game in the library has one."
        else:
            text = f"In {store.dir}: {plural(st.away, 'game')}, {human_size(st.away_bytes)}."
            if not st.away and not self.ctx.settings.originals_on:
                text = f"All on this PC: {here}. The folder {store.dir} isn't used now."
            elif st.here:
                text += f" Still on this PC: {here}."
                if self.ctx.settings.originals_on:
                    text += " They follow by themselves" + (" once the disk is back." if missing else ".")
        if st.shared_bytes:
            text += (f" {human_size(st.shared_bytes)} of what is here is held by other folders on this disk too (hard "
                     "links): that room comes free only when those are deleted as well.")
        self.state.setText(text)
        if missing and not st.away and not self.ctx.settings.originals_on:
            missing_text = f"That disk isn't there now. Connect it to see whether zips were left in {store.dir}."
        else:
            missing_text = missing.replace("Connect it, then try again.", "Until it is back everything else works as "
                                           "usual, and new games keep their download in the library.")
        self.warn.setText(missing_text)
        self.warn.setVisible(bool(missing))
        self._show_left()
        self._missing = bool(missing)
        self._buttons()

    _missing = False
    _left_why = ""                                   # why it can't be told which zips are needed

    def _show_left(self) -> None:
        left = self.left or Leftovers()
        n, size = len(left.unneeded) + len(left.backups), sum(left.unneeded.values()) + sum(left.backups.values())
        text = f"In that folder: {plural(n, 'zip')}, {human_size(size)} not needed by the libraries PSPURP knows."
        if left.backups:
            text += f" A backup names {len(left.backups)} of them ({human_size(sum(left.backups.values()))})."
        self.left_label.setText(self._left_why or text)
        self.del_btn.setVisible(not self._left_why)
        self.del_btn.setText("Delete it…" if n == 1 else "Delete them…")
        self.left_row.setVisible(n > 0 or bool(self._left_why))

    def _delete_left(self) -> None:
        left, store, lib = self.left, self.mover.store, self.ctx.library
        if left is None or store is None or self._job is not None:
            return
        n, b = len(left.unneeded), len(left.backups)
        text = (f"In {store.dir}\n\nThis library doesn't need them. But PSPURP can't see everything that uses the folder: a "
                "copy of the library, or PSPURP on another PC, may still need them. Its games would play as before, but "
                "couldn't be converted again without a new download.")
        if left.lost:
            text += "\n\nPSPURP's list in that folder was lost or damaged, so right now it knows only this library."
        if b:
            text += "\n\nRestoring a backup that names a deleted zip brings the game back without its original."
        title = f"Delete {plural(n or b, 'zip')} ({human_size(sum((left.unneeded or left.backups).values()))})?"
        if n and b:
            ok, backups = confirm_check(self, title, text, "Delete", f"Also delete {plural(b, 'more zip')} that a backup names "
                                        f"({human_size(sum(left.backups.values()))})")
        else:
            ok, backups = confirm(self, title, text, "Delete", destructive=True), bool(b)
        if not ok:
            return

        def done(r: tuple[int, int]) -> None:
            show_info(self, "Deleted", f"{plural(r[0], 'zip')}, {human_size(r[1])}." if r[0] else
                      "Nothing was deleted: a library needs them again, or they were gone already.")
            self.refresh()
        self._run(lambda: store_mod.discard(lib, store, left, backups), done)
        self._buttons()

    def _buttons(self) -> None:
        st, store, moving = self.status, self.mover.store, self.mover.job is not None
        idle = st is not None and not moving
        self.del_btn.setEnabled(idle and self._job is None)
        self.out_btn.setVisible(idle and store is None)
        self.out_btn.setEnabled(self._job is None)
        self.now_btn.setVisible(idle and store is not None and not self._missing and
                                (st.here > 0 or not self.ctx.settings.originals_on))
        if st is not None:
            self.now_btn.setText(f"Move {plural(st.here, 'game')} there now" if st.here else "Use it for new games")
        self.back_btn.setVisible(idle and store is not None and (not self._missing or not st.away))
        self.back_btn.setText("Bring them back…" if st is None or st.away else
                              "Stop using this folder" if self.ctx.settings.originals_on else "Forget this folder")
        self.find_btn.setVisible(idle and store is not None and self._missing)
        self.find_btn.setEnabled(self._job is None)

    # --- picking the folder -----------------------------------------------------
    def _choose(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose a folder for the original downloads")
        if not d:
            return
        root = self.ctx.library.root
        if Path(d) == root or root in Path(d).parents:
            show_error(self, "Pick a folder outside the library.", title="That folder is in the library")
            return
        if self._job is not None:                    # the state is being read: it was only for the label
            self._job.finished_ok.disconnect()
            self._job.failed.disconnect()
            self._job = None
        self._run(lambda: store_mod.look(Path(d), root), self._looked)
        self._buttons()

    def _looked(self, info: dict) -> None:
        self._buttons()
        store, st = self.mover.store, self.status or Status()
        if store is not None and info["id"] == store.id:                 # the same folder, reached by another path
            self.mover._set(originals_dir=info["dir"])
            self.refresh()
            return
        if store is not None and st.away:
            show_error(self, f"The original files of {plural(st.away, 'game')} were put in {store.dir}, and they aren't "
                             "in the folder you picked. Pick the folder that has them.", title="Not that folder")
            return
        if info["free"] < st.here_bytes:
            show_error(self, f"{human_size(st.here_bytes)} are needed there, {human_size(info['free'])} are free.",
                       title="Not enough room there")
            return
        if info["same_disk"] and not confirm(
                self, "That is the disk the library is on",
                "Moving the downloads there frees no space on this PC. If you meant another disk or a server, it isn't "
                "connected right now: connect it, then pick its folder.", "Use it anyway", destructive=True):
            return
        what = (f"The original files of {plural(st.here, 'game')} ({human_size(st.here_bytes)}) go to\n{info['dir']}\n\n"
                "Each game is copied, checked, and only then deleted here. You can go on using PSPURP, and stop at any "
                "time. On a slow disk it can take a while.") if st.here else f"The folder is\n{info['dir']}"
        if not confirm(self, "Keep the original downloads there?", what + "\n\nNew games follow by themselves. "
                       "Backups made by PSPURP don't hold what is there.",
                       "Move them" if st.here else "Use this folder"):
            return
        self._run(lambda: store_mod.setup(info["dir"]), self._picked)

    def _picked(self, store: Store) -> None:
        self.mover._set(originals_dir=store.dir, originals_id=store.id, originals_on=True)
        if self.status is not None and self.status.here:
            self.mover.move_out()
        else:
            self.refresh()

    # --- moving -------------------------------------------------------------------
    def _move_now(self) -> None:
        self.mover.move_out()
        self.refresh()

    def _bring_back(self) -> None:
        st, left = self.status or Status(), self.left or Leftovers()
        if not st.away:                              # "Stop using this folder" / "Forget this folder"
            size = sum(left.unneeded.values()) + sum(left.backups.values())
            if size and not confirm(self, "Forget this folder?",
                                    f"{human_size(size)} of zips stay in it, and PSPURP doesn't show them any more. If you "
                                    "don't need them, delete them first.", "Forget the folder"):
                return
            self.mover.forget()
            self.refresh()
            return
        if not confirm(self, "Bring the original downloads back?",
                       f"{plural(st.away, 'game')} ({human_size(st.away_bytes)}) are copied back into the library and "
                       "checked. The copies in the other folder stay until you delete them here.", "Bring them back"):
            return
        self.mover.move_back()

    def _moving_changed(self) -> None:
        moving = self.mover.job is not None
        if moving:
            self.panel.reset()
        self.panel.setVisible(moving)
        self._buttons()

    def _ended(self, res: Optional[MoveResult], error: str, by_hand: bool) -> None:
        self.refresh()
        if not by_hand or not self.isVisible():
            return
        if error:
            show_error(self, error, title="Moving the original downloads didn't work")
        elif res is not None and (res.stopped or res.failed):
            show_error(self, result_text(res, self.mover.back), title="Not everything was moved")
        elif res is not None and res.moved:
            show_info(self, "Original downloads moved", result_text(res, self.mover.back))
