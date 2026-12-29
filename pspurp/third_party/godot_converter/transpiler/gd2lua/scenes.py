"""Scene index (perf): types `$Path` / `get_node("lit")` / `%Unique` results from the .tscn nodes that carry a script.

Owners of a script = every node, in every .tscn (instanced sub-scenes and inherited scenes expanded), whose script is that
script or a script extending it. A literal path is typed only when it resolves from every owner to a node of the same class
(script ClassInfo for scripted nodes, else the G4 native class). Not typed (stays dynamic / OBJ), the conservative rules:
- the script has no owner (inner classes, scripts never attached in a scene), or the script / a script extending it is
  instantiated by code (`X.new()`, `load("x.gd").new()` / alias `.new()`, `set_script(...)`, `get_script().new()`):
  such instances' children come from code, not from the scene;
- paths with "..", absolute paths, property subpaths (":"), ".", paths through instance placeholders or unknown nodes;
- the path (or a prefix of it) is freed / removed / renamed / replaced in the code of any script on the owner's chain
  (`queue_free`, `free`, `replace_by`, `set_name`, `.name =`, `remove_child`, `call_deferred("free"/"queue_free")` on `$P`,
  `get_node("P")` or a var initialised from one); a `remove_child`/`replace_by` with a non-literal node turns typing off for
  every owner whose chain contains that script;
- `%Name` that resolves to different nodes via the node's own scene and its owner's scene.
Not covered (accepted): other scripts freeing/renaming our children, get_node_or_null, nodes moved by reparent().
"""
import os
import re
import sys

from common import renames as RN
from common.cfgfile import read_sections
from common.variant import ExtRef, SubRef

from . import gdast as A

FREEING = {"queue_free", "free", "replace_by", "set_name"}


class SNode:
    __slots__ = ("name", "type", "script", "kids", "owner", "unique", "unknown")

    def __init__(self, name, typ=None, script=None):
        self.name, self.type, self.script = name, typ, script
        self.kids = {}
        self.owner = None      # SNode: root of the scene that owns this node (None for a scene root)
        self.unique = False
        self.unknown = False   # placeholder / broken instance / cycle: class not known

    def clone(self, mp):
        c = SNode(self.name, self.type, self.script)
        c.unique, c.unknown = self.unique, self.unknown
        mp[id(self)] = c
        for k, v in self.kids.items():
            c.kids[k] = v.clone(mp)
        return c

    def fix_owners(self, src, mp):
        """after clone: map owners inside the copy; owners outside it (the template root's None) stay None"""
        stack = [(self, src)]
        while stack:
            c, s = stack.pop()
            c.owner = mp.get(id(s.owner)) if s.owner is not None else None
            for k in c.kids:
                stack.append((c.kids[k], s.kids[k]))

    def walk(self):
        stack = [self]
        while stack:
            n = stack.pop()
            yield n
            stack.extend(n.kids.values())


_SCRIPT_RE = re.compile(r'^script\s*=\s*(.*?)\s*$')
_UNIQ_RE = re.compile(r'^unique_name_in_owner\s*=\s*true\s*$')


def _binres():
    """the importer's reader of binary resources (importer/ stands beside transpiler/)"""
    d = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "importer")
    if d not in sys.path:
        sys.path.append(d)
    from gdimport import binres
    return binres


def scan_tscn(text):
    """light .tscn reader: section headers (via cfgfile) + the two node props we need (script, unique_name_in_owner).
    -> list of (tag, attrs, {"script": raw value text or absent, "unique": bool})"""
    out = []
    cur = None
    in_str = False
    for line in text.splitlines():
        if in_str:
            if _odd_quotes(line):
                in_str = False
            continue
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                secs = read_sections(s)
            except Exception:
                cur = None
                continue
            if not secs:
                continue
            cur = (secs[0].tag, secs[0].attrs, {})
            out.append(cur)
            continue
        if _odd_quotes(line):   # a multi-line string value starts here (script/source, text)
            in_str = True
        if cur is None or cur[0] != "node":
            continue
        m = _SCRIPT_RE.match(s)
        if m:
            cur[2]["script"] = m.group(1)
        elif _UNIQ_RE.match(s):
            cur[2]["unique"] = True
    return out


def _odd_quotes(line):
    n, i = 0, 0
    while i < len(line):
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            n += 1
        i += 1
    return n % 2 == 1


_REF_RE = re.compile(r'^(ExtResource|SubResource)\s*\(\s*"?([^")]*?)"?\s*\)$')


class SceneIndex:
    def __init__(self, proj):
        self.p = proj
        self.api = proj.api
        self._tmpl = {}         # scene res -> template root SNode (None: unreadable)
        self._building = set()
        self._owners = None     # script res -> [SNode]
        self._srcs = None       # res -> source text of every project script
        self._unsafe = {}       # script res -> bool (instantiated by code)
        self._mut = {}          # script res -> (set of mutated paths, dyn_remove)
        self._cache = {}        # (script res, path) -> type | None

    # ------------------------------------------------------------ scenes
    def _scan(self, res):
        """scan_tscn() of a scene file, also of a binary one (.scn)"""
        path = self.p.path_of(res)
        with open(path, "rb") as f:
            raw = f.read()
        if raw[:4] not in (b"RSRC", b"RSCC"):
            return scan_tscn(raw.decode("utf-8", "replace"))
        out = []
        for s in _binres().read(raw, res):
            v, props = s.get("script"), {}
            if isinstance(v, (ExtRef, SubRef)):
                props["script"] = '%s("%s")' % ("ExtResource" if isinstance(v, ExtRef) else "SubResource", v.id)
            if s.get("unique_name_in_owner") is True:
                props["unique"] = True
            out.append((s.tag, s.attrs, props if s.tag == "node" else {}))
        return out

    def scene_files(self):
        out = []
        for d, dirs, fs in os.walk(self.p.root):
            dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x != "addons")
            for f in sorted(fs):
                if f.endswith((".tscn", ".scn")):
                    out.append(self.p.res_of(os.path.join(d, f)))
        return out

    def template(self, res):
        if res in self._tmpl:
            return self._tmpl[res]
        if res in self._building:
            return None
        self._building.add(res)
        try:
            root = self._build(res)
        except Exception:
            root = None
        self._building.discard(res)
        self._tmpl[res] = root
        return root

    def _instance(self, res):
        t = self.template(res)
        if t is None:
            return None
        mp = {}
        c = t.clone(mp)
        c.fix_owners(t, mp)
        return c

    def _build(self, res):
        try:
            secs = self._scan(res)
        except OSError:
            return None
        ext, sub = {}, {}
        root = None
        for tag, a, props in secs:
            if tag == "ext_resource":
                path = a.get("path")
                if (not isinstance(path, str) or path.startswith("uid://")) and isinstance(a.get("uid"), str):
                    path = self.p.uid_map().get(a["uid"], path)
                if isinstance(path, str):
                    ext[str(a.get("id"))] = self.p.resolve_res(path, res)
            elif tag == "sub_resource":
                sid = str(a.get("id"))
                sub[sid] = "%s::%s" % (res, re.sub(r"[^A-Za-z0-9_]", "_", sid))
            elif tag == "node":
                root = self._node(res, a, props, ext, sub, root)
        if root is not None:
            for n in root.walk():
                if n is not root and n.owner is None:
                    n.owner = root
        return root

    def _ref(self, raw, ext, sub):
        """script prop text -> script res, None (explicit null), or False (unknown)"""
        if raw == "null":
            return None
        m = _REF_RE.match(raw)
        if not m:
            return False
        tbl = ext if m.group(1) == "ExtResource" else sub
        return tbl.get(m.group(2).strip(), False)

    def _node(self, res, a, props, ext, sub, root):
        name = a.get("name")
        if not isinstance(name, str):
            return root
        parent = a.get("parent")
        inst = a.get("instance")
        if parent is None and root is not None:
            return root     # second root: the importer warns; ignore here
        if parent is None:
            if isinstance(inst, ExtRef):    # inherited scene
                n = self._instance(ext.get(str(inst.id), ""))
                if n is None:
                    n = SNode(name)
                    n.unknown = True
                n.name = name
            else:
                n = SNode(name, self._typ(a.get("type")))
            self._props(n, props, ext, sub)
            return n
        if root is None:
            return root
        par = self.find(root, str(parent))
        if par is None:
            return root
        if a.get("instance_placeholder") is not None or isinstance(inst, SubRef):
            n = SNode(name)
            n.unknown = True
        elif isinstance(inst, ExtRef):
            n = self._instance(ext.get(str(inst.id), ""))
            if n is None:
                n = SNode(name)
                n.unknown = True
            n.name = name
        elif a.get("type") is not None:
            n = SNode(name, self._typ(a.get("type")))
        else:   # override of a node from an instanced / inherited scene
            n = par.kids.get(name)
            if n is None:
                n = SNode(name)
                n.unknown = True
                n.owner = root
                par.kids[name] = n
            self._props(n, props, ext, sub)
            return root
        n.owner = root
        par.kids[name] = n
        self._props(n, props, ext, sub)
        return root

    def _typ(self, t):
        if not isinstance(t, str):
            return None
        if t in self.p.class_names and not self.api.is_native(t):
            return "script:" + self.p.class_names[t]
        return t

    def _props(self, n, props, ext, sub):
        if isinstance(n.type, str) and n.type.startswith("script:"):
            n.script, n.type = n.type[7:], None
        if "script" in props:
            r = self._ref(props["script"], ext, sub)
            if r is False:
                n.unknown = True
            else:
                n.script = r
        if props.get("unique"):
            n.unique = True

    @staticmethod
    def find(root, path):
        n = root
        if path in (".", ""):
            return n
        for part in path.split("/"):
            if part in ("", "."):
                continue
            n = n.kids.get(part)
            if n is None:
                return None
        return n

    # ------------------------------------------------------------ owners
    def owners(self, res):
        if self._owners is None:
            self._load_all()
            own = {}
            for sres in self.scene_files():
                t = self._instance(sres)
                if t is None:
                    continue
                for n in t.walk():
                    if n.script:
                        ci = self._ci(n.script)
                        for c in (ci.chain() if ci is not None else []):
                            if c.outer is None:
                                own.setdefault(c.res, []).append(n)
            self._owners = own
        return self._owners.get(res, [])

    def _ci(self, res):
        if res not in self.p.scripts and not (res in self.p.extra_src or (res.endswith(".gd") and os.path.isfile(self.p.path_of(res)))):
            return None     # .cs / .gdc / missing files / built-in scripts without --gd-src: unknown class
        ci = self.p.load(res)
        if ci is not None and ci.base_script is None and ci.base_native is None:
            self.p.link(ci)
        return ci

    def _load_all(self):
        """every project script parsed + linked (subclass relations, sources for the text scans)"""
        if self._srcs is not None:
            return
        for d, dirs, fs in os.walk(self.p.root):
            dirs[:] = sorted(x for x in dirs if not x.startswith("."))
            for f in sorted(fs):
                if f.endswith(".gd"):
                    self._ci(self.p.res_of(os.path.join(d, f)))
        for res in list(self.p.extra_src):
            self._ci(res)
        self._srcs = {r: s for r, s in self.p.sources.items()}

    def user_funcs(self):
        """names of the functions any project script (or inner class) declares"""
        if getattr(self, "_ufuncs", None) is None:
            from .project import ClassInfo
            self._load_all()
            names = set()

            def add(ci):
                names.update(ci.funcs)
                for k in ci.inner.values():
                    if isinstance(k, ClassInfo):
                        add(k)
            for ci in list(self.p.scripts.values()):
                if ci is not None:
                    add(ci)
            self._ufuncs = names
        return self._ufuncs

    def subclasses(self, ci):
        return [c for c in self.p.scripts.values() if c is not None and ci in c.chain()]

    # ------------------------------------------------------------ code-instantiated scripts
    def unsafe(self, ci):
        """ci or a script extending it is instantiated / attached by code"""
        if ci.res not in self._unsafe:
            self._load_all()
            self._unsafe[ci.res] = any(self._direct_unsafe(c) for c in self.subclasses(ci))
        return self._unsafe[ci.res]

    def _direct_unsafe(self, ci):
        key = ("d", ci.res)
        if key in self._unsafe:
            return self._unsafe[key]
        r = False
        names = set()
        if ci.class_name:
            names.add(ci.class_name)
        base = os.path.basename(ci.res)
        lit = re.compile(r'''["']([^"'\n]*%s)["']''' % re.escape(base)) if "::" not in ci.res else None
        if re.search(r'\bget_script\s*\(\s*\)\s*\.\s*new\s*\(', self._srcs.get(ci.res, "")):
            r = True
        for res, src in self._srcs.items():
            if r or lit is None:
                break
            for m in lit.finditer(src):
                if self.p.resolve_res(m.group(1), res) != ci.res:
                    continue
                ls = src.rfind("\n", 0, m.start()) + 1
                le = src.find("\n", m.end())
                line = src[ls:le if le >= 0 else len(src)]
                if re.search(r'\)\s*\.\s*new\s*\(|set_script|\bscript\s*=', line):
                    r = True
                    break
                am = re.match(r'\s*(?:static\s+)?(?:const|var)\s+(\w+)', line)
                if am:
                    names.add(am.group(1))
                elif re.search(r'\bload\s*\(|\bpreload\s*\(', line):
                    # load result stored somewhere we do not follow (dict, array, param): assume it may be instantiated
                    if not re.search(r'\b(is|as)\s+(pre)?load|extends', line):
                        r = True
                        break
        if not r and names:
            pat = re.compile(r'\b(%s)\s*\.\s*new\s*\(|set_script\s*\(\s*(%s)\b|\bscript\s*=\s*(%s)\b' % (("|".join(map(re.escape, names)),) * 3))
            r = any(pat.search(src) for src in self._srcs.values())
        self._unsafe[key] = r
        return r

    # ------------------------------------------------------------ nodes the script frees / renames / replaces
    def mutated(self, ci):
        if ci.res in self._mut:
            return self._mut[ci.res]
        paths, dyn = set(), [False]
        bound = {}   # var name -> set of paths it was initialised from

        def lit_path(e):
            if e is None:
                return None
            if e.k == "getnode":
                return e.path
            if e.k == "call" and e.fn == "get_node" and len(e.args) == 1 and e.args[0].k in ("str", "npath"):
                return e.args[0].v
            if e.k == "mcall" and e.name == "get_node" and e.obj.k == "self" and len(e.args) == 1 and e.args[0].k in ("str", "npath"):
                return e.args[0].v
            return None

        def collect_vars(n):
            if isinstance(n, A.Node):
                if n.k == "var" and lit_path(n.f.get("v")) is not None:
                    bound.setdefault(n.name, set()).add(lit_path(n.v))
                for v in n.f.values():
                    collect_vars(v)
            elif isinstance(n, (list, tuple)):
                for x in n:
                    collect_vars(x)

        def target(e):
            p = lit_path(e)
            if p is not None:
                return {p}
            if e is not None and e.k == "name" and e.id in bound:
                return bound[e.id]
            if e is not None and e.k == "attr" and e.obj.k == "self" and e.name in bound:
                return bound[e.name]
            return None

        def visit(n):
            if isinstance(n, A.Node):
                if n.k == "mcall":
                    nm = n.name
                    if nm == "call_deferred" and n.args and n.args[0].k == "str" and n.args[0].v in ("free", "queue_free"):
                        nm = "free"
                    if nm in FREEING:
                        t = target(n.obj)
                        if t:
                            paths.update(t)
                        elif nm == "replace_by":
                            dyn[0] = True
                    if nm == "remove_child":
                        t = target(n.args[0]) if n.args else None
                        if t:
                            paths.update(t)
                        else:
                            dyn[0] = True
                elif n.k == "call" and n.fn == "remove_child":
                    t = target(n.args[0]) if n.args else None
                    if t:
                        paths.update(t)
                    else:
                        dyn[0] = True
                elif n.k == "assign" and n.target.k == "attr" and n.target.name == "name":
                    t = target(n.target.obj)
                    if t:
                        paths.update(t)
                for v in n.f.values():
                    visit(v)
            elif isinstance(n, (list, tuple)):
                for x in n:
                    visit(x)
        collect_vars(ci.node)
        visit(ci.node)
        self._mut[ci.res] = r = (paths, dyn[0])
        return r

    # ------------------------------------------------------------ path typing
    def path_type(self, ci, path):
        """-> ClassInfo | G4 native class name | None for a literal get_node path in code of script `ci`"""
        if ci is None or ci.outer is not None or not path:
            return None
        key = (ci.res, path)
        if key not in self._cache:
            self._cache[key] = self._path_type(ci, path)
        return self._cache[key]

    def _path_type(self, ci, path):
        if path.startswith("/") or ":" in path or path == "." or any(p == ".." for p in path.split("/")):
            return None
        if "%" in path[1:]:
            return None
        own = self.owners(ci.res)
        if not own or self.unsafe(ci):
            return None
        res = None
        for n in own:
            if self._mut_blocks(n, path):
                return None
            tgt = self.resolve(n, path)
            if tgt is None or tgt.unknown:
                return None
            t = self.node_class(tgt)
            if t is None or (res is not None and t is not res and t != res):
                return None
            res = t
        return res

    def _mut_blocks(self, n, path):
        ci = self._ci(n.script) if n.script else None
        for c in (ci.chain() if ci is not None else []):
            paths, dyn = self.mutated(c)
            if dyn:
                return True
            for m in paths:
                if path == m or path.startswith(m + "/"):
                    return True
        return False

    def resolve(self, n, path):
        if path.startswith("%"):
            first, _, rest = path[1:].partition("/")
            cands = []
            for sc in (n, n.owner):
                if sc is None:
                    continue
                for x in sc.walk():
                    if x.unique and x.name == first and (x.owner is sc) and x not in cands:
                        cands.append(x)
            if len(cands) != 1:
                return None
            return self.find(cands[0], rest) if rest else cands[0]
        return self.find(n, path)

    def node_class(self, n):
        if n.script:
            ci = self._ci(n.script)
            return ci
        if n.type and self.api.is_native(n.type):
            return self.api.native_name(n.type)
        return None

    # ------------------------------------------------------------ member vars written from outside their class
    def name_written(self, name):
        """`<expr>.name = …` / `set("name", …)` / property tweens naming it anywhere in the project's scripts"""
        self._load_all()
        key = ("w", name)
        if key not in self._unsafe:
            pat = re.compile(r'\.\s*%s\s*(?:[-+*/%%|&^]|<<|>>)?=(?!=)|\b(?:set|set_deferred|set_indexed|\w*property\w*|tween_\w+)\s*\([^)\n]*["\']%s["\']'
                             % (re.escape(name), re.escape(name)))
            self._unsafe[key] = any(pat.search(src) for src in self._srcs.values())
        return self._unsafe[key]
