"""Archive extraction incl. self-extracting .exe payload sniffing and the pure-Python LZH decoder."""
import io
import shutil
import subprocess
import zipfile
from pathlib import Path

import py7zr
import pytest

from conftest import PSP_EASYRPG, make_game, rar4_stored
from pspurp.core import archives, detect, lzh
from pspurp.core.archives import ArchiveKind
from pspurp.core.errors import ArchiveError

MZ_STUB = b"MZ" + b"\x90" * 4000  # fake installer code; never executed


def _zip_game(src: Path, out: Path) -> Path:
    with zipfile.ZipFile(out, "w") as z:
        for p in src.rglob("*"):
            z.write(p, Path("Tiny Quest") / p.relative_to(src))
    return out


def test_zip(tmp_path, game_dir):
    z = _zip_game(game_dir, tmp_path / "g.zip")
    assert archives.sniff(z) == ArchiveKind.ZIP
    out = archives.extract(z, tmp_path / "out")
    assert detect.detect_game(out).title == "Tiny Quest"


def test_zip_path_traversal_is_contained(tmp_path):
    z = tmp_path / "evil.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("../../evil.txt", "x")
        zf.writestr("/abs/evil2.txt", "x")
        zf.writestr("C:/win/evil3.txt", "x")
        zf.writestr("ok/fine.txt", "x")
    out = archives.extract(z, tmp_path / "out")
    assert (out / "ok" / "fine.txt").exists()
    assert not (tmp_path / "evil.txt").exists() and not (tmp_path.parent / "evil.txt").exists()
    for p in out.rglob("*"):
        assert out in p.parents


def test_zip_cp932_names(tmp_path):
    z = tmp_path / "jp.zip"
    name = "ゲーム/Music/戦闘.wav"
    raw = name.encode("cp932")  # legacy Japanese zip: Shift-JIS names, no UTF-8 flag
    placeholder = b"x" * len(raw)
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(placeholder.decode(), b"RIFF")
    z.write_bytes(z.read_bytes().replace(placeholder, raw))
    out = archives.extract(z, tmp_path / "out")
    assert (out / "ゲーム" / "Music" / "戦闘.wav").exists()


def test_7z(tmp_path, game_dir):
    a = tmp_path / "g.7z"
    with py7zr.SevenZipFile(a, "w") as z:
        z.writeall(game_dir, "Tiny Quest")
    assert archives.sniff(a) == ArchiveKind.SEVENZ
    out = archives.extract(a, tmp_path / "out")
    assert detect.detect_game(out).title == "Tiny Quest"


def test_rar_stored(tmp_path):
    r = tmp_path / "g.rar"
    r.write_bytes(rar4_stored({"Game/hello.txt": b"hello rar"}))
    assert archives.sniff(r) == ArchiveKind.RAR
    out = archives.extract(r, tmp_path / "out")
    assert (out / "Game" / "hello.txt").read_bytes() == b"hello rar"


def test_lzh_stored_pure_python(tmp_path):
    a = tmp_path / "g.lzh"
    lzh.write_stored(a, {"Game/RPG_RT.ini": b"[RPG_RT]\r\nGameTitle=L\r\n", "Game/Music/a.mid": b"MThd"})
    assert archives.sniff(a) == ArchiveKind.LZH
    n = lzh.extract(a, tmp_path / "out")
    assert n == 2 and (tmp_path / "out" / "Game" / "Music" / "a.mid").read_bytes() == b"MThd"
    out = archives.extract(a, tmp_path / "out2")
    assert (out / "Game" / "RPG_RT.ini").exists()


def test_lzh_crc_mismatch(tmp_path):
    a = tmp_path / "bad.lzh"
    lzh.write_stored(a, {"x.txt": b"hello"})
    data = bytearray(a.read_bytes())
    data[-2] ^= 0xFF  # corrupt the payload
    a.write_bytes(bytes(data))
    with pytest.raises(lzh.LzhError):
        lzh.extract(a, tmp_path / "o")


def test_sfx_exe_with_zip_payload(tmp_path, game_dir):
    z = _zip_game(game_dir, tmp_path / "g.zip")
    exe = tmp_path / "Setup.exe"
    exe.write_bytes(MZ_STUB + z.read_bytes())
    assert archives.sniff(exe) == ArchiveKind.EXE
    out = archives.extract(exe, tmp_path / "out")
    assert detect.detect_game(out).title == "Tiny Quest"


def test_sfx_exe_with_7z_payload(tmp_path, game_dir, monkeypatch):
    monkeypatch.setattr(archives.paths, "find_7z", lambda: None)  # prove py7zr path works alone
    a = tmp_path / "g.7z"
    with py7zr.SevenZipFile(a, "w") as z:
        z.writeall(game_dir, "Tiny Quest")
    exe = tmp_path / "Setup.exe"
    exe.write_bytes(MZ_STUB + a.read_bytes())
    out = archives.extract(exe, tmp_path / "out")
    assert detect.detect_game(out).title == "Tiny Quest"


def test_sfx_exe_with_lzh_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(archives.paths, "find_7z", lambda: None)
    a = tmp_path / "g.lzh"
    lzh.write_stored(a, {"G/file.txt": b"payload"})
    exe = tmp_path / "Setup.exe"
    exe.write_bytes(MZ_STUB + a.read_bytes())
    out = archives.extract(exe, tmp_path / "out")
    assert (out / "G" / "file.txt").read_bytes() == b"payload"


def test_sfx_exe_with_rar_payload(tmp_path):
    exe = tmp_path / "Setup.exe"
    exe.write_bytes(MZ_STUB + rar4_stored({"G/r.txt": b"rar inside"}))
    out = archives.extract(exe, tmp_path / "out")
    assert (out / "G" / "r.txt").read_bytes() == b"rar inside"


def test_exe_without_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(archives.paths, "find_7z", lambda: None)
    exe = tmp_path / "Setup.exe"
    exe.write_bytes(MZ_STUB)
    with pytest.raises(ArchiveError) as e:
        archives.extract(exe, tmp_path / "out")
    assert "install the game normally" in str(e.value)


def test_unknown_file(tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("hello")
    with pytest.raises(ArchiveError):
        archives.extract(f, tmp_path / "o")


def test_cancel_extract(tmp_path, game_dir):
    from pspurp.core.errors import Cancelled
    from pspurp.core.jobs import CancelToken
    z = _zip_game(game_dir, tmp_path / "g.zip")
    t = CancelToken()
    t.cancel()
    with pytest.raises(Cancelled):
        archives.extract(z, tmp_path / "o", cancel=t)


KIDNAP_LZH = PSP_EASYRPG / "dl" / "kidnap" / "x" / "Kidnapped" / "Kidnapped.lzh"


@pytest.mark.skipif(not KIDNAP_LZH.exists(), reason="Kidnapped.lzh not present")
def test_real_lzh_lh5_members_decode():
    """Pure-Python -lh5- decoding verified by CRC on real members of Kidnapped.lzh."""
    with open(KIDNAP_LZH, "rb") as f:
        members = list(lzh.iter_members(f))
        assert len(members) > 700
        comp = sorted((m for m in members if m.method == b"-lh5-"), key=lambda m: m.size)
        assert comp
        for m in comp[:10] + comp[len(comp) // 2:len(comp) // 2 + 3]:
            f.seek(m.data_offset)
            out = lzh.decompress_lh(f.read(m.packed_size), m.size, 13)
            assert len(out) == m.size and lzh.crc16(out) == m.crc, m.name
    assert any(m.name == "RPG_RT.ldb" for m in members)


def test_zip_with_backslash_folder_entries(tmp_path):
    """A Windows-made zip (e.g. the one fused to a LÖVE .exe) may name folders "src\\assets\\"."""
    import zipfile
    from pspurp.core import archives
    z = tmp_path / "w.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("src\\assets\\", b"")
        zf.writestr("src\\assets\\a.png", b"png")
        zf.writestr("main.lua", b"-- main")
    out = archives.extract(z, tmp_path / "out")
    assert (out / "src" / "assets" / "a.png").read_bytes() == b"png"
    assert (out / "main.lua").is_file()


def test_tar_gz(tmp_path, game_dir):
    import tarfile
    t = tmp_path / "game-linux.tar.gz"
    with tarfile.open(t, "w:gz") as tf:
        tf.add(game_dir, arcname="Tiny Quest")
    assert archives.sniff(t) == ArchiveKind.TAR
    out = archives.extract(t, tmp_path / "out")
    assert detect.detect_game(out).title == "Tiny Quest"


def test_tar_path_traversal_is_contained(tmp_path):
    import tarfile
    t = tmp_path / "evil.tar.gz"
    with tarfile.open(t, "w:gz") as tf:
        for name in ("../../evil.txt", "/abs/evil2.txt", "ok/fine.txt"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
        link = tarfile.TarInfo("ok/escape")
        link.type, link.linkname = tarfile.SYMTYPE, "../../../etc"
        tf.addfile(link)
    out = archives.extract(t, tmp_path / "out")
    assert (out / "ok" / "fine.txt").read_bytes() == b"x"
    assert not (out / "ok" / "escape").exists() and not (tmp_path / "evil.txt").exists()
    assert not any(p.is_symlink() for p in out.rglob("*"))


def test_zip_cp437_western_names_not_read_as_cp932(tmp_path):
    # a Western zip tool: cp437 names, no UTF-8 flag. "för" is valid cp932 bytes too ("f排r"): must stay "för"
    z = tmp_path / "se.zip"
    name = "libs/README (Konfliktkopia för Simon).md"
    raw = name.encode("cp437")
    assert raw.decode("cp932")  # the trap: these bytes are valid Shift-JIS too
    placeholder = b"x" * len(raw)
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(placeholder.decode(), b"x")
        zf.writestr("libs/init.lua", b"y")
    z.write_bytes(z.read_bytes().replace(placeholder, raw))
    out = archives.extract(z, tmp_path / "out")
    assert (out / "libs" / "README (Konfliktkopia för Simon).md").exists()


def test_looks_japanese():
    assert archives._looks_japanese(["ゲーム/Music/戦闘.wav"]) and archives._looks_japanese(["戦闘.wav"])
    assert not archives._looks_japanese(["f排r.md", "Minuit ﾐ.wav"])
