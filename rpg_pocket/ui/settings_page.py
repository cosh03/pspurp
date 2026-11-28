"""Settings: PSP layout, library location, RTP folder, update checks, PSP controls editor."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QRadioButton, QScrollArea, QVBoxLayout, QWidget)
from PySide6.QtCore import QUrl

from rpg_pocket.core.version import APP_VERSION
from rpg_pocket.core import EngineConfig, Layout, RPGPocketError, fill_rtp_for, human_size
from rpg_pocket.core import rtp as rtpmod
from rpg_pocket.core.engine_config import ACTIONS, PROTECTED, PSP_BUTTONS

from .context import AppContext
from .discover_page import ItchAccountBar
from .jobs import Job
from .widgets import (Card, ProgressPanel, button, confirm, muted_label, primary_button, section_label, show_error,
                      show_info, subtitle_label, title_label)

RTP_URL = "https://www.rpgmakerweb.com/run-time-package"
REPO_URL = "https://github.com/cosh03/rpg-pocket"
ENGINE_SRC_URL = "https://github.com/cosh03/Player/tree/psp-rpgpocket"


def engine_mb() -> str:
    try:
        from rpg_pocket.core.paths import engine_eboot
        return human_size(engine_eboot().stat().st_size)
    except OSError:
        return "9 MB"


class SettingsPage(QWidget):
    check_updates_requested = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        s = ctx.settings
        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 24, 28, 20)
        outer.setSpacing(14)
        outer.addWidget(title_label("Settings"))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 8, 0)
        lay.setSpacing(16)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        # --- layout ---
        card = Card()
        card.body.addWidget(section_label("How games appear on the PSP"))
        card.body.addWidget(muted_label("This is the default for a new memory stick. A memory stick that already has games keeps "
                                        "the way they are set up on it; you can switch it on the Memory Stick page."))
        self.per_game = QRadioButton("One icon per game (recommended)")
        self.launcher = QRadioButton("One “RPG Pocket” icon that opens a game list")
        grp = QButtonGroup(self)
        grp.addButton(self.per_game)
        grp.addButton(self.launcher)
        (self.per_game if s.layout == Layout.PER_GAME else self.launcher).setChecked(True)
        card.body.addWidget(self.per_game)
        card.body.addWidget(muted_label("Every game shows up in the PSP menu with its own picture and title. Each one carries "
                                        f"its own copy of the game engine (about {engine_mb()} per game)."))
        card.body.addWidget(self.launcher)
        card.body.addWidget(muted_label("A single entry on the PSP; you pick the game from a simple list inside. Saves a little "
                                        "space and keeps the menu short when you have many games."))
        self.per_game.toggled.connect(self._layout_changed)
        lay.addWidget(card)

        # --- library location ---
        card = Card()
        card.body.addWidget(section_label("Where the library is stored"))
        row = QHBoxLayout()
        self.lib_path = QLabel(str(ctx.library.root))
        self.lib_path.setWordWrap(True)
        self.lib_path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.lib_path, 1)
        mv = button("Move…", "folder")
        mv.clicked.connect(self._move_library)
        row.addWidget(mv)
        card.body.addLayout(row)
        self.lib_size = muted_label("")
        card.body.addWidget(self.lib_size)
        self.move_progress = ProgressPanel(cancellable=True)
        self.move_progress.setVisible(False)
        card.body.addWidget(self.move_progress)
        lay.addWidget(card)

        # --- RTP ---
        card = Card()
        card.body.addWidget(section_label("RTP folder"))
        card.body.addWidget(muted_label("Many RPG Maker 2000/2003 games rely on the “RTP”: a free pack of shared pictures and "
                                        "music the game doesn't include. Install it once on this computer and point RPG Pocket "
                                        "to its folder; each game then gets only the files it needs."))
        link = QLabel(f'<a href="{RTP_URL}">Download the free official RTP (RPG Maker 2000 and 2003)</a>')
        link.setOpenExternalLinks(True)
        card.body.addWidget(link)
        row = QHBoxLayout()
        self.rtp_path = QLabel()
        self.rtp_path.setWordWrap(True)
        row.addWidget(self.rtp_path, 1)
        pick = button("Choose folder…", "folder")
        pick.clicked.connect(self._pick_rtp)
        row.addWidget(pick)
        card.body.addLayout(row)
        self.rtp_fill_btn = primary_button("Add RTP files to games that need them")
        self.rtp_fill_btn.clicked.connect(self._fill_rtp_all)
        card.body.addWidget(self.rtp_fill_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.rtp_progress = ProgressPanel(cancellable=True)
        self.rtp_progress.setVisible(False)
        card.body.addWidget(self.rtp_progress)
        lay.addWidget(card)

        # --- updates ---
        card = Card()
        card.body.addWidget(section_label("Updates"))
        self.updates_cb = QCheckBox("Check for updates when RPG Pocket starts")
        self.updates_cb.setChecked(s.check_updates)
        self.updates_cb.toggled.connect(self._updates_toggled)
        card.body.addWidget(self.updates_cb)
        card.body.addWidget(muted_label("Nothing is ever installed on its own. When a new version of the app or of the PSP "
                                        "engine is available, you'll see what's new and decide."))
        chk = button("Check now")
        chk.clicked.connect(self.check_updates_requested)
        card.body.addWidget(chk, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(card)

        # --- itch.io ---
        card = Card()
        card.body.addWidget(section_label("itch.io account"))
        card.body.addWidget(muted_label("Sign in to see the games you own on itch.io and download free or owned games "
                                        "straight into your library from the Discover page. RPG Pocket only asks to see "
                                        "your profile and your games; it never posts anything. Browsing works without "
                                        "signing in."))
        self.itch_account = ItchAccountBar(ctx, compact=False)
        card.body.addWidget(self.itch_account)
        card.body.addWidget(muted_label("Your sign-in is kept only on this computer. “Sign out” removes it here and "
                                        "tells itch.io to forget it."))
        lay.addWidget(card)

        # --- controls ---
        card = Card()
        card.body.addWidget(section_label("PSP buttons"))
        card.body.addWidget(muted_label("Which PSP button does what, for every game. Saved on the memory stick, so connect it first."))
        self.controls = ControlsEditor(ctx)
        card.body.addWidget(self.controls)
        lay.addWidget(card)

        # --- about ---
        card = Card()
        card.body.addWidget(section_label("About"))
        about = QLabel(
            f"RPG Pocket {APP_VERSION} — free software under the GNU GPL version 3.<br>"
            f'<a href="{REPO_URL}">Website and source code</a><br><br>'
            "The PSP engine is EasyRPG Player (GPLv3) by the EasyRPG team, using the PSP port by xeonliu. "
            f'<a href="{ENGINE_SRC_URL}">Source code of the engine used here</a>.<br>'
            "Bundled helpers: FFmpeg (GPL) and 7-Zip (LGPL).")
        about.setWordWrap(True)
        about.setOpenExternalLinks(True)
        card.body.addWidget(about)
        lay.addWidget(card)
        lay.addStretch(1)

        ctx.library_changed.connect(self._refresh)
        ctx.settings_changed.connect(self._refresh)
        self._refresh()

    # --- refresh ------------------------------------------------------------
    def _refresh(self) -> None:
        s = self.ctx.settings
        self.lib_path.setText(str(self.ctx.library.root))
        games = self.ctx.library.games()
        self.lib_size.setText(f"{len(games)} game(s), {human_size(sum(g.size_bytes for g in games))}")
        self.rtp_path.setText(s.rtp_dir or "No RTP folder chosen yet.")
        needing = [g for g in games if g.needs_rtp]
        self.rtp_fill_btn.setVisible(bool(s.rtp_dir) and bool(needing))
        self.rtp_fill_btn.setText(f"Add RTP files to {len(needing)} game(s) that need them")

    # --- layout -------------------------------------------------------------
    def _layout_changed(self, *_: object) -> None:
        new = Layout.PER_GAME if self.per_game.isChecked() else Layout.LAUNCHER
        if new != self.ctx.settings.layout:
            self.ctx.settings.layout = new
            self.ctx.save_settings()

    # --- library --------------------------------------------------------------
    def _move_library(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose an empty folder for the library")
        if not d:
            return
        if not confirm(self, "Move the library?", f"All games and save backups will be moved to\n{d}\n\nThis can take a while for a big library.", "Move"):
            return
        self.move_progress.setVisible(True)
        self.move_progress.reset()
        self.move_job = Job(self.ctx.library.move_to, Path(d))
        self.move_job.progress.connect(self.move_progress.update_progress)
        self.move_progress.cancel_requested.connect(self.move_job.cancel)
        self.move_job.finished_ok.connect(self._moved)
        self.move_job.failed.connect(lambda m, dd: (self.move_progress.setVisible(False), show_error(self, m, dd)))
        self.move_job.cancelled.connect(lambda: self.move_progress.setVisible(False))
        self.move_job.start()

    def _moved(self, lib) -> None:
        self.move_progress.setVisible(False)
        self.ctx.replace_library(lib)
        show_info(self, "Library moved", f"Your library now lives in {lib.root}.")

    # --- RTP ------------------------------------------------------------------
    def _pick_rtp(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose the RTP folder (the one with CharSet, ChipSet, Music…)")
        if not d:
            return
        if not rtpmod.looks_like_rtp(Path(d)):
            if not confirm(self, "This doesn't look like an RTP folder",
                           "An RTP folder contains sub-folders such as CharSet, ChipSet, Music, Sound, System and Title. "
                           "Use it anyway?", "Use it anyway"):
                return
        self.ctx.settings.rtp_dir = d
        self.ctx.save_settings()
        self._refresh()
        if any(g.needs_rtp for g in self.ctx.library.games()):
            if confirm(self, "Add RTP files now?", "Some games in your library are waiting for RTP files. Add them now?", "Add them"):
                self._fill_rtp_all()

    def _fill_rtp_all(self) -> None:
        rtp = self.ctx.settings.rtp_path
        ids = [g.id for g in self.ctx.library.games() if g.needs_rtp]
        if not rtp or not ids:
            return
        self.rtp_fill_btn.setEnabled(False)
        self.rtp_progress.setVisible(True)
        self.rtp_progress.reset()
        lib = self.ctx.library

        def run(progress=None, cancel=None):
            for i, gid in enumerate(ids):
                title = lib.get(gid).title
                def sub(f, m, i=i, title=title):
                    if progress:
                        progress((i + max(f, 0)) / len(ids), f"Adding RTP files to “{title}”…")
                fill_rtp_for(lib, gid, rtp, sub, cancel)
            return len(ids)

        for gid in ids:
            self.ctx.set_busy(gid, True)
        self.rtp_job = Job(run)
        self.rtp_job.progress.connect(self.rtp_progress.update_progress)
        self.rtp_progress.cancel_requested.connect(self.rtp_job.cancel)

        def finish(*_: object) -> None:
            for gid in ids:
                self.ctx.set_busy(gid, False)
            self.rtp_progress.setVisible(False)
            self.rtp_fill_btn.setEnabled(True)
            self.ctx.library_changed.emit()

        self.rtp_job.finished_ok.connect(finish)
        self.rtp_job.failed.connect(lambda m, d: (finish(), show_error(self, m, d)))
        self.rtp_job.cancelled.connect(finish)
        self.rtp_job.start()

    # --- updates ----------------------------------------------------------------
    def _updates_toggled(self, on: bool) -> None:
        self.ctx.settings.check_updates = on
        self.ctx.save_settings()


class ControlsEditor(QWidget):
    """Action → PSP button, saved to PSP/GAME/EasyRPG/config.ini on the connected card."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.config: EngineConfig | None = None
        self.combos: dict[str, QComboBox] = {}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.note = muted_label("")
        lay.addWidget(self.note)
        self.form_host = QWidget()
        form = QFormLayout(self.form_host)
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(6)
        for action, label in ACTIONS.items():
            cb = QComboBox()
            if action not in PROTECTED:
                cb.addItem("Not used", "")
            for name in PSP_BUTTONS.values():
                cb.addItem(name, name)
            cb.currentIndexChanged.connect(self._changed)
            self.combos[action] = cb
            form.addRow(label, cb)
        lay.addWidget(self.form_host)
        row = QHBoxLayout()
        self.save_btn = primary_button("Save to memory stick")
        self.save_btn.clicked.connect(self._save)
        self.reset_btn = button("Reset to defaults")
        self.reset_btn.clicked.connect(self._reset)
        row.addWidget(self.save_btn)
        row.addWidget(self.reset_btn)
        row.addStretch(1)
        lay.addLayout(row)
        ctx.card_changed.connect(lambda *_: self.reload())
        ctx.card_contents_changed.connect(self.reload)
        self.reload()

    def reload(self) -> None:
        card = self.ctx.card
        if card is None:
            self.config = None
            self.note.setText("Connect a memory stick to see and change the buttons.")
            self.form_host.setEnabled(False)
            self.save_btn.setEnabled(False)
            self.reset_btn.setEnabled(False)
            return
        self.config = EngineConfig.load(card.root)
        self.note.setText(f"Buttons stored on “{card.label}”.")
        self.form_host.setEnabled(True)
        self.reset_btn.setEnabled(True)
        self._fill()
        self.save_btn.setEnabled(False)

    def _fill(self) -> None:
        if self.config is None:
            return
        for action, cb in self.combos.items():
            cb.blockSignals(True)
            buttons = self.config.button_bindings().get(action, [])
            idx = cb.findData(buttons[0] if buttons else "")
            cb.setCurrentIndex(max(idx, 0))
            cb.blockSignals(False)

    def _changed(self, *_: object) -> None:
        if self.config is None:
            return
        self.save_btn.setEnabled(True)

    def _reset(self) -> None:
        if self.config is None:
            return
        self.config.reset_defaults()
        self._fill()
        self.save_btn.setEnabled(True)

    def _save(self) -> None:
        if self.config is None or self.ctx.card is None:
            return
        try:
            for action, cb in self.combos.items():
                val = cb.currentData()
                self.config.set_buttons(action, [val] if val else [])
            self.config.save(self.ctx.card.root)
        except ValueError as e:
            show_error(self, str(e))
            return
        except (OSError, RPGPocketError) as e:
            show_error(self, "The buttons couldn't be saved to the memory stick. Is it still connected?", str(e))
            return
        self.save_btn.setEnabled(False)
        show_info(self, "Saved", "The PSP buttons were saved. They apply to every game on this memory stick.")
