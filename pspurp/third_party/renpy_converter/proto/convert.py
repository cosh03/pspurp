#!/usr/bin/env python3
"""PSPURP Ren'Py subset converter (prototype). MIT.

convert.py <game dir (the folder holding game/ or the game/ folder itself)> <out dir>

Reads a Ren'Py game WITHOUT running any of its code: RPA archives are opened with a restricted
unpickler, .rpyc files are decompiled by unrpyc (third_party/unrpyc, its own restricted unpickler)
and the decompiled text is parsed for a statement subset. Writes:
  script.bin   bytecode + tables (format: see README.md)
  img/*.tex    zlib-compressed 16-bit textures (5650 opaque / 4444 alpha), cropped to their alpha bbox
  aud/*.mp3    music (44.1 kHz stereo 64 kbps, for sceMp3), aud/*.pcm sound/voice (s16le mono 22.05 kHz)
  font.bin     8-bit alpha glyph atlases (dialogue + name font) with metrics
  report.txt   compatibility report
Run with python3 -I.
"""
import sys, os, io, re, ast, zlib, struct, pickle, pathlib, subprocess, collections, shutil, time
from PIL import Image, ImageFont, ImageDraw
import numpy as np

HERE = pathlib.Path(__file__).resolve().parent
UNRPYC = HERE.parent / 'third_party' / 'unrpyc'
SW, SH = 480, 272

# ----------------------------------------------------------------------------------------------- RPA + files
class SafeUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        raise pickle.UnpicklingError(f'blocked {module}.{name}')

def rpa_index(path):
    with open(path, 'rb') as f:
        head = f.readline().decode('latin-1').split()
        if head[0] == 'RPA-3.0':
            off, key = int(head[1], 16), int(head[2], 16)
        elif head[0] == 'RPA-2.0':
            off, key = int(head[1], 16), 0
        else:
            raise ValueError('unknown archive ' + head[0])
        f.seek(off)
        idx = SafeUnpickler(io.BytesIO(zlib.decompress(f.read())), encoding='bytes').load()
    out = {}
    for name, parts in idx.items():
        name = name.decode('utf-8') if isinstance(name, bytes) else name
        p = parts[0]
        o, l = p[0] ^ key, p[1] ^ key
        pre = p[2] if len(p) > 2 else b''
        if isinstance(pre, str): pre = pre.encode('latin-1')
        out[name] = (o, l, pre)
    return out

class VFS:
    """Game files: loose files under game/ + every RPA's contents (archives win, like Ren'Py's loader order)."""
    def __init__(self, gdir):
        self.gdir = gdir; self.files = {}; self.arch = {}
        top = [p.name for p in gdir.iterdir()]
        # Android builds store every path component with an "x-" prefix (assets/x-game/x-images/x-bg.png)
        xpre = bool(top) and all(n.startswith('x-') for n in top)
        for p in sorted(gdir.rglob('*')):
            if p.is_file():
                rel = p.relative_to(gdir).as_posix()
                if xpre: rel = '/'.join(c[2:] if c.startswith('x-') else c for c in rel.split('/'))
                if rel.endswith('.rpa'):
                    for n, e in rpa_index(p).items(): self.arch[n] = (p, e)
                else:
                    self.files[rel] = p
        self.lower = {n.lower(): n for n in list(self.files) + list(self.arch)}
    def names(self): return sorted(set(self.files) | set(self.arch))
    def find(self, name, dirs=('',)):
        for d in dirs:
            n = self.lower.get((d + name).lower().replace('\\', '/'))
            if n: return n
        return None
    def read(self, n):
        if n in self.arch:
            p, (o, l, pre) = self.arch[n]
            with open(p, 'rb') as f:
                f.seek(o); return pre + f.read(l - len(pre))
        return self.files[n].read_bytes()

# ----------------------------------------------------------------------------------------------- report
LOG = collections.Counter(); EXAMPLES = {}
def unsup(kind, text=''):
    LOG[kind] += 1
    EXAMPLES.setdefault(kind, text.strip()[:100])

# ----------------------------------------------------------------------------------------------- lexing
TOK = re.compile(r'''\s*(?:(?P<s>[rRuU]?"""(?:\\.|[^\\])*?"""|[rRuU]?"(?:\\.|[^"\\])*"|[rRuU]?'(?:\\.|[^'\\])*')|(?P<w>[A-Za-z_][\w.]*|-?\d+\.?\d*|-[A-Za-z_]\w*)|(?P<p>[(){}\[\],:=@]|\S))''')
def lex(s):
    out = []; pos = 0
    while pos < len(s):
        m = TOK.match(s, pos)
        if not m or m.end() == pos: break
        pos = m.end()
        if m.group('s') is not None: out.append(('s', m.group('s')))
        elif m.group('w') is not None: out.append(('w', m.group('w')))
        else: out.append(('p', m.group('p')))
        if out[-1] == ('p', '#'): out.pop(); break
    return out

def pystr(tok):
    try: return ast.literal_eval(tok)
    except Exception: return tok.strip('"\'')

class Line:
    __slots__ = ('ind', 'text', 'kids', 'no', 'file')
    def __init__(s, ind, text, no, file): s.ind, s.text, s.kids, s.no, s.file = ind, text, [], no, file

def blocks(text, fname):
    """Indentation tree of logical lines (bracket/triple-quote continuations joined)."""
    root = Line(-1, '', 0, fname); stack = [root]; buf = ''; depth = 0; start = 0; ind = 0
    for no, raw in enumerate(text.split('\n'), 1):
        if not buf:
            if not raw.strip() or raw.strip().startswith('#'): continue
            ind = len(raw) - len(raw.lstrip(' ')); start = no
        buf += (' ' if buf else '') + raw.strip()
        d = 0; q = None; i = 0; t = buf
        while i < len(t):
            c = t[i]
            if q:
                if t.startswith(q, i): i += len(q); q = None; continue
                if c == '\\': i += 2; continue
            elif t.startswith('"""', i) or t.startswith("'''", i): q = t[i:i+3]; i += 3; continue
            elif c in '"\'': q = c
            elif c == '#': break
            elif c in '([{': d += 1
            elif c in ')]}': d -= 1
            i += 1
        if d > 0 or (q and len(q) == 3): continue
        ln = Line(ind, buf, start, fname); buf = ''
        while stack[-1].ind >= ind: stack.pop()
        stack[-1].kids.append(ln); stack.append(ln)
    return root.kids

# ----------------------------------------------------------------------------------------------- game model
class Game:
    def __init__(self):
        self.strings = []; self.sidx = {}
        self.defines = {}           # name -> expression text (define/default, top level)
        self.chars = []; self.charidx = {}   # Character list: dicts
        self.images = {}            # tuple(name words) -> displayable text
        self.layered = {}           # tag -> [(attr or None, group, disp, default)]
        self.transforms = {}        # name -> placement dict
        self.labels = {}            # name -> Line
        self.code = []; self.exprs = []; self.vars = {}; self.var_init = []
        self.files = []; self.fidx = {}      # converted files: dicts
        self.tags = []; self.tagidx = {}
        self.places = []; self.placeidx = {}
        self.fixups = []            # (code index, label name)
        self.label_pc = {}
        self.stmt_total = 0; self.stmt_ok = 0
        self.screen_w, self.screen_h = 1280, 720
        self.name = 'Ren\'Py game'
        self.layer_hints = []; self.layerz = {'master': 0}; self.overrides = {}
    def s(self, text):
        if text not in self.sidx: self.sidx[text] = len(self.strings); self.strings.append(text)
        return self.sidx[text]

G = Game()

def strip_init(line):
    m = re.match(r'init(?:\s+-?\d+)?\s+(define|default|image|transform|layeredimage|python)\b', line)
    return line[line.index(m.group(1)):] if m else line

def collect(lines, in_init=False):
    for ln in lines:
        t = strip_init(ln.text)
        w = t.split(None, 1)[0].rstrip(':') if t.split() else ''
        if w in ('define', 'default'):
            m = re.match(r'(?:define|default)\s+(?:-?\d+\s+)?([\w.]+)\s*(?:\+|\|)?=\s*(.*)$', t)
            if m:
                G.defines[m.group(1)] = m.group(2)
                if w == 'default' or m.group(1).startswith('persistent.'): G.vars.setdefault(m.group(1), m.group(2))
        elif w == 'image':
            m = re.match(r'image\s+([^=:]+?)\s*(=\s*(.*)|:)$', t)
            if m:
                name = tuple(m.group(1).split())
                if m.group(3) is not None: G.images[name] = m.group(3)
                else: G.images[name] = atl_first_disp(ln.kids)
        elif w == 'layeredimage':
            parse_layered(t.split()[1].rstrip(':'), ln.kids)
        elif w == 'transform':
            m = re.match(r'transform\s+([\w.]+)', t)
            if m: G.transforms[m.group(1)] = atl_place(ln.kids, None)
        elif w == 'label':
            m = re.match(r'label\s+([\w.]+)', t)
            if m: G.labels[m.group(1)] = ln
            collect(ln.kids)
        elif w == 'init':
            collect(ln.kids, True)
        elif w == 'python' or t.startswith('init python') or t.startswith('python early'):
            for k in walk(ln.kids):
                m = re.search(r'gui\.init\(\s*(\d+)\s*,\s*(\d+)', k.text)
                if m: G.screen_w, G.screen_h = int(m.group(1)), int(m.group(2))
                m = re.match(r'\$?\s*([A-Za-z_][\w.]*)\s*=\s*(.+)$', k.text)
                if m and not m.group(1).startswith(('config.', 'gui.', 'style.', 'build.')): G.defines.setdefault(m.group(1), m.group(2))
        elif in_init and t.startswith('$'):
            m = re.match(r'\$\s*([A-Za-z_][\w.]*)\s*=\s*(.+)$', t)
            if m: G.defines.setdefault(m.group(1), m.group(2))
        elif w in ('screen', 'style', 'translate', 'testcase', 'init offset', 'python'):
            pass
        elif ln.kids:
            collect(ln.kids, in_init)
        m = re.search(r'renpy\.add_layer\(\s*[\'"](\w+)[\'"]\s*,\s*(above|below)\s*=\s*[\'"](\w+)', t)
        if m: G.layer_hints.append(m.groups())

def walk(lines):
    for l in lines:
        yield l; yield from walk(l.kids)

def atl_first_disp(kids):
    for k in kids:
        tk = lex(k.text)
        if tk and tk[0][0] == 's': return tk[0][1]
    unsup('image ATL block (no displayable)', kids[0].text if kids else '')
    return None

def parse_layered(tag, kids):
    lay = []
    def disp_of(ln, toks):
        for i, tk in enumerate(toks):
            if tk[0] == 's': return tk[1]
        for k in ln.kids:
            kt = lex(k.text)
            if kt and kt[0][0] == 's': return kt[0][1]
        return None
    def attrs(lines, group, auto=False):
        for ln in lines:
            toks = lex(ln.text)
            if not toks: continue
            kw = toks[0][1]
            if kw == 'always':
                d = disp_of(ln, toks[1:]); lay.append((None, -1, d, False))
            elif kw == 'attribute':
                name = toks[1][1].rstrip(':'); default = any(t[1] == 'default' for t in toks[2:])
                d = disp_of(ln, toks[2:])
                if d is None: d = f'{tag}_{group[1]}_{name}' if group else f'{tag}_{name}'
                lay.append((name, group[0] if group else -1, d, default))
            elif kw == 'group':
                gname = toks[1][1].rstrip(':'); gid = len(lay) + 1000
                attrs(ln.kids, (gid, gname), any(t[1] == 'auto' for t in toks))
            elif kw in ('if', 'elif', 'else', 'condition'):
                unsup('layeredimage condition', ln.text)
            elif kw in ('at', 'xalign', 'yalign', 'zoom', 'image_format', 'format_function', 'offset', 'pos', 'xpos', 'ypos'):
                pass
            else:
                unsup('layeredimage: ' + kw, ln.text)
    attrs(kids, None)
    G.layered[tag] = lay

# ----------------------------------------------------------------------------------------------- placement (ATL subset)
BUILTIN_POS = {
    'left': dict(xpos=0.0, xanchor=0.0, ypos=1.0, yanchor=1.0), 'right': dict(xpos=1.0, xanchor=1.0, ypos=1.0, yanchor=1.0),
    'center': dict(xpos=0.5, xanchor=0.5, ypos=1.0, yanchor=1.0), 'default': dict(xpos=0.5, xanchor=0.5, ypos=1.0, yanchor=1.0),
    'truecenter': dict(xpos=0.5, xanchor=0.5, ypos=0.5, yanchor=0.5), 'top': dict(xpos=0.5, xanchor=0.5, ypos=0.0, yanchor=0.0),
    'topleft': dict(xpos=0.0, xanchor=0.0, ypos=0.0, yanchor=0.0), 'topright': dict(xpos=1.0, xanchor=1.0, ypos=0.0, yanchor=0.0),
    'offscreenleft': dict(xpos=0.0, xanchor=1.0, ypos=1.0, yanchor=1.0), 'offscreenright': dict(xpos=1.0, xanchor=0.0, ypos=1.0, yanchor=1.0),
}
def num(v):
    try: return ast.literal_eval(v)
    except Exception: return None

def atl_apply(p, text):
    """Apply one ATL line's simple properties to placement p (final values; interpolations jump to the end)."""
    toks = [t[1] for t in lex(text) if t[0] != 'p' or t[1] in '(),']
    i = 0
    if toks and (toks[0] in ('linear', 'ease', 'easein', 'easeout', 'pause') or toks[0] in BUILTIN_POS or toks[0] in G.transforms):
        if toks[0] in BUILTIN_POS: p.update(BUILTIN_POS[toks[0]]); return True
        if toks[0] in G.transforms: p.update(G.transforms[toks[0]]); return True
        i = 2 if toks[0] != 'pause' else 99
    ok = False
    while i < len(toks):
        k = toks[i]
        def val(j):
            if j < len(toks) and toks[j] == '(':
                vals = []; j += 1
                while j < len(toks) and toks[j] != ')':
                    if toks[j] != ',': vals.append(num(toks[j]))
                    j += 1
                return vals, j + 1
            return num(toks[j]) if j < len(toks) else None, j + 1
        v, j = val(i + 1)
        if k in ('xalign', 'yalign') and isinstance(v, (int, float)):
            a = k[0]; p[a + 'pos'] = float(v); p[a + 'anchor'] = float(v); ok = True
        elif k == 'align' and isinstance(v, list) and len(v) == 2:
            p['xpos'] = p['xanchor'] = float(v[0]); p['ypos'] = p['yanchor'] = float(v[1]); ok = True
        elif k in ('xpos', 'ypos', 'xanchor', 'yanchor', 'xoffset', 'yoffset', 'zoom', 'alpha') and isinstance(v, (int, float)):
            p[k] = v; ok = True
        elif k in ('xcenter', 'ycenter') and isinstance(v, (int, float)):
            p[k[0] + 'pos'] = v; p[k[0] + 'anchor'] = 0.5; ok = True
        elif k in ('pos', 'anchor') and isinstance(v, list) and len(v) == 2:
            p['x' + k], p['y' + k] = v; ok = True
        elif k in ('xzoom', 'yzoom') and isinstance(v, (int, float)):
            if k == 'xzoom': p['xflip'] = v < 0           # mirror (negative xzoom)
            if abs(v) != 1: p['zoom'] = abs(v)
            ok = True
        elif k in ('repeat', 'block', 'parallel', 'on', 'time', 'contains', 'function', 'choice', 'rotate', 'crop', 'size', 'blur', 'matrixcolor'):
            unsup('ATL ' + k, text); return ok
        i = j if j > i + 1 else i + 1
    return ok

def atl_place(kids, base):
    p = dict(base or {})
    for k in walk(kids): atl_apply(p, k.text)
    return p

def place_id(p):
    if p is None: return -1
    q = dict(BUILTIN_POS['default']); q.update(p)
    sc = SW / G.screen_w
    def px(v, full, orig): return int(round(v * full)) if isinstance(v, float) else int(round(v * sc))
    rec = (px(q['xpos'], SW, G.screen_w) + int(round(q.get('xoffset', 0) * sc)),
           int(round(float(q['xanchor']) * 1000)) if isinstance(q['xanchor'], float) else 0,
           px(q['ypos'], SH - 2, G.screen_h) + int(round(q.get('yoffset', 0) * sc)) + 1,
           int(round(float(q['yanchor']) * 1000)) if isinstance(q['yanchor'], float) else 0,
           int(round(q.get('zoom', 1.0) * 1000)) * (-1 if q.get('xflip') else 1), int(round(q.get('alpha', 1.0) * 1000)))
    rec = tuple(max(-32000, min(32000, v)) for v in rec)
    if rec not in G.placeidx: G.placeidx[rec] = len(G.places); G.places.append(rec)
    return G.placeidx[rec]

# ----------------------------------------------------------------------------------------------- images
def image_file_index(vfs):
    for n in vfs.names():
        if n.lower().startswith('images/') and n.lower().rsplit('.', 1)[-1] in ('png', 'jpg', 'jpeg', 'webp', 'bmp'):
            stem = n.rsplit('/', 1)[-1].rsplit('.', 1)[0].lower()
            G.images.setdefault(tuple(stem.split()), repr(n))

def disp_file(disp, depth=0):
    """displayable expression -> ('file', vfs name) | ('solid', rgba) | None"""
    if disp is None or depth > 8: return None
    d = disp.strip()
    if d.startswith(('"', "'")):
        s = pystr(d)
        if s.startswith('#'): return ('solid', hexcolor(s))
        n = VFSI.find(s, ('', 'images/'))
        if n: return ('file', n)
        ref = tuple(s.split())
        if ref in G.images: return disp_file(G.images[ref], depth + 1)
        if ref and ref[0] in G.layered: unsup('image refers to layeredimage', d); return None
        unsup('image file missing', d); return None
    m = re.match(r'(Solid|Color)\(\s*([\'"][^\'"]+[\'"])', d)
    if m: return ('solid', hexcolor(pystr(m.group(2))))
    m = re.match(r'(Image|im\.Image)\(\s*([\'"][^\'"]+[\'"])', d)
    if m: return disp_file(m.group(2), depth + 1)
    try: call = ast.parse(d, mode='eval').body
    except SyntaxError: call = None
    if isinstance(call, ast.Call):
        fname = ast.unparse(call.func)
        if fname == 'ConditionSwitch':      # pick the branch the converter's known values select
            a = call.args
            pairs = [(ast.unparse(a[i]) if not isinstance(a[i], ast.Constant) else a[i].value, a[i + 1]) for i in range(0, len(a) - 1, 2)]
            for cond, disp_node in pairs:
                v = static_eval(cond)
                if v is None: unsup('ConditionSwitch condition unknown (first branch used)', cond); return disp_file(ast.unparse(disp_node), depth + 1)
                if v: return disp_file(ast.unparse(disp_node), depth + 1)
            return disp_file(ast.unparse(pairs[-1][1]), depth + 1) if pairs else None
        if fname in ('At', 'Transform') and call.args:     # transforms (shaders, distortion) dropped: plain child
            if len(call.args) > 1 or call.keywords: unsup('At()/Transform() transform dropped', d)
            return disp_file(ast.unparse(call.args[0]), depth + 1)
        if fname == 'Movie':
            kw = {k.arg: k.value for k in call.keywords}
            if 'play' in kw and isinstance(kw['play'], ast.Constant):
                n = VFSI.find(kw['play'].value, ('', 'images/'))
                side = isinstance(kw.get('side_mask'), ast.Constant) and kw['side_mask'].value
                if n: unsup('Movie shown as a still frame', d); return ('movie', (n, bool(side)))
            unsup('Movie without file', d); return None
    fn = re.match(r'([\w.]+)\(', d)
    unsup('displayable ' + (fn.group(1) if fn else d[:20]), d)
    m = re.search(r'[\'"]([^\'"]+\.(?:png|jpg|jpeg|webp))[\'"]', d)   # degrade: first image file mentioned
    return disp_file(repr(m.group(1)), depth + 1) if m else None

def static_eval(cond):
    """evaluate a condition from --set overrides and default/define literals; None = unknown"""
    if isinstance(cond, bool): return cond
    try: tree = ast.parse(str(cond), mode='eval').body
    except SyntaxError: return None
    def val(n):
        if isinstance(n, ast.Constant): return n.value
        if isinstance(n, (ast.Name, ast.Attribute)):
            nm = ast.unparse(n)
            if nm in ('True', 'False', 'None'): return {'True': True, 'False': False, 'None': None}[nm]
            src = G.overrides.get(nm, G.vars.get(nm) or G.defines.get(nm))
            if src is None: raise KeyError(nm)
            return ast.literal_eval(src) if isinstance(src, str) else src
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            a, b = val(n.left), val(n.comparators[0]); op = type(n.ops[0])
            return {ast.Eq: a == b, ast.NotEq: a != b, ast.Is: a is b, ast.IsNot: a is not b, ast.Lt: a < b, ast.Gt: a > b}[op]
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not): return not val(n.operand)
        if isinstance(n, ast.BoolOp):
            vs = [val(v) for v in n.values]
            return all(vs) if isinstance(n.op, ast.And) else any(vs)
        raise KeyError
    try: return bool(val(tree))
    except Exception: return None

def hexcolor(s):
    s = s.lstrip('#')
    if len(s) in (3, 4): s = ''.join(c * 2 for c in s)
    if len(s) == 6: s += 'ff'
    try: r, g, b, a = (int(s[i:i+2], 16) for i in range(0, 8, 2))
    except ValueError: return 0xffffffff
    return r | g << 8 | b << 16 | a << 24

def file_id(kind, src, chan=None):
    key = (kind, src)
    if key not in G.fidx:
        G.fidx[key] = len(G.files); G.files.append(dict(kind=kind, src=src, id=len(G.files)))
    return G.fidx[key]

def tag_id(tag):
    if tag in G.tagidx: return G.tagidx[tag]
    tid = len(G.tags); G.tagidx[tag] = tid
    ent = []   # (attr sid or -1, group, file id, default)
    if tag in G.layered:
        for (a, grp, d, dflt) in G.layered[tag]:
            f = disp_file(repr(d) if d and not d.startswith(('"', "'")) else d)
            if f is None: continue
            ent.append((G.s(a) if a else -1, grp, file_id(*f), int(dflt)))
    else:
        for name, d in G.images.items():
            if name[0] != tag: continue
            f = disp_file(d)
            if f is None: continue
            ent.append((G.s(' '.join(name[1:])), 0, file_id(*f), 0))
    if not ent: unsup('unknown image tag', tag)
    G.tags.append(dict(name=tag, layered=int(tag in G.layered), ent=ent))
    return tid

BUILTIN_IMAGES = {('black',): "Solid('#000')", ('white',): "Solid('#fff')"}

# ----------------------------------------------------------------------------------------------- expressions
E_INT, E_VAR, E_STR, E_BIN, E_NOT, E_NEG, E_END = 1, 2, 3, 4, 5, 6, 0
BINOPS = {ast.Add: 1, ast.Sub: 2, ast.Mult: 3, ast.Div: 4, ast.FloorDiv: 4, ast.Mod: 5, ast.Eq: 6, ast.NotEq: 7, ast.Lt: 8,
          ast.LtE: 9, ast.Gt: 10, ast.GtE: 11, ast.And: 12, ast.Or: 13, ast.Is: 6, ast.IsNot: 7}

def var_id(name):
    if name not in G.vars: G.vars[name] = None
    return list(G.vars).index(name)

def compile_expr(src):
    try:
        tree = ast.parse(src.strip(), mode='eval').body
        out = []; emit_e(tree, out); out.append(E_END)
    except Exception as e:
        unsup('expression', src); out = [E_INT, 0, E_END]
    i = len(G.exprs); G.exprs.extend(out); return i

def emit_e(n, out):
    if isinstance(n, ast.Constant):
        v = n.value
        if isinstance(v, bool) or isinstance(v, int): out += [E_INT, int(v)]
        elif v is None: out += [E_INT, 0]
        elif isinstance(v, str): out += [E_STR, G.s(v)]
        elif isinstance(v, float): out += [E_INT, int(v)]
        else: raise ValueError
    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ('_', '__', '_p') and len(n.args) == 1:
        emit_e(n.args[0], out)
    elif isinstance(n, ast.Name) and n.id in ('True', 'False', 'None'):
        out += [E_INT, int(n.id == 'True')]
    elif isinstance(n, (ast.Name, ast.Attribute)):
        name = ast.unparse(n)
        if name.startswith(('renpy.', 'config.', '_')): raise ValueError
        out += [E_VAR, var_id(name)]
    elif isinstance(n, ast.BinOp) and type(n.op) in BINOPS:
        emit_e(n.left, out); emit_e(n.right, out); out += [E_BIN, BINOPS[type(n.op)]]
    elif isinstance(n, ast.BoolOp):
        emit_e(n.values[0], out)
        for v in n.values[1:]: emit_e(v, out); out += [E_BIN, BINOPS[type(n.op)]]
    elif isinstance(n, ast.Compare):
        emit_e(n.left, out); prev = n.right = None
        for i, (op, c) in enumerate(zip(n.ops, n.comparators)):
            if type(op) not in BINOPS: raise ValueError
            if i: emit_e(n.comparators[i - 1], out)
            emit_e(c, out); out += [E_BIN, BINOPS[type(op)]]
            if i: out += [E_BIN, 12]
    elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
        emit_e(n.operand, out); out.append(E_NOT)
    elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
        emit_e(n.operand, out); out.append(E_NEG)
    else:
        raise ValueError

def init_value(src):
    try:
        v = ast.literal_eval(src.strip())
        if isinstance(v, (bool, int)): return ('i', int(v))
        if isinstance(v, float): return ('i', int(v))
        if isinstance(v, str): return ('s', G.s(v))
        if v is None: return ('i', 0)
    except Exception: pass
    return None

# ----------------------------------------------------------------------------------------------- characters, transitions, audio
def char_id(name):
    if name in G.charidx: return G.charidx[name]
    src = G.defines.get(name)
    c = dict(name=-1, color=0xffffffff, image=-1, nvl=0)
    if src and re.match(r'(Character|DynamicCharacter|ADVCharacter|NVLCharacter)\(', src.strip()):
        try:
            call = ast.parse(src.strip(), mode='eval').body
            args = [a for a in call.args]
            kw = {k.arg: k.value for k in call.keywords if k.arg}
            if call.args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
                c['name'] = G.s(text_clean(args[0].value))
            elif call.args and isinstance(args[0], ast.Call) and getattr(args[0].func, 'id', '') == '_':
                c['name'] = G.s(text_clean(args[0].args[0].value))
            elif call.args and isinstance(args[0], ast.Name):
                c['name'] = G.s(text_clean('[%s]' % args[0].id))      # DynamicCharacter-style: name from a variable
            elif call.args and not (isinstance(args[0], ast.Constant) and args[0].value is None):
                unsup('Character dynamic name', src)
            if getattr(call.func, 'id', '') == 'DynamicCharacter' and call.args and isinstance(args[0], ast.Constant):
                c['name'] = G.s(text_clean('[%s]' % args[0].value))
            if 'kind' in kw:
                base = ast.unparse(kw['kind'])
                if base in G.defines and base != name: c = dict(G.chars[char_id(base)], **{k: v for k, v in c.items() if v not in (-1, 0xffffffff, 0)})
                if base in ('nvl', 'NVL') or 'nvl' in base: c['nvl'] = 1
            for k, v in kw.items():
                if k in ('color', 'who_color') and isinstance(v, ast.Constant): c['color'] = hexcolor(v.value)
                elif k == 'image' and isinstance(v, ast.Constant): c['image'] = tag_id(v.value)
                elif k in ('what_prefix', 'what_suffix') and isinstance(v, ast.Constant): c[k] = v.value
                elif k == 'what_color' and isinstance(v, ast.Constant): c['what_color'] = hexcolor(v.value)
        except Exception as e:
            unsup('Character parse', src)
    elif name not in ('narrator', 'centered', 'extend', 'nvl_narrator', 'vcentered'):
        unsup('say: unknown character', name)
    if name in ('centered', 'vcentered'): c['centered'] = 1
    cid = len(G.chars); G.chars.append(c); G.charidx[name] = cid
    return cid

TR_NONE, TR_DISSOLVE, TR_FADE, TR_PAUSE = 0, 1, 2, 3
def transition(expr, depth=0):
    e = re.sub(r'\s+', '', expr.strip()) if '(' in expr else expr.strip()
    e = re.sub(r'(?<![\w.])\.(\d)', r'0.\1', e)
    if e in ('None', ''): return (TR_NONE, 0, 0, 0)
    if e == 'dissolve': return (TR_DISSOLVE, 500, 0, 0)
    m = re.match(r'Pause\(([\d.]*)\)$', e)
    if m: return (TR_PAUSE, int(float(m.group(1) or 0) * 1000), 0, 0)
    if e == 'fade': return (TR_FADE, 500, 0, 500)
    if e == 'pixellate': return (TR_DISSOLVE, 1000, 0, 0)
    m = re.match(r'(Dissolve|ImageDissolve|AlphaDissolve|Pixellate)\((.*)\)$', e)
    if m:
        nums = [x for x in (num(a.split('=')[-1]) for a in m.group(2).split(',')) if isinstance(x, (int, float))]
        if m.group(1) != 'Dissolve': unsup('transition ' + m.group(1) + ' as dissolve', e)
        return (TR_DISSOLVE, int(1000 * (nums[0] if nums else 0.5)), 0, 0)
    m = re.match(r'Fade\(([^)]*)\)$', e)
    if m:
        a = [num(x) for x in m.group(1).split(',') if '=' not in x]
        a = [x for x in a if isinstance(x, (int, float))] + [0, 0, 0]
        if 'color' in m.group(1): unsup('Fade color', e)
        return (TR_FADE, int(a[0] * 1000), int(a[1] * 1000), int(a[2] * 1000))
    if e in G.defines and depth < 5: return transition(G.defines[e], depth + 1)
    if re.match(r'(move|ease|wipe|slide|iris|zoom|blinds|squares|push|vpunch|hpunch|Move|Push|Slide|CropMove|MultipleTransition|ComposeTransition)', e):
        unsup('transition approximated by dissolve', e)
        return (TR_NONE, 0, 0, 0) if 'punch' in e else (TR_DISSOLVE, 500, 0, 0)
    unsup('transition unknown', e); return (TR_DISSOLVE, 500, 0, 0)

CHANNELS = {'music': 0, 'sound': 1, 'voice': 2, 'audio': 3}   # any other (registered) channel: 4
def audio_files(expr, chan):
    """play/queue argument -> list of file ids (lists / playlists kept in order)"""
    e = expr.strip()
    if e.startswith('['):
        items = [x.strip() for x in e[1:-1].split(',') if x.strip()]
        return [f for f in (audio_file(x, chan) for x in items) if f >= 0]
    src = G.defines.get(e) or G.defines.get('audio.' + e)
    if src and src.strip().startswith('['): return audio_files(src, chan)
    f = audio_file(e, chan)
    return [f] if f >= 0 else []

def audio_file(expr, chan):
    e = expr.strip()
    if e.startswith(('"', "'")):
        n = VFSI.find(pystr(e), ('', 'audio/', 'music/', 'sound/', 'sfx/'))
    else:
        src = G.defines.get(e) or G.defines.get('audio.' + e)
        if src and src.strip().startswith(('"', "'")): n = VFSI.find(pystr(src), ('', 'audio/'))
        else:
            n = None
            for cand in VFSI.names():
                if cand.lower().startswith('audio/') and cand.rsplit('/', 1)[-1].rsplit('.', 1)[0].lower() == e.lower(): n = cand
    if not n: unsup('audio file missing', expr); return -1
    return file_id('mp3' if chan == 0 else 'voice' if chan == 2 else 'pcm', n)

# ----------------------------------------------------------------------------------------------- text
TAG = re.compile(r'\{(/?)([a-z]+)(=[^}]*)?\}')
def text_clean(s):
    def rep(m):
        t = m.group(2)
        if t in ('p', 'n'): return '\n' if t == 'p' else ''
        if t in ('w', 'nw', 'fast', 'b', 'i', 'u', 's', 'color', 'size', 'font', 'k', 'alpha', 'cps', 'a', 'plain', 'outlinecolor', 'vspace', 'space'):
            if t not in ('w', 'nw', 'b', 'i', 'color', 'size', 'fast'): unsup('text tag {%s}' % t, s)
            return ' ' if t == 'space' else ''
        unsup('text tag {%s}' % t, s); return ''
    s = TAG.sub(rep, s).replace('{{', '{')
    # [var] interpolation -> \x01<var index>\x02, expanded by the player at display time; [[ = literal [
    def interp(m):
        if m.group(0) == '[[': return '['
        name = m.group(1).split('!')[0].split(':')[0]
        if not re.fullmatch(r'[A-Za-z_][\w.]*', name): unsup('text interpolation (complex)', m.group(0)); return m.group(0)
        return '\x01%d\x02' % var_id(name)
    s = re.sub(r'\[\[|\[([^\[\]]+)\]', interp, s).replace('%%', '%')
    return s

# ----------------------------------------------------------------------------------------------- statement compiler
OP = dict(SAY=1, SHOW=2, SCENE=3, HIDE=4, WITH=5, PLAY=6, STOP=7, PAUSE=8, MENU=9, JUMP=10, CALL=11, RETURN=12, JMPF=13, SET=14, QUEUE=15, NOP=16)

def emit(*a): G.code.extend(a)
def target(label):
    G.fixups.append((len(G.code), label)); G.code.append(-1)

KEYWORDS = {'show', 'scene', 'hide', 'with', 'play', 'queue', 'stop', 'pause', 'menu', 'jump', 'call', 'return', 'if', 'elif', 'else',
            'while', '$', 'python', 'window', 'nvl', 'pass', 'voice', 'label', 'define', 'default', 'image', 'transform', 'init',
            'camera', 'layeredimage', 'screen', 'style', 'translate', 'show screen', 'call screen'}

def layer_z(name):
    """draw order of a layer relative to master (0): config.layers / renpy.add_layer when the game states it,
    a --layers option, else by name (front/fore/top/over/inyourface above master, the rest below)."""
    if name in G.layerz: return G.layerz[name]
    cl = G.overrides.get('config.layers') or G.defines.get('config.layers')
    if cl:
        try:
            lst = ast.literal_eval(cl) if isinstance(cl, str) else cl
            if name in lst and 'master' in lst:
                G.layerz[name] = lst.index(name) - lst.index('master'); return G.layerz[name]
        except Exception: pass
    for n, rel, other in G.layer_hints:
        if n == name and other == 'master':
            G.layerz[name] = 1 if rel == 'above' else -1; return G.layerz[name]
    above = re.search(r'front|fore|top|over|inyourface|screens|transient', name)
    below = sum(1 for v in G.layerz.values() if v < 0)
    G.layerz[name] = 10 + len(G.layerz) if above else -(10 + len(G.layerz))
    unsup('layer order guessed (use --layers)', '%s -> %s' % (name, 'above master' if above else 'below master'))
    return G.layerz[name]

TRANSFORM_CALLS = ('Position', 'Transform', 'At')
def call_place(src):
    """Position(...) / Transform(...) keyword arguments -> placement properties"""
    try: call = ast.parse(src, mode='eval').body
    except SyntaxError: return None
    out = {}
    for k in call.keywords:
        try: v = ast.literal_eval(k.value)
        except Exception: continue
        if k.arg in ('xpos', 'ypos', 'xanchor', 'yanchor', 'xoffset', 'yoffset', 'zoom', 'alpha'): out[k.arg] = v
        elif k.arg in ('xalign', 'yalign'): out[k.arg[0] + 'pos'] = out[k.arg[0] + 'anchor'] = float(v)
        elif k.arg in ('align', 'pos', 'anchor') and isinstance(v, tuple):
            if k.arg == 'align': out['xpos'] = out['xanchor'] = float(v[0]); out['ypos'] = out['yanchor'] = float(v[1])
            else: out['x' + k.arg], out['y' + k.arg] = v
        elif k.arg in ('xzoom', 'yzoom'):
            if k.arg == 'xzoom': out['xflip'] = v < 0
            if abs(v) != 1: out['zoom'] = abs(v)
    return out

def parse_show(toks):
    """tokens after show/scene -> (tag, attrs, placement-or-None, with-expr, extra)"""
    words = []; i = 0; at = None; wexpr = None; special = False; layer = 'master'
    while i < len(toks) and toks[i][1] not in ('at', 'as', 'behind', 'onlayer', 'zorder', 'with', ':'):
        if toks[i][0] == 's' or toks[i][1] in ('expression', 'image', 'screen'): special = True
        words.append(toks[i][1]); i += 1
    while i < len(toks):
        k = toks[i][1]; i += 1
        if k == 'at':
            at = {}
            while i < len(toks) and toks[i][1] not in ('as', 'behind', 'onlayer', 'zorder', 'with', ':'):
                nm = toks[i][1]
                if nm == ',': i += 1; continue
                if nm in BUILTIN_POS: at.update(BUILTIN_POS[nm])
                elif nm in G.transforms: at.update(G.transforms[nm])
                elif i + 1 < len(toks) and toks[i + 1][1] == '(':
                    j = i; depth = 0
                    while i < len(toks):
                        if toks[i][1] == '(': depth += 1
                        if toks[i][1] == ')':
                            depth -= 1
                            if depth == 0: break
                        i += 1
                    srcc = ' '.join(t[1] for t in toks[j:i + 1])
                    pl = call_place(srcc) if nm in TRANSFORM_CALLS else None
                    if pl is not None: at.update(pl)
                    else: unsup('transform call', nm)
                else: unsup('transform unknown', nm)
                i += 1
        elif k == 'with':
            wexpr = ' '.join(t[1] for t in toks[i:]); break
        elif k == 'onlayer':
            layer = toks[i][1]; i += 1
        elif k in ('as', 'behind', 'zorder'):
            if k != 'behind': unsup('show ' + k, ' '.join(t[1] for t in toks))
            i += 1
            while i < len(toks) and toks[i][1] == ',': i += 2
    return words, at, wexpr, special, layer_z(layer)

def compile_block(lines, ctx):
    i = 0
    while i < len(lines):
        ln = lines[i]; i += 1
        t = ln.text; toks = lex(t)
        if not toks: continue
        kw = toks[0][1]
        G.stmt_total += 1; ok = True
        if kw == 'label':
            name = re.match(r'label\s+([\w.]+)', t).group(1)
            if name.startswith('.'): name = ctx['global'] + name
            else: ctx['global'] = name
            G.label_pc[name] = len(G.code)
            compile_block(ln.kids, ctx)
        elif kw in ('show', 'scene'):
            if len(toks) > 1 and toks[1][1] in ('screen', 'layer'):
                unsup(kw + ' ' + toks[1][1], t); ok = False
            else:
                words, at, wexpr, special, lz = parse_show(toks[1:])
                if ln.kids and t.rstrip().endswith(':'):
                    at = atl_place(ln.kids, at or {}); unsup('show ATL block (final values only)', t)
                if kw == 'scene': emit(OP['SCENE'], lz)
                if special: unsup(kw + ' expression/string image', t); ok = False
                elif words:
                    tid = tag_id(words[0])
                    emit(OP['SHOW'], tid, place_id(at), lz, len(words) - 1, *[G.s(w) for w in words[1:]])
                if wexpr: emit_with(wexpr)
        elif kw == 'hide':
            words, at, wexpr, special, lz = parse_show(toks[1:])
            if words and words[0] != 'screen': emit(OP['HIDE'], tag_id(words[0]), lz)
            else: unsup('hide screen', t); ok = False
            if wexpr: emit_with(wexpr)
        elif kw == 'with':
            emit_with(t[4:].strip())
        elif kw in ('play', 'queue'):
            ch = CHANNELS.get(toks[1][1], 4)
            if ch is None: ok = False
            else:
                m = re.match(r'(?:play|queue)\s+\w+\s+(\[.*?\]|"[^"]*"|\'[^\']*\'|[\w.]+)(.*)$', t)
                fids = audio_files(m.group(1), ch) if m else []
                rest = m.group(2) if m else ''
                fi = re.search(r'fadein\s+([\d.]+)', rest); fo = re.search(r'fadeout\s+([\d.]+)', rest)
                loop = 0 if 'noloop' in rest else (1 if ch == 0 or ' loop' in rest else 0)
                if 'volume' in rest: unsup('play volume', t)
                if kw == 'queue' and ch == 0 and ' loop' not in rest and 'noloop' not in rest: loop = 1
                emit(OP['PLAY' if kw == 'play' else 'QUEUE'], ch, int(float(fi.group(1)) * 1000) if fi else 0,
                     int(float(fo.group(1)) * 1000) if fo else 0, loop, len(fids), *fids)
                ok = bool(fids)
        elif kw == 'voice':
            if len(toks) > 1 and toks[1][1] == 'sustain': emit(OP['NOP'])
            else:
                fids = audio_files(t.split(None, 1)[1], 2)
                emit(OP['PLAY'], 2, 0, 0, 0, len(fids), *fids)
        elif kw == 'stop':
            ch = CHANNELS.get(toks[1][1], 4); fo = re.search(r'fadeout\s+([\d.]+)', t)
            emit(OP['STOP'], ch, int(float(fo.group(1)) * 1000) if fo else 0)
        elif kw == 'pause':
            v = num(toks[1][1]) if len(toks) > 1 else None
            emit(OP['PAUSE'], int(v * 1000) if isinstance(v, (int, float)) else -1)
        elif kw == 'jump':
            if toks[1][1] == 'expression': unsup('jump expression', t); ok = False
            else:
                n = toks[1][1]; emit(OP['JUMP']); target(ctx['global'] + n if n.startswith('.') else n)
        elif kw == 'call':
            if toks[1][1] in ('expression', 'screen'): unsup('call ' + toks[1][1], t); ok = False
            else:
                n = toks[1][1]; emit(OP['CALL']); target(ctx['global'] + n if n.startswith('.') else n)
                if len(toks) > 2 and toks[2][1] == '(': unsup('call with arguments', t)
        elif kw == 'return':
            emit(OP['RETURN'])
        elif kw == 'if':
            ends = []
            cond = t[2:].rstrip(':').strip(); kids = ln.kids
            while True:
                emit(OP['JMPF'], compile_expr(cond)); fix = len(G.code); emit(-1)
                compile_block(kids, ctx)
                emit(OP['JUMP']); ends.append(len(G.code)); emit(-1)
                G.code[fix] = len(G.code)
                if i < len(lines) and lines[i].text.startswith('elif'):
                    cond = lines[i].text[4:].rstrip(':').strip(); kids = lines[i].kids; i += 1; G.stmt_total += 1; G.stmt_ok += 1
                elif i < len(lines) and lines[i].text.startswith('else'):
                    compile_block(lines[i].kids, ctx); i += 1; G.stmt_total += 1; G.stmt_ok += 1; break
                else: break
            for e in ends: G.code[e] = len(G.code)
        elif kw == 'while':
            top = len(G.code); emit(OP['JMPF'], compile_expr(t[5:].rstrip(':'))); fix = len(G.code); emit(-1)
            compile_block(ln.kids, ctx); emit(OP['JUMP'], top); G.code[fix] = len(G.code)
        elif kw == 'menu':
            compile_menu(ln, ctx)
        elif kw == '$':
            ok = compile_python(t[1:].strip())
        elif kw == 'python':
            for k in walk(ln.kids):
                if not compile_python(k.text, quiet=True): unsup('python block line', k.text)
        elif kw in ('window', 'nvl', 'pass'):
            if kw == 'nvl' and len(toks) > 1 and toks[1][1] in ('show', 'hide') and len(toks) > 2: emit_with(' '.join(x[1] for x in toks[2:]))
        elif kw in ('define', 'default', 'image', 'transform', 'init', 'layeredimage', 'screen', 'style', 'translate'):
            G.stmt_total -= 1; ok = False
        elif toks[0][0] == 's' or (toks[0][0] == 'w' and any(x[0] == 's' for x in toks)):
            ok = compile_say(toks, t)
        else:
            unsup('statement ' + kw, t); ok = False
        if ok: G.stmt_ok += 1

def emit_with(expr):
    tr = transition(expr)
    emit(OP['WITH'], *tr)

LAST_SAY = {}
def compile_say(toks, t):
    who = None; attrs = []; i = 0
    if toks[0][0] == 's' and len(toks) > 1 and toks[1][0] == 's':
        who = ('lit', pystr(toks[0][1])); i = 1
    elif toks[0][0] == 'w':
        who = ('char', toks[0][1]); i = 1
        while i < len(toks) and toks[i][0] == 'w' and toks[i][1] not in ('with',): attrs.append(toks[i][1]); i += 1
    if i >= len(toks) or toks[i][0] != 's': unsup('say form', t); return False
    what = pystr(toks[i][1]); rest = toks[i + 1:]
    if rest and rest[0][1] == '(':
        rest = []; unsup('say arguments', t)
    if who and who[0] == 'char' and who[1] == 'extend':
        if not LAST_SAY: unsup('extend without say', t); return False
        cid, prev = LAST_SAY['c'], LAST_SAY['w']
        what = prev + text_clean(what)
    else:
        if who is None: cid = -1
        elif who[0] == 'lit':
            cid = len(G.chars); G.chars.append(dict(name=G.s(text_clean(who[1])), color=0xffffffff, image=-1, nvl=0))
        else: cid = char_id(who[1])
        c = G.chars[cid] if cid >= 0 else {}
        what = text_clean(c.get('what_prefix', '') + what + c.get('what_suffix', ''))
    LAST_SAY.update(c=cid, w=what)
    emit(OP['SAY'], cid, G.s(what), len(attrs), *[G.s(a) for a in attrs])
    if rest and rest[0][1] == 'with': emit_with(' '.join(x[1] for x in rest[1:]))
    return True

def compile_menu(ln, ctx):
    items = []; cap = None
    for k in ln.kids:
        toks = lex(k.text)
        if not toks: continue
        if k.text.rstrip().endswith(':') and k.kids and toks[0][0] == 's':
            m = re.match(r'(".*?(?<!\\)"|\'.*?(?<!\\)\')\s*(?:if\s+(.*))?:$', k.text.strip())
            text = pystr(m.group(1)) if m else pystr(toks[0][1])
            cond = compile_expr(m.group(2)) if m and m.group(2) else -1
            items.append((text_clean(text), cond, k))
        elif toks[0][1] == 'set':
            unsup('menu set', k.text)
        elif toks[0][0] in ('s', 'w') and any(x[0] == 's' for x in toks):
            cap = toks
        else:
            unsup('menu line', k.text)
    if cap:
        before = len(G.code); compile_say(cap, ''); say = G.code[before:]; del G.code[before:]
        cid, sid = say[1], say[2]
    else: cid, sid = -1, -1
    emit(OP['MENU'], cid, sid, len(items)); slots = []
    for text, cond, k in items:
        emit(G.s(text), cond); slots.append(len(G.code)); emit(-1)
    ends = []
    for (text, cond, k), sl in zip(items, slots):
        G.code[sl] = len(G.code); compile_block(k.kids, ctx)
        emit(OP['JUMP']); ends.append(len(G.code)); emit(-1)
    for e in ends: G.code[e] = len(G.code)

NOOP_CALLS = {'renpy.notify', 'achievement.grant', 'achievement.sync', 'achievement.progress', 'achievement.register',
              'renpy.save_persistent', 'renpy.block_rollback', 'renpy.fix_rollback', 'renpy.checkpoint', 'renpy.choice_for_skipping',
              'renpy.vibrate', 'renpy.music.set_volume', 'renpy.free_memory', 'renpy.force_autosave', 'renpy.retain_after_load'}
def compile_python(src, quiet=False):
    src = src.strip()
    if not src or src.startswith('#'): return True
    try: tree = ast.parse(src)
    except SyntaxError:
        unsup('python syntax', src); return False
    ok = True
    for st in tree.body:
        if isinstance(st, (ast.Assign, ast.AugAssign)) and isinstance(st.targets[0] if isinstance(st, ast.Assign) else st.target, (ast.Name, ast.Attribute)):
            tgt = ast.unparse(st.targets[0] if isinstance(st, ast.Assign) else st.target)
            if tgt.startswith(('config.', 'renpy.', '_', 'gui.', 'style.', 'preferences.')):
                if not quiet: unsup('python assignment to ' + tgt.split('.')[0], src)
                ok = False; continue
            try:
                val = st.value if isinstance(st, ast.Assign) else ast.BinOp(st.target, st.op, st.value)
                out = []; emit_e(val, out); out.append(E_END)
                e = len(G.exprs); G.exprs.extend(out); emit(OP['SET'], var_id(tgt), e)
            except Exception:
                if not quiet: unsup('python expression', src)
                ok = False
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and ast.unparse(st.value.func) == 'renpy.pause':
            a = st.value.args
            v = a[0].value if a and isinstance(a[0], ast.Constant) else None
            emit(OP['PAUSE'], int(v * 1000) if isinstance(v, (int, float)) else -1)
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and ast.unparse(st.value.func).split('(')[0] in NOOP_CALLS:
            pass        # UI / platform side effects with no PSP meaning
        else:
            fn = ast.unparse(st.value.func) if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) else type(st).__name__
            if not quiet: unsup('python ' + fn, src)
            ok = False
    return ok

# ----------------------------------------------------------------------------------------------- assets
def bayer():
    m = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]], np.float32)
    return (m + 0.5) / 16 - 0.5

def quant(ch, bits, dith):
    lv = (1 << bits) - 1
    return np.clip(np.floor(ch / 255 * lv + 0.5 + dith), 0, lv).astype(np.uint16)

TILE = int(os.environ.get('TILE', 512))
LONG_SOUND_S = int(os.environ.get('LONG_SOUND_S', 30))
def write_tex(img, path, extra_scale):
    """img: RGBA PIL at full logical size. -> cropped 16-bit texture file"""
    ow, oh = img.size
    a = np.asarray(img)
    alpha = a[:, :, 3]
    has_alpha = (alpha < 250).any()
    ox = oy = 0
    if has_alpha:
        ys, xs = np.nonzero(alpha > 0)
        if len(xs) == 0: xs = ys = np.array([0])
        ox, oy = int(xs.min()), int(ys.min())
        a = a[oy:ys.max() + 1, ox:xs.max() + 1]
    h, w = a.shape[:2]
    d = np.tile(bayer(), (h // 4 + 1, w // 4 + 1))[:h, :w]
    if has_alpha:
        r, g, b, al = (quant(a[:, :, i].astype(np.float32), 4, d) for i in range(4))
        px = r | g << 4 | b << 8 | al << 12; fmt = 1
    else:
        r, b = quant(a[:, :, 0].astype(np.float32), 5, d), quant(a[:, :, 2].astype(np.float32), 5, d)
        g = quant(a[:, :, 1].astype(np.float32), 6, d)
        px = r | g << 5 | b << 11; fmt = 0
    # tiles of at most TILE x TILE (GE texture limit 512); each tile its own zlib block
    tiles = []
    for ty in range(0, h, TILE):
        for tx in range(0, w, TILE):
            tw, th = min(TILE, w - tx), min(TILE, h - ty)
            stride = (tw + 7) & ~7
            buf = np.zeros((th, stride), np.uint16); buf[:, :tw] = px[ty:ty + th, tx:tx + tw]
            tiles.append((tx, ty, tw, th, stride, zlib.compress(buf.astype('<u2').tobytes(), 9)))
    hdr = struct.pack('<4sHHHhhHHIH', b'RTX2', fmt, w, h, ox, oy, ow, oh, int(extra_scale * 1000), len(tiles))
    for tx, ty, tw, th, stride, z in tiles: hdr += struct.pack('<HHHHHI', tx, ty, tw, th, stride, len(z))
    path.write_bytes(hdr + b''.join(t[5] for t in tiles))
    return dict(fmt=fmt, w=w, h=h, ox=ox, oy=oy, ow=ow, oh=oh, tiles=len(tiles))

def convert_assets(out):
    (out / 'img').mkdir(parents=True, exist_ok=True); (out / 'aud').mkdir(exist_ok=True)
    sc = SW / G.screen_w; bench_done = False; audio_jobs = []
    stats = collections.Counter()
    for f in G.files:
        if f['kind'] == 'solid':
            f.update(w=0, h=0, ox=0, oy=0, ow=SW, oh=SH - 2, path=''); continue
        if f['kind'] == 'movie':      # still frame (side_mask: left half colour, right half alpha)
            mv, side = f['src']
            tmp = out / 'img' / ('mov%04d' % f['id']); tmp.write_bytes(VFSI.read(mv)); data = b''
            frame = None
            for ss in ('1.0', '0'):
                r = subprocess.run(['ffmpeg', '-v', 'error', '-ss', ss, '-i', str(tmp), '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'png', '-'],
                                   capture_output=True, stdin=subprocess.DEVNULL)
                if r.returncode == 0 and r.stdout: frame = r.stdout; break
            tmp.unlink()
            if not frame: unsup('movie frame extraction failed', mv); f['kind'] = 'solid'; f['src'] = 0; f.update(w=0, h=0, ox=0, oy=0, ow=SW, oh=SH - 2, path=''); continue
            im = Image.open(io.BytesIO(frame)).convert('RGB')
            if side:
                w2 = im.width // 2
                im2 = im.crop((0, 0, w2, im.height)).convert('RGBA'); im2.putalpha(im.crop((w2, 0, w2 * 2, im.height)).convert('L')); im = im2
            f['kind'] = 'file'; stats['movies'] += 1
        elif f['kind'] in ('mp3', 'pcm', 'voice'):
            audio_jobs.append(f); continue
        else:
            data = VFSI.read(f['src']); im = None
        if f['kind'] == 'file':
            t0 = time.time()
            if im is None: im = Image.open(io.BytesIO(data)); im.load()
            im = im.convert('RGBA')
            nw, nh = max(1, round(im.width * sc)), max(1, round(im.height * sc))
            extra = 1.0
            if max(nw, nh) > 2048:      # tiled above 512; beyond 2048 px store smaller and draw scaled up
                extra = max(nw, nh) / 2048; nw, nh = round(nw / extra), round(nh / extra)
            im = im.resize((nw, nh), Image.LANCZOS)
            name = 'img/%04d.tex' % f['id']
            f.update(write_tex(im, out / name, extra)); f['path'] = name
            f['ow'], f['oh'] = int(round(f['ow'] * extra)), int(round(f['oh'] * extra))
            f['ox'], f['oy'] = int(round(f['ox'] * extra)), int(round(f['oy'] * extra))
            stats['tiled'] += f['tiles'] > 1
            stats['img_in'] += len(data); stats['img_out'] += (out / name).stat().st_size
            if not bench_done and f['fmt'] == 0 and f['w'] >= 400:   # PNG copy of one background for the load benchmark
                im.convert('RGB').save(out / 'img/bench.png'); (out / 'img/bench.txt').write_text(name); bench_done = True
    def conv_audio(f):
        data = VFSI.read(f['src'])
        tmp = out / 'aud' / ('src%04d' % f['id'])
        tmp.write_bytes(data)
        if f['kind'] == 'voice':
            name = 'aud/%04d.mp3' % f['id']
            cmd = ['ffmpeg', '-v', 'error', '-y', '-i', str(tmp), '-vn', '-map_metadata', '-1', '-ar', '44100', '-ac', '1', '-b:a', '48k', '-id3v2_version', '0', str(out / name)]
        elif f['kind'] == 'mp3':
            name = 'aud/%04d.mp3' % f['id']
            cmd = ['ffmpeg', '-v', 'error', '-y', '-i', str(tmp), '-vn', '-map_metadata', '-1', '-ar', '44100', '-ac', '2', '-b:a', '64k', '-id3v2_version', '0', str(out / name)]
        else:
            name = 'aud/%04d.pcm' % f['id']
            cmd = ['ffmpeg', '-v', 'error', '-y', '-i', str(tmp), '-vn', '-ar', '22050', '-ac', '1', '-f', 's16le', str(out / name)]
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        f['fmt'] = 0
        if f['kind'] == 'pcm' and (out / name).stat().st_size > 22050 * 2 * 15:   # long sound (ambience loops): 11 kHz
            cmd[cmd.index('22050')] = '11025'; subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL); f['fmt'] = 1
            x = np.fromfile(out / name, '<i2').astype(np.float32)
            N, F = 11025 * LONG_SOUND_S, 11025
            if len(x) > N + F:        # RAM: keep LONG_SOUND_S seconds; the cut is cross-faded so it still loops cleanly
                y = x[:N].copy(); r = np.linspace(0, 1, F, dtype=np.float32)
                y[:F] = y[:F] * r + x[N:N + F] * (1 - r)
                y.clip(-32768, 32767).astype('<i2').tofile(out / name); f['cut'] = 1
        tmp.unlink()
        f.update(path=name, w=0, h=0, ox=0, oy=0, ow=0, oh=0)
        return len(data), (out / name).stat().st_size
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(int(os.environ.get('JOBS', 4))) as ex:
        for a_in, a_out in ex.map(conv_audio, audio_jobs):
            stats['aud_in'] += a_in; stats['aud_out'] += a_out
    stats['sounds_cut'] = sum(1 for f in audio_jobs if f.get('cut'))
    return stats

def font_glyphs(chars, ttf, size):
    fb = next((p for p in (HERE / 'DejaVuSans.ttf', pathlib.Path('/usr/share/fonts/TTF/DejaVuSans.ttf')) if p.exists()), None)
    try: font = ImageFont.truetype(io.BytesIO(ttf), size) if ttf else ImageFont.truetype(str(fb), size)
    except Exception: font = ImageFont.truetype(str(fb), size)
    asc, desc = font.getmetrics()
    gl = []
    for ch in chars:
        bb = font.getbbox(ch)
        w, h = max(0, bb[2] - bb[0]), max(0, bb[3] - bb[1])
        im = Image.new('L', (w + 2, h + 2), 0)
        if w and h: ImageDraw.Draw(im).text((1 - bb[0], 1 - bb[1]), ch, font=font, fill=255)
        gl.append((ord(ch), im, bb[0] - 1, bb[1] - 1, int(round(font.getlength(ch)))))
    return gl, asc, desc

def build_font(out, text_ttf, name_ttf, size, name_size):
    chars = sorted({c for s in G.strings for c in s if ord(c) >= 32} | {chr(c) for c in range(32, 127)} | set('…’‘“”—–'))
    chars = chars[:1500]
    blob = b''; atl_rows = []
    sets = [font_glyphs(chars, text_ttf, size), font_glyphs(chars, name_ttf, name_size)]
    W = 512; x = y = rowh = 0; placed = []
    for gl, asc, desc in sets:
        pl = []
        for cp, im, xo, yo, adv in gl:
            if x + im.width > W: x = 0; y += rowh; rowh = 0
            pl.append((cp, x, y, im.width, im.height, xo, yo, adv, im)); x += im.width; rowh = max(rowh, im.height)
        placed.append((pl, asc, desc))
    H = 1
    while H < y + rowh: H *= 2
    atlas = Image.new('L', (W, H), 0)
    for pl, _, _ in placed:
        for p in pl: atlas.paste(p[8], (p[1], p[2]))
    data = struct.pack('<4sHHH', b'RFN1', W, H, len(placed))
    for (pl, asc, desc), sz in zip(placed, (size, name_size)):
        data += struct.pack('<HHHH', sz, asc + desc + 2, asc, len(pl))
        for cp, x, y, w, h, xo, yo, adv, im in pl: data += struct.pack('<IHHBBbbB', cp, x, y, w, h, xo, yo, adv)
    z = zlib.compress(atlas.tobytes(), 9)
    (out / 'font.bin').write_bytes(data + struct.pack('<I', len(z)) + z)
    atlas.save(out / 'font_atlas.png')
    return len(chars)

# ----------------------------------------------------------------------------------------------- main
def decompile_all(vfs, work):
    import unrpyc
    srcs = {}
    for n in vfs.names():
        low = n.lower()
        if low.startswith(('tl/', 'renpy/', 'cache/')) or '/tl/' in low: continue
        if low.endswith('.rpyc'):
            p = work / n; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(vfs.read(n))
            ctx = unrpyc.Context()
            try:
                unrpyc.decompile_rpyc(p, ctx, overwrite=True)
                srcs[n[:-1]] = p.with_suffix('.rpy').read_text('utf-8')
            except Exception as e:
                unsup('unrpyc failed', f'{n}: {e}')
    for n in vfs.names():       # .rpy only where no .rpyc was shipped
        if n.lower().endswith('.rpy') and n not in srcs and not n.lower().startswith(('tl/', 'renpy/')):
            srcs[n] = vfs.read(n).decode('utf-8-sig', 'replace')
    return srcs

def main():
    global VFSI
    args = sys.argv[1:]
    while '--set' in args:          # --set name=value: game variable / persistent / config value the converter assumes
        i = args.index('--set'); k, v = args[i + 1].split('=', 1); G.overrides[k] = v; del args[i:i + 2]
    while '--layers' in args:       # --layers a,b,master,c: layer order when the game builds config.layers in code
        i = args.index('--layers'); G.overrides['config.layers'] = args[i + 1].split(','); del args[i:i + 2]
    src, out = pathlib.Path(args[0]).resolve(), pathlib.Path(args[1]).resolve()
    gdir = src / 'game' if (src / 'game').is_dir() else src
    sys.path.insert(0, str(UNRPYC))
    t0 = time.time()
    if out.exists(): shutil.rmtree(out)
    out.mkdir(parents=True)
    VFSI = vfs = VFS(gdir)
    srcs = decompile_all(vfs, out / 'work')
    trees = {n: blocks(t, n) for n, t in sorted(srcs.items())}
    for n, tr in trees.items(): collect(tr)
    for k, v in BUILTIN_IMAGES.items(): G.images.setdefault(k, v)
    image_file_index(vfs)
    nm = G.defines.get('config.name', '')
    m = re.search(r'[\'"](.+)[\'"]', nm)
    if m: G.name = pystr(m.group(0))
    G.s(G.name)
    # code: every file's labels in file order, file end = return (Ren'Py falls through within a file)
    ctx = {'global': ''}
    for n, tr in trees.items():
        if not any(l.text.startswith('label') for l in tr): continue
        # control falls through from a label's block to the statements after it in the file (Ren'Py runs them in
        # file order), so every top-level statement from the first label on is compiled; init-time ones are skipped
        first = next(i for i, l in enumerate(tr) if l.text.startswith('label'))
        compile_block([l for l in tr[first:] if not re.match(r'(init|screen|style|translate|testcase)\b', l.text)], ctx)
        emit(OP['RETURN'])
    for pos, lab in G.fixups:
        if lab in G.label_pc: G.code[pos] = G.label_pc[lab]
        else: unsup('jump to unknown label', lab); G.code[pos] = len(G.code)
    emit(OP['RETURN'])
    for n, v in G.overrides.items():
        if not n.startswith('config.'): G.vars[n] = v
    for n, v in list(G.vars.items()):
        iv = init_value(v) if isinstance(v, str) else None
        if v is not None and iv is None: unsup('default value not simple', f'{n} = {v}')
        G.var_init.append(iv or ('i', 0))
    # main menu background + music
    mm = vfs.find('gui/main_menu.png') or vfs.find('gui/main_menu.jpg')
    mm_id = file_id('file', mm) if mm else -1
    mmm = G.defines.get('config.main_menu_music')
    mmm_id = audio_file(mmm, 0) if mmm else -1
    gui = srcs.get('gui.rpy', '')
    def gdef(k):
        m = re.search(r'define\s+gui\.%s\s*=\s*(.+)' % k, gui); return m.group(1).strip() if m else None
    def ttf(k):
        v = gdef(k)
        if v and v.startswith(('"', "'")):
            n = vfs.find(pystr(v), ('', 'fonts/'))
            if n: return vfs.read(n)
        if v and v.startswith('gui.'): return ttf(v[4:])
        return None
    asset_stats = convert_assets(out)
    fsize, nsize = int(os.environ.get('FONT_PX', 14)), int(os.environ.get('NAME_PX', 15))
    nglyph = build_font(out, ttf('text_font'), ttf('name_text_font') or ttf('text_font'), fsize, nsize)
    # ---- script.bin
    for f in G.files: G.s(f.get('path', ''))
    for n in list(G.label_pc) + list(G.vars) + [t['name'] for t in G.tags]: G.s(n)
    def sect(fmt, rows): return struct.pack('<I', len(rows)) + b''.join(struct.pack(fmt, *r) for r in rows)
    b = struct.pack('<4sIHHii', b'RVN1', 1, G.screen_w, G.screen_h, mm_id, mmm_id)
    b += struct.pack('<ii', G.label_pc.get('start', 0), G.s(G.name))
    sb = b''.join(struct.pack('<H', len(s.encode('utf-8'))) + s.encode('utf-8') for s in G.strings)
    b += struct.pack('<II', len(G.strings), len(sb)) + sb
    b += sect('<HhhhhHHBB', [(G.s(f.get('path', '')), f['ox'], f['oy'], f['w'], f['h'], f['ow'], f['oh'],
                             {'file': 0, 'solid': 1, 'mp3': 2, 'pcm': 3, 'voice': 4}[f['kind']], f.get('fmt', 0)) for f in G.files])
    b += sect('<I', [(f['src'] if f['kind'] == 'solid' else 0,) for f in G.files])
    rows = []
    for t in G.tags:
        rows.append(struct.pack('<iBB', G.s(t['name']), t['layered'], len(t['ent'])) +
                    b''.join(struct.pack('<iiiB', *e) for e in t['ent']))
    b += struct.pack('<I', len(rows)) + b''.join(rows)
    b += sect('<hhhhhh', G.places)
    b += sect('<iIiBB', [(c['name'], c['color'], c['image'], c.get('nvl', 0), c.get('centered', 0)) for c in G.chars])
    b += sect('<iBi', [(G.s(n), 1 if iv[0] == 's' else 0, iv[1]) for n, iv in zip(G.vars, G.var_init)])
    b += sect('<ii', [(G.s(n), pc) for n, pc in G.label_pc.items()])
    b += sect('<i', [(x,) for x in G.exprs])
    b += sect('<i', [(x,) for x in G.code])
    (out / 'script.bin').write_bytes(b)
    # data.pak: script, font, images and audio in one file (one file to copy to the card; one open + seek per
    # asset on the PSP instead of a FAT directory scan among thousands of files)
    names = ['script.bin', 'font.bin'] + sorted(p.relative_to(out).as_posix() for d in ('img', 'aud') for p in (out / d).glob('*') if p.is_file() and p.suffix in ('.tex', '.mp3', '.pcm'))
    idx = b''.join(struct.pack('<H', len(n)) + n.encode() + b'\0' * 8 for n in names)
    off = (12 + len(idx) + 15) & ~15; ents = []; 
    with open(out / 'data.pak', 'wb') as pk:
        pk.write(b'\0' * off)
        for n in names:
            d = (out / n).read_bytes(); ents.append((n, pk.tell(), len(d))); pk.write(d)
            pk.write(b'\0' * (-pk.tell() % 16))
        pk.seek(0)
        pk.write(struct.pack('<4sII', b'RPK1', len(names), len(idx)))
        pk.write(b''.join(struct.pack('<H', len(n)) + n.encode() + struct.pack('<II', o, l) for n, o, l in ents))
    # ---- report
    orig = sum((vfs.files[n].stat().st_size for n in vfs.files), 0) + sum(p.stat().st_size for p in set(a[0] for a in vfs.arch.values()))
    conv = (out / 'data.pak').stat().st_size
    r = [f'game: {G.name}  ({gdir})', f'screen {G.screen_w}x{G.screen_h} -> scale {SW / G.screen_w:.3f}',
         f'labels {len(G.label_pc)}  code words {len(G.code)}  strings {len(G.strings)}  vars {len(G.vars)}  chars {len(G.chars)}',
         f'image tags {len(G.tags)}  files {len(G.files)}  placements {len(G.places)}  glyphs {nglyph} (text {fsize}px, names {nsize}px)',
         f'statements in labels: {G.stmt_total}, compiled fully: {G.stmt_ok} ({100.0 * G.stmt_ok / max(1, G.stmt_total):.1f}%)',
         f'game folder size {orig / 1e6:.1f} MB -> converted {conv / 1e6:.1f} MB  (images {asset_stats["img_in"] / 1e6:.1f} -> {asset_stats["img_out"] / 1e6:.1f} MB, audio {asset_stats["aud_in"] / 1e6:.1f} -> {asset_stats["aud_out"] / 1e6:.1f} MB)',
         f'movies as stills {asset_stats["movies"]}, tiled images {asset_stats["tiled"]}, long sounds cut to {LONG_SOUND_S} s loops {asset_stats["sounds_cut"]}',
         f'convert time {time.time() - t0:.1f} s', '', 'unsupported / approximated (count, first example):']
    for k, v in LOG.most_common(): r.append(f'  {v:5d}  {k}: {EXAMPLES[k]}')
    r.append(''); r.append('image tags (entries):')
    r.append('  ' + ', '.join(f"{t['name']}({len(t['ent'])})" for t in G.tags))
    r.append('layers: ' + ', '.join(f'{k}={v}' for k, v in sorted(G.layerz.items(), key=lambda x: x[1])))
    (out / 'report.txt').write_text('\n'.join(r) + '\n')
    print('\n'.join(r))

if __name__ == '__main__':
    main()
