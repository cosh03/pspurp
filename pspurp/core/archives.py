"""Archive extraction: folder, .zip, .7z, .rar, .lzh, .tar(.gz/.bz2/.xz) and self-extracting .exe installers.

Self-extracting .exe files are NEVER run: we look inside them for an embedded zip / 7z / rar / lzh
payload and extract that. Paths are sanitised so nothing is written outside the target folder.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Optional

from . import lzh, names, paths
from .errors import ArchiveError, Cancelled
from .jobs import CancelToken, ProgressFn, Reporter, check

SIG_7Z = b"7z\xbc\xaf\x27\x1c"
SIG_RAR = b"Rar!\x1a\x07"
SIG_ZIP = b"PK\x03\x04"


class ArchiveKind(str, Enum):
    FOLDER = "folder"
    ZIP = "zip"
    SEVENZ = "7z"
    RAR = "rar"
    LZH = "lzh"
    EXE = "exe"
    TAR = "tar"


ARCHIVE_EXTS = {".zip": ArchiveKind.ZIP, ".7z": ArchiveKind.SEVENZ, ".rar": ArchiveKind.RAR,
                ".lzh": ArchiveKind.LZH, ".lha": ArchiveKind.LZH, ".exe": ArchiveKind.EXE,
                ".tar": ArchiveKind.TAR, ".tgz": ArchiveKind.TAR, ".tbz2": ArchiveKind.TAR, ".txz": ArchiveKind.TAR}
TAR_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz")


def archive_ext(path: Path) -> Optional[str]:
    """The archive extension of ``path`` (".tar.gz" for "x.tar.gz"), or None when it isn't one."""
    low = Path(path).name.lower()
    for suf in TAR_SUFFIXES:
        if low.endswith(suf):
            return suf
    suf = Path(low).suffix
    return suf if suf in ARCHIVE_EXTS else None


def _is_tar(path: Path, head: bytes) -> bool:
    compressed = head.startswith((b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00"))
    if not (compressed or head[257:262] == b"ustar"):
        return False
    try:
        return tarfile.is_tarfile(path)
    except (OSError, EOFError, tarfile.TarError):
        return False


def sniff(path: Path) -> Optional[ArchiveKind]:
    """Identify an archive by its content (falls back to the extension)."""
    path = Path(path)
    if path.is_dir():
        return ArchiveKind.FOLDER
    try:
        with open(path, "rb") as f:
            head = f.read(512)
    except OSError:
        return None
    if head.startswith(SIG_7Z):
        return ArchiveKind.SEVENZ
    if head.startswith(SIG_RAR):
        return ArchiveKind.RAR
    if head.startswith(SIG_ZIP) or head.startswith(b"PK\x05\x06"):
        return ArchiveKind.ZIP
    if lzh.looks_like_lzh_header(head):
        return ArchiveKind.LZH
    if head.startswith(b"MZ"):
        return ArchiveKind.EXE
    if _is_tar(path, head):
        return ArchiveKind.TAR
    ext = archive_ext(path)
    return ArchiveKind.TAR if ext in TAR_SUFFIXES else ARCHIVE_EXTS.get(ext)


def _safe_target(dest: Path, name: str) -> Optional[Path]:
    name = name.replace("\\", "/")
    parts = [p for p in PurePosixPath(name).parts if p not in ("", ".", "..", "/")]
    parts = [names.safe_file_part(p) for p in parts if not (len(p) == 2 and p[1] == ":")]
    if not parts:
        return None
    t = dest.joinpath(*parts)
    try:
        t.resolve().relative_to(dest.resolve())
    except ValueError:
        return None
    return t


def _looks_japanese(names: list[str]) -> bool:
    """cp932 decoding of legacy names that really are Japanese: kana, or two kanji in a row. Western cp437 names read
    as cp932 give lone kanji / half-width katakana between Latin letters ("f排r" for "för")."""
    for n in names:
        if any("\u3040" <= ch <= "\u30ff" for ch in n):
            return True
        if any("\u4e00" <= a <= "\u9fff" and "\u4e00" <= b <= "\u9fff" for a, b in zip(n, n[1:])):
            return True
    return False


def _zip_name_codec(infos: list[zipfile.ZipInfo]) -> str:
    """One encoding for all the names of an archive without the UTF-8 flag: UTF-8 when they all are, Shift-JIS
    (old Japanese zips) when they all decode and look Japanese, else cp437 (the zip default, Western tools)."""
    raws = [i.filename.encode("cp437", errors="replace") for i in infos if not i.flag_bits & 0x800]
    raws = [r for r in raws if any(b >= 0x80 for b in r)]
    if not raws:
        return "cp437"
    for enc in ("utf-8", "cp932"):
        try:
            names = [r.decode(enc) for r in raws]
        except UnicodeDecodeError:
            continue
        if enc == "utf-8" or _looks_japanese(names):
            return enc
    return "cp437"


def _zip_name(info: zipfile.ZipInfo, codec: str = "cp437") -> str:
    if info.flag_bits & 0x800 or codec == "cp437":
        return info.filename
    try:
        return info.filename.encode("cp437", errors="strict").decode(codec)
    except (UnicodeEncodeError, UnicodeDecodeError):
        return info.filename


def _extract_zip(src, dest: Path, rep: Reporter, cancel: Optional[CancelToken]) -> None:
    try:
        zf = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as e:
        raise ArchiveError("This zip file is damaged or not a zip file.") from e
    with zf:
        infos = zf.infolist()
        codec = _zip_name_codec(infos)
        for i, info in enumerate(infos):
            check(cancel)
            rep(i / max(len(infos), 1), "Unpacking files…")
            target = _safe_target(dest, _zip_name(info, codec))
            if target is None:
                continue
            # a Windows-made zip may write folders as "src\\assets\\" (backslashes), which is_dir() misses
            if info.is_dir() or (info.filename.endswith("\\") and info.file_size == 0):
                target.mkdir(parents=True, exist_ok=True)
                continue
            if info.flag_bits & 0x1:
                raise ArchiveError("This archive is password-protected, so PSPURP can't open it.")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with zf.open(info) as s, open(target, "wb") as d:
                    shutil.copyfileobj(s, d, 1 << 20)
            except (zipfile.BadZipFile, NotImplementedError, OSError) as e:
                raise ArchiveError(f"Could not unpack “{info.filename}” from the zip file.") from e


def _extract_tar(src: Path, dest: Path, rep: Reporter, cancel: Optional[CancelToken]) -> None:
    """Streams the members in order; links, devices and anything aiming outside ``dest`` are skipped."""
    size = max(Path(src).stat().st_size, 1)
    data_filter = getattr(tarfile, "data_filter", None)
    try:
        with open(src, "rb") as raw, tarfile.open(fileobj=raw, mode="r|*") as tf:
            for m in tf:
                check(cancel)
                rep(raw.tell() / size, "Unpacking files…")
                if data_filter is not None:
                    try:
                        m = data_filter(m, str(dest))
                    except tarfile.FilterError:
                        continue
                if not (m.isdir() or m.isreg()):
                    continue    # symlinks, hard links, devices, fifos
                target = _safe_target(dest, m.name)
                if target is None:
                    continue
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                s = tf.extractfile(m)
                if s is None:
                    continue
                with s, open(target, "wb") as d:
                    shutil.copyfileobj(s, d, 1 << 20)
    except (tarfile.TarError, EOFError, OSError) as e:
        raise ArchiveError("This .tar file is damaged or not a .tar file.") from e


def _run_7z(src: Path, dest: Path, cancel: Optional[CancelToken]) -> bool:
    exe = paths.find_7z()
    if not exe:
        return False
    dest.mkdir(parents=True, exist_ok=True)
    # Only the bundled official 7-Zip runs (paths.find_7z): it refuses links that point outside dest unless
    # -snld is given (we don't), and _remove_links below drops the links left inside. -p-: no password prompt.
    cmd = [exe, "x", "-y", "-p-", "-bd", "-o" + str(dest), str(src)]
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    while True:
        try:
            rc = proc.wait(timeout=0.3)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.cancelled:
                proc.kill()
                proc.wait()
                raise Cancelled()
    _remove_links(dest)
    return rc == 0


def _remove_links(dest: Path) -> None:
    for root, dirs, files in os.walk(dest):
        for n in dirs + files:
            p = Path(root) / n
            if p.is_symlink():
                p.unlink()


def _extract_7z(src: Path, dest: Path, rep: Reporter, cancel) -> None:
    rep(-1, "Unpacking files…")
    err: Optional[Exception] = None
    try:
        import py7zr
        with py7zr.SevenZipFile(src, "r") as z:
            if z.needs_password():
                raise ArchiveError("This archive is password-protected, so PSPURP can't open it.")
            z.extractall(path=dest)
        _remove_links(dest)
        return
    except ArchiveError:
        raise
    except Exception as e:  # unsupported filter (BCJ2…) etc: fall back to the 7z tool
        err = e
    check(cancel)
    if _run_7z(src, dest, cancel):
        return
    if not paths.find_7z():
        raise ArchiveError("This 7z file needs the 7-Zip helper to unpack. " + paths.SEVEN_ZIP_MISSING) from err
    raise ArchiveError("This 7z file could not be unpacked. It may be damaged.") from err


def _extract_rar(src: Path, dest: Path, rep: Reporter, cancel) -> None:
    rep(-1, "Unpacking files…")
    try:
        import rarfile
        tool = paths.find_tool("unrar")
        if tool:
            rarfile.UNRAR_TOOL = tool
        with rarfile.RarFile(str(src)) as rf:
            if rf.needs_password():
                raise ArchiveError("This archive is password-protected, so PSPURP can't open it.")
            infos = rf.infolist()
            for i, info in enumerate(infos):
                check(cancel)
                rep(i / max(len(infos), 1), "Unpacking files…")
                target = _safe_target(dest, info.filename)
                if target is None:
                    continue
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with rf.open(info) as s, open(target, "wb") as d:
                    shutil.copyfileobj(s, d, 1 << 20)
        return
    except ArchiveError:
        raise
    except Cancelled:
        raise
    except Exception:
        pass
    if _run_7z(src, dest, cancel):
        return
    if not paths.find_7z():
        raise ArchiveError("This RAR file needs the 7-Zip helper to unpack. " + paths.SEVEN_ZIP_MISSING)
    raise ArchiveError("This RAR file could not be unpacked. It may be damaged.")


def _extract_lzh(src: Path, dest: Path, rep: Reporter, cancel, start: int = 0) -> None:
    if start == 0 and _run_7z(src, dest, cancel):
        return

    def on_member(i: int, n: int, name: str) -> None:
        check(cancel)
        rep(i / max(n, 1), "Unpacking files…")
    try:
        lzh.extract(src, dest, start, on_member)
    except (lzh.LzhError, OSError, IndexError, ValueError) as e:
        raise ArchiveError("This LZH file could not be unpacked. It may be damaged.") from e


def _find_all(path: Path, sig: bytes, limit: int = 8) -> list[int]:
    out = []
    with open(path, "rb") as f:
        data = f.read()
    i = data.find(sig, 1)
    while i != -1 and len(out) < limit:
        out.append(i)
        i = data.find(sig, i + 1)
    return out


def _lzh_offsets(path: Path, limit: int = 4) -> list[int]:
    with open(path, "rb") as f:
        data = f.read()
    out = []
    for m in (b"-lh5-", b"-lh6-", b"-lh7-", b"-lh0-", b"-lhd-"):
        i = data.find(m)
        while i != -1:
            start = i - 2
            if start >= 0 and lzh.looks_like_lzh_header(data, start):
                out.append(start)
                break
            i = data.find(m, i + 1)
    return sorted(out)[:limit]


def _has_files(d: Path) -> bool:
    return d.is_dir() and any(p.is_file() for p in d.rglob("*"))


def _extract_exe(src: Path, dest: Path, rep: Reporter, cancel) -> None:
    """Look inside an installer for an archive payload. The .exe is never executed."""
    rep(-1, "Looking inside the installer…")
    # 1) zip self-extractor: zipfile finds the central directory at the end of the file
    if zipfile.is_zipfile(src):
        try:
            _extract_zip(src, dest, rep, cancel)
            if _has_files(dest):
                return
        except ArchiveError:
            pass
    tmpdir = Path(tempfile.mkdtemp(prefix="pspurp-sfx-", dir=dest.parent))
    try:
        for sig, kind in ((SIG_7Z, ArchiveKind.SEVENZ), (SIG_RAR, ArchiveKind.RAR)):
            for off in _find_all(src, sig):
                check(cancel)
                part = tmpdir / f"payload{off}.{kind.value}"
                with open(src, "rb") as f, open(part, "wb") as o:
                    f.seek(off)
                    shutil.copyfileobj(f, o, 1 << 20)
                try:
                    (_extract_7z if kind == ArchiveKind.SEVENZ else _extract_rar)(part, dest, rep, cancel)
                    if _has_files(dest):
                        return
                except ArchiveError:
                    pass
                finally:
                    part.unlink(missing_ok=True)
        for off in _lzh_offsets(src):
            try:
                _extract_lzh(src, dest, rep, cancel, start=off)
                if _has_files(dest):
                    return
            except ArchiveError:
                pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    # 2) last resort: 7-Zip understands many installer formats (NSIS, some SFX) without running them
    if _run_7z(src, dest, cancel) and _has_files(dest):
        return
    raise ArchiveError(
        "PSPURP couldn't find the game inside this .exe file. If it is an installer, "
        "install the game normally on a PC and then add the installed game folder instead."
    )


def extract(src: Path, dest: Path, progress: Optional[ProgressFn] = None,
            cancel: Optional[CancelToken] = None) -> Path:
    """Extract ``src`` (archive or folder) into ``dest``. Returns ``dest`` (or ``src`` for folders)."""
    src, dest = Path(src), Path(dest)
    rep = Reporter(progress)
    kind = sniff(src)
    if kind == ArchiveKind.FOLDER:
        return src
    if kind is None:
        raise ArchiveError("PSPURP can't open this kind of file. Use a game folder or a .zip, .7z, .rar, .lzh, .tar.gz or .exe file.")
    dest.mkdir(parents=True, exist_ok=True)
    fn = {ArchiveKind.ZIP: _extract_zip, ArchiveKind.SEVENZ: _extract_7z, ArchiveKind.RAR: _extract_rar,
          ArchiveKind.LZH: _extract_lzh, ArchiveKind.EXE: _extract_exe, ArchiveKind.TAR: _extract_tar}[kind]
    fn(src, dest, rep, cancel)
    rep(1.0, "Unpacked.")
    return dest


def nested_archives(folder: Path) -> list[Path]:
    """Archives inside an extracted tree (installer payloads etc.), excluding the RPG Maker runtime."""
    out = []
    for p in Path(folder).rglob("*"):
        # a tarball named only by its compression ("PIG.bz2" in a Ren'Py Linux zip) counts when its content is a tar
        if p.is_file() and (archive_ext(p) or p.suffix.lower() in (".gz", ".bz2", ".xz") and sniff(p) == ArchiveKind.TAR) \
                and p.name.lower() != "rpg_rt.exe":
            if p.suffix.lower() == ".exe" and p.stat().st_size < 64 * 1024:
                continue
            out.append(p)
    return sorted(out, key=lambda p: (p.suffix.lower() == ".exe", len(p.parts)))
