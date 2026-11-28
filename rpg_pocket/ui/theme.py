"""Light / dark theme that follows the system. Tokens are plain colours used by widgets and the stylesheet.

Override for screenshots or tests with ``RPG_POCKET_THEME=light|dark``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication


@dataclass(frozen=True)
class Tokens:
    dark: bool
    window: str
    surface: str        # cards, panels
    surface_alt: str    # hovered cards, sidebar
    border: str
    text: str
    text_muted: str
    accent: str
    accent_text: str
    accent_soft: str
    ok: str
    ok_soft: str
    warn: str
    warn_soft: str
    danger: str
    danger_soft: str
    info: str
    info_soft: str


LIGHT = Tokens(
    dark=False, window="#f4f5f7", surface="#ffffff", surface_alt="#eceef2", border="#d9dce3",
    text="#1c1f26", text_muted="#6b7280", accent="#3b6fe0", accent_text="#ffffff", accent_soft="#e3ebfc",
    ok="#1f8a4c", ok_soft="#dcf3e4", warn="#b26a00", warn_soft="#fdebcf", danger="#c23b3b", danger_soft="#fbe0e0",
    info="#2b6cb0", info_soft="#dfeafc",
)
DARK = Tokens(
    dark=True, window="#1b1d22", surface="#24272e", surface_alt="#2d3139", border="#3a3f49",
    text="#eceef2", text_muted="#9aa1ad", accent="#6b93f0", accent_text="#0f1420", accent_soft="#2a3550",
    ok="#5dcc8a", ok_soft="#1f3a2b", warn="#f0b45a", warn_soft="#3f3320", danger="#f07575", danger_soft="#44262a",
    info="#7fb0f5", info_soft="#22324a",
)

_current: Tokens = LIGHT


def tokens() -> Tokens:
    return _current


def system_prefers_dark() -> bool:
    forced = os.environ.get("RPG_POCKET_THEME", "").lower()
    if forced in ("dark", "light"):
        return forced == "dark"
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
    p.setColor(QPalette.ColorRole.Dark, c(t.border))
    p.setColor(QPalette.ColorRole.Shadow, c("#000000"))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, c(t.text_muted))
    return p


def stylesheet(t: Tokens) -> str:
    return f"""
    QMainWindow, QDialog {{ background: {t.window}; }}
    QWidget#Sidebar {{ background: {t.surface_alt}; border-right: 1px solid {t.border}; }}
    QToolButton#NavButton {{
        background: transparent; border: none; border-radius: 8px; padding: 9px 12px; text-align: left;
        color: {t.text}; font-size: 10.5pt;
    }}
    QToolButton#NavButton:hover {{ background: {t.border}; }}
    QToolButton#NavButton:checked {{ background: {t.accent_soft}; color: {t.accent}; font-weight: 600; }}
    QFrame#Card {{ background: {t.surface}; border: 1px solid {t.border}; border-radius: 10px; }}
    QFrame#DropZone {{ background: {t.surface}; border: 2px dashed {t.border}; border-radius: 14px; }}
    QFrame#DropZone[active="true"] {{ border-color: {t.accent}; background: {t.accent_soft}; }}
    QLabel#Title {{ font-size: 17pt; font-weight: 600; }}
    QLabel#Subtitle {{ font-size: 10pt; color: {t.text_muted}; }}
    QLabel#Muted {{ color: {t.text_muted}; }}
    QLabel#SectionTitle {{ font-size: 11.5pt; font-weight: 600; margin-top: 6px; }}
    QPushButton {{
        background: {t.surface}; border: 1px solid {t.border}; border-radius: 7px; padding: 6px 14px; min-height: 18px;
    }}
    QPushButton:hover {{ background: {t.surface_alt}; }}
    QPushButton:pressed {{ background: {t.border}; }}
    QPushButton:disabled {{ color: {t.text_muted}; }}
    QPushButton#Primary {{ background: {t.accent}; color: {t.accent_text}; border-color: {t.accent}; font-weight: 600; }}
    QPushButton#Primary:hover {{ background: {QColor(t.accent).lighter(110).name()}; }}
    QPushButton#Primary:disabled {{ background: {t.border}; color: {t.text_muted}; border-color: {t.border}; }}
    QPushButton#Danger {{ color: {t.danger}; }}
    QPushButton#Danger:hover {{ background: {t.danger_soft}; }}
    QPushButton#Segment {{
        background: transparent; border: 1px solid transparent; border-radius: 16px; padding: 5px 14px;
        color: {t.text_muted}; font-weight: 600;
    }}
    QPushButton#Segment:hover {{ background: {t.surface_alt}; color: {t.text}; }}
    QPushButton#Segment:checked {{ background: {t.accent_soft}; color: {t.accent}; }}
    QPushButton#TagChip {{
        background: transparent; border: 1px solid {t.border}; border-radius: 12px; padding: 2px 10px;
        color: {t.text_muted}; font-size: 8.5pt;
    }}
    QPushButton#TagChip:hover {{ background: {t.surface_alt}; color: {t.text}; }}
    QPushButton#TagChip:checked {{ background: {t.accent_soft}; color: {t.accent}; border-color: {t.accent_soft}; font-weight: 600; }}
    QPushButton#Flat {{ border: none; background: transparent; }}
    QPushButton#Flat:hover {{ background: {t.surface_alt}; }}
    QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox {{
        background: {t.surface}; border: 1px solid {t.border}; border-radius: 7px; padding: 5px 8px;
        selection-background-color: {t.accent}; selection-color: {t.accent_text};
    }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{ border-color: {t.accent}; }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox QAbstractItemView {{ background: {t.surface}; border: 1px solid {t.border}; selection-background-color: {t.accent_soft}; selection-color: {t.text}; }}
    QListView, QTreeView, QTableView {{
        background: {t.surface}; border: 1px solid {t.border}; border-radius: 8px; outline: none;
        selection-background-color: {t.accent_soft}; selection-color: {t.text};
    }}
    QListView#LibraryView {{ background: transparent; border: none; }}
    QListWidget::item {{ padding: 5px 6px; border-radius: 6px; }}
    QListWidget::item:selected {{ background: {t.accent_soft}; color: {t.text}; }}
    QSplitter::handle:horizontal {{ width: 1px; margin: 0 6px; }}
    QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
    QScrollBar::handle:vertical {{ background: {t.border}; border-radius: 4px; min-height: 30px; }}
    QScrollBar::handle:vertical:hover {{ background: {t.text_muted}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
    QScrollBar::handle:horizontal {{ background: {t.border}; border-radius: 4px; min-width: 30px; }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}
    QHeaderView::section {{ background: {t.surface_alt}; border: none; border-bottom: 1px solid {t.border}; padding: 6px; }}
    QProgressBar {{ background: {t.surface_alt}; border: none; border-radius: 6px; height: 12px; text-align: center; color: transparent; }}
    QProgressBar::chunk {{ background: {t.accent}; border-radius: 6px; }}
    QProgressBar#SpaceBar::chunk {{ background: {t.ok}; }}
    QProgressBar#SpaceBar[tight="true"]::chunk {{ background: {t.warn}; }}
    QProgressBar#SpaceBar[full="true"]::chunk {{ background: {t.danger}; }}
    QScrollArea {{ border: none; background: transparent; }}
    QScrollArea > QWidget > QWidget {{ background: transparent; }}
    QCheckBox, QRadioButton {{ spacing: 8px; }}
    QGroupBox {{ border: 1px solid {t.border}; border-radius: 10px; margin-top: 14px; padding: 12px 10px 8px 10px; background: {t.surface}; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 4px; font-weight: 600; }}
    QToolTip {{ background: {t.surface}; color: {t.text}; border: 1px solid {t.border}; padding: 4px; }}
    QSplitter::handle {{ background: {t.border}; }}
    QMenu {{ background: {t.surface}; border: 1px solid {t.border}; padding: 4px; }}
    QMenu::item {{ padding: 6px 18px; border-radius: 5px; }}
    QMenu::item:selected {{ background: {t.accent_soft}; }}
    QTabWidget::pane {{ border: 1px solid {t.border}; border-radius: 8px; background: {t.surface}; top: -1px; }}
    QTabBar::tab {{ background: transparent; padding: 7px 14px; border: 1px solid transparent; border-bottom: none; }}
    QTabBar::tab:selected {{ background: {t.surface}; border-color: {t.border}; border-top-left-radius: 7px; border-top-right-radius: 7px; }}
    """


def apply(app: QApplication, dark: bool | None = None) -> Tokens:
    """Apply the light or dark theme to the whole app (Fusion style for a consistent cross-platform look)."""
    global _current
    if dark is None:
        dark = system_prefers_dark()
    _current = DARK if dark else LIGHT
    app.setStyle("Fusion")
    app.setPalette(_palette(_current))
    app.setStyleSheet(stylesheet(_current))
    return _current


def watch_system(app: QApplication) -> None:
    """Re-apply the theme when the OS switches between light and dark."""
    hints = QGuiApplication.styleHints()
    if hasattr(hints, "colorSchemeChanged") and not os.environ.get("RPG_POCKET_THEME"):
        hints.colorSchemeChanged.connect(lambda _s: apply(app))
