"""Variant (common.variant model) -> tagged Lua-ready Python data (ARCH §1.3 'Variant encoding')."""
import base64
import math

from common.variant import SName, NPath, Typed, GArray, GDict, Packed, ExtRef, SubRef, Obj, Ctor

_PK = {"PI": "PI", "PI64": "PI", "PF": "PF", "PF64": "PF", "PV2": "PV2", "PV3": "PV3", "PV4": "PV4", "PC": "PC", "PS": "PS"}
NULL = ["null"]


class Refs:
    """Maps file-local ext/sub ids to 1-based indices; unknown ids are reported and become {"null"}."""

    def __init__(self, ext=None, sub=None, report=None):
        self.ext = ext if ext is not None else {}
        self.sub = sub if sub is not None else {}
        self.report = report
        self.alias = {}     # sub id -> ext index: embedded textures that stand for a file (resconv.imported_texture)

    def ref(self, v):
        if isinstance(v, SubRef) and v.id in self.alias:
            return ["ext", self.alias[v.id]]
        m = self.sub if isinstance(v, SubRef) else self.ext
        i = m.get(v.id)
        if i is None and isinstance(v.id, int):
            i = m.get(str(v.id))
        if i is None:
            if self.report is not None:
                self.report("dangling %s %r" % ("SubResource" if isinstance(v, SubRef) else "ExtResource", v.id))
            return list(NULL)
        return ["sub" if isinstance(v, SubRef) else "ext", i]


def num(x):
    if isinstance(x, float) and math.isfinite(x) and x == int(x) and abs(x) < 1e15:
        return int(x) if x != 0 else 0
    return x


def enc(v, refs, warn=None):
    if v is None:
        return list(NULL)
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return num(v)
    if isinstance(v, NPath):
        return ["NP", str(v)]
    if isinstance(v, str):
        return str(v)
    if isinstance(v, Typed):
        return [v.tag] + [num(x) for x in v.args]
    if isinstance(v, GArray) or isinstance(v, list) and not isinstance(v, GDict):
        return ["A"] + [enc(x, refs, warn) for x in v]
    if isinstance(v, GDict):
        out = ["D"]
        for k, x in v:
            out.append(enc(k, refs, warn))
            out.append(enc(x, refs, warn))
        return out
    if isinstance(v, Packed):
        if v.kind == "PB":
            return ["PB", base64.b64encode(v.values).decode("ascii")]
        if v.kind == "PS":
            return ["PS"] + [str(x) for x in v.values]
        return [_PK[v.kind]] + [num(x) for x in v.values]
    if isinstance(v, (ExtRef, SubRef)):
        return refs.ref(v)
    if isinstance(v, Obj):
        props = {}
        for k, x in v.props:
            if isinstance(k, str) and k not in ("resource_local_to_scene", "resource_name", "script") or \
                    (k == "script" and x is not None):
                props[str(k)] = enc(x, refs, warn)
        return ["obj", v.cls, props]
    if isinstance(v, Ctor):
        if v.name == "Resource" and v.args and isinstance(v.args[0], str):
            return ["res", v.args[0]]
        if warn:
            warn("constructor %s() kept as null" % v.name)
        return list(NULL)
    raise TypeError("cannot encode %r" % (v,))
