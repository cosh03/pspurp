"""initimg.py: image names a game declares from init-time Python (renpy.image(name, displayable) in loops / helper
functions), found WITHOUT running game code: a small evaluator walks the init python blocks' syntax trees with the
values the converter knows (define / default literals, list comprehensions, string formatting, game functions
defined in init python). Displayable constructors (DynamicDisplayable, Composite, Transform, At, ...) are not run:
they become their expression text with the known values filled in, registered as G.images[name] like an `image`
statement, so screens and say statements find them (disp_file decides what the player can draw)."""
import particles as PARTS
import ast, re

cv = None           # convert module (set by the caller)
STEPS = 3_000_000   # evaluation budget for the whole game


class Opaque:
    """a value the evaluator does not know: kept as its expression (a name of a define, a function used as a value)"""
    def __init__(self, node): self.node = node


class Disp:
    """a displayable constructor call with its arguments evaluated as far as known"""
    def __init__(self, node): self.node = node


class Stop(Exception): pass


# symbolic values (DynamicDisplayable functions evaluated for the shape of what they return)
class ListSym:
    def __init__(self, var): self.var = var
class ElemSym:
    def __init__(self, var): self.var = var
class NameSym:
    """prefix + <an element of list variable var> + suffix"""
    def __init__(self, var, prefix='', suffix=''): self.var, self.prefix, self.suffix = var, prefix, suffix
class CompSym:
    def __init__(self, args, kws): self.args, self.kws = args, kws
class Unknown(Exception): pass
class _Ret(Exception):
    def __init__(self, v): self.v = v
class _Brk(Exception): pass
class _Cont(Exception): pass


def to_ast(v):
    if isinstance(v, (Opaque, Disp)): return v.node
    if isinstance(v, (str, int, float, bool)) or v is None: return ast.Constant(v)
    if isinstance(v, list): return ast.List([to_ast(x) for x in v], ast.Load())
    if isinstance(v, tuple): return ast.Tuple([to_ast(x) for x in v], ast.Load())
    if isinstance(v, dict): return ast.Dict([to_ast(k) for k in v], [to_ast(x) for x in v.values()])
    if isinstance(v, set): return ast.Set([to_ast(x) for x in sorted(v, key=str)]) if v else ast.Call(ast.Name('set'), [], [])
    raise Stop('value')


def known(v):
    if isinstance(v, (Opaque, Disp)): return False
    if isinstance(v, (list, tuple, set)): return all(known(x) for x in v)
    if isinstance(v, dict): return all(known(x) for x in v.values())
    return True


SAFE_METHODS = {
    str: {'format', 'join', 'replace', 'lower', 'upper', 'strip', 'lstrip', 'rstrip', 'split', 'rsplit', 'startswith',
          'endswith', 'capitalize', 'title', 'zfill', 'find', 'count', 'isdigit', 'partition', 'rpartition'},
    list: {'append', 'extend', 'insert', 'index', 'count', 'pop', 'remove', 'reverse', 'copy'},
    dict: {'items', 'keys', 'values', 'get', 'copy', 'update', 'setdefault'},
    tuple: {'index', 'count'},
}
BUILTINS = {'range': range, 'len': len, 'str': str, 'int': int, 'float': float, 'bool': bool, 'list': list,
            'tuple': tuple, 'dict': dict, 'enumerate': enumerate, 'zip': zip, 'sorted': sorted, 'reversed': reversed,
            'min': min, 'max': max, 'abs': abs, 'sum': sum, 'any': any, 'all': all, 'round': round, 'set': set}
# displayable constructors: kept as expressions (never evaluated)
DISPLAYABLES = {'DynamicDisplayable', 'Composite', 'LiveComposite', 'Transform', 'At', 'Fixed', 'HBox', 'VBox', 'Image',
                'im.Image', 'Solid', 'Frame', 'ConditionSwitch', 'ShowingSwitch', 'Text', 'Null', 'AlphaMask', 'Crop',
                'im.Crop', 'im.Scale', 'im.FactorScale', 'Flatten', 'Movie', 'LayeredImageProxy', 'Window'}


class Ev:
    def __init__(self, G, sym=False):
        self.G = G; self.steps = 0; self.defcache = {}; self.added = 0; self.sym = sym

    def tick(self):
        self.steps += 1
        if self.steps > STEPS: raise Stop('budget')

    # ---- names
    def lookup(self, name, scopes):
        for sc in reversed(scopes):
            if name in sc: return sc[name]
        if name in self.defcache: return self.defcache[name]
        G = self.G
        if name in G.pyfuncs: return Opaque(ast.Name(name, ast.Load()))
        if name in BUILTINS: return BUILTINS[name]
        v = Opaque(ast.Name(name, ast.Load()))
        src = G.defines.get(name)
        if src is not None:
            self.defcache[name] = v          # (recursion guard)
            try:
                tree = ast.parse(src.strip(), mode='eval').body
                r = self.ev(tree, [{}])
                if known(r): v = r
            except (Stop, SyntaxError, Exception):
                pass
        self.defcache[name] = v
        return v

    # ---- expressions
    def ev(self, n, sc):
        self.tick()
        t = type(n)
        if t is ast.Constant: return n.value
        if t is ast.Name: return self.lookup(n.id, sc)
        if t is ast.List: return [self.ev(x, sc) for x in n.elts]
        if t is ast.Tuple: return tuple(self.ev(x, sc) for x in n.elts)
        if t is ast.Set: return set(self.ev(x, sc) for x in n.elts)
        if t is ast.Dict: return {self.ev(k, sc): self.ev(v, sc) for k, v in zip(n.keys, n.values)}
        if t is ast.JoinedStr:
            out = ''
            for p in n.values:
                if isinstance(p, ast.Constant): out += str(p.value)
                else:
                    v = self.ev(p.value, sc)
                    if not known(v): raise Stop('fstring')
                    spec = self.ev(p.format_spec, sc) if p.format_spec else ''
                    if p.conversion == ord('r'): v = repr(v)
                    elif p.conversion == ord('s'): v = str(v)
                    out += format(v, spec)
            return out
        if t is ast.BinOp:
            a, b = self.ev(n.left, sc), self.ev(n.right, sc)
            if self.sym and isinstance(n.op, ast.Add):
                if isinstance(a, str) and isinstance(b, (ElemSym, NameSym)):
                    return NameSym(b.var, a + getattr(b, 'prefix', ''), getattr(b, 'suffix', ''))
                if isinstance(a, (ElemSym, NameSym)) and isinstance(b, str):
                    return NameSym(a.var, getattr(a, 'prefix', ''), getattr(a, 'suffix', '') + b)
            if not (known(a) and known(b)): raise Stop('binop')
            op = type(n.op)
            if op is ast.Add: return a + b
            if op is ast.Sub: return a - b
            if op is ast.Mult:
                r = a * b
                if isinstance(r, (str, list)) and len(r) > 100000: raise Stop('big')
                return r
            if op is ast.Div: return a / b
            if op is ast.FloorDiv: return a // b
            if op is ast.Mod: return a % b
            if op is ast.Pow and abs(b) < 64: return a ** b
            raise Stop('op')
        if t is ast.UnaryOp:
            v = self.ev(n.operand, sc)
            if not known(v): raise Stop('unary')
            if isinstance(n.op, ast.Not): return not v
            if isinstance(n.op, ast.USub): return -v
            if isinstance(n.op, ast.UAdd): return +v
            raise Stop('unary')
        if t is ast.BoolOp:
            v = None
            for x in n.values:
                v = self.ev(x, sc)
                if not known(v): raise Stop('boolop')
                if isinstance(n.op, ast.And) and not v: return v
                if isinstance(n.op, ast.Or) and v: return v
            return v
        if t is ast.Compare:
            a = self.ev(n.left, sc)
            for op, c in zip(n.ops, n.comparators):
                b = self.ev(c, sc)
                if not (known(a) and known(b)):
                    if self.sym: raise Unknown()
                    raise Stop('compare')
                o = type(op)
                r = {ast.Eq: lambda: a == b, ast.NotEq: lambda: a != b, ast.Lt: lambda: a < b, ast.LtE: lambda: a <= b,
                     ast.Gt: lambda: a > b, ast.GtE: lambda: a >= b, ast.In: lambda: a in b, ast.NotIn: lambda: a not in b,
                     ast.Is: lambda: a is b, ast.IsNot: lambda: a is not b}[o]()
                if not r: return False
                a = b
            return True
        if t is ast.IfExp:
            c = self.ev(n.test, sc)
            if not known(c): raise Stop('ifexp')
            return self.ev(n.body if c else n.orelse, sc)
        if t is ast.Subscript:
            v = self.ev(n.value, sc)
            if isinstance(n.slice, ast.Slice):
                lo = self.ev(n.slice.lower, sc) if n.slice.lower else None
                hi = self.ev(n.slice.upper, sc) if n.slice.upper else None
                st = self.ev(n.slice.step, sc) if n.slice.step else None
                if not known(v): raise Stop('slice')
                return v[lo:hi:st]
            k = self.ev(n.slice, sc)
            if not (known(k) and isinstance(v, (list, tuple, dict, str))): raise Stop('subscript')
            return v[k]
        if t in (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp):
            out = []
            def gen(i, scope):
                if i == len(n.generators):
                    out.append((self.ev(n.key, [*sc, scope]), self.ev(n.value, [*sc, scope])) if t is ast.DictComp
                               else self.ev(n.elt, [*sc, scope]))
                    return
                g = n.generators[i]
                it = self.ev(g.iter, [*sc, scope])
                if not known(it) and not isinstance(it, (list, tuple)): raise Stop('comp iter')
                for x in it:
                    self.tick()
                    s2 = dict(scope); self.bind(g.target, x, s2)
                    if all(self.ev(c, [*sc, s2]) for c in g.ifs): gen(i + 1, s2)
            gen(0, {})
            if t is ast.DictComp: return dict(out)
            if t is ast.SetComp: return set(out)
            return out
        if t is ast.Call: return self.call(n, sc)
        if t is ast.Attribute:
            if self.sym and isinstance(n.value, ast.Name) and n.value.id == 'store': return ListSym(n.attr)
            if ast.unparse(n) == 'config.image_extensions': return ['.jpg', '.jpeg', '.png', '.webp', '.avif', '.svg']
            raise Stop('attribute')
        raise Stop(t.__name__)

    def call(self, n, sc):
        fn = ast.unparse(n.func)
        args = []
        for a in n.args:
            if isinstance(a, ast.Starred):
                v = self.ev(a.value, sc)
                if not isinstance(v, (list, tuple)): raise Stop('star')
                args.extend(v)
            else: args.append(self.ev(a, sc))
        kws = {}
        for k in n.keywords:
            if k.arg is None: raise Stop('**kw')
            kws[k.arg] = self.ev(k.value, sc)
        if fn in ('os.path.basename', 'os.path.dirname', 'os.path.splitext', 'os.path.join'):
            import posixpath
            if not all(isinstance(a, str) for a in args): raise Stop('os.path')
            return getattr(posixpath, fn[8:])(*args)
        if self.sym and fn == 'getattr' and len(n.args) == 2 and ast.unparse(n.args[0]) == 'store' and isinstance(args[1], str):
            return ListSym(args[1])
        if self.sym and fn in ('Composite', 'LiveComposite'): return CompSym(args, kws)
        if fn == 'renpy.list_files':        # the game's files (archives included), like Ren'Py
            return [n for n in cv.VFSI.names() if not n.lower().endswith(('.rpy', '.rpyc', '.rpa', '.rpyb'))]
        if fn in ('renpy.loadable', 'renpy.exists'):
            return bool(args) and isinstance(args[0], str) and cv.VFSI.find(args[0], ('', 'images/')) is not None
        if fn == 'renpy.image':
            if len(args) == 2 and isinstance(args[0], (str, tuple)):
                name = tuple(args[0].split()) if isinstance(args[0], str) else tuple(args[0])
                if name not in self.G.images:
                    self.G.images[name] = ast.unparse(to_ast(args[1])); self.added += 1
            return None
        if fn in DISPLAYABLES or (isinstance(n.func, ast.Name) and n.func.id in self.G.pyclasses):
            # a displayable / game object: kept as its constructor call with the known values filled in
            return Disp(ast.Call(n.func, [to_ast(a) for a in args], [ast.keyword(k, to_ast(v)) for k, v in kws.items()]))
        if isinstance(n.func, ast.Attribute):
            obj = self.ev(n.func.value, sc) if not fn.startswith(('renpy.', 'store.', 'persistent.', 'config.')) else Opaque(n.func.value)
            m = n.func.attr
            for typ, names in SAFE_METHODS.items():
                if isinstance(obj, typ) and m in names:
                    if not all(known(a) for a in args) and m not in ('append', 'insert', 'extend'): raise Stop('method args')
                    r = getattr(obj, m)(*args, **kws)
                    if m in ('items', 'keys', 'values'): r = list(r)
                    return r
            raise Stop('method ' + fn)
        if isinstance(n.func, ast.Name):
            f = self.lookup(n.func.id, sc)
            if f in BUILTINS.values() and n.func.id in BUILTINS:
                if not all(known(a) for a in args): raise Stop('builtin args')
                r = f(*args, **kws)
                return list(r) if n.func.id in ('range', 'enumerate', 'zip', 'reversed') else r
            fd = self.G.pyfuncs.get(n.func.id)
            if fd is not None and isinstance(f, Opaque): return self.run_func(fd, args, kws, sc)
        raise Stop('call ' + fn)

    def run_func(self, fd, args, kws, sc):
        a = fd.args
        if a.vararg or a.kwarg or a.kwonlyargs: raise Stop('func signature')
        names = [x.arg for x in a.args]
        if len(args) > len(names): raise Stop('args')
        loc = dict(zip(names, args))
        loc.update(kws)
        defs = a.defaults
        for nm, d in zip(names[len(names) - len(defs):], defs):
            if nm not in loc: loc[nm] = self.ev(d, sc[:1])
        if any(nm not in loc for nm in names): raise Stop('missing arg')
        try: self.block(fd.body, [sc[0], loc])
        except _Ret as r: return r.v
        return None

    def bind(self, target, v, scope):
        if isinstance(target, ast.Name): scope[target.id] = v; return
        if isinstance(target, (ast.Tuple, ast.List)):
            if not isinstance(v, (list, tuple)) or len(v) != len(target.elts): raise Stop('unpack')
            for t, x in zip(target.elts, v): self.bind(t, x, scope)
            return
        raise Stop('target')

    # ---- statements
    def block(self, body, sc):
        for st in body: self.stmt(st, sc)

    def stmt(self, st, sc):
        self.tick()
        t = type(st)
        if t is ast.Expr:
            if isinstance(st.value, ast.Constant): return
            self.ev(st.value, sc); return
        if t is ast.Assign:
            v = self.ev(st.value, sc)
            for tg in st.targets:
                if isinstance(tg, ast.Subscript):
                    obj, k = self.ev(tg.value, sc), self.ev(tg.slice, sc)
                    if isinstance(obj, (list, dict)) and known(k): obj[k] = v; continue
                    raise Stop('subscript assign')
                self.bind(tg, v, sc[-1])
            return
        if t is ast.AugAssign:
            if not isinstance(st.target, ast.Name): raise Stop('augassign')
            cur = self.lookup(st.target.id, sc)
            v = self.ev(ast.BinOp(ast.Constant(None), st.op, st.value), sc) if False else None
            b = self.ev(st.value, sc)
            if not (known(cur) and known(b)): raise Stop('augassign')
            op = type(st.op)
            if op is ast.Add:
                if isinstance(cur, list): cur.extend(b); v = cur
                else: v = cur + b
            elif op is ast.Sub: v = cur - b
            elif op is ast.Mult: v = cur * b
            else: raise Stop('augop')
            sc[-1][st.target.id] = v; return
        if t is ast.For and self.sym:
            it = self.ev(st.iter, sc)
            if isinstance(it, ListSym):          # once, for "each element"
                self.bind(st.target, ElemSym(it.var), sc[-1])
                try: self.block(st.body, sc)
                except (_Brk, _Cont): pass
                return
        if t is ast.For:
            it = self.ev(st.iter, sc)
            if isinstance(it, dict): it = list(it)
            if not isinstance(it, (list, tuple, str, range, set)): raise Stop('for iter')
            for x in list(it):
                self.bind(st.target, x, sc[-1])
                try: self.block(st.body, sc)
                except _Brk: break
                except _Cont: continue
            else:
                self.block(st.orelse, sc)
            return
        if t is ast.While:
            while True:
                c = self.ev(st.test, sc)
                if not known(c): raise Stop('while')
                if not c: break
                try: self.block(st.body, sc)
                except _Brk: break
                except _Cont: continue
            return
        if t is ast.If and self.sym:
            try: c = self.ev(st.test, sc)
            except Unknown: c = False                 # (symbolic: the plain branch)
            if isinstance(c, ListSym): c = True
            if not known(c): c = False
            self.block(st.body if c else st.orelse, sc); return
        if t is ast.If:
            c = self.ev(st.test, sc)
            if not known(c): raise Stop('if')
            self.block(st.body if c else st.orelse, sc); return
        if t is ast.Return: raise _Ret(self.ev(st.value, sc) if st.value else None)
        if t is ast.Break: raise _Brk()
        if t is ast.Continue: raise _Cont()
        if t in (ast.Pass, ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal): return
        if t in (ast.FunctionDef, ast.ClassDef): return       # (collected by pycompile.collect_block)
        raise Stop(t.__name__)


def run(G, blocks):
    """blocks: [(priority, Line)] of init python blocks; registers renpy.image names in G.images"""
    PY = cv.PY
    ev = Ev(G)
    order = sorted(range(len(blocks)), key=lambda i: (blocks[i][0], i))
    calls = 0
    for i in order:
        ln = blocks[i][1]
        tree = PY.parse(PY.block_source(ln.kids))
        if tree is None: continue
        if 'renpy.image' not in ast.unparse(tree) and not any(
                isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and isinstance(s.value.func, ast.Name)
                and s.value.func.id in G.pyfuncs and 'renpy.image' in ast.unparse(G.pyfuncs[s.value.func.id])
                for s in tree.body):
            continue
        glob = {}
        for st in tree.body:
            if isinstance(st, (ast.FunctionDef, ast.ClassDef)): continue
            # only statements that (may) declare images: renpy.image calls, loops and calls of game functions
            src = ast.unparse(st)
            uses = 'renpy.image' in src or any(f in src and 'renpy.image' in ast.unparse(G.pyfuncs[f])
                                               for f in re.findall(r'\b(\w+)\s*\(', src) if f in G.pyfuncs)
            if not uses: continue
            calls += 1
            try: ev.stmt(st, [glob])
            except Stop as e: cv.unsup('init python image declarations (evaluation stopped: %s)' % e, src[:80])
            except (_Ret, _Brk, _Cont): pass
            except Exception as e: cv.unsup('init python image declarations (error %s)' % type(e).__name__, src[:80])
    return ev.added


# ================================================================================================ image recipes
# Displayables the player draws from parts: recoloured pictures (a gradient-map colorize shader evaluated on the
# PSP per palette entry: 8-bit indexed texture + CLUT), zoomed pictures (baked), groups (Composite / Fixed /
# layeredimage: children at offsets, each child may be a run-time switch).
# file src for a picture: a vfs name (str) or ('img', vfs name, recolour spec or -1, zoom)

def colorizer(fname):
    """a DynamicDisplayable function of the gradient-map colorize plugin (feniks better_colorize: RGBColorize
    colour splits interpolated by a 0..100 variable): True for its signature"""
    fd = cv.G.pyfuncs.get(fname)
    if fd is None or 'RGBColorize' not in cv.G.pyclasses: return False
    names = [a.arg for a in fd.args.args]
    return names[:2] == ['st', 'at'] and {'img', 'var_name', 'color_splits'} <= set(names) and 'RGBColorize' in ast.unparse(fd)


def _colors(v):
    out = []
    for c in v:
        if isinstance(c, ast.Constant) and isinstance(c.value, str): out.append(cv.hexcolor(c.value))
        elif isinstance(c, (ast.Tuple, ast.List)):
            t = [x.value for x in c.elts]
            if all(isinstance(x, float) and x <= 1 for x in t): t = [round(x * 255) for x in t]
            t = (t + [255])[:4]; out.append(t[0] | t[1] << 8 | t[2] << 16 | t[3] << 24)
        else: raise Stop('colour')
    return out


def _split(call, maxc):
    """RGBColorize(gray, gray_thresh, red, red_thresh, green, green_thresh, blue, blue_thresh, ...) -> 4 channels
    (red, green, blue, gray) of maxc colours + thresholds, as its convert_input() leaves them; blend flag"""
    names = ['gray', 'gray_thresh', 'red', 'red_thresh', 'green', 'green_thresh', 'blue', 'blue_thresh', 'rgb', 'blend', 'mesh', 'name', 'num_shades']
    kw = dict(zip(names, call.args)); kw.update({k.arg: k.value for k in call.keywords})
    def lst(k):
        n = kw.get(k)
        if n is None or (isinstance(n, ast.Constant) and n.value is None): return []
        if not isinstance(n, (ast.List, ast.Tuple)): raise Stop('splits')
        return list(n.elts)
    gray = _colors(lst('gray'))
    if not gray: raise Stop('gray')
    ns = kw.get('num_shades'); ns = ns.value if isinstance(ns, ast.Constant) and ns.value else len(gray)
    def thr(t):
        t = [x.value for x in t]
        if any(x > 1.0 for x in t): t = [x / 255.0 for x in t]
        if not t:
            div = float(max(1, ns - 1)); t = [1.0 / div * i for i in range(ns)]; t.reverse()
        return (t + [0.0] * maxc)[:maxc]
    def col(c): return (c + [c[-1]] * maxc)[:maxc]
    gt = [x for x in lst('gray_thresh')]
    ch = []
    for k in ('red', 'green', 'blue'):
        c = _colors(lst(k)) or gray; t = lst(k + '_thresh') or gt
        ch.append((col(c), thr(t)))
    ch.append((col(gray), thr(gt)))
    b = kw.get('blend'); blend = not (isinstance(b, ast.Constant) and b.value is False)
    return ch, blend


def rc_spec(var, splits):
    """recolour spec id: (variable, list of colour splits)"""
    G = cv.G
    key = (var, ast.unparse(splits))
    idx = G.__dict__.setdefault('rc_idx', {})
    if key in idx: return idx[key]
    n = splits
    if isinstance(n, ast.Name):
        src = G.defines.get(n.id)
        if src is None: raise Stop('splits ' + n.id)
        n = ast.parse(src.strip(), mode='eval').body
    if not isinstance(n, (ast.List, ast.Tuple)) or len(n.elts) < 2: raise Stop('splits')
    try: maxc = int(G.defines.get('MAX_COLORIZE_COLORS', '7').split()[-1])
    except ValueError: maxc = 7
    rows = []
    for c in n.elts:
        if not (isinstance(c, ast.Call) and ast.unparse(c.func) == 'RGBColorize'): raise Stop('split')
        rows.append(_split(c, maxc))
    specs = G.__dict__.setdefault('rc_specs', [])
    idx[key] = len(specs); specs.append((cv.var_id(var), maxc, rows))
    return idx[key]


def null_file(): return ('solid', 0)


def _fid_src(fid):
    f = cv.G.files[fid]; return f['kind'], f['src']


def colour_val(e):
    """a colour argument: "#rgb" literal or a define'd name -> '#..' string, else None"""
    if isinstance(e, ast.Constant) and isinstance(e.value, str): v = e.value
    else:
        try: v = cv.SCR.sval(ast.unparse(e))
        except Exception: return None
    return v if isinstance(v, str) and v.startswith('#') else None

def bake_ops(kw):
    """Transform(..., matrixcolor=ColorizeMatrix(a, b), rotate=k*90) -> picture ops baked into the texture
    (('cm', '#black', '#white'), ('rot', quarter turns)); None = not bakeable"""
    ops = []
    m = kw.get('matrixcolor')
    if m is not None:
        if not (isinstance(m, ast.Call) and ast.unparse(m.func) == 'ColorizeMatrix' and len(m.args) == 2): return None
        a, b = colour_val(m.args[0]), colour_val(m.args[1])
        if a is None or b is None: return None
        ops.append(('cm', a, b))
    r = kw.get('rotate')
    if r is not None:
        v = r.value if isinstance(r, ast.Constant) else -r.operand.value if isinstance(r, ast.UnaryOp) and isinstance(r.op, ast.USub) and isinstance(r.operand, ast.Constant) else None
        if not isinstance(v, (int, float)) or v % 90: return None
        if int(v) % 360: ops.append(('rot', int(v) // 90 % 4))
    return tuple(ops)

def ops_file(f, ops):
    """a plain picture file tuple with baked ops (colourize / quarter turns); None when f is not a plain picture"""
    if f is None or not ops: return f
    kind, src = f
    if kind == 'solid' and all(o[0] == 'cm' for o in ops):
        c = src; r, g, b = c & 255, c >> 8 & 255, c >> 16 & 255
        for o in ops:
            lo, hi = cv.hexcolor(o[1]), cv.hexcolor(o[2])
            r, g, b = [(lo >> s_ & 255) + v * ((hi >> s_ & 255) - (lo >> s_ & 255)) // 255 for v, s_ in ((r, 0), (g, 8), (b, 16))]
        return ('solid', r | g << 8 | b << 16 | (c & 0xff000000))
    if kind != 'file': return None
    if isinstance(src, str): return ('file', ('img', src, -1, 1.0, ops))
    if isinstance(src, tuple) and src[0] == 'img' and src[2] < 0: return ('file', src[:4] + (tuple(src[4]) + ops if len(src) > 4 else ops,))
    return None

SIZE_KW = {'xsize', 'ysize', 'xysize', 'size'}

# ---- image manipulators (Ren'Py's im.*, the only way to build a picture from others before 7.x)
def im_num(e):
    try: v = ast.literal_eval(e)
    except (ValueError, SyntaxError): return None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e6 else None

def im_mul(a, b):               # im.matrix.__mul__: a is applied first, then b
    a, b = (tuple(m) + (0, 0, 0, 0, 1) if len(m) == 20 else m for m in (a, b))
    return tuple(sum(a[x + i * 5] * b[i + y * 5] for i in range(5)) for y in range(5) for x in range(5))[:20]

def im_matrix(e):
    """im.matrix.brightness(0.1) * im.matrix.opacity(.5), im.matrix(20 numbers) ... -> its 4 x 5 numbers (rows of
    r, g, b, a, offset; colours 0..1), None when not decidable"""
    import math
    if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Mult):
        a, b = im_matrix(e.left), im_matrix(e.right)
        return im_mul(a, b) if a and b else None
    if not isinstance(e, ast.Call): return None
    fn = ast.unparse(e.func)
    if not fn.startswith('im.matrix'): return None
    names = {'saturation': ('level', 'desat'), 'tint': ('r', 'g', 'b'), 'brightness': ('b',), 'opacity': ('o',), 'contrast': ('c',),
             'hue': ('h',), 'colorize': ('black_color', 'white_color')}
    k = fn[len('im.matrix'):].lstrip('.')
    a = dict(zip(names.get(k, ()), e.args)); a.update({x.arg: x.value for x in e.keywords if x.arg})
    if k == '':
        try: v = [float(x) for x in (ast.literal_eval(e.args[0]) if len(e.args) == 1 else [ast.literal_eval(x) for x in e.args])]
        except (ValueError, TypeError, SyntaxError, IndexError): return None
        return tuple(v[:20]) if len(v) in (20, 25) else None
    def diag(r, g, b, al=1.0, o=(0, 0, 0)): return (r, 0, 0, 0, o[0], 0, g, 0, 0, o[1], 0, 0, b, 0, o[2], 0, 0, 0, al, 0)
    if k == 'identity': return diag(1, 1, 1)
    if k == 'invert': return diag(-1, -1, -1, 1, (1, 1, 1))
    if k == 'colorize':
        c = [colour_val(a.get(n)) for n in names[k]]
        if None in c: return None
        lo, hi = ([cv.hexcolor(x) >> (8 * i) & 255 for i in range(3)] for x in c)
        return diag(*((h - l) / 255 for l, h in zip(lo, hi)), 1.0, [l / 255 for l in lo])
    if k in ('saturation', 'desaturate'):
        lv = 0.0 if k == 'desaturate' else im_num(a.get('level'))
        try: d = ast.literal_eval(a['desat']) if 'desat' in a else (0.2126, 0.7152, 0.0722)
        except (ValueError, SyntaxError): return None
        if lv is None: return None
        return tuple(y for i in range(3) for y in [d[j] + ((1.0 if i == j else 0.0) - d[j]) * lv for j in range(3)] + [0, 0]) + (0, 0, 0, 1, 0)
    if k not in names: return None
    v = [im_num(a.get(n)) for n in names[k]]
    if None in v: return None
    if k == 'tint': return diag(*v)
    if k == 'brightness': return diag(1, 1, 1, 1, v * 3)
    if k == 'opacity': return diag(1, 1, 1, v[0])
    if k == 'contrast': return diag(v[0], v[0], v[0], 1, [0.5 - 0.5 * v[0]] * 3)
    h = math.radians(v[0]); c, s = math.cos(h), math.sin(h); R, G_, B = 0.213, 0.715, 0.072         # hue
    return (R + c * (1 - R) - s * R, G_ - c * G_ - s * G_, B - c * B + s * (1 - B), 0, 0,
            R - c * R + s * 0.143, G_ + c * (1 - G_) + s * 0.140, B - c * B - s * 0.283, 0, 0,
            R - c * R - s * (1 - R), G_ - c * G_ + s * G_, B + c * (1 - B) + s * B, 0, 0, 0, 0, 0, 1, 0)

def im_ops(f, op):
    """a picture (or each picture of a group / switch) with one more baked op; None when it can't be"""
    if f is None: return None
    kind, src = f
    if kind == 'file':
        if isinstance(src, str): src = ('img', src, -1, 1.0)
        if not (isinstance(src, tuple) and src[0] == 'img'): return None
        if op[0] == 'crop':
            zx, zy = src[3] if isinstance(src[3], tuple) else (src[3], src[3])
            if min(zx, zy) <= 0 or src[2] >= 0 or any(o[0] == 'rot' for o in (src[4] if len(src) > 4 else ())): return None      # (mirrored / turned after the crop)
            op = ('crop', op[1] / zx, op[2] / zy, op[3] / zx, op[4] / zy)
        return ('file', src[:4] + ((src[4] if len(src) > 4 else ()) + (op,),))
    if kind not in ('group', 'cswitch'): return None
    memo = cv.G.__dict__.setdefault('im_memo', {})
    def part(fid, op=op):           # (a picture used many times: once)
        if (fid, op) not in memo:
            k = _fid_src(fid)
            if op[0] == 'crop': count_part()        # (each place in the group = another cut)
            r = k if k == null_file() else im_ops(k, op)
            if r is None: raise ValueError
            memo[fid, op] = cv.file_id(*r)
        return memo[fid, op]
    try:
        if kind == 'cswitch': return _cswitch_rows([(e, part(fid)) for e, fid in cv.G.cswitches[src]])
        w, h, kids = cv.G.groups[src]
        if op[0] == 'crop':                 # every layer cut to the same box, which becomes the group's
            _c, cx, cy, cw, ch = op
            return group(cw, ch, [(0.0, 0.0, part(fid, ('crop', cx - x, cy - y, cw, ch))) for x, y, fid in kids])
        return group(w, h, [(x, y, part(fid)) for x, y, fid in kids])
    except ValueError: return None

def alpha_mask(child, mask, chan, invert, depth):
    """AlphaMask(child, mask): child with its alpha multiplied by the mask's alpha (im.AlphaMask: its red), both at the
    top left, as big as child. A child that draws nothing here (snow, own displayables) gives nothing: the mask picture
    itself is never shown"""
    what = 'AlphaMask(%s, %s)' % (ast.unparse(child), ast.unparse(mask))
    f = cv.disp_file(ast.unparse(child), depth + 1)
    if f is None or f == null_file(): return null_file()
    m = cv.disp_file(ast.unparse(mask), depth + 1)
    if m and m[0] == 'solid' and chan == 'A' and m[1] >> 24 in (0, 255):
        return f if (m[1] >> 24 == 255) != invert else null_file()
    s = ('img', m[1], -1, 1.0) if m and m[0] == 'file' and isinstance(m[1], str) else m[1] if m and m[0] == 'file' else None
    if s and s[0] == 'img' and len(s) == 4 and s[2] < 0:
        q = s[3] if isinstance(s[3], tuple) else (s[3], s[3])
        r = mask_file(f, (s[1], float(q[0]), float(q[1]), 0.0, 0.0, chan, invert)) if min(q) > 0 else None
        if r and fits(r): return r
    cv.unsup('AlphaMask: drawn without its mask', what); return f

def mask_file(f, m):
    """f with mask m = (file, x zoom, y zoom, x, y in f's drawn pixels, channel, inverted); None = not possible"""
    kind, src = f; name, kx, ky, x, y, chan, inv = m
    if kind == 'file':
        if isinstance(src, str): src = ('img', src, -1, 1.0)
        if src[0] != 'img' or src[2] >= 0: return None
        ops = src[4] if len(src) > 4 else (); q = src[3] if isinstance(src[3], tuple) else (src[3], src[3])
        if min(q) <= 0 or any(o[0] == 'rot' for o in ops): return None         # (mirrored / turned after the mask)
        return ('file', src[:4] + (tuple(ops) + (('mask', name, kx / q[0], ky / q[1], x / q[0], y / q[1], chan, inv),),))
    if kind == 'solid':                 # a colour in the mask's shape, in a box as big as the screen
        if chan != 'A' or x or y: return None
        r, g, b, a = ((src >> s & 255) / 255 for s in (0, 8, 16, 24))
        pic = ('file', ('img', name, -1, (kx, ky) if kx != ky else kx, (('m', 0, 0, 0, 0, r, 0, 0, 0, 0, g, 0, 0, 0, 0, b, 0, 0, 0, -a if inv else a, a if inv else 0),)))
        size = pic_size(('file', ('img', name, -1, kx)))
        if kx == ky and size == (cv.G.screen_w, cv.G.screen_h): return pic
        return None if inv else group(cv.G.screen_w, cv.G.screen_h, [(0.0, 0.0, cv.file_id(*pic))])
    if kind == 'flakes': PARTS.cv = cv; return PARTS.masked(src, m)
    try:
        if kind == 'cswitch': return _cswitch_rows([(e, _masked(fid, m)) for e, fid in cv.G.cswitches[src]])
        if kind == 'group':
            w, h, kids = cv.G.groups[src]
            return group(w, h, [(kx_, ky_, _masked(fid, m[:3] + (x - kx_, y - ky_) + m[5:])) for kx_, ky_, fid in kids])
    except ValueError: return None
    return None

def _masked(fid, m):                # (a picture used many times at the same place: once)
    memo = cv.G.__dict__.setdefault('im_memo', {})
    if ('mask', fid, m) not in memo:
        count_part()
        f = _fid_src(fid); r = f if f == null_file() else mask_file(f, m)
        if r is None: raise ValueError
        memo['mask', fid, m] = cv.file_id(*r)
    return memo['mask', fid, m]

PARTICLES = re.compile(r'(?:renpy\.(?:display\.particle|exports)\.)?(?:Particles|SnowBlossom)$')
def is_particles(fname):
    """fname(...) makes moving particles (snow, rain, petals): SnowBlossom / Particles, or a function of the game that
    returns one of them"""
    todo, seen = [fname], {fname}               # (each function once: they may call each other in circles)
    while todo:
        n = todo.pop()
        if PARTICLES.match(n): return True
        fd = cv.G.pyfuncs.get(n)
        for x in ast.walk(fd) if fd is not None else ():
            if isinstance(x, ast.Return) and isinstance(x.value, ast.Call) and isinstance(x.value.func, (ast.Name, ast.Attribute)):
                f = ast.unparse(x.value.func)
                if f not in seen: seen.add(f); todo.append(f)
    return False

def im_flip(f, fx, fy):
    z = (-1.0 if fx else 1.0, -1.0 if fy else 1.0)
    if f and f[0] == 'file' and (isinstance(f[1], str) or f[1][0] == 'img'):
        s = ('img', f[1], -1, 1.0) if isinstance(f[1], str) else f[1]
        q = s[3] if isinstance(s[3], tuple) else (s[3], s[3])
        return ('file', s[:3] + ((q[0] * z[0], q[1] * z[1]),) + tuple(s[4:]))
    if f and f[0] == 'group':
        w, h, kids = cv.G.groups[f[1]]; out = []; memo = cv.G.__dict__.setdefault('im_memo', {})
        if not isinstance(w, (int, float)) or not isinstance(h, (int, float)): return None
        for x, y, fid in kids:
            k = _fid_src(fid); s = pic_size(k)
            if not s: return None
            if (fid, fx, fy) not in memo: memo[fid, fx, fy] = cv.file_id(*im_flip(k, fx, fy))
            out.append((w - x - s[0] if fx else x, h - y - s[1] if fy else y, memo[fid, fx, fy]))
        return group(w, h, out)
    return None

IM_ARGS = {'AlphaMask': ('base', 'mask'), 'FactorScale': ('im', 'width', 'height'), 'Scale': ('im', 'width', 'height'), 'Flip': ('im', 'horizontal', 'vertical'),
           'MatrixColor': ('im', 'matrix'), 'Grayscale': ('im', 'desat'), 'Sepia': ('im', 'tint', 'desat'), 'Alpha': ('image', 'alpha'),
           'Crop': ('im', 'x', 'y', 'w', 'h'), 'Blur': ('im', 'xrad', 'yrad')}
def im_call(call, name, depth):
    """im.<name>(...) -> file tuple; False = not handled"""
    if name in ('Composite', 'LiveComposite'):
        return disp_extra(ast.Call(ast.Name('Composite'), call.args, call.keywords), depth)
    if name not in IM_ARGS: return False
    a = dict(zip(IM_ARGS[name], call.args)); a.update({k.arg: k.value for k in call.keywords if k.arg})
    child = a.get(IM_ARGS[name][0])
    if child is None: return False
    sub = lambda: cv.disp_file(ast.unparse(child), depth + 1)
    if name == 'AlphaMask': return alpha_mask(child, a['mask'], 'R', False, depth) if 'mask' in a else False
    if name == 'Scale':
        if 'width' not in a or 'height' not in a: return False
        return fit_file(child, {'xysize': ast.Tuple([a['width'], a['height']], ast.Load())}, depth)
    if name == 'FactorScale':
        w = im_num(a.get('width')); h = im_num(a['height']) if a.get('height') is not None else w
        if not w or not h or w < 0 or h < 0: return False
        f = sub()
        if w == h: return zoom_file(f, w) or False
        if f and f[0] == 'file' and isinstance(f[1], str): return ('file', ('img', f[1], -1, (w, h)))
        return False
    if name == 'Flip':
        flags = [isinstance(a.get(k), ast.Constant) and bool(a[k].value) for k in ('horizontal', 'vertical')]
        return im_flip(sub(), *flags) or False
    if name == 'Crop':
        try: r = ast.literal_eval(a['x']) if 'y' not in a else [ast.literal_eval(a[k]) for k in 'xywh']
        except (ValueError, SyntaxError, KeyError): return False
        if not (isinstance(r, (tuple, list)) and len(r) == 4 and all(isinstance(v, (int, float)) for v in r) and r[2] > 0 and r[3] > 0): return False
        return im_ops(sub(), ('crop',) + tuple(float(v) for v in r)) or False
    if name == 'Blur':
        cv.unsup('displayable im.Blur (drawn sharp)', ast.unparse(call)); return sub() or False
    if name == 'Alpha':
        v = im_num(a.get('alpha')); m = None if v is None else (1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, v, 0)
    elif name == 'MatrixColor': m = im_matrix(a.get('matrix'))
    else:
        d = a.get('desat'); m = im_matrix(ast.Call(ast.parse('im.matrix.saturation', mode='eval').body, [ast.Constant(0.0)] + ([d] if d is not None else []), []))
        if m and name == 'Sepia':
            try: t = ast.literal_eval(a['tint']) if 'tint' in a else (1.0, .94, .76)
            except (ValueError, SyntaxError): return False
            m = im_mul(m, (t[0], 0, 0, 0, 0, 0, t[1], 0, 0, 0, 0, 0, t[2], 0, 0, 0, 0, 0, 1, 0))
    if m is None: return False
    return im_ops(sub(), ('m',) + tuple(round(float(x), 5) for x in m)) or False
_PIC_SIZE = {}
def pic_size(f):
    """(w, h) a plain picture file tuple is drawn at (game pixels, before the screen scale), else None"""
    if not f or f[0] != 'file': return None
    src = f[1]; q = 1.0
    if isinstance(src, tuple) and src[0] == 'img' and isinstance(src[1], str) and isinstance(src[3], (int, float)) and src[2] == -1 \
            and len(src) == 4: src, q = src[1], float(src[3])
    if not isinstance(src, str): return None
    if src not in _PIC_SIZE:
        try:
            import io
            from PIL import Image
            data = cv.VFSI.read(src)
            try: _PIC_SIZE[src] = Image.open(io.BytesIO(data)).size       # the header only (a full decode: ~1000x slower)
            except Exception: _PIC_SIZE[src] = cv.open_picture(data, src).size   # (PIL refuses it: the tolerant loader)
        except Exception: _PIC_SIZE[src] = None
    s = _PIC_SIZE[src]
    return (s[0] * q, s[1] * q) if s else None

def fit_file(child, kw, depth):
    """Transform(img, xsize= / ysize= / xysize=, fit=, zoom=) -> the picture zoomed to that box (Ren'Py fit: contain,
    scale-down, cover, scale-up keep the aspect ratio; fill / None stretch to both sizes). False when not decidable
    (unknown values, a one-sided fill, a picture of unknown size)."""
    log, ex = cv.LOG.copy(), dict(cv.EXAMPLES)
    try: r = _fit_file(child, kw, depth)
    except (ValueError, ZeroDivisionError): r = False
    if not r:           # undecided: the caller converts it its own way (and reports what it drops), so no double count
        cv.LOG.clear(); cv.LOG.update(log); cv.EXAMPLES.clear(); cv.EXAMPLES.update(ex)
    return r

def _fit_file(child, kw, depth):
    def num(e):
        v = e.value if isinstance(e, ast.Constant) else None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0: raise ValueError
        return v
    w = h = None
    for k_ in ('xysize', 'size'):
        if k_ in kw:
            e = kw[k_]
            if not (isinstance(e, (ast.Tuple, ast.List)) and len(e.elts) == 2): return False
            w, h = (None if isinstance(x, ast.Constant) and x.value is None else num(x) for x in e.elts)
    if 'xsize' in kw: w = num(kw['xsize'])
    if 'ysize' in kw: h = num(kw['ysize'])
    fe = kw.get('fit'); fit = fe.value if isinstance(fe, ast.Constant) else (None if fe is None else False)
    if fit is False or fit not in (None, 'fill', 'contain', 'cover', 'scale-down', 'scale-up'): return False
    ze = kw.get('zoom'); z = 1.0 if ze is None else float(num(ze))
    f = cv.disp_file(ast.unparse(child), depth + 1)
    sz = pic_size(f)
    if not sz or not sz[0] or not sz[1]: return False
    W, H = cv.G.screen_w, cv.G.screen_h            # a float size = a fraction of the area (the screen here)
    if isinstance(w, float) and w <= 1.0: w *= W
    if isinstance(h, float) and h <= 1.0: h *= H
    kx = w / sz[0] if w else None; ky = h / sz[1] if h else None
    if fit in (None, 'fill'):
        if kx is None or ky is None: return False
        if abs(kx - ky) > 1e-6:
            src, q = (f[1], 1.0) if isinstance(f[1], str) else (f[1][1], float(f[1][3]))     # (pic_size: plain or scalar img)
            return ('file', ('img', src, -1, (kx * q * z, ky * q * z)))
        k = kx
    else:
        ks = [k_ for k_ in (kx, ky) if k_ is not None]
        k = min(ks) if fit in ('contain', 'scale-down') else max(ks)
        if fit == 'scale-down': k = min(k, 1.0)
        if fit == 'scale-up': k = max(k, 1.0)
    return zoom_file(f, k * z) or False

def zoom_layer(f, z):
    """a layeredimage layer drawn at zoom z: zoom_file, plus image ATL blocks (a copy whose first line sets the
    zoom; atl_compute bakes static zoom in). Only for layers: screens keep an `at` zoom as an ATL part"""
    if f is not None and f[0] == 'atlimg' and abs(z - 1) > 1e-6:
        kids = cv.G.atlimg[f[1]]; z0 = 1.0
        for k in kids:
            t = cv.lex(k.text)
            if not k.kids and t and t[0][0] != 's' and t[0][1] not in ('linear', 'ease', 'easein', 'easeout', 'pause'):
                m = re.search(r'\bzoom\s+([\d.]+)', k.text)
                if m: z0 = float(m.group(1)); break
        cv.G.atlimg.append([cv.Line(0, 'zoom %r' % (z0 * z), 0, 'layer zoom')] + list(kids))
        return ('atlimg', len(cv.G.atlimg) - 1)
    return zoom_file(f, z)


def zoom_file(f, z):
    """a file tuple drawn at zoom z"""
    if f is None or abs(z - 1) < 1e-6: return f
    kind, src = f
    if kind == 'file':
        if isinstance(src, str): return ('file', ('img', src, -1, z))
        if isinstance(src, tuple) and src[0] == 'img':
            q = src[3]; return ('file', ('img', src[1], src[2], (q[0] * z, q[1] * z) if isinstance(q, tuple) else q * z) + tuple(src[4:]))
        return None
    if kind == 'solid': return f
    if kind == 'cswitch':
        rows = [(e, cv.file_id(*(zoom_file(_fid_src(fid), z) or null_file()))) for e, fid in cv.G.cswitches[src]]
        return _cswitch_rows(rows)
    if kind == 'group':
        w, h, kids = cv.G.groups[src]
        return group(w if w in (None, 'kid') else w * z, h if h in (None, 'kid') else h * z,
                     [(x * z, y * z, cv.file_id(*(zoom_file(_fid_src(fid), z) or null_file()))) for x, y, fid in kids])
    return None


def _cswitch_rows(rows):
    sw = cv.G.__dict__.setdefault('cswitches', []); idx = cv.G.__dict__.setdefault('cswitch_idx', {})
    key = tuple(rows)
    if key not in idx: idx[key] = len(sw); sw.append(list(rows))
    return ('cswitch', idx[key])


def cond_switch(pairs, depth):
    """[(condition text or None = else, displayable text)] -> a run-time switch (branches the player can't draw
    show nothing); None when there is nothing to draw"""
    rows = []
    for cond, d in pairs:
        f = cv.disp_file(d, depth + 1) if d else None
        try:
            tree = ast.parse(str(cond) if cond is not None else 'True', mode='eval').body
            out = []; cv.emit_e(tree, out); out.append(cv.E_END)
        except Exception:
            cv.unsup('image condition', str(cond)); continue
        e = len(cv.G.exprs); cv.G.exprs.extend(out)
        rows.append((e, cv.file_id(*(f or null_file()))))
    return _cswitch_rows(rows) if rows else None


def shift_file(f, dx, dy):
    """f drawn dx, dy screen pixels off (an offset): a group as big as f, f inside at (dx, dy), so the
    placement (anchors) still uses f's size, as Ren'Py applies offsets after placing"""
    return group('kid', 'kid', [(float(dx), float(dy), cv.file_id(*f))])


def group(w, h, kids):
    """children (x, y, file id) drawn in order inside a w x h box (None: the children's size)"""
    gs = cv.G.__dict__.setdefault('groups', []); idx = cv.G.__dict__.setdefault('group_idx', {})
    key = (w, h, tuple(kids))
    if key not in idx: idx[key] = len(gs); gs.append((w, h, list(kids)))
    return ('group', idx[key])


def var_start(name):
    """a variable's start value (default / define literal), else None"""
    G = cv.G
    dv = G.vars.get(name, G.defines.get(name))
    try: return ast.literal_eval(dv.strip()) if isinstance(dv, str) else None
    except Exception: return None


def var_rx(name):
    """the values a variable may take, as a regex: start value "body1" -> "body<digits>" (one family), else any
    (also none when it starts empty: "face[persistent.legacy_version]" names "face" while it is "")"""
    dv = var_start(name)
    if isinstance(dv, str) and re.fullmatch(r'[A-Za-z_]*\d+', dv): return re.sub(r'\d+', r'\\d+', dv)
    return '[^/]*?' if dv == '' else '[^/]+?'


def pattern_files(path, depth):
    """an image path with [var] parts -> run-time switch over the files it can name: [(condition, vfs name)]"""
    bits = re.split(r'\[([^\]]+)\]', path)
    vars_ = bits[1::2]
    rx = re.compile('^' + ''.join(re.escape(b) if i % 2 == 0 else '(%s)' % var_rx(b) for i, b in enumerate(bits)) + '$')
    out = []
    for nm in cv.VFSI.names():
        m = rx.match(nm)
        if m: out.append((' and '.join('%s == %r' % (v, g) for v, g in zip(vars_, m.groups())), nm))
    return out


def dyn_shape(fname, kw, depth):
    """DynamicDisplayable(game function, **constants): the function run symbolically; a Composite whose children
    are images named after the elements of a list variable -> group with an 'each' child"""
    G = cv.G
    fd = G.pyfuncs.get(fname)
    if fd is None: return None
    ev = Ev(G, sym=True)
    vals = {}
    for k, v in kw.items():
        x = ev.ev(v, [{}])
        if not known(x): return None
        vals[k] = x
    try: r = ev.run_func(fd, [0.0, 0.0], vals, [{}])
    except (Stop, Unknown, _Brk, _Cont): return None
    if isinstance(r, tuple) and r: r = r[0]
    if not isinstance(r, CompSym) or not r.args: return None
    a = r.args; w, h = a[0] if isinstance(a[0], tuple) and len(a[0]) == 2 else (None, None)
    kids = []
    for i in range(1, len(a) - 1, 2):
        pos, d = a[i], a[i + 1]
        if not (isinstance(pos, tuple) and len(pos) == 2): return None
        if isinstance(d, NameSym): f = each_file(d, depth + 1)
        elif isinstance(d, str): f = cv.disp_file(repr(d), depth + 1)
        elif isinstance(d, Disp): f = cv.disp_file(ast.unparse(d.node), depth + 1)
        else: return None
        if f: kids.append((float(pos[0]), float(pos[1]), cv.file_id(*f)))
    return group(w, h, kids) if kids else None


def each_file(ns, depth):
    """images named prefix + element + suffix for every element of list variable ns.var -> ('each', idx)"""
    G = cv.G
    cands = []
    for words in list(G.images):
        nm = ' '.join(words)
        if nm.startswith(ns.prefix) and nm.endswith(ns.suffix) and len(nm) > len(ns.prefix) + len(ns.suffix):
            el = nm[len(ns.prefix):len(nm) - len(ns.suffix)]
            f = cv.disp_file(repr(nm), depth + 1) if depth < 6 else None
            if f: cands.append((G.s(el), cv.file_id(*f)))
    if not cands or len(cands) > 128: cv.unsup('images per list element (%d candidates)' % len(cands), ns.prefix); return None
    es = G.__dict__.setdefault('eaches', [])
    es.append((cv.var_id(ns.var), cands))
    return ('each', len(es) - 1)


GRAD_W, GRAD_H = 720, 41     # logical size of a gradient fill (stretched into its box when drawn)
def gradient(call):
    """F(*colours) where F is the gradient shader transform of the colorize plugin (or a game function calling it)
    -> a horizontal gradient picture ('file', ('grad', colours))"""
    G = cv.G
    fn = call.func.id
    if fn != 'multicolor_image_transform':
        fd = G.pyfuncs.get(fn)
        if fd is None or 'multicolor_image_transform' not in ast.unparse(fd): return None
        src = ast.unparse(fd); m = re.search(r'mid_shade\s*=\s*(\d+)', src); shade = int(m.group(1)) if m else 0
    else: shade = 0
    cols = []
    for a in call.args:
        n = a.value if isinstance(a, ast.Starred) else a
        if isinstance(n, ast.Name) and n.id in G.defines: n = ast.parse(G.defines[n.id].strip(), mode='eval').body
        items = n.elts if isinstance(a, ast.Starred) and isinstance(n, (ast.List, ast.Tuple)) else [n]
        for it in items:
            if isinstance(it, ast.Call) and ast.unparse(it.func) == 'RGBColorize' and it.args and isinstance(it.args[0], (ast.List, ast.Tuple)):
                g = _colors(it.args[0].elts); cols.append(g[min(shade, len(g) - 1)])
            elif isinstance(it, ast.Constant) and isinstance(it.value, str): cols.append(cv.hexcolor(it.value))
            else: return None
    if not cols: return None
    if len(cols) > 8: cols = cols[::-(-len(cols) // 8)]
    return ('file', ('grad', tuple(cols)))


def sized_solid(call, kw):
    """Solid(colour, xsize=, ysize= / xysize=) -> a w x h picture ('file', ('box', w, h, ABGR)) at source size; a
    side not given fills the screen (Ren'Py: the space offered, e.g. an HBox's height); fully transparent ->
    ('clear', (w, h)): only a gap in an HBox/VBox. None when the colour / sizes are not constants."""
    G = cv.G
    def const(n, depth=0):           # literal, or a define / default constant (gui.black = "#000"), else None
        try: return ast.literal_eval(n)
        except (ValueError, TypeError, SyntaxError): pass
        if isinstance(n, (ast.Name, ast.Attribute)) and depth < 4:
            src = G.defines.get(ast.unparse(n), G.vars.get(ast.unparse(n)))
            if isinstance(src, str):
                try: return const(ast.parse(src.strip(), mode='eval').body, depth + 1)
                except SyntaxError: return None
            return src if isinstance(src, (int, float, str, tuple)) else None
        if isinstance(n, ast.Tuple): 
            v = tuple(const(e, depth) for e in n.elts)
            return None if None in v else v
        return None
    col = const(call.args[0])
    if not isinstance(col, str): return None
    w, h = G.screen_w, G.screen_h
    if 'xysize' in kw:
        v = const(kw['xysize'])
        if not (isinstance(v, (tuple, list)) and len(v) == 2): return None
        w, h = v
    if 'xsize' in kw: w = const(kw['xsize'])
    if 'ysize' in kw: h = const(kw['ysize'])
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and 0 < x <= 8192 for x in (w, h)): return None
    if isinstance(w, float) and w <= 1: w = w * G.screen_w        # fractions of the screen
    if isinstance(h, float) and h <= 1: h = h * G.screen_h
    c = cv.hexcolor(col); w, h = int(round(w)), int(round(h))
    if c >> 24 == 0: return ('clear', (w, h))
    return ('file', ('box', w, h, c))


def grad_image(cols):
    import numpy as np
    from PIL import Image
    c = np.array([[(v >> (8 * k)) & 255 for k in range(4)] for v in cols], np.float32)
    n = len(c); u = np.linspace(0, 1, GRAD_W)
    if n == 1: row = np.repeat(c, GRAD_W, 0)
    else:
        t = u * (n - 1); i = np.minimum(t.astype(int), n - 2); f = (t - i)[:, None]
        row = c[i] * (1 - f) + c[i + 1] * f
    return Image.fromarray(np.repeat(row[None].astype(np.uint8), GRAD_H, 0), 'RGBA')


class TooMuch(BaseException): pass
_WORK = [0, 0, 0]               # displayables being looked at (one inside the other); looked at, cut / masked since the outermost one
MAX_LOOKS, MAX_PARTS = 100000, 4096     # one picture's limits: displayables read, pictures cut or masked for their place in a group
def counted(look, what):
    """look() within the work limits: pictures made of pictures made of pictures ... are reported, not built"""
    _WORK[0] += 1; _WORK[1] += 1
    try:
        if _WORK[1] > MAX_LOOKS: raise TooMuch
        return look()
    except TooMuch:
        if _WORK[0] > 1: raise
        cv.unsup('displayable with too many parts', what); return None
    finally:
        _WORK[0] -= 1
        if not _WORK[0]: _WORK[1] = _WORK[2] = 0

def count_part():
    _WORK[2] += 1
    if _WORK[0] and _WORK[2] > MAX_PARTS: raise TooMuch

MAX_NUM, MAX_AREA = 1e6, 48e6   # no size, place or zoom is larger; no picture baked at convert time has more pixels
MAX_SIDE = 32767                # a picture's drawn side (16 bits in script.bin)
def fits(f):
    """sizes, places and zooms a file tuple (and all in it) can be built with; False: 1e999, a 40000 x 40000 crop"""
    memo = cv.G.__dict__.setdefault('fits_memo', {})
    if f not in memo:
        kind, src = f; ok = lambda *v: all(x is None or x == 'kid' or isinstance(x, (int, float)) and abs(x) <= MAX_NUM for x in v)
        r = True
        if kind == 'file' and isinstance(src, tuple) and src[0] == 'img':
            r = ok(*(src[3] if isinstance(src[3], tuple) else (src[3],)))
            for o in src[4] if r and len(src) > 4 else ():
                if o[0] == 'crop': r = r and ok(*o[1:]) and o[3] * o[4] <= MAX_AREA
                elif o[0] == 'm': r = r and ok(*o[1:])
                elif o[0] == 'mask': r = r and ok(*o[2:6])
            if r:
                z = [abs(v) for v in (src[3] if isinstance(src[3], tuple) else (src[3], src[3]))]
                crops = [o[3:5] for o in (src[4] if len(src) > 4 else ()) if o[0] == 'crop']
                s = crops[-1] if crops else pic_size(('file', src[1])) if max(z) > 1 else None
                r = not s or max(s[0] * z[0], s[1] * z[1]) <= MAX_SIDE
        elif kind == 'group':
            w, h, kids = cv.G.groups[src]; r = ok(w, h) and all(ok(x, y) and fits(_fid_src(fid)) for x, y, fid in kids)
        elif kind == 'cswitch': r = all(fits(_fid_src(fid)) for _, fid in cv.G.cswitches[src])
        memo[f] = r
    return memo[f]

def disp_extra(call, depth):
    """displayables the player draws from parts -> file tuple, or False (not handled here, or impossible sizes)"""
    r = _disp_extra(call, depth)
    return r if not r or fits(r) else False

def _disp_extra(call, depth):
    G = cv.G
    fname = ast.unparse(call.func)
    kw = {k.arg: k.value for k in call.keywords if k.arg}
    if fname.startswith('im.') and not fname.startswith('im.matrix'):
        try: return im_call(call, fname[3:], depth)
        except (ValueError, IndexError, TypeError, OverflowError, RecursionError): return False
    try:
        if fname == 'DynamicDisplayable' and call.args and isinstance(call.args[0], ast.Name) and colorizer(call.args[0].id):
            fd = G.pyfuncs[call.args[0].id]
            pn = [a.arg for a in fd.args.args][2:]
            a = dict(zip(pn, call.args[1:])); a.update(kw)
            img, var, spl = a.get('img'), a.get('var_name'), a.get('color_splits')
            if not (isinstance(img, ast.Constant) and isinstance(img.value, str) and isinstance(var, ast.Constant)) or spl is None:
                raise Stop('colorize arguments')
            vn = var.value
            pers = a.get('var_is_persistent')
            if isinstance(pers, ast.Constant) and pers.value: vn = 'persistent.' + vn
            sp = rc_spec(vn, spl)
            if '[' in img.value:
                cands = pattern_files(img.value, depth)
                if not cands: raise Stop('no files for ' + img.value)
                if len(cands) > 64: raise Stop('%d files for %s' % (len(cands), img.value))
                rows = []
                for cond, nm in cands:
                    tree = ast.parse(cond, mode='eval').body; out = []; cv.emit_e(tree, out); out.append(cv.E_END)
                    e = len(G.exprs); G.exprs.extend(out)
                    rows.append((e, cv.file_id('file', ('img', nm, sp, 1.0))))
                return _cswitch_rows(rows)
            n = cv.VFSI.find(img.value, ('', 'images/'))
            if not n: raise Stop('file missing ' + img.value)
            return ('file', ('img', n, sp, 1.0))
        if fname == 'DynamicDisplayable' and call.args and isinstance(call.args[0], ast.Name) and len(call.args) == 1:
            r = dyn_shape(call.args[0].id, kw, depth)
            if r: return r
            return False
        if fname == 'At' and len(call.args) == 2 and isinstance(call.args[1], ast.Call) and isinstance(call.args[1].func, ast.Name):
            g = gradient(call.args[1])           # At(x, multicolor_image(*colours)): the plugin's gradient shader
            if g: return g
        if fname == 'AlphaMask':
            a = dict(zip(('child', 'mask', 'invert'), call.args)); a.update(kw); inv = a.get('invert')
            if 'child' not in a or 'mask' not in a or not (inv is None or isinstance(inv, ast.Constant)): return False
            return alpha_mask(a['child'], a['mask'], 'A', bool(inv and inv.value), depth)
        if is_particles(fname):         # (not drawable: nothing, not one still flake at the bottom of the screen)
            PARTS.cv = cv; return PARTS.effect(call, depth) or null_file()
        if fname == 'Solid' and call.args and ({'xsize', 'ysize', 'xysize'} & set(kw)):
            r = sized_solid(call, kw)
            if r and r[0] == 'clear': return ('solid', 0)      # alone (not in a box): nothing to draw
            if r is None and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                return ('solid', cv.hexcolor(call.args[0].value))     # sizes unknown: fills the screen (as before)
            return r
        if fname in ('VBox', 'HBox') and call.args and not kw:     # stacked children (Null(width/height) = a gap)
            kids = []; off = 0.0; vert = fname == 'VBox'
            for a in call.args:
                an = ast.unparse(a)
                m = re.fullmatch(r'Null\((?:width|height)\s*=\s*(\d+)\)', an.replace(' ', ''))
                if m: off += float(m.group(1)); continue
                f = None
                if isinstance(a, ast.Call) and ast.unparse(a.func) == 'Solid' and a.args and \
                        {'xsize', 'ysize', 'xysize'} & {k.arg for k in a.keywords}:
                    f = sized_solid(a, {k.arg: k.value for k in a.keywords if k.arg})   # (a transparent one = a gap)
                if f is None: f = cv.disp_file(an, depth + 1)
                if f is None: return False
                if f[0] == 'clear':          # a fully transparent sized Solid: only its size counts
                    off += f[1][1] if vert else f[1][0]; continue
                kids.append((0.0 if vert else off, off if vert else 0.0, cv.file_id(*f)))
                if f[0] == 'file' and isinstance(f[1], tuple) and f[1][0] == 'box': off += f[1][2] if vert else f[1][1]
                else: off += GRAD_H if vert else GRAD_W        # (sizes known after the images: fills only)
            return group(None, None, kids) if kids else None
        if fname in ('Composite', 'LiveComposite') and call.args:
            sz = call.args[0]
            w, h = (ast.literal_eval(sz) if isinstance(sz, (ast.Tuple, ast.List)) else (None, None))
            kids = []
            for i in range(1, len(call.args) - 1, 2):
                pos = ast.literal_eval(call.args[i])
                f = cv.disp_file(ast.unparse(call.args[i + 1]), depth + 1)
                if f is None: continue
                kids.append((float(pos[0]), float(pos[1]), cv.file_id(*f)))
            return group(w, h, kids) if kids else None
        if fname == 'Fixed' and call.args and not kw:
            kids = [cv.file_id(*f) for f in (cv.disp_file(ast.unparse(a), depth + 1) for a in call.args) if f]
            return group(None, None, [(0.0, 0.0, k) for k in kids]) if kids else None
        if fname == 'Transform' and len(call.args) == 1 and ({'matrixcolor', 'rotate'} & set(kw)) and \
                set(kw) <= {'matrixcolor', 'rotate', 'zoom'}:
            ops = bake_ops(kw)
            if ops is None: return False
            f = cv.disp_file(ast.unparse(call.args[0]), depth + 1)
            if 'zoom' in kw:
                z = kw['zoom']
                if not (isinstance(z, ast.Constant) and isinstance(z.value, (int, float))): return False
                f = zoom_file(f, float(z.value))
            return ops_file(f, ops) or False
        if fname == 'Transform' and len(call.args) == 1 and kw and set(kw) <= SIZE_KW | {'fit', 'zoom'} and set(kw) & SIZE_KW:
            r = fit_file(call.args[0], kw, depth)        # Transform(img, xsize=100, fit="contain"): a zoomed picture
            if r: return r
        if fname == 'Transform' and len(call.args) == 1 and 'crop' in kw and set(kw) <= {'crop', 'zoom'}:      # cut out first, then zoomed
            z = im_num(kw['zoom']) if 'zoom' in kw else 1.0; r = ast.literal_eval(kw['crop'])
            if not z or z < 0 or not isinstance(r, (tuple, list)) or len(r) != 4 or any(type(v) is not int for v in r) or min(r[2:]) <= 0: return False    # (floats: fractions)
            f = cv.disp_file(ast.unparse(call.args[0]), depth + 1)
            return zoom_file(im_ops(f, ('crop',) + tuple(float(v) for v in r)), z) or False
        if fname in ('Transform', 'At') and call.args and set(kw) <= {'zoom'} and (fname == 'Transform' or len(call.args) == 1):
            z = kw.get('zoom')
            if z is not None and not (isinstance(z, ast.Constant) and isinstance(z.value, (int, float))): return False
            f = cv.disp_file(ast.unparse(call.args[0]), depth + 1)
            return zoom_file(f, float(z.value) if z is not None else 1.0)
        if fname == 'Transform' and len(call.args) == 1 and kw and set(kw) <= {'zoom', 'xzoom', 'yzoom'}:
            # xzoom / yzoom (negative = mirrored): baked into a plain picture
            zs = {}
            for k_, e in kw.items():
                v = e.value if isinstance(e, ast.Constant) else -e.operand.value if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.USub) and isinstance(e.operand, ast.Constant) else None
                if not isinstance(v, (int, float)) or isinstance(v, bool) or v == 0: return False
                zs[k_] = float(v)
            z = zs.get('zoom', 1.0); zx, zy = z * zs.get('xzoom', 1.0), z * zs.get('yzoom', 1.0)
            f = cv.disp_file(ast.unparse(call.args[0]), depth + 1)
            if zx == zy and zx > 0: return zoom_file(f, zx)
            if f is None or f[0] != 'file': return False
            src = f[1]
            if isinstance(src, str): return ('file', ('img', src, -1, (zx, zy)))
            if isinstance(src, tuple) and src[0] == 'img' and not isinstance(src[3], tuple):
                return ('file', ('img', src[1], src[2], (src[3] * zx, src[3] * zy)))
            return False
    except Stop as e:
        cv.unsup('displayable %s (%s)' % (fname, e), ast.unparse(call)[:60]); return None
    except (ValueError, SyntaxError, TypeError, IndexError, OverflowError, RecursionError):
        return False
    return False


def layered_file(ref, depth):
    """layeredimage `tag [attributes]` as a picture: always layers, if/elif/else layers (run-time switches), the
    named attributes else each group's default"""
    lay = cv.G.layered[ref[0]]
    want = set(ref[1:]); kids = []
    shown = set(want)                   # the attributes the layers' conditions see: named + unbanned defaults
    for attr, grp, d, dflt, props in lay:
        if attr and dflt and not any(a2 in want for a2, g2, *_ in lay if grp != -1 and g2 == grp and a2 != attr): shown.add(attr)
    for attr, grp, d, dflt, props in lay:
        if not cv.layer_cond_ok(props, shown): continue
        if isinstance(d, tuple) and d and d[0] == '__cond__':
            f = cv.layer_file(d, props, depth)
        elif attr is None:
            f = cv.layer_file(d, props, depth + 1)
        else:
            if attr not in shown: continue
            f = cv.layer_file(d, props, depth + 1)
        if f and abs(props.get('zoom', 1.0) - 1.0) > 1e-6: f = zoom_layer(f, props['zoom']) or f
        if f and (props.get('xoffset') or props.get('yoffset')): f = shift_file(f, props.get('xoffset', 0.0), props.get('yoffset', 0.0))
        if f: kids.append((0.0, 0.0, cv.file_id(*f)))
    if not kids: return None
    lz = cv.layered_zoom(ref[0]); lo = cv.layered_offset(ref[0])
    g = group(None, None, kids)
    g = (zoom_file(g, lz) or g) if lz != 1.0 else g
    return shift_file(g, *lo) if lo[0] or lo[1] else g


def write_tex_t8(img, path, extra_scale, crop=True):
    """8-bit indexed texture (RTX2 format 2) + its 256-entry RGBA palette (the player recolours the palette)"""
    import numpy as np, struct, zlib
    from PIL import Image
    a = np.asarray(img.convert('RGBA'))
    ow, oh = img.size; ox = oy = 0
    alpha = a[:, :, 3]
    if crop:
        ys, xs = np.nonzero(alpha > 0)
        if len(xs) == 0: xs = ys = np.array([0])
        ox, oy = int(xs.min()), int(ys.min())
        a = a[oy:ys.max() + 1, ox:xs.max() + 1]
    h, w = a.shape[:2]
    rgb = a[:, :, :3].astype(np.int16); al = a[:, :, 3]
    vis = al > 0
    gray = bool((np.abs(rgb[:, :, 0] - rgb[:, :, 1])[vis] <= 1).all() and (np.abs(rgb[:, :, 2] - rgb[:, :, 1])[vis] <= 1).all())
    idx = np.zeros((h, w), np.uint8); pal = np.zeros((256, 4), np.uint8)
    if gray:
        v = rgb.max(axis=2).astype(np.int32)
        key = np.where(vis, v * 256 + al, -1)
        u, inv, cnt = np.unique(key[vis], return_inverse=True, return_counts=True)
        if len(u) <= 255:
            m = np.zeros((h, w), np.int32); m[vis] = inv + 1; idx = m.astype(np.uint8)
            pal[1:len(u) + 1] = np.stack([u // 256, u // 256, u // 256, u % 256], 1)
        else:
            src = Image.fromarray(np.stack([v.astype(np.uint8), al, np.zeros_like(al)], 2), 'RGB')
            q = src.quantize(255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
            qi = np.asarray(q).astype(np.int32) + 1
            qp = np.array(q.getpalette()[:255 * 3], np.uint8).reshape(-1, 3)
            idx = np.where(vis, qi, 0).astype(np.uint8)
            pal[1:len(qp) + 1] = np.stack([qp[:, 0], qp[:, 0], qp[:, 0], qp[:, 1]], 1)
    else:
        q = Image.fromarray(a, 'RGBA').quantize(255, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
        qi = np.asarray(q).astype(np.int32) + 1
        qp = np.array(q.getpalette('RGBA')[:255 * 4], np.uint8).reshape(-1, 4)
        idx = np.where(vis, qi, 0).astype(np.uint8)
        pal[1:len(qp) + 1] = qp
        pal[1:, 3] = np.where(pal[1:, 3] == 0, 1, pal[1:, 3])
    TILE = cv.TILE
    tiles = []
    for ty in range(0, h, TILE):
        for tx in range(0, w, TILE):
            tw, th = min(TILE, w - tx), min(TILE, h - ty)
            stride = (tw + 15) & ~15
            buf = np.zeros((th, stride), np.uint8); buf[:, :tw] = idx[ty:ty + th, tx:tx + tw]
            tiles.append((tx, ty, tw, th, stride, zlib.compress(buf.tobytes(), cv.ZLEVEL)))
    hdr = struct.pack('<4sHHHhhHHIH', b'RTX2', 2, w, h, ox, oy, ow, oh, int(extra_scale * 1000), len(tiles))
    for tx, ty, tw, th, stride, z in tiles: hdr += struct.pack('<HHHHHI', tx, ty, tw, th, stride, len(z))
    path.write_bytes(hdr + pal.tobytes() + b''.join(t[5] for t in tiles))
    return dict(fmt=2, w=w, h=h, ox=ox, oy=oy, ow=ow, oh=oh, tiles=len(tiles))


def sections(sc):
    """GRP1 + RCL1 sections (after LFP1)"""
    import struct
    G = cv.G
    b = b''
    gs = [(f['id'], G.groups[f['src']]) for f in G.files if f['kind'] == 'group']
    b += b'GRP1' + struct.pack('<I', len(gs))
    for fid, (w, h, kids) in gs:
        b += struct.pack('<ii', fid, len(kids)) + b''.join(struct.pack('<ffi', x * sc, y * sc, k) for x, y, k in kids)
    ea = [(f['id'], G.eaches[f['src']]) for f in G.files if f['kind'] == 'each']
    b += b'EACH' + struct.pack('<I', len(ea))
    for fid, (var, cands) in ea:
        b += struct.pack('<iii', fid, var, len(cands)) + b''.join(struct.pack('<ii', sid, k) for sid, k in cands)
    specs = G.__dict__.get('rc_specs', [])
    b += b'RCL1' + struct.pack('<I', len(specs))
    for var, maxc, rows in specs:
        b += struct.pack('<iii', var, maxc, len(rows))
        for ch, blend in rows:
            b += struct.pack('<i', int(blend))
            for cols, th in ch: b += struct.pack('<%dI' % maxc, *cols) + struct.pack('<%df' % maxc, *th)
    return b


def group_sizes(sc):
    """a group's box: its given size, else its children's (files' sizes, switches' biggest branch)"""
    G = cv.G; memo = {}
    def size(fid, d=0):
        if (fid, d) not in memo: memo[fid, d] = size_(fid, d)
        return memo[fid, d]
    def size_(fid, d):
        f = G.files[fid]
        if d > 6: return 0, 0
        if f['kind'] in ('file', 'flakes'): return f.get('ow', 0), f.get('oh', 0)
        if f['kind'] in ('cswitch', 'each'):
            ss = [size(k, d + 1) for _, k in (G.cswitches[f['src']] if f['kind'] == 'cswitch' else G.eaches[f['src']][1])]
            return max([s[0] for s in ss] + [0]), max([s[1] for s in ss] + [0])
        if f['kind'] == 'group':
            w, h, kids = G.groups[f['src']]
            if w == 'kid': return size(kids[0][2], d + 1) if kids else (0, 0)
            ss = [(x * sc + size(k, d + 1)[0], y * sc + size(k, d + 1)[1]) for x, y, k in kids] if w is None or h is None else []
            return round(w * sc) if w is not None else max([s[0] for s in ss] + [0]), round(h * sc) if h is not None else max([s[1] for s in ss] + [0])
        return 0, 0
    for f in G.files:
        if f['kind'] in ('each', 'group'): f['ow'], f['oh'] = (max(0, min(int(v), 65535)) for v in size(f['id']))


def pattern_images(s, depth):
    """an image name / path with [var] parts ("mc_eyes_[shape]_open") -> run-time switch over every image name
    (or file, for paths) it can produce, condition: each variable equals its part"""
    G = cv.G
    bits = re.split(r'\[([^\]]+)\]', s)
    vars_ = bits[1::2]
    if not vars_ or not all(re.fullmatch(r'[A-Za-z_][\w.]*', v) for v in vars_): return None
    rx = re.compile('^' + ''.join(re.escape(b) if i % 2 == 0 else '(%s)' % var_rx(b) for i, b in enumerate(bits)) + '$')
    plain = re.sub(r'\[[^\]]*\]', '', s)     # (a dotted [persistent.x] part doesn't make it a file name)
    path = '/' in plain or '.' in plain.rsplit('/', 1)[-1]
    names = [n for n in cv.VFSI.names()] if path else [' '.join(w) for w in G.images]
    sv = {v: var_start(v) for v in vars_}
    def eq(v, g):
        """Ren'Py substitutes str(value): a number / bool variable equals the part's number / bool, not its text"""
        x = sv[v]
        if isinstance(x, bool): return '%s == %s' % (v, g) if g in ('True', 'False') else None
        if isinstance(x, int): return '%s == %d' % (v, int(g)) if re.fullmatch(r'-?\d+', g) else None
        return '%s == %r' % (v, g)
    pairs = []
    for nm in names:
        m = rx.match(nm[7:] if path and nm.startswith('images/') and not s.startswith('images/') else nm)
        if m:
            cs = [eq(v, g) for v, g in zip(vars_, m.groups())]
            if None not in cs: pairs.append((' and '.join(cs), repr(nm)))
    if not pairs: return None
    if len(pairs) > 64:
        # too many pictures to switch between at run time: the ones the variables' start values name (a character
        # creator shows its default look instead of nothing)
        cv.unsup('image name with [var] (%d candidates, start values only)' % len(pairs), s)
        if any(x is None for x in sv.values()): return None
        want = ' and '.join(eq(v, str(sv[v])) or 'False' for v in vars_)
        pairs = [('True', p[1]) for p in pairs if p[0] == want][:1]     # (shown whatever the values become)
        if not pairs: return None
    return cond_switch(pairs, depth)
