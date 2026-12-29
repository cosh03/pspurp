"""psp_assets.pak writer: pspurp-love's LPAK v1 (native/src/pak.h; same format as pspurp love.py write_pak).
Little-endian: b"LPAK", u32 1, u32 count, u32 index bytes, then (u32 offset, u32 length, u16 name length, name)
per file, then the data. Names are paths relative to the game dir ("gd/..."), as the runtime opens them."""
import os
import struct

PAK = "psp_assets.pak"
FILE_MAX = 256 * 1024
TOTAL_MAX = 24 * 1024 * 1024
SKIP_DIRS = {"gd_src", "save"}
SKIP_FILES = {PAK, "report.json"}


def members(gamedir):
    files = []
    for dp, dn, fn in os.walk(gamedir):
        rel_dir = os.path.relpath(dp, gamedir)
        if rel_dir == ".":
            dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in fn:
            rel = os.path.normpath(os.path.join(rel_dir, f)).replace(os.sep, "/")
            if rel in SKIP_FILES or rel.endswith(".mp3"):
                continue
            files.append(rel)
    out, total = [], 0
    # .pcm last: over TOTAL_MAX they stay loose (one open each, when the sound loads), not the pictures and scripts
    for rel in sorted(files, key=lambda r: (r.endswith(".pcm"), r)):
        size = os.path.getsize(os.path.join(gamedir, rel))
        if size > FILE_MAX or len(rel.encode("utf-8")) >= 500 or total + size > TOTAL_MAX:
            continue
        out.append(rel)
        total += size
    return sorted(out)


def write(gamedir):
    def data(rel):
        with open(os.path.join(gamedir, rel), "rb") as f:
            return f.read()
    return _write(gamedir, [(m, data(m)) for m in members(gamedir)])


def update(gamedir, drop, add):
    """replace entries of the pak: those drop(name) is true for go, the loose files `add` come in (the pak wins over loose files)."""
    path = os.path.join(gamedir, PAK)
    if not os.path.exists(path):
        return
    with open(path, "rb") as f:
        raw = f.read()
    ent = {n: raw[o:o + ln] for n, o, ln in read_index(path) if not drop(n)}
    for rel in add:
        ent.pop(rel, None)
        with open(os.path.join(gamedir, rel), "rb") as f:
            d = f.read()
        # (an entry past the limits stays a loose file; the manifest was in the pak and has no such choice)
        if rel == "gd/manifest.lua" or (len(d) <= FILE_MAX and sum(map(len, ent.values())) + len(d) <= TOTAL_MAX):
            ent[rel] = d
    _write(gamedir, sorted(ent.items()))


def _write(gamedir, entries):
    names = [m.encode("utf-8") for m, _ in entries]
    ib = sum(10 + len(n) for n in names)
    off = 16 + ib
    index, datas = [], []
    for (_, d), n in zip(entries, names):
        index.append(struct.pack("<IIH", off, len(d), len(n)) + n)
        datas.append(d)
        off += len(d)
    out = os.path.join(gamedir, PAK)
    tmp = out + ".tmp"
    with open(tmp, "wb") as f:
        f.write(struct.pack("<4sIII", b"LPAK", 1, len(names), ib))
        f.writelines(index)
        f.writelines(datas)
    os.replace(tmp, out)
    return len(names), off


def read_index(path):
    """[(name, offset, length)] (tests)."""
    with open(path, "rb") as f:
        magic, ver, cnt, ib = struct.unpack("<4sIII", f.read(16))
        assert magic == b"LPAK" and ver == 1
        idx = f.read(ib)
    out, p = [], 0
    for _ in range(cnt):
        off, ln, nl = struct.unpack_from("<IIH", idx, p)
        p += 10
        out.append((idx[p:p + nl].decode("utf-8"), off, ln))
        p += nl
    return out
