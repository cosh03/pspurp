"""Pictures stored inside scenes and .tres files: PortableCompressedTexture2D `_data` (4.x: 20-byte header, then per mipmap a
length and a WebP/PNG file), Image `data` ({width, height, format, mipmaps, data}) and the ImageTexture around one. They
become import-made textures (importer.gen_tex, prop __baked); the bytes stay out of the Lua."""
import io
import struct

from PIL import Image

from common.variant import GDict, Packed

# Image.Format name -> (bytes per pixel, PIL raw mode, PIL mode)
FORMATS = {"Lum8": (1, "L", "L"), "L8": (1, "L", "L"), "LumAlpha8": (2, "LA", "LA"), "LA8": (2, "LA", "LA"), "R8": (1, "L", "R"),
           "Red8": (1, "L", "R"), "RG8": (2, "LA", "RG"), "RedGreen": (2, "LA", "RG"), "RGB8": (3, "RGB", "RGB"), "RGBA8": (4, "RGBA", "RGBA")}
MAX_SIDE, MAX_PX = 16384, 1 << 26     # Image.MAX_WIDTH; 64 Mpx: far over what any PSP game can show, under PIL's bomb limit


def check_size(w, h, what="picture"):
    """Every size a project file names passes here before anything is allocated or drawn for it -> (w, h) as ints."""
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and 1 <= v <= MAX_SIDE for v in (w, h)) or w * h > MAX_PX:
        raise ValueError("%s size %.40sx%.40s is not possible" % (what, w, h))
    return int(w), int(h)


MODES = ("lossless", "lossy", "Basis Universal", "S3TC", "ETC2", "BPTC", "ASTC")


def _bytes(v):
    if isinstance(v, Packed):
        v = v.values
    if isinstance(v, (bytes, bytearray)):
        return bytes(v)
    if isinstance(v, (list, tuple)):
        return bytes(int(x) & 255 for x in v)
    return b""


def portable(data):
    """PIL RGBA image of a PortableCompressedTexture2D's _data. ValueError: not decodable here."""
    b = _bytes(data)
    if len(b) < 24:
        raise ValueError("no picture data")
    mode, _, _, _, w, h = struct.unpack_from("<HHIIII", b)
    if mode > 1:
        raise ValueError("%s data is not decoded" % (MODES[mode] if mode < len(MODES) else "mode %d" % mode))
    check_size(w, h)
    n = struct.unpack_from("<I", b, 20)[0]
    if n > len(b) - 24:
        raise ValueError("%d picture bytes, header says %d" % (len(b) - 24, n))
    b = b[24:24 + n]
    im = Image.open(io.BytesIO(b[4:] if b[:4] == b"PNG " else b), formats=("PNG", "WEBP"))   # Godot's packed PNG has a tag before it
    if im.size != (w, h):                             # before the pixels are decoded
        raise ValueError("picture is %dx%d, header says %dx%d" % (im.size + (w, h)))
    return im.convert("RGBA")


def floats(data, comps=2):
    """The first `comps` values of every pixel of an RGFloat / RGBFloat / RGBAFloat Image `data` dictionary, flat; None: another format."""
    d = data.to_dict() if isinstance(data, GDict) else dict(data or {})
    n = {"RGFloat": 2, "RGBFloat": 3, "RGBAFloat": 4}.get(str(d.get("format", "")))
    if n is None:
        return None
    b = _bytes(d.get("data"))
    px = min(len(b) // (4 * n), int(d.get("width", 0)) * int(d.get("height", 0)))
    v = struct.unpack("<%df" % (px * n), b[:px * n * 4])
    return [v[i * n + k] for i in range(px) for k in range(comps)]


def image(data):
    """PIL RGBA image of an Image's `data` dictionary (list of pairs or dict)."""
    d = data.to_dict() if isinstance(data, GDict) else dict(data or {})
    w, h, fmt, b = d.get("width", 0), d.get("height", 0), str(d.get("format", "")), _bytes(d.get("data"))
    if not w or not h:
        raise ValueError("empty image")
    w, h = check_size(w, h)
    f = FORMATS.get(fmt)
    if f is None:
        raise ValueError("format %s is not decoded" % fmt)
    n = w * h * f[0]
    if len(b) < n:
        raise ValueError("%d bytes for %dx%d %s" % (len(b), w, h, fmt))
    im = Image.frombytes(f[1], (w, h), b[:n])
    if f[2] in ("R", "RG"):
        z = Image.new("L", (w, h))
        im = Image.merge("RGB", (im, z, z) if f[2] == "R" else im.split() + (z,))
    return im.convert("RGBA")
