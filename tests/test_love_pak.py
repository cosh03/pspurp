"""psp_assets.pak: the LÖVE game's small files in one archive (read by pspurp-love native/src/pak.c)."""
import json
import os
import struct
from pathlib import Path

from pspurp.core.systems import love as lovemod


def read_pak(p: Path) -> dict:
    b = p.read_bytes()
    magic, ver, n, ib = struct.unpack_from("<4sIII", b)
    assert magic == b"LPAK" and ver == 1
    out, pos = {}, 16
    for _ in range(n):
        off, ln, nl = struct.unpack_from("<IIH", b, pos)
        name = b[pos + 10:pos + 10 + nl].decode()
        out[name] = b[off:off + ln]
        pos += 10 + nl
    assert pos == 16 + ib
    return out


def game(tmp_path: Path) -> Path:
    gdir = tmp_path / "id" / "game"
    g = gdir / "game"
    (g / "img").mkdir(parents=True)
    (g / "sfx").mkdir()
    (g / "main.lua").write_text("print(1)\n")
    (g / "img" / "a.png").write_bytes(b"\x89PNG small")
    (g / "sfx" / "hit.ogg").write_bytes(b"OggS")
    (g / "sfx" / "hit.mp3").write_bytes(b"ID3 hit")
    (g / "sfx" / "solo.ogg").write_bytes(b"OggS solo")
    (g / "sfx" / "music.mp3").write_bytes(b"\0" * (lovemod.PAK_FILE_MAX + 1))
    (g / "empty.txt").write_bytes(b"")
    return gdir


def test_pak_holds_the_small_files(tmp_path):
    gdir = game(tmp_path)
    p, size, sha = lovemod.ensure_pak(gdir)
    assert p == lovemod.card_dir(gdir) / lovemod.PAK and p.stat().st_size == size
    files = read_pak(p)
    assert files == {"game/main.lua": b"print(1)\n", "game/img/a.png": b"\x89PNG small",
                     "game/sfx/hit.mp3": b"ID3 hit", "game/sfx/solo.ogg": b"OggS solo", "game/empty.txt": b""}
    # the library is never written
    assert not (gdir / lovemod.PAK).exists() and not (gdir / "game" / lovemod.PAK).exists()


def test_pak_rewritten_only_when_a_file_changes(tmp_path):
    gdir = game(tmp_path)
    p, _, sha = lovemod.ensure_pak(gdir)
    t = p.stat().st_mtime_ns
    assert lovemod.ensure_pak(gdir)[2] == sha and p.stat().st_mtime_ns == t
    main = gdir / "game" / "main.lua"
    main.write_text("print(2)\n")
    os.utime(main, ns=(t + 10**9, t + 10**9))
    _, _, sha2 = lovemod.ensure_pak(gdir)
    assert sha2 != sha and read_pak(p)["game/main.lua"] == b"print(2)\n"


def test_pak_takes_the_card_copy(tmp_path):
    gdir = game(tmp_path)
    cd = lovemod.card_dir(gdir)
    small = cd / "game" / "img" / "a.png"
    small.parent.mkdir(parents=True)
    small.write_bytes(b"smaller")
    src = gdir / "game" / "img" / "a.png"
    meta = {"version": lovemod.CARD_VERSION, "files": {"game/img/a.png": {
        "source": lovemod._stamp(src), "card_size": small.stat().st_size, "sha": lovemod.file_sha256(small)}}}
    (cd / lovemod.CARD_META).write_text(json.dumps(meta))
    (cd / lovemod.IMGSIZES).write_text("return {}\n")
    meta["imgsizes"] = {"card_size": (cd / lovemod.IMGSIZES).stat().st_size, "sha": lovemod.file_sha256(cd / lovemod.IMGSIZES)}
    (cd / lovemod.CARD_META).write_text(json.dumps(meta))
    assert read_pak(lovemod.ensure_pak(gdir)[0])["game/img/a.png"] == b"smaller"
    # the sync sends it with the other card files; the card-copy check does not count it
    src_map = lovemod.LOVE.card_sources(gdir)
    assert src_map[lovemod.PAK][0] == cd / lovemod.PAK
    assert lovemod.card_copy_current(gdir)


def test_no_small_files_no_pak(tmp_path):
    gdir = tmp_path / "id" / "game"
    (gdir / "game").mkdir(parents=True)
    assert lovemod.ensure_pak(gdir) is None
    assert lovemod.PAK not in lovemod.LOVE.card_sources(gdir)
