import argparse
import collections
import json
import os
import subprocess
import tempfile
import time

from .project import Project
from .emit import emit_module


def out_path(outdir, res, proj=None):
    if proj is not None and res in proj.lua_rel:
        return os.path.join(outdir, "gd", proj.lua_rel[res] + ".lua")
    return os.path.join(outdir, "gd", res[6:] + ".lua")


def transpile(project, outdir, godot=None, minor=None, only=None, gd_src=None):
    t0 = time.time()
    proj = Project(project, godot, minor)
    gd_src = gd_src or os.path.join(outdir, "gd_src")
    if os.path.isdir(gd_src):
        proj.add_builtin_sources(gd_src)
    files = None
    if only:
        files = [proj.path_of(r) if r.startswith("res://") else r for r in only]
    proj.scan(files)
    missing = collections.Counter()
    stats = collections.Counter()
    errors = dict(proj.errors)
    written = []
    for res, ci in sorted(proj.scripts.items()):
        if ci is None:
            continue
        if files is not None and res not in proj.extra_src and proj.path_of(res) not in [os.path.abspath(f) for f in files]:
            continue
        try:
            code, em = emit_module(proj, ci)
        except Exception as e:  # emitter bug: keep going, report it
            errors[res] = "emit: %s: %s" % (type(e).__name__, e)
            continue
        missing.update(em.missing)
        stats.update(em.stats)
        p = out_path(outdir, res, proj)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(code)
        lm = p[:-4] + ".lmap"   # x.gd.lua -> x.gd.lmap: "<lua line> <gd line>" (runtime gdrt.tbmap, runtime/PLAYLOG.md)
        if getattr(em, "lmap", None):
            with open(lm, "w") as f:
                f.write("".join("%d %d\n" % e for e in em.lmap))
        elif os.path.exists(lm):
            os.unlink(lm)
        written.append(p)
    write_names(proj, outdir)
    rep = {"godot": proj.major, "minor": proj.minor, "scripts": len(proj.scripts), "written": len(written),
           "errors": errors, "missing_api": dict(missing.most_common()), "stats": dict(stats), "secs": round(time.time() - t0, 2)}
    return rep, written


def write_names(proj, outdir):
    """gd/xnames.lua, only for projects that use Expression: per class the property names Godot has, per script the constants that are
    null, so that expression.lua can tell a name that is not there (the run fails) from one whose value gdrt does not know."""
    p = os.path.join(outdir, "gd", "xnames.lua")
    if not proj.uses_expression:
        if os.path.exists(p):
            os.unlink(p)
        return
    lines = {}
    for cls, d in proj.api.db.classes.items():
        names = [n for n in d.get("props", {}) if n.isidentifier()]
        if names:
            lines.setdefault(proj.api.native_name(cls), []).extend(names)

    def nulls(ci):
        for c in ci.node.consts:
            if c.v is not None and c.v.k == "null":
                yield c.name
        for ic in ci.inner.values():
            yield from nulls(ic)
    for res, ci in proj.scripts.items():
        names = list(nulls(ci)) if ci is not None else []
        if names:
            lines[res] = names
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write("return [==[\n\n%s\n]==]\n" %   # (Lua drops the first newline; every line is found by the one before it)
                "\n".join("%s|%s|" % (k, "|".join(sorted(set(v)))) for k, v in sorted(lines.items())))


def syntax_check(lua, files):
    """-> {file: error} using `lua -e` loadfile over all files"""
    if not files:
        return {}
    with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False) as f:
        f.write("for _, p in ipairs(arg) do local fn, err = loadfile(p) if not fn then print('ERR\\t' .. p .. '\\t' .. err:gsub('\\n', ' ')) end end\n")
        chk = f.name
    bad = {}
    try:
        for i in range(0, len(files), 200):
            out = subprocess.run([lua, chk] + files[i:i + 200], capture_output=True, text=True).stdout
            for line in out.splitlines():
                if line.startswith("ERR\t"):
                    _, p, err = line.split("\t", 2)
                    bad[p] = err
    finally:
        os.unlink(chk)
    return bad


def repack(outdir):
    """A PSP package (gdimport --target psp) has psp_assets.pak, written before the scripts existed: rewrite it so the
    gd/**.gd.lua scripts are in it too (ARCH §1: every .lua is in the pak; a loose file costs a file open per load on
    the PSP). Returns (files, bytes) or None when there is no pak."""
    if not os.path.exists(os.path.join(outdir, "psp_assets.pak")):
        return None
    import importlib.util
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "importer", "gdimport", "pak.py")
    spec = importlib.util.spec_from_file_location("gdimport_pak", p)
    pak = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pak)
    return pak.write(outdir)


def main(argv):
    ap = argparse.ArgumentParser(prog="gd2lua")
    ap.add_argument("project")
    ap.add_argument("outdir")
    ap.add_argument("--godot", type=int)
    ap.add_argument("--minor")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--gd-src", help="dir of WP-I built-in script sources (default <outdir>/gd_src)")
    ap.add_argument("--check", help="Lua interpreter for a syntax load of every output")
    ap.add_argument("-q", action="store_true")
    a = ap.parse_args(argv)
    rep, written = transpile(a.project, a.outdir, a.godot, a.minor, a.only, a.gd_src)
    if a.check:
        rep["syntax_errors"] = syntax_check(a.check, written)
    rp = os.path.join(a.outdir, "report.json")
    full = {}
    if os.path.exists(rp):
        try:
            full = json.load(open(rp))
        except ValueError:
            full = {}
    full["gd2lua"] = rep
    os.makedirs(a.outdir, exist_ok=True)
    with open(rp, "w") as f:
        json.dump(full, f, indent=1)
    repacked = repack(a.outdir)
    if not a.q:
        print("gd2lua: %d scripts, %d written, %d parse/emit errors, %d syntax errors, %d missing api names (%.1fs)" % (
            rep["scripts"], rep["written"], len(rep["errors"]), len(rep.get("syntax_errors", {})), len(rep["missing_api"]), rep["secs"]))
        if repacked:
            print("gd2lua: psp_assets.pak rewritten with the scripts (%d files, %d bytes)" % repacked)
    return 0 if not rep["errors"] and not rep.get("syntax_errors") else 1
