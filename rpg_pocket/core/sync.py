"""Memory-stick sync: status per game, sync planning and safe execution.

Rules: files are copied to a temporary name and renamed, then verified by size + SHA-256.
Saves (``Save*.lsd``) are never deleted or overwritten. Folders without our ``rpgpocket.json``
manifest are never touched.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from . import card as cardmod
from . import images, names, pbp, paths
from .errors import Cancelled, RPGPocketError, SyncError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library, file_sha256, hash_index, now_iso
from .settings import Layout
from .version import APP_VERSION

MANIFEST = "rpgpocket.json"
LAUNCHER_DIR = "RPGPocket"
LAUNCHER_TITLE = "RPG Pocket"
SAVE_RE = re.compile(r"^save\d+\.lsd$", re.IGNORECASE)
PART_SUFFIX = ".rpgp-part"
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


def _cached_sha(p: Path) -> str:
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime_ns)
    if key not in _SHA_CACHE:
        _SHA_CACHE[key] = file_sha256(p)
    return _SHA_CACHE[key]


def staged_files(lib: Library, game_id: str, layout: Layout, engine: Optional[Path] = None) -> dict[str, StagedFile]:
    """Exactly what goes into the game's folder on the card for this layout."""
    gdir = lib.game_dir(game_id)
    out = {rel: StagedFile(gdir / rel, v[0], v[1]) for rel, v in lib.file_index(game_id).items()}
    if layout == Layout.PER_GAME:
        eb = lib.eboot_path(game_id, engine)
        out["EBOOT.PBP"] = StagedFile(eb, eb.stat().st_size, _cached_sha(eb))
    return out


def build_hash(files: dict[str, StagedFile], layout: Layout) -> str:
    return hash_index({r: [f.size, f.sha] for r, f in files.items()})[:32] + "-" + layout.value


def read_manifest(folder: Path) -> Optional[dict]:
    try:
        d = json.loads((Path(folder) / MANIFEST).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and d.get("app") == "RPG Pocket" else None
    except (OSError, ValueError):
        return None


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
    game_id: str
    title: str
    path: Path
    manifest: dict

    @property
    def layout(self) -> Layout:
        try:
            return Layout(self.manifest.get("layout", "per-game"))
        except ValueError:
            return Layout.PER_GAME

    @property
    def removed(self) -> bool:
        return bool(self.manifest.get("removed"))

    def saves(self) -> list[Path]:
        try:
            return sorted(p for p in self.path.iterdir() if p.is_file() and SAVE_RE.match(p.name))
        except OSError:
            return []


def scan_card(card_root: Path) -> list[CardGame]:
    """Every game folder on the card that has our manifest (both layouts)."""
    groot = cardmod.game_root(card_root)
    out: list[CardGame] = []
    if not groot.is_dir():
        return out
    dirs = [d for d in groot.iterdir() if d.is_dir()]
    launcher = next((d for d in dirs if d.name.lower() == LAUNCHER_DIR.lower()), None)
    if launcher is not None:
        dirs += [d for d in launcher.iterdir() if d.is_dir()]
    for d in sorted(dirs):
        m = read_manifest(d)
        if m and m.get("kind", "game") == "game" and m.get("game_id"):
            out.append(CardGame(m["game_id"], m.get("title", d.name), d, m))
    return out


@dataclass
class GameSync:
    state: SyncState
    card_game: Optional[CardGame] = None


@dataclass
class CardStatus:
    games: dict[str, GameSync] = field(default_factory=dict)        # library id -> state
    only_on_psp: list[CardGame] = field(default_factory=list)


def card_status(lib: Library, card_root: Path, layout: Layout, engine: Optional[Path] = None) -> CardStatus:
    engine = Path(engine or paths.engine_eboot())
    ever = pbp.engine_version(engine)
    on_card: dict[str, CardGame] = {}
    live_count: dict[str, int] = {}
    for cg in scan_card(card_root):
        prev = on_card.get(cg.game_id)
        if prev is None or (prev.removed and not cg.removed):
            on_card[cg.game_id] = cg
        if not cg.removed:
            live_count[cg.game_id] = live_count.get(cg.game_id, 0) + 1
    st = CardStatus()
    for rec in lib.games():
        cg = on_card.pop(rec.id, None)
        if cg is None or cg.removed:
            st.games[rec.id] = GameSync(SyncState.NOT_ON_PSP, cg)
            continue
        want = build_hash(staged_files(lib, rec.id, layout, engine), layout)
        ok = (cg.manifest.get("build_hash") == want and cg.layout == layout
              and cg.manifest.get("engine_version") == ever
              and live_count.get(rec.id, 0) == 1)  # two folders (interrupted layout switch): needs a sync
        st.games[rec.id] = GameSync(SyncState.SYNCED if ok else SyncState.OUTDATED, cg)
    st.only_on_psp = [cg for cg in on_card.values() if not cg.removed]
    return st


class ActionKind(str, Enum):
    COPY = "copy"        # new on the card
    UPDATE = "update"    # already there, changed files only
    REMOVE = "remove"    # delete our files, keep saves
    LAUNCHER = "launcher"  # install/refresh PSP/GAME/RPGPocket/EBOOT.PBP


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
    bytes_to_write: int = 0
    bytes_freed: int = 0


@dataclass
class SyncPlan:
    card_root: Path
    layout: Layout
    actions: list[SyncAction] = field(default_factory=list)
    free_bytes: int = 0

    @property
    def bytes_to_write(self) -> int:
        return sum(a.bytes_to_write for a in self.actions)

    @property
    def bytes_freed(self) -> int:
        return sum(a.bytes_freed for a in self.actions)

    @property
    def space_needed(self) -> int:
        """Net extra space the sync needs on the card."""
        return max(0, self.bytes_to_write - self.bytes_freed)

    @property
    def fits(self) -> bool:
        return self.space_needed + SPACE_MARGIN <= self.free_bytes or self.space_needed == 0

    @property
    def is_empty(self) -> bool:
        return not self.actions


def _child_ci(parent: Path, name: str) -> Optional[Path]:
    try:
        for c in parent.iterdir():
            if c.name.lower() == name.lower():
                return c
    except OSError:
        pass
    return None


def target_parent(card_root: Path, layout: Layout) -> Path:
    groot = cardmod.game_root(card_root)
    if layout == Layout.LAUNCHER:
        return _child_ci(groot, LAUNCHER_DIR) or groot / LAUNCHER_DIR
    return groot


def _pick_target(card_root: Path, layout: Layout, rec: GameRecord, reserved: set[str]) -> Path:
    parent = target_parent(card_root, layout)
    base = rec.launcher_folder if layout == Layout.LAUNCHER else rec.folder
    max_len = 40 if layout == Layout.LAUNCHER else 24
    taken = set(reserved)
    name = base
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
        taken.add(name.lower())
        name = names.dedupe(base, taken, max_len)


def _manifest(lib: Library, rec: GameRecord, files: dict[str, StagedFile], layout: Layout, engine: Path) -> dict:
    return {
        "app": "RPG Pocket", "kind": "game", "game_id": rec.id, "title": rec.title,
        "content_hash": rec.content_hash, "build_hash": build_hash(files, layout),
        "engine_version": pbp.engine_version(engine), "app_version": APP_VERSION, "layout": layout.value,
        "updated": now_iso(), "files": {r: [f.size, f.sha] for r, f in sorted(files.items())},
    }


def _launcher_action(lib: Library, card_root: Path, engine: Path) -> Optional[SyncAction]:
    dest = target_parent(card_root, Layout.LAUNCHER)
    cache = lib.root / "launcher"
    cache.mkdir(exist_ok=True)
    eb = cache / "EBOOT.PBP"
    ever = pbp.engine_version(engine)
    stamp = cache / "EBOOT.stamp"
    if not (eb.exists() and stamp.exists() and stamp.read_text() == ever):
        icon = images.to_png_bytes(images.text_card(LAUNCHER_TITLE, images.ICON0_SIZE))
        pic = images.to_png_bytes(images.text_card(LAUNCHER_TITLE, images.PIC1_SIZE))
        eb.write_bytes(pbp.brand_eboot(engine, LAUNCHER_TITLE, "RPGP00000", icon, pic))
        stamp.write_text(ever)
    sf = StagedFile(eb, eb.stat().st_size, _cached_sha(eb))
    m = read_manifest(dest) if dest.is_dir() else None
    cur = dest / "EBOOT.PBP"
    if m and m.get("kind") == "launcher" and m.get("sha") == sf.sha and cur.exists() and cur.stat().st_size == sf.size:
        return None
    a = SyncAction(ActionKind.LAUNCHER, "", LAUNCHER_TITLE, dest, copy={"EBOOT.PBP": sf})
    a.manifest = {"app": "RPG Pocket", "kind": "launcher", "sha": sf.sha, "engine_version": ever,
                  "app_version": APP_VERSION, "updated": now_iso()}
    a.bytes_to_write = sf.size
    a.bytes_freed = cur.stat().st_size if cur.exists() else 0
    return a


def plan_sync(lib: Library, card_root: Path, layout: Layout, game_ids: list[str] = (),
              remove_ids: list[str] = (), engine: Optional[Path] = None) -> SyncPlan:
    """Plan copying/updating ``game_ids`` onto the card and removing ``remove_ids`` (library or Only-on-PSP ids)."""
    engine = Path(engine or paths.engine_eboot())
    card_root = Path(card_root)
    if cardmod.find_psp_dir(card_root) is None:
        raise RPGPocketError("This memory stick has no PSP folder. Format it in the PSP first, or pick the right drive.")
    try:
        free = cardmod.card_from_path(card_root).free_bytes
    except RPGPocketError:
        free = 0
    plan = SyncPlan(card_root, layout, free_bytes=free)
    on_card: dict[str, CardGame] = {}
    all_live: dict[str, list[CardGame]] = {}
    for cg in scan_card(card_root):
        if cg.game_id not in on_card or on_card[cg.game_id].removed:
            on_card[cg.game_id] = cg
        if not cg.removed:
            all_live.setdefault(cg.game_id, []).append(cg)
    status = card_status(lib, card_root, layout, engine)
    reserved: set[str] = set()
    for gid in game_ids:
        rec = lib.get(gid)
        gs = status.games.get(gid)
        if gs and gs.state == SyncState.SYNCED:
            continue
        files = staged_files(lib, gid, layout, engine)
        dest = _pick_target(card_root, layout, rec, reserved)
        reserved.add(dest.name.lower())
        live = all_live.get(gid, [])
        here = [c for c in live if _same_dir(c.path, dest)]
        cg = here[0] if here else (live[0] if live else on_card.get(gid))
        a = SyncAction(ActionKind.UPDATE if (cg and not cg.removed) else ActionKind.COPY, gid, rec.title, dest)
        a.manifest = _manifest(lib, rec, files, layout, engine)
        same_place = cg is not None and _same_dir(cg.path, dest)
        old = dict(cg.manifest.get("files", {})) if (cg and same_place) else {}
        if cg is not None and not same_place:
            a.old_dir = cg.path
            a.old_files = dict(cg.manifest.get("files", {}))
            a.move_saves_from = cg.path
            a.bytes_freed += sum(v[0] for r, v in a.old_files.items() if not is_save(r))
        a.old_files = a.old_files or old
        for other in live:
            if other is not cg and not _same_dir(other.path, dest):
                ofiles = dict(other.manifest.get("files", {}))
                a.extra_old.append((other.path, ofiles))
                a.bytes_freed += sum(v[0] for r, v in ofiles.items() if not is_save(r))
        for rel, sf in files.items():
            on = dest / rel
            prev = old.get(rel)
            if prev and prev[0] == sf.size and prev[1] == sf.sha and on.is_file() and on.stat().st_size == sf.size:
                continue
            a.copy[rel] = sf
            a.bytes_to_write += sf.size
            if on.is_file():
                a.bytes_freed += on.stat().st_size
        for rel in old:
            if rel not in files and not is_save(rel):
                a.delete.append(rel)
                a.bytes_freed += old[rel][0]
        plan.actions.append(a)
    for gid in remove_ids:
        cg = on_card.get(gid)
        if cg is None or cg.removed:
            continue
        a = SyncAction(ActionKind.REMOVE, gid, cg.title, cg.path)
        a.old_files = dict(cg.manifest.get("files", {}))
        a.delete = [r for r in a.old_files if not is_save(r)]
        a.bytes_freed = sum(a.old_files[r][0] for r in a.delete)
        plan.actions.append(a)
    if layout == Layout.LAUNCHER and any(a.kind in (ActionKind.COPY, ActionKind.UPDATE) for a in plan.actions):
        la = _launcher_action(lib, card_root, engine)
        if la:
            plan.actions.insert(0, la)
    return plan


def _copy_verified(sf: StagedFile, dst: Path, cancel: Optional[CancelToken], on_bytes) -> None:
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


def _delete_managed(folder: Path, rels, keep_manifest: bool = False) -> None:
    for rel in rels:
        if is_save(rel):
            continue
        p = folder / rel
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            pass
    # prune empty sub-folders we created (never the save files)
    for d in sorted({(folder / r).parent for r in rels}, key=lambda x: len(x.parts), reverse=True):
        while d != folder and d.is_dir():
            try:
                d.rmdir()
            except OSError:
                break
            d = d.parent


def _remove_game_folder(folder: Path, files: dict, removed_manifest: dict) -> None:
    _delete_managed(folder, list(files))
    left = [p for p in folder.iterdir() if p.name != MANIFEST and not p.name.endswith(PART_SUFFIX)]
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
    for a in plan.actions:
        try:
            check(cancel)
            if a.kind == ActionKind.REMOVE:
                current[0] = f"Removing “{a.title}”…"
                rep(done_bytes[0] / total, current[0])
                removed = {"app": "RPG Pocket", "kind": "game", "game_id": a.game_id, "title": a.title,
                           "removed": True, "files": {}, "updated": now_iso()}
                _remove_game_folder(a.dest, a.old_files, removed)
            elif a.kind == ActionKind.LAUNCHER:
                current[0] = "Installing the RPG Pocket game picker…"
                a.dest.mkdir(parents=True, exist_ok=True)
                _copy_verified(a.copy["EBOOT.PBP"], a.dest / "EBOOT.PBP", cancel, on_bytes)
                write_manifest(a.dest, a.manifest)
            else:
                current[0] = f"Copying “{a.title}”…"
                rep(done_bytes[0] / total, current[0])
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
                for rel, sf in a.copy.items():
                    _copy_verified(sf, a.dest / rel, cancel, on_bytes)
                _delete_managed(a.dest, a.delete)
                olds = ([(a.old_dir, a.old_files)] if a.old_dir is not None else []) + list(a.extra_old)
                # the new copy is complete: mark it so before old copies go away (saves follow the game)
                write_manifest(a.dest, a.manifest)
                for old_dir, old_files in olds:
                    if not old_dir.is_dir():
                        continue
                    for s in old_dir.iterdir():
                        if s.is_file() and SAVE_RE.match(s.name) and not (a.dest / s.name).exists():
                            if _same_fs(s, a.dest):
                                os.replace(s, a.dest / s.name)
                            else:
                                _copy_save(s, a.dest / s.name)
                    removed = {"app": "RPG Pocket", "kind": "game", "game_id": a.game_id, "title": a.title,
                               "removed": True, "files": {}, "updated": now_iso()}
                    _remove_game_folder(old_dir, old_files, removed)
            res.done.append(a)
        except Cancelled:
            res.cancelled = True
            break
        except (OSError, RPGPocketError) as e:
            msg = str(e) if isinstance(e, RPGPocketError) else (
                "Writing to the memory stick failed. Is it still connected and not write-protected?")
            res.failed[a.title] = msg
    if plan.layout == Layout.PER_GAME and not res.cancelled:
        _remove_unused_launcher(plan.card_root)
    rep(1.0, "Sync finished." if not res.cancelled else "Sync cancelled.")
    return res


def _remove_unused_launcher(card_root: Path) -> None:
    """After switching back to one-icon-per-game: drop our game picker once no game is left under it."""
    d = _child_ci(cardmod.game_root(card_root), LAUNCHER_DIR)
    m = read_manifest(d) if d is not None else None
    if not m or m.get("kind") != "launcher":
        return
    try:
        if any(p.is_dir() for p in d.iterdir()):
            return
        eb = d / "EBOOT.PBP"
        if eb.is_file() and eb.stat().st_size and _cached_sha(eb) == m.get("sha"):
            eb.unlink()
        (d / MANIFEST).unlink(missing_ok=True)
        d.rmdir()   # only if nothing else (the user's own files) is left
    except OSError:
        pass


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
