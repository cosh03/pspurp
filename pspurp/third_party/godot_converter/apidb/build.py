#!/usr/bin/env python3
"""Build the compact Godot API DB for one engine version from the engine's own dumps.

usage: python -I apidb/build.py <rawdir/<ver>> <out.json.gz>     (rawdir from ref/dump_api.sh)
       python -I apidb/build.py --renames <renames_map_3_to_4.cpp> <out.json>

Sources (all produced by the official binary, see ref/dump_api.sh):
  doc/**.xml      --doctool: classes, builtins, @GlobalScope, @GDScript, property defaults (both majors)
  extension_api.json (4.x) | api.json (3.x): instantiable/refcounted flags, singletons, builtin/class split
Schema (see apidb/README.md): {version, major, classes, builtins, global: {funcs, gdscript, consts, enums, singletons}}
"""
import glob, gzip, json, os, re, sys
import xml.etree.ElementTree as ET


# Godot 3 Variant types documented as classes (3.x api.json lists only Object classes)
G3_VARIANT_TYPES = {"AABB", "Array", "Basis", "Color", "Dictionary", "NodePath", "Plane", "PoolByteArray", "PoolColorArray",
                    "PoolIntArray", "PoolRealArray", "PoolStringArray", "PoolVector2Array", "PoolVector3Array", "Quat", "RID",
                    "Rect2", "String", "Transform", "Transform2D", "Variant", "Vector2", "Vector3", "bool", "float", "int"}


def _type(el):
    if el is None:
        return "void"
    t = el.get("type", "void")
    e = el.get("enum")
    if e:
        return ("bitfield::" if el.get("is_bitfield") == "true" else "enum::") + e
    return t


def _args(el):
    out = []
    params = el.findall("param") + el.findall("argument")
    for p in sorted(params, key=lambda p: int(p.get("index", "0"))):
        a = [p.get("name"), _type(p)]
        if p.get("default") is not None:
            a.append(p.get("default"))
        out.append(a)
    return out


def _flags(el):
    q = (el.get("qualifiers") or "").split()
    return "".join(c for c, k in (("s", "static"), ("v", "virtual"), ("c", "const"), ("*", "vararg")) if k in q)


def _method(el):
    m = [_type(el.find("return")), _args(el)]
    f = _flags(el)
    if f:
        m.append(f)
    return m


def _num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return v


def parse_class_xml(path):
    root = ET.parse(path).getroot()
    c = {"inherits": root.get("inherits")}
    meths = {}
    for el in root.iterfind("methods/method"):
        # overloads (rare, builtins in G3: Color(...) ctors) -> keep a list under name
        meths.setdefault(el.get("name"), []).append(_method(el))
    c["methods"] = {k: (v[0] if len(v) == 1 else {"overloads": v}) for k, v in meths.items()}
    props = {}
    for el in root.iterfind("members/member"):
        p = [_type(el), el.get("setter") or "", el.get("getter") or ""]
        if el.get("default") is not None:
            p.append(el.get("default"))
        props[el.get("name")] = p
    c["props"] = props
    c["signals"] = {el.get("name"): _args(el) for el in root.iterfind("signals/signal")}
    consts, enums = {}, {}
    for el in root.iterfind("constants/constant"):
        v = _num(el.get("value"))
        if el.get("enum"):
            enums.setdefault(el.get("enum"), {})[el.get("name")] = v
        else:
            consts[el.get("name")] = v
    c["consts"], c["enums"] = consts, enums
    ctors = [_args(el) for el in root.iterfind("constructors/constructor")]
    ops = [[el.get("name").replace("operator ", ""), (_args(el)[0][1] if _args(el) else ""), _type(el.find("return"))]
           for el in root.iterfind("operators/operator")]
    if ctors:
        c["ctors"] = ctors
    if ops:
        c["ops"] = ops
    return root.get("name"), c


def _prune(c):
    return {k: v for k, v in c.items() if v not in ({}, [], None)}


def build(raw):
    ver = os.path.basename(os.path.normpath(raw))
    major = int(ver.split(".")[0])
    xmls = {}
    for p in glob.glob(os.path.join(raw, "doc", "**", "*.xml"), recursive=True):
        n, c = parse_class_xml(p)
        xmls[n] = c
    if major >= 4:
        api = json.load(open(os.path.join(raw, "extension_api.json")))
        cls_meta = {c["name"]: c for c in api["classes"]}
        builtin_names = {b["name"] for b in api["builtin_classes"]}
        singletons = {s["name"]: s["type"] for s in api["singletons"]}
        inst = lambda n: cls_meta[n].get("is_instantiable", False)
        ref = lambda n: cls_meta[n].get("is_refcounted", False)
    else:
        api = json.load(open(os.path.join(raw, "api.json")))
        cls_meta = {c["name"].lstrip("_"): c for c in api if c["name"] != "GlobalConstants"}
        builtin_names = G3_VARIANT_TYPES & set(xmls)
        singletons = {c["singleton_name"]: n for n, c in cls_meta.items() if c.get("singleton")}
        inst = lambda n: cls_meta[n].get("instanciable", False)
        ref = lambda n: cls_meta[n].get("is_reference", False)
    classes, builtins = {}, {}
    for n, c in sorted(xmls.items()):
        if n.startswith("@"):
            continue
        if n in builtin_names:
            if major == 3 and n in c["methods"]:  # G3 docs list constructors as methods named like the type
                m = c["methods"].pop(n)
                c["ctors"] = [o[1] for o in (m["overloads"] if isinstance(m, dict) else [m])]
            builtins[n] = _prune(c)
        elif n in cls_meta:
            c["inst"], c["ref"] = bool(inst(n)), bool(ref(n))
            classes[n] = _prune(c)
    gs = xmls.get("@GlobalScope", {})
    gd = xmls.get("@GDScript", {})
    g = {
        # 4.x: @GlobalScope utility functions; 3.x has none (all are in @GDScript)
        "funcs": gs.get("methods", {}),
        "gdscript": gd.get("methods", {}),
        "gdscript_consts": gd.get("consts", {}),
        "consts": gs.get("consts", {}),
        "enums": gs.get("enums", {}),
        "singletons": singletons,
    }
    return {"version": ver, "major": major, "classes": classes, "builtins": builtins, "global": g}


_S = r'"((?:[^"\\]|\\.)*)"'
_PAIR = re.compile(r'^\s*(//)?\s*\{\s*' + _S + r',\s*' + _S + r'\s*\},?\s*(?://\s*(.*))?$')


def _unesc(s):
    return re.sub(r'\\(.)', r'\1', s)


def renames(cpp):
    """Parse godot editor/project_upgrade/renames_map_3_to_4.cpp -> {table: [[old,new]...], table+'_disabled': [[old,new,why]...]}"""
    out, cur = {}, None
    for line in open(cpp, encoding="utf-8"):
        m = re.match(r"^const char \*RenamesMap3To4::(\w+)\[\]\[2\]", line)
        if m:
            cur = m.group(1); out[cur] = []; continue
        if cur and line.startswith("};"):
            cur = None; continue
        m = _PAIR.match(line) if cur else None
        if m and m.group(2):
            old, new = _unesc(m.group(2)), _unesc(m.group(3))
            if m.group(1):
                out.setdefault(cur + "_disabled", []).append([old, new, (m.group(4) or "").strip()])
            else:
                out[cur].append([old, new])
    return out


if __name__ == "__main__":
    if sys.argv[1] == "--renames":
        r = renames(sys.argv[2])
        r = {k: v for k, v in r.items() if not k.startswith("csharp")}
        json.dump(r, open(sys.argv[3], "w"), indent=0, sort_keys=True)
        print(" ".join("%s=%d" % (k, len(v)) for k, v in sorted(r.items())))
    else:
        db = build(sys.argv[1])
        with gzip.open(sys.argv[2], "wt", encoding="utf-8", compresslevel=9) as f:
            json.dump(db, f, separators=(",", ":"), sort_keys=True)
        print(db["version"], "classes", len(db["classes"]), "builtins", len(db["builtins"]),
              "funcs", len(db["global"]["funcs"]), "gdscript", len(db["global"]["gdscript"]),
              "singletons", len(db["global"]["singletons"]))
