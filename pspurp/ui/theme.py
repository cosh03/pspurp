"""Pixel-art light / dark theme (matches the PSPURP HOME menu) that follows the system.

Colours and spacing come from theme_tokens.py (generated from the PSPURP theme's theme.json, see docs/THEME.md); every
other module gets colours from ``tokens()``. Square 1-2 px borders, hard offset shadows, pixel-font headers and chips.

Override for screenshots or tests with ``PSPURP_THEME=light|dark``.
"""
from __future__ import annotations

import hashlib
import os
import struct
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QGuiApplication, QPainter, QPalette
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel

from . import theme_tokens as TT


@dataclass(frozen=True)
class Tokens:
    dark: bool
    window: str
    surface: str        # cards, panels
    surface_alt: str    # hovered cards, sidebar, bar tracks
    border: str         # quiet 1 px lines (inputs, idle cards)
    text: str
    text_muted: str
    accent: str
    accent_text: str
    accent_soft: str    # = selection colour
    ok: str
    ok_soft: str
    warn: str
    warn_soft: str
    danger: str
    danger_soft: str
    info: str
    info_soft: str
    edge: str           # pixel frame colour (selected items, focused fields, sidebar rule)
    sel: str            # selection fill
    shadow: str         # hard pixel shadow


def _mix(a: str, b: str, f: float) -> str:
    """``f`` of colour ``a`` over colour ``b`` (derived shades stay tied to theme_tokens)."""
    ca, cb = QColor(a), QColor(b)
    return QColor(round(ca.red() * f + cb.red() * (1 - f)), round(ca.green() * f + cb.green() * (1 - f)),
                  round(ca.blue() * f + cb.blue() * (1 - f))).name()


def _from_tokens(src: dict, dark: bool) -> Tokens:
    s = src
    return Tokens(
        dark=dark, window=s["bg"], surface=s["surface"], surface_alt=s["bar_bg"],
        border=_mix(s["edge"], s["surface"], 0.45), text=s["text"], text_muted=s["dim"],
        accent=s["accent"], accent_text=s["bg"] if dark else s["surface"], accent_soft=s["sel"],
        ok=s["ok"], ok_soft=_mix(s["ok"], s["surface"], 0.18), warn=s["warn"], warn_soft=_mix(s["warn"], s["surface"], 0.18),
        danger=s["error"], danger_soft=_mix(s["error"], s["surface"], 0.18), info=s["accent"], info_soft=s["sel"],
        edge=s["edge"], sel=s["sel"], shadow=s["shadow"],
    )


LIGHT = _from_tokens(TT.LIGHT, False)
DARK = _from_tokens(TT.DARK, True)
SP = TT.SPACING
SHADOW = SP.get("shadow_offset", SP.get("shadow", 2))   # hard shadow offset, px
PIXEL_FAMILY = TT.FONTS["pixel_display"]["family"]

UI_FAMILY = TT.FONTS["pixel_ui"]["family"]   # Pixel Operator: native 16 px grid, so only 16/32 px are crisp

# Pixel icon colours (icons.py), styled like the PSPURP wordmark: light lilac fill, near-black outline, hard purple
# drop shadow. Kept here, next to the generated tokens, because only the PC app draws these icons.
ICON_TOKENS = {
    "dark": {"icon_fill": "#D8C6FF", "icon_outline": "#14081E", "icon_shadow": "#4A2A8A"},
    "light": {"icon_fill": "#D8C6FF", "icon_outline": "#14081E", "icon_shadow": "#9C86DA"},
}


def icon_colors() -> tuple[str, str, str]:
    """(fill, outline, shadow) for pixel icons in the current theme."""
    c = ICON_TOKENS["dark" if _current.dark else "light"]
    return c["icon_fill"], c["icon_outline"], c["icon_shadow"]


# ---- one spacing scale for every page: multiples of the theme's 4 px gap ----------------------------------
UNIT = SP["gap"]                 # 4 px


def sp(n: int) -> int:
    """``n`` steps of the spacing scale (4 px each)."""
    return n * UNIT


PAGE_MARGINS = (sp(6), sp(6), sp(6), sp(5))   # left, top, right, bottom of every main page
PAGE_GAP = sp(3)        # between the blocks of a page (header, toolbar, content)
TITLE_GAP = sp(1)       # page title -> its subtitle
BAR_GAP = sp(2)         # between controls in a toolbar / filter row
GRID_GAP = sp(3)        # between cards in a grid, both ways
NAV_ICON = sp(6)        # sidebar icons (24 px: the 16 px pixel grid at 1x, 2x on HiDPI)


def control_height() -> int:
    """One height for every control in a toolbar (line edits, combos, buttons, chips): the UI font's line plus
    the pad, rounded up to the spacing scale."""
    from PySide6.QtWidgets import QApplication
    fm = QFontMetrics(QApplication.font())
    h = fm.height() + sp(3)
    return -(-h // UNIT) * UNIT


_current: Tokens = DARK
_mode = "dark"          # "dark" (default) / "light" / "system"; see set_mode()
_fonts_loaded = False
FONT_FILES = ("PressStart2P-Regular.ttf", "PixelOperator.ttf", "PixelOperator-Bold.ttf")


def load_pixel_font() -> bool:
    """Register the bundled pixel fonts (Press Start 2P OFL, Pixel Operator CC0) once; False if missing."""
    global _fonts_loaded
    if not _fonts_loaded:
        from pspurp.core import paths
        d = paths.package_dir() / "assets" / "fonts"
        _fonts_loaded = all((d / n).is_file() and QFontDatabase.addApplicationFont(str(d / n)) >= 0 for n in FONT_FILES)
    return _fonts_loaded


def pixel_font(px: int = 16, family: str = UI_FAMILY, bold: bool = False) -> QFont:
    """A pixel font at an exact pixel size (never points, so DPI scaling can't put it off its grid), unhinted and
    not antialiased. Press Start 2P: multiples of 8 px; Pixel Operator: multiples of 16 px. Default: the chip font
    (Pixel Operator 16); headers pick their own via PIXEL_NAMES."""
    load_pixel_font()
    f = QFont(family)
    f.setPixelSize(px)
    f.setBold(bold)
    f.setStyleStrategy(QFont.StyleStrategy.NoAntialias)
    f.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    return f


# objectName -> (family, px, bold): labels/buttons with these names get a pixel font (see _PixelFonts)
PIXEL_NAMES = {
    "AppTitle": (PIXEL_FAMILY, 16, False),
    "Title": (UI_FAMILY, 32, True),          # page/dialog headers: Pixel Operator Bold, 2x its 16 px grid
    "SectionTitle": (PIXEL_FAMILY, 16, False),   # sub-headers: Press Start 2P, 2x its 8 px grid
    "Badge": (UI_FAMILY, 16, False),         # chips/badges: Pixel Operator at its native 16 px
}


class _PixelFonts(QObject):
    """Gives named headers (Title, SectionTitle, ...) the pixel font when they are polished, so every page and
    dialog gets it without each one setting fonts by hand."""

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if ev.type() == QEvent.Type.Polish and isinstance(obj, (QLabel, QAbstractButton)):
            spec = PIXEL_NAMES.get(obj.objectName())
            if spec:
                obj.setFont(pixel_font(spec[1], spec[0], spec[2]))
                if isinstance(obj, QLabel) and obj.indent() < 0:
                    obj.setIndent(0)   # a styled label would indent by half an "x": headers line up with the page
        return False


_pixel_filter: _PixelFonts | None = None


def paint_frame(p: QPainter, rect, fill: str, line: str, width: int = 1, shadow: bool = True) -> None:
    """A square pixel panel: hard shadow offset down-right, ``width`` px border, flat fill. No antialiasing."""
    r = rect.toRect() if hasattr(rect, "toRect") else QRect(rect)
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    if shadow:
        s = SHADOW
        p.fillRect(r.translated(s, s), QColor(_current.shadow))
    if width > 0:
        p.fillRect(r, QColor(line))
    p.fillRect(r.adjusted(width, width, -width, -width), QColor(fill))
    p.restore()


def paint_badge(p: QPainter, x: int, y: int, text: str, fg: str, bg: str, max_w: int = 0, font: QFont | None = None) -> int:
    """A square pixel badge (pixel font, 1 px border in a faded foreground); returns its width."""
    f = font or pixel_font()
    p.save()
    p.setFont(f)
    fm = QFontMetrics(f)
    if max_w:
        text = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(max_w - 12, 16))
    w = fm.horizontalAdvance(text) + 12
    h = fm.height() + 6
    paint_frame(p, QRect(x, y, w, h), bg, _mix(fg, bg, 0.5), 1, shadow=False)
    p.setPen(QColor(fg))
    p.drawText(QRect(x, y + 1, w, h), Qt.AlignmentFlag.AlignCenter, text)
    p.restore()
    return w


def badge_width(text: str) -> int:
    return QFontMetrics(pixel_font()).horizontalAdvance(text) + 12


def tokens() -> Tokens:
    return _current


MODES = ("dark", "light", "system")


def mode() -> str:
    return _mode


def set_mode(m: str | None, app: QApplication | None = None) -> None:
    """Pick the theme setting (dark is the default); with ``app`` it is applied right away."""
    global _mode
    _mode = m if m in MODES else "dark"
    if app is not None:
        apply(app)


def wants_dark() -> bool:
    """PSPURP_THEME (tests, screenshots) beats the setting; "system" asks the OS."""
    forced = os.environ.get("PSPURP_THEME", "").lower()
    if forced in ("dark", "light"):
        return forced == "dark"
    if _mode != "system":
        return _mode == "dark"
    return system_prefers_dark()


def system_prefers_dark() -> bool:
    hints = QGuiApplication.styleHints()
    scheme = hints.colorScheme() if hasattr(hints, "colorScheme") else None
    if scheme == Qt.ColorScheme.Dark:
        return True
    if scheme == Qt.ColorScheme.Light:
        return False
    # Unknown: fall back to the platform palette
    pal = QGuiApplication.palette()
    return pal.color(QPalette.ColorRole.Window).lightness() < 128


def _palette(t: Tokens) -> QPalette:
    p = QPalette()
    c = QColor
    p.setColor(QPalette.ColorRole.Window, c(t.window))
    p.setColor(QPalette.ColorRole.WindowText, c(t.text))
    p.setColor(QPalette.ColorRole.Base, c(t.surface))
    p.setColor(QPalette.ColorRole.AlternateBase, c(t.surface_alt))
    p.setColor(QPalette.ColorRole.Text, c(t.text))
    p.setColor(QPalette.ColorRole.Button, c(t.surface))
    p.setColor(QPalette.ColorRole.ButtonText, c(t.text))
    p.setColor(QPalette.ColorRole.ToolTipBase, c(t.surface))
    p.setColor(QPalette.ColorRole.ToolTipText, c(t.text))
    p.setColor(QPalette.ColorRole.PlaceholderText, c(t.text_muted))
    p.setColor(QPalette.ColorRole.Highlight, c(t.accent))
    p.setColor(QPalette.ColorRole.HighlightedText, c(t.accent_text))
    p.setColor(QPalette.ColorRole.Link, c(t.accent))
    p.setColor(QPalette.ColorRole.Light, c(t.surface_alt))
    p.setColor(QPalette.ColorRole.Midlight, c(t.border))
    p.setColor(QPalette.ColorRole.Mid, c(t.border))
    p.setColor(QPalette.ColorRole.Dark, c(t.shadow))
    p.setColor(QPalette.ColorRole.Shadow, c(t.shadow))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, c(t.text_muted))
    return p


def indicator_edge(t: Tokens) -> str:
    """An unticked box's outline: the quiet border colour (under 2:1) made it nearly invisible on cards; this
    keeps 3:1 against the card and the window (a control's outline needs that to be seen) in both themes."""
    return _mix(t.edge, t.surface, 0.8)


# Pixel indicators. A radio is a stepped-pixel circle with a square-ish dot, a checkbox stays a square with a pixel
# tick: the eye tells "one of" from "any of" at a glance. 14 px = the checkbox's 12 px box plus its 1 px border.
RADIO_RING = (
    ".....####.....",
    "...##....##...",
    "..#........#..",
    ".#..........#.",
    ".#..........#.",
    "#............#",
    "#............#",
    "#............#",
    "#............#",
    ".#..........#.",
    ".#..........#.",
    "..#........#..",
    "...##....##...",
    ".....####.....",
)
RADIO_DOT = (           # drawn at (4, 4)
    "..##..",
    ".####.",
    "######",
    "######",
    ".####.",
    "..##..",
)
CHECK_TICK = (          # the checked box's 10 px inside (12 px box, 2 px frame)
    "..........",
    "..........",
    "........#.",
    ".......##.",
    ".#....##..",
    ".##..##...",
    "..####....",
    "...##.....",
    "..........",
    "..........",
)


def _png(rows: list[list[str | None]], scale: int) -> bytes:
    """A tiny RGBA PNG from rows of '#rrggbb' / None (transparent), each pixel ``scale`` x ``scale``. Plain zlib, so
    the style sheet can be built before (or without) a QGuiApplication."""
    raw = b""
    for row in rows:
        line = b"".join((bytes.fromhex(c[1:]) + b"\xff") if c else b"\0\0\0\0" for c in row for _ in range(scale))
        raw += (b"\0" + line) * scale
    h, w = len(rows) * scale, len(rows[0]) * scale

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _radio_pixels(ring: str, fill: str, dot: str | None) -> list[list[str | None]]:
    rows: list[list[str | None]] = []
    for y, line in enumerate(RADIO_RING):
        ring_x = [x for x, c in enumerate(line) if c == "#"]
        row: list[str | None] = []
        for x, c in enumerate(line):
            inside = ring_x and min(ring_x) < x < max(ring_x) and 0 < y < len(RADIO_RING) - 1
            row.append(ring if c == "#" else fill if inside else None)
        rows.append(row)
    if dot:
        for y, line in enumerate(RADIO_DOT):
            for x, c in enumerate(line):
                if c == "#":
                    rows[4 + y][4 + x] = dot
    return rows


def _tick_pixels(color: str) -> list[list[str | None]]:
    return [[color if c == "#" else None for c in line] for line in CHECK_TICK]


INDICATOR_DIR = Path(tempfile.gettempdir()) / "pspurp-ui"


def indicator_images(t: Tokens) -> dict[str, str]:
    """The radio / tick pictures for ``t``, written once per colour set (and an @2x copy for HiDPI screens); returns
    name -> path for the style sheet's url()."""
    ind = indicator_edge(t)
    dis_ring, dis_fill = t.border, t.surface_alt
    specs = {
        "radio": _radio_pixels(ind, t.surface, None),
        "radio_hover": _radio_pixels(t.edge, t.surface, None),
        "radio_on": _radio_pixels(t.edge, t.surface, t.accent),
        "radio_off_dis": _radio_pixels(dis_ring, dis_fill, None),
        "radio_on_dis": _radio_pixels(dis_ring, dis_fill, t.text_muted),
        "tick": _tick_pixels(t.accent_text),
        "tick_dis": _tick_pixels(t.text_muted),
    }
    out: dict[str, str] = {}
    for name, rows in specs.items():
        key = hashlib.sha1(repr(rows).encode()).hexdigest()[:10]
        path = INDICATOR_DIR / f"{name}-{key}.png"
        try:
            if not path.exists():
                INDICATOR_DIR.mkdir(parents=True, exist_ok=True)
                for p, scale in ((path, 1), (path.with_name(f"{path.stem}@2x.png"), 2)):
                    tmp = p.with_suffix(f".{os.getpid()}.tmp")
                    tmp.write_bytes(_png(rows, scale))
                    os.replace(tmp, p)
        except OSError:
            continue     # no writable temp dir: that indicator falls back to the plain square style
        out[name] = path.as_posix()
    return out


def _indicator_rules(t: Tokens) -> str:
    img = indicator_images(t)
    pairs = (("QRadioButton::indicator", "radio"), ("QRadioButton::indicator:hover", "radio_hover"),
             ("QRadioButton::indicator:checked", "radio_on"), ("QRadioButton::indicator:disabled", "radio_off_dis"),
             ("QRadioButton::indicator:checked:disabled", "radio_on_dis"),
             ("QCheckBox::indicator:checked", "tick"), ("QCheckBox::indicator:checked:disabled", "tick_dis"))
    rules = [f'{sel} {{ image: url("{img[name]}"); }}' for sel, name in pairs if name in img]
    if all(n in img for n in ("radio", "radio_on")):
        # the ring is the picture: no box border or fill behind it
        rules.insert(0, "QRadioButton::indicator, QRadioButton::indicator:hover, QRadioButton::indicator:checked, "
                        "QRadioButton::indicator:disabled { width: 14px; height: 14px; border: none; background: transparent; }")
    return "\n    ".join(rules)


def stylesheet(t: Tokens) -> str:
    b, f, s = SP["border"], SP["frame"], SHADOW
    raised = f"border: {b}px solid {t.border}; border-right: {s}px solid {t.shadow}; border-bottom: {s}px solid {t.shadow};"
    ind = indicator_edge(t)
    return f"""
    QMainWindow, QDialog {{ background: {t.window}; }}
    QWidget#Sidebar {{ background: {t.surface}; border-right: {f}px solid {t.edge}; }}
    QToolButton#NavButton {{
        background: transparent; border: {b}px solid transparent; padding: 0; text-align: left;
        color: {t.text}; font-size: 10.5pt;
    }}
    QToolButton#NavButton:hover {{ background: {t.surface_alt}; }}
    QWidget#NavRule {{ background: {t.border}; }}
    QToolButton#NavButton:checked {{ background: {t.sel}; color: {t.text}; border-color: {t.edge}; }}
    QFrame#Card {{ background: {t.surface}; {raised} }}
    QFrame#DropZone {{ background: {t.surface}; border: {f}px dashed {t.border}; }}
    QFrame#DropZone[active="true"] {{ border: {f}px solid {t.edge}; background: {t.sel}; }}
    QFrame#DropZone[overlay="true"] {{ border: {f}px solid {t.edge};
        background: rgba({QColor(t.sel).red()}, {QColor(t.sel).green()}, {QColor(t.sel).blue()}, 225); }}
    QLabel#AppTitle {{ color: {t.accent}; }}
    QLabel#Title {{ color: {t.text}; padding-bottom: 2px; }}
    QLabel#Subtitle {{ font-size: 10pt; color: {t.text_muted}; }}
    QLabel#Muted {{ color: {t.text_muted}; }}
    QLabel#Warn {{ color: {t.warn}; }}
    QLabel#SpaceText {{ color: {t.text}; }}
    QLabel#SectionTitle, QPushButton#SectionTitle {{ color: {t.accent}; margin-top: 2px; margin-bottom: 6px; }}
    QLabel#DetailTitle {{ font-size: 11.5pt; font-weight: bold; margin-top: 6px; }}
    QPushButton {{ background: {t.surface}; {raised} padding: 5px 13px; min-height: 18px; color: {t.text}; }}
    QPushButton:hover {{ background: {t.surface_alt}; border-top-color: {t.edge}; border-left-color: {t.edge}; }}
    QPushButton:pressed {{
        background: {t.sel}; border: {b}px solid {t.edge}; border-top: {s}px solid {t.shadow}; border-left: {s}px solid {t.shadow};
    }}
    QPushButton:disabled {{ color: {t.text_muted}; background: {t.window}; border-right-color: {t.border}; border-bottom-color: {t.border}; }}
    QPushButton#Primary {{ background: {t.accent}; color: {t.accent_text}; border-top-color: {t.edge}; border-left-color: {t.edge}; font-weight: bold; }}
    QPushButton#Primary:hover {{ background: {_mix(t.accent, t.surface, 0.85)}; }}
    QPushButton#Primary:pressed {{ background: {t.edge}; }}
    QPushButton#Primary:disabled {{ background: {t.surface_alt}; color: {t.text_muted}; border-color: {t.border}; }}
    QPushButton#Danger {{ color: {t.danger}; }}
    QPushButton#Danger:hover {{ background: {t.danger_soft}; border-top-color: {t.danger}; border-left-color: {t.danger}; }}
    QPushButton#Danger:disabled {{ color: {t.text_muted}; }}
    QPushButton#Segment {{
        background: transparent; border: {b}px solid transparent; padding: 5px 14px; color: {t.text_muted}; font-weight: bold;
    }}
    QPushButton#Segment:hover {{ background: {t.surface_alt}; color: {t.text}; }}
    QPushButton#Segment:checked {{ background: {t.sel}; color: {t.text}; border-color: {t.edge}; }}
    QPushButton#TagChip {{
        background: transparent; border: {b}px solid {t.border}; padding: 2px 10px; color: {t.text_muted}; font-size: 8.5pt;
    }}
    QPushButton#TagChip:hover {{ background: {t.surface_alt}; color: {t.text}; }}
    QPushButton#TagChip:checked {{ background: {t.sel}; color: {t.text}; border-color: {t.edge}; font-weight: bold; }}
    QPushButton#Flat {{ border: none; background: transparent; }}
    QPushButton#Flat:hover {{ background: {t.surface_alt}; }}
    QPushButton#Flat:pressed {{ background: {t.sel}; border: none; }}
    QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox {{
        background: {t.surface}; border: {b}px solid {t.border}; padding: 5px 8px; color: {t.text};
        selection-background-color: {t.sel}; selection-color: {t.text};
    }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus {{ border-color: {t.edge}; }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox QAbstractItemView {{ background: {t.surface}; border: {b}px solid {t.edge}; selection-background-color: {t.sel}; selection-color: {t.text}; }}
    QListView, QTreeView, QTableView {{
        background: {t.surface}; border: {b}px solid {t.border}; outline: none;
        selection-background-color: {t.sel}; selection-color: {t.text};
    }}
    QListView#LibraryView {{ background: transparent; border: none; }}
    QListWidget::item {{ padding: 4px 5px; border: {b}px solid transparent; }}
    QListWidget::item:hover {{ background: {t.surface_alt}; }}
    QListWidget::item:selected {{ background: {t.sel}; color: {t.text}; border: {b}px solid {t.edge}; }}
    QTreeView::item:selected, QTableView::item:selected {{ background: {t.sel}; color: {t.text}; }}
    QSplitter::handle:horizontal {{ width: 1px; margin: 0 6px; }}
    QScrollBar:vertical {{ background: {t.window}; width: 10px; margin: 0; border-left: {b}px solid {t.border}; }}
    QScrollBar::handle:vertical {{ background: {t.border}; min-height: 30px; margin: 2px; }}
    QScrollBar::handle:vertical:hover {{ background: {t.edge}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    QScrollBar:horizontal {{ background: {t.window}; height: 10px; margin: 0; border-top: {b}px solid {t.border}; }}
    QScrollBar::handle:horizontal {{ background: {t.border}; min-width: 30px; margin: 2px; }}
    QScrollBar::handle:horizontal:hover {{ background: {t.edge}; }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}
    QHeaderView::section {{ background: {t.surface_alt}; border: none; border-bottom: {b}px solid {t.edge}; padding: 6px; }}
    QProgressBar {{ background: {t.surface_alt}; border: {b}px solid {t.border}; height: 12px; text-align: center; color: transparent; }}
    QProgressBar::chunk {{ background: {t.accent}; }}
    QProgressBar#SpaceBar::chunk {{ background: {t.ok}; }}
    QProgressBar#SpaceBar[tight="true"]::chunk {{ background: {t.warn}; }}
    QProgressBar#SpaceBar[full="true"]::chunk {{ background: {t.danger}; }}
    QScrollArea {{ border: none; background: transparent; }}
    QScrollArea > QWidget > QWidget {{ background: transparent; }}
    QCheckBox, QRadioButton {{ spacing: 8px; }}
    QCheckBox::indicator, QRadioButton::indicator {{ width: 12px; height: 12px; border: {b}px solid {ind}; background: {t.surface}; }}
    QCheckBox::indicator:hover, QRadioButton::indicator:hover {{ border-color: {t.edge}; }}
    QCheckBox::indicator:checked {{ background: {t.accent}; border: {f}px solid {t.edge}; width: 10px; height: 10px; }}
    QRadioButton::indicator:checked {{ border-color: {t.edge}; background: {t.accent}; }}
    QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{ background: {t.surface_alt}; border-color: {t.border}; }}
    {_indicator_rules(t)}
    QGroupBox {{ {raised} margin-top: 14px; padding: 12px 10px 8px 10px; background: {t.surface}; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 4px; font-weight: bold; color: {t.accent}; }}
    QToolTip {{ background: {t.surface}; color: {t.text}; border: {b}px solid {t.edge}; padding: 4px; }}
    QSplitter::handle {{ background: {t.border}; }}
    QMenu {{ background: {t.surface}; border: {b}px solid {t.edge}; padding: 3px; }}
    QMenu::item {{ padding: 5px 17px; border: {b}px solid transparent; }}
    QMenu::item:selected {{ background: {t.sel}; border-color: {t.edge}; }}
    QMenu::separator {{ height: 1px; background: {t.border}; margin: 3px 4px; }}
    QTabWidget::pane {{ border: {b}px solid {t.border}; background: {t.surface}; top: -1px; }}
    QTabBar::tab {{ background: transparent; padding: 7px 14px; border: {b}px solid transparent; border-bottom: none; color: {t.text_muted}; }}
    QTabBar::tab:hover {{ color: {t.text}; }}
    QTabBar::tab:selected {{ background: {t.sel}; color: {t.text}; border-color: {t.edge}; border-top: {f}px solid {t.edge}; }}
    """


def apply(app: QApplication, dark: bool | None = None) -> Tokens:
    """Apply the light or dark theme to the whole app (Fusion style for a consistent cross-platform look)."""
    global _current
    if dark is None:
        dark = wants_dark()
    changed = _current is not (DARK if dark else LIGHT)
    _current = DARK if dark else LIGHT
    # setStyle and setStyleSheet each re-polish every live widget, even when nothing changed (a new QStyle; Qt
    # doesn't compare the sheet): only when needed. Re-applying the same theme was most of the PSP page tests'
    # time on a loaded machine, and a Settings change with the same theme stays instant.
    if app.property("pspurpFusion") is not True:
        app.setStyle("Fusion")
        app.setProperty("pspurpFusion", True)
    load_pixel_font()
    global _pixel_filter
    if _pixel_filter is None:
        _pixel_filter = _PixelFonts(app)
        app.installEventFilter(_pixel_filter)
    app.setPalette(_palette(_current))
    sheet = stylesheet(_current)
    if app.styleSheet() != sheet:
        app.setStyleSheet(sheet)
    if changed:
        notifier.changed.emit()
    return _current


class _Notifier(QObject):
    changed = Signal()   # the palette switched (dark <-> light): widgets that paint cached colours refresh


notifier = _Notifier()


def retheme_all() -> None:
    """After a live switch: widgets that baked colours in at creation (chips, icon buttons, nav) redo them."""
    for w in QApplication.allWidgets():
        fn = getattr(w, "retheme", None)
        if callable(fn):
            fn()
        w.update()


notifier.changed.connect(retheme_all)


def watch_system(app: QApplication) -> None:
    """Re-apply the theme when the OS switches between light and dark."""
    hints = QGuiApplication.styleHints()
    if hasattr(hints, "colorSchemeChanged"):
        hints.colorSchemeChanged.connect(lambda _s: apply(app) if _mode == "system" else None)
