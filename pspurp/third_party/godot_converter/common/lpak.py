"""LPAK v1 archives (pspurp-love native/core/pak.c, importer/gdimport/pak.py): psp_assets.pak and the runtime's rt.pak.
Little-endian: b"LPAK", u32 1, u32 count, u32 index bytes, then (u32 offset, u32 length, u16 name length, name) per
file, then the data. Names are paths relative to the game dir (or the rt dir)."""
import struct


def read(path):
    """{name: bytes} of an LPAK file."""
    with open(path, "rb") as f:
        d = f.read()
    magic, ver, cnt, _ib = struct.unpack_from("<4sIII", d, 0)
    if magic != b"LPAK" or ver != 1:
        raise ValueError("%s: not an LPAK v1 archive" % path)
    out, p = {}, 16
    for _ in range(cnt):
        off, ln, nl = struct.unpack_from("<IIH", d, p)
        p += 10
        out[d[p:p + nl].decode("utf-8")] = d[off:off + ln]
        p += nl
    return out


def write(path, files):
    """Write {name: bytes} sorted by name; returns the archive size."""
    names = sorted(files)
    enc = [n.encode("utf-8") for n in names]
    ib = sum(10 + len(n) for n in enc)
    off, idx = 16 + ib, []
    for n, e in zip(names, enc):
        idx.append(struct.pack("<IIH", off, len(files[n]), len(e)) + e)
        off += len(files[n])
    with open(path, "wb") as f:
        f.write(struct.pack("<4sIII", b"LPAK", 1, len(names), ib))
        f.writelines(idx)
        for n in names:
            f.write(files[n])
    return off
