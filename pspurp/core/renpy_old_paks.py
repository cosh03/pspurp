"""Earlier conversions of a Ren'Py game, for the sounds its saves name. No Qt.

Saves of builds up to 2026-12-29 call a sound by its number in that build ("aud/0123.mp3"), another one in every
conversion. The converter takes earlier builds (``--old-pak <data.pak>``, newest first) and writes into the new one which
sound each number was. So every conversion that replaces a game gets the ``data.pak`` it replaces, which stays in place
until the new build is there (storage._adopt_import swaps them), and the games/<id>/old-sounds/*.pak of the game.

Those hold what the converter reads of a build, a few hundred bytes per sound: the index, start and checksum of every
numbered sound and what the build itself knew of older ones. One is written when a build goes away (replaced by a
rebuild or a restored backup, or its files removed from this PC) and before a backup without game files. A complete
data.pak put into that folder counts too. A build made with other sound settings has other bytes: for those the note also
holds a print of every sound's wave (550 bytes, an effect's 2.7 KB), made by the converter in the worker; without it
(no ffmpeg, an error) the note is written with the checksums alone, under another name, and made again next time.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import re
import struct
import uuid
from pathlib import Path
from typing import Iterator, Optional

from .errors import Cancelled, PSPURPError

DIR = "old-sounds"                   # in the game's entry
PAK = "data.pak"
OLD_NAMES = "audold.txt"             # in a data.pak: the numbers of the builds before it
SUMS = "audsum.txt"                  # in a note: the SHA-1 of every numbered sound, whole
WAVES = "audwav.bin"                 # in a note: prints of the numbered sounds' waves (the converter's audio_ids.waves)
FULL = "-w.pak"                      # how the name of a note with them ends
SCRIPT = "script.bin"
HEAD = 512                           # of a sound: its first MP3 frame header is in it
MOST = 12                            # earlier builds given to the converter
_NUMBERED = re.compile(r"aud/\d{4,5}\.(mp3|pcm)$")
_FOR: contextvars.ContextVar = contextvars.ContextVar("renpy_old_paks", default=None)


@contextlib.contextmanager
def replacing(entry_dir: Path) -> Iterator[None]:
    """Games converted inside the block take the place of the one in ``entry_dir``."""
    t = _FOR.set(Path(entry_dir))
    try:
        yield
    finally:
        _FOR.reset(t)


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def of_entry(entry_dir: Path) -> list[Path]:
    """The game's build in the library, then the earlier ones, newest first."""
    entry = Path(entry_dir)
    kept = sorted((p for p in (entry / DIR).glob("*.pak") if p.is_file()), key=lambda p: (-_mtime(p), p.name))
    return ([entry / "game" / PAK] if (entry / "game" / PAK).is_file() else []) + kept


def current() -> list[Path]:
    """The builds the conversion running now replaces ([]: a game added for the first time)."""
    entry = _FOR.get()
    return of_entry(entry) if entry is not None else []


def usable(paks) -> list[tuple[Path, str]]:
    """(absolute path, sha256) of the ones that are a data.pak and can be read, each content once."""
    out: list[tuple[Path, str]] = []
    for p in paks:
        h = hashlib.sha256()
        try:
            with open(p, "rb") as f:
                if f.read(4) not in (b"RPK1", b"RPK2"):
                    continue
                f.seek(0)
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
        except OSError:
            continue
        if all(h.hexdigest() != s for _p, s in out):
            out.append((Path(p).resolve(), h.hexdigest()))
    return out[:MOST]


def _entries(f) -> dict[str, tuple[int, int]]:
    head = f.read(12)
    if len(head) < 12 or head[:4] not in (b"RPK1", b"RPK2"):
        raise ValueError("not a data.pak")
    n, size = struct.unpack_from("<II", head, 4)
    if size > os.fstat(f.fileno()).st_size:
        raise ValueError("damaged index")
    f.seek(16 if head[:4] == b"RPK2" else 12)
    idx, pos, out = f.read(size), 0, {}
    for _ in range(n):
        (ln,) = struct.unpack_from("<H", idx, pos)
        out[idx[pos + 2:pos + 2 + ln].decode("utf-8")] = struct.unpack_from("<II", idx, pos + 2 + ln)
        pos += 10 + ln
    return out


def _name(f, ents: dict[str, tuple[int, int]]) -> str:
    """Of a build's note: the build and a checksum of its index and list, "" when it needs none."""
    if OLD_NAMES not in ents and not any(_NUMBERED.match(n) for n in ents):
        return ""
    h = hashlib.sha256(repr(sorted(ents.items())).encode())
    if OLD_NAMES in ents:
        f.seek(ents[OLD_NAMES][0])
        h.update(f.read(ents[OLD_NAMES][1]))
    return f"{DIR}/{ents[SCRIPT][1]}-{h.hexdigest()[:8]}.pak"


def _waves(pak: Path, cancel) -> bytes:
    """The prints of a build's sounds, b"" when they can't be made (the note does without)."""
    from .renpy_convert import sound_waves
    try:
        return sound_waves(pak, cancel)
    except Cancelled:
        raise
    except (OSError, PSPURPError):
        return b""


def note(entry_dir: Path, new_only: bool = False, cancel=None, prints: bool = True) -> dict[str, bytes]:
    """What saves made with the game's build here need, as {file in the entry: content}: old-sounds/<build>.pak. {}:
    nothing to keep (no build, one that can't be read, or without numbered sounds and older builds; ``new_only``: also
    when it is there already). The ``prints`` take a minute or more for a game with a thousand sounds: not on the UI
    thread. Raises Cancelled."""
    try:
        f = open(Path(entry_dir) / "game" / PAK, "rb")
    except OSError:
        return {}
    with f:
        try:
            ents = _entries(f)
            rel = _name(f, ents)
            full = rel[:-len(".pak")] + FULL
            if not rel or (new_only and (Path(entry_dir) / full).is_file()):
                return {}
            if (not prints or not any(_NUMBERED.match(n) for n in ents)) and new_only and (Path(entry_dir) / rel).is_file():
                return {}                          # (it gets no prints now)
            parts, sums = [(SCRIPT, ents[SCRIPT][1], b"")], ""         # a build is told by the length of its script
            for n, (off, size) in ents.items():
                if _NUMBERED.match(n):
                    f.seek(off)
                    h, left, head = hashlib.sha1(), size, b""
                    while left:
                        b = f.read(min(left, 1 << 20))
                        if not b:
                            raise ValueError("cut short")
                        head = head or b[:HEAD]
                        h.update(b)
                        left -= len(b)
                    parts.append((n, size, head))
                    sums += f"{n} {h.hexdigest()}\n"
            if sums:
                parts.append((SUMS, len(sums), sums.encode()))
                waves = _waves(Path(entry_dir) / "game" / PAK, cancel) if prints else b""
                if waves:
                    parts.append((WAVES, len(waves), waves))
                    rel = full
                elif (Path(entry_dir) / full).is_file() or (new_only and (Path(entry_dir) / rel).is_file()):
                    return {}                      # what is there says as much or more
            if OLD_NAMES in ents:
                f.seek(ents[OLD_NAMES][0])
                parts.append((OLD_NAMES, ents[OLD_NAMES][1], f.read(ents[OLD_NAMES][1])))
        except (OSError, ValueError, KeyError, struct.error):     # a damaged one must not stop its repair
            return {}
    at = 12 + sum(10 + len(n.encode()) for n, _s, _d in parts)
    idx = b""
    for n, size, data in parts:                    # real sizes in the index: the converter compares them
        name = n.encode()
        idx += struct.pack("<H", len(name)) + name + struct.pack("<II", at, size)
        at += len(data)
    blob = struct.pack("<4sII", b"RPK1", len(parts), len(idx)) + idx + b"".join(d for _n, _s, d in parts)
    return {rel: blob}


def write(entry_dir: Path, notes: dict[str, bytes]) -> None:
    """Put :func:`note`'s files into an entry. OSError: not written."""
    for rel, blob in notes.items():
        dst = Path(entry_dir) / rel
        dst.parent.mkdir(exist_ok=True)            # (the entry itself is there, or the game is gone)
        tmp = dst.with_name(f"{dst.name}.{uuid.uuid4().hex[:8]}.part")
        try:
            tmp.write_bytes(blob)
            os.replace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)
        if rel.endswith(FULL):                     # the same build's note without the prints
            dst.with_name(dst.name[:-len(FULL)] + ".pak").unlink(missing_ok=True)


def drop_cached(entry_dir: Path) -> None:
    """The converter cache's hard link to the game's build goes: with it, removing the game's files frees no room."""
    from .renpy_convert import cache_root
    pak = Path(entry_dir) / "game" / PAK
    for p in cache_root().glob(f"*/{PAK}"):
        try:
            if p.samefile(pak):
                p.unlink()
        except OSError:
            continue


def keep(entry_dir: Path, cancel=None, prints: bool = True) -> None:
    """The build stays here, but its note is wanted in the entry (a backup without game files). Best effort."""
    try:
        write(entry_dir, note(entry_dir, new_only=True, cancel=cancel, prints=prints))
    except OSError:
        pass
