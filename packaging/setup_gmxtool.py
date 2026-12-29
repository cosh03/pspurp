"""Put gmxtool (the compile step for GameMaker 6 to 8.1 programs, core/gm_program.py) into pspurp/bin.

    python packaging/setup_gmxtool.py gmxtool-linux-x64.zip      # made by gamemaker-psp psp/tools/gmx-compiler/build_gmxtool.sh

It holds UndertaleModLib (GPL-3.0): a program of its own, started as one; its licences and source go beside it. Without it
PSPURP says that such a game cannot be added.
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "pspurp" / "bin"


def main(archive: str, out: Path = BIN) -> list[str]:
    done = []
    with zipfile.ZipFile(archive) as z:
        tool = next(n for n in z.namelist() if n in ("gmxtool", "gmxtool.exe"))
        (out / tool).write_bytes(z.read(tool))
        (out / tool).chmod(0o755)
        with zipfile.ZipFile(out / "gmxtool-source.zip", "w", zipfile.ZIP_DEFLATED) as src:
            for n in z.namelist():
                if n.startswith("source/") and not n.endswith("/"):
                    src.writestr(n, z.read(n))
                elif n != tool and "/" not in n:
                    (out / f"gmxtool-{n}").write_bytes(z.read(n))
                    done.append(f"gmxtool-{n}")
    return [tool, "gmxtool-source.zip", *done]


if __name__ == "__main__":
    print(*main(sys.argv[1]), sep="\n")
