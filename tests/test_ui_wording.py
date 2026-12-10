"""User-facing wording checks over the source (no Qt): the app's old name never reaches a dialog."""
import ast
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "pspurp"


def _strings(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
            yield n.lineno, n.value      # adjacent literals ("… RPG " "Pocket …") arrive joined


def test_no_old_app_name_in_user_text():
    hits = [f"{p.relative_to(PKG)}:{ln}" for p in sorted((PKG / "ui").rglob("*.py")) + sorted((PKG / "core").rglob("*.py"))
            for ln, s in _strings(p) if "RPG Pocket" in s]
    assert not hits, hits
