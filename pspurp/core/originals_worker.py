"""The process that touches the folder the original downloads are kept in (:mod:`pspurp.core.originals_store`).

    originals_worker.py                (python -I -X utf8, from source)
    PSPURP --originals-worker          (frozen build)

That folder may be on a network disk that went away, where even a ``stat`` can hang for minutes and can't be stopped:
only this process hangs then, never PSPURP, which stops waiting for it. One JSON request on stdin; JSON lines on stdout:
``{"p": bytes done}`` often (the sign of life), then ``{"ok": {...}}`` or ``{"error": kind, "msg": text}``. stdin stays
open as long as PSPURP wants the answer: when it closes, this process ends.

One uncompressed zip per game: one file to open on a slow disk instead of a thousand, there whole or not at all, and it
opens without PSPURP. Every zip gets a name of its own (its library's, and a new one each time), so nothing here is ever
written over or adopted. No zip is deleted by itself either: a list notes which library needs which, but it can't know
copies of a library. Only the owner deletes, by the button in Settings (:func:`discard`). Standard library only.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

if __name__ == "__main__":               # run by its path (-I): the module next to it isn't found by itself
    import importlib.util
    _spec = importlib.util.spec_from_file_location("lease", Path(__file__).with_name("lease.py"))
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    Lease = _mod.Lease
else:
    from .lease import Lease

MARKER = "pspurp-originals.json"         # names the folder: without it the disk isn't there, whatever the path shows
SUBFOLDER = "PSPURP originals"
HOLDERS = "pspurp-holders.json"          # which library (and backup) needs which zip
LOCK = "pspurp-originals.lock"
PART = ".part"
READ_AGAIN_S = 25.0
CHUNK = 1 << 20
SYNC_EVERY = 8 << 20                     # so progress is what reached the disk, not what waits in memory
KEEP_FREE = 16 << 20

AWAY, OTHER, FULL, GONE, CHANGED, FAILED = "away", "other", "full", "gone", "changed", "failed"


class Stop(Exception):
    def __init__(self, kind: str, msg: str = "") -> None:
        super().__init__(msg)
        self.kind = kind


class NoRoom(Stop):
    pass


def _full(d: Path, e: OSError) -> bool:
    """A network disk says only "Input/output error" when it is full."""
    if e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return True
    try:
        return e.errno == errno.EIO and shutil.disk_usage(d).free < KEEP_FREE
    except OSError:
        return False


def say(**d) -> None:
    sys.stdout.write(json.dumps(d) + "\n")
    sys.stdout.flush()


class Ticker:
    """Bytes done so far, told at most five times a second."""

    def __init__(self) -> None:
        self.done, self._last = 0, 0.0

    def add(self, n: int = 0) -> None:
        self.done += n
        now = time.monotonic()
        if now - self._last >= 0.2:
            self._last = now
            say(p=self.done)


# ---- the folder ----------------------------------------------------------------------------------------------
def marker_id(folder: Path) -> str:
    """The id in the folder's marker, "" without one."""
    try:
        d = json.loads((folder / MARKER).read_text(encoding="utf-8"))
        return str(d.get("id") or "") if isinstance(d, dict) else ""
    except (OSError, ValueError):
        return ""


def need(folder: Path, want: str) -> None:
    have = marker_id(folder)
    if have != want:
        raise Stop(OTHER if have else AWAY)


def _sync(f) -> None:
    f.flush()
    try:
        os.fsync(f.fileno())
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.ENOSYS, getattr(errno, "ENOTSUP", errno.EINVAL)):
            raise


def _sync_dir(d: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _forget_cached(f) -> None:
    """Read back what the disk has, not what this PC still remembers of the write."""
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def _swap_in(part: Path, final: Path) -> None:
    try:
        os.replace(part, final)
    except OSError:
        if not final.exists():
            raise
        final.unlink()                   # a network disk that can't rename over a file
        os.replace(part, final)


# ---- requests ------------------------------------------------------------------------------------------------
def look(folder: str, near: str = "") -> dict:
    """What choosing ``folder`` would mean; writes nothing. ``near``: the library, to tell the same disk."""
    d = Path(folder)
    if not d.is_dir():
        raise Stop(AWAY)
    target = d if marker_id(d) or d.name == SUBFOLDER else d / SUBFOLDER
    same = False
    if near:
        try:
            same = os.stat(d).st_dev == os.stat(near).st_dev
        except OSError:
            pass
    return {"dir": str(target), "id": marker_id(target), "same_disk": same, "free": shutil.disk_usage(d).free}


def setup(folder: str) -> dict:
    """Make ``folder`` (from :func:`look`) the one for originals. Only here is it ever made, by the owner's choice."""
    d = Path(folder)
    if not d.parent.is_dir():
        raise Stop(AWAY)
    d.mkdir(exist_ok=True)
    sid = marker_id(d)
    if not sid:
        if (d / MARKER).exists():
            raise Stop(FAILED, f"The file {MARKER} in that folder is damaged.")
        sid = uuid.uuid4().hex
        if not (d / HOLDERS).exists():
            _write_json(d / HOLDERS, {"held": {}, "pinned": [], **({"lost": True} if any(d.glob("*.zip")) else {})})
        _write_json(d / MARKER, {"id": sid, "note": "PSPURP keeps the original downloads of games here. "
                                                    "Keep this file: PSPURP knows the folder by it."})
        if marker_id(d) != sid:
            raise Stop(FAILED, "What was written there couldn't be read back.")
    return {"dir": str(d), "id": sid}


def probe(folder: str, id: str) -> dict:  # noqa: A002 - the request's field
    need(Path(folder), id)
    return {"free": shutil.disk_usage(folder).free}


def _tree(src: Path) -> tuple[dict[str, os.stat_result], list[str]]:
    files: dict[str, os.stat_result] = {}
    dirs: list[str] = []

    def fail(e: OSError) -> None:
        raise e
    for d, names, found in os.walk(src, onerror=fail):
        names.sort()
        for n in names + sorted(found):
            p = Path(d, n)
            if p.is_symlink():
                raise Stop(FAILED, f"It has a link in it ({n}).")
            rel = p.relative_to(src).as_posix()
            if n in names:
                dirs.append(rel)
            elif p.is_file():
                files[rel] = p.stat()
            else:
                raise Stop(FAILED, f"It has something in it that isn't a file ({n}).")
    return files, dirs


def _info(rel: str, st: os.stat_result) -> zipfile.ZipInfo:
    when = time.localtime(max(st.st_mtime, 315619200))[:6]            # (a zip can't tell dates before 1980 …
    info = zipfile.ZipInfo(rel, when if when[0] <= 2107 else (2107, 1, 1, 0, 0, 0))              # … or after 2107)
    info.external_attr = (st.st_mode & 0xFFFF) << 16
    info.file_size = st.st_size
    return info


def _check(z: zipfile.ZipFile, files: dict, tick: Ticker, dst: Path | None = None) -> None:
    """Every file of the game is in ``z`` with the checksum it had; written below ``dst`` when given."""
    names = {i.filename for i in z.infolist() if not i.is_dir()}
    if names != set(files):
        raise Stop(GONE, "it doesn't hold the game's files")
    for rel, (size, sha, mtime_ns, mode) in files.items():
        h, n = hashlib.sha256(), 0
        out = None
        if dst is not None:
            p = dst / rel
            if p.resolve().parent != p.parent.resolve() or dst.resolve() not in p.resolve().parents:
                raise Stop(GONE, "a file name in it points outside")
            p.parent.mkdir(parents=True, exist_ok=True)
            out = open(p, "wb")
        try:
            with z.open(rel) as f:
                while b := f.read(CHUNK):
                    h.update(b)
                    n += len(b)
                    if out is not None:
                        out.write(b)
                    tick.add(len(b))
            if n != size or h.hexdigest() != sha:
                raise Stop(GONE, f"the checksum of {rel} is wrong")
            if out is not None:
                _sync(out)
        finally:
            if out is not None:
                out.close()
        if out is not None:
            os.utime(p, ns=(mtime_ns, mtime_ns))
            if os.name != "nt":
                os.chmod(p, mode)


_BROKEN = (zipfile.BadZipFile, KeyError, NotImplementedError, EOFError, UnicodeDecodeError)


def _check_archive(p: Path, files: dict, tick: Ticker, sid: str, dst: Path | None = None) -> None:
    """Stop(GONE) unless ``p`` holds exactly ``files``, Stop(AWAY) when the disk (``sid``) went meanwhile."""
    try:
        _read_archive(p, files, tick, dst)
    except Stop:
        need(p.parent, sid)
        raise


def _read_archive(p: Path, files: dict, tick: Ticker, dst: Path | None) -> None:
    try:
        with open(p, "rb", buffering=CHUNK) as f, zipfile.ZipFile(f) as z:
            _check(z, files, tick, dst)
    except (FileNotFoundError, IsADirectoryError) as e:
        raise Stop(GONE, "it was deleted there") from e
    except _BROKEN as e:
        raise Stop(GONE, "the file is damaged") from e


# ---- who needs which zip ---------------------------------------------------------------------------------------
# {"held": {library id: [zips its games name]}, "pinned": [zips a backup names], "lost": bool}. It only sorts what the
# owner is offered to delete. The marker is written after it, so where it is missing later somebody deleted it: from then
# on nobody can tell what others need ("lost").
ZIP_NAME = re.compile(r"-[0-9a-f]{8}-[0-9a-f]{12}\.zip$")           # (another zip the owner put there is not ours)
OLD_PART_S = 2 * 86400


def _holders(d: Path, tick: Ticker, wait_s: float | None = None) -> dict:
    end = time.monotonic() + (READ_AGAIN_S if wait_s is None else wait_s)
    while True:                          # (a network disk may show the old size, or none, for some seconds)
        try:
            h = json.loads((d / HOLDERS).read_text(encoding="utf-8"))
            if isinstance(h, dict) and isinstance(h.get("held"), dict) and isinstance(h.get("pinned"), list) \
                    and all(isinstance(v, list) for v in h["held"].values()):
                return h
        except FileNotFoundError:
            pass
        except ValueError:
            pass
        if time.monotonic() > end:
            return {"held": {}, "pinned": [], "lost": True}
        tick.add()
        time.sleep(0.5)


def _write_json(f: Path, data) -> None:
    tmp = f.with_name(f"{f.name}.{uuid.uuid4().hex[:8]}{PART}")
    try:
        with open(tmp, "w", encoding="utf-8") as o:
            json.dump(data, o, indent=1)
            _sync(o)
        _swap_in(tmp, f)
    finally:
        tmp.unlink(missing_ok=True)
    _sync_dir(f.parent)


@contextmanager
def _locked(d: Path, id: str, tick: Ticker):  # noqa: A002
    """The folder's lock between all PSPURPs that use it, held for the short steps that change who has what."""
    need(d, id)                          # (never a file on a bare mount point)
    lease = Lease(d / LOCK)
    try:
        got = lease.acquire(120.0, tick.add)
    except OSError as e:
        raise (NoRoom(FULL) if _full(d, e) else e) from e
    if not got:
        raise Stop(FAILED, "Another PSPURP is busy in that folder. Try again in a while.")
    try:
        need(d, id)
        yield lease
    finally:
        lease.release()


def hold(folder: str, id: str, holder: str, archives: list, pins: list) -> dict:  # noqa: A002
    """Note that this library's games name exactly ``archives``, and backups made of it ``pins``."""
    d, tick = Path(folder), Ticker()
    need(d, id)
    with _locked(d, id, tick):
        for old in [*d.glob(f"*.zip.{holder[:12]}-*{PART}"), *d.glob(f"{HOLDERS}.*{PART}")]:        # cut off
            old.unlink(missing_ok=True)
        h = _holders(d, tick)
        held, pinned = sorted(set(archives)), sorted({*h["pinned"], *pins})
        if held != h["held"].get(holder, []) or pinned != h["pinned"]:
            h["held"][holder], h["pinned"] = held, pinned
            if not held:
                del h["held"][holder]
            _write_json(d / HOLDERS, h)
    return {}


def _sorted_out(h: dict, holder: str, mine: list, pins: list) -> tuple[set, set]:
    """(zips a known library needs, zips a known backup names). This library's own entry may be older than ``mine``."""
    needed = {a for who, names in h["held"].items() if who != holder for a in names}
    return needed | set(mine), {*h["pinned"], *pins}


def survey(folder: str, id: str, holder: str, mine: list, pins: list) -> dict:  # noqa: A002
    """Zips no known library needs: {"unneeded": {name: bytes}, "pinned": {name: bytes} (of a backup), "lost"}. Writes
    nothing."""
    d, tick = Path(folder), Ticker()
    need(d, id)
    h = _holders(d, tick, 3.0)
    needed, pinned = _sorted_out(h, holder, mine, pins)
    out: dict = {"unneeded": {}, "pinned": {}, "lost": bool(h.get("lost"))}
    with os.scandir(d) as entries:
        for e in entries:
            half = e.name.endswith(PART) and ".zip." in e.name
            if not (half or ZIP_NAME.search(e.name)) or e.name in needed:
                continue
            try:
                st = e.stat()
                if not e.is_file() or half and time.time() - st.st_mtime < OLD_PART_S:       # being written
                    continue
            except FileNotFoundError:
                continue
            out["pinned" if e.name in pinned else "unneeded"][e.name] = st.st_size
            tick.add()
    need(d, id)
    return out


def discard(folder: str, id: str, holder: str, archives: list, mine: list, pins: list,  # noqa: A002
            backups: bool) -> dict:
    """The owner has ``archives`` (from :func:`survey`) deleted, the only way a zip ever goes. One a known library needs
    since then stays, and one a backup names unless ``backups``. Works on a full disk, where no lock can be written."""
    d, tick = Path(folder), Ticker()
    need(d, id)
    try:
        with _locked(d, id, tick) as lease:
            return _discard(d, id, holder, archives, mine, pins, backups, tick, lease)
    except NoRoom:
        return _discard(d, id, holder, archives, mine, pins, backups, tick, None)


def _discard(d: Path, sid: str, holder: str, archives: list, mine: list, pins: list, backups: bool, tick: Ticker,
             lease: Lease | None) -> dict:
    h = _holders(d, tick, 3.0)
    needed, pinned = _sorted_out(h, holder, mine, pins)
    n = freed = 0
    for a in archives:
        if a in needed or a in pinned and not backups or not (ZIP_NAME.search(a) or a.endswith(PART)) or Path(a).name != a:
            continue
        need(d, sid)
        if lease is not None:
            lease.check()
        try:
            size = (d / a).stat().st_size
            (d / a).unlink()
        except FileNotFoundError:
            continue
        n, freed = n + 1, freed + size
        tick.add()
    return {"deleted": n, "bytes": freed}


def push(folder: str, id: str, holder: str, archive: str, src: str) -> dict:  # noqa: A002
    """Pack the game folder ``src`` into ``archive`` and read it back. It has its name only once it is complete and
    checked. Bytes are counted twice: written and read back."""
    d, root, tick = Path(folder), Path(src), Ticker()
    need(d, id)
    tree, dirs = _tree(root)
    if not tree:
        raise Stop(FAILED, "There are no files in it.")
    total = sum(st.st_size for st in tree.values())
    files: dict[str, list] = {}
    for rel, st in tree.items():
        h, n = hashlib.sha256(), 0
        with open(root / rel, "rb") as f:
            while b := f.read(CHUNK):
                h.update(b)
                n += len(b)
                tick.add()
        if n != st.st_size:
            raise Stop(CHANGED)
        files[rel] = [n, h.hexdigest(), st.st_mtime_ns, stat.S_IMODE(st.st_mode)]
    dirs = [[rel, stat.S_IMODE((root / rel).stat().st_mode)] for rel in dirs]
    try:
        archive.encode()
        "".join([*files, *(x[0] for x in dirs)]).encode()
    except UnicodeEncodeError as e:
        raise Stop(FAILED, "A file name in it has characters that can't be stored.") from e
    # files another folder on this disk holds too (hard links): deleting them here frees nothing yet
    shared = sum(st.st_size for st in tree.values() if st.st_nlink > 1)
    out = {"archive": archive, "files": files, "dirs": dirs, "bytes": total, "shared": shared}
    final = d / archive
    part = d / f"{archive}.{holder[:12]}-{uuid.uuid4().hex[:8]}{PART}"
    if shutil.disk_usage(d).free < total + KEEP_FREE:
        raise Stop(FULL)
    try:
        with open(part, "w+b", buffering=CHUNK) as f:
            unsynced = 0
            with zipfile.ZipFile(f, "w", zipfile.ZIP_STORED) as z:
                for rel, _mode in dirs:
                    z.writestr(_info(rel + "/", (root / rel).stat()), b"")
                for rel, st in tree.items():
                    with open(root / rel, "rb") as s, \
                            z.open(_info(rel, st), "w", force_zip64=st.st_size >= 1 << 31) as o:
                        n = 0
                        while b := s.read(CHUNK):
                            o.write(b)
                            n += len(b)
                            unsynced += len(b)
                            if unsynced >= SYNC_EVERY:
                                _sync(f)
                                unsynced = 0
                            tick.add(len(b))
                    if n != st.st_size:
                        raise Stop(CHANGED)
            _sync(f)
            _forget_cached(f)
        try:
            _check_archive(part, files, tick, id)
        except Stop as e:
            if e.kind != GONE:
                raise
            raise Stop(FAILED, f"The copy came back different: {e}.") from e
        need(d, id)                      # (unmounted meanwhile, it went to the bare mount point)
        if final.exists():
            raise Stop(FAILED, "A file with that name is there already.")
        os.rename(part, final)
        _sync_dir(d)
        need(d, id)
        if final.stat().st_size < total:
            raise Stop(FAILED, "The finished copy isn't there.")
    except OSError as e:
        if not marker_id(d) or shutil.disk_usage(d).free >= total + KEEP_FREE:
            raise
        raise Stop(FULL) from e          # (a network disk says only "Input/output error")
    finally:
        try:
            part.unlink()
        except OSError:
            pass
    return out


def pull(folder: str, id: str, archive: str, files: dict, dirs: list, dst: str) -> dict:  # noqa: A002
    """Unpack ``archive`` into the new folder ``dst`` on this PC; every file is checked."""
    d, to, tick = Path(folder), Path(dst), Ticker()
    need(d, id)
    to.mkdir()
    for rel, _mode in dirs:
        p = to / rel
        if to.resolve() not in p.resolve().parents:
            raise Stop(GONE, "a folder name in it points outside")
        p.mkdir(parents=True, exist_ok=True)
    try:
        _check_archive(d / archive, files, tick, id, to)
    except Stop:
        need(d, id)
        raise
    for p in [to, *(q for q in to.rglob("*") if q.is_dir())]:
        _sync_dir(p)
    if os.name != "nt":
        for rel, mode in reversed(dirs):
            os.chmod(to / rel, mode)
    return {}


def verify(folder: str, id: str, archives: dict, full: list) -> dict:  # noqa: A002
    """{zip: "" or why it can't be used}. ``archives``: {zip: its record's files}; read whole only those in ``full``,
    the others by what they say they hold."""
    d, tick, out = Path(folder), Ticker(), {}
    need(d, id)
    for a, files in archives.items():
        try:
            if a in full:
                _check_archive(d / a, files, tick, id)
            else:
                try:
                    with zipfile.ZipFile(d / a) as z:
                        sizes = {i.filename: i.file_size for i in z.infolist() if not i.is_dir()}
                except (FileNotFoundError, IsADirectoryError) as e:
                    raise Stop(GONE, "it was deleted there") from e
                except _BROKEN as e:
                    raise Stop(GONE, "the file is damaged") from e
                if sizes != {r: f[0] for r, f in files.items()}:
                    raise Stop(GONE, "it doesn't hold the game's files")
            out[a] = ""
        except Stop as e:
            need(d, id)
            out[a] = str(e)
        say(p=tick.done)
    return out


OPS = {f.__name__: f for f in (look, setup, probe, hold, survey, discard, push, pull, verify)}


def _end_with_parent() -> None:
    try:
        while sys.stdin.buffer.read(1):
            pass
    except (OSError, ValueError):
        pass
    os._exit(3)


def main(argv: list[str] | None = None) -> int:
    req = json.loads(sys.stdin.buffer.readline())
    threading.Thread(target=_end_with_parent, daemon=True).start()
    folder = req.get("folder", "")
    try:
        say(ok=OPS[req.pop("op")](**req))
        rc = 0
    except Stop as e:
        say(error=e.kind, msg=str(e))
        rc = 1
    except OSError as e:
        kind = FAILED
        if req.get("id") and not marker_id(Path(folder)):
            kind = AWAY                  # it went while it was being used
        elif _full(Path(req["dst"]).parent if "dst" in req else Path(folder), e):
            kind = FULL
        say(error=kind, msg=f"The computer says: {e.strerror or e}")
        rc = 1
    except Exception as e:  # noqa: BLE001 - told to PSPURP, which shows it
        say(error=FAILED, msg=f"{type(e).__name__}: {e}")
        rc = 1
    sys.stdout.flush()
    os._exit(rc)                         # (the thread above still waits on stdin)


if __name__ == "__main__":
    main()
