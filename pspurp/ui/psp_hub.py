"""The PSP page: one place for the connection, what's waiting to sync, the sync itself and what happened lately.

Everything is live from a ``PspModel`` (psp_model.py): no refresh button, no "preparing" dialog. Rows keep their
widgets across updates (a tick or a progress step never rebuilds the list), so focus and scroll stay put.
"""
from __future__ import annotations

import sys
from dataclasses import replace
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QMenu,
                               QProgressBar, QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget)

from pspurp.core import human_size, plural
from pspurp.core.battery import low_warning as low_battery_warning

from . import theme
from .psp_model import (DONE, FAILED, GROUPS, IDLE, LINK, NOT_CONNECTED, RUNNING, USB, WAITING, Change, OnPspRow, PspModel,
                        REBUILD_ACTIVE, tick_rows)
from .sync_progress import SyncProgressPanel, SyncSummaryBox
from .widgets import (Card, Chip, ResponsiveRow, SpaceBar, VScrollArea, WrapLabel, button, chip_colors, edge_note,
                      muted_label, primary_button, section_label, title_label)
from .widgets import ask_text, confirm, confirm_check, name_list

COVER = QSize(54, 30)   # the PSP's ICON0 is 144x80
ITEM_RENDER_MS = 100     # row progress renders at most this often (ms)
START_GRACE_MS = 3000    # the progress panel shows from the click until the model says it syncs (or this passes)
BULK_ROWS = 16           # more rows than this changing at once render with their host hidden


# ---------------------------------------------------------------- text helpers
def ago(ts: Optional[float], now: Optional[float] = None) -> str:
    if not ts:
        return ""
    s = max(0, (now or time.time()) - ts)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    d = int(s // 86400)
    return "yesterday" if d == 1 else f"{d} days ago"


def duration(seconds: float) -> str:
    if seconds < 60:
        return "under a minute"
    m = round(seconds / 60)
    return f"about {m} min" if m < 60 else f"about {m // 60} h {m % 60:02d} min"


def items(n: int) -> str:
    return f"{n} item{'s' if n != 1 else ''}"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'s' if n != 1 else ''}"


def left_out_text(left: list[str]) -> str:
    """The note over the changes: ``left`` holds “title”: reason for each game the sync leaves alone. Games with the same
    reason share one sentence."""
    same: dict[str, list[str]] = {}
    for line in left:
        title, sep, why = line.partition("”: ")
        same.setdefault(why if sep else line, []).append(title + "”" if sep else "")
    out = []
    for why, titles in list(same.items())[:5]:
        if len(titles) > 1 and titles[0]:
            more = f" and {len(titles) - 5} more" if len(titles) > 5 else ""
            out.append(f"{', '.join(titles[:5])}{more} (the same for each): {why}")
        else:
            out.append(f"{titles[0]}: {why}" if titles[0] else why)
    rest = sum(len(t) for t in list(same.values())[5:])
    return "Not synced:\n" + "\n".join(out) + (f"\n… and {rest} more" if rest else "")


def sync_label(sel: list, nbytes: int, eta: str = "") -> str:
    """The Sync button: what the click writes, in words. "Sync 2 games + 1 save + players · 12.4 MB · under a
    minute"; only the launcher/players pending → "Install launcher & players · 0.5 MB"."""
    if not sel:
        return "Sync"
    by = lambda *gs: sum(1 for c in sel if c.group in gs)   # noqa: E731
    parts = []
    games = by("new", "updates")
    if games:
        parts.append(_count(games, "game"))
    back = by("games-from-psp")
    if back:
        parts.append(_count(back, "game") + " from the PSP")
    saves = by("saves-from-psp", "saves-to-psp")
    if saves:
        parts.append(_count(saves, "save"))
    gone = by("removed")
    if gone:
        parts.append(_count(gone, "removal"))
    other = len(sel) - games - back - saves - gone - by("players")
    if other > 0:
        parts.append(items(other))
    if by("players"):
        head = ("Sync " + " + ".join(parts) + " + players") if parts else "Install launcher & players"
    else:
        head = "Sync " + " + ".join(parts)
    tail = [human_size(nbytes)] if nbytes > 0 else []
    if eta:
        tail.append(eta)
    return "  ·  ".join([head] + tail)


def connection_text(status) -> tuple[str, str]:
    """(headline, dot kind) for the status header and the sidebar."""
    if status.busy:
        return status.busy, "warn"
    if status.connection == LINK:
        return "Connected via link", "ok"
    if status.connection == USB:
        return "Connected as USB drive", "ok"
    if status.storage_closed:
        return "PSP plugged in", "warn"
    return "Not connected", "neutral"


def sync_space(model: PspModel, picked: frozenset | set = frozenset()) -> tuple[int, int, int]:
    """What the ticked changes do to the memory stick: (added, headroom, freed). ``added``: what the PSP holds more
    afterwards (a file replaced by one of the same size adds nothing); ``headroom``: the biggest file sitting next to
    its old version while it is written; ``freed``: the ticked removals from the PSP plus ``picked`` (games picked
    under On the PSP)."""
    sel = model.selected()
    removing = {c.key[len("psprm:"):] for c in sel if c.key.startswith("psprm:")}
    grows = [c for c in sel if not c.key.startswith("psprm:") and c.group != "removed"]
    added = max(0, sum((c.net_bytes if c.net_bytes is not None else c.size_bytes) for c in grows))
    headroom = max((c.headroom for c in grows), default=0)
    sizes = {r.key: r.size_bytes for r in model.on_psp}
    return added, headroom, sum(sizes.get(k, 0) for k in removing | set(picked))


def nav_state(model: PspModel, transport: str = "") -> tuple[str, str, str, str]:
    """The sidebar's PSP entry: (sub-line, dot kind, badge, tooltip). ``transport``: the PSP page's name for the
    connection ("USB link", "WiFi link", "Card reader"…), so the sidebar and the page say the same."""
    s = model.status
    head, kind = connection_text(s)
    n = len(model.selected())
    if model.syncing:
        active = [c for c in model.changes if c.state in (WAITING, RUNNING, DONE, FAILED)]
        done = sum(1 for c in active if c.state in (DONE, FAILED))
        return "Syncing…", "accent", f"{done}/{len(active)}", f"Syncing {plural(len(active), 'item')}"
    sub = {LINK: "Via link", USB: "USB drive"}.get(s.connection, "Plugged in" if s.storage_closed else "Not connected")
    if transport and s.connection in (LINK, USB):
        sub = transport
    if s.busy:
        sub = s.busy
    elif s.connection != NOT_CONNECTED and s.battery is not None and not n:
        sub += f" · {s.battery}%"
    if model.error:
        return sub, "danger", "!", model.error
    badge = str(n) if n else ""   # a bare count (like Discover's): a worded badge squeezes the sub-line
    tip = head + (f" — {n} change{'s' if n != 1 else ''} waiting" if n else "")
    return sub, kind, badge, tip


# ---------------------------------------------------------------- small widgets
class StatusDot(QWidget):
    """A small square pixel dot in a state colour (ok / warn / danger / neutral)."""

    def __init__(self, kind: str = "neutral", size: int = 10, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.kind = kind
        self.setFixedSize(size, size)

    def set_kind(self, kind: str) -> None:
        self.kind = kind
        self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(dot_color(self.kind)))
        p.end()


def dot_color(kind: str) -> str:
    t = theme.tokens()
    return {"ok": t.ok, "warn": t.warn, "danger": t.danger, "accent": t.accent}.get(kind, t.text_muted)


def cover_pixmap(cover) -> QPixmap:
    pm = QPixmap()
    if isinstance(cover, (bytes, bytearray)) and cover:
        pm.loadFromData(bytes(cover))
    elif isinstance(cover, (str, Path)) and cover:
        pm.load(str(cover))
    return pm


PLACEHOLDER_ICON = {"saves-from-psp": "save", "saves-to-psp": "save", "players": "psp", "removed": "trash",
                    "games-from-psp": "psp"}


def placeholder_cover(group: str) -> QPixmap:
    """No cover: the group's icon on the PSP's black."""
    from . import icons
    pm = QPixmap(COVER.width() * 2, COVER.height() * 2)
    pm.fill(QColor("#000"))
    p = QPainter(pm)
    ic = icons.pixmap(PLACEHOLDER_ICON.get(group, "library"), 32, "#8a8aa0")
    p.drawPixmap((pm.width() - ic.width() // max(1, int(ic.devicePixelRatio()))) // 2,
                 (pm.height() - ic.height() // max(1, int(ic.devicePixelRatio()))) // 2, ic)
    p.end()
    return pm


class ChangeRow(QWidget):
    """One pending change: tick, cover, title + reason, size, and its live state (waiting / a bar / done /
    failed with Retry / blocked)."""
    toggled = Signal(str, bool)
    retry_requested = Signal(str)
    rebuild_requested = Signal(str)   # game id
    cancel_rebuild_requested = Signal(str)   # game id

    def __init__(self, change: Change, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.key = change.key
        self.setObjectName("ChangeRow")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, theme.sp(1), 0, theme.sp(1))
        lay.setSpacing(theme.sp(3))
        self.check = QCheckBox()
        keep = self.check.sizePolicy()
        keep.setRetainSizeWhenHidden(True)
        self.check.setSizePolicy(keep)
        self.check.toggled.connect(lambda on: self.toggled.emit(self.key, on))
        lay.addWidget(self.check)
        self.cover = QLabel()
        self.cover.setFixedSize(COVER)
        self.cover.setScaledContents(True)
        self.cover.setStyleSheet("background: #000;")
        lay.addWidget(self.cover)
        col = QVBoxLayout()
        col.setSpacing(0)
        self.title = WrapLabel("")
        self.title.setStyleSheet("font-weight: bold;")
        col.addWidget(self.title)
        self.reason = WrapLabel("", name="Muted")
        col.addWidget(self.reason)
        lay.addLayout(col, 1)
        self.size = QLabel()
        self.size.setObjectName("Muted")
        self.size.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.size)
        self.chip = Chip("", "neutral")
        lay.addWidget(self.chip)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedWidth(96)
        self.bar.setFixedHeight(10)
        lay.addWidget(self.bar)
        self.retry = button("Retry")
        self.retry.clicked.connect(lambda: self.retry_requested.emit(self.key))
        lay.addWidget(self.retry)
        self.rebuild_btn = button("Rebuild")
        self.rebuild_btn.setToolTip("Convert it again with this PSPURP (downloads it again when needed)")
        self.rebuild_btn.clicked.connect(lambda: self.change and self.rebuild_requested.emit(self.change.game_id))
        lay.addWidget(self.rebuild_btn)
        self.rb_cancel = button("Cancel")
        self.rb_cancel.setToolTip("Stop the rebuild (the game stays as it was)")
        self.rb_cancel.clicked.connect(
            lambda: self.change and self.cancel_rebuild_requested.emit(self.change.game_id))
        lay.addWidget(self.rb_cancel)
        self._cover_src = None
        self._shown: Optional[Change] = None
        self.change: Optional[Change] = None
        self.set_change(change, syncing=False)

    def set_change(self, c: Change, syncing: bool, force: bool = False) -> None:
        if not force and self._shown is not None and syncing == self.syncing and c == self._shown:
            return       # nothing moved: no relayout / restyle (this runs for every row on each list render)
        self.change, self.syncing = c, syncing
        self._shown = replace(c)      # a snapshot: a model may change its Change objects in place
        if self._cover_src is None or (c.cover is not self._cover_src and c.cover != self._cover_src):
            self._cover_src = c.cover
            pm = cover_pixmap(c.cover)
            self.cover.setPixmap(pm if not pm.isNull() else placeholder_cover(c.group))
        self.title.setText(c.title)
        self.check.blockSignals(True)
        self.check.setChecked(c.selected and not c.blocked)
        self.check.blockSignals(False)
        self.check.setEnabled(not c.blocked)
        # (keeps its room) no box mid-sync, nor for rows that always sync (players & launcher): a disabled ticked
        # box reads as unticked
        self.check.setVisible(not syncing and c.can_toggle)
        if not c.can_toggle:
            self.setToolTip("Always part of the sync" if c.selected else c.reason)   # else: listed, never copied
        self.check.setAccessibleName(f"Sync {c.title}")
        self.size.setText(human_size(c.size_bytes) if c.size_bytes else "")
        reason, reason_kind = c.reason, ""
        chip, chip_kind = "", "neutral"
        bar = retry = False
        rb_active = c.rb_state in REBUILD_ACTIVE and c.state == IDLE and not syncing
        if rb_active:                 # a rebuild queued / running: Queued, or a bar with the step and its %
            reason = c.rb_text
            if c.rb_state == "queued":
                chip = "Queued"
            else:
                bar = True
                self.bar.setValue(int(max(0.0, min(1.0, c.rb_progress)) * 1000))
        elif c.rb_state == "done" and c.state == IDLE and not syncing:
            chip, chip_kind = "Rebuilt", "ok"
            reason, reason_kind = c.rb_text, "ok"
        elif c.rb_state == "failed" and c.state == IDLE and not syncing:
            chip, chip_kind = "Rebuild failed", "danger"
            reason, reason_kind = c.rb_text, "danger"
        elif c.state == RUNNING:
            bar = True
            self.bar.setValue(int(max(0.0, min(1.0, c.progress)) * 1000))
            if c.message:
                reason = c.message
        elif c.state == WAITING:
            chip = "Waiting"
        elif c.state == DONE:
            chip, chip_kind = "Done", "ok"
        elif c.state == FAILED:
            chip, chip_kind = "Didn't sync", "danger"
            reason, reason_kind = c.message or "Something went wrong while copying.", "danger"
            retry = not syncing
        elif c.blocked:
            chip, chip_kind = ("Syncs when it quits" if c.deferred else "In use on the PSP"), "warn"
            reason, reason_kind = c.blocked, "warn"
        elif syncing:
            chip = "Not this time"
        elif c.rebuild:               # a Ren'Py build an older PSPURP converted: the note stands out
            reason_kind = "danger" if c.rebuild == "too-old" else "warn"
        self.reason.setText(reason)
        style = f"color: {chip_colors(reason_kind)[0]};" if reason_kind else ""
        if force or style != self.reason.styleSheet():
            self.reason.setStyleSheet(style)
        self.chip.set(chip, chip_kind)
        self.chip.setVisible(bool(chip))
        self.bar.setVisible(bar)
        self.retry.setVisible(retry)
        self.rebuild_btn.setVisible(bool(c.rebuild and c.game_id) and not syncing and c.state == IDLE
                                    and not rb_active and c.rb_state != "done")
        self.rebuild_btn.setText("Try again" if c.rb_state == "failed" else "Rebuild")
        self.rb_cancel.setVisible(rb_active)
        if c.can_toggle:
            self.setToolTip(c.blocked)

    def retheme(self) -> None:
        if self.change is not None:
            self.set_change(self.change, self.syncing, force=True)


class GroupBlock(QWidget):
    """A group header ("New games  3") and its rows."""

    def __init__(self, label: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        head = QHBoxLayout()
        head.setSpacing(theme.sp(2))
        self.label = QLabel(label)
        self.label.setFont(theme.pixel_font(16, theme.UI_FAMILY, bold=True))
        head.addWidget(self.label)
        self.count = QLabel()
        self.count.setObjectName("Muted")
        self.count.setFont(theme.pixel_font())
        head.addWidget(self.count)
        head.addStretch(1)
        self.toggle_all = QPushButton()
        self.toggle_all.setFlat(True)
        self.toggle_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_all.setStyleSheet("QPushButton { border: none; padding: 0; color: palette(link); "
                                      "text-decoration: underline; background: transparent; }")
        head.addWidget(self.toggle_all)
        lay.addLayout(head)
        lay.addSpacing(theme.sp(1))
        self.rows_lay = QVBoxLayout()
        self.rows_lay.setSpacing(0)
        lay.addLayout(self.rows_lay)


ON_PSP_STATE = {"synced": ("In sync", "ok"), "update": ("Update waiting", "warn"),
                "only-psp": ("Only on the PSP", "accent"), "hand-copied": ("Copied by hand", "neutral")}


class OnPspRowWidget(QWidget):
    """A game on the stick: tick (for Remove selected), cover, title, engine · state (thin coloured edge), size and
    a small menu (Remove from PSP / Move to PC / Add to library)."""
    toggled = Signal(str, bool)
    action = Signal(str, str)          # key, "remove" | "cancel" | "move" | "add"

    def __init__(self, row: OnPspRow, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.key = row.key
        self.setObjectName("OnPspRow")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, theme.sp(1), 0, theme.sp(1))
        lay.setSpacing(theme.sp(3))
        self.check = QCheckBox()
        self.check.toggled.connect(lambda on: self.toggled.emit(self.key, on))
        lay.addWidget(self.check)
        self.edge = QFrame()
        self.edge.setFixedWidth(3)
        lay.addWidget(self.edge)
        self.cover = QLabel()
        self.cover.setFixedSize(COVER)
        self.cover.setScaledContents(True)
        self.cover.setStyleSheet("background: #000;")
        lay.addWidget(self.cover)
        col = QVBoxLayout()
        col.setSpacing(0)
        self.title = WrapLabel("")
        self.title.setStyleSheet("font-weight: bold;")
        col.addWidget(self.title)
        self.meta = WrapLabel("", name="Muted")
        col.addWidget(self.meta)
        lay.addLayout(col, 1)
        self.size = QLabel()
        self.size.setObjectName("Muted")
        self.size.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.size)
        self.bar = QProgressBar()             # its rebuild's progress
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedWidth(96)
        self.bar.setFixedHeight(10)
        self.bar.setVisible(False)
        lay.addWidget(self.bar)
        self.rb_cancel = button("Cancel")
        self.rb_cancel.setToolTip("Stop the rebuild (the game stays as it was)")
        self.rb_cancel.clicked.connect(lambda: self.action.emit(self.key, "cancel_rebuild"))
        self.rb_cancel.setVisible(False)
        lay.addWidget(self.rb_cancel)
        self.menu_btn = QToolButton()
        self.menu_btn.setText("⋯")
        self.menu_btn.setAccessibleName("Actions")
        self.menu_btn.setAutoRaise(True)
        self.menu_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self.menu_btn)
        self.menu_btn.setMenu(self.menu)
        lay.addWidget(self.menu_btn)
        self.row: Optional[OnPspRow] = None
        self._shown: Optional[OnPspRow] = None
        self._cover_src = None
        self.set_row(row)

    def set_row(self, r: OnPspRow, force: bool = False) -> None:
        if not force and self._shown is not None and r == self._shown:
            return
        self.row = r
        self._shown = replace(r)
        if self._cover_src is None or (r.cover is not self._cover_src and r.cover != self._cover_src):
            self._cover_src = r.cover
            pm = cover_pixmap(r.cover)
            self.cover.setPixmap(pm if not pm.isNull() else placeholder_cover("games-from-psp"))
        self.title.setText(r.title)
        state, kind = ON_PSP_STATE.get(r.state, ("", "neutral"))
        if getattr(r, "rebuild", "") == "too-old":
            kind = "danger"
        elif getattr(r, "rebuild", "") and kind == "ok":
            kind = "warn"
        if r.removal:
            state, kind = "Removal waiting for Sync", "danger"
        note = getattr(r, "note", "")
        rb = getattr(r, "rb_state", "")
        if rb:                                # its rebuild says where it is, in place of the old-build note
            note = r.rb_text
            kind = {"done": "ok", "failed": "danger"}.get(rb, "info")
        self.meta.setText("  ·  ".join(x for x in (r.system, state, note) if x))
        self.bar.setVisible(rb in REBUILD_ACTIVE and rb != "queued")
        self.bar.setValue(int(max(0.0, min(1.0, getattr(r, "rb_progress", 0.0))) * 1000))
        self.rb_cancel.setVisible(rb in REBUILD_ACTIVE)
        self.edge.setStyleSheet(f"QFrame {{ background: {chip_colors(kind)[0]}; border: none; }}")
        self.size.setText(human_size(r.size_bytes) if r.size_bytes else "")
        self.menu.clear()
        if r.removal:
            self.menu.addAction("Keep it on the PSP", lambda: self.action.emit(self.key, "cancel"))
        else:
            self.menu.addAction("Remove from PSP…", lambda: self.action.emit(self.key, "remove"))
        if r.can_move and not r.removal:
            self.menu.addAction("Move to PC…", lambda: self.action.emit(self.key, "move"))
        if not r.in_library:
            self.menu.addAction("Add to library", lambda: self.action.emit(self.key, "add"))
        if r.can_rebuild:
            self.menu.addAction("Rebuild again" if getattr(r, "rb_state", "") == "failed" else "Rebuild for the PSP",
                                lambda: self.action.emit(self.key, "rebuild"))
        elif getattr(r, "rebuilding", False):
            self.menu.addAction("Cancel rebuild", lambda: self.action.emit(self.key, "cancel_rebuild"))
        self.check.setAccessibleName(f"Select {r.title}")

    def retheme(self) -> None:
        if self.row is not None:
            self.set_row(self.row, force=True)


# ---------------------------------------------------------------- the page
class PspHubPage(QWidget):
    def __init__(self, model: PspModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model = model
        self.rows: dict[str, ChangeRow] = {}
        self.groups: dict[str, GroupBlock] = {}
        self.group_toggles = True    # per-group Tick all / Untick all (a host with one list-level toggle: False)
        self.psp_rows: dict[str, OnPspRowWidget] = {}
        self.psp_picked: set[str] = set()
        self.picked_card = ""             # ... on this memory stick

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
        self.auto = QCheckBox("Auto-sync when connected")
        self.auto.setToolTip("Sync the ticked changes by themselves as soon as the PSP connects")
        self.auto.toggled.connect(self._auto_toggled)
        head.addWidget(self.auto, 0, Qt.AlignmentFlag.AlignBottom)
        lay.addLayout(head)

        # --- how to connect (never connected) ---
        self.howto = Card(margin=theme.sp(4), spacing=theme.sp(2))
        self.howto.body.addWidget(section_label("Connect your PSP"))
        for text in ("Plug the PSP into this computer with its USB cable.",
                     "On the PSP, open PSPURP and choose Connect to PC (or Settings › USB Connection).",
                     "No cable? Put the memory stick in a card reader."):
            self.howto.body.addWidget(edge_note("accent", text))
        self.howto.body.addWidget(muted_label("PSPURP notices the PSP by itself within a few seconds; there's "
                                              "nothing to press here."))
        hrow = QHBoxLayout()
        pick = button("Choose memory stick folder…", "folder")
        pick.setToolTip("If your memory stick doesn't show up, pick its top folder by hand")
        pick.clicked.connect(self._choose_folder)
        hrow.addWidget(pick)
        hrow.addStretch(1)
        self.howto.body.addLayout(hrow)
        lay.addWidget(self.howto)

        # --- live status ---
        self.status_card = Card(margin=theme.sp(4), spacing=theme.sp(2))
        srow = QHBoxLayout()
        srow.setSpacing(theme.sp(2))
        self.dot = StatusDot()
        srow.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.conn = QLabel()
        self.conn.setFont(theme.pixel_font(16, theme.UI_FAMILY, bold=True))
        self.conn.setAccessibleName("Connection")
        srow.addWidget(self.conn)
        self.seen = QLabel()
        self.seen.setObjectName("Muted")
        srow.addWidget(self.seen, 1)
        self.status_card.body.addLayout(srow)
        facts = QHBoxLayout()
        facts.setSpacing(theme.sp(2))
        self.battery = Chip("", "neutral")
        self.running = Chip("", "info")
        self.card_chip = Chip("", "neutral")
        for c in (self.battery, self.running, self.card_chip):
            facts.addWidget(c)
        facts.addStretch(1)
        self.status_card.body.addLayout(facts)
        self.space = SpaceBar()
        self.status_card.body.addWidget(self.space)
        if sys.platform.startswith("win"):   # the link's PC side is Linux-only for now
            no_link = ("Your PSP isn't using the PSPURP link. The link works on Linux for now; on Windows, "
                       "syncing works in USB drive mode.")
        else:
            no_link = ("Your PSP isn't using the PSPURP link yet. Syncing works in USB drive mode, and the next "
                       "sync installs the link so the PSP stays connected.")
        self.no_link_note = edge_note("info", no_link)
        self.status_card.body.addWidget(self.no_link_note)
        # PSP clock: one quiet line; Fix… only when it's wrong and the PSP allows it (home screen)
        self.clock_row = QWidget()
        clr = QHBoxLayout(self.clock_row)
        clr.setContentsMargins(0, 0, 0, 0)
        clr.setSpacing(theme.sp(2))
        self.clock_line = QLabel()
        self.clock_line.setObjectName("Muted")
        clr.addWidget(self.clock_line)
        self.clock_fix = QPushButton("Fix…")
        self.clock_fix.setFlat(True)
        self.clock_fix.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clock_fix.setToolTip("Give the PSP this PC's time")
        self.clock_fix.setStyleSheet("QPushButton { border: none; padding: 0; color: palette(link); "
                                     "text-decoration: underline; background: transparent; }")
        self.clock_fix.clicked.connect(self.model.fix_clock)
        clr.addWidget(self.clock_fix)
        clr.addStretch(1)
        self.status_card.body.addWidget(self.clock_row)
        self.clock_notice = edge_note("ok", "", muted=True)
        self.status_card.body.addWidget(self.clock_notice)
        self.zone_note = QWidget()
        zl = QVBoxLayout(self.zone_note)
        zl.setContentsMargins(0, 0, 0, 0)
        zl.setSpacing(theme.sp(1))
        self.zone_text = edge_note("accent", "")
        zl.addWidget(self.zone_text)
        zb = QHBoxLayout()
        zb.setContentsMargins(13, 0, 0, 0)   # under the note's text, past its edge
        self.zone_yes = button("Use PC time zone")
        self.zone_yes.clicked.connect(lambda: self.model.answer_clock_zone(True))
        self.zone_no = button("Keep PSP's")
        self.zone_no.clicked.connect(lambda: self.model.answer_clock_zone(False))
        zb.addWidget(self.zone_yes)
        zb.addWidget(self.zone_no)
        zb.addStretch(1)
        zl.addLayout(zb)
        self.status_card.body.addWidget(self.zone_note)
        # the memory stick check's result: one line, with the next step
        self.health_row = QWidget()
        hrow = QHBoxLayout(self.health_row)
        hrow.setContentsMargins(0, 0, 0, 0)
        hrow.setSpacing(theme.sp(2))
        self.health_note = edge_note("ok", "")
        hrow.addWidget(self.health_note, 1)
        self.health_usb = button("Open as USB drive", "card")
        self.health_usb.setToolTip("Switch the PSP to USB drive mode, then check (and if needed repair) the file system")
        self.health_usb.clicked.connect(lambda: self.model.deep_check())
        hrow.addWidget(self.health_usb, 0, Qt.AlignmentFlag.AlignTop)
        self.health_fix = button("Repair…", "check")
        self.health_fix.clicked.connect(lambda: self.model.repair_card())
        hrow.addWidget(self.health_fix, 0, Qt.AlignmentFlag.AlignTop)
        self.health_names = button("Fix names…", "check")
        self.health_names.setToolTip("Rename files a computer copied under names PSP games can't open")
        self.health_names.clicked.connect(self._fix_names)
        hrow.addWidget(self.health_names, 0, Qt.AlignmentFlag.AlignTop)
        self.status_card.body.addWidget(self.health_row)
        # where PSPURP sits on the stick: PSP/GAME itself or a category folder (Game Categories / ARK: CAT_<name>)
        self.install_row = QWidget()
        irow = QHBoxLayout(self.install_row)
        irow.setContentsMargins(0, 0, 0, 0)
        irow.setSpacing(theme.sp(1))
        ilabel = QLabel("Install location on the PSP:")
        ilabel.setObjectName("Muted")
        irow.addWidget(ilabel)
        irow.addWidget(QLabel("PSP/GAME/"))
        self.install_combo = QComboBox()
        self.install_combo.setAccessibleName("Install location on the PSP")
        self.install_combo.setToolTip("Put PSPURP inside an XMB category folder (CAT_…, for Game Categories or "
                                      "ARK). PSPURP moves with its games and saves.")
        self.install_combo.activated.connect(self._install_picked)
        irow.addWidget(self.install_combo)
        # PSP Go only: internal storage (ef0:) or the Memory Stick (ms0:)
        self.storage_label = QLabel("Storage:")
        self.storage_label.setObjectName("Muted")
        irow.addWidget(self.storage_label)
        self.storage_combo = QComboBox()
        self.storage_combo.setAccessibleName("PSP Go storage")
        self.storage_combo.setToolTip("Where PSPURP lives on the PSP Go: its internal storage or the Memory Stick. "
                                      "Moving copies PSPURP with its games and saves over the PSP Go's USB "
                                      "connection (both drives on this PC).")
        from pspurp.core.pspurp import STORAGES
        for dev, name in STORAGES.items():
            self.storage_combo.addItem(name, dev)
        self.storage_combo.activated.connect(self._storage_picked)
        irow.addWidget(self.storage_combo)
        irow.addStretch(1)
        self.status_card.body.addWidget(self.install_row)
        self.install_note = edge_note("info", "", muted=True)
        self.status_card.body.addWidget(self.install_note)
        self.actions = ResponsiveRow()
        self.usb_btn = button("Open as USB drive", "card")
        self.usb_btn.setToolTip("Switch the PSP from the link to USB drive mode (the PSP shows “USB mode”)")
        self.usb_btn.clicked.connect(self.model.connect_usb)
        self.eject_btn = button("Eject", "eject")
        self.eject_btn.clicked.connect(self.model.disconnect)
        self.folder_btn = button("Open card folder", "folder")
        self.folder_btn.clicked.connect(self.model.open_card_folder)
        self.check_btn = button("Check memory stick", "check")
        self.check_btn.setToolTip("Read the whole memory stick and look for missing or damaged game files "
                                  "(USB drive mode: the file system too)")
        self.check_btn.clicked.connect(self.model.check_card)
        self.pick_btn = button("Choose memory stick folder…", "folder")
        self.pick_btn.clicked.connect(self._choose_folder)
        for b in (self.usb_btn, self.eject_btn, self.folder_btn, self.check_btn, self.pick_btn):
            self.actions.add(b, compact=True)
        self.actions.add_stretch()
        self.status_card.body.addWidget(self.actions)
        lay.addWidget(self.status_card)
        self._lay = lay   # set_device_panel() slots the 'Your PSP' card in right below the connection card

        # --- changes ---
        self.changes_card = Card(margin=theme.sp(4), spacing=theme.sp(2))
        crow = QHBoxLayout()
        crow.setSpacing(theme.sp(2))
        self.changes_title = section_label("Changes")
        crow.addWidget(self.changes_title, 0, Qt.AlignmentFlag.AlignVCenter)
        crow.addStretch(1)
        self.sync_btn = primary_button("Sync", "sync")
        self.sync_btn.clicked.connect(self._sync_clicked)
        crow.addWidget(self.sync_btn)
        self.changes_card.body.addLayout(crow)
        # the running sync (bar, step, numbers, Stop): shows on the click itself, before the model answers
        self.progress = SyncProgressPanel()
        self.progress.stop_requested.connect(self._stop_clicked)
        self.progress.hide()
        self.stop_btn = self.progress.stop_btn
        self.changes_card.body.addWidget(self.progress)
        self._starting = False
        self._start_queued = False
        self._shown_summary = None
        self._start_grace = QTimer(self)
        self._start_grace.setSingleShot(True)
        self._start_grace.setInterval(START_GRACE_MS)
        self._start_grace.timeout.connect(self._start_over)
        # the last sync's result, until closed or the next sync
        self.summary_box = SyncSummaryBox()
        self.summary_box.dismissed.connect(self.model.dismiss_summary)
        self.summary_box.hide()
        self.changes_card.body.addWidget(self.summary_box)
        self.lead = muted_label("")
        self.changes_card.body.addWidget(self.lead)
        self.battery_note = edge_note("warn", "")       # the PSP's battery low before / while a sync (core/battery)
        self.battery_note.hide()
        self.changes_card.body.addWidget(self.battery_note)
        self.error = QWidget()
        erow = QHBoxLayout(self.error)
        erow.setContentsMargins(0, 0, 0, 0)
        self.error_note = edge_note("danger", "")
        erow.addWidget(self.error_note, 1)
        self.error_retry = button("Try again", "sync")
        self.error_retry.clicked.connect(lambda: self.model.retry(""))
        erow.addWidget(self.error_retry, 0, Qt.AlignmentFlag.AlignTop)
        self.changes_card.body.addWidget(self.error)
        self.blocked_note = edge_note("warn", "")
        self.changes_card.body.addWidget(self.blocked_note)
        self.in_sync = edge_note("ok", "Everything is in sync. Your games, saves and players match the PSP.")
        self.changes_card.body.addWidget(self.in_sync)
        self.left_note = edge_note("warn", "")           # games this sync leaves alone, and why
        self.changes_card.body.addWidget(self.left_note)
        self.planning_note = edge_note("info", "")       # no plan yet (or it failed): never "in sync" meanwhile
        self.changes_card.body.addWidget(self.planning_note)
        self.groups_host = QWidget()
        self.groups_lay = QVBoxLayout(self.groups_host)
        self.groups_lay.setContentsMargins(0, theme.sp(1), 0, 0)
        self.groups_lay.setSpacing(theme.sp(4))
        for gid, label in GROUPS:
            g = GroupBlock(label)
            g.toggle_all.clicked.connect(lambda _c=False, gid=gid: self._toggle_group(gid))
            self.groups[gid] = g
            self.groups_lay.addWidget(g)
        self.changes_card.body.addWidget(self.groups_host)
        lay.addWidget(self.changes_card)

        # --- on your PSP ---
        self.psp_card = Card(margin=theme.sp(4), spacing=theme.sp(2))
        prow = QHBoxLayout()
        prow.setSpacing(theme.sp(2))
        prow.addWidget(section_label("On the PSP"), 0, Qt.AlignmentFlag.AlignVCenter)
        self.psp_count = QLabel()
        self.psp_count.setObjectName("Muted")
        self.psp_count.setFont(theme.pixel_font())
        prow.addWidget(self.psp_count, 0, Qt.AlignmentFlag.AlignVCenter)
        prow.addStretch(1)
        self.psp_sort = QComboBox()
        self.psp_sort.addItems(["Name", "Size"])
        self.psp_sort.setAccessibleName("Sort games on the PSP")
        self.psp_sort.currentIndexChanged.connect(lambda _i: self._render_on_psp())
        prow.addWidget(self.psp_sort)
        self.psp_remove_btn = button("Remove selected", "trash")
        self.psp_remove_btn.setToolTip("Queue the ticked games for removal: they go at the next Sync")
        self.psp_remove_btn.clicked.connect(lambda: self._ask_remove(sorted(self.psp_picked)))
        prow.addWidget(self.psp_remove_btn)
        self.psp_card.body.addLayout(prow)
        self.psp_note = muted_label("")
        self.psp_card.body.addWidget(self.psp_note)
        self.psp_error = edge_note("danger", "")
        self.psp_card.body.addWidget(self.psp_error)
        self.psp_rows_host = QWidget()
        self.psp_rows_lay = QVBoxLayout(self.psp_rows_host)
        self.psp_rows_lay.setContentsMargins(0, 0, 0, 0)
        self.psp_rows_lay.setSpacing(0)
        self.psp_card.body.addWidget(self.psp_rows_host)
        lay.addWidget(self.psp_card)

        # --- recent ---
        self.recent_card = Card(margin=theme.sp(4), spacing=theme.sp(1))
        self.recent_card.body.addWidget(section_label("Recent"))
        self.recent_lay = QVBoxLayout()
        self.recent_lay.setSpacing(theme.sp(1))
        self.recent_card.body.addLayout(self.recent_lay)
        lay.addWidget(self.recent_card)
        lay.addStretch(1)

        m = self.model
        m.status_changed.connect(self._render_status)
        m.status_changed.connect(self._render_changes)
        m.changes_changed.connect(self._render_changes)
        m.item_changed.connect(self._render_item)
        m.sync_changed.connect(self._render_changes)
        m.sync_changed.connect(self._render_install)
        m.history_changed.connect(self._render_history)
        m.error_changed.connect(self._render_changes)
        m.clock_changed.connect(self._render_clock)
        m.on_psp_changed.connect(self._render_on_psp)
        m.health_changed.connect(self._render_health)
        m.install_changed.connect(self._render_install)
        m.status_changed.connect(self._render_install)
        m.status_changed.connect(self._render_on_psp)
        m.status_changed.connect(self._render_clock)
        m.progress_changed.connect(self._render_progress)
        m.summary_changed.connect(self._render_summary)
        # "2 min ago" keeps moving without anything else changing
        self.clock = QTimer(self)
        self.clock.setInterval(30_000)
        self.clock.timeout.connect(lambda: (self._render_status(), self._render_history()))
        self.clock.start()
        # row progress arrives per chunk the sync writes: rows + the lead line render at most ~10 times a second
        self._dirty_rows: set[str] = set()
        self._throttle = QTimer(self)
        self._throttle.setSingleShot(True)
        self._throttle.setInterval(ITEM_RENDER_MS)
        self._throttle.timeout.connect(self._flush_items)
        self.render()

    # --- sync start / progress / result ------------------------------------
    def _sync_clicked(self) -> None:
        """Feedback first, work second: the panel shows and paints, then (next event loop turn) the model starts
        (it may wait for the planner's lock or look at the plan first)."""
        self._starting = True
        self._start_queued = True
        self.summary_box.hide()
        self.progress.start()
        self.progress.show()
        self.sync_btn.hide()
        self._start_grace.start()
        QTimer.singleShot(0, self._start_sync)

    def _start_sync(self) -> None:
        if self._start_queued:          # not stopped before it began
            self._start_queued = False
            self.model.sync()

    def _stop_clicked(self) -> None:
        if self._start_queued:          # Stop before the sync began: it never starts
            self._start_queued = False
            self._starting = False
            self._render_lead()
            return
        self.model.cancel()

    def _start_over(self) -> None:
        if self._starting:
            self._starting = False
            self._render_lead()

    def _render_progress(self) -> None:
        m = self.model
        st = m.progress_stats
        c = m.change(st.item) if st is not None and st.item else None
        self.progress.set_progress(st, m.progress_message, c.title if c is not None else "")

    def _render_summary(self) -> None:
        if self.model.summary is not None:
            self._starting = False      # a sync that ended before the page saw it start
        self._render_lead()

    # --- rendering ----------------------------------------------------------
    def set_device_panel(self, panel: QWidget) -> None:
        """Show the 'Your PSP' card (model, firmware, CFW, modding wizard) below the connection card. Its owner
        keeps feeding it; the panel hides itself while no memory stick is known."""
        self._lay.insertWidget(self._lay.indexOf(self.status_card) + 1, panel)

    def render(self) -> None:
        self.auto.blockSignals(True)
        self.auto.setChecked(self.model.auto_sync)
        self.auto.blockSignals(False)
        self._render_status()
        self._render_changes()
        self._render_history()
        self._render_clock()
        self._render_on_psp()
        self._render_install()

    repairing = False      # main_window: a memory stick repair runs (the classic page's fsck / chkdsk)

    def set_repairing(self, on: bool) -> None:
        self.repairing = on
        self._render_health()

    def _render_health(self) -> None:
        h, s = self.model.health, self.model.status
        connected = s.connection != NOT_CONNECTED
        busy = h.checking or self.repairing
        text = ("Repairing the memory stick… don't unplug" if self.repairing else
                "Checking the memory stick…" if h.checking else h.text)
        self.health_note.label.setText(text)
        kind = "info" if busy else (h.kind or "ok")
        self.health_note.set_kind(kind)
        self.health_row.setVisible((connected or self.repairing) and bool(text))
        self.health_usb.setVisible(h.needs_usb and not busy and s.connection == LINK
                                   and self.model.can("connect_usb"))
        self.health_fix.setVisible(h.can_repair and not busy and s.connection == USB
                                   and self.model.can("repair_card"))
        self.health_names.setVisible(bool(h.bad_names) and not busy and s.connection == USB)

    NAME_LINES = 12

    def _fix_names(self) -> None:
        """"Fix names…": the list (card_names.scan, nothing renamed yet) → confirm → rename → what happened."""
        from pspurp.core.errors import PSPURPError
        from .widgets import show_error, show_info
        fixes = self.model.name_fixes()
        fixable = [f for f in fixes if f.fixable]
        if not fixable:
            show_info(self, "Nothing to rename", "No names in the game folders need fixing any more.")
            self.model.check_card()
            return
        short = lambda p: p.rsplit("/", 1)[-1]  # noqa: E731
        lines = name_list([f"• {short(f.old)} → {short(f.new)}{'/' if f.is_dir else ''}" for f in fixable],
                          self.NAME_LINES, "\n")
        spare = sum(1 for f in fixes if f.stand_in)
        stuck = len(fixes) - len(fixable) - spare
        text = ("A computer copied these files into the game folders under names PSP games can't open. Renaming "
                "gives them the names the PSP looks for; on a computer they look garbled (the PSP stores "
                "“café” as “cafﾃｩ”).\n\n" + lines
                + (f"\n\n{plural(stuck, 'name')} the PSP can't store at all (e.g. accented letters next to kanji) "
                   "stay as they are." if stuck else "")
                + (f"\n\n{plural(spare, 'more file')} won't be renamed: the PSP uses the copies PSPURP wrote."
                   if spare else ""))
        if not self._confirm(f"Rename {plural(len(fixable), 'file name')}?", text, "Rename"):
            return
        try:
            done = self.model.fix_names(fixes)
        except PSPURPError as e:
            show_error(self, str(e))
            return
        ok = sum(1 for f in done if f.result in ("renamed", "duplicate removed", "merged"))
        kept = [f for f in done if f.result.startswith("kept")]
        msg = f"{plural(ok, 'name')} fixed."
        if kept:
            msg += ("\n\nLeft as they were (a file with the right name is there already and differs):\n"
                    + name_list([f"• {f.old}" for f in kept], self.NAME_LINES, "\n"))
        show_info(self, "File names fixed" if ok else "No names changed", msg)

    TOP_LEVEL = "(top level)"
    NEW_CATEGORY = "New category…"

    def _render_install(self) -> None:
        inst = self.model.install
        s = self.model.status
        known = bool(inst.where)
        self.install_row.setVisible(known)
        cats = list(inst.categories)
        if inst.category and inst.category not in cats:
            cats.append(inst.category)
        items = [self.TOP_LEVEL] + sorted(cats, key=str.lower) + [self.NEW_CATEGORY]
        cb = self.install_combo
        cb.blockSignals(True)
        cb.clear()
        cb.addItems(items)
        cb.setCurrentIndex(items.index(inst.category) if inst.category else 0)
        cb.blockSignals(False)
        cb.setEnabled(s.connection != NOT_CONNECTED and not self.model.syncing and not inst.waiting_usb)
        go = inst.go and bool(inst.storage)
        self.storage_label.setVisible(go)
        self.storage_combo.setVisible(go)
        sc = self.storage_combo
        sc.blockSignals(True)
        sc.setCurrentIndex(max(sc.findData(inst.storage), 0))
        sc.blockSignals(False)
        sc.setEnabled(cb.isEnabled())
        self.install_note.label.setText(inst.note)
        self.install_note.setVisible(bool(inst.note))

    def _storage_picked(self, index: int) -> None:
        dev = self.storage_combo.itemData(index)
        if not dev or dev == self.model.install.storage:
            self._render_install()
            return
        name = self.storage_combo.itemText(index)
        if not self._confirm("Move PSPURP", f"Move PSPURP to the PSP Go's {name}? Its games, saves and players "
                             "are copied over, then removed from the other drive. This needs the PSP Go's USB "
                             "connection (XMB: Settings › USB Connection) with the Memory Stick in.", "Move"):
            self._render_install()
            return
        self.model.move_storage(dev)
        self._render_install()

    def _install_picked(self, index: int) -> None:
        from pspurp.core import pspurp as base
        text = self.install_combo.itemText(index)
        cur = self.model.install.category
        if text == self.NEW_CATEGORY:
            name = ask_text(self, "New category", "Category name (the folder is CAT_<name>):", ok="Create")
            cat = base.category_name(name) if name else ""
            if not cat:
                self._render_install()
                return
        else:
            cat = "" if text == self.TOP_LEVEL else text
        if cat.lower() == cur.lower():
            self._render_install()
            return
        where = f"PSP/GAME/{cat}/PSPURP" if cat else "PSP/GAME/PSPURP"
        usb = self.model.status.connection == LINK
        if not self._confirm("Move PSPURP", f"Move PSPURP to {where}? Its games, saves and players move with it."
                             + (" The PSP switches to USB drive mode for the move." if usb else "")
                             + (" On the PSP, the PSPURP icon then shows in that category." if cat else ""),
                             "Move"):
            self._render_install()
            return
        self.model.move_install(cat)
        self._render_install()

    def _render_clock(self) -> None:
        c, connected = self.model.clock, self.model.status.connection != NOT_CONNECTED
        self.clock_line.setText(c.line)
        self.clock_row.setVisible(bool(c.line) and connected)
        self.clock_fix.setVisible(c.off and c.can_fix)
        self.clock_notice.label.setText(c.notice)
        self.clock_notice.setVisible(bool(c.notice) and connected)
        self.zone_text.label.setText(c.suggestion)
        self.zone_note.setVisible(bool(c.suggestion) and connected)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        for c in (self.howto, self.status_card, self.changes_card, self.psp_card, self.recent_card):
            c.update()

    def retheme(self) -> None:
        self.dot.update()
        for w in self.psp_rows.values():
            w.retheme()
        self.render()

    def _render_status(self) -> None:
        s = self.model.status
        never = not s.ever_connected and s.connection == NOT_CONNECTED and not s.storage_closed
        self.howto.setVisible(never)
        self.status_card.setVisible(not never)
        if never:
            return
        connected = s.connection != NOT_CONNECTED
        head, kind = connection_text(s)
        if self.model.syncing:
            kind = "accent"
        self.dot.set_kind(kind)
        self.conn.setText(head)
        self.seen.setText("·  its memory stick isn't open yet" if s.storage_closed and not connected else
                          "" if connected or s.busy else (f"·  last seen {ago(s.last_seen)}" if s.last_seen else ""))
        if s.battery is not None and connected:
            low = s.battery <= 15
            self.battery.set(f"Battery {s.battery}%" + (" · charging" if s.charging else ""),
                             "danger" if low and not s.charging else "warn" if s.battery <= 30 else "ok")
            self.battery.setVisible(True)
        else:
            self.battery.setVisible(False)
        self.running.setText(f"Playing {s.running}" if s.running else "")
        self.running.setVisible(bool(s.running) and connected)
        self.card_chip.setText(f"Memory stick “{s.card_label}”" if s.card_label else "")
        self.card_chip.setVisible(bool(s.card_label))
        self.space.setVisible(s.total_bytes > 0)
        if s.total_bytes:
            add = self.model.selected_bytes() if connected else 0
            self.space.set_space(s.free_bytes, s.total_bytes, extra_needed=add)
            if not connected:
                self.space.label.setText(self.space.label.text() + " (when last seen)")
        self.no_link_note.setVisible(s.no_link and s.connection == USB)
        self.usb_btn.setVisible((s.connection == LINK or s.storage_closed) and not s.busy and self.model.can("connect_usb"))
        self.usb_btn.setText("Open memory stick" if s.storage_closed and not connected else "Connect as USB drive")
        self.actions.set_text(self.usb_btn, self.usb_btn.text())
        self.eject_btn.setVisible(connected and not s.busy and self.model.can("disconnect", s.connection))
        self.eject_btn.setText("Eject" if s.connection == USB else "Disconnect")
        self.eject_btn.setToolTip("Finish writing and unmount the memory stick so it can be unplugged safely"
                                  if s.connection == USB else "End the link; the PSP goes back to its menu")
        self.folder_btn.setVisible(bool(s.card_folder) and connected)
        self.check_btn.setVisible(connected and not self.model.syncing)
        self.check_btn.setEnabled(not self.model.health.checking)
        self._render_health()
        self.pick_btn.setVisible(not connected and not s.busy and not s.storage_closed)
        for b in (self.usb_btn, self.eject_btn):
            b.setEnabled(not self.model.syncing)
        self.actions.set_text(self.eject_btn, self.eject_btn.text())

    def _render_changes(self) -> None:
        m, s = self.model, self.model.status
        connected = s.connection != NOT_CONNECTED
        changes = m.changes
        # rows: keep the widgets of keys still there, make new ones, drop the rest
        keys = {c.key for c in changes}
        for k in [k for k in self.rows if k not in keys]:
            self.rows.pop(k).deleteLater()
        # every show / hide inside the visible page re-lays it out (~5 ms each with ~200 rows): when many rows
        # change at once (a sync starts or ends), change them while their host is hidden, then show it again
        moved = sum(1 for c in changes if (r := self.rows.get(c.key)) is None or r._shown != c
                    or r.syncing != m.syncing)
        bulk = moved > BULK_ROWS and self.groups_host.isVisible()
        if bulk:
            bar = self.scroll.verticalScrollBar()
            pos = bar.value()
            self.setUpdatesEnabled(False)
            self.groups_host.hide()
        for gid, g in self.groups.items():
            mine = [c for c in changes if c.group == gid]
            for i, c in enumerate(mine):
                row = self.rows.get(c.key)
                if row is None:
                    row = ChangeRow(c, g)          # parented at once: never a stray top-level window
                    row.toggled.connect(m.set_selected)
                    row.retry_requested.connect(m.retry)
                    row.rebuild_requested.connect(self._rebuild)
                    row.cancel_rebuild_requested.connect(m.cancel_rebuild)
                    self.rows[c.key] = row
                if g.rows_lay.indexOf(row) != i:
                    g.rows_lay.insertWidget(i, row)
                row.set_change(c, m.syncing)
            g.setVisible(bool(mine))
            n_sel = sum(1 for c in mine if c.selected and not c.blocked)
            g.count.setText(f"{n_sel} of {len(mine)}")      # one count format everywhere: "n of m"
            pickable = tick_rows(mine)
            g.toggle_all.setText("Untick all" if pickable and all(c.selected for c in pickable) else "Tick all")
            g.toggle_all.setVisible(self.group_toggles and len(pickable) > 1 and not m.syncing)
        self.groups_host.setVisible(bool(changes))
        if bulk:
            self.setUpdatesEnabled(True)
            if changes:
                self.scroll.widget().layout().activate()
                bar.setValue(pos)
        planning = getattr(m, "planning", "")
        left = list(getattr(m, "left_out", None) or []) if connected and not m.error else []
        self.left_note.label.setText(left_out_text(left))
        self.left_note.setVisible(bool(left))
        self.in_sync.setVisible(not changes and connected and not m.error and not planning and not left)
        self.planning_note.label.setText(planning)
        self.planning_note.setVisible(bool(planning) and connected and not changes and not m.error)
        # the running game holds its own folder
        blocked = [c for c in changes if c.blocked]
        if blocked and s.running:
            self.blocked_note.label.setText(
                f"{s.running} is running on the PSP, so PSPURP leaves its folder alone. "
                + ("Quit the game on the PSP and it syncs by itself." if m.auto_sync
                   else "Quit the game on the PSP, then press Sync."))
        self.blocked_note.setVisible(bool(blocked and s.running))
        self.error.setVisible(bool(m.error))
        self.error_note.label.setText(m.error)
        self._render_lead()
        self.changes_card.update()   # a full repaint: rows come and go, the card's old frame must not linger
        self.changes_card.setVisible(bool(changes) or connected or bool(m.error)
                                     or s.ever_connected)
        if s.total_bytes and connected:
            self._render_space()

    def _render_lead(self) -> None:
        """The heading, the lead line and the Sync / Stop buttons (no row work)."""
        m, s = self.model, self.model.status
        connected = s.connection != NOT_CONNECTED
        changes = m.changes
        sel = [c for c in m.selected() if c.state != DONE]   # rows the last sync finished wait for the next plan
        nbytes = sum(c.size_bytes for c in sel)
        self.changes_title.setText("Changes" if connected or not changes else "Next time you plug in")
        if m.syncing or m.error:
            self._starting = False
        running = m.syncing or self._starting
        if m.syncing:
            # the numbers (files, MB, rate, time left) are on the progress panel: this line says which item
            active = [c for c in changes if c.state in (WAITING, RUNNING, DONE, FAILED)]
            done = sum(1 for c in active if c.state in (DONE, FAILED))
            lead = (f"Syncing {min(done + 1, len(active))} of {items(len(active))}. " if len(active) > 1 else "") \
                + "Keep the PSP connected."
        elif self._starting:
            lead = "Keep the PSP connected."
        elif not changes:
            lead = "" if connected else "Nothing waiting. Your library and the PSP matched when it was last seen."
        elif s.storage_closed:
            lead = "Open PSPURP on the PSP and these are ready to sync."
        elif not connected:
            lead = ("These sync by themselves when the PSP connects." if m.auto_sync
                    else "Untick anything you don't want; press Sync once the PSP is connected.")
        else:
            lead = "Untick anything you'd rather leave for later. PSP saves are backed up before anything replaces them."
        self.lead.setText(lead)
        self.lead.setVisible(bool(lead))
        bw = low_battery_warning(s.battery, s.charging, s.ac, 0 if running else nbytes, s.wifi) \
            if connected and (changes or running) else ""
        self.battery_note.label.setText(bw)
        self.battery_note.setVisible(bool(bw))
        if running and self.progress.isHidden():     # (own flag: isVisible() is False while the page is hidden)
            self.progress.start("Preparing…")
        self.progress.setVisible(running)
        if m.summary is not None and m.summary is not self._shown_summary:
            self.summary_box.show_summary(m.summary)
        self._shown_summary = m.summary
        self.summary_box.setVisible(m.summary is not None and not running)
        self.sync_btn.setVisible(connected and bool(changes) and not running)
        self.sync_btn.setEnabled(bool(sel) and not s.busy)
        eta = duration(m.estimate_seconds(nbytes, sum(c.files for c in sel))) if nbytes else ""
        self.sync_btn.setText(sync_label(sel, nbytes, eta))
        self.sync_btn.setAccessibleName(self.sync_btn.text())

    def _render_space(self) -> None:
        """The free-space bar: what the ticked changes add, what ticked removals (and games picked under On your PSP)
        would free."""
        m, s = self.model, self.model.status
        if not s.total_bytes or s.connection == NOT_CONNECTED:
            return
        net, headroom, freed = sync_space(m, self.psp_picked)
        added = net + headroom
        if m.syncing:
            added = freed = 0
        self.space.set_space(s.free_bytes, s.total_bytes, extra_needed=added, freed=freed)

    def _render_on_psp(self) -> None:
        m, s = self.model, self.model.status
        connected = s.connection != NOT_CONNECTED
        rows = list(m.on_psp)
        if self.psp_sort.currentIndex() == 1:
            rows.sort(key=lambda r: (-r.size_bytes, r.title.lower()))
        else:
            rows.sort(key=lambda r: r.title.lower())
        keys = {r.key for r in rows}
        if self.model.card_key() != self.picked_card:          # another PSP: his picks were for the first one
            self.psp_picked.clear()
            self.picked_card = self.model.card_key()
        self.psp_picked &= keys
        for k in [k for k in self.psp_rows if k not in keys]:
            self.psp_rows.pop(k).deleteLater()
        for i, r in enumerate(rows):
            w = self.psp_rows.get(r.key)
            if w is None:
                w = OnPspRowWidget(r, self.psp_rows_host)
                w.toggled.connect(self._psp_pick)
                w.action.connect(self._psp_action)
                self.psp_rows[r.key] = w
            if self.psp_rows_lay.indexOf(w) != i:
                self.psp_rows_lay.insertWidget(i, w)
            w.set_row(r)
            w.check.blockSignals(True)
            w.check.setChecked(r.key in self.psp_picked)
            w.check.blockSignals(False)
            w.check.setVisible(connected and not r.removal)
            w.menu_btn.setEnabled(connected and not m.syncing and not s.busy)
            w.setEnabled(True)
        total = sum(r.size_bytes for r in rows)
        self.psp_count.setText(f"{len(rows)}  ·  {human_size(total)}" if rows else "")
        if not connected and rows:
            when = ago(m.on_psp_as_of) if m.on_psp_as_of else ""
            note = f"As of {when}, when the PSP was last connected. Connect it to remove or move games." if when \
                else "When the PSP was last connected. Connect it to remove or move games."
        elif not rows:
            note = ("Reading the PSP's games…" if getattr(self.model, "planning", "") else "No games on the PSP yet.") \
                if connected else "Connect the PSP to see its games."
        else:
            note = ("Remove games to make room: they go at the next Sync (saves are backed up or kept, as each "
                    "game's menu says).")
        self.psp_note.setText(note)
        self.psp_error.label.setText(m.on_psp_error)
        self.psp_error.setVisible(bool(m.on_psp_error))
        self.psp_remove_btn.setVisible(connected)
        self.psp_remove_btn.setEnabled(bool(self.psp_picked) and not m.syncing)
        self.psp_remove_btn.setText(f"Remove {len(self.psp_picked)} selected" if self.psp_picked else "Remove selected")
        self.psp_sort.setVisible(len(rows) > 1)
        self.psp_card.setVisible(bool(rows) or connected)
        self._render_space()

    def _psp_pick(self, key: str, on: bool) -> None:
        (self.psp_picked.add if on else self.psp_picked.discard)(key)
        self.psp_remove_btn.setEnabled(bool(self.psp_picked) and not self.model.syncing)
        self.psp_remove_btn.setText(f"Remove {len(self.psp_picked)} selected" if self.psp_picked else "Remove selected")
        self._render_space()

    def _psp_action(self, key: str, what: str) -> None:
        row = next((r for r in self.model.on_psp if r.key == key), None)
        if row is None:
            return
        if what == "remove":
            self._ask_remove([key])
        elif what == "cancel":
            self.model.cancel_removal(key)
        elif what == "add":
            self.model.add_to_library(key)
        elif what == "rebuild":
            self._rebuild(row.game_id)
        elif what == "cancel_rebuild":
            self.model.cancel_rebuild(row.game_id)
        elif what == "move":
            text = (f"“{row.title}” is copied into your library on this PC now. At the next Sync it is removed "
                    "from the PSP; its saves come along as the game's first backup.")
            card = self.model.card_key()
            if self._confirm("Move to PC", text, "Move to PC"):
                self.model.add_to_library(key, then_remove=True, card=card)

    def _rebuild(self, game_id: str) -> None:
        """A game whose original download PSPURP doesn't have: the user picks it, the rest is the same."""
        title = self.model.rebuild_needs_file(game_id)
        if not title:
            self.model.rebuild(game_id)
            return
        from .storage_ui import pick_original
        if path := pick_original(self, title):
            self.model.rebuild(game_id, path)

    def _ask_remove(self, keys: list) -> None:
        rows = [r for r in self.model.on_psp if r.key in keys and not r.removal]
        if not rows:
            return
        card = self.model.card_key()
        with_saves = [r for r in rows if r.saves]
        strangers = [r for r in with_saves if not r.in_library]
        if len(rows) == 1:
            r = rows[0]
            title = f"Remove “{r.title}” from the PSP?"
            text = (f"It is removed at the next Sync ({human_size(r.size_bytes)} freed)."
                    + (" It stays in your library and isn't copied back unless you tick it." if r.in_library else ""))
            if not r.saves:
                text += " It has no saves on the PSP."
            else:
                text += (f"\n\nIts {plural(r.saves, 'save file')} stay on the PSP unless you tick "
                         "“Also delete saves”" + (": then they are backed up to this PC first (Saves page)."
                                                  if r.in_library else
                                                  ". It isn't in your library, so deleted saves can't be backed up."))
        else:
            title = f"Remove {len(rows)} games from the PSP?"
            text = (f"They are removed at the next Sync ({human_size(sum(r.size_bytes for r in rows))} freed).\n\n"
                    + name_list([f"• {r.title}: " + (plural(r.saves, "save file") if r.saves else "no saves")
                                 for r in rows], self.NAME_LINES, "\n"))
            if with_saves:
                text += ("\n\nSaves stay on the PSP unless you tick “Also delete saves”: then the saves of library "
                         "games are backed up to this PC first (Saves page).")
                if strangers:
                    text += (" " + name_list([f"“{r.title}”" for r in strangers], 4)
                             + (" isn't" if len(strangers) == 1 else " aren't")
                             + " in your library, so deleted saves can't be backed up.")
        if not with_saves:
            ok, delete_saves = self._confirm(title, text, "Remove at next Sync"), False
        else:
            n = sum(r.saves for r in with_saves)
            ok, delete_saves = self._confirm_check(
                title, text, "Remove at next Sync", f"Also delete saves ({plural(n, 'save file')})")
        if ok:
            self.model.remove_from_psp([r.key for r in rows], delete_saves=delete_saves, card=card)
            self.psp_picked -= {r.key for r in rows}
            self._render_on_psp()

    def _confirm(self, title: str, text: str, ok: str) -> bool:
        return confirm(self, title, text, ok)

    def _confirm_check(self, title: str, text: str, ok: str, check: str) -> tuple[bool, bool]:
        """A confirm with one tick box, off by default (Remove: "Also delete saves"). Returns (ok, ticked)."""
        return confirm_check(self, title, text, ok, check,
                             tip="Off: the saves stay on the memory stick, so the game finds them again when it "
                                 "comes back")

    def _render_item(self, key: str) -> None:
        """One row's state / progress moved. The first change renders at once; more within ITEM_RENDER_MS wait
        and render together (leading + trailing edge), so a sync's flood of progress events stays cheap."""
        self._dirty_rows.add(key)
        if not self._throttle.isActive():
            self._flush_items()

    def _flush_items(self) -> None:
        if not self._dirty_rows:
            return
        keys, self._dirty_rows = self._dirty_rows, set()
        m = self.model
        for key in keys:
            row, c = self.rows.get(key), m.change(key)
            if row is not None and c is not None:
                row.set_change(c, m.syncing)
        if m.syncing:
            self._render_lead()      # "Syncing 2 of 4 items"
        self._throttle.start()

    def _render_history(self) -> None:
        while self.recent_lay.count():
            it = self.recent_lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        hist = self.model.history[:4]
        for h in hist:
            if h.stopped:
                text, kind = f"Stopped after {items(h.count)}", "warn"
            elif h.failed:
                text, kind = f"Synced {items(h.count)}, {h.failed} didn't", "danger"
            else:
                text, kind = f"Synced {items(h.count)}", "ok"
            self.recent_lay.addWidget(edge_note(kind, f"{text}  ·  {ago(h.when)}"))
        self.recent_card.setVisible(bool(hist))

    # --- actions --------------------------------------------------------------
    def _auto_toggled(self, on: bool) -> None:
        self.model.set_auto_sync(on)
        self._render_changes()

    def _toggle_group(self, gid: str) -> None:
        mine = tick_rows(c for c in self.model.changes if c.group == gid)
        on = not all(c.selected for c in mine)
        for c in mine:
            self.model.set_selected(c.key, on)

    def _choose_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Pick the top folder of the memory stick")
        if d:
            self.model.choose_folder(d)
