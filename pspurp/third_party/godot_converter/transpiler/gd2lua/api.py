"""API DB queries for the transpiler (wraps phase-0 apidb): native classes, builtins, globals, G3->G4 names."""
import functools
import math
import os

import apidb

from common import renames as RN

VALUE_TYPES = {"Vector2", "Vector2i", "Rect2", "Rect2i", "Color", "Transform2D", "Vector3", "Vector3i", "Vector4", "Vector4i",
               "Quaternion", "Basis", "Transform3D", "Plane", "AABB"}
DATA_TYPES = {"Projection", "RID"}
ARRAY_TYPES = {"Array", "PackedByteArray", "PackedInt32Array", "PackedInt64Array", "PackedFloat32Array", "PackedFloat64Array",
               "PackedStringArray", "PackedVector2Array", "PackedVector3Array", "PackedColorArray", "PackedVector4Array"}
STRING_TYPES = {"String", "StringName", "NodePath"}
NUM_TYPES = {"int", "float"}
SCALARS = {"int", "float", "bool", "String", "StringName", "NodePath"}
# GDScript builtin type names usable in code (G4 names)
BUILTIN_NAMES = VALUE_TYPES | DATA_TYPES | ARRAY_TYPES | STRING_TYPES | {"int", "float", "bool", "Dictionary", "Callable", "Signal", "Object"}
# Lua short names of the value-type constructors (hoisted locals)
VCTOR = {"Vector2": "V2", "Vector2i": "V2i", "Rect2": "R2", "Rect2i": "R2i", "Color": "Col", "Transform2D": "T2",
         "Vector3": "V3", "Vector3i": "V3i", "Vector4": "V4", "Vector4i": "V4i",
         "Quaternion": "Quat", "Basis": "Bas", "Transform3D": "T3", "Plane": "Pln", "AABB": "AABB"}


def norm_type(t):
    """'Array[int]' -> 'Array', 'Pool*' -> Packed*, G3 names -> G4."""
    if t is None:
        return None
    if t.endswith("[]"):   # apidb's typed-array return/prop notation ('Node[]', 'Dictionary[]' = Array[Dictionary])
        return "Array"
    if "[" in t:
        t = t.split("[", 1)[0]
    t = RN.builtin_type(t)
    t = RN.cls(t)
    if t in ("Variant", "void", ""):
        return None if t != "void" else "void"
    if t.startswith("enum::") or t.startswith("bitfield::"):
        return "int"
    if t.startswith("typedarray::"):
        return "Array"
    if t == "real":
        return "float"
    if t in VAGUE_CLASSES:
        return OBJ
    return t


# "some Object, class not known statically": dynamic member access, but never a value type (no write-back)
OBJ = "@obj"


# API return types that scripts nearly always downcast ($Label.text): typing them would only send lookups to the wrong class
VAGUE_CLASSES = {"Node", "Object", "RefCounted", "Resource", "CanvasItem", "Node2D", "Control", "Viewport", "Window", "MainLoop",
                 "Texture2D", "Texture", "Reference", "InputEvent", "InputEventWithModifiers", "Spatial", "Node3D", "PhysicsBody2D", "CollisionObject2D"}


class PropInfo(tuple):
    """(type, setter, getter) + .name4"""
    name4 = None
_RT_ACC = None
# Godot 3 methods of builtin types that 4.x (the type database used here) dropped and the runtime has: (return type, arguments)
G3_BMETHODS = {("Basis", "get_orthogonal_index"): ("int", []), ("String", "plus_file"): ("String", [["file", "String"]])}


def rt_accessors():
    """runtime accessor methods per native class (rt_accessors.txt, runtime/tools/dump_accessors.sh) -> {cls: (base, set, set of
    those missing in Godot 3 games)}, or {}"""
    global _RT_ACC
    if _RT_ACC is None:
        _RT_ACC = {}
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rt_accessors.txt")) as f:
                for line in f:
                    if line.startswith("#") or not line.strip():
                        continue
                    parts = line.split()
                    if parts[0] == "!3":   # after the class's own line
                        _RT_ACC[parts[1]][2].update(parts[2:])
                    else:
                        _RT_ACC[parts[0]] = (None if parts[1] == "-" else parts[1], set(parts[2:]), set())
        except OSError:
            pass
    return _RT_ACC


def rt_has(cls, meth, major=4):
    """does the runtime's native class `cls` (G4 name) have accessor method `meth`? (True when the table is missing)"""
    acc = rt_accessors()
    if not acc:
        return True
    seen = 0
    while cls is not None and seen < 64:
        e = acc.get(cls)
        if e is None:
            return False
        if meth in e[1]:
            return major != 3 or meth not in e[2]
        cls, seen = e[0], seen + 1
    return False


# native classes whose runtime form keeps any property (render3d.lua store_any) and has accessors for some of them only
STORE_ANY = {"BaseMaterial3D", "ShaderMaterial", "Mesh", "Environment", "Sky", "ProceduralSkyMaterial", "PhysicalSkyMaterial", "PanoramaSkyMaterial"}


def rt_store_any(cls):
    """-> the class to look accessors up in when `cls` (G4 name) is one of STORE_ANY or derived from one, else None"""
    acc, seen = rt_accessors(), 0
    c = cls = "BaseMaterial3D" if cls in ("StandardMaterial3D", "ORMMaterial3D") else cls
    while c is not None and seen < 64:
        if c in STORE_ANY:
            return cls if cls in acc else None
        c, seen = (acc.get(c) or (None,))[0], seen + 1
    return None


class API:
    _old_cls = None   # {4.x class name: its 3.x name}, 3.x projects

    def __init__(self, major, minor=None):
        self.major = major
        self.db = apidb.load(minor or str(major))
        # G4 db: the runtime implements G4 names, used for G3 scripts after renaming
        self.db4 = self.db if major == 4 else apidb.load("4.4")

    # ---- classes ----
    def is_native(self, name):
        return name in self.db.classes or (self.major == 3 and name in self.db4.classes)

    def native_name(self, name):
        """G4 class name for a (possibly G3) native class name."""
        return RN.cls(name) if self.major == 3 else name

    def bases(self, cls):
        return self.db.bases(cls) or self.db4.bases(RN.cls(cls))

    def is_a(self, cls, base):
        return base in self.bases(cls)

    def func4(self, cls, name):
        """G3 method name -> G4 name on receiver class cls: receiver-scoped renames (CanvasItem.update) match cls or any base"""
        if isinstance(cls, str):
            for b in self.bases(cls) or (cls,):
                if (b, name) in RN.FUNC_SCOPED:
                    return RN.FUNC_SCOPED[(b, name)]
        return RN.func(name, cls)

    @functools.lru_cache(maxsize=None)
    def _name3(self):
        """4.x class name -> 3.x name, for renamed classes. Two 3.x classes can share a 4.x name (Spatial and
        ARVRInterfaceGDNative: Node3D): the one with the same base class counts"""
        out = {}
        for n in self.db.classes:
            c = RN.cls(n)
            if c != n and c not in self.db.classes:
                same = [RN.cls(b) for b in self.db.bases(n)[1:2]] == list(self.db4.bases(c)[1:2])
                if same or c not in out:
                    out[c] = n
        return out

    def _db_for(self, cls):
        if cls in self.db.classes:
            return self.db, cls
        c4 = RN.cls(cls)
        if c4 in self.db4.classes:
            return self.db4, c4
        return None, cls

    @functools.lru_cache(maxsize=None)
    def prop(self, cls, name):
        """-> (type, setter, getter) G4 names, or None."""
        db, c = self._db_for(cls)
        if db is None:
            return None
        r = db.prop(c, name)
        if r is None and self.major == 3:
            n4 = RN.prop(name, c)
            if db is not self.db4:
                r = self.db4.prop(RN.cls(c), n4)
            else:   # cls came in under its 4.x name: a property only 3.x has (pause_mode) is found under the 3.x one
                r = db.prop(c, n4)
                c3 = r is None and self._name3().get(c)
                if c3:
                    db, c, r = self.db, c3, self.db.prop(c3, name)
            if r is None:
                return None
        if r is None:
            return None
        owner, v = r
        typ, setter, getter = v[0], v[1], v[2]
        sdb, scls = db, owner
        if self.major == 3:
            setter, getter = RN.func(setter) if setter else setter, RN.func(getter) if getter else getter
            # prefer the G4 property accessor names when the G4 class has the renamed prop
            n4 = RN.prop(name, RN.cls(c))
            r4 = self.db4.prop(RN.cls(c), n4)
            if r4:
                typ, setter, getter = r4[1][0], r4[1][1], r4[1][2]
                sdb, scls = self.db4, r4[0]
        # indexed properties (texture_margin_left -> set_texture_margin(SIDE_LEFT, v)): the apidb has no index, so a
        # setter/getter shared by several props of the class is not callable with one value: go by name (G.set/G.get)
        if self._shared(sdb, scls, setter, getter):
            setter = getter = None
        out = PropInfo((norm_type(typ), setter or None, getter or None))
        out.name4 = name   # the G4 property name (by-name access: G.get/G.set)
        if self.major == 3:
            n4 = RN.prop(name, RN.cls(c))
            out.name4 = n4 if self.db4.prop(RN.cls(c), n4) else name
        return out

    @staticmethod
    def _shared(db, cls, setter, getter):
        props = db.classes.get(cls, {}).get("props", {})
        for acc, k in ((setter, 1), (getter, 2)):
            if acc and sum(1 for v in props.values() if len(v) > k and v[k] == acc) > 1:
                return True
        return False

    @functools.lru_cache(maxsize=None)
    def method(self, cls, name):
        """-> (ret_type, args, is_vararg) or None."""
        db, c = self._db_for(cls)
        if db is None:
            return None
        r = db.method(c, name)
        if r is None and self.major == 3:
            r = self.db4.method(RN.cls(c), self.func4(c, name))
        if r is None and self.major == 3 and db is self.db4 and self.db is not self.db4:
            # G4 class name (KinematicBody2D -> CharacterBody2D at parse) with a G3-only method (move_and_slide_with_snap)
            for c3 in (k for k, v in RN.CLASS.items() if v == c and k != v):
                if c3 in self.db.classes:
                    r = self.db.method(c3, name)
                    if r is not None:
                        break
        if r is None:
            # property accessors are methods too (get_root, set_mouse_mode, is_visible ...)
            n4 = self.func4(c, name) if self.major == 3 else name   # a 3.x accessor on a 4.x class (NavigationAgent.set_target_location)
            for d2, c2, n in ((db, c, name), (self.db4, RN.cls(c), n4)):
                for b in d2.bases(c2):
                    for pn, pv in d2.classes[b].get("props", {}).items():
                        if pv[2] == n:
                            return (norm_type(pv[0]), [], False)
                        if pv[1] == n:
                            return ("void", [["value", pv[0]]], False)
            return None
        v = r[1]
        if isinstance(v, dict) and "overloads" in v:
            v = v["overloads"][0]
        return (norm_type(v[0]), v[1], len(v) > 2 and "*" in str(v[2:]))

    def signal(self, cls, name):
        db, c = self._db_for(cls)
        if db is None:
            return None
        r = db.signal(c, name)
        if r is None and self.major == 3:
            r = self.db4.signal(RN.cls(c), RN.signal(name))
        return r

    def const(self, cls, name):
        """native class constant/enum value -> number, or ('enum', dict) for an enum name, or None."""
        db, c = self._db_for(cls)
        if db is None:
            return None
        if db is not self.db:   # 3.x: constants that went with the class's new name (Texture.FLAG_FILTER, Texture -> Texture2D)
            if self._old_cls is None:
                self._old_cls = {RN.cls(k): k for k in self.db.classes if RN.cls(k) not in self.db.classes}
            if cls in self._old_cls:
                r = self.const(self._old_cls[cls], name)
                if r is not None:
                    return r
        r = db.const(c, name)
        if r is None and self.major == 3:
            r = self.db4.const(RN.cls(c), RN.enum(name))
        if r is not None:
            return r[1]
        for b in db.bases(c):
            e = db.classes[b].get("enums", {})
            if name in e:
                return ("enum", e[name])
        return None

    # ---- builtins (Variant types) ----
    def _bdb(self, t):
        t4 = norm_type(t)
        if t4 in self.db4.builtins:
            return self.db4.builtins[t4]
        return None

    def bmethod(self, t, name):
        b = self._bdb(t)
        if not b:
            return None
        m = b["methods"].get(name)
        if m is None and self.major == 3:
            m = b["methods"].get(RN.func(name)) or G3_BMETHODS.get((norm_type(t), name))
        if m is None:
            return None
        if isinstance(m, dict) and "overloads" in m:
            m = m["overloads"][0]
        return (norm_type(m[0]), m[1], "s" in (m[2] if len(m) > 2 else ""))

    def bprop(self, t, name):
        b = self._bdb(t)
        if not b:
            return None
        p = b.get("props", {}).get(name)
        return norm_type(p[0]) if p else None

    def bconst(self, t, name):
        b = self._bdb(t)
        if not b:
            return None
        if name in b.get("consts", {}):
            return b["consts"][name]
        for en in b.get("enums", {}).values():
            if name in en:
                return en[name]
        return None

    # ---- globals ----
    def global_const(self, name):
        """@GlobalScope constant -> number (G3 names renamed) or None."""
        v = self.db.global_const(name)
        if v is None and self.major == 3:
            v = self.db4.global_const(RN.enum(name))
        if isinstance(v, str):
            v = {"inf": math.inf, "nan": math.nan}.get(v, None) if v in ("inf", "nan") else _num(v)
        if self.major == 3 and isinstance(v, int) and (name.startswith("KEY_") or name == "SPKEY") and (1 << 24) <= v < (1 << 25):
            # G3 special keys (SPKEY = 1 << 24) as G4 codes (1 << 22): the PSP Lua VM uses float32 numbers, where
            # 16777231 (KEY_LEFT) rounds to 16777232 (KEY_UP); the runtime hands G3 scripts G4 key codes
            v = v - (1 << 24) + (1 << 22)
        return v

    def global_enum(self, name):
        e = self.db.glob["enums"].get(name)
        return e

    def global_func(self, name):
        """-> (ret, args, is_vararg) or None"""
        f = self.db.global_func(name)
        if f is None and self.major == 3:
            f = self.db4.global_func(RN.gfunc(name))
        if f is None:
            return None
        return (norm_type(f[0]), f[1], len(f) > 2 and "*" in str(f[2:]))

    def singleton(self, name):
        s = self.db.singleton(name)
        if s is None and self.major == 3:
            s = self.db4.singleton(RN.cls(name))
        return s


def _num(s):
    try:
        return int(s)
    except ValueError:
        try:
            return float(s)
        except ValueError:
            return None
