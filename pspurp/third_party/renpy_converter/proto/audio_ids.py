"""Names of the converted sounds, the same in every conversion ("aud/1f3a9c07.mp3": saves keep them), and the old numbers.
Until 2026-12-29 a sound was called after its file number ("aud/0123.mp3"), which moved whenever a sound was added. For saves from
such a build, --old-pak <its data.pak> writes audold.txt into the new pak: the build (the length of its script.bin, which its saves
hold too), then a line per sound, number and new name. A pak made with that file passes it on to the next conversion.
Which new sound an old one is, is told by its bytes; converted with other settings, by its wave (wave, alike). Neither: no line, so the
save is silent there and never plays another sound. An old pak may be a short note without the sounds, if it has audsum.txt (SUMS); with
audwav.bin (WAVES, made by waves()) also sounds converted with other settings are found from the note."""
import collections, concurrent.futures, difflib, hashlib, math, os, pathlib, re, shutil, struct, subprocess, tempfile
import numpy as np
OLD = 'audold.txt'
SUMS = 'audsum.txt'         # in a note: a line per numbered sound, "aud/0123.mp3 <sha1 of all its bytes>"
WAVES = 'audwav.bin'        # in a note: a short print of every numbered sound's wave (waves, prints_of)
MAX_BUILDS = 8
NUMBERED = re.compile(r'aud/(\d{4,5})\.(mp3|pcm)$')
RATES = {3: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0), 2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)}      # kbit/s, MPEG 1 / 2 layer 3
_taken = {}

def reset(): _taken.clear()
def name(f):
    """a sound's file name, from what it is made of: kind, source and range"""
    key = repr((f['kind'], f['src'], f.get('ss'), f.get('to'))); h = hashlib.sha1(key.encode('utf-8', 'surrogatepass')).hexdigest()
    ext = 'pcm' if f['kind'] == 'pcm' else 'mp3'
    n = next(n for n in ('aud/%s.%s' % (h[:k], ext) for k in range(8, 41)) if _taken.setdefault(n, key) == key)
    return n

class Pak:
    def __init__(self, path):
        self.f = open(path, 'rb'); h = self.f.read(12)
        if h[:4] not in (b'RPK1', b'RPK2'): raise ValueError('not a data.pak')
        n, size = struct.unpack_from('<II', h, 4); self.f.seek(16 if h[:4] == b'RPK2' else 12); b = self.f.read(size); p = 0; self.ents = {}
        for _ in range(n):
            k, = struct.unpack_from('<H', b, p); self.ents[b[p + 2:p + 2 + k].decode()] = struct.unpack_from('<II', b, p + 2 + k); p += 10 + k
    def read(self, n, most=-1):
        o, s = self.ents[n]; self.f.seek(o); return self.f.read(s if most < 0 else min(s, most))
    def close(self): self.f.close()

def length(ext, head, size):
    """a number that is the same for the same sound at another bit rate, sample rate or channel count: an mp3's length in 0.1 s;
    of a pcm's size only the part that doubling (stereo, 44.1 kHz) leaves alone"""
    if ext == 'pcm': return ext, round(math.log2(size) % 1 * 500) % 500 if size else -1
    i = 0
    if head[:3] == b'ID3' and len(head) > 10: i = 10 + (head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9])
    while i + 3 < len(head) and not (head[i] == 255 and head[i + 1] & 0xE0 == 0xE0): i += 1
    if i + 3 >= len(head): return ext, -1
    rate = RATES[3 if head[i + 1] >> 3 & 3 == 3 else 2][head[i + 2] >> 4]
    return ext, round((size - i) * .08 / rate) if rate else -1

def match(old, new):
    """old, new: [(name, length)] in script order -> {old name: new name}, a first guess by order and length: a new conversion adds and
    drops sounds, the others keep their order. Not sure: a dropped sound's neighbour can be as long"""
    r = {}
    for op, a, b, c, d in difflib.SequenceMatcher(None, [x[1] for x in old], [x[1] for x in new], autojunk=False).get_opcodes():
        if op == 'equal' or op == 'replace' and b - a == d - c:
            for (n, x), (m, y) in zip(old[a:b], new[c:d]):
                if near(x, y): r[n] = m
    return r

def near(x, y):
    """could two lengths be the same sound's? (1: rounded the other way)"""
    if x[0] != y[0] or x[1] < 0 or y[1] < 0: return False
    d = abs(x[1] - y[1]); return min(d, 500 - d) <= 1 if x[0] == 'pcm' else d <= 1

# ---------------------------------------------------------------- the same sound, converted with other settings?
SURE = .95                  # correlation of the two waves: the same sound at another bit rate over .97, two takes of one track up to .91
SHAPES = ((22050, 1), (22050, 2), (11025, 1), (44100, 2), (44100, 1))       # an effect's (rate, channels)
MOST_TRIED = 200            # sounds of the same length compared with one old sound
KEPT = 40_000_000           # decoded samples kept (160 MB)

def shape(fmt): return {0: 22050, 1: 11025, 2: 44100}[fmt & 3], 2 if fmt & 4 else 1       # (convert.FMT_*)
def mp3_wave(b):
    r = subprocess.run(['ffmpeg', '-v', 'quiet', '-f', 'mp3', '-i', '-', '-ac', '1', '-ar', '8000', '-f', 's16le', '-'], input=b, stdout=subprocess.PIPE).stdout
    return np.frombuffer(r[:len(r) & ~1], '<i2').astype(np.float32)
def pcm_wave(b, ch): x = np.frombuffer(b[:len(b) // (2 * ch) * 2 * ch], '<i2').astype(np.float32); return x.reshape(-1, ch).mean(1) if len(x) else x
def slower(x, k):
    """every k-th sample of x, without what is above the new rate"""
    n = len(x) // k; return x if k == 1 or not n else np.fft.irfft(np.fft.rfft(x[:n * k])[:n // 2 + 1], n) / k

def profile(x):
    """how loud x is over 32 parts of its time, as a vector of length 1"""
    m = len(x) // 32; p = np.sqrt((x[:32 * m].reshape(32, m) ** 2).mean(1)); return p / (np.linalg.norm(p) or 1)

def alike(a, b, lag):
    """how much two waves are the same (1: but for the loudness), b up to lag samples earlier or later"""
    if min(len(a), len(b)) < 256 or abs(len(a) - len(b)) > max(2 * lag, max(len(a), len(b)) // 100): return 0.0
    a = a - a.mean(); b = b - b.mean(); e = math.sqrt(float(np.dot(a, a)) * float(np.dot(b, b)))
    if e <= 0: return 0.0
    x, y = profile(a), profile(b)
    if np.linalg.norm(x - y) > .5: return 0.0               # (loud at other times: another sound, without the slow comparison)
    n = 1 << (max(len(a), len(b)) + lag).bit_length(); c = np.fft.irfft(np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n)), n)
    return float(max(c[:lag + 1].max(), c[-lag:].max())) / e

def same_pcm(old, new, fmt):
    rate, ch = shape(fmt); y = pcm_wave(new, ch); best = 0.0
    for r, c in SHAPES:                     # an old pak does not tell an effect's rate and channels: only the right ones give the same wave
        x = pcm_wave(old, c)
        if not len(x) or not len(y) or abs(len(x) / r - len(y) / rate) > .03 + .01 * len(y) / rate: continue
        low = min(r, rate); best = max(best, alike(slower(x, r // low), slower(y, rate // low), low // 50))
    return best

# ---------------------------------------------------------------- a wave's print, for a note without the sounds
# Every sample has a number (from FIRST on: a wave compared with it may begin earlier), and the number says to which of PARTS sums it is
# added and with which sign (_places: a file format, the same in every version; scattered, or a steady beat would fill a few sums only). Two
# such prints correlate as the whole waves do, give or take (1 - r * r) / sqrt(PARTS): .91 (the most alike of two different takes) reaches
# SURE at 5 times that error only.
PARTS = 512
PRINT = 4 + 32 + PARTS      # samples, loudness over time (profile), sums
SURE_PRINT = .965           # for a print: SURE and three times its error there, so that a note is never surer than the whole build
FIRST = 480                 # a wave's first sample is this number; no lag is longer
EFFECT_RATE = 11025         # of an effect's prints, one for each of SHAPES

def _places(first, n):
    """for the numbers first, first + 1 ...: which sum, and the sign"""
    i = np.arange(first + 1, first + n + 1, dtype=np.uint64) * np.uint64(0x9E3779B97F4A7C15); i ^= i >> np.uint64(32); i *= np.uint64(0xD6E8FEB86659FD93)
    return (i >> np.uint64(54) & np.uint64(PARTS - 1)).astype(np.intp), np.where(i >> np.uint64(63), np.float32(1), np.float32(-1))
def _sums(x, first=FIRST):
    at, sign = _places(first, len(x)); return np.bincount(at, x * sign, PARTS).astype(np.float32)

def print_of(x):
    """a wave's print; all 0: too short or silent, like nothing"""
    x = x - x.mean() if len(x) >= 256 else x; s = _sums(x) if len(x) >= 256 else np.zeros(PARTS); top = float(np.abs(s).max())
    if not top > 0: return bytes(PRINT)
    return struct.pack('<I', len(x)) + np.rint(profile(x) * 255).astype(np.uint8).tobytes() + np.rint(s / top * 127).astype(np.int8).tobytes()

def alike_print(p, y, lag):
    """alike(x, y, lag) for a wave x of which only the print is there"""
    n, = struct.unpack_from('<I', p); s = np.frombuffer(p, np.int8, PARTS, 36).astype(np.float32)
    if min(n, len(y)) < 256 or abs(n - len(y)) > max(2 * lag, max(n, len(y)) // 100): return 0.0
    y = y - y.mean(); loud = np.frombuffer(p, np.uint8, 32, 4).astype(np.float32)
    if not np.any(y) or not np.any(s) or np.linalg.norm(loud / (np.linalg.norm(loud) or 1) - profile(y)) > .5: return 0.0
    # where y fits best: against the sums spread out again
    at, sign = _places(FIRST, n); w = s[at] * sign; k = 1 << (max(n, len(y)) + lag).bit_length(); c = np.fft.irfft(np.fft.rfft(y, k) * np.conj(np.fft.rfft(w, k)), k)
    c = np.concatenate([c[-lag:], c[:lag + 1]]); best = 0.0
    for d in (int(i) - lag for i in np.argsort(c)[-5:]):        # y has d samples more in front
        t = _sums(y, FIRST - d); e = float(np.linalg.norm(t)) * float(np.linalg.norm(s))
        if e > 0: best = max(best, float(np.dot(t, s)) / e)
    return best

def prints_of(ext, b):
    """a sound's prints, one after the other: an mp3's one, an effect's one per way it could have been made (its pak does not tell)"""
    if ext != 'pcm': return print_of(mp3_wave(b))
    return b''.join(print_of(slower(pcm_wave(b, c), r // EFFECT_RATE)) for r, c in SHAPES)

def same_print(ps, ext, new, fmt=0):
    """new: the wave of an mp3, the bytes of an effect"""
    if ext != 'pcm': return alike_print(ps, new, 480)
    rate, ch = shape(fmt); y = slower(pcm_wave(new, ch), rate // EFFECT_RATE)
    return max([alike_print(ps[i:i + PRINT], y, EFFECT_RATE // 50) for i in range(0, len(ps), PRINT)
                if abs(struct.unpack_from('<I', ps, i)[0] - len(y)) <= .03 * EFFECT_RATE + .01 * len(y)], default=0.0) if len(y) else 0.0

def waves(path):
    """a data.pak -> audwav.bin for its note: per numbered sound the length of its name (1 byte), the name, the number of prints (1), the prints"""
    p = Pak(path)
    try:
        names = sorted(n for n in p.ents if NUMBERED.match(n)); r = []; step = 4 * (os.cpu_count() or 2)
        with concurrent.futures.ThreadPoolExecutor(max(1, os.cpu_count() or 2)) as ex:
            for i in range(0, len(names), step):        # (not every sound in memory at once)
                part = names[i:i + step]
                for n, x in zip(part, ex.map(lambda nb: prints_of(nb[0][-3:], nb[1]), [(n, p.read(n)) for n in part])): r.append((n, x))
        if any(n[-3:] == 'mp3' for n, _ in r) and not any(any(x) for n, x in r if n[-3:] == 'mp3'): raise ValueError('ffmpeg reads none of the sounds')
        return b''.join(bytes([len(n)]) + n.encode() + bytes([len(x) // PRINT]) + x for n, x in r)
    finally: p.close()

def read_waves(b):
    """-> {name: its prints}; what is cut or strange is left out"""
    r = {}; p = 0
    while p < len(b):
        k = b[p]; n = b[p + 1:p + 1 + k].decode('ascii', 'replace'); p += 1 + k
        if p >= len(b): break
        x = b[p + 1:p + 1 + b[p] * PRINT]
        if not NUMBERED.match(n) or len(x) != b[p] * PRINT: break
        r[n] = x; p += 1 + len(x)
    return r

# ---------------------------------------------------------------- earlier builds
Old = collections.namedtuple('Old', 'path build sounds told')     # sounds: [(name, length, sha1 or None)], told: {build: [(number, name)]}

def read_old(path):
    """an earlier data.pak -> its build, its numbered sounds and what its own audold.txt says"""
    p = Pak(path)
    try:
        nums = [n for _, n in sorted((int(m.group(1)), n) for n in p.ents for m in [NUMBERED.match(n)] if m)]; told = {}
        for block in (p.read(OLD).decode() if OLD in p.ents else '').split('@')[1:]:
            head, *rows = block.split('\n'); told[int(head)] = [tuple(x) for x in (r.split(' ') for r in rows if r) if len(x) == 2]
        if SUMS in p.ents: sums = dict(x for x in (r.split() for r in p.read(SUMS).decode().splitlines()) if len(x) == 2)
        else:
            # only sounds that are there as a whole (a cut file; a note without audsum.txt, whose sizes reach into the next sound)
            end = {}; last = p.f.seek(0, 2)
            for o in sorted({o for o, _ in p.ents.values()}, reverse=True): end[o] = last; last = o
            sums = {n: hashlib.sha1(p.read(n)).hexdigest() for n in nums if sum(p.ents[n]) <= end[p.ents[n][0]]}
        return Old(pathlib.Path(path), p.ents['script.bin'][1], [(n, length(n[-3:], p.read(n, 8192), p.ents[n][1]), sums.get(n)) for n in nums], told)
    finally: p.close()

def save_from(olds, out):
    """an old pak in the output folder, which is emptied now: moved to a temp folder until the end"""
    import atexit
    for i, o in enumerate(olds):
        if out.resolve() in o.path.resolve().parents and o.path.exists():
            d = pathlib.Path(tempfile.mkdtemp(prefix='old-pak-')); atexit.register(shutil.rmtree, d, True)
            to = pathlib.Path(shutil.move(str(o.path.resolve()), str(d / 'data.pak')))
            olds[:] = [x._replace(path=to) if x.path.resolve() == o.path.resolve() else x for x in olds]

def find(o, new):
    """an Old, new: [(name, length, sha1, path, fmt)] in script order -> {old name: new name}, only what is sure"""
    guess = match([x[:2] for x in o.sounds], [x[:2] for x in new]); at = {x[0]: i for i, x in enumerate(new)}
    group = collections.defaultdict(list); r = {}; count = collections.Counter(); rest = []
    for i, x in enumerate(new): group[x[2], x[1][0]].append(i)
    for n, ln, sha in o.sounds:             # the same bytes; several such: the one in the same place, else in turn
        g = group.get((sha, ln[0])) if sha else None
        if not g: rest.append((n, ln, sha)); continue
        k = count[sha]; count[sha] += 1
        r[n] = guess[n] if at.get(guess.get(n)) in g else new[g[min(k, len(g) - 1)]][0]
    rest = [x for x in rest if x[2] and x[1][1] >= 0]
    if not rest: return r
    try: p = Pak(o.path)
    except (OSError, ValueError, struct.error): return r
    data = {}; place = {n: i for i, (n, _, _) in enumerate(o.sounds)}
    def old_bytes(n, sha):
        """(None: a note, which has only the sum, or another file by now)"""
        if n not in p.ents: return None
        b = os.pread(p.f.fileno(), p.ents[n][1], p.ents[n][0]) if hasattr(os, 'pread') else data[n]
        return b if hashlib.sha1(b).hexdigest() == sha else None
    known = {}; prints = {}
    def wave(path):
        w = known.get(path)
        if w is None:
            w = mp3_wave(path.read_bytes())
            if sum(map(len, list(known.values()))) + len(w) > KEPT: known.clear()
            known[path] = w
        return w
    def one(x):
        n, ln, sha = x; b = None if prints else old_bytes(n, sha); w = None
        if b is None and n not in prints: return None
        here = at.get(guess.get(n), place[n]); best = (0.0, None)
        for i in sorted((i for i, y in enumerate(new) if near(ln, y[1])), key=lambda i: abs(i - here))[:MOST_TRIED]:
            y = new[i]
            if b is None: c = same_print(prints[n], ln[0], y[3].read_bytes() if ln[0] == 'pcm' else wave(y[3]), y[4])
            elif ln[0] == 'pcm': c = same_pcm(b, y[3].read_bytes(), y[4])
            else: w = mp3_wave(b) if w is None else w; c = alike(w, wave(y[3]), 480)
            if c > best[0] + .005: best = (c, y[0])
            if c > .97: break
        return best[1] if best[0] >= (SURE_PRINT if b is None else SURE) else None
    try:
        if SUMS in p.ents:
            prints = read_waves(p.read(WAVES)) if WAVES in p.ents else {}
            if not prints: return r
        elif not hasattr(os, 'pread'): data = {n: p.read(n) for n, _, _ in rest if n in p.ents}
        with concurrent.futures.ThreadPoolExecutor(max(1, os.cpu_count() or 2)) as ex:
            for (n, _, _), m in zip(rest, ex.map(one, rest)):
                if m: r[n] = m
    finally: p.close()
    return r

def old_names(old, new):
    """old: read_old of earlier conversions, newest first; new: [(name, path, fmt)] in script order -> audold.txt. What several paks say
    about one build is put together: a sound can be missing in one conversion and be back in the next"""
    rows = []; have = set(); out = {}
    for n, path, fmt in new:
        if n in have: continue
        b = path.read_bytes(); have.add(n); rows.append((n, length(n[-3:], b[:8192], len(b)), hashlib.sha1(b).hexdigest(), path, fmt))
    def add(build, pairs):
        d = out.setdefault(build, {})
        for num, name in pairs:             # (a sound of this conversion counts before one that is gone; that one stays: it may come back)
            if num not in d or d[num] not in have and name in have: d[num] = name
    for o in old:
        if o.sounds: got = find(o, rows); add(o.build, [(NUMBERED.match(n).group(1), got[n]) for n, _, _ in o.sounds if n in got])
        for b, r in o.told.items(): add(b, r)
    return ''.join('@%d\n' % b + ''.join('%s %s\n' % x for x in d.items()) for b, d in list(out.items())[:MAX_BUILDS])
