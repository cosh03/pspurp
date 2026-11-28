"""Minimal reader for RPG Maker 2000/2003 LCF files (RPG_RT.ldb / .lmt / Map*.lmu).

Only what RPG Pocket needs: the System block of the database (title/system graphic names),
2000-vs-2003 detection, and a scan for resource names referenced anywhere in the game data.
LCF strings are stored length-prefixed (BER length + bytes), both as database fields and as
event command parameters, so ``ber(len(name)) + name`` is a reliable needle.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional

DB_HEADER = b"LcfDataBase"
MAP_HEADER = b"LcfMapUnit"
TREE_HEADER = b"LcfMapTree"

ENCODINGS = ("cp932", "cp1252", "utf-8")


def read_ber(data: bytes, pos: int) -> tuple[int, int]:
    """Read a BER compressed integer. Returns (value, new_pos)."""
    value = 0
    while True:
        if pos >= len(data):
            raise ValueError("truncated BER integer")
        b = data[pos]
        pos += 1
        value = (value << 7) | (b & 0x7F)
        if not b & 0x80:
            return value, pos


def write_ber(value: int) -> bytes:
    if value < 0:
        raise ValueError("negative BER")
    out = [value & 0x7F]
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(out))


def iter_chunks(data: bytes, pos: int = 0, end: Optional[int] = None) -> Iterator[tuple[int, bytes]]:
    """Iterate (id, payload) chunks of a struct until a 0 terminator or ``end``."""
    end = len(data) if end is None else end
    while pos < end:
        cid, pos = read_ber(data, pos)
        if cid == 0:
            return
        size, pos = read_ber(data, pos)
        if pos + size > end:
            raise ValueError("chunk overruns data")
        yield cid, data[pos:pos + size]
        pos += size


def read_header(data: bytes) -> tuple[bytes, int]:
    n, pos = read_ber(data, 0)
    return data[pos:pos + n], pos + n


def decode_str(raw: bytes) -> str:
    for enc in ENCODINGS:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


@dataclass
class DatabaseInfo:
    is_2003: bool = False
    title_name: str = ""
    gameover_name: str = ""
    system_name: str = ""
    system2_name: str = ""
    frame_name: str = ""
    show_title: bool = True


def read_database(path: Path) -> DatabaseInfo:
    data = Path(path).read_bytes()
    header, pos = read_header(data)
    if header != DB_HEADER:
        raise ValueError(f"{path} is not an RPG Maker database")
    info = DatabaseInfo()
    try:
        for cid, payload in iter_chunks(data, pos):
            if cid in (0x1D, 0x1E, 0x20) and payload:
                info.is_2003 = True
            if cid == 0x16:
                _read_system(payload, info)
    except ValueError:
        pass  # tolerate trailing garbage; keep what we got
    return info


def _read_system(payload: bytes, info: DatabaseInfo) -> None:
    for fid, v in iter_chunks(payload):
        if fid == 0x0A:
            info.is_2003 = True
        elif fid == 0x11:
            info.title_name = decode_str(v)
        elif fid == 0x12:
            info.gameover_name = decode_str(v)
        elif fid == 0x13:
            info.system_name = decode_str(v)
        elif fid == 0x14:
            info.system2_name = decode_str(v)
            info.is_2003 = True
        elif fid == 0x64:
            info.frame_name = decode_str(v)
        elif fid == 0x6F:
            n, _ = read_ber(v, 0)
            info.show_title = bool(n)


def game_data_files(game_dir: Path) -> list[Path]:
    """All LCF files of a game (database, map tree, maps); case-insensitive."""
    out = []
    for p in Path(game_dir).iterdir():
        n = p.name.lower()
        if p.is_file() and (n in ("rpg_rt.ldb", "rpg_rt.lmt") or (n.startswith("map") and n.endswith(".lmu"))):
            out.append(p)
    return sorted(out)


class ReferenceScanner:
    """Answers "does the game data reference resource name X?" by scanning for length-prefixed strings."""

    def __init__(self, blobs: Iterable[bytes]) -> None:
        self._blob = b"\x00".join(b.lower() for b in blobs)

    @classmethod
    def for_game(cls, game_dir: Path) -> "ReferenceScanner":
        return cls(p.read_bytes() for p in game_data_files(game_dir))

    def references(self, name: str) -> bool:
        for enc in ENCODINGS:
            try:
                raw = name.encode(enc).lower()
            except UnicodeEncodeError:
                continue
            if raw and (write_ber(len(raw)) + raw) in self._blob:
                return True
        return False
