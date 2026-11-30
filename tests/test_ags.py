"""Adventure Game Studio: data found in / taken out of the .exe, header (title, resolution, depth), files kept and
dropped, compat notes, PSPURP launcher layout, itch picks."""
import json
import struct

import pytest

from conftest import make_fake_engine
from pspurp.core import Layout, import_game, itch, pspurp, sync
from pspurp.core.systems import ags


def _cstr(s: str) -> bytes:
    return s.encode() + b"\0"


def game_dta(title: str = "Jammer", w: int = 320, h: int = 240, depth: int = 4, ver: int = 3060212) -> bytes:
    compiled = b"3.6.2.15"
    out = ags.GAME_SIG + struct.pack("<i", ver) + struct.pack("<i", len(compiled)) + compiled
    out += struct.pack("<i", 0)                                  # capabilities (data version >= 3.4.1)
    base = bytearray(52 + 400 + 256 + 1024 + 16 + 4 + 12)
    base[:len(title)] = title.encode()
    base += struct.pack("<i", depth) + bytes(24) + struct.pack("<iii", 8, w, h) + bytes(256)
    return out + bytes(base)


def clib_v30(assets: dict) -> bytes:
    """A version-30 AGS library (the format AGS 3.5+ writes) holding ``assets``."""
    names = list(assets)

    def header(offsets):
        hd = b"CLIB\x1a" + bytes([30, 0]) + struct.pack("<iI", 0, 1) + _cstr("game.ags") + struct.pack("<I", len(names))
        for n, off in zip(names, offsets):
            hd += _cstr(n) + bytes([0]) + struct.pack("<qq", off, len(assets[n]))
        return hd
    size = len(header([0] * len(names)))
    offs, pos = [], size
    for n in names:
        offs.append(pos)
        pos += len(assets[n])
    return header(offs) + b"".join(assets[n] for n in names)


def fake_exe(lib: bytes, ender: int = 8) -> bytes:
    stub = b"MZ" + bytes(70 * 1024)
    off = struct.pack("<q", len(stub)) if ender == 8 else struct.pack("<i", len(stub))
    return stub + lib + off + ags.TAIL_SIG


LIB = clib_v30({"game28.dta": game_dta(), "room1.crm": b"room data" * 10})


@pytest.mark.parametrize("ender", [8, 4])
def test_data_appended_to_exe_is_found(tmp_path, ender):
    exe = tmp_path / "Jammer.exe"
    exe.write_bytes(fake_exe(LIB, ender))
    info = ags.lib_info(exe)
    assert info is not None and info.offset == 70 * 1024 + 2 and info.version == 30 and info.is_base
    assert exe.read_bytes()[info.offset:info.end] == LIB
    h = ags.read_header(exe, info)
    assert (h.title, h.width, h.height, h.color_depth, h.compiled_with) == ("Jammer", 320, 240, 32, "3.6.2.15")
    (tmp_path / "plain.exe").write_bytes(b"MZ" + bytes(100 * 1024))
    assert ags.lib_info(tmp_path / "plain.exe") is None


def test_windows_build_import_keeps_data_and_vox(tmp_path, lib):
    src = tmp_path / "dl" / "Jammer"
    src.mkdir(parents=True)
    (src / "Jammer.exe").write_bytes(fake_exe(LIB))
    for n in ("audio.vox", "speech.vox", "music.vox", "english.tra", "Buccaneer.001"):
        (src / n).write_bytes(n.encode())
    (src / "acsetup.cfg").write_text("[misc]\ndatafile=Jammer.exe\ntitletext=Jammer\n")
    for n in ("SDL2.dll", "winsetup.exe", "agsfancyfx.dll", "agsblend.dll"):
        (src / n).write_bytes(b"MZ" + bytes(10))
    rec = import_game(src, lib)
    assert rec.system == "ags" and rec.title == "Jammer" and rec.rom == "Jammer.ags"
    g = lib.game_dir(rec.id)
    files = sorted(p.name for p in g.iterdir() if p.is_file())
    assert files == sorted(["Jammer.ags", "audio.vox", "speech.vox", "music.vox", "english.tra", "Buccaneer.001",
                            "acsetup.cfg"])
    assert (g / "Jammer.ags").read_bytes() == LIB
    assert "datafile=Jammer.ags" in (g / "acsetup.cfg").read_text()
    rep = rec.sys.report(g, rec.rom)
    codes = {i.code for i in rep.issues}
    assert {"ags_resolution", "ags_16bit"} <= codes and "ags_size" not in codes


def test_bare_exe_and_unsupported_plugins(tmp_path, lib):
    exe = tmp_path / "Jammer.exe"
    exe.write_bytes(fake_exe(LIB))
    rec = import_game(exe, lib)
    assert rec.system == "ags" and (lib.game_dir(rec.id) / "Jammer.ags").read_bytes() == LIB
    d = tmp_path / "w"
    d.mkdir()
    (d / "agsfancyfx.dll").write_bytes(b"x")
    (d / "AGSteam.dll").write_bytes(b"x")
    assert ags.plugin_dlls(d) == ["agsfancyfx.dll"]


def test_newer_engine_is_refused(tmp_path):
    (tmp_path / "game.ags").write_bytes(clib_v30({"game28.dta": game_dta(ver=4000000)}))
    with pytest.raises(Exception, match="newer than the PSP"):
        ags.AGS.detect(tmp_path)


def test_big_hires_game_notes(tmp_path):
    (tmp_path / "Bear.ags").write_bytes(clib_v30({"game28.dta": game_dta("Bear", 1280, 720)}))
    with open(tmp_path / "speech.vox", "wb") as f:
        f.truncate(ags.HUGE_GAME)
    rep = ags.AGS.report(tmp_path, "Bear.ags")
    sev = {i.code: i.severity.value for i in rep.issues}
    assert sev["ags_resolution"] == "warning" and sev["ags_size"] == "warning"


def test_pspurp_launcher_layout(tmp_path, lib, card, monkeypatch):
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    src = tmp_path / "dl"
    src.mkdir()
    (src / "Jammer.exe").write_bytes(fake_exe(LIB))
    (src / "audio.vox").write_bytes(b"vox")
    rec = import_game(src, lib)
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [rec.id]))
    assert not res.failed
    base = card / "PSP" / "GAME" / "PSPURP"
    assert (base / "players" / "ags" / "EBOOT.PBP").read_bytes() == ags.AGS.engine_eboot().read_bytes()
    e = json.loads((base / "library" / "index.json").read_text())["games"][0]
    assert e["system"] == "ags" and e["launch"]["eboot"] == "ms0:/PSP/GAME/PSPURP/players/ags/EBOOT.PBP"
    assert e["launch"]["args"] == [f"ms0:/PSP/GAME/PSPURP/games/{e['id']}"]       # argv[1] = the game folder
    gdir = base / "games" / e["id"]
    assert (gdir / "Jammer.ags").is_file() and (gdir / "audio.vox").is_file() and (gdir / "saves").is_dir()
    assert not (gdir / "EBOOT.PBP").exists()
    assert ags.AGS.is_user_file("saves/agssave.001") and ags.AGS.is_user_file("lastrun.log")


def test_per_game_layout_brands_the_player(tmp_path, lib, card):
    src = tmp_path / "dl"
    src.mkdir()
    (src / "Jammer.exe").write_bytes(fake_exe(LIB))
    rec = import_game(src, lib)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])).failed
    folders = [d for d in (card / "PSP" / "GAME").iterdir() if (d / "Jammer.ags").is_file()]
    assert len(folders) == 1 and (folders[0] / "EBOOT.PBP").is_file()


def test_itch_source_and_picks():
    assert any(s.system == "ags" and s.path == "made-with-adventure-game-studio" and "tag-ags" in s.extra
               for s in itch.SOURCES)
    U = itch.Upload
    ups = [U(id=1, filename="game-mac.zip", size=9, platforms=["osx"]),
           U(id=2, filename="game-linux.tar.gz", size=9, platforms=["linux"]),
           U(id=3, filename="game-linux.zip", size=9, platforms=["linux"]),
           U(id=4, filename="game-win.zip", size=9, platforms=["windows"]),
           U(id=5, filename="web.zip", size=9, type="html"),
           U(id=6, filename="ost.zip", size=9, type="soundtrack")]
    assert itch.guess_system(ups, ["Adventure Game Studio"]) == "ags"
    assert [u.id for u in itch.pick_uploads(ups, "ags")] == [4, 3, 2, 5]
