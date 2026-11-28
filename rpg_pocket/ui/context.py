"""Shared app state for all pages: settings, library, the chosen memory stick, busy games."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Signal

from rpg_pocket.core import Card, ItchClient, Library, Settings
from rpg_pocket.core import itch


class AppContext(QObject):
    library_changed = Signal()            # games added/removed/edited: views refresh
    busy_changed = Signal(str, bool)      # game id, busy ("Converting…" chip while a job touches it)
    card_changed = Signal(object)         # Card | None
    card_contents_changed = Signal()      # after a sync / restore: recompute per-game states
    settings_changed = Signal()
    engine_changed = Signal()             # engine EBOOT updated
    itch_changed = Signal()               # signed in / out of itch.io

    def __init__(self, settings: Optional[Settings] = None, library: Optional[Library] = None) -> None:
        super().__init__()
        self.settings = settings or Settings.load()
        self.library = library or Library(self.settings.library_path)
        self.card: Optional[Card] = None
        self.card_layout = None          # Layout used on the connected stick (None until it has been read)
        self.card_layout_source = None   # LayoutSource: chosen / detected / default
        self.busy: set[str] = set()
        self.itch_http = itch.Http()                     # tests swap in a fake
        self.itch_token: Optional[str] = itch.load_token()
        self.itch_user: Optional[itch.ItchUser] = None   # filled in once the Discover page checks the token
        self.itch_login_job = None                       # the running sign-in Job, if any

    # --- settings ---------------------------------------------------------
    def save_settings(self) -> None:
        self.settings.save()
        self.settings_changed.emit()

    @property
    def layout(self):
        """Layout for the connected memory stick (found on it / chosen for it), else the Settings default."""
        if self.card is not None and self.card_layout is not None:
            return self.card_layout
        return self.settings.layout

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

    def replace_library(self, lib: Library) -> None:
        self.library = lib
        self.settings.library_dir = str(lib.root)
        self.save_settings()
        self.library_changed.emit()
