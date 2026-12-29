"""What `play`, `queue`, `voice`, renpy.music.play and Play() name -> the operands of the player's OP_PLAY / OP_QUEUE.

A file index per item; -2 - e for an item the game names at run time (expression e gives a name or a list of names).
Ren'Py's partial playback ("<from 1.5 to 7 loop 2>music.ogg", "<silence 1.3>", renpy/audio/audio.py split_filename) is a
file record of kind 'part' whose path is the part in front of the base file's path: "<from 1.5 loop 2>aud/0012.mp3". The
sound itself is stored once, however many parts of it are played. Player: psp/audio_items.c, psp/vn_aspec.h."""
import collections, ast, re

cv = None               # convert.py (set by main)
AUDIO_EXT = ('.ogg', '.opus', '.mp3', '.mp2', '.wav', '.flac', '.oga', '.m4a', '.webm')
DIRS = ('', 'audio/', 'music/', 'sound/', 'sfx/')
KIND = {0: 'mp3', 2: 'voice'}           # script channel -> file kind (others: 'pcm', played from RAM)
WILD = None                             # in a name's pieces: known only at run time
PLAYING = '\1'                          # the same, but one of the sounds the game plays anyway (renpy.music.get_playing)

# ---------------------------------------------------------------- "<from ..>": the same reading as psp/vn_aspec.h
LIMIT = 1e6                             # no time in a sound (seconds) or volume is larger: the player gets milliseconds in 32 bits
def expr_of(src):
    """the parsed expression, None when it is not one (or nested too deep to look at)"""
    try: return ast.parse(src.strip(), mode='eval').body
    except (SyntaxError, ValueError, RecursionError, MemoryError): return None

def parse(name):
    """-> ({clause: value}, file name); the dict is None for a part Ren'Py refuses"""
    m = re.match(r'<(.*)>(.*)', name, re.S)
    if not m: return {}, name
    w = m.group(1).split(); d = {}
    if len(w) % 2: return None, m.group(2)
    for k, v in zip(w[::2], w[1::2]):
        if k == 'sync': d[k] = v; continue
        try: v = float(v)
        except ValueError: return None, m.group(2)
        if k not in ('from', 'to', 'loop', 'silence', 'volume') or not abs(v) < LIMIT: return None, m.group(2)
        d[k] = v if k == 'to' else max(v, 0.0)
    return d, m.group(2)

def text(d):
    """the part as script.bin has it; '' = the whole file, from its start"""
    d = dict(d)
    if not d.get('from'): d.pop('from', None)
    if d.get('volume') == 1: d.pop('volume')
    if d.get('loop') == d.get('from', 0) and 'sync' not in d: d.pop('loop')            # a loop goes back to from anyway
    return '<' + ' '.join('%s %s' % (k, d[k] if k == 'sync' else ('%.4f' % d[k]).rstrip('0').rstrip('.')) for k in ('sync', 'from', 'to', 'loop', 'silence', 'volume') if k in d) + '>' if d else ''

CLAUSE = re.compile(r'(fadein|fadeout|volume|loop|noloop|if_changed)\b')
def statement(t):
    """`play music <expression> fadein 1 loop` -> (channel, expression, {clause: text or ''})"""
    m = re.match(r'(?:play|queue)\s+(\w+)\s+(.*)$', t, re.S)
    if not m: return None, '', {}
    s = m.group(2); cut = []; i = depth = 0; quote = None
    while i < len(s):
        c = s[i]
        if quote:
            if c == '\\': i += 1
            elif s.startswith(quote, i): i += len(quote) - 1; quote = None
        elif c in '"\'': quote = c * 3 if s.startswith(c * 3, i) else c; i += len(quote) - 1
        elif c in '([{': depth += 1
        elif c in ')]}': depth -= 1
        elif depth == 0 and i and not (s[i - 1].isalnum() or s[i - 1] in '_.'):
            k = CLAUSE.match(s, i)
            if k: cut.append((i, k.end(), k.group(1))); i = k.end(); continue
        i += 1
    cl = {k: s[b:(cut[j + 1][0] if j + 1 < len(cut) else len(s))].strip() for j, (_, b, k) in enumerate(cut)}
    return m.group(1), s[:cut[0][0]].strip() if cut else s.strip(), cl

def number(src, what, t, default=0.0):
    """a clause's value; one the converter cannot know is reported"""
    if not src: return default
    v = cv.num(src.strip('() '))
    if isinstance(v, (int, float)) and abs(v) < LIMIT: return float(v)
    cv.unsup('play ' + what, t); return default

# ---------------------------------------------------------------- items
def item(name, chan, volume=1.0):
    """a constant name -> [file index] ([]: missing, reported)"""
    d, fn = parse(name)
    if d is None: cv.unsup('audio part not understood', name); d = {}
    if volume != 1.0: d['volume'] = d.get('volume', 1.0) * volume
    if 'silence' in d: base = -1
    else:
        n = cv.VFSI.find(fn, DIRS)
        if not n: cv.unsup('audio file missing', repr(name)); return []
        base = cv.file_id(KIND.get(chan, 'pcm'), n)
    t = text(d)
    if not t: cv.G.aud_whole.add(base); return [base]
    cv.G.fmt9 = True
    return [cv.file_id('part', (t, base))]

def named_file(name):
    """audio/<name>.<ext> is the variable <name> in Ren'Py"""
    return next((c for c in cv.VFSI.names() if c.lower().startswith('audio/') and c.lower().endswith(AUDIO_EXT) and c.rsplit('/', 1)[-1].rsplit('.', 1)[0].lower() == name.lower()), None)

def fold(n):
    """a string made of constants, else None"""
    if isinstance(n, ast.Constant): return n.value if isinstance(n.value, str) else None
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
        a, b = fold(n.left), fold(n.right); return None if a is None or b is None else a + b
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ('_', '__', 'str') and len(n.args) == 1 and not n.keywords: return fold(n.args[0])
    if isinstance(n, ast.JoinedStr) and all(isinstance(v, ast.Constant) for v in n.values): return ''.join(v.value for v in n.values)
    return None

def items(expr, chan, volume=1.0):
    """play / queue / voice argument -> operands, in order"""
    n = expr_of(expr)
    try:
        if n is not None: return node(n, chan, volume, 0, [4000])
    except RecursionError: pass
    cv.unsup('audio file missing', expr); return []

def node(n, chan, volume, depth, left):
    """left: [how many more names and list entries are looked at], for lists of lists of lists"""
    G = cv.G; left[0] -= 1
    if depth > 6 or left[0] < 0: return []
    if isinstance(n, (ast.List, ast.Tuple)):
        out = []
        for x in n.elts:
            if left[0] < 0: cv.unsup('playlist too long (its beginning only)', ast.unparse(n)[:100]); break
            out += node(x, chan, volume, depth + 1, left)
        return out
    s = fold(n)
    if s is not None: return item(s, chan, volume)
    if isinstance(n, ast.Constant): return []                    # None: nothing plays
    if isinstance(n, (ast.Name, ast.Attribute)):
        nm = ast.unparse(n); nm = nm[6:] if nm.startswith('store.') else nm
        keys = (nm,) if nm.startswith('audio.') else ('audio.' + nm, nm)         # (play statements look in the audio namespace first)
        for k in keys:
            if k in G.aud_set or cv.PY.is_local(k) or k.startswith('pyc__l_'): return dynamic(ast.parse(k, mode='eval').body, chan, volume)
            src = G.defines.get(k); src = G.vars.get(k) if src is None else src
            if isinstance(src, str):
                v = expr_of(src)
                if v is None: break
                return node(v, chan, volume, depth + 1, left)
        f = named_file(nm.split('.')[-1])
        if f: return item(f, chan, volume)
        if isinstance(n, ast.Attribute) and not nm.startswith(('audio.', 'config.', 'gui.', 'renpy.')) and forms(n) != [[WILD]]: return dynamic(n, chan, volume)
        cv.unsup('audio file missing', nm); return []
    return dynamic(n, chan, volume)

def dynamic(n, chan, volume):
    """named at run time: the expression goes into the script, the files it may name into ANAM"""
    out = []; src = ast.unparse(n)
    try: cv.emit_e(cv.PY.Py2Names().visit(n), out)
    except Exception: cv.unsup('audio file missing', src); return []
    if volume != 1.0: cv.unsup('play volume', src)
    G = cv.G; G.fmt9 = True; i = len(G.exprs); G.exprs.extend(out + [cv.E_END]); G.aud_dyn.append((n, chan))
    return [-2 - i]

# ---------------------------------------------------------------- names made at run time
def scan(trees, all_src):
    """fills G.aud_set: variable -> the different expressions it is given while the game runs (None: not known), and
    G.aud_loops: registered channel -> does it loop by itself"""
    G = cv.G; S = G.aud_set
    def put(k, src): S.setdefault(k[6:] if k.startswith('store.') else k, {})[src] = 1          # (a dict: each once, in order)
    def params(t):
        m = re.match(r'(?:label|def)\s+[\w.]+\s*\((.*)\)\s*(?:hide\s*)?:', t, re.S)
        try: a = ast.parse('def f(%s): pass' % m.group(1)).body[0].args if m else None
        except (SyntaxError, ValueError, RecursionError, MemoryError): a = None
        if a:
            for x in a.posonlyargs + a.args + a.kwonlyargs: put(x.arg, None)
    def walk(lines, run, glob):
        """run: this code runs during the game; glob: names a function declares global (None: not in a function)"""
        for l in lines:
            t = l.text
            if re.match(r'(init|python early|screen|style|transform|image|translate|testcase)\b', t) and not re.match(r'init\s*=', t): walk(l.kids, False, None); continue
            if re.match(r'(default|define)\b', t): continue
            if t.startswith('label'): params(t); walk(l.kids, True, None); continue
            if re.match(r'def\s', t): walk(l.kids, True, {w.strip() for k in l.kids if k.text.startswith('global ') for w in k.text[7:].split(',')}); continue
            m = re.match(r'(?:\$\s*)?([A-Za-z_][\w.]*)\s*(\+?)=(?!=)\s*(.+)$', t, re.S)
            if m and run and (glob is None or m.group(1) in glob or '.' in m.group(1)): put(m.group(1), None if m.group(2) else m.group(3))
            m = re.match(r'for\s+(\w+)\s+in\b', t)
            if m and run and glob is None: put(m.group(1), None)
            walk(l.kids, run, glob)
    for tr in trees.values(): walk(tr, True, None)
    for m in re.finditer(r'''Set(?:Variable|Field)\(\s*(?:(\w+)\s*,\s*)?["']([\w.]+)["']\s*,\s*("[^"\n]*"|'[^'\n]*'|[\w.]+)''', all_src):
        put((m.group(1) + '.' if m.group(1) not in (None, 'store') else '') + m.group(2), m.group(3))
    for m in re.finditer(r'register_channel\(\s*["\'](\w+)["\']([^\n]*)', all_src):
        rest = m.group(2); k = re.search(r'\bloop\s*=\s*(True|False)', rest) or re.match(r'\s*,\s*["\'][^"\']*["\']\s*,\s*(True|False)', rest)
        G.aud_loops[m.group(1)] = not k or k.group(1) == 'True'

def loops(channel):
    """does the channel loop when the statement does not say (Ren'Py: registered channels do, unless told otherwise)"""
    return cv.G.aud_loops.get(channel, cv.CHANNELS.get(channel, 4) == 0)

FORMS, PIECES = 200, 40                 # more forms of a name put together, or pieces in one, are not told apart: WILD
def forms(n):
    """what a name can look like: a list of forms, each a list of strings and WILD (known only in the running game)"""
    memo = cv.G.__dict__.setdefault('aud_forms', {}); k = ast.unparse(n)
    if k not in memo:
        try: memo[k] = _forms(n, ())
        except RecursionError: memo[k] = [[WILD]]
    return memo[k]

def _forms(n, path):
    """path: the names being followed. Names that only stand for each other (`prev = cur`, `cur = prev`) are gone through
    once each: a circle adds nothing. Inside a string that is put together, a name that is still being followed
    (`x = x + "b"`) is WILD, and every other name is worked out once (aud_inner)"""
    out = {}; todo = collections.deque([(n, path)]); seen = set()
    def add(f): out[tuple(f)] = 1
    while todo:
        n, path = todo.popleft(); s = fold(n); fn = ast.unparse(n.func) if isinstance(n, ast.Call) else ''
        if s is not None: add([s])
        elif isinstance(n, (ast.List, ast.Tuple)): todo.extend((x, path) for x in n.elts)
        elif isinstance(n, ast.IfExp): todo.extend(((n.body, path), (n.orelse, path)))
        elif isinstance(n, ast.BoolOp): todo.extend((x, path) for x in n.values)
        elif isinstance(n, ast.Subscript) and isinstance(n.value, (ast.List, ast.Name)): todo.append((n.value, path))
        elif fn in ('renpy.random.choice', 'random.choice') and n.args: todo.append((n.args[0], path))
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            for f in _joined(n, path): add(f)
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mod) and fold(n.left) is not None: add(_split(r'%[-+#0-9.]*[a-zA-Z]', fold(n.left)))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == 'format' and fold(n.func.value) is not None: add(_split(r'\{[^{}]*\}', fold(n.func.value)))
        elif isinstance(n, ast.JoinedStr): add([v.value if isinstance(v, ast.Constant) else WILD for v in n.values])
        elif re.fullmatch(r'renpy\.(music|sound|audio)\.get_playing', fn) or isinstance(n, ast.Constant) and n.value is None: add([PLAYING])
        elif isinstance(n, (ast.Name, ast.Attribute)):
            nm = ast.unparse(n); nm = nm[6:] if nm.startswith('store.') else nm
            if nm in path: add([WILD]); continue
            if nm in seen: continue
            seen.add(nm); vals = _values(nm)
            for v in vals:
                if v is None: add([WILD])
                else: todo.append((v, path + (nm,)))
            if not vals: add([WILD])
        else: add([WILD])
    return [list(f) for f in out] or [[WILD]]

def _values(nm):
    """the parsed expressions a name is given anywhere (None: one that is not known)"""
    G = cv.G; memo = G.__dict__.setdefault('aud_values', {})
    if nm not in memo:
        srcs = [x for k in dict.fromkeys(('audio.' + nm, nm)) for x in list(G.aud_set.get(k, ())) + [y for y in (G.defines.get(k), G.vars.get(k)) if isinstance(y, str)]]
        memo[nm] = [expr_of(x) if x else None for x in dict.fromkeys(srcs)]
    return memo[nm]

def _joined(n, path):
    """a + b + c -> its forms"""
    parts = []
    while isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add): parts.append(n.right); n = n.left
    res = [()]; inner = cv.G.__dict__.setdefault('aud_inner', {})
    for x in [n] + parts[::-1]:
        k = ast.unparse(x) if isinstance(x, (ast.Name, ast.Attribute)) else None
        if len(path) > 40 or k is not None and k.replace('store.', '', 1) in path: fs = [[WILD]]
        elif k is None: fs = _forms(x, path)
        else:
            if k not in inner: inner[k] = _forms(x, path)
            fs = inner[k]
        if len(res) * len(fs) > FORMS: fs = [[WILD]]
        res = list(dict.fromkeys(_tidy(a + tuple(f)) for a in res for f in fs))
    return res

def _tidy(f):
    """neighbouring strings joined, WILDs in a row made one"""
    out = []
    for x in f:
        if x is PLAYING: return (PLAYING,)
        if out and x is WILD and out[-1] is WILD: continue
        if out and x is not WILD and out[-1] is not WILD: out[-1] += x
        else: out.append(x)
    return tuple(out) if len(out) <= PIECES and sum(len(x) for x in out if x) < 2000 else (WILD,)

def _split(rx, s):
    out = []
    for i, x in enumerate(re.split('(' + rx + ')', s)): out.append(WILD if i % 2 else x)
    return out

def mentioned():
    """every audio file a string in the scripts names (for names nothing is known about)"""
    G = cv.G
    if G.aud_said is None:
        G.aud_said = set()
        for m in re.finditer(r'"([^"\n]+)"|\'([^\'\n]+)\'', G.all_src):
            s = m.group(1) or m.group(2)
            if s.lower().endswith(AUDIO_EXT):
                f = cv.VFSI.find(s[s.rfind('>') + 1:], DIRS)
                if f: G.aud_said.add(f)
    return G.aud_said

def fits(name, pieces):
    """is the name these pieces in this order, anything between them (the first and last at its ends)"""
    if len(pieces) == 1: return name == pieces[0]
    at = len(pieces[0]); end = len(name) - len(pieces[-1])
    if at > end or not name.startswith(pieces[0]) or not name.endswith(pieces[-1]): return False
    for p in pieces[1:-1]:
        at = name.find(p, at, end)
        if at < 0: return False
        at += len(p)
    return True

def names():
    """ANAM: the files names made at run time may mean -> [(name sid, music, voice, effect file index or -1)]"""
    G = cv.G; want = {}
    for k in ('aud_forms', 'aud_values', 'aud_inner'): G.__dict__.pop(k, None)       # (worked out again, now that everything is known)
    files = {f: f.lower() for f in cv.VFSI.names() if f.lower().endswith(AUDIO_EXT)}
    used = {}                                                             # file -> the kinds the script's own statements play it as
    for f in G.files:
        if f['kind'] in ('mp3', 'voice', 'pcm'): used.setdefault(f['src'], set()).add(f['kind'])
    for n, chan in sorted(G.aud_dyn, key=lambda x: any(PLAYING in f for f in forms(x[0]))):       # (what is playing: last, when the others are known)
        col = {0: 0, 2: 1}.get(chan, 2); kind = ('mp3', 'voice', 'pcm')[col]; got = set()
        for form in forms(n):
            if PLAYING in form:
                got |= {f for f in used if kind in used[f] and f in files} | {f for f in want if col in want[f]}; continue
            s = ''.join('\0' if p is WILD else p for p in form); s = s[s.rfind('>') + 1:]
            if s.startswith('<') : s = '\0'                              # a part that ends in a run-time piece
            if len(s.replace('\0', '')) < 3 or re.fullmatch(r'\0\.\w+', s):
                # nothing known: the sounds the scripts name, but not a second copy (effects are big) of every voice line and track they play elsewhere
                got |= {f for f in mentioned() if kind in used.get(f, (kind,))}; continue
            if '\0' not in s:
                f = cv.VFSI.find(s, DIRS); got |= {f} if f in files else set(); continue
            rest = s.lower().lstrip('/').split('\0')
            got |= {f for f, low in files.items() if any(low.startswith(d) and fits(low[len(d):], rest) for d in DIRS)}
        if not got: cv.unsup('audio file missing', ast.unparse(n))
        for f in got: want.setdefault(f, set()).add(col)
    rows = []
    for f in sorted(want):
        r = [cv.file_id(('mp3', 'voice', 'pcm')[c], f) if c in want[f] else -1 for c in range(3)]
        G.aud_whole.update(i for i in r if i >= 0); rows.append((cv.G.s(f), *r))
    return rows

# ---------------------------------------------------------------- after the sounds are converted
def long_parts(convert):
    """An effect over LONG_SOUND_S keeps only its beginning: a part of such a sound gets a file of its own (one per
    range). convert(record): converts one more sound (record: kind, src, id, ss, to)"""
    G = cv.G; own = {}; left = set()
    for f in G.files:
        if f['kind'] != 'part' or f['src'][1] < 0: continue
        b = G.files[f['src'][1]]; d = parse(f['src'][0])[0]
        if b['kind'] != 'pcm' or not b.get('cut') or 'sync' in d: left.add(f['src'][1]); continue
        lo = min(d.get('from', 0.0), d.get('loop', d.get('from', 0.0))); hi = d.get('to', -1.0)
        if hi >= 0 and hi <= lo or lo <= 0 and hi < 0: left.add(f['src'][1]); continue       # (its beginning: the kept part)
        k = (f['src'][1], lo, hi)
        if k not in own:
            own[k] = dict(kind='pcm', src=b['src'], id=len(G.files) + len(own), ss=lo, to=hi); convert(own[k])
        for c in ('from', 'to', 'loop'):
            if c in d: d[c] -= lo
        if hi >= 0: d.pop('to')
        d.setdefault('from', 0.0); f['own'] = own[k]; f['part'] = text(d)
    return {b for b, _, _ in own if b not in left and b not in G.aud_whole}                    # files nothing plays any more

def finish():
    """the 'part' records take their path and format from the base file"""
    for f in cv.G.files:
        if f['kind'] != 'part': continue
        b = f.get('own') or (cv.G.files[f['src'][1]] if f['src'][1] >= 0 else None)
        f.update(path=f.get('part', f['src'][0]) + (b['path'] if b else ''), w=0, h=0, ox=0, oy=0, ow=0, oh=0, fmt=b.get('fmt', 0) if b else 0, cut=0)
