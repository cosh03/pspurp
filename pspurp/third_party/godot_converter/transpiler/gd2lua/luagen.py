"""Lua text helpers."""
import math
import re

LUA_KW = {"and", "break", "do", "else", "elseif", "end", "false", "for", "function", "goto", "if", "in", "local", "nil",
          "not", "or", "repeat", "return", "then", "true", "until", "while"}
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def lstr(s):
    out = ['"']
    for ch in s.encode("utf-8"):
        c = chr(ch)
        if c == '"':
            out.append('\\"')
        elif c == "\\":
            out.append("\\\\")
        elif c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c == "\t":
            out.append("\\t")
        elif ch < 32 or ch == 127:
            out.append("\\%03d" % ch)
        elif ch >= 128:
            out.append("\\%03d" % ch)
        else:
            out.append(c)
    out.append('"')
    return "".join(out)


def lnum(v, isf=False):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v) if v >= 0 else "(%d)" % v
    if math.isinf(v):
        return "(1/0)" if v > 0 else "(-1/0)"
    if math.isnan(v):
        return "(0/0)"
    if v == 0 and math.copysign(1.0, v) < 0:
        return "G.NEG_ZERO"   # Lua 5.1 folds the -0.0 literal to 0
    r = repr(float(v))
    return r if v >= 0 else "(%s)" % r


HANDLE = "_h"   # the native handle field of every object: a script member of that name is written ["_h"] / _b__h and called through G.call


def ok_ident(n):
    return bool(IDENT.match(n)) and n not in LUA_KW and n != HANDLE


def field(obj, name):
    return "%s.%s" % (obj, name) if ok_ident(name) else "%s[%s]" % (obj, lstr(name))


def keyname(name):
    return name if ok_ident(name) else "[%s]" % lstr(name)
