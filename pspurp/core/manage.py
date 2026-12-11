"""Manage the games on a memory stick: list them, delete them, move them to the PC.

Only RPG Maker 2000/2003 game folders PSPURP can see (ours, or hand-copied ones with ``RPG_RT.ldb`` +
``RPG_RT.lmt``) are ever listed or deleted; other homebrew is left alone. A delete renames the folder to a
trash name first and removes that, so an interrupted delete never leaves a half-game that looks whole.
Symbolic links are removed as links, never followed.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import card as cardmod
from . import detect, importer, plancache, runlog, saves as savesmod, sync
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
    for cg in sync.scan_all_games(card_root):
        if cg.removed:
            continue
        gid, state = by_path.get(str(cg.path), ("", None))
        title, icon, _pic = sync._eboot_info(cg.path)
        if gid:
            title = lib.get(gid).title
        else:
            title = cg.title or title or cg.path.name
        out.append(CardEntry(cg, title, folder_size(cg.path), len(cg.saves()), gid, state, icon))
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


def _rmtree(folder: Path) -> None:
    try:
        shutil.rmtree(folder)      # removes links as links; never follows them
    except OSError as e:
        raise PSPURPError(f"“{folder.name.removesuffix(TRASH_SUFFIX)}” couldn't be deleted completely. "
                             "Is the memory stick write-protected?") from e


def delete_card_game(cg: CardGame, card_root: Path, lib: Optional[Library] = None, backup_saves: bool = True,
                     keep_saves: bool = False) -> DeleteResult:
    """Delete a game folder from the card.

    ``backup_saves``: copy its ``Save*.lsd`` into the library first (library games only).
    ``keep_saves``: leave the save files on the card (the folder stays with just the saves in it).
    The folder is renamed to a trash name and then removed, so a pulled cable never leaves a half game."""
    folder = _check_deletable(cg, card_root)
    res = DeleteResult(cg.title)
    save_files = cg.saves()
    if backup_saves and save_files and lib is not None and cg.game_id and cg.game_id in lib:
        b = savesmod.backup_saves(lib, cg.game_id, card_root)
        res.saves_backed_up = len(b.files) if b else 0
        if res.saves_backed_up:
            res.notes.append(f"{plural(res.saves_backed_up, 'save file')} backed up to this PC")
    before = folder_size(folder)
    if keep_saves and save_files:
        kept = {p.name for p in save_files} | {sf.label.split("/", 1)[0] for sf in cg.save_files()}
        for p in list(folder.iterdir()):
            if p.name in kept:
                continue
            if p.is_dir() and not p.is_symlink():
                trash = p.with_name(p.name + TRASH_SUFFIX)
                os.rename(p, trash)
                _rmtree(trash)
            else:
                p.unlink()
        res.saves_kept = True
        res.notes.append(f"{plural(len(kept), 'save file')} kept on the memory stick")
        res.freed_bytes = before - folder_size(folder)
        if getattr(cg, "in_pspurp", False):
            sync.refresh_pspurp_index(lib, card_root)
        return res
    trash = folder.with_name(folder.name + TRASH_SUFFIX)
    try:
        os.rename(folder, trash)
    except OSError as e:
        raise PSPURPError(f"“{folder.name}” couldn't be deleted. Is the memory stick write-protected?") from e
    _rmtree(trash)
    res.freed_bytes = before
    if getattr(cg, "in_pspurp", False):
        sync.refresh_pspurp_index(lib, card_root)    # the launcher's game list and cover go with the folder
    return res


def move_to_pc(cg: CardGame, card_root: Path, lib: Library, progress: Optional[ProgressFn] = None,
               cancel: Optional[CancelToken] = None) -> DeleteResult:
    """Add a game to the library from the card, check the copy, then delete it from the card.

    Its saves become the first backup in the library (part of the import), so nothing is lost."""
    folder = _check_deletable(cg, card_root)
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
    if n_saves and not savesmod.list_backups(lib, rec.id):
        raise PSPURPError(f"The saves of “{cg.title}” weren't backed up, so nothing was deleted.")
    rep(0.95, f"Deleting “{cg.title}” from the memory stick…")
    res = delete_card_game(cg, card_root, lib, backup_saves=False)
    res.moved_to_pc = rec
    if n_saves:
        res.notes.insert(0, f"{plural(n_saves, 'save file')} {'is' if n_saves == 1 else 'are'} now a backup on this PC")
    rep(1.0, "Done.")
    return res
