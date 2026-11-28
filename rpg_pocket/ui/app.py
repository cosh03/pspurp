"""Application entry: theme, context, welcome, main window, update check."""
from __future__ import annotations

import sys

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication

from rpg_pocket.core import APP_NAME, RPGPocketError
from rpg_pocket.core import paths

from . import theme
from .context import AppContext
from .main_window import MainWindow
from .welcome import WelcomeDialog
from .widgets import show_error


def app_icon() -> QIcon:
    icon = QIcon()
    for n in (256, 512):
        p = paths.package_dir() / "assets" / f"icon-{n}.png"
        if p.is_file():
            icon.addFile(str(p))
    return icon


def create_app(argv: list[str] | None = None) -> QApplication:
    app = QApplication.instance() or QApplication(argv or sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("RPG Pocket")
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName("rpg-pocket")
    app.setWindowIcon(app_icon())
    f = QFont(app.font())
    if f.pointSizeF() < 10:
        f.setPointSizeF(10)
    app.setFont(f)
    theme.apply(app)
    theme.watch_system(app)
    return app


def main(argv: list[str] | None = None) -> int:
    app = create_app(argv)
    try:
        ctx = AppContext()
    except RPGPocketError as e:
        show_error(None, str(e), title="RPG Pocket can't start")
        return 1
    win = MainWindow(ctx)
    win.show()
    if not ctx.settings.extra.get("welcomed"):
        dlg = WelcomeDialog(win)
        dlg.exec()
        ctx.settings.extra["welcomed"] = True
        ctx.settings.save()
    if ctx.settings.check_updates:
        QTimer.singleShot(1500, win.check_updates)
    return app.exec()
