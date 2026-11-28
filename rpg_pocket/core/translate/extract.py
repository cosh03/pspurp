"""Pull every translatable string out of an RPG Maker 2000/2003 game, the way EasyRPG matches them.

Mirrors ``player/src/translation.cpp`` (and EasyRPG Tools' lcftrans, which writes the same files):

* ``RPG_RT.ldb.po``: database strings, msgctxt ``"<array>.<field>"`` (``actors.name``, ``terms.new_game``).
  The engine also tries ``actors.1.name`` but only for fields that are array elements themselves, which
  never happens for these, so lcftrans' non-indexed form is the one that matches. Fields = lcftrans' list.
* ``RPG_RT.ldb.common.po`` (common events), ``RPG_RT.ldb.battle.po`` (troop pages), ``MapNNNN.po``:
  event text, no msgctxt. A ShowMessage (10110) plus the ShowMessage_2 (20110) lines right after it is one
  msgid, lines joined with ``\\n``. A ShowChoice (10140) is one msgid: the ShowChoiceOption (20140,
  param0 < 4) strings on the choice's indent up to ShowChoiceEnd. ChangeHeroName (10610) and the
  "actor name is" ConditionalBranch (12010, p0=5, p2=1) use msgctxt ``actors.name``; ChangeHeroTitle
  (10620) ``actors.title``; Maniac ShowStringPicture (3007) ``strpic``.
* ``RPG_RT.lmt.po``: map names (lcftrans: only real maps, not areas), no msgctxt.

Strings are decoded with the encoding the engine would pick: ``[EasyRPG] Encoding=`` in RPG_RT.ini, else a
detection that mirrors liblcf's (Shift-JIS when the system/terms text is valid Shift-JIS with Japanese in it
and the referenced title/system files exist, else Windows-1252). ``pin_encoding`` writes the choice into
RPG_RT.ini so the engine uses exactly the same one.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

from .. import lcf
from ..errors import RPGPocketError

# Event command codes (liblcf EventCommand::Code)
SHOW_MESSAGE = 10110
CHANGE_FACE = 10130
SHOW_CHOICE = 10140
CHANGE_HERO_NAME = 10610
CHANGE_HERO_TITLE = 10620
CONDITIONAL = 12010
SHOW_MESSAGE_2 = 20110
CHOICE_OPTION = 20140
CHOICE_END = 20141
MANIAC_STRPIC = 3007

LDB_PO = "RPG_RT.ldb.po"
COMMON_PO = "RPG_RT.ldb.common.po"
BATTLE_PO = "RPG_RT.ldb.battle.po"
LMT_PO = "RPG_RT.lmt.po"

# Message window: 320 px wide, 8 px border each side -> 304 px; face takes 8+48+16 px. Half-width glyph = 6 px.
MSG_WIDTH = 50
MSG_WIDTH_FACE = 38
MSG_LINES = 4

# Database chunk ids (liblcf generator/csv/fields.csv) -> {field id: field name}; = lcftrans' field list.
DB_FIELDS: dict[str, tuple[int, dict[int, str]]] = {
    "actors": (0x0B, {0x01: "name", 0x02: "title", 0x43: "skill_name"}),
    "classes": (0x1E, {0x01: "name"}),
    "skills": (0x0C, {0x01: "name", 0x02: "description", 0x03: "using_message1", 0x04: "using_message2"}),
    "items": (0x0D, {0x01: "name", 0x02: "description"}),
    "enemies": (0x0E, {0x01: "name"}),
    "states": (0x12, {0x01: "name", 0x33: "message_actor", 0x34: "message_enemy", 0x35: "message_already",
                      0x36: "message_affected", 0x37: "message_recovery"}),
}
TERMS_CHUNK = 0x15
TERMS = {
    0x01: "encounter", 0x02: "special_combat", 0x03: "escape_success", 0x04: "escape_failure", 0x05: "victory",
    0x06: "defeat", 0x07: "exp_received", 0x08: "gold_recieved_a", 0x09: "gold_recieved_b",
    0x0A: "item_recieved", 0x0B: "attacking", 0x0C: "enemy_critical", 0x0D: "actor_critical",
    0x0E: "defending", 0x0F: "observing", 0x10: "focus", 0x11: "autodestruction", 0x12: "enemy_escape",
    0x13: "enemy_transform", 0x14: "enemy_damaged", 0x15: "enemy_undamaged", 0x16: "actor_damaged",
    0x17: "actor_undamaged", 0x18: "skill_failure_a", 0x19: "skill_failure_b", 0x1A: "skill_failure_c",
    0x1B: "dodge", 0x1C: "use_item", 0x1D: "hp_recovery", 0x1E: "parameter_increase",
    0x1F: "parameter_decrease", 0x20: "enemy_hp_absorbed", 0x21: "actor_hp_absorbed",
    0x22: "resistance_increase", 0x23: "resistance_decrease", 0x24: "level_up", 0x25: "skill_learned",
    0x26: "battle_start", 0x27: "miss", 0x29: "shop_greeting1", 0x2A: "shop_regreeting1", 0x2B: "shop_buy1",
    0x2C: "shop_sell1", 0x2D: "shop_leave1", 0x2E: "shop_buy_select1", 0x2F: "shop_buy_number1",
    0x30: "shop_purchased1", 0x31: "shop_sell_select1", 0x32: "shop_sell_number1", 0x33: "shop_sold1",
    0x36: "shop_greeting2", 0x37: "shop_regreeting2", 0x38: "shop_buy2", 0x39: "shop_sell2",
    0x3A: "shop_leave2", 0x3B: "shop_buy_select2", 0x3C: "shop_buy_number2", 0x3D: "shop_purchased2",
    0x3E: "shop_sell_select2", 0x3F: "shop_sell_number2", 0x40: "shop_sold2", 0x43: "shop_greeting3",
    0x44: "shop_regreeting3", 0x45: "shop_buy3", 0x46: "shop_sell3", 0x47: "shop_leave3",
    0x48: "shop_buy_select3", 0x49: "shop_buy_number3", 0x4A: "shop_purchased3", 0x4B: "shop_sell_select3",
    0x4C: "shop_sell_number3", 0x4D: "shop_sold3", 0x50: "inn_a_greeting_1", 0x51: "inn_a_greeting_2",
    0x52: "inn_a_greeting_3", 0x53: "inn_a_accept", 0x54: "inn_a_cancel", 0x55: "inn_b_greeting_1",
    0x56: "inn_b_greeting_2", 0x57: "inn_b_greeting_3", 0x58: "inn_b_accept", 0x59: "inn_b_cancel",
    0x5C: "possessed_items", 0x5D: "equipped_items", 0x5F: "gold", 0x65: "battle_fight", 0x66: "battle_auto",
    0x67: "battle_escape", 0x68: "command_attack", 0x69: "command_defend", 0x6A: "command_item",
    0x6B: "command_skill", 0x6C: "menu_equipment", 0x6E: "menu_save", 0x70: "menu_quit", 0x72: "new_game",
    0x73: "load_game", 0x75: "exit_game", 0x76: "status", 0x77: "row", 0x78: "order", 0x79: "wait_on",
    0x7A: "wait_off", 0x7B: "level", 0x7C: "health_points", 0x7D: "spirit_points", 0x7E: "normal_status",
    0x7F: "exp_short", 0x80: "lvl_short", 0x81: "hp_short", 0x82: "sp_short", 0x83: "sp_cost", 0x84: "attack",
    0x85: "defense", 0x86: "spirit", 0x87: "agility", 0x88: "weapon", 0x89: "shield", 0x8A: "armor",
    0x8B: "helmet", 0x8C: "accessory", 0x92: "save_game_message", 0x93: "load_game_message", 0x94: "file",
    0x97: "exit_game_message", 0x98: "yes", 0x99: "no",
}
# Terms liblcf feeds to the encoding detector (ReaderUtil::DetectEncodings)
_DETECT_TERMS = (0x6E, 0x70, 0x72, 0x73, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x7B, 0x7C, 0x7D, 0x7E, 0x83,
                 0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8A, 0x8B, 0x8C, 0x92, 0x93, 0x97, 0x94, 0x98, 0x99)
COMMON_EVENTS_CHUNK = 0x19
TROOPS_CHUNK = 0x0F
SYSTEM_CHUNK = 0x16

# Width budgets (half-width columns) for database strings: menus are narrow, descriptions use the help window.
_DB_WIDTH = {"description": 50, "using_message1": 40, "using_message2": 40, "skill_name": 12}


# ---------------------------------------------------------------------------------------------- encoding
_CP_TO_PY = {932: "cp932", 936: "gbk", 949: "cp949", 950: "cp950"}


def _py_codec(cp: int) -> str:
    return _CP_TO_PY.get(cp, f"cp{cp}")


class Decoder:
    """Bytes -> str like ICU does for the engine's encodings (Windows code pages keep undefined bytes as C1)."""

    def __init__(self, codepage: int) -> None:
        self.codepage = codepage
        self.codec = _py_codec(codepage)

    def __call__(self, raw: bytes) -> str:
        if self.codepage in _CP_TO_PY:
            return raw.decode(self.codec)  # strict: undecodable strings are skipped by the caller
        try:
            return raw.decode(self.codec)
        except UnicodeDecodeError:
            return "".join(bytes([b]).decode(self.codec, errors="ignore") or chr(b) for b in raw)

    @property
    def name(self) -> str:
        return f"{self.codepage}"


def _ini_bytes(game_dir: Path) -> Optional[Path]:
    for p in Path(game_dir).iterdir():
        if p.is_file() and p.name.lower() == "rpg_rt.ini":
            return p
    return None


def ini_encoding(game_dir: Path) -> Optional[int]:
    """``[EasyRPG] Encoding=`` from RPG_RT.ini (what the engine reads first), or None."""
    p = _ini_bytes(game_dir)
    if not p:
        return None
    section = ""
    for line in p.read_bytes().decode("latin-1").splitlines():
        s = line.strip()
        if s.startswith("[") and "]" in s:
            section = s[1:s.index("]")].strip().lower()
        elif section == "easyrpg" and "=" in s:
            k, v = s.split("=", 1)
            if k.strip().lower() == "encoding":
                v = v.strip()
                if v.isdigit() and int(v):
                    return int(v)
                return None
    return None


def _find_ci(folder: Path, name: str) -> Optional[Path]:
    try:
        for p in folder.iterdir():
            if p.name.lower() == name.lower():
                return p
    except OSError:
        pass
    return None


def _resource_exists(game_dir: Path, sub: str, name: str) -> bool:
    d = _find_ci(game_dir, sub)
    if not d or not d.is_dir():
        return False
    low = name.lower()
    return any(p.stem.lower() == low or p.name.lower() == low for p in d.iterdir())


@dataclass
class EncodingGuess:
    codepage: int
    source: str      # "ini" | "detected" | "ascii"
    confident: bool


def detect_encoding(game_dir: Path, ldb: Optional[bytes] = None) -> EncodingGuess:
    """The encoding the engine will use for this game (see module doc)."""
    game_dir = Path(game_dir)
    cp = ini_encoding(game_dir)
    if cp:
        return EncodingGuess(cp, "ini", True)
    if ldb is None:
        ldb = _read_ci(game_dir, "RPG_RT.ldb")
    sysd, terms = {}, {}
    for cid, payload in _db_chunks(ldb):
        if cid == SYSTEM_CHUNK:
            sysd = {fid: v for fid, v in _safe_chunks(payload)}
        elif cid == TERMS_CHUNK:
            terms = {fid: v for fid, v in _safe_chunks(payload)}
    texts = [v for fid, v in sysd.items() if fid in (0x11, 0x12, 0x13, 0x14, 0x64)]
    texts += [terms[t] for t in _DETECT_TERMS if t in terms]
    blob = b" ".join(texts)
    if all(b < 0x80 for b in blob):
        return EncodingGuess(1252, "ascii", True)
    try:
        text = blob.decode("cp932")
        japanese = re.search(r"[぀-ヿ一-鿿ｦ-ﾟ]", text) is not None
    except UnicodeDecodeError:
        japanese = False
    if japanese:
        ok = True
        for fid, sub in ((0x11, "Title"), (0x13, "System")):
            raw = sysd.get(fid, b"")
            if raw and any(b >= 0x80 for b in raw):
                ok = ok and _resource_exists(game_dir, sub, raw.decode("cp932", errors="replace"))
        if ok:
            return EncodingGuess(932, "detected", True)
    return EncodingGuess(1252, "detected", False)


def pin_encoding(game_dir: Path, codepage: int) -> bool:
    """Write ``[EasyRPG] Encoding=<cp>`` into RPG_RT.ini (creates it) unless one is set. True if changed."""
    if ini_encoding(game_dir):
        return False
    p = _ini_bytes(game_dir) or (Path(game_dir) / "RPG_RT.ini")
    data = p.read_bytes() if p.exists() else b""
    nl = b"\r\n" if b"\r\n" in data or not data else b"\n"
    lines = data.split(nl) if data else []
    out, done, i = [], False, 0
    while i < len(lines):
        out.append(lines[i])
        if lines[i].strip().lower() == b"[easyrpg]":
            out.append(b"Encoding=%d" % codepage)
            done = True
        i += 1
    if not done:
        if out and out[-1].strip():
            out.append(b"")
        elif out and not out[-1].strip():
            out.pop()
            out.append(b"")
        out += [b"[EasyRPG]", b"Encoding=%d" % codepage, b""]
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(nl.join(out))
    tmp.replace(p)
    return True


# --------------------------------------------------------------------------------------------- data model
@dataclass
class Unit:
    """One translatable string = one .po entry (file, context, source) at one place in the game."""
    uid: str
    file: str          # .po file name
    context: str       # msgctxt ("" for event text)
    source: str        # msgid (lines joined with \n)
    kind: str          # message | choice | db | mapname | actor_name | actor_title | strpic
    where: str         # human readable place
    face: str = ""     # "FaceSet#index" active for this message box ("" = none)
    max_lines: int = 1
    width: int = 0     # half-width columns per line (0 = no check)
    choices: int = 0   # exact line count for choices

    @property
    def key(self) -> tuple[str, str, str]:
        """Entries the engine can't tell apart get one translation (it looks up by context + msgid)."""
        return (self.file if self.kind in ("db", "mapname") else "*", self.context, self.source)


@dataclass
class Scene:
    sid: str
    title: str          # "Map 3 (Forest) · event 12 'Old man' page 1"
    uids: list[str] = field(default_factory=list)


@dataclass
class Script:
    game_dir: Path
    codepage: int
    encoding_source: str
    units: dict[str, Unit] = field(default_factory=dict)
    scenes: list[Scene] = field(default_factory=list)
    actor_names: list[str] = field(default_factory=list)
    skipped: int = 0     # strings that can't be written to a .po (control characters / undecodable)

    def add(self, scene: Scene, u: Unit) -> None:
        self.units[u.uid] = u
        scene.uids.append(u.uid)

    def ordered_units(self) -> Iterator[Unit]:
        for s in self.scenes:
            for uid in s.uids:
                yield self.units[uid]

    @property
    def files(self) -> list[str]:
        return sorted({u.file for u in self.units.values()})


# ---------------------------------------------------------------------------------------------- LCF helpers
def _read_ci(game_dir: Path, name: str) -> bytes:
    p = _find_ci(Path(game_dir), name)
    if not p:
        raise RPGPocketError(f"This game has no {name}, so it can't be translated.")
    return p.read_bytes()


def _safe_chunks(data: bytes, pos: int = 0) -> Iterator[tuple[int, bytes]]:
    try:
        yield from lcf.iter_chunks(data, pos)
    except ValueError:
        return


def _db_chunks(ldb: bytes) -> Iterator[tuple[int, bytes]]:
    header, pos = lcf.read_header(ldb)
    if header != lcf.DB_HEADER:
        raise RPGPocketError("RPG_RT.ldb is damaged or not an RPG Maker 2000/2003 database.")
    yield from _safe_chunks(ldb, pos)


def read_array(data: bytes, pos: int = 0) -> tuple[list[tuple[int, dict[int, bytes]]], int]:
    """An LCF ``Array<Struct>``: count, then per element its id + chunks up to a 0 terminator."""
    out = []
    count, pos = lcf.read_ber(data, pos)
    for _ in range(count):
        eid, pos = lcf.read_ber(data, pos)
        fields: dict[int, bytes] = {}
        while pos < len(data):
            cid, pos = lcf.read_ber(data, pos)
            if cid == 0:
                break
            size, pos = lcf.read_ber(data, pos)
            fields[cid] = data[pos:pos + size]
            pos += size
        out.append((eid, fields))
    return out, pos


def _array(payload: bytes) -> list[tuple[int, dict[int, bytes]]]:
    try:
        return read_array(payload)[0]
    except (ValueError, IndexError):
        return []


@dataclass
class Command:
    code: int
    indent: int
    string: bytes
    params: list[int]


def read_commands(blob: bytes) -> list[Command]:
    out, pos = [], 0
    try:
        while pos < len(blob):
            code, pos = lcf.read_ber(blob, pos)
            if code == 0:
                break
            indent, pos = lcf.read_ber(blob, pos)
            n, pos = lcf.read_ber(blob, pos)
            s = blob[pos:pos + n]
            pos += n
            cnt, pos = lcf.read_ber(blob, pos)
            params = []
            for _ in range(cnt):
                v, pos = lcf.read_ber(blob, pos)
                params.append(v - (1 << 32) if v >= 1 << 31 else v)
            out.append(Command(code, indent, s, params))
    except ValueError:
        pass
    return out


_BAD_CTRL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


# ------------------------------------------------------------------------------------------- extraction
class _Extractor:
    def __init__(self, script: Script, decode: Decoder) -> None:
        self.s = script
        self.decode = decode
        self.n = 0

    def text(self, raw: bytes) -> Optional[str]:
        try:
            t = self.decode(raw)
        except UnicodeDecodeError:
            self.s.skipped += 1
            return None
        if _BAD_CTRL.search(t) or "\r" in t:
            self.s.skipped += 1   # the engine's .po parser can't carry these (no escapes for them)
            return None
        return t

    def new_uid(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}{self.n}"

    def events(self, scene: Scene, cmds: list[Command], file: str, where: str) -> None:
        """Walk one command list exactly like Translation::RewriteEventCommandMessage."""
        face = ""
        i = 0
        while i < len(cmds):
            c = cmds[i]
            if c.code == CHANGE_FACE:
                name = self.text(c.string) or ""
                face = f"{name}#{c.params[0] if c.params else 0}" if name else ""
                i += 1
            elif c.code == SHOW_MESSAGE:
                lines, line_no = [], i + 1
                raw_ok = True
                while True:
                    t = self.text(cmds[i].string)
                    raw_ok = raw_ok and t is not None
                    lines.append(t or "")
                    i += 1
                    if i >= len(cmds) or cmds[i].code != SHOW_MESSAGE_2:
                        break
                src = "\n".join(lines)
                if raw_ok and src.strip():
                    nxt_choice = i < len(cmds) and cmds[i].code == SHOW_CHOICE
                    max_lines = MSG_LINES
                    if nxt_choice:
                        n_opt = len(_choice_options(cmds, i))
                        if len(lines) + n_opt <= MSG_LINES:
                            max_lines = len(lines)  # choices share this box
                    self.s.add(scene, Unit(self.new_uid("m"), file, "", src, "message",
                                           f"{where}, line {line_no}", face, max_lines,
                                           MSG_WIDTH_FACE if face else MSG_WIDTH))
            elif c.code == SHOW_CHOICE:
                idx = _choice_options(cmds, i)
                opts = [self.text(cmds[j].string) for j in idx]
                if idx and all(o is not None for o in opts) and any(o.strip() for o in opts):
                    self.s.add(scene, Unit(self.new_uid("c"), file, "", "\n".join(opts), "choice",
                                           f"{where}, line {i + 1}", face, len(opts),
                                           (MSG_WIDTH_FACE if face else MSG_WIDTH) - 2, len(opts)))
                i += 1
            elif c.code in (CHANGE_HERO_NAME, CHANGE_HERO_TITLE) or (
                    c.code == CONDITIONAL and len(c.params) > 2 and c.params[0] == 5 and c.params[2] == 1):
                t = self.text(c.string)
                if t and t.strip():
                    title = c.code == CHANGE_HERO_TITLE
                    self.s.add(scene, Unit(self.new_uid("n"), file, "actors.title" if title else "actors.name", t,
                                           "actor_title" if title else "actor_name", f"{where}, line {i + 1}",
                                           width=12))
                i += 1
            elif c.code == MANIAC_STRPIC and c.string[:1] == b"\x01":
                end = 1
                while end < len(c.string) and c.string[end] not in (1, 2, 3):
                    end += 1
                try:
                    t = self.decode(c.string[1:end]).replace("\r\n", "\n")
                except UnicodeDecodeError:
                    t = None
                if t and t.strip() and not _BAD_CTRL.search(t):
                    self.s.add(scene, Unit(self.new_uid("p"), file, "strpic", t, "strpic", f"{where}, line {i + 1}",
                                           max_lines=t.count("\n") + 1, width=0))
                i += 1
            else:
                i += 1


def _choice_options(cmds: list[Command], i: int) -> list[int]:
    """Indexes of the ShowChoiceOption commands of the ShowChoice at ``i`` (BuildChoiceString)."""
    j = i + 1
    if j >= len(cmds):
        return []
    indent = cmds[j].indent
    out = []
    while j < len(cmds):
        c = cmds[j]
        if c.indent == indent:
            if c.code == CHOICE_OPTION and (c.params[0] if c.params else 0) < 4:
                out.append(j)
            if c.code == CHOICE_END:
                break
        j += 1
    return out


def extract(game_dir: Path, codepage: Optional[int] = None) -> Script:
    """Read the whole game: database, common events, battle events, map names, every map (story order:
    database, then maps in map-tree order, common and battle events last)."""
    game_dir = Path(game_dir)
    ldb = _read_ci(game_dir, "RPG_RT.ldb")
    guess = EncodingGuess(codepage, "given", True) if codepage else detect_encoding(game_dir, ldb)
    script = Script(game_dir, guess.codepage, guess.source)
    ex = _Extractor(script, Decoder(guess.codepage))

    chunks = dict(_db_chunks(ldb))
    # --- database
    for arr_name, (cid, fields) in DB_FIELDS.items():
        if cid not in chunks:
            continue
        scene = Scene(f"db.{arr_name}", f"Database: {arr_name}")
        for eid, f in _array(chunks[cid]):
            for fid, fname in fields.items():
                raw = f.get(fid)
                if not raw:
                    continue
                t = ex.text(raw)
                if t is None or not t.strip():
                    continue
                if arr_name == "actors" and fname == "name":
                    script.actor_names.append(t)
                w = _DB_WIDTH.get(fname, 20)
                script.add(scene, Unit(ex.new_uid("d"), LDB_PO, f"{arr_name}.{fname}", t, "db",
                                       f"{arr_name} #{eid} {fname}", max_lines=1, width=w))
        if scene.uids:
            script.scenes.append(scene)
    if TERMS_CHUNK in chunks:
        scene = Scene("db.terms", "Database: terms (menus, battle and shop messages)")
        for fid, raw in _safe_chunks(chunks[TERMS_CHUNK]):
            name = TERMS.get(fid)
            t = ex.text(raw) if name and raw else None
            if t and t.strip():
                script.add(scene, Unit(ex.new_uid("d"), LDB_PO, f"terms.{name}", t, "db", f"terms {name}",
                                       max_lines=1, width=max(MSG_WIDTH - 10, 0) if "message" in name or
                                       name.startswith(("shop_", "inn_")) or len(t) > 16 else 16))
        if scene.uids:
            script.scenes.append(scene)

    # --- maps in tree order
    names: dict[int, str] = {}
    order: list[int] = []
    try:
        lmt = _read_ci(game_dir, "RPG_RT.lmt")
        header, pos = lcf.read_header(lmt)
        infos, pos = read_array(lmt, pos)
        n, pos = lcf.read_ber(lmt, pos)
        for _ in range(n):
            v, pos = lcf.read_ber(lmt, pos)
            order.append(v)
        scene = Scene("lmt", "Map names")
        for mid, f in infos:
            mtype = lcf.read_ber(f[0x04], 0)[0] if 0x04 in f else -1
            t = ex.text(f.get(0x01, b""))
            if t is None:
                continue
            names[mid] = t
            if mtype == 1 and t.strip():
                script.add(scene, Unit(ex.new_uid("t"), LMT_PO, "", t, "mapname", f"map {mid} name", width=20))
        if scene.uids:
            script.scenes.append(scene)
    except (RPGPocketError, ValueError, IndexError):
        pass

    maps = {}
    for p in game_dir.iterdir():
        m = re.fullmatch(r"map(\d{4})\.lmu", p.name, re.IGNORECASE)
        if m and p.is_file():
            maps[int(m.group(1))] = p
    seq = [m for m in order if m in maps] + sorted(m for m in maps if m not in order)
    for mid in seq:
        data = maps[mid].read_bytes()
        try:
            header, pos = lcf.read_header(data)
        except ValueError:
            continue
        if header != lcf.MAP_HEADER:
            continue
        file = f"Map{mid:04d}.po"
        mname = names.get(mid, "")
        for cid, payload in _safe_chunks(data, pos):
            if cid != 0x51:
                continue
            for eid, ef in _array(payload):
                ename = ex.text(ef.get(0x01, b"")) or ""
                for pid, pf in _array(ef.get(0x05, b"")):
                    cmds = read_commands(pf.get(0x34, b""))
                    title = f"Map {mid} ({mname}) · event {eid} '{ename}' page {pid}"
                    scene = Scene(f"map{mid}.e{eid}.p{pid}", title)
                    ex.events(scene, cmds, file, title)
                    if scene.uids:
                        script.scenes.append(scene)

    # --- common events and battle events
    if COMMON_EVENTS_CHUNK in chunks:
        for eid, f in _array(chunks[COMMON_EVENTS_CHUNK]):
            ename = ex.text(f.get(0x01, b"")) or ""
            title = f"Common event {eid} '{ename}'"
            scene = Scene(f"ce{eid}", title)
            ex.events(scene, read_commands(f.get(0x16, b"")), COMMON_PO, title)
            if scene.uids:
                script.scenes.append(scene)
    if TROOPS_CHUNK in chunks:
        for tid, f in _array(chunks[TROOPS_CHUNK]):
            tname = ex.text(f.get(0x01, b"")) or ""
            for pid, pf in _array(f.get(0x0B, b"")):
                title = f"Battle event: troop {tid} '{tname}' page {pid}"
                scene = Scene(f"troop{tid}.p{pid}", title)
                ex.events(scene, read_commands(pf.get(0x0C, b"")), BATTLE_PO, title)
                if scene.uids:
                    script.scenes.append(scene)
    return script
