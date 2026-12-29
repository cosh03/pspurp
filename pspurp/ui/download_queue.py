"""Background itch.io downloads, one at a time, in order. Owned by the AppContext so every page can watch it.

``enqueue(game, upload, system)`` adds a game (the upload is chosen before: the small "Which file?" picker only
appears when there's a real choice). The download itself is the unchanged ``itch.download_and_import`` job.
Waiting games are kept in ``itch-queue.json`` in the app's data folder, so they carry on after a restart
(a download cut off by quitting starts again from the beginning).
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, QTimer, Signal

from pspurp.core import itch, paths

from .import_ask import ImportAsker, ram_mb, top_window
from .jobs import Job

QUEUED, DOWNLOADING, CONVERTING, DONE, FAILED = "queued", "downloading", "converting", "done", "failed"
ACTIVE = (QUEUED, DOWNLOADING, CONVERTING)
CONVERT_FROM = 0.45   # download_and_import: 0..0.45 is the download, the rest unpacks and converts


@dataclass
class DownloadItem:
    game: itch.ItchGame
    upload: itch.Upload
    system: str = ""
    state: str = QUEUED
    fraction: float = 0.0
    message: str = ""
    error: str = ""
    reason: str = ""          # short "why it failed" for the card chip (the full text is ``error``)
    record: object = None     # the GameRecord once added

    @property
    def url(self) -> str:
        return (self.game.url or "").rstrip("/").lower()

    @property
    def active(self) -> bool:
        return self.state in ACTIVE

    @property
    def running(self) -> bool:
        return self.state in (DOWNLOADING, CONVERTING)

    def badge(self) -> str:
        """Short text for a game card."""
        if self.state == QUEUED:
            return "Queued"
        if self.state == DOWNLOADING:
            return f"Downloading {int(self.fraction / CONVERT_FROM * 100)}%" if self.fraction > 0 else "Downloading"
        if self.state == CONVERTING:
            return "Converting"
        if self.state == FAILED:
            return f"Failed: {self.reason}" if self.reason else "Failed – retry"
        return "Added ✓" if self.state == DONE else ""


def failure_reason(error: Optional[BaseException], message: str = "") -> str:
    """A few words saying why a download failed, for the card chip (the banner shows the whole message)."""
    from pspurp.core.errors import UnsupportedGameError
    if isinstance(error, UnsupportedGameError) and error.engine:
        return itch.verdict_chip(error.engine)
    if isinstance(error, itch.ItchAuthError) or "sign in again" in message:
        return "sign in to itch.io again"
    text = (message or str(error or "")).strip()
    if not text or text == "Something unexpected went wrong.":
        return ""        # the chip reads "Failed – retry"; a Python class name means nothing to the user (it's logged)
    first = text.split("\n", 1)[0]
    for end in (". ", "! ", "? "):
        if end in first:
            first = first.split(end, 1)[0]
    first = first.rstrip(".!?")
    return (first[:57] + "…") if len(first) > 60 else first


def queue_file() -> Path:
    return paths.app_data_dir() / "itch-queue.json"


def _from_dict(cls, d: dict):
    names = {f.name for f in dataclasses.fields(cls)}
    return cls(**{k: v for k, v in d.items() if k in names})


class DownloadQueue(QObject):
    changed = Signal()          # an item was added / removed / changed state: lists, badges, the sidebar
    progress = Signal(object)   # DownloadItem: its fraction / message moved on
    finished = Signal(object)   # DownloadItem: added to the library (state DONE)

    def __init__(self, ctx, path: Optional[Path] = None, runner: Optional[Callable] = None) -> None:
        super().__init__(ctx)
        self.ctx = ctx
        self.path = path or queue_file()
        self.runner = runner or itch.download_and_import   # tests swap in a fake
        self.asker = ImportAsker(self, window=top_window)
        self.items: list[DownloadItem] = []
        self.job: Optional[Job] = None
        self._load()
        ctx.itch_changed.connect(self._kick)
        if self.items:
            QTimer.singleShot(0, self._kick)

    # --- what's there -------------------------------------------------------------
    def item_for(self, url: str) -> Optional[DownloadItem]:
        key = (url or "").rstrip("/").lower()
        return next((it for it in reversed(self.items) if it.url == key), None)

    def pending(self) -> list[DownloadItem]:
        return [it for it in self.items if it.active]

    @property
    def running(self) -> Optional[DownloadItem]:
        return next((it for it in self.items if it.running), None)

    # --- actions --------------------------------------------------------------------
    def enqueue(self, game: itch.ItchGame, upload: itch.Upload, system: str = "") -> DownloadItem:
        have = self.item_for(game.url)
        if have is not None and have.active:
            return have
        if have is not None:
            self.items.remove(have)
        it = DownloadItem(game, upload, system)
        self.items.append(it)
        self._changed()
        self._kick()
        return it

    def cancel(self, it: DownloadItem) -> None:
        """A waiting game leaves the queue; the running download stops (and leaves it too)."""
        if it.running and self.job is not None:
            self.job.cancel()
            it.message = "Stopping…"
            self.progress.emit(it)
            return
        if it in self.items:
            self.items.remove(it)
            self._changed()

    def retry(self, it: DownloadItem) -> None:
        if it.state != FAILED:
            return
        self.items.remove(it)
        it.state, it.error, it.reason, it.fraction, it.message = QUEUED, "", "", 0.0, ""
        self.items.append(it)   # back of the line
        self._changed()
        self._kick()

    def dismiss(self, it: DownloadItem) -> None:
        if not it.active and it in self.items:
            self.items.remove(it)
            self._changed()

    def stop_for_quit(self) -> None:
        """Quitting: the running download stops; it is saved as waiting, so it starts again next time."""
        self._save()
        if self.job is not None:
            job, self.job = self.job, None
            for sig in (job.finished_ok, job.failed, job.cancelled, job.progress):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            job.cancel()

    # --- the worker -------------------------------------------------------------------
    def _kick(self) -> None:
        if self.job is not None or getattr(self.ctx, "library_moving", False):   # end_library_move kicks again
            return
        it = next((x for x in self.items if x.state == QUEUED), None)
        if it is None:
            return
        client = self.ctx.itch_client()
        if client is None:
            return   # waits until signed in (itch_changed kicks again)
        it.state, it.fraction, it.message = DOWNLOADING, 0.0, "Starting…"
        job = Job(self.runner, client, it.game, it.upload, self.ctx.library,
                  rtp_dir=self.ctx.settings.rtp_path, auto_rtp=self.ctx.settings.auto_rtp, work="an itch.io download",
                  ask=self.asker.ask, ram_mb=ram_mb(self.ctx))
        job.item = it
        job.progress.connect(self._progress)
        job.finished_ok.connect(self._done)
        job.failed.connect(self._failed)
        job.cancelled.connect(self._cancelled)
        self.job = job
        self._changed()
        job.start()

    def _item(self) -> Optional[DownloadItem]:
        job = self.sender()
        if job is None or job is not self.job:
            return None
        return job.item

    def _progress(self, fraction: float, message: str) -> None:
        it = self._item()
        if it is None:
            return
        state = CONVERTING if fraction >= CONVERT_FROM else DOWNLOADING
        it.fraction = max(it.fraction, fraction) if fraction >= 0 else it.fraction
        it.message = message or it.message
        if state != it.state:
            it.state = state
            self._changed()
        self.progress.emit(it)

    def _done(self, rec) -> None:
        it = self._item()
        if it is None:
            return
        self.job = None
        it.state, it.fraction, it.record, it.message = DONE, 1.0, rec, "Added ✓"
        self.ctx.library_changed.emit()
        self._changed()
        self.finished.emit(it)
        self._kick()

    def _failed(self, message: str, details: str) -> None:
        it = self._item()
        if it is None:
            return
        err = getattr(self.job, "error", None)
        self.job = None
        if details:
            logging.getLogger(__name__).warning("itch download failed: %s\n%s", message, details)
        it.state, it.error = FAILED, message or "The download didn't work."
        it.reason = failure_reason(err, it.error)
        if "sign in again" in message:
            self.ctx.itch_signed_out()
        self._changed()
        self._kick()

    def _cancelled(self) -> None:
        it = self._item()
        if it is None:
            return
        self.job = None
        if it in self.items:
            self.items.remove(it)
        self._changed()
        self._kick()

    # --- persistence ----------------------------------------------------------------------
    def _changed(self) -> None:
        self._save()
        self.changed.emit()

    def _save(self) -> None:
        waiting = [{"game": dataclasses.asdict(it.game), "upload": dataclasses.asdict(it.upload), "system": it.system}
                   for it in self.items if it.active]
        try:
            if not waiting:
                if self.path.exists():
                    self.path.unlink()
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(waiting), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for d in data if isinstance(data, list) else []:
            try:
                game = _from_dict(itch.ItchGame, d["game"])
                upload = _from_dict(itch.Upload, d["upload"])
            except (KeyError, TypeError):
                continue
            self.items.append(DownloadItem(game, upload, str(d.get("system") or "")))
