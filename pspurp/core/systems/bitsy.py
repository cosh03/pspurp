"""Bitsy games (exported HTML pages) through our native Bitsy player.

Per-game folder: ``EBOOT.PBP`` + ``game.bitsy`` (the game data from the page's ``exportedGameData`` script) +
``font.txt`` (the font the game names, taken from the page; Bitsy's built-in ``ascii_small`` when none) +
``music.mp3`` when the page autoplays a background track. Bitsy games have no save files; ``psp.ini`` (optional)
holds ``hold_delay_ms`` / ``music_volume`` / ``sound_volume``; ``bitsy.log`` is the player's log.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import unquote

from .. import audio
from ..report import CompatReport, Issue, Severity
from .base import (CardFolderInfo, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, file_sha256, folder_game_size,
                   walk_files)

MAX_HTML = 40 * 1024 * 1024
_GAME_SCRIPT = re.compile(r'<script[^>]*id="exportedGameData"[^>]*>(.*?)</script>', re.S)
_FONT_SCRIPT = re.compile(r'<script[^>]*id="(?P<name>[A-Za-z0-9_\-]+)"[^>]*type="(?:text/)?bitsyFontData"[^>]*>(?P<body>.*?)</script>', re.S)
_FONT_SCRIPT2 = re.compile(r'<script[^>]*type="(?:text/)?bitsyFontData"[^>]*id="(?P<name>[A-Za-z0-9_\-]+)"[^>]*>(?P<body>.*?)</script>', re.S)
_AUDIO_TAG = re.compile(r"<audio\b([^>]*)>", re.I)


def is_bitsy_html(text: str) -> bool:
    return 'id="exportedGameData"' in text and ("bitsyGameData" in text or "# BITSY VERSION" in text)


def read_html(path: Path) -> Optional[str]:
    try:
        if path.stat().st_size > MAX_HTML:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def game_data_from_html(page: str) -> Optional[str]:
    m = _GAME_SCRIPT.search(page)
    if not m:
        return None
    data = m.group(1)
    return data[1:] if data.startswith("\n") else data   # the exported player does .text.slice(1)


def font_from_html(page: str, game: str) -> tuple[str, Optional[str]]:
    """(font name, font data) — embedded custom font in the game data, else the page's font script."""
    m = re.search(r"^DEFAULT_FONT (\S+)", game, re.M)
    name = m.group(1) if m else "ascii_small"
    m = re.search(r"^FONT " + re.escape(name) + r"\n.*?^END_FONT", game, re.M | re.S)
    if m:
        return name, m.group(0)
    for rx in (_FONT_SCRIPT, _FONT_SCRIPT2):
        for fm in rx.finditer(page):
            if fm.group("name") == name:
                return name, fm.group("body").lstrip("\n")
    m = re.search(r'<script[^>]*id="' + re.escape(name) + r'"[^>]*>(.*?)</script>', page, re.S)
    if m:
        return name, m.group(1).lstrip("\n")
    return name, None


def music_from_html(page: str) -> Optional[str]:
    """Relative file of an ``<audio … autoplay>`` element (or ``new Audio("…")``), if any."""
    for m in _AUDIO_TAG.finditer(page):
        attrs = m.group(1)
        src = re.search(r'src\s*=\s*["\']([^"\']+)["\']', attrs)
        if src and re.search(r"\bautoplay\b", attrs, re.I):
            return unquote(src.group(1))
    m = re.search(r'new\s+Audio\(\s*["\']([^"\']+)["\']', page)
    return unquote(m.group(1)) if m else None


def game_title(game: str, page: str = "") -> str:
    return title_info(game, page)[0]


def title_info(game: str, page: str = "") -> tuple[str, bool]:
    """(title, guessed). The page's <title> when the export has one, else the data's first line (Bitsy authors
    often put a whole sentence there: it is cut to its first clause). ``guessed`` is True when the title had to
    be shortened or made up, so a better one (the itch page, a hand copy's EBOOT) may replace it."""
    from .base import tidy_title
    raw = ""
    if page:
        m = re.search(r"<title>\s*(.*?)\s*</title>", page, re.S | re.I)
        if m:
            t = re.sub(r"\s+", " ", m.group(1)).strip()
            if t and t.lower() not in ("bitsy", "bitsy game", "untitled"):
                raw = t
    if not raw:
        raw = game.lstrip("\n").split("\n", 1)[0].strip()
    if not raw:
        return "Bitsy game", True
    # Bitsy pages rarely carry a proper name (the title line is often a sentence), so any title from the data or the
    # page is a guess: the itch.io page or a hand-installed copy's EBOOT names the game better
    return tidy_title(raw), True


class BitsySystem(GameSystem):
    id = "bitsy"
    label = "Bitsy"
    long_label = "Bitsy"
    standalone_only = True
    manifest_kind = "bitsy"
    extensions = (".html", ".htm", ".bitsy")
    controls_hint = ("D-pad or stick walks (hold to keep walking), Cross or Circle advances dialogue, Start restarts "
                     "from the title, HOME quits.")
    saves_hint = "Bitsy games have no save files."
    settings_hint = ("Optional psp.ini next to the game on the memory stick: hold_delay_ms=500 restores Bitsy's pause "
                     "before a held direction repeats, music_volume=70 and sound_volume=100 set the volumes.")

    def _find(self, root: Path) -> Optional[tuple[Path, str, Optional[str]]]:
        """(file, game data, page or None) for the first Bitsy page or raw .bitsy data under root."""
        files = walk_files(root)
        for p in files:
            if p.suffix.lower() in (".html", ".htm"):
                page = read_html(p)
                if page and is_bitsy_html(page):
                    data = game_data_from_html(page)
                    if data:
                        return p, data, page
        for p in files:
            if p.suffix.lower() == ".bitsy":
                text = read_html(p)
                if text and "# BITSY VERSION" in text[:4000]:
                    return p, text, None
        return None

    def detect(self, root: Path) -> Optional[Detected]:
        found = self._find(root)
        if found is None:
            return None
        p, data, page = found
        title, guessed = title_info(data, page or "")
        det = Detected(self.id, p.parent, title, p.name, title_auto=guessed)
        if page is not None:
            det.extra["music"] = music_from_html(page)
        return det

    def detect_names(self, names: Iterable[str]) -> bool:
        return any(n.lower().endswith(".bitsy") for n in names)   # an .html alone could be any web game

    def detect_card_folder(self, folder: Path, card_root: Optional[Path] = None) -> Optional[CardFolderInfo]:
        g = Path(folder) / "game.bitsy"
        if not (g.is_file() and (Path(folder) / "EBOOT.PBP").is_file()):
            return None
        try:
            sha = file_sha256(g)
            title = game_title(g.read_text(encoding="utf-8", errors="replace")[:4000])
        except OSError:
            sha, title = "", ""
        return CardFolderInfo(self.id, title, "game.bitsy", sha, folder_game_size(folder, self.is_user_file), True)

    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        rep(0.1, "Reading the Bitsy page…")
        src = det.root / det.main_file
        text = read_html(src) or ""
        if src.suffix.lower() == ".bitsy":
            page, game = "", text
        else:
            page, game = text, game_data_from_html(text) or ""
        (gdir / "game.bitsy").write_text(game, encoding="utf-8", newline="\n")
        notes: list[str] = []
        name, font = font_from_html(page, game)
        if font is None and (src.parent / "font.txt").is_file():      # a game folder made by PSPURP
            font = (src.parent / "font.txt").read_text(encoding="utf-8", errors="replace")
        if font is None:
            if name == "ascii_small" or src.suffix.lower() == ".bitsy":
                font = bundled_runtime("bitsy", "fonts", "ascii_small.txt").read_text(encoding="utf-8")
                if name != "ascii_small":
                    notes.append(f"The game asks for the “{name}” font, which isn't in the file; Bitsy's standard font is used.")
            else:
                raise RuntimeError(f"font {name} not found")
        (gdir / "font.txt").write_text(font, encoding="utf-8", newline="\n")
        audio_failed: dict = {}
        music = det.extra.get("music")
        if not music and src.suffix.lower() == ".bitsy" and (src.parent / "music.mp3").is_file():
            music = "music.mp3"
        if music:
            mpath = src.parent / music
            if mpath.is_file():
                rep(0.4, "Preparing the music…")
                if mpath.suffix.lower() == ".mp3":
                    shutil.copyfile(mpath, gdir / "music.mp3")
                else:
                    ff = audio.find_ffmpeg()
                    try:
                        if not ff:
                            raise RuntimeError("ffmpeg missing")
                        subprocess.run([ff, "-v", "error", "-y", "-i", str(mpath), "-ar", "44100", "-ac", "2",
                                        "-b:a", "128k", str(gdir / "music.mp3")], check=True, capture_output=True,
                                       timeout=600, creationflags=audio.NO_WINDOW)
                    except (OSError, subprocess.SubprocessError, RuntimeError):
                        audio_failed[music] = "the background music couldn't be converted to MP3"
            else:
                notes.append(f"The page plays background music from “{music}”, which wasn't in the download; the game is silent.")
        rep(1.0, "Bitsy game ready.")
        return Prepared(det.title, "game.bitsy", notes, audio_failed, title_auto=det.title_auto)

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        try:
            head = (Path(gdir) / "game.bitsy").read_text(encoding="utf-8", errors="replace")[:4000]
            m = re.search(r"^# BITSY VERSION (\d+)", head, re.M)
            ver = int(m.group(1)) if m else 0
        except OSError:
            ver = 0
        if ver and ver < 5:
            rep.issues.append(Issue(Severity.WARNING, "bitsy_old",
                                    f"This game was made with an old Bitsy ({ver}.x). It should play, but a few details "
                                    "may differ."))
        rep.issues.append(Issue(Severity.INFO, "bitsy_features",
                                "Exit transitions, sound and Bitsy 7/8 dialogue features are supported; drawings inside "
                                "text and right-to-left text are not yet."))
        return rep

    def engine_eboot(self) -> Path:
        return bundled_runtime("bitsy", "EBOOT.PBP")

    def launcher_entry(self, title: str, rom: str) -> dict:
        return {"kind": self.id, "title": title}

    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        return []

    def is_user_file(self, rel: str) -> bool:
        return rel.lower() in ("psp.ini", "bitsy.log")
