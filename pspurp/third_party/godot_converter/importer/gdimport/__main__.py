import argparse
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
_IMP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _IMP not in sys.path:
    sys.path.insert(0, _IMP)

from gdimport.importer import Importer  # noqa: E402
from gdimport import textures  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gdimport", description="Godot 3/4 project -> godot-psp package")
    ap.add_argument("project")
    ap.add_argument("outdir")
    ap.add_argument("--target", choices=("psp", "desk"), default="psp")
    ap.add_argument("--budget", type=float, default=textures.BUDGET_MB,
                    help="texture budget: MB of PSP texture RAM for all the game's textures (default %(default)s)")
    ap.add_argument("--min-font-px", type=int, default=8)
    ap.add_argument("--no-assets", action="store_true", help="scenes/resources/manifest only (corpus checks)")
    ap.add_argument("--no-pak", action="store_true")
    ap.add_argument("-j", "--jobs", type=int, default=None)
    ap.add_argument("--default-font", default=None)
    ap.add_argument("--engine", default=None, help="Godot release the game targets, e.g. 3.2.1 (manifest.engine; "
                    "default: G4 config/features, G3 guessed from the last git commit date)")
    ap.add_argument("--scale-mode", choices=("auto", "pixel", "smooth"), default="auto",
                    help="pixel = hard-edged art kept at its resolution, nearest sampling, integer scale/crop when the "
                    "viewport allows; smooth = textures pre-scaled to the screen; auto (default) detects pixel art "
                    "from project settings, node scales and the textures (report.json scale)")
    ap.add_argument("--screen-fit", choices=("auto", "fit", "integer", "crop"), default="auto",
                    help="viewport to screen: fit (largest whole view), integer (n or 1/n, bars), crop (n or 1/n, "
                    "edges cut); auto = integer/crop within limits in pixel mode, else fit")
    ap.add_argument("--m3d", default=None, metavar="DUMPDIR",
                    help="3D meshes/imported scenes from importer/m3d_export.py's dump (work/3d/M3D.md)")
    ap.add_argument("--tex-use", default=None, metavar="TSV",
                    help="gdrt GDRT_TEXUSE dump of a run of an earlier import: textures it drew magnified are stored "
                         "that much bigger (within the budget)")
    a = ap.parse_args(argv)
    imp = Importer(a.project, a.outdir, a.target, int(a.budget * 1024 * 1024), a.min_font_px, not a.no_assets, a.jobs,
                   a.default_font, not a.no_pak, a.engine, a.scale_mode, a.screen_fit, a.m3d)
    imp.tex_use = a.tex_use
    imp = imp.run()
    r = imp.report
    print("gdimport: %s (G%d %s) %s  errors=%d  %.1fs" % (r["project"], r["godot"], r["minor"], dict(r["counts"]),
                                                          len(r["errors"]), r["seconds"]))
    if r.get("zoom"):
        print("gdimport: zoom: %s" % r["zoom"]["why"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
