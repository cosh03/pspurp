"""The PSP's memory stick as a transport-neutral file system (no Qt).

The sync core (``shadow`` + ``pending``) never opens card paths itself: it asks a :class:`CardFS` for listings and
small files, and hands it batches of writes. Two backends:

* :class:`MountedCardFS` – the stick mounted on this computer (USB storage: the launcher's "Connect to PC" or the
  XMB's USB Connection).
* :class:`LinkCardFS` – the PSP connected through pspurp-link (the default): every call goes to a
  :class:`LinkTransport`, which ``psplink_transfer`` (fast batch transfer over the link) implements.

Paths are card-relative POSIX strings without a device ("PSP/GAME/PSPURP/games/abc/pspurp.json"); ``ms0:/`` paths
from the PSP are turned into these with :func:`card_rel`.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat as stat_mod
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Protocol, Union, runtime_checkable

from . import card_times, names
from .errors import Cancelled, PSPURPError

PART_SUFFIX = ".pspurp-part"
STAGING_DIR = "PSP/PSPURP/staging"      # old (cross-folder) staging place: removed when found
STAGE_TAG = ".pspurp-stage-"
OLD_TAG = ".pspurp-old-"
TRASH_TAG = ".pspurp-trash-"            # a removed folder renamed aside, its files freed later (trash_folder)


def staging_name(dest: str, tag: str = STAGE_TAG, items=None) -> str:
    """A sibling of ``dest`` (same parent folder): the PSP's FAT driver can't rename across folders (sceIoRename
    then renames in place under the new name and reports success). With ``items`` (PushItems) the name is the hash
    of exactly these files (path, size, sha): an install cut off half-way finds its staging folder again next time
    and sends only what is missing there; any other content gets another name."""
    import hashlib
    import uuid
    d = card_rel(dest)
    parent, _, name = d.rpartition("/")
    if items is not None:
        items = [it.resolved() for it in items]
        h = hashlib.sha1("\n".join(f"{it.rel}\0{it.size}\0{it.sha}" for it in sorted(items, key=lambda x: x.rel))
                         .encode("utf-8", "surrogateescape")).hexdigest()[:8]
    else:
        h = uuid.uuid4().hex[:6]
    return f"{parent + '/' if parent else ''}{name}{tag}{h}"


def is_staging(name: str) -> bool:
    """A staging / moved-aside / trashed folder of an install or a removal (never a game)."""
    return STAGE_TAG in name or OLD_TAG in name or TRASH_TAG in name


def in_trash(rel: str) -> bool:
    """``rel`` is a trashed folder or inside one (not part of the card's content: hidden from listings)."""
    return TRASH_TAG in rel


def trash_folder(fs, rel: str) -> str:
    """Remove a whole folder at the cost of one rename: it becomes a hidden sibling (``<name>.pspurp-trash-<id>``;
    the PSP can't rename across folders) whose files :func:`reclaim_step` frees later. Returns the trash rel."""
    t = card_rel(staging_name(rel, TRASH_TAG))
    fs.rename(card_rel(rel), t)
    return t


def reclaim_step(fs, rel: str, max_files: int = 64) -> bool:
    """One step of freeing a trashed folder: up to ``max_files`` of its files deleted (one pipelined batch, a few
    seconds on the PSP), its folders once empty. True once the folder is gone, False: more to do. Raises
    :class:`ReclaimStuck` when the step freed nothing (every file it tried failed, or the empty folder stays)."""
    listing = fs.manifest(rel)          # (gone: empty; a folder that can't be read raises: nothing is deleted then)
    files = sorted(r for r, fi in listing.items() if not fi.is_dir)
    if files:
        batch = files[:max_files]
        r = fs.delete_batch(batch)
        if r.failed and len(r.failed) >= len(batch):
            why = next(iter(r.failed.values()), "")
            raise ReclaimStuck(f"“{card_rel(rel)}”: {len(r.failed)} file(s) can't be deleted ({why})")
        if len(files) > max_files or r.failed:
            return False
    dirs = sorted((r for r, fi in listing.items() if fi.is_dir), key=lambda r: r.count("/"), reverse=True)
    fs.rmdirs(dirs + [card_rel(rel)])
    if fs.stat(rel) is None:
        return True
    if not files:
        raise ReclaimStuck(f"“{card_rel(rel)}” stays on the PSP after deleting its folders")
    return False


def same_parent(a: str, b: str) -> bool:
    return card_rel(a).rpartition("/")[0].lower() == card_rel(b).rpartition("/")[0].lower()


class CardFSError(PSPURPError):
    pass


class CardFSNotFound(CardFSError):
    """The file isn't on the card. Every other failure to read it is a plain :class:`CardFSError`: the file may well
    be there, so nothing may be written in its place."""


NOT_THERE = (FileNotFoundError, NotADirectoryError)      # the only OSErrors that mean "not on the card"


class ReclaimStuck(CardFSError):
    """A trashed folder's reclaim step freed nothing (files the PSP won't delete): retried later, then given up."""


def card_rel(path: str) -> str:
    """"ms0:/PSP/GAME/X/" / "/PSP/GAME/X" / "PSP\\GAME\\X" → "PSP/GAME/X"."""
    p = str(path).replace("\\", "/")
    if ":" in p.split("/", 1)[0]:
        p = p.split(":", 1)[1]
    return "/".join(s for s in p.split("/") if s and s != ".")


def ms0(rel: str) -> str:
    return "ms0:/" + card_rel(rel)


@dataclass(frozen=True)
class FileInfo:
    size: int
    mtime: float                 # seconds since the epoch (FAT: 2-second steps)
    is_dir: bool = False
    sha: str = ""                # SHA-256 when the backend knows it without reading the file ("" otherwise)


@dataclass
class PushItem:
    rel: str                                 # where it goes on the card
    src: Union[Path, bytes]                  # a local file or the bytes themselves
    size: int = -1
    sha: str = ""                            # SHA-256 of the content; checked after writing
    mtime: Optional[float] = None            # set on the card file when the backend can (saves keep their dates)
    force: bool = False                      # known to replace other content: never skipped as "already there"

    def data(self) -> bytes:
        return self.src if isinstance(self.src, (bytes, bytearray)) else Path(self.src).read_bytes()

    def resolved(self) -> "PushItem":
        """size + sha filled in (hashes the source when they are missing)."""
        if self.size >= 0 and self.sha:
            return self
        if isinstance(self.src, (bytes, bytearray)):
            return PushItem(self.rel, self.src, len(self.src), hashlib.sha256(self.src).hexdigest(), self.mtime,
                            self.force)
        h = hashlib.sha256()
        n = 0
        with open(self.src, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
                n += len(b)
        return PushItem(self.rel, self.src, n, h.hexdigest(), self.mtime, self.force)


@dataclass
class BatchResult:
    done: list[str] = field(default_factory=list)            # rels written / deleted
    failed: dict[str, str] = field(default_factory=dict)     # rel -> plain message
    cancelled: bool = False
    missing: set = field(default_factory=set)                # the failed rels the card says it doesn't have (pull)

    @property
    def ok(self) -> bool:
        return not self.failed and not self.cancelled

    @property
    def unread(self) -> dict[str, str]:
        """The failed files that are (or may be) on the card: a read error is never "not there"."""
        return {r: m for r, m in self.failed.items() if r not in self.missing}


ProgressBytes = Callable[[int], None]           # called with bytes just written
CancelCheck = Callable[[], bool]                # True: stop at the next file boundary


@runtime_checkable
class CardFS(Protocol):
    kind: str            # "usb-storage" | "link"
    label: str

    def manifest(self, prefix: str = "PSP") -> dict[str, FileInfo]: ...
    def stat(self, rel: str) -> Optional[FileInfo]: ...
    def read_bytes(self, rel: str) -> bytes: ...
    def pull(self, rels: Iterable[str], dest_root: Path) -> BatchResult: ...
    def push_batch(self, items: list[PushItem], on_bytes: Optional[ProgressBytes] = None,
                   cancelled: Optional[CancelCheck] = None) -> BatchResult: ...
    def delete_batch(self, rels: Iterable[str]) -> BatchResult: ...
    def mkdirs(self, rels: Iterable[str]) -> None: ...
    def rmdirs(self, rels: Iterable[str]) -> None: ...
    def rename(self, old: str, new: str) -> None: ...
    def copy(self, src: str, dst: str) -> None: ...
    def free_bytes(self) -> Optional[int]: ...
    def flush(self) -> None: ...


# ----------------------------------------------------------------------------------------------- mounted stick
def _flush_paced(path: Path) -> None:
    """At most every card.FLUSH_EVERY_S: the stick's FAT / directory writes (renames, mtimes, deletes) out of the
    page cache, so the PSP leaving USB storage mid-sync loses at most that much (card.flush_paced)."""
    from . import card as cardmod
    cardmod.flush_paced(path)


class MountedCardFS:
    """USB storage: plain file operations on the mounted stick (copy to a temporary name, fsync, rename, verify).

    Paths in and out are the names PSP programs use (UTF-8, like the link's); on the stick each part has the name
    the PSP's FAT driver gives it (names.fat_name: "café" is "cafﾃｩ"), so a file written here opens on the PSP and
    reads back here under the same name. Names a computer wrote as themselves (names.psp_name None) are left out of
    ``manifest`` and listed in ``foreign_names`` (repair: ``card_names``)."""
    kind = "usb-storage"

    def __init__(self, root: Path, label: str = "", psp_zone: Optional[int] = None) -> None:
        self.root = Path(root)
        self.label = label or self.root.name
        self.times = card_times.AS_IS         # every time in and out of a CardFS is UTC (card_times)
        self.foreign_names: list[str] = []    # last manifest: on-stick paths no PSP program can open by their name
        self._dev = self._root_dev()
        self.set_psp_zone(psp_zone)

    def _root_dev(self) -> Optional[int]:
        try:
            return os.stat(self.root).st_dev
        except OSError:
            return None

    def _check_there(self) -> None:
        """Before "it isn't on the card" is believed: is the stick itself still mounted? Pulled out, its folder is
        gone or empty (the computer's own empty folder is on another device)."""
        dev = self._root_dev()
        if dev is None or (self._dev is not None and dev != self._dev):
            raise CardFSError("The memory stick isn't connected any more.")

    @staticmethod
    def _unreadable(rel: str, e: OSError) -> CardFSError:
        return CardFSError(f"“{rel or 'The memory stick'}” couldn't be read from the memory stick "
                           f"({e.strerror or e}).")

    def set_psp_zone(self, psp_zone_s: Optional[int]) -> None:
        """The PSP's zone (seconds ahead of UTC; None: not known, taken to be this PC's)."""
        self.times = card_times.of_mount(self.root, psp_zone_s)

    # FAT is case-insensitive; the mount may show other case than our rel: resolve each part. Each part is first
    # turned into its on-stick name (names.fat_name); ``as_written``: a part not found that way may also be the
    # name as a computer wrote it ("café" itself), so deleting a game also takes such files.
    def _path(self, rel: str, create_parents: bool = False, as_written: bool = False) -> Path:
        cur = self.root
        parts = card_rel(rel).split("/") if rel else []
        for i, part in enumerate(parts):
            name = names.fat_name(part) or part
            nxt = self._child(cur, name)
            if as_written and name != part and not nxt.exists():
                alt = self._child(cur, part)
                if alt.exists():
                    nxt = alt
            if create_parents and i < len(parts) - 1:
                nxt.mkdir(exist_ok=True)
            cur = nxt
        return cur

    @staticmethod
    def _child(cur: Path, name: str) -> Path:
        nxt = cur / name
        try:
            os.stat(nxt)
            return nxt
        except NOT_THERE:       # (Path.exists() is False for a read error too; that one goes to the caller)
            pass
        try:
            hit = next((c for c in cur.iterdir() if c.name.lower() == name.lower()), None)
        except NOT_THERE:
            hit = None
        return nxt if hit is None else hit

    def manifest(self, prefix: str = "PSP", recursive: bool = True) -> dict[str, FileInfo]:
        """What is under ``prefix`` ({} when it isn't on the card). A folder or file that can't be read raises: left
        out, its games would count as gone from the card."""
        out: dict[str, FileInfo] = {}
        base = card_rel(prefix)
        try:
            top = self._path(prefix)
            top_is_dir = stat_mod.S_ISDIR(os.stat(top).st_mode)
        except NOT_THERE:
            top_is_dir = False
        except OSError as e:
            raise self._unreadable(base, e) from e
        if not top_is_dir:
            self._check_there()
            self.foreign_names = []
            return out
        stack = [(top, base)]
        foreign: list[str] = []
        while stack:
            d, rel = stack.pop()
            try:
                entries = list(os.scandir(d))
            except NOT_THERE:                 # deleted while we read
                continue
            except PermissionError as e:
                if base or not rel:
                    raise self._unreadable(rel, e) from e
                continue                      # Windows' own folders in the stick's root (System Volume Information)
            except OSError as e:
                raise self._unreadable(rel, e) from e
            for e in entries:
                name = names.psp_name(e.name)
                if name is None:      # written by a computer as itself: no PSP program opens it under that name
                    foreign.append(Path(e.path).relative_to(self.root).as_posix())
                    continue
                r = f"{rel}/{name}" if rel else name
                try:
                    st = e.stat(follow_symlinks=False)
                except NOT_THERE:
                    continue
                except OSError as err:
                    raise self._unreadable(r, err) from err
                if e.is_dir(follow_symlinks=False):
                    out[r] = FileInfo(0, self.times.utc(st.st_mtime), True)
                    if recursive:
                        stack.append((Path(e.path), r))
                elif e.is_file(follow_symlinks=False) and not e.name.endswith(PART_SUFFIX):
                    out[r] = FileInfo(st.st_size, self.times.utc(st.st_mtime))
        self._check_there()                   # pulled out half-way: the folders not read yet looked deleted
        self.foreign_names = sorted(foreign)
        return out

    def stat(self, rel: str) -> Optional[FileInfo]:
        """None: it isn't on the card. A read error raises."""
        try:
            st = self._path(rel).stat()
        except NOT_THERE:
            self._check_there()
            return None
        except OSError as e:
            raise self._unreadable(rel, e) from e
        is_dir = stat_mod.S_ISDIR(st.st_mode)
        return FileInfo(0 if is_dir else st.st_size, self.times.utc(st.st_mtime), is_dir)

    def read_bytes(self, rel: str) -> bytes:
        try:
            return self._path(rel).read_bytes()
        except NOT_THERE as e:
            self._check_there()
            raise CardFSNotFound(f"“{rel}” isn't on the memory stick.") from e
        except OSError as e:
            raise self._unreadable(rel, e) from e

    def pull(self, rels: Iterable[str], dest_root: Path) -> BatchResult:
        res = BatchResult()
        for rel in rels:
            dst = Path(dest_root) / card_rel(rel)
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(dst.name + PART_SUFFIX)
                src = self._path(rel)
                try:
                    os.stat(src)
                except NOT_THERE as e:
                    self._check_there()
                    res.failed[rel] = str(e)
                    res.missing.add(rel)
                    continue
                shutil.copy2(src, tmp)
                st = tmp.stat()
                if (t := self.times.utc(st.st_mtime)) != st.st_mtime:
                    os.utime(tmp, (st.st_atime, t))
                os.replace(tmp, dst)
                res.done.append(rel)
            except OSError as e:
                res.failed[rel] = str(e)
        return res

    def push_batch(self, items: list[PushItem], on_bytes: Optional[ProgressBytes] = None,
                   cancelled: Optional[CancelCheck] = None) -> BatchResult:
        res = BatchResult()
        for it in items:
            if cancelled is not None and cancelled():
                res.cancelled = True
                break
            try:
                self._push_one(it.resolved(), on_bytes)
                res.done.append(it.rel)
            except Cancelled:
                res.cancelled = True
                break
            except (OSError, CardFSError) as e:
                res.failed[it.rel] = str(e) if isinstance(e, CardFSError) else \
                    "Writing to the memory stick failed. Is it still connected and not write-protected?"
        return res

    def _push_one(self, it: PushItem, on_bytes: Optional[ProgressBytes]) -> None:
        if names.fat_rel(card_rel(it.rel)) is None:
            raise CardFSError(f"“{Path(it.rel).name}”: the PSP can't store this name (characters its memory stick "
                              "can't hold).")
        dst = self._path(it.rel, create_parents=True)
        tmp = dst.with_name(dst.name + PART_SUFFIX)
        h = hashlib.sha256()
        try:
            with open(tmp, "wb") as out:
                if isinstance(it.src, (bytes, bytearray)):
                    out.write(it.src)
                    h.update(it.src)
                    if on_bytes:
                        on_bytes(len(it.src))
                else:
                    with open(it.src, "rb") as f:
                        for b in iter(lambda: f.read(1 << 20), b""):
                            out.write(b)
                            h.update(b)
                            if on_bytes:
                                on_bytes(len(b))
                out.flush()
                os.fsync(out.fileno())
            if h.hexdigest() != it.sha:
                raise CardFSError(f"“{Path(it.rel).name}” changed on the PC while copying. Please try again.")
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if it.mtime is not None or self.times is not card_times.AS_IS:
            try:                              # (no date given: now, as the PSP would write it)
                t = self.times.shown(time.time() if it.mtime is None else it.mtime)
                os.utime(dst, (t, t))
            except OSError:
                pass
        if dst.stat().st_size != it.size:
            raise CardFSError(f"“{dst.name}” didn't copy correctly to the memory stick. "
                              "The memory stick may be full or damaged.")
        _flush_paced(dst.parent)

    def install_folder(self, dest: str, items: list[PushItem], replace: bool = False,
                       on_bytes: Optional[ProgressBytes] = None, cancelled: Optional[CancelCheck] = None) -> BatchResult:
        """A whole folder: written into a staging folder, then renamed into place in one step (``replace``: the old
        folder is renamed aside first and deleted after). Nothing of it is left behind on failure."""
        dest = card_rel(dest)
        stage = staging_name(dest)
        moved = [PushItem(f"{stage}/{it.rel[len(dest) + 1:]}", it.src, it.size, it.sha, it.mtime) for it in items]
        r = self.push_batch(moved, on_bytes, cancelled)
        res = BatchResult(cancelled=r.cancelled)
        if not r.ok:
            shutil.rmtree(self._path(stage), ignore_errors=True)
            res.failed = {it.rel: r.failed.get(m.rel, "not written") for it, m in zip(items, moved)
                          if m.rel not in r.done or m.rel in r.failed}
            return res
        try:
            old = None
            if replace and self._path(dest).exists():
                old = staging_name(dest, OLD_TAG)
                os.rename(self._path(dest), self._path(old, create_parents=True))
            os.rename(self._path(stage), self._path(dest, create_parents=True))
            if old:
                shutil.rmtree(self._path(old), ignore_errors=True)
        except OSError as e:
            shutil.rmtree(self._path(stage), ignore_errors=True)
            res.failed = {it.rel: f"couldn't be moved into place ({e})" for it in items}
            return res
        _flush_paced(self.root)
        res.done = [it.rel for it in items]
        return res

    def delete_batch(self, rels: Iterable[str]) -> BatchResult:
        res = BatchResult()
        for rel in rels:
            p = self._path(rel, as_written=True)
            try:
                if p.is_file():
                    p.unlink()
                    _flush_paced(p.parent)
                res.done.append(rel)
            except OSError as e:
                res.failed[rel] = str(e)
        return res

    def mkdirs(self, rels: Iterable[str]) -> None:
        for rel in sorted(rels, key=lambda r: r.count("/")):
            p = self._path(rel, create_parents=True)
            p.mkdir(exist_ok=True)
            _flush_paced(p)

    def rmdirs(self, rels: Iterable[str]) -> None:
        for rel in sorted(rels, key=lambda r: r.count("/"), reverse=True):
            try:
                self._path(rel, as_written=True).rmdir()
            except OSError:
                pass      # not empty (the PSP wrote something since): it stays
            _flush_paced(self.root)

    def rename(self, old: str, new: str) -> None:
        src, dst = self._path(old), self._path(new, create_parents=True)
        try:
            os.rename(src, dst)
        except OSError as e:
            raise CardFSError(f"“{Path(old).name}” couldn't be moved on the memory stick.") from e
        _flush_paced(dst.parent)

    def copy(self, src: str, dst: str) -> None:
        d = self._path(dst, create_parents=True)
        shutil.copyfile(self._path(src), d)
        _flush_paced(d.parent)

    def free_bytes(self) -> Optional[int]:
        try:
            return shutil.disk_usage(self.root).free
        except OSError:
            return None

    def cluster_size(self) -> Optional[int]:
        """The stick's allocation unit (None: not a FAT file system / unknown)."""
        from . import fat_space
        return fat_space.mounted_cluster(self.root)

    def flush(self) -> None:
        from . import card as cardmod
        cardmod._sync_card(self.root, "end of sync")


# ----------------------------------------------------------------------------------------------- pspurp-link
@runtime_checkable
class LinkTransport(Protocol):
    """What the sync core needs from pspurp-link's host side (``psplink_transfer``). Remote paths are ms0:/ paths.

    push_batch: every item is written to "<path>.pspurp-part", verified (size + SHA-256, computed on the PSP or read
    back) and renamed over "<path>"; a batch that stops part-way can be sent again and skips files already complete
    (resumable). mtime (seconds, or None) is set on the written file when given.
    manifest: {ms0 path: {"size": int, "mtime": float, "dir": bool, "sha": str?}} for everything under a folder.
    """
    def push_batch(self, items: list[tuple], on_bytes=None, cancelled=None) -> dict: ...
    def pull(self, paths: list[str], dest_dir: Path) -> dict: ...
    def delete_batch(self, paths: list[str]) -> dict: ...
    def manifest(self, path: str) -> dict: ...


_LINK_IO = {"manifest", "stat", "stat_many", "read_bytes", "pull", "push_batch", "delete_batch", "mkdirs", "rmdirs",
            "rename", "copy", "free_bytes", "flush", "install_folder", "install_folders", "get_clock", "set_clock",
            "statfs", "push_stream"}


def _force_kw(fn, force) -> dict:
    """``force=`` only for transports that take it (other / older transports compare as before)."""
    if not force:
        return {}
    import inspect
    try:
        return {"force": force} if "force" in inspect.signature(fn).parameters else {}
    except (TypeError, ValueError):
        return {}


class LinkCardFS:
    """The card through pspurp-link. ``transport`` is ``psplink_transfer``'s connection object (or a fake in tests);
    ``hello`` gives free space when the transport can't."""
    kind = "link"

    def __init__(self, transport, label: str = "PSP (link)", free: Optional[Callable[[], Optional[int]]] = None) -> None:
        import threading
        self.t = transport
        self.label = label
        self._free = free
        self.times = card_times.AS_IS  # the PSP's zone: its FAT times are local (set from the hello)
        self._io = threading.RLock()       # one link session: one caller at a time (worker vs. sync thread)
        self.foreign_names: list[str] = []  # last manifest: names no PSP program opens (names.link_unopenable)

    def set_psp_zone(self, psp_zone_s: Optional[int]) -> None:
        self.times = card_times.CardTimes(psp_zone_s)

    def __getattribute__(self, name):
        attr = object.__getattribute__(self, name)
        if name in _LINK_IO and callable(attr):
            lock = object.__getattribute__(self, "_io")

            def locked(*a, **kw):
                with lock:
                    return attr(*a, **kw)
            return locked
        return attr

    @staticmethod
    def _result(raw, rels: list[str]) -> BatchResult:
        """psplink_transfer results → BatchResult. Accepts {"done": [...], "failed": {...}, "cancelled": bool}
        with ms0:/ or card-relative paths, or None (= all done)."""
        res = BatchResult()
        if raw is None:
            res.done = list(rels)
            return res
        if not isinstance(raw, dict):
            raw = {"done": getattr(raw, "done", []), "failed": getattr(raw, "failed", {}),
                   "cancelled": getattr(raw, "cancelled", False)}
        res.done = [card_rel(p) for p in raw.get("done", [])]
        res.failed = {card_rel(p): str(m) for p, m in (raw.get("failed") or {}).items()}
        res.missing = {card_rel(p) for p in raw.get("missing") or ()}
        res.cancelled = bool(raw.get("cancelled"))
        return res

    def manifest(self, prefix: str = "PSP", recursive: bool = True) -> dict[str, FileInfo]:
        # the card's root: the link refuses "ms0:/" (path_ok wants 6+ chars), "ms0:/." lists it [PSP 2026-12-12]
        path = ms0(prefix) if card_rel(prefix) else "ms0:/."
        raw = (self.t.manifest(path) if recursive else self.t.manifest(path, recursive=False)) or {}
        out = {}
        foreign = []
        for p, v in raw.items():
            if isinstance(v, (list, tuple)):
                v = {"size": v[0], "mtime": v[1] if len(v) > 1 else 0, "dir": bool(v[2]) if len(v) > 2 else False}
            rel = card_rel(p)
            if not rel or rel.endswith(PART_SUFFIX):
                continue
            if names.link_unopenable(rel):    # a computer's name: it can't be read, written or deleted over the link
                foreign.append(rel)
                continue
            out[rel] = FileInfo(int(v.get("size", 0)), self.times.utc(float(v.get("mtime", 0))), bool(v.get("dir")),
                                str(v.get("sha", "")))
        self.foreign_names = sorted(foreign)
        return out

    def stat(self, rel: str) -> Optional[FileInfo]:
        parent = card_rel(rel).rsplit("/", 1)[0] if "/" in card_rel(rel) else ""
        stat = getattr(self.t, "stat", None)
        if stat is not None:
            v = stat(ms0(rel))
            if v is None:
                return None
            return FileInfo(int(v.get("size", 0)), self.times.utc(float(v.get("mtime", 0))), bool(v.get("dir")),
                            str(v.get("sha", "")))
        return self.manifest(parent).get(card_rel(rel))

    def stat_many(self, rels) -> dict:
        """{rel: FileInfo or None}: one pipelined request when the transport can (else one stat each)."""
        rels = list(rels)
        many = getattr(self.t, "stat_many", None)
        if many is None:
            return {r: self.stat(r) for r in rels}
        got = many([ms0(r) for r in rels])
        out = {}
        for r in rels:
            v = got.get(ms0(r))
            out[r] = None if v is None else FileInfo(int(v.get("size", 0)), self.times.utc(float(v.get("mtime", 0))),
                                                     bool(v.get("dir")), str(v.get("sha", "")))
        return out

    def read_bytes(self, rel: str) -> bytes:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="pspurp-pull-") as d:
            res = self.pull([rel], Path(d))
            p = Path(d) / card_rel(rel)
            if card_rel(rel) in res.missing:
                raise CardFSNotFound(f"“{rel}” isn't on the PSP.")
            if not res.ok or not p.is_file():
                raise CardFSError(f"“{rel}” couldn't be read from the PSP.")
            return p.read_bytes()

    def pull(self, rels: Iterable[str], dest_root: Path) -> BatchResult:
        rels = [card_rel(r) for r in rels]
        if not rels:
            return BatchResult()
        return self._result(self.t.pull([ms0(r) for r in rels], Path(dest_root)), rels)

    def push_batch(self, items: list[PushItem], on_bytes: Optional[ProgressBytes] = None,
                   cancelled: Optional[CancelCheck] = None) -> BatchResult:
        items = [it.resolved() for it in items]
        if not items:
            return BatchResult()
        force = {ms0(it.rel) for it in items if it.force}
        raw = self.t.push_batch([(it.src, ms0(it.rel), it.size, it.sha,
                                  None if it.mtime is None else self.times.shown(it.mtime)) for it in items],
                                on_bytes=on_bytes, cancelled=cancelled, **_force_kw(self.t.push_batch, force))
        return self._result(raw, [it.rel for it in items])

    def can_stream(self) -> bool:
        """The transport takes a whole update in one stream (:meth:`push_stream`; pspurp-link v5)."""
        f = getattr(self.t, "can_stream", None)
        return bool(f and f())

    def push_stream(self, prov: list[PushItem], removes: list[str], data: list[PushItem], finals: list[PushItem],
                    on_bytes: Optional[ProgressBytes] = None, cancelled: Optional[CancelCheck] = None) -> list:
        """An update in ONE stream: provisional manifests, deletes, files, final manifests (a final is written only
        when no file before it failed). Instead of three batches and a delete round, each with its own lookups,
        journal and verify. Returns a BatchResult per part (prov, removes, data, finals)."""
        parts = [[it.resolved() for it in prov], [card_rel(r) for r in removes], [it.resolved() for it in data],
                 [it.resolved() for it in finals]]

        def tup(it):
            return (it.src, ms0(it.rel), it.size, it.sha, None if it.mtime is None else self.times.shown(it.mtime))
        force = {ms0(it.rel) for p in (parts[0], parts[2], parts[3]) for it in p if it.force}
        raws = self.t.push_stream([("prov", [tup(i) for i in parts[0]]), ("remove", [ms0(r) for r in parts[1]]),
                                   ("data", [tup(i) for i in parts[2]]), ("final", [tup(i) for i in parts[3]])],
                                  on_bytes=on_bytes, cancelled=cancelled, **_force_kw(self.t.push_stream, force))
        return [self._result(raw, [r if isinstance(r, str) else r.rel for r in part])
                for raw, part in zip(raws, parts)]

    def delete_batch(self, rels: Iterable[str]) -> BatchResult:
        rels = [card_rel(r) for r in rels]
        if not rels:
            return BatchResult()
        return self._result(self.t.delete_batch([ms0(r) for r in rels]), rels)

    def install_folder(self, dest: str, items: list[PushItem], replace: bool = False,
                       on_bytes: Optional[ProgressBytes] = None, cancelled: Optional[CancelCheck] = None) -> BatchResult:
        """A whole folder via a staging folder + one rename (pspurp-link: no .part / CRC rename / mtime per file,
        about twice as fast for many small files). Falls back to file-by-file writes on transports without it."""
        items = [it.resolved() for it in items]
        inst = getattr(self.t, "install_folder", None)
        if inst is None:
            return self.push_batch(items, on_bytes, cancelled)
        dest = card_rel(dest)
        stage = staging_name(dest, items=items)
        raw = inst(ms0(dest), ms0(stage), [(it.src, ms0(it.rel), ms0(f"{stage}/{it.rel[len(dest) + 1:]}"), it.size,
                                            it.sha, it.mtime) for it in items],
                   replace=replace, on_bytes=on_bytes, cancelled=cancelled)
        return self._result(raw, [it.rel for it in items])

    def install_folders(self, installs, on_bytes: Optional[ProgressBytes] = None,
                        cancelled: Optional[CancelCheck] = None) -> list:
        """Several :meth:`install_folder` at once: [(dest, items, replace)] -> [BatchResult] in the same order. On
        pspurp-link every game's files go in ONE stream, then one round of renames / checks / deletes (instead of
        a stream plus about 5 round trips per game)."""
        inst = getattr(self.t, "install_folders", None)
        if inst is None:
            return [self.install_folder(d, i, r, on_bytes, cancelled) for d, i, r in installs]
        groups, rels = [], []
        for dest, items, replace in installs:
            items = [it.resolved() for it in items]
            dest = card_rel(dest)
            stage = staging_name(dest, items=items)
            groups.append((ms0(dest), ms0(stage), [(it.src, ms0(it.rel), ms0(f"{stage}/{it.rel[len(dest) + 1:]}"),
                                                    it.size, it.sha, it.mtime) for it in items], replace))
            rels.append([it.rel for it in items])
        raws = inst(groups, on_bytes=on_bytes, cancelled=cancelled)
        return [self._result(raw, r) for raw, r in zip(raws, rels)]

    def mkdirs(self, rels: Iterable[str]) -> None:
        rels = sorted({card_rel(r) for r in rels}, key=lambda r: r.count("/"))
        if rels:
            self.t.mkdirs([ms0(r) for r in rels])

    def rmdirs(self, rels: Iterable[str]) -> None:
        rels = sorted({card_rel(r) for r in rels}, key=lambda r: r.count("/"), reverse=True)
        if rels:
            self.t.rmdirs([ms0(r) for r in rels])

    def rename(self, old: str, new: str) -> None:
        self.t.rename(ms0(old), ms0(new))

    def copy(self, src: str, dst: str) -> None:
        cp = getattr(self.t, "copy", None)
        if cp is not None:
            cp(ms0(src), ms0(dst))
            return
        data = self.read_bytes(src)
        r = self.push_batch([PushItem(dst, data)])
        if not r.ok:
            raise CardFSError(f"“{dst}” couldn't be written on the PSP.")

    def get_clock(self):
        """The PSP's clock (psplink_transfer.Clock: utc, tz_offset_min, dst); None when the transport can't."""
        f = getattr(self.t, "get_clock", None)
        return f() if f is not None else None

    def set_clock(self, **kw):
        return self.t.set_clock(**kw)

    def statfs(self) -> tuple:
        """(free bytes, total bytes, cluster size) from the PSP. Raises when the transport can't tell."""
        f = getattr(self.t, "statfs", None)
        if f is None:
            raise CardFSError("The link can't report the memory stick's space.")
        fr, tot, cl = f()
        return int(fr), int(tot), int(cl)

    def cluster_size(self) -> Optional[int]:
        """The stick's allocation unit (from the transport); None when it can't tell."""
        f = getattr(self.t, "cluster_size", None)
        if f is not None:
            try:
                cl = f()
            except (OSError, PSPURPError):
                cl = None
            return int(cl) if isinstance(cl, int) and cl > 0 else None
        return _link_cluster(self)

    def free_bytes(self) -> Optional[int]:
        f = getattr(self.t, "free_bytes", None)
        if f is not None:
            try:
                return f()
            except Exception:  # noqa: BLE001 - the link went away: fall back to the hello's number
                pass
        return self._free() if self._free else None

    def flush(self) -> None:
        f = getattr(self.t, "flush", None)
        if f is not None:
            f()


def _link_cluster(fs) -> Optional[int]:
    cl = getattr(getattr(fs.t, "hello", None), "cluster", None)
    if not cl:
        try:
            cl = fs.statfs()[2]
        except (OSError, PSPURPError, IndexError, TypeError, ValueError):
            cl = None
    return int(cl) if isinstance(cl, int) and cl > 0 else None


def no_space(msg) -> bool:
    """A write failed because the stick is full (pspurp-link's words, the PSP's error, or the OS's ENOSPC)."""
    low = str(msg or "").lower()
    return any(w in low for w in ("memory stick is full", "not enough free space", "no space left",
                                  "errno 28", "8001001c"))


class NoSpace(CardFSError):
    """The PSP refused a batch up front: it doesn't fit on the memory stick (nothing was written)."""


RESUME_MIN = 16 << 20       # only batches with files this big keep half-sent .part files for resuming


# the PSP's transfer window names a batch: a game's title for its folder (the app sets this lookup at start)
TITLE_OF: Optional[Callable[[str], str]] = None


def batch_label(dests) -> str:
    """"ARR World" (one game's folder), "2 games", "PSPURP players" or "PSPURP files"."""
    from . import pspurp
    games, other, players = set(), False, False
    for d in dests:
        parts = pspurp.split_install(card_rel(d)) or []
        if len(parts) > 1 and parts[0] == "games":
            games.add(parts[1])
        elif parts and parts[0] == "players":
            players = True
        else:
            other = True
    if len(games) == 1 and not players and not other:
        gid = next(iter(games))
        try:
            t = TITLE_OF(gid) if TITLE_OF is not None else ""
        except Exception:  # noqa: BLE001 - a label is a nicety
            t = ""
        from .romanize import launcher_safe
        return launcher_safe(t, gid) if t else "Game files"     # the PSP's font has no CJK: romanised
    if games and not players and not other:
        return f"{len(games)} games"
    if players and not games and not other:
        return "PSPURP players"
    return "PSPURP files"


class PspTransferLink:
    """:class:`LinkTransport` over ``psplink_transfer.PspTransfer`` (pspurp-link's batch transfer engine)."""
    ENOENT = 0x80010002

    # "mtime": a file whose size and time match is there already (a resumed sync skips what it finished). No CRC
    # compare: what a sync pushes changed by its plan, and a CRC makes the PSP read the whole old file first (~10 MB/s)
    def __init__(self, transfer, compare: str = "mtime", reconnect_wait: float = 20.0,
                 readback: bool = False) -> None:
        self.t = transfer
        self.compare = compare
        self.reconnect_wait = reconnect_wait
        # readback: the PSP re-reads every written file and checks its CRC before it gets its name (PF_READBACK).
        # Costs a card read per file: free next to WiFi's ~130 KB/s, not over USB.
        self.readback = readback

    @staticmethod
    def _files(results, missing_ok: bool = False) -> dict:
        from .psplink_transfer import is_missing
        out = {"done": [], "failed": {}, "missing": []}
        for f in results:
            if f.status != "error" or (missing_ok and (f.code & 0xFFFFFFFF) == PspTransferLink.ENOENT):
                out["done"].append(f.dest)
            else:
                out["failed"][f.dest] = f.message or "failed"
                if is_missing(f.code):
                    out["missing"].append(f.dest)
        return out

    def push_batch(self, items, on_bytes=None, cancelled=None, force=()) -> dict:
        """force: dests never skipped by the compare (the caller knows they replace other content)."""
        import threading
        from . import psplink_transfer as pt
        ev = threading.Event()
        last = [0]

        def progress(done, _total, _fd, _ft, _cur) -> None:
            if on_bytes is not None and done > last[0]:
                on_bytes(done - last[0])
                last[0] = done
            if cancelled is not None and cancelled():
                ev.set()

        batch = [pt.PushItem(src if isinstance(src, (bytes, bytearray)) else Path(src), dst,
                             int(mtime) if mtime is not None else None, force=dst in force)
                 for src, dst, _n, _sha, mtime in items]
        big = any((n or 0) >= RESUME_MIN for _s, _d, n, _h, _m in items)
        try:
            r = self.t.push_batch(batch, progress=progress, cancel=ev, compare=self.compare, resume=big,
                                  readback=self.readback, reconnect_wait=self.reconnect_wait,
                                  label=batch_label(b.dest for b in batch))
        except Cancelled:
            return {"done": [], "failed": {}, "cancelled": True}
        except pt.TransferError as e:
            self._raise_space(e)
            raise
        out = self._files(r.files)
        out["cancelled"] = ev.is_set()
        return out

    def can_stream(self) -> bool:
        from . import psplink_transfer as pt
        return (getattr(self.t.hello, "version", 0) or 0) >= pt.IFOK_VERSION

    def push_stream(self, parts, on_bytes=None, cancelled=None, force=()) -> list:
        """parts = [(kind, items)] in stream order; kind "remove": items are ms0 paths (deleted there, missing = ok),
        "final": files written only when nothing before them in the stream failed (PF_IFOK), else (src, dest, size,
        sha, mtime) files. One dict {"done", "failed", "cancelled"} per part."""
        import threading
        from . import psplink_transfer as pt
        ev = threading.Event()
        last = [0]

        def progress(done, _total, _fd, _ft, _cur) -> None:
            if on_bytes is not None and done > last[0]:
                on_bytes(done - last[0])
                last[0] = done
            if cancelled is not None and cancelled():
                ev.set()
        batch, spans = [], []
        for kind, items in parts:
            a = len(batch)
            for x in items:
                if kind == "remove":
                    batch.append(pt.PushItem(b"", x, remove=True))
                else:
                    src, dst, _n, _sha, mtime = x
                    batch.append(pt.PushItem(src if isinstance(src, (bytes, bytearray)) else Path(src), dst,
                                             int(mtime) if mtime is not None else None, ifok=kind == "final",
                                             force=dst in force))
            spans.append((a, len(batch)))
        if not batch:
            return [{"done": [], "failed": {}, "cancelled": False} for _p in parts]
        big = any((x[2] or 0) >= RESUME_MIN for kind, items in parts if kind != "remove" for x in items)
        try:
            r = self.t.push_batch(batch, progress=progress, cancel=ev, compare=self.compare, resume=big,
                                  reconnect_wait=self.reconnect_wait,
                                  label=batch_label(b.dest for b in batch if not b.remove))
        except Cancelled:
            return [{"done": [], "failed": {}, "cancelled": True} for _p in parts]
        except pt.TransferError as e:
            self._raise_space(e)
            raise
        out = []
        for a, b in spans:
            o = self._files(r.files[a:b])
            o["cancelled"] = ev.is_set()
            out.append(o)
        return out

    def install_folder(self, dest: str, stage: str, items, replace: bool = False, on_bytes=None,
                       cancelled=None) -> dict:
        """items = (src, final ms0 path, staging ms0 path, size, sha, mtime). Pushed straight into the staging folder
        (direct, no mtimes: the fast path), then renamed into place; old folder aside and deleted after."""
        import threading
        from . import psplink_transfer as pt
        ev = threading.Event()
        last = [0]

        def progress(done, _total, _fd, _ft, _cur) -> None:
            if on_bytes is not None and done > last[0]:
                on_bytes(done - last[0])
                last[0] = done
            if cancelled is not None and cancelled():
                ev.set()

        finals = [f for _s, f, _st, *_ in items]

        def drop_stage() -> None:
            try:
                self.t.delete_batch([stage], recursive=True)
            except PSPURPError:
                pass
        self._tidy([dest], {stage})
        try:
            # compare "size": the staging folder is named after exactly these files, so what a cut-off install left
            # there (complete files only: the PSP deletes the file it was writing) isn't sent again
            r = self.t.push_batch([pt.PushItem(src if isinstance(src, (bytes, bytearray)) else Path(src), st)
                                   for src, _f, st, *_ in items], progress=progress, cancel=ev, compare="size",
                                  resume=False, set_mtime=False, direct=True, readback=self.readback,
                                  reconnect_wait=self.reconnect_wait)
        except Cancelled:
            return {"done": [], "failed": {}, "cancelled": True}     # the staging folder stays: resumed next time
        except pt.TransferError as e:
            drop_stage()
            self._raise_space(e)
            raise
        if ev.is_set():
            return {"done": [], "failed": {}, "cancelled": True}
        if not r.ok:
            drop_stage()
            bad = {f.dest: f.message for f in r.errors}
            return {"done": [], "cancelled": ev.is_set(),
                    "failed": {fin: bad.get(st, "not written") for _s, fin, st, *_ in items if not ev.is_set()}}
        old = ms0(staging_name(card_rel(dest), OLD_TAG))
        probe = finals[0] if finals else dest
        try:
            if replace and self.t.stat([dest]).get(dest) is not None:
                self._rename_or_fail(dest, old)
            else:
                old = ""
            self._rename_or_fail(stage, dest)
            if self.t.stat([probe]).get(probe) is None:      # never trust a rename's "ok" alone
                raise CardFSError(f"“{card_rel(dest)}” isn't on the PSP after moving it into place.")
        except PSPURPError as e:
            if old:
                try:
                    self._rename_or_fail(old, dest)       # put the old folder back
                except PSPURPError:
                    pass
            drop_stage()
            return {"done": [], "failed": {f: str(e) for f in finals}}
        if old:
            try:
                self.t.delete_batch([old], recursive=True)
            except PSPURPError:
                pass
        return {"done": finals, "failed": {}}

    def install_folders(self, groups, on_bytes=None, cancelled=None) -> list:
        """groups = [(dest, stage, items, replace)] as in :meth:`install_folder`. All files in one streamed batch,
        then: one STAT for the folders to replace, one rename batch old aside, one rename batch into place, one STAT
        to check, one delete for the old folders. A game whose files or renames fail is left as it was."""
        import threading
        from . import psplink_transfer as pt
        if not groups:
            return []
        ev = threading.Event()
        last = [0]

        def progress(done, _total, _fd, _ft, _cur) -> None:
            if on_bytes is not None and done > last[0]:
                on_bytes(done - last[0])
                last[0] = done
            if cancelled is not None and cancelled():
                ev.set()

        def drop(stages) -> None:
            if stages:
                try:
                    self.t.delete_batch(list(stages), recursive=True)
                except PSPURPError:
                    pass

        def failed(g, msg) -> dict:
            return {"done": [], "failed": {fin: msg for _s, fin, *_ in g[2]}}

        stages = [g[1] for g in groups]
        self._tidy([g[0] for g in groups], set(stages))
        try:   # compare "size": see install_folder (a cut-off install resumes in its staging folder)
            r = self.t.push_batch([pt.PushItem(src if isinstance(src, (bytes, bytearray)) else Path(src), st)
                                   for g in groups for src, _f, st, *_ in g[2]], progress=progress, cancel=ev,
                                  compare="size", resume=False, set_mtime=False, direct=True,
                                  readback=self.readback, reconnect_wait=self.reconnect_wait)
        except Cancelled:
            return [{"done": [], "failed": {}, "cancelled": True} for _g in groups]   # staging kept: resumed next time
        except pt.TransferError as e:
            drop(stages)
            self._raise_space(e)
            raise
        if ev.is_set():
            return [{"done": [], "failed": {}, "cancelled": True} for _g in groups]
        bad = {f.dest: f.message for f in r.errors}
        out: list = [None] * len(groups)
        live = []
        for i, g in enumerate(groups):
            if any(st in bad for _s, _f, st, *_ in g[2]) or (not r.ok and not bad):
                out[i] = {"done": [], "failed": {fin: bad.get(st, "not written") for _s, fin, st, *_ in g[2]}}
            else:
                live.append(i)
        drop([groups[i][1] for i in range(len(groups)) if out[i] is not None])
        olds = {i: ms0(staging_name(card_rel(groups[i][0]), OLD_TAG)) for i in live}
        try:
            there = self.t.stat([groups[i][0] for i in live if groups[i][3]]) if any(groups[i][3] for i in live) else {}
            aside = [i for i in live if groups[i][3] and there.get(groups[i][0]) is not None]
            for i in live:
                if i not in aside:
                    olds[i] = ""
            for i, res in zip(aside, self._renames([(groups[i][0], olds[i]) for i in aside])):
                if res:
                    out[i] = failed(groups[i], res)
                    olds[i] = ""
            live = [i for i in live if out[i] is None]
            for i, res in zip(live, self._renames([(groups[i][1], groups[i][0]) for i in live])):
                if res:
                    out[i] = failed(groups[i], res)
            live2 = [i for i in live if out[i] is None]
            probes = {i: (groups[i][2][0][1] if groups[i][2] else groups[i][0]) for i in live2}
            seen = self.t.stat(list(probes.values())) if probes else {}
            for i in live2:                             # never trust a rename's "ok" alone
                if seen.get(probes[i]) is None:
                    out[i] = failed(groups[i], f"“{card_rel(groups[i][0])}” isn't on the PSP after moving it into place.")
        except PSPURPError as e:
            for i in live:
                if out[i] is None:
                    out[i] = failed(groups[i], str(e))
        for i in live:
            if out[i] is not None and olds.get(i):       # put the old folder back
                try:
                    self._rename_or_fail(olds[i], groups[i][0])
                except PSPURPError:
                    pass
                olds[i] = ""
        drop([groups[i][1] for i in live if out[i] is not None])
        drop([o for o in olds.values() if o])
        for i in live:
            if out[i] is None:
                out[i] = {"done": [fin for _s, fin, *_ in groups[i][2]], "failed": {}}
        return out

    def _tidy(self, dests, keep) -> None:
        """Leftovers of installs cut off earlier (cancel, unplug, crash) next to the folders about to be installed: a
        staging folder of other content goes (one of ``keep`` stays: it is resumed); a game folder moved aside whose
        install never finished goes back in place when the game folder is missing, else it goes. One listing of the
        parent folders; nothing when the transport can't list."""
        ls = getattr(self.t, "_manifests", None)
        if ls is None:
            return
        parents = sorted({d.rstrip("/").rpartition("/")[0] for d in dests})
        keep_l = {k.rstrip("/").lower() for k in keep}
        try:
            listing = ls(parents)
        except PSPURPError:
            return
        gone, back = [], []
        for par in parents:
            names = [k for k, e in listing.get(par, {}).items() if e.is_dir]
            low = {k.lower() for k in names}
            for k in names:
                p = f"{par}/{k}"
                if STAGE_TAG in k and p.lower() not in keep_l:
                    gone.append(p)
                elif OLD_TAG in k:
                    base = k.split(OLD_TAG, 1)[0]
                    if base and base.lower() not in low:
                        back.append((p, f"{par}/{base}"))
                        low.add(base.lower())
                    else:
                        gone.append(p)
        try:
            if back:
                self._renames(back)
            if gone:
                self.t.delete_batch(gone, recursive=True)
        except PSPURPError:
            pass

    def _renames(self, pairs) -> list:
        """One rename batch; per pair "" (ok) or the error text."""
        if not pairs:
            return []
        for a, b in pairs:
            if not same_parent(a, b):
                raise CardFSError(f"“{card_rel(a)}” can't be moved to another folder on the PSP in one step.")
        r = self.t.rename_batch(list(pairs))
        out = []
        for k, (a, _b) in enumerate(pairs):
            x = r[k] if r and k < len(r) else None
            out.append(f"“{card_rel(a)}” couldn't be moved on the PSP ({x.message})."
                       if x is not None and x.status == "error" else "")
        return out

    @staticmethod
    def _raise_space(e) -> None:
        from . import psplink_transfer as pt
        if (getattr(e, "code", 0) & 0xFFFFFFFF) == pt.XE_SPACE:
            raise NoSpace(f"{e} Remove a game from the PSP (or untick one) and sync again.") from e

    def statfs(self) -> tuple:
        """(free bytes, total bytes, cluster size) of the stick, from the PSP. Raises when the link can't."""
        f = getattr(self.t, "statfs", None)
        if f is None:
            raise CardFSError("The link can't report the memory stick's space.")
        fr, tot, cl = f()
        return int(fr), int(tot), int(cl)

    def cluster_size(self) -> Optional[int]:
        """The stick's allocation unit, from the PSP's hello (no round trip) or its statfs; None when unknown."""
        return _link_cluster(self)

    def free_bytes(self) -> Optional[int]:
        try:
            return int(self.t.statfs()[0])
        except PSPURPError:
            return getattr(self.t.hello, "card_free", None)

    def _rename_or_fail(self, a: str, b: str) -> None:
        if not same_parent(a, b):
            raise CardFSError(f"“{card_rel(a)}” can't be moved to another folder on the PSP in one step.")
        r = self.t.rename_batch([(a, b)])
        if r and r[0].status == "error":
            raise CardFSError(f"“{card_rel(a)}” couldn't be moved on the PSP ({r[0].message}).")

    def get_clock(self):
        return self.t.get_clock()

    def set_clock(self, **kw):
        return self.t.set_clock(**kw)

    def pull(self, paths, dest_dir: Path) -> dict:
        pairs = [(p, Path(dest_dir) / card_rel(p)) for p in paths]
        r = self.t.pull(pairs)
        return self._files(r.files)

    def delete_batch(self, paths) -> dict:
        return self._files(self.t.delete_batch(list(paths)), missing_ok=True)

    def manifest(self, path: str, recursive: bool = True) -> dict:
        base = path.rstrip("/")
        if base.endswith(":"):
            base += "/"                       # the card's root folder: the link wants "ms0:/"
        return {f"{base.rstrip('/')}/{rel}": {"size": e.size, "mtime": e.mtime, "dir": e.is_dir}
                for rel, e in self.t.manifest(base, recursive=recursive).items()}

    def stat(self, path: str):
        e = self.t.stat([path]).get(path)
        return None if e is None else {"size": e.size, "mtime": e.mtime, "dir": e.is_dir}

    def stat_many(self, paths) -> dict:
        got = self.t.stat(list(paths))
        return {p: (None if e is None else {"size": e.size, "mtime": e.mtime, "dir": e.is_dir}) for p, e in got.items()}

    def mkdirs(self, paths) -> None:
        self.t.mkdirs(list(paths))

    def rmdirs(self, paths) -> None:
        for p in paths:                       # only empty folders go (the PSP may have written there since)
            try:                              # (not recursive: a listing the PSP cut short looks empty)
                if not self.t.manifest(p.rstrip("/"), recursive=False):
                    self.t.delete_batch([p])
            except PSPURPError:
                pass

    def rename(self, old: str, new: str) -> None:
        """Same folder: one rename (checked). Another folder: the PSP can't rename across folders, so the files are
        copied there (pulled to the PC and pushed back, verified) and the old ones deleted after."""
        if same_parent(old, new):
            self._rename_or_fail(old, new)
            if self.t.stat([new]).get(new) is None:
                raise CardFSError(f"“{card_rel(old)}” isn't on the PSP after renaming it.")
            return
        import tempfile
        from . import psplink_transfer as pt
        e = self.t.stat([old]).get(old)
        if e is None:
            raise CardFSError(f"“{card_rel(old)}” isn't on the PSP.")
        files = ({"": e} if not e.is_dir else {r: v for r, v in self.t.manifest(old).items() if not v.is_dir})
        with tempfile.TemporaryDirectory(prefix="pspurp-move-") as tmp:
            pairs = [((old + "/" + r) if r else old, Path(tmp) / (r or "f")) for r in files]
            res = self.t.pull(pairs)
            if not res.ok:
                raise CardFSError(f"“{card_rel(old)}” couldn't be read from the PSP to move it.")
            items = [pt.PushItem(local, (new + "/" + r) if r else new, int(files[r].mtime))
                     for (_src, local), r in zip(pairs, files)]
            r = self.t.push_batch(items, compare="none", readback=self.readback, reconnect_wait=self.reconnect_wait)
            if not r.ok:
                raise CardFSError(f"“{card_rel(old)}” couldn't be copied to its new place on the PSP.")
        self.t.delete_batch([old], recursive=e.is_dir)

    def flush(self) -> None:
        self.t.sync()


def link_cardfs(transfer, label: str = "PSP (link)", free=None, readback: bool = False) -> "LinkCardFS":
    """A CardFS for a connected ``psplink_transfer.PspTransfer``. readback: the PSP verifies every written file
    by reading it back (WiFi links)."""
    return LinkCardFS(PspTransferLink(transfer, readback=readback), label, free)


# ---- timed spans in the desktop log (core/perf.py) ----
from . import perf as _perf  # noqa: E402
LinkCardFS.install_folders = _perf.timed("stream", lambda self, installs, *a, **kw: {
    "games": len(installs), "files": sum(len(i[1]) for i in installs)})(LinkCardFS.install_folders)
LinkCardFS.install_folder = _perf.timed("install", lambda self, dest, items, *a, **kw: {
    "files": len(items)})(LinkCardFS.install_folder)
LinkCardFS.push_batch = _perf.timed("push", lambda self, items, *a, **kw: {"files": len(items)})(LinkCardFS.push_batch)
LinkCardFS.push_stream = _perf.timed("push-stream", lambda self, prov, removes, data, finals, *a, **kw: {
    "files": len(prov) + len(data) + len(finals), "deletes": len(removes)})(LinkCardFS.push_stream)
LinkCardFS.pull = _perf.timed("pull", lambda self, rels, *a, **kw: {"files": len(rels)})(LinkCardFS.pull)
