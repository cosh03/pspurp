"""Ren'Py check / convert worker: runs the pinned converter (``pspurp/third_party/renpy_converter``) in its own
process, so its module-level state, memory use and any crash stay out of the app.

    renpy_worker.py <vendor dir> check   <download root> <work dir> <out.json> [<game dir>]
    renpy_worker.py <vendor dir> convert <game dir> <out dir> [--title-png <file>] [converter args…]

Started by :mod:`pspurp.core.renpy_convert` (``python -I renpy_worker.py …`` from source, ``PSPURP --renpy-worker …``
in a frozen build). Stand-alone on purpose: it imports nothing from the app, only the vendored converter,
unrpyc, Pillow and numpy. No game code is ever executed: RPA indexes go through restricted unpicklers and
``.rpyc`` files through unrpyc's stub unpickler (both in the vendored code).
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from pathlib import Path


def _unsafe_name(n: str) -> bool:
    n = n.replace("\\", "/")
    return n.startswith("/") or ".." in n.split("/") or (len(n) > 1 and n[1] == ":")


def _check_archives(gamedir: str) -> None:
    """Refuse archives whose member names would land outside the work folder (absolute, ``..``, ``C:``): the
    converter and the analyzer write members out by name."""
    import analyze as A
    for d, _, fs in os.walk(gamedir):
        for f in fs:
            if f.lower().endswith(".rpa"):
                idx = A.rpa_index(os.path.join(d, f)) or {}
                bad = [k for k in idx if _unsafe_name(str(k))]
                if bad:
                    raise SystemExit(f"unsafe file name in {f}: {bad[0]!r}")


def _quiet_subprocesses() -> None:
    """Windows: the frozen worker has no console, so every ffmpeg the converter starts would open one."""
    if os.name != "nt":
        return
    import subprocess
    orig = subprocess.Popen.__init__

    def init(self, *a, **kw):
        kw["creationflags"] = kw.get("creationflags", 0) | 0x08000000
        orig(self, *a, **kw)
    subprocess.Popen.__init__ = init


def save_title(gamedir: str, out_png: str) -> None:
    """The main-menu picture (loose, else inside an RPA) → a 480 px wide PNG: the cover source."""
    import io
    import analyze as A
    from PIL import Image
    names = ("gui/main_menu.png", "gui/main_menu.jpg", "gui/main_menu.webp")
    data = None
    for n in names + ("x-gui/x-main_menu.png", "x-gui/x-main_menu.jpg"):
        p = os.path.join(gamedir, n)
        if os.path.isfile(p) and os.path.getsize(p) < (64 << 20):
            data = open(p, "rb").read()
            break
    if data is None:
        for f in sorted(os.listdir(gamedir)):
            if f.lower().endswith(".rpa"):
                idx = A.rpa_index(os.path.join(gamedir, f)) or {}
                k = next((k for k in names if k in idx and idx[k][1] < (64 << 20)), None)
                if k:
                    data = A.rpa_read(os.path.join(gamedir, f), idx[k])
                    break
    if not data:
        return
    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
        im.thumbnail((480, 480))
        im.save(out_png)


def _paths(vendor: Path) -> None:
    for sub in ("proto", "survey", "third_party/unrpyc"):
        p = str(vendor / sub)
        if p not in sys.path:
            sys.path.insert(0, p)


def _decompile(sdir: str) -> tuple[int, int]:
    """analyze.decompile, in this process (it starts ``python unrpyc.py``, which a frozen app can't)."""
    import unrpyc
    rpyc = [os.path.join(d, f) for d, _, fs in os.walk(sdir) for f in fs if f.endswith(".rpyc")]
    for p in rpyc:
        if os.path.exists(p[:-1]):
            continue
        try:
            unrpyc.decompile_rpyc(Path(p), unrpyc.Context(), overwrite=True, try_harder=True)
        except Exception:      # noqa: BLE001 - one bad file only lowers the coverage
            pass
    return len(rpyc), sum(1 for p in rpyc if os.path.exists(p[:-1]))


def check(vendor: Path, root: str, work: str, out: str, gamedir: str = "") -> dict:
    """analyze.py's main() with the in-process decompile: the survey verdict FULL / MOSTLY / NO + reasons.
    ``gamedir``: the game folder the app picked (else the analyzer's own pick)."""
    import analyze as A
    os.makedirs(work, exist_ok=True)
    g = gamedir or A.find_gamedir(root)
    if g:
        _check_archives(g)
    r: dict = {"root": root, "gamedir": g, "renpy_version": A.renpy_version(root)}
    if not g:
        r["verdict"], r["reasons"] = "UNKNOWN", ["no game folder"]
    else:
        files, rpa_info, sdir = A.list_assets(g, work)
        r["rpa"] = rpa_info
        exts: Counter = Counter()
        mb: Counter = Counter()
        for rel, size, _src in files:
            e = os.path.splitext(rel)[1].lower()
            exts[e] += 1
            mb[e] += size

        def tot(s):
            return round(sum(mb[e] for e in s) / 1e6, 1)
        dims = A.image_dims(files, cap=600)
        r["has_rpy_source"] = any(f[0].endswith(".rpy") and not f[0].startswith(("renpy/", "tl/")) for f in files)
        r["decompiled"] = _decompile(sdir)
        r["assets"] = {
            "game_mb": round(sum(s for _, s, _ in files) / 1e6, 1),
            "images": sum(exts[e] for e in A.IMG), "images_mb": tot(A.IMG),
            "audio": sum(exts[e] for e in A.AUD), "audio_mb": tot(A.AUD),
            "movie_files": sum(exts[e] for e in A.MOV), "movie_mb": tot(A.MOV),
            "live2d_files": sum(exts[e] for e in A.L2D) + sum(1 for f in files if "model3.json" in f[0]),
        }
        r["scan"] = A.scan_scripts(sdir)
        if not r["scan"]["resolution"] and dims:
            r["scan"]["resolution_guess"] = Counter("%dx%d" % (x[1], x[2]) for x in dims).most_common(1)[0][0]
        r["verdict"], r["reasons"] = A.classify(r)
    Path(out).write_text(json.dumps(r, indent=1, default=list), encoding="utf-8")
    return r


def convert(vendor: Path, args: list[str]) -> None:
    import convert as C
    args = list(args)
    title = ""
    if "--title-png" in args:
        i = args.index("--title-png")
        title = args[i + 1]
        del args[i:i + 2]
    _check_archives(args[0])
    sys.argv = [str(vendor / "proto" / "convert.py")] + args
    C.main()
    if title:
        try:
            save_title(args[0], title)
        except Exception as e:      # noqa: BLE001 - only the cover
            print(f"title picture: {e}")


def main(argv: list[str]) -> int:
    vendor, cmd, rest = Path(argv[0]), argv[1], argv[2:]
    _paths(vendor)
    _quiet_subprocesses()
    for name in ("stdout", "stderr"):          # a windowed frozen build starts with no streams at all
        if getattr(sys, name) is None:
            try:
                setattr(sys, name, open(1 if name == "stdout" else 2, "w", encoding="utf-8", closefd=False))
            except OSError:
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    for stream in (sys.stdout, sys.stderr):    # the converter prints game text (any language)
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if cmd == "check":
        check(vendor, *rest[:4])
    elif cmd == "convert":
        convert(vendor, rest)
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
