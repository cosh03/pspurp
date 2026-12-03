"""Application entry: theme, context, first-run guide, main window, update check."""
from __future__ import annotations

import sys

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from pspurp.core import APP_NAME, PSPURPError
from pspurp.core import paths

from . import theme
from .brand import app_icon
from .context import AppContext
from .main_window import MainWindow
from .onboarding import OnboardingDialog, onboarding_needed
from .widgets import show_error


def create_app(argv: list[str] | None = None) -> QApplication:
    app = QApplication.instance() or QApplication(argv or sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("PSPURP")
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName("pspurp")
    app.setWindowIcon(app_icon())
    f = QFont(app.font())
    if f.pointSizeF() < 10:
        f.setPointSizeF(10)
    app.setFont(f)
    try:   # the Theme setting (Settings page): dark by default
        from pspurp.core import Settings
        theme.set_mode(Settings.load().extra.get("theme", "dark"))
    except Exception:  # noqa: BLE001 - a broken settings file must not stop the app; AppContext reports it
        pass
    theme.apply(app)
    theme.watch_system(app)
    from pspurp.ui import wheel
    wheel.install(app)   # one wheel step everywhere (~1/3 tile row), smooth trackpads
    return app


def _enable_crash_log() -> None:
    """A hard crash (segfault) skips Python's error handling; faulthandler still writes every thread's
    stack to crash.log in the app data folder, so a crash report can say where it happened."""
    import faulthandler
    from pspurp.core.paths import app_data_dir
    try:
        d = app_data_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = open(d / "crash.log", "a", encoding="utf-8")
        f.write(f"--- PSPURP started {__import__('datetime').datetime.now():%Y-%m-%d %H:%M:%S}\n")
        f.flush()
        faulthandler.enable(file=f, all_threads=True)
        _enable_crash_log.file = f   # keep the file open for the whole run
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    _enable_crash_log()
    app = create_app(argv)
    try:
        ctx = AppContext()
    except PSPURPError as e:
        show_error(None, str(e), title="PSPURP can't start")
        return 1
    win = MainWindow(ctx)
    win.show()
    if onboarding_needed(ctx.settings):
        dlg = OnboardingDialog(ctx, win)
        dlg.exec()
        win.after_onboarding(dlg.action)
    if ctx.settings.check_updates:
        QTimer.singleShot(1500, win.check_updates)
    QTimer.singleShot(3000, win.refresh_card_copies)
    win.automatch.schedule()                                  # itch.io pages for games added by hand
    win.game_updates.start()                                  # quiet daily check for newer itch.io versions
    QTimer.singleShot(5000, lambda: ctx.refresh_liked_lists(force=True))   # Liked lists (Game lists page)
    from .list_sync import attach
    attach(ctx)                                               # shared lists: pending changes go up (retries too)
    return app.exec()
