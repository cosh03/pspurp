"""The "game system" abstraction: everything that differs between an RPG Maker game and a GBA ROM, a PICO-8
cart, a Bitsy game or a LÖVE game on the PSP, in one place per system.

A :class:`GameSystem` knows how to

* **detect** a game of its kind in an unpacked download (``detect``) or in a zip listing (``detect_names``),
* **prepare** it into a library game folder (``prepare``: copy the ROM, extract the Bitsy data, apply the
  LÖVE fixes…) and describe how well it will run (``report``),
* make the **standalone EBOOT** for its player (``engine_eboot`` + ``brand``) and the extra keys the PSP game
  picker reads from ``pspurp.json`` (``launcher_entry``),
* find the game's **saves and settings** on the card (``save_files`` / ``save_target`` / ``is_user_file``),
* recognise a **hand-installed folder** of its kind on a memory stick (``detect_card_folder``).

The library game folder holds the game exactly as it goes onto the card, minus EBOOT.PBP and pspurp.json.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from .. import paths, pbp
from ..jobs import CancelToken, Reporter
from ..report import CompatReport
from ..settings import Layout

LAUNCH_FILE = "pspurp-launch.txt"          # read by the retro loader and the PICO-8 / TIC-80 players next to their EBOOT
SKIP_DIRS = {"__macosx", ".git", "node_modules"}
# left behind by our own installs / players: never game data when a card folder is imported back
CARD_EXTRAS = {"eboot.pbp", "pspurp.json", LAUNCH_FILE, "psp.ini", "pico.log", "bitsy.log", "native_log.txt",
               "psp_log.txt", "spectral.log", "settings.ini", "controls.cfg", "display.cfg",
               "controls-seen.txt"}


@dataclass
class Detected:
    """A game found in an unpacked folder."""
    system: str
    root: Path                 # folder the game files are taken from
    title: str
    main_file: str = ""        # relative to root: the ROM / cart / HTML / main.lua ("" = whole folder)
    notes: list[str] = field(default_factory=list)   # plain notes about the import (shown as info)
    extra: dict = field(default_factory=dict)        # system-specific details (e.g. the fused .exe path)
    title_auto: bool = False   # the title is only a guess from a file name (a better one is adopted when found)


@dataclass
class Prepared:
    """Result of putting a detected game into a library game folder."""
    title: str
    rom: str = ""                                      # main file inside the game folder (relative)
    notes: list[str] = field(default_factory=list)
    audio_failed: dict = field(default_factory=dict)   # file -> plain reason
    title_auto: bool = False


@dataclass
class SaveFile:
    """One save/progress file: ``label`` is its name inside a backup (may hold a sub-folder)."""
    label: str
    path: Path


@dataclass
class CardFolderInfo:
    """A hand-installed game folder of this system on a memory stick."""
    system: str
    title: str
    rom: str = ""              # main file: relative to the folder, or an absolute path (shared cart elsewhere)
    content_sha: str = ""      # fingerprint of the main file, to match a library game
    size_bytes: int = 0        # game files, without EBOOT / saves / logs
    has_eboot: bool = False


def _skip(parts: Iterable[str]) -> bool:
    return any(p.lower() in SKIP_DIRS for p in parts)


def walk_files(root: Path, max_depth: int = 6, limit: int = 20000) -> list[Path]:
    """Every regular file under ``root`` (depth-limited, junk folders skipped), shallow ones first."""
    root = Path(root)
    out: list[Path] = []
    base = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        if len(d.parts) - base > max_depth or _skip(d.relative_to(root).parts):
            dirnames[:] = []
            continue
        dirnames.sort()
        for f in sorted(filenames):
            if f.startswith("._"):
                continue
            p = d / f
            if p.is_file() and not p.is_symlink():
                out.append(p)
                if len(out) >= limit:
                    return out
    out.sort(key=lambda p: (len(p.parts), str(p).lower()))
    return out


_NOISE_WORDS = {"release", "final", "build", "rom", "cart", "win", "windows", "win32", "win64", "x86", "x64",
                "pc", "en", "us", "eu", "jp", "ja", "de", "fr", "es", "it", "pt", "zh", "ar", "usa", "europe", "english",
                "gba", "gb", "gbc", "nes", "p8", "love", "html", "html5", "web", "zip", "v", "ver", "version"}


def humanise_name(stem: str) -> str:
    """``dankrelease`` → ``Dank``, ``goodboy-galaxy-demo-gba`` → ``Goodboy Galaxy Demo``, ``my_game v1.2`` → ``My Game``.
    Version numbers, platform tags and words like "release"/"final" are dropped; a bare suffix glued to one word
    ("dankrelease", "gamefinal") is cut off too."""
    s = re.sub(r"\.(p8|png|gba|gb|gbc|nes|love|html?|zip|exe)$", "", stem, flags=re.I)
    s = re.sub(r"\s*[\[(][A-Za-z0-9!+ ,]{1,6}[\])]", " ", s)      # ROM set tags: (U) [!] (E) (v1.1)
    s = re.sub(r"[_\-\.]+", " ", s)
    s = re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", s)           # camelCase → camel Case
    s = re.sub(r"(?<=[a-z])V\d+\w*$", "", s)                  # SpectralSlash_WindowsV1 → … Windows
    s = re.sub(r"\bv?\d+(\.\d+)+\w*\b", " ", s, flags=re.I)  # 1.2 / v1.2.3
    s = re.sub(r"\b(v|ver|version|build|rev)\s*\d+\w*\b", " ", s, flags=re.I)
    words = [w for w in s.split() if w.lower() not in _NOISE_WORDS and not re.fullmatch(r"\(?\d+\)?", w)]
    if len(words) == 1:
        words = [re.sub(r"(?<=\w{3})(release|final|build|demo)$", "", words[0], flags=re.I) or words[0]]
    while len(words) > 1 and words[-1].lower() in ("is", "the", "a", "an", "of", "and", "for", "in", "to"):
        words.pop()
    if not words:
        words = [w for w in s.split() if not re.fullmatch(r"\d+", w)] or ["Game"]
    return " ".join(w if (w.isupper() and len(w) <= 4) else w[:1].upper() + w[1:] for w in words).strip() or "Game"


def tidy_title(text: str, limit: int = 40) -> str:
    """A sentence used as a title ("In the pines, in the pines, where the sun never shines") → its first clause,
    capitalised; long ones are cut at a word boundary."""
    t = re.sub(r"\s+", " ", text or "").strip()
    if len(t) > limit:
        first = re.split(r"[,;:–—|(]| - ", t, 1)[0].strip(" .!?")
        t = first if len(first) >= 3 else t
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "…"
    return (t[:1].upper() + t[1:]) if t else ""


def read_launch_file(folder: Path) -> dict[str, str]:
    """``pspurp-launch.txt`` next to a player EBOOT: ``kind=``, ``rom=``, ``return=``…"""
    p = Path(folder) / LAUNCH_FILE
    out: dict[str, str] = {}
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip().lower()] = v.strip()
    except OSError:
        pass
    return out


def write_launch_file(folder: Path, kind: str, rom: str, ret: str = "none", extra: Optional[dict] = None) -> None:
    lines = ["# PSPURP game launcher", f"kind={kind}", f"rom={rom}", f"return={ret}"]
    for k, v in (extra or {}).items():
        lines.append(f"{k}={v}")
    (Path(folder) / LAUNCH_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def resolve_card_path(value: str, folder: Path, card_root: Optional[Path]) -> Optional[Path]:
    """A path from a launch file: relative to the game folder, or ``ms0:/…`` on the card."""
    if not value:
        return None
    v = value.replace("\\", "/")
    if ":" in v.split("/", 1)[0]:
        rest = v.split(":", 1)[1].lstrip("/")
        return (Path(card_root) / rest) if card_root is not None else None
    if v.startswith("/"):
        return Path(v)
    return Path(folder) / v


def folder_game_size(folder: Path, user_file) -> int:
    n = 0
    try:
        for p in Path(folder).rglob("*"):
            if not p.is_file() or p.is_symlink():
                continue
            rel = p.relative_to(folder).as_posix()
            if rel.lower() in CARD_EXTRAS or user_file(rel):
                continue
            n += p.stat().st_size
    except OSError:
        pass
    return n


TOO_OLD, OUTDATED = "too-old", "outdated"        # build states (same values as renpy_convert's)
TOO_OLD_NOTE = "Needs a rebuild: converted by an older PSPURP, won't start on the PSP"
OUTDATED_NOTE = "Converted by an older PSPURP; rebuild to see more of it"
NO_SOURCE = ("PSPURP didn't keep the game's original download and the game isn't linked to itch.io, so it can't rebuild "
             "it by itself: press Rebuild and pick the download (get it again if you deleted it). "
             "Saves, cover and settings stay.")


def build_note(state: str) -> str:
    """The short note the PSP page shows for a build state ("" = none)."""
    return TOO_OLD_NOTE if state == TOO_OLD else OUTDATED_NOTE if state == OUTDATED else ""


def rebuild_source(rec, gdir: Optional[Path] = None) -> str:
    """Where a rebuild takes the game from: "kept" (the library keeps the game as added, maybe in another folder,
    Godot: ``gdir`` = its game folder, else the library's), "file" (``rec.source`` is still on this PC), "itch" (its itch.io page) or ""
    (nowhere)."""
    if getattr(rec, "system", "") == "godot" and gdir is not None:
        from .. import godot_convert
        if (godot_convert.kept_source(Path(gdir)) is not None or godot_convert.source_away(Path(gdir))) \
                and not godot_convert.player_files(Path(gdir)):
            return "kept"
    src = str(getattr(rec, "source", "") or "")
    try:
        if src and Path(src).is_absolute() and Path(src).exists():     # (a bare name says nothing about where)
            return "file"
    except (OSError, ValueError):
        pass
    return "itch" if getattr(rec, "itch_url", "") else ""


def build_state_of(rec, gdir: Path, system=None) -> str:
    """The library game's build state (its system's ``build_state``; "" when it can't tell)."""
    try:
        return (system or rec.sys).build_state(gdir, rec)
    except Exception:  # noqa: BLE001 - a note never breaks a list
        return ""


def rebuild_hint(rec, gdir: Path, system=None) -> str:
    """"Rebuild for the PSP" note when the library's copy was made by an older PSPURP that the PSP can't run (or
    shows less of) ("" otherwise); the game page's Rebuild button makes it anew (``storage.rebuild``)."""
    system = system or rec.sys
    state = build_state_of(rec, gdir, system)
    if not state:
        return ""
    head = "Rebuild for the PSP: " + system.rebuild_reason(state) + " "
    where = rebuild_source(rec, gdir)
    if where == "kept":
        from ..godot_convert import source_away
        if away := source_away(gdir):
            return head + f"Rebuild gets the game's original files from {away} and converts it again."
        return head + "Rebuild converts it again from the game's files kept on this PC."
    if where == "file":
        return head + f"Rebuild makes it again from {rec.source}."
    if where == "itch":
        return head + "Rebuild downloads it again from its itch.io page and makes it anew."
    return head + NO_SOURCE


class GameSystem:
    """Base class; every system overrides what differs. Instances are stateless."""

    id: str = ""
    label: str = ""              # chip text: "GBA", "PICO-8", "LÖVE (experimental)"
    long_label: str = ""         # "Game Boy Advance" (the record's ``kind``)
    experimental: bool = False
    experimental_note: str = ""     # shown first in the game's details when ``experimental``
    standalone_only: bool = False   # the player is the EBOOT: own XMB icon even in the launcher layout
    runtime: Optional[str] = None   # shared runtime the card needs ("retroarch")
    extensions: tuple = ()          # main-file extensions this system imports as a single file
    manifest_kind: str = ""         # "kind" in pspurp.json ("game" = RPG Maker, for older cards)
    controls_hint: str = ""
    saves_hint: str = ""
    settings_hint: str = ""
    keep_sfo_flags: bool = True     # branding keeps the player's own SFO flags
    sfo_memsize: Optional[bool] = None   # None = as the player ships it
    own_player_names: tuple = ()    # files in player/ of a game that make a player of its own (EBOOT.PBP, …); () = never
    fix_names: tuple = ()           # files a fix pack may put into the game folder (game_fixes.put_files)

    # ---- detection ----------------------------------------------------------------------------
    def detect(self, root: Path) -> Optional[Detected]:
        return None

    def detect_names(self, names: Iterable[str]) -> bool:
        """True when a file listing (zip table of contents) holds a game of this system."""
        return False

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        """A hand-installed folder of this system (no pspurp.json) on a memory stick."""
        return None

    # ---- import ---------------------------------------------------------------------------------
    def prepare(self, det: Detected, gdir: Path, rep: Reporter, cancel: Optional[CancelToken]) -> Prepared:
        raise NotImplementedError

    def files_note(self, entry: Path, cancel: Optional[CancelToken] = None) -> dict[str, bytes]:
        """The game files in ``entry`` (games/<id>) are about to be replaced or removed: what saves made with them
        need, as {file to keep in the entry: content} (written by renpy_old_paks.write). Can take a minute."""
        return {}

    def build_state(self, gdir: Path, rec=None) -> str:
        """TOO_OLD (an older PSPURP made this game folder, library or card, and the PSP can't run it) / OUTDATED
        (a newer PSPURP makes a better one) / "" (current). ``rec`` = the library record when known. A non-empty
        state offers "Rebuild for the PSP" (``storage.rebuild``: made again from its download)."""
        return ""

    def refused(self, gdir: Path, rec=None) -> str:
        """Why the PSP player this app brings would refuse the library's copy ("" = it takes it, or can't tell): a
        sync never copies such a build (sync.plan_sync), it would replace one that runs."""
        if build_state_of(rec, gdir, self) != TOO_OLD:
            return ""
        return self.rebuild_reason(TOO_OLD).rstrip(".") + ". Rebuild it first."

    def own_name(self, gdir: Path) -> str:
        """The name the game gives itself, read from its library folder ("" = not known): a file picked for a rebuild
        must be the same game (storage.restore_from_path)."""
        return ""

    def rebuild_reason(self, state: str) -> str:
        """Why a rebuild is offered (first sentence of the hint)."""
        return ("this game was made by an older PSPURP and won't start on the PSP." if state == TOO_OLD else
                "this game was made by an older PSPURP; this one makes a better version.")

    def player_for(self, gdir: Path, rec=None) -> str:
        """The player this game needs when it isn't the system's usual one (GameRecord.player); "" = the usual one.
        ``rec`` = the library record when known (its settings may choose)."""
        return ""

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = CompatReport()
        for p in Path(gdir).rglob("*"):
            if p.is_file():
                rep.total_bytes += p.stat().st_size
                rep.file_count += 1
        return rep

    def pickable_images(self, gdir: Path) -> list[Path]:
        return []

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        return None

    def load_cover(self, path: Path):
        """PIL image for icons: the whole picture by default."""
        from .. import images
        return images.load_image(path)

    def after_install(self, folder: Path) -> None:
        """Called after the game's files are on the card (e.g. make the save folder)."""

    # ---- PSP side ----------------------------------------------------------------------------
    def engine_eboot(self) -> Path:
        raise NotImplementedError

    def game_engine(self, gdir: Path) -> Path:
        """The player EBOOT this game starts with (engine_eboot, unless the game brings its own: Godot)."""
        return self.engine_eboot()

    def before_add(self, det: "Detected", ram_mb: Optional[int] = None) -> list[str]:
        """Sentences the user should read before a game is converted and added (he can go on): what it will lack, that it
        will hardly fit. ram_mb: of his PSP, None = not known. Quick; raises when the game cannot be added at all."""
        return []

    def takes_controls(self, gdir: Path) -> bool:
        """False: the player this game starts with cannot read a controls.cfg (one the game brought along), so the app
        offers no Controls for it."""
        return True

    def engine_version(self) -> str:
        return pbp.engine_version(self.engine_eboot())

    def brand(self, title: str, disc_id: str, icon0: Optional[bytes], pic1: Optional[bytes],
              engine: Optional[Path] = None) -> bytes:
        return pbp.brand_eboot(engine or self.engine_eboot(), title, disc_id, icon0, pic1,
                               keep_flags=self.keep_sfo_flags, memsize=self.sfo_memsize)

    def card_sources(self, gdir: Path) -> dict[str, tuple[Path, int, str]]:
        """Files whose memory-stick copy differs from the library copy: {rel: (path, size, sha256)}."""
        return {}

    def prepare_card_copies(self, gdir: Path, progress=None, cancel=None) -> None:
        """Make missing / outdated card copies (see card_sources) before a sync plans this game."""

    def card_copies_due(self, gdir: Path) -> Optional[str]:
        """What ``prepare_card_copies`` would do for this game now (a short phrase, e.g. "convert again"), None
        when it has nothing to do. Cheap (no conversion): dry runs report it instead of doing the work."""
        return None

    def fix_source(self, gdir: Path) -> Path | dict | None:
        """The folder with the game's original files, to look for a fix pack made for them (core/game_fixes.py), or the
        list of them when they are kept in another folder, which isn't looked at (originals_store); None =
        this engine takes no packs, or the originals aren't here, so the game can't be converted again."""
        return None

    def card_copy_problem(self, gdir: Path) -> Optional[str]:
        """Why this game cannot go to the card now (a card copy it needs could not be made), else None."""
        return None

    def player_files_in(self, folder: Optional[Path]) -> dict[str, Path]:
        """{name: path} of the player a game folder (library or card) brings itself in ``player/``, whatever is in the
        files: in the shadow of a card (core/shadow.py) their content is empty; {} = none, or not all of it is there."""
        return player_files_in(folder, self.own_player_names)

    def own_player_files(self, gdir: Optional[Path] = None) -> dict[str, Path]:
        """Files the per-game layout puts next to the game's own EBOOT besides it (the player's shared data, e.g.
        Godot's rt.pak; from ``gdir`` when the game brings its own player): {rel: file}."""
        return {}

    def effective_layout(self, layout: Layout) -> Layout:
        """The PSPURP launcher starts every system's shared player, so every game follows the stick's layout."""
        return layout

    def launcher_entry(self, title: str, rom: str) -> dict:
        """Keys the PSP game picker reads from the top of pspurp.json (first 4 KB)."""
        return {"kind": self.manifest_kind, "title": title}

    # ---- saves & settings ----------------------------------------------------------------------
    usual_saves: tuple = ()        # the names (save_target labels) this system's saves always have, if it has such

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        return []

    def save_target(self, folder: Path, card_root: Optional[Path], rom: str, label: str) -> Path:
        return Path(folder) / label

    def is_user_file(self, rel: str) -> bool:
        """Files in the game folder that belong to the player (saves, settings, logs): never deleted."""
        return False

    def is_card_extra(self, rel: str) -> bool:
        return rel.lower() in CARD_EXTRAS or self.is_user_file(rel)

    def card_moves(self, folder: Path) -> dict[str, str]:
        """{library file: card file} for game files that have another place in this card folder than in the library
        (Godot: a game's own player is the EBOOT.PBP + rt.pak of a folder with its own XMB icon)."""
        return {}

    def saves_moved(self, folder: Path, labels: list[str]) -> None:
        """Called after saves with these labels were moved to the game in ``folder`` (layout switch)."""


PLAYER_DIR = "player"               # a game's own player build in its folder, library and card (GameSystem.own_player_names)


def player_files_in(folder: Optional[Path], names: tuple) -> dict[str, Path]:
    out = {n: Path(folder) / PLAYER_DIR / n for n in names} if folder is not None else {}
    try:
        return out if out and all(p.is_file() and p.stat().st_size for p in out.values()) else {}
    except OSError:
        return {}


def own_player_moves(folder: Path, names: tuple) -> dict[str, str]:
    """{"player/EBOOT.PBP": "EBOOT.PBP", …}: where a game's own player lies in a card folder with its own XMB icon (there
    it is the folder's EBOOT.PBP and what belongs to it, and pspurp.json says so); {} = the folder has the shared one."""
    try:
        m = json.loads((Path(folder) / "pspurp.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    mine = isinstance(m, dict) and m.get("own_player") and m.get("layout") == Layout.PER_GAME.value
    return {f"{PLAYER_DIR}/{n}": n for n in names} if mine else {}


def pspurp_player_dir(folder: Path, player: str) -> Optional[Path]:
    """``PSP/GAME/PSPURP/players/<player>`` when ``folder`` is a game folder of the PSPURP launcher layout
    (``PSP/GAME/PSPURP/games/<id>``), else None. Shared players keep some saves next to their EBOOT."""
    f = Path(folder)
    if f.parent.name.lower() == "games" and f.parent.parent.name.lower() == "pspurp":
        return f.parent.parent / "players" / player
    return None


def bundled_runtime(*parts: str) -> Path:
    return paths.package_dir() / "runtimes" / Path(*parts)


def file_sha256(path: Path, bufsize: int = 1 << 20) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()
