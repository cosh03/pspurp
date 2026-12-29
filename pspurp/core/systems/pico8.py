"""PICO-8 cartridges (.p8 / .p8.png) through our FAKE-08 port.

Per-game folder: ``EBOOT.PBP`` (the player, branded) + the cart + ``pspurp-launch.txt`` (kind=pico8, rom=<cart>).
The player writes its save data (cartdata) to ``cdata/`` next to the EBOOT, its screen-size choice to
``settings.ini`` and a log to ``pico.log``; ``psp.ini`` (optional) holds ``audiorate=`` / ``maxskip=``.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Iterable, Optional

from PIL import Image

from ..report import CompatReport, Issue, Severity, plural
from . import webexport
from .base import (TOO_OLD, CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, file_sha256, folder_game_size,
                   humanise_name, read_launch_file, resolve_card_path, pspurp_player_dir, walk_files, write_launch_file)

LABEL_BOX = (16, 24, 144, 152)   # the 128x128 label inside a 160x205 .p8.png cart
CDATA_NOTE = "pspurp-cdata.txt"
# PSPURP layout: save files of this game in the shared players/pico8/cdata/
_CARTDATA_RE = re.compile(r"""\bcartdata\s*\(?\s*(?:"([^"\n]+)"|'([^'\n]+)'|\[\[([^\]\n]+)\]\])""")


def is_cart(name: str) -> bool:
    n = name.lower()
    return n.endswith(".p8") or n.endswith(".p8.png")


_SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "from", "in", "into", "nor", "of", "on", "or",
                "the", "to", "vs", "with"}
_ROMAN = re.compile(r"^(?:i{1,3}|iv|vi{0,3}|ix|x{1,3})$", re.I)
_WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)*")


def _smart_title(t: str) -> str:
    """Title case that leaves "it's" alone, keeps small words small inside the title and roman numerals upper."""
    words = list(_WORD.finditer(t))
    out, last = [], 0
    for k, m in enumerate(words):
        w = m.group(0).lower()
        if _ROMAN.match(w) and (k > 0 or len(words) == 1) and len(w) > 1:
            w = w.upper()
        elif 0 < k < len(words) - 1 and w in _SMALL_WORDS and not t[last:m.start()].rstrip().endswith((":", "-")):
            pass
        else:
            w = w[0].upper() + w[1:]
        out.append(t[last:m.start()] + w)
        last = m.end()
    out.append(t[last:])
    return "".join(out)


def pico8_title_case(t: str) -> str:
    """A readable title from the one in a cart. PICO-8 swaps the case of letters in its charset: what the editor
    shows as capitals is stored as lowercase, and shift-typed letters are stored as capitals. So "iNTO rUINS" in
    the file is "Into Ruins" on screen, and an all-lowercase "dank tomb" is all capitals there; both get a
    readable title case."""
    words = [w for w in re.findall(r"[A-Za-z]+", t) if len(w) > 1]
    inverted = sum(1 for w in words if w[0].islower() and w[1:].isupper())
    normal = sum(1 for w in words if w[0].isupper() and w[1:].islower())
    if (inverted and inverted > normal) or t == t.lower() or t == t.upper():
        t = _smart_title(t)
    return t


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
            return pico8_title_case(t[:60])
    return None


_INCLUDE_RE = re.compile(r"^[ \t]*#include[ \t]+(\S[^\r\n]*?)[ \t]*\r?$", re.M)
_TAB_SPLIT = re.compile(r"^-->8[^\n]*\n?", re.M)


def _lua_section(text: str) -> str:
    m = re.search(r"^__lua__\r?\n(.*?)(?=^__\w+__\r?$|\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


def resolve_includes(code: str, folder: Path, missing: Optional[list[str]] = None, _depth: int = 0) -> str:
    """The code with every ``#include name`` line replaced by that file, as PICO-8 does when it runs a .p8 text
    cart: the name is relative to the cart's folder; a .lua / text file comes whole, a ``.p8`` cart gives its
    ``__lua__`` section and ``x.p8:N`` only its code tab N. Names not found stay as they are and are added to
    ``missing``. (A .p8.png cart already holds its code with the includes put in by PICO-8.)"""
    if "#include" not in code:
        return code

    def one(m: re.Match) -> str:
        name = m.group(1).strip().strip("\"'")
        tab = None
        tm = re.match(r"^(.*\.p8):(\d+)$", name, re.I)
        if tm:
            name, tab = tm.group(1), int(tm.group(2))
        path = Path(folder) / name.replace("\\", "/")
        try:
            text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        except OSError:
            if missing is not None and name not in missing:
                missing.append(name)
            return m.group(0)
        if name.lower().endswith(".p8"):
            text = _lua_section(text)
            if tab is not None:
                tabs = _TAB_SPLIT.split(text)
                text = tabs[tab] if 0 <= tab < len(tabs) else ""
        if _depth < 8:
            text = resolve_includes(text, path.parent, missing, _depth + 1)
        return text.rstrip("\n")
    return _INCLUDE_RE.sub(one, code)


# what the PSP player takes for an include (fake08 cart.cpp _includeRegex), also inside a --[[ comment ]]
_PLAYER_NAME_RE = re.compile(r"[\\/A-Za-z0-9_\-.]+")
_LONG_COMMENT_RE = re.compile(r"--\[(=*)\[.*?\]\1\]", re.S)


def unresolved_includes(path: Path) -> list[str]:
    """Files a .p8 text cart ``#include``s that are not next to it (the player can't start such a cart). A line in a
    long comment that the player doesn't take for an include ("#include the files below") is only text."""
    missing: list[str] = []
    if path.name.lower().endswith(".p8"):
        try:
            code = _lua_section(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return missing
        resolve_includes(code, path.parent, missing)
        if missing and not any(_PLAYER_NAME_RE.fullmatch(n) for n in missing):
            missing = []
            resolve_includes(_LONG_COMMENT_RE.sub("", code), path.parent, missing)
    return missing


def inline_includes(src: Path, dest: Path) -> list[str]:
    """Copy the .p8 text cart ``src`` to ``dest`` with its ``#include`` files put into its code, so the cart works
    on its own (as an exported .p8.png does). Returns the included files that could not be found."""
    text = src.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^__lua__\r?\n(.*?)(?=^__\w+__\r?$|\Z)", text, re.M | re.S)
    missing: list[str] = []
    if m and "#include" in m.group(1):
        code = resolve_includes(m.group(1), src.parent, missing)
        if not code.endswith("\n"):
            code += "\n"
        text = text[:m.start(1)] + code + text[m.end(1):]
        dest.write_text(text, encoding="utf-8", newline="")
    elif src != dest:
        shutil.copyfile(src, dest)
    return missing


_LOAD_RE = re.compile(r"""\bload\s*\(?\s*(?:"([^"\n]+)"|'([^'\n]+)'|\[\[([^\]\n]+)\]\])""")
# "_0" is no part suffix: in a numbered series (poom_0, poom_1 …) the first cart is the one the game starts from
_PART_SUFFIX = re.compile(r"[_\- ](?:main|game|level\d*|lvl\d*|part\d*|cart\d*|data\d*|0*[1-9]\d*)$", re.I)


def cart_key(name: str) -> str:
    """How ``load()`` names a cart: no folder, no ``#``, no ``.p8`` / ``.p8.png`` / ``.png``, any case."""
    n = name.replace("\\", "/").rsplit("/", 1)[-1].lstrip("#").strip().lower()
    for ext in (".p8.png", ".png", ".p8"):
        if n.endswith(ext):
            return n[:-len(ext)]
    return n


def loaded_carts(code: Optional[str]) -> set[str]:
    """Carts a cart's code ``load()``s (as :func:`cart_key`)."""
    return {cart_key(next(g for g in m.groups() if g)) for m in _LOAD_RE.finditer(code or "")}


def pick_entry_cart(carts: list[tuple[str, Optional[str]]], included: Iterable[str] = ()) -> int:
    """Index of the cart a multi-cart game starts from, given (file name, code): the one no other cart loads,
    preferring a cart with code (data-only carts are read by ``reload()``), a cart that loads others, then a name
    without a ``_main`` / ``_level2`` / ``_3`` … part suffix, then .p8.png, then the shortest name. A cart another
    cart ``#include``s (``included``: file names) is a piece of code, never the start."""
    keys = [cart_key(n) for n, _ in carts]
    inc = {n.lower() for n in included}
    loads = [loaded_carts(c) - {k} for (_, c), k in zip(carts, keys)]
    loaded_by_others = set().union(*loads) if loads else set()
    loads_others = [bool(ls & set(keys)) for ls in loads]

    def score(i: int) -> tuple:
        n = carts[i][0]
        code = carts[i][1]
        return (n.lower() in inc, code is not None and not code.strip(), keys[i] in loaded_by_others,
                not loads_others[i], bool(_PART_SUFFIX.search(keys[i])), not n.lower().endswith(".png"), len(keys[i]),
                n.lower())
    return min(range(len(carts)), key=score)


def cart_code(path: Path) -> Optional[str]:
    """The Lua code of a cart: the ``__lua__`` section of a .p8, or decoded from a .p8.png (see :mod:`p8png`)."""
    try:
        if path.name.lower().endswith(".p8"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if not text.lower().startswith("pico-8 cartridge"):
                return None
            return resolve_includes(_lua_section(text), path.parent)
        if path.name.lower().endswith(".p8.png"):
            from .p8png import code_from_png
            return code_from_png(path)
    except (OSError, ValueError):
        return None
    return None


def cartdata_keys(folder: Path) -> list[str]:
    """``cartdata("key")`` ids the game's carts use. FAKE-08 keeps each one as ``cdata/<key>.p8d.txt``."""
    keys: list[str] = []
    try:
        with os.scandir(folder) as it:
            entries = sorted((e for e in it if is_cart(e.name) and e.is_file()), key=lambda e: e.name)
        sig = tuple((e.name, e.stat().st_size, e.stat().st_mtime_ns) for e in entries)
    except OSError:
        return keys
    ck = (str(folder), sig)   # a cart is decoded again only when it changed (decoding a .p8.png is slow)
    if ck in _CARTDATA_CACHE:
        return list(_CARTDATA_CACHE[ck])
    carts = [Path(folder) / e.name for e in entries]
    for p in carts:
        for m in _CARTDATA_RE.finditer(cart_code(p) or ""):
            k = next(g for g in m.groups() if g).strip()
            if k and k not in keys:
                keys.append(k)
    _CARTDATA_CACHE[ck] = list(keys)
    return keys


_CARTDATA_CACHE: dict[tuple, list[str]] = {}


def cart_title(path: Path) -> tuple[str, bool]:
    """(title, guessed): the cart's own ``-- title`` line when it has one, else a cleaned-up file name."""
    code = cart_code(path)
    if code:
        t = _title_from_code(code)
        if t:
            return t, False
    stem = path.name[:-len(".p8.png")] if path.name.lower().endswith(".p8.png") else path.stem
    return humanise_name(stem), True


def is_native_export(names: Iterable[str]) -> bool:
    """A zip listing of a PICO-8 desktop export: a ``data.pod`` (next to the .exe / binary / inside a .app)."""
    return any(n.replace("\\", "/").rsplit("/", 1)[-1].lower() == "data.pod" for n in names)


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
    settings_hint = ("Optional psp.ini next to the game on the memory stick: audiorate=22050 or 11025 fixes the "
                     "sound quality (without it: the original 22050, and 11025 while a game is too slow), "
                     "maxskip=3 (frames that may be skipped to keep full speed).")

    def detect(self, root: Path) -> Optional[Detected]:
        files = walk_files(root)
        carts = [p for p in files if is_cart(p.name)]
        if not carts:
            return self._detect_web(root) or self._detect_pod(root, files)
        carts.sort(key=lambda p: (0 if p.name.lower().endswith(".png") else 1, len(p.parts), p.name.lower()))
        # load() finds other carts in the folder of the running one: every cart beside the first one found is kept
        folder = carts[0].parent
        group = [p for p in carts if p.parent == folder]
        codes = [cart_code(p) for p in group]
        included = set()
        for p in group:
            if p.name.lower().endswith(".p8"):
                try:
                    raw = _lua_section(p.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                included |= {re.sub(r":\d+$", "", m.group(1).strip().strip("\"'")).replace("\\", "/").rsplit("/", 1)[-1]
                             for m in _INCLUDE_RE.finditer(raw)}
        pick = group[pick_entry_cart([(p.name, c) for p, c in zip(group, codes)], included)]
        title, guessed = cart_title(pick)
        det = Detected(self.id, pick.parent, title, pick.name, title_auto=guessed,
                       extra={"carts": [p.name for p in group]})
        if len(group) > 1:
            det.notes.append(f"The game has {len(group)} carts; it starts from “{pick.name}” and loads the others "
                             "itself, so all of them were kept.")
        others = len(carts) - len(group)
        if others:
            det.notes.append(f"The download held {plural(others, 'more cart')} in other folders; add one on its own if you want "
                             "it as a separate game.")
        return det

    def _rom_game(self, root: Path, carts: list[tuple[str, bytes]], main_file: str, form: str,
                  note: str) -> Detected:
        """A game whose carts are 32 KB ROMs (web export, desktop export): rebuilt as .p8.png carts on import."""
        from .p8png import code_from_rom
        codes = [code_from_rom(rom) for _, rom in carts]
        if form == "web":
            entry = 0               # the export's first cart is the one PICO-8 started from
        else:
            entry = pick_entry_cart([(webexport.png_cart_name(n), c) for (n, _), c in zip(carts, codes)])
        carts = [carts[entry]] + carts[:entry] + carts[entry + 1:]
        code = codes[entry]
        title = _title_from_code(code) if code else None
        stem = webexport.png_cart_name(carts[0][0])[:-len(".p8.png")]
        det = Detected(self.id, root, title or humanise_name(stem), main_file, title_auto=not title,
                       extra={"form": form, "carts": carts})
        det.notes.append(note + (f" It comes with {plural(len(carts) - 1, 'more cart')} it loads itself; all were kept."
                                 if len(carts) > 1 else ""))
        return det

    def _detect_web(self, root: Path) -> Optional[Detected]:
        """A PICO-8 web export (page + .js with the carts as byte lists): the carts are rebuilt as .p8.png."""
        found = webexport.find_pico8_export(root)
        if found is None:
            return None
        js, carts = found
        return self._rom_game(js.parent, carts, js.name, "web",
                              webexport.WEB_NOTE + ": the cart was taken out of its PICO-8 web export.")

    def _detect_pod(self, root: Path, files: list[Path]) -> Optional[Detected]:
        """A PICO-8 desktop export (Windows .exe / Mac .app / Linux / Raspberry Pi + ``data.pod``): its carts are
        stored whole inside data.pod and are taken out (the PC program itself is left behind)."""
        from .p8png import POD_NAME, carts_from_pod_file
        for pod in (p for p in files if p.name.lower() == POD_NAME):
            carts = carts_from_pod_file(pod)
            if carts:
                return self._rom_game(pod.parent, carts, pod.name, "pod",
                                      "This was the PICO-8 PC version of the game; its cart was taken out of it.")
        return None

    def detect_names(self, names: Iterable[str]) -> bool:
        # a web export (page + script) can't be told from other browser games by its names alone: the pre-download
        # check lets such html zips through (itch.precheck_upload) and the import decides
        return any(is_cart(n.rsplit("/", 1)[-1]) for n in names) or is_native_export(names)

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
        if det.extra.get("form") in ("web", "pod"):
            rep(0.2, "Rebuilding the carts…")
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
        rep(0.2, "Copying the carts…")
        main = safe_file_part(Path(det.main_file).name)
        notes = list(det.notes)
        missing: list[str] = []
        inlined = False
        # all carts of the game side by side (load("x") looks for x.p8 / x.p8.png in the running cart's folder);
        # a .p8 text cart's #include files are put into its code, so every cart works on its own
        for n in dict.fromkeys([det.main_file] + list(det.extra.get("carts") or [])):
            src = det.root / n
            if not src.is_file():
                continue
            dest = gdir / safe_file_part(src.name)
            if src.name.lower().endswith(".p8"):
                miss = inline_includes(src, dest)
                missing += [f for f in miss if f not in missing]
                inlined = inlined or dest.read_bytes() != src.read_bytes()
            else:
                shutil.copyfile(src, dest)
        if inlined:
            notes.append("The carts' #include files were put into the carts.")
        if missing:
            notes.append(f"Missing included {'file' if len(missing) == 1 else 'files'}: " + ", ".join(missing) + ". The download doesn't have them, "
                         "so the game can't start; try another download of it.")
        write_launch_file(gdir, self.id, main)
        rep(1.0, "Cart ready.")
        return Prepared(det.title, main, notes, title_auto=det.title_auto)

    def build_state(self, gdir: Path, rec=None) -> str:
        # PSPURP before 2026-12-03 copied .p8 carts without their #include files (the player stops at "can't find
        # included file"); today's import puts them into the carts. Missing includes the current import already
        # reported (pico8_missing_include) aren't fixed by a rebuild.
        if rec is not None and any(i.get("code") == "pico8_missing_include"
                                   for i in (getattr(rec, "report", None) or {}).get("issues", [])):
            return ""
        try:
            for p in Path(gdir).iterdir():
                if p.is_file() and p.name.lower().endswith(".p8") and b"#include" in p.read_bytes() \
                        and unresolved_includes(p):
                    return TOO_OLD
        except OSError:
            pass
        return ""

    def rebuild_reason(self, state: str) -> str:
        return ("an older PSPURP copied this game's carts without the files they #include, so it won't start "
                "on the PSP.")

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        missing: dict[str, list[str]] = {}
        try:
            carts = sorted(p for p in Path(gdir).iterdir() if p.is_file() and p.name.lower().endswith(".p8"))
        except OSError:
            carts = []
        for p in carts:
            for f in unresolved_includes(p):
                missing.setdefault(f, []).append(p.name)
        if missing:
            names = ", ".join(f"“{f}”" for f in missing)
            many = len(missing) > 1
            rep.issues.append(Issue(Severity.WARNING, "pico8_missing_include",
                                    f"Missing included file{'s' if many else ''} {names}: the game can't start without "
                                    f"{'them' if many else 'it'}. Download the game again (another download of it may "
                                    "have them) or add the file to the game's folder.", sorted({c for cs in missing.values() for c in cs})))
        rep.issues.append(Issue(Severity.INFO, "pico8_speed",
                                "Simple carts run at full speed. Heavy 60 fps carts (lots of lighting or particles) "
                                "may draw fewer frames on the PSP; the game itself keeps its pace."))
        return rep

    def pickable_images(self, gdir: Path) -> list[Path]:
        return [p for p in sorted(Path(gdir).iterdir()) if p.is_file() and p.name.lower().endswith(".p8.png")]

    # Icon and background: the itch.io cover when the game came from itch (itch.download_and_import), else the
    # cart's own label when it has a real one, else a generated title card. Never the sprite sheet: carts rebuilt
    # from a web or PC export (32 KB ROMs, no label) used to get theirs drawn as the label.
    prefers_store_cover = True

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        imgs = [p for p in self.pickable_images(gdir) if self.real_label(p) is not None]
        rom = read_launch_file(Path(gdir)).get("rom", "").lower()
        imgs.sort(key=lambda p: p.name.lower() != rom)      # the cart the game starts from: its label is the cover
        return imgs[0] if imgs else None

    def placeholder_image(self, gdir: Path, source: str) -> bool:
        """True when ``source`` (a record's icon/background source) is a cart of this game without a real label:
        an empty label, or the sprite sheet the old web/PC export rebuild drew there."""
        if not source or not source.lower().endswith(".p8.png"):
            return False
        p = Path(source)
        if not p.is_absolute():
            p = Path(gdir) / p
        return p.is_file() and self.real_label(p) is None

    def load_cover(self, path: Path):
        if Path(path).name.lower().endswith(".p8.png"):
            img = self.label_image(Path(path))
            if img is not None:
                return img
        return super().load_cover(path)

    @staticmethod
    def real_label(cart_png: Path) -> Optional[Image.Image]:
        """The cart's 128x128 label when it is a real picture of the game: not empty (one colour) and not the
        cart's own sprite sheet. None for anything else (also for a file that is no 160x205 cart)."""
        try:
            with Image.open(cart_png) as im:
                if im.size != (160, 205):
                    return None
                lab = im.convert("RGB").crop(LABEL_BOX)
        except (OSError, ValueError):
            return None
        # the low two bits of every channel carry the ROM: compare the upper six only
        hi = lab.point(lambda v: v & 0xFC)
        if all(lo == hi_ for lo, hi_ in hi.getextrema()):
            return None
        try:
            from .p8png import rom_from_png
            sheet = webexport.sprite_sheet_image(rom_from_png(Path(cart_png))).point(lambda v: v & 0xFC)
        except Exception:  # noqa: BLE001 - an unreadable ROM: judge by the picture alone
            sheet = None
        if sheet is not None:
            from PIL import ImageChops
            if ImageChops.difference(hi, sheet).getbbox() is None:
                return None
        return lab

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
        player = pspurp_player_dir(folder, "pico8")
        if player is not None:
            return self._shared_saves(Path(folder), player / "cdata")
        d = Path(folder) / "cdata"
        if not d.is_dir():
            return []
        return [SaveFile(f"cdata/{p.name}", p) for p in sorted(d.iterdir()) if p.is_file()]

    def _shared_saves(self, folder: Path, cdata: Path) -> list[SaveFile]:
        """PSPURP layout: one cdata/ for every cart (next to the shared player). A game's files there are the ones its
        carts name with cartdata(), plus the ones that moved in with it from its own folder (listed in CDATA_NOTE)."""
        if not cdata.is_dir():
            return []
        want = {f"{k}.p8d.txt".lower() for k in cartdata_keys(folder)}
        for note in (CDATA_NOTE,):
            try:
                want |= {ln.strip().lower() for ln in (folder / note).read_text(encoding="utf-8").splitlines() if ln.strip()}
            except OSError:
                pass
        return [SaveFile(f"cdata/{p.name}", p) for p in sorted(cdata.iterdir()) if p.is_file() and p.name.lower() in want]

    def save_target(self, folder: Path, card_root: Optional[Path], rom: str, label: str) -> Path:
        player = pspurp_player_dir(folder, "pico8")
        if player is not None and label.lower().startswith("cdata/"):
            return player / label
        return Path(folder) / label

    def saves_moved(self, folder: Path, labels: list[str]) -> None:
        if pspurp_player_dir(folder, "pico8") is None:
            return
        names = [lb.split("/", 1)[1] for lb in labels if lb.lower().startswith("cdata/")]
        if not names:
            return
        note = Path(folder) / CDATA_NOTE
        try:
            have = [ln.strip() for ln in note.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError:
            have = []
        note.write_text("\n".join(dict.fromkeys(have + names)) + "\n", encoding="utf-8", newline="\n")

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower()
        return low.startswith("cdata/") or low in ("psp.ini", "settings.ini", "pico.log", CDATA_NOTE)
