"""Crop box editor (fixed 144:80 shape) and a live preview of the PSP menu (XMB) look."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PIL import Image
from PIL.ImageQt import ImageQt
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QMouseEvent, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

from pspurp.core import images

from . import theme

Box = tuple[int, int, int, int]
ASPECT = images.ICON0_SIZE[0] / images.ICON0_SIZE[1]
PICTURE_PATTERNS = "*.png *.jpg *.jpeg *.bmp *.gif *.webp"     # what PIL opens for covers and icons


def image_filter(xyz: bool = False) -> str:
    """The file dialog filter for picking a picture: one list everywhere (game page, Change cover). ``xyz``: RPG
    Maker's own picture format, which only an RPG Maker game's icon picker reads (images.load_image)."""
    return f"Pictures ({PICTURE_PATTERNS}{' *.xyz' if xyz else ''});;All files (*)"


def pil_to_pixmap(img: Image.Image) -> QPixmap:
    return QPixmap.fromImage(ImageQt(img.convert("RGBA")))


class CropWidget(QWidget):
    """Shows a picture with a draggable, resizable crop box kept at the icon's 144:80 shape."""

    box_changed = Signal(tuple)

    HANDLE = 10

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.image: Optional[Image.Image] = None
        self.pixmap: Optional[QPixmap] = None
        self.box: Box = (0, 0, 1, 1)
        self._drag: Optional[str] = None     # "move" | "resize"
        self._drag_start = QPoint()
        self._box_start: Box = self.box
        self.setMinimumSize(320, 170)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor)

    # --- data -------------------------------------------------------------
    def set_image(self, img: Optional[Image.Image], box: Optional[Box] = None) -> None:
        self.image = img
        self.pixmap = pil_to_pixmap(img) if img is not None else None
        if img is not None:
            self.box = tuple(box) if box else images.default_icon_box(img.size)
        self.update()
        self.box_changed.emit(self.box)

    def reset_box(self) -> None:
        if self.image is not None:
            self.box = images.default_icon_box(self.image.size)
            self.update()
            self.box_changed.emit(self.box)

    def cropped(self) -> Optional[Image.Image]:
        if self.image is None:
            return None
        return images.make_icon0(self.image, self.box)

    # --- geometry ---------------------------------------------------------
    def _scale(self) -> float:
        if self.image is None:
            return 1.0
        iw, ih = self.image.size
        return min((self.width() - 16) / iw, (self.height() - 16) / ih, 3.0)

    def _origin(self) -> QPointF:
        if self.image is None:
            return QPointF(0, 0)
        s = self._scale()
        iw, ih = self.image.size
        return QPointF((self.width() - iw * s) / 2, (self.height() - ih * s) / 2)

    def _box_rect(self) -> QRectF:
        s = self._scale()
        o = self._origin()
        x, y, w, h = self.box
        return QRectF(o.x() + x * s, o.y() + y * s, w * s, h * s)

    def _handle_rect(self) -> QRectF:
        r = self._box_rect()
        hs = self.HANDLE
        return QRectF(r.right() - hs, r.bottom() - hs, hs * 2, hs * 2)

    def _clamp(self, box: Box) -> Box:
        iw, ih = self.image.size
        x, y, w, h = box
        w = max(16, min(w, iw))
        h = max(round(16 / ASPECT), min(h, ih))
        # keep the shape
        if w / h > ASPECT:
            w = round(h * ASPECT)
        else:
            h = round(w / ASPECT)
        x = max(0, min(x, iw - w))
        y = max(0, min(y, ih - h))
        return int(x), int(y), int(w), int(h)

    # --- painting ---------------------------------------------------------
    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        t = theme.tokens()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(t.surface_alt))
        p.drawRect(self.rect())
        if self.pixmap is None:
            p.setPen(QColor(t.text_muted))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Pick a picture to cut the icon from")
            return
        s = self._scale()
        o = self._origin()
        target = QRectF(o.x(), o.y(), self.pixmap.width() * s, self.pixmap.height() * s)
        p.drawPixmap(target, self.pixmap, QRectF(self.pixmap.rect()))
        br = self._box_rect()
        shade = QPainterPath()
        shade.addRect(target)
        inner = QPainterPath()
        inner.addRect(br)
        p.fillPath(shade.subtracted(inner), QColor(0, 0, 0, 120))
        p.setPen(QPen(QColor(t.accent), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(br)
        # thirds guide
        p.setPen(QPen(QColor(255, 255, 255, 70), 1))
        for i in (1, 2):
            p.drawLine(QPointF(br.left() + br.width() * i / 3, br.top()), QPointF(br.left() + br.width() * i / 3, br.bottom()))
            p.drawLine(QPointF(br.left(), br.top() + br.height() * i / 3), QPointF(br.right(), br.top() + br.height() * i / 3))
        hr = self._handle_rect()
        p.setPen(QPen(QColor(t.surface), 1.5))
        p.setBrush(QColor(t.accent))
        p.drawEllipse(hr.center(), 6, 6)
        p.end()

    # --- mouse ------------------------------------------------------------
    def mousePressEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if self.image is None or e.button() != Qt.MouseButton.LeftButton:
            return
        pos = e.position()
        if self._handle_rect().contains(pos):
            self._drag = "resize"
        elif self._box_rect().contains(pos):
            self._drag = "move"
        else:
            # click outside: centre the box there
            s = self._scale()
            o = self._origin()
            x, y, w, h = self.box
            cx = (pos.x() - o.x()) / s
            cy = (pos.y() - o.y()) / s
            self.box = self._clamp((round(cx - w / 2), round(cy - h / 2), w, h))
            self._drag = "move"
            self.update()
            self.box_changed.emit(self.box)
        self._drag_start = pos.toPoint()
        self._box_start = self.box

    def mouseMoveEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if self.image is None:
            return
        pos = e.position()
        if self._drag is None:
            if self._handle_rect().contains(pos):
                self.setCursor(Qt.CursorShape.SizeFDiagCursor)
            elif self._box_rect().contains(pos):
                self.setCursor(Qt.CursorShape.SizeAllCursor)
            else:
                self.setCursor(Qt.CursorShape.CrossCursor)
            return
        s = self._scale()
        dx = (pos.x() - self._drag_start.x()) / s
        dy = (pos.y() - self._drag_start.y()) / s
        x, y, w, h = self._box_start
        if self._drag == "move":
            self.box = self._clamp((round(x + dx), round(y + dy), w, h))
        else:
            nw = max(16, round(w + max(dx, dy * ASPECT)))
            self.box = self._clamp((x, y, nw, round(nw / ASPECT)))
        self.update()
        self.box_changed.emit(self.box)

    def mouseReleaseEvent(self, _e: QMouseEvent) -> None:  # noqa: N802
        self._drag = None

    def wheelEvent(self, e) -> None:  # noqa: N802
        if self.image is None:
            return
        x, y, w, h = self.box
        f = 1.08 if e.angleDelta().y() < 0 else 1 / 1.08
        nw = round(w * f)
        nh = round(nw / ASPECT)
        self.box = self._clamp((round(x + (w - nw) / 2), round(y + (h - nh) / 2), nw, nh))
        self.update()
        self.box_changed.emit(self.box)


class PspPreview(QWidget):
    """Approximation of what the PSP shows for a game: the XMB game menu (background picture, icon, title) for the
    one-icon-per-game layout, or the PSPURP cover launcher's home row (the icon as the selected cover, the title
    and system under it) for the PSPURP layout (``set_launcher``)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.background: Optional[QPixmap] = None
        self.icon: Optional[QPixmap] = None
        self.title = ""
        self.launcher = False
        self.system = ""          # the launcher's info line under the title ("RPG Maker 2000/2003")
        self.set_display_width(420)

    def set_launcher(self, on: bool, system: str = "") -> None:
        if (on, system) != (self.launcher, self.system):
            self.launcher, self.system = on, system
            self.update()

    def set_display_width(self, w: int) -> None:
        """Shown smaller than the real 480x272 screen; everything is painted in PSP coordinates and scaled."""
        self.setFixedSize(w, round(w * 272 / 480))

    def set_parts(self, background: Optional[Image.Image], icon: Optional[Image.Image], title: str) -> None:
        self.background = pil_to_pixmap(images.make_pic1(background)) if background is not None else None
        self.icon = pil_to_pixmap(icon) if icon is not None else None
        self.title = title
        self.update()

    def set_files(self, background: Path, icon: Path, title: str) -> None:
        self.background = QPixmap(str(background)) if Path(background).exists() else None
        self.icon = QPixmap(str(icon)) if Path(icon).exists() else None
        self.title = title
        self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.scale(self.width() / 480, self.height() / 272)
        r = QRect(0, 0, 480, 272)
        path = QPainterPath()
        path.addRect(QRectF(r))
        p.setClipPath(path)
        if self.launcher:
            self._paint_launcher(p)
            p.end()
            return
        if self.background is not None:
            p.drawPixmap(r, self.background)
        else:
            g = QLinearGradient(0, 0, 0, r.height())
            g.setColorAt(0, QColor("#1b2a55"))
            g.setColorAt(1, QColor("#0a0f22"))
            p.fillRect(r, g)
        # XMB-ish darkening band on the left where icons live
        g = QLinearGradient(0, 0, r.width(), 0)
        g.setColorAt(0, QColor(0, 0, 0, 150))
        g.setColorAt(0.55, QColor(0, 0, 0, 40))
        g.setColorAt(1, QColor(0, 0, 0, 0))
        p.fillRect(r, g)
        # category strip (small faded icons) along the top
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(6):
            p.setBrush(QColor(255, 255, 255, 60 if i != 3 else 170))
            p.drawRect(QRectF(110 + i * 46, 22, 22, 22))
        # neighbouring faded icons
        for yy in (-70, 108):
            p.setBrush(QColor(255, 255, 255, 25))
            p.drawRect(QRectF(44, 100 + yy, 72, 40))
        ir = QRect(40, 96, 144, 80)
        p.setBrush(QColor(0, 0, 0, 160))
        p.drawRect(QRectF(ir.adjusted(-2, -2, 2, 2)))
        if self.icon is not None:
            p.drawPixmap(ir, self.icon)
        else:
            p.fillRect(ir, QColor("#2f3652"))
        # title text with a soft shadow
        f = QFont(self.font())
        f.setPointSizeF(13)
        p.setFont(f)
        tr = QRect(200, 96, 268, 80)
        p.setPen(QColor(0, 0, 0, 170))
        p.drawText(tr.translated(1, 1), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap,
                   self.title or "Game title")
        p.setPen(QColor("#ffffff"))
        p.drawText(tr, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap,
                   self.title or "Game title")
        p.end()

    def _paint_launcher(self, p: QPainter) -> None:
        """The launcher's home screen in its default dark theme and covers row (pspurp-launcher src/main.c
        draw_home / draw_row / draw_cover / draw_title_info), in PSP pixels: top bar, the selected cover 144x80 at
        1.1x with its accent frame and hard shadow, dimmed neighbours, the title and the system line, the hints."""
        from .theme_tokens import DARK as K

        def c(key: str, alpha: int = 255) -> QColor:
            q = QColor(K[key])
            q.setAlpha(alpha)
            return q
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setPen(Qt.PenStyle.NoPen)
        p.fillRect(0, 0, 480, 272, c("bg"))
        p.fillRect(0, 0, 480, 47, c("surface"))
        p.fillRect(0, 47, 480, 1, c("edge", 150))
        p.fillRect(0, 48, 480, 1, c("shadow"))
        p.fillRect(0, 236, 480, 1, c("edge", 150))
        p.fillRect(0, 237, 480, 35, c("surface"))
        for i in range(8):        # stepped glow band behind the row
            p.fillRect(i * 30, 60, 30, 104, c("edge", 5 * (i + 1)))
            p.fillRect(450 - i * 30, 60, 30, 104, c("edge", 5 * (i + 1)))
        p.setFont(theme.pixel_font(16, theme.PIXEL_FAMILY))
        p.setPen(c("accent"))
        p.drawText(QRect(15, 12, 160, 24), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "PSPURP")
        p.setPen(QPen(c("edge"), 1))      # the filter pill
        p.setBrush(c("sel"))
        p.drawRect(QRect(212, 13, 56, 21))
        p.setFont(theme.pixel_font(16))
        p.setPen(c("text"))
        p.drawText(QRect(212, 13, 56, 21), Qt.AlignmentFlag.AlignCenter, "All")
        p.setPen(Qt.PenStyle.NoPen)
        for cx in (84, 396):              # neighbours: 144x80, 70 % bright, a 1 px dark keyline
            p.fillRect(cx - 73, 71, 146, 82, c("bar_bg"))
            p.fillRect(cx - 72, 72, 144, 80, QColor(K["surface"]).darker(110))
        w, h = 158, 88                    # the selected cover at 1.1x, centred on (240, 112)
        x, y = 240 - w // 2, 112 - h // 2
        p.fillRect(x + 2, y + 2, w + 4, h + 4, c("shadow", 200))
        p.fillRect(x - 2, y - 2, w + 4, h + 4, c("accent"))
        if self.icon is not None:
            p.drawPixmap(QRect(x, y, w, h), self.icon)
        else:
            p.fillRect(x, y, w, h, c("bar_bg"))
        p.setFont(theme.pixel_font(16, bold=True))
        fm = p.fontMetrics()
        title = fm.elidedText(self.title or "Game title", Qt.TextElideMode.ElideRight, 448)
        p.setPen(c("shadow"))
        p.drawText(QRect(17, 165, 448, 22), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, title)
        p.setPen(c("text"))
        p.drawText(QRect(16, 164, 448, 22), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, title)
        if self.system:
            p.setFont(theme.pixel_font(16))
            p.setPen(c("accent"))
            p.drawText(QRect(16, 198, 448, 20), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, self.system)
        p.setFont(theme.pixel_font(16))
        p.setPen(c("dim"))
        p.drawText(QRect(16, 244, 448, 20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "✕ Start    △ Details · Sort    START Settings    □ View")
