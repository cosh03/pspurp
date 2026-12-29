"""Canvas shader compiler: Godot shading language (3.x + 4.x) -> a small register program that gdrt (runtime/c/shfx.c)
runs on the CPU over spans of pixels to bake textures, shapes and colour grades (runtime/NOTES.md "Canvas shaders").

compile_shader(code, major, include=None) -> (meta, blob); raises Unsupported(reason). render_meta(code) works for any shader.
Everything is scalarised: a value = (type, [register, ...]). Control flow is masked (a mask register holds 1 for the pixels
that take the branch) with a jump over a branch no pixel takes, so loops, early returns and discard all work.
Blob (little endian): "GSFX", u16 version, nreg, ninst, nuni (scalars), nsamp, nconst, 2 x u16 0;
nconst x (u16 reg, u16 0, f32); ninst x (u8 op, u8 touch, u16 d, a, b, c)."""
import math
import re
import struct


class Unsupported(Exception):
    pass


class U(int):
    """value of a uint constant: a uint register holds the 32 bits themselves, not a float"""


OPS = ("MOV SELM ADD SUB MUL DIV MOD MIN MAX POW ATAN2 STEP LT LE EQ NE OR NOT SEL FLOOR CEIL FRACT ROUND TRUNC ABS SIGN SQRT "
       "ISQRT SIN COS TAN ASIN ACOS ATAN EXP LOG EXP2 LOG2 SINH COSH TANH TEX TEXB SCR SCRB TSIZE JN JMP IDX "
       "F2U U2F U2I UADD USUB UMUL UDIV UMOD UAND UOR UXOR USHL USHR").split()
OP = {n: i for i, n in enumerate(OPS)}
# fixed registers (shfx.c R_*)
R_UV, R_VCOL, R_FRAG, R_SUV, R_TIME, R_TPS, R_SPS, R_ZERO, R_OUT, R_KILL, NFIXED = 0, 2, 6, 8, 10, 11, 13, 15, 16, 20, 21
# touch bits: what an executed instruction read (shfx.c T_*); the runtime classes the result by the ones that really ran
T_UV, T_VCOL, T_FRAG, T_SUV, T_TIME, T_TEX, T_SCR, T_APPROX = 1, 2, 4, 8, 16, 32, 64, 128
TOUCH = {0: T_UV, 1: T_UV, 2: T_VCOL, 3: T_VCOL, 4: T_VCOL, 5: T_VCOL, 6: T_FRAG, 7: T_FRAG, 8: T_SUV, 9: T_SUV, 10: T_TIME}
UOPS = {"+": "UADD", "-": "USUB", "*": "UMUL", "/": "UDIV", "%": "UMOD", "&": "UAND", "|": "UOR", "^": "UXOR", "<<": "USHL", ">>": "USHR"}
MAXREG, MAXINST = 4000, 20000
SCREEN, BASE = -2, -1      # sampler ids besides the uniform samplers' indices

TOK = re.compile(r"\s+|(?P<n>0[xX][0-9a-fA-F]+[uU]?|(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?[fFuU]?)|(?P<i>[A-Za-z_]\w*)|(?P<s>\"[^\"]*\")|"
                 r"(?P<o><<=|>>=|\+\+|--|&&|\|\||<<|>>|<=|>=|==|!=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|[-+*/%<>=!&|^~?:;,.(){}\[\]@#])")
SCALARS = {"float": 1, "int": 1, "bool": 1, "uint": 1}
VECS = {p + "vec%d" % n: (b, n) for p, b in (("", "float"), ("i", "int"), ("b", "bool"), ("u", "uint")) for n in (2, 3, 4)}
MATS = {"mat2": 2, "mat3": 3, "mat4": 4}
QUAL = {"lowp", "mediump", "highp", "flat", "smooth", "in", "const"}
FN1 = {"floor": "FLOOR", "ceil": "CEIL", "fract": "FRACT", "round": "ROUND", "roundEven": "ROUND", "trunc": "TRUNC", "abs": "ABS", "sign": "SIGN",
       "sqrt": "SQRT", "inversesqrt": "ISQRT", "sin": "SIN", "cos": "COS", "tan": "TAN", "asin": "ASIN", "acos": "ACOS", "exp": "EXP",
       "log": "LOG", "exp2": "EXP2", "log2": "LOG2", "sinh": "SINH", "cosh": "COSH", "tanh": "TANH"}
FN2 = {"mod": "MOD", "min": "MIN", "max": "MAX", "pow": "POW", "step": "STEP"}
BLENDS = {"blend_mix": 0, "blend_add": 1, "blend_sub": 2, "blend_mul": 3, "blend_premul_alpha": 4}


def strip_comments(code):
    return re.sub(r"//[^\n]*", " ", re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n") + " ", code, flags=re.S))


def render_meta(code):
    """{type, blend (PLAT_BLEND_*), unshaded, screen (reads the screen), vertex} without compiling"""
    c = strip_comments(code)
    m = re.search(r"\bshader_type\s+(\w+)", c)
    modes = set(re.findall(r"\w+", " ".join(re.findall(r"\brender_mode\s+([^;]*);", c))))
    return {"type": m.group(1) if m else None, "blend": next((v for k, v in BLENDS.items() if k in modes), 0),
            "unshaded": "unshaded" in modes, "screen": bool(re.search(r"\bSCREEN_TEXTURE\b|hint_screen_texture", c))}


def preprocess(code, include, depth=0):
    """#include, #define (with arguments), #undef, #ifdef/#ifndef/#if 0|1|defined(X)/#else/#endif"""
    if depth > 8:
        raise Unsupported("#include nesting")
    out, defs, cond = [], {}, []
    text = strip_comments(code).replace("\\\n", " ")

    def expand(line, d=0):
        if d > 16 or not defs:
            return line

        def rep(m):
            n = m.group(0)
            return defs[n][1] if n in defs and defs[n][0] is None else n
        new = re.sub(r"[A-Za-z_]\w*", rep, line)
        for n, (args, body) in defs.items():
            if args is None:
                continue
            m = re.search(r"\b%s\s*\(" % re.escape(n), new)
            if m:
                i, lv, cur, parts = m.end(), 1, "", []
                while i < len(new) and lv:
                    ch = new[i]
                    lv += (ch == "(") - (ch == ")")
                    if lv == 1 and ch == ",":
                        parts.append(cur)
                        cur = ""
                    elif lv:
                        cur += ch
                    i += 1
                if lv:
                    raise Unsupported("macro %s over several lines" % n)
                sub = dict(zip(args, parts + [cur]))
                new = new[:m.start()] + re.sub(r"[A-Za-z_]\w*", lambda q: sub.get(q.group(0), q.group(0)), body) + new[i:]
        return new if new == line else expand(new, d + 1)

    def run(txt, dep):
        for line in txt.split("\n"):
            m = re.match(r"\s*#\s*(\w+)\s*(.*)", line)
            on = all(cond)
            if not m:
                out.append(expand(line) if on else "")
                continue
            k, a = m.group(1), m.group(2).strip()
            if k in ("ifdef", "ifndef"):
                cond.append((a.split()[0] in defs) == (k == "ifdef"))
            elif k == "if":
                d = re.fullmatch(r"(!?)\s*defined\s*\(?\s*(\w+)\s*\)?", a)
                if d:
                    cond.append((d.group(2) in defs) != bool(d.group(1)))
                elif re.fullmatch(r"\d+", expand(a).strip()):
                    cond.append(int(expand(a)) != 0)
                else:
                    raise Unsupported("#if " + a[:40])
            elif k == "else" and cond:
                cond[-1] = not cond[-1]
            elif k == "endif" and cond:
                cond.pop()
            elif not on or k in ("pragma", "error"):
                pass
            elif k == "define":
                d = re.match(r"(\w+)(\(([^)]*)\))?\s*(.*)", a)
                defs[d.group(1)] = ([x.strip() for x in d.group(3).split(",")] if d.group(2) else None, d.group(4))
            elif k == "undef":
                defs.pop(a, None)
            elif k == "include":
                inc = include(a.strip("\"<> ")) if include else None
                if inc is None or dep > 8:
                    raise Unsupported("#include " + a[:60])
                run(strip_comments(inc).replace("\\\n", " "), dep + 1)
            else:
                raise Unsupported("#" + k)
    run(text, depth)
    return "\n".join(out)


def tokens(src):
    out, i = [], 0
    while i < len(src):
        m = TOK.match(src, i)
        if not m:
            raise Unsupported("character %r" % src[i])
        if m.lastgroup:
            out.append((m.lastgroup, m.group(0)))
        i = m.end()
    out.append(("e", ""))
    return out


class Parser:
    """-> uniforms, consts, varyings, functions {name: [(ret, params, body)]}; expressions are tuples"""
    LEVELS = [("||",), ("&&",), ("|",), ("^",), ("&",), ("==", "!="), ("<", ">", "<=", ">="), ("<<", ">>"), ("+", "-"), ("*", "/", "%")]

    def __init__(self, src):
        self.t, self.i = tokens(src), 0
        self.uniforms, self.consts, self.varyings, self.funcs = [], [], [], {}
        self.unit()

    def pk(self, k=0):
        return self.t[min(self.i + k, len(self.t) - 1)][1]

    def nx(self):
        v = self.t[self.i]
        self.i += 1
        return v[1]

    def ac(self, v):
        if self.pk() == v and self.t[self.i][0] != "s":
            self.i += 1
            return True
        return False

    def ex(self, v):
        if not self.ac(v):
            raise Unsupported("syntax: expected %r, found %r" % (v, self.pk()))

    def is_type(self, s):
        return s in SCALARS or s in VECS or s in MATS or s == "void" or s.startswith("sampler")

    def typ(self):
        while self.pk() in QUAL:
            self.nx()
        t = self.nx()
        if not self.is_type(t):
            raise Unsupported("type %s" % t)
        return t

    def arr(self, t):
        """[N] after a type or a name"""
        if self.ac("["):
            if self.ac("]"):
                return ("arr", t, None)
            n = self.expr()
            self.ex("]")
            return ("arr", t, n)
        return t

    def unit(self):
        while self.pk():
            w = self.nx()
            if w in ("shader_type", "render_mode", "group_uniforms", "stencil_mode"):
                while self.nx() != ";":
                    pass
            elif w in ("uniform", "global", "instance"):
                if w != "uniform":
                    self.ex("uniform")
                t = self.arr(self.typ())
                n = self.nx()
                t = self.arr(t)
                hints, lv = [], 0
                if self.ac(":"):
                    while not (lv == 0 and self.pk() in ("=", ";")):
                        h = self.nx()
                        lv += (h == "(") - (h == ")")
                        hints.append(h)
                d = self.expr() if self.ac("=") else None
                self.ex(";")
                self.uniforms.append((n, t, hints, d, w))
            elif w == "varying":
                t = self.arr(self.typ())
                n = self.nx()
                t = self.arr(t)
                self.ex(";")
                self.varyings.append((n, t))
            elif w == "const":
                self.i -= 1
                self.consts.append(self.decl())
            elif w == "struct":
                raise Unsupported("struct")
            elif w == ";":
                pass
            else:
                self.i -= 1
                t, n = self.arr(self.typ()), self.nx()
                self.ex("(")
                ps = []
                while not self.ac(")"):
                    q = "in"
                    while self.pk() in ("in", "out", "inout", "const", "lowp", "mediump", "highp"):
                        k = self.nx()
                        q = k if k in ("out", "inout") else q
                    if self.ac("void"):
                        continue
                    pt = self.arr(self.typ())
                    pn = self.nx()
                    ps.append((q, self.arr(pt), pn))
                    self.ac(",")
                self.funcs.setdefault(n, []).append((t, ps, self.block()))

    def decl(self):
        t = self.arr(self.typ())
        vs = []
        while True:
            n = self.nx()
            vt = self.arr(t)
            vs.append((n, vt, self.init() if self.ac("=") else None))
            if not self.ac(","):
                break
        self.ex(";")
        return ("decl", vs)

    def init(self):
        if self.ac("{"):
            a = []
            while not self.ac("}"):
                a.append(self.expr())
                self.ac(",")
            return ("alist", a)
        return self.expr()

    def block(self):
        self.ex("{")
        b = []
        while not self.ac("}"):
            if not self.pk():
                raise Unsupported("syntax: missing }")
            b.append(self.stmt())
        return ("block", b)

    def stmt(self):
        w = self.pk()
        if w == "{":
            return self.block()
        if self.ac(";"):
            return ("block", [])
        if self.ac("if"):
            self.ex("(")
            c = self.expr()
            self.ex(")")
            a = self.stmt()
            return ("if", c, a, self.stmt() if self.ac("else") else None)
        if self.ac("for"):
            self.ex("(")
            i = None if self.ac(";") else self.simple()
            c = None if self.pk() == ";" else self.expr()
            self.ex(";")
            s = None if self.pk() == ")" else ("expr", self.expr())
            self.ex(")")
            return ("for", i, c, s, self.stmt())
        if self.ac("while"):
            self.ex("(")
            c = self.expr()
            self.ex(")")
            return ("for", None, c, None, self.stmt())
        if self.ac("do"):
            b = self.stmt()
            self.ex("while")
            self.ex("(")
            c = self.expr()
            self.ex(")")
            self.ex(";")
            return ("do", b, c)
        if self.ac("switch"):
            self.ex("(")
            e = self.expr()
            self.ex(")")
            self.ex("{")
            cases = []
            while not self.ac("}"):
                if self.ac("case"):
                    cases.append((self.expr(), []))
                    self.ex(":")
                elif self.ac("default"):
                    cases.append((None, []))
                    self.ex(":")
                else:
                    cases[-1][1].append(self.stmt())
            return ("switch", e, cases)
        if self.ac("return"):
            e = None if self.pk() == ";" else self.expr()
            self.ex(";")
            return ("return", e)
        for k in ("discard", "break", "continue"):
            if self.ac(k):
                self.ex(";")
                return (k,)
        return self.simple()

    def simple(self):
        if self.pk() in QUAL or (self.is_type(self.pk()) and self.t[self.i + 1][0] == "i") or \
                (self.is_type(self.pk()) and self.pk(1) == "[" and self.pk(3) == "]" and self.t[self.i + 4][0] == "i"):
            return self.decl()
        e = self.expr()
        self.ex(";")
        return ("expr", e)

    def expr(self):
        a = self.tern()
        o = self.pk()
        if o in ("=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=") and self.t[self.i][0] == "o":
            self.nx()
            b = self.init()
            return ("set", a, b if o == "=" else ("bin", o[:-1], a, b))
        return a

    def tern(self):
        c = self.bins(0)
        if self.ac("?"):
            a = self.expr()
            self.ex(":")
            return ("?", c, a, self.expr())
        return c

    def bins(self, l):
        if l == len(self.LEVELS):
            return self.unary()
        a = self.bins(l + 1)
        while self.pk() in self.LEVELS[l] and self.t[self.i][0] == "o":
            o = self.nx()
            a = ("bin", o, a, self.bins(l + 1))
        return a

    def unary(self):
        for o in ("-", "+", "!", "~"):
            if self.ac(o):
                e = self.unary()
                if o == "~":
                    return ("bin", "^", e, ("num", 0xFFFFFFFF, "uint"))
                return e if o == "+" else ("neg" if o == "-" else "not", e)
        for o in ("++", "--"):
            if self.ac(o):
                e = self.unary()
                return ("set", e, ("bin", o[0], e, ("num", 1.0, "int")))
        return self.post(self.prim())

    def post(self, e):
        while True:
            if self.ac("."):
                n = self.nx()
                if self.ac("("):
                    self.ex(")")
                    if n != "length":
                        raise Unsupported("method ." + n)
                    e = ("len", e)
                else:
                    e = ("sw", e, n)
            elif self.ac("["):
                i = self.expr()
                self.ex("]")
                e = ("ix", e, i)
            elif self.pk() in ("++", "--"):
                o = self.nx()
                e = ("set", e, ("bin", o[0], e, ("num", 1.0, "int")))    # value (new instead of old) is only used as a statement
            else:
                return e

    def prim(self):
        k, v = self.t[self.i]
        if v == "(" and k == "o":
            self.nx()
            e = self.expr()
            self.ex(")")
            return e
        self.nx()
        if k == "n":
            if v[-1] in "uU":
                return ("num", int(v[:-1], 0 if v[:2] in ("0x", "0X") else 10) & 0xFFFFFFFF, "uint")
            if v[:2] in ("0x", "0X"):
                return ("num", float(int(v, 16)), "int")
            f = v.rstrip("fF")
            return ("num", float(f), "int" if f.isdigit() and f == v else "float")
        if k != "i":
            raise Unsupported("syntax: %r" % v)
        if v in ("true", "false"):
            return ("num", float(v == "true"), "bool")
        t = v
        if self.is_type(v) and self.pk() == "[":
            t = self.arr(v)
        if self.ac("("):
            a = []
            while not self.ac(")"):
                a.append(self.expr())
                self.ac(",")
            return ("call", t, a)
        if isinstance(t, tuple) and self.pk() == "{":
            return self.init()
        return ("id", v)


def width(t):
    if isinstance(t, tuple):
        return width(t[1]) * t[2]
    return 1 if t in SCALARS else VECS[t][1] if t in VECS else MATS[t] ** 2 if t in MATS else 0


def base(t):
    return t if t in SCALARS else VECS[t][0] if t in VECS else "float"


def vec(b, n):
    return b if n == 1 else {"float": "", "int": "i", "bool": "b", "uint": "u"}[b] + "vec%d" % n


FOLD = {"ADD": lambda a, b: a + b, "SUB": lambda a, b: a - b, "MUL": lambda a, b: a * b, "DIV": lambda a, b: a / b if b else 0.0,
        "MOD": lambda a, b: a - b * math.floor(a / b) if b else 0.0, "MIN": min, "MAX": max, "LT": lambda a, b: float(a < b),
        "LE": lambda a, b: float(a <= b), "EQ": lambda a, b: float(a == b), "NE": lambda a, b: float(a != b),
        "NOT": lambda a: float(not a), "OR": lambda a, b: float(bool(a or b)), "FLOOR": math.floor, "CEIL": math.ceil, "TRUNC": math.trunc, "ABS": abs}


class Gen:
    def __init__(self, p, major):
        self.p, self.major = p, major
        self.code, self.cregs, self.cval = [], {}, {}       # instructions; constant value -> negative id; id -> value
        self.top = self.maxreg = 0                           # bump allocator above the fixed + uniform registers
        self.samplers, self.unis, self.scopes = [], [], []
        self.masks, self.fn, self.loops, self.depth = [], [], [], 0
        self.flags = set()
        self.vin, self.vend = None, 0                        # registers of VERTEX and its change, end of vertex()'s code

    # ---- registers
    def new(self, n):
        r = self.top
        self.top += n
        self.maxreg = max(self.maxreg, self.top)
        if self.top > MAXREG:
            raise Unsupported("too many registers")
        return list(range(r, r + n))

    def const(self, v):
        v = v if isinstance(v, U) else float(v)
        k = ("u", v) if isinstance(v, U) else struct.pack("<d", v)
        if k not in self.cregs:
            self.cregs[k] = -1 - len(self.cregs)
            self.cval[self.cregs[k]] = v
        return self.cregs[k]

    def op(self, o, a, b=None, c=None, d=None):
        """one scalar instruction; all-constant operands are folded"""
        av = [self.cval.get(x) for x in (a, b, c) if x is not None]
        if d is None and o in FOLD and None not in av:
            return self.const(FOLD[o](*av))
        if d is None:
            if o == "MUL" and 1.0 in av:
                return a if self.cval.get(b) == 1.0 else b
            if o in ("ADD", "SUB") and self.cval.get(b) == 0.0:
                return a
            if o == "SEL" and c in self.cval:
                return a if self.cval[c] else b
            d = self.new(1)[0]
        z = R_ZERO
        self.code.append([o, d, z if a is None else a, z if b is None else b, z if c is None else c, 0])
        if len(self.code) > MAXINST:
            raise Unsupported("shader too long")
        return d

    # ---- masks: self.masks[-1] = register holding the active pixels, None = all
    def mask(self):
        return self.masks[-1]

    def mand(self, m, c):
        return c if m is None else self.op("MUL", m, c)

    def move(self, dst, src, m="cur"):
        m = self.mask() if m == "cur" else m
        if len(dst) != len(src):
            raise Unsupported("assignment size")
        if set(dst) & set(src) and dst != src:          # v.xy = v.yx
            t = self.new(len(src))
            for d, s in zip(t, src):
                self.op("MOV", s, d=d)
            src = t
        for d, s in zip(dst, src):
            if d == s:
                continue
            if m is None:
                self.op("MOV", s, d=d)
            else:
                self.op("SELM", s, m, d=d)

    def kill(self, masks, m):
        """pixels of m leave these (materialised) masks"""
        n = self.op("NOT", m) if m is not None else self.const(0)
        for r in dict.fromkeys(masks):
            if r is not None:
                self.op("MUL", r, n, d=r)

    # ---- values
    def conv(self, v, b):
        """scalar base conversion of all components"""
        t, r = v
        f = base(t)
        if f == b:
            return r
        if f == "uint":
            if b == "bool":
                return [self.op("NE", self.op("U2F", x), self.const(0)) for x in r]
            return [self.const(float(self.cval[x])) if x in self.cval else self.op("U2F" if b == "float" else "U2I", x) for x in r]
        if b == "uint":
            return [self.const(U(int(self.cval[x]) & 0xFFFFFFFF)) if x in self.cval else self.op("F2U", x) for x in r]
        if b == "float" or f == "bool":
            return r
        if b == "bool":
            return [self.op("NE", x, self.const(0)) for x in r]
        return [self.op("TRUNC", x) for x in r]

    def lookup(self, n):
        for s in reversed(self.scopes):
            if n in s:
                return s[n]
        return None

    BUILTIN = {"UV": ("vec2", R_UV), "FRAGCOORD": ("vec2", R_FRAG), "SCREEN_UV": ("vec2", R_SUV), "TIME": ("float", R_TIME),
               "TEXTURE_PIXEL_SIZE": ("vec2", R_TPS), "SCREEN_PIXEL_SIZE": ("vec2", R_SPS)}

    def ident(self, n):
        v = self.lookup(n)
        if v:
            return v
        if n in self.BUILTIN:
            t, r = self.BUILTIN[n]
            if n == "FRAGCOORD":
                return "vec4", [r, r + 1, self.const(0), self.const(1)]
            return t, list(range(r, r + width(t)))
        if n in ("INSTANCE_ID", "VERTEX_ID"):
            return "int", [self.const(0)]
        if n in ("PI", "TAU", "E"):
            return "float", [self.const({"PI": math.pi, "TAU": math.tau, "E": math.e}[n])]
        if n == "TEXTURE":
            return "sampler2D", [BASE]
        if n == "SCREEN_TEXTURE":
            self.flags.add("screen")
            return "sampler2D", [SCREEN]
        if n in ("MODEL_MATRIX", "WORLD_MATRIX", "CANVAS_MATRIX", "SCREEN_MATRIX", "PROJECTION_MATRIX", "EXTRA_MATRIX"):
            self.flags.add(n + " taken as identity")
            return "mat4", [self.const(1.0 if i % 5 == 0 else 0.0) for i in range(16)]
        if n == "VERTEX":                                    # the pixel's place in the picture (local position without the offset)
            self.flags.add("VERTEX without the item's offset")
            return "vec2", [self.op("DIV", R_UV, R_TPS), self.op("DIV", R_UV + 1, R_TPS + 1)]
        if n in ("AT_LIGHT_PASS",):
            return "bool", [self.const(0)]
        raise Unsupported("name %s" % n)

    def lval(self, e):
        """registers an assignment writes"""
        k = e[0]
        if k == "id":
            v = self.lookup(e[1])
            if not v:
                raise Unsupported("assignment to %s" % e[1])
            return v
        if k == "sw":
            t, r = self.lval(e[1])
            ix = self.swz(t, e[2])
            return vec(base(t), len(ix)), [r[i] for i in ix]
        if k == "ix":
            t, r = self.lval(e[1])
            i = self.expr(e[2])[1][0]
            if i not in self.cval:
                raise Unsupported("write to a computed index")
            return self.elem(t, r, int(self.cval[i]))
        raise Unsupported("assignment target")

    @staticmethod
    def swz(t, n):
        if t in MATS or isinstance(t, tuple):
            raise Unsupported("swizzle")
        w, out = width(t), []
        for s in ("xyzw", "rgba", "stpq"):
            if all(c in s for c in n):
                out = [s.index(c) for c in n]
                break
        if not out or max(out) >= w or len(out) > 4:
            raise Unsupported("swizzle .%s" % n)
        return out

    @staticmethod
    def elem(t, r, i):
        if isinstance(t, tuple):
            w, et = width(t[1]), t[1]
        elif t in MATS:
            w, et = MATS[t], "vec%d" % MATS[t]
        else:
            w, et = 1, base(t)
        if i < 0 or (i + 1) * w > len(r):
            raise Unsupported("index out of range")
        return et, r[i * w:(i + 1) * w]

    def expr(self, e):
        k = e[0]
        if k == "num":
            return e[2], [self.const(U(e[1]) if e[2] == "uint" else e[1])]
        if k == "id":
            return self.ident(e[1])
        if k == "sw":
            t, r = self.expr(e[1])
            ix = self.swz(t, e[2])
            return vec(base(t), len(ix)), [r[i] for i in ix]
        if k == "len":
            t, _ = self.expr(e[1])
            return "int", [self.const(t[2] if isinstance(t, tuple) else width(t))]
        if k == "neg":
            t, r = self.expr(e[1])
            if base(t) == "uint":
                return t, [self.op("USUB", self.const(U(0)), x) for x in r]
            return t, [self.op("SUB", self.const(0), x) for x in r]
        if k == "not":
            t, r = self.expr(e[1])
            return "bool", [self.op("NOT", r[0])]
        if k == "?":
            c = self.expr(e[1])[1][0]
            if c in self.cval:
                return self.expr(e[2] if self.cval[c] else e[3])
            (ta, a), (_, b) = self.expr(e[2]), self.expr(e[3])
            if len(a) != len(b):
                raise Unsupported("?: types")
            return ta, [self.op("SEL", x, y, c) for x, y in zip(a, b)]
        if k == "set":
            t, dst = self.lval(e[1])
            v = self.alist(e[2], t) if e[2][0] == "alist" else self.expr(e[2])
            r = self.conv(v, base(t)) if not isinstance(t, tuple) else v[1]
            if len(r) == 1 and len(dst) > 1:
                r = r * len(dst)
            self.move(dst, r)
            return t, dst
        if k == "ix":
            return self.index(e)
        if k == "bin":
            return self.binary(e[1], self.expr(e[2]), self.expr(e[3]))
        if k == "call":
            return self.call(e[1], e[2])
        if k == "alist":
            return self.alist(e, None)
        raise Unsupported("expression")

    def alist(self, e, t):
        vs = [self.expr(x) for x in e[1]]
        et = t[1] if isinstance(t, tuple) else vs[0][0]
        return ("arr", et, len(vs)), [x for v in vs for x in v[1]]

    def index(self, e):
        t, r = self.expr(e[1])
        i = self.expr(e[2])[1][0]
        if i in self.cval:
            return self.elem(t, r, int(self.cval[i]))
        et, first = self.elem(t, r, 0)
        w = len(first)
        blk = r                                              # IDX reads element i of n registers in a row
        if any(x in self.cval for x in r) or r != list(range(r[0], r[0] + len(r))):
            blk = self.new(len(r))
            for d, s in zip(blk, r):
                self.op("MOV", s, d=d)
        out = self.new(w)
        for q in range(w):
            self.code.append(["IDX", out[q], blk[q], i, len(r) // w | w << 10, 0])
        return et, out

    def binary(self, o, a, b):
        (ta, ra), (tb, rb) = a, b
        if o == "*" and (ta in MATS or tb in MATS):
            return self.matmul(ta, ra, tb, rb)
        if o in ("&&", "||"):
            return "bool", [self.op("MUL" if o == "&&" else "OR", ra[0], rb[0])]
        n = max(len(ra), len(rb))
        if min(len(ra), len(rb)) not in (1, n):
            raise Unsupported("operand sizes")
        xa, xb = ra * n if len(ra) == 1 else ra, rb * n if len(rb) == 1 else rb
        if "uint" in (base(ta), base(tb)) or o in ("&", "|", "^", "<<", ">>"):
            wide = ta if len(ra) >= len(rb) else tb
            uns = "uint" in (base(ta), base(tb))
            if o in ("<", ">", "<=", ">="):                  # as floats: exact to 24 bits
                return self.binary(o, ("float", self.conv((ta, ra), "float")), ("float", self.conv((tb, rb), "float")))
            if not uns and o == ">>":                        # signed shift
                return wide, [self.op("FLOOR", self.op("DIV", x, self.op("EXP2", y))) for x, y in zip(xa, xb)]
            xa, xb = self.conv((ta, xa), "uint"), self.conv((tb, xb), "uint")
            if o in ("==", "!="):
                r = [self.op("U2F", self.op("UXOR", x, y)) for x, y in zip(xa, xb)]
                v = r[0]
                for x in r[1:]:
                    v = self.op("ADD", v, x)
                return "bool", [self.op("EQ" if o == "==" else "NE", v, self.const(0))]
            r = [self.op(UOPS[o], x, y) for x, y in zip(xa, xb)]
            return (vec("uint", n), r) if uns else (wide, [self.op("U2I", x) for x in r])
        if o in ("==", "!="):
            r = [self.op("EQ", x, y) for x, y in zip(xa, xb)]
            v = r[0]
            for x in r[1:]:
                v = self.op("MUL", v, x)
            return "bool", [v if o == "==" else self.op("NOT", v)]
        if o in ("<", ">", "<=", ">="):
            x, y = (xa[0], xb[0]) if o[0] == "<" else (xb[0], xa[0])
            return "bool", [self.op("LT" if len(o) == 1 else "LE", x, y)]
        wide = ta if len(ra) >= len(rb) else tb
        ints = base(ta) in ("int", "uint") and base(tb) in ("int", "uint")
        r = [self.op({"+": "ADD", "-": "SUB", "*": "MUL", "/": "DIV", "%": "MOD"}[o], x, y) for x, y in zip(xa, xb)]
        if ints and o == "/":
            r = [self.op("TRUNC", x) for x in r]
        return (wide if ints or wide in MATS else vec("float", n)), r

    def dotr(self, a, b):
        v = self.op("MUL", a[0], b[0])
        for x, y in zip(a[1:], b[1:]):
            v = self.op("ADD", v, self.op("MUL", x, y))
        return v

    def matmul(self, ta, a, tb, b):
        if ta in MATS and tb in MATS:
            n = MATS[ta]
            if tb != ta:
                raise Unsupported("matrix sizes")
            return ta, [self.dotr(a[i::n], b[c * n:c * n + n]) for c in range(n) for i in range(n)]
        if ta in MATS and len(b) == MATS[ta]:
            n = MATS[ta]
            return "vec%d" % n, [self.dotr(a[i::n], b) for i in range(n)]
        if tb in MATS and len(a) == MATS[tb]:
            n = MATS[tb]
            return "vec%d" % n, [self.dotr(a, b[c * n:c * n + n]) for c in range(n)]
        s, m, t = (a, b, tb) if len(a) == 1 else (b, a, ta)
        if len(s) != 1:
            raise Unsupported("matrix product")
        return t, [self.op("MUL", x, s[0]) for x in m]

    def sample(self, s, uv):
        """texture(s, uv) -> vec4"""
        s = s[1][0]
        d = self.new(4)
        plain = uv[1][:2] == [R_UV, R_UV + 1]
        if s == SCREEN:
            o = "SCRB" if uv[1][:2] == [R_SUV, R_SUV + 1] else "SCR"
        elif s == BASE:
            o = "TEXB" if plain else "TEX"
        else:
            o = "TEX"
        self.code.append([o, d[0], uv[1][0], uv[1][1], s if s >= 0 else 0xFFFF, 0])
        return "vec4", d

    def call(self, n, args):
        if isinstance(n, tuple):                             # float[](...), vec2[8](...)
            return self.alist(("alist", args), (0, n[1]))
        if n in self.p.funcs:
            return self.user(n, args)
        A = [self.expr(x) for x in args]
        rs = [a[1] for a in A]
        if n in SCALARS:
            return n, [self.conv(A[0], n)[0]]
        if n in VECS:
            b, w = VECS[n]
            r = [x for a in A for x in self.conv(a, b)]
            r = r * w if len(r) == 1 else r[:w]
            if len(r) != w:
                raise Unsupported("%s arguments" % n)
            return n, r
        if n in MATS:
            w = MATS[n]
            if len(A) == 1 and len(rs[0]) == 1:
                return n, [rs[0][0] if i % (w + 1) == 0 else self.const(0) for i in range(w * w)]
            if len(A) == 1 and A[0][0] in MATS:
                q = MATS[A[0][0]]
                return n, [rs[0][c * q + i] if c < q and i < q else self.const(float(c == i)) for c in range(w) for i in range(w)]
            r = [x for a in rs for x in a]
            if len(r) != w * w:
                raise Unsupported("%s arguments" % n)
            return n, r
        if n in ("texture", "textureLod", "texelFetch", "textureGrad"):
            if not str(A[0][0]).startswith("sampler2D"):
                raise Unsupported("%s of %s" % (n, A[0][0]))
            uv = A[1]
            if n == "texelFetch":
                sz = self.tsize(rs[0][0])
                uv = "vec2", [self.op("DIV", self.op("ADD", rs[1][q], self.const(0.5)), sz[q]) for q in (0, 1)]
            elif n == "textureGrad" or len(rs) > 2 and any(self.cval.get(r) != 0 for r in rs[2]):
                self.flags.add("mipmap levels (%s) not blurred" % n)   # (a picture without mipmaps: nothing missing)
            return self.sample(A[0], uv)
        if n == "textureSize":
            return "ivec2", self.tsize(rs[0][0])
        if n in FN1:
            return A[0][0], [self.op(FN1[n], x) for x in rs[0]]
        w = max(len(r) for r in rs) if rs else 0
        X = [r * w if len(r) == 1 else r for r in rs]
        t = next((a[0] for a in A if len(a[1]) == w), "float")
        t = t if base(t) in ("float", "int") else vec("float", w)
        if n in FN2:
            return t, [self.op(FN2[n], x, y) for x, y in zip(*X)]
        if n == "atan":
            return t, [self.op("ATAN2", x, y) for x, y in zip(*X)] if len(A) == 2 else [self.op("ATAN", x) for x in rs[0]]
        if n == "clamp":
            return t, [self.op("MIN", self.op("MAX", x, a), b) for x, a, b in zip(*X)]
        if n == "mix":
            if base(A[2][0]) == "bool":
                return t, [self.op("SEL", b, a, k) for a, b, k in zip(*X)]
            return t, [self.op("ADD", a, self.op("MUL", self.op("SUB", b, a), k)) for a, b, k in zip(*X)]
        if n == "smoothstep":
            out = []
            for a, b, x in zip(*X):
                q = self.op("DIV", self.op("SUB", x, a), self.op("SUB", b, a))
                q = self.op("MIN", self.op("MAX", q, self.const(0)), self.const(1))
                out.append(self.op("MUL", self.op("MUL", q, q), self.op("SUB", self.const(3), self.op("MUL", self.const(2), q))))
            return t, out
        if n == "dot":
            return "float", [self.dotr(*X)]
        if n == "length":
            return "float", [self.op("SQRT", self.dotr(rs[0], rs[0]))]
        if n == "distance":
            d = [self.op("SUB", x, y) for x, y in zip(*X)]
            return "float", [self.op("SQRT", self.dotr(d, d))]
        if n == "normalize":
            q = self.op("ISQRT", self.dotr(rs[0], rs[0]))
            return A[0][0], [self.op("MUL", x, q) for x in rs[0]]
        if n == "cross":
            a, b = rs
            return "vec3", [self.op("SUB", self.op("MUL", a[i], b[j]), self.op("MUL", a[j], b[i])) for i, j in ((1, 2), (2, 0), (0, 1))]
        if n == "reflect":
            k = self.op("MUL", self.const(2), self.dotr(*X))
            return t, [self.op("SUB", i, self.op("MUL", k, m)) for i, m in zip(*X)]
        if n in ("radians", "degrees"):
            return t, [self.op("MUL", x, self.const(math.pi / 180 if n == "radians" else 180 / math.pi)) for x in rs[0]]
        if n in ("lessThan", "greaterThan", "lessThanEqual", "greaterThanEqual", "equal", "notEqual"):
            o = "EQ" if n == "equal" else "NE" if n == "notEqual" else "LE" if n.endswith("Equal") else "LT"
            return vec("bool", w), [self.op(o, y, x) if n.startswith("greater") else self.op(o, x, y) for x, y in zip(*X)]
        if n in ("any", "all"):
            v = rs[0][0]
            for x in rs[0][1:]:
                v = self.op("OR" if n == "any" else "MUL", v, x)
            return "bool", [v]
        if n == "not":
            return A[0][0], [self.op("NOT", x) for x in rs[0]]
        if n in ("fwidth", "dFdx", "dFdy", "dFdxCoarse", "dFdyCoarse", "dFdxFine", "dFdyFine", "fwidthCoarse", "fwidthFine"):
            self.flags.add("%s() is 0" % n)                  # edge softening: hard edges
            return t, [self.const(0)] * w
        if n == "fma":
            return t, [self.op("ADD", self.op("MUL", a, b), c) for a, b, c in zip(*X)]
        raise Unsupported("function %s()" % n)

    def tsize(self, s):
        d = self.new(2)
        self.code.append(["TSIZE", d[0], R_ZERO, R_ZERO, s if s >= 0 else (0xFFFF if s == BASE else 0xFFFE), 0])
        return d

    def user(self, n, args):
        if self.depth > 12:
            raise Unsupported("recursion")
        cand = [f for f in self.p.funcs[n] if len(f[1]) == len(args)]
        if not cand:
            raise Unsupported("call of %s" % n)
        ret, ps, body = cand[0]
        if len(cand) > 1:
            m = self.top
            ts = [self.expr(a)[0] for a in args]
            self.top = m
            ret, ps, body = next((f for f in cand if [p[1] for p in f[1]] == ts), cand[0])
        rr = self.new(width(ret)) if ret != "void" else []
        scope, outs = {}, []
        for (q, t, pn), a in zip(ps, args):
            if t not in SCALARS and str(t).startswith("sampler"):
                scope[pn] = self.expr(a)
                continue
            if isinstance(t, tuple) and not isinstance(t[2], int):
                t = ("arr", t[1], int(self.cval[self.expr(t[2])[1][0]]))
            r = self.new(width(t))
            if q != "out":
                v = self.expr(a)
                self.move(r, self.conv(v, base(t)) if not isinstance(t, tuple) else v[1], None)
            if q != "in":
                outs.append((a, t, r))
            scope[pn] = (t, r)
        saved, self.scopes = self.scopes, [self.scopes[0], scope]
        outer = self.mask()
        early = self.has(body, "return", True)
        m = outer
        if early:                                            # a mask of the pixels that have not returned
            m = self.new(1)[0]
            self.op("MOV", self.const(1) if outer is None else outer, d=m)
        self.masks.append(m)
        self.fn.append((len(self.masks) - 1, rr, ret))
        self.depth += 1
        loops, self.loops = self.loops, []
        self.stmt(body, tail=not early)
        self.loops = loops
        self.depth -= 1
        self.fn.pop()
        self.masks.pop()
        self.scopes = saved
        for a, t, r in outs:
            self.move(self.lval(a)[1], r)
        return ret, rr

    def has(self, s, k, inner=False):
        """statement s contains a k ("return": one that is not the function's last statement when inner)"""
        if s is None:
            return False
        if s[0] == "block":
            b = s[1]
            if inner and b and b[-1][0] == "return":
                b = b[:-1]
            return any(self.has(x, k) for x in b)
        if s[0] == k:
            return True
        if s[0] == "if":
            return self.has(s[2], k) or self.has(s[3], k)
        if s[0] == "for":
            return self.has(s[4], k)
        if s[0] == "do":
            return self.has(s[1], k)
        if s[0] == "switch":
            return any(self.has(x, k) for _, b in s[2] for x in b)
        return False

    # ---- statements
    def stmt(self, s, tail=False):
        k = s[0]
        if k == "block":
            m = self.top
            self.scopes.append({})
            for i, x in enumerate(s[1]):
                self.stmt(x, tail and i == len(s[1]) - 1)
            self.scopes.pop()
            self.top = m
        elif k == "decl":
            for n, t, e in s[1]:
                if isinstance(t, tuple):
                    if t[2] is None:
                        v = self.alist(e, t) if e and e[0] == "alist" else self.expr(e)
                        t = ("arr", t[1], len(v[1]) // width(t[1]))
                    else:
                        t = ("arr", t[1], int(self.cval[self.expr(t[2])[1][0]]))
                if e == ("id", "UV") and t == "vec2" and n not in self.assigned:
                    self.scopes[-1][n] = ("vec2", [R_UV, R_UV + 1])     # a plain alias: texture(TEXTURE, uv) stays a point sample
                    continue
                r = self.new(width(t))
                m = self.top
                if e:
                    v = self.alist(e, t) if e[0] == "alist" else self.expr(e)
                    src = self.conv(v, base(t)) if not isinstance(t, tuple) else v[1]
                    if all(x in self.cval for x in src) and n not in self.assigned:
                        self.scopes[-1][n] = (t, src)        # never written again: stays a constant
                        self.top = m
                        continue
                    self.move(r, src, None)
                self.scopes[-1][n] = (t, r)
                self.top = m
        elif k == "expr":
            m = self.top
            self.expr(s[1])
            self.top = m
        elif k == "if":
            self.branch(s)
        elif k in ("for", "do"):
            self.loop(s)
        elif k == "switch":
            self.switch(s)
        elif k == "return":
            m = self.top
            lv, rr, rt = self.fn[-1]
            if s[1] is not None:
                self.move(rr, self.conv(self.expr(s[1]), base(rt)))
            if not tail and self.masks[lv] is not None:
                self.kill(self.masks[lv:], self.mask())
            self.top = m
        elif k == "discard":
            self.flags.add("discard")
            self.op("MAX", R_KILL, self.const(1) if self.mask() is None else self.mask(), d=R_KILL)
            self.kill(self.masks, self.mask())
        elif k in ("break", "continue"):
            if not self.loops:
                raise Unsupported(k)
            self.kill(self.masks[self.loops[-1][k]:], self.mask())
        else:
            raise Unsupported("statement %s" % k)

    def under(self, m, body):
        """body for the pixels of mask register m; jumped over when there are none"""
        j = len(self.code)
        self.code.append(["JN", None, m, R_ZERO, R_ZERO, 0])
        self.masks.append(m)
        self.stmt(body)
        self.masks.pop()
        self.code[j][1] = len(self.code)

    def branch(self, s):
        top = self.top
        c = self.expr(s[1])[1][0]
        if c in self.cval:
            b = s[2] if self.cval[c] else s[3]
            if b:
                self.stmt(b)
            self.top = top
            return
        a, b = self.new(2)
        cur = self.mask()
        self.op("MOV", c, d=a) if cur is None else self.op("MUL", cur, c, d=a)
        if s[3]:
            n = self.op("NOT", c)
            self.op("MOV", n, d=b) if cur is None else self.op("MUL", cur, n, d=b)
        self.under(a, s[2])
        if s[3]:
            self.under(b, s[3])
        self.top = top

    def loop(self, s):
        top = self.top
        self.scopes.append({})
        if s[0] == "for":
            _, init, cond, step, body = s
            if init:
                self.stmt(init)
        else:
            body, cond, step = s[1], s[2], None
        lm, im = self.new(2)                                 # pixels still looping; pixels of this iteration
        self.op("MOV", self.const(1) if self.mask() is None else self.mask(), d=lm)
        start = len(self.code)
        mark = self.top
        jump = None

        def test():
            nonlocal jump
            if cond:
                self.op("MUL", lm, self.expr(cond)[1][0], d=lm)
            jump = len(self.code)
            self.code.append(["JN", None, lm, R_ZERO, R_ZERO, 0])
        if s[0] == "for":
            test()
        self.op("MOV", lm, d=im)
        self.masks.append(lm)
        self.masks.append(im)
        self.loops.append({"break": len(self.masks) - 2, "continue": len(self.masks) - 1})
        self.stmt(body)
        self.loops.pop()
        self.masks.pop()
        if step:
            self.stmt(step)
        if s[0] == "do":
            test()
        self.masks.pop()
        self.code.append(["JMP", start, R_ZERO, R_ZERO, R_ZERO, 0])
        self.code[jump][1] = len(self.code)
        self.top = mark
        self.scopes.pop()
        self.top = top

    def switch(self, s):
        top = self.top
        v = self.expr(s[1])[1][0]
        cases = s[2]
        for i, (_, b) in enumerate(cases):
            if b and b[-1][0] not in ("break", "return", "discard") and i + 1 < len(cases):
                raise Unsupported("switch fall-through")
        hit = self.new(1)[0]
        self.op("MOV", self.const(0), d=hit)
        order = [c for c in cases if c[0] is not None] + [c for c in cases if c[0] is None]
        pend = []
        for e, b in [(c[0], c[1]) for c in cases if c[0] is not None and not c[1]]:
            pend.append(e)                                   # "case 1: case 2: ..." share the next body
        shared, run = {}, []
        for e, b in cases:
            if e is not None and not b:
                run.append(e)
            else:
                shared[id(b)] = run
                run = []
        cur = self.mask()
        for e, b in order:
            if not b:
                continue
            m = self.top
            if e is None:
                c = self.op("NOT", hit)
            else:
                c = self.op("EQ", v, self.expr(e)[1][0])
                for x in shared[id(b)]:
                    c = self.op("OR", c, self.op("EQ", v, self.expr(x)[1][0]))
                self.op("MAX", hit, c, d=hit)
            mr = self.new(1)[0]
            self.op("MOV", c, d=mr) if cur is None else self.op("MUL", cur, c, d=mr)
            self.masks.append(mr)
            self.loops.append({"break": len(self.masks) - 1, "continue": self.loops[-1]["continue"] if self.loops else len(self.masks) - 1})
            j = len(self.code)
            self.code.append(["JN", None, mr, R_ZERO, R_ZERO, 0])
            self.stmt(("block", b[:-1] if b[-1][0] == "break" else b))
            self.code[j][1] = len(self.code)
            self.loops.pop()
            self.masks.pop()
            self.top = m
        self.top = top


def names_assigned(node, out):
    """names an assignment / ++ writes anywhere (by name: conservative)"""
    if isinstance(node, tuple):
        if node[0] == "set":
            t = node[1]
            while t[0] in ("sw", "ix"):
                t = t[1]
            if t[0] == "id":
                out.add(t[1])
        for x in node:
            names_assigned(x, out)
    elif isinstance(node, list):
        for x in node:
            names_assigned(x, out)
    return out


def uses(node, names):
    if isinstance(node, tuple):
        return (node[0] == "id" and len(node) > 1 and node[1] in names) or any(uses(x, names) for x in node)
    return isinstance(node, list) and any(uses(x, names) for x in node)


def const_num(g, e):
    m = g.top
    v = [g.cval.get(r) for r in g.expr(e)[1]]
    g.top = m
    return None if None in v else v


# a texture parameter's hints. What it reads while no texture is set (shfx.c Samp.def; 2 is a picture without readable pixels):
# 0 white, 1 black, 3 transparent, 4 a flat normal, 5 / 6 aniso of 3.x / 4.x (Godot's default textures)
SAMP_DEF = {"hint_default_white": 0, "hint_default_black": 1, "hint_default_transparent": 3, "hint_normal": 4, "hint_roughness_normal": 4, "hint_anisotropy": 6,
            "hint_white": 0, "hint_black": 1, "hint_black_albedo": 1, "hint_albedo": 0, "hint_transparent": 3, "hint_aniso": 5}
SAMP_HINTS = {"source_color", "hint_color", "color_conversion_disabled", "repeat_enable", "repeat_disable"} | {"hint_roughness_" + c for c in ("r", "g", "b", "a", "gray")} \
    | {"filter_" + f + m for f in ("nearest", "linear") for m in ("", "_mipmap", "_mipmap_anisotropic")}


def sampler_meta(n, hints):
    """manifest entry of a texture parameter. 3.x has no filter / repeat hints: the bound picture's import flags count
    (engine/shfx.lua). 4.x: linear and not repeated without a hint, whatever the node's texture_filter says"""
    e = {"n": n, "near": False, "rep": False, "def": 0}
    for h in hints:
        if h in SAMP_DEF:
            e["def"] = SAMP_DEF[h]
        elif h not in SAMP_HINTS and re.match(r"[A-Za-z_]", h):   # hint_depth_texture, one that a later Godot adds
            raise Unsupported("%s of texture parameter %s" % (h, n))
    e["near"] = any(h.startswith("filter_nearest") for h in hints)
    e["rep"] = "repeat_enable" in hints
    return e


def compile_shader(code, major=4, include=None, glob=None):
    """glob: {name: numbers} the project's shader globals (4.x)"""
    try:
        return _compile(code, major, include, True, glob or {})
    except Unsupported:
        return _compile(code, major, include, False, glob or {})   # a vertex() that cannot be run: the picture stays where it is


def _compile(code, major, include, move, globs):
    rm = render_meta(code)
    if rm["type"] != "canvas_item":
        raise Unsupported("shader_type %s" % rm["type"])
    p = Parser(preprocess(code, include))
    g = Gen(p, major)
    if "light" in p.funcs:
        g.flags.add("light")
    glob = {}
    g.scopes = [glob]
    g.masks = [None]
    g.assigned = names_assigned([f for fs in p.funcs.values() for f in fs], set())
    for fs in p.funcs.values():                              # out / inout arguments are writes too
        for f in fs:
            for n in _outargs(f, p.funcs):
                g.assigned.add(n)
    g.top = g.maxreg = NFIXED
    unis, samp = [], []
    for c in p.consts:
        g.stmt(c)
        if g.code:
            raise Unsupported("constant expression")
    g.top = NFIXED
    for n, t, hints, d, scope in p.uniforms:
        cnt = 0
        if isinstance(t, tuple):                             # an array (4.x): cnt x width(t) registers in a row, zero until set
            c = const_num(g, t[2]) if t[2] else None
            if t[1].startswith("sampler") or not c or c[0] < 1 or c[0] > 1023:
                raise Unsupported("array parameter %s" % n)
            cnt, t = int(c[0]), t[1]
        if t.startswith("sampler"):
            if t != "sampler2D":
                raise Unsupported("uniform %s" % t)
            if scope == "global":
                raise Unsupported("global texture %s" % n)
            if "hint_screen_texture" in hints:
                g.flags.add("screen")
                glob[n] = (t, [SCREEN])
                continue
            glob[n] = (t, [len(samp)])
            samp.append(sampler_meta(n, hints))
            continue
        if cnt:
            r = g.new(width(t) * cnt)
            unis.append({"n": n, "w": width(t), "c": cnt, "o": r[0] - NFIXED, "b": base(t)})
            if scope != "uniform":
                raise Unsupported("%s array %s" % (scope, n))
            glob[n] = (("arr", t, cnt), r)
            continue
        r = g.new(width(t))
        dv = const_num(g, d) if d else None
        if d and dv and len(dv) == 1 and width(t) > 1:
            dv = dv * width(t)
        if scope == "global":                                # its value is the project's (runtime: RenderingServer.global_shader_parameter_set)
            dv = globs.get(n)
            if dv is None or len(dv) < width(t):
                raise Unsupported("global parameter %s" % n)
            dv = dv[:width(t)]
        unis.append({"n": n, "w": width(t), "o": r[0] - NFIXED, "b": base(t), "d": dv or [1.0 if major >= 4 and t in MATS and i % (MATS[t] + 1) == 0 else 0.0 for i in range(width(t))]})
        if t in MATS:
            unis[-1]["m"] = MATS[t]
        if scope != "uniform":
            unis[-1]["s"] = scope[0]                         # "i": the node's own value (instance uniform), "g": the project's
        glob[n] = (t, r)
    nuni = g.top - NFIXED
    if g.code:
        raise Unsupported("uniform default")
    out = list(range(R_OUT, R_OUT + 4))
    frag = p.funcs.get("fragment", [None])[0]
    vert = p.funcs.get("vertex", [None])[0]
    vars_ = {n for n, _ in p.varyings}
    for n, t in p.varyings:
        glob[n] = (t, g.new(width(t)))
        for r in glob[n][1]:
            g.op("MOV", g.const(0), d=r)
    vcol = list(range(R_VCOL, R_VCOL + 4))
    # vertex() moves the corners in local coordinates: shfx.c shfx_move runs the code up to g.vend for the corners
    moves = move and vert and "VERTEX" in names_assigned(vert[2], set()) and not re.search(r"\b(world_vertex_coords|skip_vertex_transform)\b", code)
    if vert and (moves or vars_ or uses(vert[2], {"UV", "COLOR"})):   # vertex(): run per pixel on the interpolated inputs (exact when linear)
        need = (frag and uses(frag[2], vars_)) or names_assigned(vert[2], set()) & {"UV", "COLOR"}
        if moves:
            g.vin = g.new(4)
        if need or moves:
            uv = g.new(2)
            col = g.new(4)
            wr = names_assigned(vert[2], set())
            g.move(uv, [R_UV, R_UV + 1])
            g.move(col, vcol)
            vx, fl = g.new(2), set(g.flags)
            g.move(vx, g.vin[:2] if moves else g.ident("VERTEX")[1])
            if not uses(vert[2], {"VERTEX"}):
                g.flags = fl
            sc = {"UV": ("vec2", uv), "COLOR": ("vec4", col), "VERTEX": ("vec2", vx), "POINT_SIZE": ("float", g.new(1))}
            g.scopes = [glob, sc]
            g.fn.append((0, [], "void"))
            g.stmt(vert[2])
            g.fn.pop()
            g.scopes = [glob]
            if "UV" in wr:
                glob["UV"] = ("vec2", uv)
            if "COLOR" in wr:
                vcol = col
            if moves:
                for a, b, d in zip(vx, g.vin, g.vin[2:]):
                    g.op("SUB", a, b, d=d)
                g.vend = len(g.code)
            elif "VERTEX" in wr:
                g.flags.add("vertex")
        else:
            g.flags.add("vertex")
    elif vert and names_assigned(vert[2], set()) & {"VERTEX"}:
        g.flags.add("vertex")
    glob["COLOR"] = ("vec4", out)
    uvv = glob.get("UV", ("vec2", [R_UV, R_UV + 1]))
    reads = frag and uses(frag[2], {"COLOR"}) and _reads_color(frag[2]) or any(uses(f[2], {"COLOR"}) for n, fs in p.funcs.items() if n not in ("fragment", "vertex", "light") for f in fs)
    writes = "COLOR" in names_assigned(frag[2], set()) if frag else False
    if not writes or reads:
        # 4.x: COLOR starts as vertex colour x texture; 3.x: as the vertex colour, the texture only when COLOR is not used at all
        if major >= 4 or not (writes or reads):
            tx = g.sample(("sampler2D", [BASE]), uvv)[1]
            g.move(out, [g.op("MUL", a, b) for a, b in zip(vcol, tx)])
        else:
            g.move(out, vcol)
    for n in ("NORMAL", "NORMAL_MAP"):
        glob[n] = ("vec3", g.new(3))
    glob["NORMAL_MAP_DEPTH"] = ("float", g.new(1))
    glob["NORMALMAP_DEPTH"] = glob["NORMAL_MAP_DEPTH"]
    glob["MODULATE"] = ("vec4", [g.const(1)] * 4)
    if frag:
        early = g.has(frag[2], "return") or g.has(frag[2], "discard") or any(g.has(f[2], "discard") for fs in p.funcs.values() for f in fs)
        if early:
            m = g.new(1)[0]
            g.op("MOV", g.const(1), d=m)
            g.masks = [m]
        g.fn.append((0, [], "void"))
        g.stmt(frag[2])
    return finish(g, unis, samp, nuni, rm)


def _outargs(node, funcs):
    out = set()

    def walk(x):
        if isinstance(x, tuple):
            if x[0] == "call" and isinstance(x[1], str) and x[1] in funcs:
                for f in funcs[x[1]]:
                    for (q, _, _), a in zip(f[1], x[2]):
                        while q != "in" and a[0] in ("sw", "ix"):
                            a = a[1]
                        if q != "in" and a[0] == "id":
                            out.add(a[1])
            for y in x:
                walk(y)
        elif isinstance(x, list):
            for y in x:
                walk(y)
    walk(node)
    return out


def _reads_color(body):
    """COLOR's old value matters: read somewhere, written per component, or assigned under a condition"""
    first = [True]

    def walk(x, cond):
        if isinstance(x, tuple):
            if x[0] == "set":
                if x[1] == ("id", "COLOR"):
                    r = walk(x[2], cond)
                    if first[0] and not cond:
                        first[0] = False                     # fully written from here on
                    return r or (first[0] and cond)
                if x[1][0] == "sw" and x[1][1] == ("id", "COLOR"):
                    return walk(x[2], cond) or first[0]
            if x == ("id", "COLOR"):
                return first[0]
            c = cond or x[0] in ("if", "for", "do", "switch")
            return any([walk(y, c) for y in x])
        if isinstance(x, list):
            return any([walk(y, cond) for y in x])
        return False
    return walk(body, False)


def finish(g, unis, samp, nuni, rm):
    base_c = g.maxreg
    ids = sorted(g.cval, reverse=True)
    cmap = {r: base_c + i for i, r in enumerate(ids)}
    nreg = base_c + len(ids)
    if nreg > MAXREG or len(g.code) > MAXINST:
        raise Unsupported("shader too long")
    # last two: registers of VERTEX in (2, set by the caller) and its change (2), 0: vertex() leaves it alone; end of vertex()'s code
    blob = [struct.pack("<4s8H", b"GSFX", 1, nreg, len(g.code), nuni, len(samp), len(ids), g.vin[0] if g.vin else 0, g.vend)]
    touch = dict(TOUCH) | {r: T_UV for r in (g.vin or [])[:2]}
    for r in ids:
        v = g.cval[r]
        blob.append(struct.pack("<HHI", cmap[r], 0, v) if isinstance(v, U) else struct.pack("<HHf", cmap[r], 0, max(-3e38, min(3e38, v))))
    for o, d, a, b, c, _ in g.code:
        t = 0
        if o in ("TEX", "TEXB", "SCR", "SCRB"):
            if o in ("TEX", "SCR"):
                t = touch.get(a, 0) | touch.get(b, 0) | (T_SCR if o == "SCR" else T_TEX if c == 0xFFFF else 0)
        elif o == "IDX":
            t = touch.get(b, 0)
        elif o not in ("JN", "JMP", "TSIZE"):
            for r in (a, b, c):
                t |= touch.get(r, 0)
        a, b, d = cmap.get(a, a), cmap.get(b, b), cmap.get(d, d)
        c = c if o in ("TEX", "TEXB", "SCR", "SCRB", "TSIZE", "IDX") else cmap.get(c, c)
        blob.append(struct.pack("<BBHHHH", OP[o], t, d, a, b, c))
    meta = {"blend": rm["blend"], "unshaded": rm["unshaded"], "screen": "screen" in g.flags, "uni": unis, "samp": samp,
            "notes": sorted({"vertex": "vertex() not run", "light": "light() not run"}.get(f, f) for f in g.flags - {"screen", "discard"})}   # what is known to differ (logged once at run time)
    return meta, b"".join(blob)
