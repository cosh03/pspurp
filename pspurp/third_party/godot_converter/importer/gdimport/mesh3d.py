"""3D meshes from a real-Godot dump (importer/m3d_export.py) -> .m3d files, imported-scene Lua, manifest entries.

Contract: work/3d/M3D.md (sections 2 and 3). `gdimport --m3d <dumpdir>`:
- every dumped mesh -> gd/m3d/<n>.m3d (n = index in sorted key order), manifest m3d[<key>] = path;
- every dumped imported scene (.glb/.gltf/...) -> gd/<path>.scn.lua (normal scene Lua, G4 class names) + manifest
  res[<scene>] = {k="scene", f=..., deps=<its textures>};
- dumped images -> textures through the normal texture path (manifest tex entries under the image key); every texture
  a 3D material uses stays <= TEX3D_MAX px per side (one GE tile).
Geometry: de-indexed GU_TRIANGLES lists in Godot's winding (strips are unrolled), long edges split for the GE guard
band, positions s16 relative to one per-mesh centre/scale, normals s8, UVs f32, optional RGBA8888 colour.
"""
import hashlib
import math
import os
import struct
import json

MAGIC = b"M3D1"
HDR, REC = 64, 96
REC_FMT = "<IIIIII4fIf4f4fIIf4x"
VT_TEX32F, VT_COL8888, VT_N8, VT_V16 = 3, 7 << 2, 1 << 5, 2 << 7
GU_TRIANGLES = 3
MF_UNSHADED, MF_BLEND, MF_SCISSOR, MF_VCOL, MF_NODEPTH, MF_LINEAR, MF_REPEAT, MF_MAT, MF_SHADER = (
    1, 2, 4, 1 << 5, 1 << 6, 1 << 7, 1 << 8, 1 << 9, 1 << 10)
MF_TRI_LOCAL, MF_TRI_WORLD = 1 << 11, 1 << 12   # uv1 triplanar: the runtime projects UVs (uv scale/offset xyz = record
                                                # uv_scale, uv_off + uv_z: scale z @76, offset z @88)
MAX_EXTRA_TRIS = 4096          # guard-band splits per mesh
SPLIT_LEN = 2.0                # mesh-space edge length above which triangles are split (runtime clips near the camera)
PARTICLE_TRIS = 12             # a particle's mesh is split to this many triangles at most (part3d.c BATCH_VERTS: drawn in one batch)
SCENE_BYTES = 8 << 20          # vertex data one scene's own meshes may take: they stay in memory once drawn (a real PSP has ~39 MB for all)
TEX3D_MAX = 512
P_TRIANGLES, P_STRIP = 3, 4    # dump prim (Godot 4 numbering)


def _align(n, a):
    return (n + a - 1) // a * a


# ---- geometry
def triangles(s):
    """Vertex index triples of a dumped surface in Godot's order (indices or sequential; strips unrolled with
    alternating winding, degenerate strip triangles dropped). None: primitive the GE path does not take."""
    nv = len(s.get("v") or []) // 3
    idx = s.get("i") or list(range(nv))
    prim = s.get("prim", P_TRIANGLES)
    if prim == P_TRIANGLES:
        return [tuple(idx[k:k + 3]) for k in range(0, len(idx) - 2, 3)]
    if prim == P_STRIP:
        out = []
        for k in range(len(idx) - 2):
            a, b, c = idx[k], idx[k + 1], idx[k + 2]
            if a == b or b == c or a == c:
                continue
            out.append((a, b, c) if k % 2 == 0 else (b, a, c))
        return out
    return None


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _norm(v):
    l = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return (v[0] / l, v[1] / l, v[2] / l) if l > 1e-12 else (0.0, 0.0, 0.0)


def face_normal(a, b, c):
    """Godot's front-face normal of a clockwise triangle (Plane(a, b, c): (a - c) x (a - b))."""
    return _norm(_cross(_sub(a, c), _sub(a, b)))


def _mid(x, y):
    return tuple((p + q) * 0.5 for p, q in zip(x, y))


def _d2(a, b):
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2


def split_long(tris, limit, budget):
    """Split triangles (each 3 vertices = (pos, nrm, uv, col)) until no edge is longer than limit: the longest edge
    is halved (all attributes interpolated, normals renormalised), recursively, depth first so the order stays stable.
    budget: extra triangles allowed (shared by the caller's surfaces). Returns (tris, extra)."""
    if limit <= 0:
        return list(tris), 0
    lim2 = limit * limit
    out, extra = [], 0
    stack = list(reversed(tris))
    while stack:
        t = stack.pop()
        e = [_d2(t[0][0], t[1][0]), _d2(t[1][0], t[2][0]), _d2(t[2][0], t[0][0])]
        k = max(range(3), key=lambda i: e[i])
        if e[k] <= lim2 or extra >= budget:
            out.append(t)
            continue
        a, b, c = t[k], t[(k + 1) % 3], t[(k + 2) % 3]
        m = tuple(_mid(x, y) if x is not None else None for x, y in zip(a, b))
        if m[1] is not None:
            m = (m[0], _norm(m[1])) + m[2:]
        extra += 1
        stack.append((m, b, c))          # both halves keep the source winding (cyclic order a -> b -> c)
        stack.append((a, m, c))
    return out, extra


def split_all(surfs, limit=SPLIT_LEN):
    """split_long of a whole mesh ([tris] per surface) -> ([tris], budget left). A mesh too big for the budget is split less finely
    all over: spent face after face, the budget went to the first side of a 200 m floor and its top stayed two triangles, which the
    GE drops as a whole near the camera."""
    while True:
        out, budget = [], MAX_EXTRA_TRIS
        for tris in surfs:
            tris, extra = split_long(tris, limit, budget)
            budget -= extra
            if budget <= 0:
                break
            out.append(tris)
        if budget > 0:
            return out, budget
        limit *= 1.25
        if not limit < 1e9:                 # broken coordinates (nan): never short enough
            return [list(t) for t in surfs], MAX_EXTRA_TRIS


# ---- material
def mat_fields(mat, notes):
    """Record fields of a dumped material dict (None = no material: white, shaded, opaque, back-culled)."""
    f = {"albedo": [1.0, 1.0, 1.0, 1.0], "flags": MF_LINEAR | MF_REPEAT, "scissor": 0.5, "uv_scale": [1.0, 1.0],
         "uv_off": [0.0, 0.0], "emission": [0.0, 0.0, 0.0], "tex": None, "uv_z": [1.0, 0.0]}
    if mat is None:
        return f
    fl = MF_MAT
    if mat.get("shader"):
        fl |= MF_SHADER
    if mat.get("unshaded"):
        fl |= MF_UNSHADED
    tr = int(mat.get("transparency") or 0)
    if tr in (1, 4):
        fl |= MF_BLEND
    elif tr in (2, 3):                 # alpha hash: dithered cut-out, closest GE look is the scissor test
        fl |= MF_SCISSOR
        if tr == 3:
            notes["alpha hash as scissor"] = notes.get("alpha hash as scissor", 0) + 1
    cull = int(mat.get("cull") or 0)
    fl |= (cull & 3) << 3
    if mat.get("vcol"):
        fl |= MF_VCOL
    if mat.get("no_depth"):
        fl |= MF_NODEPTH
    if mat.get("filter", 1):
        fl |= MF_LINEAR
    if mat.get("repeat", True):
        fl |= MF_REPEAT
    tri = int(mat.get("triplanar") or 0)
    if tri:
        fl |= MF_TRI_WORLD if tri == 2 else MF_TRI_LOCAL
        if mat.get("uv_z"):
            f["uv_z"] = [float(x) for x in mat["uv_z"][:2]]
    f["flags"] = fl
    if mat.get("albedo"):
        f["albedo"] = [float(x) for x in (list(mat["albedo"]) + [1.0] * 4)[:4]]
    if mat.get("scissor") is not None:
        f["scissor"] = float(mat["scissor"])
    for k in ("uv_scale", "uv_off"):
        if mat.get(k):
            f[k] = [float(x) for x in mat[k][:2]]
    if mat.get("emission"):
        f["emission"] = [float(x) for x in mat["emission"][:3]]
    f["tex"] = mat.get("tex")
    return f


# ---- .m3d
def fit_scenes(sizes, build, cap=SCENE_BYTES):
    """sizes: {mesh key: (bytes, extra triangles)} at SPLIT_LEN; build(key, limit) -> the same of a coarser split. Scenes (the keys'
    part before "::") whose meshes take more than cap get a longer edge until they fit or nothing is split. -> {scene: limit}"""
    out = {}
    groups = {}
    for k in sizes:
        groups.setdefault(k.split("::")[0], []).append(k)
    for res, keys in groups.items():
        limit = SPLIT_LEN
        while sum(sizes[k][0] for k in keys) > cap and any(sizes[k][1] for k in keys) and limit < 1e9:
            limit *= 1.5
            for k in keys:
                if sizes[k][1]:
                    sizes[k] = build(k, limit)
            out[res] = limit
    return out


def build_particle_mesh(m, first):
    """first: build_mesh(m) -> the same split less finely: up to 200 particles draw it, a 60 m mist quad was 4096 triangles for each"""
    out, limit = first, SPLIT_LEN
    while out[1]["extra"] and out[1]["tris"] > PARTICLE_TRIS and limit < 1e9:
        limit *= 1.5
        out = build_mesh(m, {}, limit)
    return out


def build_mesh(m, notes=None, limit=SPLIT_LEN):
    """Dumped mesh dict -> (bytes, info {surfaces, tris, verts, extra})."""
    notes = notes if notes is not None else {}
    aabb = [float(x) for x in (m.get("aabb") or [0] * 6)][:6]
    surfs = []
    for s in m.get("surfaces", []):
        tri_idx = triangles(s)
        v = s.get("v") or []
        if tri_idx is None:
            k = "primitive %s skipped" % s.get("prim")
            notes[k] = notes.get(k, 0) + 1
            tri_idx = []
        pos = [tuple(v[i:i + 3]) for i in range(0, len(v) - 2, 3)]
        nv = len(pos)
        n = s.get("n")
        nrm = [tuple(n[i:i + 3]) for i in range(0, len(n) - 2, 3)] if n and len(n) >= nv * 3 else None
        uv = s.get("uv")
        uvs = [tuple(uv[i:i + 2]) for i in range(0, len(uv) - 1, 2)] if uv and len(uv) >= nv * 2 else None
        mat = s.get("mat")
        c = s.get("c")
        cols = None
        if c and len(c) >= nv * 4:
            if mat is not None and (mat.get("vcol") or mat.get("shader")):
                cols = [tuple(c[i:i + 4]) for i in range(0, len(c) - 3, 4)]
                if all(_rgba8(x) == 0xFFFFFFFF for x in cols):
                    cols = None
            else:
                notes["vertex colours unused by the material (dropped)"] = notes.get(
                    "vertex colours unused by the material (dropped)", 0) + 1
        if nrm is None and tri_idx:
            notes["surface without normals (face normals)"] = notes.get("surface without normals (face normals)", 0) + 1
        tris = []
        for t in tri_idx:
            if max(t) >= nv or min(t) < 0:
                continue
            fn = face_normal(pos[t[0]], pos[t[1]], pos[t[2]]) if nrm is None else None
            tris.append(tuple((pos[i], nrm[i] if nrm else fn, uvs[i] if uvs else (0.0, 0.0),
                               cols[i] if cols else None) for i in t))
        surfs.append((tris, cols is not None, mat_fields(mat, notes)))
    split, budget = split_all([s[0] for s in surfs], limit)
    surfs = [(t,) + s[1:] for t, s in zip(split, surfs)]
    # quantisation: one centre/scale for every surface of the mesh
    allp = [vx[0] for tris, _, _ in surfs for t in tris for vx in t]
    if allp:
        lo = [min(p[i] for p in allp) for i in range(3)]
        hi = [max(p[i] for p in allp) for i in range(3)]
    else:
        lo, hi = aabb[0:3], [aabb[i] + aabb[i + 3] for i in range(3)]
    qc = [(lo[i] + hi[i]) * 0.5 for i in range(3)]
    qs = [(hi[i] - lo[i]) * 0.5 if hi[i] - lo[i] > 2e-9 else 1.0 for i in range(3)]

    strings = b""
    str_off = HDR + REC * len(surfs)
    tex_pos = []
    for _, _, f in surfs:
        if f["tex"]:
            b = f["tex"].encode("utf-8")
            tex_pos.append((str_off + len(strings), len(b)))
            strings += b + b"\0"
        else:
            tex_pos.append((0, 0))
    off = _align(str_off + len(strings), 16)
    blocks, recs = [], []
    ntris = nverts = 0
    for (tris, has_col, f), (toff, tlen) in zip(surfs, tex_pos):
        stride = 24 if has_col else 20
        vt = VT_TEX32F | VT_N8 | VT_V16 | (VT_COL8888 if has_col else 0)
        vb = bytearray()
        for t in tris:
            for p, n, uv, col in t:
                vb += struct.pack("<ff", float(uv[0]), float(uv[1]))
                if has_col:
                    vb += struct.pack("<I", _rgba8(col))
                vb += struct.pack("<bbbx", *(_s8(x) for x in n))
                vb += struct.pack("<hhhxx", *(_q(p[i], qc[i], qs[i]) for i in range(3)))
        nv = len(tris) * 3
        ntris += len(tris)
        nverts += nv
        recs.append(struct.pack(REC_FMT, vt, GU_TRIANGLES, nv, stride, off, len(vb), *f["albedo"],
                                f["flags"], f["scissor"], *f["uv_scale"], *f["uv_off"], *f["emission"], f["uv_z"][0],
                                toff, tlen, f["uv_z"][1]))
        blocks.append((off, bytes(vb)))
        off = _align(off + len(vb), 16)
    head = MAGIC + struct.pack("<HH", len(surfs), 0) + struct.pack("<6f", *aabb) + struct.pack("<3f3f", *qc, *qs) \
        + struct.pack("<II", 0, 0)
    out = bytearray(head + b"".join(recs) + strings)
    for o, b in blocks:
        out += b"\0" * (o - len(out))
        out += b
    extra_total = MAX_EXTRA_TRIS - budget
    return bytes(out), {"surfaces": len(surfs), "tris": ntris, "verts": nverts, "extra": extra_total,
                        "tex": sorted({f["tex"] for _, _, f in surfs if f["tex"]})}


def _q(p, c, s):
    return max(-32768, min(32767, int(round((p - c) / s * 32768.0))))


def _s8(x):
    return max(-127, min(127, int(round(float(x) * 127.0))))


def _u8(x):
    return max(0, min(255, int(round(float(x) * 255.0))))


def _rgba8(c):
    r, g, b, a = (list(c) + [1.0] * 4)[:4]
    return (_u8(a) << 24) | (_u8(b) << 16) | (_u8(g) << 8) | _u8(r)


def parse(data):
    """.m3d bytes -> dict (tests, tools): header fields + surface records + raw vertex blocks."""
    assert data[:4] == MAGIC
    ns, flags = struct.unpack_from("<HH", data, 4)
    d = {"nsurf": ns, "flags": flags, "aabb": struct.unpack_from("<6f", data, 8),
         "qc": struct.unpack_from("<3f", data, 32), "qs": struct.unpack_from("<3f", data, 44), "surfaces": []}
    for k in range(ns):
        r = struct.unpack_from(REC_FMT, data, HDR + REC * k)
        s = dict(vtype=r[0], prim=r[1], nvert=r[2], stride=r[3], voff=r[4], vbytes=r[5], albedo=r[6:10],
                 mflags=r[10], scissor=r[11], uv_scale=r[12:14], uv_off=r[14:16], emission=r[16:19],
                 tex_off=r[20], tex_len=r[21], uv_z=(r[19], r[22]))
        s["tex"] = data[s["tex_off"]:s["tex_off"] + s["tex_len"]].decode("utf-8") if s["tex_off"] else None
        s["data"] = data[s["voff"]:s["voff"] + s["vbytes"]]
        d["surfaces"].append(s)
    return d


def vertices(d, s):
    """Decoded vertices of a parsed surface: [(pos xyz, normal xyz s8/127, uv, rgba u32|None)]."""
    out = []
    col = bool(s["vtype"] & VT_COL8888)
    for k in range(s["nvert"]):
        b = s["data"][k * s["stride"]:(k + 1) * s["stride"]]
        u, v = struct.unpack_from("<ff", b, 0)
        o = 8
        c = None
        if col:
            c = struct.unpack_from("<I", b, 8)[0]
            o = 12
        n = struct.unpack_from("<bbb", b, o)
        q = struct.unpack_from("<hhh", b, o + 4)
        p = tuple(d["qc"][i] + d["qs"][i] * q[i] / 32768.0 for i in range(3))
        out.append((p, tuple(x / 127.0 for x in n), (u, v), c))
    return out


# ---- importer side
class Mesh3D:
    """Glue for gdimport (Importer.m3d): prepare() before textures are planned, write() after they are written."""

    def __init__(self, imp, dumpdir=None, data=None):
        """dumpdir: a real-Godot dump (dump.json + img/); data: a dump dict built without Godot (gltf.py, image
        paths absolute). Both given: the dump wins, data only adds the meshes/scenes/images the dump lacks."""
        self.imp = imp
        self.dir = os.path.abspath(dumpdir) if dumpdir else ""
        self.d = {"meshes": {}, "scenes": {}, "images": {}, "notes": {}}
        if dumpdir:
            with open(os.path.join(self.dir, "dump.json"), encoding="utf-8") as f:
                self.d = json.load(f)
        if data:
            self.merge(data)
        self.notes = dict(self.d.get("notes") or {})
        self.tex3d = set()
        self.mesh_tex = {}             # mesh key -> texture keys its surfaces use (scene deps)
        self.alias = {}                # image key -> the key of the equal picture stored for both (prepare)

    def merge(self, data):
        """Add a dump dict's entries under keys this dump does not have yet (notes are summed)."""
        for part in ("meshes", "scenes", "images"):
            dst = self.d.setdefault(part, {})
            for k, v in (data.get(part) or {}).items():
                dst.setdefault(k, v)
        notes = self.d.setdefault("notes", {})
        for k, v in (data.get("notes") or {}).items():
            notes[k] = notes.get(k, 0) + v

    def prepare(self):
        """Dumped images -> textures (res key = image key); every texture a 3D material names is kept <= 512 px."""
        from . import textures
        imp = self.imp
        mats = [s.get("mat") for m in self.d.get("meshes", {}).values() for s in m.get("surfaces", []) if s.get("mat")]
        same, alias = {}, {}         # pictures saved into many meshes / materials: one texture for all with these pixels
        for key, rel in sorted((self.d.get("images") or {}).items()):
            if key in imp.tex:
                continue
            p = os.path.join(self.dir, rel)
            t = textures.Tex(key, p)
            fm = next((m for m in mats if m.get("tex") == key), {})
            t.filter = "linear" if fm.get("filter", 1) else "nearest"
            t.rep = bool(fm.get("repeat", True))
            try:
                from PIL import Image
                with Image.open(p) as im:
                    t.w, t.h = im.size
                    if im.width * im.height <= 1 << 24:
                        px = (im.size, t.filter, t.rep, hashlib.sha256(im.convert("RGBA").tobytes()).digest())
                        if px in same:
                            alias[key] = same[px]
                            continue
                        same[px] = key
            except Exception as e:                            # noqa: BLE001
                t.err = "open: %s" % (str(e)[:100],)
            imp.tex[key] = t
        for m in mats:
            if m.get("tex") in alias:
                m["tex"] = alias[m["tex"]]
        self.alias = alias
        for m in mats:
            k = m.get("tex")
            if k:
                self.tex3d.add(k)
                t = imp.tex.get(k)
                if t is not None:
                    t.max_side = min(t.max_side, TEX3D_MAX)
                    t.tex3d = True
                    # GU_REPEAT wraps at the padded pow2 size: a repeating non-pow2 texture would tile its padding
                    t.pow2 = t.pow2 or bool(m.get("repeat", True))
                else:
                    self.notes["material texture not found: " + k] = 1

    def write(self):
        imp = self.imp
        man = {}
        for k, first in self.alias.items():      # a script may still load() the picture under its own key
            if first in imp.res and k not in imp.res:
                imp.res[k] = dict(imp.res[first])
        rep = {"meshes": {}, "notes": self.notes}
        tot = {"m3d_meshes": 0, "m3d_surfaces": 0, "m3d_tris": 0, "m3d_tris_before_split": 0, "m3d_bytes": 0}
        built = {key: build_mesh(self.d["meshes"][key], self.notes) for key in sorted(self.d.get("meshes", {}))}

        def again(key, limit):
            built[key] = build_mesh(self.d["meshes"][key], {}, limit)
            return len(built[key][0]), built[key][1]["extra"]
        coarse = fit_scenes({k: (len(b[0]), b[1]["extra"]) for k, b in built.items()}, again)
        if coarse:
            rep["split_len"] = {r: round(v, 2) for r, v in coarse.items()}
        for key in sorted((imp.particle_meshes - imp.shown_meshes) & set(built)):
            built[key] = build_particle_mesh(self.d["meshes"][key], built[key])
        for n, key in enumerate(sorted(built)):
            data, info = built.pop(key)
            rel = "m3d/%d.m3d" % n
            with open(imp.outp(rel), "wb") as f:
                f.write(data)
            man[key] = "gd/" + rel
            rep["meshes"][key] = {"f": rel, "surfaces": info["surfaces"], "tris": info["tris"], "bytes": len(data),
                                  "split_tris": info["extra"]}
            tot["m3d_meshes"] += 1
            tot["m3d_surfaces"] += info["surfaces"]
            tot["m3d_tris"] += info["tris"]
            tot["m3d_tris_before_split"] += info["tris"] - info["extra"]
            tot["m3d_bytes"] += len(data)
            self.mesh_tex[key] = info["tex"]
            if "::" not in key and key not in imp.res:       # Mesh resource file (.obj, .mesh): load() gets an ArrayMesh
                e = {"k": "mesh"}
                deps = sorted(t for t in info["tex"] if t in imp.res)
                if deps:
                    e["deps"] = deps
                imp.res[key] = e
        if man:
            imp.man["m3d"] = man
        for path, sc in sorted((self.d.get("scenes") or {}).items()):
            data = self.scene_lua(sc)
            rel = path[6:] + ".scn.lua"
            imp.write_lua(rel, data)
            e = {"k": "scene", "f": "gd/" + rel}
            deps = sorted({t for nd in sc.get("nodes", []) if nd.get("mesh")
                           for t in self.mesh_tex.get(nd["mesh"], []) if t in imp.res})
            if deps:
                e["deps"] = deps
            imp.res[path] = e
        imp.stats.update(tot)
        rep["tris"] = tot["m3d_tris"]                           # after the guard-band split
        rep["tris_before_split"] = tot["m3d_tris_before_split"]
        imp.rep["m3d"] = rep
        return man

    def scene_lua(self, sc):
        """Dumped imported scene -> scene Lua table (same shape as resconv.Conv scenes)."""
        imp = self.imp
        g3 = imp.g3
        sub, subi, nodes = [], {}, []
        for nd in sc.get("nodes", []):
            t = imp.names.class_name(nd.get("type") or "Node", g3)
            imp.types_seen.add(t)
            props = {}
            xf = nd.get("xf")
            if xf and [float(x) for x in xf] != [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]:
                props["transform"] = ["T3"] + [float(x) for x in xf]
            if nd.get("visible") is False:
                props["visible"] = False
            for k, v in sorted((nd.get("props") or {}).items()):
                props[imp.names.prop_name(k, g3, t)] = v
            mk = nd.get("mesh")
            if mk:
                if mk not in subi:
                    sub.append({"type": "ArrayMesh", "path": mk, "p": {}})
                    subi[mk] = len(sub)
                props["mesh"] = ["sub", subi[mk]]
            parent = nd.get("parent", -1)
            nodes.append({"n": str(nd.get("name", "")), "t": t, "p": parent + 1 if parent >= 0 else 0, "props": props})
        return {"v": 1, "godot": 3 if g3 else 4, "ext": [], "sub": sub, "nodes": nodes, "conn": [], "editable": []}
