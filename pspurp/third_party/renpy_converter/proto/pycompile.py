"""Python blocks -> native bytecode (path A of docs/PYTHON.md).

`python:` blocks with control flow (if/elif/else, while, for over range()/lists, break/continue), tuple and
augmented item assignment, game functions and Action classes used as screen actions. Leaf statements go through
convert.compile_python (the existing one-line subset); this module only adds structure. Nothing here runs game
code: it is all ast work on the PC.
"""
import ast, copy, os, re, sys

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
    def visit_Attribute(self, n):          # store.persistent.x -> persistent.x (store.<name> alone stays: handled as a variable)
        self.generic_visit(n)
        v = n.value
        if isinstance(v, ast.Attribute) and isinstance(v.value, ast.Name) and v.value.id == 'store':
            n.value = ast.copy_location(ast.Name(v.attr, ast.Load()), v)
        return n
    def visit_Expr(self, n):               # setattr(store, "x", v) -> store.x = v
        self.generic_visit(n)
        c = n.value
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == 'setattr' and len(c.args) == 3 and not c.keywords \
                and isinstance(c.args[0], ast.Name) and c.args[0].id == 'store' and isinstance(c.args[1], ast.Constant) and isinstance(c.args[1].value, str):
            return ast.copy_location(ast.Assign([ast.Attribute(ast.Name('store', ast.Load()), c.args[1].value, ast.Store())], c.args[2]), n)
        return n
    def visit_Call(self, n):
        self.generic_visit(n)
        if isinstance(n.func, ast.Name) and n.func.id == 'getattr' and len(n.args) == 2 and not n.keywords and isinstance(n.args[0], ast.Name) \
                and n.args[0].id == 'store' and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str):
            return ast.copy_location(ast.Attribute(ast.Name('store', ast.Load()), n.args[1].value, ast.Load()), n)   # getattr(store, "x")
        if isinstance(n.func, ast.Attribute) and n.func.attr == 'has_key' and len(n.args) == 1:
            return ast.copy_location(ast.Compare(n.args[0], [ast.In()], [n.func.value]), n)
        if isinstance(n.func, ast.Attribute) and n.func.attr in ('iteritems', 'itervalues', 'iterkeys'):
            n.func.attr = n.func.attr[4:]
        if isinstance(n.func, ast.Name) and n.func.id == 'xrange': n.func.id = 'range'
        # one language on the PSP: translation lookups are the text itself
        fn = ast.unparse(n.func)
        if fn in ('renpy.translate_string', '_', '__', '_p') and len(n.args) == 1 and not n.keywords: return n.args[0]
        return n

# ----------------------------------------------------------------------------------------------- collect (init python)
BUILTIN_NAMES = {'_', '__', '_p', 'len', 'min', 'max', 'abs', 'int', 'str', 'float', 'bool', 'unicode', 'range', 'isinstance',
                 'hasattr', 'getattr', 'setattr', 'sorted', 'sum', 'any', 'all', 'print', 'round', 'enumerate', 'zip'}
ENGINE = set()          # classes from Ren'Py's own scripts (an APK's x-renpy/x-common): never compiled as game classes
def engine_file(f):
    p = '/'.join(c[2:] if c.startswith('x-') else c for c in (f or '').lower().split('/'))
    return p.startswith('renpy/') or '/renpy/common/' in p or p.startswith('common/')

def collect_block(ln):
    """init python / python early block: remember game functions and classes (ast) for inlining"""
    tree = parse(block_source(ln.kids))
    if tree is None: return
    tree = Py2Names().visit(tree)
    eng = engine_file(getattr(ln, 'file', ''))
    for st in tree.body:
        if isinstance(st, ast.FunctionDef):
            cv.G.pyfuncs[st.name] = st
            if eng: ENGINE.add(st.name)
        elif isinstance(st, ast.ClassDef):
            cv.G.pyclasses[st.name] = st
            if eng: ENGINE.add(st.name)

# ----------------------------------------------------------------------------------------------- compiler
class Ctx:
    def __init__(self, action=False, subst=None, locals_=None, fname=None):
        self.action = action            # inside a screen action subroutine (jumps leave called screens)
        self.subst = subst or {}        # name / self.attr -> ast expression
        self.locals = locals_ or {}     # local name -> mangled store name
        self.loops = []                 # [(continue pc or fixup list, break fixups)]
        self.ret = None                 # fixups of `return` (inlined functions)
        self.fname = fname
        self.sub = False                # compiling a subroutine body (return -> OP_PRET)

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

ACT_CTX = [False]
def call_in_new_context(c, ctx, src_line):
    """renpy.call_in_new_context("label", args...): the label's parameters are set (store variables, like `call
    label(args)`), then the label runs as a nested call and its `return` comes back here; the interaction (and the
    action running it) goes on. Labels that interact inside are not nested contexts on the player (they run inline)."""
    lbl = c.args[0].value
    pa = getattr(cv.G, 'label_params', {}).get(lbl)
    args = c.args[1:]; kw = {k.arg: k.value for k in c.keywords if k.arg}
    if pa is None and (args or kw):
        cv.unsup('call_in_new_context with arguments to a label without parameters', _src(c)[:100]); return False
    ok = True
    if pa is not None:
        names = [a.arg for a in pa.args]; dflt = [None] * (len(names) - len(pa.defaults)) + list(pa.defaults)
        tmps = []
        for i, nm in enumerate(names):              # all values first (an argument may read another parameter)
            v = args[i] if i < len(args) else kw.get(nm, dflt[i])
            if v is None: continue
            tv = tmp_var('t'); tmps.append((nm, tv))
            ok = leaf(ast.Assign([ast.Name(tv, ast.Store())], v), ctx, src_line) and ok
        for nm, tv in tmps:
            ok = leaf(ast.Assign([ast.Attribute(ast.Name('store', ast.Load()), nm, ast.Store())], ast.Name(tv, ast.Load())), ctx, src_line) and ok
    if not ok: return False
    cv.emit(cv.OP['CALL']); cv.target(lbl)
    return True

def leaf(st, ctx, src_line):
    """one simple statement through convert.compile_python (after rewrites); False when not compiled"""
    ACT_CTX[0] = bool(ctx.action)
    if isinstance(st, ast.AugAssign) and isinstance(st.target, ast.Subscript):     # x[k] += n -> x[k] = x[k] + n
        load = ast.Subscript(st.target.value, st.target.slice, ast.Load())
        st = ast.Assign([st.target], ast.BinOp(load, st.op, st.value))
    if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Attribute) \
            and isinstance(st.targets[0].value, ast.Name) and st.targets[0].value.id == 'store' and not is_local('store'):
        if not any(isinstance(x, ast.Name) and is_local(x.id) for x in ast.walk(st.value)):   # store.x = v: the global x
            before = cv.LOG.get('expression', 0); e = cv.compile_expr(_src(st.value))
            cv.emit(cv.OP['SET'], cv.var_id(st.targets[0].attr), e); return cv.LOG.get('expression', 0) == before
        out = []                                          # (v uses the function's locals)
        try: cv.emit_e(st.value, out)
        except Exception: return False
        out.append(cv.E_END); e = len(cv.G.exprs); cv.G.exprs.extend(out)
        cv.emit(cv.OP['SET'], cv.var_id(st.targets[0].attr), e); return True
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
    if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name) and is_disp_desc(st.value):
        return True             # a displayable built only to be measured (renpy.render reads it from the source)
    if isinstance(st, ast.Assign) and len(st.targets) == 1 and is_measure(st.value):
        r = measure_expr(st.value, ctx)
        if r is None: return False
        tv = tmp_var('m'); i = len(cv.G.exprs); cv.G.exprs.extend(r.code + [cv.E_END])
        cv.emit(cv.OP['SET'], cv.var_id(tv), i)               # [w, h] in a temporary, then the targets
        tg = st.targets[0]
        if isinstance(tg, (ast.Tuple, ast.List)):
            return all([leaf(ast.Assign([x], ast.Subscript(ast.Name(tv, ast.Load()), ast.Constant(k), ast.Load())), ctx, src_line) for k, x in enumerate(tg.elts)])
        return leaf(ast.Assign([tg], ast.Name(tv, ast.Load())), ctx, src_line)
    if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
        c = st.value; fn = _src(c.func)
        if CUR[0] is not None and fn in INTERACTIVE and not CUR[0].get('inter'):   # called inside expressions: no interactions
            cv.unsup('python interaction inside a function (%s)' % fn, _src(st)[:100]); return False
        if fn == 'renpy.run' and len(c.args) == 1:
            return run_actions(c.args[0], ctx)
        if fn == 'renpy.call_in_new_context' and c.args and isinstance(c.args[0], ast.Constant) and isinstance(c.args[0].value, str):
            return call_in_new_context(c, ctx, src_line)
        if fn in ('renpy.jump', 'renpy.call') and c.args:
            if ctx.action: cv.emit(cv.OP['LEAVE'])
            if CUR[0] is not None: cv.emit(cv.OP['FRCLR'])        # Ren'Py leaves the Python frames
            a = c.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                cv.emit(cv.OP['JUMP' if fn == 'renpy.jump' else 'CALL']); cv.target(a.value); return True
            cv.emit(cv.OP['JUMPV'], cv.compile_expr(_src(a)), int(fn == 'renpy.call')); return True
        if fn in ('renpy.return_statement', 'renpy.end_interaction', 'renpy.restart_interaction', 'renpy.retain_after_load'):
            return True               # screens are laid out again every frame; nothing to restart / retain
        if fn == 'renpy.say' and len(c.args) >= 2 and (CUR[0] is not None or not isinstance(c.args[1], ast.Constant)):
            return say_expr(c.args[0], c.args[1], no_interact(c))
        if isinstance(c.func, ast.Name) and is_char_name(c.func.id) and c.args and not is_local(c.func.id):
            return say_expr(c.func, c.args[0], no_interact(c))
        if fn in ('renpy.show_screen', 'renpy.hide_screen', 'renpy.call_screen'):
            t = '$ ' + _src(c); n0 = len(cv.G.code)
            r = cv.SCR.stmt('$', cv.lex(t), t)
            # a partly supported screen is still shown / called (its dropped parts are in the screen report)
            return bool(r) or (len(cv.G.code) > n0 and cv.G.code[n0] == cv.SCR.OP_SCREEN)
        if fn == 'random.shuffle' or fn == 'renpy.random.shuffle':
            if c.args and isinstance(c.args[0], (ast.Name, ast.Attribute)):
                tgt = _src(c.args[0]); e = cv.compile_expr(tgt, extra=[cv.E_SHUFFLE])
                cv.emit(cv.OP['SET'], cv.var_id(tgt), e); return True
            return False
        if isinstance(c.func, ast.Name) and c.func.id in cv.G.pyfuncs and c.func.id not in cv.G.pyclasses:
            if inline_func(cv.G.pyfuncs[c.func.id], c.args, c.keywords, ctx): return True
            return not ctx.action and call_stmt_sub(c, ctx)        # all of it or none inline -> a subroutine call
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
        if ctx.sub and ctx.ret is None:
            if st.value is None: cv.emit(OP['PRET'], -1); return True
            before = cv.LOG.get('expression', 0); e = cv.compile_expr(_src(S(ctx, st.value)))
            cv.emit(OP['PRET'], e); return cv.LOG.get('expression', 0) == before
        if ctx.ret is None: return st.value is None
        if st.value is not None and ctx.fname:
            leaf(ast.Assign([ast.Name('pyc__ret_' + ctx.fname, ast.Store())], S(ctx, st.value)), ctx, '')
        ctx.ret.append(emit_jump_fix()); return True
    if isinstance(st, ast.Raise):                      # raise renpy.IgnoreEvent() / errors: the function ends there
        if ctx.sub and ctx.ret is None: cv.emit(OP['PRET'], -1); return True
        if ctx.ret is not None: ctx.ret.append(emit_jump_fix()); return True
        cv.unsup('python raise'); return False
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
    it = S(ctx, st.iter); ok = True
    enum = None
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == 'enumerate' and len(it.args) == 1 \
            and isinstance(tg, ast.Tuple) and len(tg.elts) == 2 and isinstance(tg.elts[0], ast.Name):
        enum = tg.elts[0]; tg = tg.elts[1]; it = it.args[0]
    if not isinstance(tg, (ast.Name, ast.Tuple, ast.List)) or (isinstance(tg, (ast.Tuple, ast.List)) and not all(isinstance(x, ast.Name) for x in tg.elts)):
        cv.unsup('python for target', _src(tg)); return False
    x = tg.id if isinstance(tg, ast.Name) else tmp_var('x')
    rng = isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id in ('range', 'xrange') and 1 <= len(it.args) <= 3 and isinstance(tg, ast.Name) and enum is None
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
        lst = tmp_var('it'); idx = enum.id if enum is not None else tmp_var('i')
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == 'enumerate':
            cv.unsup('python for enumerate', _src(it)); return False
        # a copy (dict: its keys): the body may change the list
        ok = leaf(ast.Assign([ast.Name(lst, ast.Store())], ast.Call(ast.Name('list', ast.Load()), [it], [])), ctx, '') and ok
        ok = leaf(ast.Assign([ast.Name(idx, ast.Store())], ast.Constant(0)), ctx, '') and ok
        top = len(G.code)
        cv.emit(OP['JMPF'], cv.compile_expr('%s < len(%s)' % (idx, lst))); fix = len(G.code); cv.emit(-1)
        ok = leaf(ast.parse('%s = %s[%s]' % (x, lst, idx)).body[0], ctx, '') and ok
        if not isinstance(tg, ast.Name): ok = leaf(ast.Assign([tg], ast.Name(x, ast.Load())), ctx, '') and ok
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
    FD_STACK.append(fd)
    try: ok = compile_stmts(fd.body, c2) and ok
    finally: FD_STACK.pop()
    cv.G.inline_depth -= 1
    for r in c2.ret: cv.G.code[r] = len(cv.G.code)
    if not ok and not ctx.action:
        del cv.G.code[start:]     # a statement-level call runs all of the function or none of it (half a library = junk);
    return ok                     # a screen action keeps what compiled (its jump is the way on)

# ----------------------------------------------------------------------------------------------- label python blocks
class Attempt:
    """compile something; on failure undo its code and its report lines (so a fallback can run instead)"""
    def __enter__(self):
        self.code = len(cv.G.code); self.nfix = len(cv.G.fixups); self.log = cv.LOG.copy(); self.ex = dict(cv.EXAMPLES); self.rep = set(REPORTED)
        self.scr = (len(cv.SCR.IDS), len(cv.SCR.ACT), len(cv.SCR.JUMPFIX)); return self
    def undo(self):
        del cv.G.code[self.code:]; del cv.G.fixups[self.nfix:]; cv.LOG.clear(); cv.LOG.update(self.log); cv.EXAMPLES.clear(); cv.EXAMPLES.update(self.ex)
        REPORTED.clear(); REPORTED.update(self.rep)
        # screens compiled meanwhile had their action code in the dropped part: forget them (compiled again when used)
        ni, na, nj = self.scr
        for nm in [k for k, v in cv.SCR.IDS.items() if v >= ni]: del cv.SCR.IDS[nm]
        for k in [k for k in cv.SCR.DEFS if k >= ni]: del cv.SCR.DEFS[k]
        del cv.SCR.ACT[na:]; del cv.SCR.JUMPFIX[nj:]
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
            if os.environ.get('PYDBG'): print('PYDBG line %s | %s' % (src[:100], [(k, cv.EXAMPLES.get(k, '')[:120]) for k, v in cv.LOG.items() if at.log.get(k) != v][:6]))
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

def _body_expr(stmts, fail):
    """a method body made of `if c: ... return x` / `return x` -> one conditional expression (fail: not that shape)"""
    for i, st in enumerate(stmts):
        if isinstance(st, ast.Return): return st.value if st.value is not None else ast.Constant(None)
        if isinstance(st, ast.Pass) or (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)): continue
        if isinstance(st, ast.If):
            rest = stmts[i + 1:]
            return ast.IfExp(st.test, _body_expr(st.body + rest, fail), _body_expr(st.orelse + rest, fail))
        fail.append(st); return ast.Constant(None)
    return ast.Constant(None)

def action_state_src(src, meth):
    """Ren'Py Action.get_selected / get_sensitive of a screen action made of game Action subclasses -> expression
    source in the screen's scope (self.attr replaced by the bound constructor arguments), None when the game class
    doesn't define it or the method isn't a plain if/return body. Lists: selected = any, sensitive = all."""
    try: tree = ast.parse(src.strip(), mode='eval').body
    except SyntaxError: return None
    items = tree.elts if isinstance(tree, (ast.List, ast.Tuple)) else [tree]
    parts = []
    for n in items:
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)): continue
        name, fd = n.func.id, None
        seen = set()
        while name in cv.G.pyclasses and name not in seen and fd is None:     # the method, also from a game base class
            seen.add(name); cd = cv.G.pyclasses[name]
            fd = next((f for f in cd.body if isinstance(f, ast.FunctionDef) and f.name == meth), None)
            if fd is None: name = next((b.id for b in cd.bases if isinstance(b, ast.Name)), '')
        if fd is None: continue
        native = class_idx(n.func.id) is not None     # (a VM class: its method can also be called on a new object)
        r = class_action(n.func.id, n)               # self.x = constructor arguments
        bind = r[0] if r else {}
        fail = []
        e = _body_expr(copy.deepcopy(fd.body), fail)
        if fail:
            if native: parts.append('(%s).%s()' % (ast.unparse(n), meth)); continue
            return None
        class S(ast.NodeTransformer):
            def visit_Attribute(s, a):
                k = ast.unparse(a)
                if k in bind: return copy.deepcopy(bind[k])
                return s.generic_visit(a)
        e = S().visit(e)
        if any(isinstance(x, ast.Name) and x.id == 'self' for x in ast.walk(e)):
            if native: parts.append('(%s).%s()' % (ast.unparse(n), meth)); continue
            return None
        parts.append('(%s)' % ast.unparse(e))
    if not parts: return None
    return (' or ' if meth == 'get_selected' else ' and ').join(parts)

def action_sub(n):
    """screen action calling game code (Action subclass, Function(game_fn, ...), Function(obj.method, ...)) -> code
    pc of a native subroutine (ends with ARET) or None"""
    fn = _src(n.func)
    G = cv.G
    call = None
    if fn in cv.G.pyclasses and class_idx(fn) is None:
        r = class_action(fn, n)
        if r is None: return None
        bind, body, args, kws = r[0], r[1], [], []
    elif fn == 'Function' and n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in cv.G.pyfuncs:
        bind, body, args, kws = None, cv.G.pyfuncs[n.args[0].id], n.args[1:], [k for k in n.keywords if not (k.arg or '').startswith('_')]
        call = ast.Call(n.args[0], list(args), list(kws))
    elif fn in cv.G.pyclasses and class_idx(fn) is not None and find_method(fn, '__call__'):        # a plain game class with __call__: made, then called
        bind = body = None; call = ast.Call(ast.Attribute(n, '__call__', ast.Load()), [], [])
    elif isinstance(n.func, ast.Attribute) and n.func.attr in game_methods() and method_in_game('__call__'):
        bind = body = None; call = ast.Call(ast.Attribute(n, '__call__', ast.Load()), [], [])   # value.Toggle(): an action object, called
    elif fn == 'Function' and n.args and isinstance(n.args[0], ast.Attribute):
        bind = body = None; call = ast.Call(n.args[0], n.args[1:], [k for k in n.keywords if not (k.arg or '').startswith('_')])
    else:
        return None
    skip = emit_jump_fix(); pc = len(G.code)
    ok = False
    if body is not None:
        with Attempt() as at:
            ok = inline_func(body, args, kws, Ctx(action=True), action=bind if bind is not None else None)
            if not ok and call is not None: at.undo()
    if not ok and call is not None:              # a subroutine call (method, or a function the inliner can't take)
        out = []
        try: ok = emit_obj(call, out)
        except Exception: ok = False
        if ok:
            out.append(cv.E_END); i = len(G.exprs); G.exprs.extend(out); cv.emit(cv.OP['EVAL'], i)
        elif body is not None:
            ok = inline_func(body, args, kws, Ctx(action=True), action=bind)
    cv.emit(cv.OP['ARET'])
    G.code[skip] = len(G.code)
    if not ok: cv.unsup('screen: action partly compiled', fn)
    LAST_SUB[0] = pc
    return pc

_GM = []
def game_methods():
    if not _GM: _GM.append({st.name for cd in cv.G.pyclasses.values() for st in cd.body if isinstance(st, ast.FunctionDef)})
    return _GM[0]
LAST_SUB = [0]

# ----------------------------------------------------------------------------------------------- classes and objects
# Game classes become class records (PYC1 section), their methods and expression-level game functions subroutines
# (OP_PRET ends one; locals live in a call frame: E_LOC / OP_SETL). Lists, dicts and instances are heap objects in the
# player (pyobj.c); docs/PYTHON.md "Classes and objects".
DATA_BASES = {'object', 'NoRollback', 'renpy.store.object', 'store.object', 'python_object', 'RevertableObject',
              'renpy.python.RevertableObject', 'renpy.revertable.RevertableObject', 'renpy.store.NoRollback'}
ACTION_BASES = {'Action', 'renpy.ui.Action', 'ui.Action', 'store.Action', 'renpy.store.Action'}
def self_calls(cd):
    """a class body calling self.<its own method>(...) (needs a real instance, not the inlined __call__)"""
    meths = {f.name for f in cd.body if isinstance(f, ast.FunctionDef)}
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
               and n.func.value.id == 'self' and n.func.attr in meths for n in ast.walk(cd))
CHAR_BASES = {'Character', 'ADVCharacter', 'NVLCharacter', 'renpy.character.ADVCharacter', 'store.ADVCharacter'}
BUILTIN_METHODS = ['', 'append', 'pop', 'remove', 'index', 'count', 'insert', 'extend', 'get', 'keys', 'values', 'items',
                   'copy', 'clear', 'update', 'setdefault', 'add', 'discard', 'reverse', 'sort', 'startswith', 'endswith']
TYPES = {'int': 1, 'long': 1, 'str': 2, 'unicode': 2, 'basestring': 2, 'list': 3, 'tuple': 3, 'set': 3, 'dict': 4, 'float': 5, 'bool': 6}
# names whose dotted forms stay plain store variables (persistent.x, gui.x, ...), never objects
NAMESPACES = {'persistent', 'config', 'gui', 'style', 'preferences', '_preferences', 'renpy', 'build', 'achievement',
              'audio', 'im', 'ui', 'layeredimage', 'math', 'random', 'time', 'datetime', 'os', 're', 'store', 'director',
              'iap', 'updater', 'sys', 'copy', 'json', 'string', 'collections', 'itertools', 'functools', '_window'}
INTERACTIVE = {'renpy.pause', 'renpy.say', 'renpy.input', 'renpy.call_screen', 'renpy.jump', 'renpy.call',
               'renpy.with_statement', 'renpy.transition', 'renpy.movie_cutscene', 'renpy.display_menu', 'narrator'}

CLASSES = {}          # name -> record dict, or None (not compilable)
CLIST = []
SUBS = []             # dict(fd, name, cls, pc, np, nl, defaults, self_)
SUBKEY = {}
CUR = [None]          # the subroutine being compiled: {'locals': {name: slot}, 'cls': record or None}
INIT = []             # (order, var name, ast expr, persistent?) object-valued defaults / defines
INIT_SUBS = []        # (order, sub index) compiled init pieces
INIT_DONE = set()

def E(name): return getattr(cv, name)

def _root(n):
    while isinstance(n, ast.Attribute): n = n.value
    return n.id if isinstance(n, ast.Name) else None

def is_local(name): return CUR[0] is not None and name in CUR[0]['locals']

def class_idx(name, depth=0):
    """game class -> its class index (registers it and its methods); None when it is not plain data + methods"""
    if name in CLASSES: return CLASSES[name]['idx'] if CLASSES[name] else None
    cd = cv.G.pyclasses.get(name)
    if cd is None or depth > 16 or name in ENGINE: return None
    CLASSES[name] = None
    base = None; char = False
    for b in cd.bases:
        bn = ast.unparse(b)
        if bn in cv.G.pyclasses and bn != name:
            if class_idx(bn, depth + 1) is None: return None
            if base is None: base = bn
            if CLASSES[bn]['char']: char = True
        elif bn in CHAR_BASES: char = True
        elif bn in DATA_BASES: pass
        elif bn in ACTION_BASES and self_calls(cd): pass    # an Action whose code calls its own methods: a real object
        else: return None
    if cd.keywords: return None
    methods = {}; attrs = []
    for st in cd.body:
        if isinstance(st, ast.FunctionDef):
            decs = [ast.unparse(d) for d in st.decorator_list]
            if any(d.endswith(('.setter', '.deleter')) for d in decs): continue
            kind = 1 if 'property' in decs else 2 if ('staticmethod' in decs or 'classmethod' in decs) else 0
            if 'classmethod' in decs: st = copy.copy(st); st.args = copy.copy(st.args); st.args.args = st.args.args[1:]
            methods[st.name] = (st, kind)
        elif isinstance(st, ast.Assign) and all(isinstance(t, ast.Name) for t in st.targets):
            for t in st.targets: attrs.append((t.id, st.value))
        elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
            attrs.append((st.target.id, st.value))
    c = dict(idx=len(CLIST), name=name, base=base, methods=methods, attrs=attrs, char=char, subs={})
    CLASSES[name] = c; CLIST.append(c)
    for m, (fd, kind) in methods.items(): c['subs'][m] = sub_idx(('m', name, m), fd, c, kind)
    return c['idx']

def find_method(cname, meth):
    """(sub index, kind, class record) of a method through the base chain, or None"""
    while cname:
        c = CLASSES.get(cname)
        if not c: return None
        if meth in c['subs']: return c['subs'][meth], c['methods'][meth][1], c
        cname = c['base']
    return None

def sub_idx(key, fd, cls=None, kind=0):
    if key in SUBKEY: return SUBKEY[key]
    i = len(SUBS); SUBKEY[key] = i
    SUBS.append(dict(fd=fd, name='%s.%s' % (cls['name'], fd.name) if cls else fd.name, cls=cls, kind=kind, pc=None))
    return i

def func_sub(name):
    fd = cv.G.pyfuncs.get(name)
    return sub_idx(('f', name), fd) if fd is not None else None

FUNC_OK = {}
def func_ok(name):
    """a game function compiles as a subroutine with every statement (all or none, like the inliner: half a function
    computes junk); a dry run whose code, report lines and registrations are thrown away"""
    if name in FUNC_OK: return FUNC_OK[name]
    FUNC_OK[name] = True                      # (recursion: assumed fine while it is being checked)
    G = cv.G; fd = G.pyfuncs[name]
    snap = (G.code, len(G.exprs), list(G.vars), cv.LOG.copy(), dict(cv.EXAMPLES), set(REPORTED), len(SUBS), dict(SUBKEY),
            dict(CLASSES), len(CLIST), len(INIT), G.inline_depth, CUR[0], dict(FUNC_OK))
    G.code = []
    ok = True
    try:
        ps = params_of(fd) + ([fd.args.vararg.arg] if fd.args.vararg else []) + ([fd.args.kwarg.arg] if fd.args.kwarg else [])
        loc = {p: i for i, p in enumerate(ps)}
        for nm in sorted(assigned_names(fd.body)): loc.setdefault(nm, len(loc))
        CUR[0] = {'locals': loc, 'cls': None, 'inter': fd_interactive(fd, ('f', name))}; G.inline_depth = 0
        ctx = Ctx(fname=name); ctx.sub = True
        for st in Py2Names().visit(ast.Module(copy.deepcopy(fd.body), [])).body:
            if not compile_stmt(st, ctx):
                ok = False
                if os.environ.get('PYDBG'): print('PYDBG func %s: fails at %s | %s' % (name, _src(st)[:150].replace('\n', ' / '), [(k, cv.EXAMPLES.get(k, '')[:120]) for k, v in cv.LOG.items() if snap[3].get(k) != v]))
                break
    except Exception as e:
        ok = False
        if os.environ.get('PYDBG'): print('PYDBG func %s: %r' % (name, e))
    finally:
        G.code = snap[0]; del G.exprs[snap[1]:]
        for k in list(G.vars)[len(snap[2]):]: del G.vars[k]
        cv.LOG.clear(); cv.LOG.update(snap[3]); cv.EXAMPLES.clear(); cv.EXAMPLES.update(snap[4]); REPORTED.clear(); REPORTED.update(snap[5])
        del SUBS[snap[6]:]; SUBKEY.clear(); SUBKEY.update(snap[7]); CLASSES.clear(); CLASSES.update(snap[8]); del CLIST[snap[9]:]
        del INIT[snap[10]:]; G.inline_depth = snap[11]; CUR[0] = snap[12]
        FUNC_OK.clear(); FUNC_OK.update(snap[13])
    FUNC_OK[name] = ok
    return ok

def params_of(fd):
    a = fd.args
    return [x.arg for x in getattr(a, 'posonlyargs', [])] + [x.arg for x in a.args]

def order_args(fd, args, keywords, skip=0):
    """call arguments -> positional ast list in the def's parameter order; parameters after the last given one are
    left to the callee's defaults, gaps before it get the def's default expression (or None)"""
    allp = params_of(fd); ps = allp[skip:]; nd = len(fd.args.defaults)
    out = list(args[:len(ps)])
    kw = {k.arg: k.value for k in keywords if k.arg}
    last = len(out)
    for i in range(len(out), len(ps)):
        if ps[i] in kw: last = i + 1
    for i in range(len(out), last):
        if ps[i] in kw: out.append(kw[ps[i]])
        else:
            j = i + skip - (len(allp) - nd)
            out.append(fd.args.defaults[j] if 0 <= j < nd else ast.Constant(None))
    return out

def method_sig(meth):
    """a FunctionDef of some game class's method of that name (keyword arguments of obj.meth(k=v) calls)"""
    for c in CLIST:
        if meth in c['methods']: return c['methods'][meth][0]
    for cd in cv.G.pyclasses.values():
        for st in cd.body:
            if isinstance(st, ast.FunctionDef) and st.name == meth: return st
    return None

def recv_class(recv):
    """the game class a receiver expression is known to hold (self, a store object made by `Cls(...)`), or None"""
    if isinstance(recv, ast.Name) and recv.id == 'self' and CUR[0] is not None and CUR[0].get('cls'): return CUR[0]['cls']['name']
    if isinstance(recv, ast.Name) and not is_local(recv.id):
        src = cv.G.defines.get(recv.id)
        m = re.match(r'\s*([A-Za-z_]\w*)\(', src) if isinstance(src, str) else None
        if m and m.group(1) in cv.G.pyclasses and class_idx(m.group(1)) is not None: return m.group(1)
    return None

def enclosing_base():
    c = CUR[0] and CUR[0].get('cls')
    return c['base'] if c else None

def emit_obj(n, out):
    """object / call / attribute expressions (called by convert.emit_e); False when not one of them"""
    e = lambda x: cv.emit_e(x, out)
    if isinstance(n, ast.Name):
        if is_local(n.id): out += [E('E_LOC'), CUR[0]['locals'][n.id]]; return True
        if n.id in cv.G.pyclasses and class_idx(n.id) is not None: out += [E('E_CLASS'), class_idx(n.id)]; return True
        return False
    if isinstance(n, ast.Attribute):
        root = _root(n)
        if root == 'store' and isinstance(n.value, ast.Name):
            return emit_obj(ast.Name(n.attr, ast.Load()), out) or (out.extend([E('E_VAR'), cv.var_id(n.attr)]) or True)
        if root == 'store' and not is_local('store'):          # store.obj.attr: the store variable obj's attribute
            class _Strip(ast.NodeTransformer):
                def visit_Attribute(self, a):
                    if isinstance(a.value, ast.Name) and a.value.id == 'store': return ast.copy_location(ast.Name(a.attr, ast.Load()), a)
                    self.generic_visit(a); return a
            n2 = _Strip().visit(copy.deepcopy(n))
            return emit_obj(n2, out)
        if root == 'persistent' and isinstance(n.value, ast.Attribute) and not is_local(root):    # persistent.obj.attr
            e(n.value); out += [E('E_GETATTR'), cv.G.s(n.attr), cv.var_id(ast.unparse(n))]; return True
        if root in NAMESPACES and not is_local(root): return False
        sid = cv.G.s(n.attr)
        if root is not None and not is_local(root) and root != 'self' and not (root in cv.G.pyclasses and class_idx(root) is not None):
            fb = cv.var_id(ast.unparse(n))            # a dotted store name when the value is not an object
        else: fb = -1
        e(n.value); out += [E('E_GETATTR'), sid, fb]; return True
    if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice):
        s = n.slice
        if s.step is not None: raise ValueError
        e(n.value); e(s.lower if s.lower is not None else ast.Constant(0)); e(s.upper if s.upper is not None else ast.Constant(0))
        out += [E('E_SLICE'), (s.lower is not None) | (s.upper is not None) << 1]; return True
    if isinstance(n, ast.IfExp):                       # lazy: only the chosen branch runs
        e(n.test); out += [E('E_JF'), 0]; a = len(out) - 1
        e(n.body); out += [E('E_JMP'), 0]; b = len(out) - 1
        out[a] = len(out) - a - 1
        e(n.orelse); out[b] = len(out) - b - 1
        return True
    if not isinstance(n, ast.Call): return False
    top = STMT_TOP[0]; STMT_TOP[0] = False           # only the statement's own call may interact (OP_SCALL)
    f = n.func; fs = ast.unparse(f)
    def inter(si):                                   # (inside an expression it stays a nested call, as before)
        if top and call_interactive(si): SCALL[0] = True
    if isinstance(f, ast.Attribute) and f.attr == '__init__':     # Base.__init__(self, *a, **kw): the spread parts are dropped
        n = ast.Call(f, [a for a in n.args if not isinstance(a, ast.Starred)], [k for k in n.keywords if k.arg])
    if any(k.arg is None for k in n.keywords) or any(isinstance(a, ast.Starred) for a in n.args): return False
    if isinstance(f, ast.Name):
        nm = f.id
        if is_local(nm): return False
        if nm in cv.G.pyclasses and class_idx(nm) is not None:
            ci = class_idx(nm); r = find_method(nm, '__init__')
            args = order_args(r[2]['methods']['__init__'][0], n.args, n.keywords, skip=1) if r else []
            for a in args: e(a)
            out += [E('E_NEW'), ci, len(args), r[0] if r else -1]; return True
        if nm in ('list', 'tuple', 'set', 'dict') and len(n.args) == 1 and not n.keywords:
            e(n.args[0]); cv.G.fmt9 |= nm == 'dict'; out.append(E('E_COPY') if nm == 'dict' else E('E_LISTOF')); return True
        if nm in cv.G.pyfuncs and nm not in cv.G.pyclasses and nm not in ENGINE and nm not in BUILTIN_NAMES:
            if not func_ok(nm): raise ValueError
            si = func_sub(nm); args = order_args(cv.G.pyfuncs[nm], n.args, n.keywords)
            for a in args: e(a)
            inter(si)
            out += [E('E_CALL'), si, len(args)]; return True
        if nm in ('list', 'tuple', 'set', 'dict') and len(n.args) == 1 and not n.keywords:
            e(n.args[0]); cv.G.fmt9 |= nm == 'dict'; out.append(E('E_COPY') if nm == 'dict' else E('E_LISTOF')); return True
        if nm == 'isinstance' and len(n.args) == 2:
            ts = n.args[1].elts if isinstance(n.args[1], ast.Tuple) else [n.args[1]]
            for k, t in enumerate(ts):
                tn = ast.unparse(t)
                e(n.args[0])
                if tn in TYPES: out += [E('E_TYPEIS'), TYPES[tn]]
                elif tn in cv.G.pyclasses and class_idx(tn) is not None: out += [E('E_ISINST'), class_idx(tn)]
                elif tn in CHAR_BASES: out += [E('E_ISINST'), -1]
                else: raise ValueError
                if k: out += [cv.E_BIN, 13]
            return True
        if nm in ('hasattr', 'getattr') and len(n.args) in (2, 3) and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str):
            e(n.args[0]); sid = cv.G.s(n.args[1].value)
            if nm == 'hasattr': out += [E('E_HASATTR'), sid]
            elif len(n.args) == 3: e(n.args[2]); out += [E('E_GETATTRD'), sid]
            else: out += [E('E_GETATTR'), sid, -1]
            return True
        if nm == 'setattr' and len(n.args) == 3 and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str):
            e(n.args[0]); e(n.args[2]); out += [E('E_SETATTR'), cv.G.s(n.args[1].value), -1]; return True
        if nm == 'super': return False
        # obj(...) on a store variable holding a game object with __call__ (chat speakers: mc("text", channel=c))
        if nm in cv.G.decls and not is_char_name(nm) and nm not in BUILTIN_NAMES and method_in_game('__call__') \
                and not any(k.arg is None for k in n.keywords):
            return emit_obj(ast.Call(ast.Attribute(ast.Name(nm, ast.Load()), '__call__', ast.Load()), n.args, n.keywords), out) if not top \
                else (STMT_TOP.__setitem__(0, True) or emit_obj(ast.Call(ast.Attribute(ast.Name(nm, ast.Load()), '__call__', ast.Load()), n.args, n.keywords), out))
        return False
    if not isinstance(f, ast.Attribute): return False
    meth = f.attr
    # super().m(...) / super(C, self).m(...) / Base.m(self, ...): a static call into the base class
    recv = f.value
    if isinstance(recv, ast.Call) and isinstance(recv.func, ast.Name) and recv.func.id == 'super':
        base = enclosing_base(); cls = CUR[0] and CUR[0].get('cls')
        if cls is None: raise ValueError
        if base is None:
            if cls['char'] or meth == '__init__': out += [cv.E_INT, 0]; return True     # Character / object base: data only
            raise ValueError
        r = find_method(base, meth)
        if r is None: out += [cv.E_INT, 0]; return True
        e(ast.Name('self', ast.Load()))
        args = order_args(r[2]['methods'][meth][0], n.args, n.keywords, skip=1)
        for a in args: e(a)
        out += [E('E_CALL'), r[0], len(args) + 1]; return True
    rn = ast.unparse(recv)
    if rn in CHAR_BASES or rn in DATA_BASES:
        if meth == '__init__': out += [cv.E_INT, 0]; return True
        return False
    if isinstance(recv, ast.Name) and recv.id in cv.G.pyclasses and not is_local(recv.id) and class_idx(recv.id) is not None:
        r = find_method(recv.id, meth)
        if r is None: raise ValueError
        fd = r[2]['methods'][meth][0]
        args = order_args(fd, n.args, n.keywords)
        for a in args: e(a)
        inter(r[0])
        out += [E('E_CALL'), r[0], len(args)]; return True
    root = _root(recv)
    if root in NAMESPACES and not is_local(root) and not fs.startswith(('persistent.', 'store.')): return False
    if fs.startswith(('renpy.', 'config.', 'gui.')): return False
    if meth not in BUILTIN_METHODS and not method_in_game(meth): raise ValueError     # str.format, ...: not in the VM
    rc = recv_class(recv); r_ = find_method(rc, meth) if rc else None
    sig = r_[2]['methods'][meth][0] if r_ else method_sig(meth)
    args = order_args(sig, n.args, n.keywords, skip=1) if sig is not None and n.keywords else list(n.args)
    if n.keywords and sig is None: raise ValueError
    e(recv)
    for a in args: e(a)
    if top and method_in_game(meth) and meth_interactive(meth): SCALL[0] = True
    out += [E('E_MCALL'), cv.G.s(meth), len(args), BUILTIN_METHODS.index(meth) if meth in BUILTIN_METHODS else 0]
    return True

# ---- statements on objects (called by convert.compile_python before its own cases); None = not ours
def obj_stmt(st, src):
    OP = cv.OP
    def ex(node, extra=None):
        out = []; cv.emit_e(node, out); out += (extra or []) + [cv.E_END]
        i = len(cv.G.exprs); cv.G.exprs.extend(out); return i
    try:
        if isinstance(st, ast.AugAssign):
            tgt = st.target
            load = copy.deepcopy(tgt); load.ctx = ast.Load()
            if isinstance(tgt, ast.Name) and is_local(tgt.id) or isinstance(tgt, ast.Attribute) and obj_attr(tgt):
                return obj_stmt(ast.Assign([tgt], ast.BinOp(load, st.op, st.value)), src)
            return None
        if isinstance(st, ast.Assign) and len(st.targets) == 1:
            t = st.targets[0]
            if isinstance(t, ast.Name) and is_local(t.id):
                cv.emit(OP['SETL'], CUR[0]['locals'][t.id], ex(st.value)); return True
            if isinstance(t, ast.Attribute) and _root(t) == 'store' and isinstance(t.value, ast.Name):
                return obj_stmt(ast.Assign([ast.Name(t.attr, ast.Store())], st.value), src) or \
                    (cv.emit(OP['SET'], cv.var_id(t.attr), ex(st.value)) or True)
            if isinstance(t, ast.Attribute) and obj_attr(t):
                root = _root(t)
                fb = cv.var_id(ast.unparse(t)) if root and not is_local(root) and root != 'self' and not (root in cv.G.pyclasses and class_idx(root) is not None) else -1
                out = []; cv.emit_e(t.value, out); cv.emit_e(st.value, out); out += [E('E_SETATTR'), cv.G.s(t.attr), fb, cv.E_END]
                i = len(cv.G.exprs); cv.G.exprs.extend(out); cv.emit(OP['EVAL'], i); pers_touch(t.value); return True
            if isinstance(t, ast.Subscript) and not isinstance(t.slice, ast.Slice) and not plain_global(t.value):
                out = []; cv.emit_e(t.value, out); cv.emit_e(t.slice, out); cv.emit_e(st.value, out); out += [cv.E_SETITEM, cv.E_END]
                i = len(cv.G.exprs); cv.G.exprs.extend(out); cv.emit(OP['EVAL'], i); pers_touch(t.value); return True
            return None
        if isinstance(st, ast.Delete) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Subscript):
            t = st.targets[0]
            out = []; cv.emit_e(t.value, out); cv.emit_e(t.slice, out); out += [E('E_MCALL'), cv.G.s('pop'), 1, BUILTIN_METHODS.index('pop'), cv.E_END]
            i = len(cv.G.exprs); cv.G.exprs.extend(out); cv.emit(OP['EVAL'], i); return True
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
            c = st.value; fn = ast.unparse(c.func)
            if fn in ('print', 'renpy.log') and len(c.args) <= 1:
                cv.emit(OP['LOG'], ex(c.args[0]) if c.args else -1); return True
            if fn == 'print' and not any(isinstance(a, ast.Starred) for a in c.args):     # print(a, b, ...): one line, ' '-joined
                parts = []
                for k_, a_ in enumerate(c.args):
                    if k_: parts.append(ast.Constant(' '))
                    o_ = []; emit_fmt_value(a_, 's', '', o_); parts.append(o_)
                out = []; emit_cat(parts, out); out.append(cv.E_END)
                i = len(cv.G.exprs); cv.G.exprs.extend(out); cv.emit(OP['LOG'], i); return True
            if isinstance(c.func, ast.Attribute):
                root = _root(c.func.value)
                if plain_global(c.func.value) and c.func.attr in ('append', 'add', 'remove', 'discard', 'clear') \
                        and not any(c.func.attr in cc['methods'] for cc in CLIST) and not method_in_game(c.func.attr):
                    return None              # the list-variable statement of compile_python (None -> a new list)
                if fn.startswith(('renpy.', 'config.', 'gui.', 'achievement.', 'random.')): return None
                if root in NAMESPACES and not is_local(root) and not fn.startswith(('persistent.', 'store.')): return None
            elif isinstance(c.func, ast.Name):
                if c.func.id in cv.G.pyfuncs or c.func.id in cv.G.funcs: return None    # the inliners first
                if c.func.id not in cv.G.pyclasses and c.func.id not in ('setattr', '_pspurp_focus') and not (
                        c.func.id in cv.G.decls and not is_char_name(c.func.id) and method_in_game('__call__')): return None
            out = []
            STMT_TOP[0] = not ACT_CTX[0]; SCALL[0] = False      # (screen actions never wait: calls stay nested)
            try:
                if not emit_more(c, out) and not emit_obj(c, out): return None
            finally: STMT_TOP[0] = False
            out.append(cv.E_END); i = len(cv.G.exprs); cv.G.exprs.extend(out); cv.emit(OP['SCALL' if SCALL[0] else 'EVAL'], i)
            if isinstance(c.func, ast.Attribute): pers_touch(c.func.value)
            return True
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        return False
    return None

def pers_touch(node):
    """a statement changed an object inside persistent.x: re-set persistent.x so persistent.bin is written"""
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        inner = node.func if isinstance(node, ast.Call) else node.value
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'persistent':
            v = cv.var_id('persistent.' + node.attr); i = len(cv.G.exprs); cv.G.exprs.extend([cv.E_VAR, v, cv.E_END])
            cv.emit(cv.OP['SET'], v, i); return
        node = inner

def speaker_character(cname, src):
    if cname in ENGINE: return None
    """`define r = ChatCharacter(id="r", name="Ronin", username_color="#de2814", ...)` used as a speaker: the
    Character(...) source that shows its lines with that name and colour (the class's own chat display is not run)"""
    try: call = ast.parse(src.strip(), mode='eval').body
    except SyntaxError: return None
    fd = None; c = cname
    while c in cv.G.pyclasses and fd is None:
        cd = cv.G.pyclasses[c]
        fd = next((st for st in cd.body if isinstance(st, ast.FunctionDef) and st.name == '__init__'), None)
        c = ast.unparse(cd.bases[0]) if cd.bases else None
    bound = {}
    if fd is not None:
        for p, a in zip(params_of(fd)[1:], call.args): bound[p] = a
    bound.update({k.arg: k.value for k in call.keywords if k.arg})
    nm = bound.get('name')
    if isinstance(nm, ast.Call) and ast.unparse(nm.func) in ('_', '__') and nm.args: nm = nm.args[0]
    if not (isinstance(nm, ast.Constant) and isinstance(nm.value, str)): return None
    out = 'Character(%r' % nm.value
    col = next((v for k, v in bound.items() if k.endswith('color') and isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value.startswith('#')), None)
    if col is not None: out += ', who_color=%r' % col.value
    return out + ')'

def speaker_arms(name, src):
    """a speaker object whose class __call__ dispatches on store state to Character attributes made in __init__
    (`if store.game_state == "interlude": self.nvl(what=text)`): [(condition source or None, Character source)]
    per arm whose body is one such call; arms that do something else are left out (they keep the plain
    speaker_character fallback). The object's own attributes in conditions read the object (name.attr)."""
    try: call = ast.parse(src.strip(), mode='eval').body
    except SyntaxError: return None
    if not isinstance(call, ast.Call): return None
    cname = ast.unparse(call.func); c = cname; fd = fc = None
    while c in cv.G.pyclasses and (fd is None or fc is None):
        cd = cv.G.pyclasses[c]
        for st in cd.body:
            if isinstance(st, ast.FunctionDef) and st.name == '__init__' and fd is None: fd = st
            if isinstance(st, ast.FunctionDef) and st.name == '__call__' and fc is None: fc = st
        c = ast.unparse(cd.bases[0]) if cd.bases else None
    if fd is None or fc is None: return None
    bound = {}
    for p, a in zip(params_of(fd)[1:], call.args): bound[p] = a
    bound.update({k.arg: k.value for k in call.keywords if k.arg})
    for a, d in zip(fd.args.args[len(fd.args.args) - len(fd.args.defaults):], fd.args.defaults): bound.setdefault(a.arg, d)
    def const(e):
        if isinstance(e, ast.Constant): return e.value
        if isinstance(e, ast.Name) and e.id in bound and isinstance(bound[e.id], ast.Constant): return bound[e.id].value
        raise KeyError
    attrs = {}
    class Sub(ast.NodeTransformer):        # __init__ parameters -> their constant arguments; self.x -> name.x
        def visit_Name(self, n):
            return ast.copy_location(bound[n.id], n) if n.id in bound and isinstance(bound[n.id], ast.Constant) else n
        def visit_Attribute(self, n):
            self.generic_visit(n)
            if isinstance(n.value, ast.Name) and n.value.id == 'self':
                return ast.copy_location(ast.Attribute(ast.Name(name, ast.Load()), n.attr, ast.Load()), n)
            return n
    def walk(body):
        for st in body:
            if isinstance(st, ast.If):
                try: walk(st.body if const(st.test) else st.orelse)
                except KeyError: pass
            elif isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Attribute) and \
                    ast.unparse(st.targets[0].value) == 'self' and isinstance(st.value, ast.Call) and ast.unparse(st.value.func) in ('Character', 'NVLCharacter', 'ADVCharacter'):
                attrs[st.targets[0].attr] = ast.unparse(Sub().visit(copy.deepcopy(st.value)))
    walk(fd.body)
    if not attrs: return None
    out = []
    def arm(cond, body):
        if len(body) == 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Call):
            f = body[0].value.func
            if isinstance(f, ast.Attribute) and ast.unparse(f.value) == 'self' and f.attr in attrs:
                out.append((cond, attrs[f.attr])); return True
        return False
    def chain(st, conds):
        if not isinstance(st, ast.If): return
        t = ast.unparse(Sub().visit(copy.deepcopy(st.test)))
        if len(st.body) == 1 and isinstance(st.body[0], ast.If): chain_in(st.body[0], [t] + conds)
        else: arm(' and '.join('(%s)' % x for x in conds + [t]), st.body)
        neg = conds + ['not (%s)' % t]
        if len(st.orelse) == 1 and isinstance(st.orelse[0], ast.If): chain(st.orelse[0], conds + ['not (%s)' % t])
        elif st.orelse: arm(' and '.join('(%s)' % x for x in neg), st.orelse)
    def chain_in(st, conds): chain(st, conds)
    for st in fc.body:
        if isinstance(st, ast.If): chain(st, [])
    return out or None

def method_in_game(m):
    return any(isinstance(st, ast.FunctionDef) and st.name == m for cd in cv.G.pyclasses.values() for st in cd.body)

def plain_global(n):
    """a store name / dotted store name (the list-variable statements and item assignment keep working on it)"""
    if isinstance(n, ast.Name): return not is_local(n.id)
    if isinstance(n, ast.Attribute): return _root(n) in NAMESPACES and _root(n) != 'store' and not is_local(_root(n))
    return False

def obj_attr(t):
    """an attribute target that is an object attribute (not persistent.x / config.x / _x.y ...)"""
    root = _root(t)
    if root and root.startswith('_') and not is_local(root): return False
    if root == 'persistent' and isinstance(t.value, ast.Attribute): return True
    return not (root in NAMESPACES and not is_local(root))

def call_stmt_sub(c, ctx):
    """statement-level call of a game function the inliner could not take: a subroutine call (OP_EVAL)"""
    if not (isinstance(c.func, ast.Name) and c.func.id in cv.G.pyfuncs): return False
    out = []
    STMT_TOP[0] = not ctx.action; SCALL[0] = False
    try:
        if not emit_obj(c, out): return False
    except ValueError:
        return False
    finally: STMT_TOP[0] = False
    out.append(cv.E_END); i = len(cv.G.exprs); cv.G.exprs.extend(out); cv.emit(cv.OP['SCALL' if SCALL[0] else 'EVAL'], i); return True

# ---- subroutine bodies (compiled after the script and the screens, appended to the code)
def compile_sub(si):
    s = SUBS[si]; fd = s['fd']
    ps = params_of(fd)
    if fd.args.vararg: ps = ps + [fd.args.vararg.arg]
    if fd.args.kwarg: ps = ps + [fd.args.kwarg.arg]
    loc = {p: i for i, p in enumerate(ps)}
    for nm in sorted(assigned_names(fd.body)):
        if nm not in loc: loc[nm] = len(loc)
    G = cv.G
    s['pc'] = len(G.code); s['np'] = len(params_of(fd)); s['nl'] = max(len(loc), 1)
    if len(loc) > 255: cv.unsup('python function with too many locals', s['name']); s['nl'] = 255
    s['defaults'] = [cv.compile_expr(_src(d)) for d in fd.args.defaults]
    prev = CUR[0]; CUR[0] = {'locals': loc, 'cls': s['cls'], 'inter': call_interactive(si)}
    ctx = Ctx(fname=s['name']); ctx.sub = True
    saved_depth = G.inline_depth; G.inline_depth = 0
    try:
        body = fd.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant): body = body[1:]
        FD_STACK.append(fd)
        for st in Py2Names().visit(ast.Module(body, [])).body: compile_stmt(st, ctx)
    finally:
        CUR[0] = prev; G.inline_depth = saved_depth
        if FD_STACK and FD_STACK[-1] is fd: FD_STACK.pop()
    s['nl'] = min(max(len(loc), 1), 255)              # comprehension variables became locals too
    cv.emit(cv.OP['PRET'], -1)

def init_expr(order, name, src, pers=False):
    """`default x = Cls(...)` / `define x = [obj, ...]`: set by the init subroutine (new game, load, boot); False when
    the expression is not one the VM can compute"""
    try: tree = Py2Names().visit(ast.parse(src.strip(), mode='eval').body)
    except SyntaxError: return False
    out = []
    try:
        cv.emit_e(tree, out)
    except Exception:
        return False
    INIT.append((order, name, tree, pers)); return True

def init_effects(blocks):
    """init python statements that are not assignments/defs but change game state (`Section("x")` whose __init__ appends
    self to a global list, `lst.append(...)`, for loops of those): one init piece per block, run in definition order by the
    init subroutine. The block's list/dict literal assignments are re-done first so the piece is idempotent (the init
    subroutine also runs after a load)."""
    G = cv.G
    for k, (order, ln) in enumerate(blocks):
        tree = parse(block_source(ln.kids))
        if tree is None: continue
        tree = Py2Names().visit(tree)
        plain = {t.id for st in tree.body if isinstance(st, ast.Assign) for t in st.targets if isinstance(t, ast.Name)}
        def root(f):
            while isinstance(f, ast.Attribute): f = f.value
            return f.id if isinstance(f, ast.Name) else None
        def plain_class(c, depth=0):   # a game data class (bases: object / other such classes), not a Displayable/engine one
            cd = G.pyclasses.get(c)
            if cd is None or depth > 8: return False
            return all((isinstance(b, ast.Name) and (b.id == 'object' or plain_class(b.id, depth + 1))) for b in cd.bases)
        def effect(st):
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
                f = st.value.func; r = root(f)
                if r is None or r in ENGINE: return False
                if isinstance(f, ast.Name): return plain_class(r)
                return isinstance(f, ast.Attribute) and f.attr in ('append', 'extend', 'insert', 'update') and r in plain
            if isinstance(st, ast.For): return bool(st.body) and all(effect(s) for s in st.body) and not st.orelse
            return False
        eff = [st for st in tree.body if effect(st)]
        if not eff: continue
        resets = [st for st in tree.body if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)
                  and isinstance(st.value, (ast.List, ast.Dict, ast.Set))]
        body = ([ast.Global([st.targets[0].id for st in resets])] if resets else []) + resets + eff
        fd = ast.FunctionDef('__init_block_%d' % k, ast.arguments([], [], None, [], [], None, []), body, [])
        ast.fix_missing_locations(fd)
        INIT_SUBS.append((order, sub_idx(('initblock', k), fd)))

def compile_pending():
    """compile every registered but uncompiled subroutine and init piece (they may register more)"""
    again = True
    while again:
        again = False
        for si in range(len(SUBS)):
            if SUBS[si]['pc'] is None: compile_sub(si); again = True
        for k, (order, name, tree, pers) in enumerate(INIT):
            if k in INIT_DONE: continue
            INIT_DONE.add(k); again = True
            fd = ast.FunctionDef('__init_%s' % name, ast.arguments([], [], None, [], [], None, []), [], [])
            si = len(SUBS); SUBS.append(dict(fd=fd, name='init ' + name, cls=None, kind=0, pc=len(cv.G.code), np=0, nl=1, defaults=[]))
            e = cv.compile_expr(_src(tree))
            if pers:
                cv.emit(cv.OP['JMPF'], cv.compile_expr('%s is None' % name)); fix = len(cv.G.code); cv.emit(-1)
                cv.emit(cv.OP['SET'], cv.var_id(name), e); cv.G.code[fix] = len(cv.G.code)
            else: cv.emit(cv.OP['SET'], cv.var_id(name), e)
            cv.emit(cv.OP['PRET'], -1)
            INIT_SUBS.append((order, si))

def finish():
    """PYC1 words: subroutines, classes, the init subroutine (calls every init piece in definition order)"""
    compile_pending()
    for c in CLIST: c['attr_exprs'] = [(cv.G.s(a), cv.compile_expr(_src(v))) for a, v in c['attrs']]
    compile_pending()
    init = -1
    if INIT_SUBS:
        init = len(SUBS); SUBS.append(dict(fd=None, name='init', cls=None, kind=0, pc=len(cv.G.code), np=0, nl=1, defaults=[]))
        for order, si in sorted(INIT_SUBS):
            cv.emit(cv.OP['EVAL'], _call_expr(si))
        cv.emit(cv.OP['PRET'], -1)
    w = [len(SUBS)]
    for s in SUBS:
        w += [s['pc'], s['np'], s['nl'], len(s['defaults']), cv.G.s(s['name'])] + s['defaults']
    w.append(len(CLIST))
    for c in CLIST:
        ms = [(cv.G.s(m), si, c['methods'][m][1]) for m, si in c['subs'].items()]
        w += [cv.G.s(c['name']), CLASSES[c['base']]['idx'] if c['base'] else -1, len(ms)] + [x for m in ms for x in m]
        w += [len(c['attr_exprs'])] + [x for a in c['attr_exprs'] for x in a]
    w.append(init)
    return w

def _call_expr(si):
    i = len(cv.G.exprs); cv.G.exprs.extend([E('E_CALL'), si, 0, cv.E_END]); return i

# ----------------------------------------------------------------------------------------------- round 2
# run-time strings (str/int/float, f-strings, .format, % at run time in the player), comprehensions and list
# builtins (any/all/sum/sorted/next/min/max/enumerate/zip/range), getattr/setattr with run-time names,
# renpy.run(<actions>), screen inputs (the InputValue prelude below), calls that interact (OP_SCALL)
STR_METHODS = ['lower', 'upper', 'capitalize', 'title', 'strip', 'lstrip', 'rstrip', 'replace', 'split', 'join', 'find',
               'rfind', 'isdigit', 'isalpha', 'isalnum', 'zfill', 'swapcase', 'isupper', 'islower', 'ljust', 'rjust',
               'center', 'splitlines', 'rsplit', 'isspace', 'casefold']
BUILTIN_METHODS += STR_METHODS
AGG = {'any': 1, 'all': 2, 'sum': 3, 'sorted': 4, 'reversed': 6, 'enumerate': 7, 'min': 9, 'max': 10}

SPEC_RE = re.compile(r'^(?:(.)?([<>=^]))?([+\- ])?(#)?(0)?(\d+)?(,)?(?:\.(\d+))?([bcdeEfFgGnosxX%])?$')
def c_format(spec):
    """Python format spec -> C printf format (None: not one the player can do, the value is printed plainly)"""
    m = SPEC_RE.match(spec)
    if not m: return None
    fill, align, sign, alt, zero, width, comma, prec, typ = m.groups()
    if comma or typ in ('b', 'n', '%') or align in ('^', '=') or (fill not in (None, ' ') and not (fill == '0' and align == '>')): return None
    f = '%' + ('-' if align == '<' else '') + (sign or '').strip() + ('#' if alt else '') + ('0' if zero or fill == '0' else '') + (width or '')
    if prec: f += '.' + prec
    return f + ({None: 's' if not prec else 'f', 's': 's'}.get(typ, typ))

def emit_fmt_value(val, conv, spec, out):
    cv.emit_e(val, out)
    if conv == 'r': out += [E('E_FMT'), cv.G.s('%r')]; return
    cf = c_format(spec) if spec else None
    if cf: out += [E('E_FMT'), cv.G.s(cf)]
    else: out.append(E('E_STROF'))

def emit_cat(parts, out):
    """parts: ast values, each made a string; one E_CAT"""
    if not parts: out += [cv.E_STR, cv.G.s('')]; return
    for p in parts:
        if isinstance(p, list): out.extend(p)
        else: cv.emit_e(p, out)
    if len(parts) > 1: out += [E('E_CAT'), len(parts)]
    elif not (isinstance(parts[0], ast.Constant) and isinstance(parts[0].value, str)): out.append(E('E_STROF'))

def format_call(fmt, args, kws, out):
    import string
    pieces = []; auto = 0; kw = {k.arg: k.value for k in kws if k.arg}
    if any(k.arg is None for k in kws) or any(isinstance(a, ast.Starred) for a in args): raise ValueError
    for lit, field, spec, conv in string.Formatter().parse(fmt):
        if lit: pieces.append(ast.Constant(lit))
        if field is None: continue
        m = re.match(r'^(\w*)(.*)$', field); base, rest = m.group(1), m.group(2)
        if base == '': base_v = args[auto]; auto += 1
        elif base.isdigit(): base_v = args[int(base)]
        else: base_v = kw[base]
        if rest:
            t = ast.parse('_pspurp_x' + re.sub(r'\[([A-Za-z_]\w*)\]', r'["\1"]', rest), mode='eval').body
            class Sub_(ast.NodeTransformer):
                def visit_Name(s, n): return base_v if n.id == '_pspurp_x' else n
            base_v = Sub_().visit(t)
        if spec and '{' in spec: raise ValueError
        o = []; emit_fmt_value(base_v, conv, spec, o); pieces.append(o)
    emit_cat(pieces, out)

class _Ren(ast.NodeTransformer):
    def __init__(self, m): self.m = m
    def visit_Name(self, n): return ast.copy_location(ast.Name(self.m[n.id], n.ctx), n) if n.id in self.m else n
    def visit_Lambda(self, n): return n

def comprehension(n, out):
    """[elt for x in it if c] / {k: v for ...} / generator: one generator, run in the expression (E_ITER loop)"""
    if len(n.generators) != 1 or n.generators[0].is_async: raise ValueError
    g = n.generators[0]
    names = [g.target.id] if isinstance(g.target, ast.Name) else [x.id for x in g.target.elts] if isinstance(g.target, (ast.Tuple, ast.List)) and all(isinstance(x, ast.Name) for x in g.target.elts) else None
    if names is None: raise ValueError
    TMP[0] += 1; ren = {nm: 'pyc__c%d_%s' % (TMP[0], nm) for nm in names}
    whole = 'pyc__c%d__' % TMP[0]
    def store(nm):
        if CUR[0] is not None:
            loc = CUR[0]['locals']
            if nm not in loc: loc[nm] = len(loc)
            return [E('E_STORE'), 1, loc[nm]]
        return [E('E_STORE'), 0, cv.var_id(nm)]
    def load(nm, o):
        if CUR[0] is not None: o += [E('E_LOC'), CUR[0]['locals'][nm]]
        else: o += [cv.E_VAR, cv.var_id(nm)]
    cv.emit_e(g.iter, out); out.append(E('E_LISTOF'))
    out += [cv.E_DICT if isinstance(n, ast.DictComp) else cv.E_LIST, 0, cv.E_INT, 0]
    top = len(out); out += [E('E_ITER'), 0]; fix_end = len(out) - 1
    if isinstance(g.target, ast.Name): out += store(ren[g.target.id])
    else:
        out += store(whole)
        for k, nm in enumerate(names):
            load(whole, out); out += [cv.E_INT, k, cv.E_INDEX]; out += store(ren[nm])
    R = _Ren(ren); skips = []
    for c in g.ifs:
        cv.emit_e(R.visit(copy.deepcopy(c)), out); out += [E('E_JF'), 0]; skips.append(len(out) - 1)
    if isinstance(n, ast.DictComp):
        cv.emit_e(R.visit(copy.deepcopy(n.key)), out); cv.emit_e(R.visit(copy.deepcopy(n.value)), out); out.append(E('E_CSET'))
    else:
        cv.emit_e(R.visit(copy.deepcopy(n.elt)), out); out.append(E('E_CAPPEND'))
    for s_ in skips: out[s_] = len(out) - s_ - 1
    out += [E('E_JMP'), 0]; out[-1] = top - len(out)
    out[fix_end] = len(out) - fix_end - 1
    out.append(E('E_CEND'))

def iter_list(node, out):
    """an iterable argument as a list value (generators / comprehensions run here)"""
    if isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        comprehension(node if not isinstance(node, ast.GeneratorExp) else ast.ListComp(node.elt, node.generators), out)
    else: cv.emit_e(node, out)

STMT_TOP = [False]; SCALL = [False]
def emit_more(n, out):
    """round-2 expression forms; True when emitted"""
    if isinstance(n, RawExpr): out.extend(n.code); return True
    if isinstance(n, ast.JoinedStr):
        parts = []
        for v in n.values:
            if isinstance(v, ast.Constant): parts.append(v)
            else:
                spec = ''
                if v.format_spec is not None:
                    if not all(isinstance(x, ast.Constant) for x in v.format_spec.values): raise ValueError
                    spec = ''.join(x.value for x in v.format_spec.values)
                o = []; emit_fmt_value(v.value, {115: 's', 114: 'r', 97: 'r'}.get(v.conversion), spec, o); parts.append(o)
        emit_cat(parts, out); return True
    if isinstance(n, (ast.ListComp, ast.SetComp, ast.DictComp)):
        comprehension(n, out); return True
    if isinstance(n, ast.GeneratorExp):
        comprehension(ast.ListComp(n.elt, n.generators), out); return True
    if not isinstance(n, ast.Call): return False
    f = n.func; fs = ast.unparse(f)
    if any(k.arg is None for k in n.keywords) or any(isinstance(a, ast.Starred) for a in n.args): return False
    if fs == 'ui.adjustment' and '_PspurpAdjustment' in cv.G.pyclasses:       # Ren'Py's Adjustment: a prelude class
        return emit_obj(ast.Call(ast.Name('_PspurpAdjustment', ast.Load()), n.args, n.keywords), out)
    kl = {k.arg: k.value for k in n.keywords}
    if isinstance(kl.get('key'), ast.Lambda) and set(kl) <= {'key', 'reverse'} and \
            ((isinstance(f, ast.Name) and f.id == 'sorted' and not is_local('sorted') and len(n.args) == 1) or
             (isinstance(f, ast.Attribute) and f.attr == 'sort' and not n.args)):
        lam = kl['key']; rv = kl.get('reverse', ast.Constant(False))
        if not isinstance(rv, ast.Constant) or len(lam.args.args) != 1 or lam.args.defaults: raise ValueError
        p = lam.args.args[0].arg; seq = n.args[0] if isinstance(f, ast.Name) else f.value
        pairs = ast.ListComp(ast.List([lam.body, ast.Name(p, ast.Load())], ast.Load()),
                             [ast.comprehension(ast.Name(p, ast.Store()), seq, [], 0)])
        if isinstance(f, ast.Attribute): cv.emit_e(seq, out)           # list.sort(key=...): sorted in place, None
        comprehension(pairs, out)
        out += [E('E_AGG'), (15 if isinstance(f, ast.Attribute) else 13) + bool(rv.value)]; return True
    fv_ = f.value if isinstance(f, ast.Attribute) else None
    if isinstance(fv_, ast.Call) and isinstance(fv_.func, ast.Name) and fv_.func.id in ('_', '__', '_p') and len(fv_.args) == 1: fv_ = fv_.args[0]
    if isinstance(f, ast.Attribute) and f.attr == 'format' and isinstance(fv_, ast.Constant) and isinstance(fv_.value, str):
        format_call(fv_.value, n.args, n.keywords, out); return True
    if not isinstance(f, ast.Name) or is_local(f.id) or f.id in cv.G.pyfuncs or f.id in cv.G.pyclasses: return False
    nm = f.id; a = n.args; kw = {k.arg: k.value for k in n.keywords}
    if nm in ('str', 'unicode') and len(a) == 1 and not kw: cv.emit_e(a[0], out); out.append(E('E_STROF')); return True
    if nm in ('str', 'unicode') and not a and not kw: out += [cv.E_STR, cv.G.s('')]; return True
    if nm in ('int', 'long') and len(a) == 1 and not kw: cv.emit_e(a[0], out); out.append(E('E_INTOF')); return True
    if nm == 'float' and len(a) == 1 and not kw: cv.emit_e(a[0], out); out.append(E('E_FLTOF')); return True
    if nm == 'bool' and len(a) == 1 and not kw: cv.emit_e(a[0], out); out += [cv.E_NOT, cv.E_NOT]; return True
    if nm == 'round' and len(a) == 1: cv.emit_e(ast.BinOp(a[0], ast.Add(), ast.Constant(0.5)), out); out.append(E('E_INTOF')); return True
    if nm in ('list', 'tuple', 'set') and len(a) == 1 and not kw and isinstance(a[0], (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        iter_list(a[0], out); return True
    if nm in ('any', 'all', 'sum', 'reversed', 'enumerate') and len(a) == 1 and not kw:
        iter_list(a[0], out); out += [E('E_AGG'), AGG[nm]]; return True
    if nm in ('min', 'max') and len(a) == 1 and not kw:
        iter_list(a[0], out); out += [E('E_AGG'), AGG[nm]]; return True
    if nm == 'sorted' and len(a) == 1 and set(kw) <= {'reverse'}:
        rv = kw.get('reverse'); rv = rv.value if isinstance(rv, ast.Constant) else (None if rv is not None else False)
        if rv is None: return False
        iter_list(a[0], out); out += [E('E_AGG'), 12 if rv else 4]; return True
    if nm == 'next' and 1 <= len(a) <= 2 and not kw:
        iter_list(a[0], out); cv.emit_e(a[1] if len(a) > 1 else ast.Constant(None), out); out += [E('E_AGG'), 5]; return True
    if nm == 'zip' and len(a) == 2 and not kw:
        iter_list(a[0], out); iter_list(a[1], out); out += [E('E_AGG'), 8]; return True
    if nm == 'range' and 1 <= len(a) <= 3 and not kw:
        args = [ast.Constant(0), a[0], ast.Constant(1)] if len(a) == 1 else [a[0], a[1], a[2] if len(a) > 2 else ast.Constant(1)]
        for x in args: cv.emit_e(x, out)
        out += [E('E_AGG'), 11]; return True
    if nm == 'eval' and len(a) == 1 and not kw:
        # eval("expr"): the expression itself; eval(name_string): the store variable of that name (a run-time
        # string: getattr(store, s))
        if isinstance(a[0], ast.Constant):
            if not isinstance(a[0].value, str): return False
            try: cv.emit_e(ast.parse(a[0].value.strip(), mode='eval').body, out); return True
            except SyntaxError: return False
        out += [cv.E_INT, 0]; cv.emit_e(a[0], out); out.append(E('E_GETATTRN')); return True
    if nm in ('getattr', 'setattr') and len(a) >= 2 and not (isinstance(a[1], ast.Constant) and isinstance(a[1].value, str)):
        cv.emit_e(a[0], out); cv.emit_e(a[1], out)
        if nm == 'setattr':
            if len(a) != 3: return False
            cv.emit_e(a[2], out); out.append(E('E_SETATTRN'))
        else: out.append(E('E_GETATTRN'))
        return True
    if nm == '_pspurp_focus' and len(a) == 2 and isinstance(a[1], ast.Constant):
        cv.emit_e(a[0], out); out += [E('E_INFOCUS'), a[1].value]; return True
    return False

def run_actions(arg, ctx):
    """renpy.run(x): screen actions built in code (SetScreenVariable, Hide, Show, Return, ...) run like a button's;
    game-class actions (__call__) are called"""
    items = arg.elts if isinstance(arg, (ast.List, ast.Tuple)) else [arg]
    for it in items:
        if isinstance(it, ast.Constant) and it.value is None: continue
        fn = ast.unparse(it.func) if isinstance(it, ast.Call) else None
        if fn and ((fn in cv.SCR.CODE_ACTIONS and fn not in cv.G.pyclasses) or
                   (fn in cv.G.pyclasses and class_idx(fn) is None)):      # (an Action subclass: its native action subroutine)
            off = cv.SCR.code_actions(S(ctx, it))       # (the function's arguments filled in: Scroll(vp_id, ...))
            if off is None: continue                     # nothing that runs on the PSP (Notify, NullAction ...)
            i = len(cv.G.exprs); cv.G.exprs.extend([E('E_RUNACT'), off, cv.E_END]); cv.emit(cv.OP['EVAL'], i)
            continue
        out = []
        try:
            if not emit_obj(ast.Call(ast.Attribute(it, '__call__', ast.Load()), [], []), out): return False
        except Exception:
            return False
        out.append(cv.E_END); i = len(cv.G.exprs); cv.G.exprs.extend(out); cv.emit(cv.OP['EVAL'], i)
    return True

# ---- calls that interact: a function / method whose body (or a game function it calls) says, pauses, calls a
# screen or jumps runs as a VM-level call (OP_SCALL) from a statement; inside an expression it stays unsupported
INTER_CALLS = {'renpy.pause', 'renpy.transition', 'renpy.say', 'renpy.input', 'renpy.call_screen', 'renpy.jump', 'renpy.call',
               'renpy.with_statement', 'renpy.movie_cutscene', 'renpy.display_menu', 'narrator'}
_INTER = {}
def is_char_name(nm):
    src = cv.G.defines.get(nm)
    return isinstance(src, str) and bool(re.match(r'\s*(Character|DynamicCharacter|ADVCharacter|NVLCharacter)\(', src))
def fd_interactive(fd, key):
    if key in _INTER: return _INTER[key]
    _INTER[key] = False
    r = False
    for nd in ast.walk(ast.Module(fd.body, [])):
        if r: break
        if not isinstance(nd, ast.Call): continue
        fn = ast.unparse(nd.func)
        if fn in INTER_CALLS: r = True
        elif isinstance(nd.func, ast.Name):
            nm = nd.func.id
            if is_char_name(nm): r = True
            elif nm in cv.G.pyfuncs and nm not in ENGINE: r = fd_interactive(cv.G.pyfuncs[nm], ('f', nm))
        elif isinstance(nd.func, ast.Attribute):
            r = meth_interactive(nd.func.attr)
    _INTER[key] = r
    return r
def meth_interactive(m):
    for cn, cd in cv.G.pyclasses.items():
        if cn in ENGINE: continue
        for st in cd.body:
            if isinstance(st, ast.FunctionDef) and st.name == m and fd_interactive(st, ('m', cn, m)): return True
    return False
def call_interactive(si):
    s = SUBS[si]
    return s.get('fd') is not None and fd_interactive(s['fd'], ('m', s['cls']['name'], s['fd'].name) if s.get('cls') else ('f', s['fd'].name))

# ---- the Ren'Py classes games subclass for screen inputs (FieldInputValue ...), compiled like game classes
PRELUDE = '''
class InputValue(object):
    default = True
    editable = True
    returnable = False
    def get_text(self):
        return ""
    def set_text(self, s):
        pass
    def enter(self):
        if self.returnable:
            renpy.run(Return(self.get_text()))
    def Enable(self):
        return _PspurpInputFocus(self, 1)
    def Disable(self):
        return _PspurpInputFocus(self, 0)
    def Toggle(self):
        return _PspurpInputFocus(self, 2)

class _PspurpInputFocus(object):
    def __init__(self, value, how):
        self.value = value
        self.how = how
    def __call__(self):
        if self.how == 1:
            _pspurp_focus(self.value, 1)
        elif self.how == 0:
            _pspurp_focus(self.value, 0)
        else:
            _pspurp_focus(self.value, 2)

class FieldInputValue(InputValue):
    def __init__(self, object, field, default=True, returnable=False):
        self.object = object
        self.field = field
        self.default = default
        self.returnable = returnable
    def get_text(self):
        return getattr(self.object, self.field)
    def set_text(self, s):
        setattr(self.object, self.field, s)

class VariableInputValue(InputValue):
    def __init__(self, variable, default=True, returnable=False):
        self.variable = variable
        self.default = default
        self.returnable = returnable
    def get_text(self):
        return getattr(store, self.variable)
    def set_text(self, s):
        setattr(store, self.variable, s)

class ScreenVariableInputValue(VariableInputValue):
    pass

class LocalVariableInputValue(VariableInputValue):
    pass

class DictInputValue(InputValue):
    def __init__(self, dict, key, default=True, returnable=False):
        self.dict = dict
        self.key = key
        self.default = default
        self.returnable = returnable
    def get_text(self):
        return self.dict[self.key]
    def set_text(self, s):
        self.dict[self.key] = s
'''
# Python's datetime module (date / datetime / timedelta) and Ren'Py's ui.adjustment(), compiled like game classes.
# Times are whole days (proleptic ordinals) + milliseconds of the day (the VM's floats are single precision).
PRELUDE_DT = '''
class timedelta(object):
    def __init__(self, days=0, seconds=0, microseconds=0, milliseconds=0, minutes=0, hours=0, weeks=0):
        ms = (seconds + minutes * 60 + hours * 3600) * 1000 + milliseconds + microseconds // 1000
        ms = int(ms + 0.5) if ms >= 0 else -int(0.5 - ms)
        d = int(days) + int(weeks) * 7 + ms // 86400000
        self._set(d, ms % 86400000)
    def _set(self, d, ms):
        self.days = d
        self._ms = ms
        self.seconds = ms // 1000
        self.microseconds = (ms % 1000) * 1000
    def total_seconds(self):
        return self.days * 86400.0 + self._ms / 1000.0
    def __add__(self, o):
        if isinstance(o, timedelta):
            return timedelta(days=self.days + o.days, milliseconds=self._ms + o._ms)
        return o.__add__(self)
    def __sub__(self, o):
        return timedelta(days=self.days - o.days, milliseconds=self._ms - o._ms)
    def __lt__(self, o):
        return self.days < o.days or (self.days == o.days and self._ms < o._ms)
    def __gt__(self, o):
        return o.__lt__(self)
    def __le__(self, o):
        return not o.__lt__(self)
    def __ge__(self, o):
        return not self.__lt__(o)
    def __str__(self):
        s = self._ms // 1000
        t = "%d:%02d:%02d" % (s // 3600, (s // 60) % 60, s % 60)
        if self.days:
            return "%d day%s, %s" % (self.days, "" if self.days == 1 or self.days == -1 else "s", t)
        return t

class date(object):
    _MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
    _DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    _DBM = [0, 0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    def __init__(self, year, month, day):
        self._ord = date._ymd2ord(year, month, day)
        self.year = year
        self.month = month
        self.day = day
    @staticmethod
    def _leap(y):
        return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    @staticmethod
    def _ymd2ord(y, m, d):
        y1 = y - 1
        n = y1 * 365 + y1 // 4 - y1 // 100 + y1 // 400 + date._DBM[m] + d
        if m > 2 and date._leap(y):
            n += 1
        return n
    @staticmethod
    def _ord2ymd(n):
        y = (n * 400) // 146097 + 1
        while date._ymd2ord(y, 1, 1) > n:
            y -= 1
        while date._ymd2ord(y + 1, 1, 1) <= n:
            y += 1
        m = 12
        while m > 1 and date._ymd2ord(y, m, 1) > n:
            m -= 1
        return [y, m, n - date._ymd2ord(y, m, 1) + 1]
    @staticmethod
    def _fromord(n):
        t = date._ord2ymd(n)
        return date(t[0], t[1], t[2])
    @staticmethod
    def today():
        return datetime.now().date()
    def toordinal(self):
        return self._ord
    def weekday(self):
        return (self._ord + 6) % 7
    def isoweekday(self):
        return (self._ord + 6) % 7 + 1
    def __add__(self, o):
        return date._fromord(self._ord + o.days)
    def __sub__(self, o):
        if isinstance(o, timedelta):
            return date._fromord(self._ord - o.days)
        return timedelta(days=self._ord - o._ord)
    def __lt__(self, o):
        return self._ord < o._ord
    def __gt__(self, o):
        return self._ord > o._ord
    def __le__(self, o):
        return self._ord <= o._ord
    def __ge__(self, o):
        return self._ord >= o._ord
    def strftime(self, fmt):
        return datetime._fmt(fmt, self.year, self.month, self.day, 0, 0, 0, self.weekday(), self._ord)
    def __str__(self):
        return "%04d-%02d-%02d" % (self.year, self.month, self.day)

class datetime(object):
    def __init__(self, year, month, day, hour=0, minute=0, second=0, microsecond=0):
        self._ord = date._ymd2ord(year, month, day)
        self._ms = ((hour * 60 + minute) * 60 + second) * 1000 + microsecond // 1000
        self.year = year
        self.month = month
        self.day = day
        self.hour = hour
        self.minute = minute
        self.second = second
        self.microsecond = (microsecond // 1000) * 1000
    @staticmethod
    def _make(o, ms):
        o = o + ms // 86400000
        ms = ms % 86400000
        t = date._ord2ymd(o)
        s = ms // 1000
        return datetime(t[0], t[1], t[2], s // 3600, (s // 60) % 60, s % 60, (ms % 1000) * 1000)
    @staticmethod
    def now():
        return datetime(2024, 1, 1)
    @staticmethod
    def today():
        return datetime.now()
    @staticmethod
    def fromtimestamp(t):
        s = int(t)
        return datetime._make(719163 + s // 86400, (s % 86400) * 1000)
    @staticmethod
    def _fmt(fmt, y, m, d, hh, mm, ss, wd, o):
        out = ""
        i = 0
        while i < len(fmt):
            c = fmt[i]
            if c != "%" or i + 1 >= len(fmt):
                out += c
                i += 1
                continue
            k = fmt[i + 1]
            i += 2
            if k == "Y":
                out += "%04d" % y
            elif k == "y":
                out += "%02d" % (y % 100)
            elif k == "m":
                out += "%02d" % m
            elif k == "d":
                out += "%02d" % d
            elif k == "H":
                out += "%02d" % hh
            elif k == "I":
                out += "%02d" % ((hh + 11) % 12 + 1)
            elif k == "p":
                out += "AM" if hh < 12 else "PM"
            elif k == "M":
                out += "%02d" % mm
            elif k == "S":
                out += "%02d" % ss
            elif k == "B":
                out += date._MONTHS[m - 1]
            elif k == "b":
                out += date._MONTHS[m - 1][:3]
            elif k == "A":
                out += date._DAYS[wd]
            elif k == "a":
                out += date._DAYS[wd][:3]
            elif k == "j":
                out += "%03d" % (o - date._ymd2ord(y, 1, 1) + 1)
            elif k == "%":
                out += "%"
            else:
                out += "%" + k
        return out
    @staticmethod
    def strptime(s, fmt):
        v = [1900, 1, 1, 0, 0, 0]
        pm = -1
        i = 0
        j = 0
        while i < len(fmt) and j <= len(s):
            c = fmt[i]
            if c != "%" or i + 1 >= len(fmt):
                i += 1
                j += 1
                continue
            k = fmt[i + 1]
            i += 2
            if k == "B" or k == "b":
                w = 0
                while w < 12:
                    nm = date._MONTHS[w]
                    if k == "b":
                        nm = nm[:3]
                    if s[j:j + len(nm)].lower() == nm.lower():
                        v[1] = w + 1
                        j += len(nm)
                        break
                    w += 1
                continue
            if k == "p":
                pm = 1 if s[j:j + 2].upper() == "PM" else 0
                j += 2
                continue
            mx = 4 if k == "Y" else 2
            e = j
            while e < len(s) and e - j < mx and s[e].isdigit():
                e += 1
            n = int(s[j:e]) if e > j else 0
            j = e
            if k == "Y":
                v[0] = n
            elif k == "y":
                v[0] = 2000 + n if n < 69 else 1900 + n
            elif k == "m":
                v[1] = n
            elif k == "d":
                v[2] = n
            elif k == "H" or k == "I":
                v[3] = n
            elif k == "M":
                v[4] = n
            elif k == "S":
                v[5] = n
        if pm == 1 and v[3] < 12:
            v[3] += 12
        if pm == 0 and v[3] == 12:
            v[3] = 0
        return datetime(v[0], v[1], v[2], v[3], v[4], v[5])
    def date(self):
        return date(self.year, self.month, self.day)
    def time(self):
        return self._ms
    def toordinal(self):
        return self._ord
    def weekday(self):
        return (self._ord + 6) % 7
    def timestamp(self):
        return (self._ord - 719163) * 86400.0 + self._ms / 1000.0
    def strftime(self, fmt):
        return datetime._fmt(fmt, self.year, self.month, self.day, self.hour, self.minute, self.second, self.weekday(), self._ord)
    def replace(self, year=None, month=None, day=None, hour=None, minute=None, second=None):
        return datetime(self.year if year is None else year, self.month if month is None else month, self.day if day is None else day,
                        self.hour if hour is None else hour, self.minute if minute is None else minute, self.second if second is None else second)
    def __add__(self, o):
        return datetime._make(self._ord + o.days, self._ms + o._ms)
    def __sub__(self, o):
        if isinstance(o, timedelta):
            return datetime._make(self._ord - o.days, self._ms - o._ms)
        return timedelta(days=self._ord - o._ord, milliseconds=self._ms - o._ms)
    def __lt__(self, o):
        return self._ord < o._ord or (self._ord == o._ord and self._ms < o._ms)
    def __gt__(self, o):
        return o.__lt__(self)
    def __le__(self, o):
        return not o.__lt__(self)
    def __ge__(self, o):
        return not self.__lt__(o)
    def __str__(self):
        return "%04d-%02d-%02d %02d:%02d:%02d" % (self.year, self.month, self.day, self.hour, self.minute, self.second)
'''
PRELUDE_ADJ = '''
class _PspurpAdjustment(object):
    def __init__(self, range=1, value=0, step=None, page=None, changed=None, adjustable=None, ranged=None, force_step=False):
        self.range = range
        self.value = value
        self.page = page if page is not None else 0
        self.step = step
        self.changed = changed
        self.adjustable = adjustable
        self.ranged = ranged
    def change(self, value):
        if value < 0:
            value = 0
        if value > self.range:
            value = self.range
        self.value = value
'''
# Ren'Py's menu items as the choice screen sees them: caption, action (returns the item's value), args / kwargs
PRELUDE_MENU = '''
class _PspurpChoiceReturn(object):
    def __init__(self, value, sensitive=True):
        self.value = value
        self.sensitive = sensitive
    def __call__(self):
        renpy.run(Return(self.value))
    def get_sensitive(self):
        return self.sensitive
    def get_selected(self):
        return False

class _PspurpMenuEntry(object):
    def __init__(self, caption, value, kwargs):
        self.caption = caption
        self.action = _PspurpChoiceReturn(value)
        self.chosen = False
        self.args = []
        self.kwargs = kwargs
    def __getitem__(self, i):
        if i == 0:
            return self.caption
        return self.action
'''
def add_prelude(srcs):
    """the prelude's classes the game uses (and does not define itself)"""
    text = '\n'.join(srcs.values())
    if re.search(r'\b(datetime|timedelta)\b', text) and re.search(r'\bimport\b[^\n]*\b(datetime|timedelta)\b', text):
        for st in ast.parse(PRELUDE_DT).body:
            if isinstance(st, ast.ClassDef) and st.name not in cv.G.pyclasses: cv.G.pyclasses[st.name] = st
    if re.search(r'^\s*screen\s+choice\s*\(\s*items\s*,', text, re.M) or \
            (re.search(r'^\s*screen\s+nvl\s*\(\s*dialogue\s*,\s*items\b', text, re.M) and re.search(r'\bmenu\s*\([^)]*\bnvl\s*=\s*True', text)):
        # a choice screen with more than items / NVL menus through the game's nvl screen
        for st in ast.parse(PRELUDE_MENU).body:
            if isinstance(st, ast.ClassDef) and st.name not in cv.G.pyclasses: cv.G.pyclasses[st.name] = st
    if re.search(r'\bui\.adjustment\(', text):
        for st in ast.parse(PRELUDE_ADJ).body:
            if isinstance(st, ast.ClassDef) and st.name not in cv.G.pyclasses: cv.G.pyclasses[st.name] = st
    if not re.search(r'\b(\w*InputValue)\b|\binput\b', text): return
    for st in ast.parse(PRELUDE).body:
        if isinstance(st, ast.ClassDef) and st.name not in cv.G.pyclasses: cv.G.pyclasses[st.name] = st

def no_interact(c):
    """who(what, interact=False): Ren'Py shows the say screen and goes on; the next interaction keeps it"""
    return any(k.arg == 'interact' and isinstance(k.value, ast.Constant) and k.value.value is False for k in c.keywords)

def say_expr(who, what, nw=False):
    """renpy.say(who, what) / char(what) with run-time text: the text is one interpolation of the expression"""
    wn = ast.unparse(who)
    if wn != 'None' and not (isinstance(who, ast.Name) and (is_char_name(wn) or wn in cv.G.defines)): return False
    try:
        out = []; cv.emit_e(what, out); out.append(cv.E_END)
    except Exception:
        return False
    i = len(cv.G.exprs); cv.G.exprs.extend(out)
    cid = cv.char_id(wn) if wn != 'None' else -1
    if nw: cv.emit(cv.OP['SAYNW'], cid, cv.G.s('\x01e%d\x02' % i))
    else: cv.emit(cv.OP['SAY'], cid, cv.G.s('\x01e%d\x02' % i), 0)
    return True


# ---- renpy.render(d, w, h, st, at).get_size(): games measure a displayable they describe in code (a VBox of
# TextButtons for a menu's height, a Text for a narration box). The description becomes a synthetic screen (screen
# language written from the constructor calls; list arguments `*[TextButton(c[0], ...) for c in items]` become a
# `for`), its free names are the screen's parameters, and the player measures it with the screen layout (E_MEASURE).
FD_STACK = []
class RawExpr(ast.expr):
    _fields = ()
    def __init__(self, code): super().__init__(); self.code = code
MEASURE_N = [0]
SL_KIDS = {'VBox': 'vbox', 'HBox': 'hbox', 'Fixed': 'fixed', 'Window': 'frame', 'Frame': None}
def is_measure(v):
    return (isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and v.func.attr == 'get_size' and not v.args and
            isinstance(v.func.value, ast.Call) and _src(v.func.value.func) == 'renpy.render' and v.func.value.args)
def _assign_of(fd, name):
    vals = [st.value for st in ast.walk(ast.Module(fd.body, [])) if isinstance(st, ast.Assign) and len(st.targets) == 1 and
            isinstance(st.targets[0], ast.Name) and st.targets[0].id == name] if fd is not None else []
    return vals[0] if len(vals) == 1 else None
SL_CTX = [None]
def _local_value(fd, name):
    """the expression a function local was assigned (inlined bodies: renamed pyc__l_<fn>_<name>), with the call
    site's substitutions"""
    if fd is None: return None
    pre = 'pyc__l_%s_' % fd.name
    v = _assign_of(fd, name[len(pre):] if name.startswith(pre) else name)
    return S(SL_CTX[0], v) if v is not None and SL_CTX[0] is not None else v
def _sl(node, fd, ind, out, used, loopv, depth=0):
    """screen-language lines for a displayable constructor expression; False when not describable"""
    pad = '    ' * ind
    if depth > 8: return False
    if isinstance(node, ast.Name) and node.id not in loopv:
        v = _local_value(fd, node.id)
        return v is not None and _sl(v, fd, ind, out, used, loopv, depth + 1)
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name): return False
    fn = node.func.id
    def props(skip=()):
        ps = []
        for k in node.keywords:
            if k.arg is None or k.arg in skip: return None
            ps.append('%s %s' % (k.arg, _src(k.value)))
            for x in ast.walk(k.value):
                if isinstance(x, ast.Name): used.add(x.id)
        return ' '.join(ps)
    if fn in ('Text', 'TextButton') and node.args:
        ps = props()
        if ps is None: return False
        for x in ast.walk(node.args[0]):
            if isinstance(x, ast.Name): used.add(x.id)
        out.append('%s%s %s %s' % (pad, 'text' if fn == 'Text' else 'textbutton', _src(node.args[0]), ps)); return True
    if fn in ('VBox', 'HBox', 'Fixed'):
        ps = props()
        if ps is None: return False
        out.append('%s%s:' % (pad, SL_KIDS[fn]))
        if ps: out.append('%s    %s' % (pad, ps))
        for a in node.args:
            if isinstance(a, ast.Starred):
                lc = a.value
                if isinstance(lc, ast.Name): lc = _local_value(fd, lc.id)
                if not (isinstance(lc, ast.ListComp) and len(lc.generators) == 1 and not lc.generators[0].ifs): return False
                g = lc.generators[0]
                for x in ast.walk(g.iter):
                    if isinstance(x, ast.Name): used.add(x.id)
                tv = {x.id for x in ast.walk(g.target) if isinstance(x, ast.Name)}
                out.append('%s    for %s in %s:' % (pad, _src(g.target), _src(g.iter)))
                if not _sl(lc.elt, fd, ind + 2, out, used, loopv | tv, depth + 1): return False
            elif not _sl(a, fd, ind + 1, out, used, loopv, depth + 1): return False
        return True
    return False
def measure_expr(v, ctx):
    """renpy.render(d, w, h, ...).get_size() -> RawExpr pushing [w, h] (E_MEASURE), None when not describable"""
    call = v.func.value; fd = FD_STACK[-1] if FD_STACK else None
    lines = []; used = set(); SL_CTX[0] = ctx
    if not _sl(call.args[0], fd, 1, lines, used, set()): return None
    params = set(params_of(fd)) | assigned_names(fd.body) if fd is not None else set()
    ps = sorted(n for n in used if n in params and n != 'self')
    MEASURE_N[0] += 1; name = '__pspurp_measure%d' % MEASURE_N[0]
    src = 'screen %s(%s):\n%s\n' % (name, ', '.join(ps), '\n'.join(lines))
    tree = cv.blocks(src, '<measure>')
    scr = next((l for l in cv.walk(tree) if l.text.startswith('screen ')), None)
    if scr is None: return None
    cv.SCR.SCREENS[name] = ('(%s)' % ', '.join(ps), scr)
    sid = cv.SCR.screen_id(name)
    if not cv.SCR.DEFS[sid].get('root'): return None
    out = []
    try:
        for p in ps: cv.emit_e(S(ctx, ast.Name(p, ast.Load())), out)
        for k, d in ((1, cv.G.screen_w), (2, cv.G.screen_h)):
            a = call.args[k] if len(call.args) > k else ast.Constant(d)
            if _src(a) in ('config.screen_width', 'config.screen_height'): a = ast.Constant(d)
            cv.emit_e(a, out)
    except Exception:
        return None
    out += [E('E_MEASURE'), sid, int(round(cv.geom()[0] * 10000)), len(ps)] + [cv.var_id(cv.SCR.mangle(name, p)) for p in ps]
    return RawExpr(out)

DISP_DESC = {'Text', 'TextButton', 'VBox', 'HBox', 'Fixed'}
def is_disp_desc(v):
    if isinstance(v, ast.ListComp): v = v.elt
    return isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in DISP_DESC and v.func.id not in cv.G.pyclasses
