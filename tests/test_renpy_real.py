"""Ren'Py end to end on a real free game (offline): Syrup and the Ultimate Sweet (NomnomNami, non-romance; the
Android build, every path "x-" prefixed) from the local renpy-study copy, skipped when absent. Checks the
app-facing API of the pinned converter: check() verdict, convert() → RPK2 data.pak holding script.bin v2,
screens.bin, the font atlas, textures and MP3s. Slow-ish (real image/audio conversion)."""
import json
import os
import struct
from pathlib import Path

import pytest

from conftest import HAS_FFMPEG
from pspurp.core import import_game, renpy_convert as RC
from pspurp.core.systems import renpy as R

SYRUP = Path(os.environ.get("PSPURP_RENPY_SYRUP") or Path.home() / "renpy-study" / "games" / "syrup")
pytestmark = [pytest.mark.skipif(not (SYRUP / "game").is_dir(), reason="local Syrup copy not present"),
              pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")]


def pak_members(pak: Path) -> dict:
    with open(pak, "rb") as f:
        magic, n, idx_len, ver = struct.unpack("<4sIII", f.read(16))
        assert (magic, ver) == (b"RPK2", 2)
        out, idx = {}, f.read(idx_len)
        pos = 0
        for _ in range(n):
            (ln,) = struct.unpack_from("<H", idx, pos)
            name = idx[pos + 2:pos + 2 + ln].decode()
            off, size = struct.unpack_from("<II", idx, pos + 2 + ln)
            out[name] = (off, size)
            pos += 2 + ln + 8
        return out


def test_syrup_imports_end_to_end(lib):
    R.set_enabled(True)
    try:
        chk = RC.check(SYRUP)
        assert chk.verdict == "FULL" and chk.ok and chk.analyzer == RC.analyzer_version()
        rec = import_game(SYRUP, lib)
    finally:
        R.set_enabled(None)
    assert rec.system == "renpy" and rec.rom == "data.pak" and "Syrup" in rec.title
    gdir = lib.game_dir(rec.id)
    info = json.loads((gdir / RC.INFO_FILE).read_text())
    assert info["check"]["verdict"] == "FULL" and info["check"]["codes"] == []
    assert info["convert"]["converter"] == RC.converter_version() and info["convert"]["statements"] > 1000
    assert info["convert"]["compiled"] / info["convert"]["statements"] > 0.95
    m = pak_members(gdir / "data.pak")
    assert {"script.bin", "font.bin", "screens.bin"} <= set(m)
    assert any(n.endswith(".tex") for n in m) and any(n.endswith(".mp3") for n in m)
    with open(gdir / "data.pak", "rb") as f:
        f.seek(m["script.bin"][0])
        magic, version = struct.unpack("<4sI", f.read(8))
    assert (magic, version) == (b"RVN1", 2)
    assert (gdir / "title.png").is_file()
    assert (gdir / "data.pak").stat().st_size < 40 * 1024 * 1024
