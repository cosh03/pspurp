"""The PSP's battery around a sync (no Qt): a warning before it, a graceful stop when it runs out during it.

A sync over the link keeps the PSP awake and (over WiFi) drains it fast: the Slim went from 15 % to 0 % in about
6 minutes of a 120 MB WiFi sync (2026-12-12) and switched off mid-sync. The level comes from the launcher's hello
(``battery=`` / ``charging=`` / ``ac=``, rewritten every 10 s); unknown (USB drive, card reader, old launcher) =
no warning and no stop. A low battery never blocks a sync: it's a warning, and the sync stops by itself (between
files, like Stop) once the battery reaches STOP_PCT on battery power.
"""
from __future__ import annotations

import threading
from typing import Callable, Optional

WARN_PCT = 20       # at or below (and not charging): warn before the sync
STOP_PCT = 5        # at or below (and not charging): stop the running sync


def _on_battery(battery: Optional[int], charging: bool = False, ac: bool = False) -> Optional[int]:
    """The level when the PSP runs on its battery; None when unknown or on the charger."""
    if battery is None or battery < 0 or charging or ac:
        return None
    return int(battery)


def low_warning(battery: Optional[int], charging: bool = False, ac: bool = False) -> str:
    """The warning to show before a sync ("" = none)."""
    b = _on_battery(battery, charging, ac)
    if b is None or b > WARN_PCT:
        return ""
    if b <= STOP_PCT:
        return (f"The PSP's battery is at {b}% and it isn't charging: the sync will stop right away. "
                "Plug in the charger first.")
    return (f"The PSP's battery is at {b}% and it isn't charging. A sync drains it fast (WiFi most of all): "
            f"plug in the charger, or the sync stops by itself at {STOP_PCT}%.")


def too_low(battery: Optional[int], charging: bool = False, ac: bool = False) -> bool:
    """True when a running sync should stop now."""
    b = _on_battery(battery, charging, ac)
    return b is not None and b <= STOP_PCT


def stop_message(battery: Optional[int]) -> str:
    return (f"The PSP's battery is down to {battery}% and it isn't charging, so the sync stopped before the PSP "
            "switches off. Plug in the charger and sync again: the rest goes then.")


def hello_warning(hello) -> str:
    if hello is None:
        return ""
    return low_warning(getattr(hello, "battery", None), bool(getattr(hello, "charging", False)),
                       bool(getattr(hello, "ac", False)))


def hello_too_low(hello) -> bool:
    if hello is None:
        return False
    return too_low(getattr(hello, "battery", None), bool(getattr(hello, "charging", False)),
                   bool(getattr(hello, "ac", False)))


class BatteryWatch:
    """Polls ``read_hello`` every ``every`` s while a sync runs (a thread); at STOP_PCT on battery it sets
    ``reason`` and cancels ``cancel`` (CancelToken), so the sync stops between files. Use as a context manager.
    A hello that can't be read (None / exception) is skipped: the link's own errors end the sync then."""

    def __init__(self, read_hello: Callable[[], object], cancel, every: float = 5.0) -> None:
        self.read_hello, self.cancel, self.every = read_hello, cancel, every
        self.reason = ""
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def check(self) -> bool:
        """One look; True when it stopped the sync."""
        if self.reason:
            return True
        try:
            h = self.read_hello()
        except Exception:  # noqa: BLE001 - a torn/missing hello is not a battery reading
            return False
        if hello_too_low(h):
            self.reason = stop_message(h.battery)
            self.cancel.cancel()
            return True
        return False

    def _loop(self) -> None:
        while not self._stop.wait(self.every) and not self.check():
            pass

    def __enter__(self) -> "BatteryWatch":
        if not self.check():        # already too low: cancelled before the sync writes anything
            self._thread = threading.Thread(target=self._loop, name="battery-watch", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
