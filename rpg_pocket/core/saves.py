"""Save backups: PSP -> library (timestamped per game), restore to the PSP, export as .zip."""
from __future__ import annotations

import shutil
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import sync
from .errors import RPGPocketError
from .library import Library


@dataclass
class SaveBackup:
    game_id: str
    id: str              # folder name, e.g. 20261128-153000
    path: Path
    files: list[str]
    created: datetime

    @property
    def label(self) -> str:
        extra = " (from the PC copy)" if self.id.endswith("-imported") else ""
        return self.created.strftime("%d %b %Y, %H:%M") + extra


def _card_game(lib: Library, game_id: str, card_root: Path) -> sync.CardGame:
    found = [cg for cg in sync.scan_card(card_root) if cg.game_id == game_id]
    # the live copy wins over a folder left behind (marked removed) that only holds old saves
    found.sort(key=lambda cg: cg.removed)
    if found:
        return found[0]
    raise RPGPocketError("This game isn't on the memory stick.")


def saves_on_card(lib: Library, game_id: str, card_root: Path) -> list[Path]:
    try:
        return _card_game(lib, game_id, card_root).saves()
    except RPGPocketError:
        return []


def backup_saves(lib: Library, game_id: str, card_root: Path) -> Optional[SaveBackup]:
    """Copy the game's Save*.lsd files from the card into the library. None if there are no saves."""
    lib.get(game_id)
    cg = _card_game(lib, game_id, card_root)
    files = cg.saves()
    if not files:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = lib.saves_dir(game_id) / stamp
    n = 2
    while dest.exists():
        dest = lib.saves_dir(game_id) / f"{stamp}-{n}"
        n += 1
    dest.mkdir(parents=True)
    for f in files:
        shutil.copyfile(f, dest / f.name)
    return _load_backup(game_id, dest)


def backup_all(lib: Library, card_root: Path) -> dict[str, Optional[SaveBackup]]:
    out = {}
    for gid in dict.fromkeys(cg.game_id for cg in sync.scan_card(card_root)):
        if gid in lib and saves_on_card(lib, gid, card_root):
            out[gid] = backup_saves(lib, gid, card_root)
    return out


def _load_backup(game_id: str, d: Path) -> SaveBackup:
    files = sorted(p.name for p in d.iterdir() if p.is_file())
    try:
        created = datetime.strptime(d.name[:15], "%Y%m%d-%H%M%S")
    except ValueError:
        created = datetime.fromtimestamp(d.stat().st_mtime)
    return SaveBackup(game_id, d.name, d, files, created)


def list_backups(lib: Library, game_id: str) -> list[SaveBackup]:
    """Newest first."""
    root = lib.saves_dir(game_id)
    if not root.is_dir():
        return []
    out = [_load_backup(game_id, d) for d in root.iterdir() if d.is_dir()]
    return sorted(out, key=lambda b: (b.created, b.id), reverse=True)


def get_backup(lib: Library, game_id: str, backup_id: str) -> SaveBackup:
    for b in list_backups(lib, game_id):
        if b.id == backup_id:
            return b
    raise RPGPocketError("That save backup no longer exists.")


def restore_conflicts(lib: Library, game_id: str, backup_id: str, card_root: Path) -> list[str]:
    """Save files on the card that a restore would overwrite (ask the user before restoring)."""
    b = get_backup(lib, game_id, backup_id)
    cg = _card_game(lib, game_id, card_root)
    existing = {p.name.lower() for p in cg.saves()}
    return [f for f in b.files if f.lower() in existing]


def restore_backup(lib: Library, game_id: str, backup_id: str, card_root: Path, overwrite: bool = False) -> list[str]:
    """Copy a backup's saves to the game's folder on the card. Returns the restored file names."""
    b = get_backup(lib, game_id, backup_id)
    cg = _card_game(lib, game_id, card_root)
    conflicts = restore_conflicts(lib, game_id, backup_id, card_root)
    if conflicts and not overwrite:
        raise RPGPocketError("The memory stick already has saves for this game. Confirm to replace them.")
    existing = {p.name.lower(): p for p in cg.saves()}
    for name in b.files:
        src = b.path / name
        dst = existing.get(name.lower(), cg.path / name)
        tmp = dst.with_name(dst.name + sync.PART_SUFFIX)
        shutil.copyfile(src, tmp)
        tmp.replace(dst)
    return list(b.files)


def export_backup_zip(lib: Library, game_id: str, backup_id: str, dest_zip: Path) -> Path:
    b = get_backup(lib, game_id, backup_id)
    dest_zip = Path(dest_zip)
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for name in b.files:
            z.write(b.path / name, name)
    return dest_zip


def delete_backup(lib: Library, game_id: str, backup_id: str) -> None:
    shutil.rmtree(get_backup(lib, game_id, backup_id).path)
