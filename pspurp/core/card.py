"""PSP memory stick detection. A card is any mounted volume that has a PSP/ folder at its root."""
from __future__ import annotations

import glob
import os
import shutil
import string
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from .errors import CardError


@dataclass
class Card:
    root: Path
    label: str
    free_bytes: int
    total_bytes: int

    @property
    def psp_dir(self) -> Path:
        return find_psp_dir(self.root) or self.root / "PSP"

    @property
    def game_dir(self) -> Path:
        return game_root(self.root)

    def refresh(self) -> "Card":
        return card_from_path(self.root)


def _ci(parent: Path, name: str) -> Optional[Path]:
    p = parent / name
    if p.is_dir():
        return p
    try:
        for c in parent.iterdir():
            if c.name.lower() == name.lower() and c.is_dir():
                return c
    except OSError:
        pass
    return None


def find_psp_dir(root: Path) -> Optional[Path]:
    return _ci(Path(root), "PSP")


def game_root(card_root: Path, create: bool = False) -> Path:
    """PSP/GAME on the card (case-insensitive; FAT doesn't care but Linux mounts might)."""
    psp = find_psp_dir(card_root)
    if psp is None:
        if not create:
            return Path(card_root) / "PSP" / "GAME"
        psp = Path(card_root) / "PSP"
    g = _ci(psp, "GAME")
    if g is None:
        g = psp / "GAME"
        if create:
            g.mkdir(parents=True, exist_ok=True)
    return g


DRIVE_REMOVABLE, DRIVE_FIXED = 2, 3
_error_mode_set = False


def _win_drive_type(root: str) -> int:
    import ctypes
    return int(ctypes.windll.kernel32.GetDriveTypeW(root))  # type: ignore[attr-defined]


def _win_drives() -> list[Path]:
    """Local disk drives only: network shares and CD drives can hang for seconds when polled."""
    global _error_mode_set
    import ctypes
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not _error_mode_set:
        k32.SetErrorMode(0x0001 | 0x8000)  # no "There is no disk in the drive" pop-ups for empty card readers
        _error_mode_set = True
    mask = k32.GetLogicalDrives()
    out = []
    for i, d in enumerate(string.ascii_uppercase):
        if d in "AB" or not (mask >> i) & 1:
            continue
        root = f"{d}:\\"
        if _win_drive_type(root) in (DRIVE_REMOVABLE, DRIVE_FIXED):
            out.append(Path(root))
    return out


def default_search_roots() -> list[Path]:
    if sys.platform == "win32":
        try:
            return _win_drives()
        except Exception:  # noqa: BLE001
            return [Path(f"{d}:\\") for d in string.ascii_uppercase if d not in "AB"]
    roots: list[str] = []
    user = os.environ.get("USER") or ""
    for pattern in ("/run/media/*/*", "/media/*/*", "/media/*", "/mnt/*", "/mnt", "/Volumes/*"):
        roots += glob.glob(pattern)
    if user:
        roots += glob.glob(f"/run/media/{user}/*")
    seen, out = set(), []
    for r in roots:
        if r not in seen:
            seen.add(r)
            out.append(Path(r))
    return out


def _label(root: Path) -> str:
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(261)
            if ctypes.windll.kernel32.GetVolumeInformationW(str(root), buf, 261, None, None, None, None, 0):  # type: ignore[attr-defined]
                if buf.value:
                    return f"{buf.value} ({str(root)[:2]})"
        except Exception:  # noqa: BLE001
            pass
        return str(root)[:2]
    return root.name or str(root)


def _is_drive_top(root: Path) -> bool:
    """True when ``root`` is the top folder of a removable / separately mounted drive."""
    try:
        if sys.platform == "win32":
            r = os.path.abspath(str(root))
            drive = os.path.splitdrive(r)[0]
            if not drive or r.rstrip("\\/") != drive.rstrip("\\/"):
                return False                       # a folder inside a drive, not its top
            return _win_drive_type(drive + "\\") == DRIVE_REMOVABLE
        r = os.path.realpath(root)
        return r != "/" and os.path.ismount(r)
    except Exception:  # noqa: BLE001
        return False


def looks_like_memory_stick(root: Path) -> tuple[bool, str]:
    """For a manually picked folder: (looks fine, plain reason why not)."""
    root = Path(root)
    if find_psp_dir(root) is None:
        return False, "There is no PSP folder in it."
    if not _is_drive_top(root):
        return False, "It isn't the top folder of a memory stick or a removable drive."
    return True, ""


def card_from_path(root: Path, require_psp: bool = True) -> Card:
    """Card at a user-picked folder. Raises CardError if it doesn't look like a PSP memory stick."""
    root = Path(root)
    if not root.is_dir():
        raise CardError("That folder can't be opened. Is the memory stick still connected?")
    if find_psp_dir(root) is None:
        if require_psp:
            raise CardError("This doesn't look like a PSP memory stick: there is no PSP folder in it. "
                            "Pick the top folder of the memory stick.")
    try:
        free, total = disk_usage(root)
    except OSError as e:
        raise CardError("PSPURP can't read this memory stick.") from e
    return Card(root, _label(root), free, total)


# The shadow card (core/shadow.py) is a folder on this computer standing in for the PSP's stick: its free space is
# the PSP's (from pspurp-link's hello), not this disk's. {str(root): (free, total)}
SPACE_OVERRIDES: dict[str, tuple[int, int]] = {}


def disk_usage(root: Path) -> tuple[int, int]:
    """(free, total) bytes of the memory stick at ``root``."""
    o = SPACE_OVERRIDES.get(str(Path(root)))
    if o is not None:
        return o
    du = shutil.disk_usage(root)
    return du.free, du.total


def find_cards(search_roots: Optional[Iterable[Path]] = None) -> list[Card]:
    """All connected volumes with a PSP folder at their root."""
    roots = list(search_roots) if search_roots is not None else default_search_roots()
    out = []
    for r in roots:
        try:
            if r.is_dir() and find_psp_dir(r) is not None:
                out.append(card_from_path(r))
        except (OSError, CardError):
            continue
    return out


# ---- Linux: drives that are plugged in but not opened (mounted) yet ---------------------------
# Desktops without an automounter (tiling window managers, minimal installs) leave a freshly plugged
# card unmounted, so it has no folder to look in. udisks (udisksctl) mounts it as the logged-in user
# without a password on a normal desktop session.

CARD_FILESYSTEMS = {"vfat", "exfat", "msdos"}


@dataclass
class UnmountedDrive:
    device: str          # e.g. /dev/sdb1
    label: str
    size_bytes: int
    fstype: str

    @property
    def title(self) -> str:
        return self.label or "Memory stick or USB drive"


def _run_quiet(cmd: list[str], timeout: float = 20) -> "subprocess.CompletedProcess[str]":
    import subprocess
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _lsblk_devices(lsblk_json: Optional[str] = None) -> list[dict]:
    import json
    if lsblk_json is None:
        try:
            r = _run_quiet(["lsblk", "-J", "-b", "-o", "PATH,TYPE,FSTYPE,LABEL,SIZE,RM,HOTPLUG,MOUNTPOINTS"], 10)
        except (OSError, Exception):  # noqa: BLE001 - lsblk missing or hung
            return []
        if r.returncode != 0:
            return []
        lsblk_json = r.stdout
    try:
        tree = json.loads(lsblk_json).get("blockdevices") or []
    except ValueError:
        return []
    flat: list[dict] = []

    def walk(nodes: list[dict], removable_parent: bool) -> None:
        for n in nodes:
            removable = removable_parent or bool(n.get("rm")) or bool(n.get("hotplug"))
            flat.append({**n, "_removable": removable})
            walk(n.get("children") or [], removable)
    walk(tree, False)
    return flat


def find_unmounted_drives(lsblk_json: Optional[str] = None) -> list[UnmountedDrive]:
    """Linux only: removable FAT/exFAT volumes that are connected but not mounted."""
    if sys.platform != "linux" and lsblk_json is None:
        return []
    out = []
    for n in _lsblk_devices(lsblk_json):
        fstype = (n.get("fstype") or "").lower()
        mounts = [m for m in (n.get("mountpoints") or []) if m]
        if fstype in CARD_FILESYSTEMS and n.get("_removable") and not mounts and n.get("path"):
            out.append(UnmountedDrive(n["path"], (n.get("label") or "").strip(), int(n.get("size") or 0), fstype))
    return out


def can_mount() -> bool:
    return sys.platform == "linux" and shutil.which("udisksctl") is not None


def mount_drive(device: str) -> Path:
    """Mount with udisks as the current user; returns the folder it was opened at."""
    import re
    if not can_mount():
        raise CardError("PSPURP can't open drives on this system (the udisks service is missing). "
                        "Open the memory stick in your file manager, then come back.")
    try:
        r = _run_quiet(["udisksctl", "mount", "--no-user-interaction", "-b", device], 60)
    except Exception as e:  # noqa: BLE001
        raise CardError("Opening the memory stick took too long. Unplug it, plug it in again and retry.") from e
    text = (r.stdout + r.stderr).strip()
    m = re.search(r" at (/.+?)\.?\s*$", r.stdout.strip())
    if r.returncode == 0 and m:
        return Path(m.group(1))
    if "AlreadyMounted" in text or "already mounted" in text.lower():
        m = re.search(r"mounted at [`'\"]?(/[^`'\"]+)", text)
        if m:
            return Path(m.group(1))
    if "NotAuthorized" in text or "not authorized" in text.lower():
        raise CardError("Your system didn't allow PSPURP to open the memory stick. "
                        "Open it once in your file manager, then come back.")
    raise CardError("The memory stick couldn't be opened. It may need checking: put it in the PSP and "
                    "use Settings › System Settings › Format only if it is really broken.\n\n" + text)


def _device_of(root: Path) -> Optional[str]:
    try:
        r = _run_quiet(["findmnt", "-n", "-o", "SOURCE", "--target", str(root)], 10)
    except Exception:  # noqa: BLE001
        return None
    dev = r.stdout.strip().splitlines()[0] if r.returncode == 0 and r.stdout.strip() else ""
    return dev if dev.startswith("/dev/") else None


def can_eject(card: Card) -> bool:
    return can_mount() and _is_drive_top(card.root)


def _dirty_kb() -> int:
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("Dirty:"):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return -1


def _sync_card(root: Path, why: str = "") -> None:
    """Write out only this card's pending data. os.sync() would also wait for every other disk on the
    computer, which took over 20 s on a busy laptop while the card itself had almost nothing left."""
    import sys
    import time
    t0, d0 = time.monotonic(), _dirty_kb()
    try:
        _syncfs(root)
    finally:
        print(f"card flush ({why or 'eject'}): {time.monotonic() - t0:.1f}s, dirty before {d0} KB, after {_dirty_kb()} KB",
              file=sys.stderr, flush=True)


# ---- paced flush while writing (USB storage) ----
# File data is fsynced per file, but the FAT, directory entries (renames, mtimes, deletes) stay in the page
# cache until the next flush: when the PSP left USB storage mid-sync (Street 2026-12-10 23:54, a PC bus reset)
# ~7 MB of those were lost ("lost async page write"). Writers call flush_paced() after each file / delete, so
# at most FLUSH_EVERY_S of metadata is ever unwritten. Only FAT filesystems (the stick); never the PC's disks.
# Linux: syncfs. Windows: FlushFileBuffers on the drive's top folder. Elsewhere (macOS) only the per-file fsync.
FLUSH_EVERY_S = 1.0
_flush_last: dict[int, float] = {}
_fat_dev: dict[int, bool] = {}
_good_at: dict[int, float] = {}     # last flush that worked, per device (monotonic)
_rw_seen: set[int] = set()          # devices seen writable (a read-only stick from the start is not a loss)

CARD_LOST_MSG = ("The memory stick stopped taking writes in the middle of the sync (it was reset or went "
                 "read-only), so the last changes didn't reach it. Eject it, connect again, use Check memory "
                 "stick, then sync again: the games affected are copied again.")


class CardLost(CardError):
    """The mounted stick went read-only, offline or returns I/O errors mid-sync: stop writing at once."""


def _dev_offline(dev: int) -> bool:
    if sys.platform != "linux":          # sysfs; Windows has no os.major either (every sync there died on it: 0.6.0, 0.6.1)
        return False
    base = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}")
    for p in (base / "device" / "state", base / ".." / "device" / "state"):
        try:
            if p.read_text().strip() == "offline":
                return True
        except OSError:
            continue
    return False


def card_broken(path: Path) -> str:
    """"" when the FAT stick under ``path`` still takes writes, else why not: "gone" (I/O error / unmounted),
    "offline" (the disk was taken offline after a reset), "read-only" (vfat remounted it after an error)."""
    try:
        st = os.stat(path)
        read_only = _read_only(path)
    except OSError:
        return "gone"
    if _dev_offline(st.st_dev):
        return "offline"
    if read_only:
        return "read-only" if st.st_dev in _rw_seen else ""
    _rw_seen.add(st.st_dev)
    return ""


def _read_only(path: Path) -> bool:
    if sys.platform == "win32":
        vol = _win_volume(path)
        return vol is not None and vol[2]
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def last_good_flush(path: Path) -> Optional[float]:
    try:
        return _good_at.get(os.stat(path).st_dev)
    except OSError:
        return None


def flush_now(path: Path) -> None:
    """Flush the FAT stick under ``path`` now (no pacing); raises CardLost when it can't take the writes."""
    flush_paced(path, every=0.0)


def _on_fat(path: Path, dev: int) -> bool:
    """``path`` (on the device ``dev``) is on a FAT / exFAT drive. Not known (macOS): False."""
    if sys.platform == "linux":
        return _is_fat_dev(dev)
    if sys.platform != "win32":
        return False
    if dev not in _fat_dev:
        vol = _win_volume(path)
        if vol is None:                  # not readable right now: ask again next time
            return False
        _fat_dev[dev] = vol[1] in WIN_FAT
    return _fat_dev[dev]


WIN_FAT = {"fat", "fat12", "fat16", "fat32", "exfat"}


def _win_volume(path: Path) -> Optional[tuple[str, str, bool]]:
    """Windows: (top folder of the drive ``path`` is on, e.g. "E:\\\\"; its file system in lower case; write-protected).
    None when the drive doesn't answer."""
    import ctypes
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    top, fs, flags = ctypes.create_unicode_buffer(1024), ctypes.create_unicode_buffer(64), ctypes.c_ulong(0)
    if not k32.GetVolumePathNameW(os.path.abspath(str(path)), top, 1024):
        return None
    if not k32.GetVolumeInformationW(top.value, None, 0, None, None, ctypes.byref(flags), fs, 64):
        return None
    return top.value, fs.value.lower(), bool(flags.value & 0x00080000)     # FILE_READ_ONLY_VOLUME


# FlushFileBuffers errors that say the stick is gone or its reader failed: not ready, I/O device error, no such
# device, device not connected, the volume changed under us (medium changed / reset)
WIN_LOST = {21, 1117, 433, 1167, 1006}


def _win_flush(path: Path) -> int:
    """Windows' syncfs: write out everything pending on the drive ``path`` is on (the FAT, directory entries). 0, or
    5 (EIO) when the drive is gone. FlushFileBuffers on the top folder of a FAT drive flushes the whole volume and
    needs no administrator (fastfat FatCommonFlushBuffers); a file system that refuses gets it on the volume itself,
    which Windows allows some users only. No right to either: nothing, each file was flushed when it was written."""
    import ctypes
    from ctypes import wintypes
    vol = _win_volume(path)
    if vol is None:
        return 0                         # card_broken tells whether it's still there
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE]
    k32.FlushFileBuffers.argtypes = k32.CloseHandle.argtypes = [wintypes.HANDLE]
    top, err = vol[0], 0
    tries = [(top, 0x02000000)]          # FILE_FLAG_BACKUP_SEMANTICS: open a folder
    if len(top) == 3 and top[1] == ":":
        tries.append((f"\\\\.\\{top[:2]}", 0))
    for name, flags in tries:
        # GENERIC_WRITE, everyone else may go on reading / writing / deleting, OPEN_EXISTING
        h = k32.CreateFileW(name, 0x40000000, 7, None, 3, flags, None)
        if h is None or h == wintypes.HANDLE(-1).value:
            err = ctypes.get_last_error()  # type: ignore[attr-defined]
        else:
            try:
                if k32.FlushFileBuffers(h):
                    return 0
                err = ctypes.get_last_error()  # type: ignore[attr-defined]
            finally:
                k32.CloseHandle(h)
        if err in WIN_LOST:
            return 5
    return 0


def _is_fat_dev(dev: int, mountinfo: str = "/proc/self/mountinfo") -> bool:
    """Linux: the file system mounted from the device ``dev`` is one a memory stick has."""
    if dev in _fat_dev:
        return _fat_dev[dev]
    fat = False
    want = f"{os.major(dev)}:{os.minor(dev)}"
    try:
        with open(mountinfo, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 2 and parts[2] == want and " - " in line:
                    fat = line.split(" - ", 1)[1].split()[0].lower() in CARD_FILESYSTEMS
                    break
    except OSError:
        pass
    _fat_dev[dev] = fat
    return fat


def flush_paced(path: Path, every: float = FLUSH_EVERY_S, now: Optional[float] = None) -> bool:
    """Flush the FAT filesystem ``path`` is on (_syncfs) when the last flush there is ``every`` s old (or never ran).
    Returns whether it flushed. Not FAT / macOS: nothing. Raises CardLost when the flush fails (EIO: Linux dropped
    the writes) or the stick went read-only / offline: the caller stops writing at once."""
    import time
    try:
        dev = os.stat(path).st_dev
    except OSError as e:
        if e.errno in (5, 19):   # EIO / ENODEV: the stick is gone under us
            raise CardLost(CARD_LOST_MSG) from e
        return False
    if not _on_fat(Path(path), dev):
        return False
    t = time.monotonic() if now is None else now
    last = _flush_last.get(dev)
    if last is not None and t - last < every:
        return False
    _flush_last[dev] = t
    err = _syncfs(Path(path))
    why = card_broken(path)
    if err == 5 or why:
        raise CardLost(CARD_LOST_MSG)
    _good_at[dev] = t
    return True


def _syncfs(root: Path) -> int:
    """0, or the errno of syncfs (EIO = 5: written data was lost since the last check, Linux >= 5.8)."""
    try:
        if sys.platform == "win32":
            return _win_flush(root)
        import ctypes
        fd = os.open(str(root), os.O_RDONLY)
        try:
            if ctypes.CDLL(None, use_errno=True).syncfs(fd) == 0:
                return 0
            return ctypes.get_errno()
        finally:
            os.close(fd)
    except OSError as e:
        return e.errno or 0
    except Exception:  # noqa: BLE001 - no syncfs here; unmounting still writes everything out
        return 0


def eject_card(card: Card) -> None:
    """Linux: flush and unmount the card so it can be unplugged safely (then power the reader off)."""
    dev = _device_of(card.root)
    if dev is None:
        raise CardError("PSPURP can't find which drive this is. Use your file manager to eject it.")
    import sys
    import time
    t0 = time.monotonic()
    _sync_card(card.root)
    t1 = time.monotonic()
    r = _run_quiet(["udisksctl", "unmount", "--no-user-interaction", "-b", dev], 120)
    for _ in range(8):   # a scan still reading the card (another window, a file manager preview): retry briefly
        if r.returncode == 0 or "busy" not in (r.stdout + r.stderr).lower():
            break
        time.sleep(1.0)
        r = _run_quiet(["udisksctl", "unmount", "--no-user-interaction", "-b", dev], 120)
    print(f"eject: flush {t1 - t0:.1f}s, unmount {time.monotonic() - t1:.1f}s", file=sys.stderr, flush=True)
    if r.returncode != 0:
        text = (r.stdout + r.stderr)
        if "busy" in text.lower():
            raise CardError("The memory stick is still in use (maybe a file manager window has it open). "
                            "Close it and try again.")
        raise CardError("The memory stick couldn't be ejected.\n\n" + text.strip())
    # Power off the whole reader/USB device when we can; harmless if it refuses.
    try:
        _run_quiet(["udisksctl", "power-off", "--no-user-interaction", "-b", dev], 30)
    except Exception:  # noqa: BLE001
        pass


def scan_drives() -> tuple[list[Card], list[UnmountedDrive]]:
    """One poll: mounted PSP cards plus plugged-in drives that still need opening."""
    cards = find_cards()
    try:
        unmounted = find_unmounted_drives() if can_mount() else []
    except Exception:  # noqa: BLE001
        unmounted = []
    return cards, unmounted
