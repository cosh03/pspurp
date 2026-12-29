"""A file or folder that is there but can't be read is never "not there": nothing replaces it, no list loses it."""
import builtins
import errno
import io
import json
import os
from pathlib import Path

import pytest

from conftest import make_game
from pspurp.core import (Library, backup, backup_items, controls, engine_config, manage, originals, originals_store as OS,
                         psp_device, pspurp, saves, storage, sync, there, unread)
from pspurp.core.errors import PSPURPError
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout
from test_storage_backup import _held, _mirror, _put, setup  # noqa: F401 - setup: a fixture


@pytest.fixture
def bad(monkeypatch):
    """bad(path…): every look at these paths, or at anything in them, is an I/O error; bad() ends that."""
    broken: list[str] = []
    content = [False]

    def guard(fn, opens):
        def f(p=".", *a, **k):
            s = "" if isinstance(p, int) else os.fspath(p)
            s = s.decode() if isinstance(s, bytes) else s
            if (opens or not content[0]) and any(s == b or s.startswith(b + os.sep) for b in broken):
                raise OSError(errno.EIO, "Input/output error", s)
            return fn(p, *a, **k)
        return f
    for mod, name in ((os, "stat"), (os, "listdir"), (os, "scandir"), (io, "open"), (builtins, "open")):
        monkeypatch.setattr(mod, name, guard(getattr(mod, name), name == "open"))

    def set_(*paths, content_only=False):
        broken[:], content[0] = [str(p) for p in paths], content_only
    return set_


@pytest.fixture
def game(lib, tmp_path):
    rec = import_game(make_game(tmp_path / "src" / "Alpha"), lib)
    (lib.game_dir(rec.id) / "Language/ro").mkdir(parents=True)
    (lib.game_dir(rec.id) / "Language/ro/a.po").write_bytes(b"my words")
    lib.refresh(rec.id)
    return rec


@pytest.fixture
def on_card(lib, card, game):
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [game.id])).failed
    d = pspurp.games_dir(card) / pspurp.card_id(game.id)
    (d / "Save01.lsd").write_bytes(b"progress")
    return d


# ---- the library -----------------------------------------------------------------------------------------------------
def test_a_game_folder_that_cant_be_read_stays_in_the_library(lib, game, bad):
    bad(lib.entry_dir(game.id))
    again = Library(lib.root)
    assert game.id in again
    again.save()
    bad()
    assert game.id in Library(lib.root)


def test_a_library_list_that_cant_be_read_is_no_new_library(lib, game, bad):
    bad(lib.root / "library.json")
    with pytest.raises(PSPURPError):
        Library(lib.root)


def test_files_that_cant_be_read_dont_leave_the_games_list(lib, game, bad):
    before = lib.file_index(game.id)
    bad(lib.game_dir(game.id) / "Language")
    assert originals.check(lib, [game.id]) == [] and lib.file_index(game.id) == before
    with pytest.raises(OSError):
        lib.refresh(game.id)
    os.utime(lib.game_dir(game.id) / "RPG_RT.ldb", (1, 1))
    bad(lib.game_dir(game.id) / "RPG_RT.ldb")
    with pytest.raises(OSError):
        lib.update_index(game.id, ["RPG_RT.ldb"], [], {})
    assert lib.file_index(game.id) == before


def test_free_up_keeps_everything_when_the_translations_cant_be_read(lib, game, bad):
    gdir = lib.game_dir(game.id)
    bad(gdir / "Language")
    with pytest.raises(OSError):
        storage.free_up(lib, game.id, storage.NONE)
    bad()
    assert (gdir / "Language/ro/a.po").read_bytes() == b"my words" and game.files_state == storage.FULL


def test_copy_back_from_the_psp_brings_no_half_game(lib, card, game, on_card, bad):
    saves.backup_saves(lib, game.id, card)
    storage.free_up(lib, game.id, storage.NONE)
    (on_card / "pspurp.json").unlink()                       # a hand copy: no list says what belongs to it
    d = on_card.rename(card / "PSP/GAME/Alpha")
    bad(d / "Map")
    (d / "Map").mkdir(exist_ok=True)
    if storage.card_copy(lib, game.id, card) is None:
        pytest.fail("the hand copy isn't seen")
    with pytest.raises((OSError, PSPURPError)):
        storage.restore_from_card(lib, game.id, card)
    assert game.files_state == storage.NONE


# ---- originals kept elsewhere ----------------------------------------------------------------------------------------
def test_the_list_of_zips_a_backup_needs_isnt_replaced(tmp_path, bad):
    OS.pin(tmp_path, [{"store": "s", "archive": "a.zip"}])
    before = (tmp_path / OS.HOLDER).read_bytes()
    bad(tmp_path / OS.HOLDER)
    with pytest.raises(OS.OriginalsError):
        OS.holder_id(tmp_path)
    with pytest.raises(OS.OriginalsError):
        OS.pin(tmp_path, [{"store": "s", "archive": "b.zip"}])
    bad()
    assert (tmp_path / OS.HOLDER).read_bytes() == before


def test_free_up_keeps_a_record_that_cant_be_read(lib, game, bad):
    f = lib.entry_dir(game.id) / OS.RECORD
    f.write_text(json.dumps({"store": "s", "archive": "a.zip", "files": {}}))
    game.system = "godot"
    bad(f)
    with pytest.raises(OSError):
        storage.free_up(lib, game.id, storage.PSP_ONLY)
    assert game.files_state == storage.FULL
    bad()
    assert f.exists()


# ---- games on the memory stick ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("what", ["Save01.lsd", ""])
@pytest.mark.parametrize("keep", [False, True])
def test_no_delete_when_the_saves_cant_be_read(lib, card, game, on_card, bad, what, keep):
    cg = sync.locate_game(lib, game.id, card)
    bad(on_card / what if what else on_card, content_only=bool(what))      # (listed, but a bad sector in it)
    with pytest.raises(PSPURPError):
        manage.delete_card_game(cg, card, lib, keep_saves=keep)
    bad()
    assert (on_card / "Save01.lsd").read_bytes() == b"progress" and (on_card / "RPG_RT.ldb").exists()


def test_the_launchers_list_keeps_a_game_whose_manifest_cant_be_read(lib, card, game, on_card, bad):
    index = pspurp.card_dir(card) / pspurp.INDEX_REL
    before = json.loads(index.read_text())["games"]
    assert before
    bad(on_card / "pspurp.json")
    sync.refresh_pspurp_index(lib, card)
    assert json.loads(index.read_text())["games"] == before
    bad(pspurp.games_dir(card))
    sync.refresh_pspurp_index(lib, card)
    assert json.loads(index.read_text())["games"] == before


def test_no_second_launcher_beside_one_that_cant_be_read(lib, card, game, on_card, bad):
    bad(pspurp.card_dir(card) / "pspurp.json")
    with pytest.raises(PSPURPError):
        pspurp.plan_base(card, {"rpgmaker"}, None, lib)


def test_the_sticks_choices_arent_replaced(card, bad):
    f = card / "PSP/PSPURP.JSON"
    f.write_text(json.dumps({"layout": "pspurp", "install_dir": "CAT_x/PSPURP"}))
    before = f.read_bytes()
    bad(f)
    for write in (lambda: psp_device.write_card_model(card, None), lambda: pspurp.write_install_choice(card, "PSPURP"),
                  lambda: sync.write_card_layout_choice(card, Layout.PSPURP)):
        with pytest.raises(PSPURPError):
            write()
    bad()
    assert f.read_bytes() == before


def test_a_psp_go_keeps_its_drive(card, bad):
    home = card.joinpath(*pspurp.HOME_REL)
    _put(home, b"ef0:/PSP/GAME/PSPURP\n")
    bad(home)
    with pytest.raises(PSPURPError):
        pspurp.write_install_choice(card, "PSPURP")
    bad()
    assert home.read_bytes().startswith(b"ef0:")


def test_the_engines_own_settings_arent_seeded_over(card, bad):
    mine = _put(pspurp.card_dir(card) / "players/easyrpg/config.ini", b"[Input]\nmine=1\n")
    _put(engine_config.config_path(card), b"[Input]\nother=1\n")
    bad(mine)
    pspurp._seed_engine_config(card)
    with pytest.raises(OSError):
        engine_config.EngineConfig.load(card)
    bad()
    assert mine.read_bytes() == b"[Input]\nmine=1\n"


# ---- controls --------------------------------------------------------------------------------------------------------
def test_presets_that_cant_be_read_arent_replaced(lib, card, bad):
    m = controls.add_user_preset(lib, controls.Mapping(engine="easyrpg", name="Mine", inputs={"CROSS": "rpg:decision"}))
    f = controls.user_presets_file(lib)
    before = f.read_bytes()
    _put(controls.card_presets_path(card, create=True), controls.card_presets_text(lib).replace(m.id, m.id + "-psp").encode())
    bad(f)
    with pytest.raises(PSPURPError):
        controls.add_user_preset(lib, controls.Mapping(engine="easyrpg", name="Second"))
    with pytest.raises(PSPURPError):
        controls.import_card_presets(lib, card)
    bad()
    assert f.read_bytes() == before


def test_controls_on_the_card_that_cant_be_read_stay(lib, card, game, on_card, bad):
    f = _put(on_card / controls.CONTROLS_FILE, b"engine = easyrpg\ncross = rpg:cancel\n")
    controls.set_assignment(lib, game.id, controls.DEFAULT_PRESET["easyrpg"], {"CROSS": "rpg:decision"})
    bad(f)
    assert controls.import_from_card(lib, card).imported == []
    controls.write_to_card(lib, card)
    bad()
    assert f.read_bytes() == b"engine = easyrpg\ncross = rpg:cancel\n"


def test_a_placeholder_is_no_controls_file(lib, card, game, on_card):
    from pspurp.core.shadow import write_placeholder
    f = on_card / controls.CONTROLS_FILE
    write_placeholder(f, "x", 500, "")
    mine = dict(game.controls)
    assert controls.import_from_card(lib, card).imported == [] and game.controls == mine


# ---- backups ---------------------------------------------------------------------------------------------------------
def test_a_backup_names_an_old_copy_of_a_save(lib, setup, card, tmp_path):  # noqa: F811
    """The last check couldn't read the newer save: the one from before is no entry in the save history."""
    places, a = setup
    d = card / "PSP/GAME/PSPURP/games/one"
    _put(d / "Save01.lsd", b"save from before")
    sync.write_manifest(d, {"app": "PSPURP", "kind": "game", "game_id": a.id, "title": "One", "files": {}})
    sh, _fs = _mirror(lib, card)
    rel = "PSP/GAME/PSPURP/games/one/Save01.lsd"
    assert any("/saves/" in n for n, _p in backup_items.psp_saves(sh.root.parent, lib.root))
    sh.meta["unread"] = {rel: "I/O error"}
    sh.save()
    left: list = []
    names = [n for n, _p in backup_items.psp_saves(sh.root.parent, lib.root, left)]
    assert not any(n.startswith("games/") for n in names) and any(n.endswith(rel) for n in names)
    assert any(x["path"].endswith(rel) and "from before" in x["why"] for x in left)


def test_a_folder_that_cant_be_read_isnt_left_out_in_silence(lib, setup, card, tmp_path, bad):  # noqa: F811
    places, a = setup
    bad(lib.saves_dir(a.id) / "20260101-120000")
    with pytest.raises(PSPURPError, match="can't be read"):
        backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)


def test_a_mirror_folder_that_cant_be_read_is_named(lib, setup, card, tmp_path, bad):  # noqa: F811
    places, _a = setup
    _put(card / "PSP/SAVEDATA/GAME1/DATA.BIN", b"d" * 50)
    sh, _fs = _mirror(lib, card)
    bad(sh.card_root / "PSP/SAVEDATA")
    damaged: list = []
    backup_items.psp_saves(sh.root.parent, lib.root, [], damaged=damaged)
    assert any(d["path"].endswith("PSP/SAVEDATA") for d in damaged)
    bad(sh.root.parent)
    damaged.clear()
    backup_items.psp_saves(sh.root.parent, lib.root, [], damaged=damaged)
    assert damaged


@pytest.mark.parametrize("what", ["library.json", "saves"])
def test_a_restore_stops_when_this_pcs_library_cant_be_read(lib, setup, tmp_path, monkeypatch, bad, what):  # noqa: F811
    places, a = setup
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    b = import_game(make_game(tmp_path / "src" / "Beta"), lib)             # only on this PC
    real, target = backup._swap_in, lib.root / "library.json" if what == "library.json" else lib.saves_dir(a.id)

    def swap(*args):                      # the disk fails after the safety backup
        bad(target)
        return real(*args)
    monkeypatch.setattr(backup, "_swap_in", swap)
    with pytest.raises(PSPURPError):
        backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    bad()
    again = Library(lib.root)
    assert b.id in again and a.id in again and saves.list_backups(again, a.id)


def test_there_tells_missing_from_unreadable(tmp_path, bad):
    f = _put(tmp_path / "a/f", b"x")
    assert there.is_file(f) and not there.exists(tmp_path / "no") and not there.is_dir(f / "below")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    assert not there.exists(tmp_path / "loop") and list(there.files(tmp_path)) == [f]
    bad(tmp_path / "a")
    for look in (there.exists, there.is_file, there.is_dir, there.read_bytes, there.listdir, lambda p: list(there.files(p))):
        with pytest.raises(OSError):
            look(tmp_path / "a")
