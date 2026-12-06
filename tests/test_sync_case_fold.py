"""Sync to a FAT memory stick: names that differ only in case, and "already exists" on a file sent as new."""
from __future__ import annotations

import os
from pathlib import Path

from pspurp.core import psplink_transfer as pt
from pspurp.core import sync
from pspurp.core.psplink_fake import FakePsp


def test_fold_case_keeps_one_per_fat_name() -> None:
    files = {"Sound/Absorb1.wav": 1, "Sound/absorb1.wav": 2, "sound/ABSORB1.WAV": 3, "Sound/b.wav": 4}
    kept, dropped = sync.fold_case(files)
    assert kept == {"Sound/Absorb1.wav": 1, "Sound/b.wav": 4}
    assert sorted(dropped) == ["Sound/absorb1.wav", "sound/ABSORB1.WAV"]
    same = {"a": 1, "b": 2}
    assert sync.fold_case(same) == (same, [])


def test_damaged_files_ignores_the_case_twin(tmp_path: Path) -> None:
    g = tmp_path / "g"
    (g / "Sound").mkdir(parents=True)
    (g / "Sound" / "Absorb1.wav").write_bytes(b"x" * 10)   # the card holds one of the pair
    cg = sync.CardGame("id", "t", g, {"files": {"Sound/Absorb1.wav": [10, ""], "Sound/absorb1.wav": [20, ""]}})
    assert sync.damaged_files(cg) == []


def test_new_file_that_exists_after_all_is_replaced(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    fake.real_eexist = True
    src = tmp_path / "a.bin"
    src.write_bytes(os.urandom(5000))
    dest = "ms0:/PSP/GAME/PSPURP/games/g1/a.bin"
    lp = fake.local(dest)
    lp.parent.mkdir(parents=True)
    lp.write_bytes(b"old")
    t = pt.PspTransfer.connect(fake.connector)
    real = t._lookup
    calls = []

    def blind_once(paths):            # the first look misses it (as FAT matching another case of the name)
        calls.append(1)
        out = real(paths)
        return {p: (None if len(calls) == 1 else e) for p, e in out.items()}

    t._lookup = blind_once
    r = t.push_batch([pt.PushItem(src, dest)], set_mtime=False)
    assert [f.status for f in r.files] == ["ok"], r.files
    assert lp.read_bytes() == src.read_bytes()
    t.close(sync=False)
