"""Web exports that carry a real game: love.js (LÖVE) and PICO-8 web exports are taken apart and imported;
browser-only engines (Unity WebGL, Construct, Twine…) stay refused by name."""
import io
import json
import zipfile
from pathlib import Path

import pytest

from pspurp.core import detect, import_game, itch, systems
from pspurp.core.errors import UnsupportedGameError
from pspurp.core.systems import p8png, webexport
from pspurp.core.systems.pico8 import Pico8System

CONF = b'function love.conf(t)\n  t.identity = "webgame"\n  t.window.title = "Web Bunny"\nend\n'
MAIN = b"function love.draw() love.graphics.print('hi', 10, 10) end\n"


def zip_bytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in files.items():
            z.writestr(n, data)
    return buf.getvalue()


def love_bytes() -> bytes:
    return zip_bytes({"main.lua": MAIN, "conf.lua": CONF, "img/a.txt": b"x"})


def game_js(files: list, package="game.data") -> bytes:
    meta = {"package_uuid": "x", "remote_package_size": 1,
            "files": [{"filename": n, "crunched": 0, "start": s, "end": e, "audio": False} for n, s, e in files]}
    return (f"var Module;\n(function() {{\n var loadPackage = function(metadata) {{\n"
            f"    var REMOTE_PACKAGE_BASE = '{package}';\n  }};\n"
            f" loadPackage({json.dumps(meta)});\n}})();\n").encode()


def lovejs_zip(data: bytes, js: bytes) -> bytes:
    return zip_bytes({"index.html": b"<html><script src='game.js'></script></html>", "love.js": b"// love",
                      "love.wasm": b"\0asm", "game.js": js, "game.data": data, "theme/love.css": b""})


def test_lovejs_data_is_the_love_file(tmp_path, lib):
    # the stock template game.js names other offsets; the data file itself is the .love (PAUSED's layout)
    lv = love_bytes()
    z = tmp_path / "paused-lovejs.zip"
    z.write_bytes(lovejs_zip(lv, game_js([("/game.love", 0, 8834385)])))
    names = zipfile.ZipFile(z).namelist()
    assert systems.detect_from_names(names) == "love" and detect.engine_from_names(names) is None
    rec = import_game(z, lib)
    gdir = lib.game_dir(rec.id)
    assert rec.system == "love" and rec.title == "Web Bunny"
    assert (gdir / "game" / "main.lua").read_bytes().startswith(MAIN) and (gdir / "game" / "img" / "a.txt").is_file()
    assert not list(gdir.rglob("*.wasm")) and not list(gdir.rglob("game.data"))
    assert any(webexport.WEB_NOTE in n for n in rec.import_notes)
    assert (gdir / "boot.lua").is_file() and (gdir / "game" / "psp_shims_pspurp.lua").is_file()


def test_lovejs_single_love_inside_the_package(tmp_path, lib):
    lv = love_bytes()
    data = b"\x01" * 100 + lv + b"\x02" * 50
    src = tmp_path / "web"
    src.mkdir()
    (src / "love.js").write_bytes(b"//")
    (src / "game.js").write_bytes(game_js([("/other.txt", 0, 100), ("/game.love", 100, 100 + len(lv))]))
    (src / "game.data").write_bytes(data)
    found = webexport.find_love_export(src)
    assert found is not None and found.form == "slice"
    rec = import_game(src, lib)
    assert rec.system == "love" and (lib.game_dir(rec.id) / "game" / "conf.lua").read_bytes() == CONF


def test_lovejs_file_packager_layout(tmp_path, lib):
    # older love.js: the game folder packed file by file (no .love)
    parts = [("/main.lua", MAIN), ("/conf.lua", CONF), ("/sprites/hero.txt", b"hero"), ("/../evil.lua", b"no")]
    data, files, pos = b"", [], 0
    for name, body in parts:
        files.append((name, pos, pos + len(body)))
        data += body
        pos += len(body)
    z = tmp_path / "old-lovejs.zip"
    z.write_bytes(zip_bytes({"index.html": b"<html>", "love.js": b"//", "game.js": game_js(files), "game.data": data}))
    rec = import_game(z, lib)
    game = lib.game_dir(rec.id) / "game"
    assert rec.title == "Web Bunny" and (game / "sprites" / "hero.txt").read_bytes() == b"hero"
    assert not (lib.game_dir(rec.id) / "evil.lua").exists() and not (game / "evil.lua").exists()


def test_package_metadata_parser():
    js = game_js([("/game.love", 0, 10)]).decode() + "\nloadPackage(metadata);\n"
    assert webexport.package_files(js) == [("/game.love", 0, 10)]
    assert webexport.package_files("no package here") == []


def pico_rom(code: bytes, gfx_byte: int = 0x21) -> bytes:
    rom = bytearray(webexport.ROM_SIZE)
    rom[0:0x2000] = bytes([gfx_byte]) * 0x2000
    rom[0x4300:0x4300 + len(code)] = code
    return bytes(rom)


def pico_js(carts: list) -> bytes:
    names = ",".join(f"`{n}`" for n, _ in carts)
    dat = ",".join(str(b) for _, rom in carts for b in rom)
    return (f"var _cartname=[{names}];\nvar _cdpos=0; var iii=0; var ciii=0;\nvar _cartdat=[\n{dat}\n];\n\n"
            "var Module=typeof Module!=='undefined'?Module:{};").encode()


def test_pico8_web_export_rebuilt_as_png_cart(tmp_path, lib):
    main = pico_rom(b"-- tiny cart\n-- by me\nload('level2.p8')\n")
    level2 = pico_rom(b"-- level two\nprint(2)\n")
    z = tmp_path / "Tiny Cart 1.0.zip"
    z.write_bytes(zip_bytes({"index.html": b"<html><script src='tiny.js'></script></html>",
                             "tiny.js": pico_js([("tiny.p8.png", main), ("level2.p8", level2)])}))
    assert webexport.pico8_names(zipfile.ZipFile(z).namelist())   # let through by the pre-download check
    rec = import_game(z, lib)
    gdir = lib.game_dir(rec.id)
    assert rec.system == "pico8" and rec.rom == "tiny.p8.png" and rec.title == "Tiny Cart"
    assert (gdir / "level2.p8.png").is_file() and "rom=tiny.p8.png" in (gdir / "pspurp-launch.txt").read_text()
    rom = p8png.rom_from_png(gdir / "tiny.p8.png")
    assert rom[:webexport.ROM_SIZE] == main            # FAKE-08 reads exactly these bytes back
    assert p8png.code_from_png(gdir / "level2.p8.png").startswith("-- level two")
    assert any(webexport.WEB_NOTE in n for n in rec.import_notes)
    # a ROM has no label: the rebuilt cart's label is left empty (never the sprite sheet), so the game's icon is
    # a title card here (the itch cover when it comes from itch), not the cart
    from PIL import Image
    lab = Image.open(gdir / "tiny.p8.png").convert("RGB").crop((16, 24, 144, 152)).point(lambda v: v & 0xFC)
    assert all(lo == hi for lo, hi in lab.getextrema())
    assert Pico8System.real_label(gdir / "tiny.p8.png") is None
    assert rec.icon_source == "" and rec.background_source == ""


def test_pico8_listing_heuristic():
    assert webexport.pico8_names(["game.html", "game.js"])
    assert not webexport.pico8_names(["index.html", "index.js", "index.wasm", "index.pck"])        # Godot web
    assert not webexport.pico8_names(["index.html", "a.js", "b.js"])
    assert not webexport.pico8_names(["index.html", "love.js"])


def test_browser_only_engines_stay_refused(tmp_path, lib):
    unity = ["index.html", "Build/web.loader.js", "Build/web.framework.js", "Build/web.data", "Build/web.wasm"]
    assert systems.detect_from_names(unity) is None and detect.engine_from_names(unity) == "Unity"
    assert detect.engine_from_names(["index.html", "c3runtime.js", "data.json"]) == "Construct"
    assert detect.engine_from_names(["index.html", "html5game/game.js"]) == detect.GAMEMAKER_BROWSER
    assert detect.engine_from_names(["index.html", "dmloader.js", "game.arcd"]) == "Defold"
    assert detect.engine_from_names(["index.html", "index.pck", "index.wasm"]) == "Godot"
    # a Twine story is one page: refused after unpacking, by name, with the browser wording
    twine = tmp_path / "story"
    twine.mkdir()
    (twine / "index.html").write_text('<html><tw-storydata name="Story" format="Harlowe"></tw-storydata></html>')
    with pytest.raises(UnsupportedGameError) as ei:
        import_game(twine, lib)
    assert ei.value.engine == "Twine" and "web browser" in str(ei.value)
    page = tmp_path / "gm"
    page.mkdir()
    (page / "index.html").write_text('<html><script src="game.js"></script><script>window.onload = GameMaker_Init;</script></html>')
    with pytest.raises(UnsupportedGameError, match="browser version of a GameMaker game"):
        import_game(page, lib)
    # a .data file alone (Unity-style) is no love.js export
    odd = tmp_path / "odd"
    odd.mkdir()
    (odd / "game.data").write_bytes(b"\0" * 64)
    (odd / "game.js").write_bytes(game_js([("/x.bin", 0, 64)]))
    assert webexport.find_love_export(odd) is None


def test_old_browser_verdicts_are_dropped(app_home):
    g = itch.ItchGame("https://cyfo.itch.io/paused", "PAUSED", platforms=["html"], game_id=1983403)
    other = itch.ItchGame("https://x.itch.io/unity", "U", platforms=["html"], game_id=7)
    f = itch.verdicts_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"id:1983403": detect.BROWSER_ONLY, "id:7": "Unity"}))
    assert itch.verdict_for(g) == "" and itch.verdict_for(other) == "Unity"
    itch.remember_verdict(g, detect.BROWSER_ONLY)   # remembered again after this version: kept
    assert itch.verdict_for(g) == detect.BROWSER_ONLY and itch.verdict_for(other) == "Unity"


# ---- PICO-8: several carts, desktop exports, titles ------------------------------------------------------------
def pod_bytes(carts: list) -> bytes:
    """A PICO-8 desktop export's data.pod: CFIL entries (tag, 4 zero bytes, u32 size, 64-byte name, data)."""
    out = b"CPODD\0\0\0\1\0\0\0" + b"\0" * 64
    readme = b"pico-8 cartridge // http://www.pico-8.com\nversion 42\n"
    out += b"CFIL\0\0\0\0" + len(readme).to_bytes(4, "little") + b"\0" * 64 + readme
    for name, rom in carts:
        out += b"CFIL\0\0\0\0" + len(rom).to_bytes(4, "little") + name.encode().ljust(64, b"\0") + rom
    return out


STARTER = pico_rom(b"--iNTO rUINS\n--BY ERIC BILLINGSLEY\nfunction _update()\n if btnp(4) then load(\"intoruins_main\",\"new game\") end\nend\n")
MAIN_CART = pico_rom(b"--iNTO rUINS cART 2\n--\nfunction _draw() cls() end\n")


def test_pico8_title_case():
    from pspurp.core.systems.pico8 import pico8_title_case
    assert pico8_title_case("iNTO rUINS") == "Into Ruins"            # PICO-8 swaps the case of its letters
    assert pico8_title_case("dank tomb") == "Dank Tomb"
    assert pico8_title_case("DANK TOMB") == "Dank Tomb"
    assert pico8_title_case("tHE lOST cITY oF tHE dEEP") == "The Lost City of the Deep"
    assert pico8_title_case("it's a trap ii") == "It's a Trap II"
    assert pico8_title_case("Celeste Classic") == "Celeste Classic"   # typed normally: left alone
    assert pico8_title_case("PICO Kart") == "PICO Kart"


def test_pico8_carts_zip_keeps_every_cart_and_starts_from_the_starter(tmp_path, lib, card):
    from pspurp.core import Layout, sync
    z = tmp_path / "intoruins_offline_carts.zip"
    # the loaded cart sorts first by name and is bigger: still the starter (the one nobody loads) is the entry
    from PIL import Image, ImageDraw
    label = Image.new("RGB", (128, 128), (29, 43, 83))
    ImageDraw.Draw(label).rectangle((30, 30, 90, 60), fill=(255, 0, 77))        # carts saved with a real label
    z.write_bytes(zip_bytes({"intoruins_main.p8.png": webexport.rom_to_png(MAIN_CART, label),
                             "intoruins.p8.png": webexport.rom_to_png(STARTER, label)}))
    rec = import_game(z, lib)
    gdir = lib.game_dir(rec.id)
    assert rec.system == "pico8" and rec.rom == "intoruins.p8.png" and rec.title == "Into Ruins"
    assert (gdir / "intoruins_main.p8.png").is_file() and "rom=intoruins.p8.png" in (gdir / "pspurp-launch.txt").read_text()
    assert any("2 carts" in n for n in rec.import_notes)
    assert systems.PICO8.title_screen(gdir).name == "intoruins.p8.png"
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])).failed
    dest = card / "PSP" / "GAME" / rec.folder
    assert (dest / "intoruins.p8.png").is_file() and (dest / "intoruins_main.p8.png").is_file()
    assert "rom=intoruins.p8.png" in (dest / "pspurp-launch.txt").read_text()


def test_pico8_entry_cart_choice():
    from pspurp.core.systems.pico8 import cart_key, loaded_carts, pick_entry_cart
    assert cart_key("#Level2.P8.png") == "level2" and cart_key("carts/x.p8") == "x"
    assert loaded_carts("load('#lvl2') load(\"lvl3.p8\", 'x') reload(0,0,1)") == {"lvl2", "lvl3"}
    assert pick_entry_cart([("game_level2.p8", "print(1)"), ("game.p8", "load('game_level2')")]) == 1
    # nobody loads anybody: the name without a _main / _level suffix
    assert pick_entry_cart([("story_main.p8.png", None), ("story.p8.png", None)]) == 1


def test_pico8_entry_cart_numbered_series_and_data_carts():
    from pspurp.core.systems.pico8 import pick_entry_cart
    # poom_0 (title) and poom_e1 (episode) load each other by variables; poom_1 … are data carts (no code)
    carts = [("poom_1.p8", ""), ("poom_e1.p8", "load(title_cart)"), ("poom_0.p8", "load(_maps[id]..'.p8')"),
             ("poom_10.p8", "")]
    assert pick_entry_cart(carts) == 2


def _p8(code: str) -> str:
    return "pico-8 cartridge // http://www.pico-8.com\nversion 29\n__lua__\n" + code + "__gfx__\n0000\n"


def test_pico8_includes_are_put_into_the_carts(tmp_path, lib):
    z = tmp_path / "game_standalone.zip"
    z.write_bytes(zip_bytes({
        "game_0.p8": _p8("-- my game\n#include shared.lua\n#include title.lua\n"),
        "game_e1.p8": _p8("#include shared.lua\n#include tabs.p8:1\nload(title_cart)\n"),
        "game_1.p8": _p8(""),
        "shared.lua": "title_cart=\"game_0.p8\"\n",
        "title.lua": "function _draw() print(\"█\") load(maps[1]) end\n",
        "tabs.p8": _p8("t0=1\n-->8\nt1=2\n-->8\nt2=3\n"),
    }))
    rec = import_game(z, lib)
    gdir = lib.game_dir(rec.id)
    assert rec.system == "pico8" and rec.rom == "game_0.p8" and rec.title == "My Game"
    main = (gdir / "game_0.p8").read_text(encoding="utf-8")
    assert "#include" not in main and 'title_cart="game_0.p8"' in main and 'print("█")' in main
    assert main.index("-- my game") < main.index("title_cart") < main.index("function _draw")
    e1 = (gdir / "game_e1.p8").read_text(encoding="utf-8")
    assert "t1=2" in e1 and "t0=1" not in e1 and "t2=3" not in e1 and "__gfx__\n0000" in e1
    assert not list(gdir.glob("*.lua"))
    assert not any(i["code"] == "pico8_missing_include" for i in rec.report["issues"])


def test_pico8_missing_include_is_reported(tmp_path, lib):
    z = tmp_path / "game.zip"
    z.write_bytes(zip_bytes({"game.p8": _p8("#include gone.lua\n")}))
    rec = import_game(z, lib)
    miss = [i for i in rec.report["issues"] if i["code"] == "pico8_missing_include"]
    assert miss and "gone.lua" in miss[0]["message"] and miss[0]["files"] == ["game.p8"]
    assert any("gone.lua" in n for n in rec.import_notes)


def test_pico8_include_words_in_a_comment_are_no_missing_file(tmp_path):
    """The player looks for "#include <name>" on any line of the code, long comments too, but only for names without
    spaces: such a line stops the cart, a sentence in a comment doesn't."""
    from pspurp.core.systems.pico8 import unresolved_includes
    cart = tmp_path / "a.p8"
    head = "pico-8 cartridge // http://www.pico-8.com\nversion 42\n__lua__\n"
    for code, missing in (("--[[\n#include the files below\n]]\nprint(1)\n", []),
                          ("--[==[\n#include it's all ]] here\n]==]\nprint(1)\n", []),
                          ("--[[\n#include lib.lua\n]]\nprint(1)\n", ["lib.lua"]),
                          ("#include my lib.lua\n", ["my lib.lua"])):
        cart.write_text(head + code + "__gfx__\n00\n")
        assert unresolved_includes(cart) == missing, code


def test_pico8_old_import_without_includes_gets_a_rebuild_hint(tmp_path, lib):
    from pspurp.core.systems import base
    z = tmp_path / "game_standalone.zip"
    z.write_bytes(zip_bytes({"game.p8": _p8("#include shared.lua\n"), "shared.lua": "x=1\n"}))
    rec = import_game(z, lib)
    gdir = lib.game_dir(rec.id)
    assert base.build_state_of(rec, gdir) == "" and base.rebuild_hint(rec, gdir) == ""
    # what PSPURP before the include fix left in the library: the cart as downloaded, no .lua next to it
    (gdir / "game.p8").write_text(_p8("#include shared.lua\n"))
    assert base.build_state_of(rec, gdir) == base.TOO_OLD
    assert "Rebuild for the PSP" in base.rebuild_hint(rec, gdir) and "#include" in base.rebuild_hint(rec, gdir)
    # includes the current import already reported missing: a rebuild can't fix those, no hint
    z2 = tmp_path / "other.zip"
    z2.write_bytes(zip_bytes({"other.p8": _p8("#include gone.lua\n")}))
    rec2 = import_game(z2, lib)
    assert base.build_state_of(rec2, lib.game_dir(rec2.id)) == ""


def test_pico8_desktop_export_gives_its_carts(tmp_path, lib):
    pod = pod_bytes([("intoruins_main.p8", MAIN_CART), ("intoruins.p8", STARTER)])
    assert [n for n, _ in p8png.carts_from_pod(pod)] == ["intoruins_main.p8", "intoruins.p8"]
    z = tmp_path / "intoruins_windows.zip"
    z.write_bytes(zip_bytes({"intoruins_windows/intoruins.exe": b"MZ" + b"\0" * 64,
                             "intoruins_windows/data.pod": pod, "intoruins_windows/SDL2.dll": b"MZ"}))
    names = zipfile.ZipFile(z).namelist()
    assert systems.detect_from_names(names) == "pico8" and detect.engine_from_names(names) is None
    rec = import_game(z, lib)
    gdir = lib.game_dir(rec.id)
    assert rec.system == "pico8" and rec.rom == "intoruins.p8.png" and rec.title == "Into Ruins"
    assert sorted(p.name for p in gdir.glob("*.p8.png")) == ["intoruins.p8.png", "intoruins_main.p8.png"]
    assert p8png.rom_from_png(gdir / "intoruins_main.p8.png")[:webexport.ROM_SIZE] == MAIN_CART
    assert not list(gdir.rglob("*.exe")) and not list(gdir.rglob("*.pod"))
