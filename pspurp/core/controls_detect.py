"""Controls detection (controls stage 2): which buttons a game uses, an "Auto" mapping, and verbs for its actions.

Run at import (and from the editor's "Detect" button). Results go to ``GameRecord.controls_auto``::

    {"engine": "love", "used": ["key:space", "pad:a", …],   # actions the game reads ([] = unknown: nothing dimmed)
     "inputs": {"UP": "pad:dpup key:up key:w", …},          # the Auto mapping (only the inputs it changes)
     "base": "love-gamepad", "labels": {"key:z": "jump"},   # verbs: from the code's key tables and the itch page
     "notes": ["…"], "seen": ["j"]}                          # seen: keys polled on the PSP (controls-seen.txt)

* LÖVE: love.keyboard.isDown / isScancodeDown / key comparisons in keypressed, gamepad buttons, mouse use.
* TIC-80: btn()/btnp() ids and key()/keyp() codes in the cart's code.
* AGS: one default preset; only games that poll the keyboard (IsKeyPressed, or eKey… names in shipped sources)
  get arrow keys on the d-pad and their extra keys on free buttons.
* PICO-8, EasyRPG, Bitsy: the buttons used (the editor dims the others).
* itch.io page text: "Controls:" lines such as "Z = jump", "Arrow keys - move", "Press X to shoot".
No per-game rules: everything here is generic.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Optional

from . import controls as C
from .gamemaker_controls import KEY_CODES

# ---- LÖVE --------------------------------------------------------------------------------------------------------
_STR = re.compile(r"""["']([^"'\n]{1,14})["']""")
_ISDOWN = re.compile(r"(?:isDown|isScancodeDown)\s*\(([^()]*)\)")
_CMP = re.compile(r"""(?:==|~=)\s*["']([^"'\n]{1,14})["']|["']([^"'\n]{1,14})["']\s*(?:==|~=)""")
_FIELD = re.compile(r"""\b([A-Za-z_]\w{1,15})\s*=\s*["']([^"'\n]{1,14})["']""")
_FIELD_LIST = re.compile(r"""\b([A-Za-z_]\w{1,15})\s*=\s*\{\s*((?:["'][^"'\n]{1,14}["']\s*,?\s*){1,6})\}""")
_KEYCB = re.compile(r"love\.key(?:pressed|released)|function\s+\w*[.:]?key(?:pressed|released)|love\.textinput")
_PADCB = re.compile(r"gamepad(?:pressed|released)|isGamepadDown")
_PADDOWN = re.compile(r"isGamepadDown\s*\(([^()]*)\)")
# field names that name what a key does (a key table such as controls = {jump = "space"})
VERBS = {"jump", "shoot", "fire", "attack", "action", "pause", "menu", "interact", "dash", "run", "use", "confirm",
         "cancel", "back", "restart", "inventory", "map", "special", "bomb", "block", "crouch", "sprint", "talk",
         "accept", "skip", "reset", "quit", "select", "start", "shield", "throw", "grab", "swap", "switch", "boost",
         "brake", "accelerate", "item", "slide", "roll", "dodge", "punch", "kick", "spell", "magic", "reload",
         "up", "down", "left", "right", "move_up", "move_down", "move_left", "move_right", "a", "b", "x", "y"}
_DIRS = ("up", "down", "left", "right")
_WASD = {"up": "w", "down": "s", "left": "a", "right": "d"}
_MENU = ("return", "escape", "p", "kpenter")
ACTION_ORDER = ("CROSS", "CIRCLE", "SQUARE", "TRIANGLE", "R", "L")
_PREFER = ("space", "z", "x", "c", "lshift", "e", "f", "q", "r", "j", "k", "l", "v", "lctrl", "tab", "1", "2")
LOVE_KEY_SET = set(C.LOVE_KEYS) | {"rshift", "rctrl", "ralt", "kp0", "kp1", "kp2", "kp3", "kp4", "kp5", "kp6",
                                   "kp7", "kp8", "kp9"}
_LOVE_GAMEPAD = None


def _love_sources(game_dir: Path) -> list[str]:
    from .systems import love
    out = []
    game_dir = Path(game_dir)
    if (game_dir / "game").is_dir():
        game_dir = game_dir / "game"          # a library copy: the wrapper sits beside the game's own folder
    # older library copies carry the wrapper's own Lua (love_psp.lua, extras.lua, LOVE-WrapLua/) one level up from
    # the game: its file-mode compares (mode == "r") were counted as keys. Only the game's own folder is scanned.
    while (game_dir / "game").is_dir() and any((game_dir / n).exists() for n in ("love_psp.lua", "extras.lua", "boot.lua")):
        game_dir = game_dir / "game"
    for p in love.lua_files(game_dir):
        if p.name in (love.GENERAL_SHIM, "psp_shims.lua", "utf8.lua") or p.name.startswith("psp_shims") \
                or love.is_luajit_bytecode(p):
            continue
        try:
            out.append(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return out


def scan_love(texts: list[str]) -> dict:
    keys: Counter = Counter()
    pads: Counter = Counter()
    labels: dict[str, str] = {}
    keyboard = False
    for t in texts:
        for m in _ISDOWN.finditer(t):
            keyboard = True
            for s in _STR.findall(m.group(1)):
                if s in LOVE_KEY_SET:
                    keys[s] += 2
        kb_cb = bool(_KEYCB.search(t))
        keyboard = keyboard or kb_cb
        if kb_cb or "isDown" in t:
            for a, b in _CMP.findall(t):
                s = a or b
                if s in LOVE_KEY_SET:
                    keys[s] += 1
            for name, s in _FIELD.findall(t):
                if s in LOVE_KEY_SET and name.lower() in VERBS:
                    keys[s] += 1
                    labels.setdefault(f"key:{s}", name.lower().replace("_", " "))
            for name, lst in _FIELD_LIST.findall(t):
                if name.lower() in VERBS:
                    for s in _STR.findall(lst):
                        if s in LOVE_KEY_SET:
                            keys[s] += 1
                            labels.setdefault(f"key:{s}", name.lower().replace("_", " "))
        if _PADCB.search(t):
            for m in _PADDOWN.finditer(t):
                for s in _STR.findall(m.group(1)):
                    if s in C.LOVE_PAD:
                        pads[s] += 2
            for a, b in _CMP.findall(t):
                s = a or b
                if s in C.LOVE_PAD:
                    pads[s] += 1
    # direction verbs on their own keys say little ("up" = up)
    labels = {k: v for k, v in labels.items() if v not in _DIRS and v not in ("a", "b", "x", "y")
              and not (v.startswith("move ") and k[4:] in _DIRS + tuple(_WASD.values()))}
    return {"keys": keys, "pads": pads, "labels": labels, "keyboard": keyboard}


def love_auto(keys: Counter, base) -> dict:
    """The Auto mapping for a keyboard game: movement keys → d-pad, the most used action keys → Cross, Circle,
    Square, Triangle, R, L; Enter / Escape → Start / Select. The gamepad actions of ``base`` stay."""
    if not keys:
        return {}
    inputs = {}
    used_keys = set()
    for d in _DIRS:
        ks = [k for k in (d, _WASD[d]) if keys.get(k)]
        if d not in ks and _WASD[d] in ks and not any(keys.get(x) for x in _WASD.values() if x != _WASD[d]):
            ks = []          # a lone "w"/"a"… is an action key, not WASD movement
        if ks:
            inputs[d.upper()] = " ".join([f"pad:dp{d}"] + [f"key:{k}" for k in ks])
            used_keys.update(ks)
    menu = [k for k in _MENU if keys.get(k)]
    start = menu[0] if menu else ""
    select = next((k for k in menu[1:] if k == "escape"), "") or next((k for k in menu[1:]), "")
    if start:
        inputs["START"] = f"pad:start key:{start}"
        used_keys.add(start)
    if select:
        inputs["SELECT"] = f"pad:back key:{select}"
        used_keys.add(select)
    rank = sorted((k for k in keys if k not in used_keys),
                  key=lambda k: (-keys[k], _PREFER.index(k) if k in _PREFER else 99, k))
    for inp, k in zip(ACTION_ORDER, rank):
        pad = (base.inputs.get(inp, "").split() or [""])[0] if base is not None else ""
        inputs[inp] = " ".join(x for x in (pad if pad.startswith("pad:") else "", f"key:{k}") if x)
    return inputs


_JOYIDX = re.compile(r"getJoysticks\s*\(\s*\)\s*\[\s*(\d+)\s*\]")
_SHOULDER = re.compile(r"""["'](?:button:)?(?:leftshoulder|rightshoulder)["']""")


def second_pad_first(texts: list[str]) -> bool:
    """The code hands out its gamepads by number and gives the first one it names gamepad 2 (a player list whose
    player 1 reads ``getJoysticks()[2]`` and player 2 ``getJoysticks()[1]``): with one pad, player 1 gets none."""
    for t in texts:
        idx = [int(n) for n in _JOYIDX.findall(t)]
        if idx and idx[0] == 2 and 1 in idx:
            return True
    return False


def pad2_auto(base, shoulders_used: bool) -> dict:
    """The preset's gamepad moved to gamepad 2 (every pad: action → pad2:, so the stick follows; no keys: the game
    plays with gamepads, and its keys may be another player's), and when the game reads no shoulder buttons, L / R =
    gamepad 1's A / B: player 2 can confirm / go back (menus that wait for both players)."""
    out = {}
    for inp in C.INPUTS:
        acts = [a for a in (base.inputs.get(inp, "") if base is not None else "").split() if a.startswith("pad:")]
        if acts:
            out[inp] = " ".join("pad2:" + a[4:] for a in acts)
    if not shoulders_used:
        out["L"], out["R"] = "pad:a", "pad:b"
    return out


def detect_love(game_dir: Path) -> dict:
    from .systems import love
    texts = _love_sources(game_dir)
    sc = scan_love(texts)
    base = C.find_preset("love-gamepad", engine="love")
    used = [f"key:{k}" for k in sc["keys"]] + [f"pad:{b}" for b in sc["pads"]]
    mouse = love.uses_mouse(game_dir / "game" if (Path(game_dir) / "game").is_dir() else game_dir)
    if mouse:
        used += ["mouse:1", "mouse:2", "wheel:up", "wheel:down"]
    notes = []
    if sc["keys"]:
        top = ", ".join(k for k, _ in sc["keys"].most_common(8))
        notes.append(f"Reads the keyboard: {top}")
    if sc["pads"]:
        notes.append("Reads the gamepad: " + ", ".join(b for b, _ in sc["pads"].most_common(8)))
    if mouse:
        notes.append("Uses the mouse")
    if not sc["pads"] and not sc["keys"] and sc["keyboard"]:
        notes.append("Reads the keyboard (no key names found in the code)")
    if not used:
        used = []                       # nothing known: nothing dimmed
    elif not sc["pads"]:
        pass                            # the gamepad actions of the preset are unused, dimming follows the keys
    inputs = love_auto(sc["keys"], base) if not sc["pads"] else {}
    if second_pad_first(texts):
        shoulders = any(_SHOULDER.search(t) for t in texts)
        inputs = pad2_auto(base, shoulders)
        notes.append("Player 1 reads the second gamepad: the PSP pad plays as gamepad 2"
                     + ("" if shoulders else "; L / R are gamepad 1's A / B (player 2's confirm / back)"))
    return {"engine": "love", "used": sorted(set(used)), "inputs": inputs,
            "base": "love-gamepad", "labels": sc["labels"], "notes": notes}


# ---- TIC-80 ------------------------------------------------------------------------------------------------------
# calls of the API functions (not methods or fields: obj:btn(…) / obj.btn(…) are the cart's own), or of aliases
# such as "sysmouse = mouse"
_TIC_NAMES = ("btn", "btnp", "key", "keyp", "mouse")
_TIC_ALIAS = re.compile(r"(?<![.:\w])([A-Za-z_]\w*)[ \t]*=[ \t]*(btnp?|keyp?|mouse)\b(?![ \t]*[.(\[:\w])")
_TIC_FOR = re.compile(r"\bfor\s+([A-Za-z_]\w*)\s*=\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*1\s*)?do\b")
_TIC_CONST = re.compile(r"(?<![.:\w])([A-Z][A-Z0-9_]*)[ \t]*=[ \t]*(\d+)\b(?![ \t]*[.\w(])")   # BTN_A = 4
TIC_BTN = ("up", "down", "left", "right", "a", "b", "x", "y")


def tic_key_name(code: int) -> str:
    if 1 <= code <= 26:
        return chr(ord("a") + code - 1)
    if 27 <= code <= 36:
        return str(code - 27)
    i = code - 37
    return C.TIC_KEY_NAMES[i] if 0 <= i < len(C.TIC_KEY_NAMES) else ""


def lua_strip_comments(code: str) -> str:
    """Lua code without comments (strings kept): commented-out btn()/key() calls don't count. One linear pass."""
    out, i, n = [], 0, len(code)
    long_open = re.compile(r"\[(=*)\[")
    while i < n:
        j = min((k for k in (code.find("--", i), code.find('"', i), code.find("'", i), code.find("[", i)) if k >= 0),
                default=n)
        out.append(code[i:j])
        if j >= n:
            break
        c = code[j]
        if c == "-":                                    # a comment: long ([[ … ]]) or to the end of the line
            m = long_open.match(code, j + 2)
            if m:
                e = code.find("]" + m.group(1) + "]", m.end())
                i = n if e < 0 else e + len(m.group(1)) + 2
            else:
                e = code.find("\n", j)
                i = n if e < 0 else e
            out.append(" ")
        elif c == "[":                                  # a long string, kept
            m = long_open.match(code, j)
            if not m:
                out.append(c)
                i = j + 1
                continue
            e = code.find("]" + m.group(1) + "]", m.end())
            i = n if e < 0 else e + len(m.group(1)) + 2
            out.append(code[j:i])
        else:                                           # a quoted string, kept (ends at its quote or the line)
            k = j + 1
            while k < n and code[k] != c and code[k] != "\n":
                k += 2 if code[k] == "\\" else 1
            i = min(k + 1, n)
            out.append(code[j:i])
    return "".join(out)


def _tic_calls(code: str, names: tuple, pos: bool = False) -> list:
    """The first argument text of every call to one of ``names`` (or an alias of it); ``pos``: (text, offset)."""
    want = set(names)
    for m in _TIC_ALIAS.finditer(code):
        if m.group(2) in names:
            want.add(m.group(1))
    alt = "|".join(sorted((re.escape(n) for n in want), key=len, reverse=True))
    calls = [m for m in re.finditer(rf"(?<![.:\w])(?:{alt})\s*\(\s*([^,()]*)", code)
             if not re.search(r"\bfunction\s+$", code[max(0, m.start() - 12):m.start()])]   # the cart's own
    return [(m.group(1), m.start()) if pos else m.group(1) for m in calls]


def _loop_range(code: str, var: str, at: int, loops: list) -> Optional[tuple]:
    """The constant range of ``var`` when the call at ``at`` sits in a "for var = lo, hi do" loop: the nearest such
    loop at most 600 characters before it, with no other assignment to ``var`` in between."""
    for start, end, name, lo, hi in reversed(loops):
        if end > at:
            continue
        if at - start > 600:
            break
        if name != var:
            continue
        between = code[end:at]
        if re.search(rf"(?<![.:\w]){re.escape(var)}\s*=(?!=)|\blocal\s+[\w\s,]*\b{re.escape(var)}\b"
                     rf"|function\s*[\w.:]*\s*\([^)]*\b{re.escape(var)}\b", between):
            return None
        return lo, hi
    return None


def _tic_ids(arg: str, consts: dict, loops) -> Optional[set[int]]:
    """Numbers a btn()/key() argument can take: a number, a constant, a for-loop variable over constant bounds, or
    one of those ± a number. None when it can't be told (a function parameter, a table field …)."""
    arg = arg.strip()
    m = re.fullmatch(r"(\w+)\s*(?:([+-])\s*(\d+))?", arg)
    if not m:
        return None
    base, sign, off = m.group(1), m.group(2), int(m.group(3) or 0)
    off = -off if sign == "-" else off
    if base.isdigit():
        vals = {int(base)}
    elif callable(loops) and (r := loops(base)):
        vals = set(range(r[0], r[1] + 1))
    elif base in consts:
        vals = {consts[base]}
    else:
        return None
    return {v + off for v in vals}


def scan_tic(code: str, lua: bool = True) -> dict:
    code = lua_strip_comments(code or "") if lua else (code or "")
    consts: dict[str, int] = {}
    for m in _TIC_CONST.finditer(code):          # names assigned exactly one number (else: unknown)
        n, v = m.group(1), int(m.group(2))
        consts[n] = v if consts.get(n, v) == v else -1
    consts = {k: v for k, v in consts.items() if v >= 0}
    loops = [(m.start(), m.end(), m.group(1), int(m.group(2)), int(m.group(3))) for m in _TIC_FOR.finditer(code)
             if 0 <= int(m.group(3)) - int(m.group(2)) <= 64]
    btns, keys = set(), Counter()
    unknown_btn = False

    def ids_at(arg, at):
        return _tic_ids(arg, consts, lambda v: _loop_range(code, v, at, loops))
    for arg, at in _tic_calls(code, ("btn", "btnp"), pos=True):
        if not arg.strip():
            unknown_btn = True             # btn() = the whole bit mask
            continue
        ids = ids_at(arg, at)
        if ids is None:
            unknown_btn = True             # a variable: any of them
        else:
            btns.update(TIC_BTN[i % 8] for i in ids if 0 <= i < 32)
    if unknown_btn:
        btns.update(TIC_BTN)
    for arg, at in _tic_calls(code, ("key", "keyp"), pos=True):
        ids = ids_at(arg, at) if arg.strip() else None
        for i in sorted(ids or ()):
            name = tic_key_name(i)
            if name:
                keys[name] += 1
    mouse = bool(_tic_calls(code, ("mouse",)))
    return {"btns": btns, "keys": keys, "mouse": mouse, "btn_guess": unknown_btn}


_TIC_DPAD_KEYS = ("w", "a", "s", "d", "up", "down", "left", "right")


def detect_tic80(path: Path) -> dict:
    from .systems import tic80
    try:
        if path.suffix.lower() == ".tic":
            data = tic80.read_cart(path)
            code = tic80.cart_code(data) if data else ""
        else:
            code = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        code = ""
    meta = tic80.meta(code or "")
    script = (meta.get("script") or "lua").strip().lower().split()
    sc = scan_tic(code or "", lua=not script or script[0] in ("lua", "moon", "moonscript"))   # JS: i-- isn't a comment
    tag = (meta.get("input") or "").strip().lower()
    mouse = sc["mouse"] or tag == "mouse"
    base = C.find_preset("tic80-default", engine="tic80")
    used = [f"tic:{b}" for b in sorted(sc["btns"])] + [f"key:{k}" for k in sc["keys"]]
    if mouse:
        used += ["mouse:1", "mouse:2"]
    inputs, stick = {}, ""
    dpad_read = any(b in sc["btns"] for b in ("up", "down", "left", "right"))
    if mouse and (tag == "mouse" or not dpad_read):
        # a mouse-driven game (it never reads the d-pad, or says "input: mouse"): the stick moves the pointer, left
        # click on Cross (beside A when the game reads A too), right click on Circle when B is unused, else on L.
        # A game that also reads the d-pad keeps the stick on the d-pad (the editor's Stick mode switches it).
        stick = "mouse"
        inputs["CROSS"] = " ".join([a for a in C.value_actions(base.inputs.get("CROSS", "")) if "a" in sc["btns"]]
                                   + ["mouse:1"])
        inputs["CIRCLE" if "b" not in sc["btns"] else "L"] = "mouse:2"
    sent = {a for v in list(base.inputs.values()) + list(inputs.values()) for a in C.value_actions(v)}
    extra = [k for k, _ in sc["keys"].most_common() if f"key:{k}" not in sent
             and not (dpad_read and k in _TIC_DPAD_KEYS)]     # WASD beside btn(0..3): the same movement
    free = [i for i in ("L", "R", "TRIANGLE", "SQUARE") if i not in inputs
            and (i in ("L", "R") or not (set(C.value_actions(base.inputs.get(i, ""))) & set(used)))]
    for inp, k in zip(free, extra):
        old = base.inputs.get(inp, "none")
        inputs[inp] = " ".join(x for x in (C.value_actions(old) + [f"key:{k}"]))
    notes = []
    if sc["btns"]:
        notes.append("Buttons used: " + ", ".join(b for b in TIC_BTN if b in sc["btns"])
                     + (" (read through a variable: all counted)" if sc["btn_guess"] else ""))
    if sc["keys"]:
        notes.append("Keyboard keys: " + ", ".join(sc["keys"]))
    if mouse:
        notes.append("Uses the mouse: the stick moves the pointer" if stick else
                     "Uses the mouse too: set Stick mode to Mouse to move the pointer")
    out = {"engine": "tic80", "used": sorted(set(used)) if code else [], "inputs": inputs, "base": "tic80-default",
           "labels": {}, "notes": notes}
    if stick:
        out["stick"] = stick
    return out


# ---- AGS ---------------------------------------------------------------------------------------------------------
_AGS_EKEY = re.compile(rb"eKey([A-Z][A-Za-z0-9]{0,14})")
_AGS_KEYMAP = {"Space": "space", "Return": "return", "Escape": "escape", "Tab": "tab", "Backspace": "backspace",
               "UpArrow": "up", "DownArrow": "down", "LeftArrow": "left", "RightArrow": "right"}


def detect_ags(game_dir: Path) -> dict:
    polls = False
    keys: Counter = Counter()
    for p in sorted(Path(game_dir).rglob("*")):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        try:
            if ext in (".ags", ".exe", ".dta") or p.name.lower() in ("ac2game.dta", "game.ags"):
                if p.stat().st_size > 400 * 1024 * 1024:
                    continue
                data = p.read_bytes()
                polls = polls or b"IsKeyPressed" in data
                for m in _AGS_EKEY.finditer(data):
                    n = m.group(1).decode("ascii", "replace")
                    k = _AGS_KEYMAP.get(n) or (n.lower() if len(n) == 1 or re.fullmatch(r"F\d{1,2}", n) else "")
                    if k:
                        keys[k] += 1
            elif ext in (".asc", ".ash"):
                data = p.read_bytes()
                polls = polls or b"IsKeyPressed" in data
                for m in _AGS_EKEY.finditer(data):
                    n = m.group(1).decode("ascii", "replace")
                    k = _AGS_KEYMAP.get(n) or (n.lower() if len(n) == 1 or re.fullmatch(r"F\d{1,2}", n) else "")
                    if k:
                        keys[k] += 1
        except OSError:
            continue
    inputs, notes = {}, []
    if polls:
        notes.append("Polls the keyboard (IsKeyPressed): arrow keys on the d-pad")
        for d in _DIRS:
            inputs[d.upper()] = f"key:{d}"
        keys.update({d: 1 for d in _DIRS})
    base = C.find_preset("ags-default", engine="ags")
    sent = {a for v in list(base.inputs.values()) + list(inputs.values()) for a in C.value_actions(v)}
    extra = [k for k, _ in keys.most_common() if f"key:{k}" not in sent and k not in _DIRS]
    if extra:
        notes.append("Extra keys: " + ", ".join(extra[:6]))
        if not polls:
            # the d-pad keeps the 1-pixel cursor steps; extra keys go to L / R (cursor modes stay on the mouse wheel)
            pass
        for inp, k in zip(("L", "R"), extra):
            inputs[inp] = f"key:{k}"
    return {"engine": "ags", "used": [], "inputs": inputs, "base": "ags-default", "labels": {}, "notes": notes}


# ---- PICO-8 / EasyRPG / Bitsy: the buttons used ---------------------------------------------------------------------
_P8_BTN = re.compile(r"\bbtnp?\s*\(\s*([^,()]*)")
_P8_IDS = ("left", "right", "up", "down", "o", "x")
_P8_GLYPHS = {"⬅️": "left", "➡️": "right", "⬆️": "up", "⬇️": "down", "🅾️": "o", "❎": "x",
              "\x8b": "left", "\x91": "right", "\x94": "up", "\x83": "down", "\x8e": "o", "\x97": "x"}


def scan_pico8(code: str) -> set[str]:
    used = set()
    for m in _P8_BTN.finditer(code):
        arg = m.group(1).strip()
        if not arg:
            used.update(_P8_IDS)
        elif arg.isdigit():
            if int(arg) < 6:
                used.add(_P8_IDS[int(arg)])
        else:
            g = next((v for k, v in _P8_GLYPHS.items() if arg.startswith(k)), None)
            if g:
                used.add(g)
            else:
                used.update(_P8_IDS)
    return used


def detect_pico8(path: Path) -> dict:
    from .systems import pico8
    try:
        code = pico8.cart_code(path) or ""
    except (OSError, ValueError):
        code = ""
    used = scan_pico8(code)
    notes = ["Buttons used: " + ", ".join(b.upper() if len(b) == 1 else b for b in _P8_IDS if b in used)] if used else []
    acts = [f"p8:{b}" for b in sorted(used)] + (["p8:pause", "sys:stretch"] if used else [])
    return {"engine": "pico8", "used": acts, "inputs": {}, "base": "", "labels": {}, "notes": notes}


_RPG_KEYPROC = re.compile(rb"\xda\x5a[\x00-\x1f]\x00[\x03-\x12]")   # event command 11610 (Key Input Processing)


def detect_easyrpg(game_dir: Path) -> dict:
    used = ["rpg:up", "rpg:down", "rpg:left", "rpg:right", "rpg:decision", "rpg:cancel", "rpg:settings_menu",
            "rpg:fast_forward_a", "rpg:shift"]
    notes = []
    for p in sorted(Path(game_dir).iterdir()) if Path(game_dir).is_dir() else []:
        if p.suffix.lower() in (".lmu", ".ldb") and p.is_file():
            try:
                if _RPG_KEYPROC.search(p.read_bytes()):
                    used += [f"rpg:{b}" for b in C.RPG_BUTTONS if b.startswith("n") and b[1:].isdigit()]
                    used += ["rpg:plus", "rpg:minus", "rpg:multiply", "rpg:divide", "rpg:period"]
                    notes.append("Events read extra keys (Key Input Processing): number keys kept")
                    break
            except OSError:
                continue
    return {"engine": "easyrpg", "used": sorted(set(used)), "inputs": {}, "base": "", "labels": {}, "notes": notes}


def detect_godot(lib, rec) -> dict:
    """Godot: the game declares its controls (godot.json controls.actions, InputMap order). The player's default
    already is the game's own map (psp_map), so there is no Auto mapping, except for games whose menus need a pointer
    (godot.json controls.mouse_ui, the converter's scan: clickable buttons and no keyboard focus): their Auto is the
    stick as the mouse cursor and Cross as the left click (on top of what the game's map gives Cross)."""
    info = {"engine": "godot", "used": C.godot_actions(lib, rec), "inputs": {}, "base": "", "labels": {},
            "notes": [], "godot_json": _godot_stamp(lib, rec)}
    mu = godot_mouse_ui(lib, rec)
    if mu.get("mouse"):
        cross = ["mouse:1"]
        for a in C.value_actions(C.godot_default(lib, rec).get("CROSS", "")):
            if a not in cross and C.value_fits(" ".join(cross + [a])):
                cross.append(a)
        info["stick"] = "mouse"
        info["inputs"] = {"CROSS": " ".join(cross)}
        info["used"] = ["mouse:1"] + [a for a in info["used"] if a != "mouse:1"]
        info["notes"].append("Menus are clicked with the mouse: the stick moves the cursor, Cross clicks")
    return info


def godot_mouse_ui(lib, rec) -> dict:
    """The converter's verdict on mouse-driven menus ({"mouse": bool, "why": [...], …}). Games converted before the
    converter reported it: the same scan over the kept source when it is a project folder, else {}."""
    mu = C._godot_info(lib, rec).get("mouse_ui")
    if isinstance(mu, dict):
        return mu
    from . import godot_convert
    try:
        src = godot_convert.kept_source(lib.game_dir(rec.id))
        if src is None or not (src / "project.godot").is_file():
            return {}
        scan = _converter_mouseui()
        if scan is None:
            return {}
        files = []
        for p in src.rglob("*"):
            rel = p.relative_to(src).parts
            if p.suffix.lower() in (".tscn", ".gd") and not any(x.startswith(".") for x in rel):
                files.append(str(p))
        return scan(files)
    except Exception:  # noqa: BLE001 - detection is a nicety, never fails an import
        return {}


def _converter_mouseui():
    """The pinned converter's mouseui.scan (a plain module: loaded by path, no converter imports in the app)."""
    import importlib.util
    from . import godot_convert
    p = godot_convert.vendor_dir() / "importer" / "gdimport" / "mouseui.py"
    if not p.is_file():
        return None
    spec = importlib.util.spec_from_file_location("pspurp_gd_mouseui", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return getattr(mod, "scan", None)


def detect_bitsy() -> dict:
    return {"engine": "bitsy", "used": [f"bitsy:{b}" for b in ("up", "down", "left", "right", "a", "start")],
            "inputs": {}, "base": "", "labels": {}, "notes": []}


# ---- itch.io page text ------------------------------------------------------------------------------------------------
_KEY_WORDS = {"space": ["space"], "spacebar": ["space"], "space bar": ["space"], "enter": ["return"],
              "return": ["return"], "esc": ["escape"], "escape": ["escape"], "shift": ["lshift"],
              "left shift": ["lshift"], "ctrl": ["lctrl"], "control": ["lctrl"], "alt": ["lalt"], "tab": ["tab"],
              "backspace": ["backspace"], "arrows": list(_DIRS), "arrow keys": list(_DIRS), "arrow": list(_DIRS),
              "cursor keys": list(_DIRS), "wasd": ["w", "a", "s", "d"], "up": ["up"], "down": ["down"],
              "left": ["left"], "right": ["right"], "up arrow": ["up"], "down arrow": ["down"],
              "left arrow": ["left"], "right arrow": ["right"], "left click": ["mouse:1"], "lmb": ["mouse:1"],
              "left mouse": ["mouse:1"], "left mouse button": ["mouse:1"], "click": ["mouse:1"],
              "mouse": ["mouse:1"], "right click": ["mouse:2"], "rmb": ["mouse:2"], "right mouse": ["mouse:2"],
              "right mouse button": ["mouse:2"], "mouse click": ["mouse:1"]}
_SEP = re.compile(r"\s*(?:=|:|->|→|–|—|\s-\s)\s*")
_PRESS = re.compile(r"^(?:press|hold|use|tap)?\s*(.+?)\s+(?:key|keys|button)?\s*to\s+(.+)$", re.I)
_SPLIT_KEYS = re.compile(r"\s*(?:/|,|\bor\b|\band\b|\+|&)\s*", re.I)


def _keys_of(side: str) -> Optional[list[str]]:
    """Key names for a text such as "Z / Space", "arrow keys", "WASD or arrows"; None when it isn't keys."""
    s = side.strip().strip(".!*_`[]()\"'").lower()
    s = re.sub(r"\s+(?:key|keys|button|buttons)$", "", s)
    if not s or len(s) > 40:
        return None
    out = []
    for part in _SPLIT_KEYS.split(s):
        part = re.sub(r"\s+(?:key|keys|button)$", "", part.strip().strip(".()[]\"'`"))
        if not part:
            continue
        if part in _KEY_WORDS:
            out += _KEY_WORDS[part]
        elif re.fullmatch(r"[a-z0-9]", part) or re.fullmatch(r"f\d{1,2}", part):
            out.append(part)
        else:
            return None
    return out or None


def parse_controls_text(text: str) -> list[tuple[list[str], str]]:
    """(keys, verb) pairs from a game page's text: "Z = jump", "Arrow keys - move", "Jump: Space",
    "Press X to shoot". Key names are LÖVE KeyConstants ("mouse:1"/"mouse:2" for clicks)."""
    out = []
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("-*•·>#").strip()
        if not line or len(line) > 90:
            continue
        pair = None
        parts = _SEP.split(line, maxsplit=1)
        if len(parts) == 2 and parts[1]:
            a, b = parts
            ka, kb = _keys_of(a), _keys_of(b)
            if ka and not kb:
                pair = (ka, b)
            elif kb and not ka:
                pair = (kb, a)
        if pair is None:
            m = _PRESS.match(line)
            if m:
                k = _keys_of(m.group(1))
                if k:
                    pair = (k, m.group(2))
        if pair is None:
            continue
        verb = re.sub(r"\s+", " ", pair[1]).strip(" .!:;,*_`").lower()
        if 0 < len(verb) <= 32 and len(verb.split()) <= 5 and verb not in ("controls", "keys"):
            out.append((pair[0], verb))
    return out


_ENGINE_KEYMAP = {
    "pico8": {"left": "p8:left", "right": "p8:right", "up": "p8:up", "down": "p8:down", "z": "p8:o", "c": "p8:o",
              "n": "p8:o", "x": "p8:x", "v": "p8:x", "m": "p8:x", "return": "p8:pause", "p": "p8:pause"},
    "tic80": {"z": "tic:a", "x": "tic:b", "a": "tic:x", "s": "tic:y", "up": "tic:up", "down": "tic:down",
              "left": "tic:left", "right": "tic:right"},
    "bitsy": {"up": "bitsy:up", "down": "bitsy:down", "left": "bitsy:left", "right": "bitsy:right",
              "w": "bitsy:up", "s": "bitsy:down", "a": "bitsy:left", "d": "bitsy:right"},
    "easyrpg": {"up": "rpg:up", "down": "rpg:down", "left": "rpg:left", "right": "rpg:right", "z": "rpg:decision",
                "space": "rpg:decision", "return": "rpg:decision", "x": "rpg:cancel", "escape": "rpg:cancel",
                "lshift": "rpg:shift"},
    "ags": {"mouse:1": "click:left", "mouse:2": "click:right"},
}


def labels_from_text(text: str, engine: str) -> dict[str, str]:
    """{action: verb} for an engine from page text ("Z = jump" → {"key:z": "jump"} for LÖVE, {"p8:o": "jump"} …)."""
    out: dict[str, str] = {}
    table = _ENGINE_KEYMAP.get(engine, {})
    for keys, verb in parse_controls_text(text):
        for k in keys:
            acts = []
            if k.startswith("mouse:"):
                acts.append(table.get(k, k) if engine in ("love", "ags", "gamemaker") else "")
            else:
                if k in table:
                    acts.append(table[k])
                if engine in ("love", "ags", "tic80"):
                    acts.append(f"key:{'shift' if k == 'lshift' and engine == 'tic80' else k}")
                elif engine == "gamemaker":     # "Shift" on a page: vk_shift, not the left key alone
                    k = {"lshift": "shift", "lctrl": "ctrl", "lalt": "alt", ",": "comma", ".": "period", "/": "slash"}.get(k, k)
                    acts.append(f"key:{k}" if k in KEY_CODES else "")
            for a in acts:
                if a:
                    out.setdefault(a, verb)
    return out


def _add_labeled_keys(info: dict, labels: dict, lib=None) -> None:
    """Keys the page names that no input sends yet get a free button (LÖVE / AGS / TIC-80 Auto mappings)."""
    eng = info["engine"]
    if eng not in ("love", "ags", "tic80"):
        return
    base = C.find_preset(info.get("base") or C.DEFAULT_PRESET[eng], lib, eng)
    if base is None:
        return
    merged = dict(base.inputs)
    merged.update(info.get("inputs") or {})
    sent = {a.lstrip("~") for v in merged.values() for a in C.value_actions(v)}
    want = [a for a in labels if a.startswith("key:") and a not in sent]
    if eng == "love" and not (info.get("inputs") or any(a.startswith("key:") for a in info.get("used") or [])):
        return                     # a gamepad game: the page's keys are its PC keyboard keys
    order = ("CROSS", "CIRCLE", "SQUARE", "TRIANGLE", "R", "L") if eng == "love" else ("L", "R", "SQUARE", "TRIANGLE")
    taken = set(info.get("inputs") or {})
    for a in want:
        inp = next((i for i in order if i not in taken and not any(
            x.startswith("key:") for x in C.value_actions(merged.get(i, "")))), None)
        if inp is None:
            break
        keep = [x for x in C.value_actions(merged.get(inp, "")) if x.startswith(("pad:", "tic:"))]
        info.setdefault("inputs", {})[inp] = " ".join(keep + [a])
        taken.add(inp)
        info.setdefault("used", []).append(a)


# ---- entry points -------------------------------------------------------------------------------------------------------
def detect_game(lib, rec, page_text: Optional[str] = None) -> dict:
    """Scan a library game; the result (+ labels from ``page_text``) is stored in ``rec.controls_auto`` (keys seen
    on the PSP are kept)."""
    eng = C.engine_for_system(rec.system)
    gdir = lib.game_dir(rec.id)
    rom = gdir / rec.rom if rec.rom else gdir
    if eng == "love":
        info = detect_love(gdir)
    elif eng == "tic80":
        info = detect_tic80(rom)
    elif eng == "ags":
        info = detect_ags(gdir)
    elif eng == "pico8":
        info = detect_pico8(rom)
    elif eng == "easyrpg":
        info = detect_easyrpg(gdir)
    elif eng == "bitsy":
        info = detect_bitsy()
    elif eng == "godot":
        info = detect_godot(lib, rec)
    else:
        info = {"engine": eng, "used": [], "inputs": {}, "base": "", "labels": {}, "notes": []}
    old = C.auto_info(rec)
    if page_text is None and old.get("page_labels"):
        page = dict(old["page_labels"])
    else:
        page = labels_from_text(page_text or "", eng) if page_text else {}
    if page:
        info["page_labels"] = page
        _add_labeled_keys(info, page, lib)
        info["labels"] = {**info.get("labels", {}), **page}
    if old.get("seen"):
        info["seen"] = list(old["seen"])
    info["version"] = DETECT_VERSION
    rec.controls_auto = info
    lib.save()
    return info


DETECT_VERSION = 4   # 2: LÖVE library copies scanned without the wrapper's own Lua (it gave false keys: r, /, -)
                     # 3: LÖVE games whose player 1 reads gamepad 2 (second_pad_first)
                     # 4: Godot games whose menus need the mouse (stick = mouse, Cross = click)


def _godot_stamp(lib, rec) -> str:
    """Changes when the game is converted again (its actions may differ)."""
    from . import godot_convert
    try:
        st = (lib.game_dir(rec.id) / godot_convert.INFO_FILE).stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


def ensure_detected(lib, rec) -> bool:
    """A game never scanned (imported before detection existed): scan it now, offline (labels from the itch page
    come with the next import / Detect), and give it its Auto mapping when it has no controls of its own yet, as an
    import does. Godot games are scanned again after a reconversion. True when it scanned. Never fails."""
    if rec is None or not C.engine_for_system(getattr(rec, "system", "")):
        return False
    stale = (C.engine_for_system(rec.system) == "godot"
             and C.auto_info(rec).get("godot_json", "") != _godot_stamp(lib, rec))
    if (C.auto_info(rec).get("version") or 0) >= DETECT_VERSION and not stale:
        return False
    detect_at_import(lib, rec)
    return (C.auto_info(lib.get(rec.id)).get("version") or 0) >= DETECT_VERSION


def backfill(lib, progress=None, cancel=None) -> int:
    """Once at app start (a background job): every library game that was never scanned. Returns how many."""
    todo = [r for r in list(lib.games()) if C.engine_for_system(r.system)
            and (C.auto_info(r).get("version") or 0) < DETECT_VERSION]
    n = 0
    for i, rec in enumerate(todo):
        if cancel is not None:
            cancel.check()
        if progress is not None:
            progress(i / max(1, len(todo)), f"Detecting controls: {rec.title}")
        if ensure_detected(lib, rec):
            n += 1
    return n


def page_text(url: str, http=None) -> str:
    """The game page's description as plain text (best effort; "" offline)."""
    from . import itch
    try:
        return itch.game_page_text(url, http)
    except Exception:  # noqa: BLE001 - labels are a nicety
        return ""


def detect_at_import(lib, rec, http=None, fetch_page: bool = False) -> None:
    """Import hook: detect, and give LÖVE / TIC-80 / AGS games (and Godot games with mouse menus) their Auto mapping
    when they have no controls yet. Never fails the import."""
    try:
        text = page_text(rec.itch_url, http) if fetch_page and rec.itch_url else None
        detect_game(lib, rec, text)
        rec = lib.get(rec.id)
        a = C.assignment(rec)
        eng = C.engine_for_system(rec.system)
        if (not a or a.get("auto")) and eng in ("love", "tic80", "ags", "godot"):
            if not C.use_auto(lib, rec.id) and eng == "godot" and a.get("auto"):
                C.set_assignment(lib, rec.id, "")     # reconverted without mouse menus: back to the game's own map
    except Exception:  # noqa: BLE001
        pass
