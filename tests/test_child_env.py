"""Programs of the system never get the packaged app's libraries or Qt plugins (core/child_env.py): they would not start
(udisksctl and gio on Fedora, /bin/sh on Arch), so ejecting and opening links would fail there.

The app cleans its own environment once, first thing. What could undo that, for every file of the app:
a program started before it, a kept copy of the environment from before it, code that sets those variables again, and
a program of ours that needs our libraries but is started without them."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))
VARS = ("LD_LIBRARY_PATH", "LD_PRELOAD", "QT_PLUGIN_PATH", "QML2_IMPORT_PATH")
STARTERS = ("subprocess.", "os.system", "os.popen", "os.exec", "os.spawn", "os.posix_spawn", "QProcess", "QDesktopServices.",
            "webbrowser.", "run(", "Popen(")
OUR_FILES = {"pspurp/core/child_env.py", "pspurp/selftest.py"}       # may name the variables


def problems(rel: str, text: str) -> list[str]:
    from check_bundle import OURS
    tree, out = ast.parse(text), []

    def at_import(node):
        """What runs when the file is imported: __main__ imports pspurp.core before it cleans up."""
        for c in ast.iter_child_nodes(node):
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(c, ast.If) and "__name__" in ast.unparse(c.test):
                continue
            if isinstance(c, ast.Call):
                src = ast.unparse(c)
                if src.startswith(STARTERS):
                    out.append(f"{rel}:{c.lineno}: starts a program on import, before the environment is cleaned: {src[:80]}")
                if src.startswith(("dict(os.environ", "os.environ.copy", "{**os.environ")):
                    out.append(f"{rel}:{c.lineno}: keeps the environment from before it is cleaned: {src[:80]}")
            if isinstance(c, ast.Dict) and any(k is None and "os.environ" in ast.unparse(v) for k, v in zip(c.keys, c.values)):
                out.append(f"{rel}:{c.lineno}: keeps the environment from before it is cleaned")
            at_import(c)

    at_import(tree)
    wrapped = "with_our_libraries(" in text
    for n in ast.walk(tree):
        if rel not in OUR_FILES and isinstance(n, ast.Constant) and n.value in VARS:
            out.append(f"{rel}:{n.lineno}: sets or reads {n.value}: core/child_env.py does that for the whole app")
        if rel not in OUR_FILES and isinstance(n, ast.keyword) and n.arg in VARS:
            out.append(f"{rel}:{n.value.lineno}: sets {n.arg}: core/child_env.py does that for the whole app")
        if isinstance(n, ast.Call) and ast.unparse(n.func).endswith("bundled_tool") and n.args and \
                isinstance(n.args[0], ast.Constant) and n.args[0].value in OURS and not wrapped:
            out.append(f"{rel}:{n.lineno}: {n.args[0].value} needs our libraries: start it with child_env.with_our_libraries")
    return out


def test_nothing_in_the_app_hands_our_libraries_on():
    bad = []
    for p in sorted((ROOT / "pspurp").rglob("*.py")):
        bad += problems(p.relative_to(ROOT).as_posix(), p.read_text(encoding="utf-8"))
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("code", [
    "import subprocess\nV = subprocess.run(['sh'])",
    "import os\nclass A:\n    os.system('ls')",
    "import os\nENV = dict(os.environ)",
    "import os\nENV = {**os.environ, 'A': '1'}",
    "import os\nENV = os.environ.copy()",
    "def f(sub):\n    sub.run(['x'], env={'LD_LIBRARY_PATH': '/x'})",
    "def f(os):\n    return dict(os.environ, LD_LIBRARY_PATH='/x')",
    "def f(paths, sub):\n    sub.run([paths.bundled_tool('gmxtool')])",
])
def test_the_scan_finds(code):
    assert problems("pspurp/core/new.py", code)


@pytest.mark.parametrize("code", [
    "import os, subprocess\ndef f():\n    subprocess.run(['udisksctl'], env={**os.environ, 'LC_ALL': 'C'})",
    "import subprocess\nif __name__ == '__main__':\n    subprocess.run(['ls'])",
    "def f(paths, sub, child_env):\n    sub.run([*child_env.with_our_libraries(paths.bundled_tool('gmxtool')), 'x'])",
])
def test_the_scan_lets_pass(code):
    assert not problems("pspurp/core/new.py", code)


def test_the_environment_is_cleaned_before_anything_else():
    """In __main__: nothing but the import of give_back comes before the call."""
    body = [n for n in ast.parse((ROOT / "pspurp" / "__main__.py").read_text(encoding="utf-8")).body
            if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    call = next(i for i, n in enumerate(body) if ast.unparse(n) == "give_back()")
    assert [ast.unparse(n) for n in body[:call]] in (
        ["import sys", "from pspurp.core.child_env import give_back"], ["from pspurp.core.child_env import give_back"])


CHILD = "import json,os;print(json.dumps({k:os.environ.get(k) for k in %r}))" % (VARS + ("LD_LIBRARY_PATH_ORIG",),)
APP = """
import json, os, subprocess, sys
sys.frozen, sys._MEIPASS = True, "/tmp/app/_internal"
from pspurp.core.child_env import give_back, give_back_qt
for k in ("QT_PLUGIN_PATH", "QML2_IMPORT_PATH"): os.environ[k] = "/tmp/app/_internal/PySide6/Qt"   # PyInstaller's start code
give_back()
early = {k: os.environ.get(k) for k in ("QT_PLUGIN_PATH", "QML2_IMPORT_PATH")}
from pspurp.ui.app import create_app
app = create_app(["x"])
from PySide6.QtCore import QProcess
cmd = [sys.executable, "-c", sys.argv[1]]
a = subprocess.run(cmd, capture_output=True, text=True).stdout
q = QProcess(); q.start(cmd[0], cmd[1:]); q.waitForFinished(20000)
print(json.dumps([early, json.loads(a), json.loads(bytes(q.readAllStandardOutput()).decode())]))
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the AppImage is for Linux")
@pytest.mark.parametrize("own", [{}, {"LD_LIBRARY_PATH": "/opt/mine", "QT_PLUGIN_PATH": "/usr/lib/qt6/plugins"}])
def test_programs_get_the_users_environment(own):
    """A process like the packaged one: what a program started by Python and one started by Qt really get."""
    env = {k: v for k, v in os.environ.items() if k not in VARS}
    env.update({k: v for k, v in own.items() if k != "LD_LIBRARY_PATH"}, QT_QPA_PLATFORM="offscreen",
               LD_LIBRARY_PATH="/tmp/app/_internal", PYTHONPATH=str(ROOT))
    if own:
        env["LD_LIBRARY_PATH_ORIG"] = own["LD_LIBRARY_PATH"]
    r = subprocess.run([sys.executable, "-c", APP, CHILD], env=env, capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert r.returncode == 0, r.stderr[-2000:]
    early, by_python, by_qt = json.loads(r.stdout.strip().splitlines()[-1])
    assert early == {"QT_PLUGIN_PATH": None, "QML2_IMPORT_PATH": None}       # our Qt must not find the system's plugins
    want = {k: own.get(k) for k in (*VARS, "LD_LIBRARY_PATH_ORIG")}
    assert by_python == by_qt == want
