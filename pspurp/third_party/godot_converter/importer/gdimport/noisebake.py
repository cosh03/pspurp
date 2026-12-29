"""NoiseTexture2D (4.x) / NoiseTexture (3.x) baked to a picture at import with the runtime's own noise code: `gdlua
runtime/tools/noisebake.lua` (gdlua is the host Lua that also compiles the game's bytecode). No gdlua, or one without the
noise library: nothing is baked and gdrt makes the picture itself at its first draw (engine/noisetex.lua)."""
import math
import os
import shutil
import subprocess
import tempfile

from PIL import Image

from . import embedtex, gradients

TYPES = ("NoiseTexture2D", "NoiseTexture")
GDLUA = None                       # gdconvert sets the tool it found
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NOISE4 = {"noise_type": 1, "seed": 0, "frequency": 0.01, "fractal_type": 1, "fractal_octaves": 5, "fractal_lacunarity": 2.0,
          "fractal_gain": 0.5, "fractal_weighted_strength": 0.0, "fractal_ping_pong_strength": 2.0, "cellular_distance_function": 0,
          "cellular_return_type": 1, "cellular_jitter": 1.0, "domain_warp_enabled": False, "domain_warp_type": 0,
          "domain_warp_amplitude": 30.0, "domain_warp_frequency": 0.05, "domain_warp_fractal_type": 1,
          "domain_warp_fractal_octaves": 5, "domain_warp_fractal_lacunarity": 6.0, "domain_warp_fractal_gain": 0.5}
NOISE3 = {"seed": 0, "octaves": 3, "period": 64.0, "persistence": 0.5, "lacunarity": 2.0}


def tool():
    for p in (GDLUA, os.environ.get("GDLUA"), os.path.join(ROOT, "build", "gdlua"), shutil.which("gdlua")):
        if p and os.path.isfile(p):
            return p
    return None


def _lua(v):
    if isinstance(v, dict):
        return "{%s}" % ",".join("%s=%s" % (k, _lua(x)) for k, x in v.items() if x is not None)
    if isinstance(v, (list, tuple)):
        return "{%s}" % ",".join(_lua(x) for x in v)
    if isinstance(v, bool):
        return "true" if v else "false"
    return '"%s"' % v if isinstance(v, str) else repr(v)


def job(props, noise, ramp, g3, engine):
    """The noisebake.lua job of a texture's raw props (dict), its noise's and its color_ramp's (dicts; ramp None)."""
    def num(d, k, dflt):
        v = d.get(k, dflt)
        return v if isinstance(v, (int, float)) and math.isfinite(v) else dflt
    def vec(v, size):
        v = [x if math.isfinite(x) else 0.0 for x in gradients._nums(v) or []][:size]
        return v + [0.0] * (size - len(v))
    w, h = embedtex.check_size(num(props, "width", 512), num(props, "height", 512), "noise texture")
    n = {k: (bool(noise.get(k, d)) if isinstance(d, bool) else num(noise, k, d)) for k, d in (NOISE3 if g3 else NOISE4).items()}
    if not 0 <= n.get("fractal_octaves", n.get("octaves", 1)) <= 32 or not 0 <= n.get("domain_warp_fractal_octaves", 1) <= 32:
        raise ValueError("noise with %s octaves" % n.get("fractal_octaves", n.get("octaves")))
    if not g3:
        if "cellular_jitter" not in noise and engine < 402:
            n["cellular_jitter"] = 0.45
        n.update(zip(("ox", "oy", "oz"), vec(noise.get("offset"), 3)))
    off = vec(props.get("noise_offset"), 2)
    j = {"g3": g3, "engine": engine, "noise": n, "w": w, "h": h,
         "seamless": bool(props.get("seamless", False)), "invert": bool(props.get("invert", False)), "in3d": bool(props.get("in_3d_space", False)),
         "normalize": bool(props.get("normalize", True)), "skirt": num(props, "seamless_blend_skirt", 0.1), "ox": off[0], "oy": off[1],
         "bump": num(props, "bump_strength", 8.0) if props.get("as_normal_map", props.get("as_normalmap", False)) else None}
    if ramp is not None and not g3:
        pts, mode, cs = gradients.gradient_points(ramp)
        j["ramp"] = [b for i in range(256) for b in gradients._b(gradients.color_at(pts, mode, cs, i / 255.0))]
    return j


def bake(j):
    """PIL image of a job, None: not baked (reason in bake.why)."""
    bake.why = None
    exe = tool()
    if exe is None:
        bake.why = "no gdlua"
        return None
    d = tempfile.mkdtemp(prefix="gdimport-noise-")
    try:
        with open(os.path.join(d, "job.lua"), "w", encoding="utf-8") as f:
            f.write("return {%s}\n" % _lua(dict(j, name="n")))
        r = subprocess.run([exe, os.path.join(ROOT, "runtime", "tools", "noisebake.lua"), os.path.join(d, "job.lua"), d],
                           capture_output=True, text=True, timeout=300)
        if r.returncode:
            bake.why = (r.stderr or "gdlua exit %d" % r.returncode).strip()[:160]
            return None
        with open(os.path.join(d, "n.raw"), "rb") as f:
            w, h, ch = (int(x) for x in f.readline().split())
            return Image.frombytes("L" if ch == 1 else "RGBA", (w, h), f.read()).convert("RGBA")   # an L PNG would load as a mask
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        bake.why = str(e)[:160]
        return None
    finally:
        shutil.rmtree(d, ignore_errors=True)
