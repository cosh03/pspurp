"""A GameMaker game that is a Windows program (.exe) instead of a folder with data.win. Asked last, when nothing else knew
the files (importer._locate):

* one-file exports of GameMaker Studio: data.win lies in the program itself or in an archive inside it
  (third_party/gamemaker_tools/find_datawin.py);
* GameMaker 6 to 8.1: the program holds the game's source. gm_exe reads it and ``gmxtool`` (pspurp/bin, a program of its own
  because UndertaleModLib in it is GPL-3.0; packaging/setup_gmxtool.py) compiles it to a data.win.

The program is only read, never started. What comes out is a folder GameMakerSystem takes like any other."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Iterable, Optional

from ..third_party.gamemaker_tools import find_datawin as F
from ..third_party.gamemaker_tools import gm_exe as G
from . import child_env, paths
from .errors import Cancelled, UnsupportedGameError
from .jobs import check
from .systems.base import walk_files

ENGINE = "GameMaker"
NO_TOOL = ("This game was made with GameMaker {}. Its program has to be compiled again for the PSP, and the helper for that "
           "(gmxtool) is missing from this PSPURP.")
CODE_LOST = "Pieces of its code that could not be compiled and do nothing: {}."
_NOT_GAMES = ("vcredist", "vc_redist", "dxsetup", "dotnet", "oalinst", "unins", "uninstall", "directx")
MOST = 8                        # programs looked into


def programs(roots: Iterable[Path]) -> list[Path]:
    """The .exe files in these folders that may be the game, the largest first."""
    found = {}
    for root in roots:
        for p in ([Path(root)] if Path(root).is_file() else walk_files(root, max_depth=12, limit=100000)):
            if p.suffix.lower() == ".exe" and not p.is_symlink() and not p.name.lower().startswith(_NOT_GAMES):
                found[p] = p.stat().st_size
    return sorted((p for p in found if found[p] > 100_000), key=lambda p: -found[p])[:MOST]


def _beside(exe: Path, out: Path, cancel) -> None:
    """The files next to a program (sounds, levels) belong to its game. Copied: they may be the user's own."""
    for here, folders, names in os.walk(exe.parent):
        folders[:] = [f for f in folders if not Path(here, f).is_symlink()]
        for n in names:
            p, to = Path(here, n), out / Path(here).relative_to(exe.parent) / n
            if p.is_file() and not p.is_symlink() and p.suffix.lower() not in F.NOT_THE_GAMES and not to.exists():
                check(cancel)
                to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, to)


def data_folder(roots: Iterable[Path], out: Path, rep, cancel,
                alone: Optional[Path] = None) -> Optional[tuple[Path, list[str], Path]]:
    """The game of the first program in `roots` that is GameMaker's: (a new folder in `out` with data.win, notes for the
    user, the program); None = there is none. `alone`: a program the user picked by itself; the files around it are not
    the game's."""
    out, notes = Path(out), []
    stop = lambda: check(cancel)        # noqa: E731 - it raises our own Cancelled
    for i, exe in enumerate(programs(roots)):
        check(cancel)
        to = out / str(i)
        try:
            version = G.is_gamemaker_exe(exe, stop)
            if version:
                tool = paths.bundled_tool("gmxtool")
                if not tool:
                    raise UnsupportedGameError(NO_TOOL.format(f"{version / 100:g}"), ENGINE)
                rep(0.0, "Compiling the game for the PSP…")
                made = G.convert_exe(exe, to, child_env.with_our_libraries(tool), lambda share, text: rep(share, f"{text}…"), stop, largest_picture=2048)
                notes = [f"The game was made with GameMaker {version / 100:g}; it was compiled again for the PSP."]
                if made.code_errors:
                    notes.append(CODE_LOST.format(len(made.code_errors)))
            else:
                if not any(kind in ("embedded", "cabinet") for kind, *_ in F.look(exe, stop)):
                    continue
                if F.find_datawin(exe, to, paths.find_7z(), stop) is None:
                    shutil.rmtree(to, ignore_errors=True)
                    continue
        except (G.Cancelled, F.Cancelled):
            raise Cancelled() from None
        except (G.FormatError, F.SearchError) as e:
            text = str(e)
            raise UnsupportedGameError(f"This GameMaker game could not be taken out of its program: {text}" +
                                       ("" if text.endswith(".") else "."), ENGINE) from None
        if exe != alone:
            _beside(exe, to, cancel)
        return to, notes, exe
    return None
