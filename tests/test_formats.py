"""LCF reader, detection, PBP/SFO, images, report."""
import struct

import pytest
from PIL import Image

from conftest import make_game, make_ldb, make_fake_engine, PSP_EASYRPG
from pspurp.core import detect, images, lcf, pbp, report
from pspurp.core.errors import NoGameFoundError, UnsupportedGameError


def test_ber_roundtrip():
    for v in (0, 1, 127, 128, 300, 16383, 16384, 2**31):
        b = lcf.write_ber(v)
        assert lcf.read_ber(b, 0) == (v, len(b))


def test_read_database(tmp_path):
    p = tmp_path / "RPG_RT.ldb"
    p.write_bytes(make_ldb("MyTitle", is_2003=False))
    info = lcf.read_database(p)
    assert info.title_name == "MyTitle" and info.system_name == "System1" and not info.is_2003
    p.write_bytes(make_ldb("T", is_2003=True))
    assert lcf.read_database(p).is_2003


def test_reference_scanner(tmp_path):
    g = make_game(tmp_path / "g", refs=("Hero1", "Battle1"))
    sc = lcf.ReferenceScanner.for_game(g)
    assert sc.references("Hero1") and sc.references("hero1") and sc.references("Battle1")
    assert not sc.references("Unused") and not sc.references("Hero")


def test_detect_nested_and_title(tmp_path):
    make_game(tmp_path / "a" / "b" / "Game", title="Cool Game", is_2003=True)
    d = detect.detect_game(tmp_path / "a")
    assert d.title == "Cool Game" and d.kind == detect.EngineKind.RM2003 and d.title_name == "TitleScr"
    assert not d.full_package


def test_detect_title_falls_back_to_folder(tmp_path):
    g = make_game(tmp_path / "Folder Name")
    (g / "RPG_RT.ini").unlink()
    assert detect.detect_game(g).title == "Folder Name"


def test_detect_shift_jis_title(tmp_path):
    g = make_game(tmp_path / "jp")
    (g / "RPG_RT.ini").write_bytes("[RPG_RT]\r\nGameTitle=ゆめにっき\r\n".encode("cp932"))
    assert detect.detect_game(g).title == "ゆめにっき"


@pytest.mark.parametrize("files,kind", [
    ({"Game.rgss3a": b"", "Game.exe": b""}, "VX Ace"),
    ({"Game.rgss2a": b""}, "RPG Maker VX"),
    ({"Data/Scripts.rxdata": b""}, "RPG Maker XP"),
    ({"www/js/rpg_core.js": b"", "www/data/System.json": b""}, "MV"),
    ({"js/rmmz_core.js": b""}, "MZ"),
    ({"Engine/Binaries/Win64/UnrealGame-Win64-Shipping.exe": b"", "G/Content/Paks/G.pak": b""}, "Unreal Engine"),
    ({"G_Data/globalgamemanagers": b"", "UnityPlayer.dll": b""}, "Unity"),
])
def test_unsupported_engines(tmp_path, files, kind):
    for rel, data in files.items():
        p = tmp_path / "g" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    with pytest.raises(UnsupportedGameError) as e:
        detect.detect_game(tmp_path / "g")
    assert kind in str(e.value) and e.value.engine
    assert "2000" in str(e.value) or "modern PCs" in str(e.value)


def test_no_game(tmp_path):
    (tmp_path / "x").mkdir()
    with pytest.raises(NoGameFoundError):
        detect.detect_game(tmp_path / "x")


def test_sfo_roundtrip():
    s = pbp.make_sfo("Space Funeral ☆", "PSPU00001", "01.00")
    s2 = pbp.Sfo.parse(s.build())
    assert s2.values["TITLE"] == "Space Funeral ☆" and s2.values["MEMSIZE"] == 1
    assert s2.values["DISC_ID"] == "PSPU00001" and s2.values["APP_VER"] == "01.00"
    assert s2.values["CATEGORY"] == "MG" and s2.values["BOOTABLE"] == 1


def test_sfo_long_title_truncated():
    s = pbp.Sfo.parse(pbp.make_sfo("x" * 300, "PSPU1").build())
    assert len(s.values["TITLE"]) == 127


def test_pbp_brand(tmp_path):
    eng = make_fake_engine(tmp_path / "EBOOT.PBP")
    out = pbp.brand_eboot(eng, "Game", "PSPU12345", b"icon", b"pic")
    p = pbp.Pbp.parse(out)
    assert p.sections["ICON0.PNG"] == b"icon" and p.sections["PIC1.PNG"] == b"pic"
    assert p.sections["DATA.PSP"] == pbp.Pbp.read(eng).sections["DATA.PSP"]
    assert p.sfo.values["TITLE"] == "Game"
    assert pbp.engine_version(eng) == pbp.engine_version(eng)
    assert struct.unpack("<I", out[4:8])[0] == 0x10000


def test_pbp_read_head_skips_the_engine(tmp_path):
    out = pbp.brand_eboot(make_fake_engine(tmp_path / "EBOOT.PBP"), "Game", "PSPU12345", b"icon", b"pic")
    (tmp_path / "G.PBP").write_bytes(out)
    h = pbp.Pbp.read_head(tmp_path / "G.PBP")
    full = pbp.Pbp.parse(out)
    assert h.sfo.values["TITLE"] == "Game" and h.sections["ICON0.PNG"] == b"icon" and h.sections["PIC1.PNG"] == b"pic"
    assert "DATA.PSP" not in h.sections and "SND0.AT3" not in h.sections
    assert {n: full.sections[n] for n in h.sections} == h.sections
    assert pbp.Pbp.read_head(tmp_path / "G.PBP", "PARAM.SFO").sections == {"PARAM.SFO": full.sections["PARAM.SFO"]}
    (tmp_path / "bad.PBP").write_bytes(b"\x00PBX" + out[4:])
    (tmp_path / "short.PBP").write_bytes(out[:20])
    for bad in ("bad.PBP", "short.PBP"):
        with pytest.raises(ValueError):
            pbp.Pbp.read_head(tmp_path / bad)


def test_disc_id_unique_and_valid():
    ids = {pbp.disc_id_for(f"g{i}") for i in range(50)}
    assert len(ids) > 45 and all(len(i) == 9 and i.startswith("PSPU") for i in ids)


@pytest.mark.skipif(not (PSP_EASYRPG / "rel-EBOOT.PBP").exists(), reason="real engine not present")
def test_real_engine_eboot_roundtrip():
    data = (PSP_EASYRPG / "rel-EBOOT.PBP").read_bytes()
    p = pbp.Pbp.parse(data)
    assert p.build() == data
    assert p.sfo.values["MEMSIZE"] == 1


def test_xyz_decode(tmp_path):
    img = Image.new("P", (40, 30))
    img.putpalette([i % 256 for i in range(768)])
    img.paste(5, (10, 10, 20, 20))
    data = images.encode_xyz(img)
    out = images.decode_xyz(data)
    assert out.size == (40, 30) and out.getpixel((15, 15)) == 5
    p = tmp_path / "a.xyz"
    p.write_bytes(data)
    assert images.image_size(p) == (40, 30)
    assert images.load_image(p).mode == "RGB"


def test_icon_and_pic1_sizes():
    img = Image.new("RGB", (320, 240), (9, 9, 9))
    assert images.default_icon_box((320, 240)) == (0, 31, 320, 178)
    assert images.make_icon0(img).size == (144, 80)
    assert images.make_icon0(img, (10, 10, 100, 50)).size == (144, 80)
    pic = images.make_pic1(img)
    assert pic.size == (480, 272) and pic.getpixel((0, 0)) == (0, 0, 0) and pic.getpixel((240, 136)) == (9, 9, 9)
    assert images.text_card("A long game title here", (144, 80)).size == (144, 80)


def test_title_screen_xyz(tmp_path):
    g = make_game(tmp_path / "g", title_ext=".xyz")
    ts = images.find_title_screen(g, "TitleScr")
    assert ts.suffix == ".xyz"
    assert images.load_image(ts).size == (320, 240)


def test_report(tmp_path):
    g = make_game(tmp_path / "g")
    Image.new("RGB", (2100, 10)).save(g / "System" / "Huge.png")
    (g / "Picture").mkdir()
    (g / "Picture" / "photo.jpg").write_bytes(b"\xff\xd8")
    (g / "Music" / "song.mp3").write_bytes(b"ID3")
    (g / "Movie").mkdir()
    (g / "Movie" / "intro.avi").write_bytes(b"RIFF")
    (g / "Manual.txt").write_text("hi")
    r = report.build_report(g)
    codes = {i.code for i in r.issues}
    assert {"big_image", "unsupported_image", "unsupported_audio", "movie", "extras"} <= codes
    big = next(i for i in r.issues if i.code == "big_image")
    assert "System/Huge.png (2100x10)" in big.files
    assert r.total_bytes > 0 and r.file_count > 5
    assert report.CompatReport.from_dict(r.to_dict()).to_dict() == r.to_dict()
