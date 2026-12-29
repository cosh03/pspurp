"""GDScript AST (gd2lua.ast) -> Lua module text, following ARCH.md §2."""
import collections
import math
import re

from common import renames as RN

from . import gdast as A
from .api import VALUE_TYPES, ARRAY_TYPES, STRING_TYPES, NUM_TYPES, BUILTIN_NAMES, VCTOR, OBJ, norm_type, rt_has, rt_store_any
from .luagen import LUA_KW, lstr, lnum, ok_ident, field, keyname
from .project import ClassInfo, const_eval
from .mutscan import body_may_resize
from .xy import COMPS, GetP, NGet, REF_CHAIN, STORED, SetC, V2C, V2M, XYPlan, quiet, v2c, walk_nodes

HOIST = {"V2": "G.V2", "v2": "G.v2", "V2i": "G.V2i", "R2": "G.R2", "R2i": "G.R2i", "Col": "G.C", "T2": "G.T2", "idiv": "G.idiv",
         "V3": "G.V3", "V3i": "G.V3i", "V4": "G.V4", "V4i": "G.V4i",
         "Quat": "G.Q", "Bas": "G.Basis", "T3": "G.T3", "Pln": "G.Plane", "AABB": "G.AABB",
         "fmod": "math.fmod", "add": "G.add", "str": "G.str", "strf": "G.strf", "truthy": "G.truthy", "aget": "G.aget",
         "aset": "G.aset", "dget": "G.dget", "dset": "G.dset", "dsetn": "G.dsetn", "A": "G.A", "D": "G.D", "emit": "G.emit", "gs": "G.gs",
         "vxy": "G.vxy", "pxy": "G.pxy", "sxy": "G.sxy", "gf": "G.gf", "pf": "G.pf", "cset": "G.cset", "vlen": "G.vlen", "vsq": "G.vsq",
         "vnorm": "G.vnorm", "vlim": "G.vlim",
         "S": "G.s", "getp": "G.get", "geteq": "G.geteq", "afind": "G.afind", "setp": "G.set", "setf": "G.setf", "iget": "G.iget", "iset": "G.iset"}
RESERVED = set(HOIST) | LUA_KW | {"G", "C", "KF", "self", "Base", "gdrt", "_ENV", "math", "string", "table", "coroutine", "print",
                                  "type", "pairs", "ipairs", "select", "next", "rawget", "rawset", "setmetatable", "getmetatable",
                                  "tostring", "tonumber", "unpack", "error", "pcall"}
CB_METHODS = ("_process", "_physics_process", "_input", "_unhandled_input", "_unhandled_key_input", "_gui_input", "_draw",
              "_notification")
# Packed*Array -> runtime array tag (common/variant.py tags, runtime/lua/core/array.lua G.PACKED_TID)
PACKED_TAG = {"PackedByteArray": "PB", "PackedInt32Array": "PI", "PackedInt64Array": "PI64", "PackedFloat32Array": "PF",
              "PackedFloat64Array": "PF64", "PackedStringArray": "PS", "PackedVector2Array": "PV2", "PackedVector3Array": "PV3",
              "PackedColorArray": "PC", "PackedVector4Array": "PV4"}
# PI/TAU as literals (no `math` global + field read per use; the literal rounds to the same float as math.pi / 2*math.pi)
# 3.x Pool*Array methods that change the array (copy-on-write in Godot: other holders keep the old contents)
POOL_MUT = {"append", "push_back", "append_array", "insert", "remove", "set", "resize", "invert", "fill", "sort"}
# 4.x Object virtuals whose first argument arrives as a StringName
SNAME_ARG = {"_get", "_set", "_property_can_revert", "_property_get_revert"}
MATH_CONST = {"PI": (repr(math.pi), "float"), "TAU": (repr(2 * math.pi), "float"), "INF": ("(1/0)", "float"), "NAN": ("(0/0)", "float")}
# @GlobalScope funcs returning Variant whose type follows the numeric args (value: how many args decide)
NUMVAR_FUNCS = {"abs": 1, "sign": 1, "floor": 1, "ceil": 1, "round": 1, "snapped": 2, "clamp": 3, "min": 9, "max": 9,
                "lerp": 2, "wrap": 3, "move_toward": 2}
XFORM3 = {"Basis", "Transform3D", "Quaternion"}
TRUTHY_SAFE = NUM_TYPES | VALUE_TYPES | STRING_TYPES | ARRAY_TYPES | {"Dictionary", "Callable", "Signal"}


class Local:
    __slots__ = ("lua", "t", "nonneg", "const", "lit", "src", "kv", "et")

    def __init__(self, lua, t=None, nonneg=False, const=False, lit=None):
        self.lua, self.t, self.nonneg, self.const, self.lit = lua, t, nonneg, const, lit
        self.src = None         # loop variable over an array: (array, index, Fn), see parg
        self.kv = None          # local const: its value (AST), see kres
        self.et = None          # declared type as written ('Array[int]'), see arr_elem


class Meta:
    """type of an expression that names a type: kind in native|builtin|script|enum|singleton"""
    __slots__ = ("kind", "x", "code")

    def __init__(self, kind, x, code=None):
        self.kind, self.x, self.code = kind, x, code

    def __repr__(self):
        return "Meta(%s,%r)" % (self.kind, self.x)


class SigT:
    """type of `obj.signal` / bare signal name: (object code, signal name)"""
    __slots__ = ("obj", "name")

    def __init__(self, obj, name):
        self.obj, self.name = obj, name


class MethT:
    __slots__ = ("obj", "name", "static_code")

    def __init__(self, obj, name, static_code=None):
        self.obj, self.name, self.static_code = obj, name, static_code


RAWBOOL = "bool, by its setter"     # store_member: a setter gets the value as it is (or converts it itself), only a number written there comes as a bool


class Fn:
    def __init__(self, cls, static=False, coro=False, acc=None, name=None, lam_parent=None):
        self.cls, self.static, self.coro, self.acc, self.name = cls, static, coro, acc, name
        self.scopes = [{}]
        self.loops = []         # stack of dicts {cont: label|None, used: bool, match: bool}
        self.lam_parent = lam_parent
        self.assigned = collections.Counter()   # local names assigned after declaration (capture analysis)
        self.weak = {}
        self.ret = None         # "bool": return converts its value (xy.py to_bool)
        self.pool_alias, self.params = set(), set()     # pool_value / own_local


class EmitError(Exception):
    pass



SIMPLE_OPERAND = re.compile(r'^(?:[A-Za-z_][A-Za-z0-9_]*|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|"(?:[^"\\]|\\.)*")$')


class Arith(str):
    """code of an untyped -, *, / or unary - result: a number or a value type (Vector2, Color...), never a String or an
    Array (GDScript has no such operators for them), so `arith + x` is Lua's + (numbers / value-type __add), not G.add"""
    __slots__ = ()



LITERALS = {"num", "str", "sname", "bool", "null", "un", "array", "dict"}


def nodes(x):
    """x and every AST node below it"""
    if isinstance(x, A.Node):
        yield x
        x = x.f.values()
    if isinstance(x, (list, tuple)) or type(x).__name__ == "dict_values":
        for v in x:
            yield from nodes(v)



MATH_CALL = re.compile(r'\b(?:gs|math)\.(?:cos|sin|tan|sqrt|abs|floor|ceil|fmod|min|max|exp|log|pow|atan|atan2)\(')


def reorderable(p):
    """v2parts whose components may trade places with other plain reads: no calls but these of maths"""
    return p[2] or all(lua_pure(MATH_CALL.sub("(", s)) for s in p[:2])


PLAIN_READS = re.compile(r'(?<![\w.:])(?:pxy|vxy|aget|dget)\(')    # runtime helpers that only read: an engine property, an array, a dictionary
LUA_CALL = re.compile(r'[\w\]\)"\']\s*[\(:{"\']|\.\.|function')



def lua_pure(code):
    """Lua expression without calls/metamethod-heavy ops: evaluating it twice or in another order gives the same result"""
    return not LUA_CALL.search(code)


class SceneNative(str):
    """native class of a node typed from the scene (scenes.py): its property accessors are checked against the runtime"""
    __slots__ = ()


class SceneCI(ClassInfo):
    """script class of a node typed from the scene: behaves as its ClassInfo (attribute delegation, one proxy per class);
    native property accessors on it are checked against the runtime like SceneNative"""
    _proxies = {}

    def __init__(self, ci):
        self.__dict__["_ci"] = ci

    @classmethod
    def of(cls, ci):
        p = cls._proxies.get(id(ci))
        if p is None or p._ci is not ci:
            p = cls._proxies[id(ci)] = cls(ci)
        return p

    def __getattr__(self, n):
        return getattr(self.__dict__["_ci"], n)

    def __setattr__(self, n, v):
        setattr(self.__dict__["_ci"], n, v)

    def __repr__(self):
        return "<scene %r>" % self.__dict__["_ci"]


class TLine(str):
    """An output line tagged with its GDScript source line (gl): module() turns the tags into the .lmap sidecar
    (runtime/PLAYLOG.md). Any rewrite of a line makes a plain str again, which only costs map precision."""


def tag_line(s, gl):
    if not gl or isinstance(s, TLine):
        return s
    t = TLine(s)
    t.gl = gl
    return t


def retag(new, old):
    """new (a rewrite of old) keeps old's GDScript line tag"""
    return tag_line(new, getattr(old, "gl", 0))


def dotted(e):
    """`A.B.C` as written, None for any other expression"""
    if e.k == "name":
        return e.id
    if e.k == "attr":
        d = dotted(e.obj)
        return d and d + "." + e.name
    return None


class Emitter(XYPlan):
    def __init__(self, proj, ci):
        self.p, self.ci, self.api = proj, ci, proj.api
        self.major = proj.major
        self.uses = set()
        self.krefs = collections.OrderedDict()   # code key -> local name
        self.kfolds = collections.OrderedDict()   # constant folding: id of the node that reads -> (key in KF, Lua code, code read live | None, type, nodes) (kfold)
        self.kf_skip = None
        self.late = False       # the static vars and _static_init() run once the classes of the file are ready (statics_late)
        self.kf_off = False
        self.missing = collections.Counter()
        self.stats = collections.Counter()
        self.tmpn = 0
        self.lines = []
        self.ind = 0
        self.fn = None
        self.pre = None
        self.part_read = None       # s_assign: (AST node, local) of the part of a value read before the assigned value is worked out
        # xy.py: marked reads / lists (AST node ids), the locals they went to, how many hoists so far
        self.xyok, self.roset, self.hoisted, self.nhoist, self.peeking, self.calm = set(), set(), {}, 0, 0, False

    # ------------------------------------------------------------ output helpers
    def w(self, s):
        self.lines.append("  " * self.ind + s)

    def h(self, name):
        self.uses.add(name)
        return name

    def tmp(self, base="t"):
        self.tmpn += 1
        return "_%s%d" % (base, self.tmpn)

    def kref(self, key, code):
        if key not in self.krefs:
            self.krefs[key] = ("K%d" % (len(self.krefs) + 1), code)
        return self.krefs[key][0]

    def class_code(self, ci):
        """Lua expression of a script class from this module"""
        if ci.res == self.ci.res:
            return ci.lua_path
        top = ci
        path = []
        while top.outer is not None:
            path.append(top.node.name)
            top = top.outer
        k = self.kref(top.res, "G.class_ref(%s)" % lstr(top.res))
        return ".".join([k] + list(reversed(path)))

    def native_code(self, name):
        return self.kref("native:" + name, "G.class_ref(%s)" % lstr(name))

    # ------------------------------------------------------------ module
    def module(self):
        ci = self.ci
        body_start = len(self.lines)
        order = []
        classes = list(self.file_classes(ci))
        self.late = self.major == 4 and self.statics_late(classes)
        self.emit_class_decl(ci)
        self.emit_class_body(ci)
        self._final_order(ci, order, set())
        for c in order:
            if c is not ci:
                self.w("G.finalize(%s)" % c.lua_path)
        if self.late:
            self.w("G.finalize(C)")
        mark = len(self.lines)
        if self.late:
            for c in classes:
                self.emit_statics(c, order)
        late = self.lines[mark:]
        del self.lines[mark:]
        for key, code, live, _, _ in self.kfolds.values():
            self.w("G.kfold(KF, %s, function() return %s end%s)" % (lstr(key), code, ", function() return %s end" % live if live else ""))
        self.lines += late
        self.w("return C" if self.late else "return G.finalize(C)")
        body = self.lines[body_start:]
        head = ["-- generated by gd2lua from %s (Godot %d)" % (ci.res, self.major), "local G = gdrt"]
        if self.kfolds:
            head.append("local KF = {}")
        hs = sorted(self.uses)
        if hs:
            head.append("local %s = %s" % (", ".join(hs), ", ".join(HOIST[x] for x in hs)))
        if len(self.krefs) > 24:
            # Lua 5.1 allows 60 upvalues per function: many class refs go into one table
            head.append("local K = {%s}" % ", ".join(code for name, code in self.krefs.values()))
            import re
            body = [retag(re.sub(r"\bK(\d+)\b", r"K[\1]", ln), ln) for ln in body]
        else:
            for key, (name, code) in self.krefs.items():
                head.append("local %s = %s" % (name, code))
        # .lmap sidecar: [(lua line, gd line)] where the GDScript line changes (a line may hold several "\n")
        self.lmap, ln, last = [], 1, None
        for s in head + body:
            gl = getattr(s, "gl", 0)
            if gl and gl != last:
                self.lmap.append((ln, gl))
                last = gl
            ln += s.count("\n") + 1
        return "\n".join(head + body) + "\n"

    def file_classes(self, c):
        """the classes of this file in the order GDScript::_static_init walks them: a class, then its inner classes as written"""
        yield c
        for ic in c.inner.values():
            yield from self.file_classes(ic)

    def statics_late(self, classes):
        """Godot runs the static initialisers when every function of the file exists: all static vars of a class in the order of
        the source, then its _static_init(), then the inner classes. The Lua module sets them while it builds the classes, which
        is the same unless one of them needs a function or an inner class of this file: then all of them wait for the end."""
        for c in classes:
            if any(f.name == "_static_init" and f.static for f in c.node.funcs):
                return True
            self.fn = Fn(c, static=True)
            try:
                if any(v.f.get("static") and any(self.needs_file(x) for x in nodes(v.v)) for v in c.node.vars):
                    return True
            finally:
                self.fn = None
        return False

    def needs_file(self, x):
        """x calls or names a function of this file, or uses a class of this file that is not finished while the statics are set"""
        if x.k == "call" and x.fn == "new":
            return True
        if x.k == "call" or x.k == "name":
            r = self.resolve(x.fn if x.k == "call" else x.id, called=x.k == "call")
            return r is not None and r[0] == "func" and r[1].res == self.ci.res
        if x.k == "mcall" or x.k == "attr":
            ci = self.preload_target(x.obj)
            if ci is None:
                t = self.expr_peek(x.obj)[1]
                ci = t.x if isinstance(t, Meta) and t.kind == "script" else None
            if ci is None:
                return False
            if x.k == "mcall":   # a derived class in another file needs its base finished
                return any(c.res == self.ci.res for c in ci.chain())
            if ci.res != self.ci.res:
                return False
            r = self.resolve_member(ci, x.name, want_self=False)
            return ci.outer is not None or r is not None and r[0] == "func"
        return False

    def emit_statics(self, c, order):
        n, P = c.node, c.lua_path
        self.fn = Fn(c, static=True)
        for v in n.vars:
            if not v.f.get("static"):
                continue
            if v.v is not None:
                guard = any(x.k not in LITERALS for x in nodes(v.v))   # one that fails is reported, keeps its default and the next ones go on
                if guard:
                    self.w("G.static_var(function()")
                    self.ind += 1
                self.stmt_block_capture(lambda: self.w("%s = %s" % (field(P, v.name), self.var_default(v))))
                if guard:
                    self.ind -= 1
                    self.w("end)")
            for s in order:   # G.finalize gave the classes derived from it in this file a copy
                if v.v is not None and s is not c and s.find("vars", v.name) is c.vars[v.name]:
                    self.w("%s = %s" % (field(s.lua_path, v.name), field(P, v.name)))
        self.fn = None
        if any(f.name == "_static_init" and f.static for f in n.funcs):
            self.w("G.static_init(%s)" % P)

    def _final_order(self, c, out, seen):
        if c in seen:
            return
        seen.add(c)
        for ic in c.inner.values():
            b = ic.base_script
            if b is not None and b.res == self.ci.res:
                self._final_order(b, out, seen)
            self._final_order(ic, out, seen)
        if c not in out:
            out.append(c)

    def base_code(self, ci):
        if ci.base_script is not None:
            return self.class_code(ci.base_script)
        return self.native_code(ci.base_native or "RefCounted")

    def emit_class_decl(self, ci):
        n = ci.node
        parts = ["name=%s" % lstr(ci.name), "path=%s" % lstr(ci.res), "base=%s" % self.base_code(ci)]
        if ci.outer is not None:
            parts.append("outer=%s" % ci.outer.lua_path)
        if ci.class_name and ci.outer is None:
            parts.append("global=%s" % lstr(ci.class_name))
        if n.tool:
            parts.append("tool=true")
        parts.append("godot=%d" % self.major)
        if ci.outer is None:
            self.w("local C = G.class{%s}" % ", ".join(parts))
        else:
            self.w("%s = G.class{%s}" % (ci.lua_path, ", ".join(parts)))
        for ic in ci.inner.values():
            self.emit_class_decl(ic)

    def emit_class_body(self, ci):
        P = ci.lua_path
        n = ci.node
        inst_vars = [v for v in n.vars if not v.f.get("static")]
        self.w("%s.__vars = {%s}" % (P, ", ".join(lstr(v.name) for v in inst_vars)))
        props = []
        for v in n.vars:
            vi = ci.vars[v.name]
            if vi.has_accessor:
                g, s = vi.get_name(self.major), self.bool_wrap(vi) or vi.set_name(self.major)
                props.append("%s={%s%sb=%s}" % (keyname(v.name), "get=%s, " % lstr(g) if g else "",
                                                 "set=%s, " % lstr(s) if s else "", lstr("_b_" + v.name)))
        self.w("%s.__props = {%s}" % (P, ", ".join(props)))
        self.w("%s.__signals = {%s}" % (P, ", ".join("%s={%s}" % (keyname(s.name), ", ".join(lstr(a) for a in s.args)) for s in n.signals)))
        ex = [v.name for v in n.vars if v.f.get("export")]
        if ex:
            self.w("%s.__exports = {%s}" % (P, ", ".join("%s=true" % keyname(x) for x in ex)))
        bs = [v.name for v in n.vars if self.var_type(ci.vars[v.name]) == "bool" and not (self.major == 3 and v.f.get("setter"))]
        if bs:   # G.set converts what it writes there (3.x hands a setter the value as it is)
            self.w("%s.__bools = {%s}" % (P, ", ".join(lstr(x) for x in bs)))
        if ci.shadow:   # functions named like an accessor of the engine: G.get / G.set pass them by
            self.w("%s.__shadow = {%s}" % (P, ", ".join("%s=true" % keyname(x) for x in ci.shadow)))
        if self.p.lists_methods and n.funcs:   # "name;static;return type;argument:type=;...", '=' has a default (object.lua get_method_list)
            self.w("%s.__margs = {%s}" % (P, ", ".join(lstr(";".join(
                [f.name, "s" if f.f.get("static") else "", self.listed_name(f.ret or self.listed_return(f))]
                + ["%s:%s%s" % (p.name, self.listed_type(p), "=" if p.d is not None else "") for p in f.params])) for f in n.funcs)))
        # enums, consts, static vars (class level, module load time)
        self.fn = Fn(ci, static=True)
        for e in n.enums:
            if e.name:
                items = []
                for k, val in e.vals.items():
                    items += [lstr(k), lnum(val)]
                self.w("%s = %s{%s, n=%d}" % (field(P, e.name), self.h("D"), ", ".join(items), len(e.vals)))
            else:
                for k, val in e.vals.items():
                    self.w("%s = %s" % (field(P, k), lnum(val)))
        self.kf_off = True   # these run when the script loads
        for c in n.consts:
            self.stmt_block_capture(lambda c=c: self.w("%s = %s" % (field(P, c.name), self.typed_code(c.v, norm_type(c.t)))))
        for v in n.vars:
            if v.f.get("static") and self.late:   # until its turn a typed one holds the default of its type (emit_statics)
                t = norm_type(v.t) if v.t else self.var_type(ci.vars[v.name]) if v.infer else None
                self.w("%s = %s" % (field(P, v.name), self.type_default(t)))
            elif v.f.get("static"):
                self.stmt_block_capture(lambda v=v: self.w("%s = %s" % (field(P, v.name), self.var_default(v))))
        self.kf_off = False
        self.fn = None
        # __init: member defaults
        self.fn = Fn(ci)
        self.w("function %s.__init(self)" % P)
        self.ind += 1
        for v in inst_vars:
            if v.f.get("onready"):
                continue
            vi = ci.vars[v.name]
            dst = field("self", "_b_" + v.name if vi.has_accessor else v.name)
            self.stmt_block_capture(lambda v=v, dst=dst: self.w("%s = %s" % (dst, self.var_default(v))))
        self.ind -= 1
        self.w("end")
        onr = [v for v in inst_vars if v.f.get("onready")]
        if onr:
            self.w("function %s.__onready(self)" % P)
            self.ind += 1
            for v in onr:
                vi = ci.vars[v.name]
                dst = field("self", "_b_" + v.name if vi.has_accessor else v.name)
                self.stmt_block_capture(lambda v=v, dst=dst: self.w("%s = %s" % (dst, self.var_default(v))))
            self.ind -= 1
            self.w("end")
        self.fn = None
        # inline accessors
        for v in n.vars:
            vi = ci.vars[v.name]
            if v.f.get("set_body") is not None:
                prm = A.Node("param", v.line, name=v.f["set_param"], t=v.t or ("bool" if v.infer and self.var_type(vi) == "bool" else None), d=None)
                self.emit_func(ci, "__set_" + v.name, [prm], v.f["set_body"], static=False, acc=v.name, line=v.line)
            if v.f.get("get_body") is not None:
                self.emit_func(ci, "__get_" + v.name, [], v.f["get_body"], static=False, acc=v.name, line=v.line, ret=self.var_type(vi))
        self.bool_wrappers(ci, P)
        delegates = {}
        for v in n.vars:
            vi = ci.vars[v.name]
            for fname in (vi.setter, vi.getter):
                if fname and self.major == 4:
                    delegates[fname] = v.name
        for f in n.funcs:
            self.emit_func(ci, f.name, f.params, f.body, static=f.static, acc=delegates.get(f.name), line=f.line, fnode=f, ret=self.func_ret(ci, f))
        cbs = [m for m in CB_METHODS if m in ci.funcs]
        for ic in ci.inner.values():
            self.emit_class_body(ic)

    def var_default(self, v):
        t = norm_type(v.t) if v.t else None
        if v.v is not None:
            code, vt = self.expr(v.v, want=t)
            if t == "bool":
                return self.to_bool(code, vt, v.v)
            return self.pool_value(v.v, code, vt or t)
        if t is None and v.f.get("export_t"):   # 3.x `export (Array, AudioStream) var a` holds [], (int) 0, (Texture) null, an enum 0
            t = "int" if self.is_enum_type(v.f["export_t"]) else norm_type(v.f["export_t"])
        return self.type_default(t)

    def typed_code(self, e, t):
        """code of e as the value of a constant / default of type t"""
        code, vt = self.expr(e, want=t)
        return self.to_bool(code, vt, e) if t == "bool" else code

    def type_default(self, t):
        if t == "int":
            return "0"
        if t == "float":
            return "0.0"
        if t == "bool":
            return "false"
        if t in STRING_TYPES:
            return '""'
        if t in ("Vector2", "Vector2i"):
            return "%s(0, 0)" % self.h("v2" if t == "Vector2" else VCTOR[t])
        if t in ("Rect2", "Rect2i"):
            return "%s(0, 0, 0, 0)" % self.h(VCTOR[t])
        if t == "Color":
            return "%s(0, 0, 0, 1)" % self.h("Col")
        if t == "Transform2D":
            return "%s()" % self.h("T2")
        if t in ("Vector3", "Vector3i", "Vector4", "Vector4i", "Quaternion", "Basis", "Transform3D", "Plane", "AABB"):
            return "%s()" % self.h(VCTOR[t])
        if t in ARRAY_TYPES:
            return self.empty_array(t)
        if t == "Dictionary":
            return "%s{n=0}" % self.h("D")
        if t in ("Callable", "Signal"):   # an empty one: is_null() / is_valid() answer, truthy() says false
            return "G.%s()" % t
        if t and self.major == 4 and self.is_enum_type(t):   # `var state: State`: 0, also when no enumerator is 0
            return "0"
        return "nil"

    def stmt_block_capture(self, fn):
        """run fn (which emits one line using expr_code), flushing pre-statements before it"""
        saved = self.pre
        self.pre = []
        mark = len(self.lines)
        fn()
        if self.pre:
            line = self.lines[mark:]
            del self.lines[mark:]
            for s in self.pre:
                self.w(s)
            self.lines.extend(line)
        self.pre = saved

    # ------------------------------------------------------------ functions
    def is_coro(self, body):
        found = [False]

        def visit(n):
            if found[0]:
                return
            if isinstance(n, A.Node):
                if n.k == "await":
                    found[0] = True
                    return
                if n.k == "call" and n.fn == "yield" and self.major == 3:
                    found[0] = True
                    return
                if n.k == "lambda":
                    return
                for v in n.f.values():
                    visit(v)
            elif isinstance(n, (list, tuple)):
                for x in n:
                    visit(x)
        visit(body)
        return found[0]

    def emit_func(self, ci, name, params, body, static=False, acc=None, line=0, fnode=None, ret=None):
        fmark = len(self.lines)
        self._emit_func(ci, name, params, body, static, acc, fnode, ret)
        if line and len(self.lines) > fmark:   # the function header line -> the GDScript func line
            self.lines[fmark] = tag_line(self.lines[fmark], line)

    def _emit_func(self, ci, name, params, body, static, acc, fnode, ret):
        coro = self.is_coro(body)
        P = ci.lua_path
        fn = Fn(ci, static=static, coro=coro, acc=acc, name=name)
        fn.ret = ret
        prev = self.fn
        self.fn = fn
        self.scan_assigns(body, fn)
        fn._body = body
        self.mark_ro(body)
        first = len(self.lines)
        pnames = self.bind_params(params)
        sig = ", ".join(pnames)
        if coro:
            allp = ", ".join((["self"] if not static else []) + pnames)
            self.w("%s = G.coro(function(%s)" % (field(P, name), allp))
        elif static or not ok_ident(name):
            if static:
                self.w("%s = function(%s)" % (field(P, name), sig))
            else:
                self.w("%s = function(%s)" % (field(P, name), ", ".join(["self"] + pnames)))
        else:
            self.w("function %s:%s(%s)" % (P, name, sig))
        self.ind += 1
        self.emit_param_defaults(params, pnames)
        if self.major == 3:
            for p, lua in zip(params, pnames):
                if p.name in self.pool_mutated():   # a changed Pool parameter is this function's own copy
                    pt = self.lookup_local(p.name).t
                    if pt is None or self.is_pool(pt):
                        self.w("%s = %s(%s)" % (lua, "G.dup" if pt else "G.pool_own", lua))
        elif name in SNAME_ARG and params and not params[0].t and not fn.assigned[params[0].name]:
            self.lookup_local(params[0].name).t = "StringName"
        if name in ("_process", "_physics_process") and len(params) == 1 and not params[0].t and params[0].d is None and not fn.assigned[params[0].name] \
                and self.facts().frame_float():
            self.lookup_local(params[0].name).t = "float"    # the engine passes the frame time
        if name == "_init" and not static:
            self.emit_init_super(ci, body, fnode)
        self.block(body, newscope=False)
        if not body or body[-1].k != "return":
            self.w("return nil")
        self.ind -= 1
        if self.hot_fn():
            self.const_values(first)
        self.w("end)" if coro else "end")
        self.fn = prev

    def bind_params(self, params):
        out = []
        for p in params:
            t = norm_type(p.t) if p.t else (self.expr_type(p.d) if p.d is not None and p.f.get("infer") else None)
            lua = self.declare(p.name, t)
            self.fn.scopes[-1][p.name].et = p.t
            out.append(lua)
            self.fn.params.add(p.name)
        return out

    def emit_param_defaults(self, params, pnames):
        for p, lua in zip(params, pnames):
            if p.d is not None:
                self.stmt_block_capture(lambda p=p, lua=lua: self.w("if %s == nil then %s = %s end" % (lua, lua, self.expr_code(p.d, want=norm_type(p.t) if p.t else None))))
        self.bool_params(params, pnames)

    def emit_init_super(self, ci, body, fnode):
        if ci.base_script is None:
            return
        pc = fnode.f.get("parent_call") if fnode is not None else None
        has_explicit = self.has_super_init(body)
        if has_explicit and pc is None:
            return
        found = ci.base_script.find("funcs", "_init")
        if found is None:
            return
        args = []
        if pc:
            args = [self.expr_code(a) for a in pc]
        self.w("%s._init(%s)" % (self.class_code(ci.base_script), ", ".join(["self"] + args)))

    def has_super_init(self, body):
        found = [False]

        def visit(n):
            if isinstance(n, A.Node):
                if n.k == "supercall" and n.name in (None, "_init"):
                    found[0] = True
                if n.k == "lambda":
                    return
                for v in n.f.values():
                    visit(v)
            elif isinstance(n, (list, tuple)):
                for x in n:
                    visit(x)
        visit(body)
        return found[0]

    def scan_assigns(self, body, fn):
        """names assigned anywhere in this function (for lambda capture copies)"""
        def visit(n):
            if isinstance(n, A.Node):
                if n.k == "assign":
                    b = n.target
                    while b.k in ("attr", "index"):
                        b = b.obj
                    if b.k == "name":
                        fn.assigned[b.id] += 1
                for v in n.f.values():
                    visit(v)
            elif isinstance(n, (list, tuple)):
                for x in n:
                    visit(x)
        visit(body)

    # ------------------------------------------------------------ scopes
    def declare(self, name, t=None, nonneg=False):
        lua = name if name not in RESERVED and ok_ident(name) else (name + "_" if ok_ident(name + "_") else "l_" + str(abs(hash(name)) % 99999))
        # avoid clobbering a hoisted/reserved name or an enclosing local of the same lua name used by a lambda copy
        self.fn.scopes[-1][name] = Local(lua, t, nonneg)
        return lua

    def lookup_local(self, name):
        f = self.fn
        while f is not None:
            for sc in reversed(f.scopes):
                if name in sc:
                    return sc[name]
            f = f.lam_parent
        return None

    def push(self):
        self.fn.scopes.append({})

    def pop(self):
        self.fn.scopes.pop()

    # ------------------------------------------------------------ statements
    def block(self, body, newscope=True):
        if newscope:
            self.push()
        n = len(body)
        for i, s in enumerate(body):
            self.stmt(s, last=(i == n - 1))
        if newscope:
            self.pop()

    def stmt(self, s, last=False):
        saved = self.pre
        self.pre = []
        mark = len(self.lines)
        nh = self.nhoist
        try:
            self._stmt(s, last)
        except (EmitError, A.ConvError) as e:
            del self.lines[mark:]
            self.pre = []
            self.stats["stmt_errors"] += 1
            self.w("G.unsupported(%s) -- %s" % (lstr("%s:%d: %s" % (self.ci.res, s.line, e)), str(e).replace("\n", " ")[:120]))
        if self.pre:
            tail = self.lines[mark:]
            del self.lines[mark:]
            for p in self.pre:
                for ln in p.split("\n"):
                    self.w(ln)
            self.lines.extend(tail)
        if self.nhoist != nh and (s.k in ("assign", "expr") or s.k == "if" and self.pre) and len(self.lines) > mark:
            # the hoisted numbers belong to this statement only (a Lua function has room for 200 locals)
            self.lines[mark] = "  " * self.ind + "do " + self.lines[mark].lstrip()
            self.w("end")
        if s.line and len(self.lines) > mark:   # first Lua line of the statement (its hoisted pre lines included)
            self.lines[mark] = tag_line(self.lines[mark], s.line)
        self.pre = saved

    def flush_pre_into(self, pre_lines):
        for p in pre_lines:
            for ln in p.split("\n"):
                self.w(ln)

    def _stmt(self, s, last):
        k = s.k
        if k == "pass":
            return
        if k == "var":
            return self.s_var(s)
        if k == "const":
            code, t = self.expr(s.v)
            lit = const_eval(s.v)
            if s.v.k == "str":
                lit = s.v
            if norm_type(s.t) == "bool":
                code = self.to_bool(code, t, s.v)
            lua = self.declare(s.name, norm_type(s.t) or t)
            loc = self.lookup_local(s.name)
            loc.const = True
            loc.kv = s.v
            self.w("local %s = %s" % (lua, code))
            return
        if k == "expr":
            self.plan(s.e)
            return self.s_expr(s.e)
        if k == "assign":
            return self.s_assign(s)
        if k == "return":
            if s.e is None:
                self.w("return nil" if last else "do return nil end")
            else:
                self.plan(s.e)
                code, t = self.expr(s.e)
                if self.fn.ret == "bool":
                    code = self.to_bool(code, t, s.e)
                elif not self.own_local(s.e):
                    code = self.pool_value(s.e, code, t)
                self.w(("return %s" if last else "do return %s end") % code)
            return
        if k == "break":
            self.w("break" if last else "do break end")
            return
        if k == "continue":
            lp = self.fn.loops[-1] if self.fn.loops else None
            if lp is None:
                raise EmitError("continue outside a loop")
            if lp.get("match"):
                lp["used"] = True
                self.w("goto %s" % lp["cont"])
                return
            lp["used"] = True
            self.w("goto %s" % lp["cont"])
            return
        if k == "if":
            return self.s_if(s)
        if k == "while":
            return self.s_while(s)
        if k == "for":
            return self.s_for(s)
        if k == "match":
            return self.s_match(s)
        raise EmitError("statement %s" % k)

    def s_var(self, s):
        t = norm_type(s.t) if s.t else None
        if s.v is None:
            code = self.type_default(t)
        else:
            self.plan(s.v)
            code, vt = self.expr(s.v, want=t)
            if t is None and (s.infer or self.weak_ok(s.name, vt)):
                t = vt
            elif t == OBJ and vt not in (None, OBJ) and self.lit_getnode(s.v) is not None and self.weak_ok(s.name, vt):
                t = vt    # `var s: Node2D = $S`, never reassigned: the scene's class
            if t == "float" and vt == "int" and s.v.k == "num":
                pass
            code = self.to_bool(code, vt, s.v) if t == "bool" else self.pool_value(s.v, code, vt or t, s.name)
        lua = self.declare(s.name, t)
        self.fn.scopes[-1][s.name].et = s.t
        self.w("local %s = %s" % (lua, code))

    # ---- 3.x Pool*Array value semantics: the holder that is written to owns a copy
    def is_pool(self, t):
        return self.major == 3 and isinstance(t, str) and t in PACKED_TAG

    def pool_mutated(self):
        """names whose array this function changes in place (x.append(..), x[i] = ..)"""
        muts = getattr(self.fn, "_pmut", None)
        if muts is None:
            muts = self.fn._pmut = set()

            def visit(n):
                if isinstance(n, A.Node):
                    if n.k == "mcall" and n.name in POOL_MUT and n.obj.k == "name":
                        muts.add(n.obj.id)
                    elif n.k == "assign" and n.target.k == "index" and n.target.obj.k == "name":
                        muts.add(n.target.obj.id)
                    for v in n.f.values():
                        visit(v)
                elif isinstance(n, (list, tuple)):
                    for x in n:
                        visit(x)
            visit(getattr(self.fn, "_body", None) or [])
        return muts

    def pool_value(self, e, code, t, name=None):
        """code of e as the value of a new holder (name: the local variable it goes to, if any)"""
        if self.major != 3 or e.k in ("num", "str", "bool", "null", "array", "dict"):
            return code
        if self.is_pool(t) and e.k in ("name", "attr", "index", "tern"):
            if name is not None and not self.pool_mutated() and not self.fn.assigned and \
                    not body_may_resize(getattr(self.fn, "_body", None) or [A.Node("await", 0)], lambda n: False, self.ci.funcs):
                self.fn.pool_alias.add(name)     # nothing in this function can change either holder: no copy
                return code
            return "G.dup(%s)" % code
        if t is None and name is not None and name in self.pool_mutated():
            return "G.pool_own(%s)" % code
        return code

    def own_local(self, e):
        """a local that already owns its array (returning it needs no copy)"""
        return e.k == "name" and e.id not in self.fn.pool_alias and e.id not in self.fn.params and self.lookup_local(e.id) is not None

    def weak_ok(self, name, vt):
        """untyped local: keep the initializer's type only if every assignment in the function agrees"""
        if vt is None or isinstance(vt, (Meta, SigT, MethT)):
            return False
        rhs = self.fn_assign_rhs(name)
        for op, node in rhs:
            t2 = self.shallow_type(node)
            if op in ("+=", "-=", "*=") and vt == "int" and t2 == "float":
                return False
            if t2 != vt:
                if not (vt == "float" and t2 == "int"):
                    return False
        return True

    def fn_assign_rhs(self, name):
        cache = getattr(self.fn, "_rhs", None)
        if cache is None:
            cache = collections.defaultdict(list)
            body = getattr(self.fn, "_body", None)
            self.fn._rhs = cache
            if body is not None:
                def visit(n):
                    if isinstance(n, A.Node):
                        if n.k == "assign" and n.target.k == "name":
                            cache[n.target.id].append((n.op, n.v))
                        for v in n.f.values():
                            visit(v)
                    elif isinstance(n, (list, tuple)):
                        for x in n:
                            visit(x)
                visit(body)
        return cache.get(name, [])

    def shallow_type(self, e):
        k = e.k
        if k == "num":
            return "float" if e.isf else "int"
        if k == "str":
            return "String"
        if k == "bool":
            return "bool"
        if k == "un" and e.op == "-":
            return self.shallow_type(e.e)
        if k == "bin" and e.op in ("+", "-", "*"):
            a, b = self.shallow_type(e.a), self.shallow_type(e.b)
            if a in NUM_TYPES and b in NUM_TYPES:
                return "float" if "float" in (a, b) else "int"
            return None
        if k == "name":
            loc = self.lookup_local(e.id)
            return loc.t if loc is not None else None
        if k == "call" and e.fn in ("int", "float", "str", "bool", "len"):
            return {"str": "String", "len": "int"}.get(e.fn, e.fn)
        return None

    def s_expr(self, e):
        if e.k == "await":
            code, t = self.expr(e)
            self.w(code)
            return
        if e.k == "mcall" and self.inline_append(e):
            return
        code, t = self.expr(e)
        if self.is_call_code(code):
            self.w(code)
        else:
            self.w("local _ = %s" % code)

    def inline_append(self, e):
        """`arr.append(v)` as a statement on a local of an Array type: what Array.append does, without the call (hot in loops that
        build point lists). 4.x only: 3.x copies pool values"""
        if self.major != 4 or e.name not in ("append", "push_back") or len(e.args) != 1 or e.obj.k != "name":
            return False
        loc = self.lookup_local(e.obj.id)
        if loc is None or loc.t not in ARRAY_TYPES:
            return False
        oc, _ = self.expr(e.obj)
        a = self.args(e.args, self.api.bmethod(loc.t, e.name)[1])
        if not ok_ident(oc):
            self.w("%s:append(%s)" % (self.paren_obj(oc), a[0]))
            return True
        v, n = self.tmp("v"), self.tmp("n")   # the value first: it may change the array
        self.w("do local %s = %s; local %s = %s.n + 1; %s[%s] = %s; %s.n = %s end" % (v, a[0], n, oc, oc, n, v, oc, n))
        return True

    @staticmethod
    def is_call_code(code):
        if not code.endswith(")") or code.startswith("("):
            return False
        # string literal / table ctor calls are calls too; reject plain parenthesised values
        depth = 0
        for i, ch in enumerate(code):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
        return depth == 0 and "\n" not in code.split("(", 1)[0]

    def s_if(self, s):
        first = True
        closes = 0
        for c, body in s.branches:
            self.plan(c)
            if first:
                cc = self.cond(c)
                self.w("if %s then" % cc)
                first = False
            else:
                saved = self.pre
                self.pre = []
                cc = self.cond(c)
                pre = self.pre
                self.pre = saved
                if pre:
                    self.w("else")
                    self.ind += 1
                    self.flush_pre_into(pre)
                    self.w("if %s then" % cc)
                    closes += 1
                else:
                    self.w("elseif %s then" % cc)
            self.ind += 1
            self.block(body)
            if not body:
                self.w("-- pass")
            self.ind -= 1
        if s.els:
            self.w("else")
            self.ind += 1
            self.block(s.els)
            self.ind -= 1
        for _ in range(closes):
            self.w("end")
            self.ind -= 1
        self.w("end")

    def loop_body(self, body, lp, pre_lines=None, cond_break=None, loop_bool=None):
        self.fn.loops.append(lp)
        self.ind += 1
        mark = len(self.lines)
        if loop_bool:
            self.w("%s = %s(%s)" % (loop_bool, self.h("truthy"), loop_bool))
        if pre_lines:
            self.flush_pre_into(pre_lines)
            self.w("if not (%s) then break end" % cond_break)
        mark2 = len(self.lines)
        self.block(body)
        self.fn.loops.pop()
        if lp["used"]:
            inner = self.lines[mark2:]
            del self.lines[mark2:]
            self.w("do")
            self.lines.extend(retag("  " + l, l) for l in inner)
            self.w("end")
            self.w("::%s::" % lp["cont"])
        self.ind -= 1

    def new_loop(self):
        return {"cont": self.tmp("cont"), "used": False}

    def s_while(self, s):
        saved = self.pre
        self.pre = []
        cc = self.cond(s.c)
        pre = self.pre
        self.pre = saved
        lp = self.new_loop()
        if pre:
            self.w("while true do")
            self.loop_body(s.body, lp, pre, cc)
        else:
            self.w("while %s do" % cc)
            self.loop_body(s.body, lp)
        self.w("end")

    def s_for(self, s):
        it = s.it
        vt = norm_type(s.t) if s.t else None
        lp = self.new_loop()
        if it.k == "call" and it.fn == "range" and self.lookup_local("range") is None and 1 <= len(it.args) <= 3:
            args = [self.expr(a) for a in it.args]
            codes = [self.as_int_code(c, t) for c, t in args]
            if len(codes) == 1:
                lo, hi, step = "0", codes[0], None
                nonneg = True
            else:
                lo, hi = codes[0], codes[1]
                step = codes[2] if len(codes) == 3 else None
                lv = const_eval(it.args[0])
                nonneg = isinstance(lv, (int, float)) and lv >= 0
            if step is None:
                hi_code = self.minus1(hi)
                head = "%s, %s" % (lo, hi_code)
            else:
                sv = const_eval(it.args[2])
                if isinstance(sv, (int, float)) and sv > 0:
                    head = "%s, %s, %s" % (lo, self.minus1(hi), step)
                elif isinstance(sv, (int, float)) and sv < 0:
                    head = "%s, (%s) + 1, %s" % (lo, hi, step)
                    nonneg = False
                else:
                    st = self.tmp("st")
                    hv = self.tmp("hi")
                    self.w("local %s, %s = %s, %s" % (st, hv, step, hi))
                    head = "%s, (%s > 0 and %s - 1 or %s + 1), %s" % (lo, st, hv, hv, st)
                    nonneg = False
            self.push()
            lua = self.declare(s.var, "int", nonneg=nonneg)
            self.w("for %s = %s do" % (lua, head))
            self.loop_body(s.body, lp)
            self.w("end")
            self.pop()
            return
        code, t = self.expr(it)
        self.push()
        if t == "int" or t == "float":
            lua = self.declare(s.var, "int", nonneg=True)
            self.w("for %s = 0, %s - 1 do" % (lua, code))
        elif t in ARRAY_TYPES:
            # Godot re-reads the size each step (appends visited, erase skips the next item); 3.x Pool arrays iterate
            # a copy. Fixed .n only when the body cannot resize an array (mutscan).
            a = self.tmp("a")
            i = self.tmp("i")
            resize = body_may_resize(s.body, lambda n: n == s.var or self.lookup_local(n) is not None, self.ci.funcs)
            snap = resize and self.major == 3 and t != "Array"
            self.w("local %s = %s" % (a, "G.dup(%s)" % code if snap else code))
            lua = self.declare(s.var, vt or self.elem_type(t) or self.data_elem(it))
            if self.major == 4 and not self.fn.assigned[s.var]:
                self.lookup_local(s.var).src = (a, i, self.fn)
            scan = self.find_scan(s, lua)
            if scan is not None:
                # `for v in arr: if v.p == x: body` (x a local/literal, no elif/else): G.afind scans in one call per hit.
                # The size is read per scan like Godot's iterator (elements the body appends are visited).
                self.w("local %s = 0" % i)
                self.w("while true do")
                self.ind += 1
                self.w("%s = %s(%s, %s + 1, %s.n, %s, %s); if %s == nil then break end" % (i, self.h("afind"), a, i, a, lstr(scan[0]), scan[1], i))
                self.w("local %s = %s[%s]" % (lua, a, i))
                self.ind -= 1
                self.loop_body(s.body[0].branches[0][1], lp)
                self.w("end")
                self.pop()
                return
            if resize and not snap:
                self.w("for %s = 1, 16777216 do if %s > %s.n then break end local %s = %s[%s]" % (i, i, a, lua, a, i))
            else:
                self.w("for %s = 1, %s.n do local %s = %s[%s]" % (i, a, lua, a, i))
        elif t == "Dictionary":
            ks = self.tmp("k")
            i = self.tmp("i")
            self.w("local %s = G.dkeys(%s)" % (ks, code))
            lua = self.declare(s.var, vt)
            self.w("for %s = 1, #%s do local %s = %s[%s]" % (i, ks, lua, ks, i))
        else:
            lua = self.declare(s.var, vt or ("String" if t in STRING_TYPES else None))
            self.w("for _, %s in G.iter(%s) do" % (lua, code))
        self.loop_body(s.body, lp, loop_bool=lua if vt == "bool" else None)
        self.w("end")
        self.pop()

    def find_scan(self, s, lua):
        """(key, x code) when the for body is only `if <var>.<key> == <x>: …` (no elif/else) with x a local or literal"""
        if len(s.body) != 1 or s.body[0].k != "if" or len(s.body[0].branches) != 1 or s.body[0].els:
            return None
        c = s.body[0].branches[0][0]
        if c.k != "bin" or c.op != "==":
            return None
        for g, o in ((c.a, c.b), (c.b, c.a)):
            if g.k == "attr" and g.obj.k == "name" and g.obj.id == s.var:
                gc, _ = self.expr_peek(g)
                xc, _ = self.expr_peek(o)
                if isinstance(gc, GetP) and gc.obj == lua and xc is not None and xc != lua and SIMPLE_OPERAND.match(xc) \
                        and xc not in LUA_KW - {"nil", "true", "false"}:
                    return gc.key, xc
        return None

    def elem_type(self, t):
        return {"PackedStringArray": "String", "PackedInt32Array": "int", "PackedInt64Array": "int", "PackedByteArray": "int",
                "PackedFloat32Array": "float", "PackedFloat64Array": "float", "PackedVector2Array": "Vector2",
                "PackedColorArray": "Color"}.get(t)

    @staticmethod
    def minus1(code):
        try:
            return str(int(code) - 1)
        except ValueError:
            return "%s - 1" % code

    def as_int_code(self, code, t):
        return code if t in ("int", None) else "G.int(%s)" % code

    # ---------------- match
    def s_match(self, s):
        code, t = self.expr(s.e)
        m = self.tmp("m")
        endl = self.tmp("mend")
        self.w("do")
        self.ind += 1
        self.w("local %s = %s" % (m, code))
        for bi, (pats, guard, body) in enumerate(s.branches):
            conds = []
            binds = []
            for p in pats:
                cs = []
                self.pattern(p, m, t, cs, binds)
                conds.append(" and ".join(cs) if cs else "true")
            cond = conds[0] if len(conds) == 1 else " or ".join("(%s)" % c for c in conds)
            nxt = self.tmp("mnext")
            self.w("if %s then" % cond)
            self.ind += 1
            self.push()
            for name, expr_code in binds:
                lua = self.declare(name, None)
                self.w("local %s = %s" % (lua, expr_code))
            close_guard = False
            if guard is not None:
                gc = self.cond(guard)
                self.w("if %s then" % gc)
                self.ind += 1
                close_guard = True
            lp = {"cont": nxt, "used": False, "match": True}
            if self.major == 3:
                self.fn.loops.append(lp)
            self.block(body)
            if self.major == 3:
                self.fn.loops.pop()
            if not (body and body[-1].k in ("return", "break", "continue")):
                self.w("goto %s" % endl)
            if close_guard:
                self.ind -= 1
                self.w("end")
            self.pop()
            self.ind -= 1
            self.w("end")
            if lp["used"]:
                self.w("::%s::" % nxt)
        self.w("::%s::" % endl)
        self.ind -= 1
        self.w("end")

    def pattern(self, p, m, mt, conds, binds):
        k = p.k
        if k == "pwild":
            return
        if k == "pbind":
            binds.append((p.name, m))
            return
        if k == "plit":
            code, t = self.expr(p.e)
            conds.append("G.match_eq(%s, %s)" % (m, code) if t not in NUM_TYPES and t not in STRING_TYPES and t != "bool" else "%s == %s" % (m, code))
            return
        if k == "parr":
            items = p.items
            rest = any(i.k == "prest" for i in items)
            fixed = [i for i in items if i.k != "prest"]
            conds.append("G.is_array(%s)" % m)
            conds.append("%s.n %s %d" % (m, ">=" if rest else "==", len(fixed)))
            for idx, it in enumerate(fixed):
                sub = "%s[%d]" % (m, idx + 1)
                if it.k in ("plit",) or it.k in ("parr", "pdict"):
                    self.pattern(it, sub, None, conds, binds)
                elif it.k == "pbind":
                    binds.append((it.name, sub))
            return
        if k == "pdict":
            items = p.items
            rest = any(v is not None and v.k == "prest" for _, v in items)
            fixed = [(kk, v) for kk, v in items if not (v is not None and v.k == "prest") and kk is not None]
            conds.append("G.is_dict(%s)" % m)
            conds.append("%s:size() %s %d" % (m, ">=" if rest else "==", len(fixed)))
            for kk, v in fixed:
                kc, _ = self.expr(kk)
                conds.append("%s:has(%s)" % (m, kc))
                if v is not None:
                    sub = "%s(%s, %s)" % (self.h("dget"), m, kc)
                    if v.k == "pbind":
                        binds.append((v.name, sub))
                    else:
                        self.pattern(v, sub, None, conds, binds)
            return
        if k == "prest":
            return
        raise EmitError("pattern %s" % k)

    # ---------------- assignment
    BINOP_OF = {"+=": "+", "-=": "-", "*=": "*", "/=": "/", "%=": "%", "&=": "&", "|=": "|", "^=": "^", "<<=": "<<",
                ">>=": ">>", "**=": "**"}

    COMP_NAMES = frozenset("x y z w r g b a h s v position size end origin basis".split())

    def script_var(self, e):
        """e names a variable of this script that is no local, not static and has no setter / getter: Godot works on it in place
        (a static one it copies out first, like `self.v`)"""
        if e.k == "name" and self.lookup_local(e.id) is None:
            r = self.resolve(e.id)
        elif e.k == "attr" and e.obj.k == "self":
            r = self.resolve_member(self.ci_for_fn(), e.name, want_self=True)
        else:
            return False
        return r is not None and r[0] == "var" and not r[2].has_accessor and not r[2].static

    def part_of_var(self, tgt):
        """tgt is `v.x` / `r.position.y`, part of a value that sits in a variable of this script written with its bare name: the
        part next to the variable (`v.x`, `r.position`), else None. Godot works on such a variable in place; `self.v.x` it
        copies out before the value is worked out and writes back whole, as with a property of any object."""
        e = tgt
        while e.k == "attr" and e.obj.k == "attr" and self.expr_peek(e.obj)[1] in VALUE_TYPES:
            e = e.obj
        return e if e.k == "attr" and e.obj.k == "name" and self.expr_peek(e.obj)[1] in VALUE_TYPES and self.script_var(e.obj) else None

    def reads_last(self, tgt):
        """`tgt += f()`: Godot calls f() first and reads tgt then. 4.x: every target but a part of a value it had to copy out
        first (position.x); 3.x: only the script's own variables (case op_order, probed 3.6 / 4.4)"""
        if self.major == 3:
            return tgt.k == "name" and self.lookup_local(tgt.id) is None and (self.resolve(tgt.id) or (None,))[0] == "var" or self.script_var(tgt)
        if tgt.k == "name":
            return self.lookup_local(tgt.id) is None
        t = self.expr_peek(tgt.obj)[1]
        if t in VALUE_TYPES:
            return False
        return t is not None or tgt.obj.k in ("name", "self") or tgt.k == "index" or tgt.name not in self.COMP_NAMES

    def value_first(self, code, t):
        """bind the value of an assignment to a local here when working it out may run script code"""
        if quiet(PLAIN_READS.sub("(", code)):
            return code, t
        self.nhoist += 1
        if isinstance(code, V2C):
            x, y = self.tmp("x"), self.tmp("y")
            self.w("local %s, %s = %s, %s" % (x, y, code.xs, code.ys))
            self.h("v2")
            return v2c(x, y, True), t
        v = self.tmp("v")
        self.w("local %s = %s" % (v, code))
        return v, t

    def s_assign(self, s):
        tgt = s.target
        self.plan(*([tgt.obj] if tgt.k == "attr" else [tgt.obj, tgt.idx] if tgt.k == "index" else []), s.v)
        early = None        # the value, when it has to be worked out before the target is read
        self.part_read = None
        part = self.part_of_var(tgt) if tgt.k == "attr" else None
        if part is not None and (s.op == "=" or self.major == 4 or part is not tgt):
            mark, nh = len(self.lines), self.nhoist
            if part is not tgt:     # r.position.x: Godot reads r.position, then works out the value, then puts the part into the r of that moment
                pv = self.tmp("p")
                self.w("local %s = %s" % (pv, self.expr(part)[0]))
            early = self.value_first(*self.expr(s.v, want=self.component_type(self.expr_peek(tgt.obj)[1], tgt.name) if s.op == "=" else None))
            if part is not tgt:
                if self.nhoist == nh:       # nothing in the value can change r
                    del self.lines[mark]
                else:
                    self.part_read = part, pv
        if s.op == "=":
            name = tgt.id if tgt.k == "name" and self.lookup_local(tgt.id) is not None else None

            def val(cur_t):
                code, t = early or self.expr(s.v, want=cur_t if not isinstance(cur_t, (Meta, SigT, MethT)) else None)
                if cur_t is None and t is None and self.sure_bool(s.v):
                    t = "bool"
                if cur_t == "bool" or cur_t == RAWBOOL and self.shallow_type_static(s.v) in NUM_TYPES:
                    return self.to_bool(code, t, s.v), "bool"
                return self.pool_value(s.v, code, t or cur_t, name), t
            self.store(tgt, val, need_read=False)
        else:
            op = self.BINOP_OF[s.op]
            last = early is None and self.reads_last(tgt)

            def upd(cur_t, cur_code=None):
                r = early or self.expr(s.v)
                if last:
                    r = self.value_first(*r)
                cur_t = None if cur_t == RAWBOOL else cur_t
                if isinstance(cur_code, NGet) and cur_t == "Vector2" and op in ("+", "-", "*", "/") \
                        and self.v2fold(op, v2c("x", "y", True), cur_t, *r) is not None:
                    cur_code = self.cur_xy(cur_code)
                if cur_t == "bool":
                    return self.to_bool(*self.binop(op, cur_code, cur_t, *r)), cur_t
                return self.binop(op, cur_code, cur_t, *r)
            self.store(tgt, upd, need_read=True)

    def store(self, tgt, valfn, need_read):
        """emit an assignment to tgt. valfn(cur_type[, cur_code]) -> (code, type)."""
        k = tgt.k
        if k == "name":
            return self.store_name(tgt, valfn, need_read)
        if k == "attr":
            return self.store_attr(tgt, valfn, need_read)
        if k == "index":
            return self.store_index(tgt, valfn, need_read)
        if k == "self":
            raise EmitError("assignment to self")
        raise EmitError("cannot assign to %s" % k)

    def _val(self, valfn, need_read, cur_code, cur_t):
        if need_read:
            return valfn(cur_t, cur_code)
        return valfn(cur_t)

    def store_name(self, tgt, valfn, need_read):
        name = tgt.id
        loc = self.lookup_local(name)
        if loc is not None:
            code, t = self._val(valfn, need_read, loc.lua, loc.t)
            self.w("%s = %s" % (loc.lua, code))
            return
        r = self.resolve(name)
        if r is None:
            self.missing["global:" + name] += 1
            code, t = self._val(valfn, need_read, "G.global(%s)" % lstr(name), None)
            self.w("G.set_global(%s, %s)" % (lstr(name), code))
            return
        kind = r[0]
        if kind == "var":
            owner, vi = r[1], r[2]
            if vi.static:
                dst = field(owner.lua_path if owner.res == self.ci.res else self.class_code(owner), name)
                code, t = self._val(valfn, need_read, dst, self.var_type(vi))
                self.w("%s = %s" % (dst, code))
                return
            self.store_member("self", self.ci, owner, vi, valfn, need_read, bare=True)
            return
        if kind == "native_prop":
            ptype, setter, getter = r[2]
            cur = self.native_get("self", name, r[2]) if need_read else None
            code, t = self._val(valfn, need_read, cur, ptype)
            self.w(self.native_set("self", name, r[2], code))
            return
        if kind == "autoload":
            raise EmitError("assignment to autoload %s" % name)
        raise EmitError("cannot assign to %s (%s)" % (name, kind))

    def data_class(self, t):
        """the script class a declared type names, when its objects are reference counted (never freed under a variable, so a
        plain field read cannot meet a dead one), else None"""
        if not isinstance(t, str) or t in ARRAY_TYPES or t in VALUE_TYPES or self.api.is_native(t):
            return None
        r = self.resolve(t)
        if r is None or r[0] != "class":
            return None
        c, nat = r[1], r[1].native_root()
        if self.p.local_classes.get(t, 0) != (0 if t in self.p.class_names else 1):   # another script may mean another class by it
            return None
        return c if nat == "RefCounted" or self.api.is_a(nat, "RefCounted") else None

    def data_var(self, t, name):
        """VarInfo of a plain variable (no setter or getter, not static) of an object of such a class: read and written as a field"""
        c = self.data_class(t)
        r = self.resolve_member(c, name, want_self=False) if c is not None else None
        return r[2] if r is not None and r[0] == "var" and not r[2].static and not r[2].has_accessor else None

    def fixed_type(self, vi):
        """type every script must keep to when it writes the variable (declared or `:=`), None for an untyped one"""
        return self.var_type(vi) if vi.decl_t or vi.node.infer else None

    def store_member(self, obj, objcls, owner, vi, valfn, need_read, bare=False):
        name = vi.name
        if vi.has_accessor:
            in_own = self.fn is not None and self.fn.acc == name and obj == "self"
            g3_bypass = self.major == 3 and bare
            vt = self.var_type(vi)
            if in_own or g3_bypass:
                dst = "%s._b_%s" % (obj, name)
                code, t = self._val(valfn, need_read, dst, vt)
                self.w("%s = %s" % (dst, code))
                return
            s = not bare and self.bool_wrap(vi) or vi.set_name(self.major)
            g = vi.get_name(self.major)
            cur = None
            if need_read:
                cur = "%s:%s()" % (obj, g) if g else "%s._b_%s" % (obj, name)
            code, t = self._val(valfn, need_read, cur, RAWBOOL if s and vt == "bool" else vt)
            if s:
                self.w("%s:%s(%s)" % (obj, s, code) if ok_ident(s) else "%s[%s](%s, %s)" % (obj, lstr(s), obj, code))
            else:
                self.w("%s._b_%s = %s" % (obj, name, code))
            return
        dst = field(obj, name)
        code, t = self._val(valfn, need_read, dst, self.var_type(vi))
        self.w("%s = %s" % (dst, code))

    def simple_obj(self, e):
        """(code, type) for an object expression, bound to a temp unless it is a plain name/self"""
        code, t = self.expr(e)
        if e.k in ("self",) or (e.k == "name" and self.lookup_local(e.id) is not None):
            return code, t
        if isinstance(t, Meta):
            return code, t
        tv = self.tmp("o")
        self.w("local %s = %s" % (tv, code))
        return tv, t

    def store_attr(self, tgt, valfn, need_read):
        name = tgt.name
        ob = tgt.obj
        # meta: class static var / singleton prop
        if ob.k == "name" or ob.k == "attr":
            oc, ot = self.expr(ob)
            if isinstance(ot, Meta):
                if ot.kind == "script":
                    ci = ot.x
                    f = ci.find("vars", name)
                    if f is not None:
                        dst = field(oc, name)
                        code, t = self._val(valfn, need_read, dst, self.var_type(f[1]))
                        self.w("%s = %s" % (dst, code))
                        return
                if ot.kind == "singleton":
                    prop = self.api.prop(ot.x, name)
                    if prop:
                        cur = self.native_get(oc, name, prop) if need_read else None
                        code, t = self._val(valfn, need_read, cur, prop[0])
                        self.w(self.native_set(oc, name, prop, code))
                        return
                    cur = "%s(%s, %s)" % (self.h("getp"), oc, lstr(name)) if need_read else None
                    code, t = self._val(valfn, need_read, cur, None)
                    self.w(self.setp_line(oc, name, code, t))
                    return
        if ob.k == "self":
            r = self.resolve_member(self.ci, name, want_self=True)
            if r is not None and r[0] == "var":
                self.store_member("self", self.ci, r[1], r[2], valfn, need_read, bare=False)
                return
            if r is not None and r[0] == "native_prop":
                cur = self.native_get("self", name, r[2]) if need_read else None
                code, t = self._val(valfn, need_read, cur, r[2][0])
                self.w(self.native_set("self", name, r[2], code))
                return
            cur = "%s(self, %s)" % (self.h("getp"), lstr(name)) if need_read else None
            code, t = self._val(valfn, need_read, cur, None)
            self.w(self.setp_line("self", name, code, t))
            return
        # value-type component write (rebuild + write back) or object property
        _, ot = self.expr_peek(ob)
        if ot in VALUE_TYPES or ot is None or ot in ("Dictionary",):
            if ot == "Dictionary":
                oc, _ = self.simple_obj(ob)
                cur = "%s(%s, %s)" % (self.h("dget"), oc, lstr(name)) if need_read else None
                code, t = self._val(valfn, need_read, cur, None)
                self.w("%s(%s, %s, %s)" % (self.h("dset" if self.major == 3 else "dsetn"), oc, lstr(name), code))
                return
            if ot is None and (self.is_object_field(ob, name) or
                               not self.is_writeback_target(ob) and not self.is_call_component(ob, name)):
                oc, _ = self.simple_obj(ob)
                cur = self.read_field_unknown(oc, name) if need_read else None
                code, t = self._val(valfn, need_read, cur, None)
                self.w(self.setp_line(oc, name, code, t))
                return
            # rebuild: tmp = <read obj>; obj = setf(tmp, name, val)
            def inner(cur_t, cur_code=None):
                if self.part_read is not None and self.part_read[0] is ob:
                    cur_code = self.part_read[1]
                if isinstance(cur_code, NGet) and ot == "Vector2" and name in ("x", "y"):
                    c = self.cur_xy(cur_code)
                    code, t = self._val(valfn, need_read, c.xs if name == "x" else c.ys, "float")
                    self.h("v2")
                    return (v2c(code, c.ys, False) if name == "x" else v2c(c.xs, code, False)), ot
                if isinstance(cur_code, NGet) and ot == "Color" and name in COMPS["Color"]:
                    mark, pre = len(self.lines), list(self.pre)
                    code, t = self._val(valfn, need_read, "%s(%s, %s, %s)" % (self.h("gf"), cur_code.obj, lstr(cur_code.getter), lstr(name)), "float")
                    if quiet(code):     # nothing in it can change the other components
                        c = SetC("%s(%s, %s, %s)" % (self.h("setf"), cur_code, lstr(name), code))
                        c.obj, c.getter, c.comp, c.val = cur_code.obj, cur_code.getter, name, code
                        return c, ot
                    del self.lines[mark:]
                    self.pre[:] = pre
                tv = self.tmp("v")
                self.w("local %s = %s" % (tv, cur_code))
                comp_t = self.component_type(ot, name)
                cur = field(tv, name) if ot in VALUE_TYPES else self.read_field_unknown(tv, name)
                code, t = self._val(valfn, need_read, cur, comp_t)
                if ot in ("Vector2", "Vector2i") and name in ("x", "y"):
                    ctor = self.h("v2" if ot == "Vector2" else VCTOR[ot])
                    if ot == "Vector2":
                        return (v2c(code, tv + ".y", False) if name == "x" else v2c(tv + ".x", code, False)), ot
                    if name == "x":
                        return "%s(%s, %s.y)" % (ctor, code, tv), ot
                    return "%s(%s.x, %s)" % (ctor, tv, code), ot
                return "%s(%s, %s, %s)" % (self.h("setf"), tv, lstr(name), code if ot in VALUE_TYPES else self.bool_for(tv, name, code, t)), ot
            self.store(ob, inner, need_read=True)
            return
        oc, ot = self.simple_obj(ob)
        if isinstance(ot, ClassInfo):
            r = self.resolve_member(ot, name, want_self=False)
            if r is not None and r[0] == "var":
                self.store_member(oc, ot, r[1], r[2], valfn, need_read)
                return
            if r is not None and r[0] == "native_prop":
                chk = r[1] if isinstance(ot, SceneCI) else None
                cur = self.native_get(oc, name, r[2], chk) if need_read else None
                code, t = self._val(valfn, need_read, cur, r[2][0])
                self.w(self.native_set(oc, name, r[2], code, chk))
                return
        elif isinstance(ot, str) and self.api.is_native(ot):
            prop = self.api.prop(ot, name)
            if prop:
                chk = str(ot) if isinstance(ot, SceneNative) else rt_store_any(ot)
                cur = self.native_get(oc, name, prop, chk) if need_read else None
                code, t = self._val(valfn, need_read, cur, prop[0])
                self.w(self.native_set(oc, name, prop, code, chk))
                return
            self.missing["%s.%s" % (ot, name)] += 1
        dv = self.data_var(ot, name)
        if dv is not None:
            dst = field(self.paren_obj(oc), name)
            code, t = self._val(valfn, need_read, dst, self.fixed_type(dv))
            self.w("%s = %s" % (dst, code))
            return
        cur = "%s(%s, %s)" % (self.h("getp"), oc, lstr(name)) if need_read else None
        code, t = self._val(valfn, need_read, cur, None)
        self.w(self.setp_line(oc, name, code, t))

    def is_writeback_target(self, e):
        """unknown-typed object we can write back to (a local, member var, element of one) -> use setf write-back"""
        if e.k == "name":
            if self.lookup_local(e.id) is not None:
                return True
            r = self.resolve(e.id)
            return r is not None and r[0] in ("var", "native_prop")
        if e.k in ("attr", "index"):
            b = e.obj
            if b.k == "self":
                return True
            _, bt = self.expr_peek(b)
            if isinstance(bt, Meta) and bt.kind != "script":
                return False
            return self.is_writeback_target(b) or bt is not None   # f().position.x = v on an untyped result: is_call_component
        return False

    # every field name of a value type (Vector*, Rect2*, Color, Transform*, Basis, Quat, Plane, AABB, Projection)
    VALUE_FIELDS = frozenset("x y z w r g b a h s v r8 g8 b8 a8 ok_hsl_h ok_hsl_s ok_hsl_l position size end origin basis normal d".split())

    def is_object_field(self, e, name):
        """x.name = v on an untyped local x, name no value type's field: x holds a reference (object, Dictionary), so nothing has to be
        written back to x. G.set alone does it (`for s in get_children(): s.rotation += a`, a loop some games run 2000 times a frame)"""
        return e.k == "name" and name not in self.VALUE_FIELDS and self.lookup_local(e.id) is not None

    # component names only value types have (position/size/end are left out: also object properties)
    VALUE_COMPONENTS = frozenset("x y z w r g b a h s v r8 g8 b8 a8 origin basis".split())

    @classmethod
    def is_call_component(cls, e, name):
        """f(..).prop.<component> = v with an untyped f(..) (get_parent().get_node("x").modulate.a): the component names only value
        types have go through the setf write-back, as Godot writes the whole chain back"""
        if name not in cls.VALUE_COMPONENTS or e.k not in ("attr", "index"):
            return False
        while e.k in ("attr", "index"):
            e = e.obj
        return e.k in ("call", "mcall")

    def empty_array(self, t):
        """empty Array / Packed*Array: packed ones carry the runtime tag (resize fills Vector2.ZERO, 0, ""; typeof)"""
        tag = PACKED_TAG.get(t)
        return "%s{n=0%s}" % (self.h("A"), ', t="%s"' % tag if tag else "")

    def component_type(self, vt, name):
        if vt == "Transform2D":
            return {"x": "Vector2", "y": "Vector2", "origin": "Vector2"}.get(name)
        if vt in ("Vector2", "Rect2"):
            return {"x": "float", "y": "float", "position": "Vector2", "size": "Vector2", "end": "Vector2"}.get(name)
        if vt in ("Vector2i", "Rect2i"):
            return {"x": "int", "y": "int", "position": "Vector2i", "size": "Vector2i", "end": "Vector2i"}.get(name)
        if vt == "Color":
            return "float" if name in ("r", "g", "b", "a", "h", "s", "v") else ("int" if name in ("r8", "g8", "b8", "a8") else None)
        if vt in ("Vector3", "Vector3i", "Vector4", "Vector4i"):
            if name in (("x", "y", "z") if vt.startswith("Vector3") else ("x", "y", "z", "w")):
                return "int" if vt.endswith("i") else "float"
        if vt == "Quaternion":
            return "float" if name in ("x", "y", "z", "w") else None
        if vt == "Basis":
            return "Vector3" if name in ("x", "y", "z") else None
        if vt == "Transform3D":
            return {"basis": "Basis", "origin": "Vector3"}.get(name)
        if vt == "Plane":
            return {"x": "float", "y": "float", "z": "float", "d": "float", "normal": "Vector3"}.get(name)
        if vt == "AABB":
            return "Vector3" if name in ("position", "size", "end") else None
        return None

    def store_index(self, tgt, valfn, need_read):
        oc, ot = self.expr_peek(tgt.obj)
        if ot in VALUE_TYPES:
            def inner(cur_t, cur_code=None):
                tv = self.tmp("v")
                self.w("local %s = %s" % (tv, cur_code))
                ic, it = self.expr(tgt.idx)
                cur = "%s(%s, %s)" % (self.h("iget"), tv, ic)
                code, t = self._val(valfn, need_read, cur, None)
                return "G.setidx(%s, %s, %s)" % (tv, ic, code), ot
            self.store(tgt.obj, inner, need_read=True)
            return
        oc, ot = self.simple_obj(tgt.obj)
        ic, it = self.expr(tgt.idx)
        if need_read and not self.is_simple_code(ic):
            tv = self.tmp("i")
            self.w("local %s = %s" % (tv, ic))
            ic = tv
        if ot in ARRAY_TYPES:
            lit = const_eval(tgt.idx)
            if isinstance(lit, int) and lit >= 0:
                dst = "%s[%d]" % (oc, lit + 1)
                code, t = self._val(valfn, need_read, dst, self.elem_type(ot))
                self.w("%s = %s" % (dst, code))
                return
            cur = "%s(%s, %s)" % (self.h("aget"), oc, ic) if need_read else None
            code, t = self._val(valfn, need_read, cur, self.elem_type(ot))
            self.w("%s(%s, %s, %s)" % (self.h("aset"), oc, ic, code))
            return
        if ot == "Dictionary":
            cur = "%s(%s, %s)" % (self.h("dget"), oc, ic) if need_read else None
            code, t = self._val(valfn, need_read, cur, None)
            self.w("%s(%s, %s, %s)" % (self.h("dsetn" if it == "StringName" and self.major == 4 else "dset"), oc, ic, code))
            return
        cur = "%s(%s, %s)" % (self.h("iget"), oc, ic) if need_read else None
        code, t = self._val(valfn, need_read, cur, None)
        self.w("%s(%s, %s, %s)" % (self.h("iset"), oc, ic, code))

    @staticmethod
    def is_simple_code(c):
        return ok_ident(c) or c.lstrip("-").replace(".", "", 1).isdigit() or (c.startswith('"') and c.endswith('"') and len(c) < 40)

    # ------------------------------------------------------------ name resolution
    def var_type(self, vi):
        if getattr(vi, "_typed", False):
            return vi.t
        vi._typed = True
        gn = self.lit_getnode(vi.node.v) is not None and not vi.static
        if vi.decl_t:
            vi.t = norm_type(vi.decl_t)
            if vi.t == OBJ and gn and not vi.has_accessor:
                # vague declared class (`var s: Node2D = $S`): the scene's class while nothing else assigns it
                t = self.const_type(vi.owner, vi.node)
                if t not in (None, OBJ) and self.node_var_fixed(vi):
                    vi.t = t
        elif vi.node.v is not None:
            t = self.const_type(vi.owner, vi.node)
            if isinstance(t, (Meta, SigT, MethT)) or (isinstance(t, ClassInfo) and not gn) or t == "null":
                t = None
            if gn and t not in (None, OBJ) and (vi.has_accessor or not self.node_var_fixed(vi)):
                t = OBJ
            if t is not None and not vi.node.infer:
                # untyped member: keep the initializer's type only if every assignment in the class agrees
                for op, rhs in self.class_assigns(vi.owner).get(vi.name, []):
                    if op == "comp":
                        continue
                    t2 = self.shallow_type_static(rhs)
                    if t2 != t and not (t == "float" and t2 == "int"):
                        t = None
                        break
                if t == "bool" and not self.bool_member(vi):
                    t = None
            vi.t = t
        return vi.t

    def node_var_fixed(self, vi):
        """member initialised from a literal get_node: no other assignment anywhere (own class, subclasses, `x.name =`,
        set("name", …)/tweens on any object in the project) — then it keeps the node's static type"""
        sc = self.p.scenes
        for c in [vi.owner] + [s for s in sc.subclasses(vi.owner) if s is not vi.owner]:
            if any(op != "comp" for op, _ in self.class_assigns(c).get(vi.name, [])):
                return False
        return not sc.name_written(vi.name)

    def shallow_type_static(self, e):
        saved = self.fn
        self.fn = Fn(self.ci, static=True)
        try:
            return self.shallow_type(e) if e.k != "name" else None
        finally:
            self.fn = saved

    def class_assigns(self, ci):
        cache = getattr(ci, "_assigns", None)
        if cache is None:
            cache = collections.defaultdict(list)
            ci._assigns = cache

            def visit(n):
                if isinstance(n, A.Node):
                    if n.k == "assign":
                        t = n.target
                        if t.k == "name":
                            cache[t.id].append((n.op, n.v))
                        elif t.k == "attr" and t.obj.k == "self":
                            cache[t.name].append((n.op, n.v))
                        elif t.k in ("attr", "index"):
                            b = t.obj
                            while b.k in ("attr", "index"):
                                b = b.obj
                            if b.k == "name":
                                cache[b.id].append(("comp", None))
                    for v in n.f.values():
                        visit(v)
                elif isinstance(n, (list, tuple)):
                    for x in n:
                        visit(x)
            for f in ci.node.funcs:
                visit(f.body)
            for v in ci.node.vars:
                visit(v.f.get("set_body"))
                visit(v.f.get("get_body"))
        return cache

    def resolve(self, name, called=False):
        """identifier (not a local) -> descriptor tuple or None"""
        ci = self.ci_for_fn()
        r = self.resolve_member(ci, name, want_self=True, called=called)
        if r is not None:
            return r
        # outer classes: consts, enums, inner classes, static funcs/vars
        o = ci.outer
        while o is not None:
            r = self.resolve_member(o, name, want_self=False, static_only=True)
            if r is not None:
                return r
            o = o.outer
        if name in self.p.class_names:
            tgt = self.p.load(self.p.class_names[name])
            if tgt is not None:
                return ("class", tgt)
        if name in self.p.autoloads:
            return ("autoload", name, self.p.autoloads[name])
        return self.resolve_global(name)

    def ci_for_fn(self):
        return self.fn.cls if self.fn is not None else self.ci

    def resolve_member(self, ci, name, want_self=True, static_only=False, called=False):
        """called: the name of a call. Godot 3 looks calls up among the methods only and values among the variables only (Project.split_names)"""
        for c in ci.chain():
            if name in c.inner:
                return ("class", c.inner[name])
            if name in c.consts:
                return ("const", c, c.consts[name])
            if name in c.enums:
                return ("enum", c, c.enums[name])
            if name in c.vars and not (called and self.major == 3):
                vi = c.vars[name]
                if static_only and not vi.static:
                    continue
                return ("var", c, vi)
            if name in c.funcs and (called or self.major != 3 or c.find("vars", name) is None):
                f = c.funcs[name]
                if static_only and not f.static:
                    continue
                return ("func", c, f)
            if name in c.signals and not static_only:
                return ("signal", c, name)
        if static_only:
            return None
        nat = ci.native_root()
        api = self.api
        prop = api.prop(nat, name)
        if prop is not None:
            return ("native_prop", nat, prop)
        m = api.method(nat, name)
        if m is not None:
            return ("native_method", nat, m)
        if api.signal(nat, name) is not None:
            return ("native_signal", nat, RN.signal(name) if self.major == 3 else name)
        c = api.const(nat, name)
        if c is not None:
            if isinstance(c, tuple):
                return ("native_enum", nat, c[1])
            return ("native_const", c)
        return None

    def resolve_global(self, name):
        api = self.api
        if name in MATH_CONST:
            return ("math", name)
        n4 = RN.builtin_type(name) if self.major == 3 else name
        if n4 in BUILTIN_NAMES or n4 in ARRAY_TYPES:
            return ("builtin", n4)
        if api.singleton(name):
            s = api.singleton(name)
            return ("singleton", RN.cls(name) if self.major == 3 else name)
        if api.is_native(name):
            return ("native", api.native_name(name))
        v = api.global_const(name)
        if v is not None:
            return ("global_const", v)
        e = api.global_enum(name)
        if e is not None:
            return ("global_enum", name, e)
        return None

    # ------------------------------------------------------------ expressions
    def expr_code(self, e, want=None):
        return self.expr(e, want)[0]

    def expr_peek(self, e):
        """(code, type) without emitting anything"""
        st = (len(self.lines), self.pre, set(self.uses), collections.OrderedDict(self.krefs), self.tmpn, collections.Counter(self.missing),
              collections.Counter(self.stats), collections.OrderedDict(self.kfolds), self.nhoist)
        self.pre = []
        self.peeking += 1
        try:
            return self.expr(e)
        except (EmitError, A.ConvError):
            return None, None
        finally:
            del self.lines[st[0]:]
            self.pre, self.uses, self.krefs, self.tmpn, self.missing, self.stats = st[1], st[2], st[3], st[4], st[5], st[6]
            self.kfolds, self.nhoist = st[7], st[8]
            self.peeking -= 1

    def expr_type(self, e):
        return self.expr_peek(e)[1]

    def cond(self, e):
        code, t = self.expr(e)
        if t is None and self.sure_bool(e):
            return code
        return self.truthy(code, t)

    def truthy(self, code, t):
        if t == "bool":
            return code
        if t in NUM_TYPES:
            return "(%s ~= 0)" % code
        if isinstance(t, ClassInfo) or t == OBJ or (isinstance(t, str) and self.api.is_native(t)):
            if self.major == 4 and code != "self":   # a freed node counts as false; its object has lost the handle
                node = t != OBJ and self.api.is_a(t.native_root() if isinstance(t, ClassInfo) else str(t), "Node")
                if node and REF_CHAIN.match(code):
                    return "(%s ~= nil and %s._h ~= nil)" % (code, code)
                if node or t == OBJ:
                    return "%s(%s)" % (self.h("truthy"), code)
            return "(%s ~= nil)" % code
        return "%s(%s)" % (self.h("truthy"), code)

    def expr(self, e, want=None):
        k = e.k
        m = getattr(self, "e_" + k, None)
        if m is None:
            raise EmitError("expression %s" % k)
        if k in ("call", "mcall"):
            self.bool_by_name(e)
        r = m(e)
        if k in ("call", "mcall") and r[1] in ("bool", "int"):
            r = r[0], self.call_type(e, r[1])
        if id(e) in self.xyok:
            r = self.hoist_xy(e, *r)
        elif id(e) in self.roset:
            r = self.read_only(e, r[0]), r[1]
        if want == "float" and r[1] == "int":
            return r[0], "float"
        return r

    def e_num(self, e):
        if e.isf:
            return lnum(float(e.v)), "float"
        return lnum(e.v), "int"

    def e_str(self, e):
        return lstr(e.v), "String"

    def e_sname(self, e):
        return lstr(e.v), "StringName"

    def e_npath(self, e):
        return lstr(e.v), "NodePath"

    def e_bool(self, e):
        return ("true" if e.v else "false"), "bool"

    def e_null(self, e):
        return "nil", "null"

    def e_self(self, e):
        if self.fn is not None and self.fn.static:
            if self.fn.name is None and getattr(self.fn, "lam_parent", None) is None:   # a static var's initialiser: Godot runs it without an instance, `self` is null there (4.1 - 4.7)
                return "nil", "null"
            raise EmitError("self in a static function")
        return "self", self.ci_for_fn()

    def e_super(self, e):
        raise EmitError("bare super")

    def e_name(self, e):
        name = e.id
        loc = self.lookup_local(name)
        if loc is not None:
            return loc.lua, loc.t
        r = self.resolve(name)
        if r is None:
            if name not in ("Steam", "SteamMultiplayerPeer"):   # GodotSteam's: runtime engine/steam.lua
                self.missing["global:" + name] += 1
            return "G.global(%s)" % lstr(name), None
        return self.desc_value(r, "self", name)

    def desc_value(self, r, obj, name, scene=False):
        kind = r[0]
        if kind == "var":
            owner, vi = r[1], r[2]
            t = self.var_type(vi)
            if vi.static:
                return field(self.class_code(owner), name), t
            if vi.has_accessor:
                in_own = self.fn is not None and self.fn.acc == name and obj == "self"
                if in_own or (self.major == 3 and obj == "self" and self._bare):
                    return "%s._b_%s" % (obj, name), t
                g = vi.get_name(self.major)
                if t == "bool" and not self.facts().getter_bool(vi):
                    t = None
                if g:
                    return ("%s:%s()" % (obj, g) if ok_ident(g) else "%s[%s](%s)" % (obj, lstr(g), obj)), t
                return "%s._b_%s" % (obj, name), t
            return field(obj, name), t
        if kind == "const":
            owner, c = r[1], r[2]
            lit = const_eval(c.v)
            if isinstance(lit, (int, float)) and not isinstance(lit, bool):
                if norm_type(c.t) == "bool":
                    return ("true" if lit else "false"), "bool"
                return lnum(lit), ("float" if isinstance(lit, float) else "int")
            if c.v.k == "str":
                return lstr(c.v.v), "String"
            if c.v.k == "bool":
                return ("true" if c.v.v else "false"), "bool"
            t = norm_type(c.t) if c.t else None
            pre = self.preload_target(c.v)
            if pre is not None:
                return self.class_code(pre), Meta("script", pre)
            if t is None:
                t = self.const_type(owner, c)
            return field(self.class_code(owner), name), t
        if kind == "enum":
            owner, en = r[1], r[2]
            return field(self.class_code(owner), name), Meta("enum", en.vals, field(self.class_code(owner), name))
        if kind == "class":
            ci = r[1]
            return self.class_code(ci), Meta("script", ci)
        if kind == "func":
            owner, f = r[1], r[2]
            if f.static:
                return "G.Callable(%s, %s)" % (self.class_code(owner), lstr(name)), "Callable"
            return "G.Callable(%s, %s)" % (obj, lstr(name)), "Callable"
        if kind == "signal":
            return "G.Signal(%s, %s)" % (obj, lstr(name)), SigT(obj, name)
        if kind == "native_prop":
            return self.native_get(obj, name, r[2], r[1] if scene else None), r[2][0]
        if kind == "native_method":
            return "G.Callable(%s, %s)" % (obj, lstr(self.mname(name, r[1]))), "Callable"
        if kind == "native_signal":
            return "G.Signal(%s, %s)" % (obj, lstr(r[2])), SigT(obj, r[2])
        if kind == "native_const":
            return lnum(r[1]), "int"
        if kind == "native_enum":
            items = []
            for k2, v2 in r[2].items():
                items += [lstr(k2), lnum(v2)]
            return "%s{%s, n=%d}" % (self.h("D"), ", ".join(items), len(r[2])), Meta("enum", r[2])
        if kind == "autoload":
            return "G.autoload.%s" % name if ok_ident(name) else "G.autoload[%s]" % lstr(name), self.autoload_type(r[2])
        if kind == "math":
            return MATH_CONST[name]
        if kind == "builtin":
            return "G.T(%s)" % lstr(r[1]), Meta("builtin", r[1])
        if kind == "singleton":
            return "G.S.%s" % r[1], Meta("singleton", r[1])
        if kind == "native":
            return self.native_code(r[1]), Meta("native", r[1])
        if kind == "global_const":
            return lnum(r[1]), ("float" if isinstance(r[1], float) else "int")
        if kind == "global_enum":
            items = []
            for k2, v2 in r[2].items():
                items += [lstr(k2), lnum(v2)]
            return "%s{%s, n=%d}" % (self.h("D"), ", ".join(items), len(r[2])), Meta("enum", r[2])
        raise EmitError("name kind %s" % kind)

    _bare = True

    def const_type(self, owner, c):
        saved = self.fn
        self.fn = Fn(owner, static=False)
        try:
            return self.expr_type(c.v)
        finally:
            self.fn = saved

    def autoload_type(self, res):
        if res.endswith(".gd"):
            return self.p.load(res)
        if res.endswith(".tscn") or res.endswith(".scn"):
            # scene autoload: the class of its root node (script or native), so user methods named like a 3->4
            # rename (SceneChanger.change_scene) stay as written
            sc = self.p.scenes
            root = sc.template(res) if sc is not None else None
            return sc.node_class(root) if root is not None else None
        return None

    def preload_target(self, v):
        if v is not None and v.k == "call" and v.fn in ("preload", "load") and len(v.args) == 1 and v.args[0].k == "str" and v.args[0].v.endswith(".gd"):
            res = self.p.resolve_res(v.args[0].v, self.ci.res)
            return self.p.load(res)
        return None

    def mname(self, name, owner=None):
        """G3 -> G4 method name; receiver-scoped renames (CanvasItem.update) match the owner or any native base of it"""
        if self.major == 3:
            return self.api.func4(owner, name)
        return name

    def native_get(self, obj, name, prop, chk=None):
        """chk: native class to check against the runtime's accessors (rt_accessors.txt) — a typed receiver that is not
        self (scene-typed $Path, script instances): a getter the runtime lacks goes through getp like an unknown receiver"""
        t, setter, getter = prop
        pn = getattr(prop, "name4", None) or (RN.prop(name) if self.major == 3 else name)
        if getter:
            g = getter.lstrip("_") if getter.startswith("_") else getter
            if getter.startswith("_"):
                g = "get_" + pn
            if g not in self.p.shadowed and (chk is None or rt_has(chk, g, self.major)):
                return self.nget("%s:%s()" % (obj, g), obj, g, t)
        return self.getp_call(obj, pn)

    @staticmethod
    def nget(code, obj, getter, t):
        if t not in COMPS:
            return code
        c = NGet(code)
        c.obj, c.getter = obj, getter
        return c

    def native_set(self, obj, name, prop, code, chk=None):
        t, setter, getter = prop
        pn = getattr(prop, "name4", None) or (RN.prop(name) if self.major == 3 else name)
        if setter:
            s = setter
            if setter.startswith("_"):
                s = "set_" + pn
            if s not in self.p.shadowed and (chk is None or rt_has(chk, s, self.major)):
                if t == "Vector2" and isinstance(code, (V2C, V2M)):
                    return "%s(%s, %s, %s)" % (self.h("sxy"), obj, lstr(s), "%s, %s" % (code.xs, code.ys) if isinstance(code, V2C) else code.multi)
                if isinstance(code, SetC) and code.obj == obj:
                    return "%s(%s, %s, %s, %s, %s)" % (self.h("cset"), obj, lstr(code.getter), lstr(s), lstr(code.comp), code.val)
                return "%s:%s(%s)" % (obj, s, code)
        return "%s(%s, %s, %s)" % (self.h("setp"), obj, lstr(pn), code)

    def getp_call(self, oc, name):
        g = GetP("%s(%s, %s)" % (self.h("getp"), oc, lstr(name)))
        g.obj, g.key = oc, name
        return g

    def read_field_unknown(self, oc, name):
        if name in ("x", "y") and not self.p.xy_dict:   # a vector component or script var: plain field; d.x on a Dictionary is not
            return "%s.%s" % (oc, name)
        return self.getp_call(oc, name)

    # ---- constant folding (GDScript 4): the analyzer reads a property of a constant object once, when the script is compiled
    # (reduce_subscript: get_named / get on the constant), so `const N = preload("n.tres")`, `N.text` keeps the value of that
    # moment, whatever happens to the resource later. A variable that holds the same resource reads the current value.
    # Every place in the script is folded for itself: a getter runs once for each place, then never again (real 4.1-4.6).
    def kres(self, e, depth=0):
        """(AST without local names, kind, value AST) of a constant expression on a preloaded resource, or None.
        kind: "res" the resource or something read from it, "box" an Array / Dictionary literal that holds one"""
        if e is None or depth > 8:
            return None
        k = e.k
        if k == "call":
            if e.fn == "preload" and len(e.args) == 1 and e.args[0].k == "str" and not e.args[0].v.endswith((".gd", ".cs")):
                return e, "res", e
            return None
        if k == "array":
            return (e, "box", e) if any(self.kres(x, depth + 1) for x in e.items) else None
        if k == "dict":
            return (e, "box", e) if any(self.kres(v, depth + 1) for _, v in e.items) else None
        if k == "name":
            loc = self.lookup_local(e.id)
            if loc is not None:
                return self.kres(loc.kv, depth + 1) if loc.const else None
            return self.kconst(self.resolve(e.id), e, depth)
        if k == "attr" and e.obj.k == "name" and self.lookup_local(e.obj.id) is None:
            t = self.expr_peek(e.obj)[1]
            ci = t.x if isinstance(t, Meta) and t.kind == "script" else t
            if isinstance(ci, ClassInfo):   # Script.CONST, Autoload.CONST
                r = self.resolve_member(ci, e.name, want_self=False)
                if r is not None and r[0] == "const":
                    return self.kconst(r, e, depth)
                return None
        if k == "attr" or k == "index":
            b = self.kres(e.obj, depth + 1)
            if b is None:
                return None
            if k == "attr":
                x = A.Node("attr", e.line, obj=b[0], name=e.name)
                key = e.name
            else:
                key = const_eval(e.idx) if e.idx.k != "str" else e.idx.v
                if isinstance(key, bool) or not isinstance(key, (int, str)):
                    return None
                x = A.Node("index", e.line, obj=b[0], idx=e.idx)
            if b[1] == "res":
                return x, "res", x
            v = None
            if b[2].k == "array":
                if isinstance(key, int) and -len(b[2].items) <= key < len(b[2].items):
                    v = b[2].items[key]
            else:
                for kx, vx in b[2].items:
                    if (kx.v if kx.k in ("str", "sname") else const_eval(kx)) == key:
                        v = vx
            r = self.kres(v, depth + 1)
            return (x, r[1], r[2]) if r is not None else None
        return None

    def kconst(self, r, e, depth):
        if r is None or r[0] != "const":
            return None
        saved, self.fn = self.fn, Fn(r[1], static=True)
        try:
            v = self.kres(r[2].v, depth + 1)
        finally:
            self.fn = saved
        return (e, v[1], v[2]) if v is not None else None

    def kfold(self, e):
        if self.kf_off or self.fn is None or e is self.kf_skip or (self.major != 4 and e.obj.k != "call"):   # 3.x folds only preload("x.tres").text itself
            return None
        done = self.kfolds.get(id(e))
        if done is not None:
            return "KF.%s" % done[0], done[3]
        b = self.kres(e.obj)
        if b is None or b[1] != "res":
            return None
        x = self.kres(e)
        if x is None:
            return None
        x, live = x[0], None
        before = collections.OrderedDict(self.kfolds)
        saved, self.fn, self.kf_skip = (self.fn, self.kf_skip), Fn(self.fn.cls, static=True), x
        try:
            code, t = self.expr(x)   # x.obj is a fold of its own: N.d.gems with no "gems" yet looks it up in the N.d of the load
            oc, ot = self.expr(x.obj)
            # G.kfold must hear of a value that is not there: no plain field / slot reads
            if x.k == "index" and ot in ARRAY_TYPES:
                live, code = code, "%s(%s, %s)" % (self.h("aget"), oc, self.expr(x.idx)[0])
            elif x.k == "attr" and x.name in ("x", "y") and ot not in VALUE_TYPES:
                live, code = code, self.getp_call(oc, x.name)
        finally:
            self.fn, self.kf_skip = saved
        if isinstance(t, (Meta, SigT, MethT)) or t == "Callable":
            self.kfolds = before
            return None
        live = str(live) if live is not None and str(live) != str(code) else None
        key = "k%d" % (len(self.kfolds) + 1)
        self.kfolds[id(e)] = (key, str(code), live, t, (e, x))
        return "KF.%s" % key, t

    # ---- attribute read
    def e_attr(self, e):
        name = e.name
        kf = self.kfold(e)
        if kf is not None:
            return kf
        oc, ot = self.expr(e.obj)
        if isinstance(ot, Meta):
            return self.meta_attr(oc, ot, name)
        if isinstance(ot, SigT):
            return "G.Callable(%s, %s)" % (oc, lstr(name)), "Callable"   # a method as a value: sig.emit.call_deferred(1)
        if e.obj.k == "self":
            r = self.resolve_member(self.ci_for_fn(), name)
            if r is not None:
                self._bare = False
                try:
                    return self.desc_value(r, "self", name)
                finally:
                    self._bare = True
            return self.getp_call("self", name), None
        if ot in VALUE_TYPES:
            if isinstance(oc, V2C) and oc.pure and name in ("x", "y"):
                # (a - b).x: just that component, no temporary Vector2
                return (oc.xs if name == "x" else oc.ys), "float"
            if isinstance(oc, NGet) and name in COMPS.get(ot, ()) and oc.getter not in STORED:
                return "%s(%s, %s, %s)" % (self.h("gf"), oc.obj, lstr(oc.getter), lstr(name)), "float"
            if ot in ("Vector2", "Vector2i") and name in ("x", "y") and e.obj.k == "attr" and e.obj.name in ("size", "position"):
                # rect.size.x / rect.position.y: the Rect2 field itself (x, y, w, h), no temporary Vector2
                sfx = "." + e.obj.name
                if oc.endswith(sfx) and self.expr_peek(e.obj.obj)[1] in ("Rect2", "Rect2i"):
                    f = {"size": {"x": "w", "y": "h"}, "position": {"x": "x", "y": "y"}}[e.obj.name][name]
                    return "%s.%s" % (oc[:-len(sfx)], f), self.component_type(ot, name)
            return "%s.%s" % (oc, name) if ok_ident(name) else "%s[%s]" % (oc, lstr(name)), self.component_type(ot, name) or self.api.bprop(ot, name)
        if ot == "Dictionary":
            return "%s(%s, %s)" % (self.h("dget"), oc, lstr(name)), None
        if isinstance(ot, ClassInfo):
            r = self.resolve_member(ot, name)
            if r is not None:
                self._bare = False
                try:
                    return self.desc_value(r, self.paren_obj(oc), name, scene=isinstance(ot, SceneCI))
                finally:
                    self._bare = True
            return self.getp_call(oc, name), None
        if isinstance(ot, str) and self.api.is_native(ot):
            p = self.api.prop(ot, name)
            if p is not None:
                return self.native_get(self.paren_obj(oc), name, p, str(ot) if isinstance(ot, SceneNative) else rt_store_any(ot)), p[0]
            if self.api.signal(ot, name) is not None:
                n4 = RN.signal(name) if self.major == 3 else name
                return "G.Signal(%s, %s)" % (oc, lstr(n4)), SigT(oc, n4)
            if self.api.method(ot, name) is not None:
                return "G.Callable(%s, %s)" % (oc, lstr(self.mname(name, ot))), "Callable"
            c = self.api.const(ot, name)   # class constant through an instance (`tween.TRANS_QUART`)
            if c is not None and not isinstance(c, tuple):
                return lnum(c), "int"
            self.missing["%s.%s" % (ot, name)] += 1
        if ot in ARRAY_TYPES or ot in STRING_TYPES:
            self.missing["%s.%s" % (ot, name)] += 1
        if isinstance(oc, GetP) and ot is None and name in ("x", "y", "r", "g", "b", "a"):
            return "%s(%s, %s, %s)" % (self.h("pf"), oc.obj, lstr(oc.key), lstr(name)), None
        dv = self.data_var(ot, name)
        if dv is not None:
            return field(self.paren_obj(oc), name), self.fixed_type(dv)
        return self.read_field_unknown(self.paren_obj(oc), name), None

    @staticmethod
    def paren_obj(oc):
        if ok_ident(oc) or oc.endswith(")") and not oc.startswith("("):
            return oc
        if oc.startswith('"') or oc.startswith("{"):
            return "(%s)" % oc
        return oc if all(ch.isalnum() or ch in "._:" for ch in oc) else "(%s)" % oc

    def meta_attr(self, oc, mt, name):
        kind = mt.kind
        if kind == "enum":
            if name in mt.x:
                return lnum(mt.x[name]), "int"
            return "%s(%s, %s)" % (self.h("dget"), oc, lstr(name)), None
        if kind == "script":
            ci = mt.x
            r = self.resolve_member(ci, name, want_self=False)
            if r is None:
                return field(oc, name), None
            if r[0] == "var" and not r[2].static:
                raise EmitError("instance var %s through the class" % name)
            if r[0] == "func":
                return "G.Callable(%s, %s)" % (oc, lstr(name)), "Callable"
            return self.desc_value(r, oc, name)
        if kind == "native":
            c = self.api.const(mt.x, name)
            if c is not None:
                if isinstance(c, tuple):
                    items = []
                    for k2, v2 in c[1].items():
                        items += [lstr(k2), lnum(v2)]
                    return "%s{%s, n=%d}" % (self.h("D"), ", ".join(items), len(c[1])), Meta("enum", c[1])
                return lnum(c), "int"
            self.missing["%s.%s" % (mt.x, name)] += 1
            return field(oc, name), None
        if kind == "builtin":
            t = mt.x
            if t == "Color" and self.major == 3 and name.islower():
                name = RN.color(name)
            c = self.api.bconst(t, name)
            if c is not None:
                if isinstance(c, (int, float)):
                    return lnum(c), "int"
                return "%s.%s" % (self.builtin_code(t), name), t
            self.missing["%s.%s" % (t, name)] += 1
            return "%s.%s" % (self.builtin_code(t), name), None
        if kind == "singleton":
            if self.major == 3 and (mt.x, name) in RN.SINGLETON_PROPS:
                return "G.g3.sget(%s, %s)" % (lstr(mt.x), lstr(name)), None
            p = self.api.prop(mt.x, name)
            if p is not None:
                return self.native_get(oc, name, p), p[0]
            c = self.api.const(mt.x, name)
            if c is not None and not isinstance(c, tuple):
                return lnum(c), "int"
            if self.api.signal(mt.x, name) is not None:
                if RN.cls(mt.x) == "RenderingServer" and name in RN.RS_SIGNALS:
                    oc, name = "G.tree", RN.RS_SIGNALS[name]
                return "G.Signal(%s, %s)" % (oc, lstr(name)), SigT(oc, name)
            self.missing["%s.%s" % (mt.x, name)] += 1
            return self.getp_call(oc, name), None
        raise EmitError("meta attr")

    def builtin_code(self, t):
        if t in VCTOR:
            return self.h(VCTOR[t])
        if t in STRING_TYPES:
            return self.h("S")
        return "G.T(%s)" % lstr(t)

    # ---- index
    def e_index(self, e):
        kf = self.kfold(e)
        if kf is not None:
            return kf
        oc, ot = self.expr(e.obj)
        ic, it = self.expr(e.idx)
        if isinstance(ot, Meta) and ot.kind == "enum":
            return "%s(%s, %s)" % (self.h("dget"), oc, ic), "int"
        if ot in ARRAY_TYPES:
            lit = const_eval(e.idx)
            et = self.elem_type(ot) or self.data_elem(e.obj)
            if isinstance(lit, int) and lit >= 0:
                return "%s[%d]" % (self.paren_obj(oc), lit + 1), et
            if e.idx.k == "name":
                loc = self.lookup_local(e.idx.id)
                if loc is not None and loc.nonneg:
                    return "%s[%s + 1]" % (self.paren_obj(oc), ic), et
            return "%s(%s, %s)" % (self.h("aget"), oc, ic), et
        if ot == "Dictionary":
            return "%s(%s, %s)" % (self.h("dget"), oc, ic), None
        it2 = "String" if ot in STRING_TYPES else ({"Vector2": "float", "Vector2i": "int", "Color": "float"}.get(ot) if isinstance(ot, str) else None)
        return "%s(%s, %s)" % (self.h("iget"), oc, ic), it2

    # ---- literals
    def e_array(self, e):
        items = [self.pool_value(x, *self.expr(x)) for x in e.items]
        return "%s{%s%sn=%d%s}" % (self.h("A"), ", ".join(items), ", " if items else "", len(items), self.kind_marks(e.items)), "Array"

    def kind_marks(self, items):
        """`, fk="\\n<i>=<value>\\n.."`: elements written as an integral float or a StringName (runtime: string.lua fkat)"""
        if self.major == 3:
            return ""
        m = []
        for i, x in enumerate(items):
            if x.k == "sname":
                m.append("%d=%s" % (i + 1, x.v))
            elif self.shallow_num(x):
                v = const_eval(x)
                if isinstance(v, float) and v and v == int(v) and abs(v) < 1e6:
                    m.append("%d=%d" % (i + 1, v))
                elif isinstance(v, float) and v == 0:
                    m.append("%d=0" % (i + 1))
        return ", fk=%s" % lstr("\n" + "\n".join(m) + "\n") if m else ""

    @staticmethod
    def shallow_num(x):
        while x.k == "un" and x.op == "-":
            x = x.e
        return x.k == "num" and x.isf

    def e_dict(self, e):
        items = []
        for kx, vx in e.items:
            items.append(self.expr_code(kx))
            items.append(self.pool_value(vx, *self.expr(vx)))
        sk = [kx.v for kx, _ in e.items if kx.k == "sname"] if self.major == 4 else []
        marks = (", sk=%s" % lstr("\n" + "\n".join(sk) + "\n") if sk else "") + self.kind_marks([vx for _, vx in e.items])
        return "%s{%s%sn=%d%s}" % (self.h("D"), ", ".join(items), ", " if items else "", len(e.items), marks), "Dictionary"

    def e_getnode(self, e):
        if self.fn is not None and self.fn.static:
            raise EmitError("$node in static function")
        return "self:get_node(%s)" % lstr(e.path), self.getnode_type(e.path)

    def getnode_type(self, path):
        """static type of a literal get_node path in this class's code, from the scenes that own the script (scenes.py)"""
        t = self.p.scenes.path_type(self.ci_for_fn(), path) if path else None
        self.stats["getnode_typed" if t is not None else "getnode_dynamic"] += 1
        if isinstance(t, str):
            return SceneNative(t)
        if isinstance(t, ClassInfo):
            return SceneCI.of(t)
        return t if t is not None else OBJ

    @staticmethod
    def lit_getnode(e):
        """literal path of `$P`, `get_node("P")`, `self.get_node("P")`, else None"""
        if e is None:
            return None
        if e.k == "getnode":
            return e.path
        if e.k in ("call", "mcall") and (e.fn if e.k == "call" else e.name) == "get_node" and len(e.args) == 1 \
                and e.args[0].k in ("str", "npath") and (e.k == "call" or e.obj.k == "self"):
            return e.args[0].v
        return None

    # ---- operators
    def e_un(self, e):
        if e.op == "not":
            return "(not %s)" % self.cond(e.e), "bool"
        code, t = self.expr(e.e)
        if e.op == "-":
            if isinstance(code, V2C):
                return v2c("(-%s)" % code.xs, "(-%s)" % code.ys, code.pure), t
            return ("(-%s)" % code if t in NUM_TYPES or t in VALUE_TYPES else Arith("(-%s)" % code)), t
        if e.op == "~":
            return "G.bnot(%s)" % code, "int"
        raise EmitError("unary %s" % e.op)

    def e_bin(self, e):
        op = e.op
        if op in ("and", "or"):
            return "(%s %s %s)" % (self.cond(e.a), op, self.short_cond(e.b)), "bool"
        if op == "%" and e.a.k == "call" and e.a.fn == "randi" and not e.a.args and self.lookup_local("randi") is None:
            # randi() is a 32-bit int (not exact as a float): the runtime does the modulo on the exact value
            return "%s.randi_mod(%s)" % (self.h("gs"), self.expr_code(e.b)), "int"
        if op == "%" and e.a.k == "mcall" and e.a.name == "randi" and not e.a.args:
            # rng.randi() % n (RandomNumberGenerator): the same exact modulo on the instance's draw
            return "%s.randi_mod_on(%s, %s)" % (self.h("gs"), self.expr_code(e.a.obj), self.expr_code(e.b)), "int"
        ac, at = self.expr(e.a)
        bc, bt = self.expr(e.b)
        if op in ("in", "not in"):
            bc = self.const_array(e.b, bc)
        return self.binop(op, ac, at, bc, bt)

    def short_cond(self, e):
        """rhs of and/or: must not hoist pre-statements out of the short circuit"""
        saved = self.pre
        self.pre = []
        c = self.cond(e)
        pre = self.pre
        self.pre = saved
        if pre:
            body = "\n".join(pre)
            return "(function() %s return %s end)()" % (body, c)
        return c

    def v2parts(self, code, t):
        """(xs, ys, pure) of a Vector2 operand for component folding, or None (materialized value: plain Lua op)"""
        if isinstance(code, V2C):
            return code.xs, code.ys, code.pure
        if t == "Vector2" and REF_CHAIN.match(code) and code not in LUA_KW:
            return "%s.x" % code, "%s.y" % code, True
        return None

    def v2fold(self, op, ac, at, bc, bt):
        """Vector2 (op) Vector2 / number with known types -> V2C (one allocation for the whole chain), else None.
        Same float ops per component as value.lua's V2 metamethods; operands are only reordered/duplicated when pure."""
        if "Vector2" not in (at, bt):
            return None
        pa = self.v2parts(ac, at) if at == "Vector2" else None
        pb = self.v2parts(bc, bt) if bt == "Vector2" else None
        if op in ("+", "-"):    # beside a Vector2 there can only be another one: a variable of unknown type is read as its components
            if at is None and REF_CHAIN.match(ac) and ac not in LUA_KW:
                pa, at = self.v2parts(ac, "Vector2"), "Vector2"
            elif bt is None and REF_CHAIN.match(bc) and bc not in LUA_KW:
                pb, bt = self.v2parts(bc, "Vector2"), "Vector2"
        if at == "Vector2" and bt == "Vector2":
            if pa is None or pb is None or op not in ("+", "-", "*", "/") or not (reorderable(pa) and reorderable(pb)):
                return None
            return v2c("(%s %s %s)" % (pa[0], op, pb[0]), "(%s %s %s)" % (pa[1], op, pb[1]), pa[2] and pb[2])
        if op not in ("*", "/"):
            return None
        if at == "Vector2" and bt in NUM_TYPES and pa is not None:
            if not lua_pure(bc) or not (pa[2] or SIMPLE_OPERAND.match(bc)):
                return None
            return v2c("(%s %s %s)" % (pa[0], op, bc), "(%s %s %s)" % (pa[1], op, bc), pa[2])
        if bt == "Vector2" and at in NUM_TYPES and pb is not None:
            if not lua_pure(ac) or not (pb[2] or SIMPLE_OPERAND.match(ac)):
                return None
            return v2c("(%s %s %s)" % (ac, op, pb[0]), "(%s %s %s)" % (ac, op, pb[1]), True)
        return None

    def binop(self, op, ac, at, bc, bt):
        if op in ("+", "-", "*", "/"):
            f = self.v2fold(op, ac, at, bc, bt)
            if f is not None:
                self.h("v2")
                return f, "Vector2"
        num = at in NUM_TYPES and bt in NUM_TYPES
        if op in ("==", "!="):
            lop = "==" if op == "==" else "~="
            # o.k == x with x a local/literal: one geteq call (x has no side effects, so evaluating it before the read is the same)
            g, x = (ac, bc) if isinstance(ac, GetP) else (bc, ac) if isinstance(bc, GetP) else (None, None)
            if g is not None and not isinstance(x, GetP) and SIMPLE_OPERAND.match(x) and x not in LUA_KW - {"nil", "true", "false"}:
                c = "%s(%s, %s, %s)" % (self.h("geteq"), g.obj, lstr(g.key), x)
                return (c if op == "==" else "(not %s)" % c), "bool"
            if at == "null" or bt == "null":
                return "(%s %s %s)" % (ac, lop, bc), "bool"
            return "(%s %s %s)" % (ac, lop, bc), "bool"
        if op in ("<", ">", "<=", ">="):
            return "(%s %s %s)" % (ac, op, bc), "bool"
        if op in ("in", "not in"):
            c = "G.has(%s, %s)" % (bc, ac)
            return (c if op == "in" else "(not %s)" % c), "bool"
        if op == "+":
            if num:
                return "(%s + %s)" % (ac, bc), ("float" if "float" in (at, bt) else "int")
            if at in STRING_TYPES or bt in STRING_TYPES:
                return "(%s .. %s)" % (self.strify(ac, at), self.strify(bc, bt)), "String"
            if at in VALUE_TYPES or bt in VALUE_TYPES:
                return "(%s + %s)" % (ac, bc), (at if at in VALUE_TYPES else bt)
            if (at in NUM_TYPES and bt is None) or (bt in NUM_TYPES and at is None):
                return Arith("(%s + %s)" % (ac, bc)), None
            if (isinstance(ac, Arith) and (bt is None or bt in NUM_TYPES)) or (isinstance(bc, Arith) and (at is None or at in NUM_TYPES)):
                return Arith("(%s + %s)" % (ac, bc)), None
            return "%s(%s, %s)" % (self.h("add"), ac, bc), (at if at == bt and at in ARRAY_TYPES else None)
        if op in ("-", "*"):
            if num:
                return "(%s %s %s)" % (ac, op, bc), ("float" if "float" in (at, bt) else "int")
            rt = at if at in VALUE_TYPES else (bt if bt in VALUE_TYPES else None)
            if op == "*" and at in XFORM3 and bt in ("Vector3", "AABB", "Plane", "PackedVector3Array"):
                rt = bt   # Basis/Transform3D/Quaternion * Vector3 (and Transform3D * AABB/Plane/array)
            elif op == "*" and at == "Vector3" and bt in XFORM3:
                rt = "Vector3"   # inverse xform
            return ("(%s %s %s)" % (ac, op, bc) if rt else Arith("(%s %s %s)" % (ac, op, bc))), rt
        if op == "/":
            if at == "int" and bt == "int":
                return "%s(%s, %s)" % (self.h("idiv"), ac, bc), "int"
            if num:
                return "(%s / %s)" % (ac, bc), "float"
            if at in VALUE_TYPES:
                return "(%s / %s)" % (ac, bc), at
            self.stats["ambiguous_div"] += 1
            return Arith("(%s / %s)" % (ac, bc)), None
        if op == "%":
            if at in STRING_TYPES:
                return "G.fmt(%s, %s)" % (ac, self.fmt_args(bc, bt)), "String"
            if at == "int" and bt == "int":
                return "%s(%s, %s)" % (self.h("fmod"), ac, bc), "int"
            if num:
                return "%s(%s, %s)" % (self.h("fmod"), ac, bc), "float"
            return "G.mod(%s, %s)" % (ac, self.fmt_args(bc, bt)), None
        if op == "**":
            return "(%s ^ %s)" % (ac, bc), ("int" if at == "int" and bt == "int" else "float" if num else None)
        if op in ("&", "|", "^", "<<", ">>"):
            f = {"&": "band", "|": "bor", "^": "bxor", "<<": "shl", ">>": "shr"}[op]
            return "G.%s(%s, %s)" % (f, ac, bc), "int"
        raise EmitError("operator %s" % op)

    def fmt_args(self, bc, bt):
        return bc

    def strify(self, c, t):
        if t in STRING_TYPES:
            return c
        if t == "float":
            return "%s(%s)" % (self.h("strf"), c)
        return "%s(%s)" % (self.h("str"), c)

    def printarg(self, c, t):
        if t == "float":
            return "%s(%s)" % (self.h("strf"), c)
        return c

    def parg(self, a):
        """print/str argument; a loop variable over an array prints like the element it came from (2.0, not 2)"""
        c, t = self.expr(a)
        if t is None and a.k == "name":
            loc = self.lookup_local(a.id)
            if loc is not None and loc.src is not None and loc.src[2] is self.fn:
                return "G.fkstr(%s, %s, %s)" % (c, loc.src[0], loc.src[1])
        return self.printarg(c, t)

    def e_tern(self, e):
        cc = self.cond(e.c)
        saved = self.pre
        self.pre = []
        ac, at = self.expr(e.a)
        bc, bt = self.expr(e.b)
        pre = self.pre
        self.pre = saved
        t = at if at == bt else (("float" if {at, bt} == {"int", "float"} else None))
        if not pre and (at in TRUTHY_SAFE or e.a.k in ("num", "str", "array", "dict") or (e.a.k == "bool" and e.a.v)):
            return "(%s and %s or %s)" % (cc, ac, bc), t
        return "(function() %s if %s then return %s end return %s end)()" % ("\n".join(pre), cc, ac, bc), t

    def typeref(self, tname):
        """(code, kind) for a type used by is/as"""
        t = norm_type(tname)
        if t is None or t == OBJ:
            base = tname.split("[", 1)[0]
            if base in ("Variant", ""):
                return "nil", None
            t = RN.cls(base) if self.major == 3 else base
        if t in BUILTIN_NAMES or t in ARRAY_TYPES or t in NUM_TYPES or t == "bool":
            return lstr(t), t
        if self.is_enum_type(tname):   # `x as HorizontalAlignment` / `as MyEnum` / `as Control.SizeFlags`: an int
            return lstr("int"), "int"
        parts = tname.split(".")
        r = self.lookup_local(parts[0]) and None
        r = self.resolve(parts[0]) if self.lookup_local(parts[0]) is None else None
        if r is not None and r[0] == "class":
            ci = r[1]
            for p in parts[1:]:
                if p in ci.inner:
                    ci = ci.inner[p]
            return self.class_code(ci), ci
        if r is not None and r[0] == "const":
            pre = self.preload_target(r[2].v)
            if pre is not None:
                return self.class_code(pre), pre
        if self.api.is_native(parts[0]):
            n4 = self.api.native_name(parts[0])
            return lstr(n4), n4
        if r is not None and r[0] == "autoload":
            return "nil", None
        self.missing["type:" + tname] += 1
        return lstr(tname), None

    def listed_type(self, p):
        """the type get_method_list names for an argument: an enum is an int, `:= 3` has the type of its literal"""
        if not p.t:
            d = p.d if p.f.get("infer") else None
            t = {"num": "int", "str": "String", "sname": "StringName", "bool": "bool", "array": "Array", "dict": "Dictionary"}.get(d.k, "") if d is not None else ""
            return "float" if t == "int" and d.isf else t
        return self.listed_name(p.t)

    @staticmethod
    def listed_return(f):
        """a function without a return type: void when no return of its own (a lambda's is not) has a value"""
        return "" if any(x.k == "return" and x.e is not None for x in walk_nodes(f.body, "lambda")) else "void"

    def listed_name(self, t):
        """a declared type as C.__margs has it; an enum is "int/" + the name Godot gives it (Side, Control.SizeFlags, Hero.Mood, res://x.gd.Mood)"""
        e = self.enum_type(t) if re.match(r"[A-Za-z_][\w.]*$", t) else None
        return "int/" + e if e else t.replace(" ", "")

    def is_enum_type(self, tname):
        return self.enum_type(tname) is not None

    def enum_type(self, tname, depth=0):
        """global enum (HorizontalAlignment), user enum (Alignment, Cls.Alignment, Cls.Inner.Alignment, also of a base or an outer
        class), native class enum (Control.SizeFlags) or a const naming one -> its full name, None: not an enum"""
        def native(cls, name):   # named after the class that declares it
            db, c = self.api._db_for(cls)
            owner = [b for b in (db.bases(c) if db is not None else []) if name in db.classes[b].get("enums", {})]
            return "%s.%s" % (owner[0] if owner else cls, name)
        parts = tname.split(".")
        if self.lookup_local(parts[0]) is not None:
            return None
        r = self.resolve(parts[0])
        for i in range(len(parts)):
            if r is not None and r[0] == "const" and r[2].v is not None:   # const E = Cls.State, const C = preload("c.gd")
                pre = self.preload_target(r[2].v)
                if pre is not None:
                    r = ("class", pre)
                else:
                    d = dotted(r[2].v)
                    return self.enum_type(".".join([d] + parts[i + 1:]), depth + 1) if depth < 4 and d is not None else None
            if i == len(parts) - 1:
                if r is None or r[0] not in ("enum", "native_enum", "global_enum"):
                    return None
                if r[0] == "global_enum":
                    return r[1]
                if r[0] == "native_enum":
                    return native(r[1], parts[i])
                ci, inner = r[1], []
                while ci.outer is not None:
                    inner.insert(0, ci.node.name)
                    ci = ci.outer
                return ".".join([ci.class_name or ci.res] + inner + [parts[i]])
            if r is None:
                return None
            if r[0] == "autoload":   # `var r: Constants.Rarity`, Constants = a script or scene of [autoload] without a class_name
                t = self.autoload_type(r[2])
                if not isinstance(t, ClassInfo):
                    return None
                r = ("class", t)
            if r[0] == "native":
                c = self.api.const(r[1], parts[i + 1])
                return native(r[1], parts[i + 1]) if i == len(parts) - 2 and isinstance(c, tuple) and c[0] == "enum" else None
            if r[0] != "class":
                return None
            r = self.resolve_member(r[1], parts[i + 1])
        return None

    def e_istype(self, e):
        code, vt = self.expr(e.e)
        if isinstance(e.t, str):
            tc, tk = self.typeref(e.t)
        else:   # 3.x `x is preload("res://a.gd")` / `x is some_script`
            pre = self.preload_target(e.t)
            tc, tk = (self.class_code(pre), pre) if pre is not None else (self.expr(e.t)[0], None)
        if isinstance(vt, str) and vt in BUILTIN_NAMES | NUM_TYPES | {"bool"} and tk in BUILTIN_NAMES | NUM_TYPES | {"bool"}:
            # one Lua number type: int vs float (and other builtin checks) are decided from the static type
            same = vt == tk or (tk in STRING_TYPES and vt in STRING_TYPES and False)
            return ("true" if same != e.neg else "false"), "bool"
        c = "G.is(%s, %s)" % (code, tc)
        return ("(not %s)" % c if e.neg else c), "bool"

    def e_cast(self, e):
        code, t = self.expr(e.e)
        tc, tk = self.typeref(e.t)
        if tk == t and t is not None and not isinstance(t, SceneNative):
            return code, t
        if tk == "bool":
            return self.to_bool(code, t, e.e), tk
        return "G.as(%s, %s)" % (code, tc), tk

    def e_await(self, e):
        if not (self.fn and self.fn.coro):
            self.stats["await_outside_coro"] += 1
        code, t = self.expr(e.e)
        rt = t.x if isinstance(t, Meta) else None
        return "G.await(%s)" % code, None

    def e_lambda(self, e):
        coro = self.is_coro(e.body)
        parent = self.fn
        fn = Fn(parent.cls if parent else self.ci, static=parent.static if parent else False, coro=coro, lam_parent=parent, name=e.name)
        fn.ret = e.ret if self.major == 4 else None
        # capture-by-value copies for outer locals that get reassigned
        copies = []
        free = self.free_names(e)
        for nm in sorted(free):
            loc = self.lookup_local(nm)
            if loc is None:
                continue
            if parent is not None and parent.assigned.get(nm, 0) > 0:
                cp = self.tmp("cap")
                copies.append((nm, cp, loc))
        mark = len(self.lines)
        saved_ind, saved_pre = self.ind, self.pre
        self.fn = fn
        self.ind = 1
        self.pre = None
        for nm, cp, loc in copies:
            fn.scopes[0][nm] = Local(cp, loc.t)
        fn.scopes.append({})
        self.scan_assigns(e.body, fn)
        fn._body = e.body
        pnames = self.bind_params(e.params)
        # Godot: every call starts again from the captured value
        for nm, cp, loc in copies:
            if fn.assigned.get(nm, 0) > 0 and nm not in fn.scopes[-1]:
                self.w("local %s = %s" % (self.declare(nm, loc.t), cp))
        if e.name:
            self.declare(e.name, "Callable")
        self.emit_param_defaults(e.params, pnames)
        self.block(e.body, newscope=False)
        if not e.body or e.body[-1].k != "return":
            self.w("return nil")
        body = self.lines[mark:]
        del self.lines[mark:]
        self.fn, self.ind, self.pre = parent, saved_ind, saved_pre
        fcode = "function(%s)\n%s\nend" % (", ".join(pnames), "\n".join(body))
        if coro:
            fcode = "G.coro(%s)" % fcode
        if copies:
            if self.pre is not None:
                for nm, cp, loc in copies:
                    self.pre.append("local %s = %s" % (cp, loc.lua))
            else:
                fcode = "(function(%s) return %s end)(%s)" % (", ".join(cp for _, cp, _ in copies), fcode, ", ".join(loc.lua for _, _, loc in copies))
        if e.name:
            # named lambda may call itself: bind a local first
            v = self.tmp("lam")
            if self.pre is not None:
                self.pre.append("local %s" % v)
                self.pre.append("%s = G.Callable(%s)" % (v, fcode.replace("\n", "\n")))
                return v, "Callable"
        return "G.Callable(%s)" % fcode, "Callable"

    def free_names(self, e):
        out = set()

        def visit(n):
            if isinstance(n, A.Node):
                if n.k == "name":
                    out.add(n.id)
                if n.k == "assign" and n.target.k == "name":
                    out.add(n.target.id)
                for v in n.f.values():
                    visit(v)
            elif isinstance(n, (list, tuple)):
                for x in n:
                    visit(x)
        visit(e.body)
        return out

    # ------------------------------------------------------------ calls
    def args(self, args, params=None):
        out = []
        for i, a in enumerate(args):
            want = None
            if params and i < len(params):
                want = norm_type(params[i][1]) if isinstance(params[i], (list, tuple)) and len(params[i]) > 1 else None
                if want == "bool" and isinstance(params[i], list):   # engine functions take a bool as it comes (a script function, a tuple here, converts itself)
                    out.append(self.typed_code(a, want))
                    continue
            out.append(self.expr_code(a, want=want if want in ("float",) else None))
        return out

    def e_call(self, e):
        name = e.fn
        special = getattr(self, "c_" + name, None)
        r = self.resolve(name, called=True)
        loc = self.lookup_local(name)
        if loc is not None and special is None and (r is None or r[0] not in ("func", "native_method", "builtin")) \
                and self.api.global_func(name) is None:
            # functions have their own namespace: `var accept = ..; accept()` calls the method. A local is called only when nothing else fits
            return "%s:call(%s)" % (loc.lua, ", ".join(self.args(e.args))), None
        if r is not None and r[0] in ("func",):
            owner, f = r[1], r[2]
            a = self.args(e.args, [(p.name, p.t) for p in f.params])
            rt = norm_type(f.ret) if f.ret else None
            if self.is_coro(f.body):
                rt = None
            if f.static:
                return "%s(%s)" % (field(self.class_code(owner), name), ", ".join(a)), rt
            if self.fn is not None and self.fn.static:
                raise EmitError("instance method %s called from a static function" % name)
            return self.method_call("self", name, a), rt
        if r is not None and r[0] == "native_method":
            nat, m = r[1], r[2]
            mn = self.mname(name, nat)
            if self.major == 3 and name in ("move_and_slide", "move_and_slide_with_snap", "move_and_collide"):
                return "G.g3.%s(self%s)" % (name, "".join(", " + x for x in self.args(e.args))), m[0]
            if name in ("emit_signal",) and e.args:
                return self.emit_call("self", e.args), None
            if name in ("connect", "disconnect", "is_connected") and e.args:
                return self.connect_call("self", name, e.args), ("bool" if name == "is_connected" else None)
            if name == "get_node" and self.fn is not None and not self.fn.static:
                lp = self.lit_getnode(e)
                return "self:get_node(%s)" % ", ".join(self.args(e.args)), (self.getnode_type(lp) if lp is not None else OBJ)
            if name in ("call", "callv", "call_deferred") and False:
                pass
            return self.method_call("self", mn, self.args(e.args, m[1])), m[0]
        if r is not None and r[0] == "builtin":
            return self.ctor(r[1], e.args)
        if r is not None and r[0] in ("class", "native"):
            raise EmitError("calling a class %s" % name)
        if special is not None:
            v = special(e)
            if v is not None:
                return v
        gf = self.api.global_func(name)
        if name == "typeof" and len(e.args) == 1:
            c, t = self.expr_peek(e.args[0])
            tid = self.type_id(t)
            if tid is not None:
                return lnum(tid), "int"
        if gf is not None:
            g4 = RN.gfunc(name) if self.major == 3 else name
            a = self.args(e.args, gf[1])
            if g4 == "var_to_str" and len(e.args) == 1 and self.expr_peek(e.args[0])[1] == "float":
                return "%s.var_to_str(%s, true)" % (self.h("gs"), a[0]), "String"
            if gf[0] is None and g4 in NUMVAR_FUNCS and e.args:
                ts = [self.expr_peek(x)[1] for x in e.args[:NUMVAR_FUNCS[g4]]]
                rt = None
                if all(t == "int" for t in ts):
                    rt = "int"
                elif all(t in NUM_TYPES for t in ts) and "float" in ts and (g4 not in ("min", "max") or all(t == "float" for t in ts)):
                    rt = "float"    # min/max return the picked arg itself: float only when every arg is
                elif len(set(ts)) == 1 and ts[0] in VALUE_TYPES:
                    rt = ts[0]
                if self.major == 3 and name in RN.G3_FUNCS:
                    return "G.g3.%s(%s)" % (name, ", ".join(a)), rt
                if g4 in ("min", "max") and len(a) == 2 and all(t in NUM_TYPES for t in ts):
                    # two numbers: minf/maxf (same a < b and a or b pick, no vararg / value-type checks)
                    return "%s.%sf(%s)" % (self.h("gs"), g4, ", ".join(a)), rt
                return "%s.%s(%s)" % (self.h("gs"), g4, ", ".join(a)), rt
            if self.major == 3 and name in RN.G3_FUNCS:
                return "G.g3.%s(%s)" % (name, ", ".join(a)), gf[0]
            return "%s.%s(%s)" % (self.h("gs"), g4, ", ".join(a)), gf[0]
        if name in ("Color8", "ColorN", "funcref", "dict2inst", "inst2dict", "parse_json", "to_json"):
            return "G.g3.%s(%s)" % (name, ", ".join(self.args(e.args))), None
        # unknown function: treat as a method on self (runtime error if missing), report it
        self.missing["call:" + name] += 1
        if self.fn is not None and self.fn.static:
            return "G.call(%s, %s%s)" % (self.class_code(self.ci_for_fn()), lstr(name), "".join(", " + x for x in self.args(e.args))), None
        return self.method_call("self", name, self.args(e.args)), None

    def type_id(self, t):
        """Variant.Type id of a static type (G3 ids for Godot 3), or None"""
        if not isinstance(t, str) or t == "null":
            return 0 if t == "null" else None
        g4 = {"bool": "BOOL", "int": "INT", "float": "FLOAT", "String": "STRING", "Vector2": "VECTOR2", "Vector2i": "VECTOR2I",
              "Rect2": "RECT2", "Rect2i": "RECT2I", "Transform2D": "TRANSFORM2D", "Color": "COLOR", "StringName": "STRING_NAME",
              "NodePath": "NODE_PATH", "Callable": "CALLABLE", "Signal": "SIGNAL", "Dictionary": "DICTIONARY", "Array": "ARRAY",
              "PackedByteArray": "PACKED_BYTE_ARRAY", "PackedInt32Array": "PACKED_INT32_ARRAY", "PackedInt64Array": "PACKED_INT64_ARRAY",
              "PackedFloat32Array": "PACKED_FLOAT32_ARRAY", "PackedFloat64Array": "PACKED_FLOAT64_ARRAY",
              "PackedStringArray": "PACKED_STRING_ARRAY", "PackedVector2Array": "PACKED_VECTOR2_ARRAY", "PackedColorArray": "PACKED_COLOR_ARRAY"}
        g3 = {"FLOAT": "REAL", "PACKED_BYTE_ARRAY": "RAW_ARRAY", "PACKED_INT32_ARRAY": "INT_ARRAY", "PACKED_FLOAT32_ARRAY": "REAL_ARRAY",
              "PACKED_STRING_ARRAY": "STRING_ARRAY", "PACKED_VECTOR2_ARRAY": "VECTOR2_ARRAY", "PACKED_COLOR_ARRAY": "COLOR_ARRAY",
              "TRANSFORM2D": "TRANSFORM2D"}
        n = g4.get(t)
        if n is None:
            return None
        if self.major == 3:
            if n in ("VECTOR2I", "RECT2I", "STRING_NAME", "CALLABLE", "SIGNAL", "PACKED_INT64_ARRAY", "PACKED_FLOAT64_ARRAY"):
                return None
            n = g3.get(n, n)
        v = self.api.global_const("TYPE_" + n)
        return v if isinstance(v, int) else None

    def method_call(self, obj, name, args):
        if ok_ident(name):
            return "%s:%s(%s)" % (self.paren_obj(obj), name, ", ".join(args))
        # method named like a Lua keyword (func end(), and(), ...): call through G.call (G.callm never existed)
        return "G.call(%s, %s%s)" % (obj, lstr(name), "".join(", " + a for a in args))

    def emit_call(self, obj, args):
        return "%s(%s)" % (self.h("emit"), ", ".join([obj] + self.args(args)))

    def connect_call(self, obj, name, args):
        a = self.args(args)
        if self.major == 3:
            if name == "connect" and len(a) >= 3:
                return "G.g3.connect(%s)" % ", ".join([obj] + a)
            if name in ("disconnect", "is_connected") and len(a) >= 3:
                return "G.g3.%s(%s)" % (name, ", ".join([obj] + a))
        return "G.%s(%s)" % (name, ", ".join([obj] + a))

    # global helpers with special lowering (return None to fall through)
    def c_print(self, e):
        out = []
        for a in e.args:
            out.append(self.parg(a))
        return "%s.print(%s)" % (self.h("gs"), ", ".join(out)), "void"

    def c_prints(self, e):
        out = [self.printarg(*self.expr(a)) for a in e.args]
        return "%s.prints(%s)" % (self.h("gs"), ", ".join(out)), "void"

    def c_printt(self, e):
        out = [self.printarg(*self.expr(a)) for a in e.args]
        return "%s.printt(%s)" % (self.h("gs"), ", ".join(out)), "void"

    def c_printerr(self, e):
        out = [self.printarg(*self.expr(a)) for a in e.args]
        return "%s.printerr(%s)" % (self.h("gs"), ", ".join(out)), "void"

    def c_str(self, e):
        out = [self.parg(a) for a in e.args]
        if self.major == 3:
            return "G.g3.str(%s)" % ", ".join(out), "String"
        if len(e.args) == 1:
            c, t = self.expr(e.args[0])
            if t == "float":
                return "%s(%s)" % (self.h("strf"), c), "String"
            if t in STRING_TYPES:
                return c, "String"
            if out[0].startswith("G.fkstr("):
                return out[0], "String"
        return "%s(%s)" % (self.h("str"), ", ".join(out)), "String"

    def c_len(self, e):
        if len(e.args) != 1:
            return None
        c, t = self.expr(e.args[0])
        if t in ARRAY_TYPES:
            return "%s.n" % self.paren_obj(c), "int"
        if t in STRING_TYPES:
            return "%s.length(%s)" % (self.h("S"), c), "int"
        return "G.len(%s)" % c, "int"

    def c_range(self, e):
        return "%s.range(%s)" % (self.h("gs"), ", ".join(self.args(e.args))), "Array"

    def c_preload(self, e):
        if len(e.args) == 1 and e.args[0].k == "str":
            res = self.p.resolve_res(e.args[0].v, self.ci.res)
            if res.endswith(".gd"):
                tgt = self.p.load(res)
                if tgt is not None:
                    return self.class_code(tgt), Meta("script", tgt)
            return "G.preload(%s)" % lstr(res), ("PackedScene" if res.endswith((".tscn", ".scn")) else None)
        return "G.load(%s)" % ", ".join(self.args(e.args)), None

    def c_load(self, e):
        if len(e.args) == 1 and e.args[0].k == "str":
            res = self.p.resolve_res(e.args[0].v, self.ci.res)
            return "G.load(%s)" % lstr(res), ("PackedScene" if res.endswith((".tscn", ".scn")) else None)
        return "G.load(%s)" % ", ".join(self.args(e.args)), None

    def c_is_instance_valid(self, e):
        return "G.valid(%s)" % ", ".join(self.args(e.args)), "bool"

    def c_yield(self, e):
        if self.major != 3:
            return None
        if not e.args:
            return "G.await()", None
        a = self.args(e.args)
        if len(a) == 2:
            if a[0] == "G.S.RenderingServer" and e.args[1].k == "str" and e.args[1].v in RN.RS_SIGNALS:
                a = ["G.tree", lstr(RN.RS_SIGNALS[e.args[1].v])]
            return "G.await(G.Signal(%s, %s))" % (a[0], a[1]), None
        return "G.await(%s)" % a[0], None

    def c_funcref(self, e):
        return "G.Callable(%s)" % ", ".join(self.args(e.args)), "Callable"

    def c_int(self, e):
        return self.ctor("int", e.args)

    def c_float(self, e):
        return self.ctor("float", e.args)

    def c_bool(self, e):
        return self.ctor("bool", e.args)

    def c_assert(self, e):
        return "%s.assert(%s)" % (self.h("gs"), ", ".join(self.cond(a) if i == 0 else self.expr_code(a) for i, a in enumerate(e.args))), "void"

    def ctor(self, t, args):
        a = self.args(args)
        if t in VCTOR:
            # Vector2(x, y): the raw constructor (G.v2), no callable-class __call + argument dispatch
            if t == "Vector2" and len(a) == 2:
                self.h("v2")
                return v2c(a[0], a[1], lua_pure(a[0]) and lua_pure(a[1])), t
            return "%s(%s)" % (self.h("v2" if t == "Vector2" and len(a) == 2 else VCTOR[t]), ", ".join(a)), t
        if t == "int":
            if len(args) == 1:
                c, at = self.expr(args[0])
                if at == "int":
                    return c, "int"
            return "G.int(%s)" % ", ".join(a), "int"
        if t == "float":
            if len(args) == 1:
                c, at = self.expr(args[0])
                if at in NUM_TYPES:
                    return c, "float"
            return "G.float(%s)" % ", ".join(a), "float"
        if t == "bool":
            return "G.bool(%s)" % ", ".join(a), "bool"
        if t in STRING_TYPES:
            if not a:
                return '""', t
            return "G.String(%s)" % ", ".join(a), t
        if t in ARRAY_TYPES:
            if not a:
                return self.empty_array(t), t
            if self.is_pool(t) and len(a) == 1:
                a.append(lstr(PACKED_TAG[t]))     # the tag makes it a value for untyped holders (G.pool_own, G.iter)
            return "G.Array_from(%s)" % ", ".join(a), t
        if t == "Dictionary":
            if not a:
                return "%s{n=0}" % self.h("D"), t
            return "G.Dict_from(%s)" % ", ".join(a), t
        if t == "Callable":
            return "G.Callable(%s)" % ", ".join(a), "Callable"
        if t == "Signal":
            return "G.Signal(%s)" % ", ".join(a), "Signal"
        self.missing["ctor:" + t] += 1
        return "G.ctor(%s%s)" % (lstr(t), "".join(", " + x for x in a)), t

    def e_supercall(self, e):
        ci = self.ci_for_fn()
        f = self.fn
        while f is not None and f.lam_parent is not None:
            f = f.lam_parent
        name = e.name or (f.name if f is not None and f.name else "_init")
        a = self.args(e.args)
        if self.fn is not None and self.fn.static:
            raise EmitError("super in a static function")
        if ci.base_script is not None:
            f = ci.base_script.find("funcs", name)
            if f is not None:
                return "%s.%s(%s)" % (self.class_code(ci.base_script), name, ", ".join(["self"] + a)) if ok_ident(name) else \
                    "G.super(%s, %s, %s)" % (self.class_code(ci.base_script), lstr(name), ", ".join(["self"] + a)), None
            return "G.super(%s, %s, %s)" % (self.class_code(ci.base_script), lstr(self.mname(name)), ", ".join(["self"] + a)), None
        return "G.super(%s, %s, %s)" % (self.native_code(ci.native_root()), lstr(self.mname(name, ci.native_root())), ", ".join(["self"] + a)), None

    def data_elem(self, e):
        """element type of an Array[T] whose T is a data class (data_class), else None"""
        t = self.arr_elem(e)
        return t if self.data_class(t) is not None else None

    def arr_elem(self, e):
        """element type T of a variable declared Array[T] (by name, or a member of an object of a known script), None: not known"""
        t = r = None
        if e.k == "name":
            loc = self.lookup_local(e.id)
            if loc is not None:
                t = loc.et
            else:
                r = self.resolve(e.id)
        elif e.k == "attr":
            ot = self.expr_type(e.obj)
            if isinstance(ot, ClassInfo):
                r = self.resolve_member(ot, e.name, want_self=True)
            elif self.data_class(ot) is not None:
                r = self.resolve_member(self.data_class(ot), e.name, want_self=False)
        if r is not None and r[0] == "var":
            t = r[2].decl_t
        return norm_type(t[6:-1].strip()) if isinstance(t, str) and t.startswith("Array[") else None

    def e_mcall(self, e):
        name = e.name
        ob = e.obj
        # signal methods: hit.emit(), obj.sig.connect(), ...
        oc, ot = self.expr(ob)
        if isinstance(ot, SigT):
            a = self.args(e.args)
            if name == "emit":
                return "%s(%s)" % (self.h("emit"), ", ".join([ot.obj, lstr(ot.name)] + a)), None
            if name in ("connect", "disconnect", "is_connected"):
                return "G.%s(%s)" % (name, ", ".join([ot.obj, lstr(ot.name)] + a)), ("bool" if name == "is_connected" else "int")
            return "%s:%s(%s)" % (self.paren_obj(oc), name, ", ".join(a)), None
        if isinstance(ot, Meta):
            return self.meta_call(oc, ot, name, e.args)
        po = self.paren_obj(oc)
        if self.major == 3 and ((name == "slice" and ot not in STRING_TYPES and not isinstance(ot, ClassInfo)) or (name == "right" and (ot in STRING_TYPES or ot is None))):
            return "G.g3.%s(%s)" % (name, ", ".join([oc] + self.args(e.args))), ot
        if ot in STRING_TYPES:
            mn = self.mname(name, "String")
            bm = self.api.bmethod("String", mn)
            if bm is None:
                self.missing["String." + mn] += 1
            return "%s(%s)" % (field(self.h("S"), mn), ", ".join([oc] + self.args(e.args))), (bm[0] if bm else None)
        if self.major == 3 and ot == "Transform2D" and name in ("xform", "basis_xform"):
            return "(%s * %s)" % (po, self.args(e.args)[0]) if name == "xform" else "%s:basis_xform(%s)" % (po, self.args(e.args)[0]), None
        if self.major == 3 and ot == "Transform2D" and name in ("xform_inv", "basis_xform_inv"):
            return "G.g3.%s(%s, %s)" % (name, oc, self.args(e.args)[0]), None
        if self.major == 3 and name == "join" and ot in ARRAY_TYPES:
            return "%s(%s)" % (field(self.h("S"), "join"), ", ".join(self.args(e.args) + [oc])), "String"
        if self.major == 3 and name == "sort_custom" and len(e.args) == 2:
            a = self.args(e.args)
            return "%s:sort_custom(G.Callable(%s, %s))" % (po, a[0], a[1]), "void"
        if ot in ARRAY_TYPES or ot == "Dictionary" or ot in VALUE_TYPES or ot in ("Callable", "Signal"):
            owner = "Array" if ot in ARRAY_TYPES else ot
            mn = self.mname(name, owner)
            if ot == "Vector2":
                r = self.v2_method(mn, oc, e.args)
                if r is not None:
                    return r
            if mn in ("size", "is_empty") and not e.args and self.known_array(ob, ot):
                return ("%s.n" % po, "int") if mn == "size" else ("(%s.n == 0)" % po, "bool")
            bm = self.api.bmethod(ot, mn)
            if bm is None and ot != "Callable":
                self.missing["%s.%s" % (ot, mn)] += 1

            rt = bm[0] if bm else None
            if ot in ARRAY_TYPES and mn in ("duplicate", "slice", "filter") and rt == "Array":
                rt = ot
            if ot in ARRAY_TYPES and mn in ("pop_back", "pop_front", "front", "back", "pick_random", "pop_at", "max", "min"):
                rt = self.elem_type(ot) or self.data_elem(ob)
            a = self.args(e.args, bm[1] if bm else None)
            if self.major == 4 and ot == "Array" and mn == "resize" and len(a) == 1:   # Array[T]: new slots hold T's empty value
                d = self.type_default(self.arr_elem(ob))
                if d != "nil":
                    a.append("function() return %s end" % d)
            if self.major == 3 and ot == "Array" and mn in ("append", "push_back", "push_front", "insert", "set", "fill"):
                a = [self.pool_value(x, c, self.expr_type(x)) for x, c in zip(e.args, a)] + a[len(e.args):]
            return self.method_call(oc, mn, a), rt
        if isinstance(ot, ClassInfo):
            r = self.resolve_member(ot, name, want_self=False, called=True)
            if r is not None and r[0] == "func":
                f = r[2]
                rt = None if self.is_coro(f.body) else (norm_type(f.ret) if f.ret else None)
                a = self.args(e.args, [(p.name, p.t) for p in f.params])
                if f.static:
                    return "%s(%s)" % (field(self.class_code(r[1]), name), ", ".join(a)), rt
                return self.method_call(oc, name, a), rt
            if r is not None and r[0] == "native_method":
                code, rt = self.native_mcall(oc, r[1], name, e.args, r[2])
                if name == "get_node" and ob.k == "self" and self.lit_getnode(e) is not None:
                    rt = self.getnode_type(self.lit_getnode(e))
                return code, rt
            if r is not None and r[0] in ("var",):
                vt = self.var_type(r[2])
                vc, _ = self.desc_value(r, po, r[2].name)
                if name in ("call", "callv"):
                    return "%s:%s(%s)" % (self.paren_obj(vc), name, ", ".join(self.args(e.args))), None
            if name in ("emit_signal",):
                return self.emit_call(oc, e.args), None
            if name in ("connect", "disconnect", "is_connected"):
                return self.connect_call(oc, name, e.args), None
            self.missing["%s.%s" % (ot.name, name)] += 1
            return self.method_call(oc, name, self.args(e.args)), None
        if isinstance(ot, str) and self.api.is_native(ot):
            m = self.api.method(ot, name)
            if m is not None:
                return self.native_mcall(oc, ot, name, e.args, m)
            self.missing["%s.%s" % (ot, name)] += 1
        # unknown receiver type
        if name == "emit_signal" and e.args:
            return self.emit_call(oc, e.args), None
        if name in ("connect", "disconnect", "is_connected") and self.major == 3 and len(e.args) >= 3:
            return self.connect_call(oc, name, e.args), None
        if self.major == 3:
            if name in ("move_and_slide", "move_and_slide_with_snap"):
                return "G.g3.%s(%s)" % (name, ", ".join([oc] + self.args(e.args))), "Vector2"
            nn = self.mname(name)
            if nn != name and self.p.scenes is not None and name in self.p.scenes.user_funcs():
                # a project script declares `name` too: decide at run time by the object's class
                return "G.callr(%s)" % ", ".join([oc, lstr(name), lstr(nn)] + self.args(e.args)), self.guess_ret(nn)
            name = nn
        return self.method_call(oc, name, self.args(e.args, self.facts().native_params(name))), self.guess_ret(name)

    def guess_ret(self, name):
        return {"length": None, "size": "int", "is_empty": "bool", "has": "bool", "get_child_count": "int"}.get(name)

    def native_mcall(self, oc, nat, name, args, m):
        mn = self.mname(name, nat)
        if self.major == 3 and name in ("move_and_slide", "move_and_slide_with_snap", "move_and_collide"):
            return "G.g3.%s(%s)" % (name, ", ".join([oc] + self.args(args))), m[0]
        if name == "emit_signal" and args:
            return self.emit_call(oc, args), None
        if name in ("connect", "disconnect", "is_connected") and args:
            return self.connect_call(oc, name, args), None
        rt = m[0]
        if name == "instantiate" or mn == "instantiate":
            rt = OBJ
        code = self.method_call(oc, mn, self.args(args, m[1]))
        if not args and mn.startswith("get_") and ok_ident(mn):
            code = self.nget(code, self.paren_obj(oc), mn, rt)
        return code, rt

    def meta_call(self, oc, mt, name, args):
        kind = mt.kind
        if kind == "script":
            ci = mt.x
            if name == "new":
                return "G.new(%s)" % ", ".join([oc] + self.args(args)), ci
            r = self.resolve_member(ci, name, want_self=False, called=True)
            if r is not None and r[0] == "func":
                f = r[2]
                return "%s(%s)" % (field(self.class_code(r[1]), name), ", ".join(self.args(args, [(p.name, p.t) for p in f.params]))), \
                    (None if self.is_coro(f.body) else norm_type(f.ret) if f.ret else None)
            if r is not None and r[0] == "enum":
                return "%s:%s(%s)" % (field(self.class_code(r[1]), r[2].name), name, ", ".join(self.args(args))), None
            self.missing["%s.%s" % (ci.name, name)] += 1
            return "%s(%s)" % (field(oc, name), ", ".join(self.args(args))), None
        if kind == "native":
            if name == "new":
                return "G.new(%s)" % ", ".join([oc] + self.args(args)), mt.x
            m = self.api.method(mt.x, name)
            if m is None:
                self.missing["%s.%s" % (mt.x, name)] += 1
            return "%s(%s)" % (field(oc, self.mname(name, mt.x)), ", ".join(self.args(args))), (m[0] if m else None)
        if kind == "singleton":
            sname = mt.x
            if self.major == 3 and (sname, name) in RN.SINGLETON_FUNCS:
                s2, m2 = RN.SINGLETON_FUNCS[(sname, name)]
                if s2 == "G3":
                    return "G.g3.%s(%s)" % (m2, ", ".join(self.args(args))), None
                m = self.api.db4.method(s2, m2)
                return "G.S.%s:%s(%s)" % (s2, m2, ", ".join(self.args(args))), None
            m = self.api.method(sname, name)
            if m is None:
                self.missing["%s.%s" % (sname, name)] += 1
            mn, a = self.mname(name, sname), self.args(args, m[1] if m else None)
            if RN.cls(sname) == "RenderingServer":
                if name in ("connect", "disconnect", "is_connected"):
                    if args and args[0].k == "str" and args[0].v in RN.RS_SIGNALS:
                        oc, a[0] = "G.tree", lstr(RN.RS_SIGNALS[args[0].v])
                elif mn not in RN.RS_METHODS:
                    return "G.call(%s)" % ", ".join([oc, lstr(mn)] + a), (m[0] if m else None)
            return "%s:%s(%s)" % (oc, mn, ", ".join(a)), (m[0] if m else None)
        if kind == "builtin":
            t = mt.x
            bm = self.api.bmethod(t, name)
            if bm is None:
                self.missing["%s.%s" % (t, name)] += 1
            return "%s(%s)" % (field(self.builtin_code(t), self.mname(name, t)), ", ".join(self.args(args))), (bm[0] if bm else None)
        if kind == "enum":
            return "%s:%s(%s)" % (self.paren_obj(oc), name, ", ".join(self.args(args))), None
        raise EmitError("meta call")


def emit_module(proj, ci):
    em = Emitter(proj, ci)
    code = em.module()
    return code, em
