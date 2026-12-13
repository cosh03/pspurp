"""Game systems: detection, library layout, EBOOT branding, game-picker entries, RetroArch runtime, saves."""
import io
import json
import struct
import wave
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from conftest import make_game
from pspurp.core import Layout, export_for_psp, import_game, pbp, saves, sync, systems, twoway
from pspurp.core import runtimes
from pspurp.core.errors import NoGameFoundError, PSPURPError, UnsupportedGameError
from pspurp.core.systems import love as lovemod


# ---- fixtures: one tiny game per system -----------------------------------------------------------
def gba_rom(title=b"GOODBOY DEMO") -> bytes:
    rom = bytearray(b"\0" * 0x200)
    rom[0xA0:0xA0 + len(title)] = title
    return bytes(rom)


def gb_rom(title=b"TINY ADVENTURE") -> bytes:
    rom = bytearray(b"\0" * 0x200)
    rom[0x134:0x134 + len(title)] = title
    return bytes(rom)


def p8_png(path: Path) -> Path:
    im = Image.new("RGBA", (160, 205), (40, 40, 60, 255))
    im.paste((200, 50, 50, 255), (16, 24, 144, 152))     # the label (a picture: not one plain colour)
    im.paste((255, 255, 255, 255), (60, 100, 100, 120))
    im.save(path)
    return path


BITSY_GAME = ("\nIn the pines, in the pines, where the sun never shines\n\n# BITSY VERSION 6.1\n\n! ROOM_FORMAT 1\n\nPAL 0\n1,2,3\n\nDEFAULT_FONT ascii_small\n")


def bitsy_html(path: Path, music: str = "", version="6.1") -> Path:
    game = BITSY_GAME.replace("6.1", version)
    audio = f'<audio id="m" src="{music}" autoplay loop></audio>' if music else ""
    path.write_text(
        f'<html><head><title>In the Pines</title><script type="bitsyGameData" id="exportedGameData">{game}</script>'
        f'<script type="text/bitsyFontData" id="ascii_small">\nFONT ascii_small\nSIZE 6 8\nCHAR 0\n000000\n</script>'
        f'</head><body>{audio}</body></html>', encoding="utf-8")
    return path


def love_folder(root: Path, title="Spectral Test", with_wav=True, shader=True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "Sounds").mkdir(exist_ok=True)
    body = 'function love.load() collectgarbage("stop") c = love.graphics.newCanvas(640, 360)'
    if shader:
        body += ' s = love.graphics.newShader("x")'
    body += " end\n"
    (root / "main.lua").write_text(body)
    (root / "conf.lua").write_text(f'function love.conf(t) t.window.title = "{title}" t.identity = "spectest" end\n')
    if with_wav:
        with wave.open(str(root / "Sounds" / "Jump.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\0\0" * 2000)
    return root


def fused_exe(path: Path, game: Path) -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for p in game.rglob("*"):
            if p.is_file():
                z.write(p, p.relative_to(game).as_posix())
    path.write_bytes(b"MZ" + b"\0" * 5000 + buf.getvalue())
    return path


@pytest.fixture
def src(tmp_path):
    d = tmp_path / "src"
    d.mkdir()
    (d / "goodboy-demo-en.gba").write_bytes(gba_rom())
    (d / "code.gba").write_bytes(gba_rom(b"GOODBOY0"))     # an internal code, not a name: the file name wins
    (d / "tiny.gb").write_bytes(gb_rom())
    (d / "color.gbc").write_bytes(gb_rom(b"COLOR QUEST"))
    (d / "duck.nes").write_bytes(b"NES\x1a" + b"\0" * 300)
    p8_png(d / "dankrelease.p8.png")
    (d / "hello.p8").write_text("pico-8 cartridge // http://www.pico-8.com\nversion 41\n__lua__\n-- hello world\n-- by me\nprint('hi')\n")
    bitsy_html(d / "in_the_pines.html")
    love_folder(d / "love")
    make_game(d / "rm" / "Tiny", title="Tiny Quest", full_package=True)
    return d


# ---- detection ---------------------------------------------------------------------------------------
def test_detect_each_system(src):
    assert systems.detect(src / "rm").system == "rpgmaker"
    for name, sid, title in [("goodboy-demo-en.gba", "gba", "Goodboy Demo"), ("tiny.gb", "gb", "Tiny Adventure"),
                             ("code.gba", "gba", "Code"),
                             ("color.gbc", "gbc", "Color Quest"), ("duck.nes", "nes", "Duck"),
                             ("dankrelease.p8.png", "pico8", "Dank"), ("hello.p8", "pico8", "Hello World"),
                             ("in_the_pines.html", "bitsy", "In the Pines")]:
        one = src / ("one-" + name)
        one.mkdir()
        (one / name).write_bytes((src / name).read_bytes())
        d = systems.detect(one)
        assert (d.system, d.title, d.main_file) == (sid, title, name), name
    d = systems.detect(src / "love")
    assert d.system == "love" and d.title == "Spectral Test" and d.extra["form"] == "folder"


def test_detect_zip_with_one_rom_picks_english_and_notes_others(tmp_path, lib):
    z = tmp_path / "roms.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("x/goodboy-demo-de.gba", gba_rom())
        zf.writestr("x/goodboy-demo-en.gba", gba_rom())
        zf.writestr("x/README.txt", "hi")
    rec = import_game(z, lib)
    assert rec.system == "gba" and rec.rom == "goodboy-demo-en.gba"
    assert rec.import_notes and "goodboy-demo-de.gba" in rec.import_notes[0]


def test_detect_from_zip_listing():
    assert systems.detect_from_names(["Goodboy/goodboy.gba", "readme.txt"]) == "gba"
    assert systems.detect_from_names(["carts/dank.p8.png"]) == "pico8"
    assert systems.detect_from_names(["game/main.lua", "game/conf.lua"]) == "love"
    assert systems.detect_from_names(["SpectralSlash/SpectralSlash.exe", "SpectralSlash/love.dll"]) == "love"
    assert systems.detect_from_names(["index.html", "game.js"]) is None
    assert systems.detect_from_names(["RPG_RT.ldb", "RPG_RT.lmt"]) == "rpgmaker"


def test_fused_love_exe_and_dot_love(tmp_path, lib):
    game = love_folder(tmp_path / "g", with_wav=False)
    exe = fused_exe(tmp_path / "Game.exe", game)
    assert lovemod.is_fused_exe(exe)
    rec = import_game(exe, lib)
    assert rec.system == "love" and rec.title == "Spectral Test" and rec.rom == "game/main.lua"
    gdir = lib.game_dir(rec.id)
    assert (gdir / "game" / "main.lua").is_file() and (gdir / "boot.lua").is_file()
    dotlove = tmp_path / "Game.love"
    dotlove.write_bytes(exe.read_bytes()[5002:])
    rec2 = import_game(dotlove, lib)
    assert rec2.system == "love"


def test_unknown_folder_and_other_engines_still_refused(tmp_path, lib):
    junk = tmp_path / "junk"
    junk.mkdir()
    (junk / "readme.txt").write_text("nothing")
    with pytest.raises(NoGameFoundError) as ei:
        import_game(junk, lib)
    assert "PICO-8" in str(ei.value) and "Bitsy" in str(ei.value)
    unity = tmp_path / "unity"
    (unity / "Game_Data").mkdir(parents=True)
    (unity / "UnityPlayer.dll").write_bytes(b"x")
    with pytest.raises(UnsupportedGameError):
        import_game(unity, lib)


# ---- library layout ------------------------------------------------------------------------------------
def test_library_layouts_per_system(src, lib):
    gba = import_game(src / "goodboy-demo-en.gba", lib)
    assert sorted(lib.file_index(gba.id)) == ["goodboy-demo-en.gba", "pspurp-launch.txt"]
    launch = systems.read_launch_file(lib.game_dir(gba.id))
    assert launch == {"kind": "gba", "rom": "goodboy-demo-en.gba", "return": "none"}
    assert gba.kind == "Game Boy Advance" and not gba.needs_rtp and gba.ext_checked

    p8 = import_game(src / "dankrelease.p8.png", lib)
    assert sorted(lib.file_index(p8.id)) == ["dankrelease.p8.png", "pspurp-launch.txt"]
    assert systems.read_launch_file(lib.game_dir(p8.id))["kind"] == "pico8"
    # the icon comes from the cart label, not the whole cart picture
    assert p8.icon_source == "dankrelease.p8.png"
    icon = Image.open(lib.icon0_path(p8.id)).convert("RGB")
    assert icon.getpixel((72, 40))[0] > 150     # the red label, not the dark cart border

    b = import_game(src / "in_the_pines.html", lib)
    assert sorted(lib.file_index(b.id)) == ["font.txt", "game.bitsy"]
    assert (lib.game_dir(b.id) / "game.bitsy").read_text().startswith("In the pines, in the pines")
    assert b.title == "In the Pines"      # the page's <title>, not the data's first line
    assert "FONT ascii_small" in (lib.game_dir(b.id) / "font.txt").read_text()

    lv = import_game(src / "love", lib)
    files = lib.file_index(lv.id)
    for want in ("boot.lua", "love_psp.lua", "psp_ffi.lua", "shared.lua", "extras.lua", "utf8.lua", "psp_config.lua",
                 "manifest.lua", "game/main.lua", "game/conf.lua", "game/default.ttf", "game/psp_shims_pspurp.lua",
                 "LOVE-WrapLua/core/loader.lua"):
        assert want in files, want
    assert "game/Sounds/Jump.wav" not in files and ("game/Sounds/Jump.mp3" in files or lv.audio_failed)
    main = (lib.game_dir(lv.id) / "game" / "main.lua").read_text()
    assert main.rstrip().endswith('require("psp_shims_pspurp")')
    cfg = (lib.game_dir(lv.id) / "psp_config.lua").read_text()
    assert 'identity = "spectest"' in cfg and 'title = "Spectral Test"' in cfg
    manifest = (lib.game_dir(lv.id) / "manifest.lua").read_text()
    assert manifest.startswith("return {") and '["Sounds"]' in manifest and '"main.lua"' in manifest
    codes = [i.code for i in lv.compat.issues]
    assert codes[0] == "love_experimental" and "love_shader" in codes and "love_canvas" in codes
    assert lv.experimental and lv.sys.label == "LÖVE (experimental)"


def test_supported_games_sentence_marks_exactly_the_experimental_systems():
    """Onboarding, Library and Add game all show SUPPORTED_GAMES: its "(experimentally)" part must follow the flags."""
    stable, experimental = systems.SUPPORTED_GAMES.split("(experimentally)")
    names = {"rpgmaker": "RPG Maker", "gba": "Game Boy Advance", "gb": "Game Boy", "gbc": "Game Boy Color", "nes": "NES",
             "pico8": "PICO-8", "tic80": "TIC-80", "bitsy": "Bitsy", "love": "LÖVE", "ags": "AGS", "renpy": "Ren'Py"}
    assert set(names) == set(systems.SYSTEMS)
    for sid, s in systems.SYSTEMS.items():
        assert names[sid] in (experimental if s.experimental else stable), sid
        assert names[sid] not in (stable if s.experimental else experimental), sid


def test_bitsy_music_and_old_version(tmp_path, lib):
    d = tmp_path / "m"
    d.mkdir()
    (d / "track.mp3").write_bytes(b"ID3" + b"\0" * 100)
    bitsy_html(d / "index.html", music="track.mp3", version="4.5")
    rec = import_game(d, lib)
    assert (lib.game_dir(rec.id) / "music.mp3").is_file()
    assert "bitsy_old" in [i.code for i in rec.compat.issues]


def test_love_retired_game_shim_becomes_the_general_shim(tmp_path, lib):
    # Spectral Slash's own shim was retired: a copy an older import left behind turns into the general shim
    game = love_folder(tmp_path / "s", with_wav=False)
    rec = import_game(game, lib)
    gdir = lib.game_dir(rec.id)
    own = gdir / "game" / "psp_shims.lua"
    own.write_bytes(lovemod.RETIRED_SHIMS[0] + b"\n-- old version\n")
    assert lovemod.refresh_wrapper(gdir)
    assert own.read_bytes() == (gdir / "game" / lovemod.GENERAL_SHIM).read_bytes()
    assert not lovemod.refresh_wrapper(gdir)


def test_love_import_keeps_game_code_and_old_patched_copies_get_a_rebuild(tmp_path, lib):
    # no per-game patches: the game's own code is kept (only the general shim's require is appended)
    game = love_folder(tmp_path / "dm", with_wav=False)
    (game / "main.lua").write_text("x = 1\r\nlocal j = getJoysticks()[2]\r\n")
    rec = import_game(game, lib)
    gdir = lib.game_dir(rec.id)
    main = (gdir / "game" / "main.lua").read_text()
    assert "getJoysticks()[2]" in main and main.rstrip().endswith('require("psp_shims_pspurp")')
    assert not (gdir / lovemod.FIX_MARK).is_file()
    assert lovemod.LOVE.build_state(gdir) == ""
    assert not lovemod.refresh_wrapper(gdir)
    # a copy an older PSPURP patched for one game is offered a rebuild, and the refresh leaves its files alone
    (gdir / lovemod.FIX_MARK).write_text("old-fix\n")
    assert lovemod.LOVE.build_state(gdir) == systems.base.OUTDATED
    assert "unchanged" in lovemod.LOVE.rebuild_reason(systems.base.OUTDATED)
    assert not lovemod.refresh_wrapper(gdir)
    assert (gdir / "game" / "main.lua").read_text() == main


def test_love_version_sees_aliased_graphics_colours(tmp_path):
    g = tmp_path / "dp"
    g.mkdir()
    (g / "main.lua").write_text("local LG = love.graphics\n" + "LG.setColor(255, 255, 255, 128)\n" * 4)
    assert lovemod.love_version(g) == ("0.10", "colours written as 0-255")


# ---- branding + game-picker entries --------------------------------------------------------------------
def test_branding_keeps_player_flags_and_love_asks_for_large_memory(src, lib):
    gba = import_game(src / "goodboy-demo-en.gba", lib)
    sfo = pbp.Pbp.read(lib.eboot_path(gba.id)).sfo.values
    loader = pbp.Pbp.read(systems.GBA.engine_eboot()).sfo.values
    assert sfo["TITLE"] == "Goodboy Demo" and sfo["DISC_ID"].startswith("PSPU")
    assert sfo.get("MEMSIZE") == loader.get("MEMSIZE") and sfo["CATEGORY"] == "MG"
    assert pbp.Pbp.read(lib.eboot_path(gba.id)).sections["DATA.PSP"] == pbp.Pbp.read(systems.GBA.engine_eboot()).sections["DATA.PSP"]
    lv = import_game(src / "love", lib)
    assert pbp.Pbp.read(lib.eboot_path(lv.id)).sfo.values["MEMSIZE"] == 1
    p8 = import_game(src / "dankrelease.p8.png", lib)
    assert pbp.Pbp.read(lib.eboot_path(p8.id)).sections["DATA.PSP"] == pbp.Pbp.read(systems.PICO8.engine_eboot()).sections["DATA.PSP"]
    rm = import_game(src / "rm" / "Tiny", lib)
    assert pbp.Pbp.read(lib.eboot_path(rm.id)).sfo.values["MEMSIZE"] == 1


def test_launcher_entries_in_first_4kb(src, lib, card):
    from pspurp.core import pspurp
    gba = import_game(src / "goodboy-demo-en.gba", lib)
    rm = import_game(src / "rm" / "Tiny", lib)
    p8 = import_game(src / "dankrelease.p8.png", lib)
    plan = sync.plan_sync(lib, card, Layout.PSPURP, [gba.id, rm.id, p8.id])
    kinds = [a.kind for a in plan.actions]
    assert kinds[0] == sync.ActionKind.RUNTIME and sync.ActionKind.PSPURP in kinds
    res = sync.run_sync(plan)
    assert not res.failed
    games = card / "PSP" / "GAME" / "PSPURP" / "games"
    folder = games / pspurp.card_id(gba.id)
    raw = (folder / "pspurp.json").read_bytes()
    head = json.loads(raw[:4096].decode("utf-8", "ignore").rsplit(",", 1)[0] + "}") if len(raw) > 4096 else json.loads(raw)
    assert list(head)[:5] == ["app", "kind", "title", "rom", "core"]
    assert head["kind"] == "gba" and head["rom"] == "goodboy-demo-en.gba" and head["core"] == "gpsp"
    assert (folder / "goodboy-demo-en.gba").is_file() and not (folder / "EBOOT.PBP").exists()
    rmm = json.loads((games / pspurp.card_id(rm.id) / "pspurp.json").read_text())
    assert rmm["kind"] == "game" and rmm["system"] == "rpgmaker" and rmm["app"] == "PSPURP"
    # PICO-8 too: the cover launcher starts the shared player
    p8dir = games / pspurp.card_id(p8.id)
    assert not (p8dir / "EBOOT.PBP").exists() and json.loads((p8dir / "pspurp.json").read_text())["layout"] == "pspurp"
    st = sync.card_status(lib, card, Layout.PSPURP)
    assert {gs.state for gs in st.games.values()} == {sync.SyncState.SYNCED}
    assert sync.plan_sync(lib, card, Layout.PSPURP, [gba.id, rm.id, p8.id]).is_empty


def test_per_game_layout_and_status_roundtrip(src, lib, card):
    recs = [import_game(src / n, lib) for n in ("tiny.gb", "duck.nes", "in_the_pines.html", "love")]
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [r.id for r in recs])
    assert not sync.run_sync(plan).failed
    for r in recs:
        d = card / "PSP" / "GAME" / r.folder
        assert (d / "EBOOT.PBP").is_file() and (d / "pspurp.json").is_file()
    assert (card / "PSP" / "GAME" / recs[3].folder / "save").is_dir()   # LÖVE save folder made
    st = sync.card_status(lib, card, Layout.PER_GAME)
    assert {gs.state for gs in st.games.values()} == {sync.SyncState.SYNCED} and not st.runtime_needed
    # a changed title → branded EBOOT differs → Outdated, like RPG Maker games
    lib.set_title(recs[0].id, "Tiny Adventure DX")
    assert sync.card_status(lib, card, Layout.PER_GAME).games[recs[0].id].state == sync.SyncState.OUTDATED


# ---- RetroArch runtime -----------------------------------------------------------------------------------
def test_runtime_install_idempotent_and_merges_config(card):
    cfgdir = card / "PSP" / "RETROARCH"
    cfgdir.mkdir()
    (cfgdir / "retroarch.cfg").write_text('audio_out_rate = "48000"\nvideo_smooth = "true"\nmenu_driver = "rgui"\n')
    (cfgdir / "CONFIG" / "gpSP").mkdir(parents=True)
    (cfgdir / "CONFIG" / "gpSP" / "gpSP.opt").write_text('gpsp_frameskip = "auto"\n')
    (cfgdir / "CONFIG" / "Gambatte").mkdir(parents=True)
    (cfgdir / "CONFIG" / "Gambatte" / "Gambatte.rmp").write_text('input_player1_btn_l = "10"\ninput_player1_btn_b = "0"\n')
    plan = runtimes.plan_install(card)
    assert plan.needed and plan.first_install and len(plan.files) == 10 and plan.bytes_to_write > 10_000_000
    runtimes.install(plan)
    ra = card / "PSP" / "GAME" / "RetroArch"
    for rel in runtimes.OFFICIAL_FILES + runtimes.CORE_FILES:
        assert (ra / rel).is_file(), rel
    m = json.loads((ra / "pspurp.json").read_text())
    assert m["kind"] == "runtime" and m["runtime"] == "retroarch" and m["version"].startswith("1.21.0")
    cfg = (cfgdir / "retroarch.cfg").read_text()
    assert 'video_smooth = "false"' in cfg and 'menu_swap_ok_cancel_buttons = "true"' in cfg
    assert 'audio_out_rate = "48000"' in cfg and 'menu_driver = "rgui"' in cfg      # user's line kept
    assert 'input_player1_analog_dpad_mode = "1"' in cfg and 'input_analog_deadzone = "0.300000"' in cfg
    assert (cfgdir / "retroarch.cfg.pspurp-backup").read_text().count("video_smooth") == 1
    for core in ("gpSP", "Gambatte", "QuickNES"):   # A on Cross, B on Circle for GBA, GB/GBC, NES
        rmp = (cfgdir / "CONFIG" / core / f"{core}.rmp").read_text()
        assert 'input_player1_btn_b = "8"' in rmp and 'input_player1_btn_a = "0"' in rmp, core
        assert 'input_player1_analog_dpad_mode = "1"' in rmp, core
    assert 'input_player1_btn_l = "10"' in (cfgdir / "CONFIG" / "Gambatte" / "Gambatte.rmp").read_text()  # user line kept
    assert not (cfgdir / "CONFIG" / "gpSP" / "gpSP.opt").exists() and (cfgdir / "CONFIG" / "gpSP" / "gpSP.opt.disabled").exists()
    assert (cfgdir / "SAVEFILES").is_dir()
    # second time: nothing to do
    again = runtimes.plan_install(card)
    assert not again.needed and not again.files and not again.config_changes
    # a foreign (older) RetroArch EBOOT is replaced and kept as a backup
    (ra / "EBOOT.PBP").write_bytes(b"\0PBP" + b"\0" * 100)
    (ra / "pspurp.json").unlink()
    plan3 = runtimes.plan_install(card)
    assert list(plan3.files) == ["EBOOT.PBP"] and not plan3.first_install
    runtimes.install(plan3)
    assert (ra / "EBOOT.PBP.pspurp-backup").is_file() and not runtimes.plan_install(card).needed


def test_merge_cfg_text_keeps_other_lines():
    text = 'a = "1"\r\nvideo_smooth = "true"\r\n# comment\r\n'
    new, changed = runtimes.merge_cfg_text(text, {"video_smooth": "false", "audio_out_rate": "48000"})
    assert changed == ["video_smooth", "audio_out_rate"]
    assert new == 'a = "1"\r\nvideo_smooth = "false"\r\n# comment\r\naudio_out_rate = "48000"\r\n'
    assert runtimes.merge_cfg_text(new, {"video_smooth": "false"})[1] == []


def test_official_dir_falls_back_to_bundled(app_home):
    d = runtimes.official_dir(allow_download=False)
    assert (d / "kernel_functions.prx").is_file() and (d / "EBOOT.PBP").is_file()
    assert pbp.Pbp.read(d / "EBOOT.PBP").sfo.values["TITLE"] == "RetroArch"


def test_runtime_in_export_and_two_way(src, lib, card, tmp_path):
    gba = import_game(src / "goodboy-demo-en.gba", lib)
    out = export_for_psp(lib, [gba.id], tmp_path / "exp", Layout.PER_GAME)
    files = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
    assert "PSP/GAME/RetroArch/cores/gpsp_libretro.PBP" in files and "PSP/RETROARCH/retroarch.cfg" in files
    assert "PSP/RETROARCH/CONFIG/Gambatte/Gambatte.rmp" in files and "PSP/RETROARCH/CONFIG/QuickNES/QuickNES.rmp" in files
    assert "PSP/RETROARCH/CONFIG/gpSP/gpSP.rmp" in files and "PSP/GAME/GoodboyDemo/EBOOT.PBP" in files
    assert "RetroArch" in (out / "READ-ME.txt").read_text()
    plan = twoway.plan_two_way(lib, card, Layout.PER_GAME)
    assert plan.runtime_label.startswith("Install RetroArch") and plan.runtime_bytes > 10_000_000
    sel = twoway.Selection.proposed(plan)
    assert twoway.selected_bytes(plan, sel) > 10_000_000
    res = twoway.run_two_way(plan, sel, lib=lib)
    assert not res.failed and any("RetroArch" in d for d in res.done)
    assert twoway.plan_two_way(lib, card, Layout.PER_GAME).is_empty
    # RetroArch deleted from the card → the status says so and a sync brings it back
    import shutil
    shutil.rmtree(card / "PSP" / "GAME" / "RetroArch")
    st = sync.card_status(lib, card, Layout.PER_GAME)
    assert st.runtime_needed and "RetroArch" in st.runtime_note
    plan2 = twoway.plan_two_way(lib, card, Layout.PER_GAME)
    assert not plan2.is_empty and plan2.runtime_label


# ---- saves ------------------------------------------------------------------------------------------------
def test_save_paths_per_system(src, lib, card):
    gba = import_game(src / "goodboy-demo-en.gba", lib)
    p8 = import_game(src / "dankrelease.p8.png", lib)
    lv = import_game(src / "love", lib)
    b = import_game(src / "in_the_pines.html", lib)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [gba.id, p8.id, lv.id, b.id])).failed
    sf = card / "PSP" / "RETROARCH" / "SAVEFILES"
    (sf / "goodboy-demo-en.srm").write_bytes(b"sram")
    (card / "PSP" / "RETROARCH" / "SAVESTATES").mkdir(exist_ok=True)
    (card / "PSP" / "RETROARCH" / "SAVESTATES" / "goodboy-demo-en.state1").write_bytes(b"st")
    (card / "PSP" / "RETROARCH" / "SAVESTATES" / "other.state").write_bytes(b"no")
    cd = card / "PSP" / "GAME" / p8.folder / "cdata"
    cd.mkdir()
    (cd / "dank.p8d").write_bytes(b"d")
    sv = card / "PSP" / "GAME" / lv.folder / "save" / "slot1"
    sv.mkdir(parents=True)
    (sv / "run.sav").write_bytes(b"s")
    assert [x.label for x in sync.locate_game(lib, gba.id, card).save_files()] == ["SAVEFILES/goodboy-demo-en.srm", "SAVESTATES/goodboy-demo-en.state1"]
    bk = saves.backup_saves(lib, gba.id, card)
    assert bk.files == ["SAVEFILES/goodboy-demo-en.srm", "SAVESTATES/goodboy-demo-en.state1"]
    (sf / "goodboy-demo-en.srm").unlink()
    assert saves.restore_backup(lib, gba.id, bk.id, card, overwrite=True) and (sf / "goodboy-demo-en.srm").read_bytes() == b"sram"
    assert saves.backup_saves(lib, p8.id, card).files == ["cdata/dank.p8d"]
    assert saves.backup_saves(lib, lv.id, card).files == ["save/slot1/run.sav"]
    assert saves.backup_saves(lib, b.id, card) is None
    # removing the game from the card keeps the player's save folders
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [], remove_ids=[p8.id, lv.id])
    assert not sync.run_sync(plan).failed
    assert (cd / "dank.p8d").is_file() and (sv / "run.sav").is_file()
    assert not (card / "PSP" / "GAME" / p8.folder / "dankrelease.p8.png").exists()


# ---- hand-installed folders on the card ----------------------------------------------------------------------
def test_hand_installed_folders_are_recognised_and_matched(src, lib, card):
    game_root = card / "PSP" / "GAME"
    g = game_root / "GoodboyGalaxy"
    g.mkdir()
    (g / "goodboy-demo-en.gba").write_bytes(gba_rom())
    (g / "pspurp-launch.txt").write_text("kind=gba\nrom=goodboy-demo-en.gba\nreturn=none\n")
    (g / "EBOOT.PBP").write_bytes(pbp.brand_eboot(systems.GBA.engine_eboot(), "Goodboy Galaxy (demo)", "PSPU00001", None, None, keep_flags=True))
    picker = game_root / "PSPURP-PICO8" / "roms"
    picker.mkdir(parents=True)
    p8_png(picker / "dankrelease.p8.png")
    dt = game_root / "DankTomb"
    dt.mkdir()
    (dt / "pspurp-launch.txt").write_text("kind=pico8\nrom=ms0:/PSP/GAME/PSPURP-PICO8/roms/dankrelease.p8.png\nreturn=none\n")
    (dt / "EBOOT.PBP").write_bytes(pbp.brand_eboot(systems.PICO8.engine_eboot(), "Dank Tomb (PICO-8)", "PSPU00002", None, None, keep_flags=True))
    bt = game_root / "InThePines"
    bt.mkdir()
    (bt / "game.bitsy").write_text(BITSY_GAME.lstrip("\n"))
    (bt / "font.txt").write_text("FONT ascii_small\n")
    (bt / "EBOOT.PBP").write_bytes(pbp.brand_eboot(systems.BITSY.engine_eboot(), "In the Pines", "PSPU00003", None, None, keep_flags=True))
    other = game_root / "SomeHomebrew"
    other.mkdir()
    (other / "EBOOT.PBP").write_bytes(b"\0PBP")
    found = {cg.path.name: cg for cg in sync.scan_all_games(card)}
    assert set(found) == {"GoodboyGalaxy", "DankTomb", "InThePines"}
    assert found["GoodboyGalaxy"].system == "gba" and found["GoodboyGalaxy"].title == "Goodboy Galaxy (demo)"
    assert found["DankTomb"].system == "pico8" and found["DankTomb"].rom_path == picker / "dankrelease.p8.png"
    assert found["InThePines"].system == "bitsy" and found["InThePines"].title == "In the Pines"   # from its EBOOT
    # matched to the library by the ROM's hash, then taken over by a sync (same folder)
    gba = import_game(src / "goodboy-demo-en.gba", lib)
    st = sync.card_status(lib, card, Layout.PER_GAME)
    assert st.games[gba.id].state == sync.SyncState.OUTDATED and st.games[gba.id].card_game.path == g
    assert len(st.unmanaged) == 2
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [gba.id])
    act = next(a for a in plan.actions if a.game_id == gba.id)
    assert act.dest == g and "goodboy-demo-en.gba" not in act.copy and "EBOOT.PBP" in act.copy
    assert not sync.run_sync(plan).failed
    assert sync.card_status(lib, card, Layout.PER_GAME).games[gba.id].state == sync.SyncState.SYNCED
    # the hand-installed Dank Tomb comes into the library from its shared cart
    from pspurp.core import import_from_card
    rec = import_from_card(found["DankTomb"], lib)
    assert rec.system == "pico8" and rec.rom == "dankrelease.p8.png" and rec.title == "Dank Tomb (PICO-8)"
    rec2 = import_from_card(found["InThePines"], lib)
    assert rec2.system == "bitsy" and (lib.game_dir(rec2.id) / "font.txt").is_file()


def test_layout_detection_ignores_standalone_players(src, lib, card):
    p8 = import_game(src / "dankrelease.p8.png", lib)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [p8.id])).failed
    assert sync.detect_card_layout(card) is None     # a PICO-8 game alone says nothing about the stick's layout


# ---- titles --------------------------------------------------------------------------------------------------
def test_humanise_name_cleans_file_names():
    from pspurp.core.systems.base import humanise_name, tidy_title
    assert humanise_name("dankrelease") == "Dank"
    assert humanise_name("goodboy-galaxy-demo-gba") == "Goodboy Galaxy Demo"
    assert humanise_name("SpectralSlash_WindowsV1") == "Spectral Slash"
    assert humanise_name("the-mountain-is-final") == "The Mountain"
    assert humanise_name("my_game v1.2") == "My Game"
    assert humanise_name("Pokemon Red (U) [!]") == "Pokemon Red"
    assert tidy_title("In the pines, in the pines, where the sun never shines") == "In the pines"
    assert tidy_title("the mountain is as it always was") == "The mountain is as it always was"
    assert tidy_title("a " * 40).endswith("…")


def test_pico8_titles_from_cart_metadata(tmp_path, lib):
    from pspurp.core.systems import p8png, pico8
    # .p8 text cart with the usual "-- title / -- by" header
    p8 = tmp_path / "mygame_final.p8"
    p8.write_text("pico-8 cartridge // http://www.pico-8.com\nversion 41\n__lua__\n-- dank tomb\n-- by krajzeg\nprint(1)\n")
    assert pico8.cart_title(p8) == ("Dank Tomb", False)
    rec = import_game(p8, lib)
    assert rec.title == "Dank Tomb" and not rec.title_auto
    # .p8.png: code hidden in the picture's low bits, old ":c:" compression (what Dank Tomb uses)
    code = b"-- space cat\n-- by me\nprint(1)\n"
    comp = b":c:\x00" + bytes([len(code) >> 8, len(code) & 255]) + b"\x00\x00"
    for ch in code:
        c = chr(ch)
        comp += bytes([p8png._OLD_TABLE.index(c) + 1]) if c in p8png._OLD_TABLE else b"\x00" + bytes([ch])
    rom = bytearray(0x8000)
    rom[0x4300:0x4300 + len(comp)] = comp
    px = bytearray()
    for i in range(160 * 205):
        v = rom[i] if i < 0x8000 else 0
        px += bytes([((v >> 4) & 3) | 0x80, ((v >> 2) & 3) | 0x40, (v & 3) | 0x20, ((v >> 6) & 3) | 0xFC])
    cart = tmp_path / "spacecat_v1.2.p8.png"
    Image.frombytes("RGBA", (160, 205), bytes(px)).save(cart)
    assert p8png.code_from_png(cart).startswith("-- space cat")
    assert pico8.cart_title(cart) == ("Space Cat", False)
    # pxa-compressed carts decode too (literals through the move-to-front list, one back-reference)
    bits = []
    def put(v, n):
        bits.extend((v >> k) & 1 for k in range(n))
    mtf = list(range(256))
    for ch in b"-- ab\n":
        put(1, 1)
        idx = mtf.index(ch)
        unary = 0
        while idx >= (16 << unary) - 16 + 16 and idx - (((1 << unary) - 1) << 4) >= (1 << (4 + unary)):
            unary += 1
        put((1 << unary) - 1, unary); put(0, 1)
        put(idx - (((1 << unary) - 1) << 4), 4 + unary)
        mtf.pop(idx); mtf.insert(0, ch)
    put(0, 1); put(1, 1); put(1, 1); put(2, 5); put(0, 3)   # copy (0), 5-bit offset (1 1): 3 bytes from offset 3 ("ab\n")
    data = bytearray()
    for i in range(0, len(bits), 8):
        data.append(sum(b << k for k, b in enumerate(bits[i:i + 8])))
    pxa = b"\x00pxa" + bytes([0, 9]) + bytes([0, len(data)]) + bytes(data)
    assert p8png.code_from_rom(b"\0" * 0x4300 + pxa) == "-- ab\nab\n"
    # no metadata: a cleaned-up file name, marked as a guess
    plain = tmp_path / "dankrelease.p8.png"
    p8_png(plain)
    assert pico8.cart_title(plain) == ("Dank", True)
    assert import_game(plain, lib).title_auto


def test_rom_titles_prefer_archive_name(tmp_path, lib):
    z = tmp_path / "goodboy-galaxy-demo-gba.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("goodboy-demo-en.gba", gba_rom(b"GOODBOY0"))
    rec = import_game(z, lib)
    assert rec.title == "Goodboy Galaxy Demo" and rec.title_auto
    folder = tmp_path / "Tiny Adventure DX"
    folder.mkdir()
    (folder / "tiny.gb").write_bytes(gb_rom(b"TINYADV"))
    assert import_game(folder, lib).title == "Tiny Adventure DX"
    single = tmp_path / "x.gb"
    single.write_bytes(gb_rom(b"TINY ADVENTURE"))
    assert import_game(single, lib).title == "Tiny Adventure"      # header title as the fallback for a bare file
    (tmp_path / "zelda.gbc").write_bytes(gb_rom(b"ZELDA DX"))
    assert import_game(tmp_path / "zelda.gbc", lib).title == "Zelda Dx"


def test_bitsy_titles_are_capped_and_flagged(tmp_path, lib):
    long_t = "In the pines, in the pines, where the sun never shines"
    page = tmp_path / "p.html"
    game = BITSY_GAME.replace("In the pines, in the pines, where the sun never shines", long_t)
    page.write_text(f'<html><head><title>{long_t}</title><script type="bitsyGameData" id="exportedGameData">{game}</script>'
                    '<script type="text/bitsyFontData" id="ascii_small">\nFONT ascii_small\nSIZE 6 8\n</script></head></html>')
    rec = import_game(page, lib)
    assert rec.title == "In the pines" and rec.title_auto
    short = tmp_path / "s.html"
    short.write_text(page.read_text().replace(f"<title>{long_t}</title>", "<title>The Mountain</title>"))
    rec2 = import_game(short, lib)
    assert rec2.title == "The Mountain" and rec2.title_auto      # still a guess: a hand copy's name may replace it


def test_hand_copy_title_is_adopted_for_guessed_titles(tmp_path, lib, card):
    g = card / "PSP" / "GAME" / "GoodboyGalaxy"
    g.mkdir()
    (g / "goodboy-demo-en.gba").write_bytes(gba_rom(b"GOODBOY0"))
    (g / "pspurp-launch.txt").write_text("kind=gba\nrom=goodboy-demo-en.gba\nreturn=none\n")
    (g / "EBOOT.PBP").write_bytes(pbp.brand_eboot(systems.GBA.engine_eboot(), "Goodboy Galaxy (demo)", "PSPU00001", None, None, keep_flags=True))
    single = tmp_path / "goodboy-demo-en.gba"
    single.write_bytes(gba_rom(b"GOODBOY0"))
    rec = import_game(single, lib)
    assert rec.title == "Goodboy Demo" and rec.title_auto
    st = sync.card_status(lib, card, Layout.PER_GAME)
    assert st.games[rec.id].state == sync.SyncState.OUTDATED
    rec = lib.get(rec.id)
    assert rec.title == "Goodboy Galaxy (demo)" and not rec.title_auto
    assert pbp.Pbp.read(lib.eboot_path(rec.id)).sfo.values["TITLE"] == "Goodboy Galaxy (demo)"
    # a title the user typed is never replaced
    lib.set_title(rec.id, "My Goodboy")
    sync.card_status(lib, card, Layout.PER_GAME)
    assert lib.get(rec.id).title == "My Goodboy"


def test_bundled_pico8_picker_title():
    assert pbp.Pbp.read(systems.PICO8.engine_eboot()).sfo.values["TITLE"] == "PSPURP PICO-8"


# ---- LÖVE 0.10 / 0.9 games: compatibility mode ------------------------------------------------------------------
def test_love_version_from_conf_and_code(tmp_path):
    g = tmp_path / "ld"
    g.mkdir()
    (g / "main.lua").write_text("function love.load() end\n")
    (g / "conf.lua").write_text('function love.conf(t)\n    t.title = "Lunar Depot 38"\n    t.version = "0.10.2"\nend\n')
    assert lovemod.love_version(g) == ("0.10.2", "conf.lua")
    (g / "conf.lua").write_text('function love.conf(t) t.version = "11.3" end\n')
    (g / "main.lua").write_text("love.graphics.setColor(255, 255, 255)\n" * 5)
    assert lovemod.love_version(g) == (None, "")                       # the conf.lua decides
    (g / "conf.lua").write_text('function love.conf(t) t.window.title = "x" end\n')
    assert lovemod.love_version(g) == ("0.10", "colours written as 0-255")
    # an 11 game keeping a few stray 0-255 calls stays an 11 game
    (g / "main.lua").write_text("love.graphics.setColor(0, 255, 0, 255)\n" + "love.graphics.setColor(1, 1, 1, 0.5)\n" * 9)
    assert lovemod.love_version(g) == (None, "")
    (g / "main.lua").write_text("love.graphics.setColor(255, 0, 0)\n" * 5 + "if love.filesystem.getInfo('x') then end\n")
    assert lovemod.love_version(g) == (None, "")                       # an 11-only function: 11
    (g / "main.lua").write_text("local shot = love.graphics.newScreenshot()\n")
    assert lovemod.love_version(g) == ("0.10", "functions LÖVE 11 removed")
    (g / "main.lua").write_text("love.graphics.setColor(1, 0.5, 0)\n")
    assert lovemod.love_version(g) == (None, "")


def test_love_010_game_runs_in_compatibility_mode(tmp_path, lib):
    game = love_folder(tmp_path / "ld", title="Lunar Depot 38", with_wav=False, shader=False)
    (game / "conf.lua").write_text('function love.conf(t) t.title = "Lunar Depot 38" t.version = "0.10.2" end\n')
    (game / "util.lua").write_text("if love.filesystem.isFile('x') then end\n")
    rec = import_game(game, lib)
    gdir = lib.game_dir(rec.id)
    assert 'love_version = "0.10.2"' in (gdir / "psp_config.lua").read_text()
    note = next(i for i in rec.compat.issues if i.code == "love_compat")
    assert note.message.startswith("Made for LÖVE 0.10, compatibility mode on")
    assert any("LÖVE 0.10" in n for n in rec.import_notes)
    # an 11 game: no compatibility note, no love_version
    rec11 = import_game(love_folder(tmp_path / "s11", with_wav=False), lib)
    assert "love_version" not in (lib.game_dir(rec11.id) / "psp_config.lua").read_text()
    assert not any(i.code == "love_compat" for i in rec11.compat.issues)


def test_love_wrapper_has_the_010_compatibility_layer():
    from pspurp.core.systems.base import bundled_runtime
    wrapper = bundled_runtime("love", "wrapper")
    extras = (wrapper / "extras.lua").read_text(encoding="utf-8")
    boot = (wrapper / "boot.lua").read_text(encoding="utf-8")
    for name in ("fs.isFile", "fs.isDirectory", "fs.exists", "fs.getLastModified", "fs.getSize", "fs.isSymlink",
                 "function PSP_COMPAT(", "function PSP_COMPAT_OFF(", "getPixelScale", "hasCursor", "getSourceCount",
                 "newScreenshot", "getData", "setAreaSpread"):
        assert name in extras, name
    assert "PSP_COMPAT((PSP_CONFIG or {}).love_version or conf_version)" in boot
    assert "PSP_COMPAT_OFF()" in boot


@pytest.mark.skipif(not __import__("shutil").which("lua5.1"), reason="needs lua5.1")
def test_love_compat_layer_runs_in_lua(tmp_path):
    """extras.lua's compatibility layer under a tiny stand-in for the engine (colours, filesystem, random)."""
    import shutil
    import subprocess
    from pspurp.core.systems.base import bundled_runtime
    shutil.copyfile(bundled_runtime("love", "wrapper", "extras.lua"), tmp_path / "extras.lua")
    (tmp_path / "t.lua").write_text(r'''
local col, bg = {1, 1, 1, 1}, {0, 0, 0, 1}
native = { screen_rgba = function() return nil end }
local ID = {}; ID.__index = ID
function ID:getPixel() return self.r, 0, 0, 1 end
function ID:setPixel(x, y, r) self.r = r end
local files = { ["a.txt"] = { type = "file", size = 3, modtime = 7 }, ["d"] = { type = "directory", size = 0 } }
love = { _backend = { limits = { texturesize = 512, pointsize = 1 } } }
love.graphics = {
  setColor = function(r, g, b, a) col = {r, g, b, a} end, getColor = function() return col[1], col[2], col[3], col[4] end,
  setBackgroundColor = function(r, g, b, a) bg = {r, g, b, a} end, getBackgroundColor = function() return bg[1], bg[2], bg[3], bg[4] end,
  clear = function(r, g, b, a) CLEARED = {r, g, b, a} end, reset = function() end, print = function() end, printf = function() end,
  newText = function() return setmetatable({}, { __index = {} }) end, newShader = function() return setmetatable({}, { __index = {} }) end,
  newImage = function() return {} end, getWidth = function() return 480 end, getHeight = function() return 272 end,
  getDimensions = function() return 480, 272 end, getSupported = function() return {} end, points = function() end,
  _ImageData = ID, getFont = function() end,
}
love.filesystem = { getInfo = function(p, k) local i = files[p]; if i and (not k or k == i.type) then return i end end,
  createDirectory = function() end, getDirectoryItems = function() return {} end, getSaveDirectory = function() return "save/" end }
love.window = { isOpen = function() return true end, getDPIScale = function() return 1 end,
  getMode = function() return 480, 272, { vsync = 1, fullscreen = true } end }
love.mouse = { isCursorSupported = function() return false end }
love.audio = { getActiveSourceCount = function() return 0 end, newSource = function(p, k) return { kind = k } end }
love.math = { random = math.random, setRandomSeed = math.randomseed }
love.event, love.system, love.keyboard, love.touch = {}, {}, {}, {}
love.image = { newImageData = function(w, h) return setmetatable({ w = w, h = h }, ID) end }
lv1lua = { util = { registerDrawObject = function(o) return o end }, load = function() end }
dofile("extras.lua")
local g = love.graphics
assert(love.filesystem.isFile("a.txt") and not love.filesystem.isFile("d") and love.filesystem.isDirectory("d"))
assert(love.filesystem.exists("a.txt") and not love.filesystem.exists("b") and love.filesystem.getSize("a.txt") == 3)
assert(love.filesystem.getLastModified("a.txt") == 7 and love.window.getPixelScale() == 1)
assert(love.math.random == math.random)
assert(PSP_COMPAT("11.5") == false)
assert(PSP_COMPAT("0.10.2") == true and love._compat == "0.10.2")
g.setColor(255, 0, 51); assert(col[1] == 1 and col[2] == 0 and math.abs(col[3] - 0.2) < 1e-6 and col[4] == 1)
local r, gg, b, a = g.getColor(); assert(r == 255 and gg == 0 and b == 51 and a == 255)
g.setBackgroundColor(0, 255, 0); local _, bgg = g.getBackgroundColor(); assert(bgg == 255)
g.clear(255, 255, 255); assert(CLEARED[1] == 1)
local d = love.image.newImageData(1, 1); d:setPixel(0, 0, 255, 0, 0, 255); assert(d.r == 1 and d:getPixel(0, 0) == 255)
assert(love.math.random(0) == 1); love.math.random(5, 1)
assert(love.audio.newSource("x.ogg").kind == "stream")
local _, _, f = love.window.getMode(); assert(f.vsync == true and f.fullscreentype == "desktop")
PSP_COMPAT_OFF(); g.setColor(1, 0, 0, 1); assert(col[1] == 1)
print("ok")
''')
    out = subprocess.run(["lua5.1", "t.lua"], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and out.stdout.strip() == "ok", out.stdout + out.stderr


def test_love_games_already_in_the_library_get_the_new_wrapper_and_compat_mode(tmp_path, lib):
    """A 0.10 game without a conf.lua version (Soulstice: colours written 0-255, the tiled library's isFile), added
    before the compatibility mode: on the next start its wrapper copy is refreshed and love_version is set."""
    from pspurp.core.library import Library
    game = love_folder(tmp_path / "soul", title="Soulstice", with_wav=False, shader=False)
    (game / "conf.lua").write_text('function love.conf(t) t.title = "Soulstice" end\n')
    (game / "game.lua").write_text("love.graphics.setColor(400, 400, 400)\nlove.graphics.setColor(0, 0, 0)\n"
                                   "love.graphics.setColor(255, 255, 255)\nlove.graphics.setColor(160, 160, 160)\n"
                                   "if love.filesystem.isFile('map.tmx') then end\nbatch:bind()\n")
    rec = import_game(game, lib)
    gdir = lib.game_dir(rec.id)
    assert 'love_version = "0.10"' in (gdir / "psp_config.lua").read_text()
    # as an older PSPURP left it: no love_version, an old extras.lua, never checked
    (gdir / "psp_config.lua").write_text('return { identity = "soulstice", title = "Soulstice", font = "default.ttf" }\n')
    (gdir / "extras.lua").write_text("-- old\n")
    rec.love_checked = 0
    lib.save()
    old_index = lib.file_index(rec.id, refresh=True)
    lib2 = Library(lib.root)
    assert 'love_version = "0.10" }' in (gdir / "psp_config.lua").read_text()
    assert "function PSP_COMPAT(" in (gdir / "extras.lua").read_text()
    assert lib2.file_index(rec.id) != old_index          # the PSP copy shows as needing an update
    r2 = lib2.get(rec.id)
    assert r2.love_checked == lovemod.LOVE_CHECK and any(i.code == "love_compat" for i in r2.compat.issues)
    before = (gdir / "psp_config.lua").read_text()
    Library(lib.root)                                      # once only
    assert (gdir / "psp_config.lua").read_text() == before


def test_converted_sounds_keep_their_names_in_the_listing(tmp_path, lib):
    """Games that load every file of a folder by extension (Lunar Depot's resource manager: png / wav / ogg) must
    see the .ogg names, not the .mp3 the PSP plays."""
    gdir = tmp_path / "g"
    game = gdir / "game"
    (game / "sfx").mkdir(parents=True)
    (game / "sfx" / "boom.mp3").write_bytes(b"x")
    (game / "sfx" / "hit.mp3").write_bytes(b"x")
    (game / "main.lua").write_text("register('ogg') register('ogg') register('wav') local s = 'sfx/hit.wav'\n")
    names = lovemod.guess_audio_names(game)
    assert sorted(names) == ["sfx/boom.ogg", "sfx/hit.wav"]
    lovemod.write_manifest_lua(game, gdir / "manifest.lua", names)
    m = (gdir / "manifest.lua").read_text()
    assert '["sfx"] = {"boom.ogg","hit.wav"}' in m
    (game / "main.lua").write_text("love.audio.newSource('a.mp3', 'stream') -- ogg\n")
    assert lovemod.guess_audio_names(game) == []          # a game that ships MP3s itself
    lovemod.write_audio_names(gdir, ["sfx/boom.ogg"])
    assert lovemod.read_audio_names(gdir) == ["sfx/boom.ogg"]



def test_love_big_pictures_go_to_the_card_copy_and_the_library_keeps_the_originals(tmp_path, lib):
    """Pictures that can never appear at full size on the PSP are stored smaller in the card copy only, with
    psp_imgsizes.lua (original sizes); the library's files stay byte-identical to the source after import and after
    a refresh of a game imported before the card copy existed, and the sync stages the card copy."""
    import random
    import shutil
    from pspurp.core import Layout
    game = love_folder(tmp_path / "dud", title="Dud", with_wav=False, shader=False)
    (game / "conf.lua").write_text("function love.conf(c) c.window.width=1600 c.window.height=900 end\n")
    (game / "img").mkdir()
    rnd = random.Random(1)
    big = Image.new("RGB", (1000, 800))
    big.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(1000 * 800)])
    big.save(game / "img" / "big.png")
    Image.new("P", (400, 400)).save(game / "img" / "pixel.png")
    Image.new("RGB", (100, 100), (1, 2, 3)).save(game / "img" / "small.png")
    source = {n: (game / "img" / n).read_bytes() for n in ("big.png", "pixel.png", "small.png")}
    rec = import_game(game, lib)
    gdir = lib.game_dir(rec.id)

    def library_untouched():
        for n, data in source.items():
            assert (gdir / "game" / "img" / n).read_bytes() == data
        assert not (gdir / lovemod.IMGSIZES).exists()

    library_untouched()
    cd = lovemod.card_dir(gdir)
    assert Image.open(cd / "game" / "img" / "big.png").size == (300, 240)
    assert not (cd / "game" / "img" / "pixel.png").exists() and not (cd / "game" / "img" / "small.png").exists()
    side = (cd / lovemod.IMGSIZES).read_text()
    assert '["game/img/big.png"] = { 1000, 800 }' in side and "pixel.png" not in side
    staged = sync.staged_files(lib, rec.id, Layout.PSPURP)
    big_rel = next(r for r in staged if r.endswith("img/big.png"))
    assert staged[big_rel].src == cd / "game" / "img" / "big.png"
    assert any(f.src == cd / lovemod.IMGSIZES for f in staged.values())
    assert next(f for r, f in staged.items() if r.endswith("img/pixel.png")).src == gdir / "game" / "img" / "pixel.png"
    # imported before the card copy existed: the refresh makes it and never touches the library
    shutil.rmtree(cd)
    assert lovemod.refresh_wrapper(gdir)
    library_untouched()
    assert (cd / lovemod.IMGSIZES).is_file() and lovemod.card_copy_current(gdir)
    assert not lovemod.refresh_wrapper(gdir)


def test_love_sprite_atlas_goes_to_the_card_copy_cut_into_frame_pages(tmp_path, lib):
    """A big sprite atlas (frames with transparent gaps, as Sparrow / TexturePacker / Aseprite sheets are) is cut
    into frames at screen size, packed into 256-colour .t8z pages with psp_atlases.lua (frame boxes in atlas and
    page pixels); the atlas itself becomes a 1x1 placeholder that keeps its original size, the library keeps the
    original, and the sync stages the pages."""
    import struct
    import zlib
    from pspurp.core import Layout
    game = love_folder(tmp_path / "fnf", title="Fnf", with_wav=False, shader=False)
    (game / "conf.lua").write_text("function love.conf(c) c.window.width=1280 c.window.height=720 end\n")
    (game / "img").mkdir()
    atlas = Image.new("RGBA", (2048, 1024), (0, 0, 0, 0))
    for i in range(8):   # 8 frames of 400x400 in two rows, 10 px apart, each a gradient (many colours)
        fr = Image.new("RGBA", (400, 400))
        fr.putdata([(x % 256, y % 256, (i * 30) % 256, 255) for y in range(400) for x in range(400)])
        atlas.paste(fr, ((i % 4) * 410, (i // 4) * 410))
    atlas.save(game / "img" / "sheet.png")
    atlas.save(game / "img" / "plain.png")   # the same picture with no frame metadata: stored as usual
    (game / "img" / "sheet.xml").write_text('<TextureAtlas imagePath="sheet.png">'
                                            + "".join(f'<SubTexture name="f{i}" x="{(i % 4) * 410}" y="{(i // 4) * 410}" '
                                                      f'width="400" height="400"/>' for i in range(8))
                                            + "</TextureAtlas>")
    original = (game / "img" / "sheet.png").read_bytes()
    rec = import_game(game, lib)
    gdir = lib.game_dir(rec.id)
    assert (gdir / "game" / "img" / "sheet.png").read_bytes() == original
    cd = lovemod.card_dir(gdir)
    assert Image.open(cd / "game" / "img" / "sheet.png").size == (1, 1)
    assert '["game/img/sheet.png"] = { 2048, 1024 }' in (cd / lovemod.IMGSIZES).read_text()
    man = (cd / lovemod.ATLASES).read_text()
    assert '["game/img/sheet.png"]' in man and man.count("\n    {") == 8 and "plain.png" not in man
    # the whole picture too, stored smaller as usual: the engine falls back to it for an Image used whole
    full = cd / "game" / "img" / "sheet.png.pages" / "full.png"
    assert 'full = "game/img/sheet.png.pages/full.png"' in man and Image.open(full).size[0] < 2048
    assert Image.open(cd / "game" / "img" / "plain.png").size[0] < 2048
    pages = sorted((cd / "game" / "img" / "sheet.png.pages").glob("*.t8z"))
    assert pages
    data = pages[0].read_bytes()
    w, h, n = struct.unpack("<HHH", data[4:10])
    # smooth gradients would band in 256 colours: these pages are 32-bit
    assert data[:4] == b"R32Z" and w <= 512 and h <= 512 and n == 0
    assert len(zlib.decompress(data[10:])) == w * h * 4
    staged = sync.staged_files(lib, rec.id, Layout.PSPURP)
    assert any(f.src == pages[0] for f in staged.values()) and any(f.src == full for f in staged.values())
    assert any(f.src == cd / lovemod.ATLASES for f in staged.values())
    assert lovemod.card_copy_current(gdir)


def test_love_flat_colour_atlas_pages_are_256_colours(tmp_path):
    """Cartoon frames (flat colours) go to 8-bit paletted pages; frame tables in a Lua file count as metadata."""
    from PIL import ImageDraw
    game = tmp_path / "w" / "game"
    (game / "img").mkdir(parents=True)
    (game / "main.lua").write_text("function love.draw() end\n")
    atlas = Image.new("RGBA", (2048, 1024), (0, 0, 0, 0))
    for i in range(8):
        big = Image.new("RGBA", (800, 800), (40 * i, 200, 90, 255))   # flat colours, antialiased outlines
        ImageDraw.Draw(big).ellipse((100, 100, 700, 700), fill=(250, 30 * i % 256, 60, 255), outline=(0, 0, 0, 255), width=9)
        atlas.paste(big.resize((400, 400), Image.LANCZOS), ((i % 4) * 410, (i // 4) * 410))
    atlas.save(game / "img" / "hero.png")
    (game / "hero.lua").write_text('return sprite(img("hero"), {\n' + "".join(
        f"  {{x = {(i % 4) * 410}, y = {(i // 4) * 410}, width = 400, height = 400}},\n" for i in range(8)) + "})\n")
    (game / "conf.lua").write_text("function love.conf(c) c.window.width=1280 c.window.height=720 end\n")
    lovemod.make_card_copy(tmp_path / "w")
    pages = sorted((lovemod.card_dir(tmp_path / "w") / "game" / "img" / "hero.png.pages").glob("*.t8z"))
    assert pages and all(p.read_bytes()[:4] == b"T8Z1" for p in pages)


@pytest.mark.parametrize("code,flagged", [
    ("if self.alpha ~= 2 then self.alpha = self.alpha + 2/255 end\n", True),          # the guard waits for it
    ("t = t + 0.1\nif t == 1 then done() end\n", True),                              # checked right after
    ("while x ~= 1 do\n  x = x - .05\nend\n", True),
    ("if a ~= 2 then a = a + 0.25 end\n", False),                                    # 1/4: exact in binary
    ("t = t + dt\nif t == 1 then done() end\n", False),                             # not a constant step
    ("x = x + 0.1\nif x > 1 then x = 0 end\n", False),                              # no equality
    ("if t == 0 then return b end\nlocal q = 1\nlocal r = 2\nlocal s = 3\nt = t - 2.25/2.75\nreturn t\n", False),
    ("-- a = a + 2/255 if a ~= 2\nb = 1\n", False),                                 # a comment
    ("self.y = self.y + 1/3\nif self.y == 2 then end\n", True),
])
def test_love_exact_float_waits(tmp_path, code, flagged):
    game = love_folder(tmp_path / "g", with_wav=False, shader=False)
    (game / "src").mkdir()
    (game / "src" / "menu.lua").write_text(code)
    hits = lovemod.exact_float_waits(game)
    assert bool(hits) == flagged, hits
    if flagged:
        assert hits[0].startswith("src/menu.lua:")


@pytest.mark.parametrize("expr,exact", [
    ("0.5", True), ("3/4", True), ("(1+1)/8", True), ("-.125", True), ("2.5e-1", True), ("1/(2*2)", True),
    ("0.1", False), ("2/255", False), ("1/0", False), ("1/", False), ("(1", False), ("1)", False),
    ("9**99999999", False), ("2**3", False),                  # no power operator (eval of 9**99999999 never ends)
    ("1e999999999", False), ("1e-999999999", False),          # huge exponents: not exact, without building the number
    ("(" * 400 + "1" + ")" * 400, False),                    # too long / too deep
])
def test_love_dyadic_is_safe_and_fast(expr, exact):
    import time
    t0 = time.monotonic()
    assert lovemod._dyadic(expr) is exact
    assert time.monotonic() - t0 < 0.5


def test_love_exact_float_waits_huge_power_does_not_stall(tmp_path):
    import time
    game = love_folder(tmp_path / "g", with_wav=False, shader=False)
    (game / "src").mkdir()
    (game / "src" / "menu.lua").write_text("x = x + 9**99999999\nif x == 1 then end\ny = y + 1e999999999\nif y == 2 then end\n")
    t0 = time.monotonic()
    lovemod.exact_float_waits(game)
    assert time.monotonic() - t0 < 2


def test_love_physics_game_is_accepted(tmp_path, lib):
    """love.physics is in the PSP engine (LÖVE 11.5's module over Box2D): a physics game imports with a note only."""
    game = love_folder(tmp_path / "arr", title="Arr", with_wav=False, shader=False)
    (game / "main.lua").write_text((game / "main.lua").read_text()
                                   + "world = love.physics.newWorld(0, 300)\nlove.physics.setMeter(64)\n")
    phys = [i for i in lovemod.compat_issues(game) if i.code == "love_physics"]
    assert phys and phys[0].severity == lovemod.Severity.INFO and "doesn't have" not in phys[0].message
    rec = import_game(game, lib)
    assert "love_physics" in [i.code for i in rec.compat.issues]


@pytest.mark.parametrize("extra", [
    {"main.lua": 'local ffi = require("ffi")\nlocal fmod = ffi.load("fmodstudio")\n'},
    {"lib/fmodstudio/readme.txt": "x"},
    {"main.lua": 'package.cpath = package.cpath .. ";./?.dll"\nlocal steam = require("luasteam")\n', "luasteam.dll": "MZ"},
    {"audio.lua": 'local fmod = require "fmodlua"\n'},
    {"db.lua": 'local sqlite = require("lsqlite3")\n'},
])
def test_love_game_needing_a_native_library_is_refused(tmp_path, lib, extra):
    """Ines in: Not enough time (FMOD through FFI) and the like: a clear refusal, the game is not added."""
    game = love_folder(tmp_path / "ines", title="Ines", with_wav=False, shader=False)
    for rel, text in extra.items():
        p = game / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if rel == "main.lua":
            p.write_text(p.read_text() + text)
        else:
            p.write_text(text)
    assert lovemod.native_library_needs(game)
    assert any(i.code == "love_native_library" for i in lovemod.compat_issues(game))
    with pytest.raises(UnsupportedGameError) as e:
        import_game(game, lib)
    assert "PC-only library" in str(e.value) and e.value.engine == lovemod.NATIVE_LIB_ENGINE
    assert not lib.games()


def test_love_game_compiled_to_luajit_bytecode_is_refused_with_its_reason(tmp_path, lib):
    """Zenkai Taillight (itch): a Windows zip holding a fused .exe whose .lua files are LuaJIT bytecode. The fused zip
    is taken out, but the PSP's Lua can't load bytecode: refused by name (not as a false "needs a native library"
    from a string constant inside the bytecode)."""
    game = love_folder(tmp_path / "zk", title="Zenkai", with_wav=False, shader=False)
    (game / "check.lua").write_bytes(b"\x1bLJ\x02\x0a\x00game/a.lua local x = require(\"socket\")\x00\x01\x02")
    assert lovemod.native_library_needs(game) == []          # bytecode is not scanned as text
    assert lovemod.luajit_bytecode_files(game) == ["check.lua"]
    exe_dir = tmp_path / "ZK"
    exe_dir.mkdir()
    exe = fused_exe(exe_dir / "ZK.exe", game)
    exe.write_bytes(b"MZ" + b"\0" * 70000 + exe.read_bytes()[2:])   # a real love.exe stub is well over 64 KB
    (exe_dir / "love.dll").write_bytes(b"MZ")
    (exe_dir / "lua51.dll").write_bytes(b"MZ")
    zpath = tmp_path / "zk-windows.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        for p in exe_dir.iterdir():
            z.write(p, f"ZK/{p.name}")
    with pytest.raises(UnsupportedGameError) as e:
        import_game(zpath, lib)
    assert e.value.engine == lovemod.LUAJIT_ENGINE and "LuaJIT bytecode" in str(e.value)
    assert not lib.games()
    from pspurp.core import detect
    assert "LuaJIT bytecode" in detect.engine_message(lovemod.LUAJIT_ENGINE, "Zenkai")


@pytest.mark.parametrize("extra", [
    {"net.lua": 'local http = require("socket.http")\nlocal t = require "socket".gettime()\n'},
    {"score.lua": 'local https = require("https")\n'},
    {"files.lua": 'local lfs = require "lfs"\n'},
])
def test_love_game_using_socket_https_or_lfs_is_imported_with_an_offline_note(tmp_path, lib, extra):
    """Boxlee / flash-blip (socket.http high scores), a-village-in-the-sky (lfs outside LÖVE): the player's offline
    stand-ins answer these, so the game is added; network use gets an INFO note, lfs nothing."""
    game = love_folder(tmp_path / "net", title="Net", with_wav=False, shader=False)
    for rel, text in extra.items():
        (game / rel).write_text(text)
    assert lovemod.native_library_needs(game) == []
    issues = {i.code: i for i in lovemod.compat_issues(game)}
    assert "love_native_library" not in issues
    if "files.lua" in extra:
        assert "love_offline" not in issues and lovemod.network_requires(game) == []
    else:
        assert issues["love_offline"].severity == lovemod.Severity.INFO
        assert issues["love_offline"].files[0].endswith(".lua: require " + ("socket.http" if "net.lua" in extra else "https"))
    import_game(game, lib)
    assert len(lib.games()) == 1


def test_love_game_without_native_libraries_is_not_flagged(tmp_path):
    game = love_folder(tmp_path / "plain", with_wav=False, shader=False)
    (game / "util.lua").write_text("local ok = pcall(require, 'ffi') -- feature check only\nlocal t = {}\n")
    assert lovemod.native_library_needs(game) == []


def test_love_short_sounds_go_to_the_card_copy_decoded(tmp_path, lib):
    """A short MP3 gets a <name>.pcm in the card copy (the engine reads it instead of decoding on the PSP); the
    library keeps only its own files, and the sync stages the .pcm too."""
    import struct
    from pspurp.core import Layout, audio
    if not audio.find_ffmpeg():
        pytest.skip("ffmpeg missing")
    game = love_folder(tmp_path / "snd", with_wav=True, shader=False)
    rec = import_game(game, lib)
    gdir = lib.game_dir(rec.id)
    pcm = lovemod.card_dir(gdir) / "game" / "Sounds" / "Jump.pcm"
    head = pcm.read_bytes()[:16]
    magic, rate, ch, frames = struct.unpack("<4sIII", head)
    assert magic == b"PCM1" and rate == 44100 and frames > 0
    assert pcm.stat().st_size == 16 + frames * 4
    assert not (gdir / "game" / "Sounds" / "Jump.pcm").exists()
    staged = sync.staged_files(lib, rec.id, Layout.PSPURP)
    assert any(f.src == pcm for f in staged.values())


def test_love_3d_game_is_refused(tmp_path, lib):
    """Spell Sling / Hoarder's Horrible House are built on g3d (custom vertex formats, a depth buffer)."""
    game = love_folder(tmp_path / "spell", with_wav=False, shader=False)
    (game / "g3d").mkdir()
    (game / "g3d" / "init.lua").write_text("return {}\n")
    assert lovemod.three_d_needs(game)
    with pytest.raises(UnsupportedGameError) as e:
        import_game(game, lib)
    assert "3D" in str(e.value) and not lib.games()


def test_love_uses_mouse_turns_the_virtual_mouse_on(tmp_path):
    from pspurp.core.systems import love as lovesys
    g = tmp_path / "g"; g.mkdir()
    (g / "main.lua").write_text("function love.draw() end\n", encoding="utf-8")
    assert not lovesys.uses_mouse(g)
    (g / "menu.lua").write_text("local x, y = love.mouse.getPosition()\n", encoding="utf-8")
    assert lovesys.uses_mouse(g)
    (g / "menu.lua").write_text("function love.mousepressed(x, y, b) end\n", encoding="utf-8")
    assert lovesys.uses_mouse(g)
