"""Ren'Py visual novels through PSPURP's Ren'Py subset player (EXPERIMENTAL: on by default, labelled experimental;
Settings › Ren'Py visual novels hides it).

Nothing of Ren'Py or Python runs on the PSP: at import the game is checked (:func:`renpy_convert.check`, the
survey analyzer's FULL / MOSTLY / NO rules) and, unless it is NO, converted on the PC
(:func:`renpy_convert.convert`) into one ``data.pak`` (bytecode script, 16-bit textures, MP3/PCM audio, font
atlas). The library game folder is exactly the PSP folder: ``data.pak`` + ``title.png`` (cover source) +
``pspurp-renpy.json`` (the check and conversion summary shown in the game's details). The original download is
not kept.

The player (``runtimes/renpy``) takes the game folder as ``argv[1]`` (PSPURP launcher) or finds ``data.pak`` next
to its EBOOT (per-game layout). It writes ``saves/`` (slots + ``prefs.bin``) and ``lastrun.log``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Iterable, Optional

from .. import renpy_convert as RC
from ..errors import UnsupportedGameError
from ..report import CompatReport, Issue, Severity, human_size
from .base import (CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, file_sha256,
                   folder_game_size, humanise_name, tidy_title)

EXPERIMENTAL_NOTE = ("Ren'Py support is experimental: PSPURP converts the visual novel for its own PSP player "
                     "(dialogue, pictures, music, sounds, choices, saves). Custom screens, Python code and fancy "
                     "effects are left out, and the text box is laid out for the PSP screen.")
DISABLED_MSG = ("This is a Ren'Py visual novel. Ren'Py games are switched off: turn on "
                "Settings › Ren'Py visual novels to convert Ren'Py games for the PSP.")
_FORCE: Optional[bool] = None      # tests / the settings page: overrides the saved setting


def set_enabled(on: Optional[bool]) -> None:
    """Switch Ren'Py on/off for this run (None = follow the saved setting)."""
    global _FORCE
    _FORCE = on


def enabled() -> bool:
    if _FORCE is not None:
        return _FORCE
    env = os.environ.get("PSPURP_EXPERIMENTAL", "").strip().lower()
    if env in ("1", "on", "yes", "renpy"):
        return True
    from ..settings import Settings
    return bool(Settings.load().renpy_games)


def read_info(gdir: Path) -> dict:
    try:
        d = json.loads((Path(gdir) / RC.INFO_FILE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def library_info(gdir: Path) -> dict:
    """pspurp-renpy.json of a library game (in its folder or one below)."""
    gdir = Path(gdir)
    i = read_info(gdir)
    if i:
        return i
    try:
        for c in gdir.iterdir():
            if c.is_dir():
                i = read_info(c)
                if i:
                    return i
    except OSError:
        pass
    return {}


def doubtful(gdir: Path) -> str:
    """Why a converted game shouldn't be copied to the PSP unasked ("" = fine): its check said it won't run, or
    that its gameplay is built on things the PSP player can't do ("May not work")."""
    chk = RC.CheckResult.from_dict(library_info(gdir).get("check") or {})
    if chk.verdict == "NO":
        return "won't run on the PSP"
    from ..compat_cache import RISKY
    if chk.verdict == "MOSTLY" and RISKY & set(chk.codes or chk.reasons or []):
        return "may not work on the PSP"
    return ""


def _info_folder(gdir: Path) -> Path:
    """The folder holding pspurp-renpy.json + data.pak of a library game (its folder or one below)."""
    gdir = Path(gdir)
    if (gdir / RC.INFO_FILE).is_file():
        return gdir
    try:
        for c in gdir.iterdir():
            if c.is_dir() and (c / RC.INFO_FILE).is_file():
                return c
    except OSError:
        pass
    return gdir


def build_state(gdir: Path) -> str:
    """RC.TOO_OLD (the PSP player refuses it) / RC.OUTDATED (an older converter's build) / "" for a converted game
    folder (library or card)."""
    try:
        d = _info_folder(gdir)
        return RC.build_state(read_info(d), d)
    except Exception:  # noqa: BLE001 - a note never breaks a list
        return ""


TOO_OLD_NOTE = "Needs a rebuild: converted by an older PSPURP, won't start on the PSP"
OUTDATED_NOTE = "Converted by an older PSPURP; rebuild to see more of it"


def build_note(state: str) -> str:
    """The short note the PSP page shows for a build state ("" = none)."""
    return TOO_OLD_NOTE if state == RC.TOO_OLD else OUTDATED_NOTE if state == RC.OUTDATED else ""


def rebuild_source(rec) -> str:
    """Where a rebuild takes the game from: "file" (``rec.source`` is still on this PC), "itch" (its itch.io page)
    or "" (nowhere)."""
    src = str(getattr(rec, "source", "") or "")
    try:
        if src and Path(src).exists():
            return "file"
    except (OSError, ValueError):
        pass
    return "itch" if getattr(rec, "itch_url", "") else ""


NO_SOURCE = ("The original download isn't on this PC any more and the game didn't come from itch.io, so PSPURP "
             "can't rebuild it by itself: download the game again and add it to the library.")


def rebuild_hint(rec, gdir: Path) -> str:
    """"Rebuild for the PSP" note when the library's build predates this app's converter ("" otherwise); the
    game page's Rebuild button converts it anew from its download (``storage.rebuild``)."""
    state = build_state(gdir)
    if not state:
        return ""
    if state == RC.TOO_OLD:
        head = ("Rebuild for the PSP: this game was converted by an older PSPURP and won't start on the PSP's "
                "Ren'Py player. ")
    else:
        head = "Rebuild for the PSP: this game was converted by an older PSPURP; a newer converter shows more of it. "
    where = rebuild_source(rec)
    if where == "file":
        return head + f"Rebuild converts it again from {rec.source}."
    if where == "itch":
        return head + "Rebuild downloads it again from its itch.io page and converts it anew."
    return head + NO_SOURCE


def _is_pak(p: Path) -> bool:
    try:
        with open(p, "rb") as fh:
            return fh.read(3) == b"RPK"
    except OSError:
        return False


def _converted_folder(root: Path) -> Optional[Path]:
    """A game folder this app converted before (``data.pak`` + ``pspurp-renpy.json``), at ``root`` or one below."""
    for d in [root] + sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
        if (d / RC.INFO_FILE).is_file() and _is_pak(d / RC.PAK):
            return d
    return None


def _title(root: Path, gamedir: Path) -> tuple[str, bool]:
    name = RC.game_name(gamedir)
    if name:
        return tidy_title(name), False
    top = gamedir.parent
    stem = top.name if top != gamedir and top.name and top.name.lower() not in ("assets", "autorun", "resources") \
        else root.name
    stem = re.sub(r"[-_ ](pc|win|windows|linux|mac|market|android|all)$", "", stem, flags=re.I)
    return humanise_name(stem), True


class RenpySystem(GameSystem):
    id = "renpy"
    label = "Ren'Py (experimental)"
    long_label = "Ren'Py"
    experimental = True
    experimental_note = EXPERIMENTAL_NOTE
    standalone_only = True
    manifest_kind = "renpy"
    sfo_memsize = True
    prefers_store_cover = True
    controls_hint = ("Cross = next line / choose, Circle hides the text box (or goes back in menus), Start opens the menu, "
                     "L = history, hold R = skip. Start: Save / Load / History / Preferences / Main menu / Quit. "
                     "L + R + Start or HOME quits.")
    saves_hint = "Six save slots per game, in the saves folder of the game on the memory stick."
    settings_hint = ("Plays classic visual novels: dialogue, pictures, music, voice, choices and saves. Custom "
                     "screens, Python code and shader effects are left out.")

    # ---- detection ----------------------------------------------------------------------------
    def detect(self, root: Path) -> Optional[Detected]:
        gamedir = RC.find_game_dir(Path(root))
        if gamedir is None:
            conv = _converted_folder(Path(root))
            if conv is None:
                return None
            if not enabled():
                raise UnsupportedGameError(DISABLED_MSG, "Ren'Py")
            title = str(read_info(conv).get("title") or "") or humanise_name(conv.name)
            return Detected(self.id, conv, title, RC.PAK, extra={"converted": True})
        if not enabled():
            raise UnsupportedGameError(DISABLED_MSG, "Ren'Py")
        title, guessed = _title(Path(root), gamedir)
        det = Detected(self.id, gamedir, title, "", title_auto=guessed, extra={"download_root": str(root)})
        if gamedir.name == "x-game":
            det.notes.append("Taken from the game's Android version.")
        return det

    def detect_names(self, names: Iterable[str]) -> bool:
        return enabled() and RC.looks_like_renpy_names(names)

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        f = Path(folder)
        pak = f / RC.PAK
        if not _is_pak(pak):
            return None
        info = read_info(f)
        title = str((info.get("check") or {}).get("title") or info.get("title") or "")
        sha = ""
        try:
            if pak.stat().st_size <= 32 * 1024 * 1024:     # hashing a big pak over USB is slow
                sha = file_sha256(pak)
        except OSError:
            pass
        return CardFolderInfo(self.id, title, RC.PAK, sha, folder_game_size(f, self.is_user_file),
                              (f / "EBOOT.PBP").is_file())

    # ---- import ---------------------------------------------------------------------------------
    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        if det.extra.get("converted"):          # a game already converted (added back from a memory stick)
            rep(0.2, "Copying the converted game…")
            for name in (RC.PAK, RC.TITLE_FILE, RC.INFO_FILE):
                if (det.root / name).is_file():
                    shutil.copyfile(det.root / name, Path(gdir) / name)
            return Prepared(det.title, RC.PAK, ["Taken from a memory stick: the game was converted before."])
        root = Path(det.extra.get("download_root") or det.root.parent)
        chk = RC.check(root, cancel, rep.sub(0.0, 0.15))
        if not chk.ok:
            err = UnsupportedGameError(chk.refusal(det.title), "Ren'Py")
            err.check = chk          # the itch.io download reports it to the shared verdict cache
            raise err
        rep(0.15, "Converting the visual novel for the PSP…")
        conv = RC.convert(det.root, gdir, None, rep.sub(0.15, 1.0), cancel, expected_files=chk.images + chk.audio)
        title, title_auto = det.title, det.title_auto
        if conv.name and (title_auto or not title):
            title, title_auto = tidy_title(conv.name, 60), False
        info = {"title": title, "check": chk.to_dict(), "convert": {k: v for k, v in conv.to_dict().items()
                                                                       if k != "text"},
                "report": re.sub(r"(?m)^(game: .*?)  \(.*\)$", r"\1", conv.text)}   # no PC paths on the card
        (Path(gdir) / RC.INFO_FILE).write_text(json.dumps(info, indent=1), encoding="utf-8")
        notes = list(det.notes)
        notes.append(f"Converted for the PSP: {human_size(conv.source_bytes)} → {human_size(conv.pak_bytes)}"
                     + (" (from the cache)." if conv.cached else "."))
        return Prepared(title, RC.PAK, notes, title_auto=title_auto)

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        info = read_info(gdir)
        chk = RC.CheckResult.from_dict(info.get("check") or {})
        conv = RC.ConvertReport.from_dict(info.get("convert") or {})
        rep.issues.append(Issue(Severity.WARNING, "renpy_experimental", EXPERIMENTAL_NOTE))
        if chk.verdict in ("FULL", "MOSTLY"):
            detail = [f"Ren'Py {chk.renpy_version}" if chk.renpy_version else "",
                      f"{chk.resolution} shown at 480x272" if chk.resolution else "",
                      f"{chk.script_lines} script lines" if chk.script_lines else ""]
            rep.issues.append(Issue(Severity.INFO, "renpy_verdict",
                                    f"Compatibility: {chk.verdict.title()}. {chk.summary()}",
                                    [d for d in detail if d]))
        if chk.degraded:
            rep.issues.append(Issue(Severity.WARNING, "renpy_degraded",
                                    f"{len(chk.degraded)} thing(s) this game uses are left out or simplified on "
                                    "the PSP.", list(chk.degraded)))
        if conv.statements:
            rep.issues.append(Issue(Severity.INFO, "renpy_coverage",
                                    f"{conv.compiled} of {conv.statements} script statements converted "
                                    f"({conv.coverage:.1f}%).",
                                    [f"{n}× {what}: {ex}" for n, what, ex in conv.unsupported[:40]]))
        return rep

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        p = Path(gdir) / RC.TITLE_FILE
        return p if p.is_file() else None

    def pickable_images(self, gdir: Path) -> list[Path]:
        p = self.title_screen(gdir)
        return [p] if p is not None else []

    # ---- PSP side ----------------------------------------------------------------------------
    def engine_eboot(self) -> Path:
        return bundled_runtime("renpy", "EBOOT.PBP")

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title}

    def after_install(self, folder: Path) -> None:
        (Path(folder) / "saves").mkdir(exist_ok=True)

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        d = Path(folder) / "saves"
        if not d.is_dir():
            return []
        return [SaveFile("saves/" + p.relative_to(d).as_posix(), p) for p in sorted(d.rglob("*")) if p.is_file()]

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower()
        return low.startswith("saves/") or low in ("lastrun.log", "autoplay.txt", "debug.txt", "prefs.bin")


RENPY = RenpySystem()
