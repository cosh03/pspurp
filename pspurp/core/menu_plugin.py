"""The PSPURP menu: a CFW game plugin (kernel PRX) that replaces the HOME dialog in games with our own menu
(brightness, battery, back to PSPURP; holding HOME still opens the system menu). Source: moonfall
~/psp-easyrpg/pspurp-menu (MIT); bundled as pspurp/runtimes/pspurp-menu/pspurp_menu.prx.

At sync (Settings › "PSPURP menu on HOME", on by default) the PRX is copied to ``SEPLUGINS/pspurp_menu.prx`` and
registered in the custom firmware's plugin list:

- PRO / ME:      ``SEPLUGINS/game.txt`` and ``SEPLUGINS/vsh.txt``, each with ``<dev>:/SEPLUGINS/pspurp_menu.prx 1``
- ARK-4 / ARK-5: ``SEPLUGINS/PLUGINS.TXT`` lines ``game, <dev>:/SEPLUGINS/pspurp_menu.prx, on`` and
                 ``vsh, <dev>:/SEPLUGINS/pspurp_menu.prx, on``
- other / unknown / no report: whichever of the two styles already exists (both if both), else PRO's.

The vsh entry is the same PRX in the XMB: it only re-applies the saved brightness (and answers the idle dim);
no menu there. It goes on and off together with the game entry.
- "none" (the launcher saw no custom firmware): nothing is installed, plugins can't load there.

``<dev>`` is ``ms0`` unless the stick is a PSP Go's internal storage, then ``ef0``. Rule: the device report
(device.json, written by the launcher) names the storage it ran from (``storage``/``boot_device`` "ef0"/"ms0")
→ that wins; otherwise ef0 only when the report says PSP Go AND the stick is the PSP itself over USB on SCSI
LUN 0 (the Go's internal storage; its M2 card is the second drive). Anything unsure → ms0.

The owner's other plugin lines are never removed or reordered: only our line (any line whose path ends with
``/pspurp_menu.prx``, case-insensitive) is added, fixed in place or, with the setting off, removed. File names are
matched case-insensitively (FAT), line endings (CRLF / LF) are kept, files end with a newline and are written
atomically. Setting off also deletes SEPLUGINS/pspurp_menu.prx (only we use it). No bundled PRX → nothing is
installed (lines are still removed when the setting is off).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .systems.base import bundled_runtime, file_sha256

RUNTIME = "pspurp-menu"
PRX = "pspurp_menu.prx"
GAME_TXT = "game.txt"
VSH_TXT = "vsh.txt"
PLUGINS_TXT = "PLUGINS.TXT"
LABEL_ON = "PSPURP menu on HOME"
LABEL_OFF = "PSPURP menu on HOME turned off"
_OURS = re.compile(r"/" + re.escape(PRX) + r"$", re.I)


def bundled_prx() -> Optional[Path]:
    p = bundled_runtime(RUNTIME, PRX)
    return p if p.is_file() else None


# ---- plugin list lines ------------------------------------------------------------------------------------
def game_txt_line(dev: str) -> str:
    return f"{dev}:/SEPLUGINS/{PRX} 1"


def plugins_txt_line(dev: str, runlevel: str = "game") -> str:
    return f"{runlevel}, {dev}:/SEPLUGINS/{PRX}, on"


def _runlevel(line: str) -> str:
    """ARK PLUGINS.TXT: the first comma field ("game" / "vsh" / "pops" / "always"); "" for PRO lines."""
    s = line.strip()
    return s.split(",", 1)[0].strip().lower() if "," in s else ""


def is_our_line(line: str) -> bool:
    s = line.strip()
    if not s or s.startswith(("#", ";")):
        return False
    return any(_OURS.search(tok.strip()) for tok in re.split(r"[,\s]+", s) if tok.strip())


def merge_list(text: str, want: Optional[str], kind: Optional[str] = None) -> str:
    """Our line set to ``want`` (None = removed); every other line kept as it is, in order. The first line of
    ours is updated in place, extra copies of it go. New lines use the file's line ending; ends with a newline.
    ``kind`` (ARK runlevel, e.g. "vsh") limits "ours" to lines of that runlevel, so the game and vsh lines in one
    PLUGINS.TXT are handled separately; None = every line of ours."""
    nl = "\r\n" if "\r\n" in text else "\n"
    out: list[str] = []
    placed = False
    for ln in text.splitlines(keepends=True):
        body = ln.rstrip("\r\n")
        if is_our_line(body) and (kind is None or _runlevel(body) == kind):
            if want is not None and not placed:
                out.append(want + (ln[len(body):] or nl))
                placed = True
            continue
        out.append(ln)
    if out and not out[-1].endswith(("\n", "\r")):
        out[-1] += nl
    if want is not None and not placed:
        out.append(want + nl)
    return "".join(out)


# ---- the card ---------------------------------------------------------------------------------------------
def _ci(parent: Path, name: str) -> Optional[Path]:
    if parent.is_dir():
        for c in parent.iterdir():
            if c.name.lower() == name.lower():
                return c
    return None


def seplugins_dir(card_root: Path) -> Path:
    return _ci(Path(card_root), "SEPLUGINS") or Path(card_root) / "SEPLUGINS"


def list_files(card_root: Path, family: str) -> list[Path]:
    """The plugin list(s) our line goes into for this CFW family (existing names kept as they are spelled)."""
    d = seplugins_dir(card_root)
    gt = _ci(d, GAME_TXT) or d / GAME_TXT
    pt = _ci(d, PLUGINS_TXT) or d / PLUGINS_TXT
    if family in ("pro", "me"):
        return [gt]
    if family == "ark":
        return [pt]
    if family == "none":
        return []
    found = [p for p in (gt, pt) if p.is_file()]
    return found or [gt]


def targets(card_root: Path, family: str) -> list[tuple[Path, str, Optional[str]]]:
    """(list file, line style "pro"/"ark", runlevel for ARK) for both the game and the vsh entry."""
    d = seplugins_dir(card_root)
    gt = _ci(d, GAME_TXT) or d / GAME_TXT
    vt = _ci(d, VSH_TXT) or d / VSH_TXT
    pt = _ci(d, PLUGINS_TXT) or d / PLUGINS_TXT
    pro = [(gt, "pro", None), (vt, "pro", None)]
    ark = [(pt, "ark", "game"), (pt, "ark", "vsh")]
    if family in ("pro", "me"):
        return pro
    if family == "ark":
        return ark
    if family == "none":
        return []
    out = (pro if gt.is_file() or vt.is_file() else []) + (ark if pt.is_file() else [])
    return out or pro


def device_prefix(card_root: Path, report=None, connection=None) -> str:
    """ms0 or ef0 (PSP Go internal storage); see the module doc for the rule."""
    from . import psp_device
    if report is None:
        report = psp_device.read_device_report(card_root)
    if report is None:
        return "ms0"
    raw = report.raw or {}
    hint = str(raw.get("storage") or raw.get("boot_device") or "").lower()
    if hint.startswith("ef0"):
        return "ef0"
    if hint.startswith("ms0"):
        return "ms0"
    m = report.model
    if m is None or m.key != "go":
        return "ms0"
    if connection is None:
        connection = psp_device.detect_connection(Path(card_root))
    if connection.kind == psp_device.USB and connection.lun == 0:
        return "ef0"
    return "ms0"


def _family(report) -> str:
    return (report.cfw_family if report is not None else "unknown") or "unknown"


def _read(p: Path) -> str:
    try:
        return p.read_bytes().decode("latin-1")
    except OSError:
        return ""


@dataclass
class MenuPlan:
    card_root: Path
    enabled: bool
    prx: Optional[Path] = None                   # source PRX when it has to be copied
    lists: dict = field(default_factory=dict)    # Path -> new text (only files that change)
    delete_prx: Optional[Path] = None
    bytes_to_write: int = 0

    @property
    def needed(self) -> bool:
        return bool(self.prx or self.lists or self.delete_prx)

    @property
    def label(self) -> str:
        return (LABEL_ON if self.enabled else LABEL_OFF) if self.needed else ""


def plan(card_root: Path, enabled: bool, report=None, connection=None, prx: Optional[Path] = "bundled") -> MenuPlan:
    """What the card needs so the HOME menu matches the setting (nothing when it already does)."""
    from . import psp_device
    card_root = Path(card_root)
    mp = MenuPlan(card_root, enabled)
    src = bundled_prx() if prx == "bundled" else prx
    if report is None:
        report = psp_device.read_device_report(card_root)
    sep = seplugins_dir(card_root)
    on_card = _ci(sep, PRX)
    if not enabled:
        for p in (sep / GAME_TXT, sep / VSH_TXT, sep / PLUGINS_TXT):
            p = _ci(sep, p.name) or p
            if p.is_file():
                old = _read(p)
                if any(is_our_line(ln) for ln in old.splitlines()):
                    mp.lists[p] = merge_list(old, None)
        if on_card is not None and on_card.is_file():
            mp.delete_prx = on_card
        return mp
    if src is None or _family(report) == "none":
        return mp
    target = on_card or sep / PRX
    try:
        same = target.is_file() and target.stat().st_size == src.stat().st_size and file_sha256(target) == file_sha256(src)
    except OSError:
        same = False
    if not same:
        mp.prx = src
        mp.bytes_to_write = src.stat().st_size
    dev = device_prefix(card_root, report, connection)
    texts: dict = {}
    for p, style, kind in targets(card_root, _family(report)):
        want = plugins_txt_line(dev, kind) if style == "ark" else game_txt_line(dev)
        old = texts[p] if p in texts else (_read(p) if p.is_file() else "")
        new = merge_list(old, want, kind)
        texts[p] = new
        orig = _read(p) if p.is_file() else ""
        if new != orig:
            mp.lists[p] = new
        else:
            mp.lists.pop(p, None)
    return mp


def _write_atomic(p: Path, data: bytes) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".pspurp-part")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def install(mp: MenuPlan) -> None:
    """Apply a plan: PRX first, then the lists (a list never points at a PRX that isn't there)."""
    sep = seplugins_dir(mp.card_root)
    if mp.prx is not None:
        target = _ci(sep, PRX) or sep / PRX
        _write_atomic(target, mp.prx.read_bytes())
    for p, text in mp.lists.items():
        _write_atomic(p, text.encode("latin-1"))
    if mp.delete_prx is not None:
        mp.delete_prx.unlink(missing_ok=True)


def apply(card_root: Path, enabled: bool, **kw) -> MenuPlan:
    mp = plan(card_root, enabled, **kw)
    if mp.needed:
        install(mp)
    return mp
