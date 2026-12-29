"""Space files really take on the PSP's FAT memory stick.

FAT hands out whole clusters: a 1-byte file takes one (32 KB on a PSP-formatted stick), a folder takes at least
one and grows by whole clusters as its entries (32 bytes each, plus one more per 13 characters of a long name)
fill them. A sync plan that counts plain file sizes runs low by about half a cluster per file: thousands of small
files are tens of MB (Street 12-20: planned 71 MB spare, the stick filled mid-sync)."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterable, Optional

DEFAULT_CLUSTER = 32 << 10      # what the PSP formats sticks with; also pspurp-link's fallback
ENTRY = 32                      # one FAT directory entry
FAT_TYPES = ("vfat", "fat", "msdos", "fat32", "fat16", "fat12", "exfat")

# The shadow card (a folder on this computer standing in for the stick): the stick's cluster size, set while sync
# code runs against it (shadow.capture). {str(root): cluster}
CLUSTER_OVERRIDES: dict[str, int] = {}
_MOUNTED: dict[tuple, int] = {}


def round_up(size: int, cluster: int) -> int:
    """``size`` in whole clusters (0 stays 0: an empty file takes none)."""
    size = max(0, int(size or 0))
    return -(-size // cluster) * cluster if cluster > 1 else size


def entry_bytes(name: str) -> int:
    """Directory space one entry takes: its 8.3 entry plus the long-name entries (13 UTF-16 units each)."""
    units = len(name.encode("utf-16-le")) // 2
    return ENTRY * (1 + -(-units // 13))


def cluster_size(card_root) -> int:
    """Allocation unit of the stick at ``card_root``: the shadow's (the PSP told it), else the mounted file
    system's; 1 (no rounding) for a folder that isn't on a FAT file system (a test folder)."""
    o = CLUSTER_OVERRIDES.get(str(Path(card_root)))
    if o:
        return int(o)
    return mounted_cluster(card_root) or 1


def mounted_cluster(root) -> Optional[int]:
    """Cluster size of the FAT / exFAT file system mounted at ``root``; None when it isn't one (or unknown)."""
    root = Path(root)
    try:
        key = (str(root), os.stat(root).st_dev)
    except OSError:
        return None
    if key in _MOUNTED:
        return _MOUNTED[key] or None
    cl = 0
    try:
        if sys.platform == "win32":
            import ctypes
            spc, bps, free_c, total_c = (ctypes.c_ulong() for _ in range(4))
            if ctypes.windll.kernel32.GetDiskFreeSpaceW(str(root)[:3], ctypes.byref(spc), ctypes.byref(bps),
                                                        ctypes.byref(free_c), ctypes.byref(total_c)):
                cl = spc.value * bps.value
        elif _fs_type(root) in FAT_TYPES:
            st = os.statvfs(root)
            cl = st.f_bsize or st.f_frsize      # FAT reports its cluster as the block size
    except (OSError, AttributeError, ValueError):
        cl = 0
    _MOUNTED[key] = cl
    return cl or None


def _fs_type(root: Path) -> str:
    if sys.platform.startswith("linux"):
        best, kind = "", ""
        try:
            with open("/proc/self/mounts", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    parts = ln.split()
                    if len(parts) < 3:
                        continue
                    mnt = parts[1].replace("\\040", " ")
                    r = str(root.resolve())
                    if (r == mnt or r.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best):
                        best, kind = mnt, parts[2].lower()
        except OSError:
            return ""
        return kind
    if sys.platform == "darwin":      # no mount table to read here: a stick is a volume under /Volumes
        return "msdos" if str(root.resolve()).startswith("/Volumes/") else ""
    return ""


def files_bytes(sizes: Iterable[int], cluster: int) -> int:
    """Space these files take (each rounded up to whole clusters)."""
    return sum(round_up(s, cluster) for s in sizes)


def new_entries_bytes(rels: Iterable[str], existing_dir, cluster: int, base: str = "") -> int:
    """Directory space ``rels`` (paths relative to a game folder, all of them new files) add: each folder that
    doesn't exist yet takes its entries (and "." / "..") rounded up to whole clusters, at least one; a folder that
    exists grows by its new entries (counted unrounded: its last cluster may still have room).
    ``existing_dir(rel_folder) -> bool`` tells whether a folder ("" = the game folder itself) is already there.
    0 off FAT (``cluster`` 1: a plain folder, no clusters to count)."""
    if cluster <= 1:
        return 0
    names: dict[str, set] = {}
    for rel in rels:
        parts = rel.split("/")
        for i in range(len(parts)):
            names.setdefault("/".join(parts[:i]), set()).add(parts[i])
    total = 0
    for folder, entries in names.items():
        size = sum(entry_bytes(n) for n in entries)
        if existing_dir(folder):
            total += size
        else:
            total += max(cluster, round_up(size + 2 * ENTRY, cluster))
    return total
