#!/usr/bin/env python3
"""Make gdlua in pspurp/bin: the Lua that compiles the scripts of Godot games (core/godot_convert.py).

    python packaging/build-gdlua.py                       # this computer: needs a C compiler (gcc, clang)
    CC=x86_64-w64-mingw32-gcc python packaging/build-gdlua.py --exe     # the Windows program from Linux

Its source is packaging/gdlua, put there by packaging/sync_godot_converter.py from the converter's own commit (the same
patched Lua 5.1.5 as in the PSP player, so what it compiles runs there). Same flags as godot-psp runtime/Makefile.sdl.
"""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "packaging" / "gdlua"
BIN = ROOT / "pspurp" / "bin"
LUA = SRC / "third_party" / "lua-5.1.5"
GODOT = ROOT / "pspurp" / "third_party" / "godot_converter" / "licenses" / "Godot-MIT.txt"
OTHER = ("third_party/pspurp/lbit.c", "runtime/plat/gdlua_libs.c", "runtime/plat/host_shim.c", "runtime/c/noise.c",
         "runtime/c/image.c")


def licences() -> str:
    """Lua's terms, those of the noise code (its file's own head) and ours."""
    noise = []
    for line in (SRC / "third_party" / "noise" / "FastNoiseLite.h").read_text(encoding="utf-8").splitlines():
        if not line.startswith("//"):
            break
        noise.append(line[2:].strip())
    return ("gdlua: Lua 5.1.5 with PSPURP's changes (packaging/gdlua in PSPURP's source).\n\n"
            "== Lua ==\n" + (LUA / "COPYRIGHT").read_text(encoding="utf-8").strip()
            + "\n\n== FastNoiseLite ==\n" + "\n".join(noise).strip()
            + "\n\n== OpenSimplex noise in C ==\nPublic domain (Stephen M. Cameron, from Kurt Spencer's Java code).\n"
            + "\n== Picture code (image.c), after Godot's image.cpp ==\n" + GODOT.read_text(encoding="utf-8").strip()
            + "\n\n== The rest ==\nCopyright (c) 2026 PSPURP contributors, MIT licence (the text as for Lua above).\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exe", action="store_true", default=os.name == "nt", help="build gdlua.exe")
    ap.add_argument("--out", type=Path, default=BIN, help="folder (default pspurp/bin)")
    a = ap.parse_args()
    cc = shlex.split(os.environ.get("CC", ""), posix=os.name != "nt") or ["gcc" if a.exe else "cc"]
    flags = ["-O2", "-DPSP_LUA_FLOAT", "-w", f"-I{LUA / 'src'}", f"-I{SRC / 'third_party' / 'pspurp' / 'host'}",
             *([] if a.exe else ["-DLUA_USE_POSIX"])]
    srcs = [p for p in sorted((LUA / "src").glob("*.c")) if p.name not in ("lua.c", "luac.c", "print.c")]
    srcs += [SRC / n for n in OTHER]
    out = a.out / ("gdlua.exe" if a.exe else "gdlua")
    a.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        objs = []
        for p in [*srcs, LUA / "src" / "lua.c"]:
            objs.append(str(Path(tmp) / (p.stem + ".o")))
            own = ["-DluaL_openlibs=gdlua_openlibs"] if p.name == "lua.c" else []   # lua.c opens our libraries too
            subprocess.run([*cc, *flags, *own, "-c", str(p), "-o", objs[-1]], check=True)
        subprocess.run([*cc, "-s", "-o", str(out), *objs, *(["-static"] if a.exe else []), "-lm"], check=True)
    (a.out / "gdlua-License.txt").write_text(licences(), encoding="utf-8")
    print(out, out.stat().st_size, "B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
