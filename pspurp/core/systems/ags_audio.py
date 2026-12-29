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
player picks the decoder from the data. MIDI clips are played with a sound font first (:mod:`ags_midi`: the PSP
player has no instruments, they would be silent) and then stored the same way. Other clips (MOD, MP3 already) are
passed through.

MIDI clips are not only in the audio libraries: AGS keeps those of games made before 3.2 in the main game library
(``main_game_file.cpp``: ``mid`` = kAudioBundle_GamePak), and some games have them as loose files. The copy of a clip
from the main library goes to the card as a loose file of the same name: the engine looks in the game folder first
(kAssetPriorityDir).

The library copy of the game stays untouched: like :mod:`ags_repack` the copy lives in
``<library>/games/<id>/card/`` (own meta file ``audio.json``) and :func:`card_files` swaps it in for the card.
"""
from __future__ import annotations

import errno
import io
import json
import os
import re
import shutil
import struct
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import ags_midi
from ..jobs import check
from .ags_repack import RepackError, _toc_bytes, card_dir, read_library, MAIN_DATA

AUDIO_VERSION = 1                       # MP3/PCM card copies: need the player that sniffs the clip format and
                                        # decodes MP3 on the Media Engine (pspurp-ags e5d495350, shipped in
                                        # runtimes/ags together with card copy REPACK_VERSION 7)
MIDI_REV = 1                            # MIDI clips are converted: only libraries with clips an older converter passed
                                        # through (or that it could not read) are done again, not every game
AUDIO_META = "audio.json"
RATE = 44100                       # the player's mixer rate (audio_core.cpp ALC_FREQUENCY)
MP3_KBPS = 256                     # owner: 256 kbps, or the source bitrate if higher (MP3 tops out at 320)
MP3_RATES = (256, 320)
SIZE_TARGET = 150 * 1024 * 1024    # owner: PCM only while the card copy of the game stays under ~150 MB ...
PCM_MIN_BUDGET = 32 * 1024 * 1024  # ... but PCM may always take this much (owner OK, 2026-12-07)
PCM_MAX_SECONDS = 20.0             # longer clips are never PCM (they are music / ambience: MP3)
LAME_DECODER_DELAY = 529
# The MIDI music of one game (its files come from anyone: a few KB can hold hours of music). Songs past a limit are left
# out, the rest of the game is converted.
MIDI_MAX_SECONDS = 2 * 3600        # of music: about 230 MB as MP3
MIDI_MAX_WORK = 30 * 60            # time spent on playing and encoding it
MIDI_MAX_RAW = 64 * 1024 * 1024    # sound of short songs kept until plan() has chosen MP3 or PCM
DISK_RESERVE = 32 * 1024 * 1024    # stays free on the library's disk: a song that would take it is left out
RETRIES = 3                        # a conversion that failed for a reason outside the game (computer too busy, disk
RETRY_LATER = 7 * 24 * 3600        # full) is tried again at the next ones, after RETRIES times once a week

_lock = threading.Lock()


class AudioError(Exception):
    pass


# ------------------------------------------------------------------------------------------------ clip info
@dataclass
class Clip:
    name: str
    off: int
    size: int
    kind: str            # "ogg", "wav", "midi", "other"
    rate: int = 0
    channels: int = 0
    samples: int = 0     # at the source rate
    kbps: int = 0        # source bitrate (Ogg nominal), 0 unknown
    refs: int = 0        # scripts that mention the clip's script name
    repeat: bool = False
    pcm: Optional[Path] = None   # a MIDI clip's sound once rendered: s16le at RATE ...
    mp3: Optional[Path] = None   # ... or MP3 already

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
    return Clip(name, off, len(d), "midi" if ags_midi.is_midi(d) else "other")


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


def _run(cmd: list[str], data: bytes, want_out: bool = True, cancel=None) -> bytes:
    r = ags_midi.run_tool(cmd, data, cancel)
    if r.returncode != 0 or (want_out and not r.stdout):
        raise AudioError(r.stderr.decode("utf-8", "replace").strip()[-300:] or "ffmpeg failed")
    return r.stdout


def decode_pcm(ff: str, d: bytes, channels: int, cancel=None) -> bytes:
    """s16le at RATE with the clip's channel count (soxr when resampling)."""
    return _run([ff, "-nostdin", "-v", "error", "-i", "pipe:0", "-vn", "-map_metadata", "-1",
                 "-af", f"aresample={RATE}:resampler=soxr:precision=28", "-ac", str(channels),
                 "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"], d, cancel=cancel)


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


def encode_mp3(ff: str, pcm: bytes, channels: int, kbps: int, tmp: Optional[Path] = None, cancel=None) -> bytes:
    """CBR MP3 of s16le PCM at RATE with an exact Info/LAME tag (delay + padding = frames * 1152 - samples)."""
    with tempfile.TemporaryDirectory(prefix="pspurp-ags-", dir=tmp) as td:   # the Info tag needs a seekable output
        out = Path(td) / "c.mp3"
        _run([ff, "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(RATE), "-ac", str(channels), "-i", "pipe:0",
              "-c:a", "libmp3lame", "-b:a", f"{kbps}k", "-map_metadata", "-1", "-id3v2_version", "0",
              "-write_id3v1", "0", "-write_xing", "1", "-f", "mp3", "-y", str(out)], pcm, want_out=False,
             cancel=cancel)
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
    conv = [c for c in clips if c.seconds]
    base = other_bytes + sum(c.mp3_size() for c in conv) + sum(c.size for c in clips if not c.seconds)

    cand = sorted((c for c in conv if c.seconds <= PCM_MAX_SECONDS and c.mp3 is None),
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


@dataclass
class MidiBudget:
    """What is left of the limits for the MIDI music of one game."""
    seconds: float = field(default_factory=lambda: MIDI_MAX_SECONDS)
    raw: int = field(default_factory=lambda: MIDI_MAX_RAW)
    held: int = 0                   # bytes of finished songs waiting on the disk
    end: float = field(default_factory=lambda: time.monotonic() + MIDI_MAX_WORK)


def render_midi(src: Path, clips: list[Clip], tmp: Path, budget: MidiBudget, again=(), cancel=None,
                progress=None) -> Optional[dict]:
    """Plays the MIDI clips of ``src`` (a library or a loose file) into sound files in ``tmp``, one after the other: a
    long song is MP3 before the next one starts. Returns what goes into the meta file: how many are waiting for the
    converter program ("midi_waiting"), which ones it could not play ("midi_failed"), are over the game's limit
    ("midi_over") or are worth another try ("midi_retry"). ``again``: the songs this conversion is about; None when
    none of them works this time either."""
    todo = sorted((c for c in clips if c.kind == "midi"), key=lambda c: c.name not in again)
    info = {"midi_rev": MIDI_REV}
    if todo and not ags_midi.available():
        info["midi_waiting"] = len(todo)
        return info
    if not todo:
        return info
    failed, over, retry = {}, [], {}
    ff = _ffmpeg()
    with open(src, "rb") as f:
        for k, c in enumerate(todo):
            if again and c.name not in again and all(n in failed or n in over or n in retry for n in again):
                return None
            check(cancel)
            if progress:
                progress(0.0, f"Playing the MIDI music of {src.name} ({k + 1} of {len(todo)})…")
            left = budget.end - time.monotonic()
            if left <= 0:
                retry[c.name] = "this game's music took too long"
                continue
            allowed = min(ags_midi.MAX_SECONDS, max(0, int(budget.seconds)))
            f.seek(c.off)
            made = None
            try:
                p = ags_midi.render(f.read(c.size), c.repeat, allowed, min(ags_midi.TIMEOUT, left), cancel)
                samples = len(p) // (2 * ags_midi.CHANNELS)
                raw = samples <= PCM_MAX_SECONDS * RATE and len(p) <= budget.raw
                fd, name = tempfile.mkstemp(suffix=".pcm" if raw else ".mp3", dir=tmp)
                os.close(fd)
                made = Path(name)
                c.rate, c.channels, c.samples = RATE, ags_midi.CHANNELS, samples
                out = p if raw else encode_mp3(ff, p, c.channels, c.mp3_kbps(), tmp, cancel)
                # every song is on the disk twice while the card copy is written
                if shutil.disk_usage(tmp).free < 2 * len(out) + budget.held + DISK_RESERVE:
                    raise OSError(errno.ENOSPC, "No space left on the library's disk")
                made.write_bytes(out)
                budget.held += len(out)
            except ags_midi.MidiTooLong as e:
                if allowed < ags_midi.MAX_SECONDS:
                    over.append(c.name)
                else:
                    failed[c.name] = str(e)
                continue
            except (ags_midi.MidiRetry, AudioError, OSError) as e:      # OSError: the disk is full
                retry[c.name] = str(e)
                c.rate = c.channels = c.samples = 0
                if made is not None:
                    made.unlink(missing_ok=True)
                continue
            except ags_midi.MidiError as e:
                failed[c.name] = str(e)
                continue
            budget.seconds -= c.seconds
            if raw:
                c.pcm = made
                budget.raw -= len(p)
            else:
                c.mp3 = made
    if again and all(n in failed or n in over or n in retry for n in again):
        return None
    return {**info, **{k: v for k, v in (("midi_failed", failed), ("midi_over", over), ("midi_retry", retry)) if v}}


def convert_clip(ff: str, c: Clip, d: bytes, pcm: set, tmp: Optional[Path] = None, cancel=None) -> tuple[bytes, str]:
    """(card data, "pcm" / "mp3" / "kept") of one clip."""
    if not c.seconds:
        return d, "kept"
    if c.mp3 is not None:
        return c.mp3.read_bytes(), "mp3"
    p = c.pcm.read_bytes() if c.pcm is not None else decode_pcm(ff, d, c.channels, cancel)
    if c.name in pcm:
        return wav_bytes(p, c.channels), "pcm"
    return encode_mp3(ff, p, c.channels, c.mp3_kbps(), tmp, cancel), "mp3"


def convert_library(src: Path, dst: Path, pcm: set, progress: Optional[Callable[[float], None]] = None,
                    cancel=None, clips: Optional[list[Clip]] = None, tmpdir: Optional[Path] = None) -> dict:
    """Writes the card copy of one audio library; returns size information. ``clips``: :func:`read_clips` of it with
    the MIDI clips rendered."""
    ff = _ffmpeg()
    if clips is None:
        clips = read_clips(src)[1]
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
            check(cancel)
            fi.seek(c.off)
            d, how = convert_clip(ff, c, fi.read(c.size), pcm, tmpdir, cancel)
            counts[how] += 1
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


def _loose_name(name: str) -> bool:
    """A MIDI clip's file name that is safe to write into the card folder (it comes from the game's own table)."""
    return re.fullmatch(r"[\w][\w .()+-]*\.midi?", name, re.I) is not None


def _midi_files(gdir: Path) -> list[str]:
    try:
        return sorted(p.name for p in Path(gdir).iterdir() if p.is_file() and p.suffix.lower() in (".mid", ".midi")
                      and _loose_name(p.name))
    except OSError:
        return []


def _packed_midi(gdir: Path) -> tuple[Optional[str], list[Clip]]:
    """(main library, its MIDI clips by name); a loose file of the same name wins on the PSP, so it is left out."""
    lib = _main_library(gdir) if Path(gdir).is_dir() else None
    if lib is None:
        return None, []
    try:
        assets = read_library(lib)[1]
    except (RepackError, OSError, ValueError, struct.error, IndexError):
        return lib.name, []
    loose = {n.lower() for n in _midi_files(gdir)}
    return lib.name, [Clip(n, off, size, "midi") for n, off, size in assets
                      if _loose_name(n) and n.lower() not in loose]


def _current(info: dict, p: Path) -> bool:
    """The entry was made for this file by this version (OSError when the file is gone)."""
    return info.get("version") == AUDIO_VERSION and info.get("source") == _stamp(p)


def card_files(gdir: Path) -> dict[str, tuple[Path, int, str]]:
    """{rel: (card copy path, size, sha256)} for the audio libraries and MIDI files whose card copy is current, plus
    the MIDI clips of the main library (files that only the card has)."""
    cd = card_dir(gdir)
    out = {}
    for rel, info in _read_meta(cd).items():
        try:
            if not _current(info, Path(gdir) / rel):
                continue
            made = dict(info.get("loose") or {})
            if "card_size" in info:
                made[rel] = info
            for name, e in made.items():
                p = cd / name
                if p.stat().st_size == e["card_size"]:
                    out[name] = (p, e["card_size"], e["sha"])
        except (OSError, KeyError, TypeError, AttributeError):
            continue
    return out


def _outdated(info: dict) -> bool:
    """A current entry that is worth another go: made before MIDI clips were converted and holding clips that were
    passed through or a library that could not be read, or MIDI clips that waited for the converter program."""
    if info.get("midi_waiting"):
        return ags_midi.available()
    return info.get("midi_rev", 0) < MIDI_REV and bool(info.get("kept") or "failed" in info)


def _again(info: dict) -> bool:
    """A current entry with something that failed for a reason outside the game, when its next try is due."""
    if not (info.get("midi_retry") and ags_midi.available() or info.get("again")):
        return False
    return info.get("tries", 0) < RETRIES or abs(time.time() - info.get("tried", 0)) > RETRY_LATER


def _tried(info: dict, before: dict) -> dict:
    """``info`` with this try counted, if there is anything to try again."""
    if info.get("midi_retry") or info.get("again"):
        info.update(tries=before.get("tries", 0) + 1, tried=int(time.time()))
    return info


def stale(gdir: Path) -> list[str]:
    """The audio libraries, loose MIDI files and the main library (when it holds MIDI clips) to convert."""
    gdir = Path(gdir)
    meta = _read_meta(card_dir(gdir))
    main_lib, packed = _packed_midi(gdir)
    out = []
    for rel in _vox_files(gdir) + _midi_files(gdir) + ([main_lib] if packed else []):
        info = meta.get(rel) or {}
        try:
            if not _current(info, gdir / rel) or _outdated(info) or _again(info):
                out.append(rel)
        except OSError:
            continue
    return out


def _silent(info: dict) -> int:
    return info.get("midi_waiting", 0) + sum(len(info.get(k) or ()) for k in ("midi_failed", "midi_over", "midi_retry"))


def silent_midi(gdir: Path) -> int:
    """How many MIDI clips could not be converted: the PSP player cannot play them."""
    return sum(_silent(info) for info in _read_meta(card_dir(Path(gdir))).values())


def midi_notes(gdir: Path) -> list[str]:
    """What the user should know about them, in plain words."""
    metas = list(_read_meta(card_dir(Path(gdir))).values())
    over = sum(len(m.get("midi_over") or ()) for m in metas)
    retry = sum(len(m.get("midi_retry") or ()) for m in metas)
    rest = sum(_silent(m) for m in metas) - over - retry

    def songs(n: int, one: str, many: str) -> str:
        return f"{n} MIDI song {one}" if n == 1 else f"{n} MIDI songs {many}"
    out = []
    if rest:
        out.append(songs(rest, "could not be converted and will be silent on the PSP.",
                         "could not be converted and will be silent on the PSP."))
    if over:
        out.append(songs(over, "was", "were") + f" left out and will be silent on the PSP: this game has more than "
                   f"{MIDI_MAX_SECONDS // 3600} hours of MIDI music.")
    if retry:
        out.append(songs(retry, "was left out for now and is", "were left out for now and are") + " silent on the PSP: "
                   "the PC was too busy or its disk is full. PSPURP tries again when it next copies games to the PSP.")
    return out


_ERRORS = (AudioError, RepackError, OSError, ValueError, struct.error, IndexError)


def _loose_out(cd: Path, name: str, data: bytes) -> dict:
    from .base import file_sha256
    tmp = cd / (name + ".part")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, cd / name)
    finally:
        tmp.unlink(missing_ok=True)
    return {"card_size": len(data), "sha": file_sha256(cd / name)}


def _convert_loose(src: Path, clips: list[Clip], cd: Path, pcm: set, tmpdir: Path, progress=None, cancel=None) -> dict:
    """The rendered MIDI clips of ``src`` (the main library, or a MIDI file itself) as files of their own in the card
    folder, written once all of them are ready. Returns {clip name: {"card_size", "sha"}}."""
    clips = [c for c in clips if c.seconds]
    ff = _ffmpeg() if clips else ""
    ready = {}
    for k, c in enumerate(clips):
        check(cancel)
        if c.mp3 is None:
            p = tmpdir / f"ready{k}"
            p.write_bytes(convert_clip(ff, c, b"", pcm, tmpdir, cancel)[0])
            if c.pcm is not None:
                c.pcm.unlink(missing_ok=True)
        else:
            p = c.mp3
        ready[c.name] = p
        if progress:
            progress((k + 1) / len(clips))
    try:
        out = {}
        for name, p in ready.items():
            out[name] = _loose_out(cd, name, p.read_bytes())
            p.unlink()
        return out
    except OSError:
        for name, p in ready.items():               # the copies of before may be overwritten: none is offered
            (cd / name).unlink(missing_ok=True)
            p.unlink(missing_ok=True)
        raise


def _tmp_base(gdir: Path) -> Path:
    """Where the sounds wait while they are converted: the library's tmp folder (the system's is often RAM)."""
    root = gdir.absolute().parent.parent
    if root.name != "games":
        return card_dir(gdir)
    (root.parent / "tmp").mkdir(exist_ok=True)
    return root.parent / "tmp"


def make_card_copies(gdir: Path, other_bytes: Optional[int] = None,
                     progress: Optional[Callable[[float, str], None]] = None, cancel=None) -> list[str]:
    """Converts the game's stale audio libraries and MIDI clips (all of them share one PCM budget). ``other_bytes``:
    the card size of the rest of the game (default: the game folder minus the audio, card copies counted)."""
    from . import ags_repack
    gdir = Path(gdir)
    with _lock:
        todo = stale(gdir)
        if not todo:
            return []
        vox, mids = _vox_files(gdir), _midi_files(gdir)
        main_lib, packed = _packed_midi(gdir)
        cd = card_dir(gdir)
        cd.mkdir(exist_ok=True)
        meta = _read_meta(cd)
        if other_bytes is None:
            repacked = ags_repack.card_files(gdir)
            other_bytes = 0
            for p in gdir.rglob("*"):
                rel = p.relative_to(gdir).as_posix()
                if p.is_file() and rel not in vox and rel not in mids:
                    other_bytes += repacked[rel][1] if rel in repacked else p.stat().st_size

        def before(rel: str) -> dict:
            """The entry the last conversion of this same file left ({}: none)."""
            info = meta.get(rel) or {}
            return info if _current(info, gdir / rel) else {}

        def failed(rel: str, e: BaseException) -> None:
            old, again = before(rel), isinstance(e, OSError)
            if rel in vox and "card_size" in old and (cd / rel).is_file():      # its copy still serves
                meta[rel] = _tried({**old, "midi_rev": MIDI_REV, **({"again": True} if again else {})}, old)
                _write_meta(cd, meta)
                return
            for n in {rel, *((meta.get(rel) or {}).get("loose") or {})} if rel in meta else ():
                (cd / n).unlink(missing_ok=True)
            songs = [c.name for c in clips_by.get(rel) or () if c.kind == "midi"]
            why = str(e) or type(e).__name__
            meta[rel] = {"version": AUDIO_VERSION, "source": _stamp(gdir / rel), "midi_rev": MIDI_REV, "failed": why}
            if songs:
                meta[rel]["midi_retry" if again else "midi_failed"] = dict.fromkeys(songs, why)
            if again:
                meta[rel]["again"] = True
            _tried(meta[rel], old)
            _write_meta(cd, meta)

        clips_by: dict[str, list[Clip]] = {}
        for rel in vox + mids:
            try:
                clips_by[rel] = (read_clips(gdir / rel)[1] if rel in vox
                                 else [clip_info(rel, 0, (gdir / rel).read_bytes())])
            except _ERRORS as e:
                failed(rel, e)
        if packed:
            clips_by[main_lib] = packed
        allc = [c for cs in clips_by.values() for c in cs]
        usage(allc, *_scripts(gdir))
        for c in allc:
            if re.fullmatch(r"music\d+\.midi?", c.name, re.I):
                c.repeat = True                 # games made before 3.2: no clip records, music repeats
        done = []
        with tempfile.TemporaryDirectory(prefix="pspurp-ags-", dir=_tmp_base(gdir)) as td:
            midi, budget = {}, MidiBudget()
            for rel in todo:
                if rel not in clips_by:
                    continue
                old = before(rel)
                # only the songs that failed last time are the reason: without one more of them the copy stays
                again = old.get("midi_retry") or () if not _outdated(old) and "failed" not in old \
                    and not old.get("again") else ()
                try:
                    info = render_midi(gdir / rel, clips_by[rel], Path(td), budget, again, cancel, progress)
                except _ERRORS as e:
                    failed(rel, e)
                    continue
                if again and (info is None or _silent(info) >= _silent(old)):
                    meta[rel] = _tried(dict(old), old)
                    _write_meta(cd, meta)
                    for c in clips_by[rel]:
                        for f in (c.pcm, c.mp3):
                            if f is not None:
                                f.unlink(missing_ok=True)
                    continue
                midi[rel] = info
            pcm = plan(allc, other_bytes)
            for k, rel in enumerate(todo):
                if rel not in midi:
                    continue
                cb = (lambda x, k=k, r=rel: progress((k + x) / len(todo),
                                                     f"Converting the sounds of {r} for the PSP…")) if progress else None
                stamp = _stamp(gdir / rel)
                old = {n for n in (meta.get(rel) or {}).get("loose") or {}}
                try:
                    if rel in vox:
                        info = _convert_vox(gdir / rel, cd / rel, pcm, cb, cancel, clips_by[rel], Path(td))
                    else:
                        made = _convert_loose(gdir / rel, clips_by[rel], cd, pcm, Path(td), cb, cancel)
                        info = made.get(rel, {}) if rel in mids else {"loose": made}
                        old -= set(made)
                    for n in old:
                        (cd / n).unlink(missing_ok=True)
                except _ERRORS as e:
                    failed(rel, e)
                    continue
                meta[rel] = _tried({**info, **midi[rel], "version": AUDIO_VERSION, "source": stamp}, before(rel))
                _write_meta(cd, meta)
                if rel in vox or info.get("loose") or "card_size" in info:
                    done.append(rel)
                for c in clips_by[rel]:
                    for f in (c.pcm, c.mp3):
                        if f is not None:
                            f.unlink(missing_ok=True)
        _write_meta(cd, meta)
        return done


def _convert_vox(src: Path, dst: Path, pcm: set, progress, cancel, clips: list[Clip], tmpdir: Path) -> dict:
    from .base import file_sha256
    try:
        info = convert_library(src, dst, pcm, progress, cancel, clips, tmpdir)
    except BaseException:                           # a copy from before stays as it is
        dst.with_name(dst.name + ".part").unlink(missing_ok=True)
        raise
    return {**info, "sha": file_sha256(dst)}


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
