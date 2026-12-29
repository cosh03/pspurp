#!/usr/bin/env python3
"""3D mesh dump with the game's real Godot (server): contract work/3d/M3D.md section 1.

usage: python3 -I importer/m3d_export.py <project> <dumpdir> [--godot <ver>] [--timeout 600] [--reimport] [--xvfb]
Reuses/creates the ref/run.py scratch copy ($PSPREF_SCRATCH/<name>@<ver>, imported by the editor), drops
importer/addons/pspm3d/export{3,4}.gd into it as res://addons/pspm3d/ and runs it as a -s SceneTree script
(G4 --headless, --xvfb: under xvfb-run with opengl3; G3 under xvfb-run with GLES2), in its own process group with a
timeout (the group is killed after). Output: <dumpdir>/dump.json, img/N.png, log.txt. gdimport --m3d <dumpdir> reads it.
"""
import argparse, importlib.util, json, os, shutil, sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


def _ref():
    spec = importlib.util.spec_from_file_location("ref_run", os.path.join(REPO, "ref", "run.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("project"); ap.add_argument("dumpdir")
    ap.add_argument("--godot", help="engine version (default: as ref/run.py picks it)")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--reimport", action="store_true")
    ap.add_argument("--xvfb", action="store_true", help="G4: run under xvfb-run with opengl3 instead of --headless")
    a = ap.parse_args(argv)
    R = _ref()
    R.exit_on_signals()
    src = R.find_project(os.path.abspath(a.project))
    text = open(os.path.join(src, "project.godot"), encoding="utf-8", errors="replace").read()
    major = R.major_of_project(text)
    if major not in (3, 4):
        raise SystemExit("not a Godot 3/4 project: " + src)
    ver = R.pick_godot(major, R.minor_of_project(text), a.godot, R.git_date(src) if major == 3 else None)
    godot = os.path.join(R.GODOT_DIR, ver, "godot")
    out = os.path.abspath(a.dumpdir)
    shutil.rmtree(os.path.join(out, "img"), ignore_errors=True)
    os.makedirs(out, exist_ok=True)
    for f in ("dump.json",):
        if os.path.exists(os.path.join(out, f)):
            os.remove(os.path.join(out, f))
    log = os.path.join(out, "log.txt")
    open(log, "w").close()
    proj = os.path.join(R.SCRATCH, "%s@%s" % (R.scratch_name(a.project, src), ver))
    fresh = a.reimport or not os.path.isdir(proj)
    if fresh:
        shutil.rmtree(proj, ignore_errors=True)
        shutil.copytree(src, proj, symlinks=True, ignore=shutil.ignore_patterns(".git", ".godot", ".import", "*.import.tmp"))
    w, h = R.window_size(text, major)
    # own start number: see ref/run.py
    xvfb = ["xvfb-run", "-a", "-n", str(100 + os.getpid() % 20000), "-s", "-screen 0 %dx%dx24" % (max(w, 640) + 64, max(h, 480) + 64)]
    env = dict(os.environ, LIBGL_ALWAYS_SOFTWARE="1", PSPM3D_OUT=out)
    env.pop("PSPREF_CFG", None)
    meta = {"godot": ver, "project": src, "scratch": proj, "steps": {}}
    if fresh or R.imported_count(proj, major) == 0:
        R.import_project(proj, godot, ver, major, xvfb, env, log, min(a.timeout, 300), meta)
    ad = os.path.join(proj, "addons", "pspm3d")
    os.makedirs(ad, exist_ok=True)
    shutil.copy(os.path.join(HERE, "addons", "pspm3d", "export%d.gd" % major), os.path.join(ad, "export%d.gd" % major))
    script = "res://addons/pspm3d/export%d.gd" % major
    if major == 4 and not a.xvfb:
        cmd = [godot, "--headless", "--path", proj, "-s", script]
    elif major == 4:
        cmd = xvfb + [godot, "--path", proj, "--rendering-driver", "opengl3", "--audio-driver", "Dummy", "-s", script]
    else:
        cmd = xvfb + [godot, "--path", proj, "--video-driver", "GLES2", "--audio-driver", "Dummy", "-s", script]
    meta["steps"]["export"] = R.run(cmd, log, a.timeout, env, cwd=proj)
    dump = os.path.join(out, "dump.json")
    if not os.path.exists(dump):
        print(json.dumps(meta))
        raise SystemExit("m3d_export: no dump.json (log %s)" % log)
    d = json.load(open(dump))
    meta.update(meshes=len(d.get("meshes", {})), scenes=len(d.get("scenes", {})), images=len(d.get("images", {})),
                empty=sum(1 for m in d.get("meshes", {}).values() for s in m["surfaces"] if not s.get("v")))
    json.dump(meta, open(os.path.join(out, "meta.json"), "w"), indent=1)
    print(json.dumps(meta))
    return 0


if __name__ == "__main__":
    sys.exit(main())
