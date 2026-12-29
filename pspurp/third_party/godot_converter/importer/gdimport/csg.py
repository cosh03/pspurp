"""CSG trees -> meshes + trimesh collision faces at import time.

Ports Godot's CSGShape::_get_brush / _update_shape / _update_collision_faces and the per-version boolean code:
3.x and 4.0-4.3 modules/csg/csg.cpp (CSGBrushOperation, own 2D re-triangulation + ray parity inside test),
4.4+ Manifold (pip manifold3d of Godot's thirdparty version: manifold_version(); per-version copies in
<venv>/manifold/<ver>, $CSG_MANIFOLD_DIR/<ver>, else the installed manifold3d). Version gates (csg sources in
its test script):
  ops  <3.3: coplanar faces counted for B faces; 3.3+: for A faces, degenerate-triangle skip in _insert_point
       4.0: Vector is_equal_approx compares; 4.1-4.3: closest-intersection inside test + processed-edge skip
  prims <3.4 (and 3.3.x): cylinder/torus last segment not wrapped to 0, old sphere; 4.4+: exact sphere poles
Numbers: Godot does this in float32; vertices are rounded to float32 where Godot stores them, math stays double.
Known dead code ported as such: _merge_faces' degenerate_points (`!find()` is never true) never fills.
"""
import math
import struct

CMP_EPSILON = 0.00001
CMP_EPSILON2 = CMP_EPSILON * CMP_EPSILON
_F = struct.Struct("<f")
OP_UNION, OP_INTERSECTION, OP_SUBTRACTION = 0, 1, 2


def f32(x):
    try:
        return _F.unpack(_F.pack(x))[0]
    except OverflowError:
        return x


def v3f(v):
    return (f32(v[0]), f32(v[1]), f32(v[2]))


# real_t math: every operation rounds to float32 like Godot's SSE float code (no FMA on x86-64 builds); snap
# thresholds (vertex_snap2 = 1e-6) sit right at the distances CSG boxes produce, so double math re-triangulates
# differently (extra/missing sliver triangles)
def sub(a, b):
    return (f32(a[0] - b[0]), f32(a[1] - b[1]), f32(a[2] - b[2]))


def add(a, b):
    return (f32(a[0] + b[0]), f32(a[1] + b[1]), f32(a[2] + b[2]))


def mul(a, s):
    return (f32(a[0] * s), f32(a[1] * s), f32(a[2] * s))


def div(a, s):
    return (f32(a[0] / s), f32(a[1] / s), f32(a[2] / s))


def dot(a, b):
    return f32(f32(f32(a[0] * b[0]) + f32(a[1] * b[1])) + f32(a[2] * b[2]))


def cross(a, b):
    return (f32(f32(a[1] * b[2]) - f32(a[2] * b[1])), f32(f32(a[2] * b[0]) - f32(a[0] * b[2])),
            f32(f32(a[0] * b[1]) - f32(a[1] * b[0])))


def norm(a):
    l2 = dot(a, a)
    if l2 == 0:
        return (0.0, 0.0, 0.0)
    return div(a, f32(math.sqrt(l2)))


def length(a):
    return f32(math.sqrt(dot(a, a)))


def sub2(a, b):
    return (f32(a[0] - b[0]), f32(a[1] - b[1]))


def dot2(a, b):
    return f32(f32(a[0] * b[0]) + f32(a[1] * b[1]))


def cross2(a, b):
    return f32(f32(a[0] * b[1]) - f32(a[1] * b[0]))


def dist2_2(a, b):
    d = sub2(a, b)
    return dot2(d, d)


def eq_approx(a, b):
    if a == b:
        return True
    tol = f32(CMP_EPSILON * abs(a))
    if tol < CMP_EPSILON:
        tol = f32(CMP_EPSILON)
    return abs(f32(a - b)) < tol


def zero_approx(a):
    return abs(a) < CMP_EPSILON


def plane(p1, p2, p3):
    n = norm(cross(sub(p1, p3), sub(p1, p2)))
    return n, dot(n, p1)


# ---- AABB as (min, max)
def aabb3(a, b, c):
    return ((min(a[0], b[0], c[0]), min(a[1], b[1], c[1]), min(a[2], b[2], c[2])),
            (max(a[0], b[0], c[0]), max(a[1], b[1], c[1]), max(a[2], b[2], c[2])))


def aabb_incl(a, b):
    for k in range(3):
        if a[0][k] > b[1][k] or a[1][k] < b[0][k]:
            return False
    return True


def aabb_ray(bx, fr, d):
    near, far = -1e20, 1e20
    for i in range(3):
        if d[i] == 0:
            if fr[i] < bx[0][i] or fr[i] > bx[1][i]:
                return False
        else:
            c1 = (bx[0][i] - fr[i]) / d[i]
            c2 = (bx[1][i] - fr[i]) / d[i]
            if c1 > c2:
                c1, c2 = c2, c1
            if c1 > near:
                near = c1
            if c2 < far:
                far = c2
            if near > far or far < 0:
                return False
    return True


# ---- geometry helpers (csg.cpp statics, Geometry/Geometry2D)
def closest_seg2(p, s):
    pp = sub2(p, s[0])
    n = sub2(s[1], s[0])
    l2 = dot2(n, n)
    if l2 < 1e-20:
        return s[0]
    d = f32(dot2(n, pp) / l2)
    if d <= 0:
        return s[0]
    if d >= 1:
        return s[1]
    return (f32(s[0][0] + f32(n[0] * d)), f32(s[0][1] + f32(n[1] * d)))


def seg_x_seg2(fa, ta, fb, tb, g4):
    B = sub2(ta, fa)
    C = sub2(fb, fa)
    D = sub2(tb, fa)
    ab = dot2(B, B)
    if ab <= 0:
        return None
    bn = (f32(B[0] / ab), f32(B[1] / ab))
    C = (f32(f32(C[0] * bn[0]) + f32(C[1] * bn[1])), f32(f32(C[1] * bn[0]) - f32(C[0] * bn[1])))
    D = (f32(f32(D[0] * bn[0]) + f32(D[1] * bn[1])), f32(f32(D[1] * bn[0]) - f32(D[0] * bn[1])))
    if g4:
        if (C[1] < -CMP_EPSILON and D[1] < -CMP_EPSILON) or (C[1] > CMP_EPSILON and D[1] > CMP_EPSILON):
            return None
        if eq_approx(C[1], D[1]):
            return None
    elif (C[1] < 0 and D[1] < 0) or (C[1] >= 0 and D[1] >= 0):
        return None
    pos = f32(D[0] + f32(f32(f32(C[0] - D[0]) * D[1]) / f32(D[1] - C[1])))
    if pos < 0 or pos > 1:
        return None
    return (f32(fa[0] + f32(B[0] * pos)), f32(fa[1] + f32(B[1] * pos)))


def point_in_tri2(s, a, b, c):
    an, bn, cn = sub2(a, s), sub2(b, s), sub2(c, s)
    o = cross2(an, bn) > 0
    if (cross2(bn, cn) > 0) != o:
        return False
    return (cross2(cn, an) > 0) == o


def _v2eq(a, b, g4):
    if g4:
        return eq_approx(a[0], b[0]) and eq_approx(a[1], b[1])
    return dist2_2(a, b) < CMP_EPSILON2


def interp_seg_uv(sp, uvs, p, g4):
    if g4:
        if _v2eq(sp[0], sp[1], True):
            return uvs[0]
    sl = f32(math.sqrt(dist2_2(sp[0], sp[1])))
    if not g4 and sl < CMP_EPSILON:
        return uvs[0]
    fr = f32(f32(math.sqrt(dist2_2(p, sp[0]))) / sl)
    return (f32(uvs[0][0] + f32(f32(uvs[1][0] - uvs[0][0]) * fr)), f32(uvs[0][1] + f32(f32(uvs[1][1] - uvs[0][1]) * fr)))


def interp_tri_uv(v, uvs, p, g4):
    for k in range(3):
        if _v2eq(p, v[k], g4):
            return uvs[k]
    e1, e2, ip = sub2(v[1], v[0]), sub2(v[2], v[0]), sub2(p, v[0])
    e11, e12, e22 = dot2(e1, e1), dot2(e1, e2), dot2(e2, e2)
    i1, i2 = dot2(ip, e1), dot2(ip, e2)
    sc = f32(f32(e11 * e22) - f32(e12 * e12))
    if sc == 0:
        return uvs[0]
    vv = f32(f32(f32(e22 * i1) - f32(e12 * i2)) / sc)
    w = f32(f32(f32(e11 * i2) - f32(e12 * i1)) / sc)
    u = f32(f32(1.0 - vv) - w)
    return tuple(f32(f32(f32(uvs[0][k] * u) + f32(uvs[1][k] * vv)) + f32(uvs[2][k] * w)) for k in range(2))


def ray_tri(fr, d, v, tol):
    e1, e2 = sub(v[1], v[0]), sub(v[2], v[0])
    h = cross(d, e2)
    a = dot(e1, h)
    if zero_approx(a):
        return None
    f = f32(1.0 / a)
    s = sub(fr, v[0])
    u = f32(f * dot(s, h))
    if u < 0.0 - tol or u > 1.0 + tol:
        return None
    q = cross(s, e1)
    vv = f32(f * dot(d, q))
    if vv < 0.0 - tol or f32(u + vv) > 1.0 + tol:
        return None
    t = f32(f * dot(e2, q))
    if t >= tol:
        return add(fr, mul(d, t))
    return None


def point_in_tri3(p, v, shifted=0):
    det = dot(v[0], cross(v[1], v[2]))
    if zero_approx(det):
        if shifted > 2:
            return False
        sh = [0.0, 0.0, 0.0]
        sh[shifted] = 1.0
        return point_in_tri3(add(p, sh), [add(x, sh) for x in v], shifted + 1)
    l0 = f32(dot(cross(v[1], v[2]), p) / det)
    l1 = f32(dot(cross(v[2], v[0]), p) / det)
    l2 = f32(dot(cross(v[0], v[1]), p) / det)
    if not eq_approx(f32(f32(l0 + l1) + l2), 1):
        return False
    return not (l0 < 0 or l1 < 0 or l2 < 0)


def tri_degenerate2(p, snap2):
    det = 0.0
    for k, (a, b) in enumerate(((p[0][0], p[1][1]), (p[0][0], p[2][1]), (p[0][1], p[2][0]), (p[0][1], p[1][0]),
                                (p[1][0], p[2][1]), (p[1][1], p[2][0]))):
        det = f32(det + f32(a * b)) if k % 2 == 0 else f32(det - f32(a * b))
    return det < snap2


def segs_parallel(s1, s2, snap2):
    a, b = sub2(s1[1], s1[0]), sub2(s2[1], s2[0])
    l1, l2 = dot2(a, a), dot2(b, b)
    on = dot2(b, a)
    if l1 < snap2 or l2 < snap2:
        return True
    if l1 > l2:
        sep = f32(l2 - f32(f32(on * on) / l1))
    else:
        sep = f32(l1 - f32(f32(on * on) / l2))
    return sep < snap2


def snapable(a, b, d):
    return dot(sub(a, b), sub(a, b)) < f32(d * d)


# ---- brush
class Face:
    __slots__ = ("v", "uv", "smooth", "invert", "mat", "aabb")

    def __init__(self, v, uv, smooth, invert, mat):
        self.v, self.uv, self.smooth, self.invert, self.mat = v, uv, smooth, invert, mat
        self.aabb = aabb3(*v)


class Brush:
    def __init__(self):
        self.faces = []
        self.materials = []

    @staticmethod
    def from_faces(verts, uvs, smooth, mats, invert):
        """verts: flat list of 3-tuples (3 per face); per-face lists smooth/mats/invert (build_from_faces)."""
        b = Brush()
        mm = {}
        nf = len(verts) // 3
        for i in range(nf):
            m = mats[i] if len(mats) == nf else None
            if m is not None:
                if m not in mm:
                    mm[m] = len(mm)
                mi = mm[m]
            else:
                mi = -1
            b.faces.append(Face([v3f(verts[i * 3 + k]) for k in range(3)],
                                [tuple(uvs[i * 3 + k]) for k in range(3)] if len(uvs) == len(verts) else [(0.0, 0.0)] * 3,
                                bool(smooth[i]) if len(smooth) == nf else False,
                                bool(invert[i]) if len(invert) == nf else False, mi))
        b.materials = list(mm)
        return b

    def transformed(self, xf):
        b = Brush()
        b.materials = list(self.materials)
        for f in self.faces:
            b.faces.append(Face([v3f(xform(xf, p)) for p in f.v], list(f.uv), f.smooth, f.invert, f.mat))
        return b


def xform(xf, p):
    r, o = xf
    return (f32(dot(r[0], p) + o[0]), f32(dot(r[1], p) + o[1]), f32(dot(r[2], p) + o[2]))


def _m2(a, b, c, d):
    return f32(f32(a * b) - f32(c * d))


def basis_inv(e):
    co = (_m2(e[1][1], e[2][2], e[1][2], e[2][1]), _m2(e[1][2], e[2][0], e[1][0], e[2][2]), _m2(e[1][0], e[2][1], e[1][1], e[2][0]))
    det = f32(f32(f32(e[0][0] * co[0]) + f32(e[0][1] * co[1])) + f32(e[0][2] * co[2]))
    s = f32(1.0 / det)
    m = lambda x: f32(x * s)   # noqa: E731
    return ((m(co[0]), m(_m2(e[0][2], e[2][1], e[0][1], e[2][2])), m(_m2(e[0][1], e[1][2], e[0][2], e[1][1]))),
            (m(co[1]), m(_m2(e[0][0], e[2][2], e[0][2], e[2][0])), m(_m2(e[0][2], e[1][0], e[0][0], e[1][2]))),
            (m(co[2]), m(_m2(e[0][1], e[2][0], e[0][0], e[2][1])), m(_m2(e[0][0], e[1][1], e[0][1], e[1][0]))))


# ---- CSGBrushOperation (3.x / 4.0-4.3)
class MeshMerge:
    def __init__(self, snap, mode):
        self.snap, self.mode = snap, mode
        self.points, self.faces, self.materials, self.cache = [], [], {}, {}

    def add_face(self, pts, uvs, smooth, invert, mat, from_b):
        idx = []
        s = self.snap
        for p in pts:
            k = (int((p[0] + s * 0.31234) / s), int((p[1] + s * 0.31234) / s), int((p[2] + s * 0.31234) / s))
            i = self.cache.get(k)
            if i is None:
                i = len(self.points)
                self.points.append(p)
                self.cache[k] = i
            idx.append(i)
        if idx[0] == idx[2] or idx[0] == idx[1] or idx[1] == idx[2]:
            return
        if mat is not None:
            if mat not in self.materials:
                self.materials[mat] = len(self.materials)
            mi = self.materials[mat]
        else:
            mi = -1
        self.faces.append({"b": from_b, "in": False, "p": idx, "uv": list(uvs), "s": smooth, "i": invert, "m": mi})

    def mark_inside(self):
        n = len(self.faces)
        if n == 0:
            return
        boxes = []
        ab = [None, None]
        for f in self.faces:
            mn, mx = aabb3(*[self.points[i] for i in f["p"]])
            s = self.snap
            bx = ((f32(mn[0] - s), f32(mn[1] - s), f32(mn[2] - s)), (f32(mx[0] + s), f32(mx[1] + s), f32(mx[2] + s)))
            boxes.append(bx)
            k = 1 if f["b"] else 0
            ab[k] = bx if ab[k] is None else (tuple(map(min, ab[k][0], bx[0])), tuple(map(max, ab[k][1], bx[1])))
        a, b = ab[0] or ((0.0,) * 3, (0.0,) * 3), ab[1] or ((0.0,) * 3, (0.0,) * 3)
        if not aabb_incl(a, b):
            return                          # AABB::intersection() -> empty AABB
        inter = (tuple(map(max, a[0], b[0])), tuple(map(min, a[1], b[1])))
        if inter[0] == inter[1]:
            return
        # BVH_LIMIT quirk: with <= 8 faces the traversal root is the last face's leaf (no next): only it is tested
        cand = [n - 1] if n <= 8 else range(n)
        for i in range(n):
            if not aabb_incl(inter, boxes[i]):
                continue
            if self._inside(i, cand, boxes):
                self.faces[i]["in"] = True

    def _inside(self, fi, cand, boxes):
        f = self.faces[fi]
        fp = [self.points[i] for i in f["p"]]
        c = div(add(add(fp[0], fp[1]), fp[2]), 3.0)
        fn = plane(*fp)[0]
        mode = self.mode
        lists = ([], [])
        closest = None                      # 4.1+: (conormal, dist2, origin_angle)

        def add_d(from_b, d, con=None):
            lst = lists[1 if from_b else 0]
            for e in lst:
                if (con is None or e[1] == con) and eq_approx(e[0], d):
                    return
            lst.append((d, con))

        for ci in cand:
            if ci == fi or not aabb_ray(boxes[ci], c, fn):
                continue
            cf = self.faces[ci]
            cp = [self.points[i] for i in cf["p"]]
            cn = plane(*cp)[0]
            if mode in ("g32", "g33"):
                same = dot(sub(cn, fn), sub(cn, fn)) < CMP_EPSILON2
            else:
                same = eq_approx(cn[0], fn[0]) and eq_approx(cn[1], fn[1]) and eq_approx(cn[2], fn[2])
            if same and point_in_tri3(c, cp):
                if (f["b"] if mode == "g32" else not f["b"]):
                    add_d(cf["b"], 0.0, True if mode == "g41" else None)
                if mode == "g41" and f["b"] != cf["b"] and not f["b"]:
                    closest = (1.0, 0.0, -3.4028234663852886e38)
                continue
            ip = ray_tri(c, fn, cp, CMP_EPSILON)
            if ip is None:
                continue
            if mode != "g41":
                add_d(cf["b"], length(sub(ip, c)))
                continue
            if f["b"] != cf["b"]:
                con = dot(fn, cn)
                d2 = dot(sub(ip, c), sub(ip, c))
                oa = abs(con)
                idist = dot(fn, sub(ip, c))
                for k in range(3):
                    pd = dot(fn, sub(cp[k], c))
                    if not eq_approx(pd, idist) and pd < idist:
                        oa = -oa
                        break
                if con != 0.0:
                    if closest is None:
                        closest = (con, d2, oa)
                    elif not eq_approx(d2, closest[1]) and d2 < closest[1]:
                        closest = (con, d2, oa)
                    elif eq_approx(d2, closest[1]) and oa < closest[2]:
                        closest = (con, d2, oa)
        if mode == "g41":
            return closest is not None and closest[0] > 0.0
        return (len(lists[0]) + len(lists[1])) & 1 == 1


class Build2D:
    def __init__(self, brush=None, fi=0, snap=0.0, mode="g33"):
        self.mode = mode
        self.g4 = mode in ("g40", "g41")
        self.verts, self.faces = [], []     # verts: [point2, uv]; faces: [i, j, k]
        self.snap2 = f32(snap * snap)
        if brush is None:
            return
        p = brush.faces[fi].v
        n, d = plane(*p)
        self.plane = (n, d)
        a0 = norm(sub(p[1], p[2]))
        a1 = norm(cross(a0, n))
        rows = ((a0[0], a1[0], n[0]), (a0[1], a1[1], n[1]), (a0[2], a1[2], n[2]))
        self.to3 = (rows, p[0])
        inv = basis_inv(rows)
        o = xform((inv, (0.0, 0.0, 0.0)), mul(p[0], -1.0))
        self.to2 = (inv, o)
        for k in range(3):
            q = xform(self.to2, p[k])
            self.verts.append([(f32(q[0]), f32(q[1])), brush.faces[fi].uv[k]])
        self.faces.append([0, 1, 2])

    def _pidx(self, pt):
        for i, v in enumerate(self.verts):
            if dist2_2(pt, v[0]) < self.snap2:
                return i
        return -1

    def _addv(self, pt, uv):
        i = self._pidx(pt)
        if i != -1:
            return i
        self.verts.append([(f32(pt[0]), f32(pt[1])), uv])
        return len(self.verts) - 1

    def _add_sorted(self, idx, ni):
        if ni < 0 or ni in idx:
            return
        if not idx:
            idx.append(ni)
            return
        if len(idx) == 1:
            fp, np_ = self.verts[idx[0]][0], self.verts[ni][0]
            ax = 1 if abs(np_[0] - fp[0]) < abs(np_[1] - fp[1]) else 0
            if np_[ax] < fp[ax]:
                idx.insert(0, ni)
            else:
                idx.append(ni)
            return
        fp, lp, np_ = self.verts[idx[0]][0], self.verts[idx[-1]][0], self.verts[ni][0]
        ax = 1 if abs(lp[0] - fp[0]) < abs(lp[1] - fp[1]) else 0
        for k, ii in enumerate(idx):
            if np_[ax] < self.verts[ii][0][ax]:
                idx.insert(k, ni)
                return
        idx.append(ni)

    def _merge(self, seg):
        segs = len(seg) - 1
        if segs < 2:
            return
        for si in range(1, segs):
            ci = 0
            inner = seg[si]
            if si > segs // 2:
                ci = segs
                inner = seg[segs + segs // 2 - si]
            mfi, mf, miv = [], [], []
            for fidx, f in enumerate(self.faces):
                for k in range(3):
                    if f[k] == inner:
                        mfi.append(fidx)
                        mf.append(list(f))
                        miv.append(k)
            for m, f in enumerate(mf):
                o0, o1 = f[(miv[m] + 1) % 3], f[(miv[m] + 2) % 3]
                if o0 == seg[ci] or o1 == seg[ci]:
                    continue
                e1 = (self.verts[o0][0], self.verts[seg[ci]][0])
                e2 = (self.verts[o1][0], self.verts[seg[ci]][0])
                if segs_parallel(e1, e2, self.snap2):
                    continue                # degenerate_points never fills (`!find()`), so nothing else happens
                self.faces.append([seg[ci], o0, o1])
            for fidx in sorted(mfi, reverse=True):
                del self.faces[fidx]

    def _edge_x(self, sp, idx):
        done = [] if self.mode == "g41" else None
        fi = 0
        while fi < len(self.faces):
            f = self.faces[fi]
            fv = [self.verts[f[0]], self.verts[f[1]], self.verts[f[2]]]
            for e in range(3):
                ep = (fv[e][0], fv[(e + 1) % 3][0])
                eu = (fv[e][1], fv[(e + 1) % 3][1])
                if done is not None:
                    key = (ep, eu)
                    if key in done:
                        continue
                    done.append(key)
                ip = None
                on_edge = False
                for k in range(2):
                    ip = closest_seg2(sp[k], ep)
                    if dist2_2(ip, sp[k]) < self.snap2:
                        on_edge = True
                        break
                if not on_edge:
                    ip = seg_x_seg2(sp[0], sp[1], ep[0], ep[1], self.g4)
                    if ip is None:
                        continue
                if dist2_2(ip, ep[0]) < self.snap2 or dist2_2(ip, ep[1]) < self.snap2:
                    continue
                if segs_parallel(sp, ep, self.snap2):
                    continue
                nv = self._addv(ip, interp_seg_uv(ep, eu, ip, self.g4))
                opp = f[(e + 2) % 3]
                self._add_sorted(idx, nv)
                if nv == opp:
                    del self.faces[fi]
                    fi -= 1
                    break
                cp = closest_seg2(self.verts[opp][0], sp)
                if dist2_2(cp, self.verts[opp][0]) < self.snap2:
                    self._add_sorted(idx, opp)
                left = [nv, f[(e + 1) % 3], opp]
                right = [opp, f[e], nv]
                self.faces[fi:fi + 1] = [left, right]
                fi -= 1
                break
            fi += 1

    def _insert_point(self, pt):
        nvi = -1
        fi = 0
        while fi < len(self.faces):
            f = self.faces[fi]
            pts = [self.verts[f[k]][0] for k in range(3)]
            uvs = [self.verts[f[k]][1] for k in range(3)]
            if self.mode != "g32" and tri_degenerate2(pts, self.snap2):
                fi += 1
                continue
            for k in range(3):
                if dist2_2(pt, pts[k]) < self.snap2:
                    return f[k]
            on_edge = False
            brk = False
            for e in range(3):
                ep = (pts[e], pts[(e + 1) % 3])
                eu = (uvs[e], uvs[(e + 1) % 3])
                cp = closest_seg2(pt, ep)
                if dist2_2(cp, pt) < self.snap2:
                    on_edge = True
                    nvi = self._addv(pt, interp_seg_uv(ep, eu, pt, self.g4))
                    opp = f[(e + 2) % 3]
                    if nvi == opp:
                        del self.faces[fi]
                        fi -= 1
                        break
                    np_ = self.verts[nvi][0]
                    if segs_parallel((np_, ep[0]), (np_, self.verts[opp][0]), self.snap2) and \
                            segs_parallel((np_, ep[1]), (np_, self.verts[opp][0]), self.snap2):
                        break
                    self.faces[fi:fi + 1] = [[nvi, f[(e + 1) % 3], opp], [opp, f[e], nvi]]
                    fi += 1
                    break
            if not on_edge and point_in_tri2(pt, pts[0], pts[1], pts[2]):
                nvi = self._addv(pt, interp_tri_uv(pts, uvs, pt, self.g4))
                np_ = self.verts[nvi][0]
                for k in range(3):
                    if self.mode == "g32":
                        ed = (pts[k], pts[(k + 1) % 3])
                        if segs_parallel(ed, (np_, pts[k]), self.snap2) and segs_parallel(ed, (np_, pts[(k + 1) % 3]), self.snap2):
                            continue
                    elif tri_degenerate2([pts[k], pts[(k + 1) % 3], np_], self.snap2):
                        continue
                    self.faces.append([f[k], f[(k + 1) % 3], nvi])
                del self.faces[fi]
                brk = True
            if brk:
                break
            fi += 1
        return nvi

    def insert(self, brush, fi):
        n, d = self.plane
        pts = []
        fv = brush.faces[fi].v
        for i in range(3):
            p = fv[i]
            if abs(f32(dot(n, p) - d)) <= CMP_EPSILON:
                q = sub(p, mul(n, f32(dot(n, p) - d)))
                q = xform(self.to2, q)
                pts.append((q[0], q[1]))
            else:
                nx = fv[(i + 1) % 3]
                if abs(f32(dot(n, nx) - d)) <= CMP_EPSILON:
                    continue
                if (dot(n, p) > d) == (dot(n, nx) > d):
                    continue
                seg = sub(p, nx)
                den = dot(n, seg)
                if zero_approx(den):
                    continue
                dist = f32(f32(dot(n, p) - d) / den)
                if dist < -CMP_EPSILON or dist > 1.0 + CMP_EPSILON:
                    continue
                q = xform(self.to2, add(p, mul(seg, -dist)))
                pts.append((q[0], q[1]))
        ins = [self._insert_point(p) for p in pts[:3]]
        if len(pts) == 2:
            idx = []
            self._edge_x((pts[0], pts[1]), idx)
            for i in range(2):
                self._add_sorted(idx, ins[i])
            self._merge(idx)
        elif len(pts) == 3:
            for e in range(3):
                idx = []
                self._edge_x((pts[e], pts[(e + 1) % 3]), idx)
                for i in range(2):
                    self._add_sorted(idx, ins[(e + i) % 3])
                self._merge(idx)

    def to_mesh(self, mm, smooth, invert, mat, from_b):
        for f in self.faces:
            p3 = [v3f(xform(self.to3, (self.verts[f[k]][0][0], self.verts[f[k]][0][1], 0.0))) for k in range(3)]
            mm.add_face(p3, [self.verts[f[k]][1] for k in range(3)], smooth, invert, mat, from_b)


def _update_faces(A, ia, B, ib, ca, cb, snap, mode):
    va, vb = A.faces[ia].v, B.faces[ib].v
    deg = False
    if snapable(va[0], va[1], snap) or snapable(va[0], va[2], snap) or snapable(va[1], va[2], snap):
        ca[ia] = Build2D(mode=mode)
        deg = True
    if snapable(vb[0], vb[1], snap) or snapable(vb[0], vb[2], snap) or snapable(vb[1], vb[2], snap):
        cb[ib] = Build2D(mode=mode)
        deg = True
    if deg:
        return
    for (pv, other) in ((va, vb), (vb, va)):
        n, d = plane(*pv)
        if n == (0.0, 0.0, 0.0):
            return
        over = under = 0
        for p in other:
            x = f32(dot(n, p) - d)
            if abs(x) <= CMP_EPSILON:
                continue
            if x > 0:
                over += 1
            else:
                under += 1
        if over == 3 or under == 3:
            return
    for i in range(3):
        aa = norm(sub(va[i], va[(i + 1) % 3]))
        for j in range(3):
            bb = norm(sub(vb[j], vb[(j + 1) % 3]))
            sep = cross(aa, bb)
            if sep == (0.0, 0.0, 0.0):
                continue
            sep = norm(sep)
            da = [dot(sep, p) for p in va]
            db = [dot(sep, p) for p in vb]
            mina, maxa, minb, maxb = min(da), max(da), min(db), max(db)
            minb = f32(minb - f32(f32(maxa - mina) * 0.5))
            maxb = f32(maxb + f32(f32(maxa - mina) * 0.5))
            dmin = f32(minb - f32(f32(mina + maxa) * 0.5))
            dmax = f32(maxb - f32(f32(mina + maxa) * 0.5))
            if dmin > CMP_EPSILON or dmax < -CMP_EPSILON:
                return
    if ia not in ca:
        ca[ia] = Build2D(A, ia, snap, mode)
    ca[ia].insert(B, ib)
    if ib not in cb:
        cb[ib] = Build2D(B, ib, snap, mode)
    cb[ib].insert(A, ia)


def merge_brushes(op, A, B, snap, mode):
    ca, cb = {}, {}
    for i, fa in enumerate(A.faces):
        for j, fb in enumerate(B.faces):
            if aabb_incl(fa.aabb, fb.aabb):
                _update_faces(A, i, B, j, ca, cb, snap, mode)
    mm = MeshMerge(snap, mode)
    for br, col, fb in ((A, ca, False), (B, cb, True)):
        for i, f in enumerate(br.faces):
            mat = br.materials[f.mat] if f.mat != -1 else None
            if i in col:
                col[i].to_mesh(mm, f.smooth, f.invert, mat, fb)
            else:
                mm.add_face(f.v, f.uv, f.smooth, f.invert, mat, fb)
    mm.mark_inside()
    r = Brush()
    for f in mm.faces:
        if op == OP_UNION and f["in"]:
            continue
        if op == OP_INTERSECTION and not f["in"]:
            continue
        if op == OP_SUBTRACTION and ((f["b"] and not f["in"]) or (not f["b"] and f["in"])):
            continue
        v = [mm.points[i] for i in f["p"]]
        uv = list(f["uv"])
        if op == OP_SUBTRACTION and f["b"]:
            v[1], v[2] = v[2], v[1]
            uv[1], uv[2] = uv[2], uv[1]
        r.faces.append(Face(v, uv, f["s"], f["i"], f["m"]))
    r.materials = list(mm.materials)
    return r


# ---- 4.4+: Manifold
def _pack_manifold(br, mats, M):
    import numpy as np
    by = {}
    for f in br.faces:
        by.setdefault(f.mat, []).append(f)
    vp, tv, ri, rid = [], [], [], []
    for mid, fl in by.items():
        ri.append(len(tv) * 3)
        r = M.Manifold.reserve_ids(1)
        rid.append(r)
        mats[r] = br.materials[mid] if 0 <= mid < len(br.materials) else None
        for f in fl:
            t = []
            for i in (0, 2, 1):
                t.append(len(vp))
                p = f.v[i]
                vp.append([p[0], p[1], p[2], 1.0 if f.invert else 0.0, 1.0 if f.smooth else 0.0, f.uv[i][0], f.uv[i][1]])
            tv.append(t)
    ri.append(len(tv) * 3)
    if not tv:
        return M.Manifold()
    mesh = M.Mesh64(vert_properties=np.array(vp, dtype=np.float64), tri_verts=np.array(tv, dtype=np.uint64),
                    run_index=np.array(ri, dtype=np.uint64), run_original_id=np.array(rid, dtype=np.uint32),
                    tolerance=2 * 1.1920928955078125e-07)
    mesh.merge()
    return M.Manifold(mesh)


def _unpack_manifold(man, mats):
    m = man.to_mesh64()
    br = Brush()
    ri = [int(x) for x in m.run_index]
    rid = [int(x) for x in m.run_original_id]
    vp = m.vert_properties
    tv = [int(x) for x in m.tri_verts.reshape(-1)]
    for r in range(len(ri) - 1):
        mat = mats.get(rid[r]) if r < len(rid) else None
        if mat not in br.materials:
            br.materials.append(mat)
        mi = br.materials.index(mat)
        for vi in range(ri[r], ri[r + 1], 3):
            first = tv[vi]
            v, uv = [], []
            for k in (0, 2, 1):
                q = vp[tv[vi + k]]
                v.append((f32(q[0]), f32(q[1]), f32(q[2])))
                uv.append((f32(q[5]), f32(q[6])))
            br.faces.append(Face(v, uv, vp[first][4] > 0.5, vp[first][3] > 0.5, mi))
    # materials -1 handling: Godot keeps a null entry in materials (material_id of a null Ref)
    return br


# ---- shapes
def _vt(ver):
    return tuple(ver) + (99,) * (3 - len(ver))


def _num(v, d):
    return f32(float(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else d


def _int(v, d):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else d


def build_prim(t, p, ver, mesh_cb=None):
    """CSG<t>::_build_brush (t without the 3D suffix) for node props p -> Brush (None: no brush)."""
    vt = _vt(ver)
    g3 = vt[0] == 3
    new3 = not g3 or vt >= (3, 4, 0)
    inv = bool(p.get("flip_faces", p.get("invert_faces", False)))
    mat = p.get("material")
    V, U, S, M, I = [], [], [], [], []

    def tri(a, b, c, ua, ub, uc, sm):
        V.extend((a, b, c))
        U.extend((ua, ub, uc))
        S.append(sm)
        M.append(mat)
        I.append(inv)

    if t == "CSGCombiner":
        return Brush()
    if t == "CSGBox":
        if g3:
            vm = (f32(_num(p.get("width"), 2.0) * 0.5), f32(_num(p.get("height"), 2.0) * 0.5), f32(_num(p.get("depth"), 2.0) * 0.5))
        else:
            sz = p.get("size")
            sz = [f32(float(x)) for x in sz.args] if sz is not None and hasattr(sz, "args") else [1.0, 1.0, 1.0]
            vm = (f32(sz[0] / 2), f32(sz[1] / 2), f32(sz[2] / 2))
        uvp = [(0, 0), (0, 1), (1, 1), (1, 0)]
        for i in range(6):
            fp = [[0.0] * 3 for _ in range(4)]
            for j in range(4):
                v = [1.0, float(1 - 2 * ((j >> 1) & 1)), 0.0]
                v[2] = v[1] * (1 - 2 * (j & 1))
                for k in range(3):
                    if i < 3:
                        fp[j][(i + k) % 3] = v[k]
                    else:
                        fp[3 - j][(i + k) % 3] = -v[k]
            q = [(x[0] * vm[0], x[1] * vm[1], x[2] * vm[2]) for x in fp]
            u = [(float(a), float(b)) for a, b in uvp]
            tri(q[0], q[1], q[2], u[0], u[1], u[2], False)
            tri(q[2], q[3], q[0], u[2], u[3], u[0], False)
    elif t == "CSGCylinder":
        r = _num(p.get("radius"), 1.0 if g3 else 0.5)
        h = _num(p.get("height"), 1.0 if g3 else 2.0)
        sides = _int(p.get("sides"), 8)
        cone = bool(p.get("cone", False))
        sm = bool(p.get("smooth_faces", True))
        vm = (r, f32(h * 0.5), r)
        for i in range(sides):
            inc = f32(float(i) / sides)
            incn = f32(float(i + 1) / sides)
            if new3 and i == sides - 1:
                incn = 0.0
            ang, angn = f32(inc * math.pi * 2.0), f32(incn * math.pi * 2.0)
            b0 = (f32(math.cos(ang)), 0.0, f32(math.sin(ang)))
            b1 = (f32(math.cos(angn)), 0.0, f32(math.sin(angn)))
            k = 0.0 if cone else 1.0
            fp = [add(b0, (0, -1, 0)), add(b1, (0, -1, 0)), add(mul(b1, k), (0, 1, 0)), add(mul(b0, k), (0, 1, 0))]
            q = [(x[0] * vm[0], x[1] * vm[1], x[2] * vm[2]) for x in fp]
            u = [(inc, 0.0), (incn, 0.0), (incn, 1.0), (inc, 1.0)]
            tri(q[0], q[1], q[2], u[0], u[1], u[2], sm)
            if not cone:
                tri(q[2], q[3], q[0], u[2], u[3], u[0], sm)
            cu = lambda x: (x[0] * 0.5 + 0.5, x[1] * 0.5 + 0.5)   # noqa: E731 (caps use x/y: Godot's quirk)
            tri(q[1], q[0], (0.0, -vm[1], 0.0), cu(fp[1]), cu(fp[0]), (0.5, 0.5), False)
            if not cone:
                tri(q[3], q[2], (0.0, vm[1], 0.0), cu(fp[1]), cu(fp[0]), (0.5, 0.5), False)
    elif t == "CSGSphere":
        rad = _num(p.get("radius"), 1.0 if g3 else 0.5)
        segs = _int(p.get("radial_segments"), 12)
        rings = _int(p.get("rings"), 6)
        sm = bool(p.get("smooth_faces", True))
        if not new3:
            for i in range(1, rings + 1):
                lat0 = math.pi * (-0.5 + (i - 1) / rings)
                z0, zr0, u0 = math.sin(lat0), math.cos(lat0), (i - 1) / rings
                lat1 = math.pi * (-0.5 + i / rings)
                z1, zr1, u1 = math.sin(lat1), math.cos(lat1), i / rings
                for j in range(segs, 0, -1):
                    l0 = 2 * math.pi * (j - 1) / segs
                    x0, y0, v0 = math.cos(l0), math.sin(l0), (i - 1) / segs
                    l1 = 2 * math.pi * j / segs
                    x1, y1, v1 = math.cos(l1), math.sin(l1), i / segs
                    v = [(x1 * zr0 * rad, z0 * rad, y1 * zr0 * rad), (x1 * zr1 * rad, z1 * rad, y1 * zr1 * rad),
                         (x0 * zr1 * rad, z1 * rad, y0 * zr1 * rad), (x0 * zr0 * rad, z0 * rad, y0 * zr0 * rad)]
                    u = [(v1, u0), (v1, u1), (v0, u1), (v0, u0)]
                    if i < rings:
                        tri(v[0], v[1], v[2], u[0], u[1], u[2], sm)
                    if i > 1:
                        tri(v[2], v[3], v[0], u[2], u[3], u[0], sm)
        else:
            poles = not g3 and vt >= (4, 4, 0)
            ls, lo = -math.pi / rings, math.tau / segs
            for i in range(rings):
                if poles and i == 0:
                    c0, s0 = 0.0, 1.0
                else:
                    la = ls * i + math.tau / 4
                    c0, s0 = math.cos(la), math.sin(la)
                if poles and i == rings - 1:
                    c1, s1 = 0.0, -1.0
                else:
                    la = ls * (i + 1) + math.tau / 4
                    c1, s1 = math.cos(la), math.sin(la)
                v0, v1 = i / rings, (i + 1) / rings
                for j in range(segs):
                    lg0 = lo * j
                    x0, z0, u0 = math.sin(lg0), math.cos(lg0), j / segs
                    lg1 = 0.0 if j == segs - 1 else lo * (j + 1)
                    x1, z1, u1 = math.sin(lg1), math.cos(lg1), (j + 1) / segs
                    v = [(x0 * c0 * rad, s0 * rad, z0 * c0 * rad), (x1 * c0 * rad, s0 * rad, z1 * c0 * rad),
                         (x1 * c1 * rad, s1 * rad, z1 * c1 * rad), (x0 * c1 * rad, s1 * rad, z0 * c1 * rad)]
                    u = [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]
                    if i > 0:
                        tri(v[0], v[1], v[2], u[0], u[1], u[2], sm)
                    if i < rings - 1:
                        tri(v[2], v[3], v[0], u[2], u[3], u[0], sm)
    elif t == "CSGTorus":
        mn, mx = f32(_num(p.get("inner_radius"), 2.0 if g3 else 0.5)), f32(_num(p.get("outer_radius"), 3.0 if g3 else 1.0))
        if mn == mx:
            return Brush()
        if mn > mx:
            mn, mx = mx, mn
        rad = f32((mx - mn) * 0.5)
        sides, rs = _int(p.get("sides"), 8), _int(p.get("ring_sides"), 6)
        sm = bool(p.get("smooth_faces", True))
        for i in range(sides):
            ii, iin = f32(i / sides), f32((i + 1) / sides)
            if new3 and i == sides - 1:
                iin = 0.0
            a, an = f32(ii * math.pi * 2.0), f32(iin * math.pi * 2.0)
            ni, nin = (math.cos(a), math.sin(a)), (math.cos(an), math.sin(an))
            for j in range(rs):
                jj, jjn = f32(j / rs), f32((j + 1) / rs)
                if new3 and j == rs - 1:
                    jjn = 0.0
                b, bn = f32(jj * math.pi * 2.0), f32(jjn * math.pi * 2.0)
                nj = (math.cos(b) * rad + mn + rad, math.sin(b) * rad)
                njn = (math.cos(bn) * rad + mn + rad, math.sin(bn) * rad)
                fp = [(ni[0] * nj[0], nj[1], ni[1] * nj[0]), (ni[0] * njn[0], njn[1], ni[1] * njn[0]),
                      (nin[0] * njn[0], njn[1], nin[1] * njn[0]), (nin[0] * nj[0], nj[1], nin[1] * nj[0])]
                u = [(ii, jj), (ii, jjn), (iin, jjn), (iin, jj)]
                tri(fp[0], fp[2], fp[1], u[0], u[2], u[1], sm)
                tri(fp[3], fp[2], fp[0], u[3], u[2], u[0], sm)
    elif t == "CSGMesh":
        surfs = mesh_cb(p.get("mesh")) if mesh_cb else None
        if not surfs:
            return Brush()
        for sf in surfs:
            if sf.get("prim", 3) != 3 or not sf.get("v"):
                continue
            vv, nn, uu = sf["v"], sf.get("n"), sf.get("uv")
            m = mat if mat is not None else sf.get("matkey")
            ids = sf.get("i") or list(range(len(vv) // 3))
            for j in range(0, len(ids) - 2, 3):
                q = [ids[j + k] for k in range(3)]
                v = [tuple(vv[x * 3:x * 3 + 3]) for x in q]
                nr = [tuple(nn[x * 3:x * 3 + 3]) if nn else (0.0, 0.0, 0.0) for x in q]
                u = [tuple(uu[x * 2:x * 2 + 2]) if uu else (0.0, 0.0) for x in q]
                flat = math.dist(nr[0], nr[1]) < CMP_EPSILON and math.dist(nr[0], nr[2]) < CMP_EPSILON
                V.extend(v)
                U.extend(u)
                S.append(not flat)
                M.append(m)
                I.append(inv)
    elif t == "CSGPolygon":
        return polygon_brush(p, vt, mat, inv)
    else:
        return None
    return Brush.from_faces(V, U, S, M, I)


# ---- CSGPolygon (csg_shape.cpp CSGPolygon::_build_brush, 3.4+ / 4.x rewrite; 3.2/3.3 had an older builder: same
# algorithm used, unverified there) + core/math/triangulate.cpp (ear clipping, real_t = float32)
def tri_area(c):
    a = 0.0
    n = len(c)
    p = n - 1
    for q in range(n):
        a = f32(a + f32(f32(c[p][0] * c[q][1]) - f32(c[p][1] * c[q][0])))
        p = q
    return f32(a * 0.5)


def _inside(ax, ay, bx, by, cx, cy, px, py, include_edges):
    acx, acy, bcx, bcy, ccx, ccy = f32(cx - bx), f32(cy - by), f32(ax - cx), f32(ay - cy), f32(bx - ax), f32(by - ay)
    apx, apy, bpx, bpy, cpx, cpy = f32(px - ax), f32(py - ay), f32(px - bx), f32(py - by), f32(px - cx), f32(py - cy)
    a = f32(f32(acx * bpy) - f32(acy * bpx))
    c = f32(f32(ccx * apy) - f32(ccy * apx))
    b = f32(f32(bcx * cpy) - f32(bcy * cpx))
    if include_edges:
        return a > 0 and b > 0 and c > 0
    return a >= 0 and b >= 0 and c >= 0


def _snip(c, u, v, w, n, V, relaxed):
    ax, ay = c[V[u]]
    bx, by = c[V[v]]
    cx, cy = c[V[w]]
    th = -CMP_EPSILON if relaxed else CMP_EPSILON
    if th > f32(f32(f32(bx - ax) * f32(cy - ay)) - f32(f32(by - ay) * f32(cx - ax))):
        return False
    for q in range(n):
        if q in (u, v, w):
            continue
        if _inside(ax, ay, bx, by, cx, cy, c[V[q]][0], c[V[q]][1], relaxed):
            return False
    return True


def triangulate(c):
    """Triangulate::triangulate -> flat index list (None: failed)."""
    n = len(c)
    if n < 3:
        return None
    V = list(range(n)) if 0.0 < tri_area(c) else [n - 1 - i for i in range(n)]
    out = []
    relaxed = False
    nv = n
    count = 2 * nv
    v = nv - 1
    while nv > 2:
        count -= 1
        if 0 >= count + 1:
            if relaxed:
                return None
            count = 2 * nv
            relaxed = True
        u = v if v < nv else 0
        v = u + 1 if u + 1 < nv else 0
        w = v + 1 if v + 1 < nv else 0
        if _snip(c, u, v, w, nv, V, relaxed):
            out += [V[u], V[v], V[w]]
            del V[v]
            nv -= 1
            count = 2 * nv
    return out


def _bmul(a, b):
    return tuple(tuple(f32(sum(f32(a[i][k] * b[k][j]) for k in range(3))) for j in range(3)) for i in range(3))


def polygon_brush(p, vt, mat, inv):
    """CSGPolygon depth / spin modes (path mode needs Path3D curve baking: not built, None)."""
    pv = p.get("polygon")
    vals = getattr(pv, "values", None)              # scene files: Packed (PoolVector2Array / PackedVector2Array)
    if vals is None:
        vals = getattr(pv, "args", None)            # Typed("PoolVector2Array", ...)
    a = [float(x) for x in vals] if vals is not None else [0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0, 0.0]
    poly = [(f32(a[i]), f32(a[i + 1])) for i in range(0, len(a) - 1, 2)]
    if len(poly) < 3:
        return Brush()
    mode = _int(p.get("mode"), 0)
    if mode not in (0, 1):
        return None
    if tri_area(poly) > 0:
        poly.reverse()
    ns = len(poly)
    sf = triangulate(poly)
    if not sf or len(sf) < 3:
        return Brush()
    rx0, ry0 = poly[0]
    rx1, ry1 = poly[0]
    for x, y in poly[1:]:
        rx0, ry0, rx1, ry1 = min(rx0, x), min(ry0, y), max(rx1, x), max(ry1, y)
    rw, rh = f32(rx1 - rx0), f32(ry1 - ry0)
    depth = _num(p.get("depth"), 1.0)
    sdeg, ssides = _num(p.get("spin_degrees"), 360.0), _int(p.get("spin_sides"), 8)
    smooth = bool(p.get("smooth_faces", False))
    if vt < (3, 4):
        return _polygon_brush_g33(poly, sf, (rx0, ry0, rw, rh), mode, depth, sdeg, ssides, smooth, mat, inv)
    if mode == 0:
        ext, ends = 1, 2
    else:
        ext, ends = ssides, (2 if sdeg < 360 else 0)
    I3 = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    cur = (I3, (0.0, 0.0, 0.0))
    V, U, S, M, IV = [], [], [], [], []

    def face(vs, us, sm):
        V.extend(vs)
        U.extend(us)
        S.append(sm)
        M.append(mat)
        IV.append(inv)

    def ruv(q):
        return (f32(f32(q[0] - rx0) / rw) if rw else 0.0, f32(f32(q[1] - ry0) / rh) if rh else 0.0)

    def pt(xf, q):
        return xform(xf, (q[0], q[1], 0.0))
    if ends > 0:                            # front end face (vertex order reversed)
        for fi in range(len(sf) // 3):
            vs, us = [], []
            for k in range(3):
                q = poly[sf[fi * 3 + 2 - k]]
                uv = ruv(q)
                vs.append(pt(cur, q))
                us.append((f32(uv[0] / 2), f32(1 - f32(uv[1] / 2))))
            face(vs, us, False)
    u_step = 1.0 / ext
    v_step = 1.0 / ns
    step = f32(f32(sdeg / ssides) * f32(math.pi / 180.0))
    cs, sn = f32(math.cos(step)), f32(math.sin(step))
    R = ((cs, 0.0, sn), (0.0, 1.0, 0.0), (f32(-sn), 0.0, cs))
    for x0 in range(ext):
        prev = cur
        if mode == 0:
            cur = (cur[0], (cur[1][0], cur[1][1], f32(cur[1][2] - depth)))
        elif vt >= (4, 4, 0) and ends == 0 and x0 == ext - 1:
            cur = (I3, (0.0, 0.0, 0.0))     # 4.4+: the closing step snaps back to the start
        else:
            cur = (_bmul(R, cur[0]), xform((R, (0.0, 0.0, 0.0)), cur[1]))
        u0, u1 = x0 * u_step, (x0 + 1) * u_step
        for y0 in range(ns):
            y1 = (y0 + 1) % ns
            v0, v1 = (y0 * v_step) / 2, ((y0 + 1) * v_step) / 2
            q = [pt(prev, poly[y0]), pt(cur, poly[y0]), pt(cur, poly[y1]), pt(prev, poly[y1])]
            uq = [(f32(u0), f32(v0)), (f32(u1), f32(v0)), (f32(u1), f32(v1)), (f32(u0), f32(v1))]
            face([q[0], q[1], q[2]], [uq[0], uq[1], uq[2]], smooth)
            face([q[2], q[3], q[0]], [uq[2], uq[3], uq[0]], smooth)
    if ends > 1:                            # back end face
        for fi in range(len(sf) // 3):
            vs, us = [], []
            for k in range(3):
                q = poly[sf[fi * 3 + k]]
                uv = ruv(q)
                vs.append(pt(cur, q))
                us.append((f32(1 - f32(uv[0] / 2)), f32(1 - f32(uv[1] / 2))))
            face(vs, us, False)
    return Brush.from_faces(V, U, S, M, IV)


def _polygon_brush_g33(poly, sf, rect, mode, depth, sdeg, ssides, smooth, mat, inv):
    """3.2/3.3 CSGPolygon builder (3.4 rewrote it): depth = both caps first, then sides split v0-v2; spin = per side
    cos/sin of the absolute angle, quads split v0-v1 diagonal reversed, caps after side 0 / the last side; UVs = polygon
    rect 0..1 (caps) and 0/1 per quad (sides)."""
    rx0, ry0, rw, rh = rect
    V, U, S, M, IV = [], [], [], [], []

    def face(vs, us, sm):                   # 3.3 meshes come out with v flipped vs these source UVs (dump-checked)
        V.extend(vs)
        U.extend([(u, f32(1.0 - v)) for u, v in us])
        S.append(sm)
        M.append(mat)
        IV.append(inv)

    def ruv(q, flip):
        u, v = (f32(f32(q[0] - rx0) / rw) if rw else 0.0), (f32(f32(q[1] - ry0) / rh) if rh else 0.0)
        return (f32(1.0 - u) if flip else u, v)
    ns = len(poly)
    QU = ((0.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1.0, 0.0))
    if mode == 0:
        nd = f32(-depth)
        for i in range(2):                  # i 0 = back cap at -depth (uv x flipped), 1 = front cap at 0
            src = (0, 1, 2) if i == 0 else (0, 2, 1)
            for j in range(0, len(sf), 3):
                vs, us = [], []
                for k in range(3):
                    q = poly[sf[j + src[k]]]
                    vs.append((q[0], q[1], nd if i == 0 else 0.0))
                    us.append(ruv(q, i == 0))
                face(vs, us, False)
        for i in range(ns):
            a, b = poly[i], poly[(i + 1) % ns]
            v = ((a[0], a[1], nd), (b[0], b[1], nd), (b[0], b[1], 0.0), (a[0], a[1], 0.0))
            face([v[0], v[1], v[2]], [QU[0], QU[1], QU[2]], smooth)
            face([v[2], v[3], v[0]], [QU[2], QU[3], QU[0]], smooth)
        return Brush.from_faces(V, U, S, M, IV)

    def ang(i):                             # float inci, double angle math, cosf/sinf
        inci = f32(float(i) / ssides)
        a = f32(-(f32(inci * sdeg) / 360.0) * math.pi * 2.0)
        return f32(math.cos(a)), f32(math.sin(a))

    def rot(n, q):
        return (f32(n[0] * q[0]), q[1], f32(n[1] * q[0]))
    for i in range(ssides):
        ni, nn = ang(i), ang(i + 1)
        for j in range(ns):
            a, b = poly[j], poly[(j + 1) % ns]
            v = (rot(ni, a), rot(ni, b), rot(nn, b), rot(nn, a))
            face([v[0], v[2], v[1]], [QU[0], QU[2], QU[1]], smooth)
            face([v[2], v[0], v[3]], [QU[2], QU[0], QU[3]], smooth)
        if i == 0 and sdeg < 360:
            for j in range(0, len(sf), 3):
                qs = [poly[sf[j + k]] for k in (0, 2, 1)]
                face([(q[0], q[1], 0.0) for q in qs], [ruv(q, False) for q in qs], False)
        if i == ssides - 1 and sdeg < 360:
            for j in range(0, len(sf), 3):
                qs = [poly[sf[j + k]] for k in (0, 1, 2)]
                face([rot(nn, q) for q in qs], [ruv(q, True) for q in qs], False)
    return Brush.from_faces(V, U, S, M, IV)


# ---- tree
class Node:
    __slots__ = ("name", "type", "props", "children", "parent")

    def __init__(self, name, typ, props):
        self.name, self.type, self.props, self.children, self.parent = name, typ, props, [], None

    def copy(self):
        n = Node(self.name, self.type, dict(self.props))
        for c in self.children:
            cc = c.copy()
            cc.parent = n
            n.children.append(cc)
        return n

    def path(self, root):
        parts = []
        n = self
        while n is not root and n is not None:
            parts.append(n.name)
            n = n.parent
        return "/".join(reversed(parts)) or "."


def ctype(t):
    t = str(t or "")
    return t[:-2] if t.startswith("CSG") and t.endswith("3D") else t


def is_csg(n):
    return n.type.startswith("CSG")


def transform(p):
    t = p.get("transform")
    if t is not None and hasattr(t, "args") and len(t.args) == 12:
        a = [f32(float(x)) for x in t.args]
        return ((tuple(a[0:3]), tuple(a[3:6]), tuple(a[6:9])), tuple(a[9:12]))
    return (((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)), (0.0, 0.0, 0.0))


def op_mode(ver):
    vt = _vt(ver)
    if vt[0] == 3:
        return "g32" if vt < (3, 3, 0) else "g33"
    if vt < (4, 1, 0):
        return "g40"
    if vt < (4, 4, 0):
        return "g41"
    return "manifold"


def manifold_version(vt):
    """Manifold release a Godot 4.4+ version bundles (thirdparty/README.md): 4.4 3.0.1; 4.5 git 76208dc (2025-07-15,
    right after v3.2.0); 4.6+ 3.3.2, which has no cp314 wheel: 3.2.1 is used (fixture parity 7/7 vs 4.7.2 real Godot,
    3.0.1 0/7)."""
    if vt < (4, 5, 0):
        return "3.0.1"
    return "3.2.0" if vt < (4, 6, 0) else "3.2.1"


_MANIFOLD = {}


def load_manifold(want):
    """manifold3d module of release want (None = not importable). Looks in $CSG_MANIFOLD_DIR/<want> and
    <sys.prefix>/manifold/<want> (pip install --no-deps --target <dir>/<want> manifold3d==<want>), then the installed
    manifold3d. Returns (module, version found)."""
    if want in _MANIFOLD:
        return _MANIFOLD[want]
    import glob
    import importlib.machinery
    import importlib.util
    import sys
    import os
    res = None
    for root in (os.environ.get("CSG_MANIFOLD_DIR"), os.path.join(sys.prefix, "manifold")):
        so = sorted(glob.glob(os.path.join(root, want, "manifold3d*.so"))) if root else []
        if so:
            loader = importlib.machinery.ExtensionFileLoader("manifold3d", so[0])
            spec = importlib.util.spec_from_file_location("manifold3d", so[0], loader=loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            res = (mod, want)
            break
    if res is None:
        try:
            import manifold3d
            from importlib.metadata import version
            try:
                v = version("manifold3d")
            except Exception:                                       # noqa: BLE001
                v = "?"
            res = (manifold3d, v)
        except ImportError:
            res = (None, None)
    _MANIFOLD[want] = res
    return res


class Ctx:
    def __init__(self, ver, mesh_cb=None, notes=None):
        self.ver, self.mode, self.mesh_cb = ver, op_mode(ver), mesh_cb
        self.notes = notes if notes is not None else {}
        self.M = None
        if self.mode == "manifold":
            want = manifold_version(ver)
            self.M, got = load_manifold(want)
            if self.M is None:
                self.mode = "g41"
                self.note("CSG 4.4+ without manifold3d (pip manifold3d==%s): 4.3 booleans used" % want)
            elif got != want:
                self.note("CSG: manifold3d %s used, Godot %s bundles %s" % (got, ".".join(map(str, ver)), want))

    def note(self, s):
        self.notes[s] = self.notes.get(s, 0) + 1


def get_brush(n, ctx):
    """CSGShape::_get_brush for node n (its local space)."""
    b = build_prim(n.type, n.props, ctx.ver, ctx.mesh_cb)
    if b is None:
        ctx.note("%s not built (empty brush)" % n.type)
        b = Brush()                         # Godot builds these; an empty brush keeps the children
    snap = f32(_num(n.props.get("snap"), 0.001))
    if ctx.mode == "manifold":
        mats = {}
        M = ctx.M
        cur = _mop(M, int(n.props.get("operation", 0) or 0))
        lst = [_pack_manifold(b, mats, M)]
        for c in n.children:
            if not is_csg(c) or c.props.get("visible", True) is False:
                continue
            cb = get_brush(c, ctx).transformed(transform(c.props))
            cm = _pack_manifold(cb, mats, M)
            op = _mop(M, int(c.props.get("operation", 0) or 0))
            if op != cur:
                r = M.Manifold.batch_boolean(lst, cur)
                lst = [r]
                cur = op
            lst.append(cm)
        return _unpack_manifold(M.Manifold.batch_boolean(lst, cur), mats)
    # every _build_brush returns a brush (a combiner's is empty), so even the first child goes through merge_brushes
    for c in n.children:
        if not is_csg(c) or c.props.get("visible", True) is False:
            continue
        cb = get_brush(c, ctx).transformed(transform(c.props))
        b = merge_brushes(int(c.props.get("operation", 0) or 0), b, cb, snap, ctx.mode)
    return b


def _mop(M, op):
    return {OP_SUBTRACTION: M.OpType.Subtract, OP_INTERSECTION: M.OpType.Intersect}.get(op, M.OpType.Add)


def shape_mesh(br, ver=None):
    """CSGShape::_update_shape: brush -> surfaces [(matkey, v, n, uv)] (material order, null-material surface last)
    and collision faces (_update_collision_faces), flat float lists. Before 3.4 every face (not only smooth ones)
    adds its normal to the shared-vertex sums that smooth faces read."""
    vec = {}
    every = ver is not None and _vt(ver)[0] == 3 and _vt(ver) < (3, 4, 0)
    for f in br.faces:
        if f.smooth or every:
            n = plane(*f.v)[0]
            for v in f.v:
                a = vec.get(v)
                vec[v] = n if a is None else add(a, n)
    nm = len(br.materials)
    surf = [([], [], []) for _ in range(nm + 1)]
    col = []
    for f in br.faces:
        if f.mat < -1 or f.mat >= nm + 1:
            continue
        si = nm if f.mat == -1 else f.mat
        order = (0, 2, 1) if f.invert else (0, 1, 2)
        pn = plane(*f.v)[0]
        tv = [None] * 3
        for j in range(3):
            v = f.v[j]
            n = pn
            if f.smooth and v in vec:
                n = norm(vec[v])
            if f.invert:
                n = mul(n, -1.0)
            tv[order[j]] = (v, n, f.uv[j])
        V, N, U = surf[si]
        for v, n, u in tv:
            V.extend(v)
            N.extend(n)
            U.extend(u)
        for k in order:
            col.extend(f.v[k])
    out = []
    for i, (V, N, U) in enumerate(surf):
        if V:
            out.append((br.materials[i] if i < nm else None, V, N, U))
    return out, col


# ---- scenes
def _refkey(res, ext, v):
    from common.variant import ExtRef, SubRef
    if isinstance(v, SubRef):
        return ("sub", res, str(v.id))
    if isinstance(v, ExtRef):
        p = ext.get(str(v.id))
        return ("ext", p) if p else None
    return v


def compose(res, load, depth=0, memo=None):
    """Scene res -> (root Node with instanced scenes expanded, {path: Node}, set of paths declared in res).
    load(res) -> cfgfile sections or None. Instance props override the instanced root; nodes without type/instance
    on an instanced path merge their props (editable children)."""
    memo = {} if memo is None else memo
    secs = load(res)
    if secs is None or depth > 8:
        return None, {}, set()
    ext = {}
    for s in secs:
        if s.tag == "ext_resource":
            ext[str(s.attrs.get("id"))] = str(s.attrs.get("path"))
    root, paths, declared = None, {}, set()
    for s in secs:
        if s.tag != "node":
            continue
        a = s.attrs
        name = str(a.get("name", ""))
        parent = a.get("parent")
        path = "." if parent is None else (name if str(parent) == "." else str(parent) + "/" + name)
        props = {k: _refkey(res, ext, v) if k in ("material", "mesh", "material_override") else v for k, v in s.props}
        typ = a.get("type")
        inst = a.get("instance")
        node = None
        if inst is not None:
            ip = ext.get(str(getattr(inst, "id", "")))
            if ip:
                if ip not in memo:
                    memo[ip] = compose(ip, load, depth + 1, memo)
                sroot = memo[ip][0]
                if sroot is not None:
                    node = sroot.copy()
                    node.name = name
                    node.props.update(props)
                    if typ:
                        node.type = ctype(typ)
            if node is None:
                node = Node(name, ctype(typ), props)
        elif typ is None and path in paths:
            paths[path].props.update(props)
            declared.add(path)
            continue
        else:
            node = Node(name, ctype(typ), props)
        declared.add(path)
        if parent is None:
            root = node
        else:
            par = paths.get(str(parent))
            if par is None:
                continue
            node.parent = par
            par.children.append(node)
        stack = [(node, path)]
        while stack:
            n, pth = stack.pop()
            paths[pth] = n
            for c in n.children:
                stack.append((c, (c.name if pth == "." else pth + "/" + c.name)))
    return root, paths, declared


def scene_roots(res, load, ctx, every=False):
    """CSG root shapes declared in scene res (instanced roots included: their props/children can differ from the
    instanced scene's) -> {path: (Brush, use_collision, scene transform, material_override key or None)};
    every: also roots inside instanced scenes (parity)."""
    root, paths, declared = compose(res, load)
    out = {}
    for pth in sorted(paths if every else declared):
        n = paths.get(pth)
        if n is None or not is_csg(n) or (n.parent is not None and is_csg(n.parent)):
            continue
        out[pth] = (get_brush(n, ctx), bool(n.props.get("use_collision", False)), scene_xform(n),
                    n.props.get("material_override"))
    return out


def scene_xform(n):
    """Transform of node n relative to its scene's root (ancestor transforms composed; nodes without one = identity)."""
    r, o = transform(n.props)
    p = n.parent
    while p is not None and p.parent is not None:
        pr, po = transform(p.props)
        o = add(xform((pr, (0.0, 0.0, 0.0)), o), po)
        r = tuple(tuple(f32(sum(pr[i][k] * r[k][j] for k in range(3))) for j in range(3)) for i in range(3))
        p = p.parent
    return r, o


def triplanar(surfs, info, xf):
    """Bake triplanar UVs (Godot's uv1_triplanar, sharp blend: the face normal's dominant axis) into CSG surfaces.
    info(matkey) -> None or (world, scale3, offset3, uv_scale2, uv_off2): world-triplanar uses xf (the root's scene
    transform); the runtime applies the material's uv1 scale/offset again, so baked UVs are divided back by them."""
    out = []
    for mk, V, N, U in surfs:
        ti = info(mk)
        if ti is None:
            out.append((mk, V, N, U))
            continue
        world, sc, off, us, uo = ti
        U = list(U)
        for t in range(0, len(V), 9):
            pts = [tuple(V[t + k * 3:t + k * 3 + 3]) for k in range(3)]
            if world:
                pts = [xform(xf, p) for p in pts]
            fn = cross(sub(pts[1], pts[0]), sub(pts[2], pts[0]))
            ax = max(range(3), key=lambda a: abs(fn[a]))
            for k, p in enumerate(pts):
                q = (p[0] * sc[0] + off[0], -(p[1] * sc[1] + off[1]), p[2] * sc[2] + off[2])
                # material.cpp triplanar_texture: x axis zy * (-1, 1), y axis xz, z axis xy
                uv = (-q[2], q[1]) if ax == 0 else ((q[0], q[2]) if ax == 1 else (q[0], q[1]))
                U[(t // 3 + k) * 2] = (uv[0] - uo[0]) / us[0] if us[0] else uv[0]
                U[(t // 3 + k) * 2 + 1] = (uv[1] - uo[1]) / us[1] if us[1] else uv[1]
        out.append((mk, V, N, U))
    return out
