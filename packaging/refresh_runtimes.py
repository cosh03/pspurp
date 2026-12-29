"""Refresh pspurp/runtimes/runtimes.json from the files in pspurp/runtimes/<name>/.

Usage:  python packaging/refresh_runtimes.py [name ...]     (no names = every runtime listed in runtimes.json)

For each runtime: every file in its folder (licences / SOURCE.txt left out) is recorded as [size, sha256], and
"version" becomes the engine id of its EBOOT.PBP (hash of DATA.PSP + DATA.PSAR, what the app compares), or for a
plugin-only runtime (no EBOOT, a .prx: pspurp-menu) the first 12 hex digits of the PRX's SHA-256. RetroArch
keeps its own version keys; only its file list is refreshed. A runtime folder that is new gets an entry. Run it
after dropping in new player / launcher binaries, then commit the binaries and runtimes.json together.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SKIP = {"license", "license.md", "license.txt", "licence.txt", "source.txt"}      # + a folder licenses/


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def runtime_files(folder: Path) -> dict:
    out = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file() and p.name.lower() not in SKIP and not {"__pycache__", "licenses"} & set(p.parts[len(folder.parts):]):
            out[p.relative_to(folder).as_posix()] = [p.stat().st_size, sha256(p)]
    return out


def refresh(runtimes_dir: Path, names: list[str] = ()) -> dict:
    from pspurp.core import pbp
    meta_file = runtimes_dir / "runtimes.json"
    meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
    for name in list(names) or list(meta):
        folder = runtimes_dir / name
        if not folder.is_dir():
            raise SystemExit(f"no runtime folder {folder}")
        entry = meta.setdefault(name, {})
        entry["files"] = runtime_files(folder)
        eb = folder / "EBOOT.PBP"
        prx = sorted(folder.glob("*.prx"))
        if name == "pspurp-link" and prx:
            entry["version"] = sha256(prx[0])[:12]      # its EBOOT is only the bootstrap: the link PRX decides
        elif name != "retroarch" and not eb.is_file() and prx:
            entry["version"] = sha256(prx[0])[:12]      # a plugin-only runtime (pspurp-menu): the PRX's hash
        elif name != "retroarch":
            try:
                entry["version"] = pbp.engine_version(eb) if eb.is_file() else ""
            except (OSError, ValueError, KeyError):
                entry["version"] = ""
    meta_file.write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    return meta


if __name__ == "__main__":
    meta = refresh(ROOT / "pspurp" / "runtimes", sys.argv[1:])
    for n in sys.argv[1:] or meta:
        e = meta[n]
        print(f"{n}: version {e.get('version') or '-'}, {len(e.get('files', {}))} file(s)")
