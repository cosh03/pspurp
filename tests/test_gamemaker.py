"""GameMaker games made ready for the PSP: taken as they are, started with the player they bring."""
import json
import shutil
import struct
import zipfile

import pytest

from conftest import make_fake_engine
from pspurp.core import Layout, import_game, importer, psp_snapshot, pspurp, storage, sync, systems
from pspurp.core.errors import PSPURPError, UnsupportedGameError
from pspurp.core.systems import gamemaker as GM


def data_win(title: str = "Neon Alley", wad: int = 16) -> bytes:
    name = title.encode()
    gen8 = bytearray(132)
    gen8[1] = wad
    struct.pack_into("<I", gen8, 100, 16 + len(gen8) + 8 + 4)          # -> the text in STRG, past its length
    strg = struct.pack("<I", len(name)) + name + b"\0"
    body = b"GEN8" + struct.pack("<I", len(gen8)) + gen8 + b"STRG" + struct.pack("<I", len(strg)) + strg
    return b"FORM" + struct.pack("<I", len(body)) + body


def package(d, title="Neon Alley", eboot=True):
    d.mkdir(parents=True)
    (d / "data.win").write_bytes(data_win(title))
    for name, data in {"pages.t8": b"p" * 5000, "controls.txt": b"cross vk_enter\n", "song.ogg": b"OggS" * 900, "flag": b"1"}.items():
        (d / name).write_bytes(data)
    if eboot:
        make_fake_engine(d / "EBOOT.PBP")
    return d


GAME = {"data.win", "pages.t8", "controls.txt", "song.ogg", "flag"}


@pytest.fixture
def stick(lib, card, tmp_path, monkeypatch):
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)

    class S:
        base = card / "PSP" / "GAME" / "PSPURP"

        def sync(self, *ids, layout=Layout.PSPURP):
            plan = sync.plan_sync(lib, card, layout, list(ids), [])
            res = sync.run_sync(plan)
            assert not res.failed and not plan.warnings, (res.failed, plan.warnings)
            return plan

        def entry(self, rec):
            games = json.loads((self.base / "library" / "index.json").read_text(encoding="utf-8"))["games"]
            return next(e for e in games if e["id"] == pspurp.card_id(rec.id))

        def folder(self, rec):
            return self.base / "games" / pspurp.card_id(rec.id)
    return S()


def _names(d):
    return {p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()}


def test_a_ready_game_is_taken_as_it_is(tmp_path, lib):
    d = package(tmp_path / "in")
    for name in ("lastrun.log", "snap01.bmp", "snap01.txt", "input.txt", "bench.txt", "pspurp.json"):
        (d / name).write_bytes(b"x")
    (d / "save").mkdir()
    (d / "save/slot.dat").write_bytes(b"someone's")
    rec = import_game(d, lib)
    g = lib.game_dir(rec.id)
    assert (rec.system, rec.title, rec.rom) == ("gamemaker", "Neon Alley", "data.win")
    assert _names(g) == GAME | {"player/EBOOT.PBP"}
    assert all((g / n).read_bytes() == (d / n).read_bytes() for n in GAME)
    assert (g / "player/EBOOT.PBP").read_bytes() == (d / "EBOOT.PBP").read_bytes() and lib.engine_for(rec.id) == g / "player/EBOOT.PBP"


@pytest.mark.parametrize("title", ["", "game"])
def test_a_name_that_says_nothing_gives_way_to_the_folder(tmp_path, lib, title):
    rec = import_game(package(tmp_path / "neon_alley", title), lib)
    assert rec.title == "Neon Alley" and rec.title_auto


def test_zip_of_a_ready_game(tmp_path, lib):
    d = package(tmp_path / "in")
    with zipfile.ZipFile(tmp_path / "g.zip", "w") as z:
        for n in sorted(_names(d)):
            z.write(d / n, "Neon/" + n)
    with zipfile.ZipFile(tmp_path / "g.zip") as z:
        assert systems.detect_from_names(z.namelist()) == "gamemaker"
    rec = import_game(tmp_path / "g.zip", lib)
    assert rec.system == "gamemaker" and _names(lib.game_dir(rec.id)) == GAME | {"player/EBOOT.PBP"}


def test_a_damaged_game_is_refused(tmp_path, lib):
    with pytest.raises(UnsupportedGameError) as e:
        import_game(package(tmp_path / "in", eboot=False), lib)
    assert "GameMaker" in str(e.value) and not lib.games()
    assert systems.detect_from_names(["g/data.win", "g/g.exe"]) == "gamemaker"


def test_a_damaged_player_is_refused(tmp_path, lib):
    d = package(tmp_path / "in")
    (d / "EBOOT.PBP").write_bytes((d / "EBOOT.PBP").read_bytes()[:900])
    with pytest.raises(PSPURPError, match="damaged"):
        import_game(d, lib)


def test_launcher_starts_its_own_player_and_saves_stay(tmp_path, lib, card, stick):
    rec = import_game(package(tmp_path / "in"), lib)
    stick.sync(rec.id)
    on, gid = stick.folder(rec), pspurp.card_id(rec.id)
    home = f"ms0:/PSP/GAME/PSPURP/games/{gid}"
    assert _names(on) == GAME | {"player/EBOOT.PBP", "pspurp.json", "controls-base.cfg"} and (on / "save").is_dir()
    assert (on / "player/EBOOT.PBP").read_bytes() == (lib.game_dir(rec.id) / "player/EBOOT.PBP").read_bytes()
    e = stick.entry(rec)
    assert e["system"] == "gamemaker" and e["saves_hint"] == home + "/save"
    assert e["launch"] == {"eboot": home + "/player/EBOOT.PBP", "argv0": home + "/player/EBOOT.PBP", "args": [home]}
    # played, then a newer version of the game: only what changed goes over, his files and the log stay
    for name, data in {"save/slot.dat": b"mine", "lastrun.log": b"log", "save/snap01.bmp": b"BM"}.items():
        (on / name).write_bytes(data)
    assert sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], []).is_empty
    g = lib.game_dir(rec.id)
    eb = make_fake_engine(tmp_path / "next.pbp").read_bytes() + b"newer"
    (g / "player/EBOOT.PBP").write_bytes(eb)
    (g / "song.ogg").unlink()
    lib.refresh(rec.id)
    stick.sync(rec.id)
    assert (on / "player/EBOOT.PBP").read_bytes() == eb and not (on / "song.ogg").exists()
    assert (on / "save/slot.dat").read_bytes() == b"mine" and (on / "lastrun.log").read_bytes() == b"log"
    assert [s.label for s in rec.sys.save_files(on, card)] == ["save/slot.dat"]
    snap = psp_snapshot.record(lib, card, Layout.PSPURP, sync.card_status(lib, card, Layout.PSPURP))
    assert not psp_snapshot.pending(lib, snapshot=snap).updates


def test_another_shared_player_leaves_a_games_own_one(tmp_path, lib, card, stick, monkeypatch):
    """PSPURP comes with a new shared player: the card gets it for the converted games, a game with its own keeps that one"""
    own, shared = import_game(package(tmp_path / "in"), lib), import_game(pc_game(tmp_path / "Red Square"), lib)
    stick.sync(own.id, shared.id)
    on = stick.folder(own)
    for name, data in {"save/slot.dat": b"mine", "lastrun.log": b"log", "screen.cfg": b"zoom"}.items():
        (on / name).write_bytes(data)
    keep = {n: ((on / n).read_bytes(), (on / n).stat().st_mtime_ns) for n in _names(on)}
    new = make_fake_engine(tmp_path / "newer" / "EBOOT.PBP")
    new.write_bytes(new.read_bytes() + b"a later build")
    real = pspurp.bundled_runtime
    monkeypatch.setattr(pspurp, "bundled_runtime", lambda *a: new if a == ("gamemaker", "EBOOT.PBP") else real(*a))
    plan = stick.sync(own.id, shared.id)
    assert (stick.base / "players/gamemaker/EBOOT.PBP").read_bytes() == new.read_bytes()
    assert not [a for a in plan.actions if a.game_id == own.id]
    assert {n: ((on / n).read_bytes(), (on / n).stat().st_mtime_ns) for n in _names(on)} == keep


def test_the_screen_pick_of_the_player_stays_on_the_card(tmp_path, lib):
    d = package(tmp_path / "in")
    (d / "screen.cfg").write_bytes(b"zoom")
    rec = import_game(d, lib)
    assert "screen.cfg" not in _names(lib.game_dir(rec.id)) and GM.GAMEMAKER.is_user_file("screen.cfg")


def test_with_its_own_xmb_icon_and_back(tmp_path, lib, card, stick):
    rec = import_game(package(tmp_path / "in"), lib)
    stick.sync(rec.id, layout=Layout.PER_GAME)
    on = next(p.parent for p in (card / "PSP" / "GAME").glob("*/data.win"))
    assert _names(on) == GAME | {"EBOOT.PBP", "pspurp.json", "controls-base.cfg"} and (on / "save").is_dir()
    assert sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id], []).is_empty
    (on / "save/slot.dat").write_bytes(b"mine")
    lib2 = type(lib)(tmp_path / "Other")
    new = importer.import_from_card(next(iter(sync.scan_all_games(card))), lib2)
    assert _names(lib2.game_dir(new.id)) == GAME | {"player/EBOOT.PBP"}
    rec.files_state = "none"
    shutil.rmtree(lib.game_dir(rec.id))
    lib.save()
    storage.restore_from_card(lib, rec.id, card)
    assert _names(lib.game_dir(rec.id)) == GAME | {"player/EBOOT.PBP"}
    stick.sync(rec.id)                                        # to the launcher's layout: the saves go along
    assert (stick.folder(rec) / "save/slot.dat").read_bytes() == b"mine" and not on.exists()


@pytest.mark.parametrize("layout", [Layout.PSPURP, Layout.PER_GAME])
@pytest.mark.parametrize("gone", ["data.win", "player/EBOOT.PBP"])
def test_missing_files_leave_the_card_alone(tmp_path, lib, card, stick, gone, layout):
    rec = import_game(package(tmp_path / "in"), lib)
    stick.sync(rec.id, layout=layout)
    before = _names(card)
    (lib.game_dir(rec.id) / gone).unlink()
    lib.refresh(rec.id)
    plan = sync.plan_sync(lib, card, layout, [rec.id], [])
    assert not [a for a in plan.actions if a.game_id] and all("is missing on this PC" in w for w in plan.warnings)
    assert plan.warnings or layout == Layout.PER_GAME
    assert sync.card_status(lib, card, layout).games[rec.id].state != sync.SyncState.NOT_ON_PSP and _names(card) == before


def _entry(tmp_path, card):
    """A game somebody put on the card by hand, and the small folder that starts it from there"""
    old = package(card / "PSP/GAME/NEON")
    for name in ("saves.dat", "lastrun.log"):
        (old / name).write_bytes(b"old " + name.encode())
    d = package(tmp_path / "neon")
    for name in ("data.win", "pages.t8", "song.ogg", "flag"):
        (d / name).unlink()
    (d / "data-folder.txt").write_text(f"PSP/GAME/NEON\nsize={(old / 'data.win').stat().st_size}\n")
    return old, d


def test_a_game_that_lies_on_the_card_already_is_not_copied_again(tmp_path, lib, card, stick):
    old, d = _entry(tmp_path, card)
    before = {n: ((old / n).read_bytes(), (old / n).stat().st_mtime_ns) for n in _names(old)}
    rec = import_game(d, lib)
    assert (rec.system, rec.title, rec.rom) == ("gamemaker", "Neon", "data-folder.txt")
    assert "PSP/GAME/NEON" in rec.import_notes[1]
    stick.sync(rec.id)
    on = stick.folder(rec)
    assert _names(on) == {"controls.txt", "data-folder.txt", "player/EBOOT.PBP", "pspurp.json", "controls-base.cfg"}
    assert stick.entry(rec)["launch"]["args"] == [f"ms0:/PSP/GAME/PSPURP/games/{pspurp.card_id(rec.id)}"]
    (on / "save/saves.dat").write_bytes(b"newer")
    (lib.game_dir(rec.id) / "controls.txt").write_bytes(b"cross vk_space\n")
    lib.refresh(rec.id)
    stick.sync(rec.id)
    assert (on / "save/saves.dat").read_bytes() == b"newer" and (on / "controls.txt").read_bytes() == b"cross vk_space\n"
    # off the PSP, "Free up space", off this PC: the folder it only read from is not PSPURP's
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [], [rec.id]))
    assert not res.failed and not (on / "player").exists()
    storage.free_up(lib, rec.id, storage.NONE)
    lib.remove(rec.id)
    assert {n: ((old / n).read_bytes(), (old / n).stat().st_mtime_ns) for n in _names(old)} == before


@pytest.mark.parametrize("text", ["", "\n", "ms0:", "/", "PSP/../X"])
def test_a_data_folder_that_names_none(tmp_path, lib, text):
    p = tmp_path / "data-folder.txt"
    p.write_text(text)
    assert GM.data_folder(p) == {}
    for text, want in {"ms0:/PSP/GAME/A B/\r\nsize=12\r\n": ("PSP/GAME/A B", 12), "/PSP/GAME/X": ("PSP/GAME/X", 0)}.items():
        p.write_bytes(text.encode())
        assert tuple(GM.data_folder(p).values()) == want


@pytest.mark.parametrize("data", [b"", b"FORM", b"FORM\xff\xff\xff\x7fGEN8" + b"\0" * 200, data_win()[:60], b"PK" * 300])
def test_what_is_no_data_win(tmp_path, data):
    p = tmp_path / "data.win"
    p.write_bytes(data)
    assert GM.data_win_info(p) == {}


# ---- games as they come from the PC -------------------------------------------------------------------------------
def pc_game(d, **kw):
    import numpy as np

    import gm_files
    d.mkdir(parents=True)
    page = np.full((64, 64, 4), (200, 40, 40, 255), np.uint8)
    (d / "data.win").write_bytes(gm_files.data_win([gm_files.png(page)], [(0, 0, 40, 30, 0)], sounds=(b"RIFF",), **kw))
    for name in ("Game.exe", "steam_api.dll", "levels/one.json", "Song.ogg", "options.ini", "pages.t8"):
        (d / name).parent.mkdir(exist_ok=True)
        (d / name).write_bytes(b"x" * 100)
    return d


def test_a_pc_game_is_converted_and_starts_with_the_shared_player(lib, stick, tmp_path):
    rec = import_game(pc_game(tmp_path / "Red Square" / "bin"), lib)
    assert (rec.system, rec.rom) == ("gamemaker", "data.win")
    gdir = lib.game_dir(rec.id)
    names = {p.relative_to(gdir).as_posix() for p in gdir.rglob("*") if p.is_file()}
    assert {"data.win", "pages.t8", "gamemaker.json", "levels/one.json", "song.ogg", "options.ini"} <= names
    assert not any(n.lower().endswith((".exe", ".dll")) for n in names)
    assert (gdir / "pages.t8").read_bytes()[:4] == b"MT83"              # ours, not the file of that name in the download
    assert GM.GAMEMAKER.card_copy_problem(gdir) is None and GM.GAMEMAKER.build_state(gdir) == ""
    stick.sync(rec.id)
    launch = stick.entry(rec)["launch"]
    assert launch["eboot"].endswith("/players/gamemaker/EBOOT.PBP") and launch["args"][0].endswith("/games/" + pspurp.card_id(rec.id))
    assert (stick.base / "players" / "gamemaker" / "EBOOT.PBP").is_file()
    assert (stick.folder(rec) / "pages.t8").read_bytes() == (gdir / "pages.t8").read_bytes() and (stick.folder(rec) / "save").is_dir()

    record = json.loads((gdir / "gamemaker.json").read_text())
    (gdir / "gamemaker.json").write_text(json.dumps({**record, "version": 0}))
    assert GM.GAMEMAKER.build_state(gdir) == "outdated"
    (gdir / "pages.t8").unlink()
    assert GM.GAMEMAKER.card_copy_problem(gdir) == GM.MISSING


def test_a_converted_folder_is_taken_as_it_is(lib, tmp_path):
    first = import_game(pc_game(tmp_path / "one"), lib)
    shutil.copytree(lib.game_dir(first.id), tmp_path / "copy")
    (tmp_path / "copy" / "extra.txt").write_text("1")
    again = import_game(tmp_path / "copy", lib)
    for name in ("data.win", "pages.t8", "gamemaker.json"):
        assert (lib.game_dir(again.id) / name).read_bytes() == (tmp_path / "copy" / name).read_bytes()


def test_what_the_player_cannot_do_and_what_does_not_fit(lib, tmp_path):
    from pspurp.core import gamemaker_convert as C
    from pspurp.core import psp_device as D
    small = import_game(pc_game(tmp_path / "small"), lib)
    big = import_game(pc_game(tmp_path / "big", code=b"\1\0\0\0\0shader_set\0"), lib)
    codes = lambda rec: {i.code for i in GM.GAMEMAKER.report(lib.game_dir(rec.id)).issues if i.code.startswith("gamemaker_")}  # noqa: E731
    assert codes(small) == {"gamemaker_experimental"} and codes(big) == {"gamemaker_experimental", "gamemaker_shaders"}

    models = {m.key: m for m in D.MODELS}
    least, most = C.memory_need_mb(lib.game_dir(small.id))
    assert 3 <= least < 3.1 and least <= most < 3.5 and C.memory_need_mb(tmp_path) is None
    assert D.library_memory_warnings(lib, models["1000"]) == [] and D.gamemaker_memory_verdict(None, models["1000"]) is None
    data = lib.game_dir(big.id) / "data.win"
    whole = data.read_bytes()
    data.write_bytes(whole + b"AUDO" + (20 << 20).to_bytes(4, "little") + bytes(20 << 20))     # sounds are no memory
    assert codes(big) == {"gamemaker_experimental", "gamemaker_shaders"}
    data.write_bytes(whole + b"ROOM" + (13 << 20).to_bytes(4, "little") + bytes(13 << 20))
    assert "gamemaker_memory" in codes(big)
    assert [(t, v.level) for t, v in D.library_memory_warnings(lib, models["1000"])] == [(big.title, "too_big")]
    assert D.library_memory_warnings(lib, models["2000"]) == []
    levels = [D.gamemaker_memory_verdict(need, models["2000"]).level for need in ((20, 44), (20, 46), (46, 60))]
    assert levels == ["ok", "tight", "too_big"]


def test_controls_are_offered_when_the_player_reads_them(lib, tmp_path):
    ready = import_game(package(tmp_path / "ready"), lib)
    assert not GM.GAMEMAKER.takes_controls(lib.game_dir(ready.id))
    with open(lib.game_dir(ready.id) / "player" / "EBOOT.PBP", "ab") as f:
        f.write(b"\0controls.cfg\0")
    assert GM.GAMEMAKER.takes_controls(lib.game_dir(ready.id))
    assert GM.GAMEMAKER.takes_controls(lib.game_dir(import_game(pc_game(tmp_path / "pc"), lib).id))


def test_a_game_that_is_one_windows_program(lib, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pspurp.core import gm_program as P
    data = (pc_game(tmp_path / "pc") / "data.win").read_bytes()
    exe = tmp_path / "Lone Program.exe"
    exe.write_bytes(b"MZ" + bytes(200_000) + data + bytes(5000))
    (tmp_path / "not the game's.txt").write_text("private")
    rec = import_game(exe, lib)
    assert rec.system == "gamemaker" and not (lib.game_dir(rec.id) / "not the game's.txt").exists()

    folder = tmp_path / "with files"
    (folder / "music").mkdir(parents=True)
    shutil.copyfile(exe, folder / "Game.exe")
    (folder / "music" / "one.ogg").write_bytes(b"OggS" * 9)
    (folder / "helper.dll").write_bytes(b"MZ" * 9)
    rec = import_game(folder, lib)
    names = _names(lib.game_dir(rec.id))
    assert "music/one.ogg" in names and not any(n.endswith((".exe", ".dll")) for n in names)
    assert (folder / "music" / "one.ogg").is_file() and len(list(folder.rglob("*"))) == 4        # the user's folder stays

    old = tmp_path / "old.exe"
    old.write_bytes(b"MZ" + bytes(200_000))
    monkeypatch.setattr(P.G, "is_gamemaker_exe", lambda path, step=None: 810)
    with monkeypatch.context() as m, pytest.raises(UnsupportedGameError, match=r"GameMaker 8\.1.*gmxtool"):
        m.setattr(P.paths, "bundled_tool", lambda name: None)
        import_game(old, lib)

    def convert(path, out, tool, progress, cancel, largest_picture):
        out.mkdir(parents=True)
        (out / "data.win").write_bytes(data)
        progress(0.5, "Compiling")
        return SimpleNamespace(warnings=[], code_errors=["scr_a: line 1"])
    real = P.paths.bundled_tool
    monkeypatch.setattr(P.paths, "bundled_tool", lambda name: "/tool/gmxtool" if name == "gmxtool" else real(name))
    monkeypatch.setattr(P.G, "convert_exe", convert)
    rec = import_game(old, lib)
    assert rec.system == "gamemaker" and any("GameMaker 8.1" in n for n in rec.import_notes) and any("compiled and do nothing: 1" in n for n in rec.import_notes)

    monkeypatch.undo()
    with pytest.raises(PSPURPError):
        import_game(old, lib)
    assert len(lib.games()) == 3


def test_a_linux_build_and_a_native_one(lib, tmp_path):
    d = pc_game(tmp_path / "linux")
    (d / "data.win").rename(d / "game.unx")
    rec = import_game(d, lib)
    assert (lib.game_dir(rec.id) / "data.win").is_file() and not (lib.game_dir(rec.id) / "game.unx").exists()
    with pytest.raises(UnsupportedGameError, match="native Windows code") as e:
        import_game(pc_game(tmp_path / "native", code=b""), lib)
    assert e.value.engine == "GameMaker (native code)" and len(lib.games()) == 1


def test_what_will_be_missing_is_said_before_the_conversion(lib, tmp_path, monkeypatch):
    from pspurp.core import gamemaker_convert as C
    from pspurp.core.errors import Declined
    from pspurp.core.psp_device import GAMEMAKER_ROOM_MB as ROOM
    asked, converted = [], []
    real = C.convert
    monkeypatch.setattr(C, "convert", lambda *a, **kw: converted.append(1) or real(*a, **kw))

    def ask(answer):
        def f(title, told, cancel):
            assert not converted
            asked.append((title, told))
            return answer
        return f
    import_game(pc_game(tmp_path / "plain"), lib, ask=ask(False))       # nothing to say: no question
    assert not asked and len(lib.games()) == 1

    converted.clear()
    shaders = pc_game(tmp_path / "shaders", code=b"\1\0\0\0\0shader_set\0")
    with pytest.raises(Declined):
        import_game(shaders, lib, ask=ask(False))
    assert len(lib.games()) == 1 and not converted and not list(lib.tmp_dir.glob("import-*")) and len(asked) == 1
    assert "shaders" in asked[0][1][0] and len(asked[0][1]) == 1
    rec = import_game(shaders, lib, ask=ask(True))
    assert rec in lib.games() and converted
    # the same before and after, without a picture read before
    before = C.look(shaders / "data.win")
    after = C.memory_need_mb(lib.game_dir(rec.id))
    assert before[0] == ["shaders"] and before[1] == pytest.approx(after, abs=0.1)

    # too big: by the memory of his PSP, or of any when it is not known
    told = lambda need, ram: GM.GAMEMAKER._memory_text(need, ram)       # noqa: E731
    assert told((30, 40), 64) == "" and "PSP-1000" in told((30, 40), None) and "PSP-1000" in told((30, 40), 32)
    assert "probably not start" in told((ROOM[64] + 1, 90), 64) and "may stop" in told((20, 90), 64)
    converted.clear()
    monkeypatch.setattr(C, "_need", lambda kept, pages: (50.0, 60.0))
    with pytest.raises(Declined):
        import_game(tmp_path / "plain", lib, ask=ask(False), ram_mb=64)
    assert "probably not start" in asked[-1][1][0] and not converted

    # a native game is refused, never asked about
    n = len(asked)
    with pytest.raises(UnsupportedGameError, match="native"):
        import_game(pc_game(tmp_path / "native", code=b""), lib, ask=ask(True))
    assert len(asked) == n


@pytest.mark.parametrize("record", [b'{"lacks": [{}]}', b'{"lacks": [["shaders"], null, 5], "version": "x"}', b"[" * 100000, b"\xff\xfe",
                                    b'{"lacks": {"a": 1}}', b"7", b'{"lacks": ["shaders", "nothing we know"]}'])
def test_a_record_from_elsewhere_is_not_trusted(lib, tmp_path, record):
    first = import_game(pc_game(tmp_path / "pc"), lib)
    copy = tmp_path / "copy"
    shutil.copytree(lib.game_dir(first.id), copy)
    (copy / "gamemaker.json").write_bytes(record)
    rec = import_game(copy, lib)
    codes = {i.code for i in GM.GAMEMAKER.report(lib.game_dir(rec.id)).issues if i.code.startswith("gamemaker_")}
    assert codes == {"gamemaker_experimental"} | ({"gamemaker_shaders"} if b'"nothing' in record else set())
    assert GM.GAMEMAKER.build_state(lib.game_dir(rec.id)) == ""


def test_a_converted_folder_with_other_pictures_is_refused(lib, tmp_path):
    first = import_game(pc_game(tmp_path / "pc"), lib)
    good = (lib.game_dir(first.id) / "pages.t8").read_bytes()
    for n, bad in enumerate((b"junk", b"", good[:-1], good[:8] + b"\0\0\0\0" + good[12:], b"MT82\xff\xff\0\0" + good[8:])):
        copy = tmp_path / f"copy{n}"
        shutil.copytree(lib.game_dir(first.id), copy)
        (copy / "pages.t8").write_bytes(bad)
        with pytest.raises(UnsupportedGameError, match="original game"):
            import_game(copy, lib)
    assert len(lib.games()) == 1


def test_a_damaged_data_win_is_called_damaged(lib, tmp_path):
    from pspurp.core import detect
    whole = (pc_game(tmp_path / "pc") / "data.win").read_bytes()
    for n, bad in enumerate((b"", b"FORM", whole[:200], b"\0" * 64 + whole[64:], whole[:len(whole) // 2])):
        d = tmp_path / f"bad{n}"
        d.mkdir()
        (d / "data.win").write_bytes(bad)
        with pytest.raises(UnsupportedGameError, match="damaged") as e:
            import_game(d, lib)
        assert "modern PCs" not in str(e.value)
    assert "browser version" in detect.engine_message(detect.engine_from_names(["index.html", "html5game/game.js"]), "X")
    assert not lib.games()
