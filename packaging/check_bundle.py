#!/usr/bin/env python3
"""Is every library the Linux package needs in it? (build-appimage.sh runs this before it packs)

    python packaging/check_bundle.py build/PSPURP.AppDir/usr/lib-pspurp

Looks at each program, library and plugin of the PyInstaller folder: what it links against (NEEDED) must be where the
loader looks for it in the package, or be on SYSTEM below. Without this a library that only the build computer has is
found by the first user who lacks it: 0.6.1 did not start on systems without systemd. Needs objdump, as PyInstaller does.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

# What the user's system must have. Keep it short: a library belongs here only if a copy of ours would be wrong.
SYSTEM = {
    # glibc: belongs together with the system's loader
    "ld-linux-x86-64.so.2", "libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1", "libresolv.so.2",
    "libutil.so.1",
    # graphics driver, and the display libraries which the driver uses too
    "libGL.so.1", "libEGL.so.1", "libxcb.so.1", "libwayland-client.so.0", "libwayland-cursor.so.0",
}


OURS = {"gmxtool"}      # started by child_env.with_our_libraries


def elf_files(root: Path) -> list[Path]:
    out = []
    for d, _, names in os.walk(root):
        for n in names:
            p = Path(d, n)
            if p.is_file() and not p.is_symlink():
                with open(p, "rb") as f:
                    if f.read(4) == b"\x7fELF":
                        out.append(p)
    return sorted(out)


def dynamic(path: Path) -> tuple[list[str], list[str]]:
    """(libraries it links against, its own search folders)"""
    r = subprocess.run(["objdump", "-p", str(path)], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
    if r.returncode:
        raise SystemExit(f"objdump cannot read {path}: {r.stderr.strip()}")
    needed = re.findall(r"^\s+NEEDED\s+(\S+)", r.stdout, re.M)
    rpath = re.findall(r"^\s+(?:RPATH|RUNPATH)\s+(\S+)", r.stdout, re.M)
    return needed, [d for line in rpath for d in line.split(":") if d]


def missing(root: Path, read=dynamic) -> dict[str, list[str]]:
    """Library name -> the files that need it and would not find it in the package."""
    top = root / "_internal"      # the start program puts this folder into LD_LIBRARY_PATH; our helper programs (bin/)
    # don't get it (pspurp/core/child_env.py), but for the ones in OURS
    out: dict[str, list[str]] = {}
    for p in elf_files(root):
        needed, rpath = read(p)
        here = [Path(re.sub(r"\$(ORIGIN|\{ORIGIN\})", lambda _: str(p.parent), d)) for d in rpath if "ORIGIN" in d]
        look = here if p.parent == top / "pspurp" / "bin" and p.name not in OURS else [*here, top]
        for lib in needed:
            if lib not in SYSTEM and not any((d / lib).is_file() for d in look):
                out.setdefault(lib, []).append(str(p.relative_to(root)))
    return out


def main(argv: list[str]) -> int:
    root = Path(argv[0])
    count = len(elf_files(root))
    if not count:
        print(f"{root}: no programs or libraries in there", file=sys.stderr)
        return 1
    bad = missing(root)
    for lib, users in sorted(bad.items()):
        print(f"not in the package: {lib}, needed by {', '.join(users[:5])}{' …' if len(users) > 5 else ''}",
              file=sys.stderr)
    if bad:
        print("Bundle it, or drop what needs it (packaging/pspurp.spec).", file=sys.stderr)
        return 1
    print(f"{count} programs and libraries: everything they need is in the package or part of every desktop system")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
