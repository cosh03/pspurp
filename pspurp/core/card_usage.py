"""What fills the memory stick: PSPURP games, PSPURP itself (launcher, players, RetroArch), their saves, and
everything else (#81: ISOs, other homebrew, music, other games' saves) as a list the user can review and prune.

Pure: works on card-relative file listings (the shadow card's ``entries``: rel -> [size, mtime, sha, real], or a
CardFS manifest: rel -> FileInfo) and never touches the card; only :func:`outside_shadow` reads one (a CardFS). Firmware / custom-firmware files (PSP/SYSTEM,
SEPLUGINS, the ARK loader and its save) are listed as protected: shown, never offered for removal.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from .pspurp import CATEGORY_PREFIX, GAMES_DIR, MS0_RETROARCH, PSPURP_DIR, is_category, split_install

GAMES, SYSTEM, SAVES, OTHER = "games", "system", "saves", "other"

# kinds of other content (OtherEntry.kind)
K_ISO, K_HOMEBREW, K_MEDIA, K_PLUGIN, K_SAVEDATA, K_SYSTEM, K_OTHER = (
    "iso", "homebrew", "media", "plugin", "savedata", "system", "other")

RETROARCH_REL = MS0_RETROARCH.split(":", 1)[1].strip("/")          # PSP/GAME/RetroArch: installed by PSPURP
MEDIA_DIRS = {"PSP/MUSIC": "Music", "PSP/VIDEO": "Videos", "PSP/PHOTO": "Photos", "MUSIC": "Music",
              "VIDEO": "Videos", "PICTURE": "Photos", "MP_ROOT": "Videos"}
# custom firmware, its loader / installers and its own save folder: a PSP can stop booting without them
CFW_GAME_DIR = re.compile(r"^(ark(\d|[_ -]|$)|fasterark|customipl|proupdate|fastrecovery|.*cipl)", re.I)
CFW_SAVE_DIR = re.compile(r"^ark_", re.I)
FOUND_DIR = re.compile(r"^FOUND\.\d{3}$", re.I)       # fsck / chkdsk put recovered cluster chains there
# files the PSP / a PC keep at the card's top: listed, never offered for removal
ROOT_SYSTEM = {"MEMSTICK.IND": "Memory stick marker", "MSTK_PRO.IND": "Memory stick marker",
               "SYSTEM VOLUME INFORMATION": "Windows folder"}
SYSTEM_DIRS = {"PSP/SYSTEM": "PSP system settings", "PSP/COMMON": "PSP system files", "PSP/LICENSE": "PSP licenses"}


@dataclass
class OtherEntry:
    """One reviewable thing on the stick PSPURP didn't put there."""
    path: str                       # card-relative: a file ("ISO/Persona.iso") or a folder ("PSP/GAME/CWCHEAT")
    label: str
    kind: str
    size_bytes: int = 0
    files: int = 0
    mtime: float = 0.0              # newest file inside
    protected: bool = False
    note: str = ""
    rels: list[str] = field(default_factory=list)   # every file it covers (what removing it deletes)


@dataclass
class CardUsage:
    games: int = 0                  # PSPURP games (the games folder minus their saves)
    system: int = 0                 # the launcher, players, RetroArch, PSP/PSPURP
    saves: int = 0                  # saves of PSPURP games
    other: int = 0                  # everything else (protected included)
    items: list[OtherEntry] = field(default_factory=list)   # the other content, biggest first

    def removable_bytes(self) -> int:
        return sum(i.size_bytes for i in self.items if not i.protected)


def _size(v) -> int:
    if isinstance(v, (list, tuple)):
        return int(v[0] or 0)
    return int(getattr(v, "size", 0) or 0)


def _mtime(v) -> float:
    if isinstance(v, (list, tuple)):
        return float(v[1] or 0) if len(v) > 1 else 0.0
    return float(getattr(v, "mtime", 0) or 0)


def pspurp_part(rel: str) -> str:
    """GAMES / SAVES / SYSTEM for a file PSPURP put on the stick, "" for anything else."""
    rest = split_install(rel)
    if rest is not None:
        low = [p.lower() for p in rest]
        if len(low) >= 2 and low[0] == GAMES_DIR:
            return SAVES if len(low) >= 4 and low[2] == "saves" else GAMES
        return SYSTEM
    parts = rel.split("/")
    up = [p.upper() for p in parts]
    if len(up) >= 2 and up[0] == "PSP" and (up[1] == PSPURP_DIR or up[1] == PSPURP_DIR + ".JSON"):
        return SYSTEM
    if rel.lower() == RETROARCH_REL.lower() or rel.lower().startswith(RETROARCH_REL.lower() + "/"):
        return SYSTEM
    return ""


def other_key(rel: str) -> tuple[str, str, str, bool]:
    """(item path, label, kind, protected) of a file outside PSPURP: one item per homebrew folder, per ISO, per
    media / system folder, one for other games' saves, one for plugins."""
    parts = rel.split("/")
    up = [p.upper() for p in parts]
    if up[0] == "SEPLUGINS":
        return "SEPLUGINS", "Plugins", K_PLUGIN, True
    if up[0] in ("ISO", "PSP") and len(parts) == 1:
        return rel, parts[0], K_OTHER, False
    if up[0] == "ISO":
        return f"ISO/{parts[1]}", parts[1], K_ISO, False
    if up[0] == "PSP" and len(parts) >= 3 and up[1] == "GAME":
        name = parts[2]
        if is_category(name) and len(parts) >= 4 and not (len(parts) == 4 and "." in parts[3]):
            name, path = parts[3], "/".join(parts[:4])
            label = f"{parts[3]} (in {parts[2][len(CATEGORY_PREFIX):]})"
        elif len(parts) == 3:                      # a loose file in PSP/GAME
            return rel, parts[2], K_OTHER, False
        else:
            path, label = "/".join(parts[:3]), name
        cfw = bool(CFW_GAME_DIR.match(name))
        return path, label, K_HOMEBREW, cfw
    if up[0] == "PSP" and len(parts) >= 3 and up[1] == "SAVEDATA":
        if CFW_SAVE_DIR.match(parts[2]):
            return "/".join(parts[:3]), f"Custom firmware settings ({parts[2]})", K_SAVEDATA, True
        return "PSP/SAVEDATA", "Saves of other games", K_SAVEDATA, False
    top2 = "/".join(up[:2])
    for d, label in SYSTEM_DIRS.items():
        if top2 == d:
            return "/".join(parts[:2]), label, K_SYSTEM, True
    for d, label in MEDIA_DIRS.items():
        n = d.count("/") + 1
        if "/".join(up[:n]) == d and len(parts) > n:
            return "/".join(parts[:n]), label, K_MEDIA, False
    if up[0] == "PSP" and len(parts) >= 3:
        return "/".join(parts[:2]), parts[1], K_OTHER, False
    if up[0] in ROOT_SYSTEM:
        return parts[0], f"{ROOT_SYSTEM[up[0]]} ({parts[0]})", K_SYSTEM, True
    if len(parts) == 1:
        return rel, rel, K_OTHER, False
    if FOUND_DIR.match(parts[0]):
        return parts[0], f"{parts[0]} (pieces a card check recovered)", K_OTHER, False
    return parts[0], parts[0], K_OTHER, False


def classify(*listings: Mapping[str, object]) -> CardUsage:
    """Sum every listing (shadow entries, extra manifests such as ISO/) into a CardUsage. A path present in two
    listings counts once (the first wins)."""
    u = CardUsage()
    items: dict[str, OtherEntry] = {}
    seen: set[str] = set()
    save_games: dict[str, set] = {}
    for listing in listings:
        for rel, v in listing.items():
            rel = str(rel).replace("\\", "/").strip("/")
            if not rel or rel in seen or getattr(v, "is_dir", False):
                continue
            seen.add(rel)
            n = _size(v)
            part = pspurp_part(rel)
            if part == GAMES:
                u.games += n
            elif part == SAVES:
                u.saves += n
            elif part == SYSTEM:
                u.system += n
            else:
                u.other += n
                path, label, kind, protected = other_key(rel)
                it = items.get(path)
                if it is None:
                    it = items[path] = OtherEntry(path, label, kind, protected=protected)
                it.size_bytes += n
                it.files += 1
                it.mtime = max(it.mtime, _mtime(v))
                it.rels.append(rel)
                if path == "PSP/SAVEDATA":
                    save_games.setdefault(path, set()).add(rel.split("/")[2])
    for it in items.values():
        it.note = _note(it, len(save_games.get(it.path, ())))
    u.items = sorted(items.values(), key=lambda i: (-i.size_bytes, i.label.lower()))
    return u


def _note(it: OtherEntry, n_games: int) -> str:
    if it.protected:
        if it.kind == K_SYSTEM and not it.path.upper().startswith("PSP/"):
            return "Made by the PSP or a computer for the stick itself: keep"
        return {K_PLUGIN: "Used by the custom firmware: keep", K_SYSTEM: "The PSP's own files: keep"}.get(
            it.kind, "Starts or configures the custom firmware: keep")
    bits = []
    if n_games:
        bits.append(f"{n_games} game{'s' if n_games != 1 else ''}")
    elif it.files > 1:
        bits.append(f"{it.files} files")
    if it.mtime:
        bits.append("last changed " + time.strftime("%Y-%m", time.localtime(it.mtime)))
    return " · ".join(bits)


def removal_plan(items: Iterable[OtherEntry], paths: Iterable[str]) -> tuple[list[str], list[str]]:
    """(files to delete, folders to remove afterwards, deepest first) for the picked items; protected items and
    unknown paths are skipped."""
    want = set(paths)
    files: list[str] = []
    dirs: set[str] = set()
    for it in items:
        if it.path not in want or it.protected:
            continue
        files.extend(it.rels)
        if any(r != it.path for r in it.rels):      # a folder item: its folders go too, down to the item itself
            for r in it.rels:
                d = r.rsplit("/", 1)[0]
                while d and (d == it.path or d.startswith(it.path + "/")):
                    dirs.add(d)
                    d = d.rsplit("/", 1)[0] if "/" in d else ""
    # the PSP's own top folders stay (emptied): other games' saves, music / video / photo
    keep = {"PSP/SAVEDATA", *MEDIA_DIRS}
    return files, sorted((d for d in dirs if d.upper() not in keep), key=lambda d: (-d.count("/"), d))


# top folders the PSP itself makes outside PSP/ (listed when a CardFS can't list the card's root on its own)
OUTSIDE_TOPS = ("ISO", "MUSIC", "VIDEO", "PICTURE", "MP_ROOT")


def outside_shadow(fs) -> dict:
    """Everything on the stick outside the shadow card's folders (PSP/, SEPLUGINS/): ISO/, MUSIC/, VIDEO/,
    PICTURE/, a card check's FOUND.000/, loose files at the top (#81: the owner's Slim had 1 GB of video and
    music there). One listing of the card's root, then one per other top folder."""
    from .shadow import PREFIXES
    keep = {p.upper() for p in PREFIXES}
    try:
        top = fs.manifest("", recursive=False)
    except TypeError:                         # a CardFS without the flag: the folders the PSP makes
        top = None
    except (OSError, ValueError):
        return {}
    out: dict = {}
    if top is None:
        tops = list(OUTSIDE_TOPS)
    else:
        tops = []
        for rel, v in top.items():
            rel = str(rel).replace("\\", "/").strip("/")
            if not rel or "/" in rel or rel.upper() in keep:
                continue
            if getattr(v, "is_dir", False):
                tops.append(rel)
            else:
                out[rel] = v
    for d in tops:
        try:
            m = fs.manifest(d)
        except (OSError, ValueError):
            continue
        out.update((r, v) for r, v in m.items() if not getattr(v, "is_dir", False))
    return out
