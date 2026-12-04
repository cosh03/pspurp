"""Memory stick health: spot file-system damage on the card and repair it (fsck.vfat on Linux, chkdsk on Windows).

Detection is read-only and best effort (no root): the mount went read-only, the kernel logged FAT errors for
the device since it was plugged in, the FAT dirty bit (only when the device is readable and not mounted),
game files that can't be read, and game files emptied to 0 bytes while the library copy has data.
A repair only ever starts from the user's click.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import card as cardmod
from . import sync
from .errors import CardError

CAUSES = ("This usually happens when the memory stick was unplugged (or USB mode was left) without Eject, "
          "or the PSP was switched off while it was writing.")
DONT_UNPLUG = "Don't unplug the cable, take out the card or exit USB mode on the PSP during the repair."

_repaired_at: dict[str, float] = {}     # device -> monotonic time of our last repair (older log lines don't count)


@dataclass
class HealthReport:
    root: Path
    device: str = ""
    read_only: bool = False
    kernel_errors: list[str] = field(default_factory=list)
    dirty: Optional[bool] = None
    unreadable: list[Path] = field(default_factory=list)
    zero_files: list[Path] = field(default_factory=list)       # 0 bytes on the card, data in the library
    zero_manifests: list[Path] = field(default_factory=list)   # 0-byte pspurp.json
    missing: list[Path] = field(default_factory=list)          # game files our manifest lists that aren't there
    fs_checked: bool = True                                    # False: file-level check only (over the link)

    @property
    def unclean_only(self) -> list[str]:
        """Kernel lines that only say the card wasn't unmounted cleanly (the FAT "dirty" flag): not damage."""
        return [l for l in self.kernel_errors if "not properly unmounted" in l]

    @property
    def real_errors(self) -> bool:
        """Actual damage: read-only switch, FAT/I-O errors, unreadable or emptied files."""
        other = [l for l in self.kernel_errors if "not properly unmounted" not in l]
        return bool(self.read_only or other or self.unreadable or self.zero_files or self.zero_manifests)

    @property
    def file_problems(self) -> list[Path]:
        """Game files to put back (missing, emptied, unreadable): a sync repairs them, no file-system repair."""
        return list(self.missing) + list(self.zero_files) + list(self.zero_manifests) + list(self.unreadable)

    @property
    def fs_problems(self) -> bool:
        """File-system damage only the deep check can see / fsck can fix (USB drive mode)."""
        other = [l for l in self.kernel_errors if "not properly unmounted" not in l]
        return bool(self.read_only or other or self.dirty or self.unclean_only)

    @property
    def has_errors(self) -> bool:
        return self.real_errors or bool(self.dirty or self.unclean_only)

    def reasons(self) -> list[str]:
        out = []
        if self.read_only:
            out.append("The computer switched the memory stick to read-only, so nothing can be written to it.")
        errs = [l for l in self.kernel_errors if "not properly unmounted" not in l]
        if errs:
            out.append(f"The computer reported {len(errs)} file system error(s) on it.")
        if self.dirty or self.unclean_only:
            out.append("It wasn't removed cleanly the last time it was used.")
        if self.unreadable:
            out.append(f"{len(self.unreadable)} file(s) can't be read.")
        if self.zero_files or self.zero_manifests:
            out.append(f"{len(self.zero_files) + len(self.zero_manifests)} game file(s) were emptied (0 bytes).")
        if self.missing:
            out.append(f"{len(self.missing)} game file(s) are missing.")
        return out


# ---- parsers (pure, unit-tested) ---------------------------------------------
def options_read_only(options: str) -> bool:
    """True when a findmnt OPTIONS / FS-OPTIONS string (comma list, maybe several columns) says ``ro``."""
    return any(o == "ro" for o in re.split(r"[,\s]+", options.strip()))


def disk_of(part: str) -> str:
    """sdb1 -> sdb, mmcblk0p1 -> mmcblk0, sdb -> sdb."""
    part = part.rsplit("/", 1)[-1]
    m = re.match(r"^(.*\d)p\d+$", part)
    if m:
        return m.group(1)
    return re.sub(r"\d+$", "", part) or part


_TS = re.compile(r"^\s*\[\s*(\d+(?:\.\d+)?)\]")


def kernel_fat_errors(log: str, device: str, since: float = 0.0) -> list[str]:
    """FAT errors for ``device`` (e.g. /dev/sdb1) in kernel log text (dmesg or journalctl -o short-monotonic),
    counting only lines after the disk was last attached and after ``since`` (monotonic seconds)."""
    part = device.rsplit("/", 1)[-1]
    disk = disk_of(part)
    err = re.compile(r"FAT-fs \(" + re.escape(part) + r"\): (error|Volume was not properly unmounted|"
                     r"Filesystem has been set read-only)|Buffer I/O error on dev " + re.escape(part) + r"\b")
    attach = re.compile(r"\[" + re.escape(disk) + r"\] Attached SCSI|\s" + re.escape(disk) + r": " + re.escape(disk))
    out: list[str] = []
    for line in log.splitlines():
        m = _TS.match(line)
        t = float(m.group(1)) if m else None
        if attach.search(line):
            out = []
            continue
        if err.search(line) and (t is None or t >= since):
            out.append(line.strip())
    return out


def boot_sector_dirty(data: bytes) -> Optional[bool]:
    """FAT12/16/32 boot sector -> the 'not cleanly unmounted' flag (None when it isn't a FAT boot sector).
    Linux sets it while a card is mounted read-write, so only meaningful for an unmounted device."""
    if len(data) < 512 or data[510:512] != b"\x55\xaa":
        return None
    fat32 = int.from_bytes(data[22:24], "little") == 0
    return bool(data[0x41 if fat32 else 0x25] & 0x01)


@dataclass
class RepairSummary:
    ok: bool
    fixed: bool
    text: str          # plain-language summary
    details: str = ""  # the tool's own output


def parse_fsck(returncode: int, output: str) -> RepairSummary:
    """fsck.vfat -a: 0 = clean, 1 = errors fixed, anything else = couldn't fix / didn't run."""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    stats = next((ln for ln in reversed(lines) if re.search(r"\d+ files, \d+/\d+ clusters", ln)), "")
    issues = [ln for ln in lines if not ln.startswith(("fsck.fat", "fsck.vfat", "dosfsck")) and ln != stats
              and not ln.startswith("/dev/") and not re.match(r"^\*+", ln)]
    if returncode == 0:
        text = "No problems were found on the memory stick."
    elif returncode == 1:
        text = f"The memory stick was repaired ({len(issues)} problem(s) fixed)." if issues else \
            "The memory stick was repaired."
    elif returncode in (126, 127):
        return RepairSummary(False, False, "The repair was cancelled (the password prompt was closed or refused).",
                             output.strip())
    else:
        return RepairSummary(False, False, "The repair couldn't fix everything. Back up your saves, then format "
                             "the memory stick in the PSP (Settings › System Settings › Format Memory Stick).",
                             output.strip())
    if stats:
        text += f"\n{stats}"
    return RepairSummary(True, returncode == 1, text, output.strip())


def parse_chkdsk(returncode: int, output: str) -> RepairSummary:
    low = output.lower()
    if "made corrections" in low or "corrected" in low:
        return RepairSummary(True, True, "Windows repaired the memory stick.", output.strip())
    if "found no problems" in low or (returncode == 0 and output.strip()):
        return RepairSummary(True, False, "Windows found no problems on the memory stick.", output.strip())
    if "cannot" in low or "access denied" in low or returncode not in (0, 1):
        return RepairSummary(False, False, "Windows couldn't repair the memory stick. Close every window that "
                             "uses it and try again.", output.strip())
    return RepairSummary(True, True, "Windows checked the memory stick.", output.strip())


# ---- detection ---------------------------------------------------------------
def _kernel_log() -> str:
    for cmd in (["journalctl", "-k", "-b", "--no-pager", "-q", "-o", "short-monotonic", "-n", "20000"],
                ["dmesg"]):
        try:
            r = cardmod._run_quiet(cmd, 15)
        except Exception:  # noqa: BLE001 - missing tool or not allowed: best effort
            continue
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout
    return ""


def _mount_read_only(root: Path) -> bool:
    try:
        if os.statvfs(root).f_flag & os.ST_RDONLY:
            return True
    except (OSError, AttributeError):
        pass
    if sys.platform == "linux":
        try:
            r = cardmod._run_quiet(["findmnt", "-n", "-o", "VFS-OPTIONS,FS-OPTIONS", "--target", str(root)], 10)
            return r.returncode == 0 and options_read_only(r.stdout)
        except Exception:  # noqa: BLE001
            return False
    return not os.access(root, os.W_OK)


def _game_file_damage(lib, root: Path, rep: HealthReport) -> None:
    for d, _t in sync._game_dirs(root):
        mf = d / sync.MANIFEST
        try:
            if mf.is_file() and mf.stat().st_size == 0:
                rep.zero_manifests.append(mf)
        except OSError:
            rep.unreadable.append(mf)
    for cg in sync.scan_card(root):
        rec = lib.get(cg.game_id) if lib is not None and cg.game_id in lib else None
        for rel, v in (cg.manifest.get("files") or {}).items():
            p = cg.path / rel
            try:
                size = p.stat().st_size
            except FileNotFoundError:
                if not sync.is_save(rel) and not cg.sys.is_user_file(rel):
                    rep.missing.append(p)
                continue
            except OSError:
                rep.unreadable.append(p)
                continue
            if size == 0 and rec is not None and not sync.is_save(rel) and _lib_size(lib, rec.id, rel, v) > 0:
                rep.zero_files.append(p)


def _lib_size(lib, game_id: str, rel: str, v) -> int:
    p = lib.game_dir(game_id) / rel
    try:
        return p.stat().st_size
    except OSError:
        return int(v[0]) if v else 0    # EBOOT etc. are built: the manifest has the size we wrote


def file_check(lib, root: Path) -> HealthReport:
    """The file-level part only (works on the shadow card over the link): missing, emptied, unreadable game files."""
    rep = HealthReport(Path(root), fs_checked=False)
    _game_file_damage(lib, Path(root), rep)
    return rep


def check_health(lib, root: Path) -> HealthReport:
    """Worker thread: everything the Memory Stick page needs to decide on the repair banner."""
    root = Path(root)
    rep = HealthReport(root)
    rep.read_only = _mount_read_only(root)
    if sys.platform == "linux":
        rep.device = cardmod._device_of(root) or ""
        if rep.device:
            rep.kernel_errors = kernel_fat_errors(_kernel_log(), rep.device, _repaired_at.get(rep.device, 0.0))
    _game_file_damage(lib, root, rep)
    return rep


# ---- repair ------------------------------------------------------------------
def can_repair(root: Path) -> bool:
    if sys.platform == "win32":
        return bool(re.match(r"^[A-Za-z]:\\?$", str(root)))
    return cardmod.can_mount() and shutil.which("pkexec") is not None and _fsck() is not None


def _fsck() -> Optional[str]:
    return shutil.which("fsck.vfat") or shutil.which("fsck.fat")


def repair_linux(device: str, root: Path, run: Callable = None) -> tuple[RepairSummary, Optional[Path]]:
    """Unmount, run fsck.vfat -a -w as root (polkit prompt), mount again. Returns the summary and the new root."""
    run = run or cardmod._run_quiet
    fsck = _fsck()
    if not fsck:
        raise CardError("The FAT repair tool is missing. Install dosfstools (fsck.vfat) and try again.")
    cardmod._sync_card(root, 'repair cleanup')
    r = run(["udisksctl", "unmount", "--no-user-interaction", "-b", device], 120)
    if r.returncode != 0:
        text = r.stdout + r.stderr
        if "busy" in text.lower():
            raise CardError("The memory stick is still in use (maybe a file manager window has it open). "
                            "Close it and try again.")
        if "not mounted" not in text.lower():
            raise CardError("The memory stick couldn't be closed for the repair.\n\n" + text.strip())
    r = run(["pkexec", fsck, "-a", "-w", device], 1800)
    summary = parse_fsck(r.returncode, r.stdout + r.stderr)
    _repaired_at[device] = time.clock_gettime(time.CLOCK_MONOTONIC) if hasattr(time, "CLOCK_MONOTONIC") else 0.0
    try:
        new_root = cardmod.mount_drive(device)
    except CardError:
        new_root = None
    return summary, new_root


def repair_windows(root: Path) -> RepairSummary:
    """chkdsk X: /f /x elevated (UAC prompt); the drive is locked while it runs. Waits for it."""
    import ctypes
    import tempfile
    from ctypes import wintypes
    letter = str(root)[0].upper()
    out = Path(tempfile.gettempdir()) / "pspurp-chkdsk.txt"
    out.unlink(missing_ok=True)

    class SEI(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
    sei = SEI()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x40   # SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = "cmd.exe"
    sei.lpParameters = f'/c chkdsk {letter}: /f /x > "{out}" 2>&1'
    sei.nShow = 0
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        return RepairSummary(False, False, "The repair was cancelled (Windows didn't get permission).")
    k32 = ctypes.windll.kernel32
    k32.WaitForSingleObject(sei.hProcess, 0xFFFFFFFF)
    code = wintypes.DWORD()
    k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
    k32.CloseHandle(sei.hProcess)
    try:
        text = out.read_text(encoding="oem", errors="replace")
    except (OSError, LookupError):
        text = ""
    return parse_chkdsk(code.value, text)


def leftover_recovery_files(root: Path) -> list[Path]:
    """FSCK0000.REC files (fsck.vfat) and FOUND.000 folders (chkdsk) in the card root."""
    try:
        return sorted(p for p in Path(root).iterdir()
                      if (p.is_file() and re.fullmatch(r"FSCK\d*\.REC", p.name, re.I))
                      or (p.is_dir() and re.fullmatch(r"FOUND\.\d{3}", p.name, re.I)))
    except OSError:
        return []


@dataclass
class CleanupResult:
    removed_recovery: int = 0
    removed_empty: int = 0
    failed: list[str] = field(default_factory=list)


def cleanup_after_repair(lib, root: Path, delete_recovery: bool) -> CleanupResult:
    """Delete emptied game files (and empty manifests) so the next sync copies them again; optionally the
    recovered-fragment files. Saves and anything else are left alone."""
    res = CleanupResult()
    if delete_recovery:
        for p in leftover_recovery_files(root):
            try:
                shutil.rmtree(p) if p.is_dir() else p.unlink()
                res.removed_recovery += 1
            except OSError as e:
                res.failed.append(f"{p.name}: {e}")
    rep = HealthReport(Path(root))
    _game_file_damage(lib, Path(root), rep)
    for p in rep.zero_files + rep.zero_manifests:
        try:
            p.unlink()
            res.removed_empty += 1
        except OSError as e:
            res.failed.append(f"{p.name}: {e}")
    if rep.zero_manifests:
        # the PSPURP game list must not point at folders that are no longer ours; the next sync takes them over
        # again in place (sync.pspurp_orphans), so no "<id>-2" copy is made
        sync.refresh_pspurp_index(lib, Path(root))
    return res
