"""Fix packs: the format of one pack and its steps on a game's project (docs/GAME-FIXES.md).

A pack is data. It is read from a zip into memory, checked whole, and only then used: :meth:`Pack.apply_project` changes a
work copy of the project, nothing from the pack is ever run on the PC. Standard library only: the pack repo's tools
import this file, so a pack that passes there passes here.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .errors import PSPURPError

FORMAT = 1
MANIFEST = "pack.json"
MAX_PACK, MAX_UNPACKED, MAX_FILES = 16 << 20, 64 << 20, 2000
MAX_JSON = 1 << 20
MAX_STEPS = 2000
MAX_TEXT = 16 << 20                      # a project file an edit reads
# what a pack may bring: text and media the converter reads. No C# (its compiler runs on the PC), no libraries, no archives
CONTENT = frozenset((".gd", ".gdshader", ".gdshaderinc", ".shader", ".tscn", ".tres", ".cfg", ".json", ".txt", ".csv", ".po",
                     ".import", ".uid", ".png", ".jpg", ".jpeg", ".webp", ".ogg", ".wav", ".mp3", ".ttf", ".otf", ".fnt"))
# how these begin: ffmpeg goes by the content, and a playlist named .ogg would have it open other files of the PC
_STARTS = {".ogg": (b"OggS",), ".wav": (b"RIFF",), ".mp3": (b"ID3", b"\xff"), ".png": (b"\x89PNG",), ".jpg": (b"\xff\xd8",),
           ".jpeg": (b"\xff\xd8",), ".webp": (b"RIFF",)}
SETTINGS = {"budget_mb": (12, 15, 18, 24), "scale_mode": ("pixel", "smooth"),
            "screen_fit": ("auto", "fit", "integer", "crop")}
# caches in Godot's own folder that name removed classes and libraries
_CACHES = ("extension_list.cfg", "global_script_class_cache.cfg")
_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.I)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_SHA = re.compile(r"[0-9a-f]{64}")


class PackError(PSPURPError):
    """The pack can't be used (damaged, not allowed, made for something else). The text says why, in a few words."""


# --------------------------------------------------------------------------------------------- checks
def _need(ok, why: str) -> None:
    if not ok:
        raise PackError(why)


def safe_rel(name) -> str:
    """``name`` when it is a plain relative path every system can store, else PackError."""
    _need(isinstance(name, str) and 0 < len(name) <= 240, "it has a file without a usable name")
    bad = f"it names a place it may not touch ({name[:80]!r})"
    _need(not re.search(r'[\\:*?"<>|\x00-\x1f\x7f]', name) and not name.startswith("/"), bad)
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise PackError(bad) from None
    for part in name.split("/"):
        _need(part and not part.startswith(".") and part[-1] not in ". " and not _RESERVED.match(part), bad)
    return name


def _keys(d, need: tuple, may: tuple = ()) -> dict:
    _need(isinstance(d, dict), "its description is damaged")
    for k in need:
        _need(k in d, f"“{k}” is missing in its description")
    extra = sorted(str(k) for k in d if k not in need and k not in may)
    _need(not extra, f"it asks for something this PSPURP doesn't know ({', '.join(extra)[:80]})")
    return d


def _text(v, most: int, what: str, empty: bool = False) -> str:
    """One line of plain text for people."""
    _need(isinstance(v, str) and len(v) <= most and (empty or v.strip()) and "<" not in v
          and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in v), f"“{what}” in its description isn't usable")
    return v


def _num(v, low: int, high: int, what: str) -> int:
    _need(type(v) is int and low <= v <= high, f"“{what}” in its description isn't usable")
    return v


HEAD = ("id", "version", "format", "engine", "game", "game_version", "does", "files")
HEAD_MAY = ("needed", "names")


def check_head(d: dict) -> dict:
    """The keys index entry and pack.json share, checked; returned as a new dict."""
    _need(isinstance(d.get("id"), str) and _ID.fullmatch(d["id"]), "its id isn't usable")
    _need(isinstance(d.get("engine"), str) and _ID.fullmatch(d["engine"]), "its engine isn't usable")
    files, seen = [], set()
    _need(isinstance(d.get("files"), list) and 0 < len(d["files"]) <= 20, "it names no original files")
    for f in d["files"]:
        _keys(f, ("name", "size", "sha256"))
        _need(isinstance(f["sha256"], str) and _SHA.fullmatch(f["sha256"]) and f["sha256"] not in seen,
              "the checksum of an original file isn't usable")
        seen.add(f["sha256"])
        files.append({"name": _text(f["name"], 200, "name"), "size": _num(f["size"], 1, 1 << 40, "size"), "sha256": f["sha256"]})
    names = d.get("names", [])
    _need(isinstance(names, list) and len(names) <= 20, "“names” in its description isn't usable")
    _need(type(d.get("needed", False)) is bool, "“needed” in its description isn't usable")
    return {"id": d["id"], "version": _num(d.get("version"), 1, 1 << 30, "version"),
            "format": _num(d.get("format"), 1, FORMAT, "format"), "engine": d["engine"],
            "game": _text(d.get("game"), 100, "game"), "game_version": _text(d.get("game_version"), 60, "game_version"),
            "does": _text(d.get("does") if str(d.get("does")).endswith(".") else None, 200, "does"), "needed": d.get("needed", False), "files": files,
            "names": [_text(n, 200, "names") for n in names]}


def parse_json(data: bytes, what: str = "its description"):
    _need(len(data) <= MAX_JSON, f"{what} is too large")

    def once(pairs):
        out = dict(pairs)
        _need(len(out) == len(pairs), f"{what} says something twice")
        return out

    def never(_s):
        raise ValueError("not a number")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=once, parse_constant=never)
    except (ValueError, RecursionError):
        raise PackError(f"{what} is damaged") from None


# --------------------------------------------------------------------------------------------- the pack
@dataclass
class Pack:
    head: dict
    project: list = field(default_factory=list)
    lua: dict = field(default_factory=dict)              # {script in the project: Lua text}
    settings: dict = field(default_factory=dict)
    game_files: dict = field(default_factory=dict)       # {name in the game folder: bytes}
    content: dict = field(default_factory=dict)          # {path in the pack: bytes}

    # ---- the project
    def apply_project(self, root: Path, check: Callable[[], None] = lambda: None) -> None:
        """Every step on the project folder ``root`` (a work copy: it is half changed after an error)."""
        root = Path(root)
        for step in self.project:
            check()
            _STEPS[step["do"]](self, root, step)
        for n in _CACHES:
            p = root / ".godot" / n
            if (root / ".godot").is_symlink():
                raise PackError("the game's project has a link in it")
            if p.is_file() or p.is_symlink():
                p.unlink()

    def under(self, folder: str) -> dict:
        """{path below ``folder``: bytes} of the pack's files."""
        return {n[len(folder) + 1:]: d for n, d in self.content.items() if n.startswith(folder + "/")}


def read(data: bytes) -> Pack:
    """The pack in the zip file ``data``, wholly checked. PackError when anything in it isn't allowed."""
    _need(len(data) <= MAX_PACK, "it is too large")
    files: dict[str, bytes] = {}
    total, low = 0, set()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
            _need(len(infos) <= MAX_FILES, "it has too many files")
            for i in infos:
                # orig_filename: ZipFile cuts names at a NUL and turns the system's separator into "/"
                name, mode = i.orig_filename, i.external_attr >> 16
                if name.endswith("/") and i.file_size == 0:
                    safe_rel(name[:-1])
                    continue
                safe_rel(name)
                _need(not mode or stat.S_IFMT(mode) in (0, stat.S_IFREG), "it has a link in it")
                _need(not i.flag_bits & 1 and i.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), "it is damaged")
                key = unicodedata.normalize("NFC", name).casefold()
                _need(key not in low, "it has two files of the same name")
                low.add(key)
                with z.open(i) as f:                     # the size in the header is only what the zip says
                    d = f.read(MAX_UNPACKED - total + 1)
                total += len(d)
                _need(total <= MAX_UNPACKED, "it is too large")
                files[name] = d
    except PackError:
        raise
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError, ValueError, NotImplementedError, RuntimeError):
        raise PackError("it is damaged") from None
    return from_files(files)


def from_files(files: dict) -> Pack:
    _need(MANIFEST in files, "its description is missing")
    d = parse_json(files[MANIFEST])
    _need(isinstance(d, dict), "its description is damaged")
    _need(type(d.get("format")) is int and d["format"] <= FORMAT, "it needs a newer PSPURP")
    _keys(d, HEAD, HEAD_MAY + ("author", "page", "project", "lua", "settings", "game_files"))
    p = Pack(check_head(d))
    for k in ("author", "page"):
        _text(d.get(k, ""), 200, k, empty=True)
    rest = {n: b for n, b in files.items() if n != MANIFEST}
    p.content = rest
    used: set[str] = set()

    steps = d.get("project", [])
    _need(isinstance(steps, list) and len(steps) <= MAX_STEPS, "its list of steps isn't usable")
    p.project = [_check_step(s, p, used) for s in steps]

    lua = d.get("lua", [])
    _need(isinstance(lua, list) and len(lua) <= 100, "its Lua list isn't usable")
    for e in lua:
        _keys(e, ("script", "from"), ("why",))
        script, src = safe_rel(e["script"]), safe_rel(e["from"])
        _need(script.endswith(".gd") and src.endswith(".lua") and src in rest and script not in p.lua, "its Lua list isn't usable")
        _need(not rest[src].startswith(b"\x1b"), "it has compiled code in it")
        p.lua[script] = _utf8(rest[src], src)
        used.add(src)

    settings = d.get("settings", {})
    _keys(settings, (), tuple(SETTINGS))
    for k, v in settings.items():
        _need(any(type(v) is type(x) and v == x for x in SETTINGS[k]), f"its setting “{k}” isn't usable")
    p.settings = dict(settings)

    gf = d.get("game_files", {})
    _need(isinstance(gf, dict) and len(gf) <= 20, "its list of game files isn't usable")
    for name, src in gf.items():
        safe_rel(name)
        _need("/" not in name and safe_rel(src) in rest and src.endswith(".txt"), "its list of game files isn't usable")
        p.game_files[name] = rest[src]
        used.add(src)

    left = sorted(set(rest) - used)
    _need(not left, f"it has a file nothing uses ({left[0][:80]})" if left else "")
    return p


def _utf8(data: bytes, name: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise PackError(f"{name} isn't readable text") from None


# --------------------------------------------------------------------------------------------- the steps
def _check_step(s, pack: Pack, used: set) -> dict:
    _need(isinstance(s, dict) and s.get("do") in _STEPS, f"it asks for something this PSPURP doesn't know "
          f"({str(s.get('do') if isinstance(s, dict) else s)[:40]})")
    do = s["do"]
    if do == "remove":
        _keys(s, ("do", "path"), ("why",))
        safe_rel(s["path"])
    elif do == "edit":
        _keys(s, ("do", "path", "line"), ("lines", "find", "with", "text", "why"))
        _need(os.path.splitext(safe_rel(s["path"]))[1].lower() in CONTENT or s["path"] == "project.godot",
              f"it changes a file of a kind it may not change ({s['path'][:80]})")
        _need(isinstance(s["line"], str) and _SHA.fullmatch(s["line"]), "an edit doesn't say which line")
        _num(s.get("lines", 1), 1, 200, "lines")
        if "text" in s:
            _need("find" not in s and "with" not in s and (s["text"] is None or isinstance(s["text"], str)), "an edit isn't usable")
        else:
            _need(isinstance(s.get("find"), str) and s["find"] and isinstance(s.get("with"), str), "an edit isn't usable")
    elif do == "add":
        _keys(s, ("do", "from"), ("replace", "why"))
        got = pack.under(safe_rel(s["from"]))
        _need(got, f"the folder {s['from']} is missing")
        _need(isinstance(s.get("replace", []), list), "a step isn't usable")
        for r in s.get("replace", []):
            _need(safe_rel(r) in got, "a step isn't usable")
        for rel, data in got.items():
            ext = os.path.splitext(rel)[1].lower()
            _need(ext in CONTENT and data.startswith(_STARTS.get(ext, b"")), f"it has a file of a kind it may not bring ({rel[:80]})")
            used.add(f"{s['from']}/{rel}")
    elif do == "drop_calls":
        _keys(s, ("do", "names"), ("why",))
        _need(isinstance(s["names"], list) and 0 < len(s["names"]) <= 100
              and all(isinstance(n, str) and _NAME.fullmatch(n) for n in s["names"]), "a step isn't usable")
    elif do == "retype":
        _keys(s, ("do", "classes"), ("why",))
        _need(isinstance(s["classes"], dict) and 0 < len(s["classes"]) <= 200, "a step isn't usable")
        for name, c in s["classes"].items():
            _keys(c, ("base", "script"))
            _need(_NAME.fullmatch(name) and isinstance(c["base"], str) and _NAME.fullmatch(c["base"])
                  and isinstance(c["script"], str) and c["script"].startswith("res://"), "a step isn't usable")
            safe_rel(c["script"][6:])
    else:
        _keys(s, ("do",), ("why",))
    return dict(s)


def inside(root: Path, rel: str) -> Path:
    """``root/rel``; PackError when a link lies on the way (it could lead out of the work folder)."""
    p = Path(root)
    for part in safe_rel(rel).split("/"):
        p = p / part
        if p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction()):
            raise PackError(f"{rel} is a link in the game's project")
    return p


def _read(p: Path, rel: str) -> str:
    try:
        _need(p.is_file(), f"the game has no {rel}")
        _need(p.stat().st_size <= MAX_TEXT, f"{rel} is too large")
        return _utf8(p.read_bytes(), rel)
    except OSError as e:
        raise PackError(f"{rel} couldn't be read ({e})") from e


def _write(p: Path, data: bytes) -> None:
    """A new file in the place of the old one: a hard link to the original (or a read-only file) is never written to."""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".pspurp-new")
    tmp.write_bytes(data)
    os.replace(tmp, p)


def _texts(root: Path, exts: tuple):
    """(path, text) of every project file with one of these endings, links left out, in a fixed order."""
    for d, dirs, names in os.walk(root):            # never into linked folders
        dirs.sort()
        for n in sorted(names):
            p = Path(d) / n
            if n.lower().endswith(exts) and not p.is_symlink():
                yield p, _read(p, p.relative_to(root).as_posix())


def _remove(pack: Pack, root: Path, s: dict) -> None:
    p = inside(root, s["path"])
    if p.is_dir():
        shutil.rmtree(p)
    else:
        _need(p.is_file(), f"the game has no {s['path']}")
        p.unlink()


def line_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def edit_text(text: str, s: dict, rel: str) -> str:
    """``text`` after the edit ``s`` (see docs/GAME-FIXES.md, step "edit")."""
    lines = text.split("\n")
    end = "\r" if lines[0].endswith("\r") else ""
    plain = [ln[:-1] if ln.endswith("\r") else ln for ln in lines]
    n = s.get("lines", 1)
    at = [i for i in range(len(plain) - n + 1) if line_hash("\n".join(plain[i:i + n])) == s["line"]]
    _need(len(at) == 1, f"a line to change was found {len(at)} times in {rel}")
    i = at[0]
    if "text" in s:
        new = s["text"]
    else:
        old = "\n".join(plain[i:i + n])
        _need(old.count(s["find"]) == 1, f"a place to change was found {old.count(s['find'])} times in {rel}")
        new = old.replace(s["find"], s["with"])
    if new is None:
        put = []
    else:
        put = [ln + end for ln in new.replace("\r\n", "\n").split("\n")]
        if i + n == len(lines) and put and end:      # the file's last line has no line end
            put[-1] = put[-1][:-1]
    return "\n".join(lines[:i] + put + lines[i + n:])


def _edit(pack: Pack, root: Path, s: dict) -> None:
    p = inside(root, s["path"])
    _write(p, edit_text(_read(p, s["path"]), s, s["path"]).encode("utf-8"))


def _add(pack: Pack, root: Path, s: dict) -> None:
    replace = set(s.get("replace", []))
    for rel, data in sorted(pack.under(s["from"]).items()):
        p = inside(root, rel)
        _need(p.is_file() if rel in replace else not p.exists(),
              f"the game has no {rel}" if rel in replace else f"the game already has {rel}")
        _write(p, data)


def _drop_calls(pack: Pack, root: Path, s: dict) -> None:
    names = "|".join(map(re.escape, s["names"]))
    call = re.compile(r"^([ \t]*)(?:[\w.]+\.)?(?:%s)(?:\.call_deferred)?\(\)[ \t]*(?=\r?$)" % names, re.M)
    left, total = re.compile(r"\b(?:%s)\b" % names), 0
    for p, t in _texts(root, (".gd",)):
        new, n = call.subn(r"\1pass", t)
        total += n
        _need(not left.search(new), f"{p.relative_to(root).as_posix()} uses a function in a way the fix doesn't know")
        if n:
            _write(p, new.encode("utf-8"))
    _need(total, "the calls to take out aren't in the game")


def retype_text(text: str, classes: dict) -> tuple[str, int]:
    """``type="BulletManager"`` nodes / resources of these classes -> the base type + the script in the class's place."""
    n = 0
    for name, c in classes.items():
        ref = '[ext_resource type="Script" path="%s" id="psp_%s"]\n' % (c["script"], name.lower())
        script = 'script = ExtResource("psp_%s")\n' % name.lower()
        res = re.compile(r'^\[gd_resource type="%s"' % name)
        node = re.compile(r'^(\[node [^\n]*type=)"%s"([^\n]*\]\n)' % name, re.M)
        used = True
        if res.search(text):
            text = res.sub('[gd_resource type="%s" script_class="%s"' % (c["base"], name), text)
            text = text.replace("\n[resource]\n", "\n[resource]\n" + script, 1)
        elif node.search(text):
            text = node.sub(lambda m: '%s"%s"%s%s' % (m[1], c["base"], m[2], script), text)
        else:
            used = False
        text, k = re.subn(r'(\[ext_resource type=)"%s"' % name, r'\1"%s"' % c["base"], text)
        n += k
        if used:
            head = text.index("\n") + 1
            text = text[:head] + "\n" + ref + text[head:]
            n += 1
    return text, n


def _retype(pack: Pack, root: Path, s: dict) -> None:
    total = 0
    for p, t in _texts(root, (".tscn", ".tres")):
        new, n = retype_text(t, s["classes"])
        total += n
        if n:
            _write(p, new.encode("utf-8"))
    _need(total, "the classes to replace aren't in the game")


def _items(text: str, at: int) -> tuple[list[str], int]:
    """The elements of the list whose "[" is before ``at``, and where its "]" is. Strings and brackets in them count."""
    out, depth, quoted, start, i = [], 0, False, at, at
    while i < len(text):
        c = text[i]
        if quoted:
            i += c == "\\"
            quoted = c != '"'
        elif c == '"':
            quoted = True
        elif c in "([{":
            depth += 1
        elif c in ")]}" and depth:
            depth -= 1
        elif c == "]" or (c == "," and not depth):
            out.append(text[start:i].strip())
            start = i + 1
            if c == "]":
                return [e for e in out if e], i
        i += 1
    raise PackError("project.godot is damaged")


def gamepad_only_text(text: str) -> tuple[str, int]:
    """project.godot's text without the keyboard events of its input actions, and how many there were."""
    out, at, n = [], 0, 0
    for m in re.finditer(r'"events": *\[', text):
        if m.start() < at:
            continue
        events, end = _items(text, m.end())
        keep = [e for e in events if not re.match(r"Object\(InputEventKey\b", e)]
        if len(keep) < len(events):
            n += len(events) - len(keep)
            out += [text[at:m.end()], "\n, ".join(keep), "\n"]
            at = end
    return "".join(out) + text[at:], n


def _gamepad_only(pack: Pack, root: Path, s: dict) -> None:
    p = inside(root, "project.godot")
    new, n = gamepad_only_text(_read(p, "project.godot"))
    _need(n, "the game has no keyboard controls to take out")
    _write(p, new.encode("utf-8"))


_STEPS = {"remove": _remove, "edit": _edit, "add": _add, "drop_calls": _drop_calls, "retype": _retype,
          "gamepad_only": _gamepad_only}
