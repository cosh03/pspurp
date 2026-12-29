"""Compatibility report: what the PSP build would struggle with (port of tools/survey.sh)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path

from . import audio, images, me_music

MAX_TEXTURE = 2048
PSP_FREE_RAM_HINT = 24 * 1024 * 1024
STANDARD_ENTRIES = {
    "backdrop", "battle", "battle2", "battlecharset", "battleweapon", "charset", "chipset", "faceset", "frame",
    "gameover", "monster", "movie", "music", "panorama", "picture", "sound", "system", "system2", "title",
    "rpg_rt.ldb", "rpg_rt.lmt", "rpg_rt.ini", "rpg_rt.exe", "ultimate_rt_eb.dll", "font", "text",
    "pspurp.json", "eboot.pbp", "easyrpg.ini",
}


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"


@dataclass
class Issue:
    severity: Severity
    code: str            # stable id: big_image, unsupported_image, unsupported_audio, movie, maniacs, ...
    message: str         # plain language
    files: list[str] = field(default_factory=list)


@dataclass
class CompatReport:
    total_bytes: int = 0
    file_count: int = 0
    issues: list[Issue] = field(default_factory=list)

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.WARNING]

    def to_dict(self) -> dict:
        d = asdict(self)
        for i in d["issues"]:
            i["severity"] = i["severity"].value if hasattr(i["severity"], "value") else i["severity"]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "CompatReport":
        return cls(d.get("total_bytes", 0), d.get("file_count", 0),
                   [Issue(Severity(i["severity"]), i["code"], i["message"], i.get("files", []))
                    for i in d.get("issues", [])])


def plural(n: int, one: str, many: str = "") -> str:
    """``plural(1, "file")`` → "1 file", ``plural(3, "file")`` → "3 files" (``many`` for irregular words)."""
    return f"{n} {one if n == 1 else (many or one + 's')}"


def human_size(n: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def build_report(game_dir: Path) -> CompatReport:
    game_dir = Path(game_dir)
    rep = CompatReport()
    big, bad_img, bad_audio, movies = [], [], [], []
    mp3 = me_music.used_by(game_dir)
    for p in sorted(game_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(game_dir)
        rep.total_bytes += p.stat().st_size
        rep.file_count += 1
        top = rel.parts[0].lower() if len(rel.parts) > 1 else ""
        ext = p.suffix.lower()
        if top in ("music", "sound"):
            if ext == ".mp3" and top == "music" and mp3:
                if audio.needs_conversion(p, True, True):
                    bad_audio.append(rel.as_posix())
            elif ext not in audio.PLAYABLE_EXTS:
                bad_audio.append(rel.as_posix())
            elif ext == ".wav" and audio.needs_conversion(p, top == "music"):
                bad_audio.append(rel.as_posix())
        elif top == "movie":
            movies.append(rel.as_posix())
        elif top in {f.lower() for f in images.IMAGE_FOLDERS}:
            if ext not in images.IMAGE_EXTS:
                if ext not in (".txt", ".db", ".ini"):
                    bad_img.append(rel.as_posix())
                continue
            sz = images.image_size(p)
            if sz and (sz[0] > MAX_TEXTURE or sz[1] > MAX_TEXTURE):
                big.append(f"{rel.as_posix()} ({sz[0]}x{sz[1]})")
    if big:
        rep.issues.append(Issue(Severity.WARNING, "big_image",
                                f"{plural(len(big), 'picture')} {'is' if len(big) == 1 else 'are'} larger than {MAX_TEXTURE} pixels. "
                                "The PSP shows pictures that big as a checkerboard pattern.", big))
    if bad_img:
        rep.issues.append(Issue(Severity.WARNING, "unsupported_image",
                                f"{plural(len(bad_img), 'picture')} {'uses' if len(bad_img) == 1 else 'use'} a format the PSP player can't show "
                                "(only PNG, BMP and XYZ work).", bad_img))
    if bad_audio:
        rep.issues.append(Issue(Severity.WARNING, "unsupported_audio",
                                f"{plural(len(bad_audio), 'music or sound file')} can't be played on the PSP.", bad_audio))
    if movies:
        rep.issues.append(Issue(Severity.WARNING, "movie",
                                "This game has movie files. Movies don't play on the PSP; the game skips them.",
                                movies))
    exe = next((c for c in game_dir.iterdir() if c.name.lower() == "rpg_rt.exe"), None)
    if exe is not None:
        try:
            if b"maniac" in exe.read_bytes().lower():
                rep.issues.append(Issue(Severity.WARNING, "maniacs",
                                        "This game uses the Maniacs Patch. Some of its features may not work."))
        except OSError:
            pass
    extras = sorted(c.name for c in game_dir.iterdir()
                    if c.name.lower() not in STANDARD_ENTRIES
                    and not (c.name.lower().startswith("map") and c.name.lower().endswith(".lmu"))
                    and not (c.name.lower().startswith("save") and c.name.lower().endswith(".lsd")))
    if extras:
        rep.issues.append(Issue(Severity.INFO, "extras", "Extra files that the PSP doesn't need.", extras))
    if rep.total_bytes > 200 * 1024 * 1024:
        rep.issues.append(Issue(Severity.INFO, "large_game",
                                f"This game is big ({human_size(rep.total_bytes)}). Make sure your memory stick has room."))
    return rep
