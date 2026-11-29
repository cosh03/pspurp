""""Export for PSP": write the exact PSP/GAME/... tree to a folder or .zip, plus READ-ME.txt."""
from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from typing import Optional

from . import paths, runtimes, sync, systems, tuprp
from .errors import RPGPocketError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import Library
from .settings import Layout

README = """RPG Pocket - games for your PSP
================================

How to put these games on your PSP:

1. Connect your PSP to the computer (Settings > USB Connection) or put its
   memory stick in a card reader.
2. Copy the "PSP" folder from here to the TOP (root) of the memory stick.
   If the computer asks, choose to merge folders / replace files.
3. Disconnect safely ("Eject" / "Safely Remove"), then on the PSP open
   Game > Memory Stick.

Games in this export:
{games}
{layout_note}
Your saves are kept: copying never removes Save files already on the PSP.
"""


def _entries(lib: Library, ids: list[str], layout: Layout, engine: Path) -> list[tuple[str, sync.StagedFile]]:
    """(archive path, file) list for the whole export, including manifests (as None-src entries)."""
    out = []
    used: set[str] = set()
    for gid in ids:
        rec = lib.get(gid)
        parent, name = _place(rec, layout)
        if (parent + name).lower() in used:
            raise RPGPocketError("Two games would use the same folder name.")
        used.add((parent + name).lower())
        for rel, sf in sorted(sync.staged_files(lib, gid, layout, engine).items()):
            out.append((parent + name + "/" + rel, sf))
    return out


def _place(rec, layout: Layout) -> tuple[str, str]:
    """(parent path, folder name) of a game in the export tree, for its effective layout."""
    gl = sync.game_layout(rec, layout)
    if gl == Layout.TUPRP:
        return f"PSP/GAME/{tuprp.TUPRP_DIR}/{tuprp.GAMES_DIR}/", tuprp.card_id(rec.id)
    parent = "PSP/GAME/" + (sync.LAUNCHER_DIR + "/" if gl == Layout.LAUNCHER else "")
    return parent, (rec.launcher_folder if gl == Layout.LAUNCHER else rec.folder)


def _tuprp_entries(lib: Library, ids: list[str], engine: Path) -> tuple[list, dict, dict]:
    """(files, manifests, texts) of PSP/GAME/TUPRP for an export: launcher, players, covers, index.json."""
    base = f"PSP/GAME/{tuprp.TUPRP_DIR}/"
    recs = [lib.get(g) for g in ids]
    entries, all_files = [], {}
    for rel, src in tuprp.base_sources({r.system for r in recs}, engine).items():
        sf = sync.StagedFile(src, src.stat().st_size, sync._cached_sha(src))
        entries.append((base + rel, sf))
        all_files[rel] = [sf.size, sf.sha]
    games = []
    for rec in sorted(recs, key=lambda r: r.title.lower()):
        gid = tuprp.card_id(rec.id)
        games.append(tuprp.index_entry(gid, rec.system, rec.title, rec.rom, rec, lib.game_dir(rec.id)))
        cp = tuprp.cover_path(lib, rec)
        entries.append((base + f"{tuprp.COVERS_REL}/{gid}.png", sync.StagedFile(cp, cp.stat().st_size, sync._cached_sha(cp))))
    bp = tuprp.BasePlan(Path("."), all_files=all_files)
    manifests = {base + tuprp.MANIFEST: bp.manifest()}
    texts = {base + tuprp.INDEX_REL: tuprp.index_text({"version": tuprp.INDEX_VERSION, "games": games})}
    return entries, manifests, texts


def export_for_psp(lib: Library, game_ids: list[str], dest: Path, layout: Layout, as_zip: bool = False,
                   engine: Optional[Path] = None, progress: Optional[ProgressFn] = None,
                   cancel: Optional[CancelToken] = None) -> Path:
    """Write the games as a ready-to-copy ``PSP/`` tree. ``dest`` is a folder, or the .zip file path."""
    if not game_ids:
        raise RPGPocketError("Pick at least one game to export.")
    engine = Path(engine or paths.engine_eboot())
    rep = Reporter(progress)
    entries = _entries(lib, game_ids, layout, engine)
    manifests: dict[str, dict] = {}
    texts: dict[str, str] = {}
    for gid in game_ids:
        rec = lib.get(gid)
        files = sync.staged_files(lib, gid, layout, engine)
        parent, name = _place(rec, layout)
        manifests[parent + name + "/" + sync.MANIFEST] = sync._manifest(lib, rec, files, layout, engine)
    if any(lib.get(g).system in systems.RETRO_IDS for g in game_ids):
        rt_entries, texts = runtimes.export_entries()
        entries = [(arc, sync.StagedFile(rf.src, rf.size, rf.sha)) for arc, rf in rt_entries] + entries
    if layout == Layout.LAUNCHER and any(sync.game_layout(lib.get(g), layout) == Layout.LAUNCHER for g in game_ids):
        tmp_card = lib.tmp_dir / "export-launcher"
        la = sync._launcher_action(lib, tmp_card, engine)
        if la:
            entries.insert(0, (f"PSP/GAME/{sync.LAUNCHER_DIR}/EBOOT.PBP", la.copy["EBOOT.PBP"]))
            manifests[f"PSP/GAME/{sync.LAUNCHER_DIR}/{sync.MANIFEST}"] = la.manifest
    if layout == Layout.TUPRP:
        t_entries, t_manifests, t_texts = _tuprp_entries(lib, game_ids, engine)
        entries = t_entries + entries
        manifests.update(t_manifests)
        texts = {**texts, **t_texts}
    titles = "\n".join(f"  - {lib.get(g).title} ({lib.get(g).sys.label})" for g in game_ids)
    note = ("\nThe games are in PSP/GAME/RPGPocket. On the PSP start \"RPG Pocket\" and pick a game.\n"
            if layout == Layout.LAUNCHER else
            "\nThe games are in PSP/GAME/TUPRP. On the PSP start \"TUPRP\" and pick a game by its cover.\n"
            if layout == Layout.TUPRP else "\nEach game shows up as its own icon on the PSP.\n")
    if any(sync.game_layout(lib.get(g), layout) == Layout.PER_GAME for g in game_ids) and layout == Layout.LAUNCHER:
        note += "PICO-8, Bitsy and LOVE games always get their own icon (PSP/GAME/<game>).\n"
    if any(lib.get(g).system in systems.RETRO_IDS for g in game_ids):
        note += ("\nRetroArch 1.21.0 (PSP/GAME/RetroArch) is included for the Game Boy / GBA / NES games, with the "
                 "settings it needs in PSP/RETROARCH. If your memory stick already has RetroArch, let the copy "
                 "replace it: version 1.22.2 cannot start games on a real PSP.\n")
    readme = README.format(games=titles, layout_note=note).replace("\n", "\r\n")
    total = sum(sf.size for _, sf in entries) or 1
    done = 0
    dest = Path(dest)
    if as_zip:
        if dest.suffix.lower() != ".zip":
            dest = dest.with_suffix(".zip")
        tmp = dest.with_name(dest.name + ".part")
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                z.writestr("READ-ME.txt", readme)
                for arc, sf in entries:
                    check(cancel)
                    z.write(sf.src, arc)
                    done += sf.size
                    rep(done / total, "Writing the zip file…")
                for arc, m in manifests.items():
                    z.writestr(arc, json.dumps(m, indent=1, ensure_ascii=False))
                for arc, text in texts.items():
                    z.writestr(arc, text)
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    else:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "READ-ME.txt").write_text(readme, encoding="utf-8", newline="")
        for arc, sf in entries:
            check(cancel)
            t = dest / arc
            t.parent.mkdir(parents=True, exist_ok=True)
            with open(sf.src, "rb") as s, open(t, "wb") as d:
                while True:
                    b = s.read(1 << 20)
                    if not b:
                        break
                    d.write(b)
            done += sf.size
            rep(done / total, "Copying files…")
        for arc, m in manifests.items():
            t = dest / arc
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(json.dumps(m, indent=1, ensure_ascii=False), encoding="utf-8")
        for arc, text in texts.items():
            t = dest / arc
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(text, encoding="utf-8", newline="")
    rep(1.0, "Export finished.")
    return dest
