"""What the PSP's buttons do in a GameMaker game before anyone picks controls in PSPURP.

The player (gamemaker-psp, psp/src/gm_controls.h) starts with keys of its own; ``controls.txt`` beside data.win, made for
one game, changes them; PSPURP's controls.cfg comes on top, only for the buttons it names (itself or through its preset).
This module says the first two in controls.cfg's words, for the editors and games/<id>/controls-base.cfg.
"""
from __future__ import annotations

from pathlib import Path

CONTROLS_TXT = "controls.txt"
# gm_controls.c, pad[]
PLAYER_KEYS = {"UP": "key:up", "DOWN": "key:down", "LEFT": "key:left", "RIGHT": "key:right", "CROSS": "key:z",
               "CIRCLE": "key:x", "SQUARE": "key:c", "TRIANGLE": "key:space", "L": "key:shift", "R": "key:ctrl",
               "START": "key:return", "SELECT": "key:escape"}
# added while the virtual mouse is on when nothing else clicks (gm_controls_cfg.c)
PLAYER_MOUSE_LAYER = {"mouse.CROSS": "mouse:1", "mouse.CIRCLE": "mouse:2"}
# GameMaker key codes by PSPURP's names (LÖVE's, where it has one): gm_controls.c and gm_controls_cfg.c
KEY_CODES = {"up": 38, "down": 40, "left": 37, "right": 39, "space": 32, "return": 13, "escape": 27, "shift": 16, "ctrl": 17,
             "alt": 18, "tab": 9, "backspace": 8, "lshift": 160, "rshift": 161, "lctrl": 162, "rctrl": 163, "lalt": 164,
             "ralt": 165, "delete": 46, "insert": 45, "home": 36, "end": 35, "pageup": 33, "pagedown": 34, "pause": 19,
             "printscreen": 44, "capslock": 20, "comma": 188, "period": 190, "slash": 191, "semicolon": 186,
             "apostrophe": 222, "leftbracket": 219, "rightbracket": 221, "backslash": 220, "minus": 189, "equals": 187,
             "grave": 192, **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)}, **{str(d): 48 + d for d in range(10)},
             **{f"f{n}": 111 + n for n in range(1, 13)}, **{f"kp{n}": 96 + n for n in range(10)}, "kpmultiply": 106,
             "kpplus": 107, "kpminus": 109, "kpperiod": 110, "kpdivide": 111}
_BY_CODE = {code: name for name, code in KEY_CODES.items()}
_WORDS = {"none": "none", "enter": "key:return", "control": "key:ctrl",
          **{k: f"key:{k}" for k in ("space", "escape", "shift", "tab", "backspace", "left", "up", "right", "down")},
          "mouse_left": "mouse:1", "mouse_right": "mouse:2", "mouse_middle": "mouse:3", "wheel_up": "wheel:up",
          "wheel_down": "wheel:down",
          **{f"pad_{b}": f"pad:{b}" for b in ("a", "b", "x", "y", "back", "start")},
          **{f"pad_{d}": f"pad:dp{d}" for d in ("up", "down", "left", "right")},
          "pad_l": "pad:leftshoulder", "pad_r": "pad:rightshoulder", "pad_lt": "axis:triggerleft", "pad_rt": "axis:triggerright",
          "pad_ls": "pad:leftstick", "pad_rs": "pad:rightstick",
          "move_left": "axis:leftx-", "move_right": "axis:leftx+", "move_up": "axis:lefty-", "move_down": "axis:lefty+",
          "lock": "gm:lock", "lock_next": "gm:lock_next", "look": "gm:look"}
_STICKS = {"arrows": "dpad", "walk": "dpad", "free": "dpad", "pointer": "mouse", "mouse": "mouse", "pad": "analog",
           "aim": "analog", "off": "off"}


def action_of(word: str) -> str:
    """A key of controls.txt as an action of controls.cfg, "" when the player does not know it either."""
    if len(word) == 1:
        return f"key:{word.lower()}" if word.isascii() and word.isalnum() else ""
    if word in _WORDS:
        return _WORDS[word]
    if word.isascii() and word.isdigit() and 10 <= int(word) <= 255:
        return f"key:{_BY_CODE.get(int(word), int(word))}"
    return ""


def read_controls_txt(text: str) -> tuple[dict[str, str], str]:
    """({button: actions}, stick mode) the file sets for the game itself: the lines of its "layout", without the "when"
    blocks (menus and talks, which count over the user's pick as well)."""
    out: dict[str, str] = {}
    stick = layout = ""
    skips = in_when = False
    for line in text.splitlines():
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        first, rest = words[0], words[1:]
        if first == "layout":
            layout = rest[0] if len(rest) == 1 else layout
        elif first == "for" and len(rest) == 1:
            skips = rest[0] not in ("all", layout)
        elif skips:
            continue
        elif first == "when" and rest:
            in_when = True
        elif first == "always" and not rest:
            in_when = False
        elif in_when:
            continue
        elif first == "stick" and len(rest) == 1:
            stick = _STICKS.get(rest[0], stick)
        elif first.upper() in PLAYER_KEYS and first == first.lower() and len(rest) in (1, 2):
            acts = [action_of(w) for w in rest]
            if all(acts):
                out[first.upper()] = " ".join(a for a in acts if a != "none") or "none"
    return out, stick


def own_map(gdir: Path) -> tuple[dict[str, str], str]:
    """({button: actions}, stick mode) of a game in the library without a controls.cfg."""
    try:
        text = (Path(gdir) / CONTROLS_TXT).read_text("utf-8", errors="replace")
    except OSError:
        text = ""
    keys, stick = read_controls_txt(text)
    return {**PLAYER_KEYS, **keys}, stick or "dpad"
