"""Backups: one ``.pspurp-backup`` file (a zip with ``manifest.json``) of the owner's settings and progress, or of
everything.

* **Settings & progress** (``SETTINGS``, small): every save (the library's save history, PC and PSP copies), the
  settings, game lists and likes (+ the liked shared lists' copy), translations (the game's Language folder and the
  finished-work cache), notes, covers and crops, controls presets + per-game controls, run logs, and every game's
  library record (title, itch link, source upload / checksum, files_state, play history).
* **Complete** (``COMPLETE``): all of that plus the game files, their PSP copies and the originals kept for
  converting again.

:mod:`backup_items` lists what goes in; anything it doesn't know stays out and is named in the manifest (``left_out``).
Never in a backup: sign-in tokens and API keys (Community, itch.io, translation services), runtimes and players,
the branded EBOOT caches, caches that are fetched again (itch thumbnails, downloads), the mirror of the memory stick
(but the saves in it that this PC has nowhere else), leftovers of conversions.

Writing goes to a temporary name, is read back and checked, then renamed. Restoring checks the whole file first,
makes a safety backup, builds the new library next to the old one and swaps it in (all or nothing; killed
half-way, it is undone at the next start: swap_journal). Games whose
files are not in the backup keep the files this PC has, else come back as "Not on PC" (``files_state`` none). Files
and saves the backup doesn't hold stay on this PC, and saves made since stay the newest; records, settings and pictures
go back to the backup's. The mirror of the memory stick too, and it is checked against the card
before the next sync.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from . import backup_items as items_mod, originals_store, renpy_old_paks
from . import paths, there
from .backup_items import COMPLETE, SETTINGS, collect, is_secret
from .errors import Cancelled, PSPURPError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .restore_saves import merge_files, merge_saves
from .shadow import MAGIC
from .swap_journal import SwapJournal
from .version import APP_VERSION

EXT = ".pspurp-backup"
TYPE_LABEL = {SETTINGS: "Settings & progress", COMPLETE: "Complete"}
FORMAT = 1
MANIFEST = "manifest.json"

AUTO_MAX = 1 << 30          # an automatic backup bigger than this (unpacked) isn't made: something is wrong
AUTO_ROOM = 512 << 20       # ... and it leaves at least this much free on the disk
AUTO_REASONS = ("auto", "before-update")     # what prune() counts; the one before a restore stays until it's deleted
ROOM = 64 << 20             # the same for a backup made by hand or before a restore
STALE_PART_S = 6 * 3600     # an unfinished backup (killed while writing) older than this is removed

# settings kept from this PC when restoring (they describe this PC, not the owner's progress)
LOCAL_SETTINGS = ("library_dir", "last_card", "originals_dir", "originals_id", "originals_on")
LOCAL_EXTRA = ("backups",)


# ---- where things are ---------------------------------------------------------------------------------------
@dataclass
class Places:
    app_dir: Path
    library: Path
    cache_dir: Path

    @classmethod
    def current(cls, library_root: Optional[Path] = None) -> "Places":
        if library_root is None:
            from .settings import Settings
            library_root = Settings.load().library_path
        return cls(paths.app_data_dir(), Path(library_root), paths.app_cache_dir())


def default_folder() -> Path:
    if os.environ.get(paths.HOME_ENV):            # tests / portable use: next to the app's data, never ~/Documents
        return paths.app_data_dir() / "Backups"
    return Path.home() / "Documents" / "PSPURP Backups"


# ---- settings (Settings.extra["backups"]) ----------------------------------------------------------------------
AUTO_CHOICES = ("off", "daily", "weekly")
DEFAULTS = {"auto": "weekly", "keep": 5, "folder": "", "last_auto": "", "problem": ""}   # weekly settings-only: on by default


def config(settings) -> dict:
    c = dict(DEFAULTS)
    c.update((settings.extra or {}).get("backups") or {})
    return c


def set_config(settings, **kw) -> dict:
    c = config(settings)
    c.update(kw)
    settings.extra = dict(settings.extra or {})
    settings.extra["backups"] = c
    return c


def folder_of(settings) -> Path:
    f = config(settings).get("folder")
    return Path(f) if f else default_folder()


# ---- writing ------------------------------------------------------------------------------------------------
@dataclass
class BackupInfo:
    path: Path
    kind: str
    created: str
    reason: str = "manual"
    app_version: str = ""
    size: int = 0
    counts: dict = field(default_factory=dict)
    files: list = field(default_factory=list)
    left_out: list = field(default_factory=list)    # library items the backup doesn't know: {path, size}
    damaged: list = field(default_factory=list)     # files of the card mirror that say nothing usable: {path, why}

    @property
    def warning(self) -> str:
        """For the owner: the backup was made, but part of it by guess. "" when all is well."""
        if not self.damaged:
            return ""
        names = [str(d.get("path", "")).split("/card/")[-1] for d in self.damaged]
        shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
        return (f"Damaged in this PC's copy of the memory stick: {shown}. What PSPURP couldn't identify because of "
                "that is in the backup too; what was too big or is only on the stick is named in its list.")

    @property
    def originals_elsewhere(self) -> int:
        """Games in the backup whose original download isn't: it was kept in another folder, only its place is noted."""
        at = [f["path"].split("/") for f in self.files if f["path"].startswith("library/games/")]
        return len({p[2] for p in at if p[3:] == [items_mod.RECORD]}
                   - {p[2] for p in at if len(p) > 4 and p[3] == originals_store.SOURCE})

    @property
    def label(self) -> str:
        return TYPE_LABEL.get(self.kind, self.kind)

    @property
    def when(self) -> datetime:
        try:
            return datetime.fromisoformat(self.created)
        except ValueError:
            return datetime.fromtimestamp(0, timezone.utc)


def _counts(names: list[str], lib_json: Optional[bytes], lists_json: Optional[bytes]) -> dict:
    games, with_files = 0, set()
    try:
        games = len(json.loads(lib_json or b"{}").get("games", []))
    except (ValueError, AttributeError, TypeError):
        pass
    try:
        lists = len(json.loads(lists_json or b"{}").get("lists", []))
    except (ValueError, AttributeError, TypeError):
        lists = 0
    saves = translations = 0
    for n in names:
        parts = n.split("/")
        if len(parts) >= 5 and parts[0] == "library" and parts[1] == "games":
            if parts[3] == "saves":
                saves += 1
            elif parts[3] in ("translations", "language-backup"):
                translations += 1
            elif parts[3] == "game":
                with_files.add(parts[2])
    return {"games": games, "games_with_files": len(with_files), "saves": saves, "translations": translations,
            "lists": lists}


def _name(kind: str, reason: str, when: datetime) -> str:
    tag = {"manual": "", "auto": " (auto)", "before-update": " (before update)",
           "before-restore": " (before restore)"}.get(reason, f" ({reason})")
    return f"PSPURP {TYPE_LABEL[kind].replace(' & ', ' and ')} {when.strftime('%Y-%m-%d %H%M%S')}{tag}{EXT}"


def _free(folder: Path) -> int:
    return shutil.disk_usage(folder).free


def _stored(name: str) -> bool:
    """Game files are mostly packed already: stored as they are, much faster."""
    parts = name.split("/")
    return parts[:2] == ["library", "games"] and len(parts) > 4 and parts[3] in items_mod.GAME_DIRS


def _add_file(z: zipfile.ZipFile, name: str, p: Path) -> dict:
    """Pack one file, read once: its checksum is that of the bytes in the backup even if it changes meanwhile."""
    h, size = hashlib.sha256(), 0
    with open(p, "rb") as src:
        st = os.fstat(src.fileno())
        zi = zipfile.ZipInfo.from_file(p, name, strict_timestamps=False)   # a PSP clock may say 1970
        zi.compress_type = zipfile.ZIP_STORED if _stored(name) else zipfile.ZIP_DEFLATED
        with z.open(zi, "w", force_zip64=st.st_size > 1 << 30) as dst:
            for b in iter(lambda: src.read(1 << 20), b""):
                h.update(b)
                size += len(b)
                dst.write(b)
    return {"path": name, "size": size, "sha256": h.hexdigest(), "mtime": st.st_mtime}


def _clear_parts(folder: Path) -> None:
    """Unfinished backups of a PSPURP that was killed while writing."""
    for p in folder.glob(f"PSPURP *{EXT}.part"):
        try:
            if time.time() - p.stat().st_mtime > STALE_PART_S:
                p.unlink()
        except OSError:
            pass


def _biggest(sizes: list[tuple[str, int]]) -> str:
    """The folder that takes the most room, for a message."""
    by: dict[str, int] = {}
    for name, size in sizes:
        parts = name.split("/")
        k = "/".join(parts[1:4] if parts[:2] == ["library", "games"] else parts[:2])
        by[k] = by.get(k, 0) + size
    k = max(by, key=by.get, default="")
    return f"{k}: {by[k] / 1048576:.0f} MB" if k else ""


def create_backup(kind: str, folder: Path, places: Optional[Places] = None, reason: str = "manual",
                  progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
                  max_bytes: int = 0) -> BackupInfo:
    """Write a backup into ``folder``. Raises PSPURPError (full disk, unwritable folder, more than ``max_bytes`` to
    back up) and leaves nothing behind."""
    if kind not in TYPE_LABEL:
        raise ValueError(kind)
    places = places or Places.current()
    if kind == COMPLETE and places.library.is_dir():     # (no original comes or goes while it is packed)
        with originals_store.library_lock(places.library, cancel, 5):
            return _create(kind, folder, places, reason, progress, cancel, max_bytes)
    return _create(kind, folder, places, reason, progress, cancel, max_bytes)


def _records_in(path: Path, files: list) -> dict[str, dict]:
    """{game id: the record of its original kept elsewhere} in a backup file."""
    out = {}
    with zipfile.ZipFile(path) as z:
        for f in files:
            parts = f["path"].split("/")
            if parts[:2] == ["library", "games"] and parts[3:] == [items_mod.RECORD]:
                if rec := originals_store.parse_record(z.read(f["path"])):
                    out[parts[2]] = rec
    return out


def _create(kind: str, folder: Path, places: Places, reason: str, progress: Optional[ProgressFn],
            cancel: Optional[CancelToken], max_bytes: int) -> BackupInfo:
    rep = Reporter(progress)
    rep(-1, "Collecting what to back up…")
    left_out: list[dict] = []
    damaged: list[dict] = []
    if kind == SETTINGS:           # no game files in it: what their saves need of them
        for entry in sorted((places.library / "games").glob("*")):
            check(cancel)
            # (before an update: the user waits, on the UI thread; the next backup adds what takes long)
            renpy_old_paks.keep(entry, cancel, prints=reason != "before-update")
    try:
        items = collect(kind, places, left_out, damaged)
    except OSError as e:                 # (a folder left out without a word would be missed when it is needed)
        raise PSPURPError(f"The backup couldn't be made: {e.filename or 'a file'} can't be read "
                          f"({e.strerror or e}).") from e
    sizes = []
    for name, p in items:
        try:
            sizes.append((name, p.stat().st_size))
        except OSError:
            pass
    total = sum(s for _n, s in sizes) or 1
    if max_bytes and total > max_bytes:
        raise PSPURPError(f"The backup would hold {total / 1048576:.0f} MB, too much for an automatic one "
                          f"(most of it {_biggest(sizes)}). Make one by hand if that's right.")
    folder = Path(folder)
    auto = reason in AUTO_REASONS
    room = AUTO_ROOM if auto else ROOM
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _clear_parts(folder)
        free = _free(folder)
    except OSError as e:
        raise PSPURPError(f"The backup folder can't be used:\n{folder}\n\n{e.strerror or e}") from e
    # compressed size unknown: by hand, half of what gets compressed must fit (checked again while writing)
    need = total if auto else sum(s if _stored(n) else s // 2 for n, s in sizes)
    if free < need + room:
        raise PSPURPError(f"There isn't enough free space for this backup in {folder} (it needs up to "
                          f"{total / 1048576:.0f} MB, and {room / 1048576:.0f} MB stay free).")
    now = datetime.now().astimezone().replace(microsecond=0)
    final = base = folder / _name(kind, reason, now)
    n = 2
    while final.exists():
        final = folder / (base.name[:-len(EXT)] + f" {n}{EXT}")
        n += 1
    part = final.with_name(final.name + ".part")
    listed: list[dict] = []
    done = checked = 0
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
            for name, p in items:
                check(cancel)
                try:
                    listed.append(_add_file(z, name, p))
                except FileNotFoundError:
                    continue                        # removed meanwhile (a save rotated): not in the backup
                done += listed[-1]["size"]
                rep(done / total, f"Backing up… {done / 1048576:.1f} of {total / 1048576:.1f} MB")
                if done - checked >= 32 << 20:
                    checked = done
                    if _free(folder) < room:
                        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            lib_json = next((p.read_bytes() for nm, p in items if nm == "library/library.json"), None)
            lists_json = next((p.read_bytes() for nm, p in items if nm == "app/lists.json"), None)
            manifest = {"format": FORMAT, "app": "PSPURP", "app_version": APP_VERSION, "created": now.isoformat(),
                        "type": kind, "reason": reason,
                        "counts": _counts([d["path"] for d in listed], lib_json, lists_json), "files": listed,
                        "left_out": left_out, "damaged": damaged}
            z.writestr(MANIFEST, json.dumps(manifest, indent=1, ensure_ascii=False))
        rep(-1, "Checking the backup…")
        info = read_backup(part, verify=True, cancel=cancel)
        if recs := _records_in(part, info.files):
            originals_store.pin(places.library, recs.values())       # (before the backup counts)
        os.replace(part, final)
    except BaseException as e:
        part.unlink(missing_ok=True)
        if isinstance(e, OSError):
            if e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
                raise PSPURPError(f"The disk filled up while writing the backup to {folder}. Nothing was saved; "
                                  "free some space or pick another folder.") from e
            raise PSPURPError(f"The backup couldn't be written: {e.strerror or e}") from e
        raise
    info.path = final
    info.size = final.stat().st_size
    rep(1.0, "Backup saved.")
    return info


# ---- reading ------------------------------------------------------------------------------------------------
def read_backup(path: Path, verify: bool = False, cancel: Optional[CancelToken] = None) -> BackupInfo:
    """The manifest of a backup file. ``verify``: also check every file against its size and checksum."""
    path = Path(path)
    try:
        with zipfile.ZipFile(path) as z:
            m = json.loads(z.read(MANIFEST))
            if m.get("app") != "PSPURP" or not isinstance(m.get("files"), list):
                raise PSPURPError("This isn't a PSPURP backup.")
            if int(m.get("format", 0)) > FORMAT:
                raise PSPURPError("This backup was made by a newer PSPURP. Update the app to restore it.")
            if verify:
                names = set(z.namelist())
                for f in m["files"]:
                    check(cancel)
                    if f["path"] not in names:
                        raise PSPURPError(f"The backup is damaged: {f['path']} is missing.")
                    h = hashlib.sha256()
                    size = 0
                    with z.open(f["path"]) as fh:
                        for b in iter(lambda: fh.read(1 << 20), b""):
                            h.update(b)
                            size += len(b)
                    if size != f["size"] or h.hexdigest() != f["sha256"]:
                        raise PSPURPError(f"The backup is damaged: {f['path']} doesn't match its checksum.")
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError) as e:
        raise PSPURPError("This backup file is damaged or isn't a PSPURP backup.") from e
    except OSError as e:
        raise PSPURPError(f"The backup file can't be read: {e.strerror or e}") from e
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return BackupInfo(path, m.get("type", ""), m.get("created", ""), m.get("reason", "manual"),
                      m.get("app_version", ""), size, dict(m.get("counts") or {}), list(m["files"]),
                      list(m.get("left_out") or []), list(m.get("damaged") or []))


def list_backups(folder: Path) -> list[BackupInfo]:
    """Backups in ``folder``, newest first (unreadable files are skipped)."""
    out = []
    try:
        files = [p for p in Path(folder).iterdir() if p.name.endswith(EXT) and p.is_file()]
    except OSError:
        return []
    for p in files:
        try:
            out.append(read_backup(p))
        except PSPURPError:
            continue
    return sorted(out, key=lambda b: b.when, reverse=True)


def prune(folder: Path, keep: int) -> list[Path]:
    """Delete the oldest automatic backups beyond ``keep`` (those made by hand or before a restore are never
    deleted)."""
    autos = [b for b in list_backups(folder) if b.reason in AUTO_REASONS]
    gone = []
    for b in autos[max(1, int(keep)):]:
        try:
            b.path.unlink()
            gone.append(b.path)
        except OSError:
            pass
    return gone


def auto_due(settings, now: Optional[datetime] = None) -> bool:
    c = config(settings)
    if c.get("auto") not in ("daily", "weekly"):
        return False
    now = now or datetime.now(timezone.utc)
    try:
        last = datetime.fromisoformat(c.get("last_auto") or "")
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return now - last >= (timedelta(days=1) if c["auto"] == "daily" else timedelta(days=7))


def run_auto(settings, places: Optional[Places] = None, reason: str = "auto", progress=None, cancel=None) \
        -> Optional[BackupInfo]:
    """A settings-only backup into the configured folder + pruning. The caller saves ``settings`` afterwards
    (``last_auto`` changes)."""
    places = places or Places.current(settings.library_path)
    c = config(settings)
    try:
        info = create_backup(SETTINGS, folder_of(settings), places, reason=reason, progress=progress, cancel=cancel,
                             max_bytes=AUTO_MAX)
    except Cancelled:
        raise
    except PSPURPError as e:
        set_config(settings, problem=str(e))      # shown in Settings › Backups; tried again at the next check
        raise
    set_config(settings, last_auto=datetime.now(timezone.utc).replace(microsecond=0).isoformat(), problem="")
    prune(folder_of(settings), c.get("keep", 5))
    return info


def backup_before_update(settings, places: Optional[Places] = None) -> Optional[BackupInfo]:
    """The settings-only backup made before an app / engine update is applied. Never raises."""
    try:
        info = run_auto(settings, places, reason="before-update")
        settings.save()
        return info
    except Exception:  # noqa: BLE001 - an update must not be blocked by a backup problem
        try:
            settings.save()              # why there is none: shown in Settings › Backups
        except OSError:
            pass
        return None


# ---- restoring ----------------------------------------------------------------------------------------------
@dataclass
class RestoreResult:
    safety: Optional[BackupInfo]
    games: int = 0
    not_on_pc: list = field(default_factory=list)      # game ids that came back without files
    itch_linked: list = field(default_factory=list)    # of those, the ones that can be downloaded again
    newer_saves: list = field(default_factory=list)    # titles whose saves on this PC are newer than the backup's
    kept_games: int = 0                                # games of this PC that weren't in the backup (kept)
    no_original: list = field(default_factory=list)    # titles whose original was kept elsewhere and is gone there


# fields of a record that describe the files on this PC: taken from this PC when its files are kept
_FILE_FIELDS = ("files_state", "content_hash", "size_bytes", "report", "player", "rom", "love_checked", "ext_checked",
                "audio_failed", "needs_rtp", "rtp_added", "full_package")


def _unpack(z: zipfile.ZipFile, f: dict, dst: Path) -> None:
    """One file of the backup, with its date (the sync tells by it which side's saves are newer)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with z.open(f["path"]) as src, open(dst, "wb") as out:
        head = src.read(1 << 16)
        if f["path"].startswith(_OLD_MIRROR) and head.startswith(MAGIC):
            out.write(head[:head.find(b"\n") + 1] or head)      # a placeholder: its zeros aren't needed
        else:
            out.write(head)
            shutil.copyfileobj(src, out, 1 << 20)
    try:
        t = f.get("mtime")
        if t is None:                                          # older backups: the zip's own date
            t = datetime(*z.getinfo(f["path"]).date_time).timestamp()
        os.utime(dst, (float(t), float(t)))
    except (OSError, ValueError, TypeError, OverflowError):
        pass


_OLD_MIRROR = f"library/{items_mod.SHADOW_DIR}/"      # in backups up to 0.6.0


def _leftover(name: str) -> bool:
    """In backups up to 0.6.0: what an interrupted conversion left."""
    parts = name.split("/")
    return parts[:2] == ["library", "games"] and len(parts) > 4 and parts[3].startswith(items_mod.CONVERT_PREFIX)


def _pick_originals(pairs: dict[str, tuple[Path, Path]], root: Path, progress, cancel) -> tuple[dict, list]:
    """Where the original download of each restored game comes from, {game id: (this PC's entry, the backup's)} given:
    "backup", "here" (this PC's files or record), "both" (can't tell now: files of this PC and the backup's record) or
    "none". This PC's go only when the backup brings the files, or names a zip that is there and was checked.
    Returns (that, ids of games whose original is gone)."""
    S = originals_store
    pick: dict[str, str] = {}
    ask: dict[str, tuple[dict, dict, bool]] = {}         # id: the backup's record, this PC's, does this PC have files?
    lost: list[str] = []
    for gid, (ce, se) in pairs.items():
        theirs, mine, files = S.read_record(se, True), S.read_record(ce, True), there.is_dir(ce / S.SOURCE)
        if not (se / "game").is_dir():
            pick[gid] = "here"
        elif (se / S.SOURCE).is_dir():
            pick[gid] = "backup"
        elif not theirs or files and S.same_files(ce / S.SOURCE, theirs["files"]):
            pick[gid] = "here"
        else:
            ask[gid] = theirs, mine, files
        check(cancel)

    def key(r: dict) -> tuple[str, str]:
        return r["store"], r["archive"]
    recs = [r for theirs, mine, _f in ask.values() for r in (theirs, mine) if r]
    full = {t["archive"] for t, mine, files in ask.values() if files or mine and key(mine) != key(t)}
    ok = S.claim(root, recs, full, progress, cancel) if recs else {}
    for gid, (theirs, mine, files) in ask.items():
        good = ok[key(theirs)]
        if good or good is None and not files and (not mine or key(mine) == key(theirs)):
            pick[gid] = "backup"
        elif files:
            pick[gid] = "both" if good is None else "here"
        elif mine and ok[key(mine)] is not False:
            pick[gid] = "here"
        elif good is None:
            pick[gid] = "backup"             # this PC's zip is gone, the backup's can't be asked for now
        else:
            pick[gid] = "none"
            lost.append(gid)
    return pick, lost


def _keep_here(ce: Path, se: Path, journal: SwapJournal, original: str) -> bool:
    """Move what a backup doesn't hold from this PC's entry ``ce`` of a game to its restored entry ``se``. The game
    files: this PC's when it has the game, the backup's when they are in it. The original: see _pick_originals. The
    saves: both. True when this PC's saves are newer than the backup's (they stay the newest in the history)."""
    from .library import rmtree_force
    im = items_mod
    has_game, from_backup = there.is_dir(ce / "game"), (se / "game").is_dir()
    game_items = im.GAME_DIRS + im.EBOOT_CACHE + im.INDEX_FILES
    options = f"{im.PC_DIR}/{im.PC_OPTIONS}"
    newer = False
    if has_game and not from_backup and (se / "source").is_dir():
        rmtree_force(se / "source")            # an old backup's original of maybe another version of these files
    if original in ("here", "none"):
        (se / im.RECORD).unlink(missing_ok=True)
    originals = {"here": ("source", im.RECORD), "both": ("source",)}.get(original, ())
    if has_game and not from_backup and not (ce / im.FIX_NOTE).is_file():
        (se / im.FIX_NOTE).unlink(missing_ok=True)      # says what is in the backup's game files, not in these
    if has_game and from_backup:               # this PC's build goes, its saves stay
        renpy_old_paks.write(se, renpy_old_paks.note(ce, new_only=True))     # (the safety backup made it: moved below)
    for item in [ce / n for n in there.listdir(ce)]:         # (what stays in ce is deleted: a read error raises)
        n, is_dir = item.name, there.is_dir(item)
        if n in game_items:
            if from_backup:
                if n in originals:
                    journal.move(item, se / n)
                continue
            if n == im.PC_DIR and is_dir:
                pairs = [(c, se / n / c.name) for c in sorted(item.iterdir())]
            else:
                pairs = [(item, se / n)]
            for src, dst in pairs:
                if dst.exists():
                    if not has_game or dst == se / options:
                        continue
                    rmtree_force(dst) if dst.is_dir() else dst.unlink()
                journal.move(src, dst)
        elif n == "saves" and is_dir:
            newer = merge_saves(item, se / n, journal)
        elif n in ("runlogs", "translations", "update-language", renpy_old_paks.DIR) and is_dir:
            merge_files(item, se / n, journal)
        elif not im.settings_item(n) and n not in im.ENTRY_REMADE and not (se / n).exists():
            journal.move(item, se / n)
    return newer


def _put_back_translations(lib_root: Path, gids: list[str]) -> None:
    """Translations of the backup that this PC's game files don't have go into them. Best effort: what can't be put
    back stays in the entry (``language-backup``)."""
    from .library import Library, rmtree_force
    from .storage import KEPT_LANGUAGE, _language_dir
    try:
        lib = Library(lib_root)
        for gid in gids:
            entry, gdir = lib.entry_dir(gid), lib.game_dir(gid)
            dst = _language_dir(gdir) or gdir / "Language"      # (raises: the kept ones stay in the entry)
            added = False
            for src in sorted((entry / KEPT_LANGUAGE).iterdir()):
                if not (dst / src.name).exists():
                    dst.mkdir(exist_ok=True)
                    shutil.copytree(src, dst / src.name) if src.is_dir() else shutil.copy2(src, dst / src.name)
                    added = True
            rmtree_force(entry / KEPT_LANGUAGE)
            if added:
                lib.refresh(gid)
    except (OSError, PSPURPError):
        pass


def _recheck_card(lib: Path) -> None:
    """The mirrors of the memory sticks stayed; the next connect reads the card before anything is written to it."""
    for f in lib.glob(f"{items_mod.SHADOW_DIR}/*/shadow.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            d["needs_verify"] = True
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, f)
        except (OSError, ValueError, TypeError):
            pass


def restore(path: Path, places: Optional[Places] = None, safety_folder: Optional[Path] = None,
            progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None) -> RestoreResult:
    """Restore a backup. Checks the file, makes a settings-only safety backup of the current state (into
    ``safety_folder``), stages the library next to the current one, then swaps it in. All or nothing."""
    from .library import LIBRARY_FILE, rmtree_force
    places = places or Places.current()
    rep = Reporter(progress)
    rep(-1, "Checking the backup…")
    info = read_backup(path, verify=True, cancel=cancel)
    lib = places.library
    lib.mkdir(parents=True, exist_ok=True)
    files = [f for f in info.files if not _leftover(f["path"])]
    need = sum(f["size"] for f in files if not f["path"].startswith(_OLD_MIRROR))
    with zipfile.ZipFile(path) as z:           # an old backup's mirror: mostly zeros that aren't written
        need += sum(min(f["size"], 4 * z.getinfo(f["path"]).compress_size) for f in files
                    if f["path"].startswith(_OLD_MIRROR))
    try:
        if shutil.disk_usage(lib.parent).free < need:
            raise PSPURPError("There isn't enough free space to restore this backup "
                              f"(it needs {need / 1048576:.0f} MB next to the library).")
    except OSError:
        pass
    rep(-1, "Backing up how things are now…")
    safety = create_backup(SETTINGS, Path(safety_folder or default_folder()), places, reason="before-restore",
                           cancel=cancel)
    check(cancel)
    with originals_store.library_lock(lib, cancel, 60) as lease:
        return _swap_in(path, places, files, RestoreResult(safety), rep, cancel, lease)


def _swap_in(path: Path, places: Places, files: list, res: RestoreResult, rep: Reporter,
             cancel: Optional[CancelToken], lease) -> RestoreResult:
    from .library import LIBRARY_FILE, rmtree_force
    lib = places.library
    try:
        if recs := _records_in(path, files):       # it can be restored once more
            originals_store.pin(lib, recs.values())
        journal = SwapJournal(lib, uuid.uuid4().hex[:8])
    except OSError as e:
        raise PSPURPError(f"The backup couldn't be restored: {e.strerror or e}. Nothing was changed.") from e
    stage, old = journal.base / "new", journal.base / "old"
    mirror = journal.base / "mirror"           # an old backup's mirror, only for the saves in it
    try:
        stage.mkdir()
        app_files: dict[str, bytes] = {}
        cache_files: dict[str, bytes] = {}
        with zipfile.ZipFile(path) as z:
            for i, f in enumerate(files):
                check(cancel)
                name = f["path"]
                rep(0.1 + 0.6 * i / max(1, len(files)), "Unpacking the backup…")
                if name.startswith("library/"):
                    rel = Path(*name.split("/")[1:])
                    if ".." in rel.parts or rel.is_absolute():
                        continue
                    _unpack(z, f, (mirror if name.startswith(_OLD_MIRROR) else stage) / rel)
                elif name.startswith("app/"):
                    if not is_secret(name):
                        app_files[name[4:]] = z.read(name)
                elif name.startswith("cache/") and ".." not in name.split("/"):
                    cache_files[name[6:]] = z.read(name)
        if mirror.is_dir():
            for name, p in items_mod.psp_saves(mirror / items_mod.SHADOW_DIR, stage, also=[lib]):
                (stage / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, stage / name)
        rep(0.75, "Putting the library together…")
        try:
            data = json.loads(there.read_bytes(stage / LIBRARY_FILE) or b"")
        except ValueError:
            data = {"version": 1, "games": []}
        try:
            cur = {g["id"]: g for g in json.loads(there.read_bytes(lib / LIBRARY_FILE) or b"").get("games", [])}
        except ValueError:          # (can't be read: raises, this PC's games would leave the list)
            cur = {}
        games, translated = [], []
        original, lost = _pick_originals(
            {g["id"]: (lib / "games" / g["id"], stage / "games" / g["id"]) for g in data.get("games", [])}, lib,
            lambda f, m: rep(0.75 + 0.15 * f, m), cancel)
        res.no_original = [str(g.get("title") or g["id"]) for g in data.get("games", []) if g["id"] in lost]
        for g in data.get("games", []):
            gid = g["id"]
            se, ce = stage / "games" / gid, lib / "games" / gid
            if (se / "game").is_dir():
                pass                                     # complete backup: its files
            elif there.is_dir(ce / "game"):              # this PC has the game's files: they stay
                c = cur.get(gid) or {}
                for k in _FILE_FIELDS:
                    if k in c:
                        g[k] = c[k]
                if (se / "language-backup").is_dir():
                    translated.append(gid)
            else:
                g["files_state"] = "none"
                se.mkdir(parents=True, exist_ok=True)
                res.not_on_pc.append(gid)
                if g.get("itch_url"):
                    res.itch_linked.append(gid)
            if _keep_here(ce, se, journal, original[gid]):
                res.newer_saves.append(str(g.get("title") or gid))
            games.append(g)
        ids = {g["id"] for g in games}
        for gid, c in cur.items():                       # games of this PC that the backup doesn't know: kept
            if gid in ids or not there.is_dir(lib / "games" / gid):
                continue
            journal.move(lib / "games" / gid, stage / "games" / gid)
            games.append(c)
            res.kept_games += 1
        for d in [lib / "games" / n for n in there.listdir(lib / "games")]:
            if d.name not in ids and not (stage / "games" / d.name).exists():
                journal.move(d, stage / "games" / d.name)      # a folder no record knows: not ours to drop
        for top in sorted(lib.iterdir()):
            n = top.name
            if n in items_mod.CARD_FILES:
                (stage / n).unlink(missing_ok=True)            # about the card as it is now
            elif n == items_mod.PSP_SAVES and there.is_dir(top):
                merge_files(top, stage / n, journal, keep_both=True)
                continue
            elif n in ("games", "tmp") + items_mod.LIB_FILES + items_mod.LIB_DIRS or (stage / n).exists():
                continue
            journal.move(top, stage / n)
        data["games"] = games
        (stage / LIBRARY_FILE).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        res.games = len(games)
        check(cancel)
        # app data: settings keep what describes this PC; nothing secret is ever written
        if "settings.json" in app_files:
            try:
                new = json.loads(app_files["settings.json"])
            except ValueError:
                new = {}
            try:
                now = json.loads(there.read_bytes(places.app_dir / "settings.json") or b"")
            except ValueError:
                now = {}
            for k in LOCAL_SETTINGS:
                if k in now:
                    new[k] = now[k]
            new.setdefault("extra", {})
            for k in LOCAL_EXTRA:
                if k in (now.get("extra") or {}):
                    new["extra"][k] = now["extra"][k]
            new["library_dir"] = now.get("library_dir", new.get("library_dir", ""))
            app_files["settings.json"] = json.dumps(new, indent=2).encode()
        rep(0.9, "Swapping in the restored library…")
        lease.check()
        lease.copy_to(stage / "tmp" / originals_store.LOCK)          # (the lock is in the folder that is swapped)
        journal.move(lib, old)
        journal.move(stage, lib)
        for name, blob in app_files.items():
            journal.write(places.app_dir / name, blob)
        for name, blob in cache_files.items():
            dst = places.cache_dir / name
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(blob)
            except OSError:
                pass                                     # a cache: best effort
        journal.commit()
    except BaseException as e:
        journal.close(remove=journal.undo())       # not all taken back: the next start tries again
        if isinstance(e, OSError):
            if e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
                raise PSPURPError("The disk filled up while restoring. Nothing was changed; free some space and "
                                  "try again.") from e
            raise PSPURPError(f"The backup couldn't be restored: {e.strerror or e}. Nothing was changed.") from e
        raise
    _recheck_card(lib)
    journal.close()
    if translated:
        _put_back_translations(lib, translated)
    rep(1.0, "Restored.")
    return res
