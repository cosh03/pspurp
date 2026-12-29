"""Per-game controls (format 1, shared with the PSP players: pspurp-launcher docs/CONTROLS.md).

* Built-in presets: ``data/controls/presets.cfg`` (an identical copy of the launcher's ``src/controls/presets.cfg``,
  read-only here).
* User presets: ``<library>/controls/presets.cfg`` (same format; ids start with ``user-``; scoped by ``engine``).
* A game's assignment lives in its library record: ``GameRecord.controls = {"preset": id, "overrides": {key: value},
  "updated": iso}`` (overrides: inputs, ``mouse.<input>``, ``stick``, ``mouse``). ``GameRecord.controls_card``
  remembers what the app last wrote to (or read from) the card, so a stale file can be told from one changed on the PSP.

At sync the app writes ``games/<id>/controls.cfg`` (only for games with an assignment; no file = the player's own
behaviour), ``PSP/PSPURP/controls/presets.cfg`` (built-ins + user presets) and, for RetroArch games, a per-game
remap ``PSP/RETROARCH/CONFIG/<core name>/<ROM name>.rmp``. A card file the app didn't write that is newer than the
library's assignment is never overwritten or removed: two-way sync takes it into the library (:func:`import_from_card`).
EasyRPG games without an assignment use the library's EasyRPG default preset, written into EasyRPG's own config.ini
(:func:`write_easyrpg_default`).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from . import gamemaker_controls, paths, there, unread
from .errors import PSPURPError

FORMAT = 1
INPUTS = ("UP", "DOWN", "LEFT", "RIGHT", "CROSS", "CIRCLE", "SQUARE", "TRIANGLE", "L", "R", "START", "SELECT")
ENGINES = ("love", "pico8", "tic80", "ags", "easyrpg", "bitsy", "retro", "godot", "gamemaker")
STICK_MODES = ("dpad", "mouse", "analog", "off")
MOUSE_MODES = ("auto", "on", "off")
USER_PREFIX = "user-"
CONTROLS_FILE = "controls.cfg"
PRESETS_FILE = "presets.cfg"
CARD_PRESETS_REL = ("PSP", "PSPURP", "controls", PRESETS_FILE)
CARD_PRESETS_MAX_BYTES = 1 << 20   # far above any real presets.cfg (the HOME menu edits at most 20 KB)
# the preset a player uses without a controls.cfg (pspurp_controls_default_preset in the launcher)
DEFAULT_PRESET = {"love": "love-gamepad", "pico8": "pico8-symbols", "tic80": "tic80-default", "ags": "ags-default",
                  "easyrpg": "easyrpg-default", "bitsy": "bitsy-default", "retro": "retro-default",
                  "godot": "godot-default", "gamemaker": "gamemaker-default"}
TIME_TOLERANCE_S = 2.0       # FAT modification times have 2-second steps
_SYSTEM_ENGINE = {"rpgmaker": "easyrpg", "gba": "retro", "gb": "retro", "gbc": "retro", "nes": "retro"}
_INPUT_SET = set(INPUTS)


def engine_for_system(system: str) -> str:
    """Controls engine id for an app system id (rpgmaker → easyrpg, gba/gb/gbc/nes → retro)."""
    e = _SYSTEM_ENGINE.get(system, system)
    return e if e in ENGINES else ""


def builtin_presets_file() -> Path:
    return paths.package_dir() / "core" / "data" / "controls" / PRESETS_FILE


# ---- the format ----------------------------------------------------------------------------------------------
def _norm_key(key: str) -> str:
    """Inputs upper case (``mouse.`` prefix lower), every other key lower case."""
    k = key.strip()
    low = k.lower()
    if low.startswith("mouse.") and k[6:].upper() in _INPUT_SET:
        return "mouse." + k[6:].upper()
    if k.upper() in _INPUT_SET:
        return k.upper()
    return low


_COMMENT = re.compile(r"(^|\s)[#;].*$")


def _strip_value(v: str) -> str:
    return _COMMENT.sub("", v).strip()


@dataclass
class Mapping:
    """One preset section or one controls.cfg."""
    id: str = ""                 # preset id ("" for a controls.cfg)
    engine: str = ""
    name: str = ""
    preset: str = ""             # controls.cfg: the preset it came from
    stick: str = ""
    mouse: str = ""
    inputs: dict = field(default_factory=dict)   # "CROSS" / "mouse.CROSS" -> "pad:a key:space"
    extra: dict = field(default_factory=dict)    # unknown keys, kept for later
    version: int = FORMAT

    def get(self, key: str) -> str:
        key = _norm_key(key)
        if key in ("stick", "mouse", "name", "engine", "preset"):
            return getattr(self, key)
        return self.inputs.get(key, "")

    def set(self, key: str, value: str) -> None:
        key = _norm_key(key)
        if key in ("engine", "name", "preset", "stick", "mouse"):
            setattr(self, key, value)
        elif key == "version":
            try:
                self.version = int(value)
            except ValueError:
                self.version = FORMAT
        elif key in _INPUT_SET or key.startswith("mouse."):
            self.inputs[key] = value
        else:
            self.extra[key] = value

    def ordered_inputs(self) -> list[tuple[str, str]]:
        main = [(k, self.inputs[k]) for k in INPUTS if k in self.inputs]
        mouse = [(f"mouse.{k}", self.inputs[f"mouse.{k}"]) for k in INPUTS if f"mouse.{k}" in self.inputs]
        return main + mouse

    def lines(self, with_header_keys: bool = True) -> list[str]:
        out = []
        for k in ("engine", "preset", "name", "stick", "mouse"):
            v = getattr(self, k)
            if v and (with_header_keys or k not in ("preset",)):
                out.append(f"{k} = {v}")
        out += [f"{k} = {v}" for k, v in self.ordered_inputs()]
        out += [f"{k} = {v}" for k, v in self.extra.items()]
        return out


def _pairs(text: str) -> Iterable[tuple[int, str, str, str]]:
    """(line no, kind, key, value): kind "section" (key = id) or "kv"."""
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and "]" in line:
            yield n, "section", line[1:line.index("]")].strip(), ""
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        yield n, "kv", k.strip(), _strip_value(v)


def parse_controls(text: str) -> Mapping:
    m = Mapping()
    for _, kind, k, v in _pairs(text):
        if kind == "kv" and k:
            m.set(k, v)
    return m


def serialize_controls(m: Mapping) -> str:
    lines = ["# PSPURP controls, format 1 (written by the PSPURP app)", f"version = {FORMAT}"]
    lines += m.lines()
    return "\n".join(lines) + "\n"


def parse_presets(text: str) -> list[Mapping]:
    out: list[Mapping] = []
    cur: Optional[Mapping] = None
    for _, kind, k, v in _pairs(text):
        if kind == "section":
            cur = Mapping(id=k)
            out.append(cur)
        elif cur is not None and k:
            cur.set(k, v)
    return out


def serialize_presets(presets: Iterable[Mapping], header: str = "") -> str:
    lines = [header or "# PSPURP controls presets, format 1 (written by the PSPURP app)"]
    for p in presets:
        lines += ["", f"[{p.id}]"] + p.lines(with_header_keys=False)
    return "\n".join(lines) + "\n"


# ---- presets ---------------------------------------------------------------------------------------------------
_BUILTINS: Optional[list[Mapping]] = None


def builtin_presets() -> list[Mapping]:
    global _BUILTINS
    if _BUILTINS is None:
        _BUILTINS = parse_presets(builtin_presets_file().read_text(encoding="utf-8"))
    return [_copy(p) for p in _BUILTINS]


def _copy(m: Mapping) -> Mapping:
    return Mapping(m.id, m.engine, m.name, m.preset, m.stick, m.mouse, dict(m.inputs), dict(m.extra), m.version)


def user_presets_file(lib) -> Path:
    return Path(lib.root) / "controls" / PRESETS_FILE


def user_presets(lib) -> list[Mapping]:
    try:
        text = user_presets_file(lib).read_text(encoding="utf-8")
    except OSError:
        return []
    return [p for p in parse_presets(text) if p.id.startswith(USER_PREFIX) and p.engine in ENGINES]


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)


def _own_presets(lib) -> list[Mapping]:
    """:func:`user_presets` to be saved again: with a file that can't be read there is no saying what they are."""
    try:
        there.read_bytes(user_presets_file(lib))
    except OSError as e:
        raise PSPURPError(f"Your controls presets on this PC couldn't be read ({e.strerror or e}), so they weren't "
                          "changed. Try again.") from e
    return user_presets(lib)


def save_user_presets(lib, presets: list[Mapping]) -> None:
    _write_text(user_presets_file(lib), serialize_presets(presets, "# PSPURP user controls presets, format 1"))


def user_preset_id(lib, name: str) -> str:
    base = USER_PREFIX + (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "preset")
    have = {p.id for p in all_presets(lib)}
    pid, n = base, 2
    while pid in have:
        pid, n = f"{base}-{n}", n + 1
    return pid


def add_user_preset(lib, m: Mapping) -> Mapping:
    """Store a user preset (id made from its name when it has no ``user-`` id yet); replaces the same id."""
    if m.engine not in ENGINES:
        raise PSPURPError("A controls preset needs a player.")
    m = _copy(m)
    if not m.id.startswith(USER_PREFIX):
        m.id = user_preset_id(lib, m.name or m.engine)
    m.preset = ""
    rest = [p for p in _own_presets(lib) if p.id != m.id]
    save_user_presets(lib, rest + [m])
    return m


def remove_user_preset(lib, preset_id: str) -> None:
    save_user_presets(lib, [p for p in _own_presets(lib) if p.id != preset_id])


def all_presets(lib=None, engine: str = "") -> list[Mapping]:
    out = builtin_presets() + (user_presets(lib) if lib is not None else [])
    return [p for p in out if not engine or p.engine == engine]


def find_preset(preset_id: str, lib=None, engine: str = "") -> Optional[Mapping]:
    for p in all_presets(lib, engine):
        if p.id == preset_id:
            return p
    return None


# ---- assignments -----------------------------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _ts(iso: str) -> Optional[float]:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return None


def assignment(rec) -> dict:
    a = getattr(rec, "controls", None) or {}
    return a if a.get("preset") else {}


def set_assignment(lib, game_id: str, preset_id: str, overrides: Optional[dict] = None) -> None:
    """Give a game a controls preset (+ per-key overrides); ``preset_id`` "" removes the assignment."""
    rec = lib.get(game_id)
    engine = engine_for_system(rec.system)
    if preset_id:
        if not engine:
            raise PSPURPError("This game's player has no controls settings.")
        if find_preset(preset_id, lib, engine) is None:
            raise PSPURPError("That controls preset doesn't exist for this game's player.")
        ov = {_norm_key(k): str(v) for k, v in (overrides or {}).items()}
        rec.controls = {"preset": preset_id, "overrides": ov, "updated": _now_iso()}
    else:
        rec.controls = {"updated": _now_iso()} if getattr(rec, "controls", None) else {}
    lib.save()


def resolve(lib, rec) -> Optional[Mapping]:
    """The game's full mapping (preset + overrides), None without an assignment."""
    a = assignment(rec)
    engine = engine_for_system(rec.system)
    if not a or not engine:
        return None
    base = find_preset(a["preset"], lib, engine) or find_preset(DEFAULT_PRESET[engine], lib, engine)
    m = _copy(base)
    m.preset, m.id = base.id, ""
    for k, v in (a.get("overrides") or {}).items():
        m.set(k, v)
    m.engine = engine
    return m


def controls_text(lib, rec) -> Optional[str]:
    """What ``controls.cfg`` holds for this game (None = no assignment, no file)."""
    m = resolve(lib, rec)
    return serialize_controls(m) if m is not None else None


def summary(lib, rec) -> list[str]:
    """Plain lines for the game details: "Preset: …" then "CROSS: pad:a key:space" (empty without an assignment)."""
    m = resolve(lib, rec)
    if m is None:
        return []
    ov = (assignment(rec).get("overrides") or {})
    head = f"Preset: {m.name or m.preset}" + (f" (+{len(ov)} changed)" if ov else "")
    out = [head] + ([f"Stick: {m.stick}"] if m.stick else [])
    labels = labels_for(rec)
    return out + [f"{k}: {v}" + (f" ({action_verb(v, labels)})" if action_verb(v, labels) else "")
                  for k, v in m.ordered_inputs() if not k.startswith("mouse.")]


def assignment_from_mapping(lib, m: Mapping, engine: str) -> dict:
    """Preset + overrides that give this mapping (a controls.cfg read back from the card)."""
    base = find_preset(m.preset, lib, engine) if m.preset else None
    if base is None:
        base = find_preset(DEFAULT_PRESET[engine], lib, engine)
    ov = {}
    for k in ("stick", "mouse"):
        if getattr(m, k) and getattr(m, k) != getattr(base, k):
            ov[k] = getattr(m, k)
    for k, v in m.inputs.items():
        if base.inputs.get(k) != v:
            ov[k] = v
    return {"preset": base.id, "overrides": ov}


# ---- RetroArch per-game remaps -------------------------------------------------------------------------------
# libretro joypad ids; RetroArch's PSP pad: Cross = B slot, Circle = A, Square = Y, Triangle = X. A remap line
# input_player1_btn_<slot> = "<id>" makes the physical button of that slot send libretro button <id> (the same
# meaning as runtimes.RMP_KEYS: btn_b = "8" puts A on Cross).
RETRO_IDS = {"b": 0, "y": 1, "select": 2, "start": 3, "up": 4, "down": 5, "left": 6, "right": 7, "a": 8, "x": 9,
             "l": 10, "r": 11, "l2": 12, "r2": 13, "l3": 14, "r3": 15}
PSP_SLOT = {"UP": "up", "DOWN": "down", "LEFT": "left", "RIGHT": "right", "CROSS": "b", "CIRCLE": "a",
            "SQUARE": "y", "TRIANGLE": "x", "L": "l", "R": "r", "START": "start", "SELECT": "select"}
RMP_UNMAPPED = "-1"   # RetroArch reads -1 as RARCH_UNMAPPED (unbound); game remap load checked on the PSP
CORE_NAMES = {"gpsp": "gpSP", "gambatte": "Gambatte", "quicknes": "QuickNES"}   # RetroArch library names


def rmp_keys(m: Mapping) -> dict[str, str]:
    """Remap lines for a retro mapping: every PSP button's slot → the libretro id of its first retro: action."""
    out = {}
    for inp in INPUTS:
        val = RMP_UNMAPPED
        for act in m.inputs.get(inp, "").split():
            act = act.lstrip("~")
            if act.startswith("retro:") and act[6:].lower() in RETRO_IDS:
                val = str(RETRO_IDS[act[6:].lower()])
                break
        out[f"input_player1_btn_{PSP_SLOT[inp]}"] = val
    out["input_player1_analog_dpad_mode"] = "0" if m.stick in ("analog", "off") else "1"
    return out


def rmp_text(m: Mapping) -> str:
    return "".join(f'{k} = "{v}"\n' for k, v in rmp_keys(m).items())


def _rom_stem(rec, cg=None) -> str:
    rom = (getattr(cg, "rom", "") or rec.rom or "") if cg is not None else (rec.rom or "")
    return Path(rom.replace("\\", "/")).stem


def rmp_paths(card_root: Path, rec, cg=None) -> list[Path]:
    """Per-game remap files for a retro game: CONFIG/<core name>/<ROM name>.rmp in each remap folder."""
    from . import runtimes, systems
    if engine_for_system(rec.system) != "retro":
        return []
    core = CORE_NAMES.get(getattr(systems.get(rec.system), "core", ""), "")
    stem = _rom_stem(rec, cg)
    if not core or not stem:
        return []
    return [runtimes._ci(base, core) / f"{stem}.rmp" for base in runtimes._remap_bases(card_root)]


# ---- the card ----------------------------------------------------------------------------------------------------
def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(p: Path) -> str:
    try:
        return _sha(p.read_bytes())
    except OSError:
        return ""


def card_presets_path(card_root: Path, create: bool = False) -> Path:
    from .runtimes import _ci
    p = Path(card_root)
    for part in CARD_PRESETS_REL[:-1]:
        p = _ci(p, part, create)
    return _ci(p, CARD_PRESETS_REL[-1])


def card_presets_text(lib) -> str:
    """presets.cfg for the card: the built-ins then the user's presets."""
    return serialize_presets(all_presets(lib), "# PSPURP controls presets, format 1 (docs/CONTROLS.md); written "
                                               "by the PSPURP app: built-in presets + user presets")


def _card_newer(p: Path, rec, card: dict) -> bool:
    """The card file was changed on the PSP after the library's assignment (not the file the app wrote)."""
    try:
        data = p.read_bytes()
        mtime = p.stat().st_mtime
    except OSError as e:
        return not there.missing(e)      # it can't be read now: it may hold his changes, so it stays
    if _sha(data) == card.get("sha"):
        return False
    upd = _ts((getattr(rec, "controls", None) or {}).get("updated", ""))
    return upd is None or mtime - upd > TIME_TOLERANCE_S


def _live_games(lib, card_root: Path) -> list:
    """(record, CardGame) for library games with a live copy on the card."""
    from . import sync
    out = []
    try:
        cards = sync.scan_card(card_root)
    except OSError:
        return []
    seen = set()
    for cg in cards:
        if cg.removed or cg.game_id in seen or cg.game_id not in lib:
            continue
        seen.add(cg.game_id)
        out.append((lib.get(cg.game_id), cg))
    return out


@dataclass
class CardResult:
    written: list[str] = field(default_factory=list)     # card paths (relative to the card root)
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)        # changed on the PSP: left for two-way sync
    imported: list[str] = field(default_factory=list)    # titles / preset ids taken into the library


def _rel(card_root: Path, p: Path) -> str:
    try:
        return p.relative_to(card_root).as_posix()
    except ValueError:
        return str(p)


def _write_if_changed(p: Path, text: str) -> bool:
    data = text.encode("utf-8")
    try:
        if there.read_bytes(p) == data:
            return False
    except OSError:
        return False                     # it is there and can't be read: it may hold his changes, so it stays
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".pspurp-part")
    tmp.write_bytes(data)
    tmp.replace(p)
    return True


def write_to_card(lib, card_root: Path, game_ids: Optional[Iterable[str]] = None) -> CardResult:
    """Card side of the controls: per-game controls.cfg (+ RetroArch remaps), and presets.cfg."""
    res = CardResult()
    if lib is None:
        return res
    card_root = Path(card_root)
    want = set(game_ids) if game_ids is not None else None
    live = _live_games(lib, card_root)
    try:
        read_seen(lib, card_root)
    except OSError:
        pass
    touched = False
    for rec, cg in live:
        if want is not None and rec.id not in want:
            continue
        card = dict(getattr(rec, "controls_card", None) or {})
        before = dict(card)
        p = cg.path / CONTROLS_FILE
        existing = next((c for c in cg.path.iterdir() if c.name.lower() == CONTROLS_FILE), None) \
            if cg.path.is_dir() else None
        if existing is not None:
            p = existing
        m = resolve(lib, rec)
        if existing is not None and _card_newer(existing, rec, card):
            res.kept.append(_rel(card_root, existing))      # changed on the PSP: two-way sync brings it in
        elif m is not None:
            text = serialize_controls(m)
            if _write_if_changed(p, text):
                res.written.append(_rel(card_root, p))
            card["sha"] = _sha(text.encode("utf-8"))
        elif existing is not None and card.get("sha") and _file_sha(existing) == card["sha"]:
            existing.unlink()
            res.removed.append(_rel(card_root, existing))
            card.pop("sha", None)
        # stage 3 (HOME-menu editor): the game's Auto mapping and its remap file list
        _write_menu_files(card_root, lib, rec, cg, res)
        # RetroArch per-game remap
        rmps = rmp_paths(card_root, rec, cg)
        if rmps:
            text = rmp_text(m) if m is not None else None
            old = dict(card.get("rmp") or {})
            new = {}
            for rp in rmps:
                key = _rel(card_root, rp)
                if text is not None:
                    if rp.is_file() and _file_sha(rp) not in (old.get(key), _sha(text.encode())):
                        res.kept.append(key)       # a remap made or changed in RetroArch: never overwritten
                        continue
                    if _write_if_changed(rp, text):
                        res.written.append(key)
                    new[key] = _sha(text.encode())
                elif key in old and rp.is_file() and _file_sha(rp) == old[key]:
                    rp.unlink()
                    res.removed.append(key)
            card["rmp"] = new
            if not new:
                card.pop("rmp")
        if card != before:
            rec.controls_card = card
            touched = True
    if touched:
        lib.save()
    # EasyRPG's global buttons (config.ini) follow the library's EasyRPG default preset; buttons set there that the
    # app didn't write come in first (one-way sync has no import step)
    pid = take_in_easyrpg_buttons(lib, card_root)
    if pid:
        res.imported.append(pid)
    res.written += [_rel(card_root, p) for p in write_easyrpg_default(lib, card_root)]
    if live or user_presets(lib):
        p = card_presets_path(card_root, create=True)
        text = card_presets_text(lib)
        if _write_if_changed(p, text):
            res.written.append(_rel(card_root, p))
        _save_card_state(lib, text)
        for eng in ENGINES:
            ap = p.parent / f"actions-{eng}.txt"
            if _write_if_changed(ap, actions_file_text(eng)):
                res.written.append(_rel(card_root, ap))
    return res


# ---- stage 3: files the HOME-menu editor reads -------------------------------------------------------------------
AUTO_FILE = "controls-auto.cfg"      # the game's detected mapping ("Reset to Auto")
RMP_LIST_FILE = "controls-rmp.txt"   # RetroArch games: card paths of the .rmp files the menu rewrites
USED_FILE = "controls-used.txt"      # actions detection says the game reads: listed first in the PSP pickers
BASE_FILE = "controls-base.cfg"      # Godot, GameMaker: what a button controls.cfg leaves empty does (own_map)
MENU_FILES = (AUTO_FILE, RMP_LIST_FILE, USED_FILE, "controls-game.txt", BASE_FILE)
USED_MAX = 24                        # the PSP editor keeps 24 entries of at most 24 characters
_ASCII = str.maketrans({"↑": " Up", "↓": " Down", "←": " Left", "→": " Right", "—": "-", "·": "/", "…": "..."})


def card_label(text: str) -> str:
    """The menu's font is ASCII."""
    return " ".join(text.translate(_ASCII).encode("ascii", "replace").decode().replace("?", "").split())


def actions_file_text(engine: str) -> str:
    """PSP/PSPURP/controls/actions-<engine>.txt: one "<action>\t<label>" line per action the editor offers."""
    lines = [f"# PSPURP controls actions for {engine}, format 1 (docs/CONTROLS.md); written by the PSPURP app"]
    lines += [f"{a}\t{card_label(action_label(a))}" for a in actions_for(engine)]
    return "\n".join(lines) + "\n"


def _write_menu_files(card_root: Path, lib, rec, cg, res: CardResult) -> None:
    if not cg.path.is_dir():
        return
    want = {}
    auto = auto_mapping(lib, rec)
    if auto is not None:
        want[AUTO_FILE] = serialize_controls(auto)
    used = [a for a in used_actions(rec) if len(a) <= 24 and a.isascii()][:USED_MAX]
    if used:
        want[USED_FILE] = "# PSPURP: actions the game reads (detected by the app)\n" + "".join(a + "\n" for a in used)
    rows = game_controls(lib, rec, resolve(lib, rec))
    if rows:
        want[GAME_FILE] = game_file_text(rows)
    base = base_file_text(lib, rec)
    if base:
        want[BASE_FILE] = base
    rmps = rmp_paths(card_root, rec, cg)
    if rmps:
        want[RMP_LIST_FILE] = "".join(_rel(card_root, rp) + "\n" for rp in rmps)
    have = {c.name.lower(): c for c in cg.path.iterdir() if c.name.lower() in MENU_FILES}
    for name in MENU_FILES:
        p = have.get(name, cg.path / name)
        if name in want:
            if _write_if_changed(p, want[name]):
                res.written.append(_rel(card_root, p))
        elif name in have:
            p.unlink()
            res.removed.append(_rel(card_root, p))


def _not_read(card_root: Path, f: Path) -> bool:
    """A shadow card has no bytes of the file, or older ones than the card (core/unread.py): nothing to take in."""
    from .shadow import placeholder_info
    return placeholder_info(f) is not None or bool(unread.why_held(card_root, saves=[f]))


def import_from_card(lib, card_root: Path) -> CardResult:
    """Two-way: user presets on the card the app doesn't have, and per-game controls.cfg newer than the library's
    assignment, come into the library."""
    res = CardResult()
    card_root = Path(card_root)
    res.imported += import_card_presets(lib, card_root)
    pid = take_in_easyrpg_buttons(lib, card_root)
    if pid:
        res.imported.append(pid)
    read_seen(lib, card_root)
    touched = False
    for rec, cg in _live_games(lib, card_root):
        engine = engine_for_system(rec.system)
        if not engine or not cg.path.is_dir():
            continue
        try:
            f = next((c for c in cg.path.iterdir() if c.name.lower() == CONTROLS_FILE), None)
            card = dict(getattr(rec, "controls_card", None) or {})
            if f is None or _not_read(card_root, f) or not _card_newer(f, rec, card):
                continue
            data = f.read_bytes()
            m = parse_controls(data.decode("utf-8", errors="replace"))
        except OSError:                  # this game's stay as they are; the others still come in
            continue
        if m.engine and m.engine != engine:
            continue
        a = assignment_from_mapping(lib, m, engine)
        a["updated"] = datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds")
        rec.controls = a
        card["sha"] = _sha(data)
        rec.controls_card = card
        res.imported.append(rec.title)
        touched = True
    if touched:
        lib.save()
    return res


# ==== stage 2: the editor's vocabulary, preset management, detection data, PSP-side round trip ================
# What each engine's actions are (docs/CONTROLS.md "Action vocabulary"); the editor offers these per button.
_LETTERS = [chr(c) for c in range(ord("a"), ord("z") + 1)]
_DIGITS = [str(d) for d in range(10)]
_FKEYS = [f"f{n}" for n in range(1, 13)]
LOVE_KEYS = (["up", "down", "left", "right", "space", "return", "escape", "backspace", "tab", "lshift", "rshift",
              "lctrl", "rctrl", "lalt", "ralt", "delete", "insert", "home", "end", "pageup", "pagedown",
              "kpenter", ",", ".", "/", "-", "=", "[", "]", ";", "'", "`", "\\"]
             + _LETTERS + _DIGITS + _FKEYS)
LOVE_PAD = ("a", "b", "x", "y", "back", "start", "leftshoulder", "rightshoulder", "dpup", "dpdown", "dpleft",
            "dpright", "leftstick", "rightstick")
LOVE_AXES = ("leftx-", "leftx+", "lefty-", "lefty+", "rightx-", "rightx+", "righty-", "righty+", "triggerleft",
             "triggerright")
AGS_KEYS = ["space", "return", "escape", "tab", "backspace", "up", "down", "left", "right"] + _FKEYS + _LETTERS + _DIGITS
TIC_KEY_NAMES = ("minus", "equals", "leftbracket", "rightbracket", "backslash", "semicolon", "apostrophe", "grave",
                 "comma", "period", "slash", "space", "tab", "return", "backspace", "delete", "insert", "pageup",
                 "pagedown", "home", "end", "up", "down", "left", "right", "capslock", "ctrl", "shift", "alt",
                 "escape") + tuple(_FKEYS)     # TIC-80 key codes 37… (tic80-psp tic_key_by_name)
TIC_KEYS = ["z", "x", "a", "s", "return", "space", "up", "down", "left", "right", "tab", "backspace", "escape",
            "shift", "ctrl", "alt"] + [k for k in _LETTERS if k not in ("z", "x", "a", "s")] + _DIGITS
_RPG_NAMES = {"fast_forward_b": "Fast forward (faster)", "toggle_fps": "Show FPS", "take_screenshot": "Screenshot",
              "reset": "Back to the title screen"}
RPG_BUTTONS = ("up", "down", "left", "right", "decision", "cancel", "shift", "n0", "n1", "n2", "n3", "n4", "n5", "n6",
               "n7", "n8", "n9", "plus", "minus", "multiply", "divide", "period", "settings_menu", "fast_forward_a",
               "fast_forward_b", "toggle_fps", "take_screenshot", "page_up", "page_down", "reset")

_NICE_KEY = {"return": "Enter", "escape": "Esc", "space": "Space", "lshift": "L-Shift", "rshift": "R-Shift",
             "lctrl": "L-Ctrl", "rctrl": "R-Ctrl", "lalt": "L-Alt", "ralt": "R-Alt", "backspace": "Bksp",
             "up": "↑", "down": "↓", "left": "←", "right": "→", "tab": "Tab", "kpenter": "KP Enter",
             "pageup": "PgUp", "pagedown": "PgDn"}
_NICE_PAD = {"a": "A", "b": "B", "x": "X", "y": "Y", "back": "Back", "start": "Start", "leftshoulder": "LB",
             "rightshoulder": "RB", "dpup": "D↑", "dpdown": "D↓", "dpleft": "D←", "dpright": "D→",
             "leftstick": "LS", "rightstick": "RS"}


def actions_for(engine: str) -> list[str]:
    """Every action the editor offers for an engine's buttons ("none" is the empty choice, not listed)."""
    if engine == "love":
        return ([f"key:{k}" for k in LOVE_KEYS] + [f"pad:{b}" for b in LOVE_PAD] + ["mouse:1", "mouse:2", "mouse:3",
                "wheel:up", "wheel:down"] + [f"axis:{a}" for a in LOVE_AXES] + ["sys:screen", "sys:mouse"]
                + [f"pad2:{b}" for b in LOVE_PAD] + [f"axis2:{a}" for a in LOVE_AXES])
    if engine == "pico8":
        return [f"p8:{b}" for b in ("left", "right", "up", "down", "o", "x", "pause")] + ["sys:stretch"]
    if engine == "tic80":
        return ([f"tic:{b}" for b in ("up", "down", "left", "right", "a", "b", "x", "y")] + [f"key:{k}" for k in TIC_KEYS]
                + ["mouse:1", "mouse:2", "mouse:3"])
    if engine == "ags":
        return ([f"click:{b}" for b in ("left", "right", "middle")] + [f"key:{k}" for k in AGS_KEYS]
                + [f"cursor:{c}" for c in ("up", "down", "left", "right", "prev", "next")])
    if engine == "easyrpg":
        return [f"rpg:{b}" for b in RPG_BUTTONS]
    if engine == "bitsy":
        return [f"bitsy:{b}" for b in ("up", "down", "left", "right", "a", "start")]
    if engine == "retro":
        return [f"retro:{b}" for b in RETRO_IDS]
    if engine == "godot":     # gdrt ctlmap.h: LÖVE key names, SDL pad names, mouse 1-3; act:<action> is per game
        return [f"key:{k}" for k in LOVE_KEYS] + [f"pad:{b}" for b in LOVE_PAD] + ["mouse:1", "mouse:2", "mouse:3"]
    if engine == "gamemaker":   # gm_controls_cfg.c in gamemaker-psp
        return ([f"key:{k}" for k in gamemaker_controls.KEY_CODES] + ["mouse:1", "mouse:2", "mouse:3", "wheel:up", "wheel:down"]
                + [f"pad:{b}" for b in LOVE_PAD]
                + [f"axis:{a}" for a in ("triggerleft", "triggerright", "leftx-", "leftx+", "lefty-", "lefty+")] + ["sys:mouse"])
    return []


# ---- Godot: the game's InputMap actions (act:<action>) --------------------------------------------------------------
ACT_ARG_MAX = 39          # pspurp_action.arg[40]: the PSP cuts a longer (encoded) argument
VALUE_MAX = 95            # PCTL_ACT_LEN 96: one button's whole value on the PSP
_ACT_QUOTE = set(" \t,%#;\"'=~")


def act_action(name: str) -> str:
    """"act:<name>" with the characters controls.cfg can't hold raw percent-encoded ("move left" → "act:move%20left");
    "" when the name is empty or too long for the PSP (> ACT_ARG_MAX bytes encoded)."""
    enc = "".join(f"%{b:02X}" if (chr(b) in _ACT_QUOTE or b < 0x21 or b > 0x7E) else chr(b)
                  for b in str(name).encode("utf-8"))
    return f"act:{enc}" if enc and len(enc) <= ACT_ARG_MAX else ""


def act_name(action: str) -> str:
    """The action name of an "act:<encoded>" entry ("" for other kinds)."""
    from urllib.parse import unquote
    kind, _, arg = action.lstrip("~").partition(":")
    return unquote(arg, errors="replace") if kind.lower() == "act" else ""


def value_fits(value: str) -> bool:
    """A button's value the PSP reads whole (≤ VALUE_MAX bytes)."""
    return len((value or "").encode("utf-8")) <= VALUE_MAX


def _godot_info(lib, rec) -> dict:
    if lib is None or rec is None or engine_for_system(getattr(rec, "system", "")) != "godot":
        return {}
    from . import godot_convert
    c = godot_convert.read_info(lib.game_dir(rec.id)).get("controls")
    return c if isinstance(c, dict) else {}


def godot_actions(lib, rec) -> list[str]:
    """The game's InputMap actions as act: entries (InputMap order; names too long for the PSP left out)."""
    out = []
    for n in _godot_info(lib, rec).get("actions") or []:
        a = act_action(n) if isinstance(n, str) else ""
        if a and a not in out:
            out.append(a)
    return out


def godot_default(lib, rec) -> dict:
    """{input: value}: what each button does when controls.cfg leaves it empty (the importer's psp_map)."""
    out = {}
    pm = _godot_info(lib, rec).get("psp_map") or {}
    for btn, names in (pm.items() if isinstance(pm, dict) else []):
        inp = str(btn).upper()
        if inp not in _INPUT_SET or not isinstance(names, list):
            continue
        acts: list[str] = []
        for n in names:
            a = act_action(n) if isinstance(n, str) else ""
            if a and a not in acts and len(acts) < 6 and value_fits(" ".join(acts + [a])):
                acts.append(a)
        if acts:
            out[inp] = " ".join(acts)
    return out


def own_map(lib, rec) -> tuple[dict, str]:
    """({input: value}, stick mode or ""): what the game does where controls.cfg leaves it empty. Godot: the importer's
    psp_map; GameMaker: the player's own keys, changed by the game's controls.txt; other engines: nothing."""
    engine = engine_for_system(getattr(rec, "system", "")) if lib is not None and rec is not None else ""
    if engine == "gamemaker":
        return gamemaker_controls.own_map(lib.game_dir(rec.id))
    return (godot_default(lib, rec), "") if engine == "godot" else ({}, "")


def base_file_text(lib, rec) -> str:
    """games/<id>/controls-base.cfg for the PSP editors: the game's own map (own_map) in controls.cfg format, so
    they show and count what a button controls.cfg leaves empty does ("" when the game has none)."""
    d, _stick = own_map(lib, rec)
    if not d:
        return ""
    m = Mapping(engine=engine_for_system(rec.system), name="Game's own map")
    for k, v in d.items():
        m.set(k, v)
    return serialize_controls(m).replace("format 1 (written by the PSPURP app)",
                                         "format 1: the game's own map (written by the PSPURP app, read-only)", 1)


def shown_mapping(lib, rec, m: Optional[Mapping]) -> Optional[Mapping]:
    """What the PSP does with ``m`` for this game: Godot and GameMaker buttons the mapping leaves empty show the game's
    own map (own_map); other engines: ``m`` itself."""
    if m is None or rec is None:
        return m
    d, stick = own_map(lib, rec)
    if not d:
        return m
    out = _copy(m)
    out.stick = out.stick or stick
    for inp, v in d.items():
        if not out.inputs.get(inp):
            out.inputs[inp] = v
    if engine_for_system(rec.system) == "gamemaker" and not any(
            k.startswith("mouse.") or "mouse:1" in value_actions(v) for k, v in out.inputs.items()):
        out.inputs.update(gamemaker_controls.PLAYER_MOUSE_LAYER)
    return out


def action_label(action: str, short: bool = False) -> str:
    """Plain words for an action: "key:space" → "Space key" (short: "Space")."""
    held = action.startswith("~")
    a = action.lstrip("~")
    kind, _, arg = a.partition(":")
    kind = kind.lower()
    if a == "none" or not a:
        return "—" if short else "Nothing"
    if kind == "key":
        nice = _NICE_KEY.get(arg, arg.upper() if len(arg) == 1 else arg.capitalize())
        text = nice if short else f"{nice} key"
    elif kind == "pad":
        text = ("Pad " if short else "Gamepad ") + _NICE_PAD.get(arg, arg)
    elif kind == "pad2":    # LÖVE: the second virtual gamepad (getJoysticks()[2])
        text = ("Pad2 " if short else "Gamepad 2 ") + _NICE_PAD.get(arg, arg)
    elif kind == "mouse":
        names = {"1": ("LMB", "Left click"), "2": ("RMB", "Right click"), "3": ("MMB", "Middle click")}
        text = names.get(arg, (f"M{arg}", f"Mouse {arg}"))[0 if short else 1]
    elif kind == "wheel":
        text = ("Wheel " if short else "Mouse wheel ") + arg
    elif kind == "axis":
        text = ("Axis " if short else "Gamepad axis ") + arg
    elif kind == "axis2":
        text = ("Axis2 " if short else "Gamepad 2 axis ") + arg
    elif kind == "sys":
        text = {"screen": "Screen mode", "mouse": "Virtual mouse on/off", "stretch": "Stretch screen"}.get(arg, arg)
    elif kind == "p8":
        text = {"o": "O", "x": "X", "pause": "Pause"}.get(arg, _NICE_KEY.get(arg, arg))
        text = text if short else f"PICO-8 {text}"
    elif kind == "tic":
        text = _NICE_KEY.get(arg, arg.upper())
        text = text if short else f"TIC-80 {text}"
    elif kind == "click":
        text = arg.capitalize() + (" click" if not short else "")
    elif kind == "cursor":
        text = {"prev": "Prev cursor", "next": "Next cursor"}.get(arg, "Cursor " + _NICE_KEY.get(arg, arg))
    elif kind == "rpg":
        from .engine_config import ACTIONS      # the names the RTP/button pages use: "Fast forward", not "Fast forward a"
        text = ACTIONS.get(arg.upper(), "") or _RPG_NAMES.get(arg, "") or arg.replace("_", " ").capitalize()
        if short:
            text = text.split(" (")[0].split(" / ")[0]
        if arg.startswith("n") and arg[1:].isdigit():
            text = f"Num {arg[1:]}"
    elif kind == "bitsy":
        text = {"a": "Action", "start": "Restart"}.get(arg, _NICE_KEY.get(arg, arg))
    elif kind == "retro":
        text = arg.upper() if len(arg) <= 2 else arg.capitalize()
        text = text if short else f"RetroArch {text}"
    elif kind == "gm":           # words of a GameMaker game's controls.txt
        text = {"lock": "Lock on", "lock_next": "Lock on: next", "look": "Look around"}.get(arg, arg)
    elif kind == "act":          # the game's own word for it (an InputMap action name)
        text = act_name(a) or "?"
    else:
        text = a
    return text + (" (held)" if held and not short else "")


def value_actions(value: str) -> list[str]:
    return [a for a in (value or "").split() if a != "none"]


def value_label(value: str, labels: Optional[dict] = None, short: bool = True) -> str:
    """Drawing / list text for a button's value: "Space · Pad A", plus the game's verb when known ("Jump")."""
    acts = value_actions(value)
    if not acts:
        return "—"
    words = " · ".join(action_label(a, short) for a in acts[:3]) + (" …" if len(acts) > 3 else "")
    verb = action_verb(value, labels)
    return f"{verb} ({words})" if verb else words


def action_verb(value: str, labels: Optional[dict]) -> str:
    """The game's own word for what a button does ("jump"), from detection / itch labels."""
    if not labels:
        return ""
    for a in value_actions(value):
        v = labels.get(a.lstrip("~"))
        if v:
            return v
    return ""


# reserved system shortcuts (not remappable): shown locked in the editors
def reserved_shortcuts(engine: str) -> list[tuple[str, str]]:
    out = [("L+R+Start", "Back to the PSPURP launcher" + (" (hold 1 s)" if engine == "ags" else "")),
           ("HOME", "PSPURP menu")]
    if engine == "love":
        out += [("Select+L", "Screen mode"), ("Select+R", "Virtual mouse on/off")]
    elif engine == "ags":
        out += [("Select+L", "Screen mode"), ("Select+Square", "F5 (save)"), ("Select+Triangle", "F7 (load)")]
    elif engine == "easyrpg":
        out += [("Select+R", "Quick save menu")]
    elif engine == "gamemaker":
        out += [("Select+Up", "Screen mode"), ("Select+L", "Picture and notes for a bug report"), ("Select+R", "Virtual mouse on/off")]
    return out


def has_mouse_layer(engine: str) -> bool:
    return engine in ("love", "ags", "gamemaker")


def is_builtin(preset_id: str) -> bool:
    return any(p.id == preset_id for p in builtin_presets())


def rename_user_preset(lib, preset_id: str, name: str) -> None:
    ps = _own_presets(lib)
    for p in ps:
        if p.id == preset_id:
            p.name = name.strip() or p.name
    save_user_presets(lib, ps)


def update_user_preset(lib, m: Mapping) -> None:
    """Save an edited user preset in place (same id)."""
    if not m.id.startswith(USER_PREFIX):
        raise PSPURPError("Built-in presets can't be changed. Duplicate it first.")
    ps = _own_presets(lib)
    for i, p in enumerate(ps):
        if p.id == m.id:
            ps[i] = _copy(m)
            ps[i].preset = ""
            break
    else:
        ps.append(_copy(m))
    save_user_presets(lib, ps)


def duplicate_preset(lib, preset_id: str, name: str = "", engine: str = "") -> Mapping:
    src = find_preset(preset_id, lib, engine)
    if src is None:
        raise PSPURPError("That controls preset doesn't exist.")
    m = _copy(src)
    m.id, m.name = "", (name or f"{src.name} (copy)")
    return add_user_preset(lib, m)


def delete_user_preset(lib, preset_id: str) -> list[str]:
    """Remove a user preset; games that used it keep their mapping as per-game changes on their player's default
    preset. Returns the titles of those games."""
    users = [(rec, resolve(lib, rec)) for rec in lib.games() if assignment(rec).get("preset") == preset_id]
    remove_user_preset(lib, preset_id)
    for eng in DEFAULT_ENGINES:
        st = _default_state(lib, eng)
        if st.get("preset") == preset_id:     # it was the player's default: the built-in one takes over
            st["preset"] = DEFAULT_PRESET[eng]
            _save_default_state(lib, eng, st)
    for rec, m in users:
        eng = engine_for_system(rec.system)
        new = assignment_from_mapping(lib, Mapping(engine=eng, stick=m.stick, mouse=m.mouse,
                                                   inputs=dict(m.inputs)), eng)
        rec.controls = dict(new, updated=_now_iso())
    if users:
        lib.save()
    return [rec.title for rec, _ in users]


def games_with_controls(lib, engine: str = "") -> list:
    """Records with a per-game controls assignment (the editor's "Per-game" list)."""
    out = []
    for rec in lib.games():
        e = engine_for_system(rec.system)
        if assignment(rec) and e and (not engine or e == engine):
            out.append(rec)
    return sorted(out, key=lambda r: r.title.lower())


def games_for_engine(lib, engine: str) -> list:
    return sorted((r for r in lib.games() if engine_for_system(r.system) == engine), key=lambda r: r.title.lower())


def set_mapping(lib, game_id: str, m: Mapping, base_id: str = "") -> None:
    """Store a full mapping for a game as its preset (``base_id`` or m.preset) + the differences."""
    rec = lib.get(game_id)
    eng = engine_for_system(rec.system)
    probe = _copy(m)
    probe.preset = base_id or m.preset
    a = assignment_from_mapping(lib, probe, eng)
    set_assignment(lib, game_id, a["preset"], a["overrides"])


# ---- detection results (core/controls_detect.py fills GameRecord.controls_auto) ------------------------------
AUTO_ID = "auto"     # pseudo preset id in the editor: the game's detected mapping


def auto_info(rec) -> dict:
    return getattr(rec, "controls_auto", None) or {}


def labels_for(rec) -> dict:
    return dict(auto_info(rec).get("labels") or {})


def auto_mapping(lib, rec) -> Optional[Mapping]:
    """The game's detected "Auto" mapping (its base preset + detected inputs), None when nothing was detected."""
    info = auto_info(rec)
    eng = engine_for_system(rec.system)
    if not (info.get("inputs") or info.get("stick")) or not eng:
        return None
    base = find_preset(info.get("base") or DEFAULT_PRESET[eng], lib, eng) or find_preset(DEFAULT_PRESET[eng], lib, eng)
    m = _copy(base)
    m.id, m.preset, m.engine, m.name = "", base.id, eng, "Auto (detected)"
    for k, v in (info.get("inputs") or {}).items():
        m.set(k, v)
    for k in ("stick", "mouse"):
        if info.get(k):
            setattr(m, k, info[k])
    return m


def use_auto(lib, game_id: str) -> bool:
    """Assign the detected mapping to a game. False when nothing was detected."""
    rec = lib.get(game_id)
    m = auto_mapping(lib, rec)
    if m is None:
        return False
    a = assignment_from_mapping(lib, m, m.engine)
    set_assignment(lib, game_id, a["preset"], a["overrides"])
    rec = lib.get(game_id)
    rec.controls["auto"] = True
    lib.save()
    return True


def unused_inputs(m: Mapping, rec) -> set[str]:
    """Inputs whose actions the game never uses (detection's "used" list), for dimming in the editor."""
    used = auto_info(rec).get("used")
    if not used:
        return set()
    used = set(used) | set(seen_actions(rec))        # what the player saw the game poll counts too
    out = set()
    for inp in INPUTS:
        acts = [a.lstrip("~") for a in value_actions(m.inputs.get(inp, ""))]
        if acts and not any(a in used for a in acts):
            out.add(inp)
        elif not acts:
            out.add(inp)
    return out


def seen_action(entry: str) -> str:
    """A controls-seen.txt line as an action: a bare name is a key (LÖVE: "j" → "key:j"); TIC-80 writes whole
    actions ("tic:a", "key:w", "mouse:1")."""
    return entry if ":" in entry else f"key:{entry}"


def seen_actions(rec) -> list[str]:
    """Everything the player saw the game poll on the PSP (controls-seen.txt), as actions."""
    out = []
    for k in auto_info(rec).get("seen") or []:
        a = seen_action(k)
        if a not in out:
            out.append(a)
    return out


def seen_unmapped(m: Optional[Mapping], rec) -> list[str]:
    """Inputs the game polled on the PSP that no button sends (controls-seen.txt), as actions."""
    sent = set()
    if m is not None:
        for v in m.inputs.values():
            sent.update(a.lstrip("~") for a in value_actions(v))
    return [a for a in seen_actions(rec) if a not in sent]


def used_actions(rec) -> list[str]:
    """The actions detection says the game reads (GameRecord.controls_auto["used"]), [] when unknown."""
    return [a for a in auto_info(rec).get("used") or [] if a]


SEEN_FILE = "controls-seen.txt"


def parse_seen(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        k = line.strip().lower()
        if k and not k.startswith("#") and k not in out and len(k) <= 24:
            out.append(k)
    return out


def read_seen(lib, card_root: Path) -> list[str]:
    """controls-seen.txt of every live game (written by the LÖVE and TIC-80 players) into GameRecord.controls_auto["seen"].
    Returns the titles of games with new keys."""
    out, touched = [], False
    for rec, cg in _live_games(lib, Path(card_root)):
        if not cg.path.is_dir():
            continue
        try:
            f = next((c for c in cg.path.iterdir() if c.name.lower() == SEEN_FILE), None)
            if f is None or _not_read(Path(card_root), f):
                continue
            keys = parse_seen(f.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        info = dict(auto_info(rec))
        have = list(info.get("seen") or [])
        new = [k for k in keys if k not in have]
        if new:
            info["seen"] = have + new
            rec.controls_auto = info
            out.append(rec.title)
            touched = True
    if touched:
        lib.save()
    return out


# ---- user presets edited on the PSP: what the app last wrote, so a changed card file can be told apart ----------
def _card_state_file(lib) -> Path:
    return Path(lib.root) / "controls" / "card-presets.json"


def _card_state(lib) -> dict:
    import json
    try:
        return json.loads(_card_state_file(lib).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_card_state(lib, text: str) -> None:
    import json
    st = {"sha": _sha(text.encode("utf-8")), "user_ids": [p.id for p in user_presets(lib)]}
    _write_text(_card_state_file(lib), json.dumps(st))


def import_card_presets(lib, card_root: Path) -> list[str]:
    """User presets from the card's presets.cfg: new ones, and ones changed (or deleted) on the PSP since the app
    last wrote that file, unless the library's own copy changed later. Returns the preset ids taken in/removed."""
    pp = card_presets_path(Path(card_root))
    if not pp.is_file():
        return []
    try:
        data = pp.read_bytes()
        card_mtime = pp.stat().st_mtime
    except OSError:
        return []
    if _not_read(Path(card_root), pp):
        return []
    if b"\0" in data or len(data) > CARD_PRESETS_MAX_BYTES:
        return []   # damaged on the card (not text): never let it win; the sync rewrites it from the library
    st = _card_state(lib)
    changed_on_psp = bool(st) and _sha(data) != st.get("sha")
    try:
        lib_mtime = user_presets_file(lib).stat().st_mtime
    except OSError:
        lib_mtime = 0.0
    card_wins = changed_on_psp and card_mtime - lib_mtime > -TIME_TOLERANCE_S
    card = [p for p in parse_presets(data.decode("utf-8", errors="replace"))
            if p.id.startswith(USER_PREFIX) and p.engine in ENGINES]
    mine = _own_presets(lib)
    ids = {p.id: i for i, p in enumerate(mine)}
    taken = []
    for p in card:
        if p.id not in ids and not is_builtin(p.id):
            mine.append(p)
            taken.append(p.id)
        elif p.id in ids and card_wins and mine[ids[p.id]] != p:
            mine[ids[p.id]] = p
            taken.append(p.id)
    if card_wins:
        on_card = {p.id for p in card}
        gone = [i for i in st.get("user_ids") or [] if i not in on_card and i in ids]
        mine = [p for p in mine if p.id not in gone]
        taken += gone
    if taken:
        save_user_presets(lib, mine)
    return taken


# ---- public presets (controls stage 5: Community, pspurp-community src/presets.ts) ----------------------------
PUBLIC_ACTION = re.compile(r"^(none|~?[a-z][a-z0-9]{0,11}:[a-z0-9_+\-]{1,24})$")   # the server's whitelist
PUBLIC_MAX_ACTIONS = 8
PUBLIC_MAX_BYTES = 4096
LOCAL_GAME_TIP = ("Public presets are matched by the game's itch.io page, so only games downloaded from (or linked "
                  "to) itch.io can share or use them. Games added by hand stay private to this PC.")


def norm_itch_url(url: str) -> str:
    """https://<x>.itch.io/<path> in lower case, no query / fragment / trailing slash ("" when not an itch page)."""
    m = re.match(r"^https?://([a-z0-9.-]*itch\.io)(/[^?#]*)?", (url or "").strip(), re.IGNORECASE)
    if not m or not (m.group(1).lower() == "itch.io" or m.group(1).lower().endswith(".itch.io")):
        return ""
    return f"https://{m.group(1).lower()}{(m.group(2) or '').rstrip('/').lower()}"


def itch_key(rec) -> tuple[int, str]:
    """(itch game id, normalised itch page) of a library record; (0, "") for a local game."""
    gid = int(getattr(rec, "itch_game_id", 0) or 0)
    return (gid if gid > 0 else 0), norm_itch_url(getattr(rec, "itch_url", "") or "")


def can_share_public(rec) -> bool:
    """Only itch.io games (an id or page, like shared lists) with a controls engine have public presets."""
    return bool(engine_for_system(getattr(rec, "system", "")) and any(itch_key(rec)))


def _clean_value(value: str) -> str:
    acts = [a for a in (value or "").split() if PUBLIC_ACTION.match(a)][:PUBLIC_MAX_ACTIONS]
    return " ".join(acts) or "none"


def to_public(m: Mapping) -> dict:
    """The part of a mapping that is shared: stick, mouse and the button actions (nothing else)."""
    inputs = {k: _clean_value(v) for k, v in m.ordered_inputs()}
    return {"stick": m.stick if m.stick in STICK_MODES else "", "mouse": m.mouse if m.mouse in MOUSE_MODES else "",
            "inputs": inputs}


def from_public(engine: str, d: dict, name: str = "") -> Mapping:
    """A shared preset's controls as a mapping on the engine's default preset (unknown keys / actions dropped)."""
    m = Mapping(engine=engine, name=name, preset=DEFAULT_PRESET.get(engine, ""))
    d = d if isinstance(d, dict) else {}
    if d.get("stick") in STICK_MODES:
        m.stick = d["stick"]
    if d.get("mouse") in MOUSE_MODES:
        m.mouse = d["mouse"]
    for k, v in (d.get("inputs") or {}).items():
        key = _norm_key(str(k))
        base = key[6:] if key.startswith("mouse.") else key
        if base in _INPUT_SET and isinstance(v, str):
            m.inputs[key] = _clean_value(v)
    return m


def use_public(lib, game_id: str, engine: str, controls: dict) -> None:
    """Copy a public preset into the game's per-game controls (default preset + changes)."""
    rec = lib.get(game_id)
    if engine_for_system(rec.system) != engine:
        raise PSPURPError("That preset is for a different player.")
    base = find_preset(DEFAULT_PRESET[engine], lib, engine)
    m = _copy(base)
    m.id, m.preset = "", base.id
    pub = from_public(engine, controls)
    m.stick, m.mouse = pub.stick or m.stick, pub.mouse or m.mouse
    main = {k: v for k, v in pub.inputs.items() if not k.startswith("mouse.")}
    mouse = {k: v for k, v in pub.inputs.items() if k.startswith("mouse.")}
    if main:   # a shared preset lists every button: one it leaves out is unbound
        m.inputs = {k: v for k, v in m.inputs.items() if k.startswith("mouse.")}
        m.inputs.update({inp: main.get(inp, "none") for inp in INPUTS})
    if mouse:  # its virtual-mouse layer replaces the default one
        m.inputs = {k: v for k, v in m.inputs.items() if not k.startswith("mouse.")}
        m.inputs.update(mouse)
    set_mapping(lib, game_id, m, base.id)


# ---- the game's controls, action by action (editor "Game controls" view, PSP Select view) ---------------------
# One row per thing the game expects: itch "Controls:" labels grouped by verb ("Arrow keys — move"), what detection
# says the game reads, and what the player saw it poll while playing; each with the PSP buttons sending it now.
GAME_FILE = "controls-game.txt"      # card: games/<id>/controls-game.txt, read by the PSP editors' game view
GAME_ROWS_MAX = 24
SRC_ITCH, SRC_DETECTED, SRC_SEEN = "itch", "detected", "seen"
SRC_TEXT = {SRC_ITCH: "itch page", SRC_DETECTED: "detected", SRC_SEEN: "seen in play"}
_DIRS = ("up", "down", "left", "right")
_WASD = {"w": "up", "s": "down", "a": "left", "d": "right"}


def _dir_of(action: str, row_actions: Iterable[str] = ()) -> str:
    """"up"/"down"/"left"/"right" for a directional action ("key:up", "tic:left", "key:w" in a WASD row), else ""."""
    kind, _, arg = action.lstrip("~").partition(":")
    if arg in _DIRS and kind != "wheel":
        return arg
    if arg.startswith("dp") and arg[2:] in _DIRS:
        return arg[2:]
    if kind == "key" and arg in _WASD and all(f"key:{k}" in row_actions for k in _WASD):
        return _WASD[arg]
    return ""


@dataclass
class GameControl:
    actions: list                       # alternatives / the 4 directions, directions first (up, down, left, right)
    name: str = ""                      # "Arrow keys", "Z / Space", "Left click"
    verb: str = ""                      # the game's word ("jump"), from the itch page / the code
    sources: list = field(default_factory=list)      # SRC_* in order
    buttons: list = field(default_factory=list)      # inputs sending it ("CROSS", "mouse.CROSS")
    need: int = 1                       # slots: 4 directions (+1 other), else 1
    have: int = 0                       # slots some button sends

    @property
    def status(self) -> str:
        return "ok" if self.have >= self.need else ("partial" if self.have else "none")

    @property
    def directional(self) -> bool:
        return all(any(_dir_of(a, self.actions) == d for a in self.actions) for d in _DIRS)


def _dir_name(prefix: str, wasd: bool = False) -> str:
    if wasd:
        return "WASD"
    return {"key": "Arrow keys", "pad": "Pad d-pad", "cursor": "Cursor keys"}.get(prefix, "D-pad")


def _group_name(actions: list[str]) -> str:
    """"Arrow keys", "WASD", "Z / Space", "Arrow keys / WASD"."""
    parts, done = [], set()
    for a in actions:
        if a in done:
            continue
        d = _dir_of(a, actions)
        kind = a.partition(":")[0]
        if d:
            arg = a.partition(":")[2]
            wasd = kind == "key" and arg in _WASD and arg not in _DIRS
            mates = [x for x in actions if x.partition(":")[0] == kind and _dir_of(x, actions)
                     and ((x.partition(":")[2] in _WASD) == wasd or kind != "key")]
            if len({_dir_of(x, actions) for x in mates}) == 4:
                parts.append(_dir_name(kind, wasd))
                done.update(mates)
                continue
        parts.append(action_label(a, short=len(actions) > 1))
        done.add(a)
    return " / ".join(parts)


def _sent_by(m: Optional[Mapping]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if m is None:
        return out
    for k, v in m.ordered_inputs():
        for a in value_actions(v):
            out.setdefault(a.lstrip("~"), []).append(k)
    return out


def _slots(row: GameControl, sent: dict) -> tuple[int, int]:
    need, have = set(), set()
    for a in row.actions:
        slot = _dir_of(a, row.actions) or "other"
        need.add(slot)
        if a in sent:
            have.add(slot)
    return len(need), len(have)


def game_controls(lib, rec, m: Optional[Mapping] = None) -> list[GameControl]:
    """The game's controls as rows (see GameControl), ``m`` = the mapping being edited (default: the game's own,
    else the player's default preset). Rows nothing knows about are left out ([] for a game never scanned)."""
    eng = engine_for_system(getattr(rec, "system", ""))
    if not eng:
        return []
    if m is None:
        m = resolve(lib, rec)
        if m is None:
            m = find_preset(DEFAULT_PRESET[eng], lib, eng)
        m = shown_mapping(lib, rec, m)
    info = auto_info(rec)
    page = dict(info.get("page_labels") or {})
    labels = {**{k: v for k, v in (info.get("labels") or {}).items()}, **page}
    used = [a.lstrip("~") for a in used_actions(rec)]
    seen = seen_actions(rec)
    known = set(used) | set(seen)
    # an itch label names a key; TIC-80 / PICO-8 / Bitsy / EasyRPG games read it through their own buttons: keep
    # the key form only when the game is known to read it
    keymap = {}
    if eng in ("tic80", "pico8", "bitsy", "easyrpg"):
        from . import controls_detect
        keymap = controls_detect._ENGINE_KEYMAP.get(eng, {})
    for a in list(page):
        k = a.partition(":")[2]
        if a.startswith("key:") and k in keymap and keymap[k] in page and a not in known:
            page.pop(a)
            labels.pop(a, None)
    valid = set(actions_for(eng))
    rows: list[GameControl] = []
    by_verb: dict[str, GameControl] = {}
    placed: set[str] = set()

    def src_of(a: str) -> list[str]:
        return ([SRC_ITCH] if a in page else []) + ([SRC_DETECTED] if a in used or (a in labels and a not in page)
                                                     else []) + ([SRC_SEEN] if a in seen else [])

    for a, verb in page.items():                 # itch labels, grouped by the game's word
        if a in placed:
            continue
        row = by_verb.get(verb)
        if row is None:
            row = by_verb[verb] = GameControl(actions=[], verb=verb)
            rows.append(row)
        row.actions.append(a)
        placed.add(a)
    rest = [a for a in used + seen if a not in placed and (a in valid or ":" in a) and not a.startswith("sys:")]
    seen_once: list[str] = []
    for a in rest:
        if a not in seen_once:
            seen_once.append(a)
    # unlabeled directions of one kind become one row ("Arrow keys", "D-pad")
    by_kind: dict[str, list[str]] = {}
    for a in seen_once:
        if _dir_of(a):
            by_kind.setdefault(a.partition(":")[0], []).append(a)
    for a in seen_once:
        if a in placed:
            continue
        kind = a.partition(":")[0]
        grp = by_kind.get(kind, [])
        if _dir_of(a) and len({_dir_of(x) for x in grp}) == 4:
            row = GameControl(actions=list(grp))
            placed.update(grp)
        else:
            row = GameControl(actions=[a], verb=labels.get(a, ""))
            placed.add(a)
        rows.append(row)
    sent = _sent_by(m)
    for row in rows:
        row.actions.sort(key=lambda a: (_DIRS.index(_dir_of(a, row.actions)) if _dir_of(a, row.actions) else 9))
        row.name = _group_name(row.actions)
        src: list[str] = []
        for a in row.actions:
            for s in src_of(a):
                if s not in src:
                    src.append(s)
        row.sources = sorted(src, key=[SRC_ITCH, SRC_DETECTED, SRC_SEEN].index)
        row.buttons = []
        for a in row.actions:
            for k in sent.get(a, []):
                if k not in row.buttons:
                    row.buttons.append(k)
        row.need, row.have = _slots(row, sent)
    return rows[:GAME_ROWS_MAX]


def game_controls_unmapped(lib, rec, m: Optional[Mapping] = None) -> list[GameControl]:
    """Rows of game_controls that no button (or not every direction) sends."""
    return [r for r in game_controls(lib, rec, m) if r.status != "ok"]


def game_controls_line(lib, rec) -> str:
    """Compact line for the game details: "2 game controls not mapped: Space, Z (jump)" ("" when all are)."""
    try:
        bad = game_controls_unmapped(lib, rec)
    except (OSError, ValueError, KeyError):
        return ""
    if not bad:
        return ""
    names = ", ".join(r.name + (f" ({r.verb})" if r.verb else "") for r in bad[:3]) + (" …" if len(bad) > 3 else "")
    n = len(bad)
    return f"{n} game control{'s' if n != 1 else ''} not mapped: {names}"


def buttons_text(buttons: list[str], stick: str = "") -> str:
    """"Cross", "D-pad", "Cross · Square (mouse on)"."""
    main = [b for b in buttons if not b.startswith("mouse.")]
    mouse = [b[6:] for b in buttons if b.startswith("mouse.")]
    names = {"UP": "Up", "DOWN": "Down", "LEFT": "Left", "RIGHT": "Right", "CROSS": "Cross", "CIRCLE": "Circle",
             "SQUARE": "Square", "TRIANGLE": "Triangle", "START": "Start", "SELECT": "Select"}

    def words(bs: list[str]) -> list[str]:
        out = []
        if all(d in bs for d in ("UP", "DOWN", "LEFT", "RIGHT")):
            out.append("D-pad" + (" + stick" if stick == "dpad" else ""))
            bs = [b for b in bs if b not in ("UP", "DOWN", "LEFT", "RIGHT")]
        return out + [names.get(b, b) for b in bs]
    w = words(main)
    if mouse:
        w.append(" · ".join(words(mouse)) + " (mouse on)")
    return " · ".join(w)


def bind_game_control(m: Mapping, row: GameControl, target: str, keep: bool = False,
                      base: Optional[Mapping] = None) -> None:
    """Make ``target`` send the row: a button ("CROSS"), "DPAD" (the 4 directions of a directional row) or "" (no
    button sends it any more). ``keep``: add to what the button does instead of replacing it. ``base``: what the PSP
    plays with ``m`` (shown_mapping: Godot buttons ``m`` leaves empty keep the game's own map); the change is made
    there and only the buttons it changes are written into ``m``."""
    if base is not None and base is not m:
        work = _copy(base)
        bind_game_control(work, row, target, keep)
        for k in set(base.inputs) | set(work.inputs):
            if work.inputs.get(k, "") != base.inputs.get(k, ""):
                if work.inputs.get(k):
                    m.inputs[k] = work.inputs[k]
                else:
                    m.inputs.pop(k, None)
        return
    acts = set(row.actions)
    if target == "":
        for k, v in list(m.inputs.items()):
            left = [a for a in value_actions(v) if a.lstrip("~") not in acts]
            if left != value_actions(v):
                m.inputs[k] = " ".join(left) if left else ("" if k.startswith("mouse.") else "none")
                if not m.inputs[k]:
                    m.inputs.pop(k)
        return
    if target == "DPAD":
        for d, inp in zip(_DIRS, ("UP", "DOWN", "LEFT", "RIGHT")):
            a = next((x for x in row.actions if _dir_of(x, row.actions) == d), None)
            if a:
                old = [x for x in value_actions(m.inputs.get(inp, "")) if x.lstrip("~") != a] if keep else []
                m.set(inp, " ".join(old + [a]))
        return
    # one button: the first action the game is known to read (an alternative is enough), all of a direction set's
    # would make no sense on one button, so it gets the first
    a = row.actions[0]
    old = [x for x in value_actions(m.inputs.get(target, "")) if x.lstrip("~") != a] if keep else []
    m.set(target, " ".join(old + [a]))


def game_file_text(rows: list[GameControl]) -> str:
    """games/<id>/controls-game.txt: "<actions>\\t<sources>\\t<name>\\t<verb>" per row; sources = letters i (itch
    page), d (detected), p (seen in play). ASCII, ≤ 24 rows, name / verb ≤ 23 characters."""
    out = ["# PSPURP: the game's controls (app detection, itch page, seen in play); format 1"]
    for r in rows[:GAME_ROWS_MAX]:
        acts = [a for a in r.actions if a.isascii() and len(a) <= 24][:8]
        while acts and len(" ".join(acts)) > 63:
            acts.pop()
        if not acts:
            continue
        src = "".join({SRC_ITCH: "i", SRC_DETECTED: "d", SRC_SEEN: "p"}[s] for s in r.sources) or "d"
        out.append("\t".join([" ".join(acts), src, card_label(r.name)[:23] or "-", card_label(r.verb)[:23]]))
    return "\n".join(out) + "\n"


# ---- a player's default preset: EasyRPG's global buttons (Settings › Controls presets) ---------------------------
# RPG Maker games without their own controls.cfg play with the buttons in EasyRPG's config.ini [Input]
# (engine_config.py). The library picks an EasyRPG preset as that default (<library>/controls/defaults.json:
# {"easyrpg": {"preset": id, "written": [sha, ...]}}) and the sync writes its buttons there. Buttons on the card the
# app didn't write (the old Settings › "RPG Maker buttons" card, or EasyRPG's own settings menu on the PSP) come in
# as a preset that becomes the default first, so they keep working.
DEFAULT_ENGINES = ("easyrpg",)
DEFAULTS_FILE = "defaults.json"
TAKEN_IN_NAME = "RPG Maker buttons (from the memory stick)"
_WRITTEN_MAX = 16
_INPUT_BUTTON = {"UP": "Up", "DOWN": "Down", "LEFT": "Left", "RIGHT": "Right", "CROSS": "Cross", "CIRCLE": "Circle",
                 "SQUARE": "Square", "TRIANGLE": "Triangle", "L": "L", "R": "R", "START": "Start",
                 "SELECT": "Select"}


def _defaults_file(lib) -> Path:
    return Path(lib.root) / "controls" / DEFAULTS_FILE


def _defaults(lib) -> dict:
    import json
    try:
        d = json.loads(_defaults_file(lib).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _default_state(lib, engine: str) -> dict:
    st = _defaults(lib).get(engine)
    return dict(st) if isinstance(st, dict) else {}


def _save_default_state(lib, engine: str, st: dict) -> None:
    import json
    d = _defaults(lib)
    d[engine] = st
    _write_text(_defaults_file(lib), json.dumps(d, indent=1, sort_keys=True))


def engine_default(lib, engine: str) -> str:
    """The preset a player's games use when they have no controls of their own: the library's pick (EasyRPG), else
    the built-in default. A picked preset that was deleted falls back to the built-in one."""
    pid = _default_state(lib, engine).get("preset", "") if lib is not None and engine in DEFAULT_ENGINES else ""
    if pid and find_preset(pid, lib, engine) is not None:
        return pid
    return DEFAULT_PRESET.get(engine, "")


def set_engine_default(lib, engine: str, preset_id: str) -> None:
    """Make ``preset_id`` the player's default; the next sync writes it to the memory stick."""
    if engine not in DEFAULT_ENGINES:
        raise PSPURPError("This player's default controls can't be changed.")
    if find_preset(preset_id, lib, engine) is None:
        raise PSPURPError("That controls preset doesn't exist for this player.")
    st = _default_state(lib, engine)
    st["preset"] = preset_id
    _save_default_state(lib, engine, st)


def _rpg_actions() -> list[str]:
    return [b.upper() for b in RPG_BUTTONS]


def easyrpg_bindings(m: Mapping) -> dict[str, list[str]]:
    """An EasyRPG preset as config.ini [Input] bindings: EasyRPG action → key names (JOY_A = Cross). Every action
    the Settings page names is listed (empty = no button); a protected one (Confirm, Cancel, the directions, the
    settings menu) without a button keeps its default, as the engine does."""
    from .engine_config import ACTIONS, BUTTON_KEYS, DEFAULT_BINDINGS, PROTECTED
    out: dict[str, list[str]] = {a: [] for a in ACTIONS}
    for inp in INPUTS:
        key = BUTTON_KEYS[_INPUT_BUTTON[inp]]
        for act in value_actions(m.inputs.get(inp, "")):
            kind, _, name = act.lstrip("~").partition(":")
            if kind == "rpg" and name in RPG_BUTTONS and key not in out.setdefault(name.upper(), []):
                out[name.upper()].append(key)
    for a in PROTECTED:
        if not out.get(a):
            out[a] = list(DEFAULT_BINDINGS[a])
    return out


def easyrpg_preset_from_bindings(bindings: dict[str, list[str]], name: str) -> Mapping:
    """config.ini bindings as an (unsaved) EasyRPG preset: each PSP button presses the actions bound to it."""
    from .engine_config import PSP_BUTTONS
    by_input = {inp: [] for inp in INPUTS}
    button_input = {v: k for k, v in _INPUT_BUTTON.items()}
    for action, keys in bindings.items():
        if action.lower() not in RPG_BUTTONS:
            continue
        for k in keys:
            inp = button_input.get(PSP_BUTTONS.get(k, ""))
            if inp and f"rpg:{action.lower()}" not in by_input[inp]:
                by_input[inp].append(f"rpg:{action.lower()}")
    base = find_preset(DEFAULT_PRESET["easyrpg"], None, "easyrpg")
    return Mapping(engine="easyrpg", name=name, stick=base.stick if base else "dpad", mouse=base.mouse if base else "",
                   inputs={inp: " ".join(v) or "none" for inp, v in by_input.items()})


def _norm_bindings(b: dict[str, list[str]]) -> dict[str, list[str]]:
    return {a: sorted(set(ks)) for a, ks in b.items() if ks}


def _bindings_sha(b: dict[str, list[str]]) -> str:
    import json
    return _sha(json.dumps(_norm_bindings(b), sort_keys=True).encode("utf-8"))


def _easyrpg_config_files(card_root: Path) -> list[Path]:
    from .engine_config import config_path, pspurp_config_path
    return [p for p in (pspurp_config_path(card_root), config_path(card_root)) if p is not None and p.is_file()]


def _remember_written(st: dict, sha: str) -> None:
    w = [s for s in st.get("written") or [] if s != sha]
    st["written"] = (w + [sha])[-_WRITTEN_MAX:]


def take_in_easyrpg_buttons(lib, card_root: Path, name: str = TAKEN_IN_NAME) -> str:
    """EasyRPG buttons on the card the app didn't write (and not the factory ones) become the EasyRPG default: the
    preset with the same buttons, or a new user preset. Returns its id ("" when nothing came in)."""
    from .engine_config import DEFAULT_BINDINGS, EngineConfig
    card_root = Path(card_root)
    if lib is None or not _easyrpg_config_files(card_root):
        return ""
    have = EngineConfig.load(card_root).bindings_for(_rpg_actions())
    sha = _bindings_sha(have)
    st = _default_state(lib, "easyrpg")
    if sha in (st.get("written") or []) or _norm_bindings(have) == _norm_bindings(DEFAULT_BINDINGS):
        return ""
    cur = find_preset(engine_default(lib, "easyrpg"), lib, "easyrpg")
    if st.get("preset") and cur is not None and _bindings_sha(easyrpg_bindings(cur)) == sha:
        _remember_written(st, sha)       # the default's buttons already, e.g. set the same way on the PSP
        _save_default_state(lib, "easyrpg", st)
        return ""
    same = next((p for p in all_presets(lib, "easyrpg") if _bindings_sha(easyrpg_bindings(p)) == sha), None)
    pid = same.id if same is not None else add_user_preset(lib, easyrpg_preset_from_bindings(have, name)).id
    st["preset"] = pid
    _remember_written(st, sha)
    _save_default_state(lib, "easyrpg", st)
    return pid


def write_easyrpg_default(lib, card_root: Path) -> list[Path]:
    """Write the EasyRPG default preset's buttons into the card's EasyRPG config.ini (both copies, engine_config.py).
    Nothing happens before a default was picked (or taken in): the card's file stays as it is. Returns the files
    written."""
    from .engine_config import EngineConfig, config_path, pspurp_config_path
    card_root = Path(card_root)
    st = _default_state(lib, "easyrpg") if lib is not None else {}
    if not st.get("preset"):
        return []
    if not _easyrpg_config_files(card_root) and pspurp_config_path(card_root) is None \
            and not config_path(card_root).parent.is_dir():
        return []     # no EasyRPG on this card
    m = find_preset(engine_default(lib, "easyrpg"), lib, "easyrpg")
    if m is None:
        return []
    want = easyrpg_bindings(m)
    cfg = EngineConfig.load(card_root)
    have = cfg.bindings_for(_rpg_actions())
    sha = _bindings_sha(want)
    targets = [p for p in (pspurp_config_path(card_root), config_path(card_root)) if p is not None]
    stale = [p for p in targets if not p.is_file()
             or _bindings_sha(EngineConfig(p.read_text(encoding="utf-8", errors="replace"))
                              .bindings_for(_rpg_actions())) != sha]
    if not stale and _bindings_sha(have) == sha:
        if sha not in (st.get("written") or []):
            _remember_written(st, sha)
            _save_default_state(lib, "easyrpg", st)
        return []
    for a in set(have) | set(want):
        cfg.set_keys(a, want.get(a, []))
    cfg.save(card_root)
    _remember_written(st, sha)
    _save_default_state(lib, "easyrpg", st)
    return targets
