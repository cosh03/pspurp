"""A game's own particle classes (Particles(TheirFactory(...))), run once at convert time: the flakes' paths are recorded and the player
plays them (psp/particles.c), so number, sizes, opacity, speed and wind are the game's. The classes are NOT run by Python: a small
interpreter of its own walks their syntax tree. It knows numbers, strings, lists, tuples, dicts and the game's own classes, has no
way to reach a Python object's attributes, counts every call and loop turn, and caps sizes. What it doesn't know ends it (No)."""
import ast, math, operator, random as _random, struct, time as _time
RATE = 10               # recorded steps a second (straight lines in between)
EVERY = 2               # of them kept in the file: every 2nd (and each flake's last)
FPS = 60                # Ren'Py asks the factory for new particles at every frame
MAX_STEPS = 5_000_000   # calls, loop turns and list elements for one effect (about 40 s)
MAX_TIME = 300          # seconds of processor time for one effect, whatever its steps cost (a last resort; not the wall clock: a busy host would lose the snow)
MAX_LEN, MAX_ALIVE, MAX_POINTS, MAX_SEEN = 20000, 2000, 60000, 300
CLOCK = 1.7e9           # time.time() at the first frame

class No(Exception): pass
class Obj:
    __slots__ = ('cls', 'd')
    def __init__(self, cls): self.cls, self.d = cls, {}
class Cls:
    __slots__ = ('name', 'bases', 'd')
class Fn:
    __slots__ = ('node', 'args', 'defaults', 'body', 'cost', 'cls', 'env')
class Bound:
    __slots__ = ('fn', 'me')
    def __init__(self, fn, me): self.fn, self.me = fn, me
class Mod:
    __slots__ = ('d',)
    def __init__(self, **d): self.d = d
class Api:                  # a function of ours
    __slots__ = ('f',)
    def __init__(self, f): self.f = f
class Pic:
    """a picture file; shade: its colours times this; soft: scaled by Ren'Py's im.FactorScale, which multiplies the colours AND the
    opacity by the opacity (measured in 8.3.4: half opaque -> a quarter opaque and half as bright)"""
    __slots__ = ('src', 'alpha', 'zoom', 'shade', 'soft')
    def __init__(self, src, alpha=1.0, zoom=1.0, shade=1.0, soft=False): self.src, self.alpha, self.zoom, self.shade, self.soft = src, alpha, zoom, shade, soft
BRK, CNT = object(), object()
NUM = (int, float)
COST = [0, 0, MAX_STEPS, 0]     # spent, next look at the clock, limit, end time (one effect is recorded at a time)

# Everything whose work or memory grows with its data pays for it here, and nothing else bounds it: a new builtin or method has to pay too
def pay(n):
    COST[0] += n
    if COST[0] > COST[1]:
        if COST[0] > COST[2] or _time.thread_time() > COST[3]: raise No('takes too long')
        COST[1] = min(COST[2], COST[0] + 10000)
def made(v):
    """a new list, tuple or text: paid by its length, so memory is bounded too"""
    pay(1 + len(v) // 2); return v
def rows(v):
    """a new list of small tuples (items, enumerate, zip): about ten times the memory of a plain one"""
    v = list(v); pay(1 + 4 * len(v)); return v
def weight(*nodes):
    """extra steps for one run through long code"""
    return sum(1 for n in nodes for _ in ast.walk(n)) >> 8
def num(v):
    if not isinstance(v, NUM): raise No('not a number')
    return v
def fine(v):
    if isinstance(v, int) and not isinstance(v, bool) and abs(v) > 1 << 64: raise No('number too big')
    return v
def _add(a, b):
    if type(a) is type(b) and isinstance(a, (list, tuple, str)):
        if len(a) + len(b) > MAX_LEN: raise No('list too long')
        return made(a + b)
    return fine(num(a) + num(b))
def _mul(a, b):
    if isinstance(a, list) and type(b) is int:
        if len(a) * b > MAX_LEN: raise No('list too long')
        return made(a * b)
    return fine(num(a) * num(b))
def _pow(a, b):
    r = float(num(a)) ** float(num(b))
    if isinstance(r, complex): raise No('number')
    return int(r) if type(a) is int and type(b) is int and b >= 0 and abs(r) < 1 << 52 else r
def _shl(a, b):
    if type(a) is not int or type(b) is not int or not 0 <= b <= 64: raise No('shift')
    return fine(a << b)
def _nums(f): return lambda a, b: fine(f(num(a), num(b)))
BIN = {ast.Add: _add, ast.Sub: _nums(operator.sub), ast.Mult: _mul, ast.Div: _nums(operator.truediv), ast.FloorDiv: _nums(operator.floordiv), ast.Mod: _nums(operator.mod),
       ast.Pow: _pow, ast.LShift: _shl, ast.RShift: _nums(operator.rshift), ast.BitAnd: _nums(operator.and_), ast.BitOr: _nums(operator.or_), ast.BitXor: _nums(operator.xor)}
def plain(v): return v is None or isinstance(v, (int, float, str))
def same(a, b): return a == b if plain(a) and plain(b) else a is b
def isin(a, b):
    if isinstance(b, (list, tuple)): pay(len(b) // 8); return any(same(a, x) for x in b)
    if isinstance(b, dict): return key(a) in b
    raise No('in')
CMP = {ast.Eq: same, ast.NotEq: lambda a, b: not same(a, b), ast.Lt: _nums(operator.lt), ast.LtE: _nums(operator.le), ast.Gt: _nums(operator.gt), ast.GtE: _nums(operator.ge),
       ast.Is: lambda a, b: a is b or plain(a) and same(a, b), ast.IsNot: lambda a, b: not CMP[ast.Is](a, b), ast.In: isin, ast.NotIn: lambda a, b: not isin(a, b)}
def key(v):
    if not (plain(v) or isinstance(v, tuple) and len(v) <= 8 and all(map(plain, v))): raise No('dict key')
    return v
def seq(v):
    if isinstance(v, (list, tuple, range, dict)): return made(list(v))
    raise No('not a list')
def copied(v, d=0):
    """a define's value: numbers, texts and lists of them, as the class's own copy"""
    if plain(v): return fine(v)
    if d < 8 and type(v) in (list, tuple): pay(1 + len(v)); return type(v)([copied(x, d + 1) for x in v])
    if d < 8 and isinstance(v, dict): return {key(k): copied(x, d + 1) for k, x in rows(v.items())}
    raise No('define')
def index(v, i):
    if isinstance(v, dict): return v[key(i)]
    if isinstance(v, (list, tuple)) and type(i) in (int, bool): return v[i]
    raise No('index')

class Sim:
    def __init__(self, classes, funcs, known, w, h, seed=1):
        """classes / funcs: name -> syntax tree; known(name) -> a define's value or raises"""
        self.classes, self.funcs, self.known, self.depth, self.now, self.cache, self.env = classes, funcs, known, 0, 0.0, {}, {}
        rnd = _random.Random(seed); A = Api
        def rng(*a):
            if not 1 <= len(a) <= 3 or any(type(x) is not int for x in a): raise No('range')
            r = range(*a)
            if len(r) > MAX_LEN: raise No('range')
            return r
        def shuffle(l): pay(len(self.listed(l))); rnd.shuffle(l)
        def sample(l, k):
            if type(k) is not int or not 0 <= k <= len(seq(l)): raise No('sample')
            return rnd.sample(seq(l), k)
        def reseed(s=None): rnd.seed(num(s) if s is not None else seed)
        def choice(l): return rnd.choice(seq(l))
        def of(f, n=1): return A(lambda *a: f(*(num(x) for x in a)))
        r = Mod(random=A(rnd.random), uniform=of(rnd.uniform), randint=of(rnd.randint), randrange=of(rnd.randrange), choice=A(choice), shuffle=A(shuffle), sample=A(sample),
                seed=A(reseed), gauss=of(rnd.gauss), normalvariate=of(rnd.gauss), triangular=of(rnd.triangular))
        m = Mod(pi=math.pi, e=math.e, tau=math.tau, **{k: of(getattr(math, k)) for k in ('sin', 'cos', 'tan', 'asin', 'acos', 'atan', 'atan2', 'sqrt', 'floor', 'ceil', 'fabs', 'fmod', 'hypot', 'radians', 'degrees', 'exp', 'log')},
                pow=A(_pow))
        t = Mod(time=A(lambda: CLOCK + self.now), perf_counter=A(lambda: self.now), monotonic=A(lambda: self.now))
        def pic(p): return p if isinstance(p, Pic) else Pic(p) if isinstance(p, str) else self.no('picture')
        def alpha(p, a, **k): p = pic(p); return Pic(p.src, p.alpha * max(0.0, min(1.0, float(num(a)))), p.zoom, p.shade, p.soft)
        def factor(p, w_, h_=None, bilinear=True, **k):
            p = pic(p); z = p.zoom * float(num(w_))
            if h_ is not None and num(h_) != num(w_): raise No('uneven size')
            if p.soft or not self.true(bilinear): return Pic(p.src, p.alpha, z, p.shade, p.soft)
            return Pic(p.src, p.alpha * p.alpha, z, p.shade * p.alpha, True)
        def transform(p, zoom=1.0, alpha=1.0, **k):
            if set(k) - {'rotate', 'subpixel', 'anchor', 'xanchor', 'yanchor', 'transform_anchor', 'rotate_pad', 'additive', 'blur'}: raise No('Transform ' + ', '.join(sorted(k)))
            p = pic(p); return Pic(p.src, p.alpha * float(num(alpha)), p.zoom * float(num(zoom)), p.shade, p.soft)
        im = Mod(Alpha=A(alpha), FactorScale=A(factor), Image=A(pic)); conf = Mod(screen_width=w, screen_height=h)
        def agg(f): return A(lambda *a: f([num(x) for x in (seq(a[0]) if len(a) == 1 else a)]))
        def rnd_(v, n=0):
            if type(n) is not int or abs(n) > 20: raise No('round')
            return round(num(v), n) if n else round(num(v))
        self.base = dict(random=r, math=m, time=t, im=im, config=conf, renpy=Mod(random=r, config=conf, display=Mod(im=im), displayable=A(pic), easy=Mod(displayable=A(pic)), store=Mod(im=im)),
                         Image=A(pic), Transform=A(transform), len=A(lambda x: len(x) if isinstance(x, (list, tuple, dict, str, range)) else self.no('len')), range=A(rng), min=agg(min), max=agg(max), sum=agg(sum),
                         abs=of(abs), int=A(lambda v=0: fine(int(num(v)))), float=A(lambda v=0: float(num(v))), bool=A(lambda v=False: self.true(v)), round=A(rnd_), pow=A(_pow),
                         list=A(lambda x=(): seq(x)), tuple=A(lambda x=(): tuple(seq(x))), enumerate=A(lambda x: rows(enumerate(seq(x)))), reversed=A(lambda x: seq(x)[::-1]),
                         zip=A(lambda *a: rows(zip(*map(seq, a)))), object=None, print=A(lambda *a, **k: None))
        self.base['None'] = None; self.base['True'] = True; self.base['False'] = False
    def no(self, w): raise No(w)
    def listed(self, l): return l if isinstance(l, list) else self.no('not a list')
    def true(self, v): return bool(v) if plain(v) or isinstance(v, (list, tuple, dict, range)) else True


    # ---- names, attributes, calls
    def name(self, n):
        if n in self.env: return self.env[n]
        if n in self.classes: v = self.cls(n)
        elif n in self.funcs: v = self.function(self.funcs[n], None)
        elif n in self.base: v = self.base[n]
        else: v = copied(self.known(n))
        self.env[n] = v; return v
    def cls(self, n):
        c = self.cache.get(n)
        if c is None:
            nd = self.classes[n]; c = self.cache[n] = Cls(); c.name, c.d, c.bases = n, {}, []
            if nd.decorator_list or nd.keywords: raise No('class ' + n)
            names = [ast.unparse(b) for b in nd.bases]
            if len(set(names)) < len(names): raise No('class ' + n)
            for s in names:
                if s in self.classes and s != n: c.bases.append(self.cls(s))
                elif s not in ('object', 'renpy.store.object', 'renpy.python.NoRollback', 'NoRollback', 'renpy.rollback.NoRollback'): raise No('class of ' + s)
            for st in nd.body:
                if isinstance(st, ast.FunctionDef): c.d[st.name] = self.function(st, c)
                elif isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name): c.d[st.targets[0].id] = self.ex(st.value)({})
                elif not (isinstance(st, ast.Pass) or isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)): raise No('class body')
        return c
    def function(self, nd, cls):
        a = nd.args
        if getattr(nd, 'decorator_list', None) or a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs: raise No('function ' + nd.name)
        f = Fn(); f.node, f.cls, f.body, f.cost, f.args = nd, cls, None, 1 + weight(nd), [x.arg for x in a.args]; f.defaults = [self.ex(d)({}) for d in a.defaults]; return f
    def find(self, c, n, after=None, d=0):
        if d > 16: raise No('class')
        if n in c.d and after is None: return c.d[n]
        for b in c.bases:
            pay(1); r = self.find(b, n, None, d + 1)
            if r is not None: return r
    def attr(self, o, n):
        if isinstance(o, Obj):
            if n in o.d: return o.d[n]
            v = self.find(o.cls, n)
            if isinstance(v, Fn): return Bound(v, o)
            if v is None: raise No('no attribute ' + n)
            return v
        if isinstance(o, Mod) and n in o.d: return o.d[n]
        if isinstance(o, Cls):
            v = self.find(o, n)
            if v is not None: return v
        if isinstance(o, (list, dict)): pay(4)          # (a kept method is about 1 KB)
        if isinstance(o, list):
            def grow(f):
                def g(*a):
                    if len(o) >= MAX_LEN: raise No('list too long')
                    f(*a)
                return Api(g)
            def drop(x):
                for i, v in enumerate(o):
                    if same(v, x): pay(i // 8); del o[i]; return
                raise No('remove')
            r = dict(append=grow(o.append), insert=grow(o.insert), remove=Api(drop), pop=Api(lambda i=-1: o.pop(i) if type(i) is int else self.no('pop')), clear=Api(o.clear), extend=Api(lambda x: self.extend(o, seq(x)))).get(n)
            if r: return r
        if isinstance(o, dict):
            r = dict(get=Api(lambda k, d=None: o.get(key(k), d)), keys=Api(lambda: made(list(o))), values=Api(lambda: made(list(o.values()))), items=Api(lambda: rows(o.items()))).get(n)
            if r: return r
        raise No('attribute ' + n)
    def extend(self, o, x):
        if len(o) + len(x) > MAX_LEN: raise No('list too long')
        o.extend(x)
    def call(self, f, a, k={}):
        if type(f) is Bound: a = [f.me] + a; f = f.fn
        pay(f.cost if type(f) is Fn else 1)
        if type(f) is Api: return f.f(*a, **k)
        if type(f) is Cls:
            pay(20); o = Obj(f); i = self.find(f, '__init__')
            if i is not None: self.call(i, [o] + a, k)
            elif a or k: raise No('arguments')
            return o
        if type(f) is not Fn: raise No('call')
        n = f.args; env = dict(zip(n, a))
        if len(a) > len(n): raise No('arguments')
        for x, v in k.items():
            if x not in n or x in env: raise No('arguments')
            env[x] = v
        if len(env) < len(n):
            for x, v in zip(n[len(n) - len(f.defaults):], f.defaults): env.setdefault(x, v)
            if len(env) < len(n): raise No('arguments')
        if f.body is None: f.body = self.block(f.node.body, f)
        self.depth += 1
        if self.depth > 40: raise No('functions inside functions')
        try: r = f.body(env)
        finally: self.depth -= 1
        return r[0] if type(r) is tuple else None

    # ---- syntax tree -> closures taking the function's variables
    def block(self, body, fn=None):
        ss = [s for s in (self.st(x, fn) for x in body) if s]
        def run(env):
            for s in ss:
                r = s(env)
                if r is not None: return r
        return run
    def st(self, n, fn):
        E = self.ex
        if isinstance(n, ast.Expr): return None if isinstance(n.value, ast.Constant) else (lambda f: lambda env: (f(env), None)[1])(E(n.value, fn))
        if isinstance(n, (ast.Pass, ast.Import, ast.ImportFrom, ast.Global)):
            if isinstance(n, (ast.Import, ast.ImportFrom)):     # the modules we have; under another name only im
                for a in n.names:
                    if (a.asname or a.name) not in self.base or a.asname and a.asname != a.name.split('.')[-1]: raise No('import ' + a.name)
            if isinstance(n, ast.Global): raise No('global')
            return None
        if isinstance(n, ast.Return):
            v = E(n.value, fn) if n.value is not None else lambda env: None
            return lambda env: (v(env),)
        if isinstance(n, ast.Assign):
            v = E(n.value, fn); ts = [self.target(t, fn) for t in n.targets]
            if len(ts) == 1:
                t = ts[0]
                return lambda env: t(env, v(env))
            def assign(env):
                x = v(env)
                for t in ts: t(env, x)
            return assign
        if isinstance(n, ast.AugAssign):
            if type(n.op) not in BIN or isinstance(n.target, ast.Subscript): raise No('operator')
            op, l, v, t = BIN[type(n.op)], E(n.target, fn), E(n.value, fn), self.target(n.target, fn)
            return lambda env: t(env, op(l(env), v(env)))
        if isinstance(n, ast.If):
            c, a, b, true = E(n.test, fn), self.block(n.body, fn), self.block(n.orelse, fn), self.true
            return lambda env: a(env) if true(c(env)) else b(env)
        if isinstance(n, (ast.While, ast.For)):
            if n.orelse: raise No('else')
            body, true, turn = self.block(n.body, fn), self.true, 1 + weight(n)
            if isinstance(n, ast.While):
                c = E(n.test, fn)
                def loop(env):
                    while true(c(env)):
                        pay(turn); r = body(env)
                        if r is BRK: break
                        if r is not None and r is not CNT: return r
                return loop
            it, t = E(n.iter, fn), self.target(n.target, fn)
            def each(env):
                for x in seq(it(env)):
                    pay(turn); t(env, x); r = body(env)
                    if r is BRK: break
                    if r is not None and r is not CNT: return r
            return each
        if isinstance(n, ast.Break): return lambda env: BRK
        if isinstance(n, ast.Continue): return lambda env: CNT
        raise No(type(n).__name__)
    def target(self, t, fn):
        if isinstance(t, ast.Name):
            n = t.id
            def name(env, v): env[n] = v
            return name
        if isinstance(t, ast.Attribute):
            o, n = self.ex(t.value, fn), t.attr
            if n.startswith('__'): raise No(n)
            def attr(env, v):
                x = o(env)
                if type(x) is not Obj: raise No('attribute')
                if n not in x.d: pay(2)
                x.d[n] = v
            return attr
        if isinstance(t, ast.Subscript):
            o, i = self.ex(t.value, fn), self.ex(t.slice, fn)
            def item(env, v):
                x, k = o(env), i(env)
                if isinstance(x, dict):
                    if len(x) >= MAX_LEN: raise No('dict too long')
                    pay(2)
                    x[key(k)] = v
                elif isinstance(x, list) and type(k) is int: x[k] = v
                else: raise No('item')
            return item
        if isinstance(t, (ast.Tuple, ast.List)):
            ts = [self.target(x, fn) for x in t.elts]
            def many(env, v):
                v = seq(v)
                if len(v) != len(ts): raise No('unpack')
                for a, b in zip(ts, v): a(env, b)
            return many
        raise No('assignment')
    def ex(self, n, fn=None):
        E = lambda x: self.ex(x, fn); true = self.true
        if isinstance(n, ast.Constant):
            v = n.value
            if not plain(v): raise No('constant')
            fine(v)
            return lambda env: v
        if isinstance(n, ast.Name):
            k, g = n.id, self.name
            return lambda env: env[k] if k in env else g(k)
        if isinstance(n, ast.Attribute):
            o, k, at = E(n.value), n.attr, self.attr
            if k.startswith('__') and k != '__init__': raise No(k)
            def attr(env):
                x = o(env)
                if type(x) is Obj and k in x.d: return x.d[k]
                return at(x, k)
            return attr
        if isinstance(n, ast.BinOp):
            if type(n.op) not in BIN: raise No('operator')
            op, a, b = BIN[type(n.op)], E(n.left), E(n.right)
            return lambda env: op(a(env), b(env))
        if isinstance(n, ast.UnaryOp):
            a = E(n.operand)
            if isinstance(n.op, ast.Not): return lambda env: not true(a(env))
            if isinstance(n.op, ast.USub): return lambda env: -num(a(env))
            if isinstance(n.op, ast.UAdd): return lambda env: num(a(env))
            raise No('operator')
        if isinstance(n, ast.BoolOp):
            vs, stop = [E(v) for v in n.values], isinstance(n.op, ast.Or)
            def both(env):
                for v in vs:
                    x = v(env)
                    if true(x) == stop: return x
                return x
            return both
        if isinstance(n, ast.Compare):
            if any(type(o) not in CMP for o in n.ops): raise No('operator')
            a, r = E(n.left), [(CMP[type(o)], E(c)) for o, c in zip(n.ops, n.comparators)]
            def cmp(env):
                x = a(env)
                for op, c in r:
                    y = c(env)
                    if not op(x, y): return False
                    x = y
                return True
            return cmp
        if isinstance(n, ast.IfExp):
            c, a, b = E(n.test), E(n.body), E(n.orelse)
            return lambda env: a(env) if true(c(env)) else b(env)
        if isinstance(n, (ast.List, ast.Tuple)):
            vs, make = [E(v) for v in n.elts], list if isinstance(n, ast.List) else tuple
            cost = 1 + len(vs)
            return lambda env: (pay(cost), make([v(env) for v in vs]))[1]
        if isinstance(n, ast.Dict):
            if None in n.keys: raise No('dict')
            kv = [(E(k), E(v)) for k, v in zip(n.keys, n.values)]; cost = 4 + 2 * len(kv)
            return lambda env: (pay(cost), {key(k(env)): v(env) for k, v in kv})[1]
        if isinstance(n, ast.Subscript):
            o = E(n.value)
            if isinstance(n.slice, ast.Slice):
                p = [E(x) if x is not None else (lambda env: None) for x in (n.slice.lower, n.slice.upper, n.slice.step)]
                def cut(env):
                    v, i = o(env), [f(env) for f in p]
                    if not isinstance(v, (list, tuple)) or any(x is not None and type(x) is not int for x in i): raise No('slice')
                    return made(v[slice(*i)])
                return cut
            i = E(n.slice)
            return lambda env: index(o(env), i(env))
        if isinstance(n, (ast.ListComp, ast.GeneratorExp)):
            if len(n.generators) != 1 or n.generators[0].is_async: raise No('comprehension')
            g = n.generators[0]; it, t, cs, v, turn = E(g.iter), self.target(g.target, fn), [E(c) for c in g.ifs], E(n.elt), 1 + weight(n)
            def comp(env):
                out = []; e = dict(env); pay(4 + len(e))
                for x in seq(it(env)):
                    pay(turn); t(e, x)
                    if all(true(c(e)) for c in cs): out.append(v(e))
                return out
            return comp
        if isinstance(n, ast.Call):
            if isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Call) and isinstance(n.func.value.func, ast.Name) and n.func.value.func.id == 'super':
                if fn is None or fn.cls is None: raise No('super')
                m = n.func.attr; me = ast.Name(fn.args[0], ast.Load()); base = self.find(fn.cls, m, True)
                if base is None:
                    if m != '__init__': raise No('super')
                    return lambda env: None
                f = lambda env: base; av = [me] + n.args
            else: f = E(n.func); av = n.args
            args = [(isinstance(a, ast.Starred), E(a.value if isinstance(a, ast.Starred) else a)) for a in av]; kws = [(k.arg, E(k.value)) for k in n.keywords]; call = self.call
            if any(k is None for k, _ in kws): raise No('**')
            if not kws and not any(s for s, _ in args):
                vs = [v for _, v in args]
                return lambda env: call(f(env), [v(env) for v in vs])
            def full(env):
                a = []
                for star, v in args: a.extend(seq(v(env))) if star else a.append(v(env))
                return call(f(env), a, {k: v(env) for k, v in kws})
            return full
        raise No(type(n).__name__)

# ---- recording
class Rec:
    """pics: (name, soft: see Pic); segs: (first step, points index, points, opacity 0..255, picture, zoom, shade 0..255), sorted by first step; pts: (x, y)
    in game pixels, one a step; a flake seen first before step 'once' is played once, the others come again every 'loop' steps;
    seen: the most at one time; steps: what it cost"""

def record(call, classes, funcs, known, w, h, size, limit=MAX_STEPS):
    """call: the syntax tree of TheirFactory(...); size(picture name) -> (w, h) in game pixels. -> Rec, or No"""
    COST[:] = 0, 0, min(limit, MAX_STEPS), _time.thread_time() + MAX_TIME
    try: return _record(Sim(classes, funcs, known, w, h), call, w, h, size)
    except (ArithmeticError, LookupError, TypeError, ValueError, AttributeError, RecursionError, MemoryError) as e: raise No('%s: %s' % (type(e).__name__, str(e)[:60]))

def _record(sim, call, w, h, size):
    fac = sim.ex(call)({}); create, sub = sim.attr(fac, 'create'), FPS // RATE
    alive, segs, pics, sizes = [], [], [], []; total = 0; once = None; quiet = 0
    def look(d):
        d = d if isinstance(d, Pic) else Pic(d) if isinstance(d, str) else sim.no('picture')
        if (d.src, d.soft) not in pics:
            if len(pics) >= 8: raise No('over 8 pictures')
            pics.append((d.src, d.soft)); sizes.append(size(d.src))
        if not (math.isfinite(d.alpha) and math.isfinite(d.zoom) and 0 < d.zoom < 16): raise No('size')
        return pics.index((d.src, d.soft)), max(0, min(255, round(d.alpha * 255))), round(d.zoom, 3), max(0, min(255, round(d.shade * 255)))
    def step(a, st):
        """a flake's next place -> False: gone. a = [update, open segment or None, last x, last y, last move]"""
        nonlocal total
        u = sim.call(a[0], [st])
        if u is None: return False
        if not isinstance(u, tuple) or len(u) != 4: raise No('update')
        x, y = float(num(u[0])), float(num(u[1]))
        if not (math.isfinite(x) and math.isfinite(y)): raise No('place')
        return x, y, look(u[3])
    def put(a, r, t):
        nonlocal total
        x, y, k = r; pw, ph = sizes[k[0]]; vis = k[1] >= 4 and -pw * k[2] < x < w and -ph * k[2] < y < h
        lx, ly, lm, lk = a[2:6]; mv = None if lx is None else math.hypot(x - lx, y - ly)
        jump = mv is None or k != lk or mv > 3 * (lm or 0) + .06 * w and mv > .12 * w          # put back to an edge, not moved there
        s = a[1]
        if s is not None and jump: s = a[1] = None
        if s is not None: s[1].append((x, y)); total += 1; a[1] = s if vis else None        # (its last point is outside: it slides out)
        elif vis:
            s = a[1] = [t, [(x, y)] if jump else [(lx, ly), (x, y)], k]; s[0] = t if jump else t - 1; segs.append(s); total += len(s[1])
        a[2:6] = [x, y, None if jump else mv, k]
        if total > 4 * MAX_POINTS: raise No('too many')
    t = 0; last = None
    while True:
        st = t / RATE; sim.now = st; keep = []
        for a in alive:
            r = step(a, st)
            if r: put(a, r, t); keep.append(a)
        alive = keep; new = 0
        if last is not None:            # the loop is full: only those still on their way go on, to where they leave
            alive = [a for a in alive if a[1] is not None and a[1][0] < last]
            if not alive or t >= last + 60 * RATE or total > 3 * MAX_POINTS: break
            t += 1; continue
        for i in range(sub if quiet < RATE else 1):         # Ren'Py: once a frame
            s2 = st + (i / FPS if t else 0); sim.now = s2; got = sim.call(create, [None if t == 0 and i == 0 else [(None, a[6]) for a in alive], s2])
            for p in seq(got) if got is not None else ():
                a = [sim.attr(p, 'update'), None, None, None, None, None, p]; r = step(a, s2)
                if r: put(a, r, t); alive.append(a); new += 1
                if len(alive) > MAX_ALIVE: raise No('too many')
        quiet = 0 if new else quiet + 1
        if once is None and (quiet >= RATE or t >= 12 * RATE): once = t; full = total
        t += 1
        if once is not None and t > once and last is None:      # how long a loop fits: 32 s, less when many are seen
            n = t - once
            if n >= 32 * RATE or n >= 6 * RATE and total + (total - full) / n * 2 * RATE > MAX_POINTS or total > 2 * MAX_POINTS: last = t
    r = Rec(); r.thin = False; r.pics, r.once, r.loop, r.segs, r.pts = pics, once, last - once, [], []
    segs = sorted((s for s in segs if s[0] < last and len(s[1]) > 1), key=lambda s: s[0])
    for s in segs:
        r.segs.append((max(0, s[0]), len(r.pts), len(s[1]), s[2][1], s[2][0], s[2][2], s[2][3])); r.pts += s[1]
    if not r.segs: raise No('nothing seen')
    r.seen = seen(r)
    if r.seen > MAX_SEEN:               # more than the player draws: some left out evenly
        k = r.seen * 1.05 / MAX_SEEN; r.segs = [s for i, s in enumerate(r.segs) if int(i / k) != int((i - 1) / k)]; r.thin = True; r.seen = min(MAX_SEEN, seen(r))
    r.steps = COST[0]; return r

def seen(r):
    """the most flakes at one time once it loops"""
    n = [0] * (r.loop + 1); more = 0
    for s, _i, k, *_ in r.segs:
        if s < r.once: continue
        a, m = (s - r.once) % r.loop, k - 1; more += m // r.loop; m %= r.loop; b = a + m
        n[a] += 1; n[min(b, r.loop)] -= 1
        if b > r.loop: n[0] += 1; n[b - r.loop] -= 1
    top = c = 0
    for v in n[:-1]: c += v; top = max(top, c)
    return top + more

def at(r, t):
    """the flakes at step t: (x, y, opacity, picture, zoom), as the player finds them"""
    out = []
    for s, i, n, al, pic, z, _shade in r.segs:
        v = full = t - s
        if s >= r.once: v %= r.loop
        while 0 <= v < n - 1 and v <= full:
            j = int(v) // EVERY * EVERY; e = min(j + EVERY, n - 1); f = (v - j) / (e - j); a, b = r.pts[i + j], r.pts[i + e]
            out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, al, pic, z)); v += r.loop
            if s < r.once: break
    return out

SEG, POINT = struct.Struct('<iiHBBHBx'), struct.Struct('<hh')
def pack(r, sc, ids):
    """for the player (particles.h RecSeg): places in 1/16 screen pixels"""
    segs, pts = [], []; c = lambda v: max(-32767, min(32767, round(v * sc * 16)))
    for s, i, n, al, pic, z, shade in r.segs:
        n = min(n, 65535); segs.append(SEG.pack(s, len(pts), n, al, pic, max(1, min(65535, round(z * 4096))), shade)); pts += [POINT.pack(c(r.pts[i + j][0]), c(r.pts[i + j][1])) for j in [*range(0, n - 1, EVERY), n - 1]]
    end = max(s[0] + s[2] for s in r.segs)
    return struct.pack('<8i', r.once, r.loop, end, RATE, EVERY, len(ids), len(segs), len(pts)) + struct.pack('<%di' % len(ids), *ids) + b''.join(segs) + b''.join(pts)
