"""PSPURP "<id>-2" duplicates (a folder that lost its manifest got a second copy) and readable folder names."""
import json
import shutil

from pspurp.core import Library, card_health, names, sync, pspurp
from test_pspurp import TU, _base, _index, _sync, launcher, mixed  # noqa: F401  (fixtures)


def _games(card):
    return _base(card) / "games"


def _love_on_card(lib, card, mixed):
    rec = mixed["love"]
    _sync(lib, card, TU, [rec.id])
    g = _games(card) / pspurp.card_id(rec.id)
    assert (g / sync.MANIFEST).is_file()
    return rec, g


def _dirs(card, gid):
    return sorted(d.name for d in _games(card).iterdir() if d.name.startswith(pspurp.card_id(gid)))


def test_lost_manifest_is_taken_over_in_place_not_copied_to_dash_2(lib, card, mixed, launcher):
    rec, g = _love_on_card(lib, card, mixed)
    (g / "save").mkdir(exist_ok=True)
    (g / "save" / "data").write_text("played")
    (g / sync.MANIFEST).unlink()           # what the card check did with the emptied manifest
    st = sync.card_status(lib, card, TU)
    assert st.games[rec.id].state == sync.SyncState.OUTDATED and not st.games[rec.id].card_game.managed
    _sync(lib, card, TU, [rec.id])
    assert _dirs(card, rec.id) == [g.name]
    assert sync.read_manifest(g)["game_id"] == rec.id
    assert (g / "save" / "data").read_text() == "played"
    assert [e["id"] for e in _index(card)["games"]] == [g.name]
    assert sync.card_status(lib, card, TU).games[rec.id].state == sync.SyncState.SYNCED


def test_owner_card_state_dash_2_managed_base_orphan_is_cleaned(lib, card, mixed, launcher):
    """The owner's card before the second repair: games/<id> without manifest, games/<id>-2 ours and in index.json."""
    rec, g = _love_on_card(lib, card, mixed)
    dup = g.with_name(g.name + "-2")
    shutil.copytree(g, dup)
    m = sync.read_manifest(dup)
    sync.write_manifest(dup, m)
    (g / sync.MANIFEST).unlink()
    (g / "save").mkdir(exist_ok=True)
    (g / "save" / "data").write_text("old")
    (g / "native_log.txt").write_text("old log")
    (dup / "save").mkdir(exist_ok=True)
    (dup / "save" / "data").write_text("newest")       # the copy the launcher played
    (dup / "save" / "same").write_text("x")
    (g / "save" / "same").write_text("x")
    (dup / "native_log.txt").write_text("new log")
    pspurp.write_index(lib, card)
    assert [e["id"] for e in _index(card)["games"]] == [dup.name]
    assert sync.card_status(lib, card, TU).games[rec.id].state == sync.SyncState.OUTDATED
    _sync(lib, card, TU, [rec.id])
    assert _dirs(card, rec.id) == [g.name]
    assert (g / "save" / "data").read_text() == "newest"
    assert (g / "save" / "data.old").read_text() == "old"       # never lost
    assert (g / "save" / "same").read_text() == "x"
    assert (g / "native_log.txt").read_text() == "new log"
    assert [e["id"] for e in _index(card)["games"]] == [g.name]
    assert sync.card_status(lib, card, TU).games[rec.id].state == sync.SyncState.SYNCED


def test_both_copies_without_manifest_merge_into_the_plain_id(lib, card, mixed, launcher):
    """The owner's card now: neither games/<id> nor games/<id>-2 has a manifest any more."""
    rec, g = _love_on_card(lib, card, mixed)
    dup = g.with_name(g.name + "-2")
    shutil.copytree(g, dup)
    for d in (g, dup):
        (d / sync.MANIFEST).unlink()
    (dup / "save").mkdir(exist_ok=True)
    (dup / "save" / "data").write_text("only in the copy")
    _sync(lib, card, TU, [rec.id])
    assert _dirs(card, rec.id) == [g.name]
    assert (g / "save" / "data").read_text() == "only in the copy"
    assert sync.read_manifest(g)["game_id"] == rec.id


def test_a_dash_2_with_other_game_files_is_left_alone(lib, card, mixed, launcher):
    rec, g = _love_on_card(lib, card, mixed)
    dup = g.with_name(g.name + "-2")
    shutil.copytree(g, dup)
    (dup / sync.MANIFEST).unlink()
    main = next(p for p in dup.rglob("main.lua"))
    main.write_text("-- some other version\n")
    (dup / "save").mkdir(exist_ok=True)
    (dup / "save" / "data").write_text("keep me")
    _sync(lib, card, TU, [rec.id])
    assert main.read_text() == "-- some other version\n" and (dup / "save" / "data").read_text() == "keep me"
    assert sync.read_manifest(dup)["removed"] is True          # inert: never listed, never launched
    assert [e["id"] for e in _index(card)["games"]] == [g.name]
    assert sync.card_status(lib, card, TU).games[rec.id].state == sync.SyncState.SYNCED


def test_card_repair_cleanup_drops_index_entries_of_folders_without_manifest(lib, card, mixed, launcher):
    rec, g = _love_on_card(lib, card, mixed)
    (g / sync.MANIFEST).write_bytes(b"")                         # emptied by fsck
    card_health.cleanup_after_repair(lib, card, delete_recovery=False)
    assert not (g / sync.MANIFEST).exists()
    assert _index(card)["games"] == []
    _sync(lib, card, TU, [rec.id])
    assert _dirs(card, rec.id) == [g.name] and [e["id"] for e in _index(card)["games"]] == [g.name]


def test_folder_names_are_never_meaningless():
    alts = ("soulstice", "26773bacfac4")
    assert names.ascii_folder_name("X", alts=alts) == "Soulstice"
    assert names.ascii_folder_name("X: Soulstice", alts=alts) == "XSoulstice"
    assert names.ascii_folder_name("妹抖行动", alts=("mtf-meido-action", "ab12")) == "MtfMeidoAction"
    assert names.ascii_folder_name("!!! ???", alts=("", "26773bacfac4")) == "26773bacfac4"
    assert names.ascii_folder_name("A" * 80 + " long", alts=alts) == "A" * 24
    assert names.readable_folder_name("X", alts=alts) == "soulstice"
    assert names.readable_folder_name("妹抖行动", alts=alts) == "妹抖行动"
    assert names.readable_folder_name("?", alts=("", "26773bacfac4")) == "26773bacfac4"
    assert len(names.readable_folder_name("Long " * 30, alts=alts)) <= 40
    assert names.source_word("itch.io: soulstice.love") == "soulstice"
    assert names.source_word("cart.p8.png") == "cart"


def test_library_renames_a_one_letter_folder(lib, mixed):
    rec = mixed["love"]
    rec.folder, rec.launcher_folder, rec.source = "X", "X", "itch.io: soulstice.love"
    lib.save()
    again = Library(lib.root)
    r = again.get(rec.id)
    assert (r.folder, r.launcher_folder) == ("LoveTest", "Love Test")      # from the title it has now
    saved = {g["id"]: g for g in json.loads((lib.root / "library.json").read_text())["games"]}
    assert saved[rec.id]["folder"] == "LoveTest"
