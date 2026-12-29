"""Godot binary resources (RSRC, or RSCC = compressed) -> the Section list the .tres reader produces, so resconv.Conv
converts them like text resources. Formats: G3 (format 1-3), G4 (format 4-6); see Godot core/io/resource_format_binary.cpp
and file_access_compressed.cpp. A PackedScene (.scn, or a .res holding one) comes out as the sections of its .tscn: gd_scene,
ext_resource, sub_resource, node, connection, editable (SceneState::set_bundled_scene, ResourceFormatSaverText)."""
import struct
import zlib

from common.cfgfile import Section
from common.variant import ExtRef, SubRef, GDict, GArray, NPath, SName, Typed, Packed

# resource files Godot saves in the binary format by default when the extension is not .tres
BIN_RES_EXT = (".res", ".theme", ".stylebox", ".material", ".anim", ".font", ".shape", ".curve", ".gradient",
               ".meshlib", ".occ", ".lmbake")


class BinaryScene(ValueError):
    """a PackedScene whose _bundled dictionary cannot be read"""


def _fastlz(src, size):
    """FastLZ level 1/2 decompressor (Godot Compression::MODE_FASTLZ)"""
    level = (src[0] >> 5) + 1
    out = bytearray()
    ip, n = 0, len(src)
    ctrl = src[0] & 31
    ip = 1
    while True:
        if ctrl >= 32:
            ln = (ctrl >> 5) - 1
            ofs = (ctrl & 31) << 8
            if ln == 7 - 1:
                if level == 1:
                    ln += src[ip]
                    ip += 1
                else:
                    while True:
                        c = src[ip]
                        ip += 1
                        ln += c
                        if c != 255:
                            break
            code = src[ip]
            ip += 1
            ref = len(out) - ofs - code - 1
            if level == 2 and code == 255 and ofs == (31 << 8):
                ofs = (src[ip] << 8) + src[ip + 1]
                ip += 2
                ref = len(out) - ofs - 8191 - 1
            for _ in range(ln + 3):
                out.append(out[ref])
                ref += 1
        else:
            ctrl += 1
            out += src[ip:ip + ctrl]
            ip += ctrl
        if ip >= n:
            break
        ctrl = src[ip]
        ip += 1
    return bytes(out[:size])


def _decompress(mode, data, size):
    if mode == 0:
        return _fastlz(data, size)
    if mode in (1, 3):                                   # deflate (zlib stream) / gzip
        return zlib.decompress(data, 15 if mode == 1 else 31)[:size]
    if mode == 2:
        from compression import zstd                       # Python 3.14+
        return zstd.decompress(data)[:size]
    raise ValueError("RSCC compression mode %d" % mode)


def uncompress(raw):
    """RSCC container -> the plain RSRC bytes (FileAccessCompressed: mode, block size, total, block sizes, blocks)"""
    mode, bs, total = struct.unpack_from("<III", raw, 4)
    if bs == 0:
        raise ValueError("RSCC block size 0")
    bc = total // bs + 1
    sizes = struct.unpack_from("<%dI" % bc, raw, 16)
    pos, out = 16 + 4 * bc, []
    for i, cs in enumerate(sizes):
        want = bs if i < bc - 1 else total - bs * (bc - 1)
        out.append(_decompress(mode, raw[pos:pos + cs], want))
        pos += cs
    return b"".join(out)


def f32(x):
    """shortest decimal that reads back as the same float32 (what Godot's text format writes: 0.15, not 0.150000006)"""
    if x != x or x in (float("inf"), float("-inf")):
        return x
    b = struct.pack("<f", x)
    for p in range(1, 10):
        y = float("%.*g" % (p, x))
        if struct.pack("<f", y) == b:
            return y
    return x


UID_CHARS = "abcdefghijklmnopqrstuvwxy012345678"


def uid_text(n):
    """ResourceUID::id_to_text"""
    s = ""
    while True:
        n, c = divmod(n, len(UID_CHARS))
        s = UID_CHARS[c] + s
        if not n:
            return "uid://" + s


def file_uid(path):
    """uid:// text in the header of a binary resource file; None: no uid, a 3.x file, not a binary resource"""
    with open(path, "rb") as f:
        raw = f.read(4096)
        if raw[:4] == b"RSCC":
            raw += f.read()
    try:
        if raw[:4] == b"RSCC":
            raw, at = uncompress(raw), 0
        elif raw[:4] == b"RSRC":
            at = 4
        else:
            return None
        r = _R(raw, struct.unpack_from("<I", raw, at)[0] != 0)
        r.i = at + 8
        major, _minor, fmt = r.u32(), r.u32(), r.u32()
        r.ustr()
        r.u64()
        flags, uid = r.u32(), r.u64()
    except Exception:                                           # noqa: BLE001 - as read(): a damaged file has no uid
        return None
    return uid_text(uid) if (major >= 4 or fmt >= 4) and flags & 2 and uid < 1 << 63 else None


_ID_IS_PATH = PATH_IS_NODE = PLACEHOLDER = 1 << 30              # SceneState's flags
_ID_MASK, _NAME_BITS, _NONE = (1 << 24) - 1, 18, 0x7FFFFFFF


def _ints(v):
    return list(v.values) if isinstance(v, Packed) else [int(x) for x in v or ()]


def scene_sections(bundled):
    """PackedScene._bundled (GDict) -> [Section(node)..., Section(connection)..., Section(editable)...] as in the .tscn"""
    if not isinstance(bundled, GDict) or bundled.get("nodes") is None or bundled.get("names") is None:
        raise BinaryScene("PackedScene without nodes")
    version = bundled.get("version", 1)
    if version > 3:
        raise BinaryScene("PackedScene version %s" % version)
    names = bundled.get("names")
    names = [str(x) for x in (names.values if isinstance(names, Packed) else names)]
    variants = bundled.get("variants") or []
    paths = [str(x) for x in bundled.get("node_paths") or ()]
    base = bundled.get("base_scene", -1)
    it = iter(_ints(bundled.get("nodes")))
    nodes = []
    for _ in range(bundled.get("node_count", 0)):
        parent, owner, typ, nm, inst = (next(it) for _ in range(5))
        props = [(next(it), next(it)) for _ in range(next(it))]
        groups = [names[next(it)] for _ in range(next(it))]
        nodes.append((parent & 0xFFFFFFFF, owner & 0xFFFFFFFF, typ, nm & 0xFFFFFFFF, inst, props, groups))

    def simple(p):                                              # NodePath::simplified of a relative path
        p = "/".join(x for x in p.split("/") if x not in ("", "."))
        return p or "."

    def is_root(i):
        return nodes[i][0] == _NONE or nodes[i][0] >= 1 << 31

    def path_of(ref):
        """path of a node reference: an index into nodes, or into node_paths"""
        out = []
        while True:
            if ref & _ID_IS_PATH:
                out.insert(0, paths[ref & _ID_MASK])
                break
            i = ref & _ID_MASK
            if is_root(i):
                break
            if len(out) >= len(nodes):
                raise BinaryScene("a node is its own parent (node %d)" % i)
            out.insert(0, names[nodes[i][3] & ((1 << _NAME_BITS) - 1)])
            ref = nodes[i][0]
        return simple("/".join(out))

    secs = []
    for i, (parent, owner, typ, nm, inst, props, groups) in enumerate(nodes):
        a = {"name": names[nm & ((1 << _NAME_BITS) - 1)]}
        if typ != _NONE:
            a["type"] = names[typ]
        if not is_root(i):
            a["parent"] = path_of(parent)
            if owner != _NONE and owner < 1 << 31 and path_of(owner) != ".":
                a["owner"] = path_of(owner)
        if nm >> _NAME_BITS:
            a["index"] = str((nm >> _NAME_BITS) - 1)
        of_node = [names[n & (PATH_IS_NODE - 1)] for n, _ in props if n & PATH_IS_NODE]
        if of_node:
            a["node_paths"] = Packed("PS", of_node)
        if groups:
            a["groups"] = GArray(groups)
        if inst >= 0:
            a["instance_placeholder" if inst & PLACEHOLDER else "instance"] = variants[inst & _ID_MASK]
        elif i == 0 and base >= 0:                              # an inherited scene
            a["instance"] = variants[base]
        s = Section("node", a, 0)
        s.props = [(names[n & (PATH_IS_NODE - 1)], variants[v]) for n, v in props]
        secs.append(s)
    it = iter(_ints(bundled.get("conns")))
    for _ in range(bundled.get("conn_count", 0)):
        frm, to, sig, meth, flags = (next(it) for _ in range(5))
        a = {"signal": names[sig], "from": path_of(frm), "to": path_of(to), "method": names[meth]}
        if flags != 2:                                          # CONNECT_PERSIST alone is not written
            a["flags"] = flags
        binds = GArray(variants[next(it)] for _ in range(next(it)))
        unbinds = next(it) if version >= 3 else 0
        if unbinds:
            a["unbinds"] = unbinds
        if binds:
            a["binds"] = binds
        secs.append(Section("connection", a, 0))
    for p in bundled.get("editable_instances") or ():
        secs.append(Section("editable", {"path": simple(str(p))}, 0))
    return secs


def _f32s(vals):
    return [f32(v) for v in vals]


class _R:
    def __init__(self, b, be=False):
        self.b, self.i, self.e = b, 0, ">" if be else "<"
        self.real = "f"

    def u(self, fmt, n):
        v = struct.unpack_from(self.e + fmt, self.b, self.i)
        self.i += n
        return v

    def u32(self):
        return self.u("I", 4)[0]

    def i32(self):
        return self.u("i", 4)[0]

    def u64(self):
        return self.u("Q", 8)[0]

    def reals(self, n):
        v = self.u("%d%s" % (n, self.real), n * (8 if self.real == "d" else 4))
        return list(v) if self.real == "d" else _f32s(v)

    def ustr(self):
        n = self.u32()
        s = self.b[self.i:self.i + n]
        self.i += n
        return s.split(b"\0", 1)[0].decode("utf-8", "replace")


def read(raw, res_path="res://x.res"):
    """bytes of a binary resource -> [Section(gd_resource), Section(ext_resource)..., Section(sub_resource)...,
    Section(resource)] with common.variant values, as read_sections() returns for the same .tres.
    A file that can't be read (cut off, damaged) raises ValueError and nothing else: one broken file never ends a conversion."""
    try:
        return _read(raw)
    except ValueError:
        raise
    except Exception as e:                                      # noqa: BLE001 - struct.error, IndexError, zlib / zstd errors, ...
        raise ValueError("broken binary resource (%s: %s)" % (type(e).__name__, str(e)[:200])) from e


def _read(raw):
    if raw[:4] == b"RSCC":
        raw, at = uncompress(raw), 0        # the compressed stream starts after the magic; offsets are relative to it
    elif raw[:4] == b"RSRC":
        at = 4
    else:
        raise ValueError("not a binary resource (magic %r)" % raw[:4])
    be = struct.unpack_from("<I", raw, at)[0] != 0
    r = _R(raw, be)
    r.i = at + 4
    real64 = r.u32()
    major, _minor, fmt = r.u32(), r.u32(), r.u32()
    rtype = r.ustr()
    r.u64()                                                     # import metadata offset
    named = uids = False
    if major >= 4 or fmt >= 4:
        flags = r.u32()
        named, uids = bool(flags & 1), bool(flags & 2)
        if flags & 4:
            r.real = "d"
        r.u64()                                                 # uid
        if flags & 8:
            r.ustr()                                            # script_class
        r.i += 11 * 4
    else:
        if real64:
            r.real = "d"
        r.i += 14 * 4
    strings = [r.ustr() for _ in range(r.u32())]
    ext = []
    for _ in range(r.u32()):
        t, p = r.ustr(), r.ustr()
        if uids:
            r.u64()
        ext.append((t, p))
    ints = [(r.ustr(), r.u64()) for _ in range(r.u32())]

    def sid(path):                                          # internal resource id = its local:// suffix
        return path[len("local://"):] if path.startswith("local://") else path

    def name():
        i = r.u32()
        if i & 0x80000000:
            n = i & 0x7FFFFFFF
            s = r.b[r.i:r.i + n]
            r.i += n
            return s.split(b"\0", 1)[0].decode("utf-8", "replace")
        return strings[i]

    def pad(n):
        r.i += (4 - n % 4) % 4

    def var():
        t = r.u32()
        if t == 1:
            return None
        if t == 2:
            return bool(r.u32())
        if t == 3:
            return r.i32()
        if t == 40:
            return r.u("q", 8)[0]
        if t == 4:
            return r.reals(1)[0]
        if t == 41:
            return r.u("d", 8)[0]
        if t == 5:
            return r.ustr()
        if t == 44:
            return SName(r.ustr())
        if t in _REALS:
            tag, n = _REALS[t]
            return Typed(tag, r.reals(n))
        if t == 20:
            return Typed("C", _f32s(r.u("4f", 16)))
        if t in _INTS:
            tag, n = _INTS[t]
            return Typed(tag, list(r.u("%di" % n, 4 * n)))
        if t == 22:
            nn, ns = r.u("H", 2)[0], r.u("H", 2)[0]
            absolute = bool(ns & 0x8000)
            ns &= 0x7FFF
            if fmt < 3:
                ns += 1                                         # old format: property field
            names = [name() for _ in range(nn)]
            subs = [s for s in (name() for _ in range(ns)) if s]
            return NPath(("/" if absolute else "") + "/".join(names) + "".join(":" + s for s in subs))
        if t == 23:
            return r.u32()
        if t == 24:
            ot = r.u32()
            if ot == 0:
                return None
            if ot == 2:
                idx = r.u32()
                if named:
                    return SubRef(sid(ints[idx][0]) if idx < len(ints) else str(idx))
                return SubRef(str(idx))
            if ot == 1:
                et, ep = r.ustr(), r.ustr()
                ext.append((et, ep))
                return ExtRef(len(ext))
            if ot == 3:
                return ExtRef(r.u32() + 1)
            raise ValueError("object type %d" % ot)
        if t == 25:
            raise ValueError("InputEvent value (G2 format)")
        if t in (42, 43):
            return None
        if t == 26:
            n = r.u32() & 0x7FFFFFFF
            d = GDict()
            for _ in range(n):
                k = var()
                d.append((k, var()))
            return d
        if t == 30:
            n = r.u32() & 0x7FFFFFFF
            return GArray(var() for _ in range(n))
        if t == 31:
            n = r.u32()
            v = r.b[r.i:r.i + n]
            r.i += n
            pad(n)
            return Packed("PB", bytes(v))
        if t in (32, 48):
            n = r.u32()
            return Packed("PI" if t == 32 else "PI64", list(r.u("%d%s" % (n, "i" if t == 32 else "q"), n * (4 if t == 32 else 8))))
        if t == 33:
            n = r.u32()
            return Packed("PF", _f32s(r.u("%df" % n, 4 * n)))
        if t == 49:
            n = r.u32()
            return Packed("PF64", list(r.u("%dd" % n, 8 * n)))
        if t == 34:
            return Packed("PS", [r.ustr() for _ in range(r.u32())])
        if t in (35, 37, 53):
            c = {35: 3, 37: 2, 53: 4}[t]
            n = r.u32()
            return Packed({35: "PV3", 37: "PV2", 53: "PV4"}[t], r.reals(n * c))
        if t == 36:
            n = r.u32()
            return Packed("PC", _f32s(r.u("%df" % (4 * n), 16 * n)))
        raise ValueError("variant type %d" % t)

    secs = []
    scene = rtype == "PackedScene"
    head = Section("gd_scene" if scene else "gd_resource", {"format": 2 if major < 4 else 3}, 0)
    if not scene:
        head.attrs["type"] = rtype
    secs.append(head)
    resources = []
    for k, (path, ofs) in enumerate(ints):
        r.i = ofs
        typ = r.ustr()
        props = []
        for _ in range(r.u32()):
            nm = name()
            props.append((nm, var()))
        resources.append((path, typ, props))
    for k, (t, p) in enumerate(ext):
        secs.append(Section("ext_resource", {"path": p, "type": t, "id": k + 1}, 0))
    for k, (path, typ, props) in enumerate(resources):
        if k == len(resources) - 1:
            if scene:
                try:
                    secs += scene_sections(dict(props).get("_bundled"))
                except (IndexError, StopIteration, RuntimeError, TypeError) as e:
                    raise BinaryScene("PackedScene: %s" % (e or type(e).__name__)) from e
                break
            s = Section("resource", {}, 0)
        else:
            s = Section("sub_resource", {"type": typ, "id": sid(path) if named or path.startswith("local://") else str(k)}, 0)
        s.props = props
        secs.append(s)
    return secs


_REALS = {10: ("V2", 2), 11: ("R2", 4), 12: ("V3", 3), 13: ("Plane", 4), 14: ("Q", 4), 15: ("AABB", 6), 16: ("Basis", 9),
          17: ("T3", 12), 18: ("T2", 6), 50: ("V4", 4), 52: ("Proj", 16)}
_INTS = {45: ("V2i", 2), 46: ("R2i", 4), 47: ("V3i", 3), 51: ("V4i", 4)}
