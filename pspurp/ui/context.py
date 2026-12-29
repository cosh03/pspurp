"""Shared app state for all pages: settings, library, the chosen memory stick, busy games."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Signal

from pspurp.core import Card, ItchClient, Library, Settings
from pspurp.core import itch, swap_journal
from pspurp.core.library import missing_library, open_library


class AppContext(QObject):
    library_changed = Signal()            # games added/removed/edited: views refresh
    busy_changed = Signal(str, bool)      # game id, busy ("Converting…" chip while a job touches it)
    card_changed = Signal(object)         # Card | None
    card_contents_changed = Signal()      # after a sync / restore: recompute per-game states
    settings_changed = Signal()
    engine_changed = Signal()             # engine EBOOT updated
    itch_changed = Signal()               # signed in / out of itch.io
    rtp_changed = Signal()                # RTP packs installed / removed, or the download job started/ended
    rtp_progress = Signal(float, str)     # progress of the shared RTP download job
    lists_changed = Signal()              # a like, or a game list made / renamed / reordered / filled
    community_changed = Signal()          # joined / left the community, or a join started / ended (membership.py)

    def __init__(self, settings: Optional[Settings] = None, library: Optional[Library] = None) -> None:
        super().__init__()
        answers = settings is not None or swap_journal.recover_first()
        self.settings = settings or Settings.load()
        if not answers:
            raise missing_library(self.settings.library_path, "Its disk doesn't answer. ")
        self.apply_experimental()
        # (settings handed in, by tests and tools, may name a folder to make)
        self.library = library or (open_library(self.settings) if settings is None else
                                   Library(self.settings.library_path))
        self.card: Optional[Card] = None
        self.card_layout = None          # Layout used on the connected stick (None until it has been read)
        self.card_layout_source = None   # LayoutSource: chosen / detected / default
        self.busy: set[str] = set()
        self.game_updates = None          # ui/game_updates_ui.GameUpdates (set by the main window)
        self.sync_active = False          # a sync writes to the card: card reads leave the run logs alone
        self.itch_http = itch.Http()                     # tests swap in a fake
        self.index_http = itch.Http(timeout=60.0)        # PSPURP's game index (its own server, bigger files)
        self.itch_token: Optional[str] = itch.load_token()
        self.itch_user: Optional[itch.ItchUser] = None   # filled in once the Discover page checks the token
        self.itch_login_job = None                       # the running sign-in Job, if any
        self.rtp_job = None                              # the running RTP download Job, if any
        self.rtp_error: str = ""                         # plain message of the last failed RTP download
        from .download_queue import DownloadQueue
        self.downloads = DownloadQueue(self)             # itch.io downloads in the background, one at a time
        from .rebuild_queue import RebuildQueue
        self.rebuilds = RebuildQueue(self)               # "Rebuild for the PSP", one at a time, with progress
        from .originals_ui import OriginalsMover
        self.originals = OriginalsMover(self)            # original downloads kept in another folder
        from pspurp.core.lists import GameLists
        self.lists = GameLists()                         # Liked + the player's game lists (lists.json, app data)
        from pspurp.core import community
        self.community = community.CommunityClient(community.load_token())   # pspurp.quire-studio.com
        self.community_me = None                         # community.Me once a page asked the server
        from pspurp.core.liked_lists import LikedLists
        self.liked_lists = LikedLists()                  # shared lists the player liked (local copy, works offline)
        self._liked_job = None
        self._liked_at = 0.0                             # monotonic time of the last server read
        self.library_changed.connect(self.link_lists)
        self.link_lists()

    # --- game lists -----------------------------------------------------------
    def link_lists(self) -> None:
        """List games that were downloaded / removed / linked to itch.io since: their library link follows."""
        try:
            recs = self.library.games()
        except RuntimeError:
            return
        try:
            if self.lists.link_records(recs):
                self.lists_changed.emit()
        except OSError:
            pass

    def refresh_liked_lists(self, force: bool = False) -> None:
        """Read the liked shared lists from the community server (in the background, at most every 5 minutes
        unless ``force``); signed out / offline: the local copy stays as it is."""
        import time
        if self._liked_job is not None or not getattr(self.community, "token", None):
            return
        if not force and self._liked_at and time.monotonic() - self._liked_at < 300:
            return
        from pspurp.core import liked_lists
        from .jobs import Job
        client = self.community
        job = Job(lambda: liked_lists.fetch(client), with_progress=False)

        def done(items) -> None:
            self._liked_job = None
            self._liked_at = time.monotonic()
            if self.liked_lists.replace(items):
                self.lists_changed.emit()

        def failed(*_a) -> None:
            self._liked_job = None
        job.finished_ok.connect(done)
        job.failed.connect(failed)
        self._liked_job = job
        job.start()

    def toggle_like(self, ref) -> bool:
        on = self.lists.toggle_like(ref)
        self.lists_changed.emit()
        return on

    def add_to_list(self, list_id: str, refs, index=None) -> int:
        """Add games to a list (in order, at ``index``); returns how many were new."""
        n = 0
        for i, r in enumerate(refs):
            if self.lists.add_game(list_id, r, None if index is None else index + n):
                n += 1
        self.lists_changed.emit()
        return n

    # --- RTP packs ----------------------------------------------------------
    def download_rtp(self, keys: Optional[list[str]] = None, force: bool = False) -> None:
        """Download the official RTP packs in the background (shared by onboarding and Settings).
        Failures never block anything: ``rtp_error`` holds a plain message, Settings shows it."""
        from pspurp.core import rtp_install
        from .jobs import Job
        if self.rtp_job is not None:
            return
        keys = list(keys or rtp_install.PACKS)
        if not force:
            keys = [k for k in keys if not rtp_install.is_installed(k)]
        if not keys:
            self.rtp_changed.emit()
            return

        def run(progress=None, cancel=None):
            out = []
            n = len(keys)
            for i, k in enumerate(keys):
                def sub(f, m, i=i):
                    if progress:
                        progress((i + max(f, 0)) / n if f >= 0 else -1, m)
                out.append(rtp_install.install_pack(k, sub, cancel, force=force))
            return out

        self.rtp_error = ""
        job = Job(run, work="the RTP download")
        job.progress.connect(self.rtp_progress)
        job.finished_ok.connect(lambda _r: self._rtp_job_ended(""))
        job.failed.connect(lambda m, _d: self._rtp_job_ended(m))
        job.cancelled.connect(lambda: self._rtp_job_ended(""))
        self.rtp_job = job
        self.rtp_changed.emit()
        job.start()

    def cancel_rtp_download(self) -> None:
        if self.rtp_job is not None:
            self.rtp_job.cancel()

    def _rtp_job_ended(self, error: str) -> None:
        self.rtp_job = None
        self.rtp_error = error
        self.rtp_changed.emit()

    # --- settings ---------------------------------------------------------
    def apply_experimental(self) -> None:
        """Settings › Ren'Py visual novels (on by default): Ren'Py import + its Discover list follow the setting."""
        from pspurp.core.systems import renpy
        on = bool(self.settings.renpy_games)
        renpy.set_enabled(on or None)       # off: None, so PSPURP_EXPERIMENTAL=1 still switches it on
        on = renpy.enabled()
        itch.set_experimental(on)

    def save_settings(self) -> None:
        self.settings.save()
        self.settings_changed.emit()

    @property
    def layout(self):
        """Layout for the connected memory stick (found on it / chosen for it), else the Settings default."""
        if self.card is not None and self.card_layout is not None:
            return self.card_layout
        return self.settings.layout

    @property
    def pending(self):
        """The live pending-changes model (ui/pending_model.py), made on first use; its worker runs from then on."""
        if getattr(self, "_pending", None) is None:
            from .pending_model import PendingChangesModel
            self._pending = PendingChangesModel(self)
        return self._pending

    # --- card -------------------------------------------------------------
    def set_card(self, card: Optional[Card]) -> None:
        same = (card is None and self.card is None) or (
            card is not None and self.card is not None and Path(card.root) == Path(self.card.root))
        self.card = card
        if not same:
            self.card_layout = None
            self.card_layout_source = None
        if card is not None:
            self.settings.last_card = str(card.root)
            self.settings.save()
        if not same:
            self.card_changed.emit(card)

    def refresh_card(self) -> None:
        if self.card is not None:
            try:
                self.card = self.card.refresh()
            except Exception:  # noqa: BLE001 - card unplugged
                self.card = None
                self.card_changed.emit(None)
                return
        self.card_contents_changed.emit()

    # --- itch.io ------------------------------------------------------------
    @property
    def itch_signed_in(self) -> bool:
        return bool(self.itch_token)

    def itch_client(self) -> Optional[ItchClient]:
        return ItchClient(self.itch_token, self.itch_http) if self.itch_token else None

    def itch_signed_in_as(self, token: str, user: Optional[itch.ItchUser]) -> None:
        self.itch_token = token
        self.itch_user = user
        self.itch_changed.emit()

    def itch_signed_out(self) -> None:
        itch.delete_token()
        self.itch_token = None
        self.itch_user = None
        self.itch_changed.emit()

    # --- library ----------------------------------------------------------
    def set_busy(self, game_id: str, busy: bool) -> None:
        if busy:
            self.busy.add(game_id)
        else:
            self.busy.discard(game_id)
        self.busy_changed.emit(game_id, busy)

    # --- app-wide "busy" check (a library move must not race other library work) -----------
    library_moving = False

    def library_busy(self) -> list[str]:
        """What is using the library right now, in words ("an itch.io download", …); empty = nothing.
        A library move is refused while this isn't empty: anything written meanwhile would stay behind."""
        from .jobs import Job
        out = ["moving the library"] if self.library_moving else []
        out += [w for w in Job.library_work() if w not in out]
        p = getattr(self, "_pending", None)
        if p is not None and p.core.busy:
            out.append("a sync with the PSP")
        elif p is not None and p.core.working:
            out.append("preparing the next sync")
        if self.busy and not out:
            out.append("work on a game")
        return out

    def begin_library_move(self) -> list[str]:
        """Start a library move: returns [] and holds back new library work (download/rebuild queues, the
        pending worker), or returns what is still running (then nothing changed). Call end_library_move after."""
        busy = self.library_busy()
        if busy:
            return busy
        p = getattr(self, "_pending", None)
        if p is not None:
            p.core.hold(True)
            if p.core.working or p.core.busy:   # it started just now
                p.core.hold(False)
                return ["preparing the next sync"]
        self.library_moving = True
        return []

    def end_library_move(self) -> None:
        if not self.library_moving:
            return
        self.library_moving = False
        p = getattr(self, "_pending", None)
        if p is not None:
            p.core.hold(False)
        self.downloads._kick()
        self.rebuilds._kick()

    def replace_library(self, lib: Library) -> None:
        self.library = lib
        if getattr(self, "_pending", None) is not None:
            self._pending.core.set_library(lib)   # the sync worker kept the old (moved away) library
        self.settings.library_dir = str(lib.root)
        self.save_settings()
        self.library_changed.emit()
