"""Does the game need a mouse pointer? Clickable menus without keyboard/joypad focus navigation.

Godot GUI buttons react to ui_accept / ui_up... only while one of them has focus, and nothing has focus until a script
calls grab_focus() (Godot does not focus a control by itself). A project whose menus are Buttons wired to "pressed"
(or scripts reading mouse clicks / the pointer position) and that never calls grab_focus() can only be played with a
pointer: on the PSP that is the analog stick as a mouse cursor and Cross as the left click (the app's default for such
games; HW test 2026-12-17, Sparrowworks Sokoban: no button did anything until stick = mouse, CROSS = mouse:1).

scan(files, inp) reads the project's .tscn / .gd text (regex, no parse: it must also see scripts gd2lua cannot
convert) and returns {"mouse": bool, "why": [...], "clicks": n, "buttons": n, "focus": bool, "grabs": n}. Editor plugins
(addons/<x>/ with plugin.cfg) are skipped for the mouse evidence (their dock UIs are editor-only). Reading the pointer
position alone is weak evidence (a debug key, a flashlight that follows the mouse): it counts only when the game also
clicks (a mouse-button InputMap action in ``inp`` or clicks read in a script).

"focus" = the menus navigate with the buttons. Grabs counted: grab_focus() in the game's own files and in plugin files the
game reaches (res:// paths, followed through the plugin: a menu template yes, an editor dock no); not one that only
follows the pointer (same line as mouse_entered). One grab against many click targets (a save menu, a dialogue box) does
not make the rest reachable: CLICKS_PER_GRAB clicks per grab and more is still a mouse game (home, Pyre Lookout,
Sovereign: 20-140 to 1; pad games: Gyra, Mother Encore under 5 to 1). A game with joypad bindings of its own, no
mouse-button action and a grab_focus() anywhere keeps its buttons: it was made for a pad. Back / Guide / Start alone
(MENU_PAD: a pause key) do not make it one: nothing on such a pad could reach a click target (Ritual Bound).
"""
import os
import re

BUTTON_TYPES = ("Button", "TextureButton", "CheckBox", "CheckButton", "LinkButton", "MenuButton", "OptionButton",
                "ColorPickerButton", "BaseButton")
_CLICK_SIGNALS = ("pressed", "button_down", "button_up", "toggled", "gui_input", "input_event")
_RE_NODE = re.compile(r'^\[node [^\]]*\btype="(\w+)"', re.M)
_RE_CONN = re.compile(r'^\[connection signal="(\w+)"', re.M)
_RE_FOCUS = re.compile(r"\bgrab_focus\b|\bgrab_click_focus\b")
# script evidence: wiring a click signal, overriding the pointer callbacks, reading the pointer
CLICKS_PER_GRAB = 8
MENU_PAD = (4, 5, 6)    # Back, Guide, Start (4.x numbers; inputmap.py translates the 3.x ones)
_RE_RES = re.compile(r"res://([^\"'\s)]+)")
_POINTER = "reads the pointer position"
_RE_SCRIPT = [
    ("click signal connected in a script",
     re.compile(r'\.\s*(?:%s)\s*\.\s*connect\s*\(|\bconnect\s*\(\s*["\'](?:%s)["\']'
                % ("|".join(_CLICK_SIGNALS), "|".join(_CLICK_SIGNALS)))),
    ("_gui_input / _input_event handler", re.compile(r"^\s*func\s+_(?:gui_input|input_event)\s*\(", re.M)),
    ("reads mouse buttons", re.compile(r"\bInputEventMouseButton\b|\bMOUSE_BUTTON_LEFT\b|\bBUTTON_LEFT\b")),
    (_POINTER, re.compile(r"\bget_(?:global_|local_)?mouse_position\s*\(")),
]
_RE_EXTENDS_BUTTON = re.compile(r"^\s*extends\s+(?:%s)\b" % "|".join(BUTTON_TYPES), re.M)


def _plugin_dirs(files):
    return {os.path.dirname(p) for p in files if os.path.basename(p) == "plugin.cfg"}


def _in_plugin(p, plugins):
    d = os.path.dirname(p)
    while d and d not in plugins:
        nd = os.path.dirname(d)
        if nd == d:
            return False
        d = nd
    return bool(d)


def _read(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _grabs(txt):
    n = 0
    for m in _RE_FOCUS.finditer(txt):
        a, b = txt.rfind("\n", 0, m.start()) + 1, txt.find("\n", m.end())
        n += "mouse_entered" not in txt[a:b if b >= 0 else len(txt)]
    return n


def _reached(plug, refs):
    """Plugin files the game uses: {path: (grabs, res refs)}, refs = res paths named in the game's own files -> grabs."""
    left, todo, n = dict(plug), set(refs), 0
    while todo:
        hit = [p for p in left if any(p.replace(os.sep, "/").endswith("/" + r) for r in todo)]
        todo = set()
        for p in hit:
            g, r = left.pop(p)
            n += g
            todo |= r
    return n


_CODE = (".gd", ".cs", ".tscn", ".tres")
_RE_UID = re.compile(r"uid://\w+")
_RE_REL = re.compile(r"""["'](\.{0,2}[\w/. -]+\.(?:gd|cs|tscn|tres))["']""")
_RE_CLASS = re.compile(r"^\s*class_name\s+(\w+)", re.M)
_RE_WORD = re.compile(r"\b[A-Z]\w*")
_RE_EDITOR = re.compile(r"^\s*extends\s+EditorPlugin\b", re.M)


def editor_only(files, root, run, uids):
    """Files of editor plugins (addons/<x>/ with a plugin.cfg, or, as an exported game recovered into a project has none, with an
    EditorPlugin script) the game never reaches. run: the main scene and the autoloads.
    Reached: named by a file of the game or by a reached plugin file (res:// path, also of a folder; uid; path relative to the
    file; class_name). project.godot does not count: it lists every plugin and (3.x) every class."""
    def rel(p):
        return os.path.relpath(p, root).replace(os.sep, "/")
    plugins = _plugin_dirs(files)
    for p in files:
        d = rel(p).split("/")
        if d[0] == "addons" and len(d) > 2 and p.endswith(".gd"):
            top = os.path.join(root, "addons", d[1])
            if top not in plugins and _RE_EDITOR.search(_read(p)):
                plugins.add(top)
    if not plugins:
        return set()

    def names(txt, at, script):
        out = set(_RE_RES.findall(txt)) | {(uids.get(u) or "")[6:] for u in _RE_UID.findall(txt)}
        if script:
            out |= {os.path.normpath(os.path.join(os.path.dirname(at), m)).replace(os.sep, "/") for m in _RE_REL.findall(txt)}
        return out, set(_RE_WORD.findall(txt)) if script else set()
    left, cls, paths, words, inside = {}, {}, {r[6:] for r in run if r}, set(), {rel(p): p for p in files if _in_plugin(p, plugins)}
    for p in files:
        if p.lower().endswith(_CODE):
            r, script = rel(p), p.lower().endswith((".gd", ".cs"))
            txt = _read(p)
            got = names(txt, r, script)
            if r in inside:
                left[r] = got
                m = _RE_CLASS.search(txt) if script else None
                if m:
                    cls[m.group(1)] = r
            else:
                paths |= got[0]
                words |= got[1]
    reached = set()
    while paths or words:
        paths |= {cls[w] for w in words if w in cls}
        dirs = tuple(d for d in paths if d.endswith("/") and d.count("/") > 1)
        hit = {r for r in inside if r not in reached and (r in paths or (dirs and r.startswith(dirs)))}
        reached |= hit
        paths, words = set(), set()
        for r in hit:
            a, b = left.get(r, ((), ()))
            paths.update(a)
            words.update(b)
    return {p for r, p in inside.items() if r not in reached}


def scan(files, inp=None):
    plugins = _plugin_dirs(files)
    buttons = clicks = pointer = grabs = 0
    plug, refs = {}, set()
    why = {}
    for p in files:
        ext = os.path.splitext(p)[1].lower()
        if ext not in (".tscn", ".gd"):
            continue
        txt = _read(p)
        res = {r for r in _RE_RES.findall(txt) if r.startswith("addons/")}
        if _in_plugin(p, plugins):
            plug[p] = (_grabs(txt), res)
            continue
        refs |= res
        grabs += _grabs(txt)
        if ext == ".tscn":
            buttons += sum(1 for t in _RE_NODE.findall(txt) if t in BUTTON_TYPES)
            n = sum(1 for s in _RE_CONN.findall(txt) if s in _CLICK_SIGNALS)
            if n:
                clicks += n
                why["click signal wired in a scene"] = why.get("click signal wired in a scene", 0) + n
        else:
            if _RE_EXTENDS_BUTTON.search(txt):
                buttons += 1
            for label, rx in _RE_SCRIPT:
                n = len(rx.findall(txt))
                if n:
                    if label == _POINTER:
                        pointer += n
                    else:
                        clicks += n
                    why[label] = why.get(label, 0) + n
    mouse_acts = sorted(k for k, v in (inp or {}).items()
                        if any(e and e[0] == "mouseb" for e in (v or {}).get("ev") or []))
    if pointer and (clicks or mouse_acts):
        clicks += pointer
        if mouse_acts and not why.keys() - {_POINTER}:
            why["mouse-button action %s" % ", ".join(mouse_acts[:3])] = len(mouse_acts)
    elif pointer:
        why.pop(_POINTER, None)
    anywhere = grabs + sum(g for g, _ in plug.values())
    grabs += _reached(plug, refs)
    pad = not mouse_acts and any(e and (e[0] == "joya" or e[0] == "joyb" and e[1] not in MENU_PAD)
                                 for k, v in (inp or {}).items() if not k.startswith("ui_") for e in (v or {}).get("ev") or [])
    focus = (pad and anywhere > 0) or (grabs > 0 and clicks < CLICKS_PER_GRAB * grabs)
    mouse = clicks > 0 and not focus
    out = {"mouse": mouse, "clicks": clicks, "buttons": buttons, "focus": focus, "grabs": grabs,
           "why": ["%s (%d)" % (k, v) for k, v in sorted(why.items(), key=lambda kv: -kv[1])]}
    if focus and clicks:
        out["why"].append("grab_focus() found: menus navigate with the buttons")
    return out
