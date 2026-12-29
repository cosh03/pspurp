"""Saves on their way to a PSP that break off between two files (core/save_pushes.py): the next sync finishes them, the
mix on the PSP is nobody's progress, and what he plays in between is."""
import json
import os

import pytest

from pspurp.core import manage, names, pspurp, save_pushes, saves, sync
from pspurp.core import psplink_transfer as pt
from pspurp.core.errors import PSPURPError
from pspurp.core.importer import import_game
from pspurp.core.psplink_fake import FakePsp
from pspurp.core.settings import Layout
from test_two_psps import CID, NOW, t  # noqa: F401 (t: fixture)
from test_twoway import game_src

NAMES = ("Save01.lsd", "Save02.lsd", "Save03.lsd")
FULL = {n: f"full-{i}".encode() for i, n in enumerate(NAMES)}          # 6 bytes each


def there(t, n="A"):
    return {p.name: p.read_bytes() for p in t.dir(n).glob("Save*.lsd")}


def full(t, usb=False):
    """A's three saves are in the library (the last one written last)."""
    for (n, data), age in zip(FULL.items(), (9000, 500, 100)):
        t.put("A", data, age, n)
    t.plug("A", usb=usb)
    t.sync()


def wipe(t, n="A"):
    for p in t.dir(n).glob("Save*.lsd"):
        p.unlink()


def broken(t, monkeypatch, how, act=None):
    """The sync (or ``act``) breaks off. ``how``: ("cable", bytes), ("link", name) or ("usb", name)."""
    kind, what = how
    init, replace, reconnect = FakePsp.__init__, os.replace, pt.PspTransfer.reconnect

    def fake(self, *a, **k):
        init(self, *a, **k)
        if kind == "link":
            self.fail_paths["ms0:/" + (t.dir("A") / what).relative_to(t.root["A"]).as_posix()] = 0x80010005
        else:
            self.drop_after = what
            con, used = self.connector, []

            def once():
                if used:
                    raise pt.LinkUnavailable("the cable is out")
                used.append(1)
                return con()
            self.connector = once

    def rep(a, b, **k):
        if str(b).startswith(str(t.root["A"])) and str(b).endswith(what):
            raise OSError(5, "I/O error")
        return replace(a, b, **k)
    with monkeypatch.context() as m:
        if kind == "usb":
            m.setattr(os, "replace", rep)
        else:
            m.setattr(FakePsp, "__init__", fake)
            m.setattr(pt.PspTransfer, "reconnect", lambda self, wait=30.0: reconnect(self, min(wait, 0.3)))
        t.plug("A", usb=kind == "usb")
        if act is None:
            assert t.row().selected
            out = t.sync(ok=False)
            assert out.failed or out.cancelled
        else:
            with pytest.raises((PSPURPError, OSError)):
                act()
    return kind == "usb"


CUTS = [("cable", n) for n in (0, 3, 6, 9, 12, 17)] + [(k, n) for k in ("link", "usb") for n in NAMES]


@pytest.mark.parametrize("how", CUTS, ids=lambda h: f"{h[0]}-{h[1]}")
def test_the_next_sync_finishes_it(t, monkeypatch, how):
    full(t)
    wipe(t)
    usb = broken(t, monkeypatch, how)
    half = there(t)
    assert half != FULL and half.items() <= FULL.items()
    n = len(saves.list_backups(t.lib, t.gid))
    t.plug("A", usb=usb)
    row = t.row()
    assert row.selected and not row.asked and ("broke off" in row.detail) == bool(half)      # (none there: chosen afresh)
    t.sync()
    assert there(t) == FULL
    t.plug("A", usb=usb)
    assert t.row() is None and len(saves.list_backups(t.lib, t.gid)) == n
    wipe(t)                                             # put on again: the whole set
    t.plug("A", usb=usb)
    t.sync()
    assert there(t) == FULL


def test_it_breaks_off_again_and_again(t, monkeypatch):
    full(t)
    wipe(t)
    for how in (("link", NAMES[2]), ("cable", 0), ("link", NAMES[2]), ("usb", NAMES[2])):
        broken(t, monkeypatch, how)
        assert len(there(t)) == 2 and len(saves.list_backups(t.lib, t.gid)) == 1
    t.plug("A")
    t.sync()
    assert there(t) == FULL


@pytest.mark.parametrize("slot", NAMES)
@pytest.mark.parametrize("how", [("cable", 6), ("link", NAMES[0]), ("usb", NAMES[2])], ids=lambda h: h[0])
def test_a_save_he_made_since_wins(t, monkeypatch, how, slot):
    full(t)
    wipe(t)
    usb = broken(t, monkeypatch, how)
    t.put("A", b"played-on", 10, slot)
    now = there(t)
    for _ in range(3):
        t.plug("A", usb=usb)
        t.tick_all()
        t.sync()
        assert there(t) == now
    assert b"played-on" in t.in_library() and set(FULL.values()) <= t.in_library()
    b = saves.list_backups(t.lib, t.gid)[0]
    assert not b.partial and {f: (b.path / f).read_bytes() for f in b.files} == now
    assert not save_pushes.load(t.lib, CID["A"])


def test_a_save_he_made_since_that_the_list_leaves_out_wins(t, monkeypatch):
    full(t)
    wipe(t)
    broken(t, monkeypatch, ("link", NAMES[2]))
    t.put("A", b"played-on", 10, NAMES[2])
    real = FakePsp._entry
    with monkeypatch.context() as m:
        m.setattr(FakePsp, "_entry", lambda self, *a: None if NAMES[2] in a[-1] and not a[-1].startswith("ms0:") else
                  real(self, *a))
        t.plug("A")
        t.sync(ok=False)
        assert t.get("A", NAMES[2]) == b"played-on"
    t.plug("A")
    t.sync()
    assert t.get("A", NAMES[2]) == b"played-on" and b"played-on" in t.in_library()


@pytest.mark.parametrize("how", [("cable", 9), ("link", NAMES[0]), ("link", NAMES[1]), ("usb", NAMES[0]), ("usb", NAMES[2])],
                         ids=lambda h: f"{h[0]}-{h[1]}")
def test_picked_saves_over_the_psps_own(t, monkeypatch, how):
    """The other PSP's set, ticked: finished, then it stays; what was there before is in the library."""
    full(t)
    t.unplug()
    for i, n in enumerate(NAMES):
        t.put("B", f"B-{i}xx".encode(), 40 - i, n)
    t.plug("B")
    t.sync()

    def tick():
        t.m.set_selected(t.row().key, True)
        out = t.sync(ok=False)
        raise PSPURPError(str(out.failed)) if out.failed or out.cancelled else AssertionError("it all got there")
    usb = broken(t, monkeypatch, how, tick)
    t.plug("A", usb=usb)
    t.sync()
    assert there(t) == there(t, "B")
    t.plug("A", usb=usb)
    t.tick_all()
    t.sync()
    assert t.row() is None and there(t) == there(t, "B") and set(FULL.values()) <= t.in_library()


@pytest.mark.parametrize("how", [("cable", 9), ("link", NAMES[0]), ("link", NAMES[2]), ("usb", NAMES[0]), ("usb", NAMES[2])],
                         ids=lambda h: f"{h[0]}-{h[1]}")
def test_a_restore_that_breaks_off_is_finished_and_stays(t, monkeypatch, how):
    full(t)
    first = saves.list_backups(t.lib, t.gid)[0].id
    later = {n: f"late-{i}".encode() for i, n in enumerate(NAMES)}
    for i, (n, data) in enumerate(later.items()):
        t.put("A", data, 50 - i, n)
    t.plug("A")
    t.sync()

    def restore():
        if how[0] == "usb":
            return saves.restore_backup(t.lib, t.gid, first, t.root["A"], overwrite=True)
        with t.m.card_session() as lc:
            return saves.restore_backup(t.lib, t.gid, first, lc, overwrite=True)
    if how[0] == "usb":                                 # (its writes are Path.replace)
        real = type(t.root["A"]).replace
        with monkeypatch.context() as m:
            m.setattr(type(t.root["A"]), "replace", lambda a, b: (_ for _ in ()).throw(OSError(5, "I/O error"))
                      if str(b).endswith(how[1]) else real(a, b))
            t.plug("A", usb=True)
            with pytest.raises((PSPURPError, OSError)):
                restore()
    else:
        broken(t, monkeypatch, how, restore)
    assert there(t) != FULL and set(later.values()) <= t.in_library()
    for _ in range(2):
        t.plug("A", usb=how[0] == "usb")
        t.sync()
        assert there(t) == FULL
        t.plug("A", usb=how[0] == "usb")
        assert t.row() is None


def test_the_mix_is_no_ones_newest_backup(t, monkeypatch):
    """He backs it up by hand, or removes the game with its saves: kept, but the whole set is what goes on again."""
    full(t)
    wipe(t)
    broken(t, monkeypatch, ("link", NAMES[2]))
    t.plug("A")
    with t.m.card_session() as lc:
        b = saves.backup_saves(t.lib, t.gid, lc)
    assert b.partial and "not complete" in b.label
    wipe(t)
    (t.lib.root / "psp-shadow" / CID["A"] / save_pushes.FILE).unlink()         # (even without the note)
    t.plug("A")
    t.sync()
    assert there(t) == FULL


def test_the_cable_goes_after_the_last_file(t, monkeypatch):
    """Everything got there, but nobody could look: the picked saves stay all the same."""
    t.put("A", b"old", 9000)
    t.plug("A")
    t.sync()
    t.put("A", b"new", 100)
    t.plug("A")
    t.sync()
    old = next(b for b in saves.list_backups(t.lib, t.gid) if (b.path / NAMES[0]).read_bytes() == b"old")
    fp = lambda b: __import__("pspurp.core.twoway", fromlist=["x"])._backup_side(b).fingerprint    # noqa: E731
    new = saves.list_backups(t.lib, t.gid)[0]
    save_pushes.begin(t.lib, CID["A"], {t.gid: (old.id, fp(new), fp(old), True)})
    t.put("A", b"old", 9000)
    for _ in range(2):
        t.plug("A")
        assert t.row() is None
        t.sync()
        assert t.get("A") == b"old"


def test_a_backup_deleted_in_between(t, monkeypatch):
    full(t)
    wipe(t)
    broken(t, monkeypatch, ("link", NAMES[2]))
    saves.delete_backup(t.lib, t.gid, saves.list_backups(t.lib, t.gid)[0].id)
    half = there(t)
    t.m.library_changed()
    t.plug("A")
    t.sync()
    assert there(t) == half and set(half.values()) <= t.in_library() and not save_pushes.load(t.lib, CID["A"])


@pytest.mark.parametrize("usb", [False, True])
def test_a_push_by_the_sync_keeps_the_other_psps_offer(t, usb):
    t.put("A", b"A-old", 9000)
    t.plug("A")
    t.sync()
    t.put("B", b"B-new", 50)
    t.plug("B")
    t.sync()
    wipe(t)
    t.plug("A", usb=usb)
    t.sync()
    assert t.get("A") == b"A-old"
    t.plug("A", usb=usb)
    assert t.row().asked and not t.row().selected and "another PSP" in t.row().detail
    assert not any(b.restored for b in saves.list_backups(t.lib, t.gid))


@pytest.mark.parametrize("nm", ["café.dat", "セーブ.dat", "データ.dat", "プレイヤー.dat", "プロフィール.dat", "プログレス.dat", "Âge.dat"])
@pytest.mark.parametrize("how", ["keep", "delete", "restore", "move"])
def test_save_names_on_a_stick(lib, tmp_path, nm, how):
    """Compared as the PSP's names first, lower case after: some of a stick's letters have another lower case."""
    r = import_game(game_src(tmp_path / "s/A", "Alpha Game"), lib)
    root = tmp_path / "stick"
    d = root / "PSP/GAME/PSPURP/games" / pspurp.card_id(r.id)
    (d / "save").mkdir(parents=True)
    (root / "PSP/PSPURP").mkdir(parents=True)
    (root / "PSP/PSPURP/card-id.txt").write_text(CID["B"])
    (d / "data.win").write_bytes(b"x")
    (d / "pspurp.json").write_text(json.dumps({"app": sync.APP_TAG, "kind": "game", "game_id": r.id, "system": "gamemaker",
                                               "title": "Alpha Game", "files": {"data.win": [1, ""]}}))
    sv = d / "save" / names.fat_name(nm)
    sv.write_bytes(b"progress")
    cg = manage.list_card_games(lib, root, Layout.PSPURP)[0].card_game
    if how == "restore":
        b = saves.backup_saves(lib, r.id, root)
        sv.write_bytes(b"later")
        assert saves.restore_conflicts(lib, r.id, b.id, root) == ["save/" + nm]
        saves.restore_backup(lib, r.id, b.id, root, overwrite=["save/" + nm])
        assert [p.name for p in (d / "save").iterdir()] == [sv.name] and sv.read_bytes() == b"progress"
    elif how == "move":                                 # ("Move to this PC" compares with the backup)
        saves.backup_saves(lib, r.id, root)
        assert manage._all_backed_up(cg, lib, r.id)
        from pspurp.core import twoway
        assert twoway.card_side(cg).fingerprint == twoway._backup_side(saves.list_backups(lib, r.id)[0]).fingerprint
    else:
        manage.delete_card_game(cg, root, lib, backup_saves=True, keep_saves=how == "keep", told=1)
        assert sv.exists() if how == "keep" else not d.exists()
        assert saves.list_backups(lib, r.id)[0].files == ["save/" + nm]


def restore_breaks_off(t, monkeypatch, backup, how=("link", NAMES[0])):
    def act():
        with t.m.card_session() as lc:
            saves.restore_backup(t.lib, t.gid, backup, lc, overwrite=True)
    broken(t, monkeypatch, how, act)


@pytest.mark.parametrize("start", ["sync", "restore"])
@pytest.mark.parametrize("how", ["manage", "backup"])
@pytest.mark.parametrize("usb", [False, True])
def test_what_he_played_after_it_goes_on_again(t, monkeypatch, start, how, usb):
    """No sync in between: Manage backs his saves up and removes the game (or the saves get lost after a backup). The
    record of the broken-off copy doesn't outrank them."""
    full(t)
    if start == "sync":
        wipe(t)
        broken(t, monkeypatch, ("link", NAMES[1]))
    else:
        first = saves.list_backups(t.lib, t.gid)[0].id
        for i, n in enumerate(NAMES):
            t.put("A", f"late-{i}".encode(), 50 - i, n)
        t.plug("A")
        t.sync()
        restore_breaks_off(t, monkeypatch, first)
    assert save_pushes.load(t.lib, CID["A"])
    t.unplug()
    t.put("A", b"played on", 1)
    t.played("A")
    want, root = there(t), t.root["A"]
    if how == "manage":
        e = next(e for e in manage.list_card_games(t.lib, root, Layout.PSPURP) if e.game_id == t.gid)
        manage.delete_card_game(e.card_game, root, t.lib, backup_saves=True, keep_saves=False, told=e.saves)
        assert not t.dir("A").exists()
    else:
        assert not saves.backup_saves(t.lib, t.gid, root).partial
        wipe(t)
    t.m.library_changed()
    t.idle()
    for _ in range(2):
        t.plug("A", usb=usb)
        if t.m.item("game:" + t.gid) is not None:
            t.m.set_selected("game:" + t.gid, True)
        t.sync()
        assert there(t) == want
    assert not save_pushes.load(t.lib, CID["A"])


def test_nothing_arrived_and_the_other_psp_played_on(t, monkeypatch):
    """The sync's own choice, not his: a new PSP gets the newest saves there are by then."""
    t.put("B", b"B-1", 5000)
    t.plug("B")
    t.sync()
    broken(t, monkeypatch, ("link", NAMES[0]))
    assert t.get("A") is None
    t.put("B", b"B-2", 50)
    t.plug("B")
    t.sync()
    t.plug("A")
    t.sync()
    assert t.get("A") == b"B-2"


@pytest.mark.parametrize("usb", [False, True])
def test_the_last_restore_counts(t, monkeypatch, usb):
    """Restoring OLD breaks off, so does restoring NEW, which the PSP still has: OLD is no longer wanted."""
    for data, age in ((b"OLD", 5000), (b"NEW", 50)):
        t.put("A", data, age)
        t.plug("A")
        t.sync()
    new, old = (b.id for b in saves.list_backups(t.lib, t.gid)[:2])
    for b in (old, new):
        restore_breaks_off(t, monkeypatch, b)
        assert t.get("A") == b"NEW"
    assert not save_pushes.load(t.lib, CID["A"])
    t.plug("A", usb=usb)
    t.sync()
    assert t.get("A") == b"NEW"


@pytest.mark.parametrize("start", ["sync", "restore", "restore-nothing"])
@pytest.mark.parametrize("where", ["preparing", "saves", "ready"])
@pytest.mark.parametrize("usb", [False, True])
def test_stop_while_the_finishing_sync_prepares(t, monkeypatch, start, where, usb):
    """Stop before the first byte (or no room on this PC for the prepared saves): the rest still goes with the next one."""
    from pspurp.core import card, shadow, twoway
    full(t)
    if start == "sync":
        wipe(t)
        broken(t, monkeypatch, ("link", NAMES[1]))
    else:
        first = saves.list_backups(t.lib, t.gid)[0].id
        for i, n in enumerate(NAMES):
            t.put("A", f"late-{i}".encode(), 50 - i, n)
        t.plug("A")
        t.sync()
        restore_breaks_off(t, monkeypatch, first, ("cable", 0) if start == "restore-nothing" else ("link", NAMES[1]))
    half, rec = there(t), save_pushes.load(t.lib, CID["A"])
    assert rec and half != FULL
    t.plug("A", usb=usb)
    assert t.row().selected
    with monkeypatch.context() as m:
        if where == "saves":                            # (the copy into the folder here fails)
            def no_room(*a, **k):
                raise card.CardLost("no room")
            m.setattr(saves, "_write_saves", no_room)
            m.setattr(saves, "restore_backup", no_room)
        else:
            obj, name = (twoway, "run_two_way") if where == "preparing" else (shadow.ShadowCard, "diff")
            real = getattr(obj, name)

            def stop(*a, **k):
                if where == "preparing":
                    t.m.cancel()
                    return real(*a, **k)
                r = real(*a, **k)
                t.m.cancel()
                return r
            m.setattr(obj, name, stop)
        out = t.sync(ok=False)
        assert out.cancelled or where == "saves"
    assert there(t) == half and save_pushes.load(t.lib, CID["A"])[t.gid]["target"] == rec[t.gid]["target"]
    for _ in range(2):
        t.plug("A", usb=usb)
        t.sync()
        assert there(t) == FULL
    assert not save_pushes.load(t.lib, CID["A"])


@pytest.mark.parametrize("usb", [False, True])
def test_stop_before_picked_saves_went(t, monkeypatch, usb):
    """Nothing was sent and nothing is on record: the other PSP's saves are an offer again, not ticked."""
    from pspurp.core import twoway
    t.put("A", b"A's", 5000)
    t.plug("A")
    t.sync()
    t.put("B", b"B's", 50)
    t.plug("B")
    t.sync()
    t.plug("A", usb=usb)
    t.m.set_selected(t.row().key, True)
    real = twoway.run_two_way
    with monkeypatch.context() as m:
        m.setattr(twoway, "run_two_way", lambda *a, **k: (t.m.cancel(), real(*a, **k))[1])
        assert t.sync(ok=False).cancelled
    assert t.get("A") == b"A's" and not save_pushes.load(t.lib, CID["A"])


@pytest.mark.parametrize("usb", [False, True])
def test_a_backup_with_a_file_that_is_no_save(t, usb):
    """All of it was copied, but the PSP's side doesn't count one file as a save: that isn't a copy that broke off."""
    full(t)
    (saves.list_backups(t.lib, t.gid)[0].path / "old.log").write_bytes(b"x")
    wipe(t)
    t.m.library_changed()
    t.idle()
    t.plug("A", usb=usb)
    t.sync()
    assert there(t) == FULL and not save_pushes.load(t.lib, CID["A"])
    t.plug("A", usb=usb)
    assert t.row() is None or "broke off" not in t.row().detail
