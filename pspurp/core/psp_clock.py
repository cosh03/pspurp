"""Keeping the PSP's clock right over pspurp-link (no Qt).

The owner's PSP clock was years off; every PSP time the app sees goes through ``Hello.clock_skew`` anyway, but a
right clock makes the PSP's own dates (saves, the launcher's "last played") true. Rules:

* On link connect, when the app setting "Keep the PSP's clock correct" (``Settings.psp_clock_sync``, default on)
  and the launcher's own ``clock_sync=1`` are both on, the PSP is on the launcher home screen and the clock is more
  than ``MAX_DRIFT_S`` off: the RTC is set to the PC's UTC time, with a quiet notice.
* Time zone / summer time different from the PC's: a one-time suggestion. The answer is remembered per PC zone
  (``Settings.extra["psp_clock_zone"]``); "yes" also keeps it in line later, the question comes back only when the
  PC's zone changes.
* The manual fix (a button) works whatever ``clock_sync`` says (``set_clock(manual=True)``), but only on the launcher
  home screen. The link itself enforces both (XE_BUSY in a game, XE_OFF for an automatic set with clock_sync=0);
  those come back as friendly ``ClockStatus.error`` texts.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Optional

from .errors import PSPURPError

MAX_DRIFT_S = 120
XE_BUSY = 0x8F580002          # the link refuses: a game runs
XE_OFF = 0x8F58000A           # the link refuses an automatic set: the launcher's "Sync clock with PC" is off
ERRORS = {XE_BUSY: "go back to the PSPURP home screen on the PSP first.",
          XE_OFF: "the PSP's own setting “Sync clock with PC” is off."}


def _code(e: Exception) -> int:
    return int(getattr(e, "code", 0) or 0) & 0xFFFFFFFF


def error_text(e: Exception) -> str:
    return ERRORS.get(_code(e)) or str(e) or "the PSP didn't answer."
ZONE_KEY = "psp_clock_zone"


def pc_zone(now: Optional[float] = None) -> tuple[int, bool]:
    """(standard offset east of UTC in minutes, summer time now) of this computer."""
    lt = time.localtime(now)
    dst = lt.tm_isdst > 0
    gmtoff = getattr(lt, "tm_gmtoff", None)
    if gmtoff is not None:
        return int(gmtoff // 60) - (60 if dst else 0), dst
    return -time.timezone // 60, dst


def zone_text(tz_min: int, dst: bool) -> str:
    sign = "+" if tz_min >= 0 else "−"
    h, m = divmod(abs(tz_min), 60)
    return f"UTC{sign}{h}" + (f":{m:02d}" if m else "") + (" with summer time" if dst else "")


def drift_text(seconds: float) -> str:
    s = abs(seconds)
    for unit, n in (("year", 365 * 86400), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if s >= n:
            k = int(s // n)
            return f"{k} {unit}{'s' if k != 1 else ''} {'ahead' if seconds > 0 else 'behind'}"
    return f"{int(s)} seconds {'ahead' if seconds > 0 else 'behind'}"


@dataclass(frozen=True)
class ClockStatus:
    known: bool = False
    psp_utc: int = 0
    drift_s: float = 0.0            # PSP − PC
    psp_tz_min: int = 0
    psp_dst: bool = False
    pc_tz_min: int = 0
    pc_dst: bool = False
    corrected: bool = False         # set by the app at this connect
    notice: str = ""                # quiet one-line notice after an automatic change
    suggest_zone: bool = False      # ask once: use the PC's time zone on the PSP?
    can_fix: bool = False           # the launcher home screen is showing (changes allowed)
    auto: bool = False              # both settings allow automatic correction
    error: str = ""

    @property
    def zone_differs(self) -> bool:
        return (self.psp_tz_min, self.psp_dst) != (self.pc_tz_min, self.pc_dst)

    @property
    def line(self) -> str:
        """The PSP page's clock status line."""
        if not self.known:
            return ""
        if self.error:
            return f"PSP clock: {self.error}"
        if abs(self.drift_s) > MAX_DRIFT_S:
            return f"The PSP's clock is {drift_text(self.drift_s)}."
        if self.zone_differs:
            return f"PSP clock right; its time zone is {zone_text(self.psp_tz_min, self.psp_dst)}."
        return "PSP clock right."

    @property
    def suggestion(self) -> str:
        if not self.suggest_zone:
            return ""
        return (f"The PSP is set to {zone_text(self.psp_tz_min, self.psp_dst)}, this PC to "
                f"{zone_text(self.pc_tz_min, self.pc_dst)}. Use the PC's time zone on the PSP?")


def _remembered(settings, pc: tuple[int, bool]) -> str:
    d = (getattr(settings, "extra", None) or {}).get(ZONE_KEY) or {}
    return d.get("answer", "") if d.get("pc_zone") == f"{pc[0]}/{int(pc[1])}" else ""


def remember(settings, pc: tuple[int, bool], yes: bool) -> None:
    settings.extra[ZONE_KEY] = {"pc_zone": f"{pc[0]}/{int(pc[1])}", "answer": "yes" if yes else "no"}
    try:
        settings.save()
    except (OSError, AttributeError):
        pass


def _read(fs, running_launcher: bool, pc: tuple[int, bool], now: float, auto: bool) -> ClockStatus:
    c = fs.get_clock()
    if c is None:
        return ClockStatus()
    return ClockStatus(True, int(c.utc), float(c.utc) - now, int(c.tz_offset_min), bool(c.dst), pc[0], pc[1],
                       can_fix=running_launcher, auto=auto)


def check(fs, hello, settings, now: Optional[float] = None, pc: Optional[tuple[int, bool]] = None) -> ClockStatus:
    """At link connect: read the clock, correct it when allowed, decide whether to ask about the zone."""
    now = time.time() if now is None else now
    pc = pc or pc_zone(now)
    launcher = hello is not None and hello.running.kind == "launcher"
    auto = bool(getattr(settings, "psp_clock_sync", True)) and bool(hello is not None and hello.clock_sync)
    try:
        st = _read(fs, launcher, pc, now, auto)
        if not st.known:
            return st
        notices = []
        if auto and launcher and abs(st.drift_s) > MAX_DRIFT_S:
            try:
                fs.set_clock(utc=int(time.time()))
                notices.append(f"The PSP's clock was {drift_text(st.drift_s)}; it now has the PC's time.")
                st = replace(st, psp_utc=int(now), drift_s=0.0, corrected=True)
            except PSPURPError as e:
                if _code(e) not in (XE_BUSY, XE_OFF):     # refused by the link's own rules: not an error
                    raise
                st = replace(st, auto=False)
        if st.zone_differs:
            ans = _remembered(settings, pc)
            if ans == "yes" and st.auto and launcher:
                try:
                    fs.set_clock(tz_offset_min=pc[0], dst=pc[1])
                    notices.append(f"The PSP's time zone follows the PC again ({zone_text(*pc)}).")
                    st = replace(st, psp_tz_min=pc[0], psp_dst=pc[1], corrected=True)
                except PSPURPError as e:
                    if _code(e) not in (XE_BUSY, XE_OFF):
                        raise
            elif not ans:
                st = replace(st, suggest_zone=True)
        return replace(st, notice=" ".join(notices))
    except (OSError, PSPURPError) as e:
        return ClockStatus(True, error=error_text(e), can_fix=launcher)


def fix(fs, hello, settings, zone: bool = False, now: Optional[float] = None,
        pc: Optional[tuple[int, bool]] = None) -> ClockStatus:
    """The owner's "Set the PSP's clock" (and, with ``zone``, its time zone): allowed whatever the launcher's
    clock_sync says, but only on the launcher home screen."""
    pc = pc or pc_zone(now)
    if hello is None or hello.running.kind != "launcher":
        st = ClockStatus(True, error="go back to the PSPURP home screen on the PSP first.")
        return st
    try:
        kw = {"utc": int(time.time())}
        if zone:
            kw.update(tz_offset_min=pc[0], dst=pc[1])
        fs.set_clock(manual=True, **kw)
        st = _read(fs, True, pc, time.time() if now is None else now, bool(getattr(settings, "psp_clock_sync", True))
                   and hello.clock_sync)
        return replace(st, corrected=True, notice="The PSP's clock now has the PC's time.")
    except (OSError, PSPURPError) as e:
        return ClockStatus(True, error=error_text(e), can_fix=_code(e) != XE_BUSY)
