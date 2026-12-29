"""Add-game pipeline: extract -> detect -> copy -> convert audio -> RTP fill -> report -> icons -> save."""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import extensions, archives, audio, detect, gm_program, names, pbp, rtp, rtp_install, systems
from .errors import ArchiveError, Cancelled, Declined, NoGameFoundError, PlaceholderError, PSPURPError, UnsupportedGameError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library, file_sha256, now_iso, rmtree_force
from .shadow import find_placeholders

# Windows-only extras left behind (from tools/stage.sh)
EXCLUDE_PATTERNS = ("*.exe.old", "playgame_*.exe", "*.r3proj", "*.lzh", "setup.*", "unlha32.*")
EXCLUDE_NAMES = {"harmony.dll", "[bonus wallpapers]", "[documents]", "thumbs.db", "desktop.ini", ".ds_store",
                 # left over when a game is added back from a PSP memory stick
                 "eboot.pbp", "pspurp.json", "easyrpg-player.log"}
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
    rels = [_safe_rel(p.relative_to(src)).as_posix() for p in files]
    taken = {r.lower() for r in rels}
    for i, (p, rel) in enumerate(zip(files, rels)):
        check(cancel)
        if i % 20 == 0:
            rep(i / max(len(files), 1), "Copying game files…")
        real = names.real_name(rel)      # stand-ins off a memory stick, unless the game has the real name as well
        if real != rel:
            if real.lower() in taken:
                real = rel
            taken.add(real.lower())
        t = dst / real
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, t)
    return saves


def refuse_placeholders(root: Path) -> None:
    """Raise :class:`PlaceholderError` when ``root`` (the source, or the game folder just written) holds shadow
    placeholders: files whose content is still only on the PSP (``shadow.py``). Every engine's import goes
    through this, so a game read from the shadow card without its files fetched never lands as markers."""
    found = find_placeholders(root)
    if not found:
        return
    base = Path(root) if Path(root).is_dir() else Path(root).parent
    try:
        example = found[0].relative_to(base).as_posix()
    except ValueError:
        example = found[0].name
    n = len(found)
    raise PlaceholderError(
        (f"{n} of this game's files haven't" if n > 1 else "One of this game's files hasn't") +
        f" been copied from the PSP yet (e.g. “{example}”), so it can't be added like this. Connect the PSP "
        "and try again: PSPURP fetches the files from the memory stick first.", found)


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


def _single_file(src: Path, work: Path) -> Optional[Path]:
    """A game that is one file (ROM, cart, Bitsy page, .love): a folder holding just it, so detection runs on a
    folder like for everything else. Archives and installers go through ``archives.extract`` instead."""
    low = src.name.lower()
    if not src.is_file():
        return None
    if low == "project.godot":
        return src.parent           # a Godot project picked by its project file: the project folder is the game
    from .systems import ags, godot
    ags_exe = low.endswith(".exe") and ags.has_appended_data(src)    # a Windows AGS game: the .exe is the game
    # a Godot export with its pack inside the program (Windows .exe, Linux .x86_64…): the file is the game
    gd_exe = not ags_exe and low.endswith(godot.EXE_EXTS) and godot.has_embedded_pck(src)
    if archives.sniff(src) is not None and not (ags_exe or gd_exe):
        return None
    if ags_exe or gd_exe or low.endswith(systems.single_file_extensions()) or low.endswith((".html", ".htm")):
        d = work / "x"
        d.mkdir(parents=True, exist_ok=True)
        t = d / names.safe_file_part(src.name)
        try:
            os.link(src, t)
        except OSError:
            shutil.copyfile(src, t)
        return d
    return None


def _locate(src: Path, work: Path, rep: Reporter, cancel: Optional[CancelToken]) -> systems.Detected:
    try:
        return _from_program(_locate_files(src, work, rep, cancel), src)
    except (NoGameFoundError, ArchiveError):
        # a GameMaker game that is one Windows program, or lies in one: asked last, it reads whole programs
        alone = src if src.is_file() and src.suffix.lower() == ".exe" else None
        found = gm_program.data_folder([alone] if alone else [src if src.is_dir() else work], work / "gm", rep, cancel, alone)
        if found is None and alone and work.is_dir():
            found = gm_program.data_folder([work], work / "gm", rep, cancel)      # the program was an installer
        if found is None:
            raise
        det = systems.detect(found[0])
        det.notes += found[1]
        det.extra["program"] = found[2]     # what a fix for this game names (game_fixes): it is not in the new folder
        return det


def _from_program(det: systems.Detected, exe: Path) -> systems.Detected:
    """7-Zip took the game out of `exe` (or a zip's own file): a fix may name that program too, not only its data.win."""
    if det.system == "gamemaker" and exe.is_file():
        det.extra.setdefault("program", exe)
    return det


def _locate_files(src: Path, work: Path, rep: Reporter, cancel: Optional[CancelToken]) -> systems.Detected:
    root = _single_file(src, work) or archives.extract(src, work / "x", rep.sub(0, 0.8), cancel)
    try:
        return systems.detect(root)
    except NoGameFoundError as e:
        first_error: PSPURPError = e
    # installer or archive inside the archive: unpack one more level (a LÖVE .exe is a game itself, not a wrapper)
    for i, inner in enumerate(archives.nested_archives(root)):
        check(cancel)
        if inner.suffix.lower() == ".exe" and (systems.LOVE.detect(inner.parent) is not None
                                               or systems.ags.has_appended_data(inner)):
            continue
        try:
            sub = archives.extract(inner, work / f"n{i}", rep.sub(0.8, 1.0), cancel)
            return _from_program(systems.detect(sub), inner)
        except UnsupportedGameError as e:
            first_error = e
        except (NoGameFoundError, ArchiveError):
            continue
    raise first_error


def _rtp_source(kind: str, manual: Optional[Path], auto_download: bool, rep: Reporter,
                cancel: Optional[CancelToken]) -> Optional[Path]:
    """Installed pack for the engine, else the user's own folder, else (if allowed) download the pack now.
    A failed download is not an error: the game is simply marked as needing RTP files."""
    src = rtp_install.rtp_dir_for(kind, manual)
    if src is None and auto_download:
        try:
            rtp_install.install_pack(rtp_install.pack_for(kind).key, rep, cancel)
        except Cancelled:
            raise
        except PSPURPError:
            return None
        src = rtp_install.rtp_dir_for(kind, manual)
    return src


Ask = Callable[[str, list[str], Optional[CancelToken]], bool]


def import_game(source: Path, library: Library, rtp_dir: Optional[Path] = None,
                progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
                auto_rtp: bool = False, ask: Optional[Ask] = None, ram_mb: Optional[int] = None) -> GameRecord:
    """Import a game folder or archive into the library. Raises PSPURPError with a plain message.

    ``ask(title, sentences, cancel)`` is called before the conversion of a game that will lack something or hardly fit the
    memory (``ram_mb``: of the user's PSP); False = Declined, nothing is added. Without it the game's page says so later.

    RTP files come from the installed pack for the game's engine (``rtp_install``), else from ``rtp_dir``
    (the folder the user picked); with ``auto_rtp`` the pack is downloaded during the import when the game
    needs it and nothing is installed yet."""
    source = Path(source)
    if not source.exists():
        raise PSPURPError("That file or folder doesn't exist any more.")
    refuse_placeholders(source)     # before anything reads them (ffmpeg on markers, detection)
    rep = Reporter(progress)
    origin = _origin_of(source)
    work = library.tmp_dir / ("import-" + uuid.uuid4().hex[:8])
    gid = library.new_id()
    entry = library.entry_dir(gid)
    work.mkdir(parents=True)
    try:
        rep(0.0, "Opening…")
        det = _locate(source, work, rep.sub(0.0, 0.3), cancel)
        check(cancel)

        if ask is not None and (told := systems.get(det.system).before_add(det, ram_mb)):
            rep(0.3, "Waiting for your answer…")
            if not ask(det.title or source.stem, told, cancel):
                raise Declined()
            check(cancel)

        entry.mkdir(parents=True)
        gdir = library.game_dir(gid)
        gdir.mkdir()
        if det.system != "rpgmaker":
            rec = _import_other(det, gid, gdir, library, source, work, rep, cancel)
            rec.origin = dict(origin)
            library.save()
            _detect_controls(library, rec)
            rep(1.0, f"“{rec.title}” is ready.")
            return rec
        found: detect.DetectedGame = det.extra["game"]
        saves = _copy_game(found.root, gdir, rep.sub(0.3, 0.45), cancel)
        refuse_placeholders(gdir)       # e.g. markers packed into an archive
        for s in saves:
            refuse_placeholders(s)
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
        kind = found.kind.value
        # the game says "full package"? Still check: many such games lean on RTP sounds/pictures
        needs_rtp = not found.full_package or bool(rtp.missing_rtp_files(gdir, kind))
        check(cancel)
        if needs_rtp:
            src = _rtp_source(kind, Path(rtp_dir) if rtp_dir else None, auto_rtp, rep.sub(0.8, 0.86), cancel)
            if src is not None:
                r = rtp.fill_rtp(gdir, src, rep.sub(0.86, 0.9), cancel, kind)
                rtp_added = r.copied
                needs_rtp = False
        check(cancel)

        rep(0.92, "Checking the game…")
        # 24/32-bit images (e.g. soft-edged overlays from the Steam RPG Maker 2003) need the engine's
        # extensions, or the PSP shows a grey checkerboard instead of them
        extensions.ensure_extensions(gdir)
        check(cancel)
        folder, lfolder = library.unique_folders(found.title, alts=(names.source_word(source.name), gid))
        taken = {g.disc_id for g in library.games()}
        disc = pbp.disc_id_for(gid)
        while disc in taken:
            disc = f"{pbp.DISC_PREFIX}{(int(disc[4:]) + 1) % 100000:05d}"
        rec = GameRecord(
            id=gid, title=found.title, folder=folder, launcher_folder=lfolder, kind=found.kind.value,
            source=source.name, added=now_iso(), disc_id=disc, full_package=found.full_package,
            needs_rtp=needs_rtp, title_name=found.title_name, audio_failed=dict(conv.failed),
            rtp_added=rtp_added, system="rpgmaker",
        )
        library.register(rec)  # registered before helpers that look it up
        library.make_default_images(gid)
        rep(0.96, "Almost done…")
        check(cancel)
        library.refresh(gid)
        check(cancel)
        rec.needs_rtp = needs_rtp
        rec.origin = dict(origin)
        library.save()
        _detect_controls(library, rec)
        rep(1.0, f"“{rec.title}” is ready.")
        return rec
    except BaseException as e:
        shutil.rmtree(entry, ignore_errors=True)
        if library._games.pop(gid, None) is not None:
            library._staged.discard(gid)
            library.save()
        if isinstance(e, (PSPURPError, Cancelled, KeyboardInterrupt)):
            raise
        if isinstance(e, OSError):
            raise PSPURPError(f"Something went wrong while reading or writing files: {e.strerror or e}") from e
        raise
    finally:
        rmtree_force(work)


def _origin_of(source: Path) -> dict:
    """What the game was imported from, with a checksum of the file (to check it if the files are ever brought back
    after "Free up space on PC": core/storage.py)."""
    out: dict = {"filename": source.name, "imported": now_iso()}
    if source.is_file():
        try:
            out["size"] = source.stat().st_size
            out["sha256"] = file_sha256(source)
        except OSError:
            pass
    return out


def _detect_controls(library: Library, rec: GameRecord) -> None:
    """Controls detection (buttons used, Auto mapping); never fails the import."""
    from .controls_detect import detect_at_import
    detect_at_import(library, rec)


def _unique_disc_id(library: Library, gid: str) -> str:
    taken = {g.disc_id for g in library.games()}
    disc = pbp.disc_id_for(gid)
    while disc in taken:
        disc = f"{pbp.DISC_PREFIX}{(int(disc[4:]) + 1) % 100000:05d}"
    return disc


def _import_other(det: systems.Detected, gid: str, gdir: Path, library: Library, source: Path, work: Path,
                  rep: Reporter, cancel: Optional[CancelToken]) -> GameRecord:
    """ROMs, PICO-8 carts, Bitsy pages, LÖVE games: the system prepares the game folder; no RTP, no audio
    conversion of ours (the system does what its player needs)."""
    sysm = systems.get(det.system)
    if source.is_dir() or archives.sniff(source) is not None:
        det.extra.setdefault("source_stem", source.stem if source.is_file() else source.name)
    try:
        prep = sysm.prepare(det, gdir, rep.sub(0.3, 0.9), cancel)
    except PSPURPError:
        raise
    except (OSError, ValueError, RuntimeError) as e:
        raise PSPURPError(f"This {sysm.long_label} game couldn't be prepared for the PSP: {e}") from e
    refuse_placeholders(gdir)
    rmtree_force(work)
    check(cancel)
    rep(0.92, "Checking the game…")
    folder, lfolder = library.unique_folders(prep.title, alts=(names.source_word(source.name), gid))
    rec = GameRecord(
        id=gid, title=prep.title, folder=folder, launcher_folder=lfolder, kind=sysm.long_label,
        source=source.name, added=now_iso(), disc_id=_unique_disc_id(library, gid), full_package=True,
        needs_rtp=False, audio_failed=dict(prep.audio_failed), system=sysm.id, rom=prep.rom,
        import_notes=[*det.notes, *prep.notes], ext_checked=True, title_auto=prep.title_auto,
    )
    library.register(rec)
    library.make_default_images(gid)
    rep(0.96, "Almost done…")
    check(cancel)
    library.refresh(gid)
    library.save()
    return rec


def _name_first_backup(library: Library, game_id: str, cg) -> None:
    """The saves that came along are this PSP's, not a PC copy's: their backup gets its card's name (save_origin) and
    the files their own dates (they tell which PSP played last)."""
    from . import card_names, card_times, save_origin
    whose, d = save_origin.tag_for(cg.card_root), library.saves_dir(game_id)
    try:
        stick = card_names.is_stick(cg.path)
        times = card_times.of_card(library, cg.card_root)
        when = {card_names.save_key(Path(sf.label).name, stick): times.utc(Path(sf.path).stat().st_mtime) for sf in cg.save_files()}
        for b in [x for x in d.iterdir() if x.name.endswith(save_origin.IMPORTED)] if d.is_dir() else []:
            for f in b.iterdir():
                if f.name.lower() in when:
                    os.utime(f, (when[f.name.lower()],) * 2)
            if whose:
                b.rename(d / save_origin.free_name(b.name.removesuffix(save_origin.IMPORTED), whose,
                                                   lambda n: (d / n).exists()))
    except OSError:
        pass                       # (it stays one whose PSP isn't known)


def import_from_card(cg, library: Library, progress: Optional[ProgressFn] = None,
                     cancel: Optional[CancelToken] = None) -> GameRecord:
    """Add a game found on a memory stick (a :class:`sync.CardGame`) to the library.

    Same pipeline as :func:`import_game` (EBOOT.PBP / pspurp.json are left out, files that are already
    PSP-safe stay as they are, saves become the first backup), then the EBOOT's title, ICON0 and PIC1
    become the record's title, icon and background. A copy that ran on the PSP needs no RTP.
    """
    rep = Reporter(progress)
    src = cg.path
    rom_path = getattr(cg, "rom_path", None)
    if getattr(cg, "system", "rpgmaker") != "rpgmaker" and rom_path is not None and not _inside(rom_path, cg.path):
        src = rom_path      # the cart lives elsewhere on the card (e.g. a shared PICO-8 roms folder)
    from . import card_names
    if card_names.is_stick(src) and card_names.has_fat_names(src):
        # a mounted stick holds "cafﾃｩ" for the PSP's "café" (names.fat_name): the library gets the PSP's names (#94)
        import tempfile
        (library.root / "tmp").mkdir(exist_ok=True)     # not /tmp (often RAM): a game can be large
        with tempfile.TemporaryDirectory(prefix="stick-", dir=library.root / "tmp") as tmp:
            staged = card_names.copy_psp_named(src, Path(tmp))
            rec = import_game(staged, library, None, rep.sub(0.0, 0.95), cancel)
    else:
        rec = import_game(src, library, None, rep.sub(0.0, 0.95), cancel)
    rec.source = "PSP memory stick"
    _name_first_backup(library, rec.id, cg)
    if (rec.controls or {}).get("auto") and cg.path.is_dir() and any(
            c.name.lower() == "controls.cfg" for c in cg.path.iterdir()):
        rec.controls = {}      # the card's own controls.cfg wins (two-way sync takes it in)
    rec.needs_rtp = False
    if cg.title.strip():
        rec.title = cg.title.strip()
        rec.title_auto = False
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


def _inside(p: Path, folder: Path) -> bool:
    try:
        return Path(p).resolve().is_relative_to(Path(folder).resolve())
    except OSError:
        return False


NO_RTP_MSG = ("No RPG Maker standard files (RTP) are available yet. Download them in Settings, or choose the "
              "folder of an RTP you installed yourself.")


def fill_rtp_for(library: Library, game_id: str, rtp_dir: Optional[Path] = None,
                 progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
                 auto_download: bool = False) -> GameRecord:
    """Run the RTP fill on a game already in the library. The installed pack for the game's engine is used
    first, then ``rtp_dir`` (the user's own folder); ``auto_download`` fetches the pack when neither exists."""
    rec = library.get(game_id)
    rep = Reporter(progress)
    src = _rtp_source(rec.kind, Path(rtp_dir) if rtp_dir else None, auto_download, rep.sub(0.0, 0.6), cancel)
    if src is None:
        raise PSPURPError(NO_RTP_MSG)
    r = rtp.fill_rtp(library.game_dir(game_id), src, rep.sub(0.6, 1.0), cancel, rec.kind)
    rec.rtp_added = sorted(set(rec.rtp_added) | set(r.copied))
    library.refresh(game_id, rtp_configured=True)
    return rec


def games_needing_rtp(library: Library, deep: bool = True) -> list[GameRecord]:
    """Games that still want RTP files: flagged ones, plus (``deep``) any game whose data references RTP
    files it doesn't have - found with the name table, so no RTP needs to be installed to know."""
    out = []
    for g in library.games():
        if g.needs_rtp:
            out.append(g)
        elif deep:
            try:
                if rtp.missing_rtp_files(library.game_dir(g.id), g.kind):
                    out.append(g)
            except OSError:
                continue
    return out


@dataclass
class FixResult:
    fixed: list[str] = field(default_factory=list)      # titles
    nothing_to_do: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # title -> plain message
    not_on_pc: list[str] = field(default_factory=list)    # titles whose files were PSP placeholders (now "not on PC")


def fix_all_rtp(library: Library, rtp_dir: Optional[Path] = None, auto_download: bool = False,
                progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None) -> FixResult:
    """"Fix all games": games (any engine) whose files are only shadow placeholders become "not on this PC"
    (:func:`storage.mark_placeholder_games`), then missing RTP files are added to every game that needs them."""
    from . import storage
    rep = Reporter(progress)
    res = FixResult()
    res.not_on_pc = storage.mark_placeholder_games(library, rep.sub(0.0, 0.05), cancel)
    rep = rep.sub(0.05, 1.0)
    rep(-1, "Checking which games need RPG Maker files…")
    games = [g for g in games_needing_rtp(library) if storage.state_of(g) != storage.NONE]
    n = max(len(games), 1)
    for i, g in enumerate(games):
        check(cancel)
        sub = rep.sub(i / n, (i + 1) / n)
        try:
            before = set(library.get(g.id).rtp_added)
            rec = fill_rtp_for(library, g.id, rtp_dir, sub, cancel, auto_download)
            (res.fixed if set(rec.rtp_added) - before else res.nothing_to_do).append(rec.title)
        except Cancelled:
            raise
        except PSPURPError as e:
            res.failed[g.title] = str(e)
    rep(1.0, "Done.")
    return res
