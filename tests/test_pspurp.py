"""PSPURP launcher layout: card tree, index.json, covers, layout switches with saves, re-sync, removal, export."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from conftest import ROOT, make_fake_engine, make_game
from pspurp.core import Layout, export_for_psp, import_game, saves, sync, pspurp
from pspurp.core.errors import SyncError
from pspurp.core.settings import DEFAULT_LAYOUT, Settings

TU = Layout.PSPURP
PG = Layout.PER_GAME
ID_RE = re.compile(r"^[a-z0-9-]{1,32}$")


def _rom(title: bytes, at: int) -> bytes:
    rom = bytearray(b"\0" * 0x200)
    rom[at:at + len(title)] = title
    return bytes(rom)


P8 = ("pico-8 cartridge // http://www.pico-8.com\nversion 41\n__lua__\n-- star hop\n-- by me\n"
      "cartdata(\"starhop_1\")\nprint(dget(0))\n")
BITSY = ('<html><head><title>In the Pines</title><script type="bitsyGameData" id="exportedGameData">\nIn the pines'
         '\n\n# BITSY VERSION 6.1\n\n! ROOM_FORMAT 1\n\nPAL 0\n1,2,3\n\nDEFAULT_FONT ascii_small\n</script>'
         '<script type="text/bitsyFontData" id="ascii_small">\nFONT ascii_small\nSIZE 6 8\nCHAR 0\n000000\n</script>'
         '</head><body></body></html>')


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    """A stand-in launcher EBOOT (the real one isn't bundled yet)."""
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    return eb


@pytest.fixture
def mixed(tmp_path, lib):
    """One library game per system."""
    d = tmp_path / "mixed"
    d.mkdir()
    (d / "goodboy-demo-en.gba").write_bytes(_rom(b"GOODBOY DEMO", 0xA0))
    (d / "tiny.gb").write_bytes(_rom(b"TINY ADVENTURE", 0x134))
    (d / "color.gbc").write_bytes(_rom(b"COLOR QUEST", 0x134))
    (d / "duck.nes").write_bytes(b"NES\x1a" + b"\0" * 300)
    (d / "starhop.p8").write_text(P8)
    (d / "in_the_pines.html").write_text(BITSY, encoding="utf-8")
    love = d / "love"
    love.mkdir()
    (love / "main.lua").write_text("function love.load() end\n")
    (love / "conf.lua").write_text('function love.conf(t) t.window.title = "Love Test" t.identity = "lovetest" end\n')
    make_game(d / "rm" / "Tiny", title="Tiny Quest", full_package=True)
    recs = {}
    for sysid, name in (("gba", "goodboy-demo-en.gba"), ("gb", "tiny.gb"), ("gbc", "color.gbc"), ("nes", "duck.nes"),
                        ("pico8", "starhop.p8"), ("bitsy", "in_the_pines.html"), ("love", "love"),
                        ("rpgmaker", "rm/Tiny")):
        rec = import_game(d / name, lib)
        assert rec.system == sysid, (name, rec.system)
        recs[sysid] = rec
    return recs


def _sync(lib, card, layout, ids=(), remove=()):
    res = sync.run_sync(sync.plan_sync(lib, card, layout, list(ids), list(remove)))
    assert not res.failed, res.failed
    return res


def _base(card) -> Path:
    return card / "PSP" / "GAME" / "PSPURP"


def _index(card) -> dict:
    return json.loads((_base(card) / "library" / "index.json").read_text(encoding="utf-8"))


def _on_card(card, ms0: str) -> Path:
    assert ms0.startswith("ms0:/"), ms0
    return card / ms0[len("ms0:/"):]


def test_default_layout_is_the_pspurp_launcher():
    assert DEFAULT_LAYOUT == TU and Settings().layout == TU
    assert Layout("pspurp") == TU


def test_card_tree_for_a_mixed_library(lib, card, mixed, launcher):
    _sync(lib, card, TU, [r.id for r in mixed.values()])
    base = _base(card)
    assert (base / "EBOOT.PBP").read_bytes() == launcher.read_bytes()
    assert (base / "kernel_functions.prx").is_file()
    m = json.loads((base / "pspurp.json").read_text())
    assert m["kind"] == "pspurp" and "players/love/boot.lua" in m["files"]
    for rel in ("players/easyrpg/EBOOT.PBP", "players/pico8/EBOOT.PBP", "players/bitsy/EBOOT.PBP",
                "players/bitsy/fonts/ascii_small.txt", "players/love/EBOOT.PBP", "players/love/boot.lua",
                "players/love/love_psp.lua", "players/love/psp_ffi.lua", "players/love/shared.lua",
                "players/love/extras.lua", "players/love/LOVE-WrapLua/core/loader.lua", "players/love/utf8.lua",
                "players/love/default.ttf", "players/love/psp_shims_pspurp.lua"):
        assert (base / rel).is_file(), rel
    # RetroArch stays in its own folder; nothing else gets an XMB icon
    assert (card / "PSP" / "GAME" / "RetroArch" / "EBOOT.PBP").is_file()
    assert sorted(p.name for p in (card / "PSP" / "GAME").iterdir()) == ["PSPURP", "RetroArch"]
    for sysid, rec in mixed.items():
        g = base / "games" / rec.id
        assert (g / "pspurp.json").is_file() and not (g / "EBOOT.PBP").exists(), sysid
        gm = json.loads((g / "pspurp.json").read_text())
        assert gm["layout"] == "pspurp" and gm["system"] == sysid
    assert (base / "games" / mixed["gba"].id / "goodboy-demo-en.gba").is_file()
    assert (base / "games" / mixed["rpgmaker"].id / "RPG_RT.ldb").is_file()
    lv = base / "games" / mixed["love"].id
    assert (lv / "game" / "main.lua").is_file() and (lv / "psp_config.lua").is_file() and (lv / "manifest.lua").is_file()
    assert (lv / "save").is_dir() and not (lv / "boot.lua").exists() and not (lv / "LOVE-WrapLua").exists()
    assert sync.detect_card_layout(card) == TU


def test_index_json_schema_and_content(lib, card, mixed, launcher):
    _sync(lib, card, TU, [r.id for r in mixed.values()])
    idx = _index(card)
    assert idx["version"] == 1 and len(idx["games"]) == len(mixed)
    assert [e["title"] for e in idx["games"]] == [r.title for r in lib.games()]    # the PC app's order
    ids = [e["id"] for e in idx["games"]]
    assert len(set(ids)) == len(ids)
    by_sys = {e["system"]: e for e in idx["games"]}
    assert set(by_sys) == {"rpgmaker", "gba", "gb", "gbc", "nes", "pico8", "bitsy", "love"}
    for e in idx["games"]:
        assert set(e) <= {"id", "title", "system", "cover", "launch", "saves_hint", "added", "info"}  # ASCII titles
        assert ID_RE.match(e["id"]) and e["id"] == mixed[e["system"]].id
        assert e["cover"] == f"covers/{e['id']}.png"
        cover = _base(card) / "library" / e["cover"]
        with Image.open(cover) as im:
            assert im.format == "PNG" and im.size == (144, 80) and im.mode in ("RGB", "RGBA")
        la = e["launch"]
        assert set(la) == {"eboot", "argv0", "args"} and isinstance(la["args"], list) and len(la["args"]) == 1
        assert _on_card(card, la["eboot"]).is_file() and _on_card(card, la["argv0"]).is_file()
        assert _on_card(card, la["args"][0]).exists()
        assert isinstance(e["added"], int) and e["added"] > 1_600_000_000
        assert isinstance(e["info"], str) and e["info"]
    g = lambda s: f"ms0:/PSP/GAME/PSPURP/games/{mixed[s].id}"   # noqa: E731
    assert by_sys["gba"]["launch"] == {"eboot": "ms0:/PSP/GAME/RetroArch/cores/gpsp_libretro.PBP",
                                       "argv0": "ms0:/PSP/GAME/RetroArch/EBOOT.PBP",
                                       "args": [g("gba") + "/goodboy-demo-en.gba"]}
    assert by_sys["nes"]["launch"]["eboot"].endswith("/cores/quicknes_libretro.PBP")
    assert by_sys["gbc"]["launch"]["eboot"].endswith("/cores/gambatte_libretro.PBP")
    eb = "ms0:/PSP/GAME/PSPURP/players/easyrpg/EBOOT.PBP"
    assert by_sys["rpgmaker"]["launch"] == {"eboot": eb, "argv0": eb, "args": [g("rpgmaker")]}
    assert by_sys["pico8"]["launch"]["args"] == [g("pico8") + "/starhop.p8"]
    assert by_sys["bitsy"]["launch"]["args"] == [g("bitsy")]
    assert by_sys["love"]["launch"]["eboot"] == "ms0:/PSP/GAME/PSPURP/players/love/EBOOT.PBP"
    assert by_sys["rpgmaker"]["saves_hint"] == g("rpgmaker") + "/Save01.lsd"
    assert by_sys["gba"]["saves_hint"] == "ms0:/PSP/RETROARCH/SAVEFILES/goodboy-demo-en.srm"
    assert by_sys["pico8"]["saves_hint"] == "ms0:/PSP/GAME/PSPURP/players/pico8/cdata/starhop_1.p8d.txt"
    assert by_sys["love"]["saves_hint"] == g("love") + "/save"
    assert "saves_hint" not in by_sys["bitsy"]
    # the launcher draws the system's name before the info: RPG Maker adds only its version, the rest the size
    assert by_sys["rpgmaker"]["info"].split(" · ")[0] in ("2000", "2003") and " · " in by_sys["rpgmaker"]["info"]
    assert all("RPG Maker" not in e["info"] and "PICO-8" not in e["info"] for e in idx["games"])
    assert by_sys["love"]["info"] == pspurp._size_text(mixed["love"].size_bytes)


def test_cover_prefers_wide_art_over_the_square_icon(lib, mixed):
    rec = mixed["bitsy"]
    wide = Image.new("RGB", (630, 354), (10, 200, 10))
    wide.paste((250, 250, 250), (0, 0, 630, 20))                  # not one flat colour (those are skipped)
    wide.save(lib.entry_dir(rec.id) / "cover.png")
    with Image.open(pspurp.cover_path(lib, rec)) as im:
        assert im.size == (144, 80) and im.convert("RGB").getpixel((72, 40)) == (10, 200, 10)
    # a square picture (PICO-8 label) only gives the XMB icon: still exactly 144x80
    sq = mixed["pico8"]
    with Image.open(pspurp.cover_path(lib, sq)) as im:
        assert im.size == (144, 80)


def test_resync_is_idempotent_and_title_change_updates_index(lib, card, mixed, launcher):
    ids = [r.id for r in mixed.values()]
    _sync(lib, card, TU, ids)
    st = sync.card_status(lib, card, TU)
    assert {gs.state for gs in st.games.values()} == {sync.SyncState.SYNCED} and not st.runtime_needed
    assert sync.plan_sync(lib, card, TU, ids).is_empty
    before = (_base(card) / "library" / "index.json").stat().st_mtime_ns
    pspurp.write_index(lib, card)
    assert (_base(card) / "library" / "index.json").stat().st_mtime_ns == before
    lib.set_title(mixed["gb"].id, "Tiny Adventure DX")
    assert sync.card_status(lib, card, TU).games[mixed["gb"].id].state == sync.SyncState.OUTDATED
    plan = sync.plan_sync(lib, card, TU, ids)
    assert [a.game_id for a in plan.actions if a.game_id] == [mixed["gb"].id] and plan.bytes_to_write < 50_000
    _sync(lib, card, TU, ids)
    assert "Tiny Adventure DX" in [e["title"] for e in _index(card)["games"]]
    assert sync.plan_sync(lib, card, TU, ids).is_empty


def test_titles_the_psp_fonts_lack_get_drawable_forms(lib, card, mixed, launcher):
    """index.json: display_title only when the launcher's font lacks a character (CJK romanised, Latin-1 kept);
    pspurp.json: title_ascii for the HOME menu's ASCII font whenever the title is not plain ASCII."""
    jp, fr, gb = mixed["gb"].id, mixed["nes"].id, mixed["gbc"].id
    lib.set_title(jp, "ゆめにっき 東方")
    lib.set_title(fr, "Pokémon – Café")
    _sync(lib, card, TU, [r.id for r in mixed.values()])
    by_id = {e["id"]: e for e in _index(card)["games"]}
    assert by_id[jp]["title"] == "ゆめにっき 東方" and by_id[jp]["display_title"] == "yumenitki DongFang"
    assert list(by_id[jp])[:3] == ["id", "title", "display_title"]
    assert "display_title" not in by_id[fr] and "display_title" not in by_id[gb]
    mans = {cg.game_id: cg.manifest for cg in sync.scan_card(card) if cg.game_id}
    assert mans[jp]["title"] == "ゆめにっき 東方" and mans[jp]["title_ascii"] == "yumenitki DongFang"
    assert mans[fr]["title_ascii"] == "Pokemon - Cafe"
    assert "title_ascii" not in mans[gb]
    keys = list(mans[jp])
    assert keys.index("title") < keys.index("title_ascii") < keys.index("game_id")   # in the picker's first 4 KB
    assert sync.plan_sync(lib, card, TU, [r.id for r in mixed.values()]).is_empty


def test_index_entry_info_does_not_repeat_the_system():
    from types import SimpleNamespace as NS
    rm = NS(kind="RPG Maker 2003", size_bytes=58 << 20, player="", added=None)
    assert pspurp.index_entry("a", "rpgmaker", "T", rec=rm)["info"] == "2003 · 58 MB"
    assert pspurp.index_entry("a", "rpgmaker", "T", rec=NS(kind="RPG Maker 2003", size_bytes=0, player="",
                                                            added=None))["info"] == "2003"
    assert pspurp.index_entry("a", "pico8", "T", rec=NS(kind="PICO-8", size_bytes=0, player="",
                                                         added=None))["info"] == ""
    assert pspurp.without_system("RPG Maker 2003", "RPG Maker 2000/2003") == "2003"
    assert pspurp.without_system("LÖVE 11", "LÖVE") == "11"
    assert pspurp.without_system("löve · 11", "LÖVE") == "11"
    assert pspurp.without_system("PICO-8", "PICO-8") == ""
    assert pspurp.without_system("Godot", "Godot Engine") == ""
    assert pspurp.without_system("Shareware", "Adventure Game Studio") == "Shareware"
    assert pspurp.without_system("", "PICO-8") == ""
    e = pspurp.index_entry("z", "pico8", "", rec=NS(kind="PICO-8", size_bytes=0, player="", added=None))
    assert "display_title" not in e
    assert pspurp.index_entry("z9", "pico8", "💀", rec=None)["display_title"] == ":skull:"
    assert pspurp.index_entry("z9", "pico8", "\u0007", rec=None)["display_title"] == "z9"   # never empty


def test_player_files_it_no_longer_ships_are_removed(lib, card, mixed, launcher):
    ids = [r.id for r in mixed.values()]
    _sync(lib, card, TU, ids)
    base = _base(card)
    m = json.loads((base / "pspurp.json").read_text())
    for rel, data in (("players/love/old_shim.lua", b"-- old"), ("players/love/owner_edit.lua", b"-- mine")):
        (base / rel).write_bytes(data)
        m["files"][rel] = [len(data), pspurp.file_sha256(base / rel)]
    (base / "players/love/owner_edit.lua").write_bytes(b"-- changed by the owner")
    (base / "pspurp.json").write_text(json.dumps(m))
    plan = pspurp.plan_base(card, {r.system for r in mixed.values()}, lib.engine_for(ids[0], None), lib)
    assert plan.remove == ["players/love/old_shim.lua"] and plan.needed
    pspurp.install_base(plan)
    assert not (base / "players/love/old_shim.lua").exists() and (base / "players/love/owner_edit.lua").is_file()
    m = json.loads((base / "pspurp.json").read_text())
    assert "players/love/old_shim.lua" not in m["files"]


def test_index_rewritten_when_it_went_missing(lib, card, mixed, launcher):
    _sync(lib, card, TU, [mixed["gb"].id])
    (_base(card) / "library" / "index.json").unlink()
    st = sync.card_status(lib, card, TU)
    assert st.runtime_needed and "PSPURP" in st.runtime_note
    plan = sync.plan_sync(lib, card, TU, [])
    assert [a.kind for a in plan.actions] == [sync.ActionKind.PSPURP]
    _sync(lib, card, TU, [])
    assert [e["id"] for e in _index(card)["games"]] == [mixed["gb"].id]


def test_layout_switches_both_ways_keep_saves(lib, card, mixed, launcher):
    recs = [mixed[s] for s in ("rpgmaker", "pico8", "love", "gba")]
    ids = [r.id for r in recs]
    rm, p8, lv, gba = recs
    _sync(lib, card, PG, ids)
    game = card / "PSP" / "GAME"
    (game / rm.folder / "Save01.lsd").write_bytes(b"rm-save")
    (game / p8.folder / "cdata").mkdir()
    (game / p8.folder / "cdata" / "starhop_1.p8d.txt").write_text("1")
    (game / p8.folder / "cdata" / "oldkey.p8d.txt").write_text("2")   # not named by cartdata(): moves along anyway
    (game / lv.folder / "save" / "slot.sav").write_bytes(b"love")
    ra = card / "PSP" / "RETROARCH" / "SAVEFILES"
    (ra / "goodboy-demo-en.srm").write_bytes(b"sram")

    _sync(lib, card, TU, ids)
    base = _base(card)
    for r in recs:
        assert not (game / r.folder).exists(), r.system       # old per-game folders are gone
    assert (base / "games" / rm.id / "Save01.lsd").read_bytes() == b"rm-save"
    cdata = base / "players" / "pico8" / "cdata"
    assert (cdata / "starhop_1.p8d.txt").read_text() == "1" and (cdata / "oldkey.p8d.txt").read_text() == "2"
    assert (base / "games" / lv.id / "save" / "slot.sav").read_bytes() == b"love"
    assert (ra / "goodboy-demo-en.srm").read_bytes() == b"sram"
    labels = sorted(sf.label for sf in sync.locate_game(lib, p8.id, card).save_files())
    assert labels == ["cdata/oldkey.p8d.txt", "cdata/starhop_1.p8d.txt"]
    assert sync.plan_sync(lib, card, TU, ids).is_empty
    # a backup and a restore go through the shared cdata folder
    bk = saves.backup_saves(lib, p8.id, card)
    assert sorted(bk.files) == labels
    (cdata / "starhop_1.p8d.txt").unlink()
    saves.restore_backup(lib, p8.id, bk.id, card, overwrite=True)
    assert (cdata / "starhop_1.p8d.txt").read_text() == "1"

    _sync(lib, card, PG, ids)
    assert (game / rm.folder / "Save01.lsd").read_bytes() == b"rm-save"
    assert (game / p8.folder / "cdata" / "starhop_1.p8d.txt").read_text() == "1"
    assert (game / p8.folder / "cdata" / "oldkey.p8d.txt").read_text() == "2"
    assert (game / lv.folder / "save" / "slot.sav").read_bytes() == b"love"
    assert (game / rm.folder / "EBOOT.PBP").is_file()
    assert not base.exists()          # no game left in PSPURP: its shared files went too
    assert sync.plan_sync(lib, card, PG, ids).is_empty


def test_removing_a_game_removes_folder_index_entry_and_cover(lib, card, mixed, launcher):
    b, gb = mixed["bitsy"], mixed["gb"]
    _sync(lib, card, TU, [b.id, gb.id])
    base = _base(card)
    assert (base / "library" / "covers" / f"{b.id}.png").is_file()
    _sync(lib, card, TU, [], [b.id])
    assert not (base / "games" / b.id).exists()
    assert not (base / "library" / "covers" / f"{b.id}.png").exists()
    assert [e["id"] for e in _index(card)["games"]] == [gb.id]
    assert (base / "library" / "covers" / f"{gb.id}.png").is_file()


def test_manage_delete_updates_the_index(lib, card, mixed, launcher):
    from pspurp.core import manage
    b, gb = mixed["bitsy"], mixed["gb"]
    _sync(lib, card, TU, [b.id, gb.id])
    cg = sync.locate_game(lib, b.id, card)
    assert cg.in_pspurp and cg.icon0_png[:4] == b"\x89PNG"
    manage.delete_card_game(cg, card, lib)
    assert [e["id"] for e in _index(card)["games"]] == [gb.id]


def test_launcher_missing_is_a_plain_error(lib, card, mixed, monkeypatch, tmp_path):
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: tmp_path / "nope" / "EBOOT.PBP")
    with pytest.raises(SyncError, match="PSPURP launcher"):
        sync.plan_sync(lib, card, TU, [mixed["gb"].id])


def test_export_pspurp_tree(lib, mixed, launcher, tmp_path):
    out = export_for_psp(lib, [mixed["gba"].id, mixed["pico8"].id], tmp_path / "exp", TU)
    base = out / "PSP" / "GAME" / "PSPURP"
    idx = json.loads((base / "library" / "index.json").read_text())
    assert sorted(e["system"] for e in idx["games"]) == ["gba", "pico8"]
    assert (base / "EBOOT.PBP").is_file() and (base / "players" / "pico8" / "EBOOT.PBP").is_file()
    assert (base / "games" / mixed["gba"].id / "goodboy-demo-en.gba").is_file()
    assert (base / "library" / "covers" / f"{mixed['gba'].id}.png").is_file()
    assert (out / "PSP" / "GAME" / "RetroArch" / "EBOOT.PBP").is_file()


def test_refresh_runtimes_script(tmp_path):
    rt = tmp_path / "runtimes"
    (rt / "pspurp-launcher").mkdir(parents=True)
    (rt / "runtimes.json").write_text(json.dumps({"pspurp-launcher": {"files": {}, "version": ""}}))
    make_fake_engine(rt / "pspurp-launcher" / "EBOOT.PBP")
    (rt / "pspurp-launcher" / "LICENSE").write_text("MIT")
    sys.path.insert(0, str(ROOT / "packaging"))
    try:
        import refresh_runtimes
        meta = refresh_runtimes.refresh(rt, ["pspurp-launcher"])
    finally:
        sys.path.remove(str(ROOT / "packaging"))
    e = meta["pspurp-launcher"]
    assert list(e["files"]) == ["EBOOT.PBP"] and len(e["files"]["EBOOT.PBP"][1]) == 64
    assert re.fullmatch(r"[0-9a-f]{12}", e["version"])
    bundled = json.loads((ROOT / "pspurp" / "runtimes" / "runtimes.json").read_text())
    assert "pspurp-launcher" in bundled


def test_two_way_sync_into_pspurp(lib, card, mixed, launcher):
    from pspurp.core import twoway
    lib_ids = {r.id for r in lib.games()}
    plan = twoway.plan_two_way(lib, card, TU)
    assert "PSPURP" in plan.runtime_label and plan.runtime_bytes > 0
    res = twoway.run_two_way(plan, twoway.Selection.proposed(plan), lib=lib)
    assert not res.failed, res.failed
    assert {e["id"] for e in _index(card)["games"]} == lib_ids
    assert twoway.plan_two_way(lib, card, TU).is_empty


def test_hand_installed_pico8_is_taken_over_with_its_saves(lib, card, mixed, launcher):
    from pspurp.core import systems
    p8 = mixed["pico8"]
    hand = card / "PSP" / "GAME" / "STARHOP"
    hand.mkdir()
    shutil.copyfile(systems.PICO8.engine_eboot(), hand / "EBOOT.PBP")
    shutil.copyfile(lib.game_dir(p8.id) / "starhop.p8", hand / "starhop.p8")
    systems.base.write_launch_file(hand, "pico8", "starhop.p8")
    (hand / "cdata").mkdir()
    (hand / "cdata" / "mine.p8d.txt").write_text("7")
    assert sync.card_status(lib, card, TU).hand_copied.get(p8.id) is not None
    _sync(lib, card, TU, [p8.id])
    g = _base(card) / "games" / p8.id
    assert not hand.exists() and (g / "starhop.p8").is_file() and not (g / "EBOOT.PBP").exists()
    assert (_base(card) / "players" / "pico8" / "cdata" / "mine.p8d.txt").read_text() == "7"
    assert [sf.label for sf in sync.locate_game(lib, p8.id, card).save_files()] == ["cdata/mine.p8d.txt"]


def test_engine_settings_reach_the_shared_engine(lib, card, mixed, launcher):
    """Started by the launcher, EasyRPG reads players/easyrpg/config.ini: it is seeded from EasyRPG/config.ini
    and the app's button settings are written to both."""
    from pspurp.core import engine_config
    old = card / "PSP" / "GAME" / "EasyRPG" / "config.ini"
    old.parent.mkdir(parents=True)
    old.write_text("[Input]\nDECISION=JOY_X\n", encoding="utf-8")
    _sync(lib, card, TU, [mixed["rpgmaker"].id])
    shared = _base(card) / "players" / "easyrpg" / "config.ini"
    assert shared.read_text(encoding="utf-8") == old.read_text(encoding="utf-8")
    shared.write_text("[Input]\nDECISION=JOY_Y\n", encoding="utf-8")  # changed in the engine's own menu
    _sync(lib, card, TU, [mixed["rpgmaker"].id])
    assert "JOY_Y" in shared.read_text(encoding="utf-8")  # never overwritten by a sync
    cfg = engine_config.EngineConfig.load(card)
    assert cfg.bindings()["DECISION"] == ["JOY_Y"]  # the PSPURP file wins
    cfg.set_buttons("DECISION", ["Cross"])
    cfg.save(card)
    for p in (old, shared):
        assert "DECISION=JOY_A" in p.read_text(encoding="utf-8"), p


def test_pspurp_zeroed_game_files_are_repaired(lib, card, mixed, launcher):
    ids = [r.id for r in mixed.values()]
    _sync(lib, card, TU, ids)
    cg = sync.locate_game(lib, mixed["gb"].id, card)
    rel = next(r for r, v in cg.manifest["files"].items() if v[0] > 0 and not sync.is_save(r))
    (cg.path / rel).write_bytes(b"")
    gs = sync.card_status(lib, card, TU).games[mixed["gb"].id]
    assert gs.state == sync.SyncState.OUTDATED and gs.damaged == 1
    plan = sync.plan_sync(lib, card, TU, ids)
    (act,) = [a for a in plan.actions if a.game_id]
    assert list(act.copy) == [rel] and act.repair == 1
    _sync(lib, card, TU, ids)
    assert (cg.path / rel).stat().st_size == cg.manifest["files"][rel][0]
    assert sync.plan_sync(lib, card, TU, ids).is_empty


def test_launcher_usb_session_puts_its_folder_files_in_pending(lib, card, mixed, launcher):
    """During the launcher's own Connect to PC the running launcher's folder is not rewritten: its EBOOT and
    pspurp.json go to PSP/PSPURP/pending/ (the launcher moves them in after the export); players still go in place."""
    marker = Path(card).joinpath(*pspurp.USB_SESSION_REL)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("launcher-connect\n")
    plan = pspurp.plan_base(card, {r.system for r in mixed.values()}, lib.engine_for(mixed["gb"].id, None), lib)
    pspurp.install_base(plan)
    base, pending = _base(card), Path(card).joinpath(*pspurp.PENDING_REL)
    assert (pending / "EBOOT.PBP").is_file() and (pending / "pspurp.json").is_file()
    assert not (base / "EBOOT.PBP").exists() and not (base / "pspurp.json").exists()
    assert any(p.name == "EBOOT.PBP" for p in (base / "players").rglob("*"))


# ---- LÖVE physics player ----------------------------------------------------------------------------------
def _love_game(root: Path, name: str, main: str) -> Path:
    g = root / name
    g.mkdir(parents=True)
    (g / "main.lua").write_text(main)
    (g / "conf.lua").write_text(f'function love.conf(t) t.window.title = "{name}" t.identity = "{name}" end\n')
    return g


def test_exact_fraction_wait_gets_the_precise_player_and_the_setting_overrides(tmp_path, lib, card, launcher):
    """A LÖVE game that steps a value by a fraction and waits for an exact result starts from players/love-precise
    (double numbers); the game's Numbers setting forces either player; physics wins over precise."""
    wait = "function love.update() if a ~= 2 then a = a + 2/255 end end\n"
    prec = import_game(_love_game(tmp_path / "src", "prec", "a = 0\n" + wait), lib)
    assert prec.player == "love-precise" and lib.get(prec.id).player == "love-precise"
    assert "love_precise" in [i["code"] for i in lib.get(prec.id).report.get("issues", [])]
    _sync(lib, card, TU, [prec.id])
    base = _base(card)
    assert ((base / "players/love-precise/EBOOT.PBP").read_bytes()
            == pspurp.bundled_runtime("love-precise", "EBOOT.PBP").read_bytes())
    assert (base / "players/love-precise/love_psp.lua").is_file() and (base / "players/love-precise/default.ttf").is_file()
    launch = {e["id"]: e["launch"] for e in _index(card)["games"]}
    assert launch[pspurp.card_id(prec.id)]["eboot"] == "ms0:/PSP/GAME/PSPURP/players/love-precise/EBOOT.PBP"
    assert lib.set_numbers(prec.id, "fast").player == "" and lib.get(prec.id).numbers == "fast"
    assert lib.refresh(prec.id).player == ""                      # the setting survives a refresh
    assert lib.set_numbers(prec.id, "").player == "love-precise"
    plain = import_game(_love_game(tmp_path / "src", "plain2", "function love.draw() end\n"), lib)
    assert plain.player == "" and lib.set_numbers(plain.id, "precise").player == "love-precise"
    both = import_game(_love_game(tmp_path / "src", "both", "w = love.physics.newWorld(0, 1)\n" + wait), lib)
    assert both.player == "love-physics"
    with pytest.raises(ValueError):
        lib.set_numbers(plain.id, "double")
    assert pspurp.need_key("love", "love-precise") == "love-precise"


def test_physics_game_gets_the_physics_player(tmp_path, lib, card, launcher):
    """A LÖVE game whose code uses love.physics is recorded with the physics player, starts from
    players/love-physics (only installed when such a game is on the card), and the usual players/love stays small."""
    plain = import_game(_love_game(tmp_path / "src", "plain", "function love.draw() end\n"), lib)
    phys = import_game(_love_game(tmp_path / "src", "phys",
                                  "local lp = love.physics\nfunction love.load() w = lp.newWorld(0, 9.81) end\n"), lib)
    assert plain.player == "" and phys.player == "love-physics"
    assert lib.get(phys.id).player == "love-physics"            # saved on the record
    _sync(lib, card, TU, [plain.id])
    base = _base(card)
    assert (base / "players/love/EBOOT.PBP").is_file() and not (base / "players/love-physics").exists()
    _sync(lib, card, TU, [phys.id])
    for rel in ("players/love-physics/EBOOT.PBP", "players/love-physics/love_psp.lua",
                "players/love-physics/LOVE-WrapLua/core/loader.lua", "players/love-physics/default.ttf"):
        assert (base / rel).is_file(), rel
    assert ((base / "players/love-physics/EBOOT.PBP").read_bytes()
            == pspurp.bundled_runtime("love-physics", "EBOOT.PBP").read_bytes())
    assert (base / "players/love/EBOOT.PBP").read_bytes() == pspurp.bundled_runtime("love", "EBOOT.PBP").read_bytes()
    launch = {e["id"]: e["launch"] for e in _index(card)["games"]}
    assert launch[pspurp.card_id(phys.id)]["eboot"] == "ms0:/PSP/GAME/PSPURP/players/love-physics/EBOOT.PBP"
    assert launch[pspurp.card_id(plain.id)]["eboot"] == "ms0:/PSP/GAME/PSPURP/players/love/EBOOT.PBP"
    gm = json.loads((base / "games" / phys.id / "pspurp.json").read_text())
    assert gm["player"] == "love-physics" and "player" not in json.loads(
        (base / "games" / plain.id / "pspurp.json").read_text())
    assert not sync.plan_sync(lib, card, TU).actions or all(
        a.kind != sync.ActionKind.PSPURP for a in sync.plan_sync(lib, card, TU).actions)


def test_only_physics_games_install_only_the_physics_player(tmp_path, lib, card, launcher):
    phys = import_game(_love_game(tmp_path / "src", "phys", "world = love.physics.newWorld(0, 300)\n"), lib)
    _sync(lib, card, TU, [phys.id])
    base = _base(card)
    assert (base / "players/love-physics/EBOOT.PBP").is_file() and not (base / "players/love").exists()


def test_physics_player_after_the_library_learns_it(tmp_path, lib, card, launcher):
    """A game already on the card that turns out to need physics (an older library, re-checked): the next sync
    brings the physics player and points its index entry at it."""
    rec = import_game(_love_game(tmp_path / "src", "arr", "world = love.physics.newWorld(0, 300)\n"), lib)
    rec.player = ""
    lib.save()
    _sync(lib, card, TU, [rec.id])
    assert not (_base(card) / "players/love-physics").exists()
    rec.player = "love-physics"
    lib.save()
    plan = sync.plan_sync(lib, card, TU)
    assert any(a.kind == sync.ActionKind.PSPURP for a in plan.actions)
    res = sync.run_sync(plan)
    assert not res.failed, res.failed
    assert (_base(card) / "players/love-physics/EBOOT.PBP").is_file()
    assert _index(card)["games"][0]["launch"]["eboot"].endswith("/players/love-physics/EBOOT.PBP")


def test_launch_entry_and_need_key_for_variant_players():
    assert pspurp.launch_entry("love", "g", player="love-physics")["eboot"].endswith("/players/love-physics/EBOOT.PBP")
    assert pspurp.launch_entry("love", "g")["eboot"].endswith("/players/love/EBOOT.PBP")
    assert pspurp.launch_entry("pico8", "g", "a.p8", player="love-physics")["eboot"].endswith("/players/pico8/EBOOT.PBP")
    assert pspurp.need_key("love", "love-physics") == "love-physics"
    assert pspurp.need_key("love", "") == "love" and pspurp.need_key("ags", "love-physics") == "ags"


def test_bundled_love_players_are_the_small_and_the_physics_build():
    """runtimes/love is built without Box2D (~1.03 MB with -O3 -flto: every LÖVE game keeps ~0.55 MB more heap);
    runtimes/love-physics is the PHYSICS=1 build; both are listed in runtimes.json."""
    small = pspurp.bundled_runtime("love", "EBOOT.PBP").read_bytes()
    big = pspurp.bundled_runtime("love-physics", "EBOOT.PBP").read_bytes()
    assert len(small) < 1100 * 1024 < len(big)
    assert b"b2World" not in small and b"physics player" in pspurp.bundled_runtime(
        "love", "wrapper", "love_psp.lua").read_bytes()
    meta = json.loads((ROOT / "pspurp" / "runtimes" / "runtimes.json").read_text())
    assert meta["love-physics"]["files"]["EBOOT.PBP"][0] == len(big)
    assert meta["love"]["files"]["EBOOT.PBP"][0] == len(small)


def test_older_library_records_learn_the_physics_player(tmp_path, lib):
    from pspurp.core.library import Library
    from pspurp.core.systems import love as lovemod
    rec = import_game(_love_game(tmp_path / "src", "arr", "world = love.physics.newWorld(0, 300)\n"), lib)
    rec.player, rec.love_checked = "", 2
    lib.save()
    again = Library(lib.root).get(rec.id)
    assert again.player == "love-physics" and again.love_checked == lovemod.LOVE_CHECK


def test_launcher_usb_session_reads_the_waiting_manifest(lib, card, mixed, launcher):
    """In a launcher USB session our manifest waits in PSP/PSPURP/pending/: a player already written is not offered
    again because the old manifest in PSP/GAME/PSPURP names its previous hash."""
    eng = Path(sync.paths.engine_eboot())
    _sync(lib, card, Layout.PSPURP, [r.id for r in mixed.values()])
    base = pspurp.card_dir(card)
    m = json.loads((base / pspurp.MANIFEST).read_text())
    rel = next(r for r in m["files"] if r.startswith("players/") and r.endswith("EBOOT.PBP"))
    stale = dict(m)
    stale["files"] = dict(m["files"], **{rel: [m["files"][rel][0], "0" * 64]})
    (base / pspurp.MANIFEST).write_text(json.dumps(stale))
    pend = card.joinpath(*pspurp.PENDING_REL)
    pend.mkdir(parents=True)
    (pend / pspurp.MANIFEST).write_text(json.dumps(m))
    needs = {pspurp.card_need(cg, lib) for cg in pspurp.live_games(card)}
    assert rel not in pspurp.plan_base(card, needs, eng, lib).files
    (pend / pspurp.MANIFEST).unlink()                     # no waiting manifest: the card file itself is looked at
    assert rel not in pspurp.plan_base(card, needs, eng, lib).files


def test_itch_cover_after_a_late_match_reaches_the_card_without_recopying(lib, card, mixed, launcher):
    """A game synced with its automatic cover, then matched to itch: the next sync rewrites only the launcher
    cover + index (the game is Outdated through its meta hash; no game file is copied again)."""
    import io
    from pspurp.core import itch, itch_automatch as am
    rec = mixed["love"]
    ids = [r.id for r in mixed.values()]
    _sync(lib, card, TU, ids)
    cov = _base(card) / "library" / "covers" / f"{rec.id}.png"
    before = cov.read_bytes()
    buf = io.BytesIO()
    pic = Image.new("RGB", (315, 250), (220, 40, 160))     # itch covers are 315x250: not wide
    pic.paste((255, 255, 255), (0, 0, 315, 30))
    pic.save(buf, "PNG")
    link = am.ManualLink(itch.ItchGame(url="https://x.itch.io/love-test", title="Love Test", game_id=3), buf.getvalue())
    assert am.apply_manual(lib, rec.id, link)
    assert sync.card_status(lib, card, TU).games[rec.id].state == sync.SyncState.OUTDATED
    plan = sync.plan_sync(lib, card, TU, ids)
    assert [a.game_id for a in plan.actions if a.game_id] == [rec.id] and not plan.actions[-1].copy
    assert plan.bytes_to_write < 50_000
    _sync(lib, card, TU, ids)
    after = cov.read_bytes()
    assert after != before
    with Image.open(io.BytesIO(after)) as im:
        assert im.convert("RGB").getpixel((72, 40)) == (220, 40, 160)
    assert sync.plan_sync(lib, card, TU, ids).is_empty
