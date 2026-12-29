"""The game library: PSP-ready game folders + metadata in ``<library>/library.json``.

Layout on disk::

    <library>/library.json
    <library>/games/<id>/game/        PSP-ready game files (no saves)
    <library>/games/<id>/icon0.png    144x80
    <library>/games/<id>/pic1.png     480x272
    <library>/games/<id>/files.json   file index {rel: [size, sha256]}
    <library>/games/<id>/EBOOT.PBP    branded engine (cache, rebuilt when title/icons/engine change)
    <library>/games/<id>/saves/<stamp>/Save01.lsd ...
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, Optional

from . import images, names, pbp, paths, there
from .errors import LibraryMissing, PSPURPError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .report import CompatReport

LIBRARY_FILE = "library.json"


class GameStatus(str, Enum):
    READY = "Ready"
    NEEDS_RTP = "Needs RTP"
    WARNINGS = "Warnings"


@dataclass
class GameRecord:
    id: str
    title: str
    folder: str                 # per-game layout: PSP/GAME/<folder>  (short ASCII)
    launcher_folder: str        # unused since the text-list launcher was removed (kept: older libraries have it)
    kind: str = "RPG Maker 2000"
    source: str = ""
    added: str = ""
    notes: str = ""
    disc_id: str = ""
    content_hash: str = ""
    size_bytes: int = 0
    full_package: bool = False
    needs_rtp: bool = False
    title_name: str = ""
    icon_source: str = ""       # path of the picture the icon was cut from ("" = generated)
    icon_box: Optional[list[int]] = None
    background_source: str = ""
    report: dict = field(default_factory=dict)
    audio_failed: dict = field(default_factory=dict)
    rtp_added: list = field(default_factory=list)
    itch_url: str = ""          # itch.io page the game was downloaded from ("" = added by hand)
    itch_game_id: int = 0       # itch.io game id when known (download, or linked from Discover)
    ext_checked: bool = False   # deep-colour images checked (EasyRPG extensions switched on if needed)
    system: str = "rpgmaker"    # game system id (systems.get): rpgmaker / gba / gb / gbc / nes / pico8 / bitsy / love
    rom: str = ""               # main game file inside the game folder (ROM, cart, game.bitsy, game/main.lua)
    import_notes: list = field(default_factory=list)   # plain notes from the import (other ROM versions, fixes applied)
    title_auto: bool = False    # the title is only a guess from a file name; a better one is adopted when found
    love_checked: int = 0       # LÖVE: version of the app's 0.10 check / wrapper refresh last run on this game
    cover_pending: bool = False  # the itch.io cover is still to be fetched (itch.fetch_pending_covers, at the next sync)
    player: str = ""            # the player it needs when not the system's usual one ("love-physics": LÖVE with physics)
    numbers: str = ""           # LÖVE: "" = automatic, "precise" = double numbers (player love-precise), "fast" = never
    psp_sync: bool = True       # False = "Keep on PC only": unticked in every sync (a one-off tick there doesn't change it)
    controls: dict = field(default_factory=dict)       # controls assignment (core/controls.py): preset + overrides
    controls_card: dict = field(default_factory=dict)  # what the app last wrote to / read from the card (sha)
    controls_auto: dict = field(default_factory=dict)  # controls detection (core/controls_detect.py): used, labels, Auto
    itch_auto: dict = field(default_factory=dict)      # itch auto-match (core/itch_automatch.py): tried / off / undo
    files_state: str = "full"   # game files on this PC (core/storage.py): full / psp_only (only the card copy) / none
    origin: dict = field(default_factory=dict)  # where the files came from + checksums to get them back (core/storage.py)
    itch_update: dict = field(default_factory=dict)  # newer version on itch.io (core/game_updates.py): checked / available / done

    @property
    def sys(self):
        """The :class:`systems.GameSystem` this game runs on."""
        from . import systems
        return systems.get(self.system)

    @property
    def experimental(self) -> bool:
        return self.sys.experimental

    @property
    def compat(self) -> CompatReport:
        return CompatReport.from_dict(self.report) if self.report else CompatReport()

    @property
    def status(self) -> GameStatus:
        if self.needs_rtp:
            return GameStatus.NEEDS_RTP
        if self.compat.warnings or self.audio_failed:
            return GameStatus.WARNINGS
        return GameStatus.READY

    @classmethod
    def from_dict(cls, d: dict) -> "GameRecord":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


def file_sha256(path: Path, bufsize: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def index_dir(root: Path, cancel: Optional[CancelToken] = None, stats: Optional[dict] = None) -> dict[str, list]:
    """{posix rel path: [size, sha256]} for every file under root. ``stats``: filled with {rel: [size, mtime_ns]}
    as each file was before it was hashed (core/originals.py)."""
    out: dict[str, list] = {}
    for p in sorted(there.files(root)):      # (a folder that can't be read raises: its files aren't gone)
        check(cancel)
        st = p.stat()
        rel = p.relative_to(root).as_posix()
        out[rel] = [st.st_size, file_sha256(p)]
        if stats is not None:
            stats[rel] = [st.st_size, st.st_mtime_ns]
    return out


def rmtree_force(path: Path) -> None:
    """rmtree that also removes read-only files (Windows keeps them otherwise, e.g. from old CD rips)."""
    def onerror(func, p, _exc):
        try:
            os.chmod(p, 0o700 if os.path.isdir(p) else 0o600)
            func(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=onerror)
    else:
        shutil.rmtree(path, onerror=onerror)


def replace_retry(src: Path, dst: Path, tries: int = 10) -> None:
    """os.replace that rides out the short locks antivirus / indexers hold on Windows."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.1 * (i + 1))


def hash_index(idx: dict[str, list]) -> str:
    h = hashlib.sha256()
    for rel in sorted(idx):
        size, sha = idx[rel]
        h.update(f"{rel}\0{size}\0{sha}\n".encode("utf-8"))
    return h.hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def check_there(root: Path, timeout: float = 5.0) -> None:
    """LibraryMissing unless ``root`` holds a PSPURP library: its disk isn't there, or the folder was moved. A dead
    network disk may never answer, so it is asked from a thread that is left behind then."""
    found: list[bool] = []

    def ask() -> None:
        try:
            found.append((root / LIBRARY_FILE).is_file() or (root / "games").is_dir())
        except OSError:
            found.append(False)
    t = threading.Thread(target=ask, daemon=True)
    t.start()
    t.join(timeout)
    if not found or not found[0]:
        raise missing_library(root, "" if found else "Its disk doesn't answer. ")


def missing_library(root: Path, why: str = "") -> LibraryMissing:
    return LibraryMissing(f"The library folder can't be found:\n{root}\n\n{why}If it is on another disk, connect it and "
                          "try again. Nothing was changed.", root)


def chosen_dir(settings) -> Optional[Path]:
    """The library folder the owner picked, None for the usual one."""
    p = settings.library_path
    return p if settings.library_dir and p != paths.default_library_dir() else None


def open_library(settings) -> "Library":
    """The library of the settings. A folder the owner picked must be there: no new empty library takes its place."""
    if (p := chosen_dir(settings)) is not None:
        check_there(p)
    return Library(settings.library_path)


class Library:
    """Thread-safe-ish (one lock around metadata writes) store of imported games."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._lock = threading.RLock()
        self._games: dict[str, GameRecord] = {}
        self._staged: set[str] = set()        # temporary imports (a rebuild's new copy): not listed, not saved
        self._staging = threading.local()
        from . import swap_journal
        swap_journal.recover(self.root)       # a restore that was killed half-way: back to how it was
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / "games").mkdir(exist_ok=True)
        except OSError as e:
            raise PSPURPError(
                f"The game library folder can't be opened:\n{self.root}\n\nIf it is on a USB drive or a "
                "memory card, plug it in and start PSPURP again.") from e
        self._load()
        self._clear_stale_tmp()

    def _clear_stale_tmp(self, max_age_s: float = 6 * 3600) -> None:
        """Remove import leftovers from runs that crashed or were killed (older than a few hours, so a
        second running copy's import in progress is left alone), and of conversions."""
        from . import swap_journal, workdirs
        workdirs.clear_stale(self.root / "games", max_age_s)
        d = self.root / "tmp"
        if not d.is_dir():
            return
        now = time.time()
        for p in d.iterdir():
            if (p / swap_journal.JOURNAL).is_file():
                continue                     # holds a game's files that couldn't be put back yet
            try:
                if now - p.stat().st_mtime > max_age_s:
                    rmtree_force(p) if p.is_dir() else p.unlink()
            except OSError:
                pass

    # ---- persistence -------------------------------------------------
    def _load(self) -> None:
        f = self.root / LIBRARY_FILE
        try:
            if not there.exists(f):          # (a read error is no new library: the next save would empty the list)
                return
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise PSPURPError("The game library file is damaged and can't be read.") from e

        def here(p: Path) -> bool:
            try:
                return there.is_dir(p)
            except OSError:
                return True                  # can't be read now: the game keeps its place in the list
        for g in data.get("games", []):
            rec = GameRecord.from_dict(g)
            # a game whose files were removed to free space keeps its record (cover, saves, notes…)
            if here(self.game_dir(rec.id)) or (rec.files_state == "none" and here(self.entry_dir(rec.id))):
                self._games[rec.id] = rec
        self._upgrade_moved_paths()
        self._upgrade_folder_names()
        self._upgrade_extensions()
        self._upgrade_pico8_images()
        self._upgrade_store_covers()
        self._upgrade_love_games()

    def _upgrade_moved_paths(self) -> None:
        """Picture paths saved as absolute paths into an older library folder (e.g. the rpg-pocket data folder
        before the rename): point them at the same file in this library when it is there."""
        changed = False
        for rec in self._games.values():
            for attr in ("icon_source", "background_source"):
                src = getattr(rec, attr)
                if not src or not Path(src).is_absolute() or Path(src).exists():
                    continue
                parts = Path(src).parts
                for i in range(len(parts) - 2):
                    if parts[i] == "games" and parts[i + 1] == rec.id:
                        moved = self.entry_dir(rec.id).joinpath(*parts[i + 2:])
                        if moved.exists():
                            setattr(rec, attr, str(moved))
                            changed = True
                        break
        if changed:
            self.save()

    def _upgrade_extensions(self) -> None:
        """One-time check for games added before PSPURP knew about deep-colour images: switch EasyRPG's
        extensions on where needed (the game then shows as needing an update on the PSP, so a sync fixes it)."""
        from . import extensions
        changed, touched = [], False
        for rec in self._games.values():
            if rec.ext_checked or rec.files_state != "full":
                continue
            touched = True
            if rec.system != "rpgmaker":
                rec.ext_checked = True
                continue
            try:
                gdir = self.game_dir(rec.id)
                was_on = extensions.extensions_enabled(gdir)
                if extensions.ensure_extensions(gdir) and not was_on:
                    changed.append(rec.id)
            except OSError:
                continue
            rec.ext_checked = True
        for gid in changed:
            try:
                self.refresh(gid)
            except Exception:  # noqa: BLE001 - never block opening the library
                pass
        if touched:
            try:
                self.save()
            except OSError:
                pass

    def _upgrade_love_games(self) -> None:
        """LÖVE games prepared by an older PSPURP: their copy of the PSP wrapper is brought up to the bundled one
        (every start, cheap), and once per check version a game made for LÖVE 0.10 / 0.9 gets ``love_version`` in
        its psp_config.lua (the wrapper's compatibility mode), known libraries get their PSP fixes, keyboard-only games get the pad as keys, and converted sounds get their original names back in
        manifest.lua. Changed files make the game show as needing an
        update on the PSP, so the next sync carries them over."""
        from .systems import love as lovemod
        touched = False
        for rec in list(self._games.values()):
            if rec.system != "love" or rec.files_state != "full":   # no original files: nothing to refresh from
                continue
            gdir = self.game_dir(rec.id)
            if not (gdir / "boot.lua").is_file():
                continue
            try:
                changed = lovemod.refresh_wrapper(gdir)
                if rec.love_checked < lovemod.LOVE_CHECK:
                    version, _how = lovemod.love_version(gdir / "game")
                    changed = lovemod.set_config_version(gdir / "psp_config.lua", version) or changed
                    changed = bool(lovemod.apply_library_fixes(gdir / "game")) or changed
                    if lovemod.keyboard_only(gdir / "game"):
                        changed = lovemod.set_config_field(gdir / "psp_config.lua", "keyboard", "true") or changed
                    # sounds converted before their original names were kept: list them as the game knows them
                    if not (gdir / lovemod.AUDIO_NAMES).is_file():
                        guessed = lovemod.guess_audio_names(gdir / "game")
                        if guessed:
                            lovemod.write_audio_names(gdir, guessed)
                            lovemod.write_manifest_lua(gdir / "game", gdir / "manifest.lua", guessed)
                            changed = True
                    if version or rec.love_checked < 4:   # 3: love.physics games get the physics player; 4: precise numbers
                        rec.report = lovemod.LOVE.report(gdir, rec.rom).to_dict()
                    rec.player = lovemod.LOVE.player_for(gdir, rec)
                    rec.love_checked = lovemod.LOVE_CHECK
                    touched = True
                if changed:
                    self.file_index(rec.id, refresh=True)
            except (OSError, ValueError):
                continue
        if touched:
            try:
                self.save()
            except OSError:
                pass

    def _upgrade_store_covers(self) -> None:
        """Games downloaded from itch whose system prefers the store cover (LÖVE since its in-game pick could be a
        sprite sheet) but that still show an in-game picture: the itch cover already saved is used, else it is fetched
        at the next sync. A crop
        made by hand, a picture chosen from a file and a PSP's own icon are kept."""
        touched = False
        for rec in self._games.values():
            if (rec.cover_pending or not rec.itch_url or rec.icon_box or rec.icon_source == "EBOOT.PBP"
                    or not getattr(rec.sys, "prefers_store_cover", False)):
                continue
            if rec.icon_source and Path(rec.icon_source).is_absolute():
                continue
            entry = self.entry_dir(rec.id)
            cover = next((p for p in (entry / "cover.png", entry / "cover.jpg") if p.is_file()), None)
            touched = True
            if cover is None:
                rec.cover_pending = True
                continue
            try:      # the itch cover is already here: used now
                images.make_icon0(rec.sys.load_cover(cover)).save(self.icon0_path(rec.id))
                images.make_pic1(rec.sys.load_cover(cover)).save(self.pic1_path(rec.id))
                rec.icon_source = rec.background_source = str(cover)
            except (OSError, ValueError):
                continue
        if touched:
            try:
                self.save()
            except OSError:
                pass

    def _upgrade_pico8_images(self) -> None:
        """PICO-8 games whose icon or background was cut from a cart without a real label (the sprite sheet that the
        web / PC export rebuild used to draw there) get new ones: the itch cover already downloaded, else a title
        card now and, for an itch game, the cover at the next sync. The new pictures change the branded EBOOT, so
        the game shows as needing an update on the PSP and the next sync carries them over."""
        touched = False
        for rec in list(self._games.values()):
            if rec.system != "pico8" or rec.files_state == "none":
                continue
            gdir = self.game_dir(rec.id)
            try:
                bad_icon = rec.sys.placeholder_image(gdir, rec.icon_source)
                bad_bg = rec.sys.placeholder_image(gdir, rec.background_source)
                if not (bad_icon or bad_bg):
                    continue
                touched = True
                cover = next((p for p in (self.entry_dir(rec.id) / n for n in ("cover.png", "cover.jpg")) if p.is_file()), None)
                if cover is not None:
                    if bad_icon:
                        images.make_icon0(rec.sys.load_cover(cover)).save(self.icon0_path(rec.id))
                        rec.icon_source, rec.icon_box = str(cover), None
                    if bad_bg:
                        images.make_pic1(rec.sys.load_cover(cover)).save(self.pic1_path(rec.id))
                        rec.background_source = str(cover)
                    continue
                if bad_icon:
                    images.text_card(rec.title, images.ICON0_SIZE).save(self.icon0_path(rec.id))
                    rec.icon_source, rec.icon_box = "", None
                if bad_bg:
                    images.text_card(rec.title, images.PIC1_SIZE).save(self.pic1_path(rec.id))
                    rec.background_source = ""
                if rec.itch_url:
                    rec.cover_pending = True
            except (OSError, ValueError):
                continue
        if touched:
            try:
                self.save()
            except OSError:
                pass

    def save(self) -> None:
        with self._lock:
            data = {"version": 1, "games": [asdict(g) for g in self._games.values() if g.id not in self._staged]}
            f = self.root / LIBRARY_FILE
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            replace_retry(tmp, f)

    # ---- queries -----------------------------------------------------
    def games(self) -> list[GameRecord]:
        staged = self._staged
        return sorted((g for g in list(self._games.values()) if g.id not in staged), key=lambda g: g.title.lower())

    @contextmanager
    def staging(self):
        """Games this thread imports inside the block are temporary copies (Rebuild / Download again / Locate
        files import the game anew, then move the files into the existing game and drop the copy): ``get`` finds
        them, but ``games()`` (the library page, the PSP page's sync plan) and library.json never see them, so a
        plan made meanwhile neither offers the copy nor trips over it when it goes."""
        prev = getattr(self._staging, "on", False)
        self._staging.on = True
        try:
            yield
        finally:
            self._staging.on = prev

    def register(self, rec: GameRecord) -> None:
        """An importer adds its new record (staged when the import runs inside ``staging()``)."""
        with self._lock:
            if getattr(self._staging, "on", False):
                self._staged.add(rec.id)
            self._games[rec.id] = rec

    def is_staged(self, game_id: str) -> bool:
        return game_id in self._staged

    def drop_staged(self, game_id: str) -> None:
        """The temporary copy's record goes (its files were moved into the game it rebuilt)."""
        with self._lock:
            self._games.pop(game_id, None)
            self._staged.discard(game_id)

    def get(self, game_id: str) -> GameRecord:
        try:
            return self._games[game_id]
        except KeyError:
            raise PSPURPError("That game is no longer in the library.") from None

    def __contains__(self, game_id: str) -> bool:
        return game_id in self._games

    def __iter__(self) -> Iterator[GameRecord]:
        return iter(self.games())

    def entry_dir(self, game_id: str) -> Path:
        return self.root / "games" / game_id

    def game_dir(self, game_id: str) -> Path:
        return self.entry_dir(game_id) / "game"

    def icon0_path(self, game_id: str) -> Path:
        return self.entry_dir(game_id) / "icon0.png"

    def pic1_path(self, game_id: str) -> Path:
        return self.entry_dir(game_id) / "pic1.png"

    def saves_dir(self, game_id: str) -> Path:
        return self.entry_dir(game_id) / "saves"

    @property
    def tmp_dir(self) -> Path:
        d = self.root / "tmp"
        d.mkdir(exist_ok=True)
        return d

    # ---- adding ------------------------------------------------------
    def new_id(self) -> str:
        while True:
            gid = uuid.uuid4().hex[:12]
            if gid not in self._games and not self.entry_dir(gid).exists():
                return gid

    def unique_folders(self, title: str, exclude: str = "", alts=()) -> tuple[str, str]:
        """(per-game, launcher) folder names; ``alts`` (source name, game id) stand in for a title that gives no
        readable name (one letter, punctuation only, no Latin letters)."""
        others = [g for g in self._games.values() if g.id != exclude]
        a = names.dedupe(names.ascii_folder_name(title, alts=alts), [g.folder for g in others] + ["PSPURP", "EasyRPG"], 24)
        r = names.dedupe(names.readable_folder_name(title, alts=alts), [g.launcher_folder for g in others], 40)
        return a, r

    def _upgrade_folder_names(self) -> None:
        """Games imported with a meaningless folder name (a LÖVE game whose window title was "X") get a readable one;
        the next sync moves the game there, saves included."""
        changed = False
        for rec in self._games.values():
            if names.meaningful(rec.folder) and names.meaningful(rec.launcher_folder):
                continue
            a, r = self.unique_folders(rec.title, exclude=rec.id, alts=(names.source_word(rec.source), rec.id))
            if not names.meaningful(rec.folder):
                rec.folder, changed = a, True
            if not names.meaningful(rec.launcher_folder):
                rec.launcher_folder, changed = r, True
        if changed:
            try:
                self.save()
            except OSError:
                pass

    def add_record(self, rec: GameRecord) -> None:
        with self._lock:
            self._games[rec.id] = rec
            self.save()

    # ---- editing -----------------------------------------------------
    def file_index(self, game_id: str, refresh: bool = False) -> dict[str, list]:
        f = self.entry_dir(game_id) / "files.json"
        if not refresh and f.exists():
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                pass
        stats: dict = {}
        idx = index_dir(self.game_dir(game_id), stats=stats)
        self._write_index(game_id, idx, stats)
        return idx

    def _write_index(self, game_id: str, idx: dict, stats: dict) -> None:
        from . import originals
        f = self.entry_dir(game_id) / "files.json"
        f.write_text(json.dumps(idx), encoding="utf-8")
        originals.remember(self.entry_dir(game_id), stats)

    def update_index(self, game_id: str, changed: list[str], gone: list[str], stats: dict) -> bool:
        """files.json after the game's files changed outside the app (core/originals.py): hash ``changed`` again,
        drop ``gone``; the record follows like after :meth:`refresh`. True when the list changed."""
        gdir = self.game_dir(game_id)
        old = self.file_index(game_id)
        drop = set(gone)
        idx = {rel: v for rel, v in old.items() if rel not in drop}
        stats = dict(stats)
        for rel in changed:
            p = gdir / rel
            try:
                st = p.stat()
                idx[rel] = [st.st_size, file_sha256(p)]
                stats[rel] = [st.st_size, st.st_mtime_ns]     # as hashed: a change during hashing shows next time
            except OSError as e:
                if not there.missing(e):
                    raise                  # it is there: the list stays as it is (a sync removes what isn't listed)
                idx.pop(rel, None)
                stats.pop(rel, None)
        idx = dict(sorted(idx.items()))
        self._write_index(game_id, idx, stats)
        if idx == old:
            return False
        self._reindexed(self.get(game_id), idx)
        self.save()
        return True

    def refresh(self, game_id: str, rtp_configured: bool = False) -> GameRecord:
        """Re-hash files and rebuild the compatibility report (after edits or an RTP fill)."""
        rec = self.get(game_id)
        idx = self.file_index(game_id, refresh=True)
        self._reindexed(rec, idx)
        if rtp_configured:
            rec.needs_rtp = False
        self.save()
        return rec

    def _reindexed(self, rec: GameRecord, idx: dict) -> None:
        rec.content_hash = hash_index(idx)
        rec.size_bytes = sum(v[0] for v in idx.values())
        rec.report = rec.sys.report(self.game_dir(rec.id), rec.rom).to_dict()
        rec.player = rec.sys.player_for(self.game_dir(rec.id), rec)

    def set_title(self, game_id: str, title: str) -> GameRecord:
        """Change the title shown on the PSP. Folder names stay the same (keeps saves where they are)."""
        title = title.strip()
        if not title:
            raise PSPURPError("The title can't be empty.")
        rec = self.get(game_id)
        rec.title = title
        rec.title_auto = False
        if not rec.icon_source and not self._title_screen(rec):
            self._write_generated_images(rec)
        self.save()
        return rec

    def set_psp_sync(self, game_id: str, on: bool) -> None:
        """``False`` keeps the game on the PC only: syncs leave it off the PSP unless ticked for that one sync."""
        self.get(game_id).psp_sync = bool(on)
        self.save()

    def set_numbers(self, game_id: str, numbers: str) -> GameRecord:
        """LÖVE: "" (automatic: the code check decides), "precise" (double numbers, slower) or "fast"; picks the
        player again (a sync then moves the game to it)."""
        if numbers not in ("", "precise", "fast"):
            raise ValueError(numbers)
        rec = self.get(game_id)
        rec.numbers = numbers
        rec.player = rec.sys.player_for(self.game_dir(game_id), rec)
        self.save()
        return rec

    def set_notes(self, game_id: str, notes: str) -> None:
        self.get(game_id).notes = notes
        self.save()

    def _title_screen(self, rec: GameRecord) -> Optional[Path]:
        return rec.sys.title_screen(self.game_dir(rec.id), rec.title_name)

    def pickable_images(self, game_id: str) -> list[Path]:
        """Pictures of the game the user can cut an icon from (title screens / covers first)."""
        rec = self.get(game_id)
        return rec.sys.pickable_images(self.game_dir(game_id))

    def load_cover(self, game_id: str, source: str | Path):
        """PIL image for the crop UI: the system may pick the meaningful part (e.g. a PICO-8 cart's label)."""
        rec = self.get(game_id)
        return rec.sys.load_cover(self._resolve_image(game_id, source))

    def _write_generated_images(self, rec: GameRecord) -> None:
        images.text_card(rec.title, images.ICON0_SIZE).save(self.icon0_path(rec.id))
        images.text_card(rec.title, images.PIC1_SIZE).save(self.pic1_path(rec.id))

    def make_default_images(self, game_id: str) -> None:
        """ICON0 + PIC1 from the title screen (or a plain title card when there is none)."""
        rec = self.get(game_id)
        ts = self._title_screen(rec)
        if ts is not None:
            try:
                img = rec.sys.load_cover(ts)
                if images.is_flat(img):
                    raise ValueError("a blank picture")     # the title card says more
                images.make_icon0(img).save(self.icon0_path(rec.id))
                images.make_pic1(img).save(self.pic1_path(rec.id))
                rec.icon_source = rec.background_source = str(ts.relative_to(self.game_dir(rec.id)).as_posix())
                rec.icon_box = None
                return
            except (OSError, ValueError):
                pass
        rec.icon_source = rec.background_source = ""
        self._write_generated_images(rec)

    def _resolve_image(self, game_id: str, source: str | Path) -> Path:
        p = Path(source)
        if not p.is_absolute():
            p = self.game_dir(game_id) / p
        return p

    def set_icon(self, game_id: str, source: str | Path, box: Optional[images.Box] = None) -> None:
        """Cut the XMB icon from a picture (game-relative path or any file) with an optional crop box."""
        rec = self.get(game_id)
        p = self._resolve_image(game_id, source)
        try:
            img = rec.sys.load_cover(p)
        except (OSError, ValueError) as e:
            raise PSPURPError("That picture can't be opened.") from e
        images.make_icon0(img, box).save(self.icon0_path(game_id))
        rec.icon_source = str(source)
        rec.icon_box = list(box) if box else None
        self.save()

    def set_background(self, game_id: str, source: str | Path) -> None:
        rec = self.get(game_id)
        try:
            img = rec.sys.load_cover(self._resolve_image(game_id, source))
        except (OSError, ValueError) as e:
            raise PSPURPError("That picture can't be opened.") from e
        images.make_pic1(img).save(self.pic1_path(game_id))
        rec.background_source = str(source)
        self.save()

    # ---- EBOOT -------------------------------------------------------
    def engine_for(self, game_id: str, engine: Optional[Path] = None) -> Path:
        """The player EBOOT a game is branded from: the RPG Maker engine (``engine`` or the one in use), or the
        system's bundled player (GBA loader, PICO-8, Bitsy, LÖVE)."""
        rec = self.get(game_id)
        if rec.system == "rpgmaker":
            return Path(engine or paths.engine_eboot())
        return rec.sys.game_engine(self.game_dir(game_id))

    def branding_hash(self, game_id: str, engine: Optional[Path] = None) -> str:
        rec = self.get(game_id)
        h = hashlib.sha256()
        h.update(rec.title.encode())
        h.update(rec.disc_id.encode())
        for p in (self.icon0_path(game_id), self.pic1_path(game_id)):
            h.update(p.read_bytes() if p.exists() else b"")
        h.update(pbp.engine_version(self.engine_for(game_id, engine)).encode())
        return h.hexdigest()[:16]

    def eboot_path(self, game_id: str, engine: Optional[Path] = None) -> Path:
        """Branded EBOOT for the game's own XMB icon (built on demand, cached)."""
        rec = self.get(game_id)
        engine = self.engine_for(game_id, engine)
        out = self.entry_dir(game_id) / "EBOOT.PBP"
        stamp = self.entry_dir(game_id) / "EBOOT.stamp"
        bh = self.branding_hash(game_id, engine)
        if out.exists() and stamp.exists() and stamp.read_text() == bh:
            return out
        icon = self.icon0_path(game_id)
        pic = self.pic1_path(game_id)
        data = rec.sys.brand(rec.title, rec.disc_id or pbp.disc_id_for(rec.id),
                             icon.read_bytes() if icon.exists() else None,
                             pic.read_bytes() if pic.exists() else None, engine)
        tmp = out.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, out)
        stamp.write_text(bh)
        return out

    # ---- removal / moving --------------------------------------------
    def remove(self, game_id: str) -> None:
        """Delete a game (and its save backups) from the library. The memory stick is not touched."""
        with self._lock:
            self.get(game_id)
            rmtree_force(self.entry_dir(game_id))
            del self._games[game_id]
            self._staged.discard(game_id)
            self.save()

    def move_to(self, new_root: Path, progress: Optional[ProgressFn] = None,
                cancel: Optional[CancelToken] = None) -> "Library":
        """Move the whole library to another folder. Returns the library at its new place."""
        def on_disk(p: Path) -> int:             # the card mirror's placeholders are big in size only
            st = p.stat()
            return min(st.st_size, st.st_blocks * 512) if hasattr(st, "st_blocks") else st.st_size
        from . import swap_journal
        new_root = Path(new_root)
        rep = Reporter(progress)
        swap_journal.recover(self.root)
        if any((self.root / "tmp").glob(f"{swap_journal.INSIDE}*/{swap_journal.JOURNAL}")):
            raise PSPURPError("Files of a game are still being put in place. Start PSPURP again, then move the library.")
        if new_root.resolve() == self.root.resolve():
            return self
        if new_root.exists() and any(new_root.iterdir()):
            raise PSPURPError("Please pick an empty folder for the library.")
        try:
            new_root.resolve().relative_to(self.root.resolve())
            raise PSPURPError("The new library folder can't be inside the current one.")
        except ValueError:
            pass
        from . import originals_store
        with originals_store.library_lock(self.root, cancel, 60):
            self._move_files(new_root, on_disk, rep, cancel)
        if not (self.root / LIBRARY_FILE).exists():      # (else these are two libraries now)
            originals_store.moved_library(self.root, new_root)
        return Library(new_root)

    def _move_files(self, new_root: Path, on_disk, rep: Reporter, cancel: Optional[CancelToken]) -> None:
        from .shadow import copy_file
        files = [p for p in there.files(self.root) if "tmp" not in p.relative_to(self.root).parts[:1]]
        total = sum(on_disk(p) for p in files) or 1
        done = 0
        new_root.mkdir(parents=True, exist_ok=True)
        try:
            for p in files:
                check(cancel)
                dst = new_root / p.relative_to(self.root)
                dst.parent.mkdir(parents=True, exist_ok=True)
                copy_file(p, dst)
                done += on_disk(p)
                rep(min(1.0, done / total), "Moving the library…")
        except BaseException:
            shutil.rmtree(new_root, ignore_errors=True)
            raise
        # remove only what was moved: the old folder may hold other things of the user's
        for p in files:
            try:
                p.unlink()
            except OSError:
                pass
        shutil.rmtree(self.root / "tmp", ignore_errors=True)
        for d in sorted((d for d in self.root.rglob("*") if d.is_dir()), key=lambda d: len(d.parts), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass
        try:
            self.root.rmdir()
        except OSError:
            pass
