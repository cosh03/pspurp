"""Saves of a restored backup and of this PC, put together: nothing is replaced. Same name, other content: the newer one
keeps the name, the other stays next to it under a name of its own."""
from __future__ import annotations

import filecmp
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from . import save_origin, there
STAMP = "%Y%m%d-%H%M%S"


def tree(d: Path) -> dict[str, Path]:
    """(What can't be read raises: the old library goes after a restore, with whatever wasn't moved out of it.)"""
    return {p.relative_to(d).as_posix(): p for p in there.files(d)} if there.is_dir(d) else {"": d}


def holds(have: dict[str, Path], want: dict[str, Path]) -> bool:
    """Is every file of ``want`` in ``have`` with the same content?"""
    try:
        return all(k in have and filecmp.cmp(p, have[k], shallow=False) for k, p in want.items())
    except OSError:
        return False


def _written(p: Path) -> float:
    return max((f.stat().st_mtime for f in tree(p).values()), default=0.0)


def _stamp(name: str) -> Optional[datetime]:
    try:
        return datetime.strptime(name[:15], STAMP)
    except ValueError:
        return None


def _rank(d: Path) -> tuple:                     # as saves.list_backups: the highest is the PC's side in a sync
    return _stamp(d.name) or datetime.fromtimestamp(d.stat().st_mtime), d.name


def _free_name(name: str, step: int, word: str, taken, whose: str = "") -> str:
    """A save history name ``step`` seconds from ``name``'s, so it ranks below (-1) or above (1) it. ``whose``: the
    PSP the saves are from (save_origin's tag), as in the name they had."""
    t = _stamp(name)
    n = 0
    while True:
        n += 1
        if t is not None:
            new = f"{(t + timedelta(seconds=step * n)).strftime(STAMP)}-{word}{whose}"
        else:
            new = f"{name}-{word}{f'-{n}' if n > 1 else ''}{whose}"
        if not taken(new):
            return new


def merge_saves(here: Path, restored: Path, journal) -> bool:
    """Move this PC's save history ``here`` into the backup's, ``restored`` (staged). True when this PC's newest saves
    are newer than the backup's newest."""
    from .library import rmtree_force
    restored.mkdir(parents=True, exist_ok=True)
    mine = [d for d in sorted(here.iterdir())]
    for d in sorted(restored.glob("*-psp*")):    # taken from the mirror: this PC may have it in its history by now
        if any(m.is_dir() and holds(tree(m), tree(d)) for m in mine if m.name != d.name):
            rmtree_force(d)

    def taken(n: str) -> bool:
        return (restored / n).exists() or (here / n).exists()

    def top(dirs):
        dirs = [d for d in dirs if d.is_dir() and tree(d)]
        return max(dirs, key=_rank, default=None)
    m_top, b_top = top(mine), top(restored.iterdir())
    newer = m_top is not None and (b_top is None or _written(m_top) > _written(b_top)) and \
        not (b_top is not None and holds(tree(b_top), tree(m_top)))
    bump = newer and b_top is not None and m_top.name != b_top.name and _rank(m_top) < _rank(b_top)
    bump_to = _free_name(b_top.name, 1, "this-pc", taken, save_origin.tag_of(m_top.name)) if bump else ""
    for d in mine:
        dst = restored / d.name
        if bump and d == m_top:
            dst = restored / bump_to             # an older name than the backup's newest: still ranks first
        if dst.exists():
            a, b = tree(d), tree(dst)
            if a.keys() == b.keys() and holds(b, a):
                continue
            if _written(d) >= _written(dst):
                if any(m not in (d, dst) and m.is_dir() and holds(tree(m), b)
                       for m in (*restored.iterdir(), *mine)):           # kept by an earlier restore
                    rmtree_force(dst) if dst.is_dir() else dst.unlink()
                else:                                    # staged: nothing to undo
                    os.replace(dst, restored / _free_name(d.name, -1, "from-backup", taken, save_origin.tag_of(d.name)))
            else:
                dst = restored / _free_name(d.name, -1, "this-pc", taken, save_origin.tag_of(d.name))
        journal.move(d, dst)
    return newer


_OLDER = re.compile(r"(?: \(older(?: \d+)?\))+$")


def older_name(p: Path, taken) -> Path:
    """``x.srm`` → ``x (older).srm``, ``x (older 2).srm``…: a free name next to it for the older of two files."""
    n = 1
    stem = _OLDER.sub("", p.stem)
    while taken(other := p.with_name(f"{stem} (older{f' {n}' if n > 1 else ''}){p.suffix}")):
        n += 1
    return other


def same_family(a: Path, b: Path) -> bool:
    """The same file but for "(older N)" in the name?"""
    return a.parent == b.parent and a.suffix == b.suffix and _OLDER.sub("", a.stem) == _OLDER.sub("", b.stem)


def _kept_already(p: Path, dst: Path) -> bool:
    """Does another file of ``dst``'s family, in its folder, hold the content of ``p``?"""
    return any(o != dst and o != p and same_family(o, dst) and o.is_file() and filecmp.cmp(p, o, shallow=False)
               for o in dst.parent.iterdir())


def merge_files(here: Path, restored: Path, journal, keep_both: bool = False) -> None:
    """Move the files of ``here`` the backup's folder ``restored`` (staged) lacks into it. ``keep_both``: also those
    whose content differs, unless an "(older N)" copy with that content is there already (from an earlier restore)."""
    files = [(p, restored / rel) for rel, p in sorted(tree(here).items())]
    # the ones without a namesake first: then every "(older N)" copy of this PC is in place to compare with
    for p, dst in sorted(files, key=lambda f: f[1].exists()):
        if dst.exists():
            if not keep_both or filecmp.cmp(p, dst, shallow=False):
                continue
            newer = p.stat().st_mtime >= dst.stat().st_mtime
            if _kept_already(dst if newer else p, dst):
                if newer:
                    dst.unlink()                 # a staged copy
                    journal.move(p, dst)
                continue
            other = older_name(dst, lambda o: o.exists() or (here / o.relative_to(restored)).exists())
            if newer:
                os.replace(dst, other)
            else:
                dst = other
        journal.move(p, dst)
