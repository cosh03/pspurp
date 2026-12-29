"""Godot PCK reader (header + file directory only), for detection and refusals before GDRE recovers the project.
Layout (core/io/file_access_pack.cpp, 3.x and 4.x tags): b"GDPC", u32 pack format, u32 major, minor, patch, then
  format 0/1 (Godot 2 / 3.x): 16 reserved u32, u32 count, entries (u32 path length, path, u64 offset, u64 size, 16 md5)
  format 2 (4.0-4.3): u32 flags, u64 file base, 16 reserved u32, u32 count, entries (... md5, u32 flags)
  format 3/4 (4.4+): u32 flags, u64 file base, u64 directory offset (from the pck start), then at the directory:
                     u32 count, entries as format 2.
Pack flags: 1 = directory encrypted, 2 = relative file base, 4 = sparse bundle; file flags: 1 = encrypted, 2 = removal.
Embedded in an executable: the file ends with u64 pck size + b"GDPC"; the pck starts at end - 12 - size."""
import os
import struct

MAGIC = b"GDPC"
DIR_ENCRYPTED, FILE_ENCRYPTED = 1, 1


class PckError(ValueError):
    pass


class Pck:
    def __init__(self, path, start, fmt, version, flags, files, dir_encrypted, embedded, offsets=None, raw=None):
        self.path, self.start, self.format, self.version, self.flags = path, start, fmt, version, flags
        self.files = files                      # [(res path without res://, size, encrypted)]; None when the dir is encrypted
        self.dir_encrypted, self.embedded = dir_encrypted, embedded
        self.offsets = offsets or {}            # res path -> absolute byte offset of its data in self.path
        self.raw = raw or []                    # the directory as stored: [(path bytes, absolute offset, size, md5, flags)] (pckfix.py)

    def read_file(self, name, limit=None):
        """Raw bytes of a packed file (at most limit bytes); None when it is not in the directory."""
        at = self.offsets.get(name)
        if at is None:
            return None
        size = next((s for p, s, _ in self.files or () if p == name), 0)
        with open(self.path, "rb") as f:
            f.seek(at)
            return f.read(size if limit is None else min(size, limit))

    @property
    def major(self):
        return self.version[0]

    @property
    def engine(self):
        return "%d.%d.%d" % self.version

    def encrypted(self):
        return self.dir_encrypted or any(e for _, _, e in self.files or ()) or any(
            p.endswith(".gde") for p, _, _ in self.files or ())   # Godot 3 "encrypt scripts": .gde


def find_start(path):
    """(offset of the pck inside path, embedded?) or None: a .pck starts with the magic, an executable has the trailer."""
    size = os.path.getsize(path)
    if size < 24:
        return None
    with open(path, "rb") as f:
        if f.read(4) == MAGIC:
            return 0, False
        f.seek(size - 12)
        tail = f.read(12)
        if tail[8:] != MAGIC:
            return None
        ds = struct.unpack("<Q", tail[:8])[0]
        start = size - 12 - ds
        if start < 0:
            return None
        f.seek(start)
        if f.read(4) != MAGIC:
            return None
        return start, True


def read(path):
    """Parse the pck at path (a .pck, or an executable with one embedded). Raises PckError when there is none."""
    at = find_start(path)
    if at is None:
        raise PckError("%s: no Godot pack (GDPC) found" % path)
    start, embedded = at
    with open(path, "rb") as f:
        def u32():
            b = f.read(4)
            if len(b) < 4:
                raise PckError("%s: truncated pack" % path)
            return struct.unpack("<I", b)[0]

        def u64():
            b = f.read(8)
            if len(b) < 8:
                raise PckError("%s: truncated pack" % path)
            return struct.unpack("<Q", b)[0]
        f.seek(start + 4)
        fmt, ma, mi, pa = u32(), u32(), u32(), u32()
        flags = 0
        base = 0                                # data offsets: start + ofs (format 1), start + file_base + ofs (4.x)
        if fmt <= 1:
            f.seek(16 * 4, 1)
        elif fmt == 2:
            flags = u32()
            base = u64()
            if not flags & 2:                   # no PACK_REL_FILEBASE (4.0-4.2): file_base is absolute in the file
                base -= start
            f.seek(16 * 4, 1)
        elif fmt in (3, 4):
            flags = u32()
            base = u64()
            d = u64()
            f.seek(start + d)
        else:
            raise PckError("%s: unknown pack format %d (Godot %d.%d)" % (path, fmt, ma, mi))
        enc_dir = bool(flags & DIR_ENCRYPTED)
        files = None
        offsets = {}
        raw = []
        if not enc_dir:
            n = u32()
            if n > 1000000:
                raise PckError("%s: bad file count %d" % (path, n))
            files = []
            for _ in range(n):
                sl = u32()
                if sl > 4096:
                    raise PckError("%s: bad path length" % path)
                name = f.read(sl).rstrip(b"\0")
                p = name.decode("utf-8", "replace")
                ofs = u64()
                sz = u64()
                md5 = f.read(16)
                ff = u32() if fmt >= 2 else 0
                raw.append((name, start + base + ofs, sz, md5, ff))
                if p.startswith("res://"):
                    p = p[6:]
                files.append((p, sz, bool(ff & FILE_ENCRYPTED)))
                offsets[p] = start + base + ofs
    return Pck(path, start, fmt, (ma, mi, pa), flags, files, enc_dir, embedded, offsets, raw)


def write(path, files, version=(3, 5, 2), fmt=1, flags=0, file_flags=None, exe_prefix=None):
    """A minimal pck (tests and fixtures): {res path: bytes}. exe_prefix: bytes before it + the embedded trailer."""
    ents = sorted(files.items())
    hdr = MAGIC + struct.pack("<IIII", fmt, *version)
    if fmt >= 2:
        hdr += struct.pack("<IQ", flags, 0)
    if fmt in (3, 4):
        dir_off = len(hdr) + 8
        hdr += struct.pack("<Q", dir_off)
    else:
        hdr += b"\0" * 64
    dirb = struct.pack("<I", len(ents))
    esz = sum(4 + len(("res://" + p).encode()) + 8 + 8 + 16 + (4 if fmt >= 2 else 0) for p, _ in ents)
    off = len(hdr) + len(dirb) + esz
    blobs = []
    for p, d in ents:
        pb = ("res://" + p).encode()
        dirb += struct.pack("<I", len(pb)) + pb + struct.pack("<QQ", off, len(d)) + b"\0" * 16
        if fmt >= 2:
            dirb += struct.pack("<I", (file_flags or {}).get(p, 0))
        blobs.append(d)
        off += len(d)
    body = hdr + dirb + b"".join(blobs)
    with open(path, "wb") as f:
        if exe_prefix is not None:
            f.write(exe_prefix + body + struct.pack("<Q", len(body)) + MAGIC)
        else:
            f.write(body)
