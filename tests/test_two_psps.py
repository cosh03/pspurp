"""Two PSPs, one library, the real PendingChanges over the link protocol: what is chosen for one PSP never happens to the
other, and a removal never takes a save nobody has seen (review save-by-name r1, B1-B3)."""
import json
import os
import shutil
import time

import pytest

from pspurp.core import cardfs, cli, manage, pspurp, save_origin, saves, sync, sync_core, twoway
from pspurp.core import psplink_transfer as pt
from pspurp.core.errors import PSPURPError
from pspurp.core.importer import import_game
from pspurp.core.link_state import parse_journal
from pspurp.core.pending import Group, PendingChanges, _stuck_trash_note
from pspurp.core.psplink_fake import FakePsp
from pspurp.core.settings import Layout, Settings
from test_pending import hello, journal_text
from test_twoway import game_src

CID = {"A": "aaaaaaaaaaaaaaaa", "B": "bbbbbbbbbbbbbbbb"}
NOW = time.time()
ENTRY = FakePsp._entry


class Two:
    def __init__(self, lib, tmp):
        self.lib, self.root, self.t = lib, {}, None
        self.gid = import_game(game_src(tmp / "s/Alpha", "Alpha Game"), lib).id
        self.st = Settings()
        self.st.layout, self.st.home_menu = Layout.PSPURP, None
        self.m = PendingChanges(lib, self.st)
        for n in "AB":
            r = self.root[n] = tmp / n
            (r / "PSP/GAME").mkdir(parents=True)
            (r / "PSP/PSPURP").mkdir(parents=True)
            (r / "PSP/PSPURP/card-id.txt").write_text(CID[n] + "\n")

    def unplug(self):
        if self.t is not None:
            self.m.link_disconnected()
            self.t.close()
            self.t = None
        self.m.usb_disconnected()

    def plug(self, n, verify=True, usb=False):
        self.unplug()
        if usb:
            self.m.usb_connected(self.root[n])
        else:
            self.t = pt.PspTransfer.connect(FakePsp(self.root[n]).connector)
            self.m.link_connected(cardfs.link_cardfs(self.t), hello(running="launcher", card_id=CID[n]),
                                  journal=parse_journal(journal_text()))
        self.idle()
        if verify:
            self.m.verify_now()
            self.idle()

    def idle(self):
        assert self.m.wait_idle(90)

    def sync(self, keys=None, ok=True):
        assert self.m.sync(keys)
        self.idle()
        o = self.m.last_outcome
        assert not ok or not o.failed, o.failed
        return o

    def dir(self, n):
        return self.root[n] / "PSP/GAME/PSPURP/games" / pspurp.card_id(self.gid)

    def put(self, n, data, age, name="Save01.lsd"):
        p = self.dir(n) / name
        p.write_bytes(data)
        os.utime(p, (NOW - age,) * 2)

    def get(self, n, name="Save01.lsd"):
        p = self.dir(n) / name
        return p.read_bytes() if p.exists() else None

    def played(self, n):
        pspurp.card_dir(self.root[n]).mkdir(parents=True, exist_ok=True)
        (pspurp.card_dir(self.root[n]) / pspurp.LAUNCHER_STATE).write_text(
            f"stver=2\nplayed={pspurp.card_id(self.gid)} 1766900000\n")

    def tick_all(self):
        for g in Group:
            self.m.set_group_selected(g, True)

    def in_library(self):
        return {(b.path / f).read_bytes() for b in saves.list_backups(self.lib, self.gid) for f in b.files}

    def old_backup(self, name, data, age):
        d = self.lib.saves_dir(self.gid) / name
        d.mkdir(parents=True)
        (d / "Save01.lsd").write_bytes(data)
        os.utime(d / "Save01.lsd", (NOW - age,) * 2)
        self.m.library_changed()
        self.idle()

    def row(self):
        return self.m.item("save:" + self.gid)


@pytest.fixture
def t(lib, tmp_path):
    x = Two(lib, tmp_path)
    for n in "AB":                      # the game on both, no saves
        x.plug(n)
        x.sync()
    yield x
    FakePsp._entry = ENTRY
    x.unplug()
    x.m.close()


@pytest.fixture
def both(t):
    """Both have played on and synced; A has newer saves again."""
    t.put("A", b"A-progress", 100)
    t.put("B", b"B-progress", 9000)
    for n in "AB":
        t.plug(n)
        t.sync()
    t.put("A", b"A-progress2", 50)
    return t


# ---- B1: whose saves a backup holds ------------------------------------------------------------------------------
@pytest.mark.parametrize("usb", [False, True])
def test_an_old_imported_backup_is_nobodys(t, usb):
    t.lib.get(t.gid).source = "PSP memory stick"             # (an older build: taken off PSP A, dated that day)
    t.old_backup("20261128-192846-imported", b"A-progress", 5000)
    t.put("B", b"B-progress", 20000)
    t.plug("B", usb=usb)
    t.sync()
    assert t.get("B") == b"B-progress" and b"B-progress" in t.in_library()
    assert t.row().asked and not t.row().selected


def test_the_first_import_does_not_beat_a_later_backup(t):
    """The import is dated its day; the PSP's own clock (2011) dates the later backup before it."""
    t.old_backup("20261128-192846-imported", b"A-first", 5000)
    t.old_backup("20261220-121545", b"A-progress", 90000)
    t.put("A", b"A-progress", 90000)
    t.plug("A")
    t.sync()
    assert t.get("A") == b"A-progress" and t.row() is None


# ---- B2: a choice is for the PSP it was made on ---------------------------------------------------------------------
@pytest.mark.parametrize("usb", [False, True])
@pytest.mark.parametrize("one", [False, True])
def test_a_tick_stays_with_its_psp(both, usb, one):
    t = both
    t.plug("A")
    if one:
        t.m.set_selected("save:" + t.gid, True)
    else:
        t.tick_all()
    t.plug("A")
    t.sync()
    t.put("A", b"A-progress3", 20)
    t.plug("A")
    t.tick_all()                                              # and the cable goes before Sync
    t.plug("B", usb=usb)
    assert t.row().asked and not t.row().selected
    t.sync()
    assert t.get("B") == b"B-progress"
    t.plug("A")
    assert t.row().selected and t.get("A") == b"A-progress3"


def test_sync_on_connect_takes_no_tick_along(both):
    t = both
    t.plug("A")
    t.sync()
    t.plug("A")
    t.tick_all()
    t.m.set_selected("save:" + t.gid, True)
    t.st.auto_sync_on_connect = True
    t.plug("B", verify=False)
    time.sleep(1)
    t.idle()
    assert t.get("B") == b"B-progress"


def test_a_tick_counts_only_for_the_offer_it_was_made_on(t):
    """One PSP: "tick all" while the row says "Back up …", Back up on the Saves page, Sync: the row is another by then."""
    t.put("A", b"A-progress", 100)
    t.plug("A")
    t.sync()
    t.put("B", b"B-progress", 9000)
    t.plug("B")
    t.tick_all()
    assert t.row().selected and not t.row().asked
    with t.m.card_session() as lc:
        saves.backup_saves(t.lib, t.gid, lc)
    t.m.library_changed()
    t.idle()
    assert t.row().asked and not t.row().selected
    t.sync()
    assert t.get("B") == b"B-progress"


def test_a_tick_on_other_saves_ends_when_this_psp_plays_on(both):
    t = both
    t.plug("A")
    t.sync()
    t.put("A", b"A-progress3", 5)
    t.plug("A")
    t.sync()
    t.plug("B")
    t.m.set_selected("save:" + t.gid, True)
    assert t.row().selected
    t.put("B", b"B-progress2", 60)                            # (still older than A's)
    t.plug("B")
    t.sync()
    t.sync()
    assert t.get("B") == b"B-progress2" and b"B-progress2" in t.in_library()
    t.m.set_selected("save:" + t.gid, True)                   # and one that stays the same offer counts
    t.sync()
    assert t.get("B") == b"A-progress3"


@pytest.mark.parametrize("in_lib", [False, True])
@pytest.mark.parametrize("usb", [False, True])
def test_a_removal_stays_with_its_psp(t, in_lib, usb):
    t.put("A", b"A-progress", 100)
    t.put("B", b"B-progress", 9000)
    if not in_lib:
        t.lib.remove(t.gid)
        t.m.library_changed()
        t.idle()
    t.plug("A")
    key = next(g.key for g in t.m.on_psp if "Alpha" in g.title)
    assert t.m.request_removal([key], keep_saves=False, card=t.m.card_key())
    card = t.m.card_key()
    t.plug("B", usb=usb)
    assert not any(i.key.startswith("psprm:") for i in t.m.items()) and not any(g.removal for g in t.m.on_psp)
    t.sync()
    assert t.get("B") == b"B-progress" and (t.dir("B") / "RPG_RT.ldb").exists()
    assert not t.m.request_removal([key], keep_saves=False, card=card)      # a question answered after the swap
    assert not t.m.add_to_library(key, then_remove=True, card=card)
    with pytest.raises(PSPURPError, match="Another memory stick"):
        with t.m.card_session(card=card):
            pass
    t.plug("A")                                                             # it still waits for its own PSP
    t.sync()
    assert t.get("A") is None and t.get("B") == b"B-progress"


def test_sync_pressed_for_a_psp_that_is_gone(both):
    t = both
    t.plug("A")
    real = t.m._wait_worker

    def swap(cancel):
        t.m._wait_worker = real
        t.unplug()
        t.t = pt.PspTransfer.connect(FakePsp(t.root["B"]).connector)
        t.m.link_connected(cardfs.link_cardfs(t.t), hello(running="launcher", card_id=CID["B"]),
                           journal=parse_journal(journal_text()))
    t.m._wait_worker = swap
    o = t.sync(ok=False)
    assert "Another memory stick" in o.failed["Sync"] and not o.done
    assert t.get("B") == b"B-progress"


def test_a_plan_runs_on_no_other_stick(both, tmp_path):
    """USB drive mode: the sync window's plan, the stick swapped at the same mount folder."""
    t = both
    t.unplug()
    lib, mount = t.lib, tmp_path / "mnt"
    mount.symlink_to(t.root["B"])
    p = sync_core.plan_for(lib, mount, Layout.PSPURP)
    entries = manage.list_card_games(lib, mount, Layout.PSPURP)
    sel = twoway.Selection.proposed(p)
    assert p.card_id == CID["B"] and sel.saves[t.gid] is None
    sel.saves[t.gid] = twoway.Direction.TO_PSP
    mount.unlink()
    mount.symlink_to(t.root["A"])
    with pytest.raises(PSPURPError, match="Another memory stick"):
        sync_core.run_plan(p, sel, lib=lib)
    from pspurp.ui.manage_dialog import _run_batch
    done, failed, _ = _run_batch(entries, mount, lib, "delete", True, False)
    assert not done and "Another memory stick" in failed["Alpha Game"]
    assert t.get("A") == b"A-progress2"
    with pytest.raises(PSPURPError):
        save_origin.same_card(mount, CID["B"])


# ---- B3: a removal and a save the listing leaves out ----------------------------------------------------------------
def cut(name, by_name=True):
    """The PSP's listings leave this file out; ``by_name``: asked for by name it is there."""
    hits = []

    def entry(self, *a):
        if any(isinstance(x, str) and x.lower().endswith(name.lower()) and not (by_name and x.startswith("ms0:")) for x in a):
            hits.append(1)
            return None
        return ENTRY(self, *a)
    FakePsp._entry = entry
    return hits


def fat_game(t, n="B"):
    """Enough files for the quick removal (one rename)."""
    d = t.dir(n) / "CharSet"
    d.mkdir(exist_ok=True)
    m = json.loads((t.dir(n) / "pspurp.json").read_text())
    for i in range(12):
        (d / f"{i}.png").write_bytes(b"x")
        m["files"][f"CharSet/{i}.png"] = [1, ""]
    (t.dir(n) / "pspurp.json").write_text(json.dumps(m))


def settle(t):
    for _ in range(50):
        t.idle()
        if not (t.m._shadow.meta.get("trash") or {}):
            return
        time.sleep(.1)
    raise AssertionError(t.m._shadow.meta["trash"])


@pytest.mark.parametrize("keep", [True, False])
@pytest.mark.parametrize("played", [True, False])
@pytest.mark.parametrize("in_lib", [True, False])
@pytest.mark.parametrize("other", [True, False])
@pytest.mark.parametrize("name, by_name", [("Save05.lsd", True), ("Save05.lsd", False), ("progress.dat", True)])
def test_a_removal_leaves_a_save_nobody_has_seen(t, keep, played, in_lib, other, name, by_name):
    """``name``: one PSPURP can ask for (when the PSP finds it), one it can't."""
    fat_game(t)
    if played:
        t.played("B")
    if other:
        t.put("B", b"B-first", 9000)
    t.put("B", b"B-progress", 100, name)
    if not in_lib:
        t.lib.remove(t.gid)
        t.m.library_changed()
        t.idle()
    hits = cut(name, by_name)
    t.plug("B")
    g = next(g for g in t.m.on_psp if "Alpha" in g.title)
    assert g.saves == int(other) and hits
    t.m.request_removal([g.key], keep_saves=keep)
    o = t.sync(ok=False)
    settle(t)
    note = _stuck_trash_note(t.m._shadow)
    said = " ".join(o.done) + " ".join(o.failed.values()) + note
    for _ in range(100):                                           # (where he reads it)
        if note in t.m.health.text:
            break
        time.sleep(.05)
    assert note in t.m.health.text
    FakePsp._entry = ENTRY
    there = t.get("B", name) == b"B-progress"
    if there and not (t.dir("B") / "RPG_RT.ldb").exists():
        assert sync.read_manifest(t.dir("B")).get("removed")       # (the folder still says whose it is)
    assert there or (in_lib and not keep and b"B-progress" in t.in_library()), said
    if there and "Nothing was removed" not in said:
        assert "saves kept there" in said or name in said or "maybe a save" in said, said
    found = name == "Save05.lsd" and by_name
    if not found:
        assert not (t.dir("B") / "RPG_RT.ldb").exists() and not (t.dir("B") / "CharSet").exists()
    if not in_lib and not keep and found:
        assert "Nothing was removed" in said or "couldn't be read" in said
        assert (t.dir("B") / "RPG_RT.ldb").exists()
        assert not other or t.get("B") == b"B-first"
    t.plug("B")                       # the whole list now: a removal that didn't come off is done, never without a copy
    o = t.sync(ok=False)
    assert "isn't on the memory stick" not in " ".join(o.failed.values())
    assert not there or t.get("B", name) == b"B-progress" or (in_lib and not keep and b"B-progress" in t.in_library())


def test_a_save_in_a_folder_without_its_manifest_is_the_games(t):
    """(a removed game whose folder stayed, or a manifest a repair took)"""
    d = t.dir("B")
    for p in list(d.iterdir()):
        p.unlink() if p.is_file() else shutil.rmtree(p)
    (d / "Save05.lsd").write_bytes(b"B-progress")
    cg = sync.locate_game(t.lib, t.gid, t.root["B"])
    assert cg.removed and [p.name for p in cg.saves()] == ["Save05.lsd"]
    assert saves.backup_saves(t.lib, t.gid, t.root["B"]).files == ["Save05.lsd"]
    (d / "Save05.lsd").unlink()
    assert sync.locate_game(t.lib, t.gid, t.root["B"]) is None


def test_a_removed_game_without_saves_goes_whole(t):
    fat_game(t)
    t.plug("B")
    key = next(g.key for g in t.m.on_psp if "Alpha" in g.title)
    t.m.request_removal([key])
    o = t.sync()
    assert "“Alpha Game” removed from the PSP (no saves were found there)" in o.done
    settle(t)
    assert not t.dir("B").exists() and not t.m._shadow.path(key).exists()
    t.lib.get(t.gid).psp_sync = True                               # and it can come back
    t.m.library_changed()
    t.idle()
    t.m.set_selected("game:" + t.gid, True)
    t.sync()
    assert (t.dir("B") / "RPG_RT.ldb").exists()


def test_a_removed_game_comes_back_before_its_parts_are_freed(t, monkeypatch):
    fat_game(t)
    t.plug("B")
    monkeypatch.setattr(PendingChanges, "_reclaim_due", lambda self: False)
    key = next(g.key for g in t.m.on_psp if "Alpha" in g.title)
    t.m.request_removal([key])
    t.sync()
    assert t.m._shadow.meta["trash"] and t.dir("B").exists()
    t.lib.get(t.gid).psp_sync = True
    t.m.library_changed()
    t.idle()
    t.m.set_selected("game:" + t.gid, True)
    t.sync()
    monkeypatch.undo()
    settle(t)
    assert (t.dir("B") / "RPG_RT.ldb").exists() and sync.read_manifest(t.dir("B")).get("files")


def cli_sync(t, monkeypatch, capsys, n, *args):
    fs = cardfs.link_cardfs(pt.PspTransfer.connect(FakePsp(t.root[n]).connector))
    monkeypatch.setattr("pspurp.core.library.open_library", lambda s: t.lib)
    monkeypatch.setattr("pspurp.core.settings.Settings.load", classmethod(lambda c: t.st))
    rc = cli.main(["sync", "--force", *args], opener=lambda *a, **k: cli.Conn(
        fs, "link", "PSP", CID[n], free=1 << 30, total=1 << 31, close=lambda: None))
    return rc, capsys.readouterr().out


@pytest.mark.parametrize("name", ["Save05.lsd", "progress.dat"])
def test_the_command_line_removes_the_same_way(t, monkeypatch, capsys, name):
    fat_game(t)
    t.put("B", b"B-progress", 100, name)
    t.unplug()
    cut(name)
    _rc, out = cli_sync(t, monkeypatch, capsys, "B", "--remove", t.gid)
    assert t.get("B", name) == b"B-progress"
    if name == "Save05.lsd":                                   # (the list stays cut: the game is left alone)
        assert "FAILED Alpha Game" in out and (t.dir("B") / "RPG_RT.ldb").exists()
    else:
        left = sync_core.shadow_for(t.lib, CID["B"]).meta["emptying"]
        assert "Alpha Game" in left.values() and not (t.dir("B") / "RPG_RT.ldb").exists()     # (told once that is freed)


def test_the_command_line_takes_no_one_elses_saves(both, monkeypatch, capsys):
    t = both
    t.plug("A")
    t.sync()
    t.unplug()
    cli_sync(t, monkeypatch, capsys, "B")
    cli_sync(t, monkeypatch, capsys, "B", "--only", t.gid)
    assert t.get("B") == b"B-progress"


# ---- the same on a mounted stick, deleted directly (Manage) ---------------------------------------------------------
@pytest.mark.parametrize("keep", [True, False])
@pytest.mark.parametrize("where", ["progress.dat", "CharSet/progress.dat"])
def test_manage_deletes_only_what_it_has_seen(t, monkeypatch, keep, where):
    fat_game(t)
    t.unplug()
    t.put("B", b"B-first", 9000)
    t.put("B", b"B-progress", 100, where)
    real, seen = os.walk, []

    def walk(top, *a, **k):                       # the first listing of the folder misses it
        first = not seen
        seen.append(1)
        for d, dirs, files in real(top, *a, **k):
            yield d, dirs, [f for f in files if not (first and f == "progress.dat")]
    e = next(x for x in manage.list_card_games(t.lib, t.root["B"], Layout.PSPURP))
    monkeypatch.setattr(manage.os, "walk", walk)
    r = manage.delete_card_game(e.card_game, t.root["B"], t.lib, keep_saves=keep, told=e.saves)
    monkeypatch.undo()
    assert seen and t.get("B", where) == b"B-progress" and not (t.dir("B") / "RPG_RT.ldb").exists()
    assert r.saves_kept and sync.read_manifest(t.dir("B"))["removed"] and b"B-first" in t.in_library()


def test_manage_does_not_delete_a_save_that_comes_and_goes(t, monkeypatch):
    t.unplug()
    t.put("B", b"B-first", 9000)
    t.put("B", b"B-progress", 100, "Save05.lsd")
    e = manage.list_card_games(t.lib, t.root["B"], Layout.PSPURP)[0]
    real, n = type(e.card_game).save_files, []

    def flaky(self):
        n.append(1)
        return [s for s in real(self) if s.label != "Save05.lsd"]
    monkeypatch.setattr(type(e.card_game), "save_files", flaky)
    with pytest.raises(PSPURPError, match="doesn't show all of its saves"):
        manage.delete_card_game(e.card_game, t.root["B"], t.lib)
    assert n and t.get("B", "Save05.lsd") == b"B-progress" and t.get("B") == b"B-first"


def swap_to(t, n, late_id=False, card_id="", **more):
    """The cable goes from one PSP to the other; the new link's first hello has no card id (``late_id``: the next one,
    which comes at once, has it)."""
    if t.t is not None:
        t.m.link_disconnected()
        t.t.close()
    t.t = pt.PspTransfer.connect(FakePsp(t.root[n]).connector)
    with t.m._lock:                                     # (the worker hasn't looked yet)
        t.m.link_connected(cardfs.link_cardfs(t.t), hello(running="launcher", card_id=card_id, **more),
                           journal=parse_journal(journal_text()))
        if late_id:
            t.m.link_hello(hello(running="launcher", card_id=CID[n], **more))
        assert t.m._card_known() == bool(card_id)       # (the lists are still the other PSP's: nothing starts on them)


@pytest.mark.parametrize("late_id", [False, True])
def test_a_card_id_that_comes_with_the_second_hello(both, late_id):
    t = both
    t.plug("A")
    a = sync_core.shadow_for(t.lib, CID["A"])
    before = {r: e for r, e in a.entries.items() if r.endswith(".lsd")}
    swap_to(t, "B", late_id)
    t.idle()
    assert t.m.card_key() == CID["B"] and t.m._card_known()
    t.sync()
    assert t.get("B") == b"B-progress" and t.get("A") == b"A-progress2"
    a = sync_core.shadow_for(t.lib, CID["A"])
    assert before and {r: e for r, e in a.entries.items() if r.endswith(".lsd")} == before


@pytest.mark.parametrize("late_id", [False, True])
@pytest.mark.parametrize("where", ["_card_id", "find_unlisted"])
def test_swapped_while_the_first_psp_is_looked_at(both, monkeypatch, late_id, where):
    """The worker's round for the first PSP ends after the second is there: it neither ends nor answers for that one."""
    from pspurp.core.shadow import ShadowCard
    t = both
    t.unplug()
    obj, done = (PendingChanges if where == "_card_id" else ShadowCard), []
    real = getattr(obj, where)

    def swap(self, fs):
        r = real(self, fs)
        if not done:
            done.append(1)
            swap_to(t, "B", late_id)
        return r
    monkeypatch.setattr(obj, where, swap)
    t.t = pt.PspTransfer.connect(FakePsp(t.root["A"]).connector)
    t.m.link_connected(cardfs.link_cardfs(t.t), hello(running="launcher", card_id=""),
                       journal=parse_journal(journal_text()))
    t.idle()
    assert done and t.m.card_key() == CID["B"] and t.m._card_known()
    t.sync()
    assert t.get("B") == b"B-progress" and t.get("A") == b"A-progress2"


def test_a_late_card_id_leaves_the_other_psps_zone_alone(both):
    t = both
    t.plug("A")
    a = sync_core.shadow_for(t.lib, CID["A"])
    a.meta["psp_zone_s"] = 7200
    a.save()
    t.m._shadow.meta["psp_zone_s"] = 7200
    swap_to(t, "B", True, tz_offset_min=-300, dst=0)
    t.idle()
    assert t.m.card_key() == CID["B"]
    assert sync_core.shadow_for(t.lib, CID["B"]).meta["psp_zone_s"] == -18000
    assert sync_core.shadow_for(t.lib, CID["A"]).meta["psp_zone_s"] == 7200


@pytest.mark.parametrize("usb", [False, True])
def test_swapped_while_the_first_psps_plan_is_made(both, monkeypatch, usb):
    """A lacks the game, B has it: B's folder isn't read into what is known of A, and A's next sync copies the game."""
    t = both
    t.plug("A")
    t.sync()
    shutil.rmtree(t.dir("A"))
    t.plug("A")
    t.unplug()
    t.idle()
    t.m.close()
    t.m = PendingChanges(t.lib, t.st)
    t.idle()
    t.m._missing_key = t.m._plan = None
    real, done = sync.prepare_card_copies, []

    def swap(*a, **k):
        r = real(*a, **k)
        if not done:
            done.append(1)
            if usb:
                t.unplug()
                t.m.usb_connected(t.root["B"])
            else:
                swap_to(t, "B", card_id=CID["B"])
        return r
    monkeypatch.setattr(sync, "prepare_card_copies", swap)
    t.t = pt.PspTransfer.connect(FakePsp(t.root["A"]).connector)
    t.m.link_connected(cardfs.link_cardfs(t.t), hello(running="launcher", card_id=CID["A"]),
                       journal=parse_journal(journal_text()))
    t.idle()
    assert done and t.m.card_key() == CID["B"]
    assert not any("/games/" in r for r in sync_core.shadow_for(t.lib, CID["A"]).entries)
    t.plug("A", verify=False)
    t.sync()
    assert t.get("A") == b"A-progress2" and t.get("B") == b"B-progress"


def rounds(t, monkeypatch, secs=0.7):
    """How often the worker goes round when nothing happens."""
    n, real = [], PendingChanges._work
    with monkeypatch.context() as m:
        m.setattr(PendingChanges, "_work", lambda self, *a: (n.append(1), real(self, *a))[1])
        time.sleep(0.3)
        n.clear()
        time.sleep(secs)
    return len(n)


@pytest.mark.parametrize("how", ["link", "link-no-id", "usb", "hello", "verify"])
def test_the_worker_rests_after_a_psp_that_came_and_went(both, monkeypatch, how):
    t = both
    t.unplug()
    t.idle()
    with t.m._lock:                                     # (gone again before the worker looks)
        if how == "usb":
            t.m.usb_connected(t.root["B"])
            t.m.usb_disconnected()
        else:
            t.t = pt.PspTransfer.connect(FakePsp(t.root["B"]).connector)
            t.m.link_connected(cardfs.link_cardfs(t.t), hello(running="launcher", card_id="" if how == "link-no-id" else CID["B"]),
                               journal=parse_journal(journal_text()))
            if how == "hello":
                t.m.link_hello(hello(running="launcher", card_id=CID["B"], launcher="9.9.9", journal_head=5))
            t.unplug()
            if how == "verify":
                t.m.verify_now()
    assert rounds(t, monkeypatch) < 5
    t.idle()
    for n in "BA":
        t.plug(n, verify=False)
        assert t.m.card_key() == CID[n]
    t.sync()
    assert t.get("A") == b"A-progress2" and t.get("B") == b"B-progress"


def test_the_worker_rests_after_a_card_id_that_cannot_be_read(both, monkeypatch):
    t = both
    t.unplug()
    t.idle()

    def dead(self, fs):
        raise PSPURPError("read error")
    with monkeypatch.context() as m:
        m.setattr(PendingChanges, "_card_id", dead)
        t.t = pt.PspTransfer.connect(FakePsp(t.root["B"]).connector)
        with t.m._lock:
            t.m.link_connected(cardfs.link_cardfs(t.t), hello(running="launcher", card_id=""),
                               journal=parse_journal(journal_text()))
            t.m._hello_changed = True
        assert rounds(t, monkeypatch) < 5
    t.m.verify_now()                                    # "Check the memory stick" starts over
    t.idle()
    assert t.m.card_key() == CID["B"]
