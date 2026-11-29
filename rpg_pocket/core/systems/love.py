"""LÖVE (love2d) games through our LOVE-WrapLua native PSP engine. EXPERIMENTAL.

Per-game folder on the card (what ``lovepsp.lua package`` makes, built here in Python)::

    PSP/GAME/<Folder>/EBOOT.PBP                 the engine, branded (no MEMSIZE: the PSP-1000 has no extra memory)
    PSP/GAME/<Folder>/boot.lua, love_psp.lua, psp_ffi.lua, shared.lua, extras.lua, LOVE-WrapLua/   the wrapper
    PSP/GAME/<Folder>/psp_config.lua            identity (save name), title, default font
    PSP/GAME/<Folder>/manifest.lua              directory listing of game/ (the PSP's 8.3 listing loses the names)
    PSP/GAME/<Folder>/utf8.lua                  stand-in for LÖVE's utf8 module
    PSP/GAME/<Folder>/game/…                    the game, with the fixes applied
    PSP/GAME/<Folder>/save/                     the game's save folder (love.filesystem)

Automatic fixes for every game (``apply_general_fixes``): sounds to MP3 (the engine decodes MP3 only, on the
Media Engine), ``utf8.lua``, a default font, and the general shim ``psp_shims_rpgp.lua`` (window/mouse stubs,
refresh rate, garbage collector kept running, oversized canvases drawn straight to the screen with 1.5x fill or
1x pixel-perfect, Select toggles). Per-game fixes come from :data:`FIXES`, keyed by the SHA-256 of the original
``main.lua`` (or an itch.io slug). The compatibility check (``compat_issues``) names what the PSP can't do.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Optional

from .. import audio
from ..errors import RPGPocketError
from ..jobs import check
from . import webexport
from .base import file_sha256
from ..report import CompatReport, Issue, Severity
from .base import (CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, folder_game_size,
                   humanise_name, walk_files)

WRAPPER_FILES = ("boot.lua", "love_psp.lua", "psp_ffi.lua", "shared.lua", "extras.lua")
AUDIO_CONVERT = (".wav", ".ogg", ".oga", ".flac")
GENERAL_SHIM = "psp_shims_rpgp.lua"
EXPERIMENTAL_NOTE = ("LÖVE support is experimental: the PSP engine covers 2D drawing, sound and input, but not "
                     "shaders or pixel-by-pixel picture edits. The game may need fixes to play well.")

# ---- compatibility check ------------------------------------------------------------------------------
# (code, regex over the game's Lua, severity, plain message)
COMPAT_RULES = (
    ("shader", re.compile(r"love\.graphics\.(newShader|setShader)\s*\("), Severity.WARNING,
     "The game uses shaders (special screen effects). The PSP has none, so those effects are skipped or look flat."),
    ("imagedata", re.compile(r"(love\.image\.newImageData\s*\(|:mapPixel\s*\(|:getPixel\s*\(|:setPixel\s*\()"),
     Severity.WARNING,
     "The game edits pictures pixel by pixel (ImageData). The PSP engine can't do that; such pictures may stay blank."),
    ("physics", re.compile(r"love\.physics\."), Severity.WARNING,
     "The game uses love.physics (Box2D), which the PSP engine doesn't have. It may not start."),
    ("thread", re.compile(r"love\.thread\.(newThread|getChannel)\s*\("), Severity.WARNING,
     "The game uses threads. On the PSP they run one after the other; a thread that loops forever hangs the game."),
    ("canvas", re.compile(r"love\.graphics\.newCanvas\s*\("), Severity.INFO,
     "The game draws through an off-screen canvas. Small canvases work; a canvas too big for the PSP's video memory "
     "is drawn straight to the screen, fitted (Select switches 1.5x fill / pixel-perfect)."),
    ("video", re.compile(r"love\.graphics\.newVideo\s*\("), Severity.WARNING,
     "The game plays video files, which the PSP engine can't."),
    ("mesh", re.compile(r"love\.graphics\.newMesh\s*\("), Severity.INFO,
     "The game draws meshes; simple textured meshes work on the PSP."),
    ("mouse", re.compile(r"love\.mouse(pressed|released|moved)\s*=|function\s+love\.mouse(pressed|released|moved)"),
     Severity.INFO, "The game reads the mouse. The PSP has none; make sure it can be played with buttons alone."),
)


def lua_files(game_dir: Path, limit: int = 2000) -> list[Path]:
    return [p for p in walk_files(game_dir, max_depth=8, limit=limit) if p.suffix.lower() == ".lua"]


def compat_issues(game_dir: Path) -> list[Issue]:
    """Scan the game's Lua for things the PSP engine can't do."""
    hits: dict[str, list[str]] = {}
    for p in lua_files(game_dir):
        if p.name in (GENERAL_SHIM, "psp_shims.lua", "utf8.lua"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = p.relative_to(game_dir).as_posix()
        for code, rx, _sev, _msg in COMPAT_RULES:
            if rx.search(text):
                hits.setdefault(code, []).append(rel)
    out = [Issue(Severity.WARNING, "love_experimental", EXPERIMENTAL_NOTE)]
    for code, _rx, sev, msg in COMPAT_RULES:
        if code in hits:
            out.append(Issue(sev, f"love_{code}", msg, hits[code][:40]))
    return out


def unconverted_audio(game_dir: Path) -> list[str]:
    return [p.relative_to(game_dir).as_posix() for p in walk_files(game_dir, max_depth=8)
            if p.suffix.lower() in AUDIO_CONVERT]


# ---- per-game fix registry ------------------------------------------------------------------------------
# key: "sha256:<sha of the original main.lua>" or "itch:<author>/<slug>"; a fix may be reached by several keys.
# Operations run in this order: whiten (pictures where every non-dark pixel becomes white, replacing an
# ImageData:mapPixel the engine can't do), replace (regex → text in a file, must match once), shim (the per-game
# psp_shims.lua instead of the general one), note (shown in the game's details).
FIXES: dict[str, dict] = {
    "spectral-slash": {
        "title": "Spectral Slash",
        "keys": ["sha256:7d057898bffd2a4d05b9ce118e093e0fe9078a44f8abb82526b3362d7a2c181e", "itch:spectral-slash"],
        "whiten": ["Textures/tileset.png"],
        "replace": [["main.lua",
                     r'local tilesetImageData = love\.image\.newImageData\("Textures/tileset\.png"\);.*?'
                     r'Texture\.textures\[1\]\.image = love\.graphics\.newImage\(tilesetImageData\)',
                     'Texture.textures[1].image = love.graphics.newImage("Textures/tileset.png") -- PSP: pre-whitened file']],
        "shim": "spectral-slash/psp_shims.lua",
        "note": ("Fixes for Spectral Slash are built in: the tileset is pre-whitened (the game did that pixel by pixel), "
                 "the game draws straight to the screen, and particles and parallax stars are off by default (they halve "
                 "the frame rate; the Options menu can switch them on)."),
    },
}


def _fix_keys(game_dir: Path, itch_slug: str = "") -> list[str]:
    keys = []
    main = game_dir / "main.lua"
    if main.is_file():
        keys.append("sha256:" + file_sha256(main))
    if itch_slug:
        keys.append("itch:" + itch_slug.strip("/").split("/")[-1].lower())
    return keys


def find_fix(game_dir: Path, itch_slug: str = "") -> Optional[dict]:
    wanted = set(_fix_keys(game_dir, itch_slug))
    for name, fix in FIXES.items():
        if wanted & set(fix.get("keys", [])):
            return {"name": name, **fix}
    return None


def _whiten(path: Path, threshold: float = 0.1) -> None:
    from PIL import Image
    im = Image.open(path).convert("RGBA")
    px = im.load()
    for y in range(im.height):
        for x in range(im.width):
            r, g, b, a = px[x, y]
            if r > threshold * 255:
                px[x, y] = (255, 255, 255, 255)
    im.save(path)


def apply_fix(fix: dict, game_dir: Path) -> list[str]:
    """Run a registry entry on the game folder. Returns plain notes."""
    notes = []
    for rel in fix.get("whiten", []):
        p = game_dir / rel
        if p.is_file():
            _whiten(p)
    for rel, pattern, repl in fix.get("replace", []):
        p = game_dir / rel
        if not p.is_file():
            continue
        s = p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        s2, n = re.subn(pattern, repl, s, flags=re.S)
        if n:
            p.write_text(s2, encoding="utf-8", newline="\n")
    shim = fix.get("shim")
    if shim:
        shutil.copyfile(bundled_runtime("love", "fixes", *shim.split("/")), game_dir / "psp_shims.lua")
        _append_require(game_dir / "main.lua", "psp_shims")
    if fix.get("note"):
        notes.append(fix["note"])
    return notes


def _append_require(main: Path, module: str) -> None:
    if not main.is_file():
        return
    s = main.read_text(encoding="utf-8", errors="replace")
    line = f'require("{module}")'
    if line not in s:
        s = s.rstrip("\n") + "\n\n" + line + "\n"
        main.write_text(s, encoding="utf-8", newline="\n")


# ---- automatic general fixes ---------------------------------------------------------------------------
def convert_audio(game_dir: Path, rep, cancel) -> dict[str, str]:
    """Every .wav/.ogg/.flac → .mp3 (44.1 kHz stereo) next to it, originals removed. Returns failures."""
    jobs = [p for p in walk_files(game_dir, max_depth=8) if p.suffix.lower() in AUDIO_CONVERT]
    failed: dict[str, str] = {}
    if not jobs:
        return failed
    ff = audio.find_ffmpeg()
    if not ff:
        for p in jobs:
            failed[p.relative_to(game_dir).as_posix()] = "ffmpeg is missing, so this sound couldn't be converted to MP3"
        return failed
    done = [0]

    def conv(p: Path) -> None:
        if cancel is not None and cancel.cancelled:
            return
        mp3 = p.with_suffix(".mp3")
        try:
            subprocess.run([ff, "-v", "error", "-y", "-i", str(p), "-vn", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                            str(mp3)], check=True, capture_output=True, timeout=600)
            p.unlink()
        except (OSError, subprocess.SubprocessError) as e:
            failed[p.relative_to(game_dir).as_posix()] = "the sound couldn't be converted to MP3"
            mp3.unlink(missing_ok=True)
        done[0] += 1
        rep(done[0] / len(jobs), f"Converting sounds… {done[0]} of {len(jobs)}")

    with ThreadPoolExecutor(2) as ex:
        list(ex.map(conv, jobs))
    check(cancel)
    return failed


def conf_values(game_dir: Path) -> dict[str, str]:
    """``t.window.title`` / ``t.identity`` / ``t.window.width`` … from conf.lua (simple assignments only)."""
    out: dict[str, str] = {}
    conf = game_dir / "conf.lua"
    if not conf.is_file():
        return out
    try:
        text = conf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for m in re.finditer(r"t\.(window\.)?(title|identity|width|height)\s*=\s*(\"([^\"]*)\"|'([^']*)'|(\d+))", text):
        key = m.group(2)
        val = m.group(4) if m.group(4) is not None else (m.group(5) if m.group(5) is not None else m.group(6))
        out.setdefault(key, val)
    return out


def lua_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


def write_manifest_lua(game_dir: Path, out: Path) -> None:
    """``return { [""] = {names}, ["Engine"] = {...} }``: the real file names of game/ (8.3 names on the PSP)."""
    listing: dict[str, list[str]] = {"": []}
    for p in sorted(game_dir.rglob("*")):
        rel = p.relative_to(game_dir)
        parent = rel.parent.as_posix()
        parent = "" if parent == "." else parent
        listing.setdefault(parent, []).append(rel.name)
        if p.is_dir():
            listing.setdefault(rel.as_posix(), [])
    lines = ["return {"]
    for k in sorted(listing):
        names = ",".join(lua_quote(n) for n in sorted(listing[k]))
        lines.append(f"  [{lua_quote(k)}] = {{{names}}},")
    lines.append("}")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def identity_for(title: str, conf: dict) -> str:
    ident = conf.get("identity") or re.sub(r"[^a-z0-9]+", "", title.lower())
    return ident[:24] or "lovegame"


def apply_general_fixes(gdir: Path, game_dir: Path, title: str, rep, cancel, itch_slug: str = "") -> Prepared:
    """Wrapper + fixes around an already copied game/ folder inside the library game dir."""
    notes: list[str] = []
    fix = find_fix(game_dir, itch_slug)
    rep(0.05, "Checking the game…")
    # sounds → MP3 (the engine decodes MP3 only); a name ending in .ogg/.wav plays its .mp3 sibling
    failed = convert_audio(game_dir, lambda f, m: rep(0.05 + 0.6 * f, m), cancel)
    check(cancel)
    rep(0.7, "Adding the PSP wrapper…")
    wrapper = bundled_runtime("love", "wrapper")
    for name in WRAPPER_FILES:
        shutil.copyfile(wrapper / name, gdir / name)
    shutil.copytree(wrapper / "LOVE-WrapLua", gdir / "LOVE-WrapLua", dirs_exist_ok=True)
    shutil.copyfile(bundled_runtime("love", "fixes", "utf8.lua"), gdir / "utf8.lua")
    if not (game_dir / "default.ttf").is_file():
        shutil.copyfile(bundled_runtime("love", "default.ttf"), game_dir / "default.ttf")
    conf = conf_values(game_dir)
    if (game_dir / "psp_shims.lua").is_file() or (game_dir / GENERAL_SHIM).is_file():
        pass   # already prepared once (e.g. added back from a memory stick): keep its fixes
    elif fix is not None:
        notes += apply_fix(fix, game_dir)
    else:
        shutil.copyfile(bundled_runtime("love", "fixes", GENERAL_SHIM), game_dir / GENERAL_SHIM)
        _append_require(game_dir / "main.lua", GENERAL_SHIM[:-4])
    (gdir / "psp_config.lua").write_text(
        f"return {{ identity = {lua_quote(identity_for(title, conf))}, title = {lua_quote(title)}, "
        f"font = \"default.ttf\" }}\n", encoding="utf-8", newline="\n")
    write_manifest_lua(game_dir, gdir / "manifest.lua")
    (gdir / "save").mkdir(exist_ok=True)
    rep(1.0, "LÖVE game ready.")
    return Prepared(title, "game/main.lua", notes, failed)


def extract_zip(zip_path: Path, dest: Path, cancel) -> None:
    """Unpack a .love (or the zip fused to a LÖVE .exe) into dest; zipfile handles the prepended .exe bytes."""
    from ..archives import _extract_zip  # same safe extraction as other imports
    from ..jobs import Reporter
    _extract_zip(zip_path, dest, Reporter(None), cancel)


def is_fused_exe(path: Path) -> bool:
    """A Windows .exe with a LÖVE game zip appended (how LÖVE 11 games are distributed)."""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                return False
        if not zipfile.is_zipfile(path):
            return False
        with zipfile.ZipFile(path) as z:
            names = {n.lower().rsplit("/", 1)[-1] for n in z.namelist() if not n.endswith("/")}
        return "main.lua" in names or "conf.lua" in names
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False


def _love_zip_has_main(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            return any(n.lower() in ("main.lua", "conf.lua") or n.lower().endswith("/main.lua") for n in z.namelist())
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False


class LoveSystem(GameSystem):
    id = "love"
    label = "LÖVE (experimental)"
    long_label = "LÖVE"
    experimental = True
    standalone_only = True
    manifest_kind = "love"
    extensions = (".love",)
    sfo_memsize = False
    controls_hint = ("Buttons arrive as a gamepad: Cross = A, Circle = B, Square = X, Triangle = Y, d-pad or stick to "
                     "move, Start = start, Select = back (also switches 1.5x fill / pixel-perfect). HOME quits.")
    saves_hint = "The game's saves are in the save folder of the game on the memory stick."
    settings_hint = "psp.ini next to the game on the memory stick: pixel_perfect=1 shows the game 1:1 instead of filling the screen."

    # ---- detection ----------------------------------------------------------------------------
    def detect(self, root: Path) -> Optional[Detected]:
        files = walk_files(root)
        mains = sorted((p for p in files if p.name.lower() == "main.lua"), key=lambda p: len(p.parts))
        if mains:
            gdir = mains[0].parent
            conf = conf_values(gdir)
            return Detected(self.id, gdir, conf.get("title") or humanise_name(gdir.name if gdir != root else root.name),
                            "main.lua", extra={"form": "folder"}, title_auto=not conf.get("title"))
        loves = [p for p in files if p.suffix.lower() == ".love" and _love_zip_has_main(p)]
        if loves:
            p = loves[0]
            return Detected(self.id, p.parent, humanise_name(p.stem), p.name, extra={"form": "zip"}, title_auto=True)
        exes = [p for p in files if p.suffix.lower() == ".exe" and p.stat().st_size > 64 * 1024 and is_fused_exe(p)]
        if exes:
            p = exes[0]
            return Detected(self.id, p.parent, humanise_name(p.stem), p.name, extra={"form": "zip"}, title_auto=True)
        web = webexport.find_love_export(root)
        if web is not None:
            folder = web.data.parent if web.data.parent != root else root
            return Detected(self.id, web.data.parent, humanise_name(folder.name), web.data.name,
                            notes=[webexport.WEB_NOTE + ": the LÖVE game was taken out of its love.js web export."],
                            extra={"form": "web", "web": web}, title_auto=True)
        return None

    def detect_names(self, names: Iterable[str]) -> bool:
        low = [n.lower() for n in names]
        if any(n.endswith(".love") for n in low) or webexport.love_names(low):
            return True
        has_main = any(n.rsplit("/", 1)[-1] == "main.lua" for n in low)
        has_love_dll = any(n.rsplit("/", 1)[-1] in ("love.dll", "lua51.dll") for n in low)
        return has_main or has_love_dll   # a fused .exe ships with love.dll next to it

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        f = Path(folder)
        if not ((f / "boot.lua").is_file() and (f / "love_psp.lua").is_file() and (f / "game").is_dir()
                and (f / "EBOOT.PBP").is_file()):
            return None
        title = ""
        try:
            m = re.search(r'title\s*=\s*"([^"]*)"', (f / "psp_config.lua").read_text(encoding="utf-8", errors="replace"))
            title = m.group(1) if m else ""
        except OSError:
            pass
        main = f / "game" / "main.lua"
        sha = file_sha256(main) if main.is_file() else ""
        return CardFolderInfo(self.id, title, "game/main.lua", sha, folder_game_size(f, self.is_user_file), True)

    # ---- import ---------------------------------------------------------------------------------
    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        game_dir = gdir / "game"
        game_dir.mkdir()
        rep(0.0, "Unpacking the game…")
        if det.extra.get("form") in ("zip", "web"):
            if det.extra.get("form") == "web":
                webexport.extract_love_export(det.extra["web"], game_dir, cancel)
            else:
                extract_zip(det.root / det.main_file, game_dir, cancel)
            # a .love may wrap everything in one top folder
            entries = [p for p in game_dir.iterdir() if p.name.lower() != "__macosx"]
            if len(entries) == 1 and entries[0].is_dir() and (entries[0] / "main.lua").is_file():
                inner = entries[0]
                for p in list(inner.iterdir()):
                    shutil.move(str(p), str(game_dir / p.name))
                inner.rmdir()
            title = conf_values(game_dir).get("title") or det.title
            det.title_auto = det.title_auto and not conf_values(game_dir).get("title")
        else:
            for p in walk_files(det.root, max_depth=10, limit=100000):
                check(cancel)
                rel = p.relative_to(det.root)
                t = game_dir / rel
                t.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, t)
            title = det.title
        if not (game_dir / "main.lua").is_file():
            raise RPGPocketError("This LÖVE game has no main.lua, so it can't be started.")
        prep = apply_general_fixes(gdir, game_dir, title, rep, cancel, det.extra.get("itch_slug", ""))
        prep.notes = list(det.notes) + prep.notes
        prep.title_auto = det.title_auto
        return prep

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        game_dir = Path(gdir) / "game"
        if game_dir.is_dir():
            rep.issues += compat_issues(game_dir)
            left = unconverted_audio(game_dir)
            if left:
                rep.issues.append(Issue(Severity.WARNING, "love_audio",
                                        f"{len(left)} sound file(s) couldn't be converted to MP3; they'll be silent.", left))
        return rep

    def pickable_images(self, gdir: Path) -> list[Path]:
        game_dir = Path(gdir) / "game"
        if not game_dir.is_dir():
            return []
        imgs = [p for p in walk_files(game_dir, max_depth=8) if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp")]

        def rank(p: Path) -> tuple:
            n = p.name.lower()
            first = 0 if any(k in n for k in ("title", "logo", "cover", "splash", "icon", "menu")) else 1
            try:
                size = -p.stat().st_size
            except OSError:
                size = 0
            return (first, size)
        return sorted(imgs, key=rank)[:60]

    def title_screen(self, gdir: Path, title_name: str = "") -> Optional[Path]:
        imgs = self.pickable_images(gdir)
        for p in imgs:
            if any(k in p.name.lower() for k in ("title", "logo", "cover", "splash")):
                return p
        return None

    # ---- PSP side ----------------------------------------------------------------------------
    def engine_eboot(self) -> Path:
        return bundled_runtime("love", "EBOOT.PBP")

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title}

    def after_install(self, folder: Path) -> None:
        (Path(folder) / "save").mkdir(exist_ok=True)

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        d = Path(folder) / "save"
        if not d.is_dir():
            return []
        return [SaveFile("save/" + p.relative_to(d).as_posix(), p) for p in sorted(d.rglob("*")) if p.is_file()]

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower()
        return low.startswith("save/") or low in ("psp.ini", "native_log.txt", "psp_log.txt") or low.endswith(".log")


LOVE = LoveSystem()
