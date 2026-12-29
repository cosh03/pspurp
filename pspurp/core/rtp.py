"""RTP fill: copy in only the RTP files a game references but lacks (audio converted on the way).

The name tables in ``data/rtp_names_2000.csv`` / ``rtp_names_2003.csv`` come from EasyRPG Player
(``resources/rtp_table``, GPLv3). They list every file of the official RTP under its official English
name and the names the same file has in the Japanese original and the common fan translations
(Don Miguel, RPG Advocate, …). A game made with one of those RTPs references *those* names, so the
official English pack can still fill it: the file is copied under the name the game asks for.
"""
from __future__ import annotations

import csv
import shutil
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

from . import audio, lcf, me_music, paths
from .jobs import CancelToken, ProgressFn, Reporter, check

RTP_FOLDERS = ("Backdrop", "Battle", "Battle2", "BattleCharSet", "BattleWeapon", "CharSet", "ChipSet",
               "FaceSet", "Frame", "GameOver", "Monster", "Movie", "Music", "Panorama", "Picture",
               "Sound", "System", "System2", "Title")


def _folder_map(root: Path) -> dict[str, Path]:
    try:
        return {c.name.lower(): c for c in Path(root).iterdir() if c.is_dir()}
    except OSError:
        return {}


@dataclass
class RtpIndex:
    """Files of an RTP install: folder (lowercase) -> {base name lowercase: path}."""
    root: Path
    files: dict[str, dict[str, Path]] = field(default_factory=dict)

    @classmethod
    def scan(cls, root: Path) -> "RtpIndex":
        idx = cls(Path(root))
        fm = _folder_map(root)
        for f in RTP_FOLDERS:
            d = fm.get(f.lower())
            if not d:
                continue
            entries: dict[str, Path] = {}
            for p in sorted(d.iterdir()):
                if p.is_file():
                    entries.setdefault(p.stem.lower(), p)
            idx.files[f.lower()] = entries
        return idx

    @property
    def count(self) -> int:
        return sum(len(v) for v in self.files.values())


def looks_like_rtp(root: Path) -> bool:
    """A folder is an RTP install if it has a few of the standard asset folders with files."""
    fm = _folder_map(root)
    hits = sum(1 for f in ("charset", "chipset", "music", "sound", "system", "title") if f in fm)
    return hits >= 3


def game_resource_names(game_dir: Path) -> dict[str, set[str]]:
    """What the game already has: folder (lowercase) -> base names (lowercase)."""
    out: dict[str, set[str]] = {}
    for name, d in _folder_map(game_dir).items():
        out[name] = {p.stem.lower() for p in d.iterdir() if p.is_file()}
    return out


# ---------------------------------------------------------------- engine kind + language of a game
def is_2003(kind: str) -> bool:
    """``kind`` is a GameRecord/EngineKind string such as "RPG Maker 2003"."""
    return "2003" in str(kind)


def game_kind(game_dir: Path) -> str:
    """"RPG Maker 2000" / "RPG Maker 2003" read from the database."""
    ldb = next((p for p in Path(game_dir).iterdir() if p.name.lower() == "rpg_rt.ldb"), None)
    try:
        if ldb is not None and lcf.read_database(ldb).is_2003:
            return "RPG Maker 2003"
    except (OSError, ValueError):
        pass
    return "RPG Maker 2000"


def game_codepage(game_dir: Path) -> int:
    """The Windows code page the engine will read this game's text with (932 = Japanese, 1252 = Western…)."""
    from .translate.extract import detect_encoding
    try:
        return int(detect_encoding(Path(game_dir)).codepage)
    except Exception:  # noqa: BLE001 - a broken database means "assume Western"
        return 1252


# ---------------------------------------------------------------- the RTP name table
@dataclass(frozen=True)
class RtpName:
    folder: str          # RTP folder, as spelled in the pack ("CharSet")
    official: str        # official English file name (what the vendor pack contains), no extension
    aliases: dict        # column name -> name in that RTP edition ("JP", "Don Miguel", …)


# which table column holds the names a game in a given code page would use, besides English ones
_LANGUAGE_COLUMNS = {932: ("JP",), 1251: ("Russian",), 949: ("Korean",), 950: ("Traditional Chinese",),
                     936: ("Traditional Chinese",)}
_ENGLISH_COLUMNS = ("EN", "Don Miguel", "Don Miguel Extras", "Advocate", "Maker Universe")


@lru_cache(maxsize=2)
def rtp_names(kind: str) -> tuple[RtpName, ...]:
    """Every file of the official RTP for this engine, with its names in the other RTP editions."""
    file = paths.package_dir() / "core" / "data" / ("rtp_names_2003.csv" if is_2003(kind) else "rtp_names_2000.csv")
    out: list[RtpName] = []
    with open(file, encoding="utf-8", newline="") as f:
        rows = csv.reader(f)
        header = [h.strip() for h in next(rows)]
        canonical = {f.lower(): f for f in RTP_FOLDERS}
        folder = ""
        for row in rows:
            row = [c.strip() for c in row] + [""] * (len(header) - len(row))
            if row[0]:
                folder = canonical.get(row[0].lower(), row[0])
            official = row[header.index("EN")]
            if not folder or not official:
                continue
            aliases = {col: row[i] for i, col in enumerate(header) if i > 0 and row[i] and col != "EN"}
            out.append(RtpName(folder, official, aliases))
    return tuple(out)


def names_to_look_for(entry: RtpName, codepage: int) -> list[str]:
    """The file names a game in this language may use for ``entry``: official English first."""
    cols = _ENGLISH_COLUMNS if codepage not in _LANGUAGE_COLUMNS else ("EN",) + _LANGUAGE_COLUMNS[codepage]
    seen = {entry.official.lower()}
    out = [entry.official]
    for col in cols:
        n = entry.aliases.get(col, "")
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


@dataclass
class MissingRef:
    folder: str          # "Sound"
    name: str            # the name the game asks for (may be an alias), no extension
    official: str        # official English name of the RTP file that provides it

    @property
    def label(self) -> str:
        return f"{self.folder}/{self.name}" + (f" (RTP: {self.official})" if self.name.lower() != self.official.lower() else "")


def missing_rtp_files(game_dir: Path, kind: Optional[str] = None, codepage: Optional[int] = None) -> list[MissingRef]:
    """RTP files the game's data references but the game folder doesn't have, found with the name table
    alone (no RTP install needed). A game that claims FullPackageFlag=1 but still leans on RTP sounds shows
    up here. Every referenced name counts on its own: a game using both ChipSet/World and its Don Miguel
    name Basis needs both files (the PSP engine has no RTP to resolve aliases)."""
    game_dir = Path(game_dir)
    kind = kind or game_kind(game_dir)
    codepage = codepage or game_codepage(game_dir)
    scanner = lcf.ReferenceScanner.for_game(game_dir)
    have = game_resource_names(game_dir)
    out: list[MissingRef] = []
    taken: set[tuple[str, str]] = set()
    for entry in rtp_names(kind):
        present = have.get(entry.folder.lower(), set())
        for n in names_to_look_for(entry, codepage):
            key = (entry.folder.lower(), n.lower())
            if key in taken or n.lower() in present:
                continue
            if scanner.references(n):
                taken.add(key)
                out.append(MissingRef(entry.folder, n, entry.official))
    return out


# ---------------------------------------------------------------- planning a fill from an RTP folder
@dataclass
class RtpItem:
    folder: str          # folder name as spelled in the RTP
    src: Path            # file in the RTP
    name: str            # file name to write in the game (alias + the RTP file's extension)

    def __iter__(self):   # older callers unpack (folder, path)
        yield self.folder
        yield self.src


@dataclass
class RtpPlan:
    missing: list[RtpItem] = field(default_factory=list)


def plan_fill(game_dir: Path, rtp: RtpIndex, kind: Optional[str] = None, codepage: Optional[int] = None) -> RtpPlan:
    """Which RTP files to copy: every file the game references (under its official or an alias name)
    and doesn't have; one copy per referenced name (official and alias both referenced = two files)."""
    game_dir = Path(game_dir)
    scanner = lcf.ReferenceScanner.for_game(game_dir)
    have = game_resource_names(game_dir)
    kind = kind or game_kind(game_dir)
    codepage = codepage or game_codepage(game_dir)
    table = {(e.folder.lower(), e.official.lower()): e for e in rtp_names(kind)}
    plan = RtpPlan()
    taken: set[tuple[str, str]] = set()
    for folder, entries in rtp.files.items():
        present = have.get(folder, set())
        for base, path in entries.items():
            entry = table.get((folder, base))
            names = names_to_look_for(entry, codepage) if entry else [path.stem]
            for n in names:
                key = (folder, n.lower())
                if key in taken or n.lower() in present:
                    continue
                if scanner.references(n):
                    taken.add(key)
                    # the pack's own spelling when the game uses the official name; the alias otherwise
                    name = path.name if n.lower() == path.stem.lower() else n + path.suffix
                    plan.missing.append(RtpItem(path.parent.name, path, name))
    return plan


@dataclass
class RtpResult:
    copied: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def fill_rtp(game_dir: Path, rtp_root: Path, progress: Optional[ProgressFn] = None,
             cancel: Optional[CancelToken] = None, kind: Optional[str] = None) -> RtpResult:
    """Copy referenced-but-missing RTP files into the game; convert their audio for the PSP."""
    game_dir = Path(game_dir)
    rep = Reporter(progress)
    rep(-1, "Checking which RTP files the game needs…")
    plan = plan_fill(game_dir, RtpIndex.scan(rtp_root), kind)
    res = RtpResult()
    fm = _folder_map(game_dir)
    mp3 = me_music.used_by(game_dir)
    for i, item in enumerate(plan.missing):
        check(cancel)
        rep(i / max(len(plan.missing), 1), f"Adding RTP files ({i + 1} of {len(plan.missing)})…")
        d = fm.get(item.folder.lower())
        if d is None:
            d = game_dir / item.folder
            d.mkdir(exist_ok=True)
            fm[item.folder.lower()] = d
        dst = d / item.name
        rel = f"{d.name}/{item.name}"
        try:
            shutil.copyfile(item.src, dst)
            if d.name.lower() in ("music", "sound") and audio.needs_conversion(dst, d.name.lower() == "music", mp3):
                dst = audio.convert_path_in_place(dst, game_dir)
                rel = f"{d.name}/{dst.name}"
            res.copied.append(rel)
        except Exception as e:  # noqa: BLE001 - reported per file
            res.failed[rel] = str(e)
    rep(1.0, "RTP files added.")
    return res
