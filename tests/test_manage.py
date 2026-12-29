"""Net space math, take-over of hand copies (same and other layout), no copy-back of games added PSP → PC,
and the Manage view's delete / move-to-PC flows (temp card dirs only)."""
import os
from pathlib import Path

import pytest

from conftest import make_game
from pspurp.core import manage, saves, sync, twoway
from pspurp.core.errors import PSPURPError
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout
from pspurp.core.sync import SyncState
from pspurp.core.twoway import Direction, Selection
from test_twoway import game_src, hand_copy, homebrew

PG, LA = Layout.PER_GAME, Layout.PSPURP


def sizes(folder: Path) -> dict[str, int]:
    return {p.relative_to(folder).as_posix(): p.stat().st_size for p in folder.rglob("*") if p.is_file()}


# ---- space math ----------------------------------------------------------------
def test_take_over_writes_only_differences_and_counts_net_space(lib, card, tmp_path):
    """The owner's case: a game imported FROM the card, so the library copy and the hand copy share every
    file except the EBOOT (and whatever the import converted)."""
    d = hand_copy(card, "Ako", "Ako", eboot_title="Ako", saves_={"Save01.lsd": b"s"})
    rec = twoway.importer.import_from_card(sync.scan_all_games(card)[0], lib)
    plan = twoway.plan_two_way(lib, card, PG)
    it = plan.get(rec.id)
    assert it.hand_copied and it.game_action == Direction.TO_PSP and not it.whole_game
    assert it.game_files <= 2 and it.game_bytes < rec.size_bytes / 2        # EBOOT (+ EasyRPG.ini), not the game
    assert it.game_detail().startswith("Update ") and "whole game" not in it.game_detail()
    # net = new bytes minus the old EBOOT replaced in place; no headroom: the old file is deleted before the new one is written
    old_eboot = (d / "EBOOT.PBP").stat().st_size
    assert it.game_net_bytes == it.game_bytes - old_eboot
    assert it.game_headroom == 0
    sel = Selection.proposed(plan)
    assert twoway.selected_bytes(plan, sel) == max(0, it.game_net_bytes) + it.game_headroom
    # a brand-new copy needs its full size and no extra headroom
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), lib)
    plan = twoway.plan_two_way(lib, card, PG)
    ib = plan.get(b.id)
    assert ib.whole_game and ib.game_headroom == 0 and ib.game_net_bytes == ib.game_bytes
    assert ib.game_detail().startswith("Copy whole game · ")
    # the plan's total is the net figure, not the sum of game sizes
    sel = Selection.proposed(plan)
    assert twoway.selected_bytes(plan, sel) == max(0, ib.game_bytes + it.game_net_bytes) + it.game_headroom
    assert twoway.selected_bytes(plan, sel) < rec.size_bytes + b.size_bytes


def test_suggest_unticks_names_the_biggest_games_first(lib, card, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    b = import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), lib)
    plan = twoway.plan_two_way(lib, card, PG)
    sel = Selection.proposed(plan)
    plan.free_bytes = plan.get(b.id).game_bytes + sync.SPACE_MARGIN     # room for one game, not two
    out = twoway.suggest_unticks(plan, sel)
    assert len(out) == 1
    plan.free_bytes = 10
    assert {it.key for it in twoway.suggest_unticks(plan, sel)} == {a.id, b.id}
    plan.free_bytes = 10 << 30
    assert twoway.suggest_unticks(plan, sel) == []


def test_hand_copy_in_other_layout_is_renamed_into_place_not_recopied(lib, card, tmp_path):
    src = game_src(tmp_path / "s" / "Alpha", "Alpha Game")
    a = import_game(src, lib)
    d = hand_copy(card, "AlphaHand", "", src=src, eboot_title="Alpha Game", saves_={"Save01.lsd": b"psp"})
    (d / "my_notes.txt").write_text("keep me")
    before = sizes(d)
    plan = sync.plan_sync(lib, card, LA, [a.id])
    acts = [x for x in plan.actions if x.kind not in (sync.ActionKind.PSPURP, sync.ActionKind.RUNTIME)]
    assert len(acts) == 1
    act = acts[0]
    assert act.adopt_from == d and act.dest.parent.name == "games" and act.kind == sync.ActionKind.UPDATE
    assert set(act.copy) <= {"EasyRPG.ini"} and act.delete == ["EBOOT.PBP"]      # engine comes from the picker now
    assert act.bytes_to_write < 4096 and act.bytes_freed >= before["EBOOT.PBP"] and act.net_bytes < 0
    assert not act.whole_game
    res = sync.run_sync(plan)
    assert not res.failed
    assert not d.exists()
    new = act.dest
    assert sync.read_manifest(new)["game_id"] == a.id
    assert (new / "Save01.lsd").read_bytes() == b"psp" and (new / "my_notes.txt").read_text() == "keep me"
    assert not (new / "EBOOT.PBP").exists()
    after = sizes(new)
    assert all(after[k] == v for k, v in before.items() if k != "EBOOT.PBP")
    assert sync.card_status(lib, card, LA).games[a.id].state == SyncState.SYNCED
    assert len(sync.scan_all_games(card)) == 1


def test_game_added_from_psp_is_not_copied_back_in_the_same_sync(lib, card):
    sd = hand_copy(card, "Stranger", "Stranger Things", eboot_title="Stranger", saves_={"Save01.lsd": b"s"})
    plan = twoway.plan_two_way(lib, card, PG)
    assert [it.game_action for it in plan.items] == [Direction.TO_PC]
    assert twoway.selected_bytes(plan, Selection.proposed(plan)) == 0      # nothing goes onto the card
    res = twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    assert not res.failed and len(res.added_ids) == 1
    # nothing was written to the card: no manifest, no second folder, same files
    assert sync.read_manifest(sd) is None and len(sync.scan_all_games(card)) == 1
    assert not list(card.rglob("*.pspurp-part"))
    assert not any("copied to the PSP" in s for s in res.done)
    # next time: a take-over of the differences only, never a whole copy
    plan2 = twoway.plan_two_way(lib, card, PG)
    it = plan2.get(res.added_ids[0])
    assert it.hand_copied and not it.whole_game and it.game_files <= 2


# ---- manage: list / delete / move ---------------------------------------------------
@pytest.fixture
def stick(lib, card, tmp_path):
    src = game_src(tmp_path / "s" / "Alpha", "Alpha Game")
    a = import_game(src, lib)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    ad = card / "PSP" / "GAME" / "AlphaGame"
    (ad / "Save01.lsd").write_bytes(b"alpha-psp")
    src_g = game_src(tmp_path / "s" / "Gamma", "Gamma Game")
    g = import_game(src_g, lib)
    gd = hand_copy(card, "GammaHand", "", src=src_g, eboot_title="Gamma Game")
    sd = hand_copy(card, "Stranger", "Stranger Things", eboot_title="Stranger",
                   saves_={"Save01.lsd": b"s1", "Save02.lsd": b"s2"})
    hb = homebrew(card, "Emu")
    return dict(a=a, g=g, ad=ad, gd=gd, sd=sd, hb=hb)


def test_list_card_games_shows_ours_and_hand_copies_only(lib, card, stick):
    entries = manage.list_card_games(lib, card, PG)
    by = {e.path.name: e for e in entries}
    assert set(by) == {"AlphaGame", "GammaHand", "Stranger"}
    assert by["AlphaGame"].in_library and by["AlphaGame"].state == SyncState.SYNCED and by["AlphaGame"].saves == 1
    assert by["GammaHand"].in_library and by["GammaHand"].hand_copied and by["GammaHand"].state == SyncState.OUTDATED
    assert not by["Stranger"].in_library and by["Stranger"].saves == 2 and by["Stranger"].title == "Stranger"
    assert by["Stranger"].icon_png.startswith(b"\x89PNG-icon")
    assert all(e.size_bytes > 0 for e in entries)
    assert [e.in_library for e in entries] == [True, True, False]       # library games first


def test_delete_backs_up_saves_then_removes_everything(lib, card, stick):
    a, ad = stick["a"], stick["ad"]
    e = next(e for e in manage.list_card_games(lib, card, PG) if e.game_id == a.id)
    res = manage.delete_card_game(e.card_game, card, lib, backup_saves=True)
    assert not ad.exists() and not list(card.rglob("*" + manage.TRASH_SUFFIX))
    assert res.freed_bytes == e.size_bytes and res.saves_backed_up == 1
    assert (saves.list_backups(lib, a.id)[0].path / "Save01.lsd").read_bytes() == b"alpha-psp"
    assert sync.card_status(lib, card, PG).games[a.id].state == SyncState.NOT_ON_PSP
    assert (card / "PSP" / "GAME" / "Emu").exists()


def test_delete_can_keep_saves_on_the_card(lib, card, stick):
    a, ad = stick["a"], stick["ad"]
    e = next(e for e in manage.list_card_games(lib, card, PG) if e.game_id == a.id)
    res = manage.delete_card_game(e.card_game, card, lib, backup_saves=False, keep_saves=True)
    assert res.saves_kept and res.saves_backed_up == 0
    assert sorted(p.name for p in ad.iterdir()) == ["Save01.lsd", sync.MANIFEST]
    m = sync.read_manifest(ad)       # marked removed like a sync's own removal: still this game's folder
    assert m["removed"] and m["game_id"] == a.id and m["files"] == {}
    assert res.freed_bytes == e.size_bytes - len(b"alpha-psp") - (ad / sync.MANIFEST).stat().st_size
    assert saves.list_backups(lib, a.id) == []
    assert not sync.game_left_in(ad, card)          # the keep-aware "still on the PSP" check (pending)
    assert sync.card_status(lib, card, PG).games[a.id].state == SyncState.NOT_ON_PSP
    assert [s.name for s in saves.saves_on_card(lib, a.id, card)] == ["Save01.lsd"]    # Saves page finds them


@pytest.mark.parametrize("layout", [PG, LA])
def test_put_back_after_keep_saves_reuses_the_folder(lib, card, tmp_path, layout):
    """Review run51 #1: a game removed with its saves kept goes back into the same folder, save untouched
    (it made "AlphaGame2" and orphaned AlphaGame/ in the per-game layout)."""
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    sync.run_sync(sync.plan_sync(lib, card, layout, [a.id]))
    cg = next(c for c in sync.scan_card(card) if c.game_id == a.id)
    ad = cg.path
    (ad / "Save01.lsd").write_bytes(b"alpha-progress")
    manage.delete_card_game(cg, card, lib, backup_saves=True, keep_saves=True)
    assert sync.card_status(lib, card, layout).games[a.id].state == SyncState.NOT_ON_PSP
    sync.run_sync(sync.plan_sync(lib, card, layout, [a.id]))
    live = [c for c in sync.scan_card(card) if c.game_id == a.id and not c.removed]
    assert [c.path for c in live] == [ad] and not ad.with_name(ad.name + "2").exists()
    assert (ad / "Save01.lsd").read_bytes() == b"alpha-progress"
    assert sync.game_left_in(ad, card)
    assert sync.card_status(lib, card, layout).games[a.id].state == SyncState.SYNCED


def test_put_back_reuses_an_older_saves_only_folder_matching_a_backup(lib, card, tmp_path):
    """Folders an older "keep the saves" left without a manifest: reused when their saves are this game's
    (byte-identical to a backup on this PC); anything else keeps its folder and the game gets a new one."""
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    ad = card / "PSP" / "GAME" / "AlphaGame"
    (ad / "Save01.lsd").write_bytes(b"alpha-progress")
    cg = next(c for c in sync.scan_card(card) if c.game_id == a.id)
    manage.delete_card_game(cg, card, lib, backup_saves=True, keep_saves=True)
    (ad / sync.MANIFEST).unlink()                   # how fd569a1 / Manage "Keep saves" left it
    assert not sync.game_left_in(ad, card)
    (ad / "Save01.lsd").write_bytes(b"someone-else")     # not this game's backup: left alone
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    assert (card / "PSP" / "GAME" / "AlphaGame2").is_dir() and sync.read_manifest(ad) is None
    cg = next(c for c in sync.scan_card(card) if c.game_id == a.id)
    manage.delete_card_game(cg, card, lib, backup_saves=False)
    (ad / "Save01.lsd").write_bytes(b"alpha-progress")   # matches the backup: its old folder
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    live = [c for c in sync.scan_card(card) if c.game_id == a.id and not c.removed]
    assert [c.path for c in live] == [ad] and (ad / "Save01.lsd").read_bytes() == b"alpha-progress"


def test_delete_refuses_non_games_links_and_outside_paths(lib, card, stick, tmp_path):
    hb = stick["hb"]
    fake = sync.CardGame("", "Emu", hb, {})
    with pytest.raises(PSPURPError, match="doesn't look like a game PSPURP knows"):
        manage.delete_card_game(fake, card)
    assert hb.exists()
    outside = make_game(tmp_path / "elsewhere" / "Real", title="Real")
    with pytest.raises(PSPURPError, match="isn't inside"):
        manage.delete_card_game(sync.CardGame("", "Real", outside, {}), card)
    assert outside.exists()
    link = card / "PSP" / "GAME" / "Linked"
    os.symlink(outside, link)
    with pytest.raises(PSPURPError, match="is a link"):
        manage.delete_card_game(sync.CardGame("", "Linked", link, {}), card)
    assert outside.exists() and (outside / "RPG_RT.ldb").exists()
    # a link inside a game folder is removed as a link; its target is untouched
    gd = stick["gd"]
    os.symlink(outside, gd / "Linked")
    e = next(e for e in manage.list_card_games(lib, card, PG) if e.path == gd)
    manage.delete_card_game(e.card_game, card, lib)
    assert not gd.exists() and (outside / "RPG_RT.ldb").exists()


def test_move_to_pc_imports_verifies_then_deletes(lib, card, stick):
    sd = stick["sd"]
    e = next(e for e in manage.list_card_games(lib, card, PG) if not e.in_library)
    prog = []
    res = manage.move_to_pc(e.card_game, card, lib, progress=lambda f, m: prog.append(f))
    rec = res.moved_to_pc
    assert rec is not None and rec.title == "Stranger" and rec.id in lib
    assert not sd.exists() and res.freed_bytes == e.size_bytes and prog[-1] == 1.0
    assert saves.list_backups(lib, rec.id)[0].files == ["Save01.lsd", "Save02.lsd"]
    assert res.notes[0].startswith("2 save files are now a backup")
    entries = manage.list_card_games(lib, card, PG)
    assert all(e.in_library for e in entries) and len(entries) == 2
    assert sync.card_status(lib, card, PG).games[rec.id].state == SyncState.NOT_ON_PSP


def test_move_to_pc_keeps_the_card_copy_when_the_check_fails(lib, card, stick, monkeypatch):
    sd = stick["sd"]
    e = next(e for e in manage.list_card_games(lib, card, PG) if not e.in_library)
    monkeypatch.setattr(manage.sync, "_cached_sha", lambda p: "not-the-same")
    with pytest.raises(PSPURPError, match="nothing was deleted"):
        manage.move_to_pc(e.card_game, card, lib)
    assert sd.exists() and (sd / "RPG_RT.ldb").exists()


@pytest.mark.parametrize("how", ["add", "move"])
def test_add_and_move_from_a_mounted_stick_take_the_psp_names(lib, card, tmp_path, how):
    # #94: the PSP's "café.txt" is "cafﾃｩ.txt" on a mounted stick (names.fat_name): Add to library / Move to this PC
    # give the library the PSP's names; a computer's own name ("naïve.txt", no PSP name) stays as it is
    from pspurp.core import importer, names
    d = hand_copy(card, "Kana", "Kana", eboot_title="Kana")
    (d / names.fat_name("café.txt")).write_bytes(b"c")
    (d / names.fat_name("Música")).mkdir()
    (d / names.fat_name("Música") / names.fat_name("ひらがな.txt")).write_bytes(b"h")
    (d / "naïve.txt").write_bytes(b"n")
    cg = next(g for g in sync.scan_all_games(card) if g.path == d)
    rec = importer.import_from_card(cg, lib) if how == "add" else manage.move_to_pc(cg, card, lib).moved_to_pc
    have = set(lib.file_index(rec.id))
    assert {"café.txt", "Música/ひらがな.txt", "naïve.txt"} <= have, sorted(have)
    assert not any("ﾃ" in r for r in have)
    assert not list((lib.root / "tmp").glob("stick-*"))       # the staged copy is gone
    assert d.exists() == (how == "add")


def test_add_from_a_shadow_mirror_keeps_its_names(lib, tmp_path):
    # a shadow card's mirror already holds the PSP's names: nothing is converted (even a name that looks converted)
    from pspurp.core import importer, names
    from pspurp.core.shadow import ShadowCard
    mirror = ShadowCard(tmp_path / "shadow").card_root
    d = hand_copy(mirror, "Kana", "Kana", eboot_title="Kana")
    (d / names.fat_name("café.txt")).write_bytes(b"c")
    cg = next(g for g in sync.scan_all_games(mirror) if g.path == d)
    rec = importer.import_from_card(cg, lib)
    assert names.fat_name("café.txt") in set(lib.file_index(rec.id))
