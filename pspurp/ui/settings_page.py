"""Settings: PSP layout, library location, RTP folder, update checks, PSP controls editor."""
from __future__ import annotations

from pathlib import Path

import shiboken6
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QRadioButton, QScrollArea, QVBoxLayout, QWidget)
from PySide6.QtCore import QUrl

from pspurp.core.version import APP_FULL_NAME, APP_VERSION, GITHUB_URL
from pspurp.core import EngineConfig, Layout, PSPURPError, fix_all_rtp, human_size, plural, rtp_install, systems, translate
from pspurp.core.translate.providers import DEFAULT_MODEL, ProviderConfig
from pspurp.core import rtp as rtpmod
from pspurp.core.engine_config import ACTIONS, PROTECTED, PSP_BUTTONS

from . import brand as brandmark, theme
from .context import AppContext
from .discover_page import ItchAccountBar
from .jobs import Job, alive, guarded
from .translate_dialog import claude_version, test_provider
from .widgets import (Card, ProgressPanel, WrapLabel, button, confirm, hline, muted_label, name_list, primary_button,
                      section_label, show_error, show_info, subtitle_label, title_label, warn_label)

RTP_URL = "https://www.rpgmakerweb.com/run-time-package"
REPO_URL = GITHUB_URL
THIRD_PARTY_URL = f"{GITHUB_URL}/blob/main/THIRD_PARTY.md"
ENGINE_SRC_URL = "https://github.com/cosh03/pspurp-easyrpg/tree/psp-pspurp"


def engine_mb() -> str:
    try:
        from pspurp.core.paths import engine_eboot
        return human_size(engine_eboot().stat().st_size)
    except OSError:
        return "9 MB"


SYSTEM_HOW = {
    "rpgmaker": "through our EasyRPG player.",
    "retro": "through RetroArch 1.21.0, installed on the memory stick when you sync the first ROM.",
    "pico8": "with our FAKE-08 player.",
    "tic80": "with our TIC-80 player (Lua carts).",
    "bitsy": "with our Bitsy player.",
    "love": "experimental — may need fixes.",
    "ags": "with our Adventure Game Studio player (AGS 2.5 – 3.6 games).",
    "renpy": "experimental — converted for PSPURP's own Ren'Py player (classic visual novels; games that can't work are refused).",
}


def system_lines() -> list[str]:
    """One plain sentence per system (the four retro systems share one), labels from the systems layer."""
    out: list[str] = []
    retro = [systems.get(i).long_label for i in systems.RETRO_IDS]
    for sid, sys_ in systems.SYSTEMS.items():
        if sid == "renpy" and not systems.renpy.enabled():
            continue
        if sid in systems.RETRO_IDS:
            if sid == systems.RETRO_IDS[0]:
                out.append(", ".join(retro[:-1]) + " and " + retro[-1] + " ROMs: " + SYSTEM_HOW["retro"])
            continue
        how = SYSTEM_HOW.get(sid, "")
        name = sys_.long_label or sys_.label
        out.append(f"{name} games: {how}" if how else f"{name} games.")
    return out


class PackRow(QWidget):
    """One official RTP pack: name, state (installed · size · files / not downloaded · size), actions."""

    def __init__(self, key: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.pack = rtp_install.PACKS[key]
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(10)
        col = QVBoxLayout()
        col.setSpacing(1)
        name = QLabel(self.pack.label)
        name.setStyleSheet("font-weight: 600;")
        col.addWidget(name)
        self.state = muted_label("")
        col.addWidget(self.state)
        lay.addLayout(col, 1)
        self.download = button("Download", "download")
        self.redownload = button("Re-download", kind="Flat")
        self.remove = button("Remove", kind="Flat")
        for b in (self.download, self.redownload, self.remove):
            lay.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)

    def refresh(self, installed: rtp_install.InstalledPack | None, downloading: bool) -> None:
        if installed is not None:
            self.state.setText(f"Installed · {human_size(installed.size_bytes)} · {installed.file_count} files")
        else:
            self.state.setText(f"Not downloaded · {self.pack.download_label} download")
        self.download.setVisible(installed is None)
        self.redownload.setVisible(installed is not None)
        self.remove.setVisible(installed is not None)
        for b in (self.download, self.redownload, self.remove):
            b.setEnabled(not downloading)


class SettingsPage(QWidget):
    check_updates_requested = Signal()
    welcome_requested = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        s = ctx.settings
        outer = QVBoxLayout(self)
        outer.setContentsMargins(*theme.PAGE_MARGINS)
        outer.setSpacing(theme.PAGE_GAP)
        outer.addWidget(title_label("Settings"))
        scroll = self.scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.sections: dict[str, QWidget] = {}   # scroll_to keys → their card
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
                                        "the way they are set up on it; you can switch it on the PSP page."))
        self.per_game = QRadioButton("One icon per game")
        self.pspurp = QRadioButton("One “PSPURP” icon with game covers (recommended)")
        grp = QButtonGroup(self)
        grp.addButton(self.per_game)
        grp.addButton(self.pspurp)
        {Layout.PER_GAME: self.per_game, Layout.PSPURP: self.pspurp}.get(
            s.layout, self.pspurp).setChecked(True)
        card.body.addWidget(self.pspurp)
        card.body.addWidget(muted_label("One “PSPURP” entry that opens a home screen of game covers for every system, "
                                        "and comes back to it when a game quits."))
        card.body.addWidget(self.per_game)
        card.body.addWidget(muted_label("Every game shows up in the PSP menu with its own picture and title. Each one carries "
                                        f"its own copy of the player (about {engine_mb()} per game)."))
        for rb in (self.per_game, self.pspurp):
            rb.toggled.connect(lambda on: on and self._layout_changed())
        lay.addWidget(card)

        # --- game systems ---
        card = Card()
        card.body.addWidget(section_label("Game systems"))
        card.body.addWidget(muted_label("What PSPURP can put on the PSP, and what runs each kind of game there."))
        for line in system_lines():
            card.body.addWidget(muted_label(line))
        lay.addWidget(card)

        # --- library location ---
        card = Card()
        card.body.addWidget(section_label("Where the library is stored"))
        row = QHBoxLayout()
        self.lib_path = QLabel(str(ctx.library.root))
        self.lib_path.setWordWrap(True)
        self.lib_path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.lib_path, 1)
        self.move_btn = mv = button("Move…", "folder")
        mv.clicked.connect(self._move_library)
        row.addWidget(mv)
        self.move_job = None
        self._move_timer = QTimer(self)                  # downloads / syncs / backups start and end on their own
        self._move_timer.setInterval(1000)
        self._move_timer.timeout.connect(self._update_move_btn)
        self._move_timer.start()
        card.body.addLayout(row)
        self.lib_size = muted_label("")
        card.body.addWidget(self.lib_size)
        self.move_progress = ProgressPanel(cancellable=True)
        self.move_progress.cancel_requested.connect(self._cancel_move)    # once: a connection per move piled up
        self.move_progress.setVisible(False)
        card.body.addWidget(self.move_progress)
        lay.addWidget(card)

        # --- Storage (free up space on PC) and Backups ---
        from .storage_ui import BackupsCard, StorageCard
        self.storage_card = StorageCard(ctx)
        lay.addWidget(self.storage_card)
        self.backups_card = BackupsCard(ctx)
        lay.addWidget(self.backups_card)

        # --- RTP ---
        card = Card()
        card.body.addWidget(section_label("RPG Maker standard files (RTP)"))
        card.body.addWidget(muted_label("Many RPG Maker 2000/2003 games rely on the “RTP”: a free pack of shared pictures and "
                                        "music the game doesn't include. PSPURP can download the official packs from "
                                        "rpgmakerweb.com (the installers are only unpacked, never run) and adds to each game "
                                        "just the files it asks for."))
        self.auto_rtp_cb = QCheckBox("Download missing RPG Maker files automatically")
        self.auto_rtp_cb.setChecked(s.auto_rtp)
        self.auto_rtp_cb.toggled.connect(self._auto_rtp_toggled)
        card.body.addWidget(self.auto_rtp_cb)
        self.pack_rows: dict[str, PackRow] = {}
        for key in rtp_install.PACKS:
            row = PackRow(key)
            row.download.clicked.connect(lambda _c=False, k=key: self._download_pack(k, force=False))
            row.redownload.clicked.connect(lambda _c=False, k=key: self._download_pack(k, force=True))
            row.remove.clicked.connect(lambda _c=False, k=key: self._remove_pack(k))
            card.body.addWidget(row)
            self.pack_rows[key] = row
        self.rtp_dl_progress = ProgressPanel(cancellable=True)
        self.rtp_dl_progress.setVisible(False)
        self.rtp_dl_progress.cancel_requested.connect(ctx.cancel_rtp_download)
        card.body.addWidget(self.rtp_dl_progress)
        self.rtp_error = warn_label("")
        self.rtp_error.setVisible(False)
        card.body.addWidget(self.rtp_error)
        link = QLabel(f'<a href="{RTP_URL}">The packs come from the maker\'s Run Time Package page</a>')
        link.setOpenExternalLinks(True)
        card.body.addWidget(link)
        card.body.addWidget(hline())
        card.body.addWidget(muted_label("Already have the RTP installed, or a translated one? Point PSPURP to its folder; "
                                        "it is used when no downloaded pack fits a game."))
        row = QHBoxLayout()
        self.rtp_path = WrapLabel("")
        row.addWidget(self.rtp_path, 1)
        pick = button("Choose folder…", "folder")
        pick.clicked.connect(self._pick_rtp)
        row.addWidget(pick)
        self.rtp_clear = button("Forget", kind="Flat")
        self.rtp_clear.clicked.connect(self._clear_rtp_dir)
        row.addWidget(self.rtp_clear)
        card.body.addLayout(row)
        card.body.addWidget(hline())
        frow = QHBoxLayout()
        self.rtp_fill_btn = primary_button("Fix all games")
        self.rtp_fill_btn.clicked.connect(self._fill_rtp_all)
        frow.addWidget(self.rtp_fill_btn)
        self.rtp_fill_note = muted_label("")
        frow.addWidget(self.rtp_fill_note, 1)
        card.body.addLayout(frow)
        self.rtp_progress = ProgressPanel(cancellable=True)
        self.rtp_progress.cancel_requested.connect(self._cancel_rtp_fill)
        self.rtp_progress.setVisible(False)
        card.body.addWidget(self.rtp_progress)
        lay.addWidget(card)

        # --- PSPURP menu on HOME (CFW game plugin, core/menu_plugin.py) ---
        card = Card()
        card.body.addWidget(section_label("PSP"))
        self.home_menu_cb = QCheckBox("PSPURP menu on HOME")
        self.home_menu_cb.setChecked(s.home_menu)
        self.home_menu_cb.toggled.connect(self._home_menu_toggled)
        card.body.addWidget(self.home_menu_cb)
        card.body.addWidget(muted_label("In games, HOME opens the PSPURP menu (brightness, battery, back to PSPURP). "
                                        "Hold HOME for the system menu. Needs PRO or ARK custom firmware."))
        self.clock_cb = QCheckBox("Keep the PSP's clock correct")
        self.clock_cb.setChecked(getattr(s, "psp_clock_sync", True))
        self.clock_cb.toggled.connect(self._clock_toggled)
        card.body.addWidget(self.clock_cb)
        card.body.addWidget(muted_label("When the PSP connects over the link and its clock is more than two minutes "
                                        "off, it gets this PC's time (only on the PSPURP home screen, never in a game)."))
        lay.addWidget(card)

        # --- theme ---
        card = Card()
        card.body.addWidget(section_label("Theme"))
        row = QHBoxLayout()
        row.addWidget(QLabel("Look:"))
        self.theme_combo = QComboBox()
        for key, text in (("dark", "Dark (default)"), ("light", "Light"), ("system", "Follow system")):
            self.theme_combo.addItem(text, key)
        self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(s.extra.get("theme", "dark"))))
        self.theme_combo.currentIndexChanged.connect(self._theme_changed)
        row.addWidget(self.theme_combo)
        row.addStretch(1)
        card.body.addLayout(row)
        card.body.addWidget(muted_label("The PSPURP pixel look. Dark matches the PSP menu; Follow system uses your "
                                        "desktop's light or dark setting. Changes right away."))
        self.show_logo_cb = QCheckBox("Show the phoenix logo")
        self.show_logo_cb.setChecked(s.show_logo)
        self.show_logo_cb.toggled.connect(self._show_logo_toggled)
        card.body.addWidget(self.show_logo_cb)
        card.body.addWidget(muted_label("The phoenix next to “PSPURP” at the top of the sidebar. The PSP launcher has "
                                        "its own switch in its Settings."))
        lay.addWidget(card)

        # --- Ren'Py (experimental engine, on by default) ---
        card = Card()
        card.body.addWidget(section_label("Ren'Py visual novels (experimental)"))
        self.experimental_cb = QCheckBox("Show and import Ren'Py visual novels")
        self.experimental_cb.setChecked(s.renpy_games)
        self.experimental_cb.toggled.connect(self._experimental_toggled)
        card.body.addWidget(self.experimental_cb)
        card.body.addWidget(muted_label("PSPURP checks each Ren'Py game, converts the story (dialogue, pictures, music, "
                                        "choices) for its own PSP player and refuses games that can't work. Discover "
                                        "gets a Ren'Py list. Switch it off to hide Ren'Py games."))
        self.share_compat_cb = QCheckBox("Share compatibility results")
        self.share_compat_cb.setChecked(getattr(s, "share_compat", True))
        self.share_compat_cb.toggled.connect(self._share_compat_toggled)
        card.body.addWidget(self.share_compat_cb)
        card.body.addWidget(muted_label("When PSPURP checks a game, it sends the result (the itch.io game and file, "
                                        "the verdict and its reasons; nothing about you) so Discover can show "
                                        "“Won't run on PSP” before anyone downloads it."))
        lay.addWidget(card)

        # --- updates ---
        card = Card()
        card.body.addWidget(section_label("Updates"))
        self.updates_cb = QCheckBox("Check for updates when PSPURP starts")
        self.updates_cb.setChecked(s.check_updates)
        self.updates_cb.toggled.connect(self._updates_toggled)
        card.body.addWidget(self.updates_cb)
        card.body.addWidget(muted_label("Nothing is ever installed on its own. When a new version of the app or of the PSP "
                                        "player is available, you'll see what's new and decide."))
        self.check_now_btn = chk = button("Check now")
        chk.clicked.connect(self.check_updates_requested)
        card.body.addWidget(chk, 0, Qt.AlignmentFlag.AlignLeft)
        self.game_updates_cb = QCheckBox("Look for new versions of my itch.io games once a day")
        self.game_updates_cb.setChecked(s.game_updates)
        self.game_updates_cb.toggled.connect(self._game_updates_toggled)
        card.body.addWidget(self.game_updates_cb)
        card.body.addWidget(muted_label("Quiet: games with a newer version on itch.io get an “Update available” mark in "
                                        "the library. Updating keeps your saves, controls, notes and cover. Needs the "
                                        "itch.io sign-in; Library › More › “Check for game updates” checks now."))
        lay.addWidget(card)

        # --- itch.io ---
        card = Card()
        card.body.addWidget(section_label("itch.io account"))
        card.body.addWidget(muted_label("Sign in to see the games you own on itch.io and download free or owned games "
                                        "straight into your library from the Discover page. PSPURP only asks to see "
                                        "your profile and your games; it never posts anything. Browsing works without "
                                        "signing in."))
        self.itch_account = ItchAccountBar(ctx, compact=False)
        card.body.addWidget(self.itch_account)
        card.body.addWidget(muted_label("Your sign-in is kept only on this computer. “Sign out” removes it here and "
                                        "tells itch.io to forget it."))
        lay.addWidget(card)

        # --- translation ---
        card = Card()
        card.body.addWidget(section_label("Translation"))
        card.body.addWidget(muted_label("Games can be translated into another language with Claude (from a game's page in "
                                        "the library). Choose how PSPURP should reach Claude."))
        self.translation = TranslationSettings(ctx)
        card.body.addWidget(self.translation)
        lay.addWidget(card)
        self.sections["translation"] = card

        # --- controls presets (per-game controls, stage 2) ---
        card = Card()
        card.body.addWidget(section_label("Controls presets"))
        card.body.addWidget(muted_label("Button layouts for every player (LÖVE, PICO-8, TIC-80, AGS, EasyRPG, Bitsy, "
                                        "RetroArch). Built-in presets are read-only: duplicate one to make your own. "
                                        "A game's own controls are under “Controls…” in its details. Everything goes "
                                        "to the memory stick at the next sync."))
        from .controls_editor import PresetsPanel
        self.controls_presets = PresetsPanel(ctx)
        card.body.addWidget(self.controls_presets)
        card.body.addWidget(section_label("My shared presets"))
        from .public_presets import MySharedPresets
        self.shared_presets = MySharedPresets(ctx)
        card.body.addWidget(self.shared_presets)
        lay.addWidget(card)

        # --- controls ---
        card = Card()
        card.body.addWidget(section_label("RPG Maker buttons"))
        card.body.addWidget(muted_label("Which PSP button does what in RPG Maker (EasyRPG) games. Saved on the memory "
                                        "stick, so connect it first. The other players use the Controls presets above."))
        self.controls = ControlsEditor(ctx)
        card.body.addWidget(self.controls)
        lay.addWidget(card)

        # --- help ---
        card = Card()
        card.body.addWidget(section_label("Welcome guide"))
        card.body.addWidget(muted_label("The short guide from the first start: what PSPURP does, how games appear on the "
                                        "PSP, the standard files, finding games, translation and connecting the PSP."))
        guide = button("Show the welcome guide again", "info")
        guide.clicked.connect(self.welcome_requested)
        card.body.addWidget(guide, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(card)

        # --- about ---
        card = Card()
        card.body.addWidget(section_label("About"))
        mark = QLabel()
        mark.setPixmap(brandmark.lockup())
        card.body.addWidget(mark, 0, Qt.AlignmentFlag.AlignLeft)
        about = QLabel(
            f"PSPURP ({APP_FULL_NAME}) {APP_VERSION} — free software under the GNU GPL version 3.<br>"
            f'<a href="{REPO_URL}">Website and source code</a><br><br>'
            "The RPG Maker player is EasyRPG Player (GPLv3) by the EasyRPG team, using the PSP port by xeonliu. "
            f'<a href="{ENGINE_SRC_URL}">Source code of the player used here</a>.<br>'
            "The other PSP players (FAKE-08, TIC-80, Adventure Game Studio, LÖVE, Bitsy, PSPURP's Ren'Py player and RetroArch) keep "
            f'their own licences: <a href="{THIRD_PARTY_URL}">every bundled part with its licence and source</a>.<br>'
            "Bundled helpers: FFmpeg (GPL) and 7-Zip (LGPL).")
        about.setWordWrap(True)
        about.setOpenExternalLinks(True)
        card.body.addWidget(about)
        lay.addWidget(card)
        lay.addStretch(1)

        ctx.library_changed.connect(self._refresh)
        ctx.settings_changed.connect(self._refresh)
        ctx.rtp_changed.connect(self._refresh)
        ctx.rtp_progress.connect(self.rtp_dl_progress.update_progress)
        self._refresh()

    def scroll_to(self, section: str) -> None:
        """Bring one card (a ``sections`` key) to the top of the page; unknown keys leave the scroll alone. Again
        once the event loop has laid the page out (it may have only just been shown)."""
        card = self.sections.get(section)
        if card is None:
            return
        def go() -> None:
            if shiboken6.isValid(card) and shiboken6.isValid(self.scroll):
                self.scroll.widget().layout().activate()
                self.scroll.verticalScrollBar().setValue(card.y())
        go()
        QTimer.singleShot(0, go)

    # --- refresh ------------------------------------------------------------
    def _refresh(self) -> None:
        s = self.ctx.settings
        self.lib_path.setText(str(self.ctx.library.root))
        games = self.ctx.library.games()
        self.lib_size.setText(f"{plural(len(games), 'game')}, {human_size(sum(g.size_bytes for g in games))}")
        self.auto_rtp_cb.blockSignals(True)
        self.auto_rtp_cb.setChecked(s.auto_rtp)
        self.auto_rtp_cb.blockSignals(False)
        self.home_menu_cb.blockSignals(True)
        self.home_menu_cb.setChecked(s.home_menu)
        self.home_menu_cb.blockSignals(False)
        self.clock_cb.blockSignals(True)
        self.clock_cb.setChecked(getattr(s, "psp_clock_sync", True))
        self.clock_cb.blockSignals(False)
        self.show_logo_cb.blockSignals(True)
        self.show_logo_cb.setChecked(s.show_logo)
        self.show_logo_cb.blockSignals(False)
        self.experimental_cb.blockSignals(True)
        self.experimental_cb.setChecked(s.renpy_games)
        self.experimental_cb.blockSignals(False)
        self.share_compat_cb.blockSignals(True)
        self.share_compat_cb.setChecked(getattr(s, "share_compat", True))
        self.share_compat_cb.blockSignals(False)
        # the welcome guide (and other windows) change settings too: show what is saved, not what was on screen
        for w, on in ((self.per_game, s.layout == Layout.PER_GAME), (self.pspurp, s.layout != Layout.PER_GAME),
                      (self.updates_cb, s.check_updates), (self.game_updates_cb, s.game_updates)):
            w.blockSignals(True)
            w.setChecked(on)
            w.blockSignals(False)
        self.theme_combo.blockSignals(True)
        self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(s.extra.get("theme", "dark"))))
        self.theme_combo.blockSignals(False)
        downloading = self.ctx.rtp_job is not None
        for key, row in self.pack_rows.items():
            row.refresh(rtp_install.installed_pack(key), downloading)
        if downloading and not self.rtp_dl_progress.isVisible():
            self.rtp_dl_progress.reset()
        self.rtp_dl_progress.setVisible(downloading)
        self.rtp_error.setText(self.ctx.rtp_error)
        self.rtp_error.setVisible(bool(self.ctx.rtp_error) and not downloading)
        self.rtp_path.setText(s.rtp_dir or "No folder of your own chosen.")
        self.rtp_clear.setVisible(bool(s.rtp_dir))
        needing = [g for g in games if g.needs_rtp]
        busy = getattr(self, "rtp_job", None) is not None
        self.rtp_fill_btn.setEnabled(not busy and bool(games))
        if needing:
            self.rtp_fill_btn.setText(f"Add missing files to {plural(len(needing), 'game')}")
            self.rtp_fill_note.setText("These games are waiting for RTP files." + (
                " Every other game is checked too." if len(needing) < len(games) else ""))
        else:
            self.rtp_fill_btn.setText("Check all games")
            self.rtp_fill_note.setText("Looks through every game for RTP files it asks for but doesn't have, and adds "
                                       "them. It also finds games with files that were never copied back from the PSP."
                                       if games else "Add a game first.")

    def set_update_check_running(self, running: bool) -> None:
        """The window's update check runs (Check now pressed): no second click, and show that it is working."""
        self.check_now_btn.setEnabled(not running)
        self.check_now_btn.setText("Checking…" if running else "Check now")

    # --- layout -------------------------------------------------------------
    def _layout_changed(self, *_: object) -> None:
        new = Layout.PER_GAME if self.per_game.isChecked() else Layout.PSPURP
        if new != self.ctx.settings.layout:
            self.ctx.settings.layout = new
            self.ctx.save_settings()

    # --- library --------------------------------------------------------------
    @staticmethod
    def _busy_text(busy: list[str]) -> str:
        what = busy[0] if len(busy) == 1 else ", ".join(busy[:-1]) + " and " + busy[-1]
        return f"The library can't be moved while {what} {'is' if len(busy) == 1 else 'are'} running. " \
               "Try again when it has finished."

    def _update_move_btn(self) -> None:
        """Move is only possible while nothing else uses the library (and no move runs); say why not."""
        busy = self.ctx.library_busy()
        self.move_btn.setEnabled(not busy)
        self.move_btn.setToolTip(self._busy_text(busy) if busy else "Move the library to another folder or drive.")

    def _move_library(self) -> None:
        busy = self.ctx.library_busy()
        if not busy:
            d = QFileDialog.getExistingDirectory(self, "Choose an empty folder for the library")
            if not d:
                return
            if not confirm(self, "Move the library?", f"All games and save backups will be moved to\n{d}\n\nThis can take a while for a big library.", "Move"):
                return
            busy = self.ctx.begin_library_move()   # something may have started while the dialogs were open
        if busy:
            self._update_move_btn()
            show_error(self, self._busy_text(busy), title="Can't move the library now")
            return
        self.move_progress.setVisible(True)
        self.move_progress.reset()
        self.move_job = Job(self.ctx.library.move_to, Path(d), work="moving the library")
        self.move_job.progress.connect(self.move_progress.update_progress)
        # the library is busy until the move ends, and a finished move is the app's library: both also when this
        # page went meanwhile (a bound slot would be disconnected with it, a lambda would stop at its widgets)
        ctx = self.ctx

        def moved_gone(lib) -> None:
            ctx.replace_library(lib)
            ctx.end_library_move()

        def failed_gone(m, dd) -> None:   # nobody else would tell: the error shows without a parent
            ctx.end_library_move()
            show_error(None, m, dd, title="Couldn't move the library")
        self.move_job.finished_ok.connect(guarded(self, self._moved, gone=moved_gone))
        self.move_job.failed.connect(guarded(self, lambda m, dd: self._move_ended(lambda: show_error(self, m, dd)),
                                             gone=failed_gone))
        self.move_job.cancelled.connect(guarded(self, self._move_ended, gone=ctx.end_library_move))
        self.move_job.start()
        self._update_move_btn()

    def _cancel_move(self) -> None:
        if self.move_job is not None:
            self.move_job.cancel()

    def _move_ended(self, then=None) -> None:
        self.move_job = None
        self.ctx.end_library_move()
        self.move_progress.setVisible(False)
        self._update_move_btn()
        if then is not None:
            then()

    def _moved(self, lib) -> None:
        self.ctx.replace_library(lib)
        self._move_ended(lambda: show_info(self, "Library moved", f"Your library now lives in {lib.root}."))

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

    def _clear_rtp_dir(self) -> None:
        self.ctx.settings.rtp_dir = ""
        self.ctx.save_settings()

    def _auto_rtp_toggled(self, on: bool) -> None:
        self.ctx.settings.auto_rtp = on
        self.ctx.save_settings()

    def _download_pack(self, key: str, force: bool) -> None:
        self.ctx.download_rtp([key], force=force)

    def _remove_pack(self, key: str) -> None:
        pack = rtp_install.PACKS[key]
        if confirm(self, "Remove these standard files?",
                   f"The {pack.label} are deleted from this computer. Games that already got their files keep them; "
                   "new games that need them will download the pack again (if that is switched on).", "Remove",
                   destructive=True):
            rtp_install.remove_pack(key)
            self.ctx.rtp_changed.emit()

    def _cancel_rtp_fill(self) -> None:
        if getattr(self, "rtp_job", None) is not None:
            self.rtp_job.cancel()

    def _fill_rtp_all(self) -> None:
        if getattr(self, "rtp_job", None) is not None:
            return
        self.rtp_fill_btn.setEnabled(False)
        self.rtp_progress.setVisible(True)
        self.rtp_progress.reset()
        ids = [g.id for g in self.ctx.library.games() if g.needs_rtp]
        for gid in ids:
            self.ctx.set_busy(gid, True)
        self.rtp_job = Job(fix_all_rtp, self.ctx.library, self.ctx.settings.rtp_path,
                           auto_download=self.ctx.settings.auto_rtp)
        self.rtp_job.progress.connect(self.rtp_progress.update_progress)

        ctx = self.ctx

        def finish(*_: object) -> None:   # the games' busy flags clear also when this page went meanwhile
            for gid in ids:
                ctx.set_busy(gid, False)
            self.rtp_job = None
            ctx.library_changed.emit()
            ctx.rtp_changed.emit()
            if alive(self.rtp_progress):
                self.rtp_progress.setVisible(False)

        def done(res) -> None:
            finish()
            parts = []
            if res.not_on_pc:
                parts.append(f"Some files of {name_list(res.not_on_pc)} were never copied from the PSP, so "
                             f"{'these games are' if len(res.not_on_pc) > 1 else 'this game is'} now marked as not "
                             "on this PC (saves and settings are kept). Connect the PSP and use “Copy back from "
                             "PSP” in the game's files, or add it again.")
            if res.fixed:
                parts.append(f"RTP files were added to: {name_list(res.fixed)}.")
            if res.failed:
                parts.append("Couldn't fix: " + name_list((f"{t} ({m})" for t, m in res.failed.items()), sep="; "))
            if not parts:
                parts.append("Every game already has the RTP files it asks for.")
            show_info(self, "Checked all games", "\n\n".join(parts))

        self.rtp_job.finished_ok.connect(guarded(self, done, gone=finish))
        self.rtp_job.failed.connect(guarded(self, lambda m, d: (finish(), show_error(self, m, d)), gone=finish))
        self.rtp_job.cancelled.connect(finish)
        self.rtp_job.start()

    def _clock_toggled(self, on: bool) -> None:
        self.ctx.settings.psp_clock_sync = on
        self.ctx.save_settings()

    def _home_menu_toggled(self, on: bool) -> None:
        self.ctx.settings.home_menu = on      # applied to the card at the next sync
        self.ctx.save_settings()

    # --- updates ----------------------------------------------------------------
    def _theme_changed(self, *_: object) -> None:
        from PySide6.QtWidgets import QApplication
        m = self.theme_combo.currentData()
        self.ctx.settings.extra["theme"] = m
        self.ctx.settings.save()
        theme.set_mode(m, QApplication.instance())

    def _show_logo_toggled(self, on: bool) -> None:
        self.ctx.settings.show_logo = on      # the sidebar header follows settings_changed right away
        self.ctx.save_settings()

    def _experimental_toggled(self, on: bool) -> None:
        self.ctx.settings.renpy_games = on
        self.ctx.settings.save()      # first: switched off, the core reads the saved setting again
        self.ctx.apply_experimental()
        self.ctx.save_settings()      # Discover shows / hides its Ren'Py list on settings_changed

    def _share_compat_toggled(self, on: bool) -> None:
        self.ctx.settings.share_compat = on
        self.ctx.save_settings()

    def _updates_toggled(self, on: bool) -> None:
        self.ctx.settings.check_updates = on
        self.ctx.save_settings()

    def _game_updates_toggled(self, on: bool) -> None:
        self.ctx.settings.game_updates = on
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
        ctx.card_changed.connect(self._card_changed)   # bound slots on ctx: no lambda keeps the page alive
        ctx.card_contents_changed.connect(self.reload)
        self.reload()

    def _card_changed(self, *_) -> None:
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
        except (OSError, PSPURPError) as e:
            show_error(self, "The buttons couldn't be saved to the memory stick. Is it still connected?", str(e))
            return
        self.save_btn.setEnabled(False)
        show_info(self, "Saved", "The RPG Maker buttons were saved. They apply to every RPG Maker game on this "
                                 "memory stick.")


class TranslationSettings(QWidget):
    """Provider choice + per-provider setup. Keys go to the core's own file and are never shown again in full."""

    KINDS = ["anthropic", "claude-code", "openai-compatible"]

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.cfg = ProviderConfig.from_settings(ctx.settings)
        self.test_job: Job | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.radios: dict[str, QRadioButton] = {}
        self.panels: dict[str, QWidget] = {}
        # "Ready: …" first: under the last option it read as that option's state, whichever one was picked
        self.status = muted_label("")
        lay.addWidget(self.status)
        grp = QButtonGroup(self)
        titles = {"anthropic": "Anthropic API key — pay as you go",
                  "claude-code": "Claude Code on this computer — uses your Claude plan",
                  "openai-compatible": "Custom AI service — any OpenAI-compatible address"}
        for kind in self.KINDS:
            rb = QRadioButton(titles[kind])
            rb.toggled.connect(lambda on, k=kind: on and self._pick(k))
            grp.addButton(rb)
            lay.addWidget(rb)
            self.radios[kind] = rb
            panel = getattr(self, "_build_" + kind.replace("-", "_"))()
            panel.setContentsMargins(24, 0, 0, 6)
            lay.addWidget(panel)
            self.panels[kind] = panel
        self.radios.get(self.cfg.kind, self.radios["claude-code"]).setChecked(True)
        self._refresh()
        ctx.settings_changed.connect(self._settings_changed)

    def _settings_changed(self) -> None:
        """Another copy of these settings (the welcome guide, the translate window) saved a different choice: show
        it, so a later change here doesn't write the old one back."""
        cfg = ProviderConfig.from_settings(self.ctx.settings)
        if cfg.__dict__ == self.cfg.__dict__:
            return
        self.cfg = cfg
        rb = self.radios.get(cfg.kind, self.radios["claude-code"])
        rb.blockSignals(True)
        rb.setChecked(True)
        rb.blockSignals(False)
        for k, panel in self.panels.items():
            panel.setVisible(k == cfg.kind)
        edits = {"openai-compatible": self.custom_model, "anthropic": self.model_edit_anthropic,
                 "claude-code": self.model_edit_claude_code}
        for kind, edit in edits.items():
            if kind == cfg.kind and not edit.hasFocus():
                edit.setText(cfg.model)
        if not self.custom_url.hasFocus():
            self.custom_url.setText(cfg.base_url)
        self._refresh()

    # --- panels ---------------------------------------------------------------
    def _build_anthropic(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        link = QLabel('<a href="https://console.anthropic.com/">Get a key at console.anthropic.com</a>')
        link.setOpenExternalLinks(True)
        v.addWidget(link)
        row = QHBoxLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.setPlaceholderText("Paste your API key")
        row.addWidget(self.key_edit, 1)
        self.key_save = button("Save key")
        self.key_save.clicked.connect(self._save_key)
        self.key_save.setEnabled(False)      # nothing to save until a key is pasted
        self.key_edit.textChanged.connect(lambda t: self.key_save.setEnabled(bool(t.strip())))
        self.key_edit.returnPressed.connect(self._save_key)
        row.addWidget(self.key_save)
        self.key_remove = button("Remove", kind="Flat")
        self.key_remove.clicked.connect(lambda: self._remove_key("anthropic"))
        row.addWidget(self.key_remove)
        v.addLayout(row)
        self.key_state = muted_label("")
        v.addWidget(self.key_state)
        v.addLayout(self._test_row("anthropic"))
        v.addWidget(self._advanced("anthropic", DEFAULT_MODEL))
        return w

    def _build_claude_code(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        self.claude_state = muted_label("")
        v.addWidget(self.claude_state)
        v.addWidget(muted_label("Translations count against your Claude plan's usage, like a long conversation would. "
                                "No API key is needed; PSPURP uses the sign-in Claude Code already has."))
        v.addLayout(self._test_row("claude-code"))
        v.addWidget(self._advanced("claude-code", "opus"))
        return w

    def _build_openai_compatible(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(12)
        self.custom_url = QLineEdit(self.cfg.base_url)
        self.custom_url.setPlaceholderText("https://example.com/v1")
        self.custom_url.editingFinished.connect(self._save_custom)
        form.addRow("Address", self.custom_url)
        self.custom_model = QLineEdit(self.cfg.model if self.cfg.kind == "openai-compatible" else "")
        self.custom_model.setPlaceholderText("Model name, as the service calls it")
        self.custom_model.editingFinished.connect(self._save_custom)
        form.addRow("Model", self.custom_model)
        row = QHBoxLayout()
        self.custom_key = QLineEdit()
        self.custom_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.custom_key.setPlaceholderText("Optional")
        row.addWidget(self.custom_key, 1)
        self.custom_key_save = button("Save key")
        self.custom_key_save.clicked.connect(self._save_custom_key)
        self.custom_key_save.setEnabled(False)
        self.custom_key.textChanged.connect(lambda t: self.custom_key_save.setEnabled(bool(t.strip())))
        self.custom_key.returnPressed.connect(self._save_custom_key)
        row.addWidget(self.custom_key_save)
        self.custom_key_remove = button("Remove", kind="Flat")
        self.custom_key_remove.clicked.connect(lambda: self._remove_key("openai-compatible"))
        row.addWidget(self.custom_key_remove)
        form.addRow("Key", row)
        v.addLayout(form)
        self.custom_key_state = muted_label("")
        v.addWidget(self.custom_key_state)
        v.addLayout(self._test_row("openai-compatible"))
        return w

    def _test_row(self, kind: str) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        b = button("Test")
        b.clicked.connect(lambda: self._test(kind))
        row.addWidget(b)
        lb = muted_label("")
        row.addWidget(lb, 1)
        setattr(self, "test_btn_" + kind.replace("-", "_"), b)
        setattr(self, "test_result_" + kind.replace("-", "_"), lb)
        return row

    def _advanced(self, kind: str, default: str) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)
        tog = button("Advanced ▸", kind="Flat")
        tog.setStyleSheet("text-align: left; padding: 2px 4px;")
        v.addWidget(tog, 0, Qt.AlignmentFlag.AlignLeft)
        inner = QWidget()
        iv = QHBoxLayout(inner)
        iv.setContentsMargins(0, 0, 0, 0)
        iv.addWidget(QLabel("Claude model"))
        edit = QLineEdit(self.cfg.model if self.cfg.kind == kind else "")
        edit.setPlaceholderText(default)
        edit.editingFinished.connect(lambda k=kind, e=edit: self._save_model(k, e.text()))
        iv.addWidget(edit, 1)
        inner.setVisible(False)
        v.addWidget(inner)
        tog.clicked.connect(lambda: (inner.setVisible(not inner.isVisible()),
                                     tog.setText("Advanced ▾" if inner.isVisible() else "Advanced ▸")))
        setattr(self, "model_edit_" + kind.replace("-", "_"), edit)
        return w

    # --- state -------------------------------------------------------------------
    def _pick(self, kind: str) -> None:
        for k, panel in self.panels.items():
            panel.setVisible(k == kind)
        if kind != self.cfg.kind:
            self.cfg.kind = kind
            self.cfg.model = ""
            if kind == "openai-compatible":
                self.cfg.model = self.custom_model.text().strip()
            else:
                self.cfg.model = getattr(self, "model_edit_" + kind.replace("-", "_")).text().strip()
            self._store()
        self._refresh()

    def _store(self) -> None:
        self.cfg.store(self.ctx.settings)
        self.ctx.save_settings()

    @staticmethod
    def _key_hint(kind: str) -> str:
        key = translate.load_api_key(kind)
        if not key:
            return ""
        return "Key saved" + (f" (ends in …{key[-4:]})" if len(key) > 8 else "") + ". It is kept only on this computer."

    def _refresh(self) -> None:
        from .translate_dialog import provider_status
        hint = self._key_hint("anthropic")
        self.key_state.setText(hint or "No key saved yet.")
        self.key_remove.setVisible(bool(hint))
        self.key_edit.setPlaceholderText("Paste a new key to replace it" if hint else "Paste your API key")
        hint = self._key_hint("openai-compatible")
        self.custom_key_state.setText(hint or "")
        self.custom_key_state.setVisible(bool(hint))
        self.custom_key_remove.setVisible(bool(hint))
        path = translate.find_claude()
        if path:
            known = getattr(self, "claude_found", None)       # (path, version) once asked: keep showing it
            v = known[1] if known and known[0] == path else ""
            self.claude_state.setText(f"Found at {path} · {v}" if v else f"Found at {path}")
            if getattr(self, "version_job", None) is None:
                self._claude_path = path
                self.version_job = Job(lambda p=path: claude_version(p), with_progress=False)
                # bound: the job outlives a closed page, a lambda would write into its deleted label
                self.version_job.finished_ok.connect(self._claude_version_done)
                self.version_job.start()
        else:
            self.claude_state.setText("Claude Code isn't installed on this computer. Install it and sign in "
                                      "(run `claude` once in a terminal), then come back.")
        ready, text = provider_status(self.cfg)
        self.status.setText(("Ready: " if ready else "Not ready yet: ") + text)

    def _claude_version_done(self, v) -> None:
        self._claude_version(self._claude_path, v)

    # --- actions ------------------------------------------------------------------
    def _save_key(self) -> None:
        key = self.key_edit.text().strip()
        if not key:
            return
        translate.save_api_key("anthropic", key)
        self.key_edit.clear()
        self._refresh()

    def _save_custom_key(self) -> None:
        key = self.custom_key.text().strip()
        if not key:
            return
        translate.save_api_key("openai-compatible", key)
        self.custom_key.clear()
        self._refresh()

    def _remove_key(self, kind: str) -> None:
        if confirm(self, "Remove the saved key?", "PSPURP forgets the key. You can paste it again any time.", "Remove",
                   destructive=True):
            translate.delete_api_key(kind)
            self._refresh()

    def _save_custom(self) -> None:
        self.cfg.base_url = self.custom_url.text().strip()
        if self.cfg.kind == "openai-compatible":
            self.cfg.model = self.custom_model.text().strip()
        self._store()
        self._refresh()

    def _save_model(self, kind: str, model: str) -> None:
        if self.cfg.kind == kind:
            self.cfg.model = model.strip()
            self._store()

    def _test(self, kind: str) -> None:
        btn = getattr(self, "test_btn_" + kind.replace("-", "_"))
        out = getattr(self, "test_result_" + kind.replace("-", "_"))
        cfg = ProviderConfig(kind, self.cfg.model if self.cfg.kind == kind else "", self.cfg.base_url, self.cfg.effort)
        try:
            provider = translate.make_provider(cfg)
        except translate.ProviderError as e:
            out.setText(str(e))
            return
        btn.setEnabled(False)
        out.setText("Asking Claude a tiny question…" if kind != "openai-compatible" else "Trying the service…")
        self.test_job = Job(test_provider, provider)
        self.test_job.finished_ok.connect(guarded(out, lambda msg: (out.setText(str(msg)), btn.setEnabled(True))))
        self.test_job.failed.connect(guarded(out, lambda m, d: (out.setText(m), btn.setEnabled(True))))
        self.test_job.start()

    def _alive(self) -> bool:
        """Jobs outlive this panel (the welcome guide is deleted when it closes): answer only while it exists."""
        return shiboken6.isValid(self)

    def _claude_version(self, path: str, version: str) -> None:
        self.claude_found = (path, version)
        if version:
            self.claude_state.setText(f"Found at {path} · {version}")   # the version may have its own brackets
