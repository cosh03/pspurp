"""Creator-defined statements (renpy.register_statement) at convert time.

Ren'Py runs a CDS's Python: parse(lexer) when the script is loaded, execute_init(data) at init, execute(data) when the
statement runs. The PSP player has no Python interpreter, so:
  * parse / execute_init run here, at convert time, in a sandbox (below): game Python restricted to a
    whitelisted AST (no imports but a few proxied modules, no dunder / frame attributes, no str.format attribute
    lookups, safe builtins only, a CPU-time limit per statement, read-only access to the game's own files);
  * each use of the statement becomes `$ <execute fn>(<parsed data literal>)`, compiled for the player like any
    game-function call (pycompile), so the statement's run-time effect happens on the PSP;
  * pure helper functions the player cannot compile (e.g. `re`) that screens call with arguments known from the
    statements (screen shown by execute with constant data) become memo functions: if-chains over the argument
    values seen in a dry run of every execute(data), returning the value computed here.
Not done (reported): `next` (a block="script" body is always inlined after the execute call), parse functions that need a real Ren'Py parser (renpy_block / renpy_statement / atl blocks),
lint / predict / warp / translation_strings / label / post_execute hooks, run-time state of the sandbox
(execute_init results) is only used here (memo + parse), never shipped as game variables."""
import ast, io, re, signal, string, posixpath, inspect, collections, math

def start_alarm(handler, first, again):
    """Call ``handler`` in the main thread after ``first`` seconds, then every ``again``, whatever Python runs there;
    -> stop(). Windows has no SIGALRM (every statement failed there with an AttributeError, so games lost all their
    creator-defined statements): a system timer asks for the SIGINT handler instead, through the one Python call that
    needs no GIL, so a regex that never lets another thread run is stopped too. (64-bit only: the callback's two
    arguments are in registers.)"""
    if hasattr(signal, 'setitimer'):
        old = signal.signal(signal.SIGALRM, handler)
        signal.setitimer(signal.ITIMER_REAL, first, again)
        def stop():
            signal.setitimer(signal.ITIMER_REAL, 0); signal.signal(signal.SIGALRM, old)
        return stop
    import ctypes as c
    k32 = c.WinDLL('kernel32', use_last_error=True); timer = c.c_void_p()
    k32.CreateTimerQueueTimer.argtypes = [c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p, c.c_ulong, c.c_ulong, c.c_ulong]
    k32.DeleteTimerQueueTimer.argtypes = [c.c_void_p] * 3
    old = signal.signal(signal.SIGINT, handler)
    if not k32.CreateTimerQueueTimer(c.byref(timer), None, c.cast(c.pythonapi.PyErr_SetInterruptEx, c.c_void_p),
                                     int(signal.SIGINT), int(first * 1000), int(again * 1000), 0):
        signal.signal(signal.SIGINT, old); raise c.WinError(c.get_last_error())
    def stop():
        k32.DeleteTimerQueueTimer(None, timer, c.c_void_p(-1)); signal.signal(signal.SIGINT, old)    # -1: waits for a running callback
    return stop

class Skip(BaseException): pass          # not catchable by the game's `except Exception`
class Timeout(BaseException): pass

BAD_ATTR = re.compile(r'^(_|gi_|f_|tb_|cr_|ag_|co_|func_|im_|mro$|format$|format_map$)')
NODES = tuple(getattr(ast, n) for n in '''Module Expression Expr Assign AugAssign AnnAssign FunctionDef Return If While For Break
 Continue Pass Global Nonlocal Try ExceptHandler Raise With withitem Import ImportFrom alias Lambda BoolOp BinOp UnaryOp
 Compare Call IfExp Dict Set List Tuple ListComp SetComp DictComp GeneratorExp comprehension Constant Name Attribute
 Subscript Slice Starred JoinedStr FormattedValue keyword arguments arg Load Store Del Delete Assert expr_context
 boolop operator unaryop cmpop'''.split() if hasattr(ast, n))
MODULES = {'re', 'os', 'math', 'string', 'collections', 'random'}

class Unsafe(Exception): pass

CAP = 1 << 23            # biggest string / list / range / int (bits) / format width one sandbox operation may make
SIZED_OPS = {ast.Mult: 'mul', ast.Pow: 'pow', ast.LShift: 'lshift', ast.Mod: 'mod', ast.Add: 'add'}
PAD = ('ljust', 'rjust', 'center', 'zfill', 'expandtabs', 'join')

def _n(name): return ast.Name(name, ast.Load())

class _Fmt(ast.NodeTransformer):
    """Rewrites what can't be checked statically into checked helper calls (DoS / escape guards):
    x.format(...) / x.format_map(...) -> _cds_fmt (field names, widths); x.ljust(n)... -> _cds_meth (sizes);
    a*b, a**b, a<<b, a%b, a+b (and the augmented forms) -> _cds_op (result size); f'{v:spec}' -> _cds_fspec;
    bare `except:` -> `except Exception:` (must not swallow the sandbox's Timeout / Skip)."""
    def visit_Call(self, n):
        self.generic_visit(n)
        f = n.func
        if isinstance(f, ast.Attribute) and f.attr in ('format', 'format_map'):
            return ast.Call(_n('_cds_fmt'), [f.value, ast.Constant(f.attr)] + n.args, n.keywords)
        if isinstance(f, ast.Attribute) and f.attr in PAD:
            return ast.Call(_n('_cds_meth'), [f.value, ast.Constant(f.attr)] + n.args, n.keywords)
        return n
    def visit_BinOp(self, n):
        self.generic_visit(n)
        op = SIZED_OPS.get(type(n.op))
        return ast.Call(_n('_cds_op'), [ast.Constant(op), n.left, n.right], []) if op else n
    def visit_AugAssign(self, n):
        self.generic_visit(n)
        op = SIZED_OPS.get(type(n.op))
        if not op: return n
        if isinstance(n.target, ast.Name): load = ast.Name(n.target.id, ast.Load())
        elif isinstance(n.target, ast.Attribute): load = ast.Attribute(n.target.value, n.target.attr, ast.Load())
        elif isinstance(n.target, ast.Subscript): load = ast.Subscript(n.target.value, n.target.slice, ast.Load())
        else: raise Unsafe('augmented target')
        return ast.Assign([n.target], ast.Call(_n('_cds_op'), [ast.Constant(op), load, n.value], []))
    def visit_FormattedValue(self, n):
        self.generic_visit(n)
        if n.format_spec is None: return n
        return ast.FormattedValue(ast.Call(_n('_cds_fspec'), [n.value, ast.Constant(n.conversion), n.format_spec], []), -1, None)
    def visit_ExceptHandler(self, n):
        self.generic_visit(n)
        if n.type is None: n.type = _n('Exception')
        return n

def check(tree):
    if any(isinstance(n, ast.Name) and n.id.startswith('_cds') for n in ast.walk(tree)): raise Unsafe('name _cds*')
    tree = _Fmt().visit(tree)
    for n in ast.walk(tree):
        if not isinstance(n, NODES): raise Unsafe(type(n).__name__)
        if isinstance(n, ast.Attribute) and (BAD_ATTR.match(n.attr) or n.attr in PAD): raise Unsafe('attribute ' + n.attr)
        if isinstance(n, ast.Name) and n.id.startswith('__') and n.id != '__':
            raise Unsafe('name ' + n.id)
        if isinstance(n, ast.arg) and n.arg.startswith('__'): raise Unsafe('arg')
        if isinstance(n, ast.FunctionDef) and n.decorator_list: raise Unsafe('decorator')
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or '']
            for m in mods:
                if m.split('.')[0] not in MODULES and not GAME_MODULES.get('ok', lambda m: False)(m): raise Unsafe('import ' + m)
            if isinstance(n, ast.ImportFrom) and any(a.name == '*' or a.name.startswith('_') for a in n.names): raise Unsafe('import name')
    return tree

def _fields_ok(s):
    for _lit, fname, spec, _conv in string.Formatter().parse(s):
        if fname and re.search(r'[.\[]', fname): raise Skip('format field ' + fname)
        _spec_ok(spec)
        if spec and '{' in spec: _fields_ok(spec)

def _big(v): return isinstance(v, int) and not isinstance(v, bool) and abs(v) > CAP

def _sized(v):
    if isinstance(v, (str, bytes, list, tuple)) and len(v) > CAP: raise Skip('result too big')
    if isinstance(v, int) and v.bit_length() > CAP: raise Skip('number too big')
    return v

_PCT = re.compile(r'%(?:\([^)]*\))?[-#0 +]*(\*|\d+)?(?:\.(\*|\d+))?')

def _cds_op(op, a, b):
    if op == 'mul':
        for s, n in ((a, b), (b, a)):
            if isinstance(s, (str, bytes, list, tuple)) and isinstance(n, int) and len(s) * max(n, 0) > CAP: raise Skip('repeat too big')
        return _sized(a * b)
    if op == 'pow':
        if isinstance(a, int) and isinstance(b, int) and abs(a) > 1 and b > 0 and a.bit_length() * b > CAP: raise Skip('power too big')
        return a ** b
    if op == 'lshift':
        if isinstance(b, int) and b > CAP: raise Skip('shift too big')
        return a << b
    if op == 'mod':
        if isinstance(a, str):
            for w, p in _PCT.findall(a):
                if any(x.isdigit() and int(x) > CAP for x in (w, p)): raise Skip('%-format width')
            if '*' in a and any(_big(x) for x in (b if isinstance(b, tuple) else (b,))): raise Skip('%-format width')
        return _sized(a % b)
    if op == 'add':
        if isinstance(a, (str, bytes, list, tuple)) and isinstance(b, (str, bytes, list, tuple)) and len(a) + len(b) > CAP:
            raise Skip('result too big')
        return a + b
    raise Unsafe(op)

def _cds_meth(obj, name, *a, **k):
    if not isinstance(obj, (str, bytes)) and not (obj is str and a): raise Skip(name + ' on ' + type(obj).__name__)
    if name == 'join':
        it = a[1] if obj is str else a[0]; items = []
        for x in it:
            items.append(x)
            if len(items) > CAP: raise Skip('join too big')
        a = ((a[0], items) if obj is str else (items,)) + a[2:]
    elif any(_big(x) for x in list(a) + list(k.values())): raise Skip(name + ' too big')
    return _sized(getattr(obj, name)(*a, **k))

def _spec_ok(spec):
    for m in re.findall(r'\d+', spec or ''):
        if int(m) > CAP: raise Skip('format width')

def _cds_fspec(v, conv, spec):
    _spec_ok(spec)
    if conv != -1: v = {115: str, 114: repr, 97: ascii}[conv](v)
    return format(v, spec)

def _cds_fmt(obj, how, *a, **k):
    if obj is str: obj, a = a[0], a[1:]
    if not isinstance(obj, str): raise Skip('format on ' + type(obj).__name__)
    _fields_ok(obj)
    if '{' in ''.join(sp or '' for _l, _f, sp, _c in string.Formatter().parse(obj)) and \
            any(_big(x) for x in list(a) + list(k.values()) + (list(a[0].values()) if how == 'format_map' and a and isinstance(a[0], dict) else [])):
        raise Skip('format width')
    return obj.format(*a, **k) if how == 'format' else obj.format_map(*a)

class NS:
    """plain attribute namespace (module proxies, mocks)"""
    def __init__(self, **kw): self.__dict__.update(kw)

class Lenient(NS):
    """persistent / preferences: unknown fields read as None"""
    def __getattr__(self, k):
        if k.startswith('_'): raise AttributeError(k)
        return None

class Strict(NS):
    def __getattr__(self, k):
        raise Skip('renpy API not in the sandbox: ' + k)

_re = NS(**{k: getattr(re, k) for k in 'compile sub subn match fullmatch search findall finditer split escape error I M S X U A IGNORECASE MULTILINE DOTALL VERBOSE UNICODE ASCII'.split()})
_math = NS(**{k: getattr(math, k) for k in dir(math) if not k.startswith('_')})
_string = NS(**{k: getattr(string, k) for k in 'ascii_letters ascii_lowercase ascii_uppercase digits hexdigits octdigits punctuation printable whitespace capwords'.split()})
_coll = NS(OrderedDict=collections.OrderedDict, defaultdict=collections.defaultdict, deque=collections.deque, Counter=collections.Counter)

def _noop(*a, **k): return None

SAFE = {k: __builtins__[k] if isinstance(__builtins__, dict) else getattr(__builtins__, k) for k in '''len range str int float
 bool list dict set frozenset tuple min max sorted enumerate zip isinstance abs any all repr reversed sum round map filter
 chr ord divmod hash iter next callable Exception ValueError KeyError IndexError TypeError StopIteration AttributeError
 NameError RuntimeError ZeroDivisionError True False None NotImplementedError LookupError ArithmeticError'''.split()}
SAFE['print'] = _noop
def _literal_eval(src, *a):
    try: return ast.literal_eval(src.strip() if isinstance(src, str) else src)
    except Exception: raise Skip('eval of a non-literal')
SAFE['eval'] = _literal_eval
def _range(*a):
    r = range(*a)
    if len(r) > CAP: raise Skip('range too big')
    return r
def _iter(*a):
    if len(a) != 1: raise Skip('iter(callable, sentinel)')
    return iter(a[0])
SAFE['range'] = SAFE['xrange'] = _range; SAFE['iter'] = _iter
SAFE['basestring'] = str; SAFE['unicode'] = str; SAFE['long'] = int

GAME_MODULES = {}

class Sandbox:
    def __init__(self, read_file, list_files, budget=30.0):
        self.read_file, self.list_files = read_file, list_files
        self.calls = []                     # recorded renpy.show_screen(...) calls: (name, args, kwargs)
        self.registry = {}                  # tuple(words) -> kwargs of register_statement
        self.budget = budget; self.used = 0.0; self.errors = collections.Counter()
        self.mods = {}
        GAME_MODULES['ok'] = lambda m: read_file(m.replace('.', '/') + '.py') is not None
        cfg = Strict(gamedir='/game', basedir='/', lint_stats_callbacks=[], label_callbacks=[], start_callbacks=[],
                     after_load_callbacks=[], interact_callbacks=[], language=None, developer=False)
        rp = Strict(register_statement=self._register, show_screen=self._show, hide_screen=_noop, with_statement=_noop,
                    get_screen=lambda *a, **k: None, notl_file=self._open_b, file=self._open_b, open_file=self._open_b,
                    list_files=lambda common=False: list(list_files()), loadable=lambda f: read_file(f) is not None,
                    exists=lambda f: read_file(f) is not None, known_languages=lambda: [], variant=lambda v: False,
                    config=cfg, restart_interaction=_noop, notify=_noop, version=lambda *a: 'Ren\'Py 8')
        b = dict(SAFE); b['open'] = self._open; b['__import__'] = self._import
        ident = lambda s, *a, **k: s
        self.env = {'__builtins__': b, '__name__': 'store', '_cds_fmt': _cds_fmt, '_cds_op': _cds_op, '_cds_meth': _cds_meth, '_cds_fspec': _cds_fspec, 'renpy': rp, 'config': cfg,
                    'persistent': Lenient(), '_preferences': Lenient(language=None), 'preferences': Lenient(language=None),
                    '_': ident, '__': ident, '_p': ident, '_noop': lambda s, *a, **k: s, 'store': None}
        self.os = NS(path=NS(join=posixpath.join, basename=posixpath.basename, dirname=posixpath.dirname,
                             splitext=posixpath.splitext, sep='/', exists=lambda p: self._rel(p) is not None and read_file(self._rel(p)) is not None),
                     environ={}, sep='/', name='posix')

    # --- renpy mock
    def _register(self, name, **kw): self.registry[tuple(name.split())] = kw
    def _show(self, name, *a, **k): self.calls.append((name, a, {x: v for x, v in k.items() if not x.startswith('_')}))
    def _rel(self, p):
        p = posixpath.normpath(str(p))
        if p.startswith('/game/'): return p[6:]
        if p.startswith('game/'): return p[5:]
        return None if p.startswith(('/', '..')) else p
    def _open_b(self, fn):
        rel = self._rel(fn); d = self.read_file(rel) if rel else None
        if d is None: raise IOError('no such game file: %s' % fn)
        return io.BytesIO(d)
    def _open(self, fn, mode='r', *a, **k):
        if any(c in mode for c in 'wax+'): raise Skip('open for writing')
        d = self._open_b(fn).read()
        return io.BytesIO(d) if 'b' in mode else io.StringIO(d.decode('utf-8', 'replace'))
    def _import(self, name, globals=None, locals=None, fromlist=(), level=0):
        top = name.split('.')[0]
        if top == 're': return _re
        if top == 'os': return self.os
        if top == 'math': return _math
        if top == 'string': return _string
        if top == 'collections': return _coll
        if top == 'random':
            import random; r = random.Random(0)
            return NS(random=r.random, randint=r.randint, choice=r.choice, shuffle=r.shuffle, uniform=r.uniform, sample=r.sample)
        if name in self.mods: return self.mods[name]
        src = self.read_file(name.replace('.', '/') + '.py')
        if src is None: raise Skip('import ' + name)
        env = dict(self.env); env['__name__'] = name
        self.exec_src(src.decode('utf-8', 'replace'), env, '%s.py' % name)
        m = NS(**{k: v for k, v in env.items() if not k.startswith('_') and k not in self.env})
        self.mods[name] = m; return m

    # --- running
    def _timed(self, fn, *a):
        if getattr(self, '_in_timed', False): return fn(*a)    # nested (a game module imported mid-statement): outer timer covers it
        if self.used > self.budget: raise Skip('sandbox time budget used up')
        self._in_timed = True
        armed = [True]
        def alarm(*_):
            if armed[0]: raise Timeout()
        import time; t = time.time()
        stop = start_alarm(alarm, 2.0, 0.25)     # repeats: a `finally:` loop after the first Timeout ends too
        try: return fn(*a)
        finally:
            armed[0] = False; self._in_timed = False
            stop(); self.used += time.time() - t

    def exec_src(self, src, env, where, hide=False):
        """run a block statement by statement; unsafe / failing statements are skipped (counted). -> statements run"""
        from pycompile import parse
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            tree = parse(src)
        if tree is None: self.errors['syntax'] += 1; return 0
        n = 0; loc = {} if hide else env
        for st in tree.body:
            try:
                m = check(ast.Module([st], []))
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore'); code = compile(ast.fix_missing_locations(m), '<cds %s>' % where, 'exec')
                self._timed(exec, code, env, loc); n += 1
            except (Unsafe, Skip, Timeout, Exception, RecursionError) as e:
                self.errors[type(e).__name__] += 1
        return n

    def call(self, fn, *a, **k):
        try: return True, self._timed(fn, *a, **k) if not k else self._timed(lambda: fn(*a, **k))
        except (Skip, Timeout, Exception, RecursionError) as e:
            self.errors[type(e).__name__] += 1; return False, e

# ----------------------------------------------------------------------------------------------- Lexer
class LexError(Exception): pass

WORD = re.compile(r'[a-zA-Z_ -�][0-9a-zA-Z_ -�]*')
class Lexer:
    """Ren'Py's renpy.lexer.Lexer, the part parse functions use: one logical line (text after the statement's name)
    plus its block (subblock_lexer)."""
    def __init__(self, lines, filename, init=False):
        self.lines = lines; self.i = -1; self.filename = filename; self.init = init; self.init_offset = 0
        self.text = ''; self.pos = 0; self.number = 0; self.block = []; self.subblock = []
        self.eob = False
    def _load(self, ln, text=None):
        self.text = ln.text if text is None else text; self.pos = 0; self.number = ln.no
        self.block = ln.kids; self.subblock = ln.kids
    def advance(self):
        self.i += 1
        if self.i >= len(self.lines): self.eob = True; return False
        self._load(self.lines[self.i]); return True
    def unadvance(self):
        self.i -= 1; self._load(self.lines[self.i]); self.pos = len(self.text)
    def skip_whitespace(self):
        while self.pos < len(self.text) and self.text[self.pos] in ' \t': self.pos += 1
    def match_regexp(self, rx):
        self.skip_whitespace()
        if self.pos >= len(self.text) and rx != '': return None
        m = re.compile(rx, re.DOTALL).match(self.text, self.pos)
        if not m: return None
        self.pos = m.end(); return m.group(0)
    def match(self, rx): return self.match_regexp(rx)
    def match_multiple(self, *rxs):
        old = self.pos; rv = []
        for r in rxs:
            m = self.match(r)
            if m is None: self.pos = old; return None
            rv.append(m)
        return tuple(rv)
    def keyword(self, word):
        old = self.pos
        if self.word() == word: return word
        self.pos = old; return ''
    def word(self): return self.match_regexp(WORD.pattern)
    def name(self):
        old = self.pos; w = self.word()
        if w in ('as', 'at', 'behind', 'call', 'expression', 'hide', 'if', 'in', 'image', 'init', 'jump', 'menu', 'onlayer',
                 'python', 'return', 'scene', 'set', 'show', 'with', 'while', 'zorder', 'transform'):
            self.pos = old; return None
        return w
    def image_name_component(self): return self.match_regexp(r'[-0-9a-zA-Z_ -�]+')
    def label_name(self, declare=False): return self.match_regexp(r'\.?[a-zA-Z_][0-9a-zA-Z_]*(\.[a-zA-Z_][0-9a-zA-Z_]*)?')
    def label_name_declare(self): return self.label_name(True)
    def dotted_name(self): return self.match_regexp(r'[a-zA-Z_][0-9a-zA-Z_]*(\.[a-zA-Z_][0-9a-zA-Z_]*)*')
    def integer(self): return self.match_regexp(r'(\+|\-)?\d+')
    def float(self): return self.match_regexp(r'(\+|\-)?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?')
    def hash(self): return self.match_regexp(r'#[0-9a-fA-F]+')
    def string(self):
        s = self.match_regexp(r'r?("([^\\"]|\\.)*"|\'([^\\\']|\\.)*\'|`([^\\`]|\\.)*`)')
        if s is None: return None
        raw = s[0] == 'r'; s = s[1 + raw:-1]
        if not raw:
            s = re.sub(r'\s*\n\s*', ' ', s)
            s = re.sub(r'\\(u[0-9a-fA-F]{1,4}|.)', lambda m: chr(int(m.group(1)[1:], 16)) if m.group(1)[0] == 'u' and len(m.group(1)) > 1 else {'n': '\n', 't': '\t'}.get(m.group(1), m.group(1)), s)
        return s
    def triple_string(self): return None
    def python_string(self): return self.string()
    def _python(self, stop):
        """a Python expression up to one of the stop characters at bracket depth 0 (or end of line)"""
        self.skip_whitespace(); t = self.text; i = self.pos; d = 0; q = None; start = i
        while i < len(t):
            c = t[i]
            if q:
                if c == '\\': i += 1
                elif c == q: q = None
            elif c in '"\'': q = c
            elif c in '([{': d += 1
            elif c in ')]}':
                if d == 0: break
                d -= 1
            elif d == 0 and (c in stop or (c == ':' and ':' in stop)): break
            i += 1
        s = t[start:i].strip()
        if not s: return None
        self.pos = i; return s
    def simple_expression(self, comma=False, operator=True, image=False):
        s = self.match_regexp(r'''(-|\+)?(\(.*?\)|\[.*?\]|"([^\\"]|\\.)*"|'([^\\']|\\.)*'|[\w.]+(\(.*?\)|\[.*?\])*)''')
        return s
    def expr(self, s, expr): return s
    def delimited_python(self, delim, expr=True): return self._python(delim)
    def python_expression(self): return self._python(':')
    def parenthesised_python(self):
        if self.match(r'\(') is None: return None
        s = self._python(''); self.require(r'\)'); return s
    def comma_expression(self): return self._python(':')
    def say_expression(self): return self.simple_expression()
    def rest(self):
        self.skip_whitespace(); s = self.text[self.pos:].strip(); self.pos = len(self.text); return s
    def rest_statement(self): return self.rest()
    def eol(self):
        self.skip_whitespace(); return self.pos >= len(self.text)
    def expect_eol(self):
        if not self.eol(): self.error('end of line expected.')
    def expect_noblock(self, stmt=''):
        if self.subblock: self.error('Line is followed by a block, despite not being allowed to have one.')
    def expect_block(self, stmt=''):
        if not self.subblock: self.error('%s expects a non-empty block.' % stmt)
    def has_block(self): return bool(self.subblock)
    def subblock_lexer(self, init=False): return Lexer(self.subblock, self.filename, init or self.init)
    def checkpoint(self): return (self.i, self.pos)
    def revert(self, state):
        i, pos = state
        if i != self.i: self.i = i; self._load(self.lines[i])
        self.pos = pos
    def get_location(self): return (self.filename, self.number)
    def require(self, thing, name=None):
        rv = thing() if callable(thing) else self.match(thing)
        if rv is None: self.error('expected %r not found.' % (name or thing))
        return rv
    def error(self, msg): raise LexError(msg)
    def deferred_error(self, queue, msg): pass
    def catch_error(self): return _NullCtx()
    def renpy_block(self, empty=False): raise Skip('renpy_block')
    def renpy_statement(self): raise Skip('renpy_statement')
    def python_block(self): raise Skip('python_block')
    def arguments(self): raise Skip('arguments')
    def set_global_label(self, l): pass

class _NullCtx:
    def __enter__(self): return self
    def __exit__(self, *a): return False

def plain(v, depth=0):
    """a value that can be written as a Python literal for the player"""
    if depth > 20: return False
    if v is None or isinstance(v, (bool, int, float, str)): return True
    if isinstance(v, (list, tuple, set)): return all(plain(x, depth + 1) for x in v)
    if isinstance(v, dict): return all(plain(k, depth + 1) and plain(x, depth + 1) for k, x in v.items())
    return False

def literal(v):
    if isinstance(v, set): v = sorted(v, key=repr)
    if isinstance(v, list): return '[%s]' % ', '.join(literal(x) for x in v)
    if isinstance(v, tuple): return '(%s)' % (', '.join(literal(x) for x in v) + (',' if len(v) == 1 else ''))
    if isinstance(v, dict): return '{%s}' % ', '.join('%s: %s' % (literal(k), literal(x)) for k, x in v.items())
    if isinstance(v, float) and v != v: return 'None'
    return repr(v)

# ----------------------------------------------------------------------------------------------- driver
RX_PY = re.compile(r'(?:init(?:\s+(-?\d+))?\s+)?python(\s+early)?\b(.*?):\s*$')

def init_blocks(trees):
    """[(prio, file, line no, early?, hide?, Line)] of python early / init python blocks"""
    out = []
    def rec(lines, fname, prio):
        for ln in lines:
            t = ln.text; m = RX_PY.match(t)
            if m and (t.startswith('init') or m.group(2) or prio is not None):
                rest = m.group(3) or ''
                p = -999 if m.group(2) else int(m.group(1)) if m.group(1) else (prio or 0)
                out.append((p, fname, ln.no, bool(m.group(2)), bool(re.search(r'\b(hide|in)\b', rest)), ln))
            elif re.match(r'init(\s+-?\d+)?\s*:', t):
                mm = re.match(r'init\s+(-?\d+)', t); rec(ln.kids, fname, int(mm.group(1)) if mm else 0)
    for f, tr in sorted(trees.items()): rec(tr, f, None)
    return out

SKIP_START = re.compile(r'(init\b|python\b|screen\b|transform\b|image\b|define\b|default\b|style\b|\$)')

def uses(trees, names):
    """every line that starts a registered statement: [(file, Line, name words)] in source order"""
    out = []
    def rec(lines, f):
        for ln in lines:
            n = None
            if not SKIP_START.match(ln.text):
                w = re.findall(r'[A-Za-z_]\w*|:|\S', ln.text)
                n = next((x for x in names if tuple(w[:len(x)]) == x), None)
            if n is not None: out.append((f, ln, n))
            if not re.match(r'(init\s+)?(python|screen)\b', ln.text): rec(ln.kids, f)
    for f, tr in sorted(trees.items()): rec(tr, f)
    return out

class Use:
    __slots__ = ('file', 'line', 'name', 'data', 'ok', 'code', 'why')

def after_name(text, name):
    """the statement's text after its name words (a block's ':' stays: parse functions match it)"""
    t = text
    for w in name:
        t = t.lstrip(); assert t.startswith(w); t = t[len(w):]
    return t.rstrip()

def fn_name(sb, f):
    n = getattr(f, '__name__', None)
    return n if n and sb.env.get(n) is f else None

def run(trees, srcs, read_file, list_files, names, report):
    """-> ({id(Line): Use}, memo {function name: [(arg dict, result)]}, Sandbox). report(kind, detail) for unsupported."""
    from pycompile import block_source
    sb = Sandbox(read_file, list_files)
    blocks = init_blocks(trees)
    for b in sorted([b for b in blocks if b[3]], key=lambda b: (b[1], b[2])):
        sb.exec_src(block_source(b[5].kids), sb.env, '%s:%d' % (b[1], b[2]), b[4])
    if not all(n in sb.registry for n in names):          # registered from init python (Ren'Py 7.3+ allows it)
        for b in blocks:
            if not b[3] and 'register_statement' in block_source(b[5].kids):
                sb.exec_src(block_source(b[5].kids), sb.env, '%s:%d' % (b[1], b[2]), b[4])
    names = sorted(sb.registry, key=len, reverse=True)
    if not names: return {}, {}, sb
    res = {}; order = []
    for f, ln, n in uses(trees, names):
        kw = sb.registry[n]; u = Use(); u.file, u.line, u.name, u.data, u.ok, u.code, u.why = f, ln, n, None, False, None, None
        res[id(ln)] = u; order.append(u)
        if kw.get('parse'):
            lx = Lexer([NS(text=after_name(ln.text, n), no=ln.no, kids=ln.kids)], 'game/' + f)
            lx.advance()
            ok, v = sb.call(kw['parse'], lx)
            if not ok: u.why = 'parse failed: %s %s' % (type(v).__name__, v); report('CDS parse failed', '%s: %s' % (' '.join(n), u.why)); continue
            u.data = v
        u.ok = True
    # init time: init python blocks and execute_init / init=True statements, by (priority, file, line)
    ev = [(b[0], b[1], b[2], 'b', b) for b in blocks if not b[3]]
    for u in order:
        kw = sb.registry[u.name]
        if u.ok and (kw.get('execute_init') or kw.get('init')):
            pr = kw.get('init_priority', 0)
            ev.append((pr if isinstance(pr, (int, float)) and not isinstance(pr, bool) else 0, u.file, u.line.no, 'u', u))
    for p, f, no, k, x in sorted(ev, key=lambda e: e[:3]):
        if k == 'b': sb.exec_src(block_source(x[5].kids), sb.env, '%s:%d' % (f, no), x[4]); continue
        kw = sb.registry[x.name]
        if kw.get('execute_init'): sb.call(kw['execute_init'], x.data)
        if kw.get('init') and kw.get('execute'): sb.call(kw['execute'], x.data)
    # run time: `$ execute(data)`, and a dry run of every execute for the screens it shows
    for u in order:
        kw = sb.registry[u.name]; ex = kw.get('execute')
        if not u.ok or not ex or kw.get('init'): continue
        en = fn_name(sb, ex)
        if en is None: u.why = 'execute is not a global function'; report('CDS execute', ' '.join(u.name) + ': ' + u.why); continue
        if not plain(u.data): u.why = 'parsed data is not plain data'; report('CDS execute', ' '.join(u.name) + ': ' + u.why); continue
        u.code = '$ %s(%s)' % (en, literal(u.data))
        sb.call(ex, u.data)
    return res, memo_cases(trees, sb), sb

RX_SCREEN = re.compile(r'screen\s+(\w+)\s*(\(.*\))?\s*:')

def _call_at(t, i):
    """source of the call whose '(' is at t[i] -> end index"""
    d = 0; q = None
    while i < len(t):
        c = t[i]
        if q:
            if c == '\\': i += 1
            elif c == q: q = None
        elif c in '"\'': q = c
        elif c in '([{': d += 1
        elif c in ')]}':
            d -= 1
            if d == 0: return i + 1
        i += 1
    return None

def memo_cases(trees, sb):
    """screens shown by the dry run -> calls of game functions inside them with arguments made of screen parameters
    and constants -> {fn name: [(bound arguments, result)]}"""
    shown = collections.defaultdict(list)
    for name, a, k in sb.calls:
        if isinstance(name, str): shown[name].append((a, k))
    if not shown: return {}
    funcs = {k: v for k, v in sb.env.items() if inspect.isfunction(v) and v.__globals__ is sb.env and not k.startswith('_')}
    screens = {}
    def rec(lines):
        for ln in lines:
            m = RX_SCREEN.match(ln.text)
            if m and m.group(1) in shown: screens[m.group(1)] = (m.group(2) or '()', ln)
            rec(ln.kids)
    for tr in trees.values(): rec(tr)
    from pycompile import block_source
    out = collections.defaultdict(dict)
    for sn, (params, ln) in screens.items():
        body = block_source(ln.kids)
        try:
            sig = check(ast.parse('def _scr%s: pass' % params)); env = {}
            sb._timed(exec, compile(ast.fix_missing_locations(sig), '<cds screen>', 'exec'), sb.env, env); scr = env['_scr']
        except (Skip, Timeout, Exception, RecursionError): continue
        calls = set()
        for fn in funcs:
            for m in re.finditer(r'(?<![\w.])%s\s*\(' % re.escape(fn), body):
                e = _call_at(body, m.end() - 1)
                if e: calls.add((fn, body[m.start():e]))
        for a, k in shown[sn]:
            try: bound = inspect.signature(scr).bind(*a, **k); bound.apply_defaults()
            except TypeError: continue
            for fn, src in calls:
                try: tree = check(ast.parse(src, mode='eval'))
                except (SyntaxError, Unsafe): continue
                call = tree.body
                loc = dict(bound.arguments)
                free = {n.id for n in ast.walk(call) if isinstance(n, ast.Name)} - set(loc) - set(sb.env) - set(SAFE)
                if free: continue
                try:
                    ev = lambda x: sb._timed(eval, compile(ast.fix_missing_locations(ast.Expression(x)), '<a>', 'eval'), sb.env, loc)
                    vals = [ev(x) for x in call.args]
                    kws = {x.arg: ev(x.value) for x in call.keywords if x.arg}
                    fb = inspect.signature(funcs[fn]).bind(*vals, **kws); fb.apply_defaults()
                except (Skip, Timeout, Exception, RecursionError): continue
                key = literal(dict(fb.arguments))
                if key in out[fn] or not plain(dict(fb.arguments)): continue
                ok, r = sb.call(funcs[fn], *fb.args, **fb.kwargs)
                if ok and plain(r): out[fn][key] = (dict(fb.arguments), r)
    return {fn: list(v.values()) for fn, v in out.items() if v}

def _eq(k, v):
    """k == v, cheapest test first: a list's length and first item before the list literal (no allocation unless
    everything else matched)"""
    if isinstance(v, list) and v and plain(v[0]) and not isinstance(v[0], (list, dict)):
        return 'len(%s) == %d and %s[0] == %s and %s == %s' % (k, len(v), k, literal(v[0]), k, literal(v))
    return '%s == %s' % (k, literal(v))

def memo_def(fd, cases):
    """FunctionDef with fd's parameters whose body returns each case's result for its argument values"""
    lines = ['def %s(%s):' % (fd.name, ', '.join(cases[0][0]))]
    for args, r in cases:
        cond = ' and '.join(_eq(k, v) for k, v in sorted(args.items(), key=lambda kv: isinstance(kv[1], (list, tuple, dict)))) or 'True'
        lines.append('    if %s:\n        return %s' % (cond, literal(r)))
    rs = [r for _, r in cases]
    import os
    miss = os.environ.get('CDS_MEMO_MISS')       # debugging: what an unmatched call returns (ARGS: its arguments)
    if miss == 'ARGS': miss = '=' + ' + " | " + '.join('str(%s)' % k for k in cases[0][0])
    lines.append('    return %s' % ((miss[1:] if miss.startswith('=') else repr(miss)) if miss else '""' if all(isinstance(r, str) for r in rs) else 'None'))
    nd = ast.parse('\n'.join(lines)).body[0]
    nd.args = fd.args
    return nd
