"""First-run guide: seven short steps, skippable, resumable, re-openable from Settings.

Progress lives in ``Settings.extra["onboarding"] = {"step": n, "done": bool}``. Nothing here blocks the
app: the RTP download runs in the background (``ctx.download_rtp``) and its failure only shows in Settings.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QProgressBar,
                               QRadioButton, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)

from pspurp.core import Layout, Settings, find_cards, human_size, rtp_install
from pspurp.core.systems import SUPPORTED_GAMES, SYSTEMS
from pspurp.core.version import APP_FULL_NAME
from pspurp.core.card import can_mount, find_psp_dir, find_unmounted_drives, mount_drive

from . import brand as brandmark, icons, theme
from .context import AppContext
from .jobs import Job, guarded
from .discover_page import FlowLayout
from .widgets import (Card, Chip, WrapLabel, button, muted_label, primary_button, scrolling_page, section_label,
                      show_error, subtitle_label, title_label)

CFW_GUIDE_URL = "https://pspunk.com/psp-cfw/"
STEPS = ("Welcome", "On the PSP", "Standard files", "Find games", "Translation", "Connect", "Done")


# ---------------------------------------------------------------- persistence
def onboarding_state(settings: Settings) -> dict:
    st = settings.extra.get("onboarding")
    return dict(st) if isinstance(st, dict) else {}


def onboarding_needed(settings: Settings) -> bool:
    """Show the guide on start? Not after it was finished or skipped, nor for people who already saw the
    old short welcome."""
    return not onboarding_state(settings).get("done") and not settings.extra.get("welcomed")


# ---------------------------------------------------------------- tiny illustrations
def layout_illustration(layout: Layout, w: int = 168, h: int = 94) -> QPixmap:
    """A PSP menu in miniature: one tile per game, or one tile that opens a list."""
    pm = QPixmap(w, h)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    psp = theme.DARK   # the illustration is a PSP screen: always the dark pixel palette
    p.setBrush(QColor(psp.window))
    p.drawRect(QRectF(0, 0, w, h))
    tile = QColor(psp.accent)
    soft = QColor(psp.sel)
    text = QColor(psp.text_muted)
    if layout == Layout.PER_GAME:
        tw, th, gap = 38, 22, 10
        x0 = (w - 3 * tw - 2 * gap) / 2
        for i in range(3):
            x = x0 + i * (tw + gap)
            p.setBrush(tile if i == 1 else soft)
            p.drawRect(QRectF(x, 26, tw, th))
            p.setBrush(text)
            p.drawRect(QRectF(x + 4, 54, tw - 8 - (6 if i != 1 else 0), 3))
    else:
        p.setBrush(tile)
        p.drawRect(QRectF(18, 24, 38, 22))
        p.setBrush(text)
        p.drawRect(QRectF(22, 52, 30, 3))
        p.setBrush(QColor(psp.surface_alt))
        p.drawRect(QRectF(70, 18, w - 86, h - 36))
        for i in range(4):
            p.setBrush(soft if i else tile)
            p.drawRect(QRectF(78, 25 + i * 14, 8, 8))
            p.setBrush(text)
            p.drawRect(QRectF(92, 27 + i * 14, (w - 112) * (0.75 if i % 2 else 1.0), 3))
    p.end()
    return pm


# ---------------------------------------------------------------- step pages
def _page(*widgets: QWidget, spacing: int = 12) -> QWidget:
    w = QWidget()
    lay = QVBoxLayout(w)
    lay.setContentsMargins(0, 0, 8, 0)
    lay.setSpacing(spacing)
    for x in widgets:
        lay.addWidget(x)
    lay.addStretch(1)
    return w


def _icon_row(name: str, head: str, text: str) -> QWidget:
    row = QHBoxLayout()
    row.setSpacing(14)
    i = QLabel()
    i.setPixmap(icons.pixmap(name, 22, theme.tokens().accent))
    i.setFixedSize(40, 40)
    i.setAlignment(Qt.AlignmentFlag.AlignCenter)
    i.setStyleSheet(f"background: {theme.tokens().accent_soft}; border-radius: 0;")
    row.addWidget(i, 0, Qt.AlignmentFlag.AlignTop)
    col = QVBoxLayout()
    col.setSpacing(2)
    h = QLabel(head)
    h.setObjectName("SectionTitle")
    col.addWidget(h)
    col.addWidget(subtitle_label(text))
    row.addLayout(col, 1)
    holder = QWidget()
    holder.setLayout(row)
    return holder


class LayoutChoice(QFrame):
    """A selectable card: illustration + radio title + plain note."""

    def __init__(self, layout: Layout, title: str, note: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.layout_value = layout
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)
        pic = QLabel()
        pic.setPixmap(layout_illustration(layout))
        pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(pic)
        self.radio = QRadioButton(title)
        lay.addWidget(self.radio)
        lay.addWidget(muted_label(note))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def mousePressEvent(self, e) -> None:  # noqa: N802 - the whole card picks the option
        self.radio.setChecked(True)
        super().mousePressEvent(e)


class OnboardingDialog(QDialog):
    """``dlg.exec()``; afterwards ``dlg.action`` is "add", "discover" or ""."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None, resume: bool = True) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.action = ""
        self.check_job: Job | None = None
        self.mount_job: Job | None = None
        self.unmounted = []
        self.setWindowTitle("Welcome to PSPURP")
        self.setMinimumSize(720, 520)
        self.resize(880, 600)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(32, 24, 32, 22)
        outer.setSpacing(14)

        head = QHBoxLayout()
        self.step_label = muted_label("")
        head.addWidget(self.step_label)
        head.addStretch(1)
        self.dots: list[QLabel] = []
        for _ in STEPS:
            d = QLabel()
            d.setFixedSize(8, 8)
            head.addWidget(d)
            self.dots.append(d)
        outer.addLayout(head)

        self.stack = QStackedWidget()
        for build in (self._welcome, self._layout, self._rtp, self._find, self._translate, self._connect, self._done):
            self.stack.addWidget(scrolling_page(build()))
        outer.addWidget(self.stack, 1)

        btns = QHBoxLayout()
        self.skip_btn = button("Skip the guide", kind="Flat")
        self.skip_btn.clicked.connect(self._skip)
        btns.addWidget(self.skip_btn)
        btns.addStretch(1)
        self.back_btn = button("Back", "back")
        self.back_btn.clicked.connect(lambda: self.go(self.stack.currentIndex() - 1))
        btns.addWidget(self.back_btn)
        self.next_btn = primary_button("Next")
        self.next_btn.clicked.connect(self._next)
        self.next_btn.setDefault(True)
        btns.addWidget(self.next_btn)
        outer.addLayout(btns)

        ctx.rtp_changed.connect(self._refresh_rtp)
        ctx.rtp_progress.connect(self._rtp_progress)
        ctx.card_changed.connect(self._card_changed)   # bound slots on ctx: no lambda keeps the guide alive
        start = onboarding_state(ctx.settings).get("step", 0) if resume else 0
        if onboarding_state(ctx.settings).get("done"):
            start = 0
        self.go(min(max(int(start or 0), 0), len(STEPS) - 1), persist=False)

    def _card_changed(self, *_) -> None:
        self._refresh_card()

    # --- pages ------------------------------------------------------------------
    def _welcome(self) -> QWidget:
        ic = QLabel()
        ic.setPixmap(brandmark.phoenix(64))
        ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        t = title_label("Welcome to PSPURP")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        full = muted_label(APP_FULL_NAME)
        full.setAlignment(Qt.AlignmentFlag.AlignCenter)
        s = subtitle_label("Play itch.io games on your PSP. PSPURP takes:")
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # what PSPURP takes as chips, one per system (the sentence form, SUPPORTED_GAMES, is the tooltip); the
        # experimental ones in the warn colour, as the Library cards show them
        formats = QWidget()
        formats.setToolTip(f"PSPURP takes {SUPPORTED_GAMES}.")
        flow = FlowLayout(formats, 6, 6, center=True)
        self.format_chips: list[Chip] = []
        for sys_ in sorted(SYSTEMS.values(), key=lambda x: x.experimental):
            chip = Chip(sys_.label, "warn" if sys_.experimental else "neutral")
            chip.setToolTip(sys_.long_label + (" (experimental)" if sys_.experimental else ""))
            flow.addWidget(chip)
            self.format_chips.append(chip)
        cfw = WrapLabel(f'You need a PSP with custom firmware (one that runs homebrew). '
                        f'<a href="{CFW_GUIDE_URL}">How to install it (PSPunk guide)</a>', name="Muted")
        cfw.setOpenExternalLinks(True)
        cfw.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        cfw.setAlignment(Qt.AlignmentFlag.AlignCenter)
        rows = _page(
            _icon_row("plus", "Add a game", "Drop a game folder or archive on the window."),
            _icon_row("card", "Connect your PSP", "With its USB cable, or the memory stick in a card reader."),
            _icon_row("sync", "Sync", "The games are copied over; your saves are kept safe."),
            spacing=10)
        page = _page(ic, t, full, s, formats, cfw, rows, spacing=10)
        return page

    def _layout(self) -> QWidget:
        from .settings_page import engine_mb
        head = title_label("How games appear on the PSP")
        sub = subtitle_label("Pick a default for new memory sticks. A stick that already has games keeps the way it is "
                             "set up; you can change this later in Settings or on the PSP page.")
        row = QHBoxLayout()
        row.setSpacing(14)
        self.choice_per_game = LayoutChoice(Layout.PER_GAME, "One icon per game",
                                            "Every game shows up in the PSP menu with its own picture and title. "
                                            f"Each one carries its own copy of the player (about {engine_mb()} per game).")
        self.choice_launcher = LayoutChoice(Layout.PSPURP, "One “PSPURP” icon with game covers (recommended)",
                                            "A single entry on the PSP that opens a home screen of game covers for "
                                            "every system, and comes back to it when a game quits.")
        grp = QButtonGroup(self)
        for c in (self.choice_launcher, self.choice_per_game):
            grp.addButton(c.radio)
            row.addWidget(c, 1)
        (self.choice_per_game if self.ctx.settings.layout == Layout.PER_GAME else self.choice_launcher).radio.setChecked(True)
        self.choice_per_game.radio.toggled.connect(self._layout_changed)
        holder = QWidget()
        holder.setLayout(row)
        return _page(head, sub, holder)

    def _rtp(self) -> QWidget:
        head = title_label("RPG Maker standard files")
        sub = subtitle_label("Many games rely on the “RTP”: a free pack of shared pictures and music that the game "
                             "itself doesn't include. Without it, those games show missing graphics or stay silent.")
        total = human_size(rtp_install.total_download_bytes())
        self.rtp_consent = QCheckBox(f"Download the standard files automatically when a game needs them ({total}, "
                                     "from rpgmakerweb.com)")
        self.rtp_consent.setChecked(self.ctx.settings.auto_rtp)
        note = muted_label("PSPURP downloads the packs only from the maker's own website, unpacks them (the "
                           "installers are never run) and adds to each game just the files it asks for. You can "
                           "remove the packs or switch this off any time in Settings. If you already have the RTP "
                           "installed, you can point PSPURP to its folder there instead.")
        card = Card()
        self.rtp_status = WrapLabel("")
        self.rtp_bar = QProgressBar()
        self.rtp_bar.setRange(0, 1000)
        self.rtp_bar.setTextVisible(False)
        self.rtp_bar.setFixedHeight(10)
        card.body.addWidget(self.rtp_status)
        card.body.addWidget(self.rtp_bar)
        self.rtp_card = card
        self._refresh_rtp()
        return _page(head, sub, self.rtp_consent, note, card)

    def _find(self) -> QWidget:
        from .discover_page import ItchAccountBar
        head = title_label("Find games")
        sub = subtitle_label("The Discover page browses itch.io, where most RPG Maker 2000/2003 games live today. "
                             "Browsing and downloading free games works without an account.")
        rows = _page(
            _icon_row("compass", "Browse without signing in", "New, popular and free games, with filters. Free games "
                      "download straight into your library."),
            _icon_row("user", "Sign in for the games you own", "Optional. Shows what you've bought on itch.io so you can "
                      "download it here. PSPURP only reads your profile and your games; it never posts."),
            _icon_row("folder", "Or use your own files", "Games you already have (folders, .zip, .7z, .rar, .lzh or "
                      "installer .exe) can be dropped into the window any time."),
            spacing=14)
        self.itch_bar = ItchAccountBar(self.ctx, compact=False)
        return _page(head, sub, rows, self.itch_bar)

    def _translate(self) -> QWidget:
        from .settings_page import TranslationSettings
        head = title_label("Translation (optional)")
        sub = subtitle_label("Games can be translated into your language with Claude, from a game's page in the "
                             "library. Choose how PSPURP should reach Claude, or skip this and set it up later "
                             "in Settings.")
        self.translation = TranslationSettings(self.ctx)
        card = Card()
        card.body.addWidget(self.translation)
        return _page(head, sub, card)

    def _connect(self) -> QWidget:
        head = title_label("Connect your PSP")
        sub = subtitle_label("Two ways, both fine. This is needed once: after the first sync the PSP links over the "
                             "USB cable by itself while it shows PSPURP, no USB Connection mode needed.")
        rows = _page(
            _icon_row("psp", "USB cable", "On the PSP, open Settings › USB Connection. The memory stick then shows up "
                      "on this computer like a USB drive."),
            _icon_row("card", "Card reader", "Take the memory stick out and put it in a card reader (Memory Stick Pro Duo, "
                      "or a microSD adapter if you use one)."),
            spacing=14)
        card = Card()
        self.card_status = WrapLabel("")
        card.body.addWidget(self.card_status)
        brow = QHBoxLayout()
        self.check_btn = button("Check again", "sync")
        self.check_btn.clicked.connect(self._check_cards)
        brow.addWidget(self.check_btn)
        self.mount_btn = primary_button("Open memory stick")
        self.mount_btn.clicked.connect(self._mount)
        self.mount_btn.setVisible(False)
        brow.addWidget(self.mount_btn)
        brow.addStretch(1)
        card.body.addLayout(brow)
        self.card_note = muted_label("You can also do this later: the PSP page keeps looking for it on its own.")
        return _page(head, sub, rows, card, self.card_note)

    def _done(self) -> QWidget:
        ic = QLabel()
        ic.setPixmap(icons.pixmap("check", 56, theme.tokens().ok))
        ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        t = title_label("You're all set")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        s = subtitle_label("Add a game you already have, or look around on itch.io. You can open this guide again "
                           "from Settings whenever you like.")
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addStretch(1)
        # opened again from Settings, the library may already have games
        self.add_btn = primary_button("Add a game" if self.ctx.library.games() else "Add your first game", "plus")
        self.add_btn.clicked.connect(lambda: self._finish("add"))
        row.addWidget(self.add_btn)
        self.discover_btn = button("Discover games", "compass")
        self.discover_btn.clicked.connect(lambda: self._finish("discover"))
        row.addWidget(self.discover_btn)
        row.addStretch(1)
        holder = QWidget()
        holder.setLayout(row)
        return _page(ic, t, s, holder, spacing=14)

    # --- navigation ---------------------------------------------------------------
    @property
    def step(self) -> int:
        return self.stack.currentIndex()

    def go(self, index: int, persist: bool = True) -> None:
        index = min(max(index, 0), len(STEPS) - 1)
        self.stack.setCurrentIndex(index)
        self.step_label.setText(f"Step {index + 1} of {len(STEPS)} · {STEPS[index]}")
        t = theme.tokens()
        for i, d in enumerate(self.dots):
            d.setStyleSheet(f"background: {t.accent if i <= index else t.border}; border-radius: 0;")
        last = index == len(STEPS) - 1
        self.back_btn.setVisible(index > 0)
        self.skip_btn.setVisible(not last)
        self.next_btn.setText("Finish" if last else "Next")
        if index == 5:
            self._refresh_card()
            self._check_cards()
        if persist:
            self._save_state(step=index)

    def _next(self) -> None:
        if self.step == 2:
            self._apply_rtp_choice()
        if self.step == len(STEPS) - 1:
            self._finish("")
        else:
            self.go(self.step + 1)

    def _skip(self) -> None:
        if self.step >= 2:
            self._apply_rtp_choice()
        self._finish("")

    def _finish(self, action: str) -> None:
        self.action = action
        self._save_state(done=True)
        self.accept()

    def _save_state(self, **changes) -> None:
        st = onboarding_state(self.ctx.settings)
        st.update(changes)
        self.ctx.settings.extra["onboarding"] = st
        self.ctx.save_settings()

    # --- step logic ------------------------------------------------------------------
    def _layout_changed(self, *_: object) -> None:
        new = Layout.PER_GAME if self.choice_per_game.radio.isChecked() else Layout.PSPURP
        if new != self.ctx.settings.layout:
            self.ctx.settings.layout = new
            self.ctx.save_settings()

    def _apply_rtp_choice(self) -> None:
        agreed = self.rtp_consent.isChecked()
        if agreed != self.ctx.settings.auto_rtp:
            self.ctx.settings.auto_rtp = agreed
            self.ctx.save_settings()
        if agreed:
            self.ctx.download_rtp()   # keeps going in the background while the guide continues

    def _refresh_rtp(self) -> None:
        if not hasattr(self, "rtp_status"):
            return
        installed = rtp_install.installed_packs()
        n = len(rtp_install.PACKS)
        if self.ctx.rtp_job is not None:
            self.rtp_status.setText("Downloading the standard files… you can keep going, this continues in the background.")
            self.rtp_bar.setVisible(True)
        elif len(installed) == n:
            self.rtp_status.setText(f"The standard files are installed ({human_size(sum(p.size_bytes for p in installed))}).")
            self.rtp_bar.setVisible(False)
        elif self.ctx.rtp_error:
            self.rtp_status.setText(self.ctx.rtp_error)
            self.rtp_bar.setVisible(False)
        else:
            self.rtp_status.setText(f"Not downloaded yet ({len(installed)} of {n} packs installed)." if installed
                                    else "Nothing has been downloaded yet. Press Next to start, or untick the box to decide later.")
            self.rtp_bar.setVisible(False)

    def _rtp_progress(self, fraction: float, message: str) -> None:
        if not hasattr(self, "rtp_bar"):
            return
        if fraction < 0:
            self.rtp_bar.setRange(0, 0)
        else:
            self.rtp_bar.setRange(0, 1000)
            self.rtp_bar.setValue(int(fraction * 1000))
        if message:
            self.rtp_status.setText(message)

    def _refresh_card(self, *_: object) -> None:
        if not hasattr(self, "card_status"):
            return
        card = self.ctx.card
        if card is not None:
            self.card_status.setText(f"Found “{card.label}” — {human_size(card.free_bytes)} free. You're connected.")
            self.mount_btn.setVisible(False)
        elif self.unmounted:
            d = self.unmounted[0]
            self.card_status.setText(f"A drive is plugged in but not opened yet: {d.title}, {human_size(d.size_bytes)}. "
                                     "Open it so PSPURP can see it.")
            self.mount_btn.setVisible(can_mount())
        else:
            self.card_status.setText("No memory stick found yet. Connect the PSP (or put its memory stick in a card "
                                     "reader) and press “Check again”.")
            self.mount_btn.setVisible(False)

    def _check_cards(self) -> None:
        if self.check_job is not None:
            return
        self.check_btn.setEnabled(False)

        def scan(progress=None, cancel=None):
            return find_cards(), (find_unmounted_drives() if sys.platform == "linux" else [])

        self.check_job = Job(scan)
        self.check_job.finished_ok.connect(self._checked)
        self.check_job.failed.connect(self._check_failed)
        self.check_job.start()

    def _check_failed(self, *_: object) -> None:   # a bound slot: let go with the dialog
        self._checked(([], []))

    def _checked(self, result) -> None:
        self.check_job = None
        self.check_btn.setEnabled(True)
        cards, unmounted = result
        self.unmounted = list(unmounted)
        if cards and self.ctx.card is None:
            self.ctx.set_card(cards[0])
        self._refresh_card()

    def _mount(self) -> None:
        if not self.unmounted or self.mount_job is not None:
            return
        self.mount_btn.setEnabled(False)
        self.mount_btn.setText("Opening…")
        self.mount_job = Job(mount_drive, self.unmounted[0].device, with_progress=False)
        self.mount_job.finished_ok.connect(self._mounted)
        self.mount_job.failed.connect(self._mount_failed)
        self.mount_job.start()

    def _mounted(self, root) -> None:
        self.mount_job = None
        self.mount_btn.setEnabled(True)
        self.mount_btn.setText("Open memory stick")
        self.unmounted = self.unmounted[1:]
        if find_psp_dir(root) is None:
            show_error(self, f"This drive opened, but it has no PSP folder, so it doesn't look like a PSP memory stick:\n{root}",
                       title="Not a PSP memory stick")
        self._check_cards()

    def _mount_failed(self, msg: str, details: str) -> None:
        self.mount_job = None
        self.mount_btn.setEnabled(True)
        self.mount_btn.setText("Open memory stick")
        show_error(self, msg, details, title="Couldn't open the memory stick")
