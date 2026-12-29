"""Audio conversion for the PSP engine (port of tools/to22k.sh).

The engine plays WAV (PCM / IMA ADPCM) and MIDI only. Music/ becomes IMA ADPCM WAV 22050 Hz,
Sound/ becomes PCM 16-bit WAV 22050 Hz. Base names are kept (the engine looks files up without extension).
Loop tags of Ogg/Opus music go into the WAV's ``smpl`` chunk (write_loop; read by the player's decoder_drwav.cpp).
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import me_music, paths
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


def needs_conversion(path: Path, music: bool, mp3: bool = False) -> bool:
    """True when the engine can't play the file well as is (to22k.sh rules). ``mp3``: the game's music is MP3 for the
    PSP's Media Engine (me_music.py)."""
    ext = path.suffix.lower()
    if mp3 and music and ext == ".mp3":
        return not me_music.fits(path) or _other_format(path)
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


def _ogg_head(path: Path, limit: int = 16 << 20) -> tuple[Optional[int], bytes]:
    """(sample rate, comment packet) of the first Vorbis/Opus stream of an Ogg file, else (None, b"")."""
    packet, serial, rate, count = b"", None, None, 0
    with open(path, "rb") as f:
        while f.tell() < limit:
            h = f.read(27)
            if len(h) < 27 or h[:4] != b"OggS":
                break
            sizes = f.read(h[26])
            data = f.read(sum(sizes))
            if serial is None:
                if data[:7] == b"\x01vorbis" and len(data) >= 16:
                    rate = struct.unpack("<I", data[12:16])[0]
                elif data[:8] == b"OpusHead":
                    rate = 48000  # positions count at 48 kHz whatever the source was
                else:
                    continue
                serial = h[14:18]
            elif h[14:18] != serial:
                continue
            at = 0
            for n in sizes:
                packet += data[at:at + n]
                at += n
                if n < 255:
                    count += 1
                    if count == 2:
                        return rate, packet
                    packet = b""
    return None, b""


def _leading_int(s: str) -> Optional[int]:
    m = re.match(r"\s*([+-]?[0-9]+)", s)
    return int(m.group(1)) if m else None


def ogg_loop(path: Path) -> Optional[tuple[int, int, Optional[int]]]:
    """(rate, start, end) of the loop in an Ogg file's tags, end None = end of the file. None without a loop.

    The rules of EasyRPG's own Ogg/Opus decoder: LOOPSTART with LOOPLENGTH, else with LOOPEND. Unlike there, tags
    that are no numbers or that give an empty loop at the very start count as no loop: they would silence the song."""
    try:
        rate, packet = _ogg_head(path)
        if not rate:
            return None
        if packet[:7] == b"\x03vorbis":
            packet = packet[7:]
        elif packet[:8] == b"OpusTags":
            packet = packet[8:]
        else:
            return None
        at = 4 + struct.unpack_from("<I", packet, 0)[0]
        count = struct.unpack_from("<I", packet, at)[0]
        at += 4
        tags: dict[str, str] = {}
        for _ in range(count):
            n = struct.unpack_from("<I", packet, at)[0]
            name, sep, value = packet[at + 4:at + 4 + min(n, 256)].decode("utf-8", "replace").partition("=")
            if sep:
                tags.setdefault(name.upper(), value)
            at += 4 + n
    except (OSError, struct.error):
        return None
    if "LOOPSTART" not in tags:
        return None
    start = _leading_int(tags["LOOPSTART"])
    if start is None or start < 0:
        return None
    end = None
    if "LOOPLENGTH" in tags:
        length = _leading_int(tags["LOOPLENGTH"])
        if length is None:
            return None
        end = start + length if length >= 0 else None
    elif "LOOPEND" in tags:
        stop = _leading_int(tags["LOOPEND"])
        if stop is None:
            return None
        end = max(start, stop) if stop >= 0 else None
    if end == 0:
        return None
    return rate, start, end


def write_loop(wav: Path, loop: tuple[int, int, Optional[int]]) -> None:
    """Store ``loop`` (see ogg_loop) as a ``smpl`` chunk in front of the samples of the converted ``wav``.

    The manufacturer field says PSPU: the player follows only these loops, because RPG Maker itself ignores
    the loops a game's own WAV files may carry."""
    src_rate, start, end = loop
    tmp = wav.with_name(wav.name + ".loop")
    try:
        with open(wav, "rb") as f:
            head = f.read(12)
            rate, align, frames = 0, 0, 0
            while True:
                ch = f.read(8)
                if len(ch) < 8:
                    raise RuntimeError("no samples in the converted file")
                size = struct.unpack("<I", ch[4:])[0]
                if ch[:4] == b"data":
                    break
                body = f.read(size + (size & 1))
                if ch[:4] == b"fmt ":
                    rate, align = struct.unpack("<I", body[4:8])[0], struct.unpack("<H", body[12:14])[0]
                elif ch[:4] == b"fact":
                    frames = struct.unpack("<I", body[:4])[0]
                head += ch + body
            frames = frames or size // align

            def scale(pos: Optional[int]) -> int:
                return frames if pos is None else min(frames, (pos * rate + src_rate // 2) // src_rate)

            first, last = scale(start), scale(end)
            smpl = b"PSPU" + struct.pack("<8I", 0, 10**9 // rate, 60, 0, 0, 0, 1, 0)
            if not last:
                return  # rounded to an empty loop at the start: the song plays as an untagged one
            smpl += struct.pack("<6I", 0, 0, first, last - 1, 0, 0)  # the last sample is played
            head += b"smpl" + struct.pack("<I", len(smpl)) + smpl
            total = os.fstat(f.fileno()).st_size + 8 + len(smpl) - 8
            with open(tmp, "wb") as out:
                out.write(head[:4] + struct.pack("<I", total) + head[8:] + ch)
                shutil.copyfileobj(f, out, 1 << 20)
        os.replace(tmp, wav)
    finally:
        tmp.unlink(missing_ok=True)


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
    loop = ogg_loop(src) if music else None  # WAV has no such tags: ffmpeg would drop them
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
    if loop:
        try:
            write_loop(tmp, loop)
        except (OSError, RuntimeError):
            tmp.unlink(missing_ok=True)
            raise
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


def _other_format(path: Path) -> bool:
    """The same song lies next to ``path`` in another format."""
    return any(p != path and p.stem.lower() == path.stem.lower()
               and p.suffix.lower() in PLAYABLE_EXTS | CONVERTIBLE_EXTS for p in path.parent.iterdir())


def convert_path_in_place(path: Path, game_dir: Path, ffmpeg: Optional[str] = None,
                          mp3: Optional[bool] = None) -> Path:
    """Convert ``path`` (inside game_dir) to <base>.wav, removing the original. Returns the new path.

    ``mp3``: music becomes <base>.mp3 instead (default: as the rest of the game, me_music.used_by)."""
    rel = path.relative_to(game_dir)
    music = is_music_path(rel)
    if mp3 is None:
        mp3 = me_music.used_by(game_dir)
    # The engine looks for .wav and .mid before .mp3: with one of them next to it the MP3 would never play, so the
    # song becomes the WAV it always was
    if mp3 and music and not _other_format(path):
        ffmpeg = ffmpeg or find_ffmpeg()
        if not ffmpeg:
            raise ToolMissingError("The audio converter (ffmpeg) is missing. Please reinstall PSPURP.")
        dst = path if path.suffix.lower() == ".mp3" else path.with_suffix(".mp3")
        me_music.convert(path, dst, ogg_loop(path), ffmpeg)
        if path != dst:
            path.unlink(missing_ok=True)
        return dst
    # an upper-case ".WAV" is converted in place: a second "x.wav" would collide on the FAT memory stick
    dst = path if path.suffix.lower() == ".wav" else path.with_suffix(".wav")
    convert_file(path, dst, music, ffmpeg)
    if path.suffix.lower() != ".wav" and path != dst:
        path.unlink(missing_ok=True)
    return dst


def convert_game_audio(game_dir: Path, progress: Optional[ProgressFn] = None,
                       cancel: Optional[CancelToken] = None) -> ConvertResult:
    """Convert every Music/ and Sound/ file that the engine can't play to a PSP-safe WAV (music to MP3 when the
    Media Engine plays it: me_music.py)."""
    game_dir = Path(game_dir)
    mp3 = me_music.used_by(game_dir) or me_music.wanted()
    rep = Reporter(progress)
    res = ConvertResult()
    todo = []
    for p in audio_files(game_dir):
        rel = p.relative_to(game_dir)
        if needs_conversion(p, is_music_path(rel), mp3):
            todo.append(p)
        else:
            res.skipped += 1
    if not todo:
        _mark_mp3(game_dir, mp3)
        return res
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ToolMissingError("The audio converter (ffmpeg) is missing. Please reinstall PSPURP.")
    for i, p in enumerate(todo):
        check(cancel)
        rel = p.relative_to(game_dir)
        rep(i / len(todo), f"Converting music and sounds ({i + 1} of {len(todo)})…")
        try:
            convert_path_in_place(p, game_dir, ffmpeg, mp3)
            res.converted.append(rel.as_posix())
        except (RuntimeError, OSError) as e:
            res.failed[rel.as_posix()] = str(e)
    _mark_mp3(game_dir, mp3)
    rep(1.0, "Audio ready.")
    return res


def _mark_mp3(game_dir: Path, mp3: bool) -> None:
    """me-music.cfg for a game that has MP3 music now."""
    if mp3 and any(p.suffix.lower() == ".mp3" and is_music_path(p.relative_to(game_dir)) for p in audio_files(game_dir)):
        me_music.mark(game_dir)
