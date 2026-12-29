"""Dates on the memory stick (no Qt). FAT keeps LOCAL times without saying of which zone; the PSP writes them in the
zone of its XMB. Everything here reports UTC, like the PC's own files: which save is newer depends on it.

* The PSP's zone is known once it was connected over the PSPURP link (the hello has it; the shadow card keeps it in
  ``meta["psp_zone_s"]``, also for USB storage later).
* It isn't known when that never happened: always on Windows, and with a card reader. Then the PSP is taken to be set
  like this PC: the PC's zone, with summer time as it was on the day of each file.

A mounted stick's times come through this computer's FAT driver, which has turned them into "UTC" with a zone of its
own (``fat_mount_offset_s``); that is taken off first.
"""
from __future__ import annotations

import calendar
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

META = "psp_zone_s"
_FAT_FIRST = 315532800          # 1980: FAT has no earlier dates (0 = no date)
_EPOCH = datetime(1970, 1, 1)
_FAT = {"vfat", "msdos", "fat", "fat12", "fat16", "fat32"}     # (exFAT says which zone, and no PSP reads it)


def psp_zone_s(tz_offset_min, dst) -> Optional[int]:
    """Seconds the PSP's local time is ahead of UTC (None: it didn't say)."""
    if tz_offset_min is None:
        return None
    return (int(tz_offset_min) + (60 if dst else 0)) * 60


def pc_offset_at(utc: float) -> int:
    """Seconds this PC's local time is (was, will be) ahead of UTC at ``utc``."""
    try:
        t = int(utc)
        return calendar.timegm(time.localtime(t)) - t
    except (OverflowError, OSError, ValueError):
        return -time.timezone


def pc_offset_of(local: float) -> int:
    """The same for a local time as FAT keeps it (seconds as if it were UTC). In the hour that comes twice when summer
    time ends either may be meant: the first is taken."""
    try:
        t = int(local)
        return t - int((_EPOCH + timedelta(seconds=t)).timestamp())
    except (OverflowError, OSError, ValueError):
        return -time.timezone


def may_be_late_s(t: float) -> int:
    """By how much a card date may read too late: a stick an older PSPURP filled without knowing the zone has UTC dates,
    and on a PC west of UTC they are now taken for local ones."""
    return max(0, -pc_offset_at(t))


class CardTimes:
    """Turns the times a card's files show here into UTC, and back. ``zone_s``: the PSP's (None: like this PC).
    ``taken_s``: what this computer's FAT driver took the zone for."""

    def __init__(self, zone_s: Optional[int] = 0, taken_s: int = 0) -> None:
        self.zone_s = None if zone_s is None else int(zone_s)
        self.taken_s = int(taken_s)

    def utc(self, shown: float) -> float:
        local = shown + self.taken_s
        if self.zone_s is not None:
            return local - self.zone_s
        return local - pc_offset_of(local) if local >= _FAT_FIRST else shown

    def shown(self, utc: float) -> float:
        zone = pc_offset_at(utc) if self.zone_s is None else self.zone_s
        return utc + zone - self.taken_s


AS_IS = CardTimes()


def _sys_tz_s() -> int:
    """The kernel's timezone (what vfat uses without tz= / time_offset=), seconds east of UTC."""
    try:
        import ctypes

        class TZ(ctypes.Structure):
            _fields_ = [("minuteswest", ctypes.c_int), ("dsttime", ctypes.c_int)]

        class TV(ctypes.Structure):
            _fields_ = [("sec", ctypes.c_long), ("usec", ctypes.c_long)]
        tv, tz = TV(), TZ()
        if ctypes.CDLL(None).gettimeofday(ctypes.byref(tv), ctypes.byref(tz)) == 0:
            return -tz.minuteswest * 60
    except Exception:  # noqa: BLE001 - not Linux / no libc: assume UTC
        pass
    return 0


def _mount(root: Path, mounts: str) -> tuple[str, str]:
    """(file system, options) of the mount ``root`` lies on, ("", "") when not found."""
    best, found = "", ("", "")
    try:
        lines = Path(mounts).read_text(errors="replace").splitlines()
    except OSError:
        return found
    for line in lines:
        parts = line.split()
        if len(parts) < 4:
            continue
        mp = parts[1].replace("\\040", " ")
        if (str(root) == mp or str(root).startswith(mp.rstrip("/") + "/")) and len(mp) >= len(best):
            best, found = mp, (parts[2], parts[3])
    return found


def fat_mount_offset_s(root: Path, mounts: str = "/proc/mounts") -> int:
    """Seconds the mounted FAT's local times are taken to be ahead of UTC by this computer (Linux vfat: tz=UTC → 0,
    time_offset=<min>, else the kernel's timezone). Windows / macOS: this PC's own zone."""
    if os.name == "nt" or not Path(mounts).is_file():
        return pc_offset_at(time.time())
    fs, opts = _mount(Path(root), mounts)
    for o in opts.split(","):
        if o == "tz=UTC":
            return 0
        if o.startswith("time_offset="):
            try:
                return int(o.split("=", 1)[1]) * 60
            except ValueError:
                pass
    return _sys_tz_s() if fs else 0


def _windows_fs(root: Path) -> str:
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(64)
        drive = os.path.splitdrive(os.path.abspath(root))[0] + "\\"
        if ctypes.windll.kernel32.GetVolumeInformationW(drive, None, 0, None, None, None, buf, 64):
            return buf.value
    except Exception:  # noqa: BLE001 - not told: see on_fat
        pass
    return ""


def on_fat(root: Path, mounts: str = "/proc/mounts") -> bool:
    """Is this folder on a FAT stick? A folder on the PC's own disk (a PPSSPP memory stick, a copy) has UTC times."""
    if os.name == "nt":
        fs = _windows_fs(root)
    elif Path(mounts).is_file():
        fs = _mount(Path(root), mounts)[0]
    else:
        return os.path.ismount(root)
    return fs.lower() in _FAT if fs else os.name == "nt"


def of_mount(root: Path, zone_s: Optional[int]) -> CardTimes:
    """For a mounted stick (or a folder): ``zone_s`` = the PSP's zone, None when not known."""
    root = Path(os.path.realpath(root))       # (/proc/mounts has the real path)
    if not on_fat(root):
        return AS_IS
    return CardTimes(zone_s, fat_mount_offset_s(root))


def known_zone(lib_root: Path, card_id: str) -> Optional[int]:
    """The zone this PSP told over the link once, None: never (or its shadow card can't be read)."""
    from .sync_core import shadow_name
    if not card_id:
        return None
    try:
        meta = json.loads((Path(lib_root) / "psp-shadow" / shadow_name(card_id) / "shadow.json").read_text("utf-8"))
        z = meta.get(META)
        return None if z is None else int(z)
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def of_card(lib, card_root: Optional[Path]) -> CardTimes:
    """For code that reads or writes a card's files itself: a mounted stick, or a shadow card's mirror on this PC
    (UTC already). ``lib``: the library whose shadow cards know the PSP's zone."""
    from .save_origin import card_of
    from .shadow import is_mirror
    if card_root is None or is_mirror(card_root):
        return AS_IS
    return of_mount(Path(card_root), known_zone(lib.root, card_of(card_root)) if lib is not None else None)


def set_zone(fs, shadow, hello=None) -> None:
    """Give a CardFS the PSP's zone: from the hello (kept in the shadow card then), else what the shadow card knows,
    else None: like this PC."""
    if not hasattr(fs, "set_psp_zone"):
        return
    z = psp_zone_s(hello.tz_offset_min, hello.dst) if hello is not None else None
    if z is None:
        fs.set_psp_zone(shadow.meta.get(META) if shadow is not None else None)
        return
    fs.set_psp_zone(z)
    if shadow is not None and shadow.meta.get(META) != z:
        shadow.meta[META] = z
        try:
            shadow.save()
        except OSError:
            pass
