"""gdparse (lark, G3 or G4 grammar) -> one small AST for both majors.

Node(k, line, **fields). Expression kinds:
  num(v, isf) str(v) sname(v) npath(v) bool(v) null name(id) self super
  attr(obj, name) index(obj, idx) call(fn: name str, args) mcall(obj, name, args) supercall(name|None, args)
  bin(op, a, b)  un(op, e)  tern(c, a, b)  cast(e, t)  istype(e, t, neg)  await(e)
  array(items) dict(items=[(k, v)]) lambda(name, params, ret, body) getnode(path, unique)
Statements: var(name, t, v, infer) const(name, t, v) expr(e) assign(target, op, v) if(branches=[(c, body)], els)
  while(c, body) for(var, t, it, body) match(e, branches=[(pats, guard, body)]) return(e) break continue pass
Patterns: plit(e) pbind(name) pwild prest parr(items) pdict(items=[(kexpr, pat|None)])
Class: cls(name, extends, class_name, tool, signals, enums, consts, vars, funcs, inner, line)
"""
import ast as pyast
import re

from lark import Token, Tree


class Node:
    __slots__ = ("k", "line", "f", "ty")

    def __init__(self, k, line=0, **f):
        self.k, self.line, self.f, self.ty = k, line, f, None

    def __getattr__(self, n):
        try:
            return self.f[n]
        except KeyError:
            raise AttributeError(n)

    def __repr__(self):
        return "%s(%s)" % (self.k, ", ".join("%s=%r" % kv for kv in self.f.items()))


class ConvError(Exception):
    pass


PUNCT = {"(", ")", ",", ".", ":", "[", "]", "{", "}", "=", "->", ";"}


def line_of(t):
    if isinstance(t, Token):
        return t.line or 0
    m = getattr(t, "meta", None)
    try:
        return m.line
    except Exception:
        for c in t.children:
            l = line_of(c)
            if l:
                return l
        return 0


def kids(t):
    out = []
    for c in t.children:
        if isinstance(c, Tree) and c.data == "trailing_comma":
            continue
        if isinstance(c, Token) and c.type != "NAME" and c.value in PUNCT and c.type not in ("NUMBER", "REGULAR_STRING", "LONG_STRING"):
            continue
        out.append(c)
    return out


_ESC = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "\\": "\\", "'": "'", '"': '"', "0": "\0"}


def unescape(body):
    out, i, n = [], 0, len(body)
    while i < n:
        c = body[i]
        if c == "\\" and i + 1 < n:
            d = body[i + 1]
            if d in _ESC:
                out.append(_ESC[d]); i += 2; continue
            if d == "u" and i + 5 < n + 1:
                out.append(chr(int(body[i + 2:i + 6], 16))); i += 6; continue
            if d == "U":
                out.append(chr(int(body[i + 2:i + 8], 16))); i += 8; continue
            if d == "\n":
                i += 2; continue
            out.append(d); i += 2; continue
        out.append(c); i += 1
    return "".join(out)


def str_value(tok):
    v = tok.value
    raw = False
    if v[:1] in "rR":
        raw, v = True, v[1:]
    if v[:3] in ('"""', "'''"):
        body = v[3:-3]
    else:
        body = v[1:-1]
    return body if raw else unescape(body)


def num_node(tok):
    v = tok.value.replace("_", "")
    line = tok.line or 0
    if tok.type == "HEX":
        neg = v.startswith("-")
        x = int(v.lstrip("-"), 16)
        return Node("num", line, v=-x if neg else x, isf=False)
    if tok.type == "BIN":
        neg = v.startswith("-")
        x = int(v.lstrip("-")[2:], 2)
        return Node("num", line, v=-x if neg else x, isf=False)
    if re.fullmatch(r"[+-]?\d+", v):
        return Node("num", line, v=int(v), isf=False)
    return Node("num", line, v=float(v), isf=True)


BINOP_RULES = {
    "or_test", "asless_or_test", "and_test", "asless_and_test", "content_test", "asless_content_test",
    "comparison", "asless_comparison", "bitw_or", "asless_bitw_or", "bitw_xor", "asless_bitw_xor",
    "bitw_and", "asless_bitw_and", "shift_expr", "asless_shift_expr", "arith_expr", "asless_arith_expr",
    "mdr_expr", "asless_mdr_expr", "pow_expr", "asless_pow_expr",
}
OPNORM = {"||": "or", "&&": "and", "!": "not"}


class Conv:
    def __init__(self, major):
        self.major = major
        self.after = []   # G3: statements of a one-line body that belong after the compound statement (body())

    # ---------- expressions ----------
    def expr(self, t):
        if isinstance(t, Token):
            return self.token(t)
        d = t.data
        line = line_of(t)
        if d in ("expr", "par_expr", "pattern") and len(kids(t)) == 1:
            return self.expr(kids(t)[0])
        if d == "expr":
            ks = kids(t)
            return self.expr(ks[0])
        if d == "assnmnt_expr":
            raise ConvError("assignment used as an expression (line %d)" % line)
        if d in BINOP_RULES:
            return self.chain(t)
        if d in ("test_expr", "asless_test_expr"):
            ks = kids(t)
            # a if c else b
            return Node("tern", line, a=self.expr(ks[0]), c=self.expr(ks[2]), b=self.expr(ks[4]))
        if d in ("asless_actual_not_test", "not_test"):
            ks = kids(t)
            return Node("un", line, op="not", e=self.expr(ks[-1]))
        if d in ("asless_actual_neg_expr", "neg_expr"):
            ks = kids(t)
            op = ks[0].value
            e = self.expr(ks[-1])
            if op == "+":
                return e
            if e.k == "num":
                return Node("num", line, v=-e.v, isf=e.isf)
            return Node("un", line, op="-", e=e)
        if d in ("asless_actual_bitw_not", "bitw_not"):
            ks = kids(t)
            return Node("un", line, op="~", e=self.expr(ks[-1]))
        if d in ("actual_type_cast", "type_cast"):
            ks = kids(t)
            e = self.expr(ks[0])
            i = 1
            while i < len(ks):
                if isinstance(ks[i], Token) and ks[i].value == "as":
                    e = Node("cast", line, e=e, t=self.typename(ks[i + 1]))
                    i += 2
                else:
                    i += 1
            return e
        if d in ("type_test", "asless_type_test"):
            ks = kids(t)
            e = self.expr(ks[0])
            i = 1
            while i < len(ks):
                op = ks[i].value
                e = Node("istype", line, e=e, t=self.typename(ks[i + 1]), neg=(op != "is"))
                i += 2
            return e
        if d == "await_expr":
            ks = kids(t)
            e = self.expr(ks[-1])
            for _ in range(sum(1 for k in ks if isinstance(k, Token) and k.value == "await")):
                e = Node("await", line, e=e)
            return e
        if d == "standalone_call":
            ks = kids(t)
            sup = isinstance(t.children[0], Token) and t.children[0].value == "."
            name = ks[0].value
            args = [self.expr(a) for a in ks[1:]]
            if sup:
                return Node("supercall", line, name=name, args=args)
            if name == "super":
                return Node("supercall", line, name=None, args=args)
            return Node("call", line, fn=name, args=args)
        if d == "getattr_call":
            ks = kids(t)
            target = self.expr(ks[0])
            args = [self.expr(a) for a in ks[1:]]
            if target.k != "attr":
                raise ConvError("call target is not an attribute (line %d)" % line)
            if target.obj.k == "super":
                return Node("supercall", line, name=target.name, args=args)
            return Node("mcall", line, obj=target.obj, name=target.name, args=args)
        if d == "getattr":
            ks = [k for k in t.children if not (isinstance(k, Token) and k.value == ".")]
            e = self.expr(ks[0])
            for n in ks[1:]:
                e = Node("attr", line, obj=e, name=n.value)
            return e
        if d == "subscr_expr":
            ks = kids(t)
            return Node("index", line, obj=self.expr(ks[0]), idx=self.expr(ks[1]))
        if d == "array":
            return Node("array", line, items=[self.expr(k) for k in kids(t)])
        if d == "dict":
            items = []
            for el in kids(t):
                if el.data == "kv_pair":
                    el = kids(el)[0]
                ks = kids(el)
                if el.data == "eq_dict_element" and hasattr(ks[0], "value"):     # {name = v}: the key is the name
                    items.append((Node("sname", line, v=ks[0].value), self.expr(ks[1])))
                else:
                    items.append((self.expr(ks[0]), self.expr(ks[1])))
            return Node("dict", line, items=items)
        if d == "string":
            return Node("str", line, v=str_value(t.children[0]))
        if d == "rstring":
            return Node("str", line, v=str_value(t.children[0]))
        if d == "node_path":
            return Node("npath", line, v=self.expr(kids(t)[0]).v)
        if d == "string_name":
            return Node("sname", line, v=self.expr(kids(t)[0]).v)
        if d == "get_node":
            k = kids(t)[0]
            if isinstance(k, Tree) and k.data == "unique_node_path":
                return Node("getnode", line, path="%" + self.pathstr(kids(k)[-1]), unique=True)
            return Node("getnode", line, path=self.pathstr(k), unique=False)
        if d == "unique_node_path":
            return Node("getnode", line, path="%" + self.pathstr(kids(t)[-1]), unique=True)
        if d == "lambda":
            return self.lam(t)
        raise ConvError("unsupported expression %s (line %d)" % (d, line))

    def pathstr(self, k):
        if isinstance(k, Token):
            return str_value(k) if k.type in ("REGULAR_STRING", "LONG_STRING") else k.value
        if k.data == "string":
            return str_value(k.children[0])
        vals = [c.value for c in k.children if isinstance(c, Token)]
        # G4 grammar keeps the "/" tokens (!path), G3's path rule drops them: $B/Timer -> "B/Timer"
        return "".join(vals) if "/" in vals else "/".join(vals)

    def token(self, t):
        line = t.line or 0
        ty = t.type
        if ty in ("NUMBER", "HEX", "BIN"):
            return num_node(t)
        if ty in ("NAME", "GET", "SET"):
            v = t.value
            if v == "true":
                return Node("bool", line, v=True)
            if v == "false":
                return Node("bool", line, v=False)
            if v == "null":
                return Node("null", line)
            if v == "self":
                return Node("self", line)
            if v == "super":
                return Node("super", line)
            return Node("name", line, id=v)
        if ty in ("REGULAR_STRING", "LONG_STRING"):
            return Node("str", line, v=str_value(t))
        raise ConvError("unexpected token %s %r (line %d)" % (ty, t.value, line))

    def chain(self, t):
        ks = t.children
        line = line_of(t)
        e = self.expr(ks[0])
        i = 1
        while i < len(ks):
            opn = ks[i]
            if isinstance(opn, Tree) and opn.data == "not_in_op":
                op = "not in"
            else:
                op = OPNORM.get(opn.value, opn.value)
            e = Node("bin", line, op=op, a=e, b=self.expr(ks[i + 1]))
            i += 2
        return e

    def typename(self, t):
        if isinstance(t, Tree):
            # G3 type_test rhs may be an expression subtree (attr)
            e = self.expr(t)
            return dotted(e) or e   # any other expression (`x is preload("res://a.gd")`): kept as a node
        return re.sub(r"\s+", "", t.value)

    # ---------- statements ----------
    def block(self, items):
        out = []
        for c in items:
            if isinstance(c, Tree) and c.data == "annotation":
                continue
            s = self.stmt(c)
            if s is not None:
                out.append(s)
            out += self.after
            self.after = []
        return out

    def body(self, items):
        """block of if/elif/else/while/for. Godot 3 ends a body on the header's line after its first statement
        (GDScriptParser::_parse_block, "pythonic single-line expression"): in `if x: a; b` b follows the if. 4.x keeps the line."""
        if len(items) != 1 or not isinstance(items[0], Tree) or items[0].data != "inline_suite":
            return self.block(items)
        ks = items[0].children
        s = self.stmt(ks[0])
        rest = self.after
        self.after = []
        self.after = rest + self.block(ks[1:])
        return [s] if s is not None else []

    def stmt(self, t):
        if isinstance(t, Token):
            raise ConvError("unexpected token %r (line %d)" % (t.value, t.line or 0))
        d = t.data
        line = line_of(t)
        ks = kids(t)
        if d == "pass_stmt":
            return Node("pass", line)
        if d == "break_stmt":
            return Node("break", line)
        if d == "continue_stmt":
            return Node("continue", line)
        if d == "breakpoint_stmt":
            return Node("pass", line)
        if d == "return_stmt":
            return Node("return", line, e=self.expr(ks[0]) if ks else None)
        if d == "func_var_stmt":
            return self.var(ks[0])
        if d == "const_stmt":
            return self.const(t)
        if d == "expr_stmt":
            e = ks[0]
            if isinstance(e, Tree) and e.data == "expr":
                e = kids(e)[0]
            if isinstance(e, Tree) and e.data == "assnmnt_expr":
                k2 = e.children
                return Node("assign", line, target=self.expr(k2[0]), op=k2[1].value, v=self.expr(k2[2]))
            return Node("expr", line, e=self.expr(e))
        if d == "if_stmt":
            branches, els = [], None
            for b in ks:
                bk = kids(b)
                if b.data == "else_branch":
                    els = self.body(bk)
                else:
                    branches.append((self.expr(bk[0]), self.body(bk[1:])))
            return Node("if", line, branches=branches, els=els)
        if d == "while_stmt":
            return Node("while", line, c=self.expr(ks[0]), body=self.body(ks[1:]))
        if d == "for_stmt":
            return Node("for", line, var=ks[0].value, t=None, it=self.expr(ks[1]), body=self.body(ks[2:]))
        if d == "for_stmt_typed":
            return Node("for", line, var=ks[0].value, t=self.typename(ks[1]), it=self.expr(ks[2]), body=self.block(ks[3:]))
        if d == "match_stmt":
            subj = self.expr(ks[0])
            branches = []
            for b in ks[1:]:
                bk = kids(b)
                pats = self.patterns(bk[0])
                if b.data == "guarded_match_branch":
                    branches.append((pats, self.expr(bk[1]), self.block(bk[2:])))
                else:
                    branches.append((pats, None, self.block(bk[1:])))
            return Node("match", line, e=subj, branches=branches)
        if d in ("var_empty", "var_assigned", "var_typed", "var_typed_assgnd", "var_inf"):
            return self.var(t)
        raise ConvError("unsupported statement %s (line %d)" % (d, line))

    def var(self, t):
        d = t.data
        line = line_of(t)
        ks = kids(t)
        name = ks[0].value
        typ, val, infer = None, None, False
        rest = ks[1:]
        if d.endswith("_empty"):
            pass
        elif d.endswith("_typed"):
            typ = self.typename(rest[0])
        elif d.endswith("_typed_assgnd"):
            typ, val = self.typename(rest[0]), self.expr(rest[1])
        elif d.endswith("_inf"):
            val, infer = self.expr(rest[0]), True
        elif d.endswith("_assigned"):
            val = self.expr(rest[0])
        else:
            raise ConvError("var form %s" % d)
        return Node("var", line, name=name, t=typ, v=val, infer=infer)

    def const(self, t):
        line = line_of(t)
        ks = kids(t)
        if len(ks) == 1 and isinstance(ks[0], Tree) and ks[0].data.startswith("const_"):
            ks = kids(ks[0])
        ks = [k for k in ks if not (isinstance(k, Token) and k.value in ("const", ":", "="))]
        name = ks[0].value
        typ = self.typename(ks[1]) if len(ks) > 2 else None
        return Node("const", line, name=name, t=typ, v=self.expr(ks[-1]))

    # ---------- match patterns ----------
    def patterns(self, t):
        if isinstance(t, Tree) and t.data == "pattern":
            t = kids(t)[0]
        if isinstance(t, Tree) and t.data == "list_pattern":
            return [self.pattern(k) for k in kids(t)]
        return [self.pattern(t)]

    def pattern(self, t):
        line = line_of(t)
        if isinstance(t, Tree):
            d = t.data
            if d == "var_capture_pattern":
                return Node("pbind", line, name=kids(t)[0].value)
            if d == "wildcard_pattern":
                return Node("pwild", line)
            if d == "etc_pattern":
                return Node("prest", line)
            if d == "par_pattern":
                return self.pattern(kids(t)[0])
            if d == "array_pattern":
                return Node("parr", line, items=[self.pattern(k) for k in kids(t)])
            if d == "dict_pattern":
                items = []
                for el in kids(t):
                    if isinstance(el, Tree) and el.data == "kv_pair_pattern":
                        e2 = kids(el)
                        if len(e2) == 1 and isinstance(e2[0], Tree) and e2[0].data in ("c_dict_pattern_element", "eq_dict_pattern_element"):
                            inner = e2[0]
                            e2 = kids(inner)
                            if inner.data == "eq_dict_pattern_element":
                                items.append((Node("str", line, v=e2[0].value), self.pattern(e2[1])))
                                continue
                        items.append((self.pexpr(e2[0]), self.pattern(e2[1])))
                    elif isinstance(el, Tree) and el.data == "etc_pattern":
                        items.append((None, Node("prest", line)))
                    else:
                        items.append((self.pexpr(el), None))
                return Node("pdict", line, items=items)
        return Node("plit", line, e=self.pexpr(t))

    _PMAP = {"or_pattern": "or", "and_pattern": "and", "bitw_or_pattern": "|", "bitw_xor_pattern": "^", "bitw_and_pattern": "&",
             "shift_pattern": None, "arith_pattern": None, "mdr_pattern": None}

    def pexpr(self, t):
        """pattern-grammar expression -> expression node"""
        if isinstance(t, Token):
            return self.token(t)
        d = t.data
        line = line_of(t)
        if d == "attr_pattern":
            ks = [k for k in t.children if not (isinstance(k, Token) and k.value == ".")]
            e = self.pexpr(ks[0])
            for n in ks[1:]:
                e = Node("attr", line, obj=e, name=n.value)
            return e
        if d == "par_pattern":
            return self.pexpr(kids(t)[0])
        if d in ("neg_pattern",):
            e = self.pexpr(kids(t)[-1])
            if e.k == "num":
                return Node("num", line, v=-e.v, isf=e.isf)
            return Node("un", line, op="-", e=e)
        if d == "not_pattern":
            return Node("un", line, op="not", e=self.pexpr(kids(t)[-1]))
        if d == "bitw_not_pattern":
            return Node("un", line, op="~", e=self.pexpr(kids(t)[-1]))
        if d.endswith("_pattern") and d not in ("array_pattern", "dict_pattern", "var_capture_pattern", "wildcard_pattern", "etc_pattern"):
            ks = t.children
            if d == "call_pattern":
                args = []
                for k in kids(t)[1:]:
                    if isinstance(k, Tree) and k.data == "list_pattern":
                        args += [self.pexpr(x) for x in kids(k)]
                    else:
                        args.append(self.pexpr(k))
                return Node("call", line, fn=ks[0].value, args=args)
            if d == "list_pattern":
                raise ConvError("pattern list in an expression (line %d)" % line)
            if d == "test_pattern":
                k2 = kids(t)
                return Node("tern", line, a=self.pexpr(k2[0]), c=self.pexpr(k2[2]), b=self.pexpr(k2[4]))
            e = self.pexpr(ks[0])
            i = 1
            while i < len(ks):
                op = OPNORM.get(ks[i].value, ks[i].value)
                e = Node("bin", line, op=op, a=e, b=self.pexpr(ks[i + 1]))
                i += 2
            return e
        return self.expr(t)

    # ---------- lambdas / functions ----------
    def params(self, fa):
        out = []
        if fa is None:
            return out
        for a in kids(fa):
            if isinstance(a, Token):
                out.append(Node("param", a.line or 0, name=a.value, t=None, d=None))
                continue
            d = a.data
            if d == "func_arg_variadic":
                a = kids(a)[0]
                d = a.data
            ks = [k for k in kids(a) if not (isinstance(k, Token) and k.value == "var")]
            name = ks[0].value
            if d == "func_arg_regular":
                out.append(Node("param", line_of(a), name=name, t=None, d=self.expr(ks[1]) if len(ks) > 1 else None))
            elif d == "func_arg_inf":
                out.append(Node("param", line_of(a), name=name, t=None, d=self.expr(ks[1]), infer=True))
            else:
                out.append(Node("param", line_of(a), name=name, t=self.typename(ks[1]), d=self.expr(ks[2]) if len(ks) > 2 else None))
        return out

    def lam(self, t):
        line = line_of(t)
        ks = kids(t)
        hdr = kids(ks[0])
        name = None
        i = 0
        if hdr and isinstance(hdr[0], Token) and hdr[0].type == "NAME":
            name = hdr[0].value
            i = 1
        fa = hdr[i] if i < len(hdr) and isinstance(hdr[i], Tree) and hdr[i].data == "func_args" else None
        ret = None
        rest = hdr[i + 1:] if fa is not None else hdr[i:]
        if rest and isinstance(rest[-1], Token):
            ret = rest[-1].value
        return Node("lambda", line, name=name, params=self.params(fa), ret=ret, body=self.block(ks[1:]))

    def func(self, t, static=False):
        line = line_of(t)
        ks = kids(t)
        hdr = kids(ks[0])
        name = hdr[0].value
        fa, ret, pcall = None, None, None
        for h in hdr[1:]:
            if isinstance(h, Tree) and h.data == "func_args":
                fa = h
            elif isinstance(h, Tree) and h.data == "parent_call":
                pcall = [self.expr(a) for a in kids(h)]
            elif isinstance(h, Token):
                ret = re.sub(r"\s+", "", h.value)
        return Node("func", line, name=name, params=self.params(fa), ret=ret, body=self.block(ks[1:]), static=static,
                    parent_call=pcall)

    # ---------- class body ----------
    def cls(self, items, name=None, line=0, extends=None):
        c = Node("cls", line, name=name, extends=extends, class_name=None, tool=False, signals=[], enums=[], consts=[],
                 vars=[], funcs=[], inner=[], icon=None)
        ann = []
        for it in items:
            if isinstance(it, Token):
                continue
            d = it.data
            ks = kids(it)
            if d == "annotation":
                aname = ks[0].value
                args = []
                for a in ks[1:]:
                    if isinstance(a, Tree) and a.data == "annotation_args":
                        args = [self.expr(x) for x in kids(a)]
                if aname == "tool":
                    c.f["tool"] = True
                elif aname in ("icon", "static_unload", "abstract"):
                    pass
                else:
                    ann.append((aname, args))
                continue
            if d == "tool_stmt":
                c.f["tool"] = True
            elif d == "extends_stmt":
                c.f["extends"] = self.extends(ks)
            elif d == "classname_stmt":
                c.f["class_name"] = ks[0].value
            elif d == "classname_extends_stmt":
                vals = [k for k in it.children if not (isinstance(k, Token) and k.value in ("class_name", ",", "."))]
                c.f["class_name"] = vals[0].value
                rest = []
                seen_ext = False
                for v in vals[1:]:
                    if isinstance(v, Token) and v.value == "extends":
                        seen_ext = True
                        continue
                    if seen_ext:
                        rest.append(v)
                c.f["extends"] = self.extends(rest)
            elif d == "signal_stmt":
                args = []
                for a in ks[1:]:
                    if isinstance(a, Tree) and a.data == "signal_args":
                        for sa in kids(a):
                            args.append(kids(sa)[0].value if isinstance(sa, Tree) else sa.value)
                    elif isinstance(a, Token):
                        args.append(a.value)
                c.signals.append(Node("signal", line_of(it), name=ks[0].value, args=args))
            elif d in ("enum_stmt", "enum_def"):
                c.enums.append(self.enum(ks[0]))
            elif d == "const_stmt":
                c.consts.append(self.const(it))
            elif d in ("class_var_stmt", "static_class_var_stmt", "export_stmt", "onready_stmt") or d.endswith("_var_stmt"):
                v = self.classvar(it, ann)
                c.vars.append(v)
            elif d == "property_body_def":
                if not c.vars:
                    raise ConvError("property body without var (line %d)" % line_of(it))
                self.prop_body(c.vars[-1], it)
            elif d in ("func_def", "static_func_def", "abstract_func_def") or d.endswith("_func_def"):
                if d == "abstract_func_def":
                    continue
                f = it if d == "func_def" else ks[0]
                fn = self.func(f, static=(d == "static_func_def"))
                fn.f["ann"] = [a[0] for a in ann]
                c.funcs.append(fn)
            elif d == "class_def":
                cname = ks[0].value
                ext = None
                body = ks[1:]
                if body and isinstance(body[0], Tree) and body[0].data == "extends_stmt":
                    ext = self.extends(kids(body[0]))
                    body = body[1:]
                c.inner.append(self.cls(body, cname, line_of(it), ext))
            elif d in ("pass_stmt", "docstr_stmt"):
                pass
            else:
                raise ConvError("unsupported class statement %s (line %d)" % (d, line_of(it)))
            ann = []
        return c

    def extends(self, ks):
        parts = []
        for k in ks:
            if isinstance(k, Tree) and k.data == "string":
                parts.append(("path", str_value(k.children[0])))
            elif isinstance(k, Token):
                if k.type in ("REGULAR_STRING", "LONG_STRING"):
                    parts.append(("path", str_value(k)))
                elif k.value not in (".", "extends"):
                    parts.append(("name", k.value))
        return parts

    def enum(self, t):
        ks = kids(t)
        name = None
        if t.data == "enum_named":
            name = ks[0].value
            ks = ks[1:]
        if len(ks) == 1 and isinstance(ks[0], Tree) and ks[0].data == "enum_body":
            ks = kids(ks[0])
        els = []
        for e in ks:
            if isinstance(e, Token):
                els.append((e.value, None))
            else:
                ek = kids(e)
                els.append((ek[0].value, self.expr(ek[1]) if len(ek) > 1 else None))
        return Node("enum", line_of(t), name=name, els=els)

    def classvar(self, it, ann):
        d = it.data
        line = line_of(it)
        export = any(a[0].startswith("export") for a in ann)
        onready = any(a[0] == "onready" for a in ann)
        static = d == "static_class_var_stmt"
        setget = None
        inline = None
        export_t = None   # 3.x export(Type, …): what the variable holds when the script gives it no value
        node = it
        # unwrap G3 wrappers
        while True:
            if node.data in ("export_stmt",):
                export = True
                node = kids(node)[0]
                continue
            if node.data == "export_inf":
                ks = kids(node)
                for k in ks:
                    if isinstance(k, Token) and k.value == "onready":
                        onready = True
                for k in ks:
                    if isinstance(k, Tree) and k.data == "setget":
                        setget = k
                node = [k for k in ks if isinstance(k, Tree) and k.data.startswith("var_")][0]
                break
            if node.data == "export_typed":
                ks = kids(node)
                for k in ks:
                    if isinstance(k, Token) and k.value == "onready":
                        onready = True
                    elif isinstance(k, Token) and k.type == "TYPE" and export_t is None:
                        export_t = k.value
                    elif isinstance(k, Tree) and k.data == "export_preload_hint":   # preload("x.gd").ENUM
                        export_t = "int"
                node = [k for k in ks if isinstance(k, Tree) and k.data == "class_var_stmt"][-1]
                continue
            if node.data == "onready_stmt":
                onready = True
                node = kids(node)[0]
                continue
            if node.data in ("static_class_var_stmt",) or (node.data.endswith("_var_stmt") and node.data != "class_var_stmt"):
                node = kids(node)[0]
                continue
            if node.data == "class_var_stmt":
                ks = kids(node)
                for k in ks:
                    if isinstance(k, Tree) and k.data == "setget":
                        setget = k
                node = ks[0]
                continue
            break
        # node: class_var_* (G4) or var_* (G3)
        ks = kids(node)
        for k in ks:
            if isinstance(k, Tree) and k.data == "inline_property_body":
                inline = k
        ks = [k for k in ks if not (isinstance(k, Tree) and k.data == "inline_property_body")]
        fake = Tree(node.data.replace("class_var_", "var_"), ks, getattr(node, "_meta", None))
        v = self.var(fake)
        v.f.update(export=export, export_t=export_t, onready=onready, static=static, setter=None, getter=None, set_body=None, get_body=None,
                   set_param=None, line=line)
        if setget is not None:
            toks = [k.value for k in setget.children if isinstance(k, Token) and k.value != "setget"]
            # forms: s | s , g | , g
            if toks and toks[0] == ",":
                v.f["getter"] = toks[1]
            else:
                if toks:
                    v.f["setter"] = toks[0]
                if len(toks) >= 3:
                    v.f["getter"] = toks[2]
        if inline is not None:
            for k in kids(inline):
                self._delegate(v, k)
        return v

    def _delegate(self, v, k):
        toks = [c.value for c in k.children if isinstance(c, Token)]
        if k.data == "property_delegate_set":
            v.f["setter"] = toks[-1]
        elif k.data == "property_delegate_get":
            v.f["getter"] = toks[-1]

    def prop_body(self, v, t):
        for k in kids(t):
            if not isinstance(k, Tree):
                continue
            if k.data in ("property_delegate_set", "property_delegate_get"):
                self._delegate(v, k)
            elif k.data == "property_custom_setter":
                ks = kids(k)
                ks = [x for x in ks if not (isinstance(x, Token) and x.type == "SET")]
                v.f["set_param"] = ks[0].value
                v.f["set_body"] = self.block(ks[1:])
            elif k.data == "property_custom_getter":
                ks = [x for x in kids(k) if not (isinstance(x, Token) and x.type == "GET")
                      and not (isinstance(x, Tree) and x.data == "property_custom_getter_args")]
                v.f["get_body"] = self.block(ks)


def dotted(e):
    if e.k == "name":
        return e.id
    if e.k == "attr":
        b = dotted(e.obj)
        return b + "." + e.name if b else None
    return None


def convert(tree, major):
    cv = Conv(major)
    return cv.cls(tree.children, None, 1)
