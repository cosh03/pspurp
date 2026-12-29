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
from pspurp.core.originals_store import LOCK          # (a killed PSPURP leaves it: the next one takes it over)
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



# ---- backups stay small: what is wanted goes in, nothing else ---------------------------------------------------------
def _names(path):
    with zipfile.ZipFile(path) as z:
        return z.namelist()


def _put(p: Path, data: bytes, t: float = 0) -> Path:
    import os
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if t:
        os.utime(p, (t, t))
    return p


def _mirror(lib, card, name="0123456789abcdef"):
    from pspurp.core import cardfs, sync_core
    fs = cardfs.MountedCardFS(card)
    sh = sync_core.shadow_for(lib, name)
    sh.verify(fs)
    return sh, fs


@pytest.fixture
def big(lib, setup, card):
    """A library with everything that made a settings backup 6 GB: mirror, originals, a leftover, unknown folders."""
    places, a = setup
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    _put(card / "PSP/MUSIC/long.mp3", b"m" * 3_000_000)
    sh, fs = _mirror(lib, card)
    e = lib.entry_dir(a.id)
    _put(e / "source/pack/data.pck", b"s" * 2_000_000)
    _put(e / "godot/report.json", b"{}")
    _put(e / "godot/options.json", b'{"budget_mb": 12}')
    _put(e / "convert-0badc0de/work/x.bin", b"w" * 2_000_000)
    _put(e / "new-cache/blob.bin", b"n" * 2_000_000)
    _put(lib.root / "future-cache/blob.bin", b"f" * 2_000_000)
    _put(e / "cover-custom.png", b"png")
    _put(lib.root / "controls/presets.cfg", b"p")
    return places, a, sh, fs


def test_settings_backup_stays_small_and_names_what_it_left_out(lib, big, tmp_path):
    places, a, _sh, _fs = big
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    names = _names(info.path)
    assert sum(f["size"] for f in info.files) < 500_000
    for part in ("/psp-shadow/", "/source/", "/convert-", "cache/blob", "/game/", "report.json"):
        assert not [n for n in names if part in n], part
    for rel in ("cover-custom.png", "godot/options.json", "icon0.png", "files.json", "translations/ro.json"):
        assert f"library/games/{a.id}/{rel}" in names
    assert "library/controls/presets.cfg" in names
    assert {(d["path"], d["size"]) for d in info.left_out if "why" not in d} == {("future-cache/blob.bin".split("/")[0], 2_000_000),
                                                             (f"games/{a.id}/new-cache", 2_000_000)}
    full = _names(backup.create_backup(backup.COMPLETE, tmp_path / "bk", places).path)
    assert f"library/games/{a.id}/source/pack/data.pck" in full and f"library/games/{a.id}/game/RPG_RT.ldb" in full
    assert not [n for n in full if "/psp-shadow/" in n or "/convert-" in n or "cache/blob" in n]


def test_saves_only_the_mirror_holds_are_kept(lib, big, card, tmp_path):
    places, a, sh, fs = big
    t = 1_760_000_000
    _put(card / "PSP/GAME" / a.folder / "Save02.lsd", b"played on the psp", t)
    _put(card / "PSP/SAVEFILES/gone.srm", b"r" * 600, t)
    sh.verify(fs)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    mine = [n for n in _names(info.path) if "-psp-card-" in n and n.endswith("/Save02.lsd")]   # (whose they are)
    assert len(mine) == 1 and mine[0].startswith(f"library/games/{a.id}/saves/")
    assert f"library/psp-saves/{sh.root.name}/PSP/SAVEFILES/gone.srm" in _names(info.path)
    new = backup.Places(tmp_path / "app2", tmp_path / "Lib2", tmp_path / "cache2")
    new.app_dir.mkdir()
    backup.restore(info.path, new, safety_folder=tmp_path / "safety")
    lib2 = Library(new.library)
    got = [b for b in saves.list_backups(lib2, a.id) if b.files == ["Save02.lsd"]]
    assert len(got) == 1 and (got[0].path / "Save02.lsd").read_bytes() == b"played on the psp"
    assert abs((got[0].path / "Save02.lsd").stat().st_mtime - t) <= 2      # else it would look newer than the PSP's
    # already in the history: not a second time
    saves.backup_saves(lib, a.id, card)
    again = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert not [n for n in _names(again.path) if "/saves/" in n and "-psp" in n.split("/saves/")[1]]


def test_restore_keeps_the_mirror_and_deletes_nothing_on_the_card(lib, big, card, tmp_path):
    from pspurp.core import sync_core
    from pspurp.core.twoway import Selection
    places, a, sh, fs = big
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    t = 1_770_000_000
    _put(card / "PSP/GAME" / a.folder / "Save03.lsd", b"later", t)
    b = import_game(game_src(tmp_path / "s" / "B", "Beta"), lib)       # added after the backup, on the card too
    sync.run_sync(sync.plan_sync(lib, card, PG, [b.id]))
    sh.verify(fs)
    before = {p.relative_to(card): p.read_bytes() for p in card.rglob("*") if p.is_file()}
    e = lib.entry_dir(a.id)
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    # what the backup doesn't hold is still here
    assert (e / "source/pack/data.pck").is_file() and (e / "new-cache/blob.bin").is_file()
    assert (e / "godot/report.json").is_file() and (e / "godot/options.json").is_file()
    assert (lib.root / "future-cache/blob.bin").is_file()
    lib2 = Library(lib.root)
    assert lib2.get(a.id).files_state == "full" and b.id in lib2
    sh2 = sync_core.shadow_for(lib2, sh.root.name)
    assert sh2.entries == sh.entries and not sh2.verified                  # read again before anything is written
    sh2.verify(fs)
    assert sh2.verified
    plan = sync_core.plan(lib2, sh2, PG)
    sync_core.run(lib2, sh2, fs, plan, Selection.proposed(plan))
    assert not [rel for rel in before if not (card / rel).is_file()]
    assert (card / "PSP/GAME" / a.folder / "Save03.lsd").read_bytes() == b"later"
    # a new PC: the card's games stay too
    new = backup.Places(tmp_path / "app2", tmp_path / "Lib2", tmp_path / "cache2")
    new.app_dir.mkdir()
    backup.restore(info.path, new, safety_folder=tmp_path / "safety")
    lib3 = Library(new.library)
    sh3 = sync_core.shadow_for(lib3, sh.root.name)
    assert not sh3.verified
    sh3.verify(fs)
    plan = sync_core.plan(lib3, sh3, PG)
    sync_core.run(lib3, sh3, fs, plan, Selection.proposed(plan))
    assert not [rel for rel in before if not (card / rel).is_file()]


def test_old_big_backup_still_restores(lib, big, card, tmp_path):
    """Up to 0.6.0 a settings backup held the mirror, the originals and conversion leftovers."""
    import hashlib
    places, a, sh, fs = big
    _put(card / "PSP/GAME" / a.folder / "Save02.lsd", b"played on the psp", 1_760_000_000)
    sh.verify(fs)
    old = tmp_path / "old.pspurp-backup"
    listed = []
    with zipfile.ZipFile(old, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(lib.root.rglob("*")):
            rel = p.relative_to(lib.root)
            if p.is_file() and "game" not in rel.parts[2:3]:
                name = f"library/{rel.as_posix()}"
                z.write(p, name)
                listed.append({"path": name, "size": p.stat().st_size,
                               "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
        z.writestr("manifest.json", json.dumps({"format": 1, "app": "PSPURP", "type": "settings", "files": listed}))
    new = backup.Places(tmp_path / "app2", tmp_path / "Lib2", tmp_path / "cache2")
    new.app_dir.mkdir()
    backup.restore(old, new, safety_folder=tmp_path / "safety")
    e2 = new.library / "games" / a.id
    assert not (new.library / "psp-shadow").exists() and not list(e2.glob("convert-*"))
    assert (e2 / "source/pack/data.pck").is_file()                       # may be the only copy by now
    assert len(list(e2.glob("saves/*-psp-card-*/Save02.lsd"))) == 1
    # the same PC: its own mirror and originals, not the backup's
    _put(lib.entry_dir(a.id) / "source/pack/data.pck", b"newer original")
    _put(sh.root / "card/PSP/new.txt", b"now")
    backup.restore(old, places, safety_folder=tmp_path / "safety")
    assert (lib.entry_dir(a.id) / "source/pack/data.pck").read_bytes() == b"newer original"
    assert (sh.root / "card/PSP/new.txt").is_file()
    assert not list(lib.root.parent.glob(".Library.*"))


def test_saves_with_odd_names_and_dates_are_backed_up(lib, setup, tmp_path):
    places, a = setup
    sd = lib.saves_dir(a.id) / "20260102-120000"
    _put(sd / "Session1.sav", b"one")                                 # not a sign-in: a save
    _put(sd / "cookie.sav", b"two", 86400)                            # 1970: a PSP with an empty clock
    names = _names(backup.create_backup(backup.SETTINGS, tmp_path / "bk", places).path)
    assert {n.rsplit("/", 1)[1] for n in names if "/20260102-120000/" in n} == {"Session1.sav", "cookie.sav"}


def test_auto_backup_checks_size_and_free_space(lib, setup, tmp_path, monkeypatch):
    places, _a = setup
    s = Settings(library_dir=str(lib.root))
    out = tmp_path / "auto"
    backup.set_config(s, folder=str(out))
    monkeypatch.setattr(backup, "_free", lambda _p: backup.AUTO_ROOM)     # it fits, but leaves too little
    with pytest.raises(PSPURPError):
        backup.run_auto(s, places)
    assert "free space" in backup.config(s)["problem"] and backup.auto_due(s) and not list(out.iterdir())
    monkeypatch.setattr(backup, "_free", lambda _p: 1 << 40)
    monkeypatch.setattr(backup, "AUTO_MAX", 100)
    with pytest.raises(PSPURPError):
        backup.run_auto(s, places)
    assert "too much for an automatic one" in backup.config(s)["problem"] and not list(out.iterdir())
    monkeypatch.setattr(backup, "AUTO_MAX", 1 << 30)
    stale = _put(out / "PSPURP Settings and progress x (auto).pspurp-backup.part", b"x", 1_700_000_000)
    fresh = _put(out / "PSPURP Settings and progress y (auto).pspurp-backup.part", b"x")
    assert backup.run_auto(s, places).size and not backup.config(s)["problem"] and not backup.auto_due(s)
    assert not stale.exists() and fresh.exists()


def test_backup_stops_when_the_disk_gets_full_meanwhile(lib, setup, tmp_path, monkeypatch):
    places, a = setup
    _put(lib.saves_dir(a.id) / "20260103-120000" / "big.sav", b"\0" * (33 << 20))
    left = iter([1 << 40])
    monkeypatch.setattr(backup, "_free", lambda _p: next(left, 0))
    with pytest.raises(PSPURPError, match="filled up"):
        backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert not list((tmp_path / "bk").iterdir())


def test_leftover_conversion_folders_are_removed_once_unused(lib, setup):
    import os
    from pspurp.core import workdirs
    _places, a = setup
    e = lib.entry_dir(a.id)
    old = e / "convert-01d01d01"                 # no lock file: from an older version, killed long ago
    _put(old / "work/x.bin", b"x", 1_700_000_000)
    for d in (old / "work", old):
        os.utime(d, (1_700_000_000, 1_700_000_000))
    young = e / "convert-40404040"
    _put(young / "work/x.bin", b"x")
    with workdirs.work_dir(e / "convert-11111111") as busy:
        for d in (busy / workdirs.LOCK, busy):
            os.utime(d, (1_700_000_000, 1_700_000_000))     # old, but its conversion still runs (the PC slept)
        Library(lib.root)
        assert not old.exists() and young.exists() and busy.exists()
    assert not busy.exists()
    killed = e / "convert-22222222"
    _put(killed / workdirs.LOCK, b"", 1_700_000_000)     # its process is gone: no lock is held
    Library(lib.root)
    assert not killed.exists()


SAVES_OF = {"ags": "saves/agssave.001", "renpy": "saves/save2.bin", "love": "save/progress.lua",
            "godot": "save/user.save", "pico8": "cdata/poom.p8d.txt", "rpgmaker": "Save01.lsd"}


def _held(path, data: bytes) -> bool:
    with zipfile.ZipFile(path) as z:
        return any(z.read(n) == data for n in z.namelist())


@pytest.mark.parametrize("sysid", list(SAVES_OF))
@pytest.mark.parametrize("marked", [False, True])
def test_kept_saves_of_a_game_deleted_everywhere(lib, setup, card, tmp_path, sysid, marked):
    """Removed from the PSP with its saves kept, then deleted from the library: only the mirror has them. ``marked``:
    the leftover's manifest names the system (it didn't up to 0.6.0)."""
    places, _a = setup
    d = card / "PSP/GAME/PSPURP/games/gone"
    _put(d / SAVES_OF[sysid], b"progress in " + sysid.encode())
    sync.write_manifest(d, {"app": "PSPURP", "kind": "game", "game_id": "feedfeedfeed", "title": "Gone",
                            "removed": True, "files": {}, **({"system": sysid} if marked else {})})
    _mirror(lib, card)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert _held(info.path, b"progress in " + sysid.encode())
    assert any("psp-saves" in n and n.endswith("gone/pspurp.json") for n in _names(info.path))   # which game it was


def test_removed_game_still_in_the_library_gets_its_saves_in_its_history(lib, setup, card, tmp_path):
    places, a = setup
    a.system = "ags"
    lib.save()
    d = card / "PSP/GAME/PSPURP/games" / a.id
    _put(d / "saves/agssave.001", b"adventure")
    sync.write_manifest(d, {"app": "PSPURP", "kind": "game", "game_id": a.id, "title": "A", "removed": True, "files": {}})
    _mirror(lib, card)
    names = _names(backup.create_backup(backup.SETTINGS, tmp_path / "bk", places).path)
    assert [n for n in names if n.startswith(f"library/games/{a.id}/saves/") and "-psp" in n
            and n.endswith("/saves/agssave.001")]


def test_only_what_is_known_elsewhere_stays_out_of_the_mirrors_files(lib, setup, card, tmp_path, monkeypatch):
    from pspurp.core import backup_items
    places, a = setup
    g = card / "PSP/GAME/PSPURP/games/x"
    ours, changed = b"written by pspurp", b"changed on the psp"
    _put(g / "a.txt", ours)
    _put(g / "b.txt", changed)
    import hashlib
    sync.write_manifest(g, {"app": "PSPURP", "kind": "renpy", "system": "renpy", "game_id": "0123", "title": "X", "files": {
        "a.txt": [len(ours), hashlib.sha256(ours).hexdigest()], "b.txt": [len(changed), "0" * 64]}})
    _put(card / "PSP/GAME/PSPURP/games/x/icon.txt", (lib.game_dir(a.id) / "RPG_RT.ini").read_bytes()
         if (lib.game_dir(a.id) / "RPG_RT.ini").is_file() else b"i")
    _put(card / "PSP/GAME/PSPURP/players/pico8/cdata/poom.p8d.txt", b"poom")
    _put(card / "PSP/GAME/PSPURPLINK/wifi.key", b"SECRET-WIFI")
    _put(card / "PSP/RETROARCH/SAVESTATES/x.state.auto", b"state")
    _put(card / "PSP/GAME/Homebrew/notes.txt", b"homebrew notes")
    _put(card / "PSP/SAVEDATA/GAME1/DATA.BIN", b"d" * 5000)               # a placeholder: only on the stick
    _mirror(lib, card)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert all(_held(info.path, x) for x in (changed, b"poom", b"state", b"homebrew notes"))
    assert not _held(info.path, ours) and not _held(info.path, b"SECRET-WIFI")
    why = {d["path"].split("/card/")[1]: d["why"] for d in info.left_out if "/card/" in d["path"]}
    assert "key" in why["PSP/GAME/PSPURPLINK/wifi.key"] and "memory stick" in why["PSP/SAVEDATA/GAME1"]
    # too many unknown files: named, but saves always go in
    monkeypatch.setattr(backup_items, "FOLDER_MAX", 5)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert _held(info.path, b"poom") and not _held(info.path, b"homebrew notes")
    assert any(d["path"].endswith("PSP/GAME/Homebrew") and d["size"] == 14 for d in info.left_out)


def test_restore_takes_the_fix_switch_but_not_the_note_of_other_game_files(lib, setup, tmp_path):
    """fix.json says what is in the game files: a settings backup's must not speak for the files on this PC."""
    from pspurp.core import game_fixes as GF
    places, a = setup
    e = lib.entry_dir(a.id)
    _put(e / GF.DONE_FILE, b'{"applied": {"id": "x", "version": 1, "does": "a"}}')
    GF.set_off(e, True)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    (e / GF.DONE_FILE).unlink()                          # converted since, without it
    GF.set_off(e, False)
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    assert GF.is_off(e) and GF.applied(e) == {}
    _put(e / GF.DONE_FILE, b'{"applied": {"id": "x", "version": 2, "does": "a"}}')
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    assert GF.applied(e)["version"] == 2


def test_restore_keeps_newer_saves_and_both_copies(lib, setup, tmp_path):
    places, a = setup
    sd = lib.saves_dir(a.id)
    same = sd / "20260101-120000" / "Save01.lsd"
    _put(same, b"as backed up", 1_760_000_000)
    _put(lib.root / "psp-saves/m/PSP/x.srm", b"old", 1_760_000_000)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    _put(same, b"changed since", 1_770_000_000)
    _put(sd / "20260303-120000" / "Save02.lsd", b"newer", 1_780_000_000)
    _put(lib.root / "psp-saves/m/PSP/x.srm", b"new", 1_770_000_000)
    _put(lib.entry_dir(a.id) / "translations" / "de.json", b"{}")
    res = backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    lib2 = Library(lib.root)
    assert res.newer_saves == [lib2.get(a.id).title]
    got = saves.list_backups(lib2, a.id)
    assert got[0].id == "20260303-120000"                              # what a sync takes as the PC's saves
    assert same.read_bytes() == b"changed since"
    other = [b for b in got if b.id.endswith("-from-backup")]
    assert len(other) == 1 and (other[0].path / "Save01.lsd").read_bytes() == b"as backed up"
    psp = lib.root / "psp-saves/m/PSP"
    assert (psp / "x.srm").read_bytes() == b"new" and (psp / "x (older).srm").read_bytes() == b"old"
    assert (lib.entry_dir(a.id) / "translations" / "de.json").is_file()
    # a second time: nothing doubles
    n = len(got)
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    assert len(saves.list_backups(Library(lib.root), a.id)) == n


def test_newer_saves_under_an_older_name_still_rank_first(lib, setup, tmp_path):
    places, a = setup
    sd = lib.saves_dir(a.id)
    import shutil
    shutil.rmtree(sd)
    _put(sd / "20260505-120000" / "Save01.lsd", b"backup's", 1_760_000_000)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    shutil.rmtree(sd)
    _put(sd / "20260404-120000" / "Save01.lsd", b"newer", 1_770_000_000)
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    top = saves.list_backups(Library(lib.root), a.id)[0]
    assert (top.path / "Save01.lsd").read_bytes() == b"newer"


def test_backup_before_a_restore_is_never_pruned(lib, setup, tmp_path):
    places, _a = setup
    s = Settings(library_dir=str(lib.root))
    out = tmp_path / "auto"
    backup.set_config(s, folder=str(out), keep=1)
    kept = backup.create_backup(backup.SETTINGS, out, places, reason="before-restore")
    for _ in range(3):
        backup.run_auto(s, places)
    assert kept.path.is_file() and len(backup.list_backups(out)) == 2


def test_a_translation_only_the_backup_has_goes_into_the_game(lib, setup, tmp_path):
    import shutil
    places, a = setup
    po = lib.game_dir(a.id) / "Language/ro/RPG_RT.ldb.po"
    _put(po, b"my translation")
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    shutil.rmtree(lib.game_dir(a.id) / "Language")
    _put(lib.game_dir(a.id) / "Language/de/x.po", b"another")
    lib.refresh(a.id)
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    lib2 = Library(lib.root)
    assert po.read_bytes() == b"my translation" and (lib.game_dir(a.id) / "Language/de/x.po").is_file()
    assert "Language/ro/RPG_RT.ldb.po" in lib2.file_index(a.id)


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="needs fork")
def test_a_restore_killed_at_any_step_is_undone_at_the_next_start(lib, big, tmp_path):
    import os
    from pspurp.core import swap_journal
    places, a, _sh, _fs = big
    import_game(game_src(tmp_path / "s" / "B", "Beta"), lib)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    lib.get(a.id).notes = "since"
    lib.save()

    def snap():
        return {str(p): p.read_bytes() for r in (lib.root, places.app_dir) for p in r.rglob("*")
                if p.is_file() and p.name != LOCK}
    before, killed = snap(), 0
    for k in range(1, 60):
        pid = os.fork()
        if pid == 0:
            real, n = os.replace, [0]

            def rep(src, dst):
                real(src, dst)
                if ".restore-" in f"{src}{dst}":
                    n[0] += 1
                    if n[0] == k:
                        os._exit(9)
            os.replace = rep
            try:
                backup.restore(info.path, places, safety_folder=tmp_path / "safety")
            finally:
                os._exit(0)
        if os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0:
            break
        killed += 1
        assert swap_journal.recover(lib.root)
        assert snap() == before, k
        assert len(Library(lib.root).games()) == 2
        before = snap()                                                # (opening it saves it)
        assert not list(lib.root.parent.glob(".Library.*"))
    assert killed > 8
    assert Library(lib.root).get(a.id).notes == "my notes"


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="needs fork")
@pytest.mark.parametrize("how", ["locked", "killed", "killed twice"])
def test_an_undo_cut_short_goes_on_at_the_next_start(lib, big, tmp_path, how):
    """A restore fails at its end, and putting things back does too, at every step in turn: the next start does the
    rest, and doesn't move away what is back already."""
    import os
    from pspurp.core import swap_journal
    places, a, _sh, _fs = big
    import_game(game_src(tmp_path / "s" / "B", "Beta"), lib)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    lib.get(a.id).notes = "since"
    lib.save()

    def snap():
        return {str(p): p.read_bytes() for r in (lib.root, places.app_dir) for p in r.rglob("*")
                if p.is_file() and p.name != LOCK}

    def child(k, work) -> bool:
        """Runs ``work``; the ``k``-th move back fails or is the last thing done. True: there was one."""
        pid = os.fork()
        if pid == 0:
            real, n = swap_journal._undo_step, [0]

            def step(s):
                n[0] += 1
                if how == "locked" and n[0] == k:
                    return False
                ok = real(s)
                if n[0] == k:
                    os._exit(9)
                return ok
            swap_journal._undo_step = step
            try:
                work()
            except BaseException:  # noqa: BLE001 - it is meant to fail
                pass
            finally:
                os._exit(9 if n[0] >= k else 0)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9

    def full(self):
        raise OSError(28, "disk full")

    def restore():
        swap_journal.SwapJournal.commit = full
        backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    before, k = snap(), 0
    while k < 60 and child(k + 1, restore):
        k += 1
        if how == "killed twice":
            child(1, lambda: swap_journal.recover(lib.root))
        swap_journal.recover(lib.root)
        assert snap() == before, k
        assert not list(lib.root.parent.glob(".Library.*"))
    assert k > 8 and Library(lib.root).get(a.id).notes == "since"


@pytest.mark.parametrize("stuck", [False, True])
@pytest.mark.parametrize("room", [0, 200, 1 << 20])
def test_a_restore_is_undone_on_a_full_disk_too(lib, big, tmp_path, monkeypatch, room, stuck):
    """The disk fills up in the middle of a restore: everything is put back though the journal can't grow (``room``:
    what the reserve's removal gives). ``stuck``: one thing can't be put back then; it is at the next start."""
    from pspurp.core import swap_journal
    places, a, _sh, _fs = big
    import_game(game_src(tmp_path / "s" / "B", "Beta"), lib)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    lib.get(a.id).notes = "since"
    lib.save()

    def snap():
        return {str(p): p.read_bytes() for r in (lib.root, places.app_dir) for p in r.rglob("*")
                if p.is_file() and p.name != LOCK}
    before, real, real_step = snap(), swap_journal._append, swap_journal._undo_step
    k, reached = 0, True
    while reached and k < 60:
        k += 1
        n, free, undone, reached = [0], [0], [0], False

        def append(base, step):
            nonlocal reached
            n[0] += 1
            if n[0] >= k:
                reached = True
                size = len(json.dumps(step)) + 2
                if (base / swap_journal.RESERVE).exists() or free[0] + size > room:
                    raise OSError(28, "disk full")
                free[0] += size
            real(base, step)

        def undo_step(s):
            undone[0] += 1
            return False if stuck and room and undone[0] == 2 else real_step(s)
        with monkeypatch.context() as m:
            m.setattr(swap_journal, "_append", append)
            m.setattr(swap_journal, "_undo_step", undo_step)
            try:
                backup.restore(info.path, places, safety_folder=tmp_path / "safety")
            except PSPURPError:
                assert reached
            else:
                assert not reached
                break
        if stuck and room > 1000:
            swap_journal.recover(lib.root)
        if not stuck or room > 1000:
            assert snap() == before, k
            assert not list(lib.root.parent.glob(".Library.*"))
        else:
            swap_journal.recover(lib.root)
            if snap() != before:
                break                                   # no room for the notes and something stuck: not promised
    assert k > 8 or (stuck and room <= 1000)


def test_a_restore_that_cant_start_its_journal_changes_nothing(lib, setup, tmp_path, monkeypatch):
    places, a = setup
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    real = Path.write_bytes

    def full(self, data):
        if self.name == "reserve":
            raise OSError(28, "disk full")
        return real(self, data)
    monkeypatch.setattr(Path, "write_bytes", full)
    with pytest.raises(PSPURPError, match="Nothing was changed"):
        backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    assert not list(lib.root.parent.glob(".Library.*")) and a.id in Library(lib.root)


def test_a_commit_that_failed_after_its_line_was_written_counts_for_nothing(lib, tmp_path, monkeypatch):
    """The "done" is in the journal but the disk said no: it is undone, now or (something locked) at the next start."""
    from pspurp.core import swap_journal
    j = swap_journal.SwapJournal(lib.root, "0badc0de")
    a, b = _put(lib.root / "a.txt", b"old"), j.base / "old/a.txt"
    j.move(a, b)
    real = swap_journal._append

    def append(base, step):
        real(base, step)
        if step["op"] == "done":
            raise OSError(5, "I/O error")
    with monkeypatch.context() as m:
        m.setattr(swap_journal, "_append", append)
        with pytest.raises(OSError):
            j.commit()
        m.setattr(swap_journal, "_undo_step", lambda s: False)
        assert not j.undo()
    j.close(remove=False)
    assert swap_journal.recover(lib.root) and a.read_bytes() == b"old" and not j.base.exists()


def test_a_step_whose_note_failed_is_never_taken_back_later(lib, tmp_path, monkeypatch):
    """The line of a move got into the file, the disk said no, so the move wasn't made: with something else still to
    put back, the next start must not take the old file (back in its place) for the new one."""
    from pspurp.core import swap_journal
    j = swap_journal.SwapJournal(lib.root, "0badc0de")
    a, new, c = _put(lib.root / "a.txt", b"old"), _put(tmp_path / "new.txt", b"new"), _put(lib.root / "c.txt", b"c")
    j.move(c, j.base / "old/c.txt")
    j.move(a, j.base / "old/a.txt")
    real, real_step = swap_journal._append, swap_journal._undo_step

    def append(base, step):
        real(base, step)
        if step["op"] == "move":
            raise OSError(5, "I/O error")
    with monkeypatch.context() as m:
        m.setattr(swap_journal, "_append", append)
        with pytest.raises(OSError):
            j.move(new, a)
        m.setattr(swap_journal, "_undo_step", lambda s: not s["src"].endswith("c.txt") and real_step(s))
        assert not j.undo() and a.read_bytes() == b"old" and not c.exists()
    j.close(remove=False)
    assert swap_journal.recover(lib.root)
    assert a.read_bytes() == b"old" and c.read_bytes() == b"c" and new.read_bytes() == b"new"


def test_saves_kept_on_the_card_are_still_found(lib, card):
    """Removing a game but not its saves: the leftover's manifest says the system, so the saves are found again."""
    from pspurp.core import manage
    d = card / "PSP/GAME/PSPURP/games/adv"
    _put(d / "ac2game.dat", b"game")
    _put(d / "saves/agssave.001", b"adventure")
    sync.write_manifest(d, {"app": "PSPURP", "kind": "ags", "system": "ags", "game_id": "feedfeedfeed", "title": "Adv",
                            "files": {"ac2game.dat": [4, ""]}})
    manage.delete_card_game(sync.scan_card(card)[0], card, lib, keep_saves=True)
    left = sync.scan_card(card)[0]
    assert left.removed and [sf.label for sf in left.save_files()] == ["saves/agssave.001"]


def test_repeated_restores_add_no_copies_that_are_there_already(lib, setup, card, tmp_path):
    """The backup's save became "x (older)" at the first restore: each one more used to add "(older 2)", "(older 3)"…"""
    places, _a = setup
    d = lib.root / "psp-saves/card1/PSP"
    t = 1_770_000_000
    _put(d / "x.srm", b"backup", t)
    old = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    _put(d / "x.srm", b"newer", t + 1000)

    def restore(b):
        backup.restore(b.path, places, safety_folder=tmp_path / "safety")
        return {p.name: p.read_bytes() for p in d.iterdir()}
    want = {"x.srm": b"newer", "x (older).srm": b"backup"}
    assert restore(old) == want and restore(old) == want and restore(old) == want
    now = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert restore(now) == want
    # a third content is still kept, under the next free name
    _put(d / "x.srm", b"newest", t + 2000)
    assert restore(now) == {"x.srm": b"newest", "x (older).srm": b"backup", "x (older 2).srm": b"newer"}
    # this PC's is the older one, and another file already has its content
    _put(d / "x.srm", b"backup", t - 1000)
    got = restore(now)
    assert got["x.srm"] == b"newer" and sorted(got.values()) == [b"backup", b"newer", b"newer"]


def test_a_backup_adds_no_second_older_copy_of_a_psp_save(lib, setup, card, tmp_path):
    places, _a = setup
    rel = "PSP/GAME/PSPURP/players/pico8/cdata/poom.p8d.txt"
    t = 1_770_000_000
    _put(card / rel, b"on the card", t)
    sh, _fs = _mirror(lib, card)
    d = lib.root / "psp-saves" / sh.root.name / rel
    _put(d, b"restored once", t - 1000)
    _put(d.with_name("poom.p8d (older).txt"), b"restored once", t - 1000)
    names = [n for n in _names(backup.create_backup(backup.SETTINGS, tmp_path / "bk", places).path) if "poom" in n]
    assert sorted(n.rpartition("/")[2] for n in names) == ["poom.p8d (older).txt", "poom.p8d.txt"]


DAMAGE = {"truncated": lambda b: b[:len(b) // 2], "empty": lambda b: b"", "zeros": lambda b: bytes(len(b)),
          "text": lambda b: b"not json", "not-utf8": lambda b: b"\xff\xfe\x00{", "deep": lambda b: b"[" * 200_000,
          "list": lambda b: b"[1, 2]", "null": lambda b: b"null", "number": lambda b: b"7"}


def _edit(**kw):
    return lambda b: json.dumps({**json.loads(b), **kw}).encode()


MANIFEST_DAMAGE = {**DAMAGE, "id-number": _edit(game_id=5), "id-list": _edit(game_id=["x"]),
                   "kind-list": _edit(kind=[1]), "system-object": _edit(system={"a": 1}), "rom-number": _edit(rom=3), "files-list": _edit(files=[1]),
                   "files-text": _edit(files="game.txt"), "files-numbers": _edit(files={"game.txt": 5}), "not-ours": _edit(app="else")}
INDEX_DAMAGE = {**DAMAGE, "entries-list": _edit(entries=[1]), "no-entries": _edit(entries=None),
                "entry-objects": lambda b: json.dumps({"version": 1, "entries": {
                    k: {"size": v[0]} for k, v in json.loads(b)["entries"].items()}}).encode(),
                "entry-short": lambda b: json.dumps({"version": 1, "entries": {
                    k: v[:2] for k, v in json.loads(b)["entries"].items()}}).encode()}


def _two_games(lib, card, a):
    """A library game and another one on the card, each with a save, and a save the mirror has no bytes of."""
    import hashlib
    for name, gid in (("one", a.id), ("two", "feedfeedfeed")):
        d = card / "PSP/GAME/PSPURP/games" / name
        _put(d / "game.txt", b"game of " + name.encode())
        _put(d / "saves/agssave.001", b"save of " + name.encode())
        sync.write_manifest(d, {"app": "PSPURP", "kind": "ags", "system": "ags", "game_id": gid, "title": name,
                                "files": {"game.txt": [11, hashlib.sha256(b"game of " + name.encode()).hexdigest()]}})
    _put(card / "PSP/SAVEDATA/GAME1/DATA.BIN", b"d" * 5000)
    return _mirror(lib, card)[0]


@pytest.mark.parametrize("how", list(MANIFEST_DAMAGE))
def test_a_damaged_manifest_in_the_mirror_stops_no_backup(lib, setup, card, tmp_path, monkeypatch, how):
    """Its files count as unknown: they go in or are named, the result says why; the other game is as always."""
    from pspurp.core import backup_items
    places, a = setup
    sh = _two_games(lib, card, a)
    base = sh.card_root / "PSP/GAME/PSPURP/games"
    ok = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert not ok.damaged and not ok.warning and not _held(ok.path, b"game of one")
    f = base / "one/pspurp.json"
    f.write_bytes(MANIFEST_DAMAGE[how](f.read_bytes()))
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert _held(info.path, b"save of one") and _held(info.path, b"save of two")
    assert _held(info.path, b"game of one") and not _held(info.path, b"game of two")
    assert [d["path"].split("/card/")[-1] for d in info.damaged] == ["PSP/GAME/PSPURP/games/one/pspurp.json"]
    assert "games/one/pspurp.json" in info.warning
    monkeypatch.setattr(backup_items, "FOLDER_MAX", 5)                  # too big: named, the save goes in all the same
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert _held(info.path, b"save of one") and not _held(info.path, b"game of one")
    assert any(d["path"].endswith("PSPURP/games/one") and d["size"] == 11 for d in info.left_out)
    # the backup made before a restore says it too
    assert backup.restore(info.path, places, safety_folder=tmp_path / "safety").safety.damaged


@pytest.mark.parametrize("gid", ["..", ".", "a/b", "x\ud800"])
def test_a_manifest_with_an_impossible_game_id_stops_no_backup(lib, setup, card, tmp_path, gid):
    places, a = setup
    sh = _two_games(lib, card, a)
    f = sh.card_root / "PSP/GAME/PSPURP/games/one/pspurp.json"
    f.write_bytes(_edit(game_id=gid)(f.read_bytes()))
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert _held(info.path, b"save of one") and _held(info.path, b"save of two")


def test_impossible_index_entries_and_lost_files_are_named(lib, setup, card, tmp_path):
    places, a = setup
    sh = _two_games(lib, card, a)
    d = json.loads(sh.meta_path.read_text(encoding="utf-8"))
    save = "PSP/GAME/PSPURP/games/one/saves/agssave.001"
    assert d["entries"][save][3]
    (sh.card_root / save).unlink()                                      # the index says its bytes are here
    d["entries"].update({"PSP/SAVEDATA/A/x.sav": [float("inf"), 0, "", False],
                         "PSP/SAVEDATA/B/x.sav": [float("nan"), 0, "", False],
                         "PSP/SAVEDATA/C\ud800/x.sav": [5, 0, "", False]})
    sh.meta_path.write_text(json.dumps(d), encoding="utf-8")
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    left = {x["path"].split("/card/")[1] for x in info.left_out if "/card/" in x["path"]}
    assert "PSP/GAME/PSPURP/games/one/saves" in left and "PSP/SAVEDATA/GAME1" in left and len(info.damaged) == 1


@pytest.mark.parametrize("how", list(INDEX_DAMAGE))
def test_a_damaged_index_of_the_mirror_stops_no_backup(lib, setup, card, tmp_path, how):
    places, a = setup
    sh = _two_games(lib, card, a)
    before = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    sh.meta_path.write_bytes(INDEX_DAMAGE[how](sh.meta_path.read_bytes()))
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert sorted(_names(info.path)) == sorted(_names(before.path))
    assert info.left_out == before.left_out and any(d["path"].endswith("SAVEDATA/GAME1") for d in info.left_out)
    assert [d["path"] for d in info.damaged] == [f"psp-shadow/{sh.root.name}/shadow.json"]
    assert "shadow.json" in info.warning


def test_many_damaged_manifests_dont_make_a_backup_too_big(lib, setup, card, tmp_path, monkeypatch):
    from pspurp.core import backup_items
    places, a = setup
    sh = _two_games(lib, card, a)
    for f in sh.card_root.glob("PSP/GAME/PSPURP/games/*/pspurp.json"):
        f.write_bytes(b"")
    monkeypatch.setattr(backup_items, "UNKNOWN_MAX", 15)                # room for one of the two
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert len(info.damaged) == 2 and _held(info.path, b"save of one") and _held(info.path, b"save of two")
    assert _held(info.path, b"game of one") and not _held(info.path, b"game of two")
    assert any(d["path"].endswith("games/two") for d in info.left_out)


@pytest.mark.parametrize("card_newer", [True, False])
def test_a_restored_psp_save_and_the_cards_at_the_same_path_both_go_in(lib, setup, card, tmp_path, card_newer):
    places, _a = setup
    rel = "PSP/GAME/PSPURP/players/pico8/cdata/poom.p8d.txt"
    t = 1_770_000_000
    _put(card / rel, b"on the card", t)
    sh, _fs = _mirror(lib, card)
    _put(lib.root / "psp-saves" / sh.root.name / rel, b"restored once", t - 1000 if card_newer else t + 1000)
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    name = f"library/psp-saves/{sh.root.name}/{rel}"
    with zipfile.ZipFile(info.path) as z:
        got = z.read(name), z.read(name.replace("poom.p8d.txt", "poom.p8d (older).txt"))
    assert got == ((b"on the card", b"restored once") if card_newer else (b"restored once", b"on the card"))
    # the same bytes: once
    _put(lib.root / "psp-saves" / sh.root.name / rel, b"on the card", t)
    assert not [n for n in _names(backup.create_backup(backup.SETTINGS, tmp_path / "bk", places).path) if "(older" in n]
