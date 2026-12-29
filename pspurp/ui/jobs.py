"""Run core jobs on a worker thread; progress and results arrive on the UI thread as signals."""
from __future__ import annotations

import traceback
from typing import Any, Callable

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from pspurp.core import CancelToken, Cancelled, PSPURPError
from pspurp.core.errors import Declined


class Job(QThread):
    """``Job(fn, *args, **kw)``: runs ``fn(*args, progress=..., cancel=..., **kw)`` off the UI thread.

    Signals: ``progress(fraction, message)``, ``finished_ok(result)``, ``failed(message, details)``,
    ``cancelled()``. Call ``cancel()`` from the UI; the core raises ``Cancelled`` at the next step.
    """

    progress = Signal(float, str)
    finished_ok = Signal(object)
    failed = Signal(str, str)
    cancelled = Signal()

    _live: set = set()   # keep running jobs alive until they finish

    def __init__(self, fn: Callable[..., Any], *args: Any, with_progress: bool = True, work: str = "",
                 **kwargs: Any) -> None:
        """``work``: what the job does to the library, as words for "Wait until … has finished" (a library move
        is refused while such a job runs). A job that gets the Library (an argument, or a Library method) is
        library work on its own; pass ``work`` for a nicer name or for closures that use ``ctx.library``."""
        super().__init__()
        self.work = work or ("a task that uses the library" if _uses_library(fn, args, kwargs) else "")
        self._fn, self._args, self._kwargs = fn, args, kwargs
        self._with_progress = with_progress
        self.token = CancelToken()
        self.result: Any = None
        self.error: BaseException | None = None
        Job._live.add(self)
        self.finished.connect(self._cleanup)

    def _cleanup(self) -> None:
        # Dropping the last reference deletes the QThread. Doing that inside this slot (or before the
        # thread has fully exited) can free it while Qt still uses it - a random segfault, since the
        # memory stick poll runs a job every few seconds. Wait for the thread, then release it later.
        self.wait()
        QTimer.singleShot(0, lambda: Job._live.discard(self))

    def cancel(self) -> None:
        self.token.cancel()

    @classmethod
    def library_work(cls) -> list[str]:
        """Names of the running jobs that read or write the library (see ``work``), no repeats."""
        out: list[str] = []
        for j in list(cls._live):
            try:
                if j.work and j.isRunning() and j.work not in out:
                    out.append(j.work)
            except RuntimeError:   # its C++ object is gone already
                pass
        return out

    @classmethod
    def shutdown_all(cls, timeout_ms: int = 3000) -> list:
        """App quit: cancel every running job and wait for them, at most ``timeout_ms`` in all. Returns the jobs
        still running after that (a network call that doesn't look at the cancel token). Those are detached from
        their parent widgets so closing the windows can't destroy them; the caller then ends the process with
        ``os._exit`` (Qt aborts with "QThread: Destroyed while thread is still running" if one is deleted)."""
        import time
        jobs = [j for j in list(cls._live) if _running(j)]
        for j in jobs:
            j.cancel()
        end = time.monotonic() + timeout_ms / 1000
        left = []
        for j in jobs:
            ms = max(0, int((end - time.monotonic()) * 1000))
            if not j.wait(ms):
                left.append(j)
        for j in left:
            try:
                j.setParent(None)
            except RuntimeError:   # its C++ object is gone already
                pass
        return left

    def run(self) -> None:  # worker thread
        try:
            kw = dict(self._kwargs)
            if self._with_progress:
                kw.setdefault("progress", self._emit_progress)
                kw.setdefault("cancel", self.token)
            self.result = self._fn(*self._args, **kw)
        except Cancelled as e:
            self.error = e if isinstance(e, Declined) else None
            self.cancelled.emit()
            return
        except PSPURPError as e:
            self.error = e
            self.failed.emit(str(e), "")
            return
        except Exception as e:  # noqa: BLE001 - shown to the user with details
            self.error = e
            self.failed.emit("Something unexpected went wrong.", traceback.format_exc())
            return
        self.finished_ok.emit(self.result)

    def _emit_progress(self, fraction: float, message: str) -> None:
        self.progress.emit(float(fraction), str(message))


def _running(job: Job) -> bool:
    """``job.isRunning()``, False once its C++ object is gone: a finished job whose parent widget was deleted stays
    in ``Job._live`` until its cleanup timer fires, and calling it would raise and stop a quit half-way."""
    try:
        return job.isRunning()
    except RuntimeError:
        Job._live.discard(job)
        return False


def alive(obj: Any) -> bool:
    """``obj``'s C++ side still exists. A closed dialog or page is deleted, but a lambda (or any reference) keeps
    its Python wrapper, and every Qt call through that wrapper raises "Internal C++ object already deleted"."""
    if obj is None:
        return False
    import shiboken6
    try:
        return shiboken6.isValid(obj)
    except (RuntimeError, TypeError):
        return False


def guarded(owner: QObject, fn: Callable[..., Any], gone: Callable[..., Any] | None = None) -> Callable[..., Any]:
    """A slot for a signal that can outlive ``owner`` (a job's: jobs aren't parented, so a closed dialog or page
    doesn't destroy a running thread). Calls ``fn(*args)`` while ``owner`` exists; once it was deleted, calls
    ``gone(*args)`` instead (None: nothing). ``gone`` puts right the app state the slot owns - a game's busy flag,
    the library move, ``library_changed`` - and must not touch ``owner``'s widgets.

    A bound method of a widget is disconnected with it, so its app-state part would be lost; a bare lambda keeps
    running into the deleted widget. This one does the right half in both cases. Both get the signal's arguments."""
    def slot(*args: Any) -> Any:
        if alive(owner):
            return fn(*args)
        if gone is not None:
            return gone(*args)
        return None
    return slot


def run_job(fn: Callable[..., Any], *args: Any, on_done: Callable[[Any], None] | None = None,
            on_fail: Callable[[str, str], None] | None = None, on_progress: Callable[[float, str], None] | None = None,
            on_cancel: Callable[[], None] | None = None, parent: QObject | None = None, **kwargs: Any) -> Job:
    """Fire-and-forget helper."""
    job = Job(fn, *args, **kwargs)
    if parent is not None:
        job.setParent(parent)
    if on_done:
        job.finished_ok.connect(on_done)
    if on_fail:
        job.failed.connect(on_fail)
    if on_progress:
        job.progress.connect(on_progress)
    if on_cancel:
        job.cancelled.connect(on_cancel)
    job.start()
    return job


def _uses_library(fn, args, kwargs) -> bool:
    from pspurp.core.library import Library
    return isinstance(getattr(fn, "__self__", None), Library) or \
        any(isinstance(a, Library) for a in (*args, *kwargs.values()))
