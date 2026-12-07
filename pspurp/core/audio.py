"""Audio conversion for the PSP engine (port of tools/to22k.sh).

The engine plays WAV (PCM / IMA ADPCM) and MIDI only. Music/ becomes IMA ADPCM WAV 22050 Hz,
Sound/ becomes PCM 16-bit WAV 22050 Hz. Base names are kept (the engine looks files up without extension).
"""
from __future__ import annotations

import os
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import paths
from .errors import ToolMissingError
from .jobs import CancelToken, ProgressFn, Reporter, check

WAVE_PCM = 0x0001
WAVE_IMA_ADPCM = 0x0011
TARGET_RATE = 22050
MUSIC_ADPCM_MIN_SIZE = 1 << 20  # small PCM music files stay PCM (same rule as to22k.sh)

PLAYABLE_EXTS = {".wav", ".mid", ".midi"}
CONVERTIBLE_EXTS = {".mp3", ".ogg", ".oga", ".opus", ".flac", ".wma", ".m4a", ".aac",
                    ".xm", ".mod", ".it", ".s3m", ".aif", ".aiff"}


@dataclass
class WavInfo:
    format_tag: int
    channels: int
    rate: int
    bits: int


def wav_info(path: Path) -> Optional[WavInfo]:
    """Read the fmt chunk of a RIFF WAVE file. None if not a readable WAV."""
    try:
        with open(path, "rb") as f:
            hdr = f.read(12)
            if len(hdr) < 12 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WAVE":
                return None
            while True:
                ch = f.read(8)
                if len(ch) < 8:
                    return None
                cid, size = ch[:4], struct.unpack("<I", ch[4:])[0]
                if cid == b"fmt ":
                    body = f.read(size)
                    if len(body) < 16:
                        return None
                    tag, chans, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
                    if tag == 0xFFFE and len(body) >= 26:  # WAVE_FORMAT_EXTENSIBLE
                        tag = struct.unpack("<H", body[24:26])[0]
                    return WavInfo(tag, chans, rate, bits)
                f.seek(size + (size & 1), 1)
    except OSError:
        return None


def is_music_path(rel: Path) -> bool:
    return rel.parts[0].lower() == "music" if rel.parts else False


def needs_conversion(path: Path, music: bool) -> bool:
    """True when the engine can't play the file well as is (to22k.sh rules)."""
    ext = path.suffix.lower()
    if ext in (".mid", ".midi"):
        return False
    if ext != ".wav":
        return ext in CONVERTIBLE_EXTS
    info = wav_info(path)
    if info is None:
        return True  # broken header or a renamed mp3: let ffmpeg sort it out
    if info.format_tag not in (WAVE_PCM, WAVE_IMA_ADPCM):
        return True
    if info.rate != TARGET_RATE:
        return True
    if info.format_tag == WAVE_PCM and info.bits != 16:
        return True  # 8/24/32-bit PCM: the engine gets 16-bit only (OFF's 8-bit system sounds squeaked on a PSP Go)
    if music and info.format_tag != WAVE_IMA_ADPCM and path.stat().st_size > MUSIC_ADPCM_MIN_SIZE:
        return True
    return False


# Windows: run console tools (ffmpeg) without flashing a console window over the windowed app.
NO_WINDOW = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW


def find_ffmpeg() -> Optional[str]:
    return paths.find_tool("ffmpeg")


def convert_file(src: Path, dst: Path, music: bool, ffmpeg: Optional[str] = None) -> None:
    """Convert one file to a PSP-safe WAV. Raises OSError/RuntimeError on failure."""
    ffmpeg = ffmpeg or find_ffmpeg()
    if not ffmpeg:
        raise ToolMissingError("The audio converter (ffmpeg) is missing. Please reinstall PSPURP.")
    codec = "adpcm_ima_wav" if music else "pcm_s16le"
    tmp = dst.with_name(dst.name + ".pspurp-tmp.wav")
    cmd = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-map_metadata", "-1",
           "-ar", str(TARGET_RATE), "-c:a", codec, "-f", "wav", str(tmp)]
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **kw)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size <= 44:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip() or "ffmpeg failed")
    os.replace(tmp, dst)


@dataclass
class ConvertResult:
    converted: list[str] = field(default_factory=list)
    skipped: int = 0
    failed: dict[str, str] = field(default_factory=dict)  # rel path -> reason


def audio_files(game_dir: Path) -> list[Path]:
    out = []
    for sub in Path(game_dir).iterdir():
        if sub.is_dir() and sub.name.lower() in ("music", "sound"):
            out += [p for p in sub.rglob("*") if p.is_file()]
    return sorted(out)


def convert_path_in_place(path: Path, game_dir: Path, ffmpeg: Optional[str] = None) -> Path:
    """Convert ``path`` (inside game_dir) to <base>.wav, removing the original. Returns the new path."""
    rel = path.relative_to(game_dir)
    music = is_music_path(rel)
    # an upper-case ".WAV" is converted in place: a second "x.wav" would collide on the FAT memory stick
    dst = path if path.suffix.lower() == ".wav" else path.with_suffix(".wav")
    convert_file(path, dst, music, ffmpeg)
    if path.suffix.lower() != ".wav" and path != dst:
        path.unlink(missing_ok=True)
    return dst


def convert_game_audio(game_dir: Path, progress: Optional[ProgressFn] = None,
                       cancel: Optional[CancelToken] = None) -> ConvertResult:
    """Convert every Music/ and Sound/ file that the engine can't play to a PSP-safe WAV."""
    game_dir = Path(game_dir)
    rep = Reporter(progress)
    res = ConvertResult()
    todo = []
    for p in audio_files(game_dir):
        rel = p.relative_to(game_dir)
        if needs_conversion(p, is_music_path(rel)):
            todo.append(p)
        else:
            res.skipped += 1
    if not todo:
        return res
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ToolMissingError("The audio converter (ffmpeg) is missing. Please reinstall PSPURP.")
    for i, p in enumerate(todo):
        check(cancel)
        rel = p.relative_to(game_dir)
        rep(i / len(todo), f"Converting music and sounds ({i + 1} of {len(todo)})…")
        try:
            convert_path_in_place(p, game_dir, ffmpeg)
            res.converted.append(rel.as_posix())
        except (RuntimeError, OSError) as e:
            res.failed[rel.as_posix()] = str(e)
    rep(1.0, "Audio ready.")
    return res
