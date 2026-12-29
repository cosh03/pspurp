"""A library game's own files (``games/<id>/game``) changed outside the app: edited, added or deleted by hand.

``files.json`` ({rel: [size, sha256]}, ``Library.file_index``) is the list every plan trusts: a sync sends what it
lists, with those hashes. The app rewrites it whenever it changes the files; a hand edit doesn't, so the game was
never sent again. Next to it ``files.stat.json`` keeps each file's size and mtime as they were when the list was made
(plus the stat of the ``files.json`` it belongs to). :func:`stale` compares the game folder with it - one stat per
file, nothing read - and :func:`check` hashes again only what differs (``Library.update_index``): the game's build
hash changes, so the plan shows it as Outdated and the sync sends it.

Without a matching stat file (a library from before it, ``files.json`` written by other means) the list itself is the
reference: missing or added files, other sizes, and files changed after ``files.json`` was written count.

Not in every plan (a stat per game file, ~0.08 s for 20k files): the pending worker checks a slice of the library
each poll (:func:`scan_some`, every game about every 30 s), a sync checks every game before its last plan, and the
CLI / the classic sync page before they plan."""
from __future__ import annotations

import json
import os
import stat as statmod
import threading
from pathlib import Path
from typing import Iterable, Optional

from . import there
from .jobs import check as check_cancel

STATS = "files.stat.json"
INDEX = "files.json"
SLICE_FILES = 2000          # scan_some: about this many files per call (the worker polls every 3 s)
_LOCK = threading.Lock()
_KNOWN: dict[str, tuple[tuple, Optional[dict]]] = {}    # stat file -> (its stat key, its files or None)
_CURSOR: dict[str, int] = {}                             # library root -> next game for scan_some


def scan(gdir) -> dict[str, list]:
    """{posix rel: [size, mtime_ns]} of every file under ``gdir``, like ``library.index_dir`` lists them (a linked
    file counts, a linked folder isn't entered). What can't be read raises: left out, it would count as deleted."""
    out: dict[str, list] = {}
    stack = [(os.fspath(gdir), "")]
    while stack:
        d, pre = stack.pop()
        try:
            it = os.scandir(d)
        except OSError as e:
            if not there.missing(e):
                raise
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append((e.path, pre + e.name + "/"))
                        continue
                    st = e.stat()
                except OSError as err:
                    if not there.missing(err):
                        raise
                    continue
                if statmod.S_ISREG(st.st_mode):
                    out[pre + e.name] = [st.st_size, st.st_mtime_ns]
    return out


def _stat_key(p) -> Optional[tuple]:
    try:
        st = os.stat(p)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def remember(entry, files: dict) -> None:
    """Write the stat file for the ``files.json`` now in ``entry`` (``files``: :func:`scan` of the game as it was
    hashed)."""
    entry = Path(entry)
    k = _stat_key(entry / INDEX)
    if k is None:
        return
    f = entry / STATS
    tmp = f.with_name(f.name + ".tmp")
    try:
        tmp.write_text(json.dumps({"v": 1, "index": list(k), "files": files}), encoding="utf-8")
        os.replace(tmp, f)
    except OSError:
        return
    with _LOCK:
        _KNOWN.pop(os.fspath(f), None)


def _known(entry: Path) -> Optional[dict]:
    """The stat file's files when it belongs to the current ``files.json``, else None."""
    f = entry / STATS
    k = _stat_key(f)
    if k is None:
        return None
    with _LOCK:
        hit = _KNOWN.get(os.fspath(f))
    if hit is not None and hit[0] == k:
        d = hit[1]
    else:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = None
        with _LOCK:
            _KNOWN[os.fspath(f)] = (k, d)
    if not isinstance(d, dict) or not isinstance(d.get("files"), dict):
        return None
    idx = _stat_key(entry / INDEX)
    return d["files"] if idx is not None and list(idx) == d.get("index") else None


def _read_index(entry: Path) -> Optional[dict]:
    try:
        d = json.loads((entry / INDEX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _size(v) -> Optional[int]:
    try:
        return int(v[0])
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def stale(lib, game_id: str) -> Optional[tuple[list[str], list[str], dict]]:
    """(files to hash again, files gone, scan) when the game's files differ from ``files.json``, else None. Writes
    the stat file when it was missing and the list matches."""
    return _stale(lib, game_id)[0]


def _stale(lib, game_id: str) -> tuple[Optional[tuple[list[str], list[str], dict]], int]:
    """(:func:`stale`, files looked at)."""
    rec = lib.get(game_id)
    if getattr(rec, "files_state", "full") != "full":      # files removed on purpose (core/storage.py)
        return None, 0
    entry, gdir = Path(lib.entry_dir(game_id)), Path(lib.game_dir(game_id))
    if not gdir.is_dir():
        return None, 0
    cur = scan(gdir)
    known = _known(entry)
    if known is not None and known == cur:
        return None, len(cur)
    idx = _read_index(entry)
    if idx is None:              # no list yet: file_index makes it (and the stat file) when a plan asks
        return None, len(cur)
    gone = [rel for rel in idx if rel not in cur]
    if known is not None:
        todo = [rel for rel, v in cur.items() if known.get(rel) != v or _size(idx.get(rel)) != v[0]]
    else:
        ref = (_stat_key(entry / INDEX) or (0, 0, 0))[1]
        todo = [rel for rel, v in cur.items() if _size(idx.get(rel)) != v[0] or v[1] > ref]
    if not todo and not gone:
        remember(entry, cur)
        return None, len(cur)
    return (todo, gone, cur), len(cur)


def check(lib, game_ids: Optional[Iterable[str]] = None, cancel=None) -> list[str]:
    """Bring ``files.json`` up to date with hand edits (every game, or these); returns the games whose list
    changed (their build changes: the next plan sends them)."""
    ids = list(game_ids) if game_ids is not None else [g.id for g in lib.games()]
    out = []
    from . import swap_journal
    mixed = swap_journal.settle(lib.root)       # files of two versions in one folder: not to be listed as the game
    for gid in ids:
        check_cancel(cancel)
        if gid in mixed:
            continue
        try:
            s = stale(lib, gid)
            if s is not None and lib.update_index(gid, *s):
                out.append(gid)
        except (OSError, KeyError, ValueError):
            continue
    return out


def scan_some(lib, budget: int = SLICE_FILES) -> list[str]:
    """Stat-only look at the next games of the library (about ``budget`` files, at least one game, each game once
    per round); returns those with hand edits (hash them with :func:`check`)."""
    games = sorted(g.id for g in lib.games() if getattr(g, "files_state", "full") == "full")
    if not games:
        return []
    root = os.fspath(lib.root)
    with _LOCK:
        i = _CURSOR.get(root, 0) % len(games)
    out, n, seen = [], 0, 0
    while seen < len(games) and n < budget:
        gid = games[i]
        try:
            s, seen_files = _stale(lib, gid)
            if s is not None:
                out.append(gid)
            n += max(1, seen_files)
        except (OSError, KeyError, ValueError):
            n += 1
        i = (i + 1) % len(games)
        seen += 1
    with _LOCK:
        _CURSOR[root] = i
    return out
