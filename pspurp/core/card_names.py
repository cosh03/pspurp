"""Names on a mounted memory stick that no PSP program can open, and their repair (no Qt).

The PSP's FAT driver reads the bytes programs pass as Shift-JIS (names.fat_name): a file the PSP knows as "café" is
"cafﾃｩ" on the stick. A computer that copies "café" in USB storage mode (an older PSPURP, a file manager) writes it
as itself, and the PSP programs asking for "café" never find it: a game's file or save is "missing" on the PSP while
the stick shows it. ``scan`` lists such names (a dry run), ``apply`` renames each to the name the PSP finds it under.

    fixes = card_names.scan(root)          # [NameFix(old, new, is_dir)], new None: the PSP can't hold the name
    done = card_names.apply(root, fixes)   # each fix gets .result
"""
from __future__ import annotations

import filecmp
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from . import names

SCAN_PREFIXES = ("PSP/GAME",)      # games, their players and the saves they keep in their folders


@dataclass
class NameFix:
    old: str                 # path on the stick now (relative to its root)
    new: Optional[str]       # path it gets (parent folders repaired too); None: no name the PSP can hold
    is_dir: bool
    stand_in: str = ""       # (new None) the ASCII stand-in lying next to it: the PSP has the file, this copy is spare
    result: str = ""         # after apply: renamed | duplicate removed | merged | kept: <why> | skipped: <why>

    @property
    def fixable(self) -> bool:
        return self.new is not None


def _child_ci(d: Path, name: str) -> Optional[Path]:
    p = d / name
    if p.exists():
        return p
    try:
        return next((c for c in d.iterdir() if c.name.lower() == name.lower()), None)
    except OSError:
        return None


def scan(root: Path, prefixes: Iterable[str] = SCAN_PREFIXES) -> list[NameFix]:
    """Every file / folder under ``prefixes`` whose name a computer wrote as itself (names.psp_name None), parents
    before children. A folder that can't be repaired is listed alone (its contents are out of the PSP's reach)."""
    root = Path(root)
    out: list[NameFix] = []
    for pre in prefixes:
        top = root
        for part in pre.split("/"):
            top = _child_ci(top, part) if top is not None else None
        if top is None or not top.is_dir():
            continue
        stack = [(top, top.relative_to(root).as_posix())]     # (folder on the stick, its path after repair)
        while stack:
            d, new_rel = stack.pop()
            try:
                entries = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError:
                continue
            for e in entries:
                is_dir = e.is_dir(follow_symlinks=False)
                good = names.psp_name(e.name) is not None
                fixed = e.name if good else names.repaired_name(e.name)
                if not good:
                    alias = names.fat_name(e.name) if fixed is None else None
                    out.append(NameFix(Path(e.path).relative_to(root).as_posix(),
                                       f"{new_rel}/{fixed}" if fixed is not None else None, is_dir,
                                       alias if alias and _child_ci(d, alias) is not None else ""))
                if is_dir and fixed is not None:
                    stack.append((Path(e.path), f"{new_rel}/{fixed}"))
    return out


def _same_file(a: Path, b: Path) -> bool:
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def _merge_dir(src: Path, dst: Path) -> list[str]:
    """Move src's contents into the existing folder dst; returns the names left behind (in both, different)."""
    left: list[str] = []
    for c in sorted(src.iterdir()):
        t = _child_ci(dst, c.name)
        if t is None:
            os.rename(c, dst / c.name)
        elif c.is_dir() and t.is_dir():
            left += [f"{c.name}/{x}" for x in _merge_dir(c, t)]
        elif c.is_file() and t.is_file() and _same_file(c, t):
            c.unlink()
        else:
            left.append(c.name)
    if not left:
        src.rmdir()
    return left


def apply(root: Path, fixes: list[NameFix]) -> list[NameFix]:
    """Rename what ``scan`` found, deepest first (a folder's contents before the folder). When the right name exists
    already (a later sync put the file back): the same file is dropped, a folder is merged into it, anything
    different is kept for the user to look at. Returns ``fixes`` with ``result`` set."""
    root = Path(root)
    for f in sorted(fixes, key=lambda f: f.old.count("/"), reverse=True):
        if f.new is None and f.stand_in:
            f.result = "skipped: a spare copy, the PSP uses the one PSPURP wrote as " + f.stand_in
            continue
        if f.new is None:
            f.result = "skipped: the PSP can't open this name (no Shift-JIS form: e.g. accented letters next to kanji)"
            continue
        src = root / f.old
        dst = src.with_name(f.new.rsplit("/", 1)[-1])
        try:
            if not src.exists() and not src.is_symlink():
                f.result = "skipped: gone"
                continue
            hit = _child_ci(src.parent, dst.name)
            if hit is None:
                os.rename(src, dst)
                f.result = "renamed"
            elif f.is_dir and hit.is_dir():
                left = _merge_dir(src, hit)
                f.result = "merged" if not left else f"kept: {len(left)} file(s) differ from the ones already there"
            elif not f.is_dir and hit.is_file() and _same_file(src, hit):
                src.unlink()
                f.result = "duplicate removed"
            else:
                f.result = f"kept: “{hit.name}” exists already and differs"
        except OSError as e:
            f.result = f"kept: {e.strerror or e}"
    return fixes


def summary(fixes: list[NameFix]) -> str:
    fixable, spare = sum(1 for f in fixes if f.fixable), sum(1 for f in fixes if f.stand_in)
    return (f"{len(fixes)} name(s) PSP programs can't open: {fixable} can be renamed, "
            f"{len(fixes) - fixable - spare} can't be stored on the PSP"
            + (f", {spare} spare (the PSP uses another copy)" if spare else ""))


def on_stick(base: Path, rel: str) -> Path:
    """``base / rel`` for a name PSP programs use, as it is on a mounted stick: each part under its on-stick name
    (names.fat_name) when that exists, else as written (a computer's copy, or a local mirror such as the shadow
    card that keeps the PSP's names), else the on-stick name."""
    cur = Path(base)
    for part in rel.split("/"):
        fat = names.fat_name(part) or part
        if fat != part and not (cur / fat).exists() and (cur / part).exists():
            cur = cur / part
        else:
            cur = cur / fat
    return cur


# ---- reading a mounted stick's files under the names PSP programs use ---------------------------------------------

def is_stick(path: Path) -> bool:
    """``path`` lies on a mounted stick (names as the FAT driver stores them), not in a shadow card's mirror on this
    PC (names as PSP programs see them: shadow.is_mirror)."""
    from .shadow import is_mirror
    p = Path(path)
    return not any(is_mirror(a) for a in (p, *p.parents))


def psp_part(fat: str) -> str:
    """One on-stick name part as PSP programs know it; a computer's own name (no PSP name) stays as it is."""
    return names.psp_name(fat) or fat


def psp_rel_of(rel: str) -> str:
    return "/".join(psp_part(p) for p in rel.split("/"))


def save_key(rel: str, stick: bool) -> str:
    """What two names of one save are compared by: the PSP's name, then lower case. (In that order: "ﾌﾟ" and its like are
    bytes of the PSP's name, some of them shown as Greek or wide letters whose lower case is another name.)"""
    return (psp_rel_of(rel) if stick else rel).lower()


def has_fat_names(path: Path) -> bool:
    """Some name in ``path`` (a file or a folder tree) differs from the name PSP programs give it ("cafﾃｩ")."""
    p = Path(path)
    if psp_part(p.name) != p.name:
        return True
    if not p.is_dir():
        return False
    return any(psp_part(c.name) != c.name for c in p.rglob("*"))


def copy_psp_named(src: Path, dest_dir: Path) -> Path:
    """Copy ``src`` (a file or a folder tree off a mounted stick) into ``dest_dir`` with every name as PSP programs
    know it (Manage "Add to library" / "Move to this PC": the library holds the PSP's names, as the sync does).
    Returns the copy. Two on-stick names that map to one PSP name keep the first (the PSP only opens that one)."""
    src = Path(src)
    out = Path(dest_dir) / psp_part(src.name)
    if not src.is_dir():
        shutil.copy2(src, out)
        return out
    out.mkdir(parents=True, exist_ok=True)
    for d, dirs, files in os.walk(src):
        rel = Path(d).relative_to(src)
        tgt = out.joinpath(*(psp_part(p) for p in rel.parts))
        for n in sorted(dirs):
            (tgt / psp_part(n)).mkdir(exist_ok=True)
        for n in sorted(files):
            t = tgt / psp_part(n)
            if not t.exists():
                shutil.copy2(Path(d) / n, t)
    return out
