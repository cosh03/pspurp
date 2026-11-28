"""Shared building blocks: chips, cards, drop zone, empty state, progress panel, friendly dialogs."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable, Sequence

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QFont, QPainter, QPixmap
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QMessageBox, QProgressBar,
                               QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget)

from rpg_pocket.core import GameStatus, SyncState, human_size

from . import icons, theme


# ---------------------------------------------------------------- text helpers
def title_label(text: str) -> QLabel:
    lb = QLabel(text)
    lb.setObjectName("Title")
    return lb


def subtitle_label(text: str) -> QLabel:
    lb = QLabel(text)
    lb.setObjectName("Subtitle")
    lb.setWordWrap(True)
    return lb


def muted_label(text: str) -> QLabel:
    lb = QLabel(text)
    lb.setObjectName("Muted")
    lb.setWordWrap(True)
    return lb


def section_label(text: str) -> QLabel:
    lb = QLabel(text)
    lb.setObjectName("SectionTitle")
    return lb


def primary_button(text: str, icon_name: str | None = None) -> QPushButton:
    b = QPushButton(text)
    b.setObjectName("Primary")
    if icon_name:
        b.setIcon(icons.icon(icon_name, 18, theme.tokens().accent_text))
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


def button(text: str, icon_name: str | None = None, kind: str = "") -> QPushButton:
    b = QPushButton(text)
    if kind:
        b.setObjectName(kind)
    if icon_name:
        b.setIcon(icons.icon(icon_name, 18, theme.tokens().danger if kind == "Danger" else None))
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


def hline() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.HLine)
    f.setStyleSheet(f"color: {theme.tokens().border};")
    return f


# ---------------------------------------------------------------- chips
CHIP_STYLES: dict[str, tuple[str, str]] = {}


def chip_colors(kind: str) -> tuple[str, str]:
    """(foreground, background) for a chip kind: ok / warn / danger / info / neutral."""
    t = theme.tokens()
    return {
        "ok": (t.ok, t.ok_soft), "warn": (t.warn, t.warn_soft), "danger": (t.danger, t.danger_soft),
        "info": (t.info, t.info_soft), "accent": (t.accent, t.accent_soft),
    }.get(kind, (t.text_muted, t.surface_alt))


def status_chip_kind(status: GameStatus) -> str:
    return {GameStatus.READY: "ok", GameStatus.NEEDS_RTP: "warn", GameStatus.WARNINGS: "warn"}.get(status, "neutral")


def sync_chip(state: SyncState) -> tuple[str, str]:
    """Plain label + kind for a sync state."""
    return {
        SyncState.SYNCED: ("On PSP, up to date", "ok"),
        SyncState.NOT_ON_PSP: ("Not on PSP", "neutral"),
        SyncState.OUTDATED: ("On PSP, needs update", "warn"),
        SyncState.ONLY_ON_PSP: ("Only on PSP", "info"),
    }[state]


class Chip(QLabel):
    def __init__(self, text: str = "", kind: str = "neutral", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.set_kind(kind)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def set_kind(self, kind: str) -> None:
        fg, bg = chip_colors(kind)
        self.setStyleSheet(f"QLabel {{ color: {fg}; background: {bg}; border-radius: 9px; padding: 2px 9px; "
                           f"font-size: 8.5pt; font-weight: 600; }}")

    def set(self, text: str, kind: str) -> None:
        self.setText(text)
        self.set_kind(kind)


def paint_chip(p: QPainter, x: int, y: int, text: str, kind: str, font: QFont) -> int:
    """Paint a chip inside an item delegate; returns its width."""
    fg, bg = chip_colors(kind)
    f = QFont(font)
    f.setPointSizeF(max(7.5, font.pointSizeF() - 1.5))
    f.setBold(True)
    p.setFont(f)
    fm = p.fontMetrics()
    w = fm.horizontalAdvance(text) + 16
    h = fm.height() + 4
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(bg))
    p.drawRoundedRect(x, y, w, h, h / 2, h / 2)
    p.setPen(QColor(fg))
    p.drawText(x, y, w, h, Qt.AlignmentFlag.AlignCenter, text)
    return w


# ---------------------------------------------------------------- containers
class Card(QFrame):
    """A rounded surface panel."""

    def __init__(self, parent: QWidget | None = None, margin: int = 16, spacing: int = 10) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(margin, margin, margin, margin)
        self.body.setSpacing(spacing)


class EmptyState(QWidget):
    """Big friendly placeholder with an icon, a message and an optional action button."""

    def __init__(self, icon_name: str, headline: str, text: str, action: str | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.setSpacing(10)
        ic = QLabel()
        ic.setPixmap(icons.pixmap(icon_name, 56, theme.tokens().text_muted))
        ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(ic)
        h = QLabel(headline)
        h.setObjectName("Title")
        h.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(h)
        t = subtitle_label(text)
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # A centred layout sizes children by sizeHint, which ignores word wrap: fix the width so the
        # wrapped height is computed for the width the text really gets
        t.setFixedWidth(400)
        t.setMinimumHeight(t.heightForWidth(400))
        lay.addWidget(t, 0, Qt.AlignmentFlag.AlignHCenter)
        self.button: QPushButton | None = None
        if action:
            self.button = primary_button(action, "plus")
            lay.addSpacing(8)
            lay.addWidget(self.button, 0, Qt.AlignmentFlag.AlignHCenter)


def local_paths(event) -> list[Path]:
    md = event.mimeData()
    if not md.hasUrls():
        return []
    return [Path(u.toLocalFile()) for u in md.urls() if u.isLocalFile()]


class DropZone(QFrame):
    """Large dashed area that accepts dropped files/folders and hosts browse buttons."""

    dropped = Signal(list)   # list[Path]

    def __init__(self, text: str = "Drop a game here", hint: str = "A game folder, or a .zip / .7z / .rar / .lzh / installer .exe",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DropZone")
        self.setAcceptDrops(True)
        self.setMinimumHeight(220)
        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.setSpacing(8)
        self.icon = QLabel()
        self.icon.setPixmap(icons.pixmap("download", 44, theme.tokens().accent))
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.icon)
        t = QLabel(text)
        t.setObjectName("Title")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(t)
        self.hint = subtitle_label(hint)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.hint)
        self.buttons = QHBoxLayout()
        self.buttons.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.buttons.setSpacing(10)
        lay.addSpacing(6)
        lay.addLayout(self.buttons)

    def _set_active(self, on: bool) -> None:
        self.setProperty("active", "true" if on else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def dragEnterEvent(self, e: QDragEnterEvent) -> None:
        if local_paths(e):
            e.acceptProposedAction()
            self._set_active(True)

    def dragLeaveEvent(self, e: QEvent) -> None:
        self._set_active(False)

    def dropEvent(self, e: QDropEvent) -> None:
        self._set_active(False)
        paths = local_paths(e)
        if paths:
            e.acceptProposedAction()
            self.dropped.emit(paths)


class SpaceBar(QWidget):
    """Free-space bar for a memory stick: used / free, coloured when it gets tight."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.bar = QProgressBar()
        self.bar.setObjectName("SpaceBar")
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(10)
        self.label = muted_label("")
        lay.addWidget(self.bar)
        lay.addWidget(self.label)

    def set_space(self, free: int, total: int, extra_needed: int = 0) -> None:
        used = max(0, total - free)
        frac = (used + extra_needed) / total if total else 0
        self.bar.setValue(int(min(frac, 1.0) * 1000))
        tight = frac > 0.9
        full = extra_needed > free
        self.bar.setProperty("tight", "true" if tight and not full else "false")
        self.bar.setProperty("full", "true" if full else "false")
        self.bar.style().unpolish(self.bar)
        self.bar.style().polish(self.bar)
        text = f"{human_size(free)} free of {human_size(total)}"
        if extra_needed:
            text += f" · this needs {human_size(extra_needed)}"
        self.label.setText(text)


class ProgressPanel(QWidget):
    """Progress bar + step message + Cancel button, bound to a Job."""

    cancel_requested = Signal()

    def __init__(self, parent: QWidget | None = None, cancellable: bool = True) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.message = QLabel("Starting…")
        self.message.setWordWrap(True)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(12)
        lay.addWidget(self.message)
        lay.addWidget(self.bar)
        row = QHBoxLayout()
        row.addStretch(1)
        self.cancel_btn = button("Cancel")
        self.cancel_btn.setVisible(cancellable)
        self.cancel_btn.clicked.connect(self._cancel)
        row.addWidget(self.cancel_btn)
        lay.addLayout(row)

    def _cancel(self) -> None:
        self.cancel_btn.setEnabled(False)
        self.message.setText("Stopping…")
        self.cancel_requested.emit()

    def reset(self) -> None:
        self.cancel_btn.setEnabled(True)
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)
        self.message.setText("Starting…")

    def update_progress(self, fraction: float, message: str) -> None:
        if fraction < 0:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(fraction * 1000))
        if message:
            self.message.setText(message)


class ResultBanner(QWidget):
    """Icon + headline + text, for "done" screens (ok / warn / danger)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)
        self.icon = QLabel()
        self.icon.setFixedSize(44, 44)
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(4)
        self.headline = QLabel()
        self.headline.setObjectName("SectionTitle")
        self.headline.setWordWrap(True)
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        col.addWidget(self.headline)
        col.addWidget(self.text)
        lay.addLayout(col, 1)

    def show_result(self, kind: str, headline: str, text: str) -> None:
        fg, bg = chip_colors(kind)
        name = {"ok": "check", "warn": "warning", "danger": "cross"}.get(kind, "info")
        self.icon.setPixmap(icons.pixmap(name, 26, fg))
        self.icon.setStyleSheet(f"background: {bg}; border-radius: 22px;")
        self.headline.setText(headline)
        self.text.setText(text)
        self.text.setVisible(bool(text))


# ---------------------------------------------------------------- dialogs
def show_error(parent: QWidget | None, message: str, details: str = "", title: str = "That didn't work") -> None:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setText(title)
    box.setInformativeText(message)
    if details:
        box.setDetailedText(details)
    box.setStandardButtons(QMessageBox.StandardButton.Ok)
    box.exec()


def show_info(parent: QWidget | None, title: str, message: str) -> None:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle(title)
    box.setText(title)
    box.setInformativeText(message)
    box.exec()


def confirm(parent: QWidget | None, title: str, message: str, yes: str = "Continue", destructive: bool = False) -> bool:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question if not destructive else QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setText(title)
    box.setInformativeText(message)
    ok = box.addButton(yes, QMessageBox.ButtonRole.AcceptRole if not destructive else QMessageBox.ButtonRole.DestructiveRole)
    box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(ok)
    box.exec()
    return box.clickedButton() is ok


class ToolIconButton(QToolButton):
    def __init__(self, icon_name: str, tooltip: str, checkable: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setIcon(icons.icon(icon_name, 18))
        self.setIconSize(QSize(18, 18))
        self.setToolTip(tooltip)
        self.setCheckable(checkable)
        self.setAutoRaise(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        t = theme.tokens()
        self.setStyleSheet(f"QToolButton {{ border-radius: 6px; padding: 5px; }} QToolButton:hover {{ background: {t.surface_alt}; }}"
                           f"QToolButton:checked {{ background: {t.accent_soft}; }}")


def pixmap_from_file(path: Path, size: QSize | None = None) -> QPixmap:
    pm = QPixmap(str(path))
    if pm.isNull():
        pm = QPixmap(144, 80)
        pm.fill(QColor(theme.tokens().surface_alt))
    if size is not None:
        pm = pm.scaled(size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return pm
