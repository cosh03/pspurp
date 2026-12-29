"""Set up the C# tools for Godot 3 Mono games: copy the parts of a cs2lua toolchain (``$CSLUA_HOME`` layout, godot-psp
``third_party/cslua/README.md``) that a conversion runs into ``<app data>/tools/cslua/`` (or ``--to``).

Usage:  python packaging/setup_cslua.py --from <full toolchain> [--to <dir>] [--force]

Copied (~90 MB instead of the ~1.2 GB a full SDK install takes): ``dotnet/dotnet`` + ``host/fxr`` + the one shared
runtime the CSharp.lua launcher's ``runtimeconfig.json`` names (+ the .NET licence files), the launcher build
``CSharp.lua/CSharp.lua.Launcher/bin/Release/net11.0/`` (no .pdb) and ``refs/`` (GodotSharp.dll for projects without
their own .mono build). The app finds it there (``godot_convert.cslua_home``); ``$PSPURP_CSLUA`` points elsewhere.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

LAUNCHER_DIR = ("CSharp.lua", "CSharp.lua.Launcher", "bin", "Release", "net11.0")
RUNTIMECONFIG = "CSharp.lua.Launcher.runtimeconfig.json"


def runtime_of(src: Path) -> tuple[str, str]:
    """(framework name, version) the launcher runs on."""
    p = src.joinpath(*LAUNCHER_DIR, RUNTIMECONFIG)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"not a cs2lua toolchain (no readable {p}: {e})") from e
    fw = (cfg.get("runtimeOptions") or {}).get("framework") or {}
    if not fw.get("name") or not fw.get("version"):
        raise SystemExit(f"{RUNTIMECONFIG} names no framework")
    return str(fw["name"]), str(fw["version"])


def plan(src: Path) -> list[tuple[Path, Path]]:
    """(source, relative destination) pairs: files or whole folders."""
    name, ver = runtime_of(src)
    dn = src / "dotnet"
    items = [dn / "dotnet", dn / "host" / "fxr", dn / "shared" / name / ver, src.joinpath(*LAUNCHER_DIR), src / "refs"]
    items += [dn / n for n in ("LICENSE.txt", "ThirdPartyNotices.txt") if (dn / n).is_file()]
    missing = [str(p) for p in items if not p.exists()]
    if missing:
        raise SystemExit("not a cs2lua toolchain (missing: " + ", ".join(missing) + ")")
    return [(p, p.relative_to(src)) for p in items]


def copy(src: Path, dst: Path) -> int:
    """copy into dst (a fresh folder); -> bytes copied"""
    total = 0
    for s, rel in plan(src):
        d = dst / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        if s.is_dir():
            shutil.copytree(s, d, symlinks=False, ignore=shutil.ignore_patterns("*.pdb"))
            total += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        else:
            shutil.copy2(s, d)
            total += d.stat().st_size
    return total


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--from", dest="src", required=True, help="a full cs2lua toolchain ($CSLUA_HOME)")
    ap.add_argument("--to", default="", help="target folder (default: <app data>/tools/cslua)")
    ap.add_argument("--force", action="store_true", help="replace an existing target")
    a = ap.parse_args(argv)
    src = Path(a.src).expanduser().resolve()
    if a.to:
        dst = Path(a.to).expanduser()
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from pspurp.core import godot_convert
        dst = godot_convert.cslua_dir()
    if dst.exists():
        if not a.force:
            raise SystemExit(f"{dst} exists (--force replaces it)")
        shutil.rmtree(dst)
    tmp = dst.with_name(dst.name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    n = copy(src, tmp)
    os.replace(tmp, dst)
    print(f"{dst}: {n / 1e6:.0f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
