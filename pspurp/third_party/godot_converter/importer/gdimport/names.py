"""G3 -> G4 names for scenes/resources: class, property, signal renames plus the value conversions that a plain rename
would get wrong (Camera2D zoom, pause_mode, TextureRect stretch, Label align, ...).

Name tables come from common/renames.py (WP-T's one table, ARCH §2.9), minus the entries this module converts by value.
The G4 API DB (apidb/data/<ver>.json.gz) answers "does class X have property p" so unmapped names reach report.json.
"""
import gzip
import json
import math
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))


def _apidb_dir():
    for d in (os.environ.get("GDPSP_APIDB"), os.path.join(_REPO, "apidb", "data"),
              ):
        if d and os.path.isfile(os.path.join(d, "renames_3to4.json")):
            return d
    raise FileNotFoundError("apidb/data with renames_3to4.json not found (set GDPSP_APIDB)")


class Names:
    def __init__(self):
        from common import renames as RN
        self.apidb = _apidb_dir()
        self.cls = dict(RN.CLASS)
        self.cls.update(RN.BUILTIN)
        self.prop = dict(RN.PROP)
        self.prop_scoped = dict(RN.PROP_SCOPED)
        # 3D-only renames that would hurt 2D nodes; pause_mode is converted by value in g3_node_fixups
        for k in ("translation", "global_translation", "unit_db", "tangent", "octaves", "pause_mode"):
            self.prop.pop(k, None)
        self.theme = list(RN.THEME.items())
        self.sig = dict(RN.SIGNAL)
        self.sig_scoped = dict(RN.SIGNAL_SCOPED)
        self.proj = dict(RN.PROJECT)
        self._api = {}

    # -- API DB
    def api(self, ver="4.4.1"):
        if ver not in self._api:
            p = os.path.join(self.apidb, ver + ".json.gz")
            if not os.path.isfile(p):
                cands = sorted(f[:-8] for f in os.listdir(self.apidb) if f.endswith(".json.gz") and f.startswith(ver[0]))
                p = os.path.join(self.apidb, cands[-1] + ".json.gz")
            with gzip.open(p) as f:
                d = json.load(f)
            self._api[ver] = d["classes"]
            self._glob = getattr(self, "_glob", {})
            self._glob[ver] = d.get("global", {})
        return self._api[ver]

    def api_global(self, ver):
        self.api(ver)
        return self._glob[ver]

    def has_prop(self, cls, prop, ver="4.4.1"):
        """True/False when the class is known to the API DB, None when it is not (script class, unknown)."""
        api = self.api(ver)
        if cls not in api:
            return None
        base = prop.split("/", 1)[0] if "/" in prop else prop
        c = cls
        while c and c in api:
            if prop in api[c].get("props", {}) or base in api[c].get("props", {}):
                return True
            c = api[c].get("inherits")
        return False

    def is_a(self, cls, base, ver="4.4.1"):
        api = self.api(ver)
        while cls:
            if cls == base:
                return True
            cls = api.get(cls, {}).get("inherits")
        return False

    # -- renames
    def class_name(self, n, g3):
        return self.cls.get(n, n) if g3 and n else n

    def _scoped(self, table, owner, n):
        """Class-scoped rename for owner or any of its (G4) base classes, else None."""
        api = self.api()
        c, seen = owner, 0
        while c and seen < 32:
            if (c, n) in table:
                return table[(c, n)]
            c, seen = api.get(c, {}).get("inherits"), seen + 1
        return None

    def signal(self, n, g3, owner=None):
        if not g3:
            return n
        s = self._scoped(self.sig_scoped, owner, n) if owner else None
        return s or self.sig.get(n, n)

    def prop_name(self, n, g3, owner=None):
        """owner: the node's class (class-scoped renames, e.g. BaseButton.group -> button_group, Node.filename)."""
        if not g3:
            return n
        s = self._scoped(self.prop_scoped, owner, n) if owner else None
        if s:
            return s
        for a, b in self.theme:
            if n.startswith(a) and a.endswith("/"):
                n = b + n[len(a):]
            elif n == a:
                n = b
        return self.prop.get(n, n)


# G3 per-class value conversions for node properties (after the name rename). Each fn(props dict) edits in place.
def _rad(d):
    return d * math.pi / 180.0


def g3_node_fixups(cls, props, has, defined=True):
    """cls: G4 class name; props: ordered dict of already-renamed props (python Variant model); has(cls, base) -> bool."""
    notes = []
    if "pause_mode" in props:                       # 0 inherit, 1 stop, 2 process -> process_mode 0, 1 pausable, 3 always
        props["process_mode"] = {0: 0, 1: 1, 2: 3}.get(props.pop("pause_mode"), 0)
    if has(cls, "Camera2D"):
        # zoom keeps its 3.x meaning (< 1 magnifies): G3 scripts and animation tracks set it that way too, and the runtime
        # camera reads it so (control.c cam_update)
        if "current" in props:                      # G3: only current=true cameras are active
            props["enabled"] = bool(props.pop("current"))
        elif defined:                               # (instanced/overridden cameras keep their scene's value)
            props["enabled"] = False
    if has(cls, "Control"):
        if "rotation" in props and isinstance(props["rotation"], (int, float)):   # rect_rotation was degrees
            props["rotation"] = _rad(props["rotation"])
        if has(cls, "Label") or has(cls, "Button") or has(cls, "LineEdit"):
            if "align" in props:
                props["horizontal_alignment" if not has(cls, "LineEdit") else "alignment"] = props.pop("align")
            if "valign" in props:
                props["vertical_alignment"] = props.pop("valign")
            if "autowrap" in props:
                props["autowrap_mode"] = 3 if props.pop("autowrap") else 0
            if isinstance(props.get("autowrap_mode"), bool):   # the 3->4 rename table already renamed G3 autowrap
                props["autowrap_mode"] = 3 if props["autowrap_mode"] else 0
            if "percent_visible" in props:
                props["visible_ratio"] = props.pop("percent_visible")
            if "clip_text" in props and has(cls, "Button"):
                pass
        if has(cls, "TextureRect"):
            if "expand" in props:
                props["expand_mode"] = 1 if props.pop("expand") else 0
            sm = props.get("stretch_mode")
            if isinstance(sm, int):
                props["stretch_mode"] = max(0, sm - 1)
                if sm == 0:
                    props["expand_mode"] = 1
        if has(cls, "RichTextLabel") and "bbcode_enabled" not in props and "text" in props:
            pass
    if has(cls, "AnimatedSprite2D") and "playing" in props:
        if props.pop("playing"):
            props["autoplay"] = props.get("animation", "default")
    if has(cls, "Node2D") and "rotation_degrees" in props and "rotation" not in props:
        props["rotation"] = _rad(props.pop("rotation_degrees"))
    if has(cls, "Control") and "rotation_degrees" in props and "rotation" not in props:
        props["rotation"] = _rad(props.pop("rotation_degrees"))
    return notes
