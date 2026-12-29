"""Is a file or folder there? Only "not found" means no: any other error (an I/O error, a busy disk, no permission) is
raised, since it says nothing about the file. ``Path.exists/is_file/is_dir`` say False then, and what is there gets
replaced, left out or dropped from a list as if it weren't. For questions with such an answer; a size or a picture may
as well be guessed."""
from __future__ import annotations

import errno
import os
import stat as statmod
from pathlib import Path
from typing import Iterator, Optional

from .cardfs import NOT_THERE


def missing(e: OSError) -> bool:
    """The error says the path isn't there (or is a link that leads nowhere)."""
    return isinstance(e, NOT_THERE) or e.errno == errno.ELOOP


def _mode(p) -> int:
    try:
        return os.stat(p).st_mode
    except OSError as e:
        if missing(e):
            return 0
        raise


def exists(p) -> bool:
    return _mode(p) != 0


def is_file(p) -> bool:
    return statmod.S_ISREG(_mode(p))


def is_dir(p) -> bool:
    return statmod.S_ISDIR(_mode(p))


def read_bytes(p) -> Optional[bytes]:
    """The file's content, None when it isn't there."""
    try:
        return Path(p).read_bytes()
    except OSError as e:
        if missing(e):
            return None
        raise


def listdir(p) -> list[str]:
    """Names in the folder, [] when it isn't there."""
    try:
        return sorted(os.listdir(p))
    except OSError as e:
        if missing(e):
            return []
        raise


def files(root) -> Iterator[Path]:
    """Every file under ``root`` (a linked file counts, a linked folder isn't entered); nothing when it isn't there. A
    folder that can't be read raises: ``rglob`` and ``os.walk`` leave its files out without a word."""
    def failed(e: OSError) -> None:
        if not missing(e):
            raise e
    for d, dirs, names in os.walk(root, onerror=failed):
        dirs.sort()
        for n in sorted(names):
            p = Path(d) / n
            if is_file(p):
                yield p
