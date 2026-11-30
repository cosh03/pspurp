"""Card detection, sync status/plan/run, saves, export, engine config, updates."""
import json
import zipfile
from pathlib import Path

import pytest

from conftest import make_fake_engine, make_game
from pspurp.core import card as cardmod
from pspurp.core import engine_config, pbp, saves, sync, updates
from pspurp.core.errors import CardError, PSPURPError, SyncError
from pspurp.core.export import export_for_psp
from pspurp.core.importer import import_game
from pspurp.core.jobs import CancelToken
from pspurp.core.settings import Layout
from pspurp.core.sync import ActionKind, SyncState

PG, LA = Layout.PER_GAME, Layout.PSPURP


@pytest.fixture
def two_games(lib, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha Game", full_package=True), lib)
    b = import_game(make_game(tmp_path / "s2" / "Beta", title="Beta: The Sequel?", full_package=True), lib)
    return a, b


def _status(lib, card, layout=PG):
    return {gid: gs.state for gid, gs in sync.card_status(lib, card, layout).games.items()}


# ---- card detection -------------------------------------------------------
def test_find_cards(tmp_path, card):
    other = tmp_path / "usbstick"
    other.mkdir()
    lower = tmp_path / "lower"
    (lower / "psp").mkdir(parents=True)
    found = cardmod.find_cards([card, other, lower, tmp_path / "missing"])
    assert [c.root for c in found] == [card, lower]
    assert found[0].free_bytes > 0 and found[0].total_bytes >= found[0].free_bytes
    with pytest.raises(CardError):
        cardmod.card_from_path(other)
    with pytest.raises(CardError):
        cardmod.card_from_path(tmp_path / "nope")


def test_default_search_roots_are_paths():
    assert all(isinstance(p, Path) for p in cardmod.default_search_roots())


# ---- per-game sync --------------------------------------------------------
def test_sync_per_game_roundtrip(lib, card, two_games):
    a, b = two_games
    assert set(_status(lib, card).values()) == {SyncState.NOT_ON_PSP}
    plan = sync.plan_sync(lib, card, PG, [a.id, b.id])
    assert [x.kind for x in plan.actions] == [ActionKind.COPY, ActionKind.COPY]
    assert plan.fits and plan.bytes_to_write > 0
    prog = []
    res = sync.run_sync(plan, progress=lambda f, m: prog.append(f))
    assert not res.failed and len(res.done) == 2 and "Eject" in res.eject_hint
    ga = card / "PSP" / "GAME" / "AlphaGame"
    gb = card / "PSP" / "GAME" / "BetaTheSequel"
    for d, t in ((ga, "Alpha Game"), (gb, "Beta: The Sequel?")):
        assert (d / "RPG_RT.ldb").exists()
        assert pbp.Pbp.read(d / "EBOOT.PBP").sfo.values["TITLE"] == t
        m = json.loads((d / "pspurp.json").read_text())
        assert m["build_hash"] and m["engine_version"] and m["app_version"]
    assert not list(card.rglob("*.pspurp-part"))
    assert set(_status(lib, card).values()) == {SyncState.SYNCED}
    assert sync.plan_sync(lib, card, PG, [a.id, b.id]).is_empty
    assert max(prog) == 1.0


def test_update_copies_only_changed_files_and_keeps_saves(lib, card, two_games):
    a, _ = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    d = card / "PSP" / "GAME" / "AlphaGame"
    (d / "Save01.lsd").write_bytes(b"my progress")
    (d / "user_notes.txt").write_text("mine")
    # edit the game in the library: change a file, add one, remove one
    gd = lib.game_dir(a.id)
    (gd / "Map0001.lmu").write_bytes((gd / "Map0001.lmu").read_bytes() + b"\x00")
    (gd / "Picture").mkdir()
    (gd / "Picture" / "new.png").write_bytes((gd / "CharSet" / "Own.png").read_bytes())
    (gd / "Music" / "Theme.mid").unlink()
    lib.refresh(a.id)
    assert _status(lib, card)[a.id] == SyncState.OUTDATED
    plan = sync.plan_sync(lib, card, PG, [a.id])
    (act,) = plan.actions
    assert act.kind == ActionKind.UPDATE
    assert sorted(act.copy) == ["Map0001.lmu", "Picture/new.png"]
    assert act.delete == ["Music/Theme.mid"]
    sync.run_sync(plan)
    assert _status(lib, card)[a.id] == SyncState.SYNCED
    assert (d / "Save01.lsd").read_bytes() == b"my progress"
    assert (d / "user_notes.txt").exists() and not (d / "Music" / "Theme.mid").exists()


def test_title_change_marks_outdated(lib, card, two_games):
    a, _ = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    lib.set_title(a.id, "Alpha Renamed")
    assert _status(lib, card)[a.id] == SyncState.OUTDATED
    plan = sync.plan_sync(lib, card, PG, [a.id])
    assert list(plan.actions[0].copy) == ["EBOOT.PBP"]
    sync.run_sync(plan)
    assert pbp.Pbp.read(card / "PSP/GAME/AlphaGame/EBOOT.PBP").sfo.values["TITLE"] == "Alpha Renamed"


def test_engine_update_marks_outdated(lib, card, two_games, app_home):
    a, _ = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    p = pbp.Pbp.read(app_home / "engine" / "EBOOT.PBP")
    p.sections["DATA.PSP"] += b"v2"
    (app_home / "engine" / "EBOOT.PBP").write_bytes(p.build())
    assert _status(lib, card)[a.id] == SyncState.OUTDATED
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    assert _status(lib, card)[a.id] == SyncState.SYNCED


def test_unknown_folder_with_same_name_is_untouched(lib, card, two_games):
    a, _ = two_games
    mine = card / "PSP" / "GAME" / "AlphaGame"
    mine.mkdir()
    (mine / "EBOOT.PBP").write_bytes(b"someone else's")
    (mine / "Save01.lsd").write_bytes(b"old")
    plan = sync.plan_sync(lib, card, PG, [a.id])
    assert plan.actions[0].dest.name == "AlphaGame2"
    sync.run_sync(plan)
    assert (mine / "EBOOT.PBP").read_bytes() == b"someone else's"
    assert _status(lib, card)[a.id] == SyncState.SYNCED


def test_remove_keeps_saves_and_unknown_files(lib, card, two_games):
    a, b = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id, b.id]))
    da = card / "PSP/GAME/AlphaGame"
    db = card / "PSP/GAME/BetaTheSequel"
    (da / "Save02.lsd").write_bytes(b"keep me")
    plan = sync.plan_sync(lib, card, PG, remove_ids=[a.id, b.id])
    assert [x.kind for x in plan.actions] == [ActionKind.REMOVE] * 2 and plan.bytes_freed > 0
    sync.run_sync(plan)
    assert (da / "Save02.lsd").read_bytes() == b"keep me"
    assert sorted(p.name for p in da.iterdir()) == ["Save02.lsd", "pspurp.json"]
    assert not db.exists()
    st = sync.card_status(lib, card, PG)
    assert st.games[a.id].state == SyncState.NOT_ON_PSP and not st.only_on_psp
    # copying again reuses the folder with the save
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    assert (da / "Save02.lsd").exists() and (da / "EBOOT.PBP").exists()
    assert _status(lib, card)[a.id] == SyncState.SYNCED


def test_only_on_psp(lib, card, two_games):
    a, _ = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    lib.remove(a.id)
    st = sync.card_status(lib, card, PG)
    assert [cg.game_id for cg in st.only_on_psp] == [a.id]
    sync.run_sync(sync.plan_sync(lib, card, PG, remove_ids=[a.id]))
    assert not sync.card_status(lib, card, PG).only_on_psp


def test_plan_not_enough_space(lib, card, two_games, monkeypatch):
    a, _ = two_games
    monkeypatch.setattr(cardmod.shutil, "disk_usage", lambda p: type("U", (), {"free": 10, "total": 100})())
    plan = sync.plan_sync(lib, card, PG, [a.id])
    assert not plan.fits
    with pytest.raises(SyncError):
        sync.run_sync(plan)


def test_verify_failure_is_reported(lib, card, two_games, monkeypatch):
    a, _ = two_games
    plan = sync.plan_sync(lib, card, PG, [a.id])
    real = sync.file_sha256
    monkeypatch.setattr(sync, "file_sha256", lambda p: "bad" if p.name == "RPG_RT.ldb" else real(p))
    res = sync.run_sync(plan)
    assert "Alpha Game" in res.failed and "didn't copy correctly" in res.failed["Alpha Game"]
    monkeypatch.setattr(sync, "file_sha256", real)
    assert _status(lib, card)[a.id] == SyncState.OUTDATED  # provisional manifest


def test_cancel_sync(lib, card, two_games):
    a, b = two_games
    t = CancelToken()
    plan = sync.plan_sync(lib, card, PG, [a.id, b.id])
    res = sync.run_sync(plan, progress=lambda f, m: t.cancel(), cancel=t)
    assert res.cancelled
    assert not list(card.rglob("*.pspurp-part"))


def test_no_psp_folder(lib, tmp_path, two_games):
    (tmp_path / "blank").mkdir()
    with pytest.raises(PSPURPError):
        sync.plan_sync(lib, tmp_path / "blank", PG, [two_games[0].id])


# ---- PSPURP cover launcher layout -------------------------------------------
def test_launcher_layout_and_switching_moves_saves(lib, card, two_games):
    from pspurp.core import pspurp
    a, b = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    (card / "PSP/GAME/AlphaGame/Save01.lsd").write_bytes(b"save")
    assert _status(lib, card, LA)[a.id] == SyncState.OUTDATED
    plan = sync.plan_sync(lib, card, LA, [a.id, b.id])
    assert ActionKind.PSPURP in [x.kind for x in plan.actions]
    res = sync.run_sync(plan)
    assert not res.failed
    root = card / "PSP/GAME/PSPURP"
    assert pbp.Pbp.read(root / "EBOOT.PBP").sfo.values["TITLE"] == "PSPURP"
    ga, gb = root / "games" / pspurp.card_id(a.id), root / "games" / pspurp.card_id(b.id)
    assert (ga / "RPG_RT.ldb").exists() and not (ga / "EBOOT.PBP").exists()
    assert (gb / "RPG_RT.ldb").exists()
    assert (ga / "Save01.lsd").read_bytes() == b"save"
    assert not (card / "PSP/GAME/AlphaGame").exists()
    assert set(_status(lib, card, LA).values()) == {SyncState.SYNCED}
    # the launcher is not reinstalled when current
    assert sync.plan_sync(lib, card, LA, [a.id, b.id]).is_empty


# ---- saves -----------------------------------------------------------------
def test_save_backup_restore_export(lib, card, two_games, tmp_path):
    a, _ = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    d = card / "PSP/GAME/AlphaGame"
    assert saves.backup_saves(lib, a.id, card) is None
    (d / "Save01.lsd").write_bytes(b"one")
    (d / "Save02.lsd").write_bytes(b"two")
    b1 = saves.backup_saves(lib, a.id, card)
    assert b1.files == ["Save01.lsd", "Save02.lsd"]
    b2 = saves.backup_saves(lib, a.id, card)
    assert [x.id for x in saves.list_backups(lib, a.id)] == [b2.id, b1.id]
    (d / "Save01.lsd").write_bytes(b"changed")
    assert saves.restore_conflicts(lib, a.id, b1.id, card) == ["Save01.lsd", "Save02.lsd"]
    with pytest.raises(PSPURPError):
        saves.restore_backup(lib, a.id, b1.id, card)
    saves.restore_backup(lib, a.id, b1.id, card, overwrite=True)
    assert (d / "Save01.lsd").read_bytes() == b"one"
    z = saves.export_backup_zip(lib, a.id, b1.id, tmp_path / "saves.zip")
    assert sorted(zipfile.ZipFile(z).namelist()) == ["Save01.lsd", "Save02.lsd"]
    assert set(saves.backup_all(lib, card)) == {a.id}
    saves.delete_backup(lib, a.id, b1.id)
    assert b1.id not in [x.id for x in saves.list_backups(lib, a.id)]


# ---- export -----------------------------------------------------------------
def test_export_folder_and_zip(lib, card, two_games, tmp_path):
    a, b = two_games
    out = export_for_psp(lib, [a.id, b.id], tmp_path / "exp", PG)
    assert (out / "READ-ME.txt").read_text().count("PSP") >= 2
    assert (out / "PSP/GAME/AlphaGame/EBOOT.PBP").exists()
    assert (out / "PSP/GAME/BetaTheSequel/pspurp.json").exists()
    z = export_for_psp(lib, [a.id], tmp_path / "exp2", LA, as_zip=True)
    names = zipfile.ZipFile(z).namelist()
    assert z.suffix == ".zip" and "READ-ME.txt" in names
    from pspurp.core import pspurp
    assert "PSP/GAME/PSPURP/EBOOT.PBP" in names and f"PSP/GAME/PSPURP/games/{pspurp.card_id(a.id)}/RPG_RT.ldb" in names
    # an exported folder copied to a card counts as synced
    import shutil
    shutil.copytree(out / "PSP", card / "PSP", dirs_exist_ok=True)
    assert set(_status(lib, card).values()) == {SyncState.SYNCED}
    with pytest.raises(PSPURPError):
        export_for_psp(lib, [], tmp_path / "x", PG)


# ---- engine config ------------------------------------------------------------
CARD_CONFIG = """[Video]
Fps=off

[Input]
UP=JOY_DPAD_UP
DECISION=JOY_B
CANCEL=JOY_A
SHIFT=JOY_Y
N9=JOY_Y
SETTINGS_MENU=JOY_START
FAST_FORWARD_A=JOY_X
GamepadSwapAbxy=1
SpeedModifierA=3

[Player]
Logging=0
"""


def test_engine_config_roundtrip(card):
    p = engine_config.config_path(card)
    assert p == card / "PSP/GAME/EasyRPG/config.ini"
    p.parent.mkdir(parents=True)
    p.write_text(CARD_CONFIG)
    cfg = engine_config.EngineConfig.load(card)
    b = cfg.button_bindings()
    # swap on: JOY_B acts as Cross
    assert b["DECISION"] == ["Cross"] and b["CANCEL"] == ["Circle"] and b["SHIFT"] == ["Square"]
    assert b["N1"] == ["L"]  # default when absent
    cfg.set_buttons("SHIFT", ["Triangle", "R"])
    with pytest.raises(ValueError):
        cfg.set_buttons("DECISION", [])
    with pytest.raises(ValueError):
        cfg.set_buttons("DECISION", ["Home"])
    cfg.save(card)
    text = p.read_text()
    assert "Fps=off" in text and "Logging=0" in text and "N9=JOY_Y" in text and "SpeedModifierA=3" in text
    assert "GamepadSwapAbxy=0" in text and "SHIFT=JOY_Y,JOY_SHOULDER_RIGHT" in text and "DECISION=JOY_A" in text
    again = engine_config.EngineConfig.load(card).button_bindings()
    assert again["DECISION"] == ["Cross"] and again["SHIFT"] == ["Triangle", "R"]


def test_engine_config_new_file(card):
    cfg = engine_config.EngineConfig.load(card)
    assert cfg.button_bindings()["DECISION"] == ["Cross"]
    cfg.save(card)
    t = engine_config.config_path(card).read_text()
    assert t.startswith("[Input]") and "CANCEL=JOY_B" in t


# ---- updates ---------------------------------------------------------------------
RELEASES = json.dumps([
    {"tag_name": "v0.2.0", "name": "PSPURP 0.2", "body": "New stuff", "html_url": "https://x/v0.2.0",
     "assets": [{"name": "RPGPocket-windows.exe", "browser_download_url": "https://x/w.exe", "size": 5},
                {"name": "RPGPocket-x86_64.AppImage", "browser_download_url": "https://x/l.AppImage", "size": 6}]},
    {"tag_name": "v9.0.0", "prerelease": True, "assets": []},
    {"tag_name": "engine-3", "name": "Engine 3", "body": "faster",
     "assets": [{"name": "EBOOT.PBP", "browser_download_url": "https://x/EBOOT.PBP", "size": 7}]},
    {"tag_name": "engine-2", "assets": [{"name": "EBOOT.PBP", "browser_download_url": "https://x/e2"}]},
    {"tag_name": "v0.0.9", "assets": []},
]).encode()


def test_update_check():
    r = updates.check_for_updates("0.1.0", fetch=lambda url: RELEASES, engine_build_installed=1)
    assert r.app.tag == "v0.2.0" and r.engine.tag == "engine-3" and not r.error
    assert r.app_download is not None
    none = updates.check_for_updates("0.2.0", fetch=lambda url: RELEASES, engine_build_installed=3)
    assert none.app is None and none.engine is None


def test_update_check_offline():
    def boom(url):
        raise OSError("no network")
    r = updates.check_for_updates("0.1.0", fetch=boom)
    assert r.app is None and r.engine is None and "internet" in r.error
    assert updates.check_for_updates("0.1.0", fetch=lambda u: b"{not json").error


def test_download_engine_update(app_home, tmp_path, lib, card, two_games):
    a, _ = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    rel = updates.check_for_updates("0.1.0", fetch=lambda url: RELEASES, engine_build_installed=1).engine
    new = make_fake_engine(tmp_path / "new.PBP")
    p = pbp.Pbp.read(new)
    p.sections["DATA.PSP"] += b"engine-3"
    path = updates.download_engine_update(rel, fetch=lambda url: p.build())
    assert path == app_home / "engine" / "EBOOT.PBP"
    assert updates.installed_engine_info()["build"] == 3
    assert _status(lib, card)[a.id] == SyncState.OUTDATED
    with pytest.raises(PSPURPError):
        updates.download_engine_update(rel, fetch=lambda url: b"garbage")


def test_version_parsing():
    assert updates.parse_version("v1.10.2") > updates.parse_version("v1.9.9")
    assert updates.engine_build("engine-12") == 12 and updates.engine_build("v1") == -1


def test_zeroed_files_on_the_card_are_repaired(lib, card, two_games):
    """A FAT repair emptied files: the build hash still matches, but sizes don't — re-copy them."""
    from pspurp.core import twoway
    a, _ = two_games
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    d = card / "PSP" / "GAME" / "AlphaGame"
    (d / "Save01.lsd").write_bytes(b"")             # an empty save is not "damage"
    (d / "Map0001.lmu").write_bytes(b"")
    (d / "RPG_RT.ldb").unlink()
    gs = sync.card_status(lib, card, PG).games[a.id]
    assert gs.state == SyncState.OUTDATED and gs.damaged == 2
    (act,) = sync.plan_sync(lib, card, PG, [a.id]).actions
    assert sorted(act.copy) == ["Map0001.lmu", "RPG_RT.ldb"] and act.repair == 2
    it = next(i for i in twoway.plan_two_way(lib, card, PG).items if i.game_id == a.id)
    assert it.game_label == "Repair 2 damaged files" and it.game_detail().startswith("Repair 2 damaged files")
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    assert (d / "Map0001.lmu").read_bytes() == (lib.game_dir(a.id) / "Map0001.lmu").read_bytes()
    st = sync.card_status(lib, card, PG).games[a.id]
    assert st.state == SyncState.SYNCED and st.damaged == 0
    assert (d / "Save01.lsd").read_bytes() == b""


def test_update_that_shrinks_a_big_file_fits_with_little_free_space(lib, card, two_games, monkeypatch):
    """The old file is deleted before the new one is written, so a shrinking update needs no extra room."""
    from pspurp.core import twoway
    a, _ = two_games
    gd = lib.game_dir(a.id)
    (gd / "big.dat").write_bytes(b"\x01" * (4 << 20))
    lib.refresh(a.id)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    d = card / "PSP" / "GAME" / "AlphaGame"
    (d / "Save01.lsd").write_bytes(b"my progress")
    (gd / "big.dat").write_bytes(b"\x02" * (1 << 20))     # repacked: much smaller
    lib.refresh(a.id)
    monkeypatch.setattr(cardmod.shutil, "disk_usage", lambda p: type("U", (), {"free": 512 << 10, "total": 8 << 20})())
    plan = sync.plan_sync(lib, card, PG, [a.id])
    (act,) = plan.actions
    assert act.copy["big.dat"].size > plan.free_bytes and act.headroom_bytes == 0
    assert plan.space_needed == 0 and plan.fits
    tw = twoway.plan_two_way(lib, card, PG)
    assert twoway.fits(tw, twoway.Selection.proposed(tw)) and twoway.selected_bytes(tw, twoway.Selection.proposed(tw)) == 0
    res = sync.run_sync(plan)
    assert not res.failed and _status(lib, card)[a.id] == SyncState.SYNCED
    assert (d / "big.dat").read_bytes() == b"\x02" * (1 << 20) and (d / "Save01.lsd").read_bytes() == b"my progress"
