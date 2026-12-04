"""Python blocks -> native bytecode (path A of docs/PYTHON.md).

`python:` blocks with control flow (if/elif/else, while, for over range()/lists, break/continue), tuple and
augmented item assignment, game functions and Action classes used as screen actions. Leaf statements go through
convert.compile_python (the existing one-line subset); this module only adds structure. Nothing here runs game
code: it is all ast work on the PC.
"""
import ast, copy, re

cv = None                      # the convert module (set by convert.main, like screens.cv)

# ----------------------------------------------------------------------------------------------- source helpers
def block_source(lines, base=None):
    """Line tree (convert.blocks) -> indented Python source"""
    out = []
    def rec(ls):
        for ln in ls:
            out.append(' ' * (ln.ind - base) + ln.text)
            rec(ln.kids)
    if lines and base is None: base = lines[0].ind
    rec(lines)
    return '\n'.join(out)

PY2_FIX = [
    (re.compile(r'^(\s*)print\s+(?![\s(=])(.+)$', re.M), r'\1print(\2)'),        # print x  -> print(x)
    (re.compile(r'^(\s*)print\s*$', re.M), r'\1print()'),
    (re.compile(r'(except\s+[\w.]+)\s*,\s*(\w+)\s*:'), r'\1 as \2:'),           # except E, e:
    (re.compile(r'<>'), '!='),
    (re.compile(r'\b[uU][rR](["\'])'), r'r\1'),                                 # ur"..."
    (re.compile(r'(?<![\w.])0([0-7]+)\b'), r'0o\1'),                             # 0777
    (re.compile(r'\b(\d+)[lL]\b'), r'\1'),                                       # 10L
]

def parse(src):
    """ast.Module of a (possibly Python 2) block, or None"""
    try: return ast.parse(src)
    except SyntaxError: pass
    s = src
    for rx, rep in PY2_FIX: s = rx.sub(rep, s)
    try: return ast.parse(s)
    except SyntaxError: return None

class Py2Names(ast.NodeTransformer):
    """d.has_key(k) -> k in d; iteritems/itervalues/iterkeys -> items/values/keys; xrange -> range"""
    def visit_Call(self, n):
        self.generic_visit(n)
        if isinstance(n.func, ast.Attribute) and n.func.attr == 'has_key' and len(n.args) == 1:
            return ast.copy_location(ast.Compare(n.args[0], [ast.In()], [n.func.value]), n)
        if isinstance(n.func, ast.Attribute) and n.func.attr in ('iteritems', 'itervalues', 'iterkeys'):
            n.func.attr = n.func.attr[4:]
        if isinstance(n.func, ast.Name) and n.func.id == 'xrange': n.func.id = 'range'
        return n

# ----------------------------------------------------------------------------------------------- collect (init python)
def collect_block(ln):
    """init python / python early block: remember game functions and classes (ast) for inlining"""
    tree = parse(block_source(ln.kids))
    if tree is None: return
    tree = Py2Names().visit(tree)
    for st in tree.body:
        if isinstance(st, ast.FunctionDef): cv.G.pyfuncs[st.name] = st
        elif isinstance(st, ast.ClassDef): cv.G.pyclasses[st.name] = st

# ----------------------------------------------------------------------------------------------- compiler
class Ctx:
    def __init__(self, action=False, subst=None, locals_=None, fname=None):
        self.action = action            # inside a screen action subroutine (jumps leave called screens)
        self.subst = subst or {}        # name / self.attr -> ast expression
        self.locals = locals_ or {}     # local name -> mangled store name
        self.loops = []                 # [(continue pc or fixup list, break fixups)]
        self.ret = None                 # fixups of `return` (inlined functions)
        self.fname = fname

class Subst(ast.NodeTransformer):
    def __init__(self, ctx): self.ctx = ctx
    def visit_Attribute(self, n):
        if isinstance(n.value, ast.Name) and n.value.id == 'self' and ('self.' + n.attr) in self.ctx.subst:
            return self.ctx.subst['self.' + n.attr]
        self.generic_visit(n); return n
    def visit_Name(self, n):
        if n.id in self.ctx.locals: return ast.copy_location(ast.Name(self.ctx.locals[n.id], n.ctx), n)
        if isinstance(n.ctx, ast.Load) and n.id in self.ctx.subst: return self.ctx.subst[n.id]
        return n

def _src(n): return ast.unparse(ast.fix_missing_locations(n))

TMP = [0]
REPORTED = set()
def tmp_var(kind):
    TMP[0] += 1; return 'pyc__%s%d' % (kind, TMP[0])

def emit_jump_fix():
    cv.emit(cv.OP['JUMP']); at = len(cv.G.code); cv.emit(-1); return at

def leaf(st, ctx, src_line):
    """one simple statement through convert.compile_python (after rewrites); False when not compiled"""
    if isinstance(st, ast.AugAssign) and isinstance(st.target, ast.Subscript):     # x[k] += n -> x[k] = x[k] + n
        load = ast.Subscript(st.target.value, st.target.slice, ast.Load())
        st = ast.Assign([st.target], ast.BinOp(load, st.op, st.value))
    if isinstance(st, ast.Assign) and len(st.targets) > 1:                         # a = b = v
        ok = leaf(ast.Assign([st.targets[-1]], st.value), ctx, src_line)
        for t in st.targets[:-1]: ok = leaf(ast.Assign([t], ast.Name(_src(st.targets[-1]), ast.Load())), ctx, src_line) and ok
        return ok
    if isinstance(st, ast.Assign) and isinstance(st.targets[0], (ast.Tuple, ast.List)):   # a, b = x, y
        tg = st.targets[0].elts
        if isinstance(st.value, (ast.Tuple, ast.List)) and len(st.value.elts) == len(tg):
            tmps = [tmp_var('t') for _ in tg]; ok = True
            for t, v in zip(tmps, st.value.elts): ok = leaf(ast.Assign([ast.Name(t, ast.Store())], v), ctx, src_line) and ok
            for t, x in zip(tmps, tg): ok = leaf(ast.Assign([x], ast.Name(t, ast.Load())), ctx, src_line) and ok
            return ok
        tv = tmp_var('t'); ok = leaf(ast.Assign([ast.Name(tv, ast.Store())], st.value), ctx, src_line)
        for i, x in enumerate(tg):
            ok = leaf(ast.Assign([x], ast.Subscript(ast.Name(tv, ast.Load()), ast.Constant(i), ast.Load())), ctx, src_line) and ok
        return ok
    if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
        c = st.value; fn = _src(c.func)
        if fn in ('renpy.jump', 'renpy.call') and c.args:
            if ctx.action: cv.emit(cv.OP['LEAVE'])
            a = c.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                cv.emit(cv.OP['JUMP' if fn == 'renpy.jump' else 'CALL']); cv.target(a.value); return True
            cv.emit(cv.OP['JUMPV'], cv.compile_expr(_src(a)), int(fn == 'renpy.call')); return True
        if fn == 'renpy.return_statement' or fn == 'renpy.end_interaction':
            return True
        if fn in ('renpy.show_screen', 'renpy.hide_screen', 'renpy.call_screen'):
            t = '$ ' + _src(c)
            r = cv.SCR.stmt('$', cv.lex(t), t)
            return bool(r)
        if fn == 'random.shuffle' or fn == 'renpy.random.shuffle':
            if c.args and isinstance(c.args[0], (ast.Name, ast.Attribute)):
                tgt = _src(c.args[0]); e = cv.compile_expr(tgt, extra=[cv.E_SHUFFLE])
                cv.emit(cv.OP['SET'], cv.var_id(tgt), e); return True
            return False
        if isinstance(c.func, ast.Name) and c.func.id in cv.G.pyfuncs:
            return inline_func(cv.G.pyfuncs[c.func.id], c.args, c.keywords, ctx)
    if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant): return True       # docstrings
    return cv.compile_python(_src(st), quiet=True)

def compile_stmts(body, ctx):
    ok = True
    for st in body:
        ok = compile_stmt(st, ctx) and ok
    return ok

def S(ctx, node):
    """node with the context's substitutions (a copy: function bodies are shared by every call site)"""
    return Subst(ctx).visit(copy.deepcopy(node)) if node is not None else None

def compile_stmt(st, ctx):
    OP = cv.OP; G = cv.G
    if isinstance(st, (ast.Pass, ast.Global, ast.Nonlocal)): return True
    if isinstance(st, (ast.Import, ast.ImportFrom)): return True             # modules come from the subset itself
    if isinstance(st, ast.If):
        cv.emit(OP['JMPF'], cv.compile_expr(_src(S(ctx, st.test)))); fix = len(G.code); cv.emit(-1)
        ok = compile_stmts(st.body, ctx)
        if st.orelse:
            end = emit_jump_fix(); G.code[fix] = len(G.code)
            ok = compile_stmts(st.orelse, ctx) and ok; G.code[end] = len(G.code)
        else: G.code[fix] = len(G.code)
        return ok
    if isinstance(st, ast.While):
        top = len(G.code); fix = None
        const = st.test.value if isinstance(st.test, ast.Constant) else None
        if not (const is True or const == 1):
            cv.emit(OP['JMPF'], cv.compile_expr(_src(S(ctx, st.test)))); fix = len(G.code); cv.emit(-1)
        brk = []; ctx.loops.append((top, brk))
        ok = compile_stmts(st.body, ctx)
        ctx.loops.pop()
        cv.emit(OP['JUMP'], top)
        if fix is not None: G.code[fix] = len(G.code)
        if st.orelse: ok = compile_stmts(st.orelse, ctx) and ok
        for b in brk: G.code[b] = len(G.code)
        return ok
    if isinstance(st, ast.For):
        return compile_for(st, ctx)
    if isinstance(st, (ast.Break, ast.Continue)):
        if not ctx.loops: cv.unsup('python break outside a loop'); return False
        top, brk = ctx.loops[-1]
        if isinstance(st, ast.Break): brk.append(emit_jump_fix())
        elif isinstance(top, list): top.append(emit_jump_fix())
        else: cv.emit(OP['JUMP'], top)
        return True
    if isinstance(st, ast.Return):
        if ctx.ret is None: return st.value is None
        if st.value is not None and ctx.fname:
            leaf(ast.Assign([ast.Name('pyc__ret_' + ctx.fname, ast.Store())], S(ctx, st.value)), ctx, '')
        ctx.ret.append(emit_jump_fix()); return True
    if isinstance(st, (ast.FunctionDef, ast.ClassDef)):
        (G.pyfuncs if isinstance(st, ast.FunctionDef) else G.pyclasses)[st.name] = st; return True
    if isinstance(st, ast.Try):
        ok = compile_stmts(st.body, ctx)          # no exceptions in the subset: the body runs, handlers never
        return compile_stmts(st.finalbody, ctx) and ok
    if isinstance(st, ast.With):
        return compile_stmts(st.body, ctx)
    st = S(ctx, st)
    ok = leaf(st, ctx, _src(st))
    if not ok:
        what = _src(st.value.func) if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) else type(st).__name__.lower()
        line = _src(st).split('\n')[0][:120]
        if ctx.fname is None or (ctx.fname, line) not in REPORTED:       # an inlined function: once, not per call
            REPORTED.add((ctx.fname, line)); cv.unsup('python ' + what + (' (in %s)' % ctx.fname if ctx.fname else ''), line)
    return ok

def compile_for(st, ctx):
    OP = cv.OP; G = cv.G
    tg = S(ctx, st.target)
    if not isinstance(tg, ast.Name): cv.unsup('python for target', _src(tg)); return False
    x = tg.id; it = S(ctx, st.iter); ok = True
    rng = isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id in ('range', 'xrange') and 1 <= len(it.args) <= 3
    if rng:
        a = it.args
        start, stop = (ast.Constant(0), a[0]) if len(a) == 1 else (a[0], a[1])
        step = a[2] if len(a) == 3 else ast.Constant(1)
        sv = step.value if isinstance(step, ast.Constant) else (-step.operand.value if isinstance(step, ast.UnaryOp) and isinstance(step.op, ast.USub) and isinstance(step.operand, ast.Constant) else None)
        if not isinstance(sv, int) or sv == 0: cv.unsup('python for range step', _src(it)); return False
        end = tmp_var('end')
        ok = leaf(ast.Assign([ast.Name(end, ast.Store())], stop), ctx, '') and ok
        ok = leaf(ast.Assign([ast.Name(x, ast.Store())], start), ctx, '') and ok
        top = len(G.code)
        cmp = ast.Lt() if sv > 0 else ast.Gt()
        cv.emit(OP['JMPF'], cv.compile_expr(_src(ast.Compare(ast.Name(x, ast.Load()), [cmp], [ast.Name(end, ast.Load())])))); fix = len(G.code); cv.emit(-1)
        cont = []; brk = []; ctx.loops.append((cont, brk))
        ok = compile_stmts(st.body, ctx) and ok
        ctx.loops.pop()
        for c in cont: G.code[c] = len(G.code)
        leaf(ast.AugAssign(ast.Name(x, ast.Store()), ast.Add(), ast.Constant(sv)), ctx, '')
        cv.emit(OP['JUMP'], top); G.code[fix] = len(G.code)
    else:
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and it.func.attr == 'keys' and not it.args: it = it.func.value
        lst = tmp_var('it'); idx = tmp_var('i')
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == 'enumerate':
            cv.unsup('python for enumerate', _src(it)); return False
        ok = leaf(ast.Assign([ast.Name(lst, ast.Store())], it), ctx, '') and ok     # a copy: the body may change the list
        ok = leaf(ast.Assign([ast.Name(idx, ast.Store())], ast.Constant(0)), ctx, '') and ok
        top = len(G.code)
        cv.emit(OP['JMPF'], cv.compile_expr('%s < len(%s)' % (idx, lst))); fix = len(G.code); cv.emit(-1)
        ok = leaf(ast.parse('%s = %s[%s]' % (x, lst, idx)).body[0], ctx, '') and ok
        cont = []; brk = []; ctx.loops.append((cont, brk))
        ok = compile_stmts(st.body, ctx) and ok
        ctx.loops.pop()
        for c in cont: G.code[c] = len(G.code)
        leaf(ast.parse('%s += 1' % idx).body[0], ctx, '')
        cv.emit(OP['JUMP'], top); G.code[fix] = len(G.code)
    if st.orelse: ok = compile_stmts(st.orelse, ctx) and ok
    for b in brk: G.code[b] = len(G.code)
    return ok

def assigned_names(body):
    """names a function body binds (its locals unless declared global)"""
    glob = set(); names = set()
    for n in ast.walk(ast.Module(body, [])):
        if isinstance(n, ast.Global): glob.update(n.names)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store): names.add(n.id)
    return names - glob

def inline_func(fd, args, keywords, ctx, action=None):
    """a game function's body compiled in place, arguments substituted (evaluated where they are used)"""
    if cv.G.inline_depth > 6: cv.unsup('python function call (too deep)', fd.name); return False
    params = [a.arg for a in fd.args.args]
    defaults = fd.args.defaults
    bind = {}
    for p, d in zip(params[len(params) - len(defaults):], defaults): bind[p] = d
    if params and params[0] == 'self' and action is not None: params = params[1:]
    for p, a in zip(params, args): bind[p] = a
    for k in keywords:
        if k.arg: bind[k.arg] = k.value
    loc = {}
    for n in assigned_names(fd.body): loc[n] = 'pyc__l_%s_%s' % (fd.name, n)
    sub = dict(ctx.subst); sub.update(action or {})
    c2 = Ctx(action=ctx.action, subst={}, locals_=loc, fname=fd.name)
    c2.ret = []
    ok = True
    for p in list(bind):                    # parameters the body assigns become locals, set from the argument
        if p in loc:
            ok = leaf(ast.Assign([ast.Name(loc[p], ast.Store())], S(ctx, bind.pop(p))), ctx, '') and ok
    c2.subst = {k: S(ctx, v) for k, v in bind.items()}
    c2.subst.update({k: S(ctx, v) for k, v in sub.items() if k.startswith('self.')})
    cv.G.inline_depth += 1
    start = len(cv.G.code)
    ok = compile_stmts(fd.body, c2) and ok
    cv.G.inline_depth -= 1
    for r in c2.ret: cv.G.code[r] = len(cv.G.code)
    if not ok and not ctx.action:
        del cv.G.code[start:]     # a statement-level call runs all of the function or none of it (half a library = junk);
    return ok                     # a screen action keeps what compiled (its jump is the way on)

# ----------------------------------------------------------------------------------------------- label python blocks
class Attempt:
    """compile something; on failure undo its code and its report lines (so a fallback can run instead)"""
    def __enter__(self):
        self.code = len(cv.G.code); self.log = cv.LOG.copy(); self.ex = dict(cv.EXAMPLES); self.rep = set(REPORTED); return self
    def undo(self):
        del cv.G.code[self.code:]; cv.LOG.clear(); cv.LOG.update(self.log); cv.EXAMPLES.clear(); cv.EXAMPLES.update(self.ex)
        REPORTED.clear(); REPORTED.update(self.rep)
    def __exit__(self, *a): return False

def python_block(ln, ctx_label):
    """`python:` inside a label -> native code (all of it), else the old line-by-line subset (as before: the block
    counts as compiled, failing lines are dropped and reported)"""
    tree = parse(block_source(ln.kids))
    if tree is not None:
        with Attempt() as at:
            if compile_stmts(Py2Names().visit(tree).body, Ctx()): return True
            at.undo()
    for k in cv.walk(ln.kids):
        if not cv.compile_python(k.text, quiet=True): cv.unsup('python block line', k.text)
    return True

def python_line(src):
    """a `$` line: the one-line subset first (unchanged output), then the structured compiler; when neither
    compiles it, the one-line subset's report is kept"""
    with Attempt() as at:
        if cv.compile_python(src, quiet=True): return True
        at.undo()
    tree = parse(src)
    if tree is not None:
        with Attempt() as at:
            if compile_stmts(Py2Names().visit(tree).body, Ctx()): return True
            at.undo()
    return cv.compile_python(src)

# ----------------------------------------------------------------------------------------------- screen actions
def class_action(name, call):
    """an Action subclass instance -> (self.attr bindings, __call__ FunctionDef) or None"""
    cd = cv.G.pyclasses.get(name)
    if cd is None: return None
    meth = {f.name: f for f in cd.body if isinstance(f, ast.FunctionDef)}
    if '__call__' not in meth: return None
    bind = {}
    init = meth.get('__init__')
    if init:
        ps = [a.arg for a in init.args.args][1:]
        vals = dict(zip(ps[len(ps) - len(init.args.defaults):], init.args.defaults))
        vals.update(zip(ps, call.args)); vals.update({k.arg: k.value for k in call.keywords if k.arg})
        for st in init.body:          # self.x = <param or expression of params>
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Attribute) \
                    and isinstance(st.targets[0].value, ast.Name) and st.targets[0].value.id == 'self':
                class P(ast.NodeTransformer):
                    def visit_Name(s, n): return vals.get(n.id, n) if isinstance(n.ctx, ast.Load) else n
                bind['self.' + st.targets[0].attr] = P().visit(copy.deepcopy(st.value))
            elif isinstance(st, (ast.Expr, ast.Pass)) or (isinstance(st, ast.Expr) and isinstance(st.value, ast.Call)):
                continue
    return bind, meth['__call__']

def action_sub(n):
    """screen action calling game code (Action subclass, Function(game_fn, ...)) -> code pc of a native
    subroutine (ends with ARET) or None"""
    fn = _src(n.func)
    if fn in cv.G.pyclasses:
        r = class_action(fn, n)
        if r is None: return None
        bind, body, args, kws = r[0], r[1], [], []
    elif fn == 'Function' and n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in cv.G.pyfuncs:
        bind, body, args, kws = None, cv.G.pyfuncs[n.args[0].id], n.args[1:], [k for k in n.keywords if not (k.arg or '').startswith('_')]
    else:
        return None
    G = cv.G
    skip = emit_jump_fix(); pc = len(G.code)
    before = cv.LOG.copy()
    ok = inline_func(body, args, kws, Ctx(action=True), action=bind if bind is not None else None)
    cv.emit(cv.OP['ARET'])
    G.code[skip] = len(G.code)
    if not ok: cv.unsup('screen: action partly compiled', fn)
    LAST_SUB[0] = pc
    return pc
LAST_SUB = [0]
