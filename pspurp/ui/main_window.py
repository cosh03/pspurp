"""Main window: sidebar navigation + pages; whole window accepts dropped games."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QFont, QPainter
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMainWindow, QStackedWidget, QToolButton, QVBoxLayout, QWidget

from pspurp.core import APP_NAME, APP_VERSION, check_for_updates
from pspurp.core.version import APP_FULL_NAME

from . import icons, theme
from .add_game import AddGameDialog
from .context import AppContext
from .discover_page import DiscoverPage
from .export_dialog import ExportDialog
from .game_detail import GameDetailDialog
from .jobs import Job
from .library_page import LibraryPage
from .psp_page import PspPage
from .saves_page import SavesPage
from .settings_page import SettingsPage
from .updates_dialog import UpdatesDialog
from .widgets import confirm, local_paths, muted_label


class NavButton(QToolButton):
    def __init__(self, text: str, icon_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("NavButton")
        self.setText("  " + text)
        self.icon_name = icon_name
        self.setCheckable(True)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setIconSize(QSize(20, 20))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(170)
        self.refresh_icon()
        self.toggled.connect(lambda _c: self.refresh_icon())

    def retheme(self) -> None:
        self.refresh_icon()

    def refresh_icon(self) -> None:
        t = theme.tokens()
        self.setIcon(icons.icon(self.icon_name, 20, t.accent if self.isChecked() else t.text))

    badge = ""

    def set_badge(self, text: str, tip: str = "") -> None:
        """A small count bubble at the right end (e.g. downloads running or waiting)."""
        self.badge = text
        self.setToolTip(tip)
        self.update()

    def paintEvent(self, e) -> None:  # noqa: N802
        super().paintEvent(e)
        if not self.badge:
            return
        t = theme.tokens()
        p = QPainter(self)
        f = theme.pixel_font(8)
        p.setFont(f)
        fm = p.fontMetrics()
        h = fm.height() + 6
        w = max(h, fm.horizontalAdvance(self.badge) + 10)
        r = QRect(self.width() - w - 12, (self.height() - h) // 2, w, h)
        theme.paint_frame(p, r, t.accent, t.edge, theme.SP["border"])
        p.setPen(QColor(t.accent_text))
        p.drawText(r.adjusted(0, 1, 0, 1), Qt.AlignmentFlag.AlignCenter, self.badge)


class MainWindow(QMainWindow):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.setWindowTitle(f"{APP_NAME} — {APP_FULL_NAME}")
        self.resize(1180, 760)
        self.setMinimumSize(900, 620)
        self.setAcceptDrops(True)
        self.update_job: Job | None = None

        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        side = QWidget()
        side.setObjectName("Sidebar")
        side.setFixedWidth(210)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 18, 14, 14)
        sl.setSpacing(4)
        brand = QHBoxLayout()
        brand.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(icons.pixmap("psp", 26, theme.tokens().accent))
        logo.retheme = lambda: logo.setPixmap(icons.pixmap("psp", 26, theme.tokens().accent))   # theme.retheme_all
        brand.addWidget(logo)
        name = QLabel(APP_NAME)
        name.setObjectName("AppTitle")   # pixel wordmark (theme.PIXEL_NAMES)
        brand.addWidget(name)
        brand.addStretch(1)
        sl.addLayout(brand)
        sl.addSpacing(16)
        self.nav: list[NavButton] = []
        self.stack = QStackedWidget()
        self.library = LibraryPage(ctx)
        self.discover = DiscoverPage(ctx)
        self.psp = PspPage(ctx)
        self.saves = SavesPage(ctx)
        self.settings = SettingsPage(ctx)
        for text, icon_name, page in (("Library", "library", self.library), ("Discover", "compass", self.discover),
                                      ("Memory Stick", "card", self.psp), ("Saves", "save", self.saves),
                                      ("Settings", "gear", self.settings)):
            b = NavButton(text, icon_name)
            idx = self.stack.addWidget(page)
            b.clicked.connect(lambda _c=False, i=idx: self.show_page(i))
            sl.addWidget(b)
            self.nav.append(b)
        sl.addStretch(1)
        self.card_hint = muted_label("")
        self.card_hint.setStyleSheet("font-size: 8.5pt;")
        sl.addWidget(self.card_hint)
        sl.addWidget(muted_label(f"Version {APP_VERSION}"))
        root.addWidget(side)
        root.addWidget(self.stack, 1)

        self.library.add_requested.connect(self.add_game)
        self.library.export_requested.connect(self.export)
        self.library.open_game.connect(self.open_game)
        self.library.search_itch_requested.connect(self.search_itch)
        self.psp.states_changed.connect(self.library.set_sync_states)
        self.settings.check_updates_requested.connect(lambda: self.check_updates(manual=True))
        self.settings.welcome_requested.connect(self.show_onboarding)
        ctx.card_changed.connect(self._card_hint)
        self._card_hint(ctx.card)
        ctx.downloads.changed.connect(self._downloads_badge)
        self._downloads_badge()
        self.show_page(0)

    def _downloads_badge(self) -> None:
        """The Discover entry shows how many itch.io downloads are running or waiting, from any page."""
        q = self.ctx.downloads
        pending = q.pending()
        tip = ""
        if pending:
            run = q.running
            tip = (f"Downloading {run.game.title}" if run else "Waiting to download") + (
                f", {len(pending) - (1 if run else 0)} more waiting" if len(pending) > (1 if run else 0) else "")
        self.nav[1].set_badge(str(len(pending)) if pending else "", tip)

    def closeEvent(self, e) -> None:  # noqa: N802
        """A download running: ask first. Waiting games are kept and carry on next time."""
        run = self.ctx.downloads.running
        if run is not None and not confirm(self, "Quit while downloading?",
                                           f"“{run.game.title}” is still downloading. If you quit now it starts again "
                                           "from the beginning next time; the other waiting games are kept.",
                                           yes="Quit"):
            e.ignore()
            return
        self.ctx.downloads.stop_for_quit()
        super().closeEvent(e)

    # --- first-run guide ----------------------------------------------------
    def show_onboarding(self) -> None:
        from .onboarding import OnboardingDialog
        dlg = OnboardingDialog(self.ctx, self, resume=False)
        dlg.exec()
        self.after_onboarding(dlg.action)

    def after_onboarding(self, action: str) -> None:
        if action == "add":
            self.add_game()
        elif action == "discover":
            self.show_page(1)

    # --- navigation -------------------------------------------------------
    def show_page(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        for i, b in enumerate(self.nav):
            b.setChecked(i == index)

    def search_itch(self, query: str) -> None:
        self.show_page(1)
        self.discover.search_itch(query)

    def _card_hint(self, card) -> None:
        self.card_hint.setText(f"Memory stick: {card.label}" if card is not None else "No memory stick connected")

    # --- actions ----------------------------------------------------------
    def add_game(self, paths: list[Path] | None = None) -> None:
        dlg = AddGameDialog(self.ctx, self, paths)
        dlg.exec()

    def open_game(self, game_id: str) -> None:
        if game_id not in self.ctx.library:
            return
        dlg = GameDetailDialog(self.ctx, game_id, self)
        dlg.sync_requested.connect(self._sync_from_detail)
        dlg.settings_requested.connect(lambda: self.show_page(4))
        dlg.exec()

    def _sync_from_detail(self) -> None:
        self.show_page(2)
        if self.ctx.card is not None:
            self.psp._sync()

    def export(self) -> None:
        if not self.ctx.library.games():
            return
        ExportDialog(self.ctx, self).exec()

    def refresh_card_copies(self) -> None:
        """Start-up, in the background: card copies games need and lack (an AGS library after a repack format
        change) are made now, so the next sync does not wait for them (it would make them itself)."""
        from pspurp.core.sync import prepare_card_copies
        job = Job(prepare_card_copies, self.ctx.library, with_progress=False)
        job.failed.connect(lambda *_: None)
        job.start()
        self._card_copy_job = job

    def check_updates(self, manual: bool = False) -> None:
        if self.update_job is not None:
            return
        self.update_job = Job(check_for_updates, with_progress=False)
        self.update_job.finished_ok.connect(lambda res: self._updates_checked(res, manual))
        self.update_job.failed.connect(lambda *_: setattr(self, "update_job", None))
        self.update_job.start()

    def _updates_checked(self, res, manual: bool) -> None:
        self.update_job = None
        if manual or res.app or res.engine:
            dlg = UpdatesDialog(self.ctx, res, self)
            dlg.setModal(False)
            dlg.show()
            self._updates_dialog = dlg

    # --- drops ------------------------------------------------------------
    def dragEnterEvent(self, e: QDragEnterEvent) -> None:  # noqa: N802
        if local_paths(e):
            e.acceptProposedAction()

    def dropEvent(self, e: QDropEvent) -> None:  # noqa: N802
        paths = local_paths(e)
        if paths:
            e.acceptProposedAction()
            self.show_page(0)
            QTimer.singleShot(0, lambda: self.add_game(paths))
