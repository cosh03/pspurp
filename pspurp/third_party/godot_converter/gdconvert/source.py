"""Input resolution and refusals: what the user added (project folder, project.godot, .pck, executable with an embedded
pck, web export dir/zip, Windows/Linux/macOS zip or tarball) -> a Godot project dir or a pck for GDRE, or a typed refusal.
Refusal reasons (Refused.reason, "unsupported:<kind>"; MESSAGES = the one sentence the app shows):
  csharp, gdextension, godot2, encrypted, not_godot. Missing tools: Refused("needs:gdre").
C#: Godot 3 Mono games are accepted when the caller has the cs2lua toolchain (resolve(..., csharp_ok=True); Source.csharp
= 3); Godot 4 .NET games are refused when they use a C# script (cs4_used; the detail names them), a project that was only opened
in the .NET editor ([dotnet] section, .csproj, stray .cs files) is not. Extra resource packs (ProjectSettings.load_resource_pack at runtime):
extra_packs() lists them next to an export, is_translation_pack() classifies them."""
import os
import posixpath
import re
import shutil
import tarfile
import zipfile

from . import pck as pckmod

MESSAGES = {
    "unsupported:csharp": "This Godot game uses C#, which the PSP player can't run.",
    "unsupported:gdextension": "This Godot game needs native code (GDExtension/GDNative), which the PSP player can't run.",

    "unsupported:godot2": "This game was made with Godot 2 or older, which isn't supported.",
    "unsupported:encrypted": "This export is encrypted.",
    "unsupported:not_godot": "No Godot project or exported Godot game was found here.",
    "unsupported:empty": "This Godot export contains no game data.",
    "needs:gdre": "Exported Godot games need the GDRE recovery tool, which isn't installed yet.",
    "needs:gdlua": "The bytecode compiler (gdlua) isn't where the settings say it is.",
}
EXPORT_EXT = (".exe", ".x86_64", ".x86_32", ".arm64", ".arm32", ".64", ".32", "")
MAX_SCAN_DEPTH = 4


class Refused(Exception):
    def __init__(self, reason, detail=""):
        Exception.__init__(self, reason)
        self.reason, self.detail = reason, detail

    @property
    def message(self):
        return MESSAGES.get(self.reason, self.reason)


class Source:
    """kind: project | pck | exe | web; project_dir (for kind project) or pck (a pck.Pck) for exports.
    csharp: None, or 3 for an accepted Godot 3 Mono game (exports: also re-checked on the recovered project)."""
    def __init__(self, kind, path, project_dir=None, pck=None, origin=None, csharp=None):
        self.kind, self.path, self.project_dir, self.pck, self.origin = kind, path, project_dir, pck, origin
        self.csharp = csharp

    @property
    def engine(self):
        return self.pck.engine if self.pck else None


def _safe_extract_zip(zpath, dst):
    with zipfile.ZipFile(zpath) as z:
        for m in z.infolist():
            n = m.filename.replace("\\", "/")
            if n.startswith("/") or ".." in n.split("/") or re.match(r"^[A-Za-z]:", n):
                continue
            t = os.path.join(dst, *[x for x in n.split("/") if x])
            if m.is_dir():
                os.makedirs(t, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(t), exist_ok=True)
            with z.open(m) as fi, open(t, "wb") as fo:
                shutil.copyfileobj(fi, fo)


def _safe_extract_tar(tpath, dst):
    with tarfile.open(tpath) as t:
        for m in t.getmembers():
            n = m.name.replace("\\", "/")
            if not (m.isfile() or m.isdir()) or n.startswith("/") or ".." in n.split("/"):
                continue
            p = os.path.join(dst, *[x for x in n.split("/") if x and x != "."])
            if m.isdir():
                os.makedirs(p, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with t.extractfile(m) as fi, open(p, "wb") as fo:
                shutil.copyfileobj(fi, fo)


def _walk(root, depth=MAX_SCAN_DEPTH):
    root = os.path.abspath(root)
    base = root.count(os.sep)
    for dp, dn, fn in os.walk(root):
        dn[:] = sorted(d for d in dn if d not in (".godot", ".import", ".git", "__MACOSX") and not d.startswith("."))
        if dp.count(os.sep) - base >= depth:
            dn[:] = []
        yield dp, dn, sorted(fn)


def _csharp_data_dir(root):
    """Godot 3 Mono / Godot 4 .NET exports ship data_<name>[_<platform>]/ with Mono/ or .NET assemblies."""
    for dp, dn, fn in _walk(root):
        b = os.path.basename(dp)
        if b.startswith("data_") and ("Mono" in dn or any(f.lower().endswith(".dll") for f in fn)):
            return dp
    return None


_RES_RE = re.compile(rb"""res://([^"'\x00-\x1f]+)""")        # (a string in a binary file may end without a NUL: the next length's bytes)
_UID_RE = re.compile(rb"uid://[a-z0-9]+")
_REL_CS = re.compile(rb"""load\s*\(\s*["']((?:\.{1,2}/)*[^"':/]+(?:/[^"':/]+)*\.cs)["']""")      # preload("Foo.cs"): beside the script
_GD_COMMENT = re.compile(rb"^[ \t]*#[^\n]*", re.M)


def cs4_used(names, read):
    """Godot 4: res paths (without res://) of the C# scripts something in the game names: the project file (autoload), a scene, resource
    or script. A file of an add-on counts only when the game reaches it from outside addons/ (an editor plugin's own C# does not), and
    a path in an add-on's GDScript does not count: add-ons for both languages load their C# half only in a .NET project (Dialogue Manager).
    names: the files of the project or pack, read(name) -> bytes or None."""
    origin = {}         # an export keeps addons/x/a.tscn as .godot/exported/.../export-<md5>-a.scn, named by addons/x/a.tscn.remap
    for n in names:
        if n.endswith(".remap"):
            for t in _RES_RE.findall(read(n) or b""):
                origin[t.decode("utf-8", "replace")] = n[:-6]
    docs, uids = {}, {}
    for n in names:
        if n in ("project.godot", "project.binary") or n.lower().endswith(_REF_EXT):
            docs[origin.get(n, n)] = n
        if n.endswith((".cs.uid", ".gd.uid")):
            uids[(read(n) or b"").strip()] = n[:-4]
        elif n.endswith((".tscn", ".tres")):
            m = _UID_RE.search((read(n) or b"").split(b"\n", 1)[0])
            if m:
                uids[m.group()] = n
    todo = [o for o in docs if not o.startswith("addons/")]
    seen, used = set(todo), set()
    while todo:
        o = todo.pop()
        body = read(docs[o]) or b""
        script = o.lower().endswith(".gd")
        if script:
            body = _GD_COMMENT.sub(b"", body)
        refs = [x.decode("utf-8", "replace").split("::")[0] for x in _RES_RE.findall(body)]
        if script or o in ("project.godot", "project.binary"):      # (scenes and resources write the path beside the uid)
            refs += [uids[u] for u in _UID_RE.findall(body) if u in uids]
        if script:
            refs += [posixpath.normpath(posixpath.join(posixpath.dirname(o), x.decode("utf-8", "replace"))) for x in _REL_CS.findall(body)]
        for r in refs:
            if r.lower().endswith(".cs"):
                if not (script and o.startswith("addons/")):
                    used.add(r)
            elif r in docs and r not in seen:
                seen.add(r)
                todo.append(r)
    return sorted(used)


def _refuse_cs4(names, read):
    used = cs4_used(names, read)
    if used:
        raise Refused("unsupported:csharp", ", ".join(used[:5]) + (" and %d more" % (len(used) - 5) if len(used) > 5 else ""))


def _cs(major, csharp_ok, detail):
    """signs of C# in a Godot 3 game: 3 (accepted) or Refused (no cs2lua toolchain). Godot 4: None, _refuse_cs4 looks at what is used"""
    if major >= 4:
        return None
    if csharp_ok:
        return 3
    raise Refused("unsupported:csharp", detail)


def resolve(src, work, csharp_ok=False):
    """-> Source, or raises Refused. work: scratch dir (archives are unpacked into work/unpacked).
    csharp_ok: the cs2lua toolchain is there, so Godot 3 Mono games are accepted (Source.csharp = 3)."""
    src = os.path.abspath(src)
    if not os.path.exists(src):
        raise Refused("unsupported:not_godot", "%s does not exist" % src)
    if os.path.isfile(src):
        low = os.path.basename(src).lower()
        if low == "project.godot":
            return _project(os.path.dirname(src), src, csharp_ok)
        if low == "engine.cfg":
            raise Refused("unsupported:godot2", src)
        if zipfile.is_zipfile(src) and not low.endswith((".pck", ".exe")):
            dst = os.path.join(work, "unpacked")
            shutil.rmtree(dst, ignore_errors=True)
            os.makedirs(dst)
            _safe_extract_zip(src, dst)
            return _dir(dst, src, csharp_ok)
        if low.endswith((".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")) and tarfile.is_tarfile(src):
            dst = os.path.join(work, "unpacked")
            shutil.rmtree(dst, ignore_errors=True)
            os.makedirs(dst)
            _safe_extract_tar(src, dst)
            return _dir(dst, src, csharp_ok)
        return _file(src, src, csharp_ok)
    return _dir(src, src, csharp_ok)


def _file(path, origin, csharp_ok=False):
    try:
        p = pckmod.read(path)
    except pckmod.PckError:
        p = None
    if p is None:
        stem = os.path.splitext(path)[0]       # game.exe + game.pck next to it
        if os.path.isfile(stem + ".pck"):
            return _file(stem + ".pck", origin, csharp_ok)
        raise Refused("unsupported:not_godot", "%s is not a Godot pack or an executable with one" % path)
    cs = _check_pck(p, os.path.dirname(path), csharp_ok)
    kind = "exe" if p.embedded else ("web" if os.path.basename(path) == "index.pck" else "pck")
    return Source(kind, path, pck=p, origin=origin, csharp=cs)


def _dir(root, origin, csharp_ok=False):
    projs, cfgs, pcks, exes = [], [], [], []
    for dp, dn, fn in _walk(root):
        for f in fn:
            low = f.lower()
            full = os.path.join(dp, f)
            if low == "project.godot":
                projs.append(full)
            elif low == "engine.cfg":
                cfgs.append(full)
            elif low.endswith(".pck"):
                pcks.append(full)
            elif os.path.splitext(low)[1] in EXPORT_EXT and os.path.getsize(full) > 1 << 20:
                exes.append(full)
    if projs:   # the shallowest project.godot (a repo with demo projects deeper down: the top one)
        projs.sort(key=lambda p: (p.count(os.sep), p))
        return _project(os.path.dirname(projs[0]), origin, csharp_ok)
    if cfgs:
        raise Refused("unsupported:godot2", cfgs[0])

    # the main pack: web export index.pck; else the shallowest one (packs a game loads at runtime with
    # load_resource_pack usually sit in a subfolder: Project Kat's pack/*.pck), a separate pck before an executable
    # with an embedded one at the same depth, then the biggest (a game's main pck, not a DLC/patch)
    depth = lambda p: os.path.relpath(p, root).count(os.sep)                         # noqa: E731
    cands = [(os.path.basename(p) != "index.pck", depth(p), 0, -os.path.getsize(p), p) for p in pcks]
    top = min((c[1] for c in cands), default=None)
    for e in exes:
        if (top is None or depth(e) < top) and pckmod.find_start(e):
            cands.append((True, depth(e), 1, -os.path.getsize(e), e))
    if cands:
        return _file(min(cands)[-1], origin, csharp_ok)
    cs = _csharp_data_dir(root)
    if cs and not csharp_ok:
        raise Refused("unsupported:csharp", cs)
    raise Refused("unsupported:not_godot", root)


_GDN = (".gdns", ".gdnlib")
# files that can load a NativeScript: scenes, resources, scripts (not logs, e.g. GDRE's gdre_export.log naming the plugin)
_REF_EXT = (".tscn", ".tres", ".scn", ".res", ".escn", ".gd", ".gdc")


def _gdnative_used(gdn, others, project, read):
    """Godot 3 GDNative files (gdn: res paths of .gdns/.gdnlib) the game actually uses. A .gdnlib with singleton=true or
    listed in gdnative/singletons loads at boot; a .gdns/.gdnlib is otherwise used only when a scene, resource or script
    names its res:// path or an autoload points at it. _global_script_classes alone (an editor plugin's class, e.g.
    godot-git-plugin's GitAPI: EditorVCSInterface) registers a name, nothing loads it. read(path) -> bytes or None."""
    used = []
    proj = project or b""
    pats = {g: ("res://" + g).encode() for g in gdn}
    for g in gdn:
        body = read(g) or b""
        if g.lower().endswith(".gdnlib") and re.search(rb"^\s*singleton\s*=\s*true", body, re.M):
            used.append(g); continue
        # project file (text project.godot or binary project.binary): a singleton autoload is "*res://…"; a .gdnlib path
        # there is gdnative/singletons (_global_script_classes names .gdns scripts, never a .gdnlib)
        if b"*" + pats[g] in proj or (g.lower().endswith(".gdnlib") and pats[g] in proj):
            used.append(g); continue
        for o in others:
            if not o.lower().endswith(_REF_EXT):
                continue
            if pats[g] in (read(o) or b""):
                used.append(g); break
    if used:   # a .gdnlib behind a used .gdns is used too
        for g in gdn:
            if g not in used and g.lower().endswith(".gdnlib") and any(pats[g] in (read(u) or b"") for u in used):
                used.append(g)
    return used


# GodotSteam's own library files: godotsteam.dll, libgodotsteam.linux.template_release.x86_64.so, ... (not GodotSteam Server's
# godotsteam_server.*, another class)
_GSTEAM_LIB = re.compile(r"(?:lib)?godotsteam(?:\.[\w.]+)?\.(?:so|dll|dylib|framework|xcframework|a|wasm)$", re.I)


def _lib_section(body, sect):
    """res paths a .gdextension [libraries] / .gdnlib [entry] section names"""
    m = re.search(r"^\[%s\][^\n]*\n(.*?)(?=^\[\w+\]|\Z)" % sect, body, re.M | re.S)
    rows = [ln for ln in m.group(1).splitlines() if not ln.lstrip().startswith((";", "#"))] if m else []
    return [v for v in re.findall(r'=\s*"([^"\n]*)"', "\n".join(rows)) if v]


def _is_godotsteam(name, read):
    """A native library file of GodotSteam: the runtime answers its calls like a machine without Steam (engine/steam.lua), so
    it does not count as native code of the game. Known by the file's name and by every library it loads."""
    low = name.lower()
    if "godotsteam" not in low.rsplit("/", 1)[-1]:
        return False
    body = (read(name) or b"").decode("utf-8", "replace")
    if low.endswith(".gdns"):   # NativeScript: its class is Steam, its library is GodotSteam's
        libs = re.findall(r'"res://([^"\n]+\.gdnlib)"', body)
        return bool(libs) and re.search(r'^class_name\s*=\s*"Steam"', body, re.M) is not None and all(_is_godotsteam(x, read) for x in libs)
    libs = _lib_section(body, "entry" if low.endswith(".gdnlib") else "libraries")
    return bool(libs) and all(_GSTEAM_LIB.match(x.rstrip("/").rsplit("/", 1)[-1]) for x in libs)


def _check_pck(p, near, csharp_ok=False):
    """refusals on an export's pack; -> 3 for an accepted Godot 3 Mono export, else None"""
    if p.major < 3:
        raise Refused("unsupported:godot2", "pack from Godot %s" % p.engine)
    if p.encrypted():
        raise Refused("unsupported:encrypted", p.path)
    names = [n for n, _, _ in p.files]
    if not names:
        raise Refused("unsupported:empty", p.path)
    low = [n.lower() for n in names]
    cs = None
    if any(n.endswith((".cs", ".csproj", ".dll")) or "/.mono/" in "/" + n or n.startswith(".mono/") for n in low):
        cs = _cs(p.major, csharp_ok, p.path)
    data = near and _csharp_data_dir(near)
    if data:
        cs = _cs(p.major, csharp_ok, data)
    if p.major >= 4 and (data or any(n.endswith((".cs", ".csproj")) for n in low)):   # (compressed scenes: check_project sees them recovered)
        _refuse_cs4(names, p.read_file)
    ext = [n for n in names if n.lower().endswith(".gdextension") and not _is_godotsteam(n, p.read_file)]
    if ext:
        raise Refused("unsupported:gdextension", "%s: %s" % (p.path, ext[0]))
    gdn = [n for n in names if n.lower().endswith(_GDN)]
    if gdn:
        proj = next((n for n in names if n in ("project.binary", "project.godot")), None)
        used = _gdnative_used(gdn, [n for n in names if n not in gdn and n != proj], proj and p.read_file(proj), p.read_file)
        used = [g for g in used if not _is_godotsteam(g, p.read_file)]
        if used:
            raise Refused("unsupported:gdextension", "%s: %s" % (p.path, used[0]))
    return cs


def _project(d, origin, csharp_ok=False):
    cs = check_project(d, csharp_ok)
    return Source("project", d, project_dir=d, origin=origin, csharp=cs)


_EXT_RE = re.compile(r'\[ext_resource\b[^\]]*\bpath="([^"]+)"[^\]]*\]')


def check_project(d, csharp_ok=False):
    """Refusals on a project (given or recovered by GDRE): C# (3.x without csharp_ok; 4.x when a C# script is used),
    GDExtension/GDNative in use. -> 3 for an accepted Godot 3 Mono project, else None."""
    pg = open(os.path.join(d, "project.godot"), encoding="utf-8", errors="replace").read()
    major = 4 if re.search(r"^config_version\s*=\s*5", pg, re.M) else 3
    cs = None
    if re.search(r'^\[mono\]', pg, re.M):
        cs = _cs(major, csharp_ok, "project.godot")
    plugin_dirs, exts = set(), []
    for dp, dn, fn in os.walk(d):
        dn[:] = [x for x in dn if x not in (".godot", ".import", ".git", ".autoconverted")]
        for f in fn:
            low = f.lower()
            if low == "plugin.cfg":
                plugin_dirs.add(dp)
            elif low.endswith((".csproj", ".sln")):
                cs = _cs(major, csharp_ok, os.path.join(dp, f))
            elif low.endswith((".gdextension", ".gdnlib", ".gdns")):
                exts.append(os.path.join(dp, f))
    rel = lambda x: os.path.relpath(x, d).replace(os.sep, "/")                       # noqa: E731

    def files():
        for dp, dn, fn in os.walk(d):
            dn[:] = [x for x in dn if x not in (".godot", ".import", ".git", ".autoconverted")]
            for f in fn:
                yield rel(os.path.join(dp, f))

    def read(r):
        try:
            with open(os.path.join(d, r), "rb") as fh:
                return fh.read(8 << 20)
        except OSError:
            return None
    # an editor plugin's own native library (addons/<x>/ with a plugin.cfg, e.g. godot-git-plugin) is not the game's
    game_exts = [e for e in exts if not any(e.startswith(p + os.sep) for p in plugin_dirs)]
    gdn = [e for e in game_exts if e.lower().endswith(_GDN)]
    if gdn:   # GDNative nothing loads (an export's leftover editor plugin, no plugin.cfg in the pack): not the game's
        others = [f for f in files() if os.path.basename(f) != "project.godot"]
        used = set(_gdnative_used([rel(g) for g in gdn], [o for o in others if o not in {rel(g) for g in gdn}],
                                  pg.encode("utf-8", "replace"), read))
        game_exts = [e for e in game_exts if not e.lower().endswith(_GDN) or rel(e) in used]
    game_exts = [e for e in game_exts if not _is_godotsteam(rel(e), read)]
    if game_exts:
        raise Refused("unsupported:gdextension", os.path.relpath(game_exts[0], d))
    if major >= 4:
        _refuse_cs4(list(files()), read)
        return None
    sc = _scripts_cs(d)
    if sc:
        cs = _cs(major, csharp_ok, sc)
    return cs


def _scripts_cs(d):
    """a scene of the game attached to a C# script (stray .cs files alone are dropped by the importer): its path"""
    for dp, dn, fn in os.walk(d):
        dn[:] = [x for x in dn if x not in (".godot", ".import", ".git", ".autoconverted", "addons")]
        for f in fn:
            if f.endswith((".tscn", ".tres")):
                try:
                    txt = open(os.path.join(dp, f), encoding="utf-8", errors="replace").read(1 << 20)
                except OSError:
                    continue
                for path in _EXT_RE.findall(txt):
                    if path.lower().endswith(".cs"):
                        return os.path.relpath(os.path.join(dp, f), d)
    return None


# ---- extra resource packs (loaded by the game with ProjectSettings.load_resource_pack / LoadResourcePack)
LOAD_PACK_RE = re.compile(r"\bload_resource_pack\s*\(|\bLoadResourcePack\s*\(")
_TR_NAME = re.compile(r"(^|[_\-. ])(translations?|lang(uage)?s?|locales?|i18n|l10n)([_\-. ]|$)", re.I)
_TR_EXT = (".po", ".mo", ".translation", ".pot")
_TR_SEG = re.compile(r"translation|locale|^langs?$|^languages?$|i18n|l10n", re.I)


def loads_packs(d):
    """the project's scripts call load_resource_pack (GDScript) / LoadResourcePack (C#)"""
    for dp, dn, fn in os.walk(d):
        dn[:] = [x for x in dn if x not in (".godot", ".import", ".git", ".mono", "addons")]
        for f in fn:
            if f.endswith((".gd", ".cs")):
                try:
                    if LOAD_PACK_RE.search(open(os.path.join(dp, f), encoding="utf-8", errors="replace").read()):
                        return True
                except OSError:
                    pass
    return False


def extra_packs(src, depth=2):
    """[(path, Pck)]: the other readable, unencrypted packs of the same Godot major next to an export (its folder and
    up to `depth` levels below), sorted by path (the order a game listing its pack folder loads them in)"""
    if src.pck is None:
        return []
    root = os.path.dirname(os.path.abspath(src.path))
    main = os.path.abspath(src.path)
    out = []
    for dp, dn, fn in _walk(root, depth + 1):
        for f in fn:
            p = os.path.join(dp, f)
            if not f.lower().endswith(".pck") or os.path.abspath(p) == main:
                continue
            try:
                x = pckmod.read(p)
            except (pckmod.PckError, OSError):
                continue
            if x is None or x.major != src.pck.major or x.encrypted() or not x.files:
                continue
            out.append((p, x))
    return sorted(out, key=lambda t: os.path.relpath(t[0], root).lower())


def is_translation_pack(path, p):
    """a pack that only localises the game: named like one (translation_ja.pck, lang_fr.pck, locale-de.pck), or
    holding translation files (.po/.mo/.translation) with everything else (import caches aside) under a
    translation/locale/lang folder (Project Kat: definitions/locale/fr/*.po + translation-resources/fr/*)"""
    if _TR_NAME.search(os.path.splitext(os.path.basename(path))[0]):
        return True
    names = [n for n, _, _ in p.files if not (n.startswith(".import/") or n.startswith(".godot/")
                                              or n in ("project.binary", "project.godot") or n.endswith(".md5"))]
    tr = [n for n in names if n.lower().endswith(_TR_EXT)]
    return bool(tr) and all(n.lower().endswith(_TR_EXT) or any(_TR_SEG.search(s) for s in n.split("/")[:-1])
                            for n in names)
