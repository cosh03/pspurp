"""Imported 3D files (.glb / .gltf / .obj) read directly, without a real-Godot dump: produces the same dump dict as
importer/addons/pspm3d/export{3,4}.gd (work/3d/M3D.md section 1) so mesh3d.Mesh3D turns it into .m3d + scene Lua.

Mirrors what the Godot glTF / OBJ importers build (sources: 3.6 modules/gltf/gltf_document.cpp, gltf_light/camera,
editor/import/resource_importer_scene.cpp + resource_importer_obj.cpp; 4.x the same importer with the 4.x material class):
- scene = root Spatial/Node3D (import option nodes/root_type, root_scale) + one node per glTF node of the loaded scene
  (MeshInstance / Camera / lights by KHR_lights_punctual / Spatial), names made unique over ALL glTF nodes in index order
  (G3 legacy names: only [A-Za-z0-9_ -] survive, duplicates get " 2"; G4: Node.validate_node_name, duplicates get "2");
- meshes: one ArrayMesh per glTF mesh, one surface per primitive, triangle winding flipped to Godot's (indices k+1 <-> k+2,
  generated 0,2,1 without indices); normals/UV/COLOR_0 as given (no generated normals, like Godot);
- materials: albedo = baseColorFactor linear -> sRGB, baseColorTexture, doubleSided -> cull disabled, alphaMode BLEND /
  MASK (alphaCutoff), KHR_materials_unlit, emissiveFactor; G3 sets vertex_color_use_as_albedo on every glTF material, G4
  only on surfaces with COLOR_0; texture filter/repeat from the sampler (G3 >= 3.4 and G4; older G3: filter+repeat).
- OBJ (importer "wavefront_obj" = one Mesh resource, "scene" = root + one MeshInstance per `o` object): faces fanned and
  emitted b,a,c like ResourceImporterOBJ, vt v flipped, missing normals generated (flat, or smoothed per `s` group), mtllib
  Kd / d / Tr / map_Kd.
Not imported (noted): skins (mesh kept, bones dropped), morph targets, animations, import-hint suffixes (-col, -colonly ...).
"""
import base64
import json
import math
import os
import re
import struct

GLB_MAGIC = b"glTF"
CT = {5120: ("b", 127.0), 5121: ("B", 255.0), 5122: ("h", 32767.0), 5123: ("H", 65535.0), 5125: ("I", None),
      5126: ("f", None)}
NCOMP = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}
# glTF mode -> dump prim (Godot 4 numbering: 0 points, 1 lines, 2 line strip, 3 triangles, 4 triangle strip); like
# Godot, line loops/strips become lines and fans become (wrong) triangle lists
MODE_PRIM = {0: 0, 1: 1, 2: 1, 3: 1, 4: 3, 5: 4, 6: 3}
IDENT = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
IMG_MIME = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/bmp": ".bmp"}
MIN_NEAREST = (9728, 9984, 9986)


def to_srgb(c):
    """Godot Color::to_srgb / linear_to_srgb on r,g,b (alpha unchanged)."""
    return [_f32(12.92 * x if x < 0.0031308 else 1.055 * math.pow(x, 1.0 / 2.4) - 0.055) for x in c[:3]] + list(c[3:])


def _f32(x):
    return struct.unpack("<f", struct.pack("<f", x))[0]


# ---- glTF container
def load(path):
    """-> (json dict, [buffer bytes]) for a .glb or .gltf file (external .bin files and data: URIs resolved)."""
    with open(path, "rb") as f:
        b = f.read()
    bins = []
    if b[:4] == GLB_MAGIC:
        ver, total = struct.unpack_from("<II", b, 4)
        if ver != 2:
            raise ValueError("glTF binary version %d (only 2)" % ver)
        off, j = 12, None
        while off + 8 <= min(total, len(b)):
            n, typ = struct.unpack_from("<II", b, off)
            chunk = b[off + 8:off + 8 + n]
            if typ == 0x4E4F534A:            # JSON
                j = json.loads(chunk.decode("utf-8"))
            elif typ == 0x004E4942:          # BIN
                bins.append(chunk)
            off += 8 + n + (-n % 4)
        if j is None:
            raise ValueError("glb without a JSON chunk")
    else:
        j = json.loads(b.decode("utf-8-sig"))
    base = os.path.dirname(path)
    bufs = []
    for i, bd in enumerate(j.get("buffers", [])):
        uri = bd.get("uri")
        if uri is None:
            bufs.append(bins[0] if bins and i == 0 else b"")
        else:
            bufs.append(_uri_bytes(uri, base))
    return j, bufs


def _uri_bytes(uri, base):
    if uri.startswith("data:"):
        return base64.b64decode(uri.split(",", 1)[1])
    from urllib.parse import unquote
    with open(os.path.join(base, unquote(uri)), "rb") as f:
        return f.read()


def accessor(j, bufs, i):
    """Decode accessor i -> list of tuples (normalized ints -> floats like Godot's _decode_accessor)."""
    a = j["accessors"][i]
    nc = NCOMP[a["type"]]
    fmt, norm = CT[a["componentType"]]
    size = struct.calcsize(fmt)
    cnt = a["count"]
    out = [(0.0,) * nc] * cnt
    if "bufferView" in a:
        bv = j["bufferViews"][a["bufferView"]]
        data = bufs[bv.get("buffer", 0)]
        start = bv.get("byteOffset", 0) + a.get("byteOffset", 0)
        stride = bv.get("byteStride") or size * nc
        if stride == size * nc:
            flat = struct.unpack_from("<%d%s" % (cnt * nc, fmt), data, start)
            out = [flat[k * nc:(k + 1) * nc] for k in range(cnt)]
        else:
            el = "<%d%s" % (nc, fmt)
            out = [struct.unpack_from(el, data, start + k * stride) for k in range(cnt)]
    sp = a.get("sparse")
    if sp:
        out = list(out)
        ix, vs = sp["indices"], sp["values"]
        ifmt = CT[ix["componentType"]][0]
        bvi, bvv = j["bufferViews"][ix["bufferView"]], j["bufferViews"][vs["bufferView"]]
        idx = struct.unpack_from("<%d%s" % (sp["count"], ifmt), bufs[bvi.get("buffer", 0)],
                                 bvi.get("byteOffset", 0) + ix.get("byteOffset", 0))
        vals = struct.unpack_from("<%d%s" % (sp["count"] * nc, fmt), bufs[bvv.get("buffer", 0)],
                                  bvv.get("byteOffset", 0) + vs.get("byteOffset", 0))
        for k, t in enumerate(idx):
            out[t] = vals[k * nc:(k + 1) * nc]
    if a.get("normalized") and norm:
        out = [tuple(max(x / norm, -1.0) for x in t) for t in out]
    elif fmt != "f":
        out = [tuple(float(x) for x in t) for t in out]
    return out


def _flat(rows, n):
    o = []
    for r in rows:
        o.extend(float(x) for x in r[:n])
    return o


# ---- naming
_LEGACY_BAD = re.compile(r"[^a-zA-Z0-9_ -]+")


class Names:
    """GLTFDocument::_gen_unique_name (one set per imported file)."""

    def __init__(self, g3):
        self.g3, self.used = g3, set()

    def sanitize(self, s):
        if self.g3:
            return _LEGACY_BAD.sub("", s)
        for ch in (".", ":", "@", "/", '"', "%"):       # 4.x String::validate_node_name replaces them with "_"
            s = s.replace(ch, "_")
        return s

    def unique(self, s):
        s = self.sanitize(s)
        idx, name = 1, s
        while True:
            name = s if idx == 1 else s + (" " if self.g3 else "") + str(idx)
            if name not in self.used:
                break
            idx += 1
        self.used.add(name)
        return name


# ---- node transforms
def node_xf(nd):
    """glTF node -> dump xf (Basis rows then origin): matrix (column-major) or T * R * S."""
    m = nd.get("matrix")
    if m:
        return [float(m[0]), float(m[4]), float(m[8]), float(m[1]), float(m[5]), float(m[9]),
                float(m[2]), float(m[6]), float(m[10]), float(m[12]), float(m[13]), float(m[14])]
    x, y, z, w = [float(v) for v in nd.get("rotation", (0, 0, 0, 1))]
    sx, sy, sz = [float(v) for v in nd.get("scale", (1, 1, 1))]
    tx, ty, tz = [float(v) for v in nd.get("translation", (0, 0, 0))]
    r = [[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
         [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
         [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]
    s = (sx, sy, sz)
    return [_f32(r[i][k] * s[k]) for i in range(3) for k in range(3)] + [tx, ty, tz]    # (Godot: float32)


# ---- glTF -> dump
class GltfScene:
    """One .glb/.gltf -> dump parts: meshes {key: mesh}, scene {"nodes": [...]}, images {key: abs path}, notes."""

    def __init__(self, path, res, g3, minor=None, opts=None, imgdir=None, tex_keys=None, mat_file=None):
        """mat_file(path) -> material dict of an external material file (G3 materials/storage), None = not used."""
        self.path, self.res, self.g3 = path, res, g3
        self.mat_file = mat_file
        self.minor = minor if minor is not None else (6 if g3 else 1)
        self.opts = opts or {}
        self.imgdir = imgdir
        self.tex_keys = tex_keys or (lambda r: False)    # res path -> True when the project ships it as a texture
        self.meshes, self.images, self.notes = {}, {}, {}
        self._img, self._mats = {}, {}

    def note(self, s):
        self.notes[s] = self.notes.get(s, 0) + 1

    def build(self):
        j, bufs = load(self.path)
        self.j, self.bufs = j, bufs
        names = Names(self.g3)
        stem = os.path.splitext(os.path.basename(self.path))[0]
        scenes = j.get("scenes") or []
        si = j.get("scene", 0)
        if scenes and si < len(scenes):
            roots = list(scenes[si].get("nodes", []))
            sn = scenes[si].get("name") or ""
            scene_name = sn if sn and not sn.startswith("Scene") else stem
        else:
            kids = {c for nd in j.get("nodes", []) for c in nd.get("children", [])}
            roots = [i for i in range(len(j.get("nodes", []))) if i not in kids]
            scene_name = stem
        if not self.g3 or self.minor <= 3:
            # 4.x and the 3.0-3.3 importer (editor_scene_importer_gltf.cpp) reserve the scene name first; 3.4+
            # GLTFDocument (checked: 3.6) reserves it after the nodes
            scene_name = names.unique(scene_name)
        for m in j.get("meshes", []):                       # _parse_meshes names its ArrayMeshes first
            names.unique("%s_%s" % (scene_name, m.get("name") or "mesh"))
        gnodes = j.get("nodes", [])
        nname = []
        for nd in gnodes:                                   # _assign_scene_names: index order
            n = nd.get("name") or ""
            if not n:
                n = "Mesh" if "mesh" in nd else (("Camera" if self.g3 else "Camera3D") if "camera" in nd else "Node")
            nname.append(names.unique(n))
        # GODOT_single_root: node 0 is the scene's root itself (4.2+ reads it so). GDRE writes the scenes it recovers that way for
        # every version, with the names the game's own import had given
        gdre = "GDRE" in str((j.get("asset") or {}).get("generator") or "")
        single = "GODOT_single_root" in (j.get("extensionsUsed") or []) and len(roots) == 1 and (gdre or (not self.g3 and self.minor >= 2))
        if single and gdre:
            nname = [nd.get("name") or n for nd, n in zip(gnodes, nname)]
        if j.get("skins"):
            self.note("glTF skin (bones dropped, mesh kept)")
        if j.get("animations"):
            self.note("glTF animations (not imported)")
        rt = str(self.opts.get("nodes/root_type") or ("Spatial" if self.g3 else "Node3D")).split(" ")[0]
        rs = float(self.opts.get("nodes/root_scale", 1.0) or 1.0)
        rn = str(self.opts.get("nodes/root_name") or "Scene Root")
        root_name = stem if rn == "Scene Root" or not self.g3 else rn
        xf = list(IDENT)
        if rs != 1.0:
            xf[0] = xf[4] = xf[8] = rs
        nodes = [{"name": root_name, "type": rt, "parent": -1, "xf": xf, "visible": True, "mesh": None, "props": {}}]
        self.mesh_n = 0
        self.mesh_key = {}
        lights = ((j.get("extensions") or {}).get("KHR_lights_punctual") or {}).get("lights") or []
        seen = set()

        def walk(i, parent):
            if i in seen or i >= len(gnodes):
                return
            seen.add(i)
            nd = gnodes[i]
            e = {"name": nname[i], "type": "Spatial", "parent": parent, "xf": node_xf(nd), "visible": True, "mesh": None,
                 "props": {}}
            li = ((nd.get("extensions") or {}).get("KHR_lights_punctual") or {}).get("light")
            if "mesh" in nd:
                e["type"] = "MeshInstance"
                e["mesh"] = self.mesh(nd["mesh"])
                if nd.get("weights") or "skin" in nd:
                    self.note("skinned / morphed mesh instance (static pose)")
            elif "camera" in nd:
                e["type"] = "Camera"
                e["props"] = self.camera(j["cameras"][nd["camera"]])
            elif li is not None and li < len(lights):
                e["type"], e["props"] = self.light(lights[li])
            if not self.g3:
                e["type"] = {"Spatial": "Node3D", "MeshInstance": "MeshInstance3D", "Camera": "Camera3D",
                             "DirectionalLight": "DirectionalLight3D", "OmniLight": "OmniLight3D",
                             "SpotLight": "SpotLight3D"}.get(e["type"], e["type"])
            me = len(nodes)
            nodes.append(e)
            for c in nd.get("children", []):
                walk(c, me)

        for r in roots:
            walk(r, 0)
        if single and len(nodes) > 1:
            top = nodes.pop(0)
            nodes[0].update(name=top["name"], xf=[v * rs if k < 9 else v for k, v in enumerate(nodes[0]["xf"])])
            if nodes[0]["type"] == ("Spatial" if self.g3 else "Node3D"):
                nodes[0]["type"] = rt
            for e in nodes:
                e["parent"] -= 1
        if j.get("animations"):                 # Godot adds an AnimationPlayer under the root (clips not imported)
            nodes.append({"name": "AnimationPlayer", "type": "AnimationPlayer", "parent": 0, "xf": None,
                          "visible": True, "mesh": None, "props": {}})
        return {"nodes": nodes}

    # -- cameras / lights (GLTFCamera / GLTFLight to_node)
    def camera(self, c):
        p = {}
        if c.get("type") == "orthographic":
            o = c.get("orthographic") or {}
            p["projection"] = 1
            p["size"] = float(o.get("ymag", 0.5)) * 2.0
            p["near"] = float(o.get("znear", 0.05))
            p["far"] = float(o.get("zfar", 4000.0))
        else:
            o = c.get("perspective") or {}
            p["projection"] = 0
            p["fov"] = math.degrees(float(o.get("yfov", math.radians(75.0))))
            p["near"] = float(o.get("znear", 0.05))
            p["far"] = float(o.get("zfar", 4000.0))
        return p

    def light(self, l):
        col = to_srgb([float(x) for x in (l.get("color") or [1, 1, 1])[:3]])
        p = {"light_color": ["C", col[0], col[1], col[2], 1.0], "light_energy": float(l.get("intensity", 1.0))}
        t = l.get("type")
        rng = min(max(float(l.get("range", 4096.0)), 0.0), 4096.0)
        if t == "directional":
            return "DirectionalLight", p
        if t == "spot":
            sp = l.get("spot") or {}
            outer = float(sp.get("outerConeAngle", math.tau / 8))
            inner = float(sp.get("innerConeAngle", 0.0))
            p["spot_range"] = rng
            p["spot_angle"] = math.degrees(outer)
            ratio = inner / outer if outer else 0.0
            p["spot_angle_attenuation"] = 0.2 / (1 - ratio) - 0.1 if ratio != 1 else 1e9
            return "SpotLight", p
        p["omni_range"] = rng
        return "OmniLight", p

    # -- meshes
    def mesh(self, mi):
        if mi in self.mesh_key:
            return self.mesh_key[mi]
        key = "%s::mesh%d" % (self.res, self.mesh_n)
        self.mesh_n += 1
        self.mesh_key[mi] = key
        surfs = []
        lo, hi = [math.inf] * 3, [-math.inf] * 3
        for pr in self.j["meshes"][mi].get("primitives", []):
            s = self.surface(pr)
            if s is None:
                continue
            v = s["v"]
            for k in range(0, len(v), 3):
                for c in range(3):
                    lo[c] = min(lo[c], v[k + c])
                    hi[c] = max(hi[c], v[k + c])
            surfs.append(s)
        if lo[0] == math.inf:
            lo = hi = [0.0, 0.0, 0.0]
        self.meshes[key] = {"aabb": lo + [hi[c] - lo[c] for c in range(3)], "surfaces": surfs}
        return key

    def surface(self, pr):
        a = pr.get("attributes") or {}
        if "POSITION" not in a:
            self.note("primitive without POSITION (skipped)")
            return None
        j, bufs = self.j, self.bufs
        mode = int(pr.get("mode", 4))
        prim = MODE_PRIM.get(mode, 3)
        if mode in (2, 3, 6):
            self.note("glTF primitive mode %d (imported like Godot: unconverted)" % mode)
        pos = accessor(j, bufs, a["POSITION"])
        d = {"prim": prim, "v": _flat(pos, 3), "n": None, "uv": None, "c": None, "i": None, "mat": None}
        if "NORMAL" in a:
            d["n"] = _flat(accessor(j, bufs, a["NORMAL"]), 3)
        if "TEXCOORD_0" in a:
            d["uv"] = _flat(accessor(j, bufs, a["TEXCOORD_0"]), 2)
        vcol = "COLOR_0" in a
        if vcol:
            d["c"] = [float(x) for t in accessor(j, bufs, a["COLOR_0"]) for x in (tuple(t) + (1.0,))[:4]]
        if "JOINTS_0" in a:
            self.note("bone weights (dropped)")
        if pr.get("targets"):
            self.note("blend shapes (dropped)")
        if "indices" in pr:
            ind = [int(t[0]) for t in accessor(j, bufs, pr["indices"])]
            if prim == 3:
                for k in range(0, len(ind) - 2, 3):
                    ind[k + 1], ind[k + 2] = ind[k + 2], ind[k + 1]
            d["i"] = ind
        elif prim == 3:
            n = len(pos)
            ind = []
            for k in range(0, n - n % 3, 3):
                ind += [k, k + 2, k + 1]
            d["i"] = ind
        if "material" in pr:
            d["mat"] = self.material(pr["material"], vcol)
        elif vcol or not self.g3:                  # 4.x gives material-less primitives a default StandardMaterial3D
            d["mat"] = self.default_mat(vcol)
        return d

    # -- materials
    def default_mat(self, vcol):
        return {"albedo": [1.0, 1.0, 1.0, 1.0], "tex": None, "unshaded": False, "transparency": 0,
                "scissor": 0.98 if self.g3 else 0.5, "cull": 0, "vcol": bool(vcol), "no_depth": False, "filter": 1,
                "repeat": True, "uv_scale": [1.0, 1.0], "uv_off": [0.0, 0.0]}

    def material(self, mi, vcol):
        """Godot shares one material per glTF material and turns vertex_color_use_as_albedo on for it once any
        primitive using it has COLOR_0 (the flag the dump shows is the final one: computed over all primitives)."""
        if mi in self._mats:
            return self._mats[mi]
        m = (self.j.get("materials") or [])[mi]
        d = self.default_mat(not self.g3 or any(        # 4.x: on for every glTF material
            "COLOR_0" in (p.get("attributes") or {}) for ms in self.j.get("meshes", [])
            for p in ms.get("primitives", []) if p.get("material") == mi))
        ext_mat = self.ext_material(m.get("name") or "material_%d" % mi)
        if ext_mat is not None:
            self._mats[mi] = ext_mat
            return ext_mat
        ext = m.get("extensions") or {}
        if "KHR_materials_unlit" in ext:
            d["unshaded"] = True
        if "KHR_materials_pbrSpecularGlossiness" in ext:
            sg = ext["KHR_materials_pbrSpecularGlossiness"]
            if sg.get("diffuseFactor"):
                d["albedo"] = to_srgb([float(x) for x in sg["diffuseFactor"]])
            if (sg.get("diffuseTexture") or {}).get("index") is not None:
                d["tex"] = self.texture(sg["diffuseTexture"]["index"], d)
        mr = m.get("pbrMetallicRoughness") or {}
        if mr.get("baseColorFactor"):
            d["albedo"] = to_srgb([float(x) for x in mr["baseColorFactor"]])
        if (mr.get("baseColorTexture") or {}).get("index") is not None:
            d["tex"] = self.texture(mr["baseColorTexture"]["index"], d)
            if not mr.get("baseColorFactor"):
                d["albedo"] = [1.0, 1.0, 1.0, 1.0]
        if m.get("emissiveFactor") is not None:
            ef = to_srgb([float(x) for x in m["emissiveFactor"][:3]])
            d["emission"] = ef[:3]
        if (m.get("emissiveTexture") or {}).get("index") is not None:
            d["emission"] = [0.0, 0.0, 0.0]
            self.note("emission texture (dropped)")
        if (m.get("normalTexture") or {}).get("index") is not None:
            self.note("normal map (dropped)")
        if m.get("doubleSided"):
            d["cull"] = 2
        am = m.get("alphaMode")
        if am == "BLEND":
            d["transparency"] = 1 if self.g3 else 4
        elif am == "MASK":
            d["transparency"] = 2
            d["scissor"] = float(m.get("alphaCutoff", 0.5))
        d["albedo"] = [_f32(x) for x in d["albedo"]]
        self._mats[mi] = d
        return d

    def ext_material(self, name):
        """G3 materials/storage = Files (.material) / Files (.tres) with keep_on_reimport: Godot loads the material file
        saved next to the source (the game may have edited it) instead of the glTF one."""
        if not self.g3 or self.mat_file is None:
            return None
        st = int(self.opts.get("materials/storage", 0) or 0)
        if st not in (1, 2) or not self.opts.get("materials/keep_on_reimport", False):
            return None
        p = os.path.join(os.path.dirname(self.path), make_extname(name) + (".tres" if st == 2 else ".material"))
        if not os.path.isfile(p):
            return None
        try:
            return self.mat_file(p)
        except Exception as e:                                       # noqa: BLE001
            self.note("external material unreadable: %s (%s)" % (os.path.basename(p), str(e)[:60]))
            return None

    def texture(self, ti, d):
        """glTF texture index -> image key; sets d filter/repeat from its sampler."""
        tx = (self.j.get("textures") or [])[ti]
        src = tx.get("source")
        for e in ("EXT_texture_webp", "KHR_texture_basisu", "MSFT_texture_dds"):
            s2 = ((tx.get("extensions") or {}).get(e) or {}).get("source")
            if s2 is not None and (src is None or e == "EXT_texture_webp"):
                src = s2
        if self.g3 and self.minor < 4:
            filt, rep = 1, True                    # Godot < 3.4: ImageTexture FLAGS_DEFAULT (no sampler support)
        else:
            smp = (self.j.get("samplers") or [])[tx["sampler"]] if tx.get("sampler") is not None else {}
            filt = 0 if smp.get("minFilter", 9987) in MIN_NEAREST else 1
            if self.g3:                            # G3 texture flags; GLTFTextureSampler::set_wrap_t writes wrap_s
                rep = smp.get("wrapT", 10497) == 10497   # (so wrapT alone decides; mirrored never matches both)
            else:                                  # G4 sets only the material's texture_filter (repeat stays on)
                rep = True
        d["filter"], d["repeat"] = filt, rep
        return self.image(src) if src is not None else None

    def image(self, ii):
        if ii in self._img:
            return self._img[ii]
        im = (self.j.get("images") or [])[ii]
        key = None
        uri = im.get("uri")
        if uri and not uri.startswith("data:"):
            from urllib.parse import unquote
            p = os.path.normpath(os.path.join(os.path.dirname(self.path), unquote(uri)))
            key = self.tex_keys(p)
            if key:
                self._img[ii] = key
                return key
            data = None
            try:
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                self.note("glTF image not found: " + uri)
            ext = os.path.splitext(p)[1].lower()
        else:
            if uri:
                data = base64.b64decode(uri.split(",", 1)[1])
                mime = uri[5:].split(";", 1)[0]
            else:
                bv = self.j["bufferViews"][im["bufferView"]]
                o = bv.get("byteOffset", 0)
                data = self.bufs[bv.get("buffer", 0)][o:o + bv["byteLength"]]
                mime = im.get("mimeType", "")
            ext = IMG_MIME.get(mime, ".png")
        if data is None or self.imgdir is None:
            self._img[ii] = None
            return None
        key = "%s::img%d" % (self.res, ii)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", self.res[6:])
        f = os.path.join(self.imgdir, "%s.img%d%s" % (safe, ii, ext))
        with open(f, "wb") as fh:
            fh.write(data)
        self.images[key] = f
        self._img[ii] = key
        return key


# ---- Wavefront OBJ (ResourceImporterOBJ / EditorOBJImporter)
def _fnormal(a, b, c):
    """Godot Plane(a, b, c).normal (clockwise front)."""
    u = (a[0] - c[0], a[1] - c[1], a[2] - c[2])
    v = (a[0] - b[0], a[1] - b[1], a[2] - b[2])
    n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
    ln = math.sqrt(n[0] * n[0] + n[1] * n[1] + n[2] * n[2])
    return (n[0] / ln, n[1] / ln, n[2] / ln) if ln > 0 else (0.0, 0.0, 0.0)


def _mtl(path, g3, tex_keys, notes):
    mats, cur = {}, None
    try:
        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        notes["OBJ material library not found: " + os.path.basename(path)] = 1
        return mats
    base = os.path.dirname(path)
    for l in lines:
        l = l.strip()
        v = l.split()
        if l.startswith("newmtl "):
            cur = {"albedo": [1.0, 1.0, 1.0, 1.0], "tex": None, "unshaded": False, "transparency": 0,
                   "scissor": 0.98 if g3 else 0.5, "cull": 0, "vcol": False, "no_depth": False, "filter": 1,
                   "repeat": True, "uv_scale": [1.0, 1.0], "uv_off": [0.0, 0.0]}
            mats[l[7:].strip()] = cur
        elif cur is None:
            continue
        elif l.startswith("Kd ") and len(v) >= 4:
            cur["albedo"][:3] = [float(x) for x in v[1:4]]
        elif l.startswith("d ") and len(v) >= 2:
            cur["albedo"][3] = float(v[1])
            if cur["albedo"][3] < 0.99:
                cur["transparency"] = 1
        elif l.startswith("Tr ") and len(v) >= 2:
            cur["albedo"][3] = 1.0 - float(v[1])
            if cur["albedo"][3] < 0.99:
                cur["transparency"] = 1
        elif l.startswith("map_Kd "):
            p = l[7:].replace("\\", "/").strip()
            p = os.path.normpath(p if os.path.isabs(p) else os.path.join(base, p))
            k = tex_keys(p)
            if k:
                cur["tex"] = k
            else:
                notes["OBJ texture not found: " + os.path.basename(p)] = 1
        elif l.startswith("map_bump "):
            notes["normal map (dropped)"] = 1
    return mats


def obj_meshes(path, g3, tex_keys=None, notes=None):
    """-> [(object name, mesh dict)] like _parse_obj(p_single_mesh=False); join them for the Mesh importer."""
    tex_keys = tex_keys or (lambda p: None)
    notes = notes if notes is not None else {}
    V, N, T, C = [], [], [], []
    libs, lib, mat = {}, None, ""
    out, surfs, name = [], [], ""
    cur = []                                     # [(pos, nrm|None, uv|None, col|None, smooth)]
    smooth = [False]

    def commit_surface():
        if not cur:
            return
        pos = [t[0] for t in cur]
        nrm = [t[1] for t in cur]
        if not N:                                # SurfaceTool::generate_normals: flat, or summed per smooth group
            fn = []
            for k in range(0, len(pos) - 2, 3):
                fn += [_fnormal(pos[k], pos[k + 1], pos[k + 2])] * 3
            acc = {}
            for k, t in enumerate(cur):
                if t[4]:
                    s = acc.setdefault(t[0], [0.0, 0.0, 0.0])
                    for c in range(3):
                        s[c] += fn[k][c]
            nrm = []
            for k, t in enumerate(cur):
                if t[4]:
                    s = acc[t[0]]
                    ln = math.sqrt(sum(x * x for x in s)) or 1.0
                    nrm.append((s[0] / ln, s[1] / ln, s[2] / ln))
                else:
                    nrm.append(fn[k])
        d = {"prim": 3, "v": _flat(pos, 3), "n": None, "uv": None, "c": None, "i": None, "mat": None}
        if all(x is not None for x in nrm):
            d["n"] = _flat(nrm, 3)
        if all(t[2] is not None for t in cur):
            d["uv"] = _flat([t[2] for t in cur], 2)
        if C:
            d["c"] = [x for t in cur for x in (tuple(t[3] or (1.0, 1.0, 1.0)) + (1.0,))]
        m = libs.get(lib, {}).get(mat)
        if m is not None:
            d["mat"] = dict(m)
        surfs.append(d)
        cur.clear()

    def commit_mesh():
        if surfs:
            lo = [min(s["v"][k::3]) for s in surfs for k in range(3)]
            hi = [max(s["v"][k::3]) for s in surfs for k in range(3)]
            lo3 = [min(lo[k::3]) for k in range(3)]
            hi3 = [max(hi[k::3]) for k in range(3)]
            out.append((name, {"aabb": lo3 + [hi3[k] - lo3[k] for k in range(3)], "surfaces": list(surfs)}))
        surfs.clear()

    def ref(s, arr):
        i = int(s) - 1
        if i < 0:
            i += len(arr) + 1
        return arr[i]

    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    i = 0
    while i < len(lines):
        l = lines[i].strip()
        i += 1
        while l.endswith("\\") and i < len(lines):
            l = l[:-1] + lines[i].strip()
            i += 1
        v = l.split()
        if l.startswith("v ") and len(v) >= 4:
            V.append(tuple(float(x) for x in v[1:4]))
            if len(v) >= 7:
                while len(C) < len(V) - 1:
                    C.append((1.0, 1.0, 1.0))
                C.append(tuple(float(x) for x in v[4:7]))
            elif C:
                C.append((1.0, 1.0, 1.0))
        elif l.startswith("vt ") and len(v) >= 3:
            T.append((float(v[1]), 1.0 - float(v[2])))
        elif l.startswith("vn ") and len(v) >= 4:
            N.append(tuple(float(x) for x in v[1:4]))
        elif l.startswith("f ") and len(v) >= 4:
            fs = [x.split("/") for x in v[1:]]
            f0, f1 = fs[0], fs[1]
            for k in range(2, len(fs)):
                f2 = fs[k]
                for p in (f1, f0, f2):           # Godot: idx = 1 ^ j for j < 2 -> b, a, c
                    nn = ref(p[2], N) if len(p) == 3 and p[2] else None
                    uv = ref(p[1], T) if len(p) >= 2 and p[1] else None
                    vi = int(p[0]) - 1
                    if vi < 0:
                        vi += len(V) + 1
                    cur.append((V[vi], nn, uv, C[vi] if C else None, smooth[0]))
                f1 = f2
        elif l.startswith("s "):
            smooth[0] = l[2:].strip() != "off"
        elif l.startswith("usemtl ") or l.startswith("o "):
            commit_surface()
            if l.startswith("o "):
                commit_mesh()
                name = l[2:].strip()
                mat = ""
            if l.startswith("usemtl "):
                mat = l[7:].strip()
        elif l.startswith("mtllib "):
            lib = l[7:].strip()
            if lib not in libs:
                p = lib if os.path.isabs(lib) else os.path.join(os.path.dirname(path), lib)
                libs[lib] = _mtl(p, g3, tex_keys, notes)
    commit_surface()
    commit_mesh()
    return out


def obj_import(path, res, g3, importer, tex_keys=None, notes=None):
    """-> (meshes {key: mesh}, scene dict or None). importer "wavefront_obj" (default) = one Mesh resource at res,
    "scene" = root Spatial + one MeshInstance per object (keys res::meshN)."""
    ms = obj_meshes(path, g3, tex_keys, notes)
    if importer != "scene":
        surfs = [s for _, m in ms for s in m["surfaces"]]
        if not surfs:
            return {}, None
        lo = [min(m["aabb"][k] for _, m in ms) for k in range(3)]
        hi = [max(m["aabb"][k] + m["aabb"][k + 3] for _, m in ms) for k in range(3)]
        return {res: {"aabb": lo + [hi[k] - lo[k] for k in range(3)], "surfaces": surfs}}, None
    meshes = {}
    nodes = [{"name": os.path.splitext(os.path.basename(path))[0], "type": "Spatial" if g3 else "Node3D",
              "parent": -1, "xf": list(IDENT), "visible": True, "mesh": None, "props": {}}]
    for n, (name, m) in enumerate(ms):
        key = "%s::mesh%d" % (res, n)
        meshes[key] = m
        nodes.append({"name": name, "type": "MeshInstance" if g3 else "MeshInstance3D", "parent": 0,
                      "xf": list(IDENT), "visible": True, "mesh": key, "props": {}})
    return meshes, {"nodes": nodes}


# ---- external material files (G3 import option materials/storage = Files + keep_on_reimport)
def make_extname(s):
    """ResourceImporterScene _make_extname: file name of an imported material saved next to the source."""
    for ch in '.:"<>/|\\?*':
        s = s.replace(ch, "_")
    return s


def _args(v, tags):
    from common.variant import Typed
    if isinstance(v, Typed) and v.tag in tags:
        return [float(x) for x in v.args]
    return None


IMG_MODES = {"L8": ("L", 1), "LA8": ("LA", 2), "RGB8": ("RGB", 3), "RGBA8": ("RGBA", 4)}


def _builtin_tex(secs, sid, key, imgdir, notes):
    """Built-in ImageTexture sub-resource (embedded Image, uncompressed 8-bit formats) -> (png path, filter, repeat)."""
    from common.variant import SubRef
    sub = {str(s.attrs.get("id")): s for s in secs if s.tag == "sub_resource"}
    t = sub.get(str(sid))
    if t is None or t.attrs.get("type") != "ImageTexture" or imgdir is None:
        return None
    flags = int(t.get("flags", 7) or 0)
    im = t.get("image")
    im = sub.get(str(im.id)) if isinstance(im, SubRef) else None
    d = im.get("data") if im is not None else None
    if d is None:
        return None
    w, h, fmt, data = int(d.get("width", 0)), int(d.get("height", 0)), str(d.get("format", "")), d.get("data")
    data = getattr(data, "values", data)
    mode = IMG_MODES.get(fmt)
    if mode is None or not isinstance(data, (bytes, bytearray)) or len(data) < w * h * mode[1]:
        notes["built-in texture image format %s (dropped)" % fmt] = 1
        return None
    from PIL import Image
    p = os.path.join(imgdir, re.sub(r"[^A-Za-z0-9_.-]+", "_", key[6:]) + ".png")
    Image.frombytes(mode[0], (w, h), bytes(data[:w * h * mode[1]])).save(p)
    return p, 1 if flags & 4 else 0, bool(flags & 2)


def material_file(path, res, tex_info, notes=None, imgdir=None, images=None, spatial=None):
    """A SpatialMaterial / StandardMaterial3D resource file (.material binary or .tres text) -> dump material dict
    (same fields as export3.gd _material). tex_info(res path) -> (texture key or None, filter 0/1, repeat bool).
    A built-in ImageTexture is written as PNG into imgdir and added to images {key "<res>::<id>": path}.
    spatial(code, res, file) -> spatial.info of a shader (code, or a shader file's path) for ShaderMaterials."""
    from common.cfgfile import read_sections
    from . import binres
    notes = notes if notes is not None else {}
    with open(path, "rb") as f:
        raw = f.read()
    secs = binres.read(raw, res) if raw[:4] in (b"RSRC", b"RSCC") else read_sections(raw.decode("utf-8", "replace"))
    head = secs[0].attrs if secs else {}
    typ = str(head.get("type") or "")
    ext = {str(s.attrs.get("id")): str(s.attrs.get("path")) for s in secs if s.tag == "ext_resource"}
    main = next((s for s in reversed(secs) if s.tag == "resource"), None)
    p = dict(main.props) if main is not None else {}
    return material_props(typ, p, secs, ext, res, tex_info, notes, imgdir, images, spatial)


def _texture_key(t, secs, ext, res, tex_info, notes, imgdir, images):
    """Texture reference of a material -> (texture key or None, filter 0/1, repeat)."""
    from common.variant import ExtRef, SubRef
    if isinstance(t, SubRef):                 # first: SubRef is an ExtRef too, and its id may be an ext_resource's as well
        sec = next((x for x in secs if x.tag == "sub_resource" and str(x.attrs.get("id")) == str(t.id)), None)
        if sec is not None and sec.attrs.get("type") == "AnimatedTexture":
            f = sec.get("frame_0/texture")    # stands still: a baked mesh holds one picture. Its frames are pictures, never another one of these
            of = next((x for x in secs if isinstance(f, SubRef) and x.tag == "sub_resource" and str(x.attrs.get("id")) == str(f.id)), None)
            if f is None or of is not None and of.attrs.get("type") == "AnimatedTexture":
                return None, 1, True
            notes["animated texture of a 3D material: its first frame"] = notes.get("animated texture of a 3D material: its first frame", 0) + 1
            return _texture_key(f, secs, ext, res, tex_info, notes, imgdir, images)
        key = "%s::%s" % (res, t.id)
        r = _builtin_tex(secs, t.id, key, imgdir, notes)
        if r is not None and images is not None:
            images[key] = r[0]
            return key, r[1], r[2]
        notes["external material built-in texture (dropped)"] = 1
    elif isinstance(t, ExtRef) and str(t.id) in ext:
        key, filt, rep = tex_info(ext[str(t.id)])
        if key is None:
            notes["material texture not found: " + ext[str(t.id)]] = 1
        return key, filt, rep
    return None, 1, True


def _shader_material(p, secs, ext, res, tex_info, notes, imgdir, images, spatial):
    """ShaderMaterial props -> dump material dict with what the GE can draw of its shader (spatial.py); None: nothing."""
    from common.variant import ExtRef, SubRef
    from . import spatial as sp
    s, inf = p.get("shader"), None
    if spatial and isinstance(s, SubRef):
        sec = next((x for x in secs if x.tag == "sub_resource" and str(x.attrs.get("id")) == str(s.id)), None)
        inf = spatial(sec.get("code"), res, None) if sec is not None else None
    elif spatial and isinstance(s, ExtRef) and str(s.id) in ext:
        inf = spatial(None, res, ext[str(s.id)])
    if not inf:
        return None
    vals = {k.split("/", 1)[1]: v for k, v in p.items() if k.startswith(("shader_param/", "shader_parameter/"))}
    name, d = sp.material(inf, vals)
    filt, rep = 1, True
    if name:
        d["tex"], filt, rep = _texture_key(vals[name], secs, ext, res, tex_info, notes, imgdir, images)
    d["filter"] = 0 if inf.get("nearest") else filt
    d["repeat"] = rep and not inf.get("clamp")
    notes["ShaderMaterial drawn as a plain material"] = notes.get("ShaderMaterial drawn as a plain material", 0) + 1
    return d


def material_props(typ, p, secs, ext, res, tex_info, notes=None, imgdir=None, images=None, spatial=None):
    """Material resource of class typ with props p (dict) from a resource file's sections secs (ext: id -> path) ->
    dump material dict; shared by material files and built-in material sub-resources of .tscn/.tres (meshres.py)."""
    notes = notes if notes is not None else {}
    if typ == "ShaderMaterial":
        d = _shader_material(p, secs, ext, res, tex_info, notes, imgdir, images, spatial)
        if d is not None:
            return d
    if typ not in ("SpatialMaterial", "StandardMaterial3D", "ORMMaterial3D"):
        notes["external material type %s (fallback)" % typ] = notes.get("external material type %s (fallback)" % typ, 0) + 1
        return {"shader": typ == "ShaderMaterial"}
    g3 = typ == "SpatialMaterial"
    d = {"albedo": _args(p.get("albedo_color"), ("C", "Color")) or [1.0, 1.0, 1.0, 1.0], "tex": None,
         "no_depth": bool(p.get("flags_no_depth_test" if g3 else "no_depth_test", False)),
         "vcol": bool(p.get("vertex_color_use_as_albedo", False)),
         "cull": int(p.get("params_cull_mode" if g3 else "cull_mode", 0) or 0)}
    if g3:
        d["unshaded"] = bool(p.get("flags_unshaded", False))
        tr = 0
        if p.get("params_use_alpha_scissor"):
            tr = 2
        elif p.get("flags_transparent"):
            tr = 4 if int(p.get("params_depth_draw_mode", 0) or 0) == 3 else 1
        d["transparency"] = tr
        d["scissor"] = float(p.get("params_alpha_scissor_threshold", 0.98))
    else:
        d["unshaded"] = int(p.get("shading_mode", 1) or 0) == 0
        d["transparency"] = int(p.get("transparency", 0) or 0)
        d["scissor"] = float(p.get("alpha_scissor_threshold", 0.5))
    d["tex"], filt, rep = _texture_key(p.get("albedo_texture"), secs, ext, res, tex_info, notes, imgdir, images)
    if not g3:
        tf = int(p.get("texture_filter", 3) or 0)
        filt = 0 if tf in (0, 2, 4) else 1
        rep = bool(p.get("texture_repeat", True))
    d["filter"], d["repeat"] = filt, rep
    us = (_args(p.get("uv1_scale"), ("V3", "Vector3")) or [1.0, 1.0, 1.0]) + [1.0, 1.0, 1.0]
    uo = (_args(p.get("uv1_offset"), ("V3", "Vector3")) or [0.0, 0.0, 0.0]) + [0.0, 0.0, 0.0]
    d["uv_scale"], d["uv_off"] = us[:2], uo[:2]
    if p.get("uv1_triplanar"):          # the runtime (d3.c) projects UVs per face: 1 mesh space, 2 world space
        d["triplanar"] = 2 if p.get("flags_world_triplanar" if g3 else "uv1_world_triplanar") else 1
        d["uv_z"] = [float(us[2]), float(uo[2])]
    if p.get("emission_enabled"):
        c = _args(p.get("emission"), ("C", "Color")) or [0.0, 0.0, 0.0, 1.0]
        en = float(p.get("emission_energy" if g3 else "emission_energy_multiplier", 1.0))
        d["emission"] = [c[0] * en, c[1] * en, c[2] * en]
    for k, n in (("normal_enabled", "normal map (dropped)"), ("next_pass", "material next_pass (dropped)")):
        if p.get(k):
            notes[n] = notes.get(n, 0) + 1
    return d
