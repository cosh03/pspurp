"""RPG Maker music as MP3 at 44.1 kHz, decoded by the PSP's second processor (the Media Engine), instead of 22 kHz ADPCM.

OFF until the player's path has been run on a real PSP: flip ENABLED then (PSPURP_ME_MUSIC=1/0 decides for tests and
trial packages). A game converted this way carries CFG in its folder; every later step (RTP files added afterwards, the
report, the sync) goes by that file, not by the switch. Only EasyRPG players from ENGINE_BUILD on play such music.

What the player reads (its src/mp3_pspurp_tag.h): an ID3v2.3 tag at the start of the file with the TXXX frames
PSPURP_LOOP "<start> <end>" (samples at 44.1 kHz without encoder delay and padding, end not played) and PSPURP_FROM "wav".
"""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import paths

ENABLED = False
ENGINE_BUILD = 20                # first EasyRPG engine (engine/engine.json "build") with the player's part
CFG = "me-music.cfg"
RATE = 44100
KBPS_STEREO, KBPS_MONO = 160, 96
KEEP_MAX_KBPS = 200              # a game's own MP3 above this is encoded again: the card and the size of the game


def wanted() -> bool:
    """New games get MP3 music (the switch, and an engine that can play it)."""
    env = os.environ.get("PSPURP_ME_MUSIC", "")
    return (env == "1" if env in ("0", "1") else ENABLED) and engine_plays()


def engine_plays(engine: Optional[Path] = None) -> bool:
    """The EasyRPG player ``engine`` (default: the one in use) can play MP3 music. One without an engine.json was
    put there by hand: trusted, as in paths.engine_eboot."""
    folder = Path(engine or paths.engine_eboot()).parent
    return not (folder / "engine.json").is_file() or paths.engine_build_of(folder) >= ENGINE_BUILD


def used_by(game_dir: Path) -> bool:
    return (Path(game_dir) / CFG).is_file()


def mark(game_dir: Path) -> None:
    (Path(game_dir) / CFG).write_text("me_music=1\n", encoding="ascii")


@dataclass
class Mp3Info:
    start: int                   # offset of the first MPEG frame (the Info frame of an encoder that writes one)
    rate: int
    channels: int
    mpeg1: bool
    kbps: int                    # average
    samples: Optional[int]       # exact length; None without an encoder's Info/LAME tag


_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)


def _header(h: bytes) -> Optional[tuple[int, int, bool, int]]:
    """(rate, channels, MPEG-1, frame length) of an MPEG Layer III frame header."""
    if len(h) < 4 or h[0] != 0xFF or h[1] & 0xE6 != 0xE2 or h[1] & 0x18 == 0x08:
        return None
    br, sr, version = h[2] >> 4, h[2] >> 2 & 3, h[1] >> 3 & 3
    if br in (0, 15) or sr == 3:
        return None
    rate = (44100, 48000, 32000)[sr] >> (0 if version == 3 else 1 if version == 2 else 2)
    channels = 1 if h[3] >> 6 == 3 else 2
    if version != 3:
        return rate, channels, False, 0
    return rate, channels, True, 144000 * _BITRATES[br] // rate + (h[2] >> 1 & 1)


def mp3_info(path: Path) -> Optional[Mp3Info]:
    """None when ``path`` does not start as an MP3 (after an ID3v2 tag)."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            at = 0
            head = f.read(10)
            if head[:3] == b"ID3" and len(head) == 10:
                at = 10 + (head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9]) + (10 if head[5] & 0x10 else 0)
            f.seek(at)
            b = f.read(2048)
    except OSError:
        return None
    h = _header(b)
    if h is None:
        return None
    rate, channels, mpeg1, length = h
    if not mpeg1:
        return Mp3Info(at, rate, channels, False, 0, None)
    side = 4 + (17 if channels == 1 else 32)
    kbps = _BITRATES[b[2] >> 4]
    samples = None
    if b[side:side + 4] in (b"Xing", b"Info") and len(b) >= side + 150:
        flags = struct.unpack_from(">I", b, side + 4)[0]
        o = side + 8
        frames = struct.unpack_from(">I", b, o)[0] if flags & 1 else 0
        o += sum(n for bit, n in ((1, 4), (2, 4), (4, 100), (8, 4)) if flags & bit)
        delay, padding = b[o + 21] << 4 | b[o + 22] >> 4, (b[o + 22] & 15) << 8 | b[o + 23]
        if frames:
            kbps = round((size - at) * 8 * rate / (frames * 1152 * 1000))
            if b[o:o + 4].isalpha() and frames * 1152 > delay + padding:
                samples = frames * 1152 - delay - padding
    elif not _header(b[length:length + 4]):
        return None              # no second frame: other data that looks like one header
    return Mp3Info(at, rate, channels, True, kbps, samples)


def fits(path: Path) -> bool:
    """The player's decoder takes this MP3 as it is: MPEG-1 Layer III at 44.1 kHz with an exact length, not too big."""
    i = mp3_info(path)
    return i is not None and i.mpeg1 and i.rate == RATE and i.samples is not None and i.kbps <= KEEP_MAX_KBPS


def _txxx(name: bytes, value: bytes) -> bytes:
    body = b"\0" + name + b"\0" + value
    return b"TXXX" + struct.pack(">I", len(body)) + b"\0\0" + body


def tag(loop: Optional[tuple[int, int]], from_wav: bool) -> bytes:
    """The ID3v2 tag for the player; empty when there is nothing to say."""
    frames = b""
    if loop:
        frames += _txxx(b"PSPURP_LOOP", b"%d %d" % loop)
    if from_wav:
        frames += _txxx(b"PSPURP_FROM", b"wav")
    return b"ID3\3\0\0" + bytes([0, 0, len(frames) >> 7, len(frames) & 127]) + frames if frames else b""


def loop_samples(loop: tuple[int, int, Optional[int]], length: int) -> Optional[tuple[int, int]]:
    """audio.ogg_loop's (rate, start, end) as samples of the converted song, by the rules of audio.write_loop."""
    rate, start, end = loop

    def scale(pos: Optional[int]) -> int:
        return length if pos is None else min(length, (pos * RATE + rate // 2) // rate)

    first, last = scale(start), scale(end)
    return (min(first, last), last) if last else None


def convert(src: Path, dst: Path, loop: Optional[tuple[int, int, Optional[int]]], ffmpeg: str) -> None:
    """``src`` as an MP3 for the player at ``dst`` (may be the same file)."""
    with open(src, "rb") as f:
        head = f.read(12)
    from_wav = head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    raw, tmp = dst.with_name(dst.name + ".pspurp-raw.mp3"), dst.with_name(dst.name + ".pspurp-tmp.mp3")

    def encode(kbps: int) -> Mp3Info:
        # to a file: an MP3 written to a pipe has no Info tag, so no exact length
        cmd = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-map_metadata", "-1",
               "-ar", str(RATE), "-c:a", "libmp3lame", "-b:a", f"{kbps}k", "-id3v2_version", "0", "-write_id3v1", "0",
               "-write_xing", "1", "-f", "mp3", str(raw)]
        kw = {"creationflags": 0x08000000} if os.name == "nt" else {}
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **kw)
        info = mp3_info(raw) if r.returncode == 0 and raw.exists() else None
        if info is None or not info.samples:
            raise RuntimeError(r.stderr.decode("utf-8", "replace").strip() or "ffmpeg failed")
        return info

    try:
        info = encode(KBPS_STEREO)
        if info.channels == 1:
            info = encode(KBPS_MONO)
        with open(raw, "rb") as f, open(tmp, "wb") as out:
            out.write(tag(loop_samples(loop, info.samples) if loop else None, from_wav))
            shutil.copyfileobj(f, out, 1 << 20)
        os.replace(tmp, dst)
    finally:
        raw.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
