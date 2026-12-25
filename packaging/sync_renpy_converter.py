"""Pin the Ren'Py converter into the app: copy it from the renpy-study repo at one commit.

Usage:  python packaging/sync_renpy_converter.py [--repo ~/renpy-study] [--commit <sha>|HEAD]

The converter (``proto/convert.py`` and every other module in ``proto/``) and the survey analyzer (``survey/analyze.py``) keep changing in their own
repo; the app runs a pinned copy and never edits it (the app's side of the boundary is
``pspurp/core/renpy_convert.py`` + ``renpy_worker.py``). This script copies both files at ``--commit`` (read with
``git show``, so the repo's working tree and branches are never touched) and unrpyc from
``third_party/unrpyc`` (its own git checkout) into ``pspurp/third_party/renpy_converter/`` with the same relative
layout convert.py expects, and records the commits in ``PIN.json`` (with ``history``: every converter commit up to the pinned one, oldest first, so the
app can tell an older build from a newer one). Commit the result together.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / "pspurp" / "third_party" / "renpy_converter"
FIXED_FILES = ("survey/analyze.py",)
UNRPYC_KEEP = ("unrpyc.py", "deobfuscate.py", "LICENSE", "README.md", "decompiler")
# Our one change to unrpyc: its stand-in "renpy" package answers every attribute, __wrapped__ too, with a new module.
# PySide6's import hook (loaded in the packaged app) runs inspect.getsource on it: "wrapper loop when unwrapping".
MAGIC_OLD = "    def __getattr__(self, name):\n        modname = self.__name__ + \".\" + name\n"
MAGIC_NEW = """    def __getattr__(self, name):
        # PSPURP: no made-up special attributes (inspect.unwrap follows __wrapped__ forever)
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        modname = self.__name__ + "." + name
"""
MIT = """MIT License

Copyright (c) 2026 PSPURP contributors

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation the
rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit
persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the
Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def player_format_info(repo: Path, sha: str, history: list) -> dict:
    """``player_formats``: the script.bin formats the player at ``sha`` reads (proto/psp/vn.c); ``player_format_since``:
    the oldest converter commit (in ``history``) writing one of them. Older builds don't start on the PSP."""
    vn = git(repo, "show", f"{sha}:proto/psp/vn.c").decode("utf-8", "replace")
    lo = re.search(r"#define SCRIPT_FORMAT_MIN (\d+)", vn)
    hi = re.search(r"#define SCRIPT_FORMAT (\d+)", vn)
    if not (lo and hi):
        return {}
    lo_v, hi_v = int(lo.group(1)), int(hi.group(1))
    for c in history:
        try:
            src = git(repo, "show", f"{c}:proto/convert.py").decode("utf-8", "replace")
        except subprocess.CalledProcessError:
            continue
        m = re.search(r"^SCRIPT_VERSION\s*=\s*(\d+)", src, re.M)
        if m and lo_v <= int(m.group(1)) <= hi_v:
            return {"player_formats": [lo_v, hi_v], "player_format_since": c}
    return {"player_formats": [lo_v, hi_v]}


def patch_unrpyc(magic: Path) -> None:
    src = magic.read_text(encoding="utf-8")
    if src.count(MAGIC_OLD) != 1:
        raise SystemExit(f"{magic}: FakePackage.__getattr__ changed upstream, check MAGIC_OLD / MAGIC_NEW")
    magic.write_text(src.replace(MAGIC_OLD, MAGIC_NEW), encoding="utf-8")


def sync(repo: Path, commit: str, same_output_as: str = "") -> dict:
    sha = git(repo, "rev-parse", commit).decode().strip()
    if DEST.exists():
        shutil.rmtree(DEST)
    # the whole converter package: every .py under proto/ except the PSP player's tools (new modules such as
    # psmf.py come along without changing this script)
    listed = [n for n in git(repo, "ls-tree", "-r", "-z", "--name-only", sha, "proto/").decode().split("\0") if n]
    files = [r for r in listed if r.endswith((".py", ".ttf")) or r.endswith("-LICENSE.txt")]
    # the default font (DejaVu Sans + its licence) rides along: no system font on Windows / most Linux distros
    files = [r for r in files if not r.startswith(("proto/tools/", "proto/psp/", "proto/tests/"))]
    for rel in files + list(FIXED_FILES):
        out = DEST / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(git(repo, "show", f"{sha}:{rel}"))
    un = repo / "third_party" / "unrpyc"
    un_sha = git(un, "rev-parse", "HEAD").decode().strip()
    if git(un, "status", "--porcelain", "--untracked-files=no").strip():
        raise SystemExit(f"{un} has uncommitted changes: commit or reset them so PIN.json names what is copied")
    for name in UNRPYC_KEEP:
        src, dst = un / name, DEST / "third_party" / "unrpyc" / name
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    patch_unrpyc(DEST / "third_party" / "unrpyc" / "decompiler" / "magic.py")
    (DEST / "LICENSE").write_text(MIT, encoding="utf-8")
    pin = {"converter_repo": "renpy-study (PSPURP Ren'Py subset player, MIT; public: https://github.com/cosh03/pspurp-renpy)", "converter_commit": sha,
           "unrpyc_repo": "https://github.com/CensoredUsername/unrpyc (MIT)", "unrpyc_commit": un_sha,
           "files": sorted(files + list(FIXED_FILES)),
           # every converter commit up to this one, oldest first (12 characters): newer / older builds tell apart
           "history": [h[:12] for h in git(repo, "log", "--topo-order", "--reverse", "--format=%H", sha).decode().split()]}
    pin.update(player_format_info(repo, sha, pin["history"]))
    if same_output_as:   # speed-only / internal changes: builds from that commit on are as good as this one's
        pin["output_since"] = git(repo, "rev-parse", same_output_as).decode().strip()[:12]
    (DEST / "PIN.json").write_text(json.dumps(pin, indent=1) + "\n", encoding="utf-8")
    return pin


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=str(Path.home() / "renpy-study"))
    ap.add_argument("--commit", default="HEAD")
    ap.add_argument("--same-output-as", default="", help="older commit whose builds need no rebuild (the converter's "
                                                          "PSP result did not change since)")
    a = ap.parse_args()
    print(json.dumps(sync(Path(a.repo).expanduser(), a.commit, a.same_output_as), indent=1))
