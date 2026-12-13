"""Pixel-art icons, hand-drawn as 13x13 character grids and rendered with no smoothing at integer scales.

Every icon is styled like the PSPURP wordmark: a light fill, a dark 1-pixel outline traced around it automatically,
and a hard drop shadow 1 grid pixel down-right. Colours come from the theme (``theme.icon_colors``). The art
sits in a 16x16 cell (13 + outline on both sides + shadow) and is drawn at 1x, 2x, 3x... of that cell, whichever
integer scale fits the requested size on the screen's pixel ratio, so pixels never blur.

Grid characters: ``#`` fill, ``x`` outline colour (interior detail), ``s`` shadow colour (interior detail),
``.`` empty (becomes outline when it touches the art, so holes get a dark rim by themselves).

API kept from the old vector icons: ``icon(name, size, color)`` / ``pixmap(name, size, color)``. ``color`` tints the
fill (accent for a selected item, danger, a dimmed state ...); the plain text colours keep the standard lilac fill.
"""
from __future__ import annotations

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QIconEngine, QImage, QPainter, QPixmap

from . import theme

CELL = 16   # art grid incl. outline + shadow
ART = 13    # the hand-drawn part

_ART: dict[str, str] = {
    "plus": """
        .............
        .....###.....
        .....###.....
        .....###.....
        .....###.....
        .###########.
        .###########.
        .###########.
        .....###.....
        .....###.....
        .....###.....
        .....###.....
        .............""",
    "cross": """
        .............
        .##.......##.
        .###.....###.
        ..###...###..
        ...###.###...
        ....#####....
        .....###.....
        ....#####....
        ...###.###...
        ..###...###..
        .###.....###.
        .##.......##.
        .............""",
    "check": """
        .............
        .............
        ..........##.
        .........###.
        ........###..
        .##....###...
        .###..###....
        ..######.....
        ...####......
        ....##.......
        .............
        .............
        .............""",
    "grid": """
        .............
        .#####.#####.
        .#####.#####.
        .#####.#####.
        .#####.#####.
        .#####.#####.
        .............
        .#####.#####.
        .#####.#####.
        .#####.#####.
        .#####.#####.
        .#####.#####.
        .............""",
    "filter": """
        #############
        #############
        .###########.
        ..#########..
        ...#######...
        ....#####....
        .....###.....
        .....###.....
        .....###.....
        .....###.....
        .....###.....
        .....##......
        .....#.......""",
    "sort": """
        .##..........
        .##..########
        .##..########
        .##..........
        .##..######..
        .##..######..
        .##..........
        .##..####....
        ####.####....
        .##..........
        .....##......
        .....##......
        .............""",
    "list": """
        .............
        .##.########.
        .##.########.
        .............
        .............
        .##.########.
        .##.########.
        .............
        .............
        .##.########.
        .##.########.
        .............
        .............""",
    "search": """
        ...#####.....
        ..#######....
        .###...###...
        .##.....##...
        .##.....##...
        .##.....##...
        .###...###...
        ..########...
        ...########..
        .........###.
        ..........###
        ...........##
        .............""",
    "library": """
        .....###.....
        .###.###.....
        .###.#x#.###.
        .#x#.###.###.
        .###.###.#x#.
        .###.###.###.
        .###.###.###.
        .###.###.###.
        .#x#.#x#.###.
        .###.###.#x#.
        .###.###.###.
        .............
        #############""",
    "compass": """
        ....#####....
        ..#########..
        .########x##.
        .######xxx##.
        ######xxxx###
        #####xxxx####
        #####x#s#####
        ####ssss#####
        ###ssss######
        .##sss######.
        .##s########.
        ..#########..
        ....#####....""",
    "card": """
        .....######..
        ....#######..
        ...########..
        ..#########..
        ..#sssssss#..
        ..#sssssss#..
        ..#sssssss#..
        ..#########..
        ..#########..
        ..#########..
        ..#x#x#x#x#..
        ..#x#x#x#x#..
        ..#########..""",
    "save": """
        ##########...
        ##xxxxxx###..
        ##xx##xx####.
        ##xx##xx#####
        ##xxxxxx#####
        #############
        #############
        ##sssssssss##
        ##sssssssss##
        ##sssssssss##
        ##sssssssss##
        #############
        .............""",
    "gear": """
        .....###.....
        .##..###..##.
        .###########.
        ..#########..
        .####xxx####.
        ####xx.xx####
        ####x...x####
        ####xx.xx####
        .####xxx####.
        ..#########..
        .###########.
        .##..###..##.
        .....###.....""",
    "export": """
        ......#......
        .....###.....
        ....#####....
        ...#######...
        .....###.....
        .....###.....
        .....###.....
        .##..###..##.
        .##.......##.
        .##.......##.
        .###########.
        .###########.
        .............""",
    "download": """
        .....###.....
        .....###.....
        .....###.....
        ...#######...
        ....#####....
        .....###.....
        ......#......
        .##.......##.
        .##.......##.
        .##.......##.
        .###########.
        .###########.
        .............""",
    "sync": """
        .............
        ...######.#..
        ..##.....###.
        .##.....####.
        .##..........
        .##..........
        .............
        ..........##.
        ..........##.
        .####.....##.
        .###.....##..
        ..#.######...
        .............""",
    "warning": """
        ......#......
        .....###.....
        .....###.....
        ....##x##....
        ....##x##....
        ...###x###...
        ...###x###...
        ..####x####..
        ..#########..
        .#####x#####.
        .###########.
        #############
        .............""",
    "folder": """
        .............
        .####........
        ######.......
        #############
        #xxxxxxxxxxx#
        #############
        #############
        #############
        #############
        #############
        #############
        .............
        .............""",
    "file": """
        ..######.....
        ..######x....
        ..######xx...
        ..######xxx..
        ..#########..
        ..#xxxxx###..
        ..#########..
        ..#xxxxxxx#..
        ..#########..
        ..#xxxxxxx#..
        ..#########..
        ..#########..
        .............""",
    "back": """
        .............
        .............
        ....#........
        ...##........
        ..###........
        .############
        #############
        .############
        ..###........
        ...##........
        ....#........
        .............
        .............""",
    "psp": """
        .............
        .............
        ..#########..
        .###########.
        ###sssssss###
        ###sssssss###
        #x#sssssss#x#
        ###sssssss###
        ###sssssss###
        .###########.
        ..#########..
        .............
        .............""",
    "image": """
        .............
        #############
        #sssssssssss#
        #ssssssss##s#
        #ssssssss##s#
        #sssssssssss#
        #sss#sssssss#
        #ss###sss#ss#
        #s#####s###s#
        #############
        #############
        .............
        .............""",
    "trash": """
        ....#####....
        .###########.
        .............
        ..#########..
        ..##x#x#x##..
        ..##x#x#x##..
        ..##x#x#x##..
        ..##x#x#x##..
        ..##x#x#x##..
        ..##x#x#x##..
        ..#########..
        ...#######...
        .............""",
    "info": """
        ....#####....
        ..#########..
        .###########.
        .#####x#####.
        #############
        #####xx######
        ######x######
        ######x######
        ######x######
        .####xxx####.
        .###########.
        ..#########..
        ....#####....""",
    "help": """
        ....#####....
        ..#########..
        .####xxx####.
        .###x###x###.
        ########x####
        #######x#####
        ######x######
        ######x######
        #############
        .#####x#####.
        .###########.
        ..#########..
        ....#####....""",
    "external": """
        .......######
        ........#####
        .........####
        #####....####
        ##......##.##
        ##.....##...#
        ##....##.....
        ##...##......
        ##..##...##..
        ##.......##..
        ##.......##..
        ###########..
        ###########..""",
    "heart": """
        .............
        ..###...###..
        .##.##.##.##.
        ##...###...##
        ##.........##
        ##.........##
        .##.......##.
        ..##.....##..
        ...##...##...
        ....##.##....
        .....###.....
        ......#......
        .............""",
    "coin": """
        ....#####....
        ..#########..
        .###.....###.
        .##...#...##.
        ##..#####..##
        ##..#......##
        ##..#####..##
        ##......#..##
        ##..#####..##
        .##...#...##.
        .###.....###.
        ..#########..
        ....#####....""",
    "heart-fill": """
        .............
        ..###...###..
        .#####.#####.
        #############
        #############
        #############
        .###########.
        ..#########..
        ...#######...
        ....#####....
        .....###.....
        ......#......
        .............""",
    "lists": """
        ...##########
        ...##########
        ...........##
        ##########.##
        ##########.##
        #xxxxxxx##.##
        ##########.##
        #xxxxx####.##
        ##########.##
        #xxxxxxx##...
        ##########...
        ##########...
        .............""",
    "users": """
        .........##..
        ........####.
        ...###..####.
        ..#####..##..
        ..#####......
        ..#####.####.
        ...###.######
        ........#####
        .#######.####
        #########.###
        #########.###
        #########....
        .............""",
    "user": """
        .............
        .....###.....
        ....#####....
        ....#####....
        ....#####....
        .....###.....
        .............
        ...#######...
        ..#########..
        .###########.
        .###########.
        .###########.
        .............""",
    "logout": """
        ######.......
        ######.......
        ##......#....
        ##......##...
        ##......###..
        ##.#########.
        ##.##########
        ##.#########.
        ##......###..
        ##......##...
        ##......#....
        ######.......
        ######.......""",
    "eject": """
        .............
        ......#......
        .....###.....
        ....#####....
        ...#######...
        ..#########..
        .###########.
        .............
        .###########.
        .###########.
        .............
        .............
        .............""",
    "chat": """
        .............
        .###########.
        #############
        #############
        ###x##x##x###
        #############
        #############
        .###########.
        ..###........
        ..##.........
        ..#..........
        .............
        .............""",
    "forum": """
        ....#########
        ....#########
        ..........###
        #########.###
        ##x#x#x##.###
        #########.###
        #########.##.
        #########..#.
        .#######.....
        .##..........
        .#...........
        .............
        .............""",
    "send": """
        #............
        ###..........
        #####........
        .######......
        .########....
        ..##########.
        ..xxxxx######
        ..##########.
        .########....
        .######......
        #####........
        ###..........
        #............""",
    "pin": """
        ...#######...
        ....#####....
        ....#####....
        ....#####....
        ...#######...
        ..#########..
        .###########.
        ......#......
        ......#......
        ......#......
        ......#......
        ......#......
        .............""",
    "lock": """
        ....#####....
        ...##...##...
        ..##.....##..
        ..##.....##..
        ..##.....##..
        .###########.
        .###########.
        .####xxx####.
        .####xxx####.
        .#####x#####.
        .#####x#####.
        .###########.
        .............""",
    "edit": """
        ..........##.
        .........####
        ........#ss##
        .......#xx##.
        ......####...
        .....####....
        ....####.....
        ...####......
        ..####.......
        .####........
        .x##.........
        xx...........
        .............""",
}

# (fill, outline, shadow) cells per icon: parsed + traced once
_CELLS: dict[str, tuple[list, list, list, list]] = {}
_cache: dict[tuple, QIcon] = {}
_pm_cache: dict[tuple, QPixmap] = {}


def names() -> list[str]:
    return sorted(_ART)


def _parse(name: str) -> tuple[list, list, list, list]:
    """(fill, dark, tone, drop) cell lists in 16x16 grid coordinates: dark = ``x`` details + the traced outline,
    tone = ``s`` details, drop = the shadow cells."""
    got = _CELLS.get(name)
    if got is not None:
        return got
    rows = [r.strip() for r in _ART[name].strip("\n").splitlines() if r.strip()]
    assert len(rows) == ART and all(len(r) == ART for r in rows), f"icon {name}: grid must be {ART}x{ART}"
    marks = {(x, y): ch for y, r in enumerate(rows) for x, ch in enumerate(r) if ch != "."}
    # centre the drawing in the 13x13 art area (whole pixels), then offset by 1 for the outline
    xs, ys = [x for x, _ in marks], [y for _, y in marks]
    dx = (ART - (max(xs) - min(xs) + 1)) // 2 - min(xs) + 1
    dy = (ART - (max(ys) - min(ys) + 1)) // 2 - min(ys) + 1
    marks = {(x + dx, y + dy): ch for (x, y), ch in marks.items()}
    art = set(marks)
    traced = {(x + i, y + j) for x, y in art for i in (-1, 0, 1) for j in (-1, 0, 1)} - art
    body = art | traced
    drop = {(x + 1, y + 1) for x, y in body} - body
    fill = [c for c, ch in marks.items() if ch == "#"]
    dark = [c for c, ch in marks.items() if ch == "x"] + sorted(traced)
    tone = [c for c, ch in marks.items() if ch == "s"]
    out = (fill, dark, tone, sorted(drop))
    _CELLS[name] = out
    return out


def _fill_for(color: str | None, disabled: bool = False) -> str:
    fill, _o, _s = theme.icon_colors()
    t = theme.tokens()
    if disabled:
        return theme._mix(fill, t.window, 0.45)
    if not color or QColor(color) in (QColor(t.text), QColor(t.text_muted), QColor(t.accent_text)):
        return fill
    return color


def _image(name: str, scale: int, fill: str) -> QImage:
    """The icon at ``scale`` device pixels per grid pixel, on a transparent (CELL*scale)^2 image."""
    _f, outline, shadow = theme.icon_colors()
    side = CELL * scale
    img = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    if name not in _ART:
        return img
    cells_fill, cells_dark, cells_tone, cells_drop = _parse(name)
    p = QPainter(img)
    for cells, col in ((cells_drop, shadow), (cells_fill, fill), (cells_dark, outline), (cells_tone, shadow)):
        c = QColor(col)
        for x, y in cells:
            p.fillRect(x * scale, y * scale, scale, scale, c)
    p.end()
    return img


def _screen_dpr() -> float:
    s = QGuiApplication.primaryScreen() if QGuiApplication.instance() is not None else None
    return s.devicePixelRatio() if s is not None else 1.0


def _render(name: str, size: int, dpr: float, fill: str) -> QPixmap:
    """A ``size`` x ``size`` (logical) pixmap: the art at the largest integer scale that fits, centred."""
    key = (name, size, round(dpr * 100), fill, theme.icon_colors())
    pm = _pm_cache.get(key)
    if pm is not None:
        return pm
    phys = max(1, round(size * dpr))
    scale = max(1, phys // CELL)
    side = max(phys, CELL * scale)
    canvas = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(Qt.GlobalColor.transparent)
    p = QPainter(canvas)
    off = (side - CELL * scale) // 2
    p.drawImage(off, off, _image(name, scale, fill))
    p.end()
    pm = QPixmap.fromImage(canvas)
    pm.setDevicePixelRatio(side / size)
    if len(_pm_cache) > 600:
        _pm_cache.clear()
    _pm_cache[key] = pm
    return pm


def pixmap(name: str, size: int = 20, color: str | None = None) -> QPixmap:
    return _render(name, size, _screen_dpr(), _fill_for(color))


class _PixelEngine(QIconEngine):
    """Renders the icon at exactly the size and pixel ratio Qt asks for (a plain QIcon would smooth-scale one
    pixmap); the disabled state dims the fill."""

    def __init__(self, name: str, color: str | None) -> None:
        super().__init__()
        self.name, self.color = name, color

    def _pm(self, size: QSize, mode, scale: float) -> QPixmap:
        s = max(1, min(size.width(), size.height()))
        return _render(self.name, s, scale, _fill_for(self.color, mode == QIcon.Mode.Disabled))

    def pixmap(self, size: QSize, mode, state) -> QPixmap:  # noqa: N802
        return self._pm(size, mode, 1.0)

    def scaledPixmap(self, size: QSize, mode, state, scale: float) -> QPixmap:  # noqa: N802
        return self._pm(size, mode, scale)

    def paint(self, painter: QPainter, rect: QRect, mode, state) -> None:
        dev = painter.device()
        dpr = dev.devicePixelRatioF() if dev is not None else 1.0
        s = min(rect.width(), rect.height())
        pm = self._pm(QSize(s, s), mode, dpr)
        painter.drawPixmap(rect.x() + (rect.width() - s) // 2, rect.y() + (rect.height() - s) // 2, pm)

    def actualSize(self, size: QSize, mode, state) -> QSize:  # noqa: N802
        s = min(size.width(), size.height())
        return QSize(s, s)

    def clone(self) -> "QIconEngine":
        return _PixelEngine(self.name, self.color)


def icon(name: str, size: int = 20, color: str | None = None) -> QIcon:
    """An icon that renders crisply at whatever size the widget asks for (``size`` is kept for callers)."""
    key = (name, color or "", theme.tokens().dark)
    ic = _cache.get(key)
    if ic is None:
        ic = QIcon(_PixelEngine(name, color))
        _cache[key] = ic
    return ic


def sheet(sizes: tuple = (16, 24, 48), dpr: float = 1.0) -> QImage:
    """Every icon at the given sizes on the window colour, for reviewing the set (``tools`` / screenshots)."""
    t = theme.tokens()
    ns = names()
    pad = 8
    col_w = [max(s, 16) + pad * 2 for s in sizes]
    label_w = 90
    row_h = max(sizes) + pad
    w, h = label_w + sum(col_w), row_h * len(ns) + pad
    img = QImage(round(w * dpr), round(h * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(t.window))
    p = QPainter(img)
    p.setPen(QColor(t.text))
    for i, n in enumerate(ns):
        y = pad + i * row_h
        p.drawText(QRect(4, y, label_w - 8, max(sizes)), Qt.AlignmentFlag.AlignVCenter, n)
        x = label_w
        for s, cw in zip(sizes, col_w):
            p.drawPixmap(x + pad, y + (max(sizes) - s) // 2, _render(n, s, dpr, _fill_for(None)))
            x += cw
    p.end()
    return img
