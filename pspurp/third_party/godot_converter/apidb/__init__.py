"""Godot API DB (3.5/3.6, 4.0-4.7): classes, builtins, globals per engine version, built from the engines' own dumps.

    import apidb
    db = apidb.load("4.3")              # "3", "3.5", "4.3.1", "4" ... -> best matching dump (see pick())
    db.method("CharacterBody2D", "move_and_slide")   # -> ("CharacterBody2D", ["bool", [], ...]) walks inherits
    db.member("Sprite2D", "position")    # -> ("prop"|"method"|"signal"|"const"|"enum", owner, data) or None
    apidb.renames()["class_renames"]     # Godot's own 3->4 upgrade tables
Data: apidb/data/<ver>.json.gz (schema in apidb/README.md). Rebuild: ref/dump_api.sh on the server.
"""
import functools, gzip, json, os, re

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def versions():
    """Available dump versions, sorted (e.g. ['3.5.3', '3.6.3', '4.0.4', ...])."""
    vs = [f[:-8] for f in os.listdir(DATA) if f.endswith(".json.gz")]
    return sorted(vs, key=_key)


def _key(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def pick(version):
    """Map a project version to a dump: the exact version if dumped, else the newest dump with the same major.minor, else the newest dump of that major
    with minor <= requested (older minors run on the oldest dump of the major), else ValueError."""
    want = _key(str(version))
    if not want:
        raise ValueError("bad version %r" % version)
    if str(version) in versions():
        return str(version)
    same = [v for v in versions() if _key(v)[0] == want[0]]
    if not same:
        raise ValueError("no API dump for Godot %s (have %s)" % (version, ", ".join(versions())))
    if len(want) == 1:
        return same[-1]
    exact = [v for v in same if _key(v)[:2] == want[:2]]
    if exact:
        return exact[-1]
    lower = [v for v in same if _key(v)[:2] < want[:2]]
    return lower[-1] if lower else same[0]


class DB:
    def __init__(self, d):
        self.raw = d
        self.version, self.major = d["version"], d["major"]
        self.classes, self.builtins, self.glob = d["classes"], d["builtins"], d["global"]

    def __repr__(self):
        return "<apidb %s: %d classes>" % (self.version, len(self.classes))

    def has_class(self, name):
        return name in self.classes

    def bases(self, name):
        """[name, parent, ..., 'Object'] (empty if unknown)."""
        out = []
        while name in self.classes and name not in out:
            out.append(name)
            name = self.classes[name].get("inherits")
        return out

    def is_a(self, name, base):
        return base in self.bases(name)

    def _find(self, cls, section, name):
        for c in self.bases(cls):
            v = self.classes[c].get(section, {}).get(name)
            if v is not None:
                return c, v
        return None

    def method(self, cls, name):
        """(owner, [ret, args, flags?]) for class or builtin type; None if missing."""
        if cls in self.builtins:
            v = self.builtins[cls].get("methods", {}).get(name)
            return (cls, v) if v is not None else None
        return self._find(cls, "methods", name)

    def prop(self, cls, name):
        """(owner, [type, setter, getter, default?]); builtins: members like Vector2.x."""
        if cls in self.builtins:
            v = self.builtins[cls].get("props", {}).get(name)
            return (cls, v) if v is not None else None
        return self._find(cls, "props", name)

    def signal(self, cls, name):
        return self._find(cls, "signals", name)

    def const(self, cls, name):
        """(owner, value) for plain constants and enum values of a class/builtin (enum values are class-scoped)."""
        for c in ([cls] if cls in self.builtins else self.bases(cls)):
            e = (self.builtins.get(c) or self.classes.get(c))
            if name in e.get("consts", {}):
                return c, e["consts"][name]
            for vals in e.get("enums", {}).values():
                if name in vals:
                    return c, vals[name]
        return None

    def member(self, cls, name):
        """Resolve an identifier used inside a script extending `cls` (implicit self): kind, owner, data."""
        for kind, fn in (("prop", self.prop), ("method", self.method), ("signal", self.signal), ("const", self.const)):
            r = fn(cls, name)
            if r:
                return (kind,) + r
        for c in self.bases(cls):
            if name in self.classes[c].get("enums", {}):
                return ("enum", c, self.classes[c]["enums"][name])
        return None

    def global_func(self, name):
        """GDScript-level function (@GDScript first, then @GlobalScope utility functions)."""
        return self.glob["gdscript"].get(name) or self.glob["funcs"].get(name)

    def global_const(self, name):
        if name in self.glob["consts"]:
            return self.glob["consts"][name]
        if name in self.glob.get("gdscript_consts", {}):
            return self.glob["gdscript_consts"][name]
        for vals in self.glob["enums"].values():
            if name in vals:
                return vals[name]
        return None

    def singleton(self, name):
        return self.glob["singletons"].get(name)


@functools.lru_cache(maxsize=None)
def load(version):
    v = pick(version)
    with gzip.open(os.path.join(DATA, v + ".json.gz"), "rt", encoding="utf-8") as f:
        return DB(json.load(f))


@functools.lru_cache(maxsize=None)
def renames():
    """Godot's 3->4 upgrade tables: {table: [[old, new], ...], table+'_disabled': [[old, new, why], ...]}.
    *_disabled are renames Godot's regex converter skips as ambiguous; a type-aware pass can apply them per class."""
    with open(os.path.join(DATA, "renames_3to4.json"), encoding="utf-8") as f:
        return json.load(f)


def diff(a, b):
    """API changes from version a to b: {added_classes, removed_classes, changed: {cls: {added: [...], removed: [...]}}}."""
    A, B = load(a), load(b)
    out = {"added_classes": sorted(set(B.classes) - set(A.classes)),
           "removed_classes": sorted(set(A.classes) - set(B.classes)), "changed": {}}
    for c in sorted(set(A.classes) & set(B.classes)):
        add, rem = [], []
        for sec in ("methods", "props", "signals"):
            x, y = A.classes[c].get(sec, {}), B.classes[c].get(sec, {})
            add += ["%s:%s" % (sec[0], n) for n in sorted(set(y) - set(x))]
            rem += ["%s:%s" % (sec[0], n) for n in sorted(set(x) - set(y))]
            if sec == "methods":
                rem += ["sig:%s" % n for n in sorted(set(x) & set(y)) if _arity(x[n]) != _arity(y[n])]
        if add or rem:
            out["changed"][c] = {"added": add, "removed": rem}
    return out


def _arity(m):
    if isinstance(m, dict):
        return tuple(_arity(o) for o in m["overloads"])
    return len(m[1])
