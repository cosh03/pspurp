"""AnyAscii 0.3.3 (Unicode to ASCII transliteration), vendored: https://github.com/anyascii/anyascii, ISC licence
(LICENSE next to this file). Changed for PSPURP: the 641 per-block data files of the wheel's ``anyascii/_data`` are
packed unchanged (raw-deflate blobs, stored) into ``blocks.zip``, read from this directory instead of
``importlib.resources`` so the frozen app needs only one data file."""

import threading
import zipfile
from pathlib import Path
from sys import intern
from zlib import MAX_WBITS, decompress

__version__ = "0.3.3"

_DATA = Path(__file__).resolve().parent / "blocks.zip"
_blocks: dict = {}
_lock = threading.Lock()


def _block(num: int) -> tuple:
    try:
        return _blocks[num]
    except KeyError:
        pass
    with _lock:
        if num not in _blocks:
            try:
                with zipfile.ZipFile(_DATA) as z:
                    b = z.read("%03x" % num)
                _blocks[num] = tuple(map(intern, decompress(b, -MAX_WBITS).decode("ascii").split("\t")))
            except (KeyError, OSError):
                _blocks[num] = ()
        return _blocks[num]


def anyascii(string: str) -> str:
    """Transliterate a string into ASCII."""
    if string.isascii():
        return string
    result = []
    for char in string:
        cp = ord(char)
        if cp <= 0x7F:
            result.append(char)
            continue
        block = _block(cp >> 8)
        lo = cp & 0xFF
        if len(block) > lo:
            result.append(block[lo])
    return "".join(result)
