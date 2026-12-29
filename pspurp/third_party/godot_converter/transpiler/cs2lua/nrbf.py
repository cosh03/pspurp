""".NET BinaryFormatter (MS-NRBF) data baked at build time for gdrt (runtime: runtime/lua/engine/cs_nrbf.lua).

Games that load objects with `new BinaryFormatter().Deserialize(stream)` (optionally from an AES-CBC encrypted file,
zero IV + PKCS7, key = a project setting) would need AES + an NRBF parser at runtime; on the PSP (float32 Lua 5.1)
that is too slow for real data. bake(): finds such files in the project (plain NRBF header, or AES-encrypted with a
16/24/32-byte string project setting as key), decrypts + parses them here and writes per file:
  cs/nrbf/<n>.bin          a small marker ("GDRTNRBF<n>\\n") that the runtime registers at the file's res:// path,
                           so File.GetBuffer / Aes / MemoryStream pass it through to BinaryFormatter.Deserialize;
  cs/nrbf/<n>_<k>.lua      the object graph (parts < PART_MAX bytes of source: each part is read into one heap block
                           on the PSP, and the bytecode gdconvert ships is ~1.8x the source: 200 KB parts were 360 KB
                           blocks, which a fragmented Slim heap in Project Kat's boot frame could not give, 12-21);
  cs/nrbf/index.lua        res path -> {id, parts, root, layouts, types}.
Graph format (index entry + parts): objs = list of {L, v1, v2, ...}; layouts[L] = {kind, a, b, slotkinds}:
  kind "c": a = type index, b = member names (backing fields mapped to the C# names), slotkinds 1 char per value;
  kind "a" array / "l" List<T> / "h" HashSet<T>: a = element type index, slotkinds = 1 char for every element;
  kind "d" Dictionary<K,V>: a = K type, b = V type, values alternate key, value; slotkinds = 2 chars (key, value).
Slot kinds: n number, b bool, s string (false = null), r object index (false = null), m mixed ({i} = ref, {} = null).
types[i] = "Full.Name" (nested: '+'), or {"Generic.Name", argspec...} / {"[]", elem} (indices into types).
Enums and boxed primitives are inlined as numbers; int64/double become Lua (float32 on PSP) numbers."""
import os
import re
import struct

HEADER_MIN = 17
PART_MAX = 64 * 1024
MAGIC = b"GDRTNRBF"

# ---------------------------------------------------------------- AES (FIPS-197), decrypt only, pure python


def _xt(a):
    a <<= 1
    return a ^ 0x11B if a & 0x100 else a


def _mul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xt(a)
        b >>= 1
    return r


def _tables():
    sbox = [0] * 256
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q
        for s in (1, 2, 3, 4):
            x ^= ((q << s) | (q >> (8 - s))) & 0xFF
        sbox[p] = x ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    inv = [0] * 256
    for i, v in enumerate(sbox):
        inv[v] = i
    td0 = [(_mul(s, 14) << 24) | (_mul(s, 9) << 16) | (_mul(s, 13) << 8) | _mul(s, 11) for s in inv]
    ror = lambda w, n: ((w >> n) | (w << (32 - n))) & 0xFFFFFFFF  # noqa: E731
    return sbox, inv, td0, [ror(w, 8) for w in td0], [ror(w, 16) for w in td0], [ror(w, 24) for w in td0]


_T = None


class AES:
    def __init__(self, key):
        global _T
        if len(key) not in (16, 24, 32):
            raise ValueError("AES key must be 16/24/32 bytes")
        if _T is None:
            _T = _tables()
        sbox, inv, td0, td1, td2, td3 = _T
        nk = len(key) // 4
        self.nr = nr = nk + 6
        w = list(struct.unpack(">%dI" % nk, key))
        rcon = 1
        sub = lambda t: (sbox[t >> 24] << 24) | (sbox[(t >> 16) & 255] << 16) | (sbox[(t >> 8) & 255] << 8) | sbox[t & 255]  # noqa: E731
        for i in range(nk, 4 * (nr + 1)):
            t = w[i - 1]
            if i % nk == 0:
                t = sub(((t << 8) | (t >> 24)) & 0xFFFFFFFF) ^ (rcon << 24)
                rcon = _xt(rcon)
            elif nk > 6 and i % nk == 4:
                t = sub(t)
            w.append(w[i - nk] ^ t)
        dk = []
        for r in range(nr + 1):
            rk = w[4 * (nr - r):4 * (nr - r) + 4]
            if 0 < r < nr:
                rk = [td0[sbox[x >> 24]] ^ td1[sbox[(x >> 16) & 255]] ^ td2[sbox[(x >> 8) & 255]] ^ td3[sbox[x & 255]] for x in rk]
            dk.extend(rk)
        self.dk = dk

    def decrypt_block(self, b):
        _, isb, td0, td1, td2, td3 = _T
        dk, nr = self.dk, self.nr
        s0, s1, s2, s3 = struct.unpack(">4I", b)
        s0 ^= dk[0]
        s1 ^= dk[1]
        s2 ^= dk[2]
        s3 ^= dk[3]
        k = 4
        for _ in range(nr - 1):
            t0 = td0[s0 >> 24] ^ td1[(s3 >> 16) & 255] ^ td2[(s2 >> 8) & 255] ^ td3[s1 & 255] ^ dk[k]
            t1 = td0[s1 >> 24] ^ td1[(s0 >> 16) & 255] ^ td2[(s3 >> 8) & 255] ^ td3[s2 & 255] ^ dk[k + 1]
            t2 = td0[s2 >> 24] ^ td1[(s1 >> 16) & 255] ^ td2[(s0 >> 8) & 255] ^ td3[s3 & 255] ^ dk[k + 2]
            t3 = td0[s3 >> 24] ^ td1[(s2 >> 16) & 255] ^ td2[(s1 >> 8) & 255] ^ td3[s0 & 255] ^ dk[k + 3]
            s0, s1, s2, s3 = t0, t1, t2, t3
            k += 4
        f = lambda a, b, c, d, x: ((isb[a >> 24] << 24) | (isb[(b >> 16) & 255] << 16) | (isb[(c >> 8) & 255] << 8) | isb[d & 255]) ^ x  # noqa: E731
        return struct.pack(">4I", f(s0, s3, s2, s1, dk[k]), f(s1, s0, s3, s2, dk[k + 1]),
                           f(s2, s1, s0, s3, dk[k + 2]), f(s3, s2, s1, s0, dk[k + 3]))


def aes_cbc_decrypt(data, key, iv=bytes(16), unpad=True):
    """AES-CBC decrypt (+ PKCS7 unpad; ValueError on a bad pad). Uses the 'cryptography' package when installed."""
    if len(data) % 16:
        raise ValueError("ciphertext length %d is not a multiple of 16" % len(data))
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        d = Cipher(algorithms.AES(bytes(key)), modes.CBC(bytes(iv))).decryptor()
        out = d.update(bytes(data)) + d.finalize()
    except ImportError:
        a = AES(bytes(key))
        prev, parts = bytes(iv), []
        for i in range(0, len(data), 16):
            c = data[i:i + 16]
            p = a.decrypt_block(c)
            parts.append(bytes(x ^ y for x, y in zip(p, prev)))
            prev = c
        out = b"".join(parts)
    if unpad:
        n = out[-1] if out else 0
        if not 1 <= n <= 16 or out[-n:] != bytes([n]) * n:
            raise ValueError("bad PKCS7 padding")
        out = out[:-n]
    return out


# ---------------------------------------------------------------- MS-NRBF parser


class NrbfError(ValueError):
    pass


class Ref:
    __slots__ = ("id",)

    def __init__(self, i):
        self.id = i


class Cls:
    """class record: name, members [names], values [..], btypes"""
    __slots__ = ("id", "name", "members", "values")

    def __init__(self, i, name, members):
        self.id, self.name, self.members, self.values = i, name, members, []


class Arr:
    __slots__ = ("id", "elem", "values", "rank", "lengths")

    def __init__(self, i, elem, values, rank=1, lengths=None):
        self.id, self.elem, self.values, self.rank, self.lengths = i, elem, values, rank, lengths


PRIM_NAMES = {1: "System.Boolean", 2: "System.Byte", 3: "System.Char", 5: "System.Decimal", 6: "System.Double",
              7: "System.Int16", 8: "System.Int32", 9: "System.Int64", 10: "System.SByte", 11: "System.Single",
              12: "System.TimeSpan", 13: "System.DateTime", 14: "System.UInt16", 15: "System.UInt32",
              16: "System.UInt64", 18: "System.String"}
_FMT = {2: "<B", 6: "<d", 7: "<h", 8: "<i", 9: "<q", 10: "<b", 11: "<f", 12: "<q", 13: "<Q", 14: "<H", 15: "<I", 16: "<Q"}
_NULLS = object()


class Reader:
    def __init__(self, data):
        self.d, self.p = memoryview(data), 0
        self.objs = {}      # object id -> str | Cls | Arr
        self.meta = {}      # metadata id -> (name, members, btypes, extras)
        self.libs = {}
        self.root = None
        self.warn = []

    def u8(self):
        if self.p >= len(self.d):
            raise NrbfError("unexpected end of stream")
        v = self.d[self.p]
        self.p += 1
        return v

    def unpack(self, fmt):
        n = struct.calcsize(fmt)
        if self.p + n > len(self.d):
            raise NrbfError("unexpected end of stream")
        v = struct.unpack_from(fmt, self.d, self.p)[0]
        self.p += n
        return v

    def i32(self):
        return self.unpack("<i")

    def lps(self):
        n, shift = 0, 0
        for _ in range(5):
            b = self.u8()
            n |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                break
        s = bytes(self.d[self.p:self.p + n])
        if len(s) != n:
            raise NrbfError("string past end of stream")
        self.p += n
        return s.decode("utf-8", "replace")

    def prim(self, t):
        if t == 1:
            return self.u8() != 0
        if t == 3:
            b = self.u8()
            n = 1 if b < 0x80 else 2 if b < 0xE0 else 3 if b < 0xF0 else 4
            s = bytes([b]) + bytes(self.d[self.p:self.p + n - 1])
            self.p += n - 1
            return s.decode("utf-8", "replace")
        if t in (5, 18):
            return self.lps()
        if t == 17:
            return None
        f = _FMT.get(t)
        if not f:
            raise NrbfError("unknown primitive type %d" % t)
        v = self.unpack(f)
        if t == 13:   # DateTime: 62-bit ticks + 2-bit kind
            v &= (1 << 62) - 1
        return v

    def class_info(self):
        oid, name, n = self.i32(), self.lps(), self.i32()
        return oid, name, [self.lps() for _ in range(n)]

    def member_types(self, n):
        bt = [self.u8() for _ in range(n)]
        ex = []
        for b in bt:
            if b in (0, 7):
                ex.append(self.u8())
            elif b == 3:
                ex.append(self.lps())
            elif b == 4:
                ex.append((self.lps(), self.i32()))
            else:
                ex.append(None)
        return bt, ex

    def read_class(self, oid, name, members, bt, ex):
        o = Cls(oid, name, members)
        self.objs[oid] = o
        for i in range(len(members)):
            if bt is not None and bt[i] == 0:
                o.values.append(self.prim(ex[i]))
            else:
                v = self.record()
                if v is _NULLS:
                    raise NrbfError("ObjectNullMultiple inside a class record")
                o.values.append(v)
        return Ref(oid)

    def read_elems(self, n, prim=None):
        out = []
        while len(out) < n:
            if prim is not None:
                out.append(self.prim(prim))
                continue
            v = self.record(multi=True)
            if isinstance(v, tuple) and v and v[0] is _NULLS:
                out.extend([None] * v[1])
            else:
                out.append(v)
        if len(out) > n:
            raise NrbfError("array null run past its length")
        return out

    def record(self, multi=False):
        t = self.u8()
        if t == 0:
            self.root = self.i32()
            self.i32()
            major, minor = self.i32(), self.i32()
            if major != 1 or minor != 0:
                raise NrbfError("unsupported NRBF version %d.%d" % (major, minor))
            return None
        if t == 1:
            oid, mid = self.i32(), self.i32()
            if mid not in self.meta:
                raise NrbfError("ClassWithId refers to unknown metadata %d" % mid)
            name, members, bt, ex = self.meta[mid]
            return self.read_class(oid, name, members, bt, ex)
        if t in (2, 3, 4, 5):
            oid, name, members = self.class_info()
            bt = ex = None
            if t in (4, 5):
                bt, ex = self.member_types(len(members))
            if t in (3, 5):
                self.i32()   # library id
            self.meta[oid] = (name, members, bt, ex)
            return self.read_class(oid, name, members, bt, ex)
        if t == 6:
            oid = self.i32()
            self.objs[oid] = self.lps()
            return Ref(oid)
        if t == 7:
            oid, at, rank = self.i32(), self.u8(), self.i32()
            lengths = [self.i32() for _ in range(rank)]
            if at in (3, 4, 5):
                [self.i32() for _ in range(rank)]
            bt, ex = self.member_types(1)
            n = 1
            for x in lengths:
                n *= x
            elem = _elem_name(bt[0], ex[0])
            vals = self.read_elems(n, ex[0] if bt[0] == 0 else None)
            if rank != 1:
                self.warn.append("multi-dimensional array (rank %d) flattened" % rank)
            self.objs[oid] = Arr(oid, elem, vals, rank, lengths)
            return Ref(oid)
        if t == 8:
            return self.prim(self.u8())
        if t == 9:
            return Ref(self.i32())
        if t == 10:
            return None
        if t == 11:
            raise StopIteration
        if t == 12:
            lid = self.i32()
            self.libs[lid] = self.lps()
            return self.record(multi)   # a library record precedes the object that uses it
        if t in (13, 14):
            n = self.u8() if t == 13 else self.i32()
            if not multi:
                raise NrbfError("ObjectNullMultiple outside an array")
            return (_NULLS, n)
        if t == 15:
            oid, n, pt = self.i32(), self.i32(), self.u8()
            self.objs[oid] = Arr(oid, PRIM_NAMES.get(pt, "System.Object"), [self.prim(pt) for _ in range(n)])
            return Ref(oid)
        if t in (16, 17):
            oid, n = self.i32(), self.i32()
            self.objs[oid] = Arr(oid, "System.Object" if t == 16 else "System.String", self.read_elems(n))
            return Ref(oid)
        raise NrbfError("unsupported record type %d at offset %d" % (t, self.p - 1))


def _elem_name(bt, ex):
    if bt == 0:
        return PRIM_NAMES.get(ex, "System.Object")
    if bt == 1:
        return "System.String"
    if bt == 3:
        return ex
    if bt == 4:
        return ex[0]
    if bt == 5:
        return "System.Object[]"
    if bt == 6:
        return "System.String[]"
    if bt == 7:
        return PRIM_NAMES.get(ex, "System.Object") + "[]"
    return "System.Object"


def is_nrbf(head):
    return (len(head) >= HEADER_MIN and head[0] == 0 and struct.unpack_from("<i", head, 9)[0] == 1
            and struct.unpack_from("<i", head, 13)[0] == 0)


def parse(data):
    """-> Reader with objs/root filled (raises NrbfError)"""
    if not is_nrbf(bytes(data[:HEADER_MIN])):
        raise NrbfError("not an NRBF stream")
    r = Reader(data)
    try:
        while True:
            r.record()
    except StopIteration:
        pass
    return r


# ---------------------------------------------------------------- type names


def split_type(name):
    """'NS.List`1[[A, asm],[B[], asm]]' -> ('NS.List`1', ['A', 'B[]']); arrays keep their '[]' suffix"""
    i = name.find("[[")
    if i < 0:
        return name, []
    base, rest, args, depth, cur = name[:i], name[i + 1:], [], 0, ""
    for ch in rest:
        if ch == "[":
            depth += 1
            if depth == 1:
                cur = ""
                continue
        elif ch == "]":
            depth -= 1
            if depth == 0:
                args.append(cur)
                continue
            if depth < 0:
                break
        if depth >= 1:
            cur += ch
    out = []
    for a in args:
        # strip the assembly qualifier: first ',' at bracket depth 0
        d = 0
        for j, ch in enumerate(a):
            if ch == "[":
                d += 1
            elif ch == "]":
                d -= 1
            elif ch == "," and d == 0:
                a = a[:j]
                break
        out.append(a.strip())
    return base, out


GENERIC_BCL = {"System.Collections.Generic.List`1": "l", "System.Collections.Generic.HashSet`1": "h",
               "System.Collections.Generic.Dictionary`2": "d"}
BOXED = {"System.Boolean", "System.Byte", "System.Char", "System.Double", "System.Int16", "System.Int32", "System.Int64",
         "System.SByte", "System.Single", "System.UInt16", "System.UInt32", "System.UInt64", "System.Decimal"}


def member_name(m):
    """'Base+<Text>k__BackingField' -> 'Text'; 'Base+_x' -> '_x'"""
    if "+" in m:
        m = m.rsplit("+", 1)[1]
    mm = re.match(r"^<(.+)>k__BackingField$", m)
    return mm.group(1) if mm else m


# ---------------------------------------------------------------- graph -> Lua


class Baker:
    def __init__(self, rd):
        self.rd = rd
        self.types, self.tidx = [], {}
        self.layouts, self.lidx = [], {}
        self.objs, self.oidx = [], {}
        self.stats = {"objects": 0, "classes": {}, "skipped": {}}
        self.warn = list(rd.warn)

    def tref(self, name):
        """type name -> index into types (1-based)"""
        name = name.strip()
        if name in self.tidx:
            return self.tidx[name]
        if name.endswith("[]"):
            spec = ["[]", self.tref(name[:-2])]
        else:
            base, args = split_type(name)
            spec = base if not args else [base] + [self.tref(a) for a in args]
        self.types.append(spec)
        self.tidx[name] = len(self.types)
        return self.tidx[name]

    def lay(self, key):
        if key not in self.lidx:
            self.layouts.append(key)
            self.lidx[key] = len(self.layouts)
        return self.lidx[key]

    def deref(self, v):
        return self.rd.objs.get(v.id) if isinstance(v, Ref) else v

    def value(self, v):
        """-> (kind, python value) with strings/enums/boxed primitives inlined and objects queued"""
        if v is None:
            return "r", None
        if isinstance(v, bool):
            return "b", v
        if isinstance(v, (int, float)):
            return "n", v
        if isinstance(v, str):
            return "s", v
        o = self.deref(v)
        if o is None:
            self.warn.append("dangling reference %d" % v.id)
            return "r", None
        if isinstance(o, str):
            return "s", o
        if isinstance(o, Cls):
            if o.members == ["value__"]:
                return self.value(o.values[0])
            if o.name in BOXED and o.members == ["m_value"]:
                return self.value(o.values[0])
        return "r", self.obj(o)

    def obj(self, o):
        if o.id in self.oidx:
            return self.oidx[o.id]
        self.objs.append(None)
        i = len(self.objs)
        self.oidx[o.id] = i
        self.objs[i - 1] = self.node(o)
        return i

    def node(self, o):
        self.stats["objects"] += 1
        if isinstance(o, Arr):
            elem = o.elem
            ks, vs = self.values(o.values)
            return [self.lay(("a", self.tref(elem), None, ks))] + vs
        base, args = split_type(o.name)
        kind = GENERIC_BCL.get(base)
        m = dict(zip(o.members, o.values))
        if kind in ("l", "h"):
            items = m.get("_items") if kind == "l" else m.get("Elements")
            arr = self.deref(items) if items is not None else None
            vals = list(arr.values) if isinstance(arr, Arr) else []
            if kind == "l":
                vals = vals[:int(m.get("_size") or 0)]
            ks, vs = self.values(vals)
            return [self.lay((kind, self.tref(args[0] if args else "System.Object"), None, ks))] + vs
        if kind == "d":
            kv = self.deref(m.get("KeyValuePairs")) if m.get("KeyValuePairs") is not None else None
            flat = []
            for p in (kv.values if isinstance(kv, Arr) else []):
                po = self.deref(p)
                pm = dict(zip(po.members, po.values)) if isinstance(po, Cls) else {}
                flat += [pm.get("key"), pm.get("value")]
            ks, vs = self.values(flat, pairs=True)
            ta = args + ["System.Object"] * (2 - len(args))
            return [self.lay(("d", self.tref(ta[0]), self.tref(ta[1]), ks))] + vs
        if base.startswith("System.") and not base.startswith("System.Collections.Generic.KeyValuePair"):
            self.stats["skipped"][base] = self.stats["skipped"].get(base, 0) + 1
        self.stats["classes"][o.name] = self.stats["classes"].get(o.name, 0) + 1
        names, ks, vs = [], "", []
        for mn, mv in zip(o.members, o.values):
            k, v = self.value(mv)
            names.append(member_name(mn))
            ks += k
            vs.append(v)
        return [self.lay(("c", self.tref(o.name), tuple(names), ks))] + vs

    def values(self, vals, pairs=False):
        kv = [self.value(v) for v in vals]
        if pairs:
            kk = {k for k, _ in kv[0::2]}
            vk = {k for k, _ in kv[1::2]}
            ks = (kk.pop() if len(kk) == 1 else "m") + (vk.pop() if len(vk) == 1 else "m")
            if not kv:
                ks = "rr"
            out = []
            for i, (k, v) in enumerate(kv):
                out.append(self.mixed(k, v) if ks[i % 2] == "m" else v)
            return ks, out
        kinds = {k for k, _ in kv}
        if len(kinds) <= 1:
            return (kinds.pop() if kinds else "r"), [v for _, v in kv]
        if kinds <= {"r", "s"} and all(v is None for k, v in kv if k == "r"):
            return "s", [v for _, v in kv]
        return "m", [self.mixed(k, v) for k, v in kv]

    @staticmethod
    def mixed(k, v):
        if k == "r":
            return ("ref", v)
        return v

    def bake(self):
        if self.rd.root is None or self.rd.root not in self.rd.objs:
            raise NrbfError("stream has no root object")
        kind, root = self.value(Ref(self.rd.root))
        if kind != "r" or root is None:
            raise NrbfError("root is not an object")
        return root


def lua_value(v):
    if v is None or v is False:
        return "false"
    if v is True:
        return "true"
    if isinstance(v, tuple):
        return "{}" if v[1] is None else "{%d}" % v[1]
    if isinstance(v, str):
        return lua_str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return "(0/0)" if v != v else ("(1/0)" if v > 0 else "(-1/0)")
        if v == int(v) and abs(v) < 2 ** 53:
            return str(int(v))
        return repr(v)
    return str(v)


_ESC = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\0": "\\0"}


def lua_str(s):
    """Lua string literal (the file is written as UTF-8, so non-ASCII stays as its UTF-8 bytes)"""
    out = []
    for ch in s:
        if ch in _ESC:
            out.append(_ESC[ch])
        elif ord(ch) < 32 or ord(ch) == 127:
            out.append("\\%03d" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def lua_spec(spec):
    if isinstance(spec, str):
        return lua_str(spec)
    return "{" + ", ".join(lua_str(x) if isinstance(x, str) else str(x) for x in spec) + "}"


def emit(b, root, nid):
    """-> (header Lua for index.lua, [part sources]); parts are lists of objects, 500 per function"""
    parts, cur, size, fn = [], [], 0, []
    for o in b.objs:
        s = "{" + ",".join(lua_value(v) for v in o) + "}"
        if size + len(s) > PART_MAX and (cur or fn):
            parts.append((fn, cur))
            cur, fn, size = [], [], 0
        cur.append(s)
        size += len(s) + 2
        if len(cur) >= 500:
            fn.append(cur)
            cur = []
    if cur or fn:
        parts.append((fn, cur))
    srcs = []
    for fns, rest in parts:
        chunks = fns + ([rest] if rest else [])
        body = ["-- cs2lua nrbf.py: baked BinaryFormatter objects (engine/cs_nrbf.lua)", "local o, n = {}, 0",
                "local function add(t) for i = 1, #t do o[n + i] = t[i] end n = n + #t end"]
        for c in chunks:   # one function per 500 objects: Lua 5.1 caps constants per function
            body.append("add((function() return {\n" + ",\n".join(c) + "\n} end)())")
        body.append("return o")
        srcs.append("\n".join(body) + "\n")
    lays = []
    for k, a, bb, ks in b.layouts:
        names = "{" + ",".join(lua_str(x) for x in bb) + "}" if isinstance(bb, tuple) else (str(bb) if bb else "false")
        lays.append("{%s,%d,%s,%s}" % (lua_str(k), a, names, lua_str(ks)))
    head = ("{id = %s, parts = %d, root = %d, objects = %d,\n   types = {%s},\n   layouts = {%s}}"
            % (lua_str(nid), len(srcs), root, len(b.objs), ", ".join(lua_spec(t) for t in b.types), ",\n    ".join(lays)))
    return head, srcs


# ---------------------------------------------------------------- project scan

SKIP_DIRS = {".mono", ".import", ".godot", "bin", "obj", ".git", "_mono_referenced_assemblies", "addons"}
SKIP_EXT = {".cs", ".gd", ".tscn", ".tres", ".import", ".godot", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".ogg",
            ".wav", ".mp3", ".ttf", ".otf", ".fnt", ".shader", ".gdshader", ".json", ".csv", ".txt", ".md", ".po",
            ".pot", ".cfg", ".csproj", ".sln", ".dll", ".pdb", ".so", ".exe", ".pck", ".uid", ".translation"}


def project_keys(proj):
    """string project settings usable as AES keys (UTF-8 length 16/24/32): [(setting, bytes)]"""
    p = os.path.join(proj, "project.godot")
    out, sec = [], ""
    try:
        txt = open(p, encoding="utf-8", errors="replace").read()
    except OSError:
        return out
    for line in txt.splitlines():
        m = re.match(r"^\[([^\]]+)\]\s*$", line)
        if m:
            sec = m.group(1)
            continue
        m = re.match(r'^([\w/.\-]+)\s*=\s*"((?:[^"\\]|\\.)*)"\s*$', line)
        if m:
            k = m.group(2).encode("utf-8")
            if len(k) in (16, 24, 32):
                out.append(("%s/%s" % (sec, m.group(1)), k))
    return out


def detect(path, keys):
    """-> (data bytes, key setting or None) when the file is NRBF (plain or AES-encrypted with one of keys), else None"""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(32)
    except OSError:
        return None
    if is_nrbf(head):
        return open(path, "rb").read(), None
    if size < 32 or size % 16:
        return None
    for name, k in keys:
        if is_nrbf(aes_cbc_decrypt(head, k, unpad=False)):
            return aes_cbc_decrypt(open(path, "rb").read(), k), name
    return None


def bake(proj, out_cs):
    """scan proj, write out_cs/nrbf/ (see module doc) -> report dict"""
    keys = project_keys(proj)
    rep = {"files": [], "errors": []}
    found = []
    for d, dirs, files in os.walk(proj):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not x.startswith("."))
        if os.path.exists(os.path.join(d, ".gdignore")):
            dirs[:] = []
            continue
        for f in sorted(files):
            if os.path.splitext(f)[1].lower() in SKIP_EXT or f.startswith("._"):
                continue
            p = os.path.join(d, f)
            try:
                r = detect(p, keys)
            except ValueError as e:
                rep["errors"].append("%s: %s" % (os.path.relpath(p, proj), e))
                continue
            if r:
                found.append((p, r))
    nd = os.path.join(out_cs, "nrbf")
    if not found:
        return rep
    os.makedirs(nd, exist_ok=True)
    entries = []
    for n, (p, (data, keyname)) in enumerate(found, 1):
        rel = os.path.relpath(p, proj).replace(os.sep, "/")
        try:
            b = Baker(parse(data))
            root = b.bake()
        except (NrbfError, IndexError, struct.error) as e:
            rep["errors"].append("%s: %s" % (rel, e))
            continue
        nid = str(n)
        head, srcs = emit(b, root, nid)
        for k, s in enumerate(srcs, 1):
            with open(os.path.join(nd, "%s_%d.lua" % (nid, k)), "w", encoding="utf-8") as fh:
                fh.write(s)
        with open(os.path.join(nd, nid + ".bin"), "wb") as fh:
            fh.write(MAGIC + nid.encode() + b"\n")
        entries.append("  [%s] = %s" % (lua_str("res://" + rel), head))
        rep["files"].append({"res": "res://" + rel, "key": keyname, "bytes": len(data), "objects": len(b.objs),
                             "layouts": len(b.layouts), "lua_bytes": sum(len(s) for s in srcs), "parts": len(srcs),
                             "skipped_system": b.stats["skipped"], "warn": sorted(set(b.warn))[:10]})
    with open(os.path.join(nd, "index.lua"), "w", encoding="utf-8") as fh:
        fh.write("-- cs2lua nrbf.py: res path -> baked BinaryFormatter graph (engine/cs_nrbf.lua)\nreturn {\n%s\n}\n"
                 % ",\n".join(entries))
    return rep
