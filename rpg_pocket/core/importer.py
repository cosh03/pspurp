"""Add-game pipeline: extract -> detect -> copy -> convert audio -> RTP fill -> report -> icons -> save."""
from __future__ import annotations

import fnmatch
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import extensions, archives, audio, detect, names, pbp, rtp
from .errors import ArchiveError, Cancelled, NoGameFoundError, RPGPocketError, UnsupportedGameError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library, now_iso, rmtree_force

# Windows-only extras left behind (from tools/stage.sh)
EXCLUDE_PATTERNS = ("*.exe.old", "playgame_*.exe", "*.r3proj", "*.lzh", "setup.*", "unlha32.*")
EXCLUDE_NAMES = {"harmony.dll", "[bonus wallpapers]", "[documents]", "thumbs.db", "desktop.ini", ".ds_store",
                 # left over when a game is added back from a PSP memory stick
                 "eboot.pbp", "rpgpocket.json", "easyrpg-player.log"}
SAVE_RE = re.compile(r"^save\d+\.lsd$", re.IGNORECASE)


def _excluded(name: str) -> bool:
    n = name.lower()
    return n in EXCLUDE_NAMES or any(fnmatch.fnmatchcase(n, p) for p in EXCLUDE_PATTERNS)


def _safe_rel(rel: Path) -> Path:
    return Path(*(names.safe_file_part(p) for p in rel.parts))


def _copy_game(src: Path, dst: Path, rep: Reporter, cancel: Optional[CancelToken]) -> list[Path]:
    """Copy the game folder minus Windows extras. Saves found are returned (not copied into the game)."""
    files, saves = [], []
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if any(_excluded(part) for part in rel.parts):
            continue
        if p.is_file() and not p.is_symlink():
            if len(rel.parts) == 1 and SAVE_RE.match(p.name):
                saves.append(p)
            else:
                files.append(p)
    for i, p in enumerate(files):
        check(cancel)
        if i % 20 == 0:
            rep(i / max(len(files), 1), "Copying game files…")
        t = dst / _safe_rel(p.relative_to(src))
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, t)
    return saves


WEB_PLAYER_FILES = ("index.json", "index.html", "index.js", "index.wasm")   # EasyRPG web player (itch HTML5 builds)


def _drop_web_player_files(gdir: Path) -> None:
    """An EasyRPG web build keeps the game under ``games/default/`` (found as the root) with the player's
    ``index.json`` file cache beside RPG_RT.ldb; the wrapper above it is never copied. Remove the leftovers."""
    for name in WEB_PLAYER_FILES:
        p = gdir / name
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass


def _locate(src: Path, work: Path, rep: Reporter, cancel: Optional[CancelToken]) -> detect.DetectedGame:
    root = archives.extract(src, work / "x", rep.sub(0, 0.8), cancel)
    try:
        return detect.detect_game(root)
    except NoGameFoundError as e:
        first_error: RPGPocketError = e
    # installer or archive inside the archive: unpack one more level
    for i, inner in enumerate(archives.nested_archives(root)):
        check(cancel)
        try:
            sub = archives.extract(inner, work / f"n{i}", rep.sub(0.8, 1.0), cancel)
            return detect.detect_game(sub)
        except UnsupportedGameError as e:
            first_error = e
        except (NoGameFoundError, ArchiveError):
            continue
    raise first_error


def import_game(source: Path, library: Library, rtp_dir: Optional[Path] = None,
                progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None) -> GameRecord:
    """Import a game folder or archive into the library. Raises RPGPocketError with a plain message."""
    source = Path(source)
    if not source.exists():
        raise RPGPocketError("That file or folder doesn't exist any more.")
    rep = Reporter(progress)
    work = library.tmp_dir / ("import-" + uuid.uuid4().hex[:8])
    gid = library.new_id()
    entry = library.entry_dir(gid)
    work.mkdir(parents=True)
    try:
        rep(0.0, "Opening…")
        found = _locate(source, work, rep.sub(0.0, 0.3), cancel)
        check(cancel)

        entry.mkdir(parents=True)
        gdir = library.game_dir(gid)
        gdir.mkdir()
        saves = _copy_game(found.root, gdir, rep.sub(0.3, 0.45), cancel)
        _drop_web_player_files(gdir)
        if saves:  # keep PC saves as a first backup
            sd = library.saves_dir(gid) / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-imported")
            sd.mkdir(parents=True)
            for s in saves:
                shutil.copyfile(s, sd / s.name)
        rmtree_force(work)  # free space early

        conv = audio.convert_game_audio(gdir, rep.sub(0.45, 0.8), cancel)
        check(cancel)

        rtp_added: list[str] = []
        needs_rtp = not found.full_package
        if rtp_dir and Path(rtp_dir).is_dir():
            r = rtp.fill_rtp(gdir, Path(rtp_dir), rep.sub(0.8, 0.9), cancel)
            rtp_added = r.copied
            needs_rtp = False
        check(cancel)

        rep(0.92, "Checking the game…")
        # 24/32-bit images (e.g. soft-edged overlays from the Steam RPG Maker 2003) need the engine's
        # extensions, or the PSP shows a grey checkerboard instead of them
        extensions.ensure_extensions(gdir)
        check(cancel)
        folder, lfolder = library.unique_folders(found.title)
        taken = {g.disc_id for g in library.games()}
        disc = pbp.disc_id_for(gid)
        while disc in taken:
            disc = f"RPGP{(int(disc[4:]) + 1) % 100000:05d}"
        rec = GameRecord(
            id=gid, title=found.title, folder=folder, launcher_folder=lfolder, kind=found.kind.value,
            source=source.name, added=now_iso(), disc_id=disc, full_package=found.full_package,
            needs_rtp=needs_rtp, title_name=found.title_name, audio_failed=dict(conv.failed),
            rtp_added=rtp_added,
        )
        library._games[gid] = rec  # registered before helpers that look it up
        library.make_default_images(gid)
        rep(0.96, "Almost done…")
        check(cancel)
        library.refresh(gid)
        check(cancel)
        rec.needs_rtp = needs_rtp
        library.save()
        rep(1.0, f"“{rec.title}” is ready.")
        return rec
    except BaseException as e:
        shutil.rmtree(entry, ignore_errors=True)
        if library._games.pop(gid, None) is not None:
            library.save()
        if isinstance(e, (RPGPocketError, Cancelled, KeyboardInterrupt)):
            raise
        if isinstance(e, OSError):
            raise RPGPocketError(f"Something went wrong while reading or writing files: {e.strerror or e}") from e
        raise
    finally:
        rmtree_force(work)


def import_from_card(cg, library: Library, progress: Optional[ProgressFn] = None,
                     cancel: Optional[CancelToken] = None) -> GameRecord:
    """Add a game found on a memory stick (a :class:`sync.CardGame`) to the library.

    Same pipeline as :func:`import_game` (EBOOT.PBP / rpgpocket.json are left out, files that are already
    PSP-safe stay as they are, saves become the first backup), then the EBOOT's title, ICON0 and PIC1
    become the record's title, icon and background. A copy that ran on the PSP needs no RTP.
    """
    rep = Reporter(progress)
    rec = import_game(cg.path, library, None, rep.sub(0.0, 0.95), cancel)
    rec.source = "PSP memory stick"
    rec.needs_rtp = False
    if cg.title.strip():
        rec.title = cg.title.strip()
    wrote_icon = wrote_pic = False
    try:
        if cg.icon0_png:
            library.icon0_path(rec.id).write_bytes(cg.icon0_png)
            wrote_icon = True
        if cg.pic1_png:
            library.pic1_path(rec.id).write_bytes(cg.pic1_png)
            wrote_pic = True
    except OSError:
        pass
    if not (wrote_icon and wrote_pic) and not rec.icon_source:
        # title changed and no title screen to cut from: regenerate the plain title cards we don't have
        from . import images
        if not wrote_icon:
            images.text_card(rec.title, images.ICON0_SIZE).save(library.icon0_path(rec.id))
        if not wrote_pic:
            images.text_card(rec.title, images.PIC1_SIZE).save(library.pic1_path(rec.id))
    if wrote_icon:
        rec.icon_source, rec.icon_box = "EBOOT.PBP", None
    if wrote_pic:
        rec.background_source = "EBOOT.PBP"
    library.save()
    rep(1.0, f"“{rec.title}” was added to the library.")
    return rec


def fill_rtp_for(library: Library, game_id: str, rtp_dir: Path, progress: Optional[ProgressFn] = None,
                 cancel: Optional[CancelToken] = None) -> GameRecord:
    """Run the RTP fill on a game already in the library (e.g. after the user picks an RTP folder)."""
    if not rtp_dir or not Path(rtp_dir).is_dir():
        raise RPGPocketError("Please pick your RTP folder in Settings first.")
    r = rtp.fill_rtp(library.game_dir(game_id), Path(rtp_dir), progress, cancel)
    rec = library.get(game_id)
    rec.rtp_added = sorted(set(rec.rtp_added) | set(r.copied))
    library.refresh(game_id, rtp_configured=True)
    return rec
