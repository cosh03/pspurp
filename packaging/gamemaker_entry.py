#!/usr/bin/env python3
"""Puts a GameMaker game that lies on a PSP's memory stick already (a folder somebody copied there, with its own XMB icon)
into the PSPURP library and launcher without a second copy of its big files (systems/gamemaker.py, data-folder.txt).

  gamemaker_entry.py <package> <PSP/GAME/FOLDER> --title T --out DIR --port N [--cover PICTURE] [--go]

<package>: the ready game as it was copied to that folder, with the player to start from the launcher. Without --go only a
report: what would be made and copied. The game's folder on the memory stick is only read, checked again at the end:
  1. its own files (saves, settings, log) -> <out>/own, sizes and checksums compared
  2. the library gets the small game: player, button and text files, data-folder.txt
  3. pspurp sync --only <that game>
  4. the saves -> save.~new of the new folder, read back and compared, then renamed to save/. A save/ that is there already
     is replaced only while it still holds exactly what an earlier run put there (Record); any other one stays, both are
     copied to <out> and one line says so. "done" comes after save/ was read back and is the same as <out>/own.
Run it with the PSP's lease, while the PSPURP launcher is open and the PSPURP window on this computer is closed. Back: take
the game off the PSP in PSPURP; the old folder and its icon are as they were."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

BIG = {"data.win", "pages.t8"}
FOR_THE_PLAYER = ("controls.txt", "texts.txt", "settings.txt")       # copied into the small folder; the rest is read over there
SUPPORT = b"data-folder.txt"                                         # a player that knows it has the name in its program
RECORDING = re.compile(r"(input|bench|room|shots)\.txt", re.I)
PLAYERS_OWN = re.compile(r".*\.log|snap\d+\.(bmp|txt)", re.I)        # to this computer, but no saves of the game


class Stop(Exception):
    pass


class Record:
    """What this script put into save/ of a game, per memory stick and old folder: names, sizes and checksums. On this
    computer, not on the stick: taking a game off the PSP keeps its save/ and nothing that would tell whose saves they are.
    Without the record every save/ counts as played."""

    def __init__(self, card: str, folder: str):
        from pspurp.core import paths
        self.path, self.key = paths.app_data_dir() / "gamemaker-entry.json", f"{card} {folder.lower()}"
        try:
            self.all = json.loads(self.path.read_text(encoding="utf-8"))
            mine = self.all.get(self.key, {})
            self.game, self.states = str(mine.get("game", "")), [dict(s) for s in mine.get("saves", [])]
        except (FileNotFoundError, NotADirectoryError, ValueError, TypeError, AttributeError):
            self.all, self.game, self.states = {}, "", []
        except OSError as e:             # add() would write it again without the other games and sticks
            raise Stop(f"the record {self.path} can't be read ({e.strerror or e})") from e

    def add(self, game: str, state: dict | None = None) -> None:
        self.game = game
        if state and state not in self.states:
            self.states.append(state)
        self.all[self.key] = {"game": game, "saves": self.states}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = self.path.with_name(self.path.name + ".part")
        new.write_text(json.dumps(self.all, indent=1), encoding="utf-8")
        new.replace(self.path)


def package_files(package: Path) -> dict[str, Path]:
    return {p.relative_to(package).as_posix(): p for p in sorted(package.rglob("*")) if p.is_file()}


def small_package(package: Path, folder: str, dest: Path) -> Path:
    files = package_files(package)
    lines = [folder, f"size={files['data.win'].stat().st_size}"]
    lines += [f"file={n}" for n in files if n not in (*FOR_THE_PLAYER, "EBOOT.PBP")]
    dest.mkdir(parents=True)
    for n in ("EBOOT.PBP", *FOR_THE_PLAYER):
        if n in files:
            shutil.copyfile(files[n], dest / n)
    (dest / "data-folder.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return dest


def check_package(package: Path) -> None:
    for n in ("EBOOT.PBP", "data.win"):
        if not (package / n).is_file():
            raise Stop(f"{package} holds no {n}")
    if SUPPORT not in (package / "EBOOT.PBP").read_bytes():
        raise Stop("this player is too old: it does not know data-folder.txt (gamemaker-psp, gm_launch.h)")


def listing(link, folder: str) -> dict:
    return {n: e for n, e in link.manifest(folder).items() if not e.is_dir}


def seen(files: dict) -> dict:
    return {n: (e.size, e.mtime) for n, e in files.items()}


def equal_on_card(link, pairs: dict[str, Path], crc: Callable) -> list[str]:
    """The card paths whose content is not that of the local file."""
    have = link.stat(list(pairs), hashes=True) if pairs else {}
    return [c for c, p in pairs.items() if have.get(c) is None or have[c].size != p.stat().st_size or have[c].crc != crc(p)]


def day(files) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(max((e.mtime for e in files), default=0)))


def state_of(files: dict) -> dict:
    """{name: [size, checksum]} of card entries read with their checksums."""
    return {n: [e.size, e.crc] for n, e in files.items()}


def drop_folder(link, folder: str) -> list:
    """Delete a folder on the card, first the files the stick lists, then the empty folders: one it can't list whole
    (a read error ends the PSP's listing early) isn't empty and stays, and the last result says so."""
    held = link.manifest(folder)
    paths = [f"{folder}/{n}" for n, e in held.items() if not e.is_dir]
    dirs = sorted((f"{folder}/{n}" for n, e in held.items() if e.is_dir), key=lambda p: -p.count("/"))
    return (link.delete_batch(paths) if paths else []) + link.delete_batch([*dirs, folder])


def bring_saves(link, home: str, keep: Path, saves: list[str], out: Path, note: Callable[[dict], None], known: list[dict],
                old: str, before: dict, say: Callable) -> bool:
    """His saves (keep/<name>) as save/ of the new folder -> False: other saves are there, they stay."""
    from pspurp.core import psplink_transfer as pt

    def sure(results):
        bad = [f"{r.dest}: {r.message}" for r in results if r.status != "ok"]
        if bad:
            raise Stop("; ".join(bad))

    def hold():                                          # the files of save/ now, read from the stick
        return {n: e for n, e in link.manifest(f"{home}/save", hashes=True).items() if not e.is_dir}
    want = {n: [(keep / n).stat().st_size, pt.file_crc(keep / n)] for n in saves}
    there = hold()
    if not want:
        say(f"{old} has no saves" + (f"; those in {home}/save are left as they are" if there else ""))
        return True
    if there and state_of(there) != want and state_of(there) not in known:
        mine = out / "launcher"
        for n in there:
            (mine / n).parent.mkdir(parents=True, exist_ok=True)
        pairs = {f"{home}/save/{n}": mine / n for n in there}
        res = link.pull(list(pairs.items()))
        bad = equal_on_card(link, pairs, pt.file_crc) if res.ok else [str(res.errors)]
        if bad:
            raise Stop(f"the saves in {home}/save could not be copied to this computer, nothing changed there: {bad}")
        say(f"SAVES NOT CHANGED: {home}/save holds others (newest {day(there.values())}) than the old icon (newest "
            f"{day(before[n] for n in saves)}) and not what this script put there; both stay, copies: {mine} and {keep}")
        return False
    note(want)                                           # before the first byte: whatever arrives is known to the next run
    new, away = f"{home}/save.~new", f"{home}/save.~old"
    names = set(link.manifest(home, recursive=False))
    for p in (new, away):                                # of a run that broke off
        if p.rpartition("/")[2] in names:
            sure(drop_folder(link, p))
    if state_of(there) != want:
        pairs = {f"{new}/{n}": keep / n for n in saves}
        res = link.push_batch([pt.PushItem(p, c, verify=True) for c, p in pairs.items()])
        bad = equal_on_card(link, pairs, pt.file_crc) if res.ok else res.errors
        if bad:
            raise Stop(f"his saves did not arrive: {bad}")
        if "save" in names:
            sure(link.rename_batch([(f"{home}/save", away)]))
        sure(link.rename_batch([(new, f"{home}/save")]))
        if "save" in names:
            sure(drop_folder(link, away))
    if state_of(hold()) != want or equal_on_card(link, {f"{home}/save/{n}": keep / n for n in saves}, pt.file_crc):
        raise Stop(f"{home}/save does not hold his saves")
    say(f"his {len(saves)} saves are in {home}/save, read back from the memory stick: the same as in {keep}")
    return True


def import_small(lib, small: Path, title: str, cover: Path | None, game: str = ""):
    """The library's entry for it: the one of an earlier run with new files, or a new one. `game`: the earlier one's id."""
    from pspurp.core import import_game
    from pspurp.core.systems import gamemaker
    if game and game in lib and not (lib.game_dir(game) / gamemaker.ELSEWHERE).is_file():
        raise Stop(f"the files of {lib.get(game).title} were freed up on this computer: get them back in PSPURP first, "
                   "else the launcher would list the game twice")
    want = gamemaker.data_folder(small / gamemaker.ELSEWHERE)["folder"].lower()
    for rec in lib.games():
        g = lib.game_dir(rec.id)
        if rec.system != "gamemaker":
            continue
        try:
            (g / gamemaker.ELSEWHERE).read_bytes()           # (can't be read: stops, no second entry for the game)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if gamemaker.data_folder(g / gamemaker.ELSEWHERE).get("folder", "").lower() == want:
            for p in small.iterdir():
                shutil.copyfile(p, g / ("player/EBOOT.PBP" if p.name == "EBOOT.PBP" else p.name))
            for n in FOR_THE_PLAYER:
                if not (small / n).exists():
                    (g / n).unlink(missing_ok=True)
            lib.refresh(rec.id)
            lib.save()
            return rec, False
    rec = import_game(small, lib)
    lib.set_title(rec.id, title)
    if cover is not None:
        lib.set_icon(rec.id, cover)
    lib.save()
    return rec, True


def run(package: Path, folder: str, title: str, out: Path, connect: Callable, lib, sync: Callable[[str, bool], int],
        cover: Path | None = None, go: bool = False, say: Callable = print, card: str = "") -> str:
    """-> the library id ("" = only the report). connect() opens the link anew: the sync needs it for itself."""
    from pspurp.core.errors import PSPURPError
    after = ""

    def sync_first(gid: str, dry: bool) -> int:
        nonlocal after
        after = (". Run it again with a new --out BEFORE the game is started from the launcher: his saves may not be there "
                 "yet. The old icon has everything")
        return sync(gid, dry)
    try:
        return _run(package, folder, title, out, connect, lib, sync_first, cover, go, say, card)
    except Stop as e:
        raise Stop(f"{e}{after}") from e
    except (PSPURPError, OSError) as e:                  # the link dropped, a full disk
        raise Stop(f"{type(e).__name__}: {e}{after or '. Nothing was changed on the memory stick'}") from e


def _run(package, folder, title, out, connect, lib, sync, cover, go, say, card) -> str:
    from pspurp.core import psplink_transfer as pt, pspurp, saves as backups
    folder = folder.strip("/")
    old = f"ms0:/{folder}"
    check_package(package)
    ours = {n.lower() for n in package_files(package)}
    record = Record(card, folder)
    link = connect()
    try:
        if None in link.stat([f"{pspurp.MS0_BASE}/{n}" for n in ("EBOOT.PBP", "pspurp.json")]).values():
            raise Stop(f"the PSPURP launcher is not in {pspurp.MS0_BASE}")
        before = listing(link, old)
        if "data.win" not in {n.lower() for n in before}:
            raise Stop(f"no data.win in {old}")
        if equal_on_card(link, {f"{old}/data.win": package / "data.win"}, pt.file_crc):
            raise Stop(f"data.win in {old} is another version than the one of {package}")
        absent = sorted(n for n in package_files(package) if n.lower() not in {b.lower() for b in before}
                        and n not in (*FOR_THE_PLAYER, "EBOOT.PBP"))
        own = [n for n in before if n.lower() not in ours and not RECORDING.fullmatch(n) and n.lower() != "pspurp.json"]
        saves = [n for n in own if not PLAYERS_OWN.fullmatch(n)]
        free = link.statfs()[0]
        say(f"card: {free / 1048576:.0f} MB free; {old}: {len(before)} files, {sum(e.size for e in before.values()) / 1048576:.0f} MB, "
            "data.win as in the package")
        say(f"of the package not there (songs are left out then): {', '.join(absent) or 'nothing'}")
        say(f"his files: {', '.join(f'{n} ({before[n].size} B)' for n in own) or 'none'}")
        say(f"to save/ of the new folder: {', '.join(saves) or 'none'}")
        if not go:
            say("only a report, nothing written: run it with --go")
            return ""
        keep = out / "own"
        if keep.exists():
            raise Stop(f"{keep} exists already: take a new --out")
        keep.mkdir(parents=True)
        for n in own:
            (keep / n).parent.mkdir(parents=True, exist_ok=True)
        res = link.pull([(f"{old}/{n}", keep / n) for n in own]) if own else None
        bad = equal_on_card(link, {f"{old}/{n}": keep / n for n in own}, pt.file_crc) if res is None or res.ok else [str(res.errors)]
        if bad:
            raise Stop(f"his files could not be copied to this computer, nothing changed: {bad}")
        (keep / ".." / "before.json").write_text(json.dumps(seen(before), indent=1))
        say(f"his files are in {keep}, checksums equal")
    finally:
        link.close()

    with tempfile.TemporaryDirectory() as t:
        small = small_package(package, folder, Path(t) / (re.sub(r"[^\w ]", "", title).strip() or "game"))
        rec, new = import_small(lib, small, title, cover, record.game)
    record.add(rec.id)
    say(f"library: {rec.title} ({rec.id}), {'added' if new else 'files renewed'}")
    if sync(rec.id, True) or sync(rec.id, False):
        raise Stop("the sync did not finish; the old folder is as it was")

    link = connect()
    try:
        there = listing(link, home := f"{pspurp.MS0_BASE}/games/{pspurp.card_id(rec.id)}")
        if not {"player/EBOOT.PBP", "data-folder.txt", "pspurp.json"} <= set(there):
            raise Stop(f"the game is not whole in {home} after the sync: {sorted(there)}")
        index = out / "index.json"
        if not link.pull([(f"{pspurp.MS0_BASE}/library/index.json", index)]).ok or pspurp.card_id(rec.id) not in \
                [g.get("id") for g in json.loads(index.read_text(encoding="utf-8"))["games"]]:
            raise Stop("the launcher's list does not name the game after the sync")
        kept = backups.list_backups(lib, rec.id)
        if kept and not any(n.lower().startswith("save/") for n in there):
            say(f"PSPURP has {len(kept)} backups of this game's saves on this computer (Saves page); the launcher gets the old icon's")
        his = bring_saves(link, home, keep, saves, out, lambda state: record.add(rec.id, state), record.states, old, before, say)
        if seen(listing(link, old)) != seen(before):
            raise Stop(f"{old} is not as it was before: compare it with {out / 'before.json'}")
        say(f"{old}: unchanged (names, sizes, times of {len(before)} files)")
    finally:
        link.close()
    say(f"{'done' if his else 'in the launcher, with the saves it had there'}: {rec.title}. Id {rec.id}, folder {home}")
    return rec.id


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("package", type=Path)
    ap.add_argument("folder")
    ap.add_argument("--title", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--port", type=int, required=True, help="tunnel port of that PSP's link")
    ap.add_argument("--cover", type=Path)
    ap.add_argument("--go", action="store_true")
    a = ap.parse_args()
    from pspurp.core import cli, psp_link, psplink_transfer as pt
    from pspurp.core.library import Library
    from pspurp.core.link_watch import reload_launcher
    from pspurp.core.settings import Layout, Settings
    relay = next((r for r in psp_link.find_relays() if r.tunnel_port == a.port and r.card_id()), None)
    if relay is None:
        print(f"no PSP on port {a.port}: is its launcher open?", file=sys.stderr)
        return 4
    st = Settings.load()
    if Layout(st.layout) != Layout.PSPURP:
        print("PSPURP is not set to the launcher layout", file=sys.stderr)
        return 1
    pid = cli.other_app_running()
    if a.go and pid:
        print(f"the PSPURP window is open (pid {pid}): close it first", file=sys.stderr)
        return 1

    def sync(gid: str, dry: bool) -> int:        # the launcher shows the game once his saves are there (below)
        return cli.main(["sync", "--link-card", card, "--only", gid, "--no-reload", *(["--dry-run"] if dry else [])])
    card = relay.card_id()
    try:
        done = run(a.package.resolve(), a.folder, a.title, a.out.resolve(),
                   lambda: pt.PspTransfer.connect(pt.tcp_connector(port=a.port)),
                   Library(st.library_path), sync, a.cover, a.go, card=card)
    except Stop as e:
        print(f"STOPPED: {e}", file=sys.stderr)
        return 1
    if done and reload_launcher(relay.host0, card) is False:
        print(cli.RELOAD_HINT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
