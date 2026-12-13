"""Small pieces of the Discover details panel: screenshot thumbnails + viewer, "More by this developer" cards."""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from . import icons, theme
from .widgets import button, muted_label


def scaled_for(widget: QWidget, pm: QPixmap, size: QSize, crop: bool = True) -> QPixmap:
    """``pm`` scaled to ``size`` *device* pixels (sharp on HiDPI screens), tagged with the screen's pixel ratio."""
    dpr = widget.devicePixelRatioF() if widget is not None else 1.0
    target = QSize(max(1, round(size.width() * dpr)), max(1, round(size.height() * dpr)))
    mode = Qt.AspectRatioMode.KeepAspectRatioByExpanding if crop else Qt.AspectRatioMode.KeepAspectRatio
    out = pm.scaled(target, mode, Qt.TransformationMode.SmoothTransformation)
    out.setDevicePixelRatio(dpr)
    return out


class Thumb(QToolButton):
    """One screenshot thumbnail (rounded, cropped); click to enlarge."""

    SIZE = QSize(92, 64)

    def __init__(self, url: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.url = url
        self.pm: Optional[QPixmap] = None
        self.setFixedSize(self.SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Enlarge")
        self.setAutoRaise(True)

    def sizeHint(self) -> QSize:  # noqa: N802 - FlowLayout places items by their size hint
        return self.size()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.size()

    def set_pixmap(self, pm: Optional[QPixmap]) -> None:
        self.pm = pm if pm is not None and not pm.isNull() else None
        self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        t = theme.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = self.rect().adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRect(r)
        p.setClipPath(path)
        p.fillRect(r, QColor(t.surface_alt))
        if self.pm is not None:
            s = scaled_for(self, self.pm, r.size())
            w, h = s.width() / s.devicePixelRatio(), s.height() / s.devicePixelRatio()
            p.drawPixmap(int(r.x() + (r.width() - w) / 2), int(r.y() + (r.height() - h) / 2), s)
        else:
            ic = icons.pixmap("image", 20, t.border)
            p.drawPixmap(r.center().x() - 10, r.center().y() - 10, ic)
        if self.underMouse() or self.hasFocus():
            p.setClipping(False)
            p.setPen(QColor(t.accent))
            p.drawRect(r)


class ScreenshotViewer(QDialog):
    """The screenshots one at a time, large: ← / → (or the buttons) to step, Esc to close."""

    def __init__(self, urls: list, index: int, pixmap_for: Callable[[str], Optional[QPixmap]], title: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title or "Screenshots")
        self.urls, self.index, self.pixmap_for = list(urls), index, pixmap_for
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 12)
        lay.setSpacing(10)
        self.image = QLabel()
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setMinimumSize(360, 260)
        self.image.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        lay.addWidget(self.image, 1)
        row = QHBoxLayout()
        self.prev_btn = button("Previous", "back", kind="Flat")
        self.prev_btn.clicked.connect(lambda: self.step(-1))
        row.addWidget(self.prev_btn)
        row.addStretch(1)
        self.counter = muted_label("")
        self.counter.setWordWrap(False)
        row.addWidget(self.counter)
        row.addStretch(1)
        self.next_btn = button("Next", kind="Flat")
        self.next_btn.clicked.connect(lambda: self.step(1))
        row.addWidget(self.next_btn)
        lay.addLayout(row)
        for b in (self.prev_btn, self.next_btn):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)   # the arrow keys belong to the viewer
            b.setVisible(len(self.urls) > 1)          # one picture: nothing to step to
        self.resize(640, 560)
        self.show_index(index)

    def show_index(self, i: int) -> None:
        if not self.urls:
            return
        self.index = i % len(self.urls)
        self.counter.setText(f"{self.index + 1} of {len(self.urls)}")
        self.refresh()

    def refresh(self) -> None:
        pm = self.pixmap_for(self.urls[self.index]) if self.urls else None
        if pm is None or pm.isNull():
            self.image.setPixmap(QPixmap())
            self.image.setText("Loading…")
            return
        self.image.setText("")
        self.image.setPixmap(scaled_for(self.image, pm, self.image.size(), crop=False))

    def step(self, d: int) -> None:
        self.show_index(self.index + d)

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() in (Qt.Key.Key_Left, Qt.Key.Key_Up):
            self.step(-1)
        elif e.key() in (Qt.Key.Key_Right, Qt.Key.Key_Down, Qt.Key.Key_Space):
            self.step(1)
        else:
            super().keyPressEvent(e)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self.refresh()


class MiniCard(QPushButton):
    """A small game card ("More by this developer"): cover + title. Click shows the game in the panel."""

    picked = Signal(object)
    COVER = QSize(108, 86)   # two per row in the narrowest panel

    def __init__(self, game, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.game = game
        self.pm: Optional[QPixmap] = None
        self.setObjectName("MiniCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(game.title)
        self.setFixedSize(self.COVER.width() + 12, self.COVER.height() + 34)
        self.setFlat(True)
        self.clicked.connect(lambda: self.picked.emit(self.game))

    def sizeHint(self) -> QSize:  # noqa: N802 - FlowLayout places items by their size hint
        return self.size()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.size()

    def set_pixmap(self, pm: Optional[QPixmap]) -> None:
        self.pm = pm if pm is not None and not pm.isNull() else None
        self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        t = theme.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.underMouse():
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t.surface_alt))
            p.drawRect(self.rect())
        cr = self.rect().adjusted(6, 6, -6, 0)
        cr.setHeight(self.COVER.height())
        path = QPainterPath()
        path.addRect(cr)
        p.save()
        p.setClipPath(path)
        p.fillRect(cr, QColor(t.surface_alt))
        if self.pm is not None:
            s = scaled_for(self, self.pm, cr.size())
            w, h = s.width() / s.devicePixelRatio(), s.height() / s.devicePixelRatio()
            p.drawPixmap(int(cr.x() + (cr.width() - w) / 2), int(cr.y() + (cr.height() - h) / 2), s)
        else:
            ic = icons.pixmap("image", 22, t.border)
            p.drawPixmap(cr.center().x() - 11, cr.center().y() - 11, ic)
        p.restore()
        p.setPen(QColor(t.text))
        fm = p.fontMetrics()
        p.drawText(cr.x(), cr.bottom() + 6, cr.width(), fm.height() + 2, Qt.AlignmentFlag.AlignLeft,
                   fm.elidedText(self.game.title, Qt.TextElideMode.ElideRight, cr.width()))
