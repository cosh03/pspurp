"""cs2lua driver (see __main__.py). Steps: collect .cs + reference DLLs -> CSharp.lua launcher (-c Lua 5.1, -metadata
for reflection, -a attributes) -> Lua 5.1 syntax fix-ups (checked with gdlua) -> cs/scripts.lua -> runtime libs copy."""
import json
import os
import re
import shutil
import subprocess
import sys

from . import nrbf

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TP = os.path.join(ROOT, "third_party", "cslua")
CSLUA_HOME = os.environ.get("CSLUA_HOME", "/opt/cslua/tools")
SKIP_DIRS = {".mono", ".import", ".godot", "bin", "obj", ".git", "_mono_referenced_assemblies"}
# reference assemblies that are part of the BCL / Godot (CoreSystem or the shim provide them, never passed as -l)
BCL_DLL = re.compile(r"^(System(\..*)?|mscorlib|netstandard|Microsoft\..*|Mono\..*|GodotSharp.*|GodotTools.*)\.dll$", re.I)


def find_sources(proj):
    out = []
    for d, dirs, files in os.walk(proj):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
        for f in sorted(files):
            if f.endswith(".cs"):
                out.append(os.path.join(d, f))
    return out


def find_libs(proj):
    """GodotSharp.dll (the project's own .mono build, else $CSLUA_HOME/refs/3.5) + third-party DLLs the export shipped"""
    gs = None
    for d, dirs, files in os.walk(os.path.join(proj, ".mono")):
        if "GodotSharp.dll" in files:
            gs = os.path.join(d, "GodotSharp.dll")
            break
    if not gs:
        c = os.path.join(CSLUA_HOME, "refs", "3.5", "GodotSharp.dll")
        gs = c if os.path.exists(c) else None
    libs = [gs] if gs else []
    # the game's own assembly (named after its .csproj) is what we compile from source
    seen = set()
    for d, dirs, files in os.walk(proj):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for f in files:
            if f.endswith(".csproj"):
                seen.add(f[:-7].lower() + ".dll")
    for sub in ("_mono_referenced_assemblies", os.path.join(".mono", "assemblies", "Release"), os.path.join(".mono", "assemblies", "Debug")):
        d = os.path.join(proj, sub)
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            if f.endswith(".dll") and not BCL_DLL.match(f) and f.lower() not in seen:
                seen.add(f.lower())
                libs.append(os.path.join(d, f))
    return libs


def launcher():
    dll = os.path.join(CSLUA_HOME, "CSharp.lua", "CSharp.lua.Launcher", "bin", "Release", "net11.0", "CSharp.lua.Launcher.dll")
    dotnet = os.path.join(CSLUA_HOME, "dotnet", "dotnet")
    if not os.path.exists(dll) or not os.path.exists(dotnet):
        raise RuntimeError("CSharp.lua toolchain not found under %s (third_party/cslua/README.md)" % CSLUA_HOME)
    return dotnet, dll


def transpile(srcs, libs, out, log):
    dotnet, dll = launcher()
    env = dict(os.environ, DOTNET_ROOT=os.path.dirname(dotnet), DOTNET_CLI_TELEMETRY_OPTOUT="1", CSLUA_LENIENT="1",
               PATH=os.path.dirname(dotnet) + os.pathsep + os.environ.get("PATH", ""))
    cmd = [dotnet, dll, "-s", ";".join(srcs), "-d", out, "-c", "-metadata", "-a"] + (["-l", ";".join(libs)] if libs else [])
    r = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
    txt = r.stdout.decode("utf-8", "replace")
    with open(log, "w") as f:
        f.write(txt)
    return r.returncode, txt


CHECK_LUA = r"""
for i = 1, #arg do
  local f = io.open(arg[i], "rb"); local s = f:read("*a"); f:close()
  local ok, e = loadstring(s, "=" .. arg[i])
  if not ok then io.write("ERR\t", arg[i], "\t", e, "\n") end
end
"""


def syntax_fix(files, gdlua, rep, rounds=8):
    """Lua 5.1 rejects a statement starting with '(' after a call ("ambiguous syntax"): end the previous statement
    with ';'. Every round re-checks the files that failed (gdlua = the runtime's own Lua, float32 numbers)."""
    if not files or not gdlua:
        return []
    chk = os.path.join(os.path.dirname(files[0]), ".check51.lua")
    with open(chk, "w") as f:
        f.write(CHECK_LUA)
    todo, bad = list(files), []
    for _ in range(rounds):
        r = subprocess.run([gdlua, chk] + todo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        errs = [l.split("\t", 2) for l in r.stdout.decode("utf-8", "replace").splitlines() if l.startswith("ERR\t")]
        todo, bad = [], []
        for _, path, msg in errs:
            m = re.match(r"[^:]*:(\d+): ambiguous syntax", msg)
            if not m:
                bad.append({"file": os.path.basename(path), "msg": msg})
                continue
            lines = open(path, encoding="utf-8").read().split("\n")
            n = int(m.group(1)) - 2
            while n >= 0 and not lines[n].strip():
                n -= 1
            if n < 0:
                bad.append({"file": os.path.basename(path), "msg": msg})
                continue
            lines[n] += ";"
            open(path, "w", encoding="utf-8").write("\n".join(lines))
            rep["semicolons"] += 1
            todo.append(path)
        if not todo:
            break
    os.unlink(chk)
    return bad


LOCAL_FN = re.compile(r"^(\s*)local function ([A-Za-z_]\w*)\(")


def _indent(s):
    return len(s) - len(s.lstrip(" "))


USINGX_RE = re.compile(r"^(\s*)(.*?)System\.usingX\(function \(([\w, ]+)\)\s*$")
# Godot 3 special key codes (SPKEY = 1 << 24 | n, n < 256) as Godot 4 codes (1 << 22 | n). Lua numbers are float32 on the
# PSP and in gdrt-sdl: 16777231 (KEY_LEFT) and 16777233 (KEY_RIGHT) both round to 16777232 (KEY_UP), so a 3.x key code
# literal can never reach the runtime intact (Project Kat: every arrow key was Up, the player could only turn). The
# runtime keeps G4 codes on the C# side (cs_godot.lua CS.key3/key4, cs_json.lua for JSON data), as gd2lua does for KEY_*.
G3KEY_RE = re.compile(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'|--\[(=*)\[.*?\]\1\]|--[^\n]*|(?<![\w.])(1677\d{4})(?![\w.])', re.S)
SPKEY3, SPKEY4 = 1 << 24, 1 << 22


def g3_key(n):
    """A Godot 3 special key code (an int) -> its Godot 4 code, else None."""
    return n - SPKEY3 + SPKEY4 if SPKEY3 < n < SPKEY3 + 256 else None


def remap_g3_keys(path, rep):
    """Integer literals that are Godot 3 special key codes -> Godot 4 codes (strings and comments untouched)."""
    s = open(path, encoding="utf-8").read()
    n = [0]

    def sub(m):
        if m.group(2) is None:
            return m.group(0)
        k = g3_key(int(m.group(2)))
        if k is None:
            return m.group(0)
        n[0] += 1
        return "%d --[[G3 key %s]]" % (k, m.group(2))
    s2 = G3KEY_RE.sub(sub, s)
    if n[0]:
        open(path, "w", encoding="utf-8").write(s2)
        rep["g3_key_literals"] = rep.get("g3_key_literals", 0) + n[0]


def godot3(proj):
    """Godot 3 project (project.godot config_version=4; Godot 4 writes 5)."""
    try:
        txt = open(os.path.join(proj, "project.godot"), encoding="utf-8", errors="replace").read()
    except OSError:
        return False
    m = re.search(r"^config_version\s*=\s*(\d+)", txt, re.M)
    return bool(m) and int(m.group(1)) < 5


def _split_args(s):
    """Lua call arguments up to the call's closing ')': ([args], text after ')'), or None (unbalanced on this line)"""
    out, depth, cur, i = [], 0, "", 0
    while i < len(s):
        c = s[i]
        if s.startswith("--[[", i):
            j = s.find("]]", i)
            if j < 0:
                return None
            cur += s[i:j + 2]
            i = j + 2
            continue
        if c in "\"'":
            j = i + 1
            while j < len(s) and s[j] != c:
                j += 2 if s[j] == "\\" else 1
            if j >= len(s):
                return None
            cur += s[i:j + 1]
            i = j + 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                out.append(cur.strip())
                return out, s[i + 1:]
        elif c == "," and depth == 0:
            out.append(cur.strip())
            cur, i = "", i + 1
            continue
        cur += c
        i += 1
    return None


def fix_using_declarations(path, rep):
    """C# 8 using declarations (`using var a = ..; using var b = new X(a);`) become
    `System.usingX(function (a, b) .. end, <expr a>, <expr b using a>)`: the later expression reads `a` before it exists
    (a nil global; Project Kat's CryptoUtils.Decrypt gave CryptoStream a nil stream). When an argument names an earlier
    parameter, evaluate them in order into locals first: `(function () local a = .. local b = .. return
    System.usingX(function (a, b) .. end, a, b) end)()` (a `do .. end` block for a bare statement); same line count."""
    lines = open(path, encoding="utf-8").read().split("\n")
    n = 0
    for i, l in enumerate(lines):
        m = USINGX_RE.match(l)
        if not m:
            continue
        ind, pre, names = m.group(1), m.group(2), [x.strip() for x in m.group(3).split(",")]
        for j in range(i + 1, len(lines)):
            if lines[j].startswith(ind + "end, "):
                break
            if lines[j].strip() and not lines[j].startswith(ind + " "):
                j = None
                break
        else:
            j = None
        if j is None:
            continue
        r = _split_args(lines[j][len(ind) + 5:])
        if not r or len(r[0]) != len(names):
            continue
        args, tail = r
        if not any(re.search(r"\b%s\b" % re.escape(names[k]), args[a]) for a in range(1, len(args)) for k in range(a)):
            continue
        decl = " ".join("local %s = %s" % (nm, a) for nm, a in zip(names, args))
        if pre.strip():
            lines[i] = "%s%s(function () %s return System.usingX(function (%s)" % (ind, pre, decl, ", ".join(names))
            lines[j] = "%send, %s) end)()%s" % (ind, ", ".join(names), tail)
        else:
            lines[i] = "%sdo %s System.usingX(function (%s)" % (ind, decl, ", ".join(names))
            lines[j] = "%send, %s) end%s" % (ind, ", ".join(names), tail)
        n += 1
    if n:
        open(path, "w", encoding="utf-8").write("\n".join(lines))
        rep["using_declarations"] = rep.get("using_declarations", 0) + n


def hoist_local_functions(path, rep):
    """C# local functions may be called above their declaration (CSharp.lua emits `local function f` in place, so an
    earlier call reaches a nil global): declare `local f` at the top of the enclosing block and move the definition
    (as `f = function(`) right before the first block-level statement that calls it. C# requires every variable the
    function captures to be assigned before that call, so its upvalues are already declared there."""
    lines = open(path, encoding="utf-8").read().split("\n")
    n = 0
    while True:
        hit = None
        for i, l in enumerate(lines):
            m = LOCAL_FN.match(l)
            if not m:
                continue
            ind, name = len(m.group(1)), m.group(2)
            j = i - 1
            while j >= 0 and (not lines[j].strip() or _indent(lines[j]) >= ind):
                j -= 1
            call = re.compile(r"(?<![\w.:])%s\(" % re.escape(name))
            first = next((k for k in range(j + 1, i) if call.search(lines[k])), None)
            if first is None:
                continue
            hit = (i, ind, name, j, first)
            break
        if hit is None:
            break
        i, ind, name, j, first = hit
        e = i
        if not lines[i].rstrip().endswith("end"):
            e = next(k for k in range(i + 1, len(lines))
                     if lines[k].strip() and _indent(lines[k]) <= ind)
            assert _indent(lines[e]) == ind and lines[e].strip().startswith("end"), (path, i, name)
        s = first
        while _indent(lines[s]) > ind or not lines[s].strip():
            s -= 1
        body = lines[i:e + 1]
        body[0] = body[0].replace("local function %s(" % name, "%s = function(" % name, 1)
        del lines[i:e + 1]
        lines[s:s] = body
        lines.insert(j + 1, " " * ind + "local " + name)
        n += 1
    if n:
        open(path, "w", encoding="utf-8").write("\n".join(lines))
        rep["hoisted_local_functions"] = rep.get("hoisted_local_functions", 0) + n


NS_RE = re.compile(r'^System\.namespace\("([^"]+)"', re.M)


def script_types(proj, srcs, lua_dir, types):
    """res://x.cs -> C# type name: Godot 3 binds a script to the class named like the file (in any namespace)"""
    by_short = {}
    for t in types:
        by_short.setdefault(t.rsplit(".", 1)[-1], []).append(t)
    out, miss = {}, []
    for p in srcs:
        base = os.path.splitext(os.path.basename(p))[0]
        res = "res://" + os.path.relpath(p, proj).replace(os.sep, "/")
        cands = by_short.get(base, [])
        lua = os.path.join(lua_dir, base + ".lua")
        ns = None
        if os.path.exists(lua):
            m = NS_RE.search(open(lua, encoding="utf-8", errors="replace").read())
            ns = m.group(1) if m else ""
        pick = None
        if ns is not None and (ns + "." + base if ns else base) in cands:
            pick = ns + "." + base if ns else base
        elif len(cands) == 1:
            pick = cands[0]
        if pick:
            out[res] = pick
        elif cands or os.path.exists(lua):
            miss.append(res)
    return out, miss


def manifest_types(lua_dir):
    p = os.path.join(lua_dir, "manifest.lua")
    if not os.path.exists(p):
        return []
    s = open(p, encoding="utf-8").read()
    m = re.search(r"types\s*=\s*\{(.*?)\n\s*\}", s, re.S)
    return re.findall(r'"([^"]+)"', m.group(1)) if m else []


def lua_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def find_gdlua(a):
    for c in [a, os.environ.get("GDLUA"), os.path.join(ROOT, "build", "gdlua")]:
        if c and os.path.exists(c):
            return c
    return shutil.which("gdlua")


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="cs2lua")
    ap.add_argument("project")
    ap.add_argument("out")
    ap.add_argument("--check", help="gdlua binary (Lua 5.1 syntax check + fix-ups); default build/gdlua")
    a = ap.parse_args(argv)
    proj, out = os.path.abspath(a.project), os.path.abspath(a.out)
    srcs = find_sources(proj)
    rep = {"files": len(srcs), "stubbed": [], "semicolons": 0, "syntax_errors": [], "unbound_scripts": []}
    if not srcs:
        print("cs2lua: no .cs files")
        return 0
    cs = os.path.join(out, "cs")
    lua_dir = os.path.join(cs, "lua")
    shutil.rmtree(cs, ignore_errors=True)
    os.makedirs(cs)
    libs = find_libs(proj)
    rep["libs"] = [os.path.basename(l) for l in libs]
    rc, txt = transpile(srcs, libs, lua_dir, os.path.join(out, "cs2lua.log"))
    rep["cycles"] = 0
    for l in txt.splitlines():
        if l.startswith("LENIENT|"):
            if "|Cycle|" in l:   # interface-graph cycle the patched name refactoring skipped (not a dropped statement)
                rep["cycles"] += 1
            else:
                rep["stubbed"].append(l[8:300])
    if rc != 0:
        errs = [l for l in txt.splitlines() if "error CS" in l or "Exception" in l][:20]
        rep["errors"] = errs
        _report(out, rep)
        print("cs2lua: CSharp.lua failed (exit %d), see %s" % (rc, os.path.join(out, "cs2lua.log")))
        for l in errs[:8]:
            print("  " + l[:240])
        return 2
    files = sorted(os.path.join(lua_dir, f) for f in os.listdir(lua_dir) if f.endswith(".lua"))
    rep["lua_files"] = len(files)
    rep["lua_bytes"] = sum(os.path.getsize(f) for f in files)
    g3 = godot3(proj)
    for f in files:
        hoist_local_functions(f, rep)
        fix_using_declarations(f, rep)
        if g3:
            remap_g3_keys(f, rep)
    rep["syntax_errors"] = syntax_fix(files, find_gdlua(a.check), rep)
    types = manifest_types(lua_dir)
    smap, miss = script_types(proj, srcs, lua_dir, types)
    rep["scripts"] = len(smap)
    rep["unbound_scripts"] = miss
    with open(os.path.join(cs, "scripts.lua"), "w") as f:
        f.write("-- cs2lua: res://x.cs -> C# type\nreturn {\n")
        for k in sorted(smap):
            f.write("  [%s] = %s,\n" % (lua_str(k), lua_str(smap[k])))
        f.write("}\n")
    # third-party assemblies without source (Karambolo.PO.dll): their root namespaces become runtime stubs (warn on use)
    roots = sorted({os.path.basename(l).split(".")[0] for l in libs[1:] if not os.path.basename(l).startswith("GodotSharp")})
    rep["stub_namespaces"] = roots
    with open(os.path.join(cs, "libs.lua"), "w") as f:
        f.write("-- cs2lua: root namespaces of referenced assemblies without source (stubbed by engine/cs.lua)\nreturn {%s}\n"
                % ", ".join(lua_str(r) for r in roots))
    shutil.copytree(os.path.join(TP, "CoreSystem.Lua", "CoreSystem"), os.path.join(cs, "CoreSystem"))
    shutil.copy(os.path.join(TP, "CoreSystem.Lua", "All.lua"), os.path.join(cs, "All.lua"))
    shutil.copytree(os.path.join(TP, "gscore"), os.path.join(cs, "gscore"), ignore=shutil.ignore_patterns("*.cs", "*.md"))
    # BinaryFormatter data files (optionally AES-encrypted with a project setting as key): baked to cs/nrbf/
    try:
        rep["nrbf"] = nrbf.bake(proj, cs)
    except Exception as e:   # a broken data file must not fail the conversion: the runtime warns on Deserialize
        rep["nrbf"] = {"files": [], "errors": ["%s: %s" % (type(e).__name__, e)]}
    for f in rep["nrbf"]["files"]:
        print("cs2lua: baked BinaryFormatter %s (%s): %d objects, %d KB Lua" % (
            f["res"], "key " + f["key"] if f["key"] else "plain", f["objects"], f["lua_bytes"] // 1024))
    for e in rep["nrbf"]["errors"]:
        print("cs2lua: nrbf: " + e)
    _report(out, rep)
    print("cs2lua: %d .cs -> %d lua files (%d KB), %d stubbed statements, %d scripts bound, %d unbound, %d syntax errors"
          % (len(srcs), len(files), rep["lua_bytes"] // 1024, len(rep["stubbed"]), len(smap), len(miss), len(rep["syntax_errors"])))
    return 1 if rep["syntax_errors"] else 0


def _report(out, rep):
    p = os.path.join(out, "report.json")
    try:
        r = json.load(open(p))
    except Exception:
        r = {}
    r["cs2lua"] = rep
    with open(p, "w") as f:
        json.dump(r, f, indent=1)
