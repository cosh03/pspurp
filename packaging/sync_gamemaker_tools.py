"""Copy the readers of GameMaker programs from gamemaker-psp (psp/tools, our own code, MIT) into
pspurp/third_party/gamemaker_tools: gm_exe (GameMaker 6 to 8.1 .exe) and find_datawin.py (a data.win inside an .exe).

    python packaging/sync_gamemaker_tools.py ~/gamemaker-psp <commit>
"""
from __future__ import annotations

import io
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "pspurp" / "third_party" / "gamemaker_tools"
FILES = ("psp/tools/find_datawin.py", "psp/tools/gm_exe", "psp/LICENSE")


def main(repo: str, commit: str) -> None:
    def git(*args):
        return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout
    sha = git("rev-parse", commit).decode().strip()
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(git("archive", sha, *FILES))) as tar:
        for m in tar.getmembers():
            rel = m.name.removeprefix("psp/").removeprefix("tools/")
            if m.isfile() and Path(rel).name not in ("__main__.py", "README.md", "convert.sh") and not Path(rel).name.startswith("test_"):
                to = OUT / rel
                to.parent.mkdir(parents=True, exist_ok=True)
                to.write_bytes(tar.extractfile(m).read())
    (OUT / "__init__.py").write_text(f'"""gamemaker-psp psp/tools at {sha} (packaging/sync_gamemaker_tools.py)."""\n')
    print("gamemaker_tools:", sha, sorted(p.relative_to(OUT).as_posix() for p in OUT.rglob("*") if p.is_file()))


if __name__ == "__main__":
    main(*sys.argv[1:3])
