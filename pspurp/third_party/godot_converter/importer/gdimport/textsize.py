"""At which font size does each text node of the scenes draw? For the hold-to-zoom rule (zoom.py, Importer.decide_zoom).

Recorded while the files convert (fonts_scan calls font / theme / node), resolved when all of them are known (sizes()).
A node's size, in Godot's order (runtime gui.theme_item):
  1. its own: font size override or LabelSettings (4.x), font override (3.x: the size is in the Font resource, DynamicFont
     `size`, BitmapFont / .fnt its own height), also from the scene it instances;
  2. the themes of its Control (4.x: and Window) ancestors, nearest first, through the scenes that instance its scene: the
     entry of its type or a base type, else the theme's default font (size). A parent of another class ends this chain;
  3. the project theme (gui/theme/custom), then the default font (gui/theme/custom_font or the engine's).
Where the ancestors are not in the files (a Control scene a script loads and adds somewhere), nobody can know which theme it
gets: the node counts with the LARGEST size any theme of the project or the default font would give it. So it makes a game
zoom only when it is too small wherever it is added. The main scene, autoloads and the literal targets of change_scene hang
under the root: known. A font that cannot be read: the node does not count. Scenes and themes of an editor addon that the
game never reaches (mouseui.editor_only) are left out. A RichTextLabel counts with the font most of its BBCode text is in.
Not seen: themes, fonts and parents that only a script sets; a theme set on a node inside an instance ("editable children"),
for the other nodes of that instance.
"""
import collections
import re

from common.variant import ExtRef, SubRef

# text drawn by a built-in child: the type whose theme entries count
DRAWN_BY = (("AcceptDialog", "Label"), ("SpinBox", "LineEdit"))
HEADERS = {"HeaderSmall": 4, "HeaderMedium": 8, "HeaderLarge": 12}   # default_theme.cpp (4.x): default font size + this
_RE_CHANGE = re.compile(r"\b(?:change_scene(?:_to_file)?|ChangeScene(?:ToFile)?)\s*\(\s*[\"']((?:res|uid)://[^\"']+)[\"']")
_RE_TAG = re.compile(r"\[(/?)(\w+)[^\]]*\]")
UNREADABLE = -1

# parent: index in its scene (0: the scene's root); inner: node path below `parent`, inside what that instances
# own: {font name: size or key} set on the node; face: the font name a RichTextLabel's text is mostly in, None: no text here
Node = collections.namedtuple("Node", "key parent type own theme inst over inner text var face")


def rich_face(text):
    """theme name of the font most characters of a BBCode text are drawn in"""
    n, on = collections.Counter(), []
    part = _RE_TAG.split(text)
    for i in range(0, len(part), 3):
        face = "mono" if "code" in on else "bold_italics" if "b" in on and "i" in on else "bold" if "b" in on else "italics" if "i" in on else "normal"
        n[face] += len("".join(part[i].split()))
        if i + 2 < len(part) and part[i + 2] in ("b", "i", "code"):
            if not part[i + 1]:
                on.append(part[i + 2])
            elif part[i + 2] in on:
                on.remove(part[i + 2])
    return max(n, key=lambda f: (n[f], f == "normal")) + "_font"


def ref_key(conv, v):
    """resource key of a property value: res:// path, or <file>::<sub-resource id>; None: not a reference"""
    if isinstance(v, SubRef):
        return "%s::%s" % (conv.res, v.id)
    if isinstance(v, ExtRef):
        i = conv.ext_ids.get(v.id)
        if i is None and isinstance(v.id, int):
            i = conv.ext_ids.get(str(v.id))
        return conv.ext[i - 1] if i else "?"
    return None


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def fnt_height(path):
    """line height of a BMFont file (text or binary), or None"""
    try:
        with open(path, "rb") as f:
            raw = f.read(65536)
    except OSError:
        return None
    if raw[:3] == b"BMF":
        at = 4
        while at + 5 <= len(raw):
            kind, n = raw[at], int.from_bytes(raw[at + 1:at + 5], "little")
            if kind == 2:
                return int.from_bytes(raw[at + 5:at + 7], "little") or None
            at += 5 + n
        return None
    m = re.search(rb"^common\b[^\n]*\blineHeight=(\d+)", raw, re.M)
    return int(m.group(1)) or None if m else None


class TextSizes:
    def __init__(self, imp):
        self.imp = imp
        self.fonts = {}      # resource key -> size: 3.x Font resources, 4.x LabelSettings
        self.themes = {}     # resource key -> {"default": size | font key | None, "types": {type: {name: same}}, "base": {variation: type}}
        self.scenes = {}     # scene res -> [Node]
        self.paths = {}      # scene res -> {node path: index}

    # ---- while converting
    def resource(self, conv, t, props, sec):
        key = conv.res if sec.tag == "resource" else "%s::%s" % (conv.res, sec.attrs.get("id"))
        d = dict(props)
        if t == "LabelSettings":
            self.fonts[key] = _num(d.get("font_size", 16)) or 16
        elif t == "Theme":
            self.themes[key] = self._theme(conv, d)
        elif conv.g3:
            raw = str(sec.attrs.get("type") or getattr(conv, "head_type", None) or "")
            if raw == "DynamicFont":
                self.fonts[key] = _num(d.get("size", 16)) or 16
            elif raw == "BitmapFont":
                self.fonts[key] = _num(d.get("height")) or UNREADABLE

    @staticmethod
    def _theme(conv, d):
        kind = "/fonts/" if conv.g3 else "/font_sizes/"

        def val(v):
            return ref_key(conv, v) if conv.g3 else _num(v)
        th = {"default": val(d.get("default_font" if conv.g3 else "default_font_size")), "types": {}, "base": {}}
        for k, v in d.items():
            if kind in k:
                ty, _, name = k.partition(kind)
                if val(v) is not None:                  # `Label/fonts/font = null`: no entry
                    th["types"].setdefault(conv.cls(ty), {})[name] = val(v)
            elif k.endswith("/base_type") and v:
                th["base"][k[:-len("/base_type")]] = str(v)
        return th

    def node(self, conv, t, props, nd, key):
        isa = self.imp.names.is_a
        own, face = {}, None
        rich = props.get("bbcode_text") or props.get("text")
        if t and isa(t, "RichTextLabel") and rich:
            face = rich_face(str(rich)) if props.get("bbcode_enabled") else "normal_font"
        for k, v in props.items():
            pre, _, name = k.partition("/")
            if k == "label_settings" and v is not None:
                own = {"font": ref_key(conv, v)}
                break
            if conv.g3 and pre in ("theme_override_fonts", "custom_fonts"):
                own[name] = ref_key(conv, v)
            elif pre == "theme_override_font_sizes" and _num(v):
                own[name[:-len("_size")]] = v
        inst = conv.ext[nd["inst"] - 1] if nd.get("inst") else None
        text = bool(t and self.imp.uses_text(t)) and not ((isa(t, "BaseButton") or t == "Label") and props.get("text") == "")
        nodes = self.scenes.setdefault(conv.res, [])
        nodes.append(Node(key, nd.get("p") or 0, t, own, ref_key(conv, props.get("theme")), inst, bool(nd.get("over")),
                          nd.get("path") if nd.get("over") else nd.get("ppath"), text, str(props.get("theme_type_variation") or ""), face))
        self.paths.setdefault(conv.res, {})[key] = len(nodes)

    # ---- afterwards. A place = ((scene, node index), ...): the node, inside the instance nodes before it
    def _rec(self, place):
        s, i = place[-1]
        return self.scenes[s][i - 1]

    def _find(self, scene, path, depth=0):
        """place of the node at `path` inside a scene, through its instances; None: not in the files"""
        if depth > 16 or scene not in self.scenes:
            return None
        parts = path.split("/") if path != "." else []
        for n in range(len(parts), -1, -1):
            i = self.paths[scene].get("/".join(parts[:n]) or ".")
            if i is None:
                continue
            if n == len(parts):
                return ((scene, i),)
            inst = self.scenes[scene][i - 1].inst
            sub = self._find(inst, "/".join(parts[n:]), depth + 1) if inst else None
            return ((scene, i),) + sub if sub else None
        return None

    def _bases(self, place):
        """the same node: as written here, then as the scene(s) it comes from have it"""
        out = []
        while place and len(out) < 16:
            r = self._rec(place)
            out.append(r)
            if r.inst:
                place = self._find(r.inst, ".")
            elif r.over:
                place = self._inner(place, r)
            else:
                place = None
        return out

    def _inner(self, place, r):
        """place of what a node path that goes into an instance (r.inner under r.parent) means"""
        return self._down(place[:-1] + ((place[-1][0], r.parent),), r.inner) if r.parent and r.inner else None

    def _down(self, place, path):
        r = self._rec(place)
        if r.inst:
            sub = self._find(r.inst, path)
            return place + sub if sub else None
        if r.over:                                  # a changed node of an instance, and a node below it
            place = self._inner(place, r)
            return self._down(place, path) if place else None
        sub = self._find(place[-1][0], path if r.key == "." else r.key + "/" + path)
        return place[:-1] + sub if sub else None

    def _font(self, v):
        """font key / number -> size, UNREADABLE or None"""
        if v is None or isinstance(v, (int, float)):
            return v
        if v not in self.fonts:
            h = fnt_height(self.imp.proj.res_to_abs(v)) if v.lower().endswith((".fnt", ".font")) else None
            self.fonts[v] = h or UNREADABLE
        return self.fonts[v]

    def _types(self, t, var):
        for a, b in DRAWN_BY:
            if self.imp.names.is_a(t, a):
                t = b
        out, api = [], self.imp.names.api()
        while var and var not in out:
            out.append(var)
            var = next((th["base"][var] for th in self.themes.values() if var in th["base"]), None)
        while t:
            if t not in out:
                out.append(t)
            t = api.get(t, {}).get("inherits")
        return out

    def _look(self, key, types):
        """what one theme gives; None: nothing"""
        th = self.themes.get(key)
        if th is None:
            return UNREADABLE
        name = self.face + ("" if self.imp.g3 else "_size")
        for ty in types:
            v = th["types"].get(ty, {}).get(name)
            if v is not None:
                return self._font(v)
            if th["default"] is not None and not self.imp.g3:      # 4.x: the default size answers for every type asked
                break
        return self._font(th["default"])

    def _end(self, types):
        """no theme on the way up: the project's, then the default font"""
        v = self._look(self.project, types) if self.project in self.themes else None
        if v is None:
            v = self.default + (next((HEADERS[t] for t in types if t in HEADERS), 0) if not self.imp.g3 else 0)
        return v

    def _anywhere(self, types):
        """the largest size it could get"""
        got = [self._end(types)] + [v for v in (self._look(k, types) for k in self.themes if self._used(k)) if v is not None]
        return UNREADABLE if UNREADABLE in got else max(got)

    def _used(self, key):
        return key.partition("::")[0] not in self.skip

    def _climb(self, place, types, seen):
        for _ in range(256):
            while len(place) > 1 and not self._rec(place).parent:      # root of an instanced scene = its instance node
                place = place[:-1]
            recs = self._bases(place)
            t = recs[0].type
            if not t:
                return [self._anywhere(types)]
            if not self.imp.names.is_a(t, "Control") and (self.imp.g3 or not self.imp.names.is_a(t, "Window")):
                return [self._end(types)]
            key = next((r.theme for r in recs if r.theme), None)
            v = self._look(key, types) if key else None
            if v is not None:
                return [v]
            r = recs[0]
            while r.over and place:
                place = self._inner(place, r)
                r = self._rec(place) if place else r
            if place and r.parent:
                place = self._inner(place, r) if r.inner else place[:-1] + ((place[-1][0], r.parent),)
                if place:
                    continue
            if not place:
                return [self._anywhere(types)]
            s = place[-1][0]
            if s in seen:
                return []
            out = [v for site in self.sites.get(s, ()) for v in self._climb((site,), types, seen | {s})]
            if s in self.roots:
                out.append(self._end(types))
            return out or [self._anywhere(types)]
        return [UNREADABLE]

    def sizes(self, default, skip, texts):
        """Counter {size: text nodes}. default: the default font's size; skip: res paths that do not count; texts: the scripts.
        Also sets where ({size: {scene: text nodes}})"""
        imp, uid = self.imp, self.imp.uid_path
        self.default, self.skip, self.project = default, skip, imp.theme_res
        self.roots = {imp.man.get("main_scene")} | {a["path"] for a in imp.man.get("autoload", ())}
        for t in texts:
            self.roots |= {uid(p) or p for p in _RE_CHANGE.findall(t)}
        self.sites = collections.defaultdict(list)
        for s, nodes in self.scenes.items():
            for i, r in enumerate(nodes):
                if r.inst and s not in skip:
                    self.sites[r.inst].append((s, i + 1))
        got = []                                    # (scene, size)
        for s, nodes in self.scenes.items():
            if s in skip:
                continue
            for i, r in enumerate(nodes):
                if not r.text:
                    continue
                recs = self._bases(((s, i + 1),))
                rich = imp.names.is_a(r.type, "RichTextLabel")
                self.face = next((x.face for x in recs if x.face), "normal_font") if rich else "font"
                v = self._font(next((x.own[self.face] for x in recs if x.own.get(self.face) is not None), None))
                if v is None:
                    var = next((x.var for x in recs if x.var), "")
                    v = min(self._climb(((s, i + 1),), self._types(r.type, var), frozenset()), default=UNREADABLE)
                if v != UNREADABLE:
                    got.append((s, v))
        self.where = collections.defaultdict(collections.Counter)
        for s, v in got:
            self.where[int(round(v))][s] += 1
        return collections.Counter({k: sum(c.values()) for k, c in self.where.items()})
