"""The objects of gm7assets/gm8assets -> a GMS 1.4 style project with texture pages, for psp/tools/gmx-compiler."""
import json
import os
import re
from collections import Counter
from types import SimpleNamespace as Rec
from xml.sax.saxutils import escape, quoteattr

from PIL import Image

from .atlas import PAGE, Atlas, save_palette
from .gml import Actions, Constants, clean
from .stream import Budget, FormatError

KINDS = "sounds sprites backgrounds paths scripts fonts timelines objects rooms".split()
FOLDERS = dict(zip(KINDS, "sound sprites background paths scripts fonts timelines objects rooms".split()))
NAME = re.compile(r"[A-Za-z_]\w*", re.ASCII)
NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
DEVICES = {"con", "prn", "aux", "nul", *(f"{d}{i}" for d in ("com", "lpt") for i in range(1, 10))}
TRIGGER = 11
LONGEST_NAME = 200  # resources are named wherever they are used
LONGEST_FILE = 100
MAX_PIXELS = 1 << 32  # of all pictures and of all tiles cut out of backgrounds: work, only the different ones are kept


def plain(value):
    return NOT_XML.sub(" ", str(int(value) if isinstance(value, bool) else value))


def tag(name, value):
    return f"<{name}>{escape(plain(value))}</{name}>"


def attributes(**values):
    return "".join(f" {k}={quoteattr(plain(v))}" for k, v in values.items())


def file_name(path):
    """The last part of a path in the game as a name that is a plain file on every system, or None."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1].rstrip(". ")
    if not name or re.search(r'[\x00-\x1f<>:"|?*]', name) or name.split(".")[0].rstrip().lower() in DEVICES or len(name) > 200:
        return None
    return name


def place_glyphs(glyphs):
    """Rows of glyphs (c, w, h, offset, advance) -> their places, and the width and height of the sheet (powers of two)."""
    width = 256 if sum((w + 1) * (h + 1) for _, w, h, _, _ in glyphs) < 256 * 230 else PAGE
    while width < max((g[1] + 1 for g in glyphs), default=0):
        width *= 2
    x = y = row = 0
    placed = []
    for _, w, h, _, _ in glyphs:
        if x + w + 1 > width:
            x, y, row = 0, y + row, 0
        placed.append((x, y))
        x, row = x + w + 1, max(row, h + 1)
    height = 16
    while height < y + row:
        height *= 2
    return placed, width, height


def name_everything(game):
    """Ids are positions, so free slots get a placeholder. Two resources of one name: code means the first one."""
    for kind in KINDS:
        used, files = set(), set()
        for i, item in enumerate(getattr(game, kind)):
            if item is None:
                item = getattr(game, kind)[i] = Rec(name="", id=i, free=True)
                item.key = f"free_{kind}_{i}"
            else:
                item.free, item.key = False, item.name
                if not NAME.fullmatch(item.name) or item.name in used or len(item.name) > LONGEST_NAME:
                    item.key = re.sub(r"\W", "_", item.name[:LONGEST_NAME], flags=re.ASCII) + f"__{i}"
            used.add(item.key)
            item.file_key = file_key(item.key, i, files)
            files.add(item.file_key.lower())


def file_key(key, i, files):
    """The name of its file. Windows: "Ball" and "ball" are one file, "aux" is none. A name that will not do is cut first and
    numbered then, so it never grows; another number is only wanted once per file there is."""
    def good(name):
        return len(name) <= LONGEST_FILE and name.lower() not in files and name.lower() not in DEVICES
    if good(key):
        return key
    name, n = f"{key[:LONGEST_FILE - 20]}__{i}", 0
    while not good(name):
        n += 1
        name = f"{key[:LONGEST_FILE - 20]}__{i}_{n}"
    return name


class Converter:
    """step(share of the work, text) is called between the parts, stop() inside them; what they raise stops the work.
    The game's pictures are gone afterwards: each is let go once it lies on its page."""

    def __init__(self, game, out, step=None, largest_picture=PAGE, stop=None):
        self.g, self.out, self.atlas = game, out, Atlas(largest_picture)
        self.step = step or (lambda share, text: None)
        self.tick = Budget(0, stop).tick
        self.warnings, self.worked = [], 0
        self.constants = Constants(game.constants)
        self.regions = {"sprites": {}, "tiles": {}, "backgrounds": {}}
        self.extra_scripts = []
        name_everything(game)

    def pixels(self, w, h):
        self.worked += w * h
        if self.worked > MAX_PIXELS:
            raise FormatError("its pictures and tiles are more than such a game can hold")

    def write(self, kind, key, text, ending=None):
        self.tick()
        folder = os.path.join(self.out, FOLDERS[kind])
        os.makedirs(folder, exist_ok=True)
        ending = f".{kind[:-1]}.gmx" if ending is None else ending
        with open(os.path.join(folder, key + ending), "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def key(self, kind, i):
        items = getattr(self.g, kind)
        return items[i].key if 0 <= i < len(items) else ""

    def actions(self, actions, where):
        def script(code):
            self.extra_scripts.append((f"gm_action_{where}_{len(self.extra_scripts)}", code))
            return self.extra_scripts[-1][0]
        self.tick()
        return Actions(actions, self.constants, lambda i: self.key("objects", i) or "noone", script,
                       lambda i: self.key("scripts", i) or "action_missing_script").gml()

    def event(self, actions, where, **attrs):
        return f"<event{attributes(**attrs)}><action>{tag('functionname', '')}<arguments><argument>" \
               f"{tag('string', self.actions(actions, where))}</argument></arguments></action></event>"

    def sounds(self):
        os.makedirs(os.path.join(self.out, "sound", "audio"), exist_ok=True)
        for s in self.g.sounds:
            file = ""
            if not s.free and s.data:
                ext = os.path.splitext(s.file)[1].lower() or s.ext.lower()
                file = s.file_key + (ext if re.fullmatch(r"\.\w{1,4}", ext) else ".wav")
                with open(os.path.join(self.out, "sound", "audio", file), "wb") as f:
                    f.write(s.data)
                s.data = None
            volume = 1 if s.free else s.volume
            self.write("sounds", s.file_key, f"<sound>{tag('kind', 0)}{tag('data', file)}<volume>{tag('volume', volume)}</volume>"
                       f"{tag('effects', 0 if s.free else s.effects)}{tag('preload', 0 if s.free else s.preload)}</sound>")

    def sprites(self):
        os.makedirs(os.path.join(self.out, "sprites", "images"), exist_ok=True)
        for number, s in enumerate(self.g.sprites):
            if number % 50 == 0:
                self.step(0.7 * number / len(self.g.sprites), "Sprites")
            if s.free:
                self.write("sprites", s.file_key, f"<sprite>{tag('colkind', 1)}{tag('width', 1)}{tag('height', 1)}<frames/></sprite>")
                self.regions["sprites"][s.key] = []
                continue
            regions, frames, masks = [], [], getattr(s, "masks", [])
            for i, frame in enumerate(s.frames):
                self.tick()
                s.frames[i] = None
                self.pixels(*(frame or (s.width, s.height))[:2])
                w, h, pixels = frame or (s.width, s.height, bytes(s.width * s.height * 4))
                image = Image.frombytes("RGBA", (w, h), pixels, "raw", "BGRA")
                regions.append(self.atlas.add(image, s.key))
                name = f"images/{s.file_key}_{i}.png"
                if s.precise:
                    if masks:  # GameMaker 8 keeps them apart from the pictures: here a picture as solid as the mask
                        solid = Image.frombytes("L", (w, h), masks[i if len(masks) > 1 else 0][6])
                        image = Image.merge("LA", (Image.new("L", (w, h), 255), solid))
                    image.save(os.path.join(self.out, "sprites", name), compress_level=1)
                frames.append(f"<frame{attributes(index=i)}>{name}</frame>")
            self.regions["sprites"][s.key] = regions
            # GameMaker 6/7 always has a mask per picture
            self.write("sprites", s.file_key, "<sprite>" + "".join(tag(k, v) for k, v in dict(
                type=0, xorig=s.xorigin, yorigin=s.yorigin, colkind=0 if s.precise else 1, coltolerance=0, sepmasks=1,
                bboxmode=s.bbox_mode, bbox_left=s.left, bbox_right=s.right, bbox_top=s.top, bbox_bottom=s.bottom,
                width=s.width, height=s.height).items()) + "<frames>" + "".join(frames) + "</frames></sprite>")

    def backgrounds(self):
        images = {}
        for b in self.g.backgrounds:
            self.write("backgrounds", b.file_key, "<background/>")
            if not b.free and b.picture:
                (w, h, pixels), b.picture = b.picture, None
                images[b.id] = Image.frombytes("RGBA", (w, h), pixels, "raw", "BGRA")
                self.regions["backgrounds"][b.key] = self.atlas.add(images[b.id], b.key) + [w, h]
        tiles = {(t.background, t.left, t.top, t.width, t.height) for m in self.g.rooms if not m.free for t in m.tiles}
        for i, x, y, w, h in sorted(tiles):
            self.tick()
            if i in images and 0 < w < 4096 and 0 < h < 4096:
                self.pixels(w, h)
                self.regions["tiles"][f"{self.key('backgrounds', i)}_{x}_{y}_{w}_{h}"] = \
                    self.atlas.add(images[i].crop((x, y, x + w, y + h)), "tile") + [w, h]

    def paths(self):
        for p in self.g.paths:
            p = Rec(file_key=p.file_key, smooth=False, closed=False, precision=4, points=[]) if p.free else p
            self.write("paths", p.file_key, f"<path>{tag('kind', p.smooth)}{tag('closed', p.closed)}{tag('precision', p.precision)}"
                       "<points>" + "".join(tag("point", f"{x},{y},{v}") for x, y, v in p.points) + "</points></path>")

    def scripts(self):
        for s in self.g.scripts:
            self.write("scripts", s.file_key + ".gml", "" if s.free else clean(s.code, self.constants), "")

    def fonts(self):
        for f in self.g.fonts:
            if f.free:
                self.write("fonts", f.file_key, "<font/>")
                continue
            sheet = Image.frombytes("L", (f.width, f.height), f.pixels)
            glyphs = [(c, *f.glyphs[c]) for c in range(max(f.first, 0), min(f.last, 255) + 1)]
            glyphs = [g for g in glyphs if g[3] > 0 and g[4] > 0]
            if sum(g[3] * g[4] for g in glyphs) > 4 * f.width * f.height + (1 << 16):  # crop() makes a picture of any size
                raise FormatError(f"{plain(f.key)}: its letters are larger than their picture")
            for i, (c, gx, gy, w, h, advance, offset) in enumerate(glyphs):
                # Empty borders away, except above (a glyph has no y offset). The first one keeps the line height.
                left, _, right, bottom = sheet.crop((gx, gy, gx + w, gy + h)).getbbox() or (0, 0, 1, 1)
                glyphs[i] = (c, gx + left, gy, right - left, bottom if i else h, offset + left, advance)
            # placed again, row by row: GameMaker's own sheets can be wider than a PSP texture
            pictures = [sheet.crop((gx, gy, gx + w, gy + h)) for _, gx, gy, w, h, _, _ in glyphs]
            glyphs = [(c, *g) for c, _, _, *g in glyphs]
            scale = 1
            while True:
                placed, width, height = place_glyphs(glyphs)
                if width <= PAGE and height <= PAGE:
                    break
                # too much for one texture: letters in half size, drawn at double size
                scale *= 2
                glyphs = [(c, (w + 1) // 2, (h + 1) // 2, round(offset / 2), round(advance / 2)) for c, w, h, offset, advance in glyphs]
                pictures = [p.resize(g[1:3], Image.Resampling.BOX) for p, g in zip(pictures, glyphs)]
            image, xml = Image.new("RGBA", (width, height), (255, 255, 255, 0)), []
            for alpha, (c, w, h, offset, advance), (x, y) in zip(pictures, glyphs, placed):
                image.paste(Image.merge("RGBA", [Image.new("L", (w, h), 255)] * 3 + [alpha]), (x, y))
                xml.append(f"<glyph{attributes(character=c, x=x, y=y, w=w, h=h, shift=advance, offset=offset)}/>")
            self.write("fonts", f.file_key, f"<font>{tag('name', f.font)}{tag('size', f.size)}{tag('bold', f.bold)}"
                       f"{tag('italic', f.italic)}{tag('scaleX', scale)}{tag('scaleY', scale)}{tag('image', f.file_key + '.png')}<glyphs>" + "".join(xml) + "</glyphs></font>")
            save_palette(image, {c for _, c in image.getcolors(256)}, os.path.join(self.out, "fonts", f.file_key + ".png"))

    def timelines(self):
        for t in self.g.timelines:
            moments = [] if t.free else [self.event(a, f"{t.key}_{at}", step=at) for at, a in sorted(t.moments, key=lambda m: m[0])]
            self.write("timelines", t.file_key, "<timeline>" + "".join(moments) + "</timeline>")

    def objects(self):
        for o in self.g.objects:
            if o.free:
                self.write("objects", o.file_key, f"<object>{tag('visible', 0)}<events/></object>")
                continue
            events = []
            for event, sub, actions in o.events:
                if event == TRIGGER:
                    self.warnings.append(f"{o.key}: a trigger event is left out")
                    continue
                attrs = dict(eventtype=event, enumb=sub)
                if event == 4:
                    if not self.key("objects", sub):
                        continue
                    attrs = dict(eventtype=event, ename=self.key("objects", sub))
                events.append(self.event(actions, f"{o.key}_{event}_{sub}", **attrs))
            self.write("objects", o.file_key, "<object>" + "".join(tag(k, v) for k, v in dict(
                spriteName=self.key("sprites", o.sprite), maskName=self.key("sprites", o.mask), solid=o.solid, visible=o.visible,
                depth=o.depth, persistent=o.persistent, parentName=self.key("objects", o.parent)).items())
                + "<events>" + "".join(events) + "</events></object>")

    def rooms(self):
        for m in self.g.rooms:
            if m.free:
                self.write("rooms", m.file_key, f"<room>{tag('width', 1)}{tag('height', 1)}{tag('speed', 30)}<instances/><tiles/></room>")
                continue
            xml = ["<room>", *(tag(k, v) for k, v in dict(
                caption=m.caption, width=m.width, height=m.height, speed=m.speed, persistent=m.persistent, colour=m.color,
                showcolour=m.show_color, code=clean(m.code, self.constants), enableViews=m.views_enabled).items())]
            xml += ["<backgrounds>", *(f"<background{attributes(visible=b.visible, foreground=b.foreground, name=self.key('backgrounds', b.background), x=b.x, y=b.y, htiled=b.htiled, vtiled=b.vtiled, hspeed=b.hspeed, vspeed=b.vspeed, stretch=b.stretch)}/>"
                    for b in m.backgrounds), "</backgrounds><views>"]
            xml += [f"<view{attributes(visible=w.visible, objName=self.key('objects', w.follow), xview=w.x, yview=w.y, wview=w.w, hview=w.h, xport=w.px, yport=w.py, wport=w.pw, hport=w.ph, hborder=w.hborder, vborder=w.vborder, hspeed=w.hspeed, vspeed=w.vspeed)}/>"
                    for w in m.views]
            xml += ["</views><instances>"]
            for i in m.instances:
                if self.key("objects", i.object):
                    xml.append(f"<instance{attributes(objName=self.key('objects', i.object), id=i.id, x=i.x, y=i.y, code=clean(i.code, self.constants), **i.look)}/>")
            xml += ["</instances><tiles>"]
            for t in m.tiles:
                name = self.key("backgrounds", t.background)
                if f"{name}_{t.left}_{t.top}_{t.width}_{t.height}" in self.regions["tiles"]:
                    xml.append(f"<tile{attributes(bgName=name, id=t.id, x=t.x, y=t.y, w=t.width, h=t.height, xo=t.left, yo=t.top, depth=t.depth, **t.look)}/>")
            self.write("rooms", m.file_key, "".join(xml) + "</tiles></room>")

    def extension_scripts(self):
        """Functions of extension packages become scripts that call the library."""
        for e in self.g.extensions:
            for f in e.files:
                self.constants.update(f.constants)
                for fn in f.functions:
                    self.tick()
                    if f.kind == 1 and len(f.name) <= 260 and NAME.fullmatch(fn.name) and len(fn.name) <= 100 and fn.args <= 16:
                        types = ["ty_string" if t == 1 else "ty_real" for t in [fn.result, *fn.arg_types[:max(fn.args, 0)]]]
                        args = "".join(f", argument{i}" for i in range(max(fn.args, 0)))
                        self.extra_scripts.append((fn.name, f"return external_call(external_define({json.dumps(f.name)}, "
                                                   f"{json.dumps(fn.external)}, dll_cdecl, {types[0]}, {len(types) - 1}"
                                                   f"{''.join(', ' + t for t in types[1:])}){args});"))
                    else:
                        self.warnings.append(f"extension {e.name[:100]}: {fn.name[:100]} is not a library function, left out")

    def project(self, name):
        self.extension_scripts()
        for kind in KINDS:
            if kind != "sprites":
                self.step(0.7 if kind != "sounds" else 0, kind.capitalize())
            getattr(self, kind)()
        self.step(0.8, "Texture pages")
        names = {kind: [(item.key, item.file_key) for item in getattr(self.g, kind)] for kind in KINDS}
        for i, (key, code) in enumerate(self.extra_scripts):
            self.write("scripts", f"{i}.gml", code, "")  # no resource is called a number
            names["scripts"].append((key, str(i)))
        xml = ["<assets>"]
        for kind in KINDS:
            ending = ".gml" if kind == "scripts" else ""
            xml.append(f"<{kind}>" + "".join(
                f"<{kind[:-1]}{attributes(name=key) if key != file else ''}>{FOLDERS[kind]}/{file}{ending}</{kind[:-1]}>"
                for key, file in names[kind]) + f"</{kind}>")
        xml.append("<legacy" + attributes(version=self.g.gm_version, gameid=self.g.game_id, lastinstance=self.g.last_instance,
                                          lasttile=self.g.last_tile) + ">")
        xml += [tag("nextroom", self.key("rooms", i)) for i in self.g.room_order]
        with open(os.path.join(self.out, name + ".project.gmx"), "w", encoding="utf-8") as f:
            f.write("\n".join(xml) + "</legacy></assets>")
        pages = self.atlas.save(self.out, self.tick)
        with open(os.path.join(self.out, "atlas.json"), "w") as f:
            json.dump({"pages": pages, **{k: {n: self.region(r) if k != "sprites" else [self.region(x) for x in r]
                                              for n, r in v.items()} for k, v in self.regions.items()}}, f)

    def included(self, folder):
        """The game's own files, all beside each other. -> their names"""
        names, taken = [], {n.lower() for n in os.listdir(folder)}
        for item in self.g.included:
            if not item.data:
                continue
            name = file_name(item.file)
            if not name or name.lower() in taken:
                self.warnings.append(f"included file {plain(item.file)!r}: a name that cannot be used, left out")
                continue
            taken.add(name.lower())
            names.append(name)
            with open(os.path.join(folder, name), "wb") as f:
                f.write(item.data)
        return names

    @staticmethod
    def region(r):
        keys = ("Page", "X", "Y", "W", "H", "OffsetX", "OffsetY", "DrawnW", "DrawnH", "FullW", "FullH")
        return dict(zip(keys, r))


def summary(g):
    """Counts only: nothing of the game's content."""
    count = {k: sum(x is not None for x in getattr(g, k)) for k in KINDS}
    actions = [a for o in g.objects if o for _, _, al in o.events for a in al]
    count.update(gm_version=g.gm_version / 100, frames=sum(len(s.frames) for s in g.sprites if s),
                 events=sum(len(o.events) for o in g.objects if o), actions=len(actions),
                 code_actions=sum(a.kind == 7 for a in actions), instances=sum(len(m.instances) for m in g.rooms if m),
                 tiles=sum(len(m.tiles) for m in g.rooms if m), rooms_in_order=len(g.room_order),
                 extensions=len(g.extensions), triggers=sum(t is not None for t in g.triggers), constants=len(g.constants), included=len(g.included),
                 room_speeds=dict(Counter(m.speed for m in g.rooms if m)))
    return count

