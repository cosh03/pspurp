"""Whole-card game detection (hand-copied games), library matching, two-way sync plan + run."""
import os
import shutil
import time
from pathlib import Path

import pytest

from conftest import ROOT, make_game
from pspurp.core import pbp, saves, sync, twoway
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout
from pspurp.core.sync import SyncState
from pspurp.core.twoway import Direction, Selection

PG, LA = Layout.PER_GAME, Layout.PSPURP
REAL_EBOOT = ROOT / "pspurp" / "engine" / "EBOOT.PBP"


def hand_copy(card: Path, name: str, title: str, src: Path | None = None, eboot_title: str | None = None,
              saves_: dict | None = None) -> Path:
    """A game folder copied to the card by hand: game data + a branded EBOOT, no pspurp.json."""
    d = card / "PSP" / "GAME" / name
    if src is None:
        make_game(d, title=title, full_package=True)
        ldb = d / "RPG_RT.ldb"
        ldb.write_bytes(ldb.read_bytes() + name.encode())   # synthetic games share one database: make it unique
    else:
        shutil.copytree(src, d)
    if eboot_title is not None:
        icon = b"\x89PNG-icon-" + eboot_title.encode()
        pic = b"\x89PNG-pic-" + eboot_title.encode()
        (d / "EBOOT.PBP").write_bytes(pbp.brand_eboot(REAL_EBOOT, eboot_title, "TEST00001", icon, pic))
    for n, data in (saves_ or {}).items():
        (d / n).write_bytes(data)
    return d


def game_src(dest: Path, title: str) -> Path:
    """make_game with a database unique to this title (synthetic games otherwise share one RPG_RT.ldb)."""
    d = make_game(dest, title=title, full_package=True)
    ldb = d / "RPG_RT.ldb"
    ldb.write_bytes(ldb.read_bytes() + title.encode())
    return d


def homebrew(card: Path, name: str) -> Path:
    d = card / "PSP" / "GAME" / name
    d.mkdir(parents=True)
    (d / "EBOOT.PBP").write_bytes(pbp.brand_eboot(REAL_EBOOT, "Some Emulator", "HB000001", None, None))
    (d / "config.txt").write_text("x")
    return d


def set_mtime(p: Path, when: float) -> None:
    os.utime(p, (when, when))


# ---- detection ---------------------------------------------------------------
def test_scan_all_games_finds_hand_copies_and_hides_other_homebrew(card):
    hand_copy(card, "YumeNikki", "ini title", eboot_title="Yume Nikki")          # title from the EBOOT
    hand_copy(card, "NoEboot", "Ini Game")                                        # title from RPG_RT.ini
    d = hand_copy(card, "Bare", "x")
    (d / "RPG_RT.ini").unlink()                                                   # title from the folder name
    homebrew(card, "Emu")
    found = {cg.path.name: cg for cg in sync.scan_all_games(card)}
    assert set(found) == {"YumeNikki", "NoEboot", "Bare"}
    yn = found["YumeNikki"]
    assert yn.title == "Yume Nikki" and not yn.managed and yn.has_eboot
    assert yn.icon0_png.startswith(b"\x89PNG-icon") and yn.pic1_png.startswith(b"\x89PNG-pic")
    assert yn.ldb_sha and yn.size_bytes > 0 and yn.layout == PG
    assert found["NoEboot"].title == "Ini Game" and not found["NoEboot"].has_eboot
    assert found["Bare"].title == "Bare"
    assert sync.scan_card(card) == []     # nothing managed yet


def test_card_status_matches_hand_copies_to_library(lib, card, tmp_path):
    src = game_src(tmp_path / "s" / "Alpha", "Alpha Game")
    a = import_game(src, lib)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), lib)
    c = import_game(game_src(tmp_path / "s" / "Gamma", "Gamma Game"), lib)
    hand_copy(card, "AlphaCopy", "", src=src, eboot_title="Renamed On PSP")        # same RPG_RT.ldb -> Alpha
    bd = hand_copy(card, "BetaByHand", "Other ini title", eboot_title="Beta Game")  # same title -> Beta
    (bd / "RPG_RT.ldb").write_bytes(b"different db")
    hand_copy(card, "Stranger", "Stranger Things", eboot_title="Stranger")          # matches nothing
    homebrew(card, "Emu")
    st = sync.card_status(lib, card, PG)
    assert st.games[a.id].state == SyncState.OUTDATED and st.games[a.id].card_game.path.name == "AlphaCopy"
    assert st.games[b.id].state == SyncState.OUTDATED and st.games[b.id].card_game.path.name == "BetaByHand"
    assert st.games[c.id].state == SyncState.NOT_ON_PSP
    assert set(st.hand_copied) == {a.id, b.id}
    assert [cg.title for cg in st.unmanaged] == ["Stranger"]
    assert st.only_on_psp == []
    assert sync.locate_game(lib, a.id, card).path.name == "AlphaCopy"
    assert sync.locate_game(lib, c.id, card) is None


def test_sync_takes_over_hand_copied_folder(lib, card, tmp_path):
    src = game_src(tmp_path / "s" / "Alpha", "Alpha Game")
    a = import_game(src, lib)
    d = hand_copy(card, "AlphaCopy", "", src=src, eboot_title="Alpha Game", saves_={"Save01.lsd": b"psp save"})
    (d / "my_notes.txt").write_text("keep me")
    before = {p.relative_to(d).as_posix(): p.stat().st_mtime_ns for p in d.rglob("*") if p.is_file()}
    plan = sync.plan_sync(lib, card, PG, [a.id])
    assert [x.kind for x in plan.actions] == [sync.ActionKind.UPDATE]
    act = plan.actions[0]
    assert act.dest == d and act.delete == []
    # identical hand-copied files are kept, only differing ones (the EBOOT) are rewritten
    # EasyRPG.ini comes along when the fixture's full-colour images switched the engine extensions on
    assert set(act.copy) - {"EasyRPG.ini"} == {"EBOOT.PBP"}
    res = sync.run_sync(plan)
    assert not res.failed
    assert sync.read_manifest(d)["game_id"] == a.id
    assert (d / "Save01.lsd").read_bytes() == b"psp save" and (d / "my_notes.txt").exists()
    after = {p.relative_to(d).as_posix(): p.stat().st_mtime_ns for p in d.rglob("*") if p.is_file()}
    untouched = {k for k in before if k not in ("EBOOT.PBP",)}
    assert all(before[k] == after[k] for k in untouched)
    assert sync.card_status(lib, card, PG).games[a.id].state == SyncState.SYNCED
    assert not list(card.rglob("*.pspurp-part"))
    assert len(sync.scan_all_games(card)) == 1


def test_saves_module_sees_hand_copied_games(lib, card, tmp_path):
    src = game_src(tmp_path / "s" / "Alpha", "Alpha Game")
    a = import_game(src, lib)
    hand_copy(card, "AlphaCopy", "", src=src, saves_={"Save01.lsd": b"one", "Save03.lsd": b"three"})
    assert [p.name for p in saves.saves_on_card(lib, a.id, card)] == ["Save01.lsd", "Save03.lsd"]
    b = saves.backup_saves(lib, a.id, card)
    assert b is not None and b.files == ["Save01.lsd", "Save03.lsd"]
    assert saves.backup_all(lib, card) == {a.id: saves.list_backups(lib, a.id)[0]}


# ---- two-way plan ------------------------------------------------------------
@pytest.fixture
def world(lib, card, tmp_path):
    """Library: Alpha (synced, saves differ), Beta (not on PSP, PC backup), Gamma (hand copy on PSP).
    Card: Alpha, Gamma (by hand), Stranger (PSP-only, with a save), Emu (hidden)."""
    src_a = game_src(tmp_path / "s" / "Alpha", "Alpha Game")
    src_g = game_src(tmp_path / "s" / "Gamma", "Gamma Game")
    a = import_game(src_a, lib)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), lib)
    g = import_game(src_g, lib)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    ad = card / "PSP" / "GAME" / "AlphaGame"
    hand_copy(card, "GammaHand", "", src=src_g, eboot_title="Gamma Game", saves_={"Save02.lsd": b"g-psp"})
    sd = hand_copy(card, "Stranger", "Stranger Things", eboot_title="Stranger", saves_={"Save01.lsd": b"s-psp"})
    homebrew(card, "Emu")
    # Alpha: PC backup (older) vs PSP save (newer, different content)
    (ad / "Save01.lsd").write_bytes(b"alpha-old")
    set_mtime(ad / "Save01.lsd", time.time() - 3600)
    saves.backup_saves(lib, a.id, card)
    (ad / "Save01.lsd").write_bytes(b"alpha-new")
    set_mtime(ad / "Save01.lsd", time.time() - 60)
    # Beta: only a PC backup (imported from the source folder)
    bk = lib.saves_dir(b.id) / "20260101-120000"
    bk.mkdir(parents=True)
    (bk / "Save01.lsd").write_bytes(b"beta-pc")
    return dict(a=a, b=b, g=g, ad=ad, sd=sd)


def own_backups(lib, card, game_id):
    """The card gets an id, and this game's backups are the ones taken off it."""
    (card / "PSP" / "PSPURP").mkdir(parents=True, exist_ok=True)
    (card / "PSP" / "PSPURP" / "card-id.txt").write_text("cafe0123cafe0123\n")
    for b in saves.list_backups(lib, game_id):
        b.path.rename(b.path.with_name(b.id + twoway.save_origin.tag_for(card)))


def test_plan_two_way_proposes_both_directions(lib, card, world):
    a, b, g = world["a"], world["b"], world["g"]
    own_backups(lib, card, a.id)
    plan = twoway.plan_two_way(lib, card, PG)
    by = {it.key: it for it in plan.items}
    # Alpha: game up to date, saves differ, PSP newer -> pull proposed, user may flip
    ia = by[a.id]
    assert ia.game_action is None and ia.save_clash and ia.save_action == Direction.TO_PC
    assert "PSP saves are newer" in ia.save_note()
    assert "PC saves are newer" in ia.save_note(Direction.TO_PSP)
    # Beta: copy to PSP + push its PC backup
    ib = by[b.id]
    assert ib.game_action == Direction.TO_PSP and ib.game_label == "Copy to the PSP" and ib.game_bytes > 0
    assert ib.save_action == Direction.TO_PSP and not ib.save_clash and ib.psp_saves is None
    # Gamma: hand copy taken over + its PSP save backed up
    ig = by[g.id]
    assert ig.game_action == Direction.TO_PSP and ig.hand_copied and "hand copy" in ig.game_label
    assert ig.save_action == Direction.TO_PC and ig.pc_saves is None
    # Stranger: PSP-only -> add to the library, saves come along
    (istr,) = [it for it in plan.items if it.game_id == ""]
    assert istr.title == "Stranger" and istr.game_action == Direction.TO_PC and istr.saves_with_game
    assert istr.icon_png.startswith(b"\x89PNG-icon") and "along with the game" in istr.save_note()
    assert not any("Emu" in it.title for it in plan.items)
    assert {it.key for it in plan.section(Direction.TO_PSP)} == {a.id, b.id, g.id}
    assert {it.key for it in plan.section(Direction.TO_PC)} == {a.id, g.id, istr.key}
    sel = Selection.proposed(plan)
    # the net figure: Beta's whole copy + Gamma's differences minus what they replace, plus one file of headroom
    beta_save = sum(f.stat().st_size for f in ib.pc_saves.files)
    assert twoway.selected_bytes(plan, sel) == max(0, ib.game_bytes + ig.game_net_bytes + beta_save) + ig.game_headroom
    assert twoway.fits(plan, sel) and not plan.is_empty


def test_run_two_way_proposed_selection(lib, card, world):
    a, b, g, ad = world["a"], world["b"], world["g"], world["ad"]
    plan = twoway.plan_two_way(lib, card, PG)
    sel = Selection.proposed(plan)
    prog = []
    res = twoway.run_two_way(plan, sel, progress=lambda f, m: prog.append(f), lib=lib)
    assert not res.failed and not res.cancelled and prog[-1] == 1.0
    # Alpha's newer PSP save is now the newest backup; the PSP file is untouched
    assert (ad / "Save01.lsd").read_bytes() == b"alpha-new"
    assert (saves.list_backups(lib, a.id)[0].path / "Save01.lsd").read_bytes() == b"alpha-new"
    # Beta copied + its PC save pushed
    bd = card / "PSP" / "GAME" / "BetaGame"
    assert (bd / "RPG_RT.ldb").exists() and (bd / "Save01.lsd").read_bytes() == b"beta-pc"
    # Gamma taken over, its save backed up
    assert sync.read_manifest(card / "PSP" / "GAME" / "GammaHand")["game_id"] == g.id
    assert (saves.list_backups(lib, g.id)[0].path / "Save02.lsd").read_bytes() == b"g-psp"
    # Stranger added to the library: EBOOT title/icon, no EBOOT or manifest copied, save = first backup
    assert len(res.added_ids) == 1
    rec = lib.get(res.added_ids[0])
    assert rec.title == "Stranger" and rec.source == "PSP memory stick" and not rec.needs_rtp
    assert lib.icon0_path(rec.id).read_bytes().startswith(b"\x89PNG-icon")
    assert lib.pic1_path(rec.id).read_bytes().startswith(b"\x89PNG-pic")
    files = {p.name.lower() for p in lib.game_dir(rec.id).rglob("*")}
    assert "eboot.pbp" not in files and "pspurp.json" not in files and "save01.lsd" not in files
    assert saves.list_backups(lib, rec.id)[0].files == ["Save01.lsd"]
    # everything now agrees: the plan is empty except the new game's hand copy (taken over next time)
    plan2 = twoway.plan_two_way(lib, card, PG)
    left = [it for it in plan2.items if it.game_action or it.save_action]
    assert [it.game_id for it in left] == [rec.id] and left[0].hand_copied
    assert sync.card_status(lib, card, PG).games[a.id].state == SyncState.SYNCED
    assert sync.card_status(lib, card, PG).unmanaged == []


def test_run_two_way_flipped_save_direction_backs_up_psp_first(lib, card, world):
    a, ad = world["a"], world["ad"]
    own_backups(lib, card, a.id)
    plan = twoway.plan_two_way(lib, card, PG)
    sel = Selection({k: False for k in (it.key for it in plan.items)}, {a.id: Direction.TO_PSP})
    n_before = len(saves.list_backups(lib, a.id))
    res = twoway.run_two_way(plan, sel, lib=lib)
    assert not res.failed
    assert (ad / "Save01.lsd").read_bytes() == b"alpha-old"            # PC backup now on the PSP
    backups = saves.list_backups(lib, a.id)
    assert len(backups) == n_before + 1                                 # PSP save was backed up first
    assert (backups[0].path / "Save01.lsd").read_bytes() == b"alpha-new"
    assert "backed up before replacing" in " ".join(res.done)
    assert not (card / "PSP" / "GAME" / "BetaGame").exists()            # untouched: game data unticked


def test_push_without_game_on_psp_is_reported_not_crashed(lib, card, world):
    b = world["b"]
    plan = twoway.plan_two_way(lib, card, PG)
    sel = Selection({}, {b.id: Direction.TO_PSP})
    res = twoway.run_two_way(plan, sel, lib=lib)
    assert b.title in res.failed and "isn't on the memory stick" in res.failed[b.title]


def test_identical_saves_need_nothing_and_removal_is_kept(lib, card, world):
    a, ad = world["a"], world["ad"]
    saves.backup_saves(lib, a.id, card)           # now the newest backup equals the PSP save
    plan = twoway.plan_two_way(lib, card, PG)
    ia = plan.get(a.id)
    assert ia.save_action is None and not ia.save_clash and "same on both sides" in ia.save_note()
    # a managed game whose library entry is gone: offered for adding, or removed when asked
    lib.remove(a.id)
    plan = twoway.plan_two_way(lib, card, PG)
    only = [it for it in plan.items if it.card_game is not None and it.card_game.path == ad]
    assert only and only[0].game_action == Direction.TO_PC and only[0].title == "Alpha Game"
    plan = twoway.plan_two_way(lib, card, PG, remove_ids=[a.id])
    assert [cg.path for cg in plan.remove] == [ad] and not any(it.card_game and it.card_game.path == ad for it in plan.items)
    res = twoway.run_two_way(plan, Selection(), lib=lib)
    assert not res.failed and (ad / "Save01.lsd").exists() and not (ad / "RPG_RT.ldb").exists()


def test_plan_two_way_cancel_is_clean(lib, card, world):
    from pspurp.core.jobs import CancelToken
    plan = twoway.plan_two_way(lib, card, PG)
    tok = CancelToken()
    tok.cancel()
    res = twoway.run_two_way(plan, Selection.proposed(plan), cancel=tok, lib=lib)
    assert res.cancelled and not res.added_ids


# ---- "Keep on PC only" + sync dialog wording ------------------------------------

def test_keep_on_pc_only_unticked_and_removable(lib, card, world):
    a, b, ad = world["a"], world["b"], world["ad"]
    lib.set_psp_sync(b.id, False)
    lib.set_psp_sync(a.id, False)
    assert not type(lib)(lib.root).get(b.id).psp_sync                  # saved with the library
    plan = twoway.plan_two_way(lib, card, PG)
    ib, ia = plan.get(b.id), plan.get(a.id)
    assert ib.pc_only and ib.game_action == Direction.TO_PSP and not ib.can_remove
    assert ia.pc_only and ia.can_remove and ia.remove_bytes > 0
    sel = Selection.proposed(plan)
    assert not sel.game_on(ib) and sel.save_dir(ib) is None          # unticked, PC save not pushed
    assert sel.save_dir(ia) == Direction.TO_PC                         # PSP saves may still be backed up
    # space bar ignores them unless ticked
    base = twoway.selected_change(plan, sel)[0]
    sel.games[b.id] = True
    assert twoway.selected_change(plan, sel)[0] > base
    sel.games[b.id] = False
    # remove Alpha from the PSP: its PSP saves are backed up first, the card copy's saves stay
    sel.remove[a.id] = True
    sel.saves[a.id] = None
    assert twoway.selected_change(plan, sel)[1] >= ia.remove_bytes
    n = len(saves.list_backups(lib, a.id))
    res = twoway.run_two_way(plan, sel, lib=lib)
    assert not res.failed
    assert len(saves.list_backups(lib, a.id)) == n + 1
    assert (saves.list_backups(lib, a.id)[0].path / "Save01.lsd").read_bytes() == b"alpha-new"
    assert not (ad / "RPG_RT.ldb").exists() and (ad / "Save01.lsd").exists()
    assert not (card / "PSP" / "GAME" / "BetaGame").exists()


def test_sync_item_subtitle_shows_system_and_size(lib, card, world):
    plan = twoway.plan_two_way(lib, card, PG)
    ia = plan.get(world["a"].id)
    assert ia.subtitle.startswith("RPG Maker") and ia.subtitle.endswith(("KB", "MB", "B", "GB"))
    assert "AlphaGame" not in ia.subtitle


def test_save_note_equal_times_describes_file_set(lib, tmp_path):
    t = time.time() - 100
    psp_dir, pc_dir = tmp_path / "psp", lib.saves_dir("k") / "20260101-120000-card-c1"
    psp_dir.mkdir()
    pc_dir.mkdir(parents=True)
    for d, names in ((psp_dir, ["Save01.lsd"]), (pc_dir, ["Save01.lsd", "Save14.lsd", "Save15.lsd"])):
        for n in names:
            (d / n).write_bytes(b"same" if n == "Save01.lsd" else b"old-" + n.encode())
            set_mtime(d / n, t if n == "Save01.lsd" else t - 5000)
    it = twoway.SyncItem("k", "T", "k")
    it.psp_saves = twoway._side(list(psp_dir.iterdir()))
    c = twoway.choose_saves(lib, "k", it.psp_saves, twoway.save_origin.Card("c1"))
    it.pc_saves, it.save_action, it.save_clash = c.pc, c.action, c.clash
    assert it.save_clash and it.save_action == Direction.TO_PC
    note = it.save_note(Direction.TO_PC)
    assert "newer" not in note and "2 old save files removed on the PSP" in note


# ---- last_sync.json ----------------------------------------------------------------
def test_run_two_way_writes_last_sync_report(lib, card, world):
    import json
    plan = twoway.plan_two_way(lib, card, PG)
    res = twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    r = json.loads((card / "PSP" / "PSPURP" / "last_sync.json").read_text("utf-8"))
    assert r["version"] == 1 and r["stamp"] and isinstance(r["time"], int)
    assert world["b"].title in r["added"] and r["imported"] == ["Stranger"]
    assert r["saves_pushed"] == 1 and r["saves_backed_up"] >= 2
    assert r["problems"] == [] and not res.failed
    assert isinstance(r["free_before_mb"], int) and isinstance(r["free_after_mb"], int)


def test_run_two_way_report_lists_problems(lib, card, world):
    import json
    b = world["b"]
    plan = twoway.plan_two_way(lib, card, PG)
    twoway.run_two_way(plan, Selection({}, {b.id: Direction.TO_PSP}), lib=lib)
    r = json.loads((card / "PSP" / "PSPURP" / "last_sync.json").read_text("utf-8"))
    assert r["problems"] and r["problems"][0].startswith(f"{b.title}: ")


def test_run_two_way_cancelled_before_anything_writes_no_report(lib, card, world):
    from pspurp.core.jobs import CancelToken
    plan = twoway.plan_two_way(lib, card, PG)
    tok = CancelToken()
    tok.cancel()
    res = twoway.run_two_way(plan, Selection.proposed(plan), cancel=tok, lib=lib)
    assert res.cancelled and not (card / "PSP" / "PSPURP" / "last_sync.json").exists()


def test_report_write_failure_does_not_fail_the_sync(lib, card, world, monkeypatch):
    from pspurp.core import sync_report

    def boom(*a, **k):
        raise OSError("read-only")
    monkeypatch.setattr(sync_report, "write_report", boom)
    plan = twoway.plan_two_way(lib, card, PG)
    res = twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    assert not res.failed and not res.cancelled


def test_pc_saves_not_offered_for_a_game_that_isnt_on_the_psp(lib, card, world):
    """A game removed from the PSP (its folder keeps leftover saves at most) and kept on the PC: its PC backup is not
    "put on the PSP"; a game being copied takes its saves along."""
    a = world["a"]
    lib.get(a.id).psp_sync = False
    lib.save()
    sync.run_sync(sync.plan_sync(lib, card, PG, [], [a.id]))
    plan = twoway.plan_two_way(lib, card, PG)
    it = plan.get(a.id)
    assert it.save_action != Direction.TO_PSP
    b = plan.get(world["b"].id)                               # Beta: copied now, its PC save goes along
    assert b.game_action == Direction.TO_PSP and b.save_action == Direction.TO_PSP
