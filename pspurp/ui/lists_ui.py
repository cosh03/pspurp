"""Shared pieces for game lists: the ♥ Like button / heart painting, "Add to list" menus, drag data, cover mosaics."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Iterable, Optional

from PySide6.QtCore import QMimeData, QRect, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QInputDialog, QMenu, QPushButton, QWidget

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


# ---------------------------------------------------------------- menus
def ask_new_list(parent: QWidget, ctx, text: str = "") -> Optional[GameList]:
    name, ok = QInputDialog.getText(parent, "New list", "Name of the new list:", text=text)
    if not ok or not name.strip():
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
        act = menu.addAction(icons.icon("lists", 16), gl.name)
        act.setCheckable(True)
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
