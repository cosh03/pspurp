"""Adventure Game Studio games through our AGS PSP player (AGS 3.6.3 engine with a PSP port).

An AGS game is its data library (``CLIB``): a standalone ``<game>.ags`` (Linux / Mac / web builds, or Windows
builds made without "attach to exe"), or the same data appended to the Windows ``<game>.exe``. The importer finds
the base library, copies it as ``<game>.ags`` (taking it out of the .exe when needed) and keeps every other game
file next to it (``audio.vox``, ``speech.vox``, other ``*.vox``, ``*.tra`` translations, ``acsetup.cfg``, split
library parts ``*.001``…). DLLs, ``winsetup.exe`` and the native engine binaries are left out.

Card folder: ``EBOOT.PBP`` (per-game layout: the player, branded; it runs the game in its own folder) + the game
files; in the PSPURP launcher layout the shared player ``players/ags`` gets ``argv[1]`` = the game folder.
The player writes its saves to ``saves/`` and ``lastrun.log`` in the game folder; a ``psp.cfg`` there overrides
the player's forced settings.
"""
from __future__ import annotations

import re
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable, Optional

from ..errors import UnsupportedGameError
from ..jobs import check
from ..report import CompatReport, Issue, Severity, human_size, plural
from . import ags_audio, ags_repack
from .base import (CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, file_sha256,
                   folder_game_size, humanise_name, tidy_title, walk_files)

HEAD_SIG = b"CLIB\x1a"
TAIL_SIG = b"CLIB\x01\x02\x03\x04SIGE"
LIB_VERSIONS = (6, 10, 11, 15, 20, 21, 30)
MAIN_DATA = ("game28.dta", "ac2game.dta")
GAME_SIG = b"Adventure Creator Game File v2"
DATA_FILE_NAMES = ("ac2game.dat", "agsgame.dat")
ENC_STRING = b"My\x01\xde\x04Jibzle"
ENC_SEED = 9338638
# game data format versions (Common/ac/game_version.h)
V230, V250, V330, V341 = 12, 18, 43, 48
V_CURRENT = 3060316          # 3.6.3.16: the newest format the PSP player (3.6.3.17) reads
PLAYER_VERSION = "3.6.3"
RESOLUTIONS = {0: (320, 200), 1: (320, 200), 2: (320, 240), 3: (640, 400), 4: (640, 480), 5: (800, 600),
               6: (1024, 768), 7: (1280, 720)}
PSP_W, PSP_H = 480, 272
BIG_GAME = 200 * 1024 * 1024
HUGE_GAME = 500 * 1024 * 1024
MIN_EXE = 64 * 1024
# plugins the PSP player has built in, or stubs for (Engine/plugin/agsplugin.cpp, plugin_stubs.cpp)
KNOWN_PLUGINS = {"agsflashlight", "agsblend", "ags_snowrain", "ags_snowrain20", "ags_parallax", "agspalrender",
                 "agsspritefont", "agsplugin.spritefont", "agstouch", "agsteam", "agsteam-unified",
                 "agsteam-disjoint", "agsgalaxy", "agsgalaxy-unified", "agsgalaxy-disjoint", "ags_shell", "agsshell",
                 "agsappopenurl", "agsjoy", "agswadjetutil"}
# left out of the game folder: Windows / Linux / Mac engine files, the setup program, junk
DROP_EXTS = {".dll", ".exe", ".so", ".dylib", ".pdb", ".sh", ".icns", ".command", ".bat", ".url", ".lnk"}
DROP_DIRS = {"lib", "lib32", "lib64", "licenses", "__macosx", "macos", "frameworks", "_codesignature"}
DROP_NAMES = {"thumbs.db", "desktop.ini", ".ds_store", "eboot.pbp", "pspurp.json", "lastrun.log",
              "agsdebug.log", "debuglog", "warnings.log"}
WEB_EXTS = {".js", ".wasm", ".html", ".htm", ".ico"}


# ---------------------------------------------------------------------------------------------- library format
@dataclass
class LibInfo:
    """Where an AGS data library sits in a file."""
    offset: int        # start of the CLIB header in the file (0 for a standalone .ags, > 0 appended to an .exe)
    version: int       # library format version (6, 10 … 30)
    is_base: bool      # the first file of the chain (holds the table of contents)
    end: int           # end of the library data (the .exe's tail marker left out)


def _read_at(f: BinaryIO, pos: int, n: int) -> bytes:
    f.seek(pos)
    return f.read(n)


def lib_info(path: Path) -> Optional[LibInfo]:
    """The AGS library in ``path`` (standalone, or appended to an executable), None when there is none."""
    try:
        size = Path(path).stat().st_size
        with open(path, "rb") as f:
            head = f.read(7)
            end = size
            if head[:5] == HEAD_SIG:
                off = 0
            else:
                if size < len(TAIL_SIG) + 8:
                    return None
                tail = _read_at(f, size - len(TAIL_SIG) - 8, len(TAIL_SIG) + 8)
                if tail[8:] != TAIL_SIG:
                    return None
                limit = size - len(TAIL_SIG) - len(HEAD_SIG)
                off = None
                # the offset before the marker is 64-bit (AGS 3.5+) or 32-bit (older); try both, as the engine does
                for cand, ender in ((struct.unpack("<q", tail[:8])[0], 8), (struct.unpack("<i", tail[4:8])[0], 4)):
                    if 0 < cand < limit and _read_at(f, cand, 5) == HEAD_SIG:
                        off, end = cand, size - len(TAIL_SIG) - ender
                        break
                if off is None:
                    return None
                head = _read_at(f, off, 7)
            ver = head[5] if len(head) > 5 else 0
            if ver not in LIB_VERSIONS:
                return None
            is_base = ver < 10 or (len(head) > 6 and head[6] == 0)
            return LibInfo(off, ver, is_base, end)
    except OSError:
        return None


def has_appended_data(path: Path) -> bool:
    """True for an executable with an AGS game appended (a Windows AGS game .exe)."""
    info = lib_info(path)
    return info is not None and info.offset > 0 and info.is_base


class _Reader:
    def __init__(self, data: bytes):
        self.d, self.i = data, 0

    def take(self, n: int) -> bytes:
        if self.i + n > len(self.d):
            raise ValueError("truncated")
        b = self.d[self.i:self.i + n]
        self.i += n
        return b

    def i8(self) -> int:
        return self.take(1)[0]

    def i16(self) -> int:
        return struct.unpack("<h", self.take(2))[0]

    def i32(self) -> int:
        return struct.unpack("<i", self.take(4))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def i64(self) -> int:
        return struct.unpack("<q", self.take(8))[0]

    def cstr(self, limit: int = 300) -> bytes:
        j = self.d.find(b"\0", self.i, self.i + limit)
        if j < 0:
            raise ValueError("string")
        s = self.d[self.i:j]
        self.i = j + 1
        return s


def _decrypt_text(b: bytes) -> bytes:
    out = bytearray()
    adx = 0
    for c in b:
        v = (c - ENC_STRING[adx]) & 0xFF
        if v == 0:
            break
        out.append(v)
        adx = 0 if adx + 1 > 10 else adx + 1
    return bytes(out)


class _Rand:
    def __init__(self, seed: int):
        self.v = seed & 0xFFFFFFFF

    def next(self) -> int:
        self.v = (self.v * 214013 + 2531011) & 0xFFFFFFFF
        return (self.v >> 16) & 0x7FFF


def _enc_bytes(r: _Reader, rnd: _Rand, n: int) -> bytes:
    return bytes((c - rnd.next()) & 0xFF for c in r.take(n))


def _enc_str(r: _Reader, rnd: _Rand, limit: int) -> bytes:
    out = bytearray()
    for _ in range(limit):
        c = (r.i8() - rnd.next()) & 0xFF
        if c == 0:
            break
        out.append(c)
    return bytes(out)


def read_toc(path: Path, info: Optional[LibInfo] = None, max_header: int = 4 << 20) -> Optional[list[tuple]]:
    """The library's table of contents: [(name, part, offset, size)] (offsets inside the library), or None
    (a part that isn't the first one, a damaged header, an asset of this part reaching past the library's end)."""
    info = info or lib_info(path)
    if info is None:
        return None
    toc = _parse_toc(path, info, max_header)
    if toc is None:
        return None
    length = info.end - info.offset
    for _name, part, off, size in toc:
        if part == 0 and (off < 0 or size < 0 or off + size > length):
            return None    # damaged or truncated (a v6 size also shifts every later asset's offset)
    return toc


def _parse_toc(path: Path, info: LibInfo, max_header: int) -> Optional[list[tuple]]:
    if not info.is_base:
        return None
    try:
        with open(path, "rb") as f:
            data = _read_at(f, info.offset, max_header)
    except OSError:
        return None
    r = _Reader(data)
    try:
        v = info.version
        if v < 10:
            # version 6 single-file library (AGS 2.x; some newer games still ship their audio.vox in it):
            # name-shift byte, 13-byte password, 13-byte names shifted by that byte, sizes, then the assets in order
            r.take(6)
            shift = r.i8()
            r.take(1)
            count = struct.unpack("<H", r.take(2))[0]
            r.take(13)
            names = [bytes((b - shift) & 0xFF for b in r.take(13).split(b"\0", 1)[0]).decode("latin-1")
                     for _ in range(count)]
            sizes = [r.u32() for _ in range(count)]
            r.take(2 * count)    # flags, ratio
            toc, off = [], r.i
            for name, size in zip(names, sizes):
                toc.append((name, 0, off, size))
                off += size
            return toc
        r.take(7)    # signature, version, part number
        toc: list[tuple] = []
        if v >= 30:
            r.i32()
            for _ in range(r.u32()):
                r.cstr()
            for _ in range(r.u32()):
                name = r.cstr().decode("latin-1")
                part = r.i8()
                toc.append((name, part, r.i64(), r.i64()))
            return toc
        if v == 21:
            rnd = _Rand(r.i32() + ENC_SEED)
            nparts = struct.unpack("<I", _enc_bytes(r, rnd, 4))[0]
            for _ in range(nparts):
                _enc_str(r, rnd, 50)
            count = struct.unpack("<I", _enc_bytes(r, rnd, 4))[0]
            if count > 100000:
                return None
            names = [_enc_str(r, rnd, 100).decode("latin-1") for _ in range(count)]
            offs = [struct.unpack("<I", _enc_bytes(r, rnd, 4))[0] for _ in range(count)]
            sizes = [struct.unpack("<I", _enc_bytes(r, rnd, 4))[0] for _ in range(count)]
            parts = [_enc_bytes(r, rnd, 1)[0] for _ in range(count)]
            return list(zip(names, parts, offs, sizes))
        nparts = r.u32()
        for _ in range(nparts):
            if v == 20:
                r.cstr(51)
            else:
                r.take(20)
        count = r.u32()
        if count > 100000:
            return None
        names = []
        for _ in range(count):
            if v == 20:
                n = r.i16() // 5
                names.append(_decrypt_text(r.take(n)).decode("latin-1"))
            else:
                raw = r.take(25)
                names.append((_decrypt_text(raw) if v >= 11 else raw.split(b"\0", 1)[0]).decode("latin-1"))
        offs = [r.u32() for _ in range(count)]
        sizes = [r.u32() for _ in range(count)]
        parts = [r.i8() for _ in range(count)]
        return list(zip(names, parts, offs, sizes))
    except (ValueError, struct.error, UnicodeDecodeError):
        return None


@dataclass
class GameHeader:
    data_version: int
    compiled_with: str     # editor version string, e.g. "3.6.1.30"
    title: str
    width: int
    height: int
    color_depth: int       # bits per pixel


def read_header(path: Path, info: Optional[LibInfo] = None) -> Optional[GameHeader]:
    """Title, resolution and colour depth from the game's main data file (game28.dta / ac2game.dta)."""
    info = info or lib_info(path)
    toc = read_toc(path, info)
    if not toc:
        return None
    entry = next((e for e in toc if e[0].lower() in MAIN_DATA and e[1] == 0), None)
    if entry is None:
        return None
    try:
        with open(path, "rb") as f:
            data = _read_at(f, info.offset + entry[2], min(entry[3], 8192))
    except OSError:
        return None
    r = _Reader(data)
    try:
        if r.take(len(GAME_SIG)) != GAME_SIG:
            return None
        ver = r.i32()
        compiled = ""
        if ver >= V230:
            n = r.i32()
            if not 0 <= n < 64:
                return None
            compiled = r.take(n).decode("latin-1").rstrip("\0")
        if ver < V250 or ver > V_CURRENT:
            return GameHeader(ver, compiled, "", 0, 0, 0)
        if ver >= V341:
            for _ in range(r.i32()):
                r.take(r.i32())
        base = r.i
        raw = data[base:base + 50].split(b"\0", 1)[0]
        try:
            title = raw.decode("utf-8").strip()        # AGS 3.6 games in Unicode mode
        except UnicodeDecodeError:
            title = raw.decode("cp1252", "replace").strip()
        r.i = base + 52 + 400 + 256 + 1024 + 16 + 4 + 12
        depth = r.i32()
        r.take(4 * 2 + 2 * 2 + 4 * 3)    # target_win, dialog_bullet, hotdot x2, uniqueid, numgui, numcursors
        rtype = r.i32()
        if rtype == 8 and ver >= V330:
            w, h = r.i32(), r.i32()
        else:
            w, h = RESOLUTIONS.get(rtype, (320, 200))
        return GameHeader(ver, compiled, title, w, h, depth * 8 if depth in (1, 2, 3, 4) else depth)
    except (ValueError, struct.error):
        return None


def version_text(h: GameHeader) -> str:
    """"AGS 3.6.1" from the editor version string."""
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", h.compiled_with or "")
    return "AGS " + ".".join(g for g in m.groups() if g) if m else "AGS"


def unsupported_reason(h: Optional[GameHeader]) -> Optional[str]:
    if h is None:
        return None
    if h.data_version > V_CURRENT:
        return (f"This game was made with {version_text(h)}, newer than the PSP's AGS player "
                f"({PLAYER_VERSION}). It can't run yet.")
    if h.data_version < V250:
        return f"This game was made with a very old AGS ({h.compiled_with or 'before 2.5'}), which the player can't run."
    return None


# ---------------------------------------------------------------------------------------------- finding the data
def _candidate(p: Path) -> bool:
    low = p.name.lower()
    if low in DATA_FILE_NAMES or p.suffix.lower() == ".ags":
        return True
    if p.suffix.lower() == ".exe" and low != "winsetup.exe":
        try:
            return p.stat().st_size >= MIN_EXE
        except OSError:
            return False
    return False


def find_data_files(root: Path) -> list[tuple[Path, LibInfo]]:
    """Every AGS base library under ``root``: standalone .ags first, shallow first."""
    out = []
    for p in walk_files(root, max_depth=6):
        if not _candidate(p):
            continue
        info = lib_info(p)
        if info is not None and info.is_base:
            out.append((p, info))
    out.sort(key=lambda c: (len(c[0].parts), c[0].suffix.lower() == ".exe", c[0].name.lower()))
    return out


def plugin_dlls(folder: Path) -> list[str]:
    """Plugin DLLs next to the game that the PSP player doesn't have ("agsfoo.dll")."""
    out = []
    try:
        for p in Path(folder).iterdir():
            if p.is_file() and p.suffix.lower() == ".dll" and p.stem.lower().startswith("ags") \
                    and p.stem.lower() not in KNOWN_PLUGINS:
                out.append(p.name)
    except OSError:
        pass
    return sorted(out, key=str.lower)


def _is_native_binary(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            magic = f.read(4)
    except OSError:
        return False
    return magic in (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xce\xfa\xed\xfe")


def _dropped(rel: Path, p: Path, web: bool) -> bool:
    parts = [x.lower() for x in rel.parts]
    if any(x in DROP_DIRS or x.endswith(".app") for x in parts[:-1]):
        return True
    name = parts[-1]
    ext = Path(name).suffix
    if name in DROP_NAMES or ext in DROP_EXTS or name.startswith("._"):
        return True
    if web and ext in WEB_EXTS:
        return True
    if re.fullmatch(r"agssave\.\d+|.*\.sav", name):
        return True
    return "." not in name and _is_native_binary(p)


def _title_of(path: Path, header: Optional[GameHeader], root: Path) -> tuple[str, bool]:
    if header is not None and header.title and header.title.lower() not in ("new game", "game"):
        return tidy_title(header.title, 50), False
    stem = path.stem
    if path.name.lower() in DATA_FILE_NAMES or stem.lower() in ("game", "data", "ac2game", "agsgame"):
        stem = root.name if root.name.lower() not in ("data", "resources", "x") else root.parent.name
    return humanise_name(stem), True


def _ags_name(title: str, src: Path) -> str:
    from ..names import safe_file_part
    stem = src.stem if src.suffix.lower() in (".exe", ".ags") else ""
    stem = re.sub(r"[^\w\-]+", "_", stem or title).strip("_") or "game"
    return safe_file_part(stem[:40]) + ".ags"


class AgsSystem(GameSystem):
    id = "ags"
    label = "AGS"
    long_label = "Adventure Game Studio"
    standalone_only = True
    manifest_kind = "ags"
    extensions = (".ags",)
    sfo_memsize = True     # needs the extra memory of a PSP-2000/3000/Street/Go
    prefers_store_cover = True
    controls_hint = ("Stick moves the cursor (d-pad for 1-pixel steps), Cross = left click, Circle = right click, "
                     "L / R jump to the previous / next clickable thing, Start = Esc, Select = Tab, Square = Space, "
                     "Triangle = Enter. Select + L changes the screen mode (Nearest, Sharp, Pixel-perfect; Smooth for high-resolution games; remembered per "
                     "game). Hold L + R + Start for a second, or HOME, to quit.")
    saves_hint = "Saves are in the saves folder of the game on the memory stick."
    settings_hint = ("Runs AGS 2.5 – 3.6 games. A psp.cfg file next to the game (same format as acsetup.cfg) "
                     "overrides the player's settings, e.g. [graphics] driver=Software.")

    # ---- detection ----------------------------------------------------------------------------
    def detect(self, root: Path) -> Optional[Detected]:
        found = find_data_files(root)
        if not found:
            return None
        path, info = found[0]
        header = read_header(path, info)
        why = unsupported_reason(header)
        if why:
            raise UnsupportedGameError(why, f"Adventure Game Studio ({version_text(header)})")
        title, guessed = _title_of(path, header, path.parent)
        det = Detected(self.id, path.parent, title, path.name, title_auto=guessed,
                       extra={"offset": info.offset, "end": info.end})
        others = {p.parent for p, _ in found[1:]} - {path.parent}
        if others:
            det.notes.append(f"The download held {plural(len(others), 'more AGS game folder')} (other builds or games); "
                             "only the first was taken.")
        return det

    def detect_names(self, names: Iterable[str]) -> bool:
        low = [n.lower().rsplit("/", 1)[-1] for n in names]
        return any(n.endswith((".ags", ".vox")) or n in ("acsetup.cfg", "winsetup.exe") + DATA_FILE_NAMES
                   for n in low)

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        f = Path(folder)
        if not (f / "EBOOT.PBP").is_file():
            return None
        try:
            cands = sorted((p for p in f.iterdir() if p.is_file() and _candidate(p)),
                           key=lambda p: (p.suffix.lower() == ".exe", p.name.lower()))
        except OSError:
            return None
        for p in cands:
            info = lib_info(p)
            if info is None or not info.is_base:
                continue
            header = read_header(p, info)
            title = _title_of(p, header, f)[0] if header is not None and header.title else ""
            sha = ""
            try:
                if info.offset == 0 and p.stat().st_size <= BIG_GAME:
                    sha = file_sha256(p)
            except OSError:
                pass
            return CardFolderInfo(self.id, title, p.name, sha, folder_game_size(f, self.is_user_file), True)
        return None

    # ---- import ---------------------------------------------------------------------------------
    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        root = det.root
        src = root / det.main_file
        info = lib_info(src)
        if info is None:
            raise UnsupportedGameError("The AGS game data couldn't be read.", "Adventure Game Studio")
        notes = list(det.notes)
        web = any((root / n).is_file() for n in ("ags.wasm", "ags.js"))
        keep = src.name.lower() in DATA_FILE_NAMES or (src.suffix.lower() == ".ags" and info.offset == 0)
        name = src.name if keep else _ags_name(det.title, src)
        rep(0.0, "Copying the game data…")
        with open(src, "rb") as fi, open(gdir / name, "wb") as fo:
            fi.seek(info.offset)
            left = info.end - info.offset
            total = max(left, 1)
            while left > 0:
                check(cancel)
                b = fi.read(min(left, 4 << 20))
                if not b:
                    break
                fo.write(b)
                left -= len(b)
                rep(0.8 * (1 - left / total), "Copying the game data…")
        if info.offset > 0:
            notes.append(f"The game data was taken out of {src.name}; the Windows program around it is left out.")
        dropped = 0
        for p in walk_files(root, max_depth=8, limit=100000):
            check(cancel)
            rel = p.relative_to(root)
            if p == src:
                continue
            if _dropped(rel, p, web):
                dropped += 1
                continue
            t = gdir / rel
            if t.exists():
                continue
            t.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, t)
        self._fix_config(gdir, name)
        rep(0.8, "Packing the sprites for the PSP…")
        packed = ags_repack.make_card_copy(gdir, name, lambda x: rep(0.8 + 0.18 * x, "Packing the sprites for the PSP…"),
                                           cancel)
        if packed:
            notes.append(f"Sprites packed for the PSP (16-bit, compressed): the memory stick copy of {name} is "
                         f"{human_size(packed['card_size'])} instead of {human_size(packed['source_size'])}; "
                         "the library keeps the original.")
        try:
            if ags_audio.make_card_copies(gdir, None, lambda x, m: rep(0.98 + 0.02 * x, m), cancel):
                notes.append("Sounds converted for the PSP (short ones as plain PCM, the rest as MP3 for the PSP's "
                             "audio chip); the library keeps the original.")
        except ags_audio.AudioError:
            pass                                    # no ffmpeg: the original audio goes to the card
        notes += ags_audio.midi_notes(gdir)
        missing = plugin_dlls(root)
        if missing:
            notes.append(f"The game comes with {'a plugin' if len(missing) == 1 else 'plugins'} the PSP player doesn't have: "
                         + ", ".join(missing) + f". It may stop with an error when it needs {'it' if len(missing) == 1 else 'them'}.")
        if dropped:
            notes.append(f"{plural(dropped, 'Windows / Linux program file')} (DLLs, setup, engine) {'was' if dropped == 1 else 'were'} left out.")
        rep(1.0, "Game ready.")
        return Prepared(det.title, name, notes, title_auto=det.title_auto)

    @staticmethod
    def _fix_config(gdir: Path, data_name: str) -> None:
        """acsetup.cfg may name the data file (``[misc] datafile=Game.exe``): point it at the copied .ags."""
        cfg = next((p for p in gdir.iterdir() if p.name.lower() == "acsetup.cfg"), None)
        if cfg is None:
            return
        try:
            text = cfg.read_text(encoding="latin-1")
        except OSError:
            return
        new = re.sub(r"(?im)^(\s*datafile\s*=\s*).*$", lambda m: m.group(1) + data_name, text)
        if new != text:
            cfg.write_text(new, encoding="latin-1", newline="")

    def _header(self, gdir: Path, rom: str) -> Optional[GameHeader]:
        p = Path(gdir) / rom if rom else None
        if p is None or not p.is_file():
            found = find_data_files(Path(gdir))
            p = found[0][0] if found else None
        return read_header(p) if p is not None else None

    def card_sources(self, gdir: Path) -> dict[str, tuple[Path, int, str]]:
        return {**ags_repack.card_files(Path(gdir)), **ags_audio.card_files(Path(gdir))}

    def prepare_card_copies(self, gdir: Path, progress=None, cancel=None) -> None:
        ags_repack.ensure_card_copies(Path(gdir), progress, cancel)
        ags_audio.make_card_copies(Path(gdir), None, progress, cancel)   # after the sprites: their size counts

    def card_copies_due(self, gdir: Path) -> Optional[str]:
        gdir = Path(gdir)
        bits = []
        if ags_repack.stale_card_copies(gdir):
            bits.append("pack its libraries for the PSP")
        if ags_audio.stale(gdir):
            bits.append("convert its sounds for the PSP")
        return " and ".join(bits) or None

    def card_copy_problem(self, gdir: Path) -> Optional[str]:
        """A library that needs a card copy but has none: never sent as the full original instead (IOAWN4T's
        845 MB file would not fit, or would fill the stick)."""
        gdir = Path(gdir)
        bad = dict(ags_repack.failed_card_copies(gdir))
        for rel in ags_repack.stale_card_copies(gdir):
            bad.setdefault(rel, "not packed yet")
        if not bad:
            return None
        parts = []
        for rel, why in sorted(bad.items()):
            try:
                size = human_size((gdir / rel).stat().st_size)
            except OSError:
                size = "?"
            parts.append(f"{rel} ({size}): {why}")
        return ("Its game file could not be packed for the PSP, and the full file is not copied instead: "
                + "; ".join(parts))

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        card_bytes = rep.total_bytes
        for rel, (_p, size, _sha) in self.card_sources(gdir).items():
            try:
                card_bytes += size - (Path(gdir) / rel).stat().st_size
            except OSError:
                pass
        h = self._header(gdir, rom)
        if h is not None and h.width and h.height:
            if h.width <= PSP_W and h.height <= PSP_H:
                rep.issues.append(Issue(Severity.INFO, "ags_resolution",
                                        f"{version_text(h)} game at {h.width}x{h.height}: shown scaled up to fill the "
                                        "PSP screen."))
            elif h.width * h.height <= 640 * 480:
                rep.issues.append(Issue(Severity.INFO, "ags_resolution",
                                        f"{version_text(h)} game at {h.width}x{h.height}: shown scaled down to the "
                                        "PSP's 480x272 screen, so small text is harder to read."))
            else:
                rep.issues.append(Issue(Severity.WARNING, "ags_resolution",
                                        f"High-resolution {version_text(h)} game ({h.width}x{h.height}): it is shrunk "
                                        "a lot to fit the 480x272 screen, may run slowly and may run out of memory."))
        if h is not None and h.color_depth >= 24:
            rep.issues.append(Issue(Severity.INFO, "ags_16bit",
                                    "32-bit colour game: the PSP player shows it in 16-bit colour (soft gradients "
                                    "and fades may look banded)."))
        if card_bytes >= HUGE_GAME:
            rep.issues.append(Issue(Severity.WARNING, "ags_size",
                                    f"Big game: {human_size(card_bytes)} on the memory stick. Check there is "
                                    "room, and expect longer loading."))
        elif card_bytes >= BIG_GAME:
            rep.issues.append(Issue(Severity.INFO, "ags_size",
                                    f"Takes {human_size(card_bytes)} on the memory stick."))
        return rep

    def pickable_images(self, gdir: Path) -> list[Path]:
        try:
            return [p for p in sorted(Path(gdir).iterdir()) if p.is_file()
                    and p.suffix.lower() in (".pcx", ".png", ".jpg", ".jpeg", ".bmp")]
        except OSError:
            return []

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        """``preload.pcx`` (the picture AGS shows while the game loads) is the closest thing to a title card."""
        imgs = self.pickable_images(gdir)
        for p in imgs:
            if p.name.lower() == "preload.pcx":
                return p
        return None

    def load_cover(self, path: Path):
        if Path(path).suffix.lower() == ".pcx":
            from PIL import Image
            with Image.open(path) as im:
                return im.convert("RGB")
        return super().load_cover(path)

    # ---- PSP side ----------------------------------------------------------------------------
    def engine_eboot(self) -> Path:
        return bundled_runtime("ags", "EBOOT.PBP")

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title, "rom": rom}

    def after_install(self, folder: Path) -> None:
        (Path(folder) / "saves").mkdir(exist_ok=True)

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        d = Path(folder) / "saves"
        if not d.is_dir():
            return []
        return [SaveFile("saves/" + p.relative_to(d).as_posix(), p) for p in sorted(d.rglob("*")) if p.is_file()]

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower()
        return (low.startswith("saves/") or low in ("psp.cfg", "debuglog", "agsdebug.log", "lastrun.log", "screen.cfg", "display.cfg",
                                                    "lastrun.1.log", "lastrun.log.new", "playersettings.dat")
                or low.startswith("agssave.")
                or low.endswith(".log"))


AGS = AgsSystem()
