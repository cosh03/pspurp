"""Python value -> Lua literal text (pure data, loadable with loadstring on Lua 5.1 + PSP float patch).

to_lua(value) accepts: None (nil), bool, int, float, str, bytes (as a Lua string), list/tuple (Lua array),
dict (Lua table; str keys as identifiers when possible, int keys as [n]), LuaRaw (verbatim text).
Big tables are split over several lines so a diff stays readable; nested depth is limited only by Lua's parser (200).
"""
import math
import re

__all__ = ["to_lua", "lua_str", "lua_num", "LuaRaw", "lua_module"]

_KW = set("and break do else elseif end false for function goto if in local nil not or repeat return then true until while".split())
_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class LuaRaw(str):
    """Text emitted verbatim."""


def lua_str(s):
    if isinstance(s, str):
        b = s.encode("utf-8", "surrogatepass")
    else:
        b = bytes(s)
    out = ['"']
    for c in b:
        if c == 34:
            out.append('\\"')
        elif c == 92:
            out.append("\\\\")
        elif c == 10:
            out.append("\\n")
        elif c == 13:
            out.append("\\r")
        elif c == 9:
            out.append("\\t")
        elif c < 32 or c == 127:
            out.append("\\%03d" % c)
        else:
            out.append(chr(c) if c < 128 else None)
            if c >= 128:
                out[-1] = b"%c" % c
    # assemble bytes: ascii parts are str, high bytes are bytes
    res = bytearray()
    for part in out:
        res += part if isinstance(part, bytes) else part.encode("ascii")
    res += b'"'
    return res.decode("utf-8", "surrogateescape")


def lua_num(x):
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, int):
        return str(x)
    if math.isnan(x):
        return "(0/0)"
    if math.isinf(x):
        return "(1/0)" if x > 0 else "(-1/0)"
    if x == int(x) and abs(x) < 1e15:
        return str(int(x)) if x != 0 or math.copysign(1, x) > 0 else "-0"
    r = repr(float(x))
    return r


def _key(k):
    if isinstance(k, str) and _ID.match(k) and k not in _KW:
        return k
    if isinstance(k, bool):
        return "[%s]" % ("true" if k else "false")
    if isinstance(k, (int, float)):
        return "[%s]" % lua_num(k)
    return "[%s]" % lua_str(k)


def to_lua(v, indent=0, width=110):
    parts = []
    _emit(v, parts, indent, width)
    return "".join(parts)


def _flat(v):
    """Short single-line text, or None when v holds a table that is not small."""
    if v is None:
        return "nil"
    if isinstance(v, LuaRaw):
        return str(v)
    if isinstance(v, (bool, int, float)):
        return lua_num(v)
    if isinstance(v, (str, bytes)):
        return lua_str(v)
    return None


def _emit(v, parts, ind, width):
    f = _flat(v)
    if f is not None:
        parts.append(f)
        return
    if isinstance(v, dict):
        items = [(k, x) for k, x in v.items() if x is not None]
        texts = []
        for k, x in items:
            sub = []
            _emit(x, sub, ind + 2, width)
            texts.append(_key(k) + "=" + "".join(sub))
    elif isinstance(v, (list, tuple)):
        texts = []
        for x in v:
            sub = []
            _emit(x, sub, ind + 2, width)
            texts.append("".join(sub))
    else:
        raise TypeError("cannot emit %r" % type(v))
    one = "{" + ", ".join(texts) + "}"
    if len(one) + ind <= width and "\n" not in one:
        parts.append(one)
        return
    pad = " " * (ind + 2)
    # pack short items several per line (number arrays), long items one per line
    lines, cur = [], ""
    for t in texts:
        if "\n" in t or len(t) > 40:
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(t)
        elif cur and len(cur) + len(t) + 2 + ind + 2 > width:
            lines.append(cur)
            cur = t
        else:
            cur = cur + ", " + t if cur else t
    if cur:
        lines.append(cur)
    parts.append("{\n" + pad + (",\n" + pad).join(lines) + "\n" + " " * ind + "}")


def lua_module(v, header=None):
    h = ("-- " + header + "\n") if header else ""
    return h + "return " + to_lua(v) + "\n"
