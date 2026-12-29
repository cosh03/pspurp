"""From the exe to data.win: the reader, the project, then gmxtool (psp/tools/gmx-compiler) as a program of its own."""
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field

from . import gm7assets, gm7exe, gm8assets, gm8exe
from .stream import Budget, FormatError
from .to_gmx import Converter, summary

MAX_EXE = 1 << 30
PROGRESS = re.compile(r"progress (\d{1,3}) (.*)")
READ, PROJECT = 0.1, 0.45  # where these parts end; the rest is gmxtool's


class Cancelled(Exception):
    pass


@dataclass
class Converted:
    data_win: str
    gm_version: int  # 600, 700, 800 or 810
    included: list = field(default_factory=list)  # names of the game's own files, beside data.win
    warnings: list = field(default_factory=list)
    code_errors: list = field(default_factory=list)  # code that does not compile: a message in the player's log instead
    counts: dict = field(default_factory=dict)


def read_exe(data, step=None):
    """The bytes of an exe -> the game's resources (gm7assets.read_game). step() is called while it works."""
    if data[:2] != b"MZ":
        raise FormatError("not a Windows program (no MZ header)")
    newer = gm8exe.open_exe(data, step)
    return gm8assets.read_game(*newer) if newer else gm7assets.read_game(*gm7exe.open_exe(data, step))


def is_gamemaker_exe(path, step=None):
    """600, 700, 800, 810, or None: no GameMaker 6 to 8 program. Reads the file, takes nothing apart."""
    data = load(path)
    if data[:2] != b"MZ":
        return None
    tick = Budget(len(data), step).tick
    try:
        return gm7exe.find_game(data, tick)[1]
    except FormatError:
        newer = gm8exe.find_start(data, tick)
        return newer[0] if newer else None


def load(path):
    if os.path.getsize(path) > MAX_EXE:
        raise FormatError("the program is larger than 1 GB")
    with open(path, "rb") as f:
        return f.read(MAX_EXE)


def convert_exe(exe, out_dir, tool, progress=None, cancel=None, timeout=3600, largest_picture=512):
    """The game in `exe` as out_dir/data.win, its own files beside it -> Converted.

    tool: path of gmxtool, or a list (a command and its first arguments). progress(share from 0 to 1, text).
    cancel(): true, or an exception of its own, stops the work.
    largest_picture: longer pictures are stored smaller. 512 for a data.win the player gets as it is; 2048 when its pages are
    made anew afterwards (large pictures in pieces).
    FormatError: a message for the user. Cancelled: cancel() said so. After either there is no data.win.
    """
    def stop():
        if cancel and cancel():
            raise Cancelled()

    def step(share, text):
        stop()
        if progress:
            progress(share, text)

    exe, out_dir = os.path.abspath(exe), os.path.abspath(out_dir)
    command = [os.fspath(tool)] if isinstance(tool, (str, os.PathLike)) else [os.fspath(part) for part in tool]
    target = os.path.join(out_dir, "data.win")
    os.makedirs(out_dir, exist_ok=True)
    if os.path.exists(target):
        os.remove(target)
    step(0, "Reading the program")
    game = read_exe(load(exe), stop)
    step(READ, "Pictures, sounds and scripts")
    result = Converted(target, game.gm_version, counts=summary(game))
    work = tempfile.mkdtemp(prefix=".gmx-", dir=out_dir)
    try:
        converter = Converter(game, work, lambda share, text: step(READ + (PROJECT - READ) * share, text), largest_picture, stop)
        converter.project("game")
        result.counts["pages"] = len(converter.atlas.pages)
        result.warnings = converter.warnings
        made = os.path.join(work, "data.win")
        result.warnings += run_tool(command + [work, made], lambda share, text: step(PROJECT + (1 - PROJECT) * share, text), timeout)
        with open(made + ".errors.txt", encoding="utf-8") as f:
            result.code_errors = f.read().splitlines()
        own = tempfile.mkdtemp(dir=work)
        for name in converter.included(own):
            if os.path.lexists(os.path.join(out_dir, name)) or name.lower().startswith("data.win"):
                result.warnings.append(f"included file {name}: something else has this name, left out")
                continue
            os.replace(os.path.join(own, name), os.path.join(out_dir, name))
            result.included.append(name)
        os.replace(made, target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if progress:
        progress(1.0, "Done")
    return result


def run_tool(command, step, timeout):
    """gmxtool, its progress lines handed on. -> its warnings"""
    hidden = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **hidden)
    except OSError as e:
        raise FormatError(f"the converter for GameMaker 6 to 8 does not start: {e.strerror or e}") from None
    lines = queue.Queue()

    def pump():
        for raw in process.stdout:
            lines.put(raw.decode("utf-8", "replace").rstrip())
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    share, text, warnings, said, end = 0.0, "Compiling", [], [], time.monotonic() + timeout
    try:
        while True:
            step(share, text)  # also while nothing is said: somebody may want to stop
            if time.monotonic() > end:
                raise FormatError("the conversion takes too long")
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            if found := PROGRESS.fullmatch(line):
                share, text = min(int(found[1]), 100) / 100, found[2]
            elif line.startswith("warning: "):
                if not re.match(r"warning: \w+ free_[a-z]+_\d+ ", line):  # an empty place among the ids, to_gmx.name_everything
                    warnings.append(line[9:])
            elif line:
                said = (said + [line])[-20:]
        code = process.wait()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
    if code:
        errors = [line[7:] for line in said if line.startswith("error: ")]
        raise FormatError(errors[-1] if errors else f"the converter stopped (code {code}) {said[-1] if said else ''}".rstrip())
    return warnings
