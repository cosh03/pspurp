"""Per-game planning results kept between planning passes: the staged file list and its build hash
(``sync.staged_files``, ``sync.staged_build_hash``) and the cover (``pspurp.cover_path``). Working them out reads
the game's pictures, walks its folder and may write card copies, a pak or a cover; a replan with nothing changed
should cost a few stats per game, not that.

A result is reused while its signature is unchanged:

* the game's library entry (``games/<id>/``): every file outside ``game/`` (card copies, cover, icon, EBOOT,
  ``files.json``) by name, size, mtime, ctime and inode; every folder by its mtime and ctime. Not its save backups
  and run logs (no result reads them; a sync writes them).
* The original game files in ``game/`` count by their folders only (a file added, removed or renamed changes its
  folder's times): what changes them in place is the app, and it rewrites ``files.json`` with them (the file list
  every sync trusts, see ``Library.file_index``); stat'ing each of them was most of a replan (20k files, 0.07 s).
  Hand edits are found apart from the plan (core/originals.py), which rewrites ``files.json`` too.
  A folder's listing is remembered while its times stay, so an unchanged ``game/`` costs one stat per folder.
* the outside files the caller names (the player EBOOT, a cover picture outside the library);
* the game's record (every field) and the caller's key (layout, engine).

A result is kept only when the signature is the same before and after working it out (nothing changed meanwhile;
a result whose work wrote files is kept on the next pass) and nothing in it changed in the last two seconds
(a file changed again within one file-system timestamp tick looks unchanged).

Inside a planning pass (``plancache.planning_pass``) a game's entry is checked once; code that writes into a
library entry during a pass calls :func:`touched` (``cached`` does so itself after working out a result)."""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Iterable

from . import plancache

RACY_NS = 2_000_000_000     # changed this recently: not trusted to be unchanged (timestamp tick, clock steps)
# folders of a library entry that no planning result reads: the PC's save backups (Library.saves_dir) and the
# PSP's run logs (runlog.RUNLOGS_DIR); a sync writes them, which must not make every game work its files out again
NOT_INPUTS = frozenset({"saves", "runlogs"})
ORIGINALS = "game"          # Library.game_dir: the game's own files (counted by their folders, see above)
_LOCK = threading.Lock()
_CACHE: dict[tuple, tuple[tuple, Any]] = {}    # (library root, game id, key) -> (signature, result)
_LISTINGS: dict[str, tuple[int, int, tuple[str, ...]]] = {}   # folder in game/ -> (mtime, ctime, subfolders)


def _walk(top: str) -> tuple[int, int, int]:
    """(hash, entries, newest change in ns) of a library entry (see above); (0, -1, 0) when it can't be read."""
    out: list = []
    newest = 0
    now = time.time_ns()
    stack = [(top, False)]          # (folder, in game/: its folders only)
    while stack:
        d, shallow = stack.pop()
        try:
            st = os.stat(d)
        except OSError:
            if d == top:
                return 0, -1, 0
            out.append((d, None))
            continue
        dm, dc = st.st_mtime_ns, st.st_ctime_ns
        out += (d, dm, dc)
        newest = max(newest, dm, dc)
        if shallow:
            known = _LISTINGS.get(d)
            if known is not None and known[0] == dm and known[1] == dc and now - max(dm, dc) > RACY_NS:
                stack.extend((os.path.join(d, n), True) for n in known[2])
                continue
        try:
            it = os.scandir(d)
        except OSError:
            out.append((d, None))
            continue
        subs = []
        with it:
            for e in it:
                if d == top and e.name in NOT_INPUTS:
                    continue
                try:
                    if e.is_dir():        # a linked folder is walked too (its files are read like the others)
                        subs.append(e.name)
                        stack.append((e.path, shallow or (d == top and e.name == ORIGINALS)))
                        continue
                    if shallow:
                        continue
                    s = e.stat()
                except OSError:
                    out.append((e.name, None))
                    continue
                out += (e.name, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino)
                if s.st_mtime_ns > newest or s.st_ctime_ns > newest:
                    newest = max(s.st_mtime_ns, s.st_ctime_ns)
        if shallow:
            with _LOCK:
                _LISTINGS[d] = (dm, dc, tuple(subs))
    return hash(tuple(out)), len(out), newest


def _tree(entry: str) -> tuple[int, int, int]:
    return plancache.memo(("gamecache.tree", entry), lambda: _walk(entry))


def _stat_key(p) -> tuple[tuple, int]:
    """(what identifies the file's state, its newest change in ns); a missing file is (path, None)."""
    name = None if p is None else os.fspath(p)
    try:
        s = os.stat(p)
    except (OSError, ValueError, TypeError):
        return (name, None), 0
    return (name, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino), max(s.st_mtime_ns, s.st_ctime_ns)


def _signature(lib, rec, extra: Iterable) -> tuple[tuple, bool]:
    """(signature, settled): settled = nothing in it changed within RACY_NS."""
    h, n, newest = _tree(os.fspath(lib.entry_dir(rec.id)))
    outside = []
    for p in extra:
        k, changed = _stat_key(p)
        outside.append(k)
        newest = max(newest, changed)
    sig = (h, n, tuple(outside), repr(vars(rec)))
    return sig, time.time_ns() - newest > RACY_NS


def touched(lib, game_id: str) -> None:
    """Something wrote into this game's library entry: walk it again in this pass."""
    plancache.forget(("gamecache.tree", os.fspath(lib.entry_dir(game_id))))


def cached(lib, rec, key: tuple, fn: Callable[[], Any], extra: Iterable = ()) -> Any:
    """``fn()`` for this game, reused while the game's signature (see above) and ``key`` are the same. The result
    is shared: callers must not change it."""
    extra = tuple(extra)
    ck = (os.fspath(lib.root), rec.id, key)
    sig, settled = _signature(lib, rec, extra)
    with _LOCK:
        hit = _CACHE.get(ck)
    if hit is not None and hit[0] == sig:
        return hit[1]
    v = fn()
    touched(lib, rec.id)          # fn may have written card copies, a pak, a cover
    after, settled_after = _signature(lib, rec, extra)
    with _LOCK:
        if settled and settled_after and after == sig:
            _CACHE[ck] = (sig, v)
        else:
            _CACHE.pop(ck, None)
    return v


def clear() -> None:
    with _LOCK:
        _CACHE.clear()
        _LISTINGS.clear()
