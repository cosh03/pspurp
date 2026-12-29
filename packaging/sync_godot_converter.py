"""Pin the Godot converter (godot-psp ``gdconvert``) and its shared PSP player into the app.

Usage:  python packaging/sync_godot_converter.py [--repo ~/godot-psp] [--commit <sha>|HEAD] [--player <dir>]

Copies the converter at ``--commit`` (read with ``git show``: the repo's working tree and branches are never touched)
into ``pspurp/third_party/godot_converter/`` with the layout gdconvert expects (``gdconvert/ importer/ transpiler/
gdparse/ apidb/ common/`` + ``runtime/tools/{mkgamebc,lbc}.lua``) and writes ``PIN.json``: ``commit``, ``abi``
(``common/abi.py``) and ``history`` (every commit up to the pinned one, oldest first, 12 characters) so the app can
tell an older build from a newer one (``godot_convert.build_rank``).

``--player <dir>``: the same commit's shared player (``make -f runtime/Makefile.psp player`` → ``build/psp/player``:
``EBOOT.PBP`` + ``rt.pak``) goes into ``pspurp/runtimes/godot/`` and ``runtimes.json`` (files, ``version`` = the
commit, ``abi``; ``version`` as refresh_runtimes.py). Build it from the pinned commit: a player of another ABI refuses the converted games.
Commit the result together. The app's side of the boundary: ``pspurp/core/godot_convert.py`` + ``godot_worker.py``.

``--gdlua <binary>``: the same commit's host Lua (``build/gdlua``) goes into ``pspurp/bin/`` (not committed, like the
other helpers): the converter compiles game scripts to PSP bytecode and checks converted C# with it.

``--same-output-as <sha>`` (PIN.json ``output_since``): library games built from that commit on count as current. Without it the
next sync, a dry run too, first converts every Godot game of the library again on this PC, and all of them are copied anew.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / "pspurp" / "third_party" / "godot_converter"
RUNTIME = ROOT / "pspurp" / "runtimes" / "godot"
DIRS = ("gdconvert/", "importer/", "transpiler/", "gdparse/", "apidb/", "common/", "third_party/cslua/")
FILES = ("runtime/tools/mkgamebc.lua", "runtime/tools/lbc.lua")
# third_party/cslua/patches: CSharp.lua build patches (the toolchain's, not read by a conversion)
SKIP = re.compile(r"(^|/)(__pycache__|tests?|fixtures)/|\.pyc$|(^|/)\.|^third_party/cslua/patches/")
PLAYER_FILES = ("EBOOT.PBP", "rt.pak")
# licences of the parts: written for the public repo, not in every commit; the app's stay when the commit has none
TERMS = ("LICENSE", "THIRD_PARTY.md", "licenses/", "third_party/cslua/README.md")
# the note the Apache licence asks for in files of CSharp.lua we changed: kept when godot-psp's copy has none
CHANGED = b"-- Changed by PSPURP contributors, see third_party/cslua/README.md\n"


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def abi_of(text: str) -> int:
    m = re.search(r"(?m)^ABI\s*=\s*(\d+)", text)
    if not m:
        raise SystemExit("common/abi.py has no 'ABI = <n>' line")
    return int(m.group(1))


def merged_history(old_pin: dict, ancestors: list[str]) -> list[str]:
    """``ancestors`` (oldest first) with the earlier pins' commits that aren't among them in front: a pin from a side
    branch (e.g. a fix on top of an older main) must still rank below the new one, or its builds look current."""
    have = set(ancestors)
    old = [str(h)[:12] for h in (old_pin.get("history") or [])] + ([str(old_pin["commit"])[:12]] if old_pin.get("commit") else [])
    carried = []
    for h in old:
        if h not in have and h not in carried:
            carried.append(h)
    return carried + ancestors


def sync(repo: Path, commit: str, same_output_as: str = "") -> dict:
    sha = git(repo, "rev-parse", commit).decode().strip()
    try:
        old_pin = json.loads((DEST / "PIN.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old_pin = {}
    listed = [n for n in git(repo, "ls-tree", "-r", "-z", "--name-only", sha, *DIRS).decode().split("\0") if n]
    files = sorted(r for r in listed if not SKIP.search(r)) + list(FILES)
    if not any(f.startswith("gdconvert/") for f in files):
        raise SystemExit(f"{sha[:12]} has no gdconvert/: pin a commit with the convert command")
    at_top = [n for n in git(repo, "ls-tree", "-r", "-z", "--name-only", sha, *TERMS).decode().split("\0") if n]
    terms = {rel: git(repo, "show", f"{sha}:{rel}") for rel in at_top}
    noted = {p.relative_to(DEST).as_posix() for p in (DEST / "third_party" / "cslua").rglob("*.lua") if CHANGED in p.read_bytes()}
    if DEST.exists():
        for t in TERMS:
            for p in ([DEST / t] if not t.endswith("/") else sorted((DEST / t).glob("*"))):
                if p.is_file():
                    terms.setdefault(p.relative_to(DEST).as_posix(), p.read_bytes())
        shutil.rmtree(DEST)
    for rel, data in terms.items():
        (DEST / rel).parent.mkdir(parents=True, exist_ok=True)
        (DEST / rel).write_bytes(data)
    for rel in files:
        out = DEST / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        data = git(repo, "show", f"{sha}:{rel}")
        out.write_bytes(data if rel not in noted or CHANGED in data else data.rstrip(b"\n") + b"\n\n" + CHANGED)
    pin = {"repo": "godot-psp (PSPURP Godot 2D converter + PSP player)", "commit": sha,
           "abi": abi_of((DEST / "common" / "abi.py").read_text(encoding="utf-8")),
           "files": len(files),
           "history": merged_history(old_pin, [h[:12] for h in git(repo, "log", "--topo-order", "--reverse",
                                                                  "--format=%H", sha).decode().split()])}
    if same_output_as:   # library games built from that commit on are not converted again (godot_convert.outdated_build)
        since = git(repo, "rev-parse", same_output_as + "^{commit}").decode().strip()[:12]
        if since not in pin["history"]:
            raise SystemExit(f"--same-output-as {since} is no earlier build of {sha[:12]}")
        pin["output_since"] = since
    (DEST / "PIN.json").write_text(json.dumps(pin, indent=1) + "\n", encoding="utf-8")
    return pin


# what gdlua is made of, so that the release builds can make it themselves (packaging/build-gdlua.py)
GDLUA_SRC = ["third_party/lua-5.1.5", "third_party/pspurp/lbit.c", "third_party/pspurp/host", "third_party/noise",
             "runtime/plat/gdlua_libs.c", "runtime/plat/host_shim.c", "runtime/c/noise.c", "runtime/c/image.c",
             "runtime/c/image.h"]


def sync_gdlua_source(repo: Path, commit: str) -> int:
    """The same commit's source of gdlua into packaging/gdlua. -> number of files"""
    dest = ROOT / "packaging" / "gdlua"
    data = git(repo, "archive", "--format=tar", commit, "--", *GDLUA_SRC)
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    n = 0
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        for m in t.getmembers():
            if m.isfile():
                p = dest / m.name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(t.extractfile(m).read())
                n += 1
    return n


def install_gdlua(src: Path) -> Path:
    if not src.is_file():
        raise SystemExit(f"{src} is no file (make -f runtime/Makefile.sdl build/gdlua)")
    dst = ROOT / "pspurp" / "bin" / ("gdlua.exe" if src.suffix.lower() == ".exe" else "gdlua")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    shutil.copyfile(src, tmp)
    tmp.chmod(0o755)
    os.replace(tmp, dst)
    return dst


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def sync_player(player: Path, pin: dict) -> dict:
    missing = [n for n in PLAYER_FILES if not (player / n).is_file()]
    if missing:
        raise SystemExit(f"{player} lacks {', '.join(missing)} (make -f runtime/Makefile.psp player)")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    for n in PLAYER_FILES:
        shutil.copyfile(player / n, RUNTIME / n)
    meta_file = RUNTIME.parent / "runtimes.json"
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    import sys
    sys.path.insert(0, str(ROOT))
    from pspurp.core import pbp
    meta["godot"] = {"files": {n: [(RUNTIME / n).stat().st_size, sha256(RUNTIME / n)] for n in PLAYER_FILES},
                     "version": pbp.engine_version(RUNTIME / "EBOOT.PBP"),     # as refresh_runtimes.py writes it
                     "commit": pin["commit"][:12], "abi": pin["abi"]}
    meta_file.write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    return meta["godot"]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=str(Path.home() / "godot-psp"))
    ap.add_argument("--commit", default="HEAD")
    ap.add_argument("--player", default="", help="build/psp/player of the same commit (EBOOT.PBP + rt.pak)")
    ap.add_argument("--gdlua", default="", help="build/gdlua of the same commit (host Lua: bytecode, C# checks)")
    ap.add_argument("--same-output-as", default="", help="older commit whose builds need no new conversion (same ABI, and what "
                                                          "changed since matters for new games only); without it every sync "
                                                          "converts the whole library again first")
    a = ap.parse_args()
    p = sync(Path(a.repo).expanduser(), a.commit, a.same_output_as)
    out = {k: v for k, v in p.items() if k != "history"}
    out["gdlua source files"] = sync_gdlua_source(Path(a.repo).expanduser(), p["commit"])
    if a.player:
        out["player"] = sync_player(Path(a.player).expanduser(), p)
    if a.gdlua:
        out["gdlua"] = str(install_gdlua(Path(a.gdlua).expanduser()))
    print(json.dumps(out, indent=1))
