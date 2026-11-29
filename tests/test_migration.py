"""The RPG Pocket / TUPRP → PSPURP rename: app data folders on the PC, and older memory sticks (renamed in place)."""
import json
import os

import pytest

from conftest import make_game
from pspurp.core import paths, pspurp, sync
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout, Settings
from pspurp.core.sync import SyncState


# ---- app data folders ------------------------------------------------------------------------------------
def _old_home(old):
    (old / "Library" / "games" / "g1").mkdir(parents=True)
    (old / "Library" / "games" / "g1" / "RPG_RT.ldb").write_bytes(b"ldb")
    (old / "rtp").mkdir()
    (old / "runlogs").mkdir()
    (old / "runlogs" / "a.log").write_text("run")
    (old / "itch-token.json").write_text('{"token": "x"}')
    (old / "settings.json").write_text(json.dumps({"layout": "tuprp", "library_dir": str(old / "Library"),
                                                   "rtp_dir": "", "extra": {"x": str(old / "rtp")}}))


def test_data_dir_is_moved_once_and_settings_follow(tmp_path):
    old, new = tmp_path / "share" / "rpg-pocket", tmp_path / "share" / "pspurp"
    _old_home(old)
    ino = os.stat(old / "Library").st_ino
    done = paths.migrate_app_data([(old, new)])
    assert len(done) == 1 and "moved" in done[0]
    assert not old.exists() and os.stat(new / "Library").st_ino == ino          # a rename, not a copy
    assert (new / "itch-token.json").is_file() and (new / "runlogs" / "a.log").read_text() == "run"
    assert (new / paths.MIGRATION_NOTE).is_file()
    s = json.loads((new / "settings.json").read_text())
    assert s["library_dir"] == str(new / "Library") and s["extra"]["x"] == str(new / "rtp")
    assert Settings.load(new / "settings.json").layout == Layout.PSPURP           # "tuprp" is read as PSPURP
    assert paths.migrate_app_data([(old, new)]) == []                             # only once


def test_data_dir_never_overwrites_an_existing_new_one(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    _old_home(old)
    new.mkdir()
    assert paths.migrate_app_data([(old, new)]) == []
    assert (old / "settings.json").is_file() and not (new / "settings.json").exists()


def test_data_dir_copy_fallback_keeps_the_old_folder(tmp_path, monkeypatch):
    old, new = tmp_path / "old", tmp_path / "new"
    _old_home(old)

    def no_rename(a, b):
        raise OSError("cross-device")
    monkeypatch.setattr(paths.os, "rename", no_rename)
    done = paths.migrate_app_data([(old, new)])
    assert "copied" in done[0]
    assert (old / "settings.json").is_file() and (old / "MOVED-TO-PSPURP.txt").is_file()    # old one kept
    assert (new / "Library" / "games" / "g1" / "RPG_RT.ldb").read_bytes() == b"ldb"


def test_home_env_old_name_still_works(tmp_path, monkeypatch):
    monkeypatch.delenv("PSPURP_HOME", raising=False)
    monkeypatch.setenv("RPG_POCKET_HOME", str(tmp_path / "h"))
    assert paths.app_data_dir() == tmp_path / "h" and paths.legacy_app_dirs() == []


def test_default_dirs_have_the_new_name(monkeypatch, tmp_path):
    monkeypatch.delenv("PSPURP_HOME", raising=False)
    monkeypatch.delenv("RPG_POCKET_HOME", raising=False)
    monkeypatch.setattr(paths.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "d"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "c"))
    assert paths.app_data_dir() == tmp_path / "d" / "pspurp" and paths.app_cache_dir() == tmp_path / "c" / "pspurp"
    assert paths.legacy_app_dirs() == [(tmp_path / "d" / "rpg-pocket", tmp_path / "d" / "pspurp"),
                                       (tmp_path / "c" / "rpg-pocket", tmp_path / "c" / "pspurp")]


# ---- memory sticks -----------------------------------------------------------------------------------------
@pytest.fixture
def two(lib, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha Game", full_package=True), lib)
    b = import_game(make_game(tmp_path / "s2" / "Beta", title="Beta Game", full_package=True), lib)
    return a, b


def _to_legacy_manifest(folder, layout=None):
    m = json.loads((folder / sync.MANIFEST).read_text())
    m["app"] = "RPG Pocket"
    if m.get("kind") == pspurp.BASE_KIND:
        m["kind"] = "tuprp"
    if layout:
        m["layout"] = layout
    (folder / sync.MANIFEST).unlink()
    (folder / sync.LEGACY_MANIFEST).write_text(json.dumps(m))


def test_tuprp_card_is_renamed_in_place(lib, card, two):
    a, b = two
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [a.id, b.id])).failed
    sync.write_card_layout_choice(card, Layout.PSPURP)
    # make it look like a card from before the rename
    g = card / "PSP/GAME"
    os.rename(g / "PSPURP", g / "TUPRP")
    t = g / "TUPRP"
    _to_legacy_manifest(t)
    for d in (t / "games").iterdir():
        _to_legacy_manifest(d, "tuprp")
    (t / "games" / pspurp.card_id(a.id) / "Save01.lsd").write_bytes(b"progress")
    prefs = json.loads((card / "PSP/PSPURP.JSON").read_text())
    (card / "PSP/PSPURP.JSON").unlink()
    (card / "PSP/RPGPOCKET.JSON").write_text(json.dumps({**prefs, "layout": "tuprp"}))
    ino = os.stat(t / "games" / pspurp.card_id(a.id)).st_ino

    # an old card still reads right before the sync
    assert sync.resolve_card_layout(card, Layout.PER_GAME) == (Layout.PSPURP, sync.LayoutSource.CHOSEN)
    assert {cg.game_id for cg in sync.scan_card(card)} == {a.id, b.id}
    assert sync.needs_migration(card)

    plan = sync.plan_sync(lib, card, Layout.PSPURP, [a.id, b.id])       # the sync migrates first
    assert not t.exists() and not (card / "PSP/RPGPOCKET.JSON").exists()
    p = g / "PSPURP"
    ga = p / "games" / pspurp.card_id(a.id)
    assert os.stat(ga).st_ino == ino and (ga / "Save01.lsd").read_bytes() == b"progress"    # renamed, save kept
    assert (ga / "pspurp.json").is_file() and not (ga / "rpgpocket.json").exists()
    assert json.loads((p / "pspurp.json").read_text())["kind"] == "pspurp"
    assert json.loads((card / "PSP/PSPURP.JSON").read_text())["layout"] == "pspurp"
    assert "TUPRP" not in (p / pspurp.INDEX_REL).read_text()
    assert not any(x.copy for x in plan.actions if x.game_id)              # nothing copied again
    assert not sync.run_sync(plan).failed
    assert {s.state for s in sync.card_status(lib, card, Layout.PSPURP).games.values()} == {SyncState.SYNCED}
    assert (ga / "Save01.lsd").read_bytes() == b"progress" and not sync.needs_migration(card)


def test_list_launcher_card_moves_to_the_cover_launcher(lib, card, two):
    a, b = two
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id])).failed
    # rebuild the removed text-list layout: PSP/GAME/RPGPocket/EBOOT.PBP + <Game title>/ (no EBOOT per game)
    g = card / "PSP/GAME"
    la = g / "RPGPocket"
    la.mkdir()
    (la / "EBOOT.PBP").write_bytes(b"picker")
    import hashlib
    (la / "rpgpocket.json").write_text(json.dumps({"app": "RPG Pocket", "kind": "launcher",
                                                   "sha": hashlib.sha256(b"picker").hexdigest()}))
    for rec, title in ((a, "Alpha Game"), (b, "Beta Game")):
        src = g / rec.folder
        (src / "EBOOT.PBP").unlink()
        m = json.loads((src / "pspurp.json").read_text())
        m["files"].pop("EBOOT.PBP")
        (src / "pspurp.json").write_text(json.dumps(m))
        _to_legacy_manifest(src, "launcher")
        os.rename(src, la / title)
    (la / "Alpha Game" / "Save02.lsd").write_bytes(b"keep")
    (card / "PSP/RPGPOCKET.JSON").write_text(json.dumps({"layout": "launcher"}))

    layout, source = sync.resolve_card_layout(card, Layout.PER_GAME)
    assert layout == Layout.PSPURP                                          # "launcher" → the cover launcher
    res = sync.run_sync(sync.plan_sync(lib, card, layout, [a.id, b.id]))
    assert not res.failed
    ga = g / "PSPURP" / "games" / pspurp.card_id(a.id)
    assert (ga / "Save02.lsd").read_bytes() == b"keep" and (ga / "RPG_RT.ldb").is_file()
    assert (g / "PSPURP" / "EBOOT.PBP").is_file() and not la.exists()      # the old picker is gone
    assert {s.state for s in sync.card_status(lib, card, layout).games.values()} == {SyncState.SYNCED}
    idx = json.loads((g / "PSPURP" / pspurp.INDEX_REL).read_text())
    assert {e["id"] for e in idx["games"]} == {pspurp.card_id(a.id), pspurp.card_id(b.id)}


def test_layout_setting_accepts_old_values():
    assert Layout("tuprp") is Layout.PSPURP and Layout("launcher") is Layout.PSPURP
    with pytest.raises(ValueError):
        Layout("nonsense")
