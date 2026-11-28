"""RTP fill: copy in only the RTP files a game references but lacks (audio converted on the way)."""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import audio, lcf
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


@dataclass
class RtpPlan:
    missing: list[tuple[str, Path]] = field(default_factory=list)  # (rtp folder name, rtp file)


def plan_fill(game_dir: Path, rtp: RtpIndex) -> RtpPlan:
    scanner = lcf.ReferenceScanner.for_game(game_dir)
    have = game_resource_names(game_dir)
    plan = RtpPlan()
    for folder, entries in rtp.files.items():
        present = have.get(folder, set())
        for base, path in entries.items():
            if base in present:
                continue
            if scanner.references(path.stem):
                real_folder = path.parent.name
                plan.missing.append((real_folder, path))
    return plan


@dataclass
class RtpResult:
    copied: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def fill_rtp(game_dir: Path, rtp_root: Path, progress: Optional[ProgressFn] = None,
             cancel: Optional[CancelToken] = None) -> RtpResult:
    """Copy referenced-but-missing RTP files into the game; convert their audio for the PSP."""
    game_dir = Path(game_dir)
    rep = Reporter(progress)
    rep(-1, "Checking which RTP files the game needs…")
    plan = plan_fill(game_dir, RtpIndex.scan(rtp_root))
    res = RtpResult()
    fm = _folder_map(game_dir)
    for i, (folder, src) in enumerate(plan.missing):
        check(cancel)
        rep(i / max(len(plan.missing), 1), f"Adding RTP files ({i + 1} of {len(plan.missing)})…")
        d = fm.get(folder.lower())
        if d is None:
            d = game_dir / folder
            d.mkdir(exist_ok=True)
            fm[folder.lower()] = d
        dst = d / src.name
        rel = f"{d.name}/{src.name}"
        try:
            shutil.copyfile(src, dst)
            if d.name.lower() in ("music", "sound") and audio.needs_conversion(dst, d.name.lower() == "music"):
                dst = audio.convert_path_in_place(dst, game_dir)
                rel = f"{d.name}/{dst.name}"
            res.copied.append(rel)
        except Exception as e:  # noqa: BLE001 - reported per file
            res.failed[rel] = str(e)
    rep(1.0, "RTP files added.")
    return res
