"""PSPURP Ren'Py converter: screen-language subset -> screens.bin (compact UI tree). MIT.

Used by convert.py (the module object is passed in as `cv`). Supported: screen/use/frame/window/vbox/hbox/grid/fixed/
side/viewport (as fixed)/text/label/textbutton/imagebutton/button/image/add/null/imagemap/hotspot/timer/key/bar,
if/elif/else/showif (folded into per-node conditions), default, screen parameters, style/style_prefix (colours,
backgrounds, padding, positions from `style` blocks and gui.* defines). Actions: Jump, Call, Return, SetVariable,
SetScreenVariable/SetLocalVariable, ToggleVariable/ToggleScreenVariable, Show/Hide/ToggleScreen, If, Play/Stop,
Start, ShowMenu (built-in save/load/preferences/history), MainMenu, Quit, NullAction. Statements: call/show/hide
screen and renpy.call_screen/show_screen/hide_screen. Everything else is dropped and listed in report.txt.

screens.bin (little endian int32 words): 'RSC1', nscreen, nnode, nact, NF, main_menu var, _return var,
main_menu screen (-1 = built-in title), then per screen: name sid, root node, flags, tag sid, ndefault,
(var, expr) * ndefault; then nnode * NF node words (field order FIELDS, mirrored by Node in psp/screen.c);
then nact action words. An action list at offset o: words[o] = n, then n * (type, a, b, c).
"""
import ast, copy, os, re, struct, sys

cv = None                      # the convert module
SCREENS = {}                   # name -> (params src, Line)
STYLES = {}                    # name -> {'parent': str|None, 'props': [(name, src)]}
CALLS = {}                     # screen name -> [(positional arg srcs, {kw: src})] at its literal call sites
IDS = {}                       # screen name -> id
DEFS = {}                      # id -> compiled screen dict
NODES = []; ACT = [0]           # ACT[0]: shared empty list
JUMPFIX = []                   # (index in ACT, label)
USED_UNSUP = set()

OP_SCREEN = 64
NONE = -0x7fffffff
FRAC = 0x10000000              # fraction f is stored as FRAC + round(f * 10000)
DYN = 0x30000000               # DYN + expression id: a position the player evaluates (int = game px, float = fraction)
T = dict(FIXED=1, VBOX=2, HBOX=3, GRID=4, FRAME=5, TEXT=6, TEXTBUTTON=7, IMAGEBUTTON=8, BUTTON=9, IMAGE=10, NULL=11,
         IMAGEMAP=12, HOTSPOT=13, TIMER=14, KEY=15, BAR=16, FOR=17, INPUT=18, SET=19)
FIELDS = ('type cond kid0 nkids xpos ypos xanchor yanchor xoff yoff w h xmax ymax xmin ymin xfill yfill spacing cols '
          'padx pady text font color hcolor scolor icolor idle hover sidle shover insens bg hbg action sensitive selected '
          'hx hy hw hh timer repeat key bval brange bdelay bold flags ext').split()
# node extension words (field ext = offset into EXT, -1 none): (key, value) pairs ended by key 0
EXT_KEYS = dict(bord_l=1, bord_t=2, bord_r=3, bord_b=4, sbg=5, shbg=6, ibg=7, lead=8, text_xalign=9, text_yalign=10,
                text_align=11, rot=12, alpha=13, atl=14, lsp=15, fit=16, fg=17, vp=18, sfg=19, dimg=20, dc=21, df=22, bbase=23, bthumb=24, bthoff=25, bthumbh=26, txo=27, tyo=28,
                nat=29, bgw=30, bgh=31, bgx=32, bgy=33, vpid=34, bvp=35, bflags=36, bfg=37, bag=38, bbb=39, tbb=40,
                tmin=41, bstep=42, bvar=43, pdr=44, pdb=45, bga=46, fgw=47, fgh=48, fgx=49, fgy=50, fga=51, sayw=52, scps=53,
                vadj=54, onshow=55, onhide=56, dcol=57, trunc=58, gnd=59, dimgh=60, near=61, nside=62, side=63,
                bfore=64, bforeh=65, baft=66, bafth=67, fbb=68, abb=69, ol=70, olc=71)
# ol / olc: text outline (px at PSP scale, -1 = `outlines []`: none, not even the player's shadow) / its ABGR colour
# nat: bits of the background / foreground slots holding a plain image (Ren'Py draws an Image at its own size, only
# Frame() / Solid fill the window): 1 bg 2 hbg 4 sbg 8 shbg 16 ibg 32 fg 64 sfg. bgw/bgh/bgx/bgy: a Frame()
# background's own xysize / offsets. vpid: a viewport's id (string); bvp: the viewport a bar's X/YScrollValue
# shows (string); bflags 1 vertical 2 inverted, bfg/bag fore/aft gutter; bbb/tbb: base / thumb Frame borders packed
# l | t << 8 | r << 16 | b << 24; tmin: the thumb Frame's minimum length; bstep: adjustment step (value units);
# bvar: the variable a moved bar writes its new value to before its action (node action) runs
EXT = []
SIDE_POS = dict(tl=1, t=2, tr=3, l=4, c=5, r=6, bl=7, b=8, br=9)
A = dict(NULL=0, JUMP=1, JUMPX=2, CALL=3, RETURN=4, SETVAR=5, TOGGLE=6, SHOW=7, HIDE=8, TOGGLESCREEN=9, IF=10, PLAY=11,
         STOP=12, START=13, SHOWMENU=14, MAINMENU=15, QUIT=16,
         CODE=17, SHOWX=18, HIDEX=19, SCROLL=20, NOTICE=21, CAPFOCUS=22, CLRFOCUS=23, ACTV=24)   # SCROLL id-expr dir amount: Scroll(viewport id, "vertical increase", ...)   # SHOWX / HIDEX expr: a screen name computed at run time    # CODE pc: game code compiled by pycompile.py (Action subclasses, Function(game_fn))
MENUS = {'save': 1, 'load': 2, 'preferences': 3, 'history': 4}
# PSP buttons (psp ctrl bits) for `key` statements
KEYS = {'K_LEFT': 0x80, 'input_left': 0x80, 'focus_left': 0x80, 'K_RIGHT': 0x20, 'input_right': 0x20, 'focus_right': 0x20,
        'K_UP': 0x10, 'input_up': 0x10, 'focus_up': 0x10, 'K_DOWN': 0x40, 'input_down': 0x40, 'focus_down': 0x40,
        'K_RETURN': 0x4000, 'K_SPACE': 0x4000, 'K_KP_ENTER': 0x4000, 'mouseup_1': 0x4000, 'dismiss': 0x4000, 'input_enter': 0x4000,
        'button_select': 0x4000, 'rollforward': 0, 'K_ESCAPE': 0x2000, 'game_menu': 0x2000, 'mouseup_3': 0x2000,
        'input_cancel': 0x2000, 'hide_windows': 0x100, 'h': 0x100, 'rollback': 0x8000, 'mousedown_4': 0x8000}   # (player: L hides the box in mouse mode, Square = history; Triangle is the skip hold)
F_MODAL, F_OK, F_FOCUS, F_EXIT = 1, 2, 4, 8

# renpy.variant(...) on the PSP: a handheld console with a small screen (pc-only entries such as key bindings hide)
PSP_VARIANTS = ('console', 'small')
DISPLAYABLES = {'fixed', 'vbox', 'hbox', 'grid', 'vpgrid', 'frame', 'window', 'text', 'label', 'textbutton', 'imagebutton',
                'button', 'image', 'add', 'null', 'imagemap', 'hotspot', 'hotbar', 'timer', 'key', 'bar', 'vbar', 'side',
                'viewport', 'use', 'if', 'elif', 'else', 'showif', 'default', '$', 'python', 'on', 'has', 'for', 'input',
                'drag', 'draggroup', 'mousearea', 'transclude', 'nearrect', 'dismiss', 'areapicker', 'layer'}
PROP_RE = re.compile(r'^(?:(?:idle|hover|selected_idle|selected_hover|selected|insensitive|activate|selected_insensitive)_\w+|'
                     r'text_\w+|[xy]?(?:pos|anchor|align|offset|center|size|maximum|minimum|fill|spacing|padding|margin)|'
                     r'(?:left|right|top|bottom)_(?:padding|margin|bar|gutter)|action|clicked|hovered|unhovered|alternate|'
                     r'sensitive|selected|style|style_prefix|style_suffix|style_group|background|foreground|ground|idle|hover|'
                     r'insensitive|auto|at|id|tag|modal|zorder|variant|color|size|font|bold|italic|outlines|text_align|'
                     r'layout|justify|kerning|spacing|cols|rows|transpose|focus_mask|keysym|alt|tooltip|default_focus|'
                     r'focus|activate_sound|hover_sound|repeat|value|range|changed|draggable|mousewheel|pagekeys|scrollbars|'
                     r'child_size|edgescroll|xinitial|yinitial|side_\w+|caret|length|allow|exclude|prefix|suffix|'
                     r'copypaste|mask|area|pos|anchor|align|offset|xysize|maximum|minimum|xycenter|yfit|xfit|fit|'
                     r'thumb\w*|base_bar|left_bar|right_bar|top_bar|bottom_bar|bar_\w+|unscrollable|nearest|'
                     r'emphasize_audio|predict|cache|roll_forward|substitute|slow|slow_cps|slow_abortable|first_indent|'
                     r'rest_indent|line_spacing|line_leading|min_width|adjust_spacing|layer|box_\w+|order_reverse|'
                     r'black_color|vertical|antialias|hinting|mipmap|subpixel|mouse|arguments|properties|outline_scaling|'
                     r'textalign|text_style|button_\w+|insensitive_\w+|selected_\w+|hover_\w+|idle_\w+|xsize|ysize|'
                     r'shaper|ruby_style|altruby_style|underline|strikethrough|frame|parameters|width|height|released|[xy]adjustment|'
                     r'fore_gutter|aft_gutter|fore_bar|aft_bar|alpha|rotate|zoom|xzoom|yzoom)$')
EXPR_KW = {'or', 'and', 'not', 'in', 'is', 'if', 'else', 'for', 'lambda'}

def U(kind, text=''):
    cv.unsup('screen: ' + kind, text); CUR['unsup'] = CUR.get('unsup', 0) + 1
    CUR.setdefault('why', {}).setdefault(kind, text[:60])

CUR = {}                        # the screen being compiled

# ----------------------------------------------------------------------------------------------- collect
def collect(trees):
    def visit(lines):
        for ln in lines:
            t = ln.text
            m = re.match(r'(?:init\s+-?\d+\s+)?screen\s+([\w.]+)\s*(\(.*\))?\s*:', t)
            if m: SCREENS[m.group(1)] = (m.group(2) or '()', ln); continue
            m = re.match(r'(?:init\s+-?\d+\s+)?style\s+([\w.]+)(?:\s+is\s+([\w.]+))?\s*(:)?(.*)$', t)
            if m:
                var = [k.text for k in ln.kids if k.text.strip().startswith('variant ')]
                if var and not any(re.search(r'[\'"](pc|large|desktop)[\'"]', v) for v in var): continue   # phone/touch-only styles
                st = STYLES.setdefault(m.group(1), {'parent': None, 'props': []})
                if m.group(2): st['parent'] = m.group(2)
                rest = (m.group(4) or '').strip()
                if rest: st['props'] += props_of(lex(rest))
                for k in ln.kids: st['props'] += props_of(lex(k.text))
                continue
            # literal screen arguments at call sites (show/call screen x(...), Show("x", ...)): what a param can be
            for m in re.finditer(r'(?:^\s*(?:show|call)\s+screen\s+([\w.]+)\s*(\(.*\))\s*(?::|$|\bwith\b|\bnopredict\b|\bonlayer\b|\bzorder\b))', t):
                CALLS.setdefault(m.group(1), []).append(call_args(m.group(2)))
            for m in re.finditer(r'\b(?:Show|ShowMenu|ShowTransient|ToggleScreen)\(\s*[\'"]([\w.]+)[\'"]\s*((?:,[^()]*(?:\([^()]*\)[^()]*)*)?)\)', t):
                a, kw = call_args('(%s)' % m.group(2).lstrip(','))
                kw = {k: v for k, v in kw.items() if k not in ('transition', '_layer', '_zorder', '_tag', '_transient')}
                CALLS.setdefault(m.group(1), []).append((a, kw))
            # screen/style statements are init-time wherever they are (also inside labels / blocks)
            if ln.kids and not re.match(r'(init\s+-?\d+\s+)?(python|transform|image|define|default|layeredimage|translate|testcase)\b', t): visit(ln.kids)
    for tr in trees.values(): visit(tr)

def lex(t): return cv.lex(t)
def join(toks):
    """tokens -> source; multi-character operators (==, <=, !=, **, //) were split by the lexer"""
    out = ''; prev = None
    for k, v in toks:
        glue = prev is not None and prev[0] == 'p' and k == 'p' and ((v == '=' and prev[1] in '=<>!+-*/%') or (v == prev[1] and v in '*/'))
        glue = glue or (prev is not None and k == 's' and prev[1].lower() in ('f', 'r', 'b', 'rf', 'fr', 'rb', 'br', 'u'))   # f "x" -> f"x"
        out += v if (glue or not out) else ' ' + v
        prev = (k, v)
    return out

def split_args(toks, need_pos=False):
    """tokens -> (positional expression tokens, [(prop, expr source)]). A property name starts a new property at
    bracket depth 0 unless it continues an expression (after an operator or keyword) or the previous property
    has no value yet (`sensitive selected_x == 1`). need_pos: the statement takes a positional first (text,
    label, ...), so its first token is never a property, like in Ren'Py (`text tooltip style "x"`)."""
    pos, props, cur, depth, prev = [], [], None, 0, None
    for i, tk in enumerate(toks):
        k, v = tk
        if k == 'p' and v in '([{': depth += 1
        if k == 'p' and v in ')]}': depth -= 1
        starts = (depth == 0 and k == 'w' and PROP_RE.match(v) and v not in EXPR_KW and not (need_pos and i == 0) and
                  not (prev and ((prev[0] == 'p' and prev[1] not in ')]}') or prev[1] in EXPR_KW)) and
                  not (cur is not None and not cur[1]))
        if starts: cur = (v, []); props.append(cur)
        elif cur is not None: cur[1].append(tk)
        else: pos.append(tk)
        prev = tk
    return pos, [(n, join(e)) for n, e in props]

def props_of(toks):
    if toks and toks[0][1] == 'properties': return [('properties', join(toks[1:]))]
    pos, props = split_args(toks)
    return props

# ----------------------------------------------------------------------------------------------- static values
class Unknown(Exception): pass
def sval(src, depth=0):
    """static value of a Python expression (literals, gui.*/define names, arithmetic); raises Unknown"""
    if depth > 12: raise Unknown(src)
    try: n = ast.parse(src.strip(), mode='eval').body
    except SyntaxError: raise Unknown(src)
    return snode(n, depth)

def snode(n, depth):
    if isinstance(n, ast.Constant): return n.value
    if isinstance(n, ast.Tuple): return tuple(snode(e, depth) for e in n.elts)
    if isinstance(n, ast.List): return [snode(e, depth) for e in n.elts]
    if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub): return -snode(n.operand, depth)
    if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not): return not snode(n.operand, depth)
    if isinstance(n, ast.BinOp):
        a, b = snode(n.left, depth), snode(n.right, depth)
        try: return {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.Mult: lambda: a * b, ast.Div: lambda: a / b,
                     ast.FloorDiv: lambda: a // b, ast.Mod: lambda: a % b}[type(n.op)]()
        except Exception: raise Unknown(ast.unparse(n))
    if isinstance(n, ast.IfExp): return snode(n.body, depth) if snode(n.test, depth) else snode(n.orelse, depth)
    if isinstance(n, ast.JoinedStr):         # f"gui/{'hc/' if gui.x != 'default' else ''}a.png" with known values
        out = ''
        for p in n.values:
            if isinstance(p, ast.Constant): out += str(p.value); continue
            v = snode(p.value, depth)
            v = {115: str, 114: repr, 97: ascii}.get(p.conversion, lambda x: x)(v)
            spec = snode(p.format_spec, depth) if p.format_spec is not None else ''
            try: out += format(v, spec)
            except Exception: raise Unknown(ast.unparse(n))
        return out
    if isinstance(n, ast.BoolOp):
        v = None
        for e in n.values:
            v = snode(e, depth)
            if isinstance(n.op, ast.And) and not v: return v
            if isinstance(n.op, ast.Or) and v: return v
        return v
    if isinstance(n, ast.Compare):
        a = snode(n.left, depth)
        for op, r in zip(n.ops, n.comparators):
            b = snode(r, depth)
            try: ok = {ast.Eq: lambda: a == b, ast.NotEq: lambda: a != b, ast.Lt: lambda: a < b, ast.LtE: lambda: a <= b,
                       ast.Gt: lambda: a > b, ast.GtE: lambda: a >= b, ast.In: lambda: a in b, ast.NotIn: lambda: a not in b,
                       ast.Is: lambda: a is b, ast.IsNot: lambda: a is not b}[type(op)]()
            except Exception: raise Unknown(ast.unparse(n))
            if not ok: return False
            a = b
        return True
    if isinstance(n, ast.Call):
        fn = ast.unparse(n.func)
        if fn in ('_', '__', '_p') and n.args: return snode(n.args[0], depth)
        if fn in ('int', 'float', 'absolute') and n.args: return {'int': int, 'float': float, 'absolute': int}[fn](snode(n.args[0], depth))
        if fn == 'gui.preference' and len(n.args) >= 2: return snode(n.args[1], depth)      # the preference's default
        if fn == 'renpy.variant' and n.args:
            v = snode(n.args[0], depth); v = v if isinstance(v, (list, tuple)) else [v]
            return any(x in PSP_VARIANTS for x in v)
        raise Unknown(ast.unparse(n))
    if isinstance(n, (ast.Name, ast.Attribute)):
        nm = ast.unparse(n)
        if nm in ('True', 'False', 'None'): return {'True': True, 'False': False, 'None': None}[nm]
        if nm in CUR.get('bind', {}): return CUR['bind'][nm]                  # a variant's value (node_variants)
        if nm in CUR.get('locals', {}): raise Unknown(nm)
        if nm in cv.G.vars and nm not in cv.G.overrides and not (nm.startswith(('gui.', 'config.')) and nm in cv.G.decls):
            raise Unknown(nm)      # a game variable (default / assigned); gui.* / config.* defines stay constants
        src = cv.G.overrides.get(nm, cv.G.defines.get(nm))
        if src is None: raise Unknown(nm)
        return sval(src, depth + 1) if isinstance(src, str) else src
    raise Unknown(ast.unparse(n))

def try_sval(src, dflt=None):
    try: return sval(src)
    except Unknown: return dflt

# ----------------------------------------------------------------------------------------------- expressions (screen locals mangled)
def mangle(scr, name): return 'scr__%s__%s' % (scr.replace('.', '_'), name)

NVL_FIELDS = {'who': 0, 'what': 1, '_who_color': 2}   # _who_color: the speaker's Character color (int) or None
class Rename(ast.NodeTransformer):
    def __init__(self, values=True): self.values = values      # values: If(...) is a value (not an action list)
    def visit_Attribute(self, n):
        # the game's `nvl` screen: its dialogue entries are [who, what] lists in the player (Ren'Py's entry objects:
        # d.who / d.what, d.who_id / d.what_id = the "who" / "what" ids)
        if CUR.get('name') == 'nvl' and isinstance(n.value, ast.Name) and n.value.id in CUR.get('locals', {}):
            if n.attr in NVL_FIELDS:
                return ast.copy_location(ast.Subscript(self.visit(n.value), ast.Constant(NVL_FIELDS[n.attr]), ast.Load()), n)
            if n.attr in ('who_id', 'what_id'): return ast.copy_location(ast.Constant(n.attr[:-3]), n)
        self.generic_visit(n); return n
    def visit_Subscript(self, n):
        # renpy.current_screen().screen_name[0]: the (top-level) screen being compiled; `use`d screens are inlined
        if CUR.get('name') and ast.unparse(n.value) == 'renpy.current_screen().screen_name' \
                and isinstance(n.slice, ast.Constant) and n.slice.value == 0:
            return ast.copy_location(ast.Constant(CUR['name']), n)
        self.generic_visit(n); return n
    def visit_Name(self, n):
        loc = CUR.get('locals', {})
        if n.id in loc and isinstance(loc[n.id], tuple):      # a `for a, b in` element: loopvar[i]
            return ast.copy_location(ast.parse(loc[n.id][1], mode='eval').body, n)
        if n.id in loc: return ast.copy_location(ast.Name(id=loc[n.id], ctx=n.ctx), n)
        return n
    def visit_Call(self, n):
        fn = ast.unparse(n.func)
        if fn in ('ScreenVariableInputValue', 'LocalVariableInputValue') and n.args and isinstance(n.args[0], ast.Constant) \
                and n.args[0].value in CUR.get('locals', {}):
            n.args[0] = ast.Constant(CUR['locals'][n.args[0].value])
        if fn == 'renpy.variant':
            try: return ast.Constant(snode(n, 0))
            except Unknown: pass
        if fn == 'If' and n.args and self.values:          # If(cond, true=a, false=b) as a value (an action argument): a if cond else b
            kw = {k.arg: k.value for k in n.keywords if k.arg}
            t = n.args[1] if len(n.args) > 1 else kw.get('true', ast.Constant(None))
            f = n.args[2] if len(n.args) > 2 else kw.get('false', ast.Constant(None))
            return self.visit(ast.copy_location(ast.IfExp(test=n.args[0], body=t, orelse=f), n))
        self.generic_visit(n); return n

def expr(src, ms=False):
    """compile an expression in the current screen's scope; ms: numbers are seconds -> int milliseconds"""
    src = src.strip()
    if ms:
        v = try_sval(src)
        if isinstance(v, (int, float)) and not isinstance(v, bool): return cv.compile_expr(str(int(round(v * 1000))))
    try:
        tree = Rename().visit(ast.parse(src, mode='eval'))
        src2 = ast.unparse(tree)
    except SyntaxError:
        U('expression syntax', src); return cv.compile_expr('0')
    if ms:
        loc = set(CUR.get('locals', {}).values()) & set(CUR.get('ms', set()))
        if not (isinstance(tree.body, ast.Name) and tree.body.id in loc): src2 = '(%s) * 1000' % src2
    before = cv.LOG.get('expression', 0)
    e = cv.compile_expr(src2)
    if cv.LOG.get('expression', 0) != before: CUR['unsup'] = CUR.get('unsup', 0) + 1
    return e

def var_of(name):
    loc = CUR.get('locals', {})
    return cv.var_id(loc.get(name, name))

# ----------------------------------------------------------------------------------------------- geometry
def geom():
    return cv.geom()

def pos_val(v):
    """position/size value: int = game pixels -> PSP pixels, float = fraction"""
    if isinstance(v, bool): v = int(v)
    if isinstance(v, float): return FRAC + int(round(v * 10000))
    if isinstance(v, int): return int(round(v * geom()[0]))
    raise Unknown(repr(v))

# ----------------------------------------------------------------------------------------------- styles
def style_chain(name):
    out = []; seen = set()
    while name and name not in seen:
        seen.add(name); out.append(name)
        st = STYLES.get(name)
        if st and st['parent']: name = st['parent']; continue
        # implicit parent (Ren'Py): drop the first prefix component, again and again for undefined ones
        # (popup_showcase_frame -> showcase_frame -> frame)
        parts = name.split('_', 1)
        name = parts[1] if len(parts) > 1 else None
    return out[::-1]   # base first

# Ren'Py's own definitions of styles a game extends (renpy/common/00style.rpy): under the game's properties
RENPY_STYLES = {'vbar': [('bar_vertical', 'True')], 'vslider': [('bar_vertical', 'True')],
                'vscrollbar': [('bar_vertical', 'True'), ('bar_invert', 'True')]}
def style_props(name):
    props = []
    for s in style_chain(name):
        props += RENPY_STYLES.get(s.lstrip('_'), [])
        for k, v in STYLES.get(s, {}).get('props', []):
            if k == 'properties':
                m = re.match(r'gui\.(text|button|button_text|label_text)_properties\(\s*[\'"](\w+)[\'"]', v)
                if m: props += gui_props(m.group(1), m.group(2), accent=bool(re.search(r'accent\s*=\s*True', v)))
            else: props.append((k, v))
    return props

def gui_props(kind, k, accent=False):
    out = []
    if kind in ('button_text', 'text', 'label_text'):
        for st, key in (('idle_', 'idle_color'), ('hover_', 'hover_color'), ('selected_', 'selected_color'), ('insensitive_', 'insensitive_color'), ('', 'color')):
            # gui.text_properties(kind, accent=True) (say_label, labels): gui.<kind>_text_color, else gui.accent_color
            for cand in ('gui.%s_text_%s' % (k, key), 'gui.button_text_%s' % key if kind == 'button_text' else
                         ('gui.accent_color' if accent else 'gui.text_color') if key == 'color' else ''):
                if cand and cand in cv.G.defines: out.append((key if kind == 'button_text' else 'color', cand)); break
        for cand in ('gui.%s_text_xalign' % k,):
            if cand in cv.G.defines: out.append(('xalign', cand))
    return out

# ----------------------------------------------------------------------------------------------- nodes
_LEAD = re.compile(r'^((?:\{(?:=[\w.]+|font=[^}]+|size=\d+)\})+)(.*?)((?:\{/(?:=[\w.]*|font|size)\})*)$', re.S)
def lead_font(s, n):
    """a text whose leading tags pick a font ({=style} with a font, {font=...}, then {size=N}): the node is drawn in
    that font at that size (one baked font per text; the tags are taken off), else the text is unchanged"""
    m = _LEAD.match(s)
    if not m: return s
    ttf = size = None
    for t in re.findall(r'\{(=[\w.]+|font=[^}]+|size=\d+)\}', m.group(1)):
        if t.startswith('='):
            pr = dict(style_props(t[1:]))
            f = try_sval(pr['font']) if 'font' in pr else None
            if isinstance(f, str): ttf = f
            z = try_sval(pr['size']) if 'size' in pr else None
            if isinstance(z, (int, float)) and size is None: size = z
        elif t.startswith('font='): ttf = t[5:]
        else: size = int(t[5:])
    if not ttf: return s
    f = cv.VFSI.find(ttf, ('', 'fonts/', 'gui/fonts/')) if getattr(cv, 'VFSI', None) else None
    if not f: return s
    if not isinstance(size, (int, float)): size = cv.gui_val('text_size') or 22 * cv.G.screen_h / 720
    n['font'] = 2 + cv.screen_font(cv.VFSI.read(f), size * geom()[0])
    return m.group(2)

def new_node(typ, cond):
    n = {f: NONE for f in FIELDS}
    n.update(type=T[typ], cond=cond, kids=[], nkids=0, kid0=-1, xfill=0, yfill=0, cols=1, spacing=NONE, padx=NONE, pady=NONE,
             text=-1, font=0, color=0, hcolor=0, scolor=0, icolor=0, idle=-1, hover=-1, sidle=-1, shover=-1, insens=-1,
             bg=-1, hbg=-1, action=0, sensitive=-1, selected=-1, timer=-1, repeat=0, key=0, bval=-1, brange=-1, bdelay=-1,
             bold=-1, flags=0, ext=-1)
    return n

def frame_borders(src):
    """Frame(image, left, top, right, bottom) / Frame(image, Borders(...)) / Frame(image, gui.x_borders) -> borders in
    game pixels (l, t, r, b), or None (not a Frame, or no borders)"""
    try: n = ast.parse(src.strip(), mode='eval').body
    except SyntaxError: return None
    if not (isinstance(n, ast.Call) and ast.unparse(n.func) == 'Frame'): return None
    kw = {k.arg: k.value for k in n.keywords if k.arg}
    a = list(n.args[1:]) + [kw[k] for k in ('left', 'top', 'right', 'bottom') if k in kw]
    if not a: return None
    def val(x):
        try: return snode(x, 0)
        except Unknown: return None
    first = a[0]
    if isinstance(first, ast.Call) and ast.unparse(first.func) == 'Borders':
        v = [val(x) for x in first.args[:4]]
    elif isinstance(first, (ast.Name, ast.Attribute)) and ast.unparse(first).startswith('gui.') and isinstance(cv.G.defines.get(ast.unparse(first)), str):
        return frame_borders('Frame(None, %s)' % cv.G.defines[ast.unparse(first)])
    else: v = [val(x) for x in a[:4]]
    if not v or any(x is not None and not isinstance(x, (int, float)) for x in v): return None
    l = v[0] or 0; t = v[1] if len(v) > 1 and v[1] is not None else l
    r = v[2] if len(v) > 2 and v[2] is not None else l; b = v[3] if len(v) > 3 and v[3] is not None else t
    return (l, t, r, b) if (l or t or r or b) else None

def img_file(src):
    """displayable expression -> file id (images, solids, Frame()/movies degrade like the script's displayables)"""
    s = src.strip()
    try:
        t_ = ast.parse(s, mode='eval').body; s = ast.unparse(t_)     # the lexer's spacing: Solid ( "#fff" )
        if isinstance(t_, ast.IfExp):     # (A if cond else B): the branch the cond's known value picks, else A (the default setup's)
            try: c_ = try_sval(ast.unparse(t_.test))
            except Exception: c_ = None
            return img_file(ast.unparse(t_.orelse if c_ is not None and not c_ else t_.body))
    except SyntaxError: pass
    v = try_sval(s)
    if isinstance(v, str): s = repr(v)
    if s.startswith('Solid('):         # Solid(bright_pink_color): the colour's known value
        try:
            c = ast.parse(s, mode='eval').body; v2 = try_sval(ast.unparse(c.args[0])) if isinstance(c, ast.Call) and c.args else None
            if isinstance(v2, str): s = 'Solid(%r)' % v2
        except SyntaxError: pass
    if re.match(r'Transform\(', s):            # Transform(img, yzoom=-1): flipped / zoomed picture (baked)
        try:
            c = ast.parse(s, mode='eval').body
            if c.keywords and {k.arg for k in c.keywords} <= {'zoom', 'xzoom', 'yzoom', 'matrixcolor', 'rotate'}:
                f = cv.disp_file(s)
                if f is not None: return cv.file_id(*f)
            if c.keywords and len(c.args) == 1 and {k.arg for k in c.keywords} <= cv.IMG.SIZE_KW | {'fit', 'zoom'}:
                f = cv.IMG.fit_file(c.args[0], {k.arg: k.value for k in c.keywords}, 0)    # Transform(img, xsize=, fit=)
                if f: return cv.file_id(*f)
        except SyntaxError: pass
    if re.match(r'(Frame|im\.\w+|Transform|At)\(', s):
        m = re.search(r'(?:Frame|im\.\w+|Transform|At)\(\s*([\'"][^\'"]+[\'"]|[\w.]+)', s)
        try:                           # the first argument, any expression with a known value (f-strings too)
            c = ast.parse(s, mode='eval').body
            v2 = try_sval(ast.unparse(c.args[0])) if isinstance(c, ast.Call) and c.args else None
            if isinstance(v2, str): m = None; s = repr(v2)
            elif isinstance(c, ast.Call) and ast.unparse(c.func) in ('Frame', 'Transform', 'At') and c.args and isinstance(c.args[0], ast.Call):
                return img_file(ast.unparse(c.args[0]))       # Frame(Transform(img, matrixcolor=...), ...)
        except SyntaxError: pass
        if m:
            v2 = try_sval(m.group(1)); s = repr(v2) if isinstance(v2, str) else m.group(1)
    f = cv.disp_file(s)
    if f is None: U('image', src); return -1
    return cv.file_id(*f)

NAT_BIT = dict(bg=1, hbg=2, sbg=4, shbg=8, ibg=16, fg=32, sfg=64)
def set_nat(n, bit, on):
    x = n.setdefault('_x', {}); x['nat'] = (x.get('nat', 0) & ~bit) | (bit if on else 0)
    if not x['nat']: x.pop('nat')

def plain_image(v):
    """a background / foreground that is an image (drawn at its own size by Ren'Py), not a Frame / Solid / colour"""
    s = v.strip(); t = try_sval(s)
    if isinstance(t, str): return not t.startswith('#')
    if re.match(r'(Frame|Solid|Borders)\s*\(', s) or re.match(r'[ru]?["\']#', s): return False
    if re.match(r'(Transform|im\.\w+|At)\s*\(', s):          # a transformed image keeps its (transformed) size
        try: c = ast.parse(s, mode='eval').body
        except SyntaxError: return False
        if any(k.arg in ('xysize', 'size', 'xsize', 'ysize', 'fit') for k in getattr(c, 'keywords', [])): return False
        return bool(c.args) and plain_image(ast.unparse(c.args[0]))
    return bool(re.match(r'[fFrRuU]?["\']', s))

def frame_geom(n, v, fg=False):
    """Frame(img, ..., xysize=, xoffset=, yoffset=) / Transform(img, xysize=, align=, offset=): the background's /
    foreground's own size / offset / alignment inside the window (Ren'Py places it with its own style)"""
    try: c = ast.parse(v.strip(), mode='eval').body
    except SyntaxError: return
    if not (isinstance(c, ast.Call) and ast.unparse(c.func) in ('Frame', 'Transform')): return
    kw = {k.arg: k.value for k in c.keywords if k.arg}; sc = geom()[0]; x = n.setdefault('_x', {})
    pre = 'fg' if fg else 'bg'
    def num(e):
        try: r = snode(e, 0)
        except Unknown: return None
        return r if isinstance(r, (int, float)) and not isinstance(r, bool) else None
    def pair(k_):
        e = kw.get(k_)
        return (num(e.elts[0]), num(e.elts[1])) if isinstance(e, (ast.Tuple, ast.List)) and len(e.elts) == 2 else (None, None)
    w, h = pair('xysize'); ox, oy = pair('offset'); ax, ay = pair('align')
    w = num(kw['xsize']) if 'xsize' in kw else w; h = num(kw['ysize']) if 'ysize' in kw else h
    ox = num(kw['xoffset']) if 'xoffset' in kw else ox; oy = num(kw['yoffset']) if 'yoffset' in kw else oy
    ax = num(kw['xalign']) if 'xalign' in kw else ax; ay = num(kw['yalign']) if 'yalign' in kw else ay
    for val, key in ((w, 'w'), (h, 'h'), (ox, 'x'), (oy, 'y')):
        if val: x[pre + key] = int(round(val * sc))
    if ax is not None or ay is not None:      # packed: xalign * 1000 + 1 | (yalign * 1000 + 1) << 16, 0 = not set
        x[pre + 'a'] = (int(round(ax * 1000)) + 1 if ax is not None else 0) | (int(round(ay * 1000)) + 1 if ay is not None else 0) << 16

TF_LAYOUT = ('xysize', 'xsize', 'ysize', 'align', 'xalign', 'yalign', 'offset', 'xoffset', 'yoffset', 'pos', 'xpos',
             'ypos', 'anchor', 'xanchor', 'yanchor', 'xcenter', 'ycenter')
def transform_layout(n, src):
    """add Transform(Solid(c) / "#rgb", xysize=, align=, offset=): a colour fills the size the Transform gives it,
    placed by the Transform's own position properties"""
    try: c = ast.parse(src.strip(), mode='eval').body
    except SyntaxError: return
    if not (isinstance(c, ast.Call) and ast.unparse(c.func) == 'Transform' and len(c.args) == 1): return
    a = c.args[0]; av = try_sval(ast.unparse(a))
    solid = (isinstance(a, ast.Call) and ast.unparse(a.func) == 'Solid') or (isinstance(av, str) and av.startswith('#'))
    if not solid: return
    for k in c.keywords:
        if k.arg in TF_LAYOUT:
            try: apply_prop(n, k.arg, ast.unparse(k.value), CUR, True)
            except Unknown: pass

def exists_img(path):
    """a file, or an image name (declared with `image`, or automatic from a file under images/: "bg room idle")"""
    return cv.VFSI.find(path, ('', 'images/')) is not None or tuple(path.split()) in cv.G.images

def prefixed(v, st):
    """Frame("x_[prefix_]bar.png", ...) -> the state's picture (Ren'Py style prefix), else the unprefixed one"""
    if '[prefix_]' not in v: return v
    for p in (st, ''):
        m = re.search(r'([\'"])([^\'"]*\[prefix_\][^\'"]*)\1', v)
        if m and exists_img(m.group(2).replace('[prefix_]', p)): return v.replace('[prefix_]', p)
    return v.replace('[prefix_]', st)

def norm_bg(v):
    """a background source: a define naming a displayable (bubble.frame) -> its source; Transform(Frame(img, borders),
    xzoom=±1, yzoom=±1) -> Frame(Transform(img, xzoom=, yzoom=), borders mirrored) (a flipped frame = the flipped
    picture with the opposite borders)"""
    s = v.strip()
    for _ in range(4):
        if re.fullmatch(r'[A-Za-z_][\w.]*', s) and isinstance(cv.G.defines.get(s), str) and re.match(r'\s*(Frame|Transform)\(', cv.G.defines[s]):
            s = cv.G.defines[s].strip()
        else: break
    try: c = ast.parse(s, mode='eval').body
    except SyntaxError: return s
    if not (isinstance(c, ast.Call) and ast.unparse(c.func) == 'Transform' and len(c.args) == 1 and c.keywords
            and {k.arg for k in c.keywords} <= {'xzoom', 'yzoom'}): return s
    inner = norm_bg(ast.unparse(c.args[0]))
    zs = {}
    for k in c.keywords:
        try: zs[k.arg] = float(ast.literal_eval(k.value))
        except Exception: return s
    if any(abs(z) != 1 for z in zs.values()): return s
    try: fc = ast.parse(inner, mode='eval').body
    except SyntaxError: return s
    b = frame_borders(inner)
    if not (isinstance(fc, ast.Call) and ast.unparse(fc.func) == 'Frame' and fc.args and b): return s
    l_, t_, r_, b_ = b
    if zs.get('xzoom', 1) < 0: l_, r_ = r_, l_
    if zs.get('yzoom', 1) < 0: t_, b_ = b_, t_
    img = ast.unparse(fc.args[0])
    if all(z > 0 for z in zs.values()): return 'Frame(%s, %r, %r, %r, %r)' % (img, l_, t_, r_, b_)
    return 'Frame(Transform(%s, %s), %r, %r, %r, %r)' % (img, ', '.join('%s=%r' % kv for kv in zs.items()), l_, t_, r_, b_)

def pad_extra(n):
    """_pad4 (left, top, right, bottom game px) -> ext pdr / pdb (right / bottom minus left / top, PSP px)"""
    l_, t_, r_, b_ = n['_pad4']; sc_ = geom()[0]; x_ = n.setdefault('_x', {})
    x_['pdr'] = int(round((r_ - l_) * sc_)); x_['pdb'] = int(round((b_ - t_) * sc_))

def apply_prop(n, k, v, ctx, quiet=False):
    """one property onto node n; v = source text"""
    def sv():
        try: return sval(v)
        except Unknown:
            if not quiet: U('dynamic property ' + k, v)
            raise
    try:
        if k in ('xpos', 'ypos', 'xanchor', 'yanchor') and try_sval(v) is None and re.match(r'[A-Za-z_(]', v.strip()):
            before = cv.LOG.get('expression', 0); e = expr(v)       # xpos cup_positions[0]: evaluated by the player
            if cv.LOG.get('expression', 0) != before: U('dynamic property ' + k, v)
            else: n[k] = DYN + e; n.setdefault('_ex', set()).add(k)
        elif k in ('xpos', 'ypos', 'xanchor', 'yanchor'): n[k] = pos_val(sv()); n.setdefault('_ex', set()).add(k)
        elif k in ('xalign', 'yalign'):        # Ren'Py: an explicit xpos / xanchor on the same node beats xalign
            v_ = pos_val(float(sv())); ex = n.get('_ex', set())
            if k[0] + 'pos' not in ex: n[k[0] + 'pos'] = v_
            if k[0] + 'anchor' not in ex: n[k[0] + 'anchor'] = v_
        elif k in ('xcenter', 'ycenter'): n[k[0] + 'pos'] = pos_val(sv()); n[k[0] + 'anchor'] = pos_val(0.5)
        elif k in ('align', 'pos', 'anchor', 'offset', 'xysize', 'maximum', 'minimum', 'xycenter'):
            a, b = sv()
            if k in ('xysize', 'maximum', 'minimum'):     # Ren'Py: a None part leaves that axis alone
                ka, kb = dict(xysize=('w', 'h'), maximum=('xmax', 'ymax'), minimum=('xmin', 'ymin'))[k]
                if a is not None: n[ka] = pos_val(a)
                if b is not None: n[kb] = pos_val(b)
            elif k == 'align': n['xpos'] = n['xanchor'] = pos_val(float(a)); n['ypos'] = n['yanchor'] = pos_val(float(b))
            elif k == 'xycenter': n['xpos'], n['ypos'] = pos_val(a), pos_val(b); n['xanchor'] = n['yanchor'] = pos_val(0.5)
            elif k == 'offset': n['xoff'], n['yoff'] = pos_val(a), pos_val(b)
            else: n['x' + k], n['y' + k] = pos_val(a), pos_val(b)
        elif k in ('xoffset', 'yoffset'): n[k[0] + 'off'] = pos_val(sv())
        elif k in ('xsize', 'ysize', 'width', 'height') and v.strip() == 'None': n['w' if k[0] in 'xw' else 'h'] = NONE   # size from the content
        elif k in ('xsize', 'ysize', 'width', 'height') and try_sval(v) is None and re.match(r'[A-Za-z_(]', v.strip()):
            before = cv.LOG.get('expression', 0); e = expr(v)       # xsize w (a loop variable): evaluated by the player
            if cv.LOG.get('expression', 0) != before: U('dynamic property ' + k, v)
            else: n['w' if k[0] in 'xw' else 'h'] = DYN + e
        elif k in ('xsize', 'ysize', 'width', 'height'): n['w' if k[0] in 'xw' else 'h'] = pos_val(sv())
        elif k == 'fit':                   # an image in its xsize / ysize box: contain / scale-down keep the aspect (fill: stretched)
            fv = try_sval(v); x_ = n.setdefault('_x', {})
            x_['fit'] = (x_.get('fit', 0) & ~12) | {'contain': 4, 'scale-down': 8}.get(fv, 0)
        elif k in ('xfit', 'yfit'):
            x_ = n.setdefault('_x', {}); x_['fit'] = (x_.get('fit', 0) & ~(1 if k == 'xfit' else 2)) | ((1 if k == 'xfit' else 2) if sv() else 0)
        elif k == 'foreground':
            if '[prefix_]' in v:              # Ren'Py style prefix: idle_ / selected_idle_ images of a check button
                def pick(prefixes):        # Ren'Py tries the state prefixes in order, the first file that exists wins
                    for p in prefixes:
                        q = v.replace('[prefix_]', p); t = try_sval(q)
                        if isinstance(t, str) and exists_img(t): return img_file(q)
                    return -1
                f = pick(('idle_', '')); f2 = pick(('selected_idle_', 'selected_', 'idle_', ''))
                if f2 >= 0 and f2 != f: n.setdefault('_x', {})['sfg'] = f2
            else: f = img_file(v)
            if f >= 0: n.setdefault('_x', {})['fg'] = f; set_nat(n, NAT_BIT['fg'], plain_image(v)); frame_geom(n, v, True)
        elif k in ('selected_foreground', 'selected_idle_foreground'):
            f = img_file(v)
            if f >= 0: n.setdefault('_x', {})['sfg'] = f; set_nat(n, NAT_BIT['sfg'], plain_image(v))
        elif k in ('xmaximum', 'ymaximum') and n['type'] == T['BAR']:
            # Ren'Py: xsize = xminimum + xmaximum; a later maximum keeps the size as the minimum (a bar fills the
            # room it is offered up to its maximum)
            sz, mn = ('w', 'xmin') if k[0] == 'x' else ('h', 'ymin')
            if n[sz] != NONE and n[sz] < FRAC // 2: n[mn] = n[sz]; n[sz] = NONE
            n[k[0] + 'max'] = pos_val(sv())
        elif k in ('xmaximum', 'ymaximum', 'xminimum', 'yminimum'): n[k[0] + k[1:4]] = pos_val(sv())
        elif k in ('xfill', 'yfill'): n[k] = int(bool(sv()))
        elif k == 'area':
            x, y, w, h = sv(); n['xpos'], n['ypos'], n['w'], n['h'] = pos_val(x), pos_val(y), pos_val(w), pos_val(h)
        elif k in ('spacing', 'xspacing', 'yspacing', 'box_spacing'): n['spacing'] = pos_val(int(sv()))
        elif k in ('padding', 'xpadding', 'ypadding', 'left_padding', 'top_padding'):
            p = sv()
            if k == 'padding':
                p = p if isinstance(p, tuple) else (p, p)
                n['padx'], n['pady'] = pos_val(int(p[0])), pos_val(int(p[1]))
                x_ = n.setdefault('_x', {}); sc_ = geom()[0]      # (left, top, right, bottom): the extra right / bottom
                x_['pdr'] = int(round((p[2] - p[0]) * sc_)) if len(p) == 4 else 0
                x_['pdb'] = int(round((p[3] - p[1]) * sc_)) if len(p) == 4 else 0
                n['_pad4'] = [int(p[0]), int(p[1]), int(p[2 % len(p)]), int(p[3 % len(p)])]
            elif k in ('xpadding', 'left_padding'):
                n['padx'] = pos_val(int(p))
                if '_pad4' in n:
                    n['_pad4'][0] = int(p)
                    if k == 'xpadding': n['_pad4'][2] = int(p)
            else:
                n['pady'] = pos_val(int(p))
                if '_pad4' in n:
                    n['_pad4'][1] = int(p)
                    if k == 'ypadding': n['_pad4'][3] = int(p)
            if '_pad4' in n: pad_extra(n)
        elif k in ('right_padding', 'bottom_padding'):
            # the player pads left / top on both sides plus an extra right / bottom (pdr / pdb): Ren'Py's own
            # right / bottom padding is that extra over the left / top one
            p = int(sv()); sc_ = geom()[0]
            if '_pad4' not in n:
                l_, t_ = (int(round(n[a] / sc_)) if isinstance(n.get(a), int) and 0 <= n[a] < FRAC else 0
                          for a in ('padx', 'pady'))
                n['_pad4'] = [l_, t_, l_, t_]
            n['_pad4'][2 if k[0] == 'r' else 3] = p; pad_extra(n)
        elif k in ('background', 'idle_background', 'hover_background', 'selected_background', 'selected_idle_background',
                   'selected_hover_background', 'insensitive_background'):
            slot = {'background': 'bg', 'idle_background': 'bg', 'hover_background': 'hbg', 'selected_background': 'sbg',
                    'selected_idle_background': 'sbg', 'selected_hover_background': 'shbg', 'insensitive_background': 'ibg'}[k]
            if v.strip() == 'None': f = -1
            else:
                v = norm_bg(v)
                f = img_file(v); b = frame_borders(v)
                if b: n.setdefault('_x', {})['bord'] = tuple(int(round(x * geom()[0])) for x in b)
                frame_geom(n, v)
            set_nat(n, NAT_BIT[slot], f >= 0 and plain_image(v))
            if slot == 'bg' and v.strip() == 'None': f = -2          # explicitly none (the player's frame fill stays off)
            if slot in ('bg', 'hbg'): n[slot] = f
            else: n.setdefault('_x', {})[slot] = f
            if k == 'background' and v.strip() == 'None': n['hbg'] = -1
        elif k in ('color', 'text_color') and try_sval(v) is None and re.match(r'[A-Za-z_]', v.strip()):
            before = cv.LOG.get('expression', 0); e = expr(v)          # color chat.sender.username_color: run time
            if cv.LOG.get('expression', 0) != before: U('dynamic property ' + k, v)
            else: n.setdefault('_x', {})['dcol'] = e
        elif k in ('color', 'idle_color', 'text_color', 'text_idle_color'):
            n['color'] = color(sv())
            if k in ('color', 'text_color'): n['_plainc'] = n['color']        # plain texts (not in a button) use only this
        elif k in ('hover_color', 'text_hover_color'): n['hcolor'] = color(sv())
        elif k in ('selected_color', 'text_selected_color', 'selected_idle_color', 'text_selected_idle_color'): n['scolor'] = color(sv())
        elif k in ('insensitive_color', 'text_insensitive_color'): n['icolor'] = color(sv())
        elif k in ('size', 'text_size', 'font', 'text_font', 'line_leading', 'text_line_leading', 'line_spacing',
                   'text_line_spacing', 'text_align', 'textalign', 'text_text_align', 'text_xalign', 'text_yalign',
                   'text_align_xy', 'kerning', 'text_kerning', 'bold', 'italic', 'underline', 'strikethrough',
                   'text_bold', 'text_italic', 'text_underline', 'text_strikethrough'):
            key = {'text_size': 'size', 'text_font': 'font', 'text_line_leading': 'line_leading', 'text_line_spacing':
                   'line_spacing', 'textalign': 'text_align', 'text_text_align': 'text_align', 'text_kerning': 'kerning'}.get(k, k)
            if key.startswith('text_') and key[5:] in ('bold', 'italic', 'underline', 'strikethrough'): key = key[5:]
            n.setdefault('_t', {})[key] = sv()                # text style: resolved in text_font()
        elif k == 'text_style':
            st = try_sval(v)
            if isinstance(st, str):              # replaces the *_text style: its colour, font and size too
                n.pop('_plainc', None); n['_tstyle'] = st; n['_t'] = {}
                for k2, v2 in style_props(st): apply_text_prop(n, k2, v2)
        elif k == 'ground' and n['type'] == T['IMAGEMAP']: n.setdefault('_x', {})['gnd'] = img_file(v)   # drawn under the hotspots
        elif k in ('idle', 'hover') and n['type'] == T['IMAGEBUTTON'] and keyed_src(v) \
                and keyed_image(n, keyed_src(v), v, 'dimg' if k == 'idle' else 'dimgh', k): pass
        elif k in ('idle', 'ground'): n['idle'] = img_file(v)
        elif k in ('alpha', 'rotate'):      # Transform properties on the displayable: a constant ATL program
            a = sv()
            if isinstance(a, bool): pass     # imagemap / button `alpha True`: focus by the picture's alpha (whole rect here)
            elif isinstance(a, (int, float)): n.setdefault('_tf', {})[k] = a
        elif k in ('zoom', 'xzoom', 'yzoom'):
            a = sv()
            if isinstance(a, (int, float)) and not isinstance(a, bool): n.setdefault('_tfz', {})[k] = a
        elif k == 'hover': n['hover'] = img_file(v)
        elif k in ('selected_idle', 'selected_ground'): n['sidle'] = img_file(v)
        elif k == 'selected_hover': n['shover'] = img_file(v)
        elif k == 'insensitive': n['insens'] = img_file(v)
        elif k == 'auto':
            pat = sv()
            for fld, st in (('idle', 'idle'), ('hover', 'hover'), ('sidle', 'selected_idle'), ('shover', 'selected_hover'), ('insens', 'insensitive')):
                if exists_img(pat % st): n[fld] = img_file(repr(pat % st))
            if n['type'] == T['IMAGEMAP'] and exists_img(pat % 'ground'): n.setdefault('_x', {})['gnd'] = img_file(repr(pat % 'ground'))
            if n['sidle'] < 0 and exists_img(pat % 'selected'): n['sidle'] = img_file(repr(pat % 'selected'))
        elif k in ('bar_vertical', 'bar_invert') and n['type'] == T['BAR']:
            x = n.setdefault('_x', {}); bit = 1 if k == 'bar_vertical' else 2
            x['bflags'] = (x.get('bflags', 0) & ~bit) | (bit if sv() else 0)
        elif k in ('top_gutter', 'bottom_gutter', 'left_gutter', 'right_gutter', 'fore_gutter', 'aft_gutter') and n['type'] == T['BAR']:
            n.setdefault('_x', {})['bfg' if k in ('top_gutter', 'left_gutter', 'fore_gutter') else 'bag'] = int(round(sv() * geom()[0]))
        elif n['type'] == T['BAR'] and re.fullmatch(r'(idle_|hover_)?(left|right|top|bottom|fore|aft)_bar', k):
            # Ren'Py Bar: fore (left_bar / top_bar) and aft (right_bar / bottom_bar) pictures (base_bar: bbase below); the
            # player splits the bar at the value (bfore/baft idle, ...h hover, fbb/abb Frame borders packed)
            st, side = re.fullmatch(r'(idle_|hover_)?(\w+?)_bar', k).groups()
            x = n.setdefault('_x', {}); vert = x.get('bflags', 0) & 1
            sides = ['f'] if side in ('left', 'top', 'fore') else ['a']
            b = frame_borders(v)
            bp = sum(min(255, max(0, int(round(q * geom()[0])))) << (8 * i) for i, q in enumerate(b)) if b else 0
            for sd in sides:
                key = 'bfore' if sd == 'f' else 'baft'
                for kk, pst in ((key, 'idle_'), (key + 'h', 'hover_')):
                    if st and st != pst: continue
                    f = img_file(prefixed(v, pst))
                    if f >= 0: x[kk] = f
                    else: x.pop(kk, None)
                if not st or st == 'idle_': x['fbb' if sd == 'f' else 'abb'] = bp
        elif k == 'bar_resizing' and n['type'] == T['BAR']:
            x = n.setdefault('_x', {}); x['bflags'] = (x.get('bflags', 0) & ~4) | (4 if sv() else 0)
        elif k in ('base_bar', 'thumb', 'hover_thumb', 'idle_thumb', 'thumb_offset', 'adjustment') and n['type'] == T['BAR']:
            x = n.setdefault('_x', {})
            if k in ('base_bar', 'thumb'):         # Frame() borders (packed) / the thumb Frame's minimum length
                b = frame_borders(v); key = 'bbb' if k == 'base_bar' else 'tbb'
                if b: x[key] = sum(min(255, max(0, int(round(q * geom()[0])))) << (8 * i) for i, q in enumerate(b))
                else: x.pop(key, None)
                if k == 'thumb':
                    try:
                        c = ast.parse(v.strip(), mode='eval').body
                        kws = {a.arg: a.value for a in getattr(c, 'keywords', []) if a.arg}
                        m_ = kws.get('yminimum') or kws.get('xminimum')
                        mv = snode(m_, 0) if m_ is not None else None
                        if isinstance(mv, (int, float)): x['tmin'] = int(round(mv * geom()[0]))
                    except (SyntaxError, Unknown): pass
            if k == 'thumb_offset':
                tv = try_sval(v)
                if isinstance(tv, (int, float)): x['bthoff'] = int(round(tv * geom()[0]))
            elif k == 'adjustment':            # ui.adjustment(range=, value=, ...): the bar shows value / range
                try:
                    call = ast.parse(v.strip(), mode='eval').body
                    if not isinstance(call, ast.Call):     # an Adjustment object (a viewport's yadjustment): the bar shows its value / range / page
                        before = cv.LOG.get('expression', 0); e = expr(v)
                        if cv.LOG.get('expression', 0) == before: n.setdefault('_x', {})['vadj'] = e
                        else: U('bar adjustment', v)
                    else:
                        kws = {a.arg: ast.unparse(a.value) for a in call.keywords if a.arg}
                        if 'value' in kws: n['bval'] = expr(kws['value'])
                        n['brange'] = expr(kws.get('range', '1'))
                        rv = try_sval(kws.get('range', '1'))
                        adj = try_sval(kws.get('adjustable', 'None'), None)
                        if 'changed' in kws and adj is not False and isinstance(rv, int):
                            # adjustable: Left / Right move it by its step (Ren'Py's Adjustment: given, else 1 for an
                            # int range), then changed(new value) runs
                            st = try_sval(kws.get('step', 'None'), None)
                            bar_adjust(n, 'Function(%s, %s)' % (kws['changed'], BAR_VAR), st if isinstance(st, int) and st > 0 else 1)
                except (SyntaxError, AttributeError): U('bar adjustment', v)
            elif k == 'base_bar':
                for kk in ('bfore', 'bforeh', 'baft', 'bafth', 'fbb', 'abb'): x.pop(kk, None)
                f = img_file(prefixed(v, 'idle_'))
                if f >= 0: x['bbase'] = f
            else:
                tv = try_sval(v); src = tv if isinstance(tv, str) else None
                for key, st in ((('bthumb', 'idle_'), ('bthumbh', 'hover_')) if k == 'thumb' else
                                ((('bthumbh' if k == 'hover_thumb' else 'bthumb'), ''),)):
                    if src is not None and '[prefix_]' in src:
                        cand = src.replace('[prefix_]', st)
                        f = img_file(repr(cand)) if exists_img(cand) else img_file(repr(src.replace('[prefix_]', '')))
                    else: f = img_file(repr(src) if src is not None else prefixed(v, st))
                    if f >= 0: x[key] = f
        elif k in ('action', 'clicked'):
            n['action'] = actions(v)
            for slot, meth in (('selected', 'get_selected'), ('sensitive', 'get_sensitive')):   # a game Action's own state
                if n[slot] < 0:
                    es = cv.PY.action_state_src(v, meth)
                    if es is not None: n[slot] = expr(es)
        elif k in ('outlines', 'text_outlines'): set_outlines(n, v)
        elif k == 'sensitive': n['sensitive'] = expr(v)
        elif k == 'selected': n['selected'] = expr(v)
        elif k == 'cols': n['cols'] = int(sv())
        elif k == 'modal': ctx['flags'] |= F_MODAL if sv() else 0
        elif k in ('repeat', 'value', 'range', 'slow_cps', 'activate_sound', 'hover_sound', 'alt', 'tooltip', 'hovered', 'unhovered', 'focus_mask', 'keysym', 'id',
                   'variant', 'cache', 'predict', 'mouse', 'bold',
                   'italic', 'layout', 'justify', 'antialias', 'mipmap',
                   'subpixel', 'default_focus', 'alternate', 'emphasize_audio', 'xinitial', 'yinitial', 'mousewheel', 'pagekeys',
                   'draggable', 'scrollbars', 'side_yfill', 'side_xfill', 'arguments', 'properties', 'underline', 'focus',
                   'slow', 'substitute', 'min_width', 'first_indent', 'rest_indent', 'adjust_spacing', 'black_color',
                   'thumb', 'left_bar', 'right_bar', 'base_bar', 'bar_vertical', 'unscrollable', 'thumb_offset',
                   'frame', 'order_reverse', 'margin',
                   'xmargin', 'ymargin', 'left_margin', 'right_margin', 'top_margin', 'bottom_margin', 'tag', 'zorder',
                   'style_suffix', 'right_padding', 'bottom_padding', 'box_wrap', 'box_wrap_spacing', 'released',
                   'xadjustment', 'yadjustment', 'top_gutter', 'bottom_gutter', 'left_gutter', 'right_gutter',
                   'bar_invert', 'fore_bar', 'aft_bar', 'top_bar', 'bottom_bar'):
            pass
        elif k == 'at':
            kids_ = n.get('_atl_kids')
            if kids_ is None:                   # Ren'Py's built-in position transforms (`at truecenter`, `at right`, ...)
                try: es = ast.parse('(%s,)' % v.strip(), mode='eval').body.elts      # set pos + anchor like the
                except SyntaxError: es = None                                         # transform's placement does
                if es:
                    atlk = cv.G.__dict__.get('atl_kids', {}); rest = []
                    for e in es:
                        if isinstance(e, ast.Name) and e.id in cv.BUILTIN_POS and e.id not in atlk:
                            for pk, pv in cv.BUILTIN_POS[e.id].items(): n[pk] = pos_val(pv); n.setdefault('_ex', set()).add(pk)
                        else: rest.append(ast.unparse(e))
                    if not rest: return
                    v = ', '.join(rest)
            n['_bake'] = atl_bake_ops(v, kids_); bake_node(n)
            n['_at'] = (v, n.get('_atl_kids'))           # (zoom_atl: a zoom joins these transforms)
            prog = at_program(v, n.pop('_atl_kids', None))
            if prog is None: U('at transform (ignored)', v)
            else: n.setdefault('_x', {})['atl'] = prog
        elif not quiet: U('property ' + k, v)
    except Unknown: pass
    except (TypeError, ValueError):
        if not quiet: U('property value ' + k, v)

TEXT_KEYS = {'color', 'idle_color', 'hover_color', 'selected_color', 'selected_idle_color', 'insensitive_color', 'size',
             'font', 'line_leading', 'line_spacing', 'text_align', 'kerning', 'bold', 'italic', 'underline', 'strikethrough'}
TEXT_MARKUP = (('bold', 'b'), ('italic', 'i'), ('underline', 'u'), ('strikethrough', 's'))
def text_style_x(n, kw, sname):
    """text style properties the font doesn't carry, from the inline properties, else the text's style chain:
    line_leading / line_spacing / text_align (layout, _x) and bold / italic / underline / strikethrough (markup
    around the whole text, the renderer's synthesized styles)"""
    t = n.get('_t', {})
    chain = style_chain(sname + '_text' if kw in ('textbutton', 'label') else sname) if sname else []
    if n.get('_tstyle'): chain = style_chain(n['_tstyle'])
    got = {}
    for s_ in reversed(chain):              # the most derived style first (default/gui ones stay as before)
        if s_ in ('default', 'text', 'button_text', 'label_text') or s_ not in STYLES: continue
        for k, v in STYLES[s_].get('props', []):
            k = {'textalign': 'text_align'}.get(k, k)
            if k in ('outlines', 'text_outlines') and 'outlines' not in got: got['outlines'] = v; continue    # source: parse_outlines
            if k in ('line_leading', 'line_spacing', 'text_align', 'bold', 'italic', 'underline', 'strikethrough', 'font') and k not in got:
                got[k] = try_sval(v, None)
    for k, v in got.items():
        if k not in t and v is not None: t[k] = v
    sc = geom()[0]; x = n.setdefault('_x', {})
    if 'ol' not in x and isinstance(got.get('outlines'), str): set_outlines(n, got['outlines'])
    if 'lead' not in x and isinstance(t.get('line_leading'), (int, float)): x['lead'] = int(round(t['line_leading'] * sc))
    if 'lsp' not in x and isinstance(t.get('line_spacing'), (int, float)): x['lsp'] = int(round(t['line_spacing'] * sc))
    if 'text_align' not in x and isinstance(t.get('text_align'), (int, float)) and not isinstance(t.get('text_align'), bool):
        x['text_align'] = int(round(t['text_align'] * 1000))
    f = t.get('font', got.get('font'))
    if isinstance(f, str) and font_file(f) is None:      # a missing style variant of a font (DejaVuSans-Bold.ttf, an
        for k, pat in (('bold', r'bold|black|heavy'), ('italic', r'italic|oblique')):    # SDK font): synthesized
            if re.search(pat, f, re.I) and k not in t: t[k] = True
    mk = [c for k, c in TEXT_MARKUP if t.get(k) is True]
    if mk: n['_tmk'] = (''.join(cv.ESC + c for c in mk), ''.join(cv.ESC + c.upper() for c in reversed(mk)))
def apply_text_prop(n, k, v):
    """a property of the text style of a button / label (its *_text style, text_style, text_* properties)"""
    if k in ('xalign', 'yalign', 'align'):
        a = try_sval(v)
        if k == 'align' and isinstance(a, tuple) and len(a) == 2: n.setdefault('_t', {}).update(text_xalign=a[0], text_yalign=a[1])
        elif isinstance(a, (int, float)): n.setdefault('_t', {})['text_' + k] = a
    elif k in ('xoffset', 'yoffset', 'offset'):      # the text moved inside its button / label
        a = try_sval(v); t = n.setdefault('_t', {})
        if k == 'offset' and isinstance(a, tuple) and len(a) == 2: t['txo'], t['tyo'] = a
        elif isinstance(a, (int, float)) and not isinstance(a, bool): t['txo' if k == 'xoffset' else 'tyo'] = a
    elif k in TEXT_KEYS or k == 'textalign': apply_prop(n, k, v, CUR, True)

def font_file(name):
    """a font name (file, or a config.font_name_map alias / FontGroup: its first font) -> vfs path or None"""
    if not isinstance(name, str) or not getattr(cv, 'VFSI', None): return None
    fm = cv.G.__dict__.get('_font_name_map')
    if fm is None:
        fm = {}
        try:
            d = ast.parse(cv.G.defines.get('config.font_name_map', '{}'), mode='eval').body
            for k, val in zip(d.keys, d.values) if isinstance(d, ast.Dict) else []:
                if isinstance(k, ast.Constant): fm[k.value] = val
        except SyntaxError: pass
        cv.G._font_name_map = fm
    def first_font(node, depth=0):
        if depth > 4: return None
        for x in ast.walk(node):
            if isinstance(x, ast.Constant) and isinstance(x.value, str) and x.value.lower().endswith(('.ttf', '.otf', '.ttc')): return x.value
        for x in ast.walk(node):          # a game function that builds the group: the first font its body names
            if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id in cv.G.funcs:
                for line in cv.G.funcs[x.func.id][1]:
                    m = re.search(r'[\'"]([^\'"]+\.(?:ttf|otf|ttc))[\'"]', line)
                    if m: return m.group(1)
        return None
    if name in fm: name = first_font(fm[name]) or name
    return cv.VFSI.find(name, ('', 'fonts/', 'gui/fonts/'))

GUI_TEXT = {'text': 'text', 'textbutton': 'button', 'label': 'label', 'input': 'input'}
def text_font(n, kw, sname):
    """the baked font of a text node: its text style's font + size (inline > text_style > *_text style > style
    chain > gui.*), as a screen font (FMAP). Leaves the node's font alone when nothing names a font."""
    t = n.get('_t', {})
    sc = geom()[0]
    f, z = t.get('font'), t.get('size')
    chain = style_chain(sname + '_text' if kw in ('textbutton', 'label') else sname) if sname else []
    if n.get('_tstyle'):          # text_style: that style (and its parents, default) replaces the *_text chain
        chain = style_chain(n['_tstyle']); kw = 'text'
    if (f is None or z is None) and chain:
        for s_ in reversed(chain + ['default']):
            pr = dict(style_props(s_)) if s_ in STYLES else {}
            if f is None and 'font' in pr: f = try_sval(pr['font'])
            if z is None and 'size' in pr: z = try_sval(pr['size'])
    g = GUI_TEXT.get(kw, 'text')
    for k_ in (g + '_text_font', 'interface_text_font' if g != 'text' else 'text_font', 'text_font'):
        if f is None: f = try_sval('gui.' + k_)
    for k_ in (g + '_text_size', 'interface_text_size' if g != 'text' else 'text_size', 'text_size'):
        if z is None: z = try_sval('gui.' + k_)
    if not isinstance(z, (int, float)) or isinstance(z, bool): z = None
    path = font_file(f)
    if path is None and z is None: return
    if z is None: z = cv.gui_val('text_size') or 22 * cv.G.screen_h / 720
    n['font'] = 2 + cv.screen_font(cv.VFSI.read(path) if path else None, z * sc)
    x = n.setdefault('_x', {})
    if isinstance(t.get('line_leading'), (int, float)): x['lead'] = int(round(t['line_leading'] * sc))
    if isinstance(t.get('line_spacing'), (int, float)): x['lsp'] = int(round(t['line_spacing'] * sc))     # between lines only
    for k_ in ('txo', 'tyo'):
        if isinstance(t.get(k_), (int, float)): x[k_] = int(round(t[k_] * sc))
    for k_ in ('text_xalign', 'text_yalign', 'text_align'):
        if isinstance(t.get(k_), (int, float)) and not isinstance(t.get(k_), bool): x[k_] = int(round(t[k_] * 1000))

def atl_bake_ops(src, inline=None):
    """constant picture ops in the transforms of `at` (top-level `matrixcolor ColorizeMatrix(a, b)`): baked into the
    node's pictures (initimg.bake_ops); the animated rest stays ATL"""
    lines = []
    if inline is not None and re.match(r'transform\s*:?$', src.strip()): lines = inline
    else:
        try: t = ast.parse('(%s,)' % src.strip(), mode='eval').body
        except SyntaxError: return ()
        for e in t.elts:
            if isinstance(e, ast.Call): continue
            lines += cv.G.__dict__.get('atl_kids', {}).get(ast.unparse(e)) or []
    ops = ()
    for ln in lines:
        m = re.match(r'matrixcolor\s+(.+)$', ln.text.strip())
        if not m: continue
        try: c = ast.parse(m.group(1), mode='eval').body
        except SyntaxError: return ()
        o = cv.IMG.bake_ops({'matrixcolor': c})
        if o: ops = o
    return ops

def bake_node(n):
    """apply n['_bake'] ops to the node's pictures (idle / hover / run-time candidates) once"""
    ops = n.get('_bake')
    if not ops: return
    def tr(fid):
        if not isinstance(fid, int) or fid < 0: return fid
        f = cv.IMG.ops_file(cv.IMG._fid_src(fid), ops)
        return cv.file_id(*f) if f else fid
    done = n.setdefault('_baked', set())
    for k in ('idle', 'hover'):
        if k not in done and isinstance(n.get(k), int) and n[k] >= 0: n[k] = tr(n[k]); done.add(k)
    x = n.get('_x', {})
    if 'dcands' in x and 'dcands' not in done: x['dcands'] = [(a, tr(b)) for a, b in x['dcands']]; done.add('dcands')

def at_program(src, inline=None, extra=None):
    """`at t1, t2(args)` / an inline `at transform:` block -> one ATL program (ATL1 id) the player runs for the node
    from the time its screen is shown (alpha, rotate, zoom, offsets); None when a transform is unknown"""
    parts = []
    if inline is not None and re.match(r'transform\s*:?$', src.strip()): parts.append(inline)
    else:
        try: t = ast.parse('(%s,)' % src.strip(), mode='eval').body
        except SyntaxError: return None
        for e in t.elts:
            name = ast.unparse(e.func if isinstance(e, ast.Call) else e)
            kids = cv.G.__dict__.get('atl_kids', {}).get(name)
            if kids is None: return None
            if isinstance(e, ast.Call) or name in cv.G.__dict__.get('atl_params', {}):   # parameters: values written in
                try: ps = ast.parse('def f%s: pass' % cv.G.atl_params.get(name, '()')).body[0].args
                except SyntaxError: return None
                names = [a.arg for a in ps.args]; dflt = dict(zip(names[len(names) - len(ps.defaults):], ps.defaults))
                vals = {}
                for i, nm in enumerate(names):
                    x = e.args[i] if isinstance(e, ast.Call) and i < len(e.args) else next((k.value for k in getattr(e, 'keywords', []) if k.arg == nm), dflt.get(nm))
                    if x is None: return None
                    try: vals[nm] = repr(snode(x, 0))
                    except Unknown: return None
                def sub(lines):
                    out = []
                    for ln in lines:
                        c = copy.copy(ln)
                        c.text = re.sub(r'\b(%s)\b' % '|'.join(map(re.escape, vals)), lambda m: vals[m.group(1)], ln.text) if vals else ln.text
                        c.kids = sub(ln.kids); out.append(c)
                    return out
                kids = sub(kids)
            parts.append(kids)
    if extra: parts.append(extra)
    words = []
    for kids in parts:
        body = cv.atl_compile(kids)
        words += [cv.A_PARALLEL, len(body)] + body
    words.append(cv.A_END)
    key = tuple(words)
    if key not in cv.G.atl_idx: cv.G.atl_idx[key] = len(cv.G.atl_words); cv.G.atl_words.extend(words)
    return cv.G.atl_idx[key]

def set_outlines(n, src):
    """text / style `outlines [(size, color, xoff, yoff), ...]` -> ext ol (px, -1 for []) / olc (ABGR); the player draws the
    widest entry around the glyphs (offset outlines = drop shadows: drawn as an outline too)"""
    ol = cv.parse_outlines(src) if isinstance(src, str) else None
    if ol is None: U('text outlines (not a literal list)', str(src)); return
    x = n.setdefault('_x', {}); x['ol'] = ol[0] or -1
    if ol[0]: x['olc'] = ol[1]

def color(v):
    if isinstance(v, str): return cv.hexcolor(v if v.startswith('#') else '#' + v)
    if isinstance(v, tuple) and len(v) >= 3: return v[0] | v[1] << 8 | v[2] << 16 | ((v[3] if len(v) > 3 else 255) << 24)
    raise Unknown(repr(v))

BASE_STYLE = {'textbutton': 'button', 'imagebutton': 'image_button', 'button': 'button', 'text': 'text', 'label': 'label',
              'frame': 'frame', 'window': 'window', 'vbox': 'vbox', 'hbox': 'hbox', 'bar': 'bar', 'grid': 'grid',
              'fixed': 'fixed', 'imagemap': 'imagemap', 'side': 'side', 'viewport': 'viewport', 'input': 'input'}
TYPE_OF = {'fixed': 'FIXED', 'side': 'FIXED', 'viewport': 'FIXED', 'vbox': 'VBOX', 'hbox': 'HBOX', 'grid': 'GRID',
           'vpgrid': 'GRID', 'frame': 'FRAME', 'window': 'FRAME', 'text': 'TEXT', 'label': 'TEXT', 'textbutton': 'TEXTBUTTON',
           'imagebutton': 'IMAGEBUTTON', 'button': 'BUTTON', 'image': 'IMAGE', 'add': 'IMAGE', 'null': 'NULL',
           'imagemap': 'IMAGEMAP', 'hotspot': 'HOTSPOT', 'hotbar': 'BAR', 'timer': 'TIMER', 'key': 'KEY', 'bar': 'BAR', 'vbar': 'BAR', 'input': 'INPUT'}

def andc(a, b):
    if a is None: return b
    if b is None: return a
    return '(%s) and (%s)' % (a, b)

SCREEN_KW = ('tag', 'modal', 'zorder', 'variant', 'style_prefix', 'style_group', 'layer', 'predict', 'sensitive', 'roll_forward')
def screen_kw_pairs(toks):
    """a screen-level property line (unrpyc joins them: `style_prefix "mm" tag menu`) -> [(keyword, value tokens)]"""
    out = []; depth = 0
    for k, v in toks:
        if depth == 0 and v in SCREEN_KW and (not out or out[-1][1]): out.append((v, [])); continue
        if v in '([{': depth += 1
        elif v in ')]}': depth -= 1
        if out: out[-1][1].append((k, v))
    return out

def build_kids(lines, cond, prefix, out, scr):
    """compile child statements into node dicts appended to out (conditions folded into each node)"""
    chain = []       # conditions of the current if/elif chain
    i = 0
    while i < len(lines):
        ln = lines[i]; i += 1
        toks = lex(ln.text)
        if not toks: continue
        kw = toks[0][1].rstrip(':')
        if kw in ('if', 'elif', 'else', 'showif'):
            body = ln.text.rstrip()[:-1] if ln.text.rstrip().endswith(':') else ln.text
            c = body.split(None, 1)[1] if kw != 'else' else None
            if kw in ('if', 'showif'): chain = []
            prev = ' and '.join('not (%s)' % x for x in chain) or None
            mine = andc(prev, c) if kw != 'else' else (prev or 'True')
            if c is not None: chain.append(c)
            try:
                v = sval(mine)
                if not v:
                    # a Quit button kept for PC builds only: the PSP needs a way out too (back to the launcher)
                    if 'renpy.variant' in (c or '') and any(re.search(r'\baction\s+Quit\(', k.text) for k in cv.walk(ln.kids)):
                        build_kids(ln.kids, cond, prefix, out, scr)
                    continue
                mine = None if v else mine
            except Unknown: pass
            build_kids(ln.kids, andc(cond, mine), prefix, out, scr)
            continue
        chain = []
        if kw == 'use':
            m = re.match(r'use\s+([\w.]+)\s*(\(.*\))?', ln.text)
            name = m.group(1) if m else None
            if name in SCREENS:
                if CUR.setdefault('use_depth', 0) > 8: U('use recursion', ln.text); continue
                CUR['use_depth'] += 1
                params, sl = SCREENS[name]
                saved_loc = use_args(name, m.group(2), cond, out, scr)
                tstack = CUR.setdefault('transclude', [])
                tstack.append((ln.kids, prefix))       # `use x:` block: what x's `transclude` puts in place
                upref = prefix                 # the used screen's own style_prefix wins, else the caller's
                for k in sl.kids:
                    kt = lex(k.text)
                    if kt and kt[0][1] in SCREEN_KW:
                        for k2, vt in screen_kw_pairs(kt):
                            if k2 in ('style_prefix', 'style_group'): upref = try_sval(join(vt), prefix)
                build_kids(sl.kids, cond, upref, out, scr)
                CUR['use_depth'] -= 1
                tstack.pop()
                for k, pv in saved_loc.items():
                    if isinstance(k, tuple):
                        if pv is NOBIND: CUR['bind'].pop(k[1], None)
                        else: CUR['bind'][k[1]] = pv
                    elif pv is None: CUR['locals'].pop(k, None)
                    else: CUR['locals'][k] = pv
            else: U('use unknown screen', ln.text)
            continue
        if kw == 'default':
            m = re.match(r'default\s+(\w+)\s*=\s*(.+)$', ln.text)
            if m:
                nm, e = m.group(1), m.group(2)
                CUR['locals'][nm] = mangle(scr, nm)
                prev = [j_ for j_, (p_, _) in enumerate(CUR['defaults']) if p_ == nm]
                if cond is not None and prev:
                    # `if c: default x = a` / `else: default x = b`: Ren'Py runs only the default of the branch taken
                    # (the player evaluates defaults once at show time: pick by the condition, else the earlier one)
                    j_ = prev[-1]; CUR['defaults'][j_] = (nm, '(%s) if (%s) else (%s)' % (e, cond, CUR['defaults'][j_][1]))
                else: CUR['defaults'].append((nm, e))
            continue
        if kw in SCREEN_KW:
            for k2, vt in screen_kw_pairs(toks):
                if k2 == 'modal' and try_sval(join(vt)): CUR['flags'] |= F_MODAL
                if k2 == 'tag' and vt: CUR['tag'] = vt[0][1]
            continue
        if kw == 'for':                        # for x in <list>: the kids once per element (player: T_FOR)
            mi = re.search(r'\bin\s+(?:enumerate\(\s*)?(\w+)\s*\)?\s*:\s*$', ln.text)
            if mi and CUR.get('bind', {}).get(mi.group(1), None) == []: continue     # over a list known to be empty
            m = re.match(r'for\s+([A-Za-z_]\w*)\s+in\s+(.+?)\s*:\s*$', ln.text)
            names = None
            if not m:                     # for a, b in pairs: one loop variable, a / b read its elements
                m2 = re.match(r'for\s+\(?\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+)\s*,?\s*\)?\s+in\s+(.+?)\s*:\s*$', ln.text)
                if not m2: U('statement for (target)', ln.text); continue
                names = [x.strip() for x in m2.group(1).split(',')]
                m = m2
            var, it = ('_'.join(names) if names else m.group(1)), m.group(2)
            loc = CUR.setdefault('locals', {})
            it = ast.unparse(Rename().visit(ast.parse(it, mode='eval')).body) if names else it   # (before the names shadow)
            prev = {k: loc.get(k) for k in (names or [var])}
            loc[var] = mangle(scr, 'for_' + var)
            if names:
                for j_, nm in enumerate(names): loc[nm] = ('expr', '%s[%d]' % (loc[var], j_))
            n = new_node('FOR', -1 if cond is None else expr(cond))
            n['text'] = expr('list(%s)' % it)
            n['cols'] = cv.var_id(loc[var])
            n['idle'] = {'VBOX': 1, 'HBOX': 2}.get(CUR.get('parent', 'FIXED'), 0)
            if n['idle'] == 2 and CUR.get('parent_wrap'): n['idle'] = 3          # hbox box_wrap: rows that wrap
            n['spacing'] = CUR.get('parent_spacing') if CUR.get('parent_spacing') is not None else NONE
            kids = []; build_kids(ln.kids, None, prefix, kids, scr); n['kids'] = kids
            if names: loc.pop(var, None)
            for k, pv in prev.items():
                if pv is None: loc.pop(k, None)
                else: loc[k] = pv
            out.append(n); continue
        if kw == 'transclude' and CUR.get('transclude') and CUR['transclude'][-1][0]:
            tk, tp = CUR['transclude'].pop()
            build_kids(tk, cond, tp, out, scr)
            CUR['transclude'].append((tk, tp)); continue
        if kw == '$' and screen_set(ln.text[ln.text.index('$') + 1:], cond, out, scr): continue
        if kw == 'nearrect':          # nearrect: focus "name" [preferred_side s]: its child next to a CaptureFocus rect
            fname = side = None; rest = []
            for k_ in ln.kids:
                m_ = re.match(r'\s*(focus|preferred_side|prefer_top)\s+(.+?)\s*$', k_.text)
                if m_ and m_.group(1) == 'focus': fname = try_sval(m_.group(2))
                elif m_ and m_.group(1) == 'preferred_side': side = m_.group(2)
                elif m_ and m_.group(1) == 'prefer_top': side = side or '"top"'
                else: rest.append(k_)
            if not isinstance(fname, str): U('statement nearrect (no focus name)', ln.text); continue
            ln2 = copy.copy(ln); ln2.kids = rest; ln2.text = 'fixed:'
            for n in node_variants(ln2, lex('fixed:'), 'fixed', cond, prefix, scr):
                if n:
                    x_ = n.setdefault('_x', {}); x_['near'] = cv.G.s(fname)
                    if side: x_['nside'] = expr(side)
                    out.append(n)
            continue
        if kw in ('$', 'python', 'on', 'drag', 'draggroup', 'mousearea', 'transclude', 'nearrect',
                  'dismiss', 'areapicker', 'has', 'layer'):
            if kw != 'has': U('statement ' + kw, ln.text)
            continue
        trunc = False
        if kw not in TYPE_OF and kw in sl_registry():
            ln, toks, kw = sl_text_button(ln, sl_registry()[kw]); trunc = True
        if kw not in TYPE_OF:
            if PROP_RE.match(kw): continue     # a property line handled by the parent
            U('displayable ' + kw, ln.text); continue
        for n in node_variants(ln, toks, kw, cond, prefix, scr):
            if n:
                if trunc: n.setdefault('_x', {})['trunc'] = 1
                out.append(n)

PIC_EXT = ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif', '.avif', '.svg', '.tga')
def is_pic(name):
    """a picture file name (run-time image candidates: not scripts, sounds, fonts that match the same pattern)"""
    return name.lower().endswith(PIC_EXT)

def br_split(text):
    """"a_[x]_b[l[0]]" -> ['a_', 'x', '_b', 'l[0]', ''] (like re.split on the [...] holes, nested brackets kept)"""
    out = ['']; i = 0
    while i < len(text):
        if text[i] == '[':
            d = 0; j = i
            while j < len(text):
                d += {'[': 1, ']': -1}.get(text[j], 0)
                if d == 0: break
                j += 1
            if j >= len(text): out[-1] += text[i:]; break
            out += [text[i + 1:j], '']; i = j + 1; continue
        out[-1] += text[i]; i += 1
    return out

def dyn_image(n, src, tfz=None, guard=None, depth=0):
    """an image whose name / path is computed at run time ("icons/{}.png".format(icon), f"...", "a_[var]_b",
    "x" + y, a variable holding image names, `"d[x]" if c else None`): every image file or image name the pattern can
    produce is converted, the player picks the one the expression names (EXT dimg + dc/df pairs). tfz: the add's
    zoom (each candidate drawn zoomed). False when it isn't such an expression."""
    s = src.strip()
    try: t = ast.parse(s, mode='eval').body
    except SyntaxError: return False
    if tfz and (set(tfz) - {'zoom'} or not isinstance(tfz.get('zoom'), (int, float))): return False
    z = tfz['zoom'] if tfz else None
    def dfile(d): return cv.disp_file('Transform(%s, zoom=%r)' % (d, float(z)) if z else d)
    segs = None; holes = []; code = s
    if isinstance(t, ast.Attribute) and not try_sval(s):
        return attr_image(n, t, s, dfile) if guard is None else False
    if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and isinstance(t.slice.value, str):
        # entry["idle_image"] (a `for entry in <define'd list of dicts>`): every value the game's defines give that key
        return keyed_image(n, t.slice.value, s, dfile=dfile) if guard is None else False
    if isinstance(t, ast.Name) and guard is None and depth < 4 and try_sval(s) is None:
        loc = CUR.get('locals') or {}
        if t.id in loc:
            # `$ name = <expr>` in this screen (once, no default): the add evaluates that expression itself (the same
            # values in the same pass; Ren'Py substitutes [..] in the name only when the picture is made)
            ss = (CUR.get('setsrc') or {}).get(t.id) or []
            if len(set(ss)) != 1 or t.id in dict(CUR.get('defaults', [])): return False
            return dyn_image(n, ss[0], tfz, None, depth + 1)
        return name_image(n, t.id, s, dfile)
    if isinstance(t, ast.IfExp) and guard is None and depth < 4:
        # `"d[x]" if c else None`: the picture when c holds, nothing ("" names no candidate) otherwise
        def nothing(e): return isinstance(e, ast.Constant) and e.value in (None, '')
        if nothing(t.orelse) != nothing(t.body):
            keep, test = (t.body, ast.unparse(t.test)) if nothing(t.orelse) else (t.orelse, 'not (%s)' % ast.unparse(t.test))
            return dyn_image(n, ast.unparse(keep), tfz, test, depth + 1)
        return False
    def brackets(text, segs, holes):          # "a_[var]_b": Ren'Py substitutes [var] after format()
        bits = br_split(text)
        segs[-1] += bits[0]
        for k in range(1, len(bits), 2):
            try: holes.append(ast.parse(bits[k], mode='eval').body)
            except SyntaxError: holes.append(ast.Name('_bad_', ast.Load()))
            segs.append(bits[k + 1])
    if isinstance(t, ast.Constant) and isinstance(t.value, str) and re.search(r'\[[^\]]+\]', t.value):
        segs = ['']; brackets(t.value, segs, holes); code = None
    if guard is not None and segs is None and not isinstance(t, (ast.JoinedStr, ast.BinOp)) and not \
            (isinstance(t, ast.Call) and isinstance(t.func, ast.Attribute) and t.func.attr == 'format'):
        return False                              # (a guarded name: only the pattern forms below)
    elif isinstance(t, ast.Call) and isinstance(t.func, ast.Attribute) and t.func.attr == 'format' and \
            isinstance(t.func.value, ast.Constant) and isinstance(t.func.value.value, str):
        fmt = t.func.value.value; segs = ['']; auto = 0; plain = True
        kw = {k.arg: k.value for k in t.keywords if k.arg}
        for m in re.finditer(r'(\{\{|\}\}|\{([^{}:!]*)([!:][^{}]*)?\}|[^{}]+)', fmt):
            tok = m.group(1)
            if tok in ('{{', '}}'): segs[-1] += tok[0]; continue
            if not tok.startswith('{'): brackets(tok, segs, holes) if '[' in tok else segs.__setitem__(-1, segs[-1] + tok); continue
            f = m.group(2)
            if m.group(3): plain = False
            if f == '': node = t.args[auto] if auto < len(t.args) else None; auto += 1
            elif f.isdigit(): node = t.args[int(f)] if int(f) < len(t.args) else None
            else: node = kw.get(f)
            if node is None: return False
            holes.append(node); segs.append('')
        code = None if plain else (s if '[' not in fmt else False)
        if code is False: return False
    elif isinstance(t, ast.JoinedStr):
        segs = ['']
        for v in t.values:
            if isinstance(v, ast.Constant): brackets(str(v.value), segs, holes) if '[' in str(v.value) else segs.__setitem__(-1, segs[-1] + str(v.value))
            else: holes.append(v.value); segs.append('')
        code = None if not any(isinstance(v, ast.FormattedValue) and v.format_spec for v in t.values) else s
    elif isinstance(t, ast.BinOp) and isinstance(t.op, ast.Add):
        flat = []
        def walk(x):
            if isinstance(x, ast.BinOp) and isinstance(x.op, ast.Add): walk(x.left); walk(x.right)
            else: flat.append(x)
        walk(t); segs = ['']
        for x in flat:
            if isinstance(x, ast.Constant) and isinstance(x.value, str): segs[-1] += x.value
            else: holes.append(x); segs.append('')
    if segs is None and isinstance(t, ast.Call) and isinstance(t.func, ast.Attribute) and try_sval(s) is None and \
            t.func.attr in ('replace', 'strip', 'lstrip', 'rstrip', 'lower', 'upper', 'removeprefix', 'removesuffix'):
        # a name made by string methods (tag.replace("{image=", "")...): no pattern to list candidates from; the
        # player looks the value up in the pak's image name table (font.bin IMG1, the {image=} pictures)
        before = cv.LOG.get('expression', 0); e = expr(s)
        if cv.LOG.get('expression', 0) != before: U('image (run-time name expression)', src); return False
        x = n.setdefault('_x', {}); x['dimg'] = e; x['dcands'] = []
        return True
    sv_ = try_sval(s)
    if segs is None or not holes or (sv_ is not None and not (isinstance(sv_, str) and br_split(sv_)[1:])): return False
    if code is None:          # one f-string for the player: f"a{x}b{v}c"
        vals = []
        for k, sg in enumerate(segs):
            if sg: vals.append(ast.Constant(sg))
            if k < len(holes): vals.append(ast.FormattedValue(holes[k], -1, None))
        code = ast.unparse(ast.JoinedStr(vals))
    parts = segs
    def hole_rx(h):           # a variable whose start value is like "body1": its other values are "body<digits>"
        if isinstance(h, ast.Name) and h.id not in (CUR.get('locals') or {}):
            dv = cv.G.vars.get(h.id, cv.G.defines.get(h.id))
            try: dv = ast.literal_eval(dv.strip()) if isinstance(dv, str) else None
            except Exception: dv = None
            if isinstance(dv, str) and re.search(r'\d', dv) and re.fullmatch(r'[A-Za-z_]*\d+', dv):
                return re.sub(r'\d+', r'\\d+', dv)
            if isinstance(dv, int) and not isinstance(dv, bool): return r'-?\d+'     # a number: digits only
        return '.+?'
    rx = re.compile('^' + ''.join(re.escape(p) + ('(%s)' % hole_rx(holes[k]) if k < len(holes) else '') for k, p in enumerate(parts)) + '$')
    rx_wide = re.compile('^' + '(.+?)'.join(re.escape(p) for p in parts) + '$')
    cands = []
    for nm in cv.VFSI.names():
        if not is_pic(nm): continue
        for k in (nm, nm[7:] if nm.startswith('images/') else None):
            if k and rx.match(k): cands.append((k, repr(k))); break
    for words in cv.G.images:
        k = ' '.join(words)
        if rx.match(k): cands.append((k, repr(k)))
    if not cands and rx.pattern != rx_wide.pattern:
        rx = rx_wide
        for nm in cv.VFSI.names():
            if not is_pic(nm): continue
            for k in (nm, nm[7:] if nm.startswith('images/') else None):
                if k and rx.match(k): cands.append((k, repr(k))); break
        for words in cv.G.images:
            k = ' '.join(words)
            if rx.match(k): cands.append((k, repr(k)))
    if not cands or len(cands) > 96: U('image (run-time name, %d candidates)' % len(cands), src); return False
    pairs = []
    for k, d in cands:
        f = dfile(d)
        if f: pairs.append((cv.G.s(k), cv.file_id(*f)))
    if not pairs: return False
    if guard is not None: code = '(%s) if (%s) else ""' % (code, guard)
    before = cv.LOG.get('expression', 0); e = expr(code)
    if cv.LOG.get('expression', 0) != before: U('image (run-time name expression)', src); return False
    x = n.setdefault('_x', {}); x['dimg'] = e; x['dcands'] = pairs
    n['idle'] = pairs[0][1]                   # its size before the first evaluation
    return True

DICT_VALS = {}
def dict_key_values(key):
    """the string values of `key` in every dict literal of the game's defines / defaults"""
    if not DICT_VALS:
        DICT_VALS[None] = None
        for src in list(cv.G.defines.values()):
            if not isinstance(src, str) or '{' not in src: continue
            try: tree = ast.parse(src.strip(), mode='eval')
            except SyntaxError: continue
            for d in ast.walk(tree):
                if not isinstance(d, ast.Dict): continue
                for k_, v_ in zip(d.keys, d.values):
                    if isinstance(k_, ast.Constant) and isinstance(v_, ast.Constant) and isinstance(v_.value, str):
                        DICT_VALS.setdefault(k_.value, [])
                        if v_.value not in DICT_VALS[k_.value]: DICT_VALS[k_.value].append(v_.value)
    return DICT_VALS.get(key) or []

def keyed_src(v):
    """x["key"] (a constant string key): the key, else None"""
    try: t = ast.parse(v.strip(), mode='eval').body
    except SyntaxError: return None
    return t.slice.value if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and isinstance(t.slice.value, str) else None

def keyed_image(n, key, src, slot='dimg', fld='idle', dfile=None):
    pairs = []
    for v in dict_key_values(key):
        if not v: continue
        f = (dfile or cv.disp_file)(repr(v))
        if f: pairs.append((cv.G.s(v), cv.file_id(*f)))
    if not pairs or len(pairs) > 96: return False
    before = cv.LOG.get('expression', 0); e = expr(src)
    if cv.LOG.get('expression', 0) != before: U('image (run-time name expression)', src); return False
    x = n.setdefault('_x', {}); x[slot] = e
    x['dcands'] = x.get('dcands', []) + [p_ for p_ in pairs if p_ not in x.get('dcands', [])]
    n[fld] = pairs[0][1]
    return True

# screen-language displayables a game registers (renpy.register_sl_displayable) whose class is a Button around
# Text(<first positional>, **text_* properties) that shortens its text to fit (a truncating text): compiled as a
# textbutton of the registered style whose text stays on one line, cut with "..." (EXT trunc)
SL_REG = {}
def sl_registry():
    if not SL_REG:
        SL_REG[None] = None
        text = getattr(cv.G, 'all_src', '')
        for m in re.finditer(r'renpy\.register_sl_displayable\(\s*["\'](\w+)["\']\s*,\s*(\w+)\s*,\s*["\'](\w+)["\']', text):
            nm, cls, st = m.groups()
            cd = cv.G.pyclasses.get(cls)
            if cd is None or not cd.bases or ast.unparse(cd.bases[0]) not in ('Button', 'renpy.display.behavior.Button'): continue
            src = ast.unparse(cd)
            if re.search(r'Text\(\s*self\.\w+\s*,\s*\*\*self\.text_properties', src) and 'suffix' in src:
                SL_REG[nm] = SL_REG[st] = st          # (unrpyc writes the style name as the statement)
    return {k: v for k, v in SL_REG.items() if k}

SL_DROP_RE = re.compile(r'''\b(?:has_tooltip|refresh_per_interact|separators|suffix)\s+(?:True|False|None|"[^"]*"|'[^']*'|[\w.]+)''')
def sl_text_button(ln, style):
    """`truncate_text "@"+x: text_style s ...` -> a `textbutton "@"+x style "<registered style>"` line"""
    head = SL_DROP_RE.sub('', ln.text.strip())
    m = re.match(r'\w+\s*(.*?)\s*(:?)$', head, re.S)
    pad = '' if re.search(r'\b(padding|xpadding|ypadding)\b', ln.text + ' '.join(k.text for k in ln.kids)) else ' padding (0, 0)'
    nl = copy.copy(ln); nl.text = 'textbutton %s style %r%s%s' % (m.group(1), style, pad, m.group(2)); nl.kids = []   # (a Button of that style: no padding of its own)
    for k in ln.kids:
        t = SL_DROP_RE.sub('', k.text).strip()
        if not t and not k.kids: continue
        k2 = copy.copy(k); k2.text = t; nl.kids.append(k2)
    return nl, lex(nl.text), 'textbutton'

ATTR_VALS = {}
def attr_values(attr, depth=0):
    """string literals an object attribute can hold: `self.attr = p` in a game class's __init__ with the keyword
    arguments / default given for p, `self.attr = x.other` (other's values), `x.attr = "..."` anywhere"""
    if attr in ATTR_VALS or depth > 4: return ATTR_VALS.get(attr, set())
    ATTR_VALS[attr] = out = set()
    text = getattr(cv.G, 'all_src', '')
    for m in re.finditer(r'\.%s\s*=\s*([ru]?)(["\'])((?:(?!\2).)+)\2' % re.escape(attr), text): out.add(m.group(3))
    for cd in cv.G.pyclasses.values():
        for st in ast.walk(cd):
            if not (isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Attribute) and
                    st.targets[0].attr == attr and isinstance(st.targets[0].value, ast.Name) and st.targets[0].value.id == 'self'): continue
            v = st.value
            if isinstance(v, ast.Attribute): out |= attr_values(v.attr, depth + 1)
            elif isinstance(v, ast.Name):
                for m in re.finditer(r'\b%s\s*=\s*([ru]?)(["\'])((?:(?!\2).)+)\2' % re.escape(v.id), text): out.add(m.group(3))
    return out

def name_values(name):
    """string literals the game assigns to a store variable: `default / define name = "..."`, `$ name = "..."`,
    SetVariable("name", "...")"""
    text = getattr(cv.G, 'all_src', '')
    out = set()
    for m in re.finditer(r'(?<![\w.])%s\s*=\s*([ru]?)(["\'])((?:(?!\2).)+)\2' % re.escape(name), text): out.add(m.group(3))
    for m in re.finditer(r'SetVariable\(\s*(["\'])%s\1\s*,\s*([ru]?)(["\'])((?:(?!\3).)+)\3' % re.escape(name), text): out.add(m.group(4))
    return out

def name_image(n, name, src, dfile=None):
    """`add eye` (a store variable holding image paths / names): its candidates are the string values the game
    assigns to it that name an image file or image"""
    pairs = []
    for k in sorted(name_values(name)):
        d = (dfile or cv.disp_file)(repr(k)) if ((cv.VFSI.find(k, ('', 'images/')) and is_pic(k)) or tuple(k.split()) in cv.G.images) else None
        if d: pairs.append((cv.G.s(k), cv.file_id(*d)))
    if not pairs or len(pairs) > 96: return False
    before = cv.LOG.get('expression', 0); e = expr(src)
    if cv.LOG.get('expression', 0) != before: U('image (variable expression)', src); return False
    x = n.setdefault('_x', {}); x['dimg'] = e; x['dcands'] = pairs
    n['idle'] = pairs[0][1]
    return True

def attr_image(n, t, src, dfile=None):
    """`add chat.sender_avatar`: an image named by an object attribute; its candidates are the string values the
    game ever gives that attribute (attr_values) that name an image file or image"""
    pairs = []
    for k in sorted(attr_values(t.attr)):
        d = (dfile or cv.disp_file)(repr(k)) if (cv.VFSI.find(k) or tuple(k.split()) in cv.G.images) else None
        if d: pairs.append((cv.G.s(k), cv.file_id(*d)))
    if not pairs or len(pairs) > 96: U('image (attribute, %d candidates)' % len(pairs), src); return False
    before = cv.LOG.get('expression', 0); e = expr(src)
    if cv.LOG.get('expression', 0) != before: U('image (attribute expression)', src); return False
    x = n.setdefault('_x', {}); x['dimg'] = e; x['dcands'] = pairs
    n['idle'] = pairs[0][1]
    return True

def use_args(name, argsrc, cond, out, scr):
    """`use name(args)`: the used screen's parameters become locals of this use site, set (T_SET) from the
    arguments (caller scope) or their defaults before its children. Returns the shadowed locals to restore."""
    ps = params_of(name)
    loc = CUR.setdefault('locals', {})
    saved = {p: loc.get(p) for p, _ in ps}
    if not ps: return saved
    args, kws = [], {}
    if argsrc and argsrc.strip('() '):
        try:
            c = ast.parse('f' + argsrc.strip(), mode='eval').body
            args = [ast.unparse(a) for a in c.args]; kws = {k.arg: ast.unparse(k.value) for k in c.keywords if k.arg}
        except SyntaxError: U('use arguments', argsrc)
    vals = []
    for i, (p, d) in enumerate(ps):         # arguments compiled in the caller's scope first
        a = args[i] if i < len(args) else kws.get(p)
        vals.append((p, expr(a) if a is not None else None, d))
    CUR['use_n'] = CUR.get('use_n', 0) + 1
    bind = CUR.setdefault('bind', {})
    for i, (p, e, d) in enumerate(vals):     # literal arguments / defaults: fixed for this use site (folds `if p:`)
        a = args[i] if i < len(args) else kws.get(p, d)
        saved.setdefault(('bind', p), bind.get(p, NOBIND))
        try: bind[p] = ast.literal_eval(a.strip()) if a is not None else NOBIND
        except (ValueError, SyntaxError): bind[p] = NOBIND
        if bind[p] is NOBIND: bind.pop(p)
        # an action passed as an argument (`use top_bar("x", Return())`, default `exit=MainMenu()`): a button's
        # `action p` compiles that action for this use site
        acts = CUR.setdefault('actsrc', {}); mn = mangle(scr, 'use%d_%s' % (CUR['use_n'], p))     # (the local's name)
        try: an = ast.parse(a.strip(), mode='eval').body if a is not None else None
        except SyntaxError: an = None
        if isinstance(an, ast.Call) or (isinstance(an, (ast.List, ast.Tuple)) and an.elts and all(isinstance(x, ast.Call) for x in an.elts)):
            acts[mn] = a.strip()
    for p, e, d in vals:
        loc[p] = mangle(scr, 'use%d_%s' % (CUR['use_n'], p))
        if e is None:
            if d is None: continue
            e = expr(d)                      # a default: the callee's scope (earlier parameters visible)
        n = new_node('SET', -1 if cond is None else expr(cond))
        n['text'] = e; n['cols'] = cv.var_id(loc[p]); out.append(n)
    return saved

def zoom_bakes(P, tfz):
    """`add P zoom z`: True when P's picture can be drawn pre-zoomed (a plain file, solid, group); False for an ATL
    image (animated `image x:` blocks), which the player zooms instead (zoom_atl)"""
    zs = set(tfz.values()) if set(tfz) <= {'zoom', 'xzoom', 'yzoom'} else None
    if not zs or len(zs) != 1 or ('zoom' not in tfz and set(tfz) != {'xzoom', 'yzoom'}): return True
    v = try_sval(P)
    log, ex = cv.LOG.copy(), dict(cv.EXAMPLES)          # a probe: what the add reports comes from img_file later
    try: f = cv.disp_file(repr(v) if isinstance(v, str) else P)
    except Exception: f = None
    finally: cv.LOG.clear(); cv.LOG.update(log); cv.EXAMPLES.clear(); cv.EXAMPLES.update(ex)
    if not f: return True
    z = tfz.get('zoom', tfz.get('xzoom'))
    return cv.IMG.zoom_file(f, float(z)) is not None

def zoom_atl(n, tfz):
    """the node's zoom as an ATL part, in parallel with its `at` transforms (or alone)"""
    z = next(iter(tfz.values())); x = n.setdefault('_x', {}); at = n.get('_at')
    zl = [cv.Line(0, 'zoom %r' % float(z), 0, '')]
    prog = at_program(at[0], at[1], extra=zl) if at else at_program('transform:', zl)
    if prog is None: U('zoom on an animated image (ignored)', repr(tfz))
    else: x['atl'] = prog

def screen_set(src, cond, out, scr):
    """screen python `$ name = expr` (one plain name, or a, b = ...): a SET node per name, run in document order before
    layout (player T_SET); the name becomes a screen local. Other statements stay unsupported."""
    try: st = ast.parse(src.strip()).body
    except SyntaxError: return False
    if len(st) != 1 or not isinstance(st[0], (ast.Assign, ast.AugAssign)): return False
    a = st[0]
    if isinstance(a, ast.AugAssign):
        if not isinstance(a.target, ast.Name): return False
        pairs = [(a.target.id, ast.unparse(ast.BinOp(ast.Name(a.target.id), a.op, a.value)))]
    else:
        if len(a.targets) != 1: return False
        t = a.targets[0]
        if isinstance(t, ast.Name): pairs = [(t.id, ast.unparse(a.value))]
        elif isinstance(t, ast.Tuple) and all(isinstance(e, ast.Name) for e in t.elts) and \
                isinstance(a.value, ast.Tuple) and len(a.value.elts) == len(t.elts):
            pairs = [(e.id, ast.unparse(v)) for e, v in zip(t.elts, a.value.elts)]
        else: return False
    loc = CUR.setdefault('locals', {})
    for name, value in pairs:
        CUR.setdefault('setsrc', {}).setdefault(name, []).append(value)     # (dyn_image: `add name` -> its value)
        n = new_node('SET', -1 if cond is None else expr(cond))
        n['text'] = expr(value)            # evaluated before the name becomes local (x = x + 1 reads the old one)
        loc.setdefault(name, mangle(scr, name))
        n['cols'] = cv.var_id(loc[name])
        out.append(n)
    return True

def text_expr_ok(P):
    """`text v["name"]` / `text obj.items[0]`: a value expression the VM computes (interpolated at draw time)"""
    try: t = ast.parse(P, mode='eval').body
    except SyntaxError: return False
    if not isinstance(t, (ast.Subscript, ast.Attribute, ast.Call, ast.JoinedStr, ast.BinOp, ast.IfExp)) or ']' in P and '[' not in P: return False
    before = cv.LOG.get('expression', 0); cv.compile_expr(ast.unparse(Rename().visit(ast.parse(P, mode='eval')).body))
    if cv.LOG.get('expression', 0) != before:
        if before: cv.LOG['expression'] = before
        else: cv.LOG.pop('expression', None); cv.EXAMPLES.pop('expression', None)
        return False
    return True

def rename_text(s):
    """[expr] interpolations with the screen's local names (defaults, for-loop variables) mangled"""
    loc = CUR.get('locals', {})
    if not loc or '[' not in s: return s
    def sub(m):
        body = m.group(1); mt = re.match(r'^(.*?)((?:![a-z]+)?(?::[^\]\[]*)?)$', body)
        try: t = Rename().visit(ast.parse(mt.group(1), mode='eval'))
        except SyntaxError: return m.group(0)
        return '[' + ast.unparse(t) + mt.group(2) + ']'
    o = []; i = 0
    while i < len(s):                       # [expr] with nested brackets ([i[2]]); [[ is a literal [
        if s.startswith('[[', i): o.append('[['); i += 2; continue
        if s[i] == '[':
            d = 0; j = i
            while j < len(s):
                d += {'[': 1, ']': -1}.get(s[j], 0)
                if d == 0: break
                j += 1
            if j < len(s):
                o.append(sub(re.match(r'\[(.*)\]$', s[i:j + 1], re.S))); i = j + 1; continue
        o.append(s[i]); i += 1
    return ''.join(o)

def static_text(s):
    """[name] of a define/config/gui value (not a game variable) substituted at convert time"""
    def sub(m):
        nm = m.group(1)
        if nm in CUR.get('locals', {}) or (nm in cv.G.vars and not nm.startswith(('config.', 'gui.'))): return m.group(0)
        rv = cv.RENPY_VERSION
        if nm in rv: return rv[nm]                                            # renpy.version_only / renpy.license
        if nm.startswith('config.') and (cv.G.defines.get(nm) or '').strip() in rv: return rv[cv.G.defines[nm].strip()]
        v = try_sval(nm)
        if v is None and nm.startswith('config.'): return ''
        return str(v) if isinstance(v, (str, int, float)) and not isinstance(v, bool) else m.group(0)
    return re.sub(r'(?<!\[)\[([A-Za-z_][\w.]*)(?:![a-z]+)?\]', sub, s)

MAX_VARIANTS = 24
SAY_STYLES = {}          # (say screen, 'what' / 'who') -> the speaking Character's what_style / who_style (convert.char_id)
NOBIND = object()
def prop_chains(kids, mixed=False):
    """`if c:` / `elif` / `else:` chains of property lines only (no action) inside a displayable -> [(index of the
    if line, j end, [(cond or None, body lines)])]"""
    out = []; i = 0
    while i < len(kids):
        t = kids[i].text.strip()
        if not re.match(r'if\b', t) or not kids[i].kids: i += 1; continue
        chain = [(t[2:].rstrip(':').strip(), kids[i])]; j = i + 1
        while j < len(kids) and re.match(r'(elif\b|else\s*:)', kids[j].text.strip()):
            tt = kids[j].text.strip(); chain.append((tt[4:].rstrip(':').strip() if tt.startswith('elif') else None, kids[j])); j += 1
        def only_props(b): return all(lex(x.text) and PROP_RE.match(lex(x.text)[0][1].rstrip(':')) and
                                      (not x.kids or re.match(r'at\s+transform\s*:$', x.text.strip())) and
                                      lex(x.text)[0][1] not in ('action', 'clicked') for x in b.kids)
        def has_prop(b): return any(lex(x.text) and PROP_RE.match(lex(x.text)[0][1].rstrip(':')) and not x.kids and
                                    lex(x.text)[0][1] not in ('action', 'clicked') for x in b.kids)
        if (all(only_props(b) for _, b in chain) if not mixed else
                (any(has_prop(b) for _, b in chain) and not all(only_props(b) for _, b in chain))):
            out.append((i, j, [(c, b.kids) for c, b in chain]))
        i = j
    return out

def dyn_names(srcs):
    """screen variables (locals) the given expressions read"""
    loc = CUR.get('locals', {}); out = []
    for src in srcs:
        try: t = ast.parse(src.strip(), mode='eval')
        except SyntaxError: continue
        for x in ast.walk(t):
            if isinstance(x, ast.Name) and x.id in loc and x.id not in out and x.id not in CUR.get('bind', {}): out.append(x.id)
    return out

def param_values(scr, name, one=False):
    """the values a screen parameter takes at the screen's call sites (all literal; its default where a call leaves it
    out). None: not enumerable (a computed argument, no call sites, or one value only: nothing to choose)"""
    ps = params_of(scr); idx = [i for i, (p, _) in enumerate(ps) if p == name]
    if not idx or not CALLS.get(scr): return None
    vals = []
    for args, kw in CALLS[scr]:
        src = kw.get(name, args[idx[0]] if idx[0] < len(args) else ps[idx[0]][1])
        if src is None: return None
        saved = dict(CUR); CUR.clear()
        try: v = try_sval(src, Unknown)
        finally: CUR.update(saved)
        if v is Unknown or isinstance(v, (list, dict, set)): return None
        if v not in vals: vals.append(v)
    return vals if (0 if one else 1) < len(vals) <= MAX_VARIANTS else None     # one: a single value is fine too (a constant)

def local_values(scr, name, params=False, one=False):
    """the values a screen variable can take: its default + every literal SetScreenVariable / SetLocalVariable /
    ToggleScreenVariable value for it in this screen (None: not enumerable)"""
    vals = []
    d = dict(CUR.get('defaults', []))
    if name in d and name in [p for p, _ in params_of(scr)] and CALLS.get(scr):    # a parameter with a default: what
        vals = param_values(scr, name, True)                                           # the callers pass (or the default)
        if vals is None: return None
        vals = list(vals)
    elif name in d:
        v = try_sval(d[name], Unknown)
        if v is Unknown: return None
        vals.append(v)
    else: return param_values(scr, name, one) if params else None
    sl = SCREENS.get(scr, (None, None))[1]
    for k in cv.walk(sl.kids if sl else []):
        for m in re.finditer(r'(?:SetScreenVariable|SetLocalVariable)\(\s*[\'"]%s[\'"]\s*,\s*([^()]+?)\s*\)' % re.escape(name), k.text):
            v = try_sval(m.group(1), Unknown)
            if v is Unknown: return None
            if v not in vals: vals.append(v)
        for m in re.finditer(r'ToggleScreenVariable\(\s*[\'"]%s[\'"]\s*(?:,([^()]*))?\)' % re.escape(name), k.text):
            for x in (m.group(1) or 'True, False').split(','):
                v = try_sval(x, Unknown)
                if v is Unknown: return None
                if v not in vals: vals.append(v)
    return vals if (0 if one else 1) < len(vals) <= 6 else None

def node_variants(ln, toks, kw, cond, prefix, scr):
    """a displayable whose properties depend on screen variables (`if v == ...:` property blocks, `font v`) ->
    one node per combination of the values those variables can take, each shown under its own condition
    (Ren'Py re-evaluates them on every interaction; ours are fixed per node)"""
    chains = prop_chains(ln.kids)
    head = toks[1:]
    # property blocks whose conditions are run-time values (`if chat.highlighted: background Frame(...)` / `else:
    # background None`): one node per branch, each shown under that branch's condition
    force = CUR.setdefault('force_pick', {})
    rt = [(i, ch) for i, _, ch in chains if id(ln.kids[i]) not in force and
          any(c is not None and try_sval(c, Unknown) is Unknown for c, _ in ch) and
          not (dyn_names([c for c, _ in ch if c]) and all(local_values(scr, nm) is not None for nm in dyn_names([c for c, _ in ch if c])))]
    if rt and CUR.get('variant_depth', 0) <= 2:
        i, ch = rt[0]
        conds = [c for c, _ in ch]
        if conds[-1] is not None: conds.append(None)          # no else: the plain properties when nothing matches
        out = []; prev = []
        CUR['variant_depth'] = CUR.get('variant_depth', 0) + 1
        for k, c in enumerate(conds):
            vc = ' and '.join(['not (%s)' % x for x in prev] + (['(%s)' % c] if c is not None else [])) or None
            force[id(ln.kids[i])] = k
            out += node_variants(ln, toks, kw, andc(cond, vc) if vc else cond, prefix, scr)
            if c is not None: prev.append(c)
        del force[id(ln.kids[i])]; CUR['variant_depth'] -= 1
        return out
    srcs = [c for _, _, ch in chains for c, _ in ch if c] + [join(head)] + [x.text for x in ln.kids if not x.kids]
    # `if p:` blocks mixing properties and children (`if vertical: left_padding 20 / text ...` `else: xsize 400 / text`):
    # their conditions on enumerable screen parameters make variants too (each variant folds the block statically)
    mixc = []
    for x in ln.kids:
        mm = re.match(r'(if|elif)\s+(.+?):?\s*$', x.text.strip())
        if mm and x.kids and any(lex(y.text) and PROP_RE.match(lex(y.text)[0][1].rstrip(':')) and not y.kids for y in x.kids):
            ns = dyn_names([mm.group(2)])
            if ns and all(CUR.get('locals', {}).get(nm) == mangle(scr, nm) for nm in ns): srcs.append(mm.group(2)); mixc.append(mm.group(2))
    names = dyn_names(srcs)
    # screen parameters only matter where the converter needs a fixed value: the style name (`style style` with
    # show screen x('some_style')); elsewhere the player evaluates them at run time
    stat = dyn_names([m.group(1) for s in srcs for m in re.finditer(r'(?:^|\s)style(?:_prefix|_group)?\s+(\S+)', s)]) + [n for n in dyn_names(mixc)]
    pnames = {p for p, _ in params_of(scr)} - set(dict(CUR.get('defaults', [])))
    names = [nm for nm in names if nm not in pnames or nm in stat] + [nm for nm in stat if nm not in names]
    if not names or CUR.get('variant_depth', 0) > 2: return [node_of(ln, toks, kw, cond, prefix, scr)]
    vals = []
    for nm in names:
        v = local_values(scr, nm, params=True, one=nm in stat)
        if v is None: return [node_of(ln, toks, kw, cond, prefix, scr)]
        vals.append(v)
    combos = [[]]
    for v in vals: combos = [c + [x] for c in combos for x in v]
    if len(combos) > MAX_VARIANTS: return [node_of(ln, toks, kw, cond, prefix, scr)]
    out = []; bind0 = CUR.get('bind', {})
    CUR['variant_depth'] = CUR.get('variant_depth', 0) + 1
    for combo in combos:
        CUR['bind'] = dict(bind0, **dict(zip(names, combo)))
        vc = ' and '.join('(%s == %r)' % (nm, v) for nm, v in zip(names, combo))
        if combo == [v[0] for v in vals]:          # the start values also stand for values nobody listed
            vc = '(%s) or not (%s)' % (vc, ' or '.join('(%s)' % ' and '.join('(%s == %r)' % (nm, v) for nm, v in zip(names, c)) for c in combos))
        out.append(node_of(ln, toks, kw, andc(cond, vc), prefix, scr))
    CUR['bind'] = bind0; CUR['variant_depth'] -= 1
    return out

VP_LINES = {}
def node_of(ln, toks, kw, cond, prefix, scr):
    n = new_node(TYPE_OF[kw], -1 if cond is None else expr(cond))
    if kw == 'viewport':           # clipped, scrolled to the focused child (player). 2 + the viewport line's number: the
        # same line reached through `use` from two screens shares its scroll in the player (older players: any nonzero)
        n.setdefault('_x', {})['vp'] = 2 + VP_LINES.setdefault(id(ln), len(VP_LINES))
    if kw == 'vbar': n.setdefault('_x', {})['bflags'] = 1      # Ren'Py's vbar: vertical (style vbar)
    head = toks[1:]
    if head and head[-1] == ('p', ':'): head = head[:-1]
    pos, props = split_args(head, kw in ('text', 'label', 'textbutton'))
    # block properties, `has` box, child displayables
    kid_lines = []; has = None
    kids_in = list(ln.kids)
    for i, j, chain in reversed(prop_chains(kids_in)):       # property blocks: the branch the (bound) values pick
        pick = None
        fk = CUR.get('force_pick', {}).get(id(kids_in[i]))
        if fk is not None:                                      # node_variants: this node stands for one branch
            kids_in[i:j] = list(chain[fk][1]) if fk < len(chain) else []; continue
        for c, body in chain:
            v = True if c is None else try_sval(c, Unknown)
            if v is Unknown: pick = None; break
            if v: pick = body; break
        if pick is None and any(c is not None and try_sval(c, Unknown) is Unknown for c, _ in chain): continue
        kids_in[i:j] = list(pick or [])
    # mixed `if p:` blocks (properties + children) whose conditions are all known here (bound screen parameters /
    # constants): splice the picked branch in, so its properties reach this node (children stay children)
    for i, j, chain in reversed(prop_chains(kids_in, mixed=True)):
        vs = [True if c is None else try_sval(c, Unknown) for c, _ in chain]
        if any(v is Unknown for v in vs): continue
        kids_in[i:j] = next((list(b) for v, (_, b) in zip(vs, chain) if v), [])
    kids_in = cond_actions(kids_in, props)
    for ki, k in enumerate(kids_in):
        kt = lex(k.text)
        if not kt: continue
        w = kt[0][1].rstrip(':')
        if w == 'at' and k.kids:            # inline `at transform:` block
            n['_atl_kids'] = k.kids; props += props_of(kt); continue
        if w == 'has' and len(kt) > 1:     # `has X ...`: X (a box, or any displayable as unrpyc writes a lone child)
            syn = copy.copy(k)               # takes every following line: its properties and children
            rest = kids_in[ki + 1:]
            syn.text = k.text.strip()[4:].strip().rstrip(':') + (':' if rest else '')
            syn.kids = rest
            kid_lines.append(syn); break
        if w in DISPLAYABLES and not (w in ('add', 'image', 'text', 'label') and False):
            if w in ('text', 'label', 'image', 'add', 'hotspot', 'bar') and kw in ('textbutton',): pass
            kid_lines.append(k)
        elif PROP_RE.match(w): props += props_of(kt)
        else: kid_lines.append(k)
    if kw == 'input':
        inp = {k: v for k, v in props if k in INPUT_PROPS}
        props = [(k, v) for k, v in props if k not in INPUT_PROPS]
    pref = prefix
    for k, v in props:
        if k in ('style_prefix', 'style_group'): pref = try_sval(v, pref)
    # style defaults first, inline properties override
    sname = None
    for k, v in props:
        if k == 'style': sname = try_sval(v)
    say_id = try_sval(dict(props).get('id', 'None'), None) if kw == 'text' else None
    if kw == 'text' and CUR.get('name') == 'nvl' and re.fullmatch(r'\s*\w+\.(what|who)_id\s*', dict(props).get('id', '')):
        say_id = dict(props)['id'].strip().split('.')[1][:-3]
        SAY_STYLES.setdefault(('nvl', say_id), 'nvl_dialogue' if say_id == 'what' else 'nvl_label')   # Ren'Py's NVL what / who styles
    if say_id in ('what', 'who'):          # a say screen's text: the speaking Character's what_style / who_style wins
        st_ = SAY_STYLES.get((CUR.get('name'), say_id))
        if st_: sname = st_
        if say_id == 'what': n.setdefault('_x', {})['sayw'] = 1
        cps_ = try_sval(dict(props).get('slow_cps', 'None'), None)
        if say_id == 'what' and isinstance(cps_, (int, float)) and not isinstance(cps_, bool) and cps_ > 0: n['_x']['scps'] = int(cps_)
    base = BASE_STYLE.get(kw)
    if not sname and base: sname = (pref + '_' + base) if pref else base
    if sname:
        for k, v in style_props(sname):
            if kw in ('text', 'input') and k in TEXT_KEYS | {'textalign'}: apply_text_prop(n, k, v)
            else: apply_prop(n, k, v, CUR, True)
        if kw in ('textbutton', 'label'):
            for k, v in style_props(sname + '_text'): apply_text_prop(n, k, v)
    for k, v in props:
        if k not in ('style', 'style_prefix', 'style_group'): apply_prop(n, k, v, CUR)
    if say_id == 'who' and CUR.get('name') == 'nvl' and 'dcol' not in n.get('_x', {}) and 'color' not in dict(props):
        # Ren'Py: the Character's who_args (color=) win over the nvl_label style: entry[2] at run time (None keeps the style)
        n.setdefault('_x', {})['dcol'] = expr(dict(props)['id'].strip().split('.')[0] + '._who_color')
    tf = n.pop('_tf', None)
    if tf:                               # `add "x" alpha 0.5` / `rotate 90`: the player's ATL state for the node
        if n.get('_x', {}).get('atl') is not None: U('transform properties with at (ignored)', repr(tf))
        else:
            prog = at_program('transform:', [cv.Line(0, '%s %r' % kv, 0, '') for kv in tf.items()])
            if prog is not None: n.setdefault('_x', {})['atl'] = prog
    x_ = n.get('_x', {})
    if n['type'] == T['IMAGEMAP'] and 'gnd' in x_:     # Ren'Py: no idle = the ground; no ground = the idle
        if not isinstance(n.get('idle'), int) or n['idle'] < 0: n['idle'] = x_['gnd']
        if x_['gnd'] < 0 or x_['gnd'] == n['idle']: del x_['gnd']
    if kw in ('text', 'label', 'textbutton', 'input'): text_font(n, kw, sname); text_style_x(n, kw, sname)
    if kw in ('text', 'label'):          # outside a button only `color` counts (idle_/hover_/selected_ are button states)
        c = n.get('_plainc')
        if c is None:
            base = n.get('_tstyle') or (sname + '_text' if kw == 'label' else sname) if sname or n.get('_tstyle') else None
            for s_ in list(reversed(style_chain(base))) + ['default'] if base else ['default']:
                pr = dict(style_props(s_)) if s_ in STYLES else {}
                if 'color' in pr:
                    try: c = color(sval(pr['color'])); break
                    except (Unknown, TypeError, ValueError): pass
        if c is not None: n['color'] = c
    P = join(pos)
    if kw in ('text', 'label') and re.match(r'''^_?\(?\s*[ru]?["']\{(?:color=#[0-9a-fA-F]{6}00|alpha=0(?:\.0*)?)\}''', P):
        return None                       # invisible text (screen-reader hints): nothing to draw
    if kw in ('text', 'label', 'textbutton'):
        mt_ = re.match(r'^_{1,2}\s*\((.*)\)$', P.strip(), re.S)
        if mt_ and not re.match(r'''^\s*[ru]?["']''', mt_.group(1)): P = mt_.group(1)     # _(f"...") / __(expr): the value itself
        P = re.sub(r'''(?<![\w.])([fFrR]{1,2})\s+(?=["'])''', r'\1', P).strip()          # the lexer's f "..." -> f".."
        try: s = sval(P)
        except Unknown: s = None
        try: lit = isinstance(ast.parse(P, mode='eval').body, ast.Constant)
        except SyntaxError: lit = P.startswith(('"', "'"))
        if isinstance(s, str): n['text'] = cv.G.s(cv.text_clean(rename_text(static_text(lead_font(s, n)))))
        elif lit: n['text'] = cv.G.s(cv.text_clean(rename_text(static_text(lead_font(cv.pystr(P), n)))))
        elif re.fullmatch(r'[\w.]+', P) or text_expr_ok(P):
            # a value: Ren'Py's Text substitutes it when shown ([name] / [[ in run-time strings: \x01s, player expand)
            n['text'] = cv.G.s('\x01s%d\x02' % expr(P))
        else: n['text'] = -1
        if n['text'] < 0: U('text expression', P)
        elif n.get('_tmk'): n['text'] = cv.G.s(n['_tmk'][0] + cv.G.strings[n['text']] + n['_tmk'][1])
    elif kw == 'input':
        input_node(n, inp, scr)
    elif kw in ('add', 'image'):
        tfz = n.pop('_tfz', None)
        if P and not dyn_image(n, P, tfz):
            if tfz and not zoom_bakes(P, tfz): zoom_atl(n, tfz)       # an ATL picture: zoomed by the player
            elif tfz: P = 'Transform(%s, %s)' % (P, ', '.join('%s=%r' % kv for kv in tfz.items()))
            n['idle'] = img_file(P); transform_layout(n, P)
        bake_node(n)
    elif kw == 'hotspot':
        try:
            x, y, w, h = sval(P); sc, W, H, ox, oy = geom()
            n['hx'], n['hy'], n['hw'], n['hh'] = (int(round(v * sc)) for v in (x, y, w, h))
        except (Unknown, ValueError): U('hotspot rect', P); return None
    elif kw == 'timer':
        n['timer'] = expr(P, ms=True)
        n['repeat'] = int(bool(try_sval(dict(props).get('repeat', 'False'), False)))
    elif kw == 'key':
        name = try_sval(P)
        n['key'] = KEYS.get(name, 0) if isinstance(name, str) else 0
        if not n['key']: U('key ' + str(name), ln.text); return None
    if kw == 'viewport' and 'id' in dict(props):
        vid = try_sval(dict(props)['id'])
        if isinstance(vid, str): n.setdefault('_x', {})['vpid'] = cv.G.s(vid)
    if kw == 'viewport' and dict(props).get('yadjustment'):
        # an Adjustment object (ui.adjustment()): the scroll position lives in it (value / range / page), the game
        # reads and sets it (value = float('inf') sticks to the bottom)
        before = cv.LOG.get('expression', 0); e = expr(dict(props)['yadjustment'])
        if cv.LOG.get('expression', 0) == before: n.setdefault('_x', {})['vadj'] = e
    if kw in ('bar', 'vbar', 'hotbar'):
        val = dict(props).get('value') or P
        m = re.match(r'\s*adjustment\s+(.+)$', val or '', re.S)
        if m: apply_prop(n, 'adjustment', m.group(1), CUR)
        elif val and not (dict(props).get('adjustment') and not dict(props).get('value')): bar_value(n, val)
    elif kw == 'side' and P:          # side "c r b": child k goes to position k (4 bits each, up to 7 children)
        s_ = try_sval(P.strip())
        if isinstance(s_, str):
            code = 0
            for k_, p_ in enumerate(s_.split()[:7]): code |= SIDE_POS.get(p_, 0) << (4 * k_)
            n.setdefault('_x', {})['side'] = code
    elif kw in ('grid', 'vpgrid'):
        a = [try_sval(x) for x in P.split()] if P else []
        if len(a) >= 1 and isinstance(a[0], int): n['cols'] = a[0]
    elif kw == 'imagebutton' and P:
        n['idle'] = img_file(P)
    if kw in ('textbutton', 'button') and click_blocker(kw, P, dict(props), kid_lines):
        # an invisible button over (most of) the screen whose action is NullAction(): a click blocker (the pause under a
        # minigame screen goes on only through its other buttons) = `key "dismiss" action NullAction()`
        n['type'] = T['KEY']; n['key'] = KEYS['dismiss']; n['action'] = 0; n['kids'] = []
        return n
    if kw in ('textbutton', 'imagebutton', 'button', 'hotspot') and n['action'] == 0 and 'action' in dict(props) \
            and n.get('sensitive', -1) == -1:
        n['sensitive'] = cv.compile_expr('False')     # its actions can't run on the PSP: shown disabled, not dead
    if kw in ('textbutton', 'imagebutton', 'button', 'hotspot'): CUR['nfocus'] += 1
    kids = []
    outer = CUR.get('parent'), CUR.get('parent_spacing'), CUR.get('parent_wrap')
    CUR['parent'] = TYPE_OF.get(has, 'VBOX') if has else TYPE_OF.get(kw, 'FIXED'); CUR['parent_spacing'] = n['spacing']
    CUR['parent_wrap'] = any(k == 'box_wrap' and try_sval(v) for k, v in props)
    build_kids(kid_lines, None, pref, kids, scr)
    CUR['parent'], CUR['parent_spacing'], CUR['parent_wrap'] = outer
    if has and kids:
        box = new_node(TYPE_OF.get(has, 'VBOX'), -1); box['kids'] = kids
        if has in ('vbox', 'hbox') and pref:
            for k, v in style_props(pref + '_' + has): apply_prop(box, k, v, CUR, True)
        kids = [box]
    n['kids'] = kids
    if os.environ.get('DUMP_SCR') == CUR.get('name'):        # debugging: the screen's nodes as compiled (stderr)
        print('DUMP_SCR', kw, {k: v for k, v in n.items() if k != 'kids'}, file=sys.stderr)
    return n

def click_blocker(kw, P, pr, kid_lines):
    """an invisible button (no text, no children, transparent / no background) covering half the screen or more
    whose only action is NullAction()"""
    if not re.fullmatch(r'\s*NullAction\s*\(\s*\)\s*', pr.get('action', '') or ''): return False
    if kid_lines or (kw == 'textbutton' and try_sval(P, None) not in ('', None)) or (kw == 'textbutton' and not P): return False
    if any(k.endswith(('_background', 'idle_child', 'hover_child')) for k in pr): return False
    bg = try_sval(pr['background'], Unknown) if 'background' in pr else Unknown
    if not (bg is None or (isinstance(bg, str) and re.fullmatch(r'#(?:[0-9a-fA-F]{3}0|[0-9a-fA-F]{6}00)', bg))): return False
    W, H = cv.G.screen_w, cv.G.screen_h
    w = h = None
    xy = try_sval(pr['xysize'], None) if 'xysize' in pr else None
    if isinstance(xy, (tuple, list)) and len(xy) == 2: w, h = xy
    if 'xsize' in pr: w = try_sval(pr['xsize'], None)
    if 'ysize' in pr: h = try_sval(pr['ysize'], None)
    if try_sval(pr.get('xfill', 'False'), False): w = 1.0
    if try_sval(pr.get('yfill', 'False'), False): h = 1.0
    def px(v, full): return v * full if isinstance(v, float) and v <= 1.0 else v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    w, h = px(w, W), px(h, H)
    return w is not None and h is not None and w * h >= 0.5 * W * H

INPUT_PROPS = {'value', 'default', 'length', 'allow', 'exclude', 'id', 'changed', 'pixel_width', 'copypaste', 'prefix',
               'suffix', 'mask', 'caret_blink', 'multiline', 'action', 'arrowkeys'}
def input_node(n, p, scr):
    """`input value X` / `input default "..."`: a text field the player fills with the on-screen keyboard. Its
    InputValue lives in a hidden screen variable (made once per show, so Enable / Toggle find the same object)"""
    CUR.setdefault('ninput', 0); CUR['ninput'] += 1; k = CUR['ninput']
    val = p.get('value'); focus = 0
    if val is None:                    # plain input: its text in a screen variable, Enter returns it (call screen)
        tv = '__input_text%d' % k
        CUR['locals'][tv] = mangle(scr, tv); CUR['defaults'].append((tv, p.get('default', '""')))
        val = 'VariableInputValue(%r, returnable=True)' % CUR['locals'][tv]; focus = 1
        if 'changed' in p: U('input changed=', p['changed'])
    try: t = ast.parse(val, mode='eval').body
    except SyntaxError: U('input value', val); return
    if isinstance(t, ast.Call):        # an inline InputValue(...): one object per show
        if not any(k_.arg == 'default' and isinstance(k_.value, ast.Constant) and not k_.value.value for k_ in t.keywords) and focus == 0:
            focus = 1
        hv = '__input_value%d' % k
        CUR['locals'][hv] = mangle(scr, hv); CUR['defaults'].append((hv, ast.unparse(Rename().visit(t))))
        val = hv
    n['text'] = expr(val)
    n['repeat'] = focus
    ln = try_sval(p.get('length', 'None'))
    n['key'] = ln if isinstance(ln, int) and ln > 0 else 0
    al, ex = try_sval(p.get('allow', 'None')), try_sval(p.get('exclude', 'None'))
    n['idle'] = cv.G.s(al) if isinstance(al, str) else -1
    n['hover'] = cv.G.s(ex) if isinstance(ex, str) else -1
    CUR['nfocus'] += 1

def cond_actions(kids, props):
    """`if c:` / `else:` blocks of property lines inside a button (action / selected / sensitive per branch) ->
    one If(...) action; the blocks are removed from the child lines"""
    out = []; i = 0
    while i < len(kids):
        k = kids[i]; t = k.text.strip()
        if not re.match(r'if\b', t) or not k.kids:
            out.append(k); i += 1; continue
        chain = [(t[2:].rstrip(':').strip(), k)]; j = i + 1
        while j < len(kids) and re.match(r'(elif\b|else\s*:)', kids[j].text.strip()):
            tt = kids[j].text.strip()
            chain.append((tt[4:].rstrip(':').strip() if tt.startswith('elif') else None, kids[j])); j += 1
        def only_props(b): return all(lex(x.text) and PROP_RE.match(lex(x.text)[0][1].rstrip(':')) and not x.kids for x in b.kids)
        if not all(only_props(b) for _, b in chain):
            out.append(k); i += 1; continue
        acts = []
        for c, b in chain:
            a = [v for kk, v in props_of_lines(b.kids) if kk in ('action', 'clicked')]
            acts.append((c, a[0] if a else 'NullAction()'))
        if any(a != 'NullAction()' for _, a in acts):
            src = acts[-1][1] if acts[-1][0] is None else 'NullAction()'
            for c, a in reversed(acts[:-1] if acts[-1][0] is None else acts):
                src = 'If(%s, true=%s, false=%s)' % (c, a, src)
            props.append(('action', src))
        i = j
    return out

def props_of_lines(lines):
    out = []
    for x in lines: out += props_of(lex(x.text))
    return out

BAR_VAR = 'pspurp__bar_value'      # (a store name: '_' names are engine-only)
def bar_adjust(n, action_src, step):
    """a bar the player can move: node action = what runs after the new value is written to BAR_VAR"""
    a = actions(action_src)
    if not a: return
    n['action'] = a; x = n.setdefault('_x', {}); x['bstep'] = step; x['bvar'] = cv.var_id(BAR_VAR)
    CUR['nfocus'] = CUR.get('nfocus', 0) + 1

def bar_value(n, val):
    val = re.sub(r'\s*\(\s*', '(', val.strip(), count=1)
    m = re.match(r'([XY])ScrollValue\((.*)\)$', val)
    if m:                                  # a viewport's scroll position (the player looks the id up)
        vid = try_sval(m.group(2).strip())
        if isinstance(vid, str): n.setdefault('_x', {})['bvp'] = cv.G.s(vid); return
        U('bar value', val); return
    m = re.match(r'AnimatedValue\((.*)\)$', val)
    if m:
        try: call = ast.parse(val.strip(), mode='eval').body
        except SyntaxError: U('bar value', val); return
        a = [ast.unparse(x) for x in call.args]; kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
        names = ['value', 'range', 'delay', 'old_value']
        args = dict(zip(names, a)); args.update(kw)
        for x in ('value', 'range', 'delay', 'old_value'):
            src = args.get(x, {'value': '0', 'range': '1', 'delay': '1', 'old_value': args.get('value', '0')}[x])
            for nm in re.findall(r'[A-Za-z_]\w*', src):
                if nm in CUR['locals']: CUR['ms'].add(CUR['locals'][nm])
            n[{'value': 'bval', 'range': 'brange', 'delay': 'bdelay', 'old_value': 'bold'}[x]] = expr(src, ms=True)
        return
    m = re.match(r'(?:StaticValue|VariableValue|ScreenVariableValue|FieldValue)\((.*)\)$', val)
    if m:
        try: call = ast.parse(val.strip(), mode='eval').body
        except SyntaxError: U('bar value', val); return
        fn = ast.unparse(call.func); a = [ast.unparse(x) for x in call.args]
        if fn == 'StaticValue': n['bval'], n['brange'] = expr(a[0] if a else '0'), expr(a[1] if len(a) > 1 else '1')
        elif fn in ('VariableValue', 'ScreenVariableValue') and a:
            v = try_sval(a[0]); n['bval'] = cv.compile_expr('0') if not isinstance(v, str) else expr(v)
            kws = {k.arg: ast.unparse(k.value) for k in call.keywords if k.arg}
            rsrc = a[1] if len(a) > 1 else kws.get('range', '1')          # (range= as a keyword too)
            n['brange'] = expr(rsrc)
            rv = try_sval(rsrc)
            if isinstance(rv, float) and rv.is_integer(): rv = int(rv)
            st = try_sval(kws.get('step', 'None'), None)
            if isinstance(v, str) and isinstance(rv, int) and not isinstance(rv, bool):     # Ren'Py: step range // 10 (>= 1)
                bar_adjust(n, '%s(%r, %s)' % ('SetVariable' if fn == 'VariableValue' else 'SetScreenVariable', v, BAR_VAR),
                           st if isinstance(st, int) and st > 0 else max(rv // 10, 1))
        else: U('bar value ' + fn, val)
        return
    U('bar value', val)

# ----------------------------------------------------------------------------------------------- actions
def actions(src):
    try: tree = Rename(False).visit(ast.parse(src.strip(), mode='eval')).body
    except SyntaxError: U('action syntax', src); return 0
    lst = []
    act_node(tree, lst)
    return act_list(lst)

def useful_screen(sid):
    """a menu screen with at least one button that does something besides closing (a language picker whose
    Language() actions can't run is not worth opening: the button that opens it is shown disabled)"""
    def does(n):
        if n['type'] not in (T['TEXTBUTTON'], T['IMAGEBUTTON'], T['BUTTON'], T['HOTSPOT']) or not n['action']: return False
        k = ACT[n['action']]
        return any(ACT[n['action'] + 1 + 4 * i] not in (A['RETURN'], A['HIDE'], A['NULL']) for i in range(k))
    root = DEFS.get(sid, {}).get('root')
    return True if root is None else n_has(root, does)       # (still being compiled: a screen opening itself)

def act_list(lst):
    if not lst or all(a[0] == A['NULL'] for a in lst): return 0      # nothing to do: not focusable
    off = len(ACT); ACT.append(len(lst))
    for a in lst:
        rec = list(a) + [0] * (4 - len(a))
        if isinstance(rec[1], tuple) and rec[1][0] == 'label': JUMPFIX.append((len(ACT) + 1, rec[1][1])); rec[1] = -1
        ACT.extend(rec)
    return off

def label_or_expr(n):
    if isinstance(n, ast.Constant) and isinstance(n.value, str): return ('label', n.value)
    try:
        v = snode(n, 0)
        if isinstance(v, str): return ('label', v)
    except Unknown: pass
    return None

def act_value(src):
    """an action passed as a value (screen parameter): its compiled action list offset, as a constant expression"""
    return cv.compile_expr(str(actions(src)))

def act_node(n, out):
    if isinstance(n, (ast.List, ast.Tuple)):
        for e in n.elts: act_node(e, out)
        return
    if isinstance(n, ast.Constant) and n.value is None: return
    if isinstance(n, ast.Name) and n.id in cv.G.defines:
        try: return act_node(ast.parse(cv.G.defines[n.id], mode='eval').body, out)
        except SyntaxError: pass
    if isinstance(n, ast.Name) and CUR and n.id in CUR.get('actsrc', {}):          # an action given as a `use` argument
        src0 = CUR['actsrc'].pop(n.id)                  # (popped while compiling: no self-reference loop)
        try: return act_node(ast.parse(src0, mode='eval').body, out)
        finally: CUR['actsrc'][n.id] = src0
    if isinstance(n, ast.Name) and CUR and CUR.get('aparams') and n.id in {mangle(CUR.get('name', ''), p) for p in CUR['aparams']}:
        out.append((A['ACTV'], cv.compile_expr(n.id))); return      # (screen locals are renamed to their mangled names)
    if isinstance(n, (ast.Attribute, ast.Name, ast.Subscript)) and cv.PY.method_in_game('__call__'):
        # an action held in a value (`i.action` of a menu item, an Action object in a variable): called at run time
        G = cv.G; skip = cv.PY.emit_jump_fix(); pc = len(G.code); code = []
        try: ok = cv.PY.emit_obj(ast.Call(ast.Attribute(n, '__call__', ast.Load()), [], []), code)
        except Exception: ok = False
        if ok:
            code.append(cv.E_END); i = len(G.exprs); G.exprs.extend(code); cv.emit(cv.OP['EVAL'], i)
        cv.emit(cv.OP['ARET']); G.code[skip] = len(G.code)
        if ok: out.append((A['CODE'], pc)); return
    if not isinstance(n, ast.Call): U('action ' + ast.unparse(n)[:30], ast.unparse(n)); return
    fn = ast.unparse(n.func); a = n.args; kw = {k.arg: k.value for k in n.keywords}
    src = lambda x: ast.unparse(x)
    if fn == 'Jump' and a:
        lab = label_or_expr(a[0])
        out.append((A['JUMP'], lab) if lab else (A['JUMPX'], expr(src(a[0]))))
    elif fn == 'Call' and a:
        lab = label_or_expr(a[0])
        if lab: out.append((A['CALL'], lab))
        else: U('Call expression', src(n))
    elif fn == 'Return':
        out.append((A['RETURN'], expr(src(a[0])) if a else cv.compile_expr('True' if not a else '0')))
    elif fn in ('SetVariable', 'SetScreenVariable', 'SetLocalVariable', 'SetField') and len(a) >= 2:
        if fn == 'SetField':
            obj = src(a[0]); name = try_sval(src(a[1]))
            if not isinstance(name, str): U('SetField', src(n)); return
            out.append((A['SETVAR'], cv.var_id(obj + '.' + name), expr(src(a[2])) if len(a) > 2 else 0)); return
        name = try_sval(src(a[0]))
        if not isinstance(name, str): U(fn + ' name', src(n)); return
        vids = [var_of(name) if fn != 'SetVariable' else cv.var_id(name)]
        if fn != 'SetVariable' and CODE_MODE[0]: vids = screen_vars(name) or vids
        e_ = expr(src(a[1]))
        for vid in vids: out.append((A['SETVAR'], vid, e_))
    elif fn in ('ToggleVariable', 'ToggleScreenVariable', 'ToggleLocalVariable', 'ToggleField') and a:
        if fn == 'ToggleField':
            name = try_sval(src(a[1])) if len(a) > 1 else None
            if isinstance(name, str): out.append((A['TOGGLE'], cv.var_id(src(a[0]) + '.' + name)))
            else: U('ToggleField', src(n))
            return
        name = try_sval(src(a[0]))
        if not isinstance(name, str): U(fn + ' name', src(n)); return
        tv = a[1] if len(a) > 1 else kw.get('true_value'); fv_ = a[2] if len(a) > 2 else kw.get('false_value')
        vids = [var_of(name) if fn != 'ToggleVariable' else cv.var_id(name)]
        if fn != 'ToggleVariable' and CODE_MODE[0]: vids = screen_vars(name) or vids
        for vid in vids:
            if tv is not None: out.append((A['TOGGLE'], vid, expr(src(tv)) + 1, expr(src(fv_) if fv_ is not None else 'None') + 1))
            else: out.append((A['TOGGLE'], vid))
    elif fn == 'Hide' and not a:                         # Hide(): the screen the action came from
        out.append((A['HIDE'], -1))
    elif fn in ('Show', 'ShowTransient', 'Hide', 'ToggleScreen') and a:
        name = try_sval(src(a[0]))
        if not isinstance(name, str) and fn in ('Show', 'ShowTransient', 'Hide') and not a[2:]:
            # Show("customization_" + page.lower()): every screen whose name starts with the expression's constant
            # head is compiled; the player finds the one named at run time
            head = a[0]
            while isinstance(head, ast.BinOp) and isinstance(head.op, ast.Add): head = head.left
            pre = head.value if isinstance(head, ast.Constant) and isinstance(head.value, str) else \
                (head.values[0].value if isinstance(head, ast.JoinedStr) and head.values and isinstance(head.values[0], ast.Constant) else '')
            cands = [k for k in SCREENS if pre and k.startswith(pre)][:32]
            if cands:
                for k in cands: screen_id(k)
                out.append((A['SHOWX' if fn != 'Hide' else 'HIDEX'], expr(src(a[0])))); return
        if not isinstance(name, str): U(fn + ' expression', src(n)); return
        sid = screen_id(name)
        if fn == 'Hide': out.append((A['HIDE'], sid))
        elif fn == 'ToggleScreen': out.append((A['TOGGLESCREEN'], sid, 0))
        else:
            pairs = bind_args(name, [src(x) for x in a[2:]], {k: src(v) for k, v in kw.items() if k not in ('transition', '_layer', '_zorder', '_tag')})
            off = len(ACT); ACT.append(len(pairs))
            for v_, e_ in pairs: ACT.extend((v_, e_))
            out.append((A['SHOW'], sid, off, int(fn == 'ShowTransient')))     # transient: gone when the interaction ends
    elif fn == 'If' and a:
        t = []; f = []
        if len(a) > 1: act_node(a[1], t)
        if 'true' in kw: act_node(kw['true'], t)
        if len(a) > 2: act_node(a[2], f)
        if 'false' in kw: act_node(kw['false'], f)
        out.append((A['IF'], expr(src(a[0])), act_list(t), act_list(f)))
    elif fn in ('Play', 'Queue') and len(a) >= 2:
        ch = try_sval(src(a[0])); fname = src(a[1])
        chan = cv.CHANNELS.get(ch, 4)
        f = cv.audio_file(fname, 1 if chan == 0 else chan) if chan != 0 else cv.audio_file(fname, 0)
        if f >= 0: out.append((A['PLAY'], chan, f))
    elif fn == 'Stop' and a:
        out.append((A['STOP'], cv.CHANNELS.get(try_sval(src(a[0])), 4)))
    elif fn == 'Start':
        lab = label_or_expr(a[0]) if a else None
        out.append((A['START'], lab or -1))         # -1: the game's start label
    elif fn == 'ShowMenu':
        name = try_sval(src(a[0])) if a else 'save'
        if name in MENUS: out.append((A['SHOWMENU'], MENUS[name]))
        elif name in SCREENS and DEFS.get(screen_id(name), {}).get('flags', 0) & F_OK and useful_screen(screen_id(name)):
            out.append((A['SHOW'], screen_id(name), 0))
        else: U('ShowMenu ' + str(name), src(n))
    elif fn == 'Scroll' and len(a) >= 2:          # Scroll(viewport id, "vertical increase", amount="step"/"page")
        d = try_sval(src(a[1])); amt = kw.get('amount', a[2] if len(a) > 2 else None)
        am = try_sval(src(amt)) if amt is not None else 'step'
        dirs = {'vertical increase': 1, 'vertical decrease': -1, 'horizontal increase': 2, 'horizontal decrease': -2}
        if d not in dirs: U('Scroll direction', src(n)); out.append((A['NULL'],)); return
        out.append((A['SCROLL'], expr(src(a[0])), dirs[d], 1 if am == 'page' else 0))
    elif fn == 'EndReplay': out.append((A['NULL'],))    # no replays on the PSP (_in_replay is None): insensitive, like Ren'Py outside one
    elif fn == 'SetDict' and len(a) >= 3:              # SetDict(dict, key, value): dict[key] = value as a code action
        G = cv.G; skip = cv.PY.emit_jump_fix(); pc = len(G.code)
        ok = cv.compile_python('%s[%s] = %s' % (src(a[0]), src(a[1]), src(a[2])), quiet=True)
        cv.emit(cv.OP['ARET']); G.code[skip] = len(G.code)
        if ok: out.append((A['CODE'], pc))
        else: U('SetDict', src(n))
    elif fn == 'MainMenu': out.append((A['MAINMENU'], int(try_sval(src(kw['confirm'])) is not False) if 'confirm' in kw else 1))   # (Ren'Py asks first by default)
    elif fn == 'Quit': out.append((A['QUIT'],))
    elif (fn in cv.G.pyclasses or fn == 'Function' or fn.split('.')[-1] in cv.PY.game_methods()) and cv.PY.action_sub(n) is not None:
        out.append((A['CODE'], cv.PY.LAST_SUB[0]))
    elif fn == 'Preference' and len(a) >= 2 and try_sval(src(a[0])) == 'auto-forward' and try_sval(src(a[1])) in ('toggle', 'enable', 'disable'):
        v_ = cv.var_id('preferences.afm_enable'); m_ = try_sval(src(a[1]))     # the session auto-forward override
        if m_ == 'toggle': out.append((A['TOGGLE'], v_))
        else: out.append((A['SETVAR'], v_, expr('True' if m_ == 'enable' else 'False')))
    elif fn == 'Preference' and len(a) >= 2 and try_sval(src(a[0])) == 'text speed' and isinstance(try_sval(src(a[1])), (int, float)) \
            and not isinstance(try_sval(src(a[1])), bool):     # the game's text speed (used while the PSP setting is "Game default")
        out.append((A['SETVAR'], cv.var_id('preferences.text_cps'), expr(str(max(0, int(try_sval(src(a[1]))))))))
    elif fn in ('CaptureFocus', 'ClearFocus'):    # the focused button's rect, kept under a name (nearrect)
        nm = try_sval(src(a[0])) if a else 'default'
        if not isinstance(nm, str): U('action ' + fn, src(n)); out.append((A['NULL'],))
        else: out.append((A['CAPFOCUS' if fn == 'CaptureFocus' else 'CLRFOCUS'], cv.G.s(nm)))
    elif fn in ('OpenURL', 'Notify') and a:       # the PSP opens no browser: the link is shown as a notice
        before = cv.LOG.get('expression', 0); u = try_sval(src(a[0]))
        e = expr(repr('Link: ' + re.sub(r'^https?://(www[.])?', '', u)) if fn == 'OpenURL' and isinstance(u, str) else src(a[0]))
        if cv.LOG.get('expression', 0) != before: U('action ' + fn, src(n)); out.append((A['NULL'],))
        else: out.append((A['NOTICE'], e))
    elif fn == 'Confirm' and (a or 'prompt' in kw) and next((s for s in ('confirm', 'yesno_prompt') if s in SCREENS), None):
        # Confirm(prompt, yes, no) = layout.yesno_screen: the game's confirm screen shown with message / yes_action /
        # no_action, each action list starting with Hide(that screen)
        scr = next(s for s in ('confirm', 'yesno_prompt') if s in SCREENS)
        arg = lambda i, k: a[i] if len(a) > i else kw.get(k)
        yes, no = arg(1, 'yes'), arg(2, 'no')
        lst = lambda x: '[Hide(%r)%s]' % (scr, '' if x is None or (isinstance(x, ast.Constant) and x.value is None) else ', ' + src(x))
        act_node(ast.parse('Show(%r, message=%s, yes_action=%s, no_action=%s)' % (scr, src(arg(0, 'prompt')), lst(yes), lst(no)), mode='eval').body, out)
    elif fn in ('NullAction', 'Notify', 'With', 'Function', 'OpenURL', 'Help', 'Rollback', 'RollForward', 'Skip',
                'SetMixer', 'Preference', 'Confirm', 'Language', 'FileSave', 'FileLoad', 'FileAction', 'QuickSave',
                'QuickLoad', 'HideInterface', 'Screenshot', 'SelectedIf', 'SensitiveIf', 'renpy.restart_interaction'):
        if fn not in ('NullAction', 'With', 'SelectedIf', 'SensitiveIf'): U('action ' + fn, src(n))
        if fn in ('SelectedIf', 'SensitiveIf') and a: act_node(a[0], out)
        else: out.append((A['NULL'],))
    else:
        U('action ' + fn, src(n)); out.append((A['NULL'],))

# ----------------------------------------------------------------------------------------------- screens
def screen_id(name):
    global CUR
    if name not in IDS:
        IDS[name] = len(IDS); saved = CUR
        try: compile_screen(name)
        except Exception as e:            # a screen the converter trips on is left out (like an undefined one), not the game
            if os.environ.get('CONVERT_STRICT'): raise
            CUR = saved; cv.unsup('screen converter error', '%s: %s: %s' % (name, type(e).__name__, e))
            DEFS[IDS[name]] = dict(name=name, root=-1, flags=0, tag=None, defaults=[])
    return IDS[name]

def params_of(name):
    params, _ = SCREENS.get(name, ('()', None))
    try: fn = ast.parse('def f%s: pass' % params).body[0].args
    except SyntaxError: return []
    names = [x.arg for x in fn.args]; d = [None] * (len(names) - len(fn.defaults)) + [ast.unparse(x) for x in fn.defaults]
    names += [x.arg for x in fn.kwonlyargs]; d += [ast.unparse(x) if x is not None else None for x in fn.kw_defaults]
    return list(zip(names, d))

def bind_args(name, args, kwargs):
    """call-site arguments (caller scope) -> [(param var, expr)]"""
    ps = params_of(name); out = []
    d = DEFS.get(IDS.get(name), {})
    msp = d.get('ms', set())
    ap = d.get('aparams', ())
    val = lambda p, a: act_value(a) if p in ap else expr(a, ms=mangle(name, p) in msp)
    for (p, _), a in zip(ps, args):
        out.append((cv.var_id(mangle(name, p)), val(p, a)))
    for k, a in kwargs.items():
        if any(p == k for p, _ in ps): out.append((cv.var_id(mangle(name, k)), val(k, a)))
        else: cv.unsup('screen argument unknown', '%s(%s=...)' % (name, k))
    if len(args) > len(ps): cv.unsup('screen: extra positional arguments', name)
    return out

def compile_screen(name):
    global CUR
    sid = IDS[name]
    saved = CUR
    if name not in SCREENS:
        cv.unsup('screen not defined', name); DEFS[sid] = dict(name=name, root=-1, flags=0, tag=None, defaults=[]); return
    params, ln = SCREENS[name]
    CUR = dict(name=name, locals={}, defaults=[], flags=F_OK, tag=None, nfocus=0, unsup=0, ms=set(), exits=0)
    if name == 'nvl' and not ('_PspurpMenuEntry' in cv.G.pyclasses and [p for p, _ in params_of('nvl')][:2] == ['dialogue', 'items']):
        CUR['bind'] = {'items': []}       # NVL menus stay the player's own: the game's nvl screen gets no items
    for p, dflt in params_of(name):
        CUR['locals'][p] = mangle(name, p)
        if dflt is not None: CUR['defaults'].append((p, dflt))
    # parameters used as timer delays / animated bar values are seconds: stored as milliseconds
    for k in cv.walk(ln.kids):
        m = re.match(r'timer\s+([A-Za-z_]\w*)\b', k.text)
        if m and m.group(1) in CUR['locals']: CUR['ms'].add(CUR['locals'][m.group(1)])
        for m in re.finditer(r'AnimatedValue\(([^)]*)\)', k.text):
            for nm in re.findall(r'[A-Za-z_]\w*', m.group(1)):
                if nm in CUR['locals']: CUR['ms'].add(CUR['locals'][nm])
    # parameters used as a button's action (`screen s(okay=Return(True))` ... `action okay`): their value is an
    # action list offset (player A_ACTV), compiled from the default / each show/call site's argument
    pnames = {p for p, _ in params_of(name)}
    for k in cv.walk(ln.kids):
        for kk, v in props_of(lex(k.text)) if 'action' in k.text or 'clicked' in k.text else []:
            if kk not in ('action', 'clicked'): continue
            try: an = ast.parse(v.strip(), mode='eval').body
            except SyntaxError: continue
            for e in (an.elts if isinstance(an, (ast.List, ast.Tuple)) else [an]):
                if isinstance(e, ast.Name) and e.id in pnames and CUR['locals'].get(e.id) == mangle(name, e.id):
                    CUR.setdefault('aparams', set()).add(e.id)
    DEFS[sid] = CUR          # visible to recursive Show() bindings
    root = new_node('FIXED', -1)
    pref = None
    for k in ln.kids:
        kt = lex(k.text)
        if kt and kt[0][1] in SCREEN_KW:
            for k2, vt in screen_kw_pairs(kt):
                if k2 in ('style_prefix', 'style_group'): pref = try_sval(join(vt))
    # `on "show"` / `on "hide"` (also "replace" / "replaced"): action lists run when the screen shows / hides
    rest = []
    for k in ln.kids:
        m = re.match(r'on\s+(.+?)\s+action\s+(.+)$', k.text.strip(), re.S)
        if not m: rest.append(k); continue
        ev = try_sval(m.group(1), None); ev = [ev] if isinstance(ev, str) else list(ev) if isinstance(ev, (list, tuple)) else []
        off = actions(m.group(2))
        for e_ in ev:
            key = {'show': 'onshow', 'replace': 'onshow', 'hide': 'onhide', 'replaced': 'onhide'}.get(e_)
            if key and off and key not in root.get('_x', {}): root.setdefault('_x', {})[key] = off
            elif not key: U('statement on ' + str(e_), k.text)
    kids = []
    build_kids(rest, None, pref, kids, name)
    root['kids'] = kids; root['xfill'] = root['yfill'] = 1
    if os.environ.get('DUMP_SCR') == name: print('DUMP_SCR_DEFAULTS', CUR['defaults'], file=sys.stderr)
    dflt = [(cv.var_id(CUR['locals'][p]), act_value(v) if p in CUR.get('aparams', ()) else expr(v, ms=CUR['locals'][p] in CUR['ms']))
            for p, v in CUR['defaults']]
    flags = CUR['flags']
    if CUR['nfocus']: flags |= F_FOCUS
    if any(n_has(root, lambda n: n['type'] in (T['TIMER'], T['KEY']) or (n['type'] in (T['TEXTBUTTON'], T['IMAGEBUTTON'], T['BUTTON'], T['HOTSPOT']) and n['action']))
           for _ in [0]): flags |= F_EXIT
    if CUR['unsup']: flags &= ~F_OK
    DEFS[sid] = dict(name=name, root=root, flags=flags, tag=CUR['tag'], defaults=dflt, ms=CUR['ms'], unsup=CUR['unsup'], why=CUR.get('why', {}),
                     aparams=CUR.get('aparams', set()))
    CUR = saved

def n_has(n, pred):
    return pred(n) or any(n_has(k, pred) for k in n['kids'])

def flatten(root):
    """nodes -> flat list; each node's kids are contiguous"""
    if root == -1 or root is None: return -1
    idx = len(NODES); NODES.append(root)
    def place(n):
        if not n['kids']: n['kid0'], n['nkids'] = -1, 0; return
        n['kid0'] = len(NODES); n['nkids'] = len(n['kids'])
        NODES.extend(n['kids'])
        for k in n['kids']: place(k)
    place(root)
    return idx

# ----------------------------------------------------------------------------------------------- statements (hook from compile_block)
def stmt(kw, toks, t):
    """call/show/hide screen statements and renpy.*_screen calls; None = not a screen statement"""
    if kw in ('call', 'show', 'hide') and len(toks) > 1 and toks[1][1] == 'screen':
        m = re.match(r'\w+\s+screen\s+([\w.]+)\s*(\(.*\))?(.*)$', t.strip())
        if not m or m.group(1) == 'expression': cv.unsup(kw + ' screen expression', t); return False
        name = m.group(1); rest = m.group(3) or ''
        args, kwargs = call_args(m.group(2) or '()')
        ol = re.search(r'\bonlayer\s+(\w+)', rest)
        wt = re.search(r'\bwith\s+(.+?)\s*$', rest)
        if wt and kw == 'call' and name in SCREENS:      # the transition shows the screen, then the call waits
            emit('show', name, args, kwargs, t, ol.group(1) if ol else None); cv.emit_with(wt.group(1))
        r = emit(kw, name, args, kwargs, t, ol.group(1) if ol else None)
        if wt and kw != 'call' and name in SCREENS: cv.emit_with(wt.group(1))
        return r
    if kw == '$' and re.search(r'renpy\.(call|show|hide)_screen\(', t):
        m = re.match(r'\$\s*(?:([\w.]+)\s*=\s*)?renpy\.(call|show|hide)_screen\((.*)\)\s*$', t.strip())
        if not m: cv.unsup('renpy.*_screen form', t); return False
        a, k = call_args('(%s)' % m.group(3))
        if not a: cv.unsup('renpy.*_screen without name', t); return False
        name = try_sval(a[0])
        if not isinstance(name, str) and m.group(2) in ('show', 'hide') and not m.group(1):
            lay = try_sval(k['_layer']) if '_layer' in k else None
            return dyn_screen(m.group(2), a[0], a[1:], {x: y for x, y in k.items() if not x.startswith('_')}, t, lay if isinstance(lay, str) else None)
        if not isinstance(name, str): cv.unsup('renpy.*_screen expression', t); return False
        lay = try_sval(k['_layer']) if '_layer' in k else None
        k = {x: y for x, y in k.items() if not x.startswith('_')}
        ok = emit(m.group(2), name, a[1:], k, t, lay if isinstance(lay, str) else None)
        if m.group(1) and m.group(2) == 'call':
            cv.emit(cv.OP['SET'], cv.var_id(m.group(1)), cv.compile_expr('_return'))
        return ok
    return None

def dyn_screen(kw, e, args, kwargs, t, layer):
    """show / hide a screen whose name is an expression: OP_SCREEN with id -2-expr, the player finds the screen by
    name at run time (no arguments: they can't be bound to an unknown screen's parameters)"""
    if args or kwargs: cv.unsup('renpy.*_screen expression with arguments', t); return False
    mode = {'show': 0, 'hide': 2}[kw]
    if mode == 0 and layer and layer != 'screens': mode = 3 | (max(-127, min(127, cv.layer_z(layer))) + 128) << 8
    before = cv.LOG.get('expression', 0)
    cv.emit(OP_SCREEN, mode, -2 - cv.compile_expr(e), 0)
    return cv.LOG.get('expression', 0) == before

def call_args(src):
    try: c = ast.parse('f' + src, mode='eval').body
    except SyntaxError: return [], {}
    return [ast.unparse(x) for x in c.args], {k.arg: ast.unparse(k.value) for k in c.keywords if k.arg}

def screen_layer(name):
    """the screen's own `layer "x"` keyword (its default layer), or None"""
    for k in SCREENS.get(name, (None, None))[1].kids if name in SCREENS else []:
        kt = lex(k.text)
        if kt and kt[0][1] in SCREEN_KW:
            for k2, vt in screen_kw_pairs(kt):
                if k2 == 'layer':
                    v = try_sval(join(vt))
                    if isinstance(v, str): return v
    return None

def emit(kw, name, args, kwargs, t, layer=None):
    mode = {'show': 0, 'call': 1, 'hide': 2}[kw]
    if layer is None and mode in (0, 1): layer = screen_layer(name)     # (Ren'Py: a called screen goes on its own layer too)
    if mode == 0 and layer and layer != 'screens':     # shown on an image layer: `scene` on that layer removes it
        mode = 3 | (max(-127, min(127, cv.layer_z(layer))) + 128) << 8     # (older players read any mode >= 3 as show)
    elif mode == 1 and layer and layer != 'screens':   # called on an image layer: kind in the low byte, layer above
        mode = 1 | (max(-127, min(127, cv.layer_z(layer))) + 128) << 8     # (a popup the game shows on that layer is drawn above it)
    if name not in SCREENS:
        cv.unsup('%s screen: not defined (skipped)' % kw, t); cv.emit(cv.OP['NOP']); return False
    sid = screen_id(name)
    d = DEFS[sid]
    if mode == 1 and not (d['flags'] & F_EXIT):
        cv.unsup('call screen without a way out (skipped)', t); cv.emit(cv.OP['NOP']); return False
    global CUR
    saved = CUR; CUR = {'locals': {}, 'ms': set()}
    pairs = bind_args(name, args, kwargs) if mode != 2 else []
    CUR = saved
    cv.emit(OP_SCREEN, mode, sid, len(pairs), *[x for p in pairs for x in p])
    return mode == 2 or bool(d['flags'] & F_OK)          # hiding works whatever the screen's own support

def graphical_src(name, depth=0):
    """cheap source check before compiling a menu screen: imagemap / imagebutton / button background inside
    (template menus made of textbuttons stay on the built-in title, which reads better at 480x272)"""
    if name not in SCREENS or depth > 6: return False
    for k in cv.walk(SCREENS[name][1].kids):
        t = k.text.strip()
        if re.match(r'(imagemap|imagebutton|hotspot)\b', t) or (re.match(r'button\b', t) and any(re.match(r'(idle_)?background\b', x.text.strip()) for x in k.kids)): return True
        m = re.match(r'use\s+([\w.]+)', t)
        if m and graphical_src(m.group(1), depth + 1): return True
    return False

# ----------------------------------------------------------------------------------------------- build
def nvl_screen():
    """the game's own `screen nvl(dialogue, ...)` for NVL says when it compiles and its text stays readable at this
    scale (else the built-in NVL page): (screen id, dialogue variable) or None"""
    if 'nvl' not in SCREENS or not any(c.get('nvl') for c in cv.G.chars): return None
    if str(cv.G.overrides.get('builtin_nvl', '0')) not in ('0', 'False'): return None
    ps = [p for p, _ in params_of('nvl')]
    if not ps or ps[0] != 'dialogue': return None
    pr = dict(style_props('nvl_dialogue'))
    tsz = try_sval(pr['size']) if 'size' in pr else None
    if not isinstance(tsz, (int, float)): tsz = cv.gui_val('text_size') or 22 * cv.G.screen_h / 720
    if tsz * geom()[0] < float(os.environ.get('TEXT_MENU_MIN', 8)): return None
    sid = screen_id('nvl')
    if not DEFS[sid].get('root', -1) or DEFS[sid].get('root') in (None, -1): return None
    return sid, cv.var_id(mangle('nvl', 'dialogue'))

def overlay_actions():
    """config.overlay_functions the game appends at init (an auto-forward indicator that shows / hides its screen):
    each runs as Function(f) at the start of every interaction (OVLF section)"""
    names = []
    for _, ln in cv.G.__dict__.get('init_py', []):
        for k in cv.walk(ln.kids):
            for m in re.finditer(r'config\.overlay_functions\s*(?:\.append\(\s*(\w+)\s*\)|\+=\s*\[([\w\s,]+)\])', k.text):
                for nm in re.findall(r'\w+', m.group(1) or m.group(2)):
                    if nm not in names: names.append(nm)
    offs = []
    for nm in names:
        off = code_actions(ast.parse('Function(%s)' % nm, mode='eval').body) if nm in cv.G.pyfuncs else None
        if off: offs.append(off)
        else: cv.unsup('config.overlay_functions function (not run)', nm)
    return offs

def build(out):
    """after the script is compiled: main menu, label fixups, screens.bin. Returns report lines."""
    mm = -1
    # the game's own main menu: graphical ones always; text-button ones when their text stays readable at PSP
    # size (game menu text size x scale >= TEXT_MENU_MIN px, our font never goes below FONT_MIN_UI anyway, so the
    # layout keeps its proportions); --set builtin_menus=1 forces the built-in title
    tsize = cv.gui_val('button_text_size') or cv.gui_val('interface_text_size') or 22 * cv.G.screen_h / 720
    readable = isinstance(tsize, (int, float)) and tsize * geom()[0] >= float(os.environ.get('TEXT_MENU_MIN', 8))
    if 'main_menu' in SCREENS and str(cv.G.overrides.get('builtin_menus', '0')) in ('0', 'False') and (graphical_src('main_menu') or readable):
        sid = screen_id('main_menu'); d = DEFS[sid]
        graphical = n_has(d['root'], lambda n: n['type'] in (T['IMAGEBUTTON'], T['IMAGEMAP'], T['HOTSPOT']) or
                          (n['type'] == T['BUTTON'] and n['bg'] >= 0)) or (readable and n_has(d['root'], lambda n: n['type'] == T['TEXTBUTTON']))
        starts = n_has(d['root'], lambda n: n['action'] and any(ACT[n['action'] + 1 + 4 * i] == A['START'] for i in range(ACT[n['action']])))
        why = d.get('why', {})
        soft = all(k.startswith(('action ', 'ShowMenu ', 'at transform', 'image', 'statement on', 'statement nearrect')) or
                   (k == 'statement $' and 'GetTooltip' in why[k]) for k in why)   # dead buttons / no tooltips only
        if (d['flags'] & F_OK or soft) and graphical and starts: mm = sid
        else: cv.unsup('main_menu screen not used (built-in title)', 'supported=%d graphical=%d start=%d' % (bool(d['flags'] & F_OK), graphical, starts))
    cv.G.nvl_screen = nvl_screen()           # (after the main menu: compiling it may add screens)
    cv.G.overlay_acts = overlay_actions()
    for i, lab in JUMPFIX:
        if lab in cv.G.label_pc: ACT[i] = cv.G.label_pc[lab]
        else: cv.unsup('screen: jump to unknown label', lab); ACT[i] = -1
    roots = {sid: flatten(d['root']) for sid, d in DEFS.items()}
    mmv = cv.var_id('main_menu'); rv = cv.var_id('_return')
    names = {sid: cv.G.s(d['name']) for sid, d in DEFS.items()}
    tags = {sid: cv.G.s(d['tag']) if d.get('tag') else -1 for sid, d in DEFS.items()}
    w = [len(DEFS), len(NODES), len(ACT), len(FIELDS), mmv, rv, mm]
    for sid in range(len(DEFS)):
        d = DEFS[sid]
        w += [names[sid], roots[sid], d['flags'], tags[sid], len(d['defaults'])]
        for v, e in d['defaults']: w += [v, e]
    for n in NODES:
        x = n.get('_x')
        if x:
            n['ext'] = len(EXT)
            for k, v in x.items():
                if k == 'bord': EXT.extend([EXT_KEYS['bord_l'], v[0], EXT_KEYS['bord_t'], v[1], EXT_KEYS['bord_r'], v[2], EXT_KEYS['bord_b'], v[3]])
                elif k == 'dcands':
                    for sid_, fid_ in v: EXT.extend([EXT_KEYS['dc'], sid_, EXT_KEYS['df'], fid_])
                elif k in EXT_KEYS: EXT.extend([EXT_KEYS[k], int(v)])
            EXT.append(0)
    for n in NODES: w += [n[f] for f in FIELDS]
    w += ACT + [len(EXT)] + EXT
    w = [x - (1 << 32) if x >= (1 << 31) else x for x in w]      # colours are unsigned ABGR
    (out / 'screens.bin').write_bytes(b'RSC1' + struct.pack('<%di' % len(w), *w))
    rep = ['screens: %d compiled, %d nodes, main menu: %s' % (len(DEFS), len(NODES), DEFS[mm]['name'] if mm >= 0 else 'built-in')]
    for sid, d in sorted(DEFS.items()):
        rep.append('  %-24s %s%s%s' % (d['name'], 'ok' if d['flags'] & F_OK else 'partial (%d dropped)' % d.get('unsup', 0),
                                       ', focusable' if d['flags'] & F_FOCUS else '', ', modal' if d['flags'] & F_MODAL else ''))
        full = d['name'] in os.environ.get('SCREEN_WHY', '').split(',')      # SCREEN_WHY=a,b: every reason for these screens
        for k, v in list(d.get('why', {}).items())[:None if full else 6]: rep.append('      - %s: %s' % (k, v))
    return rep

# ---- screen actions built in game code (renpy.run(SetScreenVariable(...)), pycompile.run_actions)
CODE_MODE = [False]
CODE_ACTIONS = {'Jump', 'Call', 'Return', 'SetVariable', 'SetScreenVariable', 'SetLocalVariable', 'SetField', 'ToggleVariable',
                'ToggleScreenVariable', 'ToggleLocalVariable', 'ToggleField', 'Show', 'ShowTransient', 'Hide', 'ToggleScreen',
                'If', 'Play', 'Queue', 'Stop', 'Start', 'ShowMenu', 'MainMenu', 'Quit', 'NullAction', 'Notify', 'With',
                'SelectedIf', 'SensitiveIf', 'Scroll'}
def screen_vars(name):
    """every screen's local of that name (game code does not know which screen is current)"""
    out = []
    for scr, (params, ln) in SCREENS.items():
        if any(re.match(r'default\s+%s\s*=' % re.escape(name), k.text) for k in cv.walk(ln.kids)) or \
                re.search(r'(?:^|[(,\s])%s\s*(?:=|,|\))' % re.escape(name), params or ''):
            out.append(cv.var_id(mangle(scr, name)))
    return out
def code_actions(call):
    """an action expression from game code -> ACT offset (None when nothing runs)"""
    global CUR
    saved = CUR; CUR = dict(saved) if saved else dict(locals={}, defaults=[], ms=set(), nfocus=0)
    CODE_MODE[0] = True
    try:
        lst = []; act_node(call, lst)
        return act_list(lst) or None
    finally:
        CODE_MODE[0] = False; CUR = saved
