"""gdimport orchestrator: project dir -> converted package (ARCH §1): manifest.lua, scene/resource .lua data,
textures, audio, baked fonts, copied data files, psp_assets.pak, report.json."""
import collections
import concurrent.futures as cf
import fnmatch
import hashlib
import json
import math
import os
import posixpath
import re
import shutil
import tempfile
import time

from common.project import Project
from common.cfgfile import read_sections
from common.variant import Typed, GDict, ExtRef, Packed
from common.lua_emit import lua_module
from common.abi import ABI
from .names import Names
from .resconv import Conv
from . import textures, audio, sndcodec, fonts, pak, inputmap, i18n, opttrans, fx, binres, mouseui, mesh3d, gltf, meshres, csg, inert3d, navmesh, video, zoom, textsize

SKIP_DIRS = {".git", ".godot", ".import", ".mono", ".vscode", ".idea", "__pycache__", ".github"}
DATA_EXT = {".json", ".txt", ".csv", ".cfg", ".ini", ".xml", ".dat", ".yaml", ".yml", ".tsv", ".md", ".bin", ".save", ".ldtk", ".tmx", ".tsx", ".dialogue", ".po"}
FONT_EXT = (".ttf", ".otf", ".woff", ".woff2", ".fnt", ".pfb")
TEXT_NODES = ("Label", "Button", "LineEdit", "RichTextLabel", "TextEdit", "OptionButton", "MenuButton", "CheckBox",
              "CheckButton", "LinkButton", "ItemList", "SpinBox", "Tree", "TabContainer", "TabBar", "PopupMenu",
              "AcceptDialog", "ConfirmationDialog", "WindowDialog")
FONT3D_PX = 32                                   # largest baked glyph size of Label3D text
DEFAULT_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "default.ttf")
# 4.0-4.5 ship an older Open Sans SemiBold (v1.10, other advances: Label widths differ by a pixel) than 4.6+ (v3.003 = default.ttf)
DEFAULT_FONT_40 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "default_40.ttf")
# Godot 3's built-in theme font: the lodpi BitmapFont (height 14, ascent 11) dumped from the real binaries
# (runtime/tools/theme/emit.py) as BMFont text; baked natively (sc = 1) like any .fnt
G3_DEFAULT_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "g3_default.fnt")
# G3 TileMap node props (gone from the G4 class) that the runtime implements: runtime/lua/engine/tilemap3.lua + physics_query.lua
G3_TILEMAP_PROPS = {"mode", "cell_quadrant_size", "cell_custom_transform", "cell_half_offset", "cell_tile_origin", "cell_y_sort",
                    "cell_clip_uv", "centered_textures", "compatibility_mode", "show_collision", "collision_use_parent",
                    "collision_use_kinematic", "collision_friction", "collision_bounce", "collision_layer", "collision_mask",
                    "occluder_light_mask", "bake_navigation", "navigation_layers"}


def res_sections(p, res):
    """sections of a text (.tres) or binary (RSRC/RSCC) resource file"""
    with open(p, "rb") as f:
        raw = f.read()
    if raw[:4] in (b"RSRC", b"RSCC"):
        return binres.read(raw, res)
    return read_sections(raw.decode("utf-8", "replace"))


def is_lfs_pointer(path):
    """A git-lfs pointer file checked in instead of the asset (clone without LFS)."""
    try:
        with open(path, "rb") as f:
            return f.read(40).startswith(b"version https://git-lfs.github.com/spec/")
    except OSError:
        return False


def tex_rel(res):
    """Package path (under gd/) of texture res: res path as is (+ .png); synthetic 3D image keys a.glb::img0 -> a.glb__img0."""
    rel = res[6:].replace("::", "__")
    return rel if rel.lower().endswith(".png") else rel + ".png"


def _tex_job(args):
    t, out = args
    textures.probe(t)
    if t.err:
        return t, 0
    return t, textures.write(t, out)


def _snd_job(args):
    src, out_base, music, ch, cut, stereo, pcm_rate = args
    try:
        mp3, pcm, n_mp3, n_pcm = audio.convert(src, out_base, music, keep_stereo=stereo, channels=ch, cut_samples=cut, pcm_rate=pcm_rate)
        return out_base, mp3, pcm, n_mp3, n_pcm, None
    except Exception as e:                                        # noqa: BLE001
        err = getattr(e, "stderr", None)
        msg = err.decode("utf-8", "replace").strip() if isinstance(err, bytes) and err.strip() else str(e)
        return out_base, None, None, 0, 0, msg[:200]


HARD_AREA = 0.6          # pixel-art auto mode: share of measured texture area that must look hard-edged
CROP_MAX = 0.03          # screen fit "crop": at most this share of the viewport cut per axis (HUDs sit near the edges)
CAM_BYTES = 512 * 1024   # a texture gets a camera zoom's extra texels up to this size (apply_cam_zoom)
SMALL_ART = 64            # pixel mode, magnified art: a texture this small on both sides stays at its size, whatever hard() says
FEW_COLORS = 32           # ... and so does one without semi-transparent texels and at most this many colours (thin cracks, line art)
MAG_MIN = 3              # pixel art counts as magnified in the viewport from this many scale/zoom >= 2 nodes
FILL_MIN = 0.9           # screen fit "integer" with bars: at least this share of the best-fit size


def call_args(t, i):
    """The arguments of a call as text, split at its own commas; i = just after its "(". Unclosed: what is there."""
    out, depth, a, q = [], 0, i, None
    while i < len(t):
        c = t[i]
        if q:
            if c == "\\":
                i += 1
            elif c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c == "," and depth == 0:
            out.append(t[a:i]); a = i + 1
        i += 1
    return out + [t[a:i]]


def fit_scale(vw, vh, mode="auto", W=480, H=272, frac=True):
    """(scale, kind) for a vw x vh viewport on a W x H screen. kind "fit" = min(W/vw, H/vh) (bars on one axis);
    "integer" = an integer n or 1/n at or below fit (bars, every art pixel the same size); "crop" = n or 1/n
    above fit, the overflow cut off centred. mode auto picks the n or 1/n closest to fit that needs at most
    CROP_MAX crop or keeps FILL_MIN of the fit size, else fit; mode integer/crop force that kind. frac=False:
    no 1/n (art drawn 1:1 in the viewport gains nothing from them). Mirror: G.fit_scale in engine/tree.lua
    (stretch-expanded viewports)."""
    s0 = min(W / float(vw), H / float(vh))
    cands = sorted({float(n) for n in range(1, 9)} | ({1.0 / n for n in range(2, 9)} if frac else set()))
    lo = [c for c in cands if c <= s0 + 1e-9]
    hi = [c for c in cands if c >= s0 - 1e-9]
    if mode == "fit":
        return s0, "fit"
    if mode == "integer":
        return (lo[-1], "integer") if lo else (s0, "fit")
    if mode == "crop":
        return (hi[0], "crop") if hi else (s0, "fit")
    best = None
    for c in cands:
        if abs(c - s0) < 1e-9:
            return c, "integer"
        if c > s0:
            ok = max(vw * c - W, 0) / (vw * c) <= CROP_MAX and max(vh * c - H, 0) / (vh * c) <= CROP_MAX
            kind = "crop"
        else:
            ok = c / s0 >= FILL_MIN
            kind = "integer"
        if ok and (best is None or abs(math.log(c / s0)) < abs(math.log(best[0] / s0))):
            best = (c, kind)
    return best or (s0, "fit")


class Importer:
    def __init__(self, root, outdir, target="psp", budget=12 * 1024 * 1024, min_font_px=8, assets=True, jobs=None,
                 default_font=None, write_pak=True, engine=None, scale_mode="auto", screen_fit="auto", m3d=None):
        self.engine = engine
        self.m3d_dir = m3d                       # --m3d: m3d_export.py dump dir (mesh3d.py)
        self.m3d = None
        self.scale_mode_arg, self.screen_fit_arg = scale_mode, screen_fit
        # pixel-art signals gathered while converting (decide_scale_mode): node scales >= 2, camera magnification,
        # explicit CanvasItem texture_filter values
        self.px = {"mag": 0, "nearest_nodes": 0, "linear_nodes": 0}
        self.tex_draw = {}                  # res -> draw sizes of stretched TextureRects / scaled nodes (resconv)
        self.cam_zoom = {}                  # scene res -> largest magnification of its Camera2D nodes (resconv)
        self.world_tex, self.flat_tex = {}, set()   # textures of plain 2D nodes (-> largest node scale) / of Controls and lights (resconv)
        self.tex_use = None                 # --tex-use: GDRT_TEXUSE dump of a run (apply_tex_use)
        self.root, self.out = os.path.abspath(root), os.path.abspath(outdir)
        self.target, self.budget, self.min_font_px = target, budget, min_font_px
        self.assets, self.jobs, self.write_pak = assets, jobs or os.cpu_count() or 2, write_pak
        self.proj = Project(self.root)
        self.g3 = self.proj.godot == 3
        self.default_font = default_font or (G3_DEFAULT_FONT if self.g3 else DEFAULT_FONT_40 if self.engine_minor() < 6 else DEFAULT_FONT)
        self.names = Names()
        self.rep = {"warnings": collections.defaultdict(list), "errors": [], "unknown_nodes": collections.Counter(),
                    "unmapped_props": collections.Counter(), "tex_steps": [], "dropped": collections.Counter()}
        self.res = {}
        self.stats = {}                          # per instance (a class-level dict leaked stats between imports)
        self.uids = {}
        self.addon_src = {}                 # resource file an addon's importer made -> the res-relative path it is loaded by
        self.font_uses = set()
        self.font3d = set()                      # Label3D: (font, size, outline_size)
        self.particle_meshes, self.shown_meshes = set(), set()   # mesh keys: drawn by 3D particles / by a node of its own
        self.theme_fonts = set()                 # fonts a Theme sets per type / as default (G4 size overrides apply to them)
        self.text = textsize.TextSizes(self)     # the scenes' text nodes and what sets their font size (decide_zoom)
        self.type_sizes = {}                     # G4 Theme font sizes: control type ("" = default_font_size) -> {size}
        self.themed_fonts = set()                # G4 (font, control type) of nodes with a font override but no size of their own
        self.override_sizes = set()              # G4 theme_override_font_sizes / LabelSettings sizes with no font of their own
        self.snd_music = set()
        self.gen_snds, self.gen_snd_dir = {}, None   # gen_snd(): sounds made at import from inline PCM data
        self.gen_snd_seen = {}
        self.refs_by_type = collections.defaultdict(set)
        self._script_refs = None
        self._own_data = None
        self._script_words = None
        self.res_ext = {}                        # scene/resource -> its ext_resource paths (tex_sets: resident sets)
        self.theme_res = ""                      # gui/theme/custom (its textures stay loaded)
        self.builtin = {}
        self.types_seen = set()   # scene node types (G4 names): manifest uses3d
        self.gridmaps, self.meshlib_nav = [], False   # tiles.gridmap_node: bake_navigation of each GridMap; a MeshLibrary has navigation meshes
        self.csg_nodes, self.csg_meshes, self.csg_notes = {}, {}, {}   # csg_prepass
        self.fx = fx.Fx(self)
        self.res_tex, self.noise_jobs = {}, {}   # .tres with a baked picture -> its texture; noise only shaders sample -> its job
        self.t0 = time.time()

    # ---- callbacks used by resconv
    def report_item(self, res, msg):
        lst = self.rep["warnings"][res]
        if msg not in lst and len(lst) < 50:
            lst.append(msg)

    def uid_path(self, uid):
        return self.uids.get(uid)

    def script_mentions(self, word):
        for p in self.files:
            if p.endswith(".gd"):
                try:
                    if word in open(p, encoding="utf-8", errors="replace").read():
                        return True
                except OSError:
                    pass
        return False

    def script_res_refs(self):
        """res:// string literals in the project's .gd files (load/preload/ResourceLoader targets), cached"""
        if self._script_refs is None:
            refs = set()
            for p in self.files:
                if p.endswith(".gd"):
                    try:
                        txt = open(p, encoding="utf-8", errors="replace").read()
                    except OSError:
                        continue
                    refs.update(m.group(2) for m in re.finditer(r"""(["'])(res://[^"'\n]+)\1""", txt))
            self._script_refs = refs
        return self._script_refs

    def script_font_sizes(self):
        """Text sizes the project's scripts set: numbers (or names of constants / variables / exports with a number) in
        add_theme_font_size_override(), <...>font_size = N, draw_string() and its kin, get_string_size(). -> the 16 named
        most often. Sizes seen nowhere are drawn from the next larger bake (runtime font_sized)."""
        num = r"(\d+(?:\.\d+)?)(?![\w.])"
        named, seen, refs = {}, collections.Counter(), collections.Counter()
        texts = []
        for p in self.files:
            if p.endswith(".gd"):
                try:
                    t = open(p, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if not re.search(r"(?m)^\s*extends\s+Editor|\bEditorInterface\b", t):   # (an addon's editor side)
                    texts.append(re.sub(r"(?m)^\s*#.*$", "", t))
        arg_of = {"add_theme_font_size_override": 1, "draw_string": 5, "draw_multiline_string": 5, "draw_string_outline": 5,
                  "draw_char": 3, "get_string_size": 3, "get_multiline_string_size": 3}
        for t in texts:
            for m in re.finditer(r"(?m)^\s*(?:@?export\w*\s*(?:\([^)\n]*\))?\s*)*(?:static\s+)?(?:const|var)\s+(\w+)\s*(?::\s*\w*\s*)?=\s*" + num, t):
                named.setdefault(m.group(1), set()).add(float(m.group(2)))
            for m in re.finditer(r"\b(\w*font_size)\s*(?::\s*\w*\s*)?=(?!=)\s*(?:%s|([A-Za-z_]\w*)\b(?!\s*[(.\[]))" % num, t):
                if m.group(2):
                    seen[float(m.group(2))] += 1
                else:
                    refs[m.group(3)] += 1
            for m in re.finditer(r"\b(%s)\s*\(" % "|".join(arg_of), t):
                a = call_args(t, m.end())
                if len(a) > arg_of[m.group(1)]:
                    v = a[arg_of[m.group(1)]].strip()
                    if re.fullmatch(num, v):
                        seen[float(v)] += 1
                    elif re.fullmatch(r"[A-Za-z_]\w*", v):
                        refs[v] += 1
        for name, n in refs.items():
            for v in named.get(name, ()):
                seen[v] += n
        sizes = collections.Counter()
        for v, n in seen.items():
            if 6 <= v <= 200:
                sizes[int(round(v))] += n
        return [s for s, _ in sorted(sizes.items(), key=lambda x: (-x[1], x[0]))[:16]]

    FONT_EXT = (".ttf", ".otf", ".woff", ".woff2", ".ttc", ".fnt")

    def text_res_font_refs(self):
        """{font path: sizes} for font files named by a string inside a text resource/scene (an addon's style dict,
        e.g. Dialogic `"normal_font": "\\"res://f.ttf\\""`, loaded by script at run time). Sizes: numeric values of
        keys containing "size" in the same file (6..96: likely what the script applies), plus the caller's default."""
        out = collections.defaultdict(set)
        rx = re.compile(r"res://[^\"'\\\n]+?(?:%s)\b" % "|".join(re.escape(e) for e in self.FONT_EXT), re.I)
        szrx = re.compile(r"""^\s*"?[\w/]*size[\w/]*"?\s*[:=]\s*"?(\d+(?:\.\d+)?)"?""", re.I | re.M)
        for p in self.files:
            if not p.endswith((".tres", ".tscn")):
                continue
            try:
                txt = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            hits = [m.group(0) for m in rx.finditer(txt) if txt[max(0, m.start() - 6):m.start()] != 'path="']
            if not hits:
                continue
            sizes = {int(round(float(x))) for x in szrx.findall(txt) if 6 <= float(x) <= 96}
            for f in hits:
                out[f] |= sizes
        return out

    def note_ref(self, frm, path, typ):
        self.refs_by_type[typ].add(path)

    def font_use(self, font, size, outline):
        self.font_uses.add((font, None if size is None else int(round(size)), int(outline or 0)))

    def uses_text(self, t):
        return any(self.names.is_a(t, x) for x in TEXT_NODES)

    def builtin_script(self, scene_res, sid, src):
        rid = "%s::%s" % (scene_res, sid)
        rel = scene_res[6:] + "__" + re.sub(r"[^A-Za-z0-9_]", "_", str(sid))
        self.builtin[rid] = (rel, src or "")
        return rid

    def uses_3d(self):
        """A scene node or a script base is a Node3D descendant (G3 Spatial family included)."""
        n3d = node3d_classes()
        if self.types_seen & n3d:
            return True
        for r in self.res.values():
            src = r.get("src") if isinstance(r, dict) else None
            if not src:
                continue
            try:
                txt = open(os.path.join(self.out, src), encoding="utf-8", errors="replace").read(20000)
            except OSError:
                continue
            m = re.search(r'^\s*extends\s+([A-Za-z_]\w*)', txt, re.M)
            if m and self.names.class_name(m.group(1), self.g3) in n3d:
                return True
        return False

    def script_native_base(self, script_res, depth=0):
        """Native class a script ultimately extends (via class_name / path extends), or None."""
        if depth > 16:
            return None
        try:
            txt = open(self.proj.res_to_abs(script_res), encoding="utf-8", errors="replace").read(20000)
        except OSError:
            return None
        m = re.search(r'^\s*extends\s+("([^"]+)"|\'([^\']+)\'|[A-Za-z_][\w.]*)', txt, re.M)
        if not m:
            return "RefCounted" if not self.g3 else "Reference"
        if m.group(2) or m.group(3):
            p = m.group(2) or m.group(3)
            return self.script_native_base(p if p.startswith("res://") else "res://" + p, depth + 1)
        name = self.names.class_name(m.group(1).split(".")[0], self.g3)
        if name in self.classes and name not in self.names.api():
            return self.script_native_base(self.classes[name], depth + 1)
        return name

    def _scene_tbl(self, scene_res):
        """scene res path -> {node path: (type, instanced scene res, raw props dict)} (cached)."""
        cache = self.__dict__.setdefault("_scene_nodes", {})
        if scene_res not in cache:
            tbl = {}
            try:
                secs = res_sections(self.proj.res_to_abs(scene_res), scene_res)
                ext = {s.attrs.get("id"): s.attrs.get("path") for s in secs if s.tag == "ext_resource"}
                for s in secs:
                    if s.tag != "node":
                        continue
                    par = s.attrs.get("parent")
                    nm = str(s.attrs.get("name", ""))
                    key = "." if par is None else (nm if par == "." else "%s/%s" % (par, nm))
                    inst = s.attrs.get("instance")
                    ip = ext.get(inst.id) if isinstance(inst, ExtRef) else None
                    if ip and ip.startswith("uid://"):
                        ip = self.uids.get(ip, ip)
                    tbl[key] = (s.attrs.get("type"), ip, dict(s.props))
            except Exception:                                     # noqa: BLE001
                pass
            cache[scene_res] = tbl
        return cache[scene_res]

    def inst_node_prop(self, scene_res, inner, key, depth=0):
        """Raw value of property `key` the node at `inner` of `scene_res` gets from that scene or the scenes it instances
        (Godot applies the instanced scene's values first), or None when no scene in the chain sets it."""
        if depth > 16 or not scene_res:
            return None
        tbl = self._scene_tbl(scene_res)
        ent = tbl.get(inner)
        if ent and key in ent[2]:
            return ent[2][key]
        if ent and ent[1]:
            return self.inst_node_prop(ent[1], ".", key, depth + 1)
        parts = [] if inner == "." else inner.split("/")
        for n in range(len(parts) - 1, -1, -1):
            pre = "/".join(parts[:n]) or "."
            e = tbl.get(pre)
            if e and e[1]:
                return self.inst_node_prop(e[1], "/".join(parts[n:]), key, depth + 1)
        return None

    def inst_node_type(self, scene_res, inner, depth=0):
        """G4 class of the node at path `inner` inside scene `scene_res` (following instances), or None."""
        if depth > 16 or not scene_res:
            return None
        tbl = self._scene_tbl(scene_res)
        ent = tbl.get(inner)
        if ent and ent[0]:
            return self.names.class_name(str(ent[0]), self.g3)
        if ent and ent[1]:
            return self.inst_node_type(ent[1], ".", depth + 1)
        parts = [] if inner == "." else inner.split("/")
        for n in range(len(parts) - 1, -1, -1):
            pre = "/".join(parts[:n]) or "."
            e = tbl.get(pre)
            if e and e[1]:
                return self.inst_node_type(e[1], "/".join(parts[n:]), depth + 1)
        return None

    def check_props(self, res, t, keys):
        api = self.names.api()
        if t not in api:
            if not (self.g3 and t in ("Navigation", "Navigation2D")):   # 3.x only; the runtime has them (navigation3d.lua, navigation.lua)
                self.rep["unknown_nodes"][t] += 1
            return
        for k in keys:
            if k in ("tile_layers", "libraries", "layout_mode", "anchors_preset", "cell_size", "__next") or \
                    k.startswith(("theme_override_", "metadata/", "layer_", "__csg", "__gm")):
                continue
            if self.g3 and t == "TileMap" and k in G3_TILEMAP_PROPS:
                continue
            if self.names.has_prop(t, k) is False:
                self.rep["unmapped_props"]["%s.%s" % (t, k)] += 1

    # ---- helpers
    def rel(self, path):
        return self.addon_src.get(path) or os.path.relpath(path, self.root).replace(os.sep, "/")

    def outp(self, rel):
        p = os.path.join(self.out, "gd", *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        return p

    def write_lua(self, rel, data, header=None):
        with open(self.outp(rel), "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(lua_module(data, header))

    def import_cfg(self, path):
        p = path + ".import"
        if not os.path.isfile(p):
            return None
        try:
            secs = read_sections(open(p, encoding="utf-8", errors="replace").read())
        except Exception:                                         # noqa: BLE001
            return {}
        return {s.tag: dict(s.props) for s in secs}

    # ---- scan
    def scan(self):
        files = []
        for dp, dn, fn in os.walk(self.root):
            if os.path.exists(os.path.join(dp, ".gdignore")) and dp != self.root:
                dn[:] = []
                continue
            dn[:] = sorted(d for d in dn if d not in SKIP_DIRS)
            for f in sorted(fn):
                if f.startswith("._"):                  # macOS AppleDouble resource forks, not assets
                    self.rep["dropped"]["macOS ._ file"] += 1
                    continue
                files.append(os.path.join(dp, f))
        self.addon_imports(files)
        self.files = files
        for p in files:
            if p.endswith(".import") or p.endswith(".uid"):
                try:
                    txt = open(p, encoding="utf-8", errors="replace").read(4096)
                except OSError:
                    continue
                m = re.search(r'uid\s*=\s*"(uid://[^"]+)"', txt) if p.endswith(".import") else re.match(r"\s*(uid://\S+)", txt)
                if m:
                    target = p[:-7] if p.endswith(".import") else p[:-4]
                    self.uids[m.group(1)] = "res://" + self.rel(target)
            elif p.endswith((".tscn", ".tres")):
                try:
                    head = open(p, encoding="utf-8", errors="replace").readline()
                except OSError:
                    continue
                m = re.search(r'uid="(uid://[^"]+)"', head)
                if m:
                    self.uids[m.group(1)] = "res://" + self.rel(p)
            elif p.endswith((".scn", *binres.BIN_RES_EXT)):
                try:
                    u = binres.file_uid(p)
                except OSError:
                    continue
                if u:
                    self.uids[u] = "res://" + self.rel(p)

    # what the engine's own importers make is read from the source file
    ENGINE_IMPORTERS = {"keep", "skip", "image", "bitmap", "scene", "animation_library", "wav", "mp3", "ogg_vorbis", "oggvorbisstr", "csv",
                        "csv_translation", "wavefront_obj", "svg", "dpi_texture", "glsl", "shader"}

    def addon_imports(self, files):
        """Files an addon's importer reads (.dialogue, .ink.json, .aseprite, ...): Godot loads the resource named by the [remap] path of the
        .import file under the source file's path. Those resources join `files`, rel() gives them the source's path."""
        for p in [f for f in files if f.endswith(".import")]:
            remap = (self.import_cfg(p[:-7]) or {}).get("remap") or {}
            imp, made = remap.get("importer"), remap.get("path")
            if (not isinstance(imp, str) or not isinstance(made, str) or imp in self.ENGINE_IMPORTERS or "texture" in imp
                    or imp.startswith("font_data")):
                continue
            q = self.proj.res_to_abs(made)
            if q and os.path.splitext(q)[1].lower() in (".tres", ".tscn", *binres.BIN_RES_EXT) and os.path.isfile(q):
                self.addon_src[q] = os.path.relpath(p[:-7], self.root).replace(os.sep, "/")
                files.append(q)

    # ---- project settings
    def settings(self):
        P = self.proj
        if self.g3:
            vw = P.get_any("display/window/size/width", default=1024)
            vh = P.get_any("display/window/size/height", default=600)
            mode = {"2d": "canvas_items", "viewport": "viewport", "disabled": "disabled"}.get(
                P.get("display/window/stretch/mode", "disabled"), "disabled")
            aspect = P.get("display/window/stretch/aspect", "ignore")
            sscale = P.get("display/window/stretch/shrink", 1.0)
        else:
            vw = P.get_any("display/window/size/viewport_width", default=1152)
            vh = P.get_any("display/window/size/viewport_height", default=648)
            mode = P.get("display/window/stretch/mode", "disabled")
            aspect = P.get("display/window/stretch/aspect", "keep")
            sscale = P.get("display/window/stretch/scale", 1.0)
        self.vw, self.vh = int(vw), int(vh)
        self.S = min(480.0 / self.vw, 272.0 / self.vh)
        self.stretch_mode = mode
        name = P.get("application/config/name", os.path.basename(self.root))
        main = P.get("application/run/main_scene", "")
        th = P.get("gui/theme/custom", "")
        self.theme_res = self.uids.get(th, th) if isinstance(th, str) else ""
        if isinstance(main, str) and main.startswith("uid://"):
            main = self.uids.get(main, main)
        clear = P.get_any("rendering/environment/defaults/default_clear_color", "rendering/environment/default_clear_color")
        clear = clear.args if isinstance(clear, Typed) else [0.3, 0.3, 0.3, 1.0]
        if self.g3:
            pf = P.get("importer_defaults/texture")
            filt = "linear"
            if isinstance(pf, GDict) and pf.get("flags/filter") is False:
                filt = "nearest"
            snap = bool(P.get("rendering/2d/snapping/use_gpu_pixel_snap", False))
            pfps = P.get("physics/common/physics_fps", 60)
            maxfps = P.get("debug/settings/fps/force_fps", 0)
        else:
            f = P.get("rendering/textures/canvas_textures/default_texture_filter", 1)
            filt = "nearest" if f in (0, 3) else "linear"        # Viewport.DefaultCanvasItemTextureFilter: 2 linear, 3 nearest with mipmaps
            snap = bool(P.get("rendering/2d/snap/snap_2d_transforms_to_pixel", False)
                        or P.get("rendering/2d/snap/snap_2d_vertices_to_pixel", False))
            pfps = P.get("physics/common/physics_ticks_per_second", 60)
            maxfps = P.get("application/run/max_fps", 0)
        self.tex_filter = filt
        self.px["snap"] = snap
        m = {"v": 1, "godot": 3 if self.g3 else 4, "minor": self.proj.minor, "engine": self.engine_version(),
             "name": str(name), "main_scene": main,
             "viewport": {"w": self.vw, "h": self.vh},
             "stretch": {"mode": mode, "aspect": aspect, "scale": sscale},
             "screen_scale": round(self.S, 6), "physics_fps": pfps, "max_fps": maxfps,
             "default_clear": [round(x, 6) for x in clear], "tex_filter": filt, "snap_2d_px": snap}
        r = 0 if self.g3 else P.get("rendering/textures/canvas_textures/default_texture_repeat", 0)
        if r in (1, 2):                                          # enabled, mirror
            m["tex_repeat"] = r
        ms = 8 if self.g3 else P.get("physics/common/max_physics_steps_per_frame", 8)
        if ms != 8:
            m["max_steps"] = ms
        auto = []
        for k, v in P.section("autoload"):
            if isinstance(v, str):
                single = v.startswith("*")
                path = v.lstrip("*")
                if path.startswith("uid://"):   # 4.4+ project.godot names autoloads by uid
                    path = self.uids.get(path, path)
                auto.append({"name": k, "path": path, "singleton": single})
        m["autoload"] = auto
        if self.uids:   # runtime load("uid://...") / ResourceUID
            m["uids"] = dict(sorted(self.uids.items()))
        inp, order, pmap = inputmap.build(P, self.names, lambda s: self.report_item("project.godot", s))
        m["input"] = inp
        m["input_order"] = order
        m["psp_map"] = pmap
        # gdconvert's godot.json controls.mouse_ui; the runtime only gets the verdict (default pointer on the stick)
        self.mouse_ui = mouseui.scan(self.files, inp)
        if self.mouse_ui["mouse"]:
            m["cursor"] = True
            m["psp_map"] = inputmap.pointer_map(pmap, inp)
        texts = self.script_texts()
        joy = zoom.joy_reads(texts, self.g3)
        if self.start_event():
            joy.add("start")
        keys = inputmap.esc_button(m["psp_map"], inp, joy, texts)
        if keys:
            m["psp_keys"] = keys
        layers = {"physics": [], "render": []}
        for key, dst in (("layer_names/2d_physics/layer_", "physics"), ("layer_names/2d_render/layer_", "render")):
            for i in range(1, 33):
                v = P.get(key + str(i))
                if v:
                    while len(layers[dst]) < i - 1:
                        layers[dst].append("")
                    layers[dst].append(str(v))
        m["layers"] = layers
        m["settings"] = self.extra_settings()
        if self.res_loaders():
            m["res_loaders"] = [{"script": s, "ext": sorted(ex)} for s, ex in self.res_loaders()]
        self.man = m

    def extra_settings(self):
        """Project settings the runtime may read through ProjectSettings.get_setting: plain values as they are, containers
        and typed values (Dictionary/Array/Vector2/Color..., e.g. Dialogic's dialogic/variables) in the resource encoding
        (G.variant.decode); values with resource references are skipped."""
        from .encode import enc
        out = {}
        for k, v in self.proj.settings.items():
            if k.startswith(("input/", "editor_plugins/", "importer_defaults/", "_global_script")) or "/" not in k:
                continue
            if isinstance(v, (bool, int, float, str)):
                out[k] = v
            elif v is not None:
                try:
                    out[k] = enc(v, None)
                except Exception:          # noqa: BLE001 (an ExtResource/Object inside: not a plain setting)
                    continue
        out.update(self.default_settings(out))
        return out

    def default_settings(self, have):
        """Engine defaults (API DB ProjectSettings props of manifest.engine) of plain-typed settings the scripts name
        as string literals but project.godot leaves unset: get_setting("display/window/size/width") is 1024 in G3, not null."""
        try:
            props = (self.names.api(self.engine_version()).get("ProjectSettings") or {}).get("props") or {}
        except (OSError, ValueError):
            return {}
        conv = {"bool": lambda s: s == "true", "int": int, "float": float, "String": lambda s: s[1:-1] if s[:1] == '"' else s}
        out = {}
        for p in self.files:
            if not p.endswith((".gd", ".cs")):
                continue
            try:
                txt = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for k in re.findall(r"""["']([a-z0-9_]+(?:/[A-Za-z0-9_.]+)+)["']""", txt):
                ent = props.get(k)
                if k in have or k in out or not ent or ent[0] not in conv or len(ent) < 4 or ent[3] in ("", None):
                    continue
                try:
                    out[k] = conv[ent[0]](str(ent[3]))
                except ValueError:
                    pass
        return out

    @staticmethod
    def steam_init_dict(txt):
        """GodotSteam's steamInit() returned a Dictionary (status, verbal) for years and a bool since 3.29/4.14: which one does this
        script read? (engine/steam.lua; steamInitEx() is always a Dictionary, so a script with that one says nothing about steamInit)"""
        txt = re.sub(r"^\s*#.*$", "", txt, flags=re.M)
        if not re.search(r"\bsteamInit\s*\(", txt) or re.search(r"\bsteamInitEx\s*\(", txt):
            return False
        return re.search(r"""["'](?:status|verbal)["']|\.(?:status|verbal)\b|:\s*Dictionary\s*=[^\n]*\bsteamInit\s*\(""", txt) is not None

    # ---- main
    def class_base(self, r):
        """`base` of get_global_class_list: the class a script names in `extends`; for `extends "res://x.gd"` what that script extends (not its class_name)"""
        for _ in range(64):
            b = self.script_ext[r][1]
            if "/" not in b:
                return b
            if b not in self.script_ext:
                return ""
            r = b
        return ""

    def run(self):
        os.makedirs(self.out, exist_ok=True)
        self.scan()
        self.settings()
        exts = collections.defaultdict(list)
        for p in self.files:
            exts[os.path.splitext(p)[1].lower()].append(p)
        self.classes = {}
        self.lists_classes, self.script_ext = False, {}   # path -> (class_name or None, what it extends: a class or a path)
        for p in exts[".gd"]:
            r = "res://" + self.rel(p)
            self.res[r] = {"k": "script", "f": "gd/%s.lua" % self.rel(p)}
            try:
                txt = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            self.lists_classes |= "get_global_class_list" in txt
            m = re.search(r"^\s*class_name\s+([A-Za-z_]\w*)", txt, re.M)
            if m:
                self.classes[m.group(1)] = r
            b = re.search(r"^(?:class_name\s+\w+\s+)?extends\s+([A-Za-z_]\w*|\"[^\"\n]+\"|'[^'\n]+')", txt, re.M)   # (an indented one is an inner class's)
            b = b.group(1) if b else "Reference" if self.g3 else "RefCounted"
            if b[0] in "\"'":
                b = b[1:-1] if "://" in b else "res://" + os.path.normpath(os.path.join(os.path.dirname(r[6:]), b[1:-1])).replace(os.sep, "/")
            self.script_ext[r] = (m and m.group(1), b)
            if self.steam_init_dict(txt):
                self.man["steam_init_dict"] = True
        # C# (Godot 3 Mono) scripts: transpiler/cs2lua writes cs/ (CSharp.lua output + cs/scripts.lua path -> type);
        # the runtime binds a k=cs entry to its C# class (engine/cs_bridge.lua). Without cs2lua output gdrt reports it.
        for p in exts[".cs"]:
            self.res["res://" + self.rel(p)] = {"k": "cs"}
        if exts[".cs"]:
            self.man["cs"] = True
        # textures need sizes before scenes (G3 TileSet whole-texture regions)
        self.tex = {}
        self.gen_dir = None                 # gen_tex(): images made at import (gradient textures)
        for e in textures.IMG_EXT:
            for p in exts[e]:
                self.add_tex(p)
        for e in video.EXT:
            for p in exts[e]:
                self.add_video(p)
        self.csg_prepass(exts)                  # before scenes convert: Conv.node adds __csg / __csg_faces
        self.conv_resources(exts[".tscn"] + exts[".tres"])
        self.conv_resources([p for e in binres.BIN_RES_EXT for p in exts[e]], binary=True)
        self.conv_resources(exts[".scn"], binary=True)
        direct = self.import_3d_files(exts)     # .glb/.gltf/.obj read here (gltf.py) unless the dump has them
        if self.m3d_dir or direct:
            self.m3d = mesh3d.Mesh3D(self, self.m3d_dir, direct)
            self.m3d.prepare()                  # dumped images -> self.tex, 3D textures capped before planning
        self.tr_cps = set()                     # characters of compiled translations
        self.tr_remaps = self.translation_remaps()
        self.do_translations()
        for p in self.files:
            if p.lower().endswith(fx.SHADER_EXT):
                self.fx.shader_file("res://" + self.rel(p))
                self.fx.file_program("res://" + self.rel(p))
        self.fx_report = self.fx.finish()
        self.fx_tex = self.fx.write_samplers() if self.assets else {}
        self.stats["shader_nodes"] = sum(1 for s in self.fx_report["shaders"] if s.get("material") != "(parent)")
        self.stats["particle_nodes"] = len(self.fx_report["particles"])
        self.extra_glyphs = self.collect_codepoints()
        self.decide_scale_mode()
        if self.assets:
            try:
                self.do_textures()
            finally:
                if self.gen_dir:
                    shutil.rmtree(self.gen_dir, ignore_errors=True)
            self.do_audio(exts)
            self.do_fonts(exts)
            self.do_shaders()
            self.copy_data()
        if self.m3d:
            self.m3d.write()                    # gd/m3d/*.m3d, imported-scene Lua, manifest m3d + res entries
        for rid, (rel, src) in self.builtin.items():
            p = os.path.join(self.out, "gd_src", *rel.split("/")) + ".gd"
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(src)
            self.res[rid] = {"k": "script", "f": "gd/%s.gd.lua" % rel, "src": "gd_src/%s.gd" % rel}
        self.man["classes"] = self.classes
        if self.lists_classes:   # ProjectSettings.get_global_class_list()
            self.man["class_bases"] = {n: self.class_base(r) for n, r in self.classes.items() if r in self.script_ext}
        if self.fx.programs:                                  # canvas shaders (runtime/c/shfx.c), kept entries: a material uses them
            self.man["shfx"] = self.fx.programs
            self.man["shfx_tex"] = self.fx_tex
            if self.fx.sizes:
                self.man["shfx_size"] = self.fx.sizes
        if self.fx.sh3:                                       # spatial shaders: what a plain material can show (render3d.lua)
            self.man["sh3"] = self.fx.sh3
        self.man["res"] = dict(sorted(self.res.items()))
        if self.uses_3d() or self.m3d:
            self.man["uses3d"] = True   # runtime loads the inert 3D node API (engine/node3d.lua + stubs3d.lua)
        self.man["buses"] = self.buses()
        self.man.setdefault("fonts", {})
        self.man["stats"] = self.stats
        self.man["abi"] = ABI   # gdrt refuses another ABI's conversion (common/abi.py)
        self.write_lua("manifest.lua", self.man, "godot-psp manifest (gdimport)")
        if self.assets and self.write_pak:
            n, size = pak.write(self.out)
            self.stats["pak_files"], self.stats["pak_bytes"] = n, size
        self.write_report()
        return self

    def import_3d_files(self, exts):
        """Imported 3D files (.glb/.gltf scenes, .obj meshes or scenes) -> a dump dict like m3d_export.py's
        (mesh3d.Mesh3D), read without Godot (gltf.py). Files a --m3d dump already has are skipped (the dump wins)."""
        dumped = set()
        if self.m3d_dir:
            try:
                with open(os.path.join(self.m3d_dir, "dump.json"), encoding="utf-8") as f:
                    d = json.load(f)
                dumped = set(d.get("scenes") or {}) | set(d.get("meshes") or {})
            except (OSError, ValueError):
                pass
        out = {"meshes": {}, "scenes": {}, "images": {}, "notes": {}}
        notes = out["notes"]
        m = re.match(r"^\s*\d+\.(\d+)", str(self.engine_version()))
        minor = int(m.group(1)) if m else 99

        def tex_key(p):
            r = "res://" + self.rel(p)
            return r if r in self.tex else None

        def tex_info(r):                        # material file albedo_texture -> (key, filter, repeat) of that texture
            t = self.tex.get(r)
            if t is None:
                return None, 1, True
            return r, 0 if t.filter == "nearest" else 1, bool(t.rep)

        mat_cache = {}                          # one material file serves every .glb naming that material

        def mat_file(p):
            if p not in mat_cache:
                if self.gen_dir is None:
                    self.gen_dir = tempfile.mkdtemp(prefix="gdimport-gen-")
                mat_cache[p] = gltf.material_file(p, "res://" + self.rel(p), tex_info, notes, self.gen_dir,
                                                  out["images"], self.fx.spatial)
            return mat_cache[p]

        for p in sorted(exts[".glb"] + exts[".gltf"] + exts[".obj"]):
            r = "res://" + self.rel(p)
            if r in dumped or is_lfs_pointer(p):
                continue
            cfg = self.import_cfg(p) or {}
            imp = cfg.get("remap", {}).get("importer")
            if imp in ("keep", "skip"):
                continue
            opts = cfg.get("params", {})
            try:
                if p.lower().endswith(".obj"):
                    meshes, scene = gltf.obj_import(p, r, self.g3, imp or "wavefront_obj", tex_key, notes)
                    out["meshes"].update(meshes)
                    if scene:
                        out["scenes"][r] = scene
                    continue
                if self.gen_dir is None:
                    self.gen_dir = tempfile.mkdtemp(prefix="gdimport-gen-")
                g = gltf.GltfScene(p, r, self.g3, minor, opts, self.gen_dir, tex_key, mat_file)
                out["scenes"][r] = g.build()
                out["meshes"].update(g.meshes)
                out["images"].update(g.images)
                for k, v in g.notes.items():
                    notes[k] = notes.get(k, 0) + v
            except Exception as e:                                  # noqa: BLE001
                self.rep["errors"].append({"file": self.rel(p), "msg": "3D import: %s" % (str(e)[:160],)})
        if self.uses_3d():
            self.import_builtin_meshes(exts, out, dumped, minor, tex_info, mat_file)
        if self.csg_meshes:
            self.import_csg_meshes(out, tex_info, mat_file)
        if not (out["meshes"] or out["scenes"]):
            return None
        self.stats["m3d_direct_files"] = len(out["scenes"]) + sum(1 for k in out["meshes"] if "::" not in k)
        return out

    def import_builtin_meshes(self, exts, out, dumped, minor, tex_info, mat_file):
        """Meshes built into .tscn/.tres and mesh resource files, text or binary (.res/.mesh; what the glTF importer saves
        as separate files) (PrimitiveMesh, ArrayMesh; meshres.py) -> out["meshes"] under "<res>::<id>" / "<res>" keys,
        unless the --m3d dump has them."""
        from common.cfgfile import read_sections
        from common.variant import SubRef
        notes = out["notes"]
        split = bool(self.proj.get("rendering/misc/mesh_storage/split_stream", False)) if self.g3 else False
        m = re.match(r"^\s*\d+\.(\d+)(?:\.(\d+))?", str(self.engine_version()))
        if m:                                   # (minor, patch): G3 primitive fixes landed in patch releases
            minor = (int(m.group(1)), int(m.group(2)) if m.group(2) else 99)
        n = 0
        for p in sorted(exts[".tscn"] + exts[".scn"] + exts[".tres"] + exts[".res"] + exts[".mesh"] + exts[".meshlib"]):
            if is_lfs_pointer(p):
                continue
            try:
                with open(p, "rb") as f:
                    raw = f.read()
                r = "res://" + self.rel(p)
                if raw[:4] in (b"RSRC", b"RSCC"):
                    if raw[:4] == b"RSRC" and b"Mesh\0" not in raw:      # RSCC is compressed: read it to know
                        continue
                    try:
                        secs = binres.read(raw, r)
                    except binres.BinaryScene:
                        continue
                else:
                    txt = raw.decode("utf-8", "replace")
                    if "Mesh\"" not in txt:
                        continue
                    secs = read_sections(txt)
                ext = {str(s.attrs.get("id")): str(s.attrs.get("path")) for s in secs if s.tag == "ext_resource"}
                sub = {str(s.attrs.get("id")): s for s in secs if s.tag == "sub_resource"}
                if self.gen_dir is None:
                    self.gen_dir = tempfile.mkdtemp(prefix="gdimport-gen-")

                def material(ref, secs=secs, ext=ext, sub=sub, r=r):
                    if isinstance(ref, SubRef):
                        s = sub.get(str(ref.id))
                        if s is None:
                            return None
                        return gltf.material_props(str(s.attrs.get("type") or ""), s.pdict(), secs, ext, r, tex_info,
                                                   notes, self.gen_dir, out["images"], self.fx.spatial)
                    path = ext.get(str(ref.id))
                    if not path or not path.startswith("res://"):
                        return None
                    q = self.proj.res_to_abs(path)
                    return mat_file(q) if os.path.isfile(q) else None
                for k, m in meshres.file_meshes(secs, r, self.g3, minor, material, notes, split).items():
                    if k not in dumped and k not in out["meshes"]:
                        out["meshes"][k] = m
                        n += 1
            except Exception as e:                                  # noqa: BLE001
                self.rep["errors"].append({"file": self.rel(p), "msg": "built-in mesh import: %s" % (str(e)[:160],)})
        self.stats["m3d_builtin_meshes"] = n

    def version_tuple(self):
        """engine_version() as (major, minor, patch); patch 99 when unknown (= that minor's last release)."""
        m = re.match(r"^\s*(\d+)\.(\d+)(?:\.(\d+))?", str(self.engine_version()))
        if not m:
            return (3, 6, 99) if self.g3 else (4, 99, 99)
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else 99)

    def _sections(self, res, cache):
        if res not in cache:
            q = self.proj.res_to_abs(res) if res.startswith("res://") else None
            cache[res] = None
            if q and os.path.isfile(q) and q.lower().endswith((".tscn", ".scn", ".tres")) and not is_lfs_pointer(q):
                try:
                    cache[res] = res_sections(q, res)
                except (OSError, ValueError):
                    pass
        return cache[res]

    def csg_prepass(self, exts):
        """Static CSG trees -> meshes + trimesh faces (csg.py, Godot's booleans of engine_version()): per scene the CSG
        root nodes it declares get csg_nodes[res][path] = {"key": "<res>::csg:<path>", "faces": [...] if use_collision};
        identical results share one key. Meshes wait in csg_meshes for import_3d_files (materials need its context)."""
        cache = {}
        self.csg_secs = cache
        files = []
        for p in sorted(exts[".tscn"]):
            if is_lfs_pointer(p):
                continue
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    if 'type="CSG' in f.read():
                        files.append(p)
            except OSError:
                pass
        for p in sorted(exts[".scn"]):
            if any(s.tag == "node" and str(s.attrs.get("type", "")).startswith("CSG") for s in self._sections("res://" + self.rel(p), cache) or ()):
                files.append(p)
        if not files:
            return
        ver = self.version_tuple()
        g3 = ver[0] == 3

        def mesh_cb(key):                       # CSGMesh mesh -> meshres surfaces with "matkey"
            if not isinstance(key, tuple):
                return None
            res, sid = (key[1], key[2]) if key[0] == "sub" else (key[1], None)
            secs = self._sections(res, cache)
            if secs is None:
                ctx.note("CSGMesh mesh not built-in (.tscn/.tres only): %s" % res)
                return None
            ext = {str(s.attrs.get("id")): str(s.attrs.get("path")) for s in secs if s.tag == "ext_resource"}
            if sid is None:
                s = next((x for x in secs if x.tag == "resource"), None)
                typ = str(secs[0].attrs.get("type") or "") if secs else ""
            else:
                s = next((x for x in secs if x.tag == "sub_resource" and str(x.attrs.get("id")) == sid), None)
                typ = str(s.attrs.get("type") or "") if s is not None else ""
            if s is None:
                return None
            if typ in meshres.PRIM_TYPES:
                sf = meshres.primitive(typ, s.props, g3, ver[1:])
                if sf is None:
                    return None
                sf["matkey"] = csg._refkey(res, ext, s.get("material"))
                return [sf]
            if typ != "ArrayMesh":
                return None
            raw = [v for k, v in s.props if isinstance(k, str) and k.startswith("surfaces/") and isinstance(v, GDict)] \
                if g3 else [v for v in (s.get("_surfaces") or []) if isinstance(v, GDict)]
            out = []
            for d in raw:
                sf = meshres.g3_surface(d) if g3 else meshres.g4_surface(d)
                if sf is not None:
                    sf["matkey"] = csg._refkey(res, ext, d.get("material"))
                    out.append(sf)
            return out

        ctx = csg.Ctx(ver, mesh_cb, self.csg_notes)
        load = lambda r: self._sections(r, cache)   # noqa: E731
        seen = {}
        tri = {}

        def tri_info(k):                        # material key -> triplanar params (csg.triplanar) or None
            if k not in tri:
                tri[k] = None
                s = None
                if isinstance(k, tuple) and k[0] == "ext":
                    secs = self._sections(k[1], cache)
                    s = next((x for x in secs or [] if x.tag == "resource"), None)
                elif isinstance(k, tuple) and k[0] == "sub":
                    secs = self._sections(k[1], cache)
                    s = next((x for x in secs or [] if x.tag == "sub_resource" and str(x.attrs.get("id")) == k[2]), None)
                if s is not None and s.get("uv1_triplanar"):
                    def v3(v, d):
                        return [float(x) for x in v.args[:3]] if isinstance(v, Typed) and len(v.args) >= 3 else d
                    sc, off = v3(s.get("uv1_scale"), [1.0, 1.0, 1.0]), v3(s.get("uv1_offset"), [0.0, 0.0, 0.0])
                    world = bool(s.get("flags_world_triplanar") if g3 else s.get("uv1_world_triplanar"))
                    tri[k] = (world, sc, off, sc[:2], off[:2])   # runtime re-applies uv_scale/uv_off (xy) on top
                    ctx.note("CSG triplanar UVs baked (%s)" % ("world" if world else "local"))
            return tri[k]
        for p in files:
            r = "res://" + self.rel(p)
            try:
                roots = csg.scene_roots(r, load, ctx)
            except Exception as e:                                  # noqa: BLE001
                self.rep["errors"].append({"file": self.rel(p), "msg": "CSG: %s" % (str(e)[:160],)})
                continue
            for path, (br, coll, xf, mo) in roots.items():
                surfs, faces = csg.shape_mesh(br, ver)
                # the runtime draws every surface with material_override when set: bake its triplanar params
                surfs = csg.triplanar(surfs, (lambda k, mo=mo: tri_info(mo)) if mo else tri_info, xf)
                sig = repr(surfs)
                key = seen.get(sig)
                if key is None:
                    key = "%s::csg:%s" % (r, path)
                    seen[sig] = key
                    self.csg_meshes[key] = surfs
                self.csg_nodes.setdefault(r, {})[path] = {"key": key, "faces": faces if coll else None}
        self.stats["csg_roots"] = sum(len(v) for v in self.csg_nodes.values())
        self.stats["csg_meshes"] = len(self.csg_meshes)

    def import_csg_meshes(self, out, tex_info, mat_file):
        """csg_meshes -> out["meshes"] (dump mesh dicts: unindexed triangles per material, materials resolved)."""
        mats = {}

        def material(k):
            if k not in mats:
                mats[k] = None
                if isinstance(k, tuple) and k[0] == "ext":
                    q = self.proj.res_to_abs(k[1])
                    if os.path.isfile(q):
                        mats[k] = mat_file(q)
                elif isinstance(k, tuple) and k[0] == "sub":
                    secs = self._sections(k[1], self.csg_secs)
                    s = next((x for x in secs or [] if x.tag == "sub_resource" and str(x.attrs.get("id")) == k[2]), None)
                    if s is not None:
                        if self.gen_dir is None:
                            self.gen_dir = tempfile.mkdtemp(prefix="gdimport-gen-")
                        ext = {str(x.attrs.get("id")): str(x.attrs.get("path")) for x in secs if x.tag == "ext_resource"}
                        mats[k] = gltf.material_props(str(s.attrs.get("type") or ""), s.pdict(), secs, ext, k[1], tex_info,
                                                      out["notes"], self.gen_dir, out["images"], self.fx.spatial)
            return mats[k]

        for key, surfs in self.csg_meshes.items():
            ss = [{"prim": 3, "v": v, "n": n, "uv": uv, "c": None, "i": None, "mat": material(mk)} for mk, v, n, uv in surfs]
            allv = [x for s in ss for x in s["v"]]
            out["meshes"][key] = {"aabb": meshres._aabb(allv), "surfaces": ss}
        for k, v in self.csg_notes.items():
            out["notes"][k] = out["notes"].get(k, 0) + v

    def gen_tex(self, name, im):
        """Register an image made at import (PIL) as texture res://__gen/<name>.png (same scale/budget rules as files)."""
        r = "res://__gen/%s.png" % name
        if r in self.tex:
            return r
        if self.gen_dir is None:
            self.gen_dir = tempfile.mkdtemp(prefix="gdimport-gen-")
        p = os.path.join(self.gen_dir, name + ".png")
        im.save(p, "PNG")
        t = textures.Tex(r, p)
        t.filter, t.rep = textures.import_flags({}, self.g3, self.tex_filter)
        t.w, t.h = im.size
        self.tex[r] = t
        return r

    def add_video(self, p):
        """A video file: a still picture stands in for it (video.py) -> manifest k = "video" (still, w, h, len)."""
        import hashlib
        r = "res://" + self.rel(p)
        e = {"k": "video"}
        s = video.still(p, getattr(self, "vw", 0) or 0, getattr(self, "vh", 0) or 0) if self.assets else None
        if s:
            im, w, h, dur = s
            e.update(still=self.gen_tex("video_" + hashlib.md5(r.encode()).hexdigest()[:12], im), w=w, h=h, len=round(dur, 3))
            self.report_item(r, "video is not played: a still picture stands in for it")
        else:
            self.report_item(r, "video not decoded: plays as an empty picture")
        self.res[r] = e

    def gen_snd(self, key, props):
        """An AudioStreamSample/WAV resource with inline PCM `data` (a .tres or a scene sub-resource, e.g. Vacant's
        elena_talk_1.tres) -> a .wav made at import, converted with the file sounds in do_audio as res://__gen/snd_<hash>.wav.
        IMA-ADPCM and QOA data are decoded (sndcodec.py). Returns that res path (None: no data / no assets / broken data)."""
        import hashlib
        import wave
        data = props.get("data")
        raw = data.values if isinstance(data, Packed) and isinstance(data.values, (bytes, bytearray)) else None
        if not self.assets or not raw:
            return None
        def num(k, d):
            v = props.get(k, d)
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) else (1 if v is True else d if v is not False else 0)
        fmt, rate, stereo = int(num("format", 0)), int(num("mix_rate", 44100)), bool(props.get("stereo", False))
        ch = 2 if stereo else 1
        seen = hashlib.sha1(raw + repr((fmt, rate, stereo, [num(k, 0) for k in ("loop_mode", "loop_begin", "loop_end")])).encode()).digest()
        if seen in self.gen_snd_seen:       # the same sound in another scene: decoded once
            return self.gen_snd_seen[seen]
        if fmt == 0:                        # Godot 8-bit = signed, WAV 8-bit = unsigned
            raw = bytes((b + 128) & 255 for b in raw)
        elif fmt == 2:
            raw = sndcodec.ima_adpcm(raw, stereo)
        elif fmt == 3:
            raw, ch = sndcodec.qoa(raw)
        if fmt not in (0, 1, 2, 3) or not raw:
            self.report_item(key, "AudioStreamWAV data (format %d) can't be decoded: plays silent" % fmt)
            return None
        width = 1 if fmt == 0 else 2
        frame = width * ch
        raw = bytes(raw[: len(raw) // frame * frame])
        if not raw:
            return None
        lm, lb, le = int(num("loop_mode", 0)), int(num("loop_begin", 0)), int(num("loop_end", 0))
        h = hashlib.sha1(raw + repr((fmt, rate, ch, lm != 0, lb, le)).encode()).hexdigest()[:12]   # loop cuts the file
        r = "res://__gen/snd_%s.wav" % h
        if r not in self.gen_snds:
            if self.gen_snd_dir is None:
                self.gen_snd_dir = tempfile.mkdtemp(prefix="gdimport-snd-")
            p = os.path.join(self.gen_snd_dir, "snd_%s.wav" % h)
            with wave.open(p, "wb") as w:
                w.setnchannels(ch); w.setsampwidth(width); w.setframerate(max(rate, 1)); w.writeframes(raw)
            loop = lm != 0
            cut = le if loop and le > max(lb, 0) else None
            self.gen_snds[r] = (p, loop, (float(lb) / rate if loop and lb > 0 and rate else 0.0), cut)
        self.gen_snd_seen[seen] = r
        return r

    def add_tex(self, p):
        r = "res://" + self.rel(p)
        cfg = self.import_cfg(p) or {}
        imp = cfg.get("remap", {}).get("importer", "texture")
        if imp in ("keep", "skip"):
            return
        t = textures.Tex(r, p)
        t.filter, t.rep = textures.import_flags(cfg, self.g3, self.tex_filter)
        t.fexp = self.g3 and "flags/filter" in cfg.get("params", {})
        if is_lfs_pointer(p):
            t.err = "missing asset: git-lfs pointer file"
            self.tex[r] = t
            return
        try:
            from PIL import Image
            if p.lower().endswith(".svg"):
                im = textures.load_image(p)
            else:
                im = Image.open(p)
            t.w, t.h = im.size
        except Exception as e:                                    # noqa: BLE001
            t.err = "open: %s" % (str(e)[:100],)
        if imp == "image":
            t.kind = "image"
        self.tex[r] = t

    def tex_size(self, res):
        t = self.tex.get(res)
        return (t.w, t.h) if t and not t.err else None

    def note_tex_rect(self, res, x, y, w, h, tile=False):
        """A sub-rect (source px) of texture res that the game draws on its own (tile cell, sprite frame, atlas region);
        tile: a TileSet cell (Tex.tiles)."""
        t = self.tex.get(res) if isinstance(res, str) else None
        if t is None or t.err:
            return
        if tile:
            t.tiles = True
        try:
            x, y, w, h = int(round(float(x))), int(round(float(y))), int(round(float(w))), int(round(float(h)))
        except (TypeError, ValueError):
            return
        if w > 0 and h > 0 and len(t.regions) <= textures.MAX_REGIONS:
            t.regions.add((x, y, w, h))

    def note_tex_grid(self, res, mx, my, cw, ch, sx=0, sy=0, cols=None, rows=None):
        """Every cell of a grid (margins mx,my, cell cw x ch, separation sx,sy) inside texture res."""
        t = self.tex.get(res) if isinstance(res, str) else None
        if t is None or t.err or cw <= 0 or ch <= 0:
            return
        cols = cols if cols is not None else max(0, (t.w - mx + sx) // (cw + sx))
        rows = rows if rows is not None else max(0, (t.h - my + sy) // (ch + sy))
        if cols * rows > textures.MAX_REGIONS:
            return
        for j in range(rows):
            for i in range(cols):
                self.note_tex_rect(res, mx + i * (cw + sx), my + j * (ch + sy), cw, ch)

    # ---- pixel-art scale mode
    def decide_scale_mode(self):
        """Per-game scale mode (manifest scale_mode / screen_fit, report scale): "pixel" = hard-edged art keeps its
        resolution and every texture is sampled nearest, with an integer scale or a small crop when the viewport
        allows; "smooth" = textures pre-scaled to the screen, sampled as the game asks. --scale-mode overrides auto."""
        why = []
        mode = self.scale_mode_arg if self.scale_mode_arg in ("pixel", "smooth") else None
        texs = [t for t in self.tex.values() if not t.err]
        if self.assets and texs:          # art stats (pixel mode) + colour count / 16-bit pick (budget RAM model)
            with cf.ProcessPoolExecutor(self.jobs) as ex:
                for t, st in zip(texs, ex.map(textures.stats_job, [t.src for t in texs], chunksize=4)):
                    if st is not None:
                        t.semi, t.flat, t.ncol, t.f16 = st
                        t.pal = t.ncol is not None
        area = sum(t.w * t.h for t in texs if t.semi is not None)
        hard = sum(t.w * t.h for t in texs if t.hard()) / float(area) if area else 0.0
        near_imp = sum(1 for t in texs if t.filter == "nearest")
        if mode is None:
            if self.tex_filter == "nearest":
                why.append("project default texture filter nearest")
            elif self.g3 and texs and near_imp * 2 > len(texs):
                why.append("%d/%d texture imports filter off" % (near_imp, len(texs)))
            elif self.px["nearest_nodes"] >= 2 and self.px["nearest_nodes"] > self.px["linear_nodes"]:
                why.append("%d nodes texture_filter nearest" % self.px["nearest_nodes"])
            else:
                weak = []
                if self.px.get("snap"):
                    weak.append("pixel snap")
                if self.px["mag"]:
                    weak.append("%d magnified nodes (scale/zoom >= 2)" % self.px["mag"])
                if self.stretch_mode != "disabled" and self.vw <= 640 and self.vh <= 360:
                    weak.append("low-res viewport %dx%d" % (self.vw, self.vh))
                if weak and hard >= HARD_AREA:
                    why.append("%s + %.0f%% hard-edged texture area" % (", ".join(weak), hard * 100))
            mode = "pixel" if why else "smooth"
            if not why:
                why.append("no pixel-art signal (hard-edged texture area %.0f%%)" % (hard * 100))
        else:
            why.append("--scale-mode %s" % mode)
        self.scale_mode = mode
        S0 = self.S
        fmode = self.screen_fit_arg if self.screen_fit_arg in ("fit", "integer", "crop") else None
        fmode = fmode or ("auto" if mode == "pixel" else "fit")
        # art magnified in the viewport (node scale / camera zoom >= 2): an n or 1/n screen scale can land its pixels
        # on whole screen pixels and the art keeps its resolution; art drawn 1:1 in a viewport bigger than the
        # screen is minified anyway, so it is pre-scaled like smooth art (nearest on a sc = S texture: no
        # dropped pixel rows) and the screen gets the best fit
        mag = self.px["mag"] >= MAG_MIN
        self.S, fit = fit_scale(self.vw, self.vh, fmode, frac=mag or fmode in ("integer", "crop"))
        self.man["screen_fit_mode"], self.man["screen_fit_frac"] = fmode, mag
        for t in texs:
            # G3 draws each texture with its own import filter flag (runtime canvas.c tex_lin): one that turns filtering on
            # in a nearest-default game (Project Kat's title art and busts) stays linear and smooth-art sized
            smooth = mode == "pixel" and t.fexp and t.filter == "linear"
            # hard() cannot judge a sprite of a few texels (a 6x12 player has hardly two equal neighbours): scaled to S it
            # became 2x3 blocks beside kept frames of the same animation, and keeping it costs next to nothing
            few = t.semi is not None and t.semi <= textures.HARD_SEMI and t.ncol is not None and t.ncol <= FEW_COLORS
            t.keep = (mode == "pixel" and not smooth and (t.hard() or (mag and (few or max(t.w, t.h) <= SMALL_ART)))
                      and (self.S >= 1 or mag))
            if mode == "pixel" and not smooth:
                t.filter = "nearest"           # as the runtime draws it; box resampling for the pre-scaled ones
            t.bleed = (mode != "pixel" or smooth) and t.filter == "linear"
        self.man["scale_mode"], self.man["screen_fit"] = mode, fit
        self.man["screen_scale"] = round(self.S, 6)
        self.rep["scale"] = {"mode": mode, "why": why, "fit": fit, "screen_scale": round(self.S, 6), "fit_scale": round(S0, 6),
                             "hard_area": round(hard, 3), "signals": dict(self.px),
                             "keep": sorted(t.res for t in texs if t.keep)[:200]}

    def conv_resources(self, paths, binary=False):
        """binary: Godot binary resources (.res/.theme/.stylebox/..., RSRC or compressed RSCC; binres.py), same output
        as the text form. Files of those extensions that are not binary resources (text .res, git-lfs pointers) are
        skipped quietly or reported."""
        for p in paths:
            r = "res://" + self.rel(p)
            try:
                if binary:
                    with open(p, "rb") as f:
                        raw = f.read()
                    if raw[:4] not in (b"RSRC", b"RSCC"):
                        if raw.lstrip()[:1] == b"[":              # a text resource saved under a binary extension
                            c = Conv(self, r, raw.decode("utf-8", "replace"))
                        elif is_lfs_pointer(p):
                            self.rep["errors"].append({"file": self.rel(p), "msg": "missing asset: git-lfs pointer file"})
                            continue
                        elif p.lower().endswith(".scn"):          # nothing but scenes has that ending (an empty file, say)
                            raise ValueError("not a binary scene (magic %r)" % raw[:4])
                        else:
                            continue                              # some other file that happens to use the extension
                    else:
                        c = Conv(self, r, None, secs=binres.read(raw, r))
                else:
                    txt = open(p, encoding="utf-8", errors="replace").read()
                    c = Conv(self, r, txt)
                data = c.run()
            except binres.BinaryScene as e:
                self.rep["errors"].append({"file": self.rel(p), "msg": "binary scene not converted: %s" % str(e)[:200]})
                continue
            except Exception as e:                                # noqa: BLE001 - listed in report.json
                self.rep["errors"].append({"file": self.rel(p), "msg": "%s: %s" % (type(e).__name__, str(e)[:300])})
                continue
            try:
                self.fx.compile_subs(r, data)
                (self.fx.scene if c.kind == "scene" else self.fx.resource)(r, data)
            except Exception as e:                                # noqa: BLE001 - inventory only
                self.report_item(r, "fx inventory: %s" % str(e)[:200])
            self.res_ext[r] = [e for e in data.get("ext", []) if isinstance(e, str)]
            rel = self.rel(p) + ".lua"
            if c.kind == "res" and data["main"]["type"] == "AtlasTexture":
                mp = data["main"]["p"]
                atl = mp.get("atlas")
                src = data["ext"][atl[1] - 1] if isinstance(atl, list) and atl and atl[0] == "ext" else None
                reg = mp.get("region", ["R2", 0, 0, 0, 0])
                mar = mp.get("margin", ["R2", 0, 0, 0, 0])
                self.res[r] = {"k": "atlas", "src": src, "region": reg[1:5], "margin": mar[1:5],
                               "filter_clip": bool(mp.get("filter_clip", False))}
                if src is None:
                    self.report_item(r, "AtlasTexture without an external atlas texture")
                continue
            self.write_lua(rel, data)
            if c.kind == "scene":
                self.res[r] = {"k": "scene", "f": "gd/" + rel}
                # resource deps the runtime decodes when the scene is loaded (it keeps the textures among them)
                deps = [e for e in data.get("ext", []) if isinstance(e, str)
                        and not e.lower().endswith((".gd", ".tscn", ".scn", ".cs", ".gdshader", ".shader"))]
                if deps:
                    self.res[r]["deps"] = deps
            else:
                self.res[r] = {"k": "res", "f": "gd/" + rel, "type": data["main"]["type"]}
                if data["main"]["type"] in ("AudioStreamOggVorbis", "AudioStreamMP3", "AudioStreamWAV"):
                    pass
            for nd in data.get("nodes", []):
                t = nd.get("t") or ""
                if t.startswith("AudioStreamPlayer"):
                    pr = nd["props"]
                    st = pr.get("stream")
                    if isinstance(st, list) and st and st[0] == "ext" and (pr.get("autoplay") is True):
                        self.snd_music.add(data["ext"][st[1] - 1])

    def collect_codepoints(self):
        cps = set(self.tr_cps)
        own = set(self.own_data())
        for p in self.files:
            if (p in own or p.endswith((".gd", ".tscn", ".tres", ".csv", ".json", ".txt", ".po"))) and os.path.getsize(p) < 4_000_000:
                try:
                    with open(p, "rb") as f:
                        raw = f.read()
                except OSError:
                    continue
                txt = raw.decode("utf-8", "ignore")
                if p in own and (b"\0" in raw or (len(raw) - len(txt.encode())) * 50 > len(raw)):
                    continue                             # a binary format (NUL, or over 2 % no UTF-8): chance byte pairs would bake thousands of glyphs into every font
                cps.update(ord(ch) for ch in txt if ord(ch) > 255)
        return cps

    # ---- textures
    def do_textures(self):
        texs = [t for t in self.tex.values() if not t.err]
        for res, sizes in self.tex_draw.items():      # drawn magnified (>= 2x) everywhere: no 2D pre-scale
            t = self.tex.get(res)
            if t is None or t.err or not t.w or not t.h:
                continue
            if all(s[0] >= 1.99 * t.w and s[1] >= 1.99 * t.h for s in sizes):
                t.mag = True
        self.mark_tex_refs(texs)
        self.apply_cam_zoom(texs)
        self.apply_tex_use()
        steps = []
        sets = self.tex_sets(texs)
        est = textures.plan(texs, self.S, self.budget, steps.append, sets)
        self.rep["tex_steps"] = steps[:500]
        jobs = []
        for t in texs:
            orel = tex_rel(t.res)
            jobs.append((t, self.outp(orel)))
        size_of = {}
        with cf.ProcessPoolExecutor(self.jobs) as ex:
            for t, size in ex.map(_tex_job, jobs, chunksize=4):
                if t.err:
                    self.rep["errors"].append({"file": t.res, "msg": t.err})
                    continue
                size_of[t.res] = size
                self.tex[t.res] = t
            done = [t for t in self.tex.values() if t.res in size_of]
            mem = self.resident(done, sets)
            # the model's slack (pessimistic formats): budget-cut textures get their scale back, then are written again
            again = textures.refill(done, self.S, self.budget - mem, steps.append) if self.budget > mem else []
            if again:
                self.rep["tex_steps"] = steps[:500]
                for t, size in ex.map(_tex_job, [(t, self.outp(tex_rel(t.res))) for t in again], chunksize=2):
                    if not t.err:
                        size_of[t.res] = size
                        self.tex[t.res] = t
        tex_file_bytes = sum(size_of.values())
        mem = 0
        for res in size_of:
            t = self.tex[res]
            mem += t.bytes()
            e = {"k": "tex", "f": "gd/" + tex_rel(t.res), "w": t.w, "h": t.h, "sc": round(t.sc if t.sc < 1 else 1, 6),
                 "sw": t.sw, "sh": t.sh, "filter": t.filter, "rep": t.rep}
            if t.pal:
                e["pal"] = True
            if t.kind == "image":
                e["image"] = True
            self.res[t.res] = e
        for t in self.tex.values():
            if t.err and t.res not in self.res:
                self.rep["errors"].append({"file": t.res, "msg": t.err})
        self.stats["tex_files"] = tex_file_bytes
        self.stats["tex_bytes"] = mem              # PSP texture RAM of the stored images (formats as pcore picks them)
        self.stats["tex_resident"] = self.resident([self.tex[r] for r in size_of], sets)   # largest set + reserve
        self.stats["tex_sets"] = len(sets)
        self.stats["tex_budget"] = self.budget
        self.stats["tex_est_16bit"] = est          # the budget pass's model of the resident peak (name kept for gdconvert)
        self.man["tex_resident"] = round(self.budget / 1048576.0, 3)   # gdrt's resident cap, MB (res.c)
        self.stats["tex_unref"] = sum(1 for t in texs if not t.refd)
        # the decode arena the largest stored PNG needs on the PSP (pcore_png.h: 4 B/px + two rows + 16 KB input + zlib's
        # ~40 KB; 160 KB covers rows up to 8192 px), KB: gdrt keeps it from boot on, beside the resident budget
        big = max(((t.sw or 0) * (t.sh or 0) for t in self.tex.values() if not t.err), default=0)
        self.stats["tex_decode_kb"] = (big * 4 + 160 * 1024) // 1024 if big else 0
        if big:
            self.man["tex_decode_kb"] = self.stats["tex_decode_kb"]   # gdrt keeps a decode arena that big (pcore_img_arena_keep)

    PRELOAD = re.compile(r"""\bpreload\s*\(\s*(["'])([^"'\n]+)\1\s*\)""")

    def script_preloads(self):
        """{res path of a .gd: its preload() targets} (loaded with the script, so with every scene using it)"""
        out = {}
        for p in self.files:
            if not p.endswith(".gd"):
                continue
            try:
                txt = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            r = "res://" + self.rel(p)
            d = r.rsplit("/", 1)[0]
            tg = [m.group(2) if m.group(2).startswith("res://") else posixpath.normpath(d + "/" + m.group(2)).replace("res:/", "res://", 1)
                  for m in self.PRELOAD.finditer(txt)]
            if tg:
                out[r] = tg
        return out

    def tex_sets(self, texs):
        """Resident texture sets for the budget (textures.plan): per scene, the textures loading it brings in (its
        ext_resources, recursively through sub-scenes, resources, AtlasTexture sources and the preload() targets of its
        scripts) plus those of the autoloads and the project theme (loaded for the whole run). Textures no set names
        are loaded by path at run time (load(), C#, built paths: Project Kat's busts): textures.reserve() keeps room for
        a few, the runtime unloads the least recently drawn above the cap (res.c)."""
        byres = {t.res: t for t in texs}
        closure = self.closures(byres)
        glob = set()
        for a in self.man.get("autoload", []):
            closure(a.get("path") or "", glob)
        if self.theme_res:
            closure(self.theme_res, glob)
        base = [byres[x] for x in glob if x in byres]
        sets = []
        for r, e in self.res.items():
            if e.get("k") == "scene":
                s = {x for x in closure(r, set()) if x in byres and x not in glob}
                if s:
                    sets.append(base + [byres[x] for x in s])
        return sets or [base]

    def scene_names(self):
        """Per scene, the names of everything loading it brings in (itself included)."""
        closure = self.closures(self.tex)
        return [closure(r, set()) for r, e in self.res.items() if e.get("k") == "scene"]

    def closures(self, byres):
        """closure(res, seen): seen + res and what it loads, recursively (byres: the textures, which load nothing)."""
        pre = self.script_preloads()

        def closure(r, seen):
            stack = [r]
            while stack:
                x = stack.pop()
                if x in seen:
                    continue
                seen.add(x)
                stack.extend(p for p, _ in self.tr_remaps.get(x, ()))   # drawn instead of x in some language
                if x in byres:
                    continue
                stack.extend(self.res_ext.get(x, ()))
                stack.extend(pre.get(x, ()))
                e = self.res.get(x)
                if e and e.get("k") == "atlas" and e.get("src"):
                    stack.append(e["src"])
            return seen
        return closure

    def resident(self, done, sets):
        """PSP texture RAM of the largest resident set of the written textures + the reserve (textures.reserve). By res
        path: the texture jobs return copies (self.tex is updated with them), the sets hold the planned objects."""
        now = {t.res: t for t in done}
        sets = [[now[t.res] for t in s if t.res in now] for s in sets] or [[]]
        return max(sum(t.bytes() for t in s) for s in sets) + textures.reserve(done, sets, self.budget)

    TEXT_REF_EXT = (".tscn", ".tres", ".gd", ".cs", ".json", ".cfg", ".txt", ".csv", ".res", ".scn", ".dtl", ".dch",
                    ".gdshader", ".shader", ".godot", ".xml", ".yaml", ".yml", ".ini")
    REF_NAME = re.compile(rb"[^/\\\"'\s:=]+\.(?:png|jpe?g|webp|bmp|tga|svg)\b", re.I)
    REF_DIR = re.compile(rb"res://[^\"'\s]*/(?=[\"'])", re.I)

    def mark_tex_refs(self, texs):
        """Tex.refd: the texture's file name (any case) appears in a scene, resource, script or data file, or a folder
        literal above it does ("res://assets/img/bust/" + id + "/" + mood + ".png": Project Kat's busts). False ones are
        probably unused (editor/addon art, leftovers): the budget cuts them first."""
        names = set()
        dirs = set()
        spaced = {}
        for t in texs:
            b = os.path.basename(t.res).lower()
            if t.res.startswith("res://__gen/"):
                continue
            if any(c.isspace() for c in b) or "'" in b or '"' in b:
                spaced.setdefault(b.encode("utf-8"), []).append(t)
        blobs = []
        own = set(self.own_data())
        for p in self.files:
            if p not in own and not p.lower().endswith(self.TEXT_REF_EXT):
                continue
            try:
                if os.path.getsize(p) > 8_000_000:
                    continue
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            names.update(m.rsplit(b"/", 1)[-1].lower() for m in self.REF_NAME.findall(data))
            dirs.update(m.lower() for m in self.REF_DIR.findall(data))
            if spaced:
                blobs.append(data.lower())
        for t in texs:
            if t.res.startswith("res://__gen/"):
                continue
            t.refd = os.path.basename(t.res).lower().encode("utf-8") in names
            if not t.refd and dirs:
                r = t.res.lower().encode("utf-8")
                t.refd = any(r.startswith(d) for d in dirs if len(d) > len(b"res://"))
        for b, ts in spaced.items():
            hit = any(b in d for d in blobs)
            for t in ts:
                t.refd = hit

    def import_source(self, load_path):
        """res:// path of the file Godot imported as load_path: ".../<file name>-<md5 of its res:// path>.<ext>"."""
        m = re.match(r"(.+)-([0-9a-f]{32})\.", posixpath.basename(load_path))
        if not m:
            return None
        for p in self.files:
            if os.path.basename(p) == m[1]:
                r = "res://" + self.rel(p)
                if hashlib.md5(r.encode("utf-8")).hexdigest() == m[2]:
                    return r
        return None

    def apply_cam_zoom(self, texs):
        """A scene seen through a Camera2D that magnifies (zoom 3 on a 1280x720 viewport: common for pixel art) draws its
        textures that much bigger than the screen scale: they ask for S * zoom * node scale (Tex.need), else a 16 px tile was
        stored with 6 texels and drawn over 18 px. Not for textures only Controls or lights use, and not for a picture that
        would take more than CAM_BYTES (backdrops: they stay at the screen scale; catburglar's 1280x1080 one doubled the
        stall of every colour-grade step and ran the texture memory out). The budget still cuts."""
        cams = {r: z for r, z in self.cam_zoom.items() if z > 1.01}
        if not cams or self.S >= 1:
            return
        byres = {t.res: t for t in texs}
        flat = self.flat_tex - set(self.world_tex)
        for names in self.scene_names():
            z = max((cams[r] for r in names if r in cams), default=0)
            for r in names if z else ():
                if r in byres and r not in flat:
                    t, need = byres[r], min(1.0, self.S * z * self.world_tex.get(r, 1.0))
                    w, h = t.stored(need)
                    if w * h * textures.FMT_BPP[t.pred_fmt(need)] <= CAM_BYTES:
                        t.need = max(t.need, need)

    def apply_tex_use(self):
        """--tex-use: every texture the run drew asks for its 1:1 scale min(1, sc / k_lo) (k_lo = imported texels per
        screen pixel of its largest draw; Tex.need): drawn magnified it is stored that much bigger, and the budget cuts
        drawn textures last (My Dream Boyfriend's furniture atlas, drawn ~1:1, lost 1/3 of its texels to undrawn CGs).
        Never stored smaller than the normal rule (a later scene may draw it bigger; the runtime's auto-downscale handles
        minified draws)."""
        if not self.tex_use or not os.path.exists(self.tex_use):
            return
        by_f = {}
        for t in self.tex.values():
            by_f[tex_rel(t.res)] = t
        for ln in open(self.tex_use, encoding="utf-8").read().splitlines()[1:]:
            p = ln.split("\t")
            if len(p) < 5:
                continue
            path = p[0].replace("\\", "/")
            t = next((tt for f, tt in by_f.items() if path == f or path.endswith("/" + f)), None)
            try:
                sc, klo = float(p[1]), float(p[3])
            except ValueError:
                continue
            if t is None or t.err or klo <= 0:
                continue
            t.need = max(t.need, min(1.0, sc / klo))
            self.rep.setdefault("tex_use", []).append({"tex": t.res, "k_lo": klo, "need": round(t.need, 4)})

    # ---- audio
    # files that can't name a sound: media, fonts, Godot's side files
    NO_REF_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga", ".svg", ".exr", ".hdr", ".ktx", ".dds", ".ttf", ".otf", ".woff",
                  ".woff2", ".fontdata", ".wav", ".ogg", ".mp3", ".oga", ".flac", ".ogv", ".webm", ".mp4", ".glb", ".fbx", ".obj",
                  ".import", ".uid", ".md", ".md5", ".log"}
    NATIVE_EXT = {".dll", ".so", ".dylib", ".gdextension", ".gdns", ".gdnlib"}
    RES_LIT = re.compile(rb"res://[^\"'\r\n\0%{]*", re.I)     # up to a placeholder
    EDITOR_SECT = re.compile(rb"^\[(?:file_customization|editor\w*|importer_defaults)\][^\n]*\n(?:(?!\[[a-z_0-9]+\]\s*$).*\n?)*", re.M)
    SND_BUILT = re.compile(rb"[\"'](?:[^\"'\r\n]*[%}][^\"'\r\n]*)?\.(?:wav|ogg|mp3|oga|flac)[\"']", re.I)

    def unused_sounds(self, exts):
        """The res paths of the sounds nothing in the project can name: neither the file name without its extension nor the uid
        appears in any scene, resource, script or data file, and no res:// literal is the start of its path ("res://sfx/" + name).
        Sound packs ship hundreds of these. Empty when that can't be decided: compiled code, a resource that can't be unpacked,
        scripts that take a folder from another path, or built file names ("%s.ogg") and no res://…/ literal anywhere."""
        cand = {}
        for e in audio.AUD_EXT:
            for p in exts[e]:
                stem = os.path.splitext(os.path.basename(p))[0].lower().encode("utf-8")
                uid = str((self.import_cfg(p) or {}).get("remap", {}).get("uid") or "").encode("utf-8")
                cand["res://" + self.rel(p)] = (stem, uid)
        lits, built = set(), False
        for p in self.files:
            e = os.path.splitext(p)[1].lower()
            if e in self.NATIVE_EXT:
                return []
            if not cand or e in self.NO_REF_EXT:
                continue
            try:
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                return []
            if data[:4] == b"RSCC":
                try:
                    data = binres.uncompress(data)
                except Exception:                     # noqa: BLE001 - unknown compression: can't tell
                    return []
            if os.path.basename(p) == "project.godot":  # folder colours, plugin and editor settings name folders, not use
                data = self.EDITOR_SECT.sub(b"", data)
            if b"get_base_dir" in data:
                return []
            low = data.lower()
            lits.update(m.lower() for m in self.RES_LIT.findall(low))
            built = built or any(b"res://" not in ln and self.SND_BUILT.search(ln) for ln in low.split(b"\n"))
            cand = {r: (s, u) for r, (s, u) in cand.items() if s not in low and not (u and u in data)}
        if built and not any(x.endswith(b"/") for x in lits):
            return []
        paths = {r: r.lower().encode("utf-8") for r in cand}
        return sorted(r for r, b in paths.items() if not any(b.startswith(x) for x in lits))

    def do_audio(self, exts):
        jobs, meta, music_data, top_rate = [], {}, {}, {}
        unused = set(self.unused_sounds(exts))
        if unused:
            self.rep["dropped"]["sound nothing refers to"] = len(unused)
            self.rep["unused_sounds"] = sorted(unused)
        for e in audio.AUD_EXT:
            for p in exts[e]:
                r = "res://" + self.rel(p)
                if r in unused:
                    continue
                cfg = self.import_cfg(p) or {}
                if cfg.get("remap", {}).get("importer") in ("keep", "skip"):
                    continue
                if is_lfs_pointer(p):
                    self.rep["errors"].append({"file": r, "msg": "missing asset: git-lfs pointer file"})
                    continue
                dur, ch, rate = audio.probe(p)
                loop, loff, cut = audio.loop_info(cfg, e, self.g3, rate)
                full = dur
                if cut and rate and dur:
                    dur = min(dur, cut / float(rate))
                music = (dur or 0) > audio.LONG_S or r in self.snd_music      # short loops keep a .pcm (G3 oggs loop by default)
                ob = self.outp(r[6:])
                jobs.append((p, ob, music, ch, cut))
                meta[ob] = (r, dur, loop, loff, music, full, rate)
                pr = cfg.get("params", {})
                hz = pr.get("force/max_rate_hz")
                if e == ".wav" and pr.get("force/max_rate") and isinstance(hz, (int, float)) and hz > 0:   # Godot resampled it down to this
                    top_rate[ob] = hz
                if pr.get("bpm"):                          # 4.x ogg / mp3: where an AudioStreamInteractive may change clips
                    music_data[r] = {"bpm": float(pr["bpm"]), "beats": int(pr.get("beat_count") or 0), "bar": int(pr.get("bar_beats") or 4)}
        for r, (p, loop, loff, cut) in sorted(self.gen_snds.items()):   # inline PCM (gen_snd): same path as a .wav file
            dur, ch, rate = audio.probe(p)
            full = dur
            if cut and rate and dur:
                dur = min(dur, cut / float(rate))
            ob = self.outp(r[6:])
            jobs.append((p, ob, (dur or 0) > audio.LONG_S, ch, cut))
            meta[ob] = (r, dur, loop, loff, (dur or 0) > audio.LONG_S, full, rate)
        total = 0
        pcm_sizes, dropped = {}, []
        fx = {j[1]: j for j in jobs if not j[2]}
        with cf.ThreadPoolExecutor(self.jobs) as ex:
            stereo = dict(zip(fx, ex.map(lambda j: (j[3] or 2) > 1 and audio.channels_differ(j[0]), fx.values())))
            info = {ob: (meta[ob][1] or 0, min(meta[ob][6] or 0, top_rate.get(ob, audio.HI_RATE)), st) for ob, st in stereo.items()}
            plan = audio.plan_pcm(info, audio.sfx_rate())
            for ob, mp3, pcm, n_mp3, n_pcm, err in ex.map(_snd_job, [j + (stereo.get(j[1]), plan.get(j[1], 0)) for j in jobs]):
                r, dur, loop, loff, music, full, rate = meta[ob]   # rate: this file's (not the last probed one)
                if err:
                    self.rep["errors"].append({"file": r, "msg": "audio: " + err})
                    continue
                total += n_mp3
                f = os.path.relpath(mp3, self.out).replace(os.sep, "/")
                self.res[r] = {"k": "snd", "f": f, "pcm": bool(pcm), "stream": music, "len": round(dur or 0, 3),
                               "loop": loop, "loop_offset": loff, "rate": rate}
                if music_data.get(r):
                    self.res[r].update(music_data[r])
                if full and dur and full - dur > 0.0005:   # a WAV cut at loop_end: get_length() is still the whole file
                    self.res[r]["flen"] = round(full, 3)
                if pcm:
                    pcm_sizes[r] = n_pcm
                elif not music and not plan[ob]:
                    dropped.append(r)
                    self.report_item(r, "pcm sidecar dropped (over the %d MB .pcm cap): decodes from the mp3"
                                     % (audio.PCM_CAP // (1024 * 1024)))
        if self.gen_snd_dir:
            shutil.rmtree(self.gen_snd_dir, ignore_errors=True)
            self.gen_snd_dir = None
        kept = sum(pcm_sizes.values())
        self.stats["snd_bytes"] = total
        self.stats["snd_pcm_bytes"] = kept
        self.stats["snd_pcm_files"] = len(pcm_sizes)
        # low_rate: effects that lost treble to the memory rule (their source has more than 22050 Hz)
        self.rep["pcm"] = {"bytes": kept, "cap": audio.PCM_CAP, "files": len(pcm_sizes), "dropped": sorted(dropped),
                           "dropped_bytes": sum(int(info[ob][0] * audio.PCM_RATE) * (4 if info[ob][2] else 2) for ob in info if not plan[ob]),
                           "low_rate": sorted(meta[ob][0] for ob in info if 0 < plan[ob] < audio.source_rate(info[ob][1]))}

    # ---- translations
    def translation_remaps(self):
        """internationalization/locale/translation_remaps {"res://a.png": ["res://a-de.png:de", ...]} ->
        {source: [[path, locale], ...]} (Godot splits at the last ':'; 4.4+ writes uid:// paths)."""
        v = self.proj.get_any("internationalization/locale/translation_remaps", "locale/translation_remaps", default=None)
        out = {}
        for src, lst in (v.items() if isinstance(v, dict) else v if isinstance(v, list) else ()):   # GDict: list of pairs
            lst = getattr(lst, "values", lst)
            rows = []
            for s in lst if isinstance(lst, (list, tuple)) else ():
                path, sep, loc = str(s).rpartition(":")
                if sep:
                    rows.append([self.uids.get(path, path), loc.strip()])
            if rows:
                out[self.uids.get(str(src), str(src))] = rows
        return out

    def do_translations(self):
        """CSV/.po translations -> gd/*.translation.lua tables + manifest.i18n (see i18n.py)."""
        P = self.proj

        def strs(v):
            v = getattr(v, "values", v)
            return [str(x) for x in v] if isinstance(v, (list, tuple)) else []
        listed = strs(P.get_any("internationalization/locale/translations", "locale/translations", default=[]))
        csvs = {}
        for p in self.files:
            low = p.lower()
            if low.endswith(".csv") and (self.import_cfg(p) or {}).get("remap", {}).get("importer") == "csv_translation":
                csvs["res://" + self.rel(p)] = p
        for t in listed:                     # listed .translation without a committed .import: find its CSV
            if t.endswith(".translation"):
                base = t[:-len(".translation")].rsplit(".", 1)[0] + ".csv"
                p = self.proj.res_to_abs(base)
                if not os.path.isfile(p):    # GDRE leaves a source it rebuilt from the .translation files under .assets/
                    p = os.path.join(self.root, ".assets", *base[len("res://"):].split("/"))
                if base not in csvs and os.path.isfile(p):
                    csvs[base] = p
        n_msgs, done = 0, []

        def count(t):
            return len(t["msgs"]) + len(t.get("plural", {})) + sum(len(x) for x in t.get("ctx", {}).values())

        def compiled(res):
            p = self.proj.res_to_abs(res)
            try:
                with open(p, "rb") as f:
                    t = opttrans.read(f.read())
                self.tr_cps |= {ord(c) for _f, m in t[2].values() for x in m.values() for c in x if ord(c) > 255}
                return t
            except (OSError, ValueError, IndexError, TypeError):  # not there, or not an OptimizedTranslation
                return None

        def table(loc, t):
            data = {"v": 1, "locale": loc}
            data.update(t)
            if not self.g3 and data.get("plural") and not data.get("plural_forms"):
                rule = i18n.plural_rule(loc)
                if rule:
                    data["plural_forms"] = rule
            return data
        mn = str(self.proj.minor or "")                   # "4.6" from config/features (G4), None for G3
        ver = (3 if self.g3 else 4, int(mn.split(".")[1]) if mn.count(".") == 1 and mn.split(".")[1].isdigit() else 0)
        for r, p in sorted(csvs.items()):
            params = (self.import_cfg(self.proj.res_to_abs(r)) or {}).get("params", {})
            try:
                tables, skipped = i18n.read_csv(p, i18n.DELIMS.get(params.get("delimiter", 0), ","), ver, params)
            except Exception as e:                                # noqa: BLE001
                self.rep["errors"].append({"file": r, "msg": "translation csv: %s" % str(e)[:200]})
                continue
            if skipped:
                self.report_item(r, "translation columns skipped: %s" % ", ".join(repr(s) for s in skipped))
            # G4 csv -> OptimizedTranslation (compress, 4.6: only without context/plural) or a 4.0-4.5 Translation:
            # both answer get_plural_message with get_message (single=true)
            used = any(t.get("ctx") or t.get("plural") for t in tables.values())
            single = not self.g3 and (ver[1] < 6 or (params.get("compress", 1) not in (0, False, "0") and not used))
            for loc, tr_res in i18n.csv_targets(r, list(tables)).items():
                rel = tr_res[6:] + ".lua"
                gone = [k for k in tables[loc]["msgs"] if k.startswith(opttrans.MISSING)]
                h = compiled(tr_res) if gone else None
                if h:                                             # keys lost in an export: looked up by hash
                    for k in gone:
                        del tables[loc]["msgs"][k]
                    h = opttrans.without(h, tables[loc]["msgs"])
                    if h:
                        tables[loc]["hashed"] = h
                data = table(loc, tables[loc])
                if single:
                    data["single"] = True
                self.write_lua(rel, data)
                self.res[tr_res] = {"k": "translation", "f": "gd/" + rel, "locale": loc}
                n_msgs += count(tables[loc])
                done.append(tr_res)
        for p in self.files:
            if p.lower().endswith(".po"):
                r = "res://" + self.rel(p)
                try:
                    loc, pf, msgs, ctx, plural = i18n.read_po(p)
                except Exception as e:                            # noqa: BLE001
                    self.rep["errors"].append({"file": r, "msg": "translation po: %s" % str(e)[:200]})
                    continue
                t = {"msgs": msgs}
                if ctx:
                    t["ctx"] = ctx
                if plural:
                    t["plural"] = plural
                if pf:
                    t["plural_forms"] = pf
                rel = r[6:] + ".lua"
                self.write_lua(rel, table(loc, t))
                self.res[r] = {"k": "translation", "f": "gd/" + rel, "locale": loc}
                if "po" in self.script_words():                   # a script reads the text itself (FileAccess)
                    shutil.copyfile(p, self.outp(r[6:]))
                    self.res[r]["raw"] = "gd/" + r[6:]
                n_msgs += count(t)
                done.append(r)
        for t in listed:                                          # only the compiled file is there: every message by hash
            h = compiled(t) if t not in self.res and t.endswith(".translation") else None
            if h:
                self.write_lua(t[6:] + ".lua", table(h[0], {"msgs": {}, "hashed": opttrans.without(h, ()), "single": True}))
                self.res[t] = {"k": "translation", "f": "gd/" + t[6:] + ".lua", "locale": h[0]}
                n_msgs += sum(len(m) for _f, m in h[2].values())
                done.append(t)
        for t in listed:
            if t not in self.res:
                self.report_item("translations", "listed translation %s not converted (missing source)" % t)
        if listed or done:
            fb = P.get_any("internationalization/locale/fallback", "locale/fallback", default="en")
            test = P.get_any("internationalization/locale/test", "locale/test", default="")
            self.man["i18n"] = {"translations": [t for t in listed if t in self.res],   # only these load at startup
                                "fallback": str(fb), "test": str(test)}
        if self.tr_remaps:
            i = self.man.setdefault("i18n", {"translations": [], "fallback": "en", "test": str(
                P.get_any("internationalization/locale/test", "locale/test", default=""))})
            i["remaps"] = self.tr_remaps
            for src, rows in self.tr_remaps.items():
                for path, loc in rows:
                    if path not in self.res and not os.path.isfile(os.path.join(self.root, path[6:])):   # textures come later
                        self.report_item(src, "translation remap %s (%s) not converted" % (path, loc))
        self.stats["translations"] = len(done)
        self.stats["translation_msgs"] = n_msgs

    # ---- fonts
    def do_fonts(self, exts):
        fonts_files = {}
        for e in FONT_EXT:
            for p in exts[e]:
                fonts_files["res://" + self.rel(p)] = p
        P = self.proj
        custom = P.get("gui/theme/custom_font")
        # Default theme font, checked against Godot itself (tests/importer/font_ref; ARCH §6): G4 = Open Sans SemiBold
        # 16 px (= data/default.ttf); G3 = the engine's built-in BitmapFont (lodpi: height 14, ascent 11; hidpi when
        # gui/theme/use_hidpi: 25/19), drawn as is. Its size key is the font height.
        g3_variant = "hidpi" if P.get("gui/theme/use_hidpi") is True else "lodpi"
        g4_default = 16
        g3_default = 25 if g3_variant == "hidpi" else 14
        dsize = g3_default if self.g3 else g4_default
        default_src = "default"
        if isinstance(custom, str) and custom:
            default_src = custom
        # size of the default font itself: G3 draws a custom_font DynamicFont at its own size (16 when the .tres omits
        # it), not at the built-in BitmapFont's height (Eptwalabha_ld46 regular.tres size 12 was laid out at 14)
        def_size = dsize
        if self.g3 and default_src.endswith((".tres", ".res")):
            fsrc, tsize = self.font_from_tres(default_src, fonts_files)
            if fsrc and not fsrc.lower().endswith(".fnt"):
                def_size = int(round(tsize)) if isinstance(tsize, (int, float)) and tsize > 0 else 16
        zoom_k = self.decide_zoom(def_size)
        zoom_done = {}   # (font id, px, outline px) -> zoom glyph file, or None (failed)
        uses = collections.defaultdict(set)
        for font, size, outline in self.font_uses:
            if font == "default":
                font = default_src
            if size is None:
                size = def_size if font == default_src else dsize
            uses[font].add((size, outline))
            if outline:
                uses[font].add((size, 0))             # the fill pass of an outlined text
        uses[default_src].add((def_size, 0))
        # G4: a size override with no font of its own draws with whatever font the node's theme gives it (e.g. a Label
        # with theme_override_font_sizes/font_size = 46 under a Theme whose Label/fonts/font is a TTF): bake that size
        # for every theme font too, else the runtime falls back to the nearest baked size (Saturn91 title 32 px for 46)
        if not self.g3:
            for tf in self.theme_fonts:
                for size, outline in self.override_sizes:
                    uses[tf].add((size, outline))
                    if outline:
                        uses[tf].add((size, 0))
            # the other way round: a font override without a size is drawn at the size a Theme gives the node's type
            for font, ty in self.themed_fonts:
                font = default_src if font == "default" else font
                for size in self.type_sizes.get(ty) or self.type_sizes.get("") or ():
                    uses[font].add((size, 0))
        # a font file referenced only from a script (load/preload) or as some resource's ext_resource (a FontFile's
        # fallbacks) still has to load: bake the default size, the runtime falls back to the nearest baked size
        refd = set(self.script_res_refs())
        for paths in self.refs_by_type.values():
            refd |= paths
        for f in fonts_files:
            if f in refd and f not in uses:
                uses[f].add((dsize, 0))
        for f, sizes in self.text_res_font_refs().items():
            if f in fonts_files and (f not in uses or uses[f] <= {(dsize, 0)}):   # no real use seen (or only the load() default)
                uses[f] |= {(s, 0) for s in sizes | {dsize}}
        if not self.g3:                                 # sizes only a script sets, for the fonts a script may set them on
            theme_fonts = {default_src if f == "default" else f for f in self.theme_fonts}
            for size in self.script_font_sizes():
                for f in list(uses):
                    if f == default_src or f in theme_fonts or f in refd or uses[f] == {(dsize, 0)}:
                        uses[f].add((size, 0))
        if not self.g3 and not self.font3d and self.script_mentions("Label3D.new"):
            self.font3d.add(("default", 32, 12))
        uses3d = collections.defaultdict(set)
        for f, size, outline in self.font3d:
            f = default_src if f == "default" else f
            uses3d[f] |= {(size, 0), (size, outline)}
            if f not in uses:
                uses[f].add((dsize, 0))
        cps = fonts.glyph_set(self.extra_glyphs)
        fdir = os.path.join(self.out, "gd", "fonts")
        os.makedirs(fdir, exist_ok=True)
        total = 0
        ids = {}
        for font in sorted(uses):
            src = None
            tres_size = None
            if font == "default":
                src = ("g3:" + g3_variant) if self.g3 else self.default_font
            elif font.endswith(".tres") or font.endswith(".res"):
                src, tres_size = self.font_from_tres(font, fonts_files)
            else:
                src = fonts_files.get(font)
            img_opts = None if src else self.image_font_opts(font)
            if img_opts is not None:
                src = self.proj.res_to_abs(font)
            if not src or not src.startswith("g3:") and (not os.path.isfile(src) or is_lfs_pointer(src)):
                self.report_item("fonts", "font %s not found, default used" % font)
                src = self.default_font
            base = re.sub(r"[^A-Za-z0-9_]", "_", os.path.splitext(os.path.basename(font))[0])[:40] or "font"
            fid = base
            n = 2
            while fid in ids.values():
                fid = "%s%d" % (base, n)
                n += 1
            ids[font] = fid
            entry = {"k": "font", "sizes": {}}
            sizes = sorted(uses[font])
            if tres_size:
                sizes = sorted(set(sizes) | {(tres_size, 0)})
            is_fnt = src.lower().endswith(".fnt")
            g3bm = src.startswith("g3:")
            img_scale = None
            px_first = {}   # (px, outline) -> (size, page files) of this font's first TTF bake at that px
            # Godot 4: characters the font has no glyph for come from a system font, unless its import settings say no
            sysfb = None if self.g3 or src == self.default_font or self.no_system_fallback(src) else DEFAULT_FONT
            if img_opts is not None and src != self.default_font:
                # one RGBA page for every size; 4.2+ scale fixed-size fonts (import scaling_mode: 0 off, 1 integer,
                # 2 fractional, default 2), 4.0/4.1 draw them at their native size
                img_meta, img_pages, fixed = fonts.imagefont(src, img_opts, fdir, "%s_img" % fid)
                total += sum(os.path.getsize(os.path.join(fdir, x)) for x in img_pages)
                mode = int(img_opts.get("scaling_mode", 2)) if self.engine_minor() >= 2 else 0
                img_scale = lambda s: (1.0 if mode == 0 or fixed <= 0 else
                                       max(1.0, float(int(s / fixed))) if mode == 1 else s / float(fixed))
            for size, outline in sizes:
                px = max(int(round(size * self.S)), self.min_font_px)
                if g3bm and round(g3_default * self.S) >= self.min_font_px:
                    px, outline = "bm", 0               # exact G3 bitmap, one bake serves every size
                elif is_fnt:                            # bitmap font: one native-size bake serves every size
                    px, outline = "bm", 0
                if img_scale is not None:
                    k = img_scale(size)
                    name = "%s_img%s" % (fid, "" if k == 1.0 else "_%d" % size)
                    meta = dict(img_meta, px=fixed, sc=round(1.0 / k, 6), pages=["gd/fonts/" + x for x in img_pages],
                                origin="baseline")
                    if not self.g3:
                        meta["ceil"] = 1
                    lua_rel = "fonts/%s.lua" % name
                    self.write_lua(lua_rel, meta)
                    entry["sizes"][size if not outline else "%do%d" % (size, outline)] = "gd/" + lua_rel
                    continue
                name = "%s_%s" % (fid, px) + ("o%d" % outline if outline else "")
                ttf = not g3bm and not is_fnt and px != "bm"
                share = px_first.get((px, outline)) if ttf else None
                if share and share[0] != size:
                    # another logical size already baked at this px (min_font_px clamp, rounding): own metrics + sc
                    # (layout follows the logical size), same atlas pages (tex_load shares them by path)
                    name += "_s%d" % size
                if any(os.path.exists(self.proj.res_to_abs("res://fonts/%s%s" % (name, x))) for x in (".lua", ".png", "_p0.png")):
                    name += "_gdb"                      # a project file already uses that name under res://fonts/
                lua_rel = "fonts/%s.lua" % name
                if not os.path.exists(os.path.join(fdir, name + ".lua")):
                    try:
                        if g3bm and px == "bm":
                            meta, pages, bpx = fonts.g3_default(g3_variant, fdir, name)
                            meta["px"], meta["sc"] = bpx, 1.0
                        elif g3bm:                      # too small on screen: Open Sans at the legibility floor,
                            # (a --default-font TTF/OTF if given; the G3 default .fnt is a bitmap PIL cannot rasterise)
                            standin = DEFAULT_FONT if self.default_font.lower().endswith(".fnt") else self.default_font
                            meta, pages = fonts.bake(standin, px, 0, cps, os.path.join(fdir, name))
                            fonts.g3_metrics(meta, g3_variant, px / float(g3_default))   # with G3's line metrics
                            meta["px"], meta["sc"] = px, round(px / float(g3_default), 6)  # and advances
                            self.report_item("fonts", "G3 default bitmap font is %.1f px on screen: Open Sans %d px "
                                             "stand-in with the G3 metrics" % (g3_default * self.S, px))
                        elif src.lower().endswith(".fnt"):
                            meta, pages, bpx = fonts.bmfont(src, fdir, name)
                            meta["px"], meta["sc"] = bpx, 1.0
                        else:
                            sc = round(px / float(size), 6)
                            opx = max(1, int(round(outline * px / size))) if outline else 0
                            if share and share[0] != size:
                                tmpd = tempfile.mkdtemp(prefix="gdfont")
                                try:
                                    meta, tpages = fonts.bake(src, px, opx, cps, os.path.join(tmpd, name), size=size, sc=sc, int_adv=self.g3, fallback=sysfb)
                                finally:
                                    shutil.rmtree(tmpd, ignore_errors=True)
                                pages = list(share[1])
                                if len(tpages) != len(pages) or opx != share[2]:   # packing differs (outline px): own pages
                                    meta, pages = fonts.bake(src, px, opx, cps, os.path.join(fdir, name), size=size, sc=sc, int_adv=self.g3, fallback=sysfb)
                            else:
                                meta, pages = fonts.bake(src, px, opx, cps, os.path.join(fdir, name), size=size, sc=sc, int_adv=self.g3, fallback=sysfb)
                                px_first.setdefault((px, outline), (size, list(pages), opx))
                            meta["px"], meta["sc"] = px, sc
                            if not self.g3:
                                meta["ceil"] = 1        # G4 TextServer: shaped text size is ceil()ed
                    except Exception as e:                        # noqa: BLE001
                        self.rep["errors"].append({"file": font, "msg": "font bake %d: %s" % (size, str(e)[:200])})
                        continue
                    meta["pages"] = ["gd/fonts/" + x for x in pages]
                    meta.setdefault("kern", {})
                    meta["origin"] = "baseline"
                    if outline:
                        meta["outline"] = outline
                    zpx = zoom.font_px(size, self.S, zoom_k) if zoom_k and px != "bm" else None
                    if zpx:                             # bigger glyphs for the zoomed picture (runtime/c/zoom.c); loaded when first drawn
                        zo = max(1, int(round(outline * zpx / size))) if outline else 0
                        zk = (fid, zpx, zo)
                        if zk not in zoom_done:
                            zname = "%s_z%s" % (fid, zpx) + ("o%d" % zo if zo else "")
                            zoom_done[zk] = None
                            try:
                                zm, zp = fonts.bake(standin if g3bm else src, zpx, zo, cps, os.path.join(fdir, zname))
                                zm.update(px=zpx, sc=1.0, pages=["gd/fonts/" + x for x in zp], origin="baseline")
                                self.write_lua("fonts/%s.lua" % zname, zm)
                                zoom_done[zk] = "gd/fonts/%s.lua" % zname
                                total += sum(os.path.getsize(os.path.join(fdir, x)) for x in zp)
                            except Exception as e:                # noqa: BLE001 (drawn from the normal glyphs then)
                                self.report_item("fonts", "zoom glyphs %s %d px: %s" % (font, zpx, str(e)[:120]))
                        if zoom_done[zk]:
                            meta["zoom"], meta["zsc"] = zoom_done[zk], round(zpx / float(g3_default if g3bm else size), 6)
                    self.write_lua(lua_rel, meta)
                    for x in pages:
                        if not (share and share[0] != size and x in share[1]):   # shared pages counted once
                            total += os.path.getsize(os.path.join(fdir, x))
                key = size if not outline else "%do%d" % (size, outline)
                entry["sizes"][key] = "gd/" + lua_rel
            for size, outline in sorted(uses3d.get(font, ())):   # Label3D glyphs (TTF/OTF only, others use the 2D bake)
                if g3bm or is_fnt or img_scale is not None or size <= 0:
                    continue
                px = min(size, FONT3D_PX)                        # full size up to FONT3D_PX: how large it shows depends on the camera
                name = "%s_3d%d%s" % (fid, size, "o%d" % outline if outline else "")
                opx = max(1, int(round(outline * px / size / 4.0))) if outline else 0   # FT_Stroker radius = outline_size / 4
                try:
                    meta, pages = fonts.bake(src, px, opx, cps, os.path.join(fdir, name), size=size, sc=round(px / float(size), 6), int_adv=False)
                except Exception as e:                           # noqa: BLE001
                    self.rep["errors"].append({"file": font, "msg": "3D font bake %d: %s" % (size, str(e)[:200])})
                    continue
                meta.update(px=px, sc=round(px / float(size), 6), ceil=1, pages=["gd/fonts/" + x for x in pages], origin="baseline")
                meta.setdefault("kern", {})
                self.write_lua("fonts/%s.lua" % name, meta)
                total += sum(os.path.getsize(os.path.join(fdir, x)) for x in pages)
                entry["sizes"]["3d%d" % size + ("o%d" % outline if outline else "")] = "gd/fonts/%s.lua" % name
            if font == default_src:
                self.man["fonts"] = {"default": {"file": entry["sizes"].get(def_size), "size": def_size, "sizes": entry["sizes"]}}
            if font != "default":
                self.res[font] = entry
        self.stats["font_bytes"] = total
        if zoom_k:
            self.rep["zoom"]["glyph_files"] = sorted(x for x in zoom_done.values() if x)

    def script_texts(self):
        texts = []
        for p in self.files:
            if p.lower().endswith((".gd", ".cs")):
                try:
                    texts.append(open(p, encoding="utf-8", errors="replace").read())
                except OSError:
                    pass
        return texts

    def start_event(self):
        """a scene or resource holds an event of the joypad's Start (a Button's shortcut)"""
        num = 11 if self.g3 else 6
        for p in self.files:
            if p.lower().endswith((".tscn", ".tres")):
                try:
                    t = open(p, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if re.search(r'type="InputEventJoypadButton"[^\[]*?\bbutton_index\s*=\s*%d\b' % num, t):
                    return True
        return False

    def decide_zoom(self, def_size):
        """manifest "zoom" (zoom.py, sizes: textsize.py); -> the factor or None."""
        texts = self.script_texts()
        run = [a["path"] for a in self.man["autoload"]] + [self.man["main_scene"]]
        skip = {"res://" + self.rel(p) for p in mouseui.editor_only(self.files, self.root, run, self.uids)}
        counts = self.text.sizes(def_size, skip, texts)
        z = zoom.decide(counts, self.S, self.man["psp_map"], zoom.joy_reads(texts, self.g3))
        self.rep["zoom"] = dict(z, sizes={str(k): v for k, v in sorted(counts.items())},
                                scenes=[s for s, _ in self.text.where[z["size"]].most_common(5)] if z["size"] else [])

        if z["button"]:
            self.man["zoom"] = {"button": z["button"], "factor": z["factor"]}
        return z["factor"]

    def engine_minor(self):
        """Minor of the targeted 4.x release (engine_version), 99 when unknown, 0 for 3.x."""
        if self.g3:
            return 0
        m = re.match(r"^\s*4\.(\d+)", str(self.engine_version()))
        return int(m.group(1)) if m else 99

    @staticmethod
    def no_system_fallback(src):
        try:
            with open(src + ".import", encoding="utf-8", errors="replace") as fh:
                return re.search(r"^allow_system_fallback=false", fh.read(), re.M) is not None
        except OSError:
            return False

    def image_font_opts(self, res):
        """res:// image imported as a font (.import importer="font_data_image") -> its [params] (plain values), else None."""
        if not isinstance(res, str) or not res.startswith("res://"):
            return None
        p = self.proj.res_to_abs(res)
        cfg = self.import_cfg(p) if p and os.path.isfile(p) else None
        if not cfg or (cfg.get("remap") or {}).get("importer") != "font_data_image":
            return None
        out = {}
        for k, v in (cfg.get("params") or {}).items():
            out[k] = list(v.values) if isinstance(v, Packed) else (list(v.args) if isinstance(v, Typed) else v)
        return out

    def engine_version(self):
        """Godot release the game targets (manifest.engine): --engine, else G4 the config/features minor, G3 the
        release current at the project's last git commit (same rule as ref/run.py g3_for_date), else 3.6."""
        if self.engine:
            return str(self.engine)
        if not self.g3:
            return str(self.proj.minor)
        try:
            from ref.run import G3_RELEASES, g3_for_date, git_date
            d = git_date(self.root)
            if d:
                return g3_for_date(d, [v for v, _ in G3_RELEASES]) or "3.6"
        except Exception:                                         # noqa: BLE001 - ref/ missing or no git
            pass
        return "3.6"

    def font_from_tres(self, res, fonts_files):
        """G3 DynamicFont / G4 FontFile|FontVariation .tres -> (font file path, size)."""
        p = self.proj.res_to_abs(res)
        try:
            secs = res_sections(p, res)
        except Exception:                                         # noqa: BLE001
            return None, None
        ext = {}
        for s in secs:
            if s.tag == "ext_resource":
                ext[s.attrs.get("id")] = s.attrs.get("path")
        for s in secs:
            if s.tag == "resource":
                d = dict(s.props)
                ref = d.get("font_data") or d.get("base_font")
                size = d.get("size")
                if isinstance(ref, ExtRef) and ext.get(ref.id):
                    return fonts_files.get(ext[ref.id]) or self.proj.res_to_abs(ext[ref.id]), size
                if d.get("data") is not None:
                    return None, size
        return None, None

    # ---- data files
    def do_shaders(self):
        """Shader files (.gdshader/.shader, includes): loadable as Shader/ShaderInclude resources (load(), preload(),
        a ShaderMaterial's ext_resource), code kept as text. The runtime does not execute them (fx inventory)."""
        n = 0
        for p in self.files:
            low = p.lower()
            if not low.endswith(fx.SHADER_EXT + (".gdshaderinc",)) or is_lfs_pointer(p):
                continue
            r = "res://" + self.rel(p)
            if r in self.res or os.path.getsize(p) > 1024 * 1024:
                continue
            shutil.copyfile(p, self.outp(self.rel(p)))
            self.res[r] = {"k": "shader", "f": "gd/" + self.rel(p),
                           "type": "ShaderInclude" if low.endswith(".gdshaderinc") else "Shader"}
            i = self.fx.file_program(r)
            if i:
                self.res[r]["fx"] = i
            elif low.endswith(fx.SHADER_EXT):
                with open(p, encoding="utf-8", errors="replace") as f:
                    i = self.fx.spatial_id(f.read(), r)
                if i:
                    self.res[r]["sh3"] = i
            n += 1
        self.stats["shader_files"] = n

    def res_loaders(self):
        """[(res path, {ext})] of the project's global ResourceFormatLoader scripts (class_name + extends
        ResourceFormatLoader: Godot registers them at startup), extensions from _get_recognized_extensions' string
        literals (Dialogic .dtl/.dch). Cached."""
        if getattr(self, "_res_loaders", None) is None:
            out = []
            for p in self.files:
                if not p.endswith(".gd"):
                    continue
                try:
                    src = open(p, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if not re.search(r"^\s*extends\s+ResourceFormatLoader\b", src, re.M) or not re.search(r"^\s*class_name\s+\w+", src, re.M):
                    continue
                m = re.search(r"^func\s+_get_recognized_extensions\b.*?:\s*$(.*?)(?=^\S)", src + "\n#", re.M | re.S)
                ex = {x.lower().lstrip(".") for x in re.findall(r"""["']([A-Za-z0-9_.]+)["']""", m.group(1))} if m else set()
                ex -= {"res", "tres", "tscn", "scn", "gd", "png", "ogg", "wav"}   # handled natively
                if ex:
                    out.append(("res://" + self.rel(p), ex))
            self._res_loaders = out
        return self._res_loaders

    # no game reads these at runtime: code, engine files (converted or not), sources of art and models, archives, tools
    NOT_DATA_EXT = {"", ".gd", ".gdc", ".gde", ".cs", ".csproj", ".sln", ".pdb", ".exe", ".lib", ".a", ".jar", ".aar", ".apk", ".java", ".kt", ".gradle",
                    ".c", ".cc", ".cpp", ".h", ".hpp", ".o", ".py", ".pyc", ".sh", ".bat", ".ps1", ".js", ".html", ".css", ".pck", ".tpz",
                    ".tscn", ".scn", ".tres", ".res", ".godot", ".remap", ".translation", ".gdshader", ".shader", ".gdshaderinc",
                    ".ctex", ".ctexarray", ".ctex3d", ".stex", ".image", ".sample", ".oggvorbisstr", ".oggstr", ".mp3str", ".mesh", ".material", ".multimesh",
                    ".gltf", ".mtl", ".dae", ".blend", ".blend1", ".blend2", ".fnt", ".pfb", ".pfm", ".ico", ".icns", ".gif", ".psd", ".kra", ".xcf",
                    ".ai", ".ase", ".aseprite", ".piskel", ".pxo", ".avi", ".mov", ".mkv", ".flp", ".als", ".aup", ".aup3", ".mid", ".midi", ".sf2",
                    ".pdf", ".odt", ".ods", ".doc", ".docx", ".xls", ".xlsx", ".orig", ".bak", ".swp", ".tmp", ".lock", ".key", ".pem", ".keystore"}
    MAX_DATA = 8 * 1024 * 1024

    def script_words(self):
        """The string literals of the project's scripts that are a single word or end in ".word" ("po", "%s.adv"): that word, lower
        case. Tells the kinds of files a script reads by itself. Cached."""
        if self._script_words is None:
            self._script_words = words = set()
            for p in self.files:
                if p.lower().endswith((".gd", ".cs")):
                    try:
                        with open(p, encoding="utf-8", errors="replace") as f:
                            t = f.read()
                    except OSError:
                        continue
                    words.update(x.lower() for x in re.findall(r"[\"'.](\w+)[\"']", t))
        return self._script_words

    def own_data(self):
        """The project's data files of a kind of its own (an adventure's rooms and dialogs in *.adv, levels in *.lvl), which only its
        scripts read. Godot packs such a file when the export preset's include_filter names it, so of an exported game (GDRE's
        log is there) every one counts; of a project folder those the filter names and those whose extension stands in the scripts or
        data ("adv", "%s.adv"). The others are counted in the report. Cached."""
        if self._own_data is not None:
            return self._own_data
        deny = self.NOT_DATA_EXT | self.NO_REF_EXT | self.NATIVE_EXT | DATA_EXT
        found = [(p, os.path.splitext(p)[1].lower()) for p in self.files]
        found = [(p, e) for p, e in found if e not in deny and not self.rel(p).startswith("android/")
                 and (self.import_cfg(p) or {"remap": {"importer": "keep"}}).get("remap", {}).get("importer") == "keep"]   # else its imported form is packed
        self._own_data = out = []
        if not found:
            return out
        exported = os.path.isfile(os.path.join(self.root, "gdre_export.log"))
        custom = {"." + x for _, ex in self.res_loaders() for x in ex}
        filters, named = [], set()
        if not exported:
            named |= self.script_words()
            try:
                with open(os.path.join(self.root, "export_presets.cfg"), encoding="utf-8", errors="replace") as f:
                    for m in re.finditer(r'(?m)^include_filter\s*=\s*"([^"\n]*)"', f.read()):
                        filters += [x.strip().lower() for x in m[1].split(",") if x.strip()]
            except OSError:
                pass
            for p in self.files:
                low = p.lower()
                if not low.endswith(self.TEXT_REF_EXT) or low.endswith((".gd", ".cs")) or os.path.getsize(p) > self.MAX_DATA:
                    continue
                try:
                    with open(p, encoding="utf-8", errors="replace") as f:
                        t = f.read()
                except OSError:
                    continue
                named.update(x.lower() for x in re.findall(r"\.(\w+)[\"']", t))
        for p, e in found:
            rel = self.rel(p).lower()
            by_filter = any(fnmatch.fnmatchcase(s, x[6:] if x.startswith("res://") else x) for x in filters for s in (rel, posixpath.basename(rel)))
            if not (exported or by_filter or e in custom or (e[1:] in named and not rel.startswith("addons/"))):
                self.rep["dropped"]["file of an unknown kind (%s)" % e] += 1
            elif os.path.getsize(p) > self.MAX_DATA:
                self.rep["dropped"]["data file over 8 MB (%s)" % e] += 1
            else:
                out.append(p)
        return out

    def copy_data(self):
        n = 0
        own = set(self.own_data())
        custom = {"." + x for _, ex in self.res_loaders() for x in ex}
        for p in self.files:
            e = os.path.splitext(p)[1].lower()
            rel = self.rel(p)
            if "res://" + rel in self.res:                   # already converted (.po translation): keep that entry
                continue
            if e in custom and os.path.getsize(p) <= 8 * 1024 * 1024:   # loaded through a script ResourceFormatLoader
                dst = self.outp(rel)
                shutil.copyfile(p, dst)
                self.res["res://" + rel] = {"k": "custom", "f": "gd/" + rel}
                n += 1
                continue
            if p in own or e in DATA_EXT and not rel.startswith(("addons/", "android/")) and os.path.getsize(p) <= self.MAX_DATA:
                dst = self.outp(rel)
                shutil.copyfile(p, dst)
                self.res["res://" + rel] = {"k": "file", "f": "gd/" + rel}
                n += 1
        self.stats["data_files"] = n

    def buses(self):
        path = self.proj.get_any("audio/buses/default_bus_layout", "audio/default_bus_layout",
                                 default="res://default_bus_layout.tres")
        if isinstance(path, str) and path.startswith("uid://"):   # 4.4+ names it by uid (My Dream Boyfriend: Music -5.6 dB)
            path = self.uids.get(path, path)
        p = self.proj.res_to_abs(path)
        out = [{"name": "Master", "vol_db": 0}]
        if not os.path.isfile(p):
            return out
        try:
            secs = res_sections(p, path)
        except Exception:                                         # noqa: BLE001
            return out
        b = collections.defaultdict(dict)
        fx = collections.defaultdict(dict)     # bus -> effect index -> {effect: SubRef, enabled: bool}
        subs = {str(s.attrs.get("id")): s for s in secs if s.tag == "sub_resource"}
        for s in secs:
            if s.tag == "resource":
                for k, v in s.props:
                    m = re.match(r"^bus/(\d+)/(\w+)$", k)
                    if m:
                        b[int(m.group(1))][m.group(2)] = v
                        continue
                    m = re.match(r"^bus/(\d+)/effect/(\d+)/(\w+)$", k)
                    if m:
                        fx[int(m.group(1))].setdefault(int(m.group(2)), {})[m.group(3)] = v
        if not b:
            return out
        out = []
        for i in sorted(b):
            d = b[i]
            e = {"name": str(d.get("name", "Master" if i == 0 else "Bus%d" % i)), "vol_db": d.get("volume_db", 0)}
            if d.get("mute"):
                e["mute"] = True
            if i > 0:
                e["send"] = str(d.get("send", "Master"))
            # effects: scripts read/tweak them (AudioServer.get_bus_effect(bus, i).cutoff_hz); the mixer has no DSP, so
            # they are data only (class + plain props)
            effs = []
            for j in sorted(fx.get(i, {})):
                f = fx[i][j]
                ref = f.get("effect")
                sub = subs.get(str(getattr(ref, "id", ""))) if ref is not None else None
                if sub is None:
                    continue
                props = {k: v for k, v in sub.props if isinstance(v, (bool, int, float, str)) and k != "resource_name"}
                effs.append({"class": str(sub.attrs.get("type", "AudioEffect")), "enabled": bool(f.get("enabled", True)), "props": props})
                self.rep["dropped"]["audio bus effect"] += 1
            if effs:
                e["effects"] = effs
            out.append(e)
        return out

    def partial_features(self):
        """Names of node features this game uses and the runtime lacks although it has the node (gdconvert's verdict: "missing")."""
        out = []
        # up to 3.4 a GridMap always registers the navigation meshes of its library, later with bake_navigation only
        if self.meshlib_nav and self.gridmaps and (any(self.gridmaps) or (self.g3 and self.version_tuple() < (3, 5, 0))):
            out.append("GridMap (navigation meshes)")
        return out + self.inert_3d() + self.navigation_gaps()

    def navigation_gaps(self):
        """What the game asks of the navigation system that the runtime does not do (navmesh.py), 2D and 3D, sorted."""
        out = {c + " (navigation)" for c in self.types_seen if c in navmesh.NODES}
        for p in self.files:
            if p.endswith((".gd", ".cs", ".tscn")):
                try:
                    out |= navmesh.gaps(open(p, encoding="utf-8", errors="replace").read(), p.rsplit(".", 1)[1])
                except OSError:
                    pass
        for _, src in self.builtin.values():
            out |= navmesh.gaps(src, "gd")
        return sorted(out)

    def inert_3d(self):
        """3D classes in the game's scenes and scripts that the runtime has as empty stubs only (inert3d.py), sorted."""
        if not self.man.get("uses3d"):
            return []
        seen, written = set(self.types_seen), set()
        for p in self.files:
            if p.endswith((".gd", ".cs")):
                try:
                    written |= inert3d.script_classes(open(p, encoding="utf-8", errors="replace").read(), p.endswith(".cs"))
                except OSError:
                    pass
        for _, src in self.builtin.values():
            written |= inert3d.script_classes(src)
        seen |= {self.names.class_name(c, self.g3) for c in written}
        return sorted(c for c in seen if inert3d.inert_root(self.names, c))

    def write_report(self):
        r, part = self.rep, self.partial_features()
        rep = {"project": self.man.get("name"), "godot": self.man["godot"], "minor": self.proj.minor,
               "viewport": [self.vw, self.vh], "screen_scale": self.S, "scale": r.get("scale"),
               "counts": collections.Counter(v["k"] for v in self.res.values()),
               "errors": r["errors"], "warnings": {k: v for k, v in r["warnings"].items()},
               "unknown_nodes": dict(r["unknown_nodes"].most_common()),
               **({"partial": part} if part else {}),
               "unmapped_props": dict(r["unmapped_props"].most_common()),
               "dropped": dict(r["dropped"]), "tex_steps": r["tex_steps"], "pcm": r.get("pcm"),
               "fx": getattr(self, "fx_report", None), "stats": self.stats,
               "seconds": round(time.time() - self.t0, 2)}
        if r.get("m3d"):
            rep["m3d"] = r["m3d"]
        if r.get("zoom"):
            rep["zoom"] = r["zoom"]
        with open(os.path.join(self.out, "report.json"), "w") as f:
            json.dump(rep, f, indent=1, sort_keys=False, default=str)
        self.report = rep


_N3D = None


def node3d_classes():
    """Node3D and its descendants (G4 names, newest 4.x API DB in apidb/data)."""
    global _N3D
    if _N3D is None:
        import glob
        import gzip
        s = {"Node3D"}
        d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "apidb", "data")
        for db in sorted(glob.glob(os.path.join(d, "4*.json.gz")))[-1:]:   # newest 4.x DB (one load, ~1 s)
            cl = json.load(gzip.open(db))["classes"]
            for n, c in cl.items():
                p = c.get("inherits")
                while p and p != "Node3D":
                    p = cl.get(p, {}).get("inherits")
                if p == "Node3D":
                    s.add(n)
        _N3D = s
    return _N3D
