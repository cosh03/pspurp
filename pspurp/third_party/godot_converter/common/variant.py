"""Godot text Variant parser (G3 + G4 .tscn/.tres/project.godot/ConfigFile syntax).

parse_value(text) -> Python value; Tokens/Parser are reused by the resource-file reader (importer/gdimport/resfile.py).
Python model of a Variant:
  None, bool, int, float, str            native (StringName -> SName(str), NodePath -> NPath(str))
  Typed(tag, args)                       V2 V2i R2 R2i C T2 V3 V3i V4 V4i Q Basis T3 Plane AABB Proj (args = flat numbers)
  GArray(list)  (.etype = element type name or None)    GDict (ordered list of (k, v) pairs; .get(k))
  Packed(kind, values)                   kind PI PI64 PF PF64 PV2 PV3 PC PS PB(values = bytes) PV4
  ExtRef(id)  SubRef(id)                 resource references (id = int (G3) or str (G4))
  Obj(cls, GDict)                        Object(Class, "k": v, ...)
  Ctor(name, args)                       any other constructor (Callable(), Signal(), RID(), Resource("path"), ...)
"""
import base64
import math

__all__ = ["SName", "NPath", "Typed", "GArray", "GDict", "Packed", "ExtRef", "SubRef", "Obj", "Ctor",
           "ParseError", "Parser", "parse_value"]


class ParseError(ValueError):
    pass


class SName(str):
    __slots__ = ()


class NPath(str):
    __slots__ = ()


class Typed:
    __slots__ = ("tag", "args")

    def __init__(self, tag, args):
        self.tag, self.args = tag, list(args)

    def __eq__(self, o):
        return isinstance(o, Typed) and o.tag == self.tag and o.args == self.args

    def __repr__(self):
        return "%s(%s)" % (self.tag, ", ".join(map(repr, self.args)))


class GArray(list):
    etype = None


class GDict(list):
    """Ordered dictionary as a list of (key, value) pairs (keys may be unhashable Variants)."""

    def get(self, key, default=None):
        for k, v in self:
            if k == key and isinstance(k, bool) == isinstance(key, bool):
                return v
        return default

    def keys(self):
        return [k for k, _ in self]

    def to_dict(self):
        return {k: v for k, v in self if isinstance(k, (str, int, float))}


class Packed:
    __slots__ = ("kind", "values")

    def __init__(self, kind, values):
        self.kind, self.values = kind, values

    def __eq__(self, o):
        return isinstance(o, Packed) and o.kind == self.kind and o.values == self.values

    def __repr__(self):
        return "Packed%s(%r)" % (self.kind, self.values[:8] if not isinstance(self.values, bytes) else self.values[:8])


class ExtRef:
    __slots__ = ("id",)

    def __init__(self, id):
        self.id = id

    def __eq__(self, o):
        return isinstance(o, ExtRef) and o.id == self.id

    def __hash__(self):
        return hash(("ext", self.id))

    def __repr__(self):
        return "ExtRef(%r)" % (self.id,)


class SubRef(ExtRef):
    __slots__ = ()

    def __eq__(self, o):
        return isinstance(o, SubRef) and o.id == self.id

    def __hash__(self):
        return hash(("sub", self.id))

    def __repr__(self):
        return "SubRef(%r)" % (self.id,)


class Obj:
    __slots__ = ("cls", "props")

    def __init__(self, cls, props):
        self.cls, self.props = cls, props

    def __repr__(self):
        return "Obj(%s, %r)" % (self.cls, list(self.props))


class Ctor:
    __slots__ = ("name", "args")

    def __init__(self, name, args):
        self.name, self.args = name, args

    def __repr__(self):
        return "Ctor(%s, %r)" % (self.name, self.args)


# constructor name -> (tag, number of floats); G3 and G4 names
_TYPED = {
    "Vector2": ("V2", 2), "Vector2i": ("V2i", 2), "Rect2": ("R2", 4), "Rect2i": ("R2i", 4),
    "Color": ("C", 4), "Transform2D": ("T2", 6), "Vector3": ("V3", 3), "Vector3i": ("V3i", 3),
    "Vector4": ("V4", 4), "Vector4i": ("V4i", 4), "Quat": ("Q", 4), "Quaternion": ("Q", 4),
    "Basis": ("Basis", 9), "Transform": ("T3", 12), "Transform3D": ("T3", 12), "Plane": ("Plane", 4),
    "AABB": ("AABB", 6), "Projection": ("Proj", 16),
}
_INT_TAGS = {"V2i", "V2i", "R2i", "V3i", "V4i"}
# packed array constructor -> (kind, components per element or 0 for scalars)
_PACKED = {
    "PoolIntArray": ("PI", 0), "PackedInt32Array": ("PI", 0), "PackedInt64Array": ("PI64", 0),
    "PoolRealArray": ("PF", 0), "PackedFloat32Array": ("PF", 0), "PackedFloat64Array": ("PF64", 0),
    "PoolVector2Array": ("PV2", 2), "PackedVector2Array": ("PV2", 2),
    "PoolVector3Array": ("PV3", 3), "PackedVector3Array": ("PV3", 3), "PackedVector4Array": ("PV4", 4),
    "PoolColorArray": ("PC", 4), "PackedColorArray": ("PC", 4),
    "PoolStringArray": ("PS", 0), "PackedStringArray": ("PS", 0),
    "PoolByteArray": ("PB", 0), "PackedByteArray": ("PB", 0),
}
_BYTES = {k for k, v in _PACKED.items() if v[0] == "PB"}
_NO_DIGITS = {ord(c): None for c in "0123456789, \t\r\n"}
_ESC = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", '"': '"', "'": "'", "\\": "\\"}
_IDCH = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_NUMSTART = set("0123456789-+.")


class Parser:
    """Recursive-descent Variant parser over a text with a moving position (self.i)."""

    def __init__(self, text, pos=0):
        self.s, self.i, self.n = text, pos, len(text)

    # -- low level
    def err(self, msg):
        line = self.s.count("\n", 0, self.i) + 1
        raise ParseError("%s at line %d: %r" % (msg, line, self.s[self.i:self.i + 40]))

    def ws(self):
        s, n, i = self.s, self.n, self.i
        while i < n:
            c = s[i]
            if c in " \t\r\n﻿":
                i += 1
            elif c == ";" or c == "#":           # ConfigFile comments (project.godot)
                j = s.find("\n", i)
                i = n if j < 0 else j + 1
            else:
                break
        self.i = i

    def peek(self):
        self.ws()
        return self.s[self.i] if self.i < self.n else ""

    def expect(self, ch):
        if self.peek() != ch:
            self.err("expected %r" % ch)
        self.i += 1

    def ident(self):
        self.ws()
        s, i = self.s, self.i
        j = i
        while j < self.n and s[j] in _IDCH:
            j += 1
        if j == i:
            self.err("expected identifier")
        self.i = j
        return s[i:j]

    def string(self):
        s = self.s
        q = s[self.i]
        i = self.i + 1
        out = []
        while True:
            j = i
            while j < self.n and s[j] != q and s[j] != "\\":
                j += 1
            if j >= self.n:
                self.err("unterminated string")
            out.append(s[i:j])
            if s[j] == q:
                self.i = j + 1
                return "".join(out)
            c = s[j + 1] if j + 1 < self.n else ""
            if c == "u" or c == "U":
                ln = 4 if c == "u" else 6
                hx = s[j + 2:j + 2 + ln]
                try:
                    cp = int(hx, 16)
                except ValueError:
                    out.append("\\" + c)
                    i = j + 2
                    continue
                if 0xD800 <= cp < 0xDC00 and s[j + 6:j + 8] == "\\u":   # surrogate pair
                    lo = int(s[j + 8:j + 12], 16)
                    cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00)
                    j += 6
                out.append(chr(cp) if not 0xD800 <= cp < 0xE000 else "�")
                i = j + 2 + ln
            else:
                out.append(_ESC.get(c, c))
                i = j + 2

    def number(self):
        s, i = self.s, self.i
        j = i
        if j < self.n and s[j] in "+-":
            j += 1
        if s.startswith("inf", j):
            self.i = j + 3
            return -math.inf if s[i] == "-" else math.inf
        if s.startswith("nan", j):
            self.i = j + 3
            return math.nan
        while j < self.n and (s[j].isdigit() or s[j] in ".eE" or (s[j] in "+-" and s[j - 1] in "eE")):
            j += 1
        tok = s[i:j]
        self.i = j
        try:
            if any(c in tok for c in ".eE"):
                return float(tok)
            return int(tok)
        except ValueError:
            self.i = i
            self.err("bad number")

    # -- values
    def value(self):
        c = self.peek()
        if c == '"':
            return self.string()
        if c == "&" and self.s[self.i + 1:self.i + 2] == '"':
            self.i += 1
            return SName(self.string())
        if c == "^" and self.s[self.i + 1:self.i + 2] == '"':
            self.i += 1
            return NPath(self.string())
        if c == "[":
            return self.array()
        if c == "{":
            return self.dict()
        if c in _NUMSTART:
            if c in "+-" and self.s[self.i + 1:self.i + 2].isalpha() and not self.s.startswith("inf", self.i + 1) \
                    and not self.s.startswith("nan", self.i + 1):
                self.err("bad value")
            return self.number()
        if c == "":
            self.err("unexpected end")
        if c not in _IDCH:
            self.err("bad value")
        name = self.ident()
        return self.named(name)

    def array(self, etype=None):
        self.expect("[")
        out = GArray()
        out.etype = etype
        while True:
            c = self.peek()
            if c == "]":
                self.i += 1
                return out
            out.append(self.value())
            c = self.peek()
            if c == ",":
                self.i += 1
            elif c != "]":
                self.err("expected , or ] in array")

    def dict(self):
        self.expect("{")
        out = GDict()
        while True:
            c = self.peek()
            if c == "}":
                self.i += 1
                return out
            k = self.value()
            c = self.peek()
            if c == ":":
                self.i += 1
            elif c == "=":                          # G3 inline Object()-style "k" = v (rare, tolerate)
                self.i += 1
            else:
                self.err("expected : in dictionary")
            out.append((k, self.value()))
            c = self.peek()
            if c == ",":
                self.i += 1
            elif c != "}":
                self.err("expected , or } in dictionary")

    def args(self):
        """'(' value, ... ')' -> list."""
        self.expect("(")
        out = []
        while True:
            c = self.peek()
            if c == ")":
                self.i += 1
                return out
            out.append(self.value())
            c = self.peek()
            if c == ",":
                self.i += 1
            elif c != ")":
                self.err("expected , or ) in arguments")

    def type_spec(self):
        """Typed container element spec after Array/Dictionary: '[' tokens ']' (nested brackets ok) -> text."""
        start = self.i
        depth = 0
        while self.i < self.n:
            c = self.s[self.i]
            if c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    self.i += 1
                    return self.s[start + 1:self.i - 1].strip()
            elif c == '"':
                self.string()
                continue
            self.i += 1
        self.err("unterminated type spec")

    def plain_bytes(self):
        """At "(": a list of only 0..255 -> bytes, past ")". A 1024x1024 picture inside a scene is 3 million of them, ~10 s
        one value() at a time. Anything else -> None, nothing read: args() handles it."""
        j = self.s.find(")", self.i)
        t = self.s[self.i + 1:j] if j > 0 else ""
        if not t or t.translate(_NO_DIGITS):
            return None
        try:
            b = bytes(map(int, t.split(",")))
        except ValueError:                            # empty item, > 255
            return None
        self.i = j + 1
        return b

    def named(self, name):
        if name == "true":
            return True
        if name == "false":
            return False
        if name in ("null", "nil"):
            return None
        if name == "inf":
            return math.inf
        if name == "inf_neg":
            return -math.inf
        if name == "nan":
            return math.nan
        if name in ("Array", "Dictionary"):
            etype = None
            if self.peek() == "[":
                etype = self.type_spec()
            if self.peek() != "(":
                self.err("expected ( after " + name)
            self.i += 1
            inner = self.array(etype) if self.peek() == "[" else (self.dict() if self.peek() == "{" else None)
            if inner is None:
                inner = GArray() if name == "Array" else GDict()
            self.expect(")")
            if isinstance(inner, GArray):
                inner.etype = etype
            return inner
        if name == "Object":
            self.expect("(")
            cls = self.ident()
            props = GDict()
            while True:
                c = self.peek()
                if c == ")":
                    self.i += 1
                    return Obj(cls, props)
                if c == ",":
                    self.i += 1
                    continue
                k = self.value()
                c = self.peek()
                if c in ":=":
                    self.i += 1
                else:
                    self.err("expected : in Object()")
                props.append((k, self.value()))
        if self.peek() != "(":
            self.err("unknown bare identifier %r" % name)
        if name in _BYTES:
            b = self.plain_bytes()
            if b is not None:
                return Packed("PB", b)
        a = self.args()
        if name in _TYPED:
            tag, cnt = _TYPED[name]
            flat = _flatten_nums(a)
            if flat is None:
                self.err("non-numeric %s" % name)
            if name == "Color" and len(flat) == 3:
                flat.append(1.0)
            if len(flat) != cnt:
                if name in ("Basis", "Transform", "Transform3D", "Transform2D") and len(flat) in (0,):
                    flat = [1, 0, 0, 1, 0, 0] if name == "Transform2D" else flat
                else:
                    self.err("%s needs %d numbers, got %d" % (name, cnt, len(flat)))
            if tag in _INT_TAGS:
                flat = [int(x) for x in flat]
            return Typed(tag, flat)
        if name in _PACKED:
            kind, comp = _PACKED[name]
            return _packed(self, kind, comp, a)
        if name in ("ExtResource", "SubResource"):
            if len(a) != 1:
                self.err(name + " takes one id")
            return ExtRef(a[0]) if name == "ExtResource" else SubRef(a[0])
        if name == "NodePath":
            return NPath(a[0] if a else "")
        if name == "StringName":
            return SName(a[0] if a else "")
        if name == "String":
            return a[0] if a else ""
        return Ctor(name, a)


def _flatten_nums(a):
    out = []
    for x in a:
        if isinstance(x, bool):
            out.append(int(x))
        elif isinstance(x, (int, float)):
            out.append(x)
        elif isinstance(x, Typed):
            out.extend(x.args)
        else:
            return None
    return out


def _packed(p, kind, comp, a):
    if kind == "PB":
        if len(a) == 1 and isinstance(a[0], str):
            try:
                return Packed("PB", base64.b64decode(a[0]))
            except ValueError:
                p.err("bad base64 in PackedByteArray")
        try:
            return Packed("PB", bytes(int(x) & 255 for x in a))
        except (TypeError, ValueError):
            p.err("bad PackedByteArray")
    if kind == "PS":
        return Packed("PS", [str(x) for x in a])
    if comp:
        flat = _flatten_nums(a)
        if flat is None:
            p.err("bad packed vector array")
        if kind == "PC" and a and all(isinstance(x, Typed) for x in a):
            flat = []
            for x in a:
                flat.extend(x.args if len(x.args) == 4 else list(x.args) + [1.0])
        return Packed(kind, flat)
    flat = _flatten_nums(a)
    if flat is None:
        p.err("bad packed array")
    if kind in ("PI", "PI64"):
        flat = [int(x) for x in flat]
    return Packed(kind, flat)


def parse_value(text):
    p = Parser(text)
    v = p.value()
    p.ws()
    if p.i != p.n:
        p.err("trailing text")
    return v
