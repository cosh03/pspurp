"""Section reader shared by .tscn/.tres and project.godot (Godot ConfigFile / VariantParser text format).

read_sections(text) -> list of Section(tag, attrs, props): tag is the header word ("gd_scene", "node", "application", ...),
attrs a dict of header attributes (resource files) or {} (project.godot "[section]"), props an ordered list of (key, value).
Keys are returned unquoted, as written ("tracks/0/keys", "0:0/0/physics_layer_0/polygon_0/points").
"""
from .variant import Parser, ParseError

__all__ = ["Section", "read_sections", "ParseError"]


class Section:
    __slots__ = ("tag", "attrs", "props", "line")

    def __init__(self, tag, attrs, line):
        self.tag, self.attrs, self.props, self.line = tag, attrs, [], line

    def get(self, key, default=None):
        for k, v in self.props:
            if k == key:
                return v
        return default

    def pdict(self):
        return dict(self.props)

    def __repr__(self):
        return "Section(%s %r, %d props)" % (self.tag, self.attrs, len(self.props))


def _header(p):
    """'[' word (key=value)* ']' with the cursor on '['."""
    p.i += 1
    p.ws()
    s = p.s
    j = p.i
    while j < p.n and s[j] not in " \t\r\n]":
        j += 1
    tag = s[p.i:j]
    p.i = j
    attrs = {}
    while True:
        c = p.peek()
        if c == "]":
            p.i += 1
            return tag, attrs
        if c == "":
            p.err("unterminated section header")
        key = p.ident()
        p.expect("=")
        attrs[key] = p.value()


def _key(p):
    s = p.s
    p.ws()
    if s[p.i] == '"':
        k = p.string()
        p.expect("=")
        return k
    j = s.find("=", p.i)
    nl = s.find("\n", p.i)
    if j < 0 or (0 <= nl < j):
        p.err("expected key = value")
    k = s[p.i:j].strip()
    p.i = j + 1
    return k


def read_sections(text, allow_props_before_header=True):
    p = Parser(text)
    out = []
    cur = None
    while True:
        c = p.peek()
        if c == "":
            return out
        if c == "[":
            line = p.s.count("\n", 0, p.i) + 1
            tag, attrs = _header(p)
            cur = Section(tag, attrs, line)
            out.append(cur)
            continue
        k = _key(p)
        v = p.value()
        if cur is None:
            if not allow_props_before_header:
                p.err("property before first section")
            cur = Section("", {}, 1)
            out.append(cur)
        cur.props.append((k, v))
