#!/usr/bin/env python3
"""PSPURP Ren'Py survey analyzer.

analyze.py <extracted game root> <name> <workdir> <outjson>

Reads an extracted (untrusted) Ren'Py game WITHOUT running any of its code:
  * lists loose files and files inside .rpa archives (index unpickled with a
    restricted unpickler: builtins containers only),
  * copies .rpy/.rpyc out to <workdir>, decompiles .rpyc via unrpyc (which
    uses its own stub-class unpickler) in a subprocess with python -I,
  * scans the script text with regexes for features and classifies the game
    against the PSP subset player (FULL / MOSTLY / NO).
Run with `python3 -I` from a directory outside the game.
"""
import io, json, os, pickle, re, shutil, subprocess, sys, zlib
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
UNRPYC = os.path.join(HERE, '..', 'third_party', 'unrpyc', 'unrpyc.py')

IMG = {'.png', '.jpg', '.jpeg', '.webp', '.avif', '.gif', '.bmp', '.svg'}
AUD = {'.ogg', '.mp3', '.opus', '.wav', '.flac', '.m4a', '.aac'}
MOV = {'.webm', '.ogv', '.mpg', '.mpeg', '.mp4', '.avi', '.mkv', '.m2v'}
FNT = {'.ttf', '.otf', '.ttc', '.woff', '.woff2'}
L2D = {'.moc3', '.moc'}
STD_SCREENS = set('''say input choice quick_menu navigation main_menu game_menu about help save load
file_slots preferences history confirm skip_indicator notify nvl nvl_dialogue bubble keyboard_help
mouse_help gamepad_help yesno_prompt main_menu_screen file_picker load_save_slot ctc'''.split())


# ---------------------------------------------------------------- RPA reading
class _Restricted(pickle.Unpickler):
    def find_class(self, module, name):
        if (module, name) == ('_codecs', 'encode'):
            import codecs
            return codecs.encode
        raise pickle.UnpicklingError('blocked %s.%s' % (module, name))


def rpa_index(path):
    """Return {name: (offset, length, prefix_bytes)} or None (unknown format)."""
    with open(path, 'rb') as f:
        head = f.readline(200)
        try:
            parts = head.decode('latin1').split()
            if parts[0] == 'RPA-3.0':
                off, key = int(parts[1], 16), int(parts[2], 16)
            elif parts[0] == 'RPA-2.0':
                off, key = int(parts[1], 16), 0
            else:
                return None
            f.seek(off)
            raw = zlib.decompress(f.read())
        except Exception:
            return None
    idx = _Restricted(io.BytesIO(raw), encoding='latin1').load()
    out = {}
    for k, v in idx.items():
        if isinstance(k, bytes):
            k = k.decode('utf-8', 'replace')
        t = v[0]
        o, l = t[0] ^ key, t[1] ^ key
        pre = t[2] if len(t) > 2 else b''
        if isinstance(pre, str):
            pre = pre.encode('latin1')
        out[k] = (o, l, pre)
    return out


def rpa_read(path, ent, limit=None):
    o, l, pre = ent
    with open(path, 'rb') as f:
        f.seek(o)
        n = l - len(pre) if limit is None else max(0, min(l - len(pre), limit))
        return pre + f.read(n)


# ---------------------------------------------------------------- file listing
def strip_x(p):  # android apk assets prefix every component with "x-"
    return '/'.join(c[2:] if c.startswith('x-') else c for c in p.split('/'))


def find_gamedir(root):
    best = None
    for d, dirs, files in os.walk(root):
        b = os.path.basename(d)
        if b in ('game', 'x-game') and any(f.endswith(('.rpy', '.rpyc', '.rpa', '.rpyb'))
                                           or f.startswith('x-') for f in files):
            if best is None or len(d) < len(best):
                best = d
    return best


def renpy_version(root):
    for d, dirs, files in os.walk(root):
        for f in files:
            if f in ('vc_version.py', 'x-vc_version.py'):
                s = open(os.path.join(d, f), errors='replace').read()
                m = re.search(r"version\s*=\s*u?'([\d.]+)", s)
                if m:
                    return m.group(1)
            if f in ('__init__.py', 'x-__init__.py') and os.path.basename(d) in ('renpy', 'x-renpy'):
                s = open(os.path.join(d, f), errors='replace').read()
                m = re.search(r'version_tuple\s*=\s*\(([\d, ]+)', s)
                if m:
                    return '.'.join(x.strip() for x in m.group(1).split(',') if x.strip())
    for d, dirs, files in os.walk(root):  # written by the build: (major, minor, patch)
        for f in files:
            if f in ('script_version.txt', 'x-script_version.txt'):
                m = re.findall(r'\d+', open(os.path.join(d, f), errors='replace').read())
                if m:
                    return '.'.join(m[:3]) + ' (script_version.txt)'
    # fallback: scan log/traceback or binaries for a version string
    for d, dirs, files in os.walk(root):
        for f in files:
            if f in ('log.txt', 'traceback.txt', 'errors.txt'):
                m = re.search(r"Ren'Py (\d+\.\d+\.\d+)", open(os.path.join(d, f), errors='replace').read())
                if m:
                    return m.group(1)
    return None


def list_assets(gamedir, workdir):
    """Return list of (relpath, size, source) and copy scripts to workdir/scripts."""
    sdir = os.path.abspath(os.path.join(workdir, 'scripts'))
    os.makedirs(sdir, exist_ok=True)
    files, rpas = [], []
    for d, dirs, fs in os.walk(gamedir):
        for f in fs:
            full = os.path.join(d, f)
            rel = strip_x(os.path.relpath(full, gamedir).replace(os.sep, '/'))
            if rel.endswith('.rpa'):
                rpas.append(full)
                continue
            files.append((rel, os.path.getsize(full), ('file', full)))
    rpa_info = []
    for r in rpas:
        idx = rpa_index(r)
        rpa_info.append({'rpa': os.path.basename(r), 'mb': round(os.path.getsize(r) / 1e6, 1),
                         'ok': idx is not None, 'entries': len(idx) if idx else 0})
        if idx:
            for k, ent in idx.items():
                files.append((k.replace('\\', '/'), ent[1], ('rpa', r, ent)))
    # copy scripts: prefer .rpy source; else .rpyc
    names = {f[0] for f in files}
    for rel, size, src in files:
        if rel.endswith('.rpy') or (rel.endswith('.rpyc') and rel[:-1] not in names):
            dst = os.path.join(sdir, rel.lstrip('/').replace('..', '_'))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            data = open(src[1], 'rb').read() if src[0] == 'file' else rpa_read(src[1], src[2])
            open(dst, 'wb').write(data)
    return files, rpa_info, sdir


def image_dims(files, cap=4000):
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    dims = []
    for rel, size, src in files:
        ext = os.path.splitext(rel)[1].lower()
        if ext not in IMG or ext == '.svg' or len(dims) >= cap:
            continue
        try:
            data = open(src[1], 'rb').read(262144) if src[0] == 'file' else rpa_read(src[1], src[2], 262144)
            with Image.open(io.BytesIO(data)) as im:
                dims.append((rel, im.size[0], im.size[1], im.mode))
        except Exception:
            pass
    return dims


# ---------------------------------------------------------------- decompile
def decompile(sdir):
    rpyc = []
    for d, _, fs in os.walk(sdir):
        rpyc += [os.path.join(d, f) for f in fs if f.endswith('.rpyc')]
    todo = [p for p in rpyc if not os.path.exists(p[:-1])]
    if not rpyc:
        return 0, 0
    if todo:
        subprocess.run([sys.executable, '-E', '-s', UNRPYC, '--clobber', '--try-harder'] + todo,
                       cwd=sdir, capture_output=True, text=True, timeout=3600)
    ok = sum(1 for p in rpyc if os.path.exists(p[:-1]))
    return len(rpyc), ok


# ---------------------------------------------------------------- script scan
PAT = {k: re.compile(v, re.M) for k, v in {
    'label': r'^\s*label\s+[\w.]+',
    'menu': r'^\s*menu\b[^:]*:',
    'jump': r'^\s*jump\s', 'call': r'^\s*call\s+(?!screen)',
    'scene': r'^\s*scene\s', 'show': r'^\s*show\s+(?!screen)', 'hide': r'^\s*hide\s+(?!screen)',
    'with': r'\bwith\s+\w', 'pause': r'^\s*pause\b|renpy\.pause\(',
    'play': r'^\s*(play|queue)\s+\w+', 'stop': r'^\s*stop\s+\w+',
    'voice': r'^\s*voice\s+["\w]|^\s*play\s+voice|^\s*queue\s+voice',
    'dollar': r'^\s*\$', 'if': r'^\s*(if|elif)\s',
    'default_define': r'^\s*(default|define)\s',
    'say': r'^\s*(?:[A-Za-z_]\w*\s+)?(?:[A-Za-z_]\w*\s+)*"(?:[^"\\]|\\.)*"\s*(?:with\s+\w+)?\s*$',
    'transform_stmt': r'^\s*transform\s+\w+',
    'at_clause': r'\bat\s+\w+',
    'atl_block': r'^\s*(show|scene)\s+[^\n]*:\s*$',
    'layeredimage': r'^\s*layeredimage\s',
    'nvl': r'\bnvl\b|kind\s*=\s*nvl',
    'input': r'renpy\.input\(|^\s*input\b',
    'imagebutton': r'\bimagebutton\b',
    'drag': r'^\s*drag(group)?\b|\bDrag\(|\bDragGroup\(',
    'timer': r'^\s*timer\s+[\d.]',
    'call_screen': r'^\s*call\s+screen\s+\w+|renpy\.call_screen\(',
    'show_screen': r'^\s*show\s+screen\s+\w+|renpy\.show_screen\(',
    'shader': r'register_shader|\bshader\s*[=\s"]|\bmesh\b|\bmatrixcolor\b|\bblur\b|Model\(\)|\bgl_',
    'movie': r'\bMovie\(|movie_cutscene|\.webm|\.ogv|\.mpg|\.mp4',
    'live2d': r'\bLive2D\(',
    'atl_struct': r'^\s*(parallel|block|choice|repeat|rotate|xzoom|yzoom|crop)\b',
    'atl_fancy': r'^\s*(function|on\s+\w+|around|alignaround|knot|warper|clockwise|counterclockwise|circles)\b',
    'atl_basic': r'^\s*(linear|ease|easein|easeout|pos|xpos|ypos|align|xalign|yalign|zoom|alpha|anchor|xanchor|yanchor|xoffset|yoffset)\b',
    'class': r'^\s*class\s+\w+', 'def': r'^\s*def\s+\w+',
    'creator_defined': r'renpy\.register_statement|config\.custom_text_tags|config\.self_closing_custom_text_tags',
    'dynamic_disp': r'DynamicDisplayable\(|renpy\.Displayable|class\s+\w+\(renpy\.Displayable',
    'random': r'renpy\.random|\brandom\.',
    'persistent': r'\bpersistent\.\w+',
    'os_file': r'\bimport\s+os\b|\bos\.path|open\(|renpy\.file\(|config\.basedir|renpy\.loadable',
    'char_def': r'Character\(',
    'extend': r'^\s*extend\s',
    'side_image': r'side_image|^\s*image\s+side\s',
    'camera3d': r'^\s*camera\b|\bzpos\b|\bperspective\b',
}.items()}
TAGS = ['w', 'nw', 'p', 'fast', 'cps', 'color', 'size', 'b', 'i', 'u', 's', 'a', 'font', 'alpha', 'k',
        'image', 'space', 'vspace', 'outlinecolor', 'plain', 'rt', 'rb', 'art', 'shader', 'clear', 'done']
RENPY_CALL = re.compile(r'renpy\.([a-z_]+(?:\.[a-z_]+)?)\(')
SCREEN = re.compile(r'^(\s*)screen\s+(\w+)', re.M)
PYBLOCK = re.compile(r'^(\s*)(?:init\s+(?:[-\d]+\s+)?)?python\b[^:\n]*:\s*$', re.M)
# well-known community add-ons: their Python is not the game's own logic
KNOWN_LIBS = [(re.compile(rx, re.I), what) for rx, what in [
    (r'kinetic_text_tags|atl_text_tag|wavey_tag|glitch_tag', 'Kinetic Text Tags (text effects)'),
    (r'ActionEditor|(^|/)camera\.rpy$|image_viewer|00warper|(^|/)spline\.rpy$', 'ActionEditor (dev tool / 3D camera)'),
    (r'immersive_particle_vfx|particle', 'particle VFX lib'),
    (r'wave_renderer|wave_shader|(^|/)glitch\.rpy$|shader', 'shader/warp effects'),
    (r'multibar|better_colorize|easy_blink|achievement_backend|pronoun_backend|discord|parallax', 'UI/helper plugin'),
    (r'gallery|replay', 'gallery/replay'),
]]
SCREENS_STD_FILES = {'screens.rpy', 'gui.rpy', 'options.rpy'}


def scan_scripts(sdir):
    c = Counter(); tags = Counter(); rcalls = Counter(); screens = []; pylines = 0; pylines_std = 0
    lines_total = 0; files = 0; langs = set(); say_words = 0; cs_targets = Counter(); fonts_ref = set()
    ss_targets = Counter(); res = None; tags_custom = Counter(); libs_seen = set(); pylines_lib = 0
    for d, _, fs in os.walk(sdir):
        for f in fs:
            if not f.endswith('.rpy'):
                continue
            p = os.path.join(d, f)
            rel = os.path.relpath(p, sdir).replace(os.sep, '/')
            m = re.match(r'(?:game/)?tl/([^/]+)/', rel)
            if m:
                if m.group(1) != 'None':
                    langs.add(m.group(1))
                continue
            if rel.startswith('renpy/') or '/renpy/common/' in rel:
                continue
            s = open(p, encoding='utf-8', errors='replace').read()
            files += 1
            lines_total += sum(1 for ln in s.splitlines() if ln.strip() and not ln.strip().startswith('#'))
            std = os.path.basename(rel) in SCREENS_STD_FILES
            lib = next((w for rx, w in KNOWN_LIBS if rx.search(rel)), None)
            if lib:
                libs_seen.add(lib)
            for k, rx in PAT.items():
                if lib and k in ('class', 'def', 'dynamic_disp'):
                    continue  # library internals are not the game's own logic
                c[k] += len(rx.findall(s))
            for m in re.finditer(r'^\s*(?:[A-Za-z_]\w*\s+)?"((?:[^"\\]|\\.)*)"', s, re.M):
                say_words += len(m.group(1).split())
            for m in re.finditer(r'\{(/?)([a-z_]+)[=}]', s):
                t = m.group(2)
                if m.group(1) == '':
                    (tags if t in TAGS else tags_custom)[t] += 1
            for m in RENPY_CALL.finditer(s):
                rcalls[m.group(1)] += 1
            for m in re.finditer(r'call\s+screen\s+(\w+)|call_screen\(\s*["\'](\w+)', s):
                cs_targets[m.group(1) or m.group(2)] += 1
            for m in re.finditer(r'show\s+screen\s+(\w+)|show_screen\(\s*["\'](\w+)', s):
                ss_targets[m.group(1) or m.group(2)] += 1
            for m in re.finditer(r'["\']([^"\']+\.(?:ttf|otf|ttc))["\']', s, re.I):
                fonts_ref.add(m.group(1))
            m = re.search(r'gui\.init\(\s*(\d+)\s*,\s*(\d+)', s) or \
                re.search(r'config\.screen_width\s*=\s*(\d+)[\s\S]{0,200}?config\.screen_height\s*=\s*(\d+)', s)
            if m and not res:
                res = (int(m.group(1)), int(m.group(2)))
            # screens
            for m in SCREEN.finditer(s):
                ind = len(m.group(1)); start = m.end(); n = 0
                body = []
                for ln in s[start:].splitlines()[1:]:
                    if ln.strip() and (len(ln) - len(ln.lstrip())) <= ind:
                        break
                    if ln.strip():
                        n += 1; body.append(ln)
                b = '\n'.join(body)
                screens.append({'name': m.group(2), 'file': rel, 'lines': n,
                                'std': m.group(2) in STD_SCREENS,
                                'interactive': bool(re.search(r'imagebutton|textbutton|\bbutton\b|hotspot|drag|key\s+"|\binput\b|bar\b|Return\(|Jump\(|Call\(', b)),
                                'timer': 'timer' in b, 'drag': bool(re.search(r'\bdrag', b))})
            # python blocks
            for m in PYBLOCK.finditer(s):
                ind = len(m.group(1)); n = 0
                for ln in s[m.end():].splitlines()[1:]:
                    if ln.strip() and (len(ln) - len(ln.lstrip())) <= ind:
                        break
                    if ln.strip() and not ln.strip().startswith('#'):
                        n += 1
                c['python_blocks'] += 1
                if std:
                    pylines_std += n
                elif lib:
                    pylines_lib += n
                else:
                    pylines += n
    custom = [x for x in screens if not x['std']]
    return {
        'script_files': files, 'script_lines': lines_total, 'say_words': say_words,
        'counts': dict(c), 'text_tags': dict(tags), 'custom_text_tags': dict(tags_custom.most_common(15)),
        'renpy_calls': dict(rcalls.most_common(25)), 'python_lines': pylines, 'python_lines_std_files': pylines_std, 'python_lines_libs': pylines_lib, 'libs': sorted(libs_seen),
        'screens_total': len(screens), 'custom_screens': [
            {k: x[k] for k in ('name', 'lines', 'interactive', 'timer', 'drag')} for x in custom][:60],
        'call_screen_targets': dict(cs_targets), 'show_screen_targets': dict(ss_targets.most_common(20)),
        'languages': sorted(langs), 'fonts_referenced': sorted(fonts_ref)[:20], 'resolution': res,
    }


# ---------------------------------------------------------------- Python dependency profile
# What a game needs from a real Python runtime, beyond the subset the native player compiles (survey/pyneed.py
# turns this into the works / Python-only / non-Python / mixed classes). Text-only, the game's own files only
# (known libraries and the stock gui/options files are skipped).
SUBSET_API = set('''music.play sound.play play music.queue sound.queue music.stop sound.stop jump call with_statement
show hide scene say pause transition movie_cutscene input random.randint random.choice music.is_playing
sound.is_playing in_rollback is_skipping notify save_persistent block_rollback fix_rollback checkpoint
choice_for_skipping vibrate music.set_volume free_memory force_autosave retain_after_load'''.split())
SCREEN_API = {'call_screen', 'show_screen', 'hide_screen', 'get_screen'}
PY_HEAD = re.compile(r'^(?:init\s+(?:[-\d]+\s+)?)?python\b|^python\s+early\b')
LABEL_HEAD = re.compile(r'^label\s+[\w.]+')
SCREEN_HEAD = re.compile(r'^screen\s+(\w+)')
SIMPLE_ACT = re.compile(r'\b(?:Jump|Return|Call|SetVariable|SetField|SetDict|ToggleVariable|Show|Hide|ShowMenu|Play|'
                        r'Stop|NullAction|SetScreenVariable|ToggleScreenVariable|If|Notify|With|MainMenu|Start)\(')
SIMPLE_CALLS = set('''len str int float min max abs round bool GetTooltip _ __ _p Solid Text Frame Transform Image
Fixed Null Color renpy.pause renpy.random.randint renpy.random.choice renpy.random.random renpy.notify
renpy.restart_interaction renpy.music.set_volume renpy.music.play renpy.music.stop renpy.sound.play renpy.play
renpy.variant renpy.get_screen renpy.hide_screen renpy.show_screen renpy.jump renpy.full_restart Function
Dissolve Fade ImageDissolve Return Jump SetVariable ToggleVariable Show Hide ShowMenu'''.split())
SCREEN_PROPS = set('''align pos anchor offset xysize size area xalign yalign xpos ypos xanchor yanchor xoffset
yoffset padding margin spacing xfill yfill at text_align color outlines insensitive idle hover selected
background foreground focus_mask child'''.split())
SIMPLE_METHODS = set('''format lower upper strip title capitalize replace startswith endswith split join count index
append remove get keys values items pop insert extend'''.split())
PY2_SYNTAX = re.compile(r'^\s*print\s+[^(\s=]|except\s+\w+\s*,\s*\w+\s*:|\bxrange\(|\.iteritems\(|\bunicode\(|'
                        r'\bbasestring\b|\.has_key\(|\bur["\']|\braw_input\(', re.M)


def python_profile(sdir):
    files = []
    for d, _, fs in os.walk(sdir):
        for f in fs:
            if not f.endswith('.rpy'):
                continue
            rel = os.path.relpath(os.path.join(d, f), sdir).replace(os.sep, '/')
            if re.match(r'(?:game/)?tl/', rel) or rel.startswith('renpy/') or '/renpy/common/' in rel:
                continue
            if any(rx.search(rel) for rx, _ in KNOWN_LIBS) or os.path.basename(rel) in ('gui.rpy', 'options.rpy'):
                continue
            files.append((rel, open(os.path.join(d, f), encoding='utf-8', errors='replace').read()))
    text = '\n'.join(s for _, s in files)
    classes = {m.group(1): (m.group(2) or '') for m in re.finditer(r'^\s*class\s+(\w+)\s*(?:\(([^)]*)\))?\s*:', text, re.M)}
    disp_cls = sorted(n for n, b in classes.items() if 'Displayable' in b or re.search(
        r'class\s+%s\b[\s\S]{0,3000}?def\s+render\s*\(' % re.escape(n), text))
    char_cls = {n for n, b in classes.items() if 'Character' in n or 'Character' in b}
    funcs = set(re.findall(r'^\s*def\s+([A-Za-z_]\w*)\s*\(', text, re.M)) - {'__init__', 'render', 'event', 'visit',
                                                                         '__call__', 'per_interact', '__eq__'}
    state_cls = set(classes) - char_cls - set(disp_cls)
    inst = {}
    for m in re.finditer(r'^\s*(?:define|default)\s+(?:-?\d+\s+)?([\w.]+)\s*=\s*(.+)$', text, re.M):
        used = {c for c in re.findall(r'\b([A-Z_a-z]\w*)\s*\(', m.group(2)) if c in state_cls}
        if used:
            inst[m.group(1)] = sorted(used)
    for m in re.finditer(r'^\s*([a-z_]\w*)\s*=\s*([A-Z]\w*)\s*\(', text, re.M):     # init python: x = Klass(...)
        if m.group(2) in state_cls:
            inst.setdefault(m.group(1), [m.group(2)])
    inst_rx = re.compile(r'(?<![\w.])(?:%s)(?:\.\w|\[)' % '|'.join(re.escape(k) for k in inst)) if inst else None
    fn_rx = re.compile(r'(?<![\w.])(?:%s)\s*\(' % '|'.join(re.escape(f) for f in funcs)) if funcs else None
    api, nonsub, imports = Counter(), Counter(), Counter()
    lab = Counter(); scr = {}; ex = {}; perframe = Counter()
    called = set()

    def note(k, ln):
        lab[k] += 1
        ex.setdefault(k, ln.strip()[:100])
    for rel, s in files:
        std_file = os.path.basename(rel) == 'screens.rpy'
        stack = []      # (indent, kind, name)
        for ln in s.splitlines():
            t = ln.strip()
            if not t or t.startswith('#'):
                continue
            ind = len(ln) - len(ln.lstrip())
            while stack and stack[-1][0] >= ind:
                stack.pop()
            kinds = [k for _, k, _ in stack]
            in_py = 'py' in kinds
            ctx = next((k for _, k, _ in reversed(stack) if k in ('label', 'screen')), None)
            sname = next((n for _, k, n in reversed(stack) if k == 'screen'), None)
            head = t.rstrip(':') if t.endswith(':') else None
            if head is not None:
                h = re.sub(r'^init\s+(?:[-\d]+\s+)?', '', head) if not PY_HEAD.match(head) else head
                if PY_HEAD.match(head) or h == 'python' or re.match(r'python\b', h):
                    stack.append((ind, 'py', None))
                elif LABEL_HEAD.match(h):
                    stack.append((ind, 'label', None))
                elif SCREEN_HEAD.match(h):
                    stack.append((ind, 'screen', SCREEN_HEAD.match(h).group(1)))
                else:
                    stack.append((ind, 'blk', None))
            if ctx == 'screen' and sname in STD_SCREENS:
                continue
            if std_file and ctx != 'screen' and not in_py:
                continue
            for m in RENPY_CALL.finditer(t):
                api[m.group(1)] += 1
                if m.group(1) not in SUBSET_API and m.group(1) not in SCREEN_API:
                    nonsub[m.group(1)] += 1
            for m in re.finditer(r'^\s*(?:import\s+([\w.]+(?:\s*,\s*[\w.]+)*)|from\s+([\w.]+)\s+import)', ln):
                for mod in (m.group(1) or m.group(2)).split(','):
                    imports[mod.strip().split('.')[0].split(' ')[0]] += 1
            for m in re.finditer(r'call\s+screen\s+(\w+)|call_screen\(\s*["\'](\w+)|show\s+screen\s+(\w+)|show_screen\(\s*["\'](\w+)', t):
                called.add(next(g for g in m.groups() if g))
            if ctx == 'label':
                py = t[1:].strip() if t.startswith('$') else (t if in_py else None)
                cond = re.match(r'(?:if|elif|while)\s+(.+):$', t)
                if py is not None:
                    lab['label_py'] += 1
                    if re.match(r'(for|while)\b', py):
                        note('label_loops', py)
                    if re.match(r'(def|class|try|with|import|from)\b', py):
                        note('label_py_blocks', py)
                    if fn_rx and fn_rx.search(py):
                        note('label_game_func', py)
                    if inst_rx and inst_rx.search(py):
                        note('label_instance', py)
                    if re.search(r'\bui\.\w+\(|renpy\.ui\.|ui\.interact', py):
                        note('label_ui', py)
                    if any(m.group(1) not in SUBSET_API | SCREEN_API for m in RENPY_CALL.finditer(py)):
                        note('label_renpy_api', py)
                if cond:
                    c = cond.group(1)
                    if (fn_rx and fn_rx.search(c)) or (inst_rx and inst_rx.search(c)):
                        note('label_cond_python', t)
                for m in re.finditer(r'\[([^\]\[]+)\]', t if '"' in t else ''):
                    if (inst_rx and inst_rx.search(m.group(1))) or (fn_rx and fn_rx.search(m.group(1))):
                        note('say_interp_python', t)
            elif ctx == 'screen' and sname:
                d = scr.setdefault(sname, Counter())
                d['lines'] += 1
                if re.search(r'\bFunction\(', t):
                    d['Function'] += 1
                if fn_rx and fn_rx.search(t) and not re.match(r'(use|transclude)\b', t):
                    d['game_func'] += 1
                if inst_rx and inst_rx.search(t):
                    d['instance'] += 1
                if re.match(r'for\s', t):
                    d['for'] += 1
                if t.startswith('$') or in_py:
                    d['python'] += 1
                if re.search(r'renpy\.\w', t):
                    d['renpy'] += 1
                # Python a native expression VM could run (assign / if / list+dict / string methods) vs real
                # Python (game functions, objects, loops, stdlib, renpy.* past the subset)
                pyish = t.startswith('$') or in_py or 'Function(' in t or (fn_rx and fn_rx.search(t)) or \
                    (inst_rx and inst_rx.search(t)) or re.search(r'renpy\.\w', t) or re.match(r'for\s', t)
                if pyish:
                    calls = [c for c in re.findall(r'([A-Za-z_][\w.]*)\s*\(', t) if c not in SIMPLE_CALLS
                             and not SIMPLE_ACT.match(c + '(') and c.rsplit('.', 1)[-1] not in SIMPLE_METHODS]
                    calls += [c for c in re.findall(r'Function\(\s*([A-Za-z_][\w.]*)', t) if c not in SIMPLE_CALLS]
                    calls = [c for c in calls if c not in SCREEN_PROPS]
                    if calls or (inst_rx and inst_rx.search(t)) or re.match(r'(def|class|while|try|import|from|with)\b', t):
                        d['py_complex'] += 1
                        ex.setdefault('screen_py_complex', t[:100])
                    else:
                        d['py_simple'] += 1
                if re.search(r'\b(imagebutton|textbutton|button|hotspot|drag|bar|input|key)\b', t):
                    d['interactive'] += 1
                if re.search(r'\b(timer)\b', t):
                    d['timer'] += 1
                    mt = re.search(r'timer\s+([\d.]+)', t)
                    if mt and float(mt.group(1) or 1) < 0.5 and 'repeat' in t:
                        perframe['fast_timer'] += 1
                if re.search(r'\bviewport\b|\bvpgrid\b', t):
                    d['viewport'] += 1
            # per-frame Python (each frame / tick on a 333 MHz CPU)
            if re.search(r'config\.(periodic_callbacks|interact_callbacks|overlay_functions)', t):
                perframe['periodic_callbacks'] += 1
            if re.search(r'renpy\.redraw\(', t):
                perframe['redraw'] += 1
            if re.match(r'function\s+\w', t) and ctx != 'screen':
                perframe['atl_function'] += 1
            if re.search(r'DynamicDisplayable\(\s*[a-z_]\w*', t):
                perframe['dynamic_displayable'] += 1
    scr_py = {}
    for n, d in scr.items():
        if n not in called:
            continue
        py = d['Function'] + d['game_func'] + d['instance'] + d['python'] + d['renpy'] + (d['for'] if (inst or funcs) else 0)
        scr_py[n] = {'lines': d['lines'], 'interactive': d['interactive'], 'python': py, 'viewport': d['viewport'],
                     'timer': d['timer'], 'Function': d['Function'], 'game_func': d['game_func'], 'instance': d['instance'],
                     'py_simple': d['py_simple'], 'py_complex': d['py_complex']}
    perframe['displayable_classes'] = len(disp_cls)
    return {
        'classes': len(classes), 'state_classes': sorted(state_cls)[:30], 'displayable_classes': disp_cls[:30],
        'character_classes': sorted(char_cls), 'functions': len(funcs), 'instances': dict(list(inst.items())[:30]),
        'n_instances': len(inst), 'label': dict(lab), 'examples': ex,
        'called_screens_python': {n: v for n, v in scr_py.items() if v['python']},
        'called_screens': scr_py, 'renpy_api': dict(api.most_common(40)), 'renpy_nonsubset': dict(nonsub.most_common(40)),
        'imports': dict(imports.most_common(30)), 'per_frame': {k: v for k, v in perframe.items() if v},
        'py2_syntax': len(PY2_SYNTAX.findall(text)),
    }


# ---------------------------------------------------------------- classify
def classify(r):
    c = r['scan']['counts']; reasons_no = []; reasons_mostly = []
    custom = r['scan']['custom_screens']
    cs = {k: v for k, v in r['scan']['call_screen_targets'].items() if k not in STD_SCREENS
          and not re.search(r'lang|warning|splash|credit|confirm', k)}
    inter = [x for x in custom if x['interactive']]
    a = r['assets']
    if r['scan']['script_lines'] == 0:
        return 'UNKNOWN', ['no script could be read (decompile failed / obfuscated)']
    if c.get('live2d') or a['live2d_files']:
        reasons_no.append('Live2D')
    if c.get('drag') >= 3:
        reasons_no.append('drag&drop (%d)' % c['drag'])
    if sum(cs.values()) >= 8 and len(inter) >= 3:
        reasons_no.append('custom-screen driven gameplay (%d call screen, %d interactive custom screens)' % (sum(cs.values()), len(inter)))
    if c.get('class', 0) >= 4 and r['scan']['python_lines'] >= 400:
        reasons_no.append('heavy Python (%d classes, %d py lines)' % (c['class'], r['scan']['python_lines']))
    elif r['scan']['python_lines'] >= 1500:
        reasons_no.append('heavy Python (%d py lines)' % r['scan']['python_lines'])
    if c.get('dynamic_disp', 0) >= 3:
        reasons_no.append('custom Displayables (%d)' % c['dynamic_disp'])
    # degrade-gracefully items. Custom screens that the script never calls/shows are menu extras
    # (gallery, music room, credits...): the PSP player supplies its own menus, so they are dropped.
    trivial = re.compile(r'^_|lang|warning|splash|credit|confirm|gallery|music|achiev|extra|over18|age|news|debug')
    used = {k for k in list(r['scan']['call_screen_targets']) + list(r['scan']['show_screen_targets'])
            if k not in STD_SCREENS and not trivial.search(k)}
    extras = [x['name'] for x in custom if x['name'] not in used]
    if used:
        reasons_mostly.append('script-driven custom screens (%d: %s)' % (len(used), ','.join(sorted(used)[:5])))
    r['scan']['extras_screens_dropped'] = extras
    if c.get('shader', 0) >= 3:
        reasons_mostly.append('shader/blur/matrixcolor (%d)' % c['shader'])
    if c.get('atl_fancy', 0) > 5:
        reasons_mostly.append('fancy ATL (%d)' % c['atl_fancy'])
    if a['movie_files']:
        reasons_mostly.append('movies (%d files, %d MB; needs PSP AVC re-encode)' % (a['movie_files'], a['movie_mb']))
    if c.get('camera3d', 0) > 5:
        reasons_mostly.append('3D stage/camera (%d)' % c['camera3d'])
    libs = [l for l in r['scan'].get('libs', []) if not l.startswith('gallery')]
    if libs:
        reasons_mostly.append('libs: ' + ', '.join(libs))
    if c.get('input', 0) > 3:
        reasons_mostly.append('renpy.input (%d)' % c['input'])
    if c.get('timer', 0) > 2:
        reasons_mostly.append('timers (%d)' % c['timer'])
    if c.get('layeredimage'):
        reasons_mostly.append('layeredimage (%d)' % c['layeredimage'])
    if r['scan']['custom_text_tags']:
        reasons_mostly.append('custom text tags ' + ','.join(list(r['scan']['custom_text_tags'])[:4]))
    if c.get('os_file', 0) >= 10:
        reasons_mostly.append('file/os access (%d)' % c['os_file'])
    if 150 <= r['scan']['python_lines'] < 1500:
        reasons_mostly.append('moderate Python (%d lines)' % r['scan']['python_lines'])
    if c.get('dynamic_disp'):
        reasons_mostly.append('DynamicDisplayable (%d)' % c['dynamic_disp'])
    if reasons_no:
        return 'NO', reasons_no + reasons_mostly
    if reasons_mostly:
        return 'MOSTLY', reasons_mostly
    return 'FULL', []


def main():
    if sys.argv[1] == '--profile':      # analyze.py --profile <workdir> <json>: add python_profile to an old result
        work, out = sys.argv[2:4]
        r = json.load(open(out))
        r['python_profile'] = python_profile(os.path.join(work, 'scripts'))
        json.dump(r, open(out, 'w'), indent=1, default=list)
        return
    root, name, work, out = sys.argv[1:5]
    os.makedirs(work, exist_ok=True)
    g = find_gamedir(root)
    r = {'name': name, 'root': root, 'gamedir': g, 'renpy_version': renpy_version(root)}
    if not g:
        r['verdict'] = 'UNKNOWN'; r['reasons'] = ['no game dir']
        json.dump(r, open(out, 'w'), indent=1); return
    files, rpa_info, sdir = list_assets(g, work)
    r['rpa'] = rpa_info
    exts = Counter(); mb = Counter()
    for rel, size, src in files:
        e = os.path.splitext(rel)[1].lower(); exts[e] += 1; mb[e] += size
    def tot(S): return round(sum(mb[e] for e in S) / 1e6, 1)
    dims = image_dims(files)
    big = sorted(dims, key=lambda x: -x[1] * x[2])[:3]
    voice_mb = round(sum(s for rel, s, _ in files if os.path.splitext(rel)[1].lower() in AUD
                         and re.search(r'voice|/vo/|^vo/|/vox/', rel, re.I)) / 1e6, 1)
    r['has_rpy_source'] = any(f[0].endswith('.rpy') and not f[0].startswith(('renpy/', 'tl/')) for f in files)
    r['decompiled'] = decompile(sdir)
    r['assets'] = {
        'game_mb': round(sum(s for _, s, _ in files) / 1e6, 1),
        'images': sum(exts[e] for e in IMG), 'images_mb': tot(IMG),
        'image_formats': {e: exts[e] for e in IMG if exts[e]},
        'image_max': [(x[0], x[1], x[2]) for x in big],
        'image_dims_common': Counter('%dx%d' % (x[1], x[2]) for x in dims).most_common(5),
        'audio': sum(exts[e] for e in AUD), 'audio_mb': tot(AUD),
        'audio_formats': {e: exts[e] for e in AUD if exts[e]}, 'voice_mb': voice_mb,
        'movie_files': sum(exts[e] for e in MOV), 'movie_mb': tot(MOV),
        'movie_formats': {e: exts[e] for e in MOV if exts[e]},
        'live2d_files': sum(exts[e] for e in L2D) + sum(1 for f in files if 'model3.json' in f[0]),
        'fonts': sorted({os.path.basename(f[0]) for f in files if os.path.splitext(f[0])[1].lower() in FNT})[:20],
    }
    r['scan'] = scan_scripts(sdir)
    if not r['scan']['resolution'] and dims:  # guess from the most common full-screen size
        r['scan']['resolution_guess'] = Counter('%dx%d' % (x[1], x[2]) for x in dims).most_common(1)[0][0]
    r['verdict'], r['reasons'] = classify(r)
    r['python_profile'] = python_profile(sdir)
    json.dump(r, open(out, 'w'), indent=1, default=list)
    print(name, r['renpy_version'], r['verdict'], '; '.join(r['reasons'])[:200])


if __name__ == '__main__':
    main()
