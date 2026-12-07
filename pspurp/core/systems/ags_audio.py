"""PSP card copy of an AGS game's audio libraries (``audio.vox``, ``speech.vox``, other ``*.vox``).

The PSP player decodes Ogg Vorbis in software (35-55 % of the CPU in Winter's Night). The card copy instead holds

* short clips as plain 16-bit PCM WAV at the player's output rate (44.1 kHz), with the clip's own channel count
  (mono stays mono: AGS pans mono clips): no decoding, no resampling, opens in well under a millisecond. Only as
  much as fits the size budget (the game stays under ``SIZE_TARGET``, but PCM may always use ``PCM_MIN_BUDGET``),
  shortest and most used clips first;
* every other clip as CBR MP3 at 44.1 kHz (256 kbps, or the source's bitrate when higher), decoded by the PSP's
  Media Engine. The Info/LAME tag carries the encoder delay and padding (checked against the exact sample count
  here), so the player trims to the exact source length and repeated clips loop without a gap.

Clip names stay the same (``au0001.ogg`` may now hold WAV or MP3 data), so the game data needs no change; the
player picks the decoder from the data. Clips that are not Ogg / WAV (MIDI, MOD, MP3 already) are passed through.
The library copy of the game stays untouched: like :mod:`ags_repack` the copy lives in
``<library>/games/<id>/card/`` (own meta file ``audio.json``) and :func:`card_files` swaps it in for the card.
"""
from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .ags_repack import RepackError, _toc_bytes, card_dir, read_library, MAIN_DATA

AUDIO_VERSION = 1                       # MP3/PCM card copies: need the player that sniffs the clip format and
                                        # decodes MP3 on the Media Engine (pspurp-ags e5d495350, shipped in
                                        # runtimes/ags together with card copy REPACK_VERSION 7)
AUDIO_META = "audio.json"
RATE = 44100                       # the player's mixer rate (audio_core.cpp ALC_FREQUENCY)
MP3_KBPS = 256                     # owner: 256 kbps, or the source bitrate if higher (MP3 tops out at 320)
MP3_RATES = (256, 320)
SIZE_TARGET = 150 * 1024 * 1024    # owner: PCM only while the card copy of the game stays under ~150 MB ...
PCM_MIN_BUDGET = 32 * 1024 * 1024  # ... but PCM may always take this much (owner OK, 2026-12-07)
PCM_MAX_SECONDS = 20.0             # longer clips are never PCM (they are music / ambience: MP3)
LAME_DECODER_DELAY = 529

_lock = threading.Lock()


class AudioError(Exception):
    pass


# ------------------------------------------------------------------------------------------------ clip info
@dataclass
class Clip:
    name: str
    off: int
    size: int
    kind: str            # "ogg", "wav", "other"
    rate: int = 0
    channels: int = 0
    samples: int = 0     # at the source rate
    kbps: int = 0        # source bitrate (Ogg nominal), 0 unknown
    refs: int = 0        # scripts that mention the clip's script name
    repeat: bool = False

    @property
    def seconds(self) -> float:
        return self.samples / self.rate if self.rate else 0.0

    def pcm_size(self) -> int:
        return 44 + round(self.seconds * RATE) * self.channels * 2

    def mp3_kbps(self) -> int:
        want = max(MP3_KBPS, self.kbps)
        k = next((r for r in MP3_RATES if r >= want), MP3_RATES[-1])
        return k if self.channels != 1 else k // 2       # mono: the same bits per channel

    def mp3_size(self) -> int:
        return int(self.seconds * self.mp3_kbps() * 125) + 1200


def _ogg_info(d: bytes) -> Optional[tuple[int, int, int, int]]:
    """(rate, channels, samples, nominal kbps) of an Ogg Vorbis file from its headers and last page."""
    if d[:4] != b"OggS":
        return None
    i = d.find(b"\x01vorbis", 0, 256)
    if i < 0:
        return None
    ch = d[i + 11]
    rate, _bmax, bnom = struct.unpack_from("<Iii", d, i + 12)
    j = d.rfind(b"OggS")
    granule = struct.unpack_from("<q", d, j + 6)[0] if j >= 0 and j + 14 <= len(d) else -1
    if granule <= 0 or not rate or not ch:
        return None
    return rate, ch, granule, max(0, bnom) // 1000


def _wav_info(d: bytes) -> Optional[tuple[int, int, int, int]]:
    if d[:4] != b"RIFF" or d[8:12] != b"WAVE":
        return None
    i, fmt, data = 12, None, None
    while i + 8 <= len(d):
        cid, n = d[i:i + 4], struct.unpack_from("<I", d, i + 4)[0]
        if cid == b"fmt ":
            fmt = struct.unpack_from("<HHIIHH", d, i + 8)
        elif cid == b"data":
            data = min(n, len(d) - i - 8)
            break
        i += 8 + n + (n & 1)
    if not fmt or data is None or not fmt[1] or not fmt[5]:
        return None
    return fmt[2], fmt[1], data // (fmt[1] * fmt[5] // 8), 0


def clip_info(name: str, off: int, d: bytes) -> Clip:
    for kind, f in (("ogg", _ogg_info), ("wav", _wav_info)):
        try:
            r = f(d)
        except (struct.error, IndexError):
            r = None
        if r:
            return Clip(name, off, len(d), kind, *r)
    return Clip(name, off, len(d), "other")


def _main_library(gdir: Path) -> Optional[Path]:
    for p in sorted(Path(gdir).iterdir()):
        if p.is_file() and p.suffix.lower() == ".ags":
            return p
    for p in sorted(Path(gdir).iterdir()):
        if p.is_file() and p.suffix.lower() == ".exe":
            return p
    return None


def _scripts(gdir: Path) -> tuple[bytes, list[bytes]]:
    """(game data, room files) of the main library: compiled scripts import audio clips by script name."""
    dta, rooms = b"", []
    lib = _main_library(gdir)
    if lib is None:
        return dta, rooms
    try:
        _parts, assets = read_library(lib)
        with open(lib, "rb") as f:
            for name, off, size in assets:
                n = name.lower()
                if n in MAIN_DATA or n.endswith(".crm"):
                    f.seek(off)
                    if n in MAIN_DATA:
                        dta = f.read(size)
                    else:
                        rooms.append(f.read(size))
    except (RepackError, OSError, ValueError, struct.error, IndexError):
        pass
    return dta, rooms


def usage(clips: list[Clip], dta: bytes, rooms: list[bytes]) -> None:
    """Fills refs / repeat from the game data's audio clip records (64 bytes: id, script name[30], file name[15],
    bundling, type, file type, default repeat, ...); refs = the room scripts naming the clip, +1 when the global
    script (in the game data) names it too."""
    for c in clips:
        fn = c.name.encode("latin-1")
        if len(fn) > 14:
            continue
        i = dta.find(fn + b"\0")
        while i >= 34:
            sn = dta[i - 30:i].split(b"\0", 1)[0]
            if sn and sn.isascii() and sn[:1].isalpha() and i + 18 < len(dta):
                c.repeat = dta[i + 18] != 0
                key = sn + b"\0"
                c.refs = sum(1 for r in rooms if key in r) + (dta.count(key) > 1)
                break
            i = dta.find(fn + b"\0", i + 1)


# ------------------------------------------------------------------------------------------------ conversion
def _ffmpeg() -> str:
    from .. import paths
    f = paths.find_tool("ffmpeg")
    if not f:
        raise AudioError("The audio converter (ffmpeg) is missing.")
    return f


def _run(cmd: list[str], data: bytes, want_out: bool = True) -> bytes:
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}
    r = subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    if r.returncode != 0 or (want_out and not r.stdout):
        raise AudioError(r.stderr.decode("utf-8", "replace").strip()[-300:] or "ffmpeg failed")
    return r.stdout


def decode_pcm(ff: str, d: bytes, channels: int) -> bytes:
    """s16le at RATE with the clip's channel count (soxr when resampling)."""
    return _run([ff, "-nostdin", "-v", "error", "-i", "pipe:0", "-vn", "-map_metadata", "-1",
                 "-af", f"aresample={RATE}:resampler=soxr:precision=28", "-ac", str(channels),
                 "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"], d)


def wav_bytes(pcm: bytes, channels: int) -> bytes:
    n = len(pcm)
    return (b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, channels, RATE,
            RATE * channels * 2, channels * 2, 16) + b"data" + struct.pack("<I", n) + pcm)


def _frame_len(h: bytes) -> int:
    br1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
    if h[0] != 0xFF or (h[1] & 0xE0) != 0xE0 or (h[1] >> 3) & 3 != 3 or (h[1] >> 1) & 3 != 1:
        return 0
    bi, si = h[2] >> 4, (h[2] >> 2) & 3
    if bi in (0, 15) or si == 3:
        return 0
    return 144 * br1[bi] * 1000 // (44100, 48000, 32000)[si] + ((h[2] >> 1) & 1)


def lame_tag(mp3: bytes) -> Optional[dict]:
    """{'frames', 'delay', 'padding', 'at'} from the Info/Xing frame (MPEG-1 Layer III), 'at' = offset of the
    3 delay/padding bytes."""
    if len(mp3) < 200 or not _frame_len(mp3[:4]):
        return None
    mono = (mp3[3] >> 6) & 3 == 3
    x = 4 + (17 if mono else 32)
    if mp3[x:x + 4] not in (b"Xing", b"Info"):
        return None
    flags = struct.unpack_from(">I", mp3, x + 4)[0]
    o, frames = x + 8, -1
    if flags & 1:
        frames = struct.unpack_from(">I", mp3, o)[0]
        o += 4
    o += 4 if flags & 2 else 0
    o += 100 if flags & 4 else 0
    o += 4 if flags & 8 else 0
    b = mp3[o + 21:o + 24]
    return {"frames": frames, "delay": (b[0] << 4) | (b[1] >> 4), "padding": ((b[1] & 15) << 8) | b[2],
            "at": o + 21}


def encode_mp3(ff: str, pcm: bytes, channels: int, kbps: int) -> bytes:
    """CBR MP3 of s16le PCM at RATE with an exact Info/LAME tag (delay + padding = frames * 1152 - samples)."""
    with tempfile.TemporaryDirectory(prefix="pspurp-ags-") as td:   # the Info tag needs a seekable output
        out = Path(td) / "c.mp3"
        _run([ff, "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(RATE), "-ac", str(channels), "-i", "pipe:0",
              "-c:a", "libmp3lame", "-b:a", f"{kbps}k", "-map_metadata", "-1", "-id3v2_version", "0",
              "-write_id3v1", "0", "-write_xing", "1", "-f", "mp3", "-y", str(out)], pcm, want_out=False)
        mp3 = out.read_bytes()
    # check the tag against the exact sample count (and fix it: frames, bytes, delay, padding)
    tag = lame_tag(mp3)
    if tag is None:
        raise AudioError("the MP3 has no Info tag")
    first = _frame_len(mp3[:4])
    pos, frames = first, 0
    while pos + 4 <= len(mp3):
        n = _frame_len(mp3[pos:pos + 4])
        if not n:
            break
        pos, frames = pos + n, frames + 1
    samples = len(pcm) // (2 * channels)
    delay = tag["delay"] if tag["delay"] else 576
    padding = frames * 1152 - delay - samples
    if not (0 <= padding < 4096 and delay < 4096):
        raise AudioError(f"MP3 length mismatch: {frames} frames for {samples} samples")
    b = bytearray(mp3[:pos])
    x = 4 + (17 if (b[3] >> 6) & 3 == 3 else 32)
    flags = struct.unpack_from(">I", b, x + 4)[0]
    if flags & 1:
        struct.pack_into(">I", b, x + 8, frames)
    if flags & 2:
        struct.pack_into(">I", b, x + 8 + (4 if flags & 1 else 0), len(b))
    a = tag["at"]
    b[a:a + 3] = bytes([delay >> 4, ((delay & 15) << 4) | (padding >> 8), padding & 255])
    return bytes(b)


def plan(clips: list[Clip], other_bytes: int, target: int = SIZE_TARGET, min_budget: int = PCM_MIN_BUDGET) -> set:
    """Names of the clips to store as PCM: shortest and most used first while the budget lasts."""
    conv = [c for c in clips if c.kind != "other"]
    base = other_bytes + sum(c.mp3_size() for c in conv) + sum(c.size for c in clips if c.kind == "other")

    cand = sorted((c for c in conv if c.seconds <= PCM_MAX_SECONDS),
                  key=lambda c: (c.seconds / (1 + min(c.refs, 9)), c.name))
    out, pcm, extra = set(), 0, 0
    for c in cand:
        p, e = c.pcm_size(), c.pcm_size() - c.mp3_size()
        if pcm + p > min_budget and base + extra + e > target:   # neither within the minimum nor under the target
            continue
        out.add(c.name)
        pcm, extra = pcm + p, extra + e
    return out


def read_clips(src: Path) -> tuple[list[str], list[Clip]]:
    parts, assets = read_library(src)
    if len(parts) > 1:
        raise AudioError("multi-part audio library")
    clips = []
    with open(src, "rb") as f:
        for name, off, size in assets:
            f.seek(off)
            clips.append(clip_info(name, off, f.read(size)))
    return parts, clips


def convert_library(src: Path, dst: Path, pcm: set, progress: Optional[Callable[[float], None]] = None,
                    cancel=None) -> dict:
    """Writes the card copy of one audio library; returns size information."""
    ff = _ffmpeg()
    parts, clips = read_clips(src)
    out_parts = [dst.name]
    head = len(_toc_bytes(out_parts, [(c.name, 0, 0) for c in clips]))
    tmp = dst.with_name(dst.name + ".part")
    counts = {"pcm": 0, "mp3": 0, "kept": 0}
    total = sum(c.size for c in clips) or 1
    done = 0
    new = []
    with open(src, "rb") as fi, open(tmp, "wb") as fo:
        fo.write(bytes(head))
        for c in clips:
            if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                raise KeyboardInterrupt("cancelled")
            fi.seek(c.off)
            d = fi.read(c.size)
            if c.kind != "other":
                p = decode_pcm(ff, d, c.channels)
                if c.name in pcm:
                    d = wav_bytes(p, c.channels)
                    counts["pcm"] += 1
                else:
                    d = encode_mp3(ff, p, c.channels, c.mp3_kbps())
                    counts["mp3"] += 1
            else:
                counts["kept"] += 1
            start = fo.tell()
            fo.write(d)
            new.append((c.name, start, len(d)))
            done += c.size
            if progress:
                progress(done / total)
        fo.seek(0)
        toc = _toc_bytes(out_parts, new)
        assert len(toc) == head
        fo.write(toc)
    os.replace(tmp, dst)
    return {"source_size": src.stat().st_size, "card_size": dst.stat().st_size, **counts}


# ------------------------------------------------------------------------------------------------ card copy
def _vox_files(gdir: Path) -> list[str]:
    try:
        return sorted(p.name for p in Path(gdir).iterdir() if p.is_file() and p.suffix.lower() == ".vox")
    except OSError:
        return []


def _stamp(p: Path) -> list:
    st = p.stat()
    return [st.st_size, st.st_mtime_ns]


def _read_meta(cd: Path) -> dict:
    try:
        return json.loads((cd / AUDIO_META).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_meta(cd: Path, meta: dict) -> None:
    tmp = cd / (AUDIO_META + ".tmp")
    tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    os.replace(tmp, cd / AUDIO_META)


def card_files(gdir: Path) -> dict[str, tuple[Path, int, str]]:
    """{rel: (card copy path, size, sha256)} for the audio libraries whose card copy is current."""
    cd = card_dir(gdir)
    out = {}
    for rel, info in _read_meta(cd).items():
        try:
            p = cd / rel
            if "card_size" in info and info.get("version") == AUDIO_VERSION and _stamp(Path(gdir) / rel) == info["source"] \
                    and p.stat().st_size == info["card_size"]:
                out[rel] = (p, info["card_size"], info["sha"])
        except (OSError, KeyError, TypeError):
            continue
    return out


def stale(gdir: Path) -> list[str]:
    gdir = Path(gdir)
    meta = _read_meta(card_dir(gdir))
    out = []
    for rel in _vox_files(gdir):
        info = meta.get(rel) or {}
        try:
            cur = info.get("version") == AUDIO_VERSION and info.get("source") == _stamp(gdir / rel)
        except OSError:
            continue
        if not cur:
            out.append(rel)
    return out


def make_card_copies(gdir: Path, other_bytes: Optional[int] = None,
                     progress: Optional[Callable[[float, str], None]] = None, cancel=None) -> list[str]:
    """Converts the game's stale audio libraries (all of them share one PCM budget). ``other_bytes``: the card
    size of the rest of the game (default: the game folder minus the audio libraries, card copies counted)."""
    from .base import file_sha256
    from . import ags_repack
    gdir = Path(gdir)
    with _lock:
        todo = stale(gdir)
        if not todo:
            return []
        vox = _vox_files(gdir)
        cd = card_dir(gdir)
        cd.mkdir(exist_ok=True)
        meta = _read_meta(cd)
        if other_bytes is None:
            repacked = ags_repack.card_files(gdir)
            other_bytes = 0
            for p in gdir.rglob("*"):
                rel = p.relative_to(gdir).as_posix()
                if p.is_file() and rel not in vox:
                    other_bytes += repacked[rel][1] if rel in repacked else p.stat().st_size
        clips_by = {}
        for rel in vox:
            try:
                clips_by[rel] = read_clips(gdir / rel)[1]
            except (RepackError, AudioError, OSError, ValueError, struct.error, IndexError) as e:
                meta[rel] = {"version": AUDIO_VERSION, "source": _stamp(gdir / rel), "failed": str(e)}
        allc = [c for cs in clips_by.values() for c in cs]
        usage(allc, *_scripts(gdir))
        pcm = plan(allc, other_bytes)
        done = []
        for k, rel in enumerate(todo):
            if rel not in clips_by:
                continue
            dst = cd / rel
            cb = (lambda x, k=k, r=rel: progress((k + x) / len(todo), f"Converting the sounds of {r} for the PSP…")) \
                if progress else None
            stamp = _stamp(gdir / rel)
            try:
                info = convert_library(gdir / rel, dst, pcm, cb, cancel)
            except BaseException as e:
                dst.unlink(missing_ok=True)
                dst.with_name(dst.name + ".part").unlink(missing_ok=True)
                if isinstance(e, (AudioError, RepackError, OSError, ValueError, struct.error, IndexError)):
                    meta[rel] = {"version": AUDIO_VERSION, "source": stamp, "failed": str(e) or type(e).__name__}
                    _write_meta(cd, meta)
                    continue
                raise
            info.update(version=AUDIO_VERSION, source=stamp, sha=file_sha256(dst))
            meta[rel] = info
            _write_meta(cd, meta)
            done.append(rel)
        _write_meta(cd, meta)
        return done


def main(argv=None) -> int:
    """python -m pspurp.core.systems.ags_audio <game dir> [other_mb]: make the card copies, print the result."""
    import sys
    a = argv if argv is not None else sys.argv[1:]
    g = Path(a[0])
    other = int(float(a[1]) * 1024 * 1024) if len(a) > 1 else None
    done = make_card_copies(g, other, lambda x, m: print(f"\r{m} {x * 100:5.1f}%", end="", file=sys.stderr))
    print(file=sys.stderr)
    print(json.dumps({r: _read_meta(card_dir(g)).get(r) for r in done}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
