"""AudioStreamWAV / AudioStreamSample `data` in Godot's two compressed formats -> 16-bit little-endian samples (interleaved).
Same arithmetic as the engine: audio_stream_wav.cpp do_resample (IMA-ADPCM), thirdparty/misc/qoa.h (QOA, 4.3+)."""
import array
import struct
import sys

STEPS = (7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
         130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963, 1060,
         1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484,
         7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767)
INDEX = (-1, -1, -1, -1, 2, 4, 6, 8)


def _delta(step, n):
    d = (step >> 3) + (step >> 2 if n & 1 else 0) + (step >> 1 if n & 2 else 0) + (step if n & 4 else 0)
    d = -d if n & 8 else d
    return (d + 0x8000 & 0xFFFF) - 0x8000            # Godot keeps it in an int16_t: the largest steps wrap


# step index * 16 + nibble -> (delta, next step index)
_IMA = [(_delta(s, n), min(max(i + INDEX[n & 7], 0), 88)) for i, s in enumerate(STEPS) for n in range(16)]


def _le(samples):
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


def ima_adpcm(raw, stereo):
    """No block headers; the low nibble comes first, a stereo sound has one byte per side in turn."""
    ch = 2 if stereo else 1
    n = len(raw) // ch
    out = array.array("h", bytes(n * 2 * ch * 2))
    for c in range(ch):
        pred = idx = 0
        o = c
        for b in raw[c:n * ch:ch]:
            for nib in (b & 15, b >> 4):
                d, idx = _IMA[idx * 16 + nib]
                pred += d
                pred = -32768 if pred < -32768 else 32767 if pred > 32767 else pred
                out[o] = pred
                o += ch
    return _le(out)


def _dequant():
    rows = []
    for s in range(16):
        sf = int(round((s + 1) ** 2.75))
        rows.append([int(sf * q + 0.5) * sg for q in (0.75, 2.5, 4.5, 7) for sg in (1, -1)])   # ties away from zero
    return rows


DEQUANT = _dequant()
SLICE = 20
MIN_LANES, MAX_LANES = 16, 512                        # below: the plain loop is as fast; above: memory (about 25 MB a batch)


def _frame(n, ch, lms, words):
    """One frame's samples, interleaved. words: its slices, one per channel in turn."""
    frame = array.array("h", bytes(n * ch * 2))
    last = n * ch
    for c in range(ch):
        h0, h1, h2, h3, w0, w1, w2, w3 = lms[c]
        o = c
        for w in words[c::ch]:
            dq = DEQUANT[w >> 60]
            for sh in range(57, -3, -3):
                if o >= last:
                    break
                r = dq[w >> sh & 7]
                s = (h0 * w0 + h1 * w1 + h2 * w2 + h3 * w3 >> 13) + r
                s = -32768 if s < -32768 else 32767 if s > 32767 else s
                frame[o] = s
                o += ch
                d = r >> 4
                w0 += -d if h0 < 0 else d
                w1 += -d if h1 < 0 else d
                w2 += -d if h2 < 0 else d
                w3 += -d if h3 < 0 else d
                h0, h1, h2, h3 = h1, h2, h3, s
    return frame


def _frames_np(np, n, ch, frames):
    """_frame() for many frames of the same length at once: each starts from its own predictor state, so all of them (and
    their channels) go side by side, one sample at a time."""
    k = len(frames) * ch
    state = np.array([x for lms, _ in frames for x in lms], np.int64).T          # 4 history + 4 weights, a column per lane
    words = np.array([w for _, w in frames], np.uint64).reshape(len(frames), -1, ch).transpose(1, 0, 2).reshape(-1, k)
    out, sign = np.zeros((n + 4, k), np.int64), np.ones((n + 4, k), np.int64)
    out[:4], weights = state[:4], state[4:].copy()
    sign[:4][out[:4] < 0] = -1
    dq = np.array(DEQUANT, np.int64).ravel()
    for t in range(n):
        if t % SLICE == 0:
            w = words[t // SLICE]
            row = (w >> np.uint64(60)).astype(np.int64) * 8
        r = dq[row + (w >> np.uint64(57 - t % SLICE * 3) & np.uint64(7)).astype(np.int64)]
        s = ((out[t:t + 4] * weights).sum(0) >> 13) + r
        np.clip(s, -32768, 32767, out=s)
        out[t + 4] = s
        sign[t + 4][s < 0] = -1
        weights += (r >> 4) * sign[t:t + 4]
    return out[4:].astype(np.int16).reshape(n, len(frames), ch).transpose(1, 0, 2)


def _decode(frames, ch):
    """frames: [(samples per channel, states, slices)] -> all samples in order."""
    out = array.array("h")
    np = None
    if len(frames) * ch >= MIN_LANES:
        try:
            import numpy as np
        except ImportError:                          # slower, same samples
            pass
    i = 0
    while i < len(frames):
        n, j = frames[i][0], i + 1
        while j < len(frames) and frames[j][0] == n and (j - i) * ch < MAX_LANES:
            j += 1
        if np is not None and (j - i) * ch >= MIN_LANES:
            out.frombytes(_frames_np(np, n, ch, [f[1:] for f in frames[i:j]]).tobytes())
        else:
            for f in frames[i:j]:
                out.extend(_frame(f[0], ch, f[1], f[2]))
        i = j
    return out


def qoa(raw):
    """(samples, channels) of a 'qoaf' file; what decodes before broken data is kept. (b"", 0): not QOA."""
    if len(raw) < 16 or raw[:4] != b"qoaf":
        return b"", 0
    total = struct.unpack(">I", raw[4:8])[0]
    ch, rate = raw[8], raw[9:12]
    if not total or not 1 <= ch <= 8 or rate == b"\0\0\0":
        return b"", 0
    frames = []
    p, done = 8, 0
    while done < total and p + 8 + 16 * ch <= len(raw):
        n, size = struct.unpack(">HH", raw[p + 4:p + 8])
        slices = (size - 8 - 16 * ch) // 8
        per = -(-n // SLICE)                          # slices of each channel
        if raw[p] != ch or raw[p + 1:p + 4] != rate or p + size > len(raw) or not n or slices < per * ch:
            break
        lms = [struct.unpack(">8h", raw[p + 8 + 16 * c:p + 24 + 16 * c]) for c in range(ch)]
        words = struct.unpack(">%dQ" % slices, raw[p + 8 + 16 * ch:p + 8 + 16 * ch + slices * 8])
        frames.append((n, lms, words[:per * ch]))
        done += n
        p += size
    return _le(_decode(frames, ch)[:total * ch]), ch
