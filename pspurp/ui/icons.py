"""Small vector icons painted at runtime (no image files needed; crisp at any DPI, recoloured per theme)."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

from . import theme

_cache: dict[tuple, QIcon] = {}


def _pen(color: QColor, w: float) -> QPen:
    pen = QPen(color, w)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _draw(name: str, p: QPainter, c: QColor, s: float) -> None:
    """Draw ``name`` into a unit box of side ``s`` (coordinates 0..24 scaled)."""
    p.scale(s / 24.0, s / 24.0)
    p.setPen(_pen(c, 2.0))
    p.setBrush(Qt.BrushStyle.NoBrush)
    if name == "plus":
        p.drawLine(QPointF(12, 5), QPointF(12, 19))
        p.drawLine(QPointF(5, 12), QPointF(19, 12))
    elif name == "grid":
        for x in (4, 13):
            for y in (4, 13):
                p.drawRoundedRect(QRectF(x, y, 7, 7), 1.5, 1.5)
    elif name == "list":
        for y in (6, 12, 18):
            p.drawLine(QPointF(9, y), QPointF(20, y))
            p.setBrush(c)
            p.drawEllipse(QPointF(4.5, y), 1.3, 1.3)
            p.setBrush(Qt.BrushStyle.NoBrush)
    elif name == "search":
        p.drawEllipse(QPointF(10.5, 10.5), 6, 6)
        p.drawLine(QPointF(15, 15), QPointF(20, 20))
    elif name == "library":
        p.drawRoundedRect(QRectF(3, 5, 5, 15), 1.2, 1.2)
        p.drawRoundedRect(QRectF(10, 5, 5, 15), 1.2, 1.2)
        p.drawLine(QPointF(17, 6), QPointF(21, 19))
    elif name == "card":  # memory stick
        path = QPainterPath()
        path.moveTo(7, 3)
        path.lineTo(17, 3)
        path.lineTo(17, 21)
        path.lineTo(7, 21)
        path.lineTo(7, 8)
        path.closeSubpath()
        p.drawPath(path)
        # Memory Stick contacts along the bottom edge (a single line read as a phone's home button)
        for x in (9.5, 12, 14.5):
            p.drawLine(QPointF(x, 17), QPointF(x, 21))
    elif name == "save":
        p.drawRoundedRect(QRectF(4, 4, 16, 16), 2, 2)
        p.drawRect(QRectF(8, 4, 8, 5))
        p.drawLine(QPointF(8, 20), QPointF(8, 15))
        p.drawLine(QPointF(8, 15), QPointF(16, 15))
        p.drawLine(QPointF(16, 15), QPointF(16, 20))
    elif name == "gear":
        p.drawEllipse(QPointF(12, 12), 3.2, 3.2)
        for i in range(8):
            p.save()
            p.translate(12, 12)
            p.rotate(i * 45)
            p.drawLine(QPointF(0, -6.5), QPointF(0, -9.5))
            p.restore()
    elif name == "export":
        p.drawLine(QPointF(12, 15), QPointF(12, 4))
        p.drawLine(QPointF(8, 8), QPointF(12, 4))
        p.drawLine(QPointF(16, 8), QPointF(12, 4))
        p.drawLine(QPointF(5, 14), QPointF(5, 20))
        p.drawLine(QPointF(5, 20), QPointF(19, 20))
        p.drawLine(QPointF(19, 20), QPointF(19, 14))
    elif name == "sync":
        path = QPainterPath()
        path.arcMoveTo(QRectF(5, 5, 14, 14), 30)
        path.arcTo(QRectF(5, 5, 14, 14), 30, 150)
        p.drawPath(path)
        path = QPainterPath()
        path.arcMoveTo(QRectF(5, 5, 14, 14), 210)
        path.arcTo(QRectF(5, 5, 14, 14), 210, 150)
        p.drawPath(path)
        p.drawLine(QPointF(17.5, 3.5), QPointF(17.5, 7.5))
        p.drawLine(QPointF(17.5, 7.5), QPointF(13.5, 7.5))
        p.drawLine(QPointF(6.5, 20.5), QPointF(6.5, 16.5))
        p.drawLine(QPointF(6.5, 16.5), QPointF(10.5, 16.5))
    elif name == "check":
        p.setPen(_pen(c, 2.6))
        p.drawLine(QPointF(5, 12.5), QPointF(10, 17.5))
        p.drawLine(QPointF(10, 17.5), QPointF(19, 7))
    elif name == "warning":
        path = QPainterPath()
        path.moveTo(12, 4)
        path.lineTo(21, 20)
        path.lineTo(3, 20)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(12, 10), QPointF(12, 14.5))
        p.setBrush(c)
        p.drawEllipse(QPointF(12, 17.3), 1.1, 1.1)
    elif name == "cross":
        p.drawLine(QPointF(7, 7), QPointF(17, 17))
        p.drawLine(QPointF(17, 7), QPointF(7, 17))
    elif name == "folder":
        path = QPainterPath()
        path.moveTo(3, 7)
        path.lineTo(9, 7)
        path.lineTo(11, 9.5)
        path.lineTo(21, 9.5)
        path.lineTo(21, 19)
        path.lineTo(3, 19)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "file":
        path = QPainterPath()
        path.moveTo(6, 3)
        path.lineTo(14, 3)
        path.lineTo(18, 7)
        path.lineTo(18, 21)
        path.lineTo(6, 21)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(14, 3), QPointF(14, 7))
        p.drawLine(QPointF(14, 7), QPointF(18, 7))
    elif name == "back":
        p.drawLine(QPointF(19, 12), QPointF(6, 12))
        p.drawLine(QPointF(11, 6), QPointF(5, 12))
        p.drawLine(QPointF(11, 18), QPointF(5, 12))
    elif name == "psp":
        p.drawRoundedRect(QRectF(2, 7, 20, 10), 3, 3)
        p.drawRect(QRectF(8, 9, 8, 6))
        p.drawEllipse(QPointF(19, 12), 1, 1)
        p.drawEllipse(QPointF(5, 12), 1, 1)
    elif name == "image":
        p.drawRoundedRect(QRectF(3, 5, 18, 14), 2, 2)
        p.drawLine(QPointF(5, 17), QPointF(10, 11))
        p.drawLine(QPointF(10, 11), QPointF(14, 15))
        p.drawLine(QPointF(14, 15), QPointF(16.5, 12.5))
        p.drawLine(QPointF(16.5, 12.5), QPointF(19, 15))
        p.setBrush(c)
        p.drawEllipse(QPointF(16, 9), 1.3, 1.3)
    elif name == "trash":
        p.drawLine(QPointF(4, 7), QPointF(20, 7))
        p.drawLine(QPointF(9, 7), QPointF(9, 4.5))
        p.drawLine(QPointF(9, 4.5), QPointF(15, 4.5))
        p.drawLine(QPointF(15, 4.5), QPointF(15, 7))
        p.drawRoundedRect(QRectF(6, 7, 12, 13), 1.5, 1.5)
        p.drawLine(QPointF(10, 10.5), QPointF(10, 17))
        p.drawLine(QPointF(14, 10.5), QPointF(14, 17))
    elif name == "info":
        p.drawEllipse(QPointF(12, 12), 8.5, 8.5)
        p.drawLine(QPointF(12, 11), QPointF(12, 16.5))
        p.setBrush(c)
        p.drawEllipse(QPointF(12, 8), 1.1, 1.1)
    elif name == "compass":  # Discover
        p.drawEllipse(QPointF(12, 12), 9, 9)
        path = QPainterPath()
        path.moveTo(16.5, 7.5)
        path.lineTo(14, 14)
        path.lineTo(7.5, 16.5)
        path.lineTo(10, 10)
        path.closeSubpath()
        p.drawPath(path)
        p.setBrush(c)
        p.drawEllipse(QPointF(12, 12), 1.3, 1.3)
    elif name == "external":  # open in browser
        path = QPainterPath()
        path.moveTo(10, 5)
        path.lineTo(5, 5)
        path.lineTo(5, 19)
        path.lineTo(19, 19)
        path.lineTo(19, 14)
        p.drawPath(path)
        p.drawLine(QPointF(14, 4), QPointF(20, 4))
        p.drawLine(QPointF(20, 4), QPointF(20, 10))
        p.drawLine(QPointF(20, 4), QPointF(11, 13))
    elif name in ("heart", "heart-fill"):
        if name == "heart-fill":
            p.setBrush(c)
        path = QPainterPath()
        path.moveTo(12, 20)
        path.cubicTo(4, 14, 3, 9, 6.5, 6)
        path.cubicTo(8.8, 4.2, 11, 5.2, 12, 7)
        path.cubicTo(13, 5.2, 15.2, 4.2, 17.5, 6)
        path.cubicTo(21, 9, 20, 14, 12, 20)
        p.drawPath(path)
    elif name == "lists":   # stacked cards: game lists
        p.drawRect(QRectF(4, 9, 13, 11))
        p.drawLine(QPointF(7, 6), QPointF(20, 6))
        p.drawLine(QPointF(20, 6), QPointF(20, 16))
        p.drawLine(QPointF(7.5, 13), QPointF(13.5, 13))
        p.drawLine(QPointF(7.5, 16.5), QPointF(11.5, 16.5))
    elif name == "users":   # two people: community
        p.drawEllipse(QPointF(9, 8.5), 3.2, 3.2)
        path = QPainterPath()
        path.moveTo(3, 19.5)
        path.cubicTo(3.5, 15, 6, 14, 9, 14)
        path.cubicTo(12, 14, 14.5, 15, 15, 19.5)
        p.drawPath(path)
        p.drawEllipse(QPointF(16, 7.5), 2.6, 2.6)
        p.drawLine(QPointF(17, 12.5), QPointF(17.5, 12.5))
        path = QPainterPath()
        path.moveTo(17.5, 12.5)
        path.cubicTo(19.5, 12.8, 21, 14, 21.2, 17)
        p.drawPath(path)
    elif name == "help":   # lifebuoy-ish circle with a question mark: support
        p.drawEllipse(QPointF(12, 12), 8.5, 8.5)
        path = QPainterPath()
        path.moveTo(9.3, 9.6)
        path.cubicTo(9.5, 7.4, 11, 6.8, 12.2, 6.8)
        path.cubicTo(14, 6.8, 15, 8, 15, 9.4)
        path.cubicTo(15, 11.4, 12.2, 11.6, 12.2, 13.8)
        p.drawPath(path)
        p.setBrush(c)
        p.drawEllipse(QPointF(12.2, 17), 0.9, 0.9)
        p.setBrush(Qt.BrushStyle.NoBrush)
    elif name == "user":
        p.drawEllipse(QPointF(12, 8.5), 4, 4)
        path = QPainterPath()
        path.moveTo(4.5, 20)
        path.cubicTo(5, 15, 8, 14, 12, 14)
        path.cubicTo(16, 14, 19, 15, 19.5, 20)
        p.drawPath(path)
    elif name == "logout":
        path = QPainterPath()
        path.moveTo(10, 4)
        path.lineTo(5, 4)
        path.lineTo(5, 20)
        path.lineTo(10, 20)
        p.drawPath(path)
        p.drawLine(QPointF(9, 12), QPointF(20, 12))
        p.drawLine(QPointF(16, 8), QPointF(20, 12))
        p.drawLine(QPointF(16, 16), QPointF(20, 12))
    elif name == "eject":
        tri = QPainterPath()
        tri.moveTo(12, 5)
        tri.lineTo(19, 13)
        tri.lineTo(5, 13)
        tri.closeSubpath()
        p.drawPath(tri)
        p.drawLine(QPointF(5, 18), QPointF(19, 18))
    elif name == "download":
        p.drawLine(QPointF(12, 4), QPointF(12, 15))
        p.drawLine(QPointF(8, 11), QPointF(12, 15))
        p.drawLine(QPointF(16, 11), QPointF(12, 15))
        p.drawLine(QPointF(5, 14), QPointF(5, 20))
        p.drawLine(QPointF(5, 20), QPointF(19, 20))
        p.drawLine(QPointF(19, 20), QPointF(19, 14))
    elif name == "chat":  # speech bubble
        path = QPainterPath()
        path.moveTo(5, 5)
        path.lineTo(19, 5)
        path.lineTo(19, 15)
        path.lineTo(11, 15)
        path.lineTo(7, 19)
        path.lineTo(7, 15)
        path.lineTo(5, 15)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "forum":  # two overlapping bubbles
        p.drawRect(QRectF(3, 4, 12, 9))
        p.drawLine(QPointF(6, 13), QPointF(6, 16))
        p.drawLine(QPointF(6, 16), QPointF(9, 13))
        path = QPainterPath()
        path.moveTo(18, 8)
        path.lineTo(21, 8)
        path.lineTo(21, 17)
        path.lineTo(19, 17)
        path.lineTo(19, 20)
        path.lineTo(16, 17)
        path.lineTo(10, 17)
        path.lineTo(10, 15)
        p.drawPath(path)
    elif name == "send":
        path = QPainterPath()
        path.moveTo(4, 5)
        path.lineTo(20, 12)
        path.lineTo(4, 19)
        path.lineTo(7, 12)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(7, 12), QPointF(13, 12))
    elif name == "pin":
        p.drawLine(QPointF(9, 4), QPointF(15, 4))
        p.drawLine(QPointF(10, 4), QPointF(10, 10))
        p.drawLine(QPointF(14, 4), QPointF(14, 10))
        p.drawLine(QPointF(6, 14), QPointF(18, 14))
        p.drawLine(QPointF(10, 10), QPointF(6, 14))
        p.drawLine(QPointF(14, 10), QPointF(18, 14))
        p.drawLine(QPointF(12, 14), QPointF(12, 21))
    elif name == "lock":
        p.drawRect(QRectF(5, 11, 14, 9))
        path = QPainterPath()
        path.moveTo(8, 11)
        path.lineTo(8, 7.5)
        path.arcTo(QRectF(8, 3.5, 8, 8), 180, -180)
        path.lineTo(16, 11)
        p.drawPath(path)
    elif name == "edit":  # pencil
        p.drawLine(QPointF(5, 19), QPointF(6, 15))
        p.drawLine(QPointF(5, 19), QPointF(9, 18))
        p.drawLine(QPointF(6, 15), QPointF(16, 5))
        p.drawLine(QPointF(9, 18), QPointF(19, 8))
        p.drawLine(QPointF(16, 5), QPointF(19, 8))


def pixmap(name: str, size: int = 20, color: str | None = None) -> QPixmap:
    col = QColor(color or theme.tokens().text)
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    _draw(name, p, col, size)
    p.end()
    return pm


def icon(name: str, size: int = 20, color: str | None = None) -> QIcon:
    key = (name, size, color or theme.tokens().text)
    ic = _cache.get(key)
    if ic is None:
        ic = QIcon(pixmap(name, size, color))
        _cache[key] = ic
    return ic
