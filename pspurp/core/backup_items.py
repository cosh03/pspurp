"""What a backup holds (see :mod:`backup`), by what is *wanted*: a name listed here goes in, everything else stays out
and is reported (``left_out``), so a new folder in the library can never make a backup big without anyone noticing.
Adding a file or folder with the owner's work to the library or a game's entry? Add it here too.

The mirror of the memory stick (``library/psp-shadow``) is read again from the card, but it can hold the only copy on
this PC of something the PSP wrote. A file in it stays out only when it is known to exist elsewhere: a game or player
file PSPURP wrote (the same bytes as its manifest says) or the same file in the library. Everything else goes in:
saves of a library game as one more entry in its save history, the rest under ``library/psp-saves`` by its path on the
card. What is too big, holds a key, or is only on the card itself is named in ``left_out``. A damaged manifest or index
of the mirror says nothing: its files count as unknown, and ``damaged`` names it.
"""
from __future__ import annotations

import filecmp
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Iterable, Iterator, Optional

from . import save_origin, there
from .originals_store import RECORD
from .restore_saves import holds, older_name, same_family
from .shadow import MAGIC, _in_launcher_library, placeholder_info

SETTINGS, COMPLETE = "settings", "complete"

# app data dir: what goes in (everything else there is a secret, a runtime or reproducible)
APP_FILES = ("settings.json", "lists.json", "liked-lists.json", "itch-queue.json")
SECRET_NAMES = ("community-token.json", "itch-token.json", "translate-keys.json")
_SECRET_RE = re.compile(r"token|secret|api[-_]?key|password|credential|cookie|session", re.I)
CACHE_DIRS = ("translations",)           # finished translation work (paid for): kept

SHADOW_DIR = "psp-shadow"
PSP_SAVES = "psp-saves"                  # files the PSP wrote that no library game has: <card>/<path on the card>
FOLDER_MAX = 8 << 20                     # unknown files (no saves) of one folder on the card: more stays out, named
UNKNOWN_MAX = 128 << 20                  # ... and of one card (many damaged manifests), the smallest folders first
# the library folder, top level
CARD_FILES = ("psp-card.json", "player_updates.json")         # about the card: this PC's own win over a backup's
LIB_FILES = ("library.json",) + CARD_FILES
LIB_DIRS = ("controls", PSP_SAVES)
LIB_REMADE = ("tmp", "launcher", SHADOW_DIR, "originals-holder.json")      # known, made again when needed
# a game's entry (library/games/<id>)
FIX_NOTE = "fix.json"                    # which fix pack is in the game files (game_fixes.DONE_FILE)
INDEX_FILES = ("files.json", "files.stat.json", "origin-files.json", FIX_NOTE)   # describe the game files
ENTRY_FILES = ("icon0.png", "pic1.png", "fix-options.json") + INDEX_FILES
_COVER_RE = re.compile(r"cover(-[\w-]+)?\.(png|jpe?g)", re.I)
ENTRY_DIRS = ("saves", "runlogs", "translations", "language-backup", "update-language", "pre-itch", "old-sounds")
PC_DIR, PC_OPTIONS = "godot", "options.json"                  # the conversion's files; the owner's choices in them
# the game files: only in a complete backup (of an original kept in another folder: the record of it, not the zip)
GAME_DIRS = ("game", "card", "source", RECORD, PC_DIR, "incomplete-from-psp")
EBOOT_CACHE = ("EBOOT.PBP", "EBOOT.stamp")
ENTRY_REMADE = EBOOT_CACHE + ("pspurp-cover.png", "pspurp-cover.stamp", "game.restore")
CONVERT_PREFIX = "convert-"              # a conversion's work folder (workdirs.py)
_SAVE_DIRS = {"save", "saves", "cdata", "savefiles", "savestates", "savedata"}
_SAVE_NAME = re.compile(r".*\.(lsd|srm|sav|state[\w.]*|rtc|pmem|save|eep|fla|mcr|p8d(\.txt)?)|agssave\..*|persistent(\.bin)?", re.I)
_KEY_RE = re.compile(r"\.key$|^wifi.*\.(cfg|ini|txt)$", re.I)


def is_secret(name: str) -> bool:
    n = Path(name).name
    return n in SECRET_NAMES or bool(_SECRET_RE.search(n))


def settings_item(name: str) -> bool:
    """Is ``name`` (directly in a game's entry) the owner's settings or progress?"""
    return name in ENTRY_FILES or name in ENTRY_DIRS or bool(_COVER_RE.fullmatch(name))


def _walk(root: Path, failed=None) -> Iterator[Path]:
    """Every file under ``root``. ``failed(error)``: told of a folder that can't be read."""
    for dirpath, dirnames, files in os.walk(root, onerror=failed):
        dirnames.sort()
        for n in sorted(files):
            yield Path(dirpath) / n


def _raise(e: OSError) -> None:
    if not there.missing(e):
        raise e


def _size(p: Path) -> int:
    total = 0
    for f in (_walk(p) if p.is_dir() else (p,)):
        try:
            total += f.lstat().st_size
        except OSError:
            pass
    return total


def _same(a: Path, b: Path) -> bool:
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False



def collect(kind: str, places, left_out: Optional[list] = None, damaged: Optional[list] = None) \
        -> list[tuple[str, Path]]:
    """(name in the backup, file on disk) for everything a backup of ``kind`` holds. ``left_out`` gets
    {"path", "size"} of each library item this version doesn't know, ``damaged`` {"path", "why"} of each file of the
    card mirror that should have said what is in it and doesn't. A folder of the library that can't be read raises, like
    a file of it does when it is packed."""
    from .storage import _language_dir
    out: dict[str, Path] = {}
    lib = Path(places.library)

    def add(name: str, p: Path) -> None:
        if p.name not in SECRET_NAMES:
            out.setdefault(name, p)

    def add_lib(p: Path) -> None:
        for f in (_walk(p, _raise) if there.is_dir(p) else (p,)):
            add(f"library/{f.relative_to(lib).as_posix()}", f)

    def unknown(p: Path) -> None:
        if left_out is not None:
            left_out.append({"path": p.relative_to(lib).as_posix(), "size": _size(p)})

    for n in APP_FILES:
        p = Path(places.app_dir) / n
        if there.is_file(p) and not is_secret(n):
            add(f"app/{n}", p)
    if there.is_dir(lib):
        for top in sorted(lib.iterdir()):
            if top.name in LIB_DIRS + LIB_FILES and top.name in (LIB_DIRS if there.is_dir(top) else LIB_FILES):
                add_lib(top)
            elif top.name != "games" and top.name not in LIB_REMADE:
                unknown(top)
        games = lib / "games"
        for entry in [games / n for n in there.listdir(games)]:
            if not there.is_dir(entry):
                continue
            for item in sorted(entry.iterdir()):
                n = item.name
                if settings_item(n):
                    add_lib(item)
                elif n in GAME_DIRS:
                    if kind == COMPLETE:
                        add_lib(item)
                    elif n == "game":
                        # translations live in the game's Language folder: the owner's work, always kept
                        lang = _language_dir(item)
                        for f in _walk(lang, _raise) if lang is not None else ():
                            add(f"library/games/{entry.name}/language-backup/{f.relative_to(lang).as_posix()}", f)
                    elif n == PC_DIR and there.is_file(item / PC_OPTIONS):
                        add_lib(item / PC_OPTIONS)
                elif n not in ENTRY_REMADE and not n.startswith(CONVERT_PREFIX):
                    unknown(item)
        for name, p in psp_saves(lib / SHADOW_DIR, lib, left_out, damaged=damaged):
            name = f"library/{name}"
            here = out.get(name)                         # from an earlier restore: library/psp-saves
            if here is not None and not _same(here, p):
                if here.stat().st_mtime > p.stat().st_mtime:
                    here, p = p, here
                # both go in, the newer one under the path on the card (the other: unless an older copy is the same)
                if not any(n != name and same_family(Path(n), Path(name)) and _same(here, f) for n, f in out.items()):
                    out[older_name(Path(name), lambda o: o.as_posix() in out).as_posix()] = here
            out[name] = p
    for d in CACHE_DIRS:
        root = Path(places.cache_dir) / d
        if there.is_dir(root):
            for f in _walk(root, _raise):
                add(f"cache/{f.relative_to(places.cache_dir).as_posix()}", f)
    return list(out.items())


# ---- what the PSP wrote, from the mirror of its memory stick --------------------------------------------------------
def looks_like_save(rel: str) -> bool:
    *dirs, name = rel.lower().split("/")
    return bool(_SAVE_DIRS.intersection(dirs)) or bool(_SAVE_NAME.fullmatch(name))


def _folder(rel: str) -> str:
    """The folder on the card that ``rel`` counts for (FOLDER_MAX): its game's in the PSPURP folder, else the third
    level (PSP/GAME/<name>)."""
    from . import pspurp
    parts, inner = rel.split("/"), pspurp.split_install(rel) or []
    if len(inner) > 2 and inner[0].lower() == "games":
        return "/".join(parts[:len(parts) - len(inner) + 2])
    return "/".join(parts[:3])


def _real(p: Path) -> bool:
    """A file with its own bytes (not a placeholder of the mirror)."""
    with open(p, "rb") as f:
        return f.read(len(MAGIC)) != MAGIC


def _stamp(files: list[Path]) -> str:
    """When the newest of these saves was written, as a save history name: an old copy never ranks above a newer
    backup in the history (twoway takes the newest entry as the PC's side)."""
    t = min(max(p.stat().st_mtime for p in files), time.time())
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(max(t, 0)))


class _Library:
    """What the library folders ``roots`` hold, by content."""

    def __init__(self, roots: list[Path]) -> None:
        self.roots = roots
        self._sizes: Optional[dict[int, list[Path]]] = None
        self._shas: dict[Path, str] = {}

    def _files(self) -> Iterator[Path]:
        for lib in self.roots:
            games = lib / "games"
            for entry in games.iterdir() if games.is_dir() else ():
                for item in entry.iterdir() if entry.is_dir() else ():
                    if settings_item(item.name) or item.name in GAME_DIRS + ENTRY_REMADE:
                        yield from _walk(item) if item.is_dir() else (item,)

    def sha(self, p: Path) -> str:
        if p not in self._shas:
            with open(p, "rb") as f:
                self._shas[p] = hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") \
                    else hashlib.sha256(f.read()).hexdigest()
        return self._shas[p]

    def has(self, p: Path, size: int, any_name: bool) -> bool:
        """The same file: same bytes and name (small files are often alike by chance; ``any_name``: bytes only)."""
        if self._sizes is None:
            self._sizes = {}
            for f in self._files():
                try:
                    self._sizes.setdefault(f.lstat().st_size, []).append(f)
                except OSError:
                    pass
        for f in self._sizes.get(size, ()):
            try:
                if (any_name or f.name.lower() == p.name.lower()) and self.sha(f) == self.sha(p):
                    return True
            except OSError:
                pass
        return False


def _systems(lib: Path) -> dict[str, tuple[str, str]]:
    """{game id: (system, main file)} from the library file."""
    try:
        games = json.loads((lib / "library.json").read_text(encoding="utf-8")).get("games", [])
        return {g["id"]: (g.get("system") or "", g.get("rom") or "") for g in games}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _saves_of(cg, records: dict) -> dict[str, Path]:
    """{label: file} of a game on the card. One removed by an older PSPURP doesn't say its system: the library does."""
    from . import systems
    if cg.removed and not cg.manifest.get("system") and cg.game_id in records:
        sysid, rom = records[cg.game_id]
        try:
            found = systems.get(sysid).save_files(cg.path, cg.card_root, rom)
        except OSError:
            found = []
    else:
        found = cg.save_files()
    return {sf.label: Path(sf.path) for sf in found}


_TEXTS = ("game_id", "kind", "system", "title", "rom", "layout")     # of a manifest


def _load(p: Path):
    """(content of a JSON file, "") or (None, what is wrong with it)."""
    try:
        text = p.read_text(encoding="utf-8")
        return (json.loads(text), "") if text.strip() else (None, "empty")
    except OSError:
        return None, "can't be read"
    except (ValueError, RecursionError):
        return None, "not valid JSON"


def _read_manifest(p: Path) -> tuple[dict, str]:
    """({file, lower case: [size, sha]}, what is wrong with the manifest). With anything wrong it lists nothing."""
    from . import sync
    m, why = _load(p)
    if why:
        return {}, why
    if not sync.is_our_manifest(m):
        return {}, "not a PSPURP manifest"
    files = m.get("files") or {}
    if any(not isinstance(m.get(k) or "", str) for k in _TEXTS) or not isinstance(files, dict) \
            or not all(isinstance(v, (list, tuple)) and len(v) >= 2 for v in files.values()):
        return {}, "values of the wrong type"
    return {k.lower(): v for k, v in files.items()}, ""


def _read_index(p: Path) -> tuple[dict, str]:
    """(the good entries of a mirror's shadow.json, {path on the card: [size, time, sha, real]}; what is wrong)."""
    d, why = _load(p)
    if why:
        return {}, why
    entries = d.get("entries") if isinstance(d, dict) else None
    if not isinstance(entries, dict):
        return {}, "values of the wrong type"
    good = {rel: e for rel, e in entries.items() if isinstance(e, list) and len(e) >= 4
            and isinstance(e[0], (int, float)) and 0 <= e[0] < 1 << 63 and isinstance(e[2] or "", str)
            and not re.search("[\ud800-\udfff]", rel)}
    return good, "" if len(good) == len(entries) else "values of the wrong type"


def _unread(p: Path) -> set[str]:
    """Card paths of a mirror's shadow.json that its last check couldn't read: the mirror may have an older copy."""
    d, _why = _load(p)
    bad = d.get("unread") if isinstance(d, dict) else None
    return {r for r in bad if not re.search("[\ud800-\udfff]", r)} if isinstance(bad, dict) else set()


def _card_games(card: Path, bad: set) -> Iterator:
    """The games with a manifest of ours in the mirror, but those in the folders ``bad`` (damaged manifest)."""
    from . import sync
    for d, in_pspurp in sync._game_dirs(card):
        if d.relative_to(card).as_posix().lower() in bad:
            continue
        m = sync.read_manifest(d)
        cg = sync._managed(m, d, card, in_pspurp) if m else None
        if cg is not None:
            yield cg


def psp_saves(shadows: Path, lib: Path, left_out: Optional[list] = None, also: Iterable[Path] = (),
              damaged: Optional[list] = None) -> list[tuple[str, Path]]:
    """(path in the library, file) of everything in the card mirrors under ``shadows`` that isn't known to exist
    elsewhere (module docstring). ``lib``: the library folder it goes into; ``also``: others to look in. Reads only."""
    out: list[tuple[str, Path]] = []
    try:
        mirrors = [Path(shadows) / n for n in there.listdir(shadows) if there.is_dir(Path(shadows) / n / "card")]
    except OSError:
        if damaged is not None:
            damaged.append({"path": SHADOW_DIR, "why": "can't be read"})
        return []
    known = _Library([Path(lib), *also])
    history: dict[str, list[dict[str, Path]]] = {}      # game id -> its save sets, {label: file}
    names: set[str] = set()
    for mirror in mirrors:
        out += _from_mirror(mirror, Path(lib), known, history, names, left_out, damaged)
    return out


def _from_mirror(mirror: Path, lib: Path, known: _Library, history: dict, names: set, left_out: Optional[list],
                 damaged: Optional[list] = None) -> list[tuple[str, Path]]:
    from . import sync
    card = mirror / "card"
    out: list[tuple[str, Path]] = []

    def leave(rel: str, size: int, why: str) -> None:
        if left_out is not None:
            left_out.append({"path": f"{SHADOW_DIR}/{mirror.name}/card/{rel}", "size": size, "why": why})

    def broken(rel: str, why: str) -> None:
        if why and damaged is not None:
            damaged.append({"path": f"{SHADOW_DIR}/{mirror.name}/{rel}", "why": why})
    entries, why = _read_index(mirror / "shadow.json")
    broken("shadow.json", why)
    old = _unread(mirror / "shadow.json")                # on the card there may be a newer one
    bad: set[str] = set()                                # folders (lower case) whose manifest is damaged
    real: dict[str, Path] = {}                           # path on the card -> file with its own bytes
    manifests: dict[str, dict] = {}                      # folder on the card -> {file, lower case: [size, sha]}
    for p in _walk(card, lambda e: broken(f"card/{Path(e.filename).relative_to(card).as_posix()}", "can't be read")):
        rel = p.relative_to(card).as_posix()
        try:
            if not _real(p):
                if rel not in entries or entries[rel][3]:  # the index doesn't know: the placeholder itself does
                    info = placeholder_info(p)
                    sha = info.get("sha") if isinstance(info, dict) else ""
                    entries[rel] = [p.stat().st_size, 0, sha if isinstance(sha, str) else "", False]
                continue
        except OSError:
            leave(rel, 0, "can't be read")
            continue
        real[rel] = p
        if p.name == sync.MANIFEST:
            folder = rel.rpartition("/")[0].lower()
            manifests[folder], why = _read_manifest(p)
            if why:
                bad.add(folder)
                broken(f"card/{rel}", why)

    def ours(rel: str, p: Path, size: int) -> bool:
        """Written by PSPURP and unchanged since."""
        parts = rel.lower().split("/")
        for i in range(len(parts) - 1, 0, -1):
            v = manifests.get("/".join(parts[:i]), {}).get("/".join(parts[i:]))
            if isinstance(v, (list, tuple)) and len(v) >= 2 and v[0] == size and v[1] == known.sha(p):
                return True
        return False

    records = _systems(lib)
    done: set[Path] = set()                              # in a save history, or on the way into one
    try:
        on_card = list(_card_games(card, bad))
    except (OSError, ValueError):
        on_card = []                                     # everything goes in by its path below
    for cg in on_card:
        gid = cg.game_id
        if not re.fullmatch(r"[\w-]+", gid) or not (lib / "games" / gid).is_dir():
            continue
        have = {p for rel, p in real.items() if rel not in old}     # (an old copy is no save of today: by its path)
        files = {k: p for k, p in _saves_of(cg, records).items() if p in have}
        if not files:
            continue
        if gid not in history:
            sd = lib / "games" / gid / "saves"
            history[gid] = [{f.relative_to(b).as_posix(): f for f in _walk(b)}
                            for b in (sorted(sd.iterdir()) if sd.is_dir() else ()) if b.is_dir()]
        if not any(holds(h, files) for h in history[gid]):
            try:
                base = f"games/{gid}/saves/{_stamp(list(files.values()))}-psp"
            except OSError:
                continue                                 # by its path below
            name = save_origin.free_name(base, save_origin.tag_for(card),        # (which PSP's saves these are)
                                         lambda n: n in names or (lib / n).exists())
            names.add(name)
            history[gid].append(files)
            out += [(f"{name}/{k}", p) for k, p in sorted(files.items())]
        done.update(files.values())

    other: dict[str, list[tuple[str, Path, int]]] = {}   # folder on the card -> unknown files that aren't saves
    keep: list[tuple[str, Path]] = []
    for rel, p in real.items():
        if p in done:
            continue
        try:
            size = p.stat().st_size
            if not size or ours(rel, p, size):
                continue
            if looks_like_save(rel):
                keep.append((rel, p))
                if rel in old:
                    leave(rel, size, "couldn't be read from the memory stick: this is the copy from before")
            elif p.name == sync.MANIFEST or known.has(p, size, any_name=_in_launcher_library(rel)):
                continue
            elif is_secret(p.name) or _KEY_RE.search(p.name):
                leave(rel, size, "may hold a key or a password")
            else:
                other.setdefault(_folder(rel), []).append((rel, p, size))
        except OSError:
            leave(rel, 0, "can't be read")
    room = UNKNOWN_MAX
    for total, folder in sorted((sum(s for _r, _p, s in files), folder) for folder, files in other.items()):
        files = other[folder]
        if total > min(FOLDER_MAX, room):
            leave(folder, total, f"{len(files)} files PSPURP doesn't know, too big; they are on the memory stick")
        else:
            room -= total
            keep += [(rel, p) for rel, p, _s in files]
    kept_dirs = {rel.rpartition("/")[0] for rel, _p in keep}
    for d in sorted(kept_dirs | {a for k in kept_dirs for a in _parents(k)}):
        m = f"{d}/{sync.MANIFEST}"                       # says which game's files these are
        if d and m in real:
            keep.append((m, real[m]))
    out += [(f"{PSP_SAVES}/{mirror.name}/{rel}", p) for rel, p in sorted(set(keep))]
    unread: dict[str, list[int]] = {}                    # folder -> sizes of its saves the mirror has no bytes of
    for rel, e in entries.items():
        try:
            if rel not in real and looks_like_save(rel) and not _listed(manifests, rel, e[0], e[2]):
                unread.setdefault(rel.rpartition("/")[0], []).append(int(e[0]))
        except (IndexError, TypeError, ValueError):
            continue
    for folder, sizes in sorted(unread.items()):
        leave(folder, sum(sizes), f"{len(sizes)} files that are only on the memory stick")
    return out


def _parents(rel: str) -> Iterator[str]:
    while "/" in rel:
        rel = rel.rpartition("/")[0]
        yield rel


def _listed(manifests: dict, rel: str, size: int, sha: str) -> bool:
    low = rel.lower()
    for d in _parents(low):
        v = manifests.get(d, {}).get(low[len(d) + 1:])
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            return v[0] == size and (not sha or v[1] == sha)
    return False
