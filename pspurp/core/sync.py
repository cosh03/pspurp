"""Memory-stick sync: status per game, sync planning and safe execution.

Rules: files are copied to a temporary name and renamed, then verified by size + SHA-256.
Saves (``Save*.lsd``) are never deleted or overwritten. Folders without our ``pspurp.json``
manifest are never touched.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional

from . import card as cardmod
from . import (card_times, detect, fat_space, gamecache, images, known_sha, me_music, names, originals, pbp, paths, plancache, runtimes, swap_journal,
               swap_journal, systems, pspurp)
from .errors import Cancelled, PSPURPError, SyncError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library, file_sha256, hash_index, now_iso
from .settings import Layout
from .version import APP_VERSION

MANIFEST = "pspurp.json"
APP_TAG = "PSPURP"                      # "app" in every manifest we write
SAVE_RE = re.compile(r"^save\d+\.lsd$", re.IGNORECASE)
PART_SUFFIX = ".pspurp-part"
SPACE_MARGIN = 1 << 20


def is_save(rel: str) -> bool:
    return bool(SAVE_RE.match(rel.rsplit("/", 1)[-1]))


class SyncState(str, Enum):
    SYNCED = "Synced"
    NOT_ON_PSP = "Not on PSP"
    OUTDATED = "Outdated"
    ONLY_ON_PSP = "Only on PSP"


@dataclass
class StagedFile:
    src: Path
    size: int
    sha: str


_SHA_CACHE: dict[tuple, str] = {}
log = logging.getLogger(__name__)


def fold_case(files: dict) -> tuple[dict, list[str]]:
    """The memory stick's FAT is case-insensitive: of paths that differ only in upper/lower case (a zip made on
    Linux can hold both ``Sound/Absorb1.wav`` and ``Sound/absorb1.wav``) only one can exist on the card. Writing
    both makes the second one fail ("already exists") or replace the first, and the check then reports one of
    them as missing or damaged at every sync. Keeps the first of each group in sorted order (stable from sync to
    sync); returns (kept files, dropped paths)."""
    seen: dict[str, str] = {}
    out, dropped = {}, []
    for rel in sorted(files):
        k = rel.lower()
        if k in seen:
            dropped.append(rel)
            continue
        seen[k] = rel
        out[rel] = files[rel]
    return (out, dropped) if dropped else (files, [])


def _cached_sha(p: Path) -> str:
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime_ns)
    if key not in _SHA_CACHE:
        _SHA_CACHE[key] = known_sha.lookup(p) or file_sha256(p)
    return _SHA_CACHE[key]


def game_layout(rec: GameRecord, layout: Layout) -> Layout:
    """The layout a game really uses: PICO-8 / Bitsy / LÖVE games are their own player, so they always get
    their own XMB icon (``PSP/GAME/<Folder>``), whatever the stick's layout."""
    return rec.sys.effective_layout(layout)


HALF_SWAPPED = ("some of its files on this PC couldn't be put back in place, another program has one open. Its copy on the "
                "PSP was left as it is. Close that program, then sync again.")


def _half_swapped(lib: Library, gid: str) -> bool:
    """The game's folder is a mix of two versions (a swap of its files that couldn't be undone), also after another try
    to put them back; when that worked, its file list follows."""
    if gid not in swap_journal.unfinished(lib.root):
        return False
    if gid in swap_journal.settle(lib.root):
        return True
    originals.check(lib, [gid])
    return False


def prepare_card_copies(lib: Library, game_ids: Optional[Iterable[str]] = None, progress=None, cancel=None) -> None:
    """Make the card copies games need and do not have yet (an AGS library packed for the PSP after a repack
    format change, a game imported before card copies existed). Run before planning a sync, and at start-up
    in the background."""
    recs = [lib.get(g) for g in game_ids] if game_ids is not None else list(lib.games())
    for i, rec in enumerate(recs):
        if cancel is not None:
            check(cancel)
        if rec.files_state != "full":   # only the card copy (or nothing) is left: no original to pack from
            continue
        gdir = lib.game_dir(rec.id)
        sub = None
        if progress is not None:
            sub = (lambda f, msg, i=i: progress((i + f) / max(1, len(recs)), msg))
        try:
            due = rec.sys.card_copies_due(gdir)
            rec.sys.prepare_card_copies(gdir, sub, cancel)
            if due:     # a Godot game converted again has other files now: its list (files.json) and hash follow, or
                originals.check(lib, [rec.id])      # the plan sends what was there before and the copy stops half-way
        except OSError:
            continue
        finally:
            gamecache.touched(lib, rec.id)    # it may have written card copies: planning walks the entry again


def card_copies_due(lib: Library, game_ids: Optional[Iterable[str]] = None) -> dict[str, str]:
    """{game id: what ``prepare_card_copies`` would do} for the games it would do slow work for (a Godot game
    converted again, AGS libraries packed): cheap, nothing is written. Same games as prepare_card_copies."""
    recs = [lib.get(g) for g in game_ids] if game_ids is not None else list(lib.games())
    out = {}
    for rec in recs:
        if rec.files_state != "full":
            continue
        try:
            why = rec.sys.card_copies_due(lib.game_dir(rec.id))
        except OSError:
            continue
        if why:
            out[rec.id] = why
    return out


def drop_unstorable(files: dict, sjis: bool = True) -> tuple[dict, list]:
    """Files whose names the PSP can't hold (names.psp_storable; ``sjis`` False: the game's engine only opens names
    as UTF-8): no PSP program could open them either, so they are left out instead of failing (and showing as
    missing or damaged) at every sync. Returns (kept, dropped)."""
    bad = sorted(rel for rel in files if not names.psp_storable(rel, sjis))
    return ({r: v for r, v in files.items() if r not in set(bad)} if bad else files), bad


def staged_files(lib: Library, game_id: str, layout: Layout, engine: Optional[Path] = None) -> dict[str, StagedFile]:
    """Exactly what goes into the game's folder on the card for this layout. Kept between plans while the game's
    library entry, record and player EBOOT are unchanged (gamecache)."""
    rec = lib.get(game_id)
    eng = lib.engine_for(game_id, engine)
    files = gamecache.cached(lib, rec, ("staged", layout.value, os.fspath(eng)),
                             lambda: _staged_files(lib, rec, layout, engine), extra=(eng,))
    return dict(files)


def _staged_files(lib: Library, rec: GameRecord, layout: Layout, engine: Optional[Path]) -> dict[str, StagedFile]:
    game_id = rec.id
    gdir = lib.game_dir(game_id)
    out = {rel: StagedFile(gdir / rel, v[0], v[1]) for rel, v in lib.file_index(game_id).items()}
    for rel, (p, size, sha) in rec.sys.card_sources(gdir).items():
        # e.g. an AGS library repacked for the PSP, LÖVE pictures stored smaller; a card-only file (LÖVE's
        # psp_imgsizes.lua) is added
        out[rel] = StagedFile(p, size, sha)
    gl = game_layout(rec, layout)
    if gl == Layout.PER_GAME:
        eb = lib.eboot_path(game_id, engine)
        out["EBOOT.PBP"] = StagedFile(eb, eb.stat().st_size, _cached_sha(eb))
        for rel, p in rec.sys.own_player_files(gdir).items():   # Godot: rt.pak next to the game's own EBOOT
            out[rel] = StagedFile(p, p.stat().st_size, _cached_sha(p))
        if rec.system == "rpgmaker" and me_music.used_by(gdir):
            # copied first: an older player on the card cannot play the new music if the sync is cut off after it
            out = {"EBOOT.PBP": out.pop("EBOOT.PBP"), **out}
        if pspurp.has_own_player(rec.system, gdir):      # the game's own player is that EBOOT + rt.pak here
            out = {rel: f for rel, f in out.items() if not rel.lower().startswith("player/")}
    elif gl == Layout.PSPURP:
        out = pspurp.game_files(rec.system, out)     # the shared player has the rest (LÖVE wrapper)
    out, bad = drop_unstorable(out, rec.system in names.SJIS_NAME_SYSTEMS)
    if bad:
        log.warning("%s: %d file name(s) the PSP can't store (characters its memory stick can't hold), left out: %s",
                    rec.title, len(bad), ", ".join(bad[:5]))
    out, dropped = fold_case(out)
    if dropped:
        log.info("%s: %d file(s) differ from another only in upper/lower case; the memory stick holds one of "
                 "each (left out: %s)", rec.title, len(dropped), ", ".join(dropped[:5]))
    return out


def build_hash(files: dict[str, StagedFile], layout: Layout, extra: str = "") -> str:
    idx = {r: [f.size, f.sha] for r, f in files.items()}
    if extra:
        idx["\0meta"] = [0, extra]
    return hash_index(idx)[:32] + "-" + layout.value


def game_build_hash(lib: Library, rec: GameRecord, files: dict[str, StagedFile], gl: Layout) -> str:
    """build_hash of a game; in the PSPURP layout its title and cover count too (they live in index.json)."""
    return build_hash(files, gl, pspurp.meta_hash(lib, rec) if gl == Layout.PSPURP else "")


def staged_build_hash(lib: Library, rec: GameRecord, layout: Layout, engine: Optional[Path] = None) -> str:
    """game_build_hash of :func:`staged_files` for this layout, kept between plans like them (gamecache)."""
    eng = lib.engine_for(rec.id, engine)
    gl = game_layout(rec, layout)
    return gamecache.cached(lib, rec, ("build", layout.value, os.fspath(eng)),
                            lambda: game_build_hash(lib, rec, staged_files(lib, rec.id, layout, engine), gl),
                            extra=(eng, *pspurp.cover_inputs(rec)))


def is_our_manifest(d) -> bool:
    return isinstance(d, dict) and d.get("app") == APP_TAG


# manifest file -> (its stat key, parsed manifest or None, results worked out from it): kept between plans while
# the file's size, times and inode stay (and it changed more than gamecache.RACY_NS before it was read)
_MANIFESTS: dict[str, tuple[tuple, Optional[dict], dict]] = {}
_MANIFESTS_MAX = 4096
_MANIFESTS_LOCK = threading.Lock()


def _manifest_entry(folder) -> Optional[tuple[tuple, Optional[dict], dict]]:
    f = os.path.join(folder, MANIFEST)
    try:
        st = os.stat(f)
    except (OSError, ValueError):
        return None
    key = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
    with _MANIFESTS_LOCK:
        hit = _MANIFESTS.get(f)
    if hit is not None and hit[0] == key:
        return hit
    try:
        with open(f, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    entry = (key, d if is_our_manifest(d) else None, {})
    # read after the stat: a change in between shows as another key next time
    if time.time_ns() - max(st.st_mtime_ns, st.st_ctime_ns) > gamecache.RACY_NS:
        with _MANIFESTS_LOCK:
            if len(_MANIFESTS) >= _MANIFESTS_MAX:
                _MANIFESTS.clear()
            _MANIFESTS[f] = entry
    return entry


def read_manifest(folder: Path) -> Optional[dict]:
    """Our manifest of a folder (``pspurp.json``), else None. The dict is shared (once per pass, and between
    passes while the file is unchanged): callers never change it."""
    e = plancache.memo(("manifest", os.fspath(folder)), lambda: _manifest_entry(folder))
    return None if e is None else e[1]


def _manifest_derived(folder, m: dict, what: str, fn):
    """``fn()`` remembered with the manifest ``m`` of ``folder`` (``what`` names it) while that file is unchanged."""
    e = plancache.memo(("manifest", os.fspath(folder)), lambda: _manifest_entry(folder))
    if e is None or e[1] is not m:
        return fn()
    v = e[2].get(what)
    if v is None:
        v = e[2][what] = fn()
    return v


def write_manifest(folder: Path, data: dict) -> None:
    f = Path(folder) / MANIFEST
    tmp = f.with_name(f.name + PART_SUFFIX)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, f)


@dataclass
class CardGame:
    """A game folder on the card: one PSPURP put there (has our manifest) or a hand-copied one."""
    game_id: str                    # library id (manifest, or matched for a hand-copied game); "" if unknown
    title: str
    path: Path
    manifest: dict                  # {} for a hand-copied game
    in_pspurp: bool = False          # sits under PSP/GAME/PSPURP/games/
    has_eboot: bool = False
    icon0_png: bytes = b""          # ICON0 from the folder's own EBOOT (hand-copied games)
    pic1_png: bytes = b""
    ldb_sha: str = ""               # content fingerprint: SHA-256 of RPG_RT.ldb / the ROM / game.bitsy (hand copies)
    size_bytes: int = 0             # hand-copied games: game files without EBOOT and saves
    system: str = "rpgmaker"        # game system id (systems.get)
    rom: str = ""                   # main file inside the folder (ROM / cart), from the manifest or launch file
    rom_path: Optional[Path] = None   # the main file's real place (a hand-installed cart may live elsewhere)
    card_root: Optional[Path] = None

    @property
    def managed(self) -> bool:
        return bool(self.manifest)

    @property
    def sys(self):
        return systems.get(self.system)

    def save_files(self) -> list:
        """:class:`systems.SaveFile` list: saves of this game, wherever its system keeps them."""
        try:
            return self.sys.save_files(self.path, self.card_root, self.rom)
        except OSError:
            return []

    def save_target(self, label: str) -> Path:
        return self.sys.save_target(self.path, self.card_root, self.rom, label)

    @property
    def layout(self) -> Layout:
        if not self.managed:
            return Layout.PSPURP if self.in_pspurp else Layout.PER_GAME
        try:
            return Layout(self.manifest.get("layout", "per-game"))
        except ValueError:
            return Layout.PER_GAME

    @property
    def removed(self) -> bool:
        return bool(self.manifest.get("removed"))

    def saves(self) -> list[Path]:
        return [sf.path for sf in self.save_files()]


def _game_dirs(card_root: Path) -> list[tuple[Path, bool]]:
    """(folder, in_pspurp) for PSP/GAME/* and PSP/GAME/PSPURP/games/*."""
    return list(plancache.memo(("game_dirs", str(card_root)), lambda: _list_game_dirs(card_root)))


def _list_game_dirs(card_root: Path) -> list[tuple[Path, bool]]:
    groot = cardmod.game_root(card_root)
    if not groot.is_dir():
        return []
    from .cardfs import is_staging      # an install's staging / moved-aside folder (a cut-off link install) isn't a game
    try:
        dirs = [(d, False) for d in groot.iterdir() if d.is_dir() and not is_staging(d.name)]
    except OSError:
        return []
    tgames = pspurp.games_dir(card_root)
    if tgames.is_dir():
        try:
            dirs += [(d, True) for d in tgames.iterdir() if d.is_dir() and not is_staging(d.name)]
        except OSError:
            pass
    return sorted(dirs, key=lambda t: (t[1], t[0].name.lower()))


def _managed(m: dict, d: Path, card_root: Path, in_pspurp: bool = False) -> Optional[CardGame]:
    """CardGame for one of our manifests (any system); None for the launcher / runtime folders."""
    sysm = systems.by_manifest_kind(m.get("kind", "game"))
    if sysm is None or not m.get("game_id"):
        return None
    rom = m.get("rom", "")
    cg = CardGame(m["game_id"], m.get("title", d.name), d, m, in_pspurp=in_pspurp,
                  has_eboot=plancache.file_size(d / "EBOOT.PBP") is not None, system=m.get("system", sysm.id),
                  rom=rom, rom_path=(d / rom) if rom else None, card_root=Path(card_root))
    if in_pspurp:   # no EBOOT of its own: the launcher's cover stands in for its icon
        cover = pspurp.card_dir(card_root) / pspurp.COVERS_REL / f"{d.name.lower()}.png"
        cg.icon0_png = plancache.memo(("bytes", str(cover)), lambda: _read_or_empty(cover))
    return cg


def _read_or_empty(p: Path) -> bytes:
    try:
        return p.read_bytes()
    except OSError:
        return b""


def scan_card(card_root: Path) -> list[CardGame]:
    """Every game folder on the card that has our manifest (both layouts, every system)."""
    out: list[CardGame] = []
    for d, in_pspurp in _game_dirs(card_root):
        m = read_manifest(d)
        if m:
            cg = _managed(m, d, card_root, in_pspurp)
            if cg is not None:
                out.append(cg)
    return out


_DUP_SUFFIX = re.compile(r"^(.+)-(\d+)$")


def pspurp_orphans(lib: Library, card_root: Path) -> dict[str, list[Path]]:
    """{library id: folders} in PSP/GAME/PSPURP/games that lost our manifest (a file-system repair emptied it and the
    card check deleted it). Only PSPURP writes there, naming each folder after the library id ("-2"… for a
    second copy), so the name tells the game. The plain-id folder comes first."""
    ids = {pspurp.card_id(r.id): r.id for r in lib.games()}
    out: dict[str, list[Path]] = {}
    for d, in_pspurp in _game_dirs(card_root):
        if not in_pspurp or read_manifest(d) is not None:
            continue
        name = d.name.lower()
        m = _DUP_SUFFIX.match(name)
        gid = ids.get(name) or (ids.get(m.group(1)) if m else None)
        if gid:
            out.setdefault(gid, []).append(d)
    for dirs in out.values():
        dirs.sort(key=lambda d: (len(d.name), d.name.lower()))
    return out


def _orphan_game(rec: GameRecord, d: Path, card_root: Path) -> CardGame:
    return CardGame(rec.id, rec.title, d, {}, in_pspurp=True, system=rec.system, rom=rec.rom or "",
                    rom_path=(d / rec.rom) if rec.rom else None, card_root=Path(card_root))


def _same_game_files(folder: Path, files: dict[str, "StagedFile"]) -> Optional[dict]:
    """``files`` as manifest entries when ``folder`` holds every one of them unchanged (size + SHA-256): then it is
    clearly a copy of this very game and its game files may go. None otherwise."""
    out = {}
    for rel, sf in files.items():
        p = folder / rel
        try:
            if not p.is_file() or p.stat().st_size != sf.size or _cached_sha(p) != sf.sha:
                return None
        except OSError:
            return None
        out[rel] = [sf.size, sf.sha]
    return out


def _index_ids(card_root: Path) -> set[str]:
    """Folder ids the PSPURP launcher's index.json launches now (the copies the owner actually plays)."""
    try:
        d = json.loads((pspurp.card_dir(card_root) / pspurp.INDEX_REL).read_text(encoding="utf-8"))
        return {str(g.get("id", "")).lower() for g in d.get("games", [])}
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def _eboot_info(folder: Path) -> tuple[str, bytes, bytes]:
    """(title, ICON0, PIC1) from the EBOOT.PBP in a folder; empty values when there is none or it's broken."""
    eb = detect._ci_child(folder, "EBOOT.PBP")
    if eb is None or not eb.is_file():
        return "", b"", b""
    try:
        p = pbp.Pbp.read_head(eb, "PIC1.PNG")     # the engine behind PIC1 (megabytes) is not needed here
        title = str(p.sfo.values.get("TITLE", "")).strip()
        return title, p.sections.get("ICON0.PNG", b""), p.sections.get("PIC1.PNG", b"")
    except (OSError, ValueError, KeyError, IndexError):
        return "", b"", b""


def _unmanaged_game(d: Path, card_root: Optional[Path] = None) -> Optional[CardGame]:
    """A hand-copied RPG Maker 2000/2003 game (RPG_RT.ldb + RPG_RT.lmt), or a hand-installed folder of another
    system we know (a ROM with our loader, a PICO-8 / Bitsy / LÖVE player folder). Anything else is not ours: None."""
    if not detect.is_2k_game_dir(d):
        info = systems.detect_card_folder(d, card_root)
        if info is None:
            return None
        title, icon, pic = _eboot_info(d)
        title = title or info.title or d.name     # the XMB title the owner gave it beats the data's own first line
        rom_path = None
        size = info.size_bytes
        if info.rom:
            rp = Path(info.rom)
            rom_path = rp if rp.is_absolute() else d / rp
            if rp.is_absolute() and rom_path.is_file():     # a cart shared from another folder counts as the game
                try:
                    size += rom_path.stat().st_size
                except OSError:
                    pass
        return CardGame("", title, d, {}, has_eboot=info.has_eboot, icon0_png=icon,
                        pic1_png=pic, ldb_sha=info.content_sha, size_bytes=size, system=info.system,
                        rom=info.rom, rom_path=rom_path, card_root=Path(card_root) if card_root else None)
    title, icon, pic = _eboot_info(d)
    if not title:
        try:
            title = detect.read_ini(d).get("GameTitle", "").strip()
        except (OSError, ValueError):
            title = ""
    title = title or d.name
    ldb = detect._ci_child(d, "RPG_RT.ldb")
    try:
        sha = _cached_sha(ldb) if ldb else ""
    except OSError:
        sha = ""
    size = 0
    try:
        for p in d.rglob("*"):
            if p.is_file() and p.name.lower() != "eboot.pbp" and not SAVE_RE.match(p.name):
                size += p.stat().st_size
    except OSError:
        pass
    return CardGame("", title, d, {}, has_eboot=bool(detect._ci_child(d, "EBOOT.PBP")),
                    icon0_png=icon, pic1_png=pic, ldb_sha=sha, size_bytes=size,
                    card_root=Path(card_root) if card_root else None)


def game_left_in(d: Path, card_root: Optional[Path] = None) -> bool:
    """After a removal that kept the saves: is a game still in ``d``? A live manifest, a startable EBOOT or a
    folder a hand copy is recognised by; a folder with only saves (and a "removed" manifest) is not one."""
    if not d.is_dir():
        return False
    m = read_manifest(d)
    if m is not None:
        return not m.get("removed")
    if detect._ci_child(d, "EBOOT.PBP") is not None:
        return True
    return _unmanaged_game(d, card_root) is not None


def scan_all_games(card_root: Path) -> list[CardGame]:
    """Every RPG Maker 2000/2003 game on the card: ours (manifest) and hand-copied ones.

    Other homebrew (no RPG_RT.ldb) is never listed or touched. Hand-copied games have ``game_id == ""``
    until :func:`match_library` links them to a library game.
    """
    out: list[CardGame] = []
    for d, in_pspurp in _game_dirs(card_root):
        m = read_manifest(d)
        if m:
            cg = _managed(m, d, card_root, in_pspurp)
            if cg is not None:
                out.append(cg)
            continue   # our launcher / runtime folder or a removed-game folder: not a hand copy
        if in_pspurp:
            continue   # only PSPURP writes PSP/GAME/PSPURP/games
        cg = _unmanaged_game(d, card_root)
        if cg is not None:
            out.append(cg)
    return out


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", t.lower())


def match_library(lib: Library, cg: CardGame) -> Optional[str]:
    """Library id for a game on the card: manifest id, else same RPG_RT.ldb, else the same title."""
    if cg.manifest:
        return cg.game_id if cg.game_id in lib else None
    want = _norm_title(cg.title)
    if cg.ldb_sha:
        def _main(rec) -> str:
            return rec.rom.lower() if rec.system != "rpgmaker" else "rpg_rt.ldb"
        hits = [rec for rec in lib.games() if rec.system == cg.system
                and any(rel.lower() == _main(rec) and v[1] == cg.ldb_sha for rel, v in lib.file_index(rec.id).items())]
        if len(hits) == 1:
            return hits[0].id
        if hits:   # several library games share this database (e.g. two versions): the title decides
            same = [rec for rec in hits if _norm_title(rec.title) == want]
            if len(same) == 1:
                return same[0].id
    if want:
        hits = [rec.id for rec in lib.games() if _norm_title(rec.title) == want and rec.system == cg.system]
        if len(hits) == 1:
            return hits[0]
    return None


def locate_game(lib: Library, game_id: str, card_root: Path) -> Optional[CardGame]:
    """Where a library game lives on the card: our live copy, else a hand-copied match, else a folder we
    emptied that still holds saves (one of ours without its manifest too: a file the PSP hadn't listed when the
    game was removed). None when it isn't on the card at all."""
    managed = [cg for cg in scan_card(card_root) if cg.game_id == game_id]
    live = [cg for cg in managed if not cg.removed]
    if live:
        return live[0]
    for cg in scan_all_games(card_root):
        if not cg.managed and match_library(lib, cg) == game_id:
            cg.game_id = game_id
            return cg
    if game_id in lib:
        for d in pspurp_orphans(lib, card_root).get(game_id, []):
            cg = _orphan_game(lib.get(game_id), d, card_root)
            cg.manifest = {"removed": True}        # (its saves count; whether it is a whole game nobody can say)
            if cg.saves():
                managed.insert(0, cg)
                break
    return managed[0] if managed else None


@dataclass
class GameSync:
    state: SyncState
    card_game: Optional[CardGame] = None
    damaged: int = 0     # files on the card whose size no longer matches what was copied (or that are gone)


@dataclass
class CardStatus:
    games: dict[str, GameSync] = field(default_factory=dict)        # library id -> state
    only_on_psp: list[CardGame] = field(default_factory=list)       # put there by PSPURP, no longer in the library
    unmanaged: list[CardGame] = field(default_factory=list)         # hand-copied games that match no library game
    newer_on_card: set = field(default_factory=set)  # library ids whose card copy is a newer (Ren'Py) build
    runtime_needed: bool = False    # a RetroArch game is on the card (or wanted) but RetroArch / its settings aren't
    runtime_note: str = ""          # (or: the PSPURP launcher / a player its games need is missing or old)
    retro_needed: bool = False      # RetroArch only: a RetroArch game is on the card but RetroArch isn't (current)

    @property
    def hand_copied(self) -> dict[str, CardGame]:
        """Library games whose copy on the card was made by hand (a sync takes the folder over)."""
        return {gid: gs.card_game for gid, gs in self.games.items()
                if gs.card_game is not None and not gs.card_game.managed}


# ---- games whose last USB-storage sync may not have reached the stick (card.CardLost) ----
UNFLUSHED_FILE = "usb-unflushed.json"


def unflushed_ids() -> set[str]:
    """Library ids whose copy was cut off when the stick stopped taking writes: copied again in full."""
    try:
        data = json.loads((paths.app_data_dir() / UNFLUSHED_FILE).read_text(encoding="utf-8"))
        return {str(g) for g in data.get("games", {})} if isinstance(data, dict) else set()
    except (OSError, ValueError, AttributeError):
        return set()


def _write_unflushed(update) -> None:
    f = paths.app_data_dir() / UNFLUSHED_FILE
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        games = dict(data.get("games", {})) if isinstance(data, dict) else {}
    except (OSError, ValueError, AttributeError):
        games = {}
    update(games)
    try:
        if games:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f.name + ".tmp")
            tmp.write_text(json.dumps({"games": games}, indent=1), encoding="utf-8")
            os.replace(tmp, f)
        else:
            f.unlink(missing_ok=True)
    except OSError:
        pass


def mark_unflushed(game_ids: Iterable[str]) -> None:
    ids = [g for g in game_ids if g]
    if ids:
        _write_unflushed(lambda games: games.update({g: now_iso() for g in ids}))


def clear_unflushed(game_ids: Iterable[str]) -> None:
    ids = set(game_ids)
    if ids:
        _write_unflushed(lambda games: [games.pop(g, None) for g in ids])


def damaged_files(cg: CardGame) -> list[str]:
    """Game files on the card (from its manifest) that are missing or have another size than the copy we
    made, e.g. emptied to 0 bytes by a file-system repair. Saves don't count. Only a stat per file: fast.
    A game whose last copy was cut off (unflushed_ids): all of its files."""
    def checks() -> tuple:
        out = []
        for rel, v in fold_case(cg.manifest.get("files") or {})[0].items():
            if is_save(rel):
                continue
            try:
                out.append((rel, v[0]))
            except (TypeError, IndexError, KeyError):
                out.append((rel, None))
        return tuple(out)
    out = []
    suspect = cg.game_id in unflushed_ids() if cg.game_id else False
    base = os.path.join(cg.path, "")      # plain string paths: Path joins were most of the time
    for rel, size in _manifest_derived(cg.path, cg.manifest, "checks", checks):
        if suspect:
            out.append(rel)
            continue
        st = plancache.stat(base + rel)
        if size is None or st is None or st.st_size != size:
            out.append(rel)
    return out


def _newer_build_on_card(lib: Library, rec: GameRecord, cg: CardGame) -> bool:
    from . import renpy_convert as RC
    from .systems import renpy as R

    def info(folder: Path) -> dict:
        for d in (folder, *[c for c in (folder.iterdir() if folder.is_dir() else []) if c.is_dir()]):
            i = R.read_info(d)
            if i:
                return i
        return {}
    try:
        if RC.newer_build(info(cg.path), info(lib.game_dir(rec.id))):
            return True
    except OSError:
        return False
    # data.pak replaced on the card by a newer conversion that didn't rewrite pspurp-renpy.json / pspurp.json:
    # its size differs from what we wrote and it was written AFTER both our copy and the library's build (damage -
    # a lost cluster chain, a cut copy - changes the size, never makes the file newer)
    return _replaced_after(lib, rec, cg, "data.pak")


def _replaced_after(lib: Library, rec: GameRecord, cg: CardGame, name: str) -> bool:
    from .game_updates import parse_time
    want = (cg.manifest.get("files") or {}).get(name)
    on = plancache.stat(cg.path / name)
    if not want or on is None or on.st_size == 0 or on.st_size == want[0]:
        return False
    wrote = parse_time(str(cg.manifest.get("updated", ""))) or 0
    lib_pak = next((p for p in (lib.game_dir(rec.id) / name, *lib.game_dir(rec.id).glob(f"*/{name}")) if p.is_file()),
                   None)
    try:
        built = lib_pak.stat().st_mtime if lib_pak is not None else 0
    except OSError:
        built = 0
    return bool(wrote) and on.st_mtime > max(wrote, built) + 120 + card_times.may_be_late_s(on.st_mtime)


def card_status(lib: Library, card_root: Path, layout: Layout, engine: Optional[Path] = None) -> CardStatus:
    engine = Path(engine or paths.engine_eboot())
    with plancache.planning_pass():   # once per pass: a sync plan asks again for the same card
        return plancache.memo(("card_status", id(lib), str(card_root), layout, str(engine)),
                              lambda: _card_status(lib, Path(card_root), layout, engine))


def _card_status(lib: Library, card_root: Path, layout: Layout, engine: Path) -> CardStatus:
    ever = pbp.engine_version(engine)
    on_card: dict[str, CardGame] = {}
    live_count: dict[str, int] = {}
    hand: list[CardGame] = []
    for cg in scan_all_games(card_root):
        if not cg.managed:
            hand.append(cg)
            continue
        prev = on_card.get(cg.game_id)
        if prev is None or (prev.removed and not cg.removed):
            on_card[cg.game_id] = cg
        if not cg.removed:
            live_count[cg.game_id] = live_count.get(cg.game_id, 0) + 1
    st = CardStatus()
    # hand-copied folders stand in for a library game that has no live copy of ours
    matched: dict[str, CardGame] = {}
    for cg in hand:
        gid = match_library(lib, cg)
        if gid is None or gid in matched or (gid in on_card and not on_card[gid].removed):
            if gid is None:
                st.unmanaged.append(cg)
            continue
        cg.game_id = gid
        matched[gid] = cg
    for gid, dirs in pspurp_orphans(lib, card_root).items():
        if gid in on_card and not on_card[gid].removed:
            live_count[gid] = live_count.get(gid, 0) + len(dirs)   # leftover copies: a sync tidies them up
        else:
            matched[gid] = _orphan_game(lib.get(gid), dirs[0], card_root)   # ours, manifest lost: taken over
    for rec in lib.games():
        cg = on_card.pop(rec.id, None)
        if rec.files_state == "none":
            # files removed from this PC: on the card it stays as it is (never updated, never removed)
            live = cg if (cg is not None and not cg.removed) else matched.get(rec.id)
            st.games[rec.id] = GameSync(SyncState.SYNCED if live is not None else SyncState.NOT_ON_PSP, live or cg)
            continue
        if cg is None or cg.removed:
            hc = matched.get(rec.id)
            if hc is not None:
                _adopt_hand_title(lib, rec, hc)
            st.games[rec.id] = GameSync(SyncState.OUTDATED if hc else SyncState.NOT_ON_PSP, hc or cg)
            continue
        gl = game_layout(rec, layout)
        want = staged_build_hash(lib, rec, layout, engine)
        gever = ever if rec.system == "rpgmaker" else pbp.engine_version(lib.engine_for(rec.id))
        ok = (cg.manifest.get("build_hash") == want and cg.layout == gl
              and cg.manifest.get("engine_version") == gever
              and live_count.get(rec.id, 0) == 1)  # two folders (interrupted layout switch): needs a sync
        bad = len(damaged_files(cg)) if cg.layout == gl else 0
        if not (ok and not bad) and rec.system == "renpy" and _newer_build_on_card(lib, rec, cg):
            # a newer conversion of this game was put on the card (a newer converter than the library's copy):
            # never "update" it back to the older build
            st.newer_on_card.add(rec.id)
            ok, bad = True, 0
        st.games[rec.id] = GameSync(SyncState.SYNCED if ok and not bad else SyncState.OUTDATED, cg, bad)
    st.only_on_psp = [cg for cg in on_card.values() if not cg.removed]
    notes = []
    if any(lib.get(gid).system in systems.RETRO_IDS for gid, gs in st.games.items()
           if gs.card_game is not None and not gs.card_game.removed):
        rp = runtimes.plan_install(card_root)
        st.runtime_needed = st.retro_needed = rp.needed
        if rp.needed:
            notes.append(runtime_label(rp))
    if layout == Layout.PSPURP:
        tp = _pspurp_base_plan(lib, card_root, set(), engine)
        if tp is not None and tp.needed:
            st.runtime_needed = True
            notes.append(pspurp_label(tp))
    st.runtime_note = "; ".join(notes)
    return st


def _pspurp_base_plan(lib: Library, card_root: Path, adding: set[str], engine: Path,
                     removing: set[str] = frozenset()) -> Optional["pspurp.BasePlan"]:
    """The PSPURP shared files for the games that will be there (``adding`` = systems of games coming in);
    None when the launcher isn't bundled. A stick without any of our games still gets the launcher (alone, no
    players): the PSPURP layout runs everything from it, and pspurp-link (installed with it) is loaded by it."""
    live = [cg for cg in pspurp.live_games(card_root) if cg.game_id not in removing]
    want = set(adding) | {pspurp.card_need(cg, lib) for cg in live}
    try:
        return pspurp.plan_base(card_root, want, engine, lib)
    except pspurp.LauncherMissing:
        return None


def pspurp_label(tp: "pspurp.BasePlan") -> str:
    if tp.files and tp.first_install:
        return "Install the PSPURP launcher"
    if tp.files or tp.remove:
        return "Update the PSPURP launcher"
    return "Update the PSPURP game list"


def _adopt_hand_title(lib: Library, rec: GameRecord, hc: CardGame) -> None:
    """A game whose library title was only guessed from a file name ("Dank", "Goodboy Galaxy Demo") takes the name
    the owner gave the hand-installed copy on the card (its EBOOT's title: "Dank Tomb (PICO-8)")."""
    if not rec.title_auto:
        return
    title = (hc.title or "").strip()
    if not title or title.lower() == hc.path.name.lower() or title == rec.title:
        return
    try:
        lib.set_title(rec.id, title)
    except (PSPURPError, OSError):
        pass


def runtime_label(rp: "runtimes.RuntimePlan") -> str:
    if rp.files and rp.first_install:
        return "Install RetroArch (for Game Boy / GBA / NES games)"
    if rp.files:
        return "Update RetroArch (for Game Boy / GBA / NES games)"
    return "RetroArch settings for the PSP"


class ActionKind(str, Enum):
    COPY = "copy"        # new on the card
    UPDATE = "update"    # already there, changed files only
    REMOVE = "remove"    # delete our files, keep saves
    PSPURP = "pspurp"        # install/refresh PSP/GAME/PSPURP (launcher, kernel_functions.prx, shared players)
    RUNTIME = "runtime"    # install/refresh RetroArch (PSP/GAME/RetroArch + its settings)


@dataclass
class SyncAction:
    kind: ActionKind
    game_id: str
    title: str
    dest: Path
    copy: dict[str, StagedFile] = field(default_factory=dict)
    delete: list[str] = field(default_factory=list)
    move_saves_from: Optional[Path] = None  # layout change: saves follow the game
    old_dir: Optional[Path] = None          # layout change: old folder to clean up
    old_files: dict = field(default_factory=dict)
    extra_old: list = field(default_factory=list)  # [(folder, files)] more stale copies of this game
    manifest: dict = field(default_factory=dict)
    adopt_from: Optional[Path] = None       # hand-copied folder renamed to ``dest`` first (other layout)
    bytes_to_write: int = 0
    bytes_freed: int = 0
    alloc_extra: int = 0                    # card space beyond the plain sizes: FAT cluster rounding of what is
                                            # written minus that of what is freed, plus new folders / entries
    headroom_bytes: int = 0                 # extra room while writing: files are copied next to the old one
    files_total: int = 0                    # how many files the game has on the card when this is done
    repair: int = 0                         # of ``copy``: unchanged in the library, damaged/missing on the card
    runtime_plan: Optional["runtimes.RuntimePlan"] = None   # RUNTIME actions
    pspurp_plan: Optional["pspurp.BasePlan"] = None           # PSPURP actions
    system: str = "rpgmaker"
    prefer_saves_from: Optional[Path] = None    # PSPURP duplicate the launcher plays: its saves win a clash
    leave_dirs: list = field(default_factory=list)   # PSPURP leftovers not clearly this game: only marked removed

    @property
    def net_bytes(self) -> int:
        """How much more (or less, negative) the card holds once this action is done (whole FAT clusters)."""
        return self.bytes_to_write - self.bytes_freed + self.alloc_extra

    @property
    def space_needed(self) -> int:
        """Free space this action needs on its own: net growth plus the room one copy-then-rename takes."""
        return max(0, self.net_bytes) + self.headroom_bytes

    @property
    def whole_game(self) -> bool:
        return self.kind == ActionKind.COPY or (self.old_dir is not None and self.adopt_from is None)


@dataclass
class SyncPlan:
    card_root: Path
    layout: Layout
    actions: list[SyncAction] = field(default_factory=list)
    free_bytes: int = 0
    lib: Optional[Library] = None     # for the PSPURP game list (index.json + covers), written after the games
    warnings: list = field(default_factory=list)   # games left out, with the reason (card copy failed)
    left_out: dict = field(default_factory=dict)   # the same by game id
    refused: dict = field(default_factory=dict)    # {game id: why} planned for show only (plan_sync list_refused)

    def leave_out(self, rec, why: str) -> None:
        self.left_out[rec.id] = why
        self.warnings.append(f"“{rec.title}”: {why}")

    @property
    def bytes_to_write(self) -> int:
        return sum(a.bytes_to_write for a in self.actions)

    @property
    def bytes_freed(self) -> int:
        return sum(a.bytes_freed for a in self.actions)

    @property
    def space_needed(self) -> int:
        """Free space the sync needs: net growth, plus room for the biggest copy-then-rename step."""
        return space_needed(self.actions)

    @property
    def fits(self) -> bool:
        return self.space_needed + SPACE_MARGIN <= self.free_bytes or self.space_needed == 0

    @property
    def is_empty(self) -> bool:
        return not self.actions


def space_needed(actions) -> int:
    """Free space a set of actions needs together.

    Games that free space run first. An in-place update deletes the files it replaces or drops before writing,
    so it never needs more than its net growth; a save or user file is still written to a temporary name and
    renamed, and a layout move writes the whole new folder before the old one goes (``headroom_bytes``). The
    peak is the net growth of everything plus the room the largest single step takes."""
    actions = list(actions)
    net = sum(a.net_bytes for a in actions)
    head = max((a.headroom_bytes for a in actions), default=0)
    return max(0, net) + head if actions else 0


def _child_ci(parent: Path, name: str) -> Optional[Path]:
    return plancache.child_ci(parent, name)


def target_parent(card_root: Path, layout: Layout) -> Path:
    groot = cardmod.game_root(card_root)
    if layout == Layout.PSPURP:
        return pspurp.games_dir(card_root)
    return groot


def _saves_left_of(d: Path, card_root: Path, rec: GameRecord, lib: Optional[Library]) -> bool:
    """``d`` has no manifest and holds nothing but saves of ``rec`` (an older "keep the saves" removal deleted the
    manifest too), and one of them is byte-identical to a save backed up for it on this PC: its old folder."""
    if lib is None:
        return False
    try:
        saves = rec.sys.save_files(d, card_root, rec.rom)
        inside = {Path(sf.path) for sf in saves if _is_under(sf.path, d)}
        if not inside or any(p.is_file() and p not in inside for p in d.rglob("*")):
            return False
        backups = [b for b in lib.saves_dir(rec.id).iterdir() if b.is_dir()] if lib.saves_dir(rec.id).is_dir() else []
        from . import card_names
        stick = card_names.is_stick(d)
        for sf in saves:
            if Path(sf.path) not in inside:
                continue
            data = Path(sf.path).read_bytes()
            for b in backups:
                bf = b / (card_names.psp_rel_of(sf.label) if stick else sf.label)      # (a backup has the PSP's names)
                if bf.is_file() and bf.stat().st_size == len(data) and bf.read_bytes() == data:
                    return True
    except (OSError, ValueError):
        return False
    return False


def _pick_target(card_root: Path, layout: Layout, rec: GameRecord, reserved: set[str],
                 adopt: Optional[CardGame] = None, lib: Optional[Library] = None) -> Path:
    parent = target_parent(card_root, layout)
    if adopt is not None and adopt.layout == layout:
        return adopt.path        # a hand-copied folder of this game: take it over instead of a second copy
    base, max_len = rec.folder, 24
    if layout == Layout.PSPURP:
        base, max_len = pspurp.card_id(rec.id), 32     # games/<id>: the stable library id
    taken = set(reserved)
    name = base
    n = 2
    while True:
        existing = _child_ci(parent, name) if parent.is_dir() else None
        if name.lower() in taken:
            pass
        elif existing is None:
            return parent / name
        else:
            m = read_manifest(existing)
            if m and m.get("game_id") == rec.id:
                return existing
            if m is None and layout == Layout.PSPURP and name == base:
                # games/<id> is named after this very game and only PSPURP writes there: its manifest was lost
                # (emptied by a file-system repair). Reuse it; skipping it made the "<id>-2" duplicates.
                return existing
            if m is None and _saves_left_of(existing, card_root, rec, lib):
                return existing      # its saves stayed when it was removed: back into the same folder
        taken.add(name.lower())
        if layout == Layout.PSPURP:
            name = f"{base[:32 - len(str(n)) - 1]}-{n}"
            n += 1
        else:
            name = names.dedupe(base, taken, max_len)


def _manifest(lib: Library, rec: GameRecord, files: dict[str, StagedFile], layout: Layout, engine: Path) -> dict:
    """pspurp.json. The PSP game picker reads only the first 4 KB and looks for "kind", "rom", "title" and
    "core", so those come first and the file index last."""
    gl = game_layout(rec, layout)
    m = {"app": APP_TAG}
    m.update(rec.sys.launcher_entry(rec.title, rec.rom))
    m.setdefault("kind", rec.sys.manifest_kind)
    m.setdefault("title", rec.title)
    if not str(m["title"] or "").isascii():
        from .romanize import ascii_title
        m["title_ascii"] = ascii_title(str(m["title"]), rec.id)     # the HOME menu's 8x8 font is ASCII only
    m.update({
        "game_id": rec.id, "system": rec.system, **({"player": rec.player} if rec.player else {}),
        "content_hash": rec.content_hash, "build_hash": game_build_hash(lib, rec, files, gl),
        "engine_version": pbp.engine_version(lib.engine_for(rec.id, engine)), "app_version": APP_VERSION,
        "layout": gl.value, "updated": now_iso(),
        **({"own_player": True} if pspurp.has_own_player(rec.system, lib.game_dir(rec.id)) else {}), "files": {r: [f.size, f.sha] for r, f in sorted(files.items())},
    })
    return m


@plancache.in_pass
def plan_sync(lib: Library, card_root: Path, layout: Layout, game_ids: list[str] = (),
              remove_ids: list[str] = (), engine: Optional[Path] = None, prepare: bool = True,
              list_refused: bool = False) -> SyncPlan:
    """Plan copying/updating ``game_ids`` onto the card and removing ``remove_ids`` (library or Only-on-PSP ids).
    ``prepare=False``: card copies are not made first (dry runs; card_copies_due lists what would be): a game they
    are due for is planned with what it has now, not left out for the card copy it lacks.
    A build the PSP's player refuses (GameSystem.refused) is left out: it would replace one that may run.
    ``list_refused``: it is planned all the same and named in ``plan.refused``, for a list that shows it with its
    Rebuild button (twoway.plan_two_way); such a plan is never run."""
    engine = Path(engine or paths.engine_eboot())
    card_root = Path(card_root)
    if cardmod.find_psp_dir(card_root) is None:
        raise PSPURPError("This memory stick has no PSP folder. Format it in the PSP first, or pick the right drive.")
    try:
        free = cardmod.card_from_path(card_root).free_bytes
    except PSPURPError:
        free = 0
    plan = SyncPlan(card_root, layout, free_bytes=free, lib=lib)
    cl = fat_space.cluster_size(card_root)

    def slack(size) -> int:          # what FAT allocates beyond the size itself
        return fat_space.round_up(size, cl) - max(0, int(size or 0))

    def free_of(a: SyncAction, folder: Path, files: dict) -> None:
        """``a`` deletes the game files of ``files`` in ``folder``: it frees what of them is really on the card
        (a game a full stick left half-written lists files it lacks), in whole clusters."""
        pre = os.path.join(folder, "")
        for r in files:
            if is_save(r):
                continue
            z = plancache.file_size(pre + r)
            if z is not None:
                a.bytes_freed += z
                a.alloc_extra -= slack(z)
    on_card: dict[str, CardGame] = {}
    all_live: dict[str, list[CardGame]] = {}
    for cg in scan_card(card_root):
        if cg.game_id not in on_card or on_card[cg.game_id].removed:
            on_card[cg.game_id] = cg
        if not cg.removed:
            all_live.setdefault(cg.game_id, []).append(cg)
    status = card_status(lib, card_root, layout, engine)
    reserved: set[str] = set()
    retro_wanted = False
    orphans = pspurp_orphans(lib, card_root)
    played = _index_ids(card_root)
    suspects = unflushed_ids()
    keep = {g for g in remove_ids if g in lib and lib.get(g).files_state == "none"}
    remove_ids = [g for g in remove_ids if g not in keep]   # its files are only on the card: never deleted there
    for gid in game_ids:
        rec = lib.get(gid)
        if rec.files_state == "none":
            plan.leave_out(rec, "its files aren't on this PC, so it can't be copied to the PSP.")
            continue
        if _half_swapped(lib, gid):
            plan.leave_out(rec, HALF_SWAPPED)
            continue
        retro_wanted = retro_wanted or rec.system in systems.RETRO_IDS
        gs = status.games.get(gid)
        if gs and gs.state == SyncState.SYNCED:
            continue
        # a card copy the game needs (AGS: its library packed for the PSP) must exist: never the original
        if prepare:
            prepare_card_copies(lib, [gid])
            if _half_swapped(lib, gid):        # it may just have failed to put the new files in place
                plan.leave_out(rec, HALF_SWAPPED)
                continue
        problem = rec.sys.card_copy_problem(lib.game_dir(gid)) if rec.files_state == "full" else None
        if problem and not prepare and card_copies_due(lib, [gid]):
            problem = None          # the real sync makes the card copy first: plan with what is here (an estimate)
        if not problem and rec.system == "rpgmaker" and me_music.used_by(lib.game_dir(gid)) \
                and not me_music.engine_plays(engine):
            problem = "its music needs a newer RPG Maker player than this PSPURP has. Update PSPURP, then sync again."
        if problem:
            plan.leave_out(rec, problem)
            continue
        refused = rec.sys.refused(lib.game_dir(gid), rec)
        if refused and not prepare and card_copies_due(lib, [gid]):
            refused = ""            # converted again first, as above
        if refused:
            if not list_refused:
                plan.leave_out(rec, refused)
                continue
            plan.refused[gid] = refused
        glayout = game_layout(rec, layout)
        files = staged_files(lib, gid, layout, engine)
        hc = gs.card_game if (gs and gs.card_game is not None and not gs.card_game.managed) else None
        dest = _pick_target(card_root, glayout, rec, reserved, adopt=hc, lib=lib)
        reserved.add(dest.name.lower())
        live = all_live.get(gid, [])
        here = [c for c in live if _same_dir(c.path, dest)]
        cg = here[0] if here else (live[0] if live else on_card.get(gid))
        adopting = hc is not None
        a = SyncAction(ActionKind.UPDATE if ((cg and not cg.removed) or adopting) else ActionKind.COPY,
                       gid, rec.title, dest, system=rec.system)
        a.manifest = _manifest(lib, rec, files, layout, engine)
        # a hand-copied folder in the other layout is renamed into place (same card: free), then taken over
        existing = dest
        if adopting and not _same_dir(hc.path, dest):
            a.adopt_from = hc.path
            existing = hc.path
        same_place = cg is not None and _same_dir(cg.path, dest)
        old = dict(cg.manifest.get("files", {})) if (cg and same_place) else {}
        if cg is not None and not same_place:
            a.old_dir = cg.path
            a.old_files = dict(cg.manifest.get("files", {}))
            a.move_saves_from = cg.path
            free_of(a, cg.path, a.old_files)
        a.old_files = a.old_files or old
        orphan_dest = glayout == Layout.PSPURP and dest.is_dir() and read_manifest(dest) is None
        if glayout == Layout.PSPURP:
            for od in orphans.get(gid, []):
                if _same_dir(od, dest) or (a.adopt_from is not None and _same_dir(od, a.adopt_from)):
                    continue
                same = _same_game_files(od, files)
                if same is None:
                    a.leave_dirs.append(od)       # not clearly this game: leave its files alone
                    continue
                a.extra_old.append((od, same))
                free_of(a, od, same)
            copies = [dest] + ([cg.path] if cg is not None and not cg.removed else []) + \
                [c.path for c in live] + [d for d, _ in a.extra_old]
            fav = next((d for d in copies if d.name.lower() in played), None)
            if fav is not None and not _same_dir(fav, dest):
                a.prefer_saves_from = fav
        for other in live:
            if other is not cg and not _same_dir(other.path, dest):
                ofiles = dict(other.manifest.get("files", {}))
                a.extra_old.append((other.path, ofiles))
                free_of(a, other.path, ofiles)
        # a folder that isn't there yet holds none of the files: no stat per file (a new game: thousands)
        ex_there = plancache.is_dir(existing)
        ex_s = os.path.join(existing, "")
        new_rels: list[str] = []
        for rel, sf in files.items():
            prev = old.get(rel)
            on_size = plancache.file_size(ex_s + rel) if ex_there else None
            if prev and prev[0] == sf.size and prev[1] == sf.sha and on_size == sf.size and gid not in suspects:
                continue
            if prev and prev[0] == sf.size and prev[1] == sf.sha:
                a.repair += 1              # we copied this exact file before; the card's copy is damaged
            if (adopting or orphan_dest) and prev is None and on_size == sf.size:
                try:                       # hand-copied file that is already identical: keep it
                    if _cached_sha(existing / rel) == sf.sha:
                        continue
                except OSError:
                    pass
            a.copy[rel] = sf
            a.bytes_to_write += sf.size
            a.alloc_extra += slack(sf.size)
            if on_size is not None:
                a.bytes_freed += on_size
                a.alloc_extra -= slack(on_size)
                if not _freed_first(a, rel):    # saves/user files are replaced by copy-then-rename
                    a.headroom_bytes = max(a.headroom_bytes, fat_space.round_up(sf.size, cl))
            else:
                new_rels.append(rel)
        if new_rels:      # new folders take whole clusters, new names directory entries
            a.alloc_extra += fat_space.new_entries_bytes(
                new_rels, lambda f: ex_there and plancache.is_dir(ex_s + f if f else existing), cl)
            if not ex_there and cl > 1:
                a.alloc_extra += fat_space.entry_bytes(existing.name)      # its entry in the parent folder
        if cl > 1:
            # written with the game besides its files: its manifest (big for thousands of files) and, into a new
            # folder, the controls files the PSP menus read (at most one cluster each)
            from .controls import MENU_FILES
            m_size = len(json.dumps(a.manifest, indent=1, ensure_ascii=False).encode("utf-8"))
            m_old = plancache.file_size(ex_s + MANIFEST) if ex_there else None
            a.alloc_extra += fat_space.round_up(m_size, cl) - fat_space.round_up(m_old or 0, cl)
            if not ex_there:
                a.alloc_extra += len(MENU_FILES) * cl
        for rel in old:
            if rel not in files and not is_save(rel):
                a.delete.append(rel)
                # only what is really there is freed (a game a full stick left half-written lists files it lacks)
                there = plancache.file_size(ex_s + rel) if ex_there else None
                if there is not None:
                    a.bytes_freed += there
                    a.alloc_extra -= slack(there)
        if adopting and glayout == Layout.PSPURP:
            # the hand copy's own EBOOT is the engine, not game data; the game picker starts the game now
            eb = _child_ci(existing, "EBOOT.PBP")
            if eb is not None and eb.is_file():
                a.delete.append(eb.name)
                a.bytes_freed += eb.stat().st_size
        if adopting and glayout == Layout.PSPURP and rec.system == "love":
            shared = pspurp.love_layout()[1]     # the hand copy's own wrapper: the shared player has it now
            for p in existing.rglob("*"):
                r = p.relative_to(existing).as_posix()
                if p.is_file() and shared(r) and r not in files:
                    a.delete.append(r)
                    a.bytes_freed += p.stat().st_size
        if a.old_dir is not None:     # the old folder goes only after the new one is complete
            a.headroom_bytes = fat_space.files_bytes((sf.size for sf in a.copy.values()), cl)
        a.files_total = len(files)
        plan.actions.append(a)
    for gid in remove_ids:
        cg = on_card.get(gid)
        if cg is None or cg.removed:
            continue
        a = SyncAction(ActionKind.REMOVE, gid, cg.title, cg.path)
        a.old_files = dict(cg.manifest.get("files", {}))
        a.delete = [r for r in a.old_files if not is_save(r)]
        free_of(a, cg.path, a.delete)
        plan.actions.append(a)
    # games that free space go first, so the peak is never above the net growth (+ one step's headroom)
    plan.actions.sort(key=lambda a: a.net_bytes >= 0)
    if layout == Layout.PSPURP:
        adding = {pspurp.need_key(lib.get(a.game_id).system, lib.get(a.game_id).player) for a in plan.actions
                  if a.game_id and a.kind in (ActionKind.COPY, ActionKind.UPDATE)}
        ta = _pspurp_action(lib, card_root, adding, engine, set(remove_ids))
        if ta:
            plan.actions.insert(0, ta)
    if retro_wanted or status.retro_needed:     # RetroArch only for RetroArch games (never with a launcher update)
        ra = _runtime_action(card_root)
        if ra:
            plan.actions.insert(0, ra)
    return plan


def _freed_first(a: SyncAction, rel: str) -> bool:
    """An in-place update deletes the old version of this game file before writing the new one, so the card
    never holds both (a game that shrinks always fits). Saves and the user's own files are never deleted."""
    return a.old_dir is None and not is_save(rel) and not systems.get(a.system).is_user_file(rel)


def _pspurp_action(lib: Library, card_root: Path, adding: set[str], engine: Path,
                  removing: set[str] = frozenset()) -> Optional[SyncAction]:
    if adding:
        try:
            tp = pspurp.plan_base(card_root, adding | {pspurp.card_need(cg, lib) for cg in pspurp.live_games(card_root)
                                                      if cg.game_id not in removing}, engine, lib)
        except pspurp.LauncherMissing as e:
            raise SyncError(str(e)) from e
    else:
        tp = _pspurp_base_plan(lib, card_root, set(), engine, removing)
    if tp is None or not (tp.needed or adding):
        return None
    a = SyncAction(ActionKind.PSPURP, "", pspurp_label(tp), pspurp.card_dir(card_root), pspurp_plan=tp)
    a.bytes_to_write, a.bytes_freed, a.headroom_bytes = tp.bytes_to_write, tp.bytes_freed, tp.headroom_bytes
    a.alloc_extra, a.headroom_bytes = _shared_alloc(card_root, a.dest, tp.files, a.headroom_bytes)
    a.files_total = len(tp.all_files)
    return a


def _shared_alloc(card_root: Path, base: Path, files: dict, headroom: int) -> tuple[int, int]:
    """(alloc_extra, headroom) of the launcher's / RetroArch's files to write into ``base``: whole clusters per
    file and new folder entries. What their replaced files free is counted plainly (a little low: on the safe side)."""
    cl = fat_space.cluster_size(card_root)
    sizes = [int(f.size) for f in files.values()]
    extra = fat_space.files_bytes(sizes, cl) - sum(sizes)
    pre = os.path.join(base, "")
    new = [r for r in files if plancache.file_size(pre + r) is None]
    if new:
        extra += fat_space.new_entries_bytes(new, lambda f: plancache.is_dir(pre + f if f else base), cl)
    return extra, (fat_space.round_up(headroom, cl) if headroom else 0)


def _runtime_action(card_root: Path) -> Optional[SyncAction]:
    rp = runtimes.plan_install(card_root)
    if not rp.needed:
        return None
    a = SyncAction(ActionKind.RUNTIME, "", runtime_label(rp), runtimes.card_dir(card_root), runtime_plan=rp)
    a.bytes_to_write, a.bytes_freed, a.headroom_bytes = rp.bytes_to_write, rp.bytes_freed, rp.headroom_bytes
    a.alloc_extra, a.headroom_bytes = _shared_alloc(card_root, a.dest, rp.files, a.headroom_bytes)
    a.files_total = len(rp.all_files)
    return a


# A sync run against the shadow card (core/shadow.py) records big copies instead of making them: the shadow sets
# this for its own thread only, so a USB-storage sync running at the same time copies as always.
_COPY_REDIRECT = threading.local()


def _copy_verified(sf: StagedFile, dst: Path, cancel: Optional[CancelToken], on_bytes) -> None:
    redirect = getattr(_COPY_REDIRECT, "fn", None)
    if redirect is not None:
        redirect(sf, Path(dst), cancel, on_bytes)
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + PART_SUFFIX)
    import hashlib
    h = hashlib.sha256()
    try:
        with open(sf.src, "rb") as s, open(tmp, "wb") as d:
            while True:
                if cancel is not None and cancel.cancelled:
                    raise Cancelled()
                b = s.read(1 << 20)
                if not b:
                    break
                d.write(b)
                h.update(b)
                on_bytes(len(b))
            d.flush()
            os.fsync(d.fileno())
        if h.hexdigest() != sf.sha:
            raise SyncError(f"The file “{sf.src.name}” changed in the library while copying. Please try again.")
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    if dst.stat().st_size != sf.size or file_sha256(dst) != sf.sha:
        raise SyncError(f"“{dst.name}” didn't copy correctly to the memory stick. "
                        "The memory stick may be full or damaged.")
    cardmod.flush_paced(dst.parent)   # the rename's directory / FAT writes too (the data is fsynced above)


def _rel_inside(rel: str) -> bool:
    """A manifest path that stays inside its game folder (the manifest lives on the card, so a damaged or
    hand-edited one must never make a sync delete files elsewhere)."""
    parts = str(rel).replace("\\", "/").split("/")
    return bool(rel) and not str(rel).startswith(("/", "\\")) and ".." not in parts and ":" not in parts[0]


def _delete_managed(folder: Path, rels, keep_manifest: bool = False, system: str = "rpgmaker") -> None:
    sysm = systems.get(system)
    deleted = []
    for rel in rels:
        if is_save(rel) or sysm.is_user_file(rel) or not _rel_inside(rel):
            continue
        p = folder / rel
        try:
            if p.is_file():
                p.unlink()
                cardmod.flush_paced(folder)
            deleted.append(rel)
        except OSError:
            pass
    # prune sub-folders emptied by these deletions; never a player's folder (an empty saves/ stays: the player
    # writes into it, and some engines will not create it themselves)
    for d in sorted({(folder / r).parent for r in deleted}, key=lambda x: len(x.parts), reverse=True):
        while d != folder and d.is_dir():
            if sysm.is_user_file(d.relative_to(folder).as_posix() + "/"):
                break
            try:
                d.rmdir()
            except OSError:
                break
            d = d.parent


def _remove_game_folder(folder: Path, files: dict, removed_manifest: dict) -> None:
    _delete_managed(folder, list(files))
    # save folders emptied by a layout move (LÖVE save/, PICO-8 cdata/) don't keep the old folder alive
    for d in sorted((d for d in folder.rglob("*") if d.is_dir() and not d.is_symlink()),
                    key=lambda x: len(x.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass
    for p in list(folder.iterdir()):
        if p.name.lower() in ("controls-used.txt", "controls-game.txt", "controls-base.cfg") and p.is_file():
            p.unlink()        # written from the library at every sync: never a reason to keep the folder
    left = [p for p in folder.iterdir() if p.name != MANIFEST and not p.name.endswith(PART_SUFFIX)]
    if left and all(p.name.lower() in ("controls.cfg", "controls-seen.txt", "controls-auto.cfg", "controls-rmp.txt",
                                         "controls.cfg.new") and p.is_file() for p in left):
        for p in left:
            p.unlink()        # the game's controls stay in the library; alone they don't keep the folder
        left = []
    if left:
        # saves (or the user's own files) remain: keep the folder, mark it as removed
        write_manifest(folder, removed_manifest)
    else:
        (folder / MANIFEST).unlink(missing_ok=True)
        for p in folder.iterdir():
            if p.name.endswith(PART_SUFFIX):
                p.unlink()
        folder.rmdir()


@dataclass
class SyncResult:
    done: list[SyncAction] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)   # title -> plain message
    cancelled: bool = False
    card_lost: str = ""        # the stick stopped taking writes mid-sync (card.CardLost): the message
    eject_hint: str = ("All done. Before unplugging, use “Safely Remove” / “Eject” on your computer "
                       "so nothing gets lost.")


def run_sync(plan: SyncPlan, progress: Optional[ProgressFn] = None,
             cancel: Optional[CancelToken] = None) -> SyncResult:
    rep = Reporter(progress)
    res = SyncResult()
    total = max(plan.bytes_to_write, 1)
    done_bytes = [0]

    def on_bytes(n: int) -> None:
        done_bytes[0] += n
        rep(done_bytes[0] / total, current[0])

    current = [""]
    if not plan.fits:
        raise SyncError("There isn't enough free space on the memory stick for this.")
    import time
    done_at: list[tuple[SyncAction, float]] = []
    for i, a in enumerate(plan.actions):
        try:
            check(cancel)
            if a.kind == ActionKind.REMOVE:
                current[0] = f"Removing “{a.title}”…"
                rep(done_bytes[0] / total, current[0])
                removed = {"app": "PSPURP", "kind": "game", "game_id": a.game_id, "title": a.title,
                           "removed": True, "files": {}, "updated": now_iso()}
                system = (read_manifest(a.dest) or {}).get("system")
                if system:                       # tells where the saves that stay are
                    removed["system"] = system
                _remove_game_folder(a.dest, a.old_files, removed)
            elif a.kind == ActionKind.RUNTIME:
                current[0] = "Installing RetroArch for Game Boy / GBA / NES games…"
                rep(done_bytes[0] / total, current[0])
                runtimes.install(a.runtime_plan, cancel, on_bytes)
            elif a.kind == ActionKind.PSPURP:
                current[0] = "Installing the PSPURP launcher…"
                rep(done_bytes[0] / total, current[0])
                pspurp.install_base(a.pspurp_plan, cancel, on_bytes)
                from . import runlog
                runlog.record_player_updates(plan.lib, {rel.split("/")[1] for rel in a.pspurp_plan.files
                                                        if rel.startswith(pspurp.PLAYERS_DIR + "/")
                                                        and rel.endswith("/EBOOT.PBP")})
            else:
                current[0] = f"Copying “{a.title}”…"
                rep(done_bytes[0] / total, current[0])
                if a.adopt_from is not None and a.adopt_from.is_dir() and not a.dest.exists():
                    # saves the new layout keeps outside the game folder (PSPURP PICO-8 cdata) move first
                    moved = _migrate_saves(a.system, a.adopt_from, a.dest, plan.card_root,
                                           a.manifest.get("rom", ""), outside_only=True)
                    a.dest.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.rename(a.adopt_from, a.dest)
                    except OSError as e:
                        raise SyncError(f"The folder “{a.adopt_from.name}” on the memory stick couldn't be moved "
                                        f"into place. Is the memory stick write-protected?") from e
                    if moved:
                        systems.get(a.system).saves_moved(a.dest, moved)
                a.dest.mkdir(parents=True, exist_ok=True)
                # provisional manifest: folder is ours, but not complete (shows as Outdated if interrupted)
                prov = dict(a.manifest)
                prov["build_hash"] = ""
                # files still to copy are listed with an unknown hash, so an interrupted sync can never
                # mistake an old same-size file for the new one
                pending = {r: [sf.size, ""] for r, sf in a.copy.items()}
                prov["files"] = ({**a.old_files, **a.manifest["files"], **pending} if a.old_dir is None
                                 else {**a.manifest["files"], **pending})
                write_manifest(a.dest, prov)
                if a.old_dir is None:
                    # free the space first: files the update drops, then the old versions of changed files
                    _delete_managed(a.dest, a.delete, system=a.system)
                    for rel in a.copy:
                        if _freed_first(a, rel):
                            (a.dest / rel).unlink(missing_ok=True)
                for rel, sf in a.copy.items():
                    _copy_verified(sf, a.dest / rel, cancel, on_bytes)
                _delete_managed(a.dest, a.delete, system=a.system)
                systems.get(a.system).after_install(a.dest)
                olds = ([(a.old_dir, a.old_files)] if a.old_dir is not None else []) + list(a.extra_old)
                # the new copy is complete: mark it so before old copies go away (saves follow the game)
                write_manifest(a.dest, a.manifest)
                for old_dir, old_files in olds:
                    if not old_dir.is_dir():
                        continue
                    _migrate_saves(a.system, old_dir, a.dest, plan.card_root, a.manifest.get("rom", ""))
                    sysm = systems.get(a.system)
                    dup = _is_under(old_dir, pspurp.games_dir(plan.card_root)) and _is_under(a.dest, old_dir.parent)
                    for s in (list(old_dir.rglob("*")) if dup else []):
                        rel = s.relative_to(old_dir).as_posix()
                        if s.is_file() and (SAVE_RE.match(s.name) or sysm.is_user_file(rel)):
                            wins = a.prefer_saves_from is not None and _same_dir(old_dir, a.prefer_saves_from)
                            _merge_user_file(s, a.dest / rel, wins, old_dir.name)
                    for s in old_dir.rglob("*"):
                        rel = s.relative_to(old_dir).as_posix()
                        if s.is_file() and (SAVE_RE.match(s.name) or sysm.is_user_file(rel)) and not (a.dest / rel).exists():
                            (a.dest / rel).parent.mkdir(parents=True, exist_ok=True)
                            if _same_fs(s, a.dest):
                                os.replace(s, a.dest / rel)
                            else:
                                _copy_save(s, a.dest / rel)
                    removed = {"app": "PSPURP", "kind": "game", "game_id": a.game_id, "title": a.title,
                               "removed": True, "files": {}, "updated": now_iso()}
                    _remove_game_folder(old_dir, old_files, removed)
                for od in a.leave_dirs:
                    if od.is_dir() and read_manifest(od) is None:
                        write_manifest(od, {"app": "PSPURP", "kind": "game", "game_id": a.game_id,
                                            "title": a.title, "removed": True, "files": {}, "updated": now_iso()})
            res.done.append(a)
            done_at.append((a, time.monotonic()))
        except Cancelled:
            res.cancelled = True
            break
        except cardmod.CardLost as e:
            _card_lost(plan, res, done_at, a, plan.actions[i + 1:], str(e))
            break
        except (OSError, PSPURPError) as e:
            if isinstance(e, OSError) and cardmod.card_broken(plan.card_root):
                _card_lost(plan, res, done_at, a, plan.actions[i + 1:], cardmod.CARD_LOST_MSG)
                break
            msg = str(e) if isinstance(e, PSPURPError) else (
                "Writing to the memory stick failed. Is it still connected and not write-protected?")
            res.failed[a.title] = msg
    if not res.card_lost and not res.cancelled and done_at:
        try:   # everything of this sync really on the stick before the games count as synced
            cardmod.flush_now(plan.card_root)
        except cardmod.CardLost as e:
            _card_lost(plan, res, done_at, None, [], str(e))
    if res.card_lost:   # nothing more is written: the game list / controls would only fail or land half
        rep(1.0, "The memory stick stopped taking writes.")
        return res
    clear_unflushed(a.game_id for a, _t in done_at if a.kind in (ActionKind.COPY, ActionKind.UPDATE))
    _after_sync_pspurp(plan, res)
    _after_sync_controls(plan, res)
    rep(1.0, "Sync finished." if not res.cancelled else "Sync cancelled.")
    return res


LOST_GAME_MSG = "Didn't fully reach the memory stick. It is copied again at the next sync."
NOT_SYNCED_MSG = "Not synced: the memory stick stopped taking writes."


def _card_lost(plan: SyncPlan, res: SyncResult, done_at: list, current: Optional[SyncAction],
               rest: list, msg: str) -> None:
    """The stick went read-only / offline mid-sync (Linux dropped what it had not written yet): games finished
    after the last flush that worked and the one running are reported and marked to be copied again in full.
    The same instant counts as after: Windows' monotonic clock (Python 3.12) only ticks every 15.6 ms."""
    good = cardmod.last_good_flush(plan.card_root)
    suspects = [a for a, t in done_at if good is None or t >= good] + ([current] if current is not None else [])
    for a in suspects:
        if a in res.done:
            res.done.remove(a)
        res.failed[a.title] = LOST_GAME_MSG
    for a in rest:
        res.failed.setdefault(a.title, NOT_SYNCED_MSG)
    res.failed["Memory stick"] = msg
    res.card_lost = msg
    mark_unflushed(a.game_id for a in suspects if a.kind in (ActionKind.COPY, ActionKind.UPDATE))


def _after_sync_pspurp(plan: SyncPlan, res: SyncResult) -> None:
    """The PSPURP game list follows what is on the card now (also after a cancel or a failed game); the shared
    files go once the stick has left the PSPURP layout and no game is left in it."""
    try:
        if pspurp.read_base_manifest(plan.card_root) is None:
            return
        pspurp.write_index(plan.lib, plan.card_root)
        if plan.layout != Layout.PSPURP and not res.cancelled:
            pspurp.remove_unused(plan.card_root)
    except OSError:
        res.failed.setdefault("PSPURP", "The PSPURP game list couldn't be written to the memory stick. "
                                       "Is it still connected and not write-protected?")


def _after_sync_controls(plan: SyncPlan, res: SyncResult) -> None:
    """Per-game controls.cfg (+ RetroArch remaps) and PSP/PSPURP/controls/presets.cfg follow the library."""
    if plan.lib is None or res.cancelled:
        return
    from . import controls
    try:
        controls.write_to_card(plan.lib, plan.card_root)
    except OSError:
        res.failed.setdefault("Controls", "The game controls couldn't be written to the memory stick. "
                                          "Is it still connected and not write-protected?")


def refresh_pspurp_index(lib: Optional[Library], card_root: Path) -> None:
    """After a game folder was deleted outside a sync (Manage games): keep the PSPURP game list true."""
    try:
        if pspurp.read_base_manifest(card_root) is not None:
            pspurp.write_index(lib, card_root)
    except OSError:
        pass


def _is_under(p: Path, folder: Path) -> bool:
    try:
        return Path(p).resolve().is_relative_to(Path(folder).resolve())
    except OSError:
        return False


def _migrate_saves(system: str, src: Path, dest: Path, card_root: Path, rom: str,
                   outside_only: bool = False) -> list[str]:
    """Layout switch: saves a player keeps outside the game folder in one layout and inside it in the other
    (PICO-8: own cdata/ per game ↔ the shared PSPURP players/pico8/cdata/) move to where the new layout's player looks.
    Saves that stay at the same place relative to the game folder are left to the plain folder move. Never
    overwrites a save that is already there."""
    sysm = systems.get(system)
    try:
        found = sysm.save_files(src, card_root, rom)
    except OSError:
        return []
    moved: list[str] = []
    for sf in found:
        tgt = sysm.save_target(dest, card_root, rom, sf.label)
        in_src, in_dest = _is_under(sf.path, src), _is_under(tgt, dest)
        if (in_src and in_dest) or (outside_only and in_dest) or _same_dir(sf.path, tgt):
            continue
        if tgt.exists():
            continue
        tgt.parent.mkdir(parents=True, exist_ok=True)
        if _same_fs(sf.path, tgt.parent):
            os.replace(sf.path, tgt)
        else:
            _copy_save(sf.path, tgt)
            sf.path.unlink()
        moved.append(sf.label)
        if in_src:      # an emptied save sub-folder (cdata/) mustn't keep the old game folder alive
            d = sf.path.parent
            while d != src and _is_under(d, src):
                try:
                    d.rmdir()
                except OSError:
                    break
                d = d.parent
    if moved and dest.is_dir():
        sysm.saves_moved(dest, moved)
    return moved


def _merge_user_file(src: Path, dst: Path, src_wins: bool, tag: str) -> None:
    """A save (or other player file) of a duplicate PSPURP copy joins the kept folder; no save is ever lost. An
    identical copy is dropped; on a clash the copy the launcher played keeps the real name and the other one stays
    beside it ("<name>.old" / "<name>.from-<folder>"); of two different logs only the winner's is kept."""
    def _move(a: Path, b: Path) -> None:
        b.parent.mkdir(parents=True, exist_ok=True)
        if _same_fs(a, b.parent):
            os.replace(a, b)
        else:
            _copy_save(a, b)
            a.unlink()

    def _free(p: Path, suffix: str) -> Path:
        cand, n = p.with_name(p.name + suffix), 2
        while cand.exists():
            cand, n = p.with_name(f"{p.name}{suffix}-{n}"), n + 1
        return cand
    try:
        if not dst.exists():
            _move(src, dst)
            return
        if dst.is_file() and dst.stat().st_size == src.stat().st_size and file_sha256(dst) == file_sha256(src):
            src.unlink()
            return
        if not dst.is_file():
            return
        low = src.name.lower()
        if low.endswith(".log") or low.endswith("_log.txt"):
            _move(src, dst) if src_wins else src.unlink()
            return
        if src_wins:
            os.replace(dst, _free(dst, ".old"))
            _move(src, dst)
        else:
            _move(src, _free(dst, f".from-{tag}"))
    except OSError:
        pass        # left where it is: the duplicate folder then stays, marked removed


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve() or (a.exists() and b.exists() and os.path.samefile(a, b))
    except OSError:
        return False


def _same_fs(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_dev == b.stat().st_dev
    except OSError:
        return False


def _copy_save(src: Path, dst: Path) -> None:
    import shutil
    shutil.copyfile(src, dst)


# ---- which layout a memory stick uses ------------------------------------------------------------
# The Settings choice is only the default for a new (empty) stick. A stick that already has games
# keeps the layout found on it, and a choice made for one stick is stored ON the stick
# (PSP/PSPURP.JSON), so it travels with the card between computers.

CARD_PREFS_FILE = "PSPURP.JSON"


class LayoutSource(str, Enum):
    CHOSEN = "chosen"        # picked for this memory stick
    DETECTED = "detected"    # found from the games already on it
    DEFAULT = "default"      # empty stick: the Settings default


def _prefs_path(card_root: Path) -> Optional[Path]:
    psp = cardmod.find_psp_dir(Path(card_root))
    return psp / CARD_PREFS_FILE if psp is not None else None


def read_card_layout_choice(card_root: Path) -> Optional[Layout]:
    p = _prefs_path(card_root)
    if p is None or not p.is_file():
        return None
    try:
        return Layout(json.loads(p.read_text(encoding="utf-8")).get("layout", ""))
    except (OSError, ValueError, AttributeError):
        return None


def write_card_layout_choice(card_root: Path, layout: Layout) -> None:
    p = _prefs_path(card_root)
    if p is None:
        raise SyncError("This memory stick has no PSP folder.")
    from . import psp_device
    data = psp_device._prefs(card_root, to_write=True)[1]        # (unreadable: raises, the other choices stay)
    data["layout"] = layout.value
    data["app"] = f"{APP_TAG} {APP_VERSION}"
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as e:
        raise SyncError("PSPURP couldn't save the choice on the memory stick. Is it write-protected?") from e


def detect_card_layout(card_root: Path) -> Optional[Layout]:
    """Layout of the games already on the stick (majority; ties → one icon per game). Standalone players (PICO-8,
    Bitsy, LÖVE) only count in the PSPURP layout: elsewhere they always have their own icon."""
    games = [g for g in scan_all_games(card_root) if not g.removed
             and (g.layout == Layout.PSPURP or not g.sys.standalone_only)]
    if not games:
        return None
    t = sum(1 for g in games if g.layout == Layout.PSPURP)
    return Layout.PSPURP if t > len(games) - t else Layout.PER_GAME


def resolve_card_layout(card_root: Path, default: Layout) -> tuple[Layout, LayoutSource]:
    chosen = read_card_layout_choice(card_root)
    if chosen is not None:
        return chosen, LayoutSource.CHOSEN
    found = detect_card_layout(card_root)
    if found is not None:
        return found, LayoutSource.DETECTED
    return default, LayoutSource.DEFAULT


@plancache.in_pass
def card_status_with_layout(library: Library, card_root: Path, default: Layout, collect_logs: bool = True):
    """(layout, source, CardStatus) in one worker call. Runs whenever a card is found (and after every sync), so it
    also copies the games' last-run logs into the library (read only; skipped with ``collect_logs=False``)."""
    layout, source = resolve_card_layout(card_root, default)
    status = card_status(library, card_root, layout)
    if collect_logs:
        from . import runlog
        runlog.collect_quietly(library, status, card_root)
    return layout, source, status
