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
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from . import paths
from .errors import PSPURPError

FORMAT = 1
INPUTS = ("UP", "DOWN", "LEFT", "RIGHT", "CROSS", "CIRCLE", "SQUARE", "TRIANGLE", "L", "R", "START", "SELECT")
ENGINES = ("love", "pico8", "tic80", "ags", "easyrpg", "bitsy", "retro")
STICK_MODES = ("dpad", "mouse", "analog", "off")
MOUSE_MODES = ("auto", "on", "off")
USER_PREFIX = "user-"
CONTROLS_FILE = "controls.cfg"
PRESETS_FILE = "presets.cfg"
CARD_PRESETS_REL = ("PSP", "PSPURP", "controls", PRESETS_FILE)
# the preset a player uses without a controls.cfg (pspurp_controls_default_preset in the launcher)
DEFAULT_PRESET = {"love": "love-gamepad", "pico8": "pico8-symbols", "tic80": "tic80-default", "ags": "ags-default",
                  "easyrpg": "easyrpg-default", "bitsy": "bitsy-default", "retro": "retro-default"}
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
        raise PSPURPError("A controls preset needs an engine.")
    m = _copy(m)
    if not m.id.startswith(USER_PREFIX):
        m.id = user_preset_id(lib, m.name or m.engine)
    m.preset = ""
    rest = [p for p in user_presets(lib) if p.id != m.id]
    save_user_presets(lib, rest + [m])
    return m


def remove_user_preset(lib, preset_id: str) -> None:
    save_user_presets(lib, [p for p in user_presets(lib) if p.id != preset_id])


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
    return out + [f"{k}: {v}" for k, v in m.ordered_inputs() if not k.startswith("mouse.")]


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
    except OSError:
        return False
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
        if p.is_file() and p.read_bytes() == data:
            return False
    except OSError:
        pass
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
    if live or user_presets(lib):
        p = card_presets_path(card_root, create=True)
        if _write_if_changed(p, card_presets_text(lib)):
            res.written.append(_rel(card_root, p))
    return res


def import_from_card(lib, card_root: Path) -> CardResult:
    """Two-way: user presets on the card the app doesn't have, and per-game controls.cfg newer than the library's
    assignment, come into the library."""
    res = CardResult()
    card_root = Path(card_root)
    pp = card_presets_path(card_root)
    if pp.is_file():
        try:
            card_presets = parse_presets(pp.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            card_presets = []
        have = {p.id for p in all_presets(lib)}
        new = [p for p in card_presets if p.id.startswith(USER_PREFIX) and p.engine in ENGINES and p.id not in have]
        if new:
            save_user_presets(lib, user_presets(lib) + new)
            res.imported += [p.id for p in new]
    touched = False
    for rec, cg in _live_games(lib, card_root):
        engine = engine_for_system(rec.system)
        if not engine or not cg.path.is_dir():
            continue
        f = next((c for c in cg.path.iterdir() if c.name.lower() == CONTROLS_FILE), None)
        card = dict(getattr(rec, "controls_card", None) or {})
        if f is None or not _card_newer(f, rec, card):
            continue
        try:
            data = f.read_bytes()
            m = parse_controls(data.decode("utf-8", errors="replace"))
        except OSError:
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
