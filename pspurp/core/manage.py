"""Manage the games on a memory stick: list them, delete them, move them to the PC.

Only RPG Maker 2000/2003 game folders PSPURP can see (ours, or hand-copied ones with ``RPG_RT.ldb`` +
``RPG_RT.lmt``) are ever listed or deleted; other homebrew is left alone. A delete renames the folder to a
trash name first and removes that, so an interrupted delete never leaves a half-game that looks whole.
Symbolic links are removed as links, never followed.
"""
from __future__ import annotations

import errno
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import card as cardmod
from . import detect, importer, plancache, runlog, save_origin, saves as savesmod, sync, unread
from .errors import PSPURPError
from .report import plural
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library
from .settings import Layout
from .sync import CardGame, SyncState

TRASH_SUFFIX = ".pspurp-trash"


@dataclass
class CardEntry:
    """One game on the memory stick, as the Manage view shows it."""
    card_game: CardGame
    title: str
    size_bytes: int                      # everything in the folder, EBOOT and saves included
    saves: int
    game_id: str = ""                    # library id, "" when the game is only on the PSP
    state: Optional[SyncState] = None    # for library games: SYNCED / OUTDATED
    icon_png: bytes = b""
    card_id: str = ""                    # the memory stick it was listed on (save_origin.card_of)

    @property
    def in_library(self) -> bool:
        return self.game_id != ""

    @property
    def hand_copied(self) -> bool:
        return not self.card_game.managed

    @property
    def path(self) -> Path:
        return self.card_game.path

    @property
    def key(self) -> str:
        return str(self.card_game.path)


def folder_size(folder: Path) -> int:
    n = 0
    try:
        for p in folder.rglob("*"):
            if p.is_file() and not p.is_symlink():
                n += p.stat().st_size
    except OSError:
        pass
    return n


@plancache.in_pass
def list_card_games(lib: Library, card_root: Path, layout: Layout) -> list[CardEntry]:
    """Every game PSPURP can see on the card, library games first (by title)."""
    card_root = Path(card_root)
    status = sync.card_status(lib, card_root, layout)
    runlog.collect_quietly(lib, status, card_root)
    by_path: dict[str, tuple[str, Optional[SyncState]]] = {}
    for gid, gs in status.games.items():
        if gs.card_game is not None and not gs.card_game.removed:
            by_path[str(gs.card_game.path)] = (gid, gs.state)
    out: list[CardEntry] = []
    card_id = save_origin.card_of(card_root)
    for cg in sync.scan_all_games(card_root):
        if cg.removed:
            continue
        gid, state = by_path.get(str(cg.path), ("", None))
        title, icon, _pic = sync._eboot_info(cg.path)
        if gid:
            title = lib.get(gid).title
        else:
            title = cg.title or title or cg.path.name
        out.append(CardEntry(cg, title, folder_size(cg.path), len(cg.saves()), gid, state, icon, card_id))
    out.sort(key=lambda e: (not e.in_library, e.title.lower()))
    return out


@dataclass
class DeleteResult:
    title: str
    freed_bytes: int = 0
    saves_backed_up: int = 0
    saves_kept: bool = False
    moved_to_pc: Optional[GameRecord] = None
    notes: list[str] = field(default_factory=list)


def _check_deletable(cg: CardGame, card_root: Path) -> Path:
    """The folder, once it is proven to be a game folder inside PSP/GAME of this card."""
    try:
        return _checked_folder(cg, card_root)
    except OSError as e:        # up to Python 3.13 Path.is_symlink, exists … raise when the stick can't be read
        raise PSPURPError(f"“{cg.title}” was left alone: its folder couldn't be read ({e.strerror or e}).") from e


def _checked_folder(cg: CardGame, card_root: Path) -> Path:
    folder = Path(cg.path)
    groot = cardmod.game_root(Path(card_root))
    if folder.is_symlink():
        raise PSPURPError(f"“{folder.name}” is a link, not a folder, so PSPURP won't touch it.")
    try:
        inside = folder.resolve().is_relative_to(groot.resolve())
    except OSError:
        inside = False
    if not inside or folder.resolve() == groot.resolve():
        raise PSPURPError(f"“{folder.name}” isn't inside the PSP/GAME folder of this memory stick.")
    from . import systems
    if not (sync.read_manifest(folder) or detect.is_2k_game_dir(folder) or systems.detect_card_folder(folder, card_root)):
        raise PSPURPError(f"“{folder.name}” doesn't look like a game PSPURP knows, so it leaves it alone.")
    return folder


def _listed(folder: Path) -> set[str]:
    """Every file (and link) in ``folder``, relative. A folder that can't be read raises: it isn't empty."""
    def fail(e: OSError) -> None:
        raise e
    out = set()
    for d, dirs, files in os.walk(folder, onerror=fail):
        out |= {(Path(d) / n).relative_to(folder).as_posix()
                for n in files + [x for x in dirs if (Path(d) / x).is_symlink()]}
    return out


def _rmtree(folder: Path, known: set[str]) -> bool:
    """Delete the ``known`` files of ``folder``, then the folders that are empty. False: something nobody has seen is
    still in it (a listing of a failing stick can leave files out): that isn't deleted."""
    try:
        for rel in known:
            (folder / rel).unlink(missing_ok=True)      # (links as links; never followed)
        for d, dirs, _files in os.walk(folder, topdown=False):
            for n in dirs:
                if not (Path(d) / n).is_symlink():
                    _rmdir(Path(d) / n)
        return _rmdir(folder)
    except OSError as e:
        raise PSPURPError(f"“{folder.name.removesuffix(TRASH_SUFFIX)}” couldn't be deleted completely. "
                             "Is the memory stick write-protected?") from e


def _rmdir(folder: Path) -> bool:
    try:
        folder.rmdir()
    except OSError as e:
        if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return False
        raise
    return True


def _trash(folder: Path, known: set[str]) -> bool:
    """Remove a folder (renamed first, so a pulled cable never leaves a half one). False: it is back in its place with
    what nobody had seen in it."""
    trash = folder.with_name(folder.name + TRASH_SUFFIX)
    try:
        os.rename(folder, trash)
    except OSError as e:
        raise PSPURPError(f"“{folder.name}” couldn't be deleted. Is the memory stick write-protected?") from e
    if _rmtree(trash, known):
        return True
    os.rename(trash, folder)
    return False


def _check_saves(cg: CardGame, card_root: Path) -> None:
    """Before the folder goes: a read error on the card looks like "no saves", and nobody was told they would go."""
    from .cardfs import MountedCardFS
    from .shadow import is_mirror
    why = unread.why_held(card_root, [cg.path], cg.saves())
    if why:                                  # (a shadow card: its files are as the last check left them)
        raise PSPURPError(why)
    if is_mirror(card_root):
        return
    try:
        dirs = {Path(cg.path)} | {Path(sf.path).parent for sf in cg.sys.save_files(cg.path, cg.card_root, cg.rom)}
        fs = MountedCardFS(Path(card_root))
        for d in sorted(dirs):
            if d.is_relative_to(card_root):
                fs.manifest(d.relative_to(card_root).as_posix())
    except (OSError, PSPURPError) as e:
        raise PSPURPError(f"“{cg.title}” wasn't deleted: its folder or saves couldn't be read from the memory stick "
                          f"({getattr(e, 'strerror', '') or e}).") from e


class MoreSaves(PSPURPError):
    """The game has more saves on the card than he was told when he chose to delete them: a new question."""


def _keys(cg: CardGame, names: Iterable[str]) -> set[str]:
    """Save names off this card, to compare: on a mounted stick "cafﾃｩ" is the PSP's (and a backup's) "café" (#94)."""
    from . import card_names
    stick = card_names.is_stick(cg.path)
    return {card_names.save_key(n, stick) for n in names}


def _check_all(cg: CardGame, seen: set[str], have: Iterable[str]) -> None:
    """Every save any listing has shown (``seen``, keys: _keys) is one that is backed up or that he was told of
    (``have``, too): a stick that lists a save one time and not the next would lose it."""
    lost = sorted(set(seen) - set(have))
    if lost:
        raise PSPURPError(f"“{cg.title}” wasn't deleted: the memory stick doesn't show all of its saves every time "
                          f"({', '.join(lost)}). Try again, or repair the memory stick first.")


def delete_card_game(cg: CardGame, card_root: Path, lib: Optional[Library] = None, backup_saves: bool = True,
                     keep_saves: bool = False, told: Optional[int] = None) -> DeleteResult:
    """Delete a game folder from the card.

    ``backup_saves``: copy its ``Save*.lsd`` into the library first (library games only).
    ``keep_saves``: leave the save files on the card (the folder stays with just the saves in it).
    ``told``: the number of saves he was told go with it. More by now that can't be backed up: nothing is deleted.
    Only files that were listed before are deleted; a folder is renamed to a trash name and then removed, so a pulled
    cable never leaves a half game."""
    folder = _check_deletable(cg, card_root)
    _check_saves(cg, card_root)
    res = DeleteResult(cg.title)
    seen = _keys(cg, (p.name for p in cg.saves()))
    try:
        known = _listed(folder)
    except OSError as e:
        raise PSPURPError(f"“{cg.title}” wasn't deleted: its folder couldn't be read ({e.strerror or e}).") from e
    seen |= _keys(cg, (r for r in known if "/" not in r and sync.is_save(r)))
    save_files = cg.saves()
    now = _keys(cg, (p.name for p in save_files))
    _check_all(cg, seen, now)
    if told is not None and len(save_files) > told and not keep_saves and not (
            backup_saves and lib is not None and cg.game_id and cg.game_id in lib):
        n = len(save_files)
        raise MoreSaves(f"Nothing was removed: it has {plural(n, 'save file')} on the PSP, {told or 'none'} "
                          f"{'was' if told == 1 else 'were'} known when you chose to delete them. Remove it again if "
                          f"{'it' if n == 1 else 'they'} may go too.")
    if backup_saves and save_files and lib is not None and cg.game_id and cg.game_id in lib:
        try:
            b = savesmod.backup_saves(lib, cg.game_id, card_root)
        except OSError as e:
            raise PSPURPError(f"“{cg.title}” wasn't deleted: its saves couldn't be backed up "
                              f"({e.strerror or e}).") from e
        if b is None:
            raise PSPURPError(f"“{cg.title}” wasn't deleted: its saves couldn't be backed up.")
        _check_all(cg, seen | now, [Path(f).name.lower() for f in b.files])
        res.saves_backed_up = len(b.files)
        if res.saves_backed_up:
            res.notes.append(f"{plural(res.saves_backed_up, 'save file')} backed up to this PC")
    before = folder_size(folder)
    if keep_saves and save_files:
        kept = {p.name for p in save_files} | {sf.label.split("/", 1)[0] for sf in cg.save_files()}
        for p in list(folder.iterdir()):
            if p.name in kept:
                continue
            if p.is_dir() and not p.is_symlink():
                _trash(p, {r[len(p.name) + 1:] for r in known if r.startswith(p.name + "/")})
            elif p.name in known:
                p.unlink()
        left = any(True for _ in folder.iterdir())
        if not left:
            folder.rmdir()           # its saves live outside the folder (a shared player's save folder)
        elif cg.game_id:
            # marked removed like a sync's own removal: the Saves page still finds these saves, and a put-back
            # copies the game into this same folder instead of a second "<name>2" (sync._pick_target)
            _mark_removed(cg, folder)
        res.saves_kept = True
        res.notes.append(f"{plural(len(kept), 'save file')} kept on the memory stick")
        res.freed_bytes = before - (folder_size(folder) if left else 0)
        if getattr(cg, "in_pspurp", False):
            sync.refresh_pspurp_index(lib, card_root)
        return res
    if _trash(folder, known):
        res.freed_bytes = before
    else:
        res.freed_bytes = max(0, before - folder_size(folder))
        res.saves_kept = True
        res.notes.append("something the memory stick hadn't listed before was in its folder: that stays there")
        if cg.game_id:
            _mark_removed(cg, folder)
    if getattr(cg, "in_pspurp", False):
        sync.refresh_pspurp_index(lib, card_root)    # the launcher's game list and cover go with the folder
    return res


def _mark_removed(cg: CardGame, folder: Path) -> None:
    sync.write_manifest(folder, {"app": sync.APP_TAG, "kind": "game", "game_id": cg.game_id,
                                 "system": cg.system,      # tells where its saves are
                                 "title": cg.title, "removed": True, "files": {}, "updated": sync.now_iso()})


def _all_backed_up(cg: CardGame, lib: Library, game_id: str) -> bool:
    from . import card_names
    backups = [(b.path / f) for b in savesmod.list_backups(lib, game_id) for f in b.files]
    stick = card_names.is_stick(cg.path)         # (the library has the PSP's names)
    for sf in cg.save_files():
        data, name = Path(sf.path).read_bytes(), card_names.save_key(Path(sf.path).name, stick)
        if not any(p.name.lower() == name and p.read_bytes() == data for p in backups):
            return False
    return True


def move_to_pc(cg: CardGame, card_root: Path, lib: Library, progress: Optional[ProgressFn] = None,
               cancel: Optional[CancelToken] = None) -> DeleteResult:
    """Add a game to the library from the card, check the copy, then delete it from the card.

    Its saves become the first backup in the library (part of the import), so nothing is lost."""
    folder = _check_deletable(cg, card_root)
    _check_saves(cg, card_root)
    n_saves = len(cg.saves())
    rep = Reporter(progress)
    rep(0.0, f"Copying “{cg.title}” to this PC…")
    rec = importer.import_from_card(cg, lib, rep.sub(0.0, 0.9), cancel)
    check(cancel)
    rep(0.9, f"Checking the copy of “{cg.title}”…")
    if cg.system == "rpgmaker":
        ldb = detect._ci_child(folder, "RPG_RT.ldb")
        want = sync._cached_sha(ldb) if ldb is not None else ""
        main = "rpg_rt.ldb"
    else:
        want = cg.ldb_sha or (sync._cached_sha(cg.rom_path) if cg.rom_path is not None and cg.rom_path.is_file() else "")
        main = rec.rom.lower()
    idx = lib.file_index(rec.id)
    have = next((v[1] for rel, v in idx.items() if rel.lower() == main), "")
    if not idx or not want or have != want:
        raise PSPURPError(f"The copy of “{cg.title}” on this PC doesn't match the one on the memory stick, "
                             "so nothing was deleted. The game stays in the library; check it and try again.")
    if (n_saves and not savesmod.list_backups(lib, rec.id)) or not _all_backed_up(cg, lib, rec.id):
        raise PSPURPError(f"The saves of “{cg.title}” weren't backed up, so nothing was deleted.")
    rep(0.95, f"Deleting “{cg.title}” from the memory stick…")
    res = delete_card_game(cg, card_root, lib, backup_saves=False, told=len(cg.saves()))
    res.moved_to_pc = rec
    if n_saves:
        res.notes.insert(0, f"{plural(n_saves, 'save file')} {'is' if n_saves == 1 else 'are'} now a backup on this PC")
    rep(1.0, "Done.")
    return res
