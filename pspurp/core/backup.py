"""Backups: one ``.pspurp-backup`` file (a zip with ``manifest.json``) of the owner's settings and progress, or of
everything.

* **Settings & progress** (``SETTINGS``, small): every save (the library's save history, PC and PSP copies), the
  settings, game lists and likes (+ the liked shared lists' copy), translations (the game's Language folder and the
  finished-work cache), notes, covers and crops, controls presets + per-game controls, run logs, and every game's
  library record (title, itch link, source upload / checksum, files_state, play history).
* **Complete** (``COMPLETE``): all of that plus the game files and their PSP copies.

Never in a backup: sign-in tokens and API keys (Community, itch.io, translation services), runtimes and players,
the branded EBOOT caches, caches that are fetched again (itch thumbnails, downloads).

Writing goes to a temporary name, is read back and checked, then renamed. Restoring checks the whole file first,
makes a safety backup, builds the new library next to the old one and swaps it in (all or nothing). Games whose
files are not in the backup keep the files this PC has, else come back as "Not on PC" (``files_state`` none).
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

from . import paths
from .errors import PSPURPError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .version import APP_VERSION

EXT = ".pspurp-backup"
SETTINGS, COMPLETE = "settings", "complete"
TYPE_LABEL = {SETTINGS: "Settings & progress", COMPLETE: "Complete"}
FORMAT = 1
MANIFEST = "manifest.json"

# app data dir: what goes in (everything else there is a secret, a runtime or reproducible)
APP_FILES = ("settings.json", "lists.json", "liked-lists.json", "itch-queue.json")
SECRET_NAMES = ("community-token.json", "itch-token.json", "translate-keys.json")
_SECRET_RE = re.compile(r"token|secret|api[-_]?key|password|credential|cookie|session", re.I)
# library folder, top level: not in a backup (made again when needed)
LIB_SKIP_TOP = {"tmp", "launcher"}
# a game's entry: reproducible files (the branded EBOOT, the PSPURP-launcher cover made from icon0)
ENTRY_SKIP = {"EBOOT.PBP", "EBOOT.stamp", "pspurp-cover.png", "pspurp-cover.stamp", "game.restore"}
ENTRY_FILES = {"game", "card", "incomplete-from-psp"}   # the game files: only in a complete backup (storage.KEPT_INCOMPLETE)
CACHE_DIRS = ("translations",)           # finished translation work (paid for): kept

# settings kept from this PC when restoring (they describe this PC, not the owner's progress)
LOCAL_SETTINGS = ("library_dir", "last_card")
LOCAL_EXTRA = ("backups",)


def is_secret(name: str) -> bool:
    n = Path(name).name
    return n in SECRET_NAMES or bool(_SECRET_RE.search(n))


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
DEFAULTS = {"auto": "weekly", "keep": 5, "folder": "", "last_auto": ""}   # weekly settings-only: on by default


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


# ---- what goes in -------------------------------------------------------------------------------------------
def _walk(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, files in os.walk(root):
        dirnames.sort()
        for n in sorted(files):
            yield Path(dirpath) / n


def _language_dir(gdir: Path) -> Optional[Path]:
    try:
        return next((p for p in gdir.iterdir() if p.is_dir() and p.name.lower() == "language"), None)
    except OSError:
        return None


def collect(kind: str, places: Places) -> list[tuple[str, Path]]:
    """(name in the backup, file on disk) for everything a backup of ``kind`` holds."""
    out: list[tuple[str, Path]] = []
    for n in APP_FILES:
        p = places.app_dir / n
        if p.is_file() and not is_secret(n):
            out.append((f"app/{n}", p))
    lib = places.library
    if lib.is_dir():
        for top in sorted(lib.iterdir()):
            if top.name in LIB_SKIP_TOP or top.name.endswith(".tmp"):
                continue
            if top.is_file():
                if not is_secret(top.name):
                    out.append((f"library/{top.name}", top))
            elif top.name != "games":
                for p in _walk(top):
                    if not is_secret(p.name):
                        out.append((f"library/{p.relative_to(lib).as_posix()}", p))
        games = lib / "games"
        if games.is_dir():
            for entry in sorted(games.iterdir()):
                if not entry.is_dir():
                    continue
                for item in sorted(entry.iterdir()):
                    if item.name in ENTRY_SKIP:
                        continue
                    if item.name in ENTRY_FILES:
                        if kind == COMPLETE:
                            out += [(f"library/{p.relative_to(lib).as_posix()}", p) for p in _walk(item)]
                        elif item.name == "game":
                            # translations live in the game's Language folder: the owner's work, always kept
                            lang = _language_dir(item)
                            if lang is not None:
                                out += [(f"library/games/{entry.name}/language-backup/"
                                         f"{p.relative_to(lang).as_posix()}", p) for p in _walk(lang)]
                        continue
                    if item.is_file():
                        if not is_secret(item.name):
                            out.append((f"library/{item.relative_to(lib).as_posix()}", item))
                    else:
                        out += [(f"library/{p.relative_to(lib).as_posix()}", p) for p in _walk(item)
                                if not is_secret(p.name)]
    for d in CACHE_DIRS:
        root = places.cache_dir / d
        if root.is_dir():
            out += [(f"cache/{p.relative_to(places.cache_dir).as_posix()}", p) for p in _walk(root)]
    return out


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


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
    except ValueError:
        pass
    try:
        lists = len(json.loads(lists_json or b"{}").get("lists", []))
    except (ValueError, AttributeError):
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


def create_backup(kind: str, folder: Path, places: Optional[Places] = None, reason: str = "manual",
                  progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None) -> BackupInfo:
    """Write a backup into ``folder``. Raises PSPURPError (full disk, unwritable folder) and leaves nothing behind."""
    if kind not in TYPE_LABEL:
        raise ValueError(kind)
    places = places or Places.current()
    rep = Reporter(progress)
    rep(-1, "Collecting what to back up…")
    items = collect(kind, places)
    total = sum(p.stat().st_size for _n, p in items if p.exists()) or 1
    folder = Path(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(folder).free
    except OSError as e:
        raise PSPURPError(f"The backup folder can't be used:\n{folder}\n\n{e.strerror or e}") from e
    if free < min(total, total // 2 + (1 << 20)):   # compressed size unknown: at least half must fit
        raise PSPURPError(f"There isn't enough free space for this backup in {folder} "
                          f"(it needs up to {total / 1048576:.0f} MB).")
    now = datetime.now().astimezone().replace(microsecond=0)
    final = folder / _name(kind, reason, now)
    n = 2
    while final.exists():
        final = folder / (final.name[:-len(EXT)] + f" {n}{EXT}")
        n += 1
    part = final.with_name(final.name + ".part")
    listed: list[dict] = []
    done = 0
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
            for name, p in items:
                check(cancel)
                try:
                    data_sha = _sha(p)
                    size = p.stat().st_size
                    # game files are mostly packed already: stored, much faster
                    ctype = zipfile.ZIP_STORED if "/game/" in name or "/card/" in name else zipfile.ZIP_DEFLATED
                    z.write(p, name, compress_type=ctype)
                except FileNotFoundError:
                    continue                        # removed meanwhile (a save rotated): not in the backup
                listed.append({"path": name, "size": size, "sha256": data_sha})
                done += size
                rep(done / total, f"Backing up… {done / 1048576:.1f} of {total / 1048576:.1f} MB")
            lib_json = next((p.read_bytes() for nm, p in items if nm == "library/library.json"), None)
            lists_json = next((p.read_bytes() for nm, p in items if nm == "app/lists.json"), None)
            manifest = {"format": FORMAT, "app": "PSPURP", "app_version": APP_VERSION, "created": now.isoformat(),
                        "type": kind, "reason": reason,
                        "counts": _counts([d["path"] for d in listed], lib_json, lists_json), "files": listed}
            z.writestr(MANIFEST, json.dumps(manifest, indent=1, ensure_ascii=False))
        rep(-1, "Checking the backup…")
        info = read_backup(part, verify=True, cancel=cancel)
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
                      m.get("app_version", ""), size, dict(m.get("counts") or {}), list(m["files"]))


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
    """Delete the oldest automatic backups beyond ``keep`` (backups made by hand are never deleted)."""
    autos = [b for b in list_backups(folder) if b.reason != "manual"]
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
    info = create_backup(SETTINGS, folder_of(settings), places, reason=reason, progress=progress, cancel=cancel)
    set_config(settings, last_auto=datetime.now(timezone.utc).replace(microsecond=0).isoformat())
    prune(folder_of(settings), c.get("keep", 5))
    return info


def backup_before_update(settings, places: Optional[Places] = None) -> Optional[BackupInfo]:
    """The settings-only backup made before an app / engine update is applied. Never raises."""
    try:
        info = run_auto(settings, places, reason="before-update")
        settings.save()
        return info
    except Exception:  # noqa: BLE001 - an update must not be blocked by a backup problem
        return None


# ---- restoring ----------------------------------------------------------------------------------------------
@dataclass
class RestoreResult:
    safety: Optional[BackupInfo]
    games: int = 0
    not_on_pc: list = field(default_factory=list)      # game ids that came back without files
    itch_linked: list = field(default_factory=list)    # of those, the ones that can be downloaded again
    kept_games: int = 0                                # games of this PC that weren't in the backup (kept)


# fields of a record that describe the files on this PC: taken from this PC when its files are kept
_FILE_FIELDS = ("files_state", "content_hash", "size_bytes", "report", "player", "rom", "love_checked", "ext_checked",
                "audio_failed", "needs_rtp", "rtp_added", "full_package")


def _move(src: Path, dst: Path, moves: list) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)
    moves.append((src, dst))


def _undo(moves: list) -> None:
    for src, dst in reversed(moves):
        try:
            src.parent.mkdir(parents=True, exist_ok=True)
            os.replace(dst, src)
        except OSError:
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
    need = sum(f["size"] for f in info.files)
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
    tag = uuid.uuid4().hex[:8]
    stage = lib.parent / f".{lib.name}.restore-{tag}"
    old = lib.parent / f".{lib.name}.old-{tag}"
    moves: list = []
    app_writes: list[tuple[Path, Optional[bytes]]] = []
    swapped = False
    res = RestoreResult(safety)
    try:
        stage.mkdir()
        app_files: dict[str, bytes] = {}
        cache_files: dict[str, bytes] = {}
        with zipfile.ZipFile(path) as z:
            for i, f in enumerate(info.files):
                check(cancel)
                name = f["path"]
                rep(0.1 + 0.6 * i / max(1, len(info.files)), "Unpacking the backup…")
                if name.startswith("library/"):
                    rel = Path(*name.split("/")[1:])
                    if ".." in rel.parts or rel.is_absolute():
                        continue
                    dst = stage / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(name) as src, open(dst, "wb") as out:
                        shutil.copyfileobj(src, out, 1 << 20)
                elif name.startswith("app/"):
                    if not is_secret(name):
                        app_files[name[4:]] = z.read(name)
                elif name.startswith("cache/") and ".." not in name.split("/"):
                    cache_files[name[6:]] = z.read(name)
        rep(0.75, "Putting the library together…")
        try:
            data = json.loads((stage / LIBRARY_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {"version": 1, "games": []}
        try:
            cur = {g["id"]: g for g in json.loads((lib / LIBRARY_FILE).read_text(encoding="utf-8")).get("games", [])}
        except (OSError, ValueError):
            cur = {}
        games = []
        for g in data.get("games", []):
            gid = g["id"]
            se, ce = stage / "games" / gid, lib / "games" / gid
            if (se / "game").is_dir():
                pass                                     # complete backup: its files
            elif (ce / "game").is_dir():                 # this PC has the game's files: they stay
                for n in ("game", "card", "EBOOT.PBP", "EBOOT.stamp", "files.json", "files.stat.json", "origin-files.json"):
                    if (ce / n).exists():
                        if (se / n).exists():
                            (rmtree_force(se / n) if (se / n).is_dir() else (se / n).unlink())
                        _move(ce / n, se / n, moves)
                c = cur.get(gid) or {}
                for k in _FILE_FIELDS:
                    if k in c:
                        g[k] = c[k]
                lang = se / "language-backup"
                if lang.is_dir():                        # the files here have their own Language folder
                    rmtree_force(lang)
            else:
                g["files_state"] = "none"
                se.mkdir(parents=True, exist_ok=True)
                res.not_on_pc.append(gid)
                if g.get("itch_url"):
                    res.itch_linked.append(gid)
            games.append(g)
        ids = {g["id"] for g in games}
        for gid, c in cur.items():                       # games of this PC that the backup doesn't know: kept
            if gid in ids or not (lib / "games" / gid).is_dir():
                continue
            _move(lib / "games" / gid, stage / "games" / gid, moves)
            games.append(c)
            res.kept_games += 1
        for top in ("launcher",):
            if (lib / top).is_dir() and not (stage / top).exists():
                _move(lib / top, stage / top, moves)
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
                now = json.loads((places.app_dir / "settings.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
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
        os.replace(lib, old)
        try:
            os.replace(stage, lib)
        except OSError:
            os.replace(old, lib)
            raise
        swapped = True
        for name, blob in app_files.items():
            dst = places.app_dir / name
            prev = dst.read_bytes() if dst.is_file() else None
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".restore-tmp")
            tmp.write_bytes(blob)
            os.replace(tmp, dst)
            app_writes.append((dst, prev))
        for name, blob in cache_files.items():
            dst = places.cache_dir / name
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(blob)
            except OSError:
                pass                                     # a cache: best effort
    except BaseException as e:
        for dst, prev in reversed(app_writes):
            try:
                dst.write_bytes(prev) if prev is not None else dst.unlink()
            except OSError:
                pass
        if swapped:
            try:
                os.replace(lib, stage)
                os.replace(old, lib)
            except OSError:
                pass
        _undo(moves)
        shutil.rmtree(stage, ignore_errors=True)
        if isinstance(e, OSError):
            if e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
                raise PSPURPError("The disk filled up while restoring. Nothing was changed; free some space and "
                                  "try again.") from e
            raise PSPURPError(f"The backup couldn't be restored: {e.strerror or e}. Nothing was changed.") from e
        raise
    shutil.rmtree(old, ignore_errors=True)
    rep(1.0, "Restored.")
    return res
