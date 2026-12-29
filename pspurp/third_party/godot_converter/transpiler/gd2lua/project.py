"""Project scan: parse every .gd, build class infos (members, bases, class_name index, autoloads)."""
import os
import re

import gdparse

from . import gdast as A
from .api import API, norm_type
from .luagen import HANDLE


class VarInfo:
    def __init__(self, node, owner):
        self.node, self.owner = node, owner
        self.name = node.name
        self.static = node.f.get("static", False)
        self.decl_t = node.t
        self.t = None          # resolved type (str | ClassInfo | None)
        self.setter = node.f.get("setter")
        self.getter = node.f.get("getter")
        self.inline_set = node.f.get("set_body") is not None
        self.inline_get = node.f.get("get_body") is not None
        self.weak = node.t is None and not node.infer   # untyped: type from all assignments
        self.shares_name = False    # G3: a method has the same name (split_names)

    @property
    def has_accessor(self):
        """stored as _b_<name> and listed in __props"""
        return bool(self.setter or self.getter or self.inline_set or self.inline_get or self.shares_name)

    def set_name(self, major):
        if self.inline_set:
            return "__set_" + self.name
        return self.setter

    def get_name(self, major):
        if self.inline_get:
            return "__get_" + self.name
        return self.getter


class ClassInfo:
    def __init__(self, node, res, outer=None):
        self.node, self.res, self.outer = node, res, outer
        self.name = node.name or node.class_name or os.path.splitext(os.path.basename(res))[0]
        self.class_name = node.class_name
        self.vars, self.consts, self.enums, self.funcs, self.signals, self.inner = {}, {}, {}, {}, {}, {}
        self.shadow = []    # own functions named like an accessor of the native base (Project.find_shadowed)
        self.base_script = None   # ClassInfo
        self.base_native = None   # G4 native class name
        self.lua_path = "C" if outer is None else outer.lua_path + "." + node.name
        for v in node.vars:
            self.vars[v.name] = VarInfo(v, self)
        for c in node.consts:
            self.consts[c.name] = c
        for e in node.enums:
            if e.name:
                self.enums[e.name] = e
            vals = enum_values(e)
            if not e.name:
                for k, val in vals.items():
                    self.consts[k] = A.Node("const", e.line, name=k, t="int", v=A.Node("num", e.line, v=val, isf=False))
            e.f["vals"] = vals
        for f in node.funcs:
            self.funcs[f.name] = f
            f.f["owner"] = self
        for s in node.signals:
            self.signals[s.name] = s.args
        for ic in node.inner:
            self.inner[ic.name] = ClassInfo(ic, res, self)

    def __repr__(self):
        return "<class %s %s>" % (self.res, self.lua_path)

    def chain(self):
        c = self
        out = []
        while c is not None and c not in out:
            out.append(c)
            c = c.base_script
        return out

    def native_root(self):
        for c in self.chain():
            if c.base_native:
                return c.base_native
        return "RefCounted"

    def find(self, kind, name):
        """member lookup through the script base chain -> (owner, info)"""
        for c in self.chain():
            d = getattr(c, kind)
            if name in d:
                return c, d[name]
        return None


def enum_values(e):
    out, nxt = {}, 0
    for name, val in e.els:
        if val is not None:
            v = const_eval(val)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                nxt = int(v)
        out[name] = nxt
        nxt += 1
    return out


def const_eval(e, env=None):
    """tiny constant folder for enum values / inlining; None if not constant"""
    if e is None:
        return None
    if e.k == "num":
        return e.v
    if e.k == "un" and e.op == "-":
        v = const_eval(e.e, env)
        return -v if isinstance(v, (int, float)) else None
    if e.k == "bin" and e.op in ("+", "-", "*", "<<", "|", "&"):
        a, b = const_eval(e.a, env), const_eval(e.b, env)
        if isinstance(a, int) and isinstance(b, int):
            return {"+": a + b, "-": a - b, "*": a * b, "<<": a << b if 0 <= b < 63 else None, "|": a | b, "&": a & b}[e.op]
        return None
    if e.k == "name" and env:
        return env.get(e.id)
    return None


_AUTOLOAD = re.compile(r'^\[autoload\]\s*$(.*?)(?=^\[|\Z)', re.M | re.S)


def read_project(root):
    txt = open(os.path.join(root, "project.godot"), encoding="utf-8", errors="replace").read()
    major = gdparse.major_of_project(txt) or 4
    minor = gdparse.minor_of_project(txt) if major == 4 else "3.6"
    autoloads = {}
    m = _AUTOLOAD.search(txt)
    if m:
        for line in m.group(1).splitlines():
            mm = re.match(r'\s*([A-Za-z_]\w*)\s*=\s*"\*?((?:res|uid)://[^"]+)"', line)
            if mm:
                autoloads[mm.group(1)] = mm.group(2)
    return major, minor, autoloads


class Project:
    def __init__(self, root, major=None, minor=None):
        self.root = os.path.abspath(root)
        if os.path.exists(os.path.join(self.root, "project.godot")):
            pm, pmin, self.autoloads = read_project(self.root)
        else:
            pm, pmin, self.autoloads = 4, None, {}
        for k, v in list(self.autoloads.items()):
            if v.startswith("uid://"):
                self.autoloads[k] = self.resolve_res(v, "res://")
        self.major = major or pm
        self.minor = minor or pmin
        self.api = API(self.major, self.minor)
        self.scripts = {}     # res -> ClassInfo | None
        self.errors = {}      # res -> message
        self.class_names = {}
        self.shadowed = set()   # accessor names some script defines as a function
        self.sources = {}
        self._xy_dict = None
        self.extra_src = {}   # res -> file (built-in scripts from WP-I's gd_src)
        self.lua_rel = {}     # res -> output path under gd/ when it differs from the res path

    def res_of(self, path):
        rel = os.path.relpath(os.path.abspath(path), self.root).replace(os.sep, "/")
        return "res://" + rel

    def path_of(self, res):
        if res in self.extra_src:
            return self.extra_src[res]
        return os.path.join(self.root, res[6:])

    def add_builtin_sources(self, gd_src_dir):
        """WP-I writes built-in (scene-embedded) scripts to <out>/gd_src/<scene path>__<id>.gd; their res path is
        res://<scene path>::<id>. Returns the list of res paths added."""
        out = []
        for d, dirs, fs in os.walk(gd_src_dir):
            for f in sorted(fs):
                if not f.endswith(".gd") or "__" not in f:
                    continue
                rel = os.path.relpath(os.path.join(d, f), gd_src_dir).replace(os.sep, "/")[:-3]
                head, _, sid = rel.rpartition("__")
                res = "res://%s::%s" % (head, sid)
                self.extra_src[res] = os.path.join(d, f)
                self.lua_rel[res] = rel + ".gd"
                out.append(res)
        return out

    def scan(self, files=None):
        if files is None:
            files = []
            for d, dirs, fs in os.walk(self.root):
                dirs[:] = sorted(x for x in dirs if not x.startswith("."))
                for f in sorted(fs):
                    if f.endswith(".gd"):
                        files.append(os.path.join(d, f))
        for f in files:
            res = self.res_of(f)
            self.load(res)
        for res in list(self.extra_src):
            self.load(res)
        for res, ci in list(self.scripts.items()):
            if ci is not None:
                self.link(ci)
        if self.major == 3:
            self.split_names()
        self.free_handle_name()
        self.find_shadowed()
        return self

    def find_shadowed(self):
        """Script functions named like a native accessor (`func set_position(pos)` in a Node2D script). `o.position = v` still runs the
        engine's setter, only a call `o.set_position(v)` runs the script's: accesses of such a property go by name (emit.py native_get /
        native_set) and the class lists the names (C.__shadow, class.lua G.get / G.set)."""
        def visit(ci):
            nat = ci.native_root()
            for f in ci.funcs:
                if f.startswith(("set_", "get_", "is_")) and self.api.method(nat, f) is not None:
                    ci.shadow.append(f)
                    self.shadowed.add(f)
            for ic in ci.inner.values():
                visit(ic)
        for ci in list(self.scripts.values()):
            if ci is not None:
                visit(ci)

    def free_handle_name(self):
        """a member variable `_h` would overwrite the runtime's native handle (luagen.HANDLE): it goes to _b__h"""
        def visit(ci):
            if HANDLE in ci.vars:
                ci.vars[HANDLE].shares_name = True
            for ic in ci.inner.values():
                visit(ic)
        for ci in list(self.scripts.values()):
            if ci is not None:
                visit(ci)

    def split_names(self):
        """Godot 3 keeps member variables and methods in separate tables: `var move` and `func move()` can sit in one class (or in a
        base and a derived one), also `var hide` over a native method. A Lua object has one table: such a variable goes to _b_<name>."""
        def visit(ci):
            chain = ci.chain()
            nat = ci.native_root()
            for c in chain:
                for v in c.vars.values():
                    if not v.shares_name and (any(v.name in d.funcs for d in chain) or self.api.method(nat, v.name) is not None):
                        v.shares_name = True
            for ic in ci.inner.values():
                visit(ic)
        for ci in list(self.scripts.values()):
            if ci is not None:
                visit(ci)

    def load(self, res):
        if res in self.scripts:
            return self.scripts[res]
        p = self.path_of(res)
        try:
            src = open(p, encoding="utf-8-sig", errors="replace").read()
        except OSError as e:
            self.errors[res] = "read: %s" % e
            self.scripts[res] = None
            return None
        self.sources[res] = src
        try:
            tree = gdparse.parse(src.replace("\r\n", "\n"), self.major, metadata=True)
            node = A.convert(tree, self.major)
        except Exception as e:  # lark errors, conversion errors
            msg = str(e).strip().splitlines()
            self.errors[res] = "%s: %s" % (type(e).__name__, msg[0] if msg else "")
            self.scripts[res] = None
            return None
        ci = ClassInfo(node, res)
        self.scripts[res] = ci
        if ci.class_name:
            self.class_names.setdefault(ci.class_name, res)
        return ci

    LOCAL_CLASS = re.compile(r"^[ \t]*(?:class|const)[ \t]+(\w+)", re.M)

    @property
    def local_classes(self):
        """name -> how many inner classes and constants of all scripts carry it (lazy scan): a type name seen from another script
        is only sure when one place declares it"""
        c = self.__dict__.get("_local_classes")
        if c is None:
            c = self._local_classes = {}
            files = list(self.extra_src.values())
            for d, sub, names in os.walk(self.root):
                sub[:] = [s for s in sub if not s.startswith(".")]
                files += [os.path.join(d, n) for n in names if n.endswith(".gd")]
            for f in files:
                try:
                    with open(f, encoding="utf-8", errors="replace") as fh:
                        for n in self.LOCAL_CLASS.findall(fh.read()):
                            c[n] = c.get(n, 0) + 1
                except OSError:
                    pass
        return c

    # a quoted "x"/"y" (dictionary key) or a Lua-style {x = v} key
    XY_KEY = re.compile(r"""["'][xy]["']|[{,]\s*[xy]\s*=(?!=)""")

    @property
    def xy_dict(self):
        """the project uses x/y as dictionary keys: `d.x` on an untyped value then needs the Dictionary-aware read (lazy scan of
        scripts, scenes, resources and JSON data)"""
        if self._xy_dict is None:
            files = list(self.extra_src.values())
            for d, sub, names in os.walk(self.root):
                sub[:] = [s for s in sub if not s.startswith(".")]
                files += [os.path.join(d, n) for n in names if n.endswith((".gd", ".tscn", ".tres", ".json"))]
            self._xy_dict = False
            for f in files:
                try:
                    with open(f, encoding="utf-8", errors="replace") as fh:
                        if self.XY_KEY.search(fh.read()):
                            self._xy_dict = True
                            break
                except OSError:
                    pass
        return self._xy_dict

    @property
    def lists_methods(self):
        """some script asks an object for its methods (get_method_list): the classes then carry their functions' arguments (C.__margs)"""
        return self.mentions(r"\bget_(?:script_)?method_list\b")

    @property
    def uses_expression(self):
        """some script evaluates text (Expression): gd/xnames.lua then has the names Godot knows and gdrt may not (driver.write_names)"""
        return self.mentions(r"\bExpression\b")

    def mentions(self, pattern):
        memo = self.__dict__.setdefault("_mentions", {})
        if pattern not in memo:
            r = False
            files = list(self.extra_src.values())
            for d, sub, names in os.walk(self.root):
                sub[:] = [s for s in sub if not s.startswith(".")]
                files += [os.path.join(d, n) for n in names if n.endswith(".gd")]
            for f in files:
                try:
                    with open(f, encoding="utf-8", errors="replace") as fh:
                        if re.search(pattern, fh.read()):
                            r = True
                            break
                except OSError:
                    pass
            memo[pattern] = r
        return memo[pattern]

    @property
    def scenes(self):
        """SceneIndex (lazy): owners of scripts in .tscn files, for typing literal get_node paths"""
        s = self.__dict__.get("_scenes")
        if s is None:
            from .scenes import SceneIndex
            s = self._scenes = SceneIndex(self)
        return s

    def uid_map(self):
        """uid://... -> res path (Godot 4.4+ .uid side files, uid= in .tscn/.tres headers)"""
        m = getattr(self, "_uids", None)
        if m is None:
            m = self._uids = {}
            hdr = re.compile(r'^\[gd_(?:scene|resource)[^\]]*\buid="(uid://[^"]+)"')
            for d, dirs, fs in os.walk(self.root):
                dirs[:] = [x for x in dirs if not x.startswith(".")]
                for f in fs:
                    p = os.path.join(d, f)
                    try:
                        if f.endswith(".uid"):
                            u = open(p, encoding="utf-8", errors="replace").read().strip()
                            m[u] = self.res_of(p[:-4])
                        elif f.endswith((".tscn", ".tres")):
                            with open(p, encoding="utf-8", errors="replace") as fh:
                                mm = hdr.match(fh.readline())
                            if mm:
                                m[mm.group(1)] = self.res_of(p)
                    except OSError:
                        pass
        return m

    def resolve_res(self, path, from_res):
        if path.startswith("uid://"):
            return self.uid_map().get(path, path)
        if path.startswith("res://"):
            return path
        if path.startswith("user://"):
            return path
        base = from_res[6:].rsplit("/", 1)[0] if "/" in from_res[6:] else ""
        parts = (base + "/" + path if base else path).split("/")
        out = []
        for p in parts:
            if p == "..":
                if out:
                    out.pop()
            elif p not in (".", ""):
                out.append(p)
        return "res://" + "/".join(out)

    def link(self, ci):
        ext = ci.node.extends
        if ext:
            ci.base_script, ci.base_native = self.resolve_extends(ext, ci)
        else:
            ci.base_native = "RefCounted"
        for ic in ci.inner.values():
            self.link(ic)

    def resolve_extends(self, ext, ci):
        kind, first = ext[0]
        target = None
        rest = ext[1:]
        if kind == "path":
            target = self.load(self.resolve_res(first, ci.res))
            if target is None:
                return None, "RefCounted"
        else:
            # inner class of an outer, own class_name, global class_name, or native
            o = ci.outer
            while o is not None and target is None:
                if first in o.inner:
                    target = o.inner[first]
                o = o.outer
            if target is None and first in self.class_names:
                target = self.load(self.class_names[first])
            if target is None:
                n4 = self.api.native_name(first)
                return None, n4
        for kind2, nm in rest:
            if target is not None and nm in target.inner:
                target = target.inner[nm]
        if target is ci:
            return None, "RefCounted"
        return target, None
