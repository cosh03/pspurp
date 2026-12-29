"""gdconvert: a Godot 2D game (project folder, project.godot, .pck, exe with embedded pck, web export, zip/tar of any)
-> a PSPURP game folder for the shared players/godot EBOOT: <out>/{psp_assets.pak, streamed *.mp3, godot.json}.

  python3 -I gdconvert <src> <out> [--budget MB] [--scale-mode auto|pixel|smooth] [--screen-fit auto|fit|integer|crop]
        [--gdre PATH] [--gdlua PATH] [--svg rsvg|qt] [--music-kbps N] [--sfx-rate auto|22050|44100] [--jobs N] [--work DIR] [--keep-work] [--json] [--keep-translations]

Godot 3 Mono (C#) games convert when the cs2lua toolchain is installed ($CSLUA_HOME); Godot 4 .NET ones are refused.
--json: progress as JSON lines on stdout ({"event": "progress", "stage", "pct", "msg"}, then one {"event": "done", ...}
or {"event": "error", "reason", "message", ...}). godot.json always holds the result (verdict ok|warn|fail).
Exit: 0 converted, 2 refused (unsupported:csharp (Godot 4 with C# scripts in use, or no cs2lua toolchain)|gdextension|godot2|encrypted|empty), 3 input/tool problem
(unsupported:not_godot, needs:gdre, needs:gdlua), 1 converter crash (log: <out>/gdconvert.log)."""
import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != _HERE]
for _p in (_ROOT, os.path.join(_ROOT, "importer"), os.path.join(_ROOT, "transpiler")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gdconvert.convert import Progress, run  # noqa: E402
from gdimport.textures import BUDGET_MB  # noqa: E402


def parser():
    ap = argparse.ArgumentParser(prog="gdconvert", description=__doc__.split("\n")[0])
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--budget", type=float, default=BUDGET_MB,
                    help="texture budget: MB of PSP texture RAM for all the game's textures (default %(default)s)")
    ap.add_argument("--tex-use", help="gdrt GDRT_TEXUSE dump of a run (gdimport --tex-use: drawn textures sized to their largest draw)")
    ap.add_argument("--scale-mode", choices=("auto", "pixel", "smooth"), default="auto")
    ap.add_argument("--screen-fit", choices=("auto", "fit", "integer", "crop"), default="auto")
    ap.add_argument("--gdre", help="GDRE tools binary (exports only; default $GDRE_TOOLS or gdre_tools on PATH)")
    ap.add_argument("--gdlua", help="host gdlua (bytecode; default $GDLUA, <repo>/build/gdlua, gdlua on PATH; none = keep the Lua as source)")
    ap.add_argument("--svg", choices=("rsvg", "qt"), default="rsvg", help="SVG renderer: rsvg-convert or PySide6 QtSvg")
    ap.add_argument("--music-kbps", type=int, choices=(32, 40, 48, 56, 64, 80, 96, 112, 128), default=None,
                    help="MP3 rate of music and long sounds (default 96; below 64: mono)")
    ap.add_argument("--sfx-rate", choices=("auto", "22050", "44100"), default=None,
                    help="effects up to 5 s: 44100 = all at their source's rate (up to 12 MB of memory), 22050 = least memory; "
                         "auto (default) = mono and short stereo ones at the source's rate, at most 1 MB more than 22050 Hz stereo took")
    ap.add_argument("--jobs", type=int, default=None, help="importer worker processes")
    ap.add_argument("--work", help="scratch dir (default: a temp dir, removed after)")
    ap.add_argument("--keep-work", action="store_true")
    ap.add_argument("--json", action="store_true", help="JSON progress lines on stdout")
    ap.add_argument("--keep-translations", action="store_true",
                    help="also merge the export's translation packs (translation_*.pck); dropped by default")
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    fd = os.dup(1)
    prog = Progress(fd, a.json)
    try:
        code = run(a, prog)
    finally:
        os.close(fd)
    if not a.json:
        import json
        info = json.load(open(os.path.join(a.out, "godot.json")))
        print("gdconvert: %s -> %s: %s%s" % (a.src, a.out, info.get("verdict"),
                                             (" (%s)" % info.get("message")) if info.get("message") else ""))
    return code


if __name__ == "__main__":
    sys.exit(main())
