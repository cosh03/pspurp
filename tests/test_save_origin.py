"""Two PSPs, one library: each keeps its own progress (core/save_origin.py)."""
import os
import time

import pytest

from pspurp.core import psp_snapshot, pspurp, restore_saves, save_origin, saves, sync, twoway
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout
from pspurp.core.twoway import Direction, Selection
from test_twoway import game_src, hand_copy

PG = Layout.PER_GAME
NOW = time.time()


def put(p, data, age):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, (NOW - age, NOW - age))


class Psp:
    def __init__(self, lib, root, cid):
        self.lib, self.root, self.cid = lib, root, cid
        (root / "PSP/GAME").mkdir(parents=True, exist_ok=True)
        put(root / "PSP/PSPURP/card-id.txt", cid.encode() + b"\n", 0)
        put(lib.root / "psp-shadow" / cid / "shadow.json", b"{}", 0)

    def save(self, gid):
        cg = sync.locate_game(self.lib, gid, self.root)
        return cg.save_target("Save01.lsd")

    def played(self, gid):
        p = pspurp.card_dir(self.root) / pspurp.LAUNCHER_STATE
        put(p, f"stver=2\nlast={gid}\nplayed={pspurp.card_id(gid)} 1766900000\n".encode(), 0)

    def plan(self):
        return twoway.plan_two_way(self.lib, self.root, PG)

    def item(self, gid):
        return self.plan().get(gid)

    def sync(self, tick=()):
        p = self.plan()
        sel = Selection.proposed(p)
        for gid in tick:
            sel.saves[gid] = p.get(gid).save_action
        res = twoway.run_two_way(p, sel, lib=self.lib)
        assert not res.failed
        return res


@pytest.fixture
def two(lib, tmp_path):
    g = import_game(game_src(tmp_path / "s/Alpha", "Alpha Game"), lib)
    a, b = Psp(lib, tmp_path / "A", "aaaaaaaaaaaaaaaa"), Psp(lib, tmp_path / "B", "bbbbbbbbbbbbbbbb")
    a.sync()
    b.sync()
    return a, b, g.id


def backups(lib, gid):
    return saves.list_backups(lib, gid)


def test_each_psp_keeps_its_own_progress(lib, two):
    a, b, gid = two
    put(b.save(gid), b"B-ten-hours", 5000)
    put(a.save(gid), b"A-one-hour", 100)                   # written later, by another play-through
    a.sync()
    assert save_origin.origin_of(backups(lib, gid)[0].id) == a.cid
    it = b.item(gid)                                       # its own aren't in the library yet: those first
    assert it.save_action == Direction.TO_PC and not it.save_ask
    b.sync()
    assert {save_origin.origin_of(x.id) for x in backups(lib, gid)} == {a.cid, b.cid}
    for _ in range(3):                                     # and nothing goes back and forth
        a.sync()
        b.sync()
    assert a.save(gid).read_bytes() == b"A-one-hour" and b.save(gid).read_bytes() == b"B-ten-hours"
    assert len(backups(lib, gid)) == 2 and a.item(gid).save_action is None
    it = b.item(gid)                                       # the other's newer ones are offered, not ticked
    assert it.save_action == Direction.TO_PSP and it.save_ask and it.save_clash
    assert "another PSP" in it.save_note() and Selection.proposed(b.plan()).save_dir(it) is None


def test_he_can_take_the_other_psps_saves(lib, two):
    a, b, gid = two
    put(b.save(gid), b"B-old", 5000)
    put(a.save(gid), b"A-new", 100)
    a.sync()
    b.sync()
    b.sync(tick=[gid])
    assert b.save(gid).read_bytes() == b"A-new"
    assert any((x.path / "Save01.lsd").read_bytes() == b"B-old" for x in backups(lib, gid))
    n = len(backups(lib, gid))
    b.sync()
    assert b.item(gid).save_action is None and len(backups(lib, gid)) == n     # that set is in the library
    put(b.save(gid), b"B-plays-on", 50)
    b.sync()
    assert a.item(gid).save_ask                                                # and now the other way round
    a.sync()
    assert a.save(gid).read_bytes() == b"A-new"


def test_a_game_new_on_a_psp_gets_the_latest_saves(lib, two, tmp_path):
    a, b, gid = two
    put(a.save(gid), b"A-latest", 100)
    a.sync()
    put(b.save(gid), b"B-older", 9000)
    b.sync()                                               # (the newer backup, of older saves)
    c = Psp(lib, tmp_path / "C", "cccccccccccccccc")
    c.sync()
    assert c.save(gid).read_bytes() == b"A-latest"
    assert c.item(gid).save_action is None


def test_a_game_it_has_played_without_a_save_is_asked_for(lib, two):
    a, b, gid = two
    put(a.save(gid), b"A", 100)
    a.sync()
    b.played(gid)
    it = b.item(gid)
    assert it.save_action == Direction.TO_PSP and it.save_ask and "has played it" in it.save_note()
    b.sync()
    assert not b.save(gid).exists()
    b.sync(tick=[gid])
    assert b.save(gid).read_bytes() == b"A"


def test_its_own_saves_come_back_to_a_psp_that_lost_them(lib, two):
    a, b, gid = two
    put(b.save(gid), b"B-own", 5000)
    b.sync()
    put(a.save(gid), b"A-newer", 100)
    a.sync()
    b.played(gid)
    b.save(gid).unlink()
    b.sync()
    assert b.save(gid).read_bytes() == b"B-own"


def test_the_launchers_list_of_played_games_cannot_be_read(lib, two, monkeypatch):
    a, b, gid = two
    put(a.save(gid), b"A", 100)
    a.sync()
    b.played("other")
    assert save_origin.played_on(b.root) == {"other"} and not b.item(gid).save_ask
    real = type(b.root).read_bytes

    def read(self):
        if self.name == pspurp.LAUNCHER_STATE:
            raise OSError(5, "I/O error")
        return real(self)
    monkeypatch.setattr(type(b.root), "read_bytes", read)
    assert save_origin.played_on(b.root) is None and b.item(gid).save_ask


@pytest.mark.parametrize("name", ["20260101-120000", "20990101-120000-imported"])
@pytest.mark.parametrize("cards", [1, 2])
def test_a_backup_that_does_not_say_whose_it_is(lib, two, name, cards):
    """Only offered, however many PSPs the library knows: the ones it hasn't seen can't be counted."""
    a, b, gid = two
    if cards == 1:
        os.remove(lib.root / "psp-shadow" / a.cid / "shadow.json")
    put(b.save(gid), b"B-own", 5000)
    put(lib.saves_dir(gid) / name / "Save01.lsd", b"whose?", 100)
    assert b.item(gid).save_action == Direction.TO_PC
    b.sync()
    it = b.item(gid)
    assert it.save_ask and "maybe from another PSP" in it.save_note() and b.save(gid).read_bytes() == b"B-own"
    b.sync(tick=[gid])
    assert b.save(gid).read_bytes() == b"whose?"


def test_a_psps_own_newer_backup_is_offered_to_it(lib, two):
    _a, b, gid = two
    put(b.save(gid), b"B-old", 5000)
    b.sync()
    put(lib.saves_dir(gid) / f"20990101-120000-card-{b.cid}/Save01.lsd", b"B-newer", 100)
    it = b.item(gid)
    assert it.save_action == Direction.TO_PSP and it.save_ask and "had saves with a later date" in it.save_note()
    b.sync()
    assert b.save(gid).read_bytes() == b"B-old"
    b.sync(tick=[gid])
    assert b.save(gid).read_bytes() == b"B-newer" and b.item(gid).save_action is None


def test_saves_that_came_with_a_game_off_a_psp_are_that_psps(lib, two):
    a, b, _gid = two
    for psp in (a, b):
        hand_copy(psp.root, "Stranger", "Stranger", eboot_title="Stranger")
    put(a.root / "PSP/GAME/Stranger/Save01.lsd", b"A's", 100)
    put(b.root / "PSP/GAME/Stranger/Save01.lsd", b"B's", 5000)
    a.sync()
    sid = next(r.id for r in lib.games() if r.title == "Stranger")
    first = backups(lib, sid)[0]
    assert save_origin.origin_of(first.id) == a.cid
    assert abs((first.path / "Save01.lsd").stat().st_mtime - (NOW - 100)) < 3
    b.sync()
    b.sync()
    assert b.save(sid).read_bytes() == b"B's" and b.item(sid).save_ask


def test_the_name_says_whose_it_is_and_keeps_saying_it(lib, two, tmp_path):
    a, b, gid = two
    put(b.save(gid), b"one", 5000)
    names = [saves.backup_saves(lib, gid, b.root).id for _ in range(3)]      # (within a second)
    assert len(set(names)) == 3 and {save_origin.origin_of(n) for n in names} == {b.cid}
    assert save_origin.origin_of("20260101-120000-imported") == save_origin.origin_of("20260101-120000") == ""
    assert "-replaced" not in save_origin.tag_of(names[0])
    new = restore_saves._free_name(f"20260101-120000-replaced-card-{b.cid}", -1, "this-pc", lambda n: False,
                                   save_origin.tag_of(f"20260101-120000-replaced-card-{b.cid}"))
    assert new == f"20260101-115959-this-pc-replaced-card-{b.cid}" and save_origin.origin_of(new) == b.cid


def test_the_sidebar_away_from_the_psp_counts_the_same_way(lib, two):
    a, b, gid = two

    def away(psp):
        psp_snapshot.record(lib, psp.root, PG, sync.card_status(lib, psp.root, PG))
        return psp_snapshot.pending(lib).saves_to_psp
    put(a.save(gid), b"A", 100)
    assert away(b) == []
    a.sync()
    assert away(b) == ["Alpha Game"]                       # new there
    b.played(gid)
    assert away(b) == []
    put(b.save(gid), b"B", 5000)
    b.sync()
    assert away(b) == [] and away(a) == []
