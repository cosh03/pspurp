"""Free up space on PC (per game and in Settings → Storage), getting game files back, and Settings → Backups."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QRadioButton, QSpinBox,
                               QTreeWidget, QTreeWidgetItem, QWidget)

from pspurp.core import PSPURPError, backup, human_size, originals_store, plural, storage

from .context import AppContext
from .jobs import Job, alive, guarded
from .widgets import (Card, ProgressPanel, ResultBanner, button, confirm, muted_label, primary_button, dialog_layout, section_label,
                      show_error, show_info)
from .widgets import cancel_button, dialog_footer, dialog_header, run_modal


def _card_root(ctx: AppContext) -> Optional[Path]:
    return ctx.card.root if getattr(ctx, "card", None) is not None else None


class _JobDialog(QDialog):
    """A dialog that runs one job at a time with a progress panel and a result banner."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.job: Optional[Job] = None
        self.lay = dialog_layout(self)
        self.progress = ProgressPanel()
        self.progress.setVisible(False)
        self.progress.cancel_requested.connect(lambda: self.job and self.job.cancel())
        self.result = ResultBanner()
        self.result.setVisible(False)

    def _run(self, fn, *args, on_done=None, app_done=None, **kw) -> None:
        """``on_done(result)`` shows the outcome (only while the dialog exists); ``app_done(result)`` is the
        app's part of a success (runs first, also for a dialog that was closed with its window meanwhile)."""
        self._busy(True)
        self.progress.setVisible(True)
        self.progress.reset()
        self.result.setVisible(False)
        self.job = Job(fn, *args, **kw)
        self.job.progress.connect(self.progress.update_progress)
        # lambdas on purpose: _ended always runs (subclasses clear a game's busy flag there) and stops at the widgets
        self.job.finished_ok.connect(lambda r: self._ended(on_done, r, app_done=app_done))
        self.job.failed.connect(lambda m, d: self._ended(None, None, m))
        self.job.cancelled.connect(lambda: self._ended(None, None, ""))
        self.job.start()

    def _ended(self, on_done, result, error: Optional[str] = None, app_done=None) -> None:
        self.job = None
        self.ctx.library_changed.emit()
        if error is None and app_done is not None:
            app_done(result)
        if not alive(self):   # closed with its window while the job ran: the app's part is done, no widgets left
            return
        self.progress.setVisible(False)
        self._busy(False)
        if error is None and on_done is not None:
            on_done(result)
        elif error:
            self._show_result("danger", "That didn't work", error)

    def _show_result(self, kind: str, headline: str, text: str) -> None:
        self.result.setVisible(True)
        self.result.show_result(kind, headline, text)
        QTimer.singleShot(0, self, self._grow)     # once the caller has shown and hidden its buttons

    def _grow(self) -> None:
        """Tall enough for the result: wrapped text gives a window no minimum height, it was cut."""
        lay = self.layout()
        lay.activate()
        need = lay.totalHeightForWidth(self.width())
        if need > self.height():
            self.resize(self.width(), need)

    def _busy(self, on: bool) -> None:
        pass

    def reject(self) -> None:
        if self.job is None:
            super().reject()


# ---- one game ------------------------------------------------------------------------------------------------
class FreeSpaceDialog(_JobDialog):
    """Right-click a game → Free up space on PC…: keep only the PSP version / remove all files / remove the game."""

    def __init__(self, ctx: AppContext, game_id: str, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        self.gid = game_id
        rec = ctx.library.get(game_id)
        self.setWindowTitle("Free up space on PC")
        self.setMinimumWidth(560)
        self.info = storage.space_info(ctx.library, game_id)
        self.lay.addLayout(dialog_header(f"Free up space: {rec.title}", f"The game takes {human_size(self.info.on_pc)} "
                                         "on this PC. The first two choices keep it in your library.", wrap=True))
        self.group = QButtonGroup(self)
        # a choice that frees nothing is greyed out without a "recommended" or a "frees 0 bytes"; "frees", not
        # "saves": saves are the games' save files here
        self.psp_only = QRadioButton(f"Keep only the PSP version (recommended) · frees {human_size(self.info.psp_only)}"
                                     if self.info.psp_only > 0 else "Keep only the PSP version")
        self.none = QRadioButton(f"Remove all files · frees {human_size(self.info.none)}" if self.info.none > 0
                                 else "Remove all files")
        self.remove = QRadioButton("Remove the game from the library")
        for rb in (self.psp_only, self.none, self.remove):
            self.group.addButton(rb)
        self.lay.addWidget(self.psp_only)
        why = muted_label("The original download is deleted; the copy made for the PSP stays, so the game still syncs "
                          "to your PSP. It can't be converted again until the files come back."
                          if self.info.psp_only else self.info.psp_only_why)
        why.setWordWrap(True)
        self.lay.addWidget(why)
        self.psp_only.setEnabled(self.info.psp_only > 0)
        self.lay.addWidget(self.none)
        away = originals_store.away(ctx.library.entry_dir(game_id))
        nl = muted_label("The game and its PSP copy are deleted." + (
            f" Its original files in {originals_store.place_of(away).dir} stay there until you delete them in Settings."
            if away else "") + " Kept: cover, saves, notes, controls, play history, "
            "lists and translations. A copy on your PSP is never removed and its saves keep syncing.")
        nl.setWordWrap(True)
        self.lay.addWidget(nl)
        self.none.setEnabled(self.info.none > 0)
        self.lay.addWidget(self.remove)
        rl = muted_label("Everything goes, save backups too: the same as Remove from library.")
        self.lay.addWidget(rl)
        (self.psp_only if self.info.psp_only > 0 else self.none if self.info.none > 0 else self.remove).setChecked(True)
        self.lay.addWidget(self.progress)
        self.lay.addWidget(self.result)
        self.cancel_btn = cancel_button(self)
        self.go = primary_button("Free up space")
        self.go.clicked.connect(self._go)
        self.lay.addLayout(dialog_footer(self.go, cancel=self.cancel_btn))
        self.group.buttonToggled.connect(self._go_text)
        self._go_text()

    def _go_text(self, *_) -> None:
        """The button says what it does: removing the game isn't "freeing space"."""
        self.go.setText("Remove from library…" if self.remove.isChecked() else "Free up space")

    def _busy(self, on: bool) -> None:
        self.go.setEnabled(not on)
        self.cancel_btn.setEnabled(not on)

    def _go(self) -> None:
        rec = self.ctx.library.get(self.gid)
        if self.remove.isChecked():
            if not confirm(self, f"Remove “{rec.title}”?",
                           "The game and its save backups leave your library. Nothing on your PSP is changed. "
                           "You can add the game again later from the original file.", "Remove", destructive=True):
                return
            try:
                self.ctx.library.remove(self.gid)
            except PSPURPError as e:
                show_error(self, str(e))
                return
            self.ctx.library_changed.emit()
            self.accept()
            return
        level = storage.PSP_ONLY if self.psp_only.isChecked() else storage.NONE
        self.ctx.set_busy(self.gid, True)
        self._run(storage.free_up, self.ctx.library, self.gid, level, on_done=self._done)

    def _ended(self, on_done, result, error=None, app_done=None) -> None:
        self.ctx.set_busy(self.gid, False)   # first: also when the dialog is gone
        super()._ended(on_done, result, error, app_done)

    def _done(self, freed: int) -> None:
        self.go.setVisible(False)
        self.cancel_btn.setText("Close")
        self._show_result("ok", f"{human_size(freed)} freed",
                         "The game stays in your library. Right-click it › Get the game files back… when you "
                         "need them again.")


class FilesBackDialog(_JobDialog):
    """Get the game files back: download again from itch / copy back from the PSP / locate files."""

    def __init__(self, ctx: AppContext, game_id: str, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        self.gid = game_id
        rec = ctx.library.get(game_id)
        self.setWindowTitle("Get the game files back")
        self.setMinimumWidth(560)
        st = storage.state_of(rec)
        freed = (rec.origin or {}).get("freed_bytes")
        self.lay.addLayout(dialog_header(
            f"Get the files back: {rec.title}",
            ("Only the PSP version of this game is on this PC." if st == storage.PSP_ONLY else
             "This game's files aren't on this PC.") + (f" {human_size(freed)} were freed." if freed else ""), wrap=True))
        self.itch_btn = button("Download again from itch", "download")
        self.itch_btn.clicked.connect(self._itch)
        if not rec.itch_url:
            self.itch_btn.setEnabled(False)
            self.itch_btn.setToolTip("This game wasn't downloaded from itch.io.")
        elif ctx.itch_client() is None:
            self.itch_btn.setEnabled(False)
            self.itch_btn.setToolTip("Sign in to itch.io (Settings › itch.io account) first.")
        self.card_btn = button("Copy back from PSP", "card")
        self.card_btn.clicked.connect(self._card)
        on_card = st == storage.NONE and storage.card_copy(ctx.library, game_id, _card_root(ctx)) is not None
        self.card_btn.setEnabled(on_card)
        self.card_btn.setToolTip(
            ("Exact for EasyRPG, PICO-8, TIC-80, Bitsy and ROMs; for AGS and LÖVE games the PSP version comes back."
             if on_card else "Connect a memory stick that has this game." if st == storage.NONE
             else "The PSP version is on this PC already."))
        self.locate_btn = button("Locate files…", "folder")
        self.locate_btn.setToolTip("A folder or download (zip…) with the game. It is checked against the game's "
                                   "checksum, or compared with the files it had.")
        self.locate_btn.clicked.connect(self._locate)
        for b in (self.itch_btn, self.card_btn, self.locate_btn):
            self.lay.addWidget(b, 0, Qt.AlignmentFlag.AlignLeft)
        self.lay.addWidget(self.progress)
        self.lay.addWidget(self.result)
        self.close_btn = cancel_button(self, "Close")
        self.lay.addLayout(dialog_footer(cancel=self.close_btn))

    def _busy(self, on: bool) -> None:
        for b in (self.itch_btn, self.card_btn, self.locate_btn, self.close_btn):
            b.setEnabled(not on and (b is not self.card_btn or b.toolTip().startswith("Exact"))
                         and (b is not self.itch_btn or self.ctx.itch_client() is not None))

    def _ok(self, note: str) -> None:
        for b in (self.itch_btn, self.card_btn, self.locate_btn):
            b.setVisible(False)                     # the files are here now
        self._show_result("warn" if note else "ok", "The game files are back", note or
                         "Everything works as before: sync, convert and translate.")

    def _itch(self) -> None:
        self._run(storage.redownload, self.ctx.itch_client(), self.ctx.library, self.gid,
                  rtp_dir=self.ctx.settings.rtp_path, on_done=self._ok)

    def _card(self) -> None:
        def done(state):
            self._ok("" if state == storage.FULL else "The PSP version came back (state: PSP version only).")
        self._run(storage.restore_from_card, self.ctx.library, self.gid, _card_root(self.ctx), on_done=done)

    def _locate(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Locate the game's download (or cancel to pick a folder)",
                                              str(Path.home()), "Game downloads (*.zip *.7z *.rar *.love *.p8 "
                                              "*.png *.gb *.gbc *.gba *.nes *.html *.tic *.exe);;All files (*)")
        if not path:
            path = QFileDialog.getExistingDirectory(self, "Locate the game's folder", str(Path.home()))
        if not path:
            return
        notes = {"exact": "", "similar": "These files differ a little from the ones the game had (another version?).",
                 "unknown": "There was nothing to compare these files with, so they weren't checked."}
        self._run(storage.restore_from_path, self.ctx.library, self.gid, Path(path),
                  rtp_dir=self.ctx.settings.rtp_path, on_done=lambda how: self._ok(notes.get(how, "")))


def redownload_all(ctx: AppContext, game_ids: list[str], parent: QWidget | None = None) -> Optional[Job]:
    """Download every listed itch game again, one after the other, in the background. Returns the job."""
    client = ctx.itch_client()
    if client is None:
        show_error(parent, "Sign in to itch.io first (Settings › itch.io account), then try again.")
        return None

    def run(progress=None, cancel=None):
        notes, failed = [], {}
        for i, gid in enumerate(game_ids):
            title = ctx.library.get(gid).title if gid in ctx.library else gid

            def sub(f, m, i=i):
                if progress:
                    progress((i + max(0.0, f)) / max(1, len(game_ids)), m)
            try:
                n = storage.redownload(client, ctx.library, gid, sub, cancel, rtp_dir=ctx.settings.rtp_path)
                if n:
                    notes.append(n)
            except PSPURPError as e:
                failed[title] = str(e)
        return notes, failed

    def done(result):
        notes, failed = result
        ctx.library_changed.emit()
        msg = "\n".join(notes + [f"{t}: {m}" for t, m in failed.items()]) or "All of them are back."
        show_info(parent, "Downloads finished", msg)

    job = Job(run, work="re-downloading games")
    job.finished_ok.connect(done)
    job.failed.connect(lambda m, d: show_error(parent, m, d))
    job.start()
    return job


def pick_original(parent: QWidget | None, title: str) -> str:
    """The original download of a game PSPURP can't rebuild without it, asked from the user ("" = not now)."""
    path, _ = QFileDialog.getOpenFileName(parent, f"Pick the original download of “{title}”", str(Path.home()),
                                          "Game downloads (*.zip *.7z *.rar *.tar.bz2 *.exe *.apk *.p8 *.png);;All files (*)")
    return path


def rebuild_games(ctx: AppContext, game_ids: list[str], parent: QWidget | None = None) -> list:
    """"Rebuild for the PSP": queue Ren'Py games an older PSPURP converted (``ctx.rebuilds``). The rows that offered
    Rebuild and the game page show the progress; the main window tells how it ended. Returns the queue's items."""
    return ctx.rebuilds.enqueue(list(game_ids))


# ---- Settings → Storage --------------------------------------------------------------------------------------
class StorageCard(Card):
    """Library size, free disk space, the biggest games with what each level saves, and a bulk "Free up"."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent=parent)
        self.ctx = ctx
        self.job: Optional[Job] = None
        self.infos: list[storage.SpaceInfo] = []
        self.body.addWidget(section_label("Storage"))
        self.summary = muted_label("Open this page to see how much space the library takes.")
        self.body.addWidget(self.summary)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Game", "On PC", "PSP version only", "Remove all files"])
        self.tree.setRootIsDecorated(False)
        self.tree.setMinimumHeight(220)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        head = self.tree.header()
        head.setStretchLastSection(False)
        head.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in (1, 2, 3):
            head.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemChanged.connect(lambda *_: self._update_total())
        self.body.addWidget(self.tree)
        row = QHBoxLayout()
        row.addWidget(muted_label("For the ticked games:"))
        self.level = QComboBox()
        self.level.addItem("Keep only the PSP version (recommended)", storage.PSP_ONLY)
        self.level.addItem("Remove all files", storage.NONE)
        self.level.currentIndexChanged.connect(lambda *_: self._update_total())
        row.addWidget(self.level)
        row.addStretch(1)
        self.go = primary_button("Free up…")
        self.go.clicked.connect(self._go)
        row.addWidget(self.go)
        self.body.addLayout(row)
        row2 = QHBoxLayout()
        self.refresh_btn = button("Check again", kind="Flat")
        self.refresh_btn.clicked.connect(self.refresh)
        row2.addWidget(self.refresh_btn)
        self.itch_all = button("Download again from itch", "download")
        self.itch_all.clicked.connect(self._itch_all)
        row2.addWidget(self.itch_all)
        row2.addStretch(1)
        self.body.addLayout(row2)
        self.progress = ProgressPanel(cancellable=False)
        self.progress.setVisible(False)
        self.body.addWidget(self.progress)
        row3 = QHBoxLayout()            # the Ren'Py converter's cache of converted pictures / sounds / movies
        self.rp_cache = muted_label("")
        row3.addWidget(self.rp_cache, 1)
        self.rp_clear = button("Clear", kind="Flat")
        self.rp_clear.clicked.connect(self._clear_renpy_cache)
        row3.addWidget(self.rp_clear)
        self.body.addLayout(row3)
        self._shown = False
        ctx.library_changed.connect(self._library_changed)   # bound slots on ctx: no lambda keeps this alive

    def _library_changed(self, *_) -> None:
        if self._shown and self.isVisible():
            QTimer.singleShot(0, self.refresh)

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        if not self._shown:
            self._shown = True
            QTimer.singleShot(0, self.refresh)

    def _show_renpy_cache(self) -> None:
        from pspurp.core import renpy_convert as RC
        n = RC.asset_cache_bytes()
        self.rp_cache.setText(f"Ren'Py conversion cache: {human_size(n)} (makes adding a Ren'Py game again much faster; "
                              f"at most {human_size(RC.ASSET_CACHE_MB << 20)}, smaller when the disk is nearly full)")
        self.rp_clear.setEnabled(n > 0)

    def _clear_renpy_cache(self) -> None:
        from pspurp.core import renpy_convert as RC
        RC.clear_asset_cache()
        self._show_renpy_cache()

    def refresh(self) -> None:
        self._show_renpy_cache()
        if self.job is not None:
            return
        lib = self.ctx.library

        def measure(progress=None, cancel=None):
            infos = []
            for rec in lib.games():
                try:
                    infos.append(storage.space_info(lib, rec.id))
                except (OSError, PSPURPError):
                    continue
            return infos, storage.library_usage(lib)
        self.summary.setText("Measuring the library…")
        self.job = Job(measure)
        self.job.finished_ok.connect(self._measured)
        self.job.failed.connect(guarded(self, lambda m, d: (setattr(self, "job", None), self.summary.setText(m))))
        self.job.start()

    def _measured(self, result) -> None:
        self.job = None
        infos, (size, free) = result
        self.infos = sorted(infos, key=lambda i: i.on_pc, reverse=True)
        freed = sum(int((self.ctx.library.get(i.game_id).origin or {}).get("freed_bytes", 0)) for i in infos
                    if i.game_id in self.ctx.library)
        self.summary.setText(f"The library takes {human_size(size)} · {human_size(free)} free on this disk"
                             + (f" · {human_size(freed)} freed so far" if freed else ""))
        self.tree.blockSignals(True)
        self.tree.clear()
        for i in self.infos[:30]:
            it = QTreeWidgetItem([i.title + (f" ({storage.STATE_CHIP[i.state]})" if i.state in storage.STATE_CHIP
                                             else ""), human_size(i.on_pc),
                                  human_size(i.psp_only) if i.psp_only else "—", human_size(i.none) if i.none else "—"])
            it.setData(0, Qt.ItemDataRole.UserRole, i.game_id)
            if i.none:
                it.setCheckState(0, Qt.CheckState.Unchecked)
            if not i.psp_only:
                it.setToolTip(2, i.psp_only_why)
            self.tree.addTopLevelItem(it)
        self.tree.blockSignals(False)
        linked = self._linked_not_on_pc()
        self.itch_all.setVisible(bool(linked))
        self.itch_all.setText(f"Download again from itch ({len(linked)})")
        self._update_total()

    def _linked_not_on_pc(self) -> list[str]:
        return [r.id for r in self.ctx.library.games() if storage.state_of(r) == storage.NONE and r.itch_url]

    def _selection(self) -> list[tuple[str, str, int]]:
        level = self.level.currentData()
        by_id = {i.game_id: i for i in self.infos}
        out = []
        for n in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(n)
            if it.checkState(0) != Qt.CheckState.Checked:
                continue
            i = by_id.get(it.data(0, Qt.ItemDataRole.UserRole))
            if i is None:
                continue
            saves = i.psp_only if level == storage.PSP_ONLY else i.none
            if saves > 0:
                out.append((i.game_id, level, saves))
        return out

    def _update_total(self) -> None:
        total = sum(s for _g, _l, s in self._selection())
        self.go.setText(f"Free up {human_size(total)}…" if total else "Free up…")
        self.go.setEnabled(total > 0 and self.job is None)

    def _go(self) -> None:
        sel = self._selection()
        total = sum(s for _g, _l, s in sel)
        what = ("Only the PSP versions are kept: the games still sync to your PSP." if self.level.currentData() ==
                storage.PSP_ONLY else "The games' files are deleted. Covers, saves, notes and lists stay; copies on "
                "your PSP are never removed.")
        if not confirm(self, f"Free up {human_size(total)}?", f"{plural(len(sel), 'game')}. {what}", "Free up space",
                       destructive=self.level.currentData() == storage.NONE):
            return
        self.progress.setVisible(True)
        self.progress.reset()
        self.go.setEnabled(False)
        self.job = Job(storage.free_many, self.ctx.library, [(g, lv) for g, lv, _s in sel])
        self.job.progress.connect(self.progress.update_progress)
        ctx = self.ctx   # freed space changes the games' state, also when this card went meanwhile
        self.job.finished_ok.connect(guarded(self, self._freed, gone=lambda _r: ctx.library_changed.emit()))
        self.job.failed.connect(guarded(self, lambda m, d: (self._job_end(), show_error(self, m, d)),
                                        gone=lambda *_: ctx.library_changed.emit()))
        self.job.start()

    def _job_end(self) -> None:
        self.job = None
        self.progress.setVisible(False)
        self.ctx.library_changed.emit()
        self.refresh()

    def _freed(self, result) -> None:
        freed, failed = result
        self._job_end()
        msg = f"{human_size(freed)} freed."
        if failed:
            msg += "\n\nNot done:\n" + "\n".join(f"{t}: {m}" for t, m in failed.items())
        show_info(self, "Space freed", msg)

    def _itch_all(self) -> None:
        ids = self._linked_not_on_pc()
        if ids and confirm(self, "Download again from itch?", f"{plural(len(ids), 'game')} {'is' if len(ids) == 1 else 'are'} downloaded again, one after "
                           "the other, in the background.", "Download"):
            redownload_all(self.ctx, ids, self)


# ---- Settings → Backups --------------------------------------------------------------------------------------
class BackupsCard(Card):
    """Backup folder, automatic backups, Back up now (settings & progress / complete), Restore…"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent=parent)
        self.ctx = ctx
        self.job: Optional[Job] = None
        c = backup.config(ctx.settings)
        self.body.addWidget(section_label("Backups"))
        intro = muted_label("A backup is one .pspurp-backup file. “Settings & progress” is small: saves, settings, "
                            "translations, notes, covers, controls, lists and every game's record (not the game files, "
                            "not your sign-ins). “Complete” adds the game files. Neither holds original downloads that "
                            "you keep in another folder: a backup only notes where they are.")
        intro.setWordWrap(True)
        self.body.addWidget(intro)
        frow = QHBoxLayout()
        self.folder = muted_label(str(backup.folder_of(ctx.settings)))
        frow.addWidget(self.folder, 1)
        ch = button("Change…", kind="Flat")
        ch.clicked.connect(self._pick_folder)
        frow.addWidget(ch)
        self.body.addLayout(frow)
        arow = QHBoxLayout()
        arow.addWidget(muted_label("Automatic settings & progress backup:"))
        self.auto = QComboBox()
        for key, label in (("off", "Off"), ("daily", "Daily"), ("weekly", "Weekly")):
            self.auto.addItem(label, key)
        self.auto.setCurrentIndex(max(0, self.auto.findData(c.get("auto"))))
        self.auto.currentIndexChanged.connect(self._save_config)
        arow.addWidget(self.auto)
        arow.addWidget(muted_label("keep the last"))
        self.keep = QSpinBox()
        self.keep.setRange(1, 50)
        self.keep.setValue(int(c.get("keep", 5)))
        self.keep.valueChanged.connect(self._save_config)
        arow.addWidget(self.keep)
        arow.addStretch(1)
        self.body.addLayout(arow)
        self.body.addWidget(muted_label("One is also made automatically before an app or player update."))
        brow = QHBoxLayout()
        self.kind = QComboBox()
        self.kind.addItem(backup.TYPE_LABEL[backup.SETTINGS], backup.SETTINGS)
        self.kind.addItem(backup.TYPE_LABEL[backup.COMPLETE], backup.COMPLETE)
        brow.addWidget(self.kind)
        self.now_btn = primary_button("Back up now")
        self.now_btn.clicked.connect(self._backup_now)
        brow.addWidget(self.now_btn)
        self.restore_btn = button("Restore…")
        self.restore_btn.clicked.connect(self._restore)
        brow.addWidget(self.restore_btn)
        brow.addStretch(1)
        self.body.addLayout(brow)
        self.last = muted_label("")
        self.last.setWordWrap(True)
        self.body.addWidget(self.last)
        self.progress = ProgressPanel()
        self.progress.setVisible(False)
        self.progress.cancel_requested.connect(lambda: self.job and self.job.cancel())
        self.body.addWidget(self.progress)
        self._refresh_last()
        # automatic backups: checked a little after start-up, then every hour
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.auto_check)
        self.timer.start(3600 * 1000)
        QTimer.singleShot(20000, self.auto_check)

    def _refresh_last(self) -> None:
        bs = backup.list_backups(backup.folder_of(self.ctx.settings))
        if bs:
            b = bs[0]
            self.last.setText(f"Newest: {b.when.strftime('%Y-%m-%d %H:%M')} · {b.label} · {human_size(b.size)} "
                              f"({len(bs)} in the folder)" + (f"\n{b.warning}" if b.warning else ""))
        else:
            self.last.setText("No backups yet.")
        problem = backup.config(self.ctx.settings).get("problem")
        if problem:
            self.last.setText(f"{self.last.text()}\nThe last automatic backup wasn't made: {problem}")

    def _save_config(self, *_a) -> None:
        backup.set_config(self.ctx.settings, auto=self.auto.currentData(), keep=self.keep.value())
        self.ctx.save_settings()

    def _pick_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Folder for backups", str(backup.folder_of(self.ctx.settings)))
        if d:
            backup.set_config(self.ctx.settings, folder=d)
            self.ctx.save_settings()
            self.folder.setText(d)
            self._refresh_last()

    def _places(self) -> backup.Places:
        return backup.Places.current(self.ctx.library.root)

    def _start(self, fn, *args, on_done=None, app_done=None, app_failed=None, quiet: bool = False, **kw) -> None:
        """``on_done(result)``: the card's answer (dropped once it is gone); ``app_done(result)``: the app's part
        (the auto backup's saved settings), runs first and also after the card went."""
        self.job = Job(fn, *args, **kw)
        if not quiet:
            self.progress.setVisible(True)
            self.progress.reset()
            self.job.progress.connect(self.progress.update_progress)
        self.now_btn.setEnabled(False)
        self.restore_btn.setEnabled(False)

        def end():
            self.job = None
            if not alive(self.progress):   # the card was closed while its job ran
                return
            self.progress.setVisible(False)
            self.now_btn.setEnabled(True)
            self.restore_btn.setEnabled(True)
            self._refresh_last()

        def ok(r):
            if app_done is not None:
                app_done(r)
            end()
            if on_done is not None and alive(self.progress):
                on_done(r)
        def failed(m, d):
            if app_failed is not None:
                app_failed()
            end()
            if not quiet and alive(self.progress):
                show_error(self, m, d)
        self.job.finished_ok.connect(ok)
        self.job.failed.connect(failed)
        self.job.cancelled.connect(end)
        self.job.start()

    def _backup_now(self) -> None:
        self._start(backup.create_backup, self.kind.currentData(), backup.folder_of(self.ctx.settings),
                    self._places(), work="a backup", on_done=lambda info: show_info(
                        self, "Backup saved", f"{info.path.name}\n{human_size(info.size)} in {info.path.parent}"
                        + (f"\n\n{info.warning}" if info.warning else "")
                        + (f"\n\n{_elsewhere_text(info)}" if info.originals_elsewhere else "")))

    def auto_check(self) -> None:
        if self.job is not None or not backup.auto_due(self.ctx.settings):
            return
        settings, ctx = self.ctx.settings, self.ctx
        self._start(backup.run_auto, settings, self._places(), quiet=True, work="a backup",
                    app_failed=ctx.save_settings,              # why it failed
                    app_done=lambda _i: ctx.save_settings())   # the backup's date is kept even if the card went

    def _restore(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Restore a backup", str(backup.folder_of(self.ctx.settings)),
                                              f"PSPURP backups (*{backup.EXT})")
        if path:
            run_modal(RestoreDialog(self.ctx, Path(path), self))
            self._refresh_last()


def _elsewhere_text(info: backup.BackupInfo) -> str:
    n = info.originals_elsewhere
    return (f"The original download{'' if n == 1 else 's'} of {plural(n, 'game')} {'is' if n == 1 else 'are'} not in this "
            f"backup: {'it was' if n == 1 else 'they were'} kept in another folder, and PSPURP needs that folder to "
            f"convert {'the game' if n == 1 else 'those games'} again. Playing and syncing don't.")


def _no_original_text(titles: list) -> str:
    if not titles:
        return ""
    shown = ", ".join(titles[:3]) + (f" and {len(titles) - 3} more" if len(titles) > 3 else "")
    return (f" The original download of {shown} is gone from the folder it was kept in: "
            f"{'it plays' if len(titles) == 1 else 'they play'} as before, but converting again needs a new download.")


def _newer_saves_text(titles: list) -> str:
    if not titles:
        return ""
    shown = ", ".join(titles[:3]) + (f" and {len(titles) - 3} more" if len(titles) > 3 else "")
    return (f" This PC had newer saves of {shown}: they stay the newest; the backup's are in the same save history "
            "(Saves page).")


class RestoreDialog(_JobDialog):
    """A preview of what comes back, then a safety backup and the restore."""

    def __init__(self, ctx: AppContext, path: Path, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        self.path = Path(path)
        self.setWindowTitle("Restore a backup")
        self.setMinimumWidth(540)
        try:
            self.info: Optional[backup.BackupInfo] = backup.read_backup(self.path)
        except PSPURPError as e:
            self.info = None
            self.lay.addLayout(dialog_header("Restore a backup", str(e)))
        if self.info is not None:
            n = self.info.counts
            self.lay.addLayout(dialog_header("Restore a backup", f"{self.info.label} backup from "
                                             f"{self.info.when.strftime('%Y-%m-%d %H:%M')}"
                                             f" (PSPURP {self.info.app_version or '?'})"))
            what = muted_label(f"{plural(n.get('games', 0), 'game')} ({n.get('games_with_files', 0)} with their files)"
                               f" · {plural(n.get('saves', 0), 'save file')}"
                               f" · {plural(n.get('translations', 0), 'translation file')}"
                               f" · {plural(n.get('lists', 0), 'game list')}")
            what.setWordWrap(True)
            self.lay.addWidget(what)
            note = muted_label("First a backup of how things are now is made. Games whose files aren't in the backup "
                               "keep the files this PC has, or come back as “Not on PC”. Games that aren't in the "
                               "backup stay. Your sign-ins aren't touched.")
            note.setWordWrap(True)
            self.lay.addWidget(note)
            if self.info.originals_elsewhere:
                away = muted_label(_elsewhere_text(self.info))
                away.setWordWrap(True)
                self.lay.addWidget(away)
        self.lay.addWidget(self.progress)
        self.lay.addWidget(self.result)
        self.itch_btn = button("Download again from itch", "download")
        self.itch_btn.setVisible(False)
        self.itch_btn.clicked.connect(self._itch)
        self.close_btn = cancel_button(self)
        self.go = primary_button("Restore")
        self.go.setEnabled(self.info is not None)
        self.go.clicked.connect(self._go)
        self.lay.addLayout(dialog_footer(self.go, cancel=self.close_btn, left=[self.itch_btn]))
        self.linked: list[str] = []

    def _busy(self, on: bool) -> None:
        self.go.setEnabled(not on and self.info is not None)
        self.close_btn.setEnabled(not on)

    def _go(self) -> None:
        self.ctx.originals.pause()       # the restore swaps the library
        self._run(backup.restore, self.path, backup.Places.current(self.ctx.library.root),
                  backup.folder_of(self.ctx.settings), work="restoring a backup",
                  app_done=self._reload_app, on_done=self._done)

    def _reload_app(self, _res: backup.RestoreResult) -> None:
        """The restored settings, lists and library replace the app's, also when the dialog is gone already."""
        from pspurp.core import Library, Settings
        from pspurp.core.lists import GameLists
        ctx = self.ctx
        ctx.settings = Settings.load()
        ctx.lists = GameLists()
        try:
            ctx.replace_library(Library(ctx.settings.library_path))
        except PSPURPError as e:
            show_error(self, str(e))   # (no parent once the dialog is gone)
        ctx.settings_changed.emit()
        ctx.lists_changed.emit()

    def _done(self, res: backup.RestoreResult) -> None:
        ctx = self.ctx
        self.go.setVisible(False)
        self.close_btn.setText("Close")
        self.linked = [g for g in res.itch_linked if g in ctx.library]
        local = len(res.not_on_pc) - len(self.linked)
        k = len(self.linked)
        self._show_result("ok", "Backup restored",
                         f"{plural(res.games, 'game')} in the library." +
                         (f" {plural(k, 'itch.io game')} {'is' if k == 1 else 'are'} “Not on PC”: download "
                          f"{'it' if k == 1 else 'them'} again below." if k else "") +
                         (f" {plural(local, 'game')} added by hand {'stays' if local == 1 else 'stay'} “Not on "
                          "PC” until you locate or copy back the files." if local > 0 else "") +
                         _newer_saves_text(res.newer_saves) + _no_original_text(res.no_original))
        self.itch_btn.setVisible(bool(self.linked))
        self.itch_btn.setText(f"Download again from itch ({len(self.linked)})")

    def _itch(self) -> None:
        if redownload_all(self.ctx, self.linked, self.parentWidget()) is not None:
            self.itch_btn.setEnabled(False)
