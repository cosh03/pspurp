"""What a restore put on the PSP stays there (#832), and a PSP's own later-dated backup never goes over what it holds
unasked (its clock fell back, saves copied by hand). Two simulated PSPs, the real PendingChanges over the link or a
mounted stick."""
import json

import pytest

from pspurp.core import cli, manage, names, pspurp, saves, sync, twoway
from pspurp.core.importer import import_game
from pspurp.core.pending import Group
from pspurp.core.psplink_fake import FakePsp
from pspurp.core.settings import Layout
from test_twoway import game_src
from test_two_psps import CID, t  # noqa: F401 (t: fixture)

OLD, NEW = b"A-first-boss", b"A-second-boss"


def history(t, n="A", usb=False):
    """PSP ``n`` was synced after OLD and after NEW; it holds NEW and is plugged in."""
    t.put(n, OLD, 9000)
    t.plug(n, usb=usb)
    t.sync()
    t.put(n, NEW, 100)
    t.plug(n, usb=usb)
    t.sync()


def backup_of(t, data):
    return next(b for b in saves.list_backups(t.lib, t.gid) if (b.path / "Save01.lsd").read_bytes() == data)


def restore(t, data, usb, n="A"):
    b = backup_of(t, data)
    if usb:                                             # (the Saves page in USB drive mode writes to the stick)
        saves.restore_backup(t.lib, t.gid, b.id, t.root[n], overwrite=["Save01.lsd"])
    else:
        with t.m.card_session() as lc:
            saves.restore_backup(t.lib, t.gid, b.id, lc, overwrite=["Save01.lsd"])
    assert t.get(n) == data


@pytest.mark.parametrize("usb", [False, True])
def test_the_next_sync_keeps_a_restored_older_save(t, usb):
    history(t, usb=usb)
    restore(t, OLD, usb)
    for _ in range(3):
        t.plug("A", usb=usb)
        assert t.row() is None                          # nothing to do and nothing asked either
        t.tick_all()
        t.sync()
        assert t.get("A") == OLD
    assert t.in_library() == {OLD, NEW}
    assert saves.list_backups(t.lib, t.gid)[0].label.endswith("(restored to the PSP)")
    t.put("A", b"A-plays-on", 10)                       # what he plays from there comes to the PC
    t.plug("A", usb=usb)
    t.sync()
    assert t.get("A") == b"A-plays-on" and t.in_library() == {OLD, NEW, b"A-plays-on"}


@pytest.mark.parametrize("usb", [False, True])
def test_restoring_the_newer_one_again_stays_too(t, usb):
    history(t, usb=usb)
    for data in (OLD, NEW, OLD):
        restore(t, data, usb)
        t.plug("A", usb=usb)
        t.sync()
        assert t.get("A") == data and t.row() is None
    n = len(saves.list_backups(t.lib, t.gid))
    t.sync()
    assert len(saves.list_backups(t.lib, t.gid)) == n


def test_a_replaced_save_the_library_never_had_is_kept(t):
    history(t)
    t.put("A", b"A-unsynced", 50)
    restore(t, OLD, False)
    t.sync()
    assert t.get("A") == OLD and b"A-unsynced" in t.in_library()


def test_a_restore_that_leaves_other_saves_on_the_psp(t):
    history(t)
    t.put("A", b"slot-2", 40, "Save02.lsd")
    t.plug("A")
    t.sync()
    restore(t, OLD, False)
    t.sync()
    assert t.get("A") == OLD and t.get("A", "Save02.lsd") == b"slot-2" and t.row() is None


def test_a_restore_on_one_psp_says_nothing_about_the_other(t):
    history(t)
    t.put("B", b"B-old", 8000)
    t.plug("B")
    t.sync()
    t.put("B", b"B-new", 60)
    t.plug("B")
    t.sync()
    t.plug("A")
    restore(t, OLD, False)
    t.sync()
    assert t.get("A") == OLD and t.row() is None        # B's newer ones were in the list he chose from
    t.plug("B")
    t.sync()
    assert t.get("B") == b"B-new"
    t.put("B", b"B-newest", 5)                          # later ones are offered again, unticked
    t.plug("B")
    t.sync()
    for b in saves.list_backups(t.lib, t.gid):          # (this test is over in the second of the restore)
        if (b.path / "Save01.lsd").read_bytes() == b"B-newest":
            b.path.rename(b.path.with_name("20990101-000000-card-" + CID["B"]))
    t.plug("A")
    assert t.row().asked and not t.row().selected
    t.sync()
    assert t.get("A") == OLD


@pytest.mark.parametrize("usb", [False, True])
def test_backups_that_name_no_psp(t, usb):
    """His library from before the names: the restored one stays, and the rest isn't offered over it."""
    t.put("A", b"A-now", 300)
    t.old_backup("20261101-100000", OLD, 9000)
    t.old_backup("20261102-100000", b"middle", 200)
    t.plug("A", usb=usb)
    t.sync()
    restore(t, OLD, usb)
    t.plug("A", usb=usb)
    assert t.row() is None
    t.sync()
    assert t.get("A") == OLD and b"A-now" in t.in_library()


def test_the_command_line_keeps_it_too(t, app_home, capsys):
    history(t, usb=True)
    restore(t, OLD, True)
    t.unplug()
    t.st.library_dir = str(t.lib.root)
    t.st.save()
    for more in ([], ["--no-verify"]):
        assert cli.main(["sync", "--card", str(t.root["A"]), *more]) == 0
        assert t.get("A") == OLD
    out = capsys.readouterr().out
    assert "not copied over" not in out


def test_another_pc_or_a_restore_by_hand_is_asked_about(t):
    """An older save of its own that is there without a restore of this PSPURP: offered, never sent."""
    history(t)
    t.put("A", OLD, 9000)
    t.plug("A")
    row = t.row()
    assert row.asked and not row.selected and "later date" in row.detail
    t.tick_all()
    t.sync()
    assert t.get("A") == OLD
    t.m.set_selected(row.key, True)
    t.sync()
    assert t.get("A") == NEW and t.in_library() == {OLD, NEW}
    t.sync()
    assert t.get("A") == NEW and t.row() is None


@pytest.mark.parametrize("usb", [False, True])
def test_a_psp_whose_clock_fell_back(t, usb):
    """Its battery was empty: the newer progress is dated 2011. It comes to the PC, its older backup stays there."""
    history(t, usb=usb)
    years = 15 * 365 * 86400
    for i, data in enumerate((b"A-2011", b"A-2011-later")):
        t.put("A", data, years - i * 3600)
        t.plug("A", usb=usb)
        row = t.row()
        assert row.group == Group.SAVES_FROM_PSP and row.selected and ("earlier date" in row.detail) == (i == 0)
        t.sync()
        assert t.get("A") == data and data in t.in_library()
        t.plug("A", usb=usb)
        assert t.row() is None
    assert NEW in t.in_library()


def test_pc_saves_picked_over_newer_ones_stay(t):
    """The sync window's "Use the PC saves instead": the next sync doesn't bring the PSP's back."""
    from pspurp.core import sync_core
    history(t)
    t.put("A", b"A-newest", 10)
    t.unplug()

    def go(flip):
        p = sync_core.plan_for(t.lib, t.root["A"], Layout.PSPURP)
        sel = twoway.Selection.proposed(p)
        if flip:
            sel.saves[t.gid] = twoway.Direction.TO_PSP
        assert not sync_core.run_plan(p, sel, lib=t.lib).failed
        return p.get(t.gid)
    go(True)
    assert t.get("A") == NEW and b"A-newest" in t.in_library()
    assert go(False).save_action is None
    assert t.get("A") == NEW


@pytest.mark.parametrize("again", [True, False])
def test_picked_saves_that_did_not_get_there_go_with_the_next_sync(t, monkeypatch, again):
    history(t)
    t.put("A", OLD, 9000)
    init, bad = FakePsp.__init__, "ms0:/" + (t.dir("A") / "Save01.lsd").relative_to(t.root["A"]).as_posix()
    with monkeypatch.context() as m:                    # the stick doesn't take this file
        m.setattr(FakePsp, "__init__", lambda self, *a, **k: (init(self, *a, **k), self.fail_paths.update({bad: 0x80010005}))[0])
        t.plug("A")
        t.m.set_selected(t.row().key, True)
        assert t.sync(ok=False).failed and t.get("A") == OLD
    t.plug("A")
    assert t.row().selected and "broke off" in t.row().detail and len(saves.list_backups(t.lib, t.gid)) == 2
    t.m.set_selected(t.row().key, again)                # (unticked: he has thought better of it)
    t.sync()
    if not again:
        t.plug("A")
        assert t.get("A") == OLD and t.row().asked and not t.row().selected
        return
    assert t.get("A") == NEW and t.row() is None


# ---- names that aren't plain ASCII on a mounted stick ------------------------------------------------------------
@pytest.fixture
def cafe(lib, tmp_path):
    """A game with the save "café.dat" on a stick (its name there is the PSP's FAT name)."""
    r = import_game(game_src(tmp_path / "s/A", "Alpha Game"), lib)
    root = tmp_path / "stick"
    d = root / "PSP/GAME/PSPURP/games" / pspurp.card_id(r.id)
    (d / "save").mkdir(parents=True)
    (root / "PSP/PSPURP").mkdir(parents=True)
    (root / "PSP/PSPURP/card-id.txt").write_text(CID["B"])
    (d / "data.win").write_bytes(b"x")
    (d / "pspurp.json").write_text(json.dumps({"app": sync.APP_TAG, "kind": "game", "game_id": r.id, "system": "gamemaker",
                                               "title": "Alpha Game", "files": {"data.win": [1, ""]}}))
    sv = d / "save" / names.fat_name("café.dat")
    sv.write_bytes(b"progress")
    return r, root, d, sv


@pytest.mark.parametrize("keep", [False, True])
def test_the_manage_window_deletes_a_game_with_such_a_save(lib, cafe, keep):
    r, root, d, sv = cafe
    e = manage.list_card_games(lib, root, Layout.PSPURP)[0]
    manage.delete_card_game(e.card_game, root, lib, backup_saves=True, keep_saves=keep, told=1)
    assert sv.exists() if keep else not d.exists()
    b = saves.list_backups(lib, r.id)[0]
    assert b.files == ["save/café.dat"] and (b.path / b.files[0]).read_bytes() == b"progress"
    assert manage._all_backed_up(e.card_game, lib, r.id)


def test_a_save_the_stick_shows_only_sometimes_still_stops_it(lib, cafe):
    e = manage.list_card_games(lib, cafe[1], Layout.PSPURP)[0]
    with pytest.raises(manage.PSPURPError, match="café.dat"):
        manage._check_all(e.card_game, manage._keys(e.card_game, [cafe[3].name]), ["other.dat"])


def test_restoring_such_a_save_to_a_stick(lib, cafe):
    """Over the file the PSP opens, which is backed up first; no second one under a computer's name."""
    r, root, d, sv = cafe
    b = saves.backup_saves(lib, r.id, root)
    sv.write_bytes(b"later progress")
    assert saves.restore_conflicts(lib, r.id, b.id, root) == ["save/café.dat"]
    saves.restore_backup(lib, r.id, b.id, root, overwrite=["save/café.dat"])
    assert [p.name for p in (d / "save").iterdir()] == [sv.name] and sv.read_bytes() == b"progress"
    assert b"later progress" in [(x.path / f).read_bytes() for x in saves.list_backups(lib, r.id) for f in x.files]
    sv.unlink()
    saves.restore_backup(lib, r.id, b.id, root)
    assert [p.name for p in (d / "save").iterdir()] == [sv.name]
