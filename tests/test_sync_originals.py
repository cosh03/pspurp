"""Library game files changed by hand (core/originals.py): found by a stat per file against files.stat.json,
hashed again, and the game is sent to the PSP again."""
import os

from pspurp.core import originals, sync
from pspurp.core.importer import import_game
from pspurp.core.library import file_sha256, hash_index
from pspurp.core.settings import Layout
from pspurp.core.sync import SyncState
from test_sync_plancache import game, settled  # noqa: F401 - fixtures
from test_twoway import game_src

PG = Layout.PER_GAME
THEME = "Music/Theme.mid"


def _edit_same_size(p):
    """Change a byte in place (same size) and move its mtime on clearly (coarse file-system clocks)."""
    b = bytearray(p.read_bytes())
    b[-1] ^= 0xFF
    p.write_bytes(bytes(b))
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def _state(lib, card, gid):
    return sync.card_status(lib, card, PG).games[gid]


def test_same_size_hand_edit_is_found_and_sent(lib, card, game, settled):
    sync.run_sync(sync.plan_sync(lib, card, PG, [game.id]))
    assert _state(lib, card, game.id).state == SyncState.SYNCED
    p = lib.game_dir(game.id) / THEME
    _edit_same_size(p)
    assert _state(lib, card, game.id).state == SyncState.SYNCED      # files.json still lists the old file
    assert originals.check(lib) == [game.id]
    assert originals.check(lib) == []                                # recorded: found once
    assert lib.file_index(game.id)[THEME] == [p.stat().st_size, file_sha256(p)]
    gs = _state(lib, card, game.id)
    assert gs.state == SyncState.OUTDATED
    sync.run_sync(sync.plan_sync(lib, card, PG, [game.id]))
    gs = _state(lib, card, game.id)
    assert gs.state == SyncState.SYNCED
    assert (gs.card_game.path / THEME).read_bytes() == p.read_bytes()


def test_files_added_or_deleted_by_hand(lib, game):
    gd = lib.game_dir(game.id)
    (gd / "Music" / "New.mid").write_bytes(b"new")
    (gd / THEME).unlink()
    assert originals.check(lib, [game.id]) == [game.id]
    idx = lib.file_index(game.id)
    assert "Music/New.mid" in idx and THEME not in idx
    rec = lib.get(game.id)
    assert rec.content_hash == hash_index(idx) and rec.size_bytes == sum(v[0] for v in idx.values())
    files = sync.staged_files(lib, game.id, PG)
    assert "Music/New.mid" in files and THEME not in files


def test_touched_with_the_same_content_changes_nothing(lib, game):
    p = lib.game_dir(game.id) / THEME
    h = lib.get(game.id).content_hash
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert originals.stale(lib, game.id) == ([THEME], [], originals.scan(lib.game_dir(game.id)))
    assert originals.check(lib) == [] and lib.get(game.id).content_hash == h
    assert originals.stale(lib, game.id) is None                     # its new time is recorded


def test_without_a_stat_file_files_json_is_the_reference(lib, game):
    """Libraries from before the stat file: what changed after files.json was written counts."""
    stats = lib.entry_dir(game.id) / originals.STATS
    stats.unlink()
    assert originals.stale(lib, game.id) is None and stats.is_file()   # the list matches: stat file written
    stats.unlink()
    _edit_same_size(lib.game_dir(game.id) / THEME)
    assert originals.check(lib) == [game.id] and stats.is_file()
    assert originals.stale(lib, game.id) is None


def test_stat_file_of_another_files_json_is_not_trusted(lib, game):
    gd = lib.game_dir(game.id)
    (gd / "Music" / "New.mid").write_bytes(b"new")
    lib.refresh(game.id)                       # the app indexed it: stat file follows
    assert originals.stale(lib, game.id) is None
    f = lib.entry_dir(game.id) / "files.json"
    idx = lib.file_index(game.id)
    idx.pop("Music/New.mid")
    f.write_text(__import__("json").dumps(idx))   # files.json written by other means (an older app)
    assert originals.check(lib) == [game.id] and "Music/New.mid" in lib.file_index(game.id)


def test_games_without_their_files_are_left_alone(lib, game):
    lib.get(game.id).files_state = "psp_only"
    _edit_same_size(lib.game_dir(game.id) / THEME)
    assert originals.stale(lib, game.id) is None and originals.check(lib) == []


def test_scan_some_looks_at_a_slice_and_hashes_nothing(lib, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "A", "A Game"), lib)
    b = import_game(game_src(tmp_path / "s" / "B", "B Game"), lib)
    _edit_same_size(lib.game_dir(b.id) / THEME)
    h = lib.get(b.id).content_hash
    found = [originals.scan_some(lib, budget=1) for _ in range(2)]   # one game per call, each once per round
    assert sorted(sum(found, [])) == [b.id] and [] in found
    assert lib.get(b.id).content_hash == h
    assert originals.check(lib, originals.scan_some(lib, budget=10_000)) == [b.id]
    assert a.id not in originals.scan_some(lib, budget=10_000)


def test_classic_sync_page_plan_checks_first(lib, card, game):
    from pspurp.core import twoway
    sync.run_sync(sync.plan_sync(lib, card, PG, [game.id]))
    assert {it.key: it for it in twoway.plan_two_way(lib, card, PG).items}[game.id].game_action is None
    _edit_same_size(lib.game_dir(game.id) / THEME)
    it = {it.key: it for it in twoway.plan_two_way(lib, card, PG, check_originals=True).items}[game.id]
    assert it.game_action == twoway.Direction.TO_PSP
