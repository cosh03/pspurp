"""FAT space accounting: plans count whole clusters per file and new folders (Street 12-20: a dry run said 71 MB
spare, the stick filled mid-sync), and a sync that fills the stick stops there and names the game it left."""
import json

import pytest

from conftest import make_game
from pspurp.core import card as cardmod
from pspurp.core import card_health, cardfs, fat_space, pspurp, sync, sync_core
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout
from pspurp.core.twoway import Selection

PG, LA = Layout.PER_GAME, Layout.PSPURP
CL = 32 << 10


def test_round_up_and_entries():
    assert fat_space.round_up(0, CL) == 0 and fat_space.round_up(1, CL) == CL and fat_space.round_up(CL + 1, CL) == 2 * CL
    assert fat_space.round_up(5, 1) == 5                                  # not FAT: plain sizes
    assert fat_space.entry_bytes("A.DAT") == 64 and fat_space.entry_bytes("x" * 27) == 32 * 4
    # a new folder with 3 files: one cluster (+ its entry in the folder above); one that exists grows by its entries
    assert fat_space.new_entries_bytes(["d/a", "d/b", "d/c"], lambda f: f == "", CL) == CL + 64
    assert fat_space.new_entries_bytes(["d/a"], lambda f: True, CL) == 64 + 64
    assert fat_space.new_entries_bytes(["d/a"], lambda f: False, 1) == 0
    # 1100 long names in one new folder: its entries take several clusters
    assert fat_space.new_entries_bytes([f"d/{'n' * 30}{i:04}" for i in range(1100)], lambda f: f == "", CL) \
        == 64 + fat_space.round_up(1100 * 32 * 4 + 64, CL)


def _many_small(lib, tmp_path, name="Crowd", n=600, size=900, folders=6):
    rec = import_game(make_game(tmp_path / "src" / name, title=f"{name} Game", full_package=True), lib)
    gd = lib.game_dir(rec.id)
    for i in range(n):
        d = gd / f"Sound{i % folders}"
        d.mkdir(exist_ok=True)
        (d / f"clip_number_{i:04}.wav").write_bytes(bytes([i % 251]) * size)
    lib.refresh(rec.id)
    return rec


def _allocated(card):
    """What PSP/GAME takes as FAT would allocate it (the shared PSP/PSPURP/controls files a first sync adds are
    another plan's business)."""
    return card_health.allocated_bytes(card_health._walk_entries(card / "PSP" / "GAME"), CL)


def test_many_small_files_count_whole_clusters(lib, card, tmp_path, monkeypatch):
    """The gap that filled the Street: 600 files of 900 bytes take 600 clusters (19.7 MB), not 0.5 MB. The plan
    counts what the files really take on the stick (measured with the card health's FAT allocation count)."""
    rec = _many_small(lib, tmp_path)
    monkeypatch.setitem(fat_space.CLUSTER_OVERRIDES, str(card), CL)
    plain = sum(sf.size for sf in sync.staged_files(lib, rec.id, PG).values())
    room = plain + sync.SPACE_MARGIN + (2 << 20)            # what the plain sizes said fits with 2 MB spare
    monkeypatch.setattr(cardmod.shutil, "disk_usage", lambda p: type("U", (), {"free": room, "total": 8 << 30})())
    plan = sync.plan_sync(lib, card, PG, [rec.id])
    (act,) = plan.actions
    assert act.bytes_to_write == plain                      # what is shown stays the plain size
    assert plan.space_needed >= 600 * CL and not plan.fits
    monkeypatch.setattr(cardmod.shutil, "disk_usage", lambda p: type("U", (), {"free": 8 << 30, "total": 16 << 30})())
    before = _allocated(card)
    plan = sync.plan_sync(lib, card, PG, [rec.id])
    assert not sync.run_sync(plan).failed
    grew = _allocated(card) - before
    assert grew <= plan.space_needed <= grew + 8 * CL       # never low; high by the controls files it may write


def test_update_of_small_files_counts_clusters_on_both_sides(lib, card, tmp_path, monkeypatch):
    """Replacing a small file with another small one takes no extra cluster: what it frees is rounded too."""
    rec = _many_small(lib, tmp_path, n=50)
    monkeypatch.setitem(fat_space.CLUSTER_OVERRIDES, str(card), CL)
    assert not sync.run_sync(sync.plan_sync(lib, card, PG, [rec.id])).failed
    gd = lib.game_dir(rec.id)
    for i in range(50):
        (gd / f"Sound{i % 6}" / f"clip_number_{i:04}.wav").write_bytes(b"\x07" * 1500)     # 900 -> 1500 bytes
    lib.refresh(rec.id)
    (act,) = sync.plan_sync(lib, card, PG, [rec.id]).actions
    assert len(act.copy) >= 50 and act.net_bytes == 0 and act.space_needed == 0


def test_removing_a_half_written_game_frees_only_what_is_there(lib, card, tmp_path, monkeypatch):
    rec = _many_small(lib, tmp_path, n=40)
    monkeypatch.setitem(fat_space.CLUSTER_OVERRIDES, str(card), CL)
    assert not sync.run_sync(sync.plan_sync(lib, card, PG, [rec.id])).failed
    folder = next(p for p in (card / "PSP" / "GAME").iterdir() if (p / sync.MANIFEST).is_file())
    for p in folder.glob("Sound*/*.wav"):
        p.unlink()                                          # the stick filled before these were written
    (act,) = sync.plan_sync(lib, card, PG, remove_ids=[rec.id]).actions
    listed = json.loads((folder / sync.MANIFEST).read_text(encoding="utf-8"))["files"]
    there = sum(fat_space.round_up((folder / r).stat().st_size, CL) for r in listed
                if (folder / r).is_file() and not sync.is_save(r))
    assert len(listed) > 40 and there > 0
    assert act.bytes_freed - act.alloc_extra == there        # the manifest's 40 missing clips free nothing


def test_the_shadow_takes_the_cluster_size_from_the_psp(lib, card, tmp_path):
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    rec = _many_small(lib, tmp_path, n=100)
    fake = FakePsp(card)
    fake.cluster = 64 << 10
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.link_cardfs(t)
        assert fs.cluster_size() == 64 << 10
        sh = sync_core.shadow_for(lib, "clusters")
        sh.verify(fs)
        assert sh.meta["cluster"] == 64 << 10
        p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    it = p.get(rec.id)
    assert it.space_needed >= 100 * (64 << 10) > 20 * it.game_bytes
    assert str(sh.card_root) not in fat_space.CLUSTER_OVERRIDES          # only while planning


class _FillsUp(cardfs.MountedCardFS):
    """A mounted stick with ``room`` bytes of clusters left for game files (the launcher always fits): what
    doesn't fit fails as the PSP says it."""

    def __init__(self, root, room):
        super().__init__(root)
        self.room, self.calls, self.full_at = room, [], None

    def free_bytes(self):
        return self.room

    def cluster_size(self):
        return CL

    def delete_batch(self, rels):
        rels = list(rels)
        freed = sum(fat_space.round_up(p.stat().st_size, CL) for p in (self.root / r for r in rels)
                    if "/games/" in p.as_posix() and p.is_file())
        r = super().delete_batch(rels)
        self.room += freed
        return r

    def push_batch(self, items, on_bytes=None, cancelled=None):
        self.calls.append([it.rel for it in items])
        fit = []
        for it in items:
            size = fat_space.round_up(it.size if it.size >= 0 else len(it.data()), CL) if "/games/" in it.rel else 0
            if size > self.room:
                break
            self.room -= size
            fit.append(it)
        if len(fit) < len(items) and self.full_at is None:
            self.full_at = len(self.calls) - 1
        r = super().push_batch(fit, on_bytes, cancelled)
        r.failed.update({it.rel: "the memory stick is full (8001001C)" for it in items[len(fit):]})
        return r


def test_a_full_stick_stops_the_sync_and_names_the_game_it_left(lib, card, tmp_path):
    _many_small(lib, tmp_path, "Zero", n=2)
    sh = sync_core.shadow_for(lib, "full")
    big = _FillsUp(card, 1 << 40)
    sh.verify(big)
    p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    assert not sync_core.run(lib, sh, big, p, Selection.proposed(p), layout=LA).failed   # launcher + Zero
    a = _many_small(lib, tmp_path, "First", n=30)
    b = _many_small(lib, tmp_path, "Second", n=30)
    fs = _FillsUp(card, 20 * CL)                             # room for about 20 more files
    p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)       # the stick said it had room
    out = sync_core.run(lib, sh, fs, p, Selection.proposed(p), layout=LA)
    assert out.replay.no_space
    assert fs.full_at == len(fs.calls) - 1                   # nothing more was tried after the stick filled
    full = [r for r, m in out.replay.failed.items() if cardfs.no_space(m)]
    (filled,) = [g for g in (a, b) if any(f"/games/{pspurp.card_id(g.id)}/" in r for r in full)]
    msg = out.failed["PSP"]
    assert f"filled up while writing “{filled.title}”" in msg and "sync again" in msg, msg
    assert out.replay.half_written[0] == filled.title and set(out.replay.half_written) == {a.title, b.title}
    games = card / "PSP/GAME/PSPURP/games"
    done = {json.loads(m.read_text(encoding="utf-8"))["title"] for m in games.glob("*/" + sync.MANIFEST)}
    assert done == {"Zero Game"}                             # neither new game looks complete
    assert not [d for d in games.iterdir() if "stage" in d.name]        # no staging folder left behind


def _grow(lib, rec, size=40000):
    """Every clip of ``rec`` gets bigger: an in-place update (each 900-byte clip, 1 cluster, becomes 2)."""
    for p in lib.game_dir(rec.id).glob("Sound*/*.wav"):
        p.write_bytes(b"\x05" * size)
    lib.refresh(rec.id)


def _synced(lib, card, tmp_path, sh, n=30):
    up = _many_small(lib, tmp_path, "Updated", n=n)
    big = _FillsUp(card, 1 << 40)
    sh.verify(big)
    p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    assert not sync_core.run(lib, sh, big, p, Selection.proposed(p), layout=LA).failed
    folder = card / "PSP/GAME/PSPURP/games" / pspurp.card_id(up.id)
    return up, folder, {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_updates_go_on_before_new_games_take_the_room(lib, card, tmp_path):
    """A stick that fills during the new games' installs: the in-place update (its old files deleted first) is
    already complete, the new game that didn't fit is named."""
    sh = sync_core.shadow_for(lib, "order")
    up, folder, _old = _synced(lib, card, tmp_path, sh)
    _grow(lib, up)
    new = _many_small(lib, tmp_path, "Newcomer", n=60)
    fs = _FillsUp(card, 75 * CL)          # the update's 30 extra clusters + margin fit; the new game's ~70 don't
    p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    out = sync_core.run(lib, sh, fs, p, Selection.proposed(p), layout=LA)
    assert out.replay.no_space and up.title not in out.failed
    m = json.loads((folder / sync.MANIFEST).read_text(encoding="utf-8"))
    want = sync.staged_files(lib, up.id, LA)
    assert m["build_hash"] and all(m["files"][r][1] == sf.sha for r, sf in want.items())   # final manifest
    assert all((folder / r).stat().st_size == sf.size for r, sf in want.items())             # every new file
    assert f"filled up while writing “{new.title}”" in out.failed["PSP"]
    assert out.replay.half_written == [new.title]
    st = sync.card_status(lib, card, LA).games
    assert st[up.id].state == sync.SyncState.SYNCED


def test_an_update_the_stick_has_no_room_for_is_left_as_it_was(lib, card, tmp_path):
    """Not even the update fits (the plan's numbers were off): none of its old files are deleted, the game stays
    playable in its old version and is named; the shadow agrees with the card afterwards."""
    sh = sync_core.shadow_for(lib, "hold")
    up, folder, old = _synced(lib, card, tmp_path, sh)
    _grow(lib, up)
    fs = _FillsUp(card, 40 * CL)          # 30 extra clusters + the 1 MB margin don't fit
    p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    out = sync_core.run(lib, sh, fs, p, Selection.proposed(p), layout=LA)
    now = {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    assert now == old                                              # untouched: old files, old manifest
    assert out.failed[up.title].startswith("Not updated") and "stays as it was" in out.failed[up.title]
    assert not any("/games/" in r for c in fs.calls for r in c)    # nothing of it was even tried
    assert up.title not in out.replay.half_written
    p2 = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    assert p2.get(up.id).game_action is not None and p2.get(up.id).game_files >= 30   # the next sync offers it again
