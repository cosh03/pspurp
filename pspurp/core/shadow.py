"""The shadow card: a folder on this computer that mirrors the PSP's memory stick, so the existing sync code
(``twoway.plan_two_way`` / ``run_two_way`` with every layout, save and repair rule) plans and runs against it,
whatever connects the PSP (no Qt).

* Small files the sync reads (manifests, text / cfg / json, plugin .prx, launcher covers, saves) are real copies.
* Everything else is a *placeholder*: a sparse file of the card file's size starting with a marker; its SHA-256
  (from our manifests, or what we wrote) is seeded into the sync hash caches, so planning never reads it.
* A sync runs ``run_two_way`` on the shadow (big copies are only recorded, see ``sync._COPY_REDIRECT``), then the
  difference between the shadow before and after is replayed onto the real card through a :class:`cardfs.CardFS`
  in a crash-safe order (moves, provisional manifests, deletes, data, final manifests + game list, empty folders).
  The same code serves USB storage (:class:`cardfs.MountedCardFS`) and pspurp-link (:class:`cardfs.LinkCardFS`).

The shadow is kept true by: a full :meth:`ShadowCard.verify` (first connect, weekly, after USB-storage sessions, on
demand), the PSP's change journal (:meth:`ShadowCard.apply_journal`), and our own replays.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import cardfs as cfs
from . import self_files
from .cardfs import BatchResult, CardFS, FileInfo, PushItem, card_rel
from .errors import Cancelled, PSPURPError

VERSION = 1
MAGIC = b"\0PSPURP-SHADOW\0"
TRASH_MIN_FILES = 8                    # a removed folder with at least this many files goes to the trash (link)
TRASH_ROOM = 8 << 20                   # ... when the replay's own writes fit with this much to spare without it
TRASH_TRIES = 5                        # reclaim steps of one trashed folder that freed nothing before it's given up
TRASH_RETRY_S = 60.0                   # ... the wait after such a step (doubles each time; other trash goes meanwhile)
REAL_MAX = 1 << 20                     # bigger files are always placeholders, whatever their kind
REAL_EXT = {".json", ".txt", ".cfg", ".ini", ".prx", ".rmp", ".opt", ".lsd", ".srm", ".sav", ".state", ".p8d",
            ".log", ".new"}
REAL_DIRS = ("psp/game/pspurp/library/",)   # the launcher's covers: index_up_to_date compares their bytes
SMALL_HAND = 64 << 10                  # hand-copied games: files up to this size are fetched for detection
REAL_RULES = 1                         # bump when wants_real / _real_wants choose differently (one pass on old shadows)
PREFIXES = ("PSP", "SEPLUGINS")         # what the sync reads or writes on a stick
SESSION_MARKER = "PSP/PSPURP/usb_session.txt"
PENDING_DIR = "PSP/PSPURP/pending"
FAT_TIME_S = 2.0
_LOCAL = threading.local()


class ShadowError(PSPURPError):
    pass


def _in_launcher_library(rel: str) -> bool:
    """A file in the launcher's library/ (covers, index.json) wherever PSPURP is (a category folder too)."""
    from . import pspurp
    rest = pspurp.split_install(rel)
    return bool(rest) and rest[0].lower() == "library"


def wants_real(rel: str, size: int) -> bool:
    """Is this card file one the sync reads (so the shadow keeps a real copy)?"""
    low = rel.lower()
    if size < 512:
        return True       # too small to carry the placeholder marker (and cheap to fetch)
    if size > REAL_MAX:
        return False
    if any(low.startswith(d) for d in REAL_DIRS) or _in_launcher_library(rel):
        return True
    if low.endswith(".p8") or low.endswith(".p8.png"):
        return True       # PICO-8 carts: their cartdata() keys say which shared cdata/ saves are the game's
    return os.path.splitext(low)[1] in REAL_EXT


def _set_sparse(f) -> None:
    if os.name != "nt":
        return
    try:                                     # NTFS: without the sparse flag a placeholder takes its full size
        import ctypes
        import msvcrt
        from ctypes import wintypes
        h = msvcrt.get_osfhandle(f.fileno())
        ret = wintypes.DWORD()
        ctypes.windll.kernel32.DeviceIoControl(h, 0x900C4, None, 0, None, 0, ctypes.byref(ret), None)
    except Exception:  # noqa: BLE001 - best effort
        pass


def write_placeholder(p: Path, rel: str, size: int, sha: str, mtime: Optional[float] = None) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    head = MAGIC + json.dumps({"rel": rel, "sha": sha}).encode() + b"\n"
    tmp = p.with_name(p.name + cfs.PART_SUFFIX)
    with open(tmp, "wb") as f:
        _set_sparse(f)
        if len(head) <= size:
            f.write(head)
        f.truncate(size)
    os.replace(tmp, p)
    if mtime is not None:
        os.utime(p, (mtime, mtime))


def placeholder_info(p: Path) -> Optional[dict]:
    """{"rel", "sha"} when ``p`` is a placeholder (or a copy of one), else None."""
    try:
        with open(p, "rb") as f:
            head = f.read(len(MAGIC) + 1024)
    except OSError:
        return None
    if not head.startswith(MAGIC):
        return None
    try:
        return json.loads(head[len(MAGIC):].split(b"\n", 1)[0])
    except ValueError:
        return {"rel": "", "sha": ""}


def find_placeholders(root: Path, limit: int = 0) -> list[Path]:
    """Placeholders (or copies of them) in ``root`` (a file or a folder, searched whole): files whose real content
    is still only on the PSP. Anything that copies game files off a shadow card checks with this, so a game never
    comes into the library (or anywhere else) as markers. ``limit`` > 0: stop after that many."""
    root = Path(root)
    try:
        if root.is_file():
            return [root] if placeholder_info(root) is not None else []
        if not root.is_dir():
            return []
    except OSError:
        return []
    out: list[Path] = []
    for dirpath, _dirs, files in os.walk(root):
        for name in sorted(files):
            p = Path(dirpath) / name
            try:
                if p.is_symlink() or p.stat().st_size < len(MAGIC):
                    continue
            except OSError:
                continue
            if placeholder_info(p) is not None:
                out.append(p)
                if limit and len(out) >= limit:
                    return out
    return out


@dataclass
class Snap:
    ino: int
    size: int
    mtime_ns: int
    is_dir: bool


@dataclass
class Op:
    kind: str                    # push | move | copy | delete | mkdir | rmdir
    rel: str
    old: str = ""                # move / copy: from where (card-relative)
    src: object = None           # push: local Path (library file or shadow file)
    size: int = 0
    sha: str = ""
    mtime: Optional[float] = None
    placeholder: bool = False    # push of a recorded big copy (the shadow keeps a placeholder)


@dataclass
class Ops:
    copies: list = field(default_factory=list)
    moves: list = field(default_factory=list)
    mkdirs: list = field(default_factory=list)
    deletes: list = field(default_factory=list)
    pushes: list = field(default_factory=list)       # data
    finals: list = field(default_factory=list)       # manifests + game list: written last
    rmdirs: list = field(default_factory=list)

    def all(self) -> list[Op]:
        return self.copies + self.moves + self.mkdirs + self.deletes + self.pushes + self.finals + self.rmdirs

    @property
    def bytes_to_write(self) -> int:
        return sum(o.size for o in self.pushes + self.finals)

    @property
    def empty(self) -> bool:
        return not self.all()


@dataclass
class ReplayResult:
    mtimes: dict = field(default_factory=dict)       # rel -> card mtime read back after a folder install
    written: list = field(default_factory=list)
    failed: dict = field(default_factory=dict)
    skipped: list = field(default_factory=list)      # rels left alone: inside the running game's folders
    cancelled: bool = False
    error: str = ""                                   # a stop for the whole replay (no room on the stick, link lost)
    left: dict = field(default_factory=dict)          # folder -> why it is still on the stick after its removal


def _left_behind(fs: CardFS, folders) -> dict:
    """Removed folders still on the stick because files in them have names no PSP program can open (a computer
    copied them: names.psp_name / link_unopenable): they can't be deleted over the link nor listed, so they are
    reported instead of silently staying. A folder the PSP wrote new files to since stays quietly (as before)."""
    out: dict = {}
    for rel in sorted(folders, key=lambda r: r.count("/")):
        if any(rel.startswith(f + "/") for f in out):
            continue
        try:
            if fs.stat(rel) is None:
                continue
            listing = fs.manifest(rel)
        except (OSError, PSPURPError):
            continue
        if any(not i.is_dir for i in listing.values()):
            continue
        foreign = [f for f in (getattr(fs, "foreign_names", None) or []) if f.startswith(rel + "/")]
        if foreign:
            n = len(foreign)
            out[rel] = (f"“{rel.rsplit('/', 1)[-1]}” stays on the PSP: {n} file{'s' if n != 1 else ''} in it "
                        f"{'have names' if n != 1 else 'has a name'} the PSP can't open (copied by a computer). "
                        "Connect the PSP as a USB drive and use Fix names, or delete the folder there.")
    return out


class _BatchBytes:
    """``on_bytes`` for one transport call, as the meters (sync_core) read it: never more than the call's own bytes
    (a file the transport resends in the batch isn't counted twice, so the "current file" doesn't run into the
    next batch's files) and the rest when the call ends (files it skipped as already there, or resumed half-way,
    send no bytes)."""

    def __init__(self, on_bytes, size: int) -> None:
        self.cb = on_bytes
        self.left = max(0, int(size))

    def call(self, n: int) -> None:
        n = min(int(n), self.left)
        if n > 0 and self.cb is not None:
            self.left -= n
            self.cb(n)

    def finish(self) -> None:
        self.call(self.left)


FINAL_NAMES = {"pspurp.json", "index.json", "last_sync.json"}
NO_SWAP = {"psp/game/pspurplink"}      # the loaded link's folder: files replaced in place, the folder never swapped
STAGE_MIN_FILES = 2         # a folder written whole goes through a staging folder + one rename (fast on FAT)


@dataclass
class WritePlan:
    installs: list = field(default_factory=list)     # (folder, [Op], replace_old) written whole via staging
    pushes: list = field(default_factory=list)
    finals: list = field(default_factory=list)
    deletes: list = field(default_factory=list)
    mkdirs: list = field(default_factory=list)

    def order(self) -> list:
        """Ops in the order their bytes are written."""
        return [o for _f, items, _r in self.installs for o in items] + self.pushes + self.finals


def plan_writes(ops: "Ops", entries: dict, blocked, staging: bool) -> WritePlan:
    """Split the replay's writes: whole folders (new ones, or ones rewritten completely: nothing of the old folder
    stays) go through staging when the backend can; the rest file by file."""
    # PSPURP's own files (link, launcher, menu plugin) last, in boot order: a sync cut off (battery, cable) leaves
    # the old ones in place, never a PSP without its link (self_files)
    wp = WritePlan(pushes=sorted((o for o in ops.pushes if not blocked(o.rel)), key=lambda o: self_files.rank(o.rel)),
                   finals=[o for o in ops.finals if not blocked(o.rel)],
                   deletes=[o for o in ops.deletes if not blocked(o.rel)],
                   mkdirs=[o for o in ops.mkdirs if not blocked(o.rel)])
    if not staging:
        return wp
    writes = wp.pushes + wp.finals

    def under(r: str, d: str) -> bool:
        return r.startswith(d + "/")

    new_dirs = {o.rel for o in wp.mkdirs}
    folders = [(d, False) for d in sorted(new_dirs) if d.rsplit("/", 1)[0] not in new_dirs]
    for o in wp.finals:
        folder, _, name = o.rel.rpartition("/")
        if name.lower() != "pspurp.json" or folder in new_dirs or not folder or folder.lower() in NO_SWAP:
            continue
        before = [r for r in entries if under(r, folder)]
        gone = {x.rel for x in wp.deletes if under(x.rel, folder)} | {x.rel for x in writes if under(x.rel, folder)}
        if before and all(r in gone for r in before):
            folders.append((folder, True))
    elsewhere = [o.rel for o in ops.moves + ops.copies]     # written before the installs: never inside one
    children: dict[str, list] = {}
    for d in new_dirs:
        children.setdefault(d.rsplit("/", 1)[0], []).append(d)

    def consider(folder: str, replace: bool) -> None:
        if not folder.lower().startswith("psp/game/") or folder.lower().count("/") < 2:
            # only game / player folders: PSP/PSPURP holds the staging folder itself and the launcher's pending/
            # (which the launcher watches and moves file by file)
            for c in sorted(children.get(folder, [])):
                consider(c, False)
            return
        items = [o for o in writes if under(o.rel, folder)]
        if len(items) < STAGE_MIN_FILES or blocked(folder):
            return
        if any(r == folder or under(r, folder) for r in elsewhere) or any(blocked(o.rel) for o in items):
            if not replace:          # a new folder that can't go whole: its new sub-folders may
                for c in sorted(children.get(folder, [])):
                    consider(c, False)
            return
        wp.installs.append((folder, items, replace))

    for folder, replace in folders:
        consider(folder, replace)
    # pspurp-link first: a stick never has a new launcher without the link it loads (an interrupted sync)
    wp.installs.sort(key=lambda t: t[0].lower() not in NO_SWAP)
    taken = {id(o) for _f, items, _r in wp.installs for o in items}
    inst = [f for f, _i, _r in wp.installs]
    wp.pushes = [o for o in wp.pushes if id(o) not in taken]
    wp.finals = [o for o in wp.finals if id(o) not in taken]
    wp.mkdirs = [o for o in wp.mkdirs if not any(o.rel == f or under(o.rel, f) for f in inst)]
    replaced = [f for f, _i, r in wp.installs if r]
    wp.deletes = [o for o in wp.deletes if not any(under(o.rel, f) for f in replaced)]
    return wp


class _Recorder:
    def __init__(self, shadow: "ShadowCard") -> None:
        self.shadow = shadow
        self.pushes: dict[str, object] = {}       # rel -> sync.StagedFile

    def copy(self, sf, dst: Path, cancel, on_bytes) -> None:
        if cancel is not None and getattr(cancel, "cancelled", False):
            raise Cancelled()
        rel = self.shadow.rel_of(dst)
        if wants_real(rel, sf.size):
            # a file the sync reads back in the same run (a PICO-8 cart: the game list's save hint): real bytes
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(sf.src, dst)
        else:
            write_placeholder(dst, rel, sf.size, sf.sha)
        self.pushes[rel] = sf
        if on_bytes:
            on_bytes(sf.size)


BATCH_REPLACE_MAX = 4 << 20     # an update batched with others keeps its old folder until the end: small ones only


def _install_chunks(installs, batch: bool):
    """Whole-folder installs grouped for one stream each: new folders together; an update (old + new copy on the
    stick at once) joins only when small, a big update goes alone (the stick may be nearly full)."""
    if not batch:
        return [[g] for g in installs]
    out, cur = [], []
    for g in installs:
        big = g[2] and sum(o.size for o in g[1]) > BATCH_REPLACE_MAX
        if big:
            out.append([g])
        else:
            cur.append(g)
    return ([cur] if cur else []) + out


_MIRRORS: set = set()      # card_root of every ShadowCard made in this process (is_mirror)


def _key(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def is_mirror(root) -> bool:
    """``root`` is a shadow card's mirror folder on this PC (names as PSP programs see them), not a mounted stick
    (names as the PSP's FAT driver stores them, names.fat_name)."""
    return _key(root) in _MIRRORS or (Path(root).parent / "shadow.json").is_file()


class ShadowCard:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.card_root = self.root / "card"
        _MIRRORS.add(_key(self.card_root))
        self.meta_path = self.root / "shadow.json"
        self.lock = threading.RLock()
        self.meta = self._load()
        self.generation = 0          # bumps whenever the shadow changes (plans built on an older one are stale)

    # ---- meta ---------------------------------------------------------------------------------------------
    def _load(self) -> dict:
        try:
            d = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("version") == VERSION and self.card_root.is_dir():
                return d
        except (OSError, ValueError):
            pass
        return {"version": VERSION, "verified_ts": 0.0, "verified_via": "", "card_id": "", "label": "",
                "journal_seq": 0, "needs_verify": True, "entries": {}}

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.meta, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.meta_path)

    @property
    def entries(self) -> dict:
        return self.meta.setdefault("entries", {})

    @property
    def verified(self) -> bool:
        return bool(self.meta.get("verified_ts")) and not self.meta.get("needs_verify")

    @property
    def verified_ts(self) -> float:
        return float(self.meta.get("verified_ts") or 0)

    def mark_needs_verify(self) -> None:
        self.meta["needs_verify"] = True
        self.save()

    def path(self, rel: str) -> Path:
        return self.card_root / card_rel(rel)

    def rel_of(self, p: Path) -> str:
        return self._rel_str(str(p))

    def _rel_str(self, s: str) -> str:
        """Card-relative posix path of a path string under ``card_root`` (plain prefix cut: ``Path.relative_to``
        was half the CPU of a check)."""
        pre = str(self.card_root) + os.sep
        if s.startswith(pre):
            r = s[len(pre):]
            return r.replace(os.sep, "/") if os.sep != "/" else r
        return Path(s).relative_to(self.card_root).as_posix()

    def _bump(self) -> None:
        """The shadow's content changed: plans built on it are stale, the rules pass runs again."""
        self.generation += 1
        self.meta["content_seq"] = int(self.meta.get("content_seq") or 0) + 1

    # ---- hash caches ----------------------------------------------------------------------------------------
    def seed_caches(self) -> None:
        """Placeholders with a known SHA-256: the sync's hash caches answer for them (never read). Lazily: the
        caches ask :meth:`known_sha` when they meet a file they don't know (see known_sha)."""
        from . import known_sha
        known_sha.add(self)

    def known_sha(self, path: str) -> Optional[str]:
        """The card file's SHA-256 when ``path`` is one of this shadow's placeholders, else None."""
        pre = str(self.card_root) + os.sep
        if not path.startswith(pre):
            return None
        e = self.entries.get(self._rel_str(path))
        try:
            return e[2] if e is not None and e[2] and not e[3] else None
        except (IndexError, TypeError):
            return None

    # ---- building it ----------------------------------------------------------------------------------------
    def _local_tree(self, scope: list[str]) -> tuple[set, set]:
        """(files, folders) of the shadow under ``scope``, card-relative: one scandir walk (no stat per file)."""
        files: set = set()
        dirs: set = set()
        for s in scope:
            top = self.path(s)
            if top.is_dir():
                dirs.add(s)
            elif top.is_file():
                files.add(s)
                continue
            stack = [(str(top), s)]
            while stack:
                d, rel = stack.pop()
                try:
                    it = list(os.scandir(d))
                except OSError:
                    continue
                for e in it:
                    r = f"{rel}/{e.name}"
                    if e.is_dir(follow_symlinks=False):
                        dirs.add(r)
                        stack.append((e.path, r))
                    else:
                        files.add(r)
        return files, dirs

    def _mirror(self, fs: CardFS, listing: dict[str, FileInfo], scope: Iterable[str], progress=None,
                cancel: Optional[Callable[[], bool]] = None) -> dict:
        """Make the shadow under ``scope`` (card folders) equal ``listing``. Returns counts; ``changed`` is False
        when the shadow already matched (nothing written, no rule pass, the generation stays: no replan)."""
        scope = [card_rel(s) for s in scope]
        sset = set(scope)

        def in_scope(rel: str) -> bool:       # (a pending check has a dozen scope paths: no scan of each per entry)
            if rel in sset:
                return True
            i = rel.find("/")
            while i > 0:
                if rel[:i] in sset:
                    return True
                i = rel.find("/", i + 1)
            return False

        pulled, placed, dropped, fixed = [], 0, 0, 0
        touched: set = set()            # card paths whose shadow copy changed (manifests to re-apply below)
        # files / folders gone from the card
        for rel in [r for r in self.entries if in_scope(r) and (r not in listing or listing[r].is_dir)]:
            self.path(rel).unlink(missing_ok=True)
            del self.entries[rel]
            dropped += 1
            touched.add(rel)
        local_files, local_dirs = self._local_tree(scope)
        for rel in sorted(local_dirs, key=lambda r: r.count("/"), reverse=True):
            if rel not in listing or not listing[rel].is_dir:
                shutil.rmtree(self.path(rel), ignore_errors=True)
                fixed += 1
        for rel in local_files:
            if rel not in self.entries and not rel.endswith(cfs.PART_SUFFIX):
                self.path(rel).unlink(missing_ok=True)      # never recorded (an interrupted write): the card decides
                fixed += 1
        for rel, fi in sorted(listing.items()):
            if fi.is_dir:
                if rel not in local_dirs:
                    self.path(rel).mkdir(parents=True, exist_ok=True)
                    fixed += 1
                continue
            have = self.entries.get(rel)
            if have is not None and have[0] == fi.size and abs(have[1] - fi.mtime) <= FAT_TIME_S and \
                    rel in local_files:
                if fi.sha and not have[2]:
                    have[2] = fi.sha
                continue
            touched.add(rel)
            if wants_real(rel, fi.size):
                pulled.append(rel)
            else:
                write_placeholder(self.path(rel), rel, fi.size, fi.sha, fi.mtime)
                self.entries[rel] = [fi.size, fi.mtime, fi.sha, False]
                placed += 1
        if pulled:
            self._pull(fs, pulled, listing, cancel)
        changed = bool(touched or fixed)
        if changed:
            self._bump()
            self._shas_from_manifests(touched)
            self._realize_saves(fs)
        return {"pulled": len(pulled), "placeholders": placed, "dropped": dropped, "changed": changed}

    def _pull(self, fs: CardFS, rels: list[str], listing: Optional[dict] = None,
              cancel: Optional[Callable[[], bool]] = None) -> BatchResult:
        import hashlib
        res = BatchResult()
        for i in range(0, len(rels), 200):
            if cancel is not None and cancel():
                raise Cancelled()
            part = fs.pull(rels[i:i + 200], self.card_root)
            res.done += part.done
            res.failed.update(part.failed)
        if listing is None and res.done:
            # the card's own (UTC-corrected) time: a pull stamps "now" locally, which the next check would take for
            # a change and fetch again (one pipelined request over the link, whatever the count)
            many = getattr(fs, "stat_many", None)
            try:
                got = many(res.done) if many is not None else {r: fs.stat(r) for r in res.done}
            except (OSError, PSPURPError):
                got = {}
            listing = {r: fi for r, fi in got.items() if fi is not None}
        for rel in res.done:
            p = self.path(rel)
            try:
                data = p.read_bytes()
            except OSError:
                continue
            fi = (listing or {}).get(rel)
            mt = fi.mtime if fi is not None else p.stat().st_mtime
            try:
                os.utime(p, (mt, mt))
            except OSError:
                pass
            self.entries[rel] = [len(data), mt, hashlib.sha256(data).hexdigest(), True]
        return res

    def _shas_from_manifests(self, touched: Optional[Iterable[str]] = None) -> None:
        """Placeholders named in our manifests (games, launcher, RetroArch) take the SHA-256 written there.
        ``touched``: only the manifests of the folders holding these card paths (and touched manifests themselves)."""
        if touched is None:
            mans = [r for r in self.entries if r.lower().endswith("/pspurp.json")]
        else:
            folders: set = set()
            for r in touched:
                parts = r.split("/")
                folders.update("/".join(parts[:i]) for i in range(1, len(parts)))
            mans = [r for r in self.entries if r.lower().endswith("/pspurp.json") and r.rsplit("/", 1)[0] in folders]
        for rel in mans:
            e = self.entries.get(rel)
            if e is None or not e[3]:
                continue
            try:
                m = json.loads(self.path(rel).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict):
                continue
            folder = rel.rsplit("/", 1)[0]
            for frel, v in (m.get("files") or {}).items():
                try:
                    size, sha = int(v[0]), str(v[1])
                except (TypeError, ValueError, IndexError):
                    continue
                pe = self.entries.get(f"{folder}/{frel}")
                if pe is not None and not pe[3] and pe[0] == size and sha and not pe[2]:
                    pe[2] = sha

    def save_rels(self) -> set[str]:
        """Card paths of every save the sync looks at (from each game's own rules)."""
        from . import sync
        out: set[str] = set()
        try:
            games = sync.scan_all_games(self.card_root)
        except OSError:
            return out
        for cg in games:
            for sf in cg.save_files():
                try:
                    out.add(self.rel_of(sf.path))
                except ValueError:
                    continue
        return out

    def _rules_key(self) -> list:
        from .version import APP_VERSION
        return [REAL_RULES, APP_VERSION, int(self.meta.get("content_seq") or 0)]

    def _real_wants(self) -> list[str]:
        """Placeholders the rules want real: saves, and what identifies a hand-copied game."""
        from . import plancache, sync
        with plancache.planning_pass():
            want = set(self.save_rels())
            try:
                games = sync.scan_all_games(self.card_root)
            except OSError:
                games = []
            hand: set = set()
            lower = None
            for cg in games:
                if cg.managed:
                    continue
                folder = self.rel_of(cg.path)
                hand.add(folder)
                for name in ("EBOOT.PBP", "RPG_RT.ldb"):
                    if lower is None:
                        lower = {}
                        for r in self.entries:
                            lower.setdefault(r.lower(), r)
                    hit = lower.get(f"{folder}/{name}".lower())
                    if hit:
                        want.add(hit)
                if cg.rom_path is not None:
                    try:
                        want.add(self.rel_of(cg.rom_path))
                    except ValueError:
                        pass
            if hand:
                # what detection reads (LÖVE conf.lua, a cart's text, ini files): the small files of a hand copy
                for r, e in self.entries.items():
                    if e[0] <= SMALL_HAND and not e[3]:
                        parts = r.split("/")
                        if any("/".join(parts[:i]) in hand for i in range(1, len(parts))):
                            want.add(r)
        return [r for r in want if r in self.entries and not self.entries[r][3]]

    def _realize_saves(self, fs: CardFS, force: bool = False) -> None:
        """Saves, and what identifies a hand-copied game (its EBOOT's title + icon, its database / ROM): real.
        Skipped when the shadow is as it was at the last complete pass under the same rules (``content_seq``)."""
        key = self._rules_key()
        if not force and self.meta.get("realized") == key:
            return
        done = True
        for _ in range(3):              # a file fetched now may name more saves (a cart's cartdata, a config)
            want = self._real_wants()
            if not want:
                break
            res = self._pull(fs, want)
            self.generation += 1        # new real copies: plans built before are stale (the rules key holds)
            if res.failed:
                done = False            # (gone meanwhile, a link error): try again next time
                break
        else:
            done = False
        self.meta["realized"] = key if done else None

    def refresh_real(self, fs: CardFS) -> None:
        """Files that the rules now want real (an older shadow, a new rule) and the saves they reveal: fetched.
        Nothing to do (no card read, no replan) when the shadow and the rules are as at the last pass."""
        with self.lock:
            if self.meta.get("realized") == self._rules_key():
                return
            want = [r for r, e in self.entries.items() if not e[3] and wants_real(r, e[0])]
            if want:
                self._pull(fs, want)
                self._bump()
            self._realize_saves(fs, force=True)
            self.save()

    def check_pending(self, fs: CardFS) -> bool:
        """After the launcher applied PSP/PSPURP/pending (it moves files into PSP/GAME/PSPURP and restarts): read
        that folder's own files and the pending folder back. True when it ran."""
        if not self.meta.get("pending_check"):
            return False
        with self.lock:
            from . import pspurp
            home = card_rel(str(pspurp.card_dir(self.card_root).relative_to(self.card_root)))
            tops = [r for r in self.entries if r.startswith(home + "/") and r.count("/") == home.count("/") + 1]
            names = {r.rsplit("/", 1)[1] for r in self.entries if r.startswith(PENDING_DIR + "/")}
            tops += [f"{home}/{n}" for n in names]
            self.verify(fs, [PENDING_DIR] + sorted(set(tops)), full=False)
            self.meta["pending_check"] = any(r.startswith(PENDING_DIR + "/") for r in self.entries)
            self.save()
            return True

    def realize(self, fs: CardFS, rels: Iterable[str]) -> BatchResult:
        """Fetch the real content of placeholders (a game only on the PSP that is copied into the library)."""
        want = [card_rel(r) for r in rels if card_rel(r) in self.entries and not self.entries[card_rel(r)][3]]
        with self.lock:
            res = self._pull(fs, want) if want else BatchResult()
            self._bump()
            self.save()
        return res

    def realize_folder(self, fs: CardFS, folder: str) -> BatchResult:
        f = card_rel(folder)
        return self.realize(fs, [r for r in self.entries if r.startswith(f + "/")])

    def realize_game(self, fs: CardFS, cg) -> BatchResult:
        """Fetch every file a game on the card is made of before it is copied off the shadow (into the library):
        its folder, plus its main file when that lives elsewhere on the card (a cart in a shared roms folder)."""
        res = BatchResult()
        rels: list[str] = []
        for p in (getattr(cg, "path", None), getattr(cg, "rom_path", None)):
            if p is None:
                continue
            try:
                rel = self.rel_of(Path(p))
            except ValueError:
                continue
            if rel and not any(rel == r or rel.startswith(r + "/") for r in rels):
                rels.append(rel)
        with self.lock:
            for rel in rels:
                r = self.realize(fs, [e for e in self.entries if e == rel or e.startswith(rel + "/")])
                res.done += r.done
                res.failed.update(r.failed)
                res.cancelled = res.cancelled or r.cancelled
        return res

    @staticmethod
    def _stats(fs: CardFS, rels: list[str]) -> dict:
        """{rel: FileInfo or None}: one pipelined request when the backend can (the link), else one stat each."""
        many = getattr(fs, "stat_many", None)
        if many is not None and len(rels) > 1:
            return many(rels)
        return {r: fs.stat(r) for r in rels}

    def verify(self, fs: CardFS, scope: Iterable[str] = PREFIXES, progress=None,
               cancel: Optional[Callable[[], bool]] = None, full: bool = True, keep_missing: bool = False) -> dict:
        """Read the card's listing (the "verification manifest") and bring the shadow in line. ``full``: the whole
        card (resets the weekly clock); else only the folders in ``scope`` (after an interrupted replay).
        ``keep_missing``: a scope path that isn't on the card is left alone (else the mirror drops it).
        One stat request for the whole scope, then one listing per folder in it (files need none)."""
        with self.lock:
            self.card_root.mkdir(parents=True, exist_ok=True)
            scope = list(dict.fromkeys(card_rel(s) for s in scope))
            stats = self._stats(fs, scope)
            listing: dict[str, FileInfo] = {}
            for s in scope:
                st = stats.get(s)
                if st is None:                  # gone: the mirror drops it
                    continue
                if st.is_dir:
                    try:
                        listing.update(fs.manifest(s))
                    except PSPURPError:
                        pass
                listing[s] = st                 # a folder itself, or a single file in the scope
            self._note_trash(listing, scope)
            listing = {r: fi for r, fi in listing.items() if not cfs.in_trash(r)}
            if keep_missing:
                scope = [s for s in scope if stats.get(s) is not None]
            out = self._mirror(fs, listing, scope, progress, cancel) if scope else \
                {"pulled": 0, "placeholders": 0, "dropped": 0, "changed": False}
            if full:
                self.meta.update(verified_ts=time.time(), verified_via=fs.kind, needs_verify=False, label=fs.label)
            if self.meta.get("reread"):          # folders this read covered need no deferred re-read
                done = [card_rel(s).lower() for s in scope]
                left = [r for r in self.meta["reread"]
                        if not any(d in ("", ".") or r.lower() == d or r.lower().startswith(d + "/") for d in done)]
                if left:
                    self.meta["reread"] = left
                else:
                    self.meta.pop("reread", None)
            self.save()
            return out

    # ---- trashed folders (removed with one rename, freed later) -----------------------------------------------
    def reclaim(self, fs: CardFS, stop=lambda: False, max_files: int = 64) -> bool:
        """One step of freeing the oldest trashed folder (see cardfs.reclaim_step). True when no trash is left."""
        trash = self.meta.get("trash") or {}
        if not trash:
            return True
        cands = self._reclaimable()
        if not cands or stop():
            return False
        rel = cands[0]
        try:
            done = cfs.reclaim_step(fs, rel, max_files)
        except cfs.ReclaimStuck as e:
            self._reclaim_failed(rel, str(e))
            return False
        with self.lock:               # (a sync may have trashed more meanwhile)
            fails = self.meta.get("trash_fail") or {}
            if rel in fails:          # it moved again: a fresh count
                self.meta["trash_fail"] = {k: v for k, v in fails.items() if k != rel}
            if not done:
                return False
            left = {k: v for k, v in (self.meta.get("trash") or {}).items() if k != rel}
            self.meta["trash"] = left
            self.save()
        return not left

    def _reclaimable(self, now: Optional[float] = None) -> list[str]:
        """Trashed folders a reclaim step may work on now (not waiting after a step that freed nothing)."""
        now = time.time() if now is None else now
        fails = self.meta.get("trash_fail") or {}
        return [r for r in (self.meta.get("trash") or {}) if float((fails.get(r) or {}).get("after", 0)) <= now]

    def reclaimable(self) -> bool:
        return bool(self._reclaimable())

    def _reclaim_failed(self, rel: str, why: str) -> None:
        """A reclaim step of ``rel`` freed nothing: wait before the next try (others go first); after TRASH_TRIES
        it's given up: out of the trash (its space counts as used again), listed in ``stuck_trash()``."""
        with self.lock:
            fails = dict(self.meta.get("trash_fail") or {})
            n = int((fails.get(rel) or {}).get("n", 0)) + 1
            trash = dict(self.meta.get("trash") or {})
            if n >= TRASH_TRIES:
                fails.pop(rel, None)
                self.meta["trash_stuck"] = {**(self.meta.get("trash_stuck") or {}), rel: int(trash.pop(rel, 0))}
                self.meta["trash"] = trash
            else:
                fails[rel] = {"n": n, "after": time.time() + TRASH_RETRY_S * (2 ** (n - 1)), "why": why[:200]}
            self.meta["trash_fail"] = fails
            self.save()

    def stuck_trash(self) -> dict:
        """Trashed folders given up on ({rel: bytes}): their files stay on the card (delete them over USB storage)."""
        return dict(self.meta.get("trash_stuck") or {})

    def _reclaim_for(self, fs: CardFS, need: int, stop) -> None:
        """Writes that need the space of trashed folders: those are freed first (the plan counted them as free)."""
        if not need or not self.meta.get("trash"):
            return
        try:
            for _ in range(100):          # 25600 files at most; a folder that won't go stays for the background
                if not self.reclaimable() or stop():
                    return
                free = fs.free_bytes()
                if free is not None and need + TRASH_ROOM <= free:
                    return
                self.reclaim(fs, stop, 256)
        except (OSError, PSPURPError):
            pass              # the writes' own space check reports it

    def _trash_folders(self, fs: CardFS, ops: "Ops", wp: "WritePlan", res: "ReplayResult", stop, blocked) -> set:
        """Game folders that go whole (every file deleted, nothing written there): over pspurp-link one rename into a
        hidden sibling each (~0.2 s whatever the size, HW 2026-12-11) instead of a delete per file (~40 ms each on
        a full card); PendingChanges frees their files later, idle, while the launcher runs. Only when this replay's
        own writes fit the free space without them. Returns the folders trashed (their deletes are done)."""
        if getattr(fs, "kind", "") != "link" or not wp.deletes or stop():
            return set()
        dels = {o.rel for o in wp.deletes}
        written = [o.rel for o in wp.pushes + wp.finals + wp.mkdirs + ops.moves + ops.copies] + \
                  [o.old for o in ops.moves + ops.copies] + [f for f, _i, _r in wp.installs]
        cands: list[str] = []
        for o in sorted(ops.rmdirs, key=lambda o: o.rel.count("/")):
            f = o.rel
            if not f.lower().startswith("psp/game/") or f.count("/") < 2 or blocked(f) or cfs.in_trash(f):
                continue
            if any(f.startswith(c + "/") for c in cands):
                continue
            files = [r for r in self.entries if r.startswith(f + "/")]
            if len(files) < TRASH_MIN_FILES or not all(r in dels for r in files):
                continue
            if any(w and (w == f or w.startswith(f + "/")) for w in written):
                continue
            cands.append(f)
        if not cands:
            return set()
        need = sum(int(o.size or 0) for o in wp.order())
        if need:
            try:
                free = fs.free_bytes()
            except (OSError, PSPURPError):
                free = None
            if free is None or need + TRASH_ROOM > free:
                return set()          # the writes need that space now: deleted file by file as before
        done: set = set()
        for f in cands:
            if stop():
                break
            try:
                # names no PSP program opens (a computer copied them, #94) can't be freed from the trash either: such
                # a folder goes file by file and stays, reported (_left_behind). One listing (~20 ms per folder).
                fs.manifest(f)
                if any(x.startswith(f + "/") for x in (getattr(fs, "foreign_names", None) or [])):
                    continue
                t = cfs.trash_folder(fs, f)
            except (OSError, PSPURPError):
                continue              # (the per-file deletes below take it)
            nbytes = sum(int(v[0]) for r, v in self.entries.items() if r.startswith(f + "/"))
            with self.lock:
                self.meta["trash"] = {**(self.meta.get("trash") or {}), t: nbytes}
            done.add(f)
            # the XMB lists any PSP/GAME folder with an EBOOT.PBP (the trash is a sibling: the PSP can't rename
            # across folders): that file goes now (~40 ms), the rest later
            eboots = [t + r[len(f):] for r in self.entries if r.startswith(f + "/") and r.count("/") == f.count("/") + 1
                      and r.rsplit("/", 1)[1].lower() == "eboot.pbp"]
            if eboots:
                try:
                    fs.delete_batch(eboots)
                except (OSError, PSPURPError):
                    pass              # (reclaim takes it)
        if done:
            gone = [o for o in wp.deletes if any(o.rel.startswith(f + "/") for f in done)]
            res.written += [o.rel for o in gone]
            wp.deletes = [o for o in wp.deletes if o not in gone]
        return done

    def trash_bytes(self) -> int:
        """Bytes in trashed folders not freed yet: card space the sync counts as free."""
        return sum(int(b) for b in (self.meta.get("trash") or {}).values())

    def _note_trash(self, listing: dict, scope: Iterable[str]) -> None:
        """The trashed folders a card listing of ``scope`` shows: freed later, also ones the shadow lost track of;
        a known one the listing no longer shows is gone (freed meanwhile, e.g. over USB storage)."""
        scope = [card_rel(s) for s in scope]
        found: dict[str, int] = {}
        for r, fi in listing.items():
            if not cfs.in_trash(r):
                continue
            parts = r.split("/")
            top = "/".join(parts[:next(i for i, p in enumerate(parts) if cfs.TRASH_TAG in p) + 1])
            found[top] = found.get(top, 0) + (0 if fi.is_dir else fi.size)
        def out_of_scope(d: dict) -> dict:
            return {k: v for k, v in d.items() if not any(k == s or k.startswith(s + "/") for s in scope)}
        stuck = self.meta.get("trash_stuck") or {}
        stuck_found = {k: found.pop(k) for k in list(found) if k in stuck}   # given up: stays out of the trash
        if stuck or stuck_found:
            self.meta["trash_stuck"] = {**out_of_scope(stuck), **stuck_found}
        self.meta["trash"] = {**out_of_scope(self.meta.get("trash") or {}), **found}
        fails = self.meta.get("trash_fail") or {}
        if fails:
            self.meta["trash_fail"] = {k: v for k, v in fails.items() if k in self.meta["trash"]}

    def defer_reread(self, folders: Iterable[str]) -> None:
        """A sync stopped before it wrote anything: what its shadow run changed is read back from the card later
        (:meth:`reread_deferred`, before the next plan), so Stop doesn't wait for a read over the link. Until
        then the shadow doesn't know those folders (commit dropped them)."""
        with self.lock:
            self.meta["reread"] = sorted(set(self.meta.get("reread") or []) | {f for f in folders if f})
            self.save()

    def reread_deferred(self, fs: CardFS) -> bool:
        """Read the folders :meth:`defer_reread` left back from the card. True when there were any."""
        with self.lock:
            folders = list(self.meta.get("reread") or [])
            if not folders:
                return False
            self.verify(fs, folders, full=False)
            self.meta.pop("reread", None)
            self.save()
            return True

    # ---- the PSP's change journal ----------------------------------------------------------------------------
    def apply_journal(self, fs: CardFS, journal, card_id: str = "") -> bool:
        """Apply what the PSP changed since the last connect (``journal``: link_state.Journal, or a list of
        entries). False: history was lost (new journal id, ``lost=``, a seq gap) or the card is another one; the
        caller verifies the whole card instead."""
        from .link_state import Journal, parse_journal
        if not isinstance(journal, Journal):
            journal = parse_journal(list(journal)) if journal and isinstance(journal[0], dict) else \
                Journal(entries=list(journal), seqs=[e.seq for e in journal],
                        head=max((e.seq for e in journal), default=0))
        with self.lock:
            if card_id and self.meta.get("card_id") and card_id != self.meta["card_id"]:
                return False
            if journal.id and self.meta.get("journal_id") and journal.id != self.meta["journal_id"]:
                return False
            last = int(self.meta.get("journal_seq") or 0)
            if journal.lost and journal.lost > last:
                return False
            if last and journal.base > last:
                return False
            newer = sorted(s for s in journal.seqs if s > last)
            if not newer:
                return True
            if last and newer != list(range(last + 1, last + 1 + len(newer))):
                return False            # a torn or missing line: not every change is known
            entries = [e for e in journal.entries if e.seq > last]
            replay_dirs: list[str] = []
            pull: list[str] = []
            placed: list[str] = []
            touched: set = set()
            for e in entries:
                if e.src == "link":
                    continue
                rel = e.path
                if not rel or not any(rel == p or rel.startswith(p + "/") for p in PREFIXES):
                    continue
                if e.op == "play":
                    replay_dirs.append(rel)      # a finished session: its run log (and anything else) re-read
                    continue
                touched.add(rel)
                if e.op == "write":
                    if e.size <= REAL_MAX or wants_real(rel, e.size):
                        pull.append(rel)
                    else:
                        write_placeholder(self.path(rel), rel, e.size, "", e.t or None)
                        self.entries[rel] = [e.size, e.t, "", False]
                        placed.append(rel)
                elif e.op == "delete":
                    self.path(rel).unlink(missing_ok=True)
                    self.entries.pop(rel, None)
                    pull = [r for r in pull if r != rel]
                    placed = [r for r in placed if r != rel]
                elif e.op == "mkdir":
                    self.path(rel).mkdir(parents=True, exist_ok=True)
                elif e.op == "rmdir":
                    shutil.rmtree(self.path(rel), ignore_errors=True)
                    for r in [r for r in self.entries if r.startswith(rel + "/")]:
                        del self.entries[r]
                elif e.op == "rename" and e.to:
                    src, dst = self.path(rel), self.path(e.to)
                    if src.exists():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(src, dst)
                    for r in [r for r in self.entries if r == rel or r.startswith(rel + "/")]:
                        self.entries[e.to + r[len(rel):]] = self.entries.pop(r)
                    ren = lambda r: e.to + r[len(rel):] if (r == rel or r.startswith(rel + "/")) else r  # noqa: E731
                    pull, placed = [ren(r) for r in pull], [ren(r) for r in placed]
                    touched.add(e.to)
            pull = list(dict.fromkeys(pull))
            if pull:
                res = self._pull(fs, pull)
                for rel in res.failed:          # gone again before we could read it
                    self.path(rel).unlink(missing_ok=True)
                    self.entries.pop(rel, None)
            placed = [r for r in dict.fromkeys(placed) if r in self.entries]
            if placed:
                # the card's own size + time (the journal's is the PSP clock when it noticed): else the next read
                # of that folder takes every such file for a change
                try:
                    got = self._stats(fs, placed)
                except (OSError, PSPURPError):
                    got = {}
                for rel in placed:
                    if rel not in got:
                        continue
                    fi = got[rel]
                    if fi is None or fi.is_dir:
                        self.path(rel).unlink(missing_ok=True)
                        self.entries.pop(rel, None)
                    elif (fi.size, fi.mtime) != tuple(self.entries[rel][:2]):
                        write_placeholder(self.path(rel), rel, fi.size, "", fi.mtime)
                        self.entries[rel] = [fi.size, fi.mtime, "", False]
            if touched:
                self._bump()
                self._shas_from_manifests(touched)
                self._realize_saves(fs)
            if replay_dirs:     # one stat request for all, a listing per folder still there
                self.verify(fs, list(dict.fromkeys(replay_dirs)), full=False, keep_missing=True)
            self.meta["journal_seq"] = max(newer)
            if journal.id:
                self.meta["journal_id"] = journal.id
            if card_id:
                self.meta["card_id"] = card_id
            self.save()
            return True

    def set_journal_seq(self, seq: int, card_id: str = "", journal_id: str = "") -> None:
        self.meta["journal_seq"] = int(seq)
        if journal_id:
            self.meta["journal_id"] = journal_id
        if card_id:
            self.meta["card_id"] = card_id
        self.save()

    # ---- running the sync on it -------------------------------------------------------------------------------
    def walk(self) -> dict[str, Snap]:
        out: dict[str, Snap] = {}
        if not self.card_root.is_dir():
            return out
        stack = [str(self.card_root)]
        while stack:
            d = stack.pop()
            for e in os.scandir(d):
                st = e.stat(follow_symlinks=False)
                rel = self._rel_str(e.path)
                if e.is_dir(follow_symlinks=False):
                    out[rel] = Snap(st.st_ino, 0, st.st_mtime_ns, True)
                    stack.append(e.path)
                elif not e.name.endswith(cfs.PART_SUFFIX):
                    out[rel] = Snap(st.st_ino, st.st_size, st.st_mtime_ns, False)
        return out

    @contextlib.contextmanager
    def capture(self, free: Optional[int] = None, total: Optional[int] = None, launcher_running: bool = False):
        """Run sync code against the shadow: big copies are recorded, free space is the PSP's. Yields the recorder;
        the caller diffs :meth:`walk` before/after."""
        from . import card as cardmod, sync
        rec = _Recorder(self)
        key = str(self.card_root)
        marker = self.path(SESSION_MARKER)
        made_marker = False
        if launcher_running and not marker.exists():
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("pspurp-link\n")      # the launcher runs: its own folder's files go to pending/
            made_marker = True
        prev = getattr(sync._COPY_REDIRECT, "fn", None)
        sync._COPY_REDIRECT.fn = rec.copy
        if free is not None:
            cardmod.SPACE_OVERRIDES[key] = (int(free), int(total or free))
        try:
            yield rec
        finally:
            sync._COPY_REDIRECT.fn = prev
            cardmod.SPACE_OVERRIDES.pop(key, None)
            if made_marker:
                marker.unlink(missing_ok=True)

    def diff(self, before: dict[str, Snap], after: dict[str, Snap], rec: _Recorder) -> Ops:
        import hashlib
        ops = Ops()
        ignore = {SESSION_MARKER}
        # a rename keeps inode, size and time; a new file may reuse a freed inode, never all three
        by_ino = {(s.ino, s.size, s.mtime_ns): rel for rel, s in before.items() if not s.is_dir}
        gone_files = {r for r, s in before.items() if not s.is_dir and r not in after}
        moved_from: set[str] = set()
        file_moves: list[tuple[str, str]] = []
        for rel, s in sorted(after.items()):
            if s.is_dir or rel in ignore:
                continue
            b = before.get(rel)
            if b is not None and not b.is_dir and (b.ino, b.size, b.mtime_ns) == (s.ino, s.size, s.mtime_ns):
                continue
            p = self.path(rel)
            mtime = s.mtime_ns / 1e9
            if rel in rec.pushes:
                sf = rec.pushes[rel]
                ops.pushes.append(Op("push", rel, src=Path(sf.src), size=sf.size, sha=sf.sha, mtime=mtime,
                                     placeholder=True))
                continue
            old = by_ino.get((s.ino, s.size, s.mtime_ns))
            if old is not None and old != rel and old in gone_files:
                file_moves.append((old, rel))
                moved_from.add(old)
                continue
            info = placeholder_info(p)
            if info is not None:
                if info.get("rel"):
                    ops.copies.append(Op("copy", rel, old=info["rel"], size=s.size, sha=info.get("sha", ""),
                                         mtime=mtime, placeholder=True))
                continue
            data = p.read_bytes()
            op = Op("push", rel, src=p, size=len(data), sha=hashlib.sha256(data).hexdigest(), mtime=mtime)
            (ops.finals if rel.rsplit("/", 1)[-1].lower() in FINAL_NAMES else ops.pushes).append(op)
        # whole folders that moved (a hand copy taken over, a layout switch): one rename on the card
        old_dirs = {r for r, s in before.items() if s.is_dir and r not in after}
        new_dirs = {r for r, s in after.items() if s.is_dir and r not in before}
        dir_moves: list[tuple[str, str]] = []
        for od in sorted(old_dirs, key=lambda r: r.count("/")):
            if any(od.startswith(m[0] + "/") for m in dir_moves):
                continue
            inside = [(o, n) for o, n in file_moves if o.startswith(od + "/")]
            if not inside:
                continue
            nd = inside[0][1][:len(inside[0][1]) - len(inside[0][0]) + len(od)]
            if nd not in new_dirs or any(n != nd + o[len(od):] for o, n in inside):
                continue
            left = [r for r, s in before.items() if r.startswith(od + "/") and not s.is_dir and r not in moved_from]
            if left:
                continue          # some of it was deleted, not moved: file by file
            dir_moves.append((od, nd))
        for od, nd in dir_moves:
            ops.moves.append(Op("move", nd, old=od))
        for o, n in file_moves:
            if not any(o.startswith(od + "/") for od, _ in dir_moves):
                ops.moves.append(Op("move", n, old=o))
        moved_dirs_old = {od for od, _ in dir_moves}
        moved_dirs_new = {nd for _, nd in dir_moves}

        def under(rel: str, dirs: set) -> bool:
            return any(rel == d or rel.startswith(d + "/") for d in dirs)

        for rel in sorted(gone_files - moved_from):
            if rel in ignore or under(rel, moved_dirs_old):
                continue
            ops.deletes.append(Op("delete", rel))
        for rel in sorted(new_dirs, key=lambda r: r.count("/")):
            if not under(rel, moved_dirs_new):
                ops.mkdirs.append(Op("mkdir", rel))
        for rel in sorted(old_dirs, key=lambda r: r.count("/"), reverse=True):
            if not under(rel, moved_dirs_old):
                ops.rmdirs.append(Op("rmdir", rel))
        return ops

    def replay(self, fs: CardFS, ops: Ops, protected: Iterable[str] = (), on_bytes=None,
               cancelled: Optional[Callable[[], bool]] = None) -> ReplayResult:
        """Write ``ops`` onto the card. Folders in ``protected`` (the running game's) are left alone; their rels
        come back in ``skipped`` and the shadow re-reads them from the card."""
        from . import sync, systems
        res = ReplayResult()
        prot = [card_rel(p).lower() for p in protected if p]

        def blocked(*rels: str) -> bool:
            return any(r and any(r.lower() == p or r.lower().startswith(p + "/") for p in prot) for r in rels)

        def keep(op: Op) -> bool:
            if blocked(op.rel, op.old):
                res.skipped.append(op.rel)
                if op.old:
                    res.skipped.append(op.old)
                return False
            return True

        def stop() -> bool:
            return bool(cancelled and cancelled())

        def fail(rel: str, msg: str) -> None:
            res.failed[rel] = msg

        for op in [o for o in ops.copies if keep(o)]:
            try:
                fs.copy(op.old, op.rel)
                res.written.append(op.rel)
            except (OSError, PSPURPError) as e:
                fail(op.rel, str(e))
        for op in [o for o in ops.moves if keep(o)]:
            try:
                fs.rename(op.old, op.rel)
                res.written.append(op.rel)
            except (OSError, PSPURPError) as e:
                fail(op.rel, str(e))
        for o in ops.pushes + ops.finals + ops.deletes + ops.mkdirs:
            keep(o)                       # records the skipped ones
        wp = plan_writes(ops, self.entries, lambda r: blocked(r), hasattr(fs, "install_folder"))
        self._reclaim_for(fs, sum(int(o.size or 0) for o in wp.order()), stop)
        trashed = self._trash_folders(fs, ops, wp, res, stop, blocked)
        pushes, finals, deletes = wp.pushes, wp.finals, wp.deletes
        # provisional manifests: a folder that gets new data is marked "ours, not complete" first, so a stop
        # half-way shows as Outdated (never as a complete game with old files)
        data_dirs = {o.rel.rsplit("/", 1)[0] for o in pushes}
        prov: list[PushItem] = []
        free_first: list[str] = []
        for op in finals:
            folder, name = op.rel.rsplit("/", 1) if "/" in op.rel else ("", op.rel)
            if name.lower() != sync.MANIFEST or not any(d == folder or d.startswith(folder + "/") for d in data_dirs):
                continue
            try:
                m = json.loads(Path(op.src).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict) or "files" not in m:
                continue
            new_rels = {o.rel[len(folder) + 1:] for o in pushes if o.rel.startswith(folder + "/")}
            m["build_hash"] = ""
            m["files"] = {r: ([v[0], ""] if r in new_rels else v) for r, v in (m.get("files") or {}).items()}
            prov.append(PushItem(op.rel, json.dumps(m, indent=1, ensure_ascii=False).encode("utf-8"), force=True))
            # game files replaced in a folder under a provisional manifest go first (the card never holds both)
            sysm = systems.get(str(m.get("system", "rpgmaker")))
            for o in pushes:
                r = o.rel[len(folder) + 1:] if o.rel.startswith(folder + "/") else None
                # never our own files: the old link / launcher stays until its replacement is complete
                if r and r in m["files"] and not sync.is_save(r) and not sysm.is_user_file(r) and o.rel in self.entries \
                        and not self_files.is_self(o.rel):
                    free_first.append(o.rel)
        if (not wp.installs and not wp.mkdirs and (prov or pushes or finals or deletes or free_first) and not stop()
                and getattr(fs, "can_stream", None) is not None and fs.can_stream()):
            # pspurp-link v5: the whole update in ONE stream (same order and rules as the steps below)
            self._replay_stream(fs, prov, deletes, free_first, pushes, finals, res, on_bytes, cancelled, self.entries)
            prov, deletes, free_first, pushes, finals = [], [], [], [], []
        if prov and not stop():
            try:
                r = fs.push_batch(prov, cancelled=cancelled)
                res.failed.update(r.failed)
                if r.cancelled:
                    res.cancelled = True
            except (OSError, PSPURPError) as e:
                res.error = str(e) or "Writing to the PSP failed."
                res.failed.update({it.rel: res.error for it in prov})
                res.cancelled = True
        if not res.cancelled and not stop():
            if deletes or free_first:
                r = fs.delete_batch([o.rel for o in deletes] + free_first)
                res.failed.update(r.failed)
                res.written += [o.rel for o in deletes if o.rel not in r.failed]
            if wp.mkdirs:
                try:
                    fs.mkdirs([o.rel for o in wp.mkdirs])
                except (OSError, PSPURPError) as e:
                    fail("folders", str(e))
        many = getattr(fs, "install_folders", None)
        for chunk in _install_chunks(wp.installs, many is not None):
            if res.cancelled or stop():
                res.cancelled = True
                break
            groups = [(folder, [PushItem(o.rel, Path(o.src), o.size, o.sha, o.mtime) for o in items], replace)
                      for folder, items, replace in chunk]
            cb = _BatchBytes(on_bytes, sum(o.size or 0 for _f, items, _r in chunk for o in items))
            try:
                if many is not None and len(groups) > 1:   # every game in one stream (pspurp-link)
                    rs = many(groups, on_bytes=cb.call, cancelled=cancelled)
                else:
                    rs = [fs.install_folder(g[0], g[1], replace=g[2], on_bytes=cb.call, cancelled=cancelled)
                          for g in groups]
            except (OSError, PSPURPError) as e:
                res.error = str(e) or "Writing to the PSP failed."
                res.failed.update({o.rel: res.error for _f, items, _r in chunk for o in items})
                res.cancelled = True          # stop here; what wasn't written is read back from the card
                break
            for (folder, items, replace), r in zip(chunk, rs):
                res.written += r.done
                res.failed.update(r.failed)
                if r.cancelled:
                    res.cancelled = True
            if not res.cancelled:
                cb.finish()
                if r.ok:
                    if replace:
                        res.written += [o.rel for o in ops.deletes if o.rel.startswith(folder + "/")]
                    try:      # FAT stamps the PSP's own clock on files written without a time: remember those
                        for rel, fi in fs.manifest(folder).items():
                            if not fi.is_dir:
                                res.mtimes[rel] = fi.mtime
                    except (OSError, PSPURPError):
                        pass
        for stage in ("data", "final"):
            if res.cancelled or stop():
                res.cancelled = True
                break
            batch = pushes if stage == "data" else finals
            # a file the shadow has (other content: that's why it is pushed) is always sent; size + mtime may match
            # by chance (archives with fixed dates, two edits within FAT's 2 s): only new files may be skipped (resume)
            items = [PushItem(o.rel, Path(o.src), o.size, o.sha, o.mtime, force=o.rel in self.entries) for o in batch]
            cb = _BatchBytes(on_bytes, sum(o.size or 0 for o in batch))
            try:
                r = fs.push_batch(items, on_bytes=cb.call, cancelled=cancelled)
            except (OSError, PSPURPError) as e:
                res.error = str(e) or "Writing to the PSP failed."
                res.failed.update({o.rel: res.error for o in batch})
                res.cancelled = True
                break
            res.written += r.done
            res.failed.update(r.failed)
            if r.cancelled:
                res.cancelled = True
            else:
                cb.finish()
            if stage == "data" and r.failed:
                # a game whose data didn't arrive keeps its provisional manifest (Outdated), never the final one
                finals = [o for o in finals if not any(f.startswith(o.rel.rsplit("/", 1)[0] + "/") for f in r.failed)]
        # self-check: folders put in place in one step must really be there (never trust a rename's "ok" alone)
        for folder in [f for f, _i, _r in wp.installs] + [o.rel for o in ops.moves]:
            if folder not in res.written and not any(w.startswith(folder + "/") for w in res.written):
                continue
            try:
                there = fs.stat(folder) is not None
            except (OSError, PSPURPError):
                there = False
            if not there:
                lost = [w for w in res.written if w == folder or w.startswith(folder + "/")]
                res.written = [w for w in res.written if w not in lost]
                for w in lost or [folder]:
                    res.failed[w] = f"“{folder}” isn't on the PSP after writing it."
        rmdirs = [o for o in ops.rmdirs if not any(o.rel == t or o.rel.startswith(t + "/") for t in trashed)]
        if not res.cancelled and rmdirs:
            gone = [o.rel for o in rmdirs if keep(o)]
            try:
                fs.rmdirs(gone)
            except (OSError, PSPURPError):
                pass
            res.left = _left_behind(fs, gone)
        try:
            fs.flush()
        except (OSError, PSPURPError):
            pass
        return res

    @staticmethod
    def _replay_stream(fs, prov, deletes, free_first, pushes, finals, res: "ReplayResult", on_bytes, cancelled,
                       entries=None) -> None:
        """Provisional manifests, deletes (+ replaced game files first), files, final manifests in one stream. A final
        manifest is written only when nothing before it failed (link PF_IFOK): a game whose files didn't all arrive
        keeps its provisional manifest (Outdated), as with the separate steps."""
        def item(o) -> PushItem:
            return PushItem(o.rel, Path(o.src), o.size, o.sha, o.mtime, force=o.rel in (entries or {}))
        try:
            rp, rd, rdata, rfin = fs.push_stream(prov, [o.rel for o in deletes] + free_first,
                                                 [item(o) for o in pushes], [item(o) for o in finals],
                                                 on_bytes=on_bytes, cancelled=cancelled)
        except (OSError, PSPURPError) as e:
            res.error = str(e) or "Writing to the PSP failed."
            res.failed.update({o.rel: res.error for o in pushes + finals})
            res.failed.update({it.rel: res.error for it in prov})
            res.cancelled = True          # what wasn't written is read back from the card
            return
        dels = {o.rel for o in deletes}
        res.failed.update(rp.failed)
        res.written += [r for r in rd.done if r in dels]
        res.failed.update({r: m for r, m in rd.failed.items() if r in dels})
        res.written += rdata.done + rfin.done
        res.failed.update(rdata.failed)
        res.failed.update(rfin.failed)
        if any(x.cancelled for x in (rp, rd, rdata, rfin)):
            res.cancelled = True

    def commit(self, ops: Ops, res: ReplayResult) -> list[str]:
        """After a replay: the shadow index learns what was written. Returns the folders to re-read from the card
        (skipped or failed ops, a cancelled replay)."""
        with self.lock:
            done = set(res.written)
            for op in ops.moves:
                if op.rel in done:
                    for r in [r for r in self.entries if r == op.old or r.startswith(op.old + "/")]:
                        self.entries[op.rel + r[len(op.old):]] = self.entries.pop(r)
            for op in ops.deletes:
                self.entries.pop(op.rel, None)
            for op in ops.copies + ops.pushes + ops.finals:
                if op.rel not in done:
                    continue
                mt = res.mtimes.get(op.rel, op.mtime or time.time())
                real = not op.placeholder
                if op.placeholder and op.kind == "push" and op.src is not None and wants_real(op.rel, op.size):
                    try:            # a file the rules want real (a PICO-8 cart): its local source is right here
                        shutil.copyfile(op.src, self.path(op.rel))
                        real = True
                    except OSError:
                        pass
                self.entries[op.rel] = [op.size, mt, op.sha, real]
                if op.rel in res.mtimes:
                    try:
                        os.utime(self.path(op.rel), (mt, mt))
                    except OSError:
                        pass
            # files the run wrote but the replay didn't confirm: read them back from the card
            redo = set(res.skipped) | set(res.failed)
            if res.cancelled:
                redo |= {o.rel for o in ops.all() if o.rel not in done}
            for rel in redo:
                # what the run left in the shadow there isn't on the card: forget it, the re-read brings the truth
                self.entries.pop(rel, None)
                self.path(rel).unlink(missing_ok=True) if self.path(rel).is_file() else None
            if any(r.startswith(PENDING_DIR + "/") for r in done):
                self.meta["pending_check"] = True   # the launcher moves these into place: read them back later
            self._shas_from_manifests()
            self._bump()
            self.save()
            folders = sorted({r.rsplit("/", 1)[0] if "/" in r else r for r in redo if r})
            return folders


# ---- timed spans in the desktop log (core/perf.py) ----
from . import perf as _perf  # noqa: E402
ShadowCard.verify = _perf.timed("check", lambda self, fs, scope=PREFIXES, *a, **kw: {
    "scope": len(list(scope)) if not isinstance(scope, str) else 1})(ShadowCard.verify)
ShadowCard._mirror = _perf.timed("mirror", lambda self, fs, listing, *a, **kw: {"files": len(listing)})(ShadowCard._mirror)
ShadowCard.replay = _perf.timed("replay")(ShadowCard.replay)
