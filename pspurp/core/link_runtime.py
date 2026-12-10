"""pspurp-link on the memory stick: PSP/GAME/PSPURPLINK/{EBOOT.PBP, pspurp_link.prx, link.ini} (no Qt).

The PSPURP launcher loads pspurp_link.prx when the cable is in; the sync keeps the EBOOT and the PRX equal to the
bundled ones (``pspurp/runtimes/pspurp-link``) and writes link.ini only when it is missing (the owner's flags stay).
A ``pspurp.json`` there records what we wrote, so the next plan needs no reading of the card's files. Replacing the
files of a loaded link is safe (it runs from memory; the new one loads at the next boot); the folder itself is never
deleted or swapped.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .systems.base import bundled_runtime, file_sha256

RUNTIME = "pspurp-link"
CARD_DIR = ("PSP", "GAME", "PSPURPLINK")
KEEP_FILES = ("EBOOT.PBP", "pspurp_link.prx", "pspurp_wnet.prx")  # always the bundled version (wnet: WiFi link, WIFI.md)
SEED_FILES = ("link.ini",)                          # written only when missing (or its wifi= switch: wifi_link.py)
KIND = "pspurp-link"
LABEL = "pspurp-link (the PC link)"


def bundled() -> dict[str, Path]:
    out = {}
    for name in KEEP_FILES + SEED_FILES:
        p = bundled_runtime(RUNTIME, name)
        if p.is_file():
            out[name] = p
    return out if all(n in out for n in KEEP_FILES) else {}


def _ci(parent: Path, name: str) -> Optional[Path]:
    try:
        return next((c for c in parent.iterdir() if c.name.lower() == name.lower()), None)
    except OSError:
        return None


def card_dir(card_root: Path) -> Path:
    cur = Path(card_root)
    for part in CARD_DIR:
        cur = _ci(cur, part) or cur / part
    return cur


def read_manifest(card_root: Path) -> dict:
    try:
        d = json.loads((card_dir(card_root) / "pspurp.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and d.get("kind") == KIND else {}
    except (OSError, ValueError):
        return {}


@dataclass
class LinkPlan:
    card_root: Path
    files: dict = field(default_factory=dict)        # name -> bundled source to write
    all_files: dict = field(default_factory=dict)    # name -> [size, sha] once done (manifest)
    bytes_to_write: int = 0

    @property
    def needed(self) -> bool:
        return bool(self.files)

    @property
    def label(self) -> str:
        return ("Install " if not read_manifest(self.card_root) and not (card_dir(self.card_root) / "pspurp_link.prx")
                .is_file() else "Update ") + LABEL


def plan(card_root: Path) -> LinkPlan:
    lp = LinkPlan(Path(card_root))
    src = bundled()
    if not src:
        return lp
    d = card_dir(card_root)
    known = (read_manifest(card_root).get("files") or {})
    for name, s in src.items():
        size, sha = s.stat().st_size, file_sha256(s)
        on = _ci(d, name) if d.is_dir() else None
        if name in SEED_FILES:
            if on is None or not on.is_file():
                lp.files[name] = s
                lp.bytes_to_write += size
            continue
        lp.all_files[name] = [size, sha]
        if on is not None and on.is_file():
            k = known.get(name)
            try:
                same = on.stat().st_size == size and ((k and k[1] == sha) or (not k and file_sha256(on) == sha))
            except OSError:
                same = False
            if same:
                continue
        lp.files[name] = s
        lp.bytes_to_write += size
    # the WiFi link (wifi_link.py): this PSP's key, and a wifi= switch flipped while the PSP was away
    from . import wifi_link
    try:
        extra = wifi_link.plan_files(card_root, "link.ini" in lp.files)
    except (OSError, ValueError):
        extra = {}
    for name, s in extra.items():
        if name in lp.files:
            lp.bytes_to_write -= lp.files[name].stat().st_size
        lp.files[name] = s
        lp.bytes_to_write += s.stat().st_size
    return lp


def install(lp: LinkPlan) -> None:
    """Write the planned files (verified copies; through the sync core's recorder when it runs on the shadow)."""
    from .sync import StagedFile, _copy_verified, write_manifest
    d = card_dir(lp.card_root)
    d.mkdir(parents=True, exist_ok=True)
    for name, src in lp.files.items():
        on = _ci(d, name) or d / name
        _copy_verified(StagedFile(src, src.stat().st_size, file_sha256(src)), on, None, lambda n: None)
        if name == "wifi.key":
            try:
                on.chmod(0o600)          # a stick ignores it; the shadow's copy stays private
            except OSError:
                pass
    write_manifest(d, {"app": "PSPURP", "kind": KIND, "files": dict(sorted(lp.all_files.items()))})
