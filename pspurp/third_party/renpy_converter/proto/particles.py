"""Moving particles (snow, rain, petals): SnowBlossom(...), Particles(SnowBlossomFactory(...)), functions of the game returning one, and
a game's own factory class: run once at convert time, the paths of its flakes are stored (flakesim.py); what that can't run is drawn as
plain falling flakes with the picture, number, speed, size and opacity read from its code. File kind 'flakes', section PART (psp/particles.c)."""
import ast, copy, math, struct
import flakesim as SIM
cv = None               # convert (set by initimg)
MAX_WORK = 16_000_000   # steps all recordings of a game may cost together (about a minute)
MAX_STORED = 200_000    # points of all recordings together, before thinning (400 KB in the player)
MAX_FLAKES = 300        # drawn at once per effect
MAX_EFFECTS = 64
CELL = 4                # an AlphaMask over particles: one mask value per 4 x 4 screen px
NAMES = {'SnowBlossom': ('d', 'count', 'border', 'xspeed', 'yspeed', 'start', 'fast', 'horizontal'),
         'SnowBlossomFactory': ('image', 'count', 'xspeed', 'yspeed', 'border', 'start', 'fast', 'rotate')}
PREFIX = ('renpy.display.particle.', 'renpy.exports.', 'renpy.')

class No(Exception): pass

def short(fname):
    for p in PREFIX:
        if fname.startswith(p): return fname[len(p):]
    return fname

class _Bind(ast.NodeTransformer):
    def __init__(self, env): self.env = env
    def visit_Name(self, n): return self.env.get(n.id, n)

def bound(params, defaults, call):
    env = dict(zip(params[len(params) - len(defaults):], defaults)); env.update(zip(params, call.args))
    env.update({k.arg: k.value for k in call.keywords if k.arg}); return env

def expand(call):
    """a call of a game function that returns a particle effect -> the returned call with its arguments put in"""
    for _ in range(8):
        fn = ast.unparse(call.func)
        if short(fn) in ('SnowBlossom', 'Particles'): return call
        fd = cv.G.pyfuncs.get(fn); r = None
        for x in ast.walk(fd) if fd is not None else ():
            if isinstance(x, ast.Return) and isinstance(x.value, ast.Call) and cv.IMG.is_particles(ast.unparse(x.value.func)): r = x.value; break
        if r is None: raise No('no particle effect returned')
        env = bound([a.arg for a in fd.args.args], fd.args.defaults, call)
        if sum(1 for _ in ast.walk(ast.Module([v for v in env.values()], []))) > 2000: raise No('too long')
        call = _Bind(env).visit(copy.deepcopy(r))
        if sum(1 for _ in ast.walk(call)) > 5000: raise No('too long')
    raise No('functions inside functions')

def value(n):
    """a number, (low, high) or flag; No when not known at convert time"""
    src = ast.unparse(n)
    for s, v in (('renpy.config.screen_width', cv.G.screen_w), ('config.screen_width', cv.G.screen_w), ('renpy.config.screen_height', cv.G.screen_h), ('config.screen_height', cv.G.screen_h)): src = src.replace(s, str(v))
    v = cv.SCR.try_sval(src)
    ok = lambda x: isinstance(x, (int, float)) and math.isfinite(x) and abs(x) <= 1e6
    if isinstance(v, (tuple, list)) and len(v) == 2 and all(map(ok, v)): return float(v[0]), float(v[1])
    if isinstance(v, bool) or isinstance(n, ast.Constant) and n.value is None: return bool(v)
    if not ok(v): raise No('value not known: ' + ast.unparse(n)[:40])
    return float(v)

def rng(v): return v if isinstance(v, tuple) else (float(v), float(v))
def one(v): return (v[0] + v[1]) / 2 if isinstance(v, tuple) else float(v)

# ---- a game's own factory: numbers read from its class (and the particle classes it makes)
def class_ranges(cname):
    """{variable or attribute name: (low, high)} for constants and random.uniform(a, b) in the class and the classes it calls"""
    G = cv.G; todo, seen, out = [cname], {cname}, {}
    while todo and len(seen) < 8:
        c = G.pyclasses.get(todo.pop(0))
        if c is None: continue
        pairs = {}
        for x in ast.walk(c):
            if isinstance(x, ast.Assign) and len(x.targets) == 1 and isinstance(x.targets[0], ast.Name) and isinstance(x.value, ast.Tuple): pairs[x.targets[0].id] = x.value
        for x in ast.walk(c):
            if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id in G.pyclasses and x.func.id not in seen: seen.add(x.func.id); todo.append(x.func.id)
            if not (isinstance(x, ast.Assign) and len(x.targets) == 1 and isinstance(x.targets[0], (ast.Name, ast.Attribute))): continue
            t = x.targets[0]; name = (t.id if isinstance(t, ast.Name) else t.attr).lower(); v = x.value
            try:
                if isinstance(v, ast.Call) and ast.unparse(v.func) in ('random.uniform', 'random.randint', 'random.randrange', 'renpy.random.uniform', 'renpy.random.randint'):
                    a = v.args
                    if len(a) == 1 and isinstance(a[0], ast.Starred): a = pairs[a[0].value.id].elts if isinstance(a[0].value, ast.Name) and a[0].value.id in pairs else ()
                    if len(a) == 2: out.setdefault(name, (one(value(a[0])), one(value(a[1]))))
                elif isinstance(v, ast.Constant) and type(v.value) in (int, float): out.setdefault(name, rng(value(v)))
            except No: pass
    return out

def own_factory(call):
    """Particles(TheirFactory(image, ...)) -> SnowBlossom values, or No"""
    f = ast.unparse(call.func); r = class_ranges(f)
    def pick(words, avoid=()):
        for w in words:
            for k, v in r.items():
                if w in k and not any(a in k for a in avoid): return v
    n = pick(('max_particles', 'num_particles', 'count', 'max', 'amount'), ('age', 'life', 'speed')); vy = pick(('yspeed', 'speed_y', 'fall', 'base_speed', 'speed'), ('xspeed', 'speed_x', 'wind', 'rot', 'spin'))
    if not n or n[1] < 1 or not vy or not any(vy): raise No('its own class ' + f)
    if 'x' in r and r['x'][1] - r['x'][0] > cv.G.screen_w: n = (0, max(1.0, n[1] * cv.G.screen_w / (r['x'][1] - r['x'][0])))      # they start over a wider strip than the screen: that many are seen
    big = max(map(abs, vy)); vx = pick(('xspeed', 'speed_x', 'drift')) or (-big / 4, big / 4)
    img = None
    for a in list(call.args) + [k.value for k in call.keywords]:
        s = a.value if isinstance(a, ast.Constant) else None
        if isinstance(a, ast.Call) or isinstance(s, str) and (cv.VFSI.find(s, ('', 'images/')) or tuple(s.split()) in cv.G.images): img = a; break
    if img is None: raise No('its own class ' + f)
    cl = lambda v, lo, hi: None if v is None else (max(lo, min(v)), min(hi, max(v)))
    return dict(image=img, count=n[1], border=100.0, xspeed=vx, yspeed=vy, start=0.0, fast=False, horizontal=False, own=f,
                alpha=cl(pick(('opacity', 'alpha')), 0.0, 1.0), zoom=cl(pick(('size', 'scale', 'zoom')), 0.05, 8.0))

def sharp(f, most):
    """the flake picture for flakes up to `most` times its size -> (picture stored that much larger, the factor their zooms are divided by):
    stored at its own size it would be a few pixels blown up, its bright middle smeared out"""
    s = cv.IMG.pic_size(f); src = f[1]; k = min(float(most), 4.0)
    if k <= 1.01 or not s: return f, 1.0
    k = min(k, 256 / (cv.geom()[0] * max(s)))
    if isinstance(src, str): src = ('img', src, -1, 1.0)
    if k <= 1.01 or not (isinstance(src, tuple) and src[0] == 'img' and src[2] == -1): return f, 1.0
    z = tuple(v * k for v in src[3]) if isinstance(src[3], tuple) else src[3] * k
    return ('file', src[:3] + (z,) + src[4:]), k

def recorded(call, depth):
    """Particles(TheirFactory(...)) run at convert time -> its number in G.part_recs; No with the reason. Same call: same recording"""
    G = cv.G; done = G.__dict__.setdefault('part_sims', {}); k = ast.dump(call)
    if k in done:
        if isinstance(done[k], str): raise No(done[k])
        return done[k]
    recs = G.__dict__.setdefault('part_recs', []); files = {}
    def known(n):
        v = cv.SCR.try_sval(n, known)
        if v is known: raise SIM.No('name ' + n)
        return v
    def size(name):
        try: files[name] = f = flake(ast.Constant(name), depth)
        except No as e: raise SIM.No(str(e))
        s = cv.IMG.pic_size(f)
        if not s: raise SIM.No('flake picture')
        return s[0], s[1]
    left = MAX_WORK - G.__dict__.get('part_work', 0)
    try:
        if left <= 0: raise SIM.No('takes too long')
        try: r = SIM.record(call, G.pyclasses, G.pyfuncs, known, G.screen_w, G.screen_h, size, left)
        finally: G.part_work = G.__dict__.get('part_work', 0) + (SIM.COST[0] if left > 0 else 0)
        if sum(len(x.pts) for x, _ in recs) + len(r.pts) > MAX_STORED: raise SIM.No('too many recorded')
    except SIM.No as e: done[k] = str(e) or 'not run'; raise No(done[k])
    ids, ks = [], []
    for i, (p, soft) in enumerate(r.pics):
        f, z = sharp(files[p], max((s[5] for s in r.segs if s[4] == i), default=1)); ks.append(z); ids.append(cv.file_id(*(cv.IMG.im_ops(f, ('soft',)) if soft else f)))
    r.segs = [s[:5] + (s[5] / ks[s[4]],) + s[6:] for s in r.segs]
    recs.append((r, ids)); done[k] = len(recs) - 1; return done[k]

def flake(node, depth):
    """the picture of one flake: a file (still)"""
    f = cv.disp_file(ast.unparse(node), depth + 1)
    if f and f[0] == 'atlimg':              # an ATL image: its first picture
        import re
        for ln in cv.G.atlimg[f[1]]:
            if re.match(r'[\'"]', ln.text.strip()): f = cv.disp_file(cv.lex(ln.text) and re.match(r'([\'"]).*?\1', ln.text.strip()).group(0), depth + 1); break
    if not f or f[0] not in ('file', 'cswitch'): raise No('flake picture')
    return f

def effect(call, depth):
    """a particle displayable -> ('flakes', index into G.parts); None (reported) when it can't be drawn"""
    src = ast.unparse(call)
    try:
        call = expand(call); names = NAMES['SnowBlossom']
        if short(ast.unparse(call.func)) == 'Particles':
            c = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == 'factory'), None)
            if not isinstance(c, ast.Call): raise No('factory')
            call = c; names = NAMES['SnowBlossomFactory'] if short(ast.unparse(c.func)) == 'SnowBlossomFactory' else None
        if names is None:
            try:
                k = recorded(call, depth); r, ids = cv.G.part_recs[k]
                if r.thin: cv.unsup('moving particles: more than %d (the rest dropped)' % MAX_FLAKES, src)
                return add((ids[0], r.seen, 0.0, (0.0, 0.0), (1.0, 1.0), 0.0, False, False, (1.0, 1.0), (1.0, 1.0), None, k))
            except No as e: why = str(e)
            p = own_factory(call)
        else:
            a = bound(list(names), [], call); get = lambda k, d: value(a[k]) if k in a else d
            img = a.get(names[0])
            if img is None: raise No('flake picture')
            p = dict(image=img, count=one(get('count', 10.0)), border=one(get('border', 50.0)), xspeed=rng(get('xspeed', (20.0, 50.0))), yspeed=rng(get('yspeed', (100.0, 200.0))),
                     start=one(get('start', 0.0)), fast=bool(get('fast', False)), horizontal=bool(get(names[7], False)), alpha=None, zoom=None, own=None)
            if p['horizontal'] and names is NAMES['SnowBlossom']: p['xspeed'], p['yspeed'] = p['yspeed'], p['xspeed']
        n = int(p['count'])
        if n < 1: return cv.IMG.null_file()
        if n > MAX_FLAKES: cv.unsup('moving particles: more than %d (the rest dropped)' % MAX_FLAKES, src); n = MAX_FLAKES
        f = flake(p['image'], depth)
        if p['zoom']: f, k = sharp(f, max(p['zoom'])); p['zoom'] = tuple(v / k for v in p['zoom'])
        fid = cv.file_id(*f)
        f = add((fid, n, p['border'], p['xspeed'], p['yspeed'], max(0.0, p['start']), p['fast'], p['horizontal'], p['alpha'] or (1.0, 1.0), p['zoom'] or (1.0, 1.0), None, None))
    except No as e:
        cv.unsup('moving particles (snow, rain ...) not drawn: %s' % e, src); return None
    if p['own']: cv.unsup("moving particles of the game's own class: drawn as plain falling flakes", '%s (%s)' % (src, why))
    return f

def add(row):
    ps = cv.G.__dict__.setdefault('parts', [])
    if row not in ps:
        if len(ps) >= MAX_EFFECTS: raise No('over %d effects' % MAX_EFFECTS)
        ps.append(row)
    return ('flakes', ps.index(row))

def masked(i, m):
    """effect i under an AlphaMask (initimg.mask_file's mask)"""
    row = cv.G.parts[i]
    try: return add(row[:10] + (m, row[11])) if row[10] is None else None
    except No: return None

def mask_grid(m, sc):
    """the mask as one byte per CELL x CELL screen px: (w, h, bytes)"""
    from PIL import Image
    name, kx, ky, x, y, chan, inv = m; G = cv.G
    gw, gh = max(1, math.ceil(G.screen_w * sc / CELL)), max(1, math.ceil(G.screen_h * sc / CELL))
    im = cv.open_picture(cv.VFSI.read(name), name).convert('RGBA').getchannel(chan)
    c = CELL / sc; a = c / kx, 0, (-x) / kx, 0, c / ky, (-y) / ky        # grid cell -> mask pixel
    w, h = max(1, round(im.width * kx / c)), max(1, round(im.height * ky / c))
    if w <= 4 * gw and h <= 4 * gh:             # averaged over the cell
        full = Image.new('L', (gw, gh), 0); full.paste(im.resize((w, h), Image.BOX), (round(x / c), round(y / c)))
    else: full = im.transform((gw, gh), Image.AFFINE, a, Image.BILINEAR)
    d = full.tobytes(); return gw, gh, bytes(255 - v for v in d) if inv else d

def section(sc):
    """PART: what the player needs per effect; nothing when the game has none"""
    G = cv.G; ps = [(f['id'], G.parts[f['src']]) for f in G.files if f['kind'] == 'flakes']
    if not ps: return b''
    b = b'PART' + struct.pack('<I', len(ps)); used = sorted({p[11] for _, p in ps if p[11] is not None})
    for fid, (img, n, bd, xs, ys, start, fast, hor, al, zo, m, k) in ps:
        try: gw, gh, grid = mask_grid(m, sc) if m else (0, 0, b'')
        except (OSError, SyntaxError, ValueError, OverflowError, MemoryError) as e:
            cv.unsup('image file unreadable', 'mask of particles: %s' % e); gw, gh, grid = 0, 0, b''
        b += struct.pack('<iiii', fid, img, n, int(fast) | int(hor) << 1) + struct.pack('<10f', bd * sc, xs[0] * sc, xs[1] * sc, ys[0] * sc, ys[1] * sc, start, al[0], al[1], zo[0], zo[1])
        b += struct.pack('<iiii', -1 if k is None else used.index(k), gw, gh, CELL) + grid + b'\0' * (-len(grid) % 4)
    b += struct.pack('<i', len(used))           # the recorded paths; an effect and its masked copies share one
    for k in used: r, ids = G.part_recs[k]; b += SIM.pack(r, sc, ids)
    return b
