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
import ast, os, re, struct

cv = None                      # the convert module
SCREENS = {}                   # name -> (params src, Line)
STYLES = {}                    # name -> {'parent': str|None, 'props': [(name, src)]}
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
         IMAGEMAP=12, HOTSPOT=13, TIMER=14, KEY=15, BAR=16, FOR=17, INPUT=18)
FIELDS = ('type cond kid0 nkids xpos ypos xanchor yanchor xoff yoff w h xmax ymax xmin ymin xfill yfill spacing cols '
          'padx pady text font color hcolor scolor icolor idle hover sidle shover insens bg hbg action sensitive selected '
          'hx hy hw hh timer repeat key bval brange bdelay bold flags').split()
A = dict(NULL=0, JUMP=1, JUMPX=2, CALL=3, RETURN=4, SETVAR=5, TOGGLE=6, SHOW=7, HIDE=8, TOGGLESCREEN=9, IF=10, PLAY=11,
         STOP=12, START=13, SHOWMENU=14, MAINMENU=15, QUIT=16,
         CODE=17)    # CODE pc: game code compiled by pycompile.py (Action subclasses, Function(game_fn))
MENUS = {'save': 1, 'load': 2, 'preferences': 3, 'history': 4}
# PSP buttons (psp ctrl bits) for `key` statements
KEYS = {'K_LEFT': 0x80, 'input_left': 0x80, 'focus_left': 0x80, 'K_RIGHT': 0x20, 'input_right': 0x20, 'focus_right': 0x20,
        'K_UP': 0x10, 'input_up': 0x10, 'focus_up': 0x10, 'K_DOWN': 0x40, 'input_down': 0x40, 'focus_down': 0x40,
        'K_RETURN': 0x4000, 'K_SPACE': 0x4000, 'K_KP_ENTER': 0x4000, 'mouseup_1': 0x4000, 'dismiss': 0x4000, 'input_enter': 0x4000,
        'button_select': 0x4000, 'rollforward': 0, 'K_ESCAPE': 0x2000, 'game_menu': 0x2000, 'mouseup_3': 0x2000,
        'input_cancel': 0x2000, 'hide_windows': 0x1000, 'h': 0x1000, 'rollback': 0x100, 'mousedown_4': 0x100}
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
                     r'focus|activate_sound|hover_sound|repeat|value|range|changed|draggable|mousewheel|scrollbars|'
                     r'child_size|edgescroll|xinitial|yinitial|side_\w+|caret|length|allow|exclude|prefix|suffix|'
                     r'copypaste|mask|area|pos|anchor|align|offset|xysize|maximum|minimum|xycenter|yfit|xfit|'
                     r'thumb\w*|base_bar|left_bar|right_bar|top_bar|bottom_bar|bar_\w+|unscrollable|nearest|'
                     r'emphasize_audio|predict|cache|roll_forward|substitute|slow|slow_cps|slow_abortable|first_indent|'
                     r'rest_indent|line_spacing|line_leading|min_width|adjust_spacing|layer|box_\w+|order_reverse|'
                     r'black_color|vertical|antialias|hinting|mipmap|subpixel|mouse|arguments|properties|outline_scaling|'
                     r'textalign|text_style|button_\w+|insensitive_\w+|selected_\w+|hover_\w+|idle_\w+|xsize|ysize|'
                     r'shaper|ruby_style|altruby_style|underline|strikethrough|frame|parameters)$')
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
            if re.match(r'init\b', t): visit(ln.kids)
    for tr in trees.values(): visit(tr)

def lex(t): return cv.lex(t)
def join(toks):
    """tokens -> source; multi-character operators (==, <=, !=, **, //) were split by the lexer"""
    out = ''; prev = None
    for k, v in toks:
        glue = prev is not None and prev[0] == 'p' and k == 'p' and ((v == '=' and prev[1] in '=<>!+-*/%') or (v == prev[1] and v in '*/'))
        out += v if (glue or not out) else ' ' + v
        prev = (k, v)
    return out

def split_args(toks):
    """tokens -> (positional expression tokens, [(prop, expr source)]). A property name starts a new property at
    bracket depth 0 unless it continues an expression (after an operator or keyword) or the previous property
    has no value yet (`sensitive selected_x == 1`)."""
    pos, props, cur, depth, prev = [], [], None, 0, None
    for tk in toks:
        k, v = tk
        if k == 'p' and v in '([{': depth += 1
        if k == 'p' and v in ')]}': depth -= 1
        starts = (depth == 0 and k == 'w' and PROP_RE.match(v) and v not in EXPR_KW and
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
    if isinstance(n, ast.Call):
        fn = ast.unparse(n.func)
        if fn in ('_', '__', '_p') and n.args: return snode(n.args[0], depth)
        if fn in ('int', 'float', 'absolute') and n.args: return {'int': int, 'float': float, 'absolute': int}[fn](snode(n.args[0], depth))
        if fn == 'renpy.variant' and n.args:
            v = snode(n.args[0], depth); v = v if isinstance(v, (list, tuple)) else [v]
            return any(x in PSP_VARIANTS for x in v)
        raise Unknown(ast.unparse(n))
    if isinstance(n, (ast.Name, ast.Attribute)):
        nm = ast.unparse(n)
        if nm in ('True', 'False', 'None'): return {'True': True, 'False': False, 'None': None}[nm]
        if nm in CUR.get('locals', {}): raise Unknown(nm)
        if nm in cv.G.vars and nm not in cv.G.overrides: raise Unknown(nm)      # a game variable (default / assigned)
        src = cv.G.overrides.get(nm, cv.G.defines.get(nm))
        if src is None: raise Unknown(nm)
        return sval(src, depth + 1) if isinstance(src, str) else src
    raise Unknown(ast.unparse(n))

def try_sval(src, dflt=None):
    try: return sval(src)
    except Unknown: return dflt

# ----------------------------------------------------------------------------------------------- expressions (screen locals mangled)
def mangle(scr, name): return 'scr__%s__%s' % (scr.replace('.', '_'), name)

class Rename(ast.NodeTransformer):
    def visit_Name(self, n):
        loc = CUR.get('locals', {})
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
        # implicit parent: drop the first prefix component (mm_button_text -> button_text)
        parts = name.split('_', 1)
        name = parts[1] if len(parts) > 1 and parts[1] in STYLES or (len(parts) > 1 and parts[1] in
               ('button', 'button_text', 'text', 'frame', 'window', 'vbox', 'hbox', 'label', 'label_text', 'bar', 'image_button')) else None
    return out[::-1]   # base first

def style_props(name):
    props = []
    for s in style_chain(name):
        for k, v in STYLES.get(s, {}).get('props', []):
            if k == 'properties':
                m = re.match(r'gui\.(text|button|button_text|label_text)_properties\(\s*[\'"](\w+)[\'"]', v)
                if m: props += gui_props(m.group(1), m.group(2))
            else: props.append((k, v))
    return props

def gui_props(kind, k):
    out = []
    if kind in ('button_text', 'text', 'label_text'):
        for st, key in (('idle_', 'idle_color'), ('hover_', 'hover_color'), ('selected_', 'selected_color'), ('insensitive_', 'insensitive_color'), ('', 'color')):
            for cand in ('gui.%s_text_%s' % (k, key), 'gui.button_text_%s' % key if kind == 'button_text' else 'gui.text_color' if key == 'color' else ''):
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
             bold=-1, flags=0)
    return n

def img_file(src):
    """displayable expression -> file id (images, solids, Frame()/movies degrade like the script's displayables)"""
    s = src.strip()
    v = try_sval(s)
    if isinstance(v, str): s = repr(v)
    if re.match(r'(Frame|im\.\w+|Transform|At)\(', s):
        m = re.search(r'(?:Frame|im\.\w+|Transform|At)\(\s*([\'"][^\'"]+[\'"]|[\w.]+)', s)
        if m:
            v2 = try_sval(m.group(1)); s = repr(v2) if isinstance(v2, str) else m.group(1)
    f = cv.disp_file(s)
    if f is None: U('image', src); return -1
    return cv.file_id(*f)

def exists_img(path):
    return cv.VFSI.find(path, ('', 'images/')) is not None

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
            if k == 'align': n['xpos'] = n['xanchor'] = pos_val(float(a)); n['ypos'] = n['yanchor'] = pos_val(float(b))
            elif k == 'xycenter': n['xpos'], n['ypos'] = pos_val(a), pos_val(b); n['xanchor'] = n['yanchor'] = pos_val(0.5)
            elif k == 'offset': n['xoff'], n['yoff'] = pos_val(a), pos_val(b)
            elif k == 'xysize': n['w'], n['h'] = pos_val(a), pos_val(b)
            elif k == 'maximum': n['xmax'], n['ymax'] = pos_val(a), pos_val(b)
            elif k == 'minimum': n['xmin'], n['ymin'] = pos_val(a), pos_val(b)
            else: n['x' + k], n['y' + k] = pos_val(a), pos_val(b)
        elif k in ('xoffset', 'yoffset'): n[k[0] + 'off'] = pos_val(sv())
        elif k in ('xsize', 'ysize'): n['w' if k[0] == 'x' else 'h'] = pos_val(sv())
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
            elif k in ('xpadding', 'left_padding'): n['padx'] = pos_val(int(p))
            else: n['pady'] = pos_val(int(p))
        elif k in ('background', 'idle_background', 'hover_background', 'selected_background', 'selected_idle_background'):
            if v.strip() == 'None': n['bg' if 'hover' not in k else 'hbg'] = -1
            else:
                f = img_file(v)
                if k in ('background', 'idle_background'): n['bg'] = f
                elif k == 'hover_background': n['hbg'] = f
        elif k in ('color', 'idle_color', 'text_color', 'text_idle_color'): n['color'] = color(sv())
        elif k in ('hover_color', 'text_hover_color'): n['hcolor'] = color(sv())
        elif k in ('selected_color', 'text_selected_color', 'selected_idle_color', 'text_selected_idle_color'): n['scolor'] = color(sv())
        elif k in ('insensitive_color', 'text_insensitive_color'): n['icolor'] = color(sv())
        elif k in ('size', 'text_size'):
            n['font'] = 1 if int(sv()) * geom()[0] >= 17 else 0
        elif k in ('idle', 'ground'): n['idle'] = img_file(v)
        elif k == 'hover': n['hover'] = img_file(v)
        elif k in ('selected_idle', 'selected_ground'): n['sidle'] = img_file(v)
        elif k == 'selected_hover': n['shover'] = img_file(v)
        elif k == 'insensitive': n['insens'] = img_file(v)
        elif k == 'auto':
            pat = sv()
            for fld, st in (('idle', 'idle'), ('hover', 'hover'), ('sidle', 'selected_idle'), ('shover', 'selected_hover'), ('insens', 'insensitive')):
                if exists_img(pat % st): n[fld] = img_file(repr(pat % st))
            if n['sidle'] < 0 and exists_img(pat % 'selected'): n['sidle'] = img_file(repr(pat % 'selected'))
        elif k in ('action', 'clicked'): n['action'] = actions(v)
        elif k == 'sensitive': n['sensitive'] = expr(v)
        elif k == 'selected': n['selected'] = expr(v)
        elif k == 'cols': n['cols'] = int(sv())
        elif k == 'modal': ctx['flags'] |= F_MODAL if sv() else 0
        elif k in ('repeat', 'value', 'range', 'activate_sound', 'hover_sound', 'alt', 'tooltip', 'hovered', 'unhovered', 'focus_mask', 'keysym', 'id',
                   'variant', 'cache', 'predict', 'mouse', 'text_align', 'textalign', 'outlines', 'font', 'kerning', 'bold',
                   'italic', 'layout', 'justify', 'line_spacing', 'text_outlines', 'text_font', 'antialias', 'mipmap',
                   'subpixel', 'default_focus', 'alternate', 'emphasize_audio', 'xinitial', 'yinitial', 'mousewheel',
                   'draggable', 'scrollbars', 'side_yfill', 'side_xfill', 'arguments', 'properties', 'underline', 'focus',
                   'slow', 'substitute', 'min_width', 'first_indent', 'rest_indent', 'adjust_spacing', 'black_color',
                   'thumb', 'left_bar', 'right_bar', 'base_bar', 'bar_vertical', 'unscrollable', 'thumb_offset',
                   'text_xalign', 'text_yalign', 'frame', 'foreground', 'yfit', 'xfit', 'order_reverse', 'margin',
                   'xmargin', 'ymargin', 'left_margin', 'right_margin', 'top_margin', 'bottom_margin', 'tag', 'zorder',
                   'style_suffix', 'right_padding', 'bottom_padding'):
            pass
        elif k == 'at': U('at transform (ignored)', v)
        elif not quiet: U('property ' + k, v)
    except Unknown: pass
    except (TypeError, ValueError):
        if not quiet: U('property value ' + k, v)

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
                if m.group(2) and m.group(2).strip('() '): U('use with arguments (defaults used)', ln.text)
                if CUR.setdefault('use_depth', 0) > 8: U('use recursion', ln.text); continue
                CUR['use_depth'] += 1
                params, sl = SCREENS[name]
                build_kids(sl.kids, cond, prefix, out, scr)
                CUR['use_depth'] -= 1
            else: U('use unknown screen', ln.text)
            continue
        if kw == 'default':
            m = re.match(r'default\s+(\w+)\s*=\s*(.+)$', ln.text)
            if m:
                CUR['locals'][m.group(1)] = mangle(scr, m.group(1))
                CUR['defaults'].append((m.group(1), m.group(2)))
            continue
        if kw in ('tag', 'modal', 'zorder', 'variant', 'style_prefix', 'layer', 'predict', 'sensitive', 'roll_forward'):
            if kw == 'modal' and try_sval(join(toks[1:])): CUR['flags'] |= F_MODAL
            if kw == 'tag': CUR['tag'] = toks[1][1]
            continue
        if kw == 'for':                        # for x in <list>: the kids once per element (player: T_FOR)
            m = re.match(r'for\s+([A-Za-z_]\w*)\s+in\s+(.+?)\s*:\s*$', ln.text)
            if not m: U('statement for (target)', ln.text); continue
            var, it = m.group(1), m.group(2)
            loc = CUR.setdefault('locals', {}); prev = loc.get(var)
            loc[var] = mangle(scr, 'for_' + var)
            n = new_node('FOR', -1 if cond is None else expr(cond))
            n['text'] = expr('list(%s)' % it)
            n['cols'] = cv.var_id(loc[var])
            n['idle'] = {'VBOX': 1, 'HBOX': 2}.get(CUR.get('parent', 'FIXED'), 0)
            n['spacing'] = CUR.get('parent_spacing') if CUR.get('parent_spacing') is not None else NONE
            kids = []; build_kids(ln.kids, None, prefix, kids, scr); n['kids'] = kids
            if prev is None: loc.pop(var)
            else: loc[var] = prev
            out.append(n); continue
        if kw in ('$', 'python', 'on', 'drag', 'draggroup', 'mousearea', 'transclude', 'nearrect',
                  'dismiss', 'areapicker', 'has', 'layer'):
            if kw != 'has': U('statement ' + kw, ln.text)
            continue
        if kw not in TYPE_OF:
            if PROP_RE.match(kw): continue     # a property line handled by the parent
            U('displayable ' + kw, ln.text); continue
        n = node_of(ln, toks, kw, cond, prefix, scr)
        if n: out.append(n)

def text_expr_ok(P):
    """`text v["name"]` / `text obj.items[0]`: a value expression the VM computes (interpolated at draw time)"""
    try: t = ast.parse(P, mode='eval').body
    except SyntaxError: return False
    if not isinstance(t, (ast.Subscript, ast.Attribute, ast.Call)) or ']' in P and '[' not in P: return False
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
    return re.sub(r'(?<!\[)\[([^\[\]]+)\]', sub, s)

def static_text(s):
    """[name] of a define/config/gui value (not a game variable) substituted at convert time"""
    def sub(m):
        nm = m.group(1)
        if nm in CUR.get('locals', {}) or (nm in cv.G.vars and not nm.startswith(('config.', 'gui.'))): return m.group(0)
        v = try_sval(nm)
        if v is None and nm.startswith('config.'): return ''
        return str(v) if isinstance(v, (str, int, float)) and not isinstance(v, bool) else m.group(0)
    return re.sub(r'(?<!\[)\[([A-Za-z_][\w.]*)(?:![a-z]+)?\]', sub, s)

def node_of(ln, toks, kw, cond, prefix, scr):
    n = new_node(TYPE_OF[kw], -1 if cond is None else expr(cond))
    head = toks[1:]
    if head and head[-1] == ('p', ':'): head = head[:-1]
    pos, props = split_args(head)
    # block properties, `has` box, child displayables
    kid_lines = []; has = None
    kids_in = cond_actions(ln.kids, props)
    for k in kids_in:
        kt = lex(k.text)
        if not kt: continue
        w = kt[0][1].rstrip(':')
        if w == 'has': has = kt[1][1]; continue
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
    base = BASE_STYLE.get(kw)
    if not sname and base: sname = (pref + '_' + base) if pref else base
    if sname:
        for k, v in style_props(sname): apply_prop(n, k, v, CUR, True)
        if kw in ('textbutton', 'label'):
            for k, v in style_props(sname + '_text'):
                if k in ('color', 'idle_color', 'hover_color', 'selected_color', 'insensitive_color', 'size'): apply_prop(n, k, v, CUR, True)
    for k, v in props:
        if k not in ('style', 'style_prefix', 'style_group'): apply_prop(n, k, v, CUR)
    P = join(pos)
    if kw in ('text', 'label') and re.match(r'''^_?\(?\s*[ru]?["']\{(?:color=#[0-9a-fA-F]{6}00|alpha=0(?:\.0*)?)\}''', P):
        return None                       # invisible text (screen-reader hints): nothing to draw
    if kw in ('text', 'label', 'textbutton'):
        try: s = sval(P)
        except Unknown: s = None
        if isinstance(s, str): n['text'] = cv.G.s(cv.text_clean(rename_text(static_text(lead_font(s, n)))))
        elif P.startswith(('"', "'")): n['text'] = cv.G.s(cv.text_clean(rename_text(static_text(lead_font(cv.pystr(P), n)))))
        else: n['text'] = cv.G.s(cv.text_clean(rename_text('[%s]' % P))) if re.fullmatch(r'[\w.]+', P) or text_expr_ok(P) else -1
        if n['text'] < 0: U('text expression', P)
    elif kw == 'input':
        input_node(n, inp, scr)
    elif kw in ('add', 'image'):
        if P: n['idle'] = img_file(P)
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
    elif kw in ('bar', 'vbar', 'hotbar'):
        val = dict(props).get('value') or P
        bar_value(n, val)
    elif kw in ('grid', 'vpgrid'):
        a = [try_sval(x) for x in P.split()] if P else []
        if len(a) >= 1 and isinstance(a[0], int): n['cols'] = a[0]
    elif kw == 'imagebutton' and P:
        n['idle'] = img_file(P)
    if kw in ('textbutton', 'imagebutton', 'button', 'hotspot') and n['action'] == 0 and 'action' in dict(props) \
            and n.get('sensitive', -1) == -1:
        n['sensitive'] = cv.compile_expr('False')     # its actions can't run on the PSP: shown disabled, not dead
    if kw in ('textbutton', 'imagebutton', 'button', 'hotspot'): CUR['nfocus'] += 1
    kids = []
    outer = CUR.get('parent'), CUR.get('parent_spacing')
    CUR['parent'] = TYPE_OF.get(has, 'VBOX') if has else TYPE_OF.get(kw, 'FIXED'); CUR['parent_spacing'] = n['spacing']
    build_kids(kid_lines, None, pref, kids, scr)
    CUR['parent'], CUR['parent_spacing'] = outer
    if has and kids:
        box = new_node(TYPE_OF.get(has, 'VBOX'), -1); box['kids'] = kids
        if has in ('vbox', 'hbox') and pref:
            for k, v in style_props(pref + '_' + has): apply_prop(box, k, v, CUR, True)
        kids = [box]
    n['kids'] = kids
    return n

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

def bar_value(n, val):
    val = re.sub(r'\s*\(\s*', '(', val.strip(), count=1)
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
            n['brange'] = expr(a[1] if len(a) > 1 else '1')
        else: U('bar value ' + fn, val)
        return
    U('bar value', val)

# ----------------------------------------------------------------------------------------------- actions
def actions(src):
    try: tree = Rename().visit(ast.parse(src.strip(), mode='eval')).body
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

def act_node(n, out):
    if isinstance(n, (ast.List, ast.Tuple)):
        for e in n.elts: act_node(e, out)
        return
    if isinstance(n, ast.Constant) and n.value is None: return
    if isinstance(n, ast.Name) and n.id in cv.G.defines:
        try: return act_node(ast.parse(cv.G.defines[n.id], mode='eval').body, out)
        except SyntaxError: pass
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
        if not isinstance(name, str): U(fn + ' expression', src(n)); return
        sid = screen_id(name)
        if fn == 'Hide': out.append((A['HIDE'], sid))
        elif fn == 'ToggleScreen': out.append((A['TOGGLESCREEN'], sid, 0))
        else:
            pairs = bind_args(name, [src(x) for x in a[2:]], {k: src(v) for k, v in kw.items() if k not in ('transition', '_layer', '_zorder', '_tag')})
            off = len(ACT); ACT.append(len(pairs))
            for v_, e_ in pairs: ACT.extend((v_, e_))
            out.append((A['SHOW'], sid, off))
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
    elif fn == 'MainMenu': out.append((A['MAINMENU'],))
    elif fn == 'Quit': out.append((A['QUIT'],))
    elif (fn in cv.G.pyclasses or fn == 'Function' or fn.split('.')[-1] in cv.PY.game_methods()) and cv.PY.action_sub(n) is not None:
        out.append((A['CODE'], cv.PY.LAST_SUB[0]))
    elif fn in ('NullAction', 'Notify', 'With', 'Function', 'OpenURL', 'Help', 'Rollback', 'RollForward', 'Skip',
                'SetMixer', 'Preference', 'Confirm', 'Language', 'FileSave', 'FileLoad', 'FileAction', 'QuickSave',
                'QuickLoad', 'HideInterface', 'Screenshot', 'Scroll', 'SelectedIf', 'SensitiveIf', 'renpy.restart_interaction'):
        if fn not in ('NullAction', 'With', 'SelectedIf', 'SensitiveIf'): U('action ' + fn, src(n))
        if fn in ('SelectedIf', 'SensitiveIf') and a: act_node(a[0], out)
        else: out.append((A['NULL'],))
    else:
        U('action ' + fn, src(n)); out.append((A['NULL'],))

# ----------------------------------------------------------------------------------------------- screens
def screen_id(name):
    if name not in IDS: IDS[name] = len(IDS); compile_screen(name)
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
    for (p, _), a in zip(ps, args):
        out.append((cv.var_id(mangle(name, p)), expr(a, ms=mangle(name, p) in msp)))
    for k, a in kwargs.items():
        if any(p == k for p, _ in ps): out.append((cv.var_id(mangle(name, k)), expr(a, ms=mangle(name, k) in msp)))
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
    DEFS[sid] = CUR          # visible to recursive Show() bindings
    root = new_node('FIXED', -1)
    pref = None
    for k in ln.kids:
        kt = lex(k.text)
        if kt and kt[0][1] == 'style_prefix': pref = try_sval(join(kt[1:]))
    kids = []
    build_kids(ln.kids, None, pref, kids, name)
    root['kids'] = kids; root['xfill'] = root['yfill'] = 1
    dflt = [(cv.var_id(CUR['locals'][p]), expr(v, ms=CUR['locals'][p] in CUR['ms'])) for p, v in CUR['defaults']]
    flags = CUR['flags']
    if CUR['nfocus']: flags |= F_FOCUS
    if any(n_has(root, lambda n: n['type'] in (T['TIMER'], T['KEY']) or (n['type'] in (T['TEXTBUTTON'], T['IMAGEBUTTON'], T['BUTTON'], T['HOTSPOT']) and n['action']))
           for _ in [0]): flags |= F_EXIT
    if CUR['unsup']: flags &= ~F_OK
    DEFS[sid] = dict(name=name, root=root, flags=flags, tag=CUR['tag'], defaults=dflt, ms=CUR['ms'], unsup=CUR['unsup'], why=CUR.get('why', {}))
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
        if 'with' in rest.split(): cv.unsup('screen transition ignored', t)
        args, kwargs = call_args(m.group(2) or '()')
        ol = re.search(r'\bonlayer\s+(\w+)', rest)
        return emit(kw, name, args, kwargs, t, ol.group(1) if ol else None)
    if kw == '$' and re.search(r'renpy\.(call|show|hide)_screen\(', t):
        m = re.match(r'\$\s*(?:([\w.]+)\s*=\s*)?renpy\.(call|show|hide)_screen\((.*)\)\s*$', t.strip())
        if not m: cv.unsup('renpy.*_screen form', t); return False
        a, k = call_args('(%s)' % m.group(3))
        if not a: cv.unsup('renpy.*_screen without name', t); return False
        name = try_sval(a[0])
        if not isinstance(name, str): cv.unsup('renpy.*_screen expression', t); return False
        lay = try_sval(k['_layer']) if '_layer' in k else None
        k = {x: y for x, y in k.items() if not x.startswith('_')}
        ok = emit(m.group(2), name, a[1:], k, t, lay if isinstance(lay, str) else None)
        if m.group(1) and m.group(2) == 'call':
            cv.emit(cv.OP['SET'], cv.var_id(m.group(1)), cv.compile_expr('_return'))
        return ok
    return None

def call_args(src):
    try: c = ast.parse('f' + src, mode='eval').body
    except SyntaxError: return [], {}
    return [ast.unparse(x) for x in c.args], {k.arg: ast.unparse(k.value) for k in c.keywords if k.arg}

def emit(kw, name, args, kwargs, t, layer=None):
    mode = {'show': 0, 'call': 1, 'hide': 2}[kw]
    if mode == 0 and layer and layer != 'screens':     # shown on an image layer: `scene` on that layer removes it
        mode = 3 | (max(-127, min(127, cv.layer_z(layer))) + 128) << 8     # (older players read any mode >= 3 as show)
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
    return bool(d['flags'] & F_OK)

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
        soft = all(k.startswith(('action ', 'ShowMenu ', 'at transform', 'image', 'statement on')) for k in d.get('why', {}))   # dead buttons only
        if (d['flags'] & F_OK or soft) and graphical and starts: mm = sid
        else: cv.unsup('main_menu screen not used (built-in title)', 'supported=%d graphical=%d start=%d' % (bool(d['flags'] & F_OK), graphical, starts))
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
    for n in NODES: w += [n[f] for f in FIELDS]
    w += ACT
    w = [x - (1 << 32) if x >= (1 << 31) else x for x in w]      # colours are unsigned ABGR
    (out / 'screens.bin').write_bytes(b'RSC1' + struct.pack('<%di' % len(w), *w))
    rep = ['screens: %d compiled, %d nodes, main menu: %s' % (len(DEFS), len(NODES), DEFS[mm]['name'] if mm >= 0 else 'built-in')]
    for sid, d in sorted(DEFS.items()):
        rep.append('  %-24s %s%s%s' % (d['name'], 'ok' if d['flags'] & F_OK else 'partial (%d dropped)' % d.get('unsup', 0),
                                       ', focusable' if d['flags'] & F_FOCUS else '', ', modal' if d['flags'] & F_MODAL else ''))
        for k, v in list(d.get('why', {}).items())[:6]: rep.append('      - %s: %s' % (k, v))
    return rep

# ---- screen actions built in game code (renpy.run(SetScreenVariable(...)), pycompile.run_actions)
CODE_MODE = [False]
CODE_ACTIONS = {'Jump', 'Call', 'Return', 'SetVariable', 'SetScreenVariable', 'SetLocalVariable', 'SetField', 'ToggleVariable',
                'ToggleScreenVariable', 'ToggleLocalVariable', 'ToggleField', 'Show', 'ShowTransient', 'Hide', 'ToggleScreen',
                'If', 'Play', 'Queue', 'Stop', 'Start', 'ShowMenu', 'MainMenu', 'Quit', 'NullAction', 'Notify', 'With',
                'SelectedIf', 'SensitiveIf'}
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
