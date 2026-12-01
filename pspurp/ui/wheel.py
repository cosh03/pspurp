"""One mouse-wheel feel for every list, grid and scroll area in the app.

Qt's item views in ScrollPerPixel mode scroll three "single steps" per wheel notch, and their single step
follows the item height, so a grid of large tiles jumped about three rows per notch. This app-wide event
filter scrolls every QAbstractScrollArea viewport by STEP pixels per notch (about a third of a tile row)
and passes trackpad pixel deltas through 1:1 for smooth scrolling. Item views are switched to
ScrollPerPixel the first time they are scrolled. Ctrl+wheel and widgets that are not scroll-area
viewports (combo boxes, spin boxes) are left alone; at the end of its range a view lets the event go on to
its parent, as Qt does.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QAbstractItemView, QAbstractScrollArea, QApplication, QScrollBar

STEP = 48       # px per wheel notch (120 angle units)
NOTCH = 120


def wheel_pixels(angle_y: int, angle_x: int, pixel_y: int, pixel_x: int) -> tuple[int, int]:
    """(dy, dx) in pixels for one wheel event: trackpad pixel deltas as they are, notches times STEP."""
    if pixel_y or pixel_x:
        return pixel_y, pixel_x
    return round(angle_y * STEP / NOTCH), round(angle_x * STEP / NOTCH)


def _move(bar: QScrollBar, delta: int) -> bool:
    if not delta or bar.maximum() <= bar.minimum():
        return False
    v = bar.value()
    nv = max(bar.minimum(), min(bar.maximum(), v - delta))
    if nv == v:
        return False        # at the end: let the parent scroll
    bar.setValue(nv)
    return True


class WheelFilter(QObject):
    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if e.type() != QEvent.Type.Wheel:
            return False
        area = obj.parent() if obj is not None else None
        if not isinstance(area, QAbstractScrollArea) or area.viewport() is not obj:
            return False
        from PySide6.QtCore import Qt
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            return False
        if isinstance(area, QAbstractItemView):
            if area.verticalScrollMode() != QAbstractItemView.ScrollMode.ScrollPerPixel:
                area.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            if area.horizontalScrollMode() != QAbstractItemView.ScrollMode.ScrollPerPixel:
                area.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        a, p = e.angleDelta(), e.pixelDelta()
        dy, dx = wheel_pixels(a.y(), a.x(), p.y(), p.x())
        if e.modifiers() & Qt.KeyboardModifier.ShiftModifier and not dx:
            dx, dy = dy, 0
        vbar, hbar = area.verticalScrollBar(), area.horizontalScrollBar()
        if dy and vbar.maximum() <= vbar.minimum() and not dx:
            dx, dy = dy, 0     # a horizontal-only strip (Discover's rows): the wheel scrolls it sideways
        moved = _move(vbar, dy) | _move(hbar, dx)
        if moved:
            e.accept()
        return moved


_filter: WheelFilter | None = None


def install(app: QApplication) -> None:
    global _filter
    if _filter is None:
        _filter = WheelFilter(app)
        app.installEventFilter(_filter)
