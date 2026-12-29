"""TileMap normalisation (G3 TileMap, G4.0-4.2 TileMap layers, 4.3+ TileMapLayer) and TileSet normalisation (ARCH §1.3)."""
import re
import struct

from common.variant import Packed, Typed, GDict, GArray, ExtRef, SubRef

FLIP_H, FLIP_V, TRANSPOSE = 4096, 8192, 16384


def _s16(v):
    v &= 0xFFFF
    return v - 0x10000 if v >= 0x8000 else v


def g3_guess_format(data):
    """tile_data without a format prop (an instanced scene's override: the base scene holds format = 1): the wrong stride reads
    packed positions (y << 16 | x) as tile ids, so pick the stride whose ids stay small."""
    def bad(step):
        if len(data) % step:
            return len(data) + 1
        return sum(1 for i in range(1, len(data), step) if (data[i] & 0x1FFFFFFF) > 0xFFFF)
    return 1 if bad(3) < bad(2) else 0


def g3_cells(data, fmt):
    """G3 tile_data -> flat [x,y,source,ax,ay,alt]*. fmt 1: 3 ints per cell, older: 2."""
    out = []
    step = 3 if fmt == 1 else 2
    for i in range(0, len(data) - step + 1, step):
        pos = data[i] & 0xFFFFFFFF
        t = data[i + 1] & 0xFFFFFFFF
        x, y = _s16(pos), _s16(pos >> 16)
        tid = t & 0x1FFFFFFF
        alt = (FLIP_H if t & (1 << 29) else 0) | (FLIP_V if t & (1 << 30) else 0) | (TRANSPOSE if t & (1 << 31) else 0)
        ax = ay = 0
        if step == 3:
            c = data[i + 2] & 0xFFFFFFFF
            ax, ay = c & 0xFFFF, (c >> 16) & 0xFFFF
        out += [x, y, tid, ax, ay, alt]
    return out


def g4_cells(data):
    """G4 TileMap layer_N/tile_data (format 1/2): 3 ints per cell."""
    out = []
    for i in range(0, len(data) - 2, 3):
        pos = data[i] & 0xFFFFFFFF
        a = data[i + 1] & 0xFFFFFFFF
        b = data[i + 2] & 0xFFFFFFFF
        out += [_s16(pos), _s16(pos >> 16), a & 0xFFFF, (a >> 16) & 0xFFFF, b & 0xFFFF, (b >> 16) & 0xFFFF]
    # source 0xFFFF = -1 (empty) cells are skipped
    res = []
    for i in range(0, len(out), 6):
        if out[i + 2] != 0xFFFF:
            res += out[i:i + 6]
    return res


def layer_bytes(b):
    """4.3+ TileMapLayer tile_map_data: u16 format, then 12 bytes per cell (i16 x, i16 y, u16 src, u16 ax, u16 ay, u16 alt)."""
    out = []
    if len(b) < 2:
        return out
    for off in range(2, len(b) - 11, 12):
        x, y, src, ax, ay, alt = struct.unpack_from("<hhHHHH", b, off)
        if src == 0xFFFF:
            continue
        out += [x, y, src, ax, ay, alt]
    return out


def _vals(v):
    if isinstance(v, Packed):
        return v.values
    if isinstance(v, (list, tuple)):
        return list(v)
    return []


def cell_runs(cells):
    """[x, y, src, ax, ay, alt]* -> [x, y, n, src, ax, ay, alt]*: n equal cells from x to the right, rows top-down
    (cells are sorted by y, x first: Godot stores them in hash order; a layer has one cell per coordinate, so order is free;
    a repeated coordinate keeps its last value)."""
    last = {}
    for i in range(0, len(cells) - 5, 6):
        last[(cells[i + 1], cells[i])] = cells[i + 2:i + 6]
    cells = []
    for (y, x) in sorted(last):
        cells += [x, y] + list(last[(y, x)])
    out, i, m = [], 0, len(cells)
    while i < m:
        x, y, s, ax, ay, alt = cells[i:i + 6]
        k = 1
        while i + 6 * k + 6 <= m and cells[i + 6 * k] == x + k and cells[i + 6 * k + 1] == y and \
                cells[i + 6 * k + 2:i + 6 * k + 6] == [s, ax, ay, alt]:
            k += 1
        out += [x, y, k, s, ax, ay, alt]
        i += 6 * k
    return out


ORDER_MAX = 65536   # runtime TL_ORD_MAX (gdrt.h): G4 cell insertion order kept up to this many cells


def insertion_is_row_order(cells):
    """Godot 4 keeps a layer's cells in a HashMap (insertion order = file order; a repeated coordinate keeps its first slot):
    get_used_cells and the per-cell physics bodies (broadphase order) follow it. True when that equals row order."""
    seen = {}
    for i in range(0, len(cells) - 5, 6):
        seen.setdefault((cells[i + 1], cells[i]), None)
    keys = list(seen)
    return keys == sorted(keys)


def _layer(name="", enabled=True, z=0, ysort=False, mod=None, cells=(), ordered=False):
    # big uniform maps (e.g. 1.4M grass cells) shrink to runs: the runtime reads "runs" (stride 7) like "cells" (stride 6).
    # ordered (G4): runs are row-sorted, so a map whose insertion order differs keeps its cells in file order (up to ORDER_MAX)
    cells = list(cells)
    runs = cell_runs(cells)
    use_runs = len(runs) < len(cells)
    if use_runs and ordered and len(cells) // 6 <= ORDER_MAX and not insertion_is_row_order(cells):
        use_runs = False
    data = ("runs", Packed("PI", runs)) if use_runs else ("cells", Packed("PI", cells))
    return GDict([("name", name), ("enabled", enabled), ("z_index", z), ("y_sort", ysort),
                  ("modulate", mod if mod is not None else Typed("C", [1, 1, 1, 1])), data])


_LAYER_KEYS = ("name", "enabled", "z_index", "y_sort_enabled", "modulate", "tile_data")


def node_layers(conv, t, props, base=None):
    """Replace the raw tile data props of a TileMap/TileMapLayer node with props.tile_layers (edits props).
    base(key): raw value an instanced scene gives this node (instance override), else None. The runtime replaces whole
    layers, so an override that sets only layer_0/tile_data still needs the base's layer_N/z_index, name, modulate..."""
    layers = GArray()
    if t == "TileMapLayer":
        d = props.pop("tile_map_data", None)
        cells = layer_bytes(d.values) if isinstance(d, Packed) and d.kind == "PB" else []
        layers.append(_layer(str(props.get("name", "")), props.get("enabled", True), props.get("z_index", 0),
                             props.get("y_sort_enabled", False), props.get("modulate"), cells, ordered=True))
    elif conv.g3:
        fmt = props.pop("format", None)
        d = props.pop("tile_data", None)
        ysort = props.get("cell_y_sort")
        if base is not None:   # instance override (e.g. a derived level giving the TileMap its own tile_set): base cells
            if d is None:
                d = base("tile_data")
                if fmt is None:
                    fmt = base("format")
            if ysort is None:
                ysort = base("cell_y_sort")
        cells = g3_cells(_vals(d), fmt if fmt is not None else g3_guess_format(_vals(d)))
        layers.append(_layer("", True, 0, bool(ysort or False), None, cells))
    else:
        props.pop("format", None)
        idx = sorted({int(m.group(1)) for k in props for m in [re.match(r"layer_(\d+)/", k)] if m})
        if "tile_data" in props:            # 4.0 dev format without layers
            idx = sorted(set(idx) | {0})
            props.setdefault("layer_0/tile_data", props.pop("tile_data"))
        if base is not None and not idx and "tile_data" not in props:
            return             # instance without tile overrides: the base scene's tile_layers stay
        if base is not None:   # layers the base scene defines (Godot keeps them; the runtime array is positional)
            n = 0
            while n < 64 and (n <= max(idx or [0]) or any(base("layer_%d/%s" % (n, k)) is not None for k in _LAYER_KEYS)):
                n += 1
            idx = sorted(set(idx) | set(range(n)))
        if not idx:
            idx = [0]
        for n in range(max(idx) + 1):   # positional: a gap (layer_0 and layer_2 set) still is a layer
            pre = "layer_%d/" % n
            g = {k[len(pre):]: props.pop(k) for k in [k for k in props if k.startswith(pre)]}
            if base is not None:
                for k in _LAYER_KEYS:
                    if k not in g:
                        v = base(pre + k)
                        if v is not None:
                            g[k] = v
            layers.append(_layer(str(g.get("name", "")), g.get("enabled", True), g.get("z_index", 0),
                                 g.get("y_sort_enabled", False), g.get("modulate"), g4_cells(_vals(g.get("tile_data"))),
                                 ordered=True))
    props["tile_layers"] = layers


# ---------------- TileSet
_G4KEY = re.compile(r"^(-?\d+):(-?\d+)/(.*)$")


def _v2i(v, d=(0, 0)):
    if isinstance(v, Typed):
        return Typed("V2i", [int(v.args[0]), int(v.args[1])])
    return Typed("V2i", list(d))


def tileset(conv, props):
    """Normalised TileSet p table (encoded). G4: sources/N -> inline source dicts; G3: numbered tiles -> sources."""
    if conv.g3:
        return _g3_tileset(conv, props)
    p, sources = {}, GDict()
    for k, v in props:
        m = re.match(r"^sources/(\d+)$", k)
        if m:
            sources.append((int(m.group(1)), v))
        else:
            p[k] = conv.e(v)
    out_sources = ["D"]
    for sid, ref in sources:
        out_sources += [sid, _g4_source(conv, ref)]
    p["sources"] = out_sources
    p.setdefault("tile_size", ["V2i", 16, 16])
    return p


def _sub_section(conv, ref):
    if isinstance(ref, SubRef):
        i = conv.sub_ids.get(ref.id)
        if i is not None:
            return conv.sub_raw[i - 1]
    return None, None


def _g4_source(conv, ref):
    t, sec = _sub_section(conv, ref)
    if sec is None:
        return conv.e(ref)                 # external source resource: keep the reference
    if t != "TileSetAtlasSource":
        d = ["D", "type", t]
        for k, v in sec.props:
            d += [k, conv.e(v)]
        return d
    src = {"texture": None, "region_size": Typed("V2i", [16, 16]), "margins": Typed("V2i", [0, 0]),
           "separation": Typed("V2i", [0, 0])}
    tiles = {}
    rest = []
    for k, v in sec.props:
        m = _G4KEY.match(k)
        if not m:
            if k == "texture_region_size":
                src["region_size"] = _v2i(v, (16, 16))
            elif k in ("margins", "separation"):
                src[k] = _v2i(v)
            elif k == "texture":
                src["texture"] = v
            elif k != "resource_name":
                rest.append((k, v))
            continue
        key = "%s,%s" % (m.group(1), m.group(2))
        tl = tiles.setdefault(key, {"size": Typed("V2i", [1, 1]), "alts": {}})
        sub = m.group(3)
        m2 = re.match(r"^(\d+)(?:/(.*))?$", sub)
        if m2:
            alt = int(m2.group(1))
            tgt = tl if alt == 0 else tl["alts"].setdefault(alt, {})
            if m2.group(2) is None:
                continue
            _tile_prop(tgt, m2.group(2), v)
        elif sub == "size_in_atlas":
            tl["size"] = _v2i(v, (1, 1))
        elif sub.startswith("animation_"):
            tl.setdefault("anim", {})[sub[len("animation_"):]] = v
        else:
            tl.setdefault("x", {})[sub] = v
    res = conv.tex_res(src["texture"])
    if res:                                # tile cells: per-region resampling of the atlas (textures.resample)
        (rw, rh), (mx, my), (sx, sy) = (src[k].args for k in ("region_size", "margins", "separation"))
        for key, tl in tiles.items():
            ax, ay = (int(v) for v in key.split(","))
            nx, ny = (max(1, int(v)) for v in tl["size"].args[:2])
            conv.imp.note_tex_rect(res, mx + ax * (rw + sx), my + ay * (rh + sy), nx * rw + (nx - 1) * sx, ny * rh + (ny - 1) * sy,
                                   tile=True)
    out = ["D", "texture", conv.e(src["texture"]), "region_size", conv.e(src["region_size"]),
           "margins", conv.e(src["margins"]), "separation", conv.e(src["separation"])]
    for k, v in rest:
        out += [k, conv.e(v)]
    tl_out = ["D"]
    for key, tl in tiles.items():
        tl_out += [key, _enc_tile(conv, tl)]
    out += ["tiles", tl_out]
    return out


def _tile_prop(tgt, path, v):
    m = re.match(r"^physics_layer_(\d+)/polygon_(\d+)/(points|one_way|one_way_margin)$", path)
    if m:
        polys = tgt.setdefault("collision", {})
        pk = (int(m.group(1)), int(m.group(2)))
        polys.setdefault(pk, {})[m.group(3)] = v
        return
    m = re.match(r"^physics_layer_(\d+)/(.*)$", path)
    if m:
        tgt.setdefault("physics", {})["%s/%s" % (m.group(1), m.group(2))] = v
        return
    m = re.match(r"^terrains_peering_bit/(.*)$", path)
    if m:
        tgt.setdefault("peering", {})[m.group(1)] = v
        return
    m = re.match(r"^custom_data_(\d+)$", path)
    if m:
        tgt.setdefault("custom", {})[int(m.group(1))] = v
        return
    tgt[path] = v


def _enc_tile(conv, tl):
    out = ["D"]
    for k, v in tl.items():
        if k == "alts":
            if v:
                a = ["D"]
                for aid, ad in v.items():
                    a += [aid, _enc_tile(conv, ad)]
                out += ["alts", a]
        elif k == "collision":
            arr = ["A"]
            for (layer, _pi), d in sorted(v.items()):
                arr.append(["D", "layer", layer, "poly", conv.e(d.get("points", Packed("PV2", []))),
                            "one_way", bool(d.get("one_way", False)), "one_way_margin", conv.e(d.get("one_way_margin", 1.0))])
            out += ["collision", arr]
        elif isinstance(v, dict):
            d = ["D"]
            for kk, vv in v.items():
                d += [kk, conv.e(vv)]
            out += [k, d]
        else:
            out += [k, conv.e(v)]
    return out


# ---- G3 TileSet: "<id>/<prop>" keys
def _shape_poly(conv, ref, xform, origin):
    """G3 tile shape (Shape2D sub) -> polygon points relative to the tile centre (G4 convention)."""
    t, sec = _sub_section(conv, ref)
    if sec is None:
        return None
    d = dict(sec.props)
    pts = []
    if t == "ConvexPolygonShape2D" or t == "ConcavePolygonShape2D":
        v = d.get("points") or d.get("segments")
        vals = v.values if isinstance(v, Packed) else []
        pts = [(vals[i], vals[i + 1]) for i in range(0, len(vals) - 1, 2)]
    elif t == "RectangleShape2D":
        if "size" in d:
            w, h = d["size"].args[0] / 2, d["size"].args[1] / 2
        else:
            ex = d.get("extents", Typed("V2", [10, 10]))
            w, h = ex.args
        pts = [(-w, -h), (w, -h), (w, h), (-w, h)]
    else:
        return None
    a = xform.args if isinstance(xform, Typed) else [1, 0, 0, 1, 0, 0]
    flat = []
    for x, y in pts:
        X = a[0] * x + a[2] * y + a[4] - origin[0]
        Y = a[1] * x + a[3] * y + a[5] - origin[1]
        flat += [X, Y]
    return Packed("PV2", flat)


def _navpoly_dict(conv, ref, shift):
    """G3 tile NavigationPolygon sub -> {vertices (centre-relative, + navigation_offset), polygons} for the runtime."""
    t, sec = _sub_section(conv, ref)
    if sec is None or t != "NavigationPolygon":
        return None
    d = dict(sec.props)
    v = d.get("vertices")
    vals = v.values if isinstance(v, Packed) else []
    flat = []
    for i in range(0, len(vals) - 1, 2):
        flat += [vals[i] + shift[0], vals[i + 1] + shift[1]]
    polys = ["A"]
    for p in (d.get("polygons") or []):
        if isinstance(p, Packed):
            polys.append(["PI"] + [int(x) for x in p.values])
    if len(polys) == 1 or not flat:
        return None
    return ["D", "vertices", ["PV2"] + flat, "polygons", polys]


def _g3_tile_nav(conv, d, mode, ax, ay, origin):
    """3.x tile navigation: single tiles `navigation` (+ navigation_offset), autotiles `autotile/navpoly_map` [coord, poly, ...]."""
    off = d.get("navigation_offset", Typed("V2", [0, 0])).args
    shift = (off[0] - origin[0], off[1] - origin[1])
    refs = []
    if mode == 0:
        if d.get("navigation") is not None:
            refs.append(d.get("navigation"))
    else:
        m = d.get("autotile/navpoly_map") or []
        items = list(m)
        for i in range(0, len(items) - 1, 2):
            c = items[i]
            if isinstance(c, Typed) and (int(c.args[0]), int(c.args[1])) == (ax, ay):
                refs.append(items[i + 1])
    out = ["A"]
    for r in refs:
        nd = _navpoly_dict(conv, r, shift)
        if nd:
            out.append(nd)
    return out if len(out) > 1 else None


def _g3_tileset(conv, props):
    by = {}
    rest = {}
    for k, v in props:
        m = re.match(r"^(\d+)/(.*)$", k)
        if m:
            by.setdefault(int(m.group(1)), {})[m.group(2)] = v
        else:
            rest[k] = conv.e(v)
    sources = ["D"]
    first_size = None
    for tid in sorted(by):
        d = by[tid]
        reg = list(d.get("region", Typed("R2", [0, 0, 0, 0])).args)
        if not reg[2] or not reg[3]:                    # empty region = the whole texture
            tx = d.get("texture")
            i = conv.ext_ids.get(tx.id) if isinstance(tx, ExtRef) and not isinstance(tx, SubRef) else None
            size = conv.imp.tex_size(conv.ext[i - 1]) if i else None
            if size:
                reg[2], reg[3] = size
        mode = d.get("tile_mode", 0)
        sep = int(d.get("autotile/spacing", 0))
        if mode == 0:
            ts = (int(reg[2]), int(reg[3]))
            grid = [(0, 0)]
        else:
            t = d.get("autotile/tile_size", Typed("V2", [16, 16])).args
            ts = (int(t[0]), int(t[1]))
            cols = max(1, int((reg[2] + sep) // (ts[0] + sep))) if ts[0] else 1
            rows = max(1, int((reg[3] + sep) // (ts[1] + sep))) if ts[1] else 1
            grid = [(x, y) for y in range(rows) for x in range(cols)]
        if first_size is None and ts[0] and ts[1]:
            first_size = ts
        txr = conv.tex_res(d.get("texture"))
        for (ax, ay) in grid:              # tile cells: per-region resampling of the texture (textures.resample)
            conv.imp.note_tex_rect(txr, reg[0] + ax * (ts[0] + sep), reg[1] + ay * (ts[1] + sep), ts[0], ts[1], tile=True)
        off = d.get("tex_offset", Typed("V2", [0, 0])).args
        origin = (ts[0] / 2.0, ts[1] / 2.0)
        tl = ["D"]
        shapes = d.get("shapes") or GArray()
        zmap = {}
        zm = d.get("autotile/z_index_map")
        for ent in (zm or []):
            pass
        for (ax, ay) in grid:
            td = ["D", "size", ["V2i", 1, 1]]
            if off[0] or off[1]:
                td += ["texture_origin", ["V2i", -int(off[0]), -int(off[1])]]
            if d.get("modulate") is not None:
                td += ["modulate", conv.e(d["modulate"])]
            if d.get("z_index"):
                td += ["z_index", d["z_index"]]
            coll = ["A"]
            for sh in shapes:
                sd = sh if isinstance(sh, GDict) else GDict()
                ac = sd.get("autotile_coord", Typed("V2", [0, 0]))
                if mode != 0 and (int(ac.args[0]), int(ac.args[1])) != (ax, ay):
                    continue
                poly = _shape_poly(conv, sd.get("shape"), sd.get("shape_transform"), origin)
                if poly is None:
                    if sd.get("shape") is not None:
                        coll.append(["D", "layer", 0, "shape", conv.e(sd.get("shape")), "xform", conv.e(sd.get("shape_transform"))])
                    continue
                coll.append(["D", "layer", 0, "poly", conv.e(poly), "one_way", bool(sd.get("one_way", False)),
                             "one_way_margin", conv.e(sd.get("one_way_margin", 1.0))])
            if len(coll) > 1:
                td += ["collision", coll]
            nav = _g3_tile_nav(conv, d, mode, ax, ay, origin)
            if nav:
                td += ["nav", nav]
            tl += ["%d,%d" % (ax, ay), td]
        src = ["D", "texture", conv.e(d.get("texture")), "region_size", ["V2i", ts[0], ts[1]],
               "margins", ["V2i", int(reg[0]), int(reg[1])], "separation", ["V2i", sep, sep],
               "name", str(d.get("name", "")), "g3_mode", mode, "g3_region", ["R2"] + [float(v) for v in reg]]
        if any(isinstance(s, GDict) and s.get("one_way") for s in shapes):    # TileSet.tile_get_shape_one_way(id, shape): the margin, false = solid
            src += ["g3_one_way", ["A"] + [conv.e(s.get("one_way_margin", 1.0)) if isinstance(s, GDict) and s.get("one_way") else False for s in shapes]]
        if mode == 1:
            src += ["bitmask_mode", d.get("autotile/bitmask_mode", 0), "bitmask_flags", conv.e(d.get("autotile/bitmask_flags", GArray()))]
        src += ["tiles", tl]
        sources += [tid, src]
    rest["sources"] = sources
    rest["tile_size"] = ["V2i", first_size[0], first_size[1]] if first_size else ["V2i", 16, 16]
    return rest


# ---- GridMap
def gridmap_cells(data):
    """GridMap `data` {"cells": 3 ints per cell: key low (x | y << 16), key high (z), item | rotation << 16} -> the text of
    `__gm_cells` (runtime/c/gridmap.c l_data): 12 base64 letters per cell = x, y, z, item (u16 little endian), rotation (u8).
    The original numbers need 32 bits, Lua on the PSP holds 24. None: no cells in it."""
    import base64
    cells = data.get("cells") if isinstance(data, GDict) else None
    if cells is None:
        return None
    v = [int(x) & 0xFFFFFFFF for x in (cells.values if isinstance(cells, Packed) else cells.args if isinstance(cells, Typed) else cells)]
    if len(v) % 3:                                      # the engine refuses it too
        return None
    out = bytearray()
    for i in range(0, len(v), 3):
        out += struct.pack("<IHHB", v[i], v[i + 1] & 0xFFFF, v[i + 2] & 0xFFFF, v[i + 2] >> 16 & 31)
    return base64.b64encode(bytes(out)).decode("ascii")


def gridmap_node(conv, props):
    if "data" in props:
        s = gridmap_cells(props["data"])
        if s is not None:
            del props["data"]
            props["__gm_cells"] = s
    conv.imp.gridmaps.append(props.get("bake_navigation") is True)


def mesh_library(conv, props):
    """MeshLibrary resource: editor previews are left out unless a script asks for them; navigation meshes are noted (no 3D
    navigation in the runtime -> report.json "partial")."""
    if any(re.match(r"item/\d+/nav(igation_)?mesh$", str(k)) and v is not None for k, v in props):
        conv.imp.meshlib_nav = True
    if any(str(k).endswith("/preview") for k, _ in props) and not conv.imp.script_mentions("get_item_preview"):
        props = [(k, v) for k, v in props if not str(k).endswith("/preview")]
    return props
