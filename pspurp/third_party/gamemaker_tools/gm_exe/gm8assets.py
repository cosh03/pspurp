"""The resources of a GameMaker 8.0 / 8.1 game, as the same plain objects gm7assets.py makes.

What differs from GameMaker 7: every resource is a zlib block of its own, pictures hold their transparency, sprites hold their
collision masks, constants and triggers stand between the resources, 8.1 rooms can scale, colour and turn what they place.
"""
from types import SimpleNamespace as Rec

from .gm7assets import (picture_size, read_extensions, read_information, read_library_code, read_path, read_room,
                        read_room_order, read_timeline, read_object, slots)

WHITE = 0xFFFFFFFF


def blocks(r, kind, versions=(800,)):
    """version, number, then per slot one zlib block -> a Reader over each"""
    r.where = kind
    r.version(f"list of {kind}", *versions)
    for i in range(slots(r, kind, 12)):
        r.where = f"{kind} {i}"
        yield i, r.inside(r.blob("record"))
    r.where = f"after {kind}"


def resources(r, kind, read):
    """Free slots stay None: ids are positions."""
    out = []
    for i, block in blocks(r, kind):
        if not block.flag():
            out.append(None)
            continue
        name = block.text()
        item = read(block)
        item.name, item.id = name, i
        out.append(item)
    return out


def pixels(r, what, w, h):
    picture_size(r, what, w, h)
    size = r.i32()
    if size != w * h * 4:
        r.fail(f"{what}: {size} bytes for {w}x{h} pixels")
    return w, h, r.take(size)


def read_sound(r):
    r.version("sound", 800)
    s = Rec(kind=r.i32(), ext=r.text(), file=r.text(), data=None)
    if r.flag():
        s.data = r.take(r.i32())
    s.effects, s.volume, s.pan, s.preload = r.i32(), r.f64(), r.f64(), r.flag()
    return s


def read_mask(r):
    """-> (width, height, left, right, top, bottom, one byte 0 or 255 per pixel)"""
    r.version("collision mask", 800)
    w, h, left, right, bottom, top = r.ints(6)
    picture_size(r, "collision mask", w, h)
    raw = r.take(4 * w * h)
    # a pixel counts when any of its four bytes is set
    lanes = [int.from_bytes(raw[k::4], "little") for k in range(4)]
    if lanes[1] | lanes[2] | lanes[3]:
        lanes[0] |= lanes[1] | lanes[2] | lanes[3]
    solid = bytes([0]) + b"\xff" * 255
    return w, h, left, right, top, bottom, lanes[0].to_bytes(w * h, "little").translate(solid)


def full_box(mask):
    """Is every pixel of the box solid (a mask of the kind rectangle)?"""
    w, h, left, right, top, bottom, data = mask
    if not (0 <= left <= right < w and 0 <= top <= bottom < h):
        return False
    row = b"\xff" * (right - left + 1)
    return data.count(b"\xff") == len(row) * (bottom - top + 1) and all(
        data[y * w + left:y * w + right + 1] == row for y in range(top, bottom + 1))


def read_sprite(r):
    v = r.version("sprite", 800, 810)
    s = Rec(xorigin=r.i32(), yorigin=r.i32(), frames=[], masks=[], bbox_mode=0, precise=False)
    s.width = s.height = 1
    s.left = s.right = s.top = s.bottom = 0
    for i in range(r.count("pictures", 16)):
        r.version("picture", 800)
        s.frames.append(pixels(r, f"picture {i}", r.i32(), r.i32()))
    if not s.frames:
        return s
    s.width, s.height = s.frames[0][:2]
    if v > 800:
        r.i32()  # kind of mask: the mask itself follows
    s.masks = [read_mask(r) for _ in range(len(s.frames) if r.flag() else 1)]
    for m in s.masks:
        if m[:2] != (s.width, s.height):
            r.fail(f"collision mask of {m[0]}x{m[1]} pixels for a sprite of {s.width}x{s.height}")
    boxes = [m[2:6] for m in s.masks if 255 in m[6]] or [(0, 0, 0, 0)]
    s.left, s.top = min(b[0] for b in boxes), min(b[2] for b in boxes)
    s.right, s.bottom = max(b[1] for b in boxes), max(b[3] for b in boxes)
    s.precise = not all(m[2:6] == s.masks[0][2:6] and full_box(m) for m in s.masks)
    return s


def read_background(r):
    r.version("background", 710)
    r.version("picture", 800)
    w, h = r.i32(), r.i32()
    return Rec(width=w, height=h, picture=pixels(r, "picture", w, h) if w > 0 and h > 0 else None)


def read_script(r):
    r.version("script", 800)
    return Rec(code=r.text())


def read_font(r):
    r.version("font", 800)
    f = Rec(font=r.text(), size=r.i32(), bold=r.flag(), italic=r.flag(), first=r.i32() & 0xFFFF, last=r.i32())
    table = r.ints(256 * 6)
    f.glyphs = [tuple(table[i:i + 6]) for i in range(0, len(table), 6)]
    f.width, f.height, size = r.ints(3)
    picture_size(r, "character map", f.width, f.height, 0)
    if size != f.width * f.height:
        r.fail(f"character map of {f.width}x{f.height} in {size} bytes")
    f.pixels = r.take(size)
    return f


def read_trigger(r):
    r.version("trigger", 800)
    return Rec(name=r.text(), code=r.text(), moment=r.i32(), constant=r.text())


def read_included(r):
    r.version("included file", 800)
    f = Rec(file=r.text(), source=r.text(), original=r.flag(), size=r.i32(), data=None)
    if r.flag() and f.original:
        f.data = r.take(r.i32())
    f.export, f.folder, f.overwrite, f.free, f.remove = r.i32(), r.text(), r.flag(), r.flag(), r.flag()
    return f


def read_game(gm_version, settings, r):
    g = Rec(gm_version=gm_version, settings=settings)
    r.where = "game header"
    g.pro, g.game_id, g.guid = r.flag(), r.u32(), r.take(16)
    g.extensions = read_extensions(r)
    g.triggers = [read_trigger(b) if b.flag() else None for _, b in blocks(r, "triggers")]
    r.where = "constants"
    r.version("list of constants", 800)
    g.constants = settings["constants"] = [(r.text(), r.text()) for _ in range(r.count("constants", 8))]
    g.sounds = resources(r, "sounds", read_sound)
    g.sprites = resources(r, "sprites", read_sprite)
    g.backgrounds = resources(r, "backgrounds", read_background)
    g.paths = resources(r, "paths", read_path)
    g.scripts = resources(r, "scripts", read_script)
    g.fonts = resources(r, "fonts", read_font)
    g.timelines = resources(r, "timelines", read_timeline)
    g.objects = resources(r, "objects", read_object)
    g.rooms = resources(r, "rooms", read_room)
    r.where = "last numbers"
    g.last_instance, g.last_tile = r.i32(), r.i32()
    g.included = [read_included(b) for _, b in blocks(r, "included files")]
    r.where = "game information"
    r.version("game information", 800)
    g.information = read_information(r.inside(r.blob("text")))
    g.library_code = read_library_code(r)
    g.room_order = read_room_order(r, g.rooms)
    g.trailing = len(r.data) - r.pos
    return g
