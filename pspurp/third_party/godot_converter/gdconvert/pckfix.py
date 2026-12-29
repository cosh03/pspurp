"""Packs that hold files under a path of the developer's PC ("D:/Programming/Game/snow.png", "/home/x/...", "user://...",
"res://../..."): Godot plays them, since it only looks the name up in the pack, but GDRE puts them beside the project, counts an
error and stops. inside() writes a corrected copy of the pack (the source is never touched) in which every such file has a
res:// path; fix_tree() does the same in the recovered project, for the paths that only GDRE could read (4.x bytecode).

The new path has the old one's length: its first 6 bytes become "res://" ("D:/Programming/a.png" -> "res://gramming/a.png"), so it
can be replaced inside any binary file (resources, bytecode, project.binary, uid cache) without knowing the format. A path too
short for that ("D:/a.png") gets res://outside/..., which is written in text files only.
A changed file gets a new MD5 in the directory, if its old one was right; the check stays on for every file."""
import hashlib
import os
import re
import shutil
import struct
import zlib

from . import pck as pckmod

_OUT = re.compile(rb"[A-Za-z]:|/|[A-Za-z][\w+.-]*://")
# the start of an outside path, up to its drive, first folder, scheme or ".."
_ROOT = re.compile(rb"[A-Za-z]:|/[^/]*/?|(?!res://)[A-Za-z][\w+.-]*://|(?:[^/]*/)*?\.\.(?=/)|res://|.+", re.S)
_SIDE = (b".import", b".remap")
_WORD = re.compile(rb"[\w.-]")
_BAD = bytes.maketrans(b':<>"|?*', b"_" * 7)
SPARSE = 4                      # pack flag: the files' data is not in the pack
CHUNK = 1 << 20
MAX_REF = 64 << 20              # larger files (video, music) name no other file


def is_outside(name):
    """a pack entry (bytes) that is no path below res://"""
    n = name.replace(b"\\", b"/")
    if n.startswith(b"res://"):
        n = n[6:]
    return bool(_OUT.match(n)) or b".." in n.split(b"/")


def _base(name):
    """the file an entry stands for: x.png of x.png.import, x.gd of x.gd.remap and x.gdc"""
    name = next((name[:-len(s)] for s in _SIDE if name.endswith(s)), name)
    return name[:-1] if name.endswith(b".gdc") else name


def _clean(p):
    """p as a path below a folder, same length: no drive, no empty, "." or ".." parts"""
    parts = p.translate(_BAD).split(b"/")
    for i, s in enumerate(parts):
        if s in (b".", b".."):
            parts[i] = b"_" * len(s)
    p = b"/".join(parts)
    if p[:1] in (b"/", b"."):
        p = b"_" + p[1:]
    while b"//" in p:
        p = p.replace(b"//", b"/_", 1)
    return p


def _same_length(name):
    """name without its first 6 bytes, or None when that leaves no file name"""
    t = name.replace(b"\\", b"/")[6:]
    k = 0
    while k < len(t) and 0x80 <= t[k] < 0xC0:          # the cut went through a UTF-8 character
        k += 1
    t = _clean(b"_" * k + t[k:])
    ext = os.path.splitext(name.replace(b"\\", b"/").rsplit(b"/", 1)[-1])[1]
    last = t.rsplit(b"/", 1)[-1]
    return t if len(last) > len(ext) and last.endswith(ext) else None


def plan(names):
    """pack entries (bytes) -> {outside path: res:// path}: the entries and the files they stand for (_base). Empty when every
    entry is below res://."""
    out = [n for n in names if is_outside(n)]
    if not out:
        return {}
    taken = {b"project.godot", b"project.binary", b"override.cfg"}

    def forms(n):
        return {n.lower(), _base(n).lower()}
    for n in names:
        if not is_outside(n):
            taken |= forms(n[6:] if n.startswith(b"res://") else n)
    refs = {}
    for b in sorted({_base(n) for n in out}):
        t = _same_length(b)
        tries = [t] + [bytes([c]) + t[1:] for c in b"_abcdefghijklmnopqrstuvwxyz0123456789"] if t else []
        new = next((x for x in tries if not forms(x) & taken), None)
        k = 1
        while new is None or forms(new) & taken:
            new = b"outside%s/" % (b"%d" % k if k > 1 else b"") + _clean(b.replace(b"\\", b"/")).lstrip(b"/")
            k += 1
        taken |= forms(new)
        refs[b] = b"res://" + new
    for n in out:
        b = _base(n)
        refs[n] = refs[b] + n[len(b):]
    return refs


class Rewriter:
    def __init__(self, refs, log):
        self.refs, self.log = refs, log
        self.sizes = sorted({len(k) for k in refs}, reverse=True)
        # only the roots (few): one pattern of thousands of names is slow
        self.pat = re.compile(b"|".join(re.escape(r) for r in sorted({_ROOT.match(k.replace(b"\\", b"/")).group() for k in refs}
                                                                     | {_ROOT.match(k).group() for k in refs}, key=len, reverse=True)))

    def _sub(self, data, name):
        text = b"\0" not in data
        left = set()

        def one(old, a):
            e, new = a + len(old), self.refs[old]
            sized = not text and a >= 4 and struct.unpack_from("<I", data, a - 4)[0] in (len(old), len(old) + 1)
            if not sized and ((a and (_WORD.match(data, a - 1) or data[a - 1] in b":/\\")) or _WORD.match(data, e)):
                return old                             # part of another path
            if not text and len(new) != len(old):
                left.add(old)
                return old
            return new
        out, done, m = [], 0, self.pat.search(data)
        while m:
            a = m.start()
            old = next((data[a:a + n] for n in self.sizes if data[a:a + n] in self.refs), None)      # the longest name here
            if old is None:
                m = self.pat.search(data, a + 1)
                continue
            out += [data[done:a], one(old, a)]
            done = a + len(old)
            m = self.pat.search(data, done)
        res = b"".join(out) + data[done:] if out else data
        for x in sorted(left):
            self.log.write("outside path kept in %s: %s\n" % (name, x.decode("utf-8", "replace")))
        return res

    def __call__(self, data, name):
        """data with the outside paths replaced (the same object when there is none)"""
        if data[:4] != b"RSCC":
            return self._sub(data, name) if self.pat.search(data) else data
        try:
            plain = _binres().uncompress(data)
        except Exception as e:                              # noqa: BLE001 - damaged, or a method this Python lacks
            self.log.write("outside paths not looked for in %s: %s\n" % (name, e))
            return data
        new = self._sub(plain, name)
        return data if new == plain else _compress(new, struct.unpack_from("<I", data, 8)[0])


def _binres():
    from gdimport import binres                             # convert._paths() has put importer/ on the path
    return binres


def _compress(plain, bs):
    """RSCC container (FileAccessCompressed), deflate blocks"""
    blocks = [zlib.compress(plain[i * bs:(i + 1) * bs]) for i in range(len(plain) // bs + 1)]
    return b"RSCC" + struct.pack("<III", 1, bs, len(plain)) + b"".join(struct.pack("<I", len(b)) for b in blocks) + b"".join(blocks)


def inside(p, dst, log):
    """p: pck.Pck. Writes the corrected copy to dst (a plain .pck, also for one embedded in an executable) -> the Rewriter for
    fix_tree(), or None when the pack needs none (dst is not touched)."""
    if not p.raw or p.flags & SPARSE:
        return None
    refs = plan([e[0] for e in p.raw])
    if not refs:
        return None
    rw = Rewriter(refs, log)
    for k in sorted(e[0] for e in p.raw if e[0] in refs):
        log.write("outside path in the pack: %s -> %s\n" % (k.decode("utf-8", "replace"), refs[k].decode("utf-8", "replace")))
    names = [refs.get(e[0], e[0]) for e in p.raw]
    names = [n + b"\0" * (-len(n) % 4) for n in names]
    head = pckmod.MAGIC + struct.pack("<IIII", p.format, *p.version)
    if p.format >= 2:
        head += struct.pack("<IQ", p.flags, 0)              # file base 0, the pack starts at 0: offsets count from the file's start
    if p.format >= 3:
        head += struct.pack("<Q", len(head) + 8 + 64)
    head += b"\0" * 64
    ent = 8 + 8 + 16 + (4 if p.format >= 2 else 0)
    rows = []
    with open(p.path, "rb") as f, open(dst, "wb") as o:
        o.seek(len(head) + 4 + sum(4 + len(n) + ent for n in names))
        for (raw, at, size, md5, flags), name in zip(p.raw, names):
            o.write(b"\0" * (-o.tell() % 32))
            ofs = o.tell()
            f.seek(at)
            if size <= MAX_REF:
                data = f.read(size)
                new = rw(data, raw.decode("utf-8", "replace")) if len(data) == size else data
                if new is not data and new != data:
                    if hashlib.md5(data).digest() == md5:
                        md5 = hashlib.md5(new).digest()
                    size = len(new)
                o.write(new)
            else:
                left = size
                while left:
                    b = f.read(min(CHUNK, left))
                    if not b:
                        break
                    o.write(b)
                    left -= len(b)
            rows.append(struct.pack("<I", len(name)) + name + struct.pack("<QQ", ofs, size) + md5
                        + (struct.pack("<I", flags) if p.format >= 2 else b""))
        o.seek(0)
        o.write(head + struct.pack("<I", len(rows)) + b"".join(rows))
    return rw


def shared_sources(root):
    """Two .import files can name one imported file (a source moved in the project, the old .import still in the pack); the game
    loads the resource by either name, GDRE writes the source beside one of them only: copied beside the others. -> new paths"""
    have, lack = {}, []
    for dp, dirs, fn in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in (".import", ".godot", ".assets", ".git"))
        for x in sorted(fn):
            if not x.endswith(".import"):
                continue
            with open(os.path.join(dp, x), encoding="utf-8", errors="replace") as f:
                keys = re.findall(r'(?m)^path(?:\.\w+)?="(res://[^"]+)"', f.read())
            src = os.path.join(dp, x[:-len(".import")])
            if os.path.isfile(src):
                for k in keys:
                    have.setdefault(k, src)
            elif keys:
                lack.append((src, keys))
    new = []
    for src, keys in lack:
        of = next((have[k] for k in keys if k in have), None)
        if of and os.path.splitext(of)[1].lower() == os.path.splitext(src)[1].lower():
            shutil.copyfile(of, src)
            new.append(os.path.relpath(src, root).replace(os.sep, "/"))
    return new


def fix_tree(root, rw):
    """the outside paths left in a recovered project's files (scenes and scripts GDRE turned into text)"""
    for dp, _, fn in os.walk(root):
        for x in fn:
            path = os.path.join(dp, x)
            if x == "gdre_export.log" or os.path.islink(path) or os.path.getsize(path) > MAX_REF:
                continue
            with open(path, "rb") as f:
                data = f.read()
            new = rw(data, os.path.relpath(path, root))
            if new is not data and new != data:
                with open(path, "wb") as f:
                    f.write(new)
