"""Free up space on PC (files_state full / psp_only / none) and backups (.pspurp-backup)."""
import json
import zipfile
from pathlib import Path

import pytest

from conftest import make_game
from pspurp.core import backup, saves, storage, sync, twoway
from pspurp.core.errors import PSPURPError
from pspurp.core.importer import import_game
from pspurp.core.library import Library, file_sha256
from pspurp.core.settings import Layout, Settings
from pspurp.core.sync import SyncState
from pspurp.core.twoway import Direction

PG = Layout.PER_GAME


def game_src(dest: Path, title: str) -> Path:
    d = make_game(dest, title=title, full_package=True)
    (d / "RPG_RT.ldb").write_bytes((d / "RPG_RT.ldb").read_bytes() + title.encode())
    return d


@pytest.fixture
def fake_card_copy(lib, monkeypatch):
    """RPG Maker games get an AGS-like card copy: entry/card/RPG_RT.ldb (smaller) replaces the library's on the PSP."""
    from pspurp.core import systems
    rpg = type(systems.get("rpgmaker"))

    def card_sources(self, gdir):
        p = Path(gdir).parent / "card" / "RPG_RT.ldb"
        return {"RPG_RT.ldb": (p, p.stat().st_size, file_sha256(p))} if p.is_file() else {}
    monkeypatch.setattr(rpg, "card_sources", card_sources)

    def make(rec):
        cd = lib.entry_dir(rec.id) / "card"
        cd.mkdir(exist_ok=True)
        (cd / "RPG_RT.ldb").write_bytes(b"packed")
        (lib.game_dir(rec.id) / "RPG_RT.ldb").write_bytes(b"x" * 50000)   # a big original
        lib.refresh(rec.id)
    return make


# ---- files_state ---------------------------------------------------------------------------------------------
def test_import_records_source_checksum(lib, tmp_path):
    src = game_src(tmp_path / "s" / "Zip Quest", "Zip Quest")
    import shutil
    z = Path(shutil.make_archive(str(tmp_path / "zq"), "zip", src))
    rec = import_game(z, lib)
    assert rec.origin["sha256"] == file_sha256(z) and rec.origin["size"] == z.stat().st_size
    assert rec.files_state == "full"


def test_free_up_psp_only_then_none_and_card_never_touched(lib, card, tmp_path, fake_card_copy):
    a = import_game(game_src(tmp_path / "s" / "A", "Alpha"), lib)
    fake_card_copy(a)
    info = storage.space_info(lib, a.id)
    assert info.psp_only > 40000 and info.none >= info.psp_only
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    assert sync.card_status(lib, card, PG).games[a.id].state == SyncState.SYNCED
    on_card = card / "PSP" / "GAME" / a.folder
    assert (on_card / "RPG_RT.ldb").read_bytes() == b"packed"

    freed = storage.free_up(lib, a.id, storage.PSP_ONLY)
    assert freed > 40000 and lib.get(a.id).files_state == "psp_only"
    assert not (lib.entry_dir(a.id) / "card").exists()
    assert (lib.game_dir(a.id) / "RPG_RT.ldb").read_bytes() == b"packed"
    assert (lib.entry_dir(a.id) / storage.ORIGIN_INDEX).is_file()
    # the PSP copy is exactly what is kept: still in sync, nothing to write
    assert sync.card_status(lib, card, PG).games[a.id].state == SyncState.SYNCED
    # it survives a restart of the app
    assert Library(lib.root).get(a.id).files_state == "psp_only"

    storage.free_up(lib, a.id, storage.NONE)
    lib2 = Library(lib.root)
    rec = lib2.get(a.id)
    assert rec.files_state == "none" and not lib2.game_dir(a.id).exists()
    st = sync.card_status(lib2, card, PG)
    assert st.games[a.id].state == SyncState.SYNCED          # on the card: left as it is
    # never removed from the card, even when asked
    plan = sync.plan_sync(lib2, card, PG, [a.id], remove_ids=[a.id])
    assert not [x for x in plan.actions if x.game_id == a.id]
    sync.run_sync(plan)
    assert (on_card / "RPG_RT.ldb").is_file()


def test_none_game_not_copied_and_saves_still_sync(lib, card, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "A", "Alpha"), lib)
    b = import_game(game_src(tmp_path / "s" / "B", "Beta"), lib)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    ad = card / "PSP" / "GAME" / a.folder
    (ad / "Save01.lsd").write_bytes(b"psp-save")
    bk = lib.saves_dir(b.id) / "20260101-120000"
    bk.mkdir(parents=True)
    (bk / "Save01.lsd").write_bytes(b"beta-pc")
    for g in (a, b):
        lib.set_psp_sync(g.id, False)                         # "Keep on PC only" would offer removal: not for none
        storage.free_up(lib, g.id, storage.NONE)
    plan = twoway.plan_two_way(lib, card, PG)
    ia, ib = plan.get(a.id), plan.get(b.id)
    assert ia.game_action is None and not ia.can_remove        # on the card: never removed, never updated
    assert ia.save_action == Direction.TO_PC                  # saves still come to the PC
    assert ib.game_action is None and ib.save_action is None  # not on the card: nothing can go there
    res = twoway.run_two_way(plan, twoway.Selection.proposed(plan), lib=lib)
    assert not res.failed
    assert (ad / "RPG_RT.ldb").is_file()
    assert any(b"psp-save" == p.read_bytes() for p in lib.saves_dir(a.id).rglob("Save01.lsd"))


def test_copy_back_from_psp_is_exact(lib, card, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "A", "Alpha"), lib)
    before = lib.get(a.id).content_hash
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    storage.free_up(lib, a.id, storage.NONE)
    with pytest.raises(PSPURPError):
        storage.restore_from_card(lib, a.id, tmp_path / "nocard")
    assert storage.restore_from_card(lib, a.id, card) == "full"
    rec = lib.get(a.id)
    assert rec.content_hash == before and lib.game_dir(a.id).is_dir()
    assert sync.card_status(lib, card, PG).games[a.id].state == SyncState.SYNCED


def test_locate_files_checks_checksum_and_structure(lib, tmp_path):
    src = game_src(tmp_path / "s" / "A", "Alpha")
    a = import_game(src, lib)
    storage.free_up(lib, a.id, storage.NONE)
    other = game_src(tmp_path / "s" / "Other", "Other")
    for p in list(other.rglob("*.png")) + [other / "Map0001.lmu"]:
        p.unlink()                                            # a different game: few names in common
    (other / "Extra").mkdir()
    for i in range(30):
        (other / "Extra" / f"x{i}.txt").write_text("x")
    with pytest.raises(PSPURPError):
        storage.restore_from_path(lib, a.id, other)
    assert len(lib.games()) == 1                              # the rejected copy was dropped
    assert storage.restore_from_path(lib, a.id, src) == "exact"
    rec = lib.get(a.id)
    assert rec.files_state == "full" and lib.game_dir(a.id).is_dir() and len(lib.games()) == 1


def test_translations_kept_while_files_are_away(lib, card, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "A", "Alpha"), lib)
    lang = lib.game_dir(a.id) / "Language" / "Romana"
    lang.mkdir(parents=True)
    (lang / "meta.ini").write_text("[Language]\nName=Romana\n")
    lib.refresh(a.id)
    storage.free_up(lib, a.id, storage.NONE)
    assert (lib.entry_dir(a.id) / storage.KEPT_LANGUAGE / "Romana" / "meta.ini").is_file()
    storage.restore_from_path(lib, a.id, tmp_path / "s" / "A")
    assert (lib.game_dir(a.id) / "Language" / "Romana" / "meta.ini").is_file()


# ---- backups -------------------------------------------------------------------------------------------------
@pytest.fixture
def setup(lib, app_home, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "A", "Alpha"), lib)
    a.itch_url = "https://someone.itch.io/alpha"
    a.notes = "my notes"
    lib.save()
    sd = lib.saves_dir(a.id) / "20260101-120000"
    sd.mkdir(parents=True)
    (sd / "Save01.lsd").write_bytes(b"save-data")
    (lib.entry_dir(a.id) / "translations").mkdir()
    (lib.entry_dir(a.id) / "translations" / "ro.json").write_text("{}")
    app = Path(app_home)
    app.mkdir(parents=True, exist_ok=True)
    s = Settings(library_dir=str(lib.root))
    s.save(app / "settings.json")
    (app / "lists.json").write_text(json.dumps({"version": 1, "lists": [{"id": "liked"}, {"id": "x"}]}))
    (app / "community-token.json").write_text('{"token": "SECRET-COMMUNITY"}')
    (app / "itch-token.json").write_text('{"token": "SECRET-ITCH"}')
    (app / "translate-keys.json").write_text('{"anthropic": "SECRET-KEY"}')
    places = backup.Places(app, lib.root, tmp_path / "cache")
    return places, a


def test_settings_backup_has_no_secrets_and_no_game_files(lib, setup, tmp_path):
    places, a = setup
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    with zipfile.ZipFile(info.path) as z:
        names = z.namelist()
        blob = b"".join(z.read(n) for n in names)
    assert "manifest.json" in names and "app/settings.json" in names and "app/lists.json" in names
    assert f"library/games/{a.id}/saves/20260101-120000/Save01.lsd" in names
    assert f"library/games/{a.id}/translations/ro.json" in names
    assert not [n for n in names if "/game/" in n or "/card/" in n or n.endswith("EBOOT.PBP")]
    assert not [n for n in names if "token" in n or "keys" in n]
    assert b"SECRET" not in blob
    assert info.counts["saves"] == 1 and info.counts["games"] == 1 and info.counts["lists"] == 2
    assert not list((tmp_path / "bk").glob("*.part"))
    full = backup.create_backup(backup.COMPLETE, tmp_path / "bk", places)
    with zipfile.ZipFile(full.path) as z:
        assert any(f"games/{a.id}/game/RPG_RT.ldb" in n for n in z.namelist())
        assert b"SECRET" not in b"".join(z.read(n) for n in z.namelist())


def test_backup_restore_round_trip(lib, setup, tmp_path):
    places, a = setup
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    # a new PC: empty library and app dir
    new_app, new_lib = tmp_path / "newapp", tmp_path / "NewLibrary"
    new_app.mkdir()
    Settings(library_dir=str(new_lib)).save(new_app / "settings.json")
    p2 = backup.Places(new_app, new_lib, tmp_path / "newcache")
    preview = backup.read_backup(info.path)
    assert preview.counts["saves"] == 1
    res = backup.restore(info.path, p2, safety_folder=tmp_path / "safety")
    assert res.safety is not None and res.safety.path.is_file()
    assert res.not_on_pc == [a.id] and res.itch_linked == [a.id]
    lib2 = Library(new_lib)
    rec = lib2.get(a.id)
    assert rec.files_state == "none" and rec.notes == "my notes" and rec.itch_url
    assert (lib2.saves_dir(a.id) / "20260101-120000" / "Save01.lsd").read_bytes() == b"save-data"
    assert (new_app / "lists.json").is_file() and not (new_app / "itch-token.json").exists()
    assert json.loads((new_app / "settings.json").read_text())["library_dir"] == str(new_lib)
    # the same PC: the game's files stay, the record comes back
    lib.get(a.id).notes = "changed"
    lib.save()
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    lib3 = Library(lib.root)
    assert lib3.get(a.id).notes == "my notes" and lib3.get(a.id).files_state == "full"
    assert lib3.game_dir(a.id).is_dir()


def test_restore_is_all_or_nothing(lib, setup, tmp_path, monkeypatch):
    places, a = setup
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    before = sorted(p.relative_to(lib.root).as_posix() for p in lib.root.rglob("*"))
    import os
    real = os.replace

    calls = []

    def boom(src, dst):
        if str(dst) == str(lib.root) and not calls:      # the swap fails once (the rollback must work)
            calls.append(1)
            raise OSError(28, "No space left on device")
        return real(src, dst)
    monkeypatch.setattr(backup.os, "replace", boom)
    with pytest.raises(PSPURPError):
        backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    monkeypatch.setattr(backup.os, "replace", real)
    assert sorted(p.relative_to(lib.root).as_posix() for p in lib.root.rglob("*")) == before
    assert not list(lib.root.parent.glob(".Library.*"))


def test_damaged_backup_is_refused(lib, setup, tmp_path):
    places, _a = setup
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    bad = tmp_path / "bad.pspurp-backup"
    with zipfile.ZipFile(info.path) as zin, zipfile.ZipFile(bad, "w") as zout:
        for n in zin.namelist():
            data = zin.read(n)
            zout.writestr(n, data + b"x" if n == "app/lists.json" else data)
    with pytest.raises(PSPURPError):
        backup.restore(bad, places, safety_folder=tmp_path / "safety")


def test_auto_backup_schedule_and_pruning(lib, setup, tmp_path):
    places, _a = setup
    s = Settings(library_dir=str(lib.root))
    backup.set_config(s, folder=str(tmp_path / "auto"), keep=2)
    assert backup.config(s)["auto"] == "weekly" and backup.auto_due(s)
    for _ in range(3):
        backup.run_auto(s, places)
    assert not backup.auto_due(s)
    assert len(backup.list_backups(tmp_path / "auto")) == 2
    manual = backup.create_backup(backup.SETTINGS, tmp_path / "auto", places)
    backup.prune(tmp_path / "auto", 1)
    assert manual.path.is_file()


def test_entry_space_splits_game_psp_version_saves_and_the_rest(tmp_path):
    from pspurp.core import storage
    e = tmp_path / "entry"
    for rel, n in (("game/a.bin", 1000), ("game/sub/b.bin", 500), ("card/EBOOT.PBP", 300), ("EBOOT.PBP", 70),
                   ("saves/s1/SAVE.DAT", 40), ("icon0.png", 9), ("runlogs/x.log", 1)):
        p = e / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * n)
    assert storage.entry_space(e) == {"game": 1500, "psp": 370, "saves": 40, "other": 10}
    assert storage.entry_space(tmp_path / "gone") == {"game": 0, "psp": 0, "saves": 0, "other": 0}

