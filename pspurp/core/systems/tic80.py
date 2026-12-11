"""TIC-80 cartridges (.tic) through our TIC-80 PSP player (Lua carts only).

Per-game folder: ``EBOOT.PBP`` (the player, branded) + the cart + ``pspurp-launch.txt`` (kind=tic80, rom=<cart>).
A TIC-80 HTML5 export (``index.html`` + ``tic80.js`` + ``cart.tic``, as on itch.io) is imported by taking its
``cart.tic``. The player keeps ``pmem()`` data in ``<cart name>.pmem`` next to the cart and writes ``lastrun.log``.
"""
from __future__ import annotations

import re
import shutil
import struct
import zlib
from pathlib import Path
from typing import Iterable, Optional

from PIL import Image

from ..errors import UnsupportedGameError
from ..report import CompatReport, Issue, Severity, plural
from .base import (CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, file_sha256,
                   folder_game_size, humanise_name, read_launch_file, resolve_card_path, tidy_title, walk_files,
                   write_launch_file)

MAX_CART = 2 * 1024 * 1024
CHUNK_CODE, CHUNK_PALETTE, CHUNK_CODE_ZIP, CHUNK_SCREEN, CHUNK_BINARY, CHUNK_LANG = 5, 12, 16, 18, 19, 20
KNOWN_CHUNKS = set(range(0, 21))
SCREEN_W, SCREEN_H = 240, 136
# LANG chunk ids (TIC-80 src/api/*.c)
LANG_IDS = {10: "lua", 11: "ruby", 12: "js", 13: "moon", 14: "fennel", 15: "squirrel", 16: "wren", 17: "wasm",
            18: "janet", 19: "scheme", 20: "python", 22: "forth", 0x55: "miniscript", 0x66: "gravity"}
LANG_NAMES = {"lua": "Lua", "ruby": "Ruby", "js": "JavaScript", "moon": "MoonScript", "fennel": "Fennel",
              "squirrel": "Squirrel", "wren": "Wren", "wasm": "WebAssembly", "janet": "Janet", "scheme": "Scheme",
              "python": "Python", "forth": "Forth", "miniscript": "MiniScript", "gravity": "Gravity"}
# TIC-80's default palette (SWEETIE-16), for carts without a palette chunk
SWEETIE16 = bytes.fromhex("1a1c2c5d275db13e53ef7d57ffcd75a7f07038b76425717929366f3b5dc941a6f673eff7f4f4f494b0c2"
                          "566c86333c57")
_META = re.compile(r"^\s*(?:--|//|#|;;|;|\\)\s*(\w+):\s*(.*?)\s*$", re.M)


def chunks(data: bytes) -> Optional[list[tuple[int, int, bytes]]]:
    """(type, bank, payload) of every chunk, or None when ``data`` is no TIC-80 cart."""
    out: list[tuple[int, int, bytes]] = []
    i = 0
    while i + 4 <= len(data):
        head = data[i]
        ctype, bank = head & 0x1F, head >> 5
        size = struct.unpack_from("<H", data, i + 1)[0]
        if size == 0 and ctype in (CHUNK_CODE, CHUNK_BINARY):
            size = 0x10000
        if ctype not in KNOWN_CHUNKS:
            return None
        out.append((ctype, bank, data[i + 4:i + 4 + size]))
        i += 4 + size
    if i < len(data) - 3 or not any(t in (CHUNK_CODE, CHUNK_CODE_ZIP, CHUNK_BINARY) for t, _, _ in out):
        return None
    return out


def read_cart(path: Path) -> Optional[bytes]:
    try:
        if not Path(path).is_file() or Path(path).stat().st_size > MAX_CART:
            return None
        data = Path(path).read_bytes()
    except OSError:
        return None
    return data if chunks(data) is not None else None


def cart_code(data: bytes) -> str:
    """The cart's source code: the code banks joined from the highest bank down (as TIC-80 does)."""
    parts = chunks(data) or []
    code = {b: p for t, b, p in parts if t == CHUNK_CODE}
    if code:
        return b"".join(code[b] for b in sorted(code, reverse=True)).split(b"\0", 1)[0].decode("utf-8", "replace")
    for t, _, p in parts:
        if t == CHUNK_CODE_ZIP:
            try:
                return zlib.decompress(p).split(b"\0", 1)[0].decode("utf-8", "replace")
            except zlib.error:
                return ""
    return ""


def meta(code: str) -> dict[str, str]:
    """The ``-- key: value`` lines at the top of the code (title, author, script …)."""
    out: dict[str, str] = {}
    for m in _META.finditer(code[:4096]):
        out.setdefault(m.group(1).lower(), m.group(2))
    return out


def cart_language(data: bytes) -> str:
    """"lua", "python", "fennel" … (TIC-80 runs a cart without a tag or LANG chunk as Lua)."""
    for t, _, p in chunks(data) or []:
        if t == CHUNK_LANG and p:
            return LANG_IDS.get(p[0], "unknown")
    tag = meta(cart_code(data)).get("script", "").strip().lower()
    return tag.split()[0] if tag else "lua"


def cart_title(path: Path, data: Optional[bytes] = None) -> tuple[str, bool]:
    data = data if data is not None else read_cart(path)
    t = meta(cart_code(data)).get("title", "").strip() if data else ""
    if t:
        return tidy_title(t), False
    stem = Path(path).stem
    if stem.lower() == "cart":           # an HTML5 export's cart.tic: the folder names the game better
        stem = Path(path).parent.name or stem
    return humanise_name(stem), True


def cover_image(data: bytes) -> Optional[Image.Image]:
    """The cart's cover (the screenshot TIC-80 saves into the cart), None when it has none or it is blank."""
    parts = chunks(data) or []
    screen = next((p for t, b, p in parts if t == CHUNK_SCREEN and b == 0), None)
    if not screen:
        return None
    screen = screen.ljust(SCREEN_W * SCREEN_H // 2, b"\0")   # TIC-80 drops trailing zero bytes of a chunk
    pal = next((p for t, b, p in parts if t == CHUNK_PALETTE and b == 0), b"")[:48].ljust(48, b"\0")
    if not any(pal):
        pal = SWEETIE16
    px = bytearray(SCREEN_W * SCREEN_H)
    for i, byte in enumerate(screen[:SCREEN_W * SCREEN_H // 2]):
        px[2 * i] = byte & 0x0F
        px[2 * i + 1] = byte >> 4
    if len(set(px)) < 2:
        return None
    img = Image.frombytes("P", (SCREEN_W, SCREEN_H), bytes(px))
    img.putpalette(list(pal) + [0] * (768 - 48))
    return img.convert("RGB")


class Tic80System(GameSystem):
    id = "tic80"
    label = "TIC-80"
    long_label = "TIC-80"
    standalone_only = True
    manifest_kind = "tic80"
    extensions = (".tic",)
    controls_hint = ("D-pad or stick moves, Cross = A, Circle = B, Square = X, Triangle = Y. Start = Enter, "
                     "Select = Space. L + R + Start or HOME quits.")
    saves_hint = "pmem() save data is kept next to the cart on the memory stick (<cart>.pmem)."
    settings_hint = "Runs Lua carts. Carts written in other TIC-80 languages (Python, Fennel, JavaScript…) don't run."
    prefers_store_cover = True

    def _carts(self, root: Path) -> list[tuple[Path, bytes]]:
        out = []
        for p in walk_files(root):
            if p.suffix.lower() == ".tic":
                data = read_cart(p)
                if data is not None:
                    out.append((p, data))
        # an HTML5 export's cart.tic and top-level carts first
        out.sort(key=lambda c: (len(c[0].parts), c[0].name.lower() != "cart.tic", c[0].name.lower()))
        return out

    def detect(self, root: Path) -> Optional[Detected]:
        carts = self._carts(root)
        if not carts:
            return None
        path, data = carts[0]
        lang = cart_language(data)
        title, guessed = cart_title(path, data)
        if lang != "lua":
            name = LANG_NAMES.get(lang, lang.title() if lang else "another language")
            raise UnsupportedGameError(f"{title} is a TIC-80 game written in {name}. The PSP's TIC-80 player runs "
                                       "Lua carts only.", f"TIC-80 ({name})")
        det = Detected(self.id, path.parent, title, path.name, title_auto=guessed)
        if (path.parent / "tic80.js").is_file() or (path.parent / "tic80.wasm").is_file():
            det.notes.append("The cart was taken out of its TIC-80 browser version.")
        if len(carts) > 1:
            det.notes.append(f"The download held {plural(len(carts) - 1, 'more cart')}; add one on its own if you want it "
                             "as a separate game.")
        return det

    def detect_names(self, names: Iterable[str]) -> bool:
        return any(n.lower().endswith(".tic") for n in names)

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        lf = read_launch_file(folder)
        if lf.get("kind", "").lower() != self.id or not lf.get("rom"):
            return None
        rom_path = resolve_card_path(lf["rom"], folder, card_root)
        sha, title = "", ""
        try:
            if rom_path is not None and rom_path.is_file():
                sha = file_sha256(rom_path)
                title = cart_title(rom_path)[0]
        except OSError:
            pass
        rel = lf["rom"]
        if rom_path is not None and rom_path.is_relative_to(folder):
            rel = rom_path.relative_to(folder).as_posix()
        return CardFolderInfo(self.id, title, rel, sha, folder_game_size(folder, self.is_user_file),
                              (Path(folder) / "EBOOT.PBP").is_file())

    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        from ..names import safe_file_part
        rep(0.2, "Copying the cart…")
        src = det.root / det.main_file
        name = safe_file_part(src.name)
        if name.lower() == "cart.tic":         # HTML5 export: name the cart after the game (its pmem file too)
            name = safe_file_part(re.sub(r"[^\w\- ]+", "", det.title).strip().replace(" ", "_") or "cart") + ".tic"
        shutil.copyfile(src, gdir / name)
        write_launch_file(gdir, self.id, name)
        rep(1.0, "Cart ready.")
        return Prepared(det.title, name, list(det.notes), title_auto=det.title_auto)

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        rep.issues.append(Issue(Severity.INFO, "tic80_speed",
                                "Most carts run at full speed. Very heavy carts (3D, per-pixel effects) run slowly "
                                "on the PSP's 333 MHz CPU."))
        return rep

    def pickable_images(self, gdir: Path) -> list[Path]:
        return [p for p in sorted(Path(gdir).iterdir()) if p.is_file() and p.suffix.lower() == ".tic"
                and (d := read_cart(p)) is not None and cover_image(d) is not None]

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        imgs = self.pickable_images(gdir)
        rom = read_launch_file(Path(gdir)).get("rom", "").lower()
        imgs.sort(key=lambda p: p.name.lower() != rom)
        return imgs[0] if imgs else None

    def load_cover(self, path: Path):
        if Path(path).suffix.lower() == ".tic":
            data = read_cart(Path(path))
            img = cover_image(data) if data else None
            if img is not None:
                return img
        return super().load_cover(path)

    def engine_eboot(self) -> Path:
        return bundled_runtime("tic80", "EBOOT.PBP")

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title, "rom": rom}

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        try:
            return [SaveFile(p.name, p) for p in sorted(Path(folder).iterdir())
                    if p.is_file() and p.suffix.lower() == ".pmem"]
        except OSError:
            return []

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower()
        return low.endswith(".pmem") or low == "lastrun.log"
