"""Shader and particle inventory for report.json (per node; the runtime has no shaders, particles come later).

report.json "fx" = {
  "shaders":   [{file, node, type, material, shader, shader_type, features, params, lines} | {..., material="(parent)"}],
  "particles": [{file, node, type, amount, lifetime, one_shot, emitting, process_material, texture, features}],
  "materials": {res: {type, shader?, blend_mode?}} (material .tres files),
  "shader_files": {res: {shader_type, lines, uniforms, features}} (every .gdshader/.shader of the project)}
Values in scene data are the importer's tagged forms ({"ext",i}, {"sub",i}, ...)."""
import hashlib
import os
import re

from PIL import Image

from . import noisebake, shadec, spatial, textures

SHADER_EXT = (".gdshader", ".shader")
PARTICLE_TYPES = {"GPUParticles2D", "CPUParticles2D", "Particles2D", "GPUParticles3D", "CPUParticles", "Particles"}
MATERIAL_TYPES = {"ShaderMaterial", "CanvasItemMaterial", "ParticleProcessMaterial", "ParticlesMaterial"}
# what decides how hard a shader is to port (screen reads, per-pixel lighting, vertex work, time animation, ...)
FEATURES = [("screen_texture", r"\bSCREEN_TEXTURE\b|hint_screen_texture"), ("screen_uv", r"\bSCREEN_UV\b"),
            ("time", r"\bTIME\b"), ("vertex", r"\bvoid\s+vertex\s*\("), ("light", r"\bvoid\s+light\s*\("),
            ("discard", r"\bdiscard\b"), ("normal_map", r"\bNORMAL(_MAP|_TEXTURE)?\b"),
            ("fragcoord", r"\bFRAGCOORD\b"), ("texture_read", r"\btexture(Lod)?\s*\("), ("loops", r"\bfor\s*\(|\bwhile\s*\("),
            ("blend_mode", r"\bblend_(add|sub|mul|premul_alpha|disabled)\b"), ("unshaded", r"\bunshaded\b"),
            ("noise", r"\b(noise|hash|rand)\w*\s*\(")]
_UNI = re.compile(r"^\s*(?:global\s+|instance\s+)?uniform\s+(\w+)\s+(\w+)", re.M)


def shader_info(code):
    code = code or ""
    m = re.search(r"\bshader_type\s+(\w+)", code)
    return {"shader_type": m.group(1) if m else None,
            "lines": sum(1 for l in code.splitlines() if l.strip() and not l.strip().startswith("//")),
            "uniforms": [n for _, n in _UNI.findall(code)],
            "features": [k for k, rx in FEATURES if re.search(rx, code)]}


def _node_paths(nodes):
    paths = []
    for i, nd in enumerate(nodes):
        if i == 0:
            paths.append(".")
            continue
        par = paths[nd["p"] - 1] if nd.get("p") else "."
        pre = "" if par == "." else par + "/"
        if nd.get("ppath"):
            pre += nd["ppath"] + "/"
        paths.append(pre + nd["n"])
    return paths


class Fx:
    def __init__(self, imp):
        self.imp = imp
        self.shaders, self.particles = [], []
        self.materials, self.shader_files = {}, {}
        self._pending = []            # (file, node, type, ext material path) resolved in finish()
        self._globals = None
        self.sh3 = {}                 # id -> manifest "sh3" entry (spatial.py: what the 3D runtime draws of a spatial shader)
        self.programs = {}            # id -> manifest "shfx" entry (compiled canvas shader, or its reason not to)
        self.samplers = set()         # res paths of textures that ShaderMaterials bind (write_samplers)
        self.uses = {}                # id -> number of materials

    # ---- compiled canvas shaders (shadec.py -> runtime/c/shfx.c)
    def _include(self, frm):
        def load(p):
            if not p.startswith(("res://", "uid://")):
                p = "/".join(frm.split("/")[:-1]) + "/" + p
            try:
                with open(self.imp.proj.res_to_abs(p), encoding="utf-8", errors="replace") as f:
                    return f.read()
            except (OSError, ValueError):
                return None
        return load

    def program(self, code, res):
        """id of the compiled canvas shader (manifest "shfx"), None for other shader types"""
        if not code or shadec.render_meta(code)["type"] != "canvas_item":
            return None
        major = 3 if self.imp.g3 else 4
        i = hashlib.sha1(("%d\n%s" % (major, code)).encode("utf-8", "replace")).hexdigest()[:12]
        if i not in self.programs:
            try:
                meta, blob = shadec.compile_shader(code, major, self._include(res), self.globals())
                rel = "shfx/%s.fx" % i
                with open(self.imp.outp(rel), "wb") as f:
                    f.write(blob)
                e = dict(meta, f="gd/" + rel, src=res)
            except (shadec.Unsupported, RecursionError, OverflowError, ValueError, KeyError, IndexError, TypeError) as x:
                rm = shadec.render_meta(code)
                e = {"err": ("%s" if isinstance(x, shadec.Unsupported) else "internal: %s") % str(x)[:120], "src": res,
                     "blend": rm["blend"], "unshaded": rm["unshaded"], "screen": rm["screen"]}
            self.programs[i] = e
        return i

    def spatial(self, code, res, file=None):
        """spatial.info of a spatial shader (its code, or a shader file) or None"""
        if file is not None:
            res = file
            try:
                with open(self.imp.proj.res_to_abs(file), encoding="utf-8", errors="replace") as f:
                    code = f.read()
            except (OSError, ValueError):
                return None
            if not file.lower().endswith(SHADER_EXT):         # a .tres / .res Shader
                m = re.search(r'^code\s*=\s*"((?:[^"\\]|\\.)*)"', code, re.M)
                code = m.group(1).replace('\\"', '"').replace("\\\\", "\\") if m else None
        return spatial.info(code, self._include(res))

    def spatial_id(self, code, res):
        """manifest "sh3" id of a spatial shader, None for other types"""
        i = hashlib.sha1((code or "").encode("utf-8", "replace")).hexdigest()[:12]
        if i not in self.sh3:
            inf = self.spatial(code, res)
            if not inf:
                return None
            self.sh3[i] = inf
        return i

    def globals(self):
        """{name: numbers} of the project's shader globals (project.godot [shader_globals], 4.x)"""
        if self._globals is None:
            self._globals = {}
            for k, v in self.imp.proj.settings.items():
                v = v.get("value") if k.startswith("shader_globals/") and hasattr(v, "get") else None
                q = [float(v)] if isinstance(v, (int, float)) else getattr(v, "args", None)
                if q and all(isinstance(x, (int, float)) for x in q):
                    self._globals[k.split("/", 1)[1]] = [float(x) for x in q]
        return self._globals

    def compile_subs(self, res, data):
        """tag built-in Shader resources with their program id (before the scene / resource is written)"""
        for s in list(data.get("sub", [])) + ([data["main"]] if data.get("main") else []):
            if s and s.get("type") in ("Shader", "VisualShader"):
                i = self.program(s.get("p", {}).get("code"), res)
                if i and s["type"] == "VisualShader" and self.programs[i].get("samp"):   # its nodes' pictures are the shader's own defaults
                    self.programs[i] = {"err": "texture nodes of a VisualShader"} | {k: self.programs[i][k] for k in ("src", "blend", "unshaded", "screen")}
                if i:
                    s["p"]["__fx"] = i
                elif s["type"] == "Shader":
                    i = self.spatial_id(s.get("p", {}).get("code"), res)
                    if i:
                        s["p"]["__sh3"] = i

    def _sampler_refs(self, data, p):
        for k, v in p.items():
            if k.startswith(("shader_parameter/", "shader_param/")):
                kind, s = self._ref(data, v)
                sp = s.get("p", {}) if kind == "sub" else {}
                path = s if kind == "ext" else sp.get("__baked") or sp.get("__nbaked") or sp.get("__nsamp")
                if path:
                    self.samplers.add(path)

    def write_samplers(self):
        """textures bound to shader uniforms, for the CPU evaluator: unscaled PNGs (LUT strips, gradients: exact; other
        pictures at most 256 px a side) -> manifest "shfx_tex" {res path: file}"""
        out = {}
        self.sizes = {}               # manifest "shfx_size" {file: [w, h]}: what textureSize() says of a picture stored smaller
        for r in sorted(self.samplers):
            made = self.imp.res_tex.get(r, r)      # a gradient or noise texture in its own .tres: its baked picture
            t = self.imp.tex.get(made)
            job = self.imp.noise_jobs.get(made) if t is None and self.programs else None   # (no canvas shader: nothing samples it)
            if (t is None and job is None) or (t is not None and t.err):
                continue
            try:
                im = textures.load_image(t.src).convert("RGBA") if t is not None else noisebake.bake(job)
                if im is None:                                    # the runtime makes the pixels itself
                    continue
                w, h = im.size
                strip = w == h * h or h == w * w or min(w, h) <= 4 or max(w, h) <= 256
                if not strip:
                    k = 256.0 / max(w, h)
                    im = im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.BOX)
                rel = "shfx/%s.png" % hashlib.sha1(r.encode()).hexdigest()[:12]
                im.save(self.imp.outp(rel), "PNG")
            except Exception as e:                            # noqa: BLE001 - reported, the runtime then samples grey
                self.imp.rep["errors"].append({"file": r, "msg": "shader sampler: %s" % str(e)[:100]})
                continue
            out[r] = "gd/" + rel
            if im.size != (w, h):
                self.sizes[out[r]] = [w, h]
        return out

    def _ref(self, data, v):
        """-> ("sub", dict) | ("ext", path) | (None, None)"""
        if isinstance(v, list) and len(v) >= 2 and v[0] == "sub" and 0 < v[1] <= len(data.get("sub", [])):
            return "sub", data["sub"][v[1] - 1]
        if isinstance(v, list) and len(v) >= 2 and v[0] == "ext" and 0 < v[1] <= len(data.get("ext", [])):
            return "ext", data["ext"][v[1] - 1]
        return None, None

    def _shader_of(self, data, v):
        kind, s = self._ref(data, v)
        if kind == "ext":
            return s, self.shader_file(s)
        if kind == "sub":
            return "(built-in)", shader_info(s.get("p", {}).get("code", ""))
        return None, None

    def shader_file(self, res):
        if res not in self.shader_files:
            try:
                with open(self.imp.proj.res_to_abs(res), encoding="utf-8", errors="replace") as f:
                    self.shader_files[res] = shader_info(f.read())
            except OSError:
                self.shader_files[res] = {"missing": True}
        return self.shader_files[res]

    def file_program(self, res):
        """program id of a shader file (.gdshader/.shader; a .tres Shader is tagged by compile_subs)"""
        if not res or not res.lower().endswith(SHADER_EXT):
            return None
        try:
            with open(self.imp.proj.res_to_abs(res), encoding="utf-8", errors="replace") as f:
                return self.program(f.read(), res)
        except (OSError, ValueError):
            return None

    def _material(self, data, sub):
        """summary of a material sub/main resource dict"""
        t, p = sub.get("type"), sub.get("p", {})
        out = {"type": t}
        if t == "ShaderMaterial":
            sh, info = self._shader_of(data, p.get("shader"))
            out["shader"] = sh
            self._sampler_refs(data, p)
            kind, s = self._ref(data, p.get("shader"))
            i = s.get("p", {}).get("__fx") if kind == "sub" else self.file_program(s) if kind == "ext" else None
            if i:
                out["program"] = i
                self.uses[i] = self.uses.get(i, 0) + 1
            if info:
                out.update({k: info[k] for k in ("shader_type", "features", "lines") if k in info})
            out["params"] = sorted(k.split("/", 1)[1] for k in p if k.startswith(("shader_parameter/", "shader_param/")))
        elif t == "CanvasItemMaterial":
            out["blend_mode"] = p.get("blend_mode", 0)
            if p.get("light_mode"):
                out["light_mode"] = p["light_mode"]
            if p.get("particles_animation"):
                out["particles_animation"] = True
        elif t in ("ParticleProcessMaterial", "ParticlesMaterial"):
            out["features"] = sorted(k for k in p if k not in ("resource_name", "resource_local_to_scene"))[:40]
        return out

    def resource(self, res, data):
        """a converted .tres: remember material resources for scenes that load them by path"""
        main = data.get("main", {})
        if main.get("type") in MATERIAL_TYPES or "Material" in str(main.get("type", "")):   # + StandardMaterial3D, ...
            self.materials[res] = self._material(data, main)

    def scene(self, res, data):
        nodes = data.get("nodes") or []
        paths = _node_paths(nodes)
        for nd, path in zip(nodes, paths):
            t = nd.get("t") or ""
            pr = nd.get("props", {})
            mat = pr.get("material")
            if mat is not None:
                kind, m = self._ref(data, mat)
                row = {"file": res, "node": path, "type": t}
                if kind == "sub":
                    row.update({k: v for k, v in self._material(data, m).items() if k != "type"})
                    row["material"] = m.get("type")
                    self._add_mat_row(row)
                elif kind == "ext":
                    self._pending.append((row, m))
            elif pr.get("use_parent_material") is True:
                self.shaders.append({"file": res, "node": path, "type": t, "material": "(parent)"})
            if t in PARTICLE_TYPES:
                row = {"file": res, "node": path, "type": t}
                for k in ("amount", "lifetime", "one_shot", "emitting", "explosiveness", "local_coords"):
                    if k in pr:
                        row[k] = pr[k]
                row["texture"] = pr.get("texture") is not None
                pm = pr.get("process_material")
                kind, m = self._ref(data, pm)
                if kind == "sub":
                    row["process_material"] = self._material(data, m)
                elif kind == "ext":
                    row["process_material"] = {"res": m}
                if t.startswith("CPU"):
                    row["features"] = sorted(k for k in pr if k not in row and not k.startswith(("position", "z_", "visible")))[:40]
                self.particles.append(row)

    def _add_mat_row(self, row):
        self.shaders.append(row)          # every material (3D ones too: StandardMaterial3D, ...)

    def finish(self):
        for row, path in self._pending:
            m = self.materials.get(path)
            if m is None:
                row["material"] = "(unresolved) " + str(path)
                self.shaders.append(row)
                continue
            row.update({k: v for k, v in m.items() if k != "type"})
            row["material"] = m["type"]
            self._add_mat_row(row)
        self._pending = []
        for row in self.particles:
            pm = row.get("process_material")
            if isinstance(pm, dict) and "res" in pm and pm["res"] in self.materials:
                row["process_material"] = dict(self.materials[pm["res"]], res=pm["res"])
        comp = {i: {k: e[k] for k in ("src", "err", "notes") if e.get(k)} | {"materials": self.uses.get(i, 0)} for i, e in self.programs.items()}
        return {"shaders": self.shaders, "particles": self.particles, "materials": self.materials,
                "shader_files": self.shader_files, "programs": comp,
                "unsupported": sorted("%s: %s" % (e["src"], e["err"]) for i, e in self.programs.items() if e.get("err"))}
