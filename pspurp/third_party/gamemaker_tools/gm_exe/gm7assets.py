"""The resources of a GameMaker 6/7 game as plain Python objects."""
from types import SimpleNamespace as Rec

from .gm7exe import inverse_swap_table
from .stream import FormatError

MAX_SIDE, MAX_PIXELS = 1 << 14, 1 << 26  # of one picture
MAX_SLOTS = 1 << 16  # ids of one kind, free ones too: each becomes a file of the project
SCRIPT_SEED = 12345


def script_text(r):
    """GM 7 hides script text once more: zlib over a length-prefixed string in the bytes of a fixed swap table."""
    if r.data[r.pos + 4:r.pos + 5] != b"\x78":
        return r.text()
    plain = r.inside(r.blob("script text", 1 << 24).translate(inverse_swap_table(SCRIPT_SEED)))
    text = plain.text()
    if plain.pos != len(plain.data):
        plain.fail("script text does not end where its length says")
    return text


def picture_size(r, what, w, h, least=1):
    if not (least <= w <= MAX_SIDE and least <= h <= MAX_SIDE and w * h <= MAX_PIXELS):
        r.fail(f"{what} of {w}x{h} pixels")
    return w, h


def slots(r, kind, smallest=4):
    n = r.count(kind, smallest)
    if n > MAX_SLOTS:
        r.fail(f"{n} {kind} are more than a game can hold")
    return n


def resources(r, kind, versions, read):
    """version, number, then per slot: exists?, name, record. Free slots stay None: ids are positions."""
    r.where = kind
    r.version(f"list of {kind}", *versions)
    out = []
    for i in range(slots(r, kind)):
        r.budget.tick()
        r.where = f"{kind} {i}"
        if not r.flag():
            out.append(None)
            continue
        name = r.text()
        item = read(r)
        item.name, item.id = name, i
        out.append(item)
    r.where = f"after {kind}"
    return out


def picture(r, what):
    """540, exists?, width, height, zlib BGRA -> (w, h, bgra) or None"""
    r.version(what, 540)
    if not r.flag():
        return None
    w, h = picture_size(r, what, r.i32(), r.i32())
    pixels = r.blob(what, w * h * 4)
    if len(pixels) != w * h * 4:
        r.fail(f"{what}: {len(pixels)} bytes for {w}x{h} pixels")
    return w, h, pixels


def read_sound(r):
    r.version("sound", 440, 600)
    s = Rec(kind=r.i32(), ext=r.text(), file=r.text(), data=None)
    if r.flag():
        s.data = r.blob("sound data")
    s.effects, s.volume, s.pan, s.preload = r.i32(), r.f64(), r.f64(), r.flag()
    return s


def read_sprite(r):
    r.version("sprite", 542)
    s = Rec(width=r.i32(), height=r.i32())
    s.left, s.right, s.bottom, s.top = r.ints(4)
    s.transparent, s.smooth, s.preload = r.flag(), r.flag(), r.flag()
    s.bbox_mode, s.precise = r.i32(), r.flag()
    s.xorigin, s.yorigin = r.i32(), r.i32()
    s.frames = [picture(r, f"picture {i}") for i in range(r.count("pictures", 8))]
    if s.frames:
        picture_size(r, "sprite", s.width, s.height, 0)
    return s


def read_background(r):
    r.version("background", 543)
    b = Rec(width=r.i32(), height=r.i32(), transparent=r.flag(), smooth=r.flag(), preload=r.flag())
    b.picture = picture(r, "picture") if r.flag() else None
    return b


def read_path(r):
    r.version("path", 530)
    p = Rec(smooth=r.flag(), closed=r.flag(), precision=r.i32())
    p.points = [(r.f64(), r.f64(), r.f64()) for _ in range(r.count("points", 24))]
    return p


def read_script(r):
    r.version("script", 400)
    return Rec(code=script_text(r))


def read_font(r):
    r.version("font", 540)
    f = Rec(font=r.text(), size=r.i32(), bold=r.flag(), italic=r.flag(), first=r.i32(), last=r.i32())
    # per character: x, y, width, height, advance, offset
    table = r.ints(256 * 6)
    f.glyphs = [tuple(table[i:i + 6]) for i in range(0, len(table), 6)]
    f.width, f.height = picture_size(r, "character map", r.i32(), r.i32(), 0)
    f.pixels = r.blob("character map", f.width * f.height)
    if len(f.pixels) != f.width * f.height:
        r.fail("character map has the wrong size")
    return f


def read_action(r):
    r.version("action", 440)
    a = Rec(library=r.i32(), id=r.i32(), kind=r.i32(), may_relative=r.flag(), question=r.flag(), applies=r.flag(),
            type=r.i32(), function=r.text(), code=r.text())
    used, kinds = r.i32(), r.ints(r.count("argument kinds", weight=1))
    a.who, a.relative = r.i32(), r.flag()
    a.args = [r.text() for _ in range(r.count("arguments", weight=1))]
    a.negate = r.flag()
    if not 0 <= used <= min(len(kinds), len(a.args)):
        r.fail(f"action uses {used} of {len(a.args)} arguments")
    a.args, a.arg_kinds = a.args[:used], kinds[:used]
    return a


def read_actions(r):
    r.version("event", 400)
    return [read_action(r) for _ in range(r.count("actions", 40))]


def read_timeline(r):
    r.version("timeline", 500)
    return Rec(moments=[(r.i32(), read_actions(r)) for _ in range(r.count("moments", 12))])


def read_object(r):
    r.version("object", 430)
    o = Rec(sprite=r.i32(), solid=r.flag(), visible=r.flag(), depth=r.i32(), persistent=r.flag(),
            parent=r.i32(), mask=r.i32(), events=[])
    types = r.i32()
    if not 0 <= types <= 11:
        r.fail(f"{types} event types")
    for event in range(types + 1):
        while (sub := r.i32()) != -1:
            r.budget.records(1, f"{r.where}, events")
            o.events.append((event, sub, read_actions(r)))
    return o


def read_room(r):
    """520 to 541: GameMaker 6 and 7 (8.0 as well); 810, 811: GameMaker 8.1, which can scale, colour and turn."""
    v = r.version("room", 520, 541, 810, 811)
    m = Rec(caption=r.text(), width=r.i32(), height=r.i32(), speed=r.i32(), persistent=r.flag(), color=r.i32(),
            show_color=bool(r.i32() & 1) if v > 541 else r.flag(), code=r.text(), backgrounds=[], views=[], instances=[], tiles=[])
    for _ in range(r.count("backgrounds", 40)):
        b = Rec(visible=r.flag(), foreground=r.flag(), background=r.i32(), x=r.i32(), y=r.i32(), htiled=r.flag(),
                vtiled=r.flag(), hspeed=r.i32(), vspeed=r.i32(), stretch=r.flag())
        m.backgrounds.append(b)
    m.views_enabled = r.flag()
    for _ in range(r.count("views", 48)):
        w = Rec(visible=r.flag())
        w.x, w.y, w.w, w.h, w.px, w.py = r.ints(6)
        w.pw, w.ph = r.ints(2) if v > 520 else (w.w, w.h)
        w.hborder, w.vborder, w.hspeed, w.vspeed, w.follow = r.ints(5)
        m.views.append(w)
    for _ in range(r.count("instances", 20)):
        m.instances.append(Rec(x=r.i32(), y=r.i32(), object=r.i32(), id=r.i32(), code=r.text(), look=read_look(r, v)))
    for _ in range(r.count("tiles", 36)):
        t = Rec()
        t.x, t.y, t.background, t.left, t.top, t.width, t.height, t.depth, t.id = r.ints(9)
        t.look = read_look(r, min(v, 810))
        m.tiles.append(t)
    return m


def read_look(r, version):
    """Only what differs from "as it is": the project then says no more than GameMaker 7's."""
    look = {}
    if version >= 810:
        x, y, color = r.f64(), r.f64(), r.u32()
        look = {k: v for k, v, usual in (("scaleX", x, 1), ("scaleY", y, 1), ("colour", color, 0xFFFFFFFF)) if v != usual}
    if version >= 811 and (angle := r.f64()):
        look["rotation"] = angle
    return look


def read_extension(r):
    """Laid out as in GameMaker 8 programs; the packed files themselves are skipped."""
    r.version("extension", 700)
    e = Rec(name=r.text(), folder=r.text(), files=[])
    for _ in range(r.count("extension files", 28)):
        r.version("extension file", 700)
        f = Rec(name=r.text(), kind=r.i32(), init=r.text(), final=r.text(), functions=[], constants=[])
        for _ in range(r.count("extension functions", 96)):
            r.version("extension function", 700)
            fn = Rec(name=r.text(), external=r.text(), convention=r.i32(), id=r.i32(), args=r.i32())
            fn.arg_types, fn.result = r.ints(17), r.i32()
            f.functions.append(fn)
        for _ in range(r.count("extension constants", 12)):
            r.version("extension constant", 700)
            f.constants.append((r.text(), r.text()))
        e.files.append(f)
    r.take(r.i32())
    return e


def read_extensions(r):
    r.where = "extensions"
    r.version("list of extensions", 700)
    return [read_extension(r) for _ in range(r.count("extensions", 24))]


def read_included(r):
    r.version("included file", 620)
    f = Rec(file=r.text(), source=r.text(), original=r.flag(), size=r.i32(), data=None)
    if r.flag():
        f.data = r.take(r.i32())
    f.export, f.folder, f.overwrite, f.free, f.remove = r.i32(), r.text(), r.flag(), r.flag(), r.flag()
    return f


def read_information(r):
    return Rec(color=r.i32(), mimic=r.flag(), caption=r.text(), box=r.ints(4), border=r.flag(), sizeable=r.flag(),
               stayontop=r.flag(), freeze=r.flag(), text=r.text())


def read_library_code(r):
    r.where = "library code"
    r.version("library code", 500)
    return [r.text() for _ in range(r.count("library scripts", weight=1))]


def read_room_order(r, rooms):
    r.where = "room order"
    r.version("room order", 540, 700)
    order = [r.i32() for _ in range(r.count("rooms", weight=1))]
    for i in order:
        if not (0 <= i < len(rooms) and rooms[i]):
            raise FormatError(f"room order names room {i}, which does not exist")
    return order


def read_game(gm_version, settings, r):
    g = Rec(gm_version=gm_version, settings=settings, constants=settings["constants"], triggers=[])
    r.where = "game header"
    g.pro, g.game_id, g.guid = r.flag(), r.u32(), r.take(16)
    g.extensions = read_extensions(r) if gm_version >= 700 else []
    g.sounds = resources(r, "sounds", (400,), read_sound)
    g.sprites = resources(r, "sprites", (400,), read_sprite)
    g.backgrounds = resources(r, "backgrounds", (400,), read_background)
    g.paths = resources(r, "paths", (420,), read_path)
    g.scripts = resources(r, "scripts", (400,), read_script)
    g.fonts = resources(r, "fonts", (440, 540), read_font)
    g.timelines = resources(r, "timelines", (500,), read_timeline)
    g.objects = resources(r, "objects", (400,), read_object)
    g.rooms = resources(r, "rooms", (420,), read_room)
    g.last_instance, g.last_tile = r.i32(), r.i32()
    r.where = "included files"
    r.version("list of included files", 620)
    g.included = [read_included(r) for _ in range(r.count("included files", 32))]
    r.where = "game information"
    r.version("game information", 430, 600, 620)
    g.information = read_information(r)
    g.library_code = read_library_code(r)
    g.room_order = read_room_order(r, g.rooms)
    g.trailing = len(r.data) - r.pos
    return g
