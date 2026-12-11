"""Exceptions. Every error carries a plain-language message for non-technical users."""
from __future__ import annotations


class PSPURPError(Exception):
    """Base error. ``str(err)`` is a plain-language message the UI can show as is."""


class Cancelled(PSPURPError):
    def __init__(self, msg: str = "The job was cancelled.") -> None:
        super().__init__(msg)


class ArchiveError(PSPURPError):
    pass


class NoGameFoundError(PSPURPError):
    pass


class UnsupportedGameError(PSPURPError):
    """A game made with another engine. ``engine`` names it (e.g. "Unreal Engine", "RPG Maker MV")."""

    def __init__(self, msg: str, engine: str = "") -> None:
        super().__init__(msg)
        self.engine = engine


class ToolMissingError(PSPURPError):
    pass


class CardError(PSPURPError):
    pass


class PlaceholderError(PSPURPError):
    """Game files that are only markers of files on the PSP (``shadow.find_placeholders``), not the files."""

    def __init__(self, msg: str, paths=()) -> None:
        super().__init__(msg)
        self.paths = list(paths)


class SyncError(PSPURPError):
    pass
