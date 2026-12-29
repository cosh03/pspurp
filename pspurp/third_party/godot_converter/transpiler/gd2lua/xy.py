"""Vector2 / Color properties without temporaries, lists that are only read, sure bools (mixin of emit.Emitter).

1. Chains: `player.global_position - global_position + Vector2(0, -8)`. Each property read of a chain becomes two numbers
   (`local _x1, _y1 = vxy(self, "get_global_position")`, by name pxy(player, "global_position")), hoisted in front of the
   statement; binop folds the chain into component pairs (V2C) and a native setter takes them as numbers (sxy). Hoisting moves the
   reads forward, so plan() marks only reads that are always evaluated and have nothing before them in the statement that could
   change what they read (script functions, unknown or non-const methods, properties with a script getter), and only when the whole
   chain folds (else the reads stay where they are).
   A read of unknown type counts as a Vector2 only as an operand of + or - beside a Vector2: GDScript has no other operand
   there; pxy fails for nil, freed nodes and other types as the operator did.
2. One component: `modulate.a` -> gf(o, "get_modulate", "a"); `modulate.a = v` -> cset(..).
3. A list from get_nodes_in_group() that the function only reads is the runtime's kept list (_group_ro): never written to, a
   change of the group in the middle of a loop makes a new one, as Godot's copy would show it.
4. sure_bool(): calls whose every possible target returns a bool need no truthy(). In Lua 0 is true, so whatever counts as a bool must
   hold true or false: to_bool() converts a value where Godot does, on its way into a bool (variables, members, constants, parameters,
   loop variables, `as bool`, in 4.x also results of `-> bool` functions and accessors; writes by name: __bools, G.set). What Godot
   leaves as it is has no type here and stays with truthy(): results of functions in 3.x (declared or not), a 4.x function without a
   type that overrides a `-> bool` one, functions that can end without a return (nil).
The G.* helpers: runtime/lua/core/class.lua (Lua), runtime/c/fastnode.c (C)."""
import re

from . import gdast as A
from .api import STRING_TYPES, VALUE_TYPES, ARRAY_TYPES, OBJ
from .luagen import field, lstr
from .mutscan import READONLY
from .project import ClassInfo


class GetP(str):
    """code of a getp(obj, "key") read; binop turns `getp(o, k) == x` into geteq(o, k, x) (one runtime call)"""
    __slots__ = ("obj", "key")


class NGet(str):
    """code obj:getter() of a native property of type Vector2 or Color"""
    __slots__ = ("obj", "getter")


class V2C(str):
    """code of a Vector2 arithmetic result kept as two component expressions: its text is the materialized v2(xs, ys), so
    any consumer still sees one Vector2; binop folds V2C operands into new component pairs, so a chain like
    `a + s * (b - c) * dt` allocates one Vector2 instead of one per operator. pure: xs/ys have no calls (reorderable)."""
    __slots__ = ("xs", "ys", "pure")


class V2M(str):
    """code of a Vector2 that a runtime helper can also give as two results (multi): vnorm(x, y), vlim(n, x, y)"""
    __slots__ = ("multi",)


class SetC(str):
    """new value of a Color property with one component changed (its text builds the Color); native_set writes only that one"""
    __slots__ = ("obj", "getter", "comp", "val")


def v2c(xs, ys, pure):
    c = V2C("v2(%s, %s)" % (xs, ys))
    c.xs, c.ys, c.pure = xs, ys, pure
    return c


def v2m(text, multi):
    c = V2M(text)
    c.multi = multi
    return c


REF_CHAIN = re.compile(r'^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$')
# getters of stored values (physics.lua prop): they answer the stored Vector2 itself, a component read makes nothing
STORED = frozenset("get_velocity get_target_position get_linear_velocity get_up_direction get_constant_linear_velocity "
                   "get_gravity_direction get_constant_force".split())
V2FN = {"length": 0, "length_squared": 0, "normalized": 0, "limit_length": 0, "distance_to": 1, "distance_squared_to": 1,
        "dot": 1, "direction_to": 1}
COMPS = {"Vector2": ("x", "y"), "Color": ("r", "g", "b", "a")}
# global functions that may run script code
RUNS_CODE = frozenset("load preload yield funcref call_deferred instance_from_id weakref assert".split())
ARITH = ("+", "-", "*", "/")
RO_METHODS = frozenset("size empty is_empty has find rfind count front back".split())
HOT_ROOTS = ("_process", "_physics_process", "_integrate_forces", "_draw")
QUIET = frozenset("v2 gf idiv fmod vlen vsq G.int G.float".split())
CALLS = re.compile(r'([\w.:]*)\s*\(')
STRINGS = re.compile(r'"(?:[^"\\]|\\.)*"')
NUM = r'(?:-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|\(-\d+(?:\.\d+)?(?:[eE][-+]?\d+)?\))'
CONST_VALUE = re.compile(r'(?<![\w.])(v2|Col)\((%s(?:, %s)*)\)' % (NUM, NUM))
CONST_ITEM = re.compile(r'^(?:%s|"(?:[^"\\]|\\.)*"|true|false)$' % NUM)


def quiet(code):
    """Lua code that runs no script code and changes nothing: numbers, fields, native component reads, math"""
    c = STRINGS.sub('""', code)
    if "function" in c or "{" in c or ".." in c:
        return False
    return all(f in ("", "and", "or", "not") or f in QUIET or f.startswith("gs.") for f in CALLS.findall(c))


def walk_nodes(x, skip=None):
    """skip: a kind of node that is left out with all that is in it"""
    if isinstance(x, A.Node):
        if x.k == skip:
            return
        yield x
        x = list(x.f.values())
    if isinstance(x, (list, tuple)):
        for v in x:
            yield from walk_nodes(v, skip)


class Facts:
    """what the scripts of the project say about a name, whatever object it is used on"""

    def __init__(self, proj):
        self.p, self.api = proj, proj.api
        self.funcs, self.vars, self.getters, self.nodes = {}, {}, set(), []

        def visit(ci):
            for n, f in ci.funcs.items():
                self.funcs.setdefault(n, []).append(f)
            for n, v in ci.vars.items():
                self.vars.setdefault(n, []).append(v)
                if v.has_accessor:
                    self.getters.add(n)
            self.nodes.append(ci.node)
            for ic in ci.inner.values():
                visit(ic)
        for ci in list(proj.scripts.values()):
            if ci is not None:
                visit(ci)
        if "_get" in self.funcs:   # _get(name) may answer any property the class does not have
            self.getters = None
        self._params, self._nprops = {}, None
        self._bool, self._const, self._writes, self._named, self._frame = {}, {}, None, None, None
        # functions that run every frame, by name: what _process etc. call, and what those call
        self.hot, todo = set(), [n for n in HOT_ROOTS if n in self.funcs]
        while todo:
            n = todo.pop()
            if n in self.hot:
                continue
            self.hot.add(n)
            for f in self.funcs[n]:
                for x in walk_nodes(f.body):
                    m = x.fn if x.k == "call" else x.name if x.k in ("mcall", "supercall") else None
                    if m in self.funcs and m not in self.hot:
                        todo.append(m)

    def getter_free(self, name):
        return self.getters is not None and name not in self.getters

    def code(self):
        """every AST node of the scripts: function bodies, initial values, accessors"""
        for n in self.nodes:
            for f in n.funcs:
                yield from walk_nodes(f.body)
                yield from walk_nodes(f.params)
            for v in n.vars:
                for k in ("v", "set_body", "get_body"):
                    yield from walk_nodes(v.f.get(k))

    def _scan(self):
        self._writes, self._named = {}, set()
        for x in self.code():
            if x.k == "assign" and x.target.k in ("name", "attr"):
                self._writes.setdefault(x.target.id if x.target.k == "name" else x.target.name, []).append((x.op, x.v))
            elif x.k in ("str", "sname", "npath") and isinstance(x.v, str):
                self._named.add(x.v)

    def writes(self, name):
        """(operator, value) of every assignment to that name, on whatever object"""
        if self._writes is None:
            self._scan()
        return self._writes.get(name, [])

    def named(self, name):
        """the name stands in a string: set("name", ..), a tween, call("name")"""
        if self._named is None:
            self._scan()
        return name in self._named

    def frame_float(self):
        """the untyped delta of _process / _physics_process is a float: the engine calls them, and scripts only hand on their own delta
        (or another float). A script that calls _process(1) gives an int, which divides as one"""
        if self._frame is None:
            names = ("_process", "_physics_process")
            self._frame = True
            if any(self.named(n) for n in names):
                self._frame = False
            for n in self.nodes if self._frame else ():
                own = [(f.name if len(f.params) == 1 else None, f.params, f.body) for f in n.funcs]
                own += [(None, [], v.f.get(k)) for v in n.vars for k in ("v", "set_body", "get_body")]
                for fname, params, body in own:
                    hand = fname in names and not any(x.k == "assign" and x.target.k == "name" and x.target.id == params[0].name or
                                                      x.k in ("var", "for", "param", "const") and (x.var if x.k == "for" else x.name) == params[0].name
                                                      for x in walk_nodes(body))
                    called = set()
                    for x in walk_nodes(body):
                        m = x.fn if x.k == "call" else (x.name or fname) if x.k == "supercall" else x.name if x.k == "mcall" else None
                        if m in names:
                            called.add(id(x))
                            a = x.args[0] if len(x.args) == 1 else None
                            if a is None or not (a.k == "num" and a.isf or a.k == "mcall" and a.name.endswith("process_delta_time") or
                                                 a.k == "call" and a.fn.endswith("process_delta_time") or
                                                 hand and a.k == "name" and a.id == params[0].name):
                                self._frame = False
                        elif x.k == "name" and x.id in names or x.k == "attr" and x.name in names:   # (a Callable of it)
                            self._frame = False
        return self._frame

    def native_bool(self, name):
        """True: every native method of that name is declared bool, False: one is not, None: there is none"""
        seen = None
        dbs = [self.api.db4] + ([self.api.db] if self.api.db is not self.api.db4 else [])
        for db in dbs:
            for c in db.classes.values():
                m = c.get("methods", {}).get(name)
                if m is not None:
                    v = m["overloads"][0] if isinstance(m, dict) and "overloads" in m else m
                    if v[0] != "bool":
                        return False
                    seen = True
                for pv in c.get("props", {}).values():
                    if len(pv) > 2 and pv[2] == name:
                        if pv[0] != "bool":
                            return False
                        seen = True
            for b in db.builtins.values():
                m = b.get("methods", {}).get(name)
                if m is not None:
                    if (m["overloads"][0] if isinstance(m, dict) and "overloads" in m else m)[0] != "bool":
                        return False
                    seen = True
        return seen

    def native_bool_prop(self, name):
        """the engine's properties of that name (3.x or 4.x) are all bools; one exists"""
        if self._nprops is None:
            self._nprops = {}
            for db in (self.api.db4, self.api.db):
                for c in db.classes.values():
                    for n, v in c.get("props", {}).items():
                        self._nprops[n] = self._nprops.get(n, True) and v[0] == "bool"
        return self._nprops.get(name, False)

    def native_params(self, name):
        """parameters of a call on an object of unknown type, as far as they are bools: only the engine has methods of that name and
        all of them take one there"""
        r = self._params.get(name)
        if r is None:
            r = None
            if name not in self.funcs:
                for c in self.api.db4.classes.values():
                    m = c.get("methods", {}).get(name)
                    if m is not None:
                        t = [p[1] for p in (m["overloads"][0] if isinstance(m, dict) and "overloads" in m else m)[1]]
                    else:
                        t = next(([pv[0]] for pv in c.get("props", {}).values() if len(pv) > 1 and pv[1] == name), None)
                    if t is not None:
                        r = t if r is None else [a if a == b else None for a, b in zip(r, t)]
            r = self._params[name] = [["", t if t == "bool" else None] for t in r or ()]
        return r

    def bool_prop(self, name):
        """every script variable of that name is declared bool, and so is every native property; one exists"""
        vs = self.vars.get(name, [])
        nat = [v[0] for db in (self.api.db4, self.api.db) for c in db.classes.values() for n, v in c.get("props", {}).items() if n == name]
        return bool(vs or nat) and self.getters is not None and all(v.decl_t == "bool" and self.getter_bool(v) for v in vs) and all(t == "bool" for t in nat)

    def getter_bool(self, vi):
        """what a read of this bool variable gives is a bool: Godot converts nothing after a `get = name` / setget function"""
        return not vi.getter or self.bool_call(vi.getter, vi.getter)

    def bool_call(self, name, name4, busy=()):
        """every function a call of that name can reach, on whatever object, returns a bool (or nothing)"""
        r = self._bool.get(name)
        if r is None:
            if name in busy:
                return False
            nat = self.native_bool(name4)
            fs = self.funcs.get(name, []) + (self.funcs.get(name4, []) if name4 != name else [])
            r = nat is not False and (nat or bool(fs)) and all(self.bool_func(f, busy + (name,)) for f in fs)
            if r or not busy:
                self._bool[name] = r
        return r

    def bool_func(self, f, busy):
        body = list(walk_nodes(f.body))
        if any(x.k == "await" or (x.k == "call" and x.fn == "yield") for x in body):
            return False
        if f.ret and (f.ret != "bool" or self.p.major == 4):
            return f.ret == "bool"      # (4.x converts the result, 3.x hands on what the function returns)
        if any(x.k == "lambda" for x in body) or not self.returns(f.body):
            return False
        own = {x.var if x.k == "for" else x.name for x in body + list(f.params) if x.k in ("var", "const", "param", "for")}
        return all(x.e is not None and self.bool_expr(x.e, busy, own) for x in body if x.k == "return")

    def returns(self, body):
        """this block always ends in a return: a function that runs out gives nil"""
        s = body[-1] if body else None
        if s is None or s.k != "if":
            return s is not None and s.k == "return"
        return bool(s.els) and self.returns(s.els) and all(self.returns(b) for _, b in s.branches)

    def bool_expr(self, e, busy, own=()):
        if e.k in ("bool", "istype"):
            return True
        if e.k == "un":
            return e.op == "not"
        if e.k == "bin":
            return e.op in ("and", "or", "==", "!=", "<", ">", "<=", ">=", "in", "not in")
        if e.k == "tern":
            return self.bool_expr(e.a, busy, own) and self.bool_expr(e.b, busy, own)
        if e.k == "name" or e.k == "attr" and e.obj.k == "self":
            n = e.id if e.k == "name" else e.name
            # (getters first: one that returns its own variable, `func get_on(): return on`, would ask about itself without end)
            return n in self.vars and n not in (own if e.k == "name" else ()) and not any(v.getter for v in self.vars[n]) and self.bool_prop(n)
        if e.k == "mcall":
            return self.bool_call(e.name, e.name, busy)
        if e.k == "call" and e.fn in self.funcs:
            return self.bool_call(e.fn, e.fn, busy)
        return False

    def quiet_method(self, name, name4):
        """no script function has that name and every native method of it is const: it changes nothing"""
        r = self._const.get(name)
        if r is None:
            seen, r = False, name not in self.funcs and name4 not in self.funcs and name not in ("get", "get_indexed")   # (_get, script getters)
            for c in self.api.db4.classes.values() if r else ():
                m = c.get("methods", {}).get(name4)
                if m is not None:
                    seen = True
                    v = m["overloads"][0] if isinstance(m, dict) and "overloads" in m else m
                    r = r and len(v) > 2 and "c" in v[2]
                elif any(len(pv) > 2 and pv[2] == name4 for pv in c.get("props", {}).values()):
                    seen = True
            r = self._const[name] = r and (seen or name in READONLY)
        return r


class XYPlan:
    """mixin: marks (AST node ids) for the reads that go to numbers and the lists that are only read"""

    def facts(self):
        f = getattr(self.p, "_facts", None)
        if f is None:
            f = self.p._facts = Facts(self.p)
        return f

    def v2_name(self, key):
        """a native class has a Vector2 property of that name"""
        names = getattr(self.p, "_v2names", None)
        if names is None:
            names = self.p._v2names = {n for db in (self.api.db4, self.api.db) for c in db.classes.values()
                                       for n, v in c.get("props", {}).items() if v[0] == "Vector2"}
        return key in names

    # ---- plan: which reads may move in front of the statement
    def plan(self, *exprs):
        """exprs: what the statement evaluates, in that order"""
        if self.peeking:
            return
        self.calm = True      # nothing evaluated so far can change a property or run script code
        for e in exprs:
            if e is not None:
                self.walk(e, True)

    def is_arith(self, e):
        return (e.k == "bin" and e.op in ARITH or e.k == "un" and e.op == "-") and self.expr_peek(e)[1] == "Vector2"

    def walk(self, e, sure):
        k = e.k
        if k in ("num", "str", "sname", "npath", "bool", "null", "self", "getnode", "super"):
            return
        if k == "name":
            if self.lookup_local(e.id) is None and not self.facts().getter_free(e.id):
                self.calm = False
        elif k == "attr":
            self.walk(e.obj, sure)
            if not self.facts().getter_free(e.name):
                self.calm = False
        elif k == "index":
            self.walk(e.obj, sure)
            self.walk(e.idx, sure)
        elif self.is_arith(e):
            self.mark_chain([e], sure, lambda: getattr(self.expr_peek(e)[0], "pure", False))
        elif k == "bin":
            self.walk(e.a, sure)
            self.walk(e.b, sure and e.op not in ("and", "or"))
        elif k in ("un", "cast", "istype"):
            self.walk(e.e, sure)
        elif k == "tern":
            self.walk(e.c, sure)
            self.walk(e.a, False)
            self.walk(e.b, False)
        elif k == "array":
            for x in e.items:
                self.walk(x, sure)
        elif k == "call":
            for x in e.args:
                self.walk(x, sure)
            r = self.resolve(e.fn, called=True)
            if r is not None and r[0] == "native_method":
                self.calm = self.calm and self.facts().quiet_method(e.fn, self.mname(e.fn, r[1]))
            elif (r is not None and r[0] not in ("builtin", "math")) or e.fn in RUNS_CODE or self.lookup_local(e.fn) is not None \
                    or (r is None and self.api.global_func(e.fn) is None and e.fn not in READONLY and e.fn not in ("str", "len", "int", "float", "bool", "Vector2")):
                self.calm = False
        elif k == "mcall":
            ot = self.expr_type(e.obj)
            n = V2FN.get(self.mname(e.name, "Vector2")) if ot == "Vector2" else None
            if n is not None and len(e.args) >= n and (n or self.is_arith(e.obj)):
                ops = [e.obj] + (e.args[:1] if n else [])
                self.mark_chain(ops, sure, lambda: all(self.v2pure(x) for x in ops), pair=n == 1)
                for x in e.args[n:]:
                    self.walk(x, sure)
                return
            self.walk(e.obj, sure)
            for x in e.args:
                self.walk(x, sure)
            if not (ot in VALUE_TYPES or ot in STRING_TYPES or (ot in ARRAY_TYPES or ot == "Dictionary") and e.name in READONLY):
                self.calm = self.calm and not e.name.startswith("emit") and self.facts().quiet_method(e.name, self.mname(e.name))
        else:   # await, lambda, dictionaries, super calls ...
            self.calm = False

    def v2pure(self, e):
        p = self.v2parts(*self.expr_peek(e))
        return p is not None and p[2]

    def mark_chain(self, roots, sure, folds, pair=False):
        """roots: Vector2 operands; marks their property reads when folds() says that everything becomes numbers then"""
        marks = []

        def leaf(e, unknown):
            free = self.calm and sure
            self.walk(e, sure)
            if not free:
                return
            code, t = self.expr_peek(e)
            if t == "Vector2" and isinstance(code, (NGet, V2M)) or \
                    unknown and t is None and isinstance(code, GetP) and self.v2_name(code.key) and self.facts().getter_free(code.key):
                marks.append(id(e))

        def down(e, unknown):
            if e.k == "un" and e.op == "-":
                down(e.e, False)
            elif e.k == "bin" and e.op in ARITH and self.expr_peek(e)[1] == "Vector2":
                pm = e.op in ("+", "-")
                ta, tb = self.expr_peek(e.a)[1], self.expr_peek(e.b)[1]
                down(e.a, pm and tb == "Vector2")
                down(e.b, pm and ta == "Vector2")
            else:
                leaf(e, unknown)
        down(roots[0], False)
        for r in roots[1:]:
            down(r, pair)
        if marks:
            self.xyok.update(marks)
            if not folds():
                self.xyok.difference_update(marks)

    # ---- emission
    def hoist_xy(self, e, code, t):
        """a marked read: two local numbers in front of the statement"""
        old = self.hoisted.get(id(e))
        if old is not None and self.pre is not None and any(p is old[1] for p in self.pre):
            return old[0], "Vector2"      # (the same expression emitted twice)
        if isinstance(code, NGet):
            call = "%s(%s, %s)" % (self.h("vxy"), code.obj, lstr(code.getter))
        elif isinstance(code, GetP):
            call = "%s(%s, %s)" % (self.h("pxy"), code.obj, lstr(code.key))
        elif isinstance(code, V2M):
            call = code.multi
        else:
            return code, t
        x, y = self.tmp("x"), self.tmp("y")
        line = "local %s, %s = %s" % (x, y, call)
        self.pre.append(line)
        self.nhoist += 1
        c = v2c(x, y, True)
        self.h("v2")
        self.hoisted[id(e)] = (c, line)
        return c, "Vector2"

    def cur_xy(self, code):
        """the present value of a native Vector2 property that is about to be written: two locals, right here"""
        x, y = self.tmp("x"), self.tmp("y")
        self.w("local %s, %s = %s(%s, %s)" % (x, y, self.h("vxy"), code.obj, lstr(code.getter)))
        self.nhoist += 1
        return v2c(x, y, True)

    def v2_method(self, mn, oc, args):
        """(code, type) of a Vector2 method on a value known as components, None = the plain method call"""
        n = V2FN.get(mn)
        if n is None or len(args) != (1 if mn == "limit_length" else n) and not (mn == "limit_length" and not args):
            return None
        a = [self.expr(x) for x in args]
        p = self.v2parts(oc, "Vector2")
        comp = isinstance(oc, V2C)
        if n == 1:
            q = self.v2parts(a[0][0], a[0][1] or "Vector2")
            if p is None or q is None or not (p[2] and q[2]):
                return None
            if mn == "dot":
                if a[0][1] != "Vector2":
                    return None
                return "(%s * %s + %s * %s)" % (p[0], q[0], p[1], q[1]), "float"
            if not (comp or isinstance(a[0][0], V2C)):
                return None
            if mn == "direction_to":
                self.h("v2")
                m = "%s(%s - %s, %s - %s)" % (self.h("vnorm"), q[0], p[0], q[1], p[1])
                return v2m("v2(%s)" % m, m), "Vector2"
            return "%s(%s - %s, %s - %s)" % (self.h("vlen" if mn == "distance_to" else "vsq"), p[0], q[0], p[1], q[1]), "float"
        if comp:
            if mn in ("length", "length_squared"):
                return "%s(%s, %s)" % (self.h("vlen" if mn == "length" else "vsq"), oc.xs, oc.ys), "float"
            xy = "%s, %s" % (oc.xs, oc.ys)
        elif isinstance(oc, V2M):
            xy = oc.multi
        elif isinstance(oc, NGet) and mn in ("normalized", "limit_length"):
            xy = "%s(%s, %s)" % (self.h("vxy"), oc.obj, lstr(oc.getter))
        else:
            return None
        if mn == "normalized":
            m = "%s(%s)" % (self.h("vnorm"), xy)
        elif mn == "limit_length":
            lim = a[0][0] if a else "1"
            if not REF_CHAIN.match(lim) and not re.match("^%s$" % NUM, lim):
                return None
            m = "%s(%s, %s)" % (self.h("vlim"), lim, xy)
        else:
            return None
        self.h("v2")
        return v2m("%s:%s(%s)" % (oc, mn, ", ".join(x[0] for x in a)) if isinstance(oc, NGet) else "v2(%s)" % m, m), "Vector2"

    # ---- lists that are only read
    def mark_ro(self, body):
        """get_nodes_in_group() calls of this function whose list nobody can change or keep"""
        ro, held, uses = self.roset, {}, {}

        def is_group(e):
            return e is not None and e.k in ("mcall", "call") and (e.name if e.k == "mcall" else e.fn) == "get_nodes_in_group" and len(e.args) == 1

        def use(e, ok):
            if e is None:
                return
            if is_group(e) and ok:
                ro.add(id(e))
            elif e.k == "name":
                uses.setdefault(e.id, []).append(ok)

        def visit(n):
            if isinstance(n, A.Node):
                k, skip = n.k, None
                if k == "var" and is_group(n.v) and (n.t is None or n.t == "Array" or n.t.startswith("Array[")):
                    held.setdefault(n.name, []).append(n.v)
                elif k in ("var", "const", "param") and getattr(n, "name", None):
                    held.setdefault(n.name, []).append(None)   # another variable of that name: leave both alone
                if k == "for":
                    use(n.it, True)
                    skip = n.it
                    held.setdefault(n.var, []).append(None)
                elif k == "mcall" and n.name in RO_METHODS:
                    use(n.obj, True)
                    skip = n.obj
                elif k == "index":
                    use(n.obj, True)
                    skip = n.obj
                elif k == "call" and n.fn == "len" and len(n.args) == 1:
                    use(n.args[0], True)
                    skip = n.args[0]
                elif k == "assign" and n.target.k == "index":
                    use(n.target.obj, False)
                elif k == "bin" and n.op in ("in", "not in"):
                    use(n.b, True)
                    skip = n.b
                for v in n.f.values():
                    for x in (v if isinstance(v, (list, tuple)) else (v,)):
                        if x is skip and x is not None:
                            if x.k != "name":
                                visit(x)
                        elif isinstance(x, A.Node) and x.k == "name":
                            use(x, False)
                        else:
                            visit(x)
            elif isinstance(n, (list, tuple)):
                for x in n:
                    if isinstance(x, A.Node) and x.k == "name":
                        use(x, False)
                    else:
                        visit(x)
        visit(body)
        for name, src in held.items():
            if len(src) == 1 and src[0] is not None and all(uses.get(name, [])):
                ro.add(id(src[0]))

    def read_only(self, e, code):
        """a marked get_nodes_in_group() call on the SceneTree: the kept list"""
        if e.k == "mcall" and self.expr_type(e.obj) == "SceneTree":
            return code.replace(":get_nodes_in_group(", ":_group_ro(", 1)
        return code

    def known_array(self, e, t):
        """the value of e is an array for sure, never null: a declared or never otherwise assigned local, a declared member"""
        if t not in ARRAY_TYPES:
            return False
        if e.k in ("mcall", "call"):
            return True
        if e.k == "name":
            if self.lookup_local(e.id) is not None:
                return True
            r = self.resolve(e.id)
            return r is not None and r[0] == "var" and bool(r[2].decl_t)
        return False

    # ---- bools
    def to_bool(self, code, t, e=None):
        """code as a bool: a value (of expression e) on its way into a variable, parameter or result of type bool"""
        if t == "bool" or t is None and e is not None and self.sure_bool(e):
            return code
        return self.truthy(code, t)

    def bool_for(self, obj, name, code, t):
        """the value of `o.name = value` for an o of unknown type. An engine property of that name is a bool: one that may be none is
        converted at run time when o is an object without a variable of its own by that name (G.set converts for those)"""
        return "G.bool_for(%s, %s, %s)" % (obj, lstr(name), code) if t != "bool" and self.facts().native_bool_prop(name) else code

    def setp_line(self, obj, name, code, t):
        return "%s(%s, %s, %s)" % (self.h("setp"), obj, lstr(name), self.bool_for(obj, name, code, t))

    def bool_by_name(self, e):
        """set("disabled", x): the same for a name in a string"""
        a = e.args
        if (e.fn if e.k == "call" else e.name) in ("set", "set_deferred") and len(a) == 2 and a[0].k in ("str", "sname") \
                and self.facts().native_bool_prop(a[0].v) and a[0].v not in self.facts().vars and not self.facts().bool_expr(a[1], ()) \
                and not (e.k == "mcall" and self.expr_type(e.obj) == "Dictionary"):
            e.f["args"] = [a[0], A.Node("call", e.line, fn="bool", args=[a[1]])]

    def bool_params(self, params, pnames):
        """bool parameters convert what they get, as Godot does (0 would be true)"""
        for p, lua in zip(params, pnames):
            if self.lookup_local(p.name).t == "bool":
                self.w("if %s ~= true and %s ~= false then %s = %s(%s) end" % (lua, lua, lua, self.h("truthy"), lua))

    def func_ret(self, ci, f):
        """"bool" when the function converts its result: 4.x `-> bool`; 4.7 also an override without a type"""
        if self.major != 4 or f is None:
            return None
        v = re.match(r"4\.(\d+)", str(self.p.minor or ""))
        c = ci
        while c is not None and not f.ret and v and int(v.group(1)) >= 7 and not f.static:
            c = c.base_script
            g = c.funcs.get(f.name) if c is not None else None
            f = g or f
        return "bool" if f.ret == "bool" else None

    def bool_wrap(self, vi):
        """4.x: name of the function that stands in for a `set = name` function without a bool parameter when somebody else writes the
        variable (Godot converts there; the script's own bare `x = v` goes to the function as it is), None = not needed.
        What a `get = name` function returns is handed out as it is, to everybody (an inline `get:` converts)"""
        if self.major != 4 or not vi.setter or vi.static or self.var_type(vi) != "bool":
            return None
        f = (vi.owner.find("funcs", vi.setter) or (None, None))[1]
        if f is not None and f.params and f.params[0].t == "bool":
            return None
        return "__bset_%s" % vi.name

    def bool_wrappers(self, ci, P):
        for v in ci.node.vars:
            vi = ci.vars[v.name]
            w = self.bool_wrap(vi)
            if w:
                self.w("%s = function(self, v) self[%s](self, %s(v)) end" % (field(P, w), lstr(vi.setter), self.h("truthy")))


    def bool_member(self, vi):
        """an untyped member that only ever gets bools, whoever writes it"""
        f = self.facts()
        return not f.named(vi.name) and all(op == "=" and self.shallow_type_static(v) == "bool" for op, v in f.writes(vi.name))

    def call_type(self, e, t):
        """type of a call: functions of the project may answer that name with something else than the declaration found says"""
        n = e.fn if e.k == "call" else e.name
        if t in ("bool", "int") and n in self.facts().funcs:
            if t == "bool" and not self.facts().bool_call(n, self.mname(n)) or \
                    t == "int" and n in ("size", "get_child_count") and any(f.ret != "int" for f in self.facts().funcs[n]):
                return None
        return t

    def sure_bool(self, e):
        if e.k == "mcall" and e.name not in ("call", "callv", "get", "call_deferred"):
            t = self.expr_type(e.obj)
            if t is None or isinstance(t, ClassInfo) or t == OBJ or isinstance(t, str) and (self.api.is_native(t) or t in self.p.class_names):
                return self.facts().bool_call(e.name, self.mname(e.name))
        if e.k == "call" and e.fn in self.facts().funcs and self.lookup_local(e.fn) is None:
            return self.facts().bool_call(e.fn, e.fn)
        if e.k == "attr":   # (on an object: a Dictionary has other keys)
            t = self.expr_type(e.obj)
            return (t == OBJ or isinstance(t, ClassInfo) or isinstance(t, str) and (self.api.is_native(t) or t in self.p.class_names)) and self.facts().bool_prop(e.name)
        return False

    # ---- constants of functions that run every frame: made once
    def const_array(self, e, code):
        """`x in [1, 2, 3]` in such a function: one table for the script (`in` only reads it)"""
        if self.hot_fn() and e.k == "array" and 0 < len(e.items) <= 64 and code.startswith("A{") and len(self.krefs) < 24:
            items = [self.expr_peek(x)[0] for x in e.items]
            if all(i is not None and CONST_ITEM.match(i) for i in items):
                return self.kref("const:" + code, "G." + code)
        return code

    def hot_fn(self):
        return self.fn is not None and self.fn.name in self.facts().hot

    def const_values(self, mark):
        """Vector2 / Color literals in the lines of such a function (values are never changed in place)"""
        def ref(m):
            before = m.string[:m.start()].rstrip()
            if len(self.krefs) >= 24 or not before or before.endswith(("then", "do", "else", ";")):
                return m.group(0)   # (a literal that is a statement of its own stays a call: a bare name is no Lua statement)
            return self.kref("const:" + m.group(0), {"v2": "G.v2", "Col": "G.C"}[m.group(1)] + "(%s)" % m.group(2))
        for i in range(mark, len(self.lines)):
            s = self.lines[i]
            if ("v2(" in s or "Col(" in s) and not any("v2(" in x or "Col(" in x for x in STRINGS.findall(s)):
                n = CONST_VALUE.sub(ref, s)
                if n != s:
                    if hasattr(s, "gl"):   # (keeps the source line, emit.TLine)
                        gl, n = s.gl, type(s)(n)
                        n.gl = gl
                    self.lines[i] = n
