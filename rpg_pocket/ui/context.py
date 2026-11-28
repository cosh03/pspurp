"""Shared app state for all pages: settings, library, the chosen memory stick, busy games."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Signal

from rpg_pocket.core import Card, Library, Settings


class AppContext(QObject):
    library_changed = Signal()            # games added/removed/edited: views refresh
    busy_changed = Signal(str, bool)      # game id, busy ("Converting…" chip while a job touches it)
    card_changed = Signal(object)         # Card | None
    card_contents_changed = Signal()      # after a sync / restore: recompute per-game states
    settings_changed = Signal()
    engine_changed = Signal()             # engine EBOOT updated

    def __init__(self, settings: Optional[Settings] = None, library: Optional[Library] = None) -> None:
        super().__init__()
        self.settings = settings or Settings.load()
        self.library = library or Library(self.settings.library_path)
        self.card: Optional[Card] = None
        self.busy: set[str] = set()

    # --- settings ---------------------------------------------------------
    def save_settings(self) -> None:
        self.settings.save()
        self.settings_changed.emit()

    @property
    def layout(self):
        return self.settings.layout

    # --- card -------------------------------------------------------------
    def set_card(self, card: Optional[Card]) -> None:
        same = (card is None and self.card is None) or (
            card is not None and self.card is not None and Path(card.root) == Path(self.card.root))
        self.card = card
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
