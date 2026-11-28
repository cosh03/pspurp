"""Download and unpack the official free RTP packs into app data (``<app data>/rtp/<key>/``).

Only the vendor's own downloads are used (nothing is bundled with RPG Pocket - the RTP licence allows
redistribution only through the vendor's installers). The installers are *never run*: both English packs
are NSIS self-extractors, which the bundled 7-Zip opens like an archive. Each download is checked against
a pinned SHA-256; if the vendor replaces the file, the pack is refused with a plain message and the user
can still pick an RTP folder by hand (``Settings.rtp_dir``).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, Optional

from . import archives, paths
from .errors import RPGPocketError, ToolMissingError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import now_iso, rmtree_force
from .report import human_size
from .rtp import RTP_FOLDERS, is_2003, looks_like_rtp
from .version import APP_VERSION

VENDOR_PAGE = "https://www.rpgmakerweb.com/run-time-package"


class RtpDownloadError(RPGPocketError):
    """The pack couldn't be downloaded or didn't match what RPG Pocket expects."""


@dataclass(frozen=True)
class RtpPack:
    key: str                 # folder name under app data/rtp
    engine: str              # "2000" / "2003"
    language: str            # "en"
    label: str               # plain label for the UI
    url: str
    download_bytes: int      # size of the download (shown before the user agrees)
    sha256: str              # of the download
    installed_bytes: int     # rough size on disk after unpacking
    inner_name: str = ""     # file inside a zip download that is the real installer ("" = none)

    @property
    def download_label(self) -> str:
        return human_size(self.download_bytes)


# Verified 2026-11-28 from the vendor's "Run Time Package" page (assets.rpgmakerweb.com, Last-Modified
# 2026-09-01). Both are NSIS installers (the 2003 one inside a zip); 7-Zip lists and extracts them.
PACKS: dict[str, RtpPack] = {
    "2000-en": RtpPack(
        key="2000-en", engine="2000", language="en", label="RPG Maker 2000 standard files (English)",
        url="https://assets.rpgmakerweb.com/rpg2000_rtp_installer.exe", download_bytes=10_609_639,
        sha256="ec82b92da65ca6fdb2d3df25dfbcd7f2bb716e4fe63a079e8e5e396e91fa5e29", installed_bytes=15_200_000),
    "2003-en": RtpPack(
        key="2003-en", engine="2003", language="en", label="RPG Maker 2003 standard files (English)",
        url="https://assets.rpgmakerweb.com/rpg2003_rtp_installer.zip", download_bytes=13_268_108,
        sha256="ddd519b50a22a2a95beeb831d29f7d7d92ae6263f953491163b446b808b66863", installed_bytes=19_300_000,
        inner_name="rpg2003_rtp_installer.exe"),
}


def pack_for(kind: str) -> RtpPack:
    """The pack a game of this engine kind needs ("RPG Maker 2003" -> 2003-en)."""
    return PACKS["2003-en" if is_2003(kind) else "2000-en"]


def total_download_bytes(keys: Optional[list[str]] = None) -> int:
    return sum(PACKS[k].download_bytes for k in (keys or PACKS))


def packs_root() -> Path:
    return paths.app_data_dir() / "rtp"


def pack_dir(key: str) -> Path:
    return packs_root() / key


def downloads_dir() -> Path:
    return paths.app_cache_dir() / "rtp-downloads"


@dataclass
class InstalledPack:
    key: str
    label: str
    path: Path
    size_bytes: int
    file_count: int
    installed: str
    source_url: str = ""
    download_sha256: str = ""

    def to_manifest(self) -> dict:
        d = asdict(self)
        d["path"] = str(self.path)
        d["app_version"] = APP_VERSION
        return d


def _read_manifest(d: Path) -> Optional[InstalledPack]:
    try:
        m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        return InstalledPack(m["key"], m.get("label", m["key"]), d, int(m.get("size_bytes", 0)),
                             int(m.get("file_count", 0)), m.get("installed", ""), m.get("source_url", ""),
                             m.get("download_sha256", ""))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def installed_pack(key: str) -> Optional[InstalledPack]:
    d = pack_dir(key)
    if not d.is_dir() or not looks_like_rtp(d):
        return None
    return _read_manifest(d)


def installed_packs() -> list[InstalledPack]:
    return [p for p in (installed_pack(k) for k in PACKS) if p is not None]


def is_installed(key: str) -> bool:
    return installed_pack(key) is not None


def installed_dir(kind: str) -> Optional[Path]:
    """Folder of the installed pack for this engine kind, or None."""
    p = installed_pack(pack_for(kind).key)
    return p.path if p else None


def rtp_dir_for(kind: str, manual: Optional[Path] = None) -> Optional[Path]:
    """Where to take RTP files from for a game: the installed pack for its engine, else the folder the
    user picked by hand (if it still exists)."""
    d = installed_dir(kind)
    if d is not None:
        return d
    if manual and Path(manual).is_dir():
        return Path(manual)
    return None


def remove_pack(key: str) -> None:
    d = pack_dir(key)
    if d.is_dir():
        rmtree_force(d)


# ---------------------------------------------------------------- download
Fetch = Callable[[str, Path, Optional[ProgressFn], Optional[CancelToken]], None]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _default_fetch(url: str, dest: Path, progress: Optional[ProgressFn], cancel: Optional[CancelToken]) -> None:
    """Stream ``url`` into ``dest`` (through a .part file) with progress and cancel."""
    req = urllib.request.Request(url, headers={"User-Agent": f"RPGPocket/{APP_VERSION}", "Accept": "*/*"})
    part = dest.with_suffix(dest.suffix + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - fixed https URL
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            with open(part, "wb") as f:
                while True:
                    check(cancel)
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        frac = done / total if total else -1
                        progress(frac, f"Downloading… {human_size(done)} of {human_size(total or done)}")
        os.replace(part, dest)
    except (urllib.error.URLError, OSError, ValueError) as e:
        part.unlink(missing_ok=True)
        raise RtpDownloadError("The RPG Maker files couldn't be downloaded. Check your internet connection and "
                               "try again, or download the RTP yourself from rpgmakerweb.com and choose its "
                               "folder in Settings.") from e


def _download(pack: RtpPack, rep: Reporter, cancel: Optional[CancelToken], fetch: Fetch) -> Path:
    dest = downloads_dir() / Path(pack.url).name
    if dest.is_file() and _sha256(dest) == pack.sha256:
        rep(1.0, "Already downloaded.")
        return dest
    rep(0.0, f"Downloading {pack.label} ({pack.download_label})…")
    fetch(pack.url, dest, rep, cancel)
    check(cancel)
    got = _sha256(dest)
    if got != pack.sha256:
        dest.unlink(missing_ok=True)
        raise RtpDownloadError(f"The {pack.label} file on rpgmakerweb.com has changed since this version of RPG Pocket "
                               "was made, so it wasn't used. You can download the RTP yourself from "
                               f"{VENDOR_PAGE} and choose its folder in Settings; a future update will know the new file.")
    return dest


# ---------------------------------------------------------------- unpack
def _is_zip(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"PK\x03\x04"
    except OSError:
        return False


def _find_rtp_tree(root: Path) -> Optional[Path]:
    """The folder that holds CharSet/ChipSet/… anywhere under ``root``."""
    if looks_like_rtp(root):
        return root
    for dirpath, dirnames, _files in os.walk(root):
        dirnames.sort()
        for d in dirnames:
            p = Path(dirpath) / d
            if looks_like_rtp(p):
                return p
    return None


def _unpack(file: Path, dest: Path, rep: Reporter, cancel: Optional[CancelToken], inner_name: str = "") -> Path:
    """Unpack a download (zip and/or NSIS installer) without running anything; returns the RTP tree."""
    dest.mkdir(parents=True, exist_ok=True)
    if _is_zip(file):
        rep(0.0, "Unpacking…")
        archives._extract_zip(file, dest / "zip", rep.sub(0.0, 0.3), cancel)
        tree = _find_rtp_tree(dest / "zip")
        if tree is not None:
            return tree
        inner = None
        for p in sorted((dest / "zip").rglob("*")):
            if p.is_file() and (p.name.lower() == inner_name.lower() or (not inner_name and p.suffix.lower() == ".exe")):
                inner = p
                break
        if inner is None:
            raise RtpDownloadError("The downloaded RTP file didn't contain the installer RPG Pocket expected.")
        file = inner
    check(cancel)
    if not paths.find_7z():
        raise ToolMissingError("The 7-Zip helper is missing, so the RTP installer can't be unpacked. Install 7-Zip (7z) "
                               "or choose an RTP folder you installed yourself in Settings.")
    rep(0.3, "Unpacking the installer (it is never run)…")
    out = dest / "exe"
    if not archives._run_7z(file, out, cancel):
        raise RtpDownloadError("The RTP installer couldn't be unpacked. You can download the RTP yourself from "
                               f"{VENDOR_PAGE}, install it, and choose its folder in Settings.")
    tree = _find_rtp_tree(out)
    if tree is None:
        raise RtpDownloadError("The unpacked RTP installer had none of the usual folders (CharSet, ChipSet, Music…).")
    return tree


def _copy_rtp_folders(tree: Path, dest: Path, rep: Reporter, cancel: Optional[CancelToken]) -> tuple[int, int]:
    """Copy only the standard asset folders (no uninstaller, icons, installer plugins)."""
    wanted = {f.lower(): f for f in RTP_FOLDERS}
    dirs = [c for c in sorted(tree.iterdir()) if c.is_dir() and c.name.lower() in wanted]
    files = [p for d in dirs for p in sorted(d.iterdir()) if p.is_file() and not p.is_symlink()]
    size = 0
    for i, p in enumerate(files):
        check(cancel)
        if i % 25 == 0:
            rep(i / max(len(files), 1), "Putting the files in place…")
        target = dest / wanted[p.parent.name.lower()] / p.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, target)
        size += target.stat().st_size
    return len(files), size


# ---------------------------------------------------------------- install
def install_pack(key: str, progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
                 fetch: Optional[Fetch] = None, force: bool = False) -> InstalledPack:
    """Download + unpack a pack into app data. Already installed -> returns at once (unless ``force``)."""
    pack = PACKS[key]
    rep = Reporter(progress)
    if not force:
        have = installed_pack(key)
        if have is not None:
            rep(1.0, f"{pack.label}: already installed.")
            return have
    fetch = fetch or _default_fetch
    work = packs_root() / f".install-{uuid.uuid4().hex[:8]}"
    try:
        file = _download(pack, rep.sub(0.0, 0.6), cancel, fetch)
        check(cancel)
        tree = _unpack(file, work / "x", rep.sub(0.6, 0.85), cancel, pack.inner_name)
        check(cancel)
        staged = work / "pack"
        count, size = _copy_rtp_folders(tree, staged, rep.sub(0.85, 0.98), cancel)
        if count == 0:
            raise RtpDownloadError("The RTP pack came out empty, so it wasn't installed.")
        info = InstalledPack(key, pack.label, pack_dir(key), size, count, now_iso(), pack.url, pack.sha256)
        (staged / "manifest.json").write_text(json.dumps(info.to_manifest(), indent=2), encoding="utf-8")
        check(cancel)
        remove_pack(key)
        pack_dir(key).parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, pack_dir(key))
        rep(1.0, f"{pack.label} installed.")
        return info
    finally:
        if work.exists():
            rmtree_force(work)


def install_packs(keys: list[str], progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
                  fetch: Optional[Fetch] = None) -> list[InstalledPack]:
    """Install several packs one after another; progress spans all of them."""
    rep = Reporter(progress)
    out = []
    n = max(len(keys), 1)
    for i, k in enumerate(keys):
        out.append(install_pack(k, rep.sub(i / n, (i + 1) / n), cancel, fetch))
    return out


def pack_with(key: str, **changes) -> RtpPack:
    """A copy of a pack with some fields changed (tests point it at a fixture)."""
    return replace(PACKS[key], **changes)
