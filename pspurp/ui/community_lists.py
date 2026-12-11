"""Pictures for shared game lists (Community page): cover mosaics, list tiles and game tiles for the grid view.

Covers are hotlinked from itch.io's CDN through the Discover cover cache: a game shared without a cover URL gets
its itch page's cover (data.json, looked up once per PC, ``itch.page_cover_url``); nothing is stored on our server.
A game with no picture gets placeholder art (its initials on a pixel panel). The page (``CommunityPage``) is the
cover source: ``page.ref_cover(ref)`` returns a cached picture or starts fetching it and repaints when it lands.
"""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPixmap
from PySide6.QtWidgets import QLabel, QSizePolicy, QWidget

from pspurp.core.community import SharedList
from pspurp.core.lists import GameRef

from . import icons, theme
from .lists_ui import _load
from .widgets import paint_chip


def initials(title: str) -> str:
    words = [w for w in "".join(c if c.isalnum() else " " for c in title).split() if w]
    if not words:
        return "?"
    return (words[0][0] + (words[1][0] if len(words) > 1 else (words[0][1] if len(words[0]) > 1 else ""))).upper()


def paint_placeholder(p: QPainter, rect: QRect, title: str) -> None:
    """A game without a picture: checkered pixel panel with its initials (or the image icon when tiny)."""
    t = theme.tokens()
    p.save()
    p.setClipRect(rect)
    p.fillRect(rect, QColor(t.surface_alt))
    if rect.height() >= 48:
        step = 8
        dot = QColor(theme._mix(t.surface_alt, t.border, 0.45))
        for y in range(rect.top(), rect.bottom() + 1, step):
            for x in range(rect.left() + ((y - rect.top()) // step % 2) * step, rect.right() + 1, step * 2):
                p.fillRect(x, y, step, step, dot)
        f = theme.pixel_font(32 if rect.height() >= 96 else 16, bold=True)
        p.setFont(f)
        txt = initials(title)
        fm = QFontMetrics(f)
        bw, bh = fm.horizontalAdvance(txt) + 16, fm.height() + 6
        box = QRect(rect.center().x() - bw // 2, rect.center().y() - bh // 2, bw, bh)
        theme.paint_frame(p, box, t.surface, t.border, 1)
        p.setPen(QColor(t.text_muted))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, txt)
    else:
        s = min(rect.width(), rect.height()) * 2 // 3
        p.drawPixmap(rect.center().x() - s // 2, rect.center().y() - s // 2, icons.pixmap("image", s, t.text_muted))
    p.restore()


def paint_picture(p: QPainter, rect: QRect, path, title: str) -> None:
    """The picture at ``path`` cropped to fill ``rect`` (black behind), or the placeholder."""
    pm = _load(path) if path else None
    if pm is None:
        paint_placeholder(p, rect, title)
        return
    dpr = p.device().devicePixelRatioF() if p.device() else 1.0
    s = pm.scaled(QSize(round(rect.width() * dpr), round(rect.height() * dpr)),
                  Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
    s.setDevicePixelRatio(dpr)
    sw, sh = s.width() / dpr, s.height() / dpr
    p.save()
    p.setClipRect(rect)
    p.fillRect(rect, QColor("#000000"))
    p.drawPixmap(int(rect.x() + (rect.width() - sw) / 2), int(rect.y() + (rect.height() - sh) / 2), s)
    p.restore()


def paint_mosaic(p: QPainter, rect: QRect, page, refs: list[GameRef]) -> None:
    """A list's first games: 1 → full, 2-3 → halves, 4+ → 2x2 (placeholders where a game has no picture)."""
    t = theme.tokens()
    refs = refs[:4]
    if not refs:
        p.fillRect(rect, QColor(t.surface_alt))
        s = min(rect.width(), rect.height()) // 3
        p.drawPixmap(rect.center().x() - s // 2, rect.center().y() - s // 2, icons.pixmap("lists", s, t.border))
        return
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    if len(refs) == 1:
        cells = [rect]
    elif len(refs) < 4:
        refs = refs[:2]
        cells = [QRect(x, y, w // 2, h), QRect(x + w // 2, y, w - w // 2, h)]
    else:
        hw, hh = w // 2, h // 2
        cells = [QRect(x, y, hw, hh), QRect(x + hw, y, w - hw, hh), QRect(x, y + hh, hw, h - hh),
                 QRect(x + hw, y + hh, w - hw, h - hh)]
    for ref, c in zip(refs, cells):
        paint_picture(p, c, page.ref_cover(ref), ref.title)
    if len(cells) > 1:
        p.setPen(QColor(t.window))
        p.drawLine(x + w // 2, y, x + w // 2, y + h - 1)
        if len(cells) == 4:
            p.drawLine(x, y + h // 2, x + w - 1, y + h // 2)


def itch_author(url: str) -> str:
    host = url.split("//", 1)[-1].split("/", 1)[0]
    return host.split(".")[0] if host.endswith("itch.io") and host.count(".") >= 2 else ""


class Mosaic(QLabel):
    """Cover mosaic of a shared list (or one game's picture) as a small widget, for the list view rows."""

    def __init__(self, page, size: QSize) -> None:
        super().__init__()
        self.page, self.sz, self.refs = page, size, []
        self.setFixedSize(size + QSize(2, 2))

    def set_refs(self, refs: list[GameRef]) -> None:
        self.refs = list(refs[:4])
        self.redraw()

    def redraw(self) -> None:
        t = theme.tokens()
        dpr = self.devicePixelRatioF()
        w, h = self.sz.width(), self.sz.height()
        pm = QPixmap(round((w + 2) * dpr), round((h + 2) * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(QColor(t.border))
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        paint_mosaic(p, QRect(1, 1, w, h), self.page, self.refs)
        p.end()
        self.setPixmap(pm)


class _Tile(QWidget):
    """A clickable pixel card (Library grid look): frame, hover fill, hard shadow."""

    clicked = Signal()
    menu_requested = Signal(object)   # global pos

    def __init__(self, size: QSize) -> None:
        super().__init__()
        self.setFixedSize(size)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.hover = False
        self._press = False

    def frame_rect(self) -> QRect:
        return self.rect().adjusted(4, 4, -8, -8)

    def enterEvent(self, e) -> None:  # noqa: N802
        self.hover = True
        self.update()

    def leaveEvent(self, e) -> None:  # noqa: N802
        self.hover = False
        self.update()

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self._press = e.button() == Qt.MouseButton.LeftButton

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if self._press and e.button() == Qt.MouseButton.LeftButton and self.rect().contains(e.position().toPoint()):
            self._press = False
            self.on_click(e.position().toPoint())

    def on_click(self, pos) -> None:
        self.clicked.emit()

    def contextMenuEvent(self, e) -> None:  # noqa: N802
        self.menu_requested.emit(e.globalPos())

    def paint_base(self, p: QPainter) -> QRect:
        t = theme.tokens()
        r = self.frame_rect()
        theme.paint_frame(p, r, t.surface_alt if self.hover else t.surface, t.edge if self.hover else t.border,
                          theme.SP["frame"] if self.hover else theme.SP["border"])
        return r


class ListTile(_Tile):
    """One shared list in the grid: cover mosaic, name, owner · games; the ♥ button sits bottom-right."""

    SIZE = QSize(252, 240)
    PIC = QSize(220, 124)

    def __init__(self, page, sl: SharedList, heart: QWidget) -> None:
        super().__init__(self.SIZE)
        self.page, self.sl = page, sl
        self.setToolTip(sl.description or sl.name)
        self.heart = heart
        heart.setParent(self)
        heart.adjustSize()
        r = self.frame_rect()
        heart.move(r.right() - 12 - heart.width(), r.bottom() - 10 - heart.height())
        self.clicked.connect(self._open)

    def _open(self) -> None:
        self.page.open_list(self.sl.id)

    def liked(self, on: bool) -> None:
        """Its ♥ was toggled (bound method: no lambda keeps the tile alive, see the Qt lifetime note)."""
        self.page.like(self.sl, on, self.heart)

    def paintEvent(self, e) -> None:  # noqa: N802
        t = theme.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = self.paint_base(p)
        pic = QRect(r.x() + 14, r.y() + 12, self.PIC.width(), self.PIC.height())
        p.fillRect(pic.adjusted(-1, -1, 1, 1), QColor(t.border))
        paint_mosaic(p, pic, self.page, self.sl.first_games)
        font = QFont(self.font())
        font.setPointSizeF(self.font().pointSizeF() + 0.5)
        font.setBold(True)
        p.setFont(font)
        p.setPen(QColor(t.text))
        fm = QFontMetrics(font)
        tw = r.width() - 28
        p.drawText(QRect(r.x() + 14, pic.bottom() + 9, tw, fm.height()), Qt.AlignmentFlag.AlignLeft,
                   fm.elidedText(self.sl.name, Qt.TextElideMode.ElideRight, tw))
        sub = QFont(self.font())
        sub.setPointSizeF(self.font().pointSizeF() - 1)
        p.setFont(sub)
        p.setPen(QColor(t.text_muted))
        sfm = QFontMetrics(sub)
        p.drawText(QRect(r.x() + 14, pic.bottom() + 11 + fm.height(), tw, sfm.height()), Qt.AlignmentFlag.AlignLeft,
                   sfm.elidedText(f"by {self.sl.owner_name}", Qt.TextElideMode.ElideRight, tw))
        n = self.sl.game_count or len(self.sl.games)
        chip = f"{n} GAME" + ("" if n == 1 else "S")
        ch = QFontMetrics(theme.pixel_font()).height() + 6
        paint_chip(p, r.x() + 14, self.heart.geometry().center().y() - ch // 2, chip, "neutral", self.font())
        p.end()


class GameTile(_Tile):
    """One game of a shared list in the grid: cover, title, where it is (library / itch.io). The ↗ corner
    (on hover) opens the itch.io page."""

    SIZE = QSize(204, 232)
    PIC = QSize(172, 118)
    open_itch = Signal()

    def __init__(self, page, ref: GameRef, in_library: bool) -> None:
        super().__init__(self.SIZE)
        self.page, self.ref, self.in_library = page, ref, in_library
        self.setToolTip(ref.title or ref.itch_url)

    def pic_rect(self) -> QRect:
        r = self.frame_rect()
        return QRect(r.x() + 14, r.y() + 12, self.PIC.width(), self.PIC.height())

    def itch_rect(self) -> QRect:
        pr = self.pic_rect()
        return QRect(pr.right() - 27, pr.y() + 4, 24, 24)

    def on_click(self, pos) -> None:
        if self.ref.itch_url and self.itch_rect().adjusted(-2, -2, 2, 2).contains(pos):
            self.open_itch.emit()
        else:
            self.clicked.emit()

    def paintEvent(self, e) -> None:  # noqa: N802
        t = theme.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = self.paint_base(p)
        pic = self.pic_rect()
        p.fillRect(pic.adjusted(-1, -1, 1, 1), QColor(t.border))
        paint_picture(p, pic, self.page.ref_cover(self.ref), self.ref.title)
        if self.hover and self.ref.itch_url:
            ir = self.itch_rect()
            theme.paint_frame(p, ir, t.surface, t.edge, 1, shadow=False)
            p.drawPixmap(ir.x() + 4, ir.y() + 4, icons.pixmap("external", 16, t.text))
        font = QFont(self.font())
        font.setPointSizeF(self.font().pointSizeF() + 0.5)
        font.setBold(True)
        p.setFont(font)
        p.setPen(QColor(t.text))
        fm = QFontMetrics(font)
        tw = r.width() - 28
        p.drawText(QRect(r.x() + 14, pic.bottom() + 9, tw, fm.height()), Qt.AlignmentFlag.AlignLeft,
                   fm.elidedText(self.ref.title or self.ref.itch_url or "Unknown game", Qt.TextElideMode.ElideRight, tw))
        author = itch_author(self.ref.itch_url)
        if author:
            sub = QFont(self.font())
            sub.setPointSizeF(self.font().pointSizeF() - 1)
            p.setFont(sub)
            p.setPen(QColor(t.text_muted))
            sfm = QFontMetrics(sub)
            p.drawText(QRect(r.x() + 14, pic.bottom() + 11 + fm.height(), tw, sfm.height()),
                       Qt.AlignmentFlag.AlignLeft, sfm.elidedText(f"by {author}", Qt.TextElideMode.ElideRight, tw))
        cy = r.bottom() - 10 - (QFontMetrics(theme.pixel_font()).height() + 6)
        if self.in_library:
            paint_chip(p, r.x() + 14, cy, "IN LIBRARY", "ok", self.font())
        elif self.ref.itch_url:
            paint_chip(p, r.x() + 14, cy, "GET", "accent", self.font())
        p.end()


def library_record(ctx, ref: GameRef, by_url: Optional[dict] = None):
    """The library game a shared-list entry is (by itch page, else itch id), or None."""
    if by_url is not None and ref.itch_url in by_url:
        return by_url[ref.itch_url]
    if ref.itch_game_id:
        for rec in ctx.library.games():
            if getattr(rec, "itch_game_id", 0) == ref.itch_game_id:
                return rec
    return None
