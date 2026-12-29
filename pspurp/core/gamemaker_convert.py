"""A GameMaker game (a folder with data.win) made ready for our GameMaker player, on the user's own PC and without any
GameMaker tool. The bytecode, rooms, objects and sounds stay as they are; what the PSP cannot read are the texture pages:
gm_pages lays the pictures on pages of its own (pages.t8) and data.win is written without them.

``gamemaker.json`` beside it says what was made: {"version": VERSION, "sha256": of the original data.win, "wad", "gm",
"screen", "shrink", "pages", "page_bytes", "data_bytes", "lacks": what of it the player cannot do (keys of LACKS)}."""
from __future__ import annotations

import hashlib
import json
import struct
from collections import Counter
from pathlib import Path
from typing import Callable, Optional

from . import gm_pages
from .gm_wad import Wad, WadError, rebuilt

VERSION = 2                     # of what this module writes: raise it when games must be converted again
DATA, PAGES, RECORD = "data.win", "pages.t8", "gamemaker.json"
DATA_NAMES = ("data.win", "game.unx", "game.ios", "game.droid", "game.win")     # the same file on other systems


NOT_READY = ("This folder holds a GameMaker game that was prepared for the PSP before, but its pictures (pages.t8) are missing, "
             "damaged or from another version. Add the original game instead.")

# What the player leaves out: key -> (the function a game calls for it, a sentence for the game's page).
LACKS = {
    "shaders": (b"shader_set", "It uses shaders (special picture effects). They are left out, so some things can look plainer "
                               "or be missing."),
    "vertices": (b"vertex_submit", "It draws some of its pictures as 3D or vertex data. That part stays empty."),
    "physics": (b"physics_world_create", "It uses GameMaker's physics, which is missing: things that should fall or bounce "
                                         "stand still."),
}

# Memory: an estimate drawn above what 17 games used (heap in their lastrun.log; 16 in PPSSPP for a minute, one on a Slim for
# 11 minutes). `kept` = data.win without its sounds. Loaded: up to 1 MB + 1.25 x kept. While they ran, without the picture
# pages: up to 3 MB + 2 x kept (0.2 MB kept: 3.4; 5.6: 12.2; 14: 27). Pages: at most 8 MB (metro_ge_renderer's budget).
# Sounds only take what is left. A game that builds a lot while it runs can need more.
_FIXED_MB, _PER_DATA, _PAGES_MB, _RUNNING_MB, _PER_DATA_RUNNING = 1.0, 1.25, 8.0, 3.0, 2.0
_START_MB = 2.0                 # the pages of one screen and a small room
_MB = 1024 * 1024


def memory_need_mb(gdir: Path) -> Optional[tuple[float, float]]:
    """(the least it starts with, what it may need in the end) of a game folder's data.win and pages.t8 in the player's
    memory; None = not known (its data lies elsewhere)."""
    try:
        with open(Path(gdir) / DATA, "rb") as f:
            end = f.seek(0, 2)
            at, kept = 8, 0
            while at + 8 <= end:
                f.seek(at)
                name, length = struct.unpack("<4sI", f.read(8))
                kept += length if name != b"AUDO" else 0
                at += 8 + length
        pages_mb = gm_pages.t8_bytes(Path(gdir) / PAGES) / _MB
    except (OSError, struct.error):
        return None
    return _need(kept, pages_mb)


def _need(kept: int, pages_mb: float) -> tuple[float, float]:
    kept /= _MB
    return _FIXED_MB + _PER_DATA * kept + _START_MB, _RUNNING_MB + _PER_DATA_RUNNING * kept + min(pages_mb, _PAGES_MB)


def lacking(data: bytes) -> list[str]:
    """Keys of LACKS: what the player leaves out and the game's code names."""
    return [key for key, (call, _text) in LACKS.items() if b"\0" + call + b"\0" in data]


def look(source: Path) -> tuple[list[str], tuple[float, float]]:
    """(lacking, memory_need_mb) of a game as it comes from its maker, before anything is converted: quick, no picture is
    read. Raises like convert when the game cannot be converted at all."""
    data = Path(source).read_bytes()
    wad = Wad(data)
    wad.check()
    kept = sum(length for name, (_at, length) in wad.chunks.items() if name != b"AUDO")
    if wad.order[wad.order.index(b"TXTR") + 1:] in ([], [b"AUDO"]):         # else rebuilt() keeps the room of the pictures
        kept -= max(wad.length(b"TXTR") - 32 * len(wad.pointers(b"TXTR")), 0)
    return lacking(data), _need(kept, gm_pages.packed_bytes(wad, gm_pages.shrink_for(wad)) / _MB)


def ready(folder: Path) -> None:
    """Raises when a folder that was converted before cannot be taken as it is."""
    data = (Path(folder) / DATA).read_bytes()
    Wad(data).check()
    if not gm_pages.t8_fits(Path(folder) / PAGES, len(data)):
        raise WadError(NOT_READY)


def read_record(folder: Path) -> dict:
    """gamemaker.json; it may come from anywhere, so only what has the right form counts."""
    try:
        with open(Path(folder) / RECORD, "rb") as f:
            made = json.loads(f.read(1 << 16))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(made, dict):
        return {}
    lacks = made.get("lacks")
    made["lacks"] = [key for key in LACKS if key in lacks] if isinstance(lacks, list) else []
    return made


def convert(source: Path, out: Path, *, shrink: int = 0, progress: Callable[[float, str], None] = lambda f, t: None,
            check: Callable[[], None] = lambda: None) -> dict:
    """Writes data.win, pages.t8 and gamemaker.json into the folder `out`; returns the record. shrink: 0 = by the game's screen."""
    data = Path(source).read_bytes()
    wad = Wad(data)
    wad.check()
    shrink = shrink or gm_pages.shrink_for(wad)
    packed = gm_pages.pack(wad, shrink, lambda f: progress(f * 0.95, "Preparing the pictures…"), check)
    parts = rebuilt(wad, packed.edits, packed.sizes)
    size = sum(len(p) for p in parts)
    out = Path(out)
    progress(0.95, "Writing the game…")
    for name, content in ((DATA, parts), (PAGES, gm_pages.t8_parts(packed, size))):
        with open(out / name, "wb") as f:
            for part in content:
                check()
                f.write(part)
    screens = Counter(wad.views())
    record = {"version": VERSION, "sha256": hashlib.sha256(data).hexdigest(), "wad": wad.wad,
              "gm": ".".join(map(str, wad.version)), "screen": screens.most_common(1)[0][0] if screens else wad.window,
              "shrink": shrink, "pages": len(packed.pages), "page_bytes": packed.bytes, "data_bytes": size,
              "lacks": lacking(data)}
    (out / RECORD).write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    progress(1.0, "Done")
    return record
