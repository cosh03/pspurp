"""project.godot [input] -> manifest input (G4 names) + psp_map (PSP button -> action(s))."""
import re

from common.variant import Obj, GDict

# Godot 4 key display names (core/os/keyboard.cpp _keycodes), by Key enum suffix; letters/digits/F-keys are generic
_NAMES = {
    "ESCAPE": "Escape", "TAB": "Tab", "BACKTAB": "Backtab", "BACKSPACE": "Backspace", "ENTER": "Enter",
    "KP_ENTER": "Kp Enter", "INSERT": "Insert", "DELETE": "Delete", "PAUSE": "Pause", "PRINT": "Print",
    "SYSREQ": "SysReq", "CLEAR": "Clear", "HOME": "Home", "END": "End", "LEFT": "Left", "UP": "Up", "RIGHT": "Right",
    "DOWN": "Down", "PAGEUP": "PageUp", "PAGEDOWN": "PageDown", "SHIFT": "Shift", "CTRL": "Ctrl", "CONTROL": "Ctrl",
    "META": "Meta", "ALT": "Alt", "CAPSLOCK": "CapsLock", "NUMLOCK": "NumLock", "SCROLLLOCK": "ScrollLock",
    "KP_MULTIPLY": "Kp Multiply", "KP_DIVIDE": "Kp Divide", "KP_SUBTRACT": "Kp Subtract", "KP_PERIOD": "Kp Period",
    "KP_ADD": "Kp Add", "MENU": "Menu", "SPACE": "Space", "EXCLAM": "Exclam", "QUOTEDBL": "QuoteDbl",
    "NUMBERSIGN": "NumberSign", "DOLLAR": "Dollar", "PERCENT": "Percent", "AMPERSAND": "Ampersand",
    "APOSTROPHE": "Apostrophe", "PARENLEFT": "ParenLeft", "PARENRIGHT": "ParenRight", "ASTERISK": "Asterisk",
    "PLUS": "Plus", "COMMA": "Comma", "MINUS": "Minus", "PERIOD": "Period", "SLASH": "Slash", "COLON": "Colon",
    "SEMICOLON": "Semicolon", "LESS": "Less", "EQUAL": "Equal", "GREATER": "Greater", "QUESTION": "Question",
    "AT": "At", "BRACKETLEFT": "BracketLeft", "BACKSLASH": "BackSlash", "BRACKETRIGHT": "BracketRight",
    "ASCIICIRCUM": "AsciiCircum", "UNDERSCORE": "UnderScore", "QUOTELEFT": "QuoteLeft", "BRACELEFT": "BraceLeft",
    "BAR": "Bar", "BRACERIGHT": "BraceRight", "ASCIITILDE": "AsciiTilde", "SUPER_L": "Meta", "SUPER_R": "Meta",
}
# G3 joypad button -> G4 button (or ("axis", n) for the analog triggers)
_G3_JOYB = {0: 0, 1: 1, 2: 2, 3: 3, 4: 9, 5: 10, 6: ("axis", 4), 7: ("axis", 5), 8: 7, 9: 8, 10: 4, 11: 6,
            12: 11, 13: 12, 14: 13, 15: 14}
_G3_JOYA = {0: 0, 1: 1, 2: 2, 3: 3, 6: 4, 7: 5}

# G4 default ui_* actions (Input::get_builtins, simplified to the PC/joypad events)
_DEFAULTS = {
    "ui_accept": [["key", "Enter"], ["key", "Kp Enter"], ["key", "Space"], ["joyb", 0]],
    "ui_select": [["key", "Space"], ["joyb", 3]],
    "ui_cancel": [["key", "Escape"], ["joyb", 1]],
    "ui_focus_next": [["key", "Tab"]],
    "ui_focus_prev": [["key", "Tab", "shift"]],
    "ui_left": [["key", "Left"], ["joyb", 13], ["joya", 0, -1.0]],
    "ui_right": [["key", "Right"], ["joyb", 14], ["joya", 0, 1.0]],
    "ui_up": [["key", "Up"], ["joyb", 11], ["joya", 1, -1.0]],
    "ui_down": [["key", "Down"], ["joyb", 12], ["joya", 1, 1.0]],
    "ui_page_up": [["key", "PageUp"]],
    "ui_page_down": [["key", "PageDown"]],
    "ui_home": [["key", "Home"]],
    "ui_end": [["key", "End"]],
}

# G4 joypad button -> PSP button
_JOY_PSP = {0: "cross", 1: "circle", 2: "square", 3: "triangle", 4: "select", 6: "start", 9: "l", 10: "r",
            11: "up", 12: "down", 13: "left", 14: "right"}
_KEY_PSP = {"Up": "up", "Down": "down", "Left": "left", "Right": "right", "W": "up", "S": "down", "A": "left", "D": "right"}
_FACE_ORDER = ["cross", "circle", "square", "triangle", "r", "l", "start", "select"]
_PREFER = [("start", ("pause", "menu", "start", "escape")), ("select", ("select", "map", "inventory")),
           ("cross", ("jump", "accept", "confirm", "shoot", "fire", "action", "interact", "attack", "select")),
           ("circle", ("cancel", "back", "dash", "run", "secondary")),
           ("square", ("attack", "shoot", "fire", "action", "interact", "use")),
           ("triangle", ("special", "switch", "swap", "item", "restart", "reset"))]
# keyboard-only developer/desktop actions: no free button (cross = "toggle_debug" or "toggle_fullscreen" broke menus)
_DEV_WORDS = ("debug", "fullscreen", "screenshot", "quit", "console", "cheat")
# Godot's own ui_* actions (engine-driven GUI navigation); a game's custom ui_* action (Vacant ui_escape) is a game action
_UI_BUILTIN = set(_DEFAULTS) | {"ui_menu", "ui_cut", "ui_copy", "ui_paste", "ui_undo", "ui_redo", "ui_focus_mode",
                                "ui_swap_input_direction", "ui_unicode_start"}
_UI_BUILTIN_PREFIX = ("ui_text_", "ui_graph_", "ui_filedialog_", "ui_colorpicker_", "ui_accessibility_")
# fallbacks when the game cleared ui_accept / ui_cancel (Vacant: Cross/Circle were dead, it reads ui_select + Esc)
_CONFIRM_KEYS = ("Enter", "Kp Enter", "Space", "Z", "E")
_CONFIRM_WORDS = ("accept", "confirm", "select", "interact", "action")
_BACK_WORDS = ("cancel", "back")
_BACK_KEYS = ("Backspace", "Escape")


def _builtin(a):
    return a in _UI_BUILTIN or a.startswith(_UI_BUILTIN_PREFIX)


def _dev(a):
    return any(w in a.lower() for w in _DEV_WORDS)


def _fkeys(evs):
    """bound to function keys only (F11 = fullscreen, F12 = screenshot, F1 = help overlay): a desktop action whatever its name"""
    return bool(evs) and all(e[0] == "key" and e[1][:1] == "F" and e[1][1:].isdigit() for e in evs)


def key_name_table(names, g3):
    api = names.api("3.6.3" if g3 else "4.4.1")
    enums = names.api_global("3.6.3" if g3 else "4.4.1")["enums"]
    tbl = enums.get("KeyList" if g3 else "Key", {})
    out = {}
    for en, code in sorted(tbl.items(), key=lambda kv: len(kv[0])):
        if code in out or not en.startswith("KEY_"):
            continue
        suf = en[4:]
        if suf in _NAMES:
            nm = _NAMES[suf]
        elif len(suf) == 1:
            nm = suf
        elif suf[0] == "F" and suf[1:].isdigit():
            nm = suf
        elif suf.startswith("KP_") and suf[3:].isdigit():
            nm = "Kp " + suf[3:]
        else:
            nm = suf.title().replace("_", "")
        out[code] = nm
    return out


def _event(ev, g3, keys, rep):
    if not isinstance(ev, Obj):
        return None
    p = ev.props.to_dict()
    c = ev.cls
    if c == "InputEventKey":
        code = 0
        for k in (("physical_scancode", "scancode") if g3 else ("keycode", "physical_keycode", "key_label")):
            if p.get(k):
                code = p[k]
                break
        if not code and p.get("unicode"):
            code = ord(chr(p["unicode"]).upper()) if p["unicode"] < 0x110000 else 0
        nm = keys.get(code)
        if nm is None:
            if 32 < code < 127:
                nm = chr(code).upper()
            else:
                rep("input key code %r unknown" % code)
                return None
        mods = [m for m, ks in (("shift", ("shift", "shift_pressed")), ("ctrl", ("control", "ctrl_pressed")),
                                ("alt", ("alt", "alt_pressed")), ("meta", ("meta", "meta_pressed"))) if any(p.get(x) for x in ks)]
        return ["key", nm] + ([",".join(mods)] if mods else [])
    if c == "InputEventJoypadButton":
        b = p.get("button_index", 0)
        if g3:
            b = _G3_JOYB.get(b, b)
            if isinstance(b, tuple):
                return ["joya", b[1], 1.0]
        return ["joyb", b]
    if c == "InputEventJoypadMotion":
        a = p.get("axis", 0)
        if g3:
            a = _G3_JOYA.get(a, a)
        return ["joya", a, float(p.get("axis_value", 1.0))]
    if c == "InputEventMouseButton":
        return ["mouseb", p.get("button_index", 1)]
    rep("input event %s dropped" % c)
    return None


def build(proj, names, rep):
    g3 = proj.godot == 3
    keys = key_name_table(names, g3)
    inp, order = {}, []
    other_pad = set()   # actions bound to a second/third gamepad only (local multiplayer P2): not on the PSP pad
    for k, v in proj.section("input"):
        if not isinstance(v, GDict):
            continue
        evs, pads = [], set()
        for ev in v.get("events") or []:
            if isinstance(ev, Obj) and ev.cls in ("InputEventJoypadButton", "InputEventJoypadMotion"):
                d = ev.props.to_dict().get("device", 0)
                pads.add(d)
                if isinstance(d, int) and d > 0:
                    continue    # the PSP pad is device 0: Godot never matches it against device 1+ events
            e = _event(ev, g3, keys, rep)
            if e and e not in evs:
                evs.append(e)
        if pads and all(isinstance(d, int) and d > 0 for d in pads):
            other_pad.add(k)
        inp[k] = {"deadzone": v.get("deadzone", 0.5), "ev": evs}
        order.append(k)
    for k, evs in _DEFAULTS.items():
        if k not in inp:
            inp[k] = {"deadzone": 0.5, "ev": [list(e) for e in evs]}
    return inp, order, psp_map(inp, order, other_pad)


def pointer_map(m, inp):
    """psp_map of a game played with the pointer (mouseui: stick = cursor, Cross = left click). Actions on mouse buttons only:
    a left-button one needs no PSP button (the click is its event); a right / middle one may not share Cross, where every click
    would send it too (Amber Forest: right_mouse puts the picked card back) -> Square, else Triangle, else beside Circle's."""
    only = {}
    for a, v in inp.items():
        b = {e[1] for e in v["ev"] if e[0] == "mouseb"}
        if b and len(b) == len(v["ev"]):
            only[a] = 1 in b
    if not only:
        return m
    out = {btn: [a for a in lst if a not in only] for btn, lst in m.items()}
    out = {btn: lst for btn, lst in out.items() if lst}
    placed = {a for lst in m.values() for a in lst}
    for a in [a for a in inp if a in placed and only.get(a) is False]:
        old = next(btn for btn, lst in m.items() if a in lst)
        if old != "cross":
            out.setdefault(old, []).append(a)
            continue
        btn = next((b for b in ("square", "triangle") if all(_builtin(x) for x in out.get(b, ()))), "circle")
        out.setdefault(btn, []).append(a)
    return out


_ESC = re.compile(r"""(?:KEY_ESCAPE|\bKey(?:List)?\.Escape|["']ui_cancel["'])([^\n]*)""")
_QUIT = re.compile(r"\bquit\s*\(", re.I)


def _always_quits(name, texts):
    """a function of this name (GDScript, C#) has quit() as a statement of its own, not under a condition"""
    for t in texts:
        m = re.search(r"(?m)^([ \t]*)(?:static[ \t]+)?func[ \t]+%s\b[^\n]*:[ \t]*([^\n]*)\n" % re.escape(name), t)
        if m:
            ind = None
            if re.match(r"[^:=\n]*\bquit\s*\(", m.group(2)):
                return True
            for ln in t[m.end():].split("\n"):
                if not ln.strip():
                    continue
                w = len(ln) - len(ln.lstrip())
                if w <= len(m.group(1)):
                    break
                ind = ind or w
                if w == ind and re.match(r"[^:=]*\bquit\s*\(", ln):
                    return True
        m = re.search(r"\b(?!new\b|return\b|await\b|else\b)\w+[ \t]+%s\s*\([^()]*\)\s*(\{|=>)" % re.escape(name), t)
        if m:
            if m.group(1) == "=>":
                if _QUIT.search(t[m.end():].split(";")[0]):
                    return True
                continue
            depth, stmt = 1, ""
            for c in t[m.end():]:
                depth += (c == "{") - (c == "}")
                if not depth:
                    break
                if c in ";{}":
                    if depth == 1 and _QUIT.search(stmt) and not re.match(r"\s*(?:if|else|while|for|foreach|switch)\b", stmt):
                        return True
                    stmt = ""
                else:
                    stmt += c
    return False


def _esc_quits(texts):
    """a script ends the game on Escape: quit() right behind the test of the key (same line, or the first one of its block), or in a
    function called there"""
    texts = [re.sub(r"(?m)(?:#|//)[^\n]*$", "", t) for t in texts]
    for t in texts:
        for m in _ESC.finditer(t):
            do = m.group(1).strip()
            if do and not re.search(r":\s*\S", do) and do[-1] not in ";,":   # the block starts on the next line
                do += "\n" + next((x for x in t[m.end():].split("\n") if x.strip(" \t\r{")), "")
            if _QUIT.search(do):
                return True
            for obj, name in re.findall(r"(?:\b(\w+)\s*\.\s*)?\b(\w+)\s*\(", do):
                if _always_quits(name, [t] if obj in ("", "self", "this") else texts):
                    return True
    return False


def esc_button(m, inp, joy, texts):
    """{"start": "Escape"}: Start sends the Escape key when the game has no use for Start of its own (no action on it in the
    psp_map m, not among joy = the joypad buttons scripts read themselves). Scripts test KEY_ESCAPE without an input action for
    their pause and save menu, and a PSP has no such key. Not when Escape only ends the game (a quit / debug action on it, or a
    script that says so, _esc_quits): Start is pressed by habit."""
    if m.get("start") or "start" in joy:
        return {}
    if any(_dev(a) and ["key", "Escape"] in v["ev"] for a, v in inp.items()):
        return {}
    if _esc_quits(texts):
        return {}
    return {"start": "Escape"}


def psp_map(inp, order, skip=()):
    """PSP button -> list of actions. Joypad bindings first, then keyboard arrows/WASD, then the rest by name
    (Escape-bound game action -> Start). Cross/Circle get ui_accept/ui_cancel only when the game kept events on them,
    else (button still empty) the game's confirm (Enter/Space/Z/E or named) / back (named, Backspace, Escape) action.
    skip: actions meant for another gamepad (their keyboard keys are a second player's, not the PSP's)."""
    m = {}
    acts = list(order) + [a for a in inp if a not in order]

    def live(a):
        return a in inp and a not in skip and bool(inp[a]["ev"])

    def keyed(a, keys):
        return any(["key", k] in inp[a]["ev"] for k in keys)

    def pick(keys=(), words=(), avoid=()):
        """first live non-dev action bound to keys (earlier key wins), else first named with one of words"""
        cand = [a for a in acts if live(a) and not _dev(a) and a not in avoid]
        for k in keys:
            for a in cand:
                if keyed(a, (k,)):
                    return a
        for a in cand:
            if any(w in a.lower() for w in words):
                return a
        return None

    def add(btn, act):
        lst = m.setdefault(btn, [])
        if act not in lst:
            lst.append(act)

    for act in acts:
        if act in skip:
            continue
        for ev in inp[act]["ev"]:
            if ev[0] == "joyb" and ev[1] in _JOY_PSP:
                add(_JOY_PSP[ev[1]], act)
            elif ev[0] == "joya" and ev[1] in (0, 1):
                add({(0, -1): "left", (0, 1): "right", (1, -1): "up", (1, 1): "down"}[(ev[1], -1 if ev[2] < 0 else 1)], act)
            elif ev[0] == "joya" and ev[1] in (4, 5):
                add("l" if ev[1] == 4 else "r", act)
            elif ev[0] == "key" and ev[1] in _KEY_PSP and len(ev) == 2:
                if ev[1] in ("W", "A", "S", "D") and act.startswith("ui_"):
                    continue
                add(_KEY_PSP[ev[1]], act)
    # keyboard/mouse-only game actions: give each a free button (named preference first)
    bound = {a for lst in m.values() for a in lst}
    free = [a for a in order if a not in bound and a not in skip and not _builtin(a) and not _dev(a) and not _fkeys(inp[a]["ev"])]
    # no event at all (a script binds it later) but named after a direction: the d-pad
    for a in list(free):
        d = re.search(r"(?:^|_)(up|down|left|right)$", a.lower())
        if d and not inp[a]["ev"] and not a.startswith("ui_") and all(_builtin(x) for x in m.get(d[1], ())):
            add(d[1], a)
            free.remove(a)
    used = {b for b in m if not all(_builtin(x) for x in m[b])}
    # two actions on the same keys (Ravenhaul: "receive_payment" = R by key code, "payment_shortcut" = R by place) are one button
    twins, by_keys = {}, {}
    for a in free:
        ks = tuple(sorted(map(repr, inp[a]["ev"])))
        if ks and by_keys.setdefault(ks, a) != a:
            twins[a] = by_keys[ks]
    free = [a for a in free if a not in twins]
    # a game's own ui_* actions (ui_escape, ui_1..ui_7 choice keys) are menu keys: only Start (pause/Esc) takes them
    for btn, words in _PREFER:
        if btn in used:
            continue
        if btn == "start":    # pause/menu/Esc action, never one named as a back key (menu_back, ui_cancel_menu)
            cand = [a for a in free if not any(w in a.lower() for w in _BACK_WORDS)]
        else:
            cand = [a for a in free if not a.startswith("ui_")]
        hit = [a for a in cand if any(w in a.lower() for w in words)]
        if btn == "start" and not hit:    # the game's Esc action (pause menu)
            hit = [a for a in cand if keyed(a, ("Escape",))]
        if hit:
            add(btn, hit[0])
            used.add(btn)
            free.remove(hit[0])
    for a in [a for a in free if not a.startswith("ui_")]:
        for btn in _FACE_ORDER:
            if btn not in used:
                add(btn, a)
                used.add(btn)
                break
    for a, first in twins.items():
        for btn in [b for b in m if first in m[b]]:
            add(btn, a)
    # accept/cancel: Godot's own when the game kept them, else its real confirm/back action on a still-empty button
    if live("ui_accept"):
        add("cross", "ui_accept")
    elif "cross" not in m:
        a = pick(_CONFIRM_KEYS, _CONFIRM_WORDS, avoid=("ui_cancel",))
        if a:
            add("cross", a)
    # Cross holds nothing of the game itself: it also takes the game action on Enter/Space, as those keys do both on a keyboard
    if all(_builtin(a) for a in m.get("cross", ())):
        own = [a for a in acts if live(a) and not _builtin(a) and not _dev(a) and not a.startswith("ui_")]
        a = next((a for k in ("Enter", "Space") for a in own if keyed(a, (k,))), None)
        if a:
            add("cross", a)
    if live("ui_cancel"):
        add("circle", "ui_cancel")
    elif "circle" not in m:
        a = pick((), _BACK_WORDS) or pick(_BACK_KEYS, avoid=m.get("cross", ()))
        if a:
            add("circle", a)
    for d in ("up", "down", "left", "right"):
        if live("ui_" + d):
            add(d, "ui_" + d)
    return m
