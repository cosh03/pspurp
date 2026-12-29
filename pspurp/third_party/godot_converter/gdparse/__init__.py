"""GDScript front-end: vendored gdtoolkit grammars (MIT, see LICENSE.gdtoolkit) for Godot 3 and 4.

g3/: gdtoolkit 3.6.0 grammar (Godot 3.x syntax), run on lark 1.2.2 with a classic indenter.
g4/: gdtoolkit 4.8.0 grammar + GDScriptIndenter (Godot 4.0-4.8 syntax).
The 4.x grammar parses only ~48% of G3 files, so pick by project major (project.godot config_version 3|4 -> 3, 5 -> 4).

    from gdparse import parse, major_of_project
    tree = parse(src, 4, metadata=True)   # lark.Tree (concrete, no semantics)
"""
import hashlib
import os
import re
import sys

# vendored lark 1.2.2 (MIT, _vendor/LICENSE.lark): first on sys.path so an installed lark of another version never wins
_VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_vendor")
if _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)
from lark import Lark, Tree, indenter  # noqa: E402

from .g4.indenter import GDScriptIndenter  # noqa: E402

try:
    import regex  # noqa: F401  (optional: exact \p{XID_Start} identifiers in the 4.x grammar)
    HAVE_REGEX = True
except ImportError:
    HAVE_REGEX = False

__all__ = ["parse", "parse_comments", "parser", "major_of_project", "minor_of_project", "GDTOOLKIT_VERSION", "Tree"]
GDTOOLKIT_VERSION = {3: "3.6.0", 4: "4.8.0"}
_DIR = os.path.dirname(os.path.abspath(__file__))
_CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "godot-psp", "gdparse")


class G3Indenter(indenter.Indenter):
    """gdtoolkit 3.6 indenter on lark 1.x, except tab_len: Godot 3's tokenizer counts a tab and a space as one
    column each (a line indented with 2 spaces after tab-indented lines sits at depth 2), so tab_len = 1."""
    NL_type = "_NL"
    OPEN_PAREN_types = ["LPAR", "LSQB", "LBRACE"]
    CLOSE_PAREN_types = ["RPAR", "RSQB", "RBRACE"]
    INDENT_type = "_INDENT"
    DEDENT_type = "_DEDENT"
    tab_len = 1


_parsers = {}


def parser(major, metadata=False, comments=False):
    """Cached lark parser for Godot major 3|4."""
    major = int(major)
    if major not in (3, 4):
        raise ValueError("Godot major must be 3 or 4, got %r" % major)
    key = (major, bool(metadata), bool(comments))
    p = _parsers.get(key)
    if p is None:
        gram = os.path.join(_DIR, "g%d" % major, "comments.lark" if comments else "gdscript.lark")
        os.makedirs(_CACHE, exist_ok=True)
        import lark as _lark
        cache = os.path.join(_CACHE, "g%d-%s-%s%s-lark%s.lark" % (major, GDTOOLKIT_VERSION[major], "c" if comments else "p",
                                                                  "m" if metadata else "", _lark.__version__))
        kw = dict(parser="lalr", start="start", propagate_positions=bool(metadata) or comments,
                  maybe_placeholders=False, import_paths=[os.path.dirname(gram)])
        if not comments:
            kw["postlex"] = GDScriptIndenter() if major == 4 else G3Indenter()
        text = open(gram, encoding="utf-8").read()
        if major == 4 and HAVE_REGEX:
            kw["regex"] = True  # \p{XID_Start} in NAME needs the regex module
        elif major == 4:
            # stdlib re: unicode letter or _ then word chars (≈ XID_Start/XID_Continue; differs only for rare symbols)
            text = re.sub(r"^NAME: .*$", lambda m: r"NAME: /[^\W\d]\w*/", text, count=1, flags=re.M)
            cache = cache.replace(".lark", "-re.lark")
        # grammar hash in the name: edited grammars never load a stale cached parser
        kw["cache"] = cache.replace(".lark", "-%s.lark" % hashlib.sha1(text.encode()).hexdigest()[:10])
        p = _parsers[key] = Lark(text, **kw)
    return p


def parse(code, major, metadata=False):
    """Parse GDScript source; raises lark.exceptions.LarkError (UnexpectedInput etc.) on syntax errors."""
    # both gdtoolkit versions append a newline (corner cases at EOF not covered by the grammar); Godot skips a UTF-8 BOM
    if code.startswith("\ufeff"):
        code = code[1:]
    return parser(major, metadata).parse(code + "\n")


def parse_comments(code, major):
    return parser(major, comments=True).parse(code + "\n")


_CV = re.compile(r"^\s*config_version\s*=\s*(\d+)", re.M)
_FEAT = re.compile(r'config/features\s*=\s*PackedStringArray\(([^)]*)\)')


def major_of_project(project_godot_text):
    """3 or 4 from project.godot text (config_version 3 = Godot 3.0.x, 4 = 3.1-3.6, 5 = 4.x); None if unknown.
    (Godot 2.x has engine.cfg, no project.godot.)"""
    m = _CV.search(project_godot_text)
    if not m:
        return None
    return {3: 3, 4: 3, 5: 4}.get(int(m.group(1)))


def minor_of_project(project_godot_text):
    """'4.3' etc. from config/features (Godot 4 only; None for G3 or when absent)."""
    m = _FEAT.search(project_godot_text)
    if m:
        for v in re.findall(r'"(\d+\.\d+)', m.group(1)):
            return v
    return None
