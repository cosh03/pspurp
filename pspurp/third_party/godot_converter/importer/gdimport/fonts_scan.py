"""Collects font uses (font res, size, outline) while scenes/resources convert; fonts.py bakes them."""
from common.variant import ExtRef, SubRef


def _ref_path(conv, v):
    if isinstance(v, ExtRef) and not isinstance(v, SubRef):
        i = conv.ext_ids.get(v.id)
        if i is None and isinstance(v.id, int):
            i = conv.ext_ids.get(str(v.id))
        return conv.ext[i - 1] if i else None
    if isinstance(v, SubRef):
        i = conv.sub_ids.get(v.id)
        if i and conv.sub_raw[i - 1][1] is not None:
            t, sec = conv.sub_raw[i - 1]
            d = dict(sec.props)
            if t == "FontFile" and conv.g3:                 # G3 DynamicFont sub, or its DynamicFontData sub (font_path)
                if isinstance(d.get("font_path"), str) and d["font_path"]:
                    return d["font_path"]
                return _ref_path(conv, d.get("font_data"))
            if t in ("FontVariation",):
                return _ref_path(conv, d.get("base_font"))
            if t == "SystemFont":
                return "default"
    return None


def note_resource(conv, t, props, sec):
    d = dict(props)
    imp = conv.imp
    imp.text.resource(conv, t, props, sec)
    if t == "FontFile" and conv.g3 and "font_data" in d:             # G3 DynamicFont
        f = _ref_path(conv, d["font_data"])
        if f:
            imp.font_use(f, d.get("size", 16), d.get("outline_size", 0))
    elif t == "LabelSettings":
        f = _ref_path(conv, d.get("font")) if d.get("font") is not None else "default"
        imp.font_use(f or "default", d.get("font_size", 16), d.get("outline_size", 0))
        if d.get("font") is None and isinstance(d.get("font_size", 16), (int, float)):
            imp.override_sizes.add((int(round(d.get("font_size", 16))), int(d.get("outline_size", 0) or 0)))
    elif t == "Theme":
        dsize = d.get("default_font_size")
        if d.get("default_font") is not None:
            f = _ref_path(conv, d["default_font"])
            if f and not conv.g3:
                imp.font_use(f, dsize or 16, 0)
                imp.theme_fonts.add(f)
        elif dsize:
            imp.font_use("default", dsize, 0)
        if isinstance(dsize, (int, float)):
            imp.type_sizes.setdefault("", set()).add(int(round(dsize)))
        for k, v in props:
            if "/font_sizes/" in k and isinstance(v, (int, float)):
                imp.font_use("default", v, 0)
                imp.type_sizes.setdefault(k.partition("/font_sizes/")[0], set()).add(int(round(v)))
        for k, v in props:                                     # per-type fonts: "Label/fonts/font = ExtResource(..)"
            if "/fonts/" in k and v is not None:
                f = _ref_path(conv, v)
                if not f or (conv.g3 and (isinstance(v, SubRef) or f.endswith((".tres", ".res")))):
                    continue                                   # G3 DynamicFont resources carry their own size
                ty, _, name = k.partition("/fonts/")
                sz = d.get("%s/font_sizes/%s" % (ty, name)) or d.get("%s/font_sizes/font_size" % ty) or dsize
                imp.font_use(f, sz if isinstance(sz, (int, float)) else (14 if conv.g3 else 16), 0)
                if not conv.g3:
                    imp.theme_fonts.add(f)
        if not conv.g3:   # a type with a size but no font of its own: drawn with the font of its base type (type variations) or the default font
            for k, v in props:
                ty, _, name = k.partition("/font_sizes/")
                if not name or not isinstance(v, (int, float)):
                    continue
                fname = "font" if name == "font_size" else name[:-5] if name.endswith("_size") else name
                t2, seen = ty, set()
                while t2 and t2 not in seen and d.get("%s/fonts/%s" % (t2, fname)) is None:
                    seen.add(t2)
                    t2 = d.get("%s/base_type" % t2)
                fv = d.get("%s/fonts/%s" % (t2, fname)) if t2 and t2 not in seen else d.get("default_font")
                f = _ref_path(conv, fv) if fv is not None else None
                if f and t2 != ty:
                    imp.font_use(f, v, 0)


def note_node(conv, t, props, nd, key):
    imp = conv.imp
    imp.text.node(conv, t, props, nd, key)                    # every node: it keeps their indices
    if t == "Label3D" and not conv.g3:                           # quad3d.lua: own bakes, not at the 2D screen scale
        size, outline = props.get("font_size", 32), props.get("outline_size", 12)
        if all(isinstance(x, (int, float)) for x in (size, outline)):
            imp.font3d.add((_ref_path(conv, props.get("font")) or "default", int(size), int(outline)))
        return
    font = None
    size = None
    for k, v in props.items():
        if k.startswith("theme_override_fonts/") or k.startswith("custom_fonts/"):
            font = _ref_path(conv, v)
            if conv.g3 and (isinstance(v, SubRef) or (font or "").endswith((".tres", ".res"))):
                return                                           # sized by its DynamicFont resource
        elif k.startswith("theme_override_font_sizes/"):
            size = v
    if font or size:
        imp.font_use(font or "default", size, 0)
        if font and not size and not conv.g3:                    # its size comes from the Theme in effect
            imp.themed_fonts |= {(font, ty) for ty in (t, props.get("theme_type_variation")) if ty}
        if not font and isinstance(size, (int, float)) and not conv.g3:
            imp.override_sizes.add((int(round(size)), 0))
    elif t and imp.uses_text(t):
        imp.font_use("default", None, 0)
