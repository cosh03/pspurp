"""Godot games through PSPURP's Godot player (EXPERIMENTAL: always on, labelled so; SPEC work/godot-engine).

The game is converted on the PC by godot-psp's gdconvert (:mod:`pspurp.core.godot_convert`): a project folder, a
``.pck``, an executable with an embedded pck (Windows ``.exe``, Linux ``.x86_64``…), a web export (``index.pck``) or a
zip of any of these. Exports are first recovered into a project with GDRE Tools (downloaded once). The converter
refuses what the player can't run (Godot 4 C#, GDExtension, Godot 2, encrypted) with one plain sentence, and flags
games using features the player lacks ("Might not work").

The library keeps the game as added (``games/<id>/source``) so a converter update or another texture budget converts
it again (at the next sync, or at once from the options dialog). The card folder ``games/<id>/`` holds
``psp_assets.pak`` (+ big MP3s), ``godot.json``, ``icon.png``, ``gdrt.ini`` (the per-game options), ``controls.cfg``
and ``save/`` (user://); the shared player is ``players/godot/{EBOOT.PBP, rt.pak}``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

from .. import godot_convert as GC, godot_fix, swap_journal
from ..errors import Cancelled, PSPURPError, UnsupportedGameError
from ..report import CompatReport, Issue, Severity, human_size
from ..workdirs import work_dir
from .base import (OUTDATED, TOO_OLD, CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime,
                   folder_game_size, humanise_name, tidy_title, walk_files)

EXPERIMENTAL_NOTE = ("Godot support is experimental: PSPURP converts Godot 3 and 4 games for its own PSP player. 2D games "
                     "work best, 3D works in part. Games using Godot 4 C# or native plug-ins can't run, and some Godot "
                     "features aren't there yet.")
GDPC = b"GDPC"
EXE_EXTS = (".exe", ".x86_64", ".x86_32", ".arm64", ".arm32", ".64", ".32")
PROJECT = "project.godot"
SKIP_COPY = {".git", ".godot", ".import", "__macosx", ".svn", ".hg"}   # VCS + Godot's own import caches
MAX_PROJECT_DEPTH = 4
MAX_PCK_DEPTH = 6        # a macOS .app zip: <top>/Game.app/Contents/Resources/Game.pck
_LOCKS: dict[str, threading.Lock] = {}
# a finished conversion that couldn't be put in place (a file in use) is tried again after this, then after twice as long
# each time; after so many tries only for a new converter or budget, or when the user converts it again
INSTALL_RETRY_S, INSTALL_TRIES = 600, 5

_LOCKS_GUARD = threading.Lock()


# ---------------------------------------------------------------------------------------------- detection
def pck_at_start(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return f.read(4) == GDPC
    except OSError:
        return False


def has_embedded_pck(p: Path) -> bool:
    """An executable with a Godot pack appended (ends with u64 pck size + b"GDPC")."""
    try:
        size = Path(p).stat().st_size
        if size < 1024:
            return False
        with open(p, "rb") as f:
            f.seek(size - 12)
            tail = f.read(12)
    except OSError:
        return False
    if tail[8:] != GDPC:
        return False
    n = struct.unpack("<Q", tail[:8])[0]
    return 0 < n <= size - 12


def _project_name(project: Path) -> str:
    """``config/name`` of a project.godot ("" when none)."""
    try:
        text = project.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = re.search(r'(?m)^\s*config/name\s*=\s*"((?:[^"\\]|\\.)*)"', text)
    return m.group(1).replace('\\"', '"').strip() if m else ""


def _godot2(root: Path) -> bool:
    for p in walk_files(root, max_depth=MAX_PROJECT_DEPTH, limit=4000):
        if p.name == "engine.cfg":
            try:
                head = p.read_text(encoding="utf-8", errors="replace")[:4000]
            except OSError:
                continue
            if "[application]" in head and "main_scene" in head:
                return True
    return False


def find_input(root: Path) -> Optional[tuple[str, Path]]:
    """(kind project|pck|web|exe, the path gdconvert is given) of the Godot game under ``root``, or None."""
    root = Path(root)
    files = walk_files(root, max_depth=MAX_PCK_DEPTH, limit=20000)
    projects = [p for p in files if p.name == PROJECT and len(p.relative_to(root).parts) <= MAX_PROJECT_DEPTH + 1]
    if projects:
        best = min(projects, key=lambda p: (len(p.parts), str(p).lower()))
        return "project", best.parent
    packs = [p for p in files if p.suffix.lower() == ".pck" and pck_at_start(p)]
    if packs:
        web = [p for p in packs if any(q.suffix.lower() in (".html", ".htm") and q.parent == p.parent for q in files)]
        if web:
            return "web", min(web, key=lambda p: (p.name.lower() != "index.pck", len(p.parts)))
        # an executable with its own pack above every loose one is the game: packs a game loads at runtime
        # (load_resource_pack) sit in a subfolder (gdconvert source._dir picks the same; Project Kat's pack/*.pck)
        top = min(len(p.parts) for p in packs)
        exes = [p for p in files if p.suffix.lower() in EXE_EXTS and len(p.parts) < top and has_embedded_pck(p)]
        if exes:
            return "exe", min(exes, key=lambda p: (len(p.parts), -p.stat().st_size))
        return "pck", min(packs, key=lambda p: (len(p.parts), -p.stat().st_size))
    exes = [p for p in files if p.suffix.lower() in EXE_EXTS and has_embedded_pck(p)]
    if exes:
        return "exe", min(exes, key=lambda p: (len(p.parts), -p.stat().st_size))
    return None


def looks_like_godot_names(names: Iterable[str]) -> bool:
    """A file listing (zip table of contents) holding a Godot project or export (a .pck; an embedded one can't be
    seen from the names)."""
    for n in names:
        low = str(n).replace("\\", "/").lower()
        base = low.rsplit("/", 1)[-1]
        if base == PROJECT or base.endswith(".pck"):
            return True
    return False


def _converted_folder(root: Path) -> Optional[Path]:
    """A card / game folder this app converted before (psp_assets.pak + godot.json from gdconvert)."""
    cands = [root] + (sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else [])
    for d in cands:
        info = GC.read_info(d)
        if info.get("format") and info.get("abi") is not None and (d / GC.PAK).is_file():
            return d
    return None


def _game_lock(gdir: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(os.path.normcase(str(Path(gdir).resolve())), threading.Lock())


def _copy_source(src_root: Path, dst: Path, cancel=None) -> None:
    """The game as added → games/<id>/source (hard links where the file system allows)."""
    def ignore(d, names):
        return [n for n in names if n.lower() in SKIP_COPY]

    def link_or_copy(s, d):
        if cancel is not None and cancel.cancelled:
            raise Cancelled()
        try:
            os.link(s, d)
        except OSError:
            shutil.copy2(s, d)
        return d
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src_root, dst, ignore=ignore, copy_function=link_or_copy, symlinks=False)


class GodotSystem(GameSystem):
    id = "godot"
    label = "Godot (experimental)"
    long_label = "Godot"
    experimental = True
    experimental_note = EXPERIMENTAL_NOTE
    extensions = (".pck",)
    manifest_kind = "godot"
    prefers_store_cover = True       # the project icon is a small square: the itch cover is the better picture
    controls_hint = ("The game's own buttons and actions, as its Godot input map sets them; change them in the "
                     "controls editor (Godot actions).")
    saves_hint = "The game's saves (user://) are in the save folder of the game on the memory stick."
    settings_hint = ("Plays games made with Godot 3 and 4 (GDScript; Godot 3 C# when PSPURP's C# tools are set up): 2D "
                     "games best, simple 3D ones in part. Godot 4 C# and native plug-ins are refused; games using "
                     "features the player lacks are marked “Might not work”.")

    def own_name(self, gdir: Path) -> str:
        return str(GC.read_info(gdir).get("title") or "").strip()

    # ---- detection ----------------------------------------------------------------------------
    def detect(self, root: Path) -> Optional[Detected]:
        root = Path(root)
        found = find_input(root)
        if found is None:
            conv = _converted_folder(root)
            if conv is not None:
                title = str(GC.read_info(conv).get("title") or "") or humanise_name(conv.name)
                return Detected(self.id, conv, title, GC.PAK, extra={"converted": True})
            if _godot2(root):
                raise GC.refusal("unsupported:godot2")
            return None
        kind, inp = found
        if kind == "project":
            name = _project_name(inp / PROJECT)
            title, auto = (tidy_title(name, 60), False) if name else (humanise_name(inp.name), True)
        else:
            stem = inp.stem if inp.name.lower() != "index.pck" else (inp.parent.name if inp.parent != root else "")
            title, auto = humanise_name(stem or root.name), True
        top = root if kind != "project" else inp
        det = Detected(self.id, top, title, "", title_auto=auto,
                       extra={"kind": kind, "input": inp.relative_to(top).as_posix() if inp != top else "."})
        if kind == "web":
            det.notes.append("Taken from the game's browser version.")
        return det

    def detect_names(self, names: Iterable[str]) -> bool:
        return looks_like_godot_names(names)

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        f = Path(folder)
        info = GC.read_info(f)
        if not info or not (f / GC.PAK).is_file():
            return None
        title = str(info.get("title") or "") or humanise_name(f.name)
        return CardFolderInfo(self.id, title, GC.PAK, size_bytes=folder_game_size(f, self.is_card_extra))

    # ---- import -------------------------------------------------------------------------------
    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        gdir = Path(gdir)
        if det.extra.get("converted"):
            root = Path(det.root)
            names = [p.name for p in root.iterdir() if p.is_file() and not self.is_user_file(p.name)
                     and p.name.lower() not in ("eboot.pbp", "rt.pak", "pspurp.json")]       # the card's, see card_moves
            names += [r for r in GC.card_files(GC.read_info(root)) if "/" in r and ".." not in Path(r).parts
                      and not Path(r).is_absolute()]                                  # music next to the pack
            names += [f"{GC.PLAYER_DIR}/{n}" for n in GC.player_files(root)]
            for rel, src in {**{n: n for n in names}, **self.card_moves(root)}.items():
                if (root / src).is_file():
                    (gdir / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(root / src, gdir / rel)
            return Prepared(det.title, GC.PAK, ["Taken from a game PSPURP converted before (it can't be "
                                                "converted again: its original files aren't here)."],
                            title_auto=det.title_auto)
        kind, rel = str(det.extra.get("kind") or "project"), str(det.extra.get("input") or ".")
        entry = gdir.parent
        rep(0.0, "Keeping the game's files for later conversions…")
        src = GC.source_dir(gdir)
        _copy_source(Path(det.root), src, cancel)
        pd = GC.pc_dir(gdir)
        pd.mkdir(parents=True, exist_ok=True)
        (pd / "source.json").write_text(json.dumps({"input": rel, "kind": kind}), encoding="utf-8")
        gdre = None
        if kind != "project":
            gdre = GC.ensure_gdre(rep.sub(0.02, 0.15), cancel)
        with work_dir(entry / "convert-import") as tmp:
            info, out, choice = godot_fix.convert(src / rel if rel != "." else src, kind, gdir, tmp, gdre=gdre,
                                                  progress=rep.sub(0.15, 0.97), cancel=cancel)
            GC.install_output(out, gdir, info)
            godot_fix.note(gdir, choice)
        title, auto = det.title, det.title_auto
        name = str(info.get("title") or "").strip()
        if name.casefold() in ("source", "project", "fixed"):   # no name in the game: the converter gave its work folder's
            name = ""
        if name and (auto or not title):
            title, auto = tidy_title(name, 60), False
        notes = list(det.notes)
        ver = str(info.get("engine") or "") or (f"{info.get('godot')}.x" if info.get("godot") else "")
        notes.append(f"Converted for the PSP{f' (Godot {ver})' if ver else ''}: "
                     f"{human_size(int(info.get('card_bytes') or 0))} on the memory stick.")
        if info.get("verdict") == "warn":
            notes.append(f"{GC.WARN_TITLE}: {GC.warn_text(info)}")
        if not info.get("bytecode", True):
            notes.append("The game's scripts are stored as source (no bytecode compiler here): it starts a bit slower.")
        return Prepared(title, GC.PAK, notes, title_auto=auto)

    # ---- rebuilds -----------------------------------------------------------------------------
    def build_state(self, gdir: Path, rec=None) -> str:
        return GC.build_state(gdir)

    def rebuild_reason(self, state: str) -> str:
        return ("it was converted for another version of the Godot player and won't start on the PSP." if state == TOO_OLD
                else "a newer converter (or another texture budget) makes a better version.")

    own_player_names = GC.PLAYER_FILES

    def card_moves(self, folder: Path) -> dict[str, str]:
        return GC.card_player(folder)

    def fix_source(self, gdir: Path) -> Path | dict | None:
        if GC.player_files(gdir):
            return None
        return GC.source_dir(gdir) if GC.kept_source(gdir) is not None else GC.source_files_away(gdir)

    def _reconvert_due(self, gdir: Path) -> bool:
        """An older converter (or another texture budget) made it, its source is kept, the converter is here and
        no reconvert failed for this converter + budget yet. Never a game with its own player (GC.reconvert)."""
        if GC.player_files(gdir) or not GC.build_state(gdir) or GC.kept_source(gdir) is None or not GC.available():
            return False
        return not self._failed_already(gdir)

    def away_due(self, gdir: Path) -> bool:
        """The same for a game whose original is kept in another folder: no sync does it, the owner is told
        (originals_store.to_convert). That folder isn't looked at."""
        gdir = Path(gdir)
        return bool(not GC.player_files(gdir) and GC.build_state(gdir) and GC.source_away(gdir) and GC.available()
                    and not self._failed_already(gdir))

    @staticmethod
    def _failed_already(gdir: Path) -> bool:
        """A reconvert failed for this converter + budget, and it isn't time for another try."""
        key = GC.convert_key(gdir)
        try:
            failed = json.loads((GC.pc_dir(gdir) / "reconvert-failed.json").read_text(encoding="utf-8"))
            if failed.get("key") != key:
                return False
            at, n = failed.get("install_failed"), int(failed.get("tries") or 1)
            return not (at is not None and n < INSTALL_TRIES
                        and abs(time.time() - float(at)) > INSTALL_RETRY_S * 2 ** (n - 1))
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    @staticmethod
    def _install_tries(note: Path, key: str) -> int:
        """Installs of this converter + budget that failed so far."""
        try:
            d = json.loads(note.read_text(encoding="utf-8"))
            return int(d.get("tries") or 0) if d.get("key") == key else 0
        except (OSError, ValueError, TypeError, AttributeError):
            return 0

    def card_copies_due(self, gdir: Path) -> Optional[str]:
        return "convert again (newer converter or another texture budget)" if self._reconvert_due(Path(gdir)) else None

    def prepare_card_copies(self, gdir: Path, progress=None, cancel=None) -> None:
        """A game an older converter made (or with another texture budget) is converted again from its kept source
        before a sync plans it. A failed reconvert is remembered per converter + budget (not retried every plan)."""
        gdir = Path(gdir)
        if not self._reconvert_due(gdir):
            return
        failed = GC.pc_dir(gdir) / "reconvert-failed.json"
        key = GC.convert_key(gdir)
        lock = _game_lock(gdir)
        if not lock.acquire(blocking=False):
            return
        try:
            if gdir.parent.name in swap_journal.settle(gdir.parent.parent.parent):
                return          # an earlier swap isn't put back yet (not one more failed try: nothing was tried)
            if progress:
                progress(0.0, "Converting a Godot game again (newer converter)…")
            GC.reconvert(gdir, progress, cancel)
            failed.unlink(missing_ok=True)
        except Cancelled:
            raise
        except (PSPURPError, OSError) as e:
            try:
                failed.parent.mkdir(parents=True, exist_ok=True)
                note = {"key": key, "error": str(e)}
                if isinstance(e, GC.InstallError):
                    note.update(install_failed=time.time(), tries=self._install_tries(failed, key) + 1)
                failed.write_text(json.dumps(note), encoding="utf-8")
            except OSError:
                pass
        finally:
            lock.release()

    def card_copy_problem(self, gdir: Path) -> Optional[str]:
        gdir = Path(gdir)
        if gdir.is_dir() and not (gdir / GC.PAK).is_file():      # never "deleted here, so delete it there"
            return (f"its game file ({GC.PAK}) is missing on this PC, so its copy on the PSP was left as it is. Add the "
                    "game again to get it back.")
        if GC.player_damaged(gdir):
            return "its own Godot player (the player folder of the game) is damaged. Add the game again."
        if GC.build_state(gdir) != TOO_OLD:
            return None
        if GC.own_player(gdir):
            return "it was converted for another version of the Godot player than the one in its player folder."
        try:
            err = json.loads((GC.pc_dir(gdir) / "reconvert-failed.json").read_text(encoding="utf-8")).get("error")
        except (OSError, ValueError, AttributeError):
            err = ""
        away = GC.source_away(gdir)
        if away and not GC.player_files(gdir) and not self._failed_already(gdir):     # (a sync doesn't get it from there)
            return ("it was converted for another version of the Godot player. Press Rebuild on the game's page while "
                    f"the disk with its original files is connected ({away}), then sync again.")
        return ("it was converted for another version of the Godot player and couldn't be converted again"
                + (f" ({err})" if err else "") + ".")

    # ---- details ------------------------------------------------------------------------------
    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        info = GC.read_info(gdir)
        rep.issues.append(Issue(Severity.WARNING, "godot_experimental", EXPERIMENTAL_NOTE))
        if info.get("verdict") == "warn":
            rep.issues.append(Issue(Severity.WARNING, "godot_might_not_work", f"{GC.WARN_TITLE}. {GC.warn_text(info)}",
                                    [str(m) for m in (info.get("missing") or [])][:60]))
        detail = []
        if info.get("engine") or info.get("godot"):
            detail.append(f"Godot {info.get('engine') or str(info.get('godot')) + '.x'}")
        vp = info.get("viewport")
        if isinstance(vp, list) and len(vp) == 2:
            detail.append(f"{vp[0]}x{vp[1]} shown at 480x272")
        b = GC.built_budget(info)
        if b:
            detail.append(f"texture budget {b} MB")
        if detail:
            rep.issues.append(Issue(Severity.INFO, "godot_info", "Converted for the PSP's Godot player.", detail))
        note = GC.needs_reconvert_note(GC.build_state(gdir), GC.source_away(gdir))
        if note:
            rep.issues.append(Issue(Severity.WARNING, "godot_reconvert", note))
        return rep

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        p = Path(gdir) / GC.ICON
        return p if p.is_file() else None

    def pickable_images(self, gdir: Path) -> list[Path]:
        p = self.title_screen(gdir)
        return [p] if p is not None else []

    # ---- PSP side ----------------------------------------------------------------------------
    def engine_eboot(self) -> Path:
        return bundled_runtime("godot", "EBOOT.PBP")

    def game_engine(self, gdir: Path) -> Path:
        return GC.own_player(gdir).get("EBOOT.PBP") or self.engine_eboot()

    def own_player_files(self, gdir: Optional[Path] = None) -> dict[str, Path]:
        p = GC.own_player(gdir).get("rt.pak") or bundled_runtime("godot", "rt.pak")
        return {"rt.pak": p} if p.is_file() else {}

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title}

    def after_install(self, folder: Path) -> None:
        (Path(folder) / "save").mkdir(exist_ok=True)

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        d = Path(folder) / "save"
        if not d.is_dir():
            return []
        return [SaveFile("save/" + p.relative_to(d).as_posix(), p) for p in sorted(d.rglob("*")) if p.is_file()]

    def is_card_extra(self, rel: str) -> bool:
        return rel.lower() == "rt.pak" or super().is_card_extra(rel)    # the per-game layout's copy of the runtime

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower().replace("\\", "/")
        return (low.startswith(("save/", "log/")) or low in ("lastrun.log", "native_log.txt")
                or low.endswith(".log"))


GODOT = GodotSystem()
