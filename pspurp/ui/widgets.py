"""Shared building blocks: chips, cards, drop zone, empty state, progress panel, friendly dialogs."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable, Sequence

from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QBrush, QColor, QDragEnterEvent, QDropEvent, QFont, QGuiApplication, QPainter, QPainterPath,
                           QPixmap)
from PySide6.QtWidgets import (QAbstractButton, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QMessageBox, QProgressBar,
                               QPushButton, QScrollArea, QSizePolicy, QToolButton, QVBoxLayout, QWidget)

from pspurp.core import GameStatus, SyncState, human_size

from . import icons, theme


# ---------------------------------------------------------------- text helpers
def title_label(text: str, wrap: bool = False) -> QLabel:
    """A dialog / page title. ``wrap`` for one that holds a name (a game title): a long one wraps instead of setting
    the dialog's minimum width past the screen."""
    if wrap:
        return WrapLabel(text, name="Title")
    lb = QLabel(text)
    lb.setObjectName("Title")
    return lb


def subtitle_label(text: str) -> QLabel:
    return WrapLabel(text, name="Subtitle")


def name_list(names: Iterable[str], limit: int = 8, sep: str = ", ") -> str:
    """At most ``limit`` names, then "and N more": a big library must not make a message taller than the screen."""
    names = list(names)
    if len(names) <= limit:
        return sep.join(names)
    rest = len(names) - limit
    return sep.join(names[:limit]) + (f"\n…and {rest} more" if "\n" in sep else f" and {rest} more")


def muted_label(text: str) -> QLabel:
    return WrapLabel(text, name="Muted")


def warn_label(text: str) -> QLabel:
    """Warning text in the theme's warn colour (a stylesheet rule, so it follows a theme switch)."""
    return WrapLabel(text, name="Warn")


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


ZWSP = "​"


def soft_wrap(text: str, every: int = 18) -> str:
    """Give very long unbroken runs (URLs, hashes) break opportunities so a wrapped label never
    becomes wider than its panel. Zero-width spaces are invisible and copy out harmlessly."""
    out = []
    for word in text.split(" "):
        if len(word) > every * 1.5:
            word = ZWSP.join(word[i:i + every] for i in range(0, len(word), every))
        out.append(word)
    return " ".join(out)


class WrapLabel(QLabel):
    """A word-wrapping label that follows its container's width instead of dictating it.

    A plain wrapped QLabel still reports the longest word as its minimum width, which is what
    pushes side panels and scroll areas into horizontal scrolling. This one reports a minimum
    width of 1 and breaks long runs itself."""

    def __init__(self, text: str = "", parent: QWidget | None = None, name: str = "") -> None:
        super().__init__(parent)
        if name:
            self.setObjectName(name)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.setText(text)

    PREFERRED_MAX = 520   # prefer one line up to this width, then wrap

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        # (an explicit setMinimumWidth would make QLabel compute its *size hint* at that width, which
        # turns every wrapped label into a 40px-wide tower; overriding the hint keeps the natural one)
        return QSize(1, self.fontMetrics().height())

    def sizeHint(self) -> QSize:  # noqa: N802
        # QLabel's own hint for wrapped text is a squarish heuristic that makes short notes wrap into
        # narrow towers in button rows; prefer the one-line width (capped), wrapping only when needed
        if not self.text():
            return super().sizeHint()
        one_line = self.fontMetrics().boundingRect(self.text().replace(ZWSP, "")).width()
        m = self.contentsMargins()
        w = min(one_line + m.left() + m.right() + 2, self.PREFERRED_MAX)
        return QSize(w, max(self.heightForWidth(w), self.fontMetrics().height()))

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(soft_wrap(text) if text and "<" not in text else text)


class CoverView(QWidget):
    """A picture that scales to the width it is given (keeping its shape), never wider than its panel."""

    def __init__(self, ratio: float = 250 / 315, radius: int = 8, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ratio = ratio
        self.radius = radius
        self.pixmap: QPixmap | None = None
        self.placeholder: QPixmap | None = None
        self.setMinimumWidth(1)
        sp = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        sp.setHeightForWidth(True)
        self.setSizePolicy(sp)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, w: int) -> int:  # noqa: N802
        return max(60, int(w * self.ratio))

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(315, self.heightForWidth(315))

    def set_pixmap(self, pm: QPixmap | None, placeholder: QPixmap | None = None) -> None:
        self.pixmap = pm if pm is not None and not pm.isNull() else None
        self.placeholder = placeholder
        self.updateGeometry()
        self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        from PySide6.QtGui import QPainterPath
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = self.rect()
        path = QPainterPath()
        path.addRect(r)
        p.setClipPath(path)
        p.fillRect(r, QColor(theme.tokens().surface_alt))
        pm = self.pixmap
        if pm is not None:   # scaled in device pixels: sharp on HiDPI screens
            dpr = self.devicePixelRatioF()
            scaled = pm.scaled(QSize(round(r.width() * dpr), round(r.height() * dpr)), Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            scaled.setDevicePixelRatio(dpr)
            w, h = scaled.width() / dpr, scaled.height() / dpr
            p.drawPixmap(int(r.x() + (r.width() - w) / 2), int(r.y() + (r.height() - h) / 2), scaled)
        elif self.placeholder is not None:
            ph = self.placeholder
            p.drawPixmap(r.center().x() - ph.width() // 2, r.center().y() - ph.height() // 2, ph)
        p.end()


class VScrollArea(QScrollArea):
    """A scroll area that only ever scrolls vertically: its content is always exactly as wide as the
    viewport, and grows in height from heightForWidth (wrapped text)."""

    def __init__(self, content: QWidget | None = None, frame: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        if not frame:
            self.setFrameShape(QFrame.Shape.NoFrame)
            self.viewport().setAutoFillBackground(False)
            self.setStyleSheet("QScrollArea { background: transparent; }")
        self.setMinimumWidth(1)
        self.viewport().installEventFilter(self)
        if content is not None:
            self.setWidget(content)

    def setWidget(self, w: QWidget) -> None:  # noqa: N802
        w.setMinimumWidth(1)   # an explicit minimum wins over the layout's minimumSizeHint
        super().setWidget(w)

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if obj is self.viewport() and e.type() == QEvent.Type.Resize and self.widget() is not None:
            self.widget().setMaximumWidth(max(1, self.viewport().width()))
        return super().eventFilter(obj, e)


def scrolling_page(content: QWidget, buttons: QHBoxLayout | None = None, spacing: int = 12) -> QWidget:
    """A dialog page whose content scrolls vertically when the window is short, with the button row
    pinned at the bottom. Content never gets squashed below its natural height."""
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(spacing)
    lay.addWidget(VScrollArea(content), 1)
    if buttons is not None:
        lay.addLayout(buttons)
    return page


def hline() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.HLine)
    f.setStyleSheet(f"color: {theme.tokens().border};")
    return f


# ---------------------------------------------------------------- page layout (one spacing scale, theme.sp)
def page_layout(page: QWidget) -> QVBoxLayout:
    """The main layout of a sidebar page: the same margins and block spacing on every page."""
    lay = QVBoxLayout(page)
    lay.setContentsMargins(*theme.PAGE_MARGINS)
    lay.setSpacing(theme.PAGE_GAP)
    return lay


DIALOG_MARGINS = (24, 22, 24, 20)     # left, top, right, bottom of every dialog


def dialog_layout(dlg: QWidget, spacing: int = 12) -> QVBoxLayout:
    """The main layout of a dialog: the same roomy margins in every one (the style's ~9 px put text at the edge)."""
    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(*DIALOG_MARGINS)
    lay.setSpacing(spacing)
    return lay


def dialog_header(title: str | QLabel, subtitle: str | QLabel | None = None, wrap: bool = False) -> QVBoxLayout:
    """A dialog's heading, the same in every dialog: the title, then a muted line saying what the dialog does.
    ``wrap`` for a title that holds a name (a game or list title)."""
    col = QVBoxLayout()
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(theme.TITLE_GAP)
    col.addWidget(title_label(title, wrap=wrap) if isinstance(title, str) else title)
    if subtitle is not None:
        col.addWidget(subtitle_label(subtitle) if isinstance(subtitle, str) else subtitle)
    return col


def cancel_button(dlg: QDialog, text: str = "Cancel") -> QPushButton:
    """The dialog's way out (Cancel / Close): rejects the dialog; goes first in dialog_footer."""
    b = button(text)
    b.clicked.connect(dlg.reject)
    return b


def dialog_footer(*main: QWidget, cancel: QWidget | None = None, left: Sequence[QWidget] = ()) -> QHBoxLayout:
    """A dialog's button row, the same in every dialog: Cancel / Close on the left (then any side actions), the
    main button(s) on the right."""
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    for w in ((cancel,) if cancel is not None else ()) + tuple(left):
        row.addWidget(w)
    row.addStretch(1)
    for w in main:
        row.addWidget(w)
    return row


def title_block(title: str | QLabel, subtitle: str | QLabel | None = None) -> QVBoxLayout:
    """Page title with its subtitle under it, at the same distance on every page."""
    col = QVBoxLayout()
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(theme.TITLE_GAP)
    t = title_label(title) if isinstance(title, str) else title
    t.setMinimumWidth(t.sizeHint().width())   # a page title is never clipped
    col.addWidget(t)
    if subtitle is not None:
        col.addWidget(subtitle_label(subtitle) if isinstance(subtitle, str) else subtitle)
    return col


class _KeepHeight(QObject):
    """Style-sheet polishing resets a widget's minimum height (QPushButton's min-height); this puts the shared
    control height (fit_control) or its own minimum (keep_min_height) back whenever the widget is (re)polished
    and shown."""

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if e.type() in (QEvent.Type.Show, QEvent.Type.StyleChange, QEvent.Type.FontChange):
            h = obj.property("control_h")
            if h and (obj.minimumHeight() != h or obj.maximumHeight() != h):
                obj.setFixedHeight(h)
            low = obj.property("control_min_h")
            if low and obj.minimumHeight() != low:
                obj.setMinimumHeight(low)
        return False


_keep_height: _KeepHeight | None = None


def keep_min_height(w: QWidget, h: int) -> None:
    """``w.setMinimumHeight(h)`` that the style sheet's polish doesn't undo (see _KeepHeight)."""
    global _keep_height
    if _keep_height is None:
        _keep_height = _KeepHeight()
    if w.property("control_min_h") is None:
        w.installEventFilter(_keep_height)
    w.setProperty("control_min_h", h)
    w.setMinimumHeight(h)


def fit_to_screen(w: QWidget, width: int, height: int) -> None:
    """``w.resize(width, height)``, but no bigger than the screen's free area: a 1280x760 window on a 1366x768
    laptop put its bottom row (OK / Cancel) under the panel. Never below the widget's minimum size."""
    scr = w.screen() or QGuiApplication.primaryScreen()
    if scr is not None:
        free = scr.availableGeometry()
        width = min(width, free.width() - 16)
        height = min(height, free.height() - 40)    # the window manager's title bar comes on top
    w.resize(max(width, w.minimumWidth()), max(height, w.minimumHeight()))


FLASH_MS = 1500


def flash_text(btn: QPushButton, text: str = "Copied ✓", ms: int = FLASH_MS) -> None:
    """Show ``text`` on ``btn`` for ``ms``, then its own text again ("Copy log" → "Copied ✓"): a click that
    leaves no other trace gets one. A second click meanwhile restarts the wait and keeps the original text."""
    timer = getattr(btn, "_flash_timer", None)
    if timer is None:
        timer = QTimer(btn)
        timer.setSingleShot(True)
        btn._flash_timer = timer
        btn._flash_orig = btn.text()
        timer.timeout.connect(lambda: btn.setText(btn._flash_orig))
    elif not timer.isActive():
        btn._flash_orig = btn.text()
    btn.setText(text)
    timer.start(ms)


def fit_control(*widgets: QWidget) -> None:
    """Toolbar controls share one height: theme.control_height (the UI font's line plus the pad), raised to the
    tallest natural height in the group (icon + padding + border can need more than the font line when the system
    font is small, e.g. DejaVu Sans on Ubuntu), rounded up to the spacing scale."""
    global _keep_height
    if _keep_height is None:
        _keep_height = _KeepHeight()
    h = theme.control_height()
    for w in widgets:
        w.ensurePolished()   # the style sheet's padding / min-height count in the size hint
        h = max(h, w.sizeHint().height())
    h = -(-h // theme.UNIT) * theme.UNIT
    for w in widgets:
        w.setFixedHeight(h)
        if isinstance(w, QToolButton):
            w.setFixedWidth(h)
        if w.property("control_h") is None:
            w.installEventFilter(_keep_height)
        w.setProperty("control_h", h)


def fit_text_width(w: QWidget, *texts: str, extra: int = 0) -> int:
    """Minimum width from font metrics: the widest of ``texts`` plus ``extra`` (icons, padding, arrows)."""
    fm = w.fontMetrics()
    need = max((fm.horizontalAdvance(t) for t in texts), default=0) + extra
    w.setMinimumWidth(need)
    return need


class ResponsiveRow(QWidget):
    """A toolbar row that never clips: when the full labels don't fit, buttons added with ``compact=True`` turn
    icon-only (their label moves to the tooltip). Widths come from font metrics, so the switch point is exact."""

    def __init__(self, parent: QWidget | None = None, spacing: int | None = None) -> None:
        super().__init__(parent)
        self.lay = QHBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(theme.BAR_GAP if spacing is None else spacing)
        self._compactable: list[QAbstractButton] = []
        self.compact = False

    def add(self, w: QWidget, stretch: int = 0, compact: bool = False) -> QWidget:
        self.lay.addWidget(w, stretch)
        if compact and isinstance(w, QAbstractButton):
            w.setProperty("full_text", w.text())
            w.setProperty("tip", w.toolTip())
            self._compactable.append(w)
        return w

    def add_stretch(self, n: int = 1) -> None:
        self.lay.addStretch(n)

    def set_text(self, b: QAbstractButton, text: str) -> None:
        """Change a compactable button's label (kept for when there is room again)."""
        b.setProperty("full_text", text)
        b.setText("" if self.compact else text)
        b.setToolTip(text if self.compact else (b.property("tip") or ""))
        self._apply()

    @staticmethod
    def _full_width(w: QWidget) -> int:
        if isinstance(w, QAbstractButton) and w.property("full_text") is not None:
            fm = w.fontMetrics()
            icon = w.iconSize().width() + theme.sp(2) if not w.icon().isNull() else 0
            return fm.horizontalAdvance(w.property("full_text")) + icon + theme.sp(8)
        return max(w.minimumSizeHint().width(), w.minimumWidth())

    def needed(self, compact: bool) -> int:
        total, n = 0, 0
        for i in range(self.lay.count()):
            w = self.lay.itemAt(i).widget()
            if w is None or w.isHidden():
                continue
            n += 1
            if compact and w in self._compactable:
                total += (w.property("control_h") or theme.control_height()) + theme.sp(1)
            else:
                total += self._full_width(w)
        return total + max(0, n - 1) * self.lay.spacing()

    def _apply(self) -> None:
        compact = self.width() < self.needed(False)
        if compact == self.compact and all((b.text() == "") == compact for b in self._compactable):
            return
        self.compact = compact
        for b in self._compactable:
            full = b.property("full_text") or ""
            b.setText("" if compact else full)
            b.setToolTip(full if compact else (b.property("tip") or ""))
            if compact:
                b.setMinimumWidth((b.property("control_h") or theme.control_height()) + theme.sp(1))
            else:
                b.setMinimumWidth(0)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(self.needed(True), super().minimumSizeHint().height())

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self._apply()

    def event(self, e) -> bool:
        if e.type() == QEvent.Type.LayoutRequest:   # a button was shown / hidden
            self._apply()
        return super().event(e)

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self._apply()


class FitGrid(QObject):
    """Card grids that fill their width exactly: as many columns as fit cards of at least ``min_card`` px, then the
    cards stretch so the row ends at the scroll bar (equal gaps across and down, theme.GRID_GAP).

    ``delegate.cell`` gets the cell size (card + gap) and ``card_height(width)`` gives a card's height for its width
    (covers keep their shape). The scroll bar's room is always kept, so showing it never re-flows the grid."""

    def __init__(self, view, delegate, min_card: int, card_height, gap: int | None = None) -> None:
        super().__init__(view)
        self.view, self.delegate, self.min_card, self.card_height = view, delegate, min_card, card_height
        self.gap = theme.GRID_GAP if gap is None else gap
        view.setSpacing(0)
        view.installEventFilter(self)
        self.refit()

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if e.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.refit()
        return False

    def columns(self, avail: int) -> int:
        return max(1, avail // (self.min_card + self.gap))

    def refit(self) -> None:
        v = self.view
        if v.viewMode() != v.ViewMode.IconMode:
            return
        sb = v.verticalScrollBar()
        avail = v.width() - 2 * v.frameWidth() - max(sb.sizeHint().width(), 0)
        if avail <= 0:
            return
        cols = self.columns(avail)
        cell_w = avail // cols
        cell = QSize(cell_w, self.card_height(cell_w - self.gap) + self.gap)
        if getattr(self.delegate, "cell", None) != cell or v.gridSize() != cell:
            self.delegate.cell = cell
            v.setGridSize(cell)
            v.doItemsLayout()


# ---------------------------------------------------------------- chips
CHIP_STYLES: dict[str, tuple[str, str]] = {}


def chip_colors(kind: str) -> tuple[str, str]:
    """(foreground, background) for a chip kind: ok / warn / danger / info / neutral."""
    t = theme.tokens()
    return {
        "ok": (t.ok, t.ok_soft), "warn": (t.warn, t.warn_soft), "danger": (t.danger, t.danger_soft),
        "info": (t.info, t.info_soft), "accent": (t.accent, t.accent_soft),
    }.get(kind, (t.text_muted, t.surface_alt))


class _EdgeBar(QFrame):
    """edge_note's coloured edge: its kind's colour, again after a theme switch (theme.retheme_all)."""

    def __init__(self, kind: str) -> None:
        super().__init__()
        self.setFixedWidth(3)
        self.set_kind(kind)

    def set_kind(self, kind: str) -> None:
        self.kind = kind
        self.setStyleSheet(f"QFrame {{ background: {chip_colors(kind)[0]}; border: none; }}")

    def retheme(self) -> None:
        self.set_kind(self.kind)


def edge_note(kind: str, text: str, muted: bool = False) -> QWidget:
    """One note with a thin coloured edge on its left (ok / warn / info / accent / danger), as in a game's
    "Will it run well?" list. ``note.label`` is its text, ``note.set_kind(kind)`` recolours the edge."""
    holder = QWidget()
    row = QHBoxLayout(holder)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(10)
    bar = _EdgeBar(kind)
    row.addWidget(bar)
    lb = WrapLabel(text, name="Muted" if muted else "")
    holder.label = lb
    holder.set_kind = bar.set_kind
    row.addWidget(lb, 1)
    return holder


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
        self.kind = kind
        fg, bg = chip_colors(kind)
        self.setObjectName("Badge")   # pixel font (theme.PIXEL_NAMES)
        self.setStyleSheet(f"QLabel {{ color: {fg}; background: {bg}; border: 1px solid {theme._mix(fg, bg, 0.5)}; padding: 3px 7px; }}")

    def set(self, text: str, kind: str) -> None:
        self.setText(text)
        self.set_kind(kind)

    def retheme(self) -> None:   # theme.retheme_all: the Theme setting changed
        self.set_kind(self.kind)


def paint_chip(p: QPainter, x: int, y: int, text: str, kind: str, font: QFont) -> int:
    """Paint a chip inside an item delegate; returns its width."""
    fg, bg = chip_colors(kind)
    return theme.paint_badge(p, x, y, text, fg, bg)


# ---------------------------------------------------------------- containers
class Card(QFrame):
    """A rounded surface panel."""

    def __init__(self, parent: QWidget | None = None, margin: int = 16, spacing: int = 10) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(margin, margin, margin, margin)
        self.body.setSpacing(spacing)


class FixedWrapLabel(WrapLabel):
    """Wrapped text at a fixed width in a centred layout (which sizes children by sizeHint, ignoring word wrap):
    its minimum height is the wrapped height, kept up to date when the font changes. The style sheet sets the
    real font only when the label is polished (first shown), after the text was measured in the default one.
    A parent narrower than ``width`` (a list's viewport in a narrow window) narrows it, so it wraps instead of
    being cut at the parent's edge."""

    MIN_W = 120

    def __init__(self, text: str, width: int, name: str = "Subtitle") -> None:
        self._fixed_w = 0
        self._watched: QWidget | None = None
        super().__init__(text, name=name)
        self._fixed_w = width
        self.setFixedWidth(width)
        self._fit()

    def _room(self) -> int:
        """The width to wrap at: ``width``, or less when the parent has less room (its layout margins off)."""
        p = self.parentWidget()
        if p is None or p.width() <= 0 or not p.isVisible():   # (unshown: its width isn't laid out yet)
            return self._fixed_w
        room = p.width()
        if p.layout() is not None:
            m = p.layout().contentsMargins()
            room -= m.left() + m.right()
        return max(min(self._fixed_w, room), min(self._fixed_w, self.MIN_W))

    def _fit(self) -> None:
        if self._fixed_w:
            w = self._room()
            if self.width() != w or self.minimumWidth() != w:
                self.setFixedWidth(w)
            self.setMinimumHeight(max(self.heightForWidth(w), 0))

    def event(self, e) -> bool:  # noqa: N802
        if e.type() == QEvent.Type.ParentChange:   # follow the new parent's width
            if self._watched is not None:
                import shiboken6
                if shiboken6.isValid(self._watched):
                    self._watched.removeEventFilter(self)
            self._watched = self.parentWidget()
            if self._watched is not None:
                self._watched.installEventFilter(self)
            self._fit()
        return super().event(e)

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if obj is self._watched and e.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self._fit()
        return False

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self._fit()

    def changeEvent(self, e) -> None:  # noqa: N802
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit()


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
        t = self.text_label = FixedWrapLabel(text, 400)
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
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

    def __init__(self, text: str = "Drop a game here", hint: str = "A game folder or file (ROM, cart, Bitsy page, .love), or a .zip / .7z / .rar / .lzh / installer .exe",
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


class _SpaceStrip(QWidget):
    """The bar itself: already used, then what a sync adds, with what it frees shown inside the used part."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(10)
        self.total = self.used = self.added = self.freed = 0
        self.state = ""

    def paintEvent(self, _e) -> None:  # noqa: N802 - Qt API
        from . import theme
        t = theme.tokens()
        p = QPainter(self)
        theme.paint_frame(p, self.rect(), t.surface_alt, t.border, theme.SP["border"], shadow=False)
        r = QRectF(self.rect().adjusted(1, 1, -1, -1))   # pixel bar: 1 px frame, square fills inside it
        p.translate(r.topLeft())
        p.setClipRect(QRectF(0, 0, r.width(), r.height()))
        if self.total > 0:
            w = r.width()
            def x(n: int) -> float:
                return min(w, max(0.0, n * w / self.total))
            used_col = {"full": t.danger, "tight": t.warn}.get(self.state, t.ok)
            keep = max(0, self.used - self.freed)
            p.fillRect(QRectF(0, 0, x(keep), r.height()), QColor(used_col))
            if self.freed:   # leaving the card: the used colour, hatched (at least 4 px so small changes show)
                fr = QRectF(min(x(keep), x(self.used) - 4), 0, max(4.0, x(self.used) - x(keep)), r.height())
                p.fillRect(fr, QColor(t.ok_soft if self.state == "" else t.warn_soft))
                p.fillRect(fr, QBrush(QColor(used_col), Qt.BrushStyle.BDiagPattern))
            if self.added:
                p.fillRect(QRectF(x(self.used), 0, max(4.0, x(self.used + self.added) - x(self.used)), r.height()),
                           QColor(t.danger if self.state == "full" else t.accent))
        p.end()


class SpaceBar(QWidget):
    """Free-space bar for a memory stick: used / free, coloured when it gets tight. A sync preview also shows
    what it adds (accent colour) and what it frees (hatched)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.bar = _SpaceStrip()
        self.label = muted_label("")
        self.label.setTextFormat(Qt.TextFormat.RichText)
        self.label.setObjectName("SpaceText")
        self.label.setFont(theme.pixel_font())   # pixel readout, like the PSP menu's storage line
        lay.addWidget(self.bar)
        lay.addWidget(self.label)

    def set_space(self, free: int, total: int, extra_needed: int = 0,
                  added: int | None = None, freed: int = 0) -> None:
        from . import theme
        t = theme.tokens()
        used = max(0, total - free)
        if added is None:
            added = extra_needed
        after = used + added - freed
        frac = max(used, after) / total if total else 0
        full = extra_needed > free
        b = self.bar
        b.total, b.used, b.added, b.freed = total, used, added, freed
        b.state = "full" if full else ("tight" if frac > 0.9 else "")
        b.update()
        text = f"{human_size(free)} free of {human_size(total)}"
        parts = []
        if added:
            parts.append(f'<span style="color:{t.danger if full else t.accent}">■</span> adds {human_size(added)}')
        if freed:
            parts.append(f"▨ frees {human_size(freed)}")
        if parts:
            text += " · " + " · ".join(parts) + f" · {human_size(max(0, total - after))} free afterwards"
        self.label.setText(text)


class ProgressPanel(QWidget):
    """Progress bar + step message + Cancel button, bound to a Job."""

    cancel_requested = Signal()

    def __init__(self, parent: QWidget | None = None, cancellable: bool = True) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.message = WrapLabel("Starting…")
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
        self.headline = WrapLabel(name="DetailTitle")
        self.text = WrapLabel()
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        col.addWidget(self.headline)
        col.addWidget(self.text)
        lay.addLayout(col, 1)

    def show_result(self, kind: str, headline: str, text: str) -> None:
        fg, bg = chip_colors(kind)
        name = {"ok": "check", "warn": "warning", "danger": "cross"}.get(kind, "info")
        self.icon.setPixmap(icons.pixmap(name, 26, fg))
        self.icon.setStyleSheet(f"background: {bg}; border: 2px solid {fg};")
        self.headline.setText(headline)
        self.text.setText(text)
        self.text.setVisible(bool(text))


class NoticeBar(QWidget):
    """One line under the pages that never takes the focus (the itch.io auto-match note's look): a chip, the text,
    an optional action button and a close cross. ``hide_after`` ms hides it on its own (0 = stays)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(28, 6, 28, 8)
        lay.setSpacing(10)
        self.chip = Chip()
        lay.addWidget(self.chip, 0, Qt.AlignmentFlag.AlignVCenter)
        self.text = WrapLabel(name="Muted")
        lay.addWidget(self.text, 1)
        self.action_btn = button("")
        self.action_btn.clicked.connect(self._action)
        lay.addWidget(self.action_btn)
        close = button("", "cross", kind="Flat")
        close.setToolTip("Hide this note")
        close.setFixedWidth(34)
        close.clicked.connect(self.hide)
        lay.addWidget(close)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self._on_action: Callable[[], None] | None = None
        self.hide()

    def show_notice(self, chip: str, kind: str, text: str, action: str = "",
                    on_action: Callable[[], None] | None = None, hide_after: int = 0) -> None:
        self.chip.set(chip, kind)
        self.text.setText(text)
        self._on_action = on_action
        self.action_btn.setText(action)
        self.action_btn.setVisible(bool(action and on_action))
        self._timer.stop()
        if hide_after:
            self._timer.start(hide_after)
        self.show()

    def _action(self) -> None:
        if self._on_action is not None:
            self._on_action()


# ---------------------------------------------------------------- dialogs
class _Reaper(QObject):
    """Frees a closed dialog once the last of its still-running jobs has finished (so their slots, e.g. clearing
    a game's busy flag, still run on it). A QObject in the UI thread: the jobs' ``finished`` reaches it queued."""

    def __init__(self, dlg: QWidget, jobs: list) -> None:
        super().__init__(dlg)
        self.dlg, self.jobs = dlg, list(jobs)
        for j in self.jobs:
            j.finished.connect(self.check)

    def check(self) -> None:
        self.jobs = [j for j in self.jobs if _job_running(j)]
        if not self.jobs:
            _delete_later(self.dlg)


def _job_running(job) -> bool:
    try:
        return job.isRunning()
    except RuntimeError:   # its C++ object is gone
        return False


def _delete_later(w: QWidget) -> None:
    import shiboken6
    if shiboken6.isValid(w):
        w.deleteLater()


def run_modal(dlg: QDialog) -> int:
    """``dlg.exec()``, then free the dialog: a dialog parented to the window lives as long as the window, so every
    one opened and closed would stay in memory (and keep getting the app's signals). Deleted later (the caller can
    still read it right after); jobs it holds that still run (attributes, or in a list/set/dict attribute) keep it
    until they finish."""
    try:
        return dlg.exec()
    finally:
        import shiboken6
        if isinstance(dlg, QObject) and shiboken6.isValid(dlg):   # (tests pass stand-in dialogs)
            from .jobs import Job
            held = []
            for v in vars(dlg).values():   # jobs as attributes, or in a list / set / dict attribute
                if isinstance(v, (list, tuple, set, frozenset)):
                    held.extend(v)
                elif isinstance(v, dict):
                    held.extend(v.values())
                else:
                    held.append(v)
            running = [j for j in held if isinstance(j, Job) and _job_running(j)]
            if running:
                _Reaper(dlg, running)
            else:
                dlg.deleteLater()


def _live_parent(parent: QWidget | None) -> QWidget | None:
    """A message for a widget that was closed meanwhile (a job's answer) has no parent rather than a crash."""
    from .jobs import alive
    return parent if alive(parent) else None


def show_error(parent: QWidget | None, message: str, details: str = "", title: str = "That didn't work") -> None:
    box = QMessageBox(_live_parent(parent))
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setText(title)
    box.setInformativeText(message)
    if details:
        box.setDetailedText(details)
    box.setStandardButtons(QMessageBox.StandardButton.Ok)
    run_modal(box)


def show_info(parent: QWidget | None, title: str, message: str) -> None:
    box = QMessageBox(_live_parent(parent))
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle(title)
    box.setText(title)
    box.setInformativeText(message)
    run_modal(box)


def confirm(parent: QWidget | None, title: str, message: str, yes: str = "Continue", destructive: bool = False,
            no: str = "Cancel") -> bool:
    """A yes/no question; True only for ``yes``. ``no`` names the other answer when it is a choice of its own
    ("Keep it shared") rather than backing out."""
    box = QMessageBox(_live_parent(parent))
    box.setIcon(QMessageBox.Icon.Question if not destructive else QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setText(title)
    box.setInformativeText(message)
    ok = box.addButton(yes, QMessageBox.ButtonRole.AcceptRole if not destructive else QMessageBox.ButtonRole.DestructiveRole)
    box.addButton(no, QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(ok)
    run_modal(box)
    return box.clickedButton() is ok


def confirm_check(parent: QWidget | None, title: str, message: str, yes: str, check: str,
                  checked: bool = False, tip: str = "") -> tuple[bool, bool]:
    """``confirm`` with one tick box under the text (e.g. "Also delete saves"). Returns (accepted, ticked)."""
    from PySide6.QtWidgets import QCheckBox
    box = QMessageBox(_live_parent(parent))
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(title)
    box.setText(title)
    box.setInformativeText(message)
    cb = QCheckBox(check)
    cb.setChecked(checked)
    if tip:
        cb.setToolTip(tip)
    box.setCheckBox(cb)
    ok = box.addButton(yes, QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(ok)
    run_modal(box)
    return box.clickedButton() is ok, cb.isChecked()


class ToolIconButton(QToolButton):
    def __init__(self, icon_name: str, tooltip: str, checkable: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.icon_name = icon_name
        self.setIconSize(QSize(18, 18))
        self.setToolTip(tooltip)
        self.setCheckable(checkable)
        self.setAutoRaise(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retheme()

    def retheme(self) -> None:
        self.setIcon(icons.icon(self.icon_name, 18))
        t = theme.tokens()
        self.setStyleSheet(f"QToolButton {{ border: 1px solid transparent; padding: 4px; }} QToolButton:hover {{ background: {t.surface_alt}; }}"
                           f"QToolButton:checked {{ background: {t.sel}; border-color: {t.edge}; }}")


def pixmap_from_file(path: Path, size: QSize | None = None) -> QPixmap:
    pm = QPixmap(str(path))
    if pm.isNull():
        pm = QPixmap(144, 80)
        pm.fill(QColor(theme.tokens().surface_alt))
    if size is not None:
        pm = pm.scaled(size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return pm


class TextPrompt(QDialog):
    """A one-field question in the app's dialog style: title, a line (or a box for ``multiline``), Cancel on the left
    and the main button on the right, which stays off while the field is empty (unless ``allow_empty``)."""

    def __init__(self, parent: QWidget | None, title: str, label: str = "", text: str = "", ok: str = "OK",
                 multiline: bool = False, allow_empty: bool = False, placeholder: str = "") -> None:
        from PySide6.QtWidgets import QLineEdit, QPlainTextEdit
        super().__init__(_live_parent(parent))
        self.setWindowTitle(title)
        self.allow_empty = allow_empty
        lay = dialog_layout(self)
        lb = subtitle_label(label) if label else None
        lay.addLayout(dialog_header(title, lb))
        if multiline:
            self.edit = QPlainTextEdit()
            self.edit.setPlainText(text)
            self.edit.setPlaceholderText(placeholder)
            self.edit.setMinimumHeight(80)
            self.edit.textChanged.connect(self._changed)
        else:
            self.edit = QLineEdit(text)
            self.edit.setPlaceholderText(placeholder)
            self.edit.selectAll()
            self.edit.textChanged.connect(self._changed)
        if lb is not None:
            lb.setBuddy(self.edit)
        lay.addWidget(self.edit)
        self.cancel_btn = cancel_button(self)
        self.cancel_btn.setAutoDefault(False)
        self.ok_btn = primary_button(ok)
        self.ok_btn.setDefault(True)          # Enter in the line answers
        self.ok_btn.clicked.connect(self.accept)
        lay.addLayout(dialog_footer(self.ok_btn, cancel=self.cancel_btn))
        self.setMinimumWidth(380)
        self.resize(420, self.sizeHint().height())
        self._changed()
        self.edit.setFocus()

    def value(self) -> str:
        from PySide6.QtWidgets import QPlainTextEdit
        t = self.edit.toPlainText() if isinstance(self.edit, QPlainTextEdit) else self.edit.text()
        return t.strip()

    def _changed(self, *_: object) -> None:
        self.ok_btn.setEnabled(self.allow_empty or bool(self.value()))

    def accept(self) -> None:
        if self.ok_btn.isEnabled():          # Enter on an empty line does nothing
            super().accept()


def ask_text(parent: QWidget | None, title: str, label: str = "", text: str = "", ok: str = "OK",
             multiline: bool = False, allow_empty: bool = False, placeholder: str = "") -> str | None:
    """Ask for a line (or a few, ``multiline``) of text. The answer stripped, or None when cancelled. Not empty
    unless ``allow_empty``."""
    dlg = TextPrompt(parent, title, label, text, ok, multiline, allow_empty, placeholder)
    if run_modal(dlg) != QDialog.DialogCode.Accepted:
        return None
    return dlg.value()
