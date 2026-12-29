"""Web exports that carry a real game PSPURP can put on the PSP.

Two kinds are taken apart here (no browser, nothing executed — the files are only read):

* **love.js** (LÖVE compiled to WebAssembly): ``love.js`` / ``love.wasm`` + ``game.js`` + ``game.data``. ``game.data``
  is Emscripten's file_packager blob; ``game.js`` describes it in a ``loadPackage({"files": [{"filename", "start",
  "end"}…]})`` call. Usually the blob holds one ``/game.love`` (often the whole data file *is* the .love zip, even
  when ``game.js`` is the stock template with other offsets); older exports pack the game folder file by file.
* **PICO-8 web export**: ``<name>.html`` + ``<name>.js``; the .js starts with ``var _cartname=[…]`` and
  ``var _cartdat=[…]`` — every cart's 32 KB ROM (0x8000 bytes, code compressed at 0x4300) as a byte list.
  We rebuild each cart as a ``.p8.png`` (FAKE-08 reads ``.p8`` text and ``.p8.png``, not raw ROMs). A ROM has no
  label, so the rebuilt cart's label stays empty (the game's icon comes from the itch cover or a title card).

Everything else built for browsers (Unity WebGL, Godot web, Construct, GameMaker HTML5, GDevelop, Twine…) stays
refused, by name where it can be told (``detect.ENGINE_MARKERS`` / ``web_engine_in_page``).
"""
from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from ..detect import GAMEMAKER_BROWSER
from .base import walk_files

MAX_JS = 64 * 1024 * 1024          # a PICO-8 export's .js is ~1.7 MB per cart as text; love.js' game.js ~11 KB
MAX_DATA = 512 * 1024 * 1024
WEB_NOTE = "Browser version – converted for PSP"

# ---------------------------------------------------------------------------------------- love.js
_LOADPKG = re.compile(r"loadPackage\(\s*\{")
_PKG_NAME = re.compile(r"""(?:REMOTE_PACKAGE_BASE|PACKAGE_NAME)\s*=\s*['"]([^'"]+)['"]""")


def package_metadata(js: str) -> list[dict]:
    """Every ``loadPackage({...})`` metadata object in an Emscripten loader script (as dicts)."""
    out = []
    dec = json.JSONDecoder()
    for m in _LOADPKG.finditer(js):
        try:
            obj, _end = dec.raw_decode(js, m.end() - 1)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("files"), list):
            out.append(obj)
    return out


def package_files(js: str) -> list[tuple[str, int, int]]:
    """(filename, start, end) of every file in the package, from the first metadata object that lists files."""
    for meta in package_metadata(js):
        files = []
        for f in meta["files"]:
            try:
                name, start, end = str(f["filename"]), int(f["start"]), int(f["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if f.get("crunched"):
                continue          # crunch-compressed textures: not something a LÖVE game ships
            if 0 <= start <= end:
                files.append((name, start, end))
        if files:
            return files
    return []


def _zip_main_dir(z: zipfile.ZipFile) -> Optional[str]:
    """'' or 'Folder/' when the zip holds main.lua at its top (or in one top folder), else None."""
    names = [n for n in z.namelist() if not n.endswith("/")]
    low = {n.lower() for n in names}
    if "main.lua" in low:
        return ""
    for n in names:
        parts = n.split("/")
        if len(parts) == 2 and parts[1].lower() == "main.lua" and parts[0].lower() != "__macosx":
            return parts[0] + "/"
    return None


def is_love_zip_bytes(data: bytes) -> bool:
    if data[:2] != b"PK":
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return _zip_main_dir(z) is not None
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError):
        return False


def is_love_zip_file(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"PK":
                return False
        with zipfile.ZipFile(path) as z:
            return _zip_main_dir(z) is not None
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError):
        return False


@dataclass
class LoveWebExport:
    """A love.js export found in a folder: where the game is inside ``data``."""
    data: Path
    js: Optional[Path]
    form: str                                    # "zip" (data is the .love) / "slice" (one .love inside) / "files"
    start: int = 0
    end: int = 0
    files: list = field(default_factory=list)    # form "files": [(name, start, end)]


def _read_text(p: Path, limit: int = MAX_JS) -> Optional[str]:
    try:
        if p.stat().st_size > limit:
            return None
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _data_for(js_path: Path, js: str) -> Optional[Path]:
    m = _PKG_NAME.search(js)
    cands = []
    if m:
        cands.append(js_path.parent / Path(m.group(1)).name)
    cands += [js_path.with_suffix(".data"), js_path.parent / "game.data"]
    for c in cands:
        if c.is_file():
            return c
    return None


def _slice_is_love(data: Path, start: int, end: int) -> bool:
    try:
        with open(data, "rb") as f:
            f.seek(start)
            head = f.read(4)
        if head[:2] != b"PK" or end > data.stat().st_size:
            return False
        with open(data, "rb") as f:
            f.seek(start)
            return is_love_zip_bytes(f.read(end - start))
    except OSError:
        return False


def find_love_export(root: Path) -> Optional[LoveWebExport]:
    """A love.js export in an unpacked folder, or None."""
    files = walk_files(root, max_depth=4)
    datas = [p for p in files if p.suffix.lower() == ".data"]
    if not datas:
        return None
    for js_path in (p for p in files if p.suffix.lower() == ".js" and p.name.lower() not in ("love.js",)):
        js = _read_text(js_path)
        if not js or "loadPackage" not in js:
            continue
        data = _data_for(js_path, js)
        if data is None:
            continue
        found = _love_in_data(data, js_path, package_files(js))
        if found is not None:
            return found
    # no usable loader script: a .data next to love.js / love.wasm that is itself the .love
    for data in datas:
        sib = {p.name.lower() for p in data.parent.iterdir()}
        if ({"love.js", "love.wasm"} & sib) and is_love_zip_file(data):
            return LoveWebExport(data, None, "zip")
    return None


def _love_in_data(data: Path, js_path: Optional[Path], entries: list) -> Optional[LoveWebExport]:
    try:
        if data.stat().st_size > MAX_DATA:
            return None
    except OSError:
        return None
    if is_love_zip_file(data):
        return LoveWebExport(data, js_path, "zip")
    loves = [e for e in entries if e[0].lower().endswith(".love")]
    if len(loves) == 1 and _slice_is_love(data, loves[0][1], loves[0][2]):
        return LoveWebExport(data, js_path, "slice", loves[0][1], loves[0][2])
    size = data.stat().st_size
    if any(e[0].rsplit("/", 1)[-1].lower() == "main.lua" for e in entries) and all(e[2] <= size for e in entries):
        return LoveWebExport(data, js_path, "files", files=entries)
    return None


def _clean_rel(name: str) -> Optional[str]:
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or ":" in parts[0]:
        return None
    return "/".join(parts)


def extract_love_export(exp: LoveWebExport, dest: Path, cancel=None) -> None:
    """Unpack the LÖVE game held by a love.js export into ``dest`` (the game's own files, main.lua at the top)."""
    from ..archives import _extract_zip, _safe_target
    from ..jobs import Reporter, check
    dest.mkdir(parents=True, exist_ok=True)
    if exp.form == "zip":
        _extract_zip(exp.data, dest, Reporter(None), cancel)
        return
    with open(exp.data, "rb") as f:
        if exp.form == "slice":
            f.seek(exp.start)
            _extract_zip(io.BytesIO(f.read(exp.end - exp.start)), dest, Reporter(None), cancel)
            return
        mains = sorted((_clean_rel(e[0]) or "" for e in exp.files if e[0].rsplit("/", 1)[-1].lower() == "main.lua"),
                       key=lambda r: r.count("/"))
        prefix = mains[0].rsplit("/", 1)[0] + "/" if mains and "/" in mains[0] else ""
        for name, start, end in exp.files:
            check(cancel)
            rel = _clean_rel(name)
            if rel is None or not rel.startswith(prefix):
                continue
            target = _safe_target(dest, rel[len(prefix):])
            if target is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            f.seek(start)
            target.write_bytes(f.read(end - start))


def love_names(names: Iterable[str]) -> bool:
    """A zip listing that looks like a love.js export: a ``.data`` package next to love.js / love.wasm."""
    bases = [n.replace("\\", "/").rsplit("/", 1)[-1].lower() for n in names]
    return any(b.endswith(".data") for b in bases) and ("love.js" in bases or "love.wasm" in bases)


# ---------------------------------------------------------------------------------------- PICO-8
ROM_SIZE = 0x8000
_CARTNAME = re.compile(r"var\s+_cartname\s*=\s*\[(.*?)\]", re.S)
_CARTDAT = re.compile(r"var\s+_cartdat\s*=\s*\[")
_STR = re.compile(r"`([^`]*)`|\"([^\"]*)\"|'([^']*)'")


def is_pico8_js(text: str) -> bool:
    head = text[:4096]
    return "_cartdat" in head and ("_cartname" in head or "_cdpos" in head)


def pico8_carts(js: str) -> list[tuple[str, bytes]]:
    """(cart file name, 32 KB ROM) for every cart in a PICO-8 web export script; the first is the one that boots."""
    m = _CARTDAT.search(js)
    if not m:
        return []
    end = js.find("]", m.end())
    if end < 0:
        return []
    body = js[m.end():end]
    if re.search(r"[^0-9,\s]", body):
        return []
    data = bytes(int(x) & 0xFF for x in body.split(",") if x.strip())
    names = []
    nm = _CARTNAME.search(js)
    if nm:
        names = [next(g for g in s.groups() if g is not None) for s in _STR.finditer(nm.group(1))]
    count = len(data) // ROM_SIZE
    if count == 0:
        return []
    names = [n for n in names if n.strip()] or ["game.p8"]
    out = []
    for i in range(count):
        name = names[i] if i < len(names) else f"cart{i + 1}.p8"
        out.append((name, data[i * ROM_SIZE:(i + 1) * ROM_SIZE]))
    return out


def find_pico8_export(root: Path) -> Optional[tuple[Path, list[tuple[str, bytes]]]]:
    """(the export's .js, its carts) in an unpacked folder, or None."""
    for p in walk_files(root, max_depth=4):
        if p.suffix.lower() != ".js":
            continue
        try:
            with open(p, "rb") as f:
                head = f.read(4096).decode("latin-1")
        except OSError:
            continue
        if not is_pico8_js(head):
            continue
        js = _read_text(p)
        carts = pico8_carts(js) if js else []
        if carts:
            return p, carts
    return None


def pico8_names(names: Iterable[str]) -> bool:
    """A zip listing that may be a PICO-8 web export: one page and one script, nothing else of substance
    (``name.html`` + ``name.js`` as PICO-8 writes them, the page possibly renamed index.html for itch)."""
    files = [n.replace("\\", "/").rsplit("/", 1)[-1].lower() for n in names if n and not n.endswith("/")]
    files = [f for f in files if not f.startswith(".") and f not in ("readme.txt", "license.txt")]
    js = [f for f in files if f.endswith(".js")]
    html = [f for f in files if f.endswith((".html", ".htm"))]
    rest = [f for f in files if f not in js and f not in html and not f.endswith((".png", ".ico", ".css", ".txt"))]
    return len(js) == 1 and len(html) >= 1 and not rest and js[0] not in ("love.js",)


PICO8_PALETTE = (
    (0, 0, 0), (29, 43, 83), (126, 37, 83), (0, 135, 81), (171, 82, 54), (95, 87, 79), (194, 195, 199), (255, 241, 232),
    (255, 0, 77), (255, 163, 0), (255, 236, 39), (0, 228, 54), (41, 173, 255), (131, 118, 156), (255, 119, 168),
    (255, 204, 170),
)


def sprite_sheet_image(rom: bytes):
    """The cart's 128x128 sprite sheet (4 bits per pixel, low nibble first) as an RGB picture."""
    from PIL import Image
    im = Image.new("RGB", (128, 128))
    px = im.load()
    for i in range(0x2000):
        b = rom[i]
        y, x = divmod(i * 2, 128)
        px[x, y] = PICO8_PALETTE[b & 15]
        px[x + 1, y] = PICO8_PALETTE[b >> 4]
    return im


def rom_to_png(rom: bytes, label=None, version: int = 0) -> bytes:
    """A 160x205 ``.p8.png`` cart holding ``rom`` in the two low bits of every channel (byte = b | g<<2 | r<<4 |
    a<<6, as PICO-8 and FAKE-08 read it). ``label`` (128x128 PIL image) is drawn on it; default: an empty label (a
    ROM carries none; the sprite sheet drawn there looked like garbage as the game's icon)."""
    from PIL import Image, ImageDraw
    if len(rom) < ROM_SIZE:
        rom = rom + bytes(ROM_SIZE - len(rom))
    data = bytes(rom[:ROM_SIZE]) + bytes([version & 0xFF]) + bytes(160 * 205 - ROM_SIZE - 1)
    pic = Image.new("RGBA", (160, 205), (48, 48, 56, 255))
    d = ImageDraw.Draw(pic)
    d.rounded_rectangle((4, 4, 155, 200), radius=10, fill=(24, 24, 30, 255))
    if label is not None:
        pic.paste(label.convert("RGBA").resize((128, 128)), (16, 24))
    else:
        d.rectangle((16, 24, 143, 151), fill=(0, 0, 0, 255))
    raw = bytearray(pic.tobytes())
    for i, byte in enumerate(data):
        o = 4 * i
        raw[o] = (raw[o] & 0xFC) | ((byte >> 4) & 3)          # r
        raw[o + 1] = (raw[o + 1] & 0xFC) | ((byte >> 2) & 3)  # g
        raw[o + 2] = (raw[o + 2] & 0xFC) | (byte & 3)         # b
        raw[o + 3] = (raw[o + 3] & 0xFC) | ((byte >> 6) & 3)  # a
    out = io.BytesIO()
    Image.frombytes("RGBA", (160, 205), bytes(raw)).save(out, "PNG")
    return out.getvalue()


def png_cart_name(name: str) -> str:
    """``moss_moss.p8.png`` stays; ``level2.p8`` → ``level2.p8.png`` (the name ``load()`` asks FAKE-08 for, with the
    ``.png`` fallback it tries itself)."""
    base = Path(name.replace("\\", "/")).name or "game.p8"
    low = base.lower()
    if low.endswith(".p8.png"):
        return base
    if low.endswith(".p8"):
        return base + ".png"
    return base + ".p8.png"


# ---------------------------------------------------------------------------------------- other web engines
# (engine label, regex over the page / its scripts): only for telling the user what the game is made with.
WEB_PAGE_MARKERS = (
    ("Unity", re.compile(r"createUnityInstance|UnityLoader\.instantiate|\.framework\.js|unityweb")),
    ("Godot", re.compile(r"\$GODOT_|new Engine\(|godot\.js|GODOT_CONFIG")),
    ("Construct", re.compile(r"c3runtime|c2runtime|cr_createRuntime|Construct 3|Construct 2")),
    (GAMEMAKER_BROWSER, re.compile(r"GameMaker_Init|html5game/|YoYo Games")),
    ("GDevelop", re.compile(r"gdjs\.|GDevelop")),
    ("Twine", re.compile(r"<tw-storydata|tw-passagedata|SugarCube|Harlowe")),
    ("Defold", re.compile(r"dmloader\.js|Defold")),
    ("Ren'Py", re.compile(r"renpy-pre|RenPyWeb|renpy\.js")),
    ("Phaser", re.compile(r"phaser(\.min)?\.js|new Phaser\.Game")),
    ("PuzzleScript", re.compile(r"PuzzleScript")),
)


def web_engine_in_folder(root: Path) -> Optional[str]:
    """Name the engine of a browser-only game from its page and scripts (best effort), or None."""
    pages = [p for p in walk_files(root, max_depth=3) if p.suffix.lower() in (".html", ".htm", ".js")]
    for p in sorted(pages, key=lambda q: (q.suffix.lower() == ".js", len(q.parts)))[:12]:
        try:
            with open(p, "rb") as f:
                text = f.read(2 * 1024 * 1024).decode("utf-8", "replace")
        except OSError:
            continue
        for label, rx in WEB_PAGE_MARKERS:
            if rx.search(text):
                return label
    return None
