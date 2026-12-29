"""project.godot reader (G3 config_version=4, G4 config_version=5).

Project(path).get("application/run/main_scene") with G3->G4 settings fallbacks via get_any(g4key, g3key, ...).
"""
import os

from .cfgfile import read_sections


class Project:
    def __init__(self, root):
        self.root = os.path.abspath(root)
        with open(os.path.join(self.root, "project.godot"), encoding="utf-8", errors="replace") as f:
            secs = read_sections(f.read())
        self.settings = {}
        self.order = []                      # (section, key) in file order
        self.config_version = 0
        for s in secs:
            for k, v in s.props:
                full = (s.tag + "/" + k) if s.tag else k
                self.settings[full] = v
                self.order.append((s.tag, k))
                if not s.tag and k == "config_version":
                    self.config_version = v
        self.godot = 4 if self.config_version >= 5 else 3
        # exported games carry their export preset's custom features (_custom_features="projectkat"): Godot applies
        # "section/key.<feature>" overrides for them at load (Project Kat's core/scene_provider.projectkat)
        cf = self.settings.get("_custom_features")
        if isinstance(cf, str) and cf.strip():
            tags = {t.strip() for t in cf.split(",") if t.strip()}
            for full in list(self.settings):
                base, dot, tag = full.rpartition(".")
                if dot and tag in tags and "/" in base:
                    self.settings[base] = self.settings[full]
        feats = self.settings.get("application/config/features")
        self.minor = None
        vals = getattr(feats, "values", feats) or []
        for x in vals:
            if isinstance(x, str) and x[:1].isdigit():
                self.minor = x
        if self.minor is None:
            self.minor = "4.0" if self.godot == 4 else "3.x"

    def get(self, key, default=None):
        return self.settings.get(key, default)

    def get_any(self, *keys, default=None):
        for k in keys:
            if k in self.settings:
                return self.settings[k]
        return default

    def section(self, name):
        """[(key, value)] of one section, in file order."""
        return [(k, self.settings[name + "/" + k]) for s, k in self.order if s == name]

    def res_to_abs(self, res):
        if res.startswith("res://"):
            res = res[6:]
        return os.path.join(self.root, *[p for p in res.split("/") if p])
