"""Write/read EasyRPG translation files (``<game>/Language/<dir>/``: meta.ini + .po).

Output follows EasyRPG Tools' lcftrans (header, ``#.`` comments, ``msgctxt`` only for database entries,
multi-line msgids as ``msgid ""`` + one quoted line each). ``parse_po`` is a port of the engine's own
``Dictionary::FromPo`` so tests read the files exactly as the PSP will. The engine knows three escapes
only: ``\\\\``, ``\\n`` and ``\\"``.
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

LANGUAGE_DIR = "Language"

HEADER = (
    'msgid ""\n'
    'msgstr ""\n'
    '"Project-Id-Version: {title}\\n"\n'
    '"Language: {code}\\n"\n'
    '"MIME-Version: 1.0\\n"\n'
    '"Content-Type: text/plain; charset=UTF-8\\n"\n'
    '"Content-Transfer-Encoding: 8bit\\n"\n'
    '"X-CreatedBy: RPG Pocket"\n'
)


@dataclass
class PoEntry:
    context: str
    msgid: str
    msgstr: str
    comments: list[str] = field(default_factory=list)


def _escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _write_str(prefix: str, s: str) -> str:
    lines = s.split("\n")
    if len(lines) == 1:
        return f'{prefix} "{_escape(s)}"\n'
    out = [f'{prefix} ""']
    for i, line in enumerate(lines):
        out.append('"' + _escape(line) + ('\\n"' if i < len(lines) - 1 else '"'))
    return "\n".join(out) + "\n"


def render_po(entries: Iterable[PoEntry], title: str = "", code: str = "") -> str:
    parts = [HEADER.format(title=_escape(title.replace("\n", " ")), code=_escape(code)), ""]
    seen = set()
    for e in entries:
        k = (e.context, e.msgid)
        if k in seen or not e.msgid:
            continue
        seen.add(k)
        block = "".join(f"#. {c.replace(chr(10), ' ')}\n" for c in e.comments)
        if e.context:
            block += f'msgctxt "{_escape(e.context)}"\n'
        block += _write_str("msgid", e.msgid) + _write_str("msgstr", e.msgstr)
        parts.append(block)
    return "\n".join(parts)


def parse_po(text: str) -> dict[str, dict[str, str]]:
    """{context: {msgid: msgstr}} — a line-by-line port of EasyRPG's Dictionary::FromPo (empty msgstr dropped).
    Raises ValueError where the engine would show a parse error."""
    lines = iter(text.splitlines())
    res: dict[str, dict[str, str]] = {}
    state = {"ctx": "", "id": "", "str": ""}

    def extract(line: str, offset: int) -> str:
        if offset >= len(line):
            raise ValueError(f"empty line: {line!r}")
        out, slash, first = [], False, False
        for c in line[offset:]:
            if not first:
                if c == " ":
                    continue
                if c == '"':
                    first = True
                    continue
                raise ValueError(f'expected ", got {c!r}: {line!r}')
            if not slash and c == "\\":
                slash = True
            elif slash:
                slash = False
                if c == "\\":
                    out.append("\\")
                elif c == "n":
                    out.append("\n")
                elif c == '"':
                    out.append('"')
                else:
                    raise ValueError(f"bad escape \\{c}: {line!r}")
            else:
                if c == '"':
                    return "".join(out)
                out.append(c)
        raise ValueError(f"unterminated: {line!r}")

    def add() -> None:
        if state["str"]:
            res.setdefault(state["ctx"], {})[state["id"]] = state["str"]
        state.update(ctx="", id="", str="")

    def read_msgstr(first: str) -> None:
        state["str"] = extract(first, 6)
        for raw in lines:
            v = raw.strip()
            if not v or v.startswith("#"):
                break
            state["str"] += extract(v, 0)
        add()

    def read_msgid(first: str) -> bool:
        state["id"] = extract(first, 5)
        for raw in lines:
            v = raw.strip()
            if not v or v.startswith("msgstr"):
                read_msgstr(v)  # a blank line here is a parse error in the engine too
                return True
            state["id"] += extract(v, 0)
        return False

    found_header = False
    parse_item = False
    for raw in lines:
        v = raw.strip()
        if not found_header:
            if v.startswith("msgstr"):
                found_header = True
            continue
        if not parse_item:
            if v.startswith("msgctxt"):
                state["ctx"] = extract(v, 7)
                parse_item = True
            elif v.startswith("msgid"):
                parse_item = True
                read_msgid(v)
                parse_item = False
        else:
            if v.startswith("msgid"):
                read_msgid(v)
                parse_item = False
            elif v.startswith("msgstr"):
                read_msgstr(v)
                parse_item = False
    return res


def render_meta(name: str, code: str, description: str = "", game_title: str = "") -> str:
    lines = ["[Language]", f"Name={name}", f"Description={description}", f"Code={code}"]
    if game_title:
        lines.append(f"GameTitle={game_title}")
    return "\r\n".join(lines) + "\r\n"


def read_meta(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return out
    section = ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            section = s.strip("[]").strip().lower()
        elif section == "language" and "=" in s:
            k, v = s.split("=", 1)
            out[k.strip().lower()] = v.strip()
    return out


def language_root(game_dir: Path) -> Optional[Path]:
    """The game's Language folder in whatever case it exists (the engine matches it case-insensitively)."""
    for p in Path(game_dir).iterdir():
        if p.is_dir() and p.name.lower() == "language":
            return p
    return None


def write_language(game_dir: Path, lang_dir: str, files: dict[str, str], meta: str) -> Path:
    """Replace ``Language/<lang_dir>`` atomically-ish: write a sibling temp dir, then swap it in."""
    root = language_root(game_dir) or (Path(game_dir) / LANGUAGE_DIR)
    root.mkdir(parents=True, exist_ok=True)
    final = root / lang_dir
    tmp = root / f".{lang_dir}.rpgp-tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir()
    (tmp / "meta.ini").write_bytes(meta.encode("utf-8"))
    for name, text in files.items():
        (tmp / name).write_bytes(text.encode("utf-8"))
    old = root / f".{lang_dir}.rpgp-old"
    if old.exists():
        shutil.rmtree(old)
    # an existing folder with another case of the same name is the same folder for the engine
    for p in root.iterdir():
        if p.is_dir() and p.name.lower() == lang_dir.lower() and p.name != tmp.name:
            os.replace(p, old)
    os.replace(tmp, final)
    if old.exists():
        shutil.rmtree(old)
    return final


@dataclass
class InstalledTranslation:
    folder: str          # Language/<folder>
    name: str
    code: str
    description: str
    path: Path
    files: list[str]
    made_by_rpg_pocket: bool


def list_translations(game_dir: Path) -> list[InstalledTranslation]:
    root = language_root(game_dir)
    out = []
    if not root:
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or d.name.lower() == "default":
            continue
        meta = {}
        for p in d.iterdir():
            if p.name.lower() == "meta.ini":
                meta = read_meta(p)
        pos = sorted(p.name for p in d.iterdir() if p.suffix.lower() == ".po")
        ours = any(re.search(r"X-CreatedBy: RPG Pocket", (d / f).read_text("utf-8", "replace")[:600]) for f in pos[:1])
        out.append(InstalledTranslation(d.name, meta.get("name", d.name), meta.get("code", ""),
                                        meta.get("description", ""), d, pos, ours))
    return out
