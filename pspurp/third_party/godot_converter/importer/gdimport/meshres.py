"""Meshes built into .tscn/.tres files -> m3d dump mesh dicts (work/3d/M3D.md section 1) without a real-Godot dump.

- PrimitiveMesh sub-resources (G3 CubeMesh/PlaneMesh/QuadMesh/SphereMesh/CylinderMesh/CapsuleMesh/PrismMesh, G4 BoxMesh and
  the same others) are generated like scene/resources/primitive_meshes.cpp of that version (vertex order, UVs, normals;
  G3 prism right-face normal fixed in 3.3.1, ellipsoid sphere normals from 3.4.0, cylinder slope normals from 3.5.2,
  center_offset from 3.4; G4 4.4+ only changes rounding at seams), flip_faces. minor = (minor, patch) or minor alone
  (= latest patch, as ref/run.py picks it).
- ArrayMesh sub-resources: G3 `surfaces/N` dicts (array_data/array_index_data in VisualServer layout: compression flags,
  octahedral normals, split_stream project setting; or the old "arrays" list of Pool arrays), G4 `_surfaces` (4.0/4.1
  format version 1: interleaved vertex_data; 4.2+ version 2: positions block then normal/tangent block,
  ARRAY_FLAG_COMPRESS_ATTRIBUTES positions/normals/UVs), decoded like VisualServer/RenderingServer::_get_array_from_surface.
- surface material = the mesh's material / surface "material" (built-in sub-resource or external file, gltf.material_props).
Keys: "<res>::<sub id>" for sub-resources, "<res>" for a .tres whose main resource is a mesh (export3/4.gd do the same).
Not handled (noted): TorusMesh/TextMesh/PointMesh/trail meshes, blend shapes, skins.
"""
import math
import struct

from common.variant import ExtRef, GArray, GDict, Packed, SubRef, Typed

PRIM_TYPES = {"CubeMesh", "BoxMesh", "PlaneMesh", "QuadMesh", "SphereMesh", "CylinderMesh", "CapsuleMesh", "PrismMesh"}
SKIP_TYPES = {"TorusMesh", "TextMesh", "PointMesh", "TubeTrailMesh", "RibbonTrailMesh"}   # renderable, not generated (noted)
G3_PRIM = {0: 0, 1: 1, 2: 2, 4: 3, 5: 4}        # G3 Mesh.PrimitiveType -> dump prim (Godot 4 numbering)
TAU = 2.0 * math.pi


def _num(v, d):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else d


def _vec(v, n, d):
    if isinstance(v, Typed) and len(v.args) >= n:
        return [float(x) for x in v.args[:n]]
    return list(d)


def _norm(x, y, z):
    l = math.sqrt(x * x + y * y + z * z)
    return (x / l, y / l, z / l) if l > 0 else (x, y, z)


class _Build:
    def __init__(self):
        self.P, self.N, self.U, self.I = [], [], [], []

    def add(self, p, n, uv):
        self.P.append(p)
        self.N.append(n)
        self.U.append(uv)

    def quad(self, prevrow, thisrow, i, step=1, off=0):
        a, b = prevrow + (i - 1) * step + off, prevrow + i * step + off
        c, d = thisrow + (i - 1) * step + off, thisrow + i * step + off
        self.I += [a, b, c, b, d, c]


def _rings(b, rings, segs, fn):
    """Common ring/segment grid: fn(j, i) -> (p, n, uv); quads between consecutive rows."""
    point = len(b.P)
    thisrow, prevrow = point, 0
    for j in range(rings + 2):
        for i in range(segs + 1):
            b.add(*fn(j, i))
            if i > 0 and j > 0:
                b.quad(prevrow, thisrow, i)
        prevrow, thisrow = thisrow, len(b.P)


def _seam(u, i, segs, g44):
    """sin/cos of u*TAU; 4.4+ snaps the closing column to exactly (0, 1)."""
    if g44 and i == segs:
        return 0.0, 1.0
    return math.sin(u * TAU), math.cos(u * TAU)


def capsule_g3(b, radius, mid, segs, rings):
    third = 1.0 / 3.0

    def section(z_of, w_of, zoff, vmap, normal):
        def fn(j, i):
            v = j / (rings + 1)
            u = i / segs
            x, y = math.sin(u * TAU), -math.cos(u * TAU)
            if normal:
                w, z = w_of(v), z_of(v)
                p = (x * radius * w, y * radius * w, z)
                return (p[0], p[1], p[2] + zoff), _norm(*p), (u, vmap(v))
            z = z_of(v)
            return (x * radius, y * radius, z), (x, y, 0.0), (u, vmap(v))
        _rings(b, rings, segs, fn)
    section(lambda v: radius * math.cos(0.5 * math.pi * v), lambda v: math.sin(0.5 * math.pi * v), 0.5 * mid,
            lambda v: v * third, True)
    section(lambda v: mid * 0.5 - mid * v, None, 0.0, lambda v: third + v * third, False)
    section(lambda v: radius * math.cos(0.5 * math.pi * (v + 1.0)), lambda v: math.sin(0.5 * math.pi * (v + 1.0)),
            -0.5 * mid, lambda v: 2.0 * third + v * third, True)


def capsule_g4(b, radius, height, segs, rings, g44):
    third = 1.0 / 3.0

    def cap(top):
        def fn(j, i):
            v = j / (rings + 1)
            u = i / segs
            if top:
                w, y = (1.0, 0.0) if g44 and j == rings + 1 else (math.sin(0.5 * math.pi * v), math.cos(0.5 * math.pi * v))
            else:
                w, y = (0.0, -1.0) if g44 and j == rings + 1 else (math.cos(0.5 * math.pi * v), -math.sin(0.5 * math.pi * v))
            s, c = _seam(u, i, segs, g44)
            x, z = -s, c
            p = (x * w, y, -z * w)
            yo = (0.5 * height - radius) if top else (-0.5 * height + radius)
            return (p[0] * radius, p[1] * radius + yo, p[2] * radius), _norm(*p), \
                (u, v * third if top else 2.0 * third + v * third)
        _rings(b, rings, segs, fn)

    def mid(j, i):
        v = j / (rings + 1)
        u = i / segs
        y = (0.5 * height - radius) - (height - 2.0 * radius) * v
        s, c = _seam(u, i, segs, g44)
        x, z = -s, c
        return (x * radius, y, -z * radius), (x, 0.0, -z), (u, third + v * third)
    cap(True)
    _rings(b, rings, segs, mid)
    cap(False)


def box(b, size, sw, sh, sd):
    third, two = 1.0 / 3.0, 2.0 / 3.0
    sx, sy, sz = size
    st = (-0.5 * sx, -0.5 * sy, -0.5 * sz)

    def faces(nj, ni, fn):
        thisrow, prevrow = len(b.P), 0
        for j in range(nj + 2):
            for i in range(ni + 2):
                for p, n, uv in fn(j, i):
                    b.add(p, n, uv)
                if i > 0 and j > 0:
                    i2 = i * 2
                    b.I += [prevrow + i2 - 2, prevrow + i2, thisrow + i2 - 2, prevrow + i2, thisrow + i2, thisrow + i2 - 2,
                            prevrow + i2 - 1, prevrow + i2 + 1, thisrow + i2 - 1, prevrow + i2 + 1, thisrow + i2 + 1,
                            thisrow + i2 - 1]
            prevrow, thisrow = thisrow, len(b.P)

    def front(j, i):                                     # front + back
        x, y = st[0] + i * sx / (sw + 1.0), st[1] + j * sy / (sh + 1.0)
        u, v = i / (3.0 * (sw + 1.0)), j / (2.0 * (sh + 1.0))
        return [((x, -y, -st[2]), (0.0, 0.0, 1.0), (u, v)), ((-x, -y, st[2]), (0.0, 0.0, -1.0), (two + u, v))]

    def side(j, i):                                      # right + left
        z, y = st[2] + i * sz / (sd + 1.0), st[1] + j * sy / (sh + 1.0)
        u, v = i / (3.0 * (sd + 1.0)), j / (2.0 * (sh + 1.0))
        return [((-st[0], -y, -z), (1.0, 0.0, 0.0), (third + u, v)), ((st[0], -y, z), (-1.0, 0.0, 0.0), (u, 0.5 + v))]

    def top(j, i):                                       # top + bottom
        x, z = st[0] + i * sx / (sw + 1.0), st[2] + j * sz / (sd + 1.0)
        u, v = i / (3.0 * (sw + 1.0)), j / (2.0 * (sd + 1.0))
        return [((-x, -st[1], -z), (0.0, 1.0, 0.0), (third + u, 0.5 + v)),
                ((x, st[1], -z), (0.0, -1.0, 0.0), (two + u, 0.5 + v))]
    faces(sh, sw, front)
    faces(sh, sd, side)
    faces(sd, sw, top)


def cylinder(b, top_r, bot_r, height, segs, rings, cap_top, cap_bot, slope, g44):
    side_y = (bot_r - top_r) / height if slope and height else 0.0

    def fn(j, i):
        v = j / (rings + 1)
        u = i / segs
        r = top_r + (bot_r - top_r) * v
        y = height * 0.5 - height * v
        x, z = _seam(u, i, segs, g44)
        return (x * r, y, z * r), _norm(x, side_y, z) if slope else (x, 0.0, z), (u, v * 0.5)
    _rings(b, rings, segs, fn)
    for top, r, on in ((True, top_r, cap_top), (False, bot_r, cap_bot)):
        if not (on and r > 0.0):
            continue
        y = height * (0.5 if top else -0.5)
        ny = 1.0 if top else -1.0
        thisrow = len(b.P)
        b.add((0.0, y, 0.0), (0.0, ny, 0.0), (0.25, 0.75) if top else (0.75, 0.75))
        for i in range(segs + 1):
            x, z = _seam(i / segs, i, segs, g44)
            uv = ((x + 1.0) * 0.25, 0.5 + (z + 1.0) * 0.25) if top else (0.5 + (x + 1.0) * 0.25, 1.0 - (z + 1.0) * 0.25)
            b.add((x * r, y, z * r), (0.0, ny, 0.0), uv)
            point = len(b.P)
            if i > 0:
                b.I += [thisrow, point - 1, point - 2] if top else [thisrow, point - 2, point - 1]


def plane(b, size, sw, sd, off, orient):
    """orient 0 FACE_X, 1 FACE_Y (G3 PlaneMesh), 2 FACE_Z."""
    n = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))[orient]
    sx, sy = size
    thisrow, prevrow = len(b.P), 0
    for j in range(sd + 2):
        z = -0.5 * sy + j * sy / (sd + 1.0)
        for i in range(sw + 2):
            x = -0.5 * sx + i * sx / (sw + 1.0)
            u, v = i / (sw + 1.0), j / (sd + 1.0)
            p = ((0.0, z, x), (-x, 0.0, -z), (-x, z, 0.0))[orient]
            b.add((p[0] + off[0], p[1] + off[1], p[2] + off[2]), n, (1.0 - u, 1.0 - v))
            if i > 0 and j > 0:
                b.quad(prevrow, thisrow, i)
        prevrow, thisrow = thisrow, len(b.P)


def quad_g3(b, size, off):
    hx, hy = size[0] / 2.0, size[1] / 2.0
    faces = [(-hx, -hy, 0.0), (-hx, hy, 0.0), (hx, hy, 0.0), (hx, -hy, 0.0)]
    uvs = [(0.0, 1.0), (0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
    for j in (0, 1, 2, 0, 2, 3):
        p = faces[j]
        b.add((p[0] + off[0], p[1] + off[1], p[2] + off[2]), (0.0, 0.0, 1.0), uvs[j])
    b.I = None                                           # G3 QuadMesh has no index array


def prism(b, ltr, size, sw, sh, sd, old_right=False):
    third, two = 1.0 / 3.0, 2.0 / 3.0
    sx, sy, sz = size
    st = (-0.5 * sx, -0.5 * sy, -0.5 * sz)
    thisrow, prevrow = len(b.P), 0
    for j in range(sh + 2):                              # front + back
        y = st[1] + j * sy / (sh + 1.0)
        scale = j / (sh + 1.0)
        ssx = sx * scale
        start_x = st[0] + (1.0 - scale) * sx * ltr
        of, ob = (1.0 - scale) * third * ltr, (1.0 - scale) * third * (1.0 - ltr)
        for i in range(sw + 2):
            x = i * scale * sx / (sw + 1.0)
            u, v = i / (3.0 * (sw + 1.0)) * scale, j / (2.0 * (sh + 1.0))
            b.add((start_x + x, -y, -st[2]), (0.0, 0.0, 1.0), (of + u, v))
            b.add((start_x + ssx - x, -y, st[2]), (0.0, 0.0, -1.0), (two + ob + u, v))
            if i > 0 and j == 1:
                i2 = i * 2
                b.I += [prevrow + i2, thisrow + i2, thisrow + i2 - 2, prevrow + i2 + 1, thisrow + i2 + 1, thisrow + i2 - 1]
            elif i > 0 and j > 0:
                i2 = i * 2
                b.I += [prevrow + i2 - 2, prevrow + i2, thisrow + i2 - 2, prevrow + i2, thisrow + i2, thisrow + i2 - 2,
                        prevrow + i2 - 1, prevrow + i2 + 1, thisrow + i2 - 1, prevrow + i2 + 1, thisrow + i2 + 1,
                        thisrow + i2 - 1]
        prevrow, thisrow = thisrow, len(b.P)
    nl = _norm(-sy, sx * ltr, 0.0)
    nr = _norm(sy, sx * (ltr if old_right else 1.0 - ltr), 0.0)          # 3.0-3.3.0: right normal used left_to_right
    thisrow, prevrow = len(b.P), 0
    for j in range(sh + 2):                              # left + right
        y = st[1] + j * sy / (sh + 1.0)
        scale = j / (sh + 1.0)
        left = st[0] + sx * (1.0 - scale) * ltr
        right = left + sx * scale
        for i in range(sd + 2):
            z = st[2] + i * sz / (sd + 1.0)
            u, v = i / (3.0 * (sd + 1.0)), j / (2.0 * (sh + 1.0))
            b.add((right, -y, -z), nr, (third + u, v))
            b.add((left, -y, z), nl, (u, 0.5 + v))
            if i > 0 and j > 0:
                i2 = i * 2
                b.I += [prevrow + i2 - 2, prevrow + i2, thisrow + i2 - 2, prevrow + i2, thisrow + i2, thisrow + i2 - 2,
                        prevrow + i2 - 1, prevrow + i2 + 1, thisrow + i2 - 1, prevrow + i2 + 1, thisrow + i2 + 1,
                        thisrow + i2 - 1]
        prevrow, thisrow = thisrow, len(b.P)
    thisrow, prevrow = len(b.P), 0
    for j in range(sd + 2):                              # bottom
        z = st[2] + j * sz / (sd + 1.0)
        for i in range(sw + 2):
            x = st[0] + i * sx / (sw + 1.0)
            u, v = i / (3.0 * (sw + 1.0)), j / (2.0 * (sd + 1.0))
            b.add((x, st[1], -z), (0.0, -1.0, 0.0), (two + u, 0.5 + v))
            if i > 0 and j > 0:
                b.quad(prevrow, thisrow, i)
        prevrow, thisrow = thisrow, len(b.P)


def sphere(b, radius, height, segs, rings, hemi, new_normal, g44):
    scale = height * (1.0 if hemi else 0.5)

    def fn(j, i):
        v = j / (rings + 1)
        w, cy = (0.0, -1.0) if g44 and j == rings + 1 else (math.sin(math.pi * v), math.cos(math.pi * v))
        y = scale * cy
        u = i / segs
        x, z = _seam(u, i, segs, g44)
        if hemi and y < 0.0:
            return (x * radius * w, 0.0, z * radius * w), (0.0, -1.0, 0.0), (u, v)
        p = (x * radius * w, y, z * radius * w)
        if new_normal:
            n = _norm(x * w * scale, radius * cy, z * w * scale)
        else:
            n = _norm(*p)
        return p, n, (u, v)
    _rings(b, rings, segs, fn)


def primitive(typ, props, g3, minor):
    """PrimitiveMesh sub-resource (class typ, props list of (k, v) in file order) -> surface dict (no material)."""
    p = dict(props)
    b = _Build()
    vt = tuple(minor) if isinstance(minor, (tuple, list)) else (int(minor), 99)   # (minor, patch); patch unknown = latest
    g44 = not g3 and vt >= (4, 0)
    off = _vec(p.get("center_offset"), 3, (0.0, 0.0, 0.0)) if not g3 or vt >= (4, 0) else [0.0, 0.0, 0.0]   # 3.4+
    if typ == "CapsuleMesh":
        if g3:
            capsule_g3(b, _num(p.get("radius"), 1.0), _num(p.get("mid_height"), 1.0),
                       max(4, int(_num(p.get("radial_segments"), 64))), max(1, int(_num(p.get("rings"), 8))))
        else:
            r, h = 0.5, 2.0
            for k, v in props:                       # 4.x setters keep radius <= height / 2 in load order
                if k == "radius":
                    r = _num(v, r)
                    h = r * 2.0 if r > h * 0.5 else h
                elif k == "height":
                    h = _num(v, h)
                    r = h * 0.5 if r > h * 0.5 else r
            capsule_g4(b, r, h, max(4, int(_num(p.get("radial_segments"), 64))), max(1, int(_num(p.get("rings"), 8))),
                       g44)
    elif typ in ("CubeMesh", "BoxMesh"):
        box(b, _vec(p.get("size"), 3, (2.0, 2.0, 2.0) if g3 else (1.0, 1.0, 1.0)),
            max(0, int(_num(p.get("subdivide_width"), 0))), max(0, int(_num(p.get("subdivide_height"), 0))),
            max(0, int(_num(p.get("subdivide_depth"), 0))))
    elif typ == "CylinderMesh":
        d = 1.0 if g3 else 0.5
        cylinder(b, _num(p.get("top_radius"), d), _num(p.get("bottom_radius"), d), _num(p.get("height"), 2.0),
                 max(4, int(_num(p.get("radial_segments"), 64))), max(0, int(_num(p.get("rings"), 4))),
                 bool(p.get("cap_top", True)), bool(p.get("cap_bottom", True)), not g3 or vt >= (5, 2), g44)
    elif typ == "PlaneMesh" or (typ == "QuadMesh" and not g3):
        quad = typ == "QuadMesh"
        plane(b, _vec(p.get("size"), 2, (1.0, 1.0) if quad else (2.0, 2.0)),
              max(0, int(_num(p.get("subdivide_width"), 0))), max(0, int(_num(p.get("subdivide_depth"), 0))),
              off, 1 if g3 else int(_num(p.get("orientation"), 2 if quad else 1)))
    elif typ == "QuadMesh":
        quad_g3(b, _vec(p.get("size"), 2, (1.0, 1.0)), off)
    elif typ == "PrismMesh":
        prism(b, _num(p.get("left_to_right"), 0.5), _vec(p.get("size"), 3, (2.0, 2.0, 2.0) if g3 else (1.0, 1.0, 1.0)),
              max(0, int(_num(p.get("subdivide_width"), 0))), max(0, int(_num(p.get("subdivide_height"), 0))),
              max(0, int(_num(p.get("subdivide_depth"), 0))), g3 and vt < (3, 1))
    elif typ == "SphereMesh":
        d = (1.0, 2.0) if g3 else (0.5, 1.0)
        sphere(b, _num(p.get("radius"), d[0]), _num(p.get("height"), d[1]), max(4, int(_num(p.get("radial_segments"), 64))),
               max(1, int(_num(p.get("rings"), 32))), bool(p.get("is_hemisphere", False)), not g3 or vt >= (4, 0), g44)
    else:
        return None
    n = b.N
    idx = b.I
    if p.get("flip_faces") and idx:                  # PrimitiveMesh::_update
        n = [(-a, -c, -e) for a, c, e in n]
        idx = list(idx)
        for k in range(0, len(idx) - 2, 3):
            idx[k], idx[k + 1] = idx[k + 1], idx[k]
    return {"prim": 3, "v": [c for q in b.P for c in q], "n": [c for q in n for c in q],
            "uv": [c for q in b.U for c in q], "c": None, "i": idx or None, "mat": None}


# ---- ArrayMesh surface data
def _half(buf, off):
    return struct.unpack_from("<e", buf, off)[0]


def _sgn(x):
    return -1.0 if x < 0 else 1.0


def _oct3(x, y):
    """G3 VisualServer::oct_to_norm (inputs in [-1, 1])."""
    z = 1.0 - (abs(x) + abs(y))
    t = max(-z, 0.0)
    return _norm(x - t * _sgn(x), y - t * _sgn(y), z)


def _oct4(a, b):
    """G4 Vector3::octahedron_decode (inputs in [0, 1])."""
    fx, fy = a * 2.0 - 1.0, b * 2.0 - 1.0
    z = 1.0 - abs(fx) - abs(fy)
    t = min(max(-z, 0.0), 1.0)
    fx += -t if fx >= 0 else t
    fy += -t if fy >= 0 else t
    return _norm(fx, fy, z)


def _bytes(v):
    if isinstance(v, Packed) and isinstance(v.values, (bytes, bytearray)):
        return bytes(v.values)
    return b""


def _indices(buf, count, wide):
    if not buf or count <= 0:
        return None
    fmt = "<%d%s" % (count, "I" if wide else "H")
    need = struct.calcsize(fmt)
    if len(buf) < need:
        return None
    return list(struct.unpack_from(fmt, buf, 0))


def g3_surface(d, split_stream=False):
    """G3 ArrayMesh surface dict -> surface dict (no material); None when there is no vertex data."""
    if d.get("arrays") is not None:
        return _g3_arrays(d)
    f = int(d.get("format", 0) or 0)
    data = _bytes(d.get("array_data"))
    vlen = int(d.get("vertex_count", 0) or 0)
    if not (f & 1) or not data or vlen <= 0:
        return None
    CB = 9
    oct_ = bool(f & (1 << 21))
    if f & (1 << 18):
        vs = 4 if f & (1 << CB) else 8
    else:
        vs = 8 if f & (1 << CB) else 12
    split = split_stream and not (f & (1 << 20))
    base = vs * vlen if split else vs
    offs, acc = {}, 0
    for i in range(1, 8):
        if not f & (1 << i):
            continue
        c = f & (1 << (i + CB))
        if i == 1:
            sz = (2 if (c and f & 4 and f & (1 << (2 + CB))) else 4) if oct_ else (4 if c else 12)
        elif i == 2:
            sz = (2 if (c and f & 2 and f & (1 << (1 + CB))) else 4) if oct_ else (4 if c else 16)
        elif i == 3:
            sz = 4 if c else 16
        elif i in (4, 5):
            sz = 4 if c else 8
        elif i == 6:
            sz = 8 if f & (1 << 19) else 4
        else:
            sz = 8 if c else 16
        offs[i] = base + acc
        acc += sz
    vstride, astride = (vs, acc) if split else (vs + acc, vs + acc)
    if len(data) < (vs * vlen + acc * vlen):
        raise ValueError("array_data too short (%d bytes, %d vertices, stride %d)" % (len(data), vlen, vs + acc))
    out = {"prim": G3_PRIM.get(int(d.get("primitive", 4) or 0), 100 + int(d.get("primitive", 4) or 0)),
           "v": [], "n": None, "uv": None, "c": None, "i": None, "mat": None}
    two_d = f & (1 << 18)
    for j in range(vlen):
        o = j * vstride
        if f & (1 << CB):
            xs = [_half(data, o + 2 * k) for k in range(2 if two_d else 3)]
        else:
            xs = list(struct.unpack_from("<2f" if two_d else "<3f", data, o))
        out["v"] += xs + ([0.0] if two_d else [])
    if 1 in offs:
        n, o0, c = [], offs[1], f & (1 << (1 + CB))
        for j in range(vlen):
            o = o0 + j * astride
            if oct_:
                if c and f & 4 and f & (1 << (2 + CB)):
                    a, bb = struct.unpack_from("<2b", data, o)
                    n += _oct3(a / 127.0, bb / 127.0)
                else:
                    a, bb = struct.unpack_from("<2h", data, o)
                    n += _oct3(a / 32767.0, bb / 32767.0)
            elif c:
                n += [x / 127.0 for x in struct.unpack_from("<3b", data, o)]
            else:
                n += struct.unpack_from("<3f", data, o)
        out["n"] = n
    if 3 in offs:
        cl, o0 = [], offs[3]
        for j in range(vlen):
            o = o0 + j * astride
            cl += [x / 255.0 for x in struct.unpack_from("<4B", data, o)] if f & (1 << (3 + CB)) \
                else list(struct.unpack_from("<4f", data, o))
        out["c"] = cl
    if 4 in offs:
        uv, o0 = [], offs[4]
        for j in range(vlen):
            o = o0 + j * astride
            uv += [_half(data, o), _half(data, o + 2)] if f & (1 << (4 + CB)) else list(struct.unpack_from("<2f", data, o))
        out["uv"] = uv
    if f & (1 << 8):
        out["i"] = _indices(_bytes(d.get("array_index_data")), int(d.get("index_count", 0) or 0), vlen >= 65536)
    return out


def _flatv(v):
    return [float(x) for x in v.values] if isinstance(v, Packed) and v.values else None


def _g3_arrays(d):
    """Old G3 text format: "arrays" = [vertex, normal, tangent, color, uv, uv2, bones, weights, index] Pool arrays."""
    a = d.get("arrays")
    a = list(a) + [None] * 9 if isinstance(a, (list, GArray)) else [None] * 9
    v = _flatv(a[0])
    if not v:
        return None
    ix = a[8]
    return {"prim": G3_PRIM.get(int(d.get("primitive", 4) or 0), 100 + int(d.get("primitive", 4) or 0)), "v": v,
            "n": _flatv(a[1]), "uv": _flatv(a[4]), "c": _flatv(a[3]),
            "i": [int(x) for x in ix.values] if isinstance(ix, Packed) and ix.values else None, "mat": None}


CUSTOM_SIZE = (4, 4, 4, 8, 4, 8, 12, 16)


def g4_surface(d):
    """G4 ArrayMesh _surfaces entry -> surface dict (no material); None when there is no vertex data."""
    f = int(d.get("format", 0) or 0)
    vdata, adata = _bytes(d.get("vertex_data")), _bytes(d.get("attribute_data"))
    vlen = int(d.get("vertex_count", 0) or 0)
    if not (f & 1) or vlen <= 0:
        return None
    v2 = bool(f & (1 << 35))
    comp = v2 and bool(f & (1 << 29))
    two_d = bool(f & (1 << 25))
    accs = {"v": 0, "n": 0, "a": 0, "s": 0}
    offs = {}
    cur = None
    for i in range(12):
        if i == 0:
            cur = "v"
        elif i == 1 and v2:
            cur = "n"
        elif i == 3:
            cur = "a"
        elif i == 10:
            cur = "s"
        if not f & (1 << i):
            continue
        if i == 0:
            sz = 8 if two_d else ((8 if comp else 12))
        elif i == 1:
            sz = 4
        elif i == 2:
            sz = 0 if comp else 4
        elif i == 3:
            sz = 4
        elif i in (4, 5):
            sz = 4 if comp else 8
        elif 6 <= i <= 9:
            sz = CUSTOM_SIZE[(f >> (13 + 3 * (i - 6))) & 7]
        else:
            sz = 2 * (8 if f & (1 << 27) else 4)
        offs[i] = accs[cur]
        if v2 and i in (1, 2):
            offs[i] += 0                                 # relative to the normal block (added below)
        accs[cur] += sz
    vsz = accs["v"]
    nbase = vsz * vlen
    nsz, asz = accs["n"], accs["a"]
    if len(vdata) < vsz * vlen + (nsz * vlen if v2 else 0):
        raise ValueError("vertex_data too short (%d bytes, %d vertices)" % (len(vdata), vlen))
    aabb = _vec(d.get("aabb"), 6, (0, 0, 0, 0, 0, 0))
    out = {"prim": int(d.get("primitive", 3) or 0), "v": [], "n": None, "uv": None, "c": None, "i": None, "mat": None}
    nrm = []
    for j in range(vlen):
        o = j * vsz
        if two_d:
            out["v"] += list(struct.unpack_from("<2f", vdata, o)) + [0.0]
        elif comp:
            q = struct.unpack_from("<4H", vdata, o)
            out["v"] += [q[k] / 65535.0 * aabb[3 + k] + aabb[k] for k in range(3)]
            if f & 2:
                nv = struct.unpack_from("<I", vdata, nbase + j * nsz + offs[1])[0]
                axis = _oct4((nv & 0xFFFF) / 65535.0, ((nv >> 16) & 0xFFFF) / 65535.0)
                ang = abs(q[3] / 65535.0 * 2.0 - 1.0) * math.pi
                nrm += _axis_angle_row2(axis, ang)
        else:
            out["v"] += list(struct.unpack_from("<3f", vdata, o))
    if f & 2:
        if not comp:
            for j in range(vlen):
                o = (nbase + j * nsz + offs[1]) if v2 else (j * vsz + offs[1])
                nv = struct.unpack_from("<I", vdata, o)[0]
                nrm += _oct4((nv & 0xFFFF) / 65535.0, ((nv >> 16) & 0xFFFF) / 65535.0)
        out["n"] = nrm
    if f & 8 and len(adata) >= asz * vlen:
        out["c"] = [x / 255.0 for j in range(vlen) for x in struct.unpack_from("<4B", adata, j * asz + offs[3])]
    if f & 16 and len(adata) >= asz * vlen:
        uv = []
        us = _vec(d.get("uv_scale"), 4, (0, 0, 0, 0))
        for j in range(vlen):
            o = j * asz + offs[4]
            if comp:
                a, b2 = struct.unpack_from("<2H", adata, o)
                x, y = a / 65535.0, b2 / 65535.0
                if any(abs(s) > 1e-5 for s in us):
                    x, y = (x - 0.5) * us[0], (y - 0.5) * us[1]
                uv += [x, y]
            else:
                uv += list(struct.unpack_from("<2f", adata, o))
        out["uv"] = uv
    if f & (1 << 12):
        out["i"] = _indices(_bytes(d.get("index_data")), int(d.get("index_count", 0) or 0), not (0 < vlen <= 65536))
    return out


def _axis_angle_row2(a, ang):
    """Basis(axis, angle).rows[2] (RenderingServer _get_tbn_from_axis_angle normal)."""
    x, y, z = a
    c, s = math.cos(ang), math.sin(ang)
    return [x * z * (1 - c) - y * s, y * z * (1 - c) + x * s, z * z + c * (1 - z * z)]


# ---- resource files
def _aabb(v):
    if not v:
        return [0.0] * 6
    mn = [min(v[k::3]) for k in range(3)]
    mx = [max(v[k::3]) for k in range(3)]
    return mn + [mx[k] - mn[k] for k in range(3)]


def file_meshes(secs, res, g3, minor, material, notes, split_stream=False):
    """Sections of one .tscn/.tres -> {key: dump mesh dict}. material(ref) -> dump material dict or None for a SubRef /
    ExtRef found in a mesh's material / surface material."""
    out = {}
    head = secs[0].attrs if secs else {}
    cand = [(s, "%s::%s" % (res, s.attrs.get("id")), str(s.attrs.get("type") or "")) for s in secs if s.tag == "sub_resource"]
    main = next((s for s in secs if s.tag == "resource"), None)
    if main is not None and secs[0].tag == "gd_resource":
        cand.append((main, res, str(head.get("type") or "")))
    for s, key, typ in cand:
        if typ in SKIP_TYPES:
            notes["%s (not imported)" % typ] = notes.get("%s (not imported)" % typ, 0) + 1
            continue
        try:
            if typ in PRIM_TYPES:
                sf = primitive(typ, s.props, g3, minor)
                if sf is None:
                    continue
                m = s.get("material")
                sf["mat"] = material(m) if isinstance(m, ExtRef) else None
                surfs = [sf]
            elif typ == "ArrayMesh":
                surfs = []
                raw = []
                if g3:
                    for k, v in s.props:
                        if isinstance(k, str) and k.startswith("surfaces/") and isinstance(v, GDict):
                            raw.append(v)
                else:
                    raw = [v for v in (s.get("_surfaces") or []) if isinstance(v, GDict)]
                for d in raw:
                    sf = g3_surface(d, split_stream) if g3 else g4_surface(d)
                    if sf is None:
                        continue
                    if d.get("blend_shape_data") or d.get("blend_shapes"):
                        notes["mesh blend shapes (dropped)"] = notes.get("mesh blend shapes (dropped)", 0) + 1
                    m = d.get("material")
                    sf["mat"] = material(m) if isinstance(m, ExtRef) else None
                    surfs.append(sf)
                if not surfs:
                    continue
            else:
                continue
        except (ValueError, struct.error) as e:
            notes["built-in mesh not decoded: %s" % str(e)[:80]] = notes.get("built-in mesh not decoded: %s" % str(e)[:80], 0) + 1
            continue
        allv = [x for sf in surfs for x in sf["v"]]
        cust = s.get("custom_aabb")
        out[key] = {"aabb": _aabb(allv), "surfaces": surfs}
        if isinstance(cust, Typed) and any(float(x) for x in cust.args[3:6]):
            out[key]["custom_aabb"] = [float(x) for x in cust.args[:6]]
    return out
