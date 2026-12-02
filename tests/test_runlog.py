"""lastrun.log from the PSP players: parser, summary, copying into the library (dedupe, keep 5), card reads."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from conftest import make_game
from pspurp.core import runlog, sync
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout

EXAMPLE = """lastrun=1
player=love
version=506e126
build=Nov 29 2026 14:02:11
game=NEON PHASE
game_dir=ms0:/PSP/GAME/PSPURP/games/67ff4d683323
return=ms0:/PSP/GAME/PSPURP/EBOOT.PBP
start=2026-11-29 12:01:44
mem=free_kb=764 max_kb=512 total_kb=23300 heap_kb=22540
milestone=booted t=0.3
error=game/main.lua:63: attempt to call field 'isFile' (a nil value)
  stack traceback:
  \tgame/main.lua:63: in function 'load'
exit=error t=12.4
leave=launcher ms0:/PSP/GAME/PSPURP/EBOOT.PBP
"""

HEAD = "lastrun=1\nplayer=pico8\nversion=1\nbuild=x\ngame=Cart\nstart=2026-11-29 10:00:00\nmem=free_kb=900 max_kb=800\n"


def _log(body: str, end: str = "exit=quit t=60.0\nleave=xmb\n", head: str = HEAD) -> str:
    return head + body + end


# ---- parser ----------------------------------------------------------------
def test_parse_example():
    lg = runlog.parse(EXAMPLE)
    assert lg.player == "love" and lg.header["game"] == "NEON PHASE" and lg.start == "2026-11-29 12:01:44"
    assert lg.mem == {"free_kb": "764", "max_kb": "512", "total_kb": "23300", "heap_kb": "22540"}
    assert lg.mem_kb("total_kb") == 23300 and lg.mem_kb("model") is None
    assert lg.milestones == [("booted", 0.3)]
    assert lg.errors == ["game/main.lua:63: attempt to call field 'isFile' (a nil value)\nstack traceback:\n"
                         "\tgame/main.lua:63: in function 'load'"]
    assert lg.has_exit and lg.exit_reason == "error" and lg.exit_t == 12.4
    assert lg.leave == "launcher ms0:/PSP/GAME/PSPURP/EBOOT.PBP"


def test_parse_stats_unknown_keys_and_notes():
    lg = runlog.parse(_log("stats=t=30.0 fps=58 worst_ms=40 mem_kb=300\nstats=t=60.0 fps=60.5\n"
                           "future_key=whatever\nnote=chain-load failed\n"))
    assert [s["fps"] for s in lg.stats] == ["58", "60.5"] and lg.stats[0]["worst_ms"] == "40"
    assert lg.fps_values == [58.0, 60.5]
    assert lg.other == [("future_key", "whatever")] and lg.notes == ["chain-load failed"]


@pytest.mark.parametrize("data", [b"", b"\x00" * 4096, b"\xff\xfe garbage \x80\x81\n==\n=x\n  orphan continuation\n",
                                  b"lastrun=1\nplayer=lo", "lastrun=1\r\nplayer=bitsy\r\nexit=quit t=1\r\n".encode()])
def test_parse_tolerates_garbage(data):
    lg = runlog.parse(data)
    assert isinstance(lg, runlog.RunLog)
    runlog.summarise(lg)   # never raises


def test_parse_crlf_and_nul_tail():
    lg = runlog.parse(b"lastrun=1\r\nplayer=bitsy\r\nexit=quit t=1.5\r\n" + b"\x00" * 512)
    assert lg.player == "bitsy" and lg.has_exit and lg.exit_t == 1.5


def test_title_record_overrides_game():
    assert runlog.parse(EXAMPLE).title == "NEON PHASE"
    lg = runlog.parse(_log("milestone=booted t=0.1\ntitle=Star Hop\n"))
    assert lg.title == "Star Hop" and lg.header["game"] == "Cart" and runlog.summarise(lg).title == "Star Hop"
    assert runlog.parse(_log("title=\n")).title == "Cart"


def test_parse_early_mem_header():
    lg = runlog.parse("lastrun=1\nmem_free_kb=764 mem_max_kb=512 heap_kb=9\nexit=quit t=1\n")
    assert lg.mem == {"free_kb": "764", "max_kb": "512", "heap_kb": "9"}
    assert runlog.summarise(lg).mem_total_kb is None


def test_parse_bad_numbers():
    lg = runlog.parse(_log("milestone=booted t=abc\nstats=t=1 fps=nan\nstats=t=2 fps=\n", end="exit=quit t=x\n"))
    assert lg.milestones == [("booted", None)] and lg.fps_values == [] and lg.exit_t is None


# ---- summary ---------------------------------------------------------------
def test_summary_rules():
    assert runlog.summarise(None).state == runlog.STATE_NONE
    s = runlog.summarise(EXAMPLE)
    assert s.state == "error" and s.message == "game/main.lua:63: attempt to call field 'isFile' (a nil value)"
    assert s.text == "error — game/main.lua:63: attempt to call field 'isFile' (a nil value)"
    assert s.failed and s.chip == "Error" and s.player == "love"
    assert s.mem_total_kb == 23300 and s.mem_free_kb == 764
    assert s.details == "love · started 2026-11-29 12:01:44 · 23300 KB memory (764 KB free at start)"
    ok = runlog.summarise(_log("stats=t=30 fps=50\nstats=t=60 fps=55\n"))
    assert ok.state == "ok" and ok.fps_avg == 52.5 and ok.text == "OK · 52.5 fps" and not ok.failed and ok.chip == ""
    assert runlog.summarise(_log("")).fps_avg is None


def test_summary_crashed_without_exit():
    s = runlog.summarise(_log("milestone=booted t=0.2\nstats=t=30 fps=20\n", end=""))
    assert s.state == "crashed" and s.text == "crashed (no end line) · 20.0 fps" and s.chip == "Crashed"
    # a truncated file (power-off mid-line) is a crash too, and keeps the error it got to write
    s = runlog.summarise(_log("error=boom\n  more\nexit=qu", end=""))
    assert s.state == "crashed" and s.message == "boom"


@pytest.mark.parametrize("body,end", [
    ("oom=texture atlas 512x512\n", "exit=quit t=3\n"),
    ("error=main.lua:5: not enough memory\n", "exit=error t=3\n"),
    ("error=PANIC: Out of Memory in lua_newstate\n", "exit=error t=3\n"),
    ("", "exit=oom t=3\n"),
])
def test_summary_out_of_memory(body, end):
    s = runlog.summarise(_log(body, end=end))
    assert s.state == "oom" and s.label == "out of memory" and s.chip == "Out of memory"


def test_summary_oom_beats_plain_error():
    s = runlog.summarise(_log("error=first thing\noom=sound bank\n", end="exit=error t=1\n"))
    assert s.state == "oom" and s.message == "sound bank"


# ---- storing in the library ------------------------------------------------
@pytest.fixture
def gid(lib, tmp_path):
    return import_game(make_game(tmp_path / "src" / "Quest", title="Quest"), lib).id


def test_store_dedupes_and_keeps_five(lib, gid):
    t0 = datetime(2026, 11, 29, 12, 0, 0)
    assert runlog.store_run(lib, gid, {runlog.LASTRUN: EXAMPLE.encode()}, now=t0) is not None
    assert runlog.store_run(lib, gid, {runlog.LASTRUN: EXAMPLE.encode()}, now=t0 + timedelta(minutes=1)) is None
    for i in range(7):
        log = _log(f"stats=t=30 fps={40 + i}\n").replace("10:00:00", f"10:0{i}:00").encode()
        assert runlog.store_run(lib, gid, {runlog.LASTRUN: log, "pico.log": b"p8 says hi"},
                                now=t0 + timedelta(hours=i + 1))
    runs = runlog.runs_for(lib, gid)
    assert len(runs) == runlog.KEEP_RUNS
    assert [r.summary.fps_avg for r in runs] == [46.0, 45.0, 44.0, 43.0, 42.0]   # newest first
    assert list(runs[0].files) == ["lastrun.log", "pico.log"]
    assert "==== pico.log ====\np8 says hi" in runs[0].full_text()
    assert runlog.latest_run(lib, gid).path == runs[0].path
    assert runlog.store_run(lib, gid, {runlog.LASTRUN: b"\x00\x00\n"}) is None    # nothing in it: not stored
    assert runlog.store_run(lib, "no-such-game", {runlog.LASTRUN: EXAMPLE.encode()}) is None


def test_store_clock_set_back_still_newest(lib, gid):
    t0 = datetime(2026, 11, 29, 12, 0, 0)
    runlog.store_run(lib, gid, {runlog.LASTRUN: EXAMPLE.encode()}, now=t0)
    runlog.store_run(lib, gid, {runlog.LASTRUN: _log("").encode()}, now=t0 - timedelta(days=3))
    assert runlog.latest_run(lib, gid).summary.state == "ok"


def test_read_card_logs_caps_and_skips_empty(tmp_path):
    d = tmp_path / "g"
    d.mkdir()
    (d / "LASTRUN.LOG").write_bytes(b"x=" + b"a" * (runlog.MAX_LASTRUN_BYTES + 100))
    (d / "native_log.txt").write_bytes(b"0" * 100 + b"END" * 20000)
    (d / "bitsy.log").write_bytes(b"")
    got = runlog.read_card_logs(d)
    assert set(got) == {"lastrun.log", "native_log.txt"}
    assert len(got["lastrun.log"]) == runlog.MAX_LASTRUN_BYTES
    assert len(got["native_log.txt"]) == runlog.MAX_PLAYER_LOG_BYTES and got["native_log.txt"].endswith(b"END")


def test_collect_from_card_read_never_touches_card(lib, card, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha Game", full_package=True), lib)
    b = import_game(make_game(tmp_path / "s2" / "Beta", title="Beta Game", full_package=True), lib)
    sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id, b.id]))
    status = sync.card_status(lib, card, Layout.PER_GAME)
    fa = status.games[a.id].card_game.path
    (fa / "lastrun.log").write_text(EXAMPLE.replace("player=love", "player=easyrpg"))
    (fa / "EasyRPG-Player.log").write_text("Debug: something\n")
    before = sorted((p.relative_to(card), p.read_bytes()) for p in card.rglob("*") if p.is_file())
    layout, _src, st = sync.card_status_with_layout(lib, card, Layout.PER_GAME)
    assert st.games[a.id].card_game.path == fa
    run = runlog.latest_run(lib, a.id)
    assert run.summary.state == "error" and set(run.files) == {"lastrun.log", "EasyRPG-Player.log"}
    assert runlog.latest_run(lib, b.id) is None
    sync.card_status_with_layout(lib, card, Layout.PER_GAME)       # the same card again: no duplicate
    assert len(runlog.runs_for(lib, a.id)) == 1
    after = sorted((p.relative_to(card), p.read_bytes()) for p in card.rglob("*") if p.is_file())
    assert before == after                                         # read only
    assert set(runlog.latest_runs(lib)) == {a.id}


def test_collect_shared_player_log_goes_to_the_last_game(lib, card, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha"), lib).id
    b = import_game(make_game(tmp_path / "s2" / "Beta", title="Beta"), lib).id
    games = card / "PSP" / "GAME" / "PSPURP" / "games"
    players = card / "PSP" / "GAME" / "PSPURP" / "players" / "pico8"
    for g in (a, b):
        (games / g).mkdir(parents=True)
    players.mkdir(parents=True)
    (games / a / "lastrun.log").write_text(_log("").replace("10:00:00", "09:00:00"))
    (games / b / "lastrun.log").write_text(_log("", end=""))
    (players / "pico.log").write_text("pico says crash\n")
    status = SimpleNamespace(games={
        g: SimpleNamespace(card_game=SimpleNamespace(path=games / g, rom_path=None, card_root=card)) for g in (a, b)})
    assert runlog.collect_from_status(lib, status) == 2
    assert "pico.log" not in runlog.latest_run(lib, a).files
    rb = runlog.latest_run(lib, b)
    assert rb.files["pico.log"] == "pico says crash\n" and rb.summary.state == "crashed"
    assert runlog.collect_from_status(lib, status) == 0
    assert runlog.collect_quietly(lib, object()) == 0


def test_collect_skips_unchanged_card_logs(lib, card, tmp_path, monkeypatch):
    """Logs whose name, size and time match the last read are not read again; a changed one is."""
    import shutil
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha"), lib).id
    g = card / "PSP" / "GAME" / "PSPURP" / "games" / a
    g.mkdir(parents=True)
    (g / "LastRun.log").write_text(_log(""))
    (g / "native_log.txt").write_text("native\n")
    status = SimpleNamespace(games={a: SimpleNamespace(card_game=SimpleNamespace(path=g, rom_path=None,
                                                                                  card_root=card))})
    assert runlog.collect_from_status(lib, status) == 1
    reads = []
    real_head, real_tail = runlog._read_head, runlog._read_tail
    monkeypatch.setattr(runlog, "_read_head", lambda p, n: reads.append(p) or real_head(p, n))
    monkeypatch.setattr(runlog, "_read_tail", lambda p, n: reads.append(p) or real_tail(p, n))
    assert runlog.collect_from_status(lib, status) == 0 and reads == []
    (g / "LastRun.log").write_text(_log("", end=""))       # a new run (another size)
    assert runlog.collect_from_status(lib, status) == 1 and reads
    assert runlog.latest_run(lib, a).summary.state == "crashed"
    for r in runlog.runs_for(lib, a):                      # a stored run deleted: read again
        shutil.rmtree(r.path)
    reads.clear()
    assert runlog.collect_from_status(lib, status) == 1 and reads
    assert runlog.latest_run(lib, a).files["lastrun.log"] == (g / "LastRun.log").read_text()


def test_plan_two_way_collects_logs_in_the_background(lib, card, tmp_path):
    import threading
    from pspurp.core import twoway
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha", full_package=True), lib)
    sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id]))
    fa = sync.card_status(lib, card, Layout.PER_GAME).games[a.id].card_game.path
    (fa / "lastrun.log").write_text(EXAMPLE)
    twoway.plan_two_way(lib, card, Layout.PER_GAME)
    for t in threading.enumerate():
        if t.name == "pspurp-runlogs":
            t.join(10)
    assert runlog.latest_run(lib, a.id) is not None


# ---- runs made with an older player ------------------------------------------
def _ags(build: str, crashed: bool) -> bytes:
    return (f"lastrun=1\nplayer=ags\nversion=x\nbuild={build}\ngame=g\nstart=1970-01-01 10:00:00\n"
            + ("" if crashed else "exit=quit t=5.0\n")).encode()


def test_build_time():
    assert runlog.build_time("Dec  1 2026 12:34:17") == datetime(2026, 12, 1, 12, 34, 17)
    assert runlog.build_time("x") is None and runlog.build_time("") is None


def test_failure_from_older_player_build_gets_no_chip(lib, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Cabin", title="Cabin"), lib).id
    b = import_game(make_game(tmp_path / "s2" / "River", title="River"), lib).id
    runlog.store_run(lib, a, {runlog.LASTRUN: _ags("Dec  1 2026 12:34:17", crashed=True)})
    ages = runlog.PlayerAges(lib)
    ra = runlog.latest_run(lib, a)
    assert not ages.older(ra) and ages.chip(ra) == "Crashed"      # the newest player known: still a crash
    runlog.store_run(lib, b, {runlog.LASTRUN: _ags("Dec  2 2026 12:07:15", crashed=False)})   # newer player ran
    ages = runlog.PlayerAges(lib)
    assert ages.older(ra) and ages.chip(ra) == ""
    assert ages.chip(None) == ""
    runlog.store_run(lib, a, {runlog.LASTRUN: _ags("Dec  2 2026 12:07:15", crashed=True)})
    assert runlog.PlayerAges(lib).chip(runlog.latest_run(lib, a)) == "Crashed"   # crashes with the new one too


def test_failure_read_before_player_update_gets_no_chip(lib, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Lucy", title="Lucy"), lib).id
    runlog.store_run(lib, a, {runlog.LASTRUN: _ags("garbled", crashed=True)}, now=datetime(2026, 12, 1, 12, 0))
    ra = runlog.latest_run(lib, a)
    assert runlog.PlayerAges(lib).chip(ra) == "Crashed"
    runlog.record_player_updates(lib, {"ags"}, when=datetime(2026, 12, 2, 9, 0))
    assert runlog.player_updates(lib) == {"ags": "2026-12-02T09:00:00"}
    assert runlog.PlayerAges(lib).chip(ra) == ""
    runlog.store_run(lib, a, {runlog.LASTRUN: _ags("garbled2", crashed=True)}, now=datetime(2026, 12, 2, 10, 0))
    assert runlog.PlayerAges(lib).chip(runlog.latest_run(lib, a)) == "Crashed"


def test_sync_records_player_updates(lib, card, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha"), lib)
    sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [a.id]))
    assert "easyrpg" in runlog.player_updates(lib)


def test_card_read_can_skip_logs(lib, card, tmp_path):
    a = import_game(make_game(tmp_path / "s1" / "Alpha", title="Alpha", full_package=True), lib)
    sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [a.id]))
    fa = sync.card_status(lib, card, Layout.PER_GAME).games[a.id].card_game.path
    (fa / "lastrun.log").write_bytes(_ags("Dec  2 2026 12:07:15", crashed=True))
    sync.card_status_with_layout(lib, card, Layout.PER_GAME, False)     # a sync is running: logs stay
    assert runlog.latest_run(lib, a.id) is None
    sync.card_status_with_layout(lib, card, Layout.PER_GAME)            # card plugged in: logs read
    assert runlog.latest_run(lib, a.id).summary.state == "crashed"
