"""PROTOTYPE: the one PSP page (device page). Who the PSP is and how it's connected on top, then how it connects
and what fills its memory stick, then Changes / On the PSP / Activity as tabs. Details live behind "Details" and
the "More" menu; the defaults (USB link, Changes tab, Sync button) need no reading.

Design: claude-raw state/duo/0851959d/DESIGN-device.md. The Changes, On the PSP and Recent sections are the
existing PspHubPage's cards, moved in unchanged (the hub keeps rendering them); the rest is new.
Run the clickable demo: python -m pspurp.ui.device_page [state] [--light]
"""
from __future__ import annotations

import sys
import time
from typing import Optional

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter
from PySide6.QtWidgets import (QBoxLayout, QCheckBox, QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QLabel,
                               QMenu, QProgressBar, QPushButton, QStackedWidget, QTabBar, QToolButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from pspurp.core import human_size

from . import icons, theme
from .device_model import (DEMO_STATES, LOW_SPACE, T_NONE, T_READER, T_USB_DRIVE, T_USB_LINK, T_WIFI_LINK,
                           TRANSPORT_LABEL, U_GAMES, U_OTHER, U_SAVES, U_SYSTEM, USAGE_LABEL, DeviceModel,
                           FakeDeviceModel)
from .psp_hub import PspHubPage, StatusDot, ago, duration
from .psp_model import DONE, FAILED, NOT_CONNECTED, RUNNING, WAITING
from .widgets import (Card, Chip, VScrollArea, WrapLabel, button, edge_note, muted_label, primary_button,
                      section_label, title_label)

WIDE = 980          # at least this wide: Connection and Storage side by side


def link_button(text: str) -> QPushButton:
    """A quiet text link (the app's 'Modding guide…' / 'Fix…' style)."""
    b = QPushButton(text)
    b.setFlat(True)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setStyleSheet("QPushButton { border: none; padding: 0; color: palette(link); text-decoration: underline; "
                    "background: transparent; }")
    return b


def usage_color(kind: str) -> str:
    t = theme.tokens()
    return {U_GAMES: t.accent, U_SAVES: t.ok, U_OTHER: t.warn}.get(kind, t.border)


def rate_text(bps: float) -> str:
    return f"{bps / 1e6:.1f} MB/s" if bps >= 1e5 else f"{bps / 1e3:.0f} KB/s"


# ------------------------------------------------------------------------------------------------ storage
class UsageBar(QWidget):
    """The memory stick as one pixel bar: PSPURP games, PSPURP & players, saves, other content, then free. A
    sync preview adds its bytes after the used part (accent, hatched); 'full' turns that red."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(16)
        self.total = 0
        self.slices: list[tuple[str, int]] = []
        self.added = 0
        self.full = False

    def set_data(self, total: int, slices: list, added: int = 0, full: bool = False) -> None:
        self.total, self.slices, self.added, self.full = total, list(slices), added, full
        self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        t = theme.tokens()
        p = QPainter(self)
        theme.paint_frame(p, self.rect(), t.surface_alt, t.border, theme.SP["border"], shadow=False)
        r = QRectF(self.rect().adjusted(1, 1, -1, -1))
        if self.total > 0:
            w, x = r.width(), r.left()
            for kind, n in self.slices:
                sw = n * w / self.total
                if sw <= 0:
                    continue
                sw = max(3.0, sw)    # a few MB of saves still shows
                p.fillRect(QRectF(x, r.top(), sw, r.height()), QColor(usage_color(kind)))
                x += sw
                if sw >= 5:
                    p.fillRect(QRectF(x - 1, r.top(), 1, r.height()), QColor(t.surface))   # pixel gap between slices
            if self.added:
                aw = max(4.0, self.added * w / self.total)
                col = QColor(t.danger if self.full else t.accent)
                p.fillRect(QRectF(x, r.top(), min(aw, r.right() - x), r.height()), QBrush(col, Qt.BrushStyle.BDiagPattern))
        p.end()


class StorageCard(Card):
    """Free space with the breakdown, the sync preview and, when space runs low, the way to free some (#81)."""

    def __init__(self, dev: DeviceModel, parent: QWidget | None = None) -> None:
        super().__init__(parent, margin=theme.sp(4), spacing=theme.sp(2))
        self.dev = dev
        self.body.addWidget(section_label("Memory stick"))
        self.free = QLabel()
        self.free.setFont(theme.pixel_font(32))
        self.body.addWidget(self.free)
        self.bar = UsageBar()
        self.body.addWidget(self.bar)
        self.legend = QGridLayout()
        self.legend.setHorizontalSpacing(theme.sp(4))
        self.legend.setVerticalSpacing(theme.sp(1))
        self.body.addLayout(self.legend)
        self.after = muted_label("")
        self.body.addWidget(self.after)
        self.low = QWidget()
        lr = QHBoxLayout(self.low)
        lr.setContentsMargins(0, 0, 0, 0)
        self.low_note = edge_note("warn", "")
        lr.addWidget(self.low_note, 1)
        self.low_btn = button("Free up space…", "trash")
        self.low_btn.clicked.connect(self.open_other)
        lr.addWidget(self.low_btn, 0, Qt.AlignmentFlag.AlignTop)
        self.body.addWidget(self.low)
        self.as_of = muted_label("")
        self.body.addWidget(self.as_of)
        self.body.addStretch(1)
        dev.usage_changed.connect(self.render)
        dev.psp.status_changed.connect(self.render)
        dev.psp.changes_changed.connect(self.render)
        dev.psp.item_changed.connect(lambda _k: None)
        self.render()

    def _legend_item(self, kind: str, n: int, row: int, col: int) -> None:
        sw = QLabel()
        sw.setFixedSize(10, 10)
        t = theme.tokens()
        sw.setStyleSheet(f"background: {t.surface_alt}; border: 1px solid {t.text_muted};" if kind == "free" else
                         f"background: {usage_color(kind)}; border: none;")
        hold = QWidget()
        hl = QHBoxLayout(hold)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(theme.sp(2))
        hl.addWidget(sw)
        if kind == U_OTHER and self.dev.other:
            lb = link_button(f"{USAGE_LABEL[kind]}  {human_size(n)}")
            lb.setToolTip("What else is on the stick (ISOs, other homebrew, music…): see it, remove what you don't need")
            lb.clicked.connect(self.open_other)
        else:
            lb = QLabel(f"{USAGE_LABEL.get(kind, 'Free')}  " + human_size(n))
            if kind == U_GAMES:
                lb.setToolTip("Your games plus the PSPURP launcher, players and their files")
        hl.addWidget(lb)
        hl.addStretch(1)
        self.legend.addWidget(hold, row, col)

    def render(self) -> None:
        s, m = self.dev.psp.status, self.dev.psp
        while self.legend.count():
            w = self.legend.takeAt(0).widget()
            if w:
                w.deleteLater()
        known = bool(s.total_bytes)
        self.setVisible(known)
        if not known:
            return
        by: dict = {}
        for u in self.dev.usage:     # launcher / players count with the games: one PSPURP slice
            k = U_GAMES if u.kind == U_SYSTEM else u.kind
            by[k] = by.get(k, 0) + u.bytes
        slices = [(k, by[k]) for k in (U_GAMES, U_SAVES, U_OTHER) if by.get(k, 0) > 0]
        listed = sum(n for _k, n in slices)
        used = max(0, s.total_bytes - s.free_bytes)
        if used > listed:   # FAT overhead, files outside PSP/ the scan hasn't sized yet: counted as other
            slices = [(k, n + (used - listed if k == U_OTHER else 0)) for k, n in slices] if any(
                k == U_OTHER for k, _ in slices) else slices + [(U_OTHER, used - listed)]
        sel = [c for c in m.selected() if c.group != "removed" and not c.key.startswith("psprm:")]
        added = 0 if m.syncing else max(0, sum(c.net_bytes if c.net_bytes is not None else c.size_bytes for c in sel))
        full = added > s.free_bytes
        self.bar.set_data(s.total_bytes, slices, added, full)
        for i, (k, n) in enumerate(slices + [("free", s.free_bytes)]):
            self._legend_item(k, n, i // 2, i % 2)
        offline = s.connection == NOT_CONNECTED
        self.free.setText(f"{human_size(s.free_bytes)} free")
        self.free.setToolTip(f"of {human_size(s.total_bytes)}")
        self.free.setStyleSheet(f"color: {theme.tokens().danger if full else (theme.tokens().warn if s.free_bytes < LOW_SPACE * s.total_bytes else theme.tokens().text)};")
        self.after.setText(f"▨ The ticked changes add {human_size(added)}: {human_size(max(0, s.free_bytes - added))} "
                           "free afterwards." if added and not full else "")
        self.after.setVisible(bool(self.after.text()))
        other = sum(o.size_bytes for o in self.dev.other if not o.protected)
        low = full or s.free_bytes < LOW_SPACE * s.total_bytes
        self.low.setVisible(low and bool(other) and not offline)
        if full:
            self.low_note.label.setText(f"The ticked changes need {human_size(added - s.free_bytes)} more than is "
                                        f"free. {human_size(other)} on the stick isn't from PSPURP.")
        else:
            self.low_note.label.setText(f"Space is running low. {human_size(other)} on the stick isn't from PSPURP: "
                                        "see what it is and remove what you don't need.")
        self.as_of.setText(f"As of {ago(s.last_seen)} (PSP not connected)" if offline and s.last_seen else "")
        self.as_of.setVisible(bool(self.as_of.text()))

    def open_other(self) -> None:
        OtherContentDialog(self.dev, self).exec()


class OtherContentDialog(QDialog):
    """#81: everything on the stick PSPURP didn't put there, biggest first; tick and remove. Firmware / CFW
    files are listed but can't be ticked."""
    KIND = {"iso": "Game image", "homebrew": "Homebrew", "media": "Music / video / photos", "plugin": "Plugins",
            "savedata": "Saves", "other": "Other"}

    def __init__(self, dev: DeviceModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dev = dev
        self.setWindowTitle("Other content on the memory stick")
        self.resize(620, 460)
        lay = QVBoxLayout(self)
        lay.addWidget(WrapLabel("These weren't put there by PSPURP. Removing them frees space for your games; it "
                                "can't be undone, so copy anything you want to keep first."))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Item", "Kind", "Size", "Note"])
        self.tree.setRootIsDecorated(False)
        for o in sorted(dev.other, key=lambda o: -o.size_bytes):
            it = QTreeWidgetItem([o.label, self.KIND.get(o.kind, o.kind), human_size(o.size_bytes), o.note])
            it.setData(0, Qt.ItemDataRole.UserRole, o.path)
            it.setToolTip(0, o.path)
            if o.protected:
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                it.setForeground(0, QColor(theme.tokens().text_muted))
            else:
                it.setCheckState(0, Qt.CheckState.Unchecked)
            self.tree.addTopLevelItem(it)
        for c in range(4):
            self.tree.resizeColumnToContents(c)
        self.tree.itemChanged.connect(lambda *_: self._sum())
        lay.addWidget(self.tree, 1)
        self.total = muted_label("")
        lay.addWidget(self.total)
        bb = QDialogButtonBox()
        self.copy_btn = button("Copy to PC first…", "download")
        bb.addButton(self.copy_btn, QDialogButtonBox.ButtonRole.ActionRole)
        self.rm_btn = button("Remove", "trash", kind="Danger")
        self.rm_btn.clicked.connect(self._remove)
        bb.addButton(self.rm_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self._sum()

    def picked(self) -> list[str]:
        out = []
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            if it.checkState(0) == Qt.CheckState.Checked:
                out.append(it.data(0, Qt.ItemDataRole.UserRole))
        return out

    def _sum(self) -> None:
        p = set(self.picked())
        n = sum(o.size_bytes for o in self.dev.other if o.path in p)
        self.total.setText(f"{len(p)} ticked · frees {human_size(n)}" if p else "Tick what you want to remove.")
        self.rm_btn.setEnabled(bool(p))
        self.copy_btn.setEnabled(bool(p))

    def _remove(self) -> None:
        self.dev.remove_other(self.picked())
        self.accept()


# ------------------------------------------------------------------------------------------------ connection
class RadioDot(QWidget):
    """A square pixel dot: the state colour when this way is in use, the muted colour otherwise (a hollow frame
    read as an unticked checkbox next to the WiFi switch)."""
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(10, 10)
        self.on, self.kind = False, "neutral"

    def set(self, on: bool, kind: str) -> None:
        self.on, self.kind = on, kind
        self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        from .psp_hub import dot_color
        p = QPainter(self)
        p.fillRect(self.rect() if self.on else self.rect().adjusted(2, 2, -2, -2), QColor(dot_color(self.kind)))
        p.end()


class ConnRow(QWidget):
    """One way to connect: dot (active / available / off), name, one line of state, its action."""
    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConnRow")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(theme.sp(2), theme.sp(2), theme.sp(2), theme.sp(2))
        lay.setSpacing(theme.sp(3))
        col = QVBoxLayout()
        col.setSpacing(0)
        top = QHBoxLayout()
        top.setSpacing(theme.sp(2))
        self.dot = RadioDot()
        top.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.name = QLabel(name)
        self.name.setStyleSheet("font-weight: 600;")
        top.addWidget(self.name)
        self.badge = Chip("", "neutral")
        top.addWidget(self.badge)
        top.addStretch(1)
        col.addLayout(top)
        self.line = muted_label("")
        self.line.setContentsMargins(10 + theme.sp(2), 0, 0, 0)
        col.addWidget(self.line)
        lay.addLayout(col, 1)
        self.action_host = QHBoxLayout()
        lay.addLayout(self.action_host)

    def set(self, active: bool, line: str, badge: str = "", badge_kind: str = "neutral", dot: str = "") -> None:
        self.dot.set(active, dot or ("ok" if active else "neutral"))
        self.line.setText(line)
        self.badge.set(badge, badge_kind)
        self.badge.setVisible(bool(badge))
        t = theme.tokens()
        self.setStyleSheet(f"QWidget#ConnRow {{ background: {t.sel if active else 'transparent'}; "
                           f"border: 1px solid {t.edge if active else 'transparent'}; }}")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)


class ConnectionCard(Card):
    """The three ways the PSP connects, the active one highlighted, each with its one action. USB link is the
    default (fastest for many small files, the PSP stays usable); WiFi takes over when the cable is out; USB drive
    is for big copies, repairs and other tools."""

    def __init__(self, dev: DeviceModel, parent: QWidget | None = None) -> None:
        super().__init__(parent, margin=theme.sp(4), spacing=theme.sp(1))
        self.dev = dev
        self.body.addWidget(section_label("Connection"))
        self.usb = ConnRow("USB link")
        self.wifi = ConnRow("WiFi link")
        self.drive = ConnRow("USB drive")
        for r in (self.usb, self.wifi, self.drive):
            self.body.addWidget(r)
        self.wifi_box = QCheckBox("On")
        self.wifi_box.setToolTip("Let this PSP connect over WiFi (the laptop's PSPLINK hotspot) when the cable is out")
        self.wifi_box.toggled.connect(lambda on: self.dev.set_wifi(on))
        self.wifi.action_host.addWidget(self.wifi_box)
        self.drive_btn = button("Open as USB drive", "card")
        self.drive_btn.setToolTip("The PSP shows its memory stick to this PC: for big copies, repairs and other tools. "
                                  "Games and the launcher pause meanwhile.")
        self.drive_btn.clicked.connect(lambda: self.dev.act("usb_drive"))
        self.back_btn = button("Back to link", "sync")
        self.back_btn.clicked.connect(lambda: self.dev.act("back_to_link"))
        self.drive.action_host.addWidget(self.drive_btn)
        self.drive.action_host.addWidget(self.back_btn)
        self.why = link_button("Which one should I use?")
        self.why.clicked.connect(self._toggle_why)
        self.body.addWidget(self.why, 0, Qt.AlignmentFlag.AlignLeft)
        self.why_text = muted_label(
            "USB link (default): plug in the cable and leave the PSP in PSPURP; syncs run in the background and the "
            "PSP stays usable. WiFi link: the same without the cable, slower (about a third). USB drive: the PSP "
            "pauses and shows its memory stick like a USB stick; fastest for a few big files, also for repairs.")
        self.why_text.setVisible(False)
        self.body.addWidget(self.why_text)
        self.body.addStretch(1)
        dev.link_changed.connect(self.render)
        dev.psp.status_changed.connect(self.render)
        dev.psp.sync_changed.connect(self.render)
        self.render()

    def _toggle_why(self) -> None:
        self.why_text.setVisible(not self.why_text.isVisible())

    def render(self) -> None:
        L, s = self.dev.link, self.dev.psp.status
        t = L.transport
        speed = (f" · {rate_text(L.rate_bps)}" if self.dev.psp.syncing else f" · last sync {rate_text(L.rate_bps)}") \
            if L.rate_bps else ""
        since = f" · since {time.strftime('%H:%M', time.localtime(L.since))}" if L.since and t else ""
        self.usb.set(t == T_USB_LINK, ("Connected" + speed + since) if t == T_USB_LINK else
                     "Plug in the cable with PSPURP open on the PSP", "Default", "accent")
        wifi_line = {True: "Used when the cable is out", False: "Off for this PSP", None: "Set up when the PSP is connected"}[L.wifi_enabled]
        if t == T_WIFI_LINK:
            wifi_line = "Connected" + speed + (f" · {L.address}" if L.address else "")
        elif L.wifi_pending:
            wifi_line += " (applies at the next sync)"
        self.wifi.set(t == T_WIFI_LINK, wifi_line)
        self.wifi_box.blockSignals(True)
        self.wifi_box.setChecked(bool(L.wifi_enabled))
        self.wifi_box.blockSignals(False)
        self.wifi_box.setEnabled(L.wifi_enabled is not None)
        drive_line = ("Open" + (f" · {s.card_folder}" if s.card_folder else "") if t in (T_USB_DRIVE, T_READER) else
                      "For big copies and repairs; the PSP pauses meanwhile")
        self.drive.set(t in (T_USB_DRIVE, T_READER), drive_line)
        self.drive.name.setText("Card reader" if t == T_READER else "USB drive")
        self.drive_btn.setVisible(self.dev.can("usb_drive"))
        self.back_btn.setVisible(self.dev.can("back_to_link"))


# ------------------------------------------------------------------------------------------------ hero
class DeviceHero(Card):
    """Who the PSP is, how it's connected, the few facts that matter (battery, firmware, what's running) as chips,
    its actions (one visible, the rest under More) and Details on demand."""

    def __init__(self, dev: DeviceModel, hub: PspHubPage, parent: QWidget | None = None) -> None:
        super().__init__(parent, margin=theme.sp(4), spacing=theme.sp(2))
        self.dev, self.hub = dev, hub
        top = QHBoxLayout()
        top.setSpacing(theme.sp(4))
        self.icon = QLabel()
        self.icon.setFixedSize(48, 48)
        top.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(theme.sp(1))
        self.name = QLabel()
        self.name.setObjectName("SectionTitle")
        col.addWidget(self.name)
        srow = QHBoxLayout()
        srow.setSpacing(theme.sp(2))
        self.dot = StatusDot("neutral", 10)
        srow.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.state = QLabel()
        self.state.setStyleSheet("font-weight: 600;")
        srow.addWidget(self.state)
        self.state2 = QLabel()
        self.state2.setObjectName("Muted")
        srow.addWidget(self.state2, 1)
        col.addLayout(srow)
        top.addLayout(col, 1)
        self.primary = primary_button("", "card")
        self.primary.clicked.connect(self._primary)
        top.addWidget(self.primary, 0, Qt.AlignmentFlag.AlignTop)
        self.more = QToolButton()
        self.more.setText("More")
        self.more.setIcon(icons.icon("psp", 18))
        self.more.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more.setCursor(Qt.CursorShape.PointingHandCursor)
        self.menu = QMenu(self.more)
        self.menu.aboutToShow.connect(self._fill_menu)
        self.more.setMenu(self.menu)
        top.addWidget(self.more, 0, Qt.AlignmentFlag.AlignTop)
        self.body.addLayout(top)
        # chips: battery, firmware/CFW, running, card
        chips = QHBoxLayout()
        chips.setSpacing(theme.sp(2))
        chips.setContentsMargins(48 + theme.sp(4), 0, 0, 0)
        self.c_batt, self.c_fw, self.c_run, self.c_busy = Chip(), Chip(), Chip(), Chip()
        for c in (self.c_batt, self.c_fw, self.c_run, self.c_busy):
            chips.addWidget(c)
        self.details_btn = link_button("Details")
        self.details_btn.clicked.connect(self._toggle_details)
        chips.addSpacing(theme.sp(2))
        chips.addWidget(self.details_btn)
        chips.addStretch(1)
        self.body.addLayout(chips)
        # never connected: how to connect (the hub's card, moved here)
        self.howto = hub.howto
        self.body.addWidget(self.howto)
        # the hub's notes that need the user (clock, card health, no link yet): right under the facts
        self.notes = QVBoxLayout()
        self.notes.setSpacing(theme.sp(1))
        self.notes.setContentsMargins(48 + theme.sp(4), 0, 0, 0)
        for w in (hub.no_link_note, hub.health_row, hub.zone_note, hub.clock_notice):
            self.notes.addWidget(w)
        self.body.addLayout(self.notes)
        # details on demand
        self.details = QWidget()
        dl = QVBoxLayout(self.details)
        dl.setContentsMargins(48 + theme.sp(4), theme.sp(1), 0, 0)
        dl.setSpacing(theme.sp(2))
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(theme.sp(6))
        self.grid.setVerticalSpacing(theme.sp(1))
        dl.addLayout(self.grid)
        dl.addWidget(hub.clock_row)
        dl.addWidget(hub.install_row)
        lr = QHBoxLayout()
        lr.setSpacing(theme.sp(6))
        self.guide = link_button("Modding guide…")
        self.guide.setToolTip("What your PSP runs and what each modding step does")
        lr.addWidget(self.guide)
        self.copy = link_button("Copy details")
        self.copy.clicked.connect(self._copy)
        lr.addWidget(self.copy)
        lr.addStretch(1)
        dl.addLayout(lr)
        self.details.setVisible(False)
        self.body.addWidget(self.details)
        for sig in (dev.device_changed, dev.link_changed, dev.psp.status_changed, dev.log_changed):
            sig.connect(self.render)
        self.render()

    def _toggle_details(self) -> None:
        self.details.setVisible(not self.details.isVisible())
        self.render()

    def _rows(self) -> list[tuple[str, str]]:
        i, L, s = self.dev.info, self.dev.link, self.dev.psp.status
        perm = {True: "permanent", False: "not permanent", None: "permanence unknown"}[i.cfw_permanent]
        return [("Model", f"{i.model} · {i.ram_mb} MB RAM" if i.model else "Unknown"),
                ("Firmware", f"{i.firmware}" + (f" · {i.cfw} ({perm}{', ' + i.cfw_how if i.cfw_how else ''})" if i.cfw else "")),
                ("Memory stick", f"“{s.card_label or i.card_label}” · id {i.card_id}" if i.card_id else "—"),
                ("Connection", f"{TRANSPORT_LABEL[L.transport]}" + (f" · {L.address}" if L.address else "")),
                ("PSPURP on the PSP", f"launcher {i.launcher_version} · menu {i.menu_version} · link {i.link_version}"
                 if i.launcher_version else "—"),
                ("Installed in", i.install_where or "—"),
                ("Last report", ago(i.reported) or "—")]

    def _copy(self) -> None:
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText("\n".join(f"{k}: {v}" for k, v in self._rows()))

    def render(self) -> None:
        d, s, L = self.dev, self.dev.psp.status, self.dev.link
        t = theme.tokens()
        connected = L.transport != T_NONE
        never = not s.ever_connected and not connected
        self.icon.setPixmap(icons.pixmap("psp", 48, t.accent if connected else t.text_muted))
        self.name.setText(d.info.model or ("Your PSP" if not never else "No PSP yet"))
        if connected:
            self.state.setText(f"Connected · {TRANSPORT_LABEL[L.transport]}")
            self.dot.set_kind("ok")
            self.state2.setText(f"·  memory stick “{s.card_label}”" if s.card_label else "")
        elif s.storage_closed:
            self.state.setText("Plugged in")
            self.dot.set_kind("warn")
            self.state2.setText("·  open PSPURP on the PSP to connect")
        else:
            self.state.setText("Not connected")
            self.dot.set_kind("neutral")
            self.state2.setText(f"·  last seen {ago(s.last_seen)}" if s.last_seen else
                                "·  PSPURP finds it by itself a few seconds after you plug it in")
        if d.psp.error:
            self.dot.set_kind("danger")
        # chips (one style per meaning: ok/warn = a state, neutral = a fact)
        if s.battery is not None and connected:
            low = s.battery <= 15 and not s.charging
            self.c_batt.set(f"Battery {s.battery}%" + (" · charging" if s.charging else ""), "warn" if low else "neutral")
        self.c_batt.setVisible(s.battery is not None and connected)
        fw = d.info.firmware and f"FW {d.info.firmware}" + (f" · {d.info.cfw}" if d.info.cfw else "")
        self.c_fw.set(fw or "", "neutral" if d.info.cfw_permanent is not False else "warn")
        self.c_fw.setToolTip("Custom firmware is permanent" if d.info.cfw_permanent else
                             "Custom firmware has to be started after every boot" if d.info.cfw_permanent is False else "")
        self.c_fw.setVisible(bool(fw) and not never)
        self.c_run.set(f"Playing {s.running}" if s.running else "In the launcher", "accent" if s.running else "neutral")
        self.c_run.setVisible(connected and L.transport != T_USB_DRIVE and L.transport != T_READER)
        self.c_busy.set(d.busy_action, "info")
        self.c_busy.setVisible(bool(d.busy_action))
        self.details_btn.setVisible(not never)
        self.details_btn.setText("Hide details" if self.details.isVisible() else "Details")
        self.howto.setVisible(never)
        # the one visible action: whatever moves the user on from this state
        if L.transport == T_USB_DRIVE:
            self.primary.setText("Eject")
            self.primary.setIcon(icons.icon("eject", 18, t.accent_text))
            self.primary.setToolTip("Close the memory stick and go back to the USB link")
            self.primary.setVisible(True)
        elif L.transport == T_READER:
            self.primary.setText("Eject")
            self.primary.setVisible(True)
        else:
            self.primary.setVisible(False)
        self.more.setVisible(connected)
        if self.details.isVisible():
            while self.grid.count():
                w = self.grid.takeAt(0).widget()
                if w:
                    w.deleteLater()
            rows = self._rows()
            half = (len(rows) + 1) // 2
            for i, (k, v) in enumerate(rows):
                r, c = i % half, 2 * (i // half)
                kl = QLabel(k)
                kl.setObjectName("Muted")
                vl = WrapLabel(v)
                vl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                self.grid.addWidget(kl, r, c, Qt.AlignmentFlag.AlignTop)
                self.grid.addWidget(vl, r, c + 1, Qt.AlignmentFlag.AlignTop)
            self.grid.setColumnStretch(1, 1)
            self.grid.setColumnStretch(3, 1)

    def _primary(self) -> None:
        self.dev.act("eject" if self.dev.link.transport == T_READER else "back_to_link")

    def _fill_menu(self) -> None:
        m, d = self.menu, self.dev
        m.clear()
        launch = m.addMenu("Start a game")
        for r in sorted(d.psp.on_psp, key=lambda r: r.title.lower()):
            a = launch.addAction(r.title)
            a.triggered.connect(lambda _c=False, t=r.title: d.act("launch", t))
        launch.setEnabled(d.can("launch") and bool(d.psp.on_psp))
        for key, text in (("quit", "Quit the game"), ("screenshot", "Take a screenshot"),
                          ("restart", "Restart PSPURP on the PSP")):
            a = m.addAction(text)
            a.setEnabled(d.can(key))
            a.triggered.connect(lambda _c=False, k=key: d.act(k))
        m.addSeparator()
        for key, text in (("usb_drive", "Open as USB drive"), ("check", "Check the memory stick"),
                          ("fix_clock", "Set the PSP clock to this PC's time")):
            a = m.addAction(text)
            a.setEnabled(d.can(key))
            a.triggered.connect(lambda _c=False, k=key: d.act(k))


# ------------------------------------------------------------------------------------------------ transfer
class TransferPanel(Card):
    """While a sync runs: one overall bar, files and MB, speed, time left, the current file, Stop. Stand-in with
    the API of agent 136f86dd's ui/sync_progress.SyncProgressPanel (set_stats / set_message / show_outcome /
    cancel_requested); swapped for it once that lands."""
    cancel_requested = Signal()

    def __init__(self, dev: DeviceModel, parent: QWidget | None = None) -> None:
        super().__init__(parent, margin=theme.sp(4), spacing=theme.sp(2))
        self.dev = dev
        head = QHBoxLayout()
        head.addWidget(section_label("Syncing"), 0, Qt.AlignmentFlag.AlignVCenter)
        self.count = QLabel()
        self.count.setFont(theme.pixel_font())
        head.addWidget(self.count, 1, Qt.AlignmentFlag.AlignVCenter)
        self.stop = button("Stop")
        self.stop.setToolTip("Stop after the file being copied; what's done stays done")
        self.stop.clicked.connect(dev.psp.cancel)
        head.addWidget(self.stop)
        self.body.addLayout(head)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(12)
        self.body.addWidget(self.bar)
        self.line = QLabel()
        self.body.addWidget(self.line)
        self.cur = muted_label("")
        self.body.addWidget(self.cur)
        self.keep = muted_label("Keep the PSP connected. You can keep using PSPURP meanwhile.")
        self.body.addWidget(self.keep)
        p = dev.psp
        p.sync_changed.connect(self.render)
        p.item_changed.connect(lambda _k: self.render())
        self.render()

    def render(self) -> None:
        p = self.dev.psp
        self.setVisible(p.syncing)
        if not p.syncing:
            return
        active = [c for c in p.changes if c.state in (WAITING, RUNNING, DONE, FAILED)]
        total = sum(c.size_bytes for c in active) or 1
        done_b = sum(c.size_bytes * (1.0 if c.state in (DONE, FAILED) else c.progress if c.state == RUNNING else 0)
                     for c in active)
        done_n = sum(1 for c in active if c.state in (DONE, FAILED))
        rate = self.dev.link.rate_bps or 1.5e6
        self.bar.setValue(int(1000 * done_b / total))
        running = any(c.state == RUNNING for c in active)
        self.count.setText(f"{min(done_n + running, len(active))} of {len(active)}")
        self.line.setText(f"{human_size(int(done_b))} of {human_size(total)}  ·  {rate_text(rate)}  ·  "
                          f"{duration((total - done_b) / rate)} left")
        cur = next((c for c in active if c.state == RUNNING), None)
        self.cur.setText(f"Now: {cur.title} — {cur.message or 'Copying…'}" if cur else "Starting…")
        failed = [c.title for c in active if c.state == FAILED]
        if failed:
            self.cur.setText(self.cur.text() + f"   ·   failed so far: {', '.join(failed)}")


# ------------------------------------------------------------------------------------------------ activity
class ActivityView(QWidget):
    """Recent syncs (the hub's card) + the link log: plain sentences, newest first; technical lines on demand."""

    def __init__(self, dev: DeviceModel, hub: PspHubPage, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dev = dev
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(theme.PAGE_GAP)
        lay.addWidget(hub.recent_card)
        self.card = Card(margin=theme.sp(4), spacing=theme.sp(1))
        head = QHBoxLayout()
        head.setSpacing(theme.sp(4))
        head.addWidget(section_label("Link log"), 0, Qt.AlignmentFlag.AlignVCenter)
        head.addStretch(1)
        self.problems = QCheckBox("Problems only")
        self.problems.toggled.connect(lambda _c: self.render())
        head.addWidget(self.problems)
        self.tech = QCheckBox("Technical details")
        self.tech.toggled.connect(lambda _c: self.render())
        head.addWidget(self.tech)
        self.copy = button("Copy log")
        self.copy.clicked.connect(self._copy)
        head.addWidget(self.copy)
        self.card.body.addLayout(head)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(theme.sp(1))
        self.card.body.addLayout(self.rows)
        lay.addWidget(self.card)
        lay.addStretch(1)
        dev.log_changed.connect(self.render)
        self.render()

    def entries(self):
        es = sorted(self.dev.log, key=lambda e: -e.when)
        if self.problems.isChecked():
            es = [e for e in es if e.level in ("warn", "error")]
        return es

    def _copy(self) -> None:
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText("\n".join(
            f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(e.when))} {e.level} {e.text} | {e.detail}"
            for e in sorted(self.dev.log, key=lambda e: e.when)))

    def render(self) -> None:
        while self.rows.count():
            w = self.rows.takeAt(0).widget()
            if w:
                w.deleteLater()
        es = self.entries()
        if not es:
            self.rows.addWidget(muted_label("Nothing yet." if not self.problems.isChecked() else "No problems."))
        kind = {"ok": "ok", "warn": "warn", "error": "danger", "info": "info"}
        for e in es[:200]:
            text = f"{e.text}   ·   {ago(e.when)}"
            if self.tech.isChecked() and e.detail:
                text += f"\n{e.detail}"
            n = edge_note(kind.get(e.level, "info"), text, muted=e.level == "info")
            self.rows.addWidget(n)


# ------------------------------------------------------------------------------------------------ page
class TwoUp(QWidget):
    """Two cards side by side when there is room, stacked otherwise."""
    def __init__(self, a: QWidget, b: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.lay = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(theme.GRID_GAP)
        self.lay.addWidget(a, 1)
        self.lay.addWidget(b, 1)

    def resizeEvent(self, e) -> None:  # noqa: N802
        want = QBoxLayout.Direction.LeftToRight if e.size().width() >= WIDE - 2 * theme.sp(6) else QBoxLayout.Direction.TopToBottom
        if self.lay.direction() != want:
            self.lay.setDirection(want)
        super().resizeEvent(e)


class DevicePage(QWidget):
    """The PSP page: hero, sync progress, connection + memory stick, then Changes / On the PSP / Activity."""

    def __init__(self, dev: DeviceModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dev = dev
        self.hub = PspHubPage(dev.psp, self)   # renders the moved cards; a hidden child (dies with the page)
        self.hub.hide()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        content = QWidget()
        lay = QVBoxLayout(content)
        lay.setContentsMargins(*theme.PAGE_MARGINS)
        lay.setSpacing(theme.PAGE_GAP)
        self.scroll = VScrollArea(content)
        outer.addWidget(self.scroll)
        head = QHBoxLayout()
        head.addWidget(title_label("PSP"), 1, Qt.AlignmentFlag.AlignBottom)
        head.addWidget(self.hub.auto, 0, Qt.AlignmentFlag.AlignBottom)
        lay.addLayout(head)
        self.hero = DeviceHero(dev, self.hub)
        lay.addWidget(self.hero)
        self.transfer = TransferPanel(dev)
        lay.addWidget(self.transfer)
        self.conn = ConnectionCard(dev)
        self.storage = StorageCard(dev)
        self.two = TwoUp(self.conn, self.storage)
        lay.addWidget(self.two)
        self.tabs = QTabBar()
        self.tabs.setDrawBase(False)
        self.tabs.setExpanding(False)
        for t in ("Changes", "On the PSP", "Activity"):
            self.tabs.addTab(t)
        lay.addWidget(self.tabs)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.hub.changes_card)
        self.stack.addWidget(self.hub.psp_card)
        self.activity = ActivityView(dev, self.hub)
        self.stack.addWidget(self.activity)
        self.tabs.currentChanged.connect(self.stack.setCurrentIndex)
        # the transfer card owns progress + Stop while a sync runs: the Changes card's own lead line / Stop step
        # aside (M4 removes them from the card itself)
        hub_lead = self.hub._render_lead

        def lead() -> None:
            hub_lead()
            if dev.psp.syncing:
                self.hub.stop_btn.hide()
                self.hub.lead.hide()
        self.hub._render_lead = lead
        lead()
        lay.addWidget(self.stack)
        lay.addStretch(1)
        p = dev.psp
        for sig in (p.changes_changed, p.on_psp_changed, p.status_changed, dev.log_changed, p.sync_changed):
            sig.connect(self._render_tabs)
        self._render_tabs()

    def _render_tabs(self) -> None:
        p = self.dev.psp
        n = len(p.selected())
        self.tabs.setTabText(0, f"Changes  {n}" if n else "Changes")
        self.tabs.setTabText(1, f"On the PSP  {len(p.on_psp)}" if p.on_psp else "On the PSP")
        bad = sum(1 for e in self.dev.log if e.level == "error" and time.time() - e.when < 86400)
        self.tabs.setTabText(2, f"Activity  !" if bad else "Activity")
        never = not p.status.ever_connected and p.status.connection == NOT_CONNECTED
        self.tabs.setVisible(not never)
        self.stack.setVisible(not never)


# ------------------------------------------------------------------------------------------------ demo
class DemoWindow(QWidget):
    """The clickable prototype: the page plus a strip to jump between states."""
    def __init__(self, state: str = "usb-link") -> None:
        super().__init__()
        self.setWindowTitle("PSPURP — device page prototype")
        self.dev = FakeDeviceModel(state)
        self.dev.psp.timer.setInterval(500)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        bar = QHBoxLayout()
        bar.setContentsMargins(theme.sp(2), theme.sp(1), theme.sp(2), theme.sp(1))
        bar.addWidget(muted_label("Prototype state:"))
        for s in DEMO_STATES:
            b = QPushButton(s)
            b.setFlat(True)
            b.clicked.connect(lambda _c=False, s=s: self.dev.set_state(s))
            bar.addWidget(b)
        bar.addStretch(1)
        lay.addLayout(bar)
        self.page = DevicePage(self.dev)
        lay.addWidget(self.page, 1)
        self.resize(1180, 860)


def main(argv: list[str]) -> int:
    from PySide6.QtWidgets import QApplication
    app = QApplication(argv[:1])
    theme.apply(app, dark="--light" not in argv)
    state = next((a for a in argv[1:] if a in DEMO_STATES), "usb-link")
    w = DemoWindow(state)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
