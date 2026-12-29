"""Shared pieces for game lists: the ♥ Like button / heart painting, "Add to list" menus, drag data, cover mosaics."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Iterable, Optional

from PySide6.QtCore import QMimeData, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPixmap
from PySide6.QtWidgets import QLabel, QMenu, QPushButton, QWidget

from pspurp.core.lists import GameList, GameRef, ListError

from . import icons, theme

MIME = "application/x-pspurp-game-refs"
HEART = 18          # heart hit box in the game cards, px


# ---------------------------------------------------------------- drag data
def refs_mime(refs: Iterable[GameRef]) -> QMimeData:
    md = QMimeData()
    md.setData(MIME, json.dumps([r.to_dict() for r in refs]).encode("utf-8"))
    return md


def refs_from_mime(md) -> list[GameRef]:
    if md is None or not md.hasFormat(MIME):
        return []
    try:
        return [GameRef.from_dict(d) for d in json.loads(bytes(md.data(MIME)).decode("utf-8"))]
    except (ValueError, TypeError):
        return []


# ---------------------------------------------------------------- heart
def paint_heart(p: QPainter, rect: QRect, on: bool, hover: bool = False, backdrop: bool = False) -> None:
    """The like heart in a game card: filled accent when liked, an outline otherwise."""
    t = theme.tokens()
    p.save()
    if backdrop:   # over a cover picture: a dark square so it reads on any picture
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.fillRect(rect, QColor(12, 14, 20, 190))
    size = min(rect.width(), rect.height()) - (6 if backdrop else 2)
    col = t.accent if on else ("#FFFFFF" if backdrop else (t.text if hover else t.text_muted))
    pm = icons.pixmap("heart-fill" if on else "heart", size, col)
    p.drawPixmap(rect.x() + (rect.width() - size) // 2, rect.y() + (rect.height() - size) // 2, pm)
    p.restore()


class LikeButton(QPushButton):
    """♥ Like / ♥ Liked toggle for a game's details."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("LikeButton")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setIconSize(QSize(18, 18))
        self.toggled.connect(lambda _on: self.retheme())
        self.retheme()

    def set_liked(self, on: bool) -> None:
        self.blockSignals(True)
        self.setChecked(on)
        self.blockSignals(False)
        self.retheme()

    def retheme(self) -> None:
        on = self.isChecked()
        self.setText("Liked" if on else "Like")
        self.setToolTip("In your Liked list. Click to unlike." if on else "Add to your Liked list")
        self.setIcon(icons.icon("heart-fill" if on else "heart", 18, theme.tokens().accent if on else None))


# ---------------------------------------------------------------- which lists a game is in
def lists_text(lists: list[GameList]) -> str:
    """The badge's words: the one list's name, else "3 lists"."""
    return "" if not lists else lists[0].name if len(lists) == 1 else f"{len(lists)} lists"


def lists_tip(lists: list[GameList]) -> str:
    """"In your lists: Horror, Short ones" (one line; "" when in none)."""
    if not lists:
        return ""
    return ("In your list: " if len(lists) == 1 else "In your lists: ") + ", ".join(gl.name for gl in lists)


BADGE_ICON = 13     # the icon's own grid: crisp
SLIM_H = 16         # the badge on a text line of a Library card, between the ♥ and the chips


def lists_badge_width(lists: list[GameList], max_w: int) -> int:
    """Width of the badge in a room of ``max_w`` px (0 = no room, or in no list)."""
    if not lists or max_w < BADGE_ICON + 8:
        return 0
    w = theme.badge_width(lists_text(lists)) + BADGE_ICON + 4
    return w if w <= max_w else (max_w if max_w >= 56 else BADGE_ICON + 8)   # too narrow for words: the icon alone


def paint_lists_badge(p: QPainter, x: int, y: int, lists: list[GameList], max_w: int, over_picture: bool = False) -> int:
    """The "in your lists" badge of a game card, elided to ``max_w``; returns its width (0 = nothing painted).
    ``over_picture``: on a dark square like the engine chips and the heart, so it reads on any cover; else a
    ``SLIM_H`` one for a line of text."""
    w = lists_badge_width(lists, max_w)
    if not w:
        return 0
    t = theme.tokens()
    font = theme.pixel_font()
    fm = QFontMetrics(font)
    r = QRect(x, y, w, fm.height() + 6 if over_picture else SLIM_H)
    p.save()
    p.setOpacity(1.0)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    if over_picture:
        p.fillRect(r, QColor(12, 14, 20, 190))
        fg = "#FFFFFF"
    else:
        fg = t.accent
        theme.paint_frame(p, r, t.accent_soft, theme._mix(fg, t.accent_soft, 0.5), 1, shadow=False)
    p.drawPixmap(x + 4, y + (r.height() - BADGE_ICON) // 2, icons.pixmap("lists", BADGE_ICON, fg))
    room = w - BADGE_ICON - 16
    if room > 0:
        p.setFont(font)
        p.setPen(QColor(fg))
        p.drawText(QRect(x + BADGE_ICON + 10, y + (1 if over_picture else 0), room + 2, r.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   fm.elidedText(lists_text(lists), Qt.TextElideMode.ElideRight, room))
    p.restore()
    return w


class AddListButton(QPushButton):
    """"Add to list" of a game's details; says "In 2 lists" once the game is in some."""

    def __init__(self, tip: str = "Put this game in one of your game lists", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.tip = tip
        self.lists: list[GameList] = []
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setIconSize(QSize(18, 18))
        self.retheme()

    def set_lists(self, lists: list[GameList]) -> None:
        self.lists = list(lists)
        self.retheme()

    def retheme(self) -> None:
        n = len(self.lists)
        self.setText(f"In {n} list" + ("s" if n != 1 else "") if n else "Add to list")
        self.setToolTip(lists_tip(self.lists) + "\nClick to add it to another list or take it out." if n else self.tip)
        self.setIcon(icons.icon("lists", 18, theme.tokens().accent if n else None))


class ListLinks(QWidget):
    """"In your lists: [Horror] [Short ones]" in a game's details: a click opens the list. Hidden when in none."""

    open_list = Signal(str)
    NAME_W = 200     # px of a list's name before it is cut (the tooltip has it all)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        from .discover_page import FlowLayout
        self.flow = FlowLayout(self, h_spacing=6, v_spacing=6)
        self.label = QLabel("In your lists:")
        self.label.setObjectName("Muted")
        self.flow.addWidget(self.label)
        self.buttons: list[QPushButton] = []
        self._shown: list[tuple[str, str]] = []
        self.setVisible(False)

    def set_lists(self, lists: list[GameList]) -> None:
        new = [(gl.id, gl.name) for gl in lists]
        if new != self._shown:
            self._shown = new
            for b in self.buttons:
                self.flow.removeWidget(b)
                b.hide()
                b.deleteLater()
            self.buttons = []
            for lid, name in new:
                b = QPushButton(icons.icon("lists", 16), "")
                b.setObjectName("TagChip")
                b.ensurePolished()
                b.setText(b.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, self.NAME_W).replace("&", "&&"))
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setToolTip(f"Open your list “{name}”")
                b.clicked.connect(lambda _c=False, i=lid: self.open_list.emit(i))
                self.flow.addWidget(b)
                self.buttons.append(b)
            self.updateGeometry()
        self.setVisible(bool(new))


# ---------------------------------------------------------------- menus
def ask_new_list(parent: QWidget, ctx, text: str = "") -> Optional[GameList]:
    from .widgets import ask_text
    name = ask_text(parent, "New list", "Name of the new list:", text=text, ok="Create")
    if not name:
        return None
    try:
        gl = ctx.lists.create(name)
    except ListError as e:
        from .widgets import show_error
        show_error(parent, str(e))
        return None
    ctx.lists_changed.emit()
    return gl


def fill_add_menu(menu: QMenu, ctx, refs: list[GameRef], parent: QWidget,
                  done: Optional[Callable[[GameList], None]] = None) -> None:
    """One checkable entry per list (ticked = the game is in it; click adds or removes) + "New list…"."""
    for gl in ctx.lists.lists:
        if gl.is_liked:
            continue
        inside = all(gl.find(r) >= 0 for r in refs)
        act = menu.addAction(gl.name.replace("&", "&&"))
        act.setCheckable(True)       # no icon: the menu would draw it in the tick's place
        act.setChecked(inside)

        def toggled(on: bool, lid=gl.id) -> None:
            if on:
                ctx.add_to_list(lid, refs)
            else:
                for r in refs:
                    ctx.lists.remove_game(lid, r)
                ctx.lists_changed.emit()
            if done:
                done(ctx.lists.get(lid))
        act.toggled.connect(toggled)
    if len(ctx.lists.lists) > 1:
        menu.addSeparator()

    def new() -> None:
        gl = ask_new_list(parent, ctx)
        if gl is not None:
            ctx.add_to_list(gl.id, refs)
            if done:
                done(gl)
    menu.addAction(icons.icon("plus", 16), "New list…").triggered.connect(new)


def add_list_actions(menu: QMenu, ctx, refs: list[GameRef], parent: QWidget) -> None:
    """Like / Unlike + an "Add to list" submenu, for a game's right-click menu."""
    if not refs:
        return
    liked = all(ctx.lists.is_liked(r) for r in refs)
    act = menu.addAction(icons.icon("heart" if liked else "heart-fill", 16, theme.tokens().accent),
                         "Unlike" if liked else "Like")

    def like() -> None:
        for r in refs:
            ctx.lists.set_liked(r, not liked)
        ctx.lists_changed.emit()
    act.triggered.connect(like)
    sub = menu.addMenu(icons.icon("lists", 16), "Add to list…")
    fill_add_menu(sub, ctx, refs, parent)


# ---------------------------------------------------------------- covers
def ref_picture(ctx, ref: GameRef) -> Optional[Path]:
    """A picture for a list game, without network: the library icon, else the cached itch.io cover."""
    if ref.library_id and ref.library_id in ctx.library:
        p = ctx.library.icon0_path(ref.library_id)
        if p.is_file():
            return p
    if ref.cover_url:
        from pspurp.core import itch
        p = itch.cover_path(ref.cover_url)
        if p.is_file() and p.stat().st_size > 0:
            return p
    return None


_pm_cache: dict[tuple, QPixmap] = {}


def _load(path: Path) -> Optional[QPixmap]:
    key = (str(path), path.stat().st_mtime_ns if path.exists() else 0)
    pm = _pm_cache.get(key)
    if pm is None:
        pm = QPixmap(str(path))
        if len(_pm_cache) > 300:
            _pm_cache.clear()
        _pm_cache[key] = pm
    return pm if not pm.isNull() else None


def mosaic(ctx, gl: GameList, size: QSize, dpr: float = 1.0) -> QPixmap:
    """The list's cover: its first four games' pictures in a 2x2 grid (1 → full, 2-3 → split), a heart / list
    icon when it's empty. Square pixel frame, no rounding (pixel theme)."""
    t = theme.tokens()
    w, h = size.width(), size.height()
    out = QPixmap(round(w * dpr), round(h * dpr))
    out.setDevicePixelRatio(dpr)
    out.fill(QColor(t.surface_alt))
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    pics = []
    for r in gl.games:
        path = ref_picture(ctx, r)
        pm = _load(path) if path else None
        if pm is not None:
            pics.append(pm)
        if len(pics) == 4:
            break
    if not pics:
        ic = min(w, h) // 2
        name = "heart-fill" if gl.is_liked and gl.games else ("heart" if gl.is_liked else "lists")
        p.drawPixmap((w - ic) // 2, (h - ic) // 2, icons.pixmap(name, ic, t.accent if gl.is_liked else t.border))
    else:
        if len(pics) == 1:
            cells = [QRect(0, 0, w, h)]
        elif len(pics) < 4:
            cells = [QRect(0, 0, w // 2, h), QRect(w // 2, 0, w - w // 2, h)]
            pics = pics[:2]
        else:
            hw, hh = w // 2, h // 2
            cells = [QRect(0, 0, hw, hh), QRect(hw, 0, w - hw, hh), QRect(0, hh, hw, h - hh), QRect(hw, hh, w - hw, h - hh)]
        for pm, c in zip(pics, cells):
            s = pm.scaled(QSize(round(c.width() * dpr), round(c.height() * dpr)),
                          Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
            s.setDevicePixelRatio(dpr)
            sw, sh = s.width() / dpr, s.height() / dpr
            p.save()
            p.setClipRect(c)
            p.drawPixmap(int(c.x() + (c.width() - sw) / 2), int(c.y() + (c.height() - sh) / 2), s)
            p.restore()
        p.setPen(QColor(t.window))
        if len(cells) > 1:
            p.drawLine(w // 2, 0, w // 2, h)
        if len(cells) == 4:
            p.drawLine(0, h // 2, w, h // 2)
    p.end()
    return out
