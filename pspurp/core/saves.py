"""Save backups: PSP -> library (timestamped per game), restore to the PSP, export as .zip.

The card is a mounted memory stick (its folder, USB drive mode / a card reader) or the PSP over pspurp-link (USB or
WiFi): :class:`LinkCard`, from ``PendingChanges.card_session()``. Over the link the same code reads and writes the
shadow card (core/shadow.py): the game's folders are read again from the PSP first, and a restore's changes are
replayed onto the PSP through its CardFS, as Sync does."""
from __future__ import annotations
from .dates import mon

import errno
import os
import shutil
import sys
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Optional, Union

from . import card_times, save_origin, save_pushes, sync, there, unread
from .errors import PSPURPError
from .library import Library, replace_retry
from .systems.base import SaveFile
from .workdirs import PREFIX, work_dir

if TYPE_CHECKING:
    from .cardfs import CardFS
    from .shadow import ShadowCard


@dataclass
class LinkCard:
    """The PSP over pspurp-link (USB or WiFi; any CardFS) through its shadow card. ``protected``: the running
    game's folders (link_state.Running.protected): a restore doesn't write there."""
    fs: "CardFS"
    shadow: "ShadowCard"
    protected: tuple = ()


Card = Union[Path, LinkCard]


class SavesConflict(PSPURPError):
    """A restore would replace saves on the card: ``files`` (the backup's names); ask, then pass overwrite=True
    (or the list the user agreed to: a save outside it raises this again)."""

    def __init__(self, files: list[str]) -> None:
        super().__init__("The memory stick already has saves for this game. Confirm to replace them.")
        self.files = files


def _check_conflicts(conflicts: list[str], overwrite: Union[bool, Iterable[str]]) -> None:
    """``overwrite``: True = replace any, False = none, a list = only these names (case-insensitive)."""
    if not conflicts or overwrite is True:
        return
    agreed = set() if overwrite is False else {n.lower() for n in overwrite}
    if any(c.lower() not in agreed for c in conflicts):
        raise SavesConflict(conflicts)


class BackupAll(dict):
    """backup_all's result: game id -> SaveBackup (None: no saves); ``failed``: game id -> why its saves couldn't
    be backed up (the other games still were)."""

    def __init__(self) -> None:
        super().__init__()
        self.failed: dict[str, str] = {}


@dataclass
class SaveBackup:
    game_id: str
    id: str              # folder name, e.g. 20261128-153000
    path: Path
    files: list[str]
    created: datetime

    @property
    def label(self) -> str:
        extra = " (came with the game)" if self.id.endswith("-imported") else \
            " (was on the PSP before a restore)" if self.replaced else " (restored to the PSP)" if self.restored else \
            " (not complete: the copy to the PSP broke off)" if self.partial else ""
        c = self.created
        return f"{c.day:02d} {mon(c)} {c.year}, {c:%H:%M}" + extra

    @property
    def replaced(self) -> bool:
        """What a restore replaced on the PSP: kept so nothing is lost, never the PC's side of a sync (that would
        undo the restore)."""
        return REPLACED in self.id

    @property
    def restored(self) -> bool:
        """What was on the PSP after a restore: its newest saves from then on, whatever their dates say."""
        return RESTORED in self.id

    @property
    def partial(self) -> bool:
        """The mix a broken-off copy to the PSP left (save_pushes): kept, never anyone's newest."""
        return PARTIAL in self.id


REPLACED = "-replaced"
RESTORED = "-restored"
PARTIAL = "-partial"


def _card_game(lib: Library, game_id: str, card_root: Path) -> sync.CardGame:
    # our live copy wins, then a hand-copied folder of the same game, then a folder left behind
    # (marked removed) that only holds old saves
    cg = sync.locate_game(lib, game_id, card_root)
    _check_readable(lib, game_id, cg, Path(card_root))
    if cg is not None:
        return cg
    raise PSPURPError("This game isn't on the memory stick.")


def _check_readable(lib: Library, game_id: str, cg: Optional[sync.CardGame], card_root: Path) -> None:
    """On a mounted stick: a game folder, save folder or pspurp.json that can't be read raises (CardFSError), instead
    of passing for "not on the card" or "no saves". (A shadow card answers for its own: core/unread.py.)"""
    from .cardfs import CardFSNotFound, MountedCardFS
    from .shadow import is_mirror
    if is_mirror(card_root):
        return
    fs = MountedCardFS(card_root)
    dirs = card_folders(lib, game_id, card_root)
    if cg is not None:
        dirs += [cg.path] + [p.parent for p in cg.saves()]
    seen: set = set()
    for d in dirs:
        try:
            rel = Path(d).relative_to(card_root).as_posix()
        except ValueError:
            continue
        if rel in seen:
            continue
        seen.add(rel)
        fs.manifest(rel)
        try:
            fs.read_bytes(f"{rel}/{sync.MANIFEST}")
        except CardFSNotFound:
            pass


def _link_games(lib: Library, game_ids: list[str], card: LinkCard, labels=(),
                failed: Optional[dict[str, str]] = None) -> dict[str, sync.CardGame]:
    """Over the link (the shadow's lock held): the games' folders and save folders (``labels``: also where these
    backup files would go) read again from the PSP, so a game saved since the shadow last looked is seen; then the
    games located on the shadow with their saves fetched (a save the shadow only knew as a placeholder).
    ``failed`` (a dict): a game whose saves couldn't be fetched goes there (id -> why) and the others go on;
    without it that raises."""
    from .cardfs import card_rel
    sh, fs, root = card.shadow, card.fs, card.shadow.card_root
    scope: list[str] = []
    for gid in game_ids:
        cg = sync.locate_game(lib, gid, root)
        if cg is None:
            continue
        dirs = [cg.path] + [sf.path.parent for sf in cg.save_files()]
        for label in labels:
            try:
                dirs.append(cg.save_target(label).parent)
            except (OSError, ValueError):
                pass
        for d in dirs:
            try:
                rel = card_rel(sh.rel_of(Path(d)))
            except ValueError:
                continue                  # outside the card
            if rel and rel not in scope:
                scope.append(rel)
    scope = [r for r in scope if not any(r.startswith(o + "/") for o in scope)]   # a folder once, with what's in it
    try:
        if scope:
            sh.verify(fs, scope, full=False)
            # a folder's listing may leave a save out (a read error on the PSP): those we know of, by name
            sh.ask_by_name(fs, [sh.rel_of(p) for gid in game_ids if gid in lib for p in save_paths(lib, gid, root)])
        out: dict[str, sync.CardGame] = {}
        for gid in game_ids:
            cg = sync.locate_game(lib, gid, root)
            if cg is None:       # not on the card, or its pspurp.json couldn't be read: that one is no "no saves"
                why = unread.why(sh, card_folders(lib, gid, root))
                if why and failed is None:
                    raise PSPURPError(why)
                if why:
                    failed[gid] = why
                continue
            rels = [sh.rel_of(sf.path) for sf in cg.save_files()]
            res = sh.realize(fs, rels) if rels else None
            if res is not None and res.failed:
                r, m = next(iter(res.failed.items()))
                why = f"Couldn't read {len(res.failed)} save file(s) from the PSP ({r}: {m})."
                if failed is None:
                    raise PSPURPError(f"{why} Check the connection and try again.")
                failed[gid] = why
                continue
            why = unread.why(sh, [cg.path], cg.saves())    # (the shadow's older copy of a save is no backup of it)
            if why:
                if failed is None:
                    raise PSPURPError(why)
                failed[gid] = why
                continue
            out[gid] = cg
        return out
    except OSError as e:
        raise PSPURPError(f"Couldn't read the PSP's memory stick over the link ({e}). Check the connection and "
                          "try again.") from e


def card_folders(lib: Library, game_id: str, root: Path) -> list[Path]:
    """Where PSPURP puts this game on the card."""
    from . import card, pspurp
    return [pspurp.games_dir(root) / pspurp.card_id(game_id), card.game_root(root) / lib.get(game_id).folder]


def save_paths(lib: Library, game_id: str, root: Path, usual: bool = False) -> list[Path]:
    """Where on the card every save file this PC has a backup of would be (all of the backups' names; ``usual``: and
    the names its system always uses)."""
    rec = lib.get(game_id)
    names = {f.lower(): f for f in (rec.sys.usual_saves if usual else ())}
    names |= {f.lower(): f for b in list_backups(lib, game_id) for f in b.files}
    if not names:
        return []
    cg = sync.locate_game(lib, game_id, root)
    games = [cg] if cg is not None else [
        sync.CardGame(game_id, rec.title, d, {}, system=rec.system, rom=rec.rom, card_root=root)
        for d in card_folders(lib, game_id, root)]
    out: dict[str, Path] = {}
    for g in games:
        have = {sf.label.lower(): Path(sf.path) for sf in g.save_files()}
        for low, name in names.items():
            try:
                t = have.get(low) or Path(g.save_target(name))
                out[t.relative_to(root).as_posix().lower()] = t
            except (OSError, ValueError):         # (a name that leads outside the card)
                continue
    return list(out.values())


def _link_game(lib: Library, game_id: str, card: LinkCard, labels=()) -> sync.CardGame:
    cg = _link_games(lib, [game_id], card, labels).get(game_id)
    if cg is None:
        raise PSPURPError("This game isn't on the memory stick.")
    return cg


def saves_on_card(lib: Library, game_id: str, card_root: Card) -> list[Path]:
    """The game's save files on the card. Over the link: as the shadow card last saw them (no PSP request; its
    files there), so it suits a status line that says so ("as of the last read")."""
    if isinstance(card_root, LinkCard):
        card_root = card_root.shadow.card_root
    cg = sync.locate_game(lib, game_id, card_root)
    return cg.saves() if cg is not None else []


def backup_saves(lib: Library, game_id: str, card_root: Card) -> Optional[SaveBackup]:
    """Copy the game's Save*.lsd files from the card into the library. None if there are no saves."""
    lib.get(game_id)
    if isinstance(card_root, LinkCard):
        with card_root.shadow.lock:
            return _copy_out(lib, game_id, _link_game(lib, game_id, card_root), card_root.shadow.card_root)
    return _copy_out(lib, game_id, _card_game(lib, game_id, card_root), card_root)


def _keep_replaced(lib: Library, game_id: str, b: SaveBackup, cg: sync.CardGame, card_root: Path) -> None:
    """Before a restore writes over saves on the card: they are backed up, unless every one of them is in a backup
    already. A save that can't be read raises (OSError): nothing is written over it then."""
    existing = _there(cg, b.files)
    backups = list_backups(lib, game_id)
    for name in b.files:
        sf = existing.get(name.lower())
        if sf is None:
            continue
        data = Path(sf.path).read_bytes()
        same = (o.path / f for o in backups for f in o.files if f.lower() == name.lower())
        if not any(p.stat().st_size == len(data) and p.read_bytes() == data for p in same):
            _copy_out(lib, game_id, cg, card_root, REPLACED, b.files)
            return


def _there(cg: sync.CardGame, names: Iterable[str]) -> dict:
    """{label, lower case: SaveFile} of the game's saves on the card, plus files that lie where saves of these ``names``
    go though the game's own rules don't name them (a cart's cdata it doesn't mention): a restore would replace them."""
    from . import card_names
    stick = card_names.is_stick(cg.path)         # a mounted stick: "cafﾃｩ" there is the PSP's "café" (#94)
    out = {card_names.save_key(sf.label, stick): sf for sf in cg.save_files()}
    for name in names:
        if name.lower() not in out:
            p = _target(cg, name)
            if there.is_file(p):
                out[name.lower()] = SaveFile(name, p)
    return out


def _target(cg: sync.CardGame, name: str) -> Path:
    """Where a backup's save ``name`` goes: on a mounted stick under the name the PSP finds it by."""
    from . import card_names
    t = Path(cg.save_target(name))
    if not card_names.is_stick(cg.path):
        return t
    for base in (Path(cg.path), cg.card_root):
        if base is not None and t.is_relative_to(base):
            return card_names.on_stick(Path(base), t.relative_to(base).as_posix())
    return t


def _copy_out(lib: Library, game_id: str, cg: sync.CardGame, card_root: Path, tag: str = "",
              names: Iterable[str] = ()) -> Optional[SaveBackup]:
    files = list(_there(cg, names).values())
    if not files:
        return None
    why = unread.why_held(card_root, [cg.path], [sf.path for sf in files])
    if why:                              # (a shadow's older copy or placeholder is no backup)
        raise PSPURPError(why)
    if not tag and save_pushes.partial(lib, game_id, card_root, cg):
        tag = PARTIAL
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + tag
    d = lib.saves_dir(game_id)
    from . import card_names
    times = card_times.of_card(lib, card_root)
    psp_names = card_names.is_stick(card_root)   # a mounted stick: "cafﾃｩ" there is the PSP's "café" (#94)
    # Half a backup is none, but would count as the newest one: it is made in a work folder beside ``saves`` (the same
    # disk) and gets its place when it is whole. One the app died in is locked by nobody: removed at a later start.
    with work_dir(d.parent / f"{PREFIX}saves-{uuid.uuid4().hex[:8]}") as work:
        new = work / "saves"
        for sf in files:
            label = card_names.psp_rel_of(sf.label) if psp_names else sf.label
            t = new / label                  # the label may hold a sub-folder (save/…, cdata/…, SAVEFILES/…)
            t.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sf.path, t)         # keeps the save's own date (used to tell which side is newer)
            _set_date(t, times.utc)
            _to_disk(t)
        d.mkdir(parents=True, exist_ok=True)     # (the name says which PSP's saves these are)
        dest = d / save_origin.free_name(stamp, save_origin.tag_for(card_root), lambda n: (d / n).exists())
        replace_retry(new, dest)
    return _load_backup(game_id, dest)


def _to_disk(p: Path) -> None:
    """The file's bytes are on the disk before its folder gets its name (a power cut)."""
    try:
        with open(p, "rb" if os.name == "posix" else "r+b") as f:
            os.fsync(f.fileno())
    except OSError as e:                     # (else: a read-only file on Windows, a file system that can't)
        if e.errno in (errno.EIO, errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            raise


def backup_all(lib: Library, card_root: Card) -> BackupAll:
    """Every game's saves, game by game: one that can't be read or copied is in ``failed``, the rest are backed up.
    Over the link a lost connection (the one read of every game's folders) still raises."""
    out = BackupAll()
    if isinstance(card_root, LinkCard):
        root = card_root.shadow.card_root
        with card_root.shadow.lock:       # one read of every game's folders, then the copies
            games = _link_games(lib, [rec.id for rec in lib.games()], card_root, failed=out.failed)
            for gid, cg in games.items():
                try:
                    if cg.save_files():
                        out[gid] = _copy_out(lib, gid, cg, root)
                except OSError as e:
                    out.failed[gid] = f"Couldn't copy its saves into the library ({e})."
        return out
    for rec in lib.games():
        try:
            _check_readable(lib, rec.id, None, Path(card_root))
            if saves_on_card(lib, rec.id, card_root):
                out[rec.id] = backup_saves(lib, rec.id, card_root)
        except OSError as e:
            out.failed[rec.id] = f"Couldn't copy its saves ({e})."
        except PSPURPError as e:
            out.failed[rec.id] = str(e)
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


def _conflicts(b: SaveBackup, cg: sync.CardGame) -> list[str]:
    try:
        existing = _there(cg, b.files)
    except OSError as e:
        raise PSPURPError(f"The saves on the memory stick couldn't be read ({e.strerror or e}).") from e
    return [f for f in b.files if f.lower() in existing]


def restore_conflicts(lib: Library, game_id: str, backup_id: str, card_root: Card) -> list[str]:
    """Save files on the card that a restore would overwrite (ask the user before restoring)."""
    b = get_backup(lib, game_id, backup_id)
    if isinstance(card_root, LinkCard):
        with card_root.shadow.lock:
            return _conflicts(b, _link_game(lib, game_id, card_root, b.files))
    return _conflicts(b, _card_game(lib, game_id, card_root))


def restore_backup(lib: Library, game_id: str, backup_id: str, card_root: Card,
                   overwrite: Union[bool, Iterable[str]] = False, note: bool = True) -> list[str]:
    """Copy a backup's saves to the game's folder on the card. Returns the restored file names.
    ``note=False``: the caller calls :func:`note_restored` once the PSP has them (a sync).
    :class:`SavesConflict` (nothing written) when the card has saves of the same names and ``overwrite`` is False,
    or one outside ``overwrite`` when that is the list the user agreed to replace (restore_conflicts' answer)."""
    b = get_backup(lib, game_id, backup_id)
    if isinstance(card_root, LinkCard):
        return _restore_link(lib, game_id, b, card_root, overwrite)
    cg = _card_game(lib, game_id, card_root)
    _check_conflicts(_conflicts(b, cg), overwrite)
    try:
        _keep_replaced(lib, game_id, b, cg, card_root)
    except OSError as e:
        raise PSPURPError(f"The saves on the memory stick couldn't be read ({e.strerror or e}), so they weren't "
                          "replaced.") from e
    if note:
        _begin(lib, game_id, b, cg, Path(card_root))
    _write_saves(b, cg, card_times.of_card(lib, card_root))
    if note:
        save_pushes.forget(lib, save_origin.card_of(card_root), [game_id])
        note_restored(lib, game_id, cg, Path(card_root))
    return list(b.files)


def _begin(lib: Library, game_id: str, b: SaveBackup, cg: sync.CardGame, card_root: Path, before=None) -> None:
    """A restore starts: one that breaks off is finished by the next sync. ``before``: the PSP's saves, when ``cg`` (a
    shadow card's) has the restored ones by now."""
    from . import twoway
    now = twoway.card_side(cg)
    now = now.fingerprint if now is not None else frozenset()
    if before is None:
        new = twoway._backup_side(b)
        names = {n for n, _s, _h in new.fingerprint}
        before, now = now, frozenset(x for x in now if x[0] not in names) | new.fingerprint
    save_pushes.begin(lib, save_origin.card_of(card_root), {game_id: (b.id, before, now, True)})


def note_restored(lib: Library, game_id: str, cg: sync.CardGame, card_root: Path) -> None:
    """After a restore: when the next sync would still do or offer something about these saves (it goes by the dates, and
    the PC has newer ones), what is on the PSP now becomes this PSP's newest backup. A restore whose note can't be
    written is a restore all the same: the sync asks then."""
    from . import twoway
    from .shadow import placeholder_info
    try:
        if any(placeholder_info(p) is not None for p in cg.saves()):
            return
        now = twoway.card_side(cg, card_times.of_card(lib, card_root))
        if now is not None and twoway.choose_saves(lib, game_id, now, save_origin.Card.of(card_root)).action is not None:
            _copy_out(lib, game_id, cg, card_root, RESTORED)
    except (OSError, PSPURPError) as e:
        print(f"saves: noting a restore: {e}", file=sys.stderr)


def _set_date(p: Path, turned: Callable[[float], float]) -> None:
    """A copied file's date, between UTC and the memory stick's (card_times). Not kept is no failed copy."""
    try:
        st = p.stat()
        t = turned(st.st_mtime)
        if t != st.st_mtime:
            os.utime(p, (st.st_atime, t))
    except (OSError, OverflowError, ValueError):
        pass


def _write_saves(b: SaveBackup, cg: sync.CardGame, times: card_times.CardTimes = card_times.AS_IS) -> None:
    existing = {k: sf.path for k, sf in _there(cg, ()).items()}
    for name in b.files:
        src = b.path / name
        dst = Path(existing.get(name.lower()) or _target(cg, name))
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + sync.PART_SUFFIX)
        shutil.copy2(src, tmp)
        _set_date(tmp, times.shown)
        tmp.replace(dst)


def _restore_link(lib: Library, game_id: str, b: SaveBackup, card: LinkCard,
                  overwrite: Union[bool, Iterable[str]]) -> list[str]:
    """The USB-drive restore run on the shadow card, its changes then replayed onto the PSP (sync_core.run's way:
    walk, diff, replay, commit, read back what didn't go through)."""
    from .cardfs import card_rel
    sh = card.shadow
    with sh.lock:
        cg = _link_game(lib, game_id, card, b.files)
        _check_conflicts(_conflicts(b, cg), overwrite)
        prot = [card_rel(p).lower() for p in card.protected if p]
        if prot:
            existing = {sf.label.lower(): sf.path for sf in cg.save_files()}
            for name in b.files:
                rel = sh.rel_of(Path(existing.get(name.lower(), cg.save_target(name)))).lower()
                if any(rel == p or rel.startswith(p + "/") for p in prot):
                    raise PSPURPError("This game is running on the PSP: quit it, then restore its saves.")
        _keep_replaced(lib, game_id, b, cg, sh.card_root)
        from . import twoway
        had = twoway.card_side(cg)
        with sh.changing():           # (left by an error, no room on this PC: the shadow is read again)
            before = sh.walk()
            with sh.capture() as rec:
                _write_saves(b, cg)
            ops = sh.diff(before, sh.walk(), rec)
            _begin(lib, game_id, b, cg, sh.card_root, had.fingerprint if had is not None else frozenset())
            try:
                res = sh.replay(card.fs, ops, card.protected)
            except OSError as e:      # (the replay reports per file; a lost link may still raise)
                from .shadow import ReplayResult
                res = ReplayResult(error=str(e))
            reread = sh.commit(ops, res)
            if reread:
                try:
                    sh.verify(card.fs, reread, full=False)
                except (OSError, PSPURPError):
                    sh.mark_needs_verify()
        bad = dict(res.failed)
        bad.update({r: "the game is running" for r in res.skipped})
        if res.error or bad or res.cancelled:
            why = res.error or "; ".join(f"{r}: {m}" for r, m in list(bad.items())[:3]) or "stopped"
            raise PSPURPError(f"Not every save reached the PSP ({why}). Check the connection, then sync or restore again to "
                               "finish.")
        save_pushes.forget(lib, save_origin.card_of(sh.card_root), [game_id])
        note_restored(lib, game_id, cg, sh.card_root)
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
