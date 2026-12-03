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
    json.dump(r, open(out, 'w'), indent=1, default=list)
    print(name, r['renpy_version'], r['verdict'], '; '.join(r['reasons'])[:200])


if __name__ == '__main__':
    main()
