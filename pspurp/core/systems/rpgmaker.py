"""RPG Maker 2000/2003 through our EasyRPG PSP engine: a thin wrapper over the existing modules."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Optional

from .. import detect, images, paths, pbp, report as reportmod
from ..errors import NoGameFoundError
from ..settings import Layout
from .base import CardFolderInfo, Detected, GameSystem, SaveFile

SAVE_RE = re.compile(r"^save\d+\.lsd$", re.IGNORECASE)


class RpgMakerSystem(GameSystem):
    id = "rpgmaker"
    label = "RPG Maker"
    long_label = "RPG Maker 2000/2003"
    manifest_kind = "game"
    keep_sfo_flags = False          # fresh SFO with MEMSIZE=1, as always
    controls_hint = "Select + R opens the quick save menu. The player's controls are shared by all RPG Maker games (Settings)."
    saves_hint = "Saves are the Save01.lsd… files in the game's folder on the memory stick."

    def detect(self, root: Path) -> Optional[Detected]:
        try:
            d = detect.detect_game(root)
        except NoGameFoundError:
            return None
        return Detected(self.id, d.root, d.title, extra={"game": d})

    def detect_names(self, names: Iterable[str]) -> bool:
        return detect.has_2k_markers(names)

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        return None   # sync.py has its own, older path for RPG Maker hand copies (RPG_RT.ldb fingerprint)

    def prepare(self, det, gdir, rep, cancel):   # the importer runs the RPG Maker pipeline itself
        raise NotImplementedError("handled by importer.import_game")

    def report(self, gdir: Path, rom: str = ""):
        return reportmod.build_report(gdir)

    def pickable_images(self, gdir: Path) -> list[Path]:
        return images.list_game_images(gdir)

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        return images.find_title_screen(gdir, title_name)

    def engine_eboot(self) -> Path:
        return paths.engine_eboot()

    def brand(self, title, disc_id, icon0, pic1, engine=None) -> bytes:
        return pbp.brand_eboot(engine or self.engine_eboot(), title, disc_id, icon0, pic1)

    def effective_layout(self, layout: Layout) -> Layout:
        return layout

    usual_saves = tuple(f"Save{n:02d}.lsd" for n in range(1, 16))

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        try:
            return [SaveFile(p.name, p) for p in sorted(Path(folder).iterdir())
                    if p.is_file() and SAVE_RE.match(p.name)]
        except OSError:
            return []

    def is_user_file(self, rel: str) -> bool:
        return bool(SAVE_RE.match(rel.rsplit("/", 1)[-1]))
