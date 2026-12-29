"""Free up space on PC: keep a game in the library without (all of) its files, and get the files back later.

``GameRecord.files_state``:

* ``full``      the game's files are here (``games/<id>/game`` + any ``card/`` copies made for the PSP);
* ``psp_only``  only the PSP version is kept: the card copies (AGS libraries packed for the PSP, LÖVE pictures
                stored smaller) took the place of the originals in ``game/`` and ``card/`` is gone. The game still
                syncs (from this copy); it can't be converted again until the original files come back;
* ``none``      no game files: the record, cover, saves, notes, controls, translations and run logs stay. A copy on
                the memory stick is never removed or updated, nothing is copied there, saves still sync both ways.

Before files are removed, the file index of the original game (``origin-files.json``, size + SHA-256 per file) and
its checksum are kept in the entry, so files coming back (download again, copy back from the PSP, a folder the user
picks) can be checked against them.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import game_fixes, originals_store, renpy_old_paks, there
from .errors import Cancelled, PSPURPError
from .shadow import placeholder_info
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library, file_sha256, hash_index, index_dir, now_iso, rmtree_force

FULL, PSP_ONLY, NONE = "full", "psp_only", "none"
STATE_CHIP = {PSP_ONLY: "PSP version only", NONE: "Not on PC"}
ORIGIN_INDEX = "origin-files.json"      # in the entry: the original game's file index {rel: [size, sha256]}
EBOOT_CACHE = ("EBOOT.PBP", "EBOOT.stamp")
CARD_COPY_SYSTEMS = ("ags", "love")      # systems whose PSP version can differ from the library files
KEPT_LANGUAGE = "language-backup"        # in the entry: the game's Language folder (translations) while its files are away
KEPT_INCOMPLETE = "incomplete-from-psp"  # in the entry: the real files of a game that came in with PSP placeholders

NEEDS_FILES_TIP = {
    PSP_ONLY: "Only the PSP version of this game is on this PC. Get the game files back first "
              "(right-click the game › Get the game files back…).",
    NONE: "This game's files aren't on this PC. Get them back first (right-click the game › Get the game files back…).",
}


def state_of(rec: GameRecord) -> str:
    return getattr(rec, "files_state", FULL) or FULL


SPACE_PARTS = (("game", "game files"), ("psp", "PSP version"), ("saves", "save backups"), ("other", "pictures and logs"))


def entry_space(entry: Path) -> dict[str, int]:
    """Bytes a library entry uses on this PC, by part (SPACE_PARTS keys): ``game`` (game/), ``psp`` (the PSP
    version: card/ and the cached EBOOT), ``saves`` (saves/), ``other`` (covers, run logs, indexes, …). Files that
    vanish or can't be read while it counts are skipped; a missing entry is all zeros."""
    out = dict.fromkeys((k for k, _ in SPACE_PARTS), 0)

    def tree(p: Path) -> int:
        total, todo = 0, [p]
        while todo:
            try:
                with os.scandir(todo.pop()) as it:
                    for e in it:
                        try:
                            if e.is_dir(follow_symlinks=False):
                                todo.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                total += e.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    try:
        items = list(os.scandir(entry))
    except OSError:
        return out
    for e in items:
        try:
            size = tree(Path(e.path)) if e.is_dir(follow_symlinks=False) else e.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        part = {"game": "game", "card": "psp", "saves": "saves"}.get(e.name)
        if part is None:
            part = "psp" if e.name in EBOOT_CACHE else "other"
        out[part] += size
    return out


def needs_files_tip(rec: GameRecord) -> str:
    """Tooltip for an action that needs the original files, or "" when they are here."""
    return NEEDS_FILES_TIP.get(state_of(rec), "")


def dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for n in files:
            try:
                total += os.lstat(os.path.join(root, n)).st_size
            except OSError:
                pass
    return total


def _file_size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


# ---- how much each level saves -------------------------------------------------------------------------------
@dataclass
class SpaceInfo:
    game_id: str
    title: str
    state: str
    on_pc: int               # bytes the game's files take now (game/ + card/ + the branded EBOOT cache)
    psp_only: int = 0        # bytes "Keep only the PSP version" frees (0: not offered, see psp_only_why)
    psp_only_why: str = ""
    none: int = 0            # bytes "Remove all files" frees


def space_info(lib: Library, game_id: str) -> SpaceInfo:
    rec = lib.get(game_id)
    entry, gdir = lib.entry_dir(game_id), lib.game_dir(game_id)
    g, c = dir_size(gdir), dir_size(entry / "card")
    e = sum(_file_size(entry / n) for n in EBOOT_CACHE)
    if getattr(rec, "system", "") == "godot":
        e += dir_size(entry / "source")         # the game as added: kept for reconverts
    st = state_of(rec)
    info = SpaceInfo(game_id, rec.title, st, g + c + e, none=(g + c + e) if st != NONE else 0)
    if st == NONE:
        info.psp_only_why = "The game's files aren't on this PC."
    elif st == PSP_ONLY:
        info.psp_only_why = "Only the PSP version is kept already."
    elif getattr(rec, "system", "") == "godot":
        info.psp_only = dir_size(entry / "source")
        if not info.psp_only:
            elsewhere = originals_store.away(entry)
            info.psp_only_why = (
                f"The game's original files are kept in {originals_store.place_of(elsewhere).dir}: they take no room "
                "on this PC." if elsewhere else
                "The game's original files aren't kept on this PC: only the PSP version is here.")
    else:
        try:
            cs = rec.sys.card_sources(gdir)
        except OSError:
            cs = {}
        if not cs:
            why = "This game's PSP version is its files as they are: there is no smaller copy to keep."
            if rec.system in CARD_COPY_SYSTEMS:
                try:
                    if rec.sys.card_copy_problem(gdir):
                        why = "The PSP version isn't made yet. Sync the game once (or wait a moment) and try again."
                except OSError:
                    pass
            info.psp_only_why = why
        else:
            replaced = sum(_file_size(gdir / rel) for rel in cs)
            info.psp_only = max(0, replaced + c - sum(v[1] for v in cs.values()))
            if info.psp_only <= 0:
                info.psp_only_why = "The PSP version is as big as the original files: nothing to save."
    return info


def library_usage(lib: Library) -> tuple[int, int]:
    """(bytes the library folder takes, free bytes on its disk)."""
    try:
        free = shutil.disk_usage(lib.root).free
    except OSError:
        free = 0
    return dir_size(lib.root), free


def _language_dir(gdir: Path) -> Optional[Path]:
    """None: the game has none. A read error raises: the translations in it would go with the game files."""
    return next((Path(gdir) / n for n in there.listdir(gdir) if n.lower() == "language"
                 and there.is_dir(Path(gdir) / n)), None)


def keep_language(gdir: Path, entry: Path) -> bool:
    """Translations live in the game's Language folder: kept in the entry while the game files are away."""
    lang = _language_dir(gdir)
    if lang is None:
        return False
    dst = Path(entry) / KEPT_LANGUAGE
    if dst.exists():
        rmtree_force(dst)
    shutil.copytree(lang, dst)
    return True


def put_back_language(entry: Path, gdir: Path) -> bool:
    """The kept Language folder goes back into game files that came back without one."""
    src = Path(entry) / KEPT_LANGUAGE
    if not src.is_dir() or not Path(gdir).is_dir():
        return False
    try:
        lang = _language_dir(gdir)
    except OSError:
        return False                    # (the kept one stays)
    if lang is None:
        shutil.copytree(src, Path(gdir) / "Language")
    rmtree_force(src)
    return True


# ---- freeing -------------------------------------------------------------------------------------------------
def _write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def origin_index(lib: Library, game_id: str) -> dict:
    """The original game's file index (kept when files were first removed), else the current one."""
    for name in (ORIGIN_INDEX, "files.json"):
        try:
            return json.loads((lib.entry_dir(game_id) / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {}


def remember_origin(lib: Library, rec: GameRecord) -> None:
    """Keep the file index + checksum of the game as it is now (the original), once, before files are removed."""
    f = lib.entry_dir(rec.id) / ORIGIN_INDEX
    if there.is_file(f):               # (a read error raises: the list of the original isn't replaced)
        return
    idx = lib.file_index(rec.id) if (lib.entry_dir(rec.id) / "files.json").is_file() \
        else lib.file_index(rec.id, refresh=True)
    _write_json(f, idx)
    rec.origin = dict(rec.origin or {})
    rec.origin.setdefault("content_hash", hash_index(idx))
    rec.origin.setdefault("files", len(idx))
    rec.origin.setdefault("bytes", sum(v[0] for v in idx.values()))
    rec.origin.setdefault("system", rec.system)
    if rec.itch_url:
        rec.origin.setdefault("itch_url", rec.itch_url)


def _drop_record(lib: Library, entry: Path) -> None:
    """The game's original isn't wanted any more (a zip in the owner's folder stays until he deletes it there)."""
    (entry / originals_store.RECORD).unlink(missing_ok=True)


def free_up(lib: Library, game_id: str, level: str, progress: Optional[ProgressFn] = None,
            cancel: Optional[CancelToken] = None) -> int:
    """Remove the game's files to ``level`` (PSP_ONLY or NONE). Returns the bytes freed."""
    rep = Reporter(progress)
    rec = lib.get(game_id)
    entry, gdir = lib.entry_dir(game_id), lib.game_dir(game_id)
    st = state_of(rec)
    kept = entry / "source" if getattr(rec, "system", "") == "godot" else None   # Godot: the game as added
    before = dir_size(gdir) + dir_size(entry / "card") + sum(_file_size(entry / n) for n in EBOOT_CACHE) + \
        (dir_size(kept) if kept is not None else 0)
    if level == PSP_ONLY and kept is not None:
        # the converted game is the PSP version: only the kept source goes (no reconverts from then on)
        if st == NONE:
            raise PSPURPError("This game's files aren't on this PC any more.")
        if originals_store.away(entry, sure=True):
            raise PSPURPError(f"The original files of “{rec.title}” are kept in another folder already: they take no "
                              "room on this PC.")
        check(cancel)
        remember_origin(lib, rec)
        rec.files_state = PSP_ONLY
        lib.save()
        rep(-1, f"Keeping the PSP version of “{rec.title}”…")
        _drop_record(lib, entry)         # (left by a cut-off move, next to source/)
        if kept.exists():
            rmtree_force(kept)
    elif level == PSP_ONLY:
        if st == NONE:
            raise PSPURPError("This game's files aren't on this PC any more.")
        if st == FULL:
            rep(-1, f"Checking the PSP version of “{rec.title}”…")
            rec.sys.prepare_card_copies(gdir, None, cancel)
            problem = rec.sys.card_copy_problem(gdir)
            if problem:
                raise PSPURPError(f"The PSP version of “{rec.title}” isn't ready: {problem}")
        cs = rec.sys.card_sources(gdir)
        if not cs and st == FULL:
            raise PSPURPError(f"“{rec.title}” has no separate PSP version to keep: its files go to the PSP as they are.")
        check(cancel)
        remember_origin(lib, rec)
        # the state first: an interrupted swap still syncs (moved files come from game/, the rest from card/)
        rec.files_state = PSP_ONLY
        lib.save()
        for i, (rel, (src, _size, _sha)) in enumerate(sorted(cs.items())):
            rep(i / max(1, len(cs)), f"Keeping the PSP version of “{rec.title}”…")
            dst = gdir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dst)
        rmtree_force(entry / "card") if (entry / "card").exists() else None
        lib.refresh(game_id)
    elif level == NONE:
        if st == NONE:
            return 0
        check(cancel)
        if st == FULL:
            remember_origin(lib, rec)
        rep(-1, f"Keeping what the saves of “{rec.title}” need…")
        note = rec.sys.files_note(entry, cancel)
        try:
            renpy_old_paks.write(entry, note)
            note = {}
        except OSError as e:
            if e.errno not in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
                raise                          # nothing removed yet
            renpy_old_paks.drop_cached(entry)  # a full disk: written once there is room
        keep_language(gdir, entry)             # (raises: nothing removed yet)
        rec.files_state = NONE
        lib.save()
        rep(-1, f"Removing the files of “{rec.title}”…")
        _drop_record(lib, entry)
        for name in ("game", "card") + (("source", "godot") if kept is not None else ()):
            if (entry / name).exists():
                rmtree_force(entry / name)
        for n in EBOOT_CACHE:
            (entry / n).unlink(missing_ok=True)
        renpy_old_paks.write(entry, note)
    else:
        raise ValueError(level)
    rec.origin = dict(rec.origin or {})
    rec.origin["freed_at"] = now_iso()
    lib.save()
    after = dir_size(gdir) + dir_size(entry / "card") + sum(_file_size(entry / n) for n in EBOOT_CACHE) + \
        (dir_size(kept) if kept is not None else 0)
    freed = max(0, before - after)
    rec.origin["freed_bytes"] = int(rec.origin.get("freed_bytes", 0)) + freed
    lib.save()
    rep(1.0, "Done.")
    return freed


# ---- repair: games that came in as shadow placeholders --------------------------------------------------------
def placeholder_files(lib: Library, game_id: str) -> list[Path]:
    """Files of a library game that are shadow placeholders (markers of files on the PSP, see ``shadow.py``) instead
    of the files: a game copied off the shadow card before its files were fetched. Any engine."""
    from .shadow import find_placeholders
    rec = lib.get(game_id)
    if state_of(rec) == NONE:
        return []
    entry = lib.entry_dir(game_id)
    return find_placeholders(lib.game_dir(game_id)) + find_placeholders(entry / "card")


def drop_incomplete(entry: Path) -> None:
    """The game's files came back complete: the kept partial copy (:data:`KEPT_INCOMPLETE`) isn't needed any more."""
    p = Path(entry) / KEPT_INCOMPLETE
    if p.exists():
        rmtree_force(p)


def mark_placeholder_games(lib: Library, progress: Optional[ProgressFn] = None,
                           cancel: Optional[CancelToken] = None) -> list[str]:
    """Every library game holding placeholders becomes "not on this PC" (``files_state`` none): it no longer counts
    as complete and is never copied to the PSP from these markers. Only the markers are deleted; its real files
    (``game/`` and ``card/``) are moved aside into the entry (:data:`KEPT_INCOMPLETE`, outside sync, in complete
    backups only), nothing else is lost, and they are dropped once the files come back ("Copy back from PSP",
    "Download again", "Locate files…"). The record, saves, cover, notes and controls stay. Returns the titles."""
    rep = Reporter(progress)
    games = list(lib.games())
    out: list[str] = []
    for i, rec in enumerate(games):
        check(cancel)
        rep(i / max(1, len(games)), "Checking the game files…")
        bad = placeholder_files(lib, rec.id)
        if not bad:
            continue
        entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)
        try:
            _language_dir(gdir)
        except OSError:
            continue                # its translations can't be read now: nothing changed, the next look repairs it
        rec.files_state = NONE      # the state first: an interrupted repair never leaves a "complete" game
        lib.save()
        for p in bad:
            p.unlink(missing_ok=True)
        keep_language(gdir, entry)  # its real translation files (markers are gone already)
        # one folder per repair (<entry>/incomplete-from-psp/<UTC time>/game, card): an earlier one is never overwritten
        aside = entry / KEPT_INCOMPLETE / now_iso().replace(":", "").replace("-", "")[:15]
        for name in ("game", "card"):
            if (entry / name).exists():
                aside.mkdir(parents=True, exist_ok=True)
                os.replace(entry / name, aside / name)
        for n in EBOOT_CACHE:
            (entry / n).unlink(missing_ok=True)
        rec.audio_failed = {}       # ffmpeg failed on the markers, not on the game's audio
        rec.origin = dict(rec.origin or {})
        rec.origin["placeholders_removed"] = len(bad)
        lib.save()
        out.append(rec.title)
    rep(1.0, "Done.")
    return out


def free_many(lib: Library, items: list[tuple[str, str]], progress: Optional[ProgressFn] = None,
              cancel: Optional[CancelToken] = None) -> tuple[int, dict[str, str]]:
    """Free several games ((game id, level) pairs). Returns (bytes freed, {title: problem})."""
    rep = Reporter(progress)
    freed, failed = 0, {}
    for i, (gid, level) in enumerate(items):
        check(cancel)
        try:
            title = lib.get(gid).title
            freed += free_up(lib, gid, level, rep.sub(i / max(1, len(items)), (i + 1) / max(1, len(items))), cancel)
        except (OSError, PSPURPError) as e:
            failed[lib.get(gid).title if gid in lib else gid] = str(e)
    return freed, failed


# ---- getting files back --------------------------------------------------------------------------------------
def compare_index(new: dict, orig: dict) -> str:
    """"exact" (same files), "similar" (most file names shared), "different", or "unknown" (nothing to compare)."""
    if not orig:
        return "unknown"
    if hash_index(new) == hash_index(orig):
        return "exact"
    a, b = {k.lower() for k in new}, {k.lower() for k in orig}
    return "similar" if len(a & b) / max(1, len(a | b)) >= 0.6 else "different"


def _adopt_import(lib: Library, game_id: str, new: GameRecord, cancel: Optional[CancelToken] = None) -> None:
    """Move the files of ``new`` (a just-imported copy) into the game ``game_id`` and drop the copy's record. Godot:
    also the game as added (source/, for reconverts) and what its conversion wrote (godot/), when the copy has them (one
    PSPURP converted before has no source: the kept one stays); the owner's options stay."""
    rec = lib.get(game_id)
    entry, nentry = lib.entry_dir(game_id), lib.entry_dir(new.id)
    from . import godot_convert, swap_journal
    with lib._lock:
        swap_journal.recover(lib.root)               # an earlier swap that couldn't be put back then
    note = rec.sys.files_note(entry, cancel)         # (not in the lock: it can take a minute)
    with lib._lock:
        renpy_old_paks.write(entry, note)            # (an error here: nothing changed yet)
        options = {}
        if rec.system == "godot":
            there.read_bytes(godot_convert.pc_dir(lib.game_dir(game_id)) / godot_convert.OPTIONS_FILE)   # (or raises)
            options = godot_convert.read_options(lib.game_dir(game_id))
        has_source = there.is_dir(nentry / "source")
        elsewhere = originals_store.read_record(entry, sure=True) if has_source else {}   # the original of the old files
        # the old folders go aside, the new ones in; the old are deleted once all is done. An error or a kill
        # before that: everything is put back (now, or when the library is opened next)
        journal = swap_journal.SwapJournal(lib.root, uuid.uuid4().hex[:8], inside=True)
        try:
            if elsewhere:
                journal.move(entry / originals_store.RECORD, journal.base / "old" / originals_store.RECORD)
            for name in ("game", "card") + (("source", "godot") if has_source else ()):
                for src, dst in ((entry / name, journal.base / "old" / name), (nentry / name, entry / name)):
                    if there.exists(src):
                        journal.move(src, dst)
            rate = options.pop("music_kbps", 0)     # often only what the old build was made with, no pick
            if any(options.values()):
                godot_convert.write_options(lib.game_dir(game_id), options)
            if rate not in (0, godot_convert.DEFAULT_MUSIC_KBPS) and has_source:
                godot_convert.write_options(lib.game_dir(game_id), {"music_kbps": rate})
            journal.commit()
        except BaseException:
            journal.close(remove=journal.undo())
            raise
        journal.close()
        game_fixes.adopt(entry, nentry)
        for n in EBOOT_CACHE:
            (entry / n).unlink(missing_ok=True)
        for f in ("rom", "report", "player", "audio_failed", "needs_rtp", "rtp_added", "full_package", "love_checked",
                  "ext_checked", "import_notes", "kind"):
            setattr(rec, f, getattr(new, f))
        if getattr(rec, "numbers", ""):   # the game's own setting picks its player (the copy had none)
            rec.player = rec.sys.player_for(lib.game_dir(game_id), rec)
        origin = dict(rec.origin or {})
        for k in ("filename", "size", "sha256", "upload_id", "version", "upload_size", "build_id", "download_key_id"):
            if k in (new.origin or {}):
                origin[k] = new.origin[k]
        rec.origin = origin
        rec.files_state = FULL
        lib.drop_staged(new.id)
        rmtree_force(nentry)
        lib.refresh(game_id)
        idx = lib.file_index(game_id)
        _write_json(entry / ORIGIN_INDEX, idx)       # these files are the original now
        rec.origin["content_hash"] = hash_index(idx)
        if put_back_language(entry, lib.game_dir(game_id)):
            lib.refresh(game_id)
        drop_incomplete(entry)
        lib.save()


def _drop_import(lib: Library, new: Optional[GameRecord]) -> None:
    if new is not None and new.id in lib:
        try:
            lib.remove(new.id)
        except (OSError, PSPURPError):
            pass


_VERSION = re.compile(r"(?<![^\W_])(v(ersion)?[ ._-]?\d+([._]\d+)*[a-z]?|\d+([._]\d+)+[a-z]?)(?![^\W_])", re.IGNORECASE)
_PLATFORM = re.compile(r"([\s._-]+(pc|win(dows)?|win32|win64|linux|mac(os)?|osx|x86|x64|x86_64|market|32bit|64bit))+$", re.IGNORECASE)


_ENDINGS = re.compile(r"(\.(zip|7z|rar|tar|tgz|gz|bz2|xz|exe|love|pck|p8|png|html?|apk|dmg|app|x86_64))+$", re.IGNORECASE)


def _name_key(name: str) -> str:
    """A game's name without its version and system ("Moon v1.2" = "Moon-1.0-pc" = "Moon"; a Ren'Py game without a name
    goes by its folder's); a bare number stays: "Moon 2" is another game."""
    left = _VERSION.sub(" ", _PLATFORM.sub("", name))
    return "".join(c for c in left.casefold() if c.isalnum()) or "".join(c for c in name.casefold() if c.isalnum())


# What engines and converters call a game nobody named (Godot: "New Game Project", or its folder, here always "source" or
# "project", "fixed" with a fix; LÖVE: "Untitled"; GameMaker: "Project1"), and downloads named after their system.
_NO_NAME = {"game", "newgame", "newgameproject", "newproject", "mygame", "project", "source", "fixed", "untitled", "love",
            "data", "index", "build", "web", "html", "html5", "pc", "win", "windows", "linux", "mac", "macos", "osx"}


def _tells_nothing(key: str) -> bool:
    return key.rstrip("0123456789") in _NO_NAME


def _check_picked(rec: GameRecord, old: Path, new: Path, path: Path) -> None:
    """The user picked ``path`` for a rebuild and it isn't the file the game came from: raises unless it is the same
    game by its own name, or, when one of them has none, by the file's name. The prepared files are no help: every
    converted game has the same few names."""
    was, now = _name_key(rec.sys.own_name(old)), _name_key(rec.sys.own_name(new))
    if was and now and not (_tells_nothing(was) or _tells_nothing(now)):
        if was == now:
            return
        raise PSPURPError(f"That's “{rec.sys.own_name(new)}”, not “{rec.title}”. Pick the download of “{rec.title}”, or add "
                          "the other one as a game of its own.")
    came = str((rec.origin or {}).get("filename") or Path(rec.source or "").name)
    a, b = (_name_key(_ENDINGS.sub("", n)) for n in (came, Path(path).name))
    if a and a == b and _tells_nothing(a):
        raise PSPURPError(f"PSPURP can't tell whether this is “{rec.title}”: neither the game nor the file says its name. "
                          "Pick the very file the game came from, or add this one as a game of its own.")
    if not a or a != b:
        raise PSPURPError(f"PSPURP can't tell whether this is “{rec.title}”: the file has another name than the one the "
                          "game came from" + (f" ({came})" if came else "") + ". Pick that one, or add this file as a "
                          "game of its own.")


def restore_from_path(lib: Library, game_id: str, path: Path, progress: Optional[ProgressFn] = None,
                      cancel: Optional[CancelToken] = None, rtp_dir: Optional[Path] = None,
                      accept_different: bool = False, picked: bool = False) -> str:
    """"Locate files…": a folder or archive with the game. Checked by its checksum (an archive the game came from)
    or by comparing the prepared files with the original's. ``picked``: the user chose the file for a rebuild, so
    other files than before are fine, another game isn't. Returns "exact" / "similar" / "unknown"."""
    from .importer import import_game
    rec = lib.get(game_id)
    path = Path(path)
    rep = Reporter(progress)
    how = ""
    want = (rec.origin or {}).get("sha256")
    if path.is_file() and want:
        rep(-1, "Checking the file…")
        if file_sha256(path) == want:
            how = "exact"
        elif not accept_different:
            raise PSPURPError("This isn't the file the game came from (its checksum is different). "
                              "Pick the original download, or the game's folder.")
    new = None
    try:
        with lib.staging(), game_fixes.instead_of(lib.entry_dir(game_id)), \
                renpy_old_paks.replacing(lib.entry_dir(game_id)):   # out of the library list and the PSP page's plan
            new = import_game(path, lib, rtp_dir=rtp_dir, progress=rep.sub(0.05, 0.95), cancel=cancel)
        if new.system != rec.system:
            raise PSPURPError(f"That's a {new.sys.long_label or new.sys.label} game, not a "
                              f"{rec.sys.long_label or rec.sys.label} one like “{rec.title}”.")
        if not how:
            how = compare_index(lib.file_index(new.id), origin_index(lib, game_id))
            if picked and how != "exact":
                _check_picked(rec, lib.game_dir(game_id), lib.game_dir(new.id), path)
            if how == "different" and not accept_different:
                raise PSPURPError(f"These files don't look like “{rec.title}”. Pick the folder or download the game "
                                  "came from.")
        _adopt_import(lib, game_id, new, cancel)
        new = None
    finally:
        _drop_import(lib, new)
    rep(1.0, "Done.")
    return how


def redownload(client, lib: Library, game_id: str, progress: Optional[ProgressFn] = None,
               cancel: Optional[CancelToken] = None, rtp_dir: Optional[Path] = None) -> str:
    """"Download again from itch": the same upload when it is still there, else the newest one. Returns a note for
    the user ("" when the same files came back)."""
    from . import itch
    rec = lib.get(game_id)
    if not rec.itch_url:
        raise PSPURPError(f"“{rec.title}” wasn't downloaded from itch.io.")
    itch_id = rec.itch_game_id or itch.resolve_game_id(rec.itch_url, client.http)
    key = (rec.origin or {}).get("download_key_id") or None    # a bought game: its files need the player's key
    ups = client.uploads(itch_id, key)
    want = (rec.origin or {}).get("upload_id")
    up = next((u for u in ups if want and u.id == want), None)
    note = ""
    if up is None:
        up = itch.preferred_upload(ups, system=rec.system)
        if up is None:
            raise PSPURPError(f"“{rec.title}” has no download on itch.io any more.")
        if want:
            note = f"“{rec.title}” changed on itch.io since you added it: its newest version was downloaded."
    else:
        was = (rec.origin or {}).get("version")
        now = up.updated_at or up.created_at
        if was and now and was != now:
            note = f"“{rec.title}” changed on itch.io since you added it: the newer version was downloaded."
    game = itch.ItchGame(url=rec.itch_url, title=rec.title, game_id=itch_id, download_key_id=key, owned=bool(key))
    new = None
    try:
        with lib.staging(), game_fixes.instead_of(lib.entry_dir(game_id)), \
                renpy_old_paks.replacing(lib.entry_dir(game_id)):   # out of the library list and the PSP page's plan
            new = itch.download_and_import(client, game, up, lib, rtp_dir=rtp_dir, progress=progress, cancel=cancel)
        if new.system != rec.system:
            raise PSPURPError(f"The download of “{rec.title}” is a different kind of game now ({new.sys.label}).")
        _adopt_import(lib, game_id, new, cancel)
        new = None
    finally:
        _drop_import(lib, new)
    return note


DOWNLOADING, UNPACKING, CONVERTING = "downloading", "unpacking", "converting"


def rebuild_phase(source: str, fraction: float) -> str:
    """Which step a rebuild is at, from its overall progress: itch.download_and_import spends 0..0.45 on the
    download, restore_from_path 0..0.05 on the checksum; import_game then opens / unpacks for its first 30 % and
    converts for the rest."""
    if source == "kept":
        return CONVERTING
    if source == "itch":
        start, span = 0.45, 0.55
        if fraction < start:
            return DOWNLOADING
    else:
        start, span = 0.05, 0.9
    return UNPACKING if fraction < start + 0.3 * span else CONVERTING


def _note_failed(gdir: Path, error: str) -> None:
    from . import godot_convert
    try:
        d = godot_convert.pc_dir(gdir)
        d.mkdir(parents=True, exist_ok=True)
        _write_json(d / "reconvert-failed.json", {"key": godot_convert.convert_key(gdir), "error": error})
    except OSError:
        pass


def rebuild(client, lib: Library, game_id: str, progress: Optional[ProgressFn] = None,
            cancel: Optional[CancelToken] = None, rtp_dir: Optional[Path] = None,
            path: Optional[Path] = None) -> str:
    """"Rebuild for the PSP": convert a game again with this app's converter (a Ren'Py game an older PSPURP
    converted). From ``path`` (the download the user picked), else from ``rec.source`` when that download is still on
    this PC, else downloaded again from its itch.io page (Discover's download + add pipeline). The game keeps its id,
    saves and settings; the next sync copies the new build. Returns a note for the user ("" = nothing to add)."""
    from .systems import base as R
    rec = lib.get(game_id)
    if path is not None:
        restore_from_path(lib, game_id, Path(path), progress, cancel, rtp_dir=rtp_dir, accept_different=True, picked=True)
        return ""
    where = R.rebuild_source(rec, lib.game_dir(game_id) if getattr(rec, "system", "") == "godot" else None)
    if where == "kept":     # Godot: converted again from the game as added (games/<id>/source), in place
        from . import godot_convert
        gdir = lib.game_dir(game_id)
        # asked for by hand: earlier failures count no more, also when this one fails (then it is tried again by itself)
        (godot_convert.pc_dir(gdir) / "reconvert-failed.json").unlink(missing_ok=True)
        away = bool(godot_convert.source_away(gdir))
        try:
            info = godot_convert.reconvert(gdir, progress, cancel)
        except (Cancelled, godot_convert.InstallError):
            raise
        except PSPURPError as e:
            gone = isinstance(e, originals_store.OriginalsError)
            if gone and e.kind != originals_store.GONE:
                raise                    # (a missing disk comes back; a zip deleted there doesn't)
            if gone and client is not None and getattr(rec, "itch_url", ""):
                return redownload(client, lib, game_id, progress, cancel, rtp_dir=rtp_dir)
            if away:                     # not one of the games to convert again any more, until the next converter
                _note_failed(gdir, str(e))
            raise
        lib.refresh(game_id)
        lib.save()
        return (f"{godot_convert.WARN_TITLE}: {godot_convert.warn_text(info)}" if info.get("verdict") == "warn"
                else "")
    if where == "file":
        restore_from_path(lib, game_id, Path(rec.source), progress, cancel, rtp_dir=rtp_dir, accept_different=True)
        return ""
    if where == "itch":
        if client is None:
            raise PSPURPError(f"Sign in to itch.io first (Settings › itch.io account) so PSPURP can download "
                              f"“{rec.title}” again and rebuild it.")
        return redownload(client, lib, game_id, progress, cancel, rtp_dir=rtp_dir)
    raise PSPURPError(f"“{rec.title}”: {R.NO_SOURCE}")


def card_copy(lib: Library, game_id: str, card_root: Optional[Path]):
    """The game's folder on the memory stick (sync.CardGame), or None."""
    if card_root is None:
        return None
    from . import sync
    try:
        cg = sync.locate_game(lib, game_id, Path(card_root))
    except OSError:
        return None
    return cg if (cg is not None and not getattr(cg, "removed", False)) else None


def restore_from_card(lib: Library, game_id: str, card_root: Path, progress: Optional[ProgressFn] = None,
                      cancel: Optional[CancelToken] = None) -> str:
    """"Copy back from PSP": the game's files on the card come back into the library. Exact for games that go to
    the card as they are (EasyRPG, PICO-8, TIC-80, Bitsy, ROMs); for AGS / LÖVE the PSP version comes back (state
    psp_only). Returns the new state."""
    from . import sync
    rep = Reporter(progress)
    rec = lib.get(game_id)
    if state_of(rec) != NONE:
        raise PSPURPError(f"“{rec.title}” already has its files on this PC.")
    cg = card_copy(lib, game_id, card_root)
    if cg is None:
        raise PSPURPError(f"“{rec.title}” isn't on this memory stick.")
    from . import card_names, names
    sysm = rec.sys
    srcs: dict[str, Path] = {}       # rel (the PSP's name) -> the file on the stick (its on-stick name)
    if cg.managed:
        files = {rel: v for rel, v in (cg.manifest.get("files") or {}).items()
                 if not sysm.is_card_extra(rel) and not sync.is_save(rel)}
    else:
        files = {}
        for p in sorted(there.files(cg.path)):    # (a folder that can't be read raises: no half a game)
            disk = p.relative_to(cg.path).as_posix()
            rel = names.psp_rel(disk) or disk     # a computer's own name ("café") is kept as it is
            if not sysm.is_card_extra(rel) and not sync.SAVE_RE.match(p.name):
                files[rel] = None
                srcs[rel] = p
    moved = sysm.card_moves(cg.path) if cg.managed else {}
    files.update({rel: (cg.manifest.get("files") or {}).get(at) for rel, at in moved.items()})
    if not files:
        raise PSPURPError(f"The copy of “{rec.title}” on the memory stick has no game files.")
    entry, gdir = lib.entry_dir(game_id), lib.game_dir(game_id)
    stage = entry / "game.restore"
    if stage.exists():
        rmtree_force(stage)
    total = sum((v[0] if v else 0) for v in files.values()) or 1
    done = 0
    try:
        for rel, v in sorted(files.items()):
            check(cancel)
            src = srcs.get(rel) or card_names.on_stick(cg.path, moved.get(rel, rel))
            if not src.is_file():
                raise PSPURPError(f"“{rel}” is missing from the copy on the memory stick.")
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            if placeholder_info(dst) is not None:
                raise PSPURPError(f"“{rel}” hasn't been copied from the PSP yet. Connect the PSP and try again.")
            if v and len(v) > 1 and v[1] and file_sha256(dst) != v[1]:
                raise PSPURPError(f"“{rel}” on the memory stick is damaged (its checksum is wrong).")
            done += v[0] if v else 0
            rep(done / total, f"Copying “{rec.title}” back from the PSP…")
        # LÖVE in the PSPURP layout: the shared wrapper files live with the player, not the game
        known = origin_index(lib, game_id)
        if rec.system == "love":
            from . import pspurp
            shared = pspurp.love_layout()[0]
            for rel in known:
                if not (stage / rel).exists() and rel in shared and rel != "EBOOT.PBP":
                    (stage / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(shared[rel], stage / rel)
        if gdir.exists():
            rmtree_force(gdir)
        os.replace(stage, gdir)
    except BaseException:
        if stage.exists():
            rmtree_force(stage)
        raise
    how = compare_index(index_dir(gdir), known)
    rec.files_state = FULL if (how == "exact" or rec.system not in CARD_COPY_SYSTEMS) else PSP_ONLY
    put_back_language(entry, gdir)
    drop_incomplete(entry)
    lib.save()
    lib.refresh(game_id)
    rep(1.0, "Done.")
    return rec.files_state
