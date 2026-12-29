"""GradientTexture (G3) / GradientTexture1D / GradientTexture2D baked to an image at import (the runtime has no gradient
textures; particles read the Gradient itself). Pixel rules as Godot 3.5/4.4 scene/resources (gradient_texture.cpp
GradientTexture1D::_update, GradientTexture2D::_update + _get_gradient_offset_at; gradient.h get_color_at_offset incl.
4.2+ interpolation_color_space), bytes = uint8(CLAMP(c * 255, 0, 255)) (truncation, as Godot)."""
import math

from PIL import Image

from common.variant import Packed, Typed

TYPES = ("GradientTexture1D", "GradientTexture2D", "GradientTexture")
MAX_SIDE = 4096                    # bigger bakes are clamped (Godot allows 16384; the importer's >1024 rule scales anyway)
DEFAULT_POINTS = [(0.0, (0.0, 0.0, 0.0, 1.0)), (1.0, (1.0, 1.0, 1.0, 1.0))]


def _nums(v):
    if isinstance(v, Packed):
        return [float(x) for x in v.values]
    if isinstance(v, Typed):
        return [float(x) for x in v.args]
    if isinstance(v, (list, tuple)):
        return [float(x) for x in v]
    return None


def gradient_points(props):
    """(points sorted by offset, interpolation_mode, color_space) of a Gradient's raw props (dict)."""
    offs, cols = _nums(props.get("offsets")), _nums(props.get("colors"))
    if offs is None and cols is None:
        pts = list(DEFAULT_POINTS)
    else:
        offs = offs if offs is not None else [0.0, 1.0]
        cols = cols if cols is not None else [0, 0, 0, 1, 1, 1, 1, 1]
        n = min(len(offs), len(cols) // 4)
        pts = [(offs[i], tuple(cols[i * 4:i * 4 + 4])) for i in range(n)]
    pts.sort(key=lambda p: p[0])
    mode = props.get("interpolation_mode", 0)
    cs = props.get("interpolation_color_space", 0)
    return pts, int(mode) if isinstance(mode, (int, float)) else 0, int(cs) if isinstance(cs, (int, float)) else 0


def _s2l(c):
    return c / 12.92 if c < 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _l2s(c):
    return 12.92 * c if c < 0.0031308 else 1.055 * (max(c, 0.0) ** (1 / 2.4)) - 0.055


def _cbrt(x):
    return math.copysign(abs(x) ** (1 / 3), x)


def _fwd(c, cs):
    if cs == 1:
        return (_s2l(c[0]), _s2l(c[1]), _s2l(c[2]), c[3])
    if cs == 2:   # ok_color linear_srgb_to_oklab
        r, g, b = _s2l(c[0]), _s2l(c[1]), _s2l(c[2])
        l = _cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
        m = _cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
        s = _cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
        return (0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
                1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
                0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s, c[3])
    return c


def _inv(c, cs):
    if cs == 1:
        return (_l2s(c[0]), _l2s(c[1]), _l2s(c[2]), c[3])
    if cs == 2:
        L, a, b = c[0], c[1], c[2]
        l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
        m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
        s = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3
        r = 4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
        g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
        bb = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s
        return (_l2s(r), _l2s(g), _l2s(bb), c[3])
    return c


def color_at(pts, mode, cs, o):
    if not pts:
        return (0.0, 0.0, 0.0, 1.0)
    lo, hi, mid = 0, len(pts) - 1, 0
    while lo <= hi:                       # Godot's binary search (exact hit returns that point)
        mid = (lo + hi) // 2
        if pts[mid][0] > o:
            hi = mid - 1
        elif pts[mid][0] < o:
            lo = mid + 1
        else:
            return pts[mid][1]
    if pts[mid][0] > o:
        mid -= 1
    a, b = mid, mid + 1
    if b >= len(pts):
        return pts[-1][1]
    if a < 0:
        return pts[0][1]
    (o1, c1), (o2, c2) = pts[a], pts[b]
    w = (o - o1) / (o2 - o1) if o2 != o1 else 0.0
    if mode == 1:
        return c1
    if mode == 2:
        c0, c3 = pts[max(a - 1, 0)][1], pts[min(b + 1, len(pts) - 1)][1]
        q0, q1, q2, q3 = (_fwd(c, cs) for c in (c0, c1, c2, c3))
        return _inv(tuple(q1[i] + 0.5 * w * (q2[i] - q0[i] + w * (2 * q0[i] - 5 * q1[i] + 4 * q2[i] - q3[i]
                                                                + w * (3 * (q1[i] - q2[i]) + q3[i] - q0[i])))
                          for i in range(4)), cs)
    q1, q2 = _fwd(c1, cs), _fwd(c2, cs)
    return _inv(tuple(q1[i] + (q2[i] - q1[i]) * w for i in range(4)), cs)


def _r(c):
    """Color.get_r8 ...: rounded (gradient textures since 4.6)."""
    return bytes(int(min(max(v * 255.0 + 0.5, 0.0), 255.0)) for v in c)


def _b(c):
    return bytes(int(min(max(v * 255.0, 0.0), 255.0)) for v in c)


def _vec(v, d):
    n = _nums(v)
    return (n[0], n[1]) if n and len(n) >= 2 else d


def _int(v, d):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else d


def bake(typ, props, grad_props, g3=False, rounded=False):
    """PIL RGBA image of a gradient texture. props: the texture's raw props (dict), grad_props: its Gradient's (dict, None
    = no gradient: Godot draws nothing -> None)."""
    if grad_props is None:
        return None
    pts, mode, cs = gradient_points(grad_props)
    _b = _r if rounded else globals()["_b"]
    if g3:
        cs = 0                                                     # 3.x has no interpolation_color_space
    if typ in ("GradientTexture1D", "GradientTexture"):
        w = min(max(_int(props.get("width"), 2048 if g3 else 256), 1), MAX_SIDE)
        data = b"".join(_b(color_at(pts, mode, cs, i / (w - 1) if w > 1 else 0.0)) for i in range(w))   # 1-wide: 0/0 -> nan in Godot
        return Image.frombytes("RGBA", (w, 1), data)
    w = min(max(_int(props.get("width"), 64), 1), MAX_SIDE)
    h = min(max(_int(props.get("height"), 64), 1), MAX_SIDE)
    fill, rep = _int(props.get("fill"), 0), _int(props.get("repeat"), 0)
    fx, fy = _vec(props.get("fill_from"), (0.0, 0.0))
    tx, ty = _vec(props.get("fill_to"), (1.0, 0.0))
    dx, dy = tx - fx, ty - fy
    ll = math.hypot(dx, dy)
    out = bytearray()
    cache = {}
    for y in range(h):
        py = y / (h - 1) if h > 1 else 0.0
        for x in range(w):
            px = x / (w - 1) if w > 1 else 0.0
            if ll == 0:
                o = 0.0
            elif fill == 0:   # closest point on the uncapped line, signed distance along it
                t = ((px - fx) * dx + (py - fy) * dy) / (ll * ll)
                o = t
            elif fill == 1:
                o = math.hypot(px - fx, py - fy) / ll
            elif fill == 2 and not g3:
                o = max(abs(px - fx), abs(py - fy)) / max(abs(dx), abs(dy))
            else:
                o = 0.0
            if ll != 0:
                if rep == 0:
                    o = min(max(o, 0.0), 1.0)
                elif rep == 1:
                    o = math.fmod(o, 1.0)
                    if o < 0:
                        o += 1
                elif rep == 2:
                    o = math.fmod(abs(o), 2.0)
                    if o > 1.0:
                        o = 2.0 - o
            k = round(o, 7)
            c = cache.get(k)
            if c is None:
                c = cache[k] = _b(color_at(pts, mode, cs, o))
            out += c
    return Image.frombytes("RGBA", (w, h), bytes(out))
