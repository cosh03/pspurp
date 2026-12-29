#!/usr/bin/env python3
"""Upgrade rehearsal: an older PSPURP makes a library and a memory stick, this one takes them over.

    git archive v0.6.1 | tar x -C /tmp/old
    python packaging/upgrade_check.py /tmp/old /tmp/work [--layout pspurp|per-game]

Every stage runs in its own process with that version's own code and players; the memory stick is a folder (USB
drive) or the fake PSP behind the link. Games are made here, nothing is downloaded. Linux, needs ffmpeg and PySide6.
Prints what the user sees and "FAIL" lines; exit 1 when something was lost. Not a pytest file: it needs the old tree.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve()
FAILS: list[str] = []


def ok(cond, what: str) -> bool:
    print(("ok    " if cond else "FAIL  ") + what)
    if not cond:
        FAILS.append(what)
    return bool(cond)


def tree(root: Path) -> dict[str, str]:
    root = Path(root)
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def load(work: Path, name: str):
    return json.loads((work / f"{name}.json").read_text(encoding="utf-8"))


def store(work: Path, name: str, data) -> None:
    (work / f"{name}.json").write_text(json.dumps(data, indent=1, sort_keys=True, default=str), encoding="utf-8")


# ---------------------------------------------------------------------------------------------- the games (this tree)
def make_games(work: Path) -> None:
    sys.path.insert(0, str(HERE.parent.parent / "tests"))
    import test_ags
    import test_systems as ts
    import test_tic80
    from conftest import make_game
    from test_renpy import make_novel
    src = work / "src"
    src.mkdir()

    def pack(folder: Path, to: Path) -> None:
        with zipfile.ZipFile(to, "w") as z:
            for p in sorted(folder.rglob("*")):
                if p.is_file():
                    z.write(p, p.relative_to(folder.parent).as_posix())
    make_game(src / "Tiny Quest", "Tiny Quest")
    make_game(src / "Café Quest", "Café Quest", is_2003=True, refs=("Hero1",))
    for name in ("Tiny Novel", "Lost Novel"):
        root = src / "tmp" / name
        make_novel(root)
        opt = root / "game" / "options.rpy"
        opt.write_text(opt.read_text("utf-8").replace("Tiny Novel", name), encoding="utf-8")
        pack(root, src / f"{name}.zip")
    ts.love_folder(src / "Spectral")
    (src / "Jammer").mkdir()
    (src / "Jammer" / "Jammer.exe").write_bytes(test_ags.fake_exe(test_ags.LIB))
    (src / "Jammer" / "acsetup.cfg").write_text("[misc]\ndatafile=Jammer.exe\ntitletext=Jammer\n")
    ts.p8_png(src / "hop.p8.png")
    (src / "star_hop.tic").write_bytes(test_tic80.cart())
    ts.bitsy_html(src / "pines.html")
    (src / "Tiny Adventure.gb").write_bytes(ts.gb_rom())
    (src / "Tiny Colour.gbc").write_bytes(ts.gb_rom(b"TINY COLOUR"))
    (src / "Goodboy.gba").write_bytes(ts.gba_rom())
    (src / "Tiny Nes.nes").write_bytes(b"NES\x1a\x02\x01" + bytes(10) + bytes(range(256)) * 160)
    from PIL import Image
    for n, c in (("own-cover", (10, 120, 60)), ("other-cover", (150, 20, 120))):
        im = Image.new("RGB", (460, 215), c)
        im.paste((250, 250, 250), (60, 40, 200, 160))
        im.save(work / f"{n}.png")


ORDER = ["Tiny Quest", "Café Quest", "Tiny Novel.zip", "Lost Novel.zip", "Spectral", "Jammer", "hop.p8.png",
         "star_hop.tic", "pines.html", "Tiny Adventure.gb", "Tiny Colour.gbc", "Goodboy.gba", "Tiny Nes.nes"]


# ---------------------------------------------------------------------------------------------- helpers (either tree)
def open_all(work: Path):
    from pspurp.core.library import Library
    from pspurp.core.settings import Settings
    s = Settings.load()
    try:
        from pspurp.core.library import open_library
        return s, open_library(s)
    except ImportError:
        return s, Library(s.library_path)


def model(lib, s):
    from pspurp.core.pending import PendingChanges
    return PendingChanges(lib, s)


def show(m) -> list[dict]:
    out = []
    for g in m.groups():
        print(f"  [{g.title}]")
        for i in g.items:
            out.append({"group": g.title, "key": i.key, "title": i.title, "detail": i.detail, "on": i.selected,
                        "blocked": i.blocked, "rebuild": i.rebuild, "bytes": i.bytes, "game_id": i.game_id})
            print(f"   {'[x]' if i.selected else '[ ]'} {i.title}: {i.detail}"
                  + (f" | blocked: {i.blocked}" if i.blocked else "") + (f" | rebuild: {i.rebuild}" if i.rebuild else ""))
    t = m.totals()
    print(f"  totals: {t.count} selected, {t.bytes_needed} bytes needed, fits={t.fits}, up to date={t.up_to_date}")
    for g in m.on_psp:
        if g.note or g.rebuild:
            print(f"  on PSP: {g.title}: {g.note} {g.rebuild}")
    return out


def run_sync(m, keys=None):
    assert m.wait_idle(120)
    started = m.sync(keys)
    assert m.wait_idle(300)
    r = m.last_outcome
    print(f"  sync started={started}: written={r.written if r else None} failed={r.failed if r else None}"
          f" files={r.failed_files if r else None} cancelled={r.cancelled if r else None}")
    return r


def record_facts(lib) -> dict:
    from pspurp.core import controls
    out = {}
    for r in lib.games():
        e = lib.entry_dir(r.id)
        out[r.id] = {"title": r.title, "system": r.system, "notes": r.notes, "psp_sync": r.psp_sync, "folder": r.folder,
                     "added": r.added, "disc_id": r.disc_id, "controls": r.controls, "itch_url": r.itch_url,
                     "icon_box": r.icon_box, "files_state": r.files_state, "source": r.source,
                     "icon": hashlib.sha256(lib.icon0_path(r.id).read_bytes()).hexdigest(),
                     "pic": hashlib.sha256(lib.pic1_path(r.id).read_bytes()).hexdigest() if lib.pic1_path(r.id).is_file() else "",
                     "map": [x for x in (controls.controls_text(lib, r) or "").splitlines() if not x.startswith("name =")],
                     "saves": tree(e / "saves") if (e / "saves").is_dir() else {}}
    return out


def saves_of(lib, card: Path) -> dict:
    """{game id: {name: sha}} of the saves on the card, found the way the app finds them."""
    from pspurp.core import saves, sync
    out = {}
    for r in lib.games():
        cg = sync.locate_game(lib, r.id, card)
        if cg is not None:
            out[r.id] = {f.label: hashlib.sha256(f.path.read_bytes()).hexdigest()
                         for f in r.sys.save_files(cg.path, card, r.rom)}
    return out


SAVE_FILES = {"rpgmaker": ["Save01.lsd", "Save02.lsd"], "renpy": ["saves/1.sav", "saves/persistent.bin"],
              "love": ["save/progress.lua"], "ags": ["saves/agssave.001"], "pico8": [], "tic80": ["star_hop.pmem"],
              "bitsy": []}


def play(lib, card: Path, what: str) -> None:
    """The PSP's side: players write saves, the launcher its state."""
    from pspurp.core import sync
    for r in lib.games():
        cg = sync.locate_game(lib, r.id, card)
        if cg is None:
            continue
        names = [cg.path / n for n in SAVE_FILES.get(r.system, [])]
        if r.system == "pico8":
            names = [cg.path.parent.parent / "players" / "pico8" / "cdata" / "hop.p8d.txt"] \
                if (cg.path.parent.parent / "players").is_dir() else [cg.path / "cdata" / "hop.p8d.txt"]
        if r.system in ("gb", "gbc", "gba", "nes"):
            ra = card / "PSP" / "GAME" / "RetroArch"
            names = [ra / "SAVEFILES" / (Path(r.rom).stem + ".srm"), ra / "SAVESTATES" / (Path(r.rom).stem + ".state")]
        for i, p in enumerate(names):
            if what == "later" and i:
                continue                       # only the first save of each changed after the backup
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(f"{what} {r.id} {p.name}".encode() * 40)
    base = card / "PSP" / "GAME" / "PSPURP"
    if base.is_dir() and what == "first":
        (base / "state.txt").write_text("sort=recent\nclock_sync=1\nlast=x\nview=grid\n")
        (card / "PSP" / "PSPURP").mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------------------------- the old version
def stage_old(work: Path, card: Path, layout: str) -> None:
    from pspurp.core import controls, import_game, saves, storage
    from pspurp.core.settings import Layout, Settings
    s = Settings()
    s.layout = Layout(layout)
    s.library_dir = str(work / "Library")
    s.auto_rtp = s.check_updates = False
    s.psp_clock_sync = False
    s.save()
    s, lib = open_all(work)
    ids = {}
    for n in ORDER:
        r = import_game(work / "src" / n, lib)
        ids[n] = r.id
        print(f"  {n}: {r.system} “{r.title}” {r.id}")
    lib.set_title(ids["Tiny Quest"], "My Quest: Ünique")
    lib.set_notes(ids["Tiny Novel.zip"], "read with sound")
    lib.set_icon(ids["Tiny Novel.zip"], work / "own-cover.png", (0, 0, 400, 200))
    lib.set_background(ids["Tiny Novel.zip"], work / "other-cover.png")
    lib.set_icon(ids["hop.p8.png"], work / "other-cover.png")
    lib.get(ids["pines.html"]).psp_sync = False                # "Keep on PC only"
    for n in ("Tiny Quest", "Tiny Novel.zip", "Spectral", "hop.p8.png", "star_hop.tic", "Jammer"):
        r = lib.get(ids[n])
        eng = controls.engine_for_system(r.system)
        if not eng:
            continue
        m = controls.find_preset(controls.DEFAULT_PRESET[eng], lib, eng)
        m = controls._copy(m)
        m.preset = m.id
        a, b = m.get("cross"), m.get("circle")
        m.set("cross", b)
        m.set("circle", a)
        controls.set_mapping(lib, r.id, m)
        print(f"  controls {n}: {r.controls}")
    lib.save()
    m = model(lib, s)
    m.usb_connected(card)
    assert m.wait_idle(120)
    show(m)
    r = run_sync(m)
    assert not r.failed and not r.failed_files, r.failed
    m.close()
    play(lib, card, "first")
    got = saves.backup_all(lib, card)
    print("  backed up:", sum(1 for v in got.values() if v))
    play(lib, card, "later")
    storage.free_up(lib, ids["Tiny Nes.nes"], "none")
    # the original download of one visual novel is gone
    (work / "src" / "Lost Novel.zip").unlink()
    store(work, "ids", ids)
    store(work, "records-old", record_facts(lib))
    store(work, "saves-old", saves_of(lib, card))
    store(work, "card-old", tree(card))


# ---------------------------------------------------------------------------------------------- this version
def same_records(work: Path, lib, title: str) -> None:
    old, new = load(work, "records-old"), record_facts(lib)
    ok(set(old) <= set(new), f"{title}: every game is still listed")
    for gid, o in old.items():
        n = json.loads(json.dumps(new.get(gid, {}), default=str))
        for k in o:
            if k == "saves":
                lost = {f for f, h in o[k].items() if n.get(k, {}).get(f) != h}
                ok(not lost, f"{title}: {o['title']}: old backups unchanged {sorted(lost)}")
            elif n.get(k) != o[k]:
                ok(False, f"{title}: {o['title']}: {k} {o[k]!r} -> {n.get(k)!r}")


def same_saves(work: Path, lib, card: Path, title: str) -> None:
    old, new = load(work, "saves-old"), saves_of(lib, card)
    new = {g: v for g, v in new.items() if g in old}      # (without the games stage_more added)
    ok(old == new, f"{title}: saves on the card byte for byte the same ({sum(map(len, old.values()))} files)"
       + ("" if old == new else " " + str({g: (old.get(g), new.get(g)) for g in old if old.get(g) != new.get(g)})))


def stage_open(work: Path, card: Path, layout: str) -> None:
    s, lib = open_all(work)
    ok(s.layout.value == layout and not s.check_updates, "settings kept")
    same_records(work, lib, "opened")
    from pspurp.core.systems import base
    for r in lib.games():
        g = lib.game_dir(r.id)
        print(f"  {r.system:9} {r.title:20} state={base.build_state_of(r, g)!r} refused={r.sys.refused(g, r)!r} "
              f"source={base.rebuild_source(r)!r}\n            hint={base.rebuild_hint(r, g)!r}")


def players_match(card: Path) -> None:
    from pspurp.core import paths, pspurp
    base = card / "PSP" / "GAME" / "PSPURP"
    if (base / "players").is_dir():
        for d in sorted((base / "players").iterdir()):
            src = pspurp.player_sources(d.name, paths.engine_eboot())
            bad = [rel for rel, p in src.items() if p.is_file() and (
                not (d / rel).is_file() or (d / rel).read_bytes() != p.read_bytes())]
            ok(not bad, f"player {d.name}: this version's files on the card {bad[:4]}")
        waiting = card / "PSP/PSPURP/pending/EBOOT.PBP"      # (over the link: the running launcher puts it in place)
        ok((waiting if waiting.is_file() else base / "EBOOT.PBP").read_bytes() == pspurp.launcher_eboot().read_bytes(),
           "launcher: this version's" + (" (waits for the launcher)" if waiting.is_file() else ""))


def stage_sync(work: Path, card: Path, layout: str) -> None:
    s, lib = open_all(work)
    m = model(lib, s)
    m.usb_connected(card)
    assert m.wait_idle(300)
    print("first plan:")
    store(work, "plan-first", show(m))
    r = run_sync(m)
    ok(r and not r.failed and not r.failed_files, "first sync without a failure")
    print("second plan:")
    second = show(m)
    ok(not [i for i in second if i["on"]], "second sync has nothing to do")
    m.close()
    m = model(lib, s)
    m.usb_connected(card)
    assert m.wait_idle(300)
    print("after a restart:")
    ok(not [i for i in show(m) if i["on"]], "nothing to do after a restart")
    m.close()
    same_saves(work, lib, card, "synced")
    same_records(work, lib, "synced")
    players_match(card)
    odd = [p for p in tree(card) if any(t in p for t in (".part", ".new", ".old", ".upd", ".tmp", "trash"))]
    ok(not odd, f"no half files or leftovers on the card {odd[:6]}")
    gone = sorted(set(load(work, "card-old")) - set(tree(card)))
    print(f"  files of the old version no longer on the card: {len(gone)} {gone[:12]}")
    ok((card / "PSP/GAME/PSPURP/state.txt").read_bytes().startswith(b"sort=recent")
       if layout == "pspurp" else True, "the launcher's own state kept")
    from pspurp.core import saves
    saves.backup_all(lib, card)
    for gid, fs in saves_of(lib, card).items():
        have = {h for b in saves.list_backups(lib, gid) for h in tree(b.path).values()}
        ok(set(fs.values()) <= have, f"{lib.get(gid).title}: a backup now holds each save")


def stage_rebuild(work: Path, card: Path, layout: str) -> None:
    from pspurp.core import storage
    from pspurp.core.errors import PSPURPError
    s, lib = open_all(work)
    for r in list(lib.games()):
        if r.system != "renpy":
            continue
        try:
            storage.rebuild(None, lib, r.id)
        except PSPURPError as e:
            print(f"  rebuild {r.title} without its download: {e}")
        for name in ("Lost Novel.zip", "Tiny Novel.zip"):
            z = work / "src" / name
            if not z.is_file():
                print(f"  {name}: the download is gone")
                continue
            try:
                storage.rebuild(None, lib, r.id, path=z)
                ok(z.stem == r.title, f"{r.title} rebuilt from {name}")
            except PSPURPError as e:
                ok(z.stem != r.title, f"{r.title} not rebuilt from {name}: {e}")
    same_records(work, lib, "rebuilt")
    m = model(lib, s)
    m.usb_connected(card)
    assert m.wait_idle(300)
    show(m)
    r = run_sync(m)
    ok(r and not r.failed, "sync after the rebuild")
    ok(not [i for i in show(m) if i["on"]], "nothing to do after it")
    m.close()
    same_saves(work, lib, card, "rebuilt")


def stage_link(work: Path, card: Path, layout: str) -> None:
    """The PSP itself, with what the old version left on it: no room, a crash in the first sync, then the rest."""
    sys.path.insert(0, str(HERE.parent.parent / "tests"))
    from pspurp.core import cardfs, psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    from test_pending import hello, journal_text, parse_journal
    s, lib = open_all(work)
    fake = FakePsp(card)
    fake.version = int(os.environ.get("UPGRADE_LINK_VERSION", "5"))
    cid = (card / "PSP/PSPURP/card-id.txt").read_text().strip()
    m = model(lib, s)

    def plug(free_mb: int):
        def connector(*a, **kw):
            if fake.crash_after == 0:
                raise ConnectionRefusedError("the PSP is off")
            return fake.connector(*a, **kw)
        fake.free_bytes = free_mb << 20
        t = pt.PspTransfer.connect(connector)
        m.link_connected(cardfs.link_cardfs(t), hello(card_id=cid, card_free_mb=free_mb, launcher="0.6.1"),
                         journal=parse_journal(journal_text()))
        assert m.wait_idle(300)

    print("3 MB free:")
    plug(3)
    show(m)
    r = run_sync(m)
    ok(r and r.failed and not r.written, "a sync that doesn't fit is refused before anything is written")
    keys = {i.key for i in m.items() if i.key.startswith("save:")}
    r = run_sync(m, keys)
    print("  only the saves:", "synced" if r and not r.failed else "refused too: make room first")
    same_saves(work, lib, card, "no room")
    m.link_disconnected()
    need = m.totals().bytes_needed
    before = tree(card)
    print("crash in the first sync:")
    plug(4096)
    fake.crash_after = 12 << 20
    run_sync(m)
    m.link_disconnected()
    fake.crash_after = None
    fake.jnl_clean = False
    now = tree(card)
    print("  changed:", len([p for p in now if before.get(p) not in (None, now[p])]), "new:",
          sorted(set(now) - set(before))[:8], "gone:", sorted(set(before) - set(now))[:8])
    same_saves(work, lib, card, "after the crash")
    sizes = work / "before" / "card"          # (files the sync took off before the crash gave their room back)
    room = (need + sum((sizes / p).stat().st_size for p in set(before) - set(now) if (sizes / p).is_file()) >> 20) + 3
    print(f"plugged in again, {room} MB free:")
    plug(room)
    show(m)
    r = run_sync(m)
    ok(r and not r.failed and not r.failed_files, "the sync after the crash")
    ok(not [i for i in show(m) if i["on"]], "nothing to do after it")
    same_saves(work, lib, card, "link")
    same_records(work, lib, "link")
    players_match(card)
    odd = [p for p in tree(card) if any(t in p for t in (".part", ".new", ".old", ".upd", ".tmp", "trash"))]
    ok(not odd, f"no half files on the card {odd[:6]}")
    m.close()


def stage_more(work: Path, card: Path, layout: str) -> None:
    """Games only this version can add, and their saves: does the old version leave them alone?"""
    sys.path.insert(0, str(HERE.parent.parent / "tests"))
    from pspurp.core import import_game, sync
    from test_gamemaker import package
    s, lib = open_all(work)
    ids = [import_game(HERE.parent.parent / "tests/fixtures/godot/hello4", lib).id,
           import_game(package(work / "gm"), lib).id]
    lib.set_notes(ids[0], "new kind")
    m = model(lib, s)
    m.usb_connected(card)
    assert m.wait_idle(300)
    show(m)
    r = run_sync(m)
    ok(r and not r.failed, "new kinds synced")
    m.close()
    out = {}
    for gid in ids:
        rec = lib.get(gid)
        folder = sync.locate_game(lib, gid, card).path
        print(f"  {rec.system} {rec.title} {folder.relative_to(card)}")
        (folder / "save").mkdir(exist_ok=True)
        (folder / "save" / "slot1.dat").write_bytes(b"new kind save" * 30)
        out[gid] = {"system": rec.system, "title": rec.title, "notes": rec.notes, "folder": str(folder.relative_to(card)),
                    "lib": tree(lib.entry_dir(gid)), "card": tree(folder)}
    store(work, "more", out)


def stage_moreafter(work: Path, card: Path, layout: str) -> None:
    s, lib = open_all(work)
    for gid, o in load(work, "more").items():
        ok(gid in lib and (lib.get(gid).system, lib.get(gid).title, lib.get(gid).notes) ==
           (o["system"], o["title"], o["notes"]), f"{o['title']}: record after the old version")
        for what, was, now in (("library", o["lib"], tree(lib.entry_dir(gid)) if gid in lib else {}),
                               ("card", o["card"], tree(card / o["folder"]) if (card / o["folder"]).is_dir() else {})):
            diff = sorted(k for k in was if was[k] != now.get(k) and k not in ("pspurp.json", "controls-game.txt", "EBOOT.PBP", "EBOOT.stamp"))   # written again at every sync
            ok(not diff, f"{o['title']}: {what} files after the old version {diff[:8]}")


def stage_back(work: Path, card: Path, layout: str) -> None:
    s, lib = open_all(work)
    ok(s.layout.value == layout, "back: settings open")
    same_records(work, lib, "back in the old version")
    m = model(lib, s)
    m.usb_connected(card)
    assert m.wait_idle(300)
    show(m)
    run_sync(m)
    show(m)
    m.close()
    same_saves(work, lib, card, "back")


STAGES = {f[6:]: g for f, g in list(globals().items()) if f.startswith("stage_")}


def run(tree_: Path, stage: str, work: Path, card: Path, layout: str, env=None) -> int:
    print(f"\n=== {stage} ({tree_.name})", flush=True)
    e = dict(os.environ, PYTHONPATH=str(tree_), PSPURP_HOME=str(work / "home"), PSPURP_NO_LINK_WATCH="1",
             QT_QPA_PLATFORM="offscreen", PYTHONUNBUFFERED="1", PYTHONUTF8="1", **(env or {}))
    return subprocess.run([sys.executable, "-P", str(HERE), "--stage", stage, str(tree_), str(work), "--card", str(card),
                           "--layout", layout], env=e, cwd=work).returncode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("old", type=Path)
    ap.add_argument("work", type=Path)
    ap.add_argument("--layout", default="pspurp", choices=("pspurp", "per-game"))
    ap.add_argument("--card", type=Path)
    ap.add_argument("--stage", default="")
    a = ap.parse_args()
    a.old, a.work = a.old.resolve(), a.work.resolve()
    if a.stage:
        if a.stage == "games":
            make_games(a.work)
        else:
            STAGES[a.stage](a.work, a.card, a.layout)
        return 1 if FAILS else 0
    if a.work.exists() and any(a.work.iterdir()):
        ap.error(f"{a.work} isn't empty")
    a.work.mkdir(parents=True, exist_ok=True)
    card, new = a.work / "card", HERE.parent.parent
    (card / "PSP" / "GAME").mkdir(parents=True)
    rc = run(new, "games", a.work, card, a.layout) or run(a.old, "old", a.work, card, a.layout)
    if rc:
        print("the old state couldn't be made")
        return 2
    for name in ("Library", "home", "card"):
        shutil.copytree(a.work / name, a.work / "before" / name)
    bad = [st for t, st in ((new, "open"), (new, "sync"), (new, "rebuild"), (new, "more"), (a.old, "back"),
                            (new, "moreafter"), (new, "sync"), (new, "moreafter"))
           if run(t, st, a.work, card, a.layout)]
    for version in ("5", "4"):         # the link of 0.6.x, and the one before it
        for name in ("Library", "home", "card"):
            shutil.rmtree(a.work / name)
            shutil.copytree(a.work / "before" / name, a.work / name)
        if run(new, "link", a.work, card, a.layout, {"UPGRADE_LINK_VERSION": version}):
            bad.append("link " + version)
    print("\nstages with a FAIL line:", ", ".join(bad) or "none")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
