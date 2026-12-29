"""gdconvert pipeline: source -> (GDRE, + extra resource packs) -> gdimport -> gd2lua -> (cs2lua: Godot 3 Mono C#) ->
bytecode (gdlua) -> one psp_assets.pak + godot.json.
Everything runs in this process except GDRE and gdlua (native tools), so a frozen desktop app can call main() from its
worker; the importer's and transpiler's prints go to <out>/gdconvert.log (fd level, child processes included) while
stdout carries only the JSON progress lines."""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

from common import lpak
from common.abi import ABI
from . import pck as pckmod
from . import pckfix, source

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STREAM_MIN = 512 * 1024          # pcore_audio STATIC_FILE_MAX: larger MP3s are streamed from a real file, kept loose
SKIP_TOP = {"report.json", "report.html", "psp_assets.pak", "gdrt.ini", "controls.cfg", "replay.json", "cs2lua.log"}
SKIP_DIRS = {"gd_src", "save", "log"}
FORMAT = 1                       # godot.json layout version
EXIT_OK, EXIT_CRASH, EXIT_REFUSED, EXIT_INPUT = 0, 1, 2, 3
GDRE_TIMEOUT, GDLUA_TIMEOUT = 900, 600


class Progress:
    """JSON lines on the real stdout: {"event": "progress", "stage", "pct", "msg"}, then one "done" or "error"."""
    def __init__(self, fd, enabled=True):
        self.fd, self.enabled = fd, enabled

    def emit(self, **kw):
        if self.enabled:
            os.write(self.fd, (json.dumps(kw, ensure_ascii=False) + "\n").encode("utf-8"))

    def stage(self, stage, pct, msg=""):
        self.emit(event="progress", stage=stage, pct=pct, msg=msg)


def converter_commit():
    """The converter build: $GDCONVERT_COMMIT, else PIN.json (vendored copy in PSPURP), else git."""
    if os.environ.get("GDCONVERT_COMMIT"):
        return os.environ["GDCONVERT_COMMIT"]
    pin = os.path.join(REPO, "PIN.json")
    if os.path.exists(pin):
        try:
            return json.load(open(pin)).get("commit") or "unknown"
        except ValueError:
            pass
    try:
        return subprocess.run(["git", "-C", REPO, "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              timeout=10).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def find_tool(given, env, names):
    if given:
        return given if os.path.exists(given) else None
    if os.environ.get(env):              # set: that one or none (tests and the app pin the tool)
        return os.environ[env] if os.path.exists(os.environ[env]) else None
    for n in names:
        p = n if os.path.isabs(n) else shutil.which(n)
        if p and os.path.exists(p):
            return p
    return None


@contextlib.contextmanager
def fd_redirect(logf):
    """fd 1 and 2 -> logf for the block (children too); the old fds come back after"""
    sys.stdout.flush()
    sys.stderr.flush()
    o1, o2 = os.dup(1), os.dup(2)
    try:
        os.dup2(logf.fileno(), 1)
        os.dup2(logf.fileno(), 2)
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(o1, 1)
        os.dup2(o2, 2)
        os.close(o1)
        os.close(o2)


def _paths():
    for p in (REPO, os.path.join(REPO, "importer"), os.path.join(REPO, "transpiler")):
        if p not in sys.path:
            sys.path.insert(0, p)


def run_gdre(gdre, p, dst, log):
    """GDRE's full recovery of a pack (pck.Pck) into dst, emptied first. A pack with files outside res:// goes through a corrected
    copy beside dst (pckfix.py), removed after. The copy is a new file: the source itself may lie in the work folder."""
    shutil.rmtree(dst, ignore_errors=True)
    os.makedirs(dst)
    fd, copy = tempfile.mkstemp(prefix="corrected-", suffix=".pck", dir=os.path.dirname(os.path.abspath(dst)))
    os.close(fd)
    try:
        rw = pckfix.inside(p, copy, log)
        cmd = [gdre, "--headless", "--recover=" + (copy if rw else p.path), "--output=" + dst]
        log.write("$ %s\n" % " ".join(cmd))
        log.flush()
        r = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, timeout=GDRE_TIMEOUT, stdin=subprocess.DEVNULL)
    finally:
        os.remove(copy)
    if rw:
        pckfix.fix_tree(dst, rw)
    for p in pckfix.shared_sources(dst):
        log.write("source shared by two .import files copied: %s\n" % p)
    return r


def recover(gdre, src, dst, log):
    """GDRE full recovery of a pck / executable into dst (a project dir)."""
    r = run_gdre(gdre, src.pck, dst, log)
    if not os.path.exists(os.path.join(dst, "project.godot")):
        raise RuntimeError("GDRE recovered no project.godot (exit %d)" % r.returncode)
    for junk in (".autoconverted", os.path.join(".godot", "exported")):
        shutil.rmtree(os.path.join(dst, junk), ignore_errors=True)
    return dst


def cs_toolchain():
    """the cs2lua toolchain (.NET SDK + CSharp.lua launcher under $CSLUA_HOME) is installed: Godot 3 Mono games convert"""
    _paths()
    try:
        from cs2lua import driver
        driver.launcher()
        return True
    except Exception:                                             # noqa: BLE001 - missing toolchain / import problem
        return False


def recover_pack(gdre, path, dst, log):
    """GDRE recovery of an extra resource pack into dst (True when it produced any file)"""
    run_gdre(gdre, pckmod.read(path), dst, log)
    return any(f != "gdre_export.log" for _, _, fn in os.walk(dst) for f in fn)


def merge_pack(rec, proj):
    """copy a recovered pack's files over the project (a later pack replaces files, as load_resource_pack does);
    its own project settings, GDRE's log and per-project caches stay out. -> files copied"""
    n = 0
    for dp, dn, fn in os.walk(rec):
        rel_dir = os.path.relpath(dp, rec).replace(os.sep, "/")
        if rel_dir == ".":
            dn[:] = [x for x in dn if x != ".autoconverted"]
        elif rel_dir == ".godot":
            dn[:] = [x for x in dn if x != "exported"]
        for f in fn:
            rel = f if rel_dir == "." else rel_dir + "/" + f
            if rel in ("project.godot", "project.binary", "gdre_export.log") or rel_dir == ".godot":
                continue
            t = os.path.join(proj, *rel.split("/"))
            os.makedirs(os.path.dirname(t), exist_ok=True)
            shutil.copyfile(os.path.join(dp, f), t)
            n += 1
    return n


def merge_packs(src, proj, gdre, work, keep_translations, log, prog):
    """extra resource packs of an export (the game loads them with load_resource_pack): recovered and merged into the
    project; translation packs are dropped unless keep_translations. -> {"merged", "dropped", "failed"} or None"""
    packs = source.extra_packs(src)
    if not packs:
        return None
    if not source.loads_packs(proj):
        log.write("extra packs not merged (the game never calls load_resource_pack): %s\n"
                  % ", ".join(os.path.basename(p) for p, _ in packs))
        return None
    res = {"merged": [], "dropped": [], "failed": []}
    root = os.path.dirname(os.path.abspath(src.path))
    for i, (p, x) in enumerate(packs):
        rel = os.path.relpath(p, root).replace(os.sep, "/")
        if not keep_translations and source.is_translation_pack(p, x):
            res["dropped"].append(rel)
            continue
        prog.stage("recover", 10 + 12 * i // len(packs), "pack " + rel)
        rec = os.path.join(work, "packs", "%02d" % i)
        if recover_pack(gdre, p, rec, log):
            log.write("merged %s: %d files\n" % (rel, merge_pack(rec, proj)))
            res["merged"].append(rel)
        else:
            res["failed"].append(rel)
        shutil.rmtree(rec, ignore_errors=True)
    return res


def run_cs2lua(proj, pkg, gdlua, log):
    """C# -> pkg/cs/ (transpiler/cs2lua); -> its report section. A CSharp.lua failure is a crash."""
    from cs2lua import driver as csd
    with fd_redirect(log):
        rc = csd.main([proj, pkg] + (["--check", gdlua] if gdlua else []))
    lp = os.path.join(pkg, "cs2lua.log")
    if os.path.exists(lp):
        log.write("---- cs2lua.log\n")
        with open(lp, encoding="utf-8", errors="replace") as f:
            shutil.copyfileobj(f, log)
        log.write("---- end cs2lua.log\n")
    try:
        rep = json.load(open(os.path.join(pkg, "report.json"))).get("cs2lua") or {}
    except (OSError, ValueError):
        rep = {}
    if rc == 2 or rep.get("errors"):
        raise RuntimeError("cs2lua: CSharp.lua failed: %s" % "; ".join((rep.get("errors") or ["exit %d" % rc])[:3]))
    return rep


def cs_summary(rep):
    """godot.json "csharp": the cs2lua report in counts"""
    return {"godot": 3, "files": rep.get("files", 0), "lua_files": rep.get("lua_files", 0),
            "lua_kb": rep.get("lua_bytes", 0) // 1024, "scripts": rep.get("scripts", 0),
            "unbound_scripts": len(rep.get("unbound_scripts") or []), "stubbed": len(rep.get("stubbed") or []),
            "syntax_errors": len(rep.get("syntax_errors") or []), "stub_namespaces": rep.get("stub_namespaces") or []}


def pack(pkg, out):
    """pkg (gdimport + gd2lua + mkgamebc output) -> out/psp_assets.pak + streamed MP3s. Returns (card files, pak entries)."""
    pak = lpak.read(os.path.join(pkg, "psp_assets.pak")) if os.path.exists(os.path.join(pkg, "psp_assets.pak")) else {}
    files, loose = {}, []
    for dp, dn, fn in os.walk(pkg):
        rel_dir = os.path.relpath(dp, pkg)
        if rel_dir == ".":
            dn[:] = [x for x in dn if x not in SKIP_DIRS]
        for f in fn:
            rel = os.path.normpath(os.path.join(rel_dir, f)).replace(os.sep, "/")
            if rel in SKIP_TOP:
                continue
            p = os.path.join(dp, f)
            if rel.lower().endswith(".mp3") and os.path.getsize(p) > STREAM_MIN:
                loose.append(rel)
                continue
            with open(p, "rb") as fh:
                files[rel] = fh.read()
    for rel, d in pak.items():           # bytecode (mkgamebc) and packed copies win over the loose files
        if rel not in loose:
            files[rel] = d
    if "gd/manifest.lua" not in files:
        raise RuntimeError("conversion produced no gd/manifest.lua")
    lpak.write(os.path.join(out, "psp_assets.pak"), files)
    for rel in loose:
        os.makedirs(os.path.dirname(os.path.join(out, rel)) or out, exist_ok=True)
        shutil.copy(os.path.join(pkg, rel), os.path.join(out, rel))
    return ["psp_assets.pak"] + sorted(loose), len(files)


OUT_FILES = ("psp_assets.pak", "godot.json", "gdconvert.log", "report.json", "icon.png")


def clean_out(out):
    """a re-conversion replaces the previous output: only files gdconvert wrote (out may hold the user's save/, gdrt.ini)"""
    old = []
    try:
        old = json.load(open(os.path.join(out, "godot.json"))).get("card_files") or []
    except (OSError, ValueError):
        pass
    for rel in set(OUT_FILES) | set(old):
        p = os.path.normpath(os.path.join(out, rel))
        if p.startswith(out + os.sep) and os.path.isfile(p):
            os.remove(p)
            d = os.path.dirname(p)
            while d != out and os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
                d = os.path.dirname(d)


def write_icon(proj_dir, out):
    """the project's icon as out/icon.png (desktop cover candidate); None when there is none / it can't be read"""
    from common.project import Project
    try:
        icon = Project(proj_dir).get("application/config/icon")
    except OSError:
        return None
    if not isinstance(icon, str) or not icon.startswith("res://"):
        return None
    p = os.path.join(proj_dir, icon[6:])
    if not os.path.isfile(p):
        return None
    try:
        from gdimport import textures
        im = textures.load_image(p)
        im.convert("RGBA").save(os.path.join(out, "icon.png"))
        return "icon.png"
    except Exception:                                             # noqa: BLE001 - no icon is fine
        return None


def verdict_of(rep):
    imp = rep.get("import") or {}
    t = rep.get("gd2lua") or {}
    cs = rep.get("cs2lua") or {}
    missing = list((t.get("missing_api") or {}).keys())
    missing += ["node:" + k for k in (imp.get("unknown_nodes") or {})]
    missing += ["node:" + k for k in (imp.get("partial") or [])]
    missing += ["cs:" + str(k) for k in (cs.get("unbound_scripts") or [])]
    problems = len(t.get("errors") or []) + len(imp.get("errors") or [])
    problems += len(cs.get("syntax_errors") or []) + len(cs.get("stubbed") or [])
    return ("warn" if missing or problems else "ok"), missing, problems


def run(a, prog):
    t0 = time.time()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    clean_out(out)
    log_path = os.path.join(out, "gdconvert.log")
    log = open(log_path, "w", buffering=1)
    work = a.work or tempfile.mkdtemp(prefix="gdconvert-")
    os.makedirs(work, exist_ok=True)
    info = {"format": FORMAT, "abi": ABI, "converter": converter_commit(), "source": {"path": os.path.abspath(a.src)},
            "options": {"budget_mb": a.budget, "scale_mode": a.scale_mode, "screen_fit": a.screen_fit}}

    def finish(code, **kw):
        info.update(kw)
        info["seconds"] = round(time.time() - t0, 1)
        info["log"] = log_path
        with open(os.path.join(out, "godot.json"), "w") as f:
            json.dump(info, f, indent=1, ensure_ascii=False)
        log.close()
        if not a.keep_work and not a.work:
            shutil.rmtree(work, ignore_errors=True)
        return code

    try:
        _paths()
        prog.stage("detect", 2, os.path.basename(a.src))
        named = a.gdlua or os.environ.get("GDLUA")
        if named and named != "none" and not os.path.isfile(named):     # a wrong path must not end as a slower game (friction f44)
            raise source.Refused("needs:gdlua", named)
        csharp_ok = cs_toolchain()
        src = source.resolve(a.src, work, csharp_ok)
        info["source"].update(kind=src.kind, engine=src.engine)
        proj = src.project_dir
        cs = src.csharp
        packs = None
        if proj is None:
            gdre = find_tool(a.gdre, "GDRE_TOOLS", ["gdre_tools", "gdre_tools.x86_64", "gdre_tools.exe"])
            if not gdre:
                raise source.Refused("needs:gdre")
            prog.stage("recover", 8, "GDRE")
            proj = recover(gdre, src, os.path.join(work, "project"), log)
            cs = source.check_project(proj, csharp_ok) or cs
            packs = merge_packs(src, proj, gdre, work, getattr(a, "keep_translations", False), log, prog)
            if packs:
                info["packs"] = packs
        pkg = os.path.join(work, "pkg")
        shutil.rmtree(pkg, ignore_errors=True)
        os.environ["GDPSP_SVG"] = a.svg
        if getattr(a, "music_kbps", None):
            os.environ["GDPSP_MUSIC_KBPS"] = str(a.music_kbps)
        if getattr(a, "sfx_rate", None):
            os.environ["GDPSP_SFX_RATE"] = str(a.sfx_rate)
        prog.stage("import", 25, "scenes, textures, audio")
        from gdimport.importer import Importer
        from gdimport import noisebake
        gdlua = noisebake.GDLUA = find_tool(a.gdlua, "GDLUA", [os.path.join(REPO, "build", "gdlua"), "gdlua", "gdlua.exe"])
        with fd_redirect(log):
            imp = Importer(proj, pkg, "psp", int(a.budget * 1024 * 1024), 8, True, a.jobs, None, True, src.engine,
                           a.scale_mode, a.screen_fit)
            imp.tex_use = getattr(a, "tex_use", None)
            imp = imp.run()
        man = imp.man
        prog.stage("transpile", 60, "GDScript -> Lua")
        from gd2lua import driver
        with fd_redirect(log):
            driver.main([proj, pkg, "--gd-src", os.path.join(pkg, "gd_src")])

        cs_rep = None
        if cs:
            prog.stage("transpile", 70, "C# -> Lua")
            cs_rep = run_cs2lua(proj, pkg, gdlua, log)
        from gdimport import fxbake
        prog.stage("shaders", 78)
        player = find_tool(None, "GDRT", [os.path.join(REPO, "build", "gdrt-sdl"), "gdrt-sdl", "gdrt-sdl.exe"])
        try:
            fxb = fxbake.bake(pkg, player) if player else {"note": "no desktop player: shaders are baked while the game runs"}
        except Exception as e:                                  # noqa: BLE001 - only speed is lost
            fxb = {"note": "failed: %s" % e}
        log.write("shader bakes: %s\n" % fxb)
        prog.stage("bytecode", 80)
        bytecode = False
        if gdlua:
            lst = os.path.join(work, "loose_lua.txt")
            with open(lst, "w") as f:       # loose gd/**/*.lua + cs/**/*.lua for mkgamebc (no `find` on Windows)
                for top in ("gd", "cs"):
                    for dp, _, fn in os.walk(os.path.join(pkg, top)):
                        for x in sorted(fn):
                            if x.endswith(".lua"):
                                f.write(os.path.relpath(os.path.join(dp, x), pkg).replace(os.sep, "/") + "\n")
            cmd = [gdlua, os.path.join(REPO, "runtime", "tools", "mkgamebc.lua"), pkg, "4", lst]
            log.write("$ %s\n" % " ".join(cmd))
            log.flush()
            r = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, timeout=GDLUA_TIMEOUT, stdin=subprocess.DEVNULL)
            if r.returncode:
                raise RuntimeError("gdlua bytecode step failed (exit %d)" % r.returncode)
            bytecode = True
        else:
            log.write("gdlua not found: game Lua stays source (slower boot)\n")
        prog.stage("pack", 90)
        card, entries = pack(pkg, out)
        rep = json.load(open(os.path.join(pkg, "report.json")))
        rep = {"import": imp.report, "gd2lua": rep.get("gd2lua"), "fxbake": fxb}
        if cs_rep is not None:
            rep["cs2lua"] = cs_rep
            info["csharp"] = cs_summary(cs_rep)
        verdict, missing, problems = verdict_of(rep)
        icon = write_icon(proj, out)
        sz = sum(os.path.getsize(os.path.join(out, f)) for f in card)
        info.update(
            title=str(man.get("name") or os.path.basename(proj.rstrip("/\\"))),
            icon=icon, godot=man.get("godot"), engine=man.get("engine") or src.engine,
            verdict=verdict, missing=missing[:60], problems=problems,
            budget_mb=a.budget, tex_est_kb=int((imp.stats or {}).get("tex_est_16bit", 0)) // 1024,
            scale_mode=man.get("scale_mode"), screen_fit=man.get("screen_fit_mode"), tex_filter=man.get("tex_filter"),
            viewport=[(man.get("viewport") or {}).get("w"), (man.get("viewport") or {}).get("h")],
            controls={"actions": list(man.get("input_order") or []), "psp_map": man.get("psp_map") or {},
                      "psp_keys": man.get("psp_keys") or {},
                      "mouse_ui": getattr(imp, "mouse_ui", None) or {"mouse": False}},
            bytecode=bytecode, card_files=card, card_bytes=sz,
            card_kb=sum(-(-os.path.getsize(os.path.join(out, f)) // 32768) * 32 for f in card), pak_entries=entries)
        with open(os.path.join(out, "report.json"), "w") as f:
            json.dump(rep, f, indent=1, default=str)
        code = finish(EXIT_OK)
        prog.emit(event="done", ok=True, verdict=verdict, title=info["title"], engine=info["engine"],
                  missing=missing[:20], card_bytes=sz, bytecode=bytecode, godot_json=os.path.join(out, "godot.json"))
        return code
    except source.Refused as e:
        code = EXIT_INPUT if e.reason.startswith("needs:") or e.reason == "unsupported:not_godot" else EXIT_REFUSED
        log.write("refused: %s (%s)\n" % (e.reason, e.detail))
        for f in ("psp_assets.pak",):
            if os.path.exists(os.path.join(out, f)):
                os.remove(os.path.join(out, f))
        finish(code, verdict="fail", reason=e.reason, message=e.message, detail=str(e.detail))
        prog.emit(event="error", reason=e.reason, message=e.message, detail=str(e.detail))
        return code
    except Exception as e:                                          # noqa: BLE001 - reported as "Couldn't convert"
        log.write(traceback.format_exc())
        msg = "Couldn't convert this game (details in %s)" % log_path
        finish(EXIT_CRASH, verdict="fail", reason="crash", message=msg, detail="%s: %s" % (type(e).__name__, e))
        prog.emit(event="error", reason="crash", message=msg, detail="%s: %s" % (type(e).__name__, e), log=log_path)
        return EXIT_CRASH
