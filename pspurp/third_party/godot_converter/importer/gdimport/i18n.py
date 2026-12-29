"""Translations -> runtime tables (TranslationServer data).

Sources, as Godot imports them:
- CSV (`importer="csv_translation"` in <file>.csv.import, or any .csv named in locale/translations): first row = key
  column + one column per locale (G4 skips columns whose header starts with "_"), each later row = key + messages
  (C escapes \\n \\t \\" \\\\ unescaped; empty keys skipped). Delimiter from params `delimiter` (0 ",", 1 ";", 2 tab).
  Godot writes res://<dir>/<name>.<locale>.translation per locale; we write gd/<dir>/<name>.<locale>.translation.lua.
- gettext .po (loaded directly): msgctxt/msgid/msgid_plural/msgstr[n]; header Language + Plural-Forms.
  Written as gd/<path>.po.lua (res path unchanged).
- Godot 4.6 CSV extras: ?context / ?plural columns, ?pluralrule rows, plural continuation rows (read_csv ver=(4, 6)).
Each table: `return {v=1, locale="de", msgs={key=text,...}, ctx={context={key=text}}, plural={key={forms...}},
plural_forms="nplurals=2; plural=(n != 1);"}` (ctx/plural/plural_forms only when present; plural keys with a context
are "<context>\\4<key>", as in Godot's get_message_list; G4 tables with plurals but no rule get the locale default;
single=true: G4 csv that Godot imports as OptimizedTranslation / 4.0-4.5 Translation, get_plural_message = get_message).
Manifest: res[<translation path>] = {k="translation", f=..., locale=...}; manifest.i18n = {translations={paths in project
order}, fallback=..., test=...}."""
import csv
import io
import json
import os
import re

DELIMS = {0: ",", 1: ";", 2: "\t"}


def unescape(s):
    """Godot String::c_unescape: \\a \\b \\f \\n \\r \\t \\v \\' \\" \\? \\\\ (others kept as is)."""
    if "\\" not in s:
        return s
    m = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "'": "'", '"': '"', "?": "?",
         "\\": "\\"}
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s) and s[i + 1] in m:
            out.append(m[s[i + 1]])
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}([_-][A-Za-z0-9]{2,8})*(@[A-Za-z0-9_]+)?$")
_RULES = None


def plural_rule(locale):
    """Godot 4.6 default plural rule for a locale (TranslationServer.get_plural_rules: full, language_COUNTRY,
    language), '' when unknown (the runtime then uses English (n != 1))."""
    global _RULES
    if _RULES is None:
        with open(os.path.join(os.path.dirname(__file__), "data", "plural_rules.json"), encoding="utf-8") as f:
            _RULES = json.load(f)["rules"]
    loc = locale.replace("-", "_")
    parts = loc.split("@")[0].split("_")
    country = next((p for p in parts[1:] if len(p) in (2, 3) and p.isupper() or p.isdigit()), None)
    for k in (loc, parts[0] + "_" + country if country else None, parts[0]):
        if k and k in _RULES:
            return _RULES[k]
    return ""


def _add(t, key, ctx, text):
    if ctx:
        t.setdefault("ctx", {}).setdefault(ctx, {})[key] = text
    else:
        t["msgs"][key] = text


def read_csv(path, delimiter=",", ver=(4, 4), params=None):
    """-> ({locale: table}, skipped column headers); table = {"msgs": {key: text}} (+ "ctx", "plural", "plural_forms").
    ver = (major, minor): 3.x stops at the first row whose column count differs from the header and keeps every
    column; 4.0-4.5 skip "_"/invalid-locale columns and wrong-length rows; 4.6+ also read ?context / ?plural columns,
    ?pluralrule rows, plural continuation rows, drop empty messages, honour unescape_keys/unescape_translations."""
    params = params or {}
    g3, g46 = ver[0] == 3, ver[0] >= 4 and ver[1] >= 6
    with open(path, "rb") as f:
        raw = f.read()
    txt = raw.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(txt, newline=""), delimiter=delimiter))
    if not rows or len(rows[0]) <= 1:
        return {}, []
    head = rows[0]
    cols, skipped, ctx_col, pl_col = [], [], -1, -1
    for i, h in enumerate(head[1:], 1):
        hs = h.strip()
        if g3:
            if not LOCALE_RE.match(hs):              # Godot 3 fails the whole import on an invalid locale
                raise ValueError("'%s' is not a valid locale" % h)
            cols.append((i, hs))
            continue
        low = hs.lower()
        if hs.startswith("_"):
            skipped.append(h)
        elif g46 and low == "?context" and ctx_col < 0:
            ctx_col = i
        elif g46 and low == "?plural" and pl_col < 0:
            pl_col = i
        elif not LOCALE_RE.match(hs):
            skipped.append(h)
        else:
            cols.append((i, hs.replace("-", "_")))
    out = {h: {"msgs": {}} for _, h in cols}
    unk = bool(params.get("unescape_keys", False)) if g46 else False
    unt = bool(params.get("unescape_translations", True)) if g46 else True
    plural_rows, pl_id, pl_ctx, pl_strs = False, "", "", {}

    def flush():
        for i, h in cols:
            if pl_strs.get(i):
                k = pl_ctx + "\x04" + pl_id if pl_ctx else pl_id
                out[h].setdefault("plural", {})[k] = pl_strs[i]
        pl_strs.clear()
    for r in rows[1:]:
        if g3:
            if len(r) != len(head):
                break
            if r[0]:
                for i, h in cols:
                    out[h]["msgs"][r[0]] = unescape(r[i])
            continue
        if not g46:
            if r and r[0] and len(r) == len(head):
                for i, h in cols:
                    out[h]["msgs"][r[0]] = unescape(r[i])
            continue
        if not r or (len(r) == 1 and not r[0]):
            continue
        if r[0].lower() == "?pluralrule":
            for i, h in cols:
                if i < len(r) and r[i] and "plural_forms" not in out[h]:
                    out[h]["plural_forms"] = r[i]
            continue
        mid = unescape(r[0]) if unk else r[0]
        if not plural_rows and not mid:
            continue
        mctx = r[ctx_col] if 0 <= ctx_col < len(r) else ""
        mpl = r[pl_col] if 0 <= pl_col < len(r) else ""
        if plural_rows and (mid or mctx or mpl):
            plural_rows = False
            flush()
        if not plural_rows and mpl:
            plural_rows, pl_id, pl_ctx = True, mid, mctx
        for i, h in cols:
            if i >= len(r):
                continue
            s = unescape(r[i]) if unt else r[i]
            if not s:
                continue
            if plural_rows:
                pl_strs.setdefault(i, []).append(s)
            else:
                _add(out[h], mid, mctx, s)
    if plural_rows:
        flush()
    return out, skipped


def _po_str(line):
    s = line[line.index('"') + 1: line.rindex('"')]
    return unescape(s)


def read_po(path):
    """-> (locale, plural_forms, msgs, ctx, plural)."""
    entries, cur, last = [], {}, None
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                if cur and not line:
                    entries.append(cur)
                    cur, last = {}, None
                continue
            if line.startswith('"'):
                if last is not None:
                    cur[last] = cur.get(last, "") + _po_str(line)
                continue
            key = line.split(None, 1)[0]
            if key in ("msgctxt", "msgid", "msgid_plural") or key.startswith("msgstr"):
                if key in ("msgctxt", "msgid") and ("msgid" in cur and any(k.startswith("msgstr") for k in cur)):
                    entries.append(cur)
                    cur = {}
                cur[key] = _po_str(line)
                last = key
    if cur:
        entries.append(cur)
    locale, pforms, msgs, ctx, plural = "", "", {}, {}, {}
    for e in entries:
        mid = e.get("msgid")
        if mid is None:
            continue
        if mid == "":                       # header
            for hl in e.get("msgstr", "").split("\n"):
                k, _, v = hl.partition(":")
                if k.strip().lower() == "language":
                    locale = v.strip()
                elif k.strip().lower() == "plural-forms":
                    pforms = v.strip()
            continue
        if "msgid_plural" in e:
            forms, n = [], 0
            while "msgstr[%d]" % n in e:
                forms.append(e["msgstr[%d]" % n])
                n += 1
            if any(forms):
                plural[e["msgctxt"] + "\x04" + mid if e.get("msgctxt") else mid] = forms
            continue
        s = e.get("msgstr", "")
        if s == "":                         # untranslated: Godot keeps the msgid
            continue
        if "msgctxt" in e:
            ctx.setdefault(e["msgctxt"], {})[mid] = s
        else:
            msgs[mid] = s
    return locale, pforms, msgs, ctx, plural


def csv_targets(res_csv, locales):
    """res://t/lang.csv + ["en","de"] -> {"en": "res://t/lang.en.translation", ...}"""
    base = res_csv[:-4]
    return {loc: "%s.%s.translation" % (base, loc) for loc in locales}
