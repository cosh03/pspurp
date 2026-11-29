"""Game Boy Advance / Game Boy / Game Boy Color / NES ROMs through RetroArch 1.21.0 on the PSP.

Per-game folder on the card::

    PSP/GAME/<Folder>/EBOOT.PBP        our tiny loader, branded with the game's title and icon
    PSP/GAME/<Folder>/<rom>.gba
    PSP/GAME/<Folder>/rpgp-launch.txt  kind=gba  rom=<rom>  return=none

The loader chain-loads ``PSP/GAME/RetroArch/cores/<core>_libretro.PBP`` (our rebuilt cores) with the ROM. In the
launcher layout the game sits under ``PSP/GAME/RPGPocket/<Game>/`` without an EBOOT: the EasyRPG game picker reads
``kind`` / ``rom`` / ``title`` from ``rpgpocket.json`` and starts the core itself (returning to the picker on quit).
RetroArch keeps saves in ``PSP/RETROARCH/SAVEFILES/<rom name>.srm`` and save states in ``SAVESTATES/``.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Iterable, Optional

from ..report import CompatReport, Issue, Severity
from .base import (CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, file_sha256, folder_game_size,
                   humanise_name, read_launch_file, resolve_card_path, walk_files, write_launch_file)

RA_DIR = ("PSP", "RETROARCH")
CORES = {"gba": "gpsp", "gb": "gambatte", "gbc": "gambatte", "nes": "quicknes"}
_PREF = re.compile(r"(^|[^a-z])(en|eng|english|usa|us|u|e|europe|world)([^a-z]|$)", re.IGNORECASE)


def _rom_title(path: Path, kind: str) -> str:
    """Internal title from the ROM header (GBA: 12 bytes at 0xA0; GB/GBC: at 0x134), else the file name."""
    try:
        with open(path, "rb") as f:
            head = f.read(0x150)
    except OSError:
        head = b""
    raw = b""
    if kind == "gba" and len(head) >= 0xAC:
        raw = head[0xA0:0xAC]
    elif kind in ("gb", "gbc") and len(head) >= 0x144:
        raw = head[0x134:0x144]
        if raw[-1:] in (b"\x80", b"\xc0"):   # CGB flag shares the last byte
            raw = raw[:-1]
    text = raw.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
    # header titles are often internal codes ("GOODBOY0", "ZELDA DX"): trust them only when they read like a name
    if len(text) >= 6 and re.fullmatch(r"[A-Za-z][A-Za-z' ]+[A-Za-z]", text) and not re.search(r"\d", text):
        return humanise_name(text.lower()) if text.isupper() else text
    stem = re.sub(r"[\s_\-]+(en|us|eu|jp|ja|de|fr|es|it|pt|zh|ar|usa|europe|english)$", "", path.stem, flags=re.I)
    return humanise_name(stem)


class RetroSystem(GameSystem):
    runtime = "retroarch"
    saves_hint = ("RetroArch keeps the game's saves in PSP/RETROARCH/SAVEFILES and save states in "
                  "PSP/RETROARCH/SAVESTATES on the memory stick; RPG Pocket backs those up.")
    controls_hint = ("Hold Start for the RetroArch menu; “Quit RetroArch” returns to the RPG Pocket game picker, "
                     "or to the PSP menu when the game was started from its own icon.")

    def __init__(self, kind: str, label: str, long_label: str, exts: tuple) -> None:
        self.id = kind
        self.label = label
        self.long_label = long_label
        self.extensions = exts
        self.manifest_kind = kind

    @property
    def core(self) -> str:
        return CORES[self.id]

    # ---- detection ----------------------------------------------------------------------------
    def _roms(self, files: Iterable[Path]) -> list[Path]:
        return [p for p in files if p.suffix.lower() in self.extensions]

    def detect(self, root: Path) -> Optional[Detected]:
        roms = self._roms(walk_files(root))
        if not roms:
            return None
        pick = sorted(roms, key=lambda p: (0 if _PREF.search(p.stem) else 1, len(p.parts), p.name.lower()))[0]
        det = Detected(self.id, pick.parent, _rom_title(pick, self.id), pick.name, title_auto=True)
        others = [p.name for p in roms if p is not pick]
        if others:
            det.notes.append(f"The download held {len(roms)} ROM files; “{pick.name}” was used. Others: "
                             + ", ".join(others[:6]) + ("…" if len(others) > 6 else "") + ". To use another "
                             "one, add that file on its own.")
        return det

    def detect_names(self, names: Iterable[str]) -> bool:
        return any(n.lower().rsplit("/", 1)[-1].endswith(self.extensions) and not n.rsplit("/", 1)[-1].startswith("._")
                   for n in names)

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        lf = read_launch_file(folder)
        rom_value = lf.get("rom", "")
        if lf.get("kind", "").lower() == self.id and rom_value:
            rom_path = resolve_card_path(rom_value, folder, card_root)
        else:
            roms = [p for p in Path(folder).iterdir() if p.is_file() and p.suffix.lower() in self.extensions] \
                if Path(folder).is_dir() else []
            if lf or len(roms) != 1 or not (folder / "EBOOT.PBP").is_file():
                return None
            rom_path, rom_value = roms[0], roms[0].name
        sha = ""
        try:
            if rom_path is not None and rom_path.is_file():
                sha = file_sha256(rom_path)
        except OSError:
            pass
        rom_rel = rom_value if rom_path is None or not rom_path.is_relative_to(folder) else rom_path.relative_to(folder).as_posix()
        if rom_path is not None and not rom_path.is_relative_to(folder):
            rom_rel = str(rom_path)
        return CardFolderInfo(self.id, "", rom_rel, sha, folder_game_size(folder, self.is_user_file),
                              (folder / "EBOOT.PBP").is_file())

    # ---- import ---------------------------------------------------------------------------------
    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        rep(0.2, "Copying the ROM…")
        src = det.root / det.main_file
        from ..names import safe_file_part
        name = safe_file_part(src.name)
        shutil.copyfile(src, gdir / name)
        write_launch_file(gdir, self.id, name)
        rep(1.0, "ROM ready.")
        return Prepared(best_title(det), name, list(det.notes), title_auto=det.title_auto)

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        if self.id == "gba":
            rep.issues.append(Issue(Severity.INFO, "gba_speed",
                                    "Game Boy Advance games run through the gpSP emulator. Most play well; a few "
                                    "demanding ones may stutter on the PSP."))
        return rep

    # ---- PSP side ----------------------------------------------------------------------------
    def engine_eboot(self) -> Path:
        return bundled_runtime("retro-launcher", "EBOOT.PBP")

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title, "rom": rom, "core": self.core}

    # ---- saves ----------------------------------------------------------------------------------
    def _ra_dir(self, card_root: Optional[Path]) -> Optional[Path]:
        if card_root is None:
            return None
        base = Path(card_root)
        psp = next((c for c in base.iterdir() if c.is_dir() and c.name.lower() == "psp"), base / "PSP") \
            if base.is_dir() else base / "PSP"
        ra = next((c for c in psp.iterdir() if c.is_dir() and c.name.lower() == "retroarch"), psp / "RETROARCH") \
            if psp.is_dir() else psp / "RETROARCH"
        return ra

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        ra = self._ra_dir(card_root)
        if ra is None or not rom:
            return []
        stem = Path(rom).stem.lower()
        out: list[SaveFile] = []
        for sub in ("SAVEFILES", "SAVESTATES"):
            d = next((c for c in ra.iterdir() if c.is_dir() and c.name.lower() == sub.lower()), None) if ra.is_dir() else None
            if d is None:
                continue
            for p in sorted(d.iterdir()):
                if p.is_file() and p.stem.lower().split(".")[0] == stem and (
                        sub == "SAVEFILES" or ".state" in p.name.lower()):
                    out.append(SaveFile(f"{sub}/{p.name}", p))
        return out

    def save_target(self, folder: Path, card_root: Optional[Path], rom: str, label: str) -> Path:
        ra = self._ra_dir(card_root)
        if ra is None or "/" not in label:
            return Path(folder) / label
        sub, name = label.split("/", 1)
        d = next((c for c in ra.iterdir() if c.is_dir() and c.name.lower() == sub.lower()), ra / sub) if ra.is_dir() else ra / sub
        return d / name

    def is_user_file(self, rel: str) -> bool:
        return False


def best_title(det: Detected) -> str:
    """The zip / folder the ROM came in is usually named after the game ("goodboy-galaxy-demo-gba.zip"); the ROM
    file or its header title ("GOODBOY0") less so. The most readable (most words) wins, the source first on a tie."""
    cands = [det.title]
    src = det.extra.get("source_stem", "")
    if src:
        cands.insert(0, humanise_name(src))
    cands = [c for c in cands if c and c != "Game"]
    return max(cands, key=lambda c: len(c.split())) if cands else det.title


GBA = RetroSystem("gba", "GBA", "Game Boy Advance", (".gba",))
GB = RetroSystem("gb", "GB", "Game Boy", (".gb",))
GBC = RetroSystem("gbc", "GBC", "Game Boy Color", (".gbc",))
NES = RetroSystem("nes", "NES", "NES", (".nes",))
