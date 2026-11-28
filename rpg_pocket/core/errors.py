"""Exceptions. Every error carries a plain-language message for non-technical users."""
from __future__ import annotations


class RPGPocketError(Exception):
    """Base error. ``str(err)`` is a plain-language message the UI can show as is."""


class Cancelled(RPGPocketError):
    def __init__(self, msg: str = "The job was cancelled.") -> None:
        super().__init__(msg)


class ArchiveError(RPGPocketError):
    pass


class NoGameFoundError(RPGPocketError):
    pass


class UnsupportedGameError(RPGPocketError):
    pass


class ToolMissingError(RPGPocketError):
    pass


class CardError(RPGPocketError):
    pass


class SyncError(RPGPocketError):
    pass
