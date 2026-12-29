"""config.layers set by init python code: a plain list, list operations, or the game's own function / class that builds it
(the mouse-parallax recipe many games share: `MouseParallax([(40, "farback"), (-20, "front")])` sorts its layers around master).
Only the statements the list depends on are taken out of that code and run in the CDS sandbox (cds.py), nothing else of it."""
import ast, re
import cds
from pycompile import block_source, parse
DEFAULT = ['master', 'transient', 'screens', 'overlay']
MUTATE = {'append', 'extend', 'insert', 'remove', 'pop', 'sort', 'reverse', 'clear', 'update', 'add', 'setdefault'}

class _Flat(ast.NodeTransformer):
    """config.layers -> layers_, self.x -> self_x: plain names, so that the sandbox needs no classes"""
    def __init__(self, me): self.me = me
    def visit_Attribute(self, n):
        if isinstance(n.value, ast.Name) and n.value.id == 'config' and n.attr == 'layers': return ast.copy_location(ast.Name('layers_', n.ctx), n)
        if self.me and isinstance(n.value, ast.Name) and n.value.id == self.me: return ast.copy_location(ast.Name('self_' + n.attr, n.ctx), n)
        return self.generic_visit(n)

def _names(n, ctx=None): return {x.id for x in ast.walk(n) if isinstance(x, ast.Name) and (ctx is None or isinstance(x.ctx, ctx))}
def _changes(st):
    """names a statement binds or changes in place"""
    out = _names(st, (ast.Store, ast.Del))
    for x in ast.walk(st):
        if isinstance(x, (ast.Subscript, ast.Attribute)) and isinstance(x.ctx, ast.Store): out |= _names(x.value)
        if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr in MUTATE and isinstance(x.func.value, ast.Name): out.add(x.func.value.id)
    return out
def _slice(body, want):
    """the statements of a body that `want` depends on"""
    keep = set(); want = set(want); ch = [set() if isinstance(st, (ast.FunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)) else _changes(st) for st in body]
    while True:
        new = [i for i, c in enumerate(ch) if i not in keep and c & want]
        if not new: return [body[i] for i in sorted(keep)]
        for i in new: keep.add(i); want |= _names(body[i])

def _sets(fd): return any(isinstance(x, ast.Name) and x.id == 'layers_' for x in ast.walk(fd)) and 'layers_' in set().union(*map(_changes, fd.body or [ast.Pass()]))

def init_code(trees):
    """the init python blocks and `$` lines of `init:` blocks as source, in the order they run"""
    out = []
    def rec(lines, f, prio):
        for ln in lines:
            m = cds.RX_PY.match(ln.text); i = re.match(r'init(?:\s+(-?\d+))?\s*:', ln.text)
            if m and (ln.text.startswith('init') or m.group(2) or prio is not None):
                if not re.search(r'\bin\b', m.group(3) or ''): out.append((-999 if m.group(2) else int(m.group(1) or prio or 0), f, ln.no, block_source(ln.kids)))
            elif i: rec(ln.kids, f, int(i.group(1) or 0))
            elif prio is not None and ln.text.startswith('$'): out.append((prio, f, ln.no, ln.text[1:].strip()))
            elif re.match(r'define\s+config\.layers\s*(=|\+=)', ln.text): out.append((prio or 0, f, ln.no, ln.text.split(None, 1)[1]))
    for f, tr in trees.items(): rec(tr, f, None)
    return [x[3] for x in sorted(out)]

def order(trees):
    """script files (name -> Lines) -> the layer names bottom to top, or None: not known"""
    trees = [t for t in map(parse, init_code(trees)) if t is not None]
    top = [st for t in trees for st in t.body]; makers = {}
    for st in top:
        fd = st if isinstance(st, ast.FunctionDef) else next((x for x in st.body if isinstance(x, ast.FunctionDef) and x.name == '__init__'), None) if isinstance(st, ast.ClassDef) else None
        if fd is None: continue
        a = [x.arg for x in fd.args.args]; me = a[0] if isinstance(st, ast.ClassDef) and a else None
        fd = _Flat(me).visit(fd)
        if _sets(fd): makers[st.name] = (fd, 1 if me else 0)
    main = [_Flat(None).visit(st) for st in top if not isinstance(st, (ast.FunctionDef, ast.ClassDef))]; steps = []; found = False
    for st in main:
        calls = [x for x in ast.walk(st) if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id in makers]
        if calls:           # the call, on its own: what it is given to or stored in doesn't matter
            if len(calls) > 1 or not isinstance(st, (ast.Expr, ast.Assign)): return None
            steps.append(ast.Assign([ast.Name('layers_', ast.Store())], calls[0])); found = True
        elif 'layers_' in _changes(st): steps.append(st); found = True
        else: steps.append(st)
    if not found: return None
    out = ast.Module([], [])
    for n, (fd, skip) in makers.items():
        args = fd.args; args.args = args.args[skip:]
        body = [ast.Global(['layers_'])] + _slice(fd.body, {'layers_'}) + [ast.Return(ast.Name('layers_', ast.Load()))]
        out.body.append(ast.FunctionDef(name=n, args=args, body=body, decorator_list=[], returns=None, type_params=[]))
    out.body += _slice(steps, {'layers_'})
    try: src = ast.unparse(ast.fix_missing_locations(out))
    except (ValueError, RecursionError): return None
    sb = cds.Sandbox(lambda f: None, lambda: [], budget=10.0)
    env = dict(sb.env); env['layers_'] = list(DEFAULT); n = sum(sb.errors.values()); sb.exec_src(src, env, 'config.layers')
    v = env.get('layers_')
    if sum(sb.errors.values()) != n or not isinstance(v, (list, tuple)) or len(v) > 200 or not all(isinstance(x, str) for x in v) or 'master' not in v: return None
    return list(v)
