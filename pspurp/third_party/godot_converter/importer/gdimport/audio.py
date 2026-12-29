"""Audio import (ARCH §1.5; pcore_audio formats): every sound -> MP3 44.1 kHz 96 kbps CBR (music/long: streamed);
SFX (<= 5 s) also get a .pcm sidecar of 16-bit samples: PCMM = packed mono (a mono source / channels within -30 dB),
PCM1 = stereo frames. Its rate is the source's, 22050..44100 Hz, within the memory rule of plan_pcm."""
import array
import json
import math
import os
import struct
import subprocess

AUD_EXT = (".wav", ".ogg", ".mp3", ".oga", ".flac")
LONG_S = 5.0
KBPS = 96
KBPS_ENV = "GDPSP_MUSIC_KBPS"      # gdconvert --music-kbps: the rate of streamed files, for games whose music fills the card
MUSIC_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128)      # the MPEG-1 Layer III rates that make sense at 44.1 kHz
MONO_BELOW = 64                    # stereo at a lower rate than this sounds worse than mono


def music_kbps():
    v = os.environ.get(KBPS_ENV) or ""
    return int(v) if v.isdigit() and int(v) in MUSIC_KBPS else KBPS


def probe(path):
    """(duration_s, channels, sample_rate) via ffprobe, or (None, None, None)."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=channels,sample_rate",
                            "-of", "json", path], capture_output=True, text=True, timeout=60)
        d = json.loads(r.stdout or "{}")
        dur = float(d.get("format", {}).get("duration", "nan"))
        st = (d.get("streams") or [{}])[0]
        return (None if math.isnan(dur) else dur), int(st.get("channels", 1)), int(st.get("sample_rate", 0) or 0) or None
    except Exception:                                             # noqa: BLE001
        return None, None, None


def channels_differ(path, thresh_db=-30.0):
    """True when L-R energy relative to the signal is above thresh_db (keep stereo)."""
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-t", "30", "-ac", "2", "-ar", "11025", "-f", "s16le", "-"],
                           capture_output=True, timeout=120)
    except Exception:                                             # noqa: BLE001
        return False
    a = array.array("h")
    a.frombytes(r.stdout[: len(r.stdout) // 4 * 4])
    sig = dif = 0.0
    for i in range(0, len(a) - 1, 2):
        l, rr = a[i], a[i + 1]
        sig += (l * l + rr * rr) * 0.5
        dif += (l - rr) * (l - rr) * 0.25
    if sig <= 0:
        return False
    return 10 * math.log10(max(dif, 1e-9) / sig) > thresh_db


PCM_RATE = 22050                   # the low rate: what every sidecar had until 12-28, and what lower sources still get
HI_RATE = 44100                    # the mixer's own rate
SFX_ENV = "GDPSP_SFX_RATE"         # gdconvert --sfx-rate: 22050 (least memory), 44100 (as many as fit PCM_CAP), else auto
STEREO_S = 1.0                     # auto: stereo sounds up to this long get the source's rate too (they cost and load twice as much)
STEREO_ROOM = 1024 * 1024          # auto: ... while the total stays within this of what 22050 Hz stereo frames would take
# total .pcm sidecar bytes; over it, largest first fall back to the mp3. As much as the player keeps decoded at most
# (pcore_audio.c pcm_budget_kb). A dropped one is expensive: a 2.5 s sound takes 48 ms from its .pcm and 275 ms from its mp3
# on a real PSP (E1000, 2026-12-26); PPSSPP shows 2 and 12.
PCM_CAP = 12 * 1024 * 1024


def mp3_path(out_base):
    """gd/x.ogg -> gd/x.ogg.mp3; an .mp3 source keeps its name (gd/x.mp3)."""
    return out_base if out_base.lower().endswith(".mp3") else out_base + ".mp3"


def pcm_path(mp3):
    """pcore_audio reads <mp3 minus '.mp3'>.pcm."""
    return mp3[:-4] + ".pcm"


def pcm_header(frames, rate=PCM_RATE, stereo=True):
    """Header of pcore's read_pcm_file: magic, rate, channels, frames, u32 LE. PCM1 data is 16-bit stereo frames, PCMM data
    packed mono samples (a player from before 12-28 does not know PCMM and decodes the mp3 instead)."""
    return struct.pack("<4sIII", b"PCM1" if stereo else b"PCMM", rate, 2 if stereo else 1, frames)


def sfx_rate():
    v = os.environ.get(SFX_ENV) or ""
    return int(v) if v in ("22050", "44100") else None


def source_rate(rate):
    """The sidecar rate that keeps what the source has: its own rate between the two limits."""
    return min(max(int(rate or PCM_RATE), PCM_RATE), HI_RATE)


def plan_pcm(snds, mode=None, cap=PCM_CAP):
    """snds: {key: (seconds, source rate, stereo)}, mode: sfx_rate(). Returns {key: sidecar rate, 0 = no sidecar}.
    auto: a mono sound gets its source's rate (packed at 44100 Hz it takes what 22050 Hz stereo frames took); stereo ones up
    to STEREO_S as well, shortest first, while all stay within STEREO_ROOM of that old size. Over the cap the largest go to
    22050 Hz first, then lose their sidecar (the sound decodes from the mp3: slow on a PSP)."""
    def size(k, rate):
        s, _, st = snds[k]
        return int(s * rate) * (4 if st else 2)
    out = {k: PCM_RATE if mode == PCM_RATE or st else source_rate(r) for k, (s, r, st) in snds.items()}
    total = sum(size(k, r) for k, r in out.items())
    if mode != PCM_RATE:
        room = cap if mode else min(cap, sum(int(s * PCM_RATE) * 4 for s, _, _ in snds.values()) + STEREO_ROOM)
        for k in sorted((k for k in snds if snds[k][2]), key=lambda k: (snds[k][0], k)):
            hi = source_rate(snds[k][1])
            more = size(k, hi) - size(k, out[k])
            if total + more > room or not mode and snds[k][0] > STEREO_S:
                break
            out[k] = hi
            total += more
    for low in (PCM_RATE, 0):
        for k in sorted(out, key=lambda k: (-size(k, out[k]), k)):
            if total <= cap:
                return out
            if out[k] > low:
                total -= size(k, out[k]) - size(k, low)
                out[k] = low
    return out


def _trim(cut_samples):
    return ["-af", "atrim=end_sample=%d" % cut_samples] if cut_samples else []


_SPF = {3: 1152, 2: 576, 0: 576}          # MPEG version bits (3 = 1, 2 = 2, 0 = 2.5) -> samples per Layer III frame


def _crc16(b):
    """CRC-16 (poly 0x8005 reflected, init 0) as LAME's tag CRC."""
    c = 0
    for x in b:
        c ^= x
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return c


def lame_tag(data):
    """(tag_offset, frame_offset, frames, spf, delay, padding) of the LAME/Lavc tag in the Info/Xing frame, or None."""
    p = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        n = (data[6] & 0x7F) << 21 | (data[7] & 0x7F) << 14 | (data[8] & 0x7F) << 7 | (data[9] & 0x7F)
        p = 10 + n + (10 if data[5] & 0x10 else 0)
    while p + 4 <= len(data) and not (data[p] == 0xFF and data[p + 1] & 0xE0 == 0xE0):
        p += 1
    if p + 200 > len(data):
        return None
    spf = _SPF.get((data[p + 1] >> 3) & 3)
    for i in range(4, 64):
        if data[p + i:p + i + 4] in (b"Xing", b"Info"):
            flags = struct.unpack(">I", data[p + i + 4:p + i + 8])[0]
            if not flags & 1:
                return None
            frames = struct.unpack(">I", data[p + i + 8:p + i + 12])[0]
            lt = p + i + 8 + 4 + (4 if flags & 2 else 0) + (100 if flags & 4 else 0) + (4 if flags & 8 else 0)
            if lt + 36 > len(data) or not data[lt:lt + 4].isalpha():
                return None
            d = data[lt + 21:lt + 24]
            return lt, p, frames, spf, d[0] << 4 | d[1] >> 4, (d[1] & 0x0F) << 8 | d[2]
    return None


def fix_padding(path, samples):
    """ffmpeg's libmp3lame tag over-counts the sound by a few dozen samples (9.3 s -> +29: a short silence at every
    gapless loop point). Rewrites the tag's padding so frames * spf - delay - padding = samples (the source's length at
    the encoded rate) when the tag's CRC checks out. True when the file was changed."""
    with open(path, "rb") as f:
        data = bytearray(f.read())
    t = lame_tag(data)
    if not t or samples <= 0:
        return False
    lt, fr0, frames, spf, delay, pad = t
    want = frames * spf - delay - samples
    if want == pad or not 0 <= want <= 4095:
        return False
    if _crc16(data[fr0:lt + 34]) != struct.unpack(">H", data[lt + 34:lt + 36])[0]:
        return False
    data[lt + 22] = (data[lt + 22] & 0xF0) | (want >> 8)
    data[lt + 23] = want & 0xFF
    data[lt + 34:lt + 36] = struct.pack(">H", _crc16(data[fr0:lt + 34]))
    with open(path, "wb") as f:
        f.write(data)
    return True


def count_samples(src, rate, cut_samples=None):
    """Sample frames of src resampled to rate (what the encoder was given)."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", src, "-vn"] + _trim(cut_samples) +
                       ["-ar", str(rate), "-ac", "1", "-f", "s16le", "-"], capture_output=True, timeout=600)
    return len(r.stdout) // 2 if r.returncode == 0 else 0


def write_pcm(src, mp3, rate, stereo, cut_samples=None):
    """The .pcm sidecar of mp3, from the source file. Returns (path or None for an empty sound, bytes)."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", src, "-vn"] + _trim(cut_samples) +
                       ["-ar", str(rate), "-ac", "2" if stereo else "1", "-f", "s16le", "-acodec", "pcm_s16le", "-"],
                       check=True, capture_output=True, timeout=600)
    bpf = 4 if stereo else 2
    frames = len(r.stdout) // bpf
    if frames == 0:
        return None, 0
    pp = pcm_path(mp3)
    with open(pp, "wb") as f:
        f.write(pcm_header(frames, rate, stereo))
        f.write(r.stdout[:frames * bpf])
    return pp, os.path.getsize(pp)


def convert(src, out_base, music, keep_stereo=None, channels=None, cut_samples=None, pcm_rate=PCM_RATE):
    """Write out_base(.mp3) and, for SFX (music=False), the .pcm sidecar (pcm_rate 0: none).
    cut_samples: keep only the first N source samples (a WAV loop that ends before the file does).
    Returns (mp3_path, pcm_path or None, mp3 bytes, pcm bytes)."""
    os.makedirs(os.path.dirname(out_base) or ".", exist_ok=True)
    out = mp3_path(out_base)
    kbps = music_kbps() if music else KBPS
    ac = ["-ac", "1"] if kbps < MONO_BELOW else ["-ac", "2"] if (channels or 0) > 2 else []
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", src, "-vn"] + _trim(cut_samples) + ac + \
          ["-ar", "44100", "-codec:a", "libmp3lame", "-b:a", "%dk" % kbps, "-f", "mp3", out]
    subprocess.run(cmd, check=True, capture_output=True, timeout=600)
    fix_padding(out, count_samples(src, 44100, cut_samples))      # gapless loops (pcore_audio GAPLESS, Godot minimp3)
    pp, n = None, 0
    if not music and pcm_rate:
        st = channels_differ(src) if keep_stereo is None else keep_stereo
        pp, n = write_pcm(src, out, pcm_rate, st, cut_samples)
    return out, pp, os.path.getsize(out), n


def loop_info(imp_cfg, ext, g3, rate=None):
    """(loop, loop_offset_s, cut_samples) from the .import params. WAV loop_begin/loop_end are in source samples;
    a WAV loop that ends before the file does is cut there (cut_samples = loop_end; pcm/mp3 hold only up to it)."""
    p = imp_cfg.get("params", {})
    if ext == ".wav":
        mode = p.get("edit/loop_mode")
        if mode is None:                # G3 (<3.4 has only edit/loop)
            return bool(p.get("edit/loop", False)), 0.0, None
        if mode in (2, 3, 4):           # forward, ping-pong, backward (0 = detect from file, 1 = off)
            beg = p.get("edit/loop_begin", 0) or 0
            end = p.get("edit/loop_end", -1)
            end = end if isinstance(end, int) and end > max(beg, 0) else None
            return True, (float(beg) / rate if rate and beg > 0 else 0.0), end
        return False, 0.0, None
    lp = p.get("loop")
    if lp is None:
        lp = g3                         # G3 ogg/mp3 loop by default, G4 not
    return bool(lp), float(p.get("loop_offset", 0.0) or 0.0), None
