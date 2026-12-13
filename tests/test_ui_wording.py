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


def test_supported_games_sentence_matches_the_systems():
    """Library's empty state and Add game say what PSPURP takes from one sentence: every system is named, and only
    the experimental ones come after "(experimentally)"."""
    from pspurp.core import systems
    text = systems.SUPPORTED_GAMES
    head, _, tail = text.partition("(experimentally)")
    assert tail
    for s in systems.SYSTEMS.values():
        name = s.long_label or s.label
        assert name in (tail if s.experimental else head), (s.id, name)


def test_add_game_file_filter_takes_every_system_and_archive():
    from pspurp.core import archives, systems
    from pspurp.ui.add_game import ARCHIVE_FILTER
    pats = ARCHIVE_FILTER.split("(", 1)[1].split(")", 1)[0].split()
    for e in list(archives.ARCHIVE_EXTS) + [x for s in systems.SYSTEMS.values() for x in s.extensions]:
        assert f"*{e}" in pats, e


def test_menu_paths_use_one_separator():
    """"Settings › USB Connection", "right-click the game › Get the game files back…": one separator for a place to
    go, everywhere. → stays for directions ("PC → PSP", "1.2 → 1.3")."""
    import re
    path = re.compile(r"(Settings|[Rr]ight-click[^.“]*?|Controls…|Controls editor|Community page|game details) →")
    hits = [f"{p.relative_to(PKG)}:{ln}" for p in sorted((PKG / "ui").rglob("*.py")) + sorted((PKG / "core").rglob("*.py"))
            for ln, s in _strings(p) if path.search(s)]
    assert not hits, hits
