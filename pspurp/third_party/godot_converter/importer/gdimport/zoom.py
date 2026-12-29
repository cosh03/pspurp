"""Hold-to-zoom (runtime/c/zoom.c): is the game's text too small to read on 480x272, and which PSP button is free for it.

Rule: common size = the smallest font size at least a tenth of the text nodes of the scenes use. Drawn below MIN_PX px on the
PSP, the package gets manifest "zoom" = {button, factor}: held, the picture is magnified until that text is TARGET_PX high.
The button must be one neither psp_map nor a script's own joypad reads use, L and R first. No free button: no zoom, the
report says so. Text of ZOOM_FONT_PX or less is baked a second time at the zoomed size (importer.py do_fonts).
"""
import re

MIN_PX = 8.0        # = the importer's --min-font-px: smaller glyphs are not even baked
TARGET_PX = 15.0
FACTORS = (1.5, 4.0)
SHARE = 0.1
ZOOM_FONT_PX = 16.0
BUTTONS = ("l", "r", "select", "square", "triangle", "circle")

# joypad button constants / numbers -> PSP button (input.c pspjoy): Godot 4 numbers, Godot 3 numbers
_CONST = {"A": "cross", "B": "circle", "X": "square", "Y": "triangle", "BACK": "select", "START": "start",
          "LEFT_SHOULDER": "l", "RIGHT_SHOULDER": "r",
          "XBOX_A": "cross", "XBOX_B": "circle", "XBOX_X": "square", "XBOX_Y": "triangle",
          "SONY_X": "cross", "SONY_CIRCLE": "circle", "SONY_SQUARE": "square", "SONY_TRIANGLE": "triangle",
          "DS_B": "cross", "DS_A": "circle", "DS_Y": "square", "DS_X": "triangle",
          "SELECT": "select", "L": "l", "R": "r", "L2": "l", "R2": "r"}
_NUM4 = {0: "cross", 1: "circle", 2: "square", 3: "triangle", 4: "select", 6: "start", 9: "l", 10: "r"}
_NUM3 = {0: "cross", 1: "circle", 2: "square", 3: "triangle", 4: "l", 5: "r", 6: "l", 7: "r", 10: "select", 11: "start"}
_RE_CONST = re.compile(r"\bJOY_(?:BUTTON_)?(XBOX_[ABXY]|SONY_[A-Z]+|DS_[ABXY]|LEFT_SHOULDER|RIGHT_SHOULDER|SELECT|START|BACK|L2|R2|[ABXYLR])\b")
_RE_NUM = re.compile(r"\bis_joy_button_pressed\s*\(\s*[^,()]+,\s*(\d+)\s*\)|\bbutton_index\s*==\s*(\d+)")
_COMMENT = re.compile(r"#[^\n]*")


def common_size(counts):
    """{size: text nodes} -> the smallest size a tenth of them use, or None."""
    n = sum(counts.values())
    ok = [s for s, c in counts.items() if s > 0 and c >= SHARE * n]
    return min(ok) if ok else None


def joy_reads(texts, g3):
    """PSP buttons whose joypad button a script reads by itself (constants; numbers only where a joypad is meant)."""
    out = set()
    for t in texts:
        if "JOY_" not in t and "oy_button" not in t and "JoypadButton" not in t:
            continue
        t = _COMMENT.sub("", t)
        out |= {_CONST[m] for m in _RE_CONST.findall(t) if m in _CONST}
        for a, b in _RE_NUM.findall(t):
            if a or "JoypadButton" in t:
                k = (_NUM3 if g3 else _NUM4).get(int(a or b))
                if k:
                    out.add(k)
    return out


def factor(px):
    """Magnification that brings px high text to TARGET_PX, in quarters."""
    k = round(TARGET_PX / px * 4) / 4.0
    return min(max(k, FACTORS[0]), FACTORS[1])


def decide(counts, scale, psp_map, joy=()):
    """-> {"size", "px", "button", "factor", "why"}; button None: no zoom."""
    size = common_size(counts)
    out = {"size": size, "px": None, "button": None, "factor": None, "why": "no text nodes in the scenes"}
    if size is None:
        return out
    px = size * scale
    out["px"] = round(px, 2)
    if px >= MIN_PX:
        out["why"] = "%g px text is %.1f px on screen: readable" % (size, px)
        return out
    free = [b for b in BUTTONS if not psp_map.get(b) and b not in joy]
    if not free:
        out["why"] = "%g px text is only %.1f px on screen, but no button is free: no zoom" % (size, px)
        return out
    out.update(button=free[0], factor=factor(px))
    out["why"] = "%g px text is only %.1f px on screen: hold %s to zoom %gx (%.0f px)" % (
        size, px, free[0].upper(), out["factor"], px * out["factor"])
    return out


def font_px(size, scale, k):
    """Stored px of the zoom glyphs of a font size (None: big enough already). Steps of about a seventh, so that a font's
    many sizes share a few atlases."""
    px = size * scale
    if px > ZOOM_FONT_PX:
        return None
    want, p = px * k, 10
    while p < want - 0.25:
        p = max(p + 1, int(round(p * 1.15)))
    return p
