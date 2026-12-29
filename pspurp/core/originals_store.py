"""Original downloads kept in another folder (a second disk, a server), so they take no room on this PC.

The library keeps the game as it was added (``games/<id>/source``, Godot games) only to convert it again. With this
switched on each of them is one zip in the owner's folder, and the entry has ``originals-away.json`` instead: which
folder (its id), which zip, and size + SHA-256 of every file. Everything else of the library stays where it is.

* ``source/`` is always complete: it comes and goes by one rename. While it is there it counts, whatever else exists.
* The zip is written, read back and checked, then the record is written, and only then ``source/`` goes. Cut off
  anywhere, one complete copy is left and the next move goes on from there.
* The folder is known by the id in its marker file, never by its path alone; it is made once, when it is picked.
* PSPURP never deletes a zip there by itself: a copy of the library, or a clone of the PC, may still name it, and nothing
  can tell. Settings shows what no known library needs, and only the owner deletes it (:func:`discard`). Every zip has a
  name of its own, never one that was there before.
* One PSPURP at a time moves, brings back, restores or moves the library (:func:`library_lock`).
* Only a process of its own touches that folder (:mod:`originals_worker`), and only for a move or when the owner has a
  game converted again: never a sync, the start or the library list. What those need to know is in the record.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional

from . import romanize, there
from .errors import Cancelled, PSPURPError
from .lease import Lease, LeaseLost
from .jobs import CancelToken, ProgressFn, Reporter, check
from .originals_worker import AWAY, CHANGED, FULL, GONE, OTHER

SOURCE = "source"                        # games/<id>/source (godot_convert.SOURCE_DIR)
RECORD = "originals-away.json"           # in the entry, in place of source/
HOLDER = "originals-holder.json"         # in the library: what it is called in the folder's list, and what is noted there
LOCK = "originals.lock"                  # in <library>/tmp
ANSWER_S = 12.0                          # a folder that says nothing for this long isn't there
STALL_S = 120.0                          # ... in the middle of a copy (a slow disk writing what it got)
KEEP_FREE = 200 << 20                    # left free on this PC when originals come back

_moving = threading.Lock()               # one move at a time
_stuck: list[tuple[str, subprocess.Popen]] = []      # killed, but a dead disk holds them
STUCK_MAX = 3
UNREADABLE = "unreadable"                # ... a record in this library is damaged
BUSY = "busy"                            # OriginalsError.kind: another PSPURP moves them


class OriginalsError(PSPURPError):
    """The folder with the originals couldn't be used. ``kind``: one of originals_worker's."""

    def __init__(self, msg: str, kind: str = "failed") -> None:
        super().__init__(msg)
        self.kind = kind


@dataclass(frozen=True)
class Store:
    dir: str
    id: str


@dataclass
class Status:
    here: int = 0                # games whose original is on this PC
    here_bytes: int = 0
    shared_bytes: int = 0        # of those: also held by another folder on this disk (hard links)
    away: int = 0
    away_bytes: int = 0
    store: Optional[Store] = None    # the folder of those (for settings that forgot it)


@dataclass
class MoveResult:
    moved: list[str] = field(default_factory=list)                   # game ids
    failed: list[tuple[str, str]] = field(default_factory=list)      # (title, why)
    freed: int = 0
    shared: int = 0              # bytes that stay taken: another folder holds the same files (hard links)
    left: int = 0
    stopped: str = ""            # why the rest wasn't tried ("" = all were)


# ---- what is where (this PC only) ------------------------------------------------------------------------------
def read_record(entry: Path, sure: bool = False) -> dict:
    """The record of an original kept elsewhere, {} without a usable one. ``sure``: something is deleted or replaced
    by the answer, so a record that is there but can't be read raises (OSError)."""
    try:
        return parse_record(there.read_bytes(Path(entry) / RECORD) or b"")
    except OSError:
        if sure:
            raise
        return {}


def parse_record(data: bytes) -> dict:
    try:
        d = json.loads(data)
        if isinstance(d, dict) and d.get("store") and _safe_name(d.get("archive")) and isinstance(d.get("files"), dict):
            return d
    except ValueError:
        pass
    return {}


def _safe_name(n) -> bool:
    return isinstance(n, str) and n.endswith(".zip") and not re.search(r'[/\\:]|^\.', n)


def away(entry: Path, sure: bool = False) -> dict:
    """:func:`read_record` when the original is only there (``source/`` counts first)."""
    return {} if (there.is_dir if sure else Path.is_dir)(Path(entry) / SOURCE) else read_record(entry, sure)


def store_for(settings) -> Optional[Store]:
    return Store(settings.originals_dir, settings.originals_id) \
        if settings.originals_dir and settings.originals_id else None


def place_of(rec: dict) -> Store:
    """Where a record's folder is now: the settings know when it is reached by another path than back then."""
    from .settings import Settings
    st = store_for(Settings.load())
    return st if st is not None and st.id == rec["store"] else Store(str(rec.get("dir") or ""), str(rec["store"]))


def _is_here(lib, rec) -> bool:
    """The original is on this PC. (A game freed since may have a rest of it: the state is saved before the files go.)"""
    return getattr(rec, "files_state", "full") == "full" and (lib.entry_dir(rec.id) / SOURCE).is_dir()


def status(lib) -> Status:
    out = Status()
    for rec in lib.games():
        entry = lib.entry_dir(rec.id)
        if _is_here(lib, rec):
            out.here += 1
            for d, _dirs, files in os.walk(entry / SOURCE):
                for n in files:
                    try:
                        st = os.lstat(os.path.join(d, n))
                    except OSError:
                        continue
                    out.here_bytes += st.st_size
                    out.shared_bytes += st.st_size if st.st_nlink > 1 else 0
        elif a := read_record(entry):
            out.store = out.store or place_of(a)
            out.away += 1
            out.away_bytes += int(a.get("bytes") or 0)
    return out


def _write_durable(f: Path, data) -> None:
    from .library import replace_retry
    from .originals_worker import _sync, _sync_dir
    tmp = f.with_name(f.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as o:
            json.dump(data, o)
            _sync(o)
        replace_retry(tmp, f)
    finally:
        tmp.unlink(missing_ok=True)
    _sync_dir(f.parent)


# ---- this library in the folder's list -------------------------------------------------------------------------
def _place(root: Path) -> str:
    """This library as opposed to a copy of it: the PC and the path."""
    pc = platform.node()
    for f in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            pc += "|" + Path(f).read_text().strip()
            break
        except OSError:
            continue
    else:
        pc += f"|{uuid.getnode():x}"
    return f"{pc}|{os.path.normcase(os.path.realpath(root))}"


def _holder_file(root: Path) -> dict:
    """{"ids": {place: id}, "noted": {id: {store: [zips]}}, "pins": {store: [zips]}}. One that can't be read raises: it
    is written again from this, and without the pins the zips a backup needs would be offered to delete."""
    f = Path(root) / HOLDER
    try:
        d = json.loads((there.read_bytes(f) or b"{}").decode("utf-8"))
        if isinstance(d, dict) and all(isinstance(d.get(k), dict) for k in ("ids", "noted", "pins")):
            return d
    except OSError as e:
        raise OriginalsError(f"PSPURP can't tell which zips are still needed: its list can't be read ({f}: "
                             f"{e.strerror or e}). Try again.", UNREADABLE) from e
    except ValueError:
        pass
    return {"ids": {}, "noted": {}, "pins": {}}


_holder_lock = threading.RLock()


def holder_id(root: Path) -> str:
    """The library's name in the folder's list. A copy of the library (another path or PC) gets its own, so one never
    lets go of what the other needs."""
    with _holder_lock:
        d, place = _holder_file(root), _place(root)
        if place not in d["ids"]:
            d["ids"][place] = uuid.uuid4().hex
            _write_durable(Path(root) / HOLDER, d)
        return d["ids"][place]


def moved_library(old: Path, new: Path) -> None:
    """The library was moved by PSPURP: at its new place it is still the same one."""
    with _holder_lock:
        try:
            d = _holder_file(new)
        except OriginalsError:
            return                       # it gets a new name there; what the old one needs stays in the folder's list
        if sid := d["ids"].pop(_place(old), ""):
            d["ids"][_place(new)] = sid
            _write_durable(Path(new) / HOLDER, d)


def _noted(root: Path, who: str, store: str, names) -> None:
    with _holder_lock:
        d = _holder_file(root)
        d["noted"].setdefault(who, {})[store] = sorted(names)
        _write_durable(Path(root) / HOLDER, d)


def _pins(root: Path, store: str) -> list[str]:
    return list(_holder_file(root)["pins"].get(store, []))


def pin(root: Path, recs) -> None:
    """A backup names these zips: they are offered apart, with a tick of their own."""
    with _holder_lock:
        d = _holder_file(root)
        was = json.dumps(d["pins"])
        for r in recs:
            if r:
                d["pins"][r["store"]] = sorted({*d["pins"].get(r["store"], []), r["archive"]})
        if json.dumps(d["pins"]) != was:
            _write_durable(Path(root) / HOLDER, d)


def _read_needed(lib) -> tuple[dict[str, tuple[Store, set[str]]], str]:
    """({store id: (store, zips the games need)}, which record can't be read, in words, or ""). Read from the disk, not
    from the list of games: an entry the library doesn't show keeps its original too."""
    bad = ""
    out: dict[str, tuple[Store, set[str]]] = {}
    for e in os.scandir(Path(lib.root) / "games"):
        if (Path(e.path) / SOURCE).is_dir():
            continue
        try:
            r = parse_record((Path(e.path) / RECORD).read_bytes())
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            r = {}
        if not r:
            title = lib.get(e.name).title if e.name in lib else e.name
            bad = (f"PSPURP can't tell which zips are still needed: the note where the original files of “{title}” are "
                   f"can't be read ({Path(e.path) / RECORD}). Download that game again or remove it, then this works.")
            continue
        out.setdefault(r["store"], (place_of(r), set()))[1].add(r["archive"])
    return out, bad


def _needs(lib, store: Store) -> set[str]:
    """What must not be offered to delete. OriginalsError when a record can't be read: nobody may say then that its zip
    isn't needed."""
    needed, bad = _read_needed(lib)
    if bad:
        raise OriginalsError(bad, UNREADABLE)
    return needed.get(store.id, (store, set()))[1]


def _to_note(lib) -> dict[str, tuple[Store, set[str]]]:
    """What the folder's list should say. With a record that can't be read, what was noted before stays in it, also
    under the name of the library this one is a copy of: the list may name too much, never too little."""
    from .settings import Settings
    needed, bad = _read_needed(lib)
    if bad:
        now = store_for(Settings.load())
        for noted in _holder_file(lib.root)["noted"].values():
            for sid, names in noted.items():
                if sid in needed:
                    needed[sid][1].update(names)
                elif now is not None and now.id == sid:
                    needed[sid] = now, set(names)
    return needed


def _names_to_note(lib, store: Store) -> set[str]:
    return _to_note(lib).get(store.id, (store, set()))[1]


def unnoted(lib, told: Optional[set[str]] = None) -> Optional[Store]:
    """The list in this folder isn't up to date with what this library needs (it was copied, restored, changed).
    ``told``: ids of folders told since the app started, others are due anyway: their list may have been lost or put back
    to an older state, which can't be seen from here."""
    from .settings import Settings
    try:
        needed = _to_note(lib)
        if not (Path(lib.root) / HOLDER).exists() and not needed:
            return None
        noted = _holder_file(lib.root)["noted"].get(holder_id(lib.root), {})
        for sid, (store, names) in needed.items():
            if sorted(names) != noted.get(sid) or told is not None and sid not in told:
                return store
        now = store_for(Settings.load())
        if now is not None and now.id not in needed and noted.get(now.id):
            return now
    except (OSError, OriginalsError):
        pass
    return None


def _note(lib_root: Path, store: Store, names, cancel) -> None:
    """Write into the folder's list what this library needs: exactly ``names``."""
    who = holder_id(lib_root)
    request("probe", store, cancel=cancel)           # (a dead disk is noticed sooner)
    request("hold", store, cancel=cancel, quiet_s=STALL_S, holder=who, archives=sorted(names),
            pins=_pins(lib_root, store.id))
    _noted(lib_root, who, store.id, names)


def _try_note(lib, store: Store, cancel) -> None:
    """After a move. It only sorts what the owner is offered to delete: a full or absent disk is no failure, the next
    :func:`unnoted` finds it."""
    try:
        _note(lib.root, store, _names_to_note(lib, store), cancel)
    except (OriginalsError, Cancelled, OSError):
        pass


@dataclass
class Leftovers:
    """Files in the folder no library PSPURP knows needs: {name: bytes}, those a backup names apart."""
    unneeded: dict[str, int] = field(default_factory=dict)
    backups: dict[str, int] = field(default_factory=dict)
    lost: bool = False           # the list was deleted or damaged there: only this library is known


def leftovers(lib, store: Store, progress=None, cancel=None) -> Leftovers:
    d = request("survey", store, cancel=cancel, holder=holder_id(lib.root), mine=sorted(_needs(lib, store)),
                pins=_pins(lib.root, store.id))
    return Leftovers(d["unneeded"], d["pinned"], d["lost"])


def discard(lib, store: Store, left: Leftovers, backups: bool, progress: Optional[ProgressFn] = None,
            cancel: Optional[CancelToken] = None) -> tuple[int, int]:
    """The owner deletes what :func:`leftovers` showed, with ``backups`` also the zips a backup names. What is needed
    again since then stays. Returns (files deleted, bytes)."""
    names = [*left.unneeded, *(left.backups if backups else ())]
    with library_lock(lib.root, cancel):
        d = request("discard", store, cancel=cancel, quiet_s=STALL_S, holder=holder_id(lib.root), archives=names,
                    mine=sorted(_needs(lib, store)), pins=_pins(lib.root, store.id), backups=backups)
    return d["deleted"], d["bytes"]


@contextmanager
def library_lock(root: Path, cancel: Optional[CancelToken] = None, wait_s: float = 0) -> Iterator[Lease]:
    """One PSPURP at a time, also of another process or PC, works on the originals of this library. A crash doesn't
    leave it locked (lease.py). OriginalsError when another one has it."""
    busy = OriginalsError("The original downloads of this library are being moved right now, maybe in another PSPURP "
                          "window. Try again when that has finished.", BUSY)
    end = time.monotonic() + wait_s
    while not _moving.acquire(timeout=0.2):
        check(cancel)
        if time.monotonic() >= end:
            raise busy
    try:
        lease = Lease(Path(root) / "tmp" / LOCK)
        try:
            lease.path.parent.mkdir(exist_ok=True)
            got = lease.acquire(wait_s, lambda: check(cancel))
        except OSError as e:
            raise OriginalsError(f"The library folder {root} can't be written to: {e.strerror or e}.") from e
        if not got:
            raise busy
        try:
            yield lease
        finally:
            lease.release()
    finally:
        _moving.release()


def same_files(src: Path, files: dict) -> bool:
    """The folder ``src`` holds exactly the files of a record."""
    from .originals_worker import CHUNK, Stop, _tree
    try:
        now, _dirs = _tree(src)
        if {r: st.st_size for r, st in now.items()} != {r: f[0] for r, f in files.items()}:
            return False
        for r, f in files.items():
            h = hashlib.sha256()
            with open(Path(src, r), "rb") as fh:
                while b := fh.read(CHUNK):
                    h.update(b)
            if h.hexdigest() != f[1]:
                return False
        return True
    except (OSError, Stop):
        return False


def claim(lib_root: Path, recs: list[dict], full=(), progress: Optional[ProgressFn] = None,
          cancel: Optional[CancelToken] = None) -> dict[tuple[str, str], Optional[bool]]:
    """Before this library takes over ``recs`` of a backup: note in the folder's list that it needs them, then look at
    them. {(store, zip): it is there and right / it isn't / None: its disk isn't there}. ``full``: zips read whole."""
    out: dict[tuple[str, str], Optional[bool]] = {}
    for store in {place_of(r) for r in recs}:
        mine = {r["archive"]: r["files"] for r in recs if r["store"] == store.id}
        size = sum(int(r.get("bytes") or 0) for r in recs if r["store"] == store.id and r["archive"] in full) or 1
        try:
            try:
                _note(lib_root, store, {*_holder_file(lib_root)["noted"].get(holder_id(lib_root), {}).get(store.id, []),
                                        *mine}, cancel)
            except OriginalsError as e:
                if e.kind in (AWAY, OTHER):
                    raise                            # (a full disk can still be read)
            ans = request("verify", store, lambda n: Reporter(progress)(min(1.0, n / size), "Checking the original "
                          "downloads in the other folder…"), cancel, STALL_S if full else 0,
                          archives=mine, full=[a for a in mine if a in full])
        except OriginalsError:
            ans = {}
        for a in mine:
            out[(store.id, a)] = None if a not in ans else not ans[a]
    return out


# ---- the other process -----------------------------------------------------------------------------------------
def _worker_cmd() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--originals-worker"]
    return [sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("originals_worker.py"))]


def _words(kind: str, msg: str, folder: str) -> str:
    if kind == AWAY:
        return (f"The original downloads are kept in {folder}, and that disk isn't connected or doesn't answer. "
                "Connect it, then try again.")
    if kind == OTHER:
        return (f"The original downloads are kept in {folder}, but another disk or folder is there now. "
                "Connect the right one, then try again.")
    if kind == FULL:
        return f"There isn't enough free space in {folder}."
    if kind == CHANGED:
        return "Its files changed while they were being copied."
    return msg if msg.endswith(".") else f"{msg or 'Something went wrong'}."


def request(op: str, store: Store, on_bytes: Optional[Callable[[int], None]] = None,
            cancel: Optional[CancelToken] = None, quiet_s: float = 0, **args) -> dict:
    """Have the worker do ``op`` in the store's folder. Never waits longer than ``quiet_s`` (ANSWER_S) without a sign of
    life."""
    quiet_s = quiet_s or ANSWER_S
    _stuck[:] = [x for x in _stuck if x[1].poll() is None]
    if sum(d == store.dir for d, _p in _stuck) >= STUCK_MAX:         # no pile of them while the disk stays dead
        raise OriginalsError(_words(AWAY, "", store.dir), AWAY)
    kw: dict = {"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(_worker_cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kw)
    lines: "queue.Queue[Optional[bytes]]" = queue.Queue()

    def pump() -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                lines.put(raw)
        except (OSError, ValueError):
            pass
        lines.put(None)
    threading.Thread(target=pump, daemon=True).start()
    req = {"op": op, "folder": store.dir, **({"id": store.id} if store.id else {}), **args}
    try:
        try:
            proc.stdin.write(json.dumps(req).encode() + b"\n")
            proc.stdin.flush()
        except OSError:
            pass                         # it ended already: said below
        heard = time.monotonic()
        while True:
            check(cancel)
            try:
                raw = lines.get(timeout=0.2)
            except queue.Empty:
                if time.monotonic() - heard > quiet_s:
                    raise OriginalsError(_words(AWAY, "", store.dir), AWAY) from None
                continue
            if raw is None:
                raise OriginalsError("PSPURP's helper for the original downloads ended unexpectedly.")
            heard = time.monotonic()
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if "ok" in ev:
                return ev["ok"]
            if "error" in ev:
                raise OriginalsError(_words(ev["error"], str(ev.get("msg") or ""), store.dir), ev["error"])
            if on_bytes is not None and "p" in ev:
                on_bytes(int(ev["p"]))
    finally:
        try:
            proc.kill()                  # stuck on a dead disk it ends once the system lets it: not waited for
        except OSError:
            pass
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            _stuck.append((store.dir, proc))


def look(folder: Path, library: Path, progress=None, cancel=None) -> dict:
    """What picking ``folder`` would mean: {"dir": the folder to use, "id": "" or that of the originals in it already,
    "same_disk", "free"}. Writes nothing."""
    try:
        return request("look", Store(str(folder), ""), cancel=cancel, near=str(library))
    except OriginalsError as e:
        if e.kind == AWAY:
            raise OriginalsError(f"The folder {folder} can't be opened: its disk isn't connected or doesn't answer.",
                                 AWAY) from e
        raise


def setup(folder: str, progress=None, cancel=None) -> Store:
    """Make the folder :func:`look` named ready."""
    d = request("setup", Store(folder, ""), cancel=cancel, quiet_s=30.0)
    return Store(d["dir"], d["id"])


def answers(store: Store, progress=None, cancel=None) -> str:
    """"" when the folder is there, else why not, in words."""
    try:
        request("probe", store, cancel=cancel)
        return ""
    except OriginalsError as e:
        return str(e)


# ---- moving ----------------------------------------------------------------------------------------------------
def archive_name(title: str, game_id: str, holder: str) -> str:
    """<title>-<game>-<library>-<new each time>.zip: to be found by a person, on any file system. Never a name another
    library uses or this one used before, so a delete that hung on its way there hits only the zip it was meant for."""
    t = re.sub(r"[^A-Za-z0-9 _.()-]+", "", romanize.ascii_title(title) or "").strip(" .-")[:60].strip(" .-")
    return f"{t or 'game'}-{game_id}-{holder[:8]}-{uuid.uuid4().hex[:12]}.zip"


def _source_lock(gdir: Path) -> threading.Lock:
    from .systems.godot import _game_lock
    return _game_lock(gdir)


def _converting(entry: Path) -> bool:
    from .workdirs import PREFIX, in_use
    return any(in_use(d, 0, grace_s=2) for d in Path(entry).glob(PREFIX + "*")
               if d.is_dir() and not d.name.startswith(PREFIX + "original-"))


def _at_work(lib, gid: str) -> bool:
    """A conversion reads the files, or a swap of them that was cut off isn't put back yet."""
    from . import swap_journal
    return _converting(lib.entry_dir(gid)) or gid in swap_journal.unfinished(lib.root)


def _unchanged(src: Path, files: dict) -> bool:
    from .originals_worker import Stop, _tree
    try:
        now, _dirs = _tree(src)
    except (OSError, Stop):
        return False
    return {r: (st.st_size, st.st_mtime_ns) for r, st in now.items()} == {r: (f[0], f[2]) for r, f in files.items()}


def _delete_tree(d: Path) -> None:
    from .library import rmtree_force
    if os.name != "nt":
        for p, _dirs, _files in os.walk(d):          # (top down: a folder is opened up before it is read)
            os.chmod(p, 0o700)
    rmtree_force(d)


def _clear_leftovers(entry: Path) -> None:
    """What a killed move left (under :func:`library_lock`: no other one runs): files that are complete elsewhere."""
    from .workdirs import PREFIX
    for d in Path(entry).glob(PREFIX + "original-*"):
        if d.is_dir():
            _delete_tree(d)


class _Failed(Exception):
    pass


def _get(lib, gid: str):
    if gid not in lib:
        raise _Failed("It was removed meanwhile.")
    return lib.get(gid)


def _push_one(lib, store: Store, gid: str, archive: str, lease: Lease, on_bytes, cancel) -> tuple[int, int]:
    """(bytes moved, bytes of them another folder holds too)."""
    from .library import replace_retry
    from .workdirs import PREFIX
    rec, entry = _get(lib, gid), lib.entry_dir(gid)
    src, f = entry / SOURCE, entry / RECORD
    if _at_work(lib, gid):
        raise _Failed("It is being worked on right now.")
    r = request("push", store, on_bytes, cancel, STALL_S, holder=holder_id(lib.root), archive=archive, src=str(src))
    new = {"store": store.id, "archive": archive}
    aside = entry / f"{PREFIX}original-{uuid.uuid4().hex[:8]}"
    lock = _source_lock(lib.game_dir(gid))
    with lib._lock:
        if gid not in lib or not lock.acquire(blocking=False):
            raise _Failed("It is being worked on right now.")
        try:
            if _at_work(lib, gid) or not _is_here(lib, rec) or not _unchanged(src, r["files"]):
                raise _Failed(_words(CHANGED, "", ""))
            lease.check()
            _write_durable(f, {**new, "dir": store.dir, "bytes": r["bytes"], "files": r["files"], "dirs": r["dirs"]})
            replace_retry(src, aside)                # (fails: source/ stays and counts)
        finally:
            lock.release()
    _delete_tree(aside)
    return r["bytes"], r["shared"]


def _unpack(rec: dict, dst: Path, title: str, on_bytes=None, cancel=None) -> None:
    store = place_of(rec)
    try:
        request("pull", store, on_bytes, cancel, STALL_S, archive=rec["archive"], files=rec["files"],
                dirs=rec.get("dirs") or [], dst=str(dst))
    except OriginalsError as e:
        if e.kind == GONE:
            raise OriginalsError(f"The original files of “{title}” in {store.dir} can't be used: "
                                 f"{rec['archive']}: {str(e).rstrip('.')}.", GONE) from e
        if e.kind == FULL:
            raise OriginalsError("The disk of the library is full.", FULL) from e
        raise


def _room_here(root: Path, need: int) -> None:
    free = shutil.disk_usage(root).free
    if free < need + KEEP_FREE:
        from .report import human_size
        raise OriginalsError(f"There isn't enough free space on this PC: {human_size(need + KEEP_FREE)} are needed, "
                             f"{human_size(free)} are free.", FULL)


def _pull_one(lib, gid: str, lease: Lease, on_bytes, cancel) -> int:
    from .library import replace_retry
    from .originals_worker import _sync_dir
    from .workdirs import PREFIX, work_dir
    entry, title = lib.entry_dir(gid), _get(lib, gid).title
    rec = away(entry)
    if not rec:                          # here again since
        return 0
    if _at_work(lib, gid):
        raise _Failed("It is being worked on right now.")
    size = int(rec.get("bytes") or 0)
    _room_here(lib.root, size)
    with work_dir(entry / f"{PREFIX}original-{uuid.uuid4().hex[:8]}") as tmp:
        _unpack(rec, tmp / SOURCE, title, on_bytes, cancel)
        with lib._lock:
            if gid not in lib or away(entry) != rec:
                raise _Failed("It was changed meanwhile.")
            lease.check()
            replace_retry(tmp / SOURCE, entry / SOURCE)          # from here on it counts, not the record
            _sync_dir(entry)
            (entry / RECORD).unlink(missing_ok=True)
            _sync_dir(entry)
    return size


def _move(lib, ids: list[str], sizes: dict[str, int], one, verb: str, passes: int, progress, cancel,
          skip: Optional[Callable[[str], bool]]) -> MoveResult:
    res, rep = MoveResult(), Reporter(progress)
    total, done = (sum(sizes.values()) * passes) or 1, 0
    for i, gid in enumerate(ids):
        check(cancel)
        if gid not in lib:
            continue
        title = lib.get(gid).title
        text = f"{verb} “{title}” ({i + 1} of {len(ids)})…"
        rep(done / total, text)
        try:
            if skip is not None and skip(gid):
                raise _Failed("It is being worked on right now.")
            _clear_leftovers(lib.entry_dir(gid))
            one(gid, lambda n, base=done, t=text: rep((base + n) / total, t), res)
            res.moved.append(gid)
        except _Failed as e:
            res.failed.append((title, str(e)))
        except OriginalsError as e:
            if e.kind in (AWAY, OTHER, FULL):        # the same for every other game
                res.stopped = str(e)
                break
            res.failed.append((title, str(e)))
        except LeaseLost as e:
            res.stopped = f"{e}."
            break
        except OSError as e:
            res.failed.append((title, e.strerror or str(e)))
        done += sizes[gid] * passes
    return res


def pending(lib) -> list[str]:
    """Games whose original is on this PC."""
    return [r.id for r in lib.games() if _is_here(lib, r)]


def move_out(lib, store: Store, progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
             skip: Optional[Callable[[str], bool]] = None) -> MoveResult:
    """Every original on this PC goes to ``store``. ``skip(game id)``: not now, something works on it. A game that
    doesn't work out keeps its files here and is named in the result; Stop keeps what was moved so far."""
    from .storage import dir_size
    with library_lock(lib.root, cancel) as lease:
        for r in lib.games():
            _clear_leftovers(lib.entry_dir(r.id))
        who = holder_id(lib.root)
        names = {r.id: archive_name(r.title, r.id, who) for r in lib.games() if _is_here(lib, r)}
        ids = list(names)
        try:                             # noted before they are there: nobody is offered one that was just made
            _note(lib.root, store, {*_names_to_note(lib, store), *names.values()}, cancel)
        except OriginalsError as e:
            return MoveResult(left=len(ids), stopped=str(e))

        def one(gid, on_bytes, res) -> None:
            size, shared = _push_one(lib, store, gid, names[gid], lease, on_bytes, cancel)
            res.freed += size - shared
            res.shared += shared
        res = _move(lib, ids, {g: dir_size(lib.entry_dir(g) / SOURCE) for g in ids}, one, "Moving", 2, progress, cancel,
                    skip)
        _try_note(lib, store, cancel)
        res.left = len(pending(lib))
        return res


def move_back(lib, progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
              skip: Optional[Callable[[str], bool]] = None) -> MoveResult:
    """Every original kept elsewhere comes back into the library. The zips stay there (:func:`leftovers`). Writes nothing
    into the folder until that is done, so it works when that disk is full."""
    with library_lock(lib.root, cancel) as lease:
        recs = {r.id: away(lib.entry_dir(r.id)) for r in lib.games()}
        recs = {g: r for g, r in recs.items() if r}
        stores = {place_of(r) for r in recs.values()}
        res = _move(lib, list(recs), {g: int(r.get("bytes") or 0) for g, r in recs.items()},
                    lambda gid, on_bytes, _res: _pull_one(lib, gid, lease, on_bytes, cancel), "Bringing back", 1,
                    progress, cancel, skip)
        if res.moved:
            for store in stores:
                _try_note(lib, store, cancel)
        res.left = status(lib).away
        return res


def note_library(lib, store: Store, progress=None, cancel=None) -> None:
    """Tell the folder's list what this library needs, without moving anything."""
    with library_lock(lib.root, cancel):
        _note(lib.root, store, _names_to_note(lib, store), cancel)


def to_convert(lib) -> list[str]:
    """Games a newer player / converter wants converted again and whose original is kept elsewhere, those the PSP
    refuses until then first. Read on this PC only."""
    from . import godot_convert as GC
    from .systems.godot import GODOT
    due = [r.id for r in lib.games() if r.system == "godot" and getattr(r, "files_state", "full") == "full"
           and GODOT.away_due(lib.game_dir(r.id))]
    return sorted(due, key=lambda g: GC.build_state(lib.game_dir(g)) != GC.TOO_OLD)


def fetch(gdir: Path, dst: Path, progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None) -> bool:
    """Unpack a game's original into the new folder ``dst`` to convert it again; False when it isn't kept elsewhere.
    OriginalsError names the disk that is missing."""
    entry = Path(gdir).parent
    rec = away(entry)
    if not rec:
        return False
    size, rep = int(rec.get("bytes") or 0), Reporter(progress)
    _room_here(entry, size)
    text = "Getting the original files…"
    rep(0.0, text)
    from .godot_convert import read_info
    try:
        _unpack(rec, dst, str(read_info(gdir).get("title") or "this game"),
                lambda n: rep(n / (size or 1), text), cancel)
    except OriginalsError as e:
        if e.kind == GONE and (entry / SOURCE).is_dir():         # brought back by another PSPURP meanwhile
            return False
        raise
    return True
