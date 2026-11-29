"""PICO-8 cartridges (.p8 / .p8.png) through our FAKE-08 port.

Per-game folder: ``EBOOT.PBP`` (the player, branded) + the cart + ``rpgp-launch.txt`` (kind=pico8, rom=<cart>).
The player writes its save data (cartdata) to ``cdata/`` next to the EBOOT, its screen-size choice to
``settings.ini`` and a log to ``pico.log``; ``psp.ini`` (optional) holds ``audiorate=`` / ``maxskip=``.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Iterable, Optional

from PIL import Image

from ..report import CompatReport, Issue, Severity
from . import webexport
from .base import (CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, file_sha256, folder_game_size,
                   humanise_name, read_launch_file, resolve_card_path, walk_files, write_launch_file)

LABEL_BOX = (16, 24, 144, 152)   # the 128x128 label inside a 160x205 .p8.png cart


def is_cart(name: str) -> bool:
    n = name.lower()
    return n.endswith(".p8") or n.endswith(".p8.png")


def _title_from_code(code: str) -> Optional[str]:
    """The ``-- title`` comment PICO-8 carts start with (``-- by author`` on the next line)."""
    for ln in code.replace("\r", "").split("\n")[:4]:
        m = re.match(r"^\s*--\s*(.+?)\s*$", ln)
        if not m:
            if ln.strip():
                return None
            continue
        t = m.group(1).strip("-* ")
        if t and not re.match(r"^(by\s|v\d|http|\(c\)|©)", t, re.I):
            t = t[:60]
            return t.title() if t == t.lower() else t     # PICO-8 can't type capitals: "dank tomb" → "Dank Tomb"
    return None


def cart_code(path: Path) -> Optional[str]:
    """The Lua code of a cart: the ``__lua__`` section of a .p8, or decoded from a .p8.png (see :mod:`p8png`)."""
    try:
        if path.name.lower().endswith(".p8"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if not text.lower().startswith("pico-8 cartridge"):
                return None
            m = re.search(r"^__lua__\n(.*?)(?=^__\w+__$|\Z)", text, re.M | re.S)
            return m.group(1) if m else ""
        if path.name.lower().endswith(".p8.png"):
            from .p8png import code_from_png
            return code_from_png(path)
    except (OSError, ValueError):
        return None
    return None


def cart_title(path: Path) -> tuple[str, bool]:
    """(title, guessed): the cart's own ``-- title`` line when it has one, else a cleaned-up file name."""
    code = cart_code(path)
    if code:
        t = _title_from_code(code)
        if t:
            return t, False
    stem = path.name[:-len(".p8.png")] if path.name.lower().endswith(".p8.png") else path.stem
    return humanise_name(stem), True


class Pico8System(GameSystem):
    id = "pico8"
    label = "PICO-8"
    long_label = "PICO-8"
    standalone_only = True
    manifest_kind = "pico8"
    extensions = (".p8", ".p8.png")
    controls_hint = ("Cross or Triangle = PICO-8 “O”, Circle or Square = “X”. Start opens the pause menu, Select "
                     "switches the screen size, HOME quits (saves first).")
    saves_hint = "Cart save data is kept in the cdata folder of the game on the memory stick."
    settings_hint = ("Optional psp.ini next to the game on the memory stick: audiorate=22050 (original sound "
                     "quality, more CPU; default 11025), maxskip=3 (frames that may be skipped to keep full speed).")

    def detect(self, root: Path) -> Optional[Detected]:
        carts = [p for p in walk_files(root) if is_cart(p.name)]
        if not carts:
            return self._detect_web(root)
        carts.sort(key=lambda p: (0 if p.name.lower().endswith(".png") else 1, len(p.parts), p.name.lower()))
        pick = carts[0]
        title, guessed = cart_title(pick)
        det = Detected(self.id, pick.parent, title, pick.name, title_auto=guessed)
        if len(carts) > 1:
            det.notes.append(f"The download held {len(carts)} carts; “{pick.name}” was used. Add another cart on its own if "
                             "you want that one.")
        return det

    def _detect_web(self, root: Path) -> Optional[Detected]:
        """A PICO-8 web export (page + .js with the carts as byte lists): the carts are rebuilt as .p8.png."""
        found = webexport.find_pico8_export(root)
        if found is None:
            return None
        js, carts = found
        from .p8png import code_from_rom
        code = code_from_rom(carts[0][1])
        title = _title_from_code(code) if code else None
        stem = webexport.png_cart_name(carts[0][0])[:-len(".p8.png")]
        det = Detected(self.id, js.parent, title or humanise_name(stem), js.name, title_auto=not title,
                       extra={"form": "web", "carts": carts})
        det.notes.append(webexport.WEB_NOTE + ": the cart was taken out of its PICO-8 web export."
                         + (f" It comes with {len(carts) - 1} more cart(s) it loads itself." if len(carts) > 1 else ""))
        return det

    def detect_names(self, names: Iterable[str]) -> bool:
        # a web export (page + script) can't be told from other browser games by its names alone: the pre-download
        # check lets such html zips through (itch.precheck_upload) and the import decides
        return any(is_cart(n.rsplit("/", 1)[-1]) for n in names)

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        lf = read_launch_file(folder)
        if lf.get("kind", "").lower() != self.id or not lf.get("rom"):
            return None
        rom_path = resolve_card_path(lf["rom"], folder, card_root)
        sha = ""
        try:
            if rom_path is not None and rom_path.is_file():
                sha = file_sha256(rom_path)
        except OSError:
            pass
        rel = lf["rom"]
        if rom_path is not None and rom_path.is_relative_to(folder):
            rel = rom_path.relative_to(folder).as_posix()
        elif rom_path is not None:
            rel = str(rom_path)
        return CardFolderInfo(self.id, "", rel, sha, folder_game_size(folder, self.is_user_file),
                              (folder / "EBOOT.PBP").is_file())

    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        from ..names import safe_file_part
        if det.extra.get("form") == "web":
            rep(0.2, "Rebuilding the cart from the web export…")
            names: list[str] = []
            for cart_name, rom in det.extra["carts"]:
                name = safe_file_part(webexport.png_cart_name(cart_name))
                if name.lower() in (n.lower() for n in names):
                    continue
                (gdir / name).write_bytes(webexport.rom_to_png(rom))
                names.append(name)
            write_launch_file(gdir, self.id, names[0])
            rep(1.0, "Cart ready.")
            return Prepared(det.title, names[0], list(det.notes), title_auto=det.title_auto)
        rep(0.2, "Copying the cart…")
        src = det.root / det.main_file
        name = safe_file_part(src.name)
        shutil.copyfile(src, gdir / name)
        write_launch_file(gdir, self.id, name)
        rep(1.0, "Cart ready.")
        return Prepared(det.title, name, list(det.notes), title_auto=det.title_auto)

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        rep.issues.append(Issue(Severity.INFO, "pico8_speed",
                                "Simple carts run at full speed. Heavy 60 fps carts (lots of lighting or particles) "
                                "may draw fewer frames on the PSP; the game itself keeps its pace."))
        return rep

    def pickable_images(self, gdir: Path) -> list[Path]:
        return [p for p in sorted(Path(gdir).iterdir()) if p.is_file() and p.name.lower().endswith(".p8.png")]

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        imgs = self.pickable_images(gdir)
        return imgs[0] if imgs else None

    def load_cover(self, path: Path):
        if Path(path).name.lower().endswith(".p8.png"):
            img = self.label_image(Path(path))
            if img is not None:
                return img
        return super().load_cover(path)

    @staticmethod
    def label_image(cart_png: Path) -> Optional[Image.Image]:
        """The 128x128 label drawn on a .p8.png cart (the picture most carts show as their cover)."""
        try:
            with Image.open(cart_png) as im:
                if im.size != (160, 205):
                    return im.convert("RGB")
                return im.convert("RGB").crop(LABEL_BOX)
        except (OSError, ValueError):
            return None

    def engine_eboot(self) -> Path:
        return bundled_runtime("pico8", "EBOOT.PBP")

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title, "rom": rom}

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        d = Path(folder) / "cdata"
        if not d.is_dir():
            return []
        return [SaveFile(f"cdata/{p.name}", p) for p in sorted(d.iterdir()) if p.is_file()]

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower()
        return low.startswith("cdata/") or low in ("psp.ini", "settings.ini", "pico.log")
