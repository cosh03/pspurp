#!/usr/bin/env python3
"""Make the MIDI converter for AGS games in pspurp/bin (see pspurp/core/systems/ags_midi.py):

    python packaging/build-midi.py                       # this computer: needs a C compiler (gcc, clang)
    CC=x86_64-w64-mingw32-gcc python packaging/build-midi.py --exe     # the Windows program from Linux

* midisynth[.exe], built from packaging/midisynth (TinySoundFont, MIT; stb_vorbis, public domain / MIT);
* FluidR3Mono_GM.sf3 (MIT, 14 MB) from MuseScore 2.3.2's source, sha256-checked, and its licence text.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shlex
import shutil
import subprocess
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "packaging" / "midisynth"
BIN = ROOT / "pspurp" / "bin"
CACHE = Path(os.environ.get("PSPURP_TOOLS_CACHE", Path.home() / ".cache" / "pspurp-tools"))
FONT = "FluidR3Mono_GM.sf3"
FONT_URL = "https://raw.githubusercontent.com/musescore/MuseScore/2.3.2/share/sound/" + FONT
FONT_SHA = "cfcd66d89e8386823400eca64934b14fbea7bf48ba1f00d21189af1262794ec2"


def font() -> Path:
    f = CACHE / FONT
    if not (f.is_file() and hashlib.sha256(f.read_bytes()).hexdigest() == FONT_SHA):
        CACHE.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(FONT_URL, timeout=120) as r:
            d = r.read()
        if hashlib.sha256(d).hexdigest() != FONT_SHA:
            raise SystemExit(f"sha256 mismatch: {FONT_URL}")
        f.write_bytes(d)
    return f


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exe", action="store_true", default=os.name == "nt", help="build midisynth.exe")
    a = ap.parse_args()
    cc = shlex.split(os.environ.get("CC", ""), posix=os.name != "nt") or ["gcc" if a.exe else "cc"]
    out = BIN / ("midisynth.exe" if a.exe else "midisynth")
    cmd = [*cc, "-O2", "-s", "-o", str(out), str(SRC / "midisynth.c"), *(["-static"] if a.exe else []), "-lm"]
    subprocess.run(cmd, check=True)
    shutil.copyfile(font(), BIN / FONT)
    shutil.copyfile(SRC / "LICENSE.FluidR3Mono.md", BIN / "FluidR3Mono-License.txt")
    shutil.copyfile(SRC / "LICENSE.tsf", BIN / "midisynth-License.txt")
    print(out, out.stat().st_size, "B;", BIN / FONT, (BIN / FONT).stat().st_size, "B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
