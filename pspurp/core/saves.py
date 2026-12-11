"""Save backups: PSP -> library (timestamped per game), restore to the PSP, export as .zip."""
from __future__ import annotations
from .dates import mon

import shutil
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import sync
from .errors import PSPURPError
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
        c = self.created
        return f"{c.day:02d} {mon(c)} {c.year}, {c:%H:%M}" + extra


def _card_game(lib: Library, game_id: str, card_root: Path) -> sync.CardGame:
    # our live copy wins, then a hand-copied folder of the same game, then a folder left behind
    # (marked removed) that only holds old saves
    cg = sync.locate_game(lib, game_id, card_root)
    if cg is not None:
        return cg
    raise PSPURPError("This game isn't on the memory stick.")


def saves_on_card(lib: Library, game_id: str, card_root: Path) -> list[Path]:
    try:
        return _card_game(lib, game_id, card_root).saves()
    except PSPURPError:
        return []


def backup_saves(lib: Library, game_id: str, card_root: Path) -> Optional[SaveBackup]:
    """Copy the game's Save*.lsd files from the card into the library. None if there are no saves."""
    lib.get(game_id)
    cg = _card_game(lib, game_id, card_root)
    files = cg.save_files()
    if not files:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = lib.saves_dir(game_id) / stamp
    n = 2
    while dest.exists():
        dest = lib.saves_dir(game_id) / f"{stamp}-{n}"
        n += 1
    dest.mkdir(parents=True)
    from . import card_names
    psp_names = card_names.is_stick(card_root)   # a mounted stick: "cafﾃｩ" there is the PSP's "café" (#94)
    for sf in files:
        label = card_names.psp_rel_of(sf.label) if psp_names else sf.label
        t = dest / label                 # the label may hold a sub-folder (save/…, cdata/…, SAVEFILES/…)
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sf.path, t)         # keeps the save's own date (used to tell which side is newer)
    return _load_backup(game_id, dest)


def backup_all(lib: Library, card_root: Path) -> dict[str, Optional[SaveBackup]]:
    out = {}
    for rec in lib.games():
        if saves_on_card(lib, rec.id, card_root):
            out[rec.id] = backup_saves(lib, rec.id, card_root)
    return out


def _load_backup(game_id: str, d: Path) -> SaveBackup:
    files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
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
    raise PSPURPError("That save backup no longer exists.")


def restore_conflicts(lib: Library, game_id: str, backup_id: str, card_root: Path) -> list[str]:
    """Save files on the card that a restore would overwrite (ask the user before restoring)."""
    b = get_backup(lib, game_id, backup_id)
    cg = _card_game(lib, game_id, card_root)
    existing = {sf.label.lower() for sf in cg.save_files()}
    return [f for f in b.files if f.lower() in existing]


def restore_backup(lib: Library, game_id: str, backup_id: str, card_root: Path, overwrite: bool = False) -> list[str]:
    """Copy a backup's saves to the game's folder on the card. Returns the restored file names."""
    b = get_backup(lib, game_id, backup_id)
    cg = _card_game(lib, game_id, card_root)
    conflicts = restore_conflicts(lib, game_id, backup_id, card_root)
    if conflicts and not overwrite:
        raise PSPURPError("The memory stick already has saves for this game. Confirm to replace them.")
    existing = {sf.label.lower(): sf.path for sf in cg.save_files()}
    for name in b.files:
        src = b.path / name
        dst = existing.get(name.lower(), cg.save_target(name))
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + sync.PART_SUFFIX)
        shutil.copy2(src, tmp)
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
