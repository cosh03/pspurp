"""GameMaker games through our GameMaker player (~/gamemaker-psp, EXPERIMENTAL).

A game is a folder with ``data.win`` (other systems: ``game.unx`` ...) that holds bytecode, formats 8 to 17. Its pictures
are laid on pages the PSP can draw from (core/gamemaker_convert.py), everything else stays as it is; the shared player
``players/gamemaker`` starts it with the game's folder as ``argv[1]``. Games built as native code (YYC) are refused.

A folder with the player (``EBOOT.PBP``) beside ``data.win`` was made ready for the PSP: it is taken as it is, nothing is
converted, and it keeps its own player: the library and ``games/<id>/`` on the memory stick hold it as
``player/EBOOT.PBP`` (GameSystem.player_files_in), which starts instead of the shared one.

The player writes the game's own files into ``save/`` and ``lastrun.log`` beside ``data.win``; without a ``save/``
folder and started from the XMB it writes beside ``data.win`` (gm_launch.h there).

A game that lies on the memory stick already, in a folder PSPURP did not make, needs no second copy of its big files: its
ready folder holds ``data-folder.txt`` instead of ``data.win``: the folder on the stick ("PSP/GAME/X"), then
``size=<bytes of data.win>``. The player only reads there; PSPURP never writes or deletes anything in it, and the
player says so in a sentence when the folder is gone or holds another version.
"""
from __future__ import annotations

import contextlib
import re
import shutil
import struct
from pathlib import Path, PurePosixPath
from typing import Iterable, Optional

from .. import game_fixes, gamemaker_convert, pbp
from ..errors import UnsupportedGameError
from ..jobs import check
from ..report import CompatReport, Issue, Severity
from .base import (OUTDATED, PLAYER_DIR, Detected, GameSystem, Prepared, SaveFile, bundled_runtime, humanise_name,
                   own_player_moves, walk_files)

DATA = "data.win"
ELSEWHERE = "data-folder.txt"
SAVE_DIR = "save"
EBOOT = "EBOOT.PBP"
EXPERIMENTAL_NOTE = "GameMaker support is experimental: the game runs in PSPURP's own GameMaker player."
MISSING = "its game file (data.win) or its player is missing on this PC. Add the game again to get it back."
DAMAGED = "its GameMaker player (the player folder of the game) is damaged. Add the game again."
# what a run leaves beside the game, and recordings that would play the game by themselves
_RUN_FILES = re.compile(r"(?:.*\.log|snap\d+\.(?:bmp|txt)|(?:input|bench|room|shots)\.txt|pspurp\.json|screen\.cfg|"
                        r"controls(?:-base)?\.cfg|.*\.~(?:part|new))", re.I)
_PC_ONLY = {".exe", ".dll", ".so", ".dylib", ".pdb", ".bat", ".sh", ".url", ".lnk", ".icns", ".desktop"}    # nothing a game reads
_OURS = {DATA, gamemaker_convert.PAGES, gamemaker_convert.RECORD}     # written by the converter
_GENERIC_TITLES = {"", "game", "newgame", "new game", "project", "untitled"}


def data_win_info(path: Path) -> dict:
    """{"wad": bytecode version, "title": the name its maker gave it ("" = none)} of a data.win; {} = it is none."""
    try:
        with open(path, "rb") as f:
            magic, size, gen8, length = struct.unpack("<4sI4sI", f.read(16))
            if magic != b"FORM" or gen8 != b"GEN8" or size + 8 > Path(path).stat().st_size or not 24 <= length <= 1 << 16:
                return {}
            head = f.read(length)
            name = ""
            with contextlib.suppress(OSError, ValueError, struct.error):     # the oldest formats have no such name
                f.seek(struct.unpack_from("<I", head, 100)[0] - 4)      # a pointer to the text; its length stands before it
                n = struct.unpack("<I", f.read(4))[0]
                name = f.read(n).decode("utf-8", "replace") if n <= 200 else ""
    except (OSError, ValueError, struct.error):
        return {}
    return {"wad": head[1], "title": name.strip("\0 \t\r\n")}


def data_folder(path: Path) -> dict:
    """{"folder": "PSP/GAME/X", "size": bytes of its data.win} of a data-folder.txt; {} = it names no folder."""
    try:
        lines = Path(path).read_text(encoding="utf-8")[:400].splitlines()
    except (OSError, ValueError):
        return {}
    folder = re.sub(r"^\w+:", "", lines[0].strip()).strip("/") if lines else ""
    size = next((int(x[5:]) for x in lines[1:] if re.fullmatch(r"size=\d{1,10}", x)), 0)
    return {"folder": folder, "size": size} if folder and ".." not in folder else {}


def _beside(folder: Path, name: str) -> Optional[Path]:
    try:
        return next((p for p in sorted(Path(folder).iterdir()) if p.name.lower() == name.lower() and p.is_file()), None)
    except OSError:
        return None


class GameMakerSystem(GameSystem):
    id = "gamemaker"
    label = "GameMaker"
    long_label = "GameMaker"
    experimental = True
    experimental_note = EXPERIMENTAL_NOTE
    manifest_kind = "gamemaker"
    own_player_names = (EBOOT,)
    fix_names = ("controls.txt", "texts.txt")       # when a game is added; its original files are not kept to look again later
    controls_hint = ("The game's controls.txt says what each button does; without one: d-pad or stick = arrows, Cross = Z, "
                     "Circle = X, Square = C, Triangle = Space, Start = Enter, Select = Esc, L = Shift, R = Ctrl. A preset "
                     "or a change in Controls counts over that, only for the buttons it sets; what controls.txt has for "
                     "menus and talks stays. Select+R turns the virtual mouse on and off, Select+Up changes how the picture fills "
                     "the screen (Original, Zoom, Stretch), L+R+Start goes back to PSPURP.")
    saves_hint = "The game's own files, in its save folder on the PSP."

    # ---- detection ----------------------------------------------------------------------------
    def detect(self, root: Path) -> Optional[Detected]:
        """A game made ready for the PSP: data.win with the player beside it."""
        files = walk_files(Path(root), max_depth=4)
        found = [p for p in files if p.name.lower() == DATA and data_win_info(p)]
        for data in found or [p for p in files if p.name.lower() == ELSEWHERE and data_folder(p)]:
            player = _beside(data.parent / PLAYER_DIR, EBOOT) or _beside(data.parent, EBOOT)
            if player is None:
                continue
            if not pbp.intact(player):
                raise UnsupportedGameError("This GameMaker game comes with its PSP player (EBOOT.PBP), but that file is damaged.",
                                           "GameMaker")
            return Detected(self.id, data.parent, data_win_info(data).get("title", ""), data.name,
                            extra={"player": player})
        for data in (p for p in files if p.name.lower() in gamemaker_convert.DATA_NAMES):
            info = data_win_info(data)
            if info:
                return Detected(self.id, data.parent, info["title"], data.name)
        return None

    def detect_names(self, names: Iterable[str]) -> bool:
        low = {str(PurePosixPath(str(n).replace("\\", "/").lower())) for n in names}
        return any(PurePosixPath(n).name in gamemaker_convert.DATA_NAMES for n in low)

    # ---- import ---------------------------------------------------------------------------------
    def prepare(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        prep = (self._take if "player" in det.extra else self._convert)(det, Path(gdir), rep, cancel)
        original = [Path(det.root), *([Path(det.extra["program"])] if "program" in det.extra else [])]
        game_fixes.put_files(Path(gdir).parent, original, self.id, Path(gdir), self.fix_names, cancel)
        return prep

    def _take(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        gdir, root, player = Path(gdir), Path(det.root), Path(det.extra["player"])
        files = []
        for p in walk_files(root, max_depth=12, limit=100000):
            rel = p.relative_to(root)
            if p == player or p.name.lower() == EBOOT.lower() or self.is_user_file(rel.as_posix()):
                continue
            files.append((p, Path(p.name.lower()) if p == root / det.main_file else rel))
        for i, (p, rel) in enumerate([*files, (player, Path(PLAYER_DIR) / EBOOT)]):
            check(cancel)
            rep(i / (len(files) + 1), "Copying game files…")
            (gdir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, gdir / rel)
        title = data_win_info(gdir / DATA).get("title", "")
        named = title.lower() not in _GENERIC_TITLES
        notes = ["Added as it is: this game was made ready for the PSP and brings its own player."]
        at = data_folder(gdir / ELSEWHERE).get("folder")
        if at:
            notes.append(f"The game's data stays where it is on the memory stick ({at}): it only starts there.")
        return Prepared(title if named else humanise_name(det.extra.get("source_stem") or root.name),
                        det.main_file.lower(), notes, title_auto=not named)

    @staticmethod
    def _done(main: Path) -> bool:
        """Converted before (a game folder of a library)?"""
        return main.name.lower() == DATA and all(_beside(main.parent, n) for n in (gamemaker_convert.RECORD, gamemaker_convert.PAGES))

    def before_add(self, det: Detected, ram_mb: Optional[int] = None) -> list[str]:
        if "player" in det.extra:       # made for the PSP, with a player of its own
            return []
        main = Path(det.root) / det.main_file
        if self._done(main):
            lacks, need = self._record(main.parent).get("lacks", []), gamemaker_convert.memory_need_mb(main.parent)
        else:
            lacks, need = gamemaker_convert.look(main)
        memory = self._memory_text(need, ram_mb)
        return [gamemaker_convert.LACKS[key][1] for key in lacks] + ([memory] if memory else [])

    def _convert(self, det: Detected, gdir: Path, rep, cancel) -> Prepared:
        root, main = Path(det.root), Path(det.root) / det.main_file
        gdir.mkdir(parents=True, exist_ok=True)
        done = self._done(main)
        if done:
            gamemaker_convert.ready(root)
        else:
            gamemaker_convert.convert(main, gdir, progress=lambda f, text: rep(f * 0.8, text), check=lambda: check(cancel))
        files = [p for p in walk_files(root, max_depth=12, limit=100000)
                 if (done or p != main) and p.suffix.lower() not in _PC_ONLY and not self.is_user_file(p.relative_to(root).as_posix())]
        for i, p in enumerate(files):
            check(cancel)
            rep(0.8 + 0.2 * i / len(files), "Copying game files…")
            to = gdir / (p.name.lower() if p.parent == root else p.relative_to(root))
            if not done and to.name in _OURS and p.parent == root:
                continue
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, to)
        named = det.title.lower() not in _GENERIC_TITLES
        return Prepared(det.title if named else humanise_name(det.extra.get("source_stem") or root.name), DATA,
                        ["The pictures were prepared for the PSP; the game itself is unchanged."], title_auto=not named)

    def build_state(self, gdir: Path, rec=None) -> str:
        made = self._record(gdir).get("version")
        return OUTDATED if isinstance(made, int) and made < gamemaker_convert.VERSION else ""

    def own_name(self, gdir: Path) -> str:
        name = data_win_info(Path(gdir) / DATA).get("title", "")
        return "" if name.lower() in _GENERIC_TITLES else name

    def report(self, gdir: Path, rom: str = "") -> CompatReport:
        rep = super().report(gdir, rom)
        rep.issues.append(Issue(Severity.WARNING, "gamemaker_experimental", EXPERIMENTAL_NOTE))
        for key in self._record(gdir).get("lacks", ()):
            rep.issues.append(Issue(Severity.WARNING, "gamemaker_" + key, gamemaker_convert.LACKS[key][1]))
        if text := self._memory_text(gamemaker_convert.memory_need_mb(gdir)):
            rep.issues.append(Issue(Severity.WARNING, "gamemaker_memory", text))
        return rep

    @staticmethod
    def _memory_text(need: Optional[tuple[float, float]], ram_mb: Optional[int] = None) -> str:
        """A sentence when the game does not fit every PSP; ram_mb: when it does not fit one with that much."""
        from ..psp_device import GAMEMAKER_ROOM_MB as ROOM
        if need is None or need[1] <= ROOM.get(ram_mb, ROOM[32]):
            return ""
        least, most = need
        if most > ROOM[64]:
            return f"It can need up to {most:.0f} MB of memory. A PSP has at most {ROOM[64]:.0f} MB for it, so it " + \
                ("will probably not start." if least > ROOM[64] else "may stop in the middle.")
        return f"It can need up to {most:.0f} MB of memory. A PSP-1000 has only {ROOM[32]:.0f} MB for it: " + \
            ("use a PSP-2000 or later." if least > ROOM[32] else "it may run out there; a PSP-2000 or later has enough.")

    _record = staticmethod(gamemaker_convert.read_record)

    # ---- PSP side ----------------------------------------------------------------------------
    def engine_eboot(self) -> Path:
        """The shared player: every data format. (A game that brings its own never falls back to it: card_copy_problem.)"""
        return bundled_runtime("gamemaker", EBOOT)

    def game_engine(self, gdir: Path) -> Path:
        return self.player_files_in(gdir).get(EBOOT) or self.engine_eboot()

    def takes_controls(self, gdir: Path) -> bool:
        own = self.player_files_in(gdir).get(EBOOT)
        try:
            return own is None or b"controls.cfg" in own.read_bytes()
        except OSError:
            return True

    def card_copy_problem(self, gdir: Path) -> Optional[str]:
        if not Path(gdir).is_dir():
            return None
        player = self.player_files_in(gdir).get(EBOOT)
        converted = (Path(gdir) / gamemaker_convert.RECORD).is_file()
        if player is None and converted and (Path(gdir) / gamemaker_convert.PAGES).is_file() and (Path(gdir) / DATA).is_file():
            return None
        if player is None or not ((Path(gdir) / DATA).is_file() or data_folder(Path(gdir) / ELSEWHERE)):
            return MISSING
        return None if pbp.intact(player) else DAMAGED

    def card_moves(self, folder: Path) -> dict[str, str]:
        return own_player_moves(folder, self.own_player_names)

    def after_install(self, folder: Path) -> None:
        with contextlib.suppress(OSError):
            (Path(folder) / SAVE_DIR).mkdir(exist_ok=True)      # started from the XMB, the player looks for it

    # ---- saves --------------------------------------------------------------------------------
    def save_files(self, folder: Path, card_root: Optional[Path], rom: str = "") -> list[SaveFile]:
        d = Path(folder) / SAVE_DIR
        return [SaveFile(f"{SAVE_DIR}/{p.relative_to(d).as_posix()}", p) for p in sorted(d.rglob("*"))
                if p.is_file() and not _RUN_FILES.fullmatch(p.name)] if d.is_dir() else []

    def is_user_file(self, rel: str) -> bool:
        low = rel.lower().replace("\\", "/")
        return low.startswith(SAVE_DIR + "/") or ("/" not in low and _RUN_FILES.fullmatch(low) is not None)


GAMEMAKER = GameMakerSystem()
