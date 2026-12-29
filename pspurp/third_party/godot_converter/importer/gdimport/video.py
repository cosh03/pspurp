"""Video files (VideoStreamTheora .ogv, G3 .webm): the PSP runtime decodes no video. The importer takes one still picture
from the file; VideoStreamPlayer shows it (manifest entry k = "video", runtime engine/node_types.lua)."""
import io
import subprocess

from PIL import Image, ImageStat

EXT = (".ogv", ".webm")
DARK = 8          # mean level (0-255) under which a frame counts as a fade from black


def probe(path):
    """(width, height, duration_s) of the first video stream, or None."""
    import json
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height:format=duration", "-of", "json", path], capture_output=True, text=True, timeout=60)
        d = json.loads(r.stdout or "{}")
        s = d["streams"][0]
        try:
            dur = float(d.get("format", {}).get("duration", 0))
        except ValueError:
            dur = 0.0
        return int(s["width"]), int(s["height"]), dur
    except Exception:                                             # noqa: BLE001
        return None


def frame(path, t, size):
    """The picture at t seconds, scaled to size, or None."""
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", "%.3f" % t, "-i", path, "-frames:v", "1", "-vf", "scale=%d:%d" % size,
                            "-f", "image2pipe", "-c:v", "png", "-"], capture_output=True, timeout=120)
        return Image.open(io.BytesIO(r.stdout)).convert("RGB") if r.stdout else None
    except Exception:                                             # noqa: BLE001
        return None


def still(path, max_w, max_h):
    """(picture, width, height, duration) or None: the first frame, or a later one when the video fades in from black.
    The picture is no larger than the game's viewport (width/height stay the video's own)."""
    p = probe(path)
    if not p:
        return None
    w, h, dur = p
    k = min(1.0, max(max_w / w, max_h / h)) if max_w and max_h else 1.0
    size = max(1, round(w * k)), max(1, round(h * k))
    first = None
    for f in (0, 0.25, 0.5):
        im = frame(path, dur * f, size)
        if im is None:
            continue
        if sum(ImageStat.Stat(im).mean) / 3 >= DARK:
            return im, w, h, dur
        first = first or im
    return (first, w, h, dur) if first else None
