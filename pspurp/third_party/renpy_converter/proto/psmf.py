"""PSMF writer for the PSPURP Ren'Py converter. MIT.

Wraps an H.264 (Annex B, Main profile, no B-frames) elementary stream into a PSMF file that sceMpeg plays on a
real PSP and in PPSSPP. The layout follows Sony's composer (documented by PSP homebrew authors from retail files):

  header (0x800 bytes): "PSMF" "0014", stream offset, stream size, timestamps, one AVC stream entry whose last two
  bytes are the picture size in macroblocks.
  stream: MPEG-2 program stream in 2048-byte packs. Each GOP opens a fresh pack holding a system header and a
  private-stream-2 (0xBF) index of the GOP's access-unit sizes; hardware sceMpeg refuses a stream without it.
  One video PES (0xE0) per pack; the first AU of a GOP carries PTS+DTS+P-STD, every 16th AU PTS+DTS, the rest
  continue the PES payload. Each AU starts with an access unit delimiter (then SPS/PPS before keyframes).
  Hardware also needs Main profile (Baseline fails the first decode on a PSP-1000) and sizes that are multiples
  of 16 up to 480x272.
"""
import os, struct

PACK = 2048
HEADER = 0x800
PTS_BASE = 90000
MUX_RATE = 25000          # 50-byte units (1.25 MB/s), what Sony's files declare
PSTD_VIDEO = 0x0FB
PACK_TICKS = 147
SCR_LEAD = 45000
STAMP_EVERY = 16
AUD = b'\0\0\0\x01\x09\x50'


def split_nals(es):
    """Annex B byte stream -> list of NAL payloads (without start codes)."""
    out = []; i = 0; n = len(es); starts = []
    while True:
        j = es.find(b'\0\0\x01', i)
        if j < 0: break
        starts.append(j + 3); i = j + 3
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else n
        while e > s and es[e - 1] == 0: e -= 1          # trailing zero (4-byte start code of the next NAL)
        if e > s: out.append(es[s:e])
    return out


def access_units(es):
    """-> list of (bytes, keyframe) access units: AUD first, SEI dropped, SPS/PPS kept before IDR pictures."""
    aus = []; cur = []; have_slice = False
    def flush():
        if not cur: return
        key = any((x[0] & 0x1F) == 5 for x in cur)
        aud = [x for x in cur if (x[0] & 0x1F) == 9]
        # parameter sets only in the first AU: the hardware decoder hung on the first picture after an in-band
        # repeat of SPS/PPS (x264 repeat-headers) inside one stream
        rest = [x for x in cur if (x[0] & 0x1F) not in (9, 6) and (not aus or (x[0] & 0x1F) not in (7, 8))]
        body = (b'\0\0\0\x01' + aud[0]) if aud else AUD
        body += b''.join(b'\0\0\0\x01' + x for x in rest)
        aus.append((body, key))
    for nal in split_nals(es):
        t = nal[0] & 0x1F
        if t == 9 or (t in (7, 8) and have_slice) or (t in (1, 5) and have_slice and len(nal) > 1 and nal[1] & 0x80):
            # new AU: a delimiter, parameter sets after a picture, or a slice with first_mb_in_slice == 0
            if t == 9 or t in (7, 8) or (nal[1] & 0x80):
                flush(); cur = []; have_slice = False
        cur.append(nal)
        if t in (1, 5): have_slice = True
    flush()
    return [a for a in aus if any(b'\0\0\0\x01' + bytes([c]) in a[0] for c in (0x65, 0x41, 0x25, 0x21, 0x45, 0x01, 0x05))] or aus


def ts_bytes(prefix, ts):
    return bytes([prefix | ((ts >> 29) & 0x0E), (ts >> 22) & 0xFF, ((ts >> 14) & 0xFE) | 1, (ts >> 7) & 0xFF, ((ts << 1) & 0xFE) | 1])


def ts48(ts):
    return struct.pack('>HI', (ts >> 32) & 0xFFFF, ts & 0xFFFFFFFF)


class _Mux:
    def __init__(self):
        self.out = bytearray(HEADER); self.pack_start = None; self.pes_start = None
        self.scr = 0; self.floor = 0; self.packs = 0

    def left(self):
        return self.pack_start + PACK - len(self.out) if self.pack_start is not None else 0

    def pes_len(self):
        if self.pes_start is None: return
        n = len(self.out) - self.pes_start - 6
        self.out[self.pes_start + 4:self.pes_start + 6] = struct.pack('>H', n)

    def pack_header(self, scr):
        r = MUX_RATE
        self.out += bytes([0, 0, 1, 0xBA, 0x44 | (((scr >> 30) & 7) << 3) | ((scr >> 28) & 3), (scr >> 20) & 0xFF,
                           0x04 | (((scr >> 15) & 0x1F) << 3) | ((scr >> 13) & 3), (scr >> 5) & 0xFF, 0x04 | ((scr & 0x1F) << 3),
                           0x01, (r >> 14) & 0xFF, (r >> 6) & 0xFF, ((r & 0x3F) << 2) | 3, 0xF8])

    def close(self):
        if self.pack_start is None: return
        left = self.left()
        if left >= 6:
            self.out += b'\0\0\x01\xBE' + struct.pack('>H', left - 6) + b'\xFF' * (left - 6)
        elif left:
            if self.pes_start is None: raise ValueError('psmf: pack tail too small to pad')
            h = self.pes_start; pay = h + 9 + self.out[h + 8]
            self.out[pay:pay] = b'\xFF' * left; self.out[h + 8] += left
            self.pes_len()
        self.pack_start = self.pes_start = None

    def open(self):
        nxt = self.scr + PACK_TICKS + (self.packs & 1) if self.packs else self.floor
        self.scr = max(nxt, self.floor); self.packs += 1
        self.pack_start = len(self.out); self.pack_header(self.scr)

    def gop(self, sizes, dts):
        self.close()
        self.floor = dts - SCR_LEAD if dts > SCR_LEAD else 0
        self.open()
        r = MUX_RATE
        self.out += bytes([0, 0, 1, 0xBB, 0, 12, 0x80 | (r >> 15), (r >> 7) & 0xFF, ((r & 0x7F) << 1) | 1, 0x80, 0xF0, 0x7F,
                           0xB9, 0xE0 | (PSTD_VIDEO >> 8), PSTD_VIDEO & 0xFF, 0xBD, 0xE0, 0x08])
        n = len(sizes)
        self.au_ends = len(self.out) + 8; self.gop_pack = self.packs
        self.out += b'\0\0\x01\xBF' + struct.pack('>H', 18 + 4 * n) + b'\x01\xE0' + b'\0' * 12 + struct.pack('>HH', 2 + 4 * n, n)
        for i, s in enumerate(sizes):
            self.out += bytes([0, (0x80 if i + 1 < n else 0) | ((s >> 16) & 0x7F)]) + struct.pack('>H', s & 0xFFFF)

    def unit(self, au, pts, dts, stamp):
        """stamp: 0 none, 1 PTS+DTS, 2 PTS+DTS+P-STD"""
        if stamp and self.pes_start is not None: self.close()
        done = 0
        while done < len(au):
            if self.pack_start is None: self.open()
            if self.pes_start is None:
                extra = (0, 10, 13)[stamp]
                if self.left() <= 9 + extra:
                    self.close(); continue
                self.pes_start = len(self.out)
                self.out += b'\0\0\x01\xE0\0\0\x81' + bytes([(0, 0xC0, 0xC1)[stamp], extra])
                if stamp:
                    self.out += ts_bytes(0x31, pts) + ts_bytes(0x11, dts)
                if stamp == 2: self.out += bytes([0x1E]) + struct.pack('>H', 0x6000 | PSTD_VIDEO)
                stamp = 0
            take = min(len(au) - done, self.left())
            self.out += au[done:done + take]; done += take
            self.pes_len()
            if not self.left(): self.close()


def build(es, width, height, fps_num, fps_den, split=None):
    """H.264 Annex B elementary stream -> PSMF bytes. Returns (data, frames, ticks per frame)."""
    if width % 16 or height % 16 or width > 480 or height > 272: raise ValueError('psmf: size must be multiples of 16, <= 480x272')
    aus = access_units(es)
    if not aus or not aus[0][1]: raise ValueError('psmf: stream does not start with a keyframe')
    ticks = int(round(90000 * fps_den / fps_num)) if fps_num else 3003
    ticks = min(9000, max(1500, ticks))
    split = split or int(os.environ.get('PSMF_SPLIT', 60))
    m = _Mux()
    i = 0
    while i < len(aus):
        n = 1
        while i + n < len(aus) and not aus[i + n][1] and n < split: n += 1
        sizes = [len(a[0]) for a in aus[i:i + n]]
        pts0 = PTS_BASE + i * ticks
        m.gop(sizes, pts0 - ticks)
        for k in range(n):
            pts = PTS_BASE + (i + k) * ticks
            m.unit(aus[i + k][0], pts, pts - ticks, 2 if k == 0 else 1 if k % STAMP_EVERY == 0 else 0)
            if k < 4:
                rel = m.packs - m.gop_pack
                m.out[m.au_ends + 2 * k:m.au_ends + 2 * k + 2] = struct.pack('>H', rel)
        i += n
    m.close()
    stream = len(m.out) - HEADER
    last = PTS_BASE + len(aus) * ticks
    h = bytearray(HEADER)
    h[0:16] = b'PSMF0014' + struct.pack('>II', HEADER, stream)
    h[0x50:0x54] = struct.pack('>I', 0x92 - 0x54)
    h[0x54:0x5A] = ts48(PTS_BASE); h[0x5A:0x60] = ts48(last)
    h[0x60:0x68] = struct.pack('>II', MUX_RATE, 90000)
    h[0x68:0x6A] = b'\x01\x01'
    h[0x6C:0x6E] = struct.pack('>H', 0x92 - 0x6E)
    h[0x6E:0x74] = ts48(PTS_BASE); h[0x74:0x7A] = ts48(last)
    h[0x7A:0x7C] = struct.pack('>H', 1)
    h[0x7C:0x80] = struct.pack('>I', 0x92 - 0x80)
    h[0x80:0x82] = struct.pack('>H', 1)
    h[0x82:0x90] = bytes([0xE0, 0]) + struct.pack('>HII', 0x2000 | PSTD_VIDEO, 0, 0) + bytes([width // 16, height // 16])
    assert len(h) == HEADER
    m.out[:HEADER] = h
    return bytes(m.out), len(aus), ticks


X264 = ['-c:v', 'libx264', '-profile:v', 'main', '-level', '3.0', '-pix_fmt', 'yuv420p', '-bf', '0', '-refs', '2',
        '-x264-params', 'aud=1:repeat-headers=1:scenecut=0:weightp=0']


def encode(ffmpeg_input_args, width, height, fps, kbps, vf_pre='', ffmpeg='ffmpeg', max_seconds=None):
    """runs ffmpeg -> PSMF bytes. ffmpeg_input_args: e.g. ['-i', path]. Returns (data, frames, ticks)."""
    import subprocess
    vf = (vf_pre + ',' if vf_pre else '') + f'scale={width}:{height}:flags=lanczos,fps={fps}'
    cmd = [ffmpeg, '-v', 'error', '-nostdin'] + ffmpeg_input_args + ['-an', '-vf', vf] + X264 + \
          ['-b:v', f'{kbps}k', '-maxrate', f'{kbps * 2}k', '-bufsize', f'{kbps * 2}k', '-g', os.environ.get('PSMF_GOP', '100000')]
    if max_seconds: cmd += ['-t', str(max_seconds)]
    cmd += ['-f', 'h264', '-']
    r = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
    if r.returncode or not r.stdout: raise RuntimeError('ffmpeg h264: ' + r.stderr.decode('utf-8', 'replace')[-300:])
    num, den = (int(fps * 1000), 1000) if fps != int(fps) else (int(fps), 1)
    return build(r.stdout, width, height, num, den)
