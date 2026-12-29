"""Main window: sidebar navigation + pages; whole window accepts dropped games."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QFont, QFontMetrics, QIcon, QPainter
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QMainWindow, QStackedWidget, QStyle, QStyleOptionToolButton,
                               QSizePolicy, QStylePainter, QToolButton, QVBoxLayout, QWidget)

from pspurp.core import APP_NAME, APP_VERSION, UpdateCheck, check_for_updates
from pspurp.core.version import APP_FULL_NAME

from . import brand as brandmark, icons, theme
from .add_game import AddGameDialog
from .context import AppContext
from .discover_page import DiscoverPage
from .export_dialog import ExportDialog
from .game_detail import GameDetailDialog
from .jobs import Job, guarded
from .library_page import LibraryPage
from .community_page import CommunityPage, SupportPage
from .lists_page import GameListsPage
from .lists_ui import MIME as LIST_MIME
from .device_live import LiveDeviceModel
from .device_page import DevicePage
from .psp_page import PspPage
from .saves_page import SavesPage
from .settings_page import SettingsPage
from .updates_dialog import UpdatesDialog
from .rebuild_queue import rebuild_summary
from .widgets import DropZone, NoticeBar, confirm, fit_to_screen, local_paths, muted_label, show_error, show_info
from .widgets import run_modal

REBUILD_NOTICE_MS = 15000   # a plain "Rebuilt …" note goes away on its own; one with Details… stays until closed


class NavButton(QToolButton):
    def __init__(self, text: str, icon_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("NavButton")
        self.setText("  " + text)
        self.icon_name = icon_name
        self.setCheckable(True)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.label = text
        self.setIconSize(QSize(theme.NAV_ICON, theme.NAV_ICON))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(170)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)   # fills the sidebar's width
        self.refresh_icon()
        self.toggled.connect(lambda _c: self.refresh_icon())

    def retheme(self) -> None:
        self.refresh_icon()

    def refresh_icon(self) -> None:
        t = theme.tokens()
        self.setIcon(icons.icon(self.icon_name, theme.NAV_ICON, t.accent if self.isChecked() else t.text))

    badge = ""
    dot = ""        # a state dot on the icon's corner (the PSP entry: ok / warn / accent / neutral)
    sub = ""        # a small state line under the name (the PSP button: Connected · 60%, Storage open…)
    spring = None   # callable: a game dragged here and held opens this page (the Game lists entry)

    def dragEnterEvent(self, e) -> None:  # noqa: N802
        if self.spring is not None and e.mimeData().hasFormat(LIST_MIME):
            e.acceptProposedAction()
            QTimer.singleShot(450, lambda: self.spring() if self.underMouse() or self.rect().contains(
                self.mapFromGlobal(self.cursor().pos())) else None)
            return
        super().dragEnterEvent(e)

    def dragMoveEvent(self, e) -> None:  # noqa: N802
        if self.spring is not None and e.mimeData().hasFormat(LIST_MIME):
            e.acceptProposedAction()
            return
        super().dragMoveEvent(e)

    def dropEvent(self, e) -> None:  # noqa: N802
        if self.spring is not None and e.mimeData().hasFormat(LIST_MIME):
            e.acceptProposedAction()
            self.spring()
            return
        super().dropEvent(e)

    def _badge_w(self) -> int:
        fm = QFontMetrics(theme.pixel_font())
        return max(fm.height() + 6, fm.horizontalAdvance(self.badge) + 10)

    def set_badge(self, text: str, tip: str = "") -> None:
        """A small count bubble at the right end (e.g. downloads running or waiting)."""
        self.badge = text
        self.setToolTip(tip)
        self.update()

    def set_dot(self, kind: str) -> None:
        self.dot = kind
        self.update()

    def set_sub(self, text: str, icon_name: str | None = None) -> None:
        self.sub = text
        if icon_name and icon_name != self.icon_name:
            self.icon_name = icon_name
            self.refresh_icon()
        self.updateGeometry()
        self.update()

    # Layout of an item (theme spacing scale): | pad | icon | gap | name / sub-line | ... badge | pad |
    PAD_X = theme.sp(3)
    PAD_Y = theme.sp(1)
    ICON_GAP = theme.sp(3)

    def _fonts(self) -> tuple[QFont, QFont]:
        name = QFont(self.font())
        name.setBold(self.isChecked())
        sub = QFont(self.font())
        sub.setPointSizeF(max(7.0, sub.pointSizeF() * 0.8))
        sub.setBold(False)
        return name, sub

    def sizeHint(self) -> QSize:  # noqa: N802
        name, sub = self._fonts()
        fm, sfm = QFontMetrics(name), QFontMetrics(sub)
        text_h = fm.height() + (theme.sp(1) // 2 + sfm.height() if self.sub else 0)
        h = max(self.iconSize().height(), text_h) + 2 * self.PAD_Y + 2 * theme.SP["border"]
        w = 2 * self.PAD_X + self.iconSize().width() + self.ICON_GAP + fm.horizontalAdvance(self.label)
        return QSize(max(w, self.minimumWidth()), h)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def text_x(self) -> int:
        """Where the name (and the sub-line under it) starts: one column for both."""
        return self.PAD_X + self.iconSize().width() + self.ICON_GAP

    def paintEvent(self, e) -> None:  # noqa: N802
        # the frame/background from the style sheet, then icon, name and sub-line placed on one grid
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        opt.text = ""
        opt.icon = QIcon()
        sp = QStylePainter(self)
        sp.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, opt)
        sp.end()
        t = theme.tokens()
        p = QPainter(self)
        isz = self.iconSize()
        mode = QIcon.Mode.Normal if self.isEnabled() else QIcon.Mode.Disabled
        icon_r = QRect(self.PAD_X, (self.height() - isz.height()) // 2, isz.width(), isz.height())
        self.icon().paint(p, icon_r, Qt.AlignmentFlag.AlignCenter, mode)
        if self.dot:
            from .psp_hub import dot_color
            d = theme.sp(2)   # 8 px square, ringed in the sidebar colour so it reads over the icon
            r = QRect(icon_r.right() - d + 2, icon_r.bottom() - d + 2, d, d)
            p.fillRect(r.adjusted(-1, -1, 1, 1), QColor(t.surface))
            p.fillRect(r, QColor(dot_color(self.dot)))
        name, sub = self._fonts()
        fm, sfm = QFontMetrics(name), QFontMetrics(sub)
        x = self.text_x()
        right = self.width() - self.PAD_X - (self._badge_w() + theme.sp(2) if self.badge else 0)
        gap = theme.sp(1) // 2 if self.sub else 0
        block = fm.height() + (gap + sfm.height() if self.sub else 0)
        y = (self.height() - block) // 2
        p.setFont(name)
        p.setPen(QColor(t.text))
        p.drawText(QRect(x, y, right - x, fm.height()), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   fm.elidedText(self.label, Qt.TextElideMode.ElideRight, right - x))
        if self.sub:
            p.setFont(sub)
            p.setPen(QColor(t.text_muted))
            p.drawText(QRect(x, y + fm.height() + gap, right - x, sfm.height()),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       sfm.elidedText(self.sub, Qt.TextElideMode.ElideRight, right - x))
        p.end()
        if not self.badge:
            return
        p = QPainter(self)
        f = theme.pixel_font()
        p.setFont(f)
        fm = p.fontMetrics()
        h = fm.height() + 6
        w = max(h, fm.horizontalAdvance(self.badge) + 10)
        r = QRect(self.width() - w - self.PAD_X, (self.height() - h) // 2, w, h)
        theme.paint_frame(p, r, t.accent, t.edge, theme.SP["border"])
        p.setPen(QColor(t.accent_text))
        p.drawText(r.adjusted(0, 1, 0, 1), Qt.AlignmentFlag.AlignCenter, self.badge)


class MainWindow(QMainWindow):
    PAGE_LISTS = 5
    NAV_TOP = (0, 1, 5, 2, 3)        # sidebar order above the rule (stack indexes)
    NAV_BOTTOM = (6, 7, 4)           # below it: Community, Support, Settings

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.setWindowTitle(f"{APP_NAME} — {APP_FULL_NAME}")
        self.setMinimumSize(900, 620)
        fit_to_screen(self, 1180, 760)     # a 1366x768 laptop: 760 + title bar + panel didn't fit
        self.setAcceptDrops(True)
        self.update_job: Job | None = None
        self._update_manual = False      # "Check now" was pressed: show the answer even when there is nothing new
        self._updates_dialog: UpdatesDialog | None = None

        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        side = QWidget()
        side.setObjectName("Sidebar")
        side.setFixedWidth(210)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(theme.sp(3), theme.sp(5), theme.sp(3), theme.sp(3))
        sl.setSpacing(theme.sp(1))
        brand = QHBoxLayout()
        brand.setSpacing(6)   # phoenix / wordmark gap and heights as on the PSP launcher's top bar
        logo = QLabel()
        logo.setPixmap(brandmark.phoenix(32))   # pixel phoenix; looks the same in every theme
        brand.addWidget(logo, 0, Qt.AlignmentFlag.AlignTop)
        self.brand_logo = logo   # Settings › Theme › "Show the phoenix logo"; hidden = wordmark alone at the same left edge
        logo.setVisible(ctx.settings.show_logo)
        ctx.settings_changed.connect(self._show_logo)   # bound slots on ctx: no lambda keeps the window alive
        name = QLabel()
        name.setObjectName("AppTitle")
        name.setPixmap(brandmark.wordmark(1))   # brand pixel wordmark (own colours + outline: reads in both themes)
        name.setContentsMargins(0, 3, 0, 0)    # its 17 px letters (+ shadow) centred on the phoenix, like the launcher
        name.setMinimumHeight(32)              # header keeps the phoenix's height when the phoenix is hidden
        name.setAccessibleName(APP_NAME)
        name.setToolTip(APP_FULL_NAME)
        brand.addWidget(name, 0, Qt.AlignmentFlag.AlignTop)
        brand.addStretch(1)
        sl.addLayout(brand)
        sl.addSpacing(16)
        self.nav: list[NavButton] = []
        self.stack = QStackedWidget()
        from .game_updates_ui import GameUpdates
        self.game_updates = GameUpdates(ctx, self)      # before the pages: the library and details use it
        self.library = LibraryPage(ctx)
        self.discover = DiscoverPage(ctx)
        # the old memory-stick page now only watches for cards (detect, open, eject, repair, manage); the PSP
        # entry shows the combined live page over ctx.pending
        self.psp = PspPage(ctx, self)
        self.psp.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)   # never drawn, even if shown
        self.psp.hide()
        self.psp_model = self._make_psp_model()
        # the PSP page: who the PSP is, how it's connected, what fills its stick, then Changes / On the PSP /
        # Activity (device_page.py); the classic page's 'Your PSP' survey and WiFi switch are folded into it
        self.device = LiveDeviceModel(self.psp_model, ctx.pending, self)
        self.device.reader_check = self._card_is_reader
        self.device.drive_hooks = (lambda: self.psp.unmounted, lambda: self.psp.mount_job is not None,
                                   self.psp.open_drive)
        self.psp.drives_changed.connect(self.device.drives_changed)
        self.psp.sync_requested.connect(self._sync_on_psp_page)
        self.psp.survey_ready.connect(self.device._refresh_link)
        self.device_page = DevicePage(self.device)
        self.psp_hub = self.device_page.hub       # renders the Changes / On the PSP / Recent cards the page shows
        self.saves = SavesPage(ctx)
        # over the link there's no memory stick folder: the Saves page backs up / restores through the pending
        # core (its shadow card + the link's CardFS); without one it offers USB drive mode
        self.saves.link_state = self._saves_link_state
        self.saves.link_core = lambda: ctx.pending.core
        ctx.pending.syncFinished.connect(self.saves.link_changed)     # "N save files on the PSP" after a sync
        self.saves.usb_drive_requested.connect(lambda: self.device.act("usb_drive"))
        self.device.link_changed.connect(self.saves.link_changed)
        self.settings = SettingsPage(ctx)
        self.lists = GameListsPage(ctx)
        self.community = CommunityPage(ctx)
        self.support = SupportPage(ctx)
        # stack order = page index (show_page): the first five keep their old numbers
        pages = (("Library", "library", self.library), ("Discover", "compass", self.discover),
                 ("PSP", "psp", self.device_page), ("Saves", "save", self.saves),
                 ("Settings", "gear", self.settings), ("Game lists", "lists", self.lists),
                 ("Community", "users", self.community), ("Support", "help", self.support))
        for text, icon_name, page in pages:
            b = NavButton(text, icon_name)
            idx = self.stack.addWidget(page)
            b.clicked.connect(lambda _c=False, i=idx: self.show_page(i))
            self.nav.append(b)
        # sidebar: content first (Library, Discover, Game lists, PSP, Saves), then Community, Support and Settings
        # last; the stack keeps its order, so page numbers don't change
        for i in self.NAV_TOP:
            sl.addWidget(self.nav[i])
        sl.addSpacing(10)
        sep = QWidget()
        sep.setObjectName("NavRule")
        sep.setFixedHeight(1)
        sl.addWidget(sep)
        sl.addSpacing(10)
        for i in self.NAV_BOTTOM:
            sl.addWidget(self.nav[i])
        self.nav[5].setAcceptDrops(True)
        self.nav[5].spring = lambda: self.show_page(self.PAGE_LISTS)
        self.nav[5].setToolTip("Your game lists. Drag a game here to put it in a list.")
        sl.addStretch(1)
        sl.addWidget(muted_label(f"Version {APP_VERSION}"))
        root.addWidget(side)
        main = QVBoxLayout()
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        main.addWidget(self.stack, 1)
        # a file dragged over the window: the page dims under "Drop to add to your library" (DropZone's active look)
        # until it is dropped or leaves; the window itself takes the drop (dropEvent), the overlay lets events through
        self.drop_overlay = DropZone("Drop to add to your library", "", self.stack)
        self.drop_overlay.setAcceptDrops(False)
        self.drop_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.drop_overlay.setProperty("overlay", "true")
        self.drop_overlay.hint.hide()
        self.drop_overlay.hide()
        from .itch_automatch_ui import AutoMatcher, AutoMatchNotice
        self.automatch_notice = AutoMatchNotice(ctx)
        main.addWidget(self.automatch_notice)
        from .originals_ui import ReconvertLine
        self.reconvert_line = ReconvertLine(ctx)     # "12 games need converting again": originals kept elsewhere
        main.addWidget(self.reconvert_line)
        self.rebuild_notice = NoticeBar()     # "Rebuilt …": a note under the pages, no box that takes the focus
        main.addWidget(self.rebuild_notice)
        self.automatch = AutoMatcher(ctx, self.automatch_notice, self)
        root.addLayout(main, 1)

        self.library.add_requested.connect(self.add_game)
        self.library.export_requested.connect(self.export)
        self.library.open_game.connect(self.open_game)
        self.library.search_itch_requested.connect(self.search_itch)
        self.library.sync_games_requested.connect(self._sync_games)
        self.lists.open_game.connect(self.open_game)
        self.lists.get_requested.connect(self.get_from_list)
        self.lists.community_requested.connect(self.open_community_list)
        self.community.open_game.connect(self.open_game)
        self.community.get_requested.connect(self.get_from_list)
        self.community.discover_requested.connect(lambda: self.show_page(1))
        self.community.list_copied.connect(self.open_game_list)
        self.discover.details.list_requested.connect(self.open_game_list)
        self.psp.states_changed.connect(self.library.set_sync_states)
        from .psp_link_ui import PspLinkController
        self.psp_link = PspLinkController(ctx, self.psp, self)
        self._link = ("", "Not connected", "psp")
        self.psp_link.changed.connect(self._link_changed)
        self.psp.offline_changed.connect(lambda _p: self._psp_nav())
        for sig in (self.psp_model.status_changed, self.psp_model.changes_changed, self.psp_model.sync_changed,
                    self.psp_model.error_changed, self.psp_model.item_changed):
            sig.connect(self._psp_nav_soon)
        self._psp_nav()   # the state line from the start: a late first one grew the entry (34 -> 46 px) after show
        # the headline is the box's big line: "That didn't work", not just "PSP" (the messages vary: a request that
        # couldn't be sent, USB storage that can't be opened now, …)
        self.psp_link.problem.connect(lambda msg: show_error(self, msg))
        self.psp.repair_started.connect(lambda: self._repairing(True))
        self.psp.repair_ended.connect(lambda: self._repairing(False))
        self.settings.check_updates_requested.connect(lambda: self.check_updates(manual=True))
        self.settings.welcome_requested.connect(self.show_onboarding)
        ctx.downloads.changed.connect(self._downloads_badge)
        self._downloads_badge()
        ctx.rebuilds.drained.connect(self._rebuilds_drained)
        self.show_page(0)
        from PySide6.QtGui import QKeySequence, QShortcut
        QShortcut(QKeySequence.StandardKey.Find, self, activated=self._focus_search)   # Ctrl+F: the page's search
        for page in (self.library, self.discover):
            page.search.setToolTip(f"Search ({QKeySequence(QKeySequence.StandardKey.Find).toString(QKeySequence.SequenceFormat.NativeText)})")

    def _focus_search(self) -> None:
        """Ctrl+F puts the cursor in the shown page's search box (Library, Discover), its text selected."""
        from PySide6.QtWidgets import QLineEdit
        box = getattr(self.stack.currentWidget(), "search", None)
        if isinstance(box, QLineEdit) and box.isVisible() and box.isEnabled():
            box.setFocus(Qt.FocusReason.ShortcutFocusReason)
            box.selectAll()

    def _psp_nav_soon(self, *_) -> None:
        self._psp_nav()

    def _show_logo(self, *_) -> None:
        self.brand_logo.setVisible(self.ctx.settings.show_logo)

    def _link_changed(self, state: str, label: str, icon: str) -> None:
        from pspurp.core import psp_link
        self._link = (state, label, icon)
        self.psp_model.set_dev_link(state in (psp_link.CONNECTED, psp_link.OPENING) and self.ctx.card is None)
        self._psp_nav()

    # --- the PSP page's model -------------------------------------------------
    def _make_psp_model(self):
        from pspurp.core import psp_snapshot
        from .psp_live import LivePspModel
        try:
            seen = bool(self.ctx.settings.last_card) or psp_snapshot.load(self.ctx.library) is not None
        except Exception:  # noqa: BLE001 - only decides whether to show "how to connect"
            seen = False
        return LivePspModel(self.ctx.pending, self.ctx.settings, self.ctx.settings.save, seen_before=seen, actions={
            "connect_usb": lambda: self.psp_link.open_storage(),
            "usb_sync_ok": lambda: self.psp_link.m.can_open()[0],
            "disconnect": self.psp._eject,
            "disconnect_link": lambda: self.ctx.pending.disconnect_link(),
            "choose_folder": lambda path: self.psp.use_folder(Path(path)),
            "repair_card": lambda: self.psp._repair(),     # the classic page's fsck / chkdsk flow (USB drive mode)
            "mod": self._mod_psp,                          # the modding guide / wizard
        }, rebuilds=self.ctx.rebuilds, parent=self)

    def _card_is_reader(self) -> bool:
        """The open memory stick sits in a card reader or is a folder picked by hand: no PSP behind it, so the PSP
        page offers Eject, not "Back to link". The survey's answer (psp_device.detect_connection) wins."""
        from pspurp.core import psp_device
        card = self.ctx.card
        if card is None:
            return False
        root = Path(card.root)
        panel = self.psp.psp_panel
        if getattr(panel, "card_root", None) is not None and Path(panel.card_root) == root:
            kind = getattr(getattr(panel, "conn", None), "kind", psp_device.UNKNOWN)
            if kind in (psp_device.USB, psp_device.READER):
                return kind == psp_device.READER
        manual = self.psp.manual
        return manual is not None and Path(manual.root) == root

    def _repairing(self, on: bool) -> None:
        """A memory stick repair runs in the (hidden) classic page: the PSP page shows it and hides Repair…."""
        self.device.set_busy("Repairing the memory stick… don't unplug" if on else "")
        self.psp_hub.set_repairing(on)

    def _mod_psp(self) -> None:
        """The modding wizard writes to the memory stick: it needs the stick open (USB drive mode or a reader)."""
        panel = self.psp.psp_panel
        if panel.card_root is None or panel.info is None:
            show_info(self, "Mod this PSP",
                      "The modding guide works on the PSP's memory stick. On the PSP, open Settings › USB "
                      "Connection (no custom firmware needed); once the stick shows up here, press "
                      "“Mod this PSP…” again.")
            return
        panel._open_wizard()

    def _rebuilds_drained(self, items: list) -> None:
        """A run of rebuilds ended: one line in the notice bar under the pages, never a box that takes the focus
        (each row / game page shows its own result in place). Failures and notes are one "Details…" away; a plain
        success goes away on its own."""
        s = rebuild_summary(items)
        if s is None:
            return
        if s.failed:
            open_details = lambda: show_error(self, s.full, s.details, title=s.title)    # noqa: E731
        elif s.has_notes:
            open_details = lambda: show_info(self, s.title, s.full)                     # noqa: E731
        else:
            open_details = None
        self.rebuild_notice.show_notice("REBUILD", s.kind, s.line, "Details…" if open_details else "", open_details,
                                        hide_after=0 if open_details else REBUILD_NOTICE_MS)

    def _psp_nav(self) -> None:
        """The sidebar's PSP entry: a connection dot, the state line and a "3" count badge (live from the PSP page's
        model). Before the live model knows any card: the developer link's state, or how the PSP compared with the
        library at the last sync."""
        from pspurp.core import psp_link
        from .device_model import TRANSPORT_LABEL
        from .psp_hub import nav_state
        state, label, icon = self._link
        b = self.nav[2]
        m = self.psp_model
        p = self.psp.offline_pending
        t = self.device.transport()
        sub, dot, badge, tip = nav_state(m, TRANSPORT_LABEL[t] if t else "")
        if m.status.connection == "none" and not m.status.storage_closed and not m.changes and not m.syncing:
            if state not in ("", psp_link.NOT_CONNECTED):
                sub, badge, tip = label, "", label
            elif self.ctx.card is None and p is not None and p.known:
                # "87 to sync" once (sub-line), the badge just the number: both spelled out got the line cut
                sub, badge, tip = p.short(), (str(p.count) if p.count else ""), p.headline()
        b.set_dot(dot)
        b.set_sub(sub, icon)
        b.set_badge(badge, tip)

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
        self.automatch.stop()
        if getattr(self.ctx, "_pending", None) is not None:
            self.ctx.pending.close()
        self.game_updates.stop()
        link = getattr(self, "psp_link", None)
        if link is not None:
            link.stop()   # also takes back a "storage open" the PSP has not acted on yet
        super().closeEvent(e)

    # --- first-run guide ----------------------------------------------------
    def show_onboarding(self) -> None:
        from .onboarding import OnboardingDialog
        dlg = OnboardingDialog(self.ctx, self, resume=False)
        run_modal(dlg)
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

    def get_from_list(self, ref) -> None:
        """A list game that isn't in the library: show it in Discover, where it can be downloaded."""
        self.show_page(1)
        self.discover.show_itch_game(ref.itch_url, ref.title, ref.cover_url, ref.itch_game_id)

    def open_game_list(self, list_id: str) -> None:
        self.show_page(self.PAGE_LISTS)
        self.lists.select_list(list_id)

    def open_community_list(self, list_id: str) -> None:
        self.show_page(6)
        self.community.open_list(list_id)

    def search_itch(self, query: str) -> None:
        self.show_page(1)
        self.discover.search_itch(query)

    # --- actions ----------------------------------------------------------
    def add_game(self, paths: list[Path] | None = None) -> None:
        dlg = AddGameDialog(self.ctx, self, paths)
        run_modal(dlg)

    def open_game(self, game_id: str) -> None:
        if game_id not in self.ctx.library:
            return
        psp = next((r.size_bytes for r in self.psp_model.on_psp if r.game_id == game_id and r.size_bytes), None)
        dlg = GameDetailDialog(self.ctx, game_id, self, sync_state=self.library.model.sync_states.get(game_id),
                               psp_bytes=psp)
        dlg.sync_requested.connect(self._sync_from_detail)
        dlg.settings_requested.connect(self.open_settings)
        dlg.list_requested.connect(self.open_game_list)
        run_modal(dlg)

    def open_settings(self, section: str = "") -> None:
        """The Settings page, scrolled to one card when a section key is given ("translation", …)."""
        self.show_page(4)
        if section:
            self.settings.scroll_to(section)

    def _sync_games(self, ids: list) -> None:
        """Library selection → "Sync to PSP": the PSP page, syncing just those games when it can (otherwise the
        page says why: not connected, already up to date, …)."""
        from .psp_model import sync_games
        self.show_page(2)
        sync_games(self.psp_model, ids)

    def _saves_link_state(self) -> str:
        """For the Saves page: "usb" (the USB link: one click to USB drive mode), "wifi" (the WiFi link), ""."""
        from .device_model import T_USB_LINK, T_WIFI_LINK
        if self.ctx.card is not None:
            return ""
        t = self.device.transport()
        return "usb" if t == T_USB_LINK else "wifi" if t == T_WIFI_LINK else ""

    def _sync_on_psp_page(self, ids) -> None:
        """The card-watcher page's "Sync now" (after a repair) and Manage's "Update": the PSP page syncs, with
        its own ticks, instead of the old two-way dialog."""
        if ids:
            self._sync_games(list(ids))
        else:
            self._sync_from_detail()

    def _sync_from_detail(self) -> None:
        self.show_page(2)
        if self.psp_model.status.connection != "none" and not self.psp_model.syncing:
            self.psp_model.sync()

    def export(self) -> None:
        if not self.ctx.library.games():
            return
        run_modal(ExportDialog(self.ctx, self))

    def refresh_card_copies(self) -> None:
        """Start-up, in the background: card copies games need and lack (an AGS library after a repack format
        change) are made now, so the next sync does not wait for them (it would make them itself)."""
        from pspurp.core.sync import prepare_card_copies
        job = Job(prepare_card_copies, self.ctx.library, with_progress=False)
        job.failed.connect(lambda *_: None)
        job.start()
        self._card_copy_job = job

    def check_updates(self, manual: bool = False) -> None:
        if manual:   # also while the quiet start-up check runs: its answer is then shown
            self._update_manual = True
            self.settings.set_update_check_running(True)
        if self.update_job is not None:
            return
        self.update_job = Job(check_for_updates, with_progress=False)
        self.update_job.finished_ok.connect(guarded(self, self._updates_checked))
        self.update_job.failed.connect(guarded(self, lambda m, _d: self._updates_checked(UpdateCheck(error=m))))
        self.update_job.start()

    def _updates_checked(self, res) -> None:
        self.update_job = None
        manual, self._update_manual = self._update_manual, False
        self.settings.set_update_check_running(False)
        if not (manual or res.app or res.engine):
            return
        old = self._updates_dialog
        if old is not None:
            if old.job is not None:      # an engine download runs in it: keep that one in front
                old.raise_()
                old.activateWindow()
                return
            old.close()
            old.deleteLater()
        dlg = UpdatesDialog(self.ctx, res, self)
        dlg.setModal(False)
        dlg.show()
        self._updates_dialog = dlg

    # --- drops ------------------------------------------------------------
    def dragEnterEvent(self, e: QDragEnterEvent) -> None:  # noqa: N802
        if local_paths(e):
            e.acceptProposedAction()
            self._show_drop_overlay(True)

    def dragLeaveEvent(self, e) -> None:  # noqa: N802
        self._show_drop_overlay(False)

    def _show_drop_overlay(self, on: bool) -> None:
        ov = self.drop_overlay
        if on:
            ov.setGeometry(self.stack.rect())
            ov.style().unpolish(ov)            # the [overlay] look after a theme switch too
            ov.style().polish(ov)
            ov.raise_()
        ov.setVisible(on)

    def dropEvent(self, e: QDropEvent) -> None:  # noqa: N802
        self._show_drop_overlay(False)
        paths = local_paths(e)
        if paths:
            e.acceptProposedAction()
            self.show_page(0)
            QTimer.singleShot(0, lambda: self.add_game(paths))
