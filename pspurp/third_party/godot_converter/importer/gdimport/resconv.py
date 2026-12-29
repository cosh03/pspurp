"""One .tscn/.tres -> the pure-data Lua table of ARCH §1.3 (as Python data; lua_emit writes it)."""
import base64
import hashlib
import os
import posixpath
import struct

from common.cfgfile import read_sections
from common.variant import ExtRef, SubRef, GDict, GArray, NPath, Typed, Packed
from .encode import Refs, enc
from . import tiles, anim, fonts_scan, gradients, embedtex, noisebake, navmesh
from .names import g3_node_fixups

DROP_PROPS = {"__meta__", "_edit_lock_", "_edit_group_", "_sections_unfolded"}   # G3 editor-only state
# per-class G3 node property renames the generic table does not cover (class name after the G4 rename)
G3_CLASS_PROPS = {
    "AnimatedSprite2D": {"frames": "sprite_frames"},
    "AnimationPlayer": {"playback_speed": "speed_scale", "playback_default_blend_time": "playback_default_blend_time"},
    "PathFollow2D": {"offset": "progress", "rotate": "rotates"},
    "PointLight2D": {"mode": "blend_mode"},
    "CharacterBody2D": {"collision/safe_margin": "safe_margin"},
    "TextureButton": {"expand": "ignore_texture_size"},
    "ProgressBar": {"percent_visible": "show_percentage"},
    "TextureProgressBar": {"percent_visible": "show_percentage"},
}
# G3 resource property renames/conversions (resources do not get the generic node table)
G3_RES_PROPS = {
    "StyleBoxTexture": {"margin_left": "texture_margin_left", "margin_right": "texture_margin_right",
                        "margin_top": "texture_margin_top", "margin_bottom": "texture_margin_bottom"},
    "WorldBoundaryShape2D": {"d": "distance"},
    "SeparationRayShape2D": {"slips_on_slope": "slide_on_slope"},
    "Environment": {"ss_reflections_" + k: "ssr_" + k for k in ("enabled", "max_steps", "fade_in", "fade_out", "depth_tolerance")},
}


def res_join(base_res, rel):
    """Resolve a path from a resource file: res:// stays, a relative path is relative to the file's dir."""
    if rel.startswith("res://") or rel.startswith("uid://"):
        return rel
    d = posixpath.dirname(base_res[6:])
    return "res://" + posixpath.normpath(posixpath.join(d, rel)).lstrip("./")


# points of 3D collision shapes go to the physics as they are: base64 of float32 (runtime: gdn.p3_shape_new, physics3d.lua)
SHAPE_POINTS = {"ConvexPolygonShape3D": "points", "ConcavePolygonShape3D": "data"}


class Conv:
    """Converts one resource file. imp = the Importer (names, g3 flag, report, uid map, uses)."""

    def note_mesh_use(self, t, props):
        """meshes 3D particles draw, and those a node shows as they are: mesh3d.py splits the first kind hardly at all"""
        part = t in ("GPUParticles3D", "CPUParticles3D")
        for k, v in props.items():
            if k != "mesh" and not (part and k.startswith("draw_pass_")):
                continue
            if isinstance(v, SubRef):
                key = "%s::%s" % (self.res, v.id)
            elif isinstance(v, ExtRef):
                i = self.ext_ids.get(v.id) or self.ext_ids.get(str(v.id))
                key = self.ext[i - 1] if i else None
            else:
                continue
            (self.imp.particle_meshes if part else self.imp.shown_meshes).add(key)

    def __init__(self, imp, res_path, text, secs=None):
        self.imp, self.res = imp, res_path
        self.g3 = imp.g3
        self.secs = secs if secs is not None else read_sections(text)     # secs: a binary resource (binres.read)
        self.ext_ids, self.sub_ids = {}, {}
        self.ext, self.sub = [], []
        self.ext_types = []
        self.refs = Refs(self.ext_ids, self.sub_ids, self.warn)
        self.sub_raw = []          # (type, props list) before encoding (for tile/anim helpers)

    def warn(self, msg):
        self.imp.report_item(self.res, msg)

    def made(self, what, make, *args):
        """make(*args): a picture or sound worked out at import (embedded data, noise, gradients). Whatever it raises on a
        damaged or odd value costs this one resource, named in the report, never the scene around it. None: not made."""
        try:
            return make(*args)
        except Exception as e:                                    # noqa: BLE001 - PIL, struct, wave, numbers: all of them
            self.warn("%s not converted: %s: %s" % (what, type(e).__name__, str(e)[:120]))
            return None

    def e(self, v):
        return enc(v, self.refs, self.warn)

    # -- names
    def cls(self, n):
        return self.imp.names.class_name(n, self.g3)

    def has(self, cls, base):
        return self.imp.names.is_a(cls, base)

    # -- main entry
    def run(self):
        head = self.secs[0] if self.secs else None
        if head is None or head.tag not in ("gd_scene", "gd_resource"):
            raise ValueError("not a resource file (first section %r)" % (head.tag if head else None))
        self.kind = "scene" if head.tag == "gd_scene" else "res"
        out = {"v": 1, "godot": 3 if self.g3 else 4}
        for s in self.secs:
            if s.tag == "ext_resource":
                path = s.attrs.get("path")
                uid = s.attrs.get("uid")
                if (not path or path.startswith("uid://")) and uid:
                    path = self.imp.uid_path(uid) or path
                if not path and isinstance(uid, str):
                    path = self.imp.uid_path(uid)
                path = res_join(self.res, path or "")
                self.ext.append(path)
                self.ext_types.append(self.cls(s.attrs.get("type", "")))
                self.ext_ids[s.attrs.get("id", len(self.ext))] = len(self.ext)
                self.imp.note_ref(self.res, path, self.ext_types[-1])
            elif s.tag == "sub_resource":
                sid = s.attrs.get("id", len(self.sub) + 1)
                src = self.imported_texture(s)
                self.sub.append(None)
                self.sub_ids[sid] = len(self.sub)
                if src:     # every use of the sub-resource becomes the picture it was imported from
                    self.ext.append(src)
                    self.ext_types.append("Texture2D")
                    self.refs.alias[sid] = len(self.ext)
                    self.imp.note_ref(self.res, src, "Texture2D")
                self.sub_raw.append((self.cls(s.attrs.get("type", "")), s))
        # ids are known now: encode sub-resources (they may reference later subs)
        for i, (t, s) in enumerate(self.sub_raw):
            self.sub[i] = self.resource(t, s, sub_index=i + 1)
        out["ext"] = self.ext
        out["sub"] = self.sub
        if self.kind == "scene":
            self.scene(out)
        else:
            main = next((s for s in self.secs if s.tag == "resource"), None)
            self.head_type = head.attrs.get("type")
            t = self.cls(head.attrs.get("type", "Resource"))
            out["main"] = self.resource(t, main, main_type=t) if main is not None else {"type": t, "p": {}}
        return out

    # -- resources
    def res_props(self, t, sec):
        ren = G3_RES_PROPS.get(t, {}) if self.g3 else {}
        props = []
        for k, v in sec.props:
            if k in DROP_PROPS or k.startswith("metadata/_edit") or k == "resource_local_to_scene":
                continue
            props.append((ren.get(k, k), v))
        return props

    def imported_texture(self, sec):
        """res:// path of the picture behind an embedded CompressedTexture2D / StreamTexture ("make unique" in the editor
        keeps only load_path = the imported .ctex / .stex), None for other sub-resources."""
        if not str(sec.attrs.get("type", "")).startswith(("CompressedTexture2D", "StreamTexture")):
            return None
        lp = next((v for k, v in sec.props if k == "load_path"), None)
        if not isinstance(lp, str) or not lp:
            return None
        src = self.imp.import_source(lp)
        if src is None:
            self.warn("embedded texture: no source picture for %s" % lp)
        return src

    def tex_res(self, v):
        """res:// path of an external texture reference (None for sub-resources and other values)."""
        if isinstance(v, SubRef):
            i = self.refs.alias.get(v.id)
            return self.ext[i - 1] if i else None
        if isinstance(v, ExtRef):
            i = self.ext_ids.get(v.id)
            return self.ext[i - 1] if i else None
        return None

    def note_tex_draw_size(self, t, props, res):
        """Draw size of a stretched TextureRect / TextureButton (anchors * viewport + margins/offsets) -> imp.tex_draw[res]
        (importer: textures drawn magnified skip the 2D pre-scale; scaled nodes keep decide_scale_mode's rules)."""
        def num(k, d=0.0):
            v = props.get(k)
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else d
        size = None
        if t in ("TextureRect", "TextureButton"):
            if t == "TextureRect":
                stretched = props.get("expand") is True or num("expand_mode") > 0
            else:
                stretched = props.get("expand") is True or props.get("ignore_texture_size") is True
            if stretched:
                vw, vh = getattr(self.imp, "vw", 0) or 0, getattr(self.imp, "vh", 0) or 0
                pre = "margin_" if any(k.startswith("margin_") for k in props) else "offset_"   # props arrive renamed
                w = (num("anchor_right") - num("anchor_left")) * vw + num(pre + "right") - num(pre + "left")
                h = (num("anchor_bottom") - num("anchor_top")) * vh + num(pre + "bottom") - num(pre + "top")
                size = (w, h)
        if size is not None:
            self.imp.tex_draw.setdefault(res, []).append(size)

    def note_tex_use(self, t, props):
        """Texture sub-rects a node draws (sprite frames / regions) and the pixel-art signals of its props
        (importer.decide_scale_mode): magnifying scale or camera zoom, explicit texture_filter."""
        sc = props.get("scale")
        if isinstance(sc, Typed) and len(sc.args) >= 2:
            try:
                if min(abs(float(sc.args[0])), abs(float(sc.args[1]))) >= 1.99:
                    self.imp.px["mag"] += 1
            except (TypeError, ValueError):
                pass
        if t == "Camera2D":
            z = props.get("zoom")
            if isinstance(z, Typed) and len(z.args) >= 2:
                try:
                    zx = min(abs(float(z.args[0])), abs(float(z.args[1])))
                    if (zx > 0 and zx <= 0.51) if self.g3 else zx >= 1.99:      # G3 zoom < 1 magnifies, G4 > 1
                        self.imp.px["mag"] += 1
                except (TypeError, ValueError):
                    pass
        z = props.get("zoom")
        if (t == "Camera2D" or t is None) and isinstance(z, Typed) and len(z.args) >= 2:   # None: an instance's override
            try:
                zx = max(abs(float(z.args[0])), abs(float(z.args[1])))
            except (TypeError, ValueError):
                zx = 0
            zx = (1 / zx if zx > 0 else 0) if self.g3 else zx
            self.imp.cam_zoom[self.res] = max(zx, self.imp.cam_zoom.get(self.res, 0))
        f = props.get("texture_filter")
        if isinstance(f, int) and not isinstance(f, bool) and f > 0:
            self.imp.px["nearest_nodes" if f % 2 else "linear_nodes"] += 1
        res = self.tex_res(props.get("texture") if t != "TextureButton" else props.get("texture_normal"))
        if res is None:
            return
        self.note_tex_draw_size(t, props, res)
        # drawn by the camera's canvas or not (Importer.apply_cam_zoom): Controls mostly sit on a CanvasLayer, a light's
        # texture is a gradient on the half-size lightmap
        flat = t is not None and (self.imp.names.is_a(t, "Control") or self.imp.names.is_a(t, "Light2D"))
        if flat:
            self.imp.flat_tex.add(res)
        else:   # (its own scale only; parents' scales are not followed)
            try:
                ns = max(abs(float(sc.args[0])), abs(float(sc.args[1]))) if isinstance(sc, Typed) and len(sc.args) >= 2 else 1.0
            except (TypeError, ValueError):
                ns = 1.0
            self.imp.world_tex[res] = max(ns, self.imp.world_tex.get(res, 0))
        reg = props.get("region_rect")
        if (props.get("region_enabled") or props.get("region") is True) and isinstance(reg, Typed) and len(reg.args) >= 4:
            self.imp.note_tex_rect(res, *reg.args[:4])
            return
        try:
            hf, vf = int(props.get("hframes", 1)), int(props.get("vframes", 1))
        except (TypeError, ValueError):
            return
        size = self.imp.tex_size(res)
        if (hf > 1 or vf > 1) and size and hf > 0 and vf > 0:
            self.imp.note_tex_grid(res, 0, 0, size[0] // hf, size[1] // vf, cols=hf, rows=vf)

    def resource(self, t, sec, sub_index=None, main_type=None):
        props = self.res_props(t, sec)
        what = '%s "%s"' % (t, sec.attrs.get("id", sub_index)) if sub_index else t
        if t in ("AtlasTexture", "StyleBoxTexture"):
            d = dict(props)
            res = self.tex_res(d.get("atlas" if t == "AtlasTexture" else "texture"))
            reg = d.get("region" if t == "AtlasTexture" else "region_rect")
            if res and isinstance(reg, Typed) and len(reg.args) >= 4 and reg.args[2] and reg.args[3]:
                self.imp.note_tex_rect(res, *reg.args[:4])
        if t == "GDScript":
            src = dict(props).get("script/source")
            path = self.imp.builtin_script(self.res, sec.attrs.get("id", sub_index), src)
            return {"type": "GDScript", "path": path, "p": {}}
        if self.g3:
            props = self.g3_res_fixups(t, props)
        fonts_scan.note_resource(self, t, props, sec)
        if t == "SpriteFrames":
            return {"type": t, "p": anim.sprite_frames(self, props)}
        if t == "Animation":
            return {"type": t, "p": anim.animation(self, props)}
        if t == "AnimationLibrary":
            return {"type": t, "p": {k: self.e(v) for k, v in props}}
        if t == "TileSet":
            return {"type": t, "p": tiles.tileset(self, props)}
        if t == "Theme" and self.g3:
            props = [(self.theme_key(k), v) for k, v in props]
        if t in ("AudioStreamSample", "AudioStreamWAV") and any(k == "data" for k, _ in props):
            # inline PCM -> an import-made sound (importer.gen_snd); the byte array itself stays out of the Lua
            r = self.made(what, self.imp.gen_snd, "%s::%s" % (self.res, sec.attrs.get("id", sub_index)) if sub_index else self.res, dict(props))
            if r:
                props = [(k, v) for k, v in props if k != "data"] + [("__gsnd", r)]
        baked = None
        if t in ("PortableCompressedTexture2D", "ImageTexture", "Image"):
            baked = self.made(what + " (draws nothing)", self.embedded_tex, t, dict(props))
            props = [(k, v) for k, v in props if k not in ("_data", "data") and not (baked and k == "image")]   # never the raw bytes
        elif t in noisebake.TYPES:
            baked = self.made(what, self.noise_tex, dict(props), sec.attrs.get("id") if sub_index else None)
        if t == "MeshLibrary":
            props = tiles.mesh_library(self, props)
        if t == "NavigationMesh":
            props = navmesh.pack(props)
        p = {}
        for k, v in props:
            p[k] = self.e(v)
        if baked:
            k = "__baked" if t not in noisebake.TYPES else "__nsamp" if baked in self.imp.noise_jobs else "__nbaked"
            p[k] = baked
            if not sub_index:
                self.imp.res_tex[self.res] = baked
        if t in gradients.TYPES:
            # G3 GradientTexture is 1D, but Godot's 3->4 rename table (renames_3to4.json) maps it to GradientTexture2D
            raw = self.sub_raw[sub_index - 1][1].attrs.get("type") if sub_index else getattr(self, "head_type", None)
            r = self.made(what, self.gradient_tex, "GradientTexture" if self.g3 and raw == "GradientTexture" else t, dict(props))
            if r:
                p["__baked"] = r
                if not sub_index:
                    self.imp.res_tex[self.res] = r
        if t == "ParticleProcessMaterial":
            p.update(self.emission_points(dict(props)))
        if t not in ("ViewportTexture", "AnimationNodeStateMachinePlayback") and any(k == "resource_local_to_scene" and v is True for k, v in sec.props):
            p["__lts"] = True                                 # every instance of the scene gets its own (engine/scene.lua)
        d = {"type": t, "p": p}
        if self.has(t, "Mesh"):
            # key of the mesh in manifest m3d (work/3d/M3D.md): its resource_path, like built-in GDScript
            d["path"] = "%s::%s" % (self.res, sec.attrs.get("id", sub_index)) if sub_index else self.res
            # geometry lives in the .m3d: no huge vertex arrays in Lua (nothing at run time reads them)
            d["p"] = {k: v for k, v in p.items() if k not in ("_surfaces", "_shadow_mesh") and not k.startswith("surfaces/")}
        elif t in SHAPE_POINTS:
            v = p.get(SHAPE_POINTS[t])
            if isinstance(v, list) and len(v) > 1 and v[0] == "PV3" and all(isinstance(x, (int, float)) for x in v[1:]):      # a level has 100,000s of them: as Vector3 objects ~10 MB
                try:
                    p[SHAPE_POINTS[t]] = ["F3", base64.b64encode(struct.pack("<%df" % (len(v) - 1), *v[1:])).decode()]
                except OverflowError:                              # a number no float32 holds: left as it is
                    pass
        elif t == "ArrayOccluder3D":                       # occlusion culling is not done: its triangles would only take memory
            d["p"] = {k: v for k, v in p.items() if k not in ("vertices", "indices")}
        if sec.attrs.get("script_class"):
            d["script_class"] = sec.attrs["script_class"]
        return d

    def emission_points(self, props):
        """Particle material: the points / normals its emission textures hold (embedded float images, made by the editor's
        "Load Emission Mask"), for the runtime: {"__epts": flat x, y; "__enrm"}. Empty: none, or a texture from a file."""
        r = {}
        n = props.get("emission_point_count", 1)
        for k, to in (("emission_point_texture", "__epts"), ("emission_normal_texture", "__enrm")):
            tex = self.ref_props(props[k], ("ImageTexture",)) if props.get(k) is not None else None
            im = self.ref_props(tex["image"], ("Image",)) if tex and tex.get("image") is not None else None
            v = embedtex.floats(im.get("data")) if im else None
            if v:
                r[to] = ["A"] + [round(x, 4) for x in v[:2 * n]]
            elif props.get(k) is not None:
                self.warn("%s: %s is not an embedded float picture: particles start at one point" % (props.get("resource_name") or "particle material", k))
        return r

    def ref_props(self, g, types):
        """Raw props (dict) of the resource a SubResource / ExtResource (.tres) value names; None: another type, unreadable."""
        if isinstance(g, SubRef):
            i = self.sub_ids.get(g.id)
            if i and self.sub_raw[i - 1][0] in types:
                return dict(self.res_props(self.sub_raw[i - 1][0], self.sub_raw[i - 1][1]))
        elif isinstance(g, ExtRef):
            path = self.tex_res(g)
            if path and path.startswith("res://") and path.endswith(".tres"):
                try:
                    with open(os.path.join(self.imp.root, *path[6:].split("/")), encoding="utf-8") as f:
                        secs = read_sections(f.read())
                    main = next((s for s in secs if s.tag == "resource"), None)
                    return dict(main.props) if main is not None else {}
                except (OSError, ValueError) as e:
                    self.warn("%s %s: %s" % (types[0].lower(), path, str(e)[:80]))
        return None

    def embedded_tex(self, t, props):
        """PortableCompressedTexture2D / ImageTexture / Image with its pixels in the file -> import-made texture, its res path"""
        if t == "PortableCompressedTexture2D":
            if not props.get("_data"):
                return None
            im = embedtex.portable(props["_data"])
            so = props.get("size_override")
            if isinstance(so, Typed) and tuple(so.args[:2]) not in ((0, 0), im.size):
                self.warn("%s size_override %s differs from the picture (%dx%d): ignored" % ((t, list(so.args)) + im.size))
        else:
            if t == "ImageTexture":
                ref = props.get("image")
                props = self.ref_props(ref, ("Image",)) if ref is not None else None
            d = props.get("data") if props else None
            if not d:
                return None
            im = embedtex.image(d)
        return self.imp.gen_tex("embed_" + hashlib.sha1(im.tobytes() + repr(im.size).encode()).hexdigest()[:16], im)

    def noise_tex(self, props, sid):
        """Bake a NoiseTexture2D / NoiseTexture; its res path. Only shader materials use it: no texture, just the job
        (imp.noise_jobs) that fx.write_samplers bakes when a canvas shader samples it."""
        drawn = sid is None or self.drawn_sub(sid)
        n = self.ref_props(props.get("noise"), ("FastNoiseLite", "OpenSimplexNoise"))
        if n is None:
            return None
        v = self.imp.version_tuple()
        ver = v[0] * 100 + v[1]
        j = noisebake.job(props, n, self.ref_props(props.get("color_ramp"), ("Gradient",)), self.g3, ver)
        key = hashlib.sha1(repr(sorted((k, x) for k, x in j.items())).encode()).hexdigest()[:16]
        r = "res://__gen/noise_%s.png" % key
        if r in self.imp.tex:
            return r
        if not drawn:
            r = "res://__gen/samp_%s.png" % key        # own name: another file may still bake the drawn one
            self.imp.noise_jobs[r] = j
            return r
        im = noisebake.bake(j)
        if im is None:
            self.warn("noise texture not baked, made at its first draw: %s" % noisebake.bake.why)
            return None
        return self.imp.gen_tex("noise_" + key, im)

    def drawn_sub(self, sid):
        """False when every reference to sub-resource `sid` in this file is a shader parameter."""
        if getattr(self, "_shader_only", None) is None:
            drawn, seen = set(), set()

            def walk(v, shader):
                if isinstance(v, SubRef):
                    seen.add(str(v.id))
                    if not shader:
                        drawn.add(str(v.id))
                elif isinstance(v, (list, tuple)):
                    for x in v:
                        walk(x, shader)
                elif isinstance(v, dict):
                    for x in v.values():
                        walk(x, shader)
            for s in self.secs:
                for k, v in s.props:
                    walk(v, str(k).startswith(("shader_parameter/", "shader_param/")))
            self._shader_only = seen - drawn
        return str(sid) not in self._shader_only

    def gradient_tex(self, t, props):
        """Bake a GradientTexture(1D/2D) to an import-made texture; its res path (None: no gradient / unreadable)."""
        gp = self.ref_props(props.get("gradient"), ("Gradient",))
        if gp is None:
            return None
        im = gradients.bake(t, props, gp, self.g3, self.imp.engine_minor() >= 6)
        if im is None:
            return None
        h = hashlib.sha1(im.tobytes() + repr(im.size).encode()).hexdigest()[:16]
        return self.imp.gen_tex("gradient_" + h, im)

    def theme_key(self, k):
        parts = k.split("/")
        if len(parts) == 3:
            cat_map = {"colors": "theme_override_colors/", "constants": "theme_override_constants/",
                       "fonts": "theme_override_fonts/", "icons": "theme_override_icons/", "styles": "theme_override_styles/"}
            pre = cat_map.get(parts[1])
            if pre:
                n = self.imp.names.prop_name(pre + parts[2], False)
                for a, b in self.imp.names.theme:
                    if n == a:
                        n = b
                return parts[0] + "/" + parts[1] + "/" + n.split("/", 1)[1]
        return k

    def g3_res_fixups(self, t, props):
        d = dict(props)
        if t == "RectangleShape2D" and "extents" in d:
            ex = d.pop("extents")
            d["size"] = Typed("V2", [2 * x for x in ex.args]) if isinstance(ex, Typed) else ex
        if t in ("CapsuleShape2D",) and "height" in d:
            d["height"] = d["height"] + 2 * d.get("radius", 10.0)
            if "radius" not in d:
                d["radius"] = 10.0
        return list(d.items())

    # -- scene
    def scene(self, out):
        nodes, paths = [], {}
        self.srcs = []
        inst_nodes = set()
        conns, editable = [], []
        for s in self.secs:
            if s.tag == "node":
                self.node(s, nodes, paths, inst_nodes)
            elif s.tag == "connection":
                c = {}
                for side, key in (("from", "from"), ("to", "to")):
                    i, rest = self.lookup(str(s.attrs.get(key, ".")), paths)
                    c[side] = i
                    if rest:
                        c[side[0] + "path"] = rest
                fi = c.get("from")
                owner = nodes[fi - 1].get("t") if isinstance(fi, int) and 0 < fi <= len(nodes) and "fpath" not in c else None
                c = dict({"sig": self.imp.names.signal(str(s.attrs.get("signal", "")), self.g3, owner)}, **c)
                c["m"] = str(s.attrs.get("method", ""))
                c["flags"] = s.attrs.get("flags", 0)
                b = s.attrs.get("binds")
                if b:
                    c["binds"] = self.e(b)
                if s.attrs.get("unbinds"):
                    c["unbinds"] = s.attrs["unbinds"]
                conns.append(c)
            elif s.tag == "editable":
                i, rest = self.lookup(str(s.attrs.get("path", ".")), paths)
                editable.append(i if not rest else {"i": i, "path": rest})
        out["nodes"] = nodes
        out["conn"] = conns
        out["editable"] = editable

    def lookup(self, path, paths):
        """Scene-relative node path -> (index of the nearest listed node, rest of the path or None)."""
        if path in ("", "."):
            return 1, None
        if path in paths:
            return paths[path], None
        parts = path.split("/")
        for n in range(len(parts) - 1, 0, -1):
            pre = "/".join(parts[:n])
            if pre in paths:
                return paths[pre], "/".join(parts[n:])
        return 1, path

    def node(self, s, nodes, paths, inst_nodes):
        a = s.attrs
        name = str(a.get("name", ""))
        parent = a.get("parent")
        nd = {"n": name}
        if a.get("type"):
            t = self.cls(str(a["type"]))
            nd["t"] = t
            self.imp.types_seen.add(t)
            if t not in self.imp.names.api() and t in self.imp.classes:     # type= a script class_name
                if a.get("instance") is not None:
                    del nd["t"]
                else:
                    spath = self.imp.classes[t]
                    nd["t"] = self.imp.script_native_base(spath) or "Node"
                    if spath not in self.ext:
                        self.ext.append(spath)
                        self.ext_types.append("Script")
                    nd["s"] = ["ext", self.ext.index(spath) + 1]
            if self.g3 and a["type"] == "YSort":
                nd["_ysort"] = True
        inst = a.get("instance") or a.get("instance_placeholder")
        if isinstance(inst, (ExtRef, SubRef)):
            r = self.refs.ref(inst)
            nd["inst"] = r[1] if r[0] == "ext" else 0
            if a.get("instance_placeholder"):
                nd["placeholder"] = True
        elif isinstance(inst, str):
            nd["inst_path"] = res_join(self.res, inst)
            nd["placeholder"] = True
        if parent is None:
            if nodes:
                self.warn("second root node %r ignored as child of root" % name)
                parent = "."
            else:
                nd["p"] = 0
                key = "."
        if parent is not None:
            parent = str(parent)
            pi, rest = self.lookup(parent, paths)
            nd["p"] = pi
            full = name if parent == "." else parent + "/" + name
            key = full
            if "t" not in nd and "inst" not in nd and "inst_path" not in nd:
                nd["over"] = True
                nd["path"] = (rest + "/" + name) if rest else name
            elif rest:
                nd["ppath"] = rest
        if a.get("groups"):
            nd["g"] = [str(x) for x in a["groups"]]
        if "index" in a:
            try:
                nd["idx"] = int(a["index"])
            except (TypeError, ValueError):
                nd["idx"] = a["index"]
        if a.get("node_paths"):
            nd["np"] = [str(x) for x in getattr(a["node_paths"], "values", a["node_paths"])]
        if a.get("unique_id") is not None:
            pass
        # props
        # where this node comes from (scene res, path inside it), to type overrides of instanced nodes
        if "inst" in nd:
            src = (self.ext[nd["inst"] - 1], ".") if nd["inst"] else None
        elif nd.get("over") or nd.get("ppath"):
            psrc = self.srcs[nd["p"] - 1] if nd["p"] >= 1 and nd["p"] <= len(self.srcs) else None
            inner = nd["path"] if nd.get("over") else None
            src = (psrc[0], inner if psrc[1] == "." else psrc[1] + "/" + inner) if psrc and inner else None
        else:
            src = None
        self.srcs.append(src)
        t = nd.get("t")
        if t is None and src:                       # instance roots and overrides: type from the instanced scene
            t = self.imp.inst_node_type(src[0], src[1])
        props = {}
        crn = G3_CLASS_PROPS.get(t, {}) if self.g3 and t else {}
        for k, v in s.props:
            if k in DROP_PROPS or k.startswith("metadata/_edit") or k.startswith("editor/"):
                continue
            if k == "script":
                if v is not None:
                    nd["s"] = self.e(v)
                continue
            if self.g3:
                k2 = self.imp.names.prop_name(k, True, t)
                k2 = crn.get(k, crn.get(k2, k2))
                if k2 == k and k.startswith("rect_") is False:
                    pass
                k = k2
            props[k] = v
        if self.g3 and t:
            g3_node_fixups(t, props, self.has, defined="t" in nd)
            if nd.pop("_ysort", False):
                props["y_sort_enabled"] = True
        nd.pop("_ysort", None)
        if t and (self.has(t, "TileMap") or t == "TileMapLayer"):
            if self.g3 and "tile_data" in props and "format" not in props and src:
                fmt = self.imp.inst_node_prop(src[0], src[1], "format")    # instance override: format from the base scene
                if fmt is not None:
                    props["format"] = fmt
            base = None
            if src:
                base = lambda k, s=src: self.imp.inst_node_prop(s[0], s[1], k)
            tiles.node_layers(self, t, props, base)
        if t and self.has(t, "GridMap"):
            tiles.gridmap_node(self, props)
        if t == "AnimationPlayer" or any(k.startswith("libraries/") for k in props) or \
                (t is None and any(k.startswith(("anims/", "next/")) for k in props)):
            anim.player_libraries(self, props)
        fonts_scan.note_node(self, t, props, nd, key)
        self.note_tex_use(t, props)
        self.note_mesh_use(t, props)
        cn = self.imp.csg_nodes.get(self.res, {}).get(key) if getattr(self.imp, "csg_nodes", None) else None
        if cn:                                      # csg_prepass: built CSG root -> mesh key + trimesh faces
            props["__csg"] = cn["key"]
            if cn["faces"]:
                props["__csg_faces"] = Packed("PF", cn["faces"])
        nd["props"] = {k: self.e(v) for k, v in props.items()}
        if nd.get("t") and "s" not in nd:
            self.imp.check_props(self.res, t, props.keys())
        nodes.append(nd)
        paths[key] = len(nodes)
        return nd
