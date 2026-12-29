"""gd2lua: GDScript (Godot 3/4) -> Lua modules for gdrt.

    python3 -I transpiler/gd2lua <project> <outdir> [--godot 3|4] [--minor 4.4] [--only res://a.gd ...] [--check LUA]
writes <outdir>/gd/<path>.gd.lua for every .gd and merges a "gd2lua" section into <outdir>/report.json
(missing_api counts, parse errors, stats). --check runs a syntax load of every output with the given Lua (build/gdlua-t).
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or '.') != _HERE]
for p in (_ROOT, os.path.dirname(_HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from gd2lua.driver import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
