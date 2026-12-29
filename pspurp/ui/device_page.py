"""PROTOTYPE: the one PSP page (device page). Who the PSP is and how it's connected on top, then how it connects
and what fills its memory stick, then Changes / On the PSP / Activity as tabs. Details live behind "Details" and
the "More" menu; the defaults (USB link, Changes tab, Sync button) need no reading.

The Changes, On the PSP and Recent sections are the
existing PspHubPage's cards, moved in unchanged (the hub keeps rendering them); the rest is new.
Run the clickable demo: python -m pspurp.ui.device_page [state] [--light]
"""
from __future__ import annotations

import re
import sys
import time

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter
from PySide6.QtWidgets import (QBoxLayout, QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout,
                               QLabel, QMenu, QPushButton, QSizePolicy, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from pspurp.core import human_size

from . import icons, theme, theme_tokens
from .device_model import (DEMO_STATES, LOW_SPACE, T_NONE, T_READER, T_USB_DRIVE, T_USB_LINK, T_WIFI_LINK,
                           TRANSPORT_LABEL, U_GAMES, U_OTHER, U_SAVES, U_SYSTEM, USAGE_LABEL, DeviceModel,
                           FakeDeviceModel)
from .psp_hub import PspHubPage, StatusDot, ago, sync_space
from .psp_model import NOT_CONNECTED, tick_rows
from .widgets import (Card, Chip, VScrollArea, WrapLabel, button, cancel_button, chip_colors, dialog_footer,
                      dialog_header, dialog_layout, edge_note, flash_text, keep_min_height, muted_label,
                      primary_button, run_modal, section_label)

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


def link_on_this_pc() -> bool:
    """The USB / WiFi link's PC side (core/link_relay) runs on Linux only for now: elsewhere the PSP connects as a
    USB drive."""
    from pspurp.core import link_relay
    return link_relay.LINUX


def text2() -> str:
    """THEME's second text colour: facts that must stay readable (chips, sublines), brighter than dim."""
    return (theme_tokens.DARK if theme.tokens().dark else theme_tokens.LIGHT)["text2"]


def bold_label(text: str = "") -> QLabel:
    """A bold UI-font label. Bold comes from the pixel font's own bold cut: a stylesheet font-weight on the pixel
    font is drawn as a faux bold that reads as italic."""
    lb = QLabel(text)
    lb.setFont(theme.pixel_font(16, bold=True))
    return lb


class FactChip(Chip):
    """A chip whose neutral kind (a plain fact: battery, firmware) uses text2 instead of the dim text colour."""

    def set_kind(self, kind: str) -> None:
        if kind != "neutral":
            return super().set_kind(kind)
        self.kind = kind
        self.setObjectName("Badge")
        _fg, bg = chip_colors(kind)
        fg = text2()
        self.setStyleSheet(f"QLabel {{ color: {fg}; background: {bg}; border: 1px solid {theme._mix(fg, bg, 0.5)}; "
                           "padding: 3px 7px; }")


def swatch(kind: str) -> QWidget:
    """A legend square: the slice colour, hollow for free, hatched accent for the ticked changes."""
    t = theme.tokens()

    class _Sw(QWidget):
        def paintEvent(self, _e) -> None:  # noqa: N802
            p = QPainter(self)
            if kind == "free":
                p.fillRect(self.rect(), QColor(t.text_muted))
                p.fillRect(self.rect().adjusted(1, 1, -1, -1), QColor(t.surface_alt))
            elif kind in ("pending", "pending-full"):
                p.fillRect(self.rect(), QColor(t.surface_alt))
                col = QColor(t.danger if kind == "pending-full" else t.accent)
                p.fillRect(self.rect(), QBrush(col, Qt.BrushStyle.BDiagPattern))
                p.setPen(col)
                p.drawRect(self.rect().adjusted(0, 0, -1, -1))
            else:
                p.fillRect(self.rect(), QColor(usage_color(kind)))
            p.end()
    sw = _Sw()
    sw.setFixedSize(10, 10)
    return sw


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
                sw = max(4.0, sw)    # a few MB of saves still shows
                p.fillRect(QRectF(x, r.top(), sw, r.height()), QColor(usage_color(kind)))
                x += sw
                if sw >= 6:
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
        head = QHBoxLayout()
        head.setSpacing(theme.sp(3))
        self.free = QLabel()
        self.free.setFont(theme.pixel_font(32))
        head.addWidget(self.free, 0, Qt.AlignmentFlag.AlignBaseline)
        self.after_head = QLabel()          # "·  664 MB after sync": the number that decides whether it fits
        self.after_head.setFont(theme.pixel_font(16))
        head.addWidget(self.after_head, 0, Qt.AlignmentFlag.AlignBaseline)
        head.addStretch(1)
        self.body.addLayout(head)
        self.bar = UsageBar()
        self.body.addWidget(self.bar)
        self.legend = QGridLayout()
        self.legend.setHorizontalSpacing(theme.sp(4))
        self.legend.setVerticalSpacing(theme.sp(1))
        self.body.addLayout(self.legend)
        self.review = QWidget()                 # #81 at any fill level: what else is on the stick
        rr = QHBoxLayout(self.review)
        rr.setContentsMargins(0, theme.sp(1), 0, 0)
        rr.setSpacing(theme.sp(3))
        self.review_btn = button("Review…", "search")
        self.review_btn.setToolTip("What else is on the stick (ISOs, other homebrew, music…): see it, remove what "
                                   "you don't need")
        self.review_btn.clicked.connect(self.open_other)
        rr.addWidget(self.review_btn)
        self.review_note = muted_label("")
        rr.addWidget(self.review_note, 1)
        self.body.addWidget(self.review)
        self.low = QWidget()
        lr = QHBoxLayout(self.low)
        lr.setContentsMargins(0, 0, 0, 0)
        self.low_note = edge_note("warn", "")
        lr.addWidget(self.low_note, 1)
        self.low_btn = button("Make room on the stick…", "trash")   # "Free up space" is the PC library's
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

    LEGEND = {"free": "Free", "pending": "To sync", "pending-full": "To sync (doesn't fit)", "removing": "To remove"}

    def _legend_item(self, kind: str, n: int, row: int, col: int) -> None:
        hold = QWidget()
        hl = QHBoxLayout(hold)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(theme.sp(2))
        hl.addWidget(swatch(kind), 0, Qt.AlignmentFlag.AlignVCenter)
        lb = QLabel(f"{USAGE_LABEL.get(kind) or self.LEGEND[kind]}  "
                    + ("+" if kind.startswith("pending") else "−" if kind == "removing" else "") + human_size(n))
        if kind == U_GAMES:
            lb.setToolTip("Your games plus the PSPURP launcher, players and their files")
        elif kind.startswith("pending"):
            lb.setToolTip("What the ticked changes add (hatched in the bar)")
        elif kind == "removing":
            lb.setToolTip("What the ticked removals free; they run first in the sync")
        hl.addWidget(lb, 0, Qt.AlignmentFlag.AlignVCenter)
        hl.addStretch(1)
        self.legend.addWidget(hold, row, col)

    def render(self) -> None:
        s, m = self.dev.psp.status, self.dev.psp
        while self.legend.count():
            w = self.legend.takeAt(0).widget()
            if w:
                w.hide()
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
        added, headroom, freed = (0, 0, 0) if m.syncing else sync_space(m)
        room = s.free_bytes + freed               # removals run first in a sync (core/sync): their room counts
        need = added + headroom                   # the biggest file sits next to its old version while it is written
        full = need > room
        self.bar.set_data(s.total_bytes, slices, added, full)
        items = slices + [("free", s.free_bytes)] + ([("pending-full" if full else "pending", added)] if added else []) \
            + ([("removing", freed)] if freed else [])
        for i, (k, n) in enumerate(items):
            self._legend_item(k, n, i // 3, i % 3)
        offline = s.connection == NOT_CONNECTED
        t = theme.tokens()
        low_now = s.free_bytes < LOW_SPACE * s.total_bytes
        self.free.setText(f"{human_size(s.free_bytes)} free")
        self.free.setToolTip(f"of {human_size(s.total_bytes)}")
        self.free.setStyleSheet(f"color: {t.danger if full else (t.warn if low_now else t.text)};")
        if added or freed:
            self.after_head.setText(f"·  {human_size(room - added)} after sync" if not full else
                                    f"·  {human_size(need - room)} short for this sync")
            self.after_head.setStyleSheet(f"color: {t.danger if full else text2()};")
        else:
            self.after_head.setText(f"of {human_size(s.total_bytes)}")
            self.after_head.setStyleSheet(f"color: {t.text_muted};")
        other = sum(o.size_bytes for o in self.dev.other if not o.protected)
        low = full or s.free_bytes < LOW_SPACE * s.total_bytes
        self.review_note.setText(f"{human_size(other)} on the stick isn't from PSPURP" if other else "")
        self.review.setVisible(bool(self.dev.other) and not (low and other and not offline))
        self.low.setVisible(low and bool(other) and not offline)
        if full:
            self.low_note.label.setText(f"The ticked changes need {human_size(need - room)} more than is "
                                        f"free. {human_size(other)} on the stick isn't from PSPURP.")
        else:
            self.low_note.label.setText(f"Space is running low. {human_size(other)} on the stick isn't from PSPURP: "
                                        "see what it is and remove what you don't need.")
        self.as_of.setText(f"As of {ago(s.last_seen)} (PSP not connected)" if offline and s.last_seen else "")
        self.as_of.setVisible(bool(self.as_of.text()))

    def retheme(self) -> None:   # theme.retheme_all: the free / after colours and the legend swatches follow
        self.render()

    def open_other(self) -> None:
        run_modal(OtherContentDialog(self.dev, self))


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
        lay = dialog_layout(self)
        lay.addLayout(dialog_header("Other content on the memory stick",
                                    "These weren't put there by PSPURP. Removing them frees space for your games; it "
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
        self.busy = muted_label("")         # a copy / sync / removal runs: Remove waits for it
        lay.addWidget(self.busy)
        self.copy_btn = button("Copy to PC first…", "download")
        self.copy_btn.clicked.connect(self._copy)
        self.rm_btn = button("Remove", "trash", kind="Danger")
        self.rm_btn.clicked.connect(self._confirm_remove)
        lay.addLayout(dialog_footer(self.rm_btn, cancel=cancel_button(self, "Close"), left=[self.copy_btn]))
        dev.log_changed.connect(self._sum)       # busy_action set / cleared (copy, removal)
        dev.psp.sync_changed.connect(self._sum)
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
        busy = self.dev.busy_action or ("Syncing…" if self.dev.psp.syncing else "")
        self.busy.setText(f"{busy} Remove is available once it has finished." if busy else "")
        self.busy.setVisible(bool(busy))
        self.rm_btn.setEnabled(bool(p) and not busy)
        self.copy_btn.setEnabled(bool(p) and not busy)

    def _copy(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        d = QFileDialog.getExistingDirectory(self, "Copy the ticked items to…")
        if d:
            self.dev.copy_other(self.picked(), d)

    def _confirm_remove(self) -> None:
        from .widgets import confirm, name_list
        p = set(self.picked())
        n = sum(o.size_bytes for o in self.dev.other if o.path in p)
        names = name_list([o.label for o in self.dev.other if o.path in p])
        if confirm(self, "Remove from the memory stick?",
                   f"Remove {names} ({human_size(n)}) from the memory stick? This can't be undone; "
                   "use “Copy to PC first…” to keep a copy.", yes="Remove", destructive=True):
            self._remove()

    def _remove(self) -> None:
        if not self.dev.can("remove_other"):
            from .widgets import show_error
            show_error(self, "Wait for the copy or sync to finish, then remove.", title="Not right now")
            return                              # the dialog stays open with the ticks
        self.dev.remove_other(self.picked())
        self.accept()


# ------------------------------------------------------------------------------------------------ connection
class RadioDot(QWidget):
    """A square pixel dot per connection row, THEME colours: ok = in use, warn = needs something (WiFi allowed but
    applies at the next sync, plugged in without PSPURP), dim = available. In use draws it full size."""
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
        self.name = bold_label(name)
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
        self.dot.setToolTip({"ok": "In use", "warn": "Needs a step", "danger": "Problem"}.get(self.dot.kind,
                                                                                            "Available"))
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
        # actions are buttons; WiFi's on/off is a checkbox like Auto-sync below (allowed or not; in use shows in
        # its line). USB drive mode is left with the hero's one button ("Back to link" / "Eject").
        self.usb_btn = button("Disconnect")
        self.usb_btn.setToolTip("End the link; PSPURP on the PSP keeps running and reconnects when you sync")
        self.usb_btn.clicked.connect(lambda: self.dev.act("disconnect"))
        self.usb.action_host.addWidget(self.usb_btn)
        self.wifi_box = QCheckBox("Allow WiFi link")
        self.wifi_box.setToolTip("Let this PSP connect over WiFi (this PC's WiFi hotspot) when the cable is out")
        self.wifi_box.toggled.connect(self._wifi_toggled)
        self.wifi.action_host.addWidget(self.wifi_box, 0, Qt.AlignmentFlag.AlignVCenter)
        self.drive_btn = button("Open as USB drive", "card")
        self.drive_btn.setToolTip("The PSP shows its memory stick to this PC: for big copies, repairs and other tools. "
                                  "Games and the launcher pause meanwhile.")
        self.drive_btn.clicked.connect(lambda: self.dev.act("usb_drive"))
        self.drive.action_host.addWidget(self.drive_btn)
        w = max(b.sizeHint().width() for b in (self.usb_btn, self.drive_btn))
        for b in (self.usb_btn, self.drive_btn):
            b.setMinimumWidth(w)          # one right-hand column of equal buttons
        foot = QHBoxLayout()
        foot.setContentsMargins(0, theme.sp(2), 0, 0)
        foot.setSpacing(theme.sp(4))
        self.why = button("Which one should I use?", "help")
        self.why.setCheckable(True)
        self.why.toggled.connect(lambda on: self.why_text.setVisible(on))
        foot.addWidget(self.why)
        foot.addStretch(1)
        self.auto = None                   # the hub's Auto-sync box, set by DevicePage (it belongs to the link)
        self.foot = foot
        self.body.addLayout(foot)
        self.why_text = muted_label(
            "USB link (default): plug in the cable and leave the PSP in PSPURP; syncs run in the background and the "
            "PSP stays usable. WiFi link: the same without the cable, slower (about a third). USB drive: the PSP "
            "pauses and shows its memory stick like a USB stick; fastest for a few big files, also for repairs."
            if link_on_this_pc() else
            "USB drive (default): on the PSP, open Settings › USB Connection (or PSPURP's Connect to PC); the PSP "
            "shows its memory stick like a USB stick and syncs copy straight to it. The USB and WiFi links work on "
            "Linux only for now.")
        self.why_text.setVisible(False)
        self.body.addWidget(self.why_text)
        self.body.addStretch(1)
        dev.link_changed.connect(self.render)
        dev.psp.status_changed.connect(self.render)
        dev.psp.sync_changed.connect(self.render)
        self.render()

    def retheme(self) -> None:   # theme.retheme_all: the active row's fill and frame follow
        self.render()

    def set_auto(self, box: QCheckBox) -> None:
        self.auto = box
        self.foot.addWidget(box, 0, Qt.AlignmentFlag.AlignVCenter)

    def _wifi_toggled(self, on: bool) -> None:
        self.dev.set_wifi(on)

    def render(self) -> None:
        L, s = self.dev.link, self.dev.psp.status
        t = L.transport
        speed = (f" · {rate_text(L.rate_bps)}" if self.dev.psp.syncing else f" · last sync {rate_text(L.rate_bps)}") \
            if L.rate_bps else ""
        since = f" · since {time.strftime('%H:%M', time.localtime(L.since))}" if L.since and t else ""
        plugged = s.storage_closed and t == T_NONE
        link = link_on_this_pc()
        self.usb.set(t == T_USB_LINK, ("Connected" + speed + since) if t == T_USB_LINK else
                     "Linux only for now" if not link else
                     "Plugged in: open PSPURP on the PSP" if plugged else
                     "Plug in the cable with PSPURP open on the PSP", "Default" if link else "", "accent",
                     dot="warn" if plugged and link else "")
        self.usb_btn.setVisible(t == T_USB_LINK and self.dev.can("disconnect"))
        # WiFi: "allowed" (the switch, link.ini on the PSP) and "in use" (the line + dot) are two separate facts
        allowed = L.wifi_enabled
        if t == T_WIFI_LINK:
            wifi_line, dot = "In use" + speed + (f" · {L.address}" if L.address else ""), "ok"
        elif not link:
            wifi_line, dot = "Linux only for now", ""
        elif allowed is None:
            wifi_line, dot = "Can be allowed once the PSP connects over the USB link", ""
        elif allowed:
            wifi_line = "Allowed · takes over when the cable is out"
            dot = ""
            if L.wifi_pending:
                wifi_line, dot = "Allowed · applies at the next sync", "warn"
        else:
            wifi_line = "Not allowed on this PSP" + (" (applies at the next sync)" if L.wifi_pending else "")
            dot = "warn" if L.wifi_pending else ""
        self.wifi.set(t == T_WIFI_LINK, wifi_line, dot=dot)
        self.wifi_box.blockSignals(True)
        self.wifi_box.setChecked(bool(allowed))
        self.wifi_box.blockSignals(False)
        self.wifi_box.setEnabled(allowed is not None and link)
        drive_line = ("Open" + (f" · {s.card_folder}" if s.card_folder else "") if t in (T_USB_DRIVE, T_READER) else
                      "For big copies and repairs; the PSP pauses meanwhile" if link else
                      "On the PSP: Settings › USB Connection")
        self.drive.set(t in (T_USB_DRIVE, T_READER), drive_line, "" if link else "Default", "accent")
        self.drive.name.setText("Card reader" if t == T_READER else "USB drive")
        self.drive_btn.setVisible(self.dev.can("usb_drive"))


# ------------------------------------------------------------------------------------------------ hero
def hline() -> QFrame:
    f = QFrame()
    f.setFixedHeight(1)
    f.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    f.setStyleSheet(f"background: {theme.tokens().border};")
    return f


class ConnectSteps(QWidget):
    """No PSP yet: two numbered steps for the cable, "or" the card reader, a live "Watching for a PSP…" line (the
    app finds it by itself) and, for a PSP without custom firmware, the modding wizard as the secondary way in."""
    BLINK_MS = 600

    def __init__(self, dev: DeviceModel, hub: PspHubPage, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dev, self.hub = dev, hub
        lay = QVBoxLayout(self)
        lay.setContentsMargins(48 + theme.sp(4), theme.sp(2), 0, 0)
        lay.setSpacing(theme.sp(2))
        lay.addWidget(section_label("Connect your PSP"))
        self.steps = []
        step2 = ("On the PSP, open PSPURP. It connects by itself: nothing to press here." if link_on_this_pc() else
                 "On the PSP, open Settings › USB Connection (or PSPURP's Connect to PC). PSPURP finds the memory "
                 "stick by itself: nothing to press here.")
        for n, text in ((1, "Plug the PSP into this computer with its USB cable."), (2, step2)):
            row = QHBoxLayout()
            row.setSpacing(theme.sp(3))
            num = Chip(str(n), "accent")
            num.setFixedWidth(26)
            row.addWidget(num, 0, Qt.AlignmentFlag.AlignVCenter)
            lb = WrapLabel(text)
            row.addWidget(lb, 1, Qt.AlignmentFlag.AlignVCenter)
            lay.addLayout(row)
            self.steps.append(lb)
        orow = QHBoxLayout()
        orow.setSpacing(theme.sp(3))
        self.rules = (hline(), hline())
        orow.addWidget(self.rules[0], 1, Qt.AlignmentFlag.AlignVCenter)
        self.orl = QLabel("or")
        orow.addWidget(self.orl)
        orow.addWidget(self.rules[1], 1, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(orow)
        rrow = QHBoxLayout()
        rrow.setSpacing(theme.sp(3))
        rrow.addWidget(WrapLabel("No cable? Put the memory stick in a card reader; if it doesn't show up, pick its "
                                 "top folder."), 1, Qt.AlignmentFlag.AlignVCenter)
        self.pick = button("Choose memory stick folder…", "folder")
        self.pick.setToolTip("Pick the top folder of the memory stick by hand")
        self.pick.clicked.connect(self._choose_folder)
        rrow.addWidget(self.pick, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(rrow)
        wrow = QHBoxLayout()
        wrow.setContentsMargins(0, theme.sp(2), 0, 0)
        wrow.setSpacing(theme.sp(2))
        self.live = StatusDot("ok", 8)
        wrow.addWidget(self.live, 0, Qt.AlignmentFlag.AlignVCenter)
        self.watching = QLabel("Watching for a PSP…")
        wrow.addWidget(self.watching, 0, Qt.AlignmentFlag.AlignVCenter)
        wrow.addStretch(1)
        self.mod = button("Mod this PSP…", "edit")
        self.mod.setToolTip("No custom firmware yet? The modding guide walks through it step by step")
        self.mod.clicked.connect(lambda: self.dev.act("mod"))
        wrow.addWidget(self.mod, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(wrow)
        self._on = True
        self.timer = QTimer(self)
        self.timer.setInterval(self.BLINK_MS)
        self.timer.timeout.connect(self._blink)
        self.retheme()

    def retheme(self) -> None:
        """theme.retheme_all (the Theme setting changed): the colours set here follow."""
        for w in (self.orl, self.watching):
            w.setStyleSheet(f"color: {text2()};")
        for r in self.rules:
            r.setStyleSheet(f"background: {theme.tokens().border};")

    def watch(self, on: bool) -> None:
        """Blink while this is shown (never connected); stopped otherwise so a hidden page costs nothing."""
        self.mod.setVisible(self.dev.can("mod"))
        if on and not self.timer.isActive():
            self.timer.start()
        elif not on:
            self.timer.stop()
            self._on = True
            self.live.set_kind("ok")

    def _blink(self) -> None:
        self._on = not self._on
        self.live.set_kind("ok" if self._on else "neutral")

    def _choose_folder(self) -> None:
        choose_stick_folder(self, self.dev)


def choose_stick_folder(parent: QWidget, dev: DeviceModel) -> None:
    """"Choose memory stick folder…" (the first-connection steps and More, at any time): a stick on a mount
    PSPURP didn't spot, or a copy of one."""
    from PySide6.QtWidgets import QFileDialog
    d = QFileDialog.getExistingDirectory(parent, "Pick the top folder of the memory stick")
    if d:
        dev.choose_folder(d)


def choose_model(parent: QWidget, dev: DeviceModel) -> None:
    """"Set model…" in Details: the hidden page's model picker, saved on the stick through the device model."""
    from .modding_dialog import ModelDialog
    from pspurp.core import psp_device
    current = next((m for m in psp_device.MODELS if m.name == dev.info.model), None)
    run_modal(ModelDialog(None, current, dev.info.firmware, parent, save=dev.set_model))


class DriveFound(QWidget):
    """A drive plugged in but not opened (a memory stick in a card reader the desktop didn't mount): "Found
    <drive>, not opened [Open]". Nothing opens by itself: only PSPs in USB mode are auto-opened."""

    def __init__(self, dev: DeviceModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dev = dev
        row = QHBoxLayout(self)
        row.setContentsMargins(48 + theme.sp(4), 0, 0, 0)
        row.setSpacing(theme.sp(3))
        self.note = edge_note("info", "")
        row.addWidget(self.note, 1)
        self.open_btn = button("Open", "card")
        self.open_btn.setToolTip("Open this drive as the memory stick")
        self.open_btn.clicked.connect(self._open)
        row.addWidget(self.open_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.device = ""
        dev.drives_changed.connect(self.render)
        dev.link_changed.connect(self.render)
        self.render()

    def render(self) -> None:
        drives = self.dev.unmounted() if self.dev.link.transport == T_NONE else []
        self.setVisible(bool(drives))
        if not drives:
            self.device = ""
            return
        d = drives[0]
        self.device = d.device
        more = f" (and {len(drives) - 1} more)" if len(drives) > 1 else ""
        self.note.label.setText(f"Found {d.title}, {human_size(d.size_bytes)}{more}: not opened.")
        self.note.setToolTip(d.device)
        busy = self.dev.drive_busy()
        self.open_btn.setEnabled(not busy)
        self.open_btn.setText("Opening…" if busy else "Open")

    def _open(self) -> None:
        if self.device:
            self.dev.open_drive(self.device)
            self.render()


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
        self.state = bold_label()
        srow.addWidget(self.state)
        self.state2 = QLabel()
        srow.addWidget(self.state2, 1)
        col.addLayout(srow)
        top.addLayout(col, 1)
        self.primary = primary_button("", "card")
        self.primary.clicked.connect(self._primary)
        top.addWidget(self.primary, 0, Qt.AlignmentFlag.AlignTop)
        self.more = button("More", "psp")           # a QPushButton menu: its arrow is laid out, never clipped
        self.more.setStyleSheet("QPushButton { padding-right: 26px; } "
                                "QPushButton::menu-indicator { subcontrol-position: right center; right: 8px; }")
        self.more.setToolTip("What this PSP can do over this connection (USB drive, card check, clock), and "
                             "choosing the memory stick folder by hand")
        self.menu = QMenu(self.more)
        self.menu.aboutToShow.connect(self._fill_menu)
        self.more.setMenu(self.menu)
        top.addWidget(self.more, 0, Qt.AlignmentFlag.AlignTop)
        self.body.addLayout(top)
        # chips: battery, firmware/CFW, running, card
        chips = QHBoxLayout()
        chips.setSpacing(theme.sp(2))
        chips.setContentsMargins(48 + theme.sp(4), 0, 0, 0)
        self.c_batt, self.c_fw, self.c_run, self.c_busy = FactChip(), FactChip(), FactChip(), FactChip()
        for c in (self.c_batt, self.c_fw, self.c_run, self.c_busy):
            chips.addWidget(c)
        self.details_btn = button("Details", "info")
        self.details_btn.setCheckable(True)
        self.details_btn.clicked.connect(self._toggle_details)
        chips.addSpacing(theme.sp(2))
        chips.addWidget(self.details_btn)
        chips.addStretch(1)
        self.body.addLayout(chips)
        # never connected: how to connect
        self.howto = ConnectSteps(dev, hub)
        self.body.addWidget(self.howto)
        self.found = DriveFound(dev)         # a card reader's stick the desktop didn't open: one click opens it
        self.body.addWidget(self.found)
        # the hub's notes that need the user (clock, card health, no link yet): right under the facts
        self.notes_host = QWidget()          # hidden before the first connection: the steps say it all then
        self.notes = QVBoxLayout(self.notes_host)
        self.notes.setSpacing(theme.sp(1))
        self.notes.setContentsMargins(48 + theme.sp(4), 0, 0, 0)
        for w in (hub.no_link_note, hub.health_row, hub.zone_note, hub.clock_notice):
            self.notes.addWidget(w)
        self.body.addWidget(self.notes_host)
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
        dl.addWidget(hub.install_note)       # moving PSPURP (install folder / PSP Go storage): how it went
        lr = QHBoxLayout()
        lr.setSpacing(theme.sp(6))
        self.guide = link_button("Modding guide…")
        self.guide.setToolTip("What your PSP runs and what each modding step does")
        self.guide.clicked.connect(lambda: self.dev.act("mod"))
        lr.addWidget(self.guide)
        self.set_model = link_button("Set model…")
        self.set_model.setToolTip("The PSP hasn't said which model it is: pick it (saved on the memory stick)")
        self.set_model.clicked.connect(lambda: choose_model(self, self.dev))
        lr.addWidget(self.set_model)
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

    def retheme(self) -> None:
        """theme.retheme_all: the second text colour, the icons and the details grid follow the new theme."""
        self.render()

    def _toggle_details(self) -> None:
        self.details.setVisible(self.details.isHidden())
        self.render()

    def _rows(self) -> list[tuple[str, str]]:
        i, L, s = self.dev.info, self.dev.link, self.dev.psp.status
        perm = {True: "permanent", False: "not permanent", None: "permanence unknown"}[i.cfw_permanent]
        return [("Model", f"{i.model} · {i.ram_mb} MB RAM" if i.model else "Unknown"),
                ("Firmware", (i.firmware or "—") + (f" · {i.cfw} ({perm}{', ' + i.cfw_how if i.cfw_how else ''})"
                                                    if i.cfw else "")),
                ("Memory stick", f"“{s.card_label or i.card_label}” · id {i.card_id}" if i.card_id else "—"),
                ("Connection", f"{TRANSPORT_LABEL[L.transport]}" + (f" · {L.address}" if L.address else "")),
                ("PSPURP on the PSP", f"launcher {i.launcher_version} · menu {i.menu_version} · link {i.link_version}"
                 if i.launcher_version else "—"),
                ("Installed in", i.install_where or "—"),
                ("Last report", ago(i.reported) or "—")]

    def _copy(self) -> None:
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText("\n".join(f"{k}: {v}" for k, v in self._rows()))
        flash_text(self.copy)

    def render(self) -> None:
        d, s, L = self.dev, self.dev.psp.status, self.dev.link
        t = theme.tokens()
        self.state2.setStyleSheet(f"color: {text2()};")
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
        self.details_btn.setChecked(not self.details.isHidden())
        self.howto.setVisible(never)
        self.howto.watch(never)
        self.notes_host.setVisible(not never)
        # the one visible action: whatever moves the user on from this state (USB drive mode has only this one)
        if L.transport == T_USB_DRIVE:
            self.primary.setText("Back to link")
            self.primary.setIcon(icons.icon("sync", 18, t.accent_text))
            self.primary.setToolTip("Close the memory stick and go back to the USB link")
            self.primary.setVisible(True)
        elif L.transport == T_READER:
            self.primary.setText("Eject")
            self.primary.setIcon(icons.icon("eject", 18, t.accent_text))
            self.primary.setToolTip("Close the memory stick so it can come out of the card reader safely")
            self.primary.setVisible(True)
        else:
            self.primary.setVisible(False)
        self.more.setVisible(not never)       # "Choose memory stick folder…" lives there at any time
        self.set_model.setVisible(not d.info.model and d.can("set_model"))
        if not self.details.isHidden():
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
        """Only what works now (no greyed entries that can never work): the launcher's remote commands once the
        PSP side has them, the connection's actions, and "Choose memory stick folder…" at any time."""
        m, d = self.menu, self.dev
        m.clear()
        if d.can("launch") and d.psp.on_psp:
            launch = m.addMenu("Start a game")
            for r in sorted(d.psp.on_psp, key=lambda r: r.title.lower()):
                a = launch.addAction(r.title)
                a.triggered.connect(lambda _c=False, t=r.title: d.act("launch", t))
        groups = ((("quit", "Quit the game"), ("screenshot", "Take a screenshot"),
                   ("restart", "Restart PSPURP on the PSP")),
                  (("usb_drive", "Open as USB drive"), ("check", "Check the memory stick"),
                   ("fix_clock", "Set the PSP clock to this PC's time")))
        for group in groups:
            keys = [(k, text) for k, text in group if d.can(k)]
            if keys and m.actions():
                m.addSeparator()
            for key, text in keys:
                a = m.addAction(text)
                a.triggered.connect(lambda _c=False, k=key: d.act(k))
        if m.actions():
            m.addSeparator()
        a = m.addAction("Choose memory stick folder…")
        a.setToolTip("A memory stick on a drive PSPURP didn't spot, or a copy of one")
        a.triggered.connect(lambda _c=False: choose_stick_folder(self, d))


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
        flash_text(self.copy)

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
def two_line(text: str) -> str:
    """"Sync 5 items  ·  155 MB  ·  about 2 min" → "Sync 5 items\\n155 MB · about 2 min" (a label without a
    middle dot stays as it is)."""
    parts = re.split(r"\s+·\s+", text.replace("\n", " · "), maxsplit=1)
    if len(parts) < 2:
        return text
    return parts[0] + "\n" + re.sub(r"\s+·\s+", " · ", parts[1])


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


class TabButton(QFrame):
    """One tab: bold label + a count badge (Chip). Inactive tabs keep a border so they read as clickable."""
    clicked = Signal()

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DevTab")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(theme.sp(4), theme.sp(2), theme.sp(4), theme.sp(2))
        lay.setSpacing(theme.sp(2))
        self.label = bold_label(text)
        lay.addWidget(self.label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.badge = FactChip("", "neutral")
        self.badge.hide()
        lay.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        self.checked = False
        self.restyle()

    def set_badge(self, text: str, kind: str = "neutral") -> None:
        self.badge.set(text, kind)
        self.badge.setVisible(bool(text))

    def set_checked(self, on: bool) -> None:
        self.checked = on
        self.restyle()

    def restyle(self) -> None:
        t = theme.tokens()
        b = theme.SP["border"]
        if self.checked:
            css = f"QFrame#DevTab {{ background: {t.sel}; border: {b}px solid {t.edge}; }}"
            col = t.text
        else:
            css = (f"QFrame#DevTab {{ background: {t.surface}; border: {b}px solid {t.border}; }} "
                   f"QFrame#DevTab:hover {{ border-color: {t.edge}; }}")
            col = text2()
        self.setStyleSheet(css)
        self.label.setStyleSheet(f"color: {col}; background: transparent;")

    retheme = restyle

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit()
        else:
            super().keyPressEvent(e)


class TabStrip(QWidget):
    """The page's own tab strip (QTabBar's look had no affordance on inactive tabs and no real badges); the
    QTabBar bits the page and tests use: currentIndex / setCurrentIndex / currentChanged / tabText."""
    currentChanged = Signal(int)

    def __init__(self, names: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.lay = QHBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(theme.sp(2))
        self.tabs: list[TabButton] = []
        for i, n in enumerate(names):
            tb = TabButton(n)
            tb.clicked.connect(lambda i=i: self.setCurrentIndex(i))
            self.lay.addWidget(tb)
            self.tabs.append(tb)
        self.lay.addStretch(1)
        self._cur = -1
        self.setCurrentIndex(0)

    def add_right(self, w: QWidget) -> None:
        self.lay.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter)

    def currentIndex(self) -> int:  # noqa: N802
        return self._cur

    def setCurrentIndex(self, i: int) -> None:  # noqa: N802
        if i == self._cur or not 0 <= i < len(self.tabs):
            return
        self._cur = i
        for j, tb in enumerate(self.tabs):
            tb.set_checked(j == i)
        self.currentChanged.emit(i)

    def set_badge(self, i: int, text: str, kind: str = "neutral") -> None:
        self.tabs[i].set_badge(text, kind)

    def tabText(self, i: int) -> str:  # noqa: N802
        tb = self.tabs[i]
        return tb.label.text() + (f"  {tb.badge.text()}" if not tb.badge.isHidden() else "")


class TabPages(QWidget):
    """The tabs' pages, one shown at a time, as tall as the one that shows. (A QStackedWidget is as tall as its tallest
    page: a long "On the PSP" list stretched Changes over several screens.) Each page sits in a host of its own:
    the hub shows and hides its cards itself, and that must not bring a card up under another tab."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(0)
        self._hosts: list[QWidget] = []
        self._cur = 0

    def addWidget(self, w: QWidget) -> int:  # noqa: N802
        host = QWidget()
        hl = QVBoxLayout(host)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.addWidget(w)
        i = len(self._hosts)
        host.setVisible(False)
        self._hosts.append(host)
        self._lay.addWidget(host)
        host.setVisible(i == self._cur)
        return i

    def currentIndex(self) -> int:  # noqa: N802
        return self._cur

    def setCurrentIndex(self, i: int) -> None:  # noqa: N802
        if i == self._cur or not 0 <= i < len(self._hosts):
            return
        self._hosts[self._cur].setVisible(False)   # the old page first: never both at once
        self._cur = i
        self._hosts[i].setVisible(True)


class DevicePage(QWidget):
    """The PSP page: hero, connection + memory stick, then Changes (with the sync's progress) / On the PSP /
    Activity."""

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
        self.hub.group_toggles = False          # one Tick all / Untick all for the list, beside the tabs
        self.hub._render_changes()
        self.hero = DeviceHero(dev, self.hub)
        lay.addWidget(self.hero)

        self.conn = ConnectionCard(dev)
        self.conn.set_auto(self.hub.auto)
        self.storage = StorageCard(dev)
        self.two = TwoUp(self.conn, self.storage)
        lay.addWidget(self.two)
        self.tabs = TabStrip(["Changes", "On the PSP", "Activity"])
        self.tick_all = button("Untick all")
        self.tick_all.setToolTip("Tick or untick every change in the list")
        self.tick_all.clicked.connect(self._tick_all)
        self.tabs.add_right(self.tick_all)
        lay.addSpacing(theme.sp(2))
        lay.addWidget(self.tabs)
        self.stack = TabPages()
        self.stack.addWidget(self.hub.changes_card)
        self.stack.addWidget(self.hub.psp_card)
        self.activity = ActivityView(dev, self.hub)
        self.stack.addWidget(self.activity)
        self.tabs.currentChanged.connect(self.stack.setCurrentIndex)
        self.tabs.currentChanged.connect(lambda _i: self._render_tabs())
        # the sync's progress panel (bar, file, MB, rate, time left, Stop) and its summary live in the Changes
        # card (ui/sync_progress): a sync starting brings that tab to the front. The Sync button's "· size ·
        # time" goes on a second line.
        hub_lead = self.hub._render_lead

        def lead() -> None:
            hub_lead()
            b = self.hub.sync_btn
            b.setText(two_line(b.text()))
            b.ensurePolished()      # the style sheet's font counts, and the first show doesn't lower the height again
            keep_min_height(b, b.fontMetrics().lineSpacing() * (b.text().count("\n") + 1) + 2 * theme.sp(3))
        self.hub._render_lead = lead
        self.hub.sync_btn.clicked.connect(lambda: self.tabs.setCurrentIndex(0))
        self._was_syncing = dev.psp.syncing
        dev.psp.sync_changed.connect(self._sync_changed)
        lead()
        lay.addWidget(self.stack)
        lay.addStretch(1)
        self.hub.scroll = self.scroll     # a bulk re-render (sync start / end) keeps *this* page's scroll position
        p = dev.psp
        for sig in (p.changes_changed, p.on_psp_changed, p.status_changed, dev.log_changed, p.sync_changed):
            sig.connect(self._render_tabs)
        self._render_tabs()

    def _sync_changed(self) -> None:
        """A sync started (here, by auto-sync or from another page): show its progress."""
        on = self.dev.psp.syncing
        if on and not self._was_syncing:
            self.tabs.setCurrentIndex(0)
        self._was_syncing = on

    def _pickable(self) -> list:
        return tick_rows(self.dev.psp.changes)

    def _tick_all(self) -> None:
        pick = self._pickable()
        on = not all(c.selected for c in pick)
        for c in pick:
            self.dev.psp.set_selected(c.key, on)

    def _render_tabs(self) -> None:
        p = self.dev.psp
        n_sel = len(p.selected())
        n_all = len(p.changes)
        self.tabs.set_badge(0, f"{n_sel} of {n_all}" if n_all else "")
        self.tabs.set_badge(1, str(len(p.on_psp)) if p.on_psp else "")
        bad = sum(1 for e in self.dev.log if e.level == "error" and time.time() - e.when < 86400)
        self.tabs.set_badge(2, f"{bad} problem{'s' if bad != 1 else ''}" if bad else "", "danger")
        pick = self._pickable()
        self.tick_all.setText("Untick all" if pick and all(c.selected for c in pick) else "Tick all")
        self.tick_all.setVisible(self.tabs.currentIndex() == 0 and len(pick) > 1 and not p.syncing)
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
