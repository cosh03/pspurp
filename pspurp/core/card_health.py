"""Memory stick health: spot file-system damage on the card and repair it (fsck.vfat on Linux, chkdsk on Windows).

Detection is read-only and best effort (no root): the mount went read-only, the kernel logged FAT errors for
the device since it was plugged in, the FAT dirty bit (only when the device is readable and not mounted),
game files that can't be read, game files emptied to 0 bytes while the library copy has data, and *lost space*:
the file system counts more space as used than all the files on it take (orphaned FAT clusters or a wrong free
count, e.g. after an unplug mid-write; ``fsck.vfat -n`` would say "Reclaimed N unused clusters", but needs root).
A repair only ever starts from the user's click.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import card as cardmod
from . import card_names, sync
from .errors import CardError
from .report import plural

CAUSES = ("This usually happens when the memory stick was unplugged (or USB mode was left) without Eject, "
          "or the PSP was switched off while it was writing.")
DONT_UNPLUG = "Don't unplug the cable, take out the card or exit USB mode on the PSP during the repair."

LOST_MIN = 8 << 20                      # less lost space than this is directory slack / rounding: not reported
FAT_TYPES = {"vfat", "msdos", "fat", "fat12", "fat16", "fat32", "exfat", "fuseblk-fat"}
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
    lost_bytes: Optional[int] = None                           # used space no file accounts for (None: not measured)
    fsck_issues: list[str] = field(default_factory=list)       # fsck.fat -n findings (read-only check), if it ran
    space_drop: int = 0            # free space gone since the last sync that no file explains (link connect)
    foreign_names: list = field(default_factory=list)  # card_names.NameFix: names PSP programs can't open (USB)

    @property
    def lost(self) -> bool:
        """Space the file system counts as used that no file takes (orphaned clusters / wrong free count)."""
        return (self.lost_bytes or 0) > LOST_MIN

    @property
    def lost_mb(self) -> int:
        return int(round((self.lost_bytes or 0) / (1 << 20)))

    @property
    def unclean_only(self) -> list[str]:
        """Kernel lines that only say the card wasn't unmounted cleanly (the FAT "dirty" flag): not damage."""
        return [l for l in self.kernel_errors if "not properly unmounted" in l]

    @property
    def real_errors(self) -> bool:
        """Actual damage: read-only switch, FAT/I-O errors, unreadable or emptied files."""
        other = [l for l in self.kernel_errors if "not properly unmounted" not in l]
        return bool(self.read_only or other or self.unreadable or self.zero_files or self.zero_manifests or self.lost
                    or self.fsck_issues)

    @property
    def file_problems(self) -> list[Path]:
        """Game files to put back (missing, emptied, unreadable): a sync repairs them, no file-system repair."""
        return list(self.missing) + list(self.zero_files) + list(self.zero_manifests) + list(self.unreadable)

    @property
    def fs_problems(self) -> bool:
        """File-system damage only the deep check can see / fsck can fix (USB drive mode)."""
        other = [l for l in self.kernel_errors if "not properly unmounted" not in l]
        return bool(self.read_only or other or self.dirty or self.unclean_only or self.lost or self.fsck_issues)

    @property
    def has_errors(self) -> bool:
        return self.real_errors or bool(self.dirty or self.unclean_only)

    def reasons(self) -> list[str]:
        out = []
        if self.read_only:
            out.append("The computer switched the memory stick to read-only, so nothing can be written to it.")
        errs = [l for l in self.kernel_errors if "not properly unmounted" not in l]
        if errs:
            out.append(f"The computer reported {plural(len(errs), 'file system error')} on it.")
        if self.lost:
            out.append(f"About {self.lost_mb} MB of the memory stick is lost (not used by any file).")
        if self.fsck_issues:
            out.append(f"The read-only FAT check found {plural(len(self.fsck_issues), 'problem')}: "
                       + "; ".join(self.fsck_issues[:3]) + ("…" if len(self.fsck_issues) > 3 else "") + ".")
        if self.dirty or self.unclean_only:
            out.append("It wasn't removed cleanly the last time it was used.")
        if self.unreadable:
            out.append(f"{plural(len(self.unreadable), 'file')} can't be read.")
        if self.zero_files or self.zero_manifests:
            n = len(self.zero_files) + len(self.zero_manifests)
            out.append(f"{plural(n, 'game file')} {'was' if n == 1 else 'were'} emptied (0 bytes).")
        if self.missing:
            out.append(f"{plural(len(self.missing), 'game file')} {'is' if len(self.missing) == 1 else 'are'} missing.")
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
        text = f"The memory stick was repaired ({plural(len(issues), 'problem')} fixed)." if issues else \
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


# fsck.fat -n lines that are not damage: the PSP's FAT driver never updates the FAT32 FSINFO free count, so
# "Free cluster summary wrong" shows after every PSP write; the rest are banners / fsck's own narration.
_FSCK_BENIGN = re.compile(r"^(fsck\.(v)?fat|dosfsck|Checking|Starting check|Leaving file ?system unchanged|"
                          r"Free cluster summary (wrong|uninitialized)|Auto-correcting|\s*Auto-setting|"
                          r"Reclaimed \d+ unused|\*+|(.*: )?\d+ files, \d+/\d+ clusters)", re.I)
_RECLAIM = re.compile(r"Reclaimed (\d+) unused clusters? \((\d+) bytes\)", re.I)


@dataclass
class FsckCheck:
    ok: bool                                   # the check ran to the end
    lost_bytes: int = 0                        # orphaned cluster chains ("Reclaimed N unused clusters (B bytes)")
    issues: list[str] = field(default_factory=list)   # real findings (FSINFO free count noise left out)
    output: str = ""


def parse_fsck_check(returncode: int, output: str) -> FsckCheck:
    """``fsck.fat -n`` (read-only): 0 = clean, 1 = would fix something, else it couldn't check (no access...).
    A wrong FSINFO free count alone counts as clean (see _FSCK_BENIGN)."""
    if returncode not in (0, 1):
        return FsckCheck(False, output=output.strip())
    lost = sum(int(m.group(2)) for m in _RECLAIM.finditer(output))
    issues: list[str] = []
    for ln in output.splitlines():
        s = ln.strip()
        if not s or _FSCK_BENIGN.match(s) or s.startswith(("1)", "2)", "3)", "4)", "[")):
            continue
        if s.lower().startswith(("there are differences between boot sector and its backup",
                                 "not automatically fixing", "this is mostly harmless")):
            continue            # PSP-formatted sticks: backup boot sector differs, harmless
        if s not in issues:
            issues.append(s.rstrip("."))
    return FsckCheck(True, lost, issues, output.strip())



def fsck_readonly(device: str, run: Callable = None, timeout: int = 180) -> Optional[FsckCheck]:
    """Read-only FAT check without root: only when this user can read the block device (disk group, udev ACL).
    None = not possible here (no fsck.fat, no read access, not Linux); the statvfs lost-space count still runs."""
    fsck = _fsck()
    if sys.platform != "linux" or not device or not fsck or not os.access(device, os.R_OK):
        return None
    import subprocess
    try:
        if run is None:
            r = subprocess.run([fsck, "-n", device], capture_output=True, text=True, timeout=timeout,
                               env={**os.environ, "LC_ALL": "C"})
        else:
            r = run([fsck, "-n", device], timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    chk = parse_fsck_check(r.returncode, (r.stdout or "") + (r.stderr or ""))
    return chk if chk.ok else None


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


def round_up(size: int, cluster: int) -> int:
    return -(-max(0, int(size)) // cluster) * cluster if cluster > 0 else max(0, int(size))


def allocated_bytes(entries: Iterable[tuple[int, bool]], cluster: int) -> int:
    """Space the files and folders take on a FAT stick: each file's size rounded up to whole clusters (an empty file
    takes none), each folder at least one cluster (FAT reports a folder's allocated size, or 0). The root folder
    is not in ``entries``."""
    total = 0
    for size, is_dir in entries:
        total += max(round_up(size, cluster), cluster) if is_dir else round_up(size, cluster)
    return total


def lost_space(used: int, allocated: int) -> int:
    """Used space (from the file system's free count) that no file accounts for."""
    return max(0, int(used) - int(allocated))


def _walk_entries(root: Path) -> Optional[list[tuple[int, bool]]]:
    """(size, is_dir) for everything under root (root excluded); None when part of it can't be read."""
    out: list[tuple[int, bool]] = []
    stack = [Path(root)]
    try:
        while stack:
            d = stack.pop()
            with os.scandir(d) as it:
                for e in it:
                    st = e.stat(follow_symlinks=False)
                    if e.is_dir(follow_symlinks=False):
                        out.append((st.st_size, True))
                        stack.append(Path(e.path))
                    else:
                        out.append((st.st_size, False))
    except OSError:
        return None
    return out


def _fs_type(root: Path) -> str:
    if sys.platform == "win32":
        import ctypes
        buf = ctypes.create_unicode_buffer(64)
        drive = str(root)[:3] if re.match(r"^[A-Za-z]:", str(root)) else str(root)
        if ctypes.windll.kernel32.GetVolumeInformationW(drive if drive.endswith("\\") else drive + "\\",
                                                        None, 0, None, None, None, buf, 64):
            return buf.value.lower()
        return ""
    try:
        r = cardmod._run_quiet(["findmnt", "-n", "-o", "FSTYPE", "--target", str(root)], 10)
        return r.stdout.strip().lower() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001 - no findmnt (macOS): don't guess
        return ""


def _space_usage(root: Path) -> Optional[tuple[int, int]]:
    """(used bytes, cluster size) of the FAT file system mounted at root; None when it isn't FAT or can't be read."""
    if _fs_type(root) not in FAT_TYPES:
        return None
    if sys.platform == "win32":
        import ctypes
        spc, bps, free_c, total_c = (ctypes.c_ulong() for _ in range(4))
        drive = str(root)[:3]
        if not ctypes.windll.kernel32.GetDiskFreeSpaceW(drive, ctypes.byref(spc), ctypes.byref(bps),
                                                        ctypes.byref(free_c), ctypes.byref(total_c)):
            return None
        cl = spc.value * bps.value
        return (total_c.value - free_c.value) * cl, cl
    try:
        st = os.statvfs(root)
    except OSError:
        return None
    cl = st.f_frsize or st.f_bsize
    return (st.f_blocks - st.f_bfree) * cl, cl


def measure_lost(root: Path) -> Optional[int]:
    """USB drive mode: bytes the stick counts as used that no file takes (None: not a FAT mount / unreadable)."""
    usage = _space_usage(root)
    if usage is None:
        return None
    entries = _walk_entries(root)
    if entries is None:
        return None
    used, cl = usage
    return lost_space(used, allocated_bytes(entries, cl))


def measure_lost_link(fs) -> Optional[int]:
    """Over pspurp-link: the PSP's statfs (free, total, cluster) against a listing of the whole card."""
    stat = getattr(fs, "statfs", None)
    if stat is None:
        return None
    try:
        free, total, cl = stat()
        top = fs.manifest("", recursive=False)          # the root folder, then each top folder on its own
        listing = dict(top)
        for rel, v in top.items():
            if v.is_dir:
                listing.update(fs.manifest(rel))
    except Exception:  # noqa: BLE001 - old link engine / link gone: not measured
        return None
    if not total or not cl or not listing:
        return None
    return lost_space(int(total) - int(free), allocated_bytes(((v.size, v.is_dir) for v in listing.values()), int(cl)))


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
            p = card_names.on_stick(cg.path, rel)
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


def file_check(lib, root: Path, fs=None) -> HealthReport:
    """The file-level part (works on the shadow card over the link): missing, emptied, unreadable game files; with
    the link's ``fs`` also the lost-space comparison (the PSP's own numbers)."""
    rep = HealthReport(Path(root), fs_checked=False)
    _game_file_damage(lib, Path(root), rep)
    if fs is not None:
        rep.lost_bytes = measure_lost_link(fs)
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
    with contextlib.suppress(OSError):
        rep.foreign_names = card_names.scan(root)
    rep.lost_bytes = measure_lost(root)
    if rep.device:
        # fsck reads the raw device: write this card's pending data out first, or clusters of files still in the
        # page cache look orphaned / free-count mismatched (a false "lost space" and Repair banner)
        with contextlib.suppress(OSError, AttributeError):
            cardmod._sync_card(root, "fat check")
        chk = fsck_readonly(rep.device)
        if chk is not None:
            rep.fsck_issues = chk.issues
            if chk.lost_bytes:
                rep.lost_bytes = max(rep.lost_bytes or 0, chk.lost_bytes)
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


def referenced_paths(root: Path) -> set[Path]:
    """Every file a card manifest (pspurp.json) lists, resolved: what a sync or the launcher still points at."""
    out: set[Path] = set()
    try:
        for cg in sync.scan_card(Path(root)):
            for rel in (cg.manifest.get("files") or {}):
                try:
                    out.add(card_names.on_stick(cg.path, rel).resolve())
                except (OSError, RuntimeError):
                    pass
    except OSError:
        pass
    return out


def unreferenced_rec_files(root: Path) -> list[Path]:
    """FSCK*.REC files in the card root no card manifest points at (deleting them is safe)."""
    refs = referenced_paths(root)
    out = []
    for p in leftover_recovery_files(root):
        if not (p.is_file() and re.fullmatch(r"FSCK\d*\.REC", p.name, re.I)):
            continue
        try:
            if p.resolve() in refs:
                continue
        except (OSError, RuntimeError):
            continue
        out.append(p)
    return out


def delete_fsck_rec_files(root: Path) -> int:
    """fsck.vfat's FSCK0000.REC files hold orphaned clusters nothing points to any more: junk, deleted without
    asking so the space really comes back (only those no card manifest references). Returns how many went."""
    n = 0
    for p in unreferenced_rec_files(root):
        try:
            p.unlink()
            n += 1
        except OSError:
            pass
    return n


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
        refs = referenced_paths(root)
        for p in leftover_recovery_files(root):
            if p.is_file() and p.resolve() in refs:
                continue                    # a card manifest lists it: not fsck's junk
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
