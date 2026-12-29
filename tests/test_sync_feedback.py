"""Sync feedback (S4): instant start, live numbers, Stop, the done summary; #83 (space / players wording)."""
import os
import time

import pytest

from pspurp.core import cardfs, cli, sync, twoway
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout, Settings
from pspurp.core.sync_stats import FILE_COST, SyncMeter, SyncStats, rate_text, short_duration

from test_pending import connect, hello, model  # noqa: F401 - fixture
from test_pspurp import P8, _base, launcher  # noqa: F401 - fixture
from test_twoway import game_src

TU, PG = Layout.PSPURP, Layout.PER_GAME
MB = 1 << 20


# ---- numbers ------------------------------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_meter_counts_files_bytes_current_and_time_left():
    c = Clock()
    m = SyncMeter([("G/a.dat", 1000, "game:g"), ("G/b.dat", 3000, "game:g"), ("S/s.bin", 0, "save:g")], c)
    st = m.stats()
    assert (st.files_done, st.files_total, st.bytes_done, st.bytes_total) == (0, 3, 0, 4000)
    assert st.current == "G/a.dat" and st.item == "game:g" and st.eta is None and st.fraction == 0.0
    m.start()
    c.t += 1.0
    m.add(1500)
    st = m.stats()
    assert st.files_done == 1 and st.current_name == "b.dat" and st.bytes_done == 1500
    assert st.rate == pytest.approx(1500) and st.eta is not None and st.eta > 0
    assert 0 < st.fraction < 1
    c.t += 1.0
    m.add(10_000)                           # more than announced: capped
    st = m.stats()
    # every byte is out; the empty save after them is the file in flight until the replay ends
    assert st.bytes_done == 4000 and st.files_done == 2 and st.current == "S/s.bin" and st.fraction < 1.0
    fin = m.stats(final=True)
    assert fin.eta == 0.0 and fin.files_done == fin.files_total == 3


def test_fraction_weighs_small_files():
    """80 tiny files are real work over the link: half of them done is near half, not ~0 % of the bytes."""
    st = SyncStats(files_done=40, files_total=80, bytes_done=40 * 100, bytes_total=80 * 100 + 50 * MB)
    assert st.fraction > 40 * FILE_COST / (80 * FILE_COST + 50 * MB) * 0.99 and st.fraction < 0.5


def test_duration_and_rate_words():
    assert short_duration(None) == "" and short_duration(2) == "a few seconds"
    assert short_duration(23) == "about 25 s" and short_duration(150) == "about 2 min"
    assert short_duration(3900) == "about 1 h 5 min" and short_duration(7200) == "about 2 h"
    assert rate_text(0) == "" and rate_text(1.5 * MB).endswith("/s")


def test_failed_file_reasons_in_plain_words():
    from pspurp.core.pending import failed_file_reason
    r = failed_file_reason("already exists (80010011)")
    assert "same name" in r and r.endswith("(80010011)")
    assert "full" in failed_file_reason("not enough free space on the memory stick")
    assert failed_file_reason("something new") == "something new" and failed_file_reason("")


def test_summary_words():
    _qt()
    from pspurp.ui.psp_model import make_summary
    from pspurp.ui.sync_progress import summary_body
    s = make_summary([], [], stopped=True, seconds=2.2)
    assert s.kind == "warn" and s.headline == "Sync stopped after 2.2 s" and s.detail.startswith("The rest goes")
    st = SyncStats(12, 117, MB, 5 * MB)
    s = make_summary(["A"], [], stopped=True, stats=st, seconds=3)
    assert s.headline == "Sync stopped after 1 item" and s.detail.startswith("12 of 117 files copied · 1.0 MB")
    s = make_summary(["A"], [], stopped=True, stats=st, seconds=3, stop_reason="The PSP's battery is down to 5%.")
    assert s.kind == "warn" and s.headline == "Battery low: sync stopped after 1 item"
    assert s.detail.startswith("12 of 117 files copied") and "down to 5%" in s.detail and "The rest goes" not in s.detail
    ff = [("G/x/a.dat", "the memory stick is full")] + [(f"G/x/f{i}", "not written") for i in range(20)]
    s = make_summary([], [("Big", "21 files weren't written")], ff, stats=SyncStats(21, 21, 10, 10), seconds=1)
    assert s.kind == "danger" and s.detail.startswith("0 of 21 files written")
    body = summary_body(s)
    assert "G/x/a.dat: the memory stick is full" in body and "G/x/f3" not in body
    assert "and 20 more files not written with it" in body


# ---- #83: what the players & launcher item counts -----------------------------------------------------------
def _p8(tmp_path, lib, name="starhop"):
    d = tmp_path / "p8src"
    d.mkdir(exist_ok=True)
    (d / f"{name}.p8").write_text(P8.replace("starhop_1", f"{name}_1").replace("star hop", name))
    return import_game(d / f"{name}.p8", lib)


def test_unticked_new_games_bring_no_player(tmp_path, lib, card, launcher):
    """Nothing ticked: only the launcher is written and counted, not the players of games left out (#83: "1 item
    · 40.7 MB" for a 0.5 MB sync, and every game "doesn't fit" because of it)."""
    g = _p8(tmp_path, lib)
    plan = twoway.plan_two_way(lib, card, TU)
    on = twoway.Selection.proposed(plan)
    off = twoway.Selection.proposed(plan)
    for it in plan.items:
        off.games[it.key] = False
    need_on = {p.need for p in twoway.runtime_parts_for(plan, on)}
    need_off = {p.need for p in twoway.runtime_parts_for(plan, off)}
    assert any(n.startswith("player:") for n in need_on), twoway.runtime_parts_for(plan, on)
    assert need_off == {""}                                  # the launcher alone
    assert twoway.runtime_bytes_for(plan, off) < twoway.runtime_bytes_for(plan, on)
    assert twoway.selected_bytes(plan, off) < twoway.selected_bytes(plan, on)
    assert "player" not in twoway.runtime_label_for(plan, off).lower() or g.system not in \
        twoway.runtime_label_for(plan, off).lower()


def test_launcher_installs_on_a_card_without_pspurp_games(tmp_path, lib, card, launcher):
    """No PSPURP games and no launcher yet: the launcher still installs by itself (#83), without RetroArch."""
    plan = twoway.plan_two_way(lib, card, TU)
    assert plan.runtime_label and not plan.is_empty
    res = twoway.run_two_way(plan, twoway.Selection.proposed(plan), lib=lib)
    assert not res.failed, res.failed
    assert (_base(card) / "EBOOT.PBP").is_file()
    assert not (card / "PSP" / "GAME" / "RetroArch").exists()


def test_retroarch_only_comes_with_a_retroarch_game(tmp_path, lib, card, launcher):
    """A launcher update made the card "need runtimes", which used to install RetroArch (11 MB) as well."""
    _p8(tmp_path, lib)
    plan = twoway.plan_two_way(lib, card, TU)
    assert not any("RetroArch" in p.label for p in plan.runtime_parts)
    st = sync.card_status(lib, card, TU)
    assert st.runtime_needed and not st.retro_needed
    assert not any(a.kind == sync.ActionKind.RUNTIME for a in sync.plan_sync(lib, card, TU).actions)


# ---- #83: space ---------------------------------------------------------------------------------------------
def _big(tmp_path, lib, title, mb):
    d = game_src(tmp_path / "src" / title.replace(" ", ""), title)
    (d / "Music" / "big.wav").write_bytes(os.urandom(mb * MB))
    return import_game(d, lib)


def test_small_games_stay_ticked_when_a_big_one_is_left_out(tmp_path, lib, card, model):
    big = _big(tmp_path, lib, "Big Game", 6)
    small = [import_game(game_src(tmp_path / "src" / f"S{i}", f"Small {i}"), lib) for i in range(3)]
    connect(model, card)
    model.link_hello(hello(card_free_mb=70))          # everything fits, but the big one eats the 64 MB kept free
    model.library_changed()
    assert model.wait_idle(60)
    it = model.item(f"game:{big.id}")
    assert not it.selected and "Left out" in it.detail and "Doesn't fit" not in it.detail
    assert "MB" in it.detail
    for s in small:
        assert model.item(f"game:{s.id}").selected, model.item(f"game:{s.id}").detail


def test_doesnt_fit_names_the_numbers(tmp_path, lib, card, model):
    big = _big(tmp_path, lib, "Huge Game", 6)
    connect(model, card)
    model.link_hello(hello(card_free_mb=3))
    model.library_changed()
    assert model.wait_idle(60)
    end = time.monotonic() + 10
    while model.item(f"game:{big.id}") is None and time.monotonic() < end:   # a replan may still be landing
        time.sleep(0.05)
    it = model.item(f"game:{big.id}")
    assert not it.selected and "Doesn't fit" in it.detail and "3.0 MB free" in it.detail, it.detail


# ---- the command line ---------------------------------------------------------------------------------------
@pytest.fixture
def tu_settings(lib, app_home):
    s = Settings()
    s.library_dir = str(lib.root)
    s.home_menu = False
    s.layout = TU
    s.save()
    return s


def test_cli_dry_run_lists_the_launcher_and_players(tmp_path, lib, card, launcher, tu_settings, capsys):
    import json
    g = _p8(tmp_path, lib)
    assert cli.main(["sync", "-n", "--card", str(card), "--untick", g.id]) == 0
    out = capsys.readouterr().out
    assert "Players & launcher" in out and "Everything is in sync" not in out
    assert cli.main(["sync", "-n", "--card", str(card), "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["runtime"] and all(r["bytes"] >= 0 for r in d["runtime"])
    assert cli.main(["sync", "-n", "--card", str(card), "--json", "--untick", g.id]) == 0
    off = json.loads(capsys.readouterr().out)
    # the PICO-8 player comes only with its game: unticked, the list loses that line (the launcher stays)
    dropped = {r["label"] for r in d["runtime"]} - {r["label"] for r in off["runtime"]}
    assert off["runtime"] and any("PICO-8" in x for x in dropped), (d["runtime"], off["runtime"])


def test_cli_no_verify_reads_back_what_a_stopped_sync_left(tmp_path, lib, card, tu_settings, capsys):
    """The window stopped a sync early (ShadowCard.defer_reread): `sync --no-verify` reads those folders back
    before it plans."""
    from pspurp.core import sync_core
    f = card / "PSP" / "GAME" / "Other" / "data.bin"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"x" * 100)
    (card / "PSP" / "PSPURP").mkdir(parents=True, exist_ok=True)
    (card / "PSP" / "PSPURP" / "card-id.txt").write_text("cliback\n")
    cid = "cliback"
    assert cli.main(["sync", "-n", "--card", str(card)]) == 0
    capsys.readouterr()
    sh = sync_core.shadow_for(lib, cid)
    rel = "PSP/GAME/Other/data.bin"
    assert rel in sh.entries
    sh.entries.pop(rel)                  # as commit leaves it after a stop before the card was written
    sh.defer_reread(["PSP/GAME/Other"])
    assert cli.main(["sync", "-n", "--no-verify", "--card", str(card)]) == 0
    sh = sync_core.shadow_for(lib, cid)
    assert rel in sh.entries and not sh.meta.get("reread")


# ---- the page: start, progress, Stop, summary (fake model) --------------------------------------------------
def _qt():
    pytest.importorskip("PySide6")
    pytest.importorskip("pytestqt")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_sync_label_words():
    _qt()
    from pspurp.ui.psp_hub import sync_label
    from pspurp.ui.psp_model import Change
    sel = [Change("a", "new", "A"), Change("b", "updates", "B"), Change("s", "saves-to-psp", "S"),
           Change("players", "players", "Players & launcher")]
    assert sync_label(sel, 12 * MB, "under a minute") == "Sync 2 games + 1 save + players  ·  12.0 MB  ·  under a minute"
    assert sync_label([sel[-1]], MB // 2) == "Install launcher & players  ·  512.0 KB"
    assert sync_label([Change("r", "removed", "R")], 0) == "Sync 1 removal"
    assert sync_label([], 0) == "Sync"


@pytest.fixture
def fake_page(qapp, qtbot):
    _qt()
    from pspurp.ui.psp_hub import PspHubPage
    from pspurp.ui.psp_model import LINK, FakePspModel, PspStatus, demo_changes

    def make(**kw):
        m = FakePspModel(PspStatus(connection=LINK, ever_connected=True, free_bytes=9 << 30, total_bytes=16 << 30),
                         demo_changes(), auto_timer=False, **kw)
        p = PspHubPage(m)
        qtbot.addWidget(p)
        p.resize(900, 900)
        p.show()
        return m, p
    return make


def test_click_shows_progress_at_once_then_numbers(fake_page, qapp):
    m, p = fake_page()
    m.sync = lambda: None                            # a model that answers late: the page must not wait for it
    t0 = time.perf_counter()
    p.sync_btn.click()
    dt = time.perf_counter() - t0
    assert p.progress.isVisible() and not p.sync_btn.isVisible() and dt < 0.1
    assert p.progress.now.text() == "Starting…"
    p._start_over()                                  # nothing came: the page goes back to the button
    assert not p.progress.isVisible() and p.sync_btn.isVisible()


def test_progress_numbers_stop_and_summary(fake_page, qtbot):
    m, p = fake_page()
    m.fail_keys = {"g:mountain"}
    m.fail_files = [("PSP/GAME/Mountain/DATA/AUX.DAT", "a reserved name the PSP can't store")]
    p.sync_btn.click()
    qtbot.waitUntil(lambda: m.syncing, timeout=1000)
    m.step()
    m.step()
    assert p.progress.isVisible() and p.progress.updates >= 1
    assert "files" in p.progress.numbers.text() and "Copying “Yume Nikki”" in p.progress.now.text()
    while m.syncing:
        m.step()
    assert not p.progress.isVisible() and p.summary_box.isVisible()
    body = p.summary_box.body.text()
    assert p.summary_box.kind == "warn" and "The Mountain" in body and "AUX.DAT" in body
    p.summary_box.close_btn.click()
    assert m.summary is None and not p.summary_box.isVisible()


def test_stop_button_says_stopping_at_once(qapp, qtbot):
    _qt()
    from pspurp.ui.sync_progress import SyncProgressPanel
    p = SyncProgressPanel()
    qtbot.addWidget(p)
    asked = []
    p.stop_requested.connect(lambda: asked.append(1))
    p.start()
    p.set_progress(SyncStats(3, 10, 300, 1000, "G/c.dat", "game:g", 1.0, 300.0, 3.0), "", "Big Game")
    assert "Copying “Big Game”: c.dat" == p.now.text() and p.percent.text().endswith("%")
    p.stop_btn.click()
    assert asked == [1] and p.stop_btn.text() == "Stopping…" and not p.stop_btn.isEnabled()
    p.set_progress(SyncStats(4, 10, 400, 1000, "G/d.dat", "game:g", 1.5, 300.0, 2.0), "", "Big Game")
    assert p.now.text().startswith("Stopping")
    p.start()                                        # the next sync: a fresh Stop
    assert p.stop_btn.isEnabled() and p.stop_btn.text() == "Stop"


def test_stop_finishes_with_a_stopped_summary(fake_page, qtbot):
    m, p = fake_page()
    p.sync_btn.click()
    qtbot.waitUntil(lambda: m.syncing, timeout=1000)
    m.step()
    p.stop_btn.click()
    assert not m.syncing and m.summary.headline.startswith("Sync stopped") and p.summary_box.isVisible()
    assert m.summary.waiting
    p.sync_btn.click()                               # the next sync hides the old result at once
    assert not p.summary_box.isVisible() and p.progress.isVisible()


def test_stop_before_the_sync_began_never_starts_it(fake_page, qtbot):
    m, p = fake_page()
    p.sync_btn.click()
    p.stop_btn.click()                               # same event loop turn: the model hasn't been asked yet
    qtbot.wait(50)
    assert ("sync",) not in m.calls and not m.syncing
    assert not p.progress.isVisible() and p.sync_btn.isVisible()


def test_panel_paints_before_the_model_starts(fake_page, qtbot):
    """The click only shows the panel; the model is asked on the next event loop turn, after the paint (a model
    that waits for the planner's lock can't hold the feedback back)."""
    m, p = fake_page()
    seen = []
    real = m.sync
    m.sync = lambda: (seen.append(p.progress.isVisible()), time.sleep(0.3), real())
    t0 = time.perf_counter()
    p.sync_btn.click()
    shot = p.progress.grab()                         # what the screen gets: rendered, with the step text
    dt = time.perf_counter() - t0
    assert seen == [] and p.progress.isVisible() and not shot.isNull() and dt < 0.1, dt
    qtbot.waitUntil(lambda: m.syncing, timeout=3000)
    assert seen == [True]


# ---- the page over the live model and the fake link: the S4 acceptance numbers ------------------------------
def _files_game(tmp_path, lib, title, n, size=32 * 1024):
    d = game_src(tmp_path / "src" / title.replace(" ", ""), title)
    for i in range(n):
        (d / "Music" / f"t{i:03d}.wav").write_bytes(os.urandom(size))
    return import_game(d, lib)


def _live(lib, card, qtbot, slow_file):
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    from pspurp.ui.pending_model import PendingChangesModel
    from pspurp.ui.psp_hub import PspHubPage
    from pspurp.ui.psp_live import LivePspModel
    s = Settings()
    s.layout = PG
    s.home_menu = None
    core = PendingChangesModel(library=lib, settings=s)
    live = LivePspModel(core, s)
    page = PspHubPage(live)
    qtbot.addWidget(page)
    page.resize(900, 1200)
    page.show()
    fake = FakePsp(card)
    fake.slow_file = slow_file
    t = pt.PspTransfer.connect(fake.connector)
    core.link_connected(cardfs.link_cardfs(t), hello())
    qtbot.waitUntil(lambda: live.status.connection == "link" and bool(live.changes) and not live.planning
                    and page.sync_btn.isVisible() and page.sync_btn.isEnabled(), timeout=30000)
    return core, live, page, fake, t


def test_live_sync_feels_instant_shows_progress_and_stops_fast(tmp_path, lib, card, qapp, qtbot):
    _qt()
    from PySide6.QtWidgets import QApplication
    _files_game(tmp_path, lib, "Many Files", 40)
    core, live, page, fake, t = _live(lib, card, qtbot, slow_file=0.05)
    shots = os.environ.get("PSPURP_SHOT_DIR")
    try:
        t0 = time.perf_counter()
        page.sync_btn.click()
        assert page.progress.isVisible() and time.perf_counter() - t0 < 0.1      # feedback before any work
        qtbot.waitUntil(lambda: live.syncing, timeout=5000)
        t1, u0, mid = time.perf_counter(), page.progress.updates, False
        while live.syncing and time.perf_counter() - t1 < 60:
            QApplication.processEvents()
            time.sleep(0.01)
            if shots and not mid and live.progress_stats is not None and live.progress_stats.files_done >= 15:
                page.grab().save(f"{shots}/after-mid-sync.png")
                mid = True
        dur = time.perf_counter() - t1
        rate = (page.progress.updates - u0) / max(dur, 1e-3)
        print(f"\nS4 sync {dur:.2f}s, progress updates {page.progress.updates - u0} ({rate:.1f}/s)")
        assert dur >= 1.0 and rate >= 2.0
        qtbot.waitUntil(lambda: live.summary is not None and page.summary_box.isVisible(), timeout=5000)
        assert live.summary.kind == "ok" and "Many Files" in page.summary_box.body.text() + live.summary.headline
        assert live.summary.detail and "file" in live.summary.detail
        if shots:
            page.grab().save(f"{shots}/after-summary.png")
        # Stop: a second sync, stopped part-way
        _files_game(tmp_path, lib, "Stop Me", 60)
        core.library_changed()
        qtbot.waitUntil(lambda: any(c.title == "Stop Me" for c in live.changes) and page.sync_btn.isVisible()
                        and page.sync_btn.isEnabled(), timeout=30000)
        page.sync_btn.click()
        qtbot.waitUntil(lambda: live.syncing and live.progress_stats is not None
                        and live.progress_stats.files_done >= 5, timeout=10000)
        tc = time.perf_counter()
        page.stop_btn.click()
        assert page.progress.stop_btn.text() == "Stopping…"
        while (live.syncing or core.busy) and time.perf_counter() - tc < 10:
            QApplication.processEvents()
            time.sleep(0.005)
        idle = time.perf_counter() - tc
        print(f"S4 stop -> idle {idle:.2f}s")
        assert idle < 1.0
        assert core.last_outcome.cancelled and not core.last_outcome.failed
        qtbot.waitUntil(lambda: page.summary_box.isVisible(), timeout=3000)
        assert live.summary.headline.startswith("Sync stopped") and page.sync_btn.isVisible()
    finally:
        core.close()
        t.close()


def test_live_summary_lists_files_the_psp_refused(tmp_path, lib, card, qapp, qtbot):
    _qt()
    g = _files_game(tmp_path, lib, "Picky", 6)
    core, live, page, fake, t = _live(lib, card, qtbot, slow_file=0.0)
    ok = fake._ok
    fake._ok = lambda p: "t003" not in p and ok(p)           # the PSP won't take this one file
    try:
        page.sync_btn.click()
        qtbot.waitUntil(lambda: live.summary is not None and not live.syncing, timeout=30000)
        ff = core.last_outcome.failed_files
        assert any("t003" in rel for rel in ff), (ff, core.last_outcome.failed)
        failed = core.last_outcome.failed
        assert "PSP" not in failed and "t003.wav: path not allowed" in failed["Picky"], failed   # told on its row
        assert live.summary.kind == "danger" and live.summary.headline == "1 item didn't sync"
        assert "files written" in live.summary.detail and not live.error
        body = page.summary_box.body.text()
        assert "t003.wav: path not allowed" in body and "not written" in body
        assert "t002" not in body and "more files not written with it" in body     # its folder-mates: counted
        if os.environ.get("PSPURP_SHOT_DIR"):
            page.grab().save(f"{os.environ['PSPURP_SHOT_DIR']}/after-failed-files.png")
        assert g.id
    finally:
        core.close()
        t.close()


def test_left_out_note_names_the_player_a_tiny_game_brings(tmp_path, lib, card, launcher):
    """PSPURP layout: a 174-byte cart "needs 2 MB" because of its player; the note says so."""
    from pspurp.core.pending import ROOM_LEFT, PendingChanges
    g = _p8(tmp_path, lib)
    (card / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
    s = Settings()
    s.layout = TU
    s.home_menu = None
    m = PendingChanges(lib, s)
    try:
        connect(m, card)
        p = m.plan
        base = sum(x.bytes for x in p.runtime_parts if not x.need)
        player = next(x for x in p.runtime_parts if x.need.startswith("player:"))
        free_mb = (ROOM_LEFT + base + player.bytes // 2) // MB + 1       # the launcher fits, the player doesn't
        assert (ROOM_LEFT + base + player.bytes) // MB + 1 > free_mb
        m.link_hello(hello(card_free_mb=free_mb))
        m.library_changed()
        assert m.wait_idle(60)
        it = m.item(f"game:{g.id}")
        assert not it.selected and f"with the {player.label} it brings" in it.detail, it.detail
        assert m.item("players") is not None and player.label not in m.item("players").detail
    finally:
        m.close()


def test_updating_every_player_needs_room_for_one_of_them(tmp_path, lib, card, monkeypatch, launcher):
    """The first sync after an update of the app replaces all players: the parts add up to what the stick grows plus
    the biggest file, not to all their megabytes; an update that takes no room is never left out "for space"."""
    from pspurp.core import pspurp
    from pspurp.core.pending import PendingChanges
    g = _p8(tmp_path, lib)
    r = import_game(game_src(tmp_path / "rpg", "Tiny Quest"), lib)
    s = Settings()
    s.layout, s.home_menu = TU, None
    real, new, build = pspurp.player_sources, {}, [b"1"]

    def newer(player, engine):
        out = dict(real(player, engine))
        f = new[player] = tmp_path / f"player-{player}-{build[0].decode()}"
        if not f.is_file():
            f.write_bytes(out["EBOOT.PBP"].read_bytes() + build[0] * (3 << 20))
        return {**out, "EBOOT.PBP": f}
    monkeypatch.setattr(pspurp, "player_sources", newer)
    plan = twoway.plan_two_way(lib, card, TU)
    assert not twoway.run_two_way(plan, twoway.Selection.proposed(plan), lib=lib).failed
    build[0] = b"2"
    lib.set_title(g.id, "New title")
    p = twoway.plan_two_way(lib, card, TU)
    sizes = {f.stat().st_size for f in new.values()}
    assert len(new) >= 2 and r.id
    need = twoway.runtime_bytes_for(p, twoway.Selection.proposed(p))
    assert max(sizes) <= need <= max(sizes) + (1 << 20) < sum(f.stat().st_size for f in new.values()), need
    m = PendingChanges(lib, s)
    try:
        connect(m, card)
        m.link_hello(hello(card_free_mb=1))
        m.library_changed()
        assert m.wait_idle(60)
        it = m.item(f"game:{g.id}")
        assert it.selected and it.detail == "Update its title, cover or controls", it
        assert not m.totals().fits
    finally:
        m.close()


# ---- review fixes (REVIEW-S4) -------------------------------------------------------------------------------
def test_meter_empty_files_count_only_when_their_turn_passed():
    m = SyncMeter([(f"G/e{i}.txt", 0, "game:a") for i in range(50)])
    m.start()
    st = m.stats()
    assert st.files_done == 0 and st.fraction < 1.0 and st.current == "G/e0.txt"     # not 100% before anything
    assert m.stats(final=True).files_done == 50
    m = SyncMeter([("G/a", 100, "g"), ("G/e", 0, "g"), ("G/b", 100, "g")])
    m.add(100)
    assert (m.stats().files_done, m.stats().current) == (1, "G/e")
    m.add(1)
    assert (m.stats().files_done, m.stats().current) == (2, "G/b")


def test_batch_bytes_never_count_a_resend_and_top_up_skipped_files():
    from pspurp.core.shadow import _BatchBytes
    got = []
    b = _BatchBytes(got.append, 300)
    for _ in range(4):          # the 4th: a file the transport sent again in the same batch
        b.call(100)
    b.finish()
    assert sum(got) == 300
    got.clear()
    b = _BatchBytes(got.append, 300)
    b.call(100)                 # the other two were already there (compare skip): no bytes from the transport
    b.finish()
    assert sum(got) == 300
    _BatchBytes(None, 10).call(5)       # no meter: nothing to do


def test_meter_never_runs_past_what_the_sync_writes(lib, card, tmp_path):
    """A transport that reports every byte twice (resends) or none (skips): the numbers stay within the sync."""
    from pspurp.core import sync_core
    _files_game(tmp_path, lib, "Two Times", 12, size=4096)
    for mult in (2, 0):
        fs = cardfs.MountedCardFS(card)
        for name in ("push_batch", "install_folder", "install_folders"):
            real = getattr(fs, name, None)
            if real is None:
                continue

            def wrapped(*a, _real=real, **kw):
                cb = kw.get("on_bytes")
                if cb is not None:
                    kw["on_bytes"] = lambda n: cb(n * mult) if mult else None
                return _real(*a, **kw)
            setattr(fs, name, wrapped)
        sh = sync_core.shadow_for(lib, f"m{mult}")
        sh.verify(fs)
        p = sync_core.plan(lib, sh, PG, free=1 << 30, total=2 << 30)
        seen = []
        out = sync_core.run(lib, sh, fs, p, twoway.Selection.proposed(p), on_stats=seen.append)
        assert not out.failed and not out.cancelled, out.failed
        assert all(s.bytes_done <= s.bytes_total and s.files_done <= s.files_total for s in seen)
        last_live = seen[-2]          # the last copy update before the final one: every byte accounted for
        assert last_live.bytes_done == last_live.bytes_total, (mult, last_live)
        import shutil
        shutil.rmtree(card / "PSP" / "GAME", ignore_errors=True)    # the next round writes again


def _size(text):
    num, unit = text.split()
    return float(num) * {"bytes": 1, "KB": 1 << 10, "MB": 1 << 20, "GB": 1 << 30}[unit]


def test_doesnt_fit_note_counts_the_launcher_and_the_spare(tmp_path, lib, card, launcher):
    """The verdict counts the launcher + 1 MB spare; the note's numbers must too (it said "needs 2.0 MB, the PSP
    has 4.0 MB free" for a cart that didn't fit)."""
    import re
    from pspurp.core.pending import PendingChanges
    g = _p8(tmp_path, lib)
    (card / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
    s = Settings()
    s.layout = TU
    s.home_menu = None
    m = PendingChanges(lib, s)
    try:
        connect(m, card)
        p = m.plan
        base = sum(x.bytes for x in p.runtime_parts if not x.need)
        player = next(x for x in p.runtime_parts if x.need.startswith("player:"))
        free_mb = (base + player.bytes + MB) // MB      # cart + player fit in it, not with the launcher + 1 MB spare
        assert player.bytes < free_mb * MB <= base + player.bytes + MB
        m.link_hello(hello(card_free_mb=free_mb))
        m.library_changed()
        assert m.wait_idle(60)
        it = m.item(f"game:{g.id}")
        assert not it.selected and "Doesn't fit" in it.detail, it.detail
        r = re.search(r"it needs ([\d.]+ \w+).*?there's ([\d.]+ \w+) for it \(([\d.]+ \w+) free, less the rest of "
                      r"this sync and 1\.0 MB kept spare\)", it.detail)
        assert r, it.detail
        need, left, free = (_size(x) for x in r.groups())
        assert need > left and left < free, it.detail          # the numbers agree with "doesn't fit"
    finally:
        m.close()


def test_stopping_survives_a_rerender_while_the_page_is_hidden(fake_page, qtbot):
    m, p = fake_page()
    m.cancel = lambda: m.calls.append(("cancel",))       # like the live model: stops after the current file
    p.sync_btn.click()
    qtbot.waitUntil(lambda: m.syncing, timeout=1000)
    m.step()
    p.stop_btn.click()
    assert p.stop_btn.text() == "Stopping…" and not p.stop_btn.isEnabled()
    p.hide()                       # the user looks at another page
    m.changes_changed.emit()       # a re-render while the sync winds down
    p.show()
    assert p.stop_btn.text() == "Stopping…" and not p.stop_btn.isEnabled(), p.progress.now.text()


def test_live_stop_while_preparing_is_quick_and_says_preparing(tmp_path, lib, card, qapp, qtbot, monkeypatch):
    """Stop before the first byte went to the PSP (the shadow run, slow under load): idle in <1 s, no read
    over the link while stopping, the panel never claims a copy; the next sync reads back and finishes."""
    from PySide6.QtWidgets import QApplication
    real = twoway.run_two_way

    def slow(p, sel, progress=None, cancel=None, **kw):
        def prog(f, msg):
            if progress is not None:
                progress(f, msg)
            if msg.startswith("Getting"):
                time.sleep(0.4)        # a slow shadow run (a loaded PC)
        return real(p, sel, prog, cancel, **kw)
    monkeypatch.setattr(twoway, "run_two_way", slow)
    _files_game(tmp_path, lib, "Many Files", 40)
    core, live, page, fake, t = _live(lib, card, qtbot, slow_file=0.02)
    try:
        page.sync_btn.click()
        qtbot.waitUntil(lambda: live.syncing and live.progress_message.startswith("Getting"), timeout=10000)
        assert live.progress_stats is None and "Copying" not in page.progress.now.text(), page.progress.now.text()
        assert page.progress.now.text() == "Getting “Many Files” ready…"
        tc = time.perf_counter()
        page.stop_btn.click()
        while (live.syncing or core.busy) and time.perf_counter() - tc < 10:
            QApplication.processEvents()
            time.sleep(0.005)
        idle = time.perf_counter() - tc
        print(f"\nS4 stop while preparing -> idle {idle:.2f}s")
        assert idle < 1.0
        o = core.last_outcome
        assert o.cancelled and o.written == 0 and not o.failed, (o.failed, o.written)
        assert not list(card.rglob("t000.wav"))                    # nothing reached the card
        monkeypatch.setattr(twoway, "run_two_way", real)
        sh = core.core._shadow
        qtbot.waitUntil(lambda: not sh.meta.get("reread") and not live.planning and page.sync_btn.isVisible()
                        and page.sync_btn.isEnabled() and any(c.title == "Many Files" for c in live.changes),
                        timeout=30000)                              # read back (before the next plan)
        first = core.last_outcome
        page.sync_btn.click()
        qtbot.waitUntil(lambda: core.last_outcome is not first and not live.syncing and not core.busy, timeout=60000)
        assert core.last_outcome.written and not core.last_outcome.failed and not core.last_outcome.cancelled
        assert len(list(card.rglob("t0*.wav"))) == 40
    finally:
        core.close()
        t.close()


def test_player_update_for_games_on_the_stick_is_named(tmp_path, lib, card, launcher, tu_settings, capsys):
    """#94: a newer player for games already on the stick shows as "Update the PICO-8 player" (in sync -n too),
    not as a launcher update; the space it needs stays the same as before the split."""
    g = _p8(tmp_path, lib)
    plan = twoway.plan_two_way(lib, card, TU)
    assert not twoway.run_two_way(plan, twoway.Selection.proposed(plan), lib=lib).failed
    pdir = _base(card) / "players"
    p8 = next(d for d in pdir.iterdir() if d.is_dir())
    f = next(x for x in p8.rglob("*") if x.is_file())
    f.write_bytes(f.read_bytes() + b"old build")                  # the stick has an older player build
    plan = twoway.plan_two_way(lib, card, TU)
    sel = twoway.Selection.proposed(plan)
    labels = [p.label for p in twoway.runtime_parts_for(plan, sel)]
    assert any(x.startswith("Update the ") and "player" in x for x in labels), labels
    assert not any("launcher" in x.lower() for x in labels), labels
    part = next(p for p in plan.runtime_parts if "player" in p.label)
    assert part.write_bytes > 0 and part.need == ""                   # goes with any sync
    assert twoway.runtime_bytes_for(plan, sel) == sum(p.bytes for p in plan.runtime_parts if not p.need)
    assert cli.main(["sync", "-n", "--card", str(card), "--untick", g.id]) == 0
    out = capsys.readouterr().out
    assert "Update the " in out and "player" in out, out
