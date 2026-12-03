"""The last known card state (core/psp_snapshot.py): recorded when the card is read, compared with the library
while the card is away ("Up to date with your PSP" / "Next time you plug in: …")."""
import os
import time

from pspurp.core import psp_snapshot as ps, saves, sync, twoway
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout
from pspurp.core.twoway import Selection

from test_twoway import game_src

PG, LA = Layout.PER_GAME, Layout.PSPURP


def _record(lib, card, layout=PG, **kw):
    return ps.record(lib, card, layout, sync.card_status(lib, card, layout), label="TESTCARD", **kw)


def test_no_snapshot_yet(lib):
    p = ps.pending(lib)
    assert not p.known and not p.up_to_date and "hasn't seen" in p.headline() and p.short() == "Not connected"


def test_pending_new_updates_removed_and_saves(lib, card, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), lib)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    snap = _record(lib, card)
    assert snap["games"][a.id]["ok"] and b.id not in snap["games"] and snap["card"] == "TESTCARD"
    p = ps.pending(lib)
    assert p.new == ["Beta Game"] and p.updates == [] and p.count == 1
    assert p.headline() == "Next time you plug in: 1 new game." and p.short() == "1 to sync"
    # the cover / title changes the branded EBOOT: an update
    lib.set_title(a.id, "Alpha Remastered")
    p = ps.pending(lib)
    assert p.updates == ["Alpha Remastered"] and "1 game update" in p.headline()
    # "Keep on PC only": no longer counted as new
    lib.set_psp_sync(b.id, False)
    assert ps.pending(lib).new == []
    # newer saves on the PC than the PSP had
    bk = lib.saves_dir(a.id) / "20990101-000000"
    bk.mkdir(parents=True)
    (bk / "Save01.lsd").write_bytes(b"pc-progress")
    assert ps.pending(lib).saves_to_psp == ["Alpha Remastered"]
    # removed from the library: listed (the next sync shows it as only on the PSP)
    lib.remove(a.id)
    p = ps.pending(lib)
    assert p.removed == ["Alpha Game"] and p.updates == [] and p.saves_to_psp == []


def test_up_to_date_after_a_full_sync_and_synced_date(lib, card, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    ad = card / "PSP" / "GAME" / "AlphaGame"
    plan = twoway.plan_two_way(lib, card, PG)
    res = twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    assert not res.failed
    assert ps.load(lib)["synced"]                   # the sync marked it before the card was read
    (ad / "Save01.lsd").write_bytes(b"psp")
    _record(lib, card)
    p = ps.pending(lib)
    assert p.up_to_date and p.short() == "Up to date"
    assert p.headline().startswith("Up to date with your PSP (last synced today at ")
    # the PSP's save was backed up into the library (same files): still up to date
    saves.backup_saves(lib, a.id, card)
    assert ps.pending(lib).up_to_date


def test_engine_change_is_an_update(lib, card, tmp_path, app_home):
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    _record(lib, card)
    assert ps.pending(lib).up_to_date
    snap = ps.load(lib)
    snap["games"][a.id]["engine"] = "older-engine"
    assert ps.pending(lib, snapshot=snap).updates == ["Alpha Game"]


def test_launcher_layout_counts_launcher_changes(lib, card, tmp_path):
    from pspurp.core import pspurp as base
    if not base.launcher_available():
        import pytest
        pytest.skip("no bundled launcher")
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    sync.run_sync(sync.plan_sync(lib, card, LA, [a.id]))
    snap = _record(lib, card, LA)
    assert snap["launcher"] and ps.pending(lib).up_to_date
    snap["launcher"] = {k: "0" for k in snap["launcher"]}
    p = ps.pending(lib, snapshot=snap)
    assert p.shared == ["the PSPURP launcher and players"] and "the PSPURP launcher and players" in p.headline()


def test_home_menu_setting_change(lib, card, tmp_path):
    import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    _record(lib, card, home_menu=True)
    snap = ps.load(lib)
    snap["menu"]["needed"] = False
    assert "the PSPURP menu on HOME" not in ps.pending(lib, home_menu=True, snapshot=snap).shared
    assert "the PSPURP menu on HOME" in ps.pending(lib, home_menu=False, snapshot=snap).shared
