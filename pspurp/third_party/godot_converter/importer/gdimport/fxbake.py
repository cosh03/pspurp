"""Shader bakes at import (after gd2lua): the desktop player draws every scene with the values stored in it
(runtime/tools/fxbake.lua) and the pictures its canvas shaders and colour grades give go into the package, so the PSP loads them
instead of working them out (runtime/c/shfx.c "bakes made at import"; seconds in a room load).

  python3 -I importer/gdimport/fxbake.py <pkg> [player] [runtime/lua]

Without a player (build/gdrt-sdl, $GDRT) nothing is written and the game bakes while it runs, as before.
gd/shfx/bakes.bin: "GSB2", u32 bakes, u32 class records, then {u64 key, u16 w, h, u16 asked w, h, u32 file, u32 0} by key and size, and the records;
gd/shfx/b<file>.png: the pictures (equal ones once); manifest shfx_bake."""
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MARK = 'shfx_bake="gd/shfx/bakes.bin",'
STILL = re.compile(r'shfx_still=\{(?:\["[^"\n]*"\]=\{(?:\["\w+"\]=1,)*\},)*\},')   # parameters of whole-screen effects that change nothing shown (fxbake.lua)


def still_mark(lines):
    t = {}
    for ln in lines:
        m = re.fullmatch(r"([\w./-]+) (\w+)", ln.strip())
        if m:
            t.setdefault(m.group(1), set()).add(m.group(2))
    return "shfx_still={%s}," % "".join('["%s"]={%s},' % (f, "".join('["%s"]=1,' % n for n in sorted(v))) for f, v in sorted(t.items())) if t else ""
GRACE = 15                                                     # s after the player's own limit ($FXBAKE_SECS): then it is stopped from here


def write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def secs():
    try:
        return max(1.0, float(os.environ.get("FXBAKE_SECS") or 60))
    except ValueError:
        return 60.0


def bake(pkg, player=None, rt=None, timeout=None):
    """-> {"pictures", "kb", "same", "classes", "s", "note"} | {"note": why not}
    timeout: s, then the player is killed (one endless picture or loop); what it had finished by then is kept"""
    timeout = timeout or secs() + GRACE
    sys.path.insert(0, os.path.join(REPO, "importer"))
    from PIL import Image

    from gdimport import pak, textures
    man_p = os.path.join(pkg, "gd", "manifest.lua")
    man = open(man_p, encoding="utf-8").read()
    d = os.path.join(pkg, "gd", "shfx")
    if not re.search(r"\bshfx\s*=\s*\{", man) or not os.path.isdir(d):
        return {"note": "no canvas shaders"}
    man = STILL.sub("", man.replace(MARK, "", 1), count=1)

    for f in os.listdir(d):
        if f == "bakes.bin" or re.fullmatch(r"b\d+\.png", f):
            os.remove(os.path.join(d, f))

    def pack(add=()):                                          # the pak wins over loose files: same change there
        pak.update(pkg, lambda n: n == "gd/shfx/bakes.bin" or re.fullmatch(r"gd/shfx/b\d+\.png", n), ["gd/manifest.lua", *add])
    player = player or os.environ.get("GDRT") or os.path.join(REPO, "build", "gdrt-sdl")
    if not os.path.exists(player):
        write(man_p, man)
        pack()
        return {"note": "no desktop player (%s): shaders are baked while the game runs" % player}
    t0 = time.time()
    tmp = tempfile.mkdtemp(prefix="fxbake-")
    try:
        write(man_p, man)
        cmd = [os.path.abspath(player), os.path.abspath(pkg), "--script", os.path.join(REPO, "runtime", "tools", "fxbake.lua"), "--bake", tmp, "--headless",
               "--audio", "none", "--no-playlog", "--fixed-fps", "30", "--tex-cap", "2000", "--out", os.path.join(tmp, "out"), "--rt", os.path.abspath(rt or os.path.join(REPO, "runtime", "lua"))]
        try:
            r = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
            note = [ln for ln in r.stdout.splitlines() if "fxbake:" in ln][-3:]
            if r.returncode:
                note.append("player exit %d: %s" % (r.returncode, r.stderr[-200:]))
        except subprocess.TimeoutExpired:
            note = ["stopped after %d s, the rest is baked by the player" % timeout]
        except OSError as e:
            note = ["player did not start: %s" % e]
        try:
            lines = open(os.path.join(tmp, "bakes.txt"), encoding="utf-8", errors="replace").read().split("\n")[:-1]   # (a line cut off has no end)
        except OSError:
            lines = []
        try:
            still = still_mark(open(os.path.join(tmp, "still.txt"), encoding="utf-8", errors="replace").read().split("\n"))
        except OSError:
            still = ""
        bk, cls, files, done, kb, size = {}, {}, {}, {}, 0, 0   # bk: (key, asked w, asked h) -> (w, h, file); done: the player's number of a picture -> file
        for ln in lines:
            p = ln.split(" ")
            if p[0] == "size":
                size = int(p[1])
            elif p[0] == "same" and len(p) == 4:
                bk.setdefault((int(p[1], 16), int(p[2]), int(p[3])), (0, 0, 0))
            elif p[0] == "class" and len(p) == 2 and len(p[1]) == size * 2:
                b = bytes.fromhex(p[1])
                cls.setdefault(b[:4], b)
            elif p[0] == "bake" and len(p) >= 7:
                k, w, h, n = (int(p[1], 16), int(p[2]), int(p[3])), int(p[4]), int(p[5]), p[6]
                if bk.get(k, (0,))[0] or not (0 < w < 65535 and 0 < h < 65535 and k[1] < 65535 and k[2] < 65535):
                    continue
                if n not in done:
                    src = os.path.join(tmp, n + ".rgba")
                    px = open(src, "rb").read() if os.path.exists(src) else b""
                    if len(px) != w * h * 4:                   # (disk full)
                        continue
                    os.remove(src)
                    s = hashlib.sha1(px + b"%d" % w).digest()
                    if s not in files:
                        files[s] = len(files)
                        im = Image.frombytes("RGBA", (w, h), px)

                        pal = textures._to_palette(im)
                        out = os.path.join(d, "b%d.png" % files[s])
                        (pal or im).save(out, "PNG", **({"optimize": True} if pal else {"compress_level": 6}))
                        kb += os.path.getsize(out) / 1024
                    done[n] = files[s]
                bk[k] = (w, h, done[n])
        rows = sorted((k, w, h, aw, ah, f) for (k, aw, ah), (w, h, f) in bk.items())
        if rows or cls:
            with open(os.path.join(d, "bakes.bin"), "wb") as f:
                f.write(b"GSB2" + struct.pack("<II", len(rows), len(cls)))
                for r_ in rows:
                    f.write(struct.pack("<QHHHHII", *r_, 0))
                for c in cls.values():
                    f.write(c)
        if rows or cls or still:
            write(man_p, man.replace("{", "{" + (MARK if rows or cls else "") + still, 1))
        pack(["gd/shfx/bakes.bin"] * bool(rows or cls) + ["gd/shfx/b%d.png" % i for i in range(len(files))])
        return {"pictures": len(files), "keys": len(rows), "kb": round(kb), "same": sum(1 for r_ in rows if not r_[1]), "classes": len(cls),
                "s": round(time.time() - t0, 1), "note": "; ".join(note)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    print("fxbake:", bake(sys.argv[1], *sys.argv[2:4]))
