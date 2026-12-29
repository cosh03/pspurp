#!/usr/bin/env python3
"""PSPURP Ren'Py subset converter (prototype). MIT.

convert.py <game dir (the folder holding game/ or the game/ folder itself)> <out dir>

Reads a Ren'Py game WITHOUT running any of its code: RPA archives are opened with a restricted
unpickler, .rpyc files are decompiled by unrpyc (third_party/unrpyc, its own restricted unpickler)
and the decompiled text is parsed for a statement subset. Writes:
  script.bin   bytecode + tables (format: see README.md)
  img/*.tex    zlib-compressed 16-bit textures (5650 opaque / 4444 alpha), cropped to their alpha bbox
  aud/*.mp3    music (44.1 kHz stereo, --music-kbps, 64 by default) and voice (mono 48 kbps), for sceMp3;
  aud/*.pcm    effects (s16le, 22.05 kHz, stereo where the channels differ; --effects mono|full; over 15 s 11.025 kHz mono)
               names of both: audio_ids.py; audold.txt: which sound an earlier build's saves mean (--old-pak)
  font.bin     8-bit alpha glyph atlases (dialogue + name font) with metrics
  report.txt   compatibility report
Run with python3 -I.
"""
import sys, os, io, re, ast, math, json, zlib, bisect, struct, pickle, pathlib, subprocess, collections, shutil, time, hashlib
from PIL import Image, ImageFont, ImageDraw, ImageChops
import numpy as np
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import psmf

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import screens as SCR      # screen-language subset (screens.py)
import audio_ids as AID    # the converted sounds' names, and the old numbers in saves (audio_ids.py)
import audio_parts as AUD  # what play / queue / voice name: parts of files, names made at run time (audio_parts.py)
AUD.cv = sys.modules[__name__]
import initimg as IMG     # image names declared by init python (initimg.py)
import pycompile as PY     # python blocks with control flow, game functions / Action classes (pycompile.py)
UNRPYC = HERE.parent / 'third_party' / 'unrpyc'
SW, SH = 480, 272
# TARGET=native: keep the game's own resolution (scale 1, fonts at their own sizes, no readability boost, font atlas
# up to 4096 px, no movies) for the host build of the player (proto/host), to check layouts against real Ren'Py
NATIVE = os.environ.get('TARGET') == 'native'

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
    def ident(self, n):
        """identity of a game file for the asset cache: (archive name, size, mtime, member offset, length) or
        (path, size, mtime); None when unknown"""
        try:
            if n in self.arch:
                p, (o, l, pre) = self.arch[n]; st = p.stat()
                return (p.name, st.st_size, int(st.st_mtime), o, l, len(pre))
            if n in self.files:
                st = self.files[n].stat(); return (n, st.st_size, int(st.st_mtime))
        except (OSError, TypeError):
            pass
        return None
    def find(self, name, dirs=('',)):
        name = name.lstrip('/')                   # (Ren'Py's loader does: "/audio/x.ogg")
        for d in dirs:
            n = self.lower.get((d + name).lower().replace('\\', '/'))
            if n: return n
        return None
    def read(self, n):
        READ['reads'] += 1
        if n in self.arch:
            p, (o, l, pre) = self.arch[n]
            with open(p, 'rb') as f:
                f.seek(o); d = pre + f.read(l - len(pre)); READ['bytes'] += len(d); return d
        d = self.files[n].read_bytes(); READ['bytes'] += len(d); return d

# ----------------------------------------------------------------------------------------------- report
# script.bin format: 3 = Python path A (floats, dynamic text pictures, new opcodes); the player refuses others
SCRIPT_VERSION = 6               # 6: screens.bin node ext words (text styles, Frame borders, ...); 4: classes / objects (PYC1, heap values); 5: run-time strings, comprehensions, SCALL; the player still reads 3
LOG = collections.Counter(); EXAMPLES = {}
PHASE = {}                       # seconds per conversion phase (report: "phases")
_T = [time.time()]
def phase(name):
    """close the running phase under `name` (time since the previous mark)"""
    now = time.time(); PHASE[name] = PHASE.get(name, 0) + now - _T[0]; _T[0] = now
READ = collections.Counter()     # bytes / reads from the game's files
AUD_T = collections.Counter()    # sound conversion seconds / count / MB per kind (thread time)
def png_drop_bad_chunks(data):
    """PNG bytes without the ancillary chunks (iCCP, zTXt ...: editor metadata) whose CRC is wrong, which libpng
    (Ren'Py) only warns about and PIL refuses -> (bytes, dropped chunk names); critical chunks are kept as they are"""
    if not data.startswith(b'\x89PNG\r\n\x1a\n'): return data, []
    out, drop, i = [data[:8]], [], 8
    while i + 12 <= len(data):
        n = int.from_bytes(data[i:i + 4], 'big'); t = data[i + 4:i + 8]; end = i + 12 + n
        if end > len(data): out.append(data[i:]); break
        if t[:1].islower() and zlib.crc32(data[i + 4:i + 8 + n]) != int.from_bytes(data[i + 8 + n:end], 'big'): drop.append(t.decode('latin-1'))
        else: out.append(data[i:end])
        i = end
    return b''.join(out), drop

def open_picture(data, src=''):
    """a loaded PIL picture from file bytes: strict first; a PNG PIL refuses only because of bad ancillary chunk
    checksums loads without those chunks (reported); anything else unreadable raises"""
    try:
        im = Image.open(io.BytesIO(data)); im.load(); return im
    except (OSError, SyntaxError, ValueError):
        fixed, drop = png_drop_bad_chunks(data)
        if not drop: raise
        im = Image.open(io.BytesIO(fixed)); im.load()
        unsup('image: PNG chunk with a bad checksum dropped', '%s: %s' % (src, ' '.join(drop)))
        return im

_UNSUP_LOCK = __import__('threading').Lock()   # (pictures and sounds convert in threads: the report tables)
def unsup(kind, text=''):
    with _UNSUP_LOCK:
        LOG[kind] += 1
        EXAMPLES.setdefault(kind, text.strip()[:100])

# ----------------------------------------------------------------------------------------------- lexing
TOK = re.compile(r'''\s*(?:(?P<s>[rRuU]?"""(?:\\.|[^\\])*?"""|[rRuU]?"(?:\\.|[^"\\])*"|[rRuU]?'(?:\\.|[^'\\])*')|(?P<w>[A-Za-z_][\w.]*|-?\d+\.?\d*|-?\.\d+|-[A-Za-z_]\w*)|(?P<p>[(){}\[\],:=@]|\S))''')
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

# ----------------------------------------------------------------------------------------------- creator-defined statements
def cds_registry(srcs):
    """renpy.register_statement(name, ..., block=...) calls -> {name words tuple: block kind}. Their parse/execute
    functions are Python, so a statement's own effect never runs; only a block="script"/"script-possible" body (Ren'Py
    parses it as normal script and next= usually enters it) is kept and compiled in place."""
    reg = {}
    for t in srcs.values():
        for m in re.finditer(r'\bregister_statement\s*\(', t):
            i = m.end(); d = 1; q = None
            while i < len(t) and d:
                c = t[i]
                if q:
                    if c == '\\': i += 1
                    elif c == q: q = None
                elif c in '"\'': q = c
                elif c == '(': d += 1
                elif c == ')': d -= 1
                i += 1
            try: call = ast.parse('f(' + t[m.end():i - 1] + ')', mode='eval').body
            except SyntaxError: continue
            if not call.args or not isinstance(call.args[0], ast.Constant) or not isinstance(call.args[0].value, str): continue
            name = tuple(call.args[0].value.split())
            if not name: continue
            kind = False
            for k in call.keywords:
                if k.arg == 'block' and isinstance(k.value, ast.Constant): kind = k.value.value
            reg[name] = kind
    return reg

def cds_unwrap(trees, srcs):
    """replace every creator-defined statement line by its script block's lines (or nothing): see cds_registry"""
    reg = cds_registry(srcs)
    G.cds_counts = collections.Counter()
    if not reg: return
    names = sorted(reg, key=len, reverse=True)
    def match(text):
        w = re.findall(r'[A-Za-z_]\w*|:|\S', text)
        for n in names:
            if tuple(w[:len(n)]) == n: return n
        return None
    import cds as CDS
    vset = set(VFSI.names()) if VFSI is not None else set()
    def rf(rel):
        if rel in srcs: return srcs[rel].encode('utf-8')
        return VFSI.read(rel) if rel in vset else None
    try: res, G.cds_memo, G.cds_sb = CDS.run(trees, srcs, rf, lambda: sorted(vset), names, unsup)
    except Exception as e: res = {}; G.cds_memo = {}; unsup('CDS sandbox failed', repr(e)[:200])
    def walk_(lines):
        out = []
        for ln in lines:
            n = match(ln.text) if not re.match(r'(init\b|python\b|screen\b|transform\b|image\b|define\b|default\b|style\b|\$)', ln.text) else None
            if n is None:
                if not re.match(r'(init\s+)?(python|screen)\b', ln.text): ln.kids = walk_(ln.kids)
                out.append(ln); continue
            kind = reg[n]; u = res.get(id(ln))
            if u is not None and u.code:
                out.append(Line(ln.ind, u.code, ln.no, ln.file)); how = 'execute(data) compiled'
            else: how = 'parse/execute in Python: ' + (u.why if u is not None and u.why else 'skipped')
            if kind in ('script', 'script-possible'): how += ', script block inlined'
            G.cds_counts[(' '.join(n), how)] += 1
            if kind in ('script', 'script-possible'): out += walk_(ln.kids)
        return out
    for k in trees: trees[k] = walk_(trees[k])

def cds_memo_apply():
    """game functions a CDS-shown screen calls that the player cannot run -> memo functions (cds.memo_cases)"""
    import cds as CDS
    sb = G.__dict__.get('cds_sb')
    if sb is not None:      # init-python values computed from a module the player lacks (os.environ, re, ...): the sandbox's
        for n, src in list(G.defines.items()):
            v = sb.env.get(n, sb)
            if v is sb or not (v is None or isinstance(v, (bool, int, float, str))) or not isinstance(src, str): continue
            try: names = {x.id for x in ast.walk(ast.parse(src.strip(), mode='eval')) if isinstance(x, ast.Name)}
            except SyntaxError: continue
            if names & {'persistent', 'preferences', '_preferences', 'renpy', 'config'}: continue
            if any(type(sb.env.get(x)) is CDS.NS for x in names):
                G.defines[n] = CDS.literal(v); G.cds_counts[('init value from the convert-time sandbox', n)] += 1
    for fn, cases in sorted(G.__dict__.get('cds_memo', {}).items()):
        if fn not in G.pyfuncs: continue
        ok = PY.func_ok(fn)
        print('CDS memo candidate %s: %d cases, compiles natively: %s' % (fn, len(cases), ok))
        if ok: continue
        G.pyfuncs[fn] = CDS.memo_def(G.pyfuncs[fn], cases); PY.FUNC_OK.pop(fn, None)
        G.funcs.pop(fn, None)        # (the one-line inliner's copy is the original source text)
        G.cds_counts[('memo function ' + fn, '%d argument sets precomputed' % len(cases))] += 1

# ----------------------------------------------------------------------------------------------- game model
class Game:
    def __init__(self):
        self.strings = []; self.sidx = {}
        self.defines = {}           # name -> expression text (define/default, top level)
        self.chars = []; self.charidx = {}   # Character list: dicts
        self.images = {}            # tuple(name words) -> displayable text
        self.layered = {}           # tag -> [(attr or None, group, disp, default)]
        self.layered_tf = {}        # tag -> [(property, value source)]: the layeredimage's own transform (zoom, at ...)
        self.layered_src = {}       # tag -> its block lines (parsed after collect: defines known)
        self.transforms = {}        # name -> placement dict
        self.labels = {}            # name -> Line
        self.code = []; self.exprs = []; self.vars = {}; self.var_init = []
        self.files = []; self.fidx = {}      # converted files: dicts
        self.tags = []; self.tagidx = {}
        self.places = []; self.placeidx = {}
        self.fixups = []            # (code index, label name)
        self.label_pc = {}
        self.stmt_pos = []          # (code index, Line) of every compiled statement: label fingerprints (LFP1)
        self.stmt_total = 0; self.stmt_ok = 0
        self.aud_set = {}; self.aud_loops = {}; self.aud_dyn = []; self.aud_said = None; self.aud_whole = set()      # audio_parts.py
        self.fmt9 = False           # uses what players before script format 9 do not know
        self.screen_w, self.screen_h = 1280, 720
        self.name = 'Ren\'Py game'
        self.layer_hints = []; self.layerz = {'master': 0}; self.overrides = {}
        self.scene_layers = {}; self.master_scenes = []    # `scene` statements per layer (layer-order guess)
        self.movies = []; self.movie_music = set(); self.nocrop = set(); self.funcs = {}; self.pyfuncs = {}; self.pyclasses = {}; self.decls = set(); self.inline_depth = 0; self.list_inits = []
        self.atlimg = [];          # image ATL blocks rendered at convert time (atlimg_assets)
        self.atl_src = {}; self.atl_words = []; self.atl_idx = {}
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
        if w == 'scene':
            m = re.search(r'\bonlayer\s+(\w+)', t)
            if m and m.group(1) != 'master': G.scene_layers[m.group(1)] = G.scene_layers.get(m.group(1), 0) + 1
            elif len(t.split()) > 1: G.master_scenes.append(tuple(re.split(r'\s+(?:at|with|behind|as|zorder)\b', t[5:].strip())[0].split()))
        if w in ('define', 'default'):
            m = re.match(r'(?:define|default)\s+(?:-?\d+\s+)?([\w.]+)\s*(?:\+|\|)?=\s*(.*)$', t, re.S)     # values may span lines
            if m:
                G.defines[m.group(1)] = m.group(2); G.decls.add(m.group(1))
                if w == 'default' or m.group(1).startswith('persistent.'): G.vars.setdefault(m.group(1), m.group(2))
        elif w == 'image':
            m = re.match(r'image\s+([^=:]+?)\s*(=\s*(.*)|:)$', t)
            if m:
                name = tuple(m.group(1).split())
                if m.group(3) is not None: G.images[name] = m.group(3)
                elif atl_image_simple(ln.kids): G.images[name] = atl_first_disp(ln.kids)
                else: G.atlimg.append(ln.kids); G.images[name] = '__atl__%d' % (len(G.atlimg) - 1)
        elif w == 'layeredimage':         # parsed once every define is known (zoom / offset / if_not names)
            G.layered[t.split()[1].rstrip(':')] = []; G.layered_src[t.split()[1].rstrip(':')] = ln.kids
        elif w == 'transform':
            m = re.match(r'transform\s+([\w.]+)', t)
            if m:
                mp = re.match(r'transform\s+[\w.]+\s*(\(.*\))\s*:', t)
                if mp: G.__dict__.setdefault('atl_params', {})[m.group(1)] = mp.group(1)
                G.__dict__.setdefault('atl_kids', {})[m.group(1)] = ln.kids          # every transform's lines (screens: `at`)
                kids = atl_bind(ln.kids, atl_args(mp.group(1), '()') or {}) if mp else ln.kids       # used without arguments: its defaults
                if atl_animated(kids): G.atl_src[m.group(1)] = kids; G.quiet_atl = True
                G.transforms[m.group(1)] = atl_place(kids, None); G.quiet_atl = False
        elif w == 'label':
            m = re.match(r'label\s+([\w.]+)', t)
            if m: G.labels[m.group(1)] = ln
            m2 = re.match(r'label\s+([\w.]+)\s*(\(.*\))\s*:', t)
            if m2:
                try: G.__dict__.setdefault('label_params', {})[m2.group(1)] = ast.parse('def f%s: pass' % m2.group(2)).body[0].args
                except SyntaxError: pass
            collect(ln.kids)
        elif w == 'init':
            collect(ln.kids, True)
        elif w == 'python' or t.startswith('init python') or t.startswith('python early'):
            PY.collect_block(ln); in_defs = set()
            if in_init or ln.text.startswith(('init', 'python early')):      # init-time image declarations (initimg.py)
                mp = re.match(r'init\s+(-?\d+)', ln.text)
                G.__dict__.setdefault('init_py', []).append((-999 if 'early' in t else int(mp.group(1)) if mp else 0, ln))
            for k in ln.kids:                 # simple helper functions: inlined at their call sites
                m = re.match(r'def\s+(\w+)\s*\(([^)]*)\)\s*:', k.text)
                if m:
                    params = [x.split('=')[0].strip() for x in m.group(2).split(',') if x.strip() and not x.strip().startswith('*')]
                    G.funcs[m.group(1)] = (params, [x.text for x in k.kids])
            for k in walk(ln.kids):
                m = re.search(r'gui\.init\(\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*(?:fov\s*=\s*)?(\d+(?:\.\d*)?))?', k.text)
                if m:
                    G.screen_w, G.screen_h = int(m.group(1)), int(m.group(2))
                    G.gui_fov = float(m.group(3) or 75)     # gui.init sets config.perspective's z11 from it
                if k in in_defs: continue           # inside a def / class: runs later, not a start value
                if re.match(r'(def|class)\s', k.text): in_defs.update(walk(k.kids))
                m = re.match(r'\$?\s*([A-Za-z_][\w.]*)\s*=\s*(.+)$', k.text)
                if m and (not m.group(1).startswith(('config.', 'gui.', 'style.', 'build.')) or m.group(1) == 'config.default_text_cps'):
                    G.defines.setdefault(m.group(1), m.group(2))
                    if (in_init or not t.startswith('python')) and k in ln.kids: G.decls.add(m.group(1))   # init python: set at init time
            if in_init or ln.text.startswith('init'):   # its effect statements (Cls(...) / lst.append(...)): pycompile.init_effects
                G.__dict__.setdefault('init_blocks', []).append((len(G.defines) - 0.5, ln))
        elif in_init and t.startswith('$'):
            m = re.match(r'\$\s*([A-Za-z_][\w.]*)\s*=\s*(.+)$', t)
            if m: G.defines.setdefault(m.group(1), m.group(2)); G.decls.add(m.group(1))
        elif w in ('screen', 'style', 'translate', 'testcase', 'init offset', 'python'):
            pass
        elif ln.kids:
            collect(ln.kids, in_init)
        m = re.search(r'renpy\.add_layer\(\s*[\'"](\w+)[\'"]\s*,\s*(above|below)\s*=\s*[\'"](\w+)', t)
        if m: G.layer_hints.append(m.groups())

def walk(lines):
    for l in lines:
        yield l; yield from walk(l.kids)

def atl_image_simple(kids):
    """an image ATL block that is just one displayable (+ props the plain image already matches)"""
    disp = 0
    for k in kids:
        tk = lex(k.text)
        if not tk: continue
        if tk[0][0] == 's': disp += 1; continue
        w = tk[0][1]
        if w in ('xalign', 'yalign', 'align', 'xanchor', 'yanchor', 'xpos', 'ypos', 'pos', 'anchor', 'alpha', 'linear',
                 'ease', 'easein', 'easeout', 'pause', 'repeat') and not k.kids:
            if w == 'zoom' or ' zoom ' in ' ' + k.text: return False
            continue
        return False
    return disp == 1

def atl_first_disp(kids):
    for k in kids:
        tk = lex(k.text)
        if tk and tk[0][0] == 's': return tk[0][1]
    unsup('image ATL block (no displayable)', kids[0].text if kids else '')
    return None

def kw_top(toks, word):
    """word stands as a bare keyword in toks, outside brackets (not an argument name like f(default=1))"""
    d = 0
    for t in toks:
        if t[0] == 'p' and t[1] in '([{': d += 1
        elif t[0] == 'p' and t[1] in ')]}': d -= 1
        elif d == 0 and t == ('w', word): return True
    return False

LAYER_IF = re.compile(r'\b(if_all|if_any|if_not)\s+(\[[^\]]*\]|"[^"]*"|\'[^\']*\'|[A-Za-z_][\w.]*)')
LAYER_ZOOM = re.compile(r'(?:^|\s)zoom\s+([\w.]+)(?=\s|:|$)')
LAYER_OFF = re.compile(r'(?:^|\s)(xoffset|yoffset)\s+(-?\s*[\w.]+)(?=\s|:|$)|(?:^|\s)offset\s+\(([^()]*)\)')

def layer_props(text, props, tag):
    """a layeredimage line's layer properties into props (if_all / if_any / if_not: lists of attribute names, a
    string or a define holding a list; zoom: a number or a define); returns the line without them"""
    def cond(m):
        v = m.group(2)
        try: lv = ast.literal_eval(v)
        except (ValueError, SyntaxError):
            try: lv = ast.literal_eval(G.defines[v].strip()) if isinstance(G.defines.get(v), str) else G.defines.get(v)
            except (ValueError, SyntaxError): lv = None
        if isinstance(lv, str): lv = [lv]
        if isinstance(lv, (list, tuple, set)) and all(isinstance(x, str) for x in lv): props[m.group(1)] = list(lv)
        else: unsup('layeredimage condition', '%s: %s %s' % (tag, m.group(1), v))
        return ' '
    def zoom(m):
        z = zoom_value(m.group(1))
        if z is None: unsup('layeredimage: zoom', '%s: zoom %s' % (tag, m.group(1)))
        else: props['zoom'] = props.get('zoom', 1.0) * z
        return ' '
    def off(m):
        pairs = [(m.group(1), m.group(2))] if m.group(1) else list(zip(('xoffset', 'yoffset'), m.group(3).split(',')))
        for k, v in pairs:
            n = num_value(v.strip())
            if n is None: unsup('layeredimage: ' + k, '%s: %s %s' % (tag, k, v.strip()))
            else: props[k] = n
        return ' '
    return LAYER_OFF.sub(off, LAYER_ZOOM.sub(zoom, LAYER_IF.sub(cond, text)))

def num_value(v):
    """a property value: a number, a define holding one, -name; else None"""
    neg = v.startswith('-')
    if neg: v = v[1:].strip()
    e = G.defines.get(v, v) if re.fullmatch(r'[A-Za-z_][\w.]*', v) else v
    try: n = ast.literal_eval(e.strip()) if isinstance(e, str) else e
    except (ValueError, SyntaxError): n = None
    if not isinstance(n, (int, float)) or isinstance(n, bool): return None
    return -float(n) if neg else float(n)

def zoom_value(v):
    """`zoom 0.7` / `zoom name` (a define): the number, else None"""
    z = num_value(v)
    return z if z is not None and z > 0 else None

def parse_layered(tag, kids):
    """G.layered[tag] = [(attribute or None, group id or -1, displayable, default, props)]: props = the layer's
    if_all / if_any / if_not attribute lists (Ren'Py draws the layer only when they hold for the shown attributes,
    defaults included) and its zoom; a group's properties (header or block lines) apply to its attributes"""
    lay = []
    def expr_of(text):
        """the displayable expression a line holds: `ConditionSwitch(...)`, `default Transform(...):`; else None"""
        m = re.match(r'(?:default\s+)?([A-Za-z_][\w.]*\(.*\))\s*(?:default\s*)?(?::\s*)?$', text)
        return m.group(1) if m else None
    def disp_of(text, kids):
        """a layer's displayable from its line (after the keyword) or its block: an expression, a quoted name or None"""
        e = expr_of(text)
        if e: return e
        for tk in lex(text):
            if tk[0] == 's': return tk[1]
        for k in kids:
            e = expr_of(k.text.strip())
            if e: return e
            kt = lex(k.text)
            if kt and kt[0][0] == 's': return kt[0][1]
        return None
    def block_props(kids, props):
        """property lines of a layer / group block (zoom 0.7, if_not "b"); the other lines"""
        rest = []
        for k in kids:
            t = k.text.strip()
            if re.match(r'(zoom|if_all|if_any|if_not|xoffset|yoffset|offset)\b', t) and not k.kids: layer_props(t, props, tag)
            else: rest.append(k)
        return rest
    def attrs(lines, group, gprops):
        for ln in lines:
            text = ln.text.strip()
            props = dict(gprops)
            toks = lex(text)
            if not toks: continue
            kw = toks[0][1]
            if kw in ('always', 'attribute'):
                own = {}
                text = layer_props(text, own, tag); lkids = block_props(ln.kids, own)
                props.update(own)
            if kw == 'always':
                d = disp_of(text.strip()[len(kw):].strip(), lkids); lay.append((None, -1, d, False, props))
            elif kw == 'attribute':
                mn = re.match(r'attribute\s+([^\s:]+)', text.strip())       # (names may hold '-': arms-crossed)
                name = mn.group(1); rest = lex(text.strip()[mn.end():])
                # `default` may also stand in the attribute's block, after the displayable: "img.png" default
                default = kw_top(rest, 'default') or any(kw_top(lex(k.text), 'default') for k in lkids)
                d = disp_of(text.strip()[mn.end():].strip(), lkids); usual = f'{tag}_{group[1]}_{name}' if group else f'{tag}_{name}'
                if d and d.startswith('dict('): d = None      # arguments for the image's attribute_function: its picture has the usual name
                if d is None and ('w', 'null') in rest: pass          # `attribute towel null`: draws nothing
                elif d is None: d = usual
                elif '(' in d and expr_of(d): props['usual'] = usual  # (layer_file: an expression that can't be drawn)
                lay.append((name, group[0] if group else -1, d, default, props))
            elif kw == 'group':
                gname = re.match(r'group\s+([^\s:]+)', text.strip()).group(1); gid = len(lay) + 1000
                gp = dict(gprops); layer_props(text, gp, tag)
                gkids = block_props(ln.kids, gp)
                attrs(gkids, (gid, gname), gp)
            elif kw in ('if', 'elif', 'else'):          # one switch per if/elif/else chain (player: run-time)
                m = re.match(r'(if|elif)\s+(.+?)\s*:\s*$', text)
                cond = m.group(2) if m else None
                if kw != 'if' and lay and isinstance(lay[-1][2], tuple): lay[-1][2][1].append((cond, disp_of('', ln.kids)))
                else: lay.append((None, -1, ('__cond__', [(cond, disp_of('', ln.kids))]), False, {}))
            elif kw == 'condition':
                unsup('layeredimage condition', text)
            elif kw in ('zoom', 'at') and group is None and len(toks) > 1:     # the whole image's transform (layered_zoom)
                G.layered_tf.setdefault(tag, []).append((kw, text[len(kw):].strip()))
            elif kw in ('xoffset', 'yoffset', 'offset') and group is None:   # the whole image shifted (layered_offset)
                op = {}; layer_props(text, op, tag)
                for k, v in op.items(): G.layered_tf.setdefault(tag, []).append((k, v))
            elif kw in ('image_format', 'format_function'):
                pass
            else:
                unsup('layeredimage: ' + kw, text)
    attrs(kids, None, {})
    G.layered[tag] = lay

def layer_disp(d):
    """a layer's displayable (parse_layered) as a displayable expression: a quoted name or a call stays as it is, a
    name made from tag, group and attribute is quoted"""
    return d if d.startswith(('"', "'")) or '(' in d else repr(d)

def layer_file(d, props, depth=0):
    """a layer's picture. An expression that can't be drawn: an image it names (named_pictures), then the picture with the
    attribute's usual name, when there is one"""
    if not d: return None
    was, G.in_layer = G.__dict__.get('in_layer', False), True
    try: f = IMG.cond_switch(d[1], depth) if isinstance(d, tuple) else disp_file(layer_disp(d), depth)
    finally: G.in_layer = was
    if isinstance(d, tuple): return f
    u = props.get('usual')
    if f is None and u and not re.match(r'\s*(None|Null\(.*)$', d, re.S) and image_name(u): f = disp_file(repr(u), depth)
    return f

def image_name(s):
    """s names a picture of the game: a file or an image"""
    return isinstance(s, str) and 0 < len(s) <= 256 and bool(VFSI.find(s, ('', 'images/')) or s.split() and tuple(s.split()) in G.images)

def layer_cond_ok(props, attrs):
    """Ren'Py's Layer.check: every if_all attribute shown, one of if_any (when given), none of if_not"""
    return (all(a in attrs for a in props.get('if_all', ())) and
            (not props.get('if_any') or any(a in attrs for a in props['if_any'])) and
            not any(a in attrs for a in props.get('if_not', ())))

def layered_zoom(tag):
    """the zoom a layeredimage's own properties give every layer (`zoom 0.47`, `zoom sprite_zoom` = a define,
    `at half` = a transform with a fixed zoom): Ren'Py zooms the composite, whose layers all sit at (0, 0)"""
    z = 1.0
    for kw, v in G.layered_tf.get(tag, []):
        if kw == 'zoom':
            zv = zoom_value(v)
            if zv is not None: z *= zv
            else: unsup('layeredimage: zoom', '%s: zoom %s' % (tag, v))
        elif kw == 'at':
            for nm in re.findall(r'[A-Za-z_][\w.]*', v):
                tf = G.transforms.get(nm)
                if tf is None or nm in G.atl_src or set(tf) - {'zoom'}: unsup('layeredimage: at', '%s: at %s' % (tag, v)); continue
                z *= tf.get('zoom', 1.0)
    return z

def layered_offset(tag):
    """the layeredimage's own xoffset / yoffset (screen pixels, after its zoom): every layer shifted"""
    o = {k: v for k, v in G.layered_tf.get(tag, []) if k in ('xoffset', 'yoffset')}
    return o.get('xoffset', 0.0), o.get('yoffset', 0.0)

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
        # a game's own transform named like a built-in position (transform center: xalign 0.5) replaces it
        if toks[0] in G.transforms: p.update(G.transforms[atl_name(text) or toks[0]]); return True
        if toks[0] in BUILTIN_POS: p.update(BUILTIN_POS[toks[0]]); return True
        i = 2 if toks[0] != 'pause' else 99
    if toks == ['reset'] and 'reset' not in G.atl_src: p.clear(); p.update(ATL_RESET); return True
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
        elif k == 'align' and isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) for x in v):
            p['xpos'] = p['xanchor'] = float(v[0]); p['ypos'] = p['yanchor'] = float(v[1]); ok = True
        elif k in ('xpos', 'ypos', 'xanchor', 'yanchor', 'xoffset', 'yoffset', 'zoom', 'alpha') and isinstance(v, (int, float)):
            p[k] = v; ok = True
        elif k in ('xcenter', 'ycenter') and isinstance(v, (int, float)):
            p[k[0] + 'pos'] = v; p[k[0] + 'anchor'] = 0.5; ok = True
        elif k in ('pos', 'anchor') and isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) for x in v):
            p['x' + k], p['y' + k] = v; ok = True
        elif k in ('xzoom', 'yzoom') and isinstance(v, (int, float)):
            if k == 'xzoom': p['xflip'] = v < 0           # mirror (negative xzoom)
            if abs(v) != 1: p['zoom'] = abs(v)
            ok = True
        elif k == 'zpos' and isinstance(v, (int, float)): p['zpos'] = v; ok = True
        elif k == 'zzoom': p['zzoom'] = 1.0 if v else 0.0; ok = True
        elif k == 'perspective': p['perspective'] = perspective_value(v); ok = True
        elif k in ('matrixtransform', 'matrixanchor'):
            m, j = (matrix_value if k == 'matrixtransform' else matrix_anchor)(toks, i + 1)
            if m is None:
                if not getattr(G, 'quiet_atl', False): unsup('ATL ' + k + ' (ignored)', text)
            else: p.update(m); ok = True
        elif k in ('repeat', 'block', 'parallel', 'on', 'time', 'contains', 'function', 'choice', 'rotate', 'crop', 'size', 'blur', 'matrixcolor'):
            if not getattr(G, 'quiet_atl', False): unsup('ATL ' + k, text)
            return ok
        i = j if j > i + 1 else i + 1
    return ok

def atl_place(kids, base):
    """where a transform ends up: every line applied (the show / replace handlers too, not what happens on hide)"""
    p = dict(base or {})
    for k in kids:
        if re.match(r'on\s+["\']?(hide|replaced)\b', k.text): continue
        atl_apply(p, k.text); p = atl_place(k.kids, p)
    return p

# ---- transforms with parameters: `transform t(x=640, z=0.8): ... xcenter x zoom z*0.95`, used as t, t(400), t(z=1.0)
ATL_NUM = r'(-?(?:\d+\.?\d*|\.\d+)(?:e-?\d+)?)'
ATL_VALUE_OF = ('align', 'pos', 'anchor', 'offset', 'xalign', 'yalign', 'xcenter', 'ycenter', 'size', 'xysize', 'linear', 'ease', 'easein', 'easeout', 'pause', 'delay', 'additive', 'blur')
def atl_args(params, args):
    """'(x=640, z=0.8)' + '(400)' -> {parameter: value} for the values that are constants; None: arguments that are not"""
    try:
        a = ast.parse('def f%s: pass' % params).body[0].args; c = ast.parse('f' + args, mode='eval').body
        names = [x.arg for x in a.posonlyargs + a.args]; vals = {}
        for n, d in list(zip(names[::-1], a.defaults[::-1])) + [(x.arg, d) for x, d in zip(a.kwonlyargs, a.kw_defaults) if d]:
            v = atl_num(ast.unparse(d)); v = atl_num(G.defines.get(ast.unparse(d), '')) if v is None else v
            if v is not None: vals[n] = v
        for n, d in list(zip(names, c.args)) + [(k.arg, k.value) for k in c.keywords]:
            v = atl_num(atl_fold(ast.unparse(d))); v = atl_num(G.defines.get(ast.unparse(d), '')) if v is None else v
            if v is None or n is None: return None
            vals[n] = v
        return vals
    except (SyntaxError, IndexError, AttributeError, ValueError, RecursionError, MemoryError): return None

def atl_num(t):
    """a number an ATL line can hold, else None (1e999, a hundred digits, a tuple ...)"""
    v = num(t); return v if isinstance(v, (int, float)) and abs(v) < 1e15 else None

def atl_fold(t):
    """arithmetic on numbers in an ATL line: 0.8*0.95 -> 0.76 (`0 -20` are two values, `0 - 20` is one)"""
    ops = {'*': lambda a, b: a * b, '/': lambda a, b: a / b if b else 0, '+': lambda a, b: a + b, '-': lambda a, b: a - b}
    def calc(m):
        g = [x for x in m.groups() if x is not None]; a, b = atl_num(g[0]), atl_num(g[2])
        v = None if a is None or b is None else ops[g[1]](a, b)
        if v is None or not abs(v) < 1e15: raise ValueError
        return repr(round(v, 9) if isinstance(v, float) else v)
    try: return _atl_fold(t, calc)
    except ValueError: return t               # (the line stays as it is: reported by who reads it)

def _atl_fold(t, calc):
    while True:
        o = t
        t = re.sub(r'(?<![\w\s])\s*\(\s*%s\s*\)|(?<=\w)(\s+)\(\s*%s\s*\)' % (ATL_NUM, ATL_NUM), lambda m: m.group(1) if m.group(1) else m.group(2) + m.group(3), t)
        t = re.sub(r'(?<![\w.)])%s\s*([*/])\s*%s(?![\w.])' % (ATL_NUM, ATL_NUM), calc, t, count=1)
        if t == o: t = re.sub(r'(?<![\w.)*/])%s(?:\s*([+-])\s+|([+-]))%s(?![\w.]|\s*[*/(])' % (ATL_NUM, ATL_NUM), calc, t, count=1)
        if t == o: return t

def atl_bind(kids, vals):
    """the lines of a transform with its parameters replaced by values"""
    if not vals: return kids
    def text(t):
        out = []; at = 0; prop = None
        for m in re.finditer(r'"[^"]*"|\'[^\']*\'|[A-Za-z_][\w.]*', t):
            w = m.group(0); is_prop = w in APROP or w in ATL_VALUE_OF
            if w in vals and not re.match(r'\s*=(?!=)', t[m.end():]) and (not is_prop or prop == m.start()):       # (`zoom zoom`: the second is the parameter)
                out += [t[at:m.start()], repr(vals[w])]; at = m.end(); prop = None
            else: prop = m.end() + 1 if is_prop else None
        return atl_fold(''.join(out) + t[at:]) if out else t
    res = []
    for k in kids:
        n = Line(k.ind, text(k.text), k.no, k.file); n.kids = atl_bind(k.kids, vals); res.append(n)
    return res

def atl_with(name, args):
    """transform `name` used with arguments '(400)' -> the name it is known under with them (made on first use)"""
    params = G.__dict__.get('atl_params', {}).get(name); vals = atl_args(params, args) if params else None
    if vals is None:
        if params or args.strip('() '): unsup('transform arguments (defaults used)', name)
        return name
    key = '%s(%s)' % (name, ', '.join('%s=%r' % x for x in sorted(vals.items())))
    if key not in G.transforms:
        opened = G.__dict__.setdefault('atl_open', [])          # (`transform t(x): t(x + 1)`, two of them: never ends)
        if len(opened) >= 8 or opened.count(name) >= 2: unsup('transform that uses itself', name); return name
        opened.append(name)
        try: return _atl_make(key, name, vals)
        finally: opened.pop()
    return key
def _atl_make(key, name, vals):
    kids = atl_bind(G.atl_kids[name], vals); q = getattr(G, 'quiet_atl', False)
    if atl_animated(kids): G.atl_src[key] = kids; G.quiet_atl = True
    G.transforms[key] = atl_place(kids, None); G.quiet_atl = q
    return key
def atl_name(text):
    """an ATL line that is a transform, `tcommon(640)` -> its name (with its arguments), else None"""
    m = re.match(r'([A-Za-z_][\w.]*)\s*(\(.*\))?\s*$', text.strip())
    if not m or not (m.group(1) in G.transforms or m.group(1) in G.atl_src): return None
    return atl_with(m.group(1), m.group(2)) if m.group(2) else m.group(1)

# ----------------------------------------------------------------------------------------------- ATL (animated transforms)
# ATL1 section: int32 words; a program = statements, ended by A_END. Values are float32 bits.
#   A_SET n (prop val)*n | A_INTERP warper ms n (prop val)*n | A_PAUSE ms | A_REPEAT count(0 = forever)
#   A_BLOCK len <len words> | A_PARALLEL len <len words> (consecutive ones run together) | A_END
# prop word = id | 256 when the value is a fraction (positions of the game area / anchors of the image), else
# PSP pixels (positions, offsets) or a plain number (zoom, alpha, degrees).
A_END, A_SET, A_INTERP, A_PAUSE, A_REPEAT, A_BLOCK, A_PARALLEL = 0, 1, 2, 3, 4, 5, 6
SHOW_NEWDEF = 1 << 30   # in SHOW's layer word: placed by a Position(), on a new tag what its program leaves unset is the default place, not 0. Not in the program
#                         list: saves find a program in a new build by its words and those after it (older players see an unknown `behind`)
ATL_LATE = 1 << 28      # id of a program that goes after all others (atl_finish), so that those before it keep their neighbours
APROP = dict(xpos=1, ypos=2, xanchor=3, yanchor=4, xoffset=5, yoffset=6, zoom=7, xzoom=8, yzoom=9, alpha=10, rotate=11,
             cropx=12, cropy=13, cropw=14, croph=15, aroundx=16, aroundy=17, angle=18, radius=19,
             xsize=20, ysize=21, xtile=22, ytile=23,
             # 3D stage (player AP_ZPOS ...): matrixtransform as per-axis scale - 1 (ms*) and offset (mo*)
             zpos=24, zzoom=25, perspective=26, msx=27, msy=28, msz=29, mox=30, moy=31, moz=32, manchorx=33, manchory=34)
Z3D = ('zpos', 'zzoom', 'perspective', 'msx', 'msy', 'msz', 'mox', 'moy', 'moz', 'manchorx', 'manchory')
# ATL `reset` (Ren'Py's reset transform = a fresh TransformState): what the player can draw back at its defaults
ATL_RESET = dict(xpos=0, ypos=0, xanchor=0, yanchor=0, xoffset=0, yoffset=0, zoom=1.0, xzoom=1.0, yzoom=1.0, alpha=1.0,
                 rotate=0.0, cropw=0, croph=0, xsize=0, ysize=0, zpos=0, zzoom=0.0, perspective=0, msx=0.0, msy=0.0, msz=0.0,
                 mox=0, moy=0, moz=0)

def z11_default():
    """config.perspective's 1:1 distance: a define wins, else gui.init(w, h, fov=75) set it to (w / 2) / tan(fov / 2),
    else Ren'Py's default (100, 1000, 100000)"""
    try: return float(ast.literal_eval(G.defines.get('config.perspective', ''))[1])
    except Exception: pass
    fov = getattr(G, 'gui_fov', None)
    if fov: return (G.screen_w / 2) / math.tan(math.radians(fov / 2))
    return 1000.0

def matrix_value(toks, i):
    """matrixtransform tokens from i (brackets/commas kept, `*` dropped): a product of ScaleMatrix / OffsetMatrix /
    IdentityMatrix / RotateMatrix(0, 0, 0) calls with literal arguments, or None -> ({msx.., mox..} (game px), next i);
    dict None when the matrix is something else (rotation, perspective, an expression)"""
    calls = []; ok = True; i0 = i
    if i < len(toks) and toks[i] == 'None': return dict(msx=0.0, msy=0.0, msz=0.0, mox=0, moy=0, moz=0), i + 1
    while i + 1 < len(toks) and re.fullmatch(r'\w*Matrix', toks[i]) and toks[i + 1] == '(':
        nm = toks[i]; j = i + 2; args = []; d = 1
        while j < len(toks) and d:
            if toks[j] == '(': d += 1
            elif toks[j] == ')': d -= 1
            elif toks[j] != ',' and d == 1: args.append(num(toks[j]))
            j += 1
        i = j
        if not all(isinstance(a, (int, float)) and not isinstance(a, bool) for a in args): ok = False; continue
        if nm == 'ScaleMatrix' and len(args) == 3: calls.append((tuple(args), (0, 0, 0)))
        elif nm == 'OffsetMatrix' and len(args) == 3: calls.append(((1, 1, 1), tuple(args)))
        elif nm == 'IdentityMatrix' and not args or nm == 'RotateMatrix' and len(args) == 3 and not any(args): pass
        else: ok = False
    if not ok or i == i0: return None, i
    s, o = [1.0, 1.0, 1.0], [0.0, 0.0, 0.0]
    for cs, co in reversed(calls):          # A * B applies B first
        s = [cs[k] * s[k] for k in range(3)]; o = [cs[k] * o[k] + co[k] for k in range(3)]
    return dict(msx=s[0] - 1, msy=s[1] - 1, msz=s[2] - 1, mox=o[0], moy=o[1], moz=o[2]), i

def matrix_anchor(toks, i):
    """matrixanchor (x, y): floats = fractions, ints = px, position(absolute=, relative=) -> ({manchorx, manchory}, next i)"""
    if i >= len(toks) or toks[i] != '(': return None, i
    vals = []; j = i + 1
    while j < len(toks) and toks[j] != ')':
        if toks[j] == 'position' and j + 1 < len(toks) and toks[j + 1] == '(':
            kw = {}; j += 2; pos_args = []
            while j < len(toks) and toks[j] != ')':
                if toks[j] in ('absolute', 'relative') and j + 1 < len(toks): kw[toks[j]] = num(toks[j + 1]); j += 2
                elif toks[j] == ',': j += 1
                else: pos_args.append(num(toks[j])); j += 1
            if pos_args: kw.setdefault('absolute', pos_args[0])
            if len(pos_args) > 1: kw.setdefault('relative', pos_args[1])
            a, r = kw.get('absolute') or 0, kw.get('relative') or 0
            vals.append(float(r) if not a else int(round(a)))
        elif toks[j] != ',': vals.append(num(toks[j]))
        j += 1
    if len(vals) != 2 or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals): return None, j + 1
    return dict(manchorx=vals[0], manchory=vals[1]), j + 1

def perspective_value(v):
    """perspective True / N (z11) / (near, z11, far) / False / None -> z11 in game px (0 = off)"""
    if v is True: return z11_default()
    if isinstance(v, (int, float)) and not isinstance(v, bool): return float(v) if v else 0.0
    if isinstance(v, (list, tuple)) and len(v) == 3 and isinstance(v[1], (int, float)): return float(v[1])
    return 0.0
WARPERS = dict(linear=0, ease=1, easein=2, easeout=3)
ATL_WARPS = re.compile(r'(linear|ease|easein|easeout|ease_\w+|easein_\w+|easeout_\w+|warp)$')
ATL_DYN_PROPS = ('xpos', 'ypos', 'xanchor', 'yanchor', 'xoffset', 'yoffset', 'zoom', 'xzoom', 'yzoom', 'alpha', 'rotate')
def atl_words(text):
    """ATL line -> words split at bracket depth 0 (values may be expressions: xpos cup_positions[0])"""
    out = []; d = 0; cur = ''
    for ch in text.strip().rstrip(':'):
        if ch in '([{': d += 1
        elif ch in ')]}': d -= 1
        if ch.isspace() and d == 0:
            if cur: out.append(cur); cur = ''
        else: cur += ch
    if cur: out.append(cur)
    return out
def atl_dynamic(text):
    """a property or duration given by an expression (a variable) in this ATL line"""
    ws = atl_words(text)
    if ws and ATL_WARPS.match(ws[0]) and len(ws) > 1 and num(ws[1]) is None and not ws[1].startswith('('): return True
    return any(w in ATL_DYN_PROPS and i + 1 < len(ws) and num(ws[i + 1]) is None and re.match(r'[A-Za-z_]', ws[i + 1])
               and ws[i + 1] not in ('True', 'False', 'None') for i, w in enumerate(ws))
def atl_props_dyn(ws):
    """property words with expression values -> [(prop | 512, Raw(expr id))] + the static ones"""
    out = []; i = 0
    while i + 1 < len(ws):
        k, v = ws[i], ws[i + 1]
        if k in ATL_DYN_PROPS and num(v) is None and re.match(r'[A-Za-z_(]', v):
            before = LOG.get('expression', 0); e = compile_expr(v)
            if LOG.get('expression', 0) == before: out.append((APROP[k] | 512, Raw(e)))
            else: unsup('ATL value expression', v)
        else: out += atl_props([k, v])
        i += 2
    return out
def atl_animated(kids):
    """needs the player's ATL engine: animation, or properties static placements lack (yzoom/rotate/xzoom scale)"""
    for k in walk(kids):
        if atl_dynamic(k.text): return True
        w = k.text.split()[0].rstrip(':') if k.text.split() else ''
        if ATL_WARPS.match(w) or w in ('pause', 'repeat', 'parallel', 'block') or re.fullmatch(r'\d*\.?\d+', w): return True
        if re.search(r'(?<![\w.])(rotate|yzoom|around|angle|radius|crop|size|xsize|ysize|xysize|xtile|ytile)\s', k.text + ' '): return True
        m = re.search(r'\bxzoom\s+(-?[\d.]+)', k.text)
        if m and abs(float(m.group(1))) != 1: return True
    return False

class Raw(int): pass             # an ATL value word that is an expression id (property flag 512), not float bits
def fbits(v): return int(v) if isinstance(v, Raw) else struct.unpack('<i', struct.pack('<f', float(v)))[0]

def atl_props(toks):
    """property tokens -> [(prop word, float)]"""
    sc = geom()[0]; out = []; i = 0
    def val(j):
        if j < len(toks) and toks[j] == '(':
            vals = []; j += 1
            while j < len(toks) and toks[j] != ')':
                if toks[j] != ',': vals.append(num(re.sub(r'absolute\((.*)\)', r'\1', toks[j])))
                j += 1
            return vals, j + 1
        return (num(toks[j]) if j < len(toks) else None), j + 1
    def pos(name, v):
        if not isinstance(v, (int, float)) or isinstance(v, bool): return
        rel = isinstance(v, float) and name in ('xpos', 'ypos', 'xanchor', 'yanchor', 'aroundx', 'aroundy', 'xsize', 'ysize', 'manchorx', 'manchory')
        out.append((APROP[name] | (256 if rel else 0), float(v) if rel else (v * sc if name in ('xpos', 'ypos', 'xoffset', 'yoffset', 'xanchor', 'yanchor', 'aroundx', 'aroundy', 'radius', 'xsize', 'ysize',
                                                                                              'zpos', 'perspective', 'mox', 'moy', 'moz', 'manchorx', 'manchory') else float(v))))
    while i < len(toks):
        k = toks[i]; v, j = val(i + 1)
        if k in ('xalign', 'yalign'): pos(k[0] + 'pos', float(v) if isinstance(v, (int, float)) else v); pos(k[0] + 'anchor', float(v) if isinstance(v, (int, float)) else v)
        elif k == 'align' and isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) for x in v):
            for a, x in zip('xy', v): pos(a + 'pos', float(x)); pos(a + 'anchor', float(x))
        elif k in ('xcenter', 'ycenter') and isinstance(v, (int, float)): pos(k[0] + 'pos', v); pos(k[0] + 'anchor', 0.5)
        elif k in ('pos', 'anchor', 'offset') and isinstance(v, list) and len(v) == 2:
            for a, x in zip('xy', v): pos(a + (k if k != 'offset' else 'offset'), x)
        elif k == 'rotate' and v is None and j - 1 < len(toks) and toks[j - 1] == 'None': pos('rotate', 0.0)   # no rotation
        elif k in ('xpos', 'ypos', 'xanchor', 'yanchor', 'xoffset', 'yoffset', 'zoom', 'xzoom', 'yzoom', 'alpha', 'rotate'): pos(k, v)
        elif k == 'around' and isinstance(v, list) and len(v) == 2:      # polar coordinates: centre (player: pos from angle/radius)
            pos('aroundx', v[0]); pos('aroundy', v[1])
        elif k in ('angle', 'radius', 'xtile', 'ytile'): pos(k, v)
        elif k in ('zpos', 'msx', 'msy', 'msz', 'mox', 'moy', 'moz', 'manchorx', 'manchory'): pos(k, v)
        elif k == 'zzoom': out.append((APROP['zzoom'], 1.0 if v else 0.0))
        elif k == 'perspective': pos('perspective', perspective_value(v))
        elif k == 'matrixtransform':
            m, j = matrix_value(toks, i + 1)
            if m is None: unsup('ATL matrixtransform (not a scale/offset matrix, ignored)', ' '.join(toks))
            else:
                for nm, x in m.items(): pos(nm, x)
        elif k == 'matrixanchor':
            m, j = matrix_anchor(toks, i + 1)
            if m is None: unsup('ATL matrixanchor (ignored)', ' '.join(toks))
            else:
                for nm, x in m.items(): pos(nm, x)
        elif k in ('size', 'xysize') and isinstance(v, list) and len(v) == 2:     # scale the (cropped) child to w x h
            pos('xsize', v[0]); pos('ysize', v[1])
        elif k in ('xsize', 'ysize'): pos(k, v if v is not None else 0)
        elif k in ('size', 'xysize', 'crop') and v is None and j - 1 < len(toks) and toks[j - 1] == 'None':   # reset
            if k == 'crop': out += [(APROP['cropw'], 0.0), (APROP['croph'], 0.0)]
            else: out += [(APROP['xsize'], 0.0), (APROP['ysize'], 0.0)]
        elif k == 'crop' and isinstance(v, list) and len(v) == 4 and all(isinstance(x, (int, float)) for x in v):
            for nm, x in zip(('cropx', 'cropy', 'cropw', 'croph'), v):     # floats <= 1: fractions of the child's size
                rel = isinstance(x, float) and abs(x) <= 1.0
                out.append((APROP[nm] | (256 if rel else 0), float(x) if rel else x * sc))
        elif k in ('circles', 'knot', 'clockwise', 'counterclockwise', 'crop', 'size', 'xsize', 'ysize', 'blur', 'matrixcolor', 'subpixel', 'transform_anchor', 'rotate_pad', 'additive', 'nearest', 'fit', 'xysize', 'mesh', 'shader', 'events'):
            unsup('ATL property ' + k + ' (ignored)', ' '.join(toks))
        i = j if j > i + 1 else i + 1
    return out

def atl_compile(kids, depth=0):
    """ATL block lines -> words (without A_END)"""
    out = []
    for ln in kids:
        toks = [t[1] for t in lex(ln.text) if t[0] != 'p' or t[1] in '(),']
        if not toks: continue
        w = toks[0].rstrip(':') if toks[0] != ':' else ''
        if ln.text.rstrip().endswith(':') and w in ('block', 'parallel'):
            body = atl_compile(ln.kids, depth + 1)
            out += [A_BLOCK if w == 'block' else A_PARALLEL, len(body)] + body
        elif w == 'repeat':
            n = num(toks[1]) if len(toks) > 1 else 0
            out += [A_REPEAT, int(n) if isinstance(n, int) else 0]
        elif w == 'pause' or re.fullmatch(r'\d*\.?\d+', w):
            v = num(toks[1] if w == 'pause' else w)
            out += [A_PAUSE, int((v or 0) * 1000)]
        elif ATL_WARPS.match(w) and atl_dynamic(ln.text):        # ease cup_speed xpos cup_positions_real[0]
            ws = atl_words(ln.text); d = num(ws[1]) if len(ws) > 1 else None
            if isinstance(d, (int, float)): dw = int(d * 1000); rest = ws[2:]
            else:
                before = LOG.get('expression', 0); e = compile_expr(ws[1]); rest = ws[2:]
                if LOG.get('expression', 0) != before: unsup('ATL interpolation (dynamic time)', ln.text); continue
                dw = -1 - e                       # duration: seconds from an expression (player)
            props = atl_props_dyn(rest)
            for k in ln.kids: props += atl_props_dyn(atl_words(k.text))
            wp = WARPERS.get(w, 1 if w.startswith('ease_') else 2 if w.startswith('easein') else 3 if w.startswith('easeout') else 0)
            out += [A_INTERP, wp, dw, len(props)] + [x for p_, v in props for x in (p_, fbits(v))]
        elif ATL_WARPS.match(w):
            if w == 'warp': unsup('ATL warp function (linear)', ln.text); toks = toks[1:]
            d = num(toks[1]) if len(toks) > 1 else None
            if not isinstance(d, (int, float)): unsup('ATL interpolation (dynamic time)', ln.text); continue
            props = atl_props(toks[2:])
            for k in ln.kids: props += atl_props([t[1] for t in lex(k.text) if t[0] != 'p' or t[1] in '(),'])
            wp = WARPERS.get(w, 1 if w.startswith('ease_') else 2 if w.startswith('easein') else 3 if w.startswith('easeout') else 0)
            out += [A_INTERP, wp, int(d * 1000), len(props)] + [x for p_, v in props for x in (p_, fbits(v))]
        elif w in G.atl_src and depth < 4 or atl_name(ln.text) in G.atl_src and depth < 4:
            out += [A_BLOCK, 0]; body = atl_compile(G.atl_src[atl_name(ln.text) or w], depth + 1); out[-1] = len(body); out += body
        elif w in G.transforms or w in BUILTIN_POS or (w == 'reset' and len(toks) == 1):
            src = G.transforms[atl_name(ln.text) or w] if w in G.transforms else BUILTIN_POS.get(w) or ATL_RESET
            props = atl_props([x for k, v in src.items() if k in APROP for x in (k, repr(v))])
            if props: out += [A_SET, len(props)] + [x for p_, v in props for x in (p_, fbits(v))]
        elif w == 'on' and not re.match(r'on\s+["\']?(hide|replaced)\b', ln.text):       # on show / replace: where it ends up
            q = getattr(G, 'quiet_atl', False); G.quiet_atl = True; src = atl_place(ln.kids, None); G.quiet_atl = q
            props = atl_props([x for k, v in src.items() if k in APROP for x in (k, repr(v))])
            if props: out += [A_SET, len(props)] + [x for p_, v in props for x in (p_, fbits(v))]
            unsup('ATL on (its end only)', ln.text)
        elif w in ('on', 'time', 'choice', 'function', 'contains', 'event', 'animation'):
            unsup('ATL ' + w + ' (skipped)', ln.text)
        elif toks[0][:1] in ('"', "'"):
            unsup('ATL displayable in transform (skipped)', ln.text)
        else:
            props = atl_props_dyn(atl_words(ln.text)) if atl_dynamic(ln.text) else atl_props(toks)
            if props: out += [A_SET, len(props)] + [x for p_, v in props for x in (p_, fbits(v))]
            elif w not in ('shader',) and not w.startswith('u_'): unsup('ATL statement ' + w, ln.text)
    return out

def atl_program(base, parts, late=False):
    """static placement dict + animated parts ([kids] lists) -> program id (deduplicated); late: a kind of program earlier
    converters did not make, its id is final after atl_finish"""
    words = []
    props = atl_props([x for k, v in (base or {}).items() if k in APROP for x in (k, repr(v))]) if base else []

    if base and base.get('xflip'): props.append((APROP['xzoom'], -1.0))
    if props: words += [A_SET, len(props)] + [x for p_, v in props for x in (p_, fbits(v))]
    for kids in parts:
        body = atl_compile(kids)
        words += [A_PARALLEL, len(body)] + body
    words.append(A_END)
    key = tuple(words)
    if late and key not in G.atl_idx: return ATL_LATE + G.__dict__.setdefault('atl_late', {}).setdefault(key, len(G.__dict__.get('atl_late', {})))
    if key not in G.atl_idx: G.atl_idx[key] = len(G.atl_words); G.atl_words.extend(words)
    return G.atl_idx[key]

def atl_finish():
    """the late programs after all others, their ids into the SHOWs that use them"""
    late = list(G.__dict__.get('atl_late', {}))
    for key in late:
        if key not in G.atl_idx: G.atl_idx[key] = len(G.atl_words); G.atl_words.extend(key)
    for at in G.__dict__.get('atl_late_at', []):
        k = -2 - G.code[at] - ATL_LATE if at < len(G.code) else -1
        if 0 <= k < len(late): G.code[at] = -2 - G.atl_idx[late[k]]

def at_call(at, src, named=False):
    """a Position(...) / Transform(...) call of an at list into `at`; False: it can't be read. G.at_old / at_new: what earlier converters
    made of the list (atl_old) and the ATL lines they didn't have"""
    pl = call_place(src)
    if pl is None: return False
    for k in ast.parse(src, mode='eval').body.keywords:         # (call_place leaves out what only a run knows)
        if k.arg in CALL_PLACE:
            try: ast.literal_eval(k.value)
            except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError): unsup('transform call argument (ignored)', src); break
    more = call_lines(src) if src.startswith('Transform') else []
    if G.last_anim:             # after a moving transform: what the call sets holds, whatever that one does
        more = [Line(0, '%s %r' % (k, v), 0, '') for k, v in pl.items() if k in ('xpos', 'ypos', 'xanchor', 'yanchor')] + more
    if not named: G.at_old.update(pl)
    for k in ('xoffset', 'yoffset'):                # (nested offsets add up)
        if k in pl: pl[k] += at.get(k, 0)
    at.update(pl)
    if more: G.last_anim.append(more); G.at_new.append(more)
    if more or named: G.at_late = True
    return True

def at_partial(at): return bool(at) and (any(k not in at for k in ('xpos', 'ypos', 'xanchor', 'yanchor')) or any(k in at for k in Z3D))
def atl_old():
    """an at list that is read better now: the program earlier converters made of it keeps its place in the list, for the saves of those before it"""
    parts = [p for p in G.last_anim if not any(p is n for n in G.at_new)]
    if parts or at_partial(G.at_old):
        log = dict(LOG); atl_program(G.at_old, parts); LOG.clear(); LOG.update(log)       # (what it leaves out is reported once)


def geom():
    """game screen -> PSP: scale (fits 480x272, aspect kept), scaled size, centred offsets (pillar/letterbox)"""
    if NATIVE: return 1.0, G.screen_w, G.screen_h, 0, 0
    sc = min(SW / G.screen_w, SH / G.screen_h)
    W, H = int(round(G.screen_w * sc)), int(round(G.screen_h * sc))
    return sc, W, H, (SW - W) // 2, (SH - H) // 2

def place_id(p):
    if p is None: return -1
    q = dict(BUILTIN_POS['default']); q.update(p)
    sc, W, H, ox, oy = geom()
    def px(v, full, orig): return int(round(v * full)) if isinstance(v, float) else int(round(v * sc))
    rec = (px(q['xpos'], W, G.screen_w) + int(round(q.get('xoffset', 0) * sc)) + ox,
           int(round(float(q['xanchor']) * 1000)) if isinstance(q['xanchor'], float) else 0,
           px(q['ypos'], H, G.screen_h) + int(round(q.get('yoffset', 0) * sc)) + oy,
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
            m = re.fullmatch(r'(.+?)@(\d+(?:\.\d+)?)', stem)      # Ren'Py 8 oversampling: name@2.png = "name", half size
            if m and float(m.group(2)) > 0:
                G.images.setdefault(tuple(m.group(1).split()), 'Transform(%r, zoom=%r)' % (n, round(1 / float(m.group(2)), 6)))
                continue
            G.images.setdefault(tuple(stem.split()), repr(n))

def disp_file(disp, depth=0):
    """displayable expression -> ('file', vfs name) | ('solid', rgba) | None, within IMG.counted's work limits"""
    if disp is None or depth > 8: return None
    return IMG.counted(lambda: disp_file_(disp, depth), disp)

def disp_file_(disp, depth):
    d = disp.strip()
    if d == 'None' or re.match(r'Null\(', d): return None          # draws nothing, nothing to report
    if d.startswith('__atl__'):
        dt = atl_dyntext(G.atlimg[int(d[7:])])
        if dt: return ('dyntext', dt)
        sw = atl_dynfile(int(d[7:]), depth)
        return sw if sw else ('atlimg', int(d[7:]))
    if d.isidentifier() and isinstance(G.defines.get(d), str) and depth < 5:       # a variable of init python holding moving particles
        try: call = ast.parse(G.defines[d].strip(), mode='eval').body
        except SyntaxError: call = None
        if isinstance(call, ast.Call) and IMG.is_particles(ast.unparse(call.func)): return disp_file(ast.unparse(call), depth + 1)
    if d.startswith(('"', "'")):
        s = pystr(d)
        if s.startswith('#'): return ('solid', hexcolor(s))
        n = VFSI.find(s, ('', 'images/'))
        if n: return ('file', n)
        ref = tuple(s.split())
        if ref in G.images: return disp_file(G.images[ref], depth + 1)
        if ref and ref[0] in G.layered:
            r = IMG.layered_file(ref, depth)
            if r: return r
            unsup('image refers to layeredimage', d); return None
        if '[' in s:
            r = IMG.pattern_images(s, depth)
            if r: return r
        unsup('image file missing', d); return None
    m = re.match(r'(Solid|Color)\(\s*([\'"][^\'"]+[\'"])', d)
    if m and not re.search(r'\b(xsize|ysize|xysize)\s*=', d): return ('solid', hexcolor(pystr(m.group(2))))   # sized: IMG.sized_solid
    m = re.match(r'(Image|im\.Image)\(\s*([\'"][^\'"]+[\'"])', d)
    if m: return disp_file(m.group(2), depth + 1)
    try: call = ast.parse(d, mode='eval').body
    except SyntaxError: call = None
    if isinstance(call, ast.Call):
        fname = ast.unparse(call.func)
        if fname == 'ConditionSwitch':      # pick the branch the converter's known values select
            a = call.args
            pairs = [(ast.unparse(a[i]) if not isinstance(a[i], ast.Constant) else a[i].value, a[i + 1]) for i in range(0, len(a) - 1, 2)]
            for k, (cond, disp_node) in enumerate(pairs):
                v = static_eval(cond, runtime=not getattr(G, 'assets_phase', False))
                if v is None:      # decided at run time: the player evaluates the conditions (CSW1 section)
                    sw = cswitch(pairs[k:], depth)
                    if sw is not None: return sw
                    # fixed choice (pictures rendered at convert time): the catch-all branch when there is one (an
                    # else-like condition: True / only != and 'not in' tests), else the first
                    rest = pairs[k:]
                    pick = next((p for p in rest if catch_all(p[0])), rest[0])
                    unsup('ConditionSwitch condition unknown (catch-all or first branch used)', cond)
                    return disp_file(ast.unparse(pick[1]), depth + 1)
                if v: return disp_file(ast.unparse(disp_node), depth + 1)
            return disp_file(ast.unparse(pairs[-1][1]), depth + 1) if pairs else None
        if fname == 'Text' and call.args and not isinstance(call.args[0], ast.Constant):
            dt = dyn_text(call)
            if dt: return ('dyntext', dt)
        if fname == 'Text' and call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str) \
                and not re.search(r'\[[A-Za-z_]', call.args[0].value) \
                and (d in G.__dict__.get('text_imgs', {}) or not getattr(G, 'assets_phase', False)):
            ti = G.__dict__.setdefault('text_imgs', {})    # a literal Text picture: rendered at convert time (image ATL path)
            if d not in ti:
                G.atlimg.append([Line(0, d, 0, 'Text image')]); ti[d] = len(G.atlimg) - 1
            return ('atlimg', ti[d])
        r = IMG.disp_extra(call, depth)      # recoloured pictures, Composite / Fixed groups, zoomed pictures
        if r: return r
        if fname in ('At', 'Transform') and call.args:     # transforms (shaders, distortion) dropped: plain child
            if len(call.args) > 1 or call.keywords:
                names = [ast.unparse(a) for a in call.args[1:]]
                shader_only = not call.keywords and all(n in G.transforms and not G.transforms[n] and n not in G.atl_src
                                                        for n in names)
                unsup('At() shader transform dropped (plain image)' if shader_only
                      else 'At()/Transform() transform dropped', d)
            return disp_file(ast.unparse(call.args[0]), depth + 1)
        if fname == 'Movie':
            kw = {k.arg: k.value for k in call.keywords}
            ch = kw.get('channel')
            if 'play' not in kw and isinstance(ch, ast.Constant) and ch.value in getattr(G, 'channel_movies', {}):
                # Movie(channel=X) without a file: the game starts it with Play(X, file) (a screen's on "show")
                kw['play'] = ast.Constant(G.channel_movies[ch.value])
            if 'play' in kw and isinstance(kw['play'], ast.Constant):
                n = VFSI.find(kw['play'].value, ('', 'images/'))
                side = isinstance(kw.get('side_mask'), ast.Constant) and kw['side_mask'].value
                loop = not (isinstance(kw.get('loop'), ast.Constant) and kw['loop'].value is False)
                if n:
                    if not MOVIES: unsup('Movie shown as a still frame', d)
                    return ('movie', (n, bool(side), loop))
            unsup('Movie without file', d); return None
    fn = re.match(r'([\w.]+)\(', d)
    unsup('displayable ' + (fn.group(1) if fn else d[:20]), d)
    n = template_picture(call) if isinstance(call, ast.Call) else None
    m = re.search(r'[\'"]([^\'"]+\.(?:png|jpg|jpeg|webp))[\'"]', d)   # degrade: first image file mentioned
    if n or m: return disp_file(repr(n or m.group(1)), depth + 1)
    for n in named_pictures(call) if G.__dict__.get('in_layer') and isinstance(call, ast.Call) else ():      # (elsewhere a named picture may be a mask or a border)
        f = disp_file(repr(n), depth + 1)
        if f is not None: return f
    return None

def named_pictures(call):
    """the image names among a game's own displayable's texts, last one first: WhileSpeaking("noah", "n_speak", "noah_mouth"):
    the picture at rest comes after the moving one"""
    fn = ast.unparse(call.func)
    if fn in IMG.DISPLAYABLES or IMG.is_particles(fn): return []        # (Ren'Py's own: read above or not drawn)
    s = [(a.lineno, a.col_offset, a.value) for a in ast.walk(call) if isinstance(a, ast.Constant) and isinstance(a.value, str)]
    return list(dict.fromkeys(v for _l, _c, v in sorted(s, reverse=True) if image_name(v)))[:3]

def template_picture(call):
    """a game's own displayable that builds its picture names from a pattern and its other arguments, like the blinking
    eyes EasyBlink(path="eyes_{img}", img="normal", ...): the picture the pattern gives (drawn still), else None"""
    kw = {k.arg: k.value.value for k in call.keywords if k.arg and isinstance(k.value, ast.Constant) and (isinstance(k.value.value, str) and len(k.value.value) <= 256 or isinstance(k.value.value, int) and abs(k.value.value) <= IMG.MAX_NUM)}
    for s in [a.value for a in call.args if isinstance(a, ast.Constant)] + list(kw.values()):
        if not isinstance(s, str) or not re.search(r'\{\w+\}', s): continue
        if len(s) > 256: continue
        n = re.sub(r'\{(\w+)\}', lambda m: str(kw.get(m.group(1), m.group(0))), s)
        if n != s and '{' not in n and (VFSI.find(n, ('', 'images/')) or tuple(n.split()) in G.images): return n
    return None

def catch_all(cond):
    """a ConditionSwitch condition that holds for 'every other case': True, or only != / not in / not tests"""
    if cond is True or str(cond).strip() in ('True', '1', 'else'): return True
    try: t = ast.parse(str(cond), mode='eval').body
    except SyntaxError: return False
    cmps = [n for n in ast.walk(t) if isinstance(n, ast.Compare)]
    return bool(cmps) and all(isinstance(op, (ast.NotEq, ast.NotIn, ast.IsNot)) for c in cmps for op in c.ops) \
        and not any(isinstance(n, ast.BoolOp) and isinstance(n.op, ast.Or) for n in ast.walk(t))

ATL_DISP = re.compile(r'''^(?:"|'|[A-Za-z_][\w.]*\()''')
def atl_dyntext(kids):
    """an image ATL block whose only displayable is Text(<expression>) -> (template sid, px*10, ABGR colour,
    anchor x/y per mille) for a picture the player draws from its font at run time (dynamic text: the answer cards
    of a minigame); None otherwise"""
    disp = []; zoom = [1.0]; props = {}
    def scan(ks, top):
        for k in ks:
            t = k.text.strip(); w = t.split(None, 1)[0].rstrip(':') if t else ''
            if w == 'contains': scan(k.kids, False); continue
            if w in ('block', 'parallel', 'choice', 'on', 'function'): return None
            if w in ('repeat', 'pause') or re.fullmatch(r'\d*\.?\d+', w): continue      # (a jitter loop: drawn still)
            if ATL_DISP.match(t) and not re.match(r'(linear|ease\w*|warp)\b', t):
                m = re.match(r'(Text\(.*\))(.*)$', t)
                disp.append(m.group(1) if m else t)
                rest = m.group(2) if m else ''
            else: rest = t
            for m in ATL_PROPS.finditer(rest):
                if m.group(1) == 'zoom': zoom[0] *= float(m.group(2))
                elif top: props.setdefault(m.group(1), float(m.group(2)))
        return True
    if scan(kids, True) is None or len(disp) != 1: return None
    try: call = ast.parse(disp[0], mode='eval').body
    except SyntaxError: return None
    return dyn_text(call, zoom[0], props)

def dyn_path(expr):
    """'dir/name ' + str(n) + '.png' -> [(condition source, file name)] for every game file the pattern matches"""
    try: e = ast.parse(expr.strip(), mode='eval').body
    except SyntaxError: return None
    parts = []
    def flat(n):
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add): flat(n.left); flat(n.right)
        else: parts.append(n)
    flat(e)
    var = [p for p in parts if not (isinstance(p, ast.Constant) and isinstance(p.value, str))]
    if len(parts) < 2 or len(var) != 1: return None
    i = parts.index(var[0]); v = var[0]
    while isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in ('str', 'unicode') and len(v.args) == 1: v = v.args[0]
    pre = ''.join(p.value for p in parts[:i]); suf = ''.join(p.value for p in parts[i + 1:])
    out = []
    for d0 in ('', 'images/'):
        lo = (d0 + pre).lower(); ls = suf.lower()
        for n in VFSI.names():
            nl = n.lower()
            if nl.startswith(lo) and nl.endswith(ls) and len(nl) > len(lo) + len(ls):
                mid = n[len(lo):len(n) - len(ls)]
                if '/' in mid: continue
                val = int(mid) if re.fullmatch(r'-?\d+', mid) else mid
                out.append(('%s == %r' % (ast.unparse(v), val), n))
        if out: break
    return out[:64] or None

def atl_dynfile(idx, depth):
    """an image ATL block showing a picture whose file name is built from a variable ("rorschach " + str(n) + ".png")
    -> a run-time switch over the matching files, each a copy of the block with that file"""
    if getattr(G, 'assets_phase', False): return None
    cache = G.__dict__.setdefault('dynfile', {})
    if idx in cache: return cache[idx]
    cache[idx] = None
    kids = G.atlimg[idx]
    for k in walk(kids):
        t = k.text.strip()
        if not re.match(r'''^["'].*["']\s*\+|^str\(''', t) or '+' not in t: continue
        alts = dyn_path(t)
        if not alts: continue
        pairs = []
        for cond, name in alts:
            def copy(ls):
                out = []
                for l in ls:
                    nl = Line(l.ind, repr(name) if l is k else l.text, l.no, l.file); nl.kids = copy(l.kids); out.append(nl)
                return out
            G.atlimg.append(copy(kids))
            pairs.append((cond, ast.Name('__atl__%d' % (len(G.atlimg) - 1), ast.Load())))
        cache[idx] = cswitch(pairs, depth)
        return cache[idx]
    return None

def dyn_text(call, zoom=1.0, props={}):
    if not (isinstance(call, ast.Call) and ast.unparse(call.func) == 'Text' and call.args) or isinstance(call.args[0], ast.Constant): return None
    e = call.args[0]
    while isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in ('str', 'unicode', '_', '__') and len(e.args) == 1: e = e.args[0]
    before = LOG.get('expression', 0); eid = compile_expr(ast.unparse(e))
    if LOG.get('expression', 0) != before: return None
    kw = {k.arg: k.value for k in call.keywords}
    size = kw.get('size'); size = size.value if isinstance(size, ast.Constant) and isinstance(size.value, (int, float)) else num_define('gui.text_size', 22)
    col = kw.get('color'); col = ast.unparse(col) if col is not None else G.defines.get('gui.text_color')
    cv_ = None
    for _ in range(4):              # a literal, or a define naming one (gui.text_color)
        if col is None: break
        try: cv_ = ast.literal_eval(col); break
        except Exception: col = G.defines.get(col.strip())
    rgba = hexcolor(cv_) if isinstance(cv_, str) and cv_.startswith('#') else 0xffffffff
    ax = props.get('xanchor', props.get('xalign', 0.5)); ay = props.get('yanchor', props.get('yalign', 1.0))
    px10 = int(round(size * zoom * geom()[0] * 10))
    return (G.s('\x01e%d\x02' % eid), px10, rgba, int(round(ax * 1000)), int(round(ay * 1000)))

def cswitch(pairs, depth):
    """ConditionSwitch branches -> ('cswitch', index): [(expr id, file id)], the player picks the first true one"""
    if getattr(G, 'assets_phase', False): return None     # (pre-rendered pictures: no new file entries now)
    rows = []; drawn = False
    for cond, node in pairs:
        f = disp_file(ast.unparse(node), depth + 1)      # (a branch that is itself a switch: the player follows the chain)
        drawn = drawn or f is not None; f = f or IMG.null_file()       # Null(), or a picture that can't be drawn: nothing there
        try:
            tree = ast.parse(str(cond), mode='eval').body
            out = []; emit_e(tree, out); out.append(E_END)
        except Exception:
            return None
        e = len(G.exprs); G.exprs.extend(out)
        rows.append((e, file_id(*f)))
    if not drawn: return None
    sw = G.__dict__.setdefault('cswitches', [])
    key = tuple(rows)
    idx = G.__dict__.setdefault('cswitch_idx', {})
    if key not in idx: idx[key] = len(sw); sw.append(rows)
    return ('cswitch', idx[key])

def static_eval(cond, runtime=False):
    """evaluate a condition from --set overrides and default/define literals; None = unknown. runtime: game
    variables (default / assigned, persistent) count as unknown — they change while the game runs; only --set
    values and define constants are known (ConditionSwitch pictures decided by the player)"""
    if isinstance(cond, bool): return cond
    try: tree = ast.parse(str(cond), mode='eval').body
    except SyntaxError: return None
    def val(n):
        if isinstance(n, ast.Constant): return n.value
        if isinstance(n, (ast.Name, ast.Attribute)):
            nm = ast.unparse(n)
            if nm in ('True', 'False', 'None'): return {'True': True, 'False': False, 'None': None}[nm]
            if runtime and nm not in G.overrides and nm in G.vars: raise KeyError(nm)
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

def src_ops(im, ops):
    """the picture ops of a file src that work in the picture's own pixels: im.Crop (past its edges = transparent) and
    AlphaMask (IMG.mask_file: the mask's alpha or red channel, scaled and placed; past the mask's edges = 0)"""
    for o in ops:
        if o[0] == 'crop': im = im.crop((int(o[1]), int(o[2]), int(o[1] + o[3]), int(o[2] + o[4])))
        elif o[0] == 'soft':                # what Ren'Py's im.FactorScale does to soft edges (flakesim.Pic): colours and opacity times the opacity
            a = im.getchannel('A'); im = Image.merge('RGBA', [ImageChops.multiply(c, a) for c in im.split()])
        elif o[0] == 'mask':
            name, kx, ky, x, y, chan, inv = o[1:]
            m = open_picture(VFSI.read(name), name).convert('RGBA').getchannel(chan)
            w, h = max(1, round(m.width * kx)), max(1, round(m.height * ky)); full = Image.new('L', im.size, 0)
            if w > 2 * im.width + 4096 or h > 2 * im.height + 4096:         # a mask blown up far past the picture: only what lies on it
                x0, y0, x1, y1 = max(0, round(x)), max(0, round(y)), min(im.width, round(x) + w), min(im.height, round(y) + h)
                if x1 > x0 and y1 > y0:
                    box = [(x0 - round(x)) * m.width / w, (y0 - round(y)) * m.height / h, (x1 - round(x)) * m.width / w, (y1 - round(y)) * m.height / h]
                    full.paste(m.resize((x1 - x0, y1 - y0), Image.LANCZOS, box=box), (x0, y0))
            else:
                if (kx, ky) != (1.0, 1.0): m = m.resize((w, h), Image.LANCZOS)
                full.paste(m, (round(x), round(y)))
            if inv: full = full.point(lambda v: 255 - v)
            im = im.copy(); im.putalpha(ImageChops.multiply(im.getchannel('A'), full))
    return im

def src_picture(src):
    """a file src (a name, or ('img', name, -1, zoom[, ops])) as an RGBA picture in game pixels"""
    if isinstance(src, str): return open_picture(VFSI.read(src), src).convert('RGBA')
    zx, zy = src[3] if isinstance(src[3], tuple) else (src[3], src[3]); ops = src[4] if len(src) > 4 else ()
    im = src_ops(open_picture(VFSI.read(src[1]), src[1]).convert('RGBA'), ops)
    if (abs(zx), abs(zy)) != (1, 1): im = im.resize((max(1, round(im.width * abs(zx))), max(1, round(im.height * abs(zy)))), Image.LANCZOS)
    if zx < 0: im = im.transpose(Image.FLIP_LEFT_RIGHT)
    if zy < 0: im = im.transpose(Image.FLIP_TOP_BOTTOM)
    return bake_ops(im, ops)

def bake_ops(im, ops):
    """picture ops of a file src (initimg.bake_ops): ColorizeMatrix (Ren'Py 00matrixcolor: c' = black + c * (white -
    black) per channel, alpha kept) and quarter turns clockwise, padded to the diagonal square (rotate_pad)"""
    import math
    for o in ops:
        if o[0] == 'cm':
            lo, hi = hexcolor(o[1]), hexcolor(o[2])
            ch = list(im.split())
            for i in range(3):
                a, b = lo >> (8 * i) & 255, hi >> (8 * i) & 255
                ch[i] = ch[i].point(lambda v, a=a, b=b: a + (v * (b - a) + 127) // 255)
            im = Image.merge('RGBA', ch)
        elif o[0] == 'm':                   # im.MatrixColor (4 x 5, offsets in 0..1; the alpha row too)
            x = np.asarray(im.convert('RGBA'), np.float32); m = np.array(o[1:], np.float32).reshape(4, 5)
            im = Image.fromarray(np.clip(x @ m[:, :4].T + m[:, 4] * 255 + 0.5, 0, 255).astype(np.uint8), 'RGBA')
        elif o[0] == 'rot':
            im = im.rotate(-90 * o[1], expand=True)
            d = int(math.ceil(math.hypot(im.width, im.height)))
            pad = Image.new('RGBA', (d, d), (0, 0, 0, 0)); pad.paste(im, ((d - im.width) // 2, (d - im.height) // 2)); im = pad
    return im

def who_color():
    """style say_label's colour (name of a Character without a color; gui.text_properties("name", accent=True)
    gives gui.accent_color), as Character colours (hexcolor), or None"""
    c = style_color('say_label')
    return hexcolor(c) if c else None

def style_color(name):
    """a text style's colour '#...' (its own `color`, or what gui.text_properties(kind[, accent=True]) gives), or None"""
    if not SCR.STYLES: return None
    c = None
    for sn in SCR.style_chain(name):              # base first: the most derived setting wins
        for k, v in SCR.STYLES.get(sn, {}).get('props', []):
            if k == 'color': c = SCR.try_sval(v)
            m = re.match(r'gui\.text_properties\s*\(\s*[\'"](\w+)[\'"]', v) if k == 'properties' else None
            if m:          # (the lexer spaces the call out: screens.style_props' own pattern doesn't see it)
                acc = re.search(r'accent\s*=\s*True', v)
                for cand in ('gui.%s_text_color' % m.group(1), 'gui.accent_color' if acc else 'gui.text_color'):
                    if cand in G.defines: c = SCR.try_sval(cand); break
    return c if isinstance(c, str) and c.startswith('#') else None

def link_color():
    """style hyperlink_text's colour (0xRRGGBBAA) or None"""
    if not SCR.STYLES: return None
    if 'link_color' not in G.__dict__:
        c = style_color('hyperlink_text')
        G.link_color = hexcolor_rgba(c) if c else None
    return G.link_color

def hexcolor_rgba(s):
    """'#rgb[a]' / '#rrggbb[aa]' -> 0xRRGGBBAA (markup order)"""
    v = hexcolor(s.strip())
    return (v & 0xff) << 24 | (v >> 8 & 0xff) << 16 | (v >> 16 & 0xff) << 8 | (v >> 24 & 0xff)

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

def alias_images(b, a):
    """`show a as b`: tag b also gets every picture of tag a as variant "a ..." (also when b was built already)"""
    new = [(name, d) for name, d in list(G.images.items()) if name[0] == a and (b,) + name not in G.images]
    for name, d in new:
        G.images[(b,) + name] = d
        if b in G.tagidx and b not in G.layered:
            f = disp_file(d)
            if f is not None: G.tags[G.tagidx[b]]['ent'].append((G.s(' '.join(name)), 0, file_id(*f), 0))

def tag_id(tag):
    if tag in G.tagidx: return G.tagidx[tag]
    tid = len(G.tags); G.tagidx[tag] = tid
    ent = []   # (attr sid or -1, group, file id, default)
    cond = []  # (entry index, if_all, if_any, if_not attribute sids): layers drawn only when these hold
    if tag in G.layered:
        lz = layered_zoom(tag); lo = layered_offset(tag)
        lay = G.layered[tag]
        for (a, grp, d, dflt, props) in lay:
            f = layer_file(d, props)
            z = lz * props.get('zoom', 1.0)
            if f is not None and abs(z - 1.0) > 1e-6:     # (a layer kind zoom_file can't scale: drawn unzoomed, reported)
                f = IMG.zoom_layer(f, z) or (unsup('layeredimage zoom: layer kept unzoomed', '%s %s' % (tag, a or d)) or f)
            dx, dy = props.get('xoffset', 0.0) * lz + lo[0], props.get('yoffset', 0.0) * lz + lo[1]
            if f is not None and (dx or dy): f = IMG.shift_file(f, dx, dy)
            if f is None:
                if a is None: continue
                f = IMG.null_file()         # `attribute towel null`: still an attribute (replaces its group's others, conditions see it)
            if any(props.get(k) for k in ('if_all', 'if_any', 'if_not')):
                cond.append((len(ent),) + tuple([G.s(x) for x in props.get(k, ())] for k in ('if_all', 'if_any', 'if_not')))
            ent.append((G.s(a) if a else -1, grp, file_id(*f), int(dflt)))
        known = {x[0] for x in lay if x[0]}
        for x in sorted({n for p in lay for k in ('if_all', 'if_any', 'if_not') for n in p[4].get(k, ())} - known):
            ent.append((G.s(x), -1, file_id(*IMG.null_file()), 0))   # a condition's attribute no layer declares: shown, draws nothing
    else:
        for name, d in G.images.items():
            if name[0] != tag: continue
            f = disp_file(d)
            if f is None: continue
            ent.append((G.s(' '.join(name[1:])), 0, file_id(*f), 0))
    if not ent: unsup('unknown image tag', tag)
    if len(ent) > 65535: unsup('image tag over 65535 variants (rest dropped)', tag); ent = ent[:65535]
    G.tags.append(dict(name=tag, layered=int(tag in G.layered), ent=ent, cond=cond))
    return tid

BUILTIN_IMAGES = {('black',): "Solid('#000')", ('white',): "Solid('#fff')"}

# ----------------------------------------------------------------------------------------------- expressions
E_INT, E_VAR, E_STR, E_BIN, E_NOT, E_NEG, E_END, E_RAND, E_CHOICE = 1, 2, 3, 4, 5, 6, 0, 7, 8
# lists / sets / dicts (values of game variables): literal, membership, len, item, in-place edits
E_LIST, E_DICT, E_IN, E_LEN, E_INDEX, E_APPEND, E_REMOVE, E_CLEAR, E_SETITEM, E_ADD = 9, 10, 11, 12, 13, 14, 15, 16, 17, 18
E_PLAYING = 19        # renpy.music.is_playing(channel): 0 music, 2 voice (talking mouths in ConditionSwitch pictures)
E_TIME, E_SHUFFLE, E_PICK, E_FLT, E_SCRSHOWN = 20, 21, 22, 23, 24   # E_SCRSHOWN name: renpy.get_screen("name") shown (0/1)   # E_FLT bits: a float (type 4); time.time() (whole seconds), random.shuffle(list) in place, random.choice(list)
# classes and objects (pycompile.py, player pyobj.c): copy, frame local, attributes, calls, isinstance, slices, lazy if-else
E_LOC, E_GETATTR, E_SETATTR, E_NEW, E_CALL, E_MCALL, E_ISINST, E_HASATTR, E_SLICE, E_CLASS, E_TYPEIS, E_LISTOF, \
    E_GETATTRD, E_JF, E_JMP = range(25, 40)
# round 2 (pycompile.py "round 2", player pyobj.c): run-time strings, attributes by name, comprehensions, list builtins
E_STROF, E_INTOF, E_FLTOF, E_CAT, E_FMT, E_GETATTRN, E_SETATTRN, E_STORE, E_ITER, E_CAPPEND, E_CSET, E_CEND, E_AGG, \
    E_INFOCUS, E_RUNACT = range(40, 55)
E_MEASURE, E_NONE, E_AUDPOS, E_COPY = 55, 56, 57, 58   # E_AUDPOS: channel name -> renpy.music.get_pos (seconds or None); E_COPY: dict(x)
# E_NONE: Python's None (player VT_NONE). E_MEASURE: renpy.render(<Text / TextButton / VBox ...>, w, h, st, at).get_size(): a synthetic screen measured (pycompile)
RANDOM_FN = ('renpy.random.', 'random.')
BINOPS = {ast.Add: 1, ast.Sub: 2, ast.Mult: 3, ast.Div: 4, ast.FloorDiv: 14, ast.Mod: 5, ast.Eq: 6, ast.NotEq: 7, ast.Lt: 8,
          ast.LtE: 9, ast.Gt: 10, ast.GtE: 11, ast.And: 12, ast.Or: 13, ast.Is: 6, ast.IsNot: 7,
          ast.BitAnd: 17, ast.BitOr: 18, ast.BitXor: 19}       # (17-19: ints / bools; players before 2026-12-05 give 0)

def var_id(name):
    if name not in G.vars: G.vars[name] = None
    return list(G.vars).index(name)

def compile_expr(src, extra=None):
    try:
        tree = PY.Py2Names().visit(ast.parse(src.strip(), mode='eval').body)
        out = []; emit_e(tree, out); out += (extra or []) + [E_END]
    except Exception as e:
        unsup('expression', src); out = [E_INT, 0, E_END]
    i = len(G.exprs); G.exprs.extend(out); return i

RENPY_VERSION = {}
def renpy_version(gdir):
    """the game's Ren'Py version, read as text from renpy/vc_version.py + renpy/__init__.py next to the game folder
    (distributed games; the SDK one level up): renpy.version_string / version_only / version_name / version_tuple"""
    v = name = None; tup = None
    for d in (gdir.parent / 'renpy', gdir.parent.parent / 'renpy'):
        if not d.is_dir(): continue
        for f in ('vc_version.py', '__init__.py'):
            p = d / f
            if not p.is_file(): continue
            t = p.read_text('utf-8', 'replace')
            m = re.search(r'''^version\s*=\s*['"](\d[\d.]*)['"]''', t, re.M)
            if m and not v: v = m.group(1)
            m = re.search(r'''^version_name\s*=\s*['"]([^'"]*)['"]''', t, re.M)
            if m and not name: name = m.group(1)
            m = re.search(r'^vc_version\s*=\s*(\d+)', t, re.M)
            if m: tup = (tup or ()) + (('vc', m.group(1)),)
            m = re.search(r'^version_tuple\s*=\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)', t, re.M)
            if m and not v: v = '.'.join(m.groups()) + ('.' + dict(tup)['vc'] if tup and 'vc' in dict(tup) else '')
        if v: break
    RENPY_VERSION['renpy.license'] = ''       # Ren'Py's own license text: empty unless the game sets it
    if not v: return
    RENPY_VERSION.update({'renpy.version_only': v, 'renpy.version_string': "Ren'Py " + v, 'renpy.version_name': name or ''})

def emit_e(n, out):
    if isinstance(n, ast.Name) and n.id == '_last_say_what': out.append(E_NONE); return     # (Ren'Py's last said text: the say screen's `what` stands for it)
    # (Py2Names turns renpy.version_string into a dotted Name)
    if RENPY_VERSION and isinstance(n, (ast.Attribute, ast.Name)) and ast.unparse(n).startswith('config.') and \
            (G.defines.get(ast.unparse(n)) or '').strip() in RENPY_VERSION:          # define config.version = renpy.version_string
        out += [E_STR, G.s(RENPY_VERSION[G.defines[ast.unparse(n)].strip()])]; return
    if RENPY_VERSION and isinstance(n, (ast.Attribute, ast.Name)) and ast.unparse(n) in RENPY_VERSION: out += [E_STR, G.s(RENPY_VERSION[ast.unparse(n)])]; return
    if RENPY_VERSION and isinstance(n, ast.Call) and ast.unparse(n.func) == 'renpy.version' and not n.args and not n.keywords:
        out += [E_STR, G.s(RENPY_VERSION['renpy.version_string'])]; return
    if PY.emit_more(n, out): return
    if isinstance(n, (ast.Name, ast.Attribute, ast.Call, ast.IfExp)) or (isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice)):
        if PY.emit_obj(n, out): return
    if isinstance(n, ast.Constant):
        v = n.value
        if isinstance(v, bool) or isinstance(v, int): out += [E_INT, int(v)]
        elif v is None: out += [E_NONE]
        elif isinstance(v, str): out += [E_STR, G.s(v)]
        elif isinstance(v, float): out += [E_FLT, fbits(v)]
        else: raise ValueError
    elif isinstance(n, ast.Call) and (isinstance(n.func, ast.Name) and n.func.id in ('_', '__', '_p') or
                                      ast.unparse(n.func) == 'renpy.translate_string') and len(n.args) == 1:
        emit_e(n.args[0], out)          # (no translations: the text itself)
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.get_screen', 'renpy.showing') and n.args and \
            isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str) and \
            (ast.unparse(n.func) == 'renpy.get_screen' or n.args[0].value in SCR.SCREENS):
        nm = n.args[0].value
        if nm in SCR.SCREENS: out += [E_SCRSHOWN, G.s(nm)]      # by name (no nested screen compile)
        else: out += [E_INT, 0]
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.music.is_playing', 'renpy.sound.is_playing'):
        ch = n.args[0].value if n.args and isinstance(n.args[0], ast.Constant) else ('sound' if 'sound' in ast.unparse(n.func) else 'music')
        out += [E_PLAYING, {'music': 0, 'voice': 2}.get(ch, 0)]
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.music.get_pos', 'renpy.sound.get_pos') and len(n.args) + len(n.keywords) <= 1:
        ch = n.args[0] if n.args else n.keywords[0].value if n.keywords else ast.Constant('sound' if 'sound' in ast.unparse(n.func) else 'music')
        emit_e(ch, out); out.append(E_AUDPOS); G.fmt9 = True
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.random.random', 'random.random') and not n.args:
        out += [E_INT, 0, E_INT, 0xFFFFFF, E_RAND, E_FLT, fbits(16777216.0), E_BIN, 4]
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.random.uniform', 'random.uniform') and len(n.args) == 2 and not any(isinstance(x, ast.Call) for x in ast.walk(n.args[0])):      # (its first argument is written twice)
        a, b_ = n.args; emit_e(ast.BinOp(a, ast.Add(), ast.BinOp(ast.BinOp(b_, ast.Sub(), a), ast.Mult(), ast.Call(n.func.value and ast.Attribute(n.func.value, 'random'), [], []))), out)
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.in_rollback', 'renpy.is_skipping', 'renpy.mobile', 'renpy.predicting', 'renpy.is_init_phase',
                                                            'renpy.android', 'renpy.ios', 'renpy.emscripten') and not n.args:
        out += [E_INT, 0]          # no rollback on the PSP; not a phone / browser
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.random.randint', 'random.randint') and len(n.args) == 2:
        emit_e(n.args[0], out); emit_e(n.args[1], out); out.append(E_RAND)
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.random.randrange', 'random.randrange') and 1 <= len(n.args) <= 2:
        if len(n.args) == 1: out += [E_INT, 0]
        else: emit_e(n.args[0], out)
        emit_e(n.args[-1], out); out += [E_INT, 1, E_BIN, 2, E_RAND]
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.random.choice', 'random.choice') and len(n.args) == 1 and isinstance(n.args[0], (ast.List, ast.Tuple)) and n.args[0].elts:
        for e in n.args[0].elts: emit_e(e, out)
        out += [E_CHOICE, len(n.args[0].elts)]
    elif isinstance(n, ast.Call) and ast.unparse(n.func) in ('renpy.random.choice', 'random.choice') and len(n.args) == 1:
        emit_e(n.args[0], out); out.append(E_PICK)
    elif isinstance(n, ast.Call) and ast.unparse(n.func) == 'time.time' and not n.args:
        out.append(E_TIME)
    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ('min', 'max') and len(n.args) >= 2 and not n.keywords:
        emit_e(n.args[0], out)
        for a_ in n.args[1:]: emit_e(a_, out); out += [E_BIN, 15 if n.func.id == 'min' else 16]
    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'abs' and len(n.args) == 1:
        emit_e(n.args[0], out); emit_e(n.args[0], out); out += [E_NEG, E_BIN, 16]
    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ('list', 'tuple', 'int', 'str', 'unicode') and len(n.args) == 1 and not n.keywords:
        emit_e(n.args[0], out)      # values are already ints / strings / lists (a list is copied when it is assigned)
    elif isinstance(n, ast.Name) and n.id in ('True', 'False', 'None'):
        out += [E_INT, int(n.id == 'True')]
    elif isinstance(n, (ast.Name, ast.Attribute)):
        name = ast.unparse(n)
        if name in ('_preferences.afm_enable', '_preferences.text_cps'): name = name[1:]
        elif name in ('_in_replay', '_restart', '_game_menu_screen', 'config.developer', 'renpy.config.developer') \
                or name.startswith('_preferences.'):
            out += [E_INT, 0]; return            # no replay gallery / restarts on the PSP
        if name.startswith(('renpy.', 'config.', '_')) and name != '_return': raise ValueError
        out += [E_VAR, var_id(name)]
    elif isinstance(n, ast.BinOp) and type(n.op) in BINOPS:
        emit_e(n.left, out); emit_e(n.right, out); out += [E_BIN, BINOPS[type(n.op)]]
    elif isinstance(n, ast.BoolOp):
        emit_e(n.values[0], out)
        for v in n.values[1:]: emit_e(v, out); out += [E_BIN, BINOPS[type(n.op)]]
    elif isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], (ast.In, ast.NotIn)):
        c = n.comparators[0]
        if isinstance(c, (ast.List, ast.Tuple, ast.Set)):         # x in ("a", "b"): an equality chain
            if not c.elts: out += [E_INT, 0]
            for k, e in enumerate(c.elts):
                emit_e(n.left, out); emit_e(e, out); out += [E_BIN, 6]
                if k: out += [E_BIN, 13]
        else:
            emit_e(n.left, out); emit_e(c, out); out.append(E_IN)
        if isinstance(n.ops[0], ast.NotIn): out.append(E_NOT)
    elif isinstance(n, (ast.List, ast.Tuple, ast.Set)):
        for e in n.elts: emit_e(e, out)
        out += [E_LIST, len(n.elts)]
    elif isinstance(n, ast.Dict) and all(k is not None for k in n.keys):
        for k, v in zip(n.keys, n.values): emit_e(k, out); emit_e(v, out)
        out += [E_DICT, len(n.keys)]
    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ('set', 'list', 'dict') and not n.args and not n.keywords:
        out += [E_LIST, 0] if n.func.id != 'dict' else [E_DICT, 0]
    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'len' and len(n.args) == 1:
        emit_e(n.args[0], out); out.append(E_LEN)
    elif isinstance(n, ast.Subscript) and not isinstance(n.slice, ast.Slice):
        emit_e(n.value, out); emit_e(n.slice, out); out.append(E_INDEX)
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

class _NoTr(ast.NodeTransformer):
    """_('text') / __('text') (translatable strings) -> 'text'"""
    def visit_Call(self, n):
        self.generic_visit(n)
        if isinstance(n.func, ast.Name) and n.func.id in ('_', '__', '_p') and len(n.args) == 1 and not n.keywords: return n.args[0]
        return n
def literal(src):
    return ast.literal_eval(_NoTr().visit(ast.parse(src.strip(), mode='eval')))

def pref_default(src):
    """gui.preference(name, default) -> the default's source (no saved preferences yet); everything else as it is"""
    if not isinstance(src, str) or not re.match(r'\s*gui\.preference\s*\(', src): return src
    try: c = ast.parse(src.strip(), mode='eval').body
    except (SyntaxError, ValueError, RecursionError, MemoryError): return src
    if not isinstance(c, ast.Call) or ast.unparse(c.func) != 'gui.preference': return src
    d = c.args[1] if len(c.args) > 1 else next((k.value for k in c.keywords if k.arg == 'default'), None)
    return ast.get_source_segment(src.strip(), d) or ast.unparse(d) if d is not None else src

def init_value(src):
    src = pref_default(src)
    try:
        v = {'set()': [], 'list()': [], 'dict()': {}}.get(src.strip()) if src.strip() in ('set()', 'list()', 'dict()') else literal(src)
        if isinstance(v, (list, tuple, set)) or (isinstance(v, dict) and not v) and src.strip() in ('{}',) or isinstance(v, dict):
            items = list(v.items()) if isinstance(v, dict) else [(x,) for x in (sorted(v, key=str) if isinstance(v, set) else v)]
            flat = []
            for it in items:
                for x in it:
                    if isinstance(x, bool) or isinstance(x, int): flat.append((0, int(x)))
                    elif isinstance(x, str): flat.append((1, G.s(x)))
                    elif isinstance(x, float): flat.append((4, fbits(x)))
                    elif x is None: flat.append((8, 0))
                    else: return None
            G.list_inits.append((3 if isinstance(v, dict) else 2, flat))
            return ('L' if not isinstance(v, dict) else 'D', len(G.list_inits) - 1)
        if isinstance(v, (bool, int)): return ('i', int(v))
        if isinstance(v, float): return ('f', fbits(v))
        if isinstance(v, str): return ('s', G.s(v))
        if v is None: return ('n', 0)
    except Exception: pass
    return None

# ----------------------------------------------------------------------------------------------- characters, transitions, audio
def parse_outlines(src):
    """Ren'Py outlines list -> (px at PSP scale, ABGR colour) of its widest entry; (0, 0) for []; None if unknown"""
    try: lst = ast.literal_eval(re.sub(r'\babsolute\s*\(([^()]*)\)', r'\1', src.strip()))
    except Exception: return None
    if not isinstance(lst, (list, tuple)): return None
    if not lst: return (0, 0)
    w, col = max(((e[0], e[1]) for e in lst if isinstance(e, (list, tuple)) and len(e) >= 2), key=lambda e: e[0], default=(0, '#000'))
    f = w * geom()[0] if w else 0
    px = 0 if not w else max(1, round(f))
    c = hexcolor(col) if isinstance(col, str) else 0xff000000
    if 0 < f < 1:              # thinner than a pixel on the PSP: a 1 px outline at partial strength (the original's weight)
        c = (c & 0xffffff) | (int((c >> 24) * f * 0.8) << 24)
    return (min(px, 3), c)

def style_outlines(trees):
    """outlines of style say_dialogue / say_label (or default) -> G.text_outlines {'what': ..., 'who': ...}"""
    found = {}
    for tr in trees.values():
        for ln in walk(tr):
            m = re.match(r'(?:init\s+-?\d+\s+)?style\s+(say_dialogue|say_label|default)\b', ln.text)
            if not m: continue
            for k in ln.kids:
                mm = re.match(r'outlines\s+(\[.*\])\s*$', k.text.strip())
                if mm:
                    ol = parse_outlines(mm.group(1))
                    if ol is not None: found[m.group(1)] = ol
    d = found.get('default')
    G.text_outlines = {'what': found.get('say_dialogue', d), 'who': found.get('say_label', d)}

SPK = {}
def speaker_switch(name):
    """speaker objects (game class with __call__) -> [(condition, Character source)] arms (pycompile.speaker_arms)"""
    if name in SPK: return SPK[name]
    SPK[name] = []
    src = G.defines.get(name)
    m_ = re.match(r'([A-Za-z_]\w*)\(', src.strip()) if src else None
    if m_ and m_.group(1) in G.pyclasses and not (PY.class_idx(m_.group(1)) is not None and PY.CLASSES[m_.group(1)]['char']):
        arms = PY.speaker_arms(name, src) or []
        ok = []
        for cond, csrc in arms:
            before = sum(LOG.values())
            try: compile_expr(cond)
            except Exception: continue
            if sum(LOG.values()) != before: continue          # the condition does not compile: arm left out
            ok.append((cond, csrc))
        SPK[name] = ok
    return SPK[name]

ARMC = {}
def arm_char(csrc):
    """a Character(...) source -> char id (one record per distinct source)"""
    if csrc not in ARMC:
        key = '__arm%d' % len(ARMC); G.defines[key] = csrc; ARMC[csrc] = char_id(key)
    return ARMC[csrc]

def char_id(name):
    if name in G.charidx: return G.charidx[name]
    src = G.defines.get(name)
    c = dict(name=-1, color=0xffffffff, image=-1, nvl=0)
    m_ = re.match(r'([A-Za-z_]\w*)\(', src.strip()) if src else None
    if m_ and m_.group(1) in G.pyclasses and PY.class_idx(m_.group(1)) is not None and PY.CLASSES[m_.group(1)]['char']:
        src = 'Character(' + src.strip()[len(m_.group(1)) + 1:]     # a game class on Character: its Character arguments
        G.vars.setdefault(name, None)                                  # ... and an object (its data attributes)
    elif m_ and m_.group(1) in G.pyclasses:
        src = PY.speaker_character(m_.group(1), src) or src             # a speaker object (chat systems): name + colour
        if PY.class_idx(m_.group(1)) is not None: G.vars.setdefault(name, None)
    if src and re.match(r'(Character|DynamicCharacter|ADVCharacter|NVLCharacter)\(', src.strip()):
        try:
            call = ast.parse(src.strip(), mode='eval').body
            args = [a for a in call.args]
            kw = {k.arg: k.value for k in call.keywords if k.arg}
            if not args and 'name' in kw: args = [kw.pop('name')]; call.args = args      # Character(name=...)
            c['kw'] = {k: ast.unparse(v) for k, v in kw.items()}
            if call.args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
                c['name'] = G.s(text_clean(args[0].value))
            elif call.args and isinstance(args[0], ast.Call) and getattr(args[0].func, 'id', '') == '_':
                c['name'] = G.s(text_clean(args[0].args[0].value))
            elif call.args and isinstance(args[0], (ast.Name, ast.Attribute)):
                c['name'] = G.s(text_clean('[%s]' % ast.unparse(args[0])))      # DynamicCharacter-style: name from a variable
            elif call.args and not (isinstance(args[0], ast.Constant) and args[0].value is None):
                unsup('Character dynamic name', src)
            if getattr(call.func, 'id', '') == 'DynamicCharacter' and call.args and isinstance(args[0], ast.Constant):
                c['name'] = G.s(text_clean('[%s]' % args[0].value))
            if 'kind' in kw:
                base = ast.unparse(kw['kind'])
                if base in G.defines and base != name: c = dict(G.chars[char_id(base)], **{k: v for k, v in c.items() if v not in (-1, 0xffffffff, 0)})
                if base in ('nvl', 'NVL') or 'nvl' in base: c['nvl'] = 1
                if base == 'bubble' and base not in G.defines and bubble_cfg() and isinstance(kw.get('image'), ast.Constant):
                    c['screen'] = 'bubble'; c['bubble'] = kw['image'].value      # BubbleCharacter (00speechbubble)
                    for side in ('what', 'who'): SCR.SAY_STYLES.setdefault(('bubble', side), 'bubble_' + side)
            for k, v in kw.items():
                if k in ('color', 'who_color') and isinstance(v, ast.Constant): c['color'] = hexcolor(v.value); c['ccol'] = 1
                elif k == 'image' and isinstance(v, ast.Constant):
                    c['image'] = tag_id(v.value); c['image_name'] = v.value
                    if any(n[:2] == ('side', v.value) for n in G.images): c['side'] = tag_id('side')
                elif k in ('what_prefix', 'what_suffix') and isinstance(v, ast.Constant): c[k] = v.value
                elif k == 'what_color' and isinstance(v, ast.Constant): c['what_color'] = hexcolor(v.value)
                elif k == 'screen' and isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value in SCR.SCREENS:
                    c['screen'] = v.value                 # its own say screen (who / what parameters)
                    for k2 in ('what_style', 'who_style'):
                        if isinstance(kw.get(k2), ast.Constant): SCR.SAY_STYLES.setdefault((v.value, k2[:-6]), kw[k2].value)
                elif k in ('what_outlines', 'who_outlines'):
                    ol = parse_outlines(ast.unparse(v))
                    if ol is not None: c[k] = ol
            # who_/what_ bold, italic, underline, strikethrough: the text wrapped in the matching tags
            tags = [t for p_, t in (('bold', 'b'), ('italic', 'i'), ('underline', 'u'), ('strikethrough', 's'))
                    for side in ('what',) if isinstance(kw.get(side + '_' + p_), ast.Constant) and kw[side + '_' + p_].value is True]
            if tags:
                c['what_prefix'] = ''.join('{%s}' % t for t in tags) + c.get('what_prefix', '')
                c['what_suffix'] = c.get('what_suffix', '') + ''.join('{/%s}' % t for t in reversed(tags))
            wt = [t for p_, t in (('bold', 'b'), ('italic', 'i'), ('underline', 'u'), ('strikethrough', 's'))
                  if isinstance(kw.get('who_' + p_), ast.Constant) and kw['who_' + p_].value is True]
            if wt and c.get('name', -1) >= 0:
                c['name'] = G.s(''.join(ESC + t for t in wt) + G.strings[c['name']] + ''.join(ESC + t.upper() for t in reversed(wt)))
        except Exception as e:
            unsup('Character parse', src)
    elif name not in ('narrator', 'centered', 'extend', 'nvl_narrator', 'vcentered'):
        unsup('say: unknown character', name)
    if name in ('centered', 'vcentered'): c['centered'] = 1
    cid = len(G.chars); G.chars.append(c); G.charidx[name] = cid
    return cid

TR_NONE, TR_DISSOLVE, TR_FADE, TR_PAUSE, TR_SHAKE, TR_MOVE = 0, 1, 2, 3, 4, 5   # fade: kind | rgb << 8 (colour)
def _fade_kind(rgb):
    k = TR_FADE | (rgb & 0xFFFFFF) << 8
    return k - (1 << 32) if k >= 1 << 31 else k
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
        cm = re.search(r'color=([\'"][^\'"]+[\'"])', m.group(1))
        kind = _fade_kind(hexcolor(pystr(cm.group(1)))) if cm else TR_FADE
        return (kind, int(a[0] * 1000), int(a[1] * 1000), int(a[2] * 1000))
    sc = geom()[0]
    if e in ('move', 'ease'): return (TR_MOVE, 500, int(e == 'ease'), 0)       # images glide to their new places
    m = re.match(r'(MoveTransition|move|ease)\(([\d.]+)', e)
    if m and m.group(1) == 'MoveTransition': return (TR_MOVE, int(float(m.group(2)) * 1000), 0, 0)
    if e == 'hpunch': return (TR_SHAKE, 275, max(2, round(15 * sc)), 0)
    if e == 'vpunch': return (TR_SHAKE, 275, 0, max(2, round(7 * sc)))
    m = re.match(r'Shake\((.*)\)$', e)          # the cookbook Shake(position, duration, dist=...) used as sshake
    if m:
        args = [x for x in m.group(1).replace('(', ' ').replace(')', ' ').split(',')]
        nums = [num(x.split('=')[-1]) for x in args]; dm = re.search(r'dist=([\d.]+)', m.group(1))
        dur = next((v for k, v in zip(args, nums) if '=' not in k and isinstance(v, (int, float)) and 0 < v < 30 and '.' in k), 0.5)
        d = max(2, round(float(dm.group(1)) * sc)) if dm else 4
        return (TR_SHAKE, int(dur * 1000), d, d)
    if e in G.defines and depth < 5: return transition(G.defines[e], depth + 1)
    if re.match(r'(move|ease|wipe|slide|iris|zoom|blinds|squares|push|vpunch|hpunch|Move|Push|Slide|CropMove|MultipleTransition|ComposeTransition)', e):
        unsup('transition approximated by dissolve', e)
        return (TR_NONE, 0, 0, 0) if 'punch' in e else (TR_DISSOLVE, 500, 0, 0)
    unsup('transition unknown', e); return (TR_DISSOLVE, 500, 0, 0)

CHANNELS = {'music': 0, 'sound': 1, 'voice': 2, 'audio': 3}   # any other (registered) channel: 4
# ----------------------------------------------------------------------------------------------- text
TAG = re.compile(r'\{(/?)([a-z_][a-z0-9_]*)(=[^}]*)?\}')
ESC = '\x1b'
# text markup kept for the player (zero-width, ESC + command letter [+ argument + ';']):
#   i/I italic on/off  b/B bold  u/U underline  s/S strike  c<rrggbbaa>; / C colour  o<rrggbbaa>; / O outline colour
#   z<percent>; / Z size  a<percent>; / A alpha  w<ms>; wait (0 = for a click)  f fast (show what precedes at once)
#   n no-wait (advance when shown)  p<cps>; / P text speed (absolute cps, 0 = instant)  q<percent>; speed multiplier
# Unknown tags (text-tag libraries: kinetic text, glitch, ...) degrade to plain text.
TEXT_TAGS_PAIRED = {'b': 'b', 'i': 'i', 'u': 'u', 's': 's', 'plain': None, 'a': None, 'k': None, 'font': None}
def _tag_num(v, base):
    v = v.strip()
    try:
        if v.startswith('*'): return int(round(float(v[1:]) * base))
        if v.startswith(('+', '-')): return int(round(base + float(v)))
        return int(round(float(v)))
    except ValueError: return None
def text_clean(s):
    base_size = num(str(G.defines.get('gui.text_size', '22'))) or 22
    def rep(m):
        close, t, arg = m.group(1), m.group(2), (m.group(3) or '=')[1:]
        if t == 'p': return ESC + 'w0;\n' if not arg else ESC + 'w%d;\n' % int(float(arg) * 1000)
        if t == 'w':
            try: return ESC + 'w%d;' % (int(float(arg) * 1000) if arg else 0)
            except ValueError: return ESC + 'w0;'
        if t == 'nw':          # {nw=N}: dismissed N seconds after the text is complete
            try: return (ESC + 'w%d;' % int(float(arg) * 1000) if arg and float(arg) > 0 else '') + ESC + 'n'
            except ValueError: return ESC + 'n'
        if t == 'fast': return ESC + 'f'
        if t == 'n': return ''
        if t in ('b', 'i', 'u', 's'): return ESC + (t.upper() if close else t)
        if t == 'color': return ESC + 'C' if close else ESC + 'c%08x;' % hexcolor_rgba(arg)
        if t == 'outlinecolor': return ESC + 'O' if close else ESC + 'o%08x;' % hexcolor_rgba(arg)
        if t == 'size':
            if close: return ESC + 'Z'
            v = _tag_num(arg, base_size)
            return ESC + 'z%d;' % max(40, min(250, int(100 * v / base_size))) if v else ESC + 'z100;'
        if t == 'alpha':
            if close: return ESC + 'A'
            v = arg.strip()
            try: pct = float(v[1:]) * 100 if v.startswith('*') else float(v) * 100
            except ValueError: pct = 100
            return ESC + 'a%d;' % max(0, min(100, int(pct)))
        if t == 'cps':
            if close: return ESC + 'P'
            v = arg.strip()
            try: return ESC + ('q%d;' % int(float(v[1:]) * 100) if v.startswith('*') else 'p%d;' % int(float(v)))
            except ValueError: return ''
        if t == 'style':                      # {=style}: the named text style's size and colour (one font per text)
            if close: return ''.join(ESC + c for c in reversed(style_stack.pop() if style_stack else []))
            closers, o = [], ''
            props = dict(SCR.style_props(arg.strip()))
            try:
                if 'size' in props:
                    v = int(float(SCR.try_sval(props['size']) or 0))
                    if v: o += ESC + 'z%d;' % max(40, min(250, int(100 * v / base_size))); closers.append('Z')
                if 'color' in props:
                    c = SCR.try_sval(props['color'])
                    if isinstance(c, str) and c.startswith('#'): o += ESC + 'c%08x;' % hexcolor_rgba(c); closers.append('C')
            except Exception: pass
            style_stack.append(closers); return o
        if t == 'a':          # hyperlink: drawn in the hyperlink_text style's colour (PSP opens no links)
            c = link_color()
            if c is None: return ESC + ('U' if close else 'u')
            return ESC + 'C' if close else ESC + 'c%08x;' % c
        if t == 'space': return ' '
        if t == 'vspace': return '\n'
        if t == 'image' and arg.strip(): return inline_cp(arg)
        if t in ('a', 'plain', 'k', 'font', 'image', 'art', 'alt', 'noalt', 'done', 'clear', 'rt', 'rb', 'shader', 'axis', 'instance', 'feature'):
            if t in ('image', 'font', 'shader', 'rt', 'rb', 'art'): unsup('text tag {%s} (dropped)' % t, s)
            return ''
        unsup('text tag {%s} (custom, plain text)' % t, s); return ''
    style_stack = []
    s = re.sub(r'\{(/?)=([\w.]+)\}', lambda m: '{/style}' if m.group(1) else '{style=%s}' % m.group(2), s.replace('{{', '\ue000'))
    s = TAG.sub(rep, s).replace('\ue000', '{')
    # [var] interpolation -> \x01<var index>\x02, expanded by the player at display time; [[ = literal [
    def interp(body):
        fl = re.search(r'(![a-z]+)+$', body.strip()); fl = fl.group(0) if fl else ''
        name = body.strip()[:len(body.strip()) - len(fl)]; name = re.sub(r':[^\]\[]*$', '', name)
        if name in RENPY_VERSION: return RENPY_VERSION[name]
        if name.startswith('config.') and isinstance(G.defines.get(name), str):    # define config.version = renpy.version_string / "1.0"
            dv = G.defines[name].strip()
            if dv in RENPY_VERSION: return RENPY_VERSION[dv]
            m = re.fullmatch(r'_?\(?\s*([\'"][^\'"\[\]{}]*[\'"])\s*\)?', dv)
            if m: return pystr(m.group(1))
        if re.fullmatch(r'[A-Za-z_][\w.]*', name) and ('.' not in name or name.split('.')[0] in PY.NAMESPACES):
            return ('\x01q%d\x02' if 'q' in fl else '\x01%d\x02') % var_id(name)      # !q: text tags shown raw
        before = LOG.get('expression', 0); e = compile_expr(name)        # [list[0]], [a + b]: an expression
        if LOG.get('expression', 0) != before: return '[' + body + ']'
        return '\x01e%d\x02' % e
    o = []; i = 0
    while i < len(s):                       # [expr] with nested brackets; [[ is a literal [
        if s.startswith('[[', i): o.append('['); i += 2; continue
        if s[i] == '[':
            d = 0; j = i
            while j < len(s):
                d += {'[': 1, ']': -1}.get(s[j], 0)
                if d == 0: break
                j += 1
            if j < len(s): o.append(interp(s[i + 1:j])); i = j + 1; continue
        o.append(s[i]); i += 1
    return ''.join(o).replace('%%', '%')

# ----------------------------------------------------------------------------------------------- statement compiler
OP = dict(SAY=1, SHOW=2, SCENE=3, HIDE=4, WITH=5, PLAY=6, STOP=7, PAUSE=8, MENU=9, JUMP=10, CALL=11, RETURN=12, JMPF=13, SET=14, QUEUE=15, NOP=16,
          MOVIE=17, NVLCLEAR=18, CAMERA=19, INPUT=20,
          JUMPV=21, LEAVE=22, ARET=23, AUTOSAVE=24, EVAL=25, SETL=26, PRET=27, LOG=28, SCALL=29, FRCLR=30, SAYNW=31, ZORDER=32)   # AUTOSAVE: renpy.save() -> the last save slot   # pycompile: jump/call to a label named by an expression, leave screen actions       # opcode 64 is reserved for SCREEN (m3-screens)

def emit(*a): G.code.extend(a)

def label_fingerprints():
    """LFP1: one fingerprint per label (label table order) for saves that survive a rebuild. A label's region is
    its code up to the next label's start; the fingerprint hashes every statement there (its source text with all
    nested lines, and its code position relative to the label) plus the region length and the bytecode format.
    Same fingerprint => same code layout, so a save's word offset inside the label is still the same statement."""
    starts = sorted(set(G.label_pc.values())); nxt = {}
    for i, pc in enumerate(starts): nxt[pc] = starts[i + 1] if i + 1 < len(starts) else len(G.code)
    memo = {}
    def tree(ln):                                # crc of a line and everything nested under it
        h = memo.get(id(ln))
        if h is None:
            h = zlib.crc32(ln.text.strip().encode())
            for k in ln.kids: h = zlib.crc32(struct.pack('<I', tree(k)), h)
            memo[id(ln)] = h
        return h
    sp = sorted(G.stmt_pos, key=lambda x: x[0]); pcs = [x[0] for x in sp]; by_start = {}
    for pc in starts:
        end = nxt[pc]; h = zlib.crc32(f'{SCRIPT_VERSION}|{end - pc}'.encode())
        k = bisect.bisect_left(pcs, pc)
        while k < len(sp) and sp[k][0] < end:
            h = zlib.crc32(struct.pack('<iI', sp[k][0] - pc, tree(sp[k][1])), h); k += 1
        by_start[pc] = h or 1                     # 0 = no fingerprint (players treat it as unknown)
    return [by_start[pc] for pc in G.label_pc.values()]
def target(label):
    G.fixups.append((len(G.code), label)); G.code.append(-1)

KEYWORDS = {'show', 'scene', 'hide', 'with', 'play', 'queue', 'stop', 'pause', 'menu', 'jump', 'call', 'return', 'if', 'elif', 'else',
            'while', '$', 'python', 'window', 'nvl', 'pass', 'voice', 'label', 'define', 'default', 'image', 'transform', 'init',
            'camera', 'layeredimage', 'screen', 'style', 'translate', 'show screen', 'call screen'}

def _solid_image(name):
    """an image that is just a colour: Solid(...), a "#rgb" string, or named black / white"""
    if any(w in ('black', 'white') for w in name): return True
    d = G.images.get(name)
    return isinstance(d, str) and bool(re.match(r'\s*(Solid\(|["\']#[0-9a-fA-F]{3,8}["\'])', d))

def master_is_base():
    """config.layers built in code: when the game shows its scenes on its own layers and master gets almost only
    solid-colour scenes (scene bg black), master is the bottom layer (a parallax stack drawn over it); with master
    on top, those black scenes would hide every background"""
    custom = sum(G.scene_layers.values()); ms = G.master_scenes
    return custom >= 20 and custom >= len(ms) / 2 and sum(map(_solid_image, ms)) >= 0.6 * max(1, len(ms))

def layer_rank(name):
    """depth order of guessed layers by name: far/back/bg below mid, then front/fore, then top/over/inyourface"""
    for i, pat in enumerate((r'far', r'back|bg|behind|under', r'mid', r'front|fore', r'inyourface|top|over|fx|screens|transient')):
        if re.search(pat, name): return i
    return 2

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
    if master_is_base() and name in G.scene_layers: above = True   # the game's backgrounds live on this layer
    below = sum(1 for v in G.layerz.values() if v < 0)
    G.layerz[name] = 10 * (1 + layer_rank(name)) + len(G.layerz) if above else -(100 + len(G.layerz))
    unsup('layer order guessed (use --layers)', '%s -> %s' % (name, 'above master' if above else 'below master'))
    return G.layerz[name]

TRANSFORM_CALLS = ('Position', 'Transform', 'At')
CALL_PLACE = ('xpos', 'ypos', 'xanchor', 'yanchor', 'xoffset', 'yoffset', 'zoom', 'alpha', 'align', 'pos', 'anchor', 'offset', 'xalign', 'yalign', 'xcenter', 'ycenter', 'xzoom', 'yzoom')
def call_place(src):
    """Position(...) / Transform(...) keyword arguments -> placement properties"""
    try: call = ast.parse(src, mode='eval').body
    except SyntaxError: return None
    if not isinstance(call, ast.Call): return None
    out = {}
    for k in call.keywords:
        try: v = ast.literal_eval(k.value)
        except Exception: continue
        if not isinstance(v, (int, float, tuple)) or isinstance(v, bool) or isinstance(v, tuple) and (len(v) != 2 or not all(isinstance(x, (int, float)) for x in v)): continue
        if any(not abs(x) < 1e6 for x in (v if isinstance(v, tuple) else (v,))): continue
        if isinstance(v, tuple) != (k.arg in ('align', 'pos', 'anchor', 'offset')): continue
        if k.arg in ('xpos', 'ypos', 'xanchor', 'yanchor', 'xoffset', 'yoffset', 'zoom', 'alpha'): out[k.arg] = v
        elif k.arg in ('xalign', 'yalign'): out[k.arg[0] + 'pos'] = out[k.arg[0] + 'anchor'] = float(v)
        elif k.arg in ('align', 'pos', 'anchor') and isinstance(v, tuple):
            if k.arg == 'align': out['xpos'] = out['xanchor'] = float(v[0]); out['ypos'] = out['yanchor'] = float(v[1])
            else: out['x' + k.arg], out['y' + k.arg] = v
        elif k.arg == 'offset' and isinstance(v, tuple) and len(v) == 2: out['xoffset'], out['yoffset'] = v
        elif k.arg in ('xcenter', 'ycenter'): out[k.arg[0] + 'pos'] = v; out[k.arg[0] + 'anchor'] = 0.5
        elif k.arg in ('xzoom', 'yzoom'):
            if k.arg == 'xzoom': out['xflip'] = v < 0
            if abs(v) != 1: out['zoom'] = abs(v)
    return out

PLACE4 = ('xpos', 'ypos', 'xanchor', 'yanchor')
def style_place(name):
    """the place a named style gives (centered_text, the one of `show text`: the middle of the screen, unless the game changes it)"""
    out = {}
    for s in SCR.style_chain(name):
        if s == 'centered_text': out = dict.fromkeys(PLACE4, 0.5)
        for k, v in SCR.STYLES.get(s, {}).get('props', []):
            if k not in PLACE4 + ('xalign', 'yalign', 'align', 'pos', 'anchor'): continue
            out.update(call_place('Text(%s=%r)' % (k, SCR.try_sval(v))) or {})
    return out

def own_place(disp, depth=0):
    """the xpos / ypos / xanchor / yanchor a picture has of its own (Text(..., xalign=), `show text`, Transform(..., ypos=)): Ren'Py takes
    them for all that the at list leaves unset, before the place of the picture shown until then and the default one. A picture whose image
    ATL places it is not here: atl_compute draws that place into it"""
    if not isinstance(disp, str) or depth > 8: return {}
    d = disp.strip()
    if d.startswith('__atl__'):
        kids = G.atlimg[int(d[7:])]
        if len(kids) != 1 or kids[0].kids: return {}
        return style_place('centered_text') if kids[0].file == 'show text' else own_place(kids[0].text, depth + 1)
    if d.startswith(('"', "'")):
        s = pystr(d); return {} if VFSI.find(s, ('', 'images/')) else own_place(G.images.get(tuple(s.split())), depth + 1)
    try: call = ast.parse(d, mode='eval').body
    except (SyntaxError, ValueError, RecursionError): return {}
    fn = ast.unparse(call.func) if isinstance(call, ast.Call) else ''; out = {}
    if fn == 'Text':
        st = next((k.value for k in call.keywords if k.arg == 'style'), None)
        if isinstance(st, ast.Constant) and isinstance(st.value, str): out = style_place(st.value)
    elif fn in ('Transform', 'At'):
        if call.args: out = own_place(ast.unparse(call.args[0]), depth + 1)
        for a in call.args[1:] if fn == 'At' else (): out.update(G.transforms.get(ast.unparse(a), BUILTIN_POS.get(ast.unparse(a), {})))
    elif fn != 'Movie': return {}
    if fn != 'At': out.update(call_place(d) or {})
    return {k: v for k, v in out.items() if k in PLACE4}

def own_places():
    """OWNP rows: tag, variant, bits of what is set, bits of what is a fraction, the four values (px: PSP pixels)"""
    rows = []; sc = geom()[0]
    for ti, t in enumerate(G.tags):
        for j, e in enumerate(() if t['layered'] else t['ent']):
            o = own_place(G.images.get((t['name'],) + tuple(G.strings[e[0]].split())))
            if not o: continue
            v = [o.get(k) for k in PLACE4]
            rows.append((ti, j, sum(1 << i for i, x in enumerate(v) if x is not None), sum(1 << i for i, x in enumerate(v) if isinstance(x, float)),
                         *[0.0 if x is None else x if isinstance(x, float) else x * sc for x in v]))
    return rows

def call_lines(src):
    """what else a Transform(...) does to the picture (crop, size, rotate), as ATL lines"""
    try: call = ast.parse(src, mode='eval').body
    except SyntaxError: return []
    out = []
    for k in call.keywords:
        if k.arg not in ('crop', 'xysize', 'size', 'xsize', 'ysize', 'rotate'): continue
        try: v = ast.literal_eval(k.value)
        except Exception: v = None
        n = 4 if k.arg == 'crop' else 2 if k.arg in ('xysize', 'size') else 0
        num_ = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
        if num_(v) if not n else isinstance(v, tuple) and len(v) == n and all(map(num_, v)): out.append(Line(0, '%s %r' % (k.arg, v), 0, ''))
        elif ast.unparse(k.value) != 'None': unsup('transform call argument (ignored)', src)
    return out

def rejoin_words(text, words):
    """image name / attribute words as Ren'Py splits them (on spaces): lex cuts 'arms-crossed' into 'arms', '-crossed'.
    text = the source from the first word on; words unchanged when its spaces don't line up with them"""
    out = []; k = 0
    for r in text.split():
        if k == len(words): break
        r = r.rstrip(':,')
        lx = lex(r)
        if not lx or any(x[0] != 'w' for x in lx) or [x[1] for x in lx] != words[k:k + len(lx)]: return words
        out.append(r); k += len(lx)
    return out if k == len(words) else words

def parse_show(toks, text=None):
    """tokens after show/scene -> (tag, attrs, placement-or-None, with-expr, extra); text: the same source (words with '-')"""
    words = []; i = 0; at = None; wexpr = None; special = False; layer = 'master'; G.last_anim = []; G.show_as = None; G.show_behind = None
    G.at_old = {}; G.at_new = []
    G.at_late = False           # the at list has something that earlier converters left out (atl_program)
    G.at_position = False       # the last thing in the at list is a Position(): no transform, so Ren'Py's default transform goes around it
    G.show_zorder = None
    while i < len(toks) and toks[i][1] not in ('at', 'as', 'behind', 'onlayer', 'zorder', 'with', ':'):
        if toks[i][0] == 's' or toks[i][1] in ('expression', 'image', 'screen'): special = True
        words.append(toks[i][1]); i += 1
    if text and not special and any(w.startswith('-') for w in words[1:]): words = rejoin_words(text, words)
    while i < len(toks):
        k = toks[i][1]; i += 1
        if k == 'at':
            at = {}; G.at_old = {}
            while i < len(toks) and toks[i][1] not in ('as', 'behind', 'onlayer', 'zorder', 'with', ':'):
                nm = toks[i][1]
                if nm == ',': i += 1; continue
                known = nm in BUILTIN_POS or nm in G.atl_src or nm in G.transforms
                if nm not in ('(', ')'): G.at_position = nm == 'Position' and not known
                if known and i + 1 < len(toks) and toks[i + 1][1] == '(':     # parameterized transform
                    depth = 0; j = i + 1
                    while i + 1 < len(toks):
                        i += 1
                        if toks[i][1] == '(': depth += 1
                        if toks[i][1] == ')':
                            depth -= 1
                            if depth == 0: break
                    nm = atl_with(nm, ' '.join(t[1] for t in toks[j:i + 1]))
                if nm in ('(', ')'):
                    i += 1; continue
                if nm in BUILTIN_POS and nm not in G.atl_src and nm not in G.transforms: at.update(BUILTIN_POS[nm]); G.at_old.update(BUILTIN_POS[nm])
                elif nm in G.atl_src: G.last_anim.append(G.atl_src[nm])      # animated: runs as ATL in the player
                elif nm in G.transforms: at.update(G.transforms[nm]); G.at_old.update(G.transforms[nm])
                elif i + 1 < len(toks) and toks[i + 1][1] == '(':
                    j = i; depth = 0
                    while i < len(toks):
                        if toks[i][1] == '(': depth += 1
                        if toks[i][1] == ')':
                            depth -= 1
                            if depth == 0: break
                        i += 1
                    srcc = ' '.join(t[1] for t in toks[j:i + 1])
                    if nm not in TRANSFORM_CALLS or not at_call(at, srcc): unsup('transform call', nm)
                elif re.match(r'(Position|Transform)\s*\(', str(G.defines.get(nm, ''))) and at_call(at, G.defines[nm], True):      # define mypos = Position(xpos=200)
                    G.at_position = G.defines[nm].startswith('Position')
                else: unsup('transform unknown', nm)
                i += 1
        elif k == 'with':
            wexpr = ' '.join(t[1] for t in toks[i:]); break
        elif k == 'onlayer':
            layer = toks[i][1]; i += 1
        elif k == 'as':
            if i < len(toks): G.show_as = toks[i][1]
            i += 1
        elif k == 'zorder':                 # a number / a define holding one (player OP_ZORDER before the SHOW)
            j = i
            while i < len(toks) and toks[i][1] not in ('at', 'as', 'behind', 'onlayer', 'with', ':'): i += 1
            src = ' '.join(t[1] for t in toks[j:i]).replace('- ', '-')
            v = G.defines.get(src, src) if re.fullmatch(r'[A-Za-z_][\w.]*', src) else src
            try: z = ast.literal_eval(v.strip()) if isinstance(v, str) else v
            except (ValueError, SyntaxError): z = None
            if isinstance(z, int) and not isinstance(z, bool) and -32768 <= z < 32768: G.show_zorder = z
            else: unsup('show zorder expression', ' '.join(t[1] for t in toks))
        elif k == 'behind':
            if i < len(toks): G.show_behind = toks[i][1]           # first tag named: drawn below it (player)
            i += 1
            while i < len(toks) and toks[i][1] == ',': i += 2
    return words, at, wexpr, special, layer_z(layer)

def layer_word(lz):
    """SHOW's layer word: the layer (low 16 bits, signed) + (tag drawn above it + 1) << 16 for `behind tag`"""
    b = G.__dict__.pop('show_behind', None)
    return lz + ((tag_id(b) + 1) << 16 if b and b in G.tagidx or (b and any(n[0] == b for n in G.images)) else 0)

DUMP_CODE = os.environ.get('DUMP_CODE')      # debugging: <out>/code.txt maps code addresses to script lines
def compile_block(lines, ctx):
    i = 0
    while i < len(lines):
        ln = lines[i]; i += 1
        c0, f0, s0 = len(G.code), len(G.fixups), len(G.stmt_pos)
        try:
            t = ln.text; toks = lex(t)
            if not toks: continue
            kw = toks[0][1]
            if DUMP_CODE: G.__dict__.setdefault('srcmap', []).append((len(G.code), ln.file, ln.no, t[:80]))
            G.stmt_pos.append((len(G.code), ln))
            G.stmt_total += 1; ok = True
            r = SCR.stmt(kw, toks, t)          # call/show/hide screen (screens.py)
            if r is not None: G.stmt_ok += int(r); continue
            if kw == 'label':
                name = re.match(r'label\s+([\w.]+)', t).group(1)
                if name.startswith('.'): name = ctx['global'] + name
                else: ctx['global'] = name
                if not name.startswith('_') and not re.search(r'\bhide\s*:?\s*$', t): G.tl_label = name   # (Ren'Py tlids)
                G.label_pc[name] = len(G.code)
                compile_block(ln.kids, ctx)
            elif kw in ('show', 'scene'):
                if len(toks) > 1 and toks[1][1] in ('screen', 'layer'):
                    unsup(kw + ' ' + toks[1][1], t); ok = False
                else:
                    words, at, wexpr, special, lz = parse_show(toks[1:], t.split(None, 1)[1] if len(t.split(None, 1)) > 1 else None)
                    if ln.kids and t.rstrip().endswith(':'):
                        G.at_position = False           # (the block is a transform around it)
                        if atl_animated(ln.kids): G.last_anim.append(ln.kids)
                        else: at = atl_place(ln.kids, at or {}); G.at_old = atl_place(ln.kids, G.at_old)
                    if kw == 'scene':
                        emit(OP['SCENE'], lz)
                        if lz == layer_z('master'): bubble_scene()        # (Ren'Py: scene on master resets bubbles)
                    if special and len(toks) > 2 and toks[1][1] == 'text':
                        m = re.match(r'(?:show|scene)\s+text\s+(_\s*\(\s*)?((?:"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'))', t)
                        if m:
                            special = False; words = ['text', text_variant(pystr(m.group(2)))]
                    if special: unsup(kw + ' expression/string image', t); ok = False
                    elif words:
                        if G.show_as:      # show a as b: tag b, variant "a ..." (alias images)
                            alias_images(G.show_as, words[0]); words = [G.show_as] + words
                        tid = tag_id(words[0])
                        part = at_partial(at)
                        if at is None and not G.last_anim:     # Movie(pos=, anchor=, align=): the displayable's own placement (Ren'Py)
                            src = G.images.get(tuple(words))
                            if isinstance(src, str) and re.match(r'\s*Movie\(', src): at = call_place(src) or None; G.at_position = True
                        # a transform that leaves pos/anchor unset (ATL block, `at` a user transform): Ren'Py takes the
                        # old image's state (same tag shown) else 0, never the default transform -> a SET program (player
                        # atl_inherit); the built-in positions set all four and stay static places. Position() is no
                        # transform: outermost, it leaves what it doesn't set to the old state, else the default transform
                        pixels = bool(at) and any(at.get(k) and not isinstance(at[k], float) for k in ('xanchor', 'yanchor'))     # (a static place has no anchor in pixels)
                        if G.at_late: atl_old()
                        late = G.at_late or pixels and not part and not G.last_anim
                        pl = -2 - atl_program(at, G.last_anim, late) if G.last_anim or part or pixels else place_id(at)     # < -1: ATL program
                        if G.show_zorder is not None: emit(OP['ZORDER'], G.show_zorder); G.uses_zorder = True
                        if pl <= -2 - ATL_LATE: G.__dict__.setdefault('atl_late_at', []).append(len(G.code) + 2)
                        newdef = G.at_position and (pl < -1 or pl >= 0 and bool(own_place(G.images.get(tuple(words)))))
                        emit(OP['SHOW'], tid, pl, layer_word(lz) + (SHOW_NEWDEF if newdef else 0), len(words) - 1, *[G.s(w) for w in words[1:]])
                        if lz != layer_z('master'): G.__dict__.setdefault('tag_layers', {})[tid, lz] = 1
                    if wexpr: emit_with(wexpr)
            elif kw == 'hide':
                words, at, wexpr, special, lz = parse_show(toks[1:], t.split(None, 1)[1] if len(t.split(None, 1)) > 1 else None)
                if words and words[0] != 'screen': emit(OP['HIDE'], tag_id(words[0]), lz)
                else: unsup('hide screen', t); ok = False
                if wexpr: emit_with(wexpr)
            elif kw == 'with':
                emit_with(t[4:].strip())
            elif kw in ('play', 'queue'):
                cname, what, cl = AUD.statement(t); ch = CHANNELS.get(cname, 4)
                fids = AUD.items(what, ch, AUD.number(cl.get('volume'), 'volume', t, 1.0))
                loop = 0 if 'noloop' in cl else 1 if 'loop' in cl else int(AUD.loops(cname))
                emit(OP['PLAY' if kw == 'play' else 'QUEUE'], ch, int(AUD.number(cl.get('fadein'), 'fadein', t) * 1000),
                     int(AUD.number(cl.get('fadeout'), 'fadeout', t) * 1000), loop, len(fids), *fids)
                ok = bool(fids)
            elif kw == 'voice':
                if len(toks) > 1 and toks[1][1] == 'sustain': emit(OP['NOP'])
                else:
                    fids = AUD.items(t.split(None, 1)[1], 2)
                    emit(OP['PLAY'], 2, 0, 0, 0, len(fids), *fids)
            elif kw == 'stop':
                ch = CHANNELS.get(toks[1][1], 4); fo = re.search(r'fadeout\s+([\d.]+)', t)
                emit(OP['STOP'], ch, int(float(fo.group(1)) * 1000) if fo else 0)
            elif kw == 'pause':
                v = num(toks[1][1]) if len(toks) > 1 else None
                emit(OP['PAUSE'], int(v * 1000) if isinstance(v, (int, float)) else -1)
            elif kw == 'jump':
                if toks[1][1] == 'expression':
                    if not label_switch('jump', t): unsup('jump expression', t); ok = False
                else:
                    n = toks[1][1]; emit(OP['JUMP']); target(ctx['global'] + n if n.startswith('.') else n)
            elif kw == 'call':
                if toks[1][1] == 'expression' and label_switch('call', t): pass
                elif toks[1][1] in ('expression', 'screen'): unsup('call ' + toks[1][1], t); ok = False
                else:
                    n = toks[1][1]; full = ctx['global'] + n if n.startswith('.') else n
                    if len(toks) > 2 and toks[2][1] == '(' and not call_args(full, t): ok = False
                    emit(OP['CALL']); target(full)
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
                m = re.match(r'menu\s+([\w.]+)\s*(?:\(|:)', t)        # a named menu is also a label
                if m:
                    nm = m.group(1); nm = ctx['global'] + nm if nm.startswith('.') else nm
                    G.label_pc.setdefault(nm, len(G.code))
                compile_menu(ln, ctx)
            elif kw == '$':
                ok = menu_set_line(t[1:].strip()) or PY.python_line(t[1:].strip())
            elif kw == 'python':
                ok = PY.python_block(ln, ctx)
            elif kw == 'camera':
                rest = toks[1:]
                if rest and rest[0][0] == 'w' and rest[0][1] not in ('at', ':'):
                    if rest[0][1] != 'master': unsup('camera on a layer other than master (ignored)', t); ok = False; rest = None
                    else: rest = rest[1:]
                if rest is not None:
                    words, at, wexpr, special, lz = parse_show([('w', '_camera')] + [x for x in rest if x[1] != ':'])
                    # the block always runs as ATL: static camera lines (perspective, matrixtransform, reset) need the
                    # player's camera state, which starts from the old camera's (Ren'Py: camera statement, reset=False)
                    if ln.kids and t.rstrip().endswith(':'): G.last_anim.append(ln.kids)
                    if G.last_anim or at:
                        emit(OP['CAMERA'], -2 - atl_program(at or {}, G.last_anim))
                    else: emit(OP['CAMERA'], -1)          # plain `camera`: reset
                    if wexpr: emit_with(wexpr)
            elif kw in ('window', 'nvl', 'pass'):
                if kw == 'nvl' and len(toks) > 1 and toks[1][1] in ('show', 'hide') and len(toks) > 2: emit_with(' '.join(x[1] for x in toks[2:]))
                if kw == 'nvl' and len(toks) > 1 and toks[1][1] == 'clear': emit(OP['NVLCLEAR'])
            elif kw in ('define', 'default', 'image', 'transform', 'init', 'layeredimage', 'screen', 'style', 'translate'):
                G.stmt_total -= 1; ok = False
            elif toks[0][0] == 's' or (toks[0][0] == 'w' and any(x[0] == 's' for x in toks)):
                ok = compile_say(toks, t)
            else:
                unsup('statement ' + kw, t); ok = False
            if ok: G.stmt_ok += 1
        except Exception as e:          # one statement the converter trips on is skipped, not the whole game
            if os.environ.get('CONVERT_STRICT'): raise
            del G.code[c0:]; del G.fixups[f0:]; del G.stmt_pos[s0 + 1:]
            if ln.text.lstrip().startswith('if ') or ln.text.lstrip().startswith('if('):
                while i < len(lines) and re.match(r'(elif\b|else\s*:)', lines[i].text.lstrip()): i += 1
            unsup('converter error', '%s: %s | %s' % (type(e).__name__, e, ln.text))

def label_switch(kw, t):
    """`jump expression E` / `call expression E`: Ren'Py finds the label by name at run time. E is compared with every
    label whose name the game spells as a string literal (if E == "a": jump a ...); no match: the next statement"""
    m = re.match(r'(?:jump|call)\s+expression\s+(.+?)(?:\s+from\s+\w+)?\s*$', t)
    if not m or re.search(r'\bpass\s*\(', t): return False
    e = m.group(1)
    try: t = ast.parse(e, mode='eval').body
    except SyntaxError: return False
    parts = None                       # "a" + x + "_b" / f"a{x}_b": the labels the constant parts allow
    if isinstance(t, ast.BinOp) and isinstance(t.op, ast.Add):
        flat = []
        def walk_(x):
            if isinstance(x, ast.BinOp) and isinstance(x.op, ast.Add): walk_(x.left); walk_(x.right)
            else: flat.append(x)
        walk_(t); parts = [x.value if isinstance(x, ast.Constant) and isinstance(x.value, str) else None for x in flat]
    elif isinstance(t, ast.JoinedStr):
        parts = [v.value if isinstance(v, ast.Constant) else None for v in t.values]
    if parts and any(parts):
        rx = re.compile(''.join(re.escape(p_) if p_ is not None else '.+?' for p_ in parts))
        names = [n for n in G.labels if rx.fullmatch(n)]
    else:                              # a value from elsewhere: every label the game spells as a string
        quoted = G.__dict__.get('quoted_names')
        if quoted is None or quoted[0] is not G.all_src:      # every quoted "name" in the source, found once (was: one
            quoted = G.quoted_names = (G.all_src, set(re.findall(r'''(?=["']([\w.]+)["'])''', G.all_src)))   # scan per label per statement: one game > 1 h)
        names = [n for n in G.labels if n in quoted[1]]
    if not names or len(names) > 96: return False
    start, nfix, before = len(G.code), len(G.fixups), LOG.get('expression', 0)
    ends = []
    for n in names:
        emit(OP['JMPF'], compile_expr('(%s) == %r' % (e, n))); fix = len(G.code); emit(-1)
        emit(OP['JUMP' if kw == 'jump' else 'CALL']); target(n)
        if kw == 'call': emit(OP['JUMP']); ends.append(len(G.code)); emit(-1)
        G.code[fix] = len(G.code)
    if LOG.get('expression', 0) != before: del G.code[start:]; del G.fixups[nfix:]; return False
    for x in ends: G.code[x] = len(G.code)
    return True

def call_args(label, t):
    """call label(args): the label's parameters are set (as store variables) before the call"""
    m = re.match(r'call\s+[\w.]+\s*(\(.*\))', t)
    pa = getattr(G, 'label_params', {}).get(label.split('.')[-1]) or getattr(G, 'label_params', {}).get(label)
    if not m or pa is None: unsup('call with arguments', t); return False
    depth = 0
    for i, ch in enumerate(m.group(1)):            # the argument list ends at its closing parenthesis (then from ...)
        depth += ch == '('; depth -= ch == ')'
        if depth == 0: argsrc = m.group(1)[:i + 1]; break
    try: call = ast.parse('f' + argsrc, mode='eval').body
    except SyntaxError: unsup('call with arguments', t); return False
    names = [a.arg for a in pa.args]; dflt = [None] * (len(names) - len(pa.defaults)) + list(pa.defaults)
    kw = {k.arg: k.value for k in call.keywords if k.arg}
    vals = {}
    for i, nm in enumerate(names):
        v = call.args[i] if i < len(call.args) else kw.get(nm, dflt[i])
        if v is not None: vals[nm] = v
    tmps = []
    for nm, v in vals.items():                     # all values first (an argument may read another parameter)
        tv = 'pyc__arg_' + nm; tmps.append((nm, tv))
        if not compile_python('%s = %s' % (tv, ast.unparse(v)), quiet=True): unsup('call with arguments', t); return False
    for nm, tv in tmps: compile_python('%s = %s' % (nm, tv), quiet=True)
    return True

def emit_with(expr):
    tr = transition(expr)
    emit(OP['WITH'], *tr)

def say_arg_src(t, stok):
    """the `(k=v, ...)` say arguments after the what string of a say line, as source ('' when not found)"""
    p = t.find(stok)
    if p < 0: return ''
    r = t[p + len(stok):].lstrip()
    if not r.startswith('('): return ''
    import io, tokenize as tk
    depth = 0
    try:
        for tok in tk.generate_tokens(io.StringIO(r).readline):
            if tok.type == tk.OP and tok.string in '([{': depth += 1
            elif tok.type == tk.OP and tok.string in ')]}':
                depth -= 1
                if depth == 0: return r[1:tok.end[1] - 1] if tok.end[0] == 1 else ''
    except (tk.TokenError, IndentationError): return ''
    return ''

def speaker_call(name, what, argsrc, toks, i, t):
    """a say whose speaker is a game object with __call__ (Ren'Py calls it: who(what, *args, interact=True,
    **kwargs)): the arms that pick a Character by store state stay plain says, otherwise the object is called
    (OP_SCALL; its delays / chat log run). The text goes in raw: Ren'Py substitutes it where it is displayed.
    False when the call does not compile (the plain say fallback)."""
    src = G.defines.get(name)
    m_ = re.match(r'\s*([A-Za-z_]\w*)\(', src) if isinstance(src, str) else None
    if not (m_ and m_.group(1) in G.pyclasses and PY.class_idx(m_.group(1)) is not None and PY.find_method(m_.group(1), '__call__')): return False
    if PY.CLASSES.get(m_.group(1)) and PY.CLASSES[m_.group(1)].get('char'): return False
    rest = toks[i + 1:]
    if argsrc == '' and rest and rest[0][1] == '(': return False
    if rest and rest[0][1] == 'with' or (rest and rest[0][1] != '(' ): return False
    call = '%s(%r%s)' % (name, what, (', ' + argsrc) if argsrc.strip() else '')
    tree = PY.parse(call)
    if tree is None: return False
    with PY.Attempt() as at:
        ends = []
        for cond, csrc in speaker_switch(name):
            emit(OP['JMPF'], compile_expr(cond)); fix = len(G.code); emit(-1)
            emit(OP['SAY'], arm_char(csrc), G.s(text_clean(what)), 0)
            emit(OP['JUMP']); ends.append(len(G.code)); emit(-1)
            G.code[fix] = len(G.code)
        n0 = len(G.code)
        ok = PY.compile_stmts(PY.Py2Names().visit(tree).body, PY.Ctx())
        if ok and OP['SCALL'] in G.code[n0:n0 + 1]:
            for e in ends: G.code[e] = len(G.code)
            return True
        at.undo()
    return False

LAST_SAY = {}

# Ren'Py speech bubbles (renpy/common/00speechbubble.rpy): Character(kind=bubble, image="tag") speaks through the
# game's `bubble` screen; per image tag a state {area, properties} (default: bubble.default_area on a cols x rows grid
# and the first of sorted(bubble.properties)), updated by game/bubble.json entries keyed by the line's translation id,
# reset by `scene`. The window gets bubble.properties[key] (window_*) and area = expand_area[key] around the state's.
BUB = 'pyc__bub_'
def bubble_cfg():
    if 'bubble' in G.__dict__: return G.bubble
    G.bubble = None
    if 'bubble' not in SCR.SCREENS: return None
    def lit(name, dflt):
        try: return ast.literal_eval(G.defines[name].strip()) if name in G.defines else dflt
        except Exception: return dflt
    try: pn = ast.parse(G.defines.get('bubble.properties', '').strip(), mode='eval').body
    except SyntaxError: return None
    if not isinstance(pn, ast.Dict): return None
    props = {}
    for k, v in zip(pn.keys, pn.values):
        if isinstance(k, ast.Constant) and isinstance(v, ast.Dict):
            props[k.value] = {kk.value: ast.unparse(vv) for kk, vv in zip(v.keys, v.values) if isinstance(kk, ast.Constant)}
    if not props: return None
    db = {}
    try:
        n = VFSI.find('bubble.json', ('',))
        if n: db = json.loads(VFSI.read(n).decode('utf-8'))
    except Exception: db = {}
    cols, rows = lit('bubble.cols', 24), lit('bubble.rows', 24); da = lit('bubble.default_area', (15, 1, 8, 5))
    xg, yg = G.screen_w / cols, G.screen_h / rows
    tags = set()
    for nm, src in G.defines.items():       # the bubble Characters' image tags (their state resets on `scene`)
        if isinstance(src, str) and re.match(r'\s*Character\(', src) and re.search(r'\bkind\s*=\s*bubble\b', src):
            m = re.search(r'\bimage\s*=\s*([\'"])(\w+)\1', src)
            if m: tags.add(m.group(2))
    G.bubble = dict(props=props, order=sorted(props), expand=lit('bubble.expand_area', {}), db=db if isinstance(db, dict) else {},
                    area=tuple(int(a * g) for a, g in zip(da, (xg, yg, xg, yg))), tags=sorted(tags), tlids=set())
    bubble_screen()
    return G.bubble

def bubble_screen():
    """the bubble screen's `window: id "window"` -> one window per properties key (if pyc__bub_prop == key), each
    with that key's window_* properties and the area the say statement computed (pyc__bub_x/y/w/h)"""
    params, root = SCR.SCREENS['bubble']
    for i, w in enumerate(root.kids):
        if re.match(r'window\b', w.text) and any(re.match(r'id\s+([\'"])window\1', k.text.strip()) for k in w.kids):
            break
    else: return
    arms = []
    for j, key in enumerate(G.bubble['order']):
        arm = Line(w.ind, ('if' if j == 0 else 'elif') + ' %sprop == %r:' % (BUB, key), w.no, w.file)
        win = Line(w.ind + 4, w.text, w.no, w.file)
        extra = ['%s %s%s' % (p, BUB, v) for p, v in (('xpos', 'x'), ('ypos', 'y'), ('xsize', 'w'), ('ysize', 'h'))]
        extra += ['%s %s' % (p[7:], v) for p, v in G.bubble['props'][key].items() if p.startswith('window_')]
        win.kids = [Line(w.ind + 8, t, w.no, w.file) for t in extra] + w.kids
        arm.kids = [win]; arms.append(arm)
    root.kids[i:i + 1] = arms

def say_tlid(toks, i, rest):
    """Ren'Py's translation id of a say statement: <label>_<md5 of Say.get_code() + CRLF, 8 hex>[_n]"""
    def dequote(m):
        c = m.group(1)
        if c == '{': return '{{'
        if c == '[': return '[['
        if c == '%': return '%%'
        if c == 'n': return '\n'
        if c[0] == 'u' and m.group(2): return chr(int(m.group(2), 16))
        return c
    raw = toks[i][1]
    if raw[:1] == 'r' or raw[:3] in ('"""', "'''"): return None
    what = re.sub(r'\\(u([0-9a-fA-F]{1,4})|.)', dequote, re.sub(r'[ \n]+', ' ', raw[1:-1]))
    what = re.sub(r'(?<= ) ', '\\\\ ', what.replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"'))
    code = [x[1] for x in toks[:i]] + ['"%s"' % what]
    if rest:
        if rest[0][1] != 'with' or len(rest) < 2: return None
        code += ['with', ' '.join(x[1] for x in rest[1:])]
    lab = G.__dict__.get('tl_label')
    base = hashlib.md5((' '.join(code) + '\r\n').encode('utf-8')).hexdigest()[:8]
    base = (lab.replace('.', '_') + '_' + base) if lab else base
    tl, n = base, 0
    while tl in G.bubble['tlids']: n += 1; tl = '%s_%d' % (base, n)
    G.bubble['tlids'].add(tl)
    return tl

def bubble_say(tag, tlid):
    """python source run before a bubble Character's say: the tag's state, this line's bubble.json entry, the area"""
    B = G.bubble; p, a = BUB + 'p_' + tag, BUB + 'a_' + tag
    for v in (p, a, BUB + 'prop'): G.vars.setdefault(v, 'None')
    for v in 'xywh': G.vars.setdefault(BUB + v, '0')
    src = ['if %s is None:' % p, '    %s = %r' % (p, B['order'][0]), '    %s = %r' % (a, B['area'])]
    e = B['db'].get(tlid) or {} if tlid else {}
    if isinstance(e.get('properties'), str) and e['properties'] in B['props']: src.append('%s = %r' % (p, e['properties']))
    if isinstance(e.get('area'), list) and len(e['area']) == 4: src.append('%s = %r' % (a, tuple(int(x) for x in e['area'])))
    src.append('%sprop = %s' % (BUB, p))
    for j, key in enumerate(B['order']):
        l_, t_, r_, b_ = B['expand'].get(key) or B['expand'].get(None) or (0, 0, 0, 0)
        src.append('%s %s == %r:' % ('if' if j == 0 else 'elif', p, key))
        src += ['    %sx = %s[0] - %d' % (BUB, a, l_), '    %sy = %s[1] - %d' % (BUB, a, t_),
                '    %sw = %s[2] + %d' % (BUB, a, l_ + r_), '    %sh = %s[3] + %d' % (BUB, a, t_ + b_)]
    return '\n'.join(src)

def bubble_scene():
    """`scene` on master: every bubble tag's state back to the default (Ren'Py bubble.scene_callback)"""
    B = bubble_cfg()
    if not B or not B['tags']: return True
    for t in B['tags']: G.vars.setdefault(BUB + 'p_' + t, 'None')
    return run_py('\n'.join('%sp_%s = None' % (BUB, t) for t in B['tags']))

def run_py(src):
    """converter-made python source -> native code (structured compiler); False (nothing emitted) if it fails"""
    tree = PY.parse(src)
    if tree is None: return False
    with PY.Attempt() as at:
        if PY.compile_stmts(PY.Py2Names().visit(tree).body, PY.Ctx()): return True
        at.undo()
    return False
def compile_say(toks, t):
    who = None; attrs = []; i = 0
    if toks[0][0] == 's' and len(toks) > 1 and toks[1][0] == 's':
        who = ('lit', pystr(toks[0][1])); i = 1
    elif toks[0][0] == 'w':
        who = ('char', toks[0][1]); i = 1
        while i < len(toks) and toks[i][0] == 'w' and toks[i][1] not in ('with',): attrs.append(toks[i][1]); i += 1
        if any(a.startswith('-') for a in attrs) and len(t.split(None, 1)) > 1: attrs = rejoin_words(t.split(None, 1)[1], attrs)
    if i >= len(toks) or toks[i][0] != 's': unsup('say form', t); return False
    what = pystr(toks[i][1]); rest = toks[i + 1:]
    sayargs = say_arg_src(t, toks[i][1]) if rest and rest[0][1] == '(' else ''
    if who and who[0] == 'char' and speaker_call(who[1], what, sayargs, toks, i, t): return True
    if rest and rest[0][1] == '(':
        rest = []; unsup('say arguments', t)
    if who and who[0] == 'char' and who[1] == 'extend':
        if not LAST_SAY: unsup('extend without say', t); return False
        cid, prev = LAST_SAY['c'], LAST_SAY['w']
        suf = text_clean(G.chars[cid].get('what_suffix', '')) if 0 <= cid < len(G.chars) else ''
        if suf and prev.endswith(suf): prev = prev[:-len(suf)]           # (what_suffix / what_italic close: at the very end)
        what = prev + ESC + 'f' + text_clean(what) + suf     # extend: what was shown stays, the rest types on
    else:
        if who is None:      # the narrator: the game's own `define narrator = Character(...)` (its say screen, colours)
            cid = char_id('narrator') if re.match(r'\s*(Character|ADVCharacter)\(', G.defines.get('narrator') or '') else -1
        elif who[0] == 'lit':
            cid = len(G.chars); G.chars.append(dict(name=G.s(text_clean(who[1])), color=0xffffffff, image=-1, nvl=0))
        else: cid = char_id(who[1])
        c = G.chars[cid] if cid >= 0 else {}
        what = text_clean(c.get('what_prefix', '') + what + c.get('what_suffix', ''))
    if not (who and who[0] == 'char' and who[1] == 'extend') and 0 <= cid < len(G.chars) and G.chars[cid].get('bubble'):
        if not run_py(bubble_say(G.chars[cid]['bubble'], say_tlid(toks, i, rest))): unsup('speech bubble state', t)
    LAST_SAY.update(c=cid, w=what)
    G.__dict__.setdefault('say_uses', collections.Counter())[cid] += 1      # the game's main dialogue style (fonts)
    ends = []
    for cond, csrc in (speaker_switch(who[1]) if who and who[0] == 'char' else []):
        # a speaker object's __call__ picks a Character by store state: each arm a say with that Character
        emit(OP['JMPF'], compile_expr(cond)); fix = len(G.code); emit(-1)
        emit(OP['SAY'], arm_char(csrc), G.s(what), len(attrs), *[G.s(a) for a in attrs])
        emit(OP['JUMP']); ends.append(len(G.code)); emit(-1)
        G.code[fix] = len(G.code)
    emit(OP['SAY'], cid, G.s(what), len(attrs), *[G.s(a) for a in attrs])
    for e in ends: G.code[e] = len(G.code)
    if rest and rest[0][1] == 'with': emit_with(' '.join(x[1] for x in rest[1:]))
    return True

def caption_fstring(t):
    """a menu caption -> f-string source: Ren'Py substitutes [name] / [a.b] in captions before the choice screen gets them"""
    o = ''; i = 0
    while i < len(t):
        if t.startswith('[[', i): o += '['; i += 2; continue
        if t[i] == '[':
            j = t.find(']', i)
            nm = re.sub(r'![a-z]+$', '', t[i + 1:j]) if j > 0 else ''
            if j > 0 and re.fullmatch(r'[A-Za-z_][\w.]*(\[\d+\])?', nm): o += '{' + nm + '}'; i = j + 1; continue
        o += {'{': '{{', '}': '}}'}.get(t[i], t[i]); i += 1
    return 'f' + repr(o)

def game_choice_menu(ln, ctx):
    """a menu shown by the game's own choice screen, when that screen takes more than `items` (a custom choice
    protocol: `menu(auto_send=False):` arguments go to it, item arguments become `i.kwargs`): the items are built at
    run time (caption substituted, action = Return(index), the condition leaves an item out), the screen is called
    and the result picks the block. False when the game has no such screen or the menu needs the built-in one."""
    m = re.match(r'menu(?:\s+[\w.]+)?\s*(\(.*\))?\s*:\s*$', ln.text.strip(), re.S)
    if not m: return False
    margs = (m.group(1) or '()')[1:-1].strip()
    try: mkw = {k.arg: k.value for k in ast.parse('f(%s)' % margs, mode='eval').body.keywords}
    except SyntaxError: return False
    mk = set(mkw)
    if '_PspurpMenuEntry' not in G.pyclasses or 'screen' in mk: return False
    nvl = 'nvl' in mk and isinstance(mkw['nvl'], ast.Constant) and mkw['nvl'].value is True
    if nvl:       # menu(nvl=True): the game's nvl screen with its items (the NVL lines so far as its dialogue)
        ps = [p for p, _ in SCR.params_of('nvl')] if 'nvl' in SCR.SCREENS else []
        if ps[:2] != ['dialogue', 'items']: return False
        margs = ', '.join(ast.unparse(k) for k in ast.parse('f(%s)' % margs, mode='eval').body.keywords if k.arg != 'nvl')
        if margs: return False
    else:
        if 'nvl' in mk or 'choice' not in SCR.SCREENS: return False
        ps = [p for p, _ in SCR.params_of('choice')]
        if not ps or ps[0] != 'items' or len(ps) < 2: return False
    items = []
    for k in ln.kids:
        t = k.text.strip()
        if not t: continue
        mm = re.match(r'''("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')\s*(\(.*\))?\s*(?:if\s+(.*?))?\s*:$''', t, re.S)
        if not mm or not k.kids: return False          # a caption line / `set`: the built-in menu
        items.append((pystr(mm.group(1)), (mm.group(2) or '()')[1:-1].strip(), mm.group(3), k))
    if not items: return False
    src = ['pyc__menu_items = []']
    for n, (text, ia, cond, k) in enumerate(items):
        try: kws = ast.parse('f(%s)' % ia, mode='eval').body.keywords if ia else []
        except SyntaxError: return False
        kd = '{%s}' % ', '.join('%r: %s' % (x.arg, ast.unparse(x.value)) for x in kws if x.arg)
        ap = 'pyc__menu_items.append(_PspurpMenuEntry(%s, %d, %s))' % (caption_fstring(text), n, kd)
        src.append(('if %s:\n    %s' % (cond, ap)) if cond else ap)
    tree = PY.parse('\n'.join(src))
    if tree is None: return False
    sid = SCR.screen_id('nvl' if nvl else 'choice')           # (compiled outside the attempt: its action code stays)
    d_ = SCR.DEFS.get(sid, {})
    if not d_.get('root') or not (d_.get('flags', 0) & SCR.F_EXIT): return False
    with PY.Attempt() as at:
        if not PY.compile_stmts(PY.Py2Names().visit(tree).body, PY.Ctx()): at.undo(); return False
        if nvl: t = 'call screen nvl(%s, items=pyc__menu_items)' % SCR.mangle('nvl', 'dialogue')
        else: t = 'call screen choice(pyc__menu_items%s)' % ((', ' + margs) if margs else '')
        n0 = len(G.code)
        if SCR.stmt('call', lex(t), t) is None or len(G.code) == n0 or G.code[n0] != SCR.OP_SCREEN: at.undo(); return False
    ends = []
    for n, (text, ia, cond, k) in enumerate(items):
        emit(OP['JMPF'], compile_expr('_return == %d' % n)); fix = len(G.code); emit(-1)
        compile_block(k.kids, ctx)
        emit(OP['JUMP']); ends.append(len(G.code)); emit(-1)
        G.code[fix] = len(G.code)
    for e in ends: G.code[e] = len(G.code)
    return True

MSET_RX = re.compile(r'set\s+(\w+)\s*$')
def mset_flag(var, text):
    """`menu: set X`: one flag per (set, choice text) = "text in X" ('pspurp__' names: '_' names are engine-only)"""
    import hashlib
    return 'pspurp__mset_%s_%s' % (var, hashlib.md5(text.encode('utf-8')).hexdigest()[:10])

def menu_choice(k):
    m = re.match(r'(".*?(?<!\\)"|\'.*?(?<!\\)\')\s*(?:if\s+(.*))?:$', k.text.strip())
    return (pystr(m.group(1)), m.group(2)) if m else None

def collect_menu_sets(trees):
    """every menu's `set X` line: X's choice texts (so `$ X = set()` / X.remove("t") reset the right flags)"""
    G.msets = {}
    def walk(lines):
        for ln in lines:
            if re.match(r'menu\b', ln.text):
                sv = [MSET_RX.match(k.text.strip()) for k in ln.kids]; sv = [m.group(1) for m in sv if m]
                if sv:
                    for k in ln.kids:
                        c = menu_choice(k) if k.kids and k.text.rstrip().endswith(':') else None
                        if c: G.msets.setdefault(sv[0], set()).add(c[0])
            walk(ln.kids)
    for tr in trees.values(): walk(tr.kids if hasattr(tr, 'kids') else tr)

def menu_set_line(src):
    """$ X = set() / X.clear() / X.add("t") / X.remove("t") / X.discard("t") for a menu set X: its flags"""
    ms = getattr(G, 'msets', {})
    m = re.fullmatch(r'(\w+)\s*=\s*(?:set|list)\(\s*\)|(\w+)\s*=\s*\[\s*\]|(\w+)\.clear\(\s*\)', src.strip())
    if m:
        v = m.group(1) or m.group(2) or m.group(3)
        if v not in ms: return False
        for t in sorted(ms[v]): PY.python_line('%s = False' % mset_flag(v, t))
        return True
    m = re.fullmatch(r'(\w+)\.(add|append|remove|discard)\(\s*((?:"[^"]*"|\'[^\']*\'))\s*\)', src.strip())
    if m and m.group(1) in ms:
        PY.python_line('%s = %s' % (mset_flag(m.group(1), pystr(m.group(3))), m.group(2) in ('add', 'append'))); return True
    return False

def compile_menu(ln, ctx):
    if game_choice_menu(ln, ctx): return
    items = []; cap = None
    sv = [MSET_RX.match(k.text.strip()) for k in ln.kids]; sv = [m.group(1) for m in sv if m]
    sv = sv[0] if sv else None; flags = []
    for k in ln.kids:
        toks = lex(k.text)
        if not toks: continue
        if k.text.rstrip().endswith(':') and k.kids and toks[0][0] == 's':
            m = re.match(r'(".*?(?<!\\)"|\'.*?(?<!\\)\')\s*(?:if\s+(.*))?:$', k.text.strip())
            text = pystr(m.group(1)) if m else pystr(toks[0][1])
            csrc = m.group(2) if m and m.group(2) else None
            if sv:                         # Ren'Py: a choice whose text is in the set is not offered
                f = mset_flag(sv, text); flags.append((f, csrc))
                csrc = 'not %s' % f + (' and (%s)' % csrc if csrc else '')
            cond = compile_expr(csrc) if csrc else -1
            items.append((text_clean(text), cond, k))
        elif toks[0][1] == 'set':
            if not sv: unsup('menu set', k.text)
        elif toks[0][0] in ('s', 'w') and any(x[0] == 's' for x in toks):
            cap = toks
        else:
            unsup('menu line', k.text)
    if cap:
        before = len(G.code); compile_say(cap, ''); say = G.code[before:]; del G.code[before:]
        cid, sid = say[1], say[2]
        if cap[0][0] == 'w' and cap[0][1] == 'extend': cid = -3 - cid      # extend: the player re-shows the line said last at run time
    else: cid, sid = -1, -1
    skip = None
    if flags:                              # no choice left to offer: the menu is skipped (Ren'Py)
        emit(OP['JMPF'], compile_expr(' or '.join('(not %s%s)' % (f, ' and (%s)' % c if c else '') for f, c in flags)))
        skip = len(G.code); emit(-1)
    emit(OP['MENU'], cid, sid, len(items)); slots = []
    for text, cond, k in items:
        emit(G.s(text), cond); slots.append(len(G.code)); emit(-1)
    ends = [skip] if skip is not None else []
    for i_, ((text, cond, k), sl) in enumerate(zip(items, slots)):
        G.code[sl] = len(G.code)
        if flags: PY.python_line('%s = True' % flags[i_][0])
        compile_block(k.kids, ctx)
        emit(OP['JUMP']); ends.append(len(G.code)); emit(-1)
    for e in ends: G.code[e] = len(G.code)

def renpy_call(call, src):
    """common renpy.* statement equivalents -> opcodes; False when not one of them"""
    fn = ast.unparse(call.func); a = call.args; kw = {k.arg: k.value for k in call.keywords if k.arg}
    def arg(i, name):
        v = kw.get(name, a[i] if len(a) > i else None)
        return v
    def const(v, d=None): return v.value if isinstance(v, ast.Constant) else d
    if fn in ('renpy.music.play', 'renpy.sound.play', 'renpy.play', 'renpy.music.queue', 'renpy.sound.queue'):
        f = arg(0, 'filenames')
        if f is None: return False
        chan = const(kw.get('channel'), 'music' if fn.startswith('renpy.music') else 'sound')
        ch = CHANNELS.get(chan, 4); vol = const(kw.get('relative_volume'), 1.0) or 0; fids = AUD.items(ast.unparse(f), ch, float(vol) if isinstance(vol, (int, float)) else 1.0)
        if not fids: return False
        loop = const(kw.get('loop')); loop = AUD.loops(chan) if loop is None else loop; fi = const(kw.get('fadein'), 0) or 0; fo = const(kw.get('fadeout'), 0) or 0
        emit(OP['QUEUE' if fn.endswith('queue') else 'PLAY'], ch, int(fi * 1000), int(fo * 1000), int(bool(loop)), len(fids), *fids)
        return True
    if fn in ('renpy.music.stop', 'renpy.sound.stop'):
        chan = const(kw.get('channel'), 'music' if fn.startswith('renpy.music') else 'sound')
        emit(OP['STOP'], CHANNELS.get(chan, 4), int((const(kw.get('fadeout'), 0) or 0) * 1000)); return True
    if fn in ('renpy.jump', 'renpy.call') and a and isinstance(a[0], ast.Constant):
        emit(OP['JUMP' if fn == 'renpy.jump' else 'CALL']); target(a[0].value); return True
    if fn == 'renpy.with_statement' and a:
        emit_with(ast.unparse(a[0])); return True
    if fn in ('renpy.show', 'renpy.hide') and a and isinstance(a[0], ast.Constant):
        words = a[0].value.split()
        if fn == 'renpy.show':
            z = const(kw.get('zorder'), None) if 'zorder' in kw else None
            if isinstance(z, int) and not isinstance(z, bool) and -32768 <= z < 32768: emit(OP['ZORDER'], z); G.uses_zorder = True
            elif 'zorder' in kw: unsup('show zorder expression', ast.unparse(kw['zorder']))
            for k in set(kw) - {'zorder'}: unsup('renpy.show ' + k + ' (ignored)', ast.unparse(kw[k]))
            emit(OP['SHOW'], tag_id(words[0]), -1, 0, len(words) - 1, *[G.s(w) for w in words[1:]])
        else: emit(OP['HIDE'], tag_id(words[0]), 0)
        return True
    if fn == 'renpy.save':       # the game's own checkpoint saves: the player's last slot (loadable from Load)
        emit(OP['AUTOSAVE']); return True
    if fn == 'renpy.scene':
        emit(OP['SCENE'], 0); return True
    if fn == 'renpy.say' and len(a) >= 2 and isinstance(a[1], ast.Constant):
        who = ast.unparse(a[0]); toks = ([('w', who)] if who != 'None' else []) + [('s', repr(a[1].value))]
        return compile_say(toks, src)
    return False

def inline_call(call, src):
    """a call of a simple game function (def in init python): its body compiled with the arguments substituted"""
    name = call.func.id; params, body = G.funcs[name]
    if G.inline_depth > 4 or call.keywords and any(k.arg is None for k in call.keywords): unsup('python function call', src); return False
    sub = dict(zip(params, [ast.unparse(x) for x in call.args])); sub.update({k.arg: ast.unparse(k.value) for k in call.keywords})
    lines = []
    for ln in body:
        t = ln.strip()
        if not t or t.startswith('#') or t in ('pass', 'return') or t.startswith(('global ', 'return ')): continue
        if t.endswith(':'): unsup('python function with blocks (not inlined)', name); return False
        for p_, v in sub.items(): t = re.sub(r'(?<![\w.])' + re.escape(p_) + r'(?!\w)', lambda m, v=v: v, t)
        lines.append(t)
    G.inline_depth += 1
    start, nfix = len(G.code), len(G.fixups); ok = all(compile_python(t, quiet=True) for t in lines)
    G.inline_depth -= 1
    if not ok: del G.code[start:]; del G.fixups[nfix:]; unsup('python function call (body not supported)', src)
    return ok

def movie_cutscene(call, src):
    """renpy.movie_cutscene(file, delay=None, loops=0, stop_music=True) -> MOVIE fid loops stop_music"""
    a = call.args; kw = {k.arg: k.value for k in call.keywords}
    fn = a[0] if a else kw.get('filename')
    if not isinstance(fn, ast.Constant) or not isinstance(fn.value, str): unsup('movie_cutscene (dynamic file)', src); return False
    n = VFSI.find(fn.value, ('', 'images/', 'movies/', 'video/'))
    if not n: unsup('movie_cutscene file missing', src); return False
    loops = kw.get('loops', a[2] if len(a) > 2 else None)
    loops = loops.value if isinstance(loops, ast.Constant) and isinstance(loops.value, int) else 0
    stopm = kw.get('stop_music')
    stopm = 0 if isinstance(stopm, ast.Constant) and stopm.value is False else 1
    emit(OP['MOVIE'], file_id('movie', (n, False, loops != 0)), loops, stopm)
    return True

NOOP_CALLS = {'renpy.notify', 'renpy.screenshot', 'achievement.grant', 'achievement.sync', 'achievement.progress', 'achievement.register',
              'renpy.save_persistent', 'renpy.block_rollback', 'renpy.fix_rollback', 'renpy.checkpoint', 'renpy.choice_for_skipping',
              'renpy.vibrate', 'renpy.music.set_volume', 'renpy.free_memory', 'renpy.force_autosave', 'renpy.retain_after_load'}
def emit_input(var, call):
    """var = renpy.input(prompt, default=, length=) -> INPUT var slot prompt default maxlen. The typed text lives in a
    reserved string (slot: a 64-byte placeholder the player finds by its \\x7fDYN prefix and keeps in saves)."""
    def const(n):
        if isinstance(n, ast.Call) and ast.unparse(n.func) in ('_', '__') and n.args: n = n.args[0]
        return n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else None
    kw = {k.arg: k.value for k in call.keywords}
    prompt = const(call.args[0]) if call.args else const(kw.get('prompt'))
    default = const(kw['default']) if 'default' in kw else (const(call.args[1]) if len(call.args) > 1 else '')
    ln = kw.get('length'); maxlen = ln.value if isinstance(ln, ast.Constant) and isinstance(ln.value, int) else 24
    slots = G.__dict__.setdefault('input_slots', {})
    if var not in slots: slots[var] = G.s('\x7fDYN%02d' % len(slots) + '.' * 58)
    emit(OP['INPUT'], var_id(var), slots[var], G.s(text_clean(prompt or '')), G.s(default or ''), max(1, min(60, maxlen)))

def compile_python(src, quiet=False):
    src = src.strip()
    if not src or src.startswith('#'): return True
    try: tree = ast.parse(src)
    except SyntaxError:
        unsup('python syntax', src); return False
    ok = True
    for st in tree.body:
        r = PY.obj_stmt(st, src)                # objects: attributes, method calls, locals of a function body
        if r is True: continue
        if r is False:
            if not quiet: unsup('python expression', src)
            ok = False; continue
        if isinstance(st, (ast.Assign, ast.AugAssign)) and isinstance(st.targets[0] if isinstance(st, ast.Assign) else st.target, (ast.Name, ast.Attribute)):
            tgt = ast.unparse(st.targets[0] if isinstance(st, ast.Assign) else st.target)
            v0 = st.value if isinstance(st, ast.Assign) else None
            if isinstance(v0, ast.Call) and ast.unparse(v0.func) == 'renpy.input' and not tgt.startswith(('config.', 'renpy.')):
                emit_input(tgt, v0); continue
            if tgt in ('preferences.afm_enable', '_preferences.afm_enable', 'preferences.text_cps', '_preferences.text_cps'):
                tgt = tgt.lstrip('_')      # auto-forward on/off: a session override (the PSP setting stays); text speed: the
                                           # game's own (persistent) speed, used while the PSP setting is "Game default"
                if isinstance(st, ast.Assign): st = ast.Assign([ast.parse(tgt, mode='eval').body], st.value)
            elif tgt.startswith(('preferences.', '_preferences.')): continue      # player settings: the PSP keeps its own
            if tgt.startswith(('config.', 'renpy.', '_', 'gui.', 'style.')):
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
            a = st.value.args or [k.value for k in st.value.keywords if k.arg == 'delay']
            v = a[0].value if a and isinstance(a[0], ast.Constant) else None
            if a and v is None and not (isinstance(a[0], ast.Constant)):          # renpy.pause(cup_speed): seconds from an expression
                before = LOG.get('expression', 0); e = compile_expr(ast.unparse(a[0]))
                emit(OP['PAUSE'], -2 - e if LOG.get('expression', 0) == before else -1)
            else: emit(OP['PAUSE'], int(v * 1000) if isinstance(v, (int, float)) else -1)
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Attribute) \
                and st.value.func.attr in ('append', 'add', 'remove', 'discard', 'clear') and isinstance(st.value.func.value, (ast.Name, ast.Attribute)):
            tgt = ast.unparse(st.value.func.value); op = st.value.func.attr
            try:
                out = [E_VAR, var_id(tgt)]
                if op != 'clear': emit_e(st.value.args[0], out)
                out += [{'append': E_APPEND, 'add': E_ADD, 'remove': E_REMOVE, 'discard': E_REMOVE, 'clear': E_CLEAR}[op], E_END]
                e = len(G.exprs); G.exprs.extend(out); emit(OP['SET'], var_id(tgt), e)
            except Exception:
                if not quiet: unsup('python list method', src)
                ok = False
        elif isinstance(st, ast.Assign) and isinstance(st.targets[0], ast.Subscript) and isinstance(st.targets[0].value, (ast.Name, ast.Attribute)):
            tgt = ast.unparse(st.targets[0].value)
            try:
                out = [E_VAR, var_id(tgt)]; emit_e(st.targets[0].slice, out); emit_e(st.value, out); out += [E_SETITEM, E_END]
                e = len(G.exprs); G.exprs.extend(out); emit(OP['SET'], var_id(tgt), e)
            except Exception:
                if not quiet: unsup('python item assignment', src)
                ok = False
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and renpy_call(st.value, src):
            pass
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Name) and st.value.func.id in G.funcs:
            ok = inline_call(st.value, src) and ok
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and ast.unparse(st.value.func) == 'renpy.transition' and st.value.args:
            emit_with(ast.unparse(st.value.args[0]))      # the next interaction's transition: shown now, like `with`
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and ast.unparse(st.value.func) == 'renpy.movie_cutscene':
            ok = movie_cutscene(st.value, src) and ok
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
ZLEVEL = int(os.environ.get('ZLEVEL', 6))   # texture zlib level: 6 is ~3.5x faster than 9 for ~3% bigger textures
LONG_SOUND_S = int(os.environ.get('LONG_SOUND_S', 30))
def write_tex(img, path, extra_scale, crop=True, logical=None, off=(0, 0)):
    """img: RGBA PIL at full logical size (or a part of it: logical = full size, off = where img sits in it)
    -> cropped 16-bit texture file"""
    ow, oh = logical or img.size
    a = np.asarray(img)
    alpha = a[:, :, 3]
    has_alpha = (alpha < 250).any()
    ox = oy = 0
    if has_alpha and crop:
        ys, xs = np.nonzero(alpha > 0)
        if len(xs) == 0: xs = ys = np.array([0])
        ox, oy = int(xs.min()), int(ys.min())
        a = a[oy:ys.max() + 1, ox:xs.max() + 1]
    ox, oy = ox + int(off[0]), oy + int(off[1])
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
            tiles.append((tx, ty, tw, th, stride, zlib.compress(buf.astype('<u2').tobytes(), ZLEVEL)))
    hdr = struct.pack('<4sHHHhhHHIH', b'RTX2', fmt, w, h, ox, oy, ow, oh, int(extra_scale * 1000), len(tiles))
    for tx, ty, tw, th, stride, z in tiles: hdr += struct.pack('<HHHHHI', tx, ty, tw, th, stride, len(z))
    path.write_bytes(hdr + b''.join(t[5] for t in tiles))
    return dict(fmt=fmt, w=w, h=h, ox=ox, oy=oy, ow=ow, oh=oh, tiles=len(tiles))

MOVIES = os.environ.get('MOVIES', 'off' if NATIVE else 'on') != 'off'
MOVIE_KBPS = int(os.environ.get('MOVIE_KBPS', 600))     # bitrate of a full-screen 480x272 movie
ANIM_KB = int(os.environ.get('ANIM_KB', 1024))          # texture memory a side_mask frame loop may use
ANIM_FRAMES = 96
def ffprobe(path):
    import json
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,width,height,r_frame_rate:format=duration', '-of', 'json', str(path)],
                       capture_output=True, stdin=subprocess.DEVNULL)
    try: j = json.loads(r.stdout)
    except Exception: return None
    v = next((x for x in j.get('streams', []) if x.get('codec_type') == 'video'), None)
    if not v: return None
    n, _, d = v.get('r_frame_rate', '30/1').partition('/')
    fps = float(n) / float(d or 1) if float(d or 1) else 30.0
    return dict(w=int(v['width']), h=int(v['height']), fps=fps if 1 <= fps <= 120 else 30.0,
                dur=float(j.get('format', {}).get('duration', 0) or 0), audio=any(x.get('codec_type') == 'audio' for x in j['streams']))

def new_tex_entry(im, out, extra=1.0):
    """an extra texture file entry (movie still, animation frame); im is RGBA at (logical size / extra). The id is
    given now; the texture is written by flush_tex (several threads)."""
    fid = len(G.files); f = dict(kind='file', src=None, id=fid); G.files.append(f)
    G.__dict__.setdefault('tex_queue', []).append((f, im, extra, out))
    return fid

def flush_tex(jobs):
    def one(job):
        f, im, extra, out = job
        name = 'img/%04d.tex' % f['id']
        r = write_tex(im, out / name, extra)
        for k in ('ow', 'oh', 'ox', 'oy'): r[k] = int(round(r[k] * extra))
        f.update(r); f['path'] = name
    q = G.__dict__.get('tex_queue', []); G.tex_queue = []
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex: list(ex.map(one, q))

# ---- image ATL blocks (image x: ...) rendered at convert time: contains -> one composite, displayable/pause
# sequences (+ repeat) -> a frame loop (the 'anim' movie kind), static zoom baked into the picture. Animated
# properties (linear/ease ...) are left out: the picture is shown as its displayables stand.
ATL_PROPS = re.compile(r'\b(zoom|xzoom|yzoom|xalign|yalign|xpos|ypos|xanchor|yanchor|alpha)\s+(-?[\d.]+)')

def _resize(im, k):
    if abs(k - 1) < 1e-3: return im
    w, h = max(1, round(im.width * k)), max(1, round(im.height * k))
    return im.resize((w, h), Image.NEAREST if k >= 2 and abs(k - round(k)) < 1e-3 else Image.LANCZOS)

def _ti_font(name, size, cache={}):
    """a game font file (or Ren'Py's DejaVuSans) at a pixel size, None when it can't be loaded"""
    key = (name, size)
    if key not in cache:
        try:
            n = VFSI.find(name, ('', 'fonts/')) if name else None
            cache[key] = ImageFont.truetype(io.BytesIO(VFSI.read(n)), size) if n else \
                ImageFont.truetype(str(HERE / 'DejaVuSans.ttf'), size)
        except Exception: cache[key] = None
    return cache[key]

def text_image(call):
    """Text("literal", font=, size=, color=, text_align=, bold=, outlines=) -> PIL RGBA at source scale, laid out
    like Ren'Py: text tags {font} {size=N|+N|-N|*k} {color} {alpha} {b} {u} {s} {space} change runs ({i} and the
    timing tags are ignored), \\n starts a line, lines wrap at the screen width, text_align places them"""
    if not call.args or not isinstance(call.args[0], ast.Constant) or not isinstance(call.args[0].value, str): return None
    kw = {k.arg: k.value for k in call.keywords if k.arg}
    def lit(n, d=None):
        try: return ast.literal_eval(n) if n is not None else d
        except Exception:
            v = G.defines.get(ast.unparse(n).strip()) if n is not None else None     # a define naming a literal
            try: return ast.literal_eval(v) if v is not None else d
            except Exception: return d
    def dstr(name):
        v = G.defines.get(name, '')
        return pystr(v) if v.startswith(('"', "'")) else None
    def sprops(name):                 # a named style's text properties (style=, {=style}) as literal values
        out = {}
        try:
            for k, v in SCR.style_props(name):
                if k in ('font', 'size', 'color', 'bold', 'text_align', 'outlines'):
                    sv = SCR.try_sval(v)
                    if sv is not None: out[k] = sv
        except Exception: pass
        return out
    sty = lit(kw.get('style'), None)
    sty = sprops(sty) if isinstance(sty, str) else {}
    def opt(k, d=None):
        v = lit(kw.get(k), None) if k in kw else None
        return v if v is not None else sty.get(k, d)
    base = opt('size')
    base = int(base if isinstance(base, (int, float)) else num_define('gui.text_size', 22))
    col = opt('color')
    if not isinstance(col, str): col = lit(ast.parse(G.defines['gui.text_color'], mode='eval').body) if G.defines.get('gui.text_color') else None
    font = opt('font')
    if not isinstance(font, str): font = dstr('gui.text_font')
    st = dict(font=font, size=base, color=hexcolor(col) if isinstance(col, str) and col.startswith('#') else 0xffffffff,
              alpha=1.0, b=bool(opt('bold', False)), u=False, s=False)
    align = opt('text_align', 0.0)
    align = float(align) if isinstance(align, (int, float)) else 0.0
    outl = opt('outlines', [])
    outl = [o for o in outl if isinstance(o, (tuple, list)) and len(o) == 4] if isinstance(outl, (list, tuple)) else []
    raw = call.args[0].value.replace('\\n', '\n').replace('{{', '\x00')
    if re.search(r'\[[A-Za-z_]', raw): return None          # [var] interpolation: changes at run time
    # runs: (state, text) per line
    lines = [[]]; opened = []
    for tok in re.split(r'(\{[^{}]*\})', raw):
        if not tok: continue
        if tok.startswith('{') and tok.endswith('}'):
            body = tok[1:-1].strip(); close = body.startswith('/'); body = body.lstrip('/')
            t, _, arg = body.partition('=')
            if close:
                for i in range(len(opened) - 1, -1, -1):        # the last open tag of that name (tolerates mis-nesting)
                    if opened[i][0] == t: st = dict(st, **opened.pop(i)[1]); break
                continue
            attrs = {'font': ('font', arg.strip()), 'b': ('b', True), 'u': ('u', True), 's': ('s', True)}.get(t)
            if t == '' and arg.strip():                      # {=style}: its font / size / colour / bold
                sp = sprops(arg.strip()); ch = {}
                if isinstance(sp.get('font'), str): ch['font'] = sp['font']
                if isinstance(sp.get('size'), (int, float)): ch['size'] = int(sp['size'])
                if isinstance(sp.get('color'), str) and sp['color'].startswith('#'): ch['color'] = hexcolor(sp['color'])
                if 'bold' in sp: ch['b'] = bool(sp['bold'])
                opened.append((t, {k: st[k] for k in ch})); st = dict(st, **ch); continue
            if t == 'size':
                v = _tag_num(arg, st['size']); attrs = ('size', v) if v else None
            elif t == 'color' and arg.strip().startswith('#'): attrs = ('color', hexcolor(arg.strip()))
            elif t == 'alpha':
                a = arg.strip()
                try: attrs = ('alpha', st['alpha'] * float(a[1:]) if a.startswith('*') else float(a))
                except ValueError: attrs = None
            elif t == 'p':                                       # (no pauses in a picture: a line break)
                lines.append([]); continue
            elif t == 'space':
                try: lines[-1].append((dict(st), None, float(arg)))
                except ValueError: pass
                continue
            if attrs:
                opened.append((t, {attrs[0]: st[attrs[0]]})); st = dict(st); st[attrs[0]] = attrs[1]
            continue
        for k, part in enumerate(tok.replace('\x00', '{').split('\n')):
            if k: lines.append([])
            if part: lines[-1].append((dict(st), part, 0))
    def fnt(s): return _ti_font(s['font'], max(1, int(s['size'])))
    if any(fnt(s) is None for ln in lines for s, t, _ in ln if t): return None
    def wlen(s, t): return fnt(s).getlength(t) if t else 0
    # wrap at the screen width (a Text image is laid out in the whole screen)
    maxw = G.screen_w
    out = []
    for ln in lines:
        cur, w = [], 0.0
        for s, t, sp in ln:
            if t is None: cur.append((s, None, sp)); w += sp; continue
            for word in re.split(r'(\s+)', t):
                if not word: continue
                ww = wlen(s, word)
                if w + ww > maxw and cur and not word.isspace(): out.append(cur); cur, w = [], 0.0
                if not cur and word.isspace(): continue
                cur.append((s, word, 0)); w += ww
        out.append(cur)
    # measure lines: width, ascent, descent
    meas = []
    for ln in out:
        w = sum(wlen(s, t) if t is not None else sp for s, t, sp in ln)
        asc = max([fnt(s).getmetrics()[0] for s, t, _ in ln if t is not None] or [fnt(st).getmetrics()[0]])
        dsc = max([fnt(s).getmetrics()[1] for s, t, _ in ln if t is not None] or [fnt(st).getmetrics()[1]])
        meas.append((w, asc, dsc))
    pad = int(max([abs(o[0]) + max(abs(o[2]), abs(o[3])) for o in outl] or [0])) + 2
    W = int(max(m[0] for m in meas)) + 2 * pad + 2; H = int(sum(m[1] + m[2] for m in meas)) + 2 * pad
    if W <= 2 * pad + 2 or H <= 2 * pad: return Image.new('RGBA', (1, 1))
    im = Image.new('RGBA', (W, H)); dr = ImageDraw.Draw(im)
    def rgba(c, a): return (c & 255, c >> 8 & 255, c >> 16 & 255, int((c >> 24 & 255) * max(0.0, min(1.0, a))))
    y = pad
    for ln, (lw, asc, dsc) in zip(out, meas):
        for layer in list(outl) + [None]:          # outlines first (back to front), then the text
            x = pad + (W - 2 * pad - 2 - lw) * align
            for s, t, sp in ln:
                if t is None: x += sp; continue
                f = fnt(s); by = y + asc - f.getmetrics()[0]
                if layer is None:
                    c = rgba(s['color'], s['alpha']); sw = max(1, round(s['size'] / 40)) if s['b'] else 0
                    dr.text((x, by), t, font=f, fill=c, stroke_width=sw, stroke_fill=c)
                    if s['u']: dr.line((x, y + asc + 2, x + wlen(s, t), y + asc + 2), fill=c, width=max(1, s['size'] // 15))
                    if s['s']: dr.line((x, y + asc * 0.6, x + wlen(s, t), y + asc * 0.6), fill=c, width=max(1, s['size'] // 15))
                else:
                    ow, oc, dx, dy = layer
                    oc = hexcolor(oc) if isinstance(oc, str) and oc.startswith('#') else 0xff000000
                    c = rgba(oc, s['alpha'])
                    dr.text((x + dx, by + dy), t, font=f, fill=c, stroke_width=int(ow) + (max(1, round(s['size'] / 40)) if s['b'] else 0), stroke_fill=c)
                x += wlen(s, t)
        y += asc + dsc
    return im

def text_variant(s):
    """`show text "..."`: the string becomes a rendered picture, a variant of the image tag 'text'"""
    tv = G.__dict__.setdefault('text_variants', {})
    if s in tv: return tv[s]
    attr = 't%d' % len(tv); tv[s] = attr
    ln = Line(0, 'Text(%r)' % s, 0, 'show text'); G.atlimg.append([ln])
    G.images[('text', attr)] = '__atl__%d' % (len(G.atlimg) - 1)
    if 'text' in G.tagidx:          # the tag exists already: its variant list grows
        f = disp_file(G.images[('text', attr)])
        if f: G.tags[G.tagidx['text']]['ent'].append((G.s(attr), 0, file_id(*f), 0))
    return attr

def text_cps_default():
    """the game's default text speed as Ren'Py starts it: default / init-time preferences.text_cps, else
    config.default_text_cps, else 0 (instant); a value that is no plain number counts as 0"""
    for n in ('preferences.text_cps', '_preferences.text_cps', 'config.default_text_cps'):
        v = G.vars.get(n) if n in G.vars and isinstance(G.vars.get(n), str) else G.defines.get(n)
        if isinstance(v, str):
            try: return str(max(0, int(float(v.strip()))))
            except ValueError: pass
    return '0'

def num_define(name, d):
    try: return float(G.defines[name])
    except Exception: return d

def atl_disp_image(expr, depth):
    """displayable expression -> list of (PIL RGBA, ms) at source scale (first frame only for still sources)"""
    try: call = ast.parse(expr.strip(), mode='eval').body
    except SyntaxError: call = None
    if isinstance(call, ast.Call) and ast.unparse(call.func) == 'Text':
        im = text_image(call)
        if im is None: unsup('image ATL: Text with a dynamic string', expr)
        return [(im, 0)] if im is not None else []
    f = disp_file(expr, depth + 1)
    if f is None: return []
    if f[0] == 'cswitch':       # pre-rendered pictures can't switch at run time: the first branch that draws something
        fs = [(G.files[i]['kind'], G.files[i]['src']) for _e, i in G.cswitches[f[1]]]
        f = next((x for x in fs if x != IMG.null_file()), fs[0])
    if f[0] == 'file':
        try:
            return [(src_picture(f[1]), 0)]
        except Exception as e:
            unsup('image ATL: picture unreadable', f'{f[1]}: {e}'); return []
    if f[0] == 'atlimg': return atl_render(G.atlimg[f[1]], depth + 1)[0]
    if f[0] == 'solid':
        v = f[1]; return [(Image.new('RGBA', (G.screen_w, G.screen_h), (v & 255, v >> 8 & 255, v >> 16 & 255, v >> 24 & 255)), 0)]
    unsup('image ATL: displayable kind ' + f[0], expr); return []

def atl_render(kids, depth=0, zoom=True):
    """-> (frames [(PIL RGBA, ms)], loop)"""
    if depth > 6: return [], False
    frames, cur, props, children, loop = [], None, {}, [], False
    for k in kids:
        t = k.text.strip(); tk = lex(t)
        if not tk: continue
        w = tk[0][1]
        if tk[0][0] == 's' or (re.match(r'[A-Za-z_][\w.]*\(', t) and not w in ('linear', 'ease', 'easein', 'easeout')):
            if cur is not None: frames.append((cur, 0))
            src = tk[0][1] if tk[0][0] == 's' else t.rstrip(':')
            got = atl_disp_image(src, depth)
            cur = got[0][0] if got else None
            for m in ATL_PROPS.finditer(t): props.setdefault('child_' + m.group(1), float(m.group(2)))
        elif re.fullmatch(r'\d*\.?\d+', w) or w == 'pause':
            ms = int(float(tk[-1][1]) * 1000) if re.fullmatch(r'\d*\.?\d+', tk[-1][1]) else 0
            if cur is not None: frames.append((cur, ms)); cur = None
            elif frames: frames[-1] = (frames[-1][0], frames[-1][1] + ms)
        elif w == 'contains':
            sub_f, _ = atl_render(k.kids, depth + 1)
            al = {m.group(1): float(m.group(2)) for kk in k.kids for m in ATL_PROPS.finditer(kk.text) if not kk.kids}
            if sub_f: children.append((sub_f[0][0], al))
        elif w in ('block', 'parallel'):
            sub_f, sub_loop = atl_render(k.kids, depth + 1)
            if cur is not None: frames.append((cur, 0)); cur = None
            frames += sub_f; loop = loop or sub_loop
        elif w == 'repeat': loop = True
        elif w in ('linear', 'ease', 'easein', 'easeout', 'on', 'function', 'choice', 'time'): continue
        else:
            for m in ATL_PROPS.finditer(t): props.setdefault(m.group(1), float(m.group(2)))
    if cur is not None: frames.append((cur, 0))
    if children:            # contains: children placed by their own align inside the largest child's box
        W = max(c[0].width for c in children); H = max(c[0].height for c in children)   # (child zoom already applied)
        cv = Image.new('RGBA', (int(W), int(H)))
        for im, al in children:
            x = int(al.get('xpos', 0) * (W if isinstance(al.get('xpos'), float) and al['xpos'] <= 1 else 1) if 'xpos' in al else al.get('xalign', 0) * (W - im.width))
            y = int(al.get('ypos', 0) * (H if isinstance(al.get('ypos'), float) and al['ypos'] <= 1 else 1) if 'ypos' in al else al.get('yalign', 0) * (H - im.height))
            cv.alpha_composite(im, (max(0, min(int(W) - 1, x)), max(0, min(int(H) - 1, y))))
        frames = [(cv, 0)] + frames[1:] if frames else [(cv, 0)]
    z = props.get('zoom', 1.0) if zoom else 1.0
    if 'alpha' in props and props['alpha'] < 1:
        frames = [(_alpha(im, props['alpha']), ms) for im, ms in frames]
    frames = [(_resize(im, z), ms) for im, ms in frames]
    return frames, loop

def _alpha(im, a):
    im = im.copy(); im.putalpha(im.getchannel('A').point(lambda v: int(v * a))); return im

def _atl_pos(props):
    """top-level position the image's own ATL gives it, as (xpos, xanchor, ypos, yanchor) fractions, or None"""
    if not any(k in props for k in ('xalign', 'yalign', 'xpos', 'ypos')): return None
    xa = props.get('xalign'); ya = props.get('yalign')
    return (props.get('xpos', xa if xa is not None else 0.5), props.get('xanchor', xa if xa is not None else 0.5),
            props.get('ypos', ya if ya is not None else 1.0), props.get('yanchor', ya if ya is not None else 1.0))

def _place(im, k, pos, GW, GH):
    """source-scale frame -> (PSP-scale picture of its visible part, logical size, offset in it). With a position
    of its own (pos) the logical box is the game screen and the picture sits where Ren'Py puts it."""
    bb = im.getchannel('A').getbbox() or (0, 0, 1, 1)
    part = im.crop(bb)
    pw, ph = max(1, round(part.width * k)), max(1, round(part.height * k))
    part = part.resize((pw, ph), Image.NEAREST if k >= 1.5 else Image.LANCZOS)
    W, H = im.width * k, im.height * k
    ox, oy = bb[0] * k, bb[1] * k
    if pos is None: return part, (max(1, round(W)), max(1, round(H))), (round(ox), round(oy))
    def px(v, full): return v * full if isinstance(v, float) and abs(v) <= 1.0 else v * G_SC
    x0 = px(pos[0], GW) - pos[1] * W + ox; y0 = px(pos[2], GH) - pos[3] * H + oy
    l, t = max(0, -round(x0)), max(0, -round(y0))
    r, b = min(pw, GW - round(x0)), min(ph, GH - round(y0))
    if r <= l or b <= t: return Image.new('RGBA', (1, 1)), (GW, GH), (0, 0)
    return part.crop((l, t, r, b)), (GW, GH), (round(x0) + l, round(y0) + t)

def atlimg_assets(f, out, sc, stats, res=None):
    """f: an 'atlimg' file entry: atl_compute's result (res, computed on a worker thread) applied to it."""
    res = res or atl_compute(f, out, sc)
    if res[0] == 'none':
        f['kind'] = 'solid'; f['src'] = 0; f.update(w=0, h=0, ox=0, oy=0, ow=1, oh=1, path=''); return None
    if res[0] == 'still':
        f.update(res[1]); f['path'] = res[2]; f['kind'] = 'file'
        stats['atl_still'] += 1; stats['img_out'] += res[1]['bytes']
        return None
    _, placed, LW, LH, ms, loop = res
    first = len(G.files)
    for pic, logical, off in placed:
        cv = Image.new('RGBA', (LW, LH)); cv.alpha_composite(pic, (min(off[0], LW - 1), min(off[1], LH - 1)))
        new_tex_entry(cv, out)
    f.update(kind='anim', path='', w=0, h=0, ox=0, oy=0, ow=LW, oh=LH, fmt=0)
    G.movies.append(dict(fid=f['id'], kind=6, flags=int(loop), first=first, n=len(placed), ticks=int(round(ms * 90)), audio=-1))
    stats['atl_anim'] += 1
    return None

def atl_compute(f, out, sc):
    """the slow part of an image ATL block (rendering, texture writing): no Game state changed, thread-safe.
    -> ('none',) | ('still', write_tex result, path) | ('anim', placed pictures, LW, LH, ms, loop).
    One picture -> a texture; several timed pictures -> a frame loop. Static zoom is baked in; an own position
    (xalign ...) makes it a screen-sized picture."""
    kids = G.atlimg[f['src']]
    props = {}
    for k in kids:
        if not k.kids and not lex(k.text)[:1] == [] and lex(k.text)[0][0] != 's' and lex(k.text)[0][1] not in ('linear', 'ease', 'easein', 'easeout', 'pause'):
            for m in ATL_PROPS.finditer(k.text): props.setdefault(m.group(1), float(m.group(2)))
    frames, loop = atl_render(kids, zoom=False)
    frames = [x for x in frames if x[0] is not None]
    if os.environ.get('DUMP_ATL'):          # debugging: every rendered ATL image as PNG (first frames)
        nm = next((' '.join(k) for k, v in G.images.items() if v == '__atl__%d' % f['src']), str(f['src']))
        for i, (im, ms) in enumerate(frames[:4]): im.save(f"{os.environ['DUMP_ATL']}/{nm}-{i}-{ms}.png")
    _, GW, GH, _, _ = geom()
    if not frames:
        unsup('image ATL block (nothing to draw)', ' / '.join(k.text for k in kids[:3]))
        return ('none',)
    k = sc * props.get('zoom', 1.0); pos = _atl_pos(props)
    if len(frames) == 1 or not any(ms for _, ms in frames):
        pic, logical, off = _place(frames[0][0], k, pos, GW, GH)
        if pos is None and ('xanchor' in props or 'yanchor' in props):
            # the image's own anchor: the logical box is resized so the default anchor (0.5, 1.0) lands on it
            a, b = props.get('xanchor', 0.5), props.get('yanchor', 1.0)
            a = a * k / logical[0] if a > 1 else a; b = b * k / logical[1] if b > 1 else b
            logical = (max(1, round(2 * a * logical[0])), max(1, round(b * logical[1])))
        name = 'img/%04d.tex' % f['id']
        r = write_tex(pic, out / name, 1.0, logical=logical, off=off); r['bytes'] = (out / name).stat().st_size
        return ('still', r, name)
    ms = collections.Counter(m for _, m in frames if m).most_common(1)[0][0]
    seq = []
    for im, d in frames:           # uneven pauses: a picture repeats for its share of the common frame time
        seq += [im] * max(1, round((d or ms) / ms))
    seq = seq[:ANIM_FRAMES]
    placed = [_place(im, k, pos, GW, GH) for im in seq]
    LW = max(p[1][0] for p in placed); LH = max(p[1][1] for p in placed)
    if LW * LH > 1024 * 1024:
        unsup('image ATL frame loop too large (first picture used)', kids[0].text)
        pic, logical, off = placed[0]
        name = 'img/%04d.tex' % f['id']
        r = write_tex(pic, out / name, 1.0, logical=logical, off=off); r['bytes'] = (out / name).stat().st_size
        return ('still', r, name)
    return ('anim', placed, LW, LH, ms, loop)

G_SC = 1.0

# ---- per-asset cache (RENPY_ASSET_CACHE=<dir>): converted pictures / sounds / movies keyed by the source file's
# identity (archive or file, size, mtime, member offset+length) + the conversion parameters + the source of the
# code that converts that kind of asset. A rebuild after a converter update or a re-import redoes only what changed.
ACACHE = os.environ.get('RENPY_ASSET_CACHE') or None
ASSET_MIN_FREE_MB = int(os.environ.get('RENPY_ASSET_CACHE_MIN_FREE_MB', 5120))
_KEYSRC = {}
def _code_hash(kind):
    if kind not in _KEYSRC:
        import inspect, hashlib
        fns = {'img': (write_tex, quant, bayer), 'aud': (), 'mov': (movie_compute, psmf.encode)}[kind]
        _KEYSRC[kind] = hashlib.sha1(''.join(inspect.getsource(f) for f in fns).encode()).hexdigest()
    return _KEYSRC[kind]

def acache_key(kind, name, params):
    if not ACACHE or name is None: return None
    import hashlib
    ident = VFSI.ident(name)
    if ident is None: return None
    return hashlib.sha1(repr((kind, _code_hash(kind), ident, params)).encode()).hexdigest()

def acache_get(key):
    """-> (meta dict, dir Path) or None"""
    if not key: return None
    d = pathlib.Path(ACACHE) / key[:2] / key
    try:
        import json
        meta = json.loads((d / 'meta.json').read_text())
        if any((d / n).stat().st_size != k for n, k in meta.pop('sizes', {}).items()): raise ValueError('cut short')
        os.utime(d)                    # recently used (pruning keeps the newest)
        return meta, d
    except (OSError, ValueError, AttributeError):
        if d.exists(): shutil.rmtree(d, ignore_errors=True)      # damaged (disk full, power cut): made again, acache_put leaves what is there
        return None

def acache_put(key, meta, files):
    """files: {name: bytes}; written to a temp dir, then renamed (a half entry never counts)"""
    if not key: return
    import json, uuid
    d = pathlib.Path(ACACHE) / key[:2] / key
    if d.exists(): return
    try:                           # never fill the disk: no new entries under ASSET_MIN_FREE_MB free
        if shutil.disk_usage(ACACHE if os.path.isdir(ACACHE) else os.path.dirname(ACACHE) or '.').free < ASSET_MIN_FREE_MB << 20: return
    except OSError:
        return
    tmp = d.parent / ('.tmp-' + uuid.uuid4().hex[:8])
    try:
        tmp.mkdir(parents=True)
        for n, b in files.items(): (tmp / n).write_bytes(b)
        (tmp / 'meta.json').write_text(json.dumps(dict(meta, sizes={n: len(b) for n, b in files.items()})))
        os.replace(tmp, d)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)

def _png(im):
    b = io.BytesIO(); im.save(b, 'PNG', compress_level=1); return b.getvalue()

def movie_compute(mv, side, sc, fid, out):
    """the slow part of a movie (ffmpeg): no Game state touched, safe on worker threads. ->
    {'kind': 'fail'} | {'kind': 'still', 'im'} | {'kind': 'video', 'pm', 'w', 'h', 'lw', 'lh', 'still', 'frames', 'ticks',
    'audio'} | {'kind': 'anim', 'frames': [PIL], 'extra', 'lw', 'lh', 'fps', 'cost'}"""
    tmp = out / 'img' / ('mov%04d' % fid); tmp.write_bytes(VFSI.read(mv))
    try:
        pr = ffprobe(tmp); frame = None
        for ss in ('1.0', '0'):
            r = subprocess.run(['ffmpeg', '-v', 'error', '-ss', ss, '-i', str(tmp), '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'png', '-'],
                               capture_output=True, stdin=subprocess.DEVNULL)
            if r.returncode == 0 and r.stdout: frame = r.stdout; break
        if not frame or not pr:
            unsup('movie frame extraction failed', mv); return {'kind': 'fail'}
        im = Image.open(io.BytesIO(frame)).convert('RGB')
        if side:
            w2 = im.width // 2
            im2 = im.crop((0, 0, w2, im.height)).convert('RGBA'); im2.putalpha(im.crop((w2, 0, w2 * 2, im.height)).convert('L')); im = im2
        im = im.convert('RGBA')
        if not MOVIES: return {'kind': 'still', 'im': im}
        lw, lh = max(1, round(im.width * sc)), max(1, round(im.height * sc))
        if not side:
            if lw > SW or lh > SH:                       # never larger than the screen
                k = min(SW / lw, SH / lh); lw, lh = max(1, round(lw * k)), max(1, round(lh * k))
            vw, vh = min(SW, (lw + 15) & ~15), min(SH, (lh + 15) & ~15)
            fps = min(pr['fps'], 30.0)
            kbps = max(120, int(MOVIE_KBPS * vw * vh / (SW * SH)))
            try:
                pm, frames, ticks = psmf.encode(['-i', str(tmp)], vw, vh, fps, kbps)
            except Exception as e:
                unsup('movie encode failed (still used)', f'{mv}: {e}'); return {'kind': 'still', 'im': im}
            return {'kind': 'video', 'pm': pm, 'w': vw, 'h': vh, 'lw': lw, 'lh': lh, 'still': im.resize((lw, lh), Image.LANCZOS),
                    'frames': frames, 'ticks': ticks, 'audio': bool(pr['audio'])}
        # side_mask: colour = left half, alpha = right half -> RGBA frames at PSP scale
        for extra, fps in ((1.0, min(pr['fps'], 12.0)), (2.0, min(pr['fps'], 8.0))):
            W, H = max(1, round(lw / extra)), max(1, round(lh / extra))
            vf = (f'[0:v]fps={fps},split[x][y];[x]crop=iw/2:ih:0:0,scale={W}:{H}[c];[y]crop=iw/2:ih:iw/2:0,scale={W}:{H},format=gray[a];'
                  f'[c][a]alphamerge,format=rgba')
            r = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(tmp), '-filter_complex', vf, '-frames:v', str(ANIM_FRAMES), '-f', 'rawvideo', '-'],
                               capture_output=True, stdin=subprocess.DEVNULL)
            n = len(r.stdout) // (W * H * 4)
            if r.returncode or n < 2: break
            fr = np.frombuffer(r.stdout[:n * W * H * 4], np.uint8).reshape(n, H, W, 4)
            cost = 0
            for a in fr[:, :, :, 3]:
                ys, xs = np.nonzero(a > 0)
                if len(xs): cost += ((xs.max() - xs.min() + 8) & ~7) * (ys.max() - ys.min() + 1) * 2
            if cost <= ANIM_KB * 1024:
                return {'kind': 'anim', 'frames': [Image.fromarray(fr[k], 'RGBA') for k in range(n)], 'extra': extra,
                        'lw': lw, 'lh': lh, 'fps': fps, 'cost': cost}
        unsup('side_mask movie too large for a frame loop (still used)', mv)
        return {'kind': 'still', 'im': im}
    finally:
        tmp.unlink(missing_ok=True)

def movie_cached(f, sc, out):
    """movie_compute through the asset cache"""
    mv, side, loop = f['src']
    key = acache_key('mov', mv, (side, sc, MOVIES, MOVIE_KBPS, ANIM_KB, ANIM_FRAMES, SW, SH))
    hit = acache_get(key)
    if hit:
        m, d = hit
        res = dict(m)
        try:
            if m['kind'] == 'still': res['im'] = Image.open(d / 'still.png').convert('RGBA')
            elif m['kind'] == 'video':
                res['pm'] = (d / 'video.pmf').read_bytes(); res['still'] = Image.open(d / 'still.png').convert('RGBA')
            elif m['kind'] == 'anim':
                res['frames'] = [Image.open(d / ('f%03d.png' % k)).convert('RGBA') for k in range(m['n'])]
            return res
        except (OSError, KeyError, ValueError):
            pass                        # removed meanwhile / incomplete: converted again
    res = movie_compute(mv, side, sc, f['id'], out)
    meta = {k: (v.item() if isinstance(v, np.generic) else v) for k, v in res.items()
            if isinstance(v, (int, float, str, bool, np.integer, np.floating))}
    files = {}
    if res['kind'] == 'still': files['still.png'] = _png(res['im'])
    elif res['kind'] == 'video': files['video.pmf'] = res['pm']; files['still.png'] = _png(res['still'])
    elif res['kind'] == 'anim':
        meta['n'] = len(res['frames'])
        for k, im in enumerate(res['frames']): files['f%03d.png' % k] = _png(im)
    acache_put(key, meta, files)
    return res

def movie_apply(f, res, out, stats, audio_jobs):
    """bookkeeping of a computed movie (Game state, file ids: in order, one thread). Returns the still image when
    the entry becomes a plain texture, None when handled."""
    mv, side, loop = f['src']
    if res['kind'] == 'fail':
        f['kind'] = 'solid'; f['src'] = 0; f.update(w=0, h=0, ox=0, oy=0, ow=geom()[1], oh=geom()[2], path=''); return None
    stats['movies'] += 1
    if res['kind'] == 'still': f['kind'] = 'file'; return res['im']
    if res['kind'] == 'video':
        name = 'vid/%04d.pmf' % f['id']; (out / 'vid').mkdir(exist_ok=True); (out / name).write_bytes(res['pm'])
        still = new_tex_entry(res['still'], out)
        aud = -1
        if res['audio']:
            kind = 'mp3' if f['id'] in G.movie_music else 'pcm'; known = (kind, mv) in G.fidx       # (the same movie again, or its sound played too: one record, one file)
            aud = file_id(kind, mv); G.aud_whole.add(aud)
            if not known: audio_jobs.append(G.files[aud])
        f.update(kind='movie', path=name, w=res['w'], h=res['h'], ox=0, oy=0, ow=res['lw'], oh=res['lh'], fmt=0)
        G.movies.append(dict(fid=f['id'], kind=5, flags=int(loop) | (2 if aud >= 0 else 0), first=still, n=res['frames'], ticks=res['ticks'], audio=aud))
        stats['movies_video'] += 1; stats['video_bytes'] += len(res['pm'])
        return None
    first = len(G.files)
    for im in res['frames']: new_tex_entry(im, out, res['extra'])
    f.update(kind='anim', path='', w=0, h=0, ox=0, oy=0, ow=res['lw'], oh=res['lh'], fmt=0)
    G.movies.append(dict(fid=f['id'], kind=6, flags=int(loop), first=first, n=len(res['frames']), ticks=int(round(90000 / res['fps'])), audio=-1))
    stats['movies_anim'] += 1; stats['anim_kb'] += int(res.get('cost', 0)) // 1024
    return None

AUDIO_ARGS = {   # ffmpeg output arguments per sound kind (part of the asset cache key)
    # LAME's quality/speed setting: voice at 7 (twice as fast as the default, same size, fine for 48 kbps speech),
    # music at 5
    'voice': ['-vn', '-map_metadata', '-1', '-ar', '44100', '-ac', '1', '-b:a', '48k', '-compression_level', '7', '-id3v2_version', '0'],
    'mp3': ['-vn', '-map_metadata', '-1', '-ar', '44100', '-ac', '2', '-b:a', '64k', '-compression_level', '5', '-id3v2_version', '0'],
    'pcm': ['-vn', '-ar', '22050', '-ac', '1', '-f', 's16le'],
}
# settings (command line --music-kbps / --effects, or the environment)
def _kbps(v): return int(v) if v.isdigit() else v      # anything else is refused by sound_settings_check()
OLD_PAKS = []               # --old-pak: audio_ids.read_old of each
MUSIC_KBPS = _kbps(os.environ.get('RENPY_MUSIC_KBPS', '64'))      # music MP3 bit rate: 64 80 96 112 128
MUSIC_RATES = (64, 80, 96, 112, 128)
EFFECTS = os.environ.get('RENPY_EFFECTS', 'stereo')           # mono: 22 kHz mono; stereo: 22 kHz stereo; full: 44.1 kHz stereo (default: owner 2026-12-28)
EFFECT_MODES = ('mono', 'stereo', 'full')
EFFECT_BYTES = 22050 * 2 * 15    # an effect is played from RAM (3 at a time): no setting takes more than 15 s of 22 kHz mono
FMT_22K, FMT_11K, FMT_44K, FMT_STEREO, FMT_CUT = 0, 1, 2, 4, 8      # sound files' fmt (vn_audio.h VN_CLIP_*); above 1: script format 8

def sound_settings_check():
    if MUSIC_KBPS not in MUSIC_RATES: raise SystemExit(f'--music-kbps / RENPY_MUSIC_KBPS {MUSIC_KBPS}: one of {", ".join(map(str, MUSIC_RATES))}')
    if EFFECTS not in EFFECT_MODES: raise SystemExit(f'--effects / RENPY_EFFECTS {EFFECTS}: one of {", ".join(EFFECT_MODES)}')

def audio_args(kind):
    a = AUDIO_ARGS[kind]
    return [f'{MUSIC_KBPS}k' if x == '64k' else x for x in a] if kind == 'mp3' else a

def effect_rich(x, full):
    """the stereo / 44.1 kHz form of an effect. x: 44.1 kHz stereo samples (frames, 2), float32. -> (rate, stereo) worth
    keeping, best first; empty when 22 kHz mono loses nothing or everything better is over EFFECT_BYTES. Stereo only when
    the channels differ (side under -40 dB of the mid = mono), 44.1 kHz only when there is sound above 10 kHz (over -60 dB)."""
    mid, side = x.mean(axis=1), (x[:, 0] - x[:, 1]) / 2
    pm, ps = float((mid ** 2).sum()), float((side ** 2).sum())
    st = ps > 1e-4 * max(pm, 1e-9) and ps > 0
    hi = False
    if full and len(x):
        e = np.zeros(1025); w = np.hanning(2048).astype(np.float32)
        for c in ((mid, side) if st else (mid,)):
            c = (c[:len(c) // 2048 * 2048] if len(c) >= 2048 else np.pad(c, (0, 2048 - len(c)))).reshape(-1, 2048)     # (a padded end would ring over the whole band)
            for i in range(0, len(c), 64): e += (np.abs(np.fft.rfft(c[i:i + 64] * w, axis=1)) ** 2).sum(axis=0)
        hi = bool(e[int(10000 / 44100 * 2048):].sum() > 1e-6 * max(e.sum(), 1e-9))
    want = [(44100, st)] * hi + [(22050, True)] * st
    return [(r, s) for r, s in want if (r, s) != (22050, False) and len(x) * r // 44100 * (4 if s else 2) <= EFFECT_BYTES]
def ncpu(): return max(1, os.cpu_count() or 2)

def convert_assets(out):
    (out / 'img').mkdir(parents=True, exist_ok=True); (out / 'aud').mkdir(exist_ok=True)
    sc, GW, GH, _, _ = geom(); audio_jobs = []; img_jobs = []; G.assets_phase = True
    stats = collections.Counter()
    import concurrent.futures, threading
    jobs = int(os.environ.get('JOBS', min(8, ncpu())))
    # movies: the ffmpeg work on several threads (each ffmpeg uses a few hundred MB at most: half the cores)
    movs = [f for f in G.files if f['kind'] == 'movie']
    with concurrent.futures.ThreadPoolExecutor(max(1, min(jobs, ncpu() // 2 or 1))) as ex:
        mres = dict(zip([f['id'] for f in movs], ex.map(lambda f: movie_cached(f, sc, out), movs)))
    phase('movies')
    global G_SC
    G_SC = sc
    atls = [f for f in G.files if f['kind'] == 'atlimg']
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        ares = dict(zip([f['id'] for f in atls], ex.map(lambda f: atl_compute(f, out, sc), atls)))
    phase('atl')
    for f in list(G.files):
        if f['kind'] == 'solid':
            f.update(w=0, h=0, ox=0, oy=0, ow=GW, oh=GH, path=''); continue
        if f['kind'] == 'movie':      # hardware video (PSMF) / frame loop (side_mask) / still frame
            im = movie_apply(f, mres[f['id']], out, stats, audio_jobs)
            if im is None: continue
            data = b''
        elif f['kind'] == 'flakes':          # moving particles: as big as the screen (section PART)
            f.update(w=0, h=0, ox=0, oy=0, ow=round(G.screen_w * sc), oh=round(G.screen_h * sc), path=''); continue
        elif f['kind'] in ('cswitch', 'group', 'each'):
            f.update(w=0, h=0, ox=0, oy=0, ow=0, oh=0, path=''); continue
        elif f['kind'] == 'dyntext':        # drawn by the player from its font: template, size, colour, anchor
            sid, px10, rgba, ax, ay = f['src']
            f.update(w=px10, h=0, ox=ax, oy=ay, ow=0, oh=0, path=G.strings[sid], fmt=0, color=rgba); continue
        elif f['kind'] == 'atlimg':
            atlimg_assets(f, out, sc, stats, ares[f['id']]); continue
        elif f['kind'] in ('mp3', 'pcm', 'voice'):
            audio_jobs.append(f); continue
        elif f['kind'] == 'part': continue        # (after the sounds: AUD.finish)
        else:
            data = None; im = None
        if f['kind'] == 'file': img_jobs.append((f, data, im))
    flush_tex(jobs)
    phase('bookkeeping+frames')
    lock = threading.Lock(); bench = {'done': False}
    def conv_img(job):
        # pictures are independent: several threads (PIL resize, numpy and zlib release the GIL)
        f, data, im = job
        name = 'img/%04d.tex' % f['id']
        crop = f['src'] not in G.nocrop
        src, rc, zoom = (f['src'][1], f['src'][2], f['src'][3]) if isinstance(f['src'], tuple) and f['src'][0] == 'img' else (f['src'], -1, 1.0)
        ops = f['src'][4] if isinstance(f['src'], tuple) and f['src'][0] == 'img' and len(f['src']) > 4 else ()
        masks = tuple(VFSI.ident(o[1]) for o in ops if o[0] == 'mask')        # (another picture: part of the cache key)
        if rc >= 0: f['color'] = rc + 1           # recolour spec (RCL1) + 1
        key = acache_key('img', src, (sc, crop, TILE, ZLEVEL, 'lanczos', 2048) + ((zoom, rc >= 0) if src != f['src'] else ()) + ((ops,) if ops else ()) + ((masks,) if masks else ())) if im is None and data is None and isinstance(src, str) else None
        hit = acache_get(key)
        if hit:
            try: shutil.copyfile(hit[1] / 'tex', out / name)
            except OSError: hit = None          # removed meanwhile (cache cleared): convert it again
        if hit:
            r, d = hit
            with lock:
                stats['img_in'] += r.pop('src_bytes', 0)
                f.update(r); f['path'] = name; stats['tiled'] += f['tiles'] > 1; stats['img_out'] += (out / name).stat().st_size
                stats['img_cached'] += 1
            return
        if isinstance(src, tuple) and src and src[0] == 'grad': im = IMG.grad_image(src[1]); src = None; key = None
        if isinstance(src, tuple) and src and src[0] == 'box':          # a sized Solid (IMG.sized_solid)
            c = src[3]; im = Image.new('RGBA', (src[1], src[2]), (c & 255, c >> 8 & 255, c >> 16 & 255, c >> 24 & 255)); src = None; key = None
        if data is None and im is None: data = VFSI.read(src)
        data = data or b''
        if f['kind'] == 'file':
            if im is None:
                try: im = open_picture(data, src)
                except (OSError, SyntaxError, ValueError, MemoryError, Image.DecompressionBombError) as e:     # one unreadable picture: transparent, reported
                    unsup('image file unreadable', '%s: %s' % (src, e))
                    im = Image.new('RGBA', (1, 1), (0, 0, 0, 0)); key = None     # (not cached)
            im = im.convert('RGBA')
            try: im = src_ops(im, ops)
            except (OSError, SyntaxError, ValueError, OverflowError, MemoryError) as e: unsup('image file unreadable', 'mask of %s: %s' % (src, e)); key = None
            zx, zy = zoom if isinstance(zoom, tuple) else (zoom, zoom)        # (xzoom, yzoom): negative = mirrored
            nw, nh = max(1, round(im.width * sc * abs(zx))), max(1, round(im.height * sc * abs(zy)))
            extra = 1.0
            if max(nw, nh) > 2048:      # tiled above 512; beyond 2048 px store smaller and draw scaled up
                extra = max(nw, nh) / 2048; nw, nh = max(1, round(nw / extra)), max(1, round(nh / extra))
            im = im.resize((nw, nh), Image.LANCZOS)
            if zx < 0: im = im.transpose(Image.FLIP_LEFT_RIGHT)
            if zy < 0: im = im.transpose(Image.FLIP_TOP_BOTTOM)
            im = bake_ops(im, ops)
            r = IMG.write_tex_t8(im, out / name, extra, crop=crop) if rc >= 0 else write_tex(im, out / name, extra, crop=crop)
            r['ow'], r['oh'] = int(round(r['ow'] * extra)), int(round(r['oh'] * extra))
            r['ox'], r['oy'] = int(round(r['ox'] * extra)), int(round(r['oy'] * extra))
            size = (out / name).stat().st_size
            if key: acache_put(key, dict(r, src_bytes=len(data)), {'tex': (out / name).read_bytes()})
            with lock:
                f.update(r); f['path'] = name
                stats['tiled'] += f['tiles'] > 1
                stats['img_in'] += len(data); stats['img_out'] += size
                if not bench['done'] and f['fmt'] == 0 and f['w'] >= 400:   # PNG copy of one background for the load benchmark
                    bench['done'] = True; im.convert('RGB').save(out / 'img/bench.png'); (out / 'img/bench.txt').write_text(name)
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        list(ex.map(conv_img, img_jobs))
    phase('images')
    IMG.group_sizes(sc)
    (out / 'aud/work').mkdir(exist_ok=True)
    def conv_audio(f):
        ext = 'pcm' if f['kind'] == 'pcm' else 'mp3'
        name = AID.name(f); work = out / 'aud/work' / ('%04d.%s' % (f['id'], ext))      # (gets its name when it is complete)
        args = audio_args(f['kind']); rng = (['-ss', '%.4f' % f['ss']] + (['-to', '%.4f' % f['to']] if f['to'] >= 0 else [])) if 'ss' in f else []      # (AUD.long_parts)
        key = acache_key('aud', f['src'], (f['kind'], args + rng, LONG_SOUND_S) + (('aud-v3', EFFECTS) if ext == 'pcm' else ('aud-v2',)))
        hit = acache_get(key)
        if hit:
            try: shutil.copyfile(hit[1] / 'out', work); os.replace(work, out / name)
            except OSError: hit = None
        if hit:
            m, d = hit
            f['fmt'] = m['fmt']
            if m.get('cut'): f['cut'] = 1
            f.update(path=name, w=0, h=0, ox=0, oy=0, ow=0, oh=0)
            return m['in'], (out / name).stat().st_size, 1
        t0 = time.time()
        data = VFSI.read(f['src'])
        # the sound goes to ffmpeg through a pipe (no temp copy on disk); movies' sound tracks need a seekable file
        piped = not str(f['src']).lower().endswith(('.webm', '.ogv', '.mp4', '.mkv', '.avi', '.mpg', '.mpeg', '.m2v', '.m4a'))
        tmp = work.with_suffix('.src')
        if not piped: tmp.write_bytes(data)
        def ff(a, dst, **kw):
            return subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', '-' if piped else str(tmp)] + rng + a + [dst], input=data if piped else None,
                                  stdin=None if piped else subprocess.DEVNULL, **kw)
        r = ff(args, str(work), stderr=subprocess.PIPE)
        if r.returncode:            # no sound stream (a video-only .webm played as sound) / damaged file: a short silence, reported
            err = (r.stderr or b'').decode('utf-8', 'replace').strip().splitlines()
            unsup('audio file unreadable or without sound (silence)', '%s: %s' % (f['src'], err[-1] if err else 'ffmpeg rc %d' % r.returncode))
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'anullsrc=r=22050:cl=mono', '-t', '0.1'] + args + [str(work)],
                           check=True, stdin=subprocess.DEVNULL)
            key = None              # (not cached: the next conversion reports it again)
        f['fmt'] = FMT_22K
        size = work.stat().st_size if ext == 'pcm' else 0
        if ext == 'pcm' and EFFECTS != 'mono' and not r.returncode and size <= EFFECT_BYTES:
            pcm = lambda rate, st: np.frombuffer(ff(['-vn', '-ar', str(rate), '-ac', '2' if st else '1', '-f', 's16le'], '-', stdout=subprocess.PIPE, check=True).stdout, '<i2')
            x = pcm(44100, True).reshape(-1, 2)
            for rate, st in effect_rich(x.astype(np.float32), EFFECTS == 'full'):
                y = x if (rate, st) == (44100, True) else pcm(rate, st)
                if y.nbytes > EFFECT_BYTES: continue
                y.tofile(work); f['fmt'] = (FMT_44K if rate == 44100 else FMT_22K) | (FMT_STEREO if st else 0); break
        if size > EFFECT_BYTES:         # long sound (ambience loops): 11 kHz
            # ffmpeg's resampler (an average of sample pairs mirrored what is above 5.5 kHz into the sound)
            ff(['-vn', '-ar', '11025', '-ac', '1', '-f', 's16le'], str(work), check=True)
            x = np.fromfile(work, '<i2').astype(np.float32)
            f['fmt'] = FMT_11K
            N, F = 11025 * LONG_SOUND_S, 11025
            if len(x) > N + F:        # RAM: keep LONG_SOUND_S seconds; the cut is cross-faded so it still loops cleanly
                y = x[:N].copy(); r = np.linspace(0, 1, F, dtype=np.float32)
                y[:F] = y[:F] * r + x[N:N + F] * (1 - r)
                x = y; f['cut'] = 1
            x.clip(-32768, 32767).astype('<i2').tofile(work)
        if not piped: tmp.unlink()
        f.update(path=name, w=0, h=0, ox=0, oy=0, ow=0, oh=0)
        if key: acache_put(key, {'fmt': f['fmt'], 'cut': f.get('cut', 0), 'in': len(data)}, {'out': work.read_bytes()})
        os.replace(work, out / name)
        with lock: AUD_T[f['kind']] += time.time() - t0; AUD_T[f['kind'] + '_n'] += 1; AUD_T[f['kind'] + '_mb'] += len(data) / 1e6
        return len(data), (out / name).stat().st_size, 0
    for f in audio_jobs: AID.name(f)        # (in script order, not the threads')
    # ffmpeg processes: one per core (sound files are small; RAM stays low)
    with concurrent.futures.ThreadPoolExecutor(int(os.environ.get('AUDIO_JOBS', ncpu()))) as ex:
        for a_in, a_out, cached in ex.map(conv_audio, audio_jobs):
            stats['aud_in'] += a_in; stats['aud_out'] += a_out; stats['aud_cached'] += cached
    def one_more(f): audio_jobs.append(f); a_in, a_out, cached = conv_audio(f); stats['aud_out'] += a_out; stats['aud_cached'] += cached
    for i in AUD.long_parts(one_more): f = G.files[i]; (out / f['path']).unlink(); f['path'] = ''
    shutil.rmtree(out / 'aud/work')
    AUD.finish()
    stats['sounds_cut'] = sum(1 for f in audio_jobs if f.get('cut') and f['path'])
    phase('audio')
    return stats

INLINE_CP0 = 0xF0000
INLINE_ADV = {}                        # inline picture cp -> advance per text px (build_font)
def inline_cp(name):
    """{image=NAME} in text -> a private-use character; build_font gives it a blank glyph + NAME's picture (drawn like
    a colour emoji). Strings the player builds at run time keep the tag: font.bin IMG1 maps the name for the player"""
    name = ' '.join(name.split())
    d = G.__dict__.setdefault('inline_imgs', {})
    if name not in d: d[name] = INLINE_CP0 + len(d)
    return chr(d[name])

def inline_pic(name):
    """(RGBA picture, width, height in game px) of an {image=NAME} text tag (an image name or a file), or None"""
    expr = G.images.get(tuple(name.split()))
    m = re.match(r'(?:Transform|At)\(\s*([\'"][^\'"]+[\'"])', expr or '')   # (the size is read below: not "dropped")
    # build_font runs after convert_assets: file entries disp_file registers now (layered images, zoomed switches)
    # never get pictures/sizes and break script.bin; only a plain file is used here, so drop any it added
    n0 = len(G.files)
    src = disp_file(m.group(1) if m else expr) if expr else None
    if len(G.files) > n0:
        del G.files[n0:]
        for k in [k for k, v in G.fidx.items() if v >= n0]: del G.fidx[k]
    if not src:
        n = VFSI.find(name, ('', 'images/'))
        src = ('file', n) if n else None
    if not src or src[0] != 'file': unsup('text tag {image}: not a plain picture (dropped)', name); return None
    try: im = open_picture(VFSI.read(src[1]), src[1]).convert('RGBA')
    except Exception: unsup('text tag {image}: unreadable picture (dropped)', name); return None
    w, h = im.size; e = expr or ''
    def kw(k):
        m = re.search(r'\b%s\s*=\s*([\d.]+)' % k, e)
        return float(m.group(1)) if m else None
    xs, ys, zm = kw('xsize'), kw('ysize'), kw('zoom')
    if zm: w, h = w * zm, h * zm
    if xs and ys and re.search(r'fit\s*=\s*[\'"](contain|scale-down)', e): f = min(xs / w, ys / h); w, h = w * f, h * f
    elif xs and ys: w, h = xs, ys
    elif ys: w, h = (w * ys / h, ys)
    elif xs: w, h = (xs, h * xs / w)
    return im, w, h

EMOJI_ZW = {0x200D, 0xFE0E, 0xFE0F, 0x20E3} | set(range(0x1F3FB, 0x1F400))   # joiners, selectors, keycap, skin tones: zero width
def emoji_chars(chars, ttf):
    """{char: 'e' (a colour picture) or 'z' (zero width), None: (emoji font, render px, ascent)} for the code points
    Ren'Py draws with its emoji font (TwemojiCOLRv0, the game's or its runtime's) - those the text font lacks"""
    cand = [c for c in chars if ord(c) >= 0x2100 and (ord(c) >= 0x1F000 or 0x2300 <= ord(c) < 0x2C00 or ord(c) in EMOJI_ZW)]
    if not cand: return {}
    n = VFSI.find('TwemojiCOLRv0.ttf', ('', 'fonts/'))
    try:
        if n: raw = VFSI.read(n)
        else:
            p = next((q for q in (VFSI.gdir.parent / 'renpy' / 'common' / 'TwemojiCOLRv0.ttf', HERE / 'TwemojiCOLRv0.ttf') if q.exists()), None)
            if p is None: return {}
            raw = p.read_bytes()
        epx = 64 if NATIVE else 32
        ef = ImageFont.truetype(io.BytesIO(raw), epx)
    except Exception: return {}
    def draw(font, ch):
        im = Image.new('RGBA', (font.size * 2, font.size * 2))
        ImageDraw.Draw(im).text((0, 0), ch, font=font, embedded_color=True); return im.tobytes() if im.getbbox() else None
    nd = {}
    def has(font, ch):
        try:
            if id(font) not in nd: nd[id(font)] = draw(font, '\U0010FFFD')
            d = draw(font, ch); return d is not None and d != nd[id(font)]
        except Exception: return False
    r = {}
    for c in cand:
        if ord(c) in EMOJI_ZW: r[c] = 'z'
        elif has(ef, c): r[c] = 'e'          # (Ren'Py: emoji-font characters come from the emoji font)
    if r: r[None] = (ef, epx, ef.getmetrics()[0])
    return r

def font_glyphs(chars, ttf, size, emo=None):
    fb = next((p for p in (HERE / 'DejaVuSans.ttf', pathlib.Path('/usr/share/fonts/TTF/DejaVuSans.ttf')) if p.exists()), None)
    try: font = ImageFont.truetype(io.BytesIO(ttf), size) if ttf else ImageFont.truetype(str(fb), size)
    except Exception: font = ImageFont.truetype(str(fb), size)
    asc, desc = font.getmetrics()
    gl = []
    SS = int(os.environ.get('FONT_SS', 4))
    try: big = font.font_variant(size=size * SS) if SS > 1 and size < 40 else None
    except Exception: big = None
    if big is not None:            # a pixel font (hinted glyphs already all-or-nothing): kept crisp, no supersampling
        t_ = Image.new('L', (size * 4, size * 2), 0); ImageDraw.Draw(t_).text((2, 2), 'HAmeo', font=font, fill=255)
        px_ = [v for v in t_.getdata() if v]
        if px_ and sum(1 for v in px_ if v > 240) >= 0.9 * len(px_): big = None
    ef = emo[None][0].font_variant(size=size) if emo and emo.get(None) else None
    for ch in chars:
        if ord(ch) in INLINE_ADV:      # {image=} picture: a blank glyph as wide as the picture at this text size
            gl.append((ord(ch), Image.new('L', (1, 1), 0), 0, 0, min(255, max(1, int(round(INLINE_ADV[ord(ch)] * size))))))
            continue
        if emo and ch in emo:          # emoji: a blank glyph with the emoji font's advance (the player draws the picture)
            gl.append((ord(ch), Image.new('L', (1, 1), 0), 0, 0, 0 if emo[ch] == 'z' or ef is None else min(255, int(round(ef.getlength(ch))))))
            continue
        if big is not None:        # drawn at SS x the size and box-filtered down: unhinted shapes, like Ren'Py's text
            bb4 = big.getbbox(ch)  # scaled to the screen (hinting at 10-13 px moved stems: "com e" gaps)
            x0, y0 = bb4[0] // SS, bb4[1] // SS; x1, y1 = -(-bb4[2] // SS), -(-bb4[3] // SS)
            w, h = max(0, x1 - x0), max(0, y1 - y0)
            im = Image.new('L', (w + 2, h + 2), 0)
            if w and h:
                im4 = Image.new('L', ((w + 2) * SS, (h + 2) * SS), 0)
                ImageDraw.Draw(im4).text(((1 - x0) * SS, (1 - y0) * SS), ch, font=big, fill=255)
                im = im4.resize(im.size, Image.BOX)
            bb = (x0, y0)
        else:
            bb = font.getbbox(ch)
            w, h = max(0, bb[2] - bb[0]), max(0, bb[3] - bb[1])
            im = Image.new('L', (w + 2, h + 2), 0)
            if w and h: ImageDraw.Draw(im).text((1 - bb[0], 1 - bb[1]), ch, font=font, fill=255)
        gl.append((ord(ch), im, bb[0] - 1, bb[1] - 1, font.getlength(ch)))     # exact advance (font.bin: rounded + ADVF)
    return gl, asc, desc

def build_font(out, fonts):
    """fonts: [(ttf, px)] -> font.bin (RFN1, one atlas; identical (ttf, px) pairs share one entry). Returns (glyphs, index map)"""
    chars = sorted({c for s in G.strings for c in s if ord(c) >= 32} | {chr(c) for c in range(32, 127)} | set('…’‘“”—–'))
    for s in G.strings:                # {image=} tags in strings the player expands at run time (python values)
        if '{image=' in s:
            for m in re.finditer(r'\{image=([^}]+)\}', s): inline_cp(m.group(1))
    base_size = num(str(G.defines.get('gui.text_size', '22'))) or 22
    inl = {}                           # cp -> (picture, w, h) in game px; sized relative to the default text size
    for name, cp in getattr(G, 'inline_imgs', {}).items():
        r = inline_pic(name)
        if r: inl[cp] = r
    INLINE_ADV.clear(); INLINE_ADV.update({cp: r[1] / base_size for cp, r in inl.items()})
    chars = [c for c in chars if not INLINE_CP0 <= ord(c) < INLINE_CP0 + 0x10000]
    emo = emoji_chars(chars, fonts[0][0] if fonts else None)       # colour emoji: blank glyphs + pictures (EMJ1)
    chars = sorted([c for c in chars if c not in emo][:1500] + [c for c in emo if c is not None] + [chr(cp) for cp in inl])
    uniq = []; fmap = []
    for f in fonts:
        key = (hash(f[0]) if f[0] else None, f[1])
        if key not in [u[0] for u in uniq]: uniq.append((key, f))
        fmap.append([u[0] for u in uniq].index(key))
    # at most 12 atlas entries (the player's limit): merge the nearest sizes, same font first; the four base fonts
    # (dialogue, names, menus, choices) are kept; Text size variants go first
    variant = {fmap[j] for i, (a, b) in getattr(G, 'font_vars', {}).items() for j in (a, b) if j < len(fmap)}
    base = {fmap[i] for i in range(min(4, len(fmap)))}
    for i in getattr(G, 'font_keep', []):
        if len(base) >= 8: break
        if 0 <= i < len(fmap): base.add(fmap[i])
    members = [[u[0][1]] for u in uniq]            # the sizes each entry stands for (merges chain: 29 -> 28 -> 27 ...)
    # PSP: up to FONT_ENTRIES atlas entries (the player takes 96), fewer while the atlas would pass 1024 px (one merge
    # at a time, down to 12). 12 merged every size of a face into one (a game's 8 / 10 / 13 px sans all drew at 11)
    limit = 96 if NATIVE else int(os.environ.get('FONT_ENTRIES', 20))
    while True:
      while len(uniq) > limit:
          best = None
          for d in range(len(uniq)):
              if d in base: continue
              for k in range(len(uniq)):
                  if k == d: continue
                  # growing a text costs more than shrinking it; the cost is the worst drift of any size the entry stands for
                  cost = max(abs(uniq[k][0][1] - m) * (3 if uniq[k][0][1] > m else 2) for m in members[d] + members[k]) \
                      + (0 if uniq[d][0][0] == uniq[k][0][0] else 12) - (2 if d in variant else 0)   # another face costs more than a few px (pixel fonts)
                  if best is None or cost < best[0]: best = (cost, d, k)
          _, d, k = best
          unsup('more font sizes than atlas entries (nearest merged)', f'{uniq[d][0][1]} px -> {uniq[k][0][1]} px')
          fmap = [k if m == d else m for m in fmap]
          members[k] += members[d]; members.pop(d)
          uniq.pop(d); fmap = [m - 1 if m > d else m for m in fmap]
          base = {m - 1 if m > d else m for m in base}; variant = {m - 1 if m > d else m for m in variant if m != d}
      if os.environ.get('FONT_DEBUG'):
          for k, (key, f) in enumerate(uniq): print('FONTDBG atlas %2d %-26s %3s px <- specs %s' % (k, ' '.join(_font(f[0], 12).getname())[:26] if f[0] else 'default', f[1], [i for i, m in enumerate(fmap) if m == k]), file=sys.stderr)
      # screen-only fonts (not dialogue / names / menus / choices / say styles) get Latin-1 only, so a game with many
      # screen fonts still fits the PSP's 512 px atlas
      keep_all = base | {fmap[i] for i in getattr(G, 'font_keep', []) if 0 <= i < len(fmap)}
      small = [c for c in chars if ord(c) < 0x100 or c in '…’‘“”—–' or c in emo or ord(c) in INLINE_ADV]
      sets = [font_glyphs(chars if (k in keep_all or NATIVE) else small, f[0], f[1], emo) for k, (_, f) in enumerate(uniq)]
      W = 4096 if NATIVE else 512; x = y = rowh = 0; placed = []
      PAGE = 1 << 30 if NATIVE else 512     # PSP: 512 px pages (a texture is at most 512 tall); a font stays on one page
      for gl, asc, desc in sets:
          for attempt in range(2):
              sx, sy, srh = x, y, rowh; pl = []
              for cp, im, xo, yo, adv in gl:
                  if x + im.width > W: x = 0; y += rowh; rowh = 0
                  pl.append((cp, x, y, im.width, im.height, xo, yo, adv, im)); x += im.width; rowh = max(rowh, im.height)
              first = min((p[2] for p in pl), default=sy)
              if attempt or first // PAGE == (y + rowh - 1) // PAGE: break
              x, y, rowh = 0, (first // PAGE + 1) * PAGE, 0          # crossed a page: start it on the next page
          placed.append((pl, asc, desc))
      H = 1
      while H < y + rowh: H *= 2
      HMAX = 8192 if NATIVE else 1024
      if H <= HMAX or limit <= 12: break
      limit = len(uniq) - 1
    if H > HMAX: unsup(f'font atlas taller than {HMAX} px (glyphs cut)', str(H)); H = HMAX
    atlas = Image.new('L', (W, H), 0)
    for pl, _, _ in placed:
        for p in pl:
            if p[2] + p[4] <= H: atlas.paste(p[8], (p[1], p[2]))
    data = struct.pack('<4sHHH', b'RFN1', W, H, len(placed))
    for k, ((pl, asc, desc), (_, f)) in enumerate(zip(placed, uniq)):
        # Ren'Py: ascent + descent. The PSP keeps 2 px between lines of dialogue / names / menus / say styles; screen-only
        # texts keep the game's line height (their boxes are sized for it: lists and captions ran into the next rows)
        data += struct.pack("<HHHH", f[1], asc + desc + (0 if NATIVE or k not in keep_all else 2), asc, len(pl))
        for cp, x, y, w, h, xo, yo, adv, im in pl: data += struct.pack('<IHHBBbbB', cp, x, y, w, h, xo, yo, min(255, max(0, int(round(adv)))))
    z = zlib.compress(atlas.tobytes(), 9)
    data += struct.pack('<I', len(z)) + z
    # ADVF (after EMJ1 / IMG1, older players stop before it): per glyph the advance's fraction, (exact - rounded) in
    # 1/128 px, so the player places glyphs at their true pen positions (rounded advances drifted: "com e" gaps)
    advf = b'ADVF' + struct.pack('<I', sum(len(pl) for pl, _, _ in placed)) + b''.join(
        struct.pack('<b', max(-64, min(64, int(round((adv - min(255, max(0, int(round(adv))))) * 128)))))
        for pl, _, _ in placed for p in pl for adv in (p[7],))
    if emo.get(None) or inl:
        ef, epx, easc = emo[None] if emo.get(None) else (None, 64 if NATIVE else 32, 0)
        tf = font_glyphs([], fonts[0][0] if fonts else None, epx)      # text ascent at epx: an inline picture's top
        if not easc: easc = tf[1]                                      # sits at the line top (Ren'Py: ascent 0)
        pics = {}
        for cp, (im, w, h) in inl.items():
            pw, ph = max(1, int(round(w / base_size * epx))), max(1, int(round(h / base_size * epx)))
            top = max(0, easc - tf[1])
            c = Image.new('RGBA', (pw, top + ph), (0, 0, 0, 0)); c.paste(im.resize((pw, ph), Image.LANCZOS), (0, top))
            pics[cp] = new_tex_entry(c, out)
        for ch in sorted(c for c in emo if c is not None and emo[c] == 'e'):
            w = max(1, int(round(ef.getlength(ch)))); a, d = ef.getmetrics()
            im = Image.new('RGBA', (w, a + d), (0, 0, 0, 0))
            ImageDraw.Draw(im).text((0, 0), ch, font=ef, embedded_color=True)
            if im.getbbox(): pics[ord(ch)] = new_tex_entry(im, out)
        flush_tex(int(os.environ.get('JOBS', '4')))
        data += b'EMJ1' + struct.pack('<HHI', epx, easc, len(pics)) + b''.join(struct.pack('<Ii', cp, fid) for cp, fid in sorted(pics.items()))
        G.emoji_count = len(pics)
        names = [(cp, n.encode()) for n, cp in getattr(G, 'inline_imgs', {}).items() if cp in inl]
        data += b'IMG1' + struct.pack('<I', len(names)) + b''.join(struct.pack('<IB', cp, len(b[:255])) + b[:255] for cp, b in names)
    data += advf
    (out / 'font.bin').write_bytes(data)
    atlas.save(out / 'font_atlas.png')
    G.font_map = fmap
    return len(chars)
    return len(chars)

# ----------------------------------------------------------------------------------------------- main
def decompile_all(vfs, work):
    import unrpyc
    srcs = {}
    for n in vfs.names():
        low = n.lower()
        if low.startswith(('tl/', 'renpy/', 'cache/')) or '/tl/' in low or '/renpy/common/' in low: continue   # (a folder above game/: the engine's own scripts)
        if low.endswith('.rpyc'):
            p = work / n; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(vfs.read(n))
            ctx = unrpyc.Context()
            try:
                unrpyc.decompile_rpyc(p, ctx, overwrite=True)
                srcs[n[:-1]] = p.with_suffix('.rpy').read_text('utf-8')
            except Exception as e:
                unsup('unrpyc failed', f'{n}: {e}')
    for n in vfs.names():       # .rpy only where no .rpyc was shipped
        if n.lower().endswith('.rpy') and n not in srcs and not n.lower().startswith(('tl/', 'renpy/')) and '/renpy/common/' not in n.lower():
            srcs[n] = vfs.read(n).decode('utf-8-sig', 'replace')
    return srcs

def main_menu_hint(trees):
    """converter-side hint for the title background: the first `add` image (or the movie looped on the "movie"
    channel behind add Movie()) of `screen main_menu`, following if/else branches the converter can decide.
    Superseded once screens are rendered (m3-screens)."""
    def scan(lines):
        found = []
        i = 0
        while i < len(lines):
            ln = lines[i]; t = ln.text.strip(); i += 1
            if t.startswith('if ') or t.startswith('elif '):
                chain = [(t, ln)]
                while i < len(lines) and lines[i].text.strip().startswith(('elif ', 'else')): chain.append((lines[i].text.strip(), lines[i])); i += 1
                for ct, cl in chain:
                    if ct.startswith('else'): found += scan(cl.kids); break
                    v = static_eval(ct.split(None, 1)[1].rstrip(':'))
                    if v is None: found += scan(cl.kids); break      # unknown: first branch
                    if v: found += scan(cl.kids); break
                continue
            m = re.search(r'Play\(\s*[\'"]\w*movie\w*[\'"]\s*,\s*([\'"][^\'"]+[\'"])', t)     # "movie" / "mm_movie"
            if m:
                n = VFSI.find(pystr(m.group(1)), ('', 'images/', 'movies/'))
                if n: found.append(('movie', n))
            elif t.startswith('add ') and 'Movie(' not in t:
                found.append(('image', t[4:].split(' at ')[0].strip()))
            elif t.startswith('add ') and 'play=' in t:
                d = disp_file(t[4:].strip())
                if d and d[0] == 'movie': found.append(('movie', d[1][0]))
            found += scan(ln.kids) if not t.startswith(('vbox', 'hbox', 'frame', 'textbutton', 'imagebutton', 'use ')) else []
        return found
    for tr in trees.values():
        for ln in tr:
            if re.match(r'(?:init\s+-?\d+\s+)?screen\s+main_menu\b', ln.text):
                f = scan(ln.kids)
                mv = [x for x in f if x[0] == 'movie']
                # pictures added over a title movie (a full-screen logo / frame): drawn as the title overlay
                G.mm_over = [x[1] for x in f if x[0] == 'image'] if mv else []
                return mv[0] if mv else (f[0] if f else None)
    return None

# ----------------------------------------------------------------------------------------------- the game's own look
FONT_MIN = int(os.environ.get('FONT_MIN', 13))       # dialogue / choices: never smaller (px on the PSP; 14 read a little big)
FONT_MIN_UI = int(os.environ.get('FONT_MIN_UI', 13))  # names, menus
def gui_val(k, depth=0):
    """value of define gui.<k>, following gui.* references; Borders(...) -> 4-tuple; None if unknown"""
    src = G.defines.get('gui.' + k)
    if src is None or depth > 6: return None
    src = src.strip()
    if src.startswith('gui.'): return gui_val(src[4:], depth + 1)
    m = re.match(r'Borders\(([^)]*)\)', src)
    if m:
        v = [num(x) for x in m.group(1).split(',')[:4]]
        return tuple(int(x) if isinstance(x, (int, float)) else 0 for x in v) if len(v) == 4 else None
    m = re.match(r'_\((.*)\)$', src)
    if m: src = m.group(1)
    try: return ast.literal_eval(src)
    except Exception: return None

def font_index(ttf, px):
    """index of (ttf, px) in G.font_specs; px = the game's size at PSP scale (unboosted, may be fractional).
    resolve_font_sizes() turns these into the baked sizes; build_font merges them into at most 12 atlas entries"""
    px = round(float(px), 2)
    for i, (t, p) in enumerate(G.font_specs):
        if t == ttf and p == px: return i
    G.font_specs.append((ttf, px)); return len(G.font_specs) - 1

def screen_font(ttf, raw):
    """a font a screen text asks for (screens are compiled before the gui fonts): index into G.screen_fonts; the
    FMAP section maps it to its atlas entry"""
    G.__dict__.setdefault('screen_fonts', [])
    key = (ttf, round(raw, 2))
    if key not in G.screen_fonts: G.screen_fonts.append(key)
    return G.screen_fonts.index(key)

_FONTOBJ = {}
def _font(ttf, px):
    k = (hash(ttf) if ttf else None, px)
    if k not in _FONTOBJ:
        fb = next((p for p in (HERE / 'DejaVuSans.ttf', pathlib.Path('/usr/share/fonts/TTF/DejaVuSans.ttf')) if p.exists()), None)
        try: _FONTOBJ[k] = ImageFont.truetype(io.BytesIO(ttf), px) if ttf else ImageFont.truetype(str(fb), px)
        except Exception: _FONTOBJ[k] = ImageFont.truetype(str(fb), px)
    return _FONTOBJ[k]
def x_height(ttf, px):
    """height of a lower-case x in px (small caps fonts: their small x) at this pixel size"""
    bb = _font(ttf, int(px)).getbbox('x')
    return max(0, bb[3] - bb[1])
X_FLOOR = float(os.environ.get('X_FLOOR', 5))
NONMAIN_K = float(os.environ.get('NONMAIN_K', 0.4))   # share of the boost (factor - 1) for styles other than the main dialogue (fewer page breaks)       # smallest readable x-height on the PSP screen (px)

def resolve_font_sizes():
    """Readability on the PSP (one rule for every text style). The main dialogue style (the font of the character
    with the most say lines, else the gui dialogue font) sets F, the factor that brings it to FONT_MIN (13 px
    Normal). Every style below FONT_MIN at screen scale gets the same factor (relative sizes kept) and at least the
    size where its own x-height reaches X_FLOOR (tiny text stays smaller than dialogue, just readable); text at
    FONT_MIN or bigger stays at pure screen scale; order is kept (a style never ends up bigger than a style that
    is bigger at screen scale). Returns the baked px per spec and fills G.font_vars (Small / Large variants of
    every boosted style: 12/13 and 15/13 of it)."""
    specs = G.font_specs
    uses = getattr(G, 'say_uses', collections.Counter())
    main = 0
    for cid, _ in uses.most_common():
        if cid is not None and 0 <= cid < len(G.chars) and G.chars[cid].get('what_spec', -1) >= 0: main = G.chars[cid]['what_spec']
        break
    raw_m = specs[main][1] or FONT_MIN
    if NATIVE:                                          # original scale: every style at its own size
        G.font_keep = [main] + [G.chars[c]['what_spec'] for c, _ in uses.most_common() if c is not None and 0 <= c < len(G.chars) and G.chars[c].get('what_spec', -1) >= 0]
        G.font_vars = {}
        return [max(1, int(round(r))) for _, r in specs]
    F = max(1.0, FONT_MIN / raw_m)
    def floor_px(t):
        for p in range(6, 40):
            if x_height(t, p) >= X_FLOOR: return p
        return 13
    ref = x_height(specs[main][0], FONT_MIN)
    def text_w(t, p): return _font(t, int(p)).getlength('the quick brown fox jumps over a lazy dog')
    refw = text_w(specs[main][0], FONT_MIN)
    scr = set(getattr(G, 'screen_font_spec', []))
    final = {}; fixed = set()
    for i, (t, raw) in enumerate(specs):
        k = NONMAIN_K                                   # styles other than the main dialogue: part of the boost (fewer page breaks)
        low = raw < FONT_MIN or (i not in scr and raw < 1.4 * FONT_MIN and (x_height(t, round(raw)) < ref or text_w(t, round(raw)) < 0.9 * refw))   # small, small-eyed or condensed (handwriting)
        if i == main: final[i] = FONT_MIN
        elif not low: final[i] = raw; fixed.add(i)                             # readable as it is (titles stay)
        else: final[i] = max(raw, raw * (1 + k * (F - 1)), floor_px(t))
    # say-row fonts (most used first) are kept apart when fonts are merged to 12 atlas entries
    G.font_keep = [main] + [G.chars[c]['what_spec'] for c, _ in uses.most_common() if c is not None and 0 <= c < len(G.chars) and G.chars[c].get('what_spec', -1) >= 0]
    # keep the order: a style that looks smaller at screen scale never ends up looking bigger, and the other way
    # round. Within one font by px; across fonts by x-height (a pixel font at 13 px can look smaller than a sans at
    # 9 px: comparing px across fonts made 6 px sans captions bigger than 13 px pixel-font names)
    xr = [x_height(t, max(1, round(r))) for t, r in specs]
    def xf(i): return x_height(specs[i][0], max(1, int(round(final[i]))))
    def below(j, i):           # j looks smaller than i at screen scale
        same = specs[j][0] == specs[i][0]
        return specs[j][1] < specs[i][1] if same else xr[j] < xr[i]
    for i in sorted(range(len(specs)), key=lambda i: (xr[i], specs[i][1])):      # never smaller than a smaller style
        if i in fixed: continue
        sm = [j for j in range(len(specs)) if j != i and (j in scr) == (i in scr) and below(j, i)]
        need_px = max([final[j] for j in sm if specs[j][0] == specs[i][0]], default=0)
        need_x = max([xf(j) for j in sm if specs[j][0] != specs[i][0]], default=0)
        if final[i] < need_px: final[i] = need_px
        while xf(i) < need_x and final[i] < 40: final[i] = int(round(final[i])) + 1
    for i in sorted(range(len(specs)), key=lambda i: (-xr[i], -specs[i][1])):    # never bigger than a bigger style
        bg = [j for j in range(len(specs)) if j != i and (j in scr) == (i in scr) and below(i, j)]
        if not bg: continue
        lb = min(final[i], max(specs[i][1], floor_px(specs[i][0]) - 1))      # (order beats the x-height floor by 1 px)
        lim_px = min([final[j] for j in bg if specs[j][0] == specs[i][0]], default=1e9)
        lim_x = min([xf(j) for j in bg if specs[j][0] != specs[i][0]], default=1e9)
        if final[i] > lim_px: final[i] = max(specs[i][1], lim_px); lb = min(lb, final[i])     # (same font: as low as screen scale)
        while xf(i) > lim_x and final[i] - 1 >= lb: final[i] = int(round(final[i])) - 1
    out = [int(round(final[i])) for i in range(len(specs))]
    if os.environ.get('FONT_DEBUG'):
        print('FONTDBG screen fonts -> spec', list(enumerate(getattr(G, 'screen_font_spec', []))), file=sys.stderr)
        for i, (t, raw) in enumerate(specs):
            nm = ' '.join(_font(t, 12).getname()) if t else 'default'
            print('FONTDBG %2d %-28s raw=%6.2f final=%3d xr=%2d xf=%2d %s%s' % (i, nm[:28], raw, out[i], x_height(t, max(1, round(raw))), x_height(t, out[i]), 'scr' if i in scr else 'dlg', ' main' if i == main else ''), file=sys.stderr)
    G.font_vars = {}
    for i, (t, raw) in enumerate(list(specs)):
        if out[i] > round(raw):          # boosted: follows the Text size preference
            sm, lg = max(floor_px(t) if i not in (0, 3, main) else FONT_MIN - 1, int(round(out[i] * 12 / 13))), int(round(out[i] * 15 / 13))
            G.font_vars[i] = (len(out), len(out) + 1); out += [sm, lg]; G.font_specs.append((t, -1)); G.font_specs.append((t, -1))
    return out

def gui_fonts():
    """(ttf bytes or None, px) for: dialogue, name, interface (menus, buttons), choice"""
    sc = geom()[0]
    def ttf(k):
        v = G.defines.get('gui.' + k)
        if v and v.strip().startswith('gui.'): return ttf(v.strip()[4:])
        if v:
            n = VFSI.find(pystr(v.strip()), ('', 'fonts/', 'gui/fonts/'))
            if n: return VFSI.read(n)
            if v.strip().startswith(('"', "'")): return b''      # named but not shipped: Ren'Py's own DejaVuSans
        return None
    def px(k, dflt, mn):          # at screen scale; resolve_font_sizes() applies the readability rule
        v = gui_val(k); v = v if isinstance(v, (int, float)) else dflt
        return round(v * sc, 2)
    env = int(os.environ.get('FONT_PX', 0)), int(os.environ.get('NAME_PX', 0))
    def first(*ks):
        for k in ks:
            v = ttf(k)
            if v is not None: return v
        return None
    t = ttf('text_font')
    d = (t, env[0] or px('text_size', 22 * G.screen_h / 720, FONT_MIN))
    n = (first('name_text_font', 'text_font'), env[1] or px('name_text_size', 30 * G.screen_h / 720, FONT_MIN_UI))
    i = (first('interface_text_font', 'text_font'), px('interface_text_size', 22 * G.screen_h / 720, FONT_MIN_UI))
    c = (first('choice_button_text_font', 'button_text_font', 'interface_text_font', 'text_font'),
         px('choice_button_text_size', gui_val('text_size') or 22 * G.screen_h / 720, FONT_MIN))
    return [d, n, i, c]

GUI_IMAGES = {'textbox': 'gui/textbox.png', 'namebox': 'gui/namebox.png', 'choice_idle': 'gui/button/choice_idle_background.png',
              'choice_hover': 'gui/button/choice_hover_background.png', 'frame': 'gui/frame.png',
              'button_idle': 'gui/button/idle_background.png', 'button_hover': 'gui/button/hover_background.png',
              'slot_idle': 'gui/button/slot_idle_background.png', 'slot_hover': 'gui/button/slot_hover_background.png',
              'overlay_main': 'gui/overlay/main_menu.png', 'overlay_game': 'gui/overlay/game_menu.png',
              'overlay_confirm': 'gui/overlay/confirm.png', 'game_menu_bg': 'gui/game_menu.png'}
def gui_skin():
    """the Ren'Py template GUI (gui/*.png + gui.* layout values) -> G.gui {key: int}: file ids, PSP px, ABGR colours"""
    sc = geom()[0]; g = {}
    for k, path in GUI_IMAGES.items():
        if k == 'game_menu_bg':
            v = gui_val('game_menu_background'); path = v if isinstance(v, str) and not v.startswith('#') else path
        n = VFSI.find(path)
        if n: g[k] = file_id('file', n); G.nocrop.add(n)        # 9-slice frames keep their full size
    def put_px(k, key=None, frac_of=None):
        v = gui_val(k)
        if isinstance(v, bool) or v is None: return
        if isinstance(v, float) and frac_of: g[key or k] = int(round(v * frac_of))
        elif isinstance(v, (int, float)): g[key or k] = int(round(v * sc))
    W, H = geom()[1], geom()[2]
    for k in ('textbox_height', 'name_xpos', 'name_ypos', 'dialogue_xpos', 'dialogue_ypos', 'dialogue_width', 'choice_button_width',
              'choice_spacing', 'navigation_xpos', 'namebox_width', 'namebox_height', 'dialogue_text_line_spacing'):
        put_px(k, frac_of=W if 'x' in k or 'width' in k else H)
    for k in ('textbox_yalign', 'name_xalign', 'dialogue_text_xalign', 'choice_button_text_xalign'):
        v = gui_val(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool): g[k] = int(round(v * 1000))
    for k in ('namebox_borders', 'choice_button_borders', 'frame_borders', 'button_borders', 'slot_button_borders'):
        v = gui_val(k)
        if isinstance(v, tuple):
            for i, side in enumerate('ltrb'): g[k + '_' + side] = max(0, int(round(v[i] * sc)))
    for k in ('text_color', 'idle_color', 'hover_color', 'selected_color', 'insensitive_color', 'accent_color', 'interface_text_color',
              'choice_button_text_idle_color', 'choice_button_text_hover_color', 'button_text_idle_color', 'button_text_hover_color',
              'idle_small_color'):
        v = gui_val(k)
        if isinstance(v, str) and v.startswith('#'): g[k] = hexcolor(v)
    say_styles(g)
    G.gui = g

def style_image(src, state='idle'):
    """a style background value -> image path ("x.png", Image("x"), Frame("x", ...), [prefix_] substituted) or None"""
    if not isinstance(src, str): return None
    m = re.match(r'(?:Image|Frame|im\.Image)?\s*\(?\s*[\'"]([^\'"]+)[\'"]', src.strip())
    if not m: return None
    path = m.group(1).replace('[prefix_]', state + '_')
    return VFSI.find(path) or VFSI.find(path, ('images/',))

PLACE_KW = {a + b for a in 'xy' for b in ('pos', 'anchor', 'align', 'offset')}
def image_call(bg):
    """a background that is one plain picture ("x.png", Image("x.png", ...)) -> its keywords' values, None: anything else"""
    try: c = ast.parse(bg.strip(), mode='eval').body
    except (SyntaxError, ValueError): return None
    if isinstance(c, ast.Constant) and isinstance(c.value, str): return {}
    if not isinstance(c, ast.Call) or ast.unparse(c.func) not in ('Image', 'im.Image'): return None
    return {k.arg: SCR.try_sval(ast.unparse(k.value)) for k in c.keywords}

def oversampled(bg, f):
    """the picture file f of a background, at the size Ren'Py lays it out: Image(oversample=N), else "name@N.png", is N times smaller"""
    kw = image_call(bg)
    if kw is None: return f
    m = re.search(r'@(\d+(?:\.\d+)?)(?:,[^/@]*)?\.\w+$', f); n = kw.get('oversample', float(m.group(1)) if m else 1)
    return IMG.zoom_file(('file', f), 1 / n)[1] if isinstance(n, (int, float)) and 1 / 16 <= n <= 64 else f

def window_picture(bg, f, wx, ww, wh):
    """the say window's background picture f as an Image draws it, at its own size (a Frame fills the window): gui values
    textbox_pic_h (px) and textbox_pic_yalign (permil), none when it is as high as the window; textbox_pic_x (px from the
    game area's left edge), none when that is the middle of the screen"""
    s = IMG.pic_size(('file', f)); r = {}; kw = image_call(bg)
    if not s or kw is None: return r
    if set(kw) - PLACE_KW - {'oversample', 'optimize_bounds', 'cache'}: return r        # (align, pos ..., or one that may change the size: fills the window)
    if 'oversample' in kw and kw['oversample'] is None: return r
    def at(ax):
        a = kw.get(ax + 'align', 0.0)
        if set(kw) & {ax + 'pos', ax + 'anchor', ax + 'offset'} or not isinstance(a, (int, float)): return None
        return (a if math.isfinite(a) and abs(a) <= 10 else 0.0) if isinstance(a, float) else 0.0      # (a whole number: that pixel of the picture on that pixel of the window)
    sc, W = geom()[:2]; w, h = (max(1, int(round(x * sc))) for x in s); xa, ya = at('x'), at('y')
    if ya is not None and wh > 0 and abs(h - wh) > 1: r.update(textbox_pic_h=h, textbox_pic_yalign=int(round(ya * 1000)))
    if xa is not None and abs(w - W) > 1:
        x = wx + int(round((ww - w) * xa))
        if abs(x - (W - w) / 2) > 1: r['textbox_pic_x'] = x
    return r

def say_styles(g):
    """the say screen as the game styles it: window (size, alignment, background), say_dialogue (position, width,
    text alignment), namebox; then per-character overrides (what_/who_/window_ keyword arguments, what_style)."""
    sc, W, H, ox, oy = geom()
    if not SCR.STYLES: return
    def props(name): return dict(SCR.style_props(name)) if name else {}
    def v(d, k, dflt=None):
        x = SCR.try_sval(d[k]) if k in d else None
        return dflt if x is None else x
    def px(x, full): return int(round(x * full)) if isinstance(x, float) else int(round(x * sc))
    win = props('window')
    if 'window' in SCR.STYLES:
        bg = win.get('background')
        f = style_image(bg) if bg else None
        if f: f = oversampled(bg, f)
        if f: g['textbox'] = file_id('file', f); G.nocrop.add(f)
        else: g.pop('textbox', None); g['textbox_none'] = 1
    ww = px(v(win, 'xsize', 1.0) if not isinstance(v(win, 'xsize'), tuple) else 1.0, W) if 'xsize' in win else W
    ww = min(W, max(1, ww))
    wh = px(v(win, 'ysize', gui_val('textbox_height') or 0), H) if 'ysize' in win else g.get('textbox_height', 0)
    def place(i, full, size):
        """the window's left / top edge from its pos, anchor and align (the later line counts), None without any of them"""
        ax = 'xy'[i]; pos = anc = None; num_ = lambda x: isinstance(x, (int, float)) and abs(x) <= 1e5
        for k, src in SCR.style_props('window'):
            if k not in (ax + 'pos', 'pos', ax + 'anchor', 'anchor', ax + 'align', 'align'): continue
            x = SCR.try_sval(src)
            if k[0] != ax: x = x[i] if isinstance(x, (tuple, list)) and len(x) == 2 else None
            if not num_(x): continue
            if 'anchor' not in k: pos = x
            if 'pos' not in k: anc = x
        return None if pos is None else px(pos, full) - int(round(anc * size if isinstance(anc, float) else (anc or 0) * sc))
    wx = place(0, W, ww); wx = int(round((W - ww) * .5)) if wx is None else wx
    ya = v(win, 'yalign', gui_val('textbox_yalign') or 1.0)
    if {'ypos', 'pos'} & set(win) and 0 < wh < H:           # (as the share the player places the window by, so it still grows upwards)
        top = place(1, H, wh); ya = ya if top is None else max(0.0, min(1.0, top / (H - wh)))
    if 'window' in SCR.STYLES and f: g.update(window_picture(bg, f, wx, ww, wh))
    g['textbox_height'] = wh; g['textbox_yalign'] = int(round((ya if isinstance(ya, (int, float)) else 1.0) * 1000)); g['window_x'] = wx; g['window_w'] = ww
    dlg = props('say_dialogue')
    xal = gui_val('dialogue_text_xalign'); xal = xal if isinstance(xal, (int, float)) else 0.0
    tal = v(dlg, 'text_align', v(win, 'text_align', xal))
    xanc = v(dlg, 'xanchor', v(dlg, 'xalign', xal))
    dw = px(v(dlg, 'xsize', gui_val('dialogue_width') or ww), ww)
    dx = px(v(dlg, 'xpos', v(dlg, 'xalign', gui_val('dialogue_xpos') or 0)), ww)
    g['dialogue_width'] = dw; g['dialogue_xpos'] = wx + int(round(dx - (xanc if isinstance(xanc, (int, float)) else 0) * dw))
    g['dialogue_ypos'] = px(v(dlg, 'ypos', gui_val('dialogue_ypos') or 0), wh or H)
    dya = v(dlg, 'yalign')
    if 'ypos' not in dlg and isinstance(dya, float) and 0 < dya <= 1: g['dialogue_ypos'] = 0; g['dialogue_yalign'] = int(round(dya * 1000))      # the page of text is aligned in the window
    g['dialogue_text_xalign'] = int(round((tal if isinstance(tal, (int, float)) else 0) * 1000))
    nb = props('namebox')
    nx = v(nb, 'xpos', gui_val('name_xpos') or 0); g['name_xpos'] = wx + px(nx if isinstance(nx, (int, float)) else 0, ww)
    na = v(nb, 'xanchor', gui_val('name_xalign') or 0); g['name_xalign'] = int(round((na if isinstance(na, (int, float)) else 0) * 1000))
    ny = v(nb, 'ypos', gui_val('name_ypos') or 0); g['name_ypos'] = px(ny if isinstance(ny, (int, float)) else 0, wh or H)
    if 'namebox' in SCR.STYLES:
        f = style_image(nb.get('background'))
        if f: g['namebox'] = file_id('file', f); G.nocrop.add(f)
        else: g.pop('namebox', None)
    cb = props('choice_button')
    if 'choice_button' in SCR.STYLES:
        for st, key in (('idle', 'choice_idle'), ('hover', 'choice_hover')):
            f = style_image(cb.get(st + '_background') or cb.get('background'), st)
            if f: g[key] = file_id('file', f); G.nocrop.add(f)
            elif 'background' in cb or (st + '_background') in cb: g.pop(key, None)
    # the game's choice screen: where its column of buttons sits (first container with a static position)
    sc_ = SCR.SCREENS.get('choice')
    if sc_:
        for ln in sc_[1].kids:            # a backdrop image the choice screen adds behind its buttons
            m = re.match(r'add\s+([\'"][^\'"]+[\'"])\s*$', ln.text.strip())
            if m:
                f = VFSI.find(pystr(m.group(1)), ('', 'images/'))
                if f: g['choice_backdrop'] = file_id('file', f); G.nocrop.add(f)
                break
        for ln in walk(sc_[1].kids):
            t = ln.text.strip()
            if not re.match(r'(vbox|viewport|vpgrid|frame|fixed|window)\b', t): continue
            d = {}
            for k in [ln] + list(ln.kids):
                for m in re.finditer(r'\b(xpos|xalign|xsize|xanchor|xmaximum)\s+([-\d.]+)', k.text): d[m.group(1)] = num(m.group(2))
            if 'xpos' in d or 'xalign' in d:
                xs = d.get('xsize') or d.get('xmaximum')
                w = px(xs, W) if isinstance(xs, (int, float)) else g.get('choice_button_width', int(W * 0.6))
                xa = d.get('xanchor', d.get('xalign', 0.0)); xp = d.get('xpos', d.get('xalign'))
                g['choice_x'] = int(round(px(xp, W) - (xa if isinstance(xa, float) else 0) * w)); g['choice_w'] = w
                break
    # per character: fonts, colours, alignment, what_style positions (row 1 + character index)
    rows = []
    for c in G.chars:
        kw = c.get('kw', {})
        st = props(kw.get('what_style', '').strip('"\'')) if kw.get('what_style') else {}
        def kv(k, dflt=None):
            if k in kw:
                x = SCR.try_sval(kw[k]); return dflt if x is None else x
            k2 = k.split('_', 1)[1]
            return v(st, k2, dflt) if k2 in st else dflt
        font = kv('what_font'); size = kv('what_size')
        fi = -1
        if isinstance(font, str) or isinstance(size, (int, float)):
            ttf = None
            if isinstance(font, str):
                n = VFSI.find(font, ('', 'fonts/', 'gui/fonts/'))
                ttf = VFSI.read(n) if n else b''            # not shipped: Ren'Py's DejaVuSans (our fallback)
            base = G.font_specs[0]
            pxs = size * sc if isinstance(size, (int, float)) else base[1]
            fi = font_index(ttf if ttf is not None else base[0], pxs)
        wfont = kv('who_font'); wsize = kv('who_size'); wi = -1
        if isinstance(wfont, str) or isinstance(wsize, (int, float)):
            n = VFSI.find(wfont, ('', 'fonts/', 'gui/fonts/')) if isinstance(wfont, str) else None
            base = G.font_specs[1]
            wi = font_index(VFSI.read(n) if n else (b'' if isinstance(wfont, str) else base[0]), wsize * sc if isinstance(wsize, (int, float)) else base[1])
        col = kv('what_color'); col = hexcolor(col) if isinstance(col, str) and col.startswith('#') else 0
        ta = kv('what_text_align'); ta = int(round(ta * 1000)) if isinstance(ta, (int, float)) else -1
        xp, yp, xs = kv('what_xpos', kv('what_xalign')), kv('what_ypos'), kv('what_xsize')
        wxs = max(140, px(xs, ww)) if isinstance(xs, (int, float)) else 0
        # the column's left edge: xpos minus the anchor's share of its width (xanchor / xalign of the style, else the
        # say_dialogue anchor it inherits); the x stored is the left edge, as for dialogue_xpos
        # a what_style replaces say_dialogue (its own parent chain, default anchor 0), so say_dialogue's anchor is
        # inherited only without one (STP's Princess: xpos 100 is her column's left edge)
        ws = kw.get('what_style', '').strip('"\'') if kw.get('what_style') else ''
        tp = ws and any(k == 'properties' and 'text_properties' in str(v) for sn in SCR.style_chain(ws) for k, v in SCR.STYLES.get(sn, {}).get('props', []))
        dflt_xa = 0 if ws and not tp else (xanc if isinstance(xanc, (int, float)) else 0)     # gui.text_properties brings the dialogue xalign
        xa_ = kv('what_xanchor', kv('what_xalign', dflt_xa))
        xa_ = xa_ if isinstance(xa_, float) else (xa_ / (wxs or dw) if isinstance(xa_, int) and (wxs or dw) else 0.0)
        wxp = wx + px(xp, ww) - int(round(xa_ * (wxs or dw))) if isinstance(xp, (int, float)) else -99999
        wyp = px(yp, wh or H) if isinstance(yp, (int, float)) else -99999
        if wyp == g.get('dialogue_ypos'): wyp = -99999       # a what_style at the say dialogue's own ypos (STP's voice_style) is box dialogue, not free text
        c['what_spec'] = fi
        rows.append((fi, col, ta, wxp, wyp, wxs, wi))
    G.say_rows = rows

def main():
    global VFSI
    args = sys.argv[1:]
    while '--set' in args:          # --set name=value: game variable / persistent / config value the converter assumes
        i = args.index('--set'); k, v = args[i + 1].split('=', 1); G.overrides[k] = v; del args[i:i + 2]
    global MOVIES, MUSIC_KBPS, EFFECTS
    while '--movies' in args:       # --movies off: movies become still frames (no sceMpeg)
        i = args.index('--movies'); MOVIES = args[i + 1] != 'off'; del args[i:i + 2]
    while '--music-kbps' in args:   # --music-kbps 64|80|96|112|128: bit rate of the music
        i = args.index('--music-kbps'); MUSIC_KBPS = _kbps(args[i + 1]); del args[i:i + 2]
    while '--effects' in args:      # --effects mono|stereo|full: sound effects as 22 kHz mono, 22 kHz stereo, 44.1 kHz stereo
        i = args.index('--effects'); EFFECTS = args[i + 1]; del args[i:i + 2]
    sound_settings_check()
    OLD_PAKS.clear(); AID.reset()
    while '--old-pak' in args:      # --old-pak <data.pak>: an earlier conversion, for the sounds in its saves (audio_ids.py); newest first
        i = args.index('--old-pak')
        if i + 1 == len(args): raise SystemExit('--old-pak <data.pak>: the file is missing')
        try: OLD_PAKS.append(AID.read_old(args[i + 1]))
        except (OSError, ValueError, KeyError, IndexError, struct.error) as e: print('--old-pak %s: not used (%s)' % (args[i + 1], e), file=sys.stderr)
        del args[i:i + 2]
    while '--layers' in args:       # --layers a,b,master,c: layer order when the game builds config.layers in code
        i = args.index('--layers'); G.overrides['config.layers'] = args[i + 1].split(','); del args[i:i + 2]
    src, out = pathlib.Path(args[0]).resolve(), pathlib.Path(args[1]).resolve()
    gdir = src / 'game' if (src / 'game').is_dir() else src
    sys.path.insert(0, str(UNRPYC))
    t0 = time.time()
    AID.save_from(OLD_PAKS, out)
    if out.exists(): shutil.rmtree(out)
    out.mkdir(parents=True)
    VFSI = vfs = VFS(gdir)
    renpy_version(gdir)
    phase('start')
    srcs = decompile_all(vfs, out / 'work')
    G.all_src = '\n'.join(srcs.values())
    phase('decompile')
    # movie channels the game fills with Play("<channel>", "<movie file>") (Movie(channel=...) displayables)
    G.channel_movies = {}
    for t in srcs.values():
        for m in re.finditer(r'''(?:Play|renpy\.music\.play)\(\s*["'](\w+)["']\s*,\s*["']([^"']+\.(?:webm|ogv|mp4|mkv|avi|mpe?g|m2v))["']''', t):
            G.channel_movies.setdefault(m.group(1), m.group(2))
    trees = {n: blocks(t, n) for n, t in sorted(srcs.items())}
    cds_unwrap(trees, srcs)
    G.trees = trees
    PY.cv = sys.modules[__name__]
    AUD.scan(trees, G.all_src)
    for n, tr in trees.items(): collect(tr)
    if 'config.layers' not in G.overrides and any('config.layers' in s for s in srcs.values()):
        import layerorder
        lst = layerorder.order(trees)
        if lst: G.defines['config.layers'] = repr(lst)
    for k, v in G.defines.items(): G.defines[k] = pref_default(v)
    for tag, kids in G.layered_src.items(): parse_layered(tag, kids)
    collect_menu_sets(trees)
    PY.add_prelude(srcs)
    # show <image> as <tag>: the tag's variants are "<image words>" -> the image's displayables
    for t in srcs.values():
        for m in re.finditer(r'^\s*show\s+([\w ]+?)\s+as\s+(\w+)', t, re.M):
            src, alias = m.group(1).split(), m.group(2)
            for name, d in list(G.images.items()):
                if name[0] == src[0] and alias != src[0]: G.images.setdefault((alias,) + name, d)
    IMG.cv = sys.modules[__name__]
    n_img = IMG.run(G, G.__dict__.get('init_py', []))
    if n_img: print('init python: %d image names declared' % n_img)
    SCR.cv = sys.modules[__name__]; SCR.collect(trees)
    cds_memo_apply()
    for k, v in BUILTIN_IMAGES.items(): G.images.setdefault(k, v)
    image_file_index(vfs)
    bubble_cfg()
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
    end_pc = len(G.code)
    def resolve_fixups(start):
        for pos, lab in G.fixups[start:]:
            if lab in G.label_pc: G.code[pos] = G.label_pc[lab]
            else: unsup('jump to unknown label', lab); G.code[pos] = end_pc
        return len(G.fixups)
    nfix = resolve_fixups(0)
    emit(OP['RETURN'])
    phase('script')
    for c in G.chars:          # Characters' own say screens are compiled even when no statement shows them
        if c.get('screen'): SCR.screen_id(c['screen'])
    PY.compile_pending()       # subroutine bodies may show / call screens: compiled before screens.bin is written
    scr_report = SCR.build(out)
    resolve_fixups(nfix)       # jumps inside subroutines / screen actions compiled after the script (renpy.jump in a method)
    phase('screens')
    for n, v in G.overrides.items():
        if not n.startswith('config.'): G.vars[n] = v
    G.vars['preferences.text_cps'] = text_cps_default()   # the game's text speed (the PSP "Game default" setting)
    # variable start values; object-valued ones (Cls(...), [obj, ...]) are set by the init subroutine (pycompile), which
    # may use more variables and subroutines: repeat until nothing new appears
    order = {k: i for i, k in enumerate(G.defines)}
    PY.init_effects(G.__dict__.get('init_blocks', []))
    while True:
        PY.compile_pending()
        todo = list(G.vars.items())[len(G.var_init):]
        if not todo: break
        for n, v in todo:
            src = v if isinstance(v, str) else G.defines.get(n) if v is None and isinstance(G.defines.get(n), str) else None
            dv = init_value(src) if src is not None else None
            if dv is not None: G.var_init.append(dv); continue
            G.var_init.append(('i', 0))
            if src is not None and n in G.decls and PY.init_expr(order.get(n, len(order)), n, src, n.startswith('persistent.')): continue
            if v is not None: unsup('default value not simple', f'{n} = {v}')
    pyc = PY.finish()
    while len(G.var_init) < len(G.vars): G.var_init.append(('i', 0))
    # main menu background + music
    mm = vfs.find('gui/main_menu.png') or vfs.find('gui/main_menu.jpg')
    mm_id = file_id('file', mm) if mm else -1
    mmm = G.defines.get('config.main_menu_music')
    mmm_id = next((i for i in AUD.items(mmm, 0) if i >= 0), -1) if mmm else -1
    style_outlines(trees)
    G.font_specs = gui_fonts()
    G.screen_font_spec = [font_index(t, r) for t, r in getattr(G, 'screen_fonts', [])]
    gui_skin()
    hint = main_menu_hint(trees)       # background the game's own main_menu screen uses (until screens render it)
    if hint and hint[0] == 'movie':
        mm_id = file_id('movie', (hint[1], False, True))
        if mmm_id < 0: G.movie_music.add(mm_id)       # the movie's own audio track is the title music
        for d in getattr(G, 'mm_over', [])[:1]:
            fi = disp_file(d)
            if fi and fi[0] == 'file': G.gui['overlay_main'] = file_id(*fi)
    elif hint and hint[0] == 'image':
        fi = disp_file(hint[1])
        if fi and fi[0] in ('file', 'movie'): mm_id = file_id(*fi)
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
    if os.environ.get('COMPILE_ONLY'):                 # coverage runs: statements + report only, no assets
        r = [f'game: {G.name}', f'statements in labels: {G.stmt_total}, compiled fully: {G.stmt_ok} ({100.0 * G.stmt_ok / max(1, G.stmt_total):.1f}%)', '',
             'unsupported / approximated (count, first example):'] + [f'  {v:5d}  {k}: {EXAMPLES[k]}' for k, v in LOG.most_common()]
        r += ['gui skin: ' + ', '.join(f'{k}={v}' for k, v in sorted((getattr(G, 'gui', {}) or {}).items())), 'say rows: ' + repr(getattr(G, 'say_rows', [])), 'fonts: ' + repr([f[1] for f in getattr(G, 'font_specs', [])])]
        (out / 'report.txt').write_text('\n'.join(r) + '\n'); print('\n'.join(r[:40])); return
    phase('script')
    anam = AUD.names()          # sounds named at run time: their files
    asset_stats = convert_assets(out)
    for m in G.movies:
        if m['fid'] in G.movie_music and m['audio'] >= 0: mmm_id = m['audio']
    G.font_raw = list(G.font_specs)
    G.font_px = resolve_font_sizes()           # readability rule; Small / Large variants (FVAR)
    gf = [(t, G.font_px[i]) for i, (t, _) in enumerate(G.font_specs)]
    G.font_report = ', '.join(f'{r:g}->{G.font_px[i]}' for i, (_, r) in enumerate(G.font_raw))
    nglyph = build_font(out, gf)
    phase('font')
    # ---- script.bin
    for f in G.files: G.s(f.get('path', ''))
    for k in list(getattr(G, 'gui', {}) or {}) + ['font_dialogue', 'font_name', 'font_ui', 'font_choice']: G.s(k)
    for c in G.chars:
        if 'image_name' in c: G.s(c['image_name'])
    for n in list(G.label_pc) + list(G.vars) + [t['name'] for t in G.tags]: G.s(n)
    def sect(fmt, rows): return struct.pack('<I', len(rows)) + b''.join(struct.pack(fmt, *r) for r in rows)
    # a game using OP_ZORDER says format 7 and one with stereo / 44.1 kHz effects 8, so older players refuse it with
    # "converted for a newer player" instead of misreading the opcode / the sound (the others stay 6: their label
    # fingerprints and old players are unaffected)
    # parts of sounds, sounds named at run time and the operations 57 and 58 are format 9
    kinds = {'file': 0, 'solid': 1, 'mp3': 2, 'pcm': 3, 'voice': 4, 'movie': 5, 'anim': 6, 'cswitch': 7, 'dyntext': 8, 'group': 9, 'each': 10, 'flakes': 9}      # (flakes: an empty group for players without section PART)
    def kind(f): return kinds['pcm' if f['src'][1] < 0 else G.files[f['src'][1]]['kind']] if f['kind'] == 'part' else kinds[f['kind']]
    def fmt(f): return f.get('fmt', 0) | (FMT_CUT if f.get('cut') and G.fmt9 else 0)
    ver = 9 if G.fmt9 else 8 if any(f['kind'] == 'pcm' and f.get('fmt', 0) > 1 for f in G.files) else 7 if G.__dict__.get('uses_zorder') else SCRIPT_VERSION
    b = struct.pack('<4sIHHii', b'RVN1', ver, G.screen_w, G.screen_h, mm_id, mmm_id)
    b += struct.pack('<ii', G.label_pc.get('start', 0), G.s(G.name))
    sb = b''.join(struct.pack('<H', len(s.encode('utf-8'))) + s.encode('utf-8') for s in G.strings)
    b += struct.pack('<II', len(G.strings), len(sb)) + sb
    b += sect('<HhhhhHHBB', [(G.s(f.get('path', '')), f['ox'], f['oy'], f['w'], f['h'], f['ow'], f['oh'],
                             kind(f), fmt(f)) for f in G.files])
    b += sect('<I', [(f['src'] if f['kind'] == 'solid' else f.get('color', 0),) for f in G.files])
    rows = []
    for t in G.tags:
        n = len(t['ent'])         # over 255 variants: flag 0x80 + a u16 count (players before 2026-12-04 read u8)
        rows.append((struct.pack('<iBB', G.s(t['name']), t['layered'], n) if n < 256 else
                     struct.pack('<iBH', G.s(t['name']), t['layered'] | 0x80, n)) +
                    b''.join(struct.pack('<iiiB', *e) for e in t['ent']))
    b += struct.pack('<I', len(rows)) + b''.join(rows)
    b += sect('<hhhhhh', G.places)
    wc = who_color()
    b += sect('<iIiBB', [(c['name'], c['color'] if c.get('ccol') or wc is None else wc, c['image'], c.get('nvl', 0), c.get('centered', 0)) for c in G.chars])
    b += sect('<iBi', [(G.s(n), {'s': 1, 'L': 2, 'D': 3, 'f': 4, 'n': 8}.get(iv[0], 0), iv[1]) for n, iv in zip(G.vars, G.var_init)])
    b += sect('<ii', [(G.s(n), pc) for n, pc in G.label_pc.items()])
    b += sect('<i', [(x,) for x in G.exprs])
    atl_finish()
    b += sect('<i', [(x,) for x in G.code])
    # version 2: optional trailing sections, each <4s tag><u32 count><rows>; MOVI = movies (5) and frame loops (6)
    # TXST: dialogue/name outlines (game style, then per character; size 255 = inherit): px, ABGR colour
    to = getattr(G, 'text_outlines', {}) or {}
    def olrow(v): return (v[0], v[1] & 0xffffffff) if v else (255, 0)
    b += b'TXST' + sect('<BIBI', [olrow(to.get('what')) + olrow(to.get('who'))] + [olrow(c.get('what_outlines')) + olrow(c.get('who_outlines')) for c in G.chars])
    gui = dict(getattr(G, 'gui', {}) or {})
    for i, k in enumerate(('font_dialogue', 'font_name', 'font_ui', 'font_choice')): gui[k] = G.font_map[i]
    fm = lambda i: G.font_map[i] if 0 <= i < len(G.font_map) else -1
    b += b'GUI1' + sect('<ii', [(G.s(k), v - (1 << 32) if v >= 1 << 31 else v) for k, v in sorted(gui.items())])
    b += b'SIDE' + sect('<ii', [(c.get('side', -1), G.s(c['image_name']) if 'image_name' in c else -1) for c in G.chars])
    b += b'SAYL' + sect('<iIiiiii', [(fm(r[0]), r[1] & 0xffffffff, r[2], r[3], r[4], r[5], fm(r[6])) for r in getattr(G, 'say_rows', [])])
    lrows = b''.join(struct.pack('<BI', k, len(fl)) + b''.join(struct.pack('<Bi', f, v) for f, v in fl) for k, fl in G.list_inits)
    b += b'LST1' + struct.pack('<I', len(G.list_inits)) + lrows          # initial values of list (2) / dict (3) variables
    b += b'FVAR' + sect('<iii', [(G.font_map[i], G.font_map[a], G.font_map[c]) for i, (a, c) in sorted(getattr(G, 'font_vars', {}).items())])
    b += b'ATL1' + sect('<i', [(x,) for x in G.atl_words])
    b += b'MOVI' + sect('<iBBhiiii', [(m['fid'], m['kind'], m['flags'], 0, m['first'], m['n'], m['ticks'], m['audio']) for m in G.movies])
    # CSW1: run-time ConditionSwitch pictures: file id of the switch, branch count, (expression, file) per branch
    csw = [(fi['id'], G.cswitches[fi['src']]) for fi in G.files if fi['kind'] == 'cswitch']
    b += b'CSW1' + struct.pack('<I', len(csw)) + b''.join(struct.pack('<ii', fid, len(rows)) + b''.join(struct.pack('<ii', e, f) for e, f in rows) for fid, rows in csw)
    b += b'FMAP' + sect('<i', [(G.font_map[i],) for i in getattr(G, 'screen_font_spec', [])])    # screen text fonts -> atlas entry
    b += b'PYC1' + sect('<i', [(x,) for x in pyc])                        # subroutines + classes (pycompile.finish)
    if anam: b += b'ANAM' + sect('<iiii', anam)
    b += b'LFP1' + sect('<I', [(fp,) for fp in label_fingerprints()])     # keep last: older players stop at it
    # CSCR: per character its say screen (id, `who` / `what` parameter variables) or -1
    def cscr(c):
        nm = c.get('screen')
        if not nm or SCR.IDS.get(nm) is None or SCR.DEFS.get(SCR.IDS[nm], {}).get('root') in (None, -1): return (-1, -1, -1)
        return (SCR.IDS[nm], var_id(SCR.mangle(nm, 'who')), var_id(SCR.mangle(nm, 'what')))
    b += b'CSCR' + sect('<iii', [cscr(c) for c in G.chars])
    # NVLS: the game's nvl screen (screen id, its dialogue variable: a list of [who, what] lists) or nothing
    ns = getattr(G, 'nvl_screen', None)
    b += b'NVLS' + sect('<ii', [ns] if ns else [])
    b += b'OVLF' + sect('<i', [(o,) for o in getattr(G, 'overlay_acts', [])])   # overlay functions: action lists run per interaction
    # sections after LFP1: players before kc-engine stop at LFP1 and ignore them
    b += b'BOOT' + sect('<ii', [(G.label_pc.get('splashscreen', -1), G.label_pc.get('before_main_menu', -1))])   # special labels run before the title
    b += IMG.sections(geom()[0])                                          # GRP1 groups, RCL1 recolour specs
    # LCN1: layeredimage layer conditions: tag, entry, if_all / if_any / if_not counts, then their attribute sids
    lc = [(ti, c) for ti, t in enumerate(G.tags) for c in t.get('cond', ())]
    b += b'LCN1' + struct.pack('<I', len(lc)) + b''.join(
        struct.pack('<iiiii', ti, e, len(al), len(an), len(no)) + b''.join(struct.pack('<i', x) for x in al + an + no)
        for ti, (e, al, an, no) in lc)
    IMG.PARTS.cv = sys.modules[__name__]; b += IMG.PARTS.section(geom()[0])      # written only with particles, players before them stop at it
    # TLAY: (tag, layer) shown other than on master: a save made with other layer numbers finds its picture's layer (last: other players stop at it)
    if getattr(G, 'tag_layers', None): b += b'TLAY' + sect('<ii', list(G.tag_layers))
    own = own_places()          # OWNP: pictures with a place of their own (players before it stop here and show them at the default one)
    if own: b += b'OWNP' + sect('<iiii4f', own)
    (out / 'script.bin').write_bytes(b)
    # data.pak: script, font, images and audio in one file (one file to copy to the card; one open + seek per
    # asset on the PSP instead of a FAT directory scan among thousands of files)
    snd = [f for f in G.files + [f['own'] for f in G.files if f.get('own')] if f['kind'] in ('mp3', 'pcm', 'voice') and f.get('path')]
    old = AID.old_names(OLD_PAKS, [(f['path'], out / f['path'], f.get('fmt', 0)) for f in snd]) if OLD_PAKS else ''
    if old: (out / AID.OLD).write_text(old, newline='\n')
    # (sorted after the first two: the player's search needs it)
    names = ['script.bin', 'font.bin'] + sorted([AID.OLD] * bool(old) + [p.relative_to(out).as_posix() for d in ('img', 'aud', 'vid') for p in (out / d).glob('*') if p.is_file() and p.suffix in ('.tex', '.mp3', '.pcm', '.pmf')] + ['screens.bin'])
    idx = b''.join(struct.pack('<H', len(n)) + n.encode() + b'\0' * 8 for n in names)
    PAK_VERSION = 2                     # RPK2 = RPK1 + u32 format version (player reads both)
    off = (16 + len(idx) + 15) & ~15; ents = []
    phase('script')
    with open(out / 'data.pak', 'wb') as pk:
        pk.write(b'\0' * off)
        for n in names:
            d = (out / n).read_bytes(); ents.append((n, pk.tell(), len(d))); pk.write(d)
            pk.write(b'\0' * (-pk.tell() % 16))
        pk.seek(0)
        pk.write(struct.pack('<4sIII', b'RPK2', len(names), len(idx), PAK_VERSION))
        pk.write(b''.join(struct.pack('<H', len(n)) + n.encode() + struct.pack('<II', o, l) for n, o, l in ents))
    # ---- report
    orig = sum((vfs.files[n].stat().st_size for n in vfs.files), 0) + sum(p.stat().st_size for p in set(a[0] for a in vfs.arch.values()))
    conv = (out / 'data.pak').stat().st_size
    r = [f'game: {G.name}  ({gdir})', f'screen {G.screen_w}x{G.screen_h} -> scale {geom()[0]:.3f}, area {geom()[1]}x{geom()[2]} at +{geom()[3]}+{geom()[4]}',
         f'labels {len(G.label_pc)}  code words {len(G.code)}  strings {len(G.strings)}  vars {len(G.vars)}  chars {len(G.chars)}',
         f'image tags {len(G.tags)}  files {len(G.files)}  placements {len(G.places)}  glyphs {nglyph} emoji {getattr(G, 'emoji_count', 0)} (fonts px: dialogue {gf[0][1]}, names {gf[1][1]}, menus {gf[2][1]}, choices {gf[3][1]}; atlas entries {max(G.font_map) + 1})', f'font sizes (screen scale -> PSP px): {G.font_report}',
         f'statements in labels: {G.stmt_total}, compiled fully: {G.stmt_ok} ({100.0 * G.stmt_ok / max(1, G.stmt_total):.1f}%)',
         f'game folder size {orig / 1e6:.1f} MB -> converted {conv / 1e6:.1f} MB  (images {asset_stats["img_in"] / 1e6:.1f} -> {asset_stats["img_out"] / 1e6:.1f} MB, audio {asset_stats["aud_in"] / 1e6:.1f} -> {asset_stats["aud_out"] / 1e6:.1f} MB)',
         f'movies {asset_stats["movies"]} (video {asset_stats["movies_video"]}: {asset_stats["video_bytes"] / 1e6:.1f} MB, frame loops {asset_stats["movies_anim"]}: {asset_stats["anim_kb"]} KB of textures), tiled images {asset_stats["tiled"]}, long sounds cut to {LONG_SOUND_S} s loops {asset_stats["sounds_cut"]}',
         f'convert time {time.time() - t0:.1f} s',
         'phases: ' + ', '.join(f'{k} {v:.1f} s' for k, v in PHASE.items()) + f'; read {READ["bytes"] / 1e6:.0f} MB in {READ["reads"]} reads; '
         + 'sound thread time: ' + ', '.join(f'{k} {AUD_T[k]:.0f} s ({AUD_T[k + "_n"]:.0f} files, {AUD_T[k + "_mb"]:.0f} MB)' for k in ('voice', 'mp3', 'pcm') if AUD_T[k + '_n'])
         + f'; cached: {asset_stats["img_cached"]} pictures, {asset_stats["aud_cached"]} sounds',
         'creator-defined statements: ' + (', '.join(f'{n} ({how}) x{v}' for (n, how), v in sorted(G.__dict__.get('cds_counts', {}).items())) or 'none'),
         '', 'unsupported / approximated (count, first example):']
    for k, v in LOG.most_common(): r.append(f'  {v:5d}  {k}: {EXAMPLES[k]}')
    r.append(''); r += scr_report
    r.append(''); r.append('image tags (entries):')
    r.append('  ' + ', '.join(f"{t['name']}({len(t['ent'])})" for t in G.tags))
    r.append('gui skin: ' + (', '.join(f'{k}={v}' for k, v in sorted(G.gui.items())) if getattr(G, 'gui', None) else 'none'))
    r.append('layers: ' + ', '.join(f'{k}={v}' for k, v in sorted(G.layerz.items(), key=lambda x: x[1])))
    (out / 'report.txt').write_text('\n'.join(r) + '\n')
    if DUMP_CODE: (out / 'code.txt').write_text(''.join('%6d %s:%d %s\n' % x for x in getattr(G, 'srcmap', [])))
    try:
        if DUMP_CODE: (out / 'code.json').write_text(__import__('json').dumps(dict(code=G.code, exprs=G.exprs, vars=list(G.vars), strings=G.strings, pyc=pyc, init=[(k, [y for x in G.list_inits[v][1] for y in [None if x[0] == 8 else x[1] if x[0] != 1 else G.strings[x[1]]]] if k in 'LD' else (G.strings[v] if k == 's' and isinstance(v, int) and 0 <= v < len(G.strings) else v)) for k, v in G.var_init])))
    except IndexError: pass          # code.json is best effort (list inits of run-time strings)
    print('\n'.join(r))

if __name__ == '__main__':
    main()
