#!/usr/bin/env python3
"""The data.win inside a one-file GameMaker exe or an installer. The exe is only read, never run.

    find_datawin(exe, out_dir, seven_zip) -> Found, or None (then it may be a GameMaker 5 to 8 program: gm_exe)
    look(exe) -> what is in it, without unpacking

What GameMaker Studio's own exports and usual installers look like:
  - the data.win itself in the exe's resources (the runner loads it from there): copied out
  - a cabinet, a 7z archive or a zip in the exe, or an NSIS installer: unpacked with 7-Zip (seven_zip: path of 7zz / 7z.exe)
  - an installer around such an exe: one more step inside
The files beside the data.win (sounds, audiogroups, the game's own files) come along, programs do not.

python3 -I find_datawin.py EXE [OUT_DIR SEVEN_ZIP]"""
import mmap
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from bisect import bisect_right
from dataclasses import dataclass, field

MAX_EXE = 4 << 30
MAX_UNPACKED = 8 << 30
MAX_FILES = 50000
MAX_CHUNKS = 200
MAX_HITS = 8  # archives looked into per exe
MAX_SIGNS = 4096  # places that look like one; a real program has a few
WINDOW = 1 << 26
MAX_DEPTH = 2  # installer, one-file exe, its archive
MAX_UNPACKS = 20  # in all
TIMEOUT = 1800

SIGNS = re.compile(rb"FORM....GEN8|MSCF\0\0\0\0|7z\xbc\xaf\x27\x1c\0|\xef\xbe\xad\xdeNullsoftInst|PK\x05\x06|Inno Setup Setup Data", re.S)
GAME_NAMES = ("data.win", "game.win", "game.unx", "game.ios")
NOT_THE_GAMES = (".exe", ".dll", ".msi", ".pdb")


class SearchError(Exception):
    """A message for the user."""


class Cancelled(Exception):
    pass


@dataclass
class Found:
    data_win: str
    how: str  # embedded, cabinet, 7z, zip, nsis; "nsis > cabinet": one inside the other
    files: list = field(default_factory=list)  # what came along, relative to out_dir


def form_size(data, at):
    """The length of the FORM at `at` when its chunks fill it exactly, else 0."""
    if len(data) - at < 16 or data[at:at + 4] != b"FORM":
        return 0
    size, = struct.unpack_from("<I", data, at + 4)
    end, pos, names = at + 8 + size, at + 8, []
    if end > len(data):
        return 0
    while pos < end:
        if end - pos < 8 or len(names) >= MAX_CHUNKS:
            return 0
        name = data[pos:pos + 4]
        length, = struct.unpack_from("<I", data, pos + 4)
        if not re.fullmatch(rb"[A-Z0-9]{4}", name) or length > end - pos - 8:
            return 0
        names.append(name)
        pos += 8 + length
    return size + 8 if names[:1] == [b"GEN8"] and b"STRG" in names else 0


def cabinet_size(data, at):
    if len(data) - at < 36:
        return 0
    size, zero, first, zero2, version = struct.unpack_from("<IIIIH", data, at + 8)
    return size if not zero | zero2 and version == 0x0103 and 36 <= first < size <= len(data) - at else 0


def seven_zip_size(data, at):
    if len(data) - at < 32:
        return 0
    crc, offset, length, _ = struct.unpack_from("<IQQI", data, at + 8)
    size = 32 + offset + length
    return size if zlib.crc32(data[at + 12:at + 32]) == crc and length and size <= len(data) - at else 0


def zip_start(data, at):
    """(start, size) of the zip whose end record is at `at`"""
    if len(data) - at < 22:
        return 0, 0
    length, offset, comment = struct.unpack_from("<IIH", data, at + 12)
    start = at - length - offset
    end = at + 22 + comment
    if start < 0 or end > len(data) or not length or data[start:start + 4] != b"PK\x03\x04" or data[at - length:at - length + 4] != b"PK\x01\x02":
        return 0, 0
    return start, end - start


def signs(data, step):
    """(place, sign), looked for in pieces: a program can have 4 GB, and somebody may want to stop"""
    for at in range(0, len(data), WINDOW):
        step()
        for m in SIGNS.finditer(data, at, min(at + WINDOW + 64, len(data))):
            if m.start() < at + WINDOW:
                yield m.start(), m.group()


def scan(data, step=lambda: None):
    """[(kind, start, size)]; first the FORMs that lie in no archive (stored in one: the archive has the other files), then what holds most"""
    found = {}  # in the order they were seen
    for n, (at, sign) in enumerate(signs(data, step)):
        if n == MAX_SIGNS:
            break
        if n % 100 == 0:
            step()
        if sign[:4] == b"FORM":
            hit = "embedded", at, form_size(data, at)
        elif sign[:4] == b"MSCF":
            hit = "cabinet", at, cabinet_size(data, at)
        elif sign[:2] == b"7z":
            hit = "7z", at, seven_zip_size(data, at)
        elif sign[:2] == b"PK":
            hit = "zip", *zip_start(data, at)
        elif sign[:4] == b"Inno":
            hit = "inno", 0, len(data)
        else:
            hit = "nsis", 0, len(data)  # 7-Zip wants to see the whole installer
        if hit[2]:
            found[hit] = True
    # how far the archives reach that begin here or before
    starts, ends = [], []
    for start, end in sorted((start, start + size) for kind, start, size in found if kind != "embedded"):
        starts.append(start)
        ends.append(max(end, ends[-1] if ends else 0))

    def order(hit):
        kind, at, size = hit
        before = bisect_right(starts, at)
        packed = before > 0 and at + size <= ends[before - 1]
        return {"embedded": 2 if packed else 0, "inno": 3}.get(kind, 1), -size
    return sorted(found, key=order)[:MAX_HITS]


class Mapped:
    """The bytes of a file without holding all of them."""

    def __init__(self, path):
        self.file = open(path, "rb")
        try:
            size = os.fstat(self.file.fileno()).st_size
            if size > MAX_EXE:
                raise SearchError("the program is larger than 4 GB")
            self.data = mmap.mmap(self.file.fileno(), 0, access=mmap.ACCESS_READ) if size else b""
        except BaseException:
            self.file.close()
            raise

    def __enter__(self):
        return self.data

    def __exit__(self, *_):
        if self.data:
            self.data.close()
        self.file.close()


def look(exe, step=lambda: None):
    """[(kind, start, size)] of what an exe holds: embedded, cabinet, 7z, zip, nsis, inno. [] for other files."""
    with Mapped(exe) as data:
        return scan(data, step) if data[:2] == b"MZ" else []


def copy_range(data, start, size, target, step):
    with open(target, "wb") as f:
        for at in range(start, start + size, 1 << 22):
            step()
            f.write(data[at:min(at + (1 << 22), start + size)])


def run(command, step, folder=None):
    """7-Zip's exit code and output. Stops it when step() raises, when it takes too long or fills the disk."""
    hidden = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    with tempfile.TemporaryFile() as out:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **hidden)
        except OSError as e:
            raise SearchError(f"7-Zip does not start: {e.strerror or e}") from None
        end, measure = time.monotonic() + TIMEOUT, time.monotonic() + 5
        try:
            while True:
                try:
                    code = process.wait(0.2)
                    break
                except subprocess.TimeoutExpired:
                    step()
                now = time.monotonic()
                if now > end:
                    raise SearchError("unpacking takes too long")
                if folder and now > measure:
                    measure = now + 5
                    check_size(folder)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        out.seek(0)
        return code, out.read(1 << 24).decode("utf-8", "replace")


def check_size(folder):
    size = count = 0
    for _, _, names, sizes in walk(folder):
        size, count = size + sum(sizes), count + len(names)
        if size > MAX_UNPACKED or count > MAX_FILES:
            raise SearchError("the archive in this program is too large")


def walk(folder):
    """(path, folder names, plain files, their sizes) of a folder; links and anything else are not followed or named."""
    todo = [folder]
    while todo:
        here = todo.pop()
        folders, files, sizes = [], [], []
        try:
            entries = sorted(os.scandir(here), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            try:
                info = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode) and not getattr(e, "is_junction", bool)():
                folders.append(e.name)
                todo.append(e.path)
            elif stat.S_ISREG(info.st_mode):
                files.append(e.name)
                sizes.append(info.st_size)
        yield here, folders, files, sizes


def unpack(seven_zip, archive, kind, folder, step):
    """Does 7-Zip get files out of it? Sizes are asked for first."""
    kinds = {"cabinet": "cab", "nsis": "nsis"}
    options = ["-t" + kinds.get(kind, kind), "-p", "-y", "-bd", "-sccUTF-8"]
    code, text = run([seven_zip, "l", "-slt", *options, "--", archive], step)
    sizes = [int(n) for n in re.findall(r"^Size = (\d+)\r?$", text, re.M)]
    if code > 1 or len(sizes) > MAX_FILES:
        return False
    if sum(sizes) > MAX_UNPACKED or sum(sizes) > shutil.disk_usage(folder).free:
        raise SearchError("there is not enough room to unpack this program")
    code, _ = run([seven_zip, "x", *options, "-o" + folder, "--", archive], step, folder)
    check_size(folder)
    return code <= 1 or any(names for _, _, names, _ in walk(folder))


def is_game_file(path):
    with Mapped(path) as data:
        return form_size(data, 0) > 0


def game_file(folder):
    """(folder, name) of the game's data file among unpacked files: the usual names first, then the least deep, then the largest."""
    found = []
    for here, _, names, sizes in walk(folder):
        for name, size in zip(names, sizes):
            if name.lower() in GAME_NAMES or name.lower().endswith(".win"):
                depth = os.path.relpath(here, folder).count(os.sep)
                found.append((name.lower() not in GAME_NAMES, depth, -size, here, name))
    for _, _, _, here, name in sorted(found):
        if is_game_file(os.path.join(here, name)):
            return here, name
    return None


def take_along(source, name, out_dir):
    """The data file as out_dir/data.win and the rest of its folder without programs. -> the names of the rest"""
    files = []
    for here, _, names, _ in list(walk(source)):
        relative = os.path.relpath(here, source)
        parts = [] if relative == "." else relative.split(os.sep)
        if any(p.startswith("$") for p in parts):  # an installer's own folders
            continue
        for n in names:
            path = os.path.join(here, n)
            if path == os.path.join(source, name) or n.lower().endswith(NOT_THE_GAMES) or not parts and n.lower() == "data.win":
                continue
            target = os.path.join(out_dir, *parts, n)
            if os.path.lexists(target):
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.replace(path, target)
            files.append("/".join([*parts, n]))
    os.replace(os.path.join(source, name), os.path.join(out_dir, "data.win"))
    return sorted(files)


def search(exe, work, out_dir, seven_zip, step, unpacked, depth=0):
    """unpacked: a list all depths share, the archives tried so far"""
    with Mapped(exe) as data:
        if data[:2] != b"MZ":
            return None
        hits = scan(data, step)
        for kind, start, size in hits:
            step()
            if kind == "embedded":
                part = os.path.join(work, "data.win")
                copy_range(data, start, size, part, step)
                os.replace(part, os.path.join(out_dir, "data.win"))
                return Found(os.path.join(out_dir, "data.win"), kind)
            if kind == "inno":
                if depth == 0 and len(hits) == 1:
                    raise SearchError("this is an Inno Setup installer: install the game on a PC, then add its folder")
                continue
            if not seven_zip:
                if any(k == "embedded" for k, _, _ in hits):
                    continue
                raise SearchError("7-Zip is needed to unpack this program")
            if len(unpacked) >= MAX_UNPACKS:
                return None
            folder = os.path.join(work, str(len(unpacked)))
            unpacked.append(folder)
            os.mkdir(folder)
            archive = exe
            if (start, size) != (0, len(data)):
                archive = folder + ".bin"
                copy_range(data, start, size, archive, step)
            if unpack(seven_zip, archive, kind, folder, step):
                if archive != exe:
                    os.remove(archive)
                if place := game_file(folder):
                    return Found(os.path.join(out_dir, "data.win"), kind, take_along(*place, out_dir))
                if depth < MAX_DEPTH:
                    inner = [(-size, os.path.join(here, n)) for here, _, names, sizes in walk(folder)
                             for n, size in zip(names, sizes) if n.lower().endswith(".exe")]
                    for _, path in sorted(inner)[:4]:
                        if found := search(path, work, out_dir, seven_zip, step, unpacked, depth + 1):
                            found.how = f"{kind} > {found.how}"
                            here, own = os.path.split(path)
                            if found.how.endswith("embedded"):  # what lies beside the one-file exe belongs to it
                                found.files += beside(here, own, out_dir)
                            return found
            shutil.rmtree(folder, ignore_errors=True)
    return None


def beside(folder, exe, out_dir):
    """take_along for a data.win that came out of `exe`"""
    marker = os.path.join(folder, exe + ".data")
    os.replace(os.path.join(out_dir, "data.win"), marker)
    return take_along(folder, exe + ".data", out_dir)


def find_datawin(exe, out_dir, seven_zip=None, cancel=None):
    """The game in `exe` as out_dir/data.win with the files that belong to it, or None: there is none.

    out_dir should be new: files that are there already stay as they are. cancel(): true, or an exception of its own, stops it.
    SearchError: a message for the user. Cancelled: cancel() said so.
    """
    def step():
        if cancel and cancel():
            raise Cancelled()

    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".unpack-", dir=out_dir)
    try:
        return search(os.path.abspath(exe), work, out_dir, os.fspath(seven_zip) if seven_zip else None, step, [])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv):
    if len(argv) not in (2, 4):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if len(argv) == 2:
            for kind, start, size in look(argv[1]):
                print(kind, start, size)
            return 0
        found = find_datawin(*argv[1:])
        print(f"{found.how}: {found.data_win} and {len(found.files)} files" if found else "no data.win in it")
        return 0 if found else 3
    except (SearchError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
