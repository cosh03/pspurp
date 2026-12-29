"""Game detail dialog: title, icon & background with crop + PSP preview, compatibility notes, notes, remove."""
from __future__ import annotations

import html
from functools import partial
from pathlib import Path
from typing import Optional

import shiboken6
from PIL import Image
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFontDatabase, QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
                               QPushButton, QScrollArea, QSizePolicy, QSplitter, QVBoxLayout, QWidget)

from pspurp.core import (GameRecord, Layout, PSPURPError, SyncState, dates, fill_rtp_for, game_fixes, game_updates, human_size, plural,
                         rtp_install, storage, runlog, translate)

from .context import AppContext
from .image_tools import CropWidget, PspPreview, image_filter, pil_to_pixmap
from .jobs import Job, guarded
from .lists_ui import AddListButton, LikeButton, ListLinks, fill_add_menu
from .translate_dialog import TranslateDialog
from .widgets import (Card, Chip, ProgressPanel, button, chip_colors, confirm, edge_note, fit_to_screen, hline, muted_label, primary_button, section_label, show_error,
                      subtitle_label, sync_chip, title_label, warn_label)
from .widgets import dialog_footer, run_modal


LINK_ITCH = "pspurp:link-itch"


def _error_text(e: Exception) -> str:
    """A PSPURPError says it plainly already; a file error gets a sentence instead of "[Errno 13] …"."""
    if isinstance(e, OSError):
        return ("PSPURP couldn't change the game's files on this PC"
                + (f" ({e.strerror.lower()})" if getattr(e, "strerror", None) else "")
                + ". Is a file open in another program, or the folder read-only?")
    return str(e)


def systems_experimental_note(rec: GameRecord) -> str:
    from pspurp.core.systems import love
    return getattr(rec.sys, "experimental_note", "") or love.EXPERIMENTAL_NOTE


class GameDetailDialog(QDialog):
    sync_requested = Signal()
    list_requested = Signal(str)       # open this game list
    settings_requested = Signal(str)   # a Settings section key (SettingsPage.scroll_to), "" = the top

    def _ref(self):
        from pspurp.core.lists import GameRef
        return GameRef.from_record(self.lib.get(self.gid) if self.gid in self.lib else self.rec)

    def _refresh_like(self) -> None:
        ref = self._ref()
        self.like_btn.set_liked(self.ctx.lists.is_liked(ref))
        lists = self.ctx.lists.own_with(ref)
        self.add_list_btn.set_lists(lists)
        self.list_links.set_lists(lists)

    def _toggle_like(self) -> None:
        self.ctx.toggle_like(self._ref())
        self._refresh_like()

    def _add_to_list_menu(self) -> None:
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        fill_add_menu(menu, self.ctx, [self._ref()], self)
        menu.exec(self.add_list_btn.mapToGlobal(self.add_list_btn.rect().bottomLeft()))

    def __init__(self, ctx: AppContext, game_id: str, parent: QWidget | None = None,
                 sync_state: Optional[SyncState] = None, psp_bytes: Optional[int] = None) -> None:
        """``sync_state`` / ``psp_bytes``: where the game is and what its copy takes on the PSP, as of the last
        card read (None = not known)."""
        super().__init__(parent)
        self.ctx = ctx
        self.gid = game_id
        self.lib = ctx.library
        self.rec: GameRecord = self.lib.get(game_id)
        self.removed = False
        self._fix_job: Optional[Job] = None                 # looks once for a fix made for this game
        self._fix_found = game_fixes.Found()
        self.setWindowTitle(self.rec.title)
        self.setMinimumSize(900, 620)
        fit_to_screen(self, 1080, 740)
        self.current_image: Optional[Image.Image] = None
        self.current_source: str = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 18)
        root.setSpacing(12)

        # header
        head = QHBoxLayout()
        head.setSpacing(12)
        self.title_edit = QLineEdit(self.rec.title)
        self.title_edit.setObjectName("Title")
        self.title_edit.setStyleSheet("font-size: 16pt; font-weight: bold;")
        self.title_edit.setToolTip("This is the name shown on the PSP. Click to change it.")
        self.title_edit.editingFinished.connect(self._save_title)
        self.title_edit.setCursorPosition(0)
        head.addWidget(self.title_edit, 1)
        self.status_chip = Chip()
        head.addWidget(self.status_chip, 0, Qt.AlignmentFlag.AlignVCenter)
        self.system_chip = Chip(self.rec.sys.label, "warn" if self.rec.experimental else "neutral")
        self.system_chip.setToolTip(self.rec.sys.long_label or self.rec.kind)
        head.addWidget(self.system_chip, 0, Qt.AlignmentFlag.AlignVCenter)
        # where the game is, as the Library card says it (known once the PSP was connected)
        self.sync_chip = Chip()
        if sync_state is not None:
            self.sync_chip.set(*sync_chip(sync_state))
            self.sync_chip.setToolTip("As of the last time the PSP was connected. Sync puts the game on the PSP "
                                      "or brings it up to date.")
        self.sync_chip.setVisible(sync_state is not None)
        head.addWidget(self.sync_chip, 0, Qt.AlignmentFlag.AlignVCenter)
        self.like_btn = LikeButton()
        self.like_btn.clicked.connect(self._toggle_like)
        head.addWidget(self.like_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.add_list_btn = AddListButton()
        self.add_list_btn.clicked.connect(self._add_to_list_menu)
        head.addWidget(self.add_list_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(head)
        self.meta = subtitle_label("")
        self.meta.setOpenExternalLinks(False)
        self.meta.linkActivated.connect(self._meta_link)
        root.addWidget(self.meta)
        self.list_links = ListLinks()
        self.list_links.open_list.connect(self._relay_list)
        root.addWidget(self.list_links)
        ctx.lists_changed.connect(self._refresh_like)
        self._refresh_like()

        split = QSplitter()
        split.setChildrenCollapsible(False)
        root.addWidget(split, 1)

        # left: look on the PSP
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 8, 0)
        ll.setSpacing(10)
        ll.addWidget(section_label("How it looks on the PSP"))
        self.preview_caption = muted_label("")     # which screen the preview draws (the memory stick's layout)
        ll.addWidget(self.preview_caption)
        self.preview = PspPreview()
        self.preview.set_display_width(400)
        # keep the PSP-screen preview at its real 480:272 shape; a short window scrolls instead of squeezing it
        self.preview.setFixedSize(400, round(400 * 272 / 480))
        pv_wrap = QHBoxLayout()
        pv_wrap.addWidget(self.preview)
        pv_wrap.addStretch(1)
        ll.addLayout(pv_wrap)
        pick_row = QHBoxLayout()
        pick_row.setSpacing(8)
        pick_row.addWidget(QLabel("Picture:"))
        self.source_combo = QComboBox()
        self.source_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.source_combo.currentIndexChanged.connect(self._source_changed)
        pick_row.addWidget(self.source_combo, 1)
        ll.addLayout(pick_row)
        # other pictures: a file, or the itch.io cover and screenshots (as Library › Change cover…), on their own
        # row so the Picture list keeps the column's width
        other_row = QHBoxLayout()
        other_row.setSpacing(8)
        choose = button("Choose a file…", "image")
        choose.clicked.connect(self._choose_file)
        other_row.addWidget(choose)
        self.itch_cover_btn = button("From itch.io…", "download")
        self.itch_cover_btn.clicked.connect(self._cover_from_itch)
        other_row.addWidget(self.itch_cover_btn)
        other_row.addStretch(1)
        ll.addLayout(other_row)
        ll.addWidget(muted_label("Drag the box to choose which part becomes the icon. Drag the corner or scroll to resize."))
        self.crop = CropWidget()
        self.crop.box_changed.connect(self._box_changed)
        self.crop.setMinimumHeight(180)
        ll.addWidget(self.crop, 1)
        act = QHBoxLayout()
        act.setSpacing(8)
        self.icon_preview = QLabel()
        self.icon_preview.setFixedSize(72, 40)
        self.icon_preview.setStyleSheet("background: #000; border-radius: 0;")
        self.icon_preview.setScaledContents(True)
        act.addWidget(self.icon_preview)
        self.use_icon = primary_button("Use as icon")
        self.use_icon.clicked.connect(self._apply_icon)
        act.addWidget(self.use_icon)
        self.use_bg = button("Use as background")
        self.use_bg.clicked.connect(self._apply_background)
        act.addWidget(self.use_bg)
        reset = self.reset_box_btn = button("Reset box", kind="Flat")
        reset.clicked.connect(self.crop.reset_box)
        act.addWidget(reset)
        act.addStretch(1)
        ll.addLayout(act)
        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        left_scroll.setWidget(left)
        split.addWidget(left_scroll)

        # right: notes & details
        right = QScrollArea()
        right.setWidgetResizable(True)
        rw = QWidget()
        rl = QVBoxLayout(rw)
        rl.setContentsMargins(8, 0, 0, 0)
        rl.setSpacing(12)
        rl.addWidget(section_label("Will it run well?"))
        self.compat_card = Card(margin=14, spacing=8)
        rl.addWidget(self.compat_card)
        # a newer version on itch.io (games downloaded from itch through PSPURP)
        self.update_section = section_label("Updates")
        self.update_card = Card(margin=14, spacing=8)
        rl.addWidget(self.update_section)
        rl.addWidget(self.update_card)
        gu = ctx.game_updates
        conns = []
        if gu is not None:
            conns.append((gu.changed, gu.changed.connect(self._update_changed)))   # new size, notes after an update
            conns.append((gu.busy_changed, gu.busy_changed.connect(self._update_busy)))
        conns.append((ctx.busy_changed, ctx.busy_changed.connect(self._game_busy)))
        rq = getattr(ctx, "rebuilds", None)
        if rq is not None:
            conns.append((rq.changed, rq.changed.connect(self._rebuilds_changed)))
            conns.append((rq.progress, rq.progress.connect(self._rebuild_progress)))
        self.finished.connect(lambda *_: [sig.disconnect(c) for sig, c in conns])
        takes_controls = self.rec.sys.takes_controls(self.lib.game_dir(self.rec.id))
        hints = [h for h in (self.rec.sys.controls_hint if takes_controls else "The game's own player sets the buttons.",
                             self.rec.sys.saves_hint, self.rec.sys.settings_hint) if h]
        ctl = self._controls_line() if takes_controls else ""
        if ctl:
            hints = hints[:2] + [ctl] + hints[2:]
        self.psp_card: Optional[Card] = None
        self.controls_label: Optional[QLabel] = None
        from ..core import controls as _ctl
        has_controls = bool(_ctl.engine_for_system(self.rec.system)) and takes_controls
        if hints or has_controls:
            rl.addWidget(section_label("On the PSP"))
            self.psp_card = Card(margin=14, spacing=6)
            for h in hints[:4]:
                lb = muted_label(h)
                lb.setWordWrap(True)
                self.psp_card.body.addWidget(lb)
                if h == ctl:
                    self.controls_label = lb
            self.ctl_warn_label: Optional[QLabel] = None
            if has_controls:
                self.ctl_warn_label = warn_label("")   # "2 game controls not mapped: …" (Controls… → Game controls)
                self.psp_card.body.addWidget(self.ctl_warn_label)
                self._fill_ctl_warn()
                self.controls_btn = button("Controls…", "gear")
                self.controls_btn.setToolTip("Which PSP button does what in this game (presets, Auto, your changes).")
                self.controls_btn.clicked.connect(self._edit_controls)
                self.psp_card.body.addWidget(self.controls_btn, 0, Qt.AlignmentFlag.AlignLeft)
            if self.rec.system == "godot":
                self.godot_btn = button("Godot options…", "gear")
                self.godot_btn.setToolTip("Scaling, screen fit, texture filter and texture budget for this game.")
                self.godot_btn.clicked.connect(self._godot_options)
                self.psp_card.body.addWidget(self.godot_btn, 0, Qt.AlignmentFlag.AlignLeft)
            rl.addWidget(self.psp_card)
        # what happened the last time it ran on the PSP (lastrun.log, copied when the card was read)
        self.run_section = section_label("Last run on the PSP")
        self.run_card = Card(margin=14, spacing=6)
        rl.addWidget(self.run_section)
        rl.addWidget(self.run_card)
        self._fill_last_run()
        # the translator only knows RPG Maker games
        # where the game's space goes, on this PC (counted off the UI thread) and on the PSP
        self.sync_state, self.psp_bytes = sync_state, psp_bytes
        self.space_section = section_label("Space")
        self.space_card = Card(margin=14, spacing=6)
        self.space_pc = QLabel("On this PC: counting…")
        self.space_parts = muted_label("")
        self.space_psp = QLabel("")
        self.space_psp.setWordWrap(True)
        self.free_btn = button("Free up space…", "")
        self.free_btn.setToolTip("Keep only the PSP version, or remove the game's files from this PC "
                                 "(you can get them back later)")
        self.free_btn.clicked.connect(self._free_space)
        for w in (self.space_pc, self.space_parts, self.space_psp):
            self.space_card.body.addWidget(w)
        self.space_card.body.addWidget(self.free_btn, 0, Qt.AlignmentFlag.AlignLeft)
        rl.addWidget(self.space_section)
        rl.addWidget(self.space_card)
        self.space: Optional[dict] = None
        self._space_job: Optional[Job] = None
        self._count_space()
        self.lang_section = section_label("Languages")
        self.lang_card = Card(margin=14, spacing=8)
        self.lang_section.setVisible(self.rec.system == "rpgmaker")
        self.lang_card.setVisible(self.rec.system == "rpgmaker")
        rl.addWidget(self.lang_section)
        rl.addWidget(self.lang_card)
        rl.addWidget(section_label("Your notes"))
        self.notes = QPlainTextEdit(self.rec.notes)
        self.notes.setPlaceholderText("Anything you want to remember about this game (where you got it, cheats, progress…)")
        self.notes.setMinimumHeight(110)
        # saved when typing pauses (each save writes the whole library file) and when the dialog closes
        self._notes_timer = QTimer(self)
        self._notes_timer.setSingleShot(True)
        self._notes_timer.setInterval(600)
        self._notes_timer.timeout.connect(self._save_notes)
        self.notes.textChanged.connect(self._notes_changed)
        self.finished.connect(self._finished_save_notes)   # bound method: a lambda with self kept the page alive
        rl.addWidget(self.notes)
        rl.addStretch(1)
        right.setWidget(rw)
        split.addWidget(right)
        split.setSizes([560, 420])

        # footer
        self.remove_btn = button("Remove from library", "trash", kind="Danger")
        self.remove_btn.clicked.connect(self._remove)
        self.pc_only_check = QCheckBox("Keep on PC only (don't put it on the PSP)")
        self.pc_only_check.setToolTip("Syncs leave this game unticked and list it last. "
                                      "If it is on the memory stick, the sync offers to remove it there.")
        self.pc_only_check.setChecked(not self.rec.psp_sync)
        self.pc_only_check.toggled.connect(self._pc_only_changed)
        side: list[QWidget] = [self.remove_btn, self.pc_only_check]
        self.numbers_combo = None
        if self.rec.system == "love":
            # which LÖVE player: single-precision numbers (fast) or double (as on a PC, about half the update speed)
            self.numbers_combo = QComboBox()
            for text, value in (("Numbers: automatic", ""), ("Numbers: precise (slower)", "precise"),
                                ("Numbers: fast", "fast")):
                self.numbers_combo.addItem(text, value)
            self.numbers_combo.setToolTip(
                "The PSP's LÖVE player counts in single precision (fast). A game whose timers or fades wait for an "
                "exact value can stall that way: the precise player counts as a PC does, at about half the speed. "
                "Automatic picks it when the game's code looks like it needs it.")
            self.numbers_combo.setCurrentIndex(max(0, self.numbers_combo.findData(self.rec.numbers or "")))
            self.numbers_combo.currentIndexChanged.connect(self._numbers_changed)
            side.append(self.numbers_combo)
        close = primary_button("Done")
        close.clicked.connect(self.accept)
        root.addLayout(dialog_footer(close, left=side))

        self._fill_sources()
        self._refresh()

    # --- data -------------------------------------------------------------
    def _refresh(self) -> None:
        self.rec = self.lib.get(self.gid)
        from .library_page import status_text
        self.status_chip.set(*status_text(self.rec, False))
        from .library_page import added_text
        added = added_text(self.rec)       # "added 11 Jun 2025", as the Library's list rows say it
        esc = html.escape   # a rich-text line: "<", "&" in a file name are text, not markup
        self.meta.setText(f"{esc(self.rec.kind)} · {human_size(self.rec.size_bytes)}" + (f" · {added}" if added else "")
                          + (f" · from “{esc(self.rec.source)}”" if self.rec.source else "")
                          + (f' · <a href="{esc(self.rec.itch_url)}">Open on itch.io</a>' if self.rec.itch_url
                             else f' · <a href="{LINK_ITCH}">Link to itch.io page…</a>')
                          + (f" · <b>{storage.STATE_CHIP[storage.state_of(self.rec)]}</b>"
                             if storage.state_of(self.rec) in storage.STATE_CHIP else ""))
        self.preview.set_files(self.lib.pic1_path(self.gid), self.lib.icon0_path(self.gid), self.rec.title)
        launcher = self.ctx.layout == Layout.PSPURP     # one PSPURP icon: the game shows as a launcher cover
        self.preview.set_launcher(launcher, self.rec.sys.long_label)
        self.preview_caption.setText("Its cover in the PSPURP launcher (the picture is the icon)." if launcher else
                                     "In the PSP's game menu: its icon, title and background.")
        self._fill_compat()
        self._fill_update()
        self._fill_languages()
        self._fill_space()
        self._fill_remove()
        can = bool(self.rec.itch_url or self.ctx.itch_signed_in)
        self.itch_cover_btn.setEnabled(can)
        self.itch_cover_btn.setToolTip("The game's itch.io cover or one of its screenshots" if can else
                                       "Link the game to its itch.io page first (Link to itch.io page… above)")

    def _fill_remove(self) -> None:
        """Removing deletes the game's folder: not while an update, rebuild or RTP fill works in it."""
        busy = self.gid in self.ctx.busy
        self.remove_btn.setEnabled(not busy)
        self.remove_btn.setToolTip("Being worked on: remove it when that's finished" if busy else "")

    def _meta_link(self, href: str) -> None:
        if href == LINK_ITCH:
            from .itch_automatch_ui import LinkItchDialog
            if run_modal(LinkItchDialog(self.ctx, self.gid, self)):
                self._refresh()
                self._fill_sources()
            return
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl(href))

    def _controls_line(self) -> str:
        """Read-only controls summary: the game's preset (+ mapping), or the player's default."""
        from ..core import controls
        try:
            lines = controls.summary(self.lib, self.rec)
            if lines:
                return "Controls — " + lines[0] + ". " + " · ".join(lines[1:])
            eng = controls.engine_for_system(self.rec.system)
            p = controls.find_preset(controls.engine_default(self.lib, eng), self.lib, eng) if eng else None
            return f"Controls — {p.name} (the player's own)." if p else ""
        except (OSError, ValueError):
            return ""

    def _godot_options(self) -> None:
        from .godot_options import GodotOptionsDialog
        dlg = GodotOptionsDialog(self.ctx, self.gid, parent=self)
        run_modal(dlg)
        if dlg.saved is not None:
            self._refresh()

    def _edit_controls(self) -> None:
        from .controls_editor import ControlsEditorDialog
        try:
            dlg = ControlsEditorDialog(self.ctx, game_id=self.gid, parent=self)
        except PSPURPError as e:
            show_error(self, str(e))
            return
        run_modal(dlg)
        self.rec = self.lib.get(self.gid)
        if self.controls_label is not None:
            self.controls_label.setText(self._controls_line())
        self._fill_ctl_warn()

    def _fill_ctl_warn(self) -> None:
        lb = getattr(self, "ctl_warn_label", None)
        if lb is None:
            return
        from ..core import controls
        text = controls.game_controls_line(self.lib, self.rec)
        lb.setText(("⚠ " + text + " (Controls… › Game controls)") if text else "")
        lb.setVisible(bool(text))

    def _fill_last_run(self) -> None:
        try:
            run = runlog.latest_run(self.lib, self.gid)
        except OSError:
            run = None
        self.run_section.setVisible(run is not None)
        self.run_card.setVisible(run is not None)
        if run is None:
            return
        lay = self.run_card.body
        sm = run.summary
        row = QHBoxLayout()
        row.setSpacing(10)
        kind = "danger" if sm.failed else ("ok" if sm.state == runlog.STATE_OK else "neutral")
        bar = QFrame()   # thin coloured edge, as in "Will it run well?"
        bar.setFixedWidth(3)
        bar.setStyleSheet(f"QFrame {{ background: {chip_colors(kind)[0]}; border: none; }}")
        row.addWidget(bar)
        text = QLabel("Last run on PSP: " + (sm.text if sm.state != runlog.STATE_NONE else "only the player's own log"))
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(text, 1)
        holder = QWidget()
        holder.setLayout(row)
        lay.addWidget(holder)
        older = sm.failed and runlog.PlayerAges(self.lib).older(run)
        read = dates.local_text(run.collected, with_time=True)
        more = [b for b in (sm.details, f"read from the memory stick {read}" if read else "",
                            "older player (updated since)" if older else "") if b]
        if more:
            lay.addWidget(muted_label(" · ".join(more)))
        self.run_log = QPlainTextEdit(run.full_text())
        self.run_log.setReadOnly(True)
        self.run_log.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.run_log.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.run_log.setMinimumHeight(200)
        self.run_log.setVisible(False)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        tog = QPushButton("Show log")
        tog.setObjectName("Flat")
        tog.setCursor(Qt.CursorShape.PointingHandCursor)
        tog.setStyleSheet("text-align: left; padding: 2px 4px; color: palette(link);")
        self._run_log_tog = tog
        tog.clicked.connect(self._toggle_run_log)   # bound methods only: see _fill_compat
        btns.addWidget(tog)
        copy = button("Copy", kind="Flat")
        copy.setToolTip("Copy the whole log (with the player's own logs) to the clipboard")
        copy.clicked.connect(lambda _=False, b=copy, t=run.full_text(): (QGuiApplication.clipboard().setText(t),
                                                                         b.setText("Copied")))
        btns.addWidget(copy)
        btns.addStretch(1)
        lay.addLayout(btns)
        lay.addWidget(self.run_log)

    def _fill_languages(self) -> None:
        if self.rec.system != "rpgmaker":
            self.translations = []
            return
        lay = self.lang_card.body
        while lay.count():
            it = lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        try:
            self.translations = translate.list_translations(self.rec, lib=self.lib)
        except OSError:            # the game's files aren't on this PC
            self.translations = []
        names = ["Original"] + [t.name for t in self.translations]
        lay.addWidget(QLabel(" · ".join(names)))
        if self.translations:
            for t in self.translations:
                row = QHBoxLayout()
                row.setSpacing(8)
                lb = QLabel(t.name + (" — made by PSPURP" if t.made_by_pspurp else ""))
                lb.setObjectName("Muted")
                row.addWidget(lb, 1)
                rm = button("Remove", kind="Flat")
                rm.translation = t
                rm.clicked.connect(self._remove_clicked_translation)
                row.addWidget(rm)
                holder = QWidget()
                holder.setLayout(row)
                lay.addWidget(holder)
            lay.addWidget(muted_label("The PSP shows a language menu when the game starts."))
        else:
            lay.addWidget(muted_label("Claude can translate the whole game into another language. The new language "
                                      "is added next to the original; you pick one when the game starts on the PSP."))
        self.translate_btn = button("Translate…")
        self.translate_btn.clicked.connect(self._translate)
        if storage.needs_files_tip(self.rec):   # translating reads the game's own files
            self.translate_btn.setEnabled(False)
            self.translate_btn.setToolTip(storage.needs_files_tip(self.rec))
        lay.addWidget(self.translate_btn, 0, Qt.AlignmentFlag.AlignLeft)

    def _translate(self) -> None:
        dlg = TranslateDialog(self.ctx, self.gid, self)
        dlg.sync_requested.connect(self._relay_sync)
        dlg.settings_requested.connect(self._relay_settings)
        run_modal(dlg)
        self._refresh()

    def _relay_list(self, list_id: str) -> None:
        self.list_requested.emit(list_id)
        self.accept()

    def _relay_sync(self) -> None:
        self.sync_requested.emit()
        self.accept()

    def _relay_settings(self, section: str = "") -> None:
        self.settings_requested.emit(section)
        self.accept()

    def _remove_translation(self, t) -> None:
        if not confirm(self, f"Remove {t.name}?",
                       f"The {t.name} language files leave this game in your library. The next sync removes them "
                       "from the PSP too. You can translate again later; finished work is kept, so it costs nothing.",
                       "Remove", destructive=True):
            return
        try:
            translate.remove_translation(self.rec, t.folder, lib=self.lib)
        except (PSPURPError, OSError) as e:
            show_error(self, "The language files couldn't be removed.", str(e))
            return
        self._refresh()
        self.ctx.library_changed.emit()

    def _memory_row(self) -> Optional[tuple[str, str, str]]:
        """LÖVE, Godot, GameMaker: will the game fit the memory of the PSP of the connected stick (its report or picked
        model)?"""
        info = getattr(self.ctx, "psp_info", None)
        if self.rec.system == "godot" and info is not None:
            from pspurp.core.psp_device import godot_memory_verdict
            gv = godot_memory_verdict(info.model)
            return None if gv is None or gv.level == "ok" else ("warn", gv.text, "")
        if self.rec.system == "gamemaker" and info is not None:
            from pspurp.core.gamemaker_convert import memory_need_mb
            from pspurp.core.psp_device import gamemaker_memory_verdict
            mv = gamemaker_memory_verdict(memory_need_mb(self.ctx.library.game_dir(self.rec.id)), info.model)
            return None if mv is None or mv.level == "ok" else ("warn", mv.text, "")
        if self.rec.system != "love" or info is None or info.model is None:
            return None
        try:
            from pspurp.core.psp_device import decoded_image_bytes, eboot_memsize, love_memory_verdict
            v = love_memory_verdict(decoded_image_bytes(self.ctx.library.game_dir(self.rec.id)), info.model,
                                    eboot_memsize(self.rec.sys.engine_eboot()))
        except Exception:  # noqa: BLE001 - a nicety
            return None
        if v is None:
            return None
        return ("ok" if v.level == "ok" else "warn", v.text, "")

    def _update_changed(self) -> None:
        if self.gid in self.lib:
            self._refresh()

    def _update_busy(self, _busy: bool) -> None:
        self._fill_update()

    def _game_busy(self, gid: str, busy: bool) -> None:
        if gid == self.gid:
            self._fill_update()
            self._fill_remove()
            self._stop_fix_job()           # it reads the originals, which may be about to go
            if not busy and gid in self.lib:
                self._fix_job, self._fix_found = None, game_fixes.Found()      # for the new files
                self._fill_compat()        # a rebuild finished: its note goes
                self._count_space()        # an update / rebuild / freeing changed the files
            if gid in self.lib:
                self._fill_space()

    def _fill_update(self) -> None:
        """"Updates": the newer version on itch.io with what changed and an Update button, or when it was checked."""
        if self.gid not in self.lib:
            return
        rec = self.lib.get(self.gid)
        show = game_updates.is_itch_download(rec)
        self.update_section.setVisible(show)
        self.update_card.setVisible(show)
        lay = self.update_card.body
        while lay.count():
            it = lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
            elif it.layout():
                while it.layout().count():
                    w = it.layout().takeAt(0).widget()
                    if w:
                        w.deleteLater()
        if not show:
            return
        gu = self.ctx.game_updates
        info = game_updates.available(rec)
        st = rec.itch_update or {}
        busy = self.gid in self.ctx.busy
        row = QHBoxLayout()
        row.setSpacing(8)
        if info:
            lay.addWidget(edge_note("accent", game_updates.describe(info)))
            lay.addWidget(muted_label("Updating keeps your saves, controls, notes, cover and lists. The next sync puts "
                                      "the new version on the PSP."))
            btn = primary_button("Updating…" if busy else "Update", "download")
            btn.setEnabled(not busy and gu is not None and gu.update_job is None)
            btn.clicked.connect(self._update_game)
            row.addWidget(btn)
        else:
            done = st.get("done") or {}
            checked = game_updates.nice_date(st.get("checked", ""))
            if done and done.get("at", "")[:10] == (st.get("checked", "") or "")[:10]:
                lay.addWidget(edge_note("ok", f"Updated on {game_updates.nice_date(done.get('at', ''))} to "
                                              f"“{done.get('to', '')}”" + (f" ({game_updates.nice_date(done.get('to_date', ''))})"
                                                                         if done.get("to_date") else "") + "."))
            elif checked:
                lay.addWidget(edge_note("ok", f"You have the newest version from itch.io (checked {checked})."))
            else:
                lay.addWidget(edge_note("neutral", "Not checked for a newer version yet. PSPURP looks once a day "
                                                   "while you're signed in to itch.io.", muted=True))
            checking = gu is not None and gu.checking       # the quiet daily check gives way to a click
            chk = button("Checking…" if checking else "Check now", "sync")
            chk.setEnabled(gu is not None and gu.can_check and not busy)
            chk.clicked.connect(self._check_update)
            row.addWidget(chk)
        row.addStretch(1)
        holder = QWidget()
        holder.setLayout(row)
        lay.addWidget(holder)

    def _fill_compat(self) -> None:
        lay = self.compat_card.body
        while lay.count():
            it = lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        rec = self.rec
        self._rebuild_hint = False
        self.rb_panel = None
        rq = getattr(self.ctx, "rebuilds", None)
        rb = rq.item_for(self.gid) if rq is not None else None
        self._rb_state = rb.state if rb is not None else ""
        rows: list[tuple[str, str, str]] = []  # kind, text, details
        is_rpgmaker = rec.system == "rpgmaker"
        issues = list(rec.compat.issues)
        if rec.experimental:
            # the "experimental" note always comes first, clearly visible
            exp = next((i for i in issues if getattr(i, "code", "").endswith("_experimental")), None)
            rows.append(("warn", exp.message if exp else systems_experimental_note(rec), ""))
            issues = [i for i in issues if not getattr(i, "code", "").endswith("_experimental")]
        if rec.needs_rtp and is_rpgmaker:
            rows.append(("warn", "This game needs the free RPG Maker RTP files (shared pictures and music it doesn't "
                                 "include). The RTP button below adds them; PSPURP downloads the standard files "
                                 "first if they aren't on this computer yet.", ""))
        for issue in issues:
            kind = "warn" if issue.severity.value == "warning" else "info"
            rows.append((kind, issue.message, "\n".join(issue.files[:40]) + ("\n…" if len(issue.files) > 40 else "")))
        for note in (rec.import_notes or []):
            rows.append(("info", note, ""))
        fix = self._fix_state()
        rows += [(kind, text, "") for kind, text in fix.lines]
        from pspurp.core.systems import base as _sysbase
        try:
            hint = _sysbase.rebuild_hint(rec, self.ctx.library.game_dir(rec.id))
        except Exception:  # noqa: BLE001 - a hint never breaks the page
            hint = ""
        if hint:
            rows.append(("warn", hint, ""))
            self._rebuild_hint = True
        if rec.audio_failed:
            rows.append(("warn", f"{plural(len(rec.audio_failed), 'music or sound file')} couldn't be converted; "
                                 f"{'it' if len(rec.audio_failed) == 1 else 'they'}'ll be silent on the PSP.",
                         "\n".join(f"{k}: {v}" for k, v in list(rec.audio_failed.items())[:40])))
        if rec.rtp_added:
            rows.append(("info", f"{plural(len(rec.rtp_added), 'RTP file')} {'was' if len(rec.rtp_added) == 1 else 'were'} added so the game is complete.", "\n".join(rec.rtp_added[:40])))
        mem = self._memory_row()
        if mem is not None and mem[0] != "ok":
            rows.append(mem)
        if not rows:
            rows.append(("ok", "Everything looks good. This game should run fine on the PSP.", ""))
        if mem is not None and mem[0] == "ok":
            rows.append(mem)
        for kind, text, details in rows:
            row = QHBoxLayout()
            row.setSpacing(10)
            bar = QFrame()   # a thin coloured edge per note (warn / info / ok) instead of a boxed dot
            bar.setFixedWidth(3)
            bar.setStyleSheet(f"QFrame {{ background: {chip_colors(kind)[0]}; border: none; }}")
            row.addWidget(bar)
            col = QVBoxLayout()
            col.setSpacing(2)
            lb = QLabel(text)
            lb.setWordWrap(True)
            col.addWidget(lb)
            if details:
                det = QLabel(details)
                det.setObjectName("Muted")
                det.setWordWrap(True)
                det.setVisible(False)
                det.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                tog = QPushButton("Show which files")
                tog.setObjectName("Flat")
                tog.setCursor(Qt.CursorShape.PointingHandCursor)
                tog.setStyleSheet("text-align: left; padding: 2px 4px; color: palette(link);")
                tog.clicked.connect(lambda _=False, d=det, b=tog: (d.setVisible(not d.isVisible()),
                                                                  b.setText("Hide files" if d.isVisible() else "Show which files")))
                col.addWidget(tog, 0, Qt.AlignmentFlag.AlignLeft)
                col.addWidget(det)
            row.addLayout(col, 1)
            holder = QWidget()
            holder.setLayout(row)
            lay.addWidget(holder)
        if rb is not None and rb.state in ("done", "failed"):
            lay.addWidget(edge_note("ok" if rb.state == "done" else "danger", rb.label()))
        if rb is not None and rb.active:
            # the Rebuild button became the rebuild: Queued / the step and its %, a bar, Cancel
            self.rb_panel = ProgressPanel()
            # A bound method, never a lambda that holds self: PySide keeps a lambda alive with the connection, so a
            # card row deleted later (deleteLater above) could drop the dialog's last reference from inside its own
            # destructor and the dialog would delete that row a second time (heap corruption, "shared QObject was
            # deleted directly"). Bound methods are held weakly.
            self.rb_panel.cancel_requested.connect(self._cancel_rebuild)
            self._show_rebuild(rb)
            lay.addWidget(self.rb_panel)
        elif self._rebuild_hint:
            from pspurp.core.systems.base import rebuild_source
            self.rebuild_btn = primary_button("Try again" if rb is not None and rb.state == "failed" else "Rebuild")
            source, busy = bool(rebuild_source(rec, self.ctx.library.game_dir(self.gid))), self.gid in self.ctx.busy
            self.rebuild_btn.setEnabled(not busy)
            # a greyed button says why
            self.rebuild_btn.setToolTip(
                "Being worked on: rebuild it when that's finished" if busy else
                "Convert it again with this PSPURP (downloads it again when needed)" if source else
                "Asks for the game's original download and converts it again. Saves, cover and settings stay.")
            self.rebuild_btn.clicked.connect(self._rebuild)
            lay.addWidget(self.rebuild_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self._add_fix_switch(lay, fix, rb is not None and rb.active)
        if rec.needs_rtp and is_rpgmaker:
            have = rtp_install.rtp_dir_for(rec.kind, self.ctx.settings.rtp_path) is not None
            self.rtp_btn = primary_button("Add RTP files" if have else "Download and add RTP files")
            self.rtp_btn.setEnabled(have or self.ctx.settings.auto_rtp)
            if not have and not self.ctx.settings.auto_rtp:
                self.rtp_btn.setToolTip("Download the standard files in Settings first, or choose your RTP folder there.")
            self.rtp_btn.clicked.connect(self._fill_rtp)
            if storage.needs_files_tip(rec):
                self.rtp_btn.setEnabled(False)
                self.rtp_btn.setToolTip(storage.needs_files_tip(rec))
            lay.addWidget(self.rtp_btn, 0, Qt.AlignmentFlag.AlignLeft)

    # ---- a fix for this game (core/game_fixes.py)
    def _fix_state(self) -> game_fixes.State:
        entry = self.ctx.library.entry_dir(self.gid)
        if storage.state_of(self.rec) == storage.NONE:
            return game_fixes.State()
        src = self.rec.sys.fix_source(self.ctx.library.game_dir(self.gid))
        if src is not None and self._fix_job is None and self.gid not in self.ctx.busy and game_fixes.keys():
            # which one fits is worked out in the background (the original files are read), once per opened page
            job = self._fix_job = Job(game_fixes.look, src, self.rec.sys.id, refresh=self.ctx.settings.check_updates,
                                      work="looking for a fix for a game")
            job.finished_ok.connect(guarded(self, partial(self._fix_looked, job)))
            job.failed.connect(lambda *_: None)
            self.finished.connect(job.cancel)
            job.start()
        return game_fixes.state(entry, self._fix_found if src is not None else game_fixes.Found(), src is not None)

    def _stop_fix_job(self) -> None:
        if self._fix_job is not None:
            self._fix_job.cancel()

    def _fix_looked(self, job, found) -> None:
        if job is self._fix_job and found != self._fix_found and self.gid in self.lib:
            self._fix_found = found
            self._fill_compat()

    def _add_fix_switch(self, lay, fix: game_fixes.State, busy: bool) -> None:
        self.fix_check = self.fix_btn = None
        if not fix.switch:
            return
        self.fix_check = QCheckBox("Use the fix for this game")
        self.fix_check.setChecked(not fix.off)
        self.fix_check.setToolTip("Small changes that make this one game run on the PSP. Counts from the next conversion on; "
                                  "saves stay as they are.")
        self.fix_check.toggled.connect(self._fix_toggled)
        lay.addWidget(self.fix_check)
        if fix.pending and not busy and not self._rebuild_hint and self.gid not in self.ctx.busy:
            self.fix_btn = button("Convert again now")
            self.fix_btn.setToolTip("Converts the game again on this PC, in the background. The next sync copies it to the PSP.")
            self.fix_btn.clicked.connect(self._rebuild)
            lay.addWidget(self.fix_btn, 0, Qt.AlignmentFlag.AlignLeft)

    def _fix_toggled(self, on: bool) -> None:
        try:
            game_fixes.set_off(self.ctx.library.entry_dir(self.gid), not on)
        except OSError as e:
            show_error(self, "The choice couldn't be saved.", str(e))
        QTimer.singleShot(0, self._fix_redraw)       # not from inside the box's own signal: the card is built anew

    def _fix_redraw(self) -> None:
        if self.gid in self.lib:
            self._fill_compat()

    def _cancel_rebuild(self) -> None:
        rq = getattr(self.ctx, "rebuilds", None)
        if rq is not None:
            rq.cancel(self.gid)

    def _toggle_run_log(self) -> None:
        self.run_log.setVisible(not self.run_log.isVisible())
        self._run_log_tog.setText("Hide log" if self.run_log.isVisible() else "Show log")

    def _remove_clicked_translation(self) -> None:
        t = getattr(self.sender(), "translation", None)
        if t is not None:
            self._remove_translation(t)

    def _update_game(self) -> None:
        if self.ctx.game_updates is not None:
            self.ctx.game_updates.update([self.gid], self)

    def _check_update(self) -> None:
        if self.ctx.game_updates is not None:
            self.ctx.game_updates.check_one(self.gid, self)

    def _rebuild(self) -> None:
        from .storage_ui import pick_original, rebuild_games
        if not self.ctx.rebuilds.needs_file(self.gid):
            rebuild_games(self.ctx, [self.gid], self)     # the queue's change redraws this card with its progress
        elif path := pick_original(self, self.rec.title):
            self.ctx.rebuilds.enqueue([self.gid], path)

    def _show_rebuild(self, it) -> None:
        if self.rb_panel is None or not shiboken6.isValid(self.rb_panel):
            return
        if it.state == "queued":
            self.rb_panel.bar.setRange(0, 0)         # moving bar: waiting for the rebuild before it
        else:
            self.rb_panel.bar.setRange(0, 1000)
            self.rb_panel.bar.setValue(int(it.fraction * 1000))
        text = it.label()
        if it.message and it.message != "Stopping…" and it.state != "queued":
            text += f"  ·  {it.message}"
        self.rb_panel.message.setText(text)

    def _rebuilds_changed(self) -> None:
        """A rebuild was queued / started / ended / cancelled: redraw the card when this game's state moved."""
        if self.gid not in self.lib:
            return
        it = self.ctx.rebuilds.item_for(self.gid)
        if (it.state if it is not None else "") != getattr(self, "_rb_state", ""):
            self.rec = self.lib.get(self.gid)
            self._fill_compat()
        elif it is not None:
            self._show_rebuild(it)

    def _rebuild_progress(self, it) -> None:
        if it.game_id == self.gid:
            self._show_rebuild(it)

    def _picture_actions(self) -> None:
        """Use as icon / background and Reset box work on a loaded picture: off (with the reason) without one."""
        have = self.current_image is not None
        for b in (self.use_icon, self.use_bg, self.reset_box_btn):
            b.setEnabled(have)
            b.setToolTip("" if have else "Pick a picture first: the Picture list or Choose a file…")
        if not have:
            self.icon_preview.clear()

    def _fill_sources(self) -> None:
        self.current_image, self.current_source = None, ""
        self.source_combo.blockSignals(True)
        self.source_combo.clear()
        gdir = self.lib.game_dir(self.gid)
        try:
            pickable = self.lib.pickable_images(self.gid) if self.lib.game_dir(self.gid).is_dir() else []
        except OSError:
            pickable = []
        for p in pickable:
            rel = p.relative_to(gdir).as_posix() if p.is_relative_to(gdir) else str(p)
            self.source_combo.addItem(rel.replace("/", " › "), rel)
        current = self.rec.icon_source
        idx = self.source_combo.findData(current) if current else -1
        if current and idx < 0 and Path(current).is_absolute():
            self.source_combo.insertItem(0, Path(current).name, current)
            idx = 0
        if self.source_combo.count():   # picked with signals off: the picture loads once, as the initial one
            self.source_combo.setCurrentIndex(max(idx, 0))
        self.source_combo.blockSignals(False)
        if self.source_combo.count():
            self._source_changed(max(idx, 0), initial=True)
        else:
            self.crop.set_image(None)
        self._picture_actions()

    def _source_changed(self, index: int, initial: bool = False) -> None:
        src = self.source_combo.itemData(index)
        if not src:
            return
        try:
            img = self.lib.load_cover(self.gid, src)
        except (OSError, ValueError, PSPURPError):
            # opening the details with a picture that's gone (a moved file): no error box, just nothing picked
            if not initial:
                show_error(self, "That picture can't be opened.")
            self.current_image, self.current_source = None, ""
            self.crop.set_image(None)
            self._picture_actions()
            return
        self.current_image, self.current_source = img, str(src)
        box = tuple(self.rec.icon_box) if (initial and self.rec.icon_box and src == self.rec.icon_source) else None
        self.crop.set_image(img, box)
        self._picture_actions()

    def _choose_file(self) -> None:
        f, _ = QFileDialog.getOpenFileName(self, "Choose a picture", "", image_filter(self.rec.system == "rpgmaker"))
        if not f:
            return
        idx = self.source_combo.findData(f)
        if idx < 0:
            self.source_combo.insertItem(0, Path(f).name, f)
            idx = 0
        self.source_combo.setCurrentIndex(idx)

    def _cover_from_itch(self) -> None:
        """Change cover's itch.io pictures; a picked one becomes icon + background, so the page reloads them."""
        from .cover_dialog import CoverDialog
        if run_modal(CoverDialog(self.ctx, self.gid, self)) and self.gid in self.lib:
            self._refresh()
            self._fill_sources()

    def _box_changed(self, _box) -> None:
        img = self.crop.cropped()
        if img is not None:
            self.icon_preview.setPixmap(pil_to_pixmap(img))

    # --- edits ------------------------------------------------------------
    def _save_title(self) -> None:
        t = self.title_edit.text().strip()
        if not t or t == self.rec.title:
            self.title_edit.setText(self.rec.title)
            return
        try:
            self.lib.set_title(self.gid, t)
        except PSPURPError as e:
            show_error(self, str(e))
            return
        self.setWindowTitle(t)
        self._refresh()
        self.ctx.library_changed.emit()

    def _numbers_changed(self, _index: int) -> None:
        self.lib.set_numbers(self.gid, self.numbers_combo.currentData() or "")
        self.ctx.library_changed.emit()

    def _pc_only_changed(self, on: bool) -> None:
        self.lib.set_psp_sync(self.gid, not on)
        self.ctx.library_changed.emit()

    def _notes_changed(self) -> None:
        self._notes_timer.start()

    def _finished_save_notes(self, *_: object) -> None:
        self._save_notes()

    def _save_notes(self) -> None:
        self._notes_timer.stop()
        text = self.notes.toPlainText()
        if self.gid in self.lib and self.lib.get(self.gid).notes != text:
            self.lib.set_notes(self.gid, text)

    def _apply_icon(self) -> None:
        if self.current_image is None:
            return
        try:
            self.lib.set_icon(self.gid, self.current_source, self.crop.box)
        except (PSPURPError, OSError) as e:      # PIL or the file write
            show_error(self, _error_text(e))
            return
        self._refresh()
        self.ctx.library_changed.emit()

    def _apply_background(self) -> None:
        if self.current_image is None:
            return
        try:
            self.lib.set_background(self.gid, self.current_source)
        except (PSPURPError, OSError) as e:
            show_error(self, _error_text(e))
            return
        self._refresh()
        self.ctx.library_changed.emit()

    def _fill_rtp(self) -> None:
        self.rtp_btn.setEnabled(False)
        self.rtp_btn.setText("Adding RTP files…")
        self.ctx.set_busy(self.gid, True)
        self.job = Job(fill_rtp_for, self.lib, self.gid, self.ctx.settings.rtp_path,
                       auto_download=self.ctx.settings.auto_rtp)
        self.job.finished_ok.connect(self._rtp_done)
        self.job.failed.connect(self._rtp_failed)
        self.job.start()

    def _rtp_done(self, _rec) -> None:
        self.ctx.set_busy(self.gid, False)
        self._refresh()
        self._fill_sources()
        self.ctx.library_changed.emit()

    def _rtp_failed(self, msg: str, details: str) -> None:
        self.ctx.set_busy(self.gid, False)
        show_error(self, msg, details)
        self._refresh()

    # --- space ------------------------------------------------------------------
    def _count_space(self) -> None:
        if self._space_job is not None and self._space_job.isRunning():
            return
        self._space_job = job = Job(storage.entry_space, self.lib.entry_dir(self.gid), with_progress=False)
        job.finished_ok.connect(self._space_counted)
        job.start()

    def _space_counted(self, parts: dict) -> None:
        if not shiboken6.isValid(self) or self.removed:
            return
        self.space = parts
        self._fill_space()

    def _fill_space(self) -> None:
        """“On this PC: 1.2 GB” · its parts · freed earlier; “On the PSP: …”; Free up space… while there are files."""
        rec = self.rec
        if self.space is not None:
            total = sum(self.space.values())
            self.space_pc.setText(f"On this PC: {human_size(total)}")
            parts = [f"{label} {human_size(self.space[k])}" for k, label in storage.SPACE_PARTS if self.space.get(k)]
            freed = int((rec.origin or {}).get("freed_bytes") or 0)
            if freed:
                parts.append(f"{human_size(freed)} freed earlier")
            self.space_parts.setText(" · ".join(parts))
            self.space_parts.setVisible(bool(parts))
        if self.psp_bytes is not None:
            psp = f"On the PSP: {human_size(self.psp_bytes)}" + \
                  (" (the next sync updates it)" if self.sync_state == SyncState.OUTDATED else "")
        elif not rec.psp_sync:
            psp = "On the PSP: no, it is kept on PC only"
        elif self.sync_state == SyncState.NOT_ON_PSP:
            psp = "On the PSP: not yet (the next sync copies it)"
        elif self.sync_state is None:
            psp = "On the PSP: shown after the PSP has been connected once"
        else:
            psp = f"On the PSP: {sync_chip(self.sync_state)[0].removeprefix('On PSP, ')}"
        self.space_psp.setText(psp)
        self.free_btn.setVisible(storage.state_of(rec) != storage.NONE)
        self.free_btn.setEnabled(self.gid not in self.ctx.busy)

    def _free_space(self) -> None:
        from .storage_ui import FreeSpaceDialog
        run_modal(FreeSpaceDialog(self.ctx, self.gid, self))
        if self.gid not in self.lib:   # "Remove the game" was picked there
            self.removed = True
            self.accept()
            return
        self._refresh()
        self._count_space()

    def _remove(self) -> None:
        if self.gid in self.ctx.busy:           # the button is off then; a keyboard shortcut or a late click
            return
        if not confirm(self, f"Remove “{self.rec.title}”?",
                       "The game and its save backups leave your library. Nothing on your PSP is changed. "
                       "You can add the game again later from the original file.", "Remove", destructive=True):
            return
        try:
            self.lib.remove(self.gid)
        except (PSPURPError, OSError) as e:     # a file in use or a read-only folder
            show_error(self, _error_text(e))
            return
        self.removed = True
        self.ctx.library_changed.emit()
        self.accept()
