"""TIC-80 carts: detection (bare .tic, HTML5 export), language check, cover, TUPRP launch entry, itch picks."""
import struct

import pytest

from rpg_pocket.core import import_game, itch, tuprp
from rpg_pocket.core.errors import UnsupportedGameError
from rpg_pocket.core.systems import tic80
from rpg_pocket.core.systems.base import read_launch_file

LUA = b"-- title:  Star Hop\n-- author: me\n-- script: lua\nfunction TIC() cls(0) end\n"


def chunk(ctype: int, payload: bytes, bank: int = 0) -> bytes:
    return struct.pack("<BHB", ctype | bank << 5, len(payload), 0) + payload


def cart(code: bytes = LUA, screen: bytes = b"") -> bytes:
    data = chunk(tic80.CHUNK_CODE, code)
    if screen:
        data += chunk(tic80.CHUNK_PALETTE, tic80.SWEETIE16) + chunk(tic80.CHUNK_SCREEN, screen)
    return data


def test_parse_title_language_and_code_banks():
    data = chunk(tic80.CHUNK_CODE, b"function TIC() end\n", 1) + chunk(tic80.CHUNK_CODE, LUA[:-1] + b"\n", 0)
    assert tic80.chunks(data) is not None
    assert tic80.cart_code(data).startswith("function TIC")      # the highest bank comes first, as in TIC-80
    assert tic80.cart_language(cart()) == "lua"
    assert tic80.cart_language(cart(b"# title: Snake\n# script: python\n")) == "python"
    assert tic80.cart_language(cart(b"print(1)") + chunk(tic80.CHUNK_LANG, bytes([14]))) == "fennel"
    assert tic80.cart_language(cart(b"-- no tags\n")) == "lua"
    assert tic80.chunks(b"\xff\x10\x00\x00junk") is None


def test_cover_from_screen_chunk():
    assert tic80.cover_image(cart()) is None
    screen = bytes([0x21]) * (240 * 136 // 2 - 7)                 # TIC-80 trims trailing bytes
    img = tic80.cover_image(cart(screen=screen))
    assert img.size == (240, 136)
    assert img.getpixel((0, 0)) == tuple(tic80.SWEETIE16[3:6])     # low nibble = left pixel = colour 1


def test_import_bare_cart(tmp_path, lib):
    (tmp_path / "star_hop.tic").write_bytes(cart())
    rec = import_game(tmp_path / "star_hop.tic", lib)
    assert rec.system == "tic80" and rec.title == "Star Hop"
    gdir = lib.game_dir(rec.id)
    lf = read_launch_file(gdir)
    assert lf["kind"] == "tic80" and (gdir / lf["rom"]).read_bytes() == cart()


def test_html5_export_takes_the_cart(tmp_path):
    exp = tmp_path / "ghost"
    exp.mkdir()
    (exp / "index.html").write_text("<html><script src='tic80.js'></script></html>")
    (exp / "tic80.js").write_text("// emscripten")
    (exp / "cart.tic").write_bytes(cart(b"-- title: Give Up The Ghost\nfunction TIC() end\n"))
    det = tic80.Tic80System().detect(tmp_path)
    assert det.main_file == "cart.tic" and det.title == "Give Up The Ghost"
    assert any("browser version" in n for n in det.notes)
    out = tmp_path / "out"
    out.mkdir()
    prep = tic80.Tic80System().prepare(det, out, lambda *a: None, None)
    assert prep.rom == "Give_Up_The_Ghost.tic" and (out / prep.rom).is_file()


def test_other_languages_are_refused(tmp_path):
    (tmp_path / "w.tic").write_bytes(cart(b"# title: Wyrdway\n# script: python\ndef TIC(): pass\n"))
    with pytest.raises(UnsupportedGameError, match="Python"):
        tic80.Tic80System().detect(tmp_path)


def test_tuprp_entry_and_saves(tmp_path):
    e = tuprp.launch_entry("tic80", "abc", "Star_Hop.tic")
    assert e["eboot"].endswith("/players/tic80/EBOOT.PBP")
    assert e["args"] == ["ms0:/PSP/GAME/TUPRP/games/abc/Star_Hop.tic"]
    assert tuprp.saves_hint("tic80", "abc", "Star_Hop.tic").endswith("/games/abc/Star_Hop.pmem")
    assert tuprp.player_sources("tic80", tmp_path)["EBOOT.PBP"].is_file()
    (tmp_path / "Star_Hop.pmem").write_bytes(b"\0" * 1024)
    s = tic80.Tic80System()
    assert [f.label for f in s.save_files(tmp_path, None)] == ["Star_Hop.pmem"]
    assert s.is_user_file("Star_Hop.pmem") and s.is_user_file("lastrun.log")


def test_itch_tic80_source_and_picks():
    assert any(src.system == "tic80" and src.path == "made-with-tic-80" for src in itch.SOURCES)
    ups = [itch.Upload(1, "game.exe", platforms=["windows"]), itch.Upload(2, "game.zip", type="html"),
           itch.Upload(3, "game.tic")]
    assert itch.guess_system(ups, ["TIC-80"]) == "tic80"
    assert [u.id for u in itch.pick_uploads(ups, "tic80")] == [3, 2]
    assert [u.id for u in itch.pick_uploads(ups[:2], "tic80")] == [2]
