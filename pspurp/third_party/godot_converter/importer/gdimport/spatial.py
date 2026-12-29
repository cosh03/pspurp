"""spatial.py: what a `shader_type spatial` shader does that the GE can do too (no shader runs on the PSP).

info(code, include) -> None (not a spatial shader) or a small table, for baked materials (gltf.material_props) and for the
runtime (manifest "sh3", render3d.lua mat_push):
  tex    sampler uniforms whose colour reaches ALBEDO, in the order the fragment function reads them (the first one the
         material has a picture for is drawn)
  col    colour uniform that reaches ALBEDO (only when it is the only one), cd = its default
  us, uo uniforms that scale / move UV ("UV = UV * us + uo", or in the texture() call); usd, uod = default or constant (x, y)
  unshaded, cull (Godot's: 1 front, 2 disabled), add, blend (writes ALPHA), scissor (ALPHA_SCISSOR: its constant, a uniform's
  name or 0.5), vcol (COLOR reaches ALBEDO), nodepth; nearest / clamp: sampler hints of tex[0] (4.x)
Everything else of the shader (vertex moves, dither, light functions) is not drawn."""
import re

from . import shadec

_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?f?"
_UNI = re.compile(r"\b(?:global\s+|instance\s+)?uniform\s+(?:(?:lowp|mediump|highp)\s+)?(\w+)\s+(\w+)\s*(?::([^=;]*))?(?:=([^;]*))?;")
_FUNC = re.compile(r"\b\w+\s+(\w+)\s*\(([^()]*)\)\s*\{")
_ASSIGN = re.compile(r"(?:^|[;{}()])\s*(?:(?:lowp|mediump|highp|const)\s+)*(?:\w+\s+)?(\w+)(?:\.\w+|\[[^\]]*\])*\s*[-+*/]?=(?!=)([^;]*)")
_ID = re.compile(r"(?<![\w.])[A-Za-z_]\w*")


def _bodies(code):
    out = {}
    for m in _FUNC.finditer(code):
        d, i = 1, m.end()
        while i < len(code) and d:
            d += {"{": 1, "}": -1}.get(code[i], 0)
            i += 1
        out[m.group(1)] = code[m.end():i - 1]
    return out


def _numbers(s):
    """the numbers of `0.5`, `vec2(1.0, 2.0)`, `vec4(1.0)`; None: not a constant"""
    m = re.fullmatch(r"\s*(?:vec[234]\s*\()?\s*((?:%s)(?:\s*,\s*%s)*)\s*\)?\s*" % (_NUM, _NUM), s or "")
    return [float(x.strip().rstrip("f")) for x in m.group(1).split(",")] if m else None


def _slice(body, start, funcs):
    """names whose values can reach variable `start` in body"""
    sets = [(m.group(1), m.group(2)) for m in _ASSIGN.finditer(body)]
    names, todo = set(), [start]
    while todo:
        n = todo.pop()
        if n in names:
            continue
        names.add(n)
        for lhs, rhs in sets:
            if lhs == n:
                todo += _ID.findall(rhs)
        if n in funcs:
            todo += _ID.findall(funcs[n])
    return names


def _uv(text, unis):
    """(scale, offset) of the first `UV * a + b` in text: a uniform's name, [x, y] or None"""
    def term(s):
        if s is None:
            return None
        if s in unis:
            return s if unis[s][0] in ("vec2", "vec3", "float") else None
        v = _numbers(s)
        return (v * 2)[:2] if v else None
    t = r"(?:\w+\s*\([^()]*\)|%s|[A-Za-z_]\w*)" % _NUM
    uv = r"(?<![\w.])UV(?:\.xy)?"
    m = re.search(r"%s\s*\*=\s*(%s)\s*;" % (uv, t), text)
    if m:
        a = re.search(r"%s\s*\+=\s*(%s)\s*;" % (uv, t), text)
        return term(m.group(1)), term(a.group(1)) if a else None
    m = re.search(r"%s\s*\*\s*(%s)\s*(?:\+\s*(%s)\s*)?(?=[;,)])" % (uv, t, t), text)
    if m:
        return term(m.group(1)), term(m.group(2))
    m = re.search(r"%s\s*\+=?\s*(%s)\s*(?=[;,)])" % (uv, t), text)
    return None, term(m.group(1)) if m else None


def info(code, include=None):
    if not code or shadec.render_meta(code)["type"] != "spatial":
        return None
    try:
        code = shadec.preprocess(code, include or (lambda p: None))
    except Exception:                                         # noqa: BLE001 - an odd include: read what is there
        code = shadec.strip_comments(code)
    modes = set(re.findall(r"\w+", " ".join(re.findall(r"\brender_mode\s+([^;]*);", code))))
    unis = {m.group(2): (m.group(1), m.group(3) or "", m.group(4)) for m in _UNI.finditer(code)}
    funcs = _bodies(code)
    frag, vert = funcs.pop("fragment", ""), funcs.pop("vertex", "")
    funcs.pop("light", None)
    out = {}
    reach = _slice(frag, "ALBEDO", funcs)
    order = [n for n in _ID.findall(frag + " " + " ".join(funcs.values()))]
    tex = [n for n in dict.fromkeys(order) if n in reach and unis.get(n, ("",))[0] == "sampler2D"
           and not re.search(r"hint_(screen|depth|normal_roughness)_texture|hint_normal", unis[n][1])]
    if tex:
        out["tex"] = tex
        h = unis[tex[0]][1]
        if "filter_nearest" in h:
            out["nearest"] = True
        if "repeat_disable" in h:
            out["clamp"] = True
    cols = [n for n in dict.fromkeys(order) if n in reach and unis.get(n, ("",))[0] in ("vec4", "vec3")
            and re.search(r"hint_color|source_color", unis[n][1])]
    if len(cols) == 1:
        out["col"] = cols[0]
        v = _numbers(unis[cols[0]][2])
        if v:
            out["cd"] = ((v * 4)[:4] if len(v) == 1 else (v + [1.0])[:4])
    us, uo = _uv(vert, unis)
    if us is None and uo is None:
        us, uo = _uv(frag, unis)
    for key, v, d in (("us", us, 1.0), ("uo", uo, 0.0)):
        if isinstance(v, str):
            out[key] = v
            q = _numbers(unis[v][2])
            if q:
                out[key + "d"] = (q * 2)[:2] if len(q) == 1 else q[:2]
        elif v and v != [d, d]:
            out[key + "d"] = v
    if "unshaded" in modes:
        out["unshaded"] = True
    cull = 1 if "cull_front" in modes else 2 if "cull_disabled" in modes else 0
    if cull:
        out["cull"] = cull
    if "blend_add" in modes:
        out["add"] = True
    if modes & {"depth_test_disable", "depth_test_disabled"}:
        out["nodepth"] = True
    if "COLOR" in reach:
        out["vcol"] = True
    sets = {m.group(1): m.group(2).strip() for m in _ASSIGN.finditer(frag)}
    cut = sets.get("ALPHA_SCISSOR_THRESHOLD", sets.get("ALPHA_SCISSOR"))
    if cut is not None:
        v = _numbers(cut)
        out["scissor"] = v[0] if v else cut if unis.get(cut, ("",))[0] == "float" else 0.5
    elif "ALPHA" in sets and _numbers(sets["ALPHA"]) != [1.0]:
        out["blend"] = True
    return out


def material(inf, values):
    """info + the material's uniform values {name: python value} -> (sampler name with a value or None, dump material fields)"""
    def nums(n, d, k):
        v = values.get(n) if isinstance(n, str) else None
        a = getattr(v, "args", None)
        if a and all(isinstance(x, (int, float)) for x in a):
            return ([float(x) for x in a] + [1.0] * k)[:k]
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return [float(v)] * k
        return list(d)
    sc = inf.get("scissor")
    d = {"albedo": nums(inf.get("col"), inf.get("cd", [1.0] * 4), 4), "tex": None, "no_depth": bool(inf.get("nodepth")),
         "vcol": bool(inf.get("vcol")), "cull": inf.get("cull", 0), "unshaded": bool(inf.get("unshaded")),
         "transparency": 2 if sc is not None else 1 if inf.get("blend") or inf.get("add") else 0,
         "scissor": (sc if isinstance(sc, float) else nums(sc, [0.5], 1)[0]) if sc is not None else 0.5,
         "uv_scale": nums(inf.get("us"), inf.get("usd", [1.0, 1.0]), 2), "uv_off": nums(inf.get("uo"), inf.get("uod", [0.0, 0.0]), 2)}
    return next((n for n in inf.get("tex", ()) if values.get(n) is not None), None), d
