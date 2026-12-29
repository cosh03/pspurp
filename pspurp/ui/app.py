"""Application entry: theme, context, first-run guide, main window, update check."""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from pspurp.core import APP_NAME, PSPURPError
from pspurp.core import paths
from pspurp.core.child_env import give_back_qt
from pspurp.core.errors import LibraryMissing

from . import theme
from .brand import app_icon
from .context import AppContext
from .main_window import MainWindow
from .onboarding import OnboardingDialog, onboarding_needed
from .widgets import confirm, show_error
from .widgets import run_modal


def create_app(argv: list[str] | None = None) -> QApplication:
    app = QApplication.instance() or QApplication(argv or sys.argv)
    give_back_qt()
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
        from pspurp.core import Settings, swap_journal
        swap_journal.recover_first()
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
        return
    _log_python_errors(f)


def _log_python_errors(f) -> None:
    """An exception in a Qt slot or a plain thread is only printed to stderr, which the windowed build doesn't
    have: also append it to crash.log (the default hooks still run)."""
    import sys
    import threading
    import traceback
    old_hook, old_thread_hook = sys.excepthook, threading.excepthook

    def write(kind: str, et, ev, tb) -> None:
        try:
            f.write(f"--- {kind} {__import__('datetime').datetime.now():%H:%M:%S}\n")
            f.write("".join(traceback.format_exception(et, ev, tb)))
            f.flush()
        except (OSError, ValueError):
            pass

    def hook(et, ev, tb) -> None:
        write("unhandled error", et, ev, tb)
        old_hook(et, ev, tb)

    def thread_hook(a) -> None:
        if a.exc_type is not SystemExit:
            write(f"unhandled error in thread {a.thread.name if a.thread else '?'}", a.exc_type, a.exc_value,
                  a.exc_traceback)
        old_thread_hook(a)

    sys.excepthook, threading.excepthook = hook, thread_hook


def _open_context() -> AppContext | None:
    """The app's context; None = quit. A library folder the owner picked that isn't there is asked about, never
    replaced by a new empty library."""
    while True:
        try:
            return AppContext()
        except LibraryMissing as e:
            what = _ask_missing(str(e))
            if what == "quit":
                return None
            if what == "choose":
                _choose_library()


def _ask_missing(message: str) -> str:
    """"retry" / "choose" / "quit"."""
    box = QMessageBox()
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Library folder not found")
    box.setText("Library folder not found")
    box.setInformativeText(message)
    retry = box.addButton("Try again", QMessageBox.ButtonRole.AcceptRole)
    choose = box.addButton("Choose another folder…", QMessageBox.ButtonRole.ActionRole)
    box.setEscapeButton(box.addButton("Quit", QMessageBox.ButtonRole.RejectRole))
    box.setDefaultButton(retry)
    run_modal(box)
    return {retry: "retry", choose: "choose"}.get(box.clickedButton(), "quit")


def _choose_library() -> None:
    """Point the settings at the folder the library is in now, or start a new one in an empty folder."""
    from pspurp.core import Library, Settings
    from pspurp.core.library import check_there
    d = QFileDialog.getExistingDirectory(None, "Choose the folder of your PSPURP library")
    if not d:
        return
    try:
        check_there(Path(d))
    except LibraryMissing:
        if any(Path(d).iterdir()):
            show_error(None, f"There is no PSPURP library in\n{d}\n\nPick the folder that has library.json in it.",
                       title="No library there")
            return
        if not confirm(None, "Start a new library?", f"This folder is empty:\n{d}\n\nPSPURP can start a new, empty "
                       "library there. Your other library isn't touched.", "Start a new library"):
            return
        Library(Path(d))
    s = Settings.load()
    s.library_dir = d
    s.save()


def main(argv: list[str] | None = None) -> int:
    _enable_crash_log()
    app = create_app(argv)
    _quit_on_signals(app)   # from the start: also covers the first-run guide and the start-up jobs
    try:
        ctx = _open_context()
        if ctx is None:
            return 1
    except (PSPURPError, OSError) as e:      # a data folder that can't be read or written: a box, not a traceback
        show_error(None, str(e) if isinstance(e, PSPURPError) else
                   f"PSPURP couldn't open its data folder ({e.strerror or e}). Check that the disk is there and "
                   "that you may write to it.", title="PSPURP can't start")
        return 1
    from pspurp.core import cardfs
    cardfs.TITLE_OF = lambda gid: getattr(ctx.library.get(gid), "title", "") or ""   # the PSP's transfer window
    win = MainWindow(ctx)
    win.show()
    if onboarding_needed(ctx.settings):
        dlg = OnboardingDialog(ctx, win)
        run_modal(dlg)
        if _quit_on_signals.requested:   # SIGTERM while the guide was open: straight to the clean end
            win.close()
            return _finish(app, 0)
        dlg.deleteLater()
        win.after_onboarding(dlg.action)
    if ctx.settings.check_updates:
        QTimer.singleShot(1500, win.check_updates)
    QTimer.singleShot(3000, win.refresh_card_copies)
    win.automatch.schedule()                                  # itch.io pages for games added by hand
    win.game_updates.start()                                  # quiet daily check for newer itch.io versions
    QTimer.singleShot(5000, lambda: ctx.refresh_liked_lists(force=True))   # Liked lists (Game lists page)
    QTimer.singleShot(8000, lambda: _backfill_controls(ctx))  # games imported before controls detection
    from .list_sync import attach
    attach(ctx)                                               # shared lists: pending changes go up (retries too)
    return _run(app)


def _backfill_controls(ctx) -> None:
    """Controls detection for library games imported before it existed (once: scanned games are skipped), in the
    background; the next sync then carries their Auto controls and detected keys to the PSP."""
    from pspurp.core import controls_detect
    from pspurp.core.controls import auto_info as C_auto
    from .jobs import run_job
    try:
        if any((C_auto(r).get("version") or 0) < controls_detect.DETECT_VERSION for r in ctx.library.games()):
            run_job(controls_detect.backfill, ctx.library)
    except Exception:  # noqa: BLE001 - a nicety, never in the way of the app
        pass


def _quit_on_signals(app) -> None:
    """SIGTERM / SIGINT / SIGHUP: stop the link relay we started (never anyone else's) and quit cleanly. Python
    signal handlers only run when the interpreter gets control, hence the heartbeat timer."""
    from pspurp.core import link_relay

    def on_signal(sig) -> None:
        _quit_on_signals.requested = True
        for w in QApplication.topLevelWidgets():   # a modal dialog (first-run guide) ends its own loop first
            if w.isVisible() and w.isModal():
                w.close()
        QTimer.singleShot(0, app.quit)

    link_relay.install_signal_handlers(on_signal)
    heartbeat = QTimer(app)
    heartbeat.timeout.connect(lambda: None)
    heartbeat.start(250)


_quit_on_signals.requested = False


def _run(app) -> int:
    if _quit_on_signals.requested:
        return _finish(app, 0)
    return _finish(app, app.exec())


def _finish(app, code: int) -> int:
    """Every running job is cancelled and waited for (3 s at most). If one still runs (a network call that ignores
    cancel), the process ends with os._exit after the relay is stopped, instead of letting Qt destroy a running
    QThread ("QThread: Destroyed while thread is still running" abort + crash log)."""
    import os
    from pspurp.core import link_relay
    from .jobs import Job
    left = Job.shutdown_all(3000)
    link_relay.stop_relay()
    if left:
        f = getattr(_enable_crash_log, "file", None)
        try:
            if f is not None:
                f.flush()
            sys.stdout.flush()
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        os._exit(code)
    return code
