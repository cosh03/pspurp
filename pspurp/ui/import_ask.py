"""The question before a game is converted that will lack something or hardly fit the PSP's memory (importer.import_game's
``ask``). The import runs in a Job's thread and waits here; the question itself is shown by the window's thread."""
from __future__ import annotations

import threading
from typing import Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from pspurp.core.jobs import CancelToken, check

from .widgets import confirm


class _Question:
    def __init__(self, title: str, told: list[str], cancel: Optional[CancelToken]):
        self.title, self.told, self.cancel = title, told, cancel
        self.answer = False
        self.answered = threading.Event()


class ImportAsker(QObject):
    """Made in the window's thread; ``ask`` may be called from any."""

    _asked = Signal(object)

    def __init__(self, parent: QObject, window=None) -> None:
        super().__init__(parent)
        self._window = window or (lambda: parent)
        self._asked.connect(self._show)

    def ask(self, title: str, told: list[str], cancel: Optional[CancelToken] = None) -> bool:
        q = _Question(title, told, cancel)
        self._asked.emit(q)
        while not q.answered.wait(0.1):
            check(cancel)       # the window was closed, the app quits
        return q.answer

    def _show(self, q: _Question) -> None:
        try:
            if q.cancel is None or not q.cancel.cancelled:
                q.answer = confirm(self._window(), f"Add “{q.title}” anyway?", question_text(q.told), yes="Add it anyway",
                                   no="Don't add it")
        finally:
            q.answered.set()


def top_window():
    """The window a question belongs to that no window asked for (a download in the background)."""
    shown = [w for w in QApplication.topLevelWidgets() if w.isVisible() and w.isWindow()]
    return QApplication.activeModalWidget() or QApplication.activeWindow() or \
        max(shown, key=lambda w: w.width() * w.height(), default=None)


def question_text(told: list[str]) -> str:
    return ("PSPURP looked into the game before preparing it for the PSP:\n\n" + "\n".join(f"• {t}" for t in told) +
            "\n\nYou can add it and try; nothing on your PSP changes until the next sync.")


def ram_mb(ctx) -> Optional[int]:
    """Memory of the PSP whose memory stick is connected or was last (its report or the picked model); None = not known."""
    model = getattr(getattr(ctx, "psp_info", None), "model", None)
    return getattr(model, "ram_mb", None)
