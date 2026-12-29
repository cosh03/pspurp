"""cs2lua: Godot 3 Mono C# -> Lua modules for gdrt (CSharp.lua fork, third_party/cslua).

    python3 -I transpiler/cs2lua <project> <outdir> [--check GDLUA]
writes <outdir>/cs/: lua/ (CSharp.lua -c -metadata -a output + manifest.lua), CoreSystem/ (patched CoreSystem.Lua),
gscore/ (Godot's own Mathf/StringExtensions transpiled), scripts.lua (res://x.cs -> C# type name) and merges a "cs2lua"
section into <outdir>/report.json. Needs the .NET SDK + built launcher: $CSLUA_HOME (default server toolchain, see
third_party/cslua/README.md).
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or '.') != _HERE]
for p in (_ROOT, os.path.dirname(_HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from cs2lua.driver import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
