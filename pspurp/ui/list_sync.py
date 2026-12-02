"""Sends changes of shared game lists to the community server by themselves (core: pspurp/core/list_sharing.py).

One :class:`ListSync` per app (``ctx.list_sync``, made by :func:`attach`). It looks at the shared lists whenever
the lists change and every few seconds (notes are saved without a signal), sends what :meth:`ListSharing.due`
names on a worker thread and emits ``changed`` so the Game lists page can show the state.
"""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal

from pspurp.core import community
from pspurp.core.community import CommunityError
from pspurp.core.list_sharing import ListSharing, fingerprint
from pspurp.core.lists import GameList, ListError

TICK_MS = 5000
ADOPT_DELAY_MS = 6000


class ListSync(QObject):
    changed = Signal(str)   # list id whose share state changed

    def __init__(self, ctx, sharing: Optional[ListSharing] = None, start: bool = True) -> None:
        super().__init__(ctx)
        self.ctx = ctx
        self.sharing = sharing or ListSharing()
        self._jobs: list = []
        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(self.tick)
        ctx.lists_changed.connect(self.tick)
        if start:
            self.timer.start()
            QTimer.singleShot(ADOPT_DELAY_MS, self.adopt)

    def _client(self) -> community.CommunityClient:
        if getattr(self.ctx, "community", None) is None:
            self.ctx.community = community.CommunityClient(community.load_token())
        return self.ctx.community

    def _run(self, fn, done, fail) -> None:
        from .jobs import run_job
        job = None

        def finish(cb, *a) -> None:
            if job in self._jobs:
                self._jobs.remove(job)
            cb(*a)
        job = run_job(fn, with_progress=False, on_done=lambda r: finish(done, r),
                      on_fail=lambda msg, _d: finish(fail, getattr(job, "error", None) or CommunityError(msg)))
        self._jobs.append(job)

    # --- lists shared before automatic updates ---------------------------------------
    def adopt(self) -> None:
        """Link lists this account shared earlier (server /my/lists) so their edits go up too."""
        client = self._client()
        if not getattr(client, "token", None):
            return

        def done(mine: dict) -> None:
            for lid, item in mine.items():
                if lid in self.ctx.lists and item.get("id"):
                    self.sharing.adopt(lid, str(item["id"]), self.ctx.lists.get(lid))
            self.tick()
        self._run(client.my_lists, done, lambda _e: None)

    # --- the loop -----------------------------------------------------------------
    def tick(self) -> None:
        sh = self.sharing
        for lid in list(sh.shares):
            if lid in self.ctx.lists and sh.is_shared(lid):
                before = sh.status(lid)
                sh.note(self.ctx.lists.get(lid))
                if sh.status(lid) != before:
                    self.changed.emit(lid)
        for lid in sh.due():
            self._send(lid)

    def _send(self, lid: str) -> None:
        sh, client = self.sharing, self._client()
        s = sh.shares.get(lid)
        if s is None:
            return
        if s.unpublish:
            sid = s.server_id
            sh.begin(lid)
            self._run(lambda: client.unpublish(sid), lambda _r: self._unpublished(lid), lambda e: self._failed(lid, e))
            return
        try:
            self.ctx.link_lists()          # games linked to itch.io since they went in count as shareable
            gl = self.ctx.lists.get(lid)
        except ListError:
            sh.mark_unshared(lid)
            return
        snap = GameList.from_dict(gl.to_dict())   # the worker gets its own copy
        fp = fingerprint(snap)
        sh.note(gl)
        sh.begin(lid)
        self.changed.emit(lid)
        self._run(lambda: client.publish(snap), lambda sid: self._published(lid, sid, fp),
                  lambda e: self._failed(lid, e))

    def _published(self, lid: str, sid: str, fp: str) -> None:
        self.sharing.published(lid, sid, fp)
        self.changed.emit(lid)

    def _unpublished(self, lid: str) -> None:
        self.sharing.unpublished(lid)
        self.changed.emit(lid)

    def _failed(self, lid: str, err) -> None:
        self.sharing.failed(lid, err)
        self.changed.emit(lid)

    # --- from the UI --------------------------------------------------------------
    def retry(self, lid: str) -> None:
        self.sharing.retry(lid)
        self.changed.emit(lid)
        self.tick()

    def set_auto(self, lid: str, on: bool) -> None:
        self.sharing.set_auto(lid, on)
        self.changed.emit(lid)
        self.tick()

    def shared_by_hand(self, lid: str, server_id: str, gl, auto: Optional[bool] = None) -> None:
        self.sharing.mark_shared(lid, server_id, gl, auto)
        self.changed.emit(lid)

    def unshared_by_hand(self, lid: str) -> None:
        self.sharing.mark_unshared(lid)
        self.changed.emit(lid)

    def deleted(self, lid: str, remove_from_community: bool) -> None:
        if self.sharing.local_deleted(lid, remove_from_community):
            self.tick()


def attach(ctx) -> ListSync:
    """The app's ListSync (made once)."""
    ls = getattr(ctx, "list_sync", None)
    if ls is None:
        ls = ListSync(ctx)
        ctx.list_sync = ls
    return ls
